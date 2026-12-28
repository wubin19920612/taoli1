import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.models.instrument import (
    INSTRUMENT_LOOKUP_EXCHANGES,
    InstrumentExchangeSnapshot,
    InstrumentLookupResult,
    InstrumentMarketCandidate,
    InstrumentMarketCapResult,
    InstrumentRouteStatus,
    InstrumentStatisticsResult,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.pair_spread import normalize_hyperliquid_dex, normalize_pair_spread_symbol
from app.models.settings import RiskSettings
from app.services.astro_thresholds import astro_pair_bases
from app.services.data_filters import ignored_exchange_set
from app.services.instrument_spreads import (
    build_instrument_spreads,
    detect_outlier_markets,
    instrument_market_id,
    instrument_market_is_fresh,
)
from app.services.symbol_aliases import (
    SymbolAliasResolver,
    build_symbol_alias_groups,
    canonical_query_symbol,
)

router = APIRouter(prefix="/instruments")
market_cap_router = APIRouter(prefix="/instrument-market-cap")


@market_cap_router.get("/{base}", response_model=InstrumentMarketCapResult)
async def instrument_market_cap(
    base: str,
    request: Request,
    coin_id: str | None = None,
) -> InstrumentMarketCapResult:
    service = request.app.state.instrument_market_cap_service
    try:
        return await service.lookup(base, coin_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _risk_settings(request: Request) -> RiskSettings:
    repo = getattr(request.app.state, "settings_repo", None)
    if repo is None:
        return RiskSettings()
    return await repo.get_risk_settings()


def _exchange_error(errors: dict[str, str], exchange: str) -> str | None:
    messages = [
        message
        for key, message in errors.items()
        if key.split(":", 1)[0].strip().lower() == exchange
    ]
    return "; ".join(dict.fromkeys(messages)) or None


def _market_error(errors: dict[str, str], market: MarketSnapshot) -> str | None:
    exchange = market.exchange.lower()
    exact_key = f"{exchange}:{market.market_type.value}:{market.raw_symbol}"
    exact = errors.get(exact_key)
    if exact:
        return exact
    general = [
        message
        for key, message in errors.items()
        if key in {exchange, f"{exchange}:{market.market_type.value}"}
    ]
    return "; ".join(dict.fromkeys(general)) or None


def _candidate_symbols(
    requested_symbol: str,
    settings: RiskSettings,
    hyperliquid_dex: str | None = None,
) -> list[str]:
    resolver = SymbolAliasResolver(settings.symbol_aliases)
    candidates = resolver.candidate_canonical_symbols(
        requested_symbol,
        hyperliquid_dex=hyperliquid_dex,
    )
    for exchange in INSTRUMENT_LOOKUP_EXCHANGES:
        for market_type in MarketType:
            resolved = resolver.resolve(
                exchange=exchange,
                symbol=requested_symbol,
                market_type=market_type,
                dex=hyperliquid_dex if exchange == "hyperliquid" else None,
            )
            if resolved.canonical_symbol not in candidates:
                candidates.append(resolved.canonical_symbol)
    return candidates


def _best_symbol(candidates: list[str], markets: Iterable[MarketSnapshot]) -> str:
    market_symbols = [market.symbol.upper() for market in markets]
    return max(candidates, key=lambda candidate: market_symbols.count(candidate))


def _market_hyperliquid_dex(market: MarketSnapshot) -> str:
    if market.dex:
        return market.dex
    if ":" not in market.raw_symbol:
        return "main"
    return market.raw_symbol.split(":", 1)[0].strip().lower() or "main"


def _matches_hyperliquid_dex(market: MarketSnapshot, dex: str | None) -> bool:
    return (
        dex is None
        or market.exchange.lower() != "hyperliquid"
        or _market_hyperliquid_dex(market) == dex
    )


def _market_identity(market: MarketSnapshot) -> tuple[str, MarketType, str, str]:
    return (
        market.exchange.lower(),
        market.market_type,
        market.raw_symbol,
        _market_hyperliquid_dex(market) if market.exchange.lower() == "hyperliquid" else "",
    )


def _market_age_seconds(market: MarketSnapshot, now: datetime) -> float:
    observed_at = market.upstream_timestamp or market.timestamp
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    return max(0.0, (now - observed_at).total_seconds())


def _astro_pair_bases(pair: dict[str, Any]) -> tuple[str, str] | None:
    return astro_pair_bases(pair)


def _astro_route_exchange(route: str) -> str | None:
    normalized = route.strip().lower()
    if normalized.startswith("gc-"):
        normalized = normalized.removeprefix("gc-")
    return {"hl": "hyperliquid", "hyper": "hyperliquid", "bitgetr": "bitget"}.get(
        normalized,
        normalized,
    )


def _route_matches_market(
    market: MarketSnapshot,
    *,
    exchange: str,
    market_type: MarketType,
    canonical_symbol: str,
    dex: str | None,
) -> bool:
    return (
        market.exchange.lower() == exchange
        and market.market_type == market_type
        and market.symbol.upper() == canonical_symbol
        and _matches_hyperliquid_dex(market, dex)
    )


async def _astro_route_statuses(
    request: Request,
    canonical_symbol: str,
    markets: list[MarketSnapshot],
) -> tuple[list[InstrumentRouteStatus], dict[str, str]]:
    client = getattr(request.app.state, "astro_client", None)
    if client is None:
        return [], {"astro": "Astro SDK 未配置，无法读取路由证据"}
    config = getattr(client, "config", None)
    if config is not None and not getattr(config, "configured", False):
        return [], {"astro": "Astro SDK 未配置，无法读取路由证据"}
    try:
        payload = await asyncio.wait_for(client.list_pairs_cached(), timeout=5)
    except Exception as exc:  # noqa: BLE001 - route evidence must not block market lookup.
        return [], {"astro": f"Astro 路由读取失败: {exc}"}
    pairs = payload if isinstance(payload, list) else []
    statuses: list[InstrumentRouteStatus] = []
    seen: set[tuple[str, str, str, str, str]] = set()
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        bases = _astro_pair_bases(pair)
        if bases is None:
            continue
        pair_type = str(pair.get("type") or "FF").upper()
        routes = (str(pair.get("buyEx") or ""), str(pair.get("sellEx") or ""))
        dexes = (
            str(pair.get("aEffectiveHlDex") or pair.get("aHlDex") or "").strip().lower()
            or None,
            str(pair.get("bEffectiveHlDex") or pair.get("bHlDex") or "").strip().lower()
            or None,
        )
        for index, side in enumerate(("buy", "sell")):
            try:
                astro_raw_symbol = normalize_pair_spread_symbol(bases[index])
            except ValueError:
                continue
            leg_symbol = canonical_query_symbol(astro_raw_symbol)
            if leg_symbol != canonical_symbol:
                continue
            route = routes[index].strip().lower()
            if not route:
                continue
            market_type = (
                MarketType.SPOT
                if len(pair_type) > index and pair_type[index] == "S"
                else MarketType.FUTURE
            )
            exchange = _astro_route_exchange(route)
            dex = dexes[index] if exchange == "hyperliquid" else None
            match = next(
                (
                    market
                    for market in markets
                    if exchange is not None
                    and _route_matches_market(
                        market,
                        exchange=exchange,
                        market_type=market_type,
                        canonical_symbol=canonical_symbol,
                        dex=dex,
                    )
                ),
                None,
            )
            if match is None:
                status = "market_missing"
                reason = "Astro 路由已发现，但统一行情快照中没有匹配的精确实时市场。"
            else:
                status = "live_market"
                reason = "已匹配真实公开行情；Astro 卡片本身不作为价格来源。"
            dedupe_key = (
                str(pair.get("id") or ""),
                side,
                route,
                astro_raw_symbol,
                dex or "",
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            statuses.append(
                InstrumentRouteStatus(
                    card_id=str(pair.get("id")) if pair.get("id") is not None else None,
                    card_name=str(pair.get("name") or ""),
                    side=side,
                    route=route,
                    exchange=exchange,
                    market_type=market_type,
                    astro_raw_symbol=astro_raw_symbol,
                    canonical_symbol=canonical_symbol,
                    dex=dex,
                    counterparty_route=routes[1 - index].strip().lower(),
                    status=status,
                    live_data_supported=match is not None,
                    matched_raw_symbol=match.raw_symbol if match is not None else None,
                    reason=reason,
                )
            )
    return statuses, {}


@router.get("/{symbol}", response_model=InstrumentLookupResult)
async def lookup_instrument(
    symbol: str,
    request: Request,
    dex: str | None = None,
    asset_id: str | None = None,
) -> InstrumentLookupResult:
    return await _lookup_instrument(symbol, request, dex, include_astro_routes=True, asset_id=asset_id)


async def _lookup_instrument(
    symbol: str,
    request: Request,
    dex: str | None,
    *,
    include_astro_routes: bool,
    asset_id: str | None = None,
    historical_statistics: bool = False,
) -> InstrumentLookupResult:
    try:
        requested_symbol = normalize_pair_spread_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="请输入有效标的，例如 BTC 或 BTCUSDT") from exc

    settings = await _risk_settings(request)
    requested_hyperliquid_dex = normalize_hyperliquid_dex(dex)
    resolver = SymbolAliasResolver(settings.symbol_aliases)
    resolved_hyperliquid = resolver.resolve(
        exchange="hyperliquid",
        symbol=requested_symbol,
        market_type=MarketType.FUTURE,
        dex=requested_hyperliquid_dex,
    )
    store = request.app.state.snapshot_store
    allowed_exchanges = set(INSTRUMENT_LOOKUP_EXCHANGES)
    raw_all_markets = [
        market
        for market in store.get_all_markets()
        if market.exchange.lower() in allowed_exchanges
    ]
    hyperliquid_dex = requested_hyperliquid_dex or resolved_hyperliquid.dex
    if requested_hyperliquid_dex is None and hyperliquid_dex is not None:
        # 若用户未指定 DEX，但另一非 main 的 HIP-3 子 DEX 存在原生同名合约或别名合约（如 xyz:OPENAI 与 io:OAI），
        # 则保留全部匹配的 HL DEX 并列展示，不把其他子 DEX 截断；同时不破坏 ANTHROPIC 等 main/io 契约。
        canon_base = resolved_hyperliquid.canonical_symbol.removesuffix("USDT")
        has_native_other_dex = any(
            market.exchange.lower() == "hyperliquid"
            and market.symbol.upper() == resolved_hyperliquid.canonical_symbol
            and _market_hyperliquid_dex(market) not in (hyperliquid_dex, "main")
            and (
                market.symbol_alias_original_symbol is not None
                or market.raw_symbol.split(":", 1)[-1].strip().upper() == canon_base
            )
            for market in raw_all_markets
        )
        if has_native_other_dex:
            hyperliquid_dex = None
    all_markets = [
        market
        for market in raw_all_markets
        if _matches_hyperliquid_dex(market, hyperliquid_dex)
    ]
    canonical_symbol = _best_symbol(
        _candidate_symbols(requested_symbol, settings, hyperliquid_dex),
        all_markets,
    )
    matching = [market for market in all_markets if market.symbol.upper() == canonical_symbol]
    latest_by_identity: dict[tuple[str, MarketType, str, str], MarketSnapshot] = {}
    for market in matching:
        key = _market_identity(market)
        previous = latest_by_identity.get(key)
        if previous is None or market.timestamp > previous.timestamp:
            latest_by_identity[key] = market
    exact_markets = list(latest_by_identity.values())
    validator = getattr(request.app.state, "market_validation", None)
    if validator is not None:
        exact_markets = [validator.annotate(row) for row in exact_markets]
    groups = {}
    for row in exact_markets:
        group_key = row.asset_id or f"unverified:{row.asset_kind or 'unknown'}"
        group = groups.setdefault(group_key, {"asset_id": row.asset_id, "display_name": row.asset_name or "身份待核验", "market_ids": []})
        group["market_ids"].append(instrument_market_id(row))
    identity_ambiguous = len({row.asset_id for row in exact_markets if row.asset_id}) > 1 or len({row.asset_kind for row in exact_markets if row.asset_kind}) > 1
    if asset_id:
        exact_markets = [row for row in exact_markets if row.asset_id == asset_id]
    latest_by_market: dict[tuple[str, MarketType], MarketSnapshot] = {}
    for market in exact_markets:
        key = (market.exchange.lower(), market.market_type)
        previous = latest_by_market.get(key)
        if previous is None or market.timestamp > previous.timestamp:
            latest_by_market[key] = market

    errors = store.get_exchange_errors()
    exchanges = [
        InstrumentExchangeSnapshot(
            exchange=exchange,
            spot=latest_by_market.get((exchange, MarketType.SPOT)),
            future=latest_by_market.get((exchange, MarketType.FUTURE)),
            error=_exchange_error(errors, exchange),
        )
        for exchange in INSTRUMENT_LOOKUP_EXCHANGES
    ]
    observed_at = max((market.timestamp for market in exact_markets), default=None)
    ignored_exchanges = ignored_exchange_set(settings)
    spread_markets = [
        market
        for market in exact_markets
        if market.exchange.lower() not in ignored_exchanges
    ]
    now = datetime.now(UTC)
    instrument_markets = [
        InstrumentMarketCandidate(
            **market.model_dump(),
            market_id=instrument_market_id(market),
            data_status=(
                "live"
                if _market_age_seconds(market, now) <= settings.stale_after_seconds
                else "stale"
            ),
            age_seconds=_market_age_seconds(market, now),
            stale_after_seconds=settings.stale_after_seconds,
            error=_market_error(errors, market),
        )
        for market in sorted(
            exact_markets,
            key=lambda item: (
                item.exchange.lower(),
                item.market_type.value,
                _market_hyperliquid_dex(item)
                if item.exchange.lower() == "hyperliquid"
                else "",
                item.raw_symbol,
            ),
        )
    ]
    astro_routes, route_errors = [], {}
    if include_astro_routes:
        astro_routes, route_errors = await _astro_route_statuses(
            request,
            canonical_symbol,
            exact_markets,
        )
    base = canonical_symbol.removesuffix("USDT")
    spreads = build_instrument_spreads(
        spread_markets,
        stale_after_seconds=settings.stale_after_seconds,
        require_fresh_quotes=not historical_statistics,
    )
    active_scale_markets = [
        market
        for market in spread_markets
        if historical_statistics
        or instrument_market_is_fresh(
            market,
            stale_after_seconds=settings.stale_after_seconds,
            now=now,
        )
    ]
    scale_median, outlier_markets, outlier_ids, clean_min, clean_max = detect_outlier_markets(active_scale_markets)
    price_scale_conflict = bool(outlier_markets) or any(item.price_scale_anomaly for item in spreads)
    # 若仅 2 个市场冲突或偶数分裂无共识，不输出误导性价格区间
    if price_scale_conflict and not outlier_ids:
        clean_min = None
        clean_max = None
    return InstrumentLookupResult(
        query=symbol,
        symbol=canonical_symbol,
        base=base,
        observed_at=observed_at,
        exchange_count=sum(1 for item in exchanges if item.spot is not None or item.future is not None),
        market_count=len(exact_markets),
        markets=instrument_markets,
        asset_groups=list(groups.values()),
        identity_ambiguous=identity_ambiguous,
        symbol_alias_groups=build_symbol_alias_groups(settings.symbol_aliases),
        price_scale_median=scale_median,
        outlier_markets=outlier_markets,
        price_scale_conflict=price_scale_conflict,
        clean_price_min=clean_min,
        clean_price_max=clean_max,
        astro_routes=astro_routes,
        route_errors=route_errors,
        exchanges=exchanges,
        spreads=spreads,
    )


@router.get("/{symbol}/statistics", response_model=InstrumentStatisticsResult)
async def instrument_statistics(
    symbol: str,
    request: Request,
    dex: str | None = None,
    asset_id: str | None = None,
) -> InstrumentStatisticsResult:
    # Historical price statistics only consume market identity and spreads.
    # Avoid an unrelated SDK request (and its timeout) on this independent path.
    # Current book freshness must not remove pairs from historical close-price
    # statistics between the page's quote request and this independent request.
    # Asset identity, exact markets and ignored exchanges still gate the pairs.
    instrument = await _lookup_instrument(
        symbol, request, dex, include_astro_routes=False, asset_id=asset_id,
        historical_statistics=True,
    )
    if instrument.identity_ambiguous and asset_id is None:
        raise HTTPException(status_code=409, detail="同名标的包含不同资产，请先选择资产再查询历史")
    return await request.app.state.instrument_statistics_service.lookup(instrument)

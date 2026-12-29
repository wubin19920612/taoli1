import asyncio
import inspect
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import ValidationError

from app.models.market import MarketType
from app.models.pair_range_backtest import PairRangeBacktestRequest, PairRangeBacktestResult
from app.models.pair_spread import (
    PAIR_SPREAD_INTERVAL_OPTIONS,
    PAIR_SPREAD_MAX_INTERVAL_SECONDS,
    PAIR_SPREAD_MIN_HOURS,
    PAIR_SPREAD_MIN_INTERVAL_SECONDS,
    SUPPORTED_PAIR_SPREAD_EXCHANGES,
    SUPPORTED_SYMBOL_SPREAD_EXCHANGES,
    HyperliquidDexMarket,
    PairSpreadCompareGroup,
    PairSpreadDiagnosticResult,
    PairSpreadFundingHistoryResult,
    PairSpreadFundingRecordRequest,
    PairSpreadFundingRecordStatus,
    PairSpreadFundingWatchItem,
    PairSpreadLegQuery,
    PairSpreadPreset,
    PairSpreadPresetMergeRequest,
    PairSpreadQueryResult,
    SymbolSpreadQueryResult,
)
from app.models.settings import AlertMessageTemplateSettings, FeeSettings
from app.services.pair_spread_compare_groups import (
    PairSpreadCompareGroupBusyError,
    PairSpreadCompareGroupRepository,
)
from app.services.pair_spread_diagnostics import build_pair_spread_diagnostic
from app.services.pair_spread_funding_recorder import PairSpreadFundingRecorder
from app.services.pair_spread_presets import PairSpreadPresetBusyError, PairSpreadPresetRepository
from app.services.pair_spread_query import PairSpreadQueryError, PairSpreadQueryService
from app.services.symbol_aliases import (
    ResolvedSymbolAlias,
    SymbolAliasResolver,
    apply_pair_spread_funding_aliases,
    apply_pair_spread_symbol_aliases,
)

router = APIRouter(prefix="/pair-spread")


def _funding_recorder(request: Request) -> PairSpreadFundingRecorder:
    recorder = getattr(request.app.state, "pair_spread_funding_recorder", None)
    if recorder is None:
        raise HTTPException(status_code=503, detail="Pair spread funding recorder is not ready")
    return recorder


def _preset_repo(request: Request) -> PairSpreadPresetRepository:
    repo = getattr(request.app.state, "pair_spread_preset_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Pair spread preset repository is not ready")
    return repo


def _compare_group_repo(request: Request) -> PairSpreadCompareGroupRepository:
    repo = getattr(request.app.state, "pair_spread_compare_group_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Pair spread compare group repository is not ready")
    return repo


async def _symbol_alias_resolver(request: Request) -> SymbolAliasResolver:
    repo = getattr(request.app.state, "settings_repo", None)
    if repo is None:
        return SymbolAliasResolver([])
    settings = await repo.get_risk_settings()
    return SymbolAliasResolver(settings.symbol_aliases)


def _resolved_leg(
    resolver: SymbolAliasResolver,
    *,
    exchange: str,
    symbol: str,
    market_type: MarketType,
    dex: str | None = None,
) -> tuple[PairSpreadLegQuery, ResolvedSymbolAlias]:
    requested_leg = PairSpreadLegQuery(
        exchange=exchange,
        symbol=symbol,
        market_type=market_type,
        dex=dex,
    )
    alias = resolver.resolve(
        exchange=requested_leg.exchange,
        symbol=requested_leg.symbol,
        market_type=requested_leg.market_type,
        dex=requested_leg.dex,
    )
    return (
        requested_leg.model_copy(update={"symbol": alias.raw_symbol, "dex": alias.dex}),
        alias,
    )


def _display_funding_status(
    status: PairSpreadFundingRecordStatus,
    *,
    leg1_alias: ResolvedSymbolAlias,
    leg2_alias: ResolvedSymbolAlias,
) -> PairSpreadFundingRecordStatus:
    if status.item is None:
        return status
    return status.model_copy(
        update={
            "item": status.item.model_copy(
                update={
                    "leg1": status.item.leg1.model_copy(update={"symbol": leg1_alias.canonical_symbol}),
                    "leg2": status.item.leg2.model_copy(update={"symbol": leg2_alias.canonical_symbol}),
                }
            )
        }
    )


async def _funding_request_from_payload(
    request: Request,
    payload: PairSpreadFundingRecordRequest,
) -> tuple[PairSpreadFundingRecordRequest, ResolvedSymbolAlias, ResolvedSymbolAlias]:
    resolver = await _symbol_alias_resolver(request)
    leg1, leg1_alias = _resolved_leg(
        resolver,
        exchange=payload.leg1.exchange,
        symbol=payload.leg1.symbol,
        market_type=payload.leg1.market_type,
        dex=payload.leg1.dex,
    )
    leg2, leg2_alias = _resolved_leg(
        resolver,
        exchange=payload.leg2.exchange,
        symbol=payload.leg2.symbol,
        market_type=payload.leg2.market_type,
        dex=payload.leg2.dex,
    )
    return (
        PairSpreadFundingRecordRequest(
            leg1=leg1,
            leg2=leg2,
            leg2_multiplier=payload.leg2_multiplier,
        ),
        leg1_alias,
        leg2_alias,
    )


def _funding_record_request_from_params(
    *,
    resolver: SymbolAliasResolver,
    leg1_exchange: str,
    leg1_symbol: str,
    leg1_market_type: MarketType,
    leg1_dex: str | None,
    leg2_exchange: str,
    leg2_symbol: str,
    leg2_market_type: MarketType,
    leg2_dex: str | None,
    leg2_multiplier: float,
) -> tuple[PairSpreadFundingRecordRequest, ResolvedSymbolAlias, ResolvedSymbolAlias]:
    try:
        leg1, leg1_alias = _resolved_leg(
            resolver,
            exchange=leg1_exchange,
            symbol=leg1_symbol,
            market_type=leg1_market_type,
            dex=leg1_dex,
        )
        leg2, leg2_alias = _resolved_leg(
            resolver,
            exchange=leg2_exchange,
            symbol=leg2_symbol,
            market_type=leg2_market_type,
            dex=leg2_dex,
        )
        return (
            PairSpreadFundingRecordRequest(
                leg1=leg1,
                leg2=leg2,
                leg2_multiplier=leg2_multiplier,
            ),
            leg1_alias,
            leg2_alias,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/exchanges", response_model=list[str])
async def list_pair_spread_exchanges() -> list[str]:
    return list(SUPPORTED_PAIR_SPREAD_EXCHANGES)


@router.get("/presets", response_model=list[PairSpreadPreset])
async def list_pair_spread_presets(request: Request) -> list[PairSpreadPreset]:
    return await _preset_repo(request).list()


@router.put("/presets/{preset_id}", response_model=PairSpreadPreset)
async def upsert_pair_spread_preset(
    preset_id: str,
    preset: PairSpreadPreset,
    request: Request,
) -> PairSpreadPreset:
    if preset_id != preset.id:
        raise HTTPException(status_code=422, detail="Preset id does not match request path")
    try:
        return await _preset_repo(request).upsert(preset)
    except PairSpreadPresetBusyError as exc:
        raise HTTPException(
            status_code=503, detail="数据库繁忙，标的对尚未保存，请稍后重试", headers={"Retry-After": "1"}
        ) from exc


@router.post("/presets/merge", response_model=list[PairSpreadPreset])
async def merge_pair_spread_presets(
    payload: PairSpreadPresetMergeRequest,
    request: Request,
) -> list[PairSpreadPreset]:
    try:
        return await _preset_repo(request).merge(payload.presets)
    except PairSpreadPresetBusyError as exc:
        raise HTTPException(
            status_code=503, detail="数据库繁忙，标的对尚未同步，请稍后重试", headers={"Retry-After": "1"}
        ) from exc


@router.delete("/presets/{preset_id}")
async def delete_pair_spread_preset(
    preset_id: str,
    request: Request,
) -> dict[str, bool]:
    try:
        await _preset_repo(request).delete(preset_id)
    except PairSpreadPresetBusyError as exc:
        raise HTTPException(
            status_code=503, detail="数据库繁忙，标的对尚未删除，请稍后重试", headers={"Retry-After": "1"}
        ) from exc
    return {"ok": True}


@router.get("/compare-groups", response_model=list[PairSpreadCompareGroup])
async def list_pair_spread_compare_groups(request: Request) -> list[PairSpreadCompareGroup]:
    return await _compare_group_repo(request).list()


@router.put("/compare-groups/{group_id}", response_model=PairSpreadCompareGroup)
async def upsert_pair_spread_compare_group(
    group_id: str,
    group: PairSpreadCompareGroup,
    request: Request,
) -> PairSpreadCompareGroup:
    if group_id != group.id:
        raise HTTPException(status_code=422, detail="Compare group id does not match request path")
    try:
        return await _compare_group_repo(request).upsert(group)
    except PairSpreadCompareGroupBusyError as exc:
        raise HTTPException(
            status_code=503, detail="数据库繁忙，对比组尚未保存，请稍后重试", headers={"Retry-After": "1"}
        ) from exc


@router.delete("/compare-groups/{group_id}")
async def delete_pair_spread_compare_group(
    group_id: str,
    request: Request,
) -> dict[str, bool]:
    try:
        await _compare_group_repo(request).delete(group_id)
    except PairSpreadCompareGroupBusyError as exc:
        raise HTTPException(
            status_code=503, detail="数据库繁忙，对比组尚未删除，请稍后重试", headers={"Retry-After": "1"}
        ) from exc
    return {"ok": True}


@router.get("/hyperliquid-markets", response_model=list[HyperliquidDexMarket])
async def list_hyperliquid_markets(request: Request) -> list[HyperliquidDexMarket]:
    factory = getattr(request.app.state, "pair_spread_query_service_factory", None) or PairSpreadQueryService
    service = factory()
    try:
        markets = await service.list_hyperliquid_markets()
        resolver = await _symbol_alias_resolver(request)
        enriched: list[HyperliquidDexMarket] = []
        for market in markets:
            assets = []
            for asset in market.assets:
                resolved = resolver.resolve(
                    exchange="hyperliquid",
                    symbol=asset.symbol,
                    market_type=MarketType.FUTURE,
                    dex=market.dex,
                )
                canonical = (
                    resolved.canonical_symbol
                    if resolved.canonical_symbol != asset.symbol.upper()
                    else None
                )
                assets.append(
                    asset.model_copy(update={"canonical_symbol": canonical})
                    if canonical is not None
                    else asset
                )
            enriched.append(market.model_copy(update={"assets": assets}))
        return enriched
    except Exception as exc:  # noqa: BLE001 - keep metadata failures visible to the UI.
        raise HTTPException(status_code=502, detail=f"Hyperliquid DEX 市场元数据失败: {exc}") from exc
    finally:
        close = getattr(service, "aclose", None)
        if close is not None:
            await close()


@router.get("/funding-records/watchlist", response_model=list[PairSpreadFundingWatchItem])
async def list_pair_spread_funding_records(request: Request) -> list[PairSpreadFundingWatchItem]:
    resolver = await _symbol_alias_resolver(request)
    items = await _funding_recorder(request).repo.list_watch_items()
    return [
        item.model_copy(
            update={
                "leg1": item.leg1.model_copy(
                    update={
                        "symbol": resolver.resolve(
                            exchange=item.leg1.exchange,
                            symbol=item.leg1.symbol,
                            market_type=item.leg1.market_type,
                            dex=item.leg1.dex,
                        ).canonical_symbol
                    }
                ),
                "leg2": item.leg2.model_copy(
                    update={
                        "symbol": resolver.resolve(
                            exchange=item.leg2.exchange,
                            symbol=item.leg2.symbol,
                            market_type=item.leg2.market_type,
                            dex=item.leg2.dex,
                        ).canonical_symbol
                    }
                ),
            }
        )
        for item in items
    ]


@router.get("/funding-records/status", response_model=PairSpreadFundingRecordStatus)
async def get_pair_spread_funding_record_status(
    request: Request,
    leg1_exchange: str = Query(...),
    leg1_symbol: str = Query(...),
    leg1_market_type: MarketType = Query(default=MarketType.FUTURE),
    leg1_dex: str | None = Query(default=None),
    leg2_exchange: str = Query(...),
    leg2_symbol: str = Query(...),
    leg2_market_type: MarketType = Query(default=MarketType.FUTURE),
    leg2_dex: str | None = Query(default=None),
    hours: int = Query(default=72, ge=PAIR_SPREAD_MIN_HOURS),
    leg2_multiplier: float = Query(default=1.0, gt=0),
    end_at: datetime | None = Query(default=None),
) -> PairSpreadFundingRecordStatus:
    resolver = await _symbol_alias_resolver(request)
    record_request, leg1_alias, leg2_alias = _funding_record_request_from_params(
        resolver=resolver,
        leg1_exchange=leg1_exchange,
        leg1_symbol=leg1_symbol,
        leg1_market_type=leg1_market_type,
        leg1_dex=leg1_dex,
        leg2_exchange=leg2_exchange,
        leg2_symbol=leg2_symbol,
        leg2_market_type=leg2_market_type,
        leg2_dex=leg2_dex,
        leg2_multiplier=leg2_multiplier,
    )
    status = await _funding_recorder(request).status_for(record_request, hours=hours, now=end_at)
    return _display_funding_status(status, leg1_alias=leg1_alias, leg2_alias=leg2_alias)


@router.post("/funding-records/watch", response_model=PairSpreadFundingRecordStatus)
async def start_pair_spread_funding_record(
    payload: PairSpreadFundingRecordRequest,
    request: Request,
    hours: int = Query(default=72, ge=PAIR_SPREAD_MIN_HOURS),
) -> PairSpreadFundingRecordStatus:
    record_request, leg1_alias, leg2_alias = await _funding_request_from_payload(request, payload)
    status = await _funding_recorder(request).upsert_watch(record_request, hours=hours)
    return _display_funding_status(status, leg1_alias=leg1_alias, leg2_alias=leg2_alias)


@router.delete("/funding-records/watch", response_model=PairSpreadFundingRecordStatus)
async def stop_pair_spread_funding_record(
    payload: PairSpreadFundingRecordRequest,
    request: Request,
    hours: int = Query(default=72, ge=PAIR_SPREAD_MIN_HOURS),
) -> PairSpreadFundingRecordStatus:
    record_request, leg1_alias, leg2_alias = await _funding_request_from_payload(request, payload)
    status = await _funding_recorder(request).delete_watch(record_request, hours=hours)
    return _display_funding_status(status, leg1_alias=leg1_alias, leg2_alias=leg2_alias)


def _supports_query_kwarg(query_fn: object, name: str) -> bool:
    try:
        param = inspect.signature(query_fn).parameters.get(name)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _supports_include_open_interest(query_fn: object) -> bool:
    return _supports_query_kwarg(query_fn, "include_open_interest")


def _diagnostic_historical_interval_seconds(requested: int) -> int:
    if requested <= 60:
        return 60
    if requested <= 300:
        return 300
    return 900


def _symbol_spread_exchanges_from_query(value: str | None) -> list[str] | None:
    if value is None:
        return None
    exchanges = [item.strip().lower() for item in value.split(",") if item.strip()]
    return list(dict.fromkeys(exchanges)) or None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@router.get("/diagnostics", response_model=PairSpreadDiagnosticResult)
async def diagnose_pair_spread(
    request: Request,
    leg1_exchange: str = Query(...),
    leg1_symbol: str = Query(...),
    leg1_market_type: MarketType = Query(default=MarketType.FUTURE),
    leg1_dex: str | None = Query(default=None),
    leg2_exchange: str = Query(...),
    leg2_symbol: str = Query(...),
    leg2_market_type: MarketType = Query(default=MarketType.FUTURE),
    leg2_dex: str | None = Query(default=None),
    hours: int = Query(default=24, ge=PAIR_SPREAD_MIN_HOURS),
    threshold_pct: float = Query(default=1.0, ge=0, le=100_000),
    interval_seconds: int = Query(
        default=60,
        ge=PAIR_SPREAD_MIN_INTERVAL_SECONDS,
        le=PAIR_SPREAD_MAX_INTERVAL_SECONDS,
    ),
    leg2_multiplier: float = Query(default=1.0, gt=0),
    end_at: datetime | None = Query(default=None),
) -> PairSpreadDiagnosticResult:
    resolver = await _symbol_alias_resolver(request)
    try:
        leg1, leg1_alias = _resolved_leg(
            resolver,
            exchange=leg1_exchange,
            symbol=leg1_symbol,
            market_type=leg1_market_type,
            dex=leg1_dex,
        )
        leg2, leg2_alias = _resolved_leg(
            resolver,
            exchange=leg2_exchange,
            symbol=leg2_symbol,
            market_type=leg2_market_type,
            dex=leg2_dex,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    historical_interval_seconds = _diagnostic_historical_interval_seconds(interval_seconds)
    factory = getattr(request.app.state, "pair_spread_query_service_factory", None) or PairSpreadQueryService
    service = factory()
    try:
        diag_kwargs: dict[str, bool] = {}
        if _supports_include_open_interest(service.query):
            diag_kwargs["include_open_interest"] = False
        result = await service.query(
            leg1,
            leg2,
            hours=hours,
            interval_minutes=historical_interval_seconds // 60,
            interval_seconds=historical_interval_seconds,
            leg2_multiplier=leg2_multiplier,
            now=end_at,
            include_current=False,
            **diag_kwargs,
        )
        rule_repo = getattr(request.app.state, "alert_rule_repo", None)
        event_repo = getattr(request.app.state, "alert_event_repo", None)
        settings_repo = getattr(request.app.state, "settings_repo", None)
        rules = await rule_repo.list() if rule_repo is not None else []
        events = await event_repo.list(limit=500) if event_repo is not None else []
        template = (
            await settings_repo.get_alert_message_template()
            if settings_repo is not None
            else AlertMessageTemplateSettings()
        )
        aliased_result = apply_pair_spread_symbol_aliases(
            result,
            leg1_alias=leg1_alias,
            leg2_alias=leg2_alias,
        )
        diagnostic = build_pair_spread_diagnostic(
            aliased_result,
            threshold_pct=threshold_pct,
            requested_interval_seconds=interval_seconds,
            interval_seconds=historical_interval_seconds,
            rules=rules,
            events=events,
            suppress_when_card_conditions_fail=template.suppress_when_card_conditions_fail,
        )
        if historical_interval_seconds != interval_seconds:
            diagnostic.notes.insert(
                0,
                (
                    f"诊断使用 {historical_interval_seconds // 60} 分钟历史 K 线；"
                    f"你选择的 {interval_seconds} 秒周期只支持实时采样，不能回溯历史分钟数据。"
                ),
            )
        return diagnostic
    except PairSpreadQueryError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        close = getattr(service, "aclose", None)
        if close is not None:
            await close()


@router.get("/funding-history", response_model=PairSpreadFundingHistoryResult)
async def query_pair_spread_funding_history(
    request: Request,
    leg1_exchange: str = Query(...),
    leg1_symbol: str = Query(...),
    leg1_market_type: MarketType = Query(default=MarketType.FUTURE),
    leg1_dex: str | None = Query(default=None),
    leg2_exchange: str = Query(...),
    leg2_symbol: str = Query(...),
    leg2_market_type: MarketType = Query(default=MarketType.FUTURE),
    leg2_dex: str | None = Query(default=None),
    hours: int = Query(default=72, ge=PAIR_SPREAD_MIN_HOURS),
    leg2_multiplier: float = Query(default=1.0, gt=0),
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
) -> PairSpreadFundingHistoryResult:
    resolver = await _symbol_alias_resolver(request)
    try:
        leg1, leg1_alias = _resolved_leg(
            resolver,
            exchange=leg1_exchange,
            symbol=leg1_symbol,
            market_type=leg1_market_type,
            dex=leg1_dex,
        )
        leg2, leg2_alias = _resolved_leg(
            resolver,
            exchange=leg2_exchange,
            symbol=leg2_symbol,
            market_type=leg2_market_type,
            dex=leg2_dex,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    end = _as_utc(end_at) if end_at is not None else datetime.now(UTC)
    start = _as_utc(start_at) if start_at is not None else end - timedelta(hours=hours)
    if start > end:
        raise HTTPException(status_code=422, detail="开始时间不能晚于结束时间")
    factory = getattr(request.app.state, "pair_spread_query_service_factory", None) or PairSpreadQueryService
    service = factory()
    try:
        result = await service.query_funding_history(
            leg1,
            leg2,
            start=start,
            end=end,
        )
        return apply_pair_spread_funding_aliases(
            result,
            leg1_alias=leg1_alias,
            leg2_alias=leg2_alias,
        )
    except PairSpreadQueryError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        close = getattr(service, "aclose", None)
        if close is not None:
            await close()


@router.post("/range-backtest", response_model=PairRangeBacktestResult)
async def backtest_pair_spread_range(
    payload: PairRangeBacktestRequest,
    request: Request,
) -> PairRangeBacktestResult:
    resolver = await _symbol_alias_resolver(request)
    try:
        legs = [
            _resolved_leg(
                resolver, exchange=leg.exchange, symbol=leg.symbol,
                market_type=leg.market_type, dex=leg.dex,
            )[0]
            for leg in (payload.leg1, payload.leg2)
        ]
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    payload = payload.model_copy(update={"leg1": legs[0], "leg2": legs[1]})
    factory = getattr(request.app.state, "pair_spread_query_service_factory", None) or PairSpreadQueryService
    service = factory()
    collector = getattr(request.app.state, "market_collector", None)
    fees = getattr(collector, "fee_settings", None) or FeeSettings()
    try:
        async with asyncio.timeout(60):
            return await service.query_range_backtest(payload, fee_settings=fees)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="区间回测数据请求超时") from exc
    except PairSpreadQueryError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        close = getattr(service, "aclose", None)
        if close is not None:
            await close()


@router.get("/query", response_model=PairSpreadQueryResult)
async def query_pair_spread(
    request: Request,
    leg1_exchange: str = Query(...),
    leg1_symbol: str = Query(...),
    leg1_market_type: MarketType = Query(default=MarketType.FUTURE),
    leg1_dex: str | None = Query(default=None),
    leg2_exchange: str = Query(...),
    leg2_symbol: str = Query(...),
    leg2_market_type: MarketType = Query(default=MarketType.FUTURE),
    leg2_dex: str | None = Query(default=None),
    hours: int = Query(default=72, ge=PAIR_SPREAD_MIN_HOURS),
    interval_minutes: int = Query(default=1),
    interval_seconds: int | None = Query(default=None),
    leg2_multiplier: float = Query(default=1.0, gt=0),
    end_at: datetime | None = Query(default=None),
    include_current: bool = Query(default=True),
    include_series: bool = Query(default=True),
    include_open_interest: bool | None = Query(default=None),
    include_funding: bool = Query(default=True),
    include_hourly_volume: bool = Query(default=True),
) -> PairSpreadQueryResult:
    if interval_seconds is None and interval_minutes not in PAIR_SPREAD_INTERVAL_OPTIONS:
        allowed = ", ".join(str(value) for value in PAIR_SPREAD_INTERVAL_OPTIONS)
        raise HTTPException(status_code=422, detail=f"interval_minutes must be one of: {allowed}")
    resolved_interval_seconds = interval_seconds if interval_seconds is not None else interval_minutes * 60
    if not PAIR_SPREAD_MIN_INTERVAL_SECONDS <= resolved_interval_seconds <= PAIR_SPREAD_MAX_INTERVAL_SECONDS:
        raise HTTPException(
            status_code=422,
            detail=(
                "interval_seconds must be between "
                f"{PAIR_SPREAD_MIN_INTERVAL_SECONDS} and {PAIR_SPREAD_MAX_INTERVAL_SECONDS}"
            ),
        )
    resolver = await _symbol_alias_resolver(request)
    try:
        leg1, leg1_alias = _resolved_leg(
            resolver,
            exchange=leg1_exchange,
            symbol=leg1_symbol,
            market_type=leg1_market_type,
            dex=leg1_dex,
        )
        leg2, leg2_alias = _resolved_leg(
            resolver,
            exchange=leg2_exchange,
            symbol=leg2_symbol,
            market_type=leg2_market_type,
            dex=leg2_dex,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    factory = getattr(request.app.state, "pair_spread_query_service_factory", None) or PairSpreadQueryService
    service = factory()
    try:
        scales_alias_prices = (
            leg1_alias.price_multiplier != 1.0 or leg2_alias.price_multiplier != 1.0
        )
        query_kwargs: dict[str, bool] = {}
        if not include_series and not scales_alias_prices:
            query_kwargs["include_series"] = False
        effective_include_oi = (
            include_current if include_open_interest is None else include_open_interest
        )
        if not effective_include_oi and _supports_include_open_interest(service.query):
            query_kwargs["include_open_interest"] = False
        if not include_funding and _supports_query_kwarg(service.query, "include_funding"):
            query_kwargs["include_funding"] = False
        if not include_hourly_volume and _supports_query_kwarg(service.query, "include_hourly_volume"):
            query_kwargs["include_hourly_volume"] = False
        result = await service.query(
            leg1,
            leg2,
            hours=hours,
            interval_minutes=interval_minutes,
            interval_seconds=resolved_interval_seconds,
            leg2_multiplier=leg2_multiplier,
            now=end_at,
            include_current=include_current,
            **query_kwargs,
        )
        aliased = apply_pair_spread_symbol_aliases(
            result,
            leg1_alias=leg1_alias,
            leg2_alias=leg2_alias,
        )
        if not include_series and scales_alias_prices:
            return aliased.model_copy(
                update={
                    "points": [],
                    "open_interest": [],
                    "realtime_funding": [],
                    "funding_history": [],
                    "funding_anchors": [],
                    "hourly_volume": [],
                }
            )
        return aliased
    except PairSpreadQueryError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        close = getattr(service, "aclose", None)
        if close is not None:
            await close()


@router.get("/symbol-query", response_model=SymbolSpreadQueryResult)
async def query_symbol_spread(
    request: Request,
    symbol: str = Query(...),
    market_type: MarketType = Query(default=MarketType.FUTURE),
    base_exchange: str = Query(default="binance"),
    exchanges: str | None = Query(default=None),
    hours: int = Query(default=24, ge=PAIR_SPREAD_MIN_HOURS),
    interval_seconds: int = Query(
        default=60,
        ge=PAIR_SPREAD_MIN_INTERVAL_SECONDS,
        le=PAIR_SPREAD_MAX_INTERVAL_SECONDS,
    ),
    end_at: datetime | None = Query(default=None),
    include_current: bool = Query(default=True),
) -> SymbolSpreadQueryResult:
    allowed = set(SUPPORTED_SYMBOL_SPREAD_EXCHANGES)
    normalized_base_exchange = base_exchange.strip().lower()
    if normalized_base_exchange not in allowed:
        allowed_text = ", ".join(SUPPORTED_SYMBOL_SPREAD_EXCHANGES)
        raise HTTPException(status_code=422, detail=f"base_exchange must be one of: {allowed_text}")
    requested_exchanges = _symbol_spread_exchanges_from_query(exchanges)
    if requested_exchanges is not None:
        unsupported = [exchange for exchange in requested_exchanges if exchange not in allowed]
        if unsupported:
            allowed_text = ", ".join(SUPPORTED_SYMBOL_SPREAD_EXCHANGES)
            raise HTTPException(
                status_code=422,
                detail=f"unsupported exchanges: {', '.join(unsupported)}; allowed: {allowed_text}",
            )

    resolver = await _symbol_alias_resolver(request)
    normalized_scope = requested_exchanges or list(SUPPORTED_SYMBOL_SPREAD_EXCHANGES)
    normalized_exchanges = list(dict.fromkeys([normalized_base_exchange, *normalized_scope]))
    aliases_by_exchange = {
        exchange: resolver.resolve(
            exchange=exchange,
            symbol=symbol,
            market_type=market_type,
        )
        for exchange in normalized_exchanges
    }
    display_symbol = next(iter(aliases_by_exchange.values())).canonical_symbol
    legs_by_exchange = {
        exchange: PairSpreadLegQuery(
            exchange=exchange,
            symbol=alias.raw_symbol,
            market_type=market_type,
            dex=alias.dex,
        )
        for exchange, alias in aliases_by_exchange.items()
    }
    price_multipliers_by_exchange = {
        exchange: alias.price_multiplier
        for exchange, alias in aliases_by_exchange.items()
    }

    factory = getattr(request.app.state, "pair_spread_query_service_factory", None) or PairSpreadQueryService
    service = factory()
    try:
        return await service.query_symbol_spreads(
            symbol,
            market_type=market_type,
            base_exchange=normalized_base_exchange,
            exchanges=requested_exchanges,
            hours=hours,
            interval_seconds=interval_seconds,
            now=end_at,
            include_current=include_current,
            legs_by_exchange=legs_by_exchange,
            price_multipliers_by_exchange=price_multipliers_by_exchange,
            display_symbol=display_symbol,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PairSpreadQueryError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        close = getattr(service, "aclose", None)
        if close is not None:
            await close()

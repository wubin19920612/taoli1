import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from collections import Counter, defaultdict
from datetime import UTC, datetime
from hashlib import sha1
from itertools import combinations
from math import isfinite
from time import monotonic

from app.models.astro import AstroCardVariant
from app.models.astro_preadd import (
    AstroPreaddCandidate,
    AstroPreaddLegSnapshot,
    AstroPreaddPreview,
    AstroPreaddRunResult,
    AstroPreaddSettings,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.services.astro_alerts import AstroAlertService
from app.services.astro_planner import (
    _base_name,
    _raw_base_name,
    is_unsupported_astro_cex_non_usdt_perp,
)
from app.services.data_filters import filter_markets, ignored_exchange_set
from app.services.exchange_open_gate import check_cached_leg_delist_block
from app.services.market_labels import astro_exchange_route_variants

logger = logging.getLogger(__name__)


def _funding_signal(market: MarketSnapshot) -> tuple[float | None, str]:
    if not market.funding_interval_hours or market.funding_interval_hours <= 0:
        return None, "missing"
    value = market.funding_next_rate_pct
    if value is not None and isfinite(value):
        return value, "predicted"
    value = market.funding_rate_pct
    return (value, "current") if value is not None and isfinite(value) else (None, "missing")


def _premium_proxy(market: MarketSnapshot) -> float | None:
    if market.mark_price is None or market.index_price is None or market.index_price <= 0:
        return None
    value = (market.mark_price / market.index_price - 1) * 100
    return value if isfinite(value) else None


def _finite_or_none(value: float | None) -> float | None:
    return value if value is not None and isfinite(value) else None


def _utc_timestamp(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _effective_dex(market: MarketSnapshot) -> str | None:
    dex = (market.dex or "").strip().lower()
    if not dex and market.exchange == "hyperliquid" and ":" in (market.raw_symbol or ""):
        dex = market.raw_symbol.partition(":")[0].strip().lower()
    return dex or None


def _leg_snapshot(market: MarketSnapshot) -> AstroPreaddLegSnapshot:
    return AstroPreaddLegSnapshot(
        exchange=market.exchange,
        raw_symbol=market.raw_symbol, dex=_effective_dex(market),
        price_multiplier=market.symbol_alias_price_multiplier,
        premium_index_pct=_premium_proxy(market),
        funding_rate_pct=_finite_or_none(market.funding_rate_pct),
        funding_interval_hours=market.funding_interval_hours,
        volume_24h_usdt=_finite_or_none(market.volume_24h_usdt),
    )


def _market_key(market: MarketSnapshot | AstroPreaddLegSnapshot) -> tuple[str, str | None, str | None]:
    dex = _effective_dex(market) if isinstance(market, MarketSnapshot) else market.dex
    return market.exchange, dex, market.raw_symbol


def _candidate_id(symbol: str, buy: MarketSnapshot, sell: MarketSnapshot) -> str:
    identity = f"{symbol}:{buy.exchange}->{sell.exchange}"
    legs = (buy, sell)
    if any(
        _effective_dex(leg) or ":" in leg.raw_symbol
        or _raw_base_name(leg.raw_symbol) != _base_name(symbol)
        or leg.symbol_alias_price_multiplier != 1.0
        for leg in legs
    ):
        keys = [(*_market_key(leg), leg.symbol_alias_price_multiplier) for leg in legs]
        identity = json.dumps([symbol, *keys], separators=(",", ":"))
    return sha1(identity.encode()).hexdigest()[:16]


def _fmt_pct(value: float | None, digits: int = 3) -> str:
    if value is None or not isfinite(value):
        return "-"
    return f"{value:+.{digits}f}%"


def _fmt_volume(value: float | None) -> str:
    if value is None or not isfinite(value):
        return "-"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M USDT"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K USDT"
    return f"{value:.0f} USDT"


def build_preadd_created_message(
    item: AstroPreaddCandidate,
    open_spread_threshold_pct: float,
    action_message: str,
) -> str:
    signal_name = "资金费" if item.signal_type == "funding" else "溢价近似"
    signal_source = ""
    if item.signal_type == "funding":
        signal_source = (
            "下期" if item.funding_source == "predicted"
            else "当前" if item.funding_source == "current"
            else ""
        )
    signal_cycle = (
        f" / {item.funding_interval_hours}h"
        if item.signal_type == "funding" and item.funding_interval_hours
        else ""
    )
    strategy = (
        "Bybit 资金费优先，反向开仓（不做价差收敛）"
        if item.entry_mode == "bybit_funding_reverse"
        else "价差收敛"
    )

    def leg_text(label: str, leg: AstroPreaddLegSnapshot) -> str:
        cycle = f"{leg.funding_interval_hours}h" if leg.funding_interval_hours else "-"
        return (
            f"{label} {leg.exchange}：溢价 {_fmt_pct(leg.premium_index_pct)}，"
            f"当前资金费 {_fmt_pct(leg.funding_rate_pct, 4)} / {cycle}，"
            f"24h {_fmt_volume(leg.volume_24h_usdt)}"
        )

    return "\n".join([
        "[Astro 预建] 已创建暂停卡片",
        f"标的：{item.symbol}",
        f"方向：做多 {item.buy_exchange} → 做空 {item.sell_exchange}",
        f"策略：{strategy}",
        (
            f"触发：{item.signal_exchange} {signal_source}{signal_name} "
            f"{_fmt_pct(item.signal_value_pct)}{signal_cycle}"
        ),
        leg_text("做多侧", item.buy_leg),
        leg_text("做空侧", item.sell_leg),
        f"当前可成交价差：{_fmt_pct(item.live_spread_pct)}",
        f"卡片开仓价差阈值：{open_spread_threshold_pct:+.3f}%",
        "卡片状态：暂停、禁开，不会自动开仓",
        f"Astro：{action_message}",
    ])


def find_preadd_candidates(
    markets: list[MarketSnapshot],
    settings: AstroPreaddSettings,
    *,
    now: datetime | None = None,
    open_gate_index=None,
    astro_card_gate_monitor=None,
) -> AstroPreaddPreview:
    current = _utc_timestamp(now or datetime.now(UTC))
    grouped: dict[str, dict[tuple[str, str | None, str | None], MarketSnapshot]] = defaultdict(dict)
    for market in markets:
        if market.market_type != MarketType.FUTURE or market.exchange not in settings.exchanges:
            continue
        if is_unsupported_astro_cex_non_usdt_perp(
            market.exchange,
            market.market_type,
            market.raw_symbol,
            original_quote_currency=market.original_quote_currency,
        ):
            continue
        observed = _utc_timestamp(market.timestamp)
        if (current - observed).total_seconds() > settings.stale_after_seconds:
            continue
        if market.bid >= market.ask:
            continue
        if open_gate_index is not None or astro_card_gate_monitor is not None:
            delist_blocked, _ = check_cached_leg_delist_block(
                exchange=market.exchange,
                market_type=market.market_type,
                raw_symbol=market.raw_symbol,
                symbol=market.symbol,
                original_quote_currency=market.original_quote_currency,
                dex=_effective_dex(market),
                open_gate_index=open_gate_index,
                astro_card_gate_monitor=astro_card_gate_monitor,
                now=current,
            )
            if delist_blocked:
                continue
        key = _market_key(market)
        previous = grouped[market.symbol].get(key)
        if previous is None or observed > _utc_timestamp(previous.timestamp):
            grouped[market.symbol][key] = market

    items: list[tuple[float, AstroPreaddCandidate]] = []
    warnings: list[str] = []
    for symbol, by_market in grouped.items():
        for left, right in combinations(by_market.values(), 2):
            if left.exchange == right.exchange:
                continue
            if not astro_exchange_route_variants(left.exchange, right.exchange):
                continue
            mids = ((left.bid + left.ask) / 2, (right.bid + right.ask) / 2)
            if max(mids) / min(mids) > 3:
                if len(warnings) < 10:
                    warnings.append(f"{symbol} {left.exchange}/{right.exchange} 价格倍率未校准，未预建")
                continue
            if settings.min_volume_24h_usdt > 0 and any(
                market.volume_24h_usdt is None
                or not isfinite(market.volume_24h_usdt)
                or market.volume_24h_usdt < settings.min_volume_24h_usdt
                for market in (left, right)
            ):
                continue
            signals: list[tuple[float, int, MarketSnapshot, str, float, str]] = []
            for market in (left, right):
                funding, source = _funding_signal(market)
                if funding is not None and abs(funding) >= settings.funding_threshold_pct:
                    signals.append((
                        abs(funding) / settings.funding_threshold_pct, 2 if source == "predicted" else 1,
                        market, "funding", funding, source,
                    ))
                premium = _premium_proxy(market)
                if premium is not None and abs(premium) >= settings.premium_threshold_pct:
                    signals.append((
                        abs(premium) / settings.premium_threshold_pct, 0,
                        market, "premium_proxy", premium, source,
                    ))
            if not signals:
                continue

            bybit_funding_signals = [
                signal
                for signal in signals
                if signal[2].exchange == "bybit" and signal[3] == "funding"
            ]
            effective_signals = bybit_funding_signals or signals
            entry_mode = (
                "bybit_funding_reverse" if bybit_funding_signals else "convergence"
            )
            directions = {
                market.exchange if value < 0 else (right if market is left else left).exchange
                for _, _, market, _, value, _ in effective_signals
            }
            if len(directions) != 1:
                if len(warnings) < 10:
                    warnings.append(f"{symbol} {left.exchange}/{right.exchange} 信号方向冲突，未预建")
                continue
            strength, _, signal_market, kind, value, source = max(
                effective_signals, key=lambda signal: (signal[0], signal[1])
            )
            buy = next(market for market in (left, right) if market.exchange in directions)
            sell = right if buy is left else left
            spread = 2 * (sell.bid - buy.ask) / (sell.bid + buy.ask) * 100
            items.append((strength, AstroPreaddCandidate(
                id=_candidate_id(symbol, buy, sell),
                symbol=symbol,
                buy_exchange=buy.exchange,
                sell_exchange=sell.exchange,
                signal_exchange=signal_market.exchange,
                signal_type=kind,
                signal_value_pct=value,
                funding_source=source,
                funding_interval_hours=signal_market.funding_interval_hours if kind == "funding" else None,
                entry_mode=entry_mode,
                card_open_spread_pct=(
                    -settings.open_spread_threshold_pct
                    if entry_mode == "bybit_funding_reverse"
                    else settings.open_spread_threshold_pct
                ),
                buy_leg=_leg_snapshot(buy),
                sell_leg=_leg_snapshot(sell),
                live_spread_pct=spread,
                observed_at=min(_utc_timestamp(left.timestamp), _utc_timestamp(right.timestamp)),
            )))
    # A legacy (no DEX) ID cannot select between two different raw-market routes.
    id_counts = Counter(item.id for _, item in items)
    ambiguous_ids = {key for key, count in id_counts.items() if count > 1}
    if ambiguous_ids:
        warnings.extend(
            f"{item.symbol} {_market_key(item.buy_leg)} → {_market_key(item.sell_leg)} 对应多个同 ID 原始市场，未预建"
            for _, item in items if item.id in ambiguous_ids
        )
        items = [(strength, item) for strength, item in items if item.id not in ambiguous_ids]
    items.sort(key=lambda item: item[0], reverse=True)
    return AstroPreaddPreview(
        items=[item for _, item in items[:50]],
        total_matches=len(items),
        warnings=warnings,
    )


class AstroPreaddService:
    def __init__(
        self,
        store,
        settings_repo,
        astro_service: AstroAlertService,
        alert_sender: Callable[[str], Awaitable[None]] | None = None,
    ):
        self.store = store
        self.settings_repo = settings_repo
        self.astro_service = astro_service
        self.alert_sender = alert_sender
        self._lock = asyncio.Lock()

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        last_run = 0.0
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=10)
            except TimeoutError:
                pass
            if stop_event.is_set():
                return
            try:
                settings = await self.settings_repo.get_astro_preadd_settings()
                if settings.enabled and monotonic() - last_run >= settings.scan_interval_seconds:
                    last_run = monotonic()
                    result = await self.run()
                    if result.attempted:
                        logger.info(
                            "Astro preadd: attempted=%s created=%s failed=%s",
                            result.attempted, result.created, result.failed,
                        )
            except Exception:  # Monitoring must survive a failed cycle.
                logger.exception("Astro preadd cycle failed")

    async def preview(self, settings: AstroPreaddSettings | None = None) -> AstroPreaddPreview:
        config = settings or await self.settings_repo.get_astro_preadd_settings()
        risk = await self.settings_repo.get_risk_settings()
        preview = find_preadd_candidates(
            filter_markets(self.store.get_all_markets(), risk),
            config,
            open_gate_index=getattr(self.astro_service, "open_gate_index", None),
            astro_card_gate_monitor=getattr(self.astro_service, "gate_monitor", None),
        )
        ignored = sorted(set(config.exchanges) & ignored_exchange_set(risk))
        if ignored:
            preview.warnings.insert(0, f"全局忽略交易所未参与预建：{'、'.join(ignored)}")
        return preview

    async def run(
        self,
        candidate_ids: list[str] | None = None,
        card_variant: AstroCardVariant | None = None,
    ) -> AstroPreaddRunResult:
        async with self._lock:
            config = await self.settings_repo.get_astro_preadd_settings()
            preview = await self.preview(config)
            selected = (
                [item for item in preview.items if item.id in set(candidate_ids)]
                if candidate_ids is not None else preview.items
            )
            selected = selected[:config.max_routes_per_run]
            result = AstroPreaddRunResult(warnings=list(preview.warnings))
            if not selected:
                result.warnings.append("没有满足条件且两边行情新鲜的交易对")
                return result
            if self.astro_service.settings.astro_dry_run_only:
                result.warnings.append("Astro dry-run 开启，未写入卡片")
                return result
            card_settings = await self.settings_repo.get_astro_card_settings()
            if card_variant is not None:
                card_settings = card_settings.model_copy(update={"card_variant": card_variant})
            for item in selected:
                fresh = await self.preview(config)
                fresh_item = next(
                    (candidate for candidate in fresh.items if candidate.id == item.id
                     and _market_key(candidate.buy_leg) == _market_key(item.buy_leg)
                     and _market_key(candidate.sell_leg) == _market_key(item.sell_leg)
                     and candidate.buy_leg.price_multiplier == item.buy_leg.price_multiplier
                     and candidate.sell_leg.price_multiplier == item.sell_leg.price_multiplier),
                    None,
                )
                if fresh_item is None:
                    result.skipped += 1
                    result.results.append(f"{item.symbol} 信号已消失或交易所被忽略，未预建")
                    continue
                item = fresh_item
                by_market: dict[tuple[str, str | None, str | None], MarketSnapshot] = {}
                for market in self.store.get_all_markets():
                    if market.market_type != MarketType.FUTURE or market.symbol != item.symbol:
                        continue
                    key = _market_key(market)
                    previous = by_market.get(key)
                    if previous is None or _utc_timestamp(market.timestamp) > _utc_timestamp(previous.timestamp):
                        by_market[key] = market
                buy = by_market.get(_market_key(item.buy_leg))
                sell = by_market.get(_market_key(item.sell_leg))
                if (buy is None or sell is None
                        or buy.symbol_alias_price_multiplier != item.buy_leg.price_multiplier
                        or sell.symbol_alias_price_multiplier != item.sell_leg.price_multiplier):
                    result.skipped += 1
                    result.results.append(f"{item.symbol} 行情已变化，未预建")
                    continue
                observed = datetime.now(UTC)
                if any((observed - _utc_timestamp(market.timestamp)).total_seconds() > config.stale_after_seconds for market in (buy, sell)):
                    result.skipped += 1
                    result.results.append(f"{item.symbol} 行情已过期，未预建")
                    continue
                opportunity = Opportunity(
                    id=f"astro-preadd:{item.id}", type=OpportunityType.FF, symbol=item.symbol,
                    buy_exchange=buy.exchange, buy_market_type=MarketType.FUTURE,
                    buy_raw_symbol=buy.raw_symbol, buy_dex=_effective_dex(buy),
                    buy_price_multiplier=buy.symbol_alias_price_multiplier, sell_exchange=sell.exchange,
                    sell_market_type=MarketType.FUTURE, sell_raw_symbol=sell.raw_symbol,
                    sell_dex=_effective_dex(sell), sell_price_multiplier=sell.symbol_alias_price_multiplier,
                    open_spread_pct=item.card_open_spread_pct,
                    close_spread_pct=0,
                    fee_adjusted_open_pct=item.card_open_spread_pct,
                    spread_width_pct=abs(item.card_open_spread_pct),
                    buy_bid=buy.bid, buy_ask=buy.ask, sell_bid=sell.bid, sell_ask=sell.ask,
                    buy_volume_24h_usdt=buy.volume_24h_usdt,
                    sell_volume_24h_usdt=sell.volume_24h_usdt,
                    risk_labels=[], last_seen_at=observed,
                )
                action = await self.astro_service.handle_preadd(
                    opportunity,
                    card_settings,
                    allow_reverse_entry=item.entry_mode == "bybit_funding_reverse",
                )
                result.attempted += 1
                result.created += action.status == "created"
                result.skipped += action.status == "skipped"
                result.failed += action.status == "failed"
                result.results.append(f"{item.symbol} {buy.exchange}->{sell.exchange}: {action.message}")
                if action.status == "created" and self.alert_sender is not None:
                    try:
                        await self.alert_sender(build_preadd_created_message(
                            item,
                            item.card_open_spread_pct,
                            action.message,
                        ))
                    except Exception as exc:  # Card creation must not be rolled back by notification failure.
                        logger.exception("Astro preadd creation notification failed")
                        result.warnings.append(f"{item.symbol} 卡片已创建，但飞书通知失败：{exc}")
                if action.status == "failed":
                    break
            return result

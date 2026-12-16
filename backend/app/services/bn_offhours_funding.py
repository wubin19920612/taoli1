"""Read-only Binance TradFi off-hours funding monitor."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from app.db.bn_offhours_funding_repo import (
    BnOffhoursFundingEvent,
    BnOffhoursFundingRepository,
    BnOffhoursFundingState,
)
from app.exchanges.base import ExchangeAdapter, next_aligned_funding_time, utc_now
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.runtime.supervisor import beat
from app.services.ah_close_anchor import sweep_orderbook_notional, sweep_orderbook_qty
from app.services.binance_tradfi_schedule import (
    BinanceTradfiRegime,
    BinanceTradingScheduleCache,
    resolve_binance_tradfi_regime,
)
from app.services.pair_validation import same_asset_eligible, validate_pair
from app.services.snapshot_store import SnapshotStore

if TYPE_CHECKING:
    from app.db.repositories import SettingsRepository
    from app.services.feishu import FeishuNotifier

logger = logging.getLogger(__name__)
NAME = "bn-offhours-funding"
LONG_BN = "LONG_BN_SHORT_PEER"
SHORT_BN = "SHORT_BN_LONG_PEER"


@dataclass(frozen=True)
class BnOffhoursFundingConfig:
    symbols: tuple[str, ...] = ("SKHYNIX", "SAMSUNG", "ZHIPU", "MINIMAX", "ZHONGJI")
    muted_symbols: tuple[str, ...] = ()
    peer_exchanges: tuple[str, ...] = ("okx", "bybit", "bitget", "hyperliquid")
    poll_interval_seconds: float = 30.0
    max_quote_age_seconds: float = 30.0
    min_volume_24h_usdt: float = 1_000_000.0
    min_gross_edge_8h_bps: float = 20.0
    max_bn_abs_funding_8h_bps: float = 50.0
    min_entry_basis_bps: float = 0.0
    entry_lead_minutes: float = 20.0
    hold_horizon_hours: float = 8.0
    confirm_hits: int = 2
    eval_notional_tiers: tuple[float, ...] = (1000.0, 3000.0, 10000.0)
    gate_notional_usdt: float = 3000.0
    maker_hybrid_fee_rt_bps: float = 8.0
    taker_fee_rt_bps: float = 18.0
    max_rt_slippage_bps: float = 15.0
    min_net_edge_bps: float = 8.0
    max_orderbook_age_seconds: float = 15.0
    max_l2_leg_skew_seconds: float = 20.0
    orderbook_timeout_seconds: float = 5.0
    max_l2_checks_per_pair_per_hour: int = 2
    max_l2_http_attempts_per_hour: int = 24
    cooldown_seconds: int = 3600
    rearm_gross_edge_8h_bps: float = 15.0
    escalation_step_bps: float = 10.0
    retention_days: int = 30


def _utc(t: datetime) -> datetime:
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def _upstream_timestamp(leg: MarketSnapshot) -> datetime | None:
    timestamp = leg.book_timestamp or leg.upstream_timestamp
    return _utc(timestamp) if timestamp is not None else None


def _finite(n: float | None) -> bool:
    return n is not None and math.isfinite(n)


def _eligible_pair(bn: MarketSnapshot, peer: MarketSnapshot, now: datetime) -> bool:
    if not same_asset_eligible(bn, peer):
        return False
    if bn.identity_enforced or peer.identity_enforced:
        return validate_pair(bn, peer, now=now).capabilities.same_asset_opportunity
    return True


@dataclass(frozen=True)
class Funding:
    rate_bps: float
    interval_hours: int
    next_time: datetime

    @property
    def normalized(self) -> float:
        return self.rate_bps * (8.0 / self.interval_hours)


def quote_funding(
    leg: MarketSnapshot, now: datetime, cfg: BnOffhoursFundingConfig
) -> Funding | None:
    rate = leg.funding_next_rate_pct
    if rate is None:
        rate = leg.funding_rate_pct
    hours = leg.funding_interval_hours
    if not (
        _finite(leg.bid)
        and _finite(leg.ask)
        and 0 < leg.bid < leg.ask
        and not leg.is_estimated
        and leg.quote_kind != "reference"
        and -5 <= (now - _utc(leg.timestamp)).total_seconds() <= cfg.max_quote_age_seconds
        and _finite(leg.volume_24h_usdt)
        and leg.volume_24h_usdt >= cfg.min_volume_24h_usdt
        and _finite(rate)
        and hours
        and hours > 0
    ):
        return None
    upstream_ts = _upstream_timestamp(leg)
    if upstream_ts is not None and not (
        -5 <= (now - upstream_ts).total_seconds() <= cfg.max_quote_age_seconds
    ):
        return None
    first = leg.funding_next_time
    if first is None and leg.exchange.lower() == "hyperliquid" and hours == 1:
        first = next_aligned_funding_time(now, 1)
    if first is None or _utc(first) < now:
        return None
    funding = Funding(rate * 100.0, hours, _utc(first))
    return funding if math.isfinite(funding.normalized) else None


def settlement_count(funding: Funding, start: datetime, end: datetime, reopen: datetime) -> int:
    """Inclusive lead/horizon boundaries, exclusive official reopen."""
    first = funding.next_time
    last = min(end, reopen - timedelta(microseconds=1))
    if first > last or start > last:
        return 0
    step = timedelta(hours=funding.interval_hours)
    if first < start:
        first += -((first - start) // step) * step
    return max(0, 1 + (last - first) // step)


def entry_basis(short_bid: float, long_ask: float) -> float:
    return 20000.0 * (short_bid - long_ask) / (short_bid + long_ask)


@dataclass(frozen=True)
class Signal:
    direction: str
    gross_edge_8h_bps: float
    entry_basis_bps: float
    hold_funding_bps: float
    bn_count: int
    peer_count: int


def evaluate_funding(
    bn: MarketSnapshot,
    peer: MarketSnapshot,
    bf: Funding,
    pf: Funding,
    now: datetime,
    reopen: datetime,
    cfg: BnOffhoursFundingConfig,
) -> Signal | None:
    gross = abs(bf.normalized - pf.normalized)
    if (
        not math.isfinite(gross)
        or gross == 0
        or gross < cfg.min_gross_edge_8h_bps
        or abs(pf.normalized) <= abs(bf.normalized)
        or abs(bf.normalized) > cfg.max_bn_abs_funding_8h_bps
    ):
        return None
    long_bn = pf.normalized > bf.normalized
    basis = entry_basis(peer.bid, bn.ask) if long_bn else entry_basis(bn.bid, peer.ask)
    if not math.isfinite(basis) or basis < cfg.min_entry_basis_bps:
        return None
    start = now + timedelta(minutes=cfg.entry_lead_minutes)
    end = now + timedelta(hours=cfg.hold_horizon_hours)
    bc, pc = (settlement_count(f, start, end, reopen) for f in (bf, pf))
    long, short = ((bf, bc), (pf, pc)) if long_bn else ((pf, pc), (bf, bc))
    if not ((short[1] and short[0].rate_bps > 0) or (long[1] and long[0].rate_bps < 0)):
        return None
    hold = short[1] * short[0].rate_bps - long[1] * long[0].rate_bps
    if not math.isfinite(hold) or hold - cfg.maker_hybrid_fee_rt_bps < cfg.min_net_edge_bps:
        return None
    return Signal(LONG_BN if long_bn else SHORT_BN, gross, basis, hold, bc, pc)


class RejectedBook(ValueError):
    """Stable reason written to the shadow ledger."""


@dataclass(frozen=True)
class Book:
    bids: list[OrderBookLevel]
    asks: list[OrderBookLevel]

    @property
    def mid(self) -> float:
        return (self.bids[0].price + self.asks[0].price) / 2


def normalize_book(
    snapshot: OrderBookSnapshot,
    leg: MarketSnapshot,
    now: datetime,
    cfg: BnOffhoursFundingConfig,
) -> Book:
    if (
        snapshot.exchange.lower() != leg.exchange.lower()
        or snapshot.market_type != leg.market_type
        or snapshot.raw_symbol != leg.raw_symbol
    ):
        raise RejectedBook("wrong_market")
    if snapshot.timestamp_source != "upstream":
        raise RejectedBook("missing_upstream_time")
    if not -5 <= (now - _utc(snapshot.timestamp)).total_seconds() <= cfg.max_orderbook_age_seconds:
        raise RejectedBook("stale_book")
    # OKX reports contracts. Bitget sizeMultiplier is a lot step, never a contract value.
    if leg.exchange.lower() not in {"binance", "bybit", "hyperliquid", "okx", "bitget"}:
        raise RejectedBook("unsupported_contract_unit")
    size_factor = (
        1.0
        if snapshot.contract_size_applied
        else (leg.contract_size_multiplier if leg.exchange.lower() == "okx" else 1.0)
    )
    if not _finite(size_factor) or size_factor <= 0:
        raise RejectedBook("okx_missing_contract_multiplier")
    m = leg.symbol_alias_price_multiplier
    if not _finite(m) or m <= 0:
        raise RejectedBook("invalid_alias_multiplier")
    fx_bid = fx_ask = 1.0
    if leg.quote_conversion_source:
        fx_bid, fx_ask = leg.quote_conversion_bid, leg.quote_conversion_ask
        if not (_finite(fx_bid) and _finite(fx_ask) and fx_bid > 0 and fx_ask > 0):
            raise RejectedBook("invalid_quote_conversion")

    def side(levels, bids, fx):
        if not levels:
            raise RejectedBook("empty_book")
        result = []
        for level in levels:
            price, size = level.price * m * fx, level.size * size_factor / m
            if not (0 < price < math.inf and 0 < size < math.inf and math.isfinite(price * size)):
                raise RejectedBook("invalid_level")
            if result and (price > result[-1].price if bids else price < result[-1].price):
                raise RejectedBook("unsorted_book")
            result.append(OrderBookLevel(price=price, size=size))
        return result

    book = Book(side(snapshot.bids, True, fx_bid), side(snapshot.asks, False, fx_ask))
    if book.bids[0].price >= book.asks[0].price:
        raise RejectedBook("crossed_book")
    return book


@dataclass(frozen=True)
class Tier:
    notional_usdt: float
    filled_full: bool
    open_long: float | None
    close_long: float | None
    open_short: float | None
    close_short: float | None
    rt_slippage_bps: float | None


def sweep_tier(long: Book, short: Book, notional: float) -> Tier:
    ol = sweep_orderbook_notional(long.asks, notional)
    os = sweep_orderbook_notional(short.bids, notional)
    cl = sweep_orderbook_qty(long.bids, ol.filled_qty)
    cs = sweep_orderbook_qty(short.asks, os.filled_qty)
    full = all(fill.filled_full and fill.vwap for fill in (ol, os, cl, cs))
    slip = None
    if full:
        slip = ((ol.vwap - cl.vwap) / long.mid + (cs.vwap - os.vwap) / short.mid) * 10000
    return Tier(notional, full, ol.vwap, cl.vwap, os.vwap, cs.vwap, slip)


@dataclass(frozen=True)
class Depth:
    reason: str | None
    basis: float | None = None
    tiers: tuple[Tier, ...] = ()
    gate_slip: float | None = None
    maker: float | None = None
    taker: float | None = None
    l2_3k_entry_basis_bps: float | None = None


def evaluate_depth(
    bn: MarketSnapshot,
    peer: MarketSnapshot,
    books: tuple[OrderBookSnapshot, OrderBookSnapshot],
    signal: Signal,
    now: datetime,
    cfg: BnOffhoursFundingConfig,
) -> Depth:
    try:
        b, p = (
            normalize_book(book, leg, now, cfg) for book, leg in zip(books, (bn, peer), strict=True)
        )
    except RejectedBook as exc:
        return Depth(str(exc))
    if (
        abs((_utc(books[0].timestamp) - _utc(books[1].timestamp)).total_seconds())
        > cfg.max_l2_leg_skew_seconds
    ):
        return Depth("book_time_skew")
    long, short = (b, p) if signal.direction == LONG_BN else (p, b)
    basis = entry_basis(short.bids[0].price, long.asks[0].price)
    if not math.isfinite(basis) or basis < cfg.min_entry_basis_bps:
        return Depth("l2_entry_basis", basis)
    notionals = dict.fromkeys((*cfg.eval_notional_tiers, cfg.gate_notional_usdt))
    tiers = {n: sweep_tier(long, short, n) for n in notionals}
    gate_tier = tiers[cfg.gate_notional_usdt]
    gate_basis = (
        entry_basis(gate_tier.open_short, gate_tier.open_long)
        if gate_tier.open_short is not None and gate_tier.open_long is not None
        else None
    )
    slip = gate_tier.rt_slippage_bps
    if slip is None:
        return Depth(
            "insufficient_depth", basis, tuple(tiers.values()), l2_3k_entry_basis_bps=gate_basis
        )
    maker = signal.hold_funding_bps - cfg.maker_hybrid_fee_rt_bps - slip
    taker = signal.hold_funding_bps - cfg.taker_fee_rt_bps - slip
    if not math.isfinite(slip) or slip > cfg.max_rt_slippage_bps:
        reason = "rt_slippage"
    elif maker < cfg.min_net_edge_bps:
        reason = "net_edge_maker"
    else:
        reason = None
    return Depth(reason, basis, tuple(tiers.values()), slip, maker, taker, gate_basis)


@dataclass(frozen=True)
class Candidate:
    pair_id: str
    bn: MarketSnapshot
    peer: MarketSnapshot
    bf: Funding
    pf: Funding
    signal: Signal
    session: datetime
    reopen: datetime
    state: BnOffhoursFundingState | None
    tier: int

    @property
    def event_key(self) -> str:
        return (
            f"{self.pair_id}|{self.signal.direction}|{self.session.isoformat()}|"
            f"{self.bf.next_time.isoformat()}|tier{self.tier}"
        )


def alert_tier(
    state: BnOffhoursFundingState | None,
    signal: Signal,
    window_key: datetime,
    bn_next_time: datetime,
    now: datetime,
    cfg: BnOffhoursFundingConfig,
) -> int | None:
    same_settlement = (
        state is not None
        and state.last_direction == signal.direction
        and state.last_session_start_utc == window_key
        and state.last_bn_funding_next_time == bn_next_time
    )
    if state is None or (state.armed and not same_settlement):
        if state is None or state.cooldown_until is None or now >= state.cooldown_until:
            return 0
    elif (
        state.last_direction == signal.direction
        and state.last_session_start_utc == window_key
        and state.escalation_tier == 0
        and state.last_alert_gross_edge_8h_bps is not None
        and signal.gross_edge_8h_bps >= state.last_alert_gross_edge_8h_bps + cfg.escalation_step_bps
    ):
        return 1
    return None


def alert_text(c: Candidate, depth: Depth, cfg: BnOffhoursFundingConfig) -> str:
    def describe(leg, funding, count, action):
        size_factor = leg.contract_size_multiplier if leg.exchange.lower() == "okx" else 1.0
        return (
            f"{action} {leg.exchange} {leg.raw_symbol}，费率 {funding.rate_bps:g} bp/"
            f"{funding.interval_hours}h，窗口内 {count} 次，24h 成交额 {leg.volume_24h_usdt:,.0f} U，"
            f"每盘口单位 {size_factor:g} 原生 base，价格倍率 {leg.symbol_alias_price_multiplier:g}"
        )

    long_bn = c.signal.direction == LONG_BN
    lines = [
        f"Binance 休市资费{'升级' if c.tier else '提醒'} · {c.bn.symbol}",
        describe(c.bn, c.bf, c.signal.bn_count, "多" if long_bn else "空"),
        describe(c.peer, c.pf, c.signal.peer_count, "空" if long_bn else "多"),
        (
            f"复市 {c.reopen.isoformat()}，8h 毛差 {c.signal.gross_edge_8h_bps:.2f} bp，"
            f"预计持仓资费 {c.signal.hold_funding_bps:.2f} bp（按当前费率推算）"
        ),
        f"L2 入场基差 {depth.basis:.2f} bp，未计入收益",
    ]
    for t in depth.tiers:
        value = f"{t.rt_slippage_bps:.2f} bp" if t.filled_full else "深度不足"
        lines.append(f"{t.notional_usdt / 1000:g}k U 往返滑点 {value}")
        if t.notional_usdt == cfg.gate_notional_usdt:
            lines.append(
                f"开仓 VWAP 多 {t.open_long:g} / 空 {t.open_short:g}，"
                f"模拟平仓 VWAP 多 {t.close_long:g} / 空 {t.close_short:g}"
            )
    lines.extend(
        [
            f"挂单/混合净收益 {depth.maker:.2f} bp（往返费 {cfg.maker_hybrid_fee_rt_bps:g} bp）",
            f"全 Taker 压力情景 {depth.taker:.2f} bp（往返费 {cfg.taker_fee_rt_bps:g} bp）",
        ]
    )
    return "\n".join(lines)


@dataclass(frozen=True)
class Observation:
    direction: str
    session: datetime
    bn_ts: datetime
    peer_ts: datetime
    bn_upstream_ts: datetime | None
    peer_upstream_ts: datetime | None
    hits: int


class BnOffhoursFundingMonitor:
    def __init__(
        self,
        repo: BnOffhoursFundingRepository,
        store: SnapshotStore,
        adapters: dict[str, ExchangeAdapter],
        schedule_cache: BinanceTradingScheduleCache,
        *,
        config: BnOffhoursFundingConfig | None = None,
        notifier: FeishuNotifier | None = None,
        settings_repo: SettingsRepository | None = None,
        notify_enabled: bool = False,
        feishu_live_send_enabled: bool = False,
        schedule_fetcher: Callable[[], Awaitable[dict]] | None = None,
        now_fn: Callable[[], datetime] = utc_now,
    ):
        self.repo = repo
        self.store = store
        self.adapters = adapters
        self.schedule_cache = schedule_cache
        self.config = config or BnOffhoursFundingConfig()
        self.notifier = notifier
        self.settings_repo = settings_repo
        self.notify_enabled = notify_enabled
        self.feishu_live_send_enabled = feishu_live_send_enabled
        self.schedule_fetcher = schedule_fetcher
        self.now_fn = now_fn
        self._observations: dict[str, Observation] = {}
        self._poll_lock = asyncio.Lock()

    async def _routes(self):
        cfg = self.config
        muted = set(cfg.muted_symbols)
        ignored = set()
        if self.settings_repo is not None:
            risk = await self.settings_repo.get_risk_settings()
            ignored.update(x.lower() for x in risk.ignored_exchanges)
            # Current RiskSettings calls its symbol exclusion list excluded_symbols.
            muted.update(getattr(risk, "excluded_symbols", ()))
            muted.update(getattr(risk, "ignored_symbols", ()))
        bases = set(cfg.symbols) - {x.upper().replace("/", "").removesuffix("USDT") for x in muted}
        peers = {ex.lower() for ex in cfg.peer_exchanges} - ignored - {"binance"}
        if "binance" in ignored or not bases or not peers:
            return
        markets = self.store.get_all_markets()
        binance = {
            b: self.store.find_market("binance", MarketType.FUTURE, f"{b}USDT") for b in bases
        }
        for p in markets:
            if (
                p.base not in bases
                or p.exchange.lower() not in peers
                or p.market_type != MarketType.FUTURE
                or p.symbol != f"{p.base}USDT"
                or not p.raw_symbol
            ):
                continue
            b = binance[p.base]
            if b is None or b.base != p.base or b.symbol != p.symbol:
                continue
            if p.exchange.lower() == "hyperliquid" and p.dex:
                raw_dex = p.raw_symbol.split(":", 1)[0] if ":" in p.raw_symbol else "main"
                if raw_dex.lower() != p.dex.lower():
                    continue
            yield (
                f"{p.base.lower()}:binance:{b.raw_symbol}:{p.exchange.lower()}:{p.dex or ''}:{p.raw_symbol}",
                b,
                p,
            )

    async def _candidate(
        self,
        key: str,
        bn: MarketSnapshot,
        peer: MarketSnapshot,
        regime: BinanceTradfiRegime,
        now: datetime,
        observations: dict[str, Observation],
    ) -> Candidate | None:
        cfg = self.config
        if not _eligible_pair(bn, peer, now):
            return None
        state = await self.repo.get_state(key)
        session = regime.session_start_utc
        reopen = regime.next_reopen_utc
        offhours = regime.is_offhours_half_premium
        if regime.status == "ACTIVE_SESSION":
            if state is not None and (not state.armed or state.escalation_tier != 0):
                await self.repo.rearm(state, now, reset_escalation=True)
            return None
        if not offhours or not session or not reopen or reopen <= now:
            return None
        reopen = _utc(reopen)
        # Adjacent NO_TRADING slices share the same continuous off-hours window.
        if (
            state is not None
            and reopen != state.last_session_start_utc
            and (not state.armed or state.escalation_tier != 0)
        ):
            if not await self.repo.rearm(state, now, reset_escalation=True):
                return None
            state = replace(state, armed=True, escalation_tier=0, updated_at=now)
        bf, pf = (quote_funding(leg, now, cfg) for leg in (bn, peer))
        if bf is None or pf is None:
            return None
        if (
            state
            and not state.armed
            and abs(bf.normalized - pf.normalized) < cfg.rearm_gross_edge_8h_bps
        ):
            await self.repo.rearm(state, now, reset_escalation=False)
            return None
        signal = evaluate_funding(bn, peer, bf, pf, now, reopen, cfg)
        if signal is None:
            return None
        old = self._observations.get(key)
        bt, pt = _utc(bn.timestamp), _utc(peer.timestamp)
        bn_up, peer_up = _upstream_timestamp(bn), _upstream_timestamp(peer)
        if old and old.direction == signal.direction and old.session == reopen:
            upstream_pairs = [
                (new, prev)
                for new, prev in ((bn_up, old.bn_upstream_ts), (peer_up, old.peer_upstream_ts))
                if new is not None and prev is not None
            ]
            if (
                bt <= old.bn_ts
                or pt <= old.peer_ts
                or any(new < prev for new, prev in upstream_pairs)
                or (upstream_pairs and not any(new > prev for new, prev in upstream_pairs))
            ):
                observations[key] = old
                return None
            hits = old.hits + 1
        else:
            hits = 1
        observations[key] = Observation(signal.direction, reopen, bt, pt, bn_up, peer_up, hits)
        if hits < cfg.confirm_hits:
            return None
        tier = alert_tier(state, signal, reopen, bf.next_time, now, cfg)
        if tier is None:
            return None
        return Candidate(key, bn, peer, bf, pf, signal, reopen, reopen, state, tier)

    async def poll_once(self, now: datetime | None = None) -> None:
        async with self._poll_lock:
            if self.schedule_fetcher is not None:
                schedule = await self.schedule_cache.ensure_fresh(self.schedule_fetcher)
            else:
                schedule = self.schedule_cache.get_cached()
            at = _utc(now or self.now_fn())
            observations = {}
            candidates = []
            seen = set()
            try:
                async for key, bn, peer in self._routes():
                    if key in seen:
                        continue
                    seen.add(key)
                    regime = resolve_binance_tradfi_regime(bn, schedule, at)
                    c = await self._candidate(key, bn, peer, regime, at, observations)
                    if c is not None:
                        candidates.append(c)
            except Exception:
                self._observations.clear()
                raise
            # Missing, muted or failed routes lose their consecutive hits as well.
            self._observations = observations
            if not candidates:
                return
            cfg = self.config
            counts, used = await self.repo.count_recent_l2_usage(at - timedelta(hours=1))
            # No BN book reuse: exactly two dispatches, charged two attempts apiece.
            attempts = 4
            if used + attempts > cfg.max_l2_http_attempts_per_hour:
                return
            for c in sorted(candidates, key=lambda c: (-c.signal.gross_edge_8h_bps, c.pair_id)):
                if counts.get(c.pair_id, 0) >= cfg.max_l2_checks_per_pair_per_hour:
                    continue
                if any(leg.exchange.lower() not in self.adapters for leg in (c.bn, c.peer)):
                    continue
                check = BnOffhoursFundingEvent(
                    event_key=f"{c.event_key}|L2|{_utc(c.bn.timestamp).isoformat()}|"
                    f"{_utc(c.peer.timestamp).isoformat()}",
                    pair_id=c.pair_id,
                    symbol=c.bn.symbol,
                    event_type="L2_CHECK",
                    created_at=at,
                    direction=c.signal.direction,
                    gross_edge_8h_bps=c.signal.gross_edge_8h_bps,
                    session_start_utc=c.session,
                    next_reopen_utc=c.reopen,
                    bn_funding_next_time=c.bf.next_time,
                    payload_json=json.dumps({"http_attempts": attempts}),
                )
                if await self.repo.reserve_l2_check(
                    check,
                    alert_key=c.event_key,
                    expected_state=c.state,
                    attempts=attempts,
                    pair_limit=cfg.max_l2_checks_per_pair_per_hour,
                    http_limit=cfg.max_l2_http_attempts_per_hour,
                ):
                    await self._check(c, check, now)
                    break

    async def _fetch(self, leg: MarketSnapshot) -> OrderBookSnapshot | None:
        try:
            return await asyncio.wait_for(
                self.adapters[leg.exchange.lower()].fetch_order_book(
                    leg.symbol,
                    leg.market_type,
                    leg.raw_symbol,
                    limit=20,
                ),
                self.config.orderbook_timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001 - adapter errors reject this book.
            logger.warning(
                "%s %s %s book unavailable (%s)",
                NAME,
                leg.exchange,
                leg.raw_symbol,
                type(exc).__name__,
            )
            return None

    async def _check(self, c: Candidate, check: BnOffhoursFundingEvent, fixed_now: datetime | None):
        b, p = await asyncio.gather(self._fetch(c.bn), self._fetch(c.peer))
        now = _utc(fixed_now or self.now_fn())
        cfg = self.config
        latest_bn, latest_peer = (
            self.store.find_market(leg.exchange, leg.market_type, leg.raw_symbol, dex=leg.dex or "")
            for leg in (c.bn, c.peer)
        )
        regime = (
            resolve_binance_tradfi_regime(latest_bn, self.schedule_cache.get_cached(), now)
            if latest_bn is not None
            else None
        )
        if (
            latest_bn is None
            or latest_peer is None
            or not _eligible_pair(latest_bn, latest_peer, now)
            or regime is None
            or not regime.is_offhours_half_premium
            or regime.next_reopen_utc != c.reopen
            or now >= c.reopen
            or (latest_bf := quote_funding(latest_bn, now, cfg)) is None
            or (latest_pf := quote_funding(latest_peer, now, cfg)) is None
        ):
            depth = Depth("quote_or_session_expired")
        else:
            signal = evaluate_funding(
                latest_bn, latest_peer, latest_bf, latest_pf, now, c.reopen, cfg
            )
            if (
                signal is None
                or signal.direction != c.signal.direction
                or latest_bf.next_time != c.bf.next_time
            ):
                depth = Depth("funding_changed_in_flight")
            else:
                c = replace(
                    c, bn=latest_bn, peer=latest_peer, bf=latest_bf, pf=latest_pf, signal=signal
                )
                depth = (
                    Depth("book_unavailable")
                    if b is None or p is None
                    else evaluate_depth(c.bn, c.peer, (b, p), c.signal, now, cfg)
                )

        payload = {
            **asdict(c.signal),
            "reason": depth.reason,
            "l2_entry_basis_bps": depth.basis,
            "l2_3k_entry_basis_bps": depth.l2_3k_entry_basis_bps,
            "tiers": [asdict(t) for t in depth.tiers],
            "l2_check_key": check.event_key,
            "gate_notional_usdt": cfg.gate_notional_usdt,
            "maker_hybrid_fee_rt_bps": cfg.maker_hybrid_fee_rt_bps,
            "taker_fee_rt_bps": cfg.taker_fee_rt_bps,
        }
        for name, leg, f in (("bn", c.bn, c.bf), ("peer", c.peer, c.pf)):
            payload[name] = {
                "exchange": leg.exchange,
                "dex": leg.dex,
                "raw_symbol": leg.raw_symbol,
                "rate_bps": f.rate_bps,
                "interval_hours": f.interval_hours,
                "next_time": f.next_time.isoformat(),
                "volume_24h_usdt": leg.volume_24h_usdt,
                "alias_price_multiplier": leg.symbol_alias_price_multiplier,
                "contract_size_multiplier": leg.contract_size_multiplier,
            }
        event = replace(
            check,
            event_key=c.event_key,
            event_type="ESCALATION" if c.tier else "ALERT",
            created_at=now,
            gross_edge_8h_bps=c.signal.gross_edge_8h_bps,
            hold_funding_bps=c.signal.hold_funding_bps,
            net_edge_maker_bps=depth.maker,
            net_edge_taker_bps=depth.taker,
            rt_slippage_3k_bps=next(
                (t.rt_slippage_bps for t in depth.tiers if t.notional_usdt == 3000), None
            ),
            payload_json=json.dumps(payload, ensure_ascii=False),
        )
        if depth.reason:
            await self.repo.insert_event(
                replace(event, event_key=check.event_key + "|shadow", event_type="SHADOW")
            )
            self._observations.pop(c.pair_id, None)
            return
        live = self.notify_enabled and self.feishu_live_send_enabled and self.notifier is not None
        state = BnOffhoursFundingState(
            c.pair_id,
            armed=False,
            last_direction=c.signal.direction,
            last_session_start_utc=c.session,
            last_bn_funding_next_time=c.bf.next_time,
            last_alert_gross_edge_8h_bps=c.signal.gross_edge_8h_bps,
            last_alert_net_edge_bps=depth.maker,
            last_alert_at=now,
            cooldown_until=now + timedelta(seconds=cfg.cooldown_seconds),
            escalation_tier=c.tier,
            updated_at=now,
        )
        event = replace(
            event,
            notify_required=live,
            delivery_status="delivery_unknown" if live else "skipped",
            delivery_attempts=1 if live else 0,
            delivery_error="in_flight" if live else None,
        )
        if (
            not await self.repo.save_state_and_event(state, event, expected_state=c.state)
            or not live
        ):
            return
        try:
            journal_only = bool(
                getattr(getattr(self.notifier, "config", None), "journal_only", False)
            )
            await self.notifier.send_text(
                alert_text(c, depth, cfg),
                record_mobile=journal_only,
                kind="bn_offhours_funding",
                symbol=c.bn.symbol,
                level="normal",
            )
        except Exception as exc:  # noqa: BLE001 - never retry an ambiguous delivery.
            await self.repo.mark_delivery_unknown(c.event_key, error=type(exc).__name__)
            logger.warning("%s delivery unknown for %s (%s)", NAME, c.event_key, type(exc).__name__)
        else:
            await self.repo.mark_delivered(c.event_key, delivered_at=now)

    async def run(self, stop_event: asyncio.Event) -> None:
        last_cleanup = None
        while not stop_event.is_set():
            ok = False
            try:
                await self.poll_once()
                now = _utc(self.now_fn())
                if last_cleanup != now.date():
                    await self.repo.prune_old_events(
                        now - timedelta(days=self.config.retention_days)
                    )
                    last_cleanup = now.date()
                ok = True
            except Exception as exc:  # noqa: BLE001 - heartbeat even on a failed iteration.
                self._observations.clear()
                logger.warning("%s iteration failed (%s)", NAME, type(exc).__name__)
            beat(NAME, ok)
            if not stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        stop_event.wait(), timeout=self.config.poll_interval_seconds
                    )
                except TimeoutError:
                    pass

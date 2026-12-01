"""休市收盘锚偏离告警与影子观察服务（首期 GIGADEV：Binance 3986.HK ↔ Hyperliquid 603986.SH）。

设计原则：
1. 纯只读观察与告警，不持有任何下单或 Astro 建卡依赖；
2. 闲时零新增外部 REST 请求（直接通过 SnapshotStore.find_market O(1) 读取两腿快照）；
3. 仅在交易日收市后 16:15 CST（避开港股 16:08–16:10 收市竞价）锁实时 BBO 锚；
4. 重启漏锚允许 15m 成交 K 线补锚（kline_fallback），但在未完成 BBO 校准前仅记影子不外发推送（选项 1）；
5. 独立时钟在沪港任一市场最先复市日 09:45–10:00 CST 强制触发离场提醒，断行情亦不漏报。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx

from app.db.ah_close_anchor_repo import (
    AhCloseAnchorEvent,
    AhCloseAnchorRepository,
    AhCloseAnchorState,
)
from app.exchanges.base import next_aligned_funding_time, parse_datetime_ms, parse_float
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.runtime.supervisor import beat
from app.services.feishu import FeishuNotifier
from app.services.market_sessions import (
    CN_HK_TIMEZONE,
    CnHkSessionWindow,
    cn_hk_session_at,
)
from app.services.snapshot_store import SnapshotStore

logger = logging.getLogger(__name__)

_MAX_DELIVERY_ATTEMPTS = 3
_ENTRY_ALERT_STALE_SECONDS = 1800.0
_BACKFILL_RETRY_SECONDS = 600.0
_PRUNE_INTERVAL_SECONDS = 86_400.0
_MAX_CLOCK_SKEW_FUTURE_SECONDS = 5.0
_MAX_ORDERBOOK_AGE_SECONDS = 15.0


@dataclass(frozen=True)
class AhCloseAnchorPairConfig:
    pair_id: str
    display_symbol: str
    leg_a_exchange: str
    leg_a_market_type: MarketType
    leg_a_raw_symbol: str
    leg_a_dex: str | None
    leg_a_underlying: str
    leg_b_exchange: str
    leg_b_market_type: MarketType
    leg_b_raw_symbol: str
    leg_b_dex: str | None
    leg_b_underlying: str
    entry_threshold_pct: float = 2.0
    exit_threshold_pct: float = 0.30
    escalation_step_pct: float = 1.0
    confirm_hits: int = 3
    exit_confirm_hits: int = 2
    cooldown_seconds: int = 3600
    skip_cooldown_seconds: int = 600
    max_anchor_age_hours: float = 96.0
    max_quote_age_seconds: float = 30.0
    max_leg_skew_seconds: float = 20.0
    anchor_max_leg_skew_seconds: float = 5.0
    eval_notional_tiers: tuple[float, ...] = (1000.0, 3000.0, 5000.0)
    gate_notional_usdt: float = 3000.0
    shadow_notional_usdt: float = 1000.0
    taker_fee_rt_pct: float = 0.11
    max_slippage_rt_pct: float = 1.0
    min_net_edge_pct: float = 0.8
    max_funding_drag_ratio: float = 0.5
    max_l2_checks_per_hour: int = 12
    orderbook_timeout_seconds: float = 5.0


def default_ah_close_anchor_pairs() -> list[AhCloseAnchorPairConfig]:
    return [
        AhCloseAnchorPairConfig(
            pair_id="gigadev_bn_hl",
            display_symbol="GIGADEV",
            leg_a_exchange="binance",
            leg_a_market_type=MarketType.FUTURE,
            leg_a_raw_symbol="GIGADEVUSDT",
            leg_a_dex=None,
            leg_a_underlying="3986.HK",
            leg_b_exchange="hyperliquid",
            leg_b_market_type=MarketType.FUTURE,
            leg_b_raw_symbol="xyz:GIGADEV",
            leg_b_dex="xyz",
            leg_b_underlying="603986.SH",
        )
    ]


@dataclass(frozen=True)
class LiveBboCheck:
    ok: bool
    reason: str | None
    quote_time: datetime | None
    mid: float | None
    observed_time: datetime | None = None


@dataclass(frozen=True)
class DepthFillResult:
    filled_full: bool
    target_notional_usdt: float
    filled_notional_usdt: float
    filled_qty: float
    vwap: float | None
    top_price: float | None
    book_total_notional_usdt: float


@dataclass(frozen=True)
class FundingEstimate:
    known: bool
    reason: str | None
    leg_a_rate_pct: float | None
    leg_a_interval_hours: int
    leg_a_interval_fallback: bool
    leg_a_settlements: int
    leg_a_total_pct: float
    leg_b_rate_pct: float | None
    leg_b_settlements: int
    leg_b_total_pct: float
    net_funding_pct: float
    funding_drag_pct: float


@dataclass(frozen=True)
class TierAssessment:
    notional_usdt: float
    filled_full: bool
    entry_vwap_a: float | None
    entry_vwap_b: float | None
    entry_qty_a: float
    entry_qty_b: float
    rt_slip_pct: float | None
    est_net_edge_pct: float | None
    min_side_depth_usdt: float


@dataclass(frozen=True)
class ExecutionAssessment:
    passed: bool
    reject_reasons: tuple[str, ...]
    funding: FundingEstimate
    tiers: dict[float, TierAssessment]
    book_a_bid_depth_usdt: float
    book_a_ask_depth_usdt: float
    book_b_bid_depth_usdt: float
    book_b_ask_depth_usdt: float
    book_a_ts: datetime | None
    book_b_ts: datetime | None
    l2_spread_pct: float | None = None
    l2_diff_pct: float | None = None


@dataclass
class _DebounceTracker:
    direction: int = 0
    hits: int = 0
    last_obs_a: datetime | None = None
    last_obs_b: datetime | None = None
    last_quote_a: datetime | None = None
    last_quote_b: datetime | None = None

    def reset(self) -> None:
        self.direction = 0
        self.hits = 0
        self.last_obs_a = None
        self.last_obs_b = None
        self.last_quote_a = None
        self.last_quote_b = None

    def record(
        self,
        direction: int,
        obs_a: datetime,
        obs_b: datetime,
        quote_a: datetime,
        quote_b: datetime,
    ) -> int:
        if direction != self.direction:
            self.direction = direction
            self.hits = 1
            self.last_obs_a = obs_a
            self.last_obs_b = obs_b
            self.last_quote_a = quote_a
            self.last_quote_b = quote_b
            return self.hits
        # 双腿均须经过新一轮采集观测，且至少有一腿存在新的上游盘口更新时间（允许单边异动，但禁止无上游更新时凭空计次）
        if (
            self.last_obs_a is not None
            and self.last_obs_b is not None
            and self.last_quote_a is not None
            and self.last_quote_b is not None
            and obs_a > self.last_obs_a
            and obs_b > self.last_obs_b
            and (quote_a > self.last_quote_a or quote_b > self.last_quote_b)
        ):
            self.hits += 1
            self.last_obs_a = obs_a
            self.last_obs_b = obs_b
            self.last_quote_a = max(self.last_quote_a, quote_a)
            self.last_quote_b = max(self.last_quote_b, quote_b)
        return self.hits


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def symmetric_spread_pct(price_a: float, price_b: float) -> float:
    """对称相对价差（百分点）：100 * 2 * (A - B) / (A + B)。"""
    if (
        not math.isfinite(price_a)
        or not math.isfinite(price_b)
        or price_a <= 0
        or price_b <= 0
    ):
        raise ValueError("prices must be finite and positive")
    return 100.0 * 2.0 * (price_a - price_b) / (price_a + price_b)


def validate_live_bbo(
    snapshot: MarketSnapshot | None,
    now: datetime,
    max_age_seconds: float,
    *,
    max_book_change_age_seconds: float = 120.0,
) -> LiveBboCheck:
    """校验实时 BBO 合法性：严格拦截 HL 合成参考价（midPx）与陈旧/无上游时间戳报价。

    区分两层时效：
    - snapshot.timestamp（采集轮观测时间）须在 max_age_seconds（默认 30s）内，防止采集停摆或缓存僵死；
    - snapshot.book_timestamp（交易所最近一次盘口变动时间）须在 max_book_change_age_seconds（默认 120s，
      与 HyperliquidBboStream.quote_max_age_seconds 对齐）内，兼容休市清淡盘口静默挂单，避免误杀单边异动。
    """
    if snapshot is None:
        return LiveBboCheck(False, "missing_snapshot", None, None, None)
    if snapshot.is_estimated:
        return LiveBboCheck(False, "estimated_quote", None, None, None)
    est_fields = {f.lower() for f in (snapshot.estimated_fields or ())}
    if est_fields & {"bid", "ask", "bbo"}:
        return LiveBboCheck(False, "estimated_bbo_fields", None, None, None)
    if snapshot.data_source and "reference" in snapshot.data_source.lower():
        return LiveBboCheck(False, "reference_quote", None, None, None)
    bid, ask = snapshot.bid, snapshot.ask
    if (
        not math.isfinite(bid)
        or not math.isfinite(ask)
        or bid <= 0
        or ask <= 0
        or ask < bid
    ):
        return LiveBboCheck(False, "invalid_bid_ask", None, None, None)
    if snapshot.book_timestamp is None or snapshot.quote_time_source not in {"upstream", "ws"}:
        return LiveBboCheck(False, "missing_upstream_book_time", None, None, None)

    now_utc = _as_utc(now)
    observed_ts = _as_utc(snapshot.timestamp)
    obs_age = (now_utc - observed_ts).total_seconds()
    if obs_age < -_MAX_CLOCK_SKEW_FUTURE_SECONDS or obs_age > max_age_seconds:
        return LiveBboCheck(False, f"stale_snapshot:{obs_age:.1f}s", None, None, observed_ts)

    quote_ts = _as_utc(snapshot.book_timestamp)
    book_age = (now_utc - quote_ts).total_seconds()
    if book_age < -_MAX_CLOCK_SKEW_FUTURE_SECONDS or book_age > max_book_change_age_seconds:
        return LiveBboCheck(False, f"stale_quote:{book_age:.1f}s", quote_ts, None, observed_ts)
    return LiveBboCheck(True, None, quote_ts, (bid + ask) / 2.0, observed_ts)


def sweep_orderbook_notional(
    levels: list[OrderBookLevel],
    target_notional_usdt: float,
) -> DepthFillResult:
    """按目标名义金额逐档扫盘，不修改任何全局盘口验证器。"""
    total_book = 0.0
    top_px: float | None = None
    rem = float(target_notional_usdt)
    filled_qty = 0.0
    filled_notional = 0.0
    for lvl in levels:
        px, sz = lvl.price, lvl.size
        if not math.isfinite(px) or not math.isfinite(sz) or px <= 0 or sz <= 0:
            continue
        if top_px is None:
            top_px = px
        lvl_notional = px * sz
        total_book += lvl_notional
        if rem > 1e-9:
            if lvl_notional >= rem:
                filled_qty += rem / px
                filled_notional += rem
                rem = 0.0
            else:
                filled_qty += sz
                filled_notional += lvl_notional
                rem -= lvl_notional
    filled_full = rem <= 1e-6 and filled_qty > 0
    vwap = (filled_notional / filled_qty) if filled_qty > 0 else None
    return DepthFillResult(
        filled_full=filled_full,
        target_notional_usdt=target_notional_usdt,
        filled_notional_usdt=filled_notional,
        filled_qty=filled_qty,
        vwap=vwap,
        top_price=top_px,
        book_total_notional_usdt=total_book,
    )


def sweep_orderbook_qty(
    levels: list[OrderBookLevel],
    target_qty: float,
) -> DepthFillResult:
    """按既有模拟持仓数量反向扫盘估值。"""
    total_book = 0.0
    top_px: float | None = None
    rem = float(target_qty)
    filled_qty = 0.0
    filled_notional = 0.0
    for lvl in levels:
        px, sz = lvl.price, lvl.size
        if not math.isfinite(px) or not math.isfinite(sz) or px <= 0 or sz <= 0:
            continue
        if top_px is None:
            top_px = px
        total_book += px * sz
        if rem > 1e-9:
            take = min(sz, rem)
            filled_qty += take
            filled_notional += take * px
            rem -= take
    filled_full = rem <= 1e-6 and filled_qty > 0
    vwap = (filled_notional / filled_qty) if filled_qty > 0 else None
    return DepthFillResult(
        filled_full=filled_full,
        target_notional_usdt=filled_notional,
        filled_notional_usdt=filled_notional,
        filled_qty=filled_qty,
        vwap=vwap,
        top_price=top_px,
        book_total_notional_usdt=total_book,
    )


def _count_settlements(
    now_utc: datetime,
    deadline_utc: datetime,
    interval_hours: int,
    next_time: datetime | None,
) -> int:
    if deadline_utc <= now_utc or interval_hours <= 0:
        return 0
    step = timedelta(hours=interval_hours)
    if next_time is not None:
        first = _as_utc(next_time)
        while first <= now_utc:
            first += step
    else:
        aligned = next_aligned_funding_time(now_utc, interval_hours)
        if aligned is None:
            return 0
        first = aligned
        while first <= now_utc:
            first += step
    if first > deadline_utc:
        return 0
    return int((deadline_utc - first).total_seconds() // (interval_hours * 3600)) + 1


def estimate_funding_to_deadline(
    leg_a: MarketSnapshot,
    leg_b: MarketSnapshot,
    direction: int,
    now: datetime,
    deadline_utc: datetime,
) -> FundingEstimate:
    """按实际跨越的每个结算点累计至最先复市离场时刻（不截断在 24h）。"""
    now_utc = _as_utc(now)
    dl_utc = _as_utc(deadline_utc)
    rate_a = leg_a.funding_rate_pct
    rate_b = leg_b.funding_rate_pct
    interval_known = bool(leg_a.funding_interval_hours and leg_a.funding_interval_hours > 0)
    interval_a = leg_a.funding_interval_hours if interval_known else 4
    interval_a_fallback = not interval_known

    count_a = _count_settlements(now_utc, dl_utc, interval_a, leg_a.funding_next_time)
    # Hyperliquid 按整点每小时结算，且不借用主 DEX predictedFundings
    count_b = _count_settlements(now_utc, dl_utc, 1, None)

    if (
        rate_a is None
        or not math.isfinite(rate_a)
        or rate_b is None
        or not math.isfinite(rate_b)
        or interval_a_fallback
    ):
        reason = "missing_funding_interval" if interval_a_fallback else "missing_funding_rate"
        return FundingEstimate(
            known=False,
            reason=reason,
            leg_a_rate_pct=rate_a,
            leg_a_interval_hours=interval_a,
            leg_a_interval_fallback=interval_a_fallback,
            leg_a_settlements=count_a,
            leg_a_total_pct=0.0,
            leg_b_rate_pct=rate_b,
            leg_b_settlements=count_b,
            leg_b_total_pct=0.0,
            net_funding_pct=0.0,
            funding_drag_pct=0.0,
        )

    total_a = count_a * rate_a
    total_b = count_b * rate_b
    # 正费率多付空收：direction=+1(多A空B) 净资费 = B总费率 - A总费率
    net_funding = direction * (total_b - total_a)
    drag = max(0.0, -net_funding)
    return FundingEstimate(
        known=True,
        reason=None,
        leg_a_rate_pct=rate_a,
        leg_a_interval_hours=interval_a,
        leg_a_interval_fallback=interval_a_fallback,
        leg_a_settlements=count_a,
        leg_a_total_pct=total_a,
        leg_b_rate_pct=rate_b,
        leg_b_settlements=count_b,
        leg_b_total_pct=total_b,
        net_funding_pct=net_funding,
        funding_drag_pct=drag,
    )


def _validate_orderbook(book: OrderBookSnapshot | None, now_utc: datetime, label: str) -> str | None:
    if book is None or not book.bids or not book.asks:
        return f"{label}_empty_book"
    best_bid = book.bids[0].price
    best_ask = book.asks[0].price
    if (
        not math.isfinite(best_bid)
        or not math.isfinite(best_ask)
        or best_bid <= 0
        or best_ask <= 0
        or best_bid >= best_ask
    ):
        return f"{label}_crossed_book"
    if book.timestamp_source != "upstream":
        return f"{label}_missing_upstream_book_time"
    age = (now_utc - _as_utc(book.timestamp)).total_seconds()
    if age < -_MAX_CLOCK_SKEW_FUTURE_SECONDS or age > _MAX_ORDERBOOK_AGE_SECONDS:
        return f"{label}_stale_book:{age:.1f}s"
    return None


def assess_execution_quality(
    *,
    direction: int,
    book_a: OrderBookSnapshot | None,
    book_b: OrderBookSnapshot | None,
    leg_a: MarketSnapshot,
    leg_b: MarketSnapshot,
    anchor_spread_pct: float,
    now: datetime,
    deadline_utc: datetime,
    cfg: AhCloseAnchorPairConfig,
) -> ExecutionAssessment:
    """并发盘口返回后用最新 L2 重算偏离、同向性、按实际开仓数量反向扫盘滑点与资费门禁。"""
    now_utc = _as_utc(now)
    funding = estimate_funding_to_deadline(leg_a, leg_b, direction, now_utc, deadline_utc)
    reasons: list[str] = []

    err_a = _validate_orderbook(book_a, now_utc, "leg_a")
    err_b = _validate_orderbook(book_b, now_utc, "leg_b")
    if err_a:
        reasons.append(err_a)
    if err_b:
        reasons.append(err_b)

    book_a_bid_depth = sum(l.price * l.size for l in (book_a.bids if book_a else ()))
    book_a_ask_depth = sum(l.price * l.size for l in (book_a.asks if book_a else ()))
    book_b_bid_depth = sum(l.price * l.size for l in (book_b.bids if book_b else ()))
    book_b_ask_depth = sum(l.price * l.size for l in (book_b.asks if book_b else ()))

    if reasons or book_a is None or book_b is None:
        return ExecutionAssessment(
            passed=False,
            reject_reasons=tuple(reasons),
            funding=funding,
            tiers={},
            book_a_bid_depth_usdt=book_a_bid_depth,
            book_a_ask_depth_usdt=book_a_ask_depth,
            book_b_bid_depth_usdt=book_b_bid_depth,
            book_b_ask_depth_usdt=book_b_ask_depth,
            book_a_ts=_as_utc(book_a.timestamp) if book_a else None,
            book_b_ts=_as_utc(book_b.timestamp) if book_b else None,
        )

    l2_skew = abs((_as_utc(book_a.timestamp) - _as_utc(book_b.timestamp)).total_seconds())
    if l2_skew > cfg.max_leg_skew_seconds:
        reasons.append(f"l2_leg_skew:{l2_skew:.1f}s")

    mid_a = (book_a.bids[0].price + book_a.asks[0].price) / 2.0
    mid_b = (book_b.bids[0].price + book_b.asks[0].price) / 2.0
    l2_spread_pct = symmetric_spread_pct(mid_a, mid_b)
    l2_diff_pct = l2_spread_pct - anchor_spread_pct

    # 用最新 L2 重验偏离幅度与方向，防止扫盘期间盘口已回归或反向
    still_valid_dir = (
        (direction == 1 and l2_diff_pct <= -cfg.entry_threshold_pct)
        or (direction == -1 and l2_diff_pct >= cfg.entry_threshold_pct)
    )
    if not still_valid_dir:
        reasons.append(f"l2_reverted_or_flipped:{l2_diff_pct:+.2f}pp")

    tiers: dict[float, TierAssessment] = {}
    all_notional_tiers = sorted({*cfg.eval_notional_tiers, cfg.gate_notional_usdt, cfg.shadow_notional_usdt})

    for notional in all_notional_tiers:
        if direction == 1:
            # 多 A（吃 asks），空 B（吃 bids）；平仓按实际开仓数量反向扫盘
            ent_a = sweep_orderbook_notional(book_a.asks, notional)
            ext_a = sweep_orderbook_qty(book_a.bids, ent_a.filled_qty)
            ent_b = sweep_orderbook_notional(book_b.bids, notional)
            ext_b = sweep_orderbook_qty(book_b.asks, ent_b.filled_qty)
            slip_a = (
                ((ent_a.vwap - mid_a) / mid_a + (mid_a - ext_a.vwap) / mid_a)
                if (ent_a.vwap and ext_a.vwap)
                else None
            )
            slip_b = (
                ((mid_b - ent_b.vwap) / mid_b + (ext_b.vwap - mid_b) / mid_b)
                if (ent_b.vwap and ext_b.vwap)
                else None
            )
            min_side = min(book_a_ask_depth, book_b_bid_depth)
        else:
            # 空 A（吃 bids），多 B（吃 asks）；平仓按实际开仓数量反向扫盘
            ent_a = sweep_orderbook_notional(book_a.bids, notional)
            ext_a = sweep_orderbook_qty(book_a.asks, ent_a.filled_qty)
            ent_b = sweep_orderbook_notional(book_b.asks, notional)
            ext_b = sweep_orderbook_qty(book_b.bids, ent_b.filled_qty)
            slip_a = (
                ((mid_a - ent_a.vwap) / mid_a + (ext_a.vwap - mid_a) / mid_a)
                if (ent_a.vwap and ext_a.vwap)
                else None
            )
            slip_b = (
                ((ent_b.vwap - mid_b) / mid_b + (mid_b - ext_b.vwap) / mid_b)
                if (ent_b.vwap and ext_b.vwap)
                else None
            )
            min_side = min(book_a_bid_depth, book_b_ask_depth)

        filled_full = ent_a.filled_full and ext_a.filled_full and ent_b.filled_full and ext_b.filled_full
        rt_slip_pct = max(0.0, (slip_a + slip_b) * 100.0) if (filled_full and slip_a is not None and slip_b is not None) else None
        est_net = (
            abs(l2_diff_pct) - rt_slip_pct - cfg.taker_fee_rt_pct - funding.funding_drag_pct
            if (rt_slip_pct is not None and funding.known)
            else None
        )
        tiers[notional] = TierAssessment(
            notional_usdt=notional,
            filled_full=filled_full,
            entry_vwap_a=ent_a.vwap,
            entry_vwap_b=ent_b.vwap,
            entry_qty_a=ent_a.filled_qty,
            entry_qty_b=ent_b.filled_qty,
            rt_slip_pct=rt_slip_pct,
            est_net_edge_pct=est_net,
            min_side_depth_usdt=min_side,
        )

    gate_tier = tiers[cfg.gate_notional_usdt]
    if not gate_tier.filled_full:
        reasons.append(f"insufficient_depth_{int(cfg.gate_notional_usdt)}u")
    elif gate_tier.rt_slip_pct is None or gate_tier.rt_slip_pct > cfg.max_slippage_rt_pct:
        reasons.append(f"slippage_too_high:{(gate_tier.rt_slip_pct or 99.0):.2f}%")

    if not funding.known:
        reasons.append(funding.reason or "funding_unknown")
    else:
        if funding.funding_drag_pct > abs(l2_diff_pct) * cfg.max_funding_drag_ratio:
            reasons.append(
                f"funding_drag_too_high:{funding.funding_drag_pct:.2f}%>{abs(l2_diff_pct)*cfg.max_funding_drag_ratio:.2f}%"
            )
        if gate_tier.est_net_edge_pct is not None and gate_tier.est_net_edge_pct < cfg.min_net_edge_pct:
            reasons.append(f"net_edge_too_low:{gate_tier.est_net_edge_pct:.2f}%")

    return ExecutionAssessment(
        passed=not reasons,
        reject_reasons=tuple(reasons),
        funding=funding,
        tiers=tiers,
        book_a_bid_depth_usdt=book_a_bid_depth,
        book_a_ask_depth_usdt=book_a_ask_depth,
        book_b_bid_depth_usdt=book_b_bid_depth,
        book_b_ask_depth_usdt=book_b_ask_depth,
        book_a_ts=_as_utc(book_a.timestamp),
        book_b_ts=_as_utc(book_b.timestamp),
        l2_spread_pct=l2_spread_pct,
        l2_diff_pct=l2_diff_pct,
    )


async def default_fetch_15m_kline_backfill(
    pair: AhCloseAnchorPairConfig,
    kline_close_utc: datetime,
    adapters: dict[str, Any],
    now_utc: datetime,
) -> tuple[float, float] | None:
    """重启漏锚时补采两腿对齐到 kline_close_utc 的已收完、有成交 15m K 线收盘价。"""
    close_utc = _as_utc(kline_close_utc)
    if _as_utc(now_utc) < close_utc:
        return None
    open_ms = int((close_utc - timedelta(minutes=15)).timestamp() * 1000)
    close_ms = int(close_utc.timestamp() * 1000)
    adapter_a = adapters.get(pair.leg_a_exchange)
    adapter_b = adapters.get(pair.leg_b_exchange)
    if adapter_a is None or adapter_b is None:
        return None

    async def _fetch_binance_close() -> float | None:
        url = (
            f"https://fapi.binance.com/fapi/v1/klines"
            f"?symbol={pair.leg_a_raw_symbol}&interval=15m"
            f"&startTime={open_ms}&endTime={close_ms - 1}&limit=5"
        )
        rows = await asyncio.wait_for(adapter_a.get_json(url), timeout=pair.orderbook_timeout_seconds)
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, list) or len(row) < 7:
                continue
            if int(row[0]) != open_ms:
                continue
            vol = parse_float(row[5])
            close_px = parse_float(row[4])
            if vol is not None and vol > 0 and close_px is not None and close_px > 0:
                return close_px
        return None

    async def _fetch_hl_close() -> float | None:
        payload = await asyncio.wait_for(
            adapter_b.post_json(
                "https://api.hyperliquid.xyz/info",
                {
                    "type": "candleSnapshot",
                    "req": {
                        "coin": pair.leg_b_raw_symbol,
                        "interval": "15m",
                        "startTime": open_ms,
                        "endTime": close_ms,
                    },
                },
            ),
            timeout=pair.orderbook_timeout_seconds,
        )
        if not isinstance(payload, list):
            return None
        for bar in payload:
            if not isinstance(bar, dict):
                continue
            if int(bar.get("t", -1)) != open_ms:
                continue
            vol = parse_float(bar.get("v"))
            close_px = parse_float(bar.get("c"))
            if vol is not None and vol > 0 and close_px is not None and close_px > 0:
                return close_px
        return None

    try:
        px_a, px_b = await asyncio.gather(_fetch_binance_close(), _fetch_hl_close())
    except Exception:  # noqa: BLE001
        logger.warning("ah_close_anchor kline backfill failed for %s", pair.pair_id, exc_info=True)
        return None
    if px_a is None or px_b is None:
        return None
    return px_a, px_b


def _fmt_usd(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:.1f}k"
    return f"${value:.0f}"


def _direction_label(pair: AhCloseAnchorPairConfig, direction: int) -> str:
    if direction == 1:
        return f"做多 {pair.leg_a_exchange}:{pair.leg_a_raw_symbol} / 做空 {pair.leg_b_exchange}:{pair.leg_b_raw_symbol}"
    return f"做空 {pair.leg_a_exchange}:{pair.leg_a_raw_symbol} / 做多 {pair.leg_b_exchange}:{pair.leg_b_raw_symbol}"


def build_entry_alert_text(
    pair: AhCloseAnchorPairConfig,
    event_key: str,
    direction: int,
    state: AhCloseAnchorState,
    spread_pct: float,
    diff_pct: float,
    leg_a: MarketSnapshot,
    leg_b: MarketSnapshot,
    assessment: ExecutionAssessment,
    deadline_utc: datetime,
) -> str:
    dl_cst = _as_utc(deadline_utc).astimezone(CN_HK_TIMEZONE).strftime("%Y-%m-%d %H:%M CST")
    anchor_cst = (
        _as_utc(state.anchor_target_at).astimezone(CN_HK_TIMEZONE).strftime("%m-%d %H:%M")
        if state.anchor_target_at
        else (state.anchor_date or "—")
    )
    tier_lines = []
    for notional in pair.eval_notional_tiers:
        t = assessment.tiers.get(notional)
        if t is None:
            continue
        if not t.filled_full:
            tier_lines.append(f"  - ${int(notional)}: 深度不足（较薄侧 {_fmt_usd(t.min_side_depth_usdt)}）")
        else:
            tier_lines.append(
                f"  - ${int(notional)}: A={t.entry_vwap_a:.3f} B={t.entry_vwap_b:.3f} | "
                f"往返滑点 {t.rt_slip_pct:.2f}% | 预估净边际 {t.est_net_edge_pct:+.2f}%"
            )
    f = assessment.funding
    return "\n".join([
        f"【休市错位】{pair.display_symbol} ({event_key})",
        f"方向: {_direction_label(pair, direction)}",
        f"价差: 当前 {spread_pct:+.2f}% | 锚 {state.anchor_spread_pct:+.2f}% ({anchor_cst}, {state.anchor_source}) | 偏离 {diff_pct:+.2f}pp",
        f"行情: BN={leg_a.bid:.3f}/{leg_a.ask:.3f} (24h {_fmt_usd(leg_a.volume_24h_usdt)}) | HL={leg_b.bid:.3f}/{leg_b.ask:.3f} (24h {_fmt_usd(leg_b.volume_24h_usdt)})",
        f"HL整本深度: 买 {_fmt_usd(assessment.book_b_bid_depth_usdt)} / 卖 {_fmt_usd(assessment.book_b_ask_depth_usdt)} | 往返手续费 {pair.taker_fee_rt_pct:.2f}%",
        "分档扫盘估值:",
        *tier_lines,
        f"资费(至最先复市): BN {f.leg_a_rate_pct:+.4f}%×{f.leg_a_settlements}次 | HL {f.leg_b_rate_pct:+.4f}%×{f.leg_b_settlements}次 | 净资费 {f.net_funding_pct:+.2f}% (磨损 {f.funding_drag_pct:.2f}%)",
        f"最晚离场: {dl_cst}（回归≤{pair.exit_threshold_pct:.2f}%或开盘重锚即平；HL逐仓≤2-3x，单腿≤$3k）",
    ])


def build_escalation_alert_text(
    pair: AhCloseAnchorPairConfig,
    event_key: str,
    state: AhCloseAnchorState,
    spread_pct: float,
    diff_pct: float,
) -> str:
    dl_cst = (
        _as_utc(state.exit_deadline_at).astimezone(CN_HK_TIMEZONE).strftime("%Y-%m-%d %H:%M CST")
        if state.exit_deadline_at
        else "—"
    )
    return "\n".join([
        f"【休市错位·偏离扩大】{pair.display_symbol} ({event_key})",
        f"方向: {_direction_label(pair, state.signal_dir or 1)}",
        f"偏离: 首报 {state.entry_diff_pct:+.2f}pp -> 当前 {diff_pct:+.2f}pp（当前价差 {spread_pct:+.2f}%，原锚 {state.episode_anchor_spread_pct:+.2f}%）",
        f"提醒: 本事件仅提示 1 次扩大，注意逐仓风控，最晚离场 {dl_cst}",
    ])


def build_exit_alert_text(
    pair: AhCloseAnchorPairConfig,
    event_key: str,
    event_type: str,
    state: AhCloseAnchorState,
    *,
    diff_pct: float | None,
    shadow_pnl_pct: float | None,
    price_unknown: bool,
    reason_text: str,
) -> str:
    tag = {
        "REVERT_EXIT": "【休市平仓·回归】",
        "OPEN_EXIT": "【休市平仓·开盘重锚】",
        "OVERDUE_EXIT": "【休市平仓·逾期强退】",
    }.get(event_type, "【休市平仓】")
    lines = [
        f"{tag}{pair.display_symbol} ({event_key})",
        f"原方向: {_direction_label(pair, state.signal_dir or 1)} | 入场偏离 {state.entry_diff_pct:+.2f}pp",
        f"离场原因: {reason_text}",
    ]
    if price_unknown:
        lines.append("当前行情/盘口缺失，价格未知（不计已实现收益），请立即人工核对平仓！")
    else:
        diff_str = f"{diff_pct:+.2f}pp" if diff_pct is not None else "—"
        pnl_str = f"{shadow_pnl_pct:+.2f}%" if shadow_pnl_pct is not None else "—"
        lines.append(f"当前偏离: {diff_str} | 影子价格净收益(扣往返费): {pnl_str}")
    return "\n".join(lines)


class AhCloseAnchorMonitor:
    """休市 16:15 收盘锚偏离监控与影子账本服务。"""

    def __init__(
        self,
        repo: AhCloseAnchorRepository,
        store: SnapshotStore,
        adapters: dict[str, Any],
        *,
        notifier: FeishuNotifier | None = None,
        notify_enabled: bool = False,
        feishu_live_send_enabled: bool = False,
        pairs: list[AhCloseAnchorPairConfig] | None = None,
        poll_interval_seconds: float = 15.0,
        sse_extra_holidays: frozenset[date] = frozenset(),
        hkex_extra_holidays: frozenset[date] = frozenset(),
        hkex_extra_half_days: frozenset[date] = frozenset(),
        kline_backfill_fetcher: Callable[
            [AhCloseAnchorPairConfig, datetime, dict[str, Any], datetime],
            Awaitable[tuple[float, float] | None],
        ] | None = None,
    ) -> None:
        self.repo = repo
        self.store = store
        self.adapters = adapters
        self.notifier = notifier
        self.notify_enabled = notify_enabled
        self.feishu_live_send_enabled = feishu_live_send_enabled
        self.pairs = list(pairs) if pairs is not None else default_ah_close_anchor_pairs()
        self.poll_interval_seconds = max(5.0, float(poll_interval_seconds))
        self.sse_extra_holidays = sse_extra_holidays
        self.hkex_extra_holidays = hkex_extra_holidays
        self.hkex_extra_half_days = hkex_extra_half_days
        self._kline_backfill_fetcher = kline_backfill_fetcher or default_fetch_15m_kline_backfill

        self._entry_debounce: dict[str, _DebounceTracker] = {}
        self._exit_debounce: dict[str, _DebounceTracker] = {}
        self._escalation_debounce: dict[str, _DebounceTracker] = {}
        self._last_backfill_attempt: dict[tuple[str, str], datetime] = {}
        self._skip_cooldown_until: dict[str, datetime] = {}
        self._l2_check_times: dict[str, deque[datetime]] = {}
        self._retry_after: dict[str, datetime] = {}
        self._last_prune_at: datetime | None = None

    def _session_at(self, now_utc: datetime) -> CnHkSessionWindow:
        return cn_hk_session_at(
            now_utc,
            sse_extra_holidays=self.sse_extra_holidays,
            hkex_extra_holidays=self.hkex_extra_holidays,
            hkex_extra_half_days=self.hkex_extra_half_days,
        )

    def _can_send_live(self) -> bool:
        return bool(self.notify_enabled and self.feishu_live_send_enabled and self.notifier is not None)

    def _l2_budget_available(self, pair: AhCloseAnchorPairConfig, now_utc: datetime) -> bool:
        q = self._l2_check_times.setdefault(pair.pair_id, deque())
        cutoff = now_utc - timedelta(hours=1)
        while q and q[0] < cutoff:
            q.popleft()
        return len(q) < pair.max_l2_checks_per_hour

    def _record_l2_check(self, pair: AhCloseAnchorPairConfig, now_utc: datetime) -> None:
        q = self._l2_check_times.setdefault(pair.pair_id, deque())
        q.append(now_utc)

    async def _fetch_pair_orderbooks(
        self, pair: AhCloseAnchorPairConfig
    ) -> tuple[OrderBookSnapshot | None, OrderBookSnapshot | None]:
        adapter_a = self.adapters.get(pair.leg_a_exchange)
        adapter_b = self.adapters.get(pair.leg_b_exchange)
        if adapter_a is None or adapter_b is None:
            return None, None

        async def _safe_fetch(adapter: Any, mt: MarketType, raw: str) -> OrderBookSnapshot | None:
            try:
                return await asyncio.wait_for(
                    adapter.fetch_order_book(f"{pair.display_symbol}/USDT", mt, raw, limit=20),
                    timeout=pair.orderbook_timeout_seconds,
                )
            except Exception:  # noqa: BLE001
                logger.warning("ah_close_anchor orderbook fetch failed for %s:%s", adapter.name, raw, exc_info=True)
                return None

        book_a, book_b = await asyncio.gather(
            _safe_fetch(adapter_a, pair.leg_a_market_type, pair.leg_a_raw_symbol),
            _safe_fetch(adapter_b, pair.leg_b_market_type, pair.leg_b_raw_symbol),
        )
        return book_a, book_b

    async def _process_pending_deliveries(
        self, pair: AhCloseAnchorPairConfig, session: CnHkSessionWindow, now_utc: datetime
    ) -> None:
        if not self._can_send_live():
            return
        pending = await self.repo.list_pending_deliveries(pair_id=pair.pair_id, limit=20)
        if not pending:
            return
        # 优先投递离场事件，避免旧入场重试阻塞开盘/回归离场提醒
        exit_types = {"OPEN_EXIT", "OVERDUE_EXIT", "REVERT_EXIT"}
        pending.sort(key=lambda e: (0 if e.event_type in exit_types else 1, e.created_at or now_utc))
        cur_state = await self.repo.get_state(pair.pair_id)

        for event in pending:
            retry_at = self._retry_after.get(event.event_key)
            if retry_at is not None and now_utc < retry_at:
                continue
            if event.delivery_attempts >= _MAX_DELIVERY_ATTEMPTS:
                await self.repo.update_delivery_status(
                    event.event_key,
                    status="abandoned",
                    attempts=event.delivery_attempts,
                    error=event.delivery_error or "max_attempts_reached",
                )
                continue
            # 入场/升级重试前核对 episode 仍活跃且未跨入竞价或开盘时段
            if event.event_type in {"ENTRY_SIGNAL", "ESCALATION"}:
                if (
                    cur_state is None
                    or cur_state.state != "ALERTED"
                    or cur_state.episode_id != event.episode_id
                ):
                    await self.repo.update_delivery_status(
                        event.event_key,
                        status="skipped",
                        attempts=event.delivery_attempts,
                        error="episode_already_closed",
                    )
                    continue
                age = (now_utc - _as_utc(event.created_at)).total_seconds() if event.created_at else 0.0
                if session.phase in {"MARKET_OPEN", "OPEN_EXIT", "PRE_OPEN_SHADOW"} or age > _ENTRY_ALERT_STALE_SECONDS:
                    await self.repo.update_delivery_status(
                        event.event_key,
                        status="skipped",
                        attempts=event.delivery_attempts,
                        error="expired_or_non_strict_window",
                    )
                    continue
            try:
                payload = json.loads(event.payload_json)
            except ValueError:
                payload = {}
            text = str(payload.get("alert_text") or "").strip()
            if not text:
                await self.repo.update_delivery_status(
                    event.event_key,
                    status="skipped",
                    attempts=event.delivery_attempts,
                    error="empty_alert_text",
                )
                continue

            # 发送前原子认领并先落库为 delivery_unknown，防止进程崩溃或并发重复发送
            claimed = await self.repo.claim_delivery_attempt(
                event.event_key, expected_attempts=event.delivery_attempts
            )
            if not claimed:
                continue
            next_attempts = event.delivery_attempts + 1
            try:
                assert self.notifier is not None
                await self.notifier.send_text(
                    text,
                    kind="spread",
                    symbol=pair.display_symbol,
                    level="normal",
                )
            except (TimeoutError, httpx.TimeoutException, httpx.ReadError) as exc:
                # 结果未知：保持 delivery_unknown，禁止自动重发
                await self.repo.update_delivery_status(
                    event.event_key,
                    status="delivery_unknown",
                    attempts=next_attempts,
                    error=f"{type(exc).__name__}",
                )
                self._retry_after.pop(event.event_key, None)
            except Exception as exc:  # noqa: BLE001
                terminal = next_attempts >= _MAX_DELIVERY_ATTEMPTS
                await self.repo.update_delivery_status(
                    event.event_key,
                    status="abandoned" if terminal else "failed",
                    attempts=next_attempts,
                    error=f"{type(exc).__name__}: {str(exc)[:180]}",
                )
                if not terminal:
                    backoff = 30.0 * (4 ** (next_attempts - 1))
                    self._retry_after[event.event_key] = now_utc + timedelta(seconds=backoff)
            else:
                await self.repo.update_delivery_status(
                    event.event_key,
                    status="sent",
                    attempts=next_attempts,
                    error=None,
                    delivered_at=now_utc,
                )
                self._retry_after.pop(event.event_key, None)

    async def _compute_exit_valuation(
        self,
        pair: AhCloseAnchorPairConfig,
        state: AhCloseAnchorState,
        now_utc: datetime,
    ) -> tuple[bool, float | None, float | None, dict[str, Any]]:
        """拉取双腿反向盘口按原模拟数量估值（统一受每小时 L2 预算约束）；断行情/超预算返回 price_unknown=True。"""
        if not self._l2_budget_available(pair, now_utc):
            return True, None, None, {"price_unknown_reasons": ["l2_budget_exhausted"]}
        self._record_l2_check(pair, now_utc)
        book_a, book_b = await self._fetch_pair_orderbooks(pair)
        err_a = _validate_orderbook(book_a, now_utc, "leg_a")
        err_b = _validate_orderbook(book_b, now_utc, "leg_b")
        if err_a or err_b or book_a is None or book_b is None:
            return True, None, None, {"price_unknown_reasons": [r for r in (err_a, err_b) if r]}

        mid_a = (book_a.bids[0].price + book_a.asks[0].price) / 2.0
        mid_b = (book_b.bids[0].price + book_b.asks[0].price) / 2.0
        cur_spread = symmetric_spread_pct(mid_a, mid_b)
        cur_diff = (
            cur_spread - state.episode_anchor_spread_pct
            if state.episode_anchor_spread_pct is not None
            else None
        )
        qty_a = state.entry_sim_qty_a or 0.0
        qty_b = state.entry_sim_qty_b or 0.0
        entry_vwap_a = state.entry_leg_a_vwap
        entry_vwap_b = state.entry_leg_b_vwap
        direction = state.signal_dir or 1

        if qty_a <= 0 or qty_b <= 0 or not entry_vwap_a or not entry_vwap_b:
            return True, cur_diff, None, {"price_unknown_reasons": ["missing_entry_vwap"]}

        if direction == 1:
            # 原多 A 空 B → 平仓卖 A（吃 bids）、买 B（吃 asks）
            fill_a = sweep_orderbook_qty(book_a.bids, qty_a)
            fill_b = sweep_orderbook_qty(book_b.asks, qty_b)
        else:
            fill_a = sweep_orderbook_qty(book_a.asks, qty_a)
            fill_b = sweep_orderbook_qty(book_b.bids, qty_b)

        if not (fill_a.filled_full and fill_b.filled_full and fill_a.vwap and fill_b.vwap):
            return True, cur_diff, None, {"price_unknown_reasons": ["exit_insufficient_depth"]}

        ret_a = (fill_a.vwap - entry_vwap_a) / entry_vwap_a
        ret_b = (fill_b.vwap - entry_vwap_b) / entry_vwap_b
        pnl_pct = direction * (ret_a - ret_b) * 100.0 - pair.taker_fee_rt_pct
        return False, cur_diff, pnl_pct, {
            "exit_vwap_a": fill_a.vwap,
            "exit_vwap_b": fill_b.vwap,
            "exit_spread_pct": cur_spread,
        }

    def _clear_episode_fields(self, state: AhCloseAnchorState, *, new_state: str, cooldown_until: datetime | None, now_utc: datetime) -> AhCloseAnchorState:
        return AhCloseAnchorState(
            pair_id=state.pair_id,
            anchor_date=state.anchor_date,
            anchor_target_at=state.anchor_target_at,
            anchor_captured_at=state.anchor_captured_at,
            anchor_spread_pct=state.anchor_spread_pct,
            anchor_leg_a_mid=state.anchor_leg_a_mid,
            anchor_leg_b_mid=state.anchor_leg_b_mid,
            anchor_source=state.anchor_source,
            state=new_state,
            cooldown_until=cooldown_until,
            updated_at=now_utc,
        )

    async def step(self, now: datetime | None = None) -> None:
        deterministic = now is not None
        now_utc = _as_utc(now or datetime.now(UTC))
        session = self._session_at(now_utc)
        for pair in self.pairs:
            await self._step_pair(pair, session, now_utc, deterministic=deterministic)

    async def _step_pair(
        self,
        pair: AhCloseAnchorPairConfig,
        session: CnHkSessionWindow,
        now_utc: datetime,
        *,
        deterministic: bool = False,
    ) -> None:
        state = await self.repo.get_state(pair.pair_id)
        if state is None:
            state = AhCloseAnchorState(pair_id=pair.pair_id, state="IDLE", updated_at=now_utc)

        # 1) 最高优先级：独立时钟强制离场（排在旧消息投递之前，不受 webhook 阻塞/锚龄/行情断流影响）
        if (
            state.state == "ALERTED"
            and state.exit_deadline_at is not None
            and now_utc >= _as_utc(state.exit_deadline_at)
        ):
            is_overdue = (
                state.hard_deadline_at is not None
                and now_utc > _as_utc(state.hard_deadline_at)
            )
            ev_type = "OVERDUE_EXIT" if is_overdue else "OPEN_EXIT"
            reason = "已超过最先复市硬截止时间（10:00 CST）" if is_overdue else "到达最先复市开盘重锚窗口（09:45 CST）"
            price_unknown, cur_diff, shadow_pnl, detail = await self._compute_exit_valuation(
                pair, state, now_utc
            )
            ep_id = state.episode_id or uuid4().hex[:10]
            event_key = f"{pair.pair_id}:{ep_id}:{ev_type.lower()}"
            notify_req = state.episode_anchor_source == "live_bbo"
            alert_text = build_exit_alert_text(
                pair,
                event_key,
                ev_type,
                state,
                diff_pct=cur_diff,
                shadow_pnl_pct=shadow_pnl,
                price_unknown=price_unknown,
                reason_text=reason,
            )
            payload = {
                "alert_text": alert_text,
                "price_unknown": price_unknown,
                "shadow_pnl_pct": shadow_pnl,
                "reason": reason,
                **detail,
            }
            if not notify_req:
                payload["shadow_only_reason"] = "kline_fallback_uncalibrated"
            next_state = self._clear_episode_fields(
                state, new_state="IDLE", cooldown_until=None, now_utc=now_utc
            )
            event = AhCloseAnchorEvent(
                event_key=event_key,
                pair_id=pair.pair_id,
                event_type=ev_type,
                episode_id=ep_id,
                direction=state.signal_dir,
                diff_pct=cur_diff,
                spread_pct=detail.get("exit_spread_pct"),
                anchor_spread_pct=state.episode_anchor_spread_pct,
                anchor_source=state.episode_anchor_source,
                payload_json=json.dumps(payload, ensure_ascii=False),
                notify_required=notify_req,
                delivery_status="pending" if notify_req else "skipped",
                created_at=now_utc,
            )
            await self.repo.save_state_and_event(next_state, event)
            await self.repo.cancel_pending_episode_events(pair.pair_id, ep_id)
            self._exit_debounce.pop(pair.pair_id, None)
            self._escalation_debounce.pop(pair.pair_id, None)
            state = next_state

        # 离场时钟落库后再统一推进投递队列（且离场事件优先于旧入场重试）
        await self._process_pending_deliveries(pair, session, now_utc)

        # 读取两腿精确快照（O(1)，零全表复制）
        leg_a = self.store.find_market(
            pair.leg_a_exchange, pair.leg_a_market_type, pair.leg_a_raw_symbol, dex=pair.leg_a_dex
        )
        leg_b = self.store.find_market(
            pair.leg_b_exchange, pair.leg_b_market_type, pair.leg_b_raw_symbol, dex=pair.leg_b_dex
        )
        chk_a = validate_live_bbo(leg_a, now_utc, pair.max_quote_age_seconds)
        chk_b = validate_live_bbo(leg_b, now_utc, pair.max_quote_age_seconds)
        bbo_valid = (
            chk_a.ok
            and chk_b.ok
            and chk_a.mid is not None
            and chk_b.mid is not None
            and chk_a.quote_time is not None
            and chk_b.quote_time is not None
            and chk_a.observed_time is not None
            and chk_b.observed_time is not None
        )
        # 用两腿采集观测时间差衡量同步偏差，避免休市清淡盘口“最近改价时间不同步”误杀单边异动
        leg_skew = (
            abs((chk_a.observed_time - chk_b.observed_time).total_seconds())
            if (chk_a.observed_time and chk_b.observed_time)
            else float("inf")
        )

        # 2) 锁锚 / 重启漏锚补采（当日已锁且来源为 live_bbo 或 kline_fallback 则不可覆盖）
        anchor_locked_for_today = (
            state.anchor_date == session.anchor_date_str
            and state.anchor_source in {"live_bbo", "kline_fallback"}
        )
        if session.phase == "ANCHOR_CAPTURE" and not anchor_locked_for_today:
            target_utc = session.anchor_target_cst.astimezone(UTC)
            window_end_utc = target_utc + timedelta(seconds=120)
            # 严格保持 16:15 下界与双腿上游同步差：盘口时间与观测时间均须落在 [target_utc, target_utc + 120s] 且上游时间差 <= 5s
            quote_skew = (
                abs((chk_a.quote_time - chk_b.quote_time).total_seconds())
                if (chk_a.quote_time and chk_b.quote_time)
                else float("inf")
            )
            anchor_window_ok = (
                bbo_valid
                and leg_skew <= pair.anchor_max_leg_skew_seconds
                and quote_skew <= pair.anchor_max_leg_skew_seconds
                and chk_a.quote_time is not None
                and chk_b.quote_time is not None
                and chk_a.observed_time is not None
                and chk_b.observed_time is not None
                and target_utc <= chk_a.quote_time <= window_end_utc
                and target_utc <= chk_b.quote_time <= window_end_utc
                and target_utc <= chk_a.observed_time <= window_end_utc
                and target_utc <= chk_b.observed_time <= window_end_utc
            )
            anchor_mid_a: float | None = None
            anchor_mid_b: float | None = None
            anchor_payload: dict[str, Any] = {}
            if anchor_window_ok:
                assert chk_a.mid is not None and chk_b.mid is not None
                assert chk_a.quote_time is not None and chk_b.quote_time is not None
                assert chk_a.observed_time is not None and chk_b.observed_time is not None
                anchor_mid_a = chk_a.mid
                anchor_mid_b = chk_b.mid
                anchor_payload = {
                    "capture_method": "snapshot_bbo",
                    "leg_a_mid": chk_a.mid,
                    "leg_b_mid": chk_b.mid,
                    "leg_a_quote_time": chk_a.quote_time.isoformat(),
                    "leg_b_quote_time": chk_b.quote_time.isoformat(),
                    "leg_a_observed_time": chk_a.observed_time.isoformat(),
                    "leg_b_observed_time": chk_b.observed_time.isoformat(),
                    "leg_skew_s": round(leg_skew, 3),
                }
            elif (
                target_utc + timedelta(seconds=30) <= now_utc <= window_end_utc
                and self._l2_budget_available(pair, now_utc)
            ):
                # 16:15:30–16:17:00 仍未从 BBO 缓存集齐 >=16:15 改价时间戳时，做一次双腿并发 L2 实盘锚点快照
                self._record_l2_check(pair, now_utc)
                book_a, book_b = await self._fetch_pair_orderbooks(pair)
                l2_now = now_utc if deterministic else datetime.now(UTC)
                if (
                    _validate_orderbook(book_a, l2_now, "leg_a") is None
                    and _validate_orderbook(book_b, l2_now, "leg_b") is None
                    and book_a is not None
                    and book_b is not None
                ):
                    ts_a = _as_utc(book_a.timestamp)
                    ts_b = _as_utc(book_b.timestamp)
                    l2_skew = abs((ts_a - ts_b).total_seconds())
                    if (
                        target_utc <= ts_a <= window_end_utc
                        and target_utc <= ts_b <= window_end_utc
                        and l2_skew <= pair.anchor_max_leg_skew_seconds
                    ):
                        anchor_mid_a = (book_a.bids[0].price + book_a.asks[0].price) / 2.0
                        anchor_mid_b = (book_b.bids[0].price + book_b.asks[0].price) / 2.0
                        anchor_payload = {
                            "capture_method": "l2_orderbook",
                            "leg_a_mid": anchor_mid_a,
                            "leg_b_mid": anchor_mid_b,
                            "leg_a_quote_time": ts_a.isoformat(),
                            "leg_b_quote_time": ts_b.isoformat(),
                            "leg_skew_s": round(l2_skew, 3),
                        }
            if anchor_mid_a is not None and anchor_mid_b is not None:
                anc_spread = symmetric_spread_pct(anchor_mid_a, anchor_mid_b)
                state.anchor_date = session.anchor_date_str
                state.anchor_target_at = target_utc
                state.anchor_captured_at = now_utc
                state.anchor_spread_pct = anc_spread
                state.anchor_leg_a_mid = anchor_mid_a
                state.anchor_leg_b_mid = anchor_mid_b
                state.anchor_source = "live_bbo"
                state.updated_at = now_utc
                ev = AhCloseAnchorEvent(
                    event_key=f"{pair.pair_id}:anchor:{session.anchor_date_str}",
                    pair_id=pair.pair_id,
                    event_type="ANCHOR_LOCKED",
                    spread_pct=anc_spread,
                    anchor_spread_pct=anc_spread,
                    anchor_source="live_bbo",
                    payload_json=json.dumps(anchor_payload),
                    notify_required=False,
                    delivery_status="skipped",
                    created_at=now_utc,
                )
                await self.repo.save_state_and_event(state, ev)
        elif session.phase in {"OFF_HOURS_STRICT", "PRE_OPEN_SHADOW"} and not anchor_locked_for_today:
            bf_key = (pair.pair_id, session.anchor_date_str)
            last_try = self._last_backfill_attempt.get(bf_key)
            if last_try is None or (now_utc - last_try).total_seconds() >= _BACKFILL_RETRY_SECONDS:
                self._last_backfill_attempt[bf_key] = now_utc
                res = await self._kline_backfill_fetcher(
                    pair, session.anchor_kline_close_utc, self.adapters, now_utc
                )
                if res is not None:
                    px_a, px_b = res
                    anc_spread = symmetric_spread_pct(px_a, px_b)
                    state.anchor_date = session.anchor_date_str
                    state.anchor_target_at = session.anchor_target_cst.astimezone(UTC)
                    state.anchor_captured_at = now_utc
                    state.anchor_spread_pct = anc_spread
                    state.anchor_leg_a_mid = px_a
                    state.anchor_leg_b_mid = px_b
                    state.anchor_source = "kline_fallback"
                    state.updated_at = now_utc
                    ev = AhCloseAnchorEvent(
                        event_key=f"{pair.pair_id}:anchor:{session.anchor_date_str}",
                        pair_id=pair.pair_id,
                        event_type="ANCHOR_LOCKED",
                        spread_pct=anc_spread,
                        anchor_spread_pct=anc_spread,
                        anchor_source="kline_fallback",
                        payload_json=json.dumps({
                            "leg_a_close": px_a,
                            "leg_b_close": px_b,
                            "kline_close_utc": session.anchor_kline_close_utc.isoformat(),
                            "shadow_only_reason": "kline_fallback_uncalibrated",
                        }),
                        notify_required=False,
                        delivery_status="skipped",
                        created_at=now_utc,
                    )
                    await self.repo.save_state_and_event(state, ev)
                elif state.anchor_date != session.anchor_date_str or state.anchor_source != "anchor_missing":
                    state.anchor_date = session.anchor_date_str
                    state.anchor_target_at = session.anchor_target_cst.astimezone(UTC)
                    state.anchor_captured_at = now_utc
                    state.anchor_spread_pct = None
                    state.anchor_leg_a_mid = None
                    state.anchor_leg_b_mid = None
                    state.anchor_source = "anchor_missing"
                    state.updated_at = now_utc
                    ev = AhCloseAnchorEvent(
                        event_key=f"{pair.pair_id}:anchor_missing:{session.anchor_date_str}",
                        pair_id=pair.pair_id,
                        event_type="ANCHOR_MISSING",
                        anchor_source="anchor_missing",
                        payload_json=json.dumps({
                            "kline_close_utc": session.anchor_kline_close_utc.isoformat(),
                        }),
                        notify_required=False,
                        delivery_status="skipped",
                        created_at=now_utc,
                    )
                    await self.repo.save_state_and_event(state, ev)

        # 3) COOLDOWN 到期恢复
        if state.state == "COOLDOWN" and (
            state.cooldown_until is None or now_utc >= _as_utc(state.cooldown_until)
        ):
            state = self._clear_episode_fields(state, new_state="IDLE", cooldown_until=None, now_utc=now_utc)
            await self.repo.save_state_and_event(state, None)

        # 以下状态推进均需要双腿合法实时 BBO
        if not bbo_valid or leg_skew > pair.max_leg_skew_seconds:
            self._entry_debounce.setdefault(pair.pair_id, _DebounceTracker()).reset()
            self._exit_debounce.setdefault(pair.pair_id, _DebounceTracker()).reset()
            self._escalation_debounce.setdefault(pair.pair_id, _DebounceTracker()).reset()
            return

        assert chk_a.mid is not None and chk_b.mid is not None
        assert chk_a.quote_time is not None and chk_b.quote_time is not None
        assert chk_a.observed_time is not None and chk_b.observed_time is not None
        assert leg_a is not None and leg_b is not None
        cur_spread = symmetric_spread_pct(chk_a.mid, chk_b.mid)

        # 4) ALERTED：监控回归平仓与单次偏离扩大升级（始终绑定开仓原锚）
        if state.state == "ALERTED" and state.episode_anchor_spread_pct is not None and state.signal_dir in (1, -1):
            ep_diff = cur_spread - state.episode_anchor_spread_pct
            direction = state.signal_dir
            reverted = (
                (direction == 1 and ep_diff >= -pair.exit_threshold_pct)
                or (direction == -1 and ep_diff <= pair.exit_threshold_pct)
            )
            exit_trk = self._exit_debounce.setdefault(pair.pair_id, _DebounceTracker())
            esc_trk = self._escalation_debounce.setdefault(pair.pair_id, _DebounceTracker())

            if reverted:
                esc_trk.reset()
                hits = exit_trk.record(
                    direction, chk_a.observed_time, chk_b.observed_time, chk_a.quote_time, chk_b.quote_time
                )
                if hits >= pair.exit_confirm_hits:
                    price_unknown, val_diff, shadow_pnl, detail = await self._compute_exit_valuation(
                        pair, state, now_utc
                    )
                    ep_id = state.episode_id or uuid4().hex[:10]
                    event_key = f"{pair.pair_id}:{ep_id}:revert_exit"
                    notify_req = state.episode_anchor_source == "live_bbo"
                    crossed = (direction == 1 and ep_diff > 0) or (direction == -1 and ep_diff < 0)
                    reason = "偏离反向越锚回归" if crossed else f"偏离回归至目标带（≤{pair.exit_threshold_pct:.2f}pp）"
                    alert_text = build_exit_alert_text(
                        pair,
                        event_key,
                        "REVERT_EXIT",
                        state,
                        diff_pct=val_diff if val_diff is not None else ep_diff,
                        shadow_pnl_pct=shadow_pnl,
                        price_unknown=price_unknown,
                        reason_text=reason,
                    )
                    payload = {
                        "alert_text": alert_text,
                        "price_unknown": price_unknown,
                        "shadow_pnl_pct": shadow_pnl,
                        "crossed_anchor": crossed,
                        **detail,
                    }
                    if not notify_req:
                        payload["shadow_only_reason"] = "kline_fallback_uncalibrated"
                    next_state = self._clear_episode_fields(
                        state,
                        new_state="COOLDOWN",
                        cooldown_until=now_utc + timedelta(seconds=pair.cooldown_seconds),
                        now_utc=now_utc,
                    )
                    ev = AhCloseAnchorEvent(
                        event_key=event_key,
                        pair_id=pair.pair_id,
                        event_type="REVERT_EXIT",
                        episode_id=ep_id,
                        direction=direction,
                        diff_pct=ep_diff,
                        spread_pct=cur_spread,
                        anchor_spread_pct=state.episode_anchor_spread_pct,
                        anchor_source=state.episode_anchor_source,
                        payload_json=json.dumps(payload, ensure_ascii=False),
                        notify_required=notify_req,
                        delivery_status="pending" if notify_req else "skipped",
                        created_at=now_utc,
                    )
                    await self.repo.save_state_and_event(next_state, ev)
                    await self.repo.cancel_pending_episode_events(pair.pair_id, ep_id)
                    exit_trk.reset()
                    await self._process_pending_deliveries(pair, session, now_utc)
                return

            exit_trk.reset()
            # 单次同向扩大升级提醒（仅限严格休市窗口、未升级过、同向再扩 >= escalation_step_pct）
            if (
                not state.escalated
                and session.phase == "OFF_HOURS_STRICT"
                and state.entry_diff_pct is not None
            ):
                widened = (
                    (direction == 1 and ep_diff <= state.entry_diff_pct - pair.escalation_step_pct)
                    or (direction == -1 and ep_diff >= state.entry_diff_pct + pair.escalation_step_pct)
                )
                if widened:
                    if (
                        esc_trk.record(
                            direction, chk_a.observed_time, chk_b.observed_time, chk_a.quote_time, chk_b.quote_time
                        )
                        >= pair.exit_confirm_hits
                    ):
                        ep_id = state.episode_id or uuid4().hex[:10]
                        event_key = f"{pair.pair_id}:{ep_id}:escalation"
                        notify_req = state.episode_anchor_source == "live_bbo"
                        alert_text = build_escalation_alert_text(pair, event_key, state, cur_spread, ep_diff)
                        payload = {"alert_text": alert_text}
                        if not notify_req:
                            payload["shadow_only_reason"] = "kline_fallback_uncalibrated"
                        state.escalated = True
                        state.updated_at = now_utc
                        ev = AhCloseAnchorEvent(
                            event_key=event_key,
                            pair_id=pair.pair_id,
                            event_type="ESCALATION",
                            episode_id=ep_id,
                            direction=direction,
                            diff_pct=ep_diff,
                            spread_pct=cur_spread,
                            anchor_spread_pct=state.episode_anchor_spread_pct,
                            anchor_source=state.episode_anchor_source,
                            payload_json=json.dumps(payload, ensure_ascii=False),
                            notify_required=notify_req,
                            delivery_status="pending" if notify_req else "skipped",
                            created_at=now_utc,
                        )
                        await self.repo.save_state_and_event(state, ev)
                        esc_trk.reset()
                        await self._process_pending_deliveries(pair, session, now_utc)
                else:
                    esc_trk.reset()
            return

        # 5) IDLE：休市新机会检测
        entry_trk = self._entry_debounce.setdefault(pair.pair_id, _DebounceTracker())
        if (
            state.state != "IDLE"
            or session.phase not in {"OFF_HOURS_STRICT", "PRE_OPEN_SHADOW"}
            or state.anchor_date != session.anchor_date_str
            or state.anchor_source not in {"live_bbo", "kline_fallback"}
            or state.anchor_spread_pct is None
            or state.anchor_target_at is None
        ):
            entry_trk.reset()
            return

        anchor_age_hours = (now_utc - _as_utc(state.anchor_target_at)).total_seconds() / 3600.0
        if anchor_age_hours > pair.max_anchor_age_hours:
            entry_trk.reset()
            return

        diff_pct = cur_spread - state.anchor_spread_pct
        if abs(diff_pct) < pair.entry_threshold_pct:
            entry_trk.reset()
            return

        direction = 1 if diff_pct <= -pair.entry_threshold_pct else -1
        hits = entry_trk.record(
            direction, chk_a.observed_time, chk_b.observed_time, chk_a.quote_time, chk_b.quote_time
        )
        if hits < pair.confirm_hits:
            return

        # 09:00–09:25 港股竞价期仅记影子不入场、不外发推送
        if session.phase == "PRE_OPEN_SHADOW":
            event_key = f"{pair.pair_id}:pre_open:{session.anchor_date_str}:{direction}"
            ev = AhCloseAnchorEvent(
                event_key=event_key,
                pair_id=pair.pair_id,
                event_type="PRE_OPEN_SHADOW",
                direction=direction,
                diff_pct=diff_pct,
                spread_pct=cur_spread,
                anchor_spread_pct=state.anchor_spread_pct,
                anchor_source=state.anchor_source,
                payload_json=json.dumps({"leg_a_mid": chk_a.mid, "leg_b_mid": chk_b.mid}),
                notify_required=False,
                delivery_status="skipped",
                created_at=now_utc,
            )
            await self.repo.insert_event(ev)
            entry_trk.reset()
            return

        # OFF_HOURS_STRICT：检查风控跳过冷却与每小时 L2 查询预算
        skip_until = self._skip_cooldown_until.get(pair.pair_id)
        if skip_until is not None and now_utc < skip_until:
            return
        if not self._l2_budget_available(pair, now_utc):
            return

        self._record_l2_check(pair, now_utc)
        book_a, book_b = await self._fetch_pair_orderbooks(pair)

        # 扫盘后复核当前时段、锚版本与最新状态，避免跨入竞价或竞态
        after_now = now_utc if deterministic else datetime.now(UTC)
        after_session = self._session_at(after_now)
        if after_session.phase != "OFF_HOURS_STRICT":
            entry_trk.reset()
            return
        latest_state = await self.repo.get_state(pair.pair_id)
        if (
            latest_state is not None
            and (
                latest_state.state != "IDLE"
                or latest_state.anchor_date != state.anchor_date
                or latest_state.anchor_source != state.anchor_source
            )
        ):
            entry_trk.reset()
            return

        deadline_utc = after_session.next_reopen_exit_cst.astimezone(UTC)
        hard_deadline_utc = after_session.next_reopen_hard_deadline_cst.astimezone(UTC)
        assessment = assess_execution_quality(
            direction=direction,
            book_a=book_a,
            book_b=book_b,
            leg_a=leg_a,
            leg_b=leg_b,
            anchor_spread_pct=state.anchor_spread_pct,
            now=after_now,
            deadline_utc=deadline_utc,
            cfg=pair,
        )
        eff_spread_pct = assessment.l2_spread_pct if assessment.l2_spread_pct is not None else cur_spread
        eff_diff_pct = assessment.l2_diff_pct if assessment.l2_diff_pct is not None else diff_pct

        if not assessment.passed:
            bucket = int(after_now.timestamp() // pair.skip_cooldown_seconds)
            ev = AhCloseAnchorEvent(
                event_key=f"{pair.pair_id}:skip:{session.anchor_date_str}:{direction}:{bucket}",
                pair_id=pair.pair_id,
                event_type="SKIP_FILTERED",
                direction=direction,
                diff_pct=eff_diff_pct,
                spread_pct=eff_spread_pct,
                anchor_spread_pct=state.anchor_spread_pct,
                anchor_source=state.anchor_source,
                payload_json=json.dumps({
                    "reject_reasons": list(assessment.reject_reasons),
                    "funding_drag_pct": assessment.funding.funding_drag_pct,
                    "book_b_bid_depth": assessment.book_b_bid_depth_usdt,
                    "book_b_ask_depth": assessment.book_b_ask_depth_usdt,
                }, ensure_ascii=False),
                notify_required=False,
                delivery_status="skipped",
                created_at=after_now,
            )
            await self.repo.insert_event(ev)
            self._skip_cooldown_until[pair.pair_id] = after_now + timedelta(seconds=pair.skip_cooldown_seconds)
            entry_trk.reset()
            return

        # 通过门禁：严格落实用户拍板的【选项 1】—— 仅 live_bbo 锚允许外发推送，kline_fallback 仅记影子
        ep_id = f"{session.anchor_date_str.replace('-', '')}-{uuid4().hex[:6]}"
        event_key = f"{pair.pair_id}:{ep_id}:entry"
        notify_req = state.anchor_source == "live_bbo"
        shadow_tier = assessment.tiers[pair.shadow_notional_usdt]
        alert_text = build_entry_alert_text(
            pair,
            event_key,
            direction,
            state,
            eff_spread_pct,
            eff_diff_pct,
            leg_a,
            leg_b,
            assessment,
            deadline_utc,
        )
        payload: dict[str, Any] = {
            "alert_text": alert_text,
            "gate_notional_usdt": pair.gate_notional_usdt,
            "shadow_notional_usdt": pair.shadow_notional_usdt,
            "funding_net_pct": assessment.funding.net_funding_pct,
            "funding_drag_pct": assessment.funding.funding_drag_pct,
            "leg_a_settlements": assessment.funding.leg_a_settlements,
            "leg_b_settlements": assessment.funding.leg_b_settlements,
            "tiers": {
                str(int(k)): {
                    "filled_full": v.filled_full,
                    "rt_slip_pct": v.rt_slip_pct,
                    "est_net_edge_pct": v.est_net_edge_pct,
                }
                for k, v in assessment.tiers.items()
            },
        }
        if not notify_req:
            payload["shadow_only_reason"] = "kline_fallback_uncalibrated"

        new_state = AhCloseAnchorState(
            pair_id=pair.pair_id,
            anchor_date=state.anchor_date,
            anchor_target_at=state.anchor_target_at,
            anchor_captured_at=state.anchor_captured_at,
            anchor_spread_pct=state.anchor_spread_pct,
            anchor_leg_a_mid=state.anchor_leg_a_mid,
            anchor_leg_b_mid=state.anchor_leg_b_mid,
            anchor_source=state.anchor_source,
            state="ALERTED",
            episode_id=ep_id,
            episode_anchor_date=state.anchor_date,
            episode_anchor_spread_pct=state.anchor_spread_pct,
            episode_anchor_source=state.anchor_source,
            signal_dir=direction,
            entry_diff_pct=eff_diff_pct,
            entry_spread_pct=eff_spread_pct,
            entry_leg_a_mid=chk_a.mid,
            entry_leg_b_mid=chk_b.mid,
            entry_leg_a_vwap=shadow_tier.entry_vwap_a,
            entry_leg_b_vwap=shadow_tier.entry_vwap_b,
            entry_sim_qty_a=shadow_tier.entry_qty_a,
            entry_sim_qty_b=shadow_tier.entry_qty_b,
            entry_opened_at=after_now,
            exit_deadline_at=deadline_utc,
            hard_deadline_at=hard_deadline_utc,
            escalated=False,
            cooldown_until=None,
            updated_at=after_now,
        )
        ev = AhCloseAnchorEvent(
            event_key=event_key,
            pair_id=pair.pair_id,
            event_type="ENTRY_SIGNAL",
            episode_id=ep_id,
            direction=direction,
            diff_pct=eff_diff_pct,
            spread_pct=eff_spread_pct,
            anchor_spread_pct=state.anchor_spread_pct,
            anchor_source=state.anchor_source,
            payload_json=json.dumps(payload, ensure_ascii=False),
            notify_required=notify_req,
            delivery_status="pending" if notify_req else "skipped",
            created_at=after_now,
        )
        await self.repo.save_state_and_event(new_state, ev)
        entry_trk.reset()
        await self._process_pending_deliveries(pair, after_session, after_now)

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            ok = True
            try:
                # 生产循环不传固定 now，确保 L2 扫盘返回后按真实时间复核竞价/窗口边界
                await self.step()
                now_utc = datetime.now(UTC)
                if (
                    self._last_prune_at is None
                    or (now_utc - self._last_prune_at).total_seconds() >= _PRUNE_INTERVAL_SECONDS
                ):
                    await self.repo.prune_old_events(retention_days=90, now=now_utc)
                    self._last_prune_at = now_utc
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 监控异常绝不能中断主服务
                ok = False
                logger.exception("ah_close_anchor monitor loop step failed")
            beat("ah-close-anchor", ok)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval_seconds)
            except TimeoutError:
                pass

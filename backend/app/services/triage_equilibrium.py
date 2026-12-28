"""一屏研判「高盈亏比平衡点与终值资费博弈」纯计算引擎（无网络/DB I/O，单次 < 2ms）。

核心设计原则（L3 终审定稿）：
1. 分所口径连续终值费率包络 + 物理小时非对称衰减（付息 1.0 / 收息向 0）+ 等币量名义本金加权；
2. 统一中点分母 BBO 口径与往返 4 笔手续费，移除盘口宽 0.50% 硬截断，确保保本线与 Astro 清仓线 S_exit* 同源；
3. 未抽稀时间桶统计 + 0.5% 左截断与覆盖度校验（<6h 或 <24 桶禁 ENTER_NOW 与一键预设）+ 双向制度切换；
4. 动态防塌陷 Risk(S)（随 S 创新高单调不降）+ 显式 R_tail + 目标 R:R 单调二分唯一解；
5. 原坐标统一反手独立闭式模型（需真实反向 500U 盘口）+ SF 反向禁推荐 + 快枪档强风控降级 + 不可收敛硬熔断；
6. 同币多所横向 PK 严格准入门禁与正反向联合 baseline 无偏合成。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil, floor, gcd, isfinite, log, sqrt
from typing import TYPE_CHECKING, Any, Callable, Literal, Sequence

if TYPE_CHECKING:
    from app.services.arb_regime_analyzer import RollingPremiumFundingMemory

from app.exchanges.base import next_aligned_funding_time
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AstroCardSettings, FeeSettings, RiskSettings, venues_match_any
from app.services.big_spread_alert import matching_exchange_symbol_mutes, route_is_muted
from app.services.binance_tradfi_schedule import (
    BinanceTradingScheduleSnapshot,
    resolve_binance_tradfi_regime,
)
from app.services.data_filters import ignored_exchange_set
from app.services.funding_formula_families import exchange_funding_profile
from app.services.market_sessions import is_market_snapshot_tradable
from app.services.orderbook_validator import NotionalLadderResult
from app.services.pair_validation import same_asset_eligible, validate_pair
from app.services.semi_signal_engine import BaselineStats, RollingSpreadBaseline, baseline_route_key
from app.services.spread_engine import _has_executable_book, build_directional_opportunity

ALLOWED_TARGET_RR: tuple[float, ...] = (1.5, 2.0, 2.5, 3.0)
DEFAULT_TARGET_RR: float = 2.0
CONSERVATIVE_RR_CAP: float = 3.5
MAX_SANITY_SPREAD_PCT: float = 30.0
DYNAMIC_PRICE_RISK_RATIO: float = 0.20  # 相对走阔缓冲系数，渐近极限 R:R = 5.0 > 3.5
MIN_HISTORY_BUCKETS_RELIABLE: int = 24
MIN_HISTORY_COVERAGE_MINUTES: float = 360.0
TIMELINE_HORIZON_HOURS: int = 8
EVENT_MERGE_TOLERANCE_SECONDS: float = 60.0


def _clamp(value: float, lower: float, upper: float) -> float:
    if not isfinite(value):
        return lower
    if lower > upper:
        return lower
    return min(max(value, lower), upper)


def _finite_or(value: float | None, default: float) -> float:
    if value is None or not isfinite(value):
        return default
    return float(value)


def normalize_target_rr(target_rr: float | None) -> float:
    """将目标盈亏比归一化到白名单 {1.5, 2.0, 2.5, 3.0}（不进底层 evidence 缓存键）。"""
    if target_rr is None or not isfinite(target_rr):
        return DEFAULT_TARGET_RR
    return min(ALLOWED_TARGET_RR, key=lambda v: (abs(v - float(target_rr)), v))


def _percentile(sorted_vals: Sequence[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    idx = (len(sorted_vals) - 1) * _clamp(p, 0.0, 1.0)
    lo = int(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _lcm(a: int, b: int) -> int:
    if a <= 0 or b <= 0:
        return 8
    return abs(a * b) // gcd(a, b)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _leg_fee_pct(fee_settings: FeeSettings, exchange: str, market_type: MarketType) -> float:
    fee_for = getattr(fee_settings, "fee_for", None)
    if callable(fee_for):
        return float(fee_for(exchange, market_type))
    return float(fee_settings.spot_fee_pct if market_type == MarketType.SPOT else fee_settings.future_fee_pct)


def _midpoint_spread_from_prices(buy_px: float, sell_px: float) -> float | None:
    if not (isfinite(buy_px) and isfinite(sell_px) and buy_px > 0 and sell_px > 0):
        return None
    denom = buy_px + sell_px
    if denom <= 0:
        return None
    return 2.0 * (sell_px - buy_px) / denom * 100.0


@dataclass(frozen=True)
class RawSpreadSample:
    """未抽稀的原始价差样本点（时间戳 + open_spread + 可选 close_spread）。"""

    ts_ms: int
    open_spread_pct: float
    close_spread_pct: float | None = None


@dataclass(frozen=True)
class LegFundingProjection:
    """单腿资金费率终值推算与元信息。"""

    exchange: str
    market_type: str
    side: str  # "long" | "short"
    interval_hours: int | None
    next_settlement_at: datetime | None
    minutes_to_settlement: float | None
    progress_ratio: float  # 本周期已流逝比例 alpha in [0, 1]
    reported_rate_pct: float | None
    projected_current_rate_pct: float
    steady_rate_pct: float
    premium_index_pct: float | None
    premium_source: str  # exchange_premium | approx_mark_index | peer_index_fallback | reported_only | spot
    cap_pct: float | None
    floor_pct: float | None
    cap_source: str  # exchange | protocol_default | assumed | spot
    formula_family: str
    current_locked: bool
    twap_ramping_warning: bool
    offhours_half_premium: bool
    near_cap_squeeze: bool
    interval_rebound_warning: bool
    notional_weight: float
    index_price: float | None = None
    mark_price: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchange": self.exchange,
            "market_type": self.market_type,
            "side": self.side,
            "interval_hours": self.interval_hours,
            "next_settlement_ms": int(self.next_settlement_at.timestamp() * 1000) if self.next_settlement_at else None,
            "minutes_to_settlement": round(self.minutes_to_settlement, 1) if self.minutes_to_settlement is not None else None,
            "progress_ratio": round(self.progress_ratio, 3),
            "reported_rate_pct": round(self.reported_rate_pct, 4) if self.reported_rate_pct is not None else None,
            "projected_current_rate_pct": round(self.projected_current_rate_pct, 4),
            "steady_rate_pct": round(self.steady_rate_pct, 4),
            "premium_index_pct": round(self.premium_index_pct, 4) if self.premium_index_pct is not None else None,
            "premium_source": self.premium_source,
            "cap_pct": round(self.cap_pct, 4) if self.cap_pct is not None else None,
            "floor_pct": round(self.floor_pct, 4) if self.floor_pct is not None else None,
            "cap_source": self.cap_source,
            "formula_family": self.formula_family,
            "current_locked": self.current_locked,
            "twap_ramping_warning": self.twap_ramping_warning,
            "offhours_half_premium": self.offhours_half_premium,
            "near_cap_squeeze": self.near_cap_squeeze,
            "interval_rebound_warning": self.interval_rebound_warning,
            "notional_weight": round(self.notional_weight, 4),
            "index_price": self.index_price if (self.index_price is not None and isfinite(self.index_price) and self.index_price > 0) else None,
            "mark_price": self.mark_price if (self.mark_price is not None and isfinite(self.mark_price) and self.mark_price > 0) else None,
        }


@dataclass(frozen=True)
class SettlementEvent:
    """时间轴上的单次离散结算节点。"""

    offset_minutes: float
    at_ms: int
    buy_leg_settled: bool
    sell_leg_settled: bool
    buy_leg_rate_pct: float | None
    sell_leg_rate_pct: float | None
    buy_leg_cf_pct: float
    sell_leg_cf_pct: float
    net_cf_pct: float
    cumulative_net_cf_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "offset_minutes": round(self.offset_minutes, 1),
            "at_ms": self.at_ms,
            "buy_leg_settled": self.buy_leg_settled,
            "sell_leg_settled": self.sell_leg_settled,
            "buy_leg_rate_pct": round(self.buy_leg_rate_pct, 4) if self.buy_leg_rate_pct is not None else None,
            "sell_leg_rate_pct": round(self.sell_leg_rate_pct, 4) if self.sell_leg_rate_pct is not None else None,
            "buy_leg_cf_pct": round(self.buy_leg_cf_pct, 4),
            "sell_leg_cf_pct": round(self.sell_leg_cf_pct, 4),
            "net_cf_pct": round(self.net_cf_pct, 4),
            "cumulative_net_cf_pct": round(self.cumulative_net_cf_pct, 4),
        }


@dataclass(frozen=True)
class EquilibriumPreset:
    """可一键带入 Astro 暂停卡（或只读参考）的策略档位。"""

    key: str  # PRE_SETTLEMENT_SCALP | BALANCED | CONSERVATIVE
    label: str
    target_rr: float | None
    open_spread_pct: float
    close_spread_pct: float
    disable_close: bool
    strategy_intent: str
    breakeven_open_pct: float
    cross_settlement_breakeven_pct: float
    expected_reward_pct: float
    risk_budget_pct: float
    rr_ratio: float | None
    allow_one_click: bool
    disabled_reason: str = ""
    requires_manual_close_ack: bool = False
    manual_close_deadline_ms: int | None = None
    manual_close_deadline_text: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "target_rr": round(self.target_rr, 2) if self.target_rr is not None else None,
            "open_spread_pct": round(self.open_spread_pct, 4),
            "close_spread_pct": round(self.close_spread_pct, 4),
            "disable_close": self.disable_close,
            "strategy_intent": self.strategy_intent,
            "breakeven_open_pct": round(self.breakeven_open_pct, 4),
            "cross_settlement_breakeven_pct": round(self.cross_settlement_breakeven_pct, 4),
            "expected_reward_pct": round(self.expected_reward_pct, 4),
            "risk_budget_pct": round(self.risk_budget_pct, 4),
            "rr_ratio": round(self.rr_ratio, 2) if self.rr_ratio is not None else None,
            "allow_one_click": self.allow_one_click,
            "disabled_reason": self.disabled_reason,
            "requires_manual_close_ack": self.requires_manual_close_ack,
            "manual_close_deadline_ms": self.manual_close_deadline_ms,
            "manual_close_deadline_text": self.manual_close_deadline_text,
            "note": self.note,
        }


@dataclass(frozen=True)
class SpreadRationalityReport:
    """大白话价差合理性账本：无衰减 72h 单遍离散结算模拟结果。"""

    status: Literal["ok", "unavailable"]
    basis: Literal["open_entry", "holding_close"]
    funding_regime: Literal["TAILWIND", "TURNING_TAILWIND", "TURNING_HEADWIND", "HEADWIND", "NEUTRAL"]
    projected_funding_rate_a: float | None
    projected_funding_rate_b: float | None
    steady_funding_rate_a: float | None
    steady_funding_rate_b: float | None
    projected_net_hourly_pct: float | None
    steady_net_hourly_pct: float | None
    funding_drift_warning: bool
    next_settlement_net_cf_pct: float | None
    next_settlement_minutes: float | None
    open_spread_pct: float | None
    close_spread_pct: float | None
    target_close_pct: float | None
    book_width_pct: float
    round_trip_fee_pct: float
    net_tradable_spread_pct: float | None
    holding_unrealized_loss: bool
    index_diff_pct: float | None
    index_divergence_dir: Literal["none", "positive", "negative", "spot_basis"]
    pure_contract_net_spread_pct: float | None
    runway_hours: float | None
    runway_capped: bool
    runway_settlements: int | None
    runway_pure_hours: float | None
    runway_pure_capped: bool
    includes_interval_switch: bool
    interval_switch_note: str
    verdict_code: Literal[
        "DOUBLE_POSITIVE",
        "TAILWIND",
        "NEUTRAL_SAFE",
        "BUFFER_AMPLE",
        "BUFFER_MODERATE",
        "BUFFER_THIN",
        "BREAKEVEN_FIRST_SETTLE",
        "NEGATIVE_NET_SPREAD",
        "TARGET_CLOSE_REACHED",
        "UNAVAILABLE",
    ]
    verdict_label: str
    verdict_tone: Literal["green", "blue", "orange", "red", "default"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "basis": self.basis,
            "funding_regime": self.funding_regime,
            "projected_funding_rate_a": (
                round(self.projected_funding_rate_a, 4)
                if (self.projected_funding_rate_a is not None and isfinite(self.projected_funding_rate_a))
                else None
            ),
            "projected_funding_rate_b": (
                round(self.projected_funding_rate_b, 4)
                if (self.projected_funding_rate_b is not None and isfinite(self.projected_funding_rate_b))
                else None
            ),
            "steady_funding_rate_a": (
                round(self.steady_funding_rate_a, 4)
                if (self.steady_funding_rate_a is not None and isfinite(self.steady_funding_rate_a))
                else None
            ),
            "steady_funding_rate_b": (
                round(self.steady_funding_rate_b, 4)
                if (self.steady_funding_rate_b is not None and isfinite(self.steady_funding_rate_b))
                else None
            ),
            "projected_net_hourly_pct": (
                round(self.projected_net_hourly_pct, 4)
                if (self.projected_net_hourly_pct is not None and isfinite(self.projected_net_hourly_pct))
                else None
            ),
            "steady_net_hourly_pct": (
                round(self.steady_net_hourly_pct, 4)
                if (self.steady_net_hourly_pct is not None and isfinite(self.steady_net_hourly_pct))
                else None
            ),
            "funding_drift_warning": self.funding_drift_warning,
            "next_settlement_net_cf_pct": (
                round(self.next_settlement_net_cf_pct, 4)
                if (self.next_settlement_net_cf_pct is not None and isfinite(self.next_settlement_net_cf_pct))
                else None
            ),
            "next_settlement_minutes": (
                round(self.next_settlement_minutes, 1)
                if (self.next_settlement_minutes is not None and isfinite(self.next_settlement_minutes))
                else None
            ),
            "open_spread_pct": (
                round(self.open_spread_pct, 4)
                if (self.open_spread_pct is not None and isfinite(self.open_spread_pct))
                else None
            ),
            "close_spread_pct": (
                round(self.close_spread_pct, 4)
                if (self.close_spread_pct is not None and isfinite(self.close_spread_pct))
                else None
            ),
            "target_close_pct": (
                round(self.target_close_pct, 4)
                if (self.target_close_pct is not None and isfinite(self.target_close_pct))
                else None
            ),
            "book_width_pct": round(self.book_width_pct, 4),
            "round_trip_fee_pct": round(self.round_trip_fee_pct, 4),
            "net_tradable_spread_pct": (
                round(self.net_tradable_spread_pct, 4)
                if (self.net_tradable_spread_pct is not None and isfinite(self.net_tradable_spread_pct))
                else None
            ),
            "holding_unrealized_loss": self.holding_unrealized_loss,
            "index_diff_pct": (
                round(self.index_diff_pct, 4)
                if (self.index_diff_pct is not None and isfinite(self.index_diff_pct))
                else None
            ),
            "index_divergence_dir": self.index_divergence_dir,
            "pure_contract_net_spread_pct": (
                round(self.pure_contract_net_spread_pct, 4)
                if (self.pure_contract_net_spread_pct is not None and isfinite(self.pure_contract_net_spread_pct))
                else None
            ),
            "runway_hours": (
                round(self.runway_hours, 1)
                if (self.runway_hours is not None and isfinite(self.runway_hours))
                else None
            ),
            "runway_capped": self.runway_capped,
            "runway_settlements": self.runway_settlements,
            "runway_pure_hours": (
                round(self.runway_pure_hours, 1)
                if (self.runway_pure_hours is not None and isfinite(self.runway_pure_hours))
                else None
            ),
            "runway_pure_capped": self.runway_pure_capped,
            "includes_interval_switch": self.includes_interval_switch,
            "interval_switch_note": self.interval_switch_note,
            "verdict_code": self.verdict_code,
            "verdict_label": self.verdict_label,
            "verdict_tone": self.verdict_tone,
        }


@dataclass(frozen=True)
class EquilibriumAnalysis:
    """供推荐器、API 与双端 UI 消费的完整平衡点分析结果。"""

    status: str  # ok | degraded | unavailable
    target_rr: float
    action_zone: str  # ENTER_NOW | WAIT_FOR_EQUILIBRIUM | UNATTRACTIVE
    direction_verdict: str  # CURRENT_BETTER | REVERSE_BETTER | BOTH_VIABLE | NEITHER_ATTRACTIVE
    live_open_spread_pct: float
    live_close_spread_pct: float
    expected_exit_pct: float
    reversion_anchor_open_pct: float
    exit_book_width_pct: float
    breakeven_open_pct: float
    recommended_open_pct: float
    current_reward_pct: float
    current_risk_pct: float
    current_rr: float | None
    recommended_reward_pct: float
    recommended_risk_pct: float
    recommended_rr: float | None
    block_card_creation: bool
    history_reliable: bool
    history_confidence: str  # high | low | censored | unavailable
    coverage_span_minutes: float
    bucket_count: int
    censored_below_pct: float | None
    historical_exceed_ratio_pct: float | None
    regime_shift: str  # NONE | REGIME_SHIFT_ELEVATED_BASIS | REGIME_SHIFT_NORMALIZING
    expected_hold_minutes: float
    worst_hold_minutes: float
    round_trip_fee_pct: float
    open_slippage_pct: float
    close_slippage_pct: float
    total_trade_cost_pct: float
    expected_funding_cost_pct: float
    overrun_funding_risk_pct: float
    tail_risk_pct: float
    buy_leg_funding: LegFundingProjection
    sell_leg_funding: LegFundingProjection
    funding_timeline: tuple[SettlementEvent, ...]
    horizon_summaries: tuple[dict[str, Any], ...]
    presets: tuple[EquilibriumPreset, ...]
    reverse_evaluation: dict[str, Any]
    peer_comparison: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]
    rationale: tuple[str, ...]
    error: str = ""
    transition_comparison: dict[str, Any] | None = None
    spread_rationality: SpreadRationalityReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "target_rr": round(self.target_rr, 2),
            "allowed_target_rr": list(ALLOWED_TARGET_RR),
            "action_zone": self.action_zone,
            "direction_verdict": self.direction_verdict,
            "live_open_spread_pct": round(self.live_open_spread_pct, 4),
            "live_close_spread_pct": round(self.live_close_spread_pct, 4),
            "expected_exit_pct": round(self.expected_exit_pct, 4),
            "reversion_anchor_open_pct": round(self.reversion_anchor_open_pct, 4),
            "exit_book_width_pct": round(self.exit_book_width_pct, 4),
            "breakeven_open_pct": round(self.breakeven_open_pct, 4),
            "recommended_open_pct": round(self.recommended_open_pct, 4),
            "current_reward_pct": round(self.current_reward_pct, 4),
            "current_risk_pct": round(self.current_risk_pct, 4),
            "current_rr": round(self.current_rr, 2) if self.current_rr is not None else None,
            "recommended_reward_pct": round(self.recommended_reward_pct, 4),
            "recommended_risk_pct": round(self.recommended_risk_pct, 4),
            "recommended_rr": round(self.recommended_rr, 2) if self.recommended_rr is not None else None,
            "block_card_creation": self.block_card_creation,
            "history_reliable": self.history_reliable,
            "history_confidence": self.history_confidence,
            "coverage_span_minutes": round(self.coverage_span_minutes, 1),
            "bucket_count": self.bucket_count,
            "censored_below_pct": self.censored_below_pct,
            "historical_exceed_ratio_pct": (
                round(self.historical_exceed_ratio_pct, 1)
                if self.historical_exceed_ratio_pct is not None
                else None
            ),
            "regime_shift": self.regime_shift,
            "expected_hold_minutes": round(self.expected_hold_minutes, 1),
            "worst_hold_minutes": round(self.worst_hold_minutes, 1),
            "cost_breakdown": {
                "round_trip_fee_pct": round(self.round_trip_fee_pct, 4),
                "open_slippage_pct": round(self.open_slippage_pct, 4),
                "close_slippage_pct": round(self.close_slippage_pct, 4),
                "total_trade_cost_pct": round(self.total_trade_cost_pct, 4),
                "expected_funding_cost_pct": round(self.expected_funding_cost_pct, 4),
                "overrun_funding_risk_pct": round(self.overrun_funding_risk_pct, 4),
                "tail_risk_pct": round(self.tail_risk_pct, 4),
            },
            "buy_leg_funding": self.buy_leg_funding.to_dict(),
            "sell_leg_funding": self.sell_leg_funding.to_dict(),
            "funding_timeline": [ev.to_dict() for ev in self.funding_timeline],
            "horizon_summaries": list(self.horizon_summaries),
            "presets": [p.to_dict() for p in self.presets],
            "reverse_evaluation": dict(self.reverse_evaluation),
            "peer_comparison": list(self.peer_comparison),
            "warnings": list(self.warnings),
            "rationale": list(self.rationale),
            "error": self.error,
            "transition_comparison": dict(self.transition_comparison) if self.transition_comparison is not None else None,
            "spread_rationality": self.spread_rationality.to_dict() if self.spread_rationality is not None else None,
        }


def _normalized_leg_price(leg: MarketSnapshot) -> float | None:
    """读取腿的同单位参考中间价（MarketSnapshot 在 symbol_aliases 阶段已完成价格倍率归一，严禁二次缩放）。"""
    mid = 0.5 * (leg.bid + leg.ask)
    if not isfinite(mid) or mid <= 0:
        return None
    return mid


def _notional_weights(buy_leg: MarketSnapshot, sell_leg: MarketSnapshot) -> tuple[float, float]:
    """等币量对冲时按两腿归一参考价计算名义本金权重（P1-4，FR 跨倍率已除 multiplier 归一）。"""
    pb = _normalized_leg_price(buy_leg)
    ps = _normalized_leg_price(sell_leg)
    if pb is None or ps is None or (pb + ps) <= 0:
        return 1.0, 1.0
    pm = 0.5 * (pb + ps)
    return _clamp(pb / pm, 0.5, 1.5), _clamp(ps / pm, 0.5, 1.5)


def _peer_index_median(
    peer_markets: Sequence[MarketSnapshot],
    *,
    target_leg: MarketSnapshot,
) -> float | None:
    """提取同币合法合约所的归一 index_price 中位数作为溢价参考兜底。"""
    vals: list[float] = []
    for m in peer_markets:
        if m.market_type != MarketType.FUTURE:
            continue
        if m.index_price is None or not isfinite(m.index_price) or m.index_price <= 0:
            continue
        if m.exchange.lower() == target_leg.exchange.lower() and m.raw_symbol == target_leg.raw_symbol:
            continue
        vals.append(float(m.index_price))
    if not vals:
        return None
    vals.sort()
    return _percentile(vals, 0.50)


def _resolve_next_settlement(
    leg: MarketSnapshot,
    *,
    now: datetime,
    interval_hours: int,
) -> tuple[datetime, bool]:
    """归一化最近一次即将发生的结算时刻，并识别 OKX next_period 当期已锁死状态。"""
    now_u = _as_utc(now)
    interval_s = max(1, interval_hours) * 3600.0
    ex = leg.exchange.strip().lower()
    is_okx_next_period = (
        ex == "okx"
        and (leg.funding_method or "").strip().lower() == "next_period"
        and leg.funding_rate_pct is not None
    )
    t_next = leg.funding_next_time
    if t_next is None:
        return next_aligned_funding_time(now_u, interval_hours), False
    t_u = _as_utc(t_next)
    diff_s = (t_u - now_u).total_seconds()
    # OKX next_period 下 okx.py 会将 funding_next_time 存为下下期，需减一周期还原当期结算点
    if is_okx_next_period and diff_s > interval_s + 60.0:
        while diff_s > interval_s + 60.0:
            t_u = t_u - timedelta(seconds=interval_s)
            diff_s = (t_u - now_u).total_seconds()
        if diff_s <= 0:
            t_u = t_u + timedelta(seconds=interval_s)
        return t_u, True
    while diff_s <= 0:
        t_u = t_u + timedelta(seconds=interval_s)
        diff_s = (t_u - now_u).total_seconds()
    while diff_s > interval_s + 60.0:
        t_u = t_u - timedelta(seconds=interval_s)
        diff_s = (t_u - now_u).total_seconds()
    if diff_s <= 0:
        t_u = t_u + timedelta(seconds=interval_s)
    return t_u, is_okx_next_period


def _formula_unclamped_steady_rate_pct(
    exchange: str,
    *,
    premium_pct: float,
    interval_hours: int,
    formula_type: str | None = None,
) -> float:
    """按各交易所实盘校验的真实资金费率公式推算未封顶稳态费率（供周期内先加权平均、最后再按上下限封顶）。"""
    ex = exchange.strip().lower()
    if ex == "okx" and (formula_type or "").strip().lower() == "norate":
        # OKX noRate 不加基准利率且不除以 8/N
        return float(premium_pct)
    if ex == "hyperliquid":
        # HL premium 与 0.01% 利率均为 8h 口径，按小时支付必须 /8
        inner = premium_pct + _clamp(0.01 - premium_pct, -0.05, 0.05)
        return inner / 8.0
    # Binance / Bybit / OKX(withRate) / Bitget / Gate 等标准 CEX：
    # 括号内以 8h 基准利率 0.01% 与 ±0.05% 钳位计算后，整体按 (N / 8) 折算至结算周期
    inner = premium_pct + _clamp(0.01 - premium_pct, -0.05, 0.05)
    return inner * (max(1, interval_hours) / 8.0)


def _formula_steady_rate_pct(
    exchange: str,
    *,
    premium_pct: float,
    interval_hours: int,
    floor_pct: float,
    cap_pct: float,
    formula_type: str | None = None,
) -> float:
    """按各交易所真实资金费率公式推算稳态费率（含上下限封顶）。"""
    raw = _formula_unclamped_steady_rate_pct(
        exchange,
        premium_pct=premium_pct,
        interval_hours=interval_hours,
        formula_type=formula_type,
    )
    return _clamp(raw, floor_pct, cap_pct)


def _cashflow_for_side(rate_pct: float, side: str) -> float:
    """单腿现金流符号：做多负费率收钱（-rate），做空正费率收钱（+rate）。"""
    return -rate_pct if side == "long" else rate_pct


def project_leg_funding(
    leg: MarketSnapshot,
    *,
    side: str,
    now: datetime,
    notional_weight: float = 1.0,
    peer_index_median: float | None = None,
    trading_schedule: BinanceTradingScheduleSnapshot | None = None,
    override_premium_pct: float | None = None,
) -> LegFundingProjection:
    """推算单腿本周期终值费率（分所口径 + 平滑连续包络 + 非对称保守上下限）。"""
    ex = leg.exchange.strip().lower()
    profile = exchange_funding_profile(ex)
    if leg.market_type == MarketType.SPOT:
        return LegFundingProjection(
            exchange=ex,
            market_type=leg.market_type.value,
            side=side,
            interval_hours=None,
            next_settlement_at=None,
            minutes_to_settlement=None,
            progress_ratio=0.0,
            reported_rate_pct=0.0,
            projected_current_rate_pct=0.0,
            steady_rate_pct=0.0,
            premium_index_pct=0.0,
            premium_source="spot",
            cap_pct=0.0,
            floor_pct=0.0,
            cap_source="spot",
            formula_family="spot",
            current_locked=True,
            twap_ramping_warning=False,
            offhours_half_premium=False,
            near_cap_squeeze=False,
            interval_rebound_warning=False,
            notional_weight=notional_weight,
            index_price=_normalized_leg_price(leg),
            mark_price=_normalized_leg_price(leg),
        )

    interval_hours = int(leg.funding_interval_hours) if (leg.funding_interval_hours and leg.funding_interval_hours > 0) else 8
    next_at, current_locked = _resolve_next_settlement(leg, now=now, interval_hours=interval_hours)
    rem_seconds = max(0.0, (next_at - _as_utc(now)).total_seconds())
    rem_minutes = rem_seconds / 60.0
    interval_seconds = interval_hours * 3600.0
    alpha = _clamp(1.0 - rem_seconds / interval_seconds, 0.0, 1.0)
    # Binance 1h 实盘接近均匀均值 (alpha^1)，4h/8h 及 Bybit/OKX 为线性递增加权 (alpha^2)
    weight_power = 1.0 if (ex == "binance" and interval_hours == 1) else profile.progress_weight_power
    elapsed_weight = _clamp(alpha ** weight_power, 0.0, 1.0)

    # 按所口径读取当前即将结算期的已报费率（Gate/OKX 绝不误用 next_rate 盖当期）
    if profile.prefer_next_rate_for_current and leg.funding_next_rate_pct is not None and isfinite(leg.funding_next_rate_pct):
        reported = float(leg.funding_next_rate_pct)
    elif leg.funding_rate_pct is not None and isfinite(leg.funding_rate_pct):
        reported = float(leg.funding_rate_pct)
    elif leg.funding_next_rate_pct is not None and isfinite(leg.funding_next_rate_pct):
        reported = float(leg.funding_next_rate_pct)
    else:
        reported = None

    # 溢价指数与诚实来源标注（P1-8）；若上游已做 HL 短窗中位数去噪则以 override_premium_pct 同源覆盖
    premium_pct: float | None = None
    premium_source = "reported_only"
    if override_premium_pct is not None and isfinite(override_premium_pct):
        premium_pct = float(override_premium_pct)
        if leg.premium_index_pct is not None and isfinite(leg.premium_index_pct):
            premium_source = "exchange_premium"
        elif (
            leg.mark_price is not None
            and leg.index_price is not None
            and isfinite(leg.mark_price)
            and isfinite(leg.index_price)
            and leg.index_price > 0
        ):
            premium_source = "approx_mark_index"
        else:
            premium_source = "exchange_premium"
    elif leg.premium_index_pct is not None and isfinite(leg.premium_index_pct):
        premium_pct = float(leg.premium_index_pct)
        premium_source = "exchange_premium"
    elif (
        leg.mark_price is not None
        and leg.index_price is not None
        and isfinite(leg.mark_price)
        and isfinite(leg.index_price)
        and leg.index_price > 0
    ):
        premium_pct = (leg.mark_price - leg.index_price) / leg.index_price * 100.0
        premium_source = "approx_mark_index"
    elif peer_index_median is not None and isfinite(peer_index_median) and peer_index_median > 0:
        norm_mid = _normalized_leg_price(leg)
        if norm_mid is not None:
            premium_pct = (norm_mid - peer_index_median) / peer_index_median * 100.0
            premium_source = "peer_index_fallback"

    # Binance TradFi 休市半溢价修正（P0-1）
    offhours_half = False
    if trading_schedule is not None and ex == "binance":
        regime = resolve_binance_tradfi_regime(leg, trading_schedule, _as_utc(now))
        if regime.is_offhours_half_premium:
            offhours_half = True
            if premium_pct is not None:
                premium_pct *= 0.5

    # 非对称保守上下限兜底（P1-3：付息腿取宽 cap 防低估流血，收息腿取窄 cap 防高估收息）
    ref_sign_signal = premium_pct if (premium_pct is not None and abs(premium_pct) >= 0.10) else (reported or 0.0)
    is_paying_side = _cashflow_for_side(ref_sign_signal, side) < 0
    if leg.funding_cap_pct is not None and isfinite(leg.funding_cap_pct) and leg.funding_cap_pct > 0:
        cap_pct = float(leg.funding_cap_pct)
        floor_pct = (
            float(leg.funding_floor_pct)
            if (leg.funding_floor_pct is not None and isfinite(leg.funding_floor_pct))
            else -cap_pct
        )
        cap_source = "protocol_default" if ex == "hyperliquid" else "exchange"
    elif ex == "hyperliquid":
        cap_pct, floor_pct, cap_source = 4.0, -4.0, "protocol_default"
    else:
        abs_rep = abs(reported or 0.0)
        if is_paying_side:
            bound = max(2.0, abs_rep * 1.25)
        else:
            bound = max(0.75, abs_rep)
        cap_pct, floor_pct, cap_source = bound, -bound, "assumed"

    # 稳态隐含费率（同时保留未封顶原始稳态，确保周期内按交易所真实顺序「先加权平均，最后再封顶」）
    if premium_pct is not None:
        raw_steady_rate = _formula_unclamped_steady_rate_pct(
            ex,
            premium_pct=premium_pct,
            interval_hours=interval_hours,
            formula_type=leg.funding_formula_type,
        )
        steady_rate = _clamp(raw_steady_rate, floor_pct, cap_pct)
    else:
        raw_steady_rate = reported or 0.0
        steady_rate = _clamp(raw_steady_rate, floor_pct, cap_pct)

    # 本期终值连续包络：同号/近零时按交易所真实物理顺序「先按未封顶稳态加权，最后按 [floor, cap] 封顶」；
    # 异号时（如已报费率触顶正值而瞬时溢价插针反号）改用封顶稳态，避免未封顶极端值拉反终值符号
    if current_locked and reported is not None:
        projected_current = reported
    elif reported is None:
        projected_current = steady_rate
    else:
        same_dir_or_near_zero = (reported * raw_steady_rate >= 0) or (abs(reported) < 0.05)
        blend_target = raw_steady_rate if same_dir_or_near_zero else steady_rate
        f_blend = _clamp(elapsed_weight * reported + (1.0 - elapsed_weight) * blend_target, floor_pct, cap_pct)
        if (
            profile.reported_rate_semantics == "PROGRESS_OR_TWAP"
            and premium_pct is not None
            and abs(premium_pct) >= 0.50
            and same_dir_or_near_zero
        ):
            f_progress = _clamp(reported + (1.0 - elapsed_weight) * raw_steady_rate, floor_pct, cap_pct)
        else:
            f_progress = f_blend
        # 非对称安全边际：始终选取对本腿当前方向现金流更不利（更小）的一端，平滑连续无跳变
        cf_blend = _cashflow_for_side(f_blend, side)
        cf_prog = _cashflow_for_side(f_progress, side)
        projected_current = f_progress if cf_prog < cf_blend else f_blend

    projected_cf = _cashflow_for_side(projected_current, side)
    reported_cf = _cashflow_for_side(reported, side) if reported is not None else projected_cf
    # 周期自适应爬升预警：1h 周期折算后单期流血低估 >= 0.10%（约 0.80%/8h）即亮警，4h/8h 维持 0.30%
    twap_ramping_threshold = min(0.30, max(0.10, 0.075 * interval_hours))
    twap_ramping_warning = (
        not current_locked
        and reported is not None
        and (reported_cf - projected_cf) >= twap_ramping_threshold
        and projected_cf < 0
    )
    cap_mag = max(abs(cap_pct), abs(floor_pct), 0.1)
    near_cap_squeeze = abs(projected_current) >= 0.80 * cap_mag and abs(projected_current) >= 0.50
    interval_rebound_warning = (
        interval_hours == 1
        and projected_cf > 0
        and abs(projected_current) >= 0.20
        and ex in {"binance", "bybit", "bitget"}
    )

    leg_idx_px = float(leg.index_price) if (leg.index_price is not None and isfinite(leg.index_price) and leg.index_price > 0) else None
    leg_mark_px = float(leg.mark_price) if (leg.mark_price is not None and isfinite(leg.mark_price) and leg.mark_price > 0) else None

    return LegFundingProjection(
        exchange=ex,
        market_type=leg.market_type.value,
        side=side,
        interval_hours=interval_hours,
        next_settlement_at=next_at,
        minutes_to_settlement=rem_minutes,
        progress_ratio=alpha,
        reported_rate_pct=reported,
        projected_current_rate_pct=projected_current,
        steady_rate_pct=steady_rate,
        premium_index_pct=premium_pct,
        premium_source=premium_source,
        cap_pct=cap_pct,
        floor_pct=floor_pct,
        cap_source=cap_source,
        formula_family=profile.family,
        current_locked=current_locked,
        twap_ramping_warning=twap_ramping_warning,
        offhours_half_premium=offhours_half,
        near_cap_squeeze=near_cap_squeeze,
        interval_rebound_warning=interval_rebound_warning,
        notional_weight=notional_weight,
        index_price=leg_idx_px,
        mark_price=leg_mark_px,
    )


def _future_leg_rate_at_hours(
    proj: LegFundingProjection,
    leg: MarketSnapshot,
    *,
    delta_hours: float,
    settlement_index: int,
) -> float:
    """计算第 settlement_index 次（0=最近一期，>=1=后续周期）结算时的预测费率。

    采用非对称物理小时衰减（P1-3 + P2-1）：
    - 付息流血事件：gamma_pay = 1.0（不侥幸贴水提前消失）；
    - 收息顺风事件：gamma_recv(dh) = max(0.25, 1.0 - 0.18 * max(0, dh - 1.0))，1h 易回弹所再降 15%。
    """
    if proj.market_type == MarketType.SPOT.value or proj.interval_hours is None:
        return 0.0
    if settlement_index == 0:
        return proj.projected_current_rate_pct

    # OKX next_period 第 2 刀（index=1）若已有 nextFundingRate 可优先参考并与稳态保守融合
    floor_pct = proj.floor_pct if proj.floor_pct is not None else -2.0
    cap_pct = proj.cap_pct if proj.cap_pct is not None else 2.0
    base_steady = proj.steady_rate_pct
    if (
        settlement_index == 1
        and proj.current_locked
        and leg.funding_next_rate_pct is not None
        and isfinite(leg.funding_next_rate_pct)
    ):
        next_rep = float(leg.funding_next_rate_pct)
        cf_next = _cashflow_for_side(next_rep, proj.side)
        cf_steady = _cashflow_for_side(base_steady, proj.side)
        base_steady = next_rep if cf_next < cf_steady else base_steady

    is_receiving = _cashflow_for_side(base_steady, proj.side) > 0
    if not is_receiving:
        # 付息腿按 1.0 保守计提
        return _clamp(base_steady, floor_pct, cap_pct)

    gamma = max(0.25, 1.0 - 0.18 * max(0.0, delta_hours - 1.0))
    if proj.interval_rebound_warning and delta_hours >= 2.0:
        gamma *= 0.85
    if proj.premium_index_pct is not None:
        decayed = _formula_steady_rate_pct(
            proj.exchange,
            premium_pct=proj.premium_index_pct * gamma,
            interval_hours=proj.interval_hours,
            floor_pct=floor_pct,
            cap_pct=cap_pct,
            formula_type=leg.funding_formula_type,
        )
        return _clamp(decayed, floor_pct, cap_pct)
    return _clamp(base_steady * gamma, floor_pct, cap_pct)


def check_same_sign_cap_symmetry(
    buy_proj: LegFundingProjection,
    sell_proj: LegFundingProjection,
    *,
    buy_transition: Any = None,
    sell_transition: Any = None,
    max_bound_pct: float | None = 2.5,
) -> bool:
    """判定双永续腿是否处于同周期、同相、实源上限、同号且付息侧封顶不更宽的对称状态。"""
    if (
        buy_proj.market_type != MarketType.FUTURE.value
        or sell_proj.market_type != MarketType.FUTURE.value
    ):
        return False
    if (
        not buy_proj.interval_hours
        or not sell_proj.interval_hours
        or int(buy_proj.interval_hours) <= 0
        or int(buy_proj.interval_hours) != int(sell_proj.interval_hours)
    ):
        return False
    if buy_proj.next_settlement_at is None or sell_proj.next_settlement_at is None:
        return False
    if abs((_as_utc(buy_proj.next_settlement_at) - _as_utc(sell_proj.next_settlement_at)).total_seconds()) > 300.0:
        return False
    real_cap_sources = {"exchange", "protocol_default"}
    if buy_proj.cap_source not in real_cap_sources or sell_proj.cap_source not in real_cap_sources:
        return False
    b_steady = float(buy_proj.steady_rate_pct)
    s_steady = float(sell_proj.steady_rate_pct)
    if not (isfinite(b_steady) and isfinite(s_steady)) or (b_steady * s_steady <= 0.0):
        return False

    if b_steady < 0.0:
        if buy_proj.floor_pct is None or sell_proj.floor_pct is None:
            return False
        b_bound = abs(float(buy_proj.floor_pct))
        s_bound = abs(float(sell_proj.floor_pct))
        pay_bound, recv_bound = s_bound, b_bound
        pay_tr = sell_transition
    else:
        if buy_proj.cap_pct is None or sell_proj.cap_pct is None:
            return False
        b_bound = abs(float(buy_proj.cap_pct))
        s_bound = abs(float(sell_proj.cap_pct))
        pay_bound, recv_bound = b_bound, s_bound
        pay_tr = buy_transition

    if not (isfinite(b_bound) and isfinite(s_bound) and b_bound > 0.0 and s_bound > 0.0):
        return False
    if pay_bound > recv_bound + 0.05:
        return False
    if max_bound_pct is not None and max(b_bound, s_bound) > float(max_bound_pct) + 1e-9:
        return False

    if pay_tr is not None:
        phase = str(getattr(pay_tr, "phase", "") or "")
        urgency = str(getattr(pay_tr, "urgency", "") or "")
        if phase in {"JUST_ESCALATED", "CAP_EXPANDED"}:
            return False
        if phase == "ESCALATING" and urgency in {"imminent", "locked_imminent"}:
            return False
    return True


def simulate_funding_timeline(
    buy_proj: LegFundingProjection,
    sell_proj: LegFundingProjection,
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    *,
    now: datetime,
    horizon_hours: int = TIMELINE_HORIZON_HOURS,
    symmetric_common_mode_decay: bool = False,
) -> tuple[SettlementEvent, ...]:
    """生成未来 [now, now + horizon_hours] 内所有离散双腿结算事件（精确时间戳合并 + 名义加权）。"""
    now_u = _as_utc(now)
    end_u = now_u + timedelta(hours=horizon_hours)
    raw_events: list[tuple[datetime, str, float, float]] = []  # (at, leg_side, rate_pct, weighted_cf)

    steady_net_cf = (
        _cashflow_for_side(buy_proj.steady_rate_pct, buy_proj.side) * buy_proj.notional_weight
        + _cashflow_for_side(sell_proj.steady_rate_pct, sell_proj.side) * sell_proj.notional_weight
    )
    use_sym_decay = bool(
        symmetric_common_mode_decay
        and buy_proj.market_type == MarketType.FUTURE.value
        and sell_proj.market_type == MarketType.FUTURE.value
        and buy_proj.next_settlement_at is not None
        and sell_proj.next_settlement_at is not None
        and buy_proj.interval_hours is not None
        and sell_proj.interval_hours is not None
        and int(buy_proj.interval_hours) > 0
        and int(buy_proj.interval_hours) == int(sell_proj.interval_hours)
        and isfinite(steady_net_cf)
        and steady_net_cf > 0.0
        and (buy_proj.steady_rate_pct * sell_proj.steady_rate_pct > 0.0)
    )
    okx_idx1_locked = False
    if use_sym_decay:
        for p_chk, l_chk in ((buy_proj, buy_leg), (sell_proj, sell_leg)):
            if (
                p_chk.current_locked
                and l_chk is not None
                and l_chk.funding_next_rate_pct is not None
                and isfinite(l_chk.funding_next_rate_pct)
            ):
                okx_idx1_locked = True
                break
    sym_start_idx = 2 if okx_idx1_locked else 1
    shared_anchor_t = (
        min(_as_utc(buy_proj.next_settlement_at), _as_utc(sell_proj.next_settlement_at))
        if (use_sym_decay and buy_proj.next_settlement_at is not None and sell_proj.next_settlement_at is not None)
        else None
    )

    for leg_side, proj, leg in (("buy", buy_proj, buy_leg), ("sell", sell_proj, sell_leg)):
        if proj.market_type == MarketType.SPOT.value or proj.next_settlement_at is None or not proj.interval_hours:
            continue
        t = proj.next_settlement_at
        idx = 0
        while t <= end_u + timedelta(seconds=1):
            dh = max(0.0, (t - now_u).total_seconds() / 3600.0)
            if use_sym_decay and idx >= sym_start_idx and shared_anchor_t is not None:
                shared_t = shared_anchor_t + timedelta(hours=int(proj.interval_hours) * idx)
                dh_common = max(0.0, (shared_t - now_u).total_seconds() / 3600.0)
                gamma_common = max(0.25, 1.0 - 0.18 * max(0.0, dh_common - 1.0))
                floor_pct = proj.floor_pct if proj.floor_pct is not None else -2.0
                cap_pct = proj.cap_pct if proj.cap_pct is not None else 2.0
                base_steady = _clamp(float(proj.steady_rate_pct), floor_pct, cap_pct)
                rate = base_steady * gamma_common
            else:
                rate = _future_leg_rate_at_hours(proj, leg, delta_hours=dh, settlement_index=idx)
            cf = _cashflow_for_side(rate, proj.side) * proj.notional_weight
            raw_events.append((t, leg_side, rate, cf))
            t = t + timedelta(hours=proj.interval_hours)
            idx += 1

    raw_events.sort(key=lambda item: item[0])
    merged: list[SettlementEvent] = []
    cum = 0.0
    i = 0
    while i < len(raw_events):
        anchor_t = raw_events[i][0]
        b_set = False
        s_set = False
        b_rate: float | None = None
        s_rate: float | None = None
        b_cf = 0.0
        s_cf = 0.0
        j = i
        while j < len(raw_events) and (raw_events[j][0] - anchor_t).total_seconds() <= EVENT_MERGE_TOLERANCE_SECONDS:
            _, leg_side, rate, cf = raw_events[j]
            if leg_side == "buy":
                b_set = True
                b_rate = rate
                b_cf += cf
            else:
                s_set = True
                s_rate = rate
                s_cf += cf
            j += 1
        net = b_cf + s_cf
        cum += net
        merged.append(
            SettlementEvent(
                offset_minutes=max(0.0, (anchor_t - now_u).total_seconds() / 60.0),
                at_ms=int(anchor_t.timestamp() * 1000),
                buy_leg_settled=b_set,
                sell_leg_settled=s_set,
                buy_leg_rate_pct=b_rate,
                sell_leg_rate_pct=s_rate,
                buy_leg_cf_pct=b_cf,
                sell_leg_cf_pct=s_cf,
                net_cf_pct=net,
                cumulative_net_cf_pct=cum,
            )
        )
        i = j
    return tuple(merged)


def _lookup_leg_transition(
    transitions_by_leg_key: dict[tuple[str, str], Any] | None,
    leg: MarketSnapshot | None,
) -> Any:
    if not transitions_by_leg_key or leg is None or leg.market_type != MarketType.FUTURE:
        return None
    ex = leg.exchange.strip().lower()
    raw = leg.raw_symbol.strip().upper()
    hit = transitions_by_leg_key.get((ex, raw))
    if hit is not None:
        return hit
    return transitions_by_leg_key.get((ex, leg.symbol.strip().upper()))


def _extract_transition_switch_spec(
    transition: Any,
    *,
    now_u: datetime,
    end_u: datetime,
    current_interval_hours: int,
) -> tuple[datetime, int, str] | None:
    """仅对高置信且切换时刻落入 (now, end] 的单腿返回 `(switch_at, target_iv, phase)`。"""
    if transition is None:
        return None
    phase = str(getattr(transition, "phase", "") or "")
    urgency = str(getattr(transition, "urgency", "") or "")
    confidence = str(getattr(transition, "confidence", "") or "")
    target_iv = getattr(transition, "target_interval_hours", None)
    switch_at = getattr(transition, "earliest_switch_at", None)
    overdue = bool(getattr(transition, "switch_overdue", False))
    cur_ok = getattr(transition, "current_bar_qualifies", None)
    if target_iv is None or int(target_iv) <= 0 or int(target_iv) == int(current_interval_hours):
        return None
    if switch_at is None:
        return None
    switch_u = _as_utc(switch_at)
    if not (now_u < switch_u <= end_u):
        return None

    if phase == "ESCALATING" and urgency in {"locked_imminent", "imminent"}:
        return switch_u, int(target_iv), phase
    if phase == "REVERTING" and confidence == "high" and cur_ok is True and not overdue:
        return switch_u, int(target_iv), phase
    return None


def _post_transition_leg_rate_at_hours(
    proj: LegFundingProjection,
    leg: MarketSnapshot,
    *,
    target_interval_hours: int,
    delta_hours: float,
) -> float:
    """周期切换后的单次结算费率物理公式（M-05 / P1-1）：

    - 单次上下限 cap_pct / floor_pct 保持原合约值不变（严禁乘 N/8！）；
    - 有 premium_index_pct 时以 target_interval_hours 重算 _formula_steady_rate_pct 再 clamp；
    - 无 premium_index_pct（reported_only 兜底）时按 target_iv / old_iv 折算再 clamp；
      若原处于封顶态采用非对称保守：逆风付息腿维持封顶预期不缩小，顺风收息腿按比例折算防虚增；
    - 切入 1h 的收息腿对 delta_hours >= 2.0 激活 0.85 回弹折扣。
    """
    if proj.market_type == MarketType.SPOT.value or target_interval_hours <= 0:
        return 0.0
    floor_pct = proj.floor_pct if proj.floor_pct is not None else -2.0
    cap_pct = proj.cap_pct if proj.cap_pct is not None else 2.0
    old_iv = max(1, int(proj.interval_hours or 8))
    new_iv = max(1, int(target_interval_hours))
    rebound_active = (
        new_iv == 1
        and proj.exchange in {"binance", "bybit", "bitget"}
    )

    if proj.premium_index_pct is not None and isfinite(proj.premium_index_pct):
        new_steady = _formula_steady_rate_pct(
            proj.exchange,
            premium_pct=proj.premium_index_pct,
            interval_hours=new_iv,
            floor_pct=floor_pct,
            cap_pct=cap_pct,
            formula_type=leg.funding_formula_type,
        )
        is_receiving = _cashflow_for_side(new_steady, proj.side) > 0
        if not is_receiving:
            return _clamp(new_steady, floor_pct, cap_pct)
        gamma = max(0.25, 1.0 - 0.18 * max(0.0, delta_hours - 1.0))
        if rebound_active and delta_hours >= 2.0:
            gamma *= 0.85
        decayed = _formula_steady_rate_pct(
            proj.exchange,
            premium_pct=proj.premium_index_pct * gamma,
            interval_hours=new_iv,
            floor_pct=floor_pct,
            cap_pct=cap_pct,
            formula_type=leg.funding_formula_type,
        )
        return _clamp(decayed, floor_pct, cap_pct)

    # reported_only 兜底路径
    base_steady = float(proj.steady_rate_pct)
    cap_mag = max(abs(cap_pct), abs(floor_pct), 0.1)
    was_capped = abs(base_steady) >= 0.95 * cap_mag
    is_receiving = _cashflow_for_side(base_steady, proj.side) > 0
    if not is_receiving:
        if was_capped:
            # 逆风付息腿原已封顶，切换后保守维持封顶预期不缩小
            return _clamp(base_steady, floor_pct, cap_pct)
        return _clamp(base_steady * (float(new_iv) / float(old_iv)), floor_pct, cap_pct)

    # 顺风收息腿按新旧周期比折算防虚增（如 4h→1h 不会把 4h 单次费率直接 4× 放大）
    scaled = _clamp(base_steady * (float(new_iv) / float(old_iv)), floor_pct, cap_pct)
    gamma = max(0.25, 1.0 - 0.18 * max(0.0, delta_hours - 1.0))
    if rebound_active and delta_hours >= 2.0:
        gamma *= 0.85
    return _clamp(scaled * gamma, floor_pct, cap_pct)


def simulate_transition_aware_timeline(
    buy_proj: LegFundingProjection,
    sell_proj: LegFundingProjection,
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    *,
    now: datetime,
    buy_transition: Any = None,
    sell_transition: Any = None,
    horizon_hours: int = TIMELINE_HORIZON_HOURS,
    symmetric_common_mode_decay: bool = False,
) -> tuple[SettlementEvent, ...]:
    """在保持 simulate_funding_timeline 100% 不变基础上，按高置信周期切换时刻动态切网格与费率公式。"""
    now_u = _as_utc(now)
    end_u = now_u + timedelta(hours=horizon_hours)
    b_spec = (
        _extract_transition_switch_spec(
            buy_transition, now_u=now_u, end_u=end_u, current_interval_hours=buy_proj.interval_hours or 8
        )
        if buy_proj.market_type != MarketType.SPOT.value
        else None
    )
    s_spec = (
        _extract_transition_switch_spec(
            sell_transition, now_u=now_u, end_u=end_u, current_interval_hours=sell_proj.interval_hours or 8
        )
        if sell_proj.market_type != MarketType.SPOT.value
        else None
    )
    if b_spec is None and s_spec is None:
        return simulate_funding_timeline(
            buy_proj,
            sell_proj,
            buy_leg,
            sell_leg,
            now=now_u,
            horizon_hours=horizon_hours,
            symmetric_common_mode_decay=symmetric_common_mode_decay,
        )

    raw_events: list[tuple[datetime, str, float, float]] = []
    for leg_side, proj, leg, spec in (
        ("buy", buy_proj, buy_leg, b_spec),
        ("sell", sell_proj, sell_leg, s_spec),
    ):
        if proj.market_type == MarketType.SPOT.value or proj.next_settlement_at is None or not proj.interval_hours:
            continue
        old_iv = int(proj.interval_hours)
        if spec is None:
            t = proj.next_settlement_at
            idx = 0
            while t <= end_u + timedelta(seconds=1):
                dh = max(0.0, (t - now_u).total_seconds() / 3600.0)
                rate = _future_leg_rate_at_hours(proj, leg, delta_hours=dh, settlement_index=idx)
                cf = _cashflow_for_side(rate, proj.side) * proj.notional_weight
                raw_events.append((t, leg_side, rate, cf))
                t = t + timedelta(hours=old_iv)
                idx += 1
        else:
            switch_at, target_iv, _phase = spec
            t = proj.next_settlement_at
            idx = 0
            last_t: datetime | None = None
            while t <= switch_at + timedelta(seconds=1) and t <= end_u + timedelta(seconds=1):
                dh = max(0.0, (t - now_u).total_seconds() / 3600.0)
                rate = _future_leg_rate_at_hours(proj, leg, delta_hours=dh, settlement_index=idx)
                cf = _cashflow_for_side(rate, proj.side) * proj.notional_weight
                raw_events.append((t, leg_side, rate, cf))
                last_t = t
                t = t + timedelta(hours=old_iv)
                idx += 1
            t_post = next_aligned_funding_time(switch_at, target_iv)
            while last_t is not None and (t_post - last_t).total_seconds() <= EVENT_MERGE_TOLERANCE_SECONDS:
                t_post = t_post + timedelta(hours=target_iv)
            while t_post <= end_u + timedelta(seconds=1):
                dh = max(0.0, (t_post - now_u).total_seconds() / 3600.0)
                rate = _post_transition_leg_rate_at_hours(
                    proj,
                    leg,
                    target_interval_hours=target_iv,
                    delta_hours=dh,
                )
                cf = _cashflow_for_side(rate, proj.side) * proj.notional_weight
                raw_events.append((t_post, leg_side, rate, cf))
                t_post = t_post + timedelta(hours=target_iv)

    raw_events.sort(key=lambda item: item[0])
    merged: list[SettlementEvent] = []
    cum = 0.0
    i = 0
    while i < len(raw_events):
        anchor_t = raw_events[i][0]
        b_set = False
        s_set = False
        b_rate: float | None = None
        s_rate: float | None = None
        b_cf = 0.0
        s_cf = 0.0
        j = i
        while j < len(raw_events) and (raw_events[j][0] - anchor_t).total_seconds() <= EVENT_MERGE_TOLERANCE_SECONDS:
            _, leg_side, rate, cf = raw_events[j]
            if leg_side == "buy":
                b_set = True
                b_rate = rate
                b_cf += cf
            else:
                s_set = True
                s_rate = rate
                s_cf += cf
            j += 1
        net = b_cf + s_cf
        cum += net
        merged.append(
            SettlementEvent(
                offset_minutes=max(0.0, (anchor_t - now_u).total_seconds() / 60.0),
                at_ms=int(anchor_t.timestamp() * 1000),
                buy_leg_settled=b_set,
                sell_leg_settled=s_set,
                buy_leg_rate_pct=b_rate,
                sell_leg_rate_pct=s_rate,
                buy_leg_cf_pct=b_cf,
                sell_leg_cf_pct=s_cf,
                net_cf_pct=net,
                cumulative_net_cf_pct=cum,
            )
        )
        i = j
    return tuple(merged)


def _post_switch_steady_rate_pct(
    proj: LegFundingProjection,
    leg: MarketSnapshot | None,
    *,
    target_interval_hours: int,
) -> float:
    """周期切换后的无衰减稳态单次费率（供 72h 价差合理性账本离散模拟使用，cap/floor 严格不缩放）。"""
    if proj.market_type == MarketType.SPOT.value or target_interval_hours <= 0:
        return 0.0
    floor_pct = proj.floor_pct if proj.floor_pct is not None else -2.0
    cap_pct = proj.cap_pct if proj.cap_pct is not None else 2.0
    old_iv = max(1, int(proj.interval_hours or 8))
    new_iv = max(1, int(target_interval_hours))
    if proj.premium_index_pct is not None and isfinite(proj.premium_index_pct):
        return _formula_steady_rate_pct(
            proj.exchange,
            premium_pct=proj.premium_index_pct,
            interval_hours=new_iv,
            floor_pct=floor_pct,
            cap_pct=cap_pct,
            formula_type=leg.funding_formula_type if leg is not None else None,
        )
    base_steady = float(proj.steady_rate_pct)
    cap_mag = max(abs(cap_pct), abs(floor_pct), 0.1)
    was_capped = abs(base_steady) >= 0.95 * cap_mag
    is_receiving = _cashflow_for_side(base_steady, proj.side) > 0
    if not is_receiving and was_capped:
        return _clamp(base_steady, floor_pct, cap_pct)
    return _clamp(base_steady * (float(new_iv) / float(old_iv)), floor_pct, cap_pct)


def _fx_aligned_index_diff_pct(
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    *,
    now: datetime,
) -> float | None:
    """对同币永续双腿执行 FX 同单位对齐并计算两所现货指数差（MarketSnapshot.index_price 已含别名倍率）。"""
    if buy_leg.market_type != MarketType.FUTURE or sell_leg.market_type != MarketType.FUTURE:
        return None
    if (
        buy_leg.index_price is None
        or sell_leg.index_price is None
        or not isfinite(buy_leg.index_price)
        or not isfinite(sell_leg.index_price)
        or buy_leg.index_price <= 0
        or sell_leg.index_price <= 0
    ):
        return None
    now_u = _as_utc(now)

    def _fx_mid(m: MarketSnapshot) -> float | None:
        orig_q = (m.original_quote_currency or "").strip().upper()
        requires_fx = orig_q not in ("", "USDT")
        if requires_fx and not m.quote_conversion_source:
            return None
        if m.quote_conversion_source:
            if m.quote_conversion_valid_until is not None and _as_utc(m.quote_conversion_valid_until) <= now_u:
                return None
            fb = float(m.quote_conversion_bid)
            fa = float(m.quote_conversion_ask)
            if not (isfinite(fb) and isfinite(fa) and 0.5 < fb <= fa < 1.5):
                return None
            return 0.5 * (fb + fa)
        return 1.0

    fx_b = _fx_mid(buy_leg)
    fx_s = _fx_mid(sell_leg)
    if fx_b is None or fx_s is None:
        return None
    idx_b = float(buy_leg.index_price) * fx_b
    idx_s = float(sell_leg.index_price) * fx_s
    if idx_b <= 0 or idx_s <= 0 or max(idx_b, idx_s) / min(idx_b, idx_s) > 5.0:
        return None
    return 2.0 * (idx_s - idx_b) / (idx_s + idx_b) * 100.0


def compute_spread_rationality(
    *,
    buy_proj: LegFundingProjection,
    sell_proj: LegFundingProjection,
    buy_leg: MarketSnapshot | None = None,
    sell_leg: MarketSnapshot | None = None,
    now: datetime,
    open_spread_pct: float | None,
    close_spread_pct: float | None,
    round_trip_fee_pct: float = 0.0,
    basis: Literal["open_entry", "holding_close"] = "open_entry",
    close_condition_pct: float | None = None,
    holding_unrealized_loss: bool = False,
    leg_imbalance: bool = False,
    index_diff_pct: float | None = None,
    ratio_mode: bool = False,
    buy_switch_spec: tuple[datetime, int, str] | None = None,
    sell_switch_spec: tuple[datetime, int, str] | None = None,
    horizon_hours: int = 72,
) -> SpreadRationalityReport:
    """无衰减 72h 单遍纯数值离散结算模拟（零 datetime/dataclass 热路径分配，支持 06d6b53 周期切换联动）。"""
    now_u = _as_utc(now)
    now_ts = now_u.timestamp()
    horizon_h = max(1, int(horizon_hours))
    horizon_min = float(horizon_h * 60)

    is_spot_buy = buy_proj.market_type == MarketType.SPOT.value
    is_spot_sell = sell_proj.market_type == MarketType.SPOT.value
    has_spot_leg = is_spot_buy or is_spot_sell

    # 校验可选周期切换规范是否在 (now, now + horizon_hours] 内且周期确有变化
    valid_buy_sw: tuple[datetime, int, str] | None = None
    if buy_switch_spec is not None and not is_spot_buy and buy_proj.interval_hours:
        sw_dt, sw_iv, sw_phase = buy_switch_spec
        sw_u = _as_utc(sw_dt)
        sw_min = (sw_u.timestamp() - now_ts) / 60.0
        if 0.0 < sw_min <= horizon_min and int(sw_iv) > 0 and int(sw_iv) != int(buy_proj.interval_hours):
            valid_buy_sw = (sw_u, int(sw_iv), str(sw_phase))

    valid_sell_sw: tuple[datetime, int, str] | None = None
    if sell_switch_spec is not None and not is_spot_sell and sell_proj.interval_hours:
        sw_dt, sw_iv, sw_phase = sell_switch_spec
        sw_u = _as_utc(sw_dt)
        sw_min = (sw_u.timestamp() - now_ts) / 60.0
        if 0.0 < sw_min <= horizon_min and int(sw_iv) > 0 and int(sw_iv) != int(sell_proj.interval_hours):
            valid_sell_sw = (sw_u, int(sw_iv), str(sw_phase))

    includes_switch = (valid_buy_sw is not None) or (valid_sell_sw is not None)
    sw_note_parts: list[str] = []
    if valid_buy_sw is not None:
        sw_note_parts.append(f"{buy_proj.exchange} {buy_proj.interval_hours}h→{valid_buy_sw[1]}h")
    if valid_sell_sw is not None:
        sw_note_parts.append(f"{sell_proj.exchange} {sell_proj.interval_hours}h→{valid_sell_sw[1]}h")
    interval_switch_note = f"含 {'、'.join(sw_note_parts)}" if sw_note_parts else ""

    # 1) 本期推算、稳态与交易所实时已报小时净费率（均带统一 notional_weight）
    def _leg_hourly_metrics(
        proj: LegFundingProjection,
        leg: MarketSnapshot | None,
        sw_spec: tuple[datetime, int, str] | None,
    ) -> tuple[float | None, float | None, float, float, float | None]:
        if proj.market_type == MarketType.SPOT.value or not proj.interval_hours:
            return 0.0, 0.0, 0.0, 0.0, 0.0
        iv_f = float(proj.interval_hours)
        proj_rate = float(proj.projected_current_rate_pct)
        steady_rate = float(proj.steady_rate_pct)
        proj_hr = _cashflow_for_side(proj_rate, proj.side) * proj.notional_weight / iv_f
        if sw_spec is not None:
            post_iv = sw_spec[1]
            post_rate = _post_switch_steady_rate_pct(proj, leg, target_interval_hours=post_iv)
            steady_hr = _cashflow_for_side(post_rate, proj.side) * proj.notional_weight / float(post_iv)
        else:
            steady_hr = _cashflow_for_side(steady_rate, proj.side) * proj.notional_weight / iv_f
        rep_hr = (
            _cashflow_for_side(float(proj.reported_rate_pct), proj.side) * proj.notional_weight / iv_f
            if (proj.reported_rate_pct is not None and isfinite(proj.reported_rate_pct))
            else None
        )
        return proj_rate, steady_rate, proj_hr, steady_hr, rep_hr

    proj_rate_a, steady_rate_a, proj_hr_a, steady_hr_a, rep_hr_a = _leg_hourly_metrics(
        buy_proj, buy_leg, valid_buy_sw
    )
    proj_rate_b, steady_rate_b, proj_hr_b, steady_hr_b, rep_hr_b = _leg_hourly_metrics(
        sell_proj, sell_leg, valid_sell_sw
    )

    projected_net_hourly = proj_hr_a + proj_hr_b
    steady_net_hourly = steady_hr_a + steady_hr_b
    reported_net_hourly: float | None = (
        (rep_hr_a + rep_hr_b) if (rep_hr_a is not None and rep_hr_b is not None) else None
    )

    # 漂移/变脸告警：|steady - reported| >= 0.03%/h 或二者跨 ±0.01%/h 符号反转
    funding_drift_warning = False
    if reported_net_hourly is not None:
        if abs(steady_net_hourly - reported_net_hourly) >= 0.03:
            funding_drift_warning = True
        elif (
            (reported_net_hourly > 0.01 and steady_net_hourly < -0.01)
            or (reported_net_hourly < -0.01 and steady_net_hourly > 0.01)
        ):
            funding_drift_warning = True

    # 资费方向状态机（±0.01%/h 中性带）
    eps_hr = 0.01
    if steady_net_hourly > eps_hr:
        if projected_net_hourly < -eps_hr or (reported_net_hourly is not None and reported_net_hourly < -eps_hr):
            funding_regime: Literal["TAILWIND", "TURNING_TAILWIND", "TURNING_HEADWIND", "HEADWIND", "NEUTRAL"] = "TURNING_TAILWIND"
        else:
            funding_regime = "TAILWIND"
    elif steady_net_hourly < -eps_hr:
        if projected_net_hourly > eps_hr or (reported_net_hourly is not None and reported_net_hourly > eps_hr):
            funding_regime = "TURNING_HEADWIND"
        else:
            funding_regime = "HEADWIND"
    else:
        if projected_net_hourly < -eps_hr:
            funding_regime = "HEADWIND"
        elif projected_net_hourly > eps_hr:
            funding_regime = "TAILWIND"
        else:
            funding_regime = "NEUTRAL"

    # 2) 生成两条腿的纯 float (offset_min, weighted_cf) 序列（零 datetime/dataclass 分配）
    def _build_leg_offsets(
        proj: LegFundingProjection,
        leg: MarketSnapshot | None,
        sw_spec: tuple[datetime, int, str] | None,
    ) -> list[tuple[float, float]]:
        if proj.market_type == MarketType.SPOT.value or proj.next_settlement_at is None or not proj.interval_hours:
            return []
        old_iv = int(proj.interval_hours)
        step_min = float(old_iv * 60)
        first_min = max(0.0, (_as_utc(proj.next_settlement_at).timestamp() - now_ts) / 60.0)
        first_cf = _cashflow_for_side(proj.projected_current_rate_pct, proj.side) * proj.notional_weight
        steady_cf = _cashflow_for_side(proj.steady_rate_pct, proj.side) * proj.notional_weight
        out: list[tuple[float, float]] = []
        if sw_spec is None:
            t = first_min
            k = 0
            while t <= horizon_min + 1e-6:
                out.append((t, first_cf if k == 0 else steady_cf))
                t += step_min
                k += 1
            return out

        sw_u, target_iv, _phase = sw_spec
        sw_min = (sw_u.timestamp() - now_ts) / 60.0
        t = first_min
        k = 0
        last_t: float | None = None
        while t <= sw_min + (1.0 / 60.0) and t <= horizon_min + 1e-6:
            out.append((t, first_cf if k == 0 else steady_cf))
            last_t = t
            t += step_min
            k += 1
        t_post_dt = next_aligned_funding_time(sw_u, target_iv)
        t_post = (t_post_dt.timestamp() - now_ts) / 60.0
        post_step_min = float(target_iv * 60)
        while last_t is not None and (t_post - last_t) <= 1.0:
            t_post += post_step_min
        post_rate = _post_switch_steady_rate_pct(proj, leg, target_interval_hours=target_iv)
        post_cf = _cashflow_for_side(post_rate, proj.side) * proj.notional_weight
        while t_post <= horizon_min + 1e-6:
            out.append((t_post, post_cf))
            t_post += post_step_min
        return out

    ev_a = _build_leg_offsets(buy_proj, buy_leg, valid_buy_sw)
    ev_b = _build_leg_offsets(sell_proj, sell_leg, valid_sell_sw)

    # 先快速读取首期事件（即使后续 unavailable 也能展示下次结算信息）
    def _peek_first_merged() -> tuple[float | None, float | None]:
        if not ev_a and not ev_b:
            return None, None
        if ev_a and ev_b:
            if abs(ev_a[0][0] - ev_b[0][0]) <= 1.0:
                return min(ev_a[0][0], ev_b[0][0]), ev_a[0][1] + ev_b[0][1]
            return ev_a[0] if ev_a[0][0] < ev_b[0][0] else ev_b[0]
        return ev_a[0] if ev_a else ev_b[0]

    first_min_peek, first_cf_peek = _peek_first_merged()

    # 3) 口径核算：盘口宽、空仓开单 vs 持仓待清、指数劈叉与期现区分
    open_val = float(open_spread_pct) if (open_spread_pct is not None and isfinite(open_spread_pct)) else None
    close_val = float(close_spread_pct) if (close_spread_pct is not None and isfinite(close_spread_pct)) else None
    rt_fee = max(0.0, float(round_trip_fee_pct)) if isfinite(round_trip_fee_pct) else 0.0
    book_width = max(0.0, close_val - open_val) if (open_val is not None and close_val is not None) else 0.0
    target_close = (
        float(close_condition_pct)
        if (basis == "holding_close" and close_condition_pct is not None and isfinite(close_condition_pct))
        else (0.0 if basis == "holding_close" else None)
    )

    clean_idx_diff: float | None = (
        float(index_diff_pct)
        if (not ratio_mode and index_diff_pct is not None and isfinite(index_diff_pct))
        else None
    )
    if has_spot_leg:
        index_divergence_dir: Literal["none", "positive", "negative", "spot_basis"] = "spot_basis"
    elif clean_idx_diff is not None and clean_idx_diff >= 0.5:
        index_divergence_dir = "positive"
    elif clean_idx_diff is not None and clean_idx_diff <= -0.5:
        index_divergence_dir = "negative"
    else:
        index_divergence_dir = "none"

    # 持仓单腿失衡或行情缺失 → unavailable
    if basis == "holding_close" and leg_imbalance:
        return SpreadRationalityReport(
            status="unavailable",
            basis=basis,
            funding_regime=funding_regime,
            projected_funding_rate_a=proj_rate_a,
            projected_funding_rate_b=proj_rate_b,
            steady_funding_rate_a=steady_rate_a,
            steady_funding_rate_b=steady_rate_b,
            projected_net_hourly_pct=projected_net_hourly,
            steady_net_hourly_pct=steady_net_hourly,
            funding_drift_warning=funding_drift_warning,
            next_settlement_net_cf_pct=first_cf_peek,
            next_settlement_minutes=first_min_peek,
            open_spread_pct=open_val,
            close_spread_pct=close_val,
            target_close_pct=target_close,
            book_width_pct=book_width,
            round_trip_fee_pct=rt_fee,
            net_tradable_spread_pct=None,
            holding_unrealized_loss=bool(holding_unrealized_loss),
            index_diff_pct=clean_idx_diff,
            index_divergence_dir=index_divergence_dir,
            pure_contract_net_spread_pct=None,
            runway_hours=None,
            runway_capped=False,
            runway_settlements=None,
            runway_pure_hours=None,
            runway_pure_capped=False,
            includes_interval_switch=includes_switch,
            interval_switch_note=interval_switch_note,
            verdict_code="UNAVAILABLE",
            verdict_label="单腿失衡·先处理",
            verdict_tone="red",
        )

    if basis == "open_entry":
        if open_val is None:
            return SpreadRationalityReport(
                status="unavailable",
                basis=basis,
                funding_regime=funding_regime,
                projected_funding_rate_a=proj_rate_a,
                projected_funding_rate_b=proj_rate_b,
                steady_funding_rate_a=steady_rate_a,
                steady_funding_rate_b=steady_rate_b,
                projected_net_hourly_pct=projected_net_hourly,
                steady_net_hourly_pct=steady_net_hourly,
                funding_drift_warning=funding_drift_warning,
                next_settlement_net_cf_pct=first_cf_peek,
                next_settlement_minutes=first_min_peek,
                open_spread_pct=open_val,
                close_spread_pct=close_val,
                target_close_pct=None,
                book_width_pct=book_width,
                round_trip_fee_pct=rt_fee,
                net_tradable_spread_pct=None,
                holding_unrealized_loss=False,
                index_diff_pct=clean_idx_diff,
                index_divergence_dir=index_divergence_dir,
                pure_contract_net_spread_pct=None,
                runway_hours=None,
                runway_capped=False,
                runway_settlements=None,
                runway_pure_hours=None,
                runway_pure_capped=False,
                includes_interval_switch=includes_switch,
                interval_switch_note=interval_switch_note,
                verdict_code="UNAVAILABLE",
                verdict_label="行情暂缺",
                verdict_tone="default",
            )
        # open_spread 已扣开仓半点差，平水吃单仅再扣 0.5 * book_width
        net_spread = open_val - rt_fee - 0.5 * book_width
        pure_net_spread: float | None = (
            (open_val - clean_idx_diff) - rt_fee - 0.5 * book_width
            if (index_divergence_dir == "positive" and clean_idx_diff is not None)
            else None
        )
    else:
        if close_val is None:
            return SpreadRationalityReport(
                status="unavailable",
                basis=basis,
                funding_regime=funding_regime,
                projected_funding_rate_a=proj_rate_a,
                projected_funding_rate_b=proj_rate_b,
                steady_funding_rate_a=steady_rate_a,
                steady_funding_rate_b=steady_rate_b,
                projected_net_hourly_pct=projected_net_hourly,
                steady_net_hourly_pct=steady_net_hourly,
                funding_drift_warning=funding_drift_warning,
                next_settlement_net_cf_pct=first_cf_peek,
                next_settlement_minutes=first_min_peek,
                open_spread_pct=open_val,
                close_spread_pct=close_val,
                target_close_pct=target_close,
                book_width_pct=book_width,
                round_trip_fee_pct=rt_fee,
                net_tradable_spread_pct=None,
                holding_unrealized_loss=bool(holding_unrealized_loss),
                index_diff_pct=clean_idx_diff,
                index_divergence_dir=index_divergence_dir,
                pure_contract_net_spread_pct=None,
                runway_hours=None,
                runway_capped=False,
                runway_settlements=None,
                runway_pure_hours=None,
                runway_pure_capped=False,
                includes_interval_switch=includes_switch,
                interval_switch_note=interval_switch_note,
                verdict_code="UNAVAILABLE",
                verdict_label="行情暂缺",
                verdict_tone="default",
            )
        assert target_close is not None
        net_spread = close_val - target_close
        pure_net_spread = None

    # 持仓已达清仓线：直接给明确清仓指令
    if basis == "holding_close" and net_spread <= 0.0:
        if funding_regime == "TAILWIND":
            tc_label, tc_tone = "已达清仓·顺风收息", "green"
        elif funding_regime == "NEUTRAL":
            tc_label, tc_tone = "已达清仓·资费平稳", "blue"
        else:
            tc_label, tc_tone = "已达清仓·勿扛逆风", "red"
        return SpreadRationalityReport(
            status="ok",
            basis=basis,
            funding_regime=funding_regime,
            projected_funding_rate_a=proj_rate_a,
            projected_funding_rate_b=proj_rate_b,
            steady_funding_rate_a=steady_rate_a,
            steady_funding_rate_b=steady_rate_b,
            projected_net_hourly_pct=projected_net_hourly,
            steady_net_hourly_pct=steady_net_hourly,
            funding_drift_warning=funding_drift_warning,
            next_settlement_net_cf_pct=first_cf_peek,
            next_settlement_minutes=first_min_peek,
            open_spread_pct=open_val,
            close_spread_pct=close_val,
            target_close_pct=target_close,
            book_width_pct=book_width,
            round_trip_fee_pct=rt_fee,
            net_tradable_spread_pct=net_spread,
            holding_unrealized_loss=bool(holding_unrealized_loss),
            index_diff_pct=clean_idx_diff,
            index_divergence_dir=index_divergence_dir,
            pure_contract_net_spread_pct=None,
            runway_hours=0.0,
            runway_capped=False,
            runway_settlements=0,
            runway_pure_hours=None,
            runway_pure_capped=False,
            includes_interval_switch=includes_switch,
            interval_switch_note=interval_switch_note,
            verdict_code="TARGET_CLOSE_REACHED",
            verdict_label=tc_label,
            verdict_tone=tc_tone,  # type: ignore[arg-type]
        )

    # 4) 单遍双指针合并扫描：同步推进全价差 bal_full 与纯合约 bal_pure（72h 全程无衰减）
    bal_full = net_spread
    full_done = False
    full_breached = False
    negative_entry_no_rescue = False
    survived_full = 0
    runway_hours: float | None = None
    runway_capped = False
    runway_settlements: int | None = None

    track_pure = pure_net_spread is not None
    bal_pure = pure_net_spread if pure_net_spread is not None else 0.0
    pure_done = not track_pure
    runway_pure_hours: float | None = None
    runway_pure_capped = False
    if track_pure and bal_pure <= 0.0:
        pure_done = True
        runway_pure_hours = 0.0
        runway_pure_capped = False

    ia = 0
    ib = 0
    na = len(ev_a)
    nb = len(ev_b)
    event_idx = 0
    next_settle_min: float | None = None
    next_settle_cf: float | None = None

    if na == 0 and nb == 0:
        if bal_full <= 0.0:
            full_done = True
            full_breached = True
            negative_entry_no_rescue = True
            runway_hours = 0.0
            runway_settlements = 0
        else:
            full_done = True
            runway_hours = float(horizon_h)
            runway_capped = True
            runway_settlements = 0
        if track_pure and not pure_done:
            pure_done = True
            runway_pure_hours = float(horizon_h)
            runway_pure_capped = True

    while ia < na or ib < nb:
        if ia < na and ib < nb:
            ta, cfa = ev_a[ia]
            tb, cfb = ev_b[ib]
            if abs(ta - tb) <= 1.0:
                t_ev = ta if ta <= tb else tb
                net_cf = cfa + cfb
                ia += 1
                ib += 1
            elif ta < tb:
                t_ev = ta
                net_cf = cfa
                ia += 1
            else:
                t_ev = tb
                net_cf = cfb
                ib += 1
        elif ia < na:
            t_ev, net_cf = ev_a[ia]
            ia += 1
        else:
            t_ev, net_cf = ev_b[ib]
            ib += 1

        if event_idx == 0:
            next_settle_min = t_ev
            next_settle_cf = net_cf
            if not full_done and bal_full <= 0.0:
                # 边界防跳变（P1-1）：首期事件 < 60m 且正向拉正 bal_full + first_net_cf > 0，放行继续模拟
                if t_ev < 60.0 and net_cf > 0.0 and (bal_full + net_cf) > 0.0:
                    bal_full += net_cf
                    survived_full += 1
                else:
                    full_done = True
                    full_breached = True
                    negative_entry_no_rescue = True
                    runway_hours = 0.0
                    runway_capped = False
                    runway_settlements = 0
            elif not full_done:
                bal_full += net_cf
                if bal_full <= 0.0:
                    full_done = True
                    full_breached = True
                    runway_hours = t_ev / 60.0
                    runway_capped = False
                    runway_settlements = survived_full
                else:
                    survived_full += 1
        elif not full_done:
            bal_full += net_cf
            if bal_full <= 0.0:
                full_done = True
                full_breached = True
                runway_hours = t_ev / 60.0
                runway_capped = False
                runway_settlements = survived_full
            else:
                survived_full += 1

        if not pure_done:
            bal_pure += net_cf
            if bal_pure <= 0.0:
                pure_done = True
                runway_pure_hours = t_ev / 60.0
                runway_pure_capped = False

        event_idx += 1
        if full_done and pure_done:
            break

    if not full_done:
        runway_hours = float(horizon_h)
        runway_capped = True
        runway_settlements = survived_full
    if track_pure and not pure_done:
        runway_pure_hours = float(horizon_h)
        runway_pure_capped = True

    # 5) 零死枚举结论裁决
    verdict_code: Literal[
        "DOUBLE_POSITIVE",
        "TAILWIND",
        "NEUTRAL_SAFE",
        "BUFFER_AMPLE",
        "BUFFER_MODERATE",
        "BUFFER_THIN",
        "BREAKEVEN_FIRST_SETTLE",
        "NEGATIVE_NET_SPREAD",
        "TARGET_CLOSE_REACHED",
        "UNAVAILABLE",
    ]
    verdict_tone: Literal["green", "blue", "orange", "red", "default"]

    if funding_regime == "TAILWIND" and not full_breached:
        if net_spread > 0.0:
            if basis == "holding_close" and holding_unrealized_loss:
                verdict_code, verdict_label, verdict_tone = "TAILWIND", "浮亏待清·顺风收息", "blue"
            else:
                verdict_code, verdict_label, verdict_tone = "DOUBLE_POSITIVE", "双正顺风", "green"
        else:
            verdict_code, verdict_label, verdict_tone = "TAILWIND", "顺风吃息", "blue"
    elif funding_regime == "TURNING_TAILWIND" and not full_breached:
        if net_spread > 0.0:
            if basis == "holding_close" and holding_unrealized_loss:
                verdict_code, verdict_label, verdict_tone = "TAILWIND", "浮亏待清·转顺风", "blue"
            else:
                verdict_code, verdict_label, verdict_tone = "DOUBLE_POSITIVE", "双正顺风", "green"
        else:
            verdict_code, verdict_label, verdict_tone = "TAILWIND", "顺风吃息", "blue"
    elif funding_regime == "NEUTRAL" and not full_breached and net_spread > 0.0:
        verdict_code, verdict_label, verdict_tone = "NEUTRAL_SAFE", "资费平稳", "default"
    else:
        # 逆风 / 转逆风 / 72h 内被扣穿（含 TURNING_TAILWIND 异步 1h vs 8h 后续大刀扣穿）
        if negative_entry_no_rescue:
            verdict_code, verdict_label, verdict_tone = "NEGATIVE_NET_SPREAD", "扣费负价差", "red"
        elif runway_settlements == 0 and runway_hours is not None and runway_hours < 4.0:
            verdict_code, verdict_label, verdict_tone = "BREAKEVEN_FIRST_SETTLE", "下期即扣穿", "red"
        elif runway_hours is not None and runway_hours < 4.0:
            verdict_code = "BUFFER_THIN"
            verdict_label = "距清缓冲薄" if basis == "holding_close" else "缓冲偏薄"
            verdict_tone = "red"
        elif runway_hours is not None and runway_hours < 12.0:
            verdict_code = "BUFFER_MODERATE"
            verdict_label = f"距清扛{runway_hours:.0f}h" if (basis == "holding_close" and holding_unrealized_loss) else "缓冲一般"
            verdict_tone = "orange"
        else:
            verdict_code = "BUFFER_AMPLE"
            if basis == "holding_close" and holding_unrealized_loss:
                h_txt = f"{horizon_h}h+" if runway_capped else f"{(runway_hours or 0.0):.0f}h"
                verdict_label = f"距清扛{h_txt}"
                verdict_tone = "orange"
            else:
                verdict_label = "缓冲充足"
                verdict_tone = "green"

    return SpreadRationalityReport(
        status="ok",
        basis=basis,
        funding_regime=funding_regime,
        projected_funding_rate_a=proj_rate_a,
        projected_funding_rate_b=proj_rate_b,
        steady_funding_rate_a=steady_rate_a,
        steady_funding_rate_b=steady_rate_b,
        projected_net_hourly_pct=projected_net_hourly,
        steady_net_hourly_pct=steady_net_hourly,
        funding_drift_warning=funding_drift_warning,
        next_settlement_net_cf_pct=next_settle_cf,
        next_settlement_minutes=next_settle_min,
        open_spread_pct=open_val,
        close_spread_pct=close_val,
        target_close_pct=target_close,
        book_width_pct=book_width,
        round_trip_fee_pct=rt_fee,
        net_tradable_spread_pct=net_spread,
        holding_unrealized_loss=bool(holding_unrealized_loss),
        index_diff_pct=clean_idx_diff,
        index_divergence_dir=index_divergence_dir,
        pure_contract_net_spread_pct=pure_net_spread,
        runway_hours=runway_hours,
        runway_capped=runway_capped,
        runway_settlements=runway_settlements,
        runway_pure_hours=runway_pure_hours,
        runway_pure_capped=runway_pure_capped,
        includes_interval_switch=includes_switch,
        interval_switch_note=interval_switch_note,
        verdict_code=verdict_code,
        verdict_label=verdict_label,
        verdict_tone=verdict_tone,
    )


def _timeline_cumulative_cf(events: Sequence[SettlementEvent], hold_minutes: float) -> float:
    total = 0.0
    for ev in events:
        if ev.offset_minutes <= hold_minutes + 1e-6:
            total = ev.cumulative_net_cf_pct
        else:
            break
    return total


def _unknown_entry_funding_cf(
    buy_proj: LegFundingProjection,
    sell_proj: LegFundingProjection,
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    hold_minutes: float,
) -> float:
    """WAIT_FOR_EQUILIBRIUM 未知入场时刻的保守资费计数（P1-5：逆风腿 ceil、顺风腿 floor）。"""
    hold_hours = max(0.0, hold_minutes / 60.0)
    total_cf = 0.0
    for proj, leg in ((buy_proj, buy_leg), (sell_proj, sell_leg)):
        if proj.market_type == MarketType.SPOT.value or not proj.interval_hours:
            continue
        iv = float(proj.interval_hours)
        first_cf = _cashflow_for_side(proj.projected_current_rate_pct, proj.side) * proj.notional_weight
        if first_cf < 0:
            hits = max(1, int(ceil(hold_hours / iv))) if hold_hours > 0 else 0
        else:
            hits = int(floor(hold_hours / iv))
        for k in range(hits):
            dh = max(0.5, (k + 0.5) * iv)
            rate = _future_leg_rate_at_hours(proj, leg, delta_hours=dh, settlement_index=k)
            total_cf += _cashflow_for_side(rate, proj.side) * proj.notional_weight
    return total_cf


def _funding_cost_from_cf(net_cf_pct: float) -> float:
    """将净资费现金流转为成本项（正=成本/流血，负=净收益；顺风按 0.7x 折算留安全垫）。"""
    if net_cf_pct < 0:
        return abs(net_cf_pct)
    return -0.70 * net_cf_pct


@dataclass(frozen=True)
class _HistoryProfile:
    bucket_minutes: int
    bucket_count: int
    coverage_span_minutes: float
    reliable: bool
    confidence: str  # high | low | censored | unavailable
    censored_below_pct: float | None
    p10: float | None
    p25: float | None
    p50: float | None
    p75: float | None
    p90: float | None
    p95: float | None
    hist_min: float | None
    hist_max: float | None
    iqr: float
    sigma_robust: float
    recent_p25: float | None
    recent_p50: float | None
    recent_p75: float | None
    max_4h_jump: float
    regime_shift: str
    reversion_anchor_open: float
    exit_book_width_pct: float
    half_life_minutes: float | None
    sorted_bucket_values: tuple[float, ...]


def _build_history_profile(
    raw_history: Sequence[RawSpreadSample],
    *,
    now_ms: int,
    history_source: str,
    censored_below_pct: float | None,
    baseline_fwd: BaselineStats | None,
    baseline_rev: BaselineStats | None,
    live_open_pct: float,
    live_book_width_pct: float,
    close_floor_pct: float,
    min_interval_hours: int,
) -> _HistoryProfile:
    """在未抽稀原始点列上按固定时间桶汇总统计、检测截断与双向制度切换并估计连续桶 AR(1) 半衰期。"""
    valid = [s for s in raw_history if isfinite(s.open_spread_pct) and s.ts_ms > 0]
    if valid:
        min_ts = min(s.ts_ms for s in valid)
        max_ts = max(s.ts_ms for s in valid)
        span_min = max(0.0, (max_ts - min_ts) / 60_000.0)
    else:
        span_min = 0.0

    # 桶粒度：<= 36h 用 5m 桶，否则 15m 桶
    bucket_minutes = 15 if span_min > 36 * 60 else 5
    bucket_ms = bucket_minutes * 60_000
    buckets: dict[int, list[float]] = {}
    width_samples: list[float] = []
    for s in valid:
        b = s.ts_ms // bucket_ms
        buckets.setdefault(b, []).append(float(s.open_spread_pct))
        if s.close_spread_pct is not None and isfinite(s.close_spread_pct):
            w = s.close_spread_pct - s.open_spread_pct
            if isfinite(w) and w >= 0:
                width_samples.append(w)

    ordered_buckets = sorted((b, sum(vs) / len(vs)) for b, vs in buckets.items())
    bucket_count = len(ordered_buckets)
    sorted_vals = sorted(v for _, v in ordered_buckets)

    # 检测 0.5% 左截断（Opus P0-1）
    is_censored = (
        censored_below_pct is not None
        and history_source == "local_opportunity_history"
        and bool(sorted_vals)
        and sorted_vals[0] >= (censored_below_pct - 0.02)
    )
    reliable = (
        bucket_count >= MIN_HISTORY_BUCKETS_RELIABLE
        and span_min >= MIN_HISTORY_COVERAGE_MINUTES
        and not is_censored
    )
    if reliable:
        confidence = "high"
    elif is_censored and bucket_count >= 8:
        confidence = "censored"
    elif bucket_count > 0 or (baseline_fwd is not None and baseline_fwd.sample_count > 0):
        confidence = "low"
    else:
        confidence = "unavailable"

    # 若无原始点列，尝试由正反向 baseline 联合估算参考分位（仅作低置信参考）
    if not sorted_vals:
        synth: list[float] = []
        if baseline_fwd is not None:
            for v in (baseline_fwd.min_val, baseline_fwd.p10, baseline_fwd.p50, baseline_fwd.p90, baseline_fwd.max_val):
                if v is not None and isfinite(v):
                    synth.append(float(v))
        if baseline_rev is not None:
            # 反向样本映射回原坐标：open_orig ≈ -(open_rev + W_now)
            for v in (baseline_rev.min_val, baseline_rev.p10, baseline_rev.p50, baseline_rev.p90, baseline_rev.max_val):
                if v is not None and isfinite(v):
                    synth.append(-(float(v) + live_book_width_pct))
        synth.sort()
        sorted_vals = synth

    if sorted_vals:
        p10 = _percentile(sorted_vals, 0.10)
        p25 = _percentile(sorted_vals, 0.25)
        p50 = _percentile(sorted_vals, 0.50)
        p75 = _percentile(sorted_vals, 0.75)
        p90 = _percentile(sorted_vals, 0.90)
        p95 = _percentile(sorted_vals, 0.95)
        h_min = sorted_vals[0]
        h_max = sorted_vals[-1]
        iqr = max(0.0, p75 - p25)
        abs_devs = sorted(abs(v - p50) for v in sorted_vals)
        mad = _percentile(abs_devs, 0.50)
        sigma_robust = max(iqr / 1.349, 1.4826 * mad, 0.15)
    else:
        p10 = p25 = p50 = p75 = p90 = p95 = h_min = h_max = None
        iqr = 0.0
        sigma_robust = max(0.50, 0.25 * abs(live_open_pct))

    # 真实时间戳近 4h 局部窗口（P1-2）
    cutoff_bucket = (now_ms - 4 * 3600 * 1000) // bucket_ms
    recent_ordered = [(b, v) for b, v in ordered_buckets if b >= cutoff_bucket]
    recent_sorted = sorted(v for _, v in recent_ordered)
    recent_p25 = _percentile(recent_sorted, 0.25) if len(recent_sorted) >= 8 else None
    recent_p50 = _percentile(recent_sorted, 0.50) if len(recent_sorted) >= 8 else None
    recent_p75 = _percentile(recent_sorted, 0.75) if len(recent_sorted) >= 8 else None

    # 近 4h 最大连续单桶跳变（显式 R_tail 依据，P0-2）
    max_4h_jump = 0.0
    for idx in range(1, len(recent_ordered)):
        if recent_ordered[idx][0] - recent_ordered[idx - 1][0] == 1:
            jump = abs(recent_ordered[idx][1] - recent_ordered[idx - 1][1])
            if isfinite(jump) and jump > max_4h_jump:
                max_4h_jump = jump

    # 双向制度切换检测（P1-3）
    regime_shift = "NONE"
    if p50 is not None and recent_p25 is not None and recent_p50 is not None and recent_p75 is not None:
        thresh = max(0.15, 0.5 * iqr)
        if recent_p25 > p50 + thresh:
            regime_shift = "REGIME_SHIFT_ELEVATED_BASIS"
            anchor = 0.5 * p50 + 0.5 * recent_p25
        elif recent_p75 < p50 - thresh:
            regime_shift = "REGIME_SHIFT_NORMALIZING"
            anchor = recent_p50
        else:
            anchor = p50
    elif p50 is not None:
        anchor = p50
    else:
        anchor = close_floor_pct

    # 若样本被 0.5% 左截断，p50 仅为上界，不强抬高锚点，同时上层会禁一键预设
    if is_censored and p10 is not None:
        anchor = min(anchor, p10)

    # 历史平仓盘口宽 W_exit（P0-5：优先用历史 close-open P60，无则用当前实时宽，不做 0.50% 硬截断）
    if len(width_samples) >= 8:
        width_samples.sort()
        exit_width = max(0.0, _percentile(width_samples, 0.60))
    else:
        exit_width = max(0.0, live_book_width_pct)

    # 连续时间桶 AR(1) 半衰期（P1-2 + P2-1：严格连续桶且 0.05 < phi < 0.98）
    half_life_min: float | None = None
    if len(ordered_buckets) >= 14:
        mean_ref = recent_p50 if recent_p50 is not None else (p50 if p50 is not None else 0.0)
        num = 0.0
        den = 0.0
        pair_count = 0
        for idx in range(1, len(ordered_buckets)):
            if ordered_buckets[idx][0] - ordered_buckets[idx - 1][0] != 1:
                continue
            x_prev = ordered_buckets[idx - 1][1] - mean_ref
            x_curr = ordered_buckets[idx][1] - mean_ref
            num += x_curr * x_prev
            den += x_prev * x_prev
            pair_count += 1
        if pair_count >= 12 and den > 1e-9:
            phi = num / den
            if 0.05 < phi < 0.98:
                raw_hl = (-log(2.0) / log(phi)) * bucket_minutes
                if isfinite(raw_hl) and raw_hl > 0:
                    half_life_min = _clamp(raw_hl, 30.0, 240.0)

    return _HistoryProfile(
        bucket_minutes=bucket_minutes,
        bucket_count=bucket_count,
        coverage_span_minutes=span_min,
        reliable=reliable,
        confidence=confidence,
        censored_below_pct=censored_below_pct if is_censored else None,
        p10=p10,
        p25=p25,
        p50=p50,
        p75=p75,
        p90=p90,
        p95=p95,
        hist_min=h_min,
        hist_max=h_max,
        iqr=iqr,
        sigma_robust=sigma_robust,
        recent_p25=recent_p25,
        recent_p50=recent_p50,
        recent_p75=recent_p75,
        max_4h_jump=max_4h_jump,
        regime_shift=regime_shift,
        reversion_anchor_open=anchor,
        exit_book_width_pct=exit_width,
        half_life_minutes=half_life_min,
        sorted_bucket_values=tuple(sorted_vals),
    )


def _select_hold_windows(
    hist: _HistoryProfile,
    events: Sequence[SettlementEvent],
    *,
    min_interval_hours: int,
) -> tuple[float, float]:
    """推导预期持有时长 T_exp 与超时风控窗口 T_worst（多扛 1~2 次逆风结算）。"""
    default_exp = float(min(120, max(60, min_interval_hours * 60)))
    t_exp = hist.half_life_minutes if hist.half_life_minutes is not None else default_exp
    t_exp = _clamp(t_exp, 30.0, 240.0)

    extra_adverse_target = 2 if min_interval_hours <= 2 else 1
    max_worst = 360.0 if min_interval_hours <= 2 else 480.0
    extra_hits = 0
    t_worst = min(max_worst, t_exp + 60.0)
    for ev in events:
        if ev.offset_minutes > t_exp + 1e-6 and ev.net_cf_pct < -0.02:
            extra_hits += 1
            t_worst = min(max_worst, max(t_worst, ev.offset_minutes + 1.0))
            if extra_hits >= extra_adverse_target:
                break
    return t_exp, t_worst


def _compute_tail_risk(
    hist: _HistoryProfile,
    *,
    t_worst_minutes: float,
    buy_proj: LegFundingProjection,
    sell_proj: LegFundingProjection,
    live_book_width_pct: float,
    ladder_500_fully_filled: bool,
) -> float:
    """显式尾部风险公式 R_tail（P0-2：近 4h 单桶跳变 × √T_worst 桶数 + 极端溢价 + 流动性缓冲）。"""
    n_buckets = max(1.0, t_worst_minutes / max(1.0, float(hist.bucket_minutes)))
    jump_tail = min(2.0, hist.max_4h_jump * sqrt(min(n_buckets, 16.0)) * 0.35)
    max_abs_prem = max(
        abs(buy_proj.premium_index_pct or 0.0),
        abs(sell_proj.premium_index_pct or 0.0),
    )
    prem_tail = 0.25 if max_abs_prem >= 12.0 else (0.15 if max_abs_prem >= 8.0 else 0.0)
    liq_tail = 0.0
    if not ladder_500_fully_filled:
        liq_tail += 0.20
    if live_book_width_pct > 1.2:
        liq_tail += min(0.50, 0.25 * (live_book_width_pct - 1.2))
    return _clamp(jump_tail + prem_tail + liq_tail, 0.0, 3.0)


def _positive_risk_at(
    s_open: float,
    *,
    p95_static: float | None,
    sigma_robust: float,
    round_trip_fee_pct: float,
    r_fixed: float,
) -> float:
    """动态防塌陷 Risk(S)（P0-2 + P2-6：S 创新高时分母单调不降，渐近极限 R:R = 5.0）。"""
    eps_floor = max(0.50, 0.5 * round_trip_fee_pct)
    dyn = max(eps_floor, 1.5 * sigma_robust, DYNAMIC_PRICE_RISK_RATIO * abs(s_open))
    if p95_static is not None and isfinite(p95_static):
        price_risk = max(p95_static - s_open, dyn)
    else:
        price_risk = dyn
    return max(0.15, price_risk + r_fixed)


def _solve_optimal_open_spread(
    *,
    target_rr: float,
    breakeven_open_pct: float,
    p95_static: float | None,
    sigma_robust: float,
    round_trip_fee_pct: float,
    r_fixed: float,
    min_net_edge_pct: float = 0.15,
) -> float:
    """在单调区用 60 步二分精确求满足 RR(S*) = target_rr 的唯一最小开仓价差 S*。"""
    floor_s = breakeven_open_pct + max(0.15, min_net_edge_pct)
    if not isfinite(floor_s):
        return 99.0

    def _rr(s: float) -> float:
        risk = _positive_risk_at(
            s,
            p95_static=p95_static,
            sigma_robust=sigma_robust,
            round_trip_fee_pct=round_trip_fee_pct,
            r_fixed=r_fixed,
        )
        return (s - breakeven_open_pct) / risk

    if _rr(floor_s) >= target_rr:
        return floor_s

    lo = floor_s
    hi = max(floor_s + 5.0, abs(floor_s) * 2.0 + 10.0)
    # 扩容上限直到满足或触及理智上限（60%）
    while _rr(hi) < target_rr and hi < 200.0:
        hi *= 2.0
    if _rr(hi) < target_rr:
        return hi

    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if _rr(mid) >= target_rr:
            hi = mid
        else:
            lo = mid
    return hi


def _build_safe_preset(
    *,
    key: str,
    label: str,
    target_rr: float | None,
    open_pct: float,
    close_pct: float,
    breakeven_open_pct: float,
    cross_settlement_breakeven_pct: float,
    reward_pct: float,
    risk_pct: float,
    allow_one_click: bool,
    disabled_reason: str = "",
    requires_manual_close_ack: bool = False,
    manual_close_deadline_ms: int | None = None,
    manual_close_deadline_text: str = "",
    note: str = "",
    strategy_type: str = "SPREAD_REVERSION",
) -> EquilibriumPreset:
    """统一执行 Astro 合法性护栏（P1-6：强制 open > close；负开仓锁定 disable_close=True 且非资费吃息路线禁一键带入）。"""
    safe_open = round(_finite_or(open_pct, 1.0), 4)
    safe_close = round(_finite_or(close_pct, 0.0), 4)
    is_funding_carry = str(strategy_type or "").strip().upper() == "FUNDING_CARRY"
    if safe_open < 0:
        disable_close = True
        intent = "REVERSE_FUNDING_CAPTURE"
        if safe_close >= safe_open:
            safe_close = round(safe_open - 0.05, 4)
        requires_manual_close_ack = True
        if not is_funding_carry:
            allow_one_click = False
            disabled_reason = (
                disabled_reason
                or "负开仓价差在 Astro 仅允许禁用自动清仓(disable_close=True)，与价差回归自动平仓口径冲突，已降级只读"
            )
            neg_note = "负开仓价差无法自动清仓（非资费吃息路线已禁一键带入）"
        else:
            neg_note = "负开仓将自动锁定 disable_close=True，请勾选确认人工平仓监控"
        note = f"{note}；{neg_note}" if note else neg_note
    else:
        disable_close = False
        intent = "SPREAD_REVERSION"
        if safe_close >= safe_open:
            safe_close = round(safe_open - 0.10, 4)

    rr_val = (reward_pct / risk_pct) if (isfinite(reward_pct) and isfinite(risk_pct) and risk_pct > 0 and reward_pct > 0) else None
    if abs(safe_open) > MAX_SANITY_SPREAD_PCT or not isfinite(breakeven_open_pct):
        allow_one_click = False
        disabled_reason = disabled_reason or "保本线或目标开仓价差超出合理范围(>30%)"

    return EquilibriumPreset(
        key=key,
        label=label,
        target_rr=target_rr,
        open_spread_pct=safe_open,
        close_spread_pct=safe_close,
        disable_close=disable_close,
        strategy_intent=intent,
        breakeven_open_pct=round(_finite_or(breakeven_open_pct, 99.0), 4),
        cross_settlement_breakeven_pct=round(_finite_or(cross_settlement_breakeven_pct, 99.0), 4),
        expected_reward_pct=round(_finite_or(reward_pct, 0.0), 4),
        risk_budget_pct=round(max(0.01, _finite_or(risk_pct, 1.0)), 4),
        rr_ratio=rr_val,
        allow_one_click=allow_one_click,
        disabled_reason=disabled_reason,
        requires_manual_close_ack=requires_manual_close_ack,
        manual_close_deadline_ms=manual_close_deadline_ms,
        manual_close_deadline_text=manual_close_deadline_text,
        note=note,
    )


def _same_snapshot_open_slippage(
    ladder: NotionalLadderResult,
    ref_tier: Any,
    *,
    fallback_slip_pct: float,
) -> float:
    """严格基于同一次 depth20 快照计算开仓滑点（杜绝把跨快照行情波动误算为滑点，且未填满浅盘不低于保底滑点）。"""
    floor_slip = max(0.0, float(fallback_slip_pct))
    computed: float | None = None
    if (
        ladder.top_buy_ask is not None
        and ladder.top_sell_bid is not None
        and ref_tier.buy_vwap is not None
        and ref_tier.sell_vwap is not None
    ):
        top_mid = _midpoint_spread_from_prices(float(ladder.top_buy_ask), float(ladder.top_sell_bid))
        exec_mid = _midpoint_spread_from_prices(float(ref_tier.buy_vwap), float(ref_tier.sell_vwap))
        if top_mid is not None and exec_mid is not None:
            computed = max(0.0, top_mid - exec_mid)
    if computed is None and ref_tier.slippage_loss_pct is not None and isfinite(float(ref_tier.slippage_loss_pct)):
        computed = max(0.0, float(ref_tier.slippage_loss_pct))
    if (
        computed is None
        and ladder.top_open_pct is not None
        and isfinite(float(ladder.top_open_pct))
        and ref_tier.executable_open_pct is not None
        and isfinite(float(ref_tier.executable_open_pct))
    ):
        computed = max(0.0, float(ladder.top_open_pct) - float(ref_tier.executable_open_pct))
    if computed is None:
        return floor_slip
    if not ref_tier.fully_filled:
        return max(computed, floor_slip)
    return computed


def _same_snapshot_reverse_slippage(
    ladder: NotionalLadderResult,
    *,
    fallback_slip_pct: float,
) -> float:
    """严格基于同一次 depth20 快照的反向顶档计算反手开仓滑点，不混用旧 ticker 价差；反向未吃满时不低于保底滑点。"""
    floor_slip = max(0.0, float(fallback_slip_pct))
    computed: float | None = None
    if (
        ladder.reverse_top_buy_ask is not None
        and ladder.reverse_top_sell_bid is not None
        and ladder.reverse_buy_vwap is not None
        and ladder.reverse_sell_vwap is not None
    ):
        rev_top_mid = _midpoint_spread_from_prices(
            float(ladder.reverse_top_buy_ask), float(ladder.reverse_top_sell_bid)
        )
        rev_exec_mid = _midpoint_spread_from_prices(
            float(ladder.reverse_buy_vwap), float(ladder.reverse_sell_vwap)
        )
        if rev_top_mid is not None and rev_exec_mid is not None:
            computed = max(0.0, rev_top_mid - rev_exec_mid)
    if computed is None:
        return floor_slip
    if not ladder.reverse_fully_filled:
        return max(computed, floor_slip)
    return computed


def _evaluate_reverse_direction(
    *,
    opp: Opportunity,
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    peer_markets: Sequence[MarketSnapshot],
    hist: _HistoryProfile,
    ladder: NotionalLadderResult | None,
    fee_settings: FeeSettings,
    now: datetime,
    tail_risk_pct: float,
    hard_blocked: bool,
    non_convergent_reason: str,
    trading_schedule: BinanceTradingScheduleSnapshot | None,
    transitions_by_leg_key: dict[tuple[str, str], Any] | None = None,
    premium_funding_memory: RollingPremiumFundingMemory | None = None,
) -> dict[str, Any]:
    """反手综合博弈独立闭式评估（P0-3 原坐标统一 + P1-6 真实反向盘口 + SF 护栏）。"""
    is_sf = opp.type == OpportunityType.SF or buy_leg.market_type == MarketType.SPOT or sell_leg.market_type == MarketType.SPOT
    if is_sf:
        return {
            "status": "unsupported_sf",
            "can_recommend": False,
            "label": "SF 反手需现货底仓（不支持半自动建暂停卡）",
            "live_reverse_open_pct": round(-opp.close_spread_pct, 4),
            "hold_minutes": None,
            "projected_funding_cf_pct": None,
            "reward_pct": None,
            "risk_pct": None,
            "rr_ratio": None,
            "reverse_target_query": None,
            "warnings": ["反向 SF（买合约卖现货）需具备现货底仓或借币，暂不支持一键切换建暂停卡"],
        }

    # 检查真实反向 500U 盘口（P1-6：无反向盘口深度标 degraded 且禁 REVERSE_BETTER）
    has_rev_book = (
        ladder is not None
        and ladder.ok
        and ladder.reverse_buy_vwap is not None
        and ladder.reverse_sell_vwap is not None
        and ladder.reverse_buy_vwap > 0
        and ladder.reverse_sell_vwap > 0
    )
    rev_opp = build_directional_opportunity(
        sell_leg,
        buy_leg,
        mode="FF",
        buy_fee_pct=_leg_fee_pct(fee_settings, sell_leg.exchange, sell_leg.market_type),
        sell_fee_pct=_leg_fee_pct(fee_settings, buy_leg.exchange, buy_leg.market_type),
        safety_slippage_pct=fee_settings.safety_slippage_pct,
        validate_identity=False,
    )
    rev_live_open_bbo = float(rev_opp.open_spread_pct)
    w_now = max(0.0, float(opp.close_spread_pct) - float(opp.open_spread_pct))

    rev_round_trip_fee = 2.0 * (rev_opp.buy_fee_pct + rev_opp.sell_fee_pct)
    if has_rev_book and ladder is not None:
        rev_open_slip = _same_snapshot_reverse_slippage(
            ladder, fallback_slip_pct=fee_settings.safety_slippage_pct
        )
        rev_close_slip = max(rev_open_slip, fee_settings.safety_slippage_pct)
    else:
        rev_open_slip = fee_settings.safety_slippage_pct
        rev_close_slip = fee_settings.safety_slippage_pct
    c_trade_rev = rev_round_trip_fee + rev_open_slip + rev_close_slip

    # 反手方向（买原卖腿 sell_leg、卖原买腿 buy_leg）的终值资费时间轴
    w_rev_buy, w_rev_sell = _notional_weights(sell_leg, buy_leg)
    peer_med_sell = _peer_index_median(peer_markets, target_leg=sell_leg)
    peer_med_buy = _peer_index_median(peer_markets, target_leg=buy_leg)
    rev_buy_ov: float | None = None
    rev_sell_ov: float | None = None
    if premium_funding_memory is not None:
        from app.services.arb_regime_analyzer import resolve_effective_leg_premium

        rb_res = resolve_effective_leg_premium(
            sell_leg, memory=premium_funding_memory, now=now, denoise_instant=True
        )
        rs_res = resolve_effective_leg_premium(
            buy_leg, memory=premium_funding_memory, now=now, denoise_instant=True
        )
        rev_buy_ov = rb_res.effective_pct if rb_res.is_denoised else None
        rev_sell_ov = rs_res.effective_pct if rs_res.is_denoised else None
    rev_buy_proj = project_leg_funding(
        sell_leg,
        side="long",
        now=now,
        notional_weight=w_rev_buy,
        peer_index_median=peer_med_sell,
        trading_schedule=trading_schedule,
        override_premium_pct=rev_buy_ov,
    )
    rev_sell_proj = project_leg_funding(
        buy_leg,
        side="short",
        now=now,
        notional_weight=w_rev_sell,
        peer_index_median=peer_med_buy,
        trading_schedule=trading_schedule,
        override_premium_pct=rev_sell_ov,
    )
    rev_static_events = simulate_funding_timeline(rev_buy_proj, rev_sell_proj, sell_leg, buy_leg, now=now)
    rev_buy_tr = _lookup_leg_transition(transitions_by_leg_key, sell_leg)
    rev_sell_tr = _lookup_leg_transition(transitions_by_leg_key, buy_leg)
    rev_dyn_events = (
        simulate_transition_aware_timeline(
            rev_buy_proj,
            rev_sell_proj,
            sell_leg,
            buy_leg,
            now=now,
            buy_transition=rev_buy_tr,
            sell_transition=rev_sell_tr,
        )
        if (rev_buy_tr is not None or rev_sell_tr is not None)
        else rev_static_events
    )
    rev_events = rev_static_events

    i_buy = rev_buy_proj.interval_hours or 8
    i_sell = rev_sell_proj.interval_hours or 8
    align_hours = min(TIMELINE_HORIZON_HOURS, _lcm(i_buy, i_sell))
    # 选取对齐周期作为反手吃资费持有评估窗（至少覆盖最近 1 次结算）
    first_offset = rev_events[0].offset_minutes if rev_events else 60.0
    hold_minutes = max(float(align_hours * 60), first_offset + 1.0)
    hold_minutes = min(hold_minutes, float(TIMELINE_HORIZON_HOURS * 60))
    # 反手同样执行非对称保守：若周期切换导致反手净息恶化，立即覆写为更差的动态净息
    cf_hold_rev = min(
        _timeline_cumulative_cf(rev_static_events, hold_minutes),
        _timeline_cumulative_cf(rev_dyn_events, hold_minutes),
    )
    cf_1h_rev = min(
        _timeline_cumulative_cf(rev_static_events, max(60.0, first_offset + 1.0)),
        _timeline_cumulative_cf(rev_dyn_events, max(60.0, first_offset + 1.0)),
    )

    # 原坐标统一反手公式（Opus P0-3）：
    # S = opp.open_spread_pct，A = hist.reversion_anchor_open，P_low = 低分位下沿
    s_orig = float(opp.open_spread_pct)
    a_orig = hist.reversion_anchor_open
    p_low = min(a_orig, hist.p10, 0.0) if hist.p10 is not None else min(a_orig, 0.0)

    funding_reward_term = (0.70 * cf_hold_rev) if cf_hold_rev > 0 else cf_hold_rev
    reward_rev = funding_reward_term - c_trade_rev - w_now - max(0.0, s_orig - a_orig)

    eps_floor = max(0.50, 0.5 * rev_round_trip_fee)
    r_carry_decay = 0.30 * max(0.0, cf_hold_rev)
    if rev_buy_proj.interval_rebound_warning or rev_sell_proj.interval_rebound_warning:
        r_carry_decay += 0.25 * max(0.0, cf_1h_rev)
    risk_rev = max(eps_floor, s_orig - p_low) + w_now + r_carry_decay + tail_risk_pct
    rr_rev = (reward_rev / risk_rev) if (risk_rev > 0 and reward_rev > 0) else None

    warnings: list[str] = []
    status = "ok"
    can_recommend = True
    if not has_rev_book:
        status = "degraded"
        can_recommend = False
        warnings.append("缺少反向 500U 真实盘口深度，反手评估降级为只读参考（禁止自动推荐反手）")
    elif not ladder.reverse_fully_filled:  # type: ignore[union-attr]
        warnings.append("反向盘口 500U 档未能完全吃满，滑点风险偏高")
    if hard_blocked:
        can_recommend = False
        warnings.append(non_convergent_reason or "存在硬红灯/不可收敛告警，反手同样禁止盲开")
    if rev_live_open_bbo < 0:
        warnings.append("反手为负基差吃资费模式：建卡将锁定 disableClose=true，无自动止损，资费翻转需及时手动离场")

    rev_strategy = "FUNDING_CARRY" if (cf_hold_rev > 0 and rev_live_open_bbo <= 0.25) else "SPREAD_REVERSION"
    rev_query = {
        "symbol": opp.symbol.upper(),
        "pair_type": "FR" if opp.type == OpportunityType.FF else opp.type.value,
        "buy_exchange": sell_leg.exchange.lower(),
        "buy_market_type": sell_leg.market_type.value,
        "buy_raw_symbol": sell_leg.raw_symbol,
        "buy_hl_dex": sell_leg.dex,
        "sell_exchange": buy_leg.exchange.lower(),
        "sell_market_type": buy_leg.market_type.value,
        "sell_raw_symbol": buy_leg.raw_symbol,
        "sell_hl_dex": buy_leg.dex,
        "strategy_type": rev_strategy,
    }

    return {
        "status": status,
        "can_recommend": can_recommend,
        "label": f"反手：多 {sell_leg.exchange} / 空 {buy_leg.exchange}",
        "live_reverse_open_pct": round(rev_live_open_bbo, 4),
        "hold_minutes": round(hold_minutes, 1),
        "projected_1h_cf_pct": round(cf_1h_rev, 4),
        "projected_funding_cf_pct": round(cf_hold_rev, 4),
        "trade_cost_pct": round(c_trade_rev, 4),
        "reverse_open_slippage_pct": round(rev_open_slip, 4),
        "reverse_min_depth_usdt": round(float(ladder.reverse_min_depth_usdt), 2) if (has_rev_book and ladder and ladder.reverse_min_depth_usdt is not None) else None,
        "reward_pct": round(reward_rev, 4),
        "risk_pct": round(risk_rev, 4),
        "rr_ratio": round(rr_rev, 2) if rr_rev is not None else None,
        "reverse_target_query": rev_query,
        "warnings": warnings,
    }


def _is_eligible_peer_leg(
    m: MarketSnapshot,
    *,
    now: datetime,
    blocked_exchanges: frozenset[str],
    frozen_keys: frozenset[tuple[str, str, str]],
) -> bool:
    """同币横向 PK 严格单腿准入门禁（P0-5：过滤估算参考价、休市、死盘口、黑名单所）。"""
    ex = m.exchange.strip().lower()
    if venues_match_any(blocked_exchanges, ex, m.dex, m.raw_symbol):
        return False
    if m.market_type != MarketType.FUTURE:
        return False
    if not _has_executable_book(m):
        return False
    if not is_market_snapshot_tradable(m, _as_utc(now)):
        return False
    if (ex, m.market_type.value, m.raw_symbol) in frozen_keys:
        return False
    return True


def _build_peer_comparison(
    *,
    opp: Opportunity,
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    peer_markets: Sequence[MarketSnapshot],
    baseline: RollingSpreadBaseline | None,
    fee_settings: FeeSettings,
    card_settings: AstroCardSettings,
    risk_settings: RiskSettings | None,
    excluded_exchanges: frozenset[str],
    frozen_keys: frozenset[tuple[str, str, str]],
    now: datetime,
    now_s: int,
    target_rr: float,
    current_row: dict[str, Any],
    trading_schedule: BinanceTradingScheduleSnapshot | None,
    transitions_by_leg_key: dict[tuple[str, str], Any] | None = None,
    premium_funding_memory: RollingPremiumFundingMemory | None = None,
) -> tuple[dict[str, Any], ...]:
    """零额外网络开销生成同币 Top-6 合法合约路线横向 PK（复现同币多所对比）。"""
    if buy_leg.market_type != MarketType.FUTURE or sell_leg.market_type != MarketType.FUTURE:
        return (current_row,)

    blocked = set(excluded_exchanges)
    if risk_settings is not None:
        blocked |= ignored_exchange_set(risk_settings)
        blocked |= {ex.strip().lower() for ex in risk_settings.triage_muted_exchanges if ex and ex.strip()}
    blocked_frozen = frozenset(blocked)

    eligible_legs = [
        m
        for m in peer_markets
        if _is_eligible_peer_leg(m, now=now, blocked_exchanges=blocked_frozen, frozen_keys=frozen_keys)
    ]

    def _route_id(a: MarketSnapshot, b: MarketSnapshot) -> tuple[str, str, str, str]:
        return (a.exchange.lower(), a.raw_symbol, b.exchange.lower(), b.raw_symbol)

    seen_routes: set[tuple[str, str, str, str]] = {_route_id(buy_leg, sell_leg)}
    candidate_pairs: list[tuple[MarketSnapshot, MarketSnapshot]] = []

    # 1) 优先收集「同买腿配不同卖腿」（直接对应用户截图 BARD okx->bybit/bitget/binance）
    for other in eligible_legs:
        if other.exchange.lower() == buy_leg.exchange.lower():
            continue
        rid = _route_id(buy_leg, other)
        if rid in seen_routes:
            continue
        if not same_asset_eligible(buy_leg, other):
            continue
        val = validate_pair(buy_leg, other, now=_as_utc(now))
        if not val.capabilities.same_asset_opportunity:
            continue
        if risk_settings is not None:
            if route_is_muted(
                opp.symbol,
                buy_leg.exchange,
                other.exchange,
                risk_settings,
                now,
                buy_hl_dex=buy_leg.dex,
                sell_hl_dex=other.dex,
                buy_raw_symbol=buy_leg.raw_symbol,
                sell_raw_symbol=other.raw_symbol,
            ):
                continue
            if matching_exchange_symbol_mutes(
                opp.symbol,
                buy_leg.exchange,
                other.exchange,
                risk_settings,
                now,
                buy_hl_dex=buy_leg.dex,
                sell_hl_dex=other.dex,
                buy_raw_symbol=buy_leg.raw_symbol,
                sell_raw_symbol=other.raw_symbol,
            ):
                continue
        seen_routes.add(rid)
        candidate_pairs.append((buy_leg, other))

    # 2) 补充同币其他热门合约腿组合（只取价差为正的前几个，防组合爆炸）
    extra_pairs: list[tuple[float, MarketSnapshot, MarketSnapshot]] = []
    for a in eligible_legs:
        for b in eligible_legs:
            if a.exchange.lower() == b.exchange.lower():
                continue
            rid = _route_id(a, b)
            if rid in seen_routes:
                continue
            if not same_asset_eligible(a, b):
                continue
            val = validate_pair(a, b, now=_as_utc(now))
            if not val.capabilities.same_asset_opportunity:
                continue
            if risk_settings is not None:
                if route_is_muted(
                    opp.symbol,
                    a.exchange,
                    b.exchange,
                    risk_settings,
                    now,
                    buy_hl_dex=a.dex,
                    sell_hl_dex=b.dex,
                    buy_raw_symbol=a.raw_symbol,
                    sell_raw_symbol=b.raw_symbol,
                ):
                    continue
                if matching_exchange_symbol_mutes(
                    opp.symbol,
                    a.exchange,
                    b.exchange,
                    risk_settings,
                    now,
                    buy_hl_dex=a.dex,
                    sell_hl_dex=b.dex,
                    buy_raw_symbol=a.raw_symbol,
                    sell_raw_symbol=b.raw_symbol,
                ):
                    continue
            sp = _midpoint_spread_from_prices(a.ask, b.bid)
            if sp is not None and sp > 0:
                extra_pairs.append((sp, a, b))
    extra_pairs.sort(key=lambda item: item[0], reverse=True)
    for _, a, b in extra_pairs[:6]:
        rid = _route_id(a, b)
        if rid not in seen_routes:
            seen_routes.add(rid)
            candidate_pairs.append((a, b))

    rows: list[dict[str, Any]] = [current_row]
    for a, b in candidate_pairs[:10]:
        p_opp = build_directional_opportunity(
            a,
            b,
            mode="FF",
            buy_fee_pct=_leg_fee_pct(fee_settings, a.exchange, a.market_type),
            sell_fee_pct=_leg_fee_pct(fee_settings, b.exchange, b.market_type),
            safety_slippage_pct=fee_settings.safety_slippage_pct,
            validate_identity=False,
        )
        wb, ws = _notional_weights(a, b)
        med_a = _peer_index_median(peer_markets, target_leg=a)
        med_b = _peer_index_median(peer_markets, target_leg=b)
        pa_ov: float | None = None
        pb_ov: float | None = None
        if premium_funding_memory is not None:
            from app.services.arb_regime_analyzer import resolve_effective_leg_premium

            ra = resolve_effective_leg_premium(a, memory=premium_funding_memory, now=now, denoise_instant=True)
            rb = resolve_effective_leg_premium(b, memory=premium_funding_memory, now=now, denoise_instant=True)
            pa_ov = ra.effective_pct if ra.is_denoised else None
            pb_ov = rb.effective_pct if rb.is_denoised else None
        bp = project_leg_funding(
            a,
            side="long",
            now=now,
            notional_weight=wb,
            peer_index_median=med_a,
            trading_schedule=trading_schedule,
            override_premium_pct=pa_ov,
        )
        sp_leg = project_leg_funding(
            b,
            side="short",
            now=now,
            notional_weight=ws,
            peer_index_median=med_b,
            trading_schedule=trading_schedule,
            override_premium_pct=pb_ov,
        )
        evs_static = simulate_funding_timeline(bp, sp_leg, a, b, now=now)
        a_tr = _lookup_leg_transition(transitions_by_leg_key, a)
        b_tr = _lookup_leg_transition(transitions_by_leg_key, b)
        evs_dyn = (
            simulate_transition_aware_timeline(
                bp, sp_leg, a, b, now=now, buy_transition=a_tr, sell_transition=b_tr
            )
            if (a_tr is not None or b_tr is not None)
            else evs_static
        )
        i_min = min(bp.interval_hours or 8, sp_leg.interval_hours or 8)
        align_h = min(TIMELINE_HORIZON_HOURS, _lcm(bp.interval_hours or 8, sp_leg.interval_hours or 8))
        cf_1h_w = max(60.0, (evs_static[0].offset_minutes + 1.0) if evs_static else 60.0)
        cf_1h = min(_timeline_cumulative_cf(evs_static, cf_1h_w), _timeline_cumulative_cf(evs_dyn, cf_1h_w))
        cf_align = min(
            _timeline_cumulative_cf(evs_static, float(align_h * 60)),
            _timeline_cumulative_cf(evs_dyn, float(align_h * 60)),
        )
        evs = (
            evs_dyn
            if _timeline_cumulative_cf(evs_dyn, float(TIMELINE_HORIZON_HOURS * 60))
            < _timeline_cumulative_cf(evs_static, float(TIMELINE_HORIZON_HOURS * 60)) - 1e-6
            else evs_static
        )

        # 联合正反向内存 baseline 消除 >0 左截断（P0-5），HL 多子 DEX 不混用无 dex 键
        use_base = baseline is not None and not ((a.dex and a.dex != "main") or (b.dex and b.dex != "main"))
        b_fwd = (
            baseline.stats(baseline_route_key("FF", opp.symbol, a.exchange, a.market_type.value, b.exchange, b.market_type.value), current_spread_pct=p_opp.open_spread_pct, now_s=now_s)
            if use_base and baseline is not None
            else None
        )
        b_rev = (
            baseline.stats(baseline_route_key("FF", opp.symbol, b.exchange, b.market_type.value, a.exchange, a.market_type.value), current_spread_pct=-p_opp.close_spread_pct, now_s=now_s)
            if use_base and baseline is not None
            else None
        )
        w_book = max(0.0, float(p_opp.close_spread_pct) - float(p_opp.open_spread_pct))
        hist_p = _build_history_profile(
            (),
            now_ms=int(_as_utc(now).timestamp() * 1000),
            history_source="none",
            censored_below_pct=None,
            baseline_fwd=b_fwd,
            baseline_rev=b_rev,
            live_open_pct=p_opp.open_spread_pct,
            live_book_width_pct=w_book,
            close_floor_pct=card_settings.close_position_floor_pct,
            min_interval_hours=i_min,
        )
        t_exp, t_worst = _select_hold_windows(hist_p, evs, min_interval_hours=i_min)
        cf_exp = _timeline_cumulative_cf(evs, t_exp)
        cf_worst = _timeline_cumulative_cf(evs, t_worst)
        f_exp = _funding_cost_from_cf(cf_exp)
        r_over = max(0.0, (-cf_worst) - max(0.0, -cf_exp))
        rt_fee = 2.0 * (p_opp.buy_fee_pct + p_opp.sell_fee_pct)
        trade_cost = rt_fee + 2.0 * fee_settings.safety_slippage_pct
        s_exit = hist_p.reversion_anchor_open + hist_p.exit_book_width_pct
        s_be = s_exit + trade_cost + f_exp
        r_tail = _compute_tail_risk(
            hist_p,
            t_worst_minutes=t_worst,
            buy_proj=bp,
            sell_proj=sp_leg,
            live_book_width_pct=w_book,
            ladder_500_fully_filled=True,
        )
        s_star = _solve_optimal_open_spread(
            target_rr=target_rr,
            breakeven_open_pct=s_be,
            p95_static=hist_p.p95 if hist_p.reliable else None,
            sigma_robust=hist_p.sigma_robust,
            round_trip_fee_pct=rt_fee,
            r_fixed=r_over + r_tail,
        )
        cur_reward = p_opp.open_spread_pct - s_be
        cur_risk = _positive_risk_at(
            p_opp.open_spread_pct,
            p95_static=hist_p.p95 if hist_p.reliable else None,
            sigma_robust=hist_p.sigma_robust,
            round_trip_fee_pct=rt_fee,
            r_fixed=r_over + r_tail,
        )
        cur_rr = (cur_reward / cur_risk) if (cur_reward > 0 and cur_risk > 0) else None
        if s_be > MAX_SANITY_SPREAD_PCT or s_star > MAX_SANITY_SPREAD_PCT:
            zone = "UNATTRACTIVE"
        elif cur_rr is not None and cur_rr >= target_rr and p_opp.open_spread_pct >= s_star:
            zone = "WAIT_FOR_EQUILIBRIUM"  # 轻量 PK 未拉 20 档深度与无偏 K 线，保守标等待核验
        elif s_star <= max(p_opp.open_spread_pct, hist_p.p95 or p_opp.open_spread_pct) + 1.5:
            zone = "WAIT_FOR_EQUILIBRIUM"
        else:
            zone = "UNATTRACTIVE"

        rows.append({
            "is_current": False,
            "symbol": opp.symbol.upper(),
            "buy_exchange": a.exchange.lower(),
            "buy_market_type": a.market_type.value,
            "buy_raw_symbol": a.raw_symbol,
            "buy_hl_dex": a.dex,
            "sell_exchange": b.exchange.lower(),
            "sell_market_type": b.market_type.value,
            "sell_raw_symbol": b.raw_symbol,
            "sell_hl_dex": b.dex,
            "buy_interval_hours": bp.interval_hours,
            "sell_interval_hours": sp_leg.interval_hours,
            "live_open_pct": round(p_opp.open_spread_pct, 4),
            "next_1h_funding_pct": round(cf_1h, 4),
            "aligned_funding_pct": round(cf_align, 4),
            "aligned_hours": align_h,
            "breakeven_pct": round(s_be, 4),
            "recommended_open_pct": round(s_star, 4),
            "current_rr": round(cur_rr, 2) if cur_rr is not None else None,
            "action_zone": zone,
            "twap_ramping_warning": bool(bp.twap_ramping_warning or sp_leg.twap_ramping_warning),
        })

    # 排序：当前路线始终保留；按 (是否正向正 R:R, current_rr 降序, 距推荐点越近优先) 取 Top-6
    others = [r for r in rows if not r["is_current"]]
    others.sort(
        key=lambda r: (
            1 if (r["current_rr"] is not None and r["current_rr"] > 0) else 0,
            r["current_rr"] if r["current_rr"] is not None else -1.0,
            -(r["recommended_open_pct"] - r["live_open_pct"]),
        ),
        reverse=True,
    )
    return tuple([current_row, *others[:5]])


def analyze_route_equilibrium(
    *,
    opp: Opportunity,
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    peer_markets: Sequence[MarketSnapshot] = (),
    raw_history: Sequence[RawSpreadSample] = (),
    history_source: str = "none",
    censored_below_pct: float | None = None,
    baseline: RollingSpreadBaseline | None = None,
    baseline_fwd: BaselineStats | None = None,
    baseline_rev: BaselineStats | None = None,
    ladder: NotionalLadderResult | None = None,
    fee_settings: FeeSettings | None = None,
    card_settings: AstroCardSettings | None = None,
    risk_settings: RiskSettings | None = None,
    excluded_exchanges: frozenset[str] = frozenset(),
    frozen_keys: frozenset[tuple[str, str, str]] = frozenset(),
    now: datetime | None = None,
    target_rr: float = DEFAULT_TARGET_RR,
    hard_blocked: bool = False,
    non_convergent_reason: str = "",
    trading_schedule: BinanceTradingScheduleSnapshot | None = None,
    strategy_type: str = "SPREAD_REVERSION",
    transitions_by_leg_key: dict[tuple[str, str], Any] | None = None,
    premium_funding_memory: RollingPremiumFundingMemory | None = None,
) -> EquilibriumAnalysis:
    """核心入口：计算单路线终值资费时间轴、保本线、最优平衡开仓点、三档预设、反手博弈与同币 PK。"""
    current = _as_utc(now or datetime.now(UTC))
    now_ms = int(current.timestamp() * 1000)
    now_s = int(current.timestamp())
    fees = fee_settings or FeeSettings()
    cards = card_settings or AstroCardSettings()
    rr_target = normalize_target_rr(target_rr)

    live_open_bbo = _finite_or(opp.open_spread_pct, 0.0)
    live_close_bbo = _finite_or(opp.close_spread_pct, live_open_bbo)
    live_book_width = max(0.0, live_close_bbo - live_open_bbo)

    # 1) 双腿终值资费推算与离散时间轴（可选接入 HL 短窗去噪记忆确保双腿表溢价与预计结算 100% 同源）
    w_buy, w_sell = _notional_weights(buy_leg, sell_leg)
    peer_med_buy = _peer_index_median(peer_markets, target_leg=buy_leg)
    peer_med_sell = _peer_index_median(peer_markets, target_leg=sell_leg)
    buy_ov: float | None = None
    sell_ov: float | None = None
    if premium_funding_memory is not None:
        from app.services.arb_regime_analyzer import resolve_effective_leg_premium

        res_b = resolve_effective_leg_premium(
            buy_leg, memory=premium_funding_memory, now=current, denoise_instant=True
        )
        res_s = resolve_effective_leg_premium(
            sell_leg, memory=premium_funding_memory, now=current, denoise_instant=True
        )
        buy_ov = res_b.effective_pct if res_b.is_denoised else None
        sell_ov = res_s.effective_pct if res_s.is_denoised else None
    buy_proj = project_leg_funding(
        buy_leg,
        side="long",
        now=current,
        notional_weight=w_buy,
        peer_index_median=peer_med_buy,
        trading_schedule=trading_schedule,
        override_premium_pct=buy_ov,
    )
    sell_proj = project_leg_funding(
        sell_leg,
        side="short",
        now=current,
        notional_weight=w_sell,
        peer_index_median=peer_med_sell,
        trading_schedule=trading_schedule,
        override_premium_pct=sell_ov,
    )
    static_timeline = simulate_funding_timeline(buy_proj, sell_proj, buy_leg, sell_leg, now=current)
    buy_tr = _lookup_leg_transition(transitions_by_leg_key, buy_leg)
    sell_tr = _lookup_leg_transition(transitions_by_leg_key, sell_leg)
    end_8h_u = current + timedelta(hours=TIMELINE_HORIZON_HOURS)
    buy_sw_spec = (
        _extract_transition_switch_spec(
            buy_tr, now_u=current, end_u=end_8h_u, current_interval_hours=buy_proj.interval_hours or 8
        )
        if buy_proj.market_type != MarketType.SPOT.value
        else None
    )
    sell_sw_spec = (
        _extract_transition_switch_spec(
            sell_tr, now_u=current, end_u=end_8h_u, current_interval_hours=sell_proj.interval_hours or 8
        )
        if sell_proj.market_type != MarketType.SPOT.value
        else None
    )
    has_dyn_switch = (buy_sw_spec is not None) or (sell_sw_spec is not None)
    dynamic_timeline = (
        simulate_transition_aware_timeline(
            buy_proj,
            sell_proj,
            buy_leg,
            sell_leg,
            now=current,
            buy_transition=buy_tr,
            sell_transition=sell_tr,
        )
        if has_dyn_switch
        else static_timeline
    )
    static_8h_cf = _timeline_cumulative_cf(static_timeline, float(TIMELINE_HORIZON_HOURS * 60))
    dynamic_8h_cf = _timeline_cumulative_cf(dynamic_timeline, float(TIMELINE_HORIZON_HOURS * 60))
    timeline = dynamic_timeline if (has_dyn_switch and dynamic_8h_cf < static_8h_cf - 1e-6) else static_timeline

    intervals = [iv for iv in (buy_proj.interval_hours, sell_proj.interval_hours) if iv is not None and iv > 0]
    min_iv = min(intervals) if intervals else 8
    align_hours = min(TIMELINE_HORIZON_HOURS, _lcm(intervals[0], intervals[-1])) if intervals else 8

    # 2) 未抽稀历史分桶统计、截断与双向制度切换
    hist = _build_history_profile(
        raw_history,
        now_ms=now_ms,
        history_source=history_source,
        censored_below_pct=censored_below_pct,
        baseline_fwd=baseline_fwd,
        baseline_rev=baseline_rev,
        live_open_pct=live_open_bbo,
        live_book_width_pct=live_book_width,
        close_floor_pct=cards.close_position_floor_pct,
        min_interval_hours=min_iv,
    )
    t_exp, t_worst = _select_hold_windows(hist, timeline, min_interval_hours=min_iv)

    # 3) 统一 BBO 往返交易成本（同一次 depth20 快照中点分母算滑点，绝不把跨快照行情波动误算为滑点或负滑点）
    round_trip_fee = 2.0 * (float(opp.buy_fee_pct) + float(opp.sell_fee_pct))
    ladder_500_filled = False
    open_slip = float(fees.safety_slippage_pct)
    if ladder is not None and ladder.ok and ladder.tiers:
        ref_tier = min(ladder.tiers, key=lambda t: abs(t.notional_usdt - 500.0))
        ladder_500_filled = bool(ref_tier.fully_filled)
        open_slip = _same_snapshot_open_slippage(
            ladder, ref_tier, fallback_slip_pct=fees.safety_slippage_pct
        )
    close_slip = max(open_slip, float(fees.safety_slippage_pct))
    total_trade_cost = round_trip_fee + open_slip + close_slip

    # 4) 预期清仓线 S_exit*（P0-5：与推荐器 100% 同源）与持有期资费成本
    expected_exit = hist.reversion_anchor_open + hist.exit_book_width_pct

    # 实时进场 vs 挂单未知入场双视角保守取资费（P1-5）+ 非对称动态切换保守合并（模块 2.2）
    static_cf_exp_now = _timeline_cumulative_cf(static_timeline, t_exp)
    static_cf_worst_now = _timeline_cumulative_cf(static_timeline, t_worst)
    dyn_cf_exp_now = _timeline_cumulative_cf(dynamic_timeline, t_exp)
    dyn_cf_worst_now = _timeline_cumulative_cf(dynamic_timeline, t_worst)
    cf_exp_now = min(static_cf_exp_now, dyn_cf_exp_now) if has_dyn_switch else static_cf_exp_now
    cf_worst_now = min(static_cf_worst_now, dyn_cf_worst_now) if has_dyn_switch else static_cf_worst_now
    cf_exp_unknown = _unknown_entry_funding_cf(buy_proj, sell_proj, buy_leg, sell_leg, t_exp)
    cf_worst_unknown = _unknown_entry_funding_cf(buy_proj, sell_proj, buy_leg, sell_leg, t_worst)

    f_exp_now = _funding_cost_from_cf(cf_exp_now)
    f_exp_wait = _funding_cost_from_cf(min(cf_exp_now, cf_exp_unknown))
    overrun_now = max(0.0, (-cf_worst_now) - max(0.0, -cf_exp_now))
    overrun_wait = max(0.0, (-min(cf_worst_now, cf_worst_unknown)) - max(0.0, -min(cf_exp_now, cf_exp_unknown)))

    tail_risk = _compute_tail_risk(
        hist,
        t_worst_minutes=t_worst,
        buy_proj=buy_proj,
        sell_proj=sell_proj,
        live_book_width_pct=live_book_width,
        ladder_500_fully_filled=ladder_500_filled,
    )

    s_be_now = expected_exit + total_trade_cost + f_exp_now
    s_be_wait = expected_exit + total_trade_cost + f_exp_wait
    p95_static = hist.p95 if hist.reliable else None

    # 当前价差实时 R:R（基于现在立刻入场的精确时间轴）
    current_reward = live_open_bbo - s_be_now
    current_risk = _positive_risk_at(
        live_open_bbo,
        p95_static=p95_static,
        sigma_robust=hist.sigma_robust,
        round_trip_fee_pct=round_trip_fee,
        r_fixed=overrun_now + tail_risk,
    )
    current_rr = (current_reward / current_risk) if (current_reward > 0 and current_risk > 0) else None

    # 求解最优挂单开仓点 S*：若当前即满足 ENTER_NOW 条件，沿用实时时间轴；否则按未知入场保守时间轴求挂单点
    s_star_now = _solve_optimal_open_spread(
        target_rr=rr_target,
        breakeven_open_pct=s_be_now,
        p95_static=p95_static,
        sigma_robust=hist.sigma_robust,
        round_trip_fee_pct=round_trip_fee,
        r_fixed=overrun_now + tail_risk,
    )
    s_star_wait = _solve_optimal_open_spread(
        target_rr=rr_target,
        breakeven_open_pct=s_be_wait,
        p95_static=p95_static,
        sigma_robust=hist.sigma_robust,
        round_trip_fee_pct=round_trip_fee,
        r_fixed=overrun_wait + tail_risk,
    )

    is_new_extreme = (hist.hist_max is not None and live_open_bbo > hist.hist_max)
    is_elevated_regime = hist.regime_shift == "REGIME_SHIFT_ELEVATED_BASIS"

    # 若当前实时即达标且历史可靠且非创新高/硬拦截，采用立即进场口径；否则采用挂单未知入场口径
    immediately_qualifies = (
        not hard_blocked
        and hist.reliable
        and not is_new_extreme
        and not is_elevated_regime
        and current_rr is not None
        and current_rr >= rr_target
        and live_open_bbo >= s_star_now
        and s_be_now <= MAX_SANITY_SPREAD_PCT
    )
    if immediately_qualifies:
        active_be = s_be_now
        active_overrun = overrun_now
        active_f_exp = f_exp_now
        recommended_open = max(s_star_now, live_open_bbo - 0.05)
    else:
        active_be = s_be_wait
        active_overrun = overrun_wait
        active_f_exp = f_exp_wait
        recommended_open = s_star_wait

    rec_reward = recommended_open - active_be
    rec_risk = _positive_risk_at(
        recommended_open,
        p95_static=p95_static,
        sigma_robust=hist.sigma_robust,
        round_trip_fee_pct=round_trip_fee,
        r_fixed=active_overrun + tail_risk,
    )
    rec_rr = (rec_reward / rec_risk) if (rec_reward > 0 and rec_risk > 0) else None

    # 历史触达占比（P2-4：诚实命名，有效样本 >= 24 才输出）
    exceed_ratio: float | None = None
    if hist.reliable and len(hist.sorted_bucket_values) >= MIN_HISTORY_BUCKETS_RELIABLE:
        hits = sum(1 for v in hist.sorted_bucket_values if v >= recommended_open)
        exceed_ratio = hits / len(hist.sorted_bucket_values) * 100.0

    # 动作评级判定
    block_card_creation = False
    warnings: list[str] = []
    rationale: list[str] = []

    if not isfinite(active_be) or active_be > MAX_SANITY_SPREAD_PCT or recommended_open > MAX_SANITY_SPREAD_PCT:
        action_zone = "UNATTRACTIVE"
        block_card_creation = True
        warnings.append(f"保本线({active_be:.2f}%)或达标开仓点({recommended_open:.2f}%)超过 {MAX_SANITY_SPREAD_PCT:.0f}% 合理上限，已阻断盲建暂停卡")
    elif hard_blocked:
        action_zone = "UNATTRACTIVE"
        warnings.append(non_convergent_reason or "存在硬红灯/退市/不可收敛风险，均值回归假设失效，已熔断三档预设")
    elif immediately_qualifies:
        action_zone = "ENTER_NOW"
        rationale.append(
            f"当前实时价差 {live_open_bbo:.2f}% 已高于目标 {rr_target:.1f}x 平衡点 {s_star_now:.2f}%（实时 R:R {current_rr:.2f}x）"
        )
    else:
        reachable_cap = max(
            hist.p95 if hist.p95 is not None else live_open_bbo,
            hist.hist_max if hist.hist_max is not None else live_open_bbo,
            live_open_bbo,
        ) + max(0.50, 1.0 * hist.iqr)
        if recommended_open <= reachable_cap:
            action_zone = "WAIT_FOR_EQUILIBRIUM"
        else:
            action_zone = "UNATTRACTIVE"

    # 详细告警组装
    if buy_proj.twap_ramping_warning or sell_proj.twap_ramping_warning:
        warnings.append("谨防周期初表面费率误导：当前溢价指数偏深，按本周期终值推算净资费将显著恶化")
    if not hist.reliable:
        if hist.confidence == "censored":
            warnings.append(
                f"历史样本受本地 {hist.censored_below_pct:.1f}% 截断影响且缺少无偏 K 线，回归锚仅为上界；已降级只读并禁用一键预设"
            )
        else:
            warnings.append(
                f"历史覆盖不足（{hist.bucket_count} 桶 / {hist.coverage_span_minutes / 60.0:.1f}h，需 ≥24 桶且 ≥6h）；已禁止 ENTER_NOW 与一键预设"
            )
    if is_new_extreme:
        warnings.append("当前价差创观测期新极值、缺乏上方历史支撑，动作已封顶为等待观察")
    if is_elevated_regime:
        warnings.append("近 4h 基差中枢显著抬升（REGIME_SHIFT_ELEVATED_BASIS），已将回归锚上移并禁止直接 ENTER_NOW")
    elif hist.regime_shift == "REGIME_SHIFT_NORMALIZING":
        rationale.append("近 4h 脉冲退潮（REGIME_SHIFT_NORMALIZING），回归锚已切向近 4h 中位数防清仓线高挂")
    if live_book_width > 1.2:
        warnings.append(f"当前双腿盘口总宽达 {live_book_width:.2f}%，流动性偏薄，平仓成本显著抬高")
    if buy_proj.offhours_half_premium or sell_proj.offhours_half_premium:
        rationale.append("已按 Binance TradFi 休市半溢价制度折算资费外推")
    if max(abs(buy_proj.premium_index_pct or 0.0), abs(sell_proj.premium_index_pct or 0.0)) >= 8.0:
        warnings.append("标的处于极端贴水/高溢价区，3x 杠杆下单腿强平距离约 30%，谨防插针强平退化为裸单（liquidation_proximity）")

    rationale.append(
        f"回归锚 {hist.reversion_anchor_open:.2f}% + 历史平仓宽 {hist.exit_book_width_pct:.2f}% = 统一预期清仓位 {expected_exit:.2f}%；往返滑费 {total_trade_cost:.2f}%，预计持仓 {t_exp:.0f}m 资费项 {active_f_exp:+.2f}%"
    )

    # 5) 4 档时间窗口现金流摘要
    first_ev = timeline[0] if timeline else None
    first_adverse_ev = next((ev for ev in timeline if ev.net_cf_pct < -0.02), None)
    second_ev = timeline[1] if len(timeline) >= 2 else first_ev
    horizon_summaries: list[dict[str, Any]] = []
    if first_ev is not None and first_ev.offset_minutes >= 10.0:
        horizon_summaries.append({
            "key": "PRE_SETTLEMENT",
            "label": f"结算前 ({first_ev.offset_minutes:.0f}m 内)",
            "hold_minutes": round(max(1.0, first_ev.offset_minutes - 1.0), 1),
            "net_funding_cf_pct": 0.0,
            "breakeven_open_pct": round(expected_exit + total_trade_cost, 4),
        })
    if first_ev is not None:
        cf1 = first_ev.cumulative_net_cf_pct
        horizon_summaries.append({
            "key": "ONE_HIT",
            "label": f"过 1 次结算 ({first_ev.offset_minutes:.0f}m)",
            "hold_minutes": round(first_ev.offset_minutes, 1),
            "net_funding_cf_pct": round(cf1, 4),
            "breakeven_open_pct": round(expected_exit + total_trade_cost + _funding_cost_from_cf(cf1), 4),
        })
    if second_ev is not None and second_ev is not first_ev:
        cf2 = second_ev.cumulative_net_cf_pct
        horizon_summaries.append({
            "key": "TWO_HITS",
            "label": f"过 2 次结算 ({second_ev.offset_minutes:.0f}m)",
            "hold_minutes": round(second_ev.offset_minutes, 1),
            "net_funding_cf_pct": round(cf2, 4),
            "breakeven_open_pct": round(expected_exit + total_trade_cost + _funding_cost_from_cf(cf2), 4),
        })
    cf_align = _timeline_cumulative_cf(timeline, float(align_hours * 60))
    horizon_summaries.append({
        "key": "ALIGNED_CYCLE",
        "label": f"对齐周期 ({align_hours}h)",
        "hold_minutes": float(align_hours * 60),
        "net_funding_cf_pct": round(cf_align, 4),
        "breakeven_open_pct": round(expected_exit + total_trade_cost + _funding_cost_from_cf(cf_align), 4),
    })

    # 6) 三档策略预设（P0-4 快枪档严格降级 + P0-1 覆盖不足禁一键 + P1-9 不可收敛熔断）
    base_one_click_ok = (not hard_blocked) and hist.reliable and (not block_card_creation)
    base_disable_reason = (
        non_convergent_reason or "存在硬红灯/不可收敛风险"
        if hard_blocked
        else ("历史样本覆盖不足或存在截断，仅只读参考" if not hist.reliable else ("保本线超合理上限" if block_card_creation else ""))
    )

    presets: list[EquilibriumPreset] = []
    # 档 1：结算前快枪档（Opus P0-4 严控）
    if first_ev is not None:
        scalp_be_ideal = expected_exit + total_trade_cost
        next_adverse_hit = abs(first_adverse_ev.net_cf_pct) if first_adverse_ev is not None else 0.0
        cross_be = scalp_be_ideal + next_adverse_hit
        expected_gross_rev = max(0.0, live_open_bbo - scalp_be_ideal)
        scalp_open = max(scalp_be_ideal + 0.15, live_open_bbo - 0.05)
        scalp_reward = scalp_open - scalp_be_ideal
        scalp_risk = _positive_risk_at(
            scalp_open,
            p95_static=p95_static,
            sigma_robust=hist.sigma_robust,
            round_trip_fee_pct=round_trip_fee,
            r_fixed=next_adverse_hit + tail_risk,
        )
        deadline_dt = datetime.fromtimestamp(first_ev.at_ms / 1000.0, tz=UTC) - timedelta(minutes=2)
        deadline_ms = int(deadline_dt.timestamp() * 1000)
        deadline_text = (deadline_dt + timedelta(hours=8)).strftime("%H:%M") + " CST"

        scalp_ok = base_one_click_ok
        scalp_reason = base_disable_reason
        if scalp_ok and first_ev.offset_minutes < 20.0:
            scalp_ok = False
            scalp_reason = f"距结算仅 {first_ev.offset_minutes:.0f}m (<20m)，易遇结算前挤兑，禁一键快枪"
        elif scalp_ok and (buy_proj.near_cap_squeeze or sell_proj.near_cap_squeeze):
            scalp_ok = False
            scalp_reason = "存在腿预测费率已达上限 80%+，临近结算易反向走阔挤兑，降级只读"
        elif scalp_ok and next_adverse_hit > expected_gross_rev * 0.30 and next_adverse_hit > 0.05:
            scalp_ok = False
            scalp_reason = f"下次逆风单刀({next_adverse_hit:.2f}%)超过预期收益 30%，漏平后果过重，降级只读"

        presets.append(
            _build_safe_preset(
                key="PRE_SETTLEMENT_SCALP",
                label="结算前快枪",
                target_rr=None,
                open_pct=scalp_open,
                close_pct=expected_exit,
                breakeven_open_pct=scalp_be_ideal,
                cross_settlement_breakeven_pct=cross_be,
                reward_pct=scalp_reward,
                risk_pct=scalp_risk,
                allow_one_click=scalp_ok,
                disabled_reason=scalp_reason,
                requires_manual_close_ack=True,
                manual_close_deadline_ms=deadline_ms,
                manual_close_deadline_text=deadline_text,
                note=f"必须在 {deadline_text} 前手动平仓（Astro 无定时强平）；万一跨整点保本线升至 {cross_be:.2f}%",
                strategy_type=strategy_type,
            )
        )

    # 档 2：平衡推荐档（用户所选 target_rr）
    balanced_ok = base_one_click_ok and action_zone != "UNATTRACTIVE"
    balanced_reason = base_disable_reason or ("当前盈亏比不划算或达标点不可触达" if action_zone == "UNATTRACTIVE" else "")
    presets.append(
        _build_safe_preset(
            key="BALANCED",
            label=f"平衡推荐 ({rr_target:.1f}x)",
            target_rr=rr_target,
            open_pct=recommended_open,
            close_pct=expected_exit,
            breakeven_open_pct=active_be,
            cross_settlement_breakeven_pct=active_be + active_overrun,
            reward_pct=rec_reward,
            risk_pct=rec_risk,
            allow_one_click=balanced_ok,
            disabled_reason=balanced_reason,
            note=f"已计入 {t_exp:.0f}m 终值资费与 {t_worst:.0f}m 超时风险预算，按目标 R:R={rr_target:.1f}x 求解",
            strategy_type=strategy_type,
        )
    )

    # 档 3：保守高盈亏比档（min(3.5, target_rr + 0.5 or 3.0)）
    cons_rr = min(CONSERVATIVE_RR_CAP, max(3.0, rr_target + 0.5))
    s_cons = _solve_optimal_open_spread(
        target_rr=cons_rr,
        breakeven_open_pct=s_be_wait,
        p95_static=p95_static,
        sigma_robust=hist.sigma_robust,
        round_trip_fee_pct=round_trip_fee,
        r_fixed=overrun_wait + tail_risk,
    )
    cons_reward = s_cons - s_be_wait
    cons_risk = _positive_risk_at(
        s_cons,
        p95_static=p95_static,
        sigma_robust=hist.sigma_robust,
        round_trip_fee_pct=round_trip_fee,
        r_fixed=overrun_wait + tail_risk,
    )
    cons_ok = base_one_click_ok and s_cons <= MAX_SANITY_SPREAD_PCT and action_zone != "UNATTRACTIVE"
    cons_reason = base_disable_reason or ("当前路线不划算，保守档暂禁一键带入" if action_zone == "UNATTRACTIVE" else "")
    presets.append(
        _build_safe_preset(
            key="CONSERVATIVE",
            label=f"保守挂单 ({cons_rr:.1f}x)",
            target_rr=cons_rr,
            open_pct=s_cons,
            close_pct=expected_exit,
            breakeven_open_pct=s_be_wait,
            cross_settlement_breakeven_pct=s_be_wait + overrun_wait,
            reward_pct=cons_reward,
            risk_pct=cons_risk,
            allow_one_click=cons_ok,
            disabled_reason=cons_reason,
            note=f"挂高位等待脉冲尖刺，目标 R:R={cons_rr:.1f}x（按未知入场保守资费核算）",
            strategy_type=strategy_type,
        )
    )

    # 若存在实质周期切换预期（逆风恶化或顺风催化），并排生成静态 vs 切换后动态对比块（模块 2.2）
    transition_comparison: dict[str, Any] | None = None
    if has_dyn_switch:
        static_4h_cf = _timeline_cumulative_cf(static_timeline, 240.0)
        dyn_4h_cf = _timeline_cumulative_cf(dynamic_timeline, 240.0)
        static_f_exp = _funding_cost_from_cf(static_cf_exp_now)
        dyn_f_exp = _funding_cost_from_cf(dyn_cf_exp_now)
        static_be = expected_exit + total_trade_cost + static_f_exp
        dyn_be = expected_exit + total_trade_cost + dyn_f_exp
        static_over = max(0.0, (-static_cf_worst_now) - max(0.0, -static_cf_exp_now))
        dyn_over = max(0.0, (-dyn_cf_worst_now) - max(0.0, -dyn_cf_exp_now))
        static_rew = live_open_bbo - static_be
        dyn_rew = live_open_bbo - dyn_be
        static_risk = _positive_risk_at(
            live_open_bbo,
            p95_static=p95_static,
            sigma_robust=hist.sigma_robust,
            round_trip_fee_pct=round_trip_fee,
            r_fixed=static_over + tail_risk,
        )
        dyn_risk = _positive_risk_at(
            live_open_bbo,
            p95_static=p95_static,
            sigma_robust=hist.sigma_robust,
            round_trip_fee_pct=round_trip_fee,
            r_fixed=dyn_over + tail_risk,
        )
        static_rr_v = (static_rew / static_risk) if (static_rew > 0 and static_risk > 0) else None
        dyn_rr_v = (dyn_rew / dyn_risk) if (dyn_rew > 0 and dyn_risk > 0) else None
        delta_8h = dynamic_8h_cf - static_8h_cf
        delta_exp = dyn_cf_exp_now - static_cf_exp_now
        is_material = (
            abs(delta_8h) >= 0.02
            or abs(delta_exp) >= 0.02
            or abs(dyn_4h_cf - static_4h_cf) >= 0.02
            or abs(dyn_be - static_be) >= 0.02
        )
        if is_material:
            if delta_8h < -0.01 or delta_exp < -0.01:
                impact = "adverse"
                summary_zh = (
                    f"周期切换将致 8h 净资费恶化（{static_8h_cf:+.2f}% → {dynamic_8h_cf:+.2f}%），"
                    "主保本线已按切换后最差路径保守上调"
                )
            elif delta_8h > 0.01 or delta_exp > 0.01:
                impact = "favorable"
                summary_zh = (
                    f"切换落地后 8h 净资费有望改善（{static_8h_cf:+.2f}% → {dynamic_8h_cf:+.2f}%）；"
                    "主保本线仍按现状静态审慎计提，防未切先透支"
                )
            else:
                impact = "mixed"
                summary_zh = "存在临近周期切换，已同步纳入双轨时间轴对比"
            sw_events: list[dict[str, Any]] = []
            for leg_key, proj_item, sw_spec in (
                ("buy", buy_proj, buy_sw_spec),
                ("sell", sell_proj, sell_sw_spec),
            ):
                if sw_spec is None:
                    continue
                sw_dt, sw_target, sw_phase = sw_spec
                sw_events.append({
                    "leg": leg_key,
                    "exchange": proj_item.exchange,
                    "from_hours": proj_item.interval_hours,
                    "to_hours": sw_target,
                    "switch_at_ms": int(sw_dt.timestamp() * 1000),
                    "phase": sw_phase,
                })
            transition_comparison = {
                "has_material_change": True,
                "impact": impact,
                "summary_zh": summary_zh,
                "switch_events": sw_events,
                "static_4h_cf_pct": round(static_4h_cf, 4),
                "dynamic_4h_cf_pct": round(dyn_4h_cf, 4),
                "static_8h_cf_pct": round(static_8h_cf, 4),
                "dynamic_8h_cf_pct": round(dynamic_8h_cf, 4),
                "static_be_pct": round(static_be, 4),
                "dynamic_be_pct": round(dyn_be, 4),
                "static_rr": round(static_rr_v, 2) if static_rr_v is not None else None,
                "dynamic_rr": round(dyn_rr_v, 2) if dyn_rr_v is not None else None,
            }

    # 7) 反手独立闭式博弈与方向裁决
    reverse_eval = _evaluate_reverse_direction(
        opp=opp,
        buy_leg=buy_leg,
        sell_leg=sell_leg,
        peer_markets=peer_markets,
        hist=hist,
        ladder=ladder,
        fee_settings=fees,
        now=current,
        tail_risk_pct=tail_risk,
        hard_blocked=hard_blocked,
        non_convergent_reason=non_convergent_reason,
        trading_schedule=trading_schedule,
        transitions_by_leg_key=transitions_by_leg_key,
        premium_funding_memory=premium_funding_memory,
    )
    rev_rr = reverse_eval.get("rr_ratio")
    rev_reward = reverse_eval.get("reward_pct")
    rev_can = bool(reverse_eval.get("can_recommend"))
    cur_viable = (not hard_blocked) and action_zone != "UNATTRACTIVE" and (current_rr is not None and current_rr >= 1.2)
    rev_viable = rev_can and (rev_rr is not None and rev_rr >= 1.2) and (rev_reward is not None and rev_reward > 0.15)

    if hard_blocked:
        direction_verdict = "NEITHER_ATTRACTIVE"
    elif rev_viable and (not cur_viable or (current_rr is not None and rev_rr > current_rr + 0.35 and rev_rr >= current_rr * 1.15)):
        direction_verdict = "REVERSE_BETTER"
    elif cur_viable and rev_viable:
        direction_verdict = "BOTH_VIABLE"
    elif (not hard_blocked) and action_zone in {"ENTER_NOW", "WAIT_FOR_EQUILIBRIUM"}:
        direction_verdict = "CURRENT_BETTER"
    else:
        direction_verdict = "NEITHER_ATTRACTIVE"

    # 8) 同币多所横向 PK
    cf_1h_cur = _timeline_cumulative_cf(timeline, max(60.0, (first_ev.offset_minutes + 1.0) if first_ev else 60.0))
    current_pk_row = {
        "is_current": True,
        "symbol": opp.symbol.upper(),
        "buy_exchange": buy_leg.exchange.lower(),
        "buy_market_type": buy_leg.market_type.value,
        "buy_raw_symbol": buy_leg.raw_symbol,
        "buy_hl_dex": buy_leg.dex,
        "sell_exchange": sell_leg.exchange.lower(),
        "sell_market_type": sell_leg.market_type.value,
        "sell_raw_symbol": sell_leg.raw_symbol,
        "sell_hl_dex": sell_leg.dex,
        "buy_interval_hours": buy_proj.interval_hours,
        "sell_interval_hours": sell_proj.interval_hours,
        "live_open_pct": round(live_open_bbo, 4),
        "next_1h_funding_pct": round(cf_1h_cur, 4),
        "aligned_funding_pct": round(cf_align, 4),
        "aligned_hours": align_hours,
        "breakeven_pct": round(active_be, 4),
        "recommended_open_pct": round(recommended_open, 4),
        "current_rr": round(current_rr, 2) if current_rr is not None else None,
        "action_zone": action_zone,
        "twap_ramping_warning": bool(buy_proj.twap_ramping_warning or sell_proj.twap_ramping_warning),
    }
    peer_rows = _build_peer_comparison(
        opp=opp,
        buy_leg=buy_leg,
        sell_leg=sell_leg,
        peer_markets=peer_markets,
        baseline=baseline,
        fee_settings=fees,
        card_settings=cards,
        risk_settings=risk_settings,
        excluded_exchanges=excluded_exchanges,
        frozen_keys=frozen_keys,
        now=current,
        now_s=now_s,
        target_rr=rr_target,
        current_row=current_pk_row,
        trading_schedule=trading_schedule,
        transitions_by_leg_key=transitions_by_leg_key,
        premium_funding_memory=premium_funding_memory,
    )

    # 9) 大白话价差合理性账本（无衰减 72h 离散模拟，复用已算好的 buy_sw_spec / sell_sw_spec）
    rat_idx_diff = _fx_aligned_index_diff_pct(buy_leg, sell_leg, now=current)
    spread_rationality = compute_spread_rationality(
        buy_proj=buy_proj,
        sell_proj=sell_proj,
        buy_leg=buy_leg,
        sell_leg=sell_leg,
        now=current,
        open_spread_pct=live_open_bbo,
        close_spread_pct=live_close_bbo,
        round_trip_fee_pct=round_trip_fee,
        basis="open_entry",
        index_diff_pct=rat_idx_diff,
        ratio_mode=False,
        buy_switch_spec=buy_sw_spec,
        sell_switch_spec=sell_sw_spec,
    )

    overall_status = "ok" if (hist.reliable and (ladder is not None and ladder.ok)) else "degraded"

    return EquilibriumAnalysis(
        status=overall_status,
        target_rr=rr_target,
        action_zone=action_zone,
        direction_verdict=direction_verdict,
        live_open_spread_pct=live_open_bbo,
        live_close_spread_pct=live_close_bbo,
        expected_exit_pct=expected_exit,
        reversion_anchor_open_pct=hist.reversion_anchor_open,
        exit_book_width_pct=hist.exit_book_width_pct,
        breakeven_open_pct=active_be,
        recommended_open_pct=recommended_open,
        current_reward_pct=current_reward,
        current_risk_pct=current_risk,
        current_rr=current_rr,
        recommended_reward_pct=rec_reward,
        recommended_risk_pct=rec_risk,
        recommended_rr=rec_rr,
        block_card_creation=block_card_creation,
        history_reliable=hist.reliable,
        history_confidence=hist.confidence,
        coverage_span_minutes=hist.coverage_span_minutes,
        bucket_count=hist.bucket_count,
        censored_below_pct=hist.censored_below_pct,
        historical_exceed_ratio_pct=exceed_ratio,
        regime_shift=hist.regime_shift,
        expected_hold_minutes=t_exp,
        worst_hold_minutes=t_worst,
        round_trip_fee_pct=round_trip_fee,
        open_slippage_pct=open_slip,
        close_slippage_pct=close_slip,
        total_trade_cost_pct=total_trade_cost,
        expected_funding_cost_pct=active_f_exp,
        overrun_funding_risk_pct=active_overrun,
        tail_risk_pct=tail_risk,
        buy_leg_funding=buy_proj,
        sell_leg_funding=sell_proj,
        funding_timeline=timeline,
        horizon_summaries=tuple(horizon_summaries),
        presets=tuple(presets),
        reverse_evaluation=reverse_eval,
        peer_comparison=peer_rows,
        warnings=tuple(dict.fromkeys(warnings)),
        rationale=tuple(dict.fromkeys(rationale)),
        transition_comparison=transition_comparison,
        spread_rationality=spread_rationality,
    )

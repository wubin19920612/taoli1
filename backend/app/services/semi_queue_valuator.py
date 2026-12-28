"""半自动机会队列重构（P0-b）：多视界联合价值 V*、8 条硬垃圾清单、软瑕疵、4 维 ε-支配剪枝与 S/J/O 席位编排。

核心冻结规格（L3 冻结蓝图 semi-queue-pareto-and-feedback-loop-v1.md）：
1. 多视界联合价值 V* = max_{H in {1h, 4h, 8h, H_settle}} V(r, H)，100% 复用 project_leg_funding 离散推演；
2. 8 条硬垃圾清单（命中即丢，记录拒因计数）+ 软瑕疵（major ×0.85 / minor ×0.95，c >= 0.30）；
3. 4 维 ε-支配剪枝（视界无关、严禁包含“是否已验深”采样状态），影子产出完整前沿 + 四大风格槽；
4. S/J/O 固定 15 席容量（S: V*>=0.80%/存续0.50%、0 major、score>=18、depth<=20s & >=500U；
   J: V*>=0.45%/存续0.30%、major<=2、score>=18；O: 0.20%<=V*<0.45% 或 major>=3 或溢出/COOL）；
5. 封顶主推粘性：V*(b) >= V*(a) + max(0.15%, min(0.20*V*(a), 0.40%))、连 3 拍、已验深且原主推驻留 >= 5m。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
import json
from math import exp, isfinite, log10
from typing import TYPE_CHECKING, Any, Sequence

from app.models.market import MarketSnapshot, MarketType
from app.models.settings import venues_match_any
from app.models.opportunity import Opportunity
from app.models.settings import FeeSettings
from app.services.arb_regime_analyzer import ArbitrageRegimeReport, TRAP_FLAG_CODE
from app.services.funding_arbitrage import _leg_fee_pct

if TYPE_CHECKING:
    from app.services.triage_equilibrium import LegFundingProjection

# ========== 冻结常量（变更自动反映到 params_hash） ==========
HORIZON_ALPHAS: dict[str, float] = {
    "1h": 0.70,
    "4h": 0.80,
    "8h": 0.85,
    "settle": 0.70,
}
TAILWIND_DISCOUNTS: tuple[float, ...] = (0.85, 0.80, 0.75)
HEADWIND_PENALTY: float = 1.15
H_STAR_SWITCH_MARGIN_PCT: float = 0.10
H_STAR_SWITCH_CONFIRM_TICKS: int = 3

# S / J / O 固定水位（严禁动态浮动门槛污染 params_hash）
S_ENTER_V_STAR_PCT: float = 0.80
S_KEEP_V_STAR_PCT: float = 0.50
J_ENTER_V_STAR_PCT: float = 0.45
J_KEEP_V_STAR_PCT: float = 0.30
O_ENTER_V_STAR_PCT: float = 0.20
O_KEEP_V_STAR_PCT: float = 0.15
SJ_SHARED_CAPACITY: int = 15
O_MEMORY_CAPACITY: int = 200
MIN_QUALITY_SCORE_ENTER: float = 18.0
MIN_QUALITY_SCORE_KEEP: float = 14.0
S_MAX_DEPTH_AGE_SECONDS: float = 20.0
MIN_DEPTH_NOTIONAL_USDT: float = 500.0
MIN_HARD_VOL_24H_USDT: float = 200_000.0
LOW_VOL_THRESHOLD_USDT: float = 1_000_000.0
HARD_MAX_BBO_GAP_PCT: float = 0.60
SOFT_WIDE_BBO_GAP_PCT: float = 0.30
NEW_CAND_MAX_QUOTE_AGE_S: float = 15.0
BAD_TICK_JUMP_PCT: float = 30.0
UNVERIFIED_MIN_SLIPPAGE_PCT: float = 0.10

# 软瑕疵置信系数
MAJOR_DEFECT_FACTOR: float = 0.85
MINOR_DEFECT_FACTOR: float = 0.95
MIN_CONFIDENCE_FACTOR: float = 0.30

# 4 维 ε-支配容差
EPS_O: float = 0.10
EPS_F8: float = 0.08
EPS_S: float = 0.05
EPS_D: float = 0.25

# 新鲜度衰减 τ（秒）
FRESHNESS_TAU_PULSE_S: float = 60.0
FRESHNESS_TAU_DEFAULT_S: float = 600.0

# 主推封顶粘性参数
PRIMARY_MIN_HOLD_SECONDS: float = 300.0
PRIMARY_SWITCH_CONFIRM_TICKS: int = 3
PRIMARY_SWITCH_BASE_DELTA_PCT: float = 0.15
PRIMARY_SWITCH_REL_RATIO: float = 0.20
PRIMARY_SWITCH_CAP_DELTA_PCT: float = 0.40

# 硬垃圾拒因码
HARD_REJECT_V_NONPOS = "V_STAR_NONPOSITIVE"
HARD_REJECT_LOW_SCORE = "LOW_QUALITY_SCORE"
HARD_REJECT_TRAP = "PRICED_IN_FUNDING_TRAP"
HARD_REJECT_DEPTH_UNDER_500 = "DEPTH_BELOW_500U"
HARD_REJECT_LEG_BLOCKED = "LEG_HARD_BLOCKED"
HARD_REJECT_STALE_OR_BAD_TICK = "STALE_OR_BAD_TICK"
HARD_REJECT_THIN_VOL_OR_BBO = "THIN_VOL_OR_WIDE_BBO"
HARD_REJECT_NEW_LISTING_HEADWIND = "NEW_LISTING_HEADWIND_LOW_SPREAD"
HARD_REJECT_BLACKLIST = "USER_BLACKLIST"

# 软瑕疵定义（代码 -> (severity, 中文短签)）
SOFT_DEFECT_CATALOG: dict[str, tuple[str, str]] = {
    "LOW_VOL": ("major", "量偏薄"),
    "DEPTH_UNVERIFIED": ("major", "未验深"),
    "NO_BASELINE": ("major", "新币缺基线"),
    "FUNDING_UNSTABLE": ("major", "资费波动"),
    "CAP_MISMATCH_SOFT": ("major", "封顶偏斜"),
    "WIDE_BBO": ("major", "盘口偏宽"),
    "THIN_BASIS": ("minor", "基差薄"),
    "BELOW_P90": ("minor", "未破P90"),
    "EXCH_DISFAVORED": ("minor", "不常用所"),
}


def compute_params_hash() -> str:
    """确定性算法参数指纹（前 12 位 SHA-256），写入 semi_snapshots 用于离线回测分层。"""
    payload = {
        "v": "p0b-v1",
        "alphas": HORIZON_ALPHAS,
        "beta_pos": TAILWIND_DISCOUNTS,
        "beta_neg": HEADWIND_PENALTY,
        "s_enter": S_ENTER_V_STAR_PCT,
        "s_keep": S_KEEP_V_STAR_PCT,
        "j_enter": J_ENTER_V_STAR_PCT,
        "j_keep": J_KEEP_V_STAR_PCT,
        "o_enter": O_ENTER_V_STAR_PCT,
        "o_keep": O_KEEP_V_STAR_PCT,
        "sj_cap": SJ_SHARED_CAPACITY,
        "min_score_enter": MIN_QUALITY_SCORE_ENTER,
        "min_score_keep": MIN_QUALITY_SCORE_KEEP,
        "eps": [EPS_O, EPS_F8, EPS_S, EPS_D],
        "sticky": [
            PRIMARY_MIN_HOLD_SECONDS,
            PRIMARY_SWITCH_CONFIRM_TICKS,
            PRIMARY_SWITCH_BASE_DELTA_PCT,
            PRIMARY_SWITCH_REL_RATIO,
            PRIMARY_SWITCH_CAP_DELTA_PCT,
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


PARAMS_HASH: str = compute_params_hash()


@dataclass(frozen=True)
class SoftDefect:
    code: str
    severity: str  # "major" | "minor"
    label: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "label": self.label,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class MultiHorizonValuation:
    v_star: float
    h_star: str  # "1h" | "4h" | "8h" | "settle"
    family: str  # "PULSE" | "HYBRID" | "CARRY" | "WINDOW" | "CYCLE"
    v_by_horizon: dict[str, float]
    carry_by_horizon: dict[str, float]
    carry_8h_pct: float
    open_exec_pct: float
    anchor_pct: float
    cost_pct: float
    taker_fee_pct: float
    slippage_pct: float
    tail_excess_4h_pct: float
    next_settle_hours: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "v_star": round(self.v_star, 4),
            "h_star": self.h_star,
            "family": self.family,
            "v_by_horizon": {k: round(v, 4) for k, v in self.v_by_horizon.items()},
            "carry_by_horizon": {k: round(v, 4) for k, v in self.carry_by_horizon.items()},
            "carry_8h_pct": round(self.carry_8h_pct, 4),
            "open_exec_pct": round(self.open_exec_pct, 4),
            "anchor_pct": round(self.anchor_pct, 4),
            "cost_pct": round(self.cost_pct, 4),
            "taker_fee_pct": round(self.taker_fee_pct, 4),
            "slippage_pct": round(self.slippage_pct, 4),
            "tail_excess_4h_pct": round(self.tail_excess_4h_pct, 4),
        }


@dataclass(frozen=True)
class FrontierRouteEntry:
    """参与 4 维 ε-支配剪枝与 S/J/O 评估的标准化单条路线对象。"""

    route_key: str
    symbol: str
    pair_type: str
    strategy_type: str
    buy_exchange: str
    buy_market_type: str
    sell_exchange: str
    sell_market_type: str
    buy_raw_symbol: str | None
    sell_raw_symbol: str | None
    buy_hl_dex: str | None
    sell_hl_dex: str | None
    valuation: MultiHorizonValuation
    score: float
    defects: tuple[SoftDefect, ...]
    confidence: float
    volume_min_usdt: float
    depth_verified: bool
    depth_age_s: float | None
    depth_usdt: float | None
    prem_soft_penalty: float
    disfavored: bool = False
    trigger_mode: str | None = None
    style_tag: str = ""
    raw_candidate: Any = field(default=None, repr=False, compare=False)

    @property
    def major_count(self) -> int:
        return sum(1 for d in self.defects if d.severity == "major")

    @property
    def minor_count(self) -> int:
        return sum(1 for d in self.defects if d.severity == "minor")

    def utility_vector(self) -> tuple[float, float, float, float]:
        """视界无关且彻底剥离“是否已验深”采样状态的 4 维效用向量 (o, f8, s, d)。"""
        o = self.valuation.open_exec_pct - self.valuation.anchor_pct - self.valuation.cost_pct
        f8 = self.valuation.carry_8h_pct
        s = -(abs(min(0.0, self.valuation.tail_excess_4h_pct)) + max(0.0, self.prem_soft_penalty))
        d = min(log10(max(1.0, self.volume_min_usdt) / 100_000.0), 2.0)
        return (o, f8, s, d)

    def to_frontier_dict(self) -> dict[str, Any]:
        u_o, u_f8, u_s, u_d = self.utility_vector()
        return {
            "route_key": self.route_key,
            "symbol": self.symbol,
            "pair_type": self.pair_type,
            "strategy_type": self.strategy_type,
            "trigger_mode": self.trigger_mode,
            "buy_exchange": self.buy_exchange,
            "buy_market_type": self.buy_market_type,
            "buy_raw_symbol": self.buy_raw_symbol,
            "buy_hl_dex": self.buy_hl_dex,
            "sell_exchange": self.sell_exchange,
            "sell_market_type": self.sell_market_type,
            "sell_raw_symbol": self.sell_raw_symbol,
            "sell_hl_dex": self.sell_hl_dex,
            "v_star": round(self.valuation.v_star, 4),
            "h_star": self.valuation.h_star,
            "family": self.valuation.family,
            "open_exec_pct": round(self.valuation.open_exec_pct, 4),
            "carry_8h_pct": round(self.valuation.carry_8h_pct, 4),
            "cost_pct": round(self.valuation.cost_pct, 4),
            "score": round(self.score, 2),
            "confidence": round(self.confidence, 4),
            "depth_verified": self.depth_verified,
            "depth_usdt": round(self.depth_usdt, 1) if (self.depth_usdt is not None and isfinite(self.depth_usdt)) else None,
            "volume_min_usdt": round(self.volume_min_usdt, 1),
            "disfavored": self.disfavored,
            "style_tag": self.style_tag,
            "defects": [d.to_dict() for d in self.defects],
            "utility": {
                "o": round(u_o, 4),
                "f8": round(u_f8, 4),
                "s": round(u_s, 4),
                "d": round(u_d, 4),
            },
        }


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if isfinite(f) else None


def _compute_bbo_gap_pct(buy_mkt: MarketSnapshot | None, sell_mkt: MarketSnapshot | None) -> float:
    """估算双腿买卖一盘口宽之和（用于未验深滑点下限与 0.60% 硬断层拦截）。"""
    gaps: list[float] = []
    for m in (buy_mkt, sell_mkt):
        if m is None or not (isfinite(m.bid) and isfinite(m.ask) and m.bid > 0 and m.ask >= m.bid):
            continue
        mid = 0.5 * (m.bid + m.ask)
        if mid > 0:
            gaps.append((m.ask - m.bid) / mid * 100.0)
    return sum(gaps)


def _max_single_leg_bbo_gap_pct(buy_mkt: MarketSnapshot | None, sell_mkt: MarketSnapshot | None) -> float:
    gaps: list[float] = []
    for m in (buy_mkt, sell_mkt):
        if m is None or not (isfinite(m.bid) and isfinite(m.ask) and m.bid > 0 and m.ask >= m.bid):
            continue
        mid = 0.5 * (m.bid + m.ask)
        if mid > 0:
            gaps.append((m.ask - m.bid) / mid * 100.0)
    return max(gaps) if gaps else 0.0


def _discrete_weighted_funding_cf(
    buy_proj: LegFundingProjection | None,
    sell_proj: LegFundingProjection | None,
    *,
    now: datetime,
    horizon_hours: float,
) -> float:
    """复用 project_leg_funding 离散结算节点并施加顺风递减折扣 β+={0.85,0.80,0.75} 与逆风惩罚 β-=1.15。"""
    from app.services.triage_equilibrium import EVENT_MERGE_TOLERANCE_SECONDS, _cashflow_for_side

    if horizon_hours <= 0.0:
        return 0.0
    now_u = _as_utc(now)
    end_u = now_u + timedelta(hours=horizon_hours)
    raw_events: list[tuple[datetime, float]] = []

    for proj in (buy_proj, sell_proj):
        if proj is None or proj.market_type == MarketType.SPOT.value:
            continue
        if proj.next_settlement_at is None or not proj.interval_hours or proj.interval_hours <= 0:
            continue
        t = _as_utc(proj.next_settlement_at)
        step = timedelta(hours=int(proj.interval_hours))
        idx = 0
        while t <= end_u + timedelta(seconds=1):
            rate = float(proj.projected_current_rate_pct) if idx == 0 else float(proj.steady_rate_pct)
            cf = _cashflow_for_side(rate, proj.side) * float(proj.notional_weight)
            raw_events.append((t, cf))
            t = t + step
            idx += 1

    if not raw_events:
        return 0.0

    raw_events.sort(key=lambda item: item[0])
    total = 0.0
    period_idx = 0
    i = 0
    while i < len(raw_events):
        anchor_t = raw_events[i][0]
        step_cf = 0.0
        j = i
        while j < len(raw_events) and (raw_events[j][0] - anchor_t).total_seconds() <= EVENT_MERGE_TOLERANCE_SECONDS:
            step_cf += raw_events[j][1]
            j += 1
        if step_cf >= 0.0:
            w = TAILWIND_DISCOUNTS[min(period_idx, len(TAILWIND_DISCOUNTS) - 1)]
            total += w * step_cf
        else:
            total += HEADWIND_PENALTY * step_cf
        period_idx += 1
        i = j
    return total


def evaluate_route_multivalue(
    *,
    buy_exchange: str,
    buy_market_type: MarketType,
    sell_exchange: str,
    sell_market_type: MarketType,
    open_exec_pct: float,
    anchor_pct: float,
    buy_market: MarketSnapshot | None,
    sell_market: MarketSnapshot | None,
    regime: ArbitrageRegimeReport | None,
    fee_settings: FeeSettings | None = None,
    depth_slippage_pct: float | None = None,
    depth_verified: bool = False,
    source_kind: str = "STANDARD",  # STANDARD | WINDOW | CYCLE
    prev_h_star: str | None = None,
    now: datetime | None = None,
    trading_schedule: Any | None = None,
) -> MultiHorizonValuation:
    """多视界联合价值 V* = max_H V(r, H) 计算（纯计算，100% 复用 project_leg_funding）。"""
    current = _as_utc(now)
    f_cfg = fee_settings or FeeSettings()
    # 四笔实际 Taker 往返手续费
    rt_fee = 2.0 * (
        _leg_fee_pct(f_cfg, buy_exchange, buy_market_type)
        + _leg_fee_pct(f_cfg, sell_exchange, sell_market_type)
    )
    if depth_verified and depth_slippage_pct is not None and isfinite(depth_slippage_pct):
        slippage = max(0.0, float(depth_slippage_pct))
    else:
        bbo_gap = _compute_bbo_gap_pct(buy_market, sell_market)
        slippage = max(UNVERIFIED_MIN_SLIPPAGE_PCT, bbo_gap * 0.5)
    total_cost = rt_fee + slippage

    # 100% 复用 project_leg_funding 构造双腿终值/稳态投影
    from app.services.triage_equilibrium import _notional_weights, project_leg_funding

    w_b, w_s = (
        _notional_weights(buy_market, sell_market)
        if (buy_market is not None and sell_market is not None)
        else (1.0, 1.0)
    )
    buy_proj: LegFundingProjection | None = None
    sell_proj: LegFundingProjection | None = None
    if buy_market is not None:
        b_prem_ov = regime.buy_leg.premium_pct if regime is not None else None
        buy_proj = project_leg_funding(
            buy_market,
            side="long",
            now=current,
            notional_weight=w_b,
            override_premium_pct=b_prem_ov,
            trading_schedule=trading_schedule,
        )
    if sell_market is not None:
        s_prem_ov = regime.sell_leg.premium_pct if regime is not None else None
        sell_proj = project_leg_funding(
            sell_market,
            side="short",
            now=current,
            notional_weight=w_s,
            override_premium_pct=s_prem_ov,
            trading_schedule=trading_schedule,
        )

    # 尾险复用 P0-a 封顶不对称 4h 纯超额
    tail_4h = abs(min(0.0, float(regime.cap_asymmetry_excess_4h_pct))) if regime is not None else 0.0
    tail_scale = {"1h": 0.25, "4h": 1.0, "8h": 1.5, "settle": 0.50}

    basis_room = max(0.0, float(open_exec_pct) - float(anchor_pct))
    horizons: list[tuple[str, float]] = [("1h", 1.0), ("4h", 4.0), ("8h", 8.0)]

    next_settle_h: float | None = None
    settle_candidates: list[float] = []
    for p in (buy_proj, sell_proj):
        if p is not None and p.minutes_to_settlement is not None and p.minutes_to_settlement > 0:
            settle_candidates.append(float(p.minutes_to_settlement) / 60.0)
    if settle_candidates:
        next_settle_h = min(settle_candidates)
        if source_kind == "WINDOW":
            horizons.append(("settle", max(0.05, next_settle_h + 0.02)))

    v_by_h: dict[str, float] = {}
    carry_by_h: dict[str, float] = {}
    for h_key, h_hours in horizons:
        if buy_proj is not None or sell_proj is not None:
            cf = _discrete_weighted_funding_cf(buy_proj, sell_proj, now=current, horizon_hours=h_hours)
        elif regime is not None:
            # 无 MarketSnapshot 退路：直接复用 regime 对应窗口净资费
            raw_cf = {
                "1h": regime.expected_1h_net_funding_pct,
                "4h": regime.expected_4h_net_funding_pct,
                "8h": regime.expected_8h_net_funding_pct,
            }.get(h_key, 0.0) or 0.0
            cf = (TAILWIND_DISCOUNTS[0] * raw_cf) if raw_cf >= 0.0 else (HEADWIND_PENALTY * raw_cf)
        else:
            cf = 0.0
        alpha = HORIZON_ALPHAS.get(h_key, 0.80)
        tail_pen = tail_4h * tail_scale.get(h_key, 1.0)
        val = alpha * basis_room + cf - total_cost - tail_pen
        v_by_h[h_key] = val
        carry_by_h[h_key] = cf

    # 选择最优视界 H*
    best_h = max(v_by_h.keys(), key=lambda k: (v_by_h[k], 1 if k == prev_h_star else 0))
    v_star = v_by_h[best_h]

    # 策略家族映射：来源优先（WINDOW / CYCLE），否则由 H* 映射（1h→PULSE, 4h→HYBRID, 8h→CARRY）
    if source_kind == "WINDOW":
        family = "WINDOW"
    elif source_kind == "CYCLE":
        family = "CYCLE"
    elif best_h == "1h":
        family = "PULSE"
    elif best_h == "4h":
        family = "HYBRID"
    else:
        family = "CARRY"

    return MultiHorizonValuation(
        v_star=v_star,
        h_star=best_h,
        family=family,
        v_by_horizon=v_by_h,
        carry_by_horizon=carry_by_h,
        carry_8h_pct=carry_by_h.get("8h", 0.0),
        open_exec_pct=float(open_exec_pct),
        anchor_pct=float(anchor_pct),
        cost_pct=total_cost,
        taker_fee_pct=rt_fee,
        slippage_pct=slippage,
        tail_excess_4h_pct=-tail_4h if tail_4h > 0.0 else 0.0,
        next_settle_hours=next_settle_h,
    )


def check_hard_garbage(
    *,
    symbol: str,
    buy_exchange: str,
    sell_exchange: str,
    valuation: MultiHorizonValuation,
    score: float,
    is_incumbent: bool,
    regime: ArbitrageRegimeReport | None,
    red_flags: Sequence[dict[str, Any]],
    depth_verified: bool,
    depth_usdt: float | None,
    volume_min_usdt: float | None,
    buy_market: MarketSnapshot | None,
    sell_market: MarketSnapshot | None,
    new_listing_no_baseline: bool,
    blacklisted_exchanges: frozenset[str],
    blacklisted_symbols: frozenset[str],
    is_new_candidate: bool = True,
    bad_tick_detected: bool = False,
    now: datetime | None = None,
) -> str | None:
    """严格执行 8 条硬垃圾清单（命中即返回拒因码；全部通过返回 None）。"""
    # ⑧ 用户 blacklist 交易所或币
    if symbol.strip().upper() in blacklisted_symbols:
        return HARD_REJECT_BLACKLIST
    if venues_match_any(
        blacklisted_exchanges,
        buy_exchange,
        buy_market.dex if buy_market is not None else None,
        buy_market.raw_symbol if buy_market is not None else None,
    ) or venues_match_any(
        blacklisted_exchanges,
        sell_exchange,
        sell_market.dex if sell_market is not None else None,
        sell_market.raw_symbol if sell_market is not None else None,
    ):
        return HARD_REJECT_BLACKLIST

    # ⑤ 新候选单腿报价年龄 >15s / 坏 tick（单拍跳变 >30% 且对侧未同向）/ NaN 或 0
    if bad_tick_detected:
        return HARD_REJECT_STALE_OR_BAD_TICK
    current = _as_utc(now)
    for m in (buy_market, sell_market):
        if m is None:
            continue
        if not (isfinite(m.bid) and isfinite(m.ask) and m.bid > 0 and m.ask > 0 and m.ask >= m.bid):
            return HARD_REJECT_STALE_OR_BAD_TICK
        if is_new_candidate and m.timestamp is not None:
            age_s = (current - _as_utc(m.timestamp)).total_seconds()
            if age_s > NEW_CAND_MAX_QUOTE_AGE_S:
                return HARD_REJECT_STALE_OR_BAD_TICK

    # ② PRICED_IN_FUNDING_TRAP（含封顶错配 TRAP）
    if (regime is not None and regime.code == TRAP_FLAG_CODE) or any(
        isinstance(f, dict) and f.get("code") == TRAP_FLAG_CODE for f in red_flags
    ):
        return HARD_REJECT_TRAP

    # ④ 任一腿 hard_blocked（下架止开/停充提/维护/只减仓/开仓门禁/API 失败）
    if any(
        isinstance(f, dict) and f.get("severity") == "hard" and f.get("code") != TRAP_FLAG_CODE
        for f in red_flags
    ):
        return HARD_REJECT_LEG_BLOCKED

    # ③ 已验深且任一腿 < 500U
    if depth_verified and (depth_usdt is None or not isfinite(depth_usdt) or depth_usdt < MIN_DEPTH_NOTIONAL_USDT):
        return HARD_REJECT_DEPTH_UNDER_500

    # ⑥ 任一腿 24h 成交额 < 20万U 或买一卖一断层 > 0.60%
    if volume_min_usdt is None or not isfinite(volume_min_usdt) or volume_min_usdt < MIN_HARD_VOL_24H_USDT:
        return HARD_REJECT_THIN_VOL_OR_BBO
    if _max_single_leg_bbo_gap_pct(buy_market, sell_market) > HARD_MAX_BBO_GAP_PCT:
        return HARD_REJECT_THIN_VOL_OR_BBO

    # ⑦ NO_BASELINE ∧ carry < 0 ∧ open < 1.2%（高基差新币放行进 J）
    if new_listing_no_baseline and valuation.carry_8h_pct < 0.0 and valuation.open_exec_pct < 1.20:
        return HARD_REJECT_NEW_LISTING_HEADWIND

    # ① V* <= 0 或 score < 18（在途保活线 14）
    if not isfinite(valuation.v_star) or valuation.v_star <= 0.0:
        return HARD_REJECT_V_NONPOS
    min_score = MIN_QUALITY_SCORE_KEEP if is_incumbent else MIN_QUALITY_SCORE_ENTER
    if not isfinite(score) or score < min_score:
        return HARD_REJECT_LOW_SCORE

    return None


def collect_soft_defects(
    *,
    buy_exchange: str,
    sell_exchange: str,
    valuation: MultiHorizonValuation,
    volume_min_usdt: float,
    depth_verified: bool,
    new_listing_no_baseline: bool,
    funding_unstable: bool,
    regime: ArbitrageRegimeReport | None,
    buy_market: MarketSnapshot | None,
    sell_market: MarketSnapshot | None,
    below_p90: bool,
    disfavored_exchanges: frozenset[str],
) -> tuple[tuple[SoftDefect, ...], float]:
    """生成软瑕疵清单并计算置信折算系数 c = max(0.30, 0.85^n_major * 0.95^n_minor)。"""
    defects: list[SoftDefect] = []

    def _add(code: str, detail: str = "") -> None:
        sev, label = SOFT_DEFECT_CATALOG[code]
        defects.append(SoftDefect(code=code, severity=sev, label=label, detail=detail))

    # Major 瑕疵
    if MIN_HARD_VOL_24H_USDT <= volume_min_usdt < LOW_VOL_THRESHOLD_USDT:
        _add("LOW_VOL", f"最小腿24h额 {volume_min_usdt / 10_000:.0f}万U (<100万U)")
    if not depth_verified:
        _add("DEPTH_UNVERIFIED", "尚未完成 500U 实时盘口深度校验")
    if new_listing_no_baseline:
        _add("NO_BASELINE", "24h 基线样本不足 30m")
    if funding_unstable:
        _add("FUNDING_UNSTABLE", "近 3 期资费波动显著 (std/|mean| > 1)")
    if regime is not None and regime.cap_mismatch_risk and regime.code != TRAP_FLAG_CODE:
        _add("CAP_MISMATCH_SOFT", regime.cap_mismatch_detail or "封顶不对称软提醒")
    max_bbo = _max_single_leg_bbo_gap_pct(buy_market, sell_market)
    if SOFT_WIDE_BBO_GAP_PCT <= max_bbo <= HARD_MAX_BBO_GAP_PCT:
        _add("WIDE_BBO", f"单腿买一卖一断层 {max_bbo:.2f}%")

    # Minor 瑕疵
    carry_pos = max(0.0, valuation.carry_by_horizon.get(valuation.h_star, valuation.carry_8h_pct))
    total_gross = max(1e-6, HORIZON_ALPHAS.get(valuation.h_star, 0.80) * max(0.0, valuation.open_exec_pct - valuation.anchor_pct) + carry_pos)
    if valuation.open_exec_pct < 0.80 and (carry_pos / total_gross) >= 0.60:
        _add("THIN_BASIS", f"基差 {valuation.open_exec_pct:+.2f}% 偏薄，收益主要来自吃息")
    if below_p90 and not new_listing_no_baseline:
        _add("BELOW_P90", "当前价差低于 24h P90 分位")
    hit_disfavored = [
        ex
        for ex, mkt in ((buy_exchange.strip().lower(), buy_market), (sell_exchange.strip().lower(), sell_market))
        if venues_match_any(
            disfavored_exchanges,
            ex,
            mkt.dex if mkt is not None else None,
            mkt.raw_symbol if mkt is not None else None,
        )
    ]
    if hit_disfavored:
        _add("EXCH_DISFAVORED", f"涉及不常用所: {','.join(sorted(set(hit_disfavored)))}")

    n_major = sum(1 for d in defects if d.severity == "major")
    n_minor = sum(1 for d in defects if d.severity == "minor")
    conf = max(MIN_CONFIDENCE_FACTOR, (MAJOR_DEFECT_FACTOR ** n_major) * (MINOR_DEFECT_FACTOR ** n_minor))
    return tuple(defects), conf


def epsilon_dominates(a: FrontierRouteEntry, b: FrontierRouteEntry) -> bool:
    """4 维视界无关严格 ε-支配判定（不含验深采样状态）。"""
    va = a.utility_vector()
    vb = b.utility_vector()
    eps = (EPS_O, EPS_F8, EPS_S, EPS_D)
    if a.valuation.v_star < b.valuation.v_star - EPS_O:
        return False
    if not all(va[i] >= vb[i] - eps[i] for i in range(4)):
        return False
    return any(va[j] >= vb[j] + 2.0 * eps[j] for j in range(4))


def assign_style_tag(entry: FrontierRouteEntry) -> str:
    """四大风格槽自动归类：高价差短平快 / 顺风吃息 / 稳健零息 / 深盘。"""
    u_o, u_f8, u_s, _ = entry.utility_vector()
    if entry.valuation.family == "CARRY" or (u_f8 >= 0.25 and u_f8 >= u_o * 0.6):
        return "顺风吃息"
    if abs(u_s) <= 0.05 and abs(u_f8) <= 0.12:
        return "稳健零息"
    if entry.volume_min_usdt >= 5_000_000.0 and entry.depth_verified:
        return "深盘"
    return "高价差短平快"


def prune_epsilon_frontier(
    entries: Sequence[FrontierRouteEntry],
    *,
    max_k: int | None = None,
    prev_frontier_keys: frozenset[str] = frozenset(),
    dom_streaks: dict[str, int] | None = None,
    exit_confirm_ticks: int = 3,
) -> tuple[list[FrontierRouteEntry], list[FrontierRouteEntry]]:
    """对同币候选执行 4 维 ε-支配剪枝。

    返回 `(full_frontier_shadow, capped_frontier)`：
    - `full_frontier_shadow`：完整非支配前沿（影子写快照用于攒成对样本）；
    - `capped_frontier`：当 `max_k` 指定且超出上限时，按四大风格槽各保 1 席、余位按 `V*` 补齐。
    """
    if not entries:
        return [], []
    # 先按同 route_key 去重保留 V* 最高者，disfavored 组内排序靠后
    by_key: dict[str, FrontierRouteEntry] = {}
    for item in entries:
        prev = by_key.get(item.route_key)
        if prev is None or item.valuation.v_star > prev.valuation.v_star:
            by_key[item.route_key] = item
    ordered = sorted(
        by_key.values(),
        key=lambda e: (0 if not e.disfavored else 1, -e.valuation.v_star, -e.score),
    )

    non_dominated: list[FrontierRouteEntry] = []
    for cand in ordered:
        dominated = any(
            other.route_key != cand.route_key and epsilon_dominates(other, cand)
            for other in ordered
        )
        if not dominated:
            if dom_streaks is not None:
                dom_streaks.pop(cand.route_key, None)
            tagged = FrontierRouteEntry(
                **{**cand.__dict__, "style_tag": cand.style_tag or assign_style_tag(cand)}
            )
            non_dominated.append(tagged)
        elif cand.route_key in prev_frontier_keys and dom_streaks is not None:
            # 前沿成员退出需连续 3 拍被支配防抖
            streak = dom_streaks.get(cand.route_key, 0) + 1
            if streak < max(1, exit_confirm_ticks):
                dom_streaks[cand.route_key] = streak
                tagged = FrontierRouteEntry(
                    **{**cand.__dict__, "style_tag": cand.style_tag or assign_style_tag(cand)}
                )
                non_dominated.append(tagged)
            else:
                dom_streaks.pop(cand.route_key, None)

    if not non_dominated:
        # 极端数值等价互支配防空：保 V* 最高者
        top = ordered[0]
        non_dominated = [FrontierRouteEntry(**{**top.__dict__, "style_tag": top.style_tag or assign_style_tag(top)})]

    non_dominated.sort(
        key=lambda e: (0 if not e.disfavored else 1, -(e.valuation.v_star * e.confidence), -e.score)
    )
    full_shadow = list(non_dominated)
    if max_k is None or len(non_dominated) <= max_k:
        return full_shadow, list(non_dominated)

    # 超出上限 K：按四大风格槽各保 1 席、余位按 V* 补齐
    picked: list[FrontierRouteEntry] = []
    picked_keys: set[str] = set()
    style_slots = ("高价差短平快", "顺风吃息", "稳健零息", "深盘")
    for slot_name in style_slots:
        if len(picked) >= max_k:
            break
        match = next(
            (e for e in non_dominated if e.route_key not in picked_keys and e.style_tag == slot_name),
            None,
        )
        if match is not None:
            picked.append(match)
            picked_keys.add(match.route_key)
    for e in non_dominated:
        if len(picked) >= max_k:
            break
        if e.route_key not in picked_keys:
            picked.append(e)
            picked_keys.add(e.route_key)
    picked.sort(key=lambda e: (0 if not e.disfavored else 1, -(e.valuation.v_star * e.confidence), -e.score))
    return full_shadow, picked


def required_primary_switch_delta(incumbent_v_star: float) -> float:
    """封顶主推粘性切换增量：max(0.15%, min(0.20 * V*(a), 0.40%))。"""
    rel = min(PRIMARY_SWITCH_REL_RATIO * max(0.0, float(incumbent_v_star)), PRIMARY_SWITCH_CAP_DELTA_PCT)
    return max(PRIMARY_SWITCH_BASE_DELTA_PCT, rel)


def classify_queue_tier(
    primary: FrontierRouteEntry,
    *,
    prev_tier: str | None = None,
    is_cool: bool = False,
) -> str:
    """依据冻结固定水位判定 S / J / O / DROPPED（含入场 vs 存续滞回）。"""
    v = primary.valuation.v_star
    n_major = primary.major_count
    depth_fresh_ok = (
        primary.depth_verified
        and primary.depth_usdt is not None
        and primary.depth_usdt >= MIN_DEPTH_NOTIONAL_USDT
        and (primary.depth_age_s is None or primary.depth_age_s <= S_MAX_DEPTH_AGE_SECONDS)
    )
    if is_cool:
        return "O" if v >= O_KEEP_V_STAR_PCT else "DROPPED"

    # S 强信号层（不常用所 disfavored 永不进 S，高肉仅在 J 层可见）
    s_thresh = S_KEEP_V_STAR_PCT if prev_tier == "S" else S_ENTER_V_STAR_PCT
    s_min_score = MIN_QUALITY_SCORE_KEEP if prev_tier == "S" else MIN_QUALITY_SCORE_ENTER
    if v >= s_thresh and n_major == 0 and (not primary.disfavored) and primary.score >= s_min_score and depth_fresh_ok:
        return "S"

    # J 待人判层
    j_thresh = J_KEEP_V_STAR_PCT if prev_tier in {"S", "J"} else J_ENTER_V_STAR_PCT
    j_min_score = MIN_QUALITY_SCORE_KEEP if prev_tier in {"S", "J"} else MIN_QUALITY_SCORE_ENTER
    if v >= j_thresh and n_major <= 2 and primary.score >= j_min_score:
        return "J"

    # O 观察层
    o_thresh = O_KEEP_V_STAR_PCT if prev_tier in {"S", "J", "O"} else O_ENTER_V_STAR_PCT
    if v >= o_thresh:
        return "O"

    return "DROPPED"


def compute_group_rank_key(
    primary: FrontierRouteEntry,
    *,
    age_seconds: float,
) -> float:
    """统一排序键：rank = V* × c × exp(-age / τ)（PULSE τ=60s，其余 τ=600s）。"""
    tau = FRESHNESS_TAU_PULSE_S if primary.valuation.family == "PULSE" else FRESHNESS_TAU_DEFAULT_S
    freshness = exp(-max(0.0, float(age_seconds)) / tau)
    return float(primary.valuation.v_star) * float(primary.confidence) * freshness


def apply_sj_capacity_cap(
    groups: Sequence[tuple[str, str, float, Any]],
    *,
    sj_cap: int = SJ_SHARED_CAPACITY,
) -> tuple[list[Any], list[Any], list[Any]]:
    """S+J 共享固定 15 组席位：S 永不溢出，尾部 J 自动溢出到纯内存 O 层。

    输入每项 `(group_key, tier, rank_key, payload)`。
    返回 `(s_items, j_items, o_items)`（均按 rank_key 降序）。
    """
    s_list = [g for g in groups if g[1] == "S"]
    j_list = [g for g in groups if g[1] == "J"]
    o_list = [g for g in groups if g[1] == "O"]
    s_list.sort(key=lambda g: g[2], reverse=True)
    j_list.sort(key=lambda g: g[2], reverse=True)
    o_list.sort(key=lambda g: g[2], reverse=True)

    rem_j_slots = max(0, int(sj_cap) - len(s_list))
    kept_j = j_list[:rem_j_slots]
    overflow_j = j_list[rem_j_slots:]
    merged_o = sorted([*o_list, *overflow_j], key=lambda g: g[2], reverse=True)[:O_MEMORY_CAPACITY]
    return [g[3] for g in s_list], [g[3] for g in kept_j], [g[3] for g in merged_o]

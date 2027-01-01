"""Huice v2.3 双轨影子评估与新旧实时对照引擎（m01–m06 + 四大新武器）。

支持配置层三态开关 `HUICE_V23_STRATEGY_MODE`:
- "off"    : 完全旁路，保持旧系统原样输出；
- "shadow" : 默认值，旧推荐照常输出，同拍内存并行运行 Huice v2.3 产出三类实时对照：
             ① legacy_only_blocked (旧推·新拦 + 精确拒因)
             ② both_matched        (新旧双命中 + 参数/V*/H*(x)/MT-TT/杠杆/分阶并排对照)
             ③ v23_only_added      (旧漏·v2.3 新增 + 四大新武器 & Core45 召回徽章)
- "active" : Huice v2.3 接管主队列推荐，同时继续保留对照遥测便于秒级回滚。
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict, deque
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import logging
from math import isfinite
from typing import Any, Literal, Sequence

from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity
from app.models.settings import canonical_triage_route_key
from app.runtime.cooperative import YieldBudget
from app.runtime.perf_flags import perf_v23_memo_enabled, perf_yield_ms
from app.services.snapshot_store import V23MarketLookupBundle, build_v23_market_lookup_bundle
from app.services.big_spread_alert import route_is_muted
from app.services.dividend_context import (
    DIVIDEND_FLAG_CODE,
    DIVIDEND_PREPRICE_FLAG_CODE,
)
from app.services.exchange_open_gate import check_cached_route_delist_block
from app.services.instrument_spreads import classify_scale_factor, is_price_scale_anomaly
from app.services.huice_v23.bundle_loader import (
    get_astro_presets,
    get_operational_pools,
    get_v23_params_hash,
    strip_quote_base,
)
from app.services.huice_v23.m01_delisting_and_micro_event_guard import (
    HIP3_COLLAR_THRESHOLD_PCT,
    evaluate_index_and_collar_guard,
)
from app.services.huice_v23.m02_tradfi_calendar_and_session_reset import (
    evaluate_session_and_reset_guard,
)
from app.services.huice_v23.m03_orderbook_fx_and_mt_router import (
    EXCHANGE_FEE_BP,
    midpoint_spread_pct,
    resolve_pair_fx_fee_one_way_bp,
    select_exec_route_v23,
)
from app.services.huice_v23.m04_valuator_eta_horizon_and_recall import (
    FROZEN_HORIZON_POLICY_SHA256,
    HORIZON_ALPHAS_BY_REGIME,
    HORIZON_HOURS_MAP,
    J_ENTER_V_STAR_PCT,
    O_ENTER_V_STAR_PCT,
    S_ENTER_V_STAR_PCT,
    compute_physical_mt_cost_pct,
    evaluate_dual_channel_core45_recall,
    lookup_eta_prod,
    resolve_headwind_penalty,
    select_optimal_horizon_v22,
)
from app.services.huice_v23.m05_locked_twap_and_new_tracks import (
    DELISTED_AND_CONFLICT_BLACKLIST,
    LPP_TAKEOVER_WINDOW_HOURS,
    NATIVE_MARK_INDEX_VENUES,
    estimate_locked_period_funding_bp,
    evaluate_dex_zero_fee_pulse_gate,
    evaluate_unpriced_locked_twap,
)
from app.services.huice_v23.m06_astro_card_tranche_and_sdk_guard import (
    resolve_effective_crossex_leverage,
)
from app.services.market_sessions import is_tradfi_symbol_session_open

StrategyMode = Literal["off", "shadow", "active"]

LEGACY_ENGINE_VERSION = "legacy"
V23_ENGINE_VERSION = "v2.3"
LEGACY_PARAMS_HASH = "legacy-a2fb511"

MAX_TRACKED_ROUTES = 1024
MAX_EVAL_CACHE = 512
MAX_TICK_HISTORY = 60
MAX_BLOCKED_ROWS = 40
MAX_MATCHED_ROWS = 40
MAX_ADDED_ROWS = 50
MAX_ACTIVE_SIGNALS = 60
MAX_V23_SNAPSHOT_WAVES = 256
V23_SNAPSHOT_DEBOUNCE_MS = 10 * 60 * 1000
V23_SNAPSHOT_CLOSE_COOLDOWN_MS = 60 * 1000

_logger = logging.getLogger(__name__)

# 子轨 → 肉眼可辨中文徽章映射
SUB_TRACK_BADGES: dict[str, str] = {
    "MODE1_PULSE": "[v2.3 脉冲]",
    "MODE2_CONFLUENCE": "[v2.3 共振]",
    "MODE3_INTERMEDIATE_HARVEST": "[v2.3 切频收息]",
    "CORE45_RECALL": "[v2.3 Core45召回]",
    "SAME_EXCHANGE_USDC_PULSE": "[v2.3 同所UTA]",
    "SAME_EXCHANGE_USDC_CARRY": "[v2.3 同所UTA]",
    "CROSS_USDC_ZERO_FX": "[v2.3 跨所双USDC]",
    "DEX_ZERO_FEE_PULSE": "[v2.3 0-Fee DEX]",
    "UNPRICED_LOCKED_TWAP": "[v2.3 拍前锁息]",
}

REJECT_LABELS: dict[str, str] = {
    "V23_BLACKLIST_DELIST": "下架/黑名单硬拦",
    "V23_TRADFI_CLOSED": "TradFi/亚太休市",
    "V23_RESET_BLACKOUT": "整点 :58~:01 黑洞",
    "V23_WIDE_BBO": "BBO 过宽",
    "V23_LOW_LIQ": "流动性 < 20万U",
    "V23_TOXIC_VEL": "1m 毒单急拉",
    "V23_COLLAR_OR_INDEX": "毒指数/HIP-3 撞板",
    "V23_ANCHOR_DRIFT": "基线 P50 漂移 > 0.45%",
    "V23_VSTAR_LOW": "V* 不足 (< 0.55%)",
    "V23_STALE_OR_MISSING": "双腿行情缺失/过旧",
    "V23_DIVIDEND_WINDOW": "派息窗口",
    "V23_DIVIDEND_PREPRICE_SUSPECT": "疑似派息抢跑",
}

HORIZON_POLICY_LABELS: dict[str, str] = {
    "D1_SCALP_FAST_15M": "D1 极速 15m",
    "D2_PULSE_STD_60M": "D2 标准 60m",
    "D3_SLOW_REVERT_240M": "D3 慢回归 240m",
    "D3_SQUEEZE_GUARD_240M": "D3 挤压盾 240m",
    "D4_CARRY_HOLD_480M": "D4 吃息 480m",
}

TIER1_VENUES = frozenset({"binance", "bybit", "okx"})
TIER3_VENUES = frozenset({"gate", "aster", "htx"})
DEFAULT_EXCLUDED_FOR_NEW_TRACKS = frozenset({"htx"})


def _safe_float(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if isfinite(num) else default


def _leg_quote(m: MarketSnapshot) -> str:
    raw_q = (m.original_quote_currency or "").strip().upper()
    if raw_q:
        return raw_q
    if m.exchange.strip().lower() in {"hyperliquid", "lighter"}:
        return "USDC"
    return (m.quote or "USDT").strip().upper() or "USDT"


def _leg_bbo_full_bp(m: MarketSnapshot) -> float:
    mid = 0.5 * (m.bid + m.ask)
    if mid <= 0.0:
        return 999.0
    return max(0.0, (m.ask - m.bid) / mid * 10_000.0)


def _leg_fee_bp(ex: str, mt: MarketType, quote: str) -> tuple[float, float]:
    e = ex.strip().lower()
    m = "spot" if mt == MarketType.SPOT else "perp"
    q = quote.strip().upper()
    if m == "perp" and q == "USDC" and (e, "perp_usdc") in EXCHANGE_FEE_BP:
        return EXCHANGE_FEE_BP[(e, "perp_usdc")]
    return EXCHANGE_FEE_BP.get((e, m), (5.0, 2.0))


def _estimate_depth_slip_bp(m: MarketSnapshot, target_notional_u: float = 1500.0) -> float:
    """结合盘口 BBO 与顶档深度/24h 成交额估算 1500U 吃单滑点（bp）。"""
    bbo_half = 0.5 * _leg_bbo_full_bp(m)
    vol = _safe_float(m.volume_24h_usdt) or 0.0
    top_notional = 0.0
    if m.bid_size and m.bid_size > 0 and m.ask_size and m.ask_size > 0:
        top_notional = min(m.bid * m.bid_size, m.ask * m.ask_size)
    if top_notional >= target_notional_u * 2.0:
        liq_slip = 1.0
    elif top_notional >= target_notional_u * 0.5:
        liq_slip = 2.5
    elif vol >= 20_000_000.0:
        liq_slip = 1.5
    elif vol >= 5_000_000.0:
        liq_slip = 2.5
    elif vol >= 1_000_000.0:
        liq_slip = 3.5
    else:
        liq_slip = 6.0
    return round(min(45.0, max(0.5, bbo_half + liq_slip)), 2)


def _estimate_leg_depth_u(leg: MarketSnapshot, *, side: Literal["buy", "sell"]) -> float:
    """估算单腿可执行顶档深度（USDT）：优先真实 bid/ask 顶档名义额，缺省按 24h 成交额保守折算，绝不硬写 25k/30k 假深。"""
    px = leg.ask if side == "buy" else leg.bid
    sz = leg.ask_size if side == "buy" else leg.bid_size
    if px and px > 0 and sz and sz > 0:
        val = float(px * sz)
        if isfinite(val) and val > 0:
            return val
    vol = _safe_float(leg.volume_24h_usdt)
    if vol is not None and vol > 0:
        return min(15_000.0, vol * 0.0005)
    return 0.0


def _estimate_pair_depth_u(buy_leg: MarketSnapshot, sell_leg: MarketSnapshot) -> float:
    return round(
        min(
            _estimate_leg_depth_u(buy_leg, side="buy"),
            _estimate_leg_depth_u(sell_leg, side="sell"),
        ),
        2,
    )


def _leg_premium_pct(leg: MarketSnapshot) -> float | None:
    if leg.market_type == MarketType.SPOT:
        return None
    prem = _safe_float(leg.premium_index_pct)
    if prem is not None:
        return round(prem, 4)
    mp = _safe_float(leg.mark_price)
    ip = _safe_float(leg.index_price)
    if mp is not None and ip is not None and mp > 0.0 and ip > 0.0:
        return round((mp - ip) / ip * 100.0, 4)
    return None


def _leg_funding_bounds(leg: MarketSnapshot) -> tuple[float | None, float | None]:
    if leg.market_type == MarketType.SPOT:
        return None, None
    raw_cap = _safe_float(leg.funding_cap_pct)
    raw_floor = _safe_float(leg.funding_floor_pct)
    cap = round(raw_cap, 4) if (raw_cap is not None and raw_cap > 0.0) else None
    floor = round(raw_floor, 4) if (raw_floor is not None and raw_floor < 0.0) else None
    if cap is not None and floor is None:
        floor = round(-cap, 4)
    elif floor is not None and cap is None:
        cap = round(abs(floor), 4)
    elif cap is None and floor is None and leg.exchange.strip().lower() == "hyperliquid":
        return 4.0, -4.0
    return cap, floor


def _normalize_interval_hours(raw_iv: Any) -> int | float | None:
    iv = _safe_float(raw_iv)
    if iv is None or iv <= 0.0:
        return None
    rounded = round(iv)
    if abs(iv - rounded) < 1e-6:
        return int(rounded)
    return round(iv, 2)


def _single_leg_display_fields(leg: MarketSnapshot) -> dict[str, Any]:
    is_spot = leg.market_type == MarketType.SPOT
    prem = _leg_premium_pct(leg)
    fr_rep = _safe_float(leg.funding_rate_pct)
    fr_nxt = _safe_float(leg.funding_next_rate_pct)
    fr = None if is_spot else (fr_rep if fr_rep is not None else fr_nxt)
    iv = None if is_spot else _normalize_interval_hours(leg.funding_interval_hours)
    cap, floor = _leg_funding_bounds(leg)
    return {
        "is_spot": is_spot,
        "premium_pct": prem,
        "funding_rate_pct": round(fr, 4) if fr is not None else None,
        "funding_interval_hours": iv,
        "funding_cap_pct": cap,
        "funding_floor_pct": floor,
    }


def _leg_display_metrics(buy_leg: MarketSnapshot, sell_leg: MarketSnapshot) -> dict[str, Any]:
    """提取与经典队列卡片（图 2）同口径的双腿实时溢价、费率、周期与上下限字段（纯内存零 IO）。"""
    bf = _single_leg_display_fields(buy_leg)
    sf = _single_leg_display_fields(sell_leg)
    b_spot, s_spot = bf["is_spot"], sf["is_spot"]
    b_prem, s_prem = bf["premium_pct"], sf["premium_pct"]
    prem_diff = (
        round(s_prem - b_prem, 4)
        if (not b_spot and not s_spot and b_prem is not None and s_prem is not None)
        else None
    )
    b_fr, s_fr = bf["funding_rate_pct"], sf["funding_rate_pct"]
    if (b_spot or b_fr is not None) and (s_spot or s_fr is not None):
        funding_diff = round((0.0 if s_spot else float(s_fr)) - (0.0 if b_spot else float(b_fr)), 4)
    else:
        funding_diff = None

    return {
        "buy_premium_pct": b_prem,
        "sell_premium_pct": s_prem,
        "premium_diff_pct": prem_diff,
        "buy_funding_rate_pct": b_fr,
        "buy_funding_interval_hours": bf["funding_interval_hours"],
        "buy_funding_cap_pct": bf["funding_cap_pct"],
        "buy_funding_floor_pct": bf["funding_floor_pct"],
        "sell_funding_rate_pct": s_fr,
        "sell_funding_interval_hours": sf["funding_interval_hours"],
        "sell_funding_cap_pct": sf["funding_cap_pct"],
        "sell_funding_floor_pct": sf["funding_floor_pct"],
        "funding_diff_pct": funding_diff,
    }


def _leg_has_funding_source(leg: MarketSnapshot) -> bool:
    if leg.market_type == MarketType.SPOT:
        return True
    if _safe_float(leg.funding_rate_pct) is not None or _safe_float(leg.funding_next_rate_pct) is not None:
        return True
    if _safe_float(leg.premium_index_pct) is not None:
        return True
    mp = _safe_float(leg.mark_price)
    ip = _safe_float(leg.index_price)
    return mp is not None and ip is not None and mp > 0.0 and ip > 0.0


def _is_any_leg_settling_this_hour(
    legs: Sequence[MarketSnapshot],
    now_utc: datetime,
    *,
    min_to_settle: float | None = None,
) -> bool:
    """统一判断本小时（含刚过整点 :00~:04 的 4h/8h 结算余震窗）是否有永续腿发生资金费率结算。"""
    now_u = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    if min_to_settle is not None and min_to_settle <= 60.0:
        return True
    future_ivs = [
        int(m.funding_interval_hours or 8)
        for m in legs
        if m.market_type == MarketType.FUTURE and int(m.funding_interval_hours or 8) > 0
    ]
    if not future_ivs:
        return False
    if any(iv <= 1 for iv in future_ivs):
        return True
    if now_u.minute < 5 and any(now_u.hour % iv == 0 for iv in future_ivs):
        return True
    next_hour = (now_u.hour + 1) % 24
    if now_u.minute >= 55 and any(next_hour % iv == 0 for iv in future_ivs):
        return True
    return False


def _project_pair_funding_profile(
    buy_leg: MarketSnapshot,
    sell_leg: MarketSnapshot,
    now_utc: datetime,
    *,
    leg_proj_cache: dict[tuple[int, str, float], Any] | None = None,
) -> dict[str, Any]:
    """复用主引擎 project_leg_funding 做实时溢价资费预测与离散结算现金流汇总（纯计算，失败优雅回落静态费率，缺资费不伪造高息）。"""
    from app.services.triage_equilibrium import (
        EVENT_MERGE_TOLERANCE_SECONDS,
        _cashflow_for_side,
        _notional_weights,
        project_leg_funding,
    )

    now_u = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    buy_iv = int(buy_leg.funding_interval_hours or 8) if buy_leg.market_type == MarketType.FUTURE else 0
    sell_iv = int(sell_leg.funding_interval_hours or 8) if sell_leg.market_type == MarketType.FUTURE else 0
    missing_funding_leg = (not _leg_has_funding_source(buy_leg)) or (not _leg_has_funding_source(sell_leg))
    buy_fr_static = 0.0 if buy_leg.market_type == MarketType.SPOT else (_safe_float(buy_leg.funding_rate_pct, 0.0) or 0.0)
    sell_fr_static = 0.0 if sell_leg.market_type == MarketType.SPOT else (_safe_float(sell_leg.funding_rate_pct, 0.0) or 0.0)
    static_net_hr_pct = ((sell_fr_static / sell_iv) if sell_iv > 0 else 0.0) - ((buy_fr_static / buy_iv) if buy_iv > 0 else 0.0)
    if missing_funding_leg and static_net_hr_pct > 0.0:
        static_net_hr_pct = 0.0

    buy_proj = None
    sell_proj = None
    steps_by_h: dict[str, list[tuple[float, bool]]] = {}
    used_discrete = False
    try:
        w_b, w_s = _notional_weights(buy_leg, sell_leg)
        if leg_proj_cache is not None:
            b_ck = (id(buy_leg), "long", round(float(w_b), 8))
            buy_proj = leg_proj_cache.get(b_ck)
            if buy_proj is None:
                buy_proj = project_leg_funding(buy_leg, side="long", now=now_u, notional_weight=w_b)
                leg_proj_cache[b_ck] = buy_proj
            s_ck = (id(sell_leg), "short", round(float(w_s), 8))
            sell_proj = leg_proj_cache.get(s_ck)
            if sell_proj is None:
                sell_proj = project_leg_funding(sell_leg, side="short", now=now_u, notional_weight=w_s)
                leg_proj_cache[s_ck] = sell_proj
        else:
            buy_proj = project_leg_funding(buy_leg, side="long", now=now_u, notional_weight=w_b)
            sell_proj = project_leg_funding(sell_leg, side="short", now=now_u, notional_weight=w_s)

        def _discrete_steps(horizon_hours: float) -> list[tuple[float, bool]]:
            if horizon_hours <= 0.0 or (buy_proj is None and sell_proj is None):
                return []
            raw_events: list[tuple[datetime, float, bool]] = []
            for proj in (buy_proj, sell_proj):
                if proj is None or proj.market_type == MarketType.SPOT.value:
                    continue
                if proj.next_settlement_at is None or not proj.interval_hours or proj.interval_hours <= 0:
                    continue
                iv_h = int(proj.interval_hours)
                t = proj.next_settlement_at
                t = t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)
                step = timedelta(hours=iv_h)
                # 覆盖整点滚期时钟微偏（容差 EVENT_MERGE_TOLERANCE_SECONDS），同时按周期上限封顶拍数防 :59:59.x 双倍计息
                if horizon_hours >= float(iv_h):
                    limit_end = now_u + timedelta(hours=horizon_hours, seconds=EVENT_MERGE_TOLERANCE_SECONDS)
                    max_events = int(horizon_hours // iv_h)
                else:
                    limit_end = now_u + timedelta(hours=horizon_hours, seconds=1)
                    max_events = 1
                idx = 0
                while idx < max_events and t <= limit_end:
                    rate = float(proj.projected_current_rate_pct) if idx == 0 else float(proj.steady_rate_pct)
                    cf = _cashflow_for_side(rate, proj.side) * float(proj.notional_weight)
                    # 仅对正在收息（cf > 0）且自身已锁定的当拍标记 locked，禁止 0 息 1h 腿跨腿抬升未锁 8h 腿
                    is_recv_locked = bool(cf > 0.0 and idx == 0 and (proj.current_locked or proj.progress_ratio >= 0.5))
                    raw_events.append((t, cf, is_recv_locked))
                    t = t + step
                    idx += 1
            if not raw_events:
                return []
            raw_events.sort(key=lambda item: item[0])
            merged: list[tuple[float, bool]] = []
            i = 0
            while i < len(raw_events):
                anchor_t = raw_events[i][0]
                step_cf = 0.0
                step_locked = False
                j = i
                while j < len(raw_events) and (raw_events[j][0] - anchor_t).total_seconds() <= EVENT_MERGE_TOLERANCE_SECONDS:
                    step_cf += raw_events[j][1]
                    step_locked = step_locked or raw_events[j][2]
                    j += 1
                if missing_funding_leg and step_cf > 0.0:
                    step_cf = 0.0
                    step_locked = False
                merged.append((step_cf, step_locked))
                i = j
            return merged

        for h_key, h_hours in HORIZON_HOURS_MAP.items():
            steps_by_h[h_key] = _discrete_steps(h_hours)
        used_discrete = bool(steps_by_h.get("8h"))
    except Exception:  # noqa: BLE001
        buy_proj = None
        sell_proj = None
        steps_by_h = {}
        used_discrete = False

    if used_discrete:
        carry_8h_pct = sum(cf for cf, _ in steps_by_h["8h"])
        if missing_funding_leg and carry_8h_pct > 0.0:
            carry_8h_pct = 0.0
        net_hr_pct = carry_8h_pct / 8.0
        abs_single_fr_bp = max(
            abs(float(buy_proj.projected_current_rate_pct)) if buy_proj is not None else 0.0,
            abs(float(sell_proj.projected_current_rate_pct)) if sell_proj is not None else 0.0,
            abs(buy_fr_static),
            abs(sell_fr_static),
        ) * 100.0
        mts_vals = [
            float(p.minutes_to_settlement)
            for p in (buy_proj, sell_proj)
            if p is not None and p.minutes_to_settlement is not None
        ]
        min_to_settle = round(min(mts_vals), 1) if mts_vals else None
    else:
        net_hr_pct = static_net_hr_pct
        carry_8h_pct = net_hr_pct * 8.0
        abs_single_fr_bp = max(abs(buy_fr_static), abs(sell_fr_static)) * 100.0
        mts_vals = [
            m for m in (_minutes_to_next_settle(buy_leg, now_u), _minutes_to_next_settle(sell_leg, now_u))
            if m is not None
        ]
        min_to_settle = min(mts_vals) if mts_vals else None

    return {
        "used_discrete": used_discrete,
        "missing_funding_leg": missing_funding_leg,
        "steps_by_h": steps_by_h,
        "net_hr_pct": net_hr_pct,
        "static_net_hr_pct": static_net_hr_pct,
        "carry_8h_pct": carry_8h_pct,
        "carry_8h_bp": round(carry_8h_pct * 100.0, 2),
        "abs_single_fr_bp": abs_single_fr_bp,
        "min_to_settle": min_to_settle,
        "buy_iv": buy_iv,
        "sell_iv": sell_iv,
    }


def _minutes_to_next_settle(m: MarketSnapshot, now_utc: datetime) -> float | None:
    if m.market_type == MarketType.SPOT:
        return None
    nxt = m.funding_next_time
    if nxt is not None:
        nxt_u = nxt.replace(tzinfo=UTC) if nxt.tzinfo is None else nxt.astimezone(UTC)
        diff = (nxt_u - now_utc).total_seconds() / 60.0
        if 0.0 <= diff <= 540.0:
            return round(diff, 1)
    iv = int(m.funding_interval_hours or 0)
    if iv <= 0:
        return None
    hour_utc = now_utc.hour
    next_slot_h = ((hour_utc // iv) + 1) * iv
    rem_h = next_slot_h - hour_utc
    rem_min = rem_h * 60.0 - now_utc.minute - now_utc.second / 60.0
    return round(max(0.0, rem_min), 1)


def _counter_tier(buy_ex: str, sell_ex: str) -> str:
    exs = {buy_ex.lower(), sell_ex.lower()}
    if exs & TIER3_VENUES:
        return "Tier-3"
    if exs <= TIER1_VENUES:
        return "Tier-1"
    return "Tier-2"


def _route_key_from_legs(buy_leg: MarketSnapshot, sell_leg: MarketSnapshot) -> str:
    return canonical_triage_route_key(
        symbol=buy_leg.symbol,
        buy_exchange=buy_leg.exchange,
        buy_market_type=buy_leg.market_type.value,
        buy_raw_symbol=buy_leg.raw_symbol,
        buy_hl_dex=buy_leg.dex,
        sell_exchange=sell_leg.exchange,
        sell_market_type=sell_leg.market_type.value,
        sell_raw_symbol=sell_leg.raw_symbol,
        sell_hl_dex=sell_leg.dex,
    )


def _route_dict_from_legs(buy_leg: MarketSnapshot, sell_leg: MarketSnapshot) -> dict[str, Any]:
    pair_type = (
        "SF"
        if (buy_leg.market_type == MarketType.SPOT and sell_leg.market_type == MarketType.FUTURE)
        else ("SS" if (buy_leg.market_type == MarketType.SPOT and sell_leg.market_type == MarketType.SPOT) else "FF")
    )
    return {
        "symbol": buy_leg.symbol,
        "pair_type": pair_type,
        "buy_exchange": buy_leg.exchange.lower(),
        "buy_market_type": buy_leg.market_type.value,
        "buy_raw_symbol": buy_leg.raw_symbol,
        "buy_hl_dex": buy_leg.dex,
        "buy_quote": _leg_quote(buy_leg),
        "sell_exchange": sell_leg.exchange.lower(),
        "sell_market_type": sell_leg.market_type.value,
        "sell_raw_symbol": sell_leg.raw_symbol,
        "sell_hl_dex": sell_leg.dex,
        "sell_quote": _leg_quote(sell_leg),
    }


def _preset_params_for_card(card_id: str, *, target_notional_u: float = 1500.0) -> dict[str, Any]:
    presets = get_astro_presets().get("cards") or {}
    card = presets.get(card_id) if isinstance(presets, dict) else None
    if not isinstance(card, dict):
        card = presets.get("ASTRO_SILVER_90") if isinstance(presets, dict) else None
    card = card if isinstance(card, dict) else {}
    target_eff = _safe_float(card.get("target_effective_leverage"), 2.0) or 2.0
    sdk_lev_hint = int(card.get("astro_sdk_leverage_int") or 2)
    scale_hint = _safe_float(card.get("notional_scale_factor"), 1.0) or 1.0
    lev_int, scaled_notional = resolve_effective_crossex_leverage(
        target_eff_leverage=target_eff,
        max_trade_usdt=target_notional_u,
        native_max_leverage=max(1, sdk_lev_hint),
    )
    weights = card.get("tranche_weights")
    if not isinstance(weights, list) or not (1 <= len(weights) <= 3):
        weights = [0.35, 0.65]
    return {
        "preset_card_id": card_id,
        "preset_name": str(card.get("name") or card_id),
        "leverage_int": int(lev_int),
        "effective_leverage": round(target_eff, 2),
        "notional_scale": round(scale_hint, 2),
        "scaled_notional_usdt": round(scaled_notional, 2),
        "tranche_weights": [round(float(w), 2) for w in weights],
        "step_close": [],
        "right_confirm_enabled": bool(card.get("right_confirm_enabled", False)),
    }


def _pick_core_preset_id(
    *,
    pair_type: str,
    sub_track: str,
    open_spread_pct: float,
    carry_8h_bp: float,
    buy_ex: str,
    sell_ex: str,
    buy_raw: str,
    sell_raw: str,
) -> str:
    if sub_track == "SAME_EXCHANGE_USDC_PULSE":
        return "ASTRO_SAME_EXCHANGE_USDC_PULSE_V23"
    if sub_track == "SAME_EXCHANGE_USDC_CARRY":
        return "ASTRO_SAME_EXCHANGE_USDC_CARRY_V23"
    if sub_track == "CROSS_USDC_ZERO_FX":
        return "ASTRO_CROSS_VENUE_DUAL_USDC_ZERO_FX_V23"
    if sub_track == "DEX_ZERO_FEE_PULSE":
        if {buy_ex.lower(), sell_ex.lower()} == {"hyperliquid", "lighter"}:
            return "ASTRO_HL_LIGHTER_CROSS_DEX_25BP_V23"
        return "ASTRO_LIGHTER_ZERO_FEE_25BP_V23"
    if sub_track == "UNPRICED_LOCKED_TWAP":
        return "ASTRO_UNPRICED_LOCKED_TWAP_V23"
    if sub_track == "MODE3_INTERMEDIATE_HARVEST":
        return "ASTRO_MODE3_INTERMEDIATE_HARVEST_V23"
    if pair_type == "SF":
        return "ASTRO_SF_PRO"
    if sub_track == "MODE2_CONFLUENCE" or carry_8h_bp >= 25.0:
        return "ASTRO_MODE2_CONFLUENCE_V23"
    if open_spread_pct >= 1.20:
        return "ASTRO_GOLD_120"
    if open_spread_pct >= 0.90:
        return "ASTRO_SILVER_90"
    return "ASTRO_BLUE_70"


class HuiceV23ShadowEvaluator:
    """无外推、全内存有界 Huice v2.3 双轨影子评估器。"""

    def __init__(
        self,
        *,
        mode: StrategyMode = "shadow",
        account_equity_usdt: float = 30_000.0,
    ) -> None:
        self.mode: StrategyMode = mode if mode in ("off", "shadow", "active") else "shadow"
        self.account_equity_usdt = max(1_000.0, float(account_equity_usdt))
        self.params_hash: str = get_v23_params_hash()
        self.pools = get_operational_pools()

        # 有界内存容器（已注册到 cache_census.py）
        self._prev_route_spreads: OrderedDict[str, deque[tuple[int, float]]] = OrderedDict()
        self._eval_by_route_key: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._pair_memo_cache: OrderedDict[str, tuple[Any, dict[str, Any]]] = OrderedDict()
        self._tick_history: deque[dict[str, Any]] = deque(maxlen=MAX_TICK_HISTORY)
        self._latest_v23_signals: list[dict[str, Any]] = []
        self._v23_snapshot_waves: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._tick_count: int = 0
        self._ticking: bool = False
        self._latest_comparison: dict[str, Any] = self._empty_comparison(now_ms=0)

    def _empty_comparison(self, *, now_ms: int) -> dict[str, Any]:
        return {
            "enabled": self.mode != "off",
            "mode": self.mode,
            "summary": {
                "mode": self.mode,
                "legacy_engine_version": LEGACY_ENGINE_VERSION,
                "legacy_params_hash": LEGACY_PARAMS_HASH,
                "v23_engine_version": V23_ENGINE_VERSION,
                "v23_params_hash": self.params_hash,
                "frozen_policy_sha256": FROZEN_HORIZON_POLICY_SHA256,
                "lpp_takeover_window_hours": LPP_TAKEOVER_WINDOW_HOURS,
                "evaluated_at_ms": now_ms,
                "tick_count": self._tick_count,
                "session": "UNKNOWN",
                "settle_tier": "1H_MINOR",
                "blackout_active": False,
                "blackout_reason": None,
                "legacy_actionable_count": 0,
                "legacy_watch_count": 0,
                "v23_total_count": 0,
                "legacy_only_blocked_count": 0,
                "both_matched_count": 0,
                "v23_only_added_count": 0,
                "by_sub_track": {},
                "by_reject_code": {},
                "markets_seen": 0,
                "opps_seen": 0,
                "bybit_perp_count": 0,
                "binance_usdc_count": 0,
                "lighter_count": 0,
            },
            "legacy_only_blocked": [],
            "both_matched": [],
            "v23_only_added": [],
        }

    @staticmethod
    def _is_route_muted(
        symbol: str,
        route: dict[str, Any] | None,
        *,
        risk_settings: Any | None,
        now: datetime,
    ) -> bool:
        if risk_settings is None or not isinstance(route, dict):
            return False
        sym = str(route.get("symbol") or symbol or "").strip().upper()
        buy_ex = str(route.get("buy_exchange") or "").strip().lower()
        sell_ex = str(route.get("sell_exchange") or "").strip().lower()
        if not (sym and buy_ex and sell_ex):
            return False
        try:
            return route_is_muted(
                sym,
                buy_ex,
                sell_ex,
                risk_settings,
                now,
                buy_hl_dex=route.get("buy_hl_dex") if isinstance(route.get("buy_hl_dex"), str) else None,
                sell_hl_dex=route.get("sell_hl_dex") if isinstance(route.get("sell_hl_dex"), str) else None,
                buy_raw_symbol=route.get("buy_raw_symbol") if isinstance(route.get("buy_raw_symbol"), str) else None,
                sell_raw_symbol=route.get("sell_raw_symbol") if isinstance(route.get("sell_raw_symbol"), str) else None,
            )
        except Exception:  # noqa: BLE001 - 单条静音规则异常绝不拖挂影子流
            return False

    def filter_comparison_payload(
        self,
        payload: dict[str, Any],
        *,
        risk_settings: Any | None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """按运行时最新静音规则（严格尊重 both_directions=False 与 hl:<dex>）即时过滤三栏影子快照。"""
        if risk_settings is None or not isinstance(payload, dict) or not payload.get("enabled"):
            return payload
        now_utc = now or datetime.now(UTC)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        else:
            now_utc = now_utc.astimezone(UTC)

        orig_blocked = list(payload.get("legacy_only_blocked") or ())
        orig_both = list(payload.get("both_matched") or ())
        orig_added = list(payload.get("v23_only_added") or ())

        def _keep(row: Any) -> bool:
            if not isinstance(row, dict):
                return False
            route = row.get("route") if isinstance(row.get("route"), dict) else None
            return not self._is_route_muted(
                str(row.get("symbol") or ""),
                route,
                risk_settings=risk_settings,
                now=now_utc,
            )

        filtered_blocked = [r for r in orig_blocked if _keep(r)]
        filtered_both = [r for r in orig_both if _keep(r)]
        filtered_added = [r for r in orig_added if _keep(r)]
        if (
            len(filtered_blocked) == len(orig_blocked)
            and len(filtered_both) == len(orig_both)
            and len(filtered_added) == len(orig_added)
        ):
            return payload

        by_sub_track: dict[str, int] = defaultdict(int)
        v23_keys: set[str] = set()
        for row in (*filtered_both, *filtered_added):
            rk = str(row.get("route_key") or "")
            if rk and rk in v23_keys:
                continue
            if rk:
                v23_keys.add(rk)
            v23 = row.get("v23") if isinstance(row.get("v23"), dict) else {}
            by_sub_track[str(v23.get("sub_track") or "MODE1_PULSE")] += 1
        by_reject_code: dict[str, int] = defaultdict(int)
        for row in filtered_blocked:
            for code in row.get("reject_codes") or ():
                if code:
                    by_reject_code[str(code)] += 1

        orig_summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
        return {
            **payload,
            "summary": {
                **orig_summary,
                "legacy_only_blocked_count": len(filtered_blocked),
                "both_matched_count": len(filtered_both),
                "v23_only_added_count": len(filtered_added),
                "v23_total_count": len(v23_keys),
                "by_sub_track": dict(by_sub_track),
                "by_reject_code": dict(by_reject_code),
            },
            "legacy_only_blocked": filtered_blocked,
            "both_matched": filtered_both,
            "v23_only_added": filtered_added,
        }

    def get_comparison_payload(
        self,
        *,
        risk_settings: Any | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if risk_settings is None:
            return self._latest_comparison
        return self.filter_comparison_payload(
            self._latest_comparison,
            risk_settings=risk_settings,
            now=now,
        )

    def get_active_queue_signals(
        self,
        *,
        limit: int = 50,
        risk_settings: Any | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        cap = max(1, limit)
        if risk_settings is None:
            return list(self._latest_v23_signals[:cap])
        now_utc = now or datetime.now(UTC)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        else:
            now_utc = now_utc.astimezone(UTC)
        kept: list[dict[str, Any]] = []
        for sig in self._latest_v23_signals:
            route = sig.get("route") if isinstance(sig.get("route"), dict) else None
            if self._is_route_muted(
                str(sig.get("symbol") or ""),
                route,
                risk_settings=risk_settings,
                now=now_utc,
            ):
                continue
            kept.append(sig)
            if len(kept) >= cap:
                break
        return kept

    def get_snapshot_wave_overlay(self) -> dict[str, dict[str, Any]]:
        """供快照回溯接口读取在途/近期波次的实时峰值与最后可见时间（零写操作）。"""
        return {
            rk: {
                "wave_id": w.get("wave_id"),
                "last_seen_ms": w.get("last_seen_ms"),
                "peak_open_spread_pct": w.get("peak_open_spread_pct"),
                "active": bool(w.get("active")),
            }
            for rk, w in self._v23_snapshot_waves.items()
        }

    def _build_v23_snapshot_features(self, row: dict[str, Any], *, peak_open_spread_pct: float | None, entered_at_ms: int, close_reason: str | None = None) -> dict[str, Any]:
        v23 = row.get("v23") if isinstance(row.get("v23"), dict) else {}
        open_sp = _safe_float(v23.get("open_spread_pct"))
        carry_bp = _safe_float(v23.get("carry_8h_bp"))
        features: dict[str, Any] = {
            "source_engine": "v23_shadow",
            "entered_at_ms": entered_at_ms,
            "open_exec_pct": open_sp,
            "open_spread_pct": open_sp,
            "close_spread_pct": _safe_float(v23.get("close_spread_pct")),
            "peak_open_spread_pct": peak_open_spread_pct if peak_open_spread_pct is not None else open_sp,
            "cost_pct": _safe_float(v23.get("eff_cost_pct"), 0.15),
            "carry_8h_pct": round(carry_bp / 100.0, 4) if carry_bp is not None else None,
            "v_by_horizon": v23.get("v_by_horizon") if isinstance(v23.get("v_by_horizon"), dict) else {},
            "sub_track": v23.get("sub_track"),
            "sub_track_badge": v23.get("sub_track_badge"),
            "route": row.get("route") if isinstance(row.get("route"), dict) else {},
            "volume_24h_usdt": _safe_float(v23.get("min_vol_24h_usdt")),
            "buy_premium_pct": _safe_float(v23.get("buy_premium_pct")),
            "sell_premium_pct": _safe_float(v23.get("sell_premium_pct")),
            "buy_funding_rate_pct": _safe_float(v23.get("buy_funding_rate_pct")),
            "sell_funding_rate_pct": _safe_float(v23.get("sell_funding_rate_pct")),
            "buy_funding_interval_hours": v23.get("buy_funding_interval_hours"),
            "sell_funding_interval_hours": v23.get("sell_funding_interval_hours"),
            "buy_funding_cap_pct": _safe_float(v23.get("buy_funding_cap_pct")),
            "sell_funding_cap_pct": _safe_float(v23.get("sell_funding_cap_pct")),
        }
        if close_reason:
            features["close_reason"] = close_reason
        return features

    def _evict_v23_snapshot_waves(self) -> None:
        if len(self._v23_snapshot_waves) <= MAX_V23_SNAPSHOT_WAVES:
            return
        # 优先淘汰已退队的旧波次，保留在途波次
        inactive_keys = [k for k, v in self._v23_snapshot_waves.items() if not v.get("active")]
        for k in inactive_keys:
            if len(self._v23_snapshot_waves) <= MAX_V23_SNAPSHOT_WAVES:
                break
            self._v23_snapshot_waves.pop(k, None)
        while len(self._v23_snapshot_waves) > MAX_V23_SNAPSHOT_WAVES:
            self._v23_snapshot_waves.popitem(last=False)

    async def sync_actionable_snapshots(
        self,
        feedback_store: Any,
        *,
        now_ms: int | None = None,
    ) -> int:
        """将 v23_only_added (仅 S/J) 进队/升档/离队写入 semi_snapshots（10m 防抖、有界容器、零 DB 迁移）。"""
        if feedback_store is None or self.mode == "off":
            return 0
        comp = self._latest_comparison if isinstance(self._latest_comparison, dict) else {}
        ts = int(now_ms if now_ms is not None else ((comp.get("summary") or {}).get("evaluated_at_ms") or 0))
        if ts <= 0:
            return 0

        current_sj: dict[str, dict[str, Any]] = {}
        keepalive_only_rows: dict[str, dict[str, Any]] = {}
        for row in comp.get("v23_only_added") or ():
            if not isinstance(row, dict):
                continue
            v23 = row.get("v23") if isinstance(row.get("v23"), dict) else {}
            tier = str(v23.get("tier") or "").upper()
            rk = str(row.get("route_key") or "").strip()
            if tier not in {"S", "J"} or not rk:
                continue
            current_sj[rk] = row
        # 补收 both_matched 中「旧 watch + 新 S/J」；对「旧 actionable + 新 S/J」仅保活已有 v23 波次防误写假 CLOSE
        for row in comp.get("both_matched") or ():
            if not isinstance(row, dict):
                continue
            v23 = row.get("v23") if isinstance(row.get("v23"), dict) else {}
            legacy = row.get("legacy") if isinstance(row.get("legacy"), dict) else {}
            tier = str(v23.get("tier") or "").upper()
            rk = str(row.get("route_key") or "").strip()
            if tier not in {"S", "J"} or not rk:
                continue
            if str(legacy.get("legacy_queue") or "").lower() == "actionable":
                keepalive_only_rows[rk] = row
            else:
                current_sj.setdefault(rk, row)

        written = 0
        for rk, row in keepalive_only_rows.items():
            if rk in current_sj:
                continue
            existing = self._v23_snapshot_waves.get(rk)
            if existing is None:
                continue
            v23 = row.get("v23") if isinstance(row.get("v23"), dict) else {}
            open_sp = _safe_float(v23.get("open_spread_pct"))
            prev_peak = _safe_float(existing.get("peak_open_spread_pct"))
            existing["last_seen_ms"] = ts
            existing["active"] = True
            existing["exited_at_ms"] = None
            if open_sp is not None:
                existing["peak_open_spread_pct"] = max(prev_peak, open_sp) if prev_peak is not None else open_sp
            existing["last_row"] = row
            self._v23_snapshot_waves.move_to_end(rk)

        for rk, row in current_sj.items():
            v23 = row.get("v23") if isinstance(row.get("v23"), dict) else {}
            tier = str(v23.get("tier") or "").upper()
            sym = str(row.get("symbol") or "").strip().upper()
            open_sp = _safe_float(v23.get("open_spread_pct"))
            v_star = float(_safe_float(v23.get("v_star"), 0.0) or 0.0)
            score = round(max(0.0, v_star * 25.0), 2)
            family = str(v23.get("sub_track") or "V23_SHADOW")
            h_star = str(v23.get("h_star") or "1h")
            group_key = f"v23:{rk}"
            sig_id = f"v23:{rk}"
            existing = self._v23_snapshot_waves.get(rk)

            if existing is None or (ts - int(existing.get("last_seen_ms") or 0)) > V23_SNAPSHOT_DEBOUNCE_MS:
                wave_id = f"v23:{rk}:{ts}"
                peak = open_sp
                feat = self._build_v23_snapshot_features(row, peak_open_spread_pct=peak, entered_at_ms=ts)
                try:
                    await feedback_store.write_snapshot_sync(
                        event="ENTER",
                        group_key=group_key,
                        wave_id=wave_id,
                        signal_id=sig_id,
                        symbol=sym,
                        tier=tier,
                        family=family,
                        h_star=h_star,
                        v_star=v_star,
                        score=score,
                        primary_route_key=rk,
                        features=feat,
                        params_hash=self.params_hash,
                        register_outcome=True,
                        ts_ms=ts,
                    )
                    written += 1
                except Exception:  # noqa: BLE001 - 单条快照失败不阻塞主循环，下拍重试
                    _logger.warning("huice_v23_shadow write ENTER snapshot failed rk=%s", rk, exc_info=True)
                    continue
                self._v23_snapshot_waves[rk] = {
                    "wave_id": wave_id,
                    "group_key": group_key,
                    "signal_id": sig_id,
                    "symbol": sym,
                    "tier": tier,
                    "family": family,
                    "h_star": h_star,
                    "v_star": v_star,
                    "score": score,
                    "entered_at_ms": ts,
                    "last_seen_ms": ts,
                    "peak_open_spread_pct": peak,
                    "active": True,
                    "exited_at_ms": None,
                    "last_close_write_ms": 0,
                    "last_row": row,
                }
                self._v23_snapshot_waves.move_to_end(rk)
                self._evict_v23_snapshot_waves()
            else:
                prev_tier = str(existing.get("tier") or "")
                prev_peak = _safe_float(existing.get("peak_open_spread_pct"))
                if open_sp is not None:
                    peak = max(prev_peak, open_sp) if prev_peak is not None else open_sp
                else:
                    peak = prev_peak
                existing["last_seen_ms"] = ts
                existing["peak_open_spread_pct"] = peak
                existing["active"] = True
                existing["exited_at_ms"] = None
                existing["v_star"] = v_star
                existing["score"] = score
                existing["family"] = family
                existing["h_star"] = h_star
                existing["last_row"] = row
                self._v23_snapshot_waves.move_to_end(rk)
                if tier != prev_tier:
                    feat = self._build_v23_snapshot_features(
                        row,
                        peak_open_spread_pct=peak,
                        entered_at_ms=int(existing["entered_at_ms"]),
                    )
                    try:
                        await feedback_store.write_snapshot_sync(
                            event="TIER_CHANGE",
                            group_key=group_key,
                            wave_id=str(existing["wave_id"]),
                            signal_id=sig_id,
                            symbol=sym,
                            tier=tier,
                            family=family,
                            h_star=h_star,
                            v_star=v_star,
                            score=score,
                            primary_route_key=rk,
                            features=feat,
                            params_hash=self.params_hash,
                            register_outcome=False,
                            ts_ms=ts,
                        )
                        existing["tier"] = tier
                        written += 1
                    except Exception:  # noqa: BLE001
                        _logger.warning("huice_v23_shadow write TIER_CHANGE snapshot failed rk=%s", rk, exc_info=True)

        # 离队留档（60s 防抖冷却避免高频闪断写爆 SQLite；超过 20m 且已非活跃的波次回收内存）
        stale_keys: list[str] = []
        for rk, w in list(self._v23_snapshot_waves.items()):
            if rk in current_sj or rk in keepalive_only_rows:
                continue
            if w.get("active"):
                w["active"] = False
                w["exited_at_ms"] = ts
                last_cw = int(w.get("last_close_write_ms") or 0)
                if (ts - last_cw) >= V23_SNAPSHOT_CLOSE_COOLDOWN_MS:
                    feat = self._build_v23_snapshot_features(
                        w.get("last_row") or {},
                        peak_open_spread_pct=_safe_float(w.get("peak_open_spread_pct")),
                        entered_at_ms=int(w.get("entered_at_ms") or ts),
                        close_reason="v23_only_exit",
                    )
                    try:
                        await feedback_store.write_snapshot_sync(
                            event="CLOSE",
                            group_key=str(w["group_key"]),
                            wave_id=str(w["wave_id"]),
                            signal_id=str(w["signal_id"]),
                            symbol=str(w["symbol"]),
                            tier="DROPPED",
                            family=str(w.get("family") or "V23_SHADOW"),
                            h_star=str(w.get("h_star") or "1h"),
                            v_star=float(w.get("v_star") or 0.0),
                            score=float(w.get("score") or 0.0),
                            primary_route_key=rk,
                            features=feat,
                            params_hash=self.params_hash,
                            register_outcome=False,
                            ts_ms=ts,
                        )
                        w["last_close_write_ms"] = ts
                        written += 1
                    except Exception:  # noqa: BLE001
                        _logger.warning("huice_v23_shadow write CLOSE snapshot failed rk=%s", rk, exc_info=True)
            elif (ts - int(w.get("last_seen_ms") or 0)) > (V23_SNAPSHOT_DEBOUNCE_MS * 2):
                stale_keys.append(rk)
        for rk in stale_keys:
            self._v23_snapshot_waves.pop(rk, None)
        return written

    def lookup_route_eval(self, route_key: str) -> dict[str, Any] | None:
        if not route_key:
            return None
        return self._eval_by_route_key.get(route_key)

    def _track_velocity_1m_bp(
        self,
        route_key: str,
        open_spread_pct: float,
        now_s: int,
        *,
        tick_vel_cache: dict[str, float] | None = None,
        spreads_store: OrderedDict[str, deque[tuple[int, float]]] | None = None,
    ) -> float:
        """60s 有界滑窗价差速率（bp/m），同拍同键幂等缓存防止跨子轨覆写归零。"""
        if tick_vel_cache is not None and route_key in tick_vel_cache:
            return tick_vel_cache[route_key]
        target_store = spreads_store if spreads_store is not None else self._prev_route_spreads
        win = target_store.get(route_key)
        if win is None:
            win = deque(maxlen=24)
            target_store[route_key] = win
        else:
            target_store.move_to_end(route_key)
        cutoff = now_s - 60
        while len(win) > 1 and win[0][0] < cutoff:
            win.popleft()
        vel_bp = 0.0
        if win:
            # 采样跨度不足 30s 时禁止 60/5=12x 放大微观 BBO 抖动；满 30s 再按分钟斜率估算，始终保留单拍真实剧烈跳变
            old_s, old_sp = win[0]
            last_s, last_sp = win[-1]
            span = max(1, now_s - old_s)
            raw_delta_bp = abs(open_spread_pct - old_sp) * 100.0
            win_vel = raw_delta_bp * (60.0 / float(span)) if span >= 30 else raw_delta_bp
            step_jump = abs(open_spread_pct - last_sp) * 100.0 if (now_s - last_s) <= 60 else 0.0
            vel_bp = max(win_vel, step_jump)
        if not win or win[-1][0] != now_s:
            win.append((now_s, open_spread_pct))
        else:
            win[-1] = (now_s, open_spread_pct)
        while len(target_store) > MAX_TRACKED_ROUTES:
            target_store.popitem(last=False)
        res = round(min(200.0, vel_bp), 2)
        if tick_vel_cache is not None:
            tick_vel_cache[route_key] = res
        return res

    @staticmethod
    def _is_leg_fresh_and_fx_valid(
        m: MarketSnapshot,
        now_utc: datetime,
        *,
        stale_after_s: float = 120.0,
    ) -> tuple[bool, str | None]:
        """校验单腿行情新鲜度与真 USDC 合约实时 FX 有效性（HL/Lighter USD 锚定永续免乘 FX）。"""
        ts = m.book_timestamp or m.upstream_timestamp or m.timestamp
        if ts is not None:
            ts_u = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
            age_s = (now_utc - ts_u).total_seconds()
            if age_s > stale_after_s or age_s < -30.0:
                return False, f"{m.exchange}:{m.raw_symbol} 报价过期 ({age_s:.0f}s)"
        ex_low = m.exchange.strip().lower()
        orig_q = _leg_quote(m)
        if orig_q == "USDC" and ex_low not in {"hyperliquid", "hl", "lighter", "rh-lighter"}:
            exp = m.quote_conversion_valid_until
            exp_u = (exp.replace(tzinfo=UTC) if exp.tzinfo is None else exp.astimezone(UTC)) if exp is not None else None
            if not m.quote_conversion_source or exp_u is None or exp_u <= now_utc:
                return False, f"{m.exchange}:{m.raw_symbol} 真 USDC 合约缺少有效 FX 折算"
        return True, None

    def _put_eval_cache(self, route_key: str, data: dict[str, Any]) -> None:
        self._eval_by_route_key[route_key] = data
        self._eval_by_route_key.move_to_end(route_key)
        while len(self._eval_by_route_key) > MAX_EVAL_CACHE:
            self._eval_by_route_key.popitem(last=False)

    def _put_memo_cache(self, route_key: str, fingerprint: Any, data: dict[str, Any]) -> None:
        self._pair_memo_cache[route_key] = (fingerprint, data)
        self._pair_memo_cache.move_to_end(route_key)
        while len(self._pair_memo_cache) > MAX_EVAL_CACHE:
            self._pair_memo_cache.popitem(last=False)

    @staticmethod
    def _leg_memo_fingerprint(m: MarketSnapshot) -> tuple[Any, ...]:
        return (
            m.exchange,
            m.market_type,
            m.symbol,
            m.raw_symbol,
            m.dex,
            m.original_quote_currency,
            m.quote,
            m.bid,
            m.ask,
            m.bid_size,
            m.ask_size,
            m.mark_price,
            m.index_price,
            m.premium_index_pct,
            m.funding_rate_pct,
            m.funding_next_rate_pct,
            m.funding_next_time,
            m.funding_interval_hours,
            m.funding_cap_pct,
            m.funding_floor_pct,
            m.funding_formula_type,
            m.volume_24h_usdt,
        )

    @staticmethod
    def _fprof_memo_fingerprint(fprof: dict[str, Any]) -> tuple[Any, ...]:
        steps_by_h = fprof.get("steps_by_h") or {}
        frozen_steps = tuple(
            (hk, tuple(steps_by_h.get(hk) or ()))
            for hk in ("15m", "1h", "4h", "8h")
        )
        return (
            bool(fprof.get("used_discrete")),
            bool(fprof.get("missing_funding_leg")),
            frozen_steps,
            fprof.get("net_hr_pct"),
            fprof.get("static_net_hr_pct"),
            fprof.get("carry_8h_pct"),
            fprof.get("carry_8h_bp"),
            fprof.get("abs_single_fr_bp"),
            fprof.get("min_to_settle"),
            fprof.get("buy_iv"),
            fprof.get("sell_iv"),
        )

    def _lookup_leg_from_index(
        self,
        exact_index: Mapping[tuple[str, str, str, str], MarketSnapshot],
        raw_index: Mapping[tuple[str, str, str], MarketSnapshot],
        sym_index: Mapping[tuple[str, str, str], MarketSnapshot],
        *,
        symbol: str,
        exchange: str,
        market_type: str,
        raw_symbol: str | None,
        hl_dex: str | None,
    ) -> MarketSnapshot | None:
        ex = exchange.strip().lower()
        mt = market_type.strip().lower()
        raw = (raw_symbol or "").strip().lower()
        dex = (hl_dex or "").strip().lower()
        if raw:
            if ex == "hyperliquid":
                eff_dex = dex or (raw.partition(":")[0] if ":" in raw else "main")
                hit = exact_index.get((ex, mt, raw, eff_dex))
                if hit is not None:
                    return hit
                if eff_dex == "main":
                    hit = exact_index.get((ex, mt, raw, ""))
                    if hit is not None:
                        return hit
            hit = raw_index.get((ex, mt, raw))
            if hit is not None:
                return hit
        return sym_index.get((ex, mt, symbol.strip().upper()))

    def _baseline_p50(
        self,
        baseline: Any,
        *,
        pair_type: str,
        symbol: str,
        buy_ex: str,
        buy_mt: str,
        sell_ex: str,
        sell_mt: str,
        open_spread_pct: float,
        now_s: int,
    ) -> tuple[float, bool]:
        if baseline is None:
            return 0.0, False
        key = f"{pair_type.upper()}:{symbol.upper()}:{buy_ex.lower()}:{buy_mt.lower()}:{sell_ex.lower()}:{sell_mt.lower()}"
        try:
            st = baseline.stats(key, current_spread_pct=open_spread_pct, now_s=now_s)
            p50 = _safe_float(getattr(st, "p50", None))
            samples = int(getattr(st, "sample_count", 0) or 0)
            if p50 is not None and samples >= 6:
                span_min = _safe_float(getattr(st, "span_minutes", None))
                # 与主引擎 _structural_p50_weight 对齐：仅当 15m 桶覆盖度充足时线性放满权重，避免刚重启/短窗样本误扣全额 P50
                if span_min is not None and span_min >= 0.0:
                    if getattr(st, "new_listing_no_baseline", False):
                        return 0.0, False
                    expected_buckets = max(1.0, span_min / 15.0 + 1.0)
                    coverage = min(1.0, samples / expected_buckets)
                    w_count = min(1.0, max(0.0, (samples - 6.0) / 10.0))
                    w_cov = min(1.0, max(0.0, (coverage - 0.25) / 0.20))
                    weight = w_count * w_cov
                    if weight <= 0.0:
                        return 0.0, False
                    return round(p50 * weight, 4), True
                return round(p50, 4), True
        except Exception:  # noqa: BLE001
            pass
        return 0.0, False

    def _evaluate_standard_pair(
        self,
        buy_leg: MarketSnapshot,
        sell_leg: MarketSnapshot,
        *,
        now_utc: datetime,
        now_s: int,
        baseline: Any,
        delisting_context: Any,
        dividend_context: Any = None,
        excluded_exchanges: frozenset[str],
        interval_transition_tracker: Any = None,
        allow_core45_recall: bool = True,
        tick_vel_cache: dict[str, float] | None = None,
        open_gate_index: Any = None,
        astro_card_gate_monitor: Any = None,
        spreads_store: OrderedDict[str, deque[tuple[int, float]]] | None = None,
        leg_proj_cache: dict[tuple[int, str, float], Any] | None = None,
        memo_updates: list[tuple[str, Any, dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """按 Huice v2.3 m01–m06 评估标准跨所 FF/SF 路线，返回完整通过/拦截诊断。"""
        _ = interval_transition_tracker
        route = _route_dict_from_legs(buy_leg, sell_leg)
        route_key = _route_key_from_legs(buy_leg, sell_leg)
        pair_type = route["pair_type"]
        symbol = buy_leg.symbol.upper()
        base_canon = strip_quote_base(symbol)
        buy_ex = buy_leg.exchange.lower()
        sell_ex = sell_leg.exchange.lower()
        buy_q = _leg_quote(buy_leg)
        sell_q = _leg_quote(sell_leg)

        open_sp = midpoint_spread_pct(buy_leg.ask, sell_leg.bid)
        close_sp = midpoint_spread_pct(buy_leg.bid, sell_leg.ask)
        vel_1m_bp = self._track_velocity_1m_bp(
            route_key, open_sp, now_s, tick_vel_cache=tick_vel_cache, spreads_store=spreads_store,
        )

        # 资费与周期特征（接入 project_leg_funding 实时溢价预测与离散结算现金流，同拍按单腿记忆化）
        fprof = _project_pair_funding_profile(
            buy_leg, sell_leg, now_utc, leg_proj_cache=leg_proj_cache,
        )
        buy_iv = fprof["buy_iv"]
        sell_iv = fprof["sell_iv"]

        b_fresh_ok, b_fresh_err = self._is_leg_fresh_and_fx_valid(buy_leg, now_utc)
        s_fresh_ok, s_fresh_err = self._is_leg_fresh_and_fx_valid(sell_leg, now_utc)

        dflag_hard_detail: str | None = None
        if delisting_context is not None:
            has_any_delist = (not hasattr(delisting_context, "_by_symbol")) or bool(delisting_context._by_symbol)
            if has_any_delist:
                try:
                    dflag = delisting_context.build_red_flag(
                        symbol,
                        buy_exchange=buy_ex,
                        buy_market_type=buy_leg.market_type.value,
                        sell_exchange=sell_ex,
                        sell_market_type=sell_leg.market_type.value,
                        buy_raw_symbol=buy_leg.raw_symbol,
                        sell_raw_symbol=sell_leg.raw_symbol,
                        now=now_utc,
                    )
                    if isinstance(dflag, dict) and str(dflag.get("severity") or "").lower() == "hard":
                        dflag_hard_detail = str(dflag.get("detail") or dflag.get("title") or "公告下架硬拦截")
                except Exception:  # noqa: BLE001
                    pass

        contract_delist_reason: str | None = None
        if open_gate_index is not None or astro_card_gate_monitor is not None:
            c_blocked, c_reason = check_cached_route_delist_block(
                buy_exchange=buy_ex,
                buy_market_type=buy_leg.market_type,
                buy_raw_symbol=buy_leg.raw_symbol,
                sell_exchange=sell_ex,
                sell_market_type=sell_leg.market_type,
                sell_raw_symbol=sell_leg.raw_symbol,
                symbol=symbol,
                buy_original_quote_currency=buy_leg.original_quote_currency,
                sell_original_quote_currency=sell_leg.original_quote_currency,
                buy_dex=buy_leg.dex,
                sell_dex=sell_leg.dex,
                open_gate_index=open_gate_index,
                astro_card_gate_monitor=astro_card_gate_monitor,
                now=now_utc,
            )
            if c_blocked and c_reason:
                contract_delist_reason = c_reason

        dividend_eval_dict: dict[str, Any] | None = None
        div_triggered_code: str = ""
        div_triggered_summary: str = ""
        if dividend_context is not None:
            try:
                b_prem_div = _safe_float(buy_leg.premium_index_pct)
                if b_prem_div is None and buy_leg.mark_price and buy_leg.index_price and buy_leg.index_price > 0:
                    b_prem_div = (buy_leg.mark_price - buy_leg.index_price) / buy_leg.index_price * 100.0
                s_prem_div = _safe_float(sell_leg.premium_index_pct)
                if s_prem_div is None and sell_leg.mark_price and sell_leg.index_price and sell_leg.index_price > 0:
                    s_prem_div = (sell_leg.mark_price - sell_leg.index_price) / sell_leg.index_price * 100.0
                ref_px = (
                    _safe_float(sell_leg.index_price)
                    or _safe_float(buy_leg.index_price)
                    or _safe_float(sell_leg.mark_price)
                    or _safe_float(buy_leg.mark_price)
                    or ((buy_leg.bid + buy_leg.ask) * 0.5 if buy_leg.bid > 0 and buy_leg.ask > 0 else None)
                )
                div_res = dividend_context.evaluate_route(
                    symbol,
                    buy_exchange=buy_ex,
                    buy_market_type=buy_leg.market_type.value,
                    buy_raw_symbol=buy_leg.raw_symbol,
                    buy_hl_dex=buy_leg.dex,
                    sell_exchange=sell_ex,
                    sell_market_type=sell_leg.market_type.value,
                    sell_raw_symbol=sell_leg.raw_symbol,
                    sell_hl_dex=sell_leg.dex,
                    buy_premium_pct=b_prem_div,
                    sell_premium_pct=s_prem_div,
                    buy_funding_rate_pct=_safe_float(buy_leg.funding_rate_pct),
                    sell_funding_rate_pct=_safe_float(sell_leg.funding_rate_pct),
                    buy_funding_interval_hours=buy_iv,
                    sell_funding_interval_hours=sell_iv,
                    open_spread_pct=open_sp,
                    ref_price=ref_px,
                    now=now_utc,
                )
                if div_res.triggered:
                    dividend_eval_dict = div_res.to_payload()
                    div_triggered_code = div_res.code
                    div_triggered_summary = div_res.summary
            except Exception:  # noqa: BLE001
                pass

        p50_pct, p50_known = self._baseline_p50(
            baseline,
            pair_type=pair_type,
            symbol=symbol,
            buy_ex=buy_ex,
            buy_mt=buy_leg.market_type.value,
            sell_ex=sell_ex,
            sell_mt=sell_leg.market_type.value,
            open_spread_pct=open_sp,
            now_s=now_s,
        )

        use_memo = perf_v23_memo_enabled() and dividend_eval_dict is None
        memo_fp: Any = None
        if use_memo:
            memo_fp = (
                self.params_hash,
                self._leg_memo_fingerprint(buy_leg),
                self._leg_memo_fingerprint(sell_leg),
                b_fresh_ok,
                b_fresh_err,
                s_fresh_ok,
                s_fresh_err,
                vel_1m_bp,
                p50_pct,
                p50_known,
                self._fprof_memo_fingerprint(fprof),
                dflag_hard_detail,
                contract_delist_reason,
                excluded_exchanges,
                allow_core45_recall,
                now_s // 60,
            )
            cached_entry = self._pair_memo_cache.get(route_key)
            if cached_entry is not None and cached_entry[0] == memo_fp:
                if memo_updates is None:
                    self._pair_memo_cache.move_to_end(route_key)
                return dict(cached_entry[1])

        vol_b = _safe_float(buy_leg.volume_24h_usdt)
        vol_s = _safe_float(sell_leg.volume_24h_usdt)
        vols = [v for v in (vol_b, vol_s) if v is not None and v >= 0.0]
        min_vol_24h = min(vols) if vols else 0.0
        bbo_buy_bp = _leg_bbo_full_bp(buy_leg)
        bbo_sell_bp = _leg_bbo_full_bp(sell_leg)
        max_bbo_bp = round(max(bbo_buy_bp, bbo_sell_bp), 2)

        net_hr_pct = fprof["net_hr_pct"]
        carry_8h_pct = fprof["carry_8h_pct"]
        carry_8h_bp = fprof["carry_8h_bp"]
        active_ivs = [iv for iv in (buy_iv, sell_iv) if iv > 0]
        fast_iv_h = min(active_ivs) if active_ivs else 8
        is_iv_mismatch = len(active_ivs) == 2 and active_ivs[0] != active_ivs[1]
        abs_single_fr_bp = fprof["abs_single_fr_bp"]
        min_to_settle = fprof["min_to_settle"]
        settling_this_hour = _is_any_leg_settling_this_hour((buy_leg, sell_leg), now_utc, min_to_settle=min_to_settle)

        rejects: list[dict[str, str]] = []
        soft_warnings: list[dict[str, str]] = []
        tradfi_offhours = False
        tradfi_session_reason: str | None = None
        reset_blackout = False
        reset_blackout_reason: str | None = None

        def _reject(code: str, detail: str) -> None:
            rejects.append({"code": code, "label": REJECT_LABELS.get(code, code), "detail": detail})

        # 0) 报价新鲜度与真 USDC FX 有效性校验
        for leg_ok, leg_err in ((b_fresh_ok, b_fresh_err), (s_fresh_ok, s_fresh_err)):
            if not leg_ok and leg_err:
                _reject("V23_STALE_OR_MISSING", leg_err)
                break

        # 0b) #T055: 归一化价格比 >= 2.0× 的未核验量级/面值异常硬拦，严防假机会进队列
        scale_bad, scale_ratio = is_price_scale_anomaly(
            buy_leg.bid, buy_leg.ask, sell_leg.bid, sell_leg.ask
        )
        if scale_bad and scale_ratio is not None:
            b_mid = (buy_leg.bid + buy_leg.ask) * 0.5
            s_mid = (sell_leg.bid + sell_leg.ask) * 0.5
            _, diag = classify_scale_factor(
                scale_ratio,
                direction="low" if b_mid < s_mid else "high",
            )
            _reject("V23_COLLAR_OR_INDEX", f"量级/面值异常 {scale_ratio:.2f}×（{diag}）")

        # 1) m01: Tier-D 黑名单 / 下架硬拒
        if (
            base_canon in self.pools.tier_d_blacklist
            or buy_leg.raw_symbol.upper() in DELISTED_AND_CONFLICT_BLACKLIST
            or sell_leg.raw_symbol.upper() in DELISTED_AND_CONFLICT_BLACKLIST
        ):
            _reject("V23_BLACKLIST_DELIST", f"{base_canon} 命中 Huice v2.3 Tier-D 退市/冲突硬黑名单")

        if dflag_hard_detail is not None:
            _reject("V23_BLACKLIST_DELIST", dflag_hard_detail)

        if contract_delist_reason is not None:
            _reject("V23_BLACKLIST_DELIST", contract_delist_reason)

        # 1b) #T052: TradFi 股票/ETF 跨所派息窗口 / 无公告疑似派息抢跑硬拦
        if dividend_eval_dict is not None:
            if div_triggered_code == DIVIDEND_FLAG_CODE:
                _reject("V23_DIVIDEND_WINDOW", div_triggered_summary)
            elif div_triggered_code == DIVIDEND_PREPRICE_FLAG_CODE:
                _reject("V23_DIVIDEND_PREPRICE_SUSPECT", div_triggered_summary)

        # 2) m02: TradFi / 亚太休市软提醒（方案 A：不硬拦截，挂 [盘外休市] 黄标由交易员人工拍板；真退市与 HIP-3 撞板仍硬拦）
        for leg_label, leg_m in (("买腿", buy_leg), ("卖腿", sell_leg)):
            tradfi_open, t_reason = is_tradfi_symbol_session_open(leg_m.symbol, now_utc)
            if not tradfi_open:
                tradfi_offhours = True
                tradfi_session_reason = t_reason
                soft_warnings.append({
                    "code": "V23_TRADFI_OFFHOURS",
                    "label": "盘外休市",
                    "detail": f"{leg_label} {leg_m.exchange}:{leg_m.raw_symbol} 当前处于盘外/休市窗 ({t_reason})，请注意盘外指数同源性与开盘跳空",
                })
                break

        # 3) m01: HIP-3 -4.85% 撞板封锁 & 跨所原生指数撕裂
        for leg_m in (buy_leg, sell_leg):
            if leg_m.exchange.lower() == "hyperliquid" and (leg_m.dex or "main").lower() != "main":
                prem_pct = _safe_float(leg_m.premium_index_pct)
                if prem_pct is None and leg_m.mark_price and leg_m.index_price and leg_m.index_price > 0:
                    prem_pct = (leg_m.mark_price - leg_m.index_price) / leg_m.index_price * 100.0
                if prem_pct is not None and prem_pct <= HIP3_COLLAR_THRESHOLD_PCT:
                    verdict = evaluate_index_and_collar_guard(
                        abs_basis_24h_samples_bp=[],
                        index_src_a=0,
                        index_src_b=0,
                        cross_idx_div_bp=0.0,
                        is_hip3=True,
                        hip3_native_premium_pct=prem_pct,
                        hip3_is_rth_or_crypto=False,
                        hip3_cross_spread_bp=open_sp * 100.0,
                        hip3_net_fr_bp=carry_8h_bp,
                    )
                    if not verdict.allowed:
                        _reject("V23_COLLAR_OR_INDEX", f"HIP-3 原生溢价 {prem_pct:.2f}% 触发双向撞板封锁")
                        break

        # 4) m02: 四时段缩仓 + 整点 :58~:01 防踩踏软提醒（不硬拦截、不向常态 V* 注入临时负惩罚）
        is_longtail = len(vols) < 2 or min_vol_24h < 3_000_000.0
        est_depth_u = _estimate_pair_depth_u(buy_leg, sell_leg)
        sess_guard = evaluate_session_and_reset_guard(
            ts_utc=now_utc,
            buy_exchange=buy_ex,
            sell_exchange=sell_ex,
            min_depth20_u=est_depth_u,
            target_notional_u=1500.0,
            any_leg_settling_this_hour=settling_this_hour,
            is_longtail=is_longtail,
        )
        if sess_guard.block_open_reason:
            reset_blackout = True
            reset_blackout_reason = sess_guard.block_open_reason
            soft_warnings.append({
                "code": "V23_RESET_BLACKOUT",
                "label": "整点防踩踏",
                "detail": f"当前处于整点结算窗 ({sess_guard.block_open_reason}, {sess_guard.session}/{sess_guard.settle_tier})，建议避开 :58~:01 市价追单或改挂 Maker",
            })

        # 5) 流动性与 BBO 硬底线（单/双腿缺量严禁绕过 20万U 红线）
        if len(vols) < 2:
            _reject("V23_LOW_LIQ", "单腿或双腿缺少 24h 成交额数据，禁止绕过 20万U 硬底线")
        elif min_vol_24h < 200_000.0:
            _reject("V23_LOW_LIQ", f"较薄腿 24h 成交额 {min_vol_24h/10_000:.1f}万U < 20万U 硬底线")
        if max_bbo_bp > 45.0:
            _reject("V23_WIDE_BBO", f"最宽腿盘口点差 {max_bbo_bp:.1f}bp > 45bp 红线")

        # 6) m03: COST_OPTIMAL_MT_TT 执行路由 + 毒单速度硬拦（按常态滑点估值，整点防踩踏仅作软提示不砸负 V*）
        slip_buy_bp = _estimate_depth_slip_bp(buy_leg)
        slip_sell_bp = _estimate_depth_slip_bp(sell_leg)
        as_buy_bp = round(4.2 + 0.08 * min(80.0, vel_1m_bp), 2)
        as_sell_bp = round(4.2 + 0.08 * min(80.0, vel_1m_bp), 2)
        exec_mode_hint = "MODE2_CONFLUENCE" if carry_8h_bp >= 25.0 else "MODE1_PULSE"
        exec_dec = select_exec_route_v23(
            buy_ex=buy_ex,
            buy_mkt="spot" if buy_leg.market_type == MarketType.SPOT else "perp",
            buy_quote=buy_q,
            sell_ex=sell_ex,
            sell_mkt="spot" if sell_leg.market_type == MarketType.SPOT else "perp",
            sell_quote=sell_q,
            slip_buy_bp=slip_buy_bp,
            slip_sell_bp=slip_sell_bp,
            as_buy_bp=as_buy_bp,
            as_sell_bp=as_sell_bp,
            bbo_half_buy_bp=0.5 * bbo_buy_bp,
            bbo_half_sell_bp=0.5 * bbo_sell_bp,
            vel_1m_spread_bp=vel_1m_bp,
            mode=exec_mode_hint,
        )
        if exec_dec.exec_mode == "BLOCK":
            _reject("V23_TOXIC_VEL", f"1m 价差速率 {vel_1m_bp:.1f}bp/m 触发毒单拦截 ({exec_dec.blocked_reason})")

        # 7) m04: 正交双查表 (ETA_PROD_TABLE x HORIZON_ALPHAS_BY_REGIME) + 实时预测离散结算 + H*(x) 倒计时
        eff_anchor = p50_pct if p50_known else 0.0
        # 仅对非顺风 Carry / 逆风脉冲启用 |P50| > 0.45% 漂移硬拦；顺风吃息（carry_8h >= 10bp 且正开仓）的高 P50 属正常资费定价基差，不再误杀
        if p50_known and abs(eff_anchor) > 0.45 and (carry_8h_bp < 10.0 or open_sp < 0.0):
            _reject("V23_ANCHOR_DRIFT", f"24h 基线 |P50|={abs(eff_anchor):.2f}% > 0.45% 漂移拦截")

        # 正价差开仓保底 room >= 0（不再把低于 P50 的正开 Carry 倒扣成负数）；负价差开仓全额扣减即期倒挂（严禁乘 alpha 缩水）
        room_pct = max(0.0, open_sp - max(0.0, eff_anchor)) if open_sp >= 0.0 else open_sp
        streak_k = 2 if carry_8h_bp >= 25.0 else 1
        eta_prod = lookup_eta_prod(fast_iv_h, streak_k, abs_single_fr_bp)
        # 仅当已扣高 P50 (>=0.25%) 的持续顺风 Carry 时，对整段 8h 放开 0.60/0.55 防双重折损；未扣高 P50 时仅对收息主导腿已锁定的当拍局部抬至 0.60
        has_high_p50_carry = (not fprof["missing_funding_leg"]) and carry_8h_bp >= 20.0 and open_sp >= 0.0 and eff_anchor >= 0.25
        carry_eta_first = max(eta_prod, 0.60) if has_high_p50_carry else eta_prod
        carry_eta_next = max(eta_prod, 0.55) if has_high_p50_carry else eta_prod
        allow_locked_first_boost = (not fprof["missing_funding_leg"]) and carry_8h_bp >= 20.0 and open_sp >= 0.0
        hw_pen = resolve_headwind_penalty(net_hr_pct * 100.0, headwind_streak=0)

        fb_t, fb_m = _leg_fee_bp(buy_ex, buy_leg.market_type, buy_q)
        fs_t, fs_m = _leg_fee_bp(sell_ex, sell_leg.market_type, sell_q)
        fx_bp = resolve_pair_fx_fee_one_way_bp(buy_ex, buy_q, sell_ex, sell_q)
        cost_tt_pct = round(2.0 * (fb_t + fs_t + slip_buy_bp + slip_sell_bp + fx_bp) / 100.0, 4)
        # 物理 MT 往返成本（消除旧 1.85x 双扣）
        if exec_dec.exec_mode == "MT_BUY":
            cost_mt_pct = compute_physical_mt_cost_pct(
                maker_fee_bp=fb_m, taker_fee_bp=fs_t,
                taker_half_spread_bp=0.5 * bbo_sell_bp, taker_depth_slip_bp=max(0.5, slip_sell_bp - 0.5 * bbo_sell_bp),
                maker_adverse_selection_bp=1.5, fx_fee_bp=fx_bp,
            )
        elif exec_dec.exec_mode == "MT_SELL":
            cost_mt_pct = compute_physical_mt_cost_pct(
                maker_fee_bp=fs_m, taker_fee_bp=fb_t,
                taker_half_spread_bp=0.5 * bbo_buy_bp, taker_depth_slip_bp=max(0.5, slip_buy_bp - 0.5 * bbo_buy_bp),
                maker_adverse_selection_bp=1.5, fx_fee_bp=fx_bp,
            )
        else:
            cost_mt_pct = min(
                compute_physical_mt_cost_pct(
                    maker_fee_bp=fb_m, taker_fee_bp=fs_t,
                    taker_half_spread_bp=0.5 * bbo_sell_bp, taker_depth_slip_bp=max(0.5, slip_sell_bp - 0.5 * bbo_sell_bp),
                    fx_fee_bp=fx_bp,
                ),
                compute_physical_mt_cost_pct(
                    maker_fee_bp=fs_m, taker_fee_bp=fb_t,
                    taker_half_spread_bp=0.5 * bbo_buy_bp, taker_depth_slip_bp=max(0.5, slip_buy_bp - 0.5 * bbo_buy_bp),
                    fx_fee_bp=fx_bp,
                ),
            )
        eff_cost_pct = cost_tt_pct if exec_dec.exec_mode == "TT" else cost_mt_pct

        if carry_8h_bp >= 40.0 and room_pct < 0.60:
            regime = "CARRY_PRICED_IN"
        elif carry_8h_bp >= 15.0 or is_iv_mismatch:
            regime = "SLOW_OR_MID_TW"
        else:
            regime = "PULSE_FAST"

        alphas = HORIZON_ALPHAS_BY_REGIME[regime]
        v_by_h: dict[str, float] = {}
        for h_key, h_hours in HORIZON_HOURS_MAP.items():
            if fprof["used_discrete"]:
                fr_term = 0.0
                for step_idx, (step_cf, step_locked) in enumerate(fprof["steps_by_h"].get(h_key, ())):
                    if step_cf >= 0.0:
                        if has_high_p50_carry:
                            step_eta = carry_eta_first if step_idx == 0 else carry_eta_next
                        elif allow_locked_first_boost and step_idx == 0 and step_locked:
                            step_eta = max(eta_prod, 0.60)
                        else:
                            step_eta = eta_prod
                        fr_term += step_cf * step_eta
                    else:
                        fr_term += step_cf * hw_pen
            else:
                fr_term = (
                    (net_hr_pct * h_hours * carry_eta_first)
                    if net_hr_pct >= 0.0
                    else (net_hr_pct * h_hours * hw_pen)
                )
            # 负价差开仓（open_sp < 0）严禁乘以 alpha 缩水即期倒挂，并叠加向正中枢回归的平仓损耗
            spread_term = (
                alphas[h_key] * room_pct
                if open_sp >= 0.0
                else (open_sp - alphas[h_key] * max(0.0, eff_anchor))
            )
            v_by_h[h_key] = round(spread_term + fr_term - eff_cost_pct, 4)

        h_star, hold_min, policy_tier = select_optimal_horizon_v22(
            v_by_h,
            carry_8h_bp=carry_8h_bp,
            s_open_bp=open_sp * 100.0,
            kind=pair_type,
            counter_tier=_counter_tier(buy_ex, sell_ex),
            is_iv_mismatch=is_iv_mismatch,
            fast_iv_h=fast_iv_h,
            streak_k=streak_k,
        )
        # 顺风吃息（4h/8h 周期且 carry_8h >= 15bp）若被 D1(15m/1h) 锁死错过结算拍，允许升级到更优的 4h/8h 持仓视界
        if carry_8h_bp >= 15.0 and open_sp >= 0.0 and h_star in ("15m", "1h"):
            best_carry_h = max(("4h", "8h"), key=lambda hk: v_by_h.get(hk, -999.0))
            if v_by_h.get(best_carry_h, -999.0) > v_by_h.get(h_star, -999.0) + 0.05:
                h_star = best_carry_h
                hold_min = int(round(HORIZON_HOURS_MAP[h_star] * 60.0))
                policy_tier = "D4_CARRY_HOLD_480M" if h_star == "8h" else "D3_SLOW_REVERT_240M"
        v_star = round(v_by_h.get(h_star, max(v_by_h.values())), 4)

        has_hard_reject = bool(rejects)
        sub_track = "MODE2_CONFLUENCE" if (carry_8h_bp >= 25.0 and open_sp >= 0.0) else "MODE1_PULSE"
        if is_iv_mismatch and carry_8h_bp >= 20.0 and not has_hard_reject:
            sub_track = "MODE3_INTERMEDIATE_HARVEST"
        trigger_mode = sub_track
        tier = "DROPPED"
        recalled_by: str | None = None

        if not has_hard_reject:
            if v_star >= S_ENTER_V_STAR_PCT:
                tier = "S"
            elif v_star >= J_ENTER_V_STAR_PCT:
                tier = "J"
            else:
                cur_tier = "O" if v_star >= O_ENTER_V_STAR_PCT else "DROPPED"
                # 方案 A + 选项 2：SF（现合）只要实时预测或当前已报资费任一为负，或永续腿缺资费，即禁止走 Core45 降阈召回与 O 级低门槛
                sf_neg_funding = pair_type == "SF" and (
                    carry_8h_pct < 0.0
                    or fprof["static_net_hr_pct"] < 0.0
                    or fprof["missing_funding_leg"]
                )
                if allow_core45_recall and not sf_neg_funding:
                    ok_rec, rec_code, rec_v = evaluate_dual_channel_core45_recall(
                        is_hard_rejected=False,
                        current_tier=cur_tier,
                        canonical_asset=base_canon,
                        tier_d_blacklist=set(self.pools.tier_d_blacklist),
                        is_interval_mismatch=is_iv_mismatch,
                        price_surge_60m_pct=0.0,
                        eff_anchor_pct=eff_anchor,
                        open_exec_pct=open_sp,
                        conservative_room_pct=room_pct,
                        carry_8h_pct=carry_8h_pct,
                        cost_tt_pct=cost_tt_pct,
                        cost_mt_pct=cost_mt_pct,
                        is_sf=(pair_type == "SF"),
                        has_gate=("gate" in {buy_ex, sell_ex}),
                        vol_min_24h_usdt=min_vol_24h if len(vols) == 2 else 0.0,
                        minutes_to_next_settle=min_to_settle,
                        now_utc=now_utc,
                    )
                    if ok_rec and rec_code:
                        tier = "J"
                        sub_track = "CORE45_RECALL"
                        trigger_mode = rec_code
                        recalled_by = rec_code
                        v_star = max(v_star, round(rec_v, 4))
                # 释放 O 级观察档（0.55% <= V* < 0.80%，负息 SF 同样不给 O 级低门槛）
                if tier == "DROPPED" and cur_tier == "O" and not sf_neg_funding:
                    tier = "O"
                if tier not in ("S", "J", "O"):
                    if sf_neg_funding and v_star >= O_ENTER_V_STAR_PCT:
                        _reject(
                            "V23_VSTAR_LOW",
                            f"SF 现合负资费 ({carry_8h_bp:+.1f}bp/8h) 禁用降阈召回，须满足 V* ≥ {J_ENTER_V_STAR_PCT:.2f}%（当前 {v_star:+.2f}%）",
                        )
                    else:
                        _reject(
                            "V23_VSTAR_LOW",
                            f"v2.3 V*={v_star:+.2f}% < 观察进场线 {O_ENTER_V_STAR_PCT:.2f}%（H*={h_star}, 成本={eff_cost_pct:.2f}%, η={eta_prod:.2f}）",
                        )

        preset_id = _pick_core_preset_id(
            pair_type=pair_type,
            sub_track=sub_track,
            open_spread_pct=open_sp,
            carry_8h_bp=carry_8h_bp,
            buy_ex=buy_ex,
            sell_ex=sell_ex,
            buy_raw=buy_leg.raw_symbol,
            sell_raw=sell_leg.raw_symbol,
        )
        preset = _preset_params_for_card(preset_id, target_notional_u=round(1500.0 * sess_guard.size_multiplier, 2))
        passed = tier in ("S", "J", "O") and not rejects

        out_result = {
            "engine_version": V23_ENGINE_VERSION,
            "params_hash": self.params_hash,
            "route_key": route_key,
            "symbol": symbol,
            "base_canon": base_canon,
            "pair_type": pair_type,
            "route": route,
            "passed": passed,
            "tier": tier,
            "sub_track": sub_track,
            "sub_track_badge": SUB_TRACK_BADGES.get(sub_track, "[v2.3 脉冲]"),
            "trigger_mode": trigger_mode,
            "recalled_by": recalled_by,
            "v_star": round(v_star, 4),
            "v_by_horizon": v_by_h,
            "h_star": h_star,
            "hold_min": hold_min,
            "policy_tier": policy_tier,
            "policy_label": HORIZON_POLICY_LABELS.get(policy_tier, policy_tier),
            "regime": regime,
            "eta_prod": round(carry_eta_first, 4),
            "open_spread_pct": round(open_sp, 4),
            "close_spread_pct": round(close_sp, 4),
            "p50_pct": round(eff_anchor, 4),
            "p50_known": p50_known,
            "carry_8h_bp": carry_8h_bp,
            "fast_iv_h": fast_iv_h,
            "is_iv_mismatch": is_iv_mismatch,
            "minutes_to_settle": min_to_settle,
            "min_vol_24h_usdt": round(min_vol_24h, 2) if vols else None,
            "max_bbo_bp": max_bbo_bp,
            "vel_1m_spread_bp": vel_1m_bp,
            "cost_mt_pct": round(cost_mt_pct, 4),
            "cost_tt_pct": round(cost_tt_pct, 4),
            "eff_cost_pct": round(eff_cost_pct, 4),
            "exec_mode": exec_dec.exec_mode,
            "maker_exchange": exec_dec.maker_exchange,
            "taker_exchange": exec_dec.taker_exchange,
            "limit_pricing": exec_dec.limit_pricing,
            "maker_ttl_sec": exec_dec.maker_ttl_sec,
            "session": sess_guard.session,
            "settle_tier": sess_guard.settle_tier,
            "session_size_mult": sess_guard.size_multiplier,
            "tradfi_offhours": tradfi_offhours,
            "tradfi_session_reason": tradfi_session_reason,
            "reset_blackout": reset_blackout,
            "reset_blackout_reason": reset_blackout_reason,
            "soft_warnings": soft_warnings,
            "rejects": rejects,
            "dividend_guard": dividend_eval_dict,
            **_leg_display_metrics(buy_leg, sell_leg),
            **preset,
        }
        if use_memo and memo_fp is not None:
            if memo_updates is not None:
                memo_updates.append((route_key, memo_fp, out_result))
            else:
                self._put_memo_cache(route_key, memo_fp, out_result)
        return out_result

    def _group_fresh_futures_by_sym(
        self,
        markets: Sequence[MarketSnapshot],
        *,
        now_utc: datetime,
        excluded_exchanges: frozenset[str],
    ) -> dict[str, list[MarketSnapshot]]:
        futures_by_sym: dict[str, list[MarketSnapshot]] = defaultdict(list)
        for m in markets:
            if m.market_type != MarketType.FUTURE:
                continue
            if m.exchange.lower() in excluded_exchanges or m.exchange.lower() in DEFAULT_EXCLUDED_FOR_NEW_TRACKS:
                continue
            if m.bid <= 0 or m.ask <= 0 or m.bid > m.ask:
                continue
            leg_ok, _ = self._is_leg_fresh_and_fx_valid(m, now_utc)
            if not leg_ok:
                continue
            canon = strip_quote_base(m.symbol)
            if canon in self.pools.tier_d_blacklist or m.raw_symbol.upper() in DELISTED_AND_CONFLICT_BLACKLIST:
                continue
            futures_by_sym[m.symbol.upper()].append(m)
        return futures_by_sym

    def _scan_four_new_weapons(
        self,
        markets: Sequence[MarketSnapshot],
        *,
        now_utc: datetime,
        now_s: int,
        baseline: Any,
        delisting_context: Any,
        excluded_exchanges: frozenset[str],
        tick_vel_cache: dict[str, float] | None = None,
        open_gate_index: Any = None,
        astro_card_gate_monitor: Any = None,
        spreads_store: OrderedDict[str, deque[tuple[int, float]]] | None = None,
        pregrouped_futures: dict[str, list[MarketSnapshot]] | None = None,
    ) -> list[dict[str, Any]]:
        """直接扫描全量 markets 挖掘 Huice v2.3 四大新武器（同所 UTA / 跨所双 USDC / 0-Fee DEX / 拍前锁息）。"""
        findings: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        # 仅保留新鲜有效、FX 已核验的永续腿
        futures_by_sym = (
            pregrouped_futures
            if pregrouped_futures is not None
            else self._group_fresh_futures_by_sym(
                markets, now_utc=now_utc, excluded_exchanges=excluded_exchanges,
            )
        )

        def _is_delist_hard_blocked(bl: MarketSnapshot, sl: MarketSnapshot) -> bool:
            if delisting_context is not None:
                try:
                    dflag = delisting_context.build_red_flag(
                        bl.symbol,
                        buy_exchange=bl.exchange.lower(),
                        buy_market_type=bl.market_type.value,
                        sell_exchange=sl.exchange.lower(),
                        sell_market_type=sl.market_type.value,
                        buy_raw_symbol=bl.raw_symbol,
                        sell_raw_symbol=sl.raw_symbol,
                        now=now_utc,
                    )
                    if isinstance(dflag, dict) and str(dflag.get("severity") or "").lower() == "hard":
                        return True
                except Exception:  # noqa: BLE001
                    pass
            if open_gate_index is not None or astro_card_gate_monitor is not None:
                blocked, _ = check_cached_route_delist_block(
                    buy_exchange=bl.exchange.lower(),
                    buy_market_type=bl.market_type,
                    buy_raw_symbol=bl.raw_symbol,
                    sell_exchange=sl.exchange.lower(),
                    sell_market_type=sl.market_type,
                    sell_raw_symbol=sl.raw_symbol,
                    symbol=bl.symbol,
                    buy_original_quote_currency=bl.original_quote_currency,
                    sell_original_quote_currency=sl.original_quote_currency,
                    buy_dex=bl.dex,
                    sell_dex=sl.dex,
                    open_gate_index=open_gate_index,
                    astro_card_gate_monitor=astro_card_gate_monitor,
                    now=now_utc,
                )
                if blocked:
                    return True
            return False

        def _emit(item: dict[str, Any]) -> None:
            rk = item["route_key"]
            if rk in seen_keys:
                return
            seen_keys.add(rk)
            findings.append(item)

        for sym, legs in futures_by_sym.items():
            if len(legs) < 2:
                continue
            canon = strip_quote_base(sym)

            # 武器①-A & ①-B：同所 UTA 双稳定币（Binance USDT<->USDC, Bybit USDT<->*PERP）
            by_ex: dict[str, list[MarketSnapshot]] = defaultdict(list)
            for leg in legs:
                by_ex[leg.exchange.lower()].append(leg)

            for ex_name in ("binance", "bybit"):
                ex_legs = by_ex.get(ex_name, [])
                if len(ex_legs) < 2:
                    continue
                usdt_legs = [m for m in ex_legs if _leg_quote(m) == "USDT"]
                usdc_legs = [m for m in ex_legs if _leg_quote(m) == "USDC"]
                if not usdt_legs or not usdc_legs:
                    continue
                m_usdt = usdt_legs[0]
                m_usdc = usdc_legs[0]
                tradfi_ok, uta_tradfi_reason = is_tradfi_symbol_session_open(sym, now_utc)
                uta_offhours = not tradfi_ok
                uta_soft_warnings = (
                    [{
                        "code": "V23_TRADFI_OFFHOURS",
                        "label": "盘外休市",
                        "detail": f"同所 UTA 标的 {sym} 当前处于盘外/休市窗 ({uta_tradfi_reason})",
                    }]
                    if uta_offhours
                    else []
                )
                vols = [v for v in (_safe_float(m_usdt.volume_24h_usdt), _safe_float(m_usdc.volume_24h_usdt)) if v is not None]
                min_vol = min(vols) if vols else 0.0
                max_bbo = max(_leg_bbo_full_bp(m_usdt), _leg_bbo_full_bp(m_usdc))

                # 双方向择优：脉冲轨（MT_USDC_MAKER，维持 20万U 与紧盘 12bp）
                sp_a = midpoint_spread_pct(m_usdt.ask, m_usdc.bid)
                sp_b = midpoint_spread_pct(m_usdc.ask, m_usdt.bid)
                buy_l, sell_l, open_sp = (m_usdt, m_usdc, sp_a) if sp_a >= sp_b else (m_usdc, m_usdt, sp_b)
                close_sp = midpoint_spread_pct(buy_l.bid, sell_l.ask)
                th_bp = 24.0 if ex_name == "binance" else 35.0
                open_bp = open_sp * 100.0
                close_bp = close_sp * 100.0
                if (
                    len(vols) == 2 and min_vol >= 200_000.0
                    and canon not in self.pools.uta_carry_banned_majors
                    and not _is_delist_hard_blocked(buy_l, sell_l)
                    and open_bp >= th_bp
                    and close_bp >= 0.85 * th_bp
                    and abs(open_bp - close_bp) <= 12.0
                    and max_bbo <= 12.0
                ):
                    rk = _route_key_from_legs(buy_l, sell_l)
                    vel_bp = self._track_velocity_1m_bp(
                        rk, open_sp, now_s, tick_vel_cache=tick_vel_cache, spreads_store=spreads_store,
                    )
                    sess_guard = evaluate_session_and_reset_guard(
                        ts_utc=now_utc, buy_exchange=ex_name, sell_exchange=ex_name,
                        min_depth20_u=_estimate_pair_depth_u(buy_l, sell_l), target_notional_u=1500.0,
                        any_leg_settling_this_hour=_is_any_leg_settling_this_hour((buy_l, sell_l), now_utc),
                        is_longtail=(min_vol < 3_000_000.0),
                    )
                    pulse_warnings = list(uta_soft_warnings)
                    pulse_rb = bool(sess_guard.block_open_reason)
                    if pulse_rb:
                        pulse_warnings.append({
                            "code": "V23_RESET_BLACKOUT",
                            "label": "整点防踩踏",
                            "detail": f"当前处于整点结算窗 ({sess_guard.block_open_reason})，建议避开 :58~:01 市价追单",
                        })
                    exec_dec = select_exec_route_v23(
                        buy_ex=ex_name, buy_mkt="perp", buy_quote=_leg_quote(buy_l),
                        sell_ex=ex_name, sell_mkt="perp", sell_quote=_leg_quote(sell_l),
                        slip_buy_bp=_estimate_depth_slip_bp(buy_l), slip_sell_bp=_estimate_depth_slip_bp(sell_l),
                        as_buy_bp=3.0, as_sell_bp=3.0,
                        bbo_half_buy_bp=0.5 * _leg_bbo_full_bp(buy_l), bbo_half_sell_bp=0.5 * _leg_bbo_full_bp(sell_l),
                        vel_1m_spread_bp=vel_bp, mode="MODE1_PULSE", is_same_exchange_carry=False,
                    )
                    if exec_dec.exec_mode != "BLOCK":
                        rt_cost_pct = round(2.0 * exec_dec.est_one_way_cost_bp / 100.0, 4)
                        v_star = round(open_sp * 0.85 - rt_cost_pct, 4)
                        if v_star >= 0.10:
                            preset = _preset_params_for_card("ASTRO_SAME_EXCHANGE_USDC_PULSE_V23")
                            _emit({
                                "engine_version": V23_ENGINE_VERSION,
                                "params_hash": self.params_hash,
                                "route_key": rk,
                                "symbol": sym,
                                "base_canon": canon,
                                "pair_type": "FF",
                                "route": _route_dict_from_legs(buy_l, sell_l),
                                "passed": True,
                                "tier": "S" if open_bp >= th_bp + 18.0 else "J",
                                "sub_track": "SAME_EXCHANGE_USDC_PULSE",
                                "sub_track_badge": SUB_TRACK_BADGES["SAME_EXCHANGE_USDC_PULSE"],
                                "trigger_mode": "MT_USDC_MAKER",
                                "v_star": v_star,
                                "h_star": "15m",
                                "hold_min": 15,
                                "policy_tier": "D1_SCALP_FAST_15M",
                                "policy_label": HORIZON_POLICY_LABELS["D1_SCALP_FAST_15M"],
                                "open_spread_pct": round(open_sp, 4),
                                "close_spread_pct": round(close_sp, 4),
                                "carry_8h_bp": 0.0,
                                "exec_mode": exec_dec.exec_mode,
                                "maker_exchange": exec_dec.maker_exchange,
                                "taker_exchange": exec_dec.taker_exchange,
                                "limit_pricing": exec_dec.limit_pricing,
                                "maker_ttl_sec": exec_dec.maker_ttl_sec,
                                "eff_cost_pct": rt_cost_pct,
                                "min_vol_24h_usdt": round(min_vol, 2) if vols else None,
                                "max_bbo_bp": round(max_bbo, 2),
                                "session": sess_guard.session,
                                "settle_tier": sess_guard.settle_tier,
                                "session_size_mult": sess_guard.size_multiplier,
                                "tradfi_offhours": uta_offhours,
                                "tradfi_session_reason": uta_tradfi_reason if uta_offhours else None,
                                "reset_blackout": pulse_rb,
                                "reset_blackout_reason": sess_guard.block_open_reason,
                                "soft_warnings": pulse_warnings,
                                "reasons": [
                                    f"{ex_name.upper()} 同所 UTA 零强平脉冲（{open_bp:.1f}bp ≥ {th_bp:.0f}bp, G85 通过）",
                                    f"0bp FX + MT_USDC_MAKER（预估往返 {rt_cost_pct*100:.1f}bp）",
                                ],
                                "rejects": [],
                                **_leg_display_metrics(buy_l, sell_l),
                                **preset,
                            })

                # 武器①-B：同所 UTA 真高息吃息轨（严控质量：双腿成交额已知且>=10万U + BBO<=15bp + 8h净息>=15bp + 衰减净值 V*>=0.30%，彻底封杀鸡肋低息单）
                if (
                    canon not in self.pools.uta_carry_banned_majors
                    and len(vols) == 2 and min_vol >= 100_000.0
                    and max_bbo <= 15.0
                    and _leg_has_funding_source(m_usdt)
                    and _leg_has_funding_source(m_usdc)
                ):
                    prof_ab = _project_pair_funding_profile(m_usdt, m_usdc, now_utc)
                    prof_ba = _project_pair_funding_profile(m_usdc, m_usdt, now_utc)
                    if prof_ab["carry_8h_bp"] >= prof_ba["carry_8h_bp"]:
                        cb, cs, carry_8h_bp = m_usdt, m_usdc, prof_ab["carry_8h_bp"]
                    else:
                        cb, cs, carry_8h_bp = m_usdc, m_usdt, prof_ba["carry_8h_bp"]
                    net_hr_bp = carry_8h_bp / 8.0
                    c_open_sp = midpoint_spread_pct(cb.ask, cs.bid)
                    if carry_8h_bp >= 15.0 and (c_open_sp * 100.0) >= -10.0 and not _is_delist_hard_blocked(cb, cs):
                        rt_bp = 9.6 if ex_name == "binance" else 14.0
                        # 24h 衰减留存系数 1.65 (0.75 + 0.55 + 0.35)，负开仓全额扣减、正开仓折半计入，严要求 V* >= 0.30%
                        open_term_bp = (c_open_sp * 100.0 * 0.5) if c_open_sp >= 0.0 else (c_open_sp * 100.0)
                        v_star = round((carry_8h_bp * 1.65 + open_term_bp - rt_bp) / 100.0, 4)
                        if v_star >= 0.30:
                            rk = _route_key_from_legs(cb, cs)
                            sess_guard_c = evaluate_session_and_reset_guard(
                                ts_utc=now_utc, buy_exchange=ex_name, sell_exchange=ex_name,
                                min_depth20_u=_estimate_pair_depth_u(cb, cs), target_notional_u=1500.0,
                                any_leg_settling_this_hour=_is_any_leg_settling_this_hour((cb, cs), now_utc),
                                is_longtail=(min_vol < 3_000_000.0),
                            )
                            carry_rb = bool(sess_guard_c.block_open_reason)
                            carry_warnings = list(uta_soft_warnings)
                            if carry_rb:
                                carry_warnings.append({
                                    "code": "V23_RESET_BLACKOUT",
                                    "label": "整点防踩踏",
                                    "detail": f"当前处于整点结算窗 ({sess_guard_c.block_open_reason})，建议避开 :58~:01 追单",
                                })
                            in_evergreen = canon in (self.pools.uta_carry_evergreen | self.pools.uta_carry_dynamic)
                            pool_note = "常青高息池" if in_evergreen else "动态高息捕获"
                            preset = _preset_params_for_card("ASTRO_SAME_EXCHANGE_USDC_CARRY_V23")
                            uta_tier = "S" if (v_star >= 0.80 and carry_8h_bp >= 45.0) else ("J" if (v_star >= 0.50 and carry_8h_bp >= 25.0) else "O")
                            _emit({
                                "engine_version": V23_ENGINE_VERSION,
                                "params_hash": self.params_hash,
                                "route_key": rk,
                                "symbol": sym,
                                "base_canon": canon,
                                "pair_type": "FF",
                                "route": _route_dict_from_legs(cb, cs),
                                "passed": True,
                                "tier": uta_tier,
                                "sub_track": "SAME_EXCHANGE_USDC_CARRY",
                                "sub_track_badge": SUB_TRACK_BADGES["SAME_EXCHANGE_USDC_CARRY"],
                                "trigger_mode": "MM_UTA",
                                "v_star": v_star,
                                "h_star": "8h",
                                "hold_min": 480,
                                "policy_tier": "D4_CARRY_HOLD_480M",
                                "policy_label": HORIZON_POLICY_LABELS["D4_CARRY_HOLD_480M"],
                                "open_spread_pct": round(c_open_sp, 4),
                                "close_spread_pct": round(midpoint_spread_pct(cb.bid, cs.ask), 4),
                                "carry_8h_bp": carry_8h_bp,
                                "exec_mode": "MM_UTA",
                                "maker_exchange": ex_name,
                                "taker_exchange": None,
                                "limit_pricing": "POST_ONLY_BOTH",
                                "maker_ttl_sec": 180,
                                "eff_cost_pct": round(rt_bp / 100.0, 4),
                                "min_vol_24h_usdt": round(min_vol, 2),
                                "max_bbo_bp": round(max_bbo, 2),
                                "session": sess_guard_c.session,
                                "settle_tier": sess_guard_c.settle_tier,
                                "session_size_mult": sess_guard_c.size_multiplier,
                                "tradfi_offhours": uta_offhours,
                                "tradfi_session_reason": uta_tradfi_reason if uta_offhours else None,
                                "reset_blackout": carry_rb,
                                "reset_blackout_reason": sess_guard_c.block_open_reason,
                                "soft_warnings": carry_warnings,
                                "reasons": [
                                    f"{ex_name.upper()} 同所 UTA {pool_note}（8h 净息 +{carry_8h_bp:.1f}bp / +{net_hr_bp:.2f}bp/h）",
                                    f"MM_UTA 双边 Post-Only 零跨所强平（RT {rt_bp:.1f}bp，衰减净值 V* +{v_star:.2f}%）",
                                ],
                                "rejects": [],
                                **_leg_display_metrics(cb, cs),
                                **preset,
                            })

            # 武器①-C：跨所双 USDC 零 FX（严格双腿 USDC + 流动性 >=20万U + BBO <=45bp + 真实深度评估）
            usdc_cross = [m for m in legs if _leg_quote(m) == "USDC"]
            if len(usdc_cross) >= 2 and canon in self.pools.cross_usdc_evergreen:
                for i in range(len(usdc_cross)):
                    for j in range(i + 1, len(usdc_cross)):
                        a, b = usdc_cross[i], usdc_cross[j]
                        if a.exchange.lower() == b.exchange.lower():
                            continue
                        if not (_leg_quote(a) == "USDC" and _leg_quote(b) == "USDC"):
                            continue
                        sp1 = midpoint_spread_pct(a.ask, b.bid)
                        sp2 = midpoint_spread_pct(b.ask, a.bid)
                        bl, sl, osp = (a, b, sp1) if sp1 >= sp2 else (b, a, sp2)
                        cu_vols = [
                            v
                            for v in (_safe_float(bl.volume_24h_usdt), _safe_float(sl.volume_24h_usdt))
                            if v is not None and v >= 0.0
                        ]
                        if len(cu_vols) < 2:
                            continue
                        cu_min_vol = min(cu_vols)
                        cu_max_bbo = max(_leg_bbo_full_bp(bl), _leg_bbo_full_bp(sl))
                        if cu_min_vol < 200_000.0 or cu_max_bbo > 45.0:
                            continue
                        csp = midpoint_spread_pct(bl.bid, sl.ask)
                        obp = osp * 100.0
                        cbp = csp * 100.0
                        cu_fprof = _project_pair_funding_profile(bl, sl, now_utc)
                        c8_bp = cu_fprof["carry_8h_bp"]
                        pulse_ok = obp >= 30.0 and cbp >= 25.5 and abs(obp - cbp) <= 15.0
                        carry_ok = (not cu_fprof["missing_funding_leg"]) and c8_bp >= 25.0 and obp >= -10.0
                        if not (pulse_ok or carry_ok):
                            continue
                        if _is_delist_hard_blocked(bl, sl):
                            continue
                        rk = _route_key_from_legs(bl, sl)
                        cu_est_depth_u = _estimate_pair_depth_u(bl, sl)
                        sess_guard = evaluate_session_and_reset_guard(
                            ts_utc=now_utc, buy_exchange=bl.exchange, sell_exchange=sl.exchange,
                            min_depth20_u=cu_est_depth_u, target_notional_u=1500.0,
                            any_leg_settling_this_hour=_is_any_leg_settling_this_hour((bl, sl), now_utc, min_to_settle=cu_fprof["min_to_settle"]),
                            is_longtail=(cu_min_vol < 3_000_000.0),
                        )
                        cu_rb = bool(sess_guard.block_open_reason)
                        cu_warnings = (
                            [{
                                "code": "V23_RESET_BLACKOUT",
                                "label": "整点防踩踏",
                                "detail": f"当前处于整点结算窗 ({sess_guard.block_open_reason})，建议避开 :58~:01 市价追单",
                            }]
                            if cu_rb
                            else []
                        )
                        preset = _preset_params_for_card("ASTRO_CROSS_VENUE_DUAL_USDC_ZERO_FX_V23")
                        cu_open_term = osp * 0.85 if osp >= 0.0 else osp
                        v_star = round(max(cu_open_term, (c8_bp / 100.0 * 0.6 + min(0.0, osp))) - 0.12, 4)
                        if v_star < 0.20:
                            continue
                        _emit({
                            "engine_version": V23_ENGINE_VERSION,
                            "params_hash": self.params_hash,
                            "route_key": rk,
                            "symbol": sym,
                            "base_canon": canon,
                            "pair_type": "FF",
                            "route": _route_dict_from_legs(bl, sl),
                            "passed": True,
                            "tier": "S" if (obp >= 50.0 or c8_bp >= 45.0) else "J",
                            "sub_track": "CROSS_USDC_ZERO_FX",
                            "sub_track_badge": SUB_TRACK_BADGES["CROSS_USDC_ZERO_FX"],
                            "trigger_mode": "CROSS_USDC_ZERO_FX",
                            "v_star": v_star,
                            "h_star": "1h" if obp >= 30.0 else "8h",
                            "hold_min": 60 if obp >= 30.0 else 480,
                            "policy_tier": "D2_PULSE_STD_60M" if obp >= 30.0 else "D4_CARRY_HOLD_480M",
                            "policy_label": HORIZON_POLICY_LABELS["D2_PULSE_STD_60M" if obp >= 30.0 else "D4_CARRY_HOLD_480M"],
                            "open_spread_pct": round(osp, 4),
                            "close_spread_pct": round(csp, 4),
                            "carry_8h_bp": c8_bp,
                            "exec_mode": "MT_BUY" if _leg_quote(bl) == "USDC" else "MT_SELL",
                            "maker_exchange": bl.exchange.lower() if _leg_quote(bl) == "USDC" else sl.exchange.lower(),
                            "taker_exchange": sl.exchange.lower() if _leg_quote(bl) == "USDC" else bl.exchange.lower(),
                            "limit_pricing": "POST_ONLY_BBO_0BP",
                            "maker_ttl_sec": 75,
                            "eff_cost_pct": 0.12,
                            "min_vol_24h_usdt": round(cu_min_vol, 2),
                            "max_bbo_bp": round(cu_max_bbo, 2),
                            "session": sess_guard.session,
                            "settle_tier": sess_guard.settle_tier,
                            "session_size_mult": sess_guard.size_multiplier,
                            "reset_blackout": cu_rb,
                            "reset_blackout_reason": sess_guard.block_open_reason,
                            "soft_warnings": cu_warnings,
                            "reasons": [
                                f"跨所双 USDC 零 FX（{bl.exchange}↔{sl.exchange}, 0bp 换汇）",
                                f"当前开仓价差 {obp:+.1f}bp / 8h 净息 {c8_bp:+.1f}bp",
                            ],
                            "rejects": [],
                            **_leg_display_metrics(bl, sl),
                            **preset,
                        })

            # 武器②：Lighter 0-Fee × BN/OKX/Bybit & HL ↔ Lighter 跨 DEX 脉冲
            lighter_legs = by_ex.get("lighter", [])
            if lighter_legs and canon not in self.pools.lighter_wide_banned:
                is_lt_crypto = canon in self.pools.lighter_tight_crypto
                is_lt_tradfi = canon in self.pools.lighter_tight_tradfi
                if is_lt_crypto or is_lt_tradfi:
                    lt = lighter_legs[0]
                    lt_tradfi_ok, lt_tradfi_reason = is_tradfi_symbol_session_open(sym, now_utc)
                    lt_offhours = is_lt_tradfi and not lt_tradfi_ok
                    lt_soft_warnings = (
                        [{
                            "code": "V23_TRADFI_OFFHOURS",
                            "label": "盘外休市",
                            "detail": f"Lighter TradFi 标的 {sym} 当前处于盘外/休市窗 ({lt_tradfi_reason})",
                        }]
                        if lt_offhours
                        else []
                    )
                    if True:
                        peers = [m for m in legs if m.exchange.lower() in {"binance", "okx", "bybit", "hyperliquid"}]
                        for peer in peers:
                            sp1 = midpoint_spread_pct(lt.ask, peer.bid)
                            sp2 = midpoint_spread_pct(peer.ask, lt.bid)
                            bl, sl, osp = (lt, peer, sp1) if sp1 >= sp2 else (peer, lt, sp2)
                            dex_vols = [
                                v
                                for v in (_safe_float(bl.volume_24h_usdt), _safe_float(sl.volume_24h_usdt))
                                if v is not None and v >= 0.0
                            ]
                            if len(dex_vols) < 2 or min(dex_vols) < 200_000.0:
                                continue
                            if _is_delist_hard_blocked(bl, sl):
                                continue
                            csp = midpoint_spread_pct(bl.bid, sl.ask)
                            rk = _route_key_from_legs(bl, sl)
                            vel_bp = self._track_velocity_1m_bp(
                                rk, osp, now_s, tick_vel_cache=tick_vel_cache, spreads_store=spreads_store,
                            )
                            max_bbo = max(_leg_bbo_full_bp(bl), _leg_bbo_full_bp(sl))
                            est_d20 = _estimate_pair_depth_u(bl, sl)
                            p50_pct, _ = self._baseline_p50(
                                baseline, pair_type="FF", symbol=sym,
                                buy_ex=bl.exchange, buy_mt="future", sell_ex=sl.exchange, sell_mt="future",
                                open_spread_pct=osp, now_s=now_s,
                            )
                            exec_dec = select_exec_route_v23(
                                buy_ex=bl.exchange, buy_mkt="perp", buy_quote=_leg_quote(bl),
                                sell_ex=sl.exchange, sell_mkt="perp", sell_quote=_leg_quote(sl),
                                slip_buy_bp=_estimate_depth_slip_bp(bl), slip_sell_bp=_estimate_depth_slip_bp(sl),
                                as_buy_bp=4.0, as_sell_bp=4.0,
                                bbo_half_buy_bp=0.5 * _leg_bbo_full_bp(bl), bbo_half_sell_bp=0.5 * _leg_bbo_full_bp(sl),
                                vel_1m_spread_bp=vel_bp, mode="MODE1_PULSE",
                            )
                            if exec_dec.exec_mode == "BLOCK":
                                continue
                            f_rt_bp = 2.0 * exec_dec.est_one_way_cost_bp
                            gate_ok, _gate_reason = evaluate_dex_zero_fee_pulse_gate(
                                asset=canon,
                                max_bbo_full_bp=max_bbo,
                                min_depth20_u=est_d20,
                                s_sync_close_bp=csp * 100.0,
                                s_sync_open_bp=osp * 100.0,
                                f_rt_eff_bp=f_rt_bp,
                                abs_p50_24h_bp=abs(p50_pct) * 100.0,
                                th_bp=25.0,
                            )
                            if not gate_ok:
                                continue
                            sess_guard = evaluate_session_and_reset_guard(
                                ts_utc=now_utc, buy_exchange=bl.exchange, sell_exchange=sl.exchange,
                                min_depth20_u=est_d20, target_notional_u=1500.0,
                                any_leg_settling_this_hour=_is_any_leg_settling_this_hour((bl, sl), now_utc),
                            )
                            dex_rb = bool(sess_guard.block_open_reason)
                            dex_warnings = list(lt_soft_warnings)
                            if dex_rb:
                                dex_warnings.append({
                                    "code": "V23_RESET_BLACKOUT",
                                    "label": "整点防踩踏",
                                    "detail": f"当前处于整点结算窗 ({sess_guard.block_open_reason})，建议避开 :58~:01 市价追单",
                                })
                            is_hl_lt = {bl.exchange.lower(), sl.exchange.lower()} == {"hyperliquid", "lighter"}
                            preset_id = "ASTRO_HL_LIGHTER_CROSS_DEX_25BP_V23" if is_hl_lt else "ASTRO_LIGHTER_ZERO_FEE_25BP_V23"
                            preset = _preset_params_for_card(preset_id)
                            v_star = round((osp * 100.0 * 0.85 - f_rt_bp) / 100.0, 4)
                            if v_star < 0.15:
                                continue
                            _emit({
                                "engine_version": V23_ENGINE_VERSION,
                                "params_hash": self.params_hash,
                                "route_key": rk,
                                "symbol": sym,
                                "base_canon": canon,
                                "pair_type": "FF",
                                "route": _route_dict_from_legs(bl, sl),
                                "passed": True,
                                "tier": "S" if osp * 100.0 >= 45.0 else "J",
                                "sub_track": "DEX_ZERO_FEE_PULSE",
                                "sub_track_badge": SUB_TRACK_BADGES["DEX_ZERO_FEE_PULSE"],
                                "trigger_mode": "HL_LIGHTER_CROSS_DEX" if is_hl_lt else "LIGHTER_ZERO_FEE_25BP",
                                "v_star": v_star,
                                "h_star": "15m",
                                "hold_min": 15,
                                "policy_tier": "D1_SCALP_FAST_15M",
                                "policy_label": HORIZON_POLICY_LABELS["D1_SCALP_FAST_15M"],
                                "open_spread_pct": round(osp, 4),
                                "close_spread_pct": round(csp, 4),
                                "carry_8h_bp": 0.0,
                                "exec_mode": exec_dec.exec_mode,
                                "maker_exchange": exec_dec.maker_exchange,
                                "taker_exchange": exec_dec.taker_exchange,
                                "limit_pricing": exec_dec.limit_pricing,
                                "maker_ttl_sec": exec_dec.maker_ttl_sec,
                                "eff_cost_pct": round(f_rt_bp / 100.0, 4),
                                "min_vol_24h_usdt": round(min(filter(None, (_safe_float(bl.volume_24h_usdt), _safe_float(sl.volume_24h_usdt))), default=0.0), 2),
                                "max_bbo_bp": round(max_bbo, 2),
                                "session": sess_guard.session,
                                "settle_tier": sess_guard.settle_tier,
                                "session_size_mult": sess_guard.size_multiplier,
                                "tradfi_offhours": lt_offhours,
                                "tradfi_session_reason": lt_tradfi_reason if lt_offhours else None,
                                "reset_blackout": dex_rb,
                                "reset_blackout_reason": sess_guard.block_open_reason,
                                "soft_warnings": dex_warnings,
                                "reasons": [
                                    f"Lighter 0-Fee 反转路由（{exec_dec.exec_mode}，Maker={exec_dec.maker_exchange or 'TT'}）",
                                    f"紧盘 BBO={max_bbo:.1f}bp ≤ 6bp，开/平 {osp*100:.1f}/{csp*100:.1f}bp 通过 G85",
                                ],
                                "rejects": [],
                                **_leg_display_metrics(bl, sl),
                                **preset,
                            })

            # 武器③：[T-45m, T-15m] 拍前锁息（UNPRICED_LOCKED_TWAP，7 条件 + 3 护栏）
            is_tradfi_sym = (
                canon in self.pools.tradfi_us_symbols
                or canon in self.pools.krx_symbols
                or canon in self.pools.tse_symbols
            )
            if not is_tradfi_sym:
                native_legs = [m for m in legs if m.exchange.lower() in NATIVE_MARK_INDEX_VENUES]
                for dom in native_legs:
                    dom_iv = int(dom.funding_interval_hours or 0)
                    if dom_iv not in (1, 4):
                        continue
                    mts = _minutes_to_next_settle(dom, now_utc)
                    if mts is None:
                        continue
                    if (dom_iv == 1 and not (12.0 <= mts <= 15.0)) or (dom_iv == 4 and not (25.0 <= mts <= 45.0)):
                        continue
                    dom_prem = _safe_float(dom.premium_index_pct)
                    if dom_prem is None and dom.mark_price and dom.index_price and dom.index_price > 0:
                        dom_prem = (dom.mark_price - dom.index_price) / dom.index_price * 100.0
                    if dom_prem is None:
                        continue
                    dom_pred_bp = estimate_locked_period_funding_bp(
                        exchange=dom.exchange,
                        interval_hours=dom_iv,
                        twap_premium_bp=dom_prem * 100.0,
                        cap_bp=(dom.funding_cap_pct * 100.0) if dom.funding_cap_pct is not None else None,
                        floor_bp=(dom.funding_floor_pct * 100.0) if dom.funding_floor_pct is not None else None,
                    )
                    if abs(dom_pred_bp) < 40.0:
                        continue
                    for opp_leg in legs:
                        if opp_leg.exchange.lower() == dom.exchange.lower():
                            continue
                        opp_iv = int(opp_leg.funding_interval_hours or 8)
                        opp_prem = _safe_float(opp_leg.premium_index_pct)
                        if opp_prem is None and opp_leg.mark_price and opp_leg.index_price and opp_leg.index_price > 0:
                            opp_prem = (opp_leg.mark_price - opp_leg.index_price) / opp_leg.index_price * 100.0
                        opp_rep = _safe_float(opp_leg.funding_rate_pct)
                        if opp_prem is None and opp_rep is None and opp_iv <= dom_iv:
                            continue
                        opp_pred_bp = (
                            estimate_locked_period_funding_bp(
                                exchange=opp_leg.exchange,
                                interval_hours=opp_iv,
                                twap_premium_bp=opp_prem * 100.0,
                            )
                            if opp_prem is not None
                            else ((opp_rep or 0.0) * 100.0)
                        )
                        # 正息卖 dom 买 opp；负息买 dom 卖 opp
                        if dom_pred_bp > 0:
                            bl, sl = opp_leg, dom
                            net_pred_bp = dom_pred_bp - (opp_pred_bp if opp_iv <= dom_iv else 0.0)
                        else:
                            bl, sl = dom, opp_leg
                            net_pred_bp = abs(dom_pred_bp) - (abs(opp_pred_bp) if (opp_pred_bp < 0 and opp_iv <= dom_iv) else 0.0)
                        osp = midpoint_spread_pct(bl.ask, sl.bid)
                        csp = midpoint_spread_pct(bl.bid, sl.ask)
                        twap_vols = [
                            v
                            for v in (_safe_float(bl.volume_24h_usdt), _safe_float(sl.volume_24h_usdt))
                            if v is not None and v >= 0.0
                        ]
                        if len(twap_vols) < 2:
                            continue
                        min_vol = min(twap_vols)
                        twap_max_bbo = max(_leg_bbo_full_bp(bl), _leg_bbo_full_bp(sl))
                        if min_vol < 200_000.0 or twap_max_bbo > 45.0:
                            continue
                        f_rt_bp = 2.0 * (
                            _leg_fee_bp(bl.exchange, MarketType.FUTURE, _leg_quote(bl))[1]
                            + _leg_fee_bp(sl.exchange, MarketType.FUTURE, _leg_quote(sl))[0]
                            + _estimate_depth_slip_bp(sl)
                            + 1.5
                        )
                        dec = evaluate_unpriced_locked_twap(
                            market_pair_type="FF",
                            is_pure_crypto=True,
                            min_vol_24h_usdt=min_vol,
                            dom_interval_hours=dom_iv,
                            minutes_to_settle=mts,
                            net_fr_pred_bp=net_pred_bp,
                            s_now_bp=osp * 100.0,
                            lindy_streak_k=3,
                            exec_mode="MT",
                            bar_ms=300_000,
                            dom_exchange=dom.exchange,
                            dom_native_mark_index_ok=True,
                            opp_interval_hours=opp_iv,
                            f_rt_eff_bp=f_rt_bp,
                        )
                        if not dec.allowed or _is_delist_hard_blocked(bl, sl):
                            continue
                        rk = _route_key_from_legs(bl, sl)
                        preset = _preset_params_for_card("ASTRO_UNPRICED_LOCKED_TWAP_V23")
                        first_beat_bp = (osp * 100.0 + net_pred_bp) - f_rt_bp
                        _emit({
                            "engine_version": V23_ENGINE_VERSION,
                            "params_hash": self.params_hash,
                            "route_key": rk,
                            "symbol": sym,
                            "base_canon": canon,
                            "pair_type": "FF",
                            "route": _route_dict_from_legs(bl, sl),
                            "passed": True,
                            "tier": "S" if first_beat_bp >= 55.0 else "J",
                            "sub_track": "UNPRICED_LOCKED_TWAP",
                            "sub_track_badge": SUB_TRACK_BADGES["UNPRICED_LOCKED_TWAP"],
                            "trigger_mode": f"LOCKED_TWAP_{dom_iv}H",
                            "v_star": round(first_beat_bp / 100.0, 4),
                            "h_star": f"{dom_iv}h",
                            "hold_min": dom_iv * 60,
                            "policy_tier": "D3_SLOW_REVERT_240M" if dom_iv == 4 else "D2_PULSE_STD_60M",
                            "policy_label": HORIZON_POLICY_LABELS["D3_SLOW_REVERT_240M" if dom_iv == 4 else "D2_PULSE_STD_60M"],
                            "open_spread_pct": round(osp, 4),
                            "close_spread_pct": round(csp, 4),
                            "carry_8h_bp": round(net_pred_bp * (8.0 / dom_iv), 2),
                            "exec_mode": dec.required_exec_mode,
                            "maker_exchange": bl.exchange.lower(),
                            "taker_exchange": sl.exchange.lower(),
                            "limit_pricing": "POST_ONLY_BBO_0BP",
                            "maker_ttl_sec": 75,
                            "eff_cost_pct": round(f_rt_bp / 100.0, 4),
                            "aftershock_guard_anchor": dec.aftershock_guard_anchor,
                            "minutes_to_settle": mts,
                            "min_vol_24h_usdt": round(min_vol, 2),
                            "max_bbo_bp": round(max(_leg_bbo_full_bp(bl), _leg_bbo_full_bp(sl)), 2),
                            "session": "PRE_SETTLE",
                            "settle_tier": "4H_MID" if dom_iv == 4 else "1H_MINOR",
                            "session_size_mult": 1.0,
                            "reasons": [
                                f"T-{mts:.0f}m 拍前锁息 7 条件全过（主导 {dom.exchange} {dom_iv}h, 预测净息 {net_pred_bp:+.1f}bp, 首拍边际 +{first_beat_bp:.1f}bp）",
                                f"余震保护锚：{dec.aftershock_guard_anchor}",
                            ],
                            "rejects": [],
                            **_leg_display_metrics(bl, sl),
                            **preset,
                        })

        findings.sort(key=lambda item: (0 if item.get("tier") == "S" else 1, -float(item.get("v_star") or 0.0)))
        return findings

    def _to_active_signal_dict(self, item: dict[str, Any], *, now_ms: int) -> dict[str, Any]:
        """将 Huice v2.3 候选转成兼容前端 Triage 队列的信号结构（用于 active 模式或影子点击研判）。"""
        rk = item["route_key"]
        route = item["route"]
        soft_warnings = list(item.get("soft_warnings") or [])
        defects = [
            {
                "code": str(w.get("code") or "V23_WARN"),
                "severity": "minor",
                "label": str(w.get("label") or w.get("code") or "提示"),
                "detail": str(w.get("detail") or ""),
            }
            for w in soft_warnings
            if isinstance(w, dict)
        ]
        return {
            "signal_id": f"v23:{rk}",
            "signal_key": rk,
            "route_key": rk,
            "engine_version": V23_ENGINE_VERSION,
            "params_hash": self.params_hash,
            "sub_track": item["sub_track"],
            "sub_track_badge": item["sub_track_badge"],
            "strategy_type": "FUNDING_CARRY" if item["sub_track"] in {"SAME_EXCHANGE_USDC_CARRY", "UNPRICED_LOCKED_TWAP"} else "SPREAD_REVERSION",
            "queue_tier": item["tier"],
            "tier": item["tier"],
            "symbol": item["symbol"],
            "pair_type": item["pair_type"],
            "route": route,
            "v_star": item["v_star"],
            "score": round(max(10.0, min(99.0, 50.0 + float(item["v_star"]) * 35.0)), 1),
            "status": "ACTIVE",
            "red_flags": [],
            "defects": defects,
            "metrics": {
                "engine_version": V23_ENGINE_VERSION,
                "params_hash": self.params_hash,
                "sub_track": item["sub_track"],
                "sub_track_badge": item["sub_track_badge"],
                "trigger_mode": item["trigger_mode"],
                "queue_tier": item["tier"],
                "v_star": item["v_star"],
                "h_star": item["h_star"],
                "hold_min": item["hold_min"],
                "policy_tier": item["policy_tier"],
                "open_spread_pct": item["open_spread_pct"],
                "close_spread_pct": item["close_spread_pct"],
                "exec_mode": item["exec_mode"],
                "maker_exchange": item.get("maker_exchange"),
                "leverage_int": item["leverage_int"],
                "tranche_weights": item["tranche_weights"],
                "preset_card_id": item["preset_card_id"],
                "volume_24h_usdt": item.get("min_vol_24h_usdt"),
                "buy_premium_pct": item.get("buy_premium_pct"),
                "sell_premium_pct": item.get("sell_premium_pct"),
                "premium_diff_pct": item.get("premium_diff_pct"),
                "buy_funding_rate_pct": item.get("buy_funding_rate_pct"),
                "buy_funding_interval_hours": item.get("buy_funding_interval_hours"),
                "buy_funding_cap_pct": item.get("buy_funding_cap_pct"),
                "buy_funding_floor_pct": item.get("buy_funding_floor_pct"),
                "sell_funding_rate_pct": item.get("sell_funding_rate_pct"),
                "sell_funding_interval_hours": item.get("sell_funding_interval_hours"),
                "sell_funding_cap_pct": item.get("sell_funding_cap_pct"),
                "sell_funding_floor_pct": item.get("sell_funding_floor_pct"),
                "funding_diff_pct": item.get("funding_diff_pct"),
                "tradfi_offhours": bool(item.get("tradfi_offhours")),
                "reset_blackout": bool(item.get("reset_blackout")),
                "soft_warnings": soft_warnings,
            },
            "created_at_ms": now_ms,
            "updated_at_ms": now_ms,
            "expires_at_ms": now_ms + 300_000,
        }

    def _resolve_market_lookup(
        self,
        markets: Sequence[MarketSnapshot],
        market_lookup: V23MarketLookupBundle | None,
    ) -> V23MarketLookupBundle:
        if market_lookup is not None:
            return market_lookup
        return build_v23_market_lookup_bundle(list(markets))

    def _filter_weapon_hits(
        self,
        raw_weapon_hits: Sequence[dict[str, Any]],
        *,
        exact_index: Mapping[tuple[str, str, str, str], MarketSnapshot],
        raw_index: Mapping[tuple[str, str, str], MarketSnapshot],
        sym_index: Mapping[tuple[str, str, str], MarketSnapshot],
        risk_settings: Any | None,
        dividend_context: Any,
        now_utc: datetime,
    ) -> list[dict[str, Any]]:
        weapon_hits: list[dict[str, Any]] = []
        for hit in raw_weapon_hits:
            rt = hit.get("route") or {}
            if self._is_route_muted(
                str(hit.get("symbol") or ""),
                rt,
                risk_settings=risk_settings,
                now=now_utc,
            ):
                continue
            b_leg_w = self._lookup_leg_from_index(
                exact_index, raw_index, sym_index,
                symbol=str(hit.get("symbol") or ""),
                exchange=str(rt.get("buy_exchange") or ""),
                market_type=str(rt.get("buy_market_type") or "future"),
                raw_symbol=rt.get("buy_raw_symbol"),
                hl_dex=rt.get("buy_hl_dex"),
            )
            s_leg_w = self._lookup_leg_from_index(
                exact_index, raw_index, sym_index,
                symbol=str(hit.get("symbol") or ""),
                exchange=str(rt.get("sell_exchange") or ""),
                market_type=str(rt.get("sell_market_type") or "future"),
                raw_symbol=rt.get("sell_raw_symbol"),
                hl_dex=rt.get("sell_hl_dex"),
            )
            if (
                b_leg_w is not None
                and s_leg_w is not None
                and is_price_scale_anomaly(b_leg_w.bid, b_leg_w.ask, s_leg_w.bid, s_leg_w.ask)[0]
            ):
                continue
            if dividend_context is not None:
                try:
                    w_div = dividend_context.evaluate_route(
                        str(hit.get("symbol") or ""),
                        buy_exchange=str(rt.get("buy_exchange") or ""),
                        buy_market_type=str(rt.get("buy_market_type") or "future"),
                        buy_raw_symbol=rt.get("buy_raw_symbol"),
                        buy_hl_dex=rt.get("buy_hl_dex"),
                        sell_exchange=str(rt.get("sell_exchange") or ""),
                        sell_market_type=str(rt.get("sell_market_type") or "future"),
                        sell_raw_symbol=rt.get("sell_raw_symbol"),
                        sell_hl_dex=rt.get("sell_hl_dex"),
                        buy_premium_pct=_safe_float(hit.get("buy_premium_pct")),
                        sell_premium_pct=_safe_float(hit.get("sell_premium_pct")),
                        buy_funding_rate_pct=_safe_float(hit.get("buy_funding_rate_pct")),
                        sell_funding_rate_pct=_safe_float(hit.get("sell_funding_rate_pct")),
                        buy_funding_interval_hours=hit.get("buy_funding_interval_hours"),
                        sell_funding_interval_hours=hit.get("sell_funding_interval_hours"),
                        open_spread_pct=_safe_float(hit.get("open_spread_pct")),
                        ref_price=(
                            _safe_float(s_leg_w.index_price) if s_leg_w is not None else None
                        ) or (
                            _safe_float(b_leg_w.index_price) if b_leg_w is not None else None
                        ),
                        now=now_utc,
                    )
                    if w_div.triggered:
                        continue
                except Exception:  # noqa: BLE001
                    pass
            weapon_hits.append(hit)
        return weapon_hits

    def _assemble_tick_outputs(
        self,
        *,
        now_ms: int,
        next_tick_count: int,
        global_sess: Any,
        legacy_actionable_len: int,
        legacy_watch_len: int,
        markets_len: int,
        opps_len: int,
        counts: tuple[int, int, int],
        legacy_only_blocked: list[dict[str, Any]],
        both_matched: list[dict[str, Any]],
        v23_candidates: list[dict[str, Any]],
        legacy_route_keys: set[str],
        reject_code_counts: dict[str, int],
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        bybit_perp_count, binance_usdc_count, lighter_count = counts
        all_v23_passed_by_rk: dict[str, dict[str, Any]] = {}
        for bm in both_matched:
            all_v23_passed_by_rk[bm["route_key"]] = bm["v23"]
        for cand in v23_candidates:
            all_v23_passed_by_rk.setdefault(cand["route_key"], cand)

        v23_only_added: list[dict[str, Any]] = []
        for cand in v23_candidates:
            rk = cand["route_key"]
            if rk in legacy_route_keys:
                continue
            v23_only_added.append({
                "comparison_type": "v23_only_added",
                "shadow_badge": "[v2.3 影子新增]",
                "route_key": rk,
                "symbol": cand["symbol"],
                "pair_type": cand["pair_type"],
                "route": cand["route"],
                "v23": cand,
            })

        legacy_only_blocked.sort(
            key=lambda x: (0 if x["legacy"]["legacy_queue"] == "actionable" else 1, -float(x["legacy"].get("open_spread_pct") or 0.0))
        )
        _tier_rank = {"S": 0, "J": 1, "O": 2}
        both_matched.sort(
            key=lambda x: (_tier_rank.get(str(x["v23"].get("tier") or ""), 3), -float(x["v23"].get("v_star") or 0.0))
        )
        v23_only_added.sort(
            key=lambda x: (
                0 if x["v23"]["sub_track"] in {
                    "SAME_EXCHANGE_USDC_PULSE", "SAME_EXCHANGE_USDC_CARRY",
                    "CROSS_USDC_ZERO_FX", "DEX_ZERO_FEE_PULSE", "UNPRICED_LOCKED_TWAP",
                } else 1,
                _tier_rank.get(str(x["v23"].get("tier") or ""), 3),
                -float(x["v23"].get("v_star") or 0.0),
            )
        )

        by_sub_track: dict[str, int] = defaultdict(int)
        for item in all_v23_passed_by_rk.values():
            by_sub_track[str(item.get("sub_track") or "MODE1_PULSE")] += 1

        all_v23_sorted = sorted(
            all_v23_passed_by_rk.values(),
            key=lambda x: (_tier_rank.get(str(x.get("tier") or ""), 3), -float(x.get("v_star") or 0.0)),
        )
        staging_signals = [
            self._to_active_signal_dict(item, now_ms=now_ms)
            for item in all_v23_sorted[:MAX_ACTIVE_SIGNALS]
        ]
        summary = {
            "mode": self.mode,
            "legacy_engine_version": LEGACY_ENGINE_VERSION,
            "legacy_params_hash": LEGACY_PARAMS_HASH,
            "v23_engine_version": V23_ENGINE_VERSION,
            "v23_params_hash": self.params_hash,
            "frozen_policy_sha256": FROZEN_HORIZON_POLICY_SHA256,
            "lpp_takeover_window_hours": LPP_TAKEOVER_WINDOW_HOURS,
            "evaluated_at_ms": now_ms,
            "tick_count": next_tick_count,
            "session": global_sess.session,
            "settle_tier": global_sess.settle_tier,
            "blackout_active": bool(global_sess.block_open_reason),
            "blackout_reason": global_sess.block_open_reason,
            "legacy_actionable_count": legacy_actionable_len,
            "legacy_watch_count": legacy_watch_len,
            "v23_total_count": len(all_v23_passed_by_rk),
            "legacy_only_blocked_count": len(legacy_only_blocked),
            "both_matched_count": len(both_matched),
            "v23_only_added_count": len(v23_only_added),
            "by_sub_track": dict(by_sub_track),
            "by_reject_code": dict(reject_code_counts),
            "markets_seen": markets_len,
            "opps_seen": opps_len,
            "bybit_perp_count": bybit_perp_count,
            "binance_usdc_count": binance_usdc_count,
            "lighter_count": lighter_count,
        }
        history_entry = {
            "ts_ms": now_ms,
            "legacy_actionable": legacy_actionable_len,
            "v23_total": len(all_v23_passed_by_rk),
            "blocked": len(legacy_only_blocked),
            "matched": len(both_matched),
            "added": len(v23_only_added),
        }
        comparison = {
            "enabled": True,
            "mode": self.mode,
            "summary": summary,
            "legacy_only_blocked": legacy_only_blocked[:MAX_BLOCKED_ROWS],
            "both_matched": both_matched[:MAX_MATCHED_ROWS],
            "v23_only_added": v23_only_added[:MAX_ADDED_ROWS],
        }
        return comparison, staging_signals, history_entry

    def _build_legacy_missing_leg_blocked(
        self,
        *,
        buy_leg: MarketSnapshot | None,
        sell_leg: MarketSnapshot | None,
        b_mt: str,
        s_mt: str,
        sig_metrics: dict[str, Any],
    ) -> dict[str, Any]:
        b_spot = b_mt == "spot"
        s_spot = s_mt == "spot"
        bf = _single_leg_display_fields(buy_leg) if buy_leg is not None else None
        sf = _single_leg_display_fields(sell_leg) if sell_leg is not None else None
        same_src = (bf is None and sf is None)
        b_prem = bf["premium_pct"] if bf is not None else (None if b_spot else _safe_float(sig_metrics.get("buy_premium_pct")))
        s_prem = sf["premium_pct"] if sf is not None else (None if s_spot else _safe_float(sig_metrics.get("sell_premium_pct")))
        b_fr = bf["funding_rate_pct"] if bf is not None else (None if b_spot else _safe_float(sig_metrics.get("buy_funding_rate_pct")))
        s_fr = sf["funding_rate_pct"] if sf is not None else (None if s_spot else _safe_float(sig_metrics.get("sell_funding_rate_pct")))
        b_iv = bf["funding_interval_hours"] if bf is not None else (None if b_spot else _normalize_interval_hours(sig_metrics.get("buy_funding_interval_hours")))
        s_iv = sf["funding_interval_hours"] if sf is not None else (None if s_spot else _normalize_interval_hours(sig_metrics.get("sell_funding_interval_hours")))
        b_cap = bf["funding_cap_pct"] if bf is not None else (None if b_spot else _safe_float(sig_metrics.get("buy_funding_cap_pct")))
        b_floor = bf["funding_floor_pct"] if bf is not None else (None if b_spot else _safe_float(sig_metrics.get("buy_funding_floor_pct")))
        s_cap = sf["funding_cap_pct"] if sf is not None else (None if s_spot else _safe_float(sig_metrics.get("sell_funding_cap_pct")))
        s_floor = sf["funding_floor_pct"] if sf is not None else (None if s_spot else _safe_float(sig_metrics.get("sell_funding_floor_pct")))
        prem_diff = (
            _safe_float(sig_metrics.get("premium_diff_pct"))
            if same_src and not b_spot and not s_spot
            else None
        )
        funding_diff = (
            _safe_float(sig_metrics.get("funding_diff_pct"))
            if same_src
            else None
        )
        return {
            "engine_version": V23_ENGINE_VERSION,
            "params_hash": self.params_hash,
            "passed": False,
            "tier": "BLOCKED",
            "v_star": None,
            "open_spread_pct": _safe_float(sig_metrics.get("open_spread_pct")),
            "close_spread_pct": _safe_float(sig_metrics.get("close_spread_pct")),
            "min_vol_24h_usdt": _safe_float(sig_metrics.get("min_volume_24h_usdt") or sig_metrics.get("volume_24h_usdt")),
            "buy_premium_pct": round(b_prem, 4) if b_prem is not None else None,
            "sell_premium_pct": round(s_prem, 4) if s_prem is not None else None,
            "premium_diff_pct": round(prem_diff, 4) if prem_diff is not None else None,
            "buy_funding_rate_pct": round(b_fr, 4) if b_fr is not None else None,
            "buy_funding_interval_hours": b_iv,
            "buy_funding_cap_pct": round(b_cap, 4) if b_cap is not None else None,
            "buy_funding_floor_pct": round(b_floor, 4) if b_floor is not None else None,
            "sell_funding_rate_pct": round(s_fr, 4) if s_fr is not None else None,
            "sell_funding_interval_hours": s_iv,
            "sell_funding_cap_pct": round(s_cap, 4) if s_cap is not None else None,
            "sell_funding_floor_pct": round(s_floor, 4) if s_floor is not None else None,
            "funding_diff_pct": round(funding_diff, 4) if funding_diff is not None else None,
            "rejects": [{
                "code": "V23_STALE_OR_MISSING",
                "label": REJECT_LABELS["V23_STALE_OR_MISSING"],
                "detail": "当前实时行情池缺少该信号的一侧或双侧快照",
            }],
        }

    def evaluate_tick(
        self,
        *,
        opportunities: Sequence[Opportunity],
        markets: Sequence[MarketSnapshot],
        legacy_actionable: Sequence[dict[str, Any]],
        legacy_watch: Sequence[dict[str, Any]],
        baseline: Any = None,
        delisting_context: Any = None,
        dividend_context: Any = None,
        interval_transition_tracker: Any = None,
        excluded_exchanges: Sequence[str] = (),
        risk_settings: Any | None = None,
        open_gate_index: Any = None,
        astro_card_gate_monitor: Any = None,
        now: datetime | None = None,
        market_lookup: V23MarketLookupBundle | None = None,
    ) -> dict[str, Any]:
        """对同一拍快照执行 Huice v2.3 全量影子/接管评估，生成三类可视化实时对照。"""
        now_utc = (now or datetime.now(UTC))
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        else:
            now_utc = now_utc.astimezone(UTC)
        now_ms = int(now_utc.timestamp() * 1000)
        now_s = int(now_utc.timestamp())

        if self.mode == "off":
            self._latest_comparison = self._empty_comparison(now_ms=now_ms)
            self._latest_v23_signals = []
            return self._latest_comparison

        self._tick_count += 1
        excl = frozenset(str(e).strip().lower() for e in excluded_exchanges if str(e).strip())
        exact_index, raw_index, sym_index, counts = self._resolve_market_lookup(markets, market_lookup)

        global_sess = evaluate_session_and_reset_guard(
            ts_utc=now_utc,
            buy_exchange="binance",
            sell_exchange="bybit",
            min_depth20_u=50_000.0,
            target_notional_u=1500.0,
            any_leg_settling_this_hour=True,
        )

        tick_vel_cache: dict[str, float] = {}
        tick_leg_proj_cache: dict[tuple[int, str, float], Any] = {}
        raw_weapon_hits = self._scan_four_new_weapons(
            markets,
            now_utc=now_utc,
            now_s=now_s,
            baseline=baseline,
            delisting_context=delisting_context,
            excluded_exchanges=excl,
            tick_vel_cache=tick_vel_cache,
            open_gate_index=open_gate_index,
            astro_card_gate_monitor=astro_card_gate_monitor,
        )
        weapon_hits = self._filter_weapon_hits(
            raw_weapon_hits,
            exact_index=exact_index,
            raw_index=raw_index,
            sym_index=sym_index,
            risk_settings=risk_settings,
            dividend_context=dividend_context,
            now_utc=now_utc,
        )
        weapon_by_rk: dict[str, dict[str, Any]] = {}
        evaluated_this_tick: dict[str, dict[str, Any]] = {}
        for hit in weapon_hits:
            rk = hit["route_key"]
            weapon_by_rk[rk] = hit
            evaluated_this_tick[rk] = hit
            self._put_eval_cache(rk, hit)

        legacy_only_blocked: list[dict[str, Any]] = []
        both_matched: list[dict[str, Any]] = []
        legacy_route_keys: set[str] = set()
        reject_code_counts: dict[str, int] = defaultdict(int)

        legacy_inputs: list[tuple[str, dict[str, Any]]] = [
            *[("actionable", s) for s in legacy_actionable],
            *[("watch", s) for s in legacy_watch],
        ]
        seen_legacy_rk: set[str] = set()
        for legacy_queue, sig in legacy_inputs:
            route = sig.get("route") if isinstance(sig.get("route"), dict) else {}
            sym = str(route.get("symbol") or sig.get("symbol") or "").strip().upper()
            b_ex = str(route.get("buy_exchange") or "").strip().lower()
            s_ex = str(route.get("sell_exchange") or "").strip().lower()
            b_mt = str(route.get("buy_market_type") or "future").strip().lower()
            s_mt = str(route.get("sell_market_type") or "future").strip().lower()
            if not (sym and b_ex and s_ex):
                continue
            if self._is_route_muted(
                sym,
                {**route, "symbol": sym},
                risk_settings=risk_settings,
                now=now_utc,
            ):
                continue
            rk = canonical_triage_route_key(
                symbol=sym,
                buy_exchange=b_ex,
                buy_market_type=b_mt,
                buy_raw_symbol=route.get("buy_raw_symbol"),
                buy_hl_dex=route.get("buy_hl_dex"),
                sell_exchange=s_ex,
                sell_market_type=s_mt,
                sell_raw_symbol=route.get("sell_raw_symbol"),
                sell_hl_dex=route.get("sell_hl_dex"),
            )
            if rk in seen_legacy_rk:
                continue
            seen_legacy_rk.add(rk)
            if legacy_queue == "actionable":
                legacy_route_keys.add(rk)

            buy_leg = self._lookup_leg_from_index(
                exact_index, raw_index, sym_index,
                symbol=sym, exchange=b_ex, market_type=b_mt,
                raw_symbol=route.get("buy_raw_symbol"), hl_dex=route.get("buy_hl_dex"),
            )
            sell_leg = self._lookup_leg_from_index(
                exact_index, raw_index, sym_index,
                symbol=sym, exchange=s_ex, market_type=s_mt,
                raw_symbol=route.get("sell_raw_symbol"), hl_dex=route.get("sell_hl_dex"),
            )

            sig_metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
            legacy_summary = {
                "engine_version": LEGACY_ENGINE_VERSION,
                "params_hash": LEGACY_PARAMS_HASH,
                "signal_id": sig.get("signal_id"),
                "legacy_queue": legacy_queue,
                "tier": str(sig.get("queue_tier") or sig_metrics.get("queue_tier") or sig.get("tier") or ("ACTION" if legacy_queue == "actionable" else "WATCH")),
                "strategy_type": str(sig.get("strategy_type") or "SPREAD_REVERSION"),
                "trigger_mode": str(sig_metrics.get("trigger_mode") or sig.get("strategy_type") or "LEGACY"),
                "v_star": _safe_float(sig.get("v_star") if sig.get("v_star") is not None else sig_metrics.get("v_star")),
                "h_star": str(sig_metrics.get("h_star") or "1h"),
                "open_spread_pct": _safe_float(sig_metrics.get("open_spread_pct")),
                "score": _safe_float(sig.get("score")),
                "exec_mode": "TT",
                "leverage": _safe_float(sig_metrics.get("recommended_leverage"), 2.0),
                "tranches": max(1, int(round(_safe_float(sig_metrics.get("recommended_steps"), 3.0) or 3.0))),
            }

            if buy_leg is None or sell_leg is None:
                if legacy_queue == "actionable":
                    reject_code_counts["V23_STALE_OR_MISSING"] += 1
                    v23_blocked = self._build_legacy_missing_leg_blocked(
                        buy_leg=buy_leg,
                        sell_leg=sell_leg,
                        b_mt=b_mt,
                        s_mt=s_mt,
                        sig_metrics=sig_metrics,
                    )
                    self._put_eval_cache(rk, v23_blocked)
                    legacy_only_blocked.append({
                        "comparison_type": "legacy_only_blocked",
                        "route_key": rk,
                        "symbol": sym,
                        "pair_type": str(route.get("pair_type") or sig.get("pair_type") or "FF"),
                        "route": {**route, "symbol": sym},
                        "legacy": legacy_summary,
                        "v23": v23_blocked,
                        "reject_codes": ["V23_STALE_OR_MISSING"],
                        "reject_badges": [REJECT_LABELS["V23_STALE_OR_MISSING"]],
                    })
                continue

            v23_eval = weapon_by_rk.get(rk)
            if v23_eval is None:
                v23_eval = self._evaluate_standard_pair(
                    buy_leg,
                    sell_leg,
                    now_utc=now_utc,
                    now_s=now_s,
                    baseline=baseline,
                    delisting_context=delisting_context,
                    dividend_context=dividend_context,
                    excluded_exchanges=excl,
                    interval_transition_tracker=interval_transition_tracker,
                    tick_vel_cache=tick_vel_cache,
                    open_gate_index=open_gate_index,
                    astro_card_gate_monitor=astro_card_gate_monitor,
                    leg_proj_cache=tick_leg_proj_cache,
                )
                evaluated_this_tick[rk] = v23_eval
                self._put_eval_cache(rk, v23_eval)

            if v23_eval["passed"]:
                legacy_route_keys.add(rk)
                leg_v = legacy_summary["v_star"]
                v_delta = round(v23_eval["v_star"] - leg_v, 4) if leg_v is not None else None
                both_matched.append({
                    "comparison_type": "both_matched",
                    "route_key": rk,
                    "symbol": sym,
                    "pair_type": v23_eval["pair_type"],
                    "route": v23_eval["route"],
                    "legacy": legacy_summary,
                    "v23": v23_eval,
                    "deltas": {
                        "v_star_delta_pct": v_delta,
                        "exec_mode_changed": v23_eval["exec_mode"] != legacy_summary["exec_mode"],
                        "horizon_changed": v23_eval["h_star"] != legacy_summary["h_star"],
                        "leverage_changed": v23_eval["effective_leverage"] != legacy_summary["leverage"],
                    },
                })
            else:
                rcodes = [r["code"] for r in v23_eval["rejects"]]
                rlabels = [r["label"] for r in v23_eval["rejects"]]
                is_hard_block = any(c != "V23_VSTAR_LOW" for c in rcodes)
                if legacy_queue == "actionable" or is_hard_block or len(legacy_only_blocked) < 12:
                    for code in rcodes:
                        reject_code_counts[code] += 1
                    legacy_only_blocked.append({
                        "comparison_type": "legacy_only_blocked",
                        "route_key": rk,
                        "symbol": sym,
                        "pair_type": v23_eval["pair_type"],
                        "route": v23_eval["route"],
                        "legacy": legacy_summary,
                        "v23": v23_eval,
                        "reject_codes": rcodes,
                        "reject_badges": list(dict.fromkeys(rlabels)),
                    })

        v23_candidates: list[dict[str, Any]] = list(weapon_hits)
        v23_seen_rk: set[str] = set(weapon_by_rk.keys())

        candidate_opps = [
            o for o in opportunities
            if o.type.value in {"FF", "SF"}
            and o.buy_exchange.lower() not in excl
            and o.sell_exchange.lower() not in excl
            and (o.open_spread_pct >= 0.45 or abs(o.net_funding_hourly_pct or 0.0) >= 0.03)
            and not self._is_route_muted(
                o.symbol,
                {
                    "symbol": o.symbol,
                    "buy_exchange": o.buy_exchange,
                    "sell_exchange": o.sell_exchange,
                    "buy_hl_dex": o.buy_dex,
                    "sell_hl_dex": o.sell_dex,
                    "buy_raw_symbol": o.buy_raw_symbol,
                    "sell_raw_symbol": o.sell_raw_symbol,
                },
                risk_settings=risk_settings,
                now=now_utc,
            )
        ]
        candidate_opps.sort(
            key=lambda o: max(o.open_spread_pct, abs(o.net_funding_hourly_pct or 0.0) * 8.0),
            reverse=True,
        )
        for opp in candidate_opps[:250]:
            buy_leg = self._lookup_leg_from_index(
                exact_index, raw_index, sym_index,
                symbol=opp.symbol, exchange=opp.buy_exchange, market_type=opp.buy_market_type.value,
                raw_symbol=opp.buy_raw_symbol, hl_dex=opp.buy_dex,
            )
            sell_leg = self._lookup_leg_from_index(
                exact_index, raw_index, sym_index,
                symbol=opp.symbol, exchange=opp.sell_exchange, market_type=opp.sell_market_type.value,
                raw_symbol=opp.sell_raw_symbol, hl_dex=opp.sell_dex,
            )
            if buy_leg is None or sell_leg is None:
                continue
            rk = _route_key_from_legs(buy_leg, sell_leg)
            if rk in v23_seen_rk:
                continue
            ev = evaluated_this_tick.get(rk)
            if ev is None:
                ev = self._evaluate_standard_pair(
                    buy_leg,
                    sell_leg,
                    now_utc=now_utc,
                    now_s=now_s,
                    baseline=baseline,
                    delisting_context=delisting_context,
                    dividend_context=dividend_context,
                    excluded_exchanges=excl,
                    interval_transition_tracker=interval_transition_tracker,
                    tick_vel_cache=tick_vel_cache,
                    open_gate_index=open_gate_index,
                    astro_card_gate_monitor=astro_card_gate_monitor,
                    leg_proj_cache=tick_leg_proj_cache,
                )
                evaluated_this_tick[rk] = ev
                self._put_eval_cache(rk, ev)
            if ev["passed"]:
                v23_seen_rk.add(rk)
                v23_candidates.append(ev)

        comparison, staging_signals, history_entry = self._assemble_tick_outputs(
            now_ms=now_ms,
            next_tick_count=self._tick_count,
            global_sess=global_sess,
            legacy_actionable_len=len(legacy_actionable),
            legacy_watch_len=len(legacy_watch),
            markets_len=len(markets),
            opps_len=len(opportunities),
            counts=counts,
            legacy_only_blocked=legacy_only_blocked,
            both_matched=both_matched,
            v23_candidates=v23_candidates,
            legacy_route_keys=legacy_route_keys,
            reject_code_counts=reject_code_counts,
        )
        self._latest_v23_signals = staging_signals
        self._tick_history.append(history_entry)
        self._latest_comparison = comparison
        return self._latest_comparison

    async def evaluate_tick_cooperative(
        self,
        *,
        opportunities: Sequence[Opportunity],
        markets: Sequence[MarketSnapshot],
        legacy_actionable: Sequence[dict[str, Any]],
        legacy_watch: Sequence[dict[str, Any]],
        budget: YieldBudget | None = None,
        market_lookup: V23MarketLookupBundle | None = None,
        baseline: Any = None,
        delisting_context: Any = None,
        dividend_context: Any = None,
        interval_transition_tracker: Any = None,
        excluded_exchanges: Sequence[str] = (),
        risk_settings: Any | None = None,
        open_gate_index: Any = None,
        astro_card_gate_monitor: Any = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """协作式让步 + Copy-on-Publish 影子评估：让步期间零修改共享读视图，拍末无 await 原子发布。"""
        if self._ticking:
            return self._latest_comparison
        eff_budget = budget if budget is not None else YieldBudget(budget_ms=perf_yield_ms())
        now_utc = (now or datetime.now(UTC))
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        else:
            now_utc = now_utc.astimezone(UTC)
        now_ms = int(now_utc.timestamp() * 1000)
        now_s = int(now_utc.timestamp())

        if self.mode == "off":
            empty = self._empty_comparison(now_ms=now_ms)
            self._latest_comparison = empty
            self._latest_v23_signals = []
            return empty

        self._ticking = True
        try:
            next_tick_count = self._tick_count + 1
            excl = frozenset(str(e).strip().lower() for e in excluded_exchanges if str(e).strip())
            exact_index, raw_index, sym_index, counts = self._resolve_market_lookup(markets, market_lookup)
            await eff_budget.maybe_yield()

            # Staging 状态：让步期间全部写局部容器，零污染已发布对象
            staging_prev_spreads: OrderedDict[str, deque[tuple[int, float]]] = OrderedDict(
                (k, deque(v, maxlen=24)) for k, v in self._prev_route_spreads.items()
            )
            staging_eval_updates: list[tuple[str, dict[str, Any]]] = []
            staging_memo_updates: list[tuple[str, Any, dict[str, Any]]] = []
            tick_vel_cache: dict[str, float] = {}
            tick_leg_proj_cache: dict[tuple[int, str, float], Any] = {}

            global_sess = evaluate_session_and_reset_guard(
                ts_utc=now_utc,
                buy_exchange="binance",
                sell_exchange="bybit",
                min_depth20_u=50_000.0,
                target_notional_u=1500.0,
                any_leg_settling_this_hour=True,
            )

            # 1) 四武器分块协作扫描（每 64 个 symbol 检查一次预算让步）
            futures_by_sym: dict[str, list[MarketSnapshot]] = defaultdict(list)
            for m_idx, m in enumerate(markets):
                if m_idx > 0 and m_idx % 512 == 0:
                    await eff_budget.maybe_yield()
                if m.market_type != MarketType.FUTURE:
                    continue
                if m.exchange.lower() in excl or m.exchange.lower() in DEFAULT_EXCLUDED_FOR_NEW_TRACKS:
                    continue
                if m.bid <= 0 or m.ask <= 0 or m.bid > m.ask:
                    continue
                leg_ok, _ = self._is_leg_fresh_and_fx_valid(m, now_utc)
                if not leg_ok:
                    continue
                canon = strip_quote_base(m.symbol)
                if canon in self.pools.tier_d_blacklist or m.raw_symbol.upper() in DELISTED_AND_CONFLICT_BLACKLIST:
                    continue
                futures_by_sym[m.symbol.upper()].append(m)

            sym_items = list(futures_by_sym.items())
            raw_weapon_hits: list[dict[str, Any]] = []
            seen_w_keys: set[str] = set()
            for chunk_start in range(0, len(sym_items), 64):
                if chunk_start > 0:
                    await eff_budget.maybe_yield()
                chunk_dict = dict(sym_items[chunk_start:chunk_start + 64])
                chunk_hits = self._scan_four_new_weapons(
                    (),
                    now_utc=now_utc,
                    now_s=now_s,
                    baseline=baseline,
                    delisting_context=delisting_context,
                    excluded_exchanges=excl,
                    tick_vel_cache=tick_vel_cache,
                    open_gate_index=open_gate_index,
                    astro_card_gate_monitor=astro_card_gate_monitor,
                    spreads_store=staging_prev_spreads,
                    pregrouped_futures=chunk_dict,
                )
                for item in chunk_hits:
                    rk = item["route_key"]
                    if rk not in seen_w_keys:
                        seen_w_keys.add(rk)
                        raw_weapon_hits.append(item)
            raw_weapon_hits.sort(
                key=lambda item: (0 if item.get("tier") == "S" else 1, -float(item.get("v_star") or 0.0))
            )

            weapon_hits = self._filter_weapon_hits(
                raw_weapon_hits,
                exact_index=exact_index,
                raw_index=raw_index,
                sym_index=sym_index,
                risk_settings=risk_settings,
                dividend_context=dividend_context,
                now_utc=now_utc,
            )
            weapon_by_rk: dict[str, dict[str, Any]] = {}
            evaluated_this_tick: dict[str, dict[str, Any]] = {}
            for hit in weapon_hits:
                rk = hit["route_key"]
                weapon_by_rk[rk] = hit
                evaluated_this_tick[rk] = hit
                staging_eval_updates.append((rk, hit))

            await eff_budget.maybe_yield()

            # 2) 旧系统推荐审计（每 25 对检查让步）
            legacy_only_blocked: list[dict[str, Any]] = []
            both_matched: list[dict[str, Any]] = []
            legacy_route_keys: set[str] = set()
            reject_code_counts: dict[str, int] = defaultdict(int)
            legacy_inputs: list[tuple[str, dict[str, Any]]] = [
                *[("actionable", s) for s in legacy_actionable],
                *[("watch", s) for s in legacy_watch],
            ]
            seen_legacy_rk: set[str] = set()
            pair_eval_counter = 0

            for legacy_queue, sig in legacy_inputs:
                route = sig.get("route") if isinstance(sig.get("route"), dict) else {}
                sym = str(route.get("symbol") or sig.get("symbol") or "").strip().upper()
                b_ex = str(route.get("buy_exchange") or "").strip().lower()
                s_ex = str(route.get("sell_exchange") or "").strip().lower()
                b_mt = str(route.get("buy_market_type") or "future").strip().lower()
                s_mt = str(route.get("sell_market_type") or "future").strip().lower()
                if not (sym and b_ex and s_ex):
                    continue
                if self._is_route_muted(
                    sym,
                    {**route, "symbol": sym},
                    risk_settings=risk_settings,
                    now=now_utc,
                ):
                    continue
                rk = canonical_triage_route_key(
                    symbol=sym,
                    buy_exchange=b_ex,
                    buy_market_type=b_mt,
                    buy_raw_symbol=route.get("buy_raw_symbol"),
                    buy_hl_dex=route.get("buy_hl_dex"),
                    sell_exchange=s_ex,
                    sell_market_type=s_mt,
                    sell_raw_symbol=route.get("sell_raw_symbol"),
                    sell_hl_dex=route.get("sell_hl_dex"),
                )
                if rk in seen_legacy_rk:
                    continue
                seen_legacy_rk.add(rk)
                if legacy_queue == "actionable":
                    legacy_route_keys.add(rk)

                buy_leg = self._lookup_leg_from_index(
                    exact_index, raw_index, sym_index,
                    symbol=sym, exchange=b_ex, market_type=b_mt,
                    raw_symbol=route.get("buy_raw_symbol"), hl_dex=route.get("buy_hl_dex"),
                )
                sell_leg = self._lookup_leg_from_index(
                    exact_index, raw_index, sym_index,
                    symbol=sym, exchange=s_ex, market_type=s_mt,
                    raw_symbol=route.get("sell_raw_symbol"), hl_dex=route.get("sell_hl_dex"),
                )

                sig_metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
                legacy_summary = {
                    "engine_version": LEGACY_ENGINE_VERSION,
                    "params_hash": LEGACY_PARAMS_HASH,
                    "signal_id": sig.get("signal_id"),
                    "legacy_queue": legacy_queue,
                    "tier": str(sig.get("queue_tier") or sig_metrics.get("queue_tier") or sig.get("tier") or ("ACTION" if legacy_queue == "actionable" else "WATCH")),
                    "strategy_type": str(sig.get("strategy_type") or "SPREAD_REVERSION"),
                    "trigger_mode": str(sig_metrics.get("trigger_mode") or sig.get("strategy_type") or "LEGACY"),
                    "v_star": _safe_float(sig.get("v_star") if sig.get("v_star") is not None else sig_metrics.get("v_star")),
                    "h_star": str(sig_metrics.get("h_star") or "1h"),
                    "open_spread_pct": _safe_float(sig_metrics.get("open_spread_pct")),
                    "score": _safe_float(sig.get("score")),
                    "exec_mode": "TT",
                    "leverage": _safe_float(sig_metrics.get("recommended_leverage"), 2.0),
                    "tranches": max(1, int(round(_safe_float(sig_metrics.get("recommended_steps"), 3.0) or 3.0))),
                }

                if buy_leg is None or sell_leg is None:
                    if legacy_queue == "actionable":
                        reject_code_counts["V23_STALE_OR_MISSING"] += 1
                        v23_blocked = self._build_legacy_missing_leg_blocked(
                            buy_leg=buy_leg,
                            sell_leg=sell_leg,
                            b_mt=b_mt,
                            s_mt=s_mt,
                            sig_metrics=sig_metrics,
                        )
                        staging_eval_updates.append((rk, v23_blocked))
                        legacy_only_blocked.append({
                            "comparison_type": "legacy_only_blocked",
                            "route_key": rk,
                            "symbol": sym,
                            "pair_type": str(route.get("pair_type") or sig.get("pair_type") or "FF"),
                            "route": {**route, "symbol": sym},
                            "legacy": legacy_summary,
                            "v23": v23_blocked,
                            "reject_codes": ["V23_STALE_OR_MISSING"],
                            "reject_badges": [REJECT_LABELS["V23_STALE_OR_MISSING"]],
                        })
                    continue

                v23_eval = weapon_by_rk.get(rk)
                if v23_eval is None:
                    pair_eval_counter += 1
                    if pair_eval_counter % 25 == 0:
                        await eff_budget.maybe_yield()
                    v23_eval = self._evaluate_standard_pair(
                        buy_leg,
                        sell_leg,
                        now_utc=now_utc,
                        now_s=now_s,
                        baseline=baseline,
                        delisting_context=delisting_context,
                        dividend_context=dividend_context,
                        excluded_exchanges=excl,
                        interval_transition_tracker=interval_transition_tracker,
                        tick_vel_cache=tick_vel_cache,
                        open_gate_index=open_gate_index,
                        astro_card_gate_monitor=astro_card_gate_monitor,
                        spreads_store=staging_prev_spreads,
                        leg_proj_cache=tick_leg_proj_cache,
                        memo_updates=staging_memo_updates,
                    )
                    evaluated_this_tick[rk] = v23_eval
                    staging_eval_updates.append((rk, v23_eval))

                if v23_eval["passed"]:
                    legacy_route_keys.add(rk)
                    leg_v = legacy_summary["v_star"]
                    v_delta = round(v23_eval["v_star"] - leg_v, 4) if leg_v is not None else None
                    both_matched.append({
                        "comparison_type": "both_matched",
                        "route_key": rk,
                        "symbol": sym,
                        "pair_type": v23_eval["pair_type"],
                        "route": v23_eval["route"],
                        "legacy": legacy_summary,
                        "v23": v23_eval,
                        "deltas": {
                            "v_star_delta_pct": v_delta,
                            "exec_mode_changed": v23_eval["exec_mode"] != legacy_summary["exec_mode"],
                            "horizon_changed": v23_eval["h_star"] != legacy_summary["h_star"],
                            "leverage_changed": v23_eval["effective_leverage"] != legacy_summary["leverage"],
                        },
                    })
                else:
                    rcodes = [r["code"] for r in v23_eval["rejects"]]
                    rlabels = [r["label"] for r in v23_eval["rejects"]]
                    is_hard_block = any(c != "V23_VSTAR_LOW" for c in rcodes)
                    if legacy_queue == "actionable" or is_hard_block or len(legacy_only_blocked) < 12:
                        for code in rcodes:
                            reject_code_counts[code] += 1
                        legacy_only_blocked.append({
                            "comparison_type": "legacy_only_blocked",
                            "route_key": rk,
                            "symbol": sym,
                            "pair_type": v23_eval["pair_type"],
                            "route": v23_eval["route"],
                            "legacy": legacy_summary,
                            "v23": v23_eval,
                            "reject_codes": rcodes,
                            "reject_badges": list(dict.fromkeys(rlabels)),
                        })

            # 3) Top-250 标准候选对（每 25 对检查让步）
            v23_candidates: list[dict[str, Any]] = list(weapon_hits)
            v23_seen_rk: set[str] = set(weapon_by_rk.keys())
            candidate_opps: list[Opportunity] = []
            for o_idx, o in enumerate(opportunities):
                if o_idx > 0 and o_idx % 512 == 0:
                    await eff_budget.maybe_yield()
                if (
                    o.type.value in {"FF", "SF"}
                    and o.buy_exchange.lower() not in excl
                    and o.sell_exchange.lower() not in excl
                    and (o.open_spread_pct >= 0.45 or abs(o.net_funding_hourly_pct or 0.0) >= 0.03)
                    and not self._is_route_muted(
                        o.symbol,
                        {
                            "symbol": o.symbol,
                            "buy_exchange": o.buy_exchange,
                            "sell_exchange": o.sell_exchange,
                            "buy_hl_dex": o.buy_dex,
                            "sell_hl_dex": o.sell_dex,
                            "buy_raw_symbol": o.buy_raw_symbol,
                            "sell_raw_symbol": o.sell_raw_symbol,
                        },
                        risk_settings=risk_settings,
                        now=now_utc,
                    )
                ):
                    candidate_opps.append(o)
            candidate_opps.sort(
                key=lambda o: max(o.open_spread_pct, abs(o.net_funding_hourly_pct or 0.0) * 8.0),
                reverse=True,
            )
            for opp in candidate_opps[:250]:
                buy_leg = self._lookup_leg_from_index(
                    exact_index, raw_index, sym_index,
                    symbol=opp.symbol, exchange=opp.buy_exchange, market_type=opp.buy_market_type.value,
                    raw_symbol=opp.buy_raw_symbol, hl_dex=opp.buy_dex,
                )
                sell_leg = self._lookup_leg_from_index(
                    exact_index, raw_index, sym_index,
                    symbol=opp.symbol, exchange=opp.sell_exchange, market_type=opp.sell_market_type.value,
                    raw_symbol=opp.sell_raw_symbol, hl_dex=opp.sell_dex,
                )
                if buy_leg is None or sell_leg is None:
                    continue
                rk = _route_key_from_legs(buy_leg, sell_leg)
                if rk in v23_seen_rk:
                    continue
                ev = evaluated_this_tick.get(rk)
                if ev is None:
                    pair_eval_counter += 1
                    if pair_eval_counter % 25 == 0:
                        await eff_budget.maybe_yield()
                    ev = self._evaluate_standard_pair(
                        buy_leg,
                        sell_leg,
                        now_utc=now_utc,
                        now_s=now_s,
                        baseline=baseline,
                        delisting_context=delisting_context,
                        dividend_context=dividend_context,
                        excluded_exchanges=excl,
                        interval_transition_tracker=interval_transition_tracker,
                        tick_vel_cache=tick_vel_cache,
                        open_gate_index=open_gate_index,
                        astro_card_gate_monitor=astro_card_gate_monitor,
                        spreads_store=staging_prev_spreads,
                        leg_proj_cache=tick_leg_proj_cache,
                        memo_updates=staging_memo_updates,
                    )
                    evaluated_this_tick[rk] = ev
                    staging_eval_updates.append((rk, ev))
                if ev["passed"]:
                    v23_seen_rk.add(rk)
                    v23_candidates.append(ev)

            comparison, staging_signals, history_entry = self._assemble_tick_outputs(
                now_ms=now_ms,
                next_tick_count=next_tick_count,
                global_sess=global_sess,
                legacy_actionable_len=len(legacy_actionable),
                legacy_watch_len=len(legacy_watch),
                markets_len=len(markets),
                opps_len=len(opportunities),
                counts=counts,
                legacy_only_blocked=legacy_only_blocked,
                both_matched=both_matched,
                v23_candidates=v23_candidates,
                legacy_route_keys=legacy_route_keys,
                reject_code_counts=reject_code_counts,
            )

            # Copy-on-Publish：零 await 同步块一次性原子替换全部公开状态与缓存引用
            self._tick_count = next_tick_count
            self._prev_route_spreads = staging_prev_spreads
            for rk_u, ev_u in staging_eval_updates:
                self._put_eval_cache(rk_u, ev_u)
            for rk_m, fp_m, res_m in staging_memo_updates:
                self._put_memo_cache(rk_m, fp_m, res_m)
            self._latest_v23_signals = staging_signals
            self._tick_history.append(history_entry)
            self._latest_comparison = comparison
            return self._latest_comparison
        finally:
            self._ticking = False

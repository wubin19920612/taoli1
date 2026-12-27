# module: m04_valuator_eta_horizon_and_recall
# huice-module: m04
"""Huice v2.3 m04: V* 真实常量 + 三维 ETA_PROD_TABLE + HORIZON_ALPHAS_BY_REGIME + H*(x) 倒计时 + Core_45 无损召回（纯标准库）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Union

S_ENTER_V_STAR_PCT = 1.05
S_KEEP_V_STAR_PCT = 0.70
J_ENTER_V_STAR_PCT = 0.80
J_KEEP_V_STAR_PCT = 0.55
O_ENTER_V_STAR_PCT = 0.55
O_KEEP_V_STAR_PCT = 0.35
MT_RECOVERY_CORE_VSTAR_PCT = 0.45

FROZEN_HORIZON_POLICY_SHA256 = "185ff75fdd7df411"

# 正交查表 1：三维资费除权净留存系数（替代旧 TAILWIND_DISCOUNTS）
ETA_PROD_TABLE: dict[str, dict[str, dict[str, float]]] = {
    "1h": {
        "k0_1": {"low_lt25": 0.62, "mid_25_60": 0.58, "high_ge60": 0.52},
        "k2":   {"low_lt25": 0.74, "mid_25_60": 0.72, "high_ge60": 0.68},
        "k3p":  {"low_lt25": 0.82, "mid_25_60": 0.80, "high_ge60": 0.79},
    },
    "4h": {
        "k0_1": {"low_lt25": 0.36, "mid_25_60": 0.30, "high_ge60": 0.24},
        "k2":   {"low_lt25": 0.48, "mid_25_60": 0.44, "high_ge60": 0.38},
        "k3p":  {"low_lt25": 0.56, "mid_25_60": 0.52, "high_ge60": 0.46},
    },
    "8h": {
        "k0_1": {"low_lt25": 0.24, "mid_25_60": 0.18, "high_ge60": 0.12},
        "k2":   {"low_lt25": 0.32, "mid_25_60": 0.26, "high_ge60": 0.20},
        "k3p":  {"low_lt25": 0.38, "mid_25_60": 0.32, "high_ge60": 0.26},
    },
}
LINDY_SURVIVAL_MULT: dict[str, float] = {"k0_1": 0.80, "k2": 0.92, "k3p": 1.00}

# 正交查表 2：条件基差回归完成率（替代旧平坦 HORIZON_ALPHAS，冻结 SHA256=185ff75fdd7df411）
HORIZON_ALPHAS_BY_REGIME: dict[str, dict[str, float]] = {
    "PULSE_FAST":      {"15m": 0.85, "1h": 0.92, "4h": 0.95, "8h": 0.96, "settle": 0.85},
    "SLOW_OR_MID_TW":  {"15m": 0.25, "1h": 0.45, "4h": 0.75, "8h": 0.85, "settle": 0.50},
    "CARRY_PRICED_IN": {"15m": 0.05, "1h": 0.16, "4h": 0.48, "8h": 0.68, "settle": 0.35},
}
HORIZON_HOURS_MAP: dict[str, float] = {"15m": 0.25, "1h": 1.0, "4h": 4.0, "8h": 8.0}


def normalize_interval_key(interval: Union[str, float, int, None]) -> str:
    if isinstance(interval, str):
        key = interval.strip().lower()
        if key in ("1h", "1", "1.0"):
            return "1h"
        if key in ("4h", "4", "4.0"):
            return "4h"
        if key in ("8h", "8", "8.0"):
            return "8h"
        return "4h"
    try:
        val = float(interval or 4.0)
    except (TypeError, ValueError):
        return "4h"
    return "1h" if val <= 1.5 else ("4h" if val <= 5.0 else "8h")


def lookup_eta_prod(interval: Union[str, float, int, None], tailwind_streak_k: int, abs_single_fr_bp: float) -> float:
    iv_key = normalize_interval_key(interval)
    k_key = "k3p" if tailwind_streak_k >= 3 else ("k2" if tailwind_streak_k == 2 else "k0_1")
    fr_key = "high_ge60" if abs_single_fr_bp >= 60.0 else ("mid_25_60" if abs_single_fr_bp >= 25.0 else "low_lt25")
    return round(ETA_PROD_TABLE[iv_key][k_key][fr_key] * LINDY_SURVIVAL_MULT[k_key], 4)


def resolve_headwind_penalty(hourly_headwind_bp: float, headwind_streak: int = 0, cap_expanded: bool = False) -> float:
    hw = abs(min(0.0, float(hourly_headwind_bp)))
    if cap_expanded or hw >= 15.0:
        return 1.50
    if hw >= 5.0 or headwind_streak >= 2:
        return 1.35
    return 1.20


def select_optimal_horizon_v22(
    v_by_horizon: dict[str, float],
    *,
    carry_8h_bp: float,
    s_open_bp: float,
    kind: str,
    counter_tier: str,
    is_iv_mismatch: bool,
    fast_iv_h: int,
    streak_k: int,
    gamma: float = 0.5,
) -> tuple[str, int, str]:
    """冻结四档 H*(x) + D3_SQUEEZE_GUARD_240M 极端挤压护栏，最大化 U(r, H) = V(r, H) / H^0.5。"""
    is_d4 = (carry_8h_bp >= 45.0 and not (kind == "SF" and fast_iv_h <= 1)) or (
        carry_8h_bp >= 30.0 and is_iv_mismatch and streak_k >= 2
    )
    is_extreme_hw_squeeze = (carry_8h_bp < -10.0) and (s_open_bp >= 300.0)
    if is_d4:
        allowed, tag = ("4h", "8h"), "D4_CARRY_HOLD_480M"
    elif is_extreme_hw_squeeze:
        allowed, tag = ("4h",), "D3_SQUEEZE_GUARD_240M"
    elif (
        (25.0 <= carry_8h_bp < 45.0)
        or (carry_8h_bp >= -10.0 and counter_tier == "Tier-3" and s_open_bp >= 150.0)
        or (kind == "SF" and fast_iv_h >= 8 and carry_8h_bp >= -10.0)
    ):
        allowed, tag = ("1h", "4h"), "D3_SLOW_REVERT_240M"
    elif (
        (carry_8h_bp < -10.0)
        or (carry_8h_bp < 25.0 and kind == "SF" and fast_iv_h <= 1)
        or (carry_8h_bp < 25.0 and counter_tier == "Tier-1" and s_open_bp < 150.0)
        or (carry_8h_bp < 15.0 and s_open_bp < 120.0)
    ):
        allowed, tag = ("15m", "1h"), "D1_SCALP_FAST_15M"
    else:
        allowed, tag = ("1h", "4h"), "D2_PULSE_STD_60M"

    cands = [h for h in allowed if h in v_by_horizon] or list(v_by_horizon.keys())
    pos = [h for h in cands if v_by_horizon[h] > 0.0]
    best_h = max(pos, key=lambda h: v_by_horizon[h] / (HORIZON_HOURS_MAP.get(h, 1.0) ** gamma)) if pos else max(cands, key=lambda h: v_by_horizon[h])
    return best_h, int(round(HORIZON_HOURS_MAP.get(best_h, 1.0) * 60.0)), tag


@dataclass(frozen=True, slots=True)
class WaveThesisCountdownState:
    entered_at_ms: int
    entry_target_hold_min: int
    entry_policy_tier: str
    entry_s_open_pct: float
    entry_anchor_pct: float
    entry_carry_8h_bp: float

    @property
    def deadline_ms(self) -> int:
        return self.entered_at_ms + self.entry_target_hold_min * 60_000


@dataclass(frozen=True, slots=True)
class WaveCountdownAlert:
    code: str
    color: str
    elapsed_min: float
    remaining_min: float
    rev_frac: float
    forbid_extension: bool


def evaluate_wave_countdown_alert(
    state: WaveThesisCountdownState,
    *,
    now_ms: int,
    live_close_spread_pct: float,
    live_net_pnl_pct: float,
    live_carry_8h_bp: float,
    minutes_to_next_settle: float | None,
) -> WaveCountdownAlert:
    elapsed = max(0.0, (now_ms - state.entered_at_ms) / 60_000.0)
    rem = max(0.0, (state.deadline_ms - now_ms) / 60_000.0)
    denom = max(0.25, state.entry_s_open_pct - max(0.0, state.entry_anchor_pct))
    rev_frac = (state.entry_s_open_pct - live_close_spread_pct) / denom
    is_d1_hw = state.entry_policy_tier == "D1_SCALP_FAST_15M" and state.entry_carry_8h_bp < -10.0

    if now_ms >= state.deadline_ms:
        return WaveCountdownAlert("HORIZON_EXPIRED", "red", round(elapsed, 1), 0.0, round(rev_frac, 3), is_d1_hw)
    in_lock = live_carry_8h_bp >= 40.0 and minutes_to_next_settle is not None and minutes_to_next_settle <= 25.0
    if elapsed >= 10.0 and rev_frac >= 0.75 and live_net_pnl_pct > 0.0 and not in_lock:
        return WaveCountdownAlert("EARLY_TP_READY", "green", round(elapsed, 1), round(rem, 1), round(rev_frac, 3), False)
    if elapsed >= 0.5 * state.entry_target_hold_min and (rev_frac < 0.25 or (state.entry_carry_8h_bp >= 15.0 and live_carry_8h_bp < 0.0)):
        return WaveCountdownAlert("HALFWAY_DECAY_WARN", "yellow", round(elapsed, 1), round(rem, 1), round(rev_frac, 3), is_d1_hw)
    return WaveCountdownAlert("HOLD_ON_TRACK", "none", round(elapsed, 1), round(rem, 1), round(rev_frac, 3), is_d1_hw)


def compute_physical_mt_cost_pct(
    *,
    maker_fee_bp: float,
    taker_fee_bp: float,
    taker_half_spread_bp: float,
    taker_depth_slip_bp: float,
    maker_adverse_selection_bp: float = 1.5,
    fx_fee_bp: float = 0.0,
) -> float:
    """物理单边 MT（Maker + Taker）往返综合成本（单位 %，消除 TT 幻觉与 1.85x 双扣）。"""
    rt_bp = 2.0 * (maker_fee_bp + taker_fee_bp + taker_half_spread_bp + taker_depth_slip_bp + maker_adverse_selection_bp + fx_fee_bp)
    return round(rt_bp / 100.0, 4)


def evaluate_dual_channel_core45_recall(
    *,
    is_hard_rejected: bool,
    current_tier: str,
    canonical_asset: str,
    tier_d_blacklist: set[str],
    is_interval_mismatch: bool,
    price_surge_60m_pct: float,
    eff_anchor_pct: float,
    open_exec_pct: float,
    conservative_room_pct: float,
    carry_8h_pct: float,
    cost_tt_pct: float,
    cost_mt_pct: float,
    is_sf: bool,
    has_gate: bool,
    vol_min_24h_usdt: float,
    minutes_to_next_settle: float | None,
    now_utc: datetime,
    interval_event: str | None = None,
    fatal_majors: tuple[str, ...] = (),
    has_cap_soft_major: bool = False,
    has_below_p90: bool = False,
) -> tuple[bool, str | None, float]:
    """Dual_Channel_Core_45 六重洁净护栏无损召回（0 硬拒穿透、100% NEG_SAMPLE 拦截）。"""
    if is_hard_rejected or current_tier in ("S", "J"):
        return False, None, 0.0
    if canonical_asset.upper() in tier_d_blacklist or is_interval_mismatch or price_surge_60m_pct >= 6.0:
        return False, None, 0.0
    if interval_event == "ACCEL" or fatal_majors or has_cap_soft_major:
        return False, None, 0.0
    if has_below_p90 and conservative_room_pct < 1.50:
        return False, None, 0.0
    if abs(eff_anchor_pct) > 0.45 or open_exec_pct < 0.80 or conservative_room_pct < 0.65:
        return False, None, 0.0
    is_mt_dom = is_sf or has_gate or (200_000.0 <= vol_min_24h_usdt < 5_000_000.0)
    if is_mt_dom and (-0.24 <= carry_8h_pct < 0.40):
        v_mt = 0.70 * conservative_room_pct + 1.25 * min(0.0, carry_8h_pct / 8.0) - cost_mt_pct
        if v_mt >= MT_RECOVERY_CORE_VSTAR_PCT:
            return True, "V21_MT_AWARE_RECOVERY", round(v_mt, 4)
    eff_runway = float(minutes_to_next_settle) if minutes_to_next_settle is not None else float(60 - now_utc.astimezone(timezone.utc).minute)
    if eff_runway >= 25.0 and abs(carry_8h_pct) <= 0.24:
        v_fast = 0.70 * conservative_room_pct - (cost_mt_pct if is_mt_dom else cost_tt_pct)
        if v_fast >= MT_RECOVERY_CORE_VSTAR_PCT:
            return True, "V21_FAST_IMPULSE_BYPASS", round(v_fast, 4)
    return False, None, 0.0


def run_module_selftest() -> bool:
    assert lookup_eta_prod("1h", 3, 40.0) > lookup_eta_prod("4h", 3, 40.0) > lookup_eta_prod("8h", 3, 40.0) > 0.0
    assert lookup_eta_prod("settle", 2, 20.0) > 0.0
    h, m, tag = select_optimal_horizon_v22(
        {"15m": 40.0, "1h": 50.0, "4h": 60.0, "8h": 65.0},
        carry_8h_bp=-20.0, s_open_bp=350.0, kind="FF", counter_tier="Tier-2",
        is_iv_mismatch=False, fast_iv_h=4, streak_k=1,
    )
    assert h == "4h" and m == 240 and tag == "D3_SQUEEZE_GUARD_240M"
    assert compute_physical_mt_cost_pct(maker_fee_bp=2.0, taker_fee_bp=5.0, taker_half_spread_bp=1.5, taker_depth_slip_bp=2.0) == 0.24
    delisted_blacklist = {"PNUT", "IP"}
    ok_acc, _, _ = evaluate_dual_channel_core45_recall(
        is_hard_rejected=False, current_tier="O", canonical_asset="WIF", tier_d_blacklist=delisted_blacklist,
        is_interval_mismatch=False, price_surge_60m_pct=1.0, eff_anchor_pct=0.1, open_exec_pct=1.1,
        conservative_room_pct=0.9, carry_8h_pct=0.05, cost_tt_pct=0.25, cost_mt_pct=0.18,
        is_sf=False, has_gate=True, vol_min_24h_usdt=1_000_000.0, minutes_to_next_settle=35.0,
        now_utc=datetime(2026, 10, 1, 10, 10, tzinfo=timezone.utc), interval_event="ACCEL",
    )
    assert ok_acc is False
    return True

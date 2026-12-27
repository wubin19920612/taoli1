# module: m05_locked_twap_and_new_tracks
# huice-module: m05
"""Huice v2.3 m05: Bybit 单期直接溢价 + UNPRICED_LOCKED_TWAP(7条件+3护栏) + LPP=24h + 同所/DEX 准入判定（纯标准库）。"""

from __future__ import annotations

from dataclasses import dataclass

LPP_TAKEOVER_WINDOW_HOURS = 24.0
BYBIT_DIRECT_PERIOD_PREMIUM_EXCHANGES = frozenset({"bybit"})
NATIVE_MARK_INDEX_VENUES = frozenset({"binance", "bybit", "bitget", "aster", "okx"})
FORBIDDEN_DOMINANT_TWAP_VENUES = frozenset({"gate", "lighter"})

BYBIT_UTA_EVERGREEN_CARRY_ASSETS = frozenset({
    "XLM", "LINK", "AVNT", "ONDO", "PEPE", "DOGE", "BCH",
    "XAUT", "WLD", "XPL", "DOT", "ASTER", "WIF", "ICP",
})
LIGHTER_TIGHT_BBO_CRYPTO_ASSETS = frozenset({
    "TRUMP", "WIF", "AAVE", "DOGE", "BTC", "ETH", "SOL", "PEPE",
})
LIGHTER_WIDE_BBO_BANNED_ASSETS = frozenset({"APEX", "CTR", "DATA", "ARC", "GMX", "DRV", "BMNR", "GEV"})
DELISTED_AND_CONFLICT_BLACKLIST = frozenset({
    "IP", "IPPERP", "PNUT", "PNUTPERP", "HPERP", "H#CONFLICT_BYBIT",
})


def estimate_locked_period_funding_bp(
    *,
    exchange: str,
    interval_hours: int,
    twap_premium_bp: float,
    base_interest_8h_bp: float = 1.0,
    cap_bp: float | None = None,
    floor_bp: float | None = None,
) -> float:
    """Bybit 单期直接溢价 (cex_scale_ib_only) vs 其余 CEX 8h 等效缩放公式。"""
    iv = max(1, int(interval_hours))
    scale = iv / 8.0
    ib = base_interest_8h_bp * scale
    if exchange.strip().lower() in BYBIT_DIRECT_PERIOD_PREMIUM_EXCHANGES:
        raw_bp = twap_premium_bp + max(-5.0 * scale, min(5.0 * scale, ib - twap_premium_bp))
    else:
        p_scaled = twap_premium_bp * scale
        raw_bp = p_scaled + max(-5.0 * scale, min(5.0 * scale, ib - p_scaled))
    if cap_bp is not None:
        raw_bp = min(raw_bp, cap_bp)
    if floor_bp is not None:
        raw_bp = max(raw_bp, floor_bp)
    return round(raw_bp, 2)


@dataclass(frozen=True, slots=True)
class LockedTwapDecision:
    allowed: bool
    reason: str
    required_exec_mode: str = "MT"
    aftershock_guard_anchor: str = "NONE"   # "T_settle + 90m" for 4h
    aftershock_guard_post_settle_min: int = 0


def evaluate_unpriced_locked_twap(
    *,
    market_pair_type: str,
    is_pure_crypto: bool,
    min_vol_24h_usdt: float,
    dom_interval_hours: int,
    minutes_to_settle: float,
    net_fr_pred_bp: float,
    s_now_bp: float,
    lindy_streak_k: int,
    exec_mode: str = "MT",
    bar_ms: int = 300_000,
    dom_exchange: str = "binance",
    dom_native_mark_index_ok: bool = True,
    opp_interval_hours: int | None = None,
    f_rt_eff_bp: float = 45.0,
    exp_4h_net_bp: float | None = None,
) -> LockedTwapDecision:
    """UNPRICED_LOCKED_TWAP 7 条件 AND + W5 3 项物理护栏。"""
    if bar_ms > 300_000:
        return LockedTwapDecision(False, "BLOCK_NON_5M_GRANULARITY")
    if market_pair_type != "FF" or not is_pure_crypto:
        return LockedTwapDecision(False, "BLOCK_NON_CRYPTO_OR_NON_FF")
    if min_vol_24h_usdt < 200_000.0:
        return LockedTwapDecision(False, "BLOCK_LOW_LIQ_BELOW_200K")
    if (not dom_native_mark_index_ok) or (dom_exchange.strip().lower() not in NATIVE_MARK_INDEX_VENUES):
        return LockedTwapDecision(False, "BLOCK_NON_NATIVE_MARK_INDEX_DOMINANT")
    if dom_interval_hours not in (1, 4):
        return LockedTwapDecision(False, "HARD_REJECT_8H_OR_UNSUPPORTED_INTERVAL")
    if opp_interval_hours is not None and dom_interval_hours > opp_interval_hours:
        return LockedTwapDecision(False, "BLOCK_REVERSE_CADENCE_4H_VS_1H")
    if dom_interval_hours == 1:
        # 严格对齐 m02 与 JSON：1h 锁息核心窗 [12, 15]m (:45~:48)；严禁 <6m (:55~:59 冻量区)
        if not (12.0 <= minutes_to_settle <= 15.0):
            return LockedTwapDecision(False, "OUTSIDE_1H_WINDOW_12_15M")
        min_s_bp, guard_anchor, guard_m = 15.0, "NONE", 0
    else:
        # 4h 独立解耦窗 [25, 45]m (:15~:35，对应 PRQ C4 核心 [30, 45]m + 5m 宽容尾)
        if not (25.0 <= minutes_to_settle <= 45.0):
            return LockedTwapDecision(False, "OUTSIDE_4H_WINDOW_25_45M")
        min_s_bp, guard_anchor, guard_m = 40.0, "T_settle + 90m", 90
    if net_fr_pred_bp < 40.0:
        return LockedTwapDecision(False, "BLOCK_NET_FR_BELOW_40BP")
    if s_now_bp < min_s_bp:
        return LockedTwapDecision(False, f"BLOCK_PRICED_IN_BASIS({s_now_bp:.1f}<{min_s_bp:.1f})")
    if lindy_streak_k < 3:
        return LockedTwapDecision(False, "BLOCK_LINDY_STREAK_LT3")
    if f_rt_eff_bp > 100.0:
        return LockedTwapDecision(False, f"BLOCK_FRICTION_OVER_100BP({f_rt_eff_bp:.1f})")
    first_beat_edge = (s_now_bp + net_fr_pred_bp) - f_rt_eff_bp
    if first_beat_edge < 25.0:
        return LockedTwapDecision(False, f"BLOCK_FIRST_BEAT_EDGE_LT25({first_beat_edge:.1f})")
    if exp_4h_net_bp is not None and exp_4h_net_bp < 35.0:
        return LockedTwapDecision(False, f"BLOCK_EXP_4H_NET_LT35({exp_4h_net_bp:.1f})")
    if exec_mode == "TT" and dom_interval_hours == 4 and s_now_bp < 100.0:
        return LockedTwapDecision(False, "REQUIRE_MT_FOR_4H_BELOW_100BP")
    return LockedTwapDecision(True, "OK_LOCKED_TWAP_V23", "MT" if (dom_interval_hours == 4 and s_now_bp < 100.0) else exec_mode, guard_anchor, guard_m)


def evaluate_dex_zero_fee_pulse_gate(
    *,
    asset: str,
    max_bbo_full_bp: float,
    min_depth20_u: float,
    s_sync_close_bp: float,
    s_sync_open_bp: float,
    f_rt_eff_bp: float,
    abs_p50_24h_bp: float,
    th_bp: float = 25.0,
) -> tuple[bool, str]:
    """W4 杀手锏② 紧盘 BBO<=6bp + depth20>=20k + G85 + gap<=15bp 准入硬闸。"""
    sym = asset.strip().upper()
    if sym in LIGHTER_WIDE_BBO_BANNED_ASSETS or sym in DELISTED_AND_CONFLICT_BLACKLIST:
        return False, f"BLOCK_BANNED_ASSET({sym})"
    if max_bbo_full_bp > 6.0 or min_depth20_u < 20_000.0:
        return False, "BLOCK_WIDE_BBO_OR_THIN_DEPTH20"
    if abs_p50_24h_bp > 25.0:
        return False, "BLOCK_DRIFTED_P50"
    if s_sync_close_bp < max(th_bp, f_rt_eff_bp + 6.0):
        return False, "BLOCK_SIGNAL_BELOW_THRESHOLD"
    if s_sync_open_bp < max(0.85 * th_bp, f_rt_eff_bp + 4.0) or abs(s_sync_open_bp - s_sync_close_bp) > 15.0:
        return False, "BLOCK_G85_OR_OPEN_GAP"
    return True, "OK_DEX_ZERO_FEE_PULSE"


def run_module_selftest() -> bool:
    b1 = estimate_locked_period_funding_bp(exchange="bybit", interval_hours=1, twap_premium_bp=80.0)
    n1 = estimate_locked_period_funding_bp(exchange="binance", interval_hours=1, twap_premium_bp=80.0)
    assert b1 > 60.0 and n1 < 20.0
    assert not evaluate_unpriced_locked_twap(
        market_pair_type="FF", is_pure_crypto=True, min_vol_24h_usdt=1_000_000.0,
        dom_interval_hours=8, minutes_to_settle=15.0, net_fr_pred_bp=80.0, s_now_bp=60.0, lindy_streak_k=4,
    ).allowed
    assert not evaluate_unpriced_locked_twap(
        market_pair_type="FF", is_pure_crypto=True, min_vol_24h_usdt=1_000_000.0,
        dom_interval_hours=4, opp_interval_hours=1, minutes_to_settle=30.0, net_fr_pred_bp=80.0, s_now_bp=60.0, lindy_streak_k=4,
    ).allowed
    d_ok = evaluate_unpriced_locked_twap(
        market_pair_type="FF", is_pure_crypto=True, min_vol_24h_usdt=1_000_000.0,
        dom_interval_hours=4, opp_interval_hours=4, minutes_to_settle=30.0, net_fr_pred_bp=70.0, s_now_bp=55.0, lindy_streak_k=4,
    )
    assert d_ok.allowed and d_ok.aftershock_guard_anchor == "T_settle + 90m"
    assert evaluate_unpriced_locked_twap(
        market_pair_type="FF", is_pure_crypto=True, min_vol_24h_usdt=1_000_000.0,
        dom_interval_hours=1, opp_interval_hours=1, minutes_to_settle=13.0, net_fr_pred_bp=55.0, s_now_bp=25.0, lindy_streak_k=3,
    ).allowed is True
    assert evaluate_unpriced_locked_twap(
        market_pair_type="FF", is_pure_crypto=True, min_vol_24h_usdt=1_000_000.0,
        dom_interval_hours=1, opp_interval_hours=1, minutes_to_settle=18.0, net_fr_pred_bp=55.0, s_now_bp=25.0, lindy_streak_k=3,
    ).reason == "OUTSIDE_1H_WINDOW_12_15M"
    assert "IP" in DELISTED_AND_CONFLICT_BLACKLIST
    assert not evaluate_dex_zero_fee_pulse_gate(
        asset="IP", max_bbo_full_bp=2.0, min_depth20_u=50000.0, s_sync_close_bp=40.0, s_sync_open_bp=38.0, f_rt_eff_bp=15.0, abs_p50_24h_bp=5.0,
    )[0]
    assert not evaluate_dex_zero_fee_pulse_gate(
        asset="APEX", max_bbo_full_bp=95.9, min_depth20_u=27800.0, s_sync_close_bp=40.0, s_sync_open_bp=38.0, f_rt_eff_bp=15.0, abs_p50_24h_bp=5.0,
    )[0]
    return True

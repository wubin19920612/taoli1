"""#T068 结构埋伏池全量单元测试（严格覆盖 G-01 ~ G-11 硬断言）。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from math import tanh
import time
from types import SimpleNamespace

import aiosqlite
import pytest

from app.models.market import MarketSnapshot, MarketType
from app.models.settings import BigSpreadMute, RiskSettings
from app.models.structural_ambush import (
    AmbushLegView,
    AmbushPairItem,
    AmbushPairLegsView,
    AmbushPlanView,
    AmbushStepOpenPrefill,
    AmbushStepOpenTier,
)
from app.runtime import cache_census
from app.services.astro_drafts import build_authoritative_paused_pair
from app.services.structural_ambush import (
    BUCKET_SECONDS,
    WINDOW_BUCKETS,
    LegCrackContext,
    StructuralAmbushService,
    _OutcomeRolling,
    analyze_multi_wave_and_censoring,
    compute_plan_a_prem_score,
    compute_plan_b_prem_score,
    compute_plan_b_tiers_and_close,
    detect_hl_empirical_soft_cap,
    evaluate_cap_mismatch,
    evaluate_interval_asymmetry,
    evaluate_plan_a_core,
    full_time_quantile,
    resolve_index_split_and_premiums,
    validate_and_build_draft_prefill,
)


def _now() -> datetime:
    return datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)


# ======================================================================
# G-01: CAP_MISMATCH + HL_EMPIRICAL_SOFT_CAP + PROTOCOL_CEILING + Lighter
# ======================================================================


def test_g01_cap_mismatch_cex_hl_soft_cap_protocol_ceiling_and_lighter() -> None:
    # 1) Gate 4h 2% (0.5%/h) vs BN 1h 2% (2.0%/h) -> R=4 命中
    gate_4h = LegCrackContext(exchange="gate", interval_h=4, cap_pct=2.0, floor_pct=-2.0, bound_hit_72h=True)
    bn_1h = LegCrackContext(exchange="binance", interval_h=1, cap_pct=2.0, floor_pct=-2.0)
    crack, meta = evaluate_cap_mismatch(gate_4h, bn_1h)
    assert crack is not None and crack.kind == "CAP_MISMATCH"
    assert meta["ratio"] == pytest.approx(4.0, abs=0.01)
    assert meta["slow_side"] == "x" and meta["fast_side"] == "y"

    # 2) BN 8h 0.75% (0.09375%/h) vs OKX 4h 0.375% (0.09375%/h) -> R=1 不命中
    bn_8h = LegCrackContext(exchange="binance", interval_h=8, cap_pct=0.75, floor_pct=-0.75)
    okx_4h = LegCrackContext(exchange="okx", interval_h=4, cap_pct=0.375, floor_pct=-0.375)
    crack_eq, _ = evaluate_cap_mismatch(bn_8h, okx_4h)
    assert crack_eq is None

    # 3) HL 实证软封顶 0.50%/1h：溢价 -8% -> unclamped ≈ -1.0%/1h >= 1.35*0.50，且实测钉死 -0.50%
    hl_samples = ((100, -8.0, -0.50), (101, -9.2, -0.498), (102, -7.5, -0.502))
    hit_soft, soft_val = detect_hl_empirical_soft_cap(hl_samples)
    assert hit_soft is True and soft_val == pytest.approx(0.50, abs=0.005)

    # HL 软顶 0.50%/h vs BN 1h ±2% -> HL 判 slow、sub_kind=HL_SOFT_CAP_PINNED_VS_CEX
    hl_soft = LegCrackContext(exchange="hyperliquid", interval_h=1, cap_pct=4.0, hl_soft_cap_samples=hl_samples, bound_hit_72h=True)
    crack_hl_bn, meta_hl_bn = evaluate_cap_mismatch(hl_soft, bn_1h)
    assert crack_hl_bn is not None and crack_hl_bn.sub_kind == "HL_SOFT_CAP_PINNED_VS_CEX"
    assert meta_hl_bn["x_cap_source"] == "HL_EMPIRICAL_SOFT_CAP"
    assert meta_hl_bn["slow_side"] == "x" and meta_hl_bn["fast_side"] == "y"

    # HL 软顶 0.50%/h vs Gate 4h ±2% (0.50%/h) -> R=1.0 撤销假裂纹！
    crack_hl_gate, _ = evaluate_cap_mismatch(hl_soft, gate_4h)
    assert crack_hl_gate is None

    # 4) 未命中软顶的 HL (PROTOCOL_CEILING)：对侧未逼近封顶不激活；逼近 >=0.75*cap 时激活且 G_A,stress 保守封顶
    hl_proto = LegCrackContext(exchange="hyperliquid", interval_h=1, cap_pct=4.0, peak72h_abs_hourly_pct=0.40)
    gate_calm = LegCrackContext(exchange="gate", interval_h=4, cap_pct=0.50, funding_rate_pct=-0.10)
    crack_calm, _ = evaluate_cap_mismatch(hl_proto, gate_calm)
    assert crack_calm is None

    gate_pin = LegCrackContext(exchange="gate", interval_h=4, cap_pct=0.50, funding_rate_pct=-0.42)
    crack_pin, meta_pin = evaluate_cap_mismatch(hl_proto, gate_pin)
    assert crack_pin is not None and crack_pin.sub_kind == "HL_UNCAPPED_VS_CEX_PINNED"
    assert meta_pin["hl_stress_cap_h"] == pytest.approx(0.50, abs=0.01)  # 保守封顶，绝不按 4.0

    # 5) Lighter 零命中零报错
    lighter = LegCrackContext(exchange="lighter", interval_h=1, cap_pct=None)
    crack_lt, meta_lt = evaluate_cap_mismatch(lighter, bn_1h)
    assert crack_lt is None and meta_lt["x_cap_source"] == "MISSING"

    # 6) 慢腿扩顶 ×0.5、快腿扩顶不减
    gate_exp = LegCrackContext(exchange="gate", interval_h=4, cap_pct=2.0, floor_pct=-2.0, bound_hit_72h=True, cap_expanded=True)
    bn_exp = LegCrackContext(exchange="binance", interval_h=1, cap_pct=2.0, floor_pct=-2.0, cap_expanded=True)
    c_base, _ = evaluate_cap_mismatch(gate_4h, bn_1h)
    c_slow_exp, _ = evaluate_cap_mismatch(gate_exp, bn_1h)
    c_fast_exp, _ = evaluate_cap_mismatch(gate_4h, bn_exp)
    assert c_base and c_slow_exp and c_fast_exp
    assert c_slow_exp.score == pytest.approx(c_base.score * 0.5, abs=0.05)
    assert c_fast_exp.score >= c_base.score


# ======================================================================
# G-02: INTERVAL_ASYMMETRY
# ======================================================================


def test_g02_interval_asymmetry_all_branches_and_keyword_match_symbol() -> None:
    now = _now()
    # 1) ASTER_STUCK_1H = 20
    c_stuck, _ = evaluate_interval_asymmetry(
        LegCrackContext(exchange="aster", interval_h=1, phase="STUCK_1H_LAG_BN"),
        LegCrackContext(exchange="binance", interval_h=4, phase="STABLE"),
        symbol="TESTUSDT",
        now=now,
    )
    assert c_stuck is not None and c_stuck.sub_kind == "ASTER_STUCK_1H" and c_stuck.score == 20.0

    # 2) Gate empirical 锁 = 18
    c_emp, m_emp = evaluate_interval_asymmetry(
        LegCrackContext(exchange="gate", interval_h=4, high_bind_settles_72h=2, ever_escalated_72h=False),
        LegCrackContext(exchange="binance", interval_h=1),
        symbol="BTWUSDT",
        now=now,
    )
    assert c_emp is not None and c_emp.sub_kind == "GATE_LOCKED_4H_VS_FAST" and c_emp.score == 18.0
    assert m_emp["x_lock_kind"] == "empirical"

    # 3) Gate announced 锁：严格验证 match_symbol 仅 1 个位置参数 + 全关键字调用
    called_kwargs: list[dict] = []

    class StrictRuleIndex:
        def match_symbol(self, symbol, *, buy_exchange="", sell_exchange="", buy_raw_symbol=None, sell_raw_symbol=None, now=None):
            called_kwargs.append({"symbol": symbol, "buy_exchange": buy_exchange, "sell_exchange": sell_exchange})
            return [SimpleNamespace(exchange="gate", target_interval_hours=4)]

    c_ann, m_ann = evaluate_interval_asymmetry(
        LegCrackContext(exchange="gate", interval_h=4, raw_symbol="BTW_USDT"),
        LegCrackContext(exchange="binance", interval_h=1, raw_symbol="BTWUSDT"),
        symbol="BTWUSDT",
        funding_rule_index=StrictRuleIndex(),
        now=now,
    )
    assert c_ann is not None and c_ann.score == 18.0 and m_ann["x_lock_kind"] == "announced"
    assert len(called_kwargs) == 1 and called_kwargs[0]["buy_exchange"] == "gate"

    # 4) 静态 4h/8h 死鱼 = 0
    c_dead, _ = evaluate_interval_asymmetry(
        LegCrackContext(exchange="gate", interval_h=4),
        LegCrackContext(exchange="binance", interval_h=8),
        symbol="DEADUSDT",
        now=now,
    )
    assert c_dead is None

    # 5) HL 1h vs 4h 无活证据 = 0；有活证据 (n72>=3) = 8
    c_hl_no_ev, _ = evaluate_interval_asymmetry(
        LegCrackContext(exchange="hyperliquid", interval_h=1),
        LegCrackContext(exchange="gate", interval_h=4),
        symbol="HLUSDT",
        w_bind_slow=0.4,
        waves_72h=1,
        now=now,
    )
    assert c_hl_no_ev is None

    c_hl_ev, _ = evaluate_interval_asymmetry(
        LegCrackContext(exchange="hyperliquid", interval_h=1),
        LegCrackContext(exchange="gate", interval_h=4),
        symbol="HLUSDT",
        w_bind_slow=0.4,
        waves_72h=4,
        now=now,
    )
    assert c_hl_ev is not None and c_hl_ev.sub_kind == "STATIC_FAST_SPLIT" and c_hl_ev.score == 8.0


# ======================================================================
# G-03: 多波滞回 / 离线 / Top-100 挤占 / 地板抬升
# ======================================================================


def test_g03_multi_wave_offline_top100_crowding_and_floor_rising() -> None:
    v_all = [1] * WINDOW_BUCKETS
    n_all = [10] * WINDOW_BUCKETS
    th_all = [0.50] * WINDOW_BUCKETS

    # 1) 合成 43 波真震荡（每波间隔 16 桶，中含明确地板回落）
    rb_43: dict[int, tuple[float, int]] = {}
    for k in range(43):
        b = 10 + k * 18
        if b + 2 < WINDOW_BUCKETS:
            rb_43[b] = (2.8 + (k % 3) * 0.4, 2)
    st_43 = analyze_multi_wave_and_censoring(
        route_buckets=rb_43, global_online=v_all, global_ticks=n_all, global_theta_pct=th_all
    )
    assert st_43.waves_72h == 43 and st_43.rev_ratio >= 0.95 and not st_43.floor_rising_veto and st_43.score_wave > 14.0

    # 2) 离线 20m (4 桶) 不闭合波：只在桶 10 和桶 20 有高峰，中间 11..19 全部 V=0（离线）-> 仅 1 波而非 2 波
    v_off = list(v_all)
    for b in range(11, 20):
        v_off[b] = 0
    st_off = analyze_multi_wave_and_censoring(
        route_buckets={10: (2.2, 2), 20: (2.5, 2)}, global_online=v_off, global_ticks=n_all, global_theta_pct=th_all
    )
    assert st_off.waves_72h == 1

    # 3) Top-100 挤占桶 (theta_b > 0.50) 不闭合波
    th_crowd = list(th_all)
    for b in range(11, 20):
        th_crowd[b] = 0.85
    st_crowd = analyze_multi_wave_and_censoring(
        route_buckets={10: (2.2, 2), 20: (2.5, 2)}, global_online=v_all, global_ticks=n_all, global_theta_pct=th_crowd
    )
    assert st_crowd.waves_72h == 1

    # 4) 地板抬升（最近 3 个 12h 窗最小值严格递增 0.6 -> 0.9 -> 1.3 >= 1.0）-> 一票否决
    rb_rise: dict[int, tuple[float, int]] = {}
    for b in range(WINDOW_BUCKETS - 432, WINDOW_BUCKETS - 288):
        rb_rise[b] = (0.65, 10)
    for b in range(WINDOW_BUCKETS - 288, WINDOW_BUCKETS - 144):
        rb_rise[b] = (0.95, 10)
    for b in range(WINDOW_BUCKETS - 144, WINDOW_BUCKETS):
        rb_rise[b] = (1.35, 10)
    st_rise = analyze_multi_wave_and_censoring(
        route_buckets=rb_rise, global_online=v_all, global_ticks=n_all, global_theta_pct=th_all
    )
    assert st_rise.floor_rising_veto is True and st_rise.score_wave == 0.0


# ======================================================================
# G-04 & G-05: prem_edge 算例与指数劈叉/中位锚降级
# ======================================================================


def test_g04_g05_prem_edge_examples_and_index_split_degradation() -> None:
    # A-1: E = +0.50, gamma=1.0, g_a_stress=0 -> ≈ 20*tanh(0.5/0.6) ≈ 13.7
    s_a1 = compute_plan_a_prem_score(prem_edge_pct=0.50, delta_idx_pct=0.05, gamma=1.0, g_a_stress_pct=0.0)
    assert s_a1 == pytest.approx(20.0 * tanh(0.50 / 0.60), abs=0.1)

    # A-2: E = -2.30 -> 封顶 -25
    s_a2 = compute_plan_a_prem_score(prem_edge_pct=-2.30, delta_idx_pct=0.05, gamma=1.0, g_a_stress_pct=0.0)
    assert s_a2 == -25.0

    # A-3 镜像正溢价 E = +0.60 -> 正向奖励
    s_a3 = compute_plan_a_prem_score(prem_edge_pct=0.60, delta_idx_pct=0.05, gamma=1.0, g_a_stress_pct=0.0)
    assert s_a3 > 14.0

    # B-3: E=+7%, C_h=-0.30%/h (4h G_B=-1.20%), T2=2.5, close=0.5 -> edge=2.0, -0.5*edge=-1.0 >= -1.20 -> B 否决！
    _, rho_b3, veto_b3, _ = compute_plan_b_prem_score(
        prem_edge_pct=7.0, current_spread_pct=7.0, delta_idx_pct=0.05, t2_pct=2.5, close_pct=0.5, s_peak_6h=None, carry_gain_b_pct=-1.20
    )
    assert veto_b3 is True and rho_b3 == pytest.approx(1.0)

    # B-4: s=2.0%, E=0.2% -> rho=0.1 < 0.4 -> B 否决！
    _, rho_b4, veto_b4, _ = compute_plan_b_prem_score(
        prem_edge_pct=0.20, current_spread_pct=2.0, delta_idx_pct=0.10, t2_pct=2.5, close_pct=0.5, s_peak_6h=None, carry_gain_b_pct=0.0
    )
    assert veto_b4 is True and rho_b4 == pytest.approx(0.10, abs=0.01)

    # G-05: Δ_idx=0.30 收缩；Δ_idx>=0.50 -> S_prem=0；unavailable -> A NEUTRAL_WAIT、B 无预填
    s_shrink = compute_plan_a_prem_score(prem_edge_pct=0.50, delta_idx_pct=0.30, gamma=1.0, g_a_stress_pct=0.0)
    assert 0.0 < s_shrink < s_a1
    s_zero = compute_plan_a_prem_score(prem_edge_pct=0.50, delta_idx_pct=0.55, gamma=1.0, g_a_stress_pct=0.0)
    assert s_zero == 0.0

    _, _, _, src_unavail, sev_unavail = resolve_index_split_and_premiums(
        prem_l=None, prem_s=None, index_l=None, index_s=None, peer_cex_norm_indices=()
    )
    assert src_unavail == "unavailable" and sev_unavail is False
    prefill_b, _, _ = validate_and_build_draft_prefill(
        symbol="TESTUSDT", plan_kind="B", buy_exchange="gate", sell_exchange="binance",
        buy_market_type="future", sell_market_type="future", buy_raw_symbol="TEST_USDT", sell_raw_symbol="TESTUSDT",
        buy_hl_dex=None, sell_hl_dex=None, open_spread_pct=2.5, close_spread_pct=0.5,
        disable_close=False, strategy_intent="SPREAD_REVERSION", prem_source="unavailable",
    )
    assert prefill_b is None


# ======================================================================
# G-06: 剧本 A 中性三门禁、负门票 -0.30/-0.80、EV=+0.57、5 类失效
# ======================================================================


def test_g06_plan_a_neutral_negative_ticket_ev_and_five_invalidations() -> None:
    fast = LegCrackContext(exchange="binance", interval_h=1, cap_pct=2.0)
    slow = LegCrackContext(exchange="gate", interval_h=4, cap_pct=2.0)

    # 中性三门禁分别触发 NEUTRAL_WAIT
    r_m = evaluate_plan_a_core(
        symbol="BTWUSDT", has_structural_crack=True, fast_leg=fast, slow_leg=slow,
        fast_cap_h=2.0, slow_cap_h=0.5, fast_prem=-0.10, slow_prem=-0.10, delta_idx_pct=0.05,
        prem_source="native", bid_s=100.0, ask_l=100.0, cost_rt_pct=0.20, peaks_pct=[4.0], carry_h_a=0.05,
    )
    assert r_m["status"] == "NEUTRAL_WAIT"

    r_opp = evaluate_plan_a_core(
        symbol="BTWUSDT", has_structural_crack=True, fast_leg=fast, slow_leg=slow,
        fast_cap_h=2.0, slow_cap_h=0.5, fast_prem=-0.80, slow_prem=+0.20, delta_idx_pct=0.05,
        prem_source="native", bid_s=100.0, ask_l=100.0, cost_rt_pct=0.20, peaks_pct=[4.0], carry_h_a=0.05,
    )
    assert r_opp["status"] == "NEUTRAL_WAIT"

    r_carry = evaluate_plan_a_core(
        symbol="BTWUSDT", has_structural_crack=True, fast_leg=fast, slow_leg=slow,
        fast_cap_h=2.0, slow_cap_h=0.5, fast_prem=-0.80, slow_prem=-0.30, delta_idx_pct=0.05,
        prem_source="native", bid_s=100.0, ask_l=100.0, cost_rt_pct=0.20, peaks_pct=[4.0], carry_h_a=-0.03,
    )
    assert r_carry["status"] == "NEUTRAL_WAIT"

    # 拍板冻结 #1 负门票：S_exec = -0.30% -> open = -0.35%, disable_close=True, REVERSE_FUNDING_CAPTURE
    # EV 算例验证（p_hit=0.6, gross=2.15, cost=0.24, stop=0.80, carry_h=-0.02 * 8h=0.16 => EV=+0.57）
    peaks_60pct = [4.2, 4.2, 4.2, 4.2, 4.2, 4.2, 1.0, 1.0, 1.0, 1.0]  # med≈4.17 -> close_a≈-2.50, p_hit=0.6
    r_neg = evaluate_plan_a_core(
        symbol="BTWUSDT", has_structural_crack=True, fast_leg=fast, slow_leg=slow,
        fast_cap_h=2.0, slow_cap_h=0.5, fast_prem=-0.80, slow_prem=-0.30, delta_idx_pct=0.05,
        prem_source="native", bid_s=99.70, ask_l=100.0, cost_rt_pct=0.24, peaks_pct=peaks_60pct, carry_h_a=-0.02,
    )
    assert r_neg["status"] == "READY" and r_neg["executable"] is True
    assert r_neg["open_a"] == pytest.approx(-0.35, abs=0.01)
    assert r_neg["disable_close"] is True
    assert r_neg["strategy_intent"] == "REVERSE_FUNDING_CAPTURE"
    assert r_neg["negative_ticket"] is True and r_neg["negative_ticket_warning"]
    assert r_neg["ev_a"] == pytest.approx(0.57, abs=0.03)

    # S_exec = -0.80% < -0.65% -> COST_TOO_HIGH
    r_too_neg = evaluate_plan_a_core(
        symbol="BTWUSDT", has_structural_crack=True, fast_leg=fast, slow_leg=slow,
        fast_cap_h=2.0, slow_cap_h=0.5, fast_prem=-0.80, slow_prem=-0.30, delta_idx_pct=0.05,
        prem_source="native", bid_s=99.20, ask_l=100.0, cost_rt_pct=0.24, peaks_pct=peaks_60pct, carry_h_a=0.01,
    )
    assert r_too_neg["status"] == "COST_TOO_HIGH" and r_too_neg["executable"] is False

    # 5 类失效分别触发 INVALIDATED
    for kw in (
        {"polarity_reversed_3m": True},
        {"crack_healed": True},
        {"delta_idx_jump_pct": 0.35},
        {"time_stop_hit": True},
        {"current_s_a_pct": 1.20},
    ):
        r_inv = evaluate_plan_a_core(
            symbol="BTWUSDT", has_structural_crack=True, fast_leg=fast, slow_leg=slow,
            fast_cap_h=2.0, slow_cap_h=0.5, fast_prem=-0.80, slow_prem=-0.30, delta_idx_pct=0.05,
            prem_source="native", bid_s=100.20, ask_l=100.0, cost_rt_pct=0.20, peaks_pct=[4.5, 4.5, 4.5],
            carry_h_a=0.02, **kw,
        )
        assert r_inv["status"] == "INVALIDATED" and r_inv["invalidation"].state == "invalidated"


# ======================================================================
# G-07 & G-08: 剧本 B 分位反演、3 档 stepOpen、清仓 3 分支、毒标、dry-run
# ======================================================================


def test_g07_g08_plan_b_quantiles_tiers_toxic_hl_drop_and_dry_run_prefill() -> None:
    # 1) 时间分位反演：alpha=0.30 -> p=0.90 映射条件 P66.7；p=0.50 <= 0.70 返回删失
    cond = [float(i) for i in range(1, 101)]  # 1..100
    q90, cens90 = full_time_quantile(cond, alpha=0.30, p=0.90)
    assert cens90 is False and q90 == pytest.approx(67.0, abs=0.5)
    q50, cens50 = full_time_quantile(cond, alpha=0.30, p=0.50)
    assert cens50 is True and q50 is None

    # 2) 三档单调 <= Winsorize 最大峰 + close_basis 三分支
    peaks = [(100 + i * 50, v) for i, v in enumerate([2.0, 2.5, 3.0, 3.5, 4.0, 12.0])]  # 孤立针 12 -> Winsorize 至 6.4
    tiers_c, close_c, basis_c, step_c = compute_plan_b_tiers_and_close(
        peaks=peaks, cond_spreads=[1.0, 2.0, 3.0], alpha=0.30, tau=0.0, cost_rt_pct=0.20, carry_gain_b_pct=0.0
    )
    assert basis_c == "censor_floor" and close_c == 0.50
    assert len(tiers_c) == 3
    assert tiers_c[0].open_pct < tiers_c[1].open_pct < tiers_c[2].open_pct <= 6.4
    assert step_c is not None and sum(t.weight_pct for t in step_c.tiers) == pytest.approx(100.0)

    _, close_live, basis_live, _ = compute_plan_b_tiers_and_close(
        peaks=peaks, cond_spreads=[1.0, 2.0, 3.0], alpha=0.30, tau=0.0, cost_rt_pct=0.20, carry_gain_b_pct=0.0,
        live_troughs=[0.20] * 15, live_ring_hours=24.0,
    )
    assert basis_live == "live" and 0.15 <= close_live <= 0.60

    _, close_fq, basis_fq, _ = compute_plan_b_tiers_and_close(
        peaks=peaks, cond_spreads=[0.8, 1.0, 1.2, 1.5, 2.0], alpha=0.80, tau=0.0, cost_rt_pct=0.20, carry_gain_b_pct=0.0,
    )
    assert basis_fq == "full_quantile" and close_fq < tiers_c[1].open_pct

    # 3) 毒路线 n>=3 (approx=1 半权)
    ost = _OutcomeRolling("rk", "BTWUSDT")
    ost.observe(pnl_end=-1.2, mae_pct=-2.0, mfe_pct=0.2, funding_realized=-0.8, approx=0, late_s=10)
    ost.observe(pnl_end=-1.1, mae_pct=-2.0, mfe_pct=0.2, funding_realized=-0.8, approx=0, late_s=10)
    ost.observe(pnl_end=-1.5, mae_pct=-2.5, mfe_pct=0.1, funding_realized=-0.9, approx=1, late_s=1200)  # late_s>900 剔除
    t2, _ = ost.evaluate_toxic()
    assert t2.flag is False  # 仅 n=2 未达 n>=3
    ost.observe(pnl_end=-1.1, mae_pct=-2.1, mfe_pct=0.2, funding_realized=-0.8, approx=1, late_s=100)  # +0.5 -> 2.5
    ost.observe(pnl_end=-1.1, mae_pct=-2.1, mfe_pct=0.2, funding_realized=-0.8, approx=1, late_s=100)  # +0.5 -> 3.0
    t3, _ = ost.evaluate_toxic(alt_safe_hint="BTWUSDT|gate:future->binance:future|FF")
    assert t3.flag is True and t3.prefill_blocked is True and t3.alt_safe_route_hint is not None

    # 4) G-08 预填契约 dry-run：剧本 A 负门票 & 剧本 B 3 档 stepOpen（严格无 stepClose）
    pref_a, _, err_a = validate_and_build_draft_prefill(
        symbol="BTWUSDT", plan_kind="A", buy_exchange="binance", sell_exchange="gate",
        buy_market_type="future", sell_market_type="future", buy_raw_symbol="BTWUSDT", sell_raw_symbol="BTW_USDT",
        buy_hl_dex=None, sell_hl_dex=None, open_spread_pct=-0.35, close_spread_pct=-2.50,
        disable_close=True, strategy_intent="REVERSE_FUNDING_CAPTURE",
    )
    assert err_a is None and pref_a is not None
    assert pref_a["card_variant"] == "non_gc"
    assert pref_a["disable_close"] is True and pref_a["strategy_intent"] == "REVERSE_FUNDING_CAPTURE"

    pref_b, step_b, err_b = validate_and_build_draft_prefill(
        symbol="BTWUSDT", plan_kind="B", buy_exchange="gate", sell_exchange="binance",
        buy_market_type="future", sell_market_type="future", buy_raw_symbol="BTW_USDT", sell_raw_symbol="BTWUSDT",
        buy_hl_dex=None, sell_hl_dex=None, open_spread_pct=tiers_c[1].open_pct, close_spread_pct=0.50,
        disable_close=False, strategy_intent="SPREAD_REVERSION",
        step_open_prefill=step_c, max_peak_pct=6.4,
    )
    assert err_b is None and pref_b is not None and step_b is not None
    pair_step, errs_step = build_authoritative_paused_pair(
        pair_type="FF", pair_name="BTW", buy_exchange="gate", sell_exchange="binance",
        card_variant="non_gc", open_spread_pct=step_b.tiers[0].open_pct, close_spread_pct=0.50,
        max_trade_usdt=300, min_notional=15, max_notional=50, leverage=3,
        step_open=[t.model_dump() for t in step_b.tiers],
    )
    assert errs_step == () and pair_step is not None
    assert pair_step["status"] is False and pair_step["disableOpen"] is True and pair_step["disableClose"] is False
    assert len(pair_step["stepOpen"]) == 3 and pair_step["stepClose"] == []
    assert [t["limit"] for t in pair_step["stepOpen"]] == [90, 180, 300]

    # 5) HL 缺映射行被丢弃且绝不产生 hl:?
    svc = StructuralAmbushService(app_state=SimpleNamespace())
    assert svc._resolve_history_route_key(
        opp_id="deadbeef12345678", symbol="NVDAUSDT", pair_type="FF",
        buy_ex="hyperliquid", buy_mt="future", sell_ex="gate", sell_mt="future",
    ) is None


# ======================================================================
# G-09: #T064 按剧本方向独立屏蔽与 hl:<dex> 区分
# ======================================================================


def test_g09_t064_per_plan_direction_mute_and_hl_dex() -> None:
    now = _now()
    item = AmbushPairItem(
        pair_key="BTWUSDT|binance:future--gate:future",
        symbol="BTWUSDT",
        legs=AmbushPairLegsView(
            x=AmbushLegView(exchange="binance", raw_symbol="BTWUSDT"),
            y=AmbushLegView(exchange="gate", raw_symbol="BTW_USDT"),
        ),
        plan_a=AmbushPlanView(
            route_key="BTWUSDT|binance:future->gate:future|FF",
            buy_token="binance", sell_token="gate", status="READY", executable=True,
            draft_prefill={"symbol": "BTWUSDT"},
        ),
        plan_b=AmbushPlanView(
            route_key="BTWUSDT|gate:future->binance:future|FF",
            buy_token="gate", sell_token="binance", status="READY", executable=True,
            draft_prefill={"symbol": "BTWUSDT"},
        ),
        score=80.0,
    )
    svc = StructuralAmbushService(app_state=SimpleNamespace(), now_fn=lambda: now)
    svc._hydrated = True
    svc._board = (item,)

    # 仅屏蔽 binance -> gate（单向）-> A 禁、B 存活
    rs_one = RiskSettings(
        big_spread_alert_mutes=[
            BigSpreadMute(
                symbol="BTWUSDT",
                buy_exchange="binance",
                sell_exchange="gate",
                both_directions=False,
                until=now + timedelta(hours=24),
            )
        ]
    )
    b1 = svc.get_board(risk_settings=rs_one, now_dt=now)
    assert len(b1.items) == 1 and b1.summary.muted_hidden == 0
    assert b1.items[0].plan_a.status == "MUTED_DIRECTION" and b1.items[0].plan_a.executable is False
    assert b1.items[0].plan_b.status == "READY" and b1.items[0].plan_b.executable is True

    # 双向屏蔽 -> 整对出列且 muted_hidden=1
    rs_both = RiskSettings(
        big_spread_alert_mutes=[
            BigSpreadMute(
                symbol="BTWUSDT",
                buy_exchange="binance",
                sell_exchange="gate",
                both_directions=True,
                until=now + timedelta(hours=24),
            )
        ]
    )
    b2 = svc.get_board(risk_settings=rs_both, now_dt=now)
    assert len(b2.items) == 0 and b2.summary.muted_hidden == 1

    # hl:<dex> 精确区分：屏蔽 hyperliquid:xyz 不误伤 hyperliquid:main
    item_hl_main = AmbushPairItem(
        pair_key="NVDAUSDT|gate:future--hl::future",
        symbol="NVDAUSDT",
        legs=AmbushPairLegsView(
            x=AmbushLegView(exchange="gate", raw_symbol="NVDA_USDT"),
            y=AmbushLegView(exchange="hyperliquid", hl_dex="main", raw_symbol="NVDA"),
        ),
        plan_a=AmbushPlanView(route_key="NVDAUSDT|hl::future->gate:future|FF", buy_token="hl:", sell_token="gate", status="READY", executable=True, draft_prefill={"symbol": "NVDAUSDT"}),
        plan_b=AmbushPlanView(route_key="NVDAUSDT|gate:future->hl::future|FF", buy_token="gate", sell_token="hl:", status="READY", executable=True, draft_prefill={"symbol": "NVDAUSDT"}),
        score=75.0,
    )
    item_hl_xyz = AmbushPairItem(
        pair_key="NVDAUSDT|gate:future--hl:xyz:future",
        symbol="NVDAUSDT",
        legs=AmbushPairLegsView(
            x=AmbushLegView(exchange="gate", raw_symbol="NVDA_USDT"),
            y=AmbushLegView(exchange="hyperliquid", hl_dex="xyz", raw_symbol="xyz:NVDA"),
        ),
        plan_a=AmbushPlanView(route_key="NVDAUSDT|hl:xyz:future->gate:future|FF", buy_token="hl:xyz", sell_token="gate", status="READY", executable=True, draft_prefill={"symbol": "NVDAUSDT"}),
        plan_b=AmbushPlanView(route_key="NVDAUSDT|gate:future->hl:xyz:future|FF", buy_token="gate", sell_token="hl:xyz", status="READY", executable=True, draft_prefill={"symbol": "NVDAUSDT"}),
        score=75.0,
    )
    svc._board = (item_hl_main, item_hl_xyz)
    rs_hl_xyz = RiskSettings(
        big_spread_alert_mutes=[
            BigSpreadMute(
                symbol="NVDAUSDT",
                buy_exchange="hyperliquid:xyz",
                sell_exchange="gate",
                both_directions=True,
                until=now + timedelta(hours=24),
            )
        ]
    )
    b3 = svc.get_board(risk_settings=rs_hl_xyz, now_dt=now)
    assert len(b3.items) == 1 and b3.items[0].pair_key == item_hl_main.pair_key
    assert b3.summary.muted_hidden == 1


# ======================================================================
# G-10: 性能、事件循环延迟 <50ms、作废过滤、census 8 路径全登记且热路径 0 SQL
# ======================================================================


@pytest.mark.asyncio
async def test_g10_hydration_loop_latency_invalidation_and_cache_census() -> None:
    now = _now()
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            """
            CREATE TABLE opportunity_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                observed_at TEXT NOT NULL,
                opportunity_id TEXT NOT NULL,
                type TEXT NOT NULL,
                symbol TEXT NOT NULL,
                buy_exchange TEXT NOT NULL,
                buy_market_type TEXT NOT NULL,
                sell_exchange TEXT NOT NULL,
                sell_market_type TEXT NOT NULL,
                open_spread_scaled INTEGER NOT NULL,
                funding_rate_buy_scaled INTEGER,
                funding_rate_sell_scaled INTEGER,
                buy_funding_interval_hours INTEGER,
                sell_funding_interval_hours INTEGER
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE market_invalid_opportunities (
                opportunity_id TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                reason TEXT
            )
            """
        )
        # 插入 4000 条跨多路线历史 + 1 条被作废的假路线
        rows = []
        base_dt = now - timedelta(hours=24)
        for i in range(4000):
            ts = (base_dt + timedelta(minutes=(i % 240) * 5)).isoformat()
            sym = f"TOK{i % 200}USDT"
            rows.append((ts, f"opp-{i % 200}", "FF", sym, "gate", "future", "binance", "future", 25000, -1500, -4000, 4, 1))
        rows.append(((now - timedelta(hours=1)).isoformat(), "opp-invalid", "FF", "BADUSDT", "gate", "future", "binance", "future", 90000, 0, 0, 4, 1))
        await db.executemany(
            "INSERT INTO opportunity_history (observed_at, opportunity_id, type, symbol, buy_exchange, buy_market_type, sell_exchange, sell_market_type, open_spread_scaled, funding_rate_buy_scaled, funding_rate_sell_scaled, buy_funding_interval_hours, sell_funding_interval_hours) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        await db.execute(
            "INSERT INTO market_invalid_opportunities VALUES (?, ?, ?)",
            ("opp-invalid", now.isoformat(), "identity_collision"),
        )
        await db.commit()

        state = SimpleNamespace(db=db, snapshot_store=None)
        svc = StructuralAmbushService(app_state=state, now_fn=lambda: now)
        state.structural_ambush_service = svc

        # 并发心跳探针监测水合期间事件循环最大延迟
        max_lag_ms = 0.0
        done_evt = asyncio.Event()

        async def _probe():
            nonlocal max_lag_ms
            while not done_evt.is_set():
                t0 = time.perf_counter()
                await asyncio.sleep(0.01)
                lag = (time.perf_counter() - t0 - 0.01) * 1000.0
                if lag > max_lag_ms:
                    max_lag_ms = lag

        probe_task = asyncio.create_task(_probe())
        n_rows = await svc.hydrate_from_db(now=now)
        done_evt.set()
        await probe_task

        assert n_rows == 4000  # 作废行已被 NOT EXISTS 排除
        assert "BADUSDT|gate:future->binance:future|FF" not in svc._route_stats
        assert max_lag_ms < 50.0, f"event loop lag too high: {max_lag_ms:.1f}ms"

        # 验证 cache_census 新登记的 8 条路径全部存在且可统计
        for p in (
            "structural_ambush_service._route_stats",
            "structural_ambush_service._live_rings",
            "structural_ambush_service._outcome_stats",
            "structural_ambush_service._opp_route_map",
            "structural_ambush_service._board",
            "structural_ambush_service._cracks_by_route",
            "position_guardian._ambush_alert_states",
            "position_guardian._ambush_prev_anchor_state",
        ):
            assert p in cache_census.SERVICE_PATHS

        # 热路径 get_board 零 SQL（关闭 DB 后仍 O(1) 正常返回）
        await db.close()
        board = svc.get_board(now_dt=now)
        assert board.warming_up is False


@pytest.mark.asyncio
async def test_p1_1_rebuild_board_large_scale_zero_loop_stall() -> None:
    """Opus P1-1 压测：400 币 × 6 腿（6,000 无向对）+ 72h × 768 路由，验证单切片延迟远低于 1000ms 且路由 wave 缓存生效。"""
    from app.models.market import MarketSnapshot, MarketType
    from app.services.structural_ambush import MultiWaveStats

    now = _now()
    exchanges = ("binance", "bybit", "okx", "gate", "bitget", "hyperliquid")
    markets: list[MarketSnapshot] = []
    for sym_idx in range(400):
        sym = f"COIN{sym_idx}USDT"
        for ex_idx, ex in enumerate(exchanges):
            markets.append(
                MarketSnapshot(
                    exchange=ex,
                    symbol=sym,
                    base=f"COIN{sym_idx}",
                    raw_symbol=sym,
                    market_type=MarketType.FUTURE,
                    bid=100.0 + ex_idx * 0.02,
                    ask=100.05 + ex_idx * 0.02,
                    mark_price=100.02 + ex_idx * 0.02,
                    index_price=100.0,
                    volume_24h_usdt=2_500_000.0,
                    funding_rate_pct=0.01 * (ex_idx - 2),
                    funding_interval_hours=1 if ex == "hyperliquid" else (4 if ex == "gate" else 8),
                    funding_cap_pct=4.0 if ex == "hyperliquid" else 2.0,
                    premium_index_pct=0.05 * (ex_idx - 2),
                    timestamp=now,
                )
            )

    class FakeSnapshotStore:
        def get_all_markets(self):
            return markets

        def get_opportunities(self):
            return ()

    state = SimpleNamespace(db=None, snapshot_store=FakeSnapshotStore())
    svc = StructuralAmbushService(app_state=state, now_fn=lambda: now)

    # 预填 768 条 72h 历史路由（每条含 6 个独立波峰 + 清晰回落至 <0.50%，确保真实命中入池门槛）
    from app.services.structural_ambush import exchange_route_token

    cur_bucket = int(now.timestamp()) // 300
    for b in range(cur_bucket - 863, cur_bucket + 1):
        svc._global_grid.record_tick(b, tick_theta_pct=0.50)
    for r_idx in range(768):
        sym = f"COIN{r_idx % 400}USDT"
        b_ex = exchanges[r_idx % 5]
        s_ex = exchanges[(r_idx % 5) + 1]
        b_tok = exchange_route_token(b_ex)
        s_tok = exchange_route_token(s_ex)
        rk = f"{sym}|{b_tok}:future->{s_tok}:future|FF"
        rr = svc._get_or_create_route_rolling(rk, sym, "FF", b_tok, "future", s_tok, "future")
        for w in range(6):
            peak_b = cur_bucket - 780 + w * 120
            rr.observe(peak_b, 2.8, buy_funding_pct=0.01, sell_funding_pct=0.05, buy_iv=8, sell_iv=4)
            rr.observe(peak_b + 1, 2.4, buy_funding_pct=0.01, sell_funding_pct=0.05, buy_iv=8, sell_iv=4)
            rr.observe(peak_b + 20, 0.30, buy_funding_pct=0.01, sell_funding_pct=0.02, buy_iv=8, sell_iv=4)

    max_stall_ms = 0.0
    done = asyncio.Event()

    async def _stall_probe() -> None:
        nonlocal max_stall_ms
        while not done.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(0.005)
            lag = (time.perf_counter() - t0 - 0.005) * 1000.0
            if lag > max_stall_ms:
                max_stall_ms = lag

    probe = asyncio.create_task(_stall_probe())
    t_first0 = time.perf_counter()
    board1 = await svc.rebuild_board(now=now)
    t_first = time.perf_counter() - t_first0
    t_second0 = time.perf_counter()
    board2 = await svc.rebuild_board(now=now)
    t_second = time.perf_counter() - t_second0
    done.set()
    await probe

    assert len(board1) == 80
    assert len(board2) == len(board1)
    assert max_stall_ms < 250.0, f"rebuild_board stalled event loop for {max_stall_ms:.1f}ms (t1={t_first:.3f}s, t2={t_second:.3f}s)"
    assert t_second < t_first, f"expected wave cache speedup: second={t_second:.3f}s >= first={t_first:.3f}s"


def test_p1_2_and_p2_4_step_open_diff_and_negative_tier_guard() -> None:
    """Opus P1-2 & P2-4 回归：stepOpen 禁负档、要求首档对齐 open_spread_pct，且 compute_pair_diff 透出 stepOpen 变更。"""
    from app.services.astro_drafts import build_authoritative_paused_pair, compute_pair_diff

    # 负档 stepOpen 必须被拒绝
    pair_neg, errs_neg = build_authoritative_paused_pair(
        pair_type="FF",
        pair_name="NVDA",
        buy_exchange="gate",
        sell_exchange="binance",
        card_variant="non_gc",
        open_spread_pct=-0.30,
        close_spread_pct=-1.20,
        max_trade_usdt=300,
        min_notional=10,
        max_notional=50,
        leverage=2,
        disable_close=False,
        strategy_intent="SPREAD_REVERSION",
        step_open=[
            {"label": "T1", "open_pct": -0.30, "weight_pct": 50},
            {"label": "T2", "open_pct": 0.50, "weight_pct": 50},
        ],
    )
    assert pair_neg is None and any("正值" in e for e in errs_neg)

    # 首档不等于 open_spread_pct 必须被拒绝
    pair_mis, errs_mis = build_authoritative_paused_pair(
        pair_type="FF",
        pair_name="NVDA",
        buy_exchange="gate",
        sell_exchange="binance",
        card_variant="non_gc",
        open_spread_pct=2.0,
        close_spread_pct=0.2,
        max_trade_usdt=300,
        min_notional=10,
        max_notional=50,
        leverage=2,
        disable_close=False,
        strategy_intent="SPREAD_REVERSION",
        step_open=[
            {"label": "T1", "open_pct": 1.2, "weight_pct": 30},
            {"label": "T2", "open_pct": 2.0, "weight_pct": 30},
            {"label": "T3", "open_pct": 3.0, "weight_pct": 40},
        ],
    )
    assert pair_mis is None and any("首档" in e for e in errs_mis)

    # compute_pair_diff 必须显式展示旧 stepOpen 被清零的变化
    existing_with_steps = {
        "openPosition": "0.012",
        "closePosition": "0.002",
        "disableClose": False,
        "maxTradeUSDT": "300",
        "minNotional": "10",
        "maxNotional": "50",
        "leverage": "2",
        "stepOpen": [{"position": "0.012", "limit": 90}, {"position": "0.02", "limit": 300}],
    }
    planned_single = dict(existing_with_steps)
    planned_single.pop("stepOpen")
    diffs = compute_pair_diff(existing_with_steps, planned_single)
    step_diffs = [d for d in diffs if d["field"] == "stepOpen"]
    assert len(step_diffs) == 1
    assert "2档" in step_diffs[0]["old"] and "单档" in step_diffs[0]["new"]


def test_p2_1_live_observe_does_not_inflate_ticks_and_p2_5_cross_multiplier() -> None:
    """Opus P2-1 & P2-5 回归：observe_live_snapshot 仅置在线位不累加 ticks；跨倍率 FR 实时价差归一化。"""
    from app.models.market import MarketSnapshot, MarketType
    from app.services.structural_ambush import MultiWaveStats

    now = _now()
    bucket_id = int(now.timestamp()) // 300
    opp = SimpleNamespace(
        id="opp-1",
        symbol="PEPEUSDT",
        buy_exchange="binance",
        sell_exchange="gate",
        buy_dex=None,
        sell_dex=None,
        buy_raw_symbol="1000PEPEUSDT",
        sell_raw_symbol="PEPE_USDT",
        buy_market_type=MarketType.FUTURE,
        sell_market_type=MarketType.FUTURE,
        type=SimpleNamespace(value="FF"),
        open_spread_pct=1.2,
    )
    state = SimpleNamespace(
        db=None,
        snapshot_store=SimpleNamespace(get_opportunities=lambda: [opp]),
    )
    svc = StructuralAmbushService(app_state=state, now_fn=lambda: now)
    svc.observe_live_snapshot(now=now)
    svc.observe_live_snapshot(now=now)
    slot = bucket_id % 864
    assert svc._global_grid.online[slot] == 1
    assert svc._global_grid.ticks[slot] == 0  # 绝不虚增全局 ticks

    # P2-5: 1000PEPE (ask=10.0, mult=1000 -> 0.01) vs PEPE (bid=0.0102, mult=1 -> 0.0102), 价差约 +1.98% 而非 -99%
    buy_m = MarketSnapshot(
        exchange="binance", symbol="PEPEUSDT", base="PEPE", raw_symbol="1000PEPEUSDT",
        market_type=MarketType.FUTURE, bid=9.99, ask=10.0, volume_24h_usdt=5e6, timestamp=now,
    )
    sell_m = MarketSnapshot(
        exchange="gate", symbol="PEPEUSDT", base="PEPE", raw_symbol="PEPE_USDT",
        market_type=MarketType.FUTURE, bid=0.0102, ask=0.01021, volume_24h_usdt=5e6, timestamp=now,
    )
    plan_b = svc._assemble_plan_b(
        symbol="PEPEUSDT",
        b_rk="PEPEUSDT|binance:future->gate:future|FF",
        b_buy_m=buy_m,
        b_sell_m=sell_m,
        b_eff_buy=1000.0,
        b_eff_sell=1.0,
        b_buy_tok="binance",
        b_sell_tok="gate",
        b_prem_l=-0.5,
        b_prem_s=1.4,
        delta_idx=0.0,
        prem_source="native",
        b_wave=MultiWaveStats(
            waves_72h=4, rev_ratio=0.8, peak72_pct=3.0, alpha=0.3, tau=0.2,
            floor_rising_veto=False, score_wave=20.0,
            peaks=((10, 2.2), (30, 2.8), (50, 3.0), (70, 2.5)),
            cond_spreads=(1.5, 2.0, 2.5, 3.0),
            sparkline_96=(None,) * 96,
        ),
        b_pk6=3.0,
        b_cost=0.15,
        healthy_sibling_hint=None,
        open_gate=None,
    )
    assert plan_b.status == "READY"
    assert plan_b.rho is not None and 0.90 <= plan_b.rho <= 1.05


# ======================================================================
# #T073: 真实 DividendContextIndex 端到端排雷（禁止 Mock severity="hard"）
# ======================================================================


@pytest.mark.asyncio
async def test_t073_real_dividend_context_blocks_announcements_preprice_and_36h_cooling(tmp_path) -> None:
    """用真实 DividendContextIndex 端到端验证：
    1) 实锤公告（KORU / TokenStocks SAMSUNGG→SAMSUNG+SMSN / 复数 Dividend Distributions DRAM）即使 severity='warning' 也 100% 剔除出埋伏池与 _cracks_by_route；
    2) 无公告疑似派息抢跑（NVD：Bybit 深贴水 -3.97% + -2%/8h 资费打顶）100% 剔除出埋伏池与 _cracks_by_route；
    3) 除息 36h 后（24h < 36h < 72h）：常规机会队列 evaluate_route() 已放行，而埋伏池仍将其挡在池外（本地公告与 Event-Intel corp_actions 同步覆盖）；80h 后正常放行；
    4) 对照组 SAFEUSDT 正常入池并挂出 _cracks_by_route，证明测试夹具本身通过全部埋伏闸门。
    """
    import json
    from app.models.announcement import AnnouncementKind, ExchangeAnnouncement
    from app.services.dividend_context import DividendContextIndex
    from app.services.event_intel_context import EventIntelContextReader
    from app.services.structural_ambush import exchange_route_token

    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    ex_36h_ago = now - timedelta(hours=36)
    now_ms = int(now.timestamp() * 1000)
    ex_36h_ms = int(ex_36h_ago.timestamp() * 1000)

    def _mk_ann(aid: str, ex: str, title: str, *, pub: datetime, evt: datetime | None = None, syms: list[str] | None = None):
        return ExchangeAnnouncement(
            id=aid,
            exchange=ex,
            announcement_id=aid,
            kind=AnnouncementKind.OTHER,
            title=title,
            url=f"https://example.com/{aid}",
            source=ex,
            symbols=syms or [],
            event_time=evt,
            published_at=pub,
            fetched_at=pub,
        )

    export_dir = tmp_path / "intel"
    export_dir.mkdir()
    (export_dir / "active_context.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at_ms": now_ms - 1_000,
                "writer_healthy": True,
                "corp_actions": [
                    {
                        "asset": "SOXL",
                        "venue": "gate",
                        "title": "SOXL Cash Dividend Settlement",
                        "published_at_ms": ex_36h_ms - 12 * 3_600_000,
                        "ex_date": ex_36h_ago.isoformat(),
                        "expires_at_ms": ex_36h_ms + 24 * 3_600_000,  # 常规 24h 窗口已过期 12h
                    }
                ],
                "closed_corridors": [],
                "depeg_freezes": [],
                "hip3_guardrails": [],
                "funding_param_events": [],
            }
        ),
        encoding="utf-8",
    )
    intel = EventIntelContextReader(export_dir, stale_seconds=30.0)
    div_idx = DividendContextIndex(event_intel=intel)
    div_idx.load_announcements(
        [
            _mk_ann(
                "okx-koru",
                "okx",
                "OKX Dividend Settlement Notice for KORU",
                pub=now - timedelta(hours=6),
                evt=now + timedelta(hours=12),
                syms=["KORU"],
            ),
            _mk_ann(
                "gate-tokenstocks",
                "gate",
                "Gate Announcement on TokenStocks Dividends for SAMSUNGG, DRAMG",
                pub=now - timedelta(hours=6),
                evt=now + timedelta(hours=12),
            ),
            _mk_ann(
                "gate-dram-36h",
                "gate",
                "Gate Announcement on Dividend Distributions for DRAM, SSPC",
                pub=ex_36h_ago - timedelta(days=1),
                evt=ex_36h_ago,
            ),
        ],
        now=now,
    )

    # 验证真实 DividendContextIndex 返回 severity="warning"（而非 "hard"），且 36h 窗口双口径分离
    assert div_idx.evaluate_route("KORUUSDT", buy_exchange="gate", sell_exchange="binance", now=now).severity == "warning"
    assert div_idx.evaluate_route("SSPCUSDT", buy_exchange="gate", sell_exchange="binance", now=now).triggered is False
    assert div_idx.evaluate_route("SSPCUSDT", buy_exchange="gate", sell_exchange="binance", now=now, post_ex_grace_hours=72).triggered is True
    assert div_idx.evaluate_route("SOXLUSDT", buy_exchange="gate", sell_exchange="binance", now=now).triggered is False
    assert div_idx.evaluate_route("SOXLUSDT", buy_exchange="gate", sell_exchange="binance", now=now, post_ex_grace_hours=72).triggered is True
    assert div_idx.evaluate_route("SOXLUSDT", buy_exchange="gate", sell_exchange="binance", now=ex_36h_ago + timedelta(hours=80), post_ex_grace_hours=72).triggered is False

    def _pair_mkts(sym: str, b_ex: str, s_ex: str, *, b_raw: str | None = None, s_raw: str | None = None, b_dex: str | None = None,
                   b_prem: float = -0.1, s_prem: float = 0.1, b_fr: float = 0.01, s_fr: float = 0.02, b_iv: int = 4, s_iv: int = 1):
        return [
            MarketSnapshot(
                exchange=b_ex, symbol=sym, base=sym.removesuffix("USDT"), raw_symbol=b_raw or sym, dex=b_dex,
                market_type=MarketType.FUTURE, bid=99.95, ask=100.0, mark_price=100.0, index_price=100.0,
                volume_24h_usdt=5_000_000.0, funding_rate_pct=b_fr, funding_interval_hours=b_iv, funding_cap_pct=2.0,
                premium_index_pct=b_prem, timestamp=now,
            ),
            MarketSnapshot(
                exchange=s_ex, symbol=sym, base=sym.removesuffix("USDT"), raw_symbol=s_raw or sym,
                market_type=MarketType.FUTURE, bid=100.05, ask=100.1, mark_price=100.05, index_price=100.0,
                volume_24h_usdt=5_000_000.0, funding_rate_pct=s_fr, funding_interval_hours=s_iv, funding_cap_pct=2.0,
                premium_index_pct=s_prem, timestamp=now,
            ),
        ]

    markets: list[MarketSnapshot] = []
    markets.extend(_pair_mkts("SAFEUSDT", "gate", "binance"))
    markets.extend(_pair_mkts("KORUUSDT", "gate", "binance"))
    markets.extend(_pair_mkts("SAMSUNGUSDT", "hyperliquid", "binance", b_raw="xyz:SMSN", b_dex="xyz", b_iv=1, s_iv=8))
    markets.extend(_pair_mkts("DRAMUSDT", "gate", "binance"))
    markets.extend(_pair_mkts("SSPCUSDT", "gate", "binance"))
    markets.extend(_pair_mkts("SOXLUSDT", "gate", "binance"))
    markets.extend(_pair_mkts("NVDUSDT", "bybit", "bitget", b_prem=-3.97, s_prem=0.20, b_fr=-2.0, s_fr=0.01, b_iv=8, s_iv=4))

    class _Store:
        def get_all_markets(self):
            return markets

        def get_opportunities(self):
            return ()

    state = SimpleNamespace(db=None, snapshot_store=_Store(), dividend_context=div_idx)
    svc = StructuralAmbushService(app_state=state, now_fn=lambda: now)

    cur_bucket = int(now.timestamp()) // 300
    for b in range(cur_bucket - 863, cur_bucket + 1):
        svc._global_grid.record_tick(b, tick_theta_pct=0.50)

    specs = (
        ("SAFEUSDT", "gate", "binance"),
        ("KORUUSDT", "gate", "binance"),
        ("SAMSUNGUSDT", "hyperliquid:xyz", "binance"),
        ("DRAMUSDT", "gate", "binance"),
        ("SSPCUSDT", "gate", "binance"),
        ("SOXLUSDT", "gate", "binance"),
        ("NVDUSDT", "bybit", "bitget"),
    )
    for sym, b_ex, s_ex in specs:
        b_tok = exchange_route_token(b_ex.split(":")[0], hl_dex=b_ex.split(":")[1] if ":" in b_ex else None)
        s_tok = exchange_route_token(s_ex)
        rk = f"{sym}|{b_tok}:future->{s_tok}:future|FF"
        rr = svc._get_or_create_route_rolling(rk, sym, "FF", b_tok, "future", s_tok, "future")
        for w in range(6):
            peak_b = cur_bucket - 780 + w * 120
            rr.observe(peak_b, 3.2, buy_funding_pct=0.01, sell_funding_pct=0.05, buy_iv=4, sell_iv=1)
            rr.observe(peak_b + 1, 2.6, buy_funding_pct=0.01, sell_funding_pct=0.05, buy_iv=4, sell_iv=1)
            rr.observe(peak_b + 20, 0.25, buy_funding_pct=0.01, sell_funding_pct=0.02, buy_iv=4, sell_iv=1)

    board_36h = await svc.rebuild_board(now=now)
    syms_36h = {it.symbol for it in board_36h}
    crack_syms_36h = {k.split(":", 1)[0] for k in svc._cracks_by_route}

    assert syms_36h == {"SAFEUSDT"}
    assert crack_syms_36h == {"SAFEUSDT"}

    # 80h 后（超过 72h 冷却窗）：SSPC / SOXL 不再被 72h 冷却阻挡
    later = ex_36h_ago + timedelta(hours=80)
    later_ms = int(later.timestamp() * 1000)
    (export_dir / "active_context.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at_ms": later_ms - 1_000,
                "writer_healthy": True,
                "corp_actions": [
                    {
                        "asset": "SOXL",
                        "venue": "gate",
                        "title": "SOXL Cash Dividend Settlement",
                        "published_at_ms": ex_36h_ms - 12 * 3_600_000,
                        "ex_date": ex_36h_ago.isoformat(),
                        "expires_at_ms": ex_36h_ms + 24 * 3_600_000,
                    }
                ],
                "closed_corridors": [],
                "depeg_freezes": [],
                "hip3_guardrails": [],
                "funding_param_events": [],
            }
        ),
        encoding="utf-8",
    )
    later_markets = [m.model_copy(update={"timestamp": later}) for m in markets]
    later_bucket = int(later.timestamp()) // 300
    for b in range(later_bucket - 863, later_bucket + 1):
        svc._global_grid.record_tick(b, tick_theta_pct=0.50)
    for sym, b_ex, s_ex in specs:
        b_tok = exchange_route_token(b_ex.split(":")[0], hl_dex=b_ex.split(":")[1] if ":" in b_ex else None)
        s_tok = exchange_route_token(s_ex)
        rk = f"{sym}|{b_tok}:future->{s_tok}:future|FF"
        rr = svc._get_or_create_route_rolling(rk, sym, "FF", b_tok, "future", s_tok, "future")
        for w in range(6):
            peak_b = later_bucket - 360 + w * 50
            rr.observe(peak_b, 3.2, buy_funding_pct=0.01, sell_funding_pct=0.05, buy_iv=4, sell_iv=1)
            rr.observe(peak_b + 1, 2.6, buy_funding_pct=0.01, sell_funding_pct=0.05, buy_iv=4, sell_iv=1)
            rr.observe(peak_b + 15, 0.25, buy_funding_pct=0.01, sell_funding_pct=0.02, buy_iv=4, sell_iv=1)
    state.snapshot_store = SimpleNamespace(get_all_markets=lambda: later_markets, get_opportunities=lambda: ())
    board_80h = await svc.rebuild_board(now=later)
    syms_80h = {it.symbol for it in board_80h}
    assert {"SAFEUSDT", "SSPCUSDT", "SOXLUSDT"}.issubset(syms_80h)
    assert "NVDUSDT" not in syms_80h

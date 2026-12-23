"""半自动套利 SPREAD_REVERSION 资费同源化、陷阱防逃逸与同币综合排位升级（L2 冻结蓝图 v1）专项回归测试。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import RiskSettings
from app.services.arb_regime_analyzer import (
    FUNDING_RESET_FLAG_CODE,
    RollingPremiumFundingMemory,
    TRAP_FLAG_CODE,
    analyze_arb_regime,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import OrderBookDepthValidator
from app.services.semi_signal_engine import (
    BaselineStats,
    FUNDING_EXCEEDS_REVERSION_ROOM_FLAG_CODE,
    NEW_LISTING_FLAT_PLATEAU_FLAG_CODE,
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    _effective_structural_p50,
    _structural_p50_weight,
    baseline_route_key,
    signal_key_for_route,
)
from app.services.spread_engine import build_directional_opportunity


class _StubBookAdapter:
    def __init__(self, name: str, books: dict[str, OrderBookSnapshot]) -> None:
        self.name = name
        self._books = books

    async def fetch_order_book(self, symbol: str, market_type: MarketType, raw_symbol: str, limit: int = 20) -> OrderBookSnapshot | None:
        return self._books.get(raw_symbol) or self._books.get(symbol)


def _mk_mkt(
    exchange: str,
    symbol: str,
    bid: float,
    ask: float,
    *,
    market_type: MarketType = MarketType.FUTURE,
    fr: float | None = 0.01,
    iv: int | None = 8,
    next_time: datetime | None = None,
    cap: float | None = 2.0,
    floor: float | None = -2.0,
    prem: float | None = 0.0,
    index_price: float | None = None,
    mark_price: float | None = None,
    vol: float = 10_000_000.0,
    now: datetime,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.replace("USDT", ""),
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=10_000.0,
        ask_size=10_000.0,
        volume_24h_usdt=vol,
        funding_rate_pct=None if market_type == MarketType.SPOT else fr,
        funding_interval_hours=None if market_type == MarketType.SPOT else iv,
        funding_next_time=None if market_type == MarketType.SPOT else next_time,
        funding_cap_pct=None if market_type == MarketType.SPOT else cap,
        funding_floor_pct=None if market_type == MarketType.SPOT else floor,
        premium_index_pct=None if market_type == MarketType.SPOT else prem,
        index_price=index_price,
        mark_price=mark_price,
        timestamp=now,
        raw_symbol=symbol,
    )


def _seed_structural_baseline(
    baseline: RollingSpreadBaseline,
    rk: str,
    *,
    p50_val: float,
    now: datetime,
    buckets: int = 20,
) -> None:
    """注入连续 >=20 个 15m 桶，使 _structural_p50_weight == 1.0。"""
    for i in range(buckets):
        ts_s = int((now - timedelta(minutes=15 * (buckets - i))).timestamp())
        baseline.observe(rk, p50_val, ts_s)


# =====================================================================
# ① INIT binance→hl（progress=0.68, HL 去噪, 4h 终值 -4.07% 与 TRAP 拦截）
# =====================================================================
@pytest.mark.asyncio
async def test_01_init_binance_to_hl_denoise_4h_parity_and_trap_block() -> None:
    now = datetime(2026, 12, 23, 5, 41, 0, tzinfo=UTC)  # 41/60 ≈ 0.683
    mem = RollingPremiumFundingMemory()
    # 注入 120s 内稳定的 HL -9.08% 样本，随后当前拍来一笔 -24.0% 单拍毛刺：开启去噪后必须锚定在 -9.08% 而非 -24%
    for offset_s in (60, 40, 20, 5):
        t_s = now - timedelta(seconds=offset_s)
        hl_hist = _mk_mkt(
            "hyperliquid",
            "INITUSDT",
            1.076,
            1.077,
            fr=-0.50,
            iv=1,
            cap=4.0,
            floor=-4.0,
            prem=-9.08,
            next_time=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
            index_price=1.18,
            now=t_s,
        )
        mem.observe_markets([hl_hist], now=t_s)

    bn = _mk_mkt(
        "binance",
        "INITUSDT",
        0.999,
        1.000,
        fr=0.0,
        iv=4,
        cap=2.0,
        floor=-2.0,
        prem=-0.20,
        next_time=datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC),
        index_price=1.00,
        now=now,
    )
    hl_spike = _mk_mkt(
        "hyperliquid",
        "INITUSDT",
        1.078,
        1.079,
        fr=-0.50,
        iv=1,
        cap=4.0,
        floor=-4.0,
        prem=-24.0,  # 单拍盘口毛刺，去噪后应回归 -9.08%
        next_time=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
        index_price=1.18,
        now=now,
    )
    opp = build_directional_opportunity(bn, hl_spike, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    regime = analyze_arb_regime(
        symbol="INITUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="hyperliquid",
        sell_market_type=MarketType.FUTURE,
        markets=[bn, hl_spike],
        opp=opp,
        baseline_p50_pct=4.79,
        delta_from_p50_pct=opp.open_spread_pct - 4.79,
        memory=mem,
        denoise_instant_premium=True,
        p50_is_structural=True,
        now=now,
    )
    # 1) HL 溢价去噪生效（不按 -24% 放大 4x）
    assert regime.sell_leg.premium_pct == pytest.approx(-9.08, abs=0.05)
    assert regime.sell_leg.raw_premium_pct == pytest.approx(-24.0, abs=0.05)
    # 2) 4h 终值资费对齐至约 -4.07%（远恶于表面 -2.00%）且同步写回 expected_4h_net_funding_pct
    assert regime.projected_4h_net_funding_pct is not None
    assert -4.60 <= regime.projected_4h_net_funding_pct <= -3.70
    assert regime.expected_4h_net_funding_pct is not None
    assert regime.expected_4h_net_funding_pct <= regime.projected_4h_net_funding_pct + 1e-6
    assert regime.code == "PRICED_IN_FUNDING_TRAP"

    # 3) 经 SemiSignalEngine 压入 WATCH 禁止推送 ACTIONABLE
    baseline = RollingSpreadBaseline()
    rk = baseline_route_key("FF", "INITUSDT", "binance", "future", "hyperliquid", "future")
    _seed_structural_baseline(baseline, rk, p50_val=4.79, now=now)
    engine = SemiSignalEngine(
        baseline=baseline,
        event_intel=EventIntelContextReader(""),
        premium_funding_memory=mem,
    )
    winners = await engine.evaluate_spread_opportunities([opp], [bn, hl_spike], RiskSettings(), now=now)
    assert winners == []
    watch_match = [w for w in engine.watch_queue if w["symbol"] == "INITUSDT"]
    assert watch_match
    assert any(f["code"] == TRAP_FLAG_CODE for f in watch_match[0]["red_flags"])


# =====================================================================
# ② #T001 CPUSDT（4h 进度 47.9%, 不误报 reset_suspected, 拦推 TRAP & 正深归 0）
# =====================================================================
@pytest.mark.asyncio
async def test_02_t001_cpusdt_mid_cycle_twap_ramping_trap_and_zero_capacity() -> None:
    # 距 17:00 UTC 结算剩 125m -> 4h 周期已过 115/240 ≈ 47.9% (> 40%)
    settle_at = datetime(2026, 12, 18, 17, 0, 0, tzinfo=UTC)
    now = settle_at - timedelta(minutes=125)
    okx = _mk_mkt(
        "okx",
        "CPUSDT",
        0.005006,
        0.005012,
        fr=-0.712,
        iv=4,
        cap=1.0,
        floor=-1.0,
        prem=-6.93,
        next_time=settle_at,
        now=now,
    )
    bybit = _mk_mkt(
        "bybit",
        "CPUSDT",
        0.005068,
        0.005074,
        fr=-0.769,
        iv=4,
        cap=2.5,
        floor=-2.5,
        prem=-4.91,
        next_time=settle_at,
        now=now,
    )
    opp = build_directional_opportunity(okx, bybit, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    assert opp.open_spread_pct == pytest.approx(1.11, abs=0.05)

    regime = analyze_arb_regime(
        symbol="CPUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        markets=[okx, bybit],
        opp=opp,
        now=now,
    )
    # 关键验收：拆分 twap_ramping_suspected，绝不误报 reset_suspected，并与 triage_equilibrium 4h 终值 100% 同源
    from app.services.triage_equilibrium import _notional_weights, project_leg_funding, simulate_transition_aware_timeline

    w_b, w_s = _notional_weights(okx, bybit)
    eq_b = project_leg_funding(okx, side="long", now=now, notional_weight=w_b)
    eq_s = project_leg_funding(bybit, side="short", now=now, notional_weight=w_s)
    eq_events = simulate_transition_aware_timeline(eq_b, eq_s, okx, bybit, now=now, horizon_hours=4)
    eq_4h = eq_events[-1].cumulative_net_cf_pct

    assert regime.sell_leg.twap_ramping_suspected is True
    assert regime.sell_leg.reset_suspected is False
    assert regime.buy_leg.reset_suspected is False
    assert regime.projected_4h_net_funding_pct is not None
    assert regime.projected_4h_net_funding_pct == pytest.approx(eq_4h, abs=1e-4)
    assert regime.ladder_funding_override_pct is not None and regime.ladder_funding_override_pct <= -1.30
    assert regime.ladder_funding_label == "终值爬升保守"
    assert regime.code == "PRICED_IN_FUNDING_TRAP"
    # P2-3: to_dict() 完整导出两字段
    rep_dict = regime.to_dict()
    assert rep_dict["conservative_funding_drag_pct"] is not None and rep_dict["conservative_funding_drag_pct"] <= -1.30
    assert rep_dict["projected_4h_net_funding_pct"] == pytest.approx(eq_4h, abs=1e-3)

    # 校验注入 ladder_funding_override_pct 后正收益可做深度归 0U 且不推 ACTIONABLE、不误报 FUNDING_RESET_WINDOW
    books_ok = {
        "CPUSDT": OrderBookSnapshot(
            exchange="okx",
            symbol="CPUSDT",
            raw_symbol="CPUSDT",
            market_type=MarketType.FUTURE,
            bids=[OrderBookLevel(price=0.005006, size=1_000_000)],
            asks=[OrderBookLevel(price=0.005012, size=1_000_000)],
            timestamp=now,
        )
    }
    books_bb = {
        "CPUSDT": OrderBookSnapshot(
            exchange="bybit",
            symbol="CPUSDT",
            raw_symbol="CPUSDT",
            market_type=MarketType.FUTURE,
            bids=[OrderBookLevel(price=0.005068, size=1_000_000)],
            asks=[OrderBookLevel(price=0.005074, size=1_000_000)],
            timestamp=now,
        )
    }
    validator = OrderBookDepthValidator([_StubBookAdapter("okx", books_ok), _StubBookAdapter("bybit", books_bb)])
    ladder = await validator.evaluate_notional_ladder(
        opp, RiskSettings(), funding_edge_override_pct=regime.ladder_funding_override_pct
    )
    assert ladder.ok and ladder.tiers
    assert all(t.net_edge_pct is not None and t.net_edge_pct < 0.0 for t in ladder.tiers)
    assert ladder.tiers[0].funding_edge_pct == pytest.approx(regime.ladder_funding_override_pct, abs=1e-4)

    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=validator,
    )
    winners = await engine.evaluate_spread_opportunities([opp], [okx, bybit], RiskSettings(), now=now)
    assert winners == []
    watch_cp = [w for w in engine.watch_queue if w["symbol"] == "CPUSDT"]
    assert watch_cp
    flag_codes = {f["code"] for f in watch_cp[0]["red_flags"]}
    assert TRAP_FLAG_CODE in flag_codes
    assert FUNDING_RESET_FLAG_CODE not in flag_codes


# =====================================================================
# ③ TRAP 逃逸封堵（INIT binance→okx / gate→hl / MEME 1.39%）与爆仓大肉零误杀
# =====================================================================
def test_03_trap_blocks_high_p50_and_sub_150_escapes_while_sparing_spikes() -> None:
    now = datetime(2026, 12, 23, 6, 30, 0, tzinfo=UTC)

    # 3a) INIT binance→okx（open=8.25%, P50=6.42%, dp50=1.83%, trap_4h=-4.00%）-> TRAP
    bn_ok_b = _mk_mkt("binance", "INITUSDT", 0.999, 1.000, fr=0.0, iv=4, prem=-0.5, next_time=now + timedelta(hours=2), now=now)
    bn_ok_s = _mk_mkt("okx", "INITUSDT", 1.086, 1.087, fr=-1.0, iv=1, cap=2.0, floor=-2.0, prem=-8.5, next_time=now + timedelta(minutes=30), now=now)
    opp_bn_ok = build_directional_opportunity(bn_ok_b, bn_ok_s, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    r_bn_ok = analyze_arb_regime(
        symbol="INITUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
        markets=[bn_ok_b, bn_ok_s],
        opp=opp_bn_ok,
        baseline_p50_pct=6.42,
        delta_from_p50_pct=opp_bn_ok.open_spread_pct - 6.42,
        p50_is_structural=True,
        now=now,
    )
    assert r_bn_ok.code == "PRICED_IN_FUNDING_TRAP"

    # 3b) INIT gate→hl（open=3.79%, P50=1.99%, dp50=1.80%, trap_4h=-4.00%）-> TRAP
    gt_b = _mk_mkt("gate", "INITUSDT", 0.999, 1.000, fr=0.0, iv=4, prem=-0.5, next_time=now + timedelta(hours=2), now=now)
    hl_s = _mk_mkt("hyperliquid", "INITUSDT", 1.0386, 1.0390, fr=-1.0, iv=1, cap=4.0, floor=-4.0, prem=-8.5, next_time=now + timedelta(minutes=30), now=now)
    opp_gt_hl = build_directional_opportunity(gt_b, hl_s, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    r_gt_hl = analyze_arb_regime(
        symbol="INITUSDT",
        buy_exchange="gate",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="hyperliquid",
        sell_market_type=MarketType.FUTURE,
        markets=[gt_b, hl_s],
        opp=opp_gt_hl,
        baseline_p50_pct=1.99,
        delta_from_p50_pct=opp_gt_hl.open_spread_pct - 1.99,
        p50_is_structural=True,
        now=now,
    )
    assert r_gt_hl.code == "PRICED_IN_FUNDING_TRAP"

    # 3c) MEME okx→bybit（open=1.39% < 1.5%, P50=1.01%, dp50=0.38%, trap_4h=-1.00%）-> 不再漏网，精准 TRAP
    mm_b = _mk_mkt("okx", "MEMEUSDT", 0.999, 1.000, fr=0.0, iv=4, prem=-0.2, next_time=now + timedelta(hours=2), now=now)
    mm_s = _mk_mkt("bybit", "MEMEUSDT", 1.014, 1.0145, fr=-0.25, iv=1, cap=2.0, floor=-2.0, prem=-2.2, next_time=now + timedelta(minutes=30), now=now)
    opp_mm = build_directional_opportunity(mm_b, mm_s, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    assert 1.30 <= opp_mm.open_spread_pct <= 1.45
    r_mm = analyze_arb_regime(
        symbol="MEMEUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        markets=[mm_b, mm_s],
        opp=opp_mm,
        baseline_p50_pct=1.01,
        delta_from_p50_pct=opp_mm.open_spread_pct - 1.01,
        p50_is_structural=True,
        now=now,
    )
    assert r_mm.code == "PRICED_IN_FUNDING_TRAP"

    # 3d) SPIKEUSDT 爆仓大肉（open=7.5%, P50=1.2%, dp50=6.3%, trap_4h≈-1.6%）-> 豁免保绿
    sp_b = _mk_mkt("okx", "SPIKEUSDT", 0.999, 1.000, fr=-0.20, iv=4, prem=-2.0, next_time=now + timedelta(hours=2), now=now)
    sp_s = _mk_mkt("bybit", "SPIKEUSDT", 1.078, 1.079, fr=-0.45, iv=1, prem=-2.5, next_time=now + timedelta(minutes=30), now=now)
    opp_sp = build_directional_opportunity(sp_b, sp_s, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    r_sp = analyze_arb_regime(
        symbol="SPIKEUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        markets=[sp_b, sp_s],
        opp=opp_sp,
        baseline_p50_pct=1.2,
        delta_from_p50_pct=opp_sp.open_spread_pct - 1.2,
        p50_is_structural=True,
        now=now,
    )
    assert r_sp.code != "PRICED_IN_FUNDING_TRAP"

    # 3e) 稀疏左截断 +5.75% 爆仓大肉（p50_is_structural=False, p50=7.0%, dp50=0.5%, net_after_4h=+5.75%）-> 绝不误杀
    r_sparse = analyze_arb_regime(
        symbol="SPIKEUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        markets=[sp_b, sp_s],
        opp=opp_sp,
        baseline_p50_pct=7.0,
        delta_from_p50_pct=opp_sp.open_spread_pct - 7.0,
        p50_is_structural=False,
        now=now,
    )
    assert r_sparse.code != "PRICED_IN_FUNDING_TRAP"


# =====================================================================
# ④ 双所同频 1h -1.0% 对称贴水（真实净息 0%）不被单边 gamma 冤杀成 TRAP
# =====================================================================
def test_04_symmetric_1h_deep_negative_funding_not_falsely_trapped_by_gamma() -> None:
    now = datetime(2026, 12, 23, 6, 30, 0, tzinfo=UTC)
    next_t = datetime(2026, 12, 23, 7, 0, 0, tzinfo=UTC)
    m_b = _mk_mkt("okx", "SYMUSDT", 0.999, 1.000, fr=-1.0, iv=1, cap=2.0, floor=-2.0, prem=-8.0, next_time=next_t, now=now)
    m_s = _mk_mkt("bybit", "SYMUSDT", 1.030, 1.031, fr=-1.0, iv=1, cap=2.0, floor=-2.0, prem=-8.0, next_time=next_t, now=now)
    opp = build_directional_opportunity(m_b, m_s, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)

    res = analyze_arb_regime(
        symbol="SYMUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        markets=[m_b, m_s],
        opp=opp,
        baseline_p50_pct=2.5,
        delta_from_p50_pct=opp.open_spread_pct - 2.5,
        p50_is_structural=True,
        now=now,
    )
    # 保守打分轨道因单边 gamma 衰减呈负值，但硬 TRAP 轨道采用无衰减真实净息（≈0%），绝不冤杀
    assert res.projected_4h_net_funding_pct is not None and res.projected_4h_net_funding_pct < -0.5
    assert res.code != "PRICED_IN_FUNDING_TRAP"


# =====================================================================
# ⑤ 同币双轨预选 + 精排：INIT binance→gate 击败 binance→hl，同时排在无劈叉纯脉冲币之后
# =====================================================================
@pytest.mark.asyncio
async def test_05_dual_track_slot_and_index_diff_ranking_order() -> None:
    now = datetime(2026, 12, 23, 6, 40, 0, tzinfo=UTC)
    next_4h = datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC)
    next_1h = datetime(2026, 12, 23, 7, 0, 0, tzinfo=UTC)

    # INIT 三条同币路线：
    # - binance→hl（TRAP 拦截）
    # - binance→okx（高逆风 4h ≈ -0.60%，表面价差较高，粗排占 1 席）
    # - binance→gate（低逆风 -0.10%，4.33% 跨所指数劈叉，1,060 U 深度，凭双轨低逆风槽进入 depth20 并精排胜出）
    m_init_bn = _mk_mkt("binance", "INITUSDT", 0.999, 1.000, fr=0.0, iv=4, prem=-0.10, next_time=next_4h, index_price=1.000, now=now)
    m_init_gt = _mk_mkt("gate", "INITUSDT", 1.0388, 1.0392, fr=-0.10, iv=4, prem=-0.41, next_time=next_4h, index_price=1.0443, now=now)
    m_init_ok = _mk_mkt("okx", "INITUSDT", 1.0460, 1.0465, fr=-0.20, iv=1, prem=-1.60, next_time=next_1h, index_price=1.046, now=now)
    m_init_hl = _mk_mkt("hyperliquid", "INITUSDT", 1.0785, 1.0790, fr=-1.05, iv=1, cap=4.0, floor=-4.0, prem=-9.08, next_time=next_1h, index_price=1.186, now=now)
    m_init_bg = _mk_mkt("bitget", "INITUSDT", 1.044, 1.045, fr=-0.15, iv=4, prem=-0.30, next_time=next_4h, index_price=1.044, now=now)

    # 无劈叉纯脉冲币 ETHUSDT（同量级净回归空间、无跨所指数劈叉、低溢价低资费）
    m_eth_bn = _mk_mkt("binance", "ETHUSDT", 99.95, 100.00, fr=0.01, iv=8, prem=0.02, next_time=next_4h, index_price=100.00, now=now)
    m_eth_gt = _mk_mkt("gate", "ETHUSDT", 101.65, 101.70, fr=0.01, iv=8, prem=0.05, next_time=next_4h, index_price=100.00, now=now)
    m_eth_ok = _mk_mkt("okx", "ETHUSDT", 100.00, 100.05, fr=0.01, iv=8, prem=0.01, next_time=next_4h, index_price=100.00, now=now)

    opps = [
        build_directional_opportunity(m_init_bn, m_init_hl, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False),
        build_directional_opportunity(m_init_bn, m_init_ok, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False),
        build_directional_opportunity(m_init_bn, m_init_gt, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False),
        build_directional_opportunity(m_eth_bn, m_eth_gt, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False),
    ]
    baseline = RollingSpreadBaseline()
    _seed_structural_baseline(baseline, baseline_route_key("FF", "INITUSDT", "binance", "future", "hyperliquid", "future"), p50_val=4.79, now=now)
    _seed_structural_baseline(baseline, baseline_route_key("FF", "INITUSDT", "binance", "future", "okx", "future"), p50_val=3.20, now=now)
    _seed_structural_baseline(baseline, baseline_route_key("FF", "INITUSDT", "binance", "future", "gate", "future"), p50_val=2.30, now=now)
    _seed_structural_baseline(baseline, baseline_route_key("FF", "ETHUSDT", "binance", "future", "gate", "future"), p50_val=0.05, now=now)

    books_bn = {
        "INITUSDT": OrderBookSnapshot(exchange="binance", symbol="INITUSDT", raw_symbol="INITUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=0.999, size=5_000)], asks=[OrderBookLevel(price=1.000, size=5_000)], timestamp=now),
        "ETHUSDT": OrderBookSnapshot(exchange="binance", symbol="ETHUSDT", raw_symbol="ETHUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=99.95, size=50)], asks=[OrderBookLevel(price=100.00, size=50)], timestamp=now),
    }
    books_gt = {
        # 1,060 U 实深
        "INITUSDT": OrderBookSnapshot(exchange="gate", symbol="INITUSDT", raw_symbol="INITUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=1.0388, size=1_020)], asks=[OrderBookLevel(price=1.0392, size=1_020)], timestamp=now),
        "ETHUSDT": OrderBookSnapshot(exchange="gate", symbol="ETHUSDT", raw_symbol="ETHUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=101.65, size=20)], asks=[OrderBookLevel(price=101.70, size=20)], timestamp=now),
    }
    books_ok = {
        "INITUSDT": OrderBookSnapshot(exchange="okx", symbol="INITUSDT", raw_symbol="INITUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=1.0460, size=3_000)], asks=[OrderBookLevel(price=1.0465, size=3_000)], timestamp=now),
    }
    books_hl = {
        "INITUSDT": OrderBookSnapshot(exchange="hyperliquid", symbol="INITUSDT", raw_symbol="INITUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=1.0785, size=3_000)], asks=[OrderBookLevel(price=1.0790, size=3_000)], timestamp=now),
    }
    validator = OrderBookDepthValidator([
        _StubBookAdapter("binance", books_bn),
        _StubBookAdapter("gate", books_gt),
        _StubBookAdapter("okx", books_ok),
        _StubBookAdapter("hyperliquid", books_hl),
    ])
    engine = SemiSignalEngine(
        baseline=baseline,
        event_intel=EventIntelContextReader(""),
        orderbook_validator=validator,
        thresholds=SemiSignalThresholds(max_depth_checks_per_symbol=2, max_depth_checks_per_round=6),
    )
    winners = await engine.evaluate_spread_opportunities(
        opps,
        [m_init_bn, m_init_gt, m_init_ok, m_init_hl, m_init_bg, m_eth_bn, m_eth_gt, m_eth_ok],
        RiskSettings(),
        now=now,
    )
    by_sym = {w.symbol: w for w in winners}
    assert set(by_sym.keys()) == {"INITUSDT", "ETHUSDT"}
    init_win = by_sym["INITUSDT"]
    eth_win = by_sym["ETHUSDT"]
    assert init_win.route["buy_exchange"] == "binance" and init_win.route["sell_exchange"] == "gate"
    assert init_win.metrics["buy_sell_index_diff_pct"] == pytest.approx(4.33, abs=0.15)
    assert init_win.metrics["reversion_net_edge_pct"] is not None
    # 无劈叉纯脉冲 ETHUSDT 得分必须高于带 4.33% 跨所指数劈叉的 INITUSDT
    assert eth_win.score > init_win.score
    assert winners[0].symbol == "ETHUSDT"
    # 检查 alt_routes 可选只读键
    if init_win.metrics.get("alt_routes"):
        alt0 = init_win.metrics["alt_routes"][0]
        assert "expected_4h_net_funding_pct" in alt0
        assert "reversion_net_edge_pct" in alt0


# =====================================================================
# ⑥ effective_p50 连续双线性验证（不溢出、7→8 桶无跳变、PREMIUM_COLLAPSE_LAG 归 0）
# =====================================================================
def test_06_effective_p50_bilinear_smoothness_and_collapse_lag_exemption() -> None:
    def _st(n: int, span_m: float, p50: float = 4.0) -> BaselineStats:
        return BaselineStats(
            sample_count=n,
            span_minutes=span_m,
            p10=p50 - 0.5,
            p50=p50,
            p90=p50 + 0.5,
            min_val=p50 - 1.0,
            max_val=p50 + 1.0,
            current_percentile=95.0,
            delta_from_p50_pct=1.0,
            new_listing_no_baseline=(span_m < 30.0 or n < 3),
        )

    # sample_count=12, cov=1.0 -> w = 0.60，绝不溢出 > 1.0
    w_12 = _structural_p50_weight(_st(12, 165.0))
    assert 0.0 <= w_12 <= 1.0
    assert w_12 == pytest.approx(0.60, abs=1e-6)
    assert _effective_structural_p50(_st(12, 165.0, p50=4.0)) == pytest.approx(2.40, abs=1e-6)

    # 6 -> 7 -> 8 -> 16 桶连续平滑无跳变（满覆盖）
    w6 = _structural_p50_weight(_st(6, 75.0))
    w7 = _structural_p50_weight(_st(7, 90.0))
    w8 = _structural_p50_weight(_st(8, 105.0))
    w16 = _structural_p50_weight(_st(16, 225.0))
    assert w6 == 0.0
    assert w7 == pytest.approx(0.10, abs=1e-6)
    assert w8 == pytest.approx(0.20, abs=1e-6)
    assert abs(w8 - w7) == pytest.approx(0.10, abs=1e-6)
    assert w16 == 1.0

    # PREMIUM_COLLAPSE_LAG 豁免归 0
    assert _effective_structural_p50(_st(30, 450.0, p50=4.5), regime_code="PREMIUM_COLLAPSE_LAG") == 0.0


# =====================================================================
# ⑦ conservative_net_edge_pct 契约保真（24h 旧桶滑出不触发虚假破冷却）
# =====================================================================
@pytest.mark.asyncio
async def test_07_conservative_net_edge_contract_prevents_false_cooldown_breakout() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC)
        now_ms = int(now.timestamp() * 1000)
        baseline = RollingSpreadBaseline()
        rk = baseline_route_key("FF", "COOLUSDT", "binance", "future", "gate", "future")
        # 历史 24h 前半段为高 P50=2.5%，最近滑出后剩低桶 P50=1.2%
        _seed_structural_baseline(baseline, rk, p50_val=1.20, now=now)

        m_b = _mk_mkt("binance", "COOLUSDT", 99.95, 100.00, fr=0.0, iv=8, prem=0.0, next_time=now + timedelta(hours=4), now=now)
        m_s = _mk_mkt("gate", "COOLUSDT", 103.20, 103.25, fr=0.0, iv=8, prem=0.0, next_time=now + timedelta(hours=4), now=now)
        m_ok = _mk_mkt("okx", "COOLUSDT", 100.00, 100.05, fr=0.0, iv=8, prem=0.0, next_time=now + timedelta(hours=4), now=now)
        opp = build_directional_opportunity(m_b, m_s, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)

        books_bn = {"COOLUSDT": OrderBookSnapshot(exchange="binance", symbol="COOLUSDT", raw_symbol="COOLUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=99.95, size=50)], asks=[OrderBookLevel(price=100.00, size=50)], timestamp=now)}
        books_gt = {"COOLUSDT": OrderBookSnapshot(exchange="gate", symbol="COOLUSDT", raw_symbol="COOLUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=103.20, size=50)], asks=[OrderBookLevel(price=103.25, size=50)], timestamp=now)}
        validator = OrderBookDepthValidator([_StubBookAdapter("binance", books_bn), _StubBookAdapter("gate", books_gt)])

        # 模拟 60s 前刚送达并撤旧过一次同币信号，其 last_pushed_net_edge_pct 为归零扣资费口径 2.95%（当时高 P50=2.5% 下 reversion_net 仅 ~0.45%）
        sig_key = signal_key_for_route("SPREAD_REVERSION", "FF", "COOLUSDT", "binance", "future", "gate", "future")
        prev_cand = SemiAutoSignalCandidate(
            signal_id="cool-prev-1",
            signal_key=sig_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="COOLUSDT",
            pair_type="FF",
            route={"symbol": "COOLUSDT", "pair_type": "FF", "buy_exchange": "binance", "buy_market_type": "future", "sell_exchange": "gate", "sell_market_type": "future"},
            metrics={"open_spread_pct": 3.15, "conservative_net_edge_pct": 2.95, "reversion_net_edge_pct": 0.45},
            red_flags=(),
            score=75.0,
            expires_at_ms=now_ms + 120_000,
            created_at_ms=now_ms - 90_000,
        )
        await repo.upsert_actionable(prev_cand, now_ms=now_ms - 90_000)
        await repo.record_delivery_outcome("cool-prev-1", expected_state="pending_push", ok=True, retryable=False, now_ms=now_ms - 85_000)
        await repo.mark_pending_dismiss("cool-prev-1", status="INVALIDATED", reason="价差已回落", now_ms=now_ms - 60_000)

        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,
            repo=repo,
            thresholds=SemiSignalThresholds(repush_cooldown_seconds=300.0, repush_breakout_edge_delta_pct=0.50),
        )
        # 60s 后旧高桶滑出使 P50 降到 1.2%（reversion_net 暴涨至 ~1.75%，但真实 conservative_net 仍在 ~2.95%，未超出 +0.50%）：
        # 必须仍受冷却压制，严禁虚假破冷却轰炸
        winners = await engine.evaluate_spread_opportunities([opp], [m_b, m_s, m_ok], RiskSettings(), now=now)
        assert winners == []
        watch_cool = [w for w in engine.watch_queue if w["symbol"] == "COOLUSDT"]
        assert watch_cool
        m = watch_cool[0]["metrics"]
        assert m["conservative_net_edge_pct"] == pytest.approx(m["spread_net_edge_pct"], abs=1e-4)
        assert m["effective_p50_pct"] == pytest.approx(1.20, abs=0.05)
        assert m["reversion_net_edge_pct"] == pytest.approx(m["conservative_net_edge_pct"] - m["effective_p50_pct"], abs=0.05)
    finally:
        await db.close()


# =====================================================================
# ⑧ 毒腿撤旧 blocked_legs 解锁健康接力 + 60s 驻留期内倒挂老路线 1 拍原子换路 + 静默刷新
# =====================================================================
@pytest.mark.asyncio
async def test_08_blocked_legs_unlocks_healthy_relay_atomic_switch_and_silent_refresh() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        t0 = datetime(2026, 12, 23, 9, 30, 0, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)
        next_4h = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
        next_1h = datetime(2026, 12, 23, 10, 0, 0, tzinfo=UTC)

        # --- 8a: TRAP 撤旧写入 blocked_legs=[["hyperliquid", "future"]] -> 健康路线 binance→gate 立即接力，gate→hl 仍受冷却 ---
        baseline = RollingSpreadBaseline()
        for b_ex, s_ex, p50_v in (("binance", "hyperliquid", 4.79), ("binance", "gate", 2.00), ("gate", "hyperliquid", 2.00)):
            _seed_structural_baseline(baseline, baseline_route_key("FF", "INITUSDT", b_ex, "future", s_ex, "future"), p50_val=p50_v, now=t0)

        hl_key = signal_key_for_route("SPREAD_REVERSION", "FF", "INITUSDT", "binance", "future", "hyperliquid", "future")
        act_hl = SemiAutoSignalCandidate(
            signal_id="init-hl-1",
            signal_key=hl_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route={"symbol": "INITUSDT", "pair_type": "FF", "buy_exchange": "binance", "buy_market_type": "future", "sell_exchange": "hyperliquid", "sell_market_type": "future"},
            metrics={"open_spread_pct": 7.56, "conservative_net_edge_pct": 5.50},
            red_flags=(),
            score=78.0,
            expires_at_ms=t0_ms + 180_000,
            created_at_ms=t0_ms - 10_000,
        )
        await repo.upsert_actionable(act_hl, now_ms=t0_ms - 10_000)
        await repo.record_delivery_outcome("init-hl-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms - 8_000)

        m_bn = _mk_mkt("binance", "INITUSDT", 0.999, 1.000, fr=-0.02, iv=4, prem=-0.1, next_time=next_4h, index_price=1.00, now=t0)
        m_hl = _mk_mkt("hyperliquid", "INITUSDT", 1.078, 1.079, fr=-1.10, iv=1, cap=4.0, floor=-4.0, prem=-9.0, next_time=next_1h, index_price=1.18, now=t0)
        m_gt = _mk_mkt("gate", "INITUSDT", 1.042, 1.043, fr=-0.05, iv=4, prem=-0.3, next_time=next_4h, index_price=1.04, now=t0)
        m_ok = _mk_mkt("okx", "INITUSDT", 1.001, 1.002, fr=-0.02, iv=4, prem=-0.1, next_time=next_4h, index_price=1.00, now=t0)
        opp_bn_hl = build_directional_opportunity(m_bn, m_hl, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
        opp_bn_gt = build_directional_opportunity(m_bn, m_gt, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
        opp_gt_hl = build_directional_opportunity(
            _mk_mkt("gate", "INITUSDT", 1.000, 1.001, fr=-0.02, iv=4, prem=-0.1, next_time=next_4h, index_price=1.00, now=t0),
            _mk_mkt("hyperliquid", "INITUSDT", 1.042, 1.043, fr=-0.10, iv=4, prem=-0.3, next_time=next_4h, index_price=1.04, now=t0),
            mode="FF",
            buy_fee_pct=0.05,
            sell_fee_pct=0.05,
            validate_identity=False,
        )

        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(repush_cooldown_seconds=300.0, route_switch_min_hold_seconds=60.0),
        )
        dismissed = await engine.reconcile_active_signals([opp_bn_hl], markets=[m_bn, m_hl, m_gt, m_ok], now=t0)
        assert dismissed == 1
        rec_hl = await repo.get("init-hl-1")
        assert rec_hl is not None and rec_hl["status"] == "INVALIDATED"
        recent = await repo.list_latest_delivered_by_group("SPREAD_REVERSION", ["INITUSDT"], now_ms=t0_ms + 5_000)
        assert recent["INITUSDT"]["blocked_legs"] == [["hyperliquid", "future"]]

        # 下一拍（5s 后，处于 300s 冷却期内）：
        # 先验证含毒腿 HL 的 gate→hl 仍受冷却压制
        m_gt_clean = _mk_mkt("gate", "INITUSDT", 1.000, 1.001, fr=-0.02, iv=4, prem=-0.1, next_time=next_4h, index_price=1.00, now=t0 + timedelta(seconds=5))
        m_hl_calm = _mk_mkt("hyperliquid", "INITUSDT", 1.042, 1.043, fr=-0.10, iv=4, prem=-0.3, next_time=next_4h, index_price=1.04, now=t0 + timedelta(seconds=5))
        w_gt_hl = await engine.evaluate_spread_opportunities(
            [opp_gt_hl],
            [m_gt_clean, m_hl_calm, m_ok],
            RiskSettings(),
            now=t0 + timedelta(seconds=5),
        )
        assert w_gt_hl == []

        # 再验证不含毒腿 HL 的健康路线 binance→gate 零等待立即放行！
        w_bn_gt = await engine.evaluate_spread_opportunities(
            [opp_bn_gt],
            [m_bn, m_gt, m_ok],
            RiskSettings(),
            now=t0 + timedelta(seconds=10),
        )
        assert len(w_bn_gt) == 1
        assert w_bn_gt[0].route["buy_exchange"] == "binance" and w_bn_gt[0].route["sell_exchange"] == "gate"
        # 关闭 8a 活跃信号，避免 10 分钟后的 8c 巡检将其计入 TTL 到期撤旧数
        await repo.mark_pending_dismiss(w_bn_gt[0].signal_id, status="DISMISSED", reason="test-cleanup", now_ms=t0_ms + 11_000)

        # --- 8b: 60s 驻留期内老路线资费倒挂（est_net_room <= 0）-> 1 拍原子换路，不被 60s 驻留卡死 ---
        t1 = t0 + timedelta(minutes=10)
        t1_ms = int(t1.timestamp() * 1000)
        for s_ex in ("okx", "gate"):
            _seed_structural_baseline(baseline, baseline_route_key("FF", "RELAYUSDT", "binance", "future", s_ex, "future"), p50_val=2.00, now=t1)
        old_key = signal_key_for_route("SPREAD_REVERSION", "FF", "RELAYUSDT", "binance", "future", "okx", "future")
        old_act = SemiAutoSignalCandidate(
            signal_id="relay-old-1",
            signal_key=old_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="RELAYUSDT",
            pair_type="FF",
            route={"symbol": "RELAYUSDT", "pair_type": "FF", "buy_exchange": "binance", "buy_market_type": "future", "sell_exchange": "okx", "sell_market_type": "future"},
            metrics={"open_spread_pct": 2.90, "conservative_net_edge_pct": 2.50},
            red_flags=(),
            score=80.0,
            expires_at_ms=t1_ms + 180_000,
            created_at_ms=t1_ms - 10_000,  # 仅存活 10s（< 60s 最短驻留期）
        )
        await repo.upsert_actionable(old_act, now_ms=t1_ms - 10_000)
        await repo.record_delivery_outcome("relay-old-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t1_ms - 9_000)

        r_bn = _mk_mkt("binance", "RELAYUSDT", 0.999, 1.000, fr=0.0, iv=4, prem=-0.1, next_time=t1 + timedelta(hours=2), now=t1)
        # 老路线 binance→okx：open≈2.60%, P50=2.00% -> 回归空间 0.60%，4h 逆风 -0.80% -> est_net_room <= 0（非 TRAP 仅倒挂）
        r_ok = _mk_mkt("okx", "RELAYUSDT", 1.0265, 1.0270, fr=-0.20, iv=1, prem=-1.2, next_time=t1 + timedelta(minutes=30), now=t1)
        # 健康新路线 binance→gate：open≈3.60%, 0 逆风
        r_gt = _mk_mkt("gate", "RELAYUSDT", 1.0365, 1.0370, fr=0.0, iv=4, prem=-0.1, next_time=t1 + timedelta(hours=2), now=t1)
        r_bg = _mk_mkt("bitget", "RELAYUSDT", 1.000, 1.001, fr=0.0, iv=4, prem=0.0, next_time=t1 + timedelta(hours=2), now=t1)
        opp_r_old = build_directional_opportunity(r_bn, r_ok, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
        opp_r_new = build_directional_opportunity(r_bn, r_gt, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)

        w_relay = await engine.evaluate_spread_opportunities(
            [opp_r_old, opp_r_new],
            [r_bn, r_ok, r_gt, r_bg],
            RiskSettings(),
            now=t1,
        )
        assert len(w_relay) == 1
        assert w_relay[0].route["sell_exchange"] == "gate"
        old_row = await repo.get("relay-old-1")
        assert old_row is not None and old_row["status"] == "INVALIDATED"
        assert old_row["delivery_state"] == "pending_dismiss"

        # --- 8c: 存活期静默刷新 4h 终值资费（偏差 >= 0.25% 且 >= 15s 不递增 source_version） + 3 拍击穿撤旧写入 blocked_legs ---
        t2 = t1 + timedelta(seconds=20)
        new_id = w_relay[0].signal_id
        before_row = await repo.get(new_id)
        assert before_row is not None
        ver_before = before_row["source_version"]
        # 卖腿 gate 变成 4h -0.40%（仍未击穿 1.60% 空间，但与原 0.0% 偏差 >= 0.25% 且已过 20s >= 15s）
        r_gt_drift = _mk_mkt("gate", "RELAYUSDT", 1.0365, 1.0370, fr=-0.40, iv=4, prem=-0.8, next_time=t2 + timedelta(hours=2), now=t2)
        opp_r_drift = build_directional_opportunity(r_bn, r_gt_drift, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
        d_ref = await engine.reconcile_active_signals([opp_r_drift], markets=[r_bn, r_gt_drift, r_bg], now=t2)
        assert d_ref == 0
        after_row = await repo.get(new_id)
        assert after_row is not None
        assert after_row["source_version"] == ver_before
        assert after_row["metrics"]["expected_4h_net_funding_pct"] == pytest.approx(-0.40, abs=0.05)

        # 随后 gate 4h 逆风恶化到 -1.80%（open=3.60%, effective_p50=2.00%, live_reversion_net < 0，且未触发 TRAP），连击 3 拍撤旧并写 blocked_legs
        r_gt_bleed = _mk_mkt("gate", "RELAYUSDT", 1.0365, 1.0370, fr=-0.45, iv=1, prem=-1.3, next_time=t2 + timedelta(minutes=30), now=t2 + timedelta(seconds=5))
        opp_r_bleed = build_directional_opportunity(r_bn, r_gt_bleed, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
        assert await engine.reconcile_active_signals([opp_r_bleed], markets=[r_bn, r_gt_bleed, r_bg], now=t2 + timedelta(seconds=5)) == 0
        assert await engine.reconcile_active_signals([opp_r_bleed], markets=[r_bn, r_gt_bleed, r_bg], now=t2 + timedelta(seconds=10)) == 0
        assert await engine.reconcile_active_signals([opp_r_bleed], markets=[r_bn, r_gt_bleed, r_bg], now=t2 + timedelta(seconds=15)) == 1
        bleed_row = await repo.get(new_id)
        assert bleed_row is not None and bleed_row["status"] == "INVALIDATED"
        assert "击穿可回归空间" in (bleed_row["dismiss_reason"] or "")
    finally:
        await db.close()


# =====================================================================
# ⑨ SF 缺现货 MarketSnapshot 仍精确计算永续卖腿 4h 放血
# =====================================================================
def test_09_sf_missing_spot_snapshot_still_simulates_perp_sell_leg_4h_bleed() -> None:
    now = datetime(2026, 12, 23, 6, 40, 0, tzinfo=UTC)
    next_1h = datetime(2026, 12, 23, 7, 0, 0, tzinfo=UTC)
    spot_virtual = _mk_mkt("binance", "SFONLYUSDT", 0.999, 1.000, market_type=MarketType.SPOT, now=now)
    perp_sell = _mk_mkt(
        "hyperliquid",
        "SFONLYUSDT",
        1.035,
        1.036,
        market_type=MarketType.FUTURE,
        fr=-0.80,
        iv=1,
        cap=4.0,
        floor=-4.0,
        prem=-8.5,
        next_time=next_1h,
        now=now,
    )
    opp = build_directional_opportunity(spot_virtual, perp_sell, mode="SF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    # 故意不把 spot_virtual 传入 markets（模拟 SF 缺现货 MarketSnapshot）
    regime = analyze_arb_regime(
        symbol="SFONLYUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.SPOT,
        sell_exchange="hyperliquid",
        sell_market_type=MarketType.FUTURE,
        markets=[perp_sell],
        opp=opp,
        now=now,
    )
    assert regime.projected_4h_net_funding_pct is not None
    assert regime.projected_4h_net_funding_pct <= -3.5
    assert regime.expected_4h_net_funding_pct is not None
    assert regime.expected_4h_net_funding_pct <= -3.5
    assert regime.conservative_funding_drag_pct is not None and regime.conservative_funding_drag_pct <= -3.5
    assert regime.code == "PRICED_IN_FUNDING_TRAP"


# =====================================================================
# ⑩ AIUSDT（15% 指数孤岛第 1 拍 + 第 2 拍平坦高原）降 WATCH，无 index_price 单测夹具零误伤
# =====================================================================
@pytest.mark.asyncio
async def test_10_aiusdt_new_listing_index_island_and_flat_plateau_guarded_without_hurting_legacy_fixtures() -> None:
    now = datetime(2026, 12, 23, 10, 0, 0, tzinfo=UTC)

    # 10a) 第 1 拍即拦指数孤岛：AIUSDT SF binance:spot(1.00) -> okx:future(mid=1.162, index=1.162)，跨所指数差 ≈ 15%
    m_ai_spot = _mk_mkt("binance", "AIUSDT", 0.999, 1.000, market_type=MarketType.SPOT, now=now)
    m_ai_fut = _mk_mkt("okx", "AIUSDT", 1.162, 1.163, market_type=MarketType.FUTURE, fr=0.0, iv=8, prem=0.0, index_price=1.162, now=now)
    opp_ai = build_directional_opportunity(m_ai_spot, m_ai_fut, mode="SF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    engine_a = SemiSignalEngine(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""))
    w_a = await engine_a.evaluate_spread_opportunities([opp_ai], [m_ai_spot, m_ai_fut], RiskSettings(), now=now)
    assert w_a == []
    watch_a = [w for w in engine_a.watch_queue if w["symbol"] == "AIUSDT"]
    assert watch_a and any(f["code"] == NEW_LISTING_FLAT_PLATEAU_FLAG_CODE for f in watch_a[0]["red_flags"])

    # 10b) 第 2+ 拍短基线死鱼高原（无 index_price，但已有 span>=2m、p50=15.06%、当前 15.06% 零偏离）
    baseline_b = RollingSpreadBaseline()
    rk_b = baseline_route_key("FF", "PLATUSDT", "binance", "future", "okx", "future")
    baseline_b.observe(rk_b, 15.06, int((now - timedelta(minutes=5)).timestamp()))
    baseline_b.observe(rk_b, 15.06, int((now - timedelta(minutes=1)).timestamp()))
    m_pl_b = _mk_mkt("binance", "PLATUSDT", 0.999, 1.000, fr=0.0, iv=8, prem=0.0, index_price=None, now=now)
    m_pl_s = _mk_mkt("okx", "PLATUSDT", 1.162, 1.163, fr=0.0, iv=8, prem=0.0, index_price=None, now=now)
    opp_pl = build_directional_opportunity(m_pl_b, m_pl_s, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    engine_b = SemiSignalEngine(baseline=baseline_b, event_intel=EventIntelContextReader(""))
    w_b = await engine_b.evaluate_spread_opportunities([opp_pl], [m_pl_b, m_pl_s], RiskSettings(), now=now)
    assert w_b == []
    watch_b = [w for w in engine_b.watch_queue if w["symbol"] == "PLATUSDT"]
    assert watch_b and any(f["code"] == NEW_LISTING_FLAT_PLATEAU_FLAG_CODE for f in watch_b[0]["red_flags"])

    # 10c) 无 index_price 的常规冷启新币脉冲第 1 拍 -> 正常通过 ACTIONABLE，零误伤
    m_leg_b = _mk_mkt("binance", "LEGUSDT", 0.999, 1.000, fr=0.0, iv=8, prem=0.0, index_price=None, now=now)
    m_leg_s = _mk_mkt("okx", "LEGUSDT", 1.025, 1.026, fr=0.0, iv=8, prem=0.0, index_price=None, now=now)
    m_leg_g = _mk_mkt("gate", "LEGUSDT", 1.000, 1.001, fr=0.0, iv=8, prem=0.0, index_price=None, now=now)
    opp_leg = build_directional_opportunity(m_leg_b, m_leg_s, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    engine_c = SemiSignalEngine(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""))
    w_c = await engine_c.evaluate_spread_opportunities([opp_leg], [m_leg_b, m_leg_s, m_leg_g], RiskSettings(), now=now)
    assert len(w_c) == 1 and w_c[0].symbol == "LEGUSDT"


# =====================================================================
# ⑪ 红队复核专项：OKX next_period 当期锁低后放血精准识别毒腿 + 第 2 刀融合 + 研判台 TWAP 保护不误报重置
# =====================================================================
@pytest.mark.asyncio
async def test_11_redteam_okx_locked_blocked_legs_next_period_and_dossier_twap_guard() -> None:
    from types import SimpleNamespace
    from app.services.semi_signal_engine import _funding_headwind_blocked_legs
    from app.services.triage_dossier import DossierRouteSpec, TriageDossierService

    # 11a) OKX next_period 当期锁低 -0.01%（effective_funding_rate_pct=-0.01%），溢价回弹至 -1.6%（稳态仅 -0.19%/h），
    #      但第 2 刀 funding_next_rate_pct=-1.20%：唯有 idx==1 融合第 2 刀才能让 unattenuated 4h 击穿 -1.0% 触发 TRAP，
    #      且 _funding_headwind_blocked_legs 经 projected_4h_cf_pct 精准识别 okx 毒腿（不再返回 []）
    now = datetime(2026, 12, 23, 6, 30, 0, tzinfo=UTC)
    bn = _mk_mkt("binance", "OKXLOCKUSDT", 0.999, 1.000, fr=0.01, iv=4, prem=0.0, next_time=now + timedelta(hours=2), now=now)
    okx = _mk_mkt(
        "okx",
        "OKXLOCKUSDT",
        1.018,
        1.019,
        fr=-0.01,
        iv=1,
        cap=2.0,
        floor=-2.0,
        prem=-1.6,
        next_time=now + timedelta(hours=1, minutes=30),  # next_period 下下期折叠至 +30m
        now=now,
    ).model_copy(update={"funding_method": "next_period", "funding_next_rate_pct": -1.20})
    opp = build_directional_opportunity(bn, okx, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    reg = analyze_arb_regime(
        symbol="OKXLOCKUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
        markets=[bn, okx],
        opp=opp,
        baseline_p50_pct=1.40,
        delta_from_p50_pct=opp.open_spread_pct - 1.40,
        p50_is_structural=True,
        now=now,
    )
    assert reg.sell_leg.projected_4h_cf_pct is not None and reg.sell_leg.projected_4h_cf_pct <= -1.0
    assert reg.code == "PRICED_IN_FUNDING_TRAP"
    hw_legs = _funding_headwind_blocked_legs(
        reg,
        {"buy_exchange": "binance", "buy_market_type": "future", "sell_exchange": "okx", "sell_market_type": "future"},
    )
    assert hw_legs == [["okx", "future"]]

    # 11b) 研判台 CPUSDT（4h 进度 47.9%）：TWAP 爬升终值对齐同步生效于 funding_block，且不误报 FUNDING_RESET_WINDOW
    settle_at = datetime(2026, 12, 18, 17, 0, 0, tzinfo=UTC)
    t_cp = settle_at - timedelta(minutes=125)
    cp_okx = _mk_mkt("okx", "CPUSDT", 0.005006, 0.005012, fr=-0.712, iv=4, cap=1.0, floor=-1.0, prem=-6.93, next_time=settle_at, now=t_cp)
    cp_bybit = _mk_mkt("bybit", "CPUSDT", 0.005068, 0.005074, fr=-0.769, iv=4, cap=2.5, floor=-2.5, prem=-4.91, next_time=settle_at, now=t_cp)
    cp_opp = build_directional_opportunity(cp_okx, cp_bybit, mode="FF", buy_fee_pct=0.075, sell_fee_pct=0.075, validate_identity=False)
    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [cp_okx, cp_bybit], get_opportunities=lambda: [cp_opp]),
        orderbook_validator=None,
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=10),
    )
    dossier_svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""))
    dossier = await dossier_svc.build_dossier(
        app_state,
        DossierRouteSpec("CPUSDT", "FF", "okx", MarketType.FUTURE, "bybit", MarketType.FUTURE),
        now=t_cp,
    )
    assert dossier["verdict"]["level"] == "RED_BLOCKED"
    assert any(f["code"] == TRAP_FLAG_CODE for f in dossier["verdict"]["hard_flags"])
    assert not any(f["code"] == FUNDING_RESET_FLAG_CODE for f in dossier["verdict"]["soft_warnings"])
    imm = dossier["funding_and_events"]["immediate_settlement"]
    assert imm is not None and imm["ok"] is False
    assert imm["immediate_net_cashflow_pct"] is not None and imm["immediate_net_cashflow_pct"] < -1.0


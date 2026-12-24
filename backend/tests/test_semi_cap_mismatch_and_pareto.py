"""P0-a 封顶不对称尾部风控、质量分底线与同币帕累托择优升级（L2 冻结蓝图 v1）10 项专项单测。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import RiskSettings
from app.services.arb_regime_analyzer import (
    CAP_MISMATCH_FLAG_CODE,
    TRAP_FLAG_CODE,
    _evaluate_cap_symmetry_and_stress,
    analyze_arb_regime,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import OrderBookDepthValidator
from app.services.semi_signal_engine import (
    LOW_QUALITY_SCORE_FLAG_CODE,
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    _compute_structural_risk_penalty,
    _select_pareto_companion,
    baseline_route_key,
    render_semi_signal_pingdeck_payload,
    signal_key_for_route,
)
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


class _StubBookAdapter:
    def __init__(self, name: str, books: dict[str, OrderBookSnapshot]) -> None:
        self.name = name
        self._books = books
        self.fetch_calls: list[str] = []

    async def fetch_order_book(
        self, symbol: str, market_type: MarketType, raw_symbol: str, limit: int = 20
    ) -> OrderBookSnapshot | None:
        self.fetch_calls.append(symbol)
        return self._books.get(raw_symbol) or self._books.get(symbol)


def _mk_mkt(
    exchange: str,
    symbol: str,
    bid: float,
    ask: float,
    *,
    market_type: MarketType = MarketType.FUTURE,
    fr: float | None = 0.01,
    next_fr: float | None = None,
    iv: int | None = 8,
    next_time: datetime | None = None,
    cap: float | None = 2.0,
    floor: float | None = -2.0,
    prem: float | None = 0.0,
    index_price: float | None = None,
    mark_price: float | None = None,
    vol: float = 10_000_000.0,
    funding_method: str | None = None,
    funding_formula_type: str | None = None,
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
        funding_next_rate_pct=None if market_type == MarketType.SPOT else next_fr,
        funding_interval_hours=None if market_type == MarketType.SPOT else iv,
        funding_next_time=None if market_type == MarketType.SPOT else next_time,
        funding_cap_pct=None if market_type == MarketType.SPOT else cap,
        funding_floor_pct=None if market_type == MarketType.SPOT else floor,
        premium_index_pct=None if market_type == MarketType.SPOT else prem,
        index_price=index_price,
        mark_price=mark_price,
        funding_method=funding_method,
        funding_formula_type=funding_formula_type,
        timestamp=now,
        raw_symbol=symbol,
    )


def _mk_opp(buy_leg: MarketSnapshot, sell_leg: MarketSnapshot):
    return build_directional_opportunity(
        buy_leg,
        sell_leg,
        mode="FF",
        buy_fee_pct=0.05,
        sell_fee_pct=0.05,
        safety_slippage_pct=0.05,
        validate_identity=False,
    )


def _mk_book(exchange: str, symbol: str, bid: float, ask: float, size: float, now: datetime) -> OrderBookSnapshot:
    return OrderBookSnapshot(
        exchange=exchange,
        symbol=symbol,
        raw_symbol=symbol,
        market_type=MarketType.FUTURE,
        bids=[OrderBookLevel(price=bid, size=size)],
        asks=[OrderBookLevel(price=ask, size=size)],
        timestamp=now,
    )


def _seed_baseline(
    baseline: RollingSpreadBaseline,
    rk: str,
    *,
    p50_val: float,
    now: datetime,
    buckets: int = 20,
    jitter: float = 0.02,
) -> None:
    for i in range(buckets):
        ts_s = int((now - timedelta(minutes=15 * (buckets - i))).timestamp())
        delta = jitter if (i % 2 == 0) else -jitter
        baseline.observe(rk, p50_val + delta, ts_s)


@pytest.mark.asyncio
async def test_01_diausdt_cold_start_cap_mismatch_hard_trap_blocked() -> None:
    """① DIAUSDT 冷启复现：gate (1h ±2%) → bybit (1h ±5%)（-18.9%、缺 Bybit 溢价、无 P50）首拍硬 TRAP 拦死，绝不以 7 分进待判。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 23, 10, 30, tzinfo=UTC)
        next_settle = now + timedelta(minutes=30)
        gate_m = _mk_mkt(
            "gate", "DIAUSDT", 0.999, 1.000,
            fr=-1.934, iv=1, next_time=next_settle, cap=2.0, floor=-2.0, prem=-18.94, vol=8_000_000.0, now=now,
        )
        bybit_m = _mk_mkt(
            "bybit", "DIAUSDT", 1.037, 1.038,
            fr=-2.075, iv=1, next_time=next_settle, cap=5.0, floor=-5.0, prem=None, vol=8_000_000.0, now=now,
        )
        opp = _mk_opp(gate_m, bybit_m)
        assert opp is not None

        regime = analyze_arb_regime(
            symbol="DIAUSDT",
            buy_exchange="gate",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="bybit",
            sell_market_type=MarketType.FUTURE,
            markets=[gate_m, bybit_m],
            opp=opp,
            now=now,
        )
        assert regime.cap_mismatch_risk is True
        assert regime.cap_asymmetry_excess_4h_pct <= -0.60
        assert regime.cap_mismatch_stress_4h_pct is not None and regime.cap_mismatch_stress_4h_pct <= -1.50
        assert regime.code == "PRICED_IN_FUNDING_TRAP"
        assert "封顶不对称" in regime.headline

        validator = OrderBookDepthValidator([
            _StubBookAdapter("gate", {"DIAUSDT": _mk_book("gate", "DIAUSDT", 0.999, 1.000, 3000.0, now)}),
            _StubBookAdapter("bybit", {"DIAUSDT": _mk_book("bybit", "DIAUSDT", 1.037, 1.038, 3000.0, now)}),
        ])
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,
            repo=repo,
            semi_relaxed_trial_enabled=False,
        )
        winners = await engine.evaluate_spread_opportunities([opp], [gate_m, bybit_m], RiskSettings(), now=now)
        assert winners == []
        assert any(
            any(f.get("code") == TRAP_FLAG_CODE for f in w.get("red_flags", []))
            for w in engine.watch_queue
        )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_02_diausdt_gate_binance_symmetric_cap_neutralized_wins() -> None:
    """② DIAUSDT gate (1h ±2%) → binance (1h ±2%) 命中 symmetric_cap_neutralized 减罚并以高分唯一胜出。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 23, 10, 30, tzinfo=UTC)
        next_settle = now + timedelta(minutes=30)
        gate_m = _mk_mkt(
            "gate", "DIAUSDT", 0.999, 1.000,
            fr=-1.946, iv=1, next_time=next_settle, cap=2.0, floor=-2.0, prem=-16.20, vol=8_000_000.0, now=now,
        )
        bn_m = _mk_mkt(
            "binance", "DIAUSDT", 1.0195, 1.0205,
            fr=-1.944, iv=1, next_time=next_settle, cap=2.0, floor=-2.0, prem=-18.42, vol=10_000_000.0, now=now,
        )
        bybit_m = _mk_mkt(
            "bybit", "DIAUSDT", 1.037, 1.038,
            fr=-2.075, iv=1, next_time=next_settle, cap=5.0, floor=-5.0, prem=-18.98, vol=8_000_000.0, now=now,
        )
        opp_safe = _mk_opp(gate_m, bn_m)
        opp_trap = _mk_opp(gate_m, bybit_m)
        assert opp_safe is not None and opp_trap is not None

        regime_safe = analyze_arb_regime(
            symbol="DIAUSDT",
            buy_exchange="gate",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="binance",
            sell_market_type=MarketType.FUTURE,
            markets=[gate_m, bn_m, bybit_m],
            opp=opp_safe,
            now=now,
        )
        assert regime_safe.symmetric_cap_neutralized is True
        assert regime_safe.cap_mismatch_risk is False
        assert regime_safe.code != "PRICED_IN_FUNDING_TRAP"

        pen_sym = _compute_structural_risk_penalty(
            funding_drag_pct=0.0, max_abs_prem_pct=18.42, symmetric_cap_neutralized=True
        )
        pen_raw = _compute_structural_risk_penalty(
            funding_drag_pct=0.0, max_abs_prem_pct=18.42, symmetric_cap_neutralized=False
        )
        assert pen_sym == pytest.approx(pen_raw * 0.35, abs=1e-4)

        validator = OrderBookDepthValidator([
            _StubBookAdapter("gate", {"DIAUSDT": _mk_book("gate", "DIAUSDT", 0.999, 1.000, 3000.0, now)}),
            _StubBookAdapter("binance", {"DIAUSDT": _mk_book("binance", "DIAUSDT", 1.0195, 1.0205, 3000.0, now)}),
            _StubBookAdapter("bybit", {"DIAUSDT": _mk_book("bybit", "DIAUSDT", 1.037, 1.038, 3000.0, now)}),
        ])
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,
            repo=repo,
            semi_relaxed_trial_enabled=False,
        )
        winners = await engine.evaluate_spread_opportunities(
            [opp_trap, opp_safe], [gate_m, bn_m, bybit_m], RiskSettings(), now=now
        )
        assert len(winners) == 1
        assert winners[0].route["buy_exchange"] == "gate"
        assert winners[0].route["sell_exchange"] == "binance"
        assert winners[0].metrics["symmetric_cap_neutralized"] is True
        assert winners[0].score >= 30.0
    finally:
        await db.close()


def test_03_positive_premium_low_premium_and_huge_impulse_no_false_positive() -> None:
    """③ 正溢价对称验证 + 低溢价 2% vs 5% 零误杀 + +10% 爆仓脉冲仅软标不误杀。"""
    now = datetime(2026, 12, 23, 10, 30, tzinfo=UTC)
    next_settle = now + timedelta(minutes=30)

    b_pos = _mk_mkt("binance", "POSUSDT", 1.0, 1.001, fr=1.95, iv=1, next_time=next_settle, cap=2.0, floor=-2.0, prem=18.0, now=now)
    s_pos = _mk_mkt("gate", "POSUSDT", 1.021, 1.022, fr=1.95, iv=1, next_time=next_settle, cap=2.0, floor=-2.0, prem=17.5, now=now)
    opp_pos = _mk_opp(b_pos, s_pos)
    r_pos = analyze_arb_regime(
        symbol="POSUSDT", buy_exchange="binance", buy_market_type=MarketType.FUTURE,
        sell_exchange="gate", sell_market_type=MarketType.FUTURE,
        markets=[b_pos, s_pos], opp=opp_pos, now=now,
    )
    assert r_pos.symmetric_cap_neutralized is True
    assert r_pos.cap_mismatch_risk is False

    b_low = _mk_mkt("gate", "LOWUSDT", 1.0, 1.001, fr=-0.30, iv=1, next_time=next_settle, cap=2.0, floor=-2.0, prem=-2.5, now=now)
    s_low = _mk_mkt("bybit", "LOWUSDT", 1.018, 1.019, fr=-0.30, iv=1, next_time=next_settle, cap=5.0, floor=-5.0, prem=-2.5, now=now)
    opp_low = _mk_opp(b_low, s_low)
    r_low = analyze_arb_regime(
        symbol="LOWUSDT", buy_exchange="gate", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[b_low, s_low], opp=opp_low, now=now,
    )
    assert r_low.cap_mismatch_risk is False
    assert r_low.cap_asymmetry_excess_4h_pct == pytest.approx(0.0, abs=1e-6)

    b_imp = _mk_mkt("gate", "IMPUSDT", 1.0, 1.001, fr=-1.95, iv=1, next_time=next_settle, cap=2.0, floor=-2.0, prem=-18.5, now=now)
    s_imp = _mk_mkt("bybit", "IMPUSDT", 1.11, 1.111, fr=-2.10, iv=1, next_time=next_settle, cap=5.0, floor=-5.0, prem=-18.8, now=now)
    opp_imp = _mk_opp(b_imp, s_imp)
    r_imp = analyze_arb_regime(
        symbol="IMPUSDT", buy_exchange="gate", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[b_imp, s_imp], opp=opp_imp, now=now,
    )
    assert r_imp.cap_mismatch_risk is True
    assert r_imp.code != "PRICED_IN_FUNDING_TRAP"


def test_04_p0_1_guards_zero_settle_phase_offset_cross_interval_and_none_4h() -> None:
    """④ P0-1 守门：双 8h 零结算与错相 4h 禁伪触发对称封顶；跨周期离散错配不漏拦；unattenuated_4h=None 时 excess=0。"""
    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)

    next_6h = now + timedelta(hours=6)
    b_8h = _mk_mkt("gate", "E8HUSDT", 1.0, 1.001, fr=-2.0, iv=8, next_time=next_6h, cap=2.0, floor=-2.0, prem=-5.0, now=now)
    s_8h = _mk_mkt("binance", "E8HUSDT", 1.02, 1.021, fr=-2.0, iv=8, next_time=next_6h, cap=2.0, floor=-2.0, prem=-5.0, now=now)
    opp_8h = _mk_opp(b_8h, s_8h)
    r_8h = analyze_arb_regime(
        symbol="E8HUSDT", buy_exchange="gate", buy_market_type=MarketType.FUTURE,
        sell_exchange="binance", sell_market_type=MarketType.FUTURE,
        markets=[b_8h, s_8h], opp=opp_8h, now=now,
    )
    assert r_8h.symmetric_cap_neutralized is False

    b_4h = _mk_mkt("gate", "P4HUSDT", 1.0, 1.001, fr=-2.0, iv=4, next_time=now + timedelta(hours=1), cap=2.0, floor=-2.0, prem=-8.0, now=now)
    s_4h = _mk_mkt("binance", "P4HUSDT", 1.02, 1.021, fr=-2.0, iv=4, next_time=now + timedelta(hours=2), cap=2.0, floor=-2.0, prem=-8.0, now=now)
    opp_4h = _mk_opp(b_4h, s_4h)
    r_4h = analyze_arb_regime(
        symbol="P4HUSDT", buy_exchange="gate", buy_market_type=MarketType.FUTURE,
        sell_exchange="binance", sell_market_type=MarketType.FUTURE,
        markets=[b_4h, s_4h], opp=opp_4h, now=now,
    )
    assert r_4h.symmetric_cap_neutralized is False

    b_iv4 = _mk_mkt("gate", "XMUSDT", 1.0, 1.001, fr=-1.95, iv=4, next_time=now + timedelta(hours=3), cap=2.0, floor=-2.0, prem=-15.0, now=now)
    s_iv1 = _mk_mkt("bybit", "XMUSDT", 1.025, 1.026, fr=-1.80, iv=1, next_time=now + timedelta(minutes=30), cap=5.0, floor=-5.0, prem=-15.0, now=now)
    opp_xm = _mk_opp(b_iv4, s_iv1)
    r_xm = analyze_arb_regime(
        symbol="XMUSDT", buy_exchange="gate", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[b_iv4, s_iv1], opp=opp_xm, now=now,
    )
    assert r_xm.cap_mismatch_risk is True
    assert r_xm.cap_asymmetry_excess_4h_pct <= -0.60

    res_none = _evaluate_cap_symmetry_and_stress(
        buy_state=r_xm.buy_leg,
        sell_state=r_xm.sell_leg,
        buy_proj_w=None,
        sell_proj_w=None,
        guarded_buy=b_iv4,
        guarded_sell=s_iv1,
        unattenuated_4h=None,
        spot_med=None,
        now=now,
    )
    assert res_none[2] == 0.0
    assert res_none[0] is False


def test_05_p0_2_okx_next_period_and_p1_1_common_mode_additive_shock() -> None:
    """⑤ P0-2 / P1-1 守门：OKX next_period 不篡改已锁 index==0；共模加法冲击覆盖买腿 -4% 配卖腿 +0.1%。"""
    now = datetime(2026, 12, 23, 10, 30, tzinfo=UTC)
    next_1h = now + timedelta(minutes=30)

    gate_m = _mk_mkt("gate", "OKXUSDT", 1.0, 1.001, fr=-1.95, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=-18.0, now=now)
    okx_m = _mk_mkt(
        "okx", "OKXUSDT", 1.028, 1.029,
        fr=-0.20, iv=1, next_time=next_1h + timedelta(hours=1), cap=5.0, floor=-5.0, prem=-18.0,
        funding_method="next_period", now=now,
    )
    opp_okx = _mk_opp(gate_m, okx_m)
    r_okx = analyze_arb_regime(
        symbol="OKXUSDT", buy_exchange="gate", buy_market_type=MarketType.FUTURE,
        sell_exchange="okx", sell_market_type=MarketType.FUTURE,
        markets=[gate_m, okx_m], opp=opp_okx, now=now,
    )
    assert r_okx.cap_mismatch_risk is True
    assert r_okx.cap_mismatch_stress_4h_pct is not None
    assert -6.5 < r_okx.cap_mismatch_stress_4h_pct < -1.0

    b_mix = _mk_mkt("gate", "MIXUSDT", 1.0, 1.001, fr=-0.50, iv=1, next_time=next_1h, cap=0.5, floor=-0.5, prem=-4.0, now=now)
    s_mix = _mk_mkt("bybit", "MIXUSDT", 1.015, 1.016, fr=0.01, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=0.1, now=now)
    opp_mix = _mk_opp(b_mix, s_mix)
    r_mix = analyze_arb_regime(
        symbol="MIXUSDT", buy_exchange="gate", buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE,
        markets=[b_mix, s_mix], opp=opp_mix, now=now,
    )
    assert r_mix.cap_mismatch_stress_4h_pct is not None
    assert r_mix.cap_mismatch_stress_4h_pct < (r_mix.expected_4h_net_funding_pct or 0.0)


@pytest.mark.asyncio
async def test_06_p0_3_p0_4_score_floor_no_leg_blocking_and_zombie_cleanup() -> None:
    """⑥ P0-3/P0-4 守门：score<18 拦、21 放行；LOW_QUALITY_SCORE 不写 blocked_legs；封顶错配撤旧仅封 bybit 让 gate→binance 零等待接棒；老卡跌破 14 连 3 拍撤僵尸。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 23, 11, 0, tzinfo=UTC)
        next_1h = now + timedelta(minutes=30)

        g_m = _mk_mkt("gate", "SCRUSDT", 1.0, 1.001, fr=0.0, iv=8, next_time=now + timedelta(hours=6), cap=2.0, floor=-2.0, prem=0.0, index_price=1.00, vol=600_000.0, now=now)
        # reversion_net = (0.75 - 0.35) - 0.15 = +0.25% >= 0.20%（过门禁），跨所指数劈叉(12%) 扣满 12 分将质量分压至 ~13.0 (< 14.0)
        b_bad = _mk_mkt("bybit", "SCRUSDT", 1.0085, 1.0095, fr=0.0, iv=8, next_time=now + timedelta(hours=6), cap=2.0, floor=-2.0, prem=0.0, index_price=1.12, vol=600_000.0, now=now)
        b_ok = _mk_mkt("binance", "SCRUSDT", 1.012, 1.013, fr=0.0, iv=8, next_time=now + timedelta(hours=6), cap=2.0, floor=-2.0, prem=0.0, index_price=1.00, vol=1_200_000.0, now=now)
        baseline = RollingSpreadBaseline()
        rk_bad = baseline_route_key("FF", "SCRUSDT", "gate", "future", "bybit", "future")
        rk_ok = baseline_route_key("FF", "SCRUSDT", "gate", "future", "binance", "future")
        _seed_baseline(baseline, rk_bad, p50_val=0.35, now=now)
        _seed_baseline(baseline, rk_ok, p50_val=0.30, now=now)

        opp_bad = _mk_opp(g_m, b_bad)
        opp_ok = _mk_opp(g_m, b_ok)
        assert opp_bad is not None and opp_ok is not None
        validator = OrderBookDepthValidator([
            _StubBookAdapter("gate", {"SCRUSDT": _mk_book("gate", "SCRUSDT", 1.0, 1.001, 1000.0, now)}),
            _StubBookAdapter("bybit", {"SCRUSDT": _mk_book("bybit", "SCRUSDT", 1.0085, 1.0095, 1000.0, now)}),
            _StubBookAdapter("binance", {"SCRUSDT": _mk_book("binance", "SCRUSDT", 1.012, 1.013, 1000.0, now)}),
        ])
        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,
            repo=repo,
            semi_relaxed_trial_enabled=False,
        )
        w_bad = await engine.evaluate_spread_opportunities([opp_bad], [g_m, b_bad], RiskSettings(), now=now)
        assert w_bad == []
        assert any(
            any(f.get("code") == LOW_QUALITY_SCORE_FLAG_CODE for f in item.get("red_flags", []))
            for item in engine.watch_queue
        )
        w_ok = await engine.evaluate_spread_opportunities([opp_ok], [g_m, b_ok], RiskSettings(), now=now + timedelta(seconds=5))
        assert len(w_ok) == 1 and w_ok[0].score >= 18.0

        repo2 = SemiSignalRepository(db)
        sig_key_old = signal_key_for_route("SPREAD_REVERSION", "FF", "RELUSDT", "gate", "future", "bybit", "future")
        old_cand = SemiAutoSignalCandidate(
            signal_id="rel-old-1",
            signal_key=sig_key_old,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="RELUSDT",
            pair_type="FF",
            route={
                "symbol": "RELUSDT", "pair_type": "FF",
                "buy_exchange": "gate", "buy_market_type": "future", "buy_raw_symbol": "RELUSDT", "buy_hl_dex": None,
                "sell_exchange": "bybit", "sell_market_type": "future", "sell_raw_symbol": "RELUSDT", "sell_hl_dex": None,
            },
            metrics={"open_spread_pct": 3.5, "conservative_net_edge_pct": 2.0},
            red_flags=(),
            score=50.0,
            expires_at_ms=int((now + timedelta(minutes=3)).timestamp() * 1000),
            created_at_ms=int(now.timestamp() * 1000),
        )
        await repo2.upsert_actionable(old_cand, now_ms=int(now.timestamp() * 1000))
        await repo2.record_delivery_outcome("rel-old-1", expected_state="pending_push", ok=True, retryable=False, now_ms=int(now.timestamp() * 1000))

        t10 = now + timedelta(seconds=10)
        g_rel = _mk_mkt("gate", "RELUSDT", 0.999, 1.000, fr=-1.94, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=-18.5, vol=8_000_000.0, now=t10)
        bb_rel = _mk_mkt("bybit", "RELUSDT", 1.035, 1.036, fr=-2.10, iv=1, next_time=next_1h, cap=5.0, floor=-5.0, prem=-18.8, vol=8_000_000.0, now=t10)
        bn_rel = _mk_mkt("binance", "RELUSDT", 1.022, 1.023, fr=-1.94, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=-18.2, vol=8_000_000.0, now=t10)
        opp_rel_trap = _mk_opp(g_rel, bb_rel)
        opp_rel_safe = _mk_opp(g_rel, bn_rel)
        assert opp_rel_trap is not None and opp_rel_safe is not None

        val2 = OrderBookDepthValidator([
            _StubBookAdapter("gate", {"RELUSDT": _mk_book("gate", "RELUSDT", 0.999, 1.000, 3000.0, now)}),
            _StubBookAdapter("binance", {"RELUSDT": _mk_book("binance", "RELUSDT", 1.022, 1.023, 3000.0, now)}),
            _StubBookAdapter("bybit", {"RELUSDT": _mk_book("bybit", "RELUSDT", 1.035, 1.036, 3000.0, now)}),
        ])
        eng2 = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=val2,
            repo=repo2,
            semi_relaxed_trial_enabled=False,
        )
        dismissed_n = await eng2.reconcile_active_signals(
            [opp_rel_trap], markets=[g_rel, bb_rel, bn_rel], risk_settings=RiskSettings(), now=t10
        )
        assert dismissed_n == 1
        rec_old = await repo2.get("rel-old-1")
        assert rec_old is not None and rec_old["status"] == "INVALIDATED"
        delivered_info = await repo2.list_latest_delivered_by_group(
            "SPREAD_REVERSION", ["RELUSDT"], now_ms=int((now + timedelta(seconds=12)).timestamp() * 1000)
        )
        bl_legs = (delivered_info.get("RELUSDT") or {}).get("blocked_legs") or []
        assert ["bybit", "future"] in bl_legs
        assert ["gate", "future"] not in bl_legs
        w_relay = await eng2.evaluate_spread_opportunities(
            [opp_rel_safe], [g_rel, bn_rel], RiskSettings(), now=now + timedelta(seconds=15)
        )
        assert len(w_relay) == 1
        assert w_relay[0].route["buy_exchange"] == "gate"
        assert w_relay[0].route["sell_exchange"] == "binance"

        zom_key = signal_key_for_route("SPREAD_REVERSION", "FF", "ZOMUSDT", "gate", "future", "bybit", "future")
        zom_base = RollingSpreadBaseline()
        zom_rk = baseline_route_key("FF", "ZOMUSDT", "gate", "future", "bybit", "future")
        _seed_baseline(zom_base, zom_rk, p50_val=0.35, now=now)
        zom_cand = SemiAutoSignalCandidate(
            signal_id="zom-old-1",
            signal_key=zom_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="ZOMUSDT",
            pair_type="FF",
            route={
                "symbol": "ZOMUSDT", "pair_type": "FF",
                "buy_exchange": "gate", "buy_market_type": "future", "buy_raw_symbol": "ZOMUSDT", "buy_hl_dex": None,
                "sell_exchange": "bybit", "sell_market_type": "future", "sell_raw_symbol": "ZOMUSDT", "sell_hl_dex": None,
            },
            metrics={"open_spread_pct": 1.2, "conservative_net_edge_pct": 0.6},
            red_flags=(),
            score=40.0,
            expires_at_ms=int((now + timedelta(minutes=5)).timestamp() * 1000),
            created_at_ms=int(now.timestamp() * 1000),
        )
        await repo2.upsert_actionable(zom_cand, now_ms=int(now.timestamp() * 1000))
        await repo2.record_delivery_outcome(
            "zom-old-1", expected_state="pending_push", ok=True, retryable=False, now_ms=int(now.timestamp() * 1000)
        )
        g_z = _mk_mkt("gate", "ZOMUSDT", 1.0, 1.001, fr=0.0, iv=8, next_time=now + timedelta(hours=6), cap=2.0, floor=-2.0, prem=0.0, index_price=1.00, vol=600_000.0, now=now)
        b_z = _mk_mkt("bybit", "ZOMUSDT", 1.0085, 1.0095, fr=0.0, iv=8, next_time=now + timedelta(hours=6), cap=2.0, floor=-2.0, prem=0.0, index_price=1.12, vol=600_000.0, now=now)
        opp_z = _mk_opp(g_z, b_z)
        assert opp_z is not None
        val_z = OrderBookDepthValidator([
            _StubBookAdapter("gate", {"ZOMUSDT": _mk_book("gate", "ZOMUSDT", 1.0, 1.001, 1000.0, now)}),
            _StubBookAdapter("bybit", {"ZOMUSDT": _mk_book("bybit", "ZOMUSDT", 1.0085, 1.0095, 1000.0, now)}),
        ])
        eng_z = SemiSignalEngine(
            baseline=zom_base,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=val_z,
            repo=repo2,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=3),
            semi_relaxed_trial_enabled=False,
        )
        for tick in range(2):
            t_cur = now + timedelta(seconds=5 * (tick + 1))
            val_z._ladder_cache.clear()
            await eng_z.evaluate_spread_opportunities([opp_z], [g_z, b_z], RiskSettings(), now=t_cur)
            rec = await repo2.get("zom-old-1")
            assert rec is not None and rec["status"] == "ACTIVE"
        val_z._ladder_cache.clear()
        await eng_z.evaluate_spread_opportunities([opp_z], [g_z, b_z], RiskSettings(), now=now + timedelta(seconds=20))
        rec3 = await repo2.get("zom-old-1")
        assert rec3 is not None and rec3["status"] == "INVALIDATED"
        assert "质量分" in str(rec3.get("dismiss_reason") or "")
        zom_delivered = await repo2.list_latest_delivered_by_group(
            "SPREAD_REVERSION", ["ZOMUSDT"], now_ms=int((now + timedelta(seconds=25)).timestamp() * 1000)
        )
        assert not (zom_delivered.get("ZOMUSDT") or {}).get("blocked_legs")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_07_per_sym_cap_2_selects_low_drag_challenger_for_slot_2() -> None:
    """⑦ per_sym_cap=2 修复验证：不干净老路线在位时，槽 2 必选同币低逆风健康挑战者而非另一条高逆风线。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
        next_1h = now + timedelta(minutes=30)

        inc_key = signal_key_for_route("SPREAD_REVERSION", "FF", "CAPUSDT", "gate", "future", "bybit", "future")
        await repo.upsert_actionable(
            SemiAutoSignalCandidate(
                signal_id="cap-inc-1",
                signal_key=inc_key,
                strategy_type="SPREAD_REVERSION",
                tier="ACTIONABLE",
                symbol="CAPUSDT",
                pair_type="FF",
                route={
                    "symbol": "CAPUSDT", "pair_type": "FF",
                    "buy_exchange": "gate", "buy_market_type": "future", "buy_raw_symbol": "CAPUSDT", "buy_hl_dex": None,
                    "sell_exchange": "bybit", "sell_market_type": "future", "sell_raw_symbol": "CAPUSDT", "sell_hl_dex": None,
                },
                metrics={"open_spread_pct": 2.5, "conservative_net_edge_pct": 1.2},
                red_flags=(),
                score=55.0,
                expires_at_ms=int((now + timedelta(minutes=3)).timestamp() * 1000),
                created_at_ms=int((now - timedelta(seconds=90)).timestamp() * 1000),
            ),
            now_ms=int(now.timestamp() * 1000),
        )

        g_m = _mk_mkt("gate", "CAPUSDT", 1.0, 1.001, fr=0.0, iv=8, next_time=now + timedelta(hours=4), cap=2.0, floor=-2.0, prem=0.0, vol=10_000_000.0, now=now)
        bb_m = _mk_mkt("bybit", "CAPUSDT", 1.028, 1.029, fr=-0.20, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=-1.0, vol=10_000_000.0, now=now)
        ok_m = _mk_mkt("okx", "CAPUSDT", 1.032, 1.033, fr=-0.20, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=-1.0, vol=10_000_000.0, now=now)
        bn_m = _mk_mkt("binance", "CAPUSDT", 1.018, 1.019, fr=0.0, iv=8, next_time=now + timedelta(hours=4), cap=2.0, floor=-2.0, prem=0.0, vol=10_000_000.0, now=now)

        opp_inc = _mk_opp(g_m, bb_m)
        opp_noisy = _mk_opp(g_m, ok_m)
        opp_clean = _mk_opp(g_m, bn_m)
        assert opp_inc and opp_noisy and opp_clean

        bn_adapter = _StubBookAdapter("binance", {"CAPUSDT": _mk_book("binance", "CAPUSDT", 1.018, 1.019, 5000.0, now)})
        ok_adapter = _StubBookAdapter("okx", {"CAPUSDT": _mk_book("okx", "CAPUSDT", 1.032, 1.033, 5000.0, now)})
        validator = OrderBookDepthValidator([
            _StubBookAdapter("gate", {"CAPUSDT": _mk_book("gate", "CAPUSDT", 1.0, 1.001, 5000.0, now)}),
            _StubBookAdapter("bybit", {"CAPUSDT": _mk_book("bybit", "CAPUSDT", 1.028, 1.029, 5000.0, now)}),
            bn_adapter,
            ok_adapter,
        ])
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,
            repo=repo,
            thresholds=SemiSignalThresholds(max_depth_checks_per_symbol=2),
            semi_relaxed_trial_enabled=False,
        )
        await engine.evaluate_spread_opportunities(
            [opp_inc, opp_noisy, opp_clean], [g_m, bb_m, ok_m, bn_m], RiskSettings(), now=now
        )
        assert "CAPUSDT" in bn_adapter.fetch_calls
        assert "CAPUSDT" not in ok_adapter.fetch_calls
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_08_stressed_symbols_escort_no_new_listing_and_global_cap_2() -> None:
    """⑧ stressed_symbols 受控保送：不豁免 new_listing_no_baseline；全局保送占槽 <= 2 不饿死其他常规破 P90 新币。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 23, 13, 0, tzinfo=UTC)
        next_1h = now + timedelta(minutes=30)
        baseline = RollingSpreadBaseline()

        opps = []
        markets = []
        books_gate: dict[str, OrderBookSnapshot] = {}
        books_bn: dict[str, OrderBookSnapshot] = {}
        books_bb: dict[str, OrderBookSnapshot] = {}

        for idx in range(3):
            sym = f"STR{idx}USDT"
            g_m = _mk_mkt("gate", sym, 0.999, 1.000, fr=-1.95, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=-18.5, vol=10_000_000.0, now=now)
            bb_m = _mk_mkt("bybit", sym, 1.036, 1.037, fr=-2.10, iv=1, next_time=next_1h, cap=5.0, floor=-5.0, prem=-18.8, vol=10_000_000.0, now=now)
            bn_m = _mk_mkt("binance", sym, 1.020, 1.021, fr=-1.95, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=-18.2, vol=10_000_000.0, now=now)
            rk_bn = baseline_route_key("FF", sym, "gate", "future", "binance", "future")
            for k in range(20):
                ts_s = int((now - timedelta(minutes=15 * (20 - k))).timestamp())
                val = 2.8 if k >= 17 else 1.0
                baseline.observe(rk_bn, val, ts_s)
            opps.append(_mk_opp(g_m, bb_m))
            opps.append(_mk_opp(g_m, bn_m))
            markets.extend([g_m, bb_m, bn_m])
            books_gate[sym] = _mk_book("gate", sym, 0.999, 1.000, 5000.0, now)
            books_bn[sym] = _mk_book("binance", sym, 1.020, 1.021, 5000.0, now)
            books_bb[sym] = _mk_book("bybit", sym, 1.036, 1.037, 5000.0, now)

        for idx in range(3):
            sym = f"REG{idx}USDT"
            g_m = _mk_mkt("gate", sym, 1.0, 1.001, fr=0.0, iv=8, next_time=now + timedelta(hours=4), cap=2.0, floor=-2.0, prem=0.0, vol=1_200_000.0, now=now)
            bn_m = _mk_mkt("binance", sym, 1.015, 1.016, fr=0.0, iv=8, next_time=now + timedelta(hours=4), cap=2.0, floor=-2.0, prem=0.0, vol=1_200_000.0, now=now)
            rk_reg = baseline_route_key("FF", sym, "gate", "future", "binance", "future")
            _seed_baseline(baseline, rk_reg, p50_val=0.20, now=now)
            opps.append(_mk_opp(g_m, bn_m))
            markets.extend([g_m, bn_m])
            books_gate[sym] = _mk_book("gate", sym, 1.0, 1.001, 5000.0, now)
            books_bn[sym] = _mk_book("binance", sym, 1.015, 1.016, 5000.0, now)

        bn_adapter = _StubBookAdapter("binance", books_bn)
        validator = OrderBookDepthValidator([
            _StubBookAdapter("gate", books_gate),
            bn_adapter,
            _StubBookAdapter("bybit", books_bb),
        ])
        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,
            repo=repo,
            thresholds=SemiSignalThresholds(max_depth_checks_per_round=5),
            semi_relaxed_trial_enabled=False,
        )
        winners = await engine.evaluate_spread_opportunities(
            [o for o in opps if o is not None], markets, RiskSettings(), now=now
        )
        str_checked = [s for s in bn_adapter.fetch_calls if s.startswith("STR")]
        reg_checked = [s for s in bn_adapter.fetch_calls if s.startswith("REG")]
        assert len(str_checked) <= 2
        assert len(reg_checked) >= 3
        assert len([w for w in winners if w.symbol.startswith("REG")]) == 3
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_09_pareto_companion_scheme_b_and_pingdeck_field() -> None:
    """⑨ 帕累托伴侣（方案 B）：双健康线分差 <= 10 且高价差 vs 稳健低息时精确挂 1 条 pareto_uncertain=True 并生成 PingDeck 字段；绝对占优不堆砌。"""
    now = datetime(2026, 12, 23, 14, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    def _mk_cand(
        sell_ex: str, *, score: float, open_pct: float, exp_4h: float, risk_pen: float, cap_sum: str
    ) -> SemiAutoSignalCandidate:
        return SemiAutoSignalCandidate(
            signal_id=f"sig-{sell_ex}",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "PARUSDT", "gate", "future", sell_ex, "future"),
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="PARUSDT",
            pair_type="FF",
            route={
                "symbol": "PARUSDT", "pair_type": "FF",
                "buy_exchange": "gate", "buy_market_type": "future", "buy_raw_symbol": "PARUSDT", "buy_hl_dex": None,
                "sell_exchange": sell_ex, "sell_market_type": "future", "sell_raw_symbol": "PARUSDT", "sell_hl_dex": None,
            },
            metrics={
                "open_spread_pct": open_pct,
                "executable_open_pct": open_pct,
                "conservative_net_edge_pct": open_pct - 0.15 + min(0.0, exp_4h),
                "expected_4h_net_funding_pct": exp_4h,
                "max_positive_edge_usdt": 2000.0,
                "risk_penalty": risk_pen,
                "cap_mismatch_risk": False,
                "cap_summary": cap_sum,
            },
            red_flags=(),
            score=score,
            expires_at_ms=now_ms + 180_000,
            created_at_ms=now_ms,
        )

    c_high_spread = _mk_cand("okx", score=62.0, open_pct=2.80, exp_4h=-0.50, risk_pen=8.0, cap_sum="1h±2%/1h±2%")
    c_safe = _mk_cand("binance", score=56.0, open_pct=1.93, exp_4h=0.00, risk_pen=1.5, cap_sum="1h±2%/1h±2%")
    c_dominated = _mk_cand("bitget", score=50.0, open_pct=1.50, exp_4h=-0.60, risk_pen=10.0, cap_sum="1h±2%/1h±2%")

    matched = _select_pareto_companion(c_high_spread, [c_safe, c_dominated])
    assert matched is not None
    comp, p_tag, a_tag = matched
    assert comp.route["sell_exchange"] == "binance"
    assert p_tag == "高价差" and a_tag == "稳健低息"

    c_far_weaker = _mk_cand("binance", score=45.0, open_pct=1.93, exp_4h=0.00, risk_pen=1.5, cap_sum="1h±2%/1h±2%")
    assert _select_pareto_companion(c_high_spread, [c_far_weaker]) is None
    assert _select_pareto_companion(c_high_spread, [c_dominated]) is None

    engine = SemiSignalEngine(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""))
    winners = await engine._dedupe_and_persist_group_winners(
        "SPREAD_REVERSION", [c_high_spread, c_safe, c_dominated], {}, now_ms=now_ms
    )
    assert len(winners) == 1
    win = winners[0]
    assert win.metrics["has_pareto_companion"] is True
    assert win.metrics["pareto_style_tag"] == "高价差"
    alts = win.metrics["alt_routes"]
    assert len(alts) == 1
    assert alts[0]["pareto_uncertain"] is True
    assert alts[0]["style_tag"] == "稳健低息"
    assert alts[0]["cap_summary"] == "1h±2%/1h±2%"

    payload = render_semi_signal_pingdeck_payload(
        {**win.to_dict(), "source_version": 1}, is_dismiss=False, web_base_url="https://t.example.com", now_ms=now_ms
    )
    alt_fields = [f for f in payload["card"]["fields"] if f.get("label") == "同币权衡备选"]
    assert len(alt_fields) == 1
    assert "[稳健低息]" in alt_fields[0]["value"]
    assert "gate→binance" in alt_fields[0]["value"]
    assert "1h±2%/1h±2%" in alt_fields[0]["value"]


@pytest.mark.asyncio
async def test_10_triage_dossier_emits_funding_cap_mismatch_soft_warning() -> None:
    """⑩ triage_dossier 非 TRAP 封顶不对称场景透出 FUNDING_CAP_MISMATCH 软告警。"""
    now = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)
    next_1h = now + timedelta(minutes=30)
    g_m = _mk_mkt("gate", "DOSUSDT", 1.0, 1.001, fr=-1.95, iv=1, next_time=next_1h, cap=2.0, floor=-2.0, prem=-18.5, vol=8_000_000.0, now=now)
    bb_m = _mk_mkt("bybit", "DOSUSDT", 1.11, 1.111, fr=-2.10, iv=1, next_time=next_1h, cap=5.0, floor=-5.0, prem=-18.8, vol=8_000_000.0, now=now)
    opp = _mk_opp(g_m, bb_m)
    assert opp is not None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [g_m, bb_m], get_opportunities=lambda: [opp]),
        orderbook_validator=None,
        pair_spread_query_service_factory=None,
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )
    service = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
    )
    spec = DossierRouteSpec(
        symbol="DOSUSDT",
        pair_type="FF",
        buy_exchange="gate",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        strategy_type="SPREAD_REVERSION",
    )
    dossier = await service.build_dossier(app_state, spec, now=now)
    soft_codes = [w.get("code") for w in dossier["verdict"]["soft_warnings"]]
    hard_codes = [f.get("code") for f in dossier["verdict"]["hard_flags"]]
    assert CAP_MISMATCH_FLAG_CODE in soft_codes
    assert TRAP_FLAG_CODE not in hard_codes
    assert dossier["regime_analysis"]["cap_mismatch_risk"] is True

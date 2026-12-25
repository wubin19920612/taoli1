"""主线 10（一屏研判 Web 极简瘦身 + 高溢价联动双图 + 指数分化）后端专项单测。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models.market import MarketSnapshot, MarketType
from app.services.arb_regime_analyzer import (
    RollingPremiumFundingMemory,
    _market_pf_key,
    analyze_arb_regime,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import NotionalLadderResult, NotionalTierEvaluation
from app.services.semi_signal_engine import RollingSpreadBaseline, build_venue_anchor
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService, _build_premium_series_60m
from app.services.triage_equilibrium import (
    RawSpreadSample,
    analyze_route_equilibrium,
    project_leg_funding,
)


def _mk_snap(
    exchange: str,
    *,
    symbol: str = "BARDUSDT",
    bid: float = 0.1452,
    ask: float = 0.1453,
    market_type: MarketType = MarketType.FUTURE,
    funding_rate_pct: float | None = -0.62,
    funding_next_rate_pct: float | None = None,
    funding_interval_hours: int | None = 4,
    funding_next_time: datetime | None = None,
    funding_cap_pct: float | None = 1.0,
    funding_floor_pct: float | None = -1.0,
    premium_index_pct: float | None = None,
    funding_formula_type: str | None = None,
    mark_price: float | None = None,
    index_price: float | None = None,
    now: datetime | None = None,
    raw_symbol: str | None = None,
    dex: str | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 17, 13, 6, 0, tzinfo=UTC)
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=50_000.0,
        ask_size=50_000.0,
        volume_24h_usdt=10_000_000.0,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_next_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=funding_next_time,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        premium_index_pct=premium_index_pct,
        funding_formula_type=funding_formula_type,
        mark_price=mark_price,
        index_price=index_price,
        timestamp=ts,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
        asset_id=f"asset:{symbol}",
        identity_status="verified",
        unit_status="verified",
        identity_checked=True,
        binding_valid_until=ts + timedelta(hours=24),
    )


def _mk_ladder(buy_vwap: float, sell_vwap: float) -> NotionalLadderResult:
    exec_open = (sell_vwap - buy_vwap) / buy_vwap * 100.0
    tiers = tuple(
        NotionalTierEvaluation(
            notional_usdt=float(n),
            buy_filled_usdt=float(n),
            sell_filled_usdt=float(n),
            fully_filled=True,
            buy_vwap=buy_vwap,
            sell_vwap=sell_vwap,
            executable_open_pct=exec_open,
            slippage_loss_pct=0.02,
            cost_pct=0.10,
            funding_edge_pct=0.0,
            spread_net_edge_pct=exec_open - 0.10,
            net_edge_pct=exec_open - 0.10,
        )
        for n in (200, 500, 1000, 2000)
    )
    return NotionalLadderResult(
        ok=True,
        fetched_at_ms=1_700_000_000_000,
        price_band_pct=0.5,
        buy_depth_usdt=20_000.0,
        sell_depth_usdt=25_000.0,
        min_depth_usdt=20_000.0,
        buy_book_age_ms=100,
        sell_book_age_ms=120,
        max_positive_edge_usdt=12_000.0,
        tiers=tiers,
        top_buy_ask=buy_vwap,
        top_sell_bid=sell_vwap,
        reverse_ref_notional_usdt=500.0,
        reverse_buy_vwap=sell_vwap * 1.0003,
        reverse_sell_vwap=buy_vwap * 0.9997,
        reverse_fully_filled=True,
        reverse_min_depth_usdt=15_000.0,
    )


def test_project_leg_funding_blends_unclamped_then_clamps_and_exposes_prices_and_peer_intervals():
    """验证先按未封顶稳态加权最后再封顶：深度贴水 OKX 4h 剩 174m 直接打满 -1.000%，且透出价格与同币对比周期。"""
    now = datetime(2026, 12, 17, 13, 6, 0, tzinfo=UTC)
    okx_next = now + timedelta(minutes=174)
    bn_next = now + timedelta(minutes=54)

    # 1) OKX 4h 深度贴水 -11.4%，已报 -0.62%，剩余 174m，上下限 ±1.00%
    #    未封顶稳态 (-11.4 + 0.05) / 2 = -5.675%；加权平均后约 -4.28%，最后封顶应精确打满 -1.000%
    okx_deep = _mk_snap(
        "okx",
        bid=0.14205,
        ask=0.14215,
        funding_rate_pct=-0.62,
        funding_interval_hours=4,
        funding_next_time=okx_next,
        funding_cap_pct=1.0,
        funding_floor_pct=-1.0,
        premium_index_pct=-11.40,
        mark_price=0.14210,
        index_price=0.16040,
        now=now,
    )
    proj_okx = project_leg_funding(okx_deep, side="long", now=now)
    assert proj_okx.projected_current_rate_pct == pytest.approx(-1.0, abs=1e-6)
    assert proj_okx.steady_rate_pct == pytest.approx(-1.0, abs=1e-6)
    proj_dict = proj_okx.to_dict()
    assert proj_dict["index_price"] == pytest.approx(0.16040, abs=1e-6)
    assert proj_dict["mark_price"] == pytest.approx(0.14210, abs=1e-6)

    # 2) 对称正极端溢价 +11.4% 应直接打满 +1.000% 上限
    okx_pos = _mk_snap(
        "okx",
        bid=0.1780,
        ask=0.1782,
        funding_rate_pct=0.50,
        funding_interval_hours=4,
        funding_next_time=okx_next,
        funding_cap_pct=1.0,
        funding_floor_pct=-1.0,
        premium_index_pct=11.40,
        mark_price=0.1781,
        index_price=0.1600,
        now=now,
    )
    proj_pos = project_leg_funding(okx_pos, side="short", now=now)
    assert proj_pos.projected_current_rate_pct == pytest.approx(1.0, abs=1e-6)

    # 3) 中等未触顶溢价不应被误打满，且 SPOT 腿回填归一参考价
    bn_mid = _mk_snap(
        "binance",
        bid=0.1432,
        ask=0.1433,
        funding_rate_pct=-0.30,
        funding_interval_hours=1,
        funding_next_time=bn_next,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        premium_index_pct=-0.80,
        mark_price=0.14325,
        index_price=0.1444,
        now=now,
    )
    proj_mid = project_leg_funding(bn_mid, side="short", now=now)
    # 按实盘 Binance 1h (÷8 + alpha^1)：0.10*(-0.30%) + 0.90*((-0.80%+0.05%)/8) = -0.114375%
    assert -0.20 < proj_mid.projected_current_rate_pct < -0.08

    spot_leg = _mk_snap(
        "binance",
        market_type=MarketType.SPOT,
        bid=0.1600,
        ask=0.1604,
        funding_rate_pct=None,
        funding_interval_hours=None,
        now=now,
    )
    proj_spot = project_leg_funding(spot_leg, side="long", now=now)
    assert proj_spot.index_price == pytest.approx(0.1602, abs=1e-6)
    assert proj_spot.mark_price == pytest.approx(0.1602, abs=1e-6)

    # 4) peer_comparison 每行均补齐 buy_interval_hours / sell_interval_hours
    bn_deep = _mk_snap(
        "binance",
        bid=0.1432,
        ask=0.1433,
        funding_rate_pct=-0.233,
        funding_interval_hours=1,
        funding_next_time=bn_next,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        premium_index_pct=-12.74,
        mark_price=0.14325,
        index_price=0.16045,
        now=now,
    )
    bybit_peer = _mk_snap(
        "bybit",
        bid=0.1428,
        ask=0.1429,
        funding_rate_pct=-0.50,
        funding_interval_hours=8,
        funding_next_time=now + timedelta(hours=3),
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        premium_index_pct=-10.9,
        mark_price=0.14285,
        index_price=0.16043,
        now=now,
    )
    opp = build_directional_opportunity(okx_deep, bn_deep, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    hist = [
        RawSpreadSample(
            ts_ms=int((now - timedelta(minutes=i * 15)).timestamp() * 1000),
            open_spread_pct=0.60 + (i % 5) * 0.08,
            close_spread_pct=0.66 + (i % 5) * 0.08,
        )
        for i in range(48)
    ]
    eq = analyze_route_equilibrium(
        opp=opp,
        buy_leg=okx_deep,
        sell_leg=bn_deep,
        raw_history=hist,
        history_source="exchange_light_kline",
        ladder=_mk_ladder(0.14215, 0.14320),
        peer_markets=[okx_deep, bn_deep, bybit_peer],
        now=now,
        target_rr=2.0,
    )
    assert len(eq.peer_comparison) >= 2
    current_rows = [r for r in eq.peer_comparison if r["is_current"]]
    assert len(current_rows) == 1
    assert current_rows[0]["buy_interval_hours"] == 4
    assert current_rows[0]["sell_interval_hours"] == 1
    bybit_rows = [r for r in eq.peer_comparison if r["sell_exchange"] == "bybit"]
    assert bybit_rows and bybit_rows[0]["sell_interval_hours"] == 8


def test_rolling_pf_memory_premium_delta_15m_series_60m_and_regime_twap_clamp():
    """验证 RollingPremiumFundingMemory 的 index_prices、15m 溢价变化、60m 序列与周期初 TWAP 未封顶加权后封顶。"""
    mem = RollingPremiumFundingMemory()
    base = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)

    # 写入 65 分钟 1m 桶：前 50m 维持 -12% 深贴水，最后 15m 急收到 -1.1%
    for minute in range(66):
        ts = base + timedelta(minutes=minute)
        prem = -12.0 if minute <= 50 else (-12.0 + (minute - 50) * (10.9 / 15.0))
        idx_px = 0.1500 + minute * 0.00001
        snap = _mk_snap(
            "binance",
            bid=idx_px * (1.0 + prem / 100.0),
            ask=idx_px * (1.0 + prem / 100.0) + 0.0001,
            funding_rate_pct=-0.20,
            funding_interval_hours=1,
            funding_next_time=ts + timedelta(minutes=54),
            funding_cap_pct=2.0,
            funding_floor_pct=-2.0,
            premium_index_pct=prem,
            mark_price=idx_px * (1.0 + prem / 100.0),
            index_price=idx_px,
            now=ts,
        )
        mem.observe_markets([snap], now=ts)

    now = base + timedelta(minutes=65)
    now_s = int(now.timestamp())
    key = _market_pf_key("binance", MarketType.FUTURE, "BARDUSDT", "BARDUSDT", None)

    delta, span = mem.premium_delta_minutes(key, now_s=now_s, current_premium_pct=-1.10, lookback_minutes=15)
    assert span == 15
    assert delta == pytest.approx(10.9, abs=0.05)

    # 60m 序列应严格截断在近 60 分钟窗口（共 61 桶：minute 5..65），并携带 index_price
    series = mem.series_60m(key, now_s=now_s)
    assert len(series) == 61
    assert series[0][0] == int((base + timedelta(minutes=5)).timestamp()) * 1000
    assert series[-1][0] == now_s * 1000
    assert series[-1][1] == pytest.approx(-1.10, abs=0.02)
    assert series[-1][2] == pytest.approx(0.15065, abs=1e-4)

    # 样本跨度不足 2m 时返回 (None, None)
    short_mem = RollingPremiumFundingMemory()
    only_now = _mk_snap("okx", premium_index_pct=-3.0, index_price=0.15, now=now)
    short_mem.observe_markets([only_now], now=now)
    okx_key = _market_pf_key("okx", MarketType.FUTURE, "BARDUSDT", "BARDUSDT", None)
    assert short_mem.premium_delta_minutes(okx_key, now_s=now_s, current_premium_pct=-3.0) == (None, None)

    # 周期初 TWAP 爬升（过整点 6m，progress=0.10 <= 0.40，reported=-0.20%，premium=-12.0%，floor=-2.0%）
    # 必须按未封顶稳态 (-11.95%) 加权后封顶直接打满 -2.00%（而非 -1.82%）
    okx_buy = _mk_snap(
        "okx",
        bid=0.1420,
        ask=0.1421,
        funding_rate_pct=-0.62,
        funding_interval_hours=4,
        funding_next_time=now + timedelta(minutes=174),
        funding_cap_pct=1.0,
        funding_floor_pct=-1.0,
        premium_index_pct=-11.4,
        mark_price=0.14205,
        index_price=0.1604,
        now=now,
    )
    bn_sell = _mk_snap(
        "binance",
        bid=0.1432,
        ask=0.1433,
        funding_rate_pct=-0.20,
        funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=54),
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        premium_index_pct=-12.0,
        mark_price=0.14325,
        index_price=0.16045,
        now=now,
    )
    opp = build_directional_opportunity(okx_buy, bn_sell, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    regime = analyze_arb_regime(
        symbol="BARDUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[okx_buy, bn_sell],
        opp=opp,
        memory=mem,
        now=now,
    )
    # Binance 1h 实盘 ÷8 同源折算：0.10*(-0.20%) + 0.90*((-12.0%+0.05%)/8) = -1.364375%
    assert regime.sell_leg.effective_funding_rate_pct == pytest.approx(-1.364375, abs=1e-4)
    # 极端 -20% 溢价（稳态 -2.49375% 越界）仍按先加权后封顶打满至 -2.0%
    bn_extreme = bn_sell.model_copy(update={"premium_index_pct": -20.0})
    regime_extreme = analyze_arb_regime(
        symbol="BARDUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[okx_buy, bn_extreme],
        opp=opp,
        memory=mem,
        now=now,
    )
    assert regime_extreme.sell_leg.effective_funding_rate_pct == pytest.approx(-2.0, abs=1e-4)
    assert regime.sell_leg.index_price == pytest.approx(0.16045, abs=1e-6)
    regime_dict = regime.to_dict()
    assert regime_dict["sell_leg"]["premium_delta_span_min"] == 15
    assert regime_dict["sell_leg"]["premium_delta_15m_pct"] == pytest.approx(0.0, abs=0.05)


def test_venue_anchor_exposes_index_divergence_and_percentage_deviations():
    """验证 build_venue_anchor 透出各所现货指数价、较现货升贴水、% 偏离、指数极差与买卖指数差。"""
    now = datetime(2026, 12, 17, 13, 22, 0, tzinfo=UTC)
    markets = [
        _mk_snap("gate", symbol="POWERUSDT", bid=0.3996, ask=0.3998, mark_price=0.3997, index_price=0.41200, now=now),
        _mk_snap("okx", symbol="POWERUSDT", bid=0.4006, ask=0.4007, mark_price=0.40065, index_price=0.40002, now=now),
        _mk_snap("binance", symbol="POWERUSDT", bid=0.40075, ask=0.40085, mark_price=0.40080, index_price=0.40000, now=now),
        _mk_snap("bitget", symbol="POWERUSDT", bid=0.40087, ask=0.40097, mark_price=0.40092, index_price=0.40001, now=now),
        _mk_snap("bybit", symbol="POWERUSDT", bid=0.4011, ask=0.4012, mark_price=0.40115, index_price=0.40000, now=now),
        _mk_snap("binance", symbol="POWERUSDT", market_type=MarketType.SPOT, bid=0.39995, ask=0.40005, now=now),
    ]
    report = build_venue_anchor(
        markets,
        symbol="POWERUSDT",
        buy_exchange="gate",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        now=now,
    )
    data = report.to_dict()
    assert data["index_median_price"] == pytest.approx(0.40001, abs=1e-5)
    assert data["index_max_gap_pct"] == pytest.approx(3.0, abs=0.02)
    assert data["buy_index_price"] == pytest.approx(0.41200, abs=1e-6)
    assert data["sell_index_price"] == pytest.approx(0.40000, abs=1e-6)
    # 卖所指数(0.4000) - 买所指数(0.4120) 为负（约 -2.9557%）
    assert data["buy_sell_index_diff_pct"] == pytest.approx(-2.9557, abs=0.01)

    by_key = {(row["exchange"], row["market_type"]): row for row in data["ladder"]}
    gate_row = by_key[("gate", "future")]
    assert gate_row["index_price"] == pytest.approx(0.41200, abs=1e-6)
    assert gate_row["premium_pct"] == pytest.approx(-2.9854, abs=0.02)
    assert gate_row["index_dev_from_median_pct"] == pytest.approx(3.0, abs=0.02)
    assert gate_row["dev_from_median_pct"] == pytest.approx(gate_row["dev_from_median_bps"] / 100.0, abs=1e-3)

    spot_row = by_key[("binance", "spot")]
    assert spot_row["index_price"] == pytest.approx(0.40000, abs=1e-6)
    assert spot_row["premium_pct"] == 0.0


@pytest.mark.asyncio
async def test_triage_dossier_outputs_premium_series_60m_and_p25_p75_p95_stats():
    """验证 TriageDossierService 透出 premium_series_60m 与 p25/p75/p95 分位，且实时桶注入不覆盖已有非空字段。"""
    now = datetime(2026, 12, 17, 13, 14, 0, tzinfo=UTC)
    now_s = int(now.timestamp())
    pf_mem = RollingPremiumFundingMemory()

    # 填充 30 分钟双腿 1m 溢价与指数记忆
    for offset in range(30, -1, -1):
        ts = now - timedelta(minutes=offset)
        buy_prem = -12.0 if offset > 15 else (-12.0 + (15 - offset) * (8.8 / 15.0))
        sell_prem = -12.4 if offset > 15 else (-12.4 + (15 - offset) * (11.3 / 15.0))
        okx_t = _mk_snap(
            "okx",
            bid=0.1452,
            ask=0.1453,
            funding_rate_pct=-0.84,
            funding_interval_hours=4,
            funding_next_time=ts + timedelta(minutes=166),
            premium_index_pct=buy_prem,
            mark_price=0.14525,
            index_price=0.15002,
            now=ts,
        )
        bn_t = _mk_snap(
            "binance",
            bid=0.1483,
            ask=0.1484,
            funding_rate_pct=-1.32,
            funding_interval_hours=1,
            funding_next_time=ts + timedelta(minutes=46),
            funding_cap_pct=2.0,
            funding_floor_pct=-2.0,
            premium_index_pct=sell_prem,
            mark_price=0.14837,
            index_price=0.15005,
            now=ts,
        )
        pf_mem.observe_markets([okx_t, bn_t], now=ts)

    okx_now = _mk_snap(
        "okx",
        bid=0.1452,
        ask=0.1453,
        funding_rate_pct=-0.84,
        funding_interval_hours=4,
        funding_next_time=now + timedelta(minutes=166),
        funding_cap_pct=1.0,
        funding_floor_pct=-1.0,
        premium_index_pct=-3.20,
        mark_price=0.14525,
        index_price=0.15002,
        now=now,
    )
    bn_now = _mk_snap(
        "binance",
        bid=0.1483,
        ask=0.1484,
        funding_rate_pct=-1.32,
        funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=46),
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        premium_index_pct=-1.10,
        mark_price=0.14837,
        index_price=0.15005,
        now=now,
    )
    opp = build_directional_opportunity(okx_now, bn_now, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)

    class FakeValidator:
        async def evaluate_notional_ladder(self, *_args, **_kwargs):
            return _mk_ladder(0.1453, 0.1483)

    class FakePairQuery:
        async def query(self, *_args, **_kwargs):
            from app.models.pair_spread import PairSpreadPoint
            pts = [
                PairSpreadPoint(
                    bucket_at=now - timedelta(minutes=i * 5),
                    leg1_close=1.0,
                    leg2_close=1.0 + (-0.10 + (i % 20) * 0.15) / 100.0,
                    spread_abs=(-0.10 + (i % 20) * 0.15) / 100.0,
                    spread_pct=-0.10 + (i % 20) * 0.15,
                )
                for i in range(60)
            ]
            return SimpleNamespace(points=pts)

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [okx_now, bn_now], get_opportunities=lambda: [opp]),
        orderbook_validator=FakeValidator(),
        pair_spread_query_service_factory=lambda: FakePairQuery(),
        premium_funding_memory=pf_mem,
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )

    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    spec = DossierRouteSpec(
        symbol="BARDUSDT",
        pair_type="FF",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
    )
    dossier = await svc.build_dossier(app_state, spec, hours=24, now=now)

    # 1) spread_history.stats 补齐 p25 / p75 / p95 且单调不减
    stats = dossier["spread_history"]["stats"]
    for key in ("min", "p10", "p25", "p50", "p75", "p90", "p95", "max"):
        assert stats[key] is not None, f"missing quantile {key}"
    assert stats["min"] <= stats["p10"] <= stats["p25"] <= stats["p50"] <= stats["p75"] <= stats["p90"] <= stats["p95"] <= stats["max"]

    # 2) premium_series_60m 完整透出双腿溢价、指数差、同期价差与 15m 变化
    ps = dossier["premium_series_60m"]
    assert ps is not None
    assert len(ps["points"]) >= 31
    assert ps["buy_delta_span_min"] == 15
    assert ps["sell_delta_span_min"] == 15
    assert ps["buy_delta_15m_pct"] == pytest.approx(8.8, abs=0.1)
    assert ps["sell_delta_15m_pct"] == pytest.approx(11.3, abs=0.1)
    assert ps["max_abs_index_diff_60m_pct"] == pytest.approx(0.02, abs=0.01)
    last_pt = ps["points"][-1]
    assert last_pt["buy_premium_pct"] == pytest.approx(-3.20, abs=0.02)
    assert last_pt["sell_premium_pct"] == pytest.approx(-1.10, abs=0.02)
    assert last_pt["open_spread_pct"] == pytest.approx(opp.open_spread_pct, abs=1e-3)

    # 3) 边界校验：实时桶注入时若实时快照缺少 index_price，不应覆盖该分钟桶内存已记录的 index_price
    okx_no_idx = okx_now.model_copy(update={"index_price": None})
    merged = _build_premium_series_60m(
        pf_mem=pf_mem,
        spec=spec,
        buy_leg=okx_no_idx,
        sell_leg=bn_now,
        opp=opp,
        raw_history=(),
        regime_buy_prem=-3.20,
        regime_sell_prem=-1.10,
        regime_buy_peak=-12.0,
        regime_sell_peak=-12.4,
        regime_buy_delta_15m=8.8,
        regime_sell_delta_15m=11.3,
        regime_buy_delta_span=15,
        regime_sell_delta_span=15,
        current_index_diff_pct=None,
        now_s=now_s,
    )
    assert merged["points"][-1]["index_diff_pct"] == pytest.approx(0.02, abs=0.01)


def test_redteam_p1_opposite_sign_reported_vs_unclamped_premium_does_not_flip_sign():
    """红队 P1-1 回归：已报费率触顶正值而瞬时溢价插针反号时，严禁被未封顶极端值拉反终值符号。"""
    now = datetime(2026, 12, 17, 13, 54, 0, tzinfo=UTC)
    # 距 1h 结算仅剩 6m（elapsed_weight = 0.90），已报 +1.00% 触顶，此刻瞬时插针 premium = -12.0%
    leg = _mk_snap(
        "binance",
        funding_rate_pct=1.0,
        funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=6),
        funding_cap_pct=1.0,
        funding_floor_pct=-1.0,
        premium_index_pct=-12.0,
        mark_price=0.88,
        index_price=1.00,
        now=now,
    )
    proj = project_leg_funding(leg, side="long", now=now)
    # Binance 1h 使用均匀权重 alpha^1 = 0.90，异号采用封顶稳态 (-1.0%) 混合：0.90*(+1.0) + 0.10*(-1.0) = +0.80%
    assert proj.projected_current_rate_pct == pytest.approx(0.80, abs=0.02)
    # Binance 4h 使用线性递增加权 alpha^2 = 0.81：0.81*(+1.0) + 0.19*(-1.0) = +0.62%
    leg_4h = leg.model_copy(
        update={
            "funding_interval_hours": 4,
            "funding_next_time": now + timedelta(minutes=24),
        }
    )
    proj_4h = project_leg_funding(leg_4h, side="long", now=now)
    assert proj_4h.projected_current_rate_pct == pytest.approx(0.62, abs=0.02)

    # 同理验证 arb_regime_analyzer 周期初 TWAP 爬升异号不突破封顶稳态混合
    now_early = datetime(2026, 12, 17, 13, 18, 0, tzinfo=UTC)  # progress = 0.30 <= 0.40
    leg_opp = _mk_snap(
        "binance",
        funding_rate_pct=0.50,
        funding_interval_hours=1,
        funding_next_time=now_early + timedelta(minutes=42),
        funding_cap_pct=1.0,
        funding_floor_pct=-1.0,
        premium_index_pct=-12.0,
        mark_price=0.88,
        index_price=1.00,
        now=now_early,
    )
    peer_okx = _mk_snap("okx", funding_rate_pct=0.0, funding_interval_hours=4, now=now_early)
    opp = build_directional_opportunity(peer_okx, leg_opp, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    reg = analyze_arb_regime(
        symbol="BARDUSDT",
        buy_exchange="okx",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[peer_okx, leg_opp],
        opp=opp,
        buy_market=peer_okx,
        sell_market=leg_opp,
        now=now_early,
    )
    # 0.30 * 0.50 + 0.70 * (-1.0) = -0.55%，绝不会被未封顶 -11.95% 直接打死到 -1.00%
    assert reg.sell_leg.effective_funding_rate_pct is not None
    assert reg.sell_leg.effective_funding_rate_pct > -0.70


def test_redteam_p1_hyperliquid_multi_dex_and_same_exchange_multi_contract_isolation():
    """红队 P1-2 & P1-3 回归：同所多合约与 Hyperliquid 多 DEX 严格隔离，绝不互相覆盖或把同所跨 DEX 算成 0% 指数差。"""
    now = datetime(2026, 12, 17, 13, 30, 0, tzinfo=UTC)
    now_s = int(now.timestamp())

    hl_main = _mk_snap(
        "hyperliquid",
        symbol="BTCUSDT",
        raw_symbol="BTC",
        dex=None,
        bid=99_990.0,
        ask=100_010.0,
        mark_price=100_000.0,
        index_price=100_000.0,
        premium_index_pct=0.10,
        now=now,
    )
    hl_xyz = _mk_snap(
        "hyperliquid",
        symbol="BTCUSDT",
        raw_symbol="xyz:BTC",
        dex="xyz",
        bid=101_990.0,
        ask=102_010.0,
        mark_price=102_000.0,
        index_price=102_000.0,
        premium_index_pct=0.50,
        now=now,
    )
    anchor = build_venue_anchor(
        [hl_main, hl_xyz],
        symbol="BTCUSDT",
        buy_exchange="hyperliquid",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="hyperliquid",
        sell_market_type=MarketType.FUTURE,
        buy_raw_symbol="BTC",
        sell_raw_symbol="xyz:BTC",
        buy_hl_dex=None,
        sell_hl_dex="xyz",
        now=now,
    ).to_dict()
    assert anchor["buy_index_price"] == pytest.approx(100_000.0)
    assert anchor["sell_index_price"] == pytest.approx(102_000.0)
    assert anchor["buy_sell_index_diff_pct"] == pytest.approx(2.0 * 2000.0 / 202_000.0 * 100.0, abs=0.01)
    by_raw = {row["raw_symbol"]: row for row in anchor["ladder"]}
    assert by_raw["BTC"]["is_buy_leg"] is True and by_raw["BTC"]["is_sell_leg"] is False
    assert by_raw["xyz:BTC"]["is_sell_leg"] is True and by_raw["xyz:BTC"]["is_buy_leg"] is False

    # RollingPremiumFundingMemory：隔离同所不同 raw_symbol，且 Hyperliquid None <-> "main" 归一互通
    mem = RollingPremiumFundingMemory()
    pepe_1 = _mk_snap("binance", symbol="PEPEUSDT", raw_symbol="PEPEUSDT", premium_index_pct=-1.0, index_price=0.01, now=now)
    pepe_1k = _mk_snap("binance", symbol="PEPEUSDT", raw_symbol="1000PEPEUSDT", premium_index_pct=-9.0, index_price=0.01, now=now)
    mem.observe_markets([hl_main, hl_xyz, pepe_1, pepe_1k], now=now)

    s_pepe = mem.series_60m(_market_pf_key("binance", MarketType.FUTURE, "PEPEUSDT", "PEPEUSDT", None), now_s=now_s)
    s_1k = mem.series_60m(_market_pf_key("binance", MarketType.FUTURE, "PEPEUSDT", "1000PEPEUSDT", None), now_s=now_s)
    assert s_pepe[-1][1] == pytest.approx(-1.0, abs=0.01)
    assert s_1k[-1][1] == pytest.approx(-9.0, abs=0.01)

    # Hyperliquid 以 dex="main" 查 dex=None 落库的轨迹可命中，且与 dex="xyz" 严格隔离
    s_hl_main = mem.series_60m(_market_pf_key("hyperliquid", MarketType.FUTURE, "BTCUSDT", "BTC", "main"), now_s=now_s)
    s_hl_xyz = mem.series_60m(_market_pf_key("hyperliquid", MarketType.FUTURE, "BTCUSDT", "xyz:BTC", "xyz"), now_s=now_s)
    assert s_hl_main[-1][1] == pytest.approx(0.10, abs=0.01)
    assert s_hl_xyz[-1][1] == pytest.approx(0.50, abs=0.01)
    # 存在多合约歧义时，不传 raw_symbol 绝不盲混返回
    assert mem.series_60m(_market_pf_key("binance", MarketType.FUTURE, "PEPEUSDT", None, None), now_s=now_s) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("buy_mult,sell_mult,expected_leg2_mult", [
    (1.0, 0.001, 1000.0),
    (0.001, 1.0, 0.001),
    (1.0, 1.0, 1.0),
])
async def test_triage_history_light_kline_real_point_and_multiplier(
    buy_mult: float, sell_mult: float, expected_leg2_mult: float
) -> None:
    """#T002 回归：轻量 K 线补齐读取真实 PairSpreadPoint 字段并正确透传 leg2_multiplier。"""
    from app.models.opportunity import Opportunity, OpportunityType
    from app.models.pair_spread import PairSpreadPoint

    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    buy_m = _mk_snap("binance", symbol="PEPEUSDT", raw_symbol="PEPEUSDT", premium_index_pct=-0.2, index_price=0.01, now=now).model_copy(
        update={"symbol_alias_price_multiplier": buy_mult}
    )
    sell_m = _mk_snap("bybit", symbol="PEPEUSDT", raw_symbol="1000PEPEUSDT", premium_index_pct=0.3, index_price=0.01, now=now).model_copy(
        update={"symbol_alias_price_multiplier": sell_mult}
    )
    opp = Opportunity(
        id="pepe-ff",
        type=OpportunityType.FF,
        symbol="PEPEUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol="PEPEUSDT",
        buy_price_multiplier=buy_mult,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol="1000PEPEUSDT",
        sell_price_multiplier=sell_mult,
        open_spread_pct=1.4,
        close_spread_pct=1.5,
        fee_adjusted_open_pct=1.2,
        spread_width_pct=0.1,
        buy_bid=0.01,
        buy_ask=0.01,
        sell_bid=0.01014,
        sell_ask=0.01015,
        buy_volume_24h_usdt=10_000_000,
        sell_volume_24h_usdt=10_000_000,
        risk_labels=[],
        last_seen_at=now,
    )
    seen_kwargs: dict = {}

    class FakePairQuery:
        async def query(self, *_args, **kwargs):
            seen_kwargs.update(kwargs)
            pts = [
                PairSpreadPoint(
                    bucket_at=now - timedelta(minutes=i * 15),
                    leg1_close=0.01,
                    leg2_close=0.01 * (1.0 + (0.10 + (i % 10) * 0.20) / 100.0),
                    spread_abs=0.01 * (0.10 + (i % 10) * 0.20) / 100.0,
                    spread_pct=0.10 + (i % 10) * 0.20,
                )
                for i in range(40)
            ]
            return SimpleNamespace(points=pts)

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [buy_m, sell_m], get_opportunities=lambda: [opp]),
        orderbook_validator=None,
        pair_spread_query_service_factory=lambda: FakePairQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )
    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    dossier = await svc.build_dossier(
        app_state,
        DossierRouteSpec(
            symbol="PEPEUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="bybit",
            sell_market_type=MarketType.FUTURE,
            buy_raw_symbol="PEPEUSDT",
            sell_raw_symbol="1000PEPEUSDT",
        ),
        hours=24,
        now=now,
    )
    hist = dossier["spread_history"]
    assert seen_kwargs["leg2_multiplier"] == pytest.approx(expected_leg2_mult)
    assert hist["source"] == "exchange_light_kline"
    assert len(hist["points"]) == 40
    assert hist["points"][0][0] < hist["points"][-1][0]
    assert hist["stats"]["p25"] is not None
    assert hist["stats"]["p75"] is not None
    assert hist["stats"]["p95"] is not None
    assert hist["error"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [TimeoutError("boom"), RuntimeError("boom")])
async def test_triage_history_degraded_branch_returns_local_stats(exc: Exception) -> None:
    """#T002 回归：轻量 K 线超时/异常降级时，若本地有历史样本，仍完整返回 p25/p75/p95 stats。"""
    from app.models.opportunity import Opportunity, OpportunityType
    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    buy_m = _mk_snap("binance", symbol="SOLUSDT", raw_symbol="SOLUSDT", premium_index_pct=0.0, index_price=100.0, now=now)
    sell_m = _mk_snap("bybit", symbol="SOLUSDT", raw_symbol="SOLUSDT", premium_index_pct=0.2, index_price=100.0, now=now)
    opp = Opportunity(
        id="sol-ff",
        type=OpportunityType.FF,
        symbol="SOLUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol="SOLUSDT",
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol="SOLUSDT",
        open_spread_pct=1.2,
        close_spread_pct=1.3,
        fee_adjusted_open_pct=1.0,
        spread_width_pct=0.1,
        buy_bid=100.0,
        buy_ask=100.0,
        sell_bid=101.2,
        sell_ask=101.3,
        buy_volume_24h_usdt=10_000_000,
        sell_volume_24h_usdt=10_000_000,
        risk_labels=[],
        last_seen_at=now,
    )
    local_rows = [
        SimpleNamespace(
            buy_exchange="binance",
            sell_exchange="bybit",
            buy_market_type="future",
            sell_market_type="future",
            observed_at=now - timedelta(minutes=i * 10),
            open_spread_pct=0.60 + (i % 6) * 0.20,
            close_spread_pct=0.68 + (i % 6) * 0.20,
        )
        for i in range(12)
    ]

    class FakeHistRepo:
        async def list(self, **_kwargs):
            return local_rows

    class FailingPairQuery:
        async def query(self, *_args, **_kwargs):
            raise exc

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [buy_m, sell_m], get_opportunities=lambda: [opp]),
        orderbook_validator=None,
        pair_spread_query_service_factory=lambda: FailingPairQuery(),
        history_repo=FakeHistRepo(),
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )
    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    dossier = await svc.build_dossier(
        app_state,
        DossierRouteSpec(
            symbol="SOLUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="bybit",
            sell_market_type=MarketType.FUTURE,
        ),
        hours=24,
        now=now,
    )
    hist = dossier["spread_history"]
    assert hist["status"] == "degraded"
    assert hist["stats"]["sample_count"] == 12
    assert hist["stats"]["p25"] is not None
    assert hist["stats"]["p75"] is not None
    assert hist["stats"]["p95"] is not None


@pytest.mark.asyncio
async def test_triage_history_falls_back_to_leg_raw_symbol_and_normalizes_main_dex() -> None:
    """#T002 红队回归：opp=None 时仍按 *_leg.raw_symbol 与非 main dex 发起轻量 K 线查询。"""
    from app.models.pair_spread import PairSpreadPoint

    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    buy_m = _mk_snap("hyperliquid", symbol="BTCUSDT", raw_symbol="BTC", premium_index_pct=0.2, index_price=100_000.0, now=now).model_copy(
        update={"dex": None}
    )
    sell_m = _mk_snap("binance", symbol="BTCUSDT", raw_symbol="1000BTCUSDT", premium_index_pct=0.1, index_price=100_000.0, now=now).model_copy(
        update={"symbol_alias_price_multiplier": 0.001}
    )
    captured: dict = {}

    class CapturingPairQuery:
        async def query(self, leg1, leg2, **kwargs):
            captured["leg1"] = leg1
            captured["leg2"] = leg2
            captured["leg2_multiplier"] = kwargs.get("leg2_multiplier")
            return SimpleNamespace(
                points=[
                    PairSpreadPoint(
                        bucket_at=now - timedelta(minutes=i * 15),
                        leg1_close=100_000.0,
                        leg2_close=100_500.0,
                        spread_abs=500.0,
                        spread_pct=0.5,
                    )
                    for i in range(10)
                ]
            )

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [buy_m, sell_m], get_opportunities=lambda: []),
        orderbook_validator=None,
        pair_spread_query_service_factory=lambda: CapturingPairQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )
    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    await svc.build_dossier(
        app_state,
        DossierRouteSpec(
            symbol="BTCUSDT",
            pair_type="FF",
            buy_exchange="hyperliquid",
            buy_market_type=MarketType.FUTURE,
            buy_hl_dex="main",
            sell_exchange="binance",
            sell_market_type=MarketType.FUTURE,
        ),
        hours=24,
        now=now,
    )
    assert captured["leg1"].symbol == "BTCUSDT"
    assert captured["leg1"].dex is None
    assert captured["leg2"].symbol == "1000BTCUSDT"
    assert captured["leg2_multiplier"] == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_price_performance_new_listing_returns_null_for_4h_and_24h() -> None:
    """#T025 回归：新币仅上线 2h 时，1h 正常返回，4h/24h 必须返回 None（严禁拿 2h 起点冒充 24h）。"""
    from app.models.pair_spread import PairSpreadPoint

    now = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    buy_m = _mk_snap("binance", symbol="NEWUSDT", raw_symbol="NEWUSDT", premium_index_pct=0.0, index_price=1.0, now=now)
    sell_m = _mk_snap("gate", symbol="NEWUSDT", raw_symbol="NEWUSDT", premium_index_pct=0.1, index_price=1.0, now=now)
    call_count = 0

    class NewListingQuery:
        async def query(self, *_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            pts = [
                PairSpreadPoint(
                    bucket_at=now - timedelta(minutes=120 - i * 15),
                    leg1_close=1.0 + i * 0.02,
                    leg2_close=1.01 + i * 0.025,
                    spread_abs=0.01 + i * 0.005,
                    spread_pct=1.0,
                )
                for i in range(9)
            ]
            return SimpleNamespace(points=pts)

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [buy_m, sell_m], get_opportunities=lambda: []),
        orderbook_validator=None,
        pair_spread_query_service_factory=lambda: NewListingQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )
    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    dossier = await svc.build_dossier(
        app_state,
        DossierRouteSpec(
            symbol="NEWUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="gate",
            sell_market_type=MarketType.FUTURE,
        ),
        hours=24,
        now=now,
    )
    # 共享单飞：spread_history 与 price_performance 仅调用 1 次 PairSpreadQueryService.query
    assert call_count == 1
    perf = dossier["price_performance"]
    assert perf["status"] == "ok"
    assert perf["is_new_listing"] is True
    assert perf["changes"]["buy"]["h1"] is not None
    assert perf["changes"]["buy"]["h4"] is None
    assert perf["changes"]["buy"]["h24"] is None


@pytest.mark.asyncio
async def test_price_performance_72h_bar_tol_does_not_fabricate_h1_or_h4_for_new_coin() -> None:
    """#T025 红队 P1 回归：hours=72（1h K 线）下新币上线 2h46m 或单点时，不得因 bar_tol 放大误返假 h1/h4。"""
    from app.models.pair_spread import PairSpreadPoint

    now = datetime(2026, 12, 25, 10, 35, tzinfo=UTC)
    buy_m = _mk_snap("binance", symbol="FLASHUSDT", raw_symbol="FLASHUSDT", premium_index_pct=0.0, index_price=1.0, now=now)
    sell_m = _mk_snap("gate", symbol="FLASHUSDT", raw_symbol="FLASHUSDT", premium_index_pct=0.1, index_price=1.0, now=now)

    class Short72hQuery:
        async def query(self, *_args, **_kwargs):
            # 模拟真实整点 1h K 线（08:00 / 09:00 / 10:00），距 10:35 仅 2h35m
            pts = [
                PairSpreadPoint(
                    bucket_at=datetime(2026, 12, 25, 8, 0, tzinfo=UTC),
                    leg1_close=1.0,
                    leg2_close=1.01,
                    spread_abs=0.01,
                    spread_pct=1.0,
                ),
                PairSpreadPoint(
                    bucket_at=datetime(2026, 12, 25, 9, 0, tzinfo=UTC),
                    leg1_close=1.1,
                    leg2_close=1.11,
                    spread_abs=0.01,
                    spread_pct=0.9,
                ),
                PairSpreadPoint(
                    bucket_at=datetime(2026, 12, 25, 10, 0, tzinfo=UTC),
                    leg1_close=1.2,
                    leg2_close=1.22,
                    spread_abs=0.02,
                    spread_pct=1.6,
                ),
            ]
            return SimpleNamespace(points=pts)

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [buy_m, sell_m], get_opportunities=lambda: []),
        orderbook_validator=None,
        pair_spread_query_service_factory=lambda: Short72hQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )
    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    perf = await svc.fetch_price_performance(
        app_state,
        DossierRouteSpec(
            symbol="FLASHUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="gate",
            sell_market_type=MarketType.FUTURE,
        ),
        hours=72,
        now=now,
    )
    assert perf["is_new_listing"] is True
    assert perf["changes"]["buy"]["h4"] is None
    assert perf["changes"]["buy"]["h24"] is None
    # 10:00(35m 前) 与 09:00(95m 前) 均超出 h1 封顶容差 20m，不得把 35m 误当作 1h 涨幅
    assert perf["changes"]["buy"]["h1"] is None

    # 单点新币（0 条历史或仅 1 条 5m 前 K 线）也不得返回 0.0% 假 h1
    class SinglePointQuery:
        async def query(self, *_args, **_kwargs):
            return SimpleNamespace(
                points=[
                    PairSpreadPoint(
                        bucket_at=now - timedelta(minutes=5),
                        leg1_close=2.0,
                        leg2_close=2.0,
                        spread_abs=0.0,
                        spread_pct=0.0,
                    )
                ]
            )

        async def aclose(self):
            return None

    app_state.pair_spread_query_service_factory = lambda: SinglePointQuery()
    perf_single = await svc.fetch_price_performance(
        app_state,
        DossierRouteSpec(
            symbol="FLASHUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="gate",
            sell_market_type=MarketType.FUTURE,
        ),
        hours=72,
        now=now,
    )
    assert perf_single["changes"]["buy"]["h1"] is None
    assert perf_single["changes"]["sell"]["h1"] is None

    assert perf["changes"]["sell"]["h4"] is None
    assert perf["changes"]["sell"]["h24"] is None
    assert perf["series"][0][1] == 0.0
    assert perf["series"][0][2] == 0.0


@pytest.mark.asyncio
async def test_price_performance_1000x_multiplier_and_spot_perp_alignment() -> None:
    """#T025 回归：1000x 倍率对齐与现货-合约混配 SF 路线价格单位一致、<=96 点且归 0%。"""
    from app.models.opportunity import Opportunity, OpportunityType
    from app.models.pair_spread import PairSpreadPoint

    now = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    buy_m = _mk_snap("binance", symbol="PEPEUSDT", raw_symbol="PEPEUSDT", market_type=MarketType.SPOT, premium_index_pct=None, index_price=0.01, now=now).model_copy(
        update={"symbol_alias_price_multiplier": 1.0, "ask": 0.012}
    )
    sell_m = _mk_snap("bybit", symbol="PEPEUSDT", raw_symbol="1000PEPEUSDT", market_type=MarketType.FUTURE, premium_index_pct=0.2, index_price=0.01, now=now).model_copy(
        update={"symbol_alias_price_multiplier": 0.001, "bid": 12.6}
    )
    opp = Opportunity(
        id="pepe-sf",
        type=OpportunityType.SF,
        symbol="PEPEUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.SPOT,
        buy_raw_symbol="PEPEUSDT",
        buy_price_multiplier=1.0,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol="1000PEPEUSDT",
        sell_price_multiplier=0.001,
        open_spread_pct=5.0,
        close_spread_pct=5.1,
        fee_adjusted_open_pct=4.8,
        spread_width_pct=0.1,
        buy_bid=0.01199,
        buy_ask=0.012,
        sell_bid=12.6,
        sell_ask=12.61,
        buy_volume_24h_usdt=10_000_000,
        sell_volume_24h_usdt=10_000_000,
        risk_labels=[],
        last_seen_at=now,
    )
    seen: dict = {}

    class MultQuery:
        async def query(self, leg1, leg2, **kwargs):
            seen.update({"leg1": leg1, "leg2": leg2, **kwargs})
            pts = [
                PairSpreadPoint(
                    bucket_at=now - timedelta(minutes=(96 - i) * 15),
                    leg1_close=0.010 + i * 0.00002,
                    leg2_close=0.010 + i * 0.000025,
                    spread_abs=0.000005 * i,
                    spread_pct=0.5,
                )
                for i in range(96)
            ]
            return SimpleNamespace(points=pts)

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [buy_m, sell_m], get_opportunities=lambda: [opp]),
        orderbook_validator=None,
        pair_spread_query_service_factory=lambda: MultQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )
    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    dossier = await svc.build_dossier(
        app_state,
        DossierRouteSpec(
            symbol="PEPEUSDT",
            pair_type="SF",
            buy_exchange="binance",
            buy_market_type=MarketType.SPOT,
            sell_exchange="bybit",
            sell_market_type=MarketType.FUTURE,
            buy_raw_symbol="PEPEUSDT",
            sell_raw_symbol="1000PEPEUSDT",
        ),
        hours=24,
        now=now,
    )
    assert seen["leg1"].market_type == MarketType.SPOT
    assert seen["leg2"].market_type == MarketType.FUTURE
    assert seen["leg2_multiplier"] == pytest.approx(1000.0)
    perf = dossier["price_performance"]
    assert perf["status"] == "ok"
    assert len(perf["series"]) <= 96
    assert perf["series"][0][1] == 0.0
    assert perf["series"][0][2] == 0.0
    # 末尾实时价经 leg2_multiplier=1000 缩放后：12.6 / 1000 = 0.0126（而非 12.6 造成 1000x 尖峰）
    assert perf["series"][-1][3] == pytest.approx(0.012)
    assert perf["series"][-1][4] == pytest.approx(0.0126)
    assert perf["changes"]["buy"]["h24"] == pytest.approx(20.0, abs=0.1)
    assert perf["changes"]["sell"]["h24"] == pytest.approx(26.0, abs=0.1)
    assert perf["diff_pct"] == pytest.approx(6.0, abs=0.1)
    assert perf["amplitude_pct"] is not None and perf["amplitude_pct"] > 0

    perf72 = await svc.fetch_price_performance(
        app_state,
        DossierRouteSpec(
            symbol="PEPEUSDT",
            pair_type="SF",
            buy_exchange="binance",
            buy_market_type=MarketType.SPOT,
            sell_exchange="bybit",
            sell_market_type=MarketType.FUTURE,
        ),
        hours=72,
        now=now,
    )
    assert perf72["hours"] == 72
    assert perf72["status"] == "ok"


@pytest.mark.asyncio
async def test_price_performance_timeout_degrades_without_blocking_dossier() -> None:
    """#T025 回归：PairSpreadQueryService 超时时 price_performance 独立降级，不阻断研判主响应。"""
    now = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    buy_m = _mk_snap("binance", symbol="SOLUSDT", raw_symbol="SOLUSDT", premium_index_pct=0.0, index_price=100.0, now=now)
    sell_m = _mk_snap("bybit", symbol="SOLUSDT", raw_symbol="SOLUSDT", premium_index_pct=0.2, index_price=100.0, now=now)

    class TimeoutQuery:
        async def query(self, *_args, **_kwargs):
            raise TimeoutError("slow kline")

        async def aclose(self):
            return None

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [buy_m, sell_m], get_opportunities=lambda: []),
        orderbook_validator=None,
        pair_spread_query_service_factory=lambda: TimeoutQuery(),
        history_repo=None,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        settings=SimpleNamespace(mobile_max_leverage=5),
    )
    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
    dossier = await svc.build_dossier(
        app_state,
        DossierRouteSpec(
            symbol="SOLUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="bybit",
            sell_market_type=MarketType.FUTURE,
        ),
        hours=24,
        now=now,
    )
    assert dossier["route"]["symbol"] == "SOLUSDT"
    assert dossier["verdict"]["status"] in ("ok", "unavailable")
    assert dossier["price_performance"]["status"] == "degraded"
    assert dossier["price_performance"]["series"] == []
    assert dossier["price_performance"]["changes"]["buy"]["h24"] is None



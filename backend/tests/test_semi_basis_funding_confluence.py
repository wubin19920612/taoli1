"""半自动套利「双正共振（BASIS_FUNDING_CONFLUENCE）」专项验收测试。

覆盖冻结蓝图全部 6 大量化防坑 + 3 大工程状态机修补 + PingDeck 专属卡片 + 研判台 trigger_mode 全链路透传。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.routes_triage import resolve_dossier_spec
from app.core.config import Settings, get_settings
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AstroCardSettings, FeeSettings, RiskSettings
from app.services.arb_regime_analyzer import RollingPremiumFundingMemory, _market_pf_key
from app.services.binance_tradfi_schedule import (
    BinanceTradingScheduleSnapshot,
    TradfiSessionInterval,
)
from app.services.delisting_context import DelistingContextIndex
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import NotionalLadderResult, NotionalTierEvaluation
from app.services.semi_param_recommender import recommend_astro_params
from app.services.semi_signal_engine import (
    CONFLUENCE_EPOCH_TAG,
    CONFLUENCE_TRIGGER_MODE,
    SINGLE_CARRY_TRIGGER_MODE,
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    _alt_route_summary,
    baseline_route_key,
    render_semi_signal_pingdeck_payload,
    signal_key_for_route,
)
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService
from app.services.triage_equilibrium import EquilibriumAnalysis, LegFundingProjection
from app.models.announcement import AnnouncementKind, ExchangeAnnouncement


def _mk_future(
    exchange: str,
    symbol: str,
    *,
    bid: float,
    ask: float,
    funding_rate_pct: float,
    funding_interval_hours: int = 4,
    next_time: datetime,
    now: datetime,
    premium_index_pct: float | None = None,
    index_price: float | None = 100.0,
    mark_price: float | None = None,
    volume_24h_usdt: float = 3_000_000.0,
    funding_cap_pct: float | None = 2.0,
    funding_floor_pct: float | None = -2.0,
    quote: str = "USDT",
    original_quote_currency: str | None = None,
    raw_symbol: str | None = None,
    tradfi_underlying_type: str | None = None,
) -> MarketSnapshot:
    mid = 0.5 * (bid + ask)
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote=quote,
        original_quote_currency=original_quote_currency,
        exchange=exchange,
        market_type=MarketType.FUTURE,
        bid=bid,
        ask=ask,
        bid_size=50_000.0,
        ask_size=50_000.0,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=next_time,
        mark_price=mark_price if mark_price is not None else mid,
        index_price=index_price,
        premium_index_pct=premium_index_pct,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        timestamp=now,
        raw_symbol=raw_symbol or symbol,
        tradfi_underlying_type=tradfi_underlying_type,
    )


def _mk_ff_opp(buy_mkt: MarketSnapshot, sell_mkt: MarketSnapshot) -> Opportunity:
    opp = build_directional_opportunity(
        buy_mkt,
        sell_mkt,
        mode="FF",
        buy_fee_pct=0.05,
        sell_fee_pct=0.05,
        safety_slippage_pct=0.05,
        validate_identity=False,
    )
    assert opp is not None
    return opp


def _seed_pf_memory(
    mem: RollingPremiumFundingMemory,
    buy_mkt: MarketSnapshot,
    sell_mkt: MarketSnapshot,
    *,
    now: datetime,
    buckets: int = 22,
    buy_prem: float | None = None,
    sell_prem: float | None = None,
    index_prices: list[float] | None = None,
    buy_interval_override: int | None = None,
    sell_interval_override: int | None = None,
) -> None:
    """回填近 N 分钟双腿溢价/指数 1m 桶记忆。"""
    bp = buy_prem if buy_prem is not None else (buy_mkt.premium_index_pct or 0.0)
    sp = sell_prem if sell_prem is not None else (sell_mkt.premium_index_pct or 0.0)
    b_iv = buy_interval_override or buy_mkt.funding_interval_hours or 4
    s_iv = sell_interval_override or sell_mkt.funding_interval_hours or 4
    for i in range(buckets):
        t = now - timedelta(minutes=(buckets - 1 - i))
        idx_val = index_prices[i] if (index_prices and i < len(index_prices)) else (buy_mkt.index_price or 100.0)
        b_copy = buy_mkt.model_copy(
            update={
                "timestamp": t,
                "premium_index_pct": bp,
                "index_price": idx_val,
                "funding_interval_hours": b_iv,
            }
        )
        s_copy = sell_mkt.model_copy(
            update={
                "timestamp": t,
                "premium_index_pct": sp,
                "index_price": idx_val,
                "funding_interval_hours": s_iv,
            }
        )
        mem.observe_markets([b_copy, s_copy], now=t)


class _ConfluenceStubDepthValidator:
    def __init__(
        self,
        *,
        book_width_pct: float = 0.14,
        reverse_fully_filled: bool = True,
        forward_fully_filled: bool = True,
        ok: bool = True,
        delay_seconds: float = 0.0,
        timeout_symbols: set[str] | None = None,
        override_open_pct: float | None = None,
    ) -> None:
        self.book_width_pct = book_width_pct
        self.reverse_fully_filled = reverse_fully_filled
        self.forward_fully_filled = forward_fully_filled
        self.ok = ok
        self.delay_seconds = delay_seconds
        self.timeout_symbols = timeout_symbols or set()
        self.override_open_pct = override_open_pct
        self.calls: list[str] = []

    async def evaluate_notional_ladder(
        self,
        opp: Opportunity,
        risk_settings: RiskSettings,
        *,
        notionals=(100.0, 500.0, 1000.0, 2000.0),
        leg_timeout_seconds: float = 2.0,
        funding_edge_override_pct: float | None = None,
    ) -> NotionalLadderResult:
        self.calls.append(opp.symbol)
        if opp.symbol in self.timeout_symbols:
            await asyncio.sleep(5.0)
        elif self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if not self.ok:
            return NotionalLadderResult(
                ok=False,
                fetched_at_ms=int(datetime.now(UTC).timestamp() * 1000),
                price_band_pct=0.25,
                buy_depth_usdt=None,
                sell_depth_usdt=None,
                min_depth_usdt=None,
                buy_book_age_ms=None,
                sell_book_age_ms=None,
                max_positive_edge_usdt=0.0,
                tiers=(),
                blockers=("stub_fail",),
                warnings=(),
            )
        buy_vwap = float(opp.buy_ask)
        if self.override_open_pct is not None:
            r = self.override_open_pct / 100.0
            sell_vwap = buy_vwap * (2.0 + r) / (2.0 - r)
        else:
            sell_vwap = float(opp.sell_bid)
        open_mid_pct = 2.0 * (sell_vwap - buy_vwap) / (buy_vwap + sell_vwap) * 100.0
        target_close_pct = open_mid_pct + self.book_width_pct
        rc = target_close_pct / 100.0
        rev_sell_vwap = buy_vwap
        rev_buy_vwap = rev_sell_vwap * (2.0 + rc) / (2.0 - rc)

        tiers = tuple(
            NotionalTierEvaluation(
                notional_usdt=float(n),
                buy_filled_usdt=float(n) if self.forward_fully_filled else 100.0,
                sell_filled_usdt=float(n) if self.forward_fully_filled else 100.0,
                fully_filled=self.forward_fully_filled,
                buy_vwap=buy_vwap,
                sell_vwap=sell_vwap,
                executable_open_pct=(sell_vwap - buy_vwap) / buy_vwap * 100.0,
                slippage_loss_pct=0.02,
                cost_pct=0.20,
                funding_edge_pct=0.0,
                net_edge_pct=open_mid_pct - 0.20,
                spread_net_edge_pct=open_mid_pct - 0.20,
            )
            for n in notionals
        )
        return NotionalLadderResult(
            ok=True,
            fetched_at_ms=int(datetime.now(UTC).timestamp() * 1000),
            price_band_pct=0.25,
            buy_depth_usdt=5_000.0,
            sell_depth_usdt=5_000.0,
            min_depth_usdt=5_000.0,
            buy_book_age_ms=20,
            sell_book_age_ms=20,
            max_positive_edge_usdt=3_000.0,
            tiers=tiers,
            blockers=(),
            warnings=(),
            reverse_ref_notional_usdt=500.0,
            reverse_buy_vwap=rev_buy_vwap if self.reverse_fully_filled else None,
            reverse_sell_vwap=rev_sell_vwap if self.reverse_fully_filled else None,
            reverse_fully_filled=self.reverse_fully_filled,
            reverse_min_depth_usdt=4_000.0 if self.reverse_fully_filled else 100.0,
            top_open_pct=round(open_mid_pct, 4),
            top_buy_ask=buy_vwap,
            top_sell_bid=sell_vwap,
            reverse_top_buy_ask=rev_buy_vwap,
            reverse_top_sell_bid=rev_sell_vwap,
        )


def _make_healthy_init_pair(
    now: datetime,
    *,
    symbol: str = "INITUSDT",
    buy_ex: str = "okx",
    sell_ex: str = "binance",
    open_spread_pct: float = 1.27,
    buy_prem: float = -0.70,
    sell_prem: float = 0.57,
    buy_fr: float = -0.32,
    sell_fr: float = 0.26,
    buy_iv: int = 4,
    sell_iv: int = 4,
    minutes_to_settle: float = 108.0,
    buy_index: float = 100.0,
    sell_index: float = 100.0,
    buy_quote: str = "USDT",
    sell_quote: str = "USDT",
    buy_orig_quote: str | None = None,
    sell_orig_quote: str | None = None,
) -> tuple[MarketSnapshot, MarketSnapshot, Opportunity]:
    r = open_spread_pct / 100.0
    buy_ask = 99.30
    sell_bid = buy_ask * (2.0 + r) / (2.0 - r)
    settle_t = now + timedelta(minutes=minutes_to_settle)
    buy_mkt = _mk_future(
        buy_ex,
        symbol,
        bid=buy_ask - 0.04,
        ask=buy_ask,
        funding_rate_pct=buy_fr,
        funding_interval_hours=buy_iv,
        next_time=settle_t,
        now=now,
        premium_index_pct=buy_prem,
        index_price=buy_index,
        quote=buy_quote,
        original_quote_currency=buy_orig_quote,
    )
    sell_mkt = _mk_future(
        sell_ex,
        symbol,
        bid=sell_bid,
        ask=sell_bid + 0.04,
        funding_rate_pct=sell_fr,
        funding_interval_hours=sell_iv,
        next_time=settle_t,
        now=now,
        premium_index_pct=sell_prem,
        index_price=sell_index,
        quote=sell_quote,
        original_quote_currency=sell_orig_quote,
    )
    return buy_mkt, sell_mkt, _mk_ff_opp(buy_mkt, sell_mkt)


def test_config_semi_confluence_mode_default_and_validation(monkeypatch, tmp_path) -> None:
    (tmp_path / ".env").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SEMI_CONFLUENCE_MODE", raising=False)
    get_settings.cache_clear()
    try:
        assert get_settings().semi_confluence_mode == "watch_only"
        monkeypatch.setenv("SEMI_CONFLUENCE_MODE", "ACTIVE")
        get_settings.cache_clear()
        assert get_settings().semi_confluence_mode == "active"
        monkeypatch.setenv("SEMI_CONFLUENCE_MODE", "off")
        get_settings.cache_clear()
        assert get_settings().semi_confluence_mode == "off"
        with pytest.raises(ValueError, match="SEMI_CONFLUENCE_MODE"):
            Settings(semi_confluence_mode="invalid_mode")  # type: ignore[arg-type]
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_q1_reverse_500u_book_width_and_breakeven_gate() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    buy_mkt, sell_mkt, opp = _make_healthy_init_pair(now)
    mem = RollingPremiumFundingMemory()
    _seed_pf_memory(mem, buy_mkt, sell_mkt, now=now, buckets=22)

    # 1) 达标路径：500U 盘口宽 0.14% + 4腿费 0.20% = 0.34%，稳态净息 ~0.14%/h -> 回本 ~2.4h <= 16h
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(book_width_pct=0.14),  # type: ignore[arg-type]
            repo=repo,
            premium_funding_memory=mem,
            semi_confluence_mode="active",
        )
        res = await engine.evaluate_confluence_opportunities([opp], [buy_mkt, sell_mkt], RiskSettings(), now=now)
        assert len(res) == 1
        cand = res[0]
        assert cand.strategy_type == "FUNDING_CARRY"
        assert cand.signal_key.endswith(f":{CONFLUENCE_EPOCH_TAG}")
        assert cand.metrics["trigger_mode"] == CONFLUENCE_TRIGGER_MODE
        assert cand.metrics["book_width_500_pct"] <= 0.16
        assert cand.metrics["breakeven_hours"] <= 16.0
        assert cand.metrics["conservative_net_edge_pct"] == cand.metrics["expected_8h_net_after_friction_pct"]

        # 2) 反向 500U 未吃满 -> 降 WATCH
        engine_rev_thin = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(reverse_fully_filled=False),  # type: ignore[arg-type]
            premium_funding_memory=mem,
            semi_confluence_mode="active",
        )
        assert await engine_rev_thin.evaluate_confluence_opportunities([opp], [buy_mkt, sell_mkt], RiskSettings(), now=now) == []
        assert any(
            any(f["code"] == "CONFLUENCE_REVERSE_DEPTH_THIN" for f in w["red_flags"])
            for w in engine_rev_thin.watch_queue
        )

        # 3) 500U 盘口宽 0.55% > 0.45% -> 降 WATCH
        engine_wide = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(book_width_pct=0.55),  # type: ignore[arg-type]
            premium_funding_memory=mem,
            semi_confluence_mode="active",
        )
        assert await engine_wide.evaluate_confluence_opportunities([opp], [buy_mkt, sell_mkt], RiskSettings(), now=now) == []
        assert any(
            any(f["code"] == "CONFLUENCE_BOOK_WIDTH_WIDE" for f in w["red_flags"])
            for w in engine_wide.watch_queue
        )

        # 4) 稳态净息 0.0375%/h、盘口宽 0.42% <= 0.45%、4腿费 0.20% -> 总摩擦 0.62% -> 回本 16.5h > 16h -> 降 WATCH
        slow_b, slow_s, slow_opp = _make_healthy_init_pair(
            now,
            buy_prem=-0.25,
            sell_prem=0.15,
            buy_fr=-0.22,
            sell_fr=0.10,
            minutes_to_settle=55.0,
        )
        slow_mem = RollingPremiumFundingMemory()
        _seed_pf_memory(slow_mem, slow_b, slow_s, now=now, buckets=22)
        engine_slow_be = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(book_width_pct=0.42),  # type: ignore[arg-type]
            premium_funding_memory=slow_mem,
            semi_confluence_mode="active",
        )
        assert await engine_slow_be.evaluate_confluence_opportunities([slow_opp], [slow_b, slow_s], RiskSettings(), now=now) == []
        assert any(
            any(f["code"] == "CONFLUENCE_BREAKEVEN_TOO_LONG" for f in w["red_flags"])
            for w in engine_slow_be.watch_queue
        )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_q2_forbids_sf_and_blocks_index_anchor_divergence() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    # 1) SF 一律拦截
    spot = MarketSnapshot(
        symbol="INITUSDT",
        base="INIT",
        quote="USDT",
        exchange="bybit",
        market_type=MarketType.SPOT,
        bid=99.0,
        ask=99.05,
        bid_size=50_000.0,
        ask_size=50_000.0,
        volume_24h_usdt=5_000_000.0,
        timestamp=now,
        raw_symbol="INITUSDT",
    )
    fut = _mk_future(
        "binance",
        "INITUSDT",
        bid=101.0,
        ask=101.05,
        funding_rate_pct=0.25,
        funding_interval_hours=4,
        next_time=now + timedelta(minutes=100),
        now=now,
        premium_index_pct=0.80,
    )
    sf_opp = build_directional_opportunity(spot, fut, mode="SF", buy_fee_pct=0.05, sell_fee_pct=0.05, validate_identity=False)
    assert sf_opp is not None

    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        semi_confluence_mode="active",
    )
    assert await engine.evaluate_confluence_opportunities([sf_opp], [spot, fut], RiskSettings(), now=now) == []
    assert engine.watch_queue == []

    # 2) FF 跨所指数分裂 abs(buy_sell_index_diff_pct) >= 0.40% -> 放行待判并保留 INDEX_ANCHOR_DIVERGENCE 提醒
    buy_m, sell_m, ff_opp = _make_healthy_init_pair(now, buy_index=100.0, sell_index=100.80)
    mem = RollingPremiumFundingMemory()
    _seed_pf_memory(mem, buy_m, sell_m, now=now, buckets=22)
    engine_idx = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem,
        semi_confluence_mode="active",
    )
    res_idx = await engine_idx.evaluate_confluence_opportunities([ff_opp], [buy_m, sell_m], RiskSettings(), now=now)
    assert len(res_idx) == 1
    assert any(f["code"] == "INDEX_ANCHOR_DIVERGENCE" for f in res_idx[0].red_flags)

    # 3) 指数一致但真实溢价差 0.33% < 0.40% -> 放行待判并保留 INDEX_ANCHOR_DIVERGENCE 提醒
    buy_m2, sell_m2, ff_opp2 = _make_healthy_init_pair(
        now,
        buy_prem=-0.28,
        sell_prem=0.05,
        buy_fr=-0.26,
        sell_fr=0.06,
        minutes_to_settle=55.0,
        buy_index=100.0,
        sell_index=100.0,
    )
    mem2 = RollingPremiumFundingMemory()
    _seed_pf_memory(mem2, buy_m2, sell_m2, now=now, buckets=22)
    engine_prem = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem2,
        semi_confluence_mode="active",
    )
    res_prem = await engine_prem.evaluate_confluence_opportunities([ff_opp2], [buy_m2, sell_m2], RiskSettings(), now=now)
    assert len(res_prem) == 1
    assert any(f["code"] == "INDEX_ANCHOR_DIVERGENCE" for f in res_prem[0].red_flags)


@pytest.mark.asyncio
async def test_q3_twap_tail_lag_and_q4_ex_settlement_parity_drop() -> None:
    now = datetime(2026, 12, 21, 11, 35, 0, tzinfo=UTC)

    # 1) [P0-Q3] 周期末 TWAP 滞后尾班车：表面费率 -0.30%/4h，但实时溢价已抹平到 -0.02%/+0.02%，稳态净息 < 0.020%/h -> 直接拦截
    lag_b, lag_s, lag_opp = _make_healthy_init_pair(
        now,
        buy_prem=-0.02,
        sell_prem=0.02,
        buy_fr=-0.30,
        sell_fr=0.10,
        minutes_to_settle=25.0,
    )
    mem_lag = RollingPremiumFundingMemory()
    _seed_pf_memory(mem_lag, lag_b, lag_s, now=now, buckets=22, buy_prem=-0.60, sell_prem=0.50)
    engine_lag = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem_lag,
        semi_confluence_mode="active",
    )
    assert await engine_lag.evaluate_confluence_opportunities([lag_opp], [lag_b, lag_s], RiskSettings(), now=now) == []

    # 2) [P1-Q4] 距结算 25m < 45m，一次性当期脉冲 +0.55% 远高于稳态 +0.16%，exec_open=0.90% -> 除权后净垫 0.51% < 0.60% -> 放行待判并附 EX_SETTLEMENT_PARITY_DROP 提醒
    ex_b, ex_s, ex_opp = _make_healthy_init_pair(
        now,
        open_spread_pct=0.90,
        buy_prem=-0.25,
        sell_prem=0.25,
        buy_fr=-0.30,
        sell_fr=0.28,
        minutes_to_settle=25.0,
    )
    mem_ex = RollingPremiumFundingMemory()
    _seed_pf_memory(mem_ex, ex_b, ex_s, now=now, buckets=22)
    engine_ex = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(book_width_pct=0.10),  # type: ignore[arg-type]
        premium_funding_memory=mem_ex,
        semi_confluence_mode="active",
    )
    res_ex = await engine_ex.evaluate_confluence_opportunities([ex_opp], [ex_b, ex_s], RiskSettings(), now=now)
    assert len(res_ex) == 1
    assert any(f["code"] == "EX_SETTLEMENT_PARITY_DROP" for f in res_ex[0].red_flags)


@pytest.mark.asyncio
async def test_y2_cross_interval_trough_extreme_negative_capped_and_interval_jump() -> None:
    now = datetime(2026, 12, 21, 10, 15, 0, tzinfo=UTC)

    # 1) 卖腿非对称宽封顶 + 极端负费率逼空（CPUSDT 式卖腿 <= -0.05%/h，非对称 ±2% vs ±5%）-> 拦截
    cp_b, cp_s, cp_opp = _make_healthy_init_pair(
        now,
        buy_prem=-1.50,
        sell_prem=-0.70,
        buy_fr=-0.70,
        sell_fr=-0.30,  # -0.075%/h <= -0.05%/h
        buy_iv=4,
        sell_iv=4,
    )
    cp_s = cp_s.model_copy(update={"funding_floor_pct": -5.0, "funding_cap_pct": 5.0})
    mem_cp = RollingPremiumFundingMemory()
    _seed_pf_memory(mem_cp, cp_b, cp_s, now=now, buckets=22)
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem_cp,
        semi_confluence_mode="active",
    )
    assert await engine.evaluate_confluence_opportunities([cp_opp], [cp_b, cp_s], RiskSettings(), now=now) == []

    # 2) 单腿绝对小时费率 > 0.30%/h -> 拦截
    ext_b, ext_s, ext_opp = _make_healthy_init_pair(
        now,
        buy_prem=-0.80,
        sell_prem=0.20,
        buy_fr=-0.40,
        sell_fr=0.05,
        buy_iv=1,  # 0.40%/h > 0.30%/h
        sell_iv=1,
    )
    assert await engine.evaluate_confluence_opportunities([ext_opp], [ext_b, ext_s], RiskSettings(), now=now) == []

    # 3) 任一腿 is_capped == True -> 拦截
    cap_b, cap_s, cap_opp = _make_healthy_init_pair(now)
    cap_b = cap_b.model_copy(update={"funding_floor_pct": -0.32})  # eff_fr == -0.32 <= -0.32 * 0.92 -> is_capped=True
    assert await engine.evaluate_confluence_opportunities([cap_opp], [cap_b, cap_s], RiskSettings(), now=now) == []

    # 4) 跨周期近端负现金流（OUSDT 式 1h 腿先付息、4h 腿后收息）-> 拦截
    settle_1h = now + timedelta(minutes=45)
    settle_4h = now + timedelta(minutes=165)
    ou_b = _mk_future(
        "okx", "OUSDT", bid=99.2, ask=99.3, funding_rate_pct=0.08, funding_interval_hours=1,
        next_time=settle_1h, now=now, premium_index_pct=0.10, index_price=100.0,
    )
    ou_s = _mk_future(
        "binance", "OUSDT", bid=100.6, ask=100.7, funding_rate_pct=0.60, funding_interval_hours=4,
        next_time=settle_4h, now=now, premium_index_pct=1.20, index_price=100.0,
    )
    ou_opp = _mk_ff_opp(ou_b, ou_s)
    assert await engine.evaluate_confluence_opportunities([ou_opp], [ou_b, ou_s], RiskSettings(), now=now) == []

    # 5) 近 60m 实时周期跳变（8h -> 4h）-> 放行待判并保留 FUNDING_RULE_CHANGE_NOTICE 提醒
    jump_b, jump_s, jump_opp = _make_healthy_init_pair(now, buy_iv=4, sell_iv=4)
    mem_jump = RollingPremiumFundingMemory()
    # 先在 25 分钟前记录 8h，再在近 20 分钟切为 4h
    early_b = jump_b.model_copy(update={"funding_interval_hours": 8, "timestamp": now - timedelta(minutes=25)})
    early_s = jump_s.model_copy(update={"funding_interval_hours": 4, "timestamp": now - timedelta(minutes=25)})
    mem_jump.observe_markets([early_b, early_s], now=now - timedelta(minutes=25))
    _seed_pf_memory(mem_jump, jump_b, jump_s, now=now, buckets=22)
    engine_jump = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem_jump,
        semi_confluence_mode="active",
    )
    res_jump = await engine_jump.evaluate_confluence_opportunities([jump_opp], [jump_b, jump_s], RiskSettings(), now=now)
    assert len(res_jump) == 1
    assert any(f["code"] == "FUNDING_RULE_CHANGE_NOTICE" for f in res_jump[0].red_flags)


@pytest.mark.asyncio
async def test_q5_left_truncation_aware_structural_baseline() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    now_s = int(now.timestamp())
    buy_m, sell_m, opp = _make_healthy_init_pair(now, open_spread_pct=1.00)
    mem = RollingPremiumFundingMemory()
    _seed_pf_memory(mem, buy_m, sell_m, now=now, buckets=22)
    fwd_rk = baseline_route_key("FF", "INITUSDT", "okx", "future", "binance", "future")

    # 1) 非高覆盖（34 桶 < 64 桶）：即使 open=1.00 < p50(1.50)-0.10，也不触发结构低位拦截
    b_sparse = RollingSpreadBaseline()
    for i in range(34):
        b_sparse.observe(fwd_rk, 1.50, now_s - (34 - i) * 900)
    engine_sparse = SemiSignalEngine(
        baseline=b_sparse,
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem,
        semi_confluence_mode="active",
    )
    res_sparse = await engine_sparse.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now)
    assert len(res_sparse) == 1
    assert res_sparse[0].metrics["baseline_structural_high_coverage"] is False

    # 2) 结构性高覆盖（72 桶 >= 64、覆盖率 >= 0.70、反向 0 桶）：open=1.00 < p50(1.50) - 0.10 -> 放行待判并附 CONFLUENCE_BELOW_STRUCTURAL_P50 提醒
    b_struct = RollingSpreadBaseline()
    for i in range(72):
        b_struct.observe(fwd_rk, 1.50, now_s - (72 - i) * 900)
    engine_struct = SemiSignalEngine(
        baseline=b_struct,
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem,
        semi_confluence_mode="active",
    )
    res_struct = await engine_struct.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now)
    assert len(res_struct) == 1
    assert any(f["code"] == "CONFLUENCE_BELOW_STRUCTURAL_P50" for f in res_struct[0].red_flags)

    # 3) 结构性高覆盖且高于 P50，但 P90 极高导致扩口回本 > 24h -> 放行待判并附 CONFLUENCE_WIDEN_BREAKEVEN_LONG 提醒
    b_widen = RollingSpreadBaseline()
    for i in range(72):
        val = 5.50 if i >= 60 else 0.95
        b_widen.observe(fwd_rk, val, now_s - (72 - i) * 900)
    engine_widen = SemiSignalEngine(
        baseline=b_widen,
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem,
        semi_confluence_mode="active",
    )
    res_widen = await engine_widen.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now)
    assert len(res_widen) == 1
    assert any(f["code"] == "CONFLUENCE_WIDEN_BREAKEVEN_LONG" for f in res_widen[0].red_flags)


@pytest.mark.asyncio
async def test_q6_q7_y1_volatility_tradfi_delisting_cross_stablecoin_and_persistence() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    buy_m, sell_m, opp = _make_healthy_init_pair(now)

    # 1) 60m 标的指数振幅 >= 12% -> 放行待判并附 UNDERLYING_VOLATILITY_SPIKE 提醒
    mem_vol = RollingPremiumFundingMemory()
    idx_curve = [100.0 + i * 0.7 for i in range(22)]  # 100 -> 114.7 (+14.7% >= 12%)
    _seed_pf_memory(mem_vol, buy_m, sell_m, now=now, buckets=22, index_prices=idx_curve)
    engine_vol = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem_vol,
        semi_confluence_mode="active",
    )
    res_vol = await engine_vol.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now)
    assert len(res_vol) == 1
    assert any(f["code"] == "UNDERLYING_VOLATILITY_SPIKE" for f in res_vol[0].red_flags)

    # 2) 下架币拦截 -> 降 WATCH
    mem_ok = RollingPremiumFundingMemory()
    _seed_pf_memory(mem_ok, buy_m, sell_m, now=now, buckets=22)
    delist_idx = DelistingContextIndex()
    delist_idx.load_announcements(
        [
            ExchangeAnnouncement(
                announcement_id="ann-init-delist",
                exchange="binance",
                source="official",
                title="Binance Futures Will Delist INITUSDT Perpetual Contract",
                url="https://example.test/delist",
                published_at=now - timedelta(hours=2),
                fetched_at=now,
                kind=AnnouncementKind.DELISTING,
                symbols=["INITUSDT"],
            )
        ],
        now=now,
    )
    engine_delist = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        delisting_index=delist_idx,
        premium_funding_memory=mem_ok,
        semi_confluence_mode="active",
    )
    assert await engine_delist.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now) == []
    assert len(engine_delist.watch_queue) == 1

    # 3) TradFi 休市半价溢价腿 -> 降 WATCH
    trad_b, trad_s, trad_opp = _make_healthy_init_pair(now, symbol="NVDAUSDT")
    trad_s = trad_s.model_copy(update={"tradfi_underlying_type": "EQUITY"})
    trad_mem = RollingPremiumFundingMemory()
    _seed_pf_memory(trad_mem, trad_b, trad_s, now=now, buckets=22)
    offhours_sched = BinanceTradingScheduleSnapshot(
        fetched_at_utc=now,
        update_time_utc=now,
        schedules_by_market={
            "EQUITY": (
                TradfiSessionInterval(
                    start_utc=now - timedelta(hours=1),
                    end_utc=now + timedelta(hours=4),
                    session_type="NO_TRADING",
                ),
            )
        },
    )
    engine_trad = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=trad_mem,
        semi_confluence_mode="active",
    )
    assert (
        await engine_trad.evaluate_confluence_opportunities(
            [trad_opp], [trad_b, trad_s], RiskSettings(), trading_schedule=offhours_sched, now=now
        )
        == []
    )
    assert any(
        any(f["code"] == "OFFHOURS_HALF_PREMIUM" for f in w["red_flags"])
        for w in engine_trad.watch_queue
    )

    # 4) 跨稳定币（Hyperliquid USDC vs Binance USDT）最低门槛 0.95%：0.88% 拦、1.05% 通
    hl_low_b, hl_low_s, hl_low_opp = _make_healthy_init_pair(
        now,
        buy_ex="hyperliquid",
        sell_ex="binance",
        open_spread_pct=0.88,
        buy_iv=1,
        sell_iv=4,
        buy_fr=-0.06,
        sell_fr=0.22,
        buy_prem=-0.45,
        sell_prem=0.50,
        buy_orig_quote="USDC",
    )
    mem_hl = RollingPremiumFundingMemory()
    _seed_pf_memory(mem_hl, hl_low_b, hl_low_s, now=now, buckets=22)
    engine_hl = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem_hl,
        semi_confluence_mode="active",
    )
    assert await engine_hl.evaluate_confluence_opportunities([hl_low_opp], [hl_low_b, hl_low_s], RiskSettings(), now=now) == []

    hl_hi_b, hl_hi_s, hl_hi_opp = _make_healthy_init_pair(
        now,
        buy_ex="hyperliquid",
        sell_ex="binance",
        open_spread_pct=1.05,
        buy_iv=1,
        sell_iv=4,
        buy_fr=-0.06,
        sell_fr=0.22,
        buy_prem=-0.45,
        sell_prem=0.60,
        buy_orig_quote="USDC",
    )
    mem_hl2 = RollingPremiumFundingMemory()
    _seed_pf_memory(mem_hl2, hl_hi_b, hl_hi_s, now=now, buckets=22)
    engine_hl2 = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem_hl2,
        semi_confluence_mode="active",
    )
    res_hl2 = await engine_hl2.evaluate_confluence_opportunities([hl_hi_opp], [hl_hi_b, hl_hi_s], RiskSettings(), now=now)
    assert len(res_hl2) == 1
    assert res_hl2[0].metrics["cross_stablecoin"] is True

    # 5) [P1-Y1] 无状态持久度：仅 8 桶 (<15) -> 放行待判并附 CONFLUENCE_PERSISTENCE_INSUFFICIENT 提醒
    mem_short = RollingPremiumFundingMemory()
    _seed_pf_memory(mem_short, buy_m, sell_m, now=now, buckets=8)
    engine_short = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem_short,
        semi_confluence_mode="active",
    )
    res_short = await engine_short.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now)
    assert len(res_short) == 1
    assert any(f["code"] == "CONFLUENCE_PERSISTENCE_INSUFFICIENT" for f in res_short[0].red_flags)


@pytest.mark.asyncio
async def test_a1_dual_watch_queue_isolation_watch_only_and_prune() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    buy_m, sell_m, opp = _make_healthy_init_pair(now)
    mem = RollingPremiumFundingMemory()
    _seed_pf_memory(mem, buy_m, sell_m, now=now, buckets=22)

    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
            repo=repo,
            premium_funding_memory=mem,
            semi_confluence_mode="watch_only",
        )
        # watch_only 不落库不推送，但保留在 _funding_watch_queue 中
        act = await engine.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now)
        assert act == []
        assert await repo.list_recent(active_only=True) == []
        assert len(engine.watch_queue) == 1
        assert engine.watch_queue[0]["metrics"]["confluence_would_be_actionable"] is True
        conf_watch_id = engine.watch_queue[0]["signal_id"]

        # 5s 价差槽空跑覆写 _spread_watch_queue，绝不能抹空 30s 共振 WATCH 信号！
        await engine.evaluate_spread_opportunities([], [buy_m, sell_m], RiskSettings(), now=now + timedelta(seconds=5))
        assert len(engine.watch_queue) == 1
        assert engine.watch_queue[0]["signal_id"] == conf_watch_id
        assert engine.get_watch_signal(conf_watch_id) is not None

        # prune_watch_matching 同时清理双队列
        assert engine.prune_watch_matching("INITUSDT") == 1
        assert engine.watch_queue == []

        # 再跑一次，验 prune_watch_matching_exchange 也能清理 _funding_watch_queue
        await engine.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now + timedelta(seconds=30))
        assert len(engine.watch_queue) == 1
        assert engine.prune_watch_matching_exchange("okx") == 1
        assert engine.watch_queue == []

        # off 模式彻底静默且清空 _funding_watch_queue
        engine.semi_confluence_mode = "off"
        assert await engine.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now + timedelta(seconds=60)) == []
        assert engine.watch_queue == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a2_cooldown_isolation_and_single_carry_priority() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        buy_m, sell_m, opp = _make_healthy_init_pair(t0, open_spread_pct=1.20)
        mem = RollingPremiumFundingMemory()
        _seed_pf_memory(mem, buy_m, sell_m, now=t0, buckets=22)

        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(book_width_pct=0.12),  # type: ignore[arg-type]
            repo=repo,
            premium_funding_memory=mem,
            semi_confluence_mode="active",
        )
        # 1) 首次激活双正共振并标记真实送达 -> 撤旧进入 2h 冷却
        res1 = await engine.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=t0)
        assert len(res1) == 1
        sig_id = res1[0].signal_id
        t0_ms = int(t0.timestamp() * 1000)
        await repo.record_delivery_outcome(sig_id, expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 1000)
        await repo.mark_pending_dismiss(sig_id, status="INVALIDATED", reason="测试撤旧", now_ms=t0_ms + 10_000)

        # 2) 30 分钟后：同币 CONFLUENCE 仍在 2h 冷却内且未破 +0.50% 基差 / +0.05%/h 资费 -> 被压回 WATCH
        t30 = t0 + timedelta(minutes=30)
        buy_m30, sell_m30, opp30 = _make_healthy_init_pair(t30, open_spread_pct=1.35)
        _seed_pf_memory(mem, buy_m30, sell_m30, now=t30, buckets=22)
        res_cool = await engine.evaluate_confluence_opportunities([opp30], [buy_m30, sell_m30], RiskSettings(), now=t30)
        assert res_cool == []
        assert len(engine.watch_queue) == 1

        # 3) 40 分钟后：突发临近结算 25m 的 SINGLE_SETTLEMENT_CARRY（单期净利 +0.30%）
        # 绝不继承 CONFLUENCE 的 2h 冷却（超过 300s 防抖即放行！）
        t40 = t0 + timedelta(minutes=40)
        settle_near = t40 + timedelta(minutes=25)
        sc_b = _mk_future("okx", "INITUSDT", bid=100.0, ask=100.01, funding_rate_pct=-0.65, funding_interval_hours=4, next_time=settle_near, now=t40, premium_index_pct=-0.60)
        sc_s = _mk_future("binance", "INITUSDT", bid=100.02, ask=100.03, funding_rate_pct=0.05, funding_interval_hours=4, next_time=settle_near, now=t40, premium_index_pct=0.05)
        res_sc = await engine.evaluate_funding_opportunities([sc_b, sc_s], RiskSettings(), fee_settings=FeeSettings(), now=t40)
        assert len(res_sc) == 1
        assert res_sc[0].metrics["trigger_mode"] == SINGLE_CARRY_TRIGGER_MODE

        # 4) 同币已有活跃 SINGLE_SETTLEMENT_CARRY 时，CONFLUENCE 本拍降 WATCH
        res_blocked_by_sc = await engine.evaluate_confluence_opportunities([opp30], [buy_m30, sell_m30], RiskSettings(), now=t40)
        assert res_blocked_by_sc == []
        assert any(
            any(f["code"] == "ACTIVE_SINGLE_CARRY_EXISTS" for f in w["red_flags"])
            for w in engine.watch_queue
        )

        # 5) 撤销单期信号并在 50 分钟后验证 CONFLUENCE 破冷却（基差扩张 >= +0.50% -> 1.20% -> 1.85%）
        await repo.mark_pending_dismiss(res_sc[0].signal_id, status="DISMISSED", reason="手动关闭", now_ms=int(t40.timestamp() * 1000))
        t50 = t0 + timedelta(minutes=50)
        buy_m50, sell_m50, opp50 = _make_healthy_init_pair(t50, open_spread_pct=1.85)
        _seed_pf_memory(mem, buy_m50, sell_m50, now=t50, buckets=22)
        res_break = await engine.evaluate_confluence_opportunities([opp50], [buy_m50, sell_m50], RiskSettings(), now=t50)
        assert len(res_break) == 1
        assert res_break[0].metrics["trigger_mode"] == CONFLUENCE_TRIGGER_MODE
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a4_a5_locked_trigger_open_no_ttl_renewal_and_alt_routes_disambiguation() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    t0_ms = int(t0.timestamp() * 1000)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        sig_key = signal_key_for_route(
            "FUNDING_CARRY", "FF", "INITUSDT", "okx", "future", "binance", "future", epoch_tag=CONFLUENCE_EPOCH_TAG
        )
        c1 = SemiAutoSignalCandidate(
            signal_id="conf-init-1",
            signal_key=sig_key,
            strategy_type="FUNDING_CARRY",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route={"symbol": "INITUSDT", "pair_type": "FF", "buy_exchange": "okx", "buy_market_type": "future", "sell_exchange": "binance", "sell_market_type": "future"},
            metrics={
                "trigger_mode": CONFLUENCE_TRIGGER_MODE,
                "open_spread_pct": 1.60,
                "executable_open_pct": 1.60,
                "conservative_net_edge_pct": 0.15,
                "net_edge_pct": 0.15,
            },
            red_flags=(),
            score=72.0,
            expires_at_ms=t0_ms + 7_200_000,
            created_at_ms=t0_ms,
        )
        rec1 = await repo.upsert_actionable(c1, now_ms=t0_ms)
        await repo.record_delivery_outcome(rec1["signal_id"], expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 1000)
        orig_exp = rec1["expires_at_ms"]
        assert rec1["trigger_open_spread_pct"] == pytest.approx(1.60)

        # 30s 后价差回落到 1.05%、但边际波动 +0.45%（高于普通 0.30% 升级线）：
        # 1) 必须保持静默刷新（不 reopen、不升 source_version、不顺延 TTL）
        # 2) _trigger_open_spread_pct 必须依然锁死在 1.60%（不被 1.05% 覆盖！）
        t30_ms = t0_ms + 40_000
        c2 = SemiAutoSignalCandidate(
            signal_id="conf-init-2",
            signal_key=sig_key,
            strategy_type="FUNDING_CARRY",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route=c1.route,
            metrics={
                "trigger_mode": CONFLUENCE_TRIGGER_MODE,
                "open_spread_pct": 1.05,
                "executable_open_pct": 1.05,
                "conservative_net_edge_pct": 0.60,  # +0.45% delta
                "net_edge_pct": 0.60,
            },
            red_flags=(),
            score=78.0,
            expires_at_ms=t30_ms + 7_200_000,
            created_at_ms=t30_ms,
        )
        rec2 = await repo.upsert_actionable(c2, now_ms=t30_ms)
        assert rec2["delivery_state"] == "active_pushed"
        assert rec2["source_version"] == 1
        assert rec2["expires_at_ms"] == orig_exp
        assert rec2["trigger_open_spread_pct"] == pytest.approx(1.60)
        assert rec2["metrics"]["trigger_open_spread_pct"] == pytest.approx(1.60)
        assert rec2["metrics"]["open_spread_pct"] == pytest.approx(1.05)

        # [P1-A5] _alt_route_summary 透传 trigger_mode，且异构子模式不混入同一 alt_routes
        alt_summary = _alt_route_summary(c1)
        assert alt_summary["trigger_mode"] == CONFLUENCE_TRIGGER_MODE

        sc = SemiAutoSignalCandidate(
            signal_id="sc-init-1",
            signal_key=signal_key_for_route("FUNDING_CARRY", "FF", "INITUSDT", "gate", "future", "binance", "future", epoch_tag="499000"),
            strategy_type="FUNDING_CARRY",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route={"symbol": "INITUSDT", "pair_type": "FF", "buy_exchange": "gate", "buy_market_type": "future", "sell_exchange": "binance", "sell_market_type": "future"},
            metrics={"trigger_mode": SINGLE_CARRY_TRIGGER_MODE, "open_spread_pct": 0.10, "conservative_net_edge_pct": 0.25, "net_edge_pct": 0.25},
            red_flags=(),
            score=68.0,
            expires_at_ms=t0_ms + 1_800_000,
            created_at_ms=t0_ms,
        )
        engine = SemiSignalEngine(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""), semi_confluence_mode="active")
        winners = await engine._dedupe_and_persist_group_winners("FUNDING_CARRY", [c1, sc], {}, now_ms=t0_ms)
        assert len(winners) == 1
        assert winners[0].metrics["trigger_mode"] == SINGLE_CARRY_TRIGGER_MODE
        assert "alt_routes" not in winners[0].metrics  # 不把 CONFLUENCE 混折入 SINGLE_SETTLEMENT_CARRY 的 alt_routes
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a6_concurrent_top3_depth20_gather_and_partial_timeout() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()
    opps: list[Opportunity] = []
    mkts: list[MarketSnapshot] = []
    for sym, spread in (("AAAUSDT", 1.50), ("BBBUSDT", 1.40), ("CCCUSDT", 1.30), ("DDDUSDT", 1.20)):
        b, s, o = _make_healthy_init_pair(now, symbol=sym, open_spread_pct=spread)
        _seed_pf_memory(mem, b, s, now=now, buckets=22)
        opps.append(o)
        mkts.extend([b, s])

    stub = _ConfluenceStubDepthValidator(delay_seconds=0.25, timeout_symbols={"CCCUSDT"})
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=stub,  # type: ignore[arg-type]
        premium_funding_memory=mem,
        thresholds=SemiSignalThresholds(confluence_depth_total_timeout_seconds=0.6),
        semi_confluence_mode="active",
    )
    t_start = asyncio.get_running_loop().time()
    winners = await engine.evaluate_confluence_opportunities(opps, mkts, RiskSettings(), now=now)
    elapsed = asyncio.get_running_loop().time() - t_start

    # 仅 Top-3 调 depth20，并发执行总耗时约 0.6s（受超时路封顶），超时路不影响前 2 路产出
    assert len(stub.calls) == 3
    assert set(stub.calls) == {"AAAUSDT", "BBBUSDT", "CCCUSDT"}
    assert elapsed < 1.1
    assert {w.symbol for w in winners} == {"AAAUSDT", "BBBUSDT"}
    # 超时的 CCCUSDT 和溢出 Top-3 的 DDDUSDT 均落入 WATCH
    watch_syms = {w["symbol"] for w in engine.watch_queue}
    assert {"CCCUSDT", "DDDUSDT"} <= watch_syms


@pytest.mark.asyncio
async def test_reconcile_confluence_branch_and_pingdeck_rendering() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    t0_ms = int(t0.timestamp() * 1000)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        buy_m, sell_m, opp = _make_healthy_init_pair(
            t0,
            open_spread_pct=1.60,
            buy_prem=-0.35,
            sell_prem=0.35,
            buy_fr=-0.12,
            sell_fr=0.08,  # 单期 0.20% 扣 0.20% 费后仅 0.00% < 0.15%，若走传统单期分支会被误杀！
            minutes_to_settle=110.0,
        )
        mem = RollingPremiumFundingMemory()
        _seed_pf_memory(mem, buy_m, sell_m, now=t0, buckets=22)

        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(book_width_pct=0.12),  # type: ignore[arg-type]
            repo=repo,
            premium_funding_memory=mem,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=3),
            semi_confluence_mode="active",
        )
        res = await engine.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=t0)
        assert len(res) == 1
        sig_id = res[0].signal_id
        await repo.record_delivery_outcome(sig_id, expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 1000)

        # 验证 PingDeck 专属激活卡片
        rec_active = await repo.get(sig_id)
        assert rec_active is not None
        pd_active = render_semi_signal_pingdeck_payload(
            rec_active, is_dismiss=False, web_base_url="https://taoli.example", now_ms=t0_ms + 2000
        )
        assert pd_active["title"].startswith("[双正共振] INITUSDT")
        assert pd_active["card"]["theme"] == "green"
        tag_texts = [t["text"] for t in pd_active["card"]["tags"]]
        assert "双正共振" in tag_texts and "正基差+顺风息" in tag_texts
        assert [m["label"] for m in pd_active["card"]["metrics"]] == [
            "开仓价差",
            "平仓价差",
            "可吃深度",
            "24h 成交额 (买 / 卖)",
        ]
        assert "| 方向 | 交易所 | 当前资费 | 周期 · 下次结算 | 溢价指数 |" in pd_active["card"]["markdown"]
        assert "2x" in pd_active["card"]["markdown"] and "不假设价差归零" in pd_active["card"]["markdown"]
        assert pd_active["card"]["markdown"] != pd_active["body"]
        assert pd_active["metadata"]["trigger_mode"] == CONFLUENCE_TRIGGER_MODE

        # 1) 健康巡检：单期净利 0.00% < 0.15% 绝不被单期规则误杀！
        for sec in (5, 10, 15, 20):
            assert await engine.reconcile_active_signals([], markets=[buy_m, sell_m], risk_settings=RiskSettings(), now=t0 + timedelta(seconds=sec)) == 0
        assert (await repo.get(sig_id))["status"] == "ACTIVE"

        # 2) 30s 静默更新将 open 降至 1.10%，再回落至 0.72% (< 锁死锚 1.60% * 0.50 = 0.80%) -> 连续 3 拍撤旧！
        mid_b, mid_s, mid_opp = _make_healthy_init_pair(t0 + timedelta(seconds=30), open_spread_pct=1.10, buy_prem=-0.35, sell_prem=0.35, buy_fr=-0.12, sell_fr=0.08)
        await engine.evaluate_confluence_opportunities([mid_opp], [mid_b, mid_s], RiskSettings(), now=t0 + timedelta(seconds=30))
        rec_mid = await repo.get(sig_id)
        assert rec_mid is not None and rec_mid["trigger_open_spread_pct"] == pytest.approx(1.60, abs=0.02)

        drop_b, drop_s, _ = _make_healthy_init_pair(t0 + timedelta(seconds=35), open_spread_pct=0.72, buy_prem=-0.35, sell_prem=0.35, buy_fr=-0.12, sell_fr=0.08)
        assert await engine.reconcile_active_signals([], markets=[drop_b, drop_s], risk_settings=RiskSettings(), now=t0 + timedelta(seconds=35)) == 0
        assert await engine.reconcile_active_signals([], markets=[drop_b, drop_s], risk_settings=RiskSettings(), now=t0 + timedelta(seconds=40)) == 0
        assert await engine.reconcile_active_signals([], markets=[drop_b, drop_s], risk_settings=RiskSettings(), now=t0 + timedelta(seconds=45)) == 1

        rec_dismissed = await repo.get(sig_id)
        assert rec_dismissed is not None
        assert rec_dismissed["status"] == "INVALIDATED"
        assert rec_dismissed["delivery_state"] == "pending_dismiss"
        assert "双正共振基差回落" in rec_dismissed["dismiss_reason"]

        pd_dismiss = render_semi_signal_pingdeck_payload(rec_dismissed, is_dismiss=True, now_ms=t0_ms + 50_000)
        assert pd_dismiss["title"] == "[已撤旧] INITUSDT 双正共振"
        assert pd_dismiss["metadata"]["trigger_mode"] == CONFLUENCE_TRIGGER_MODE
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a3_triage_dossier_and_recommender_trigger_mode_end_to_end() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    buy_m, sell_m, opp = _make_healthy_init_pair(now, open_spread_pct=1.27)
    mem = RollingPremiumFundingMemory()
    _seed_pf_memory(mem, buy_m, sell_m, now=now, buckets=22)

    # 1) resolve_dossier_spec 自动从 WATCH 信号与 DB 信号提取 trigger_mode
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
        premium_funding_memory=mem,
        semi_confluence_mode="watch_only",
    )
    await engine.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now)
    watch_id = engine.watch_queue[0]["signal_id"]
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=None)))
    spec = await resolve_dossier_spec(req, signal_id=watch_id)  # type: ignore[arg-type]
    assert spec.strategy_type == "FUNDING_CARRY"
    assert spec.trigger_mode == CONFLUENCE_TRIGGER_MODE

    # 手动传 query trigger_mode 也透传
    spec_q = await resolve_dossier_spec(
        req,  # type: ignore[arg-type]
        symbol="INITUSDT",
        pair_type="FF",
        buy_exchange="okx",
        sell_exchange="binance",
        strategy_type="FUNDING_CARRY",
        trigger_mode=CONFLUENCE_TRIGGER_MODE,
    )
    assert spec_q.trigger_mode == CONFLUENCE_TRIGGER_MODE

    # 2) recommend_astro_params 在共振模式下：默认 2x 杠杆、disable_close=True、抑制负期望假红警、无偏 P10~P25 锚定且左截断不落回 0.00%
    dummy_proj = LegFundingProjection(
        exchange="okx",
        market_type="future",
        side="long",
        interval_hours=4,
        next_settlement_at=now + timedelta(hours=2),
        minutes_to_settlement=120.0,
        progress_ratio=0.5,
        reported_rate_pct=-0.20,
        projected_current_rate_pct=-0.20,
        steady_rate_pct=-0.20,
        premium_index_pct=-0.50,
        premium_source="exchange_premium",
        cap_pct=2.0,
        floor_pct=-2.0,
        cap_source="exchange",
        formula_family="cex_standard",
        current_locked=False,
        twap_ramping_warning=False,
        offhours_half_premium=False,
        near_cap_squeeze=False,
        interval_rebound_warning=False,
        notional_weight=1.0,
    )
    neg_eq = EquilibriumAnalysis(
        status="ok",
        target_rr=2.0,
        action_zone="UNATTRACTIVE",
        direction_verdict="NEITHER_ATTRACTIVE",
        live_open_spread_pct=1.27,
        live_close_spread_pct=1.35,
        expected_exit_pct=1.35,
        reversion_anchor_open_pct=1.20,
        exit_book_width_pct=0.15,
        breakeven_open_pct=1.53,
        recommended_open_pct=2.10,
        current_reward_pct=-0.26,
        current_risk_pct=0.80,
        current_rr=None,
        recommended_reward_pct=0.57,
        recommended_risk_pct=0.80,
        recommended_rr=0.71,
        block_card_creation=False,
        history_reliable=True,
        history_confidence="high",
        coverage_span_minutes=1440.0,
        bucket_count=96,
        censored_below_pct=None,
        historical_exceed_ratio_pct=10.0,
        regime_shift="NONE",
        expected_hold_minutes=120.0,
        worst_hold_minutes=240.0,
        round_trip_fee_pct=0.20,
        open_slippage_pct=0.05,
        close_slippage_pct=0.05,
        total_trade_cost_pct=0.30,
        expected_funding_cost_pct=-0.12,
        overrun_funding_risk_pct=0.0,
        tail_risk_pct=0.10,
        buy_leg_funding=dummy_proj,
        sell_leg_funding=dummy_proj,
        funding_timeline=(),
        horizon_summaries=(),
        presets=(),
        reverse_evaluation={},
        peer_comparison=(),
        warnings=(),
        rationale=(),
    )
    high_lev_settings = AstroCardSettings(leverage=5, max_trade_usdt=500.0, min_notional=10.0, max_notional=50.0)

    # 2a) 无偏历史可用：锚定 P10~P25 中值 (0.60%) + 平仓宽 (0.15%) = 0.75%
    rec_unbiased = recommend_astro_params(
        opp,
        strategy_type="FUNDING_CARRY",
        card_settings=high_lev_settings,
        equilibrium=neg_eq,
        trigger_mode=CONFLUENCE_TRIGGER_MODE,
        unbiased_p10_pct=0.45,
        unbiased_p25_pct=0.75,
        history_unbiased=True,
    )
    assert rec_unbiased.leverage == 2
    assert rec_unbiased.disable_close is True
    assert rec_unbiased.close_spread_pct == pytest.approx(0.75, abs=0.01)
    assert not any("平衡点引擎警示" in w for w in rec_unbiased.warnings)

    # 2b) 左截断历史（history_unbiased=False）：严禁盲目掉回 0.00%
    rec_censored = recommend_astro_params(
        opp,
        strategy_type="FUNDING_CARRY",
        card_settings=high_lev_settings,
        equilibrium=neg_eq,
        trigger_mode=CONFLUENCE_TRIGGER_MODE,
        unbiased_p10_pct=0.80,
        unbiased_p25_pct=1.00,
        history_unbiased=False,
    )
    assert rec_censored.leverage == 2
    assert rec_censored.disable_close is True
    assert rec_censored.close_spread_pct == pytest.approx(rec_censored.open_spread_pct - 0.05, abs=1e-4)
    assert rec_censored.close_spread_pct > 1.0
    assert not any("平衡点引擎警示" in w for w in rec_censored.warnings)

    # 2c) 传统单期 FUNDING_CARRY 受 Huice v2.3 m06 Layer-1 P0 2x 双级正整数上限收口，同时保留原平衡点红警契约
    rec_legacy = recommend_astro_params(
        opp,
        strategy_type="FUNDING_CARRY",
        card_settings=high_lev_settings,
        equilibrium=neg_eq,
        trigger_mode=SINGLE_CARRY_TRIGGER_MODE,
    )
    assert rec_legacy.leverage == 2
    assert any("平衡点引擎警示" in w for w in rec_legacy.warnings)

    # 3) TriageDossierService 缓存键隔离 trigger_mode
    dossier_svc = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        cache_ttl_seconds=60.0,
    )
    calls: list[str | None] = []

    async def _fake_assemble(_app_state, s: DossierRouteSpec, **_kwargs):
        calls.append(s.trigger_mode)
        return SimpleNamespace(spec=s)

    dossier_svc._assemble_evidence = _fake_assemble  # type: ignore[method-assign]
    dossier_svc._project_dossier = lambda ev, *, spec, target_rr: {"trigger_mode": spec.trigger_mode}  # type: ignore[method-assign]
    app_state = SimpleNamespace()
    out_single = await dossier_svc.build_dossier(
        app_state,
        DossierRouteSpec(symbol="INITUSDT", pair_type="FF", buy_exchange="okx", buy_market_type=MarketType.FUTURE, sell_exchange="binance", sell_market_type=MarketType.FUTURE, strategy_type="FUNDING_CARRY", trigger_mode=None),
    )
    out_conf = await dossier_svc.build_dossier(
        app_state,
        DossierRouteSpec(symbol="INITUSDT", pair_type="FF", buy_exchange="okx", buy_market_type=MarketType.FUTURE, sell_exchange="binance", sell_market_type=MarketType.FUTURE, strategy_type="FUNDING_CARRY", trigger_mode=CONFLUENCE_TRIGGER_MODE),
    )
    assert out_single["trigger_mode"] is None
    assert out_conf["trigger_mode"] == CONFLUENCE_TRIGGER_MODE
    assert calls == [None, CONFLUENCE_TRIGGER_MODE]


@pytest.mark.asyncio
async def test_redteam_p1_top3_depth_fairness_no_starvation_by_single_symbol_or_3_incumbents() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()

    # 1) 单币 3 路 + 另外 2 个不同币种：跨币公平每币 1 路代表，3 个币均能进入 Top-3 depth20，绝不被单币占满
    b1a, s1a, o1a = _make_healthy_init_pair(now, symbol="HOTUSDT", buy_ex="okx", sell_ex="binance", open_spread_pct=1.80)
    b1b, s1b, o1b = _make_healthy_init_pair(now, symbol="HOTUSDT", buy_ex="gate", sell_ex="binance", open_spread_pct=1.75)
    b1c, s1c, o1c = _make_healthy_init_pair(now, symbol="HOTUSDT", buy_ex="bybit", sell_ex="binance", open_spread_pct=1.70)
    b2, s2, o2 = _make_healthy_init_pair(now, symbol="NEW1USDT", open_spread_pct=1.20)
    b3, s3, o3 = _make_healthy_init_pair(now, symbol="NEW2USDT", open_spread_pct=1.15)
    for b, s in ((b1a, s1a), (b1b, s1b), (b1c, s1c), (b2, s2), (b3, s3)):
        _seed_pf_memory(mem, b, s, now=now, buckets=22)

    stub = _ConfluenceStubDepthValidator()
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=stub,  # type: ignore[arg-type]
        premium_funding_memory=mem,
        semi_confluence_mode="active",
    )
    winners = await engine.evaluate_confluence_opportunities(
        [o1a, o1b, o1c, o2, o3],
        [b1a, s1a, b1b, s1b, b1c, s1c, b2, s2, b3, s3],
        RiskSettings(),
        now=now,
    )
    assert set(stub.calls) == {"HOTUSDT", "NEW1USDT", "NEW2USDT"}
    assert {w.symbol for w in winners} == {"HOTUSDT", "NEW1USDT", "NEW2USDT"}

    # 2) 线上已有 3 个在途 2h 共振信号（incumbents）+ 1 个全新高信噪比币种 FRESHUSDT：
    # 新币种必须优先拿到 Top-3 depth20 配额成为 ACTIONABLE，绝不被 3 个 2h 在途信号饿死！
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        mem2 = RollingPremiumFundingMemory()
        inc_opps: list[Opportunity] = []
        inc_mkts: list[MarketSnapshot] = []
        for sym, sp in (("INC1USDT", 1.70), ("INC2USDT", 1.65), ("INC3USDT", 1.60)):
            b, s, o = _make_healthy_init_pair(now, symbol=sym, open_spread_pct=sp)
            _seed_pf_memory(mem2, b, s, now=now, buckets=22)
            inc_opps.append(o)
            inc_mkts.extend([b, s])

        stub2 = _ConfluenceStubDepthValidator()
        engine2 = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=stub2,  # type: ignore[arg-type]
            repo=repo,
            premium_funding_memory=mem2,
            semi_confluence_mode="active",
        )
        first_res = await engine2.evaluate_confluence_opportunities(inc_opps, inc_mkts, RiskSettings(), now=now)
        assert {w.symbol for w in first_res} == {"INC1USDT", "INC2USDT", "INC3USDT"}

        # 30s 后出现全新币种 FRESHUSDT（即使粗分略低于 3 个在途信号，也必须优先拿到 depth20 名额）
        t30 = now + timedelta(seconds=30)
        bf, sf, of = _make_healthy_init_pair(t30, symbol="FRESHUSDT", open_spread_pct=1.10)
        _seed_pf_memory(mem2, bf, sf, now=t30, buckets=22)
        stub2.calls.clear()
        second_res = await engine2.evaluate_confluence_opportunities(
            [*inc_opps, of], [*inc_mkts, bf, sf], RiskSettings(), now=t30
        )
        assert "FRESHUSDT" in stub2.calls
        assert any(w.symbol == "FRESHUSDT" for w in second_res)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_redteam_p1_resolve_dossier_spec_infers_trigger_mode_on_alt_route_and_watch_fallback() -> None:
    now = datetime(2026, 12, 21, 10, 12, 0, tzinfo=UTC)
    # resolve_dossier_spec -> _infer_funding_trigger_mode 查 DB 活跃信号按实时 UTC 判断未过期，
    # 因此写入 DB 的信号时间戳必须基于当前 UTC，避免超过硬编码时间 + TTL 后变成时间炸弹。
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        sig_key = signal_key_for_route(
            "FUNDING_CARRY", "FF", "INITUSDT", "okx", "future", "binance", "future", epoch_tag=CONFLUENCE_EPOCH_TAG
        )
        alt_cand = SemiAutoSignalCandidate(
            signal_id="conf-init-alt",
            signal_key=signal_key_for_route(
                "FUNDING_CARRY", "FF", "INITUSDT", "gate", "future", "binance", "future", epoch_tag=CONFLUENCE_EPOCH_TAG
            ),
            strategy_type="FUNDING_CARRY",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route={
                "symbol": "INITUSDT",
                "pair_type": "FF",
                "buy_exchange": "gate",
                "buy_market_type": "future",
                "sell_exchange": "binance",
                "sell_market_type": "future",
            },
            metrics={
                "trigger_mode": CONFLUENCE_TRIGGER_MODE,
                "open_spread_pct": 1.20,
                "conservative_net_edge_pct": 0.25,
                "net_edge_pct": 0.25,
            },
            red_flags=(),
            score=70.0,
            expires_at_ms=now_ms + 7_200_000,
            created_at_ms=now_ms,
        )
        main_cand = SemiAutoSignalCandidate(
            signal_id="conf-init-main",
            signal_key=sig_key,
            strategy_type="FUNDING_CARRY",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route={
                "symbol": "INITUSDT",
                "pair_type": "FF",
                "buy_exchange": "okx",
                "buy_market_type": "future",
                "sell_exchange": "binance",
                "sell_market_type": "future",
            },
            metrics={
                "trigger_mode": CONFLUENCE_TRIGGER_MODE,
                "open_spread_pct": 1.35,
                "conservative_net_edge_pct": 0.35,
                "net_edge_pct": 0.35,
                "alt_routes": [_alt_route_summary(alt_cand)],
            },
            red_flags=(),
            score=78.0,
            expires_at_ms=now_ms + 7_200_000,
            created_at_ms=now_ms,
        )
        await repo.upsert_actionable(main_cand, now_ms=now_ms)

        engine = SemiSignalEngine(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""), repo=repo)
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=repo)))

        # 1) 前端点击 alt_routes 备选路线（无 signal_id、无 trigger_mode，仅传路线与 strategy_type="FUNDING_CARRY"）-> 自动推断为共振
        spec_alt = await resolve_dossier_spec(
            req,  # type: ignore[arg-type]
            symbol="INITUSDT",
            pair_type="FF",
            buy_exchange="gate",
            buy_market_type="future",
            sell_exchange="binance",
            sell_market_type="future",
            strategy_type="FUNDING_CARRY",
        )
        assert spec_alt.trigger_mode == CONFLUENCE_TRIGGER_MODE

        # 2) WATCH signal_id 失效走路线回退（has_route_fallback）-> 从内存 WATCH/近期缓存推断为共振
        buy_w, sell_w, opp_w = _make_healthy_init_pair(now, symbol="EVAAUSDT")
        mem_w = RollingPremiumFundingMemory()
        _seed_pf_memory(mem_w, buy_w, sell_w, now=now, buckets=22)
        engine_w = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
            premium_funding_memory=mem_w,
            semi_confluence_mode="watch_only",
        )
        await engine_w.evaluate_confluence_opportunities([opp_w], [buy_w, sell_w], RiskSettings(), now=now)
        req_w = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine_w, semi_signal_repo=None)))
        spec_fb = await resolve_dossier_spec(
            req_w,  # type: ignore[arg-type]
            signal_id="w_expired_missing_id",
            symbol="EVAAUSDT",
            pair_type="FF",
            buy_exchange="okx",
            buy_market_type="future",
            sell_exchange="binance",
            sell_market_type="future",
            strategy_type="FUNDING_CARRY",
        )
        assert spec_fb.trigger_mode == CONFLUENCE_TRIGGER_MODE
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_redteam_p2_reconcile_confluence_1_tick_hard_dismiss_on_delisting_and_tradfi_offhours() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        buy_m, sell_m, opp = _make_healthy_init_pair(t0, symbol="INITUSDT", open_spread_pct=1.40)
        mem = RollingPremiumFundingMemory()
        _seed_pf_memory(mem, buy_m, sell_m, now=t0, buckets=22)
        delist_idx = DelistingContextIndex()

        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(),  # type: ignore[arg-type]
            repo=repo,
            delisting_index=delist_idx,
            premium_funding_memory=mem,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=3),
            semi_confluence_mode="active",
        )
        res = await engine.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=t0)
        assert len(res) == 1
        sig_id = res[0].signal_id

        # 1) 存续期内突发交易所下架公告 -> 1 拍立即硬撤旧（不拖 3 拍）
        t1 = t0 + timedelta(seconds=10)
        delist_idx.load_announcements(
            [
                ExchangeAnnouncement(
                    announcement_id="ann-live-delist",
                    exchange="binance",
                    source="official",
                    title="Binance Futures Will Delist INITUSDT Perpetual Contract",
                    url="https://example.test/delist",
                    published_at=t1 - timedelta(minutes=1),
                    fetched_at=t1,
                    kind=AnnouncementKind.DELISTING,
                    symbols=["INITUSDT"],
                )
            ],
            now=t1,
        )
        assert await engine.reconcile_active_signals([], markets=[buy_m, sell_m], risk_settings=RiskSettings(), now=t1) == 1
        rec_d = await repo.get(sig_id)
        assert rec_d is not None and rec_d["status"] == "INVALIDATED"
        assert "下架公告" in rec_d["dismiss_reason"]

        # 2) 存续期内跨入 Binance TradFi 休市半价溢价时段 -> 1 拍立即硬撤旧
        tb, ts, to = _make_healthy_init_pair(t0, symbol="NVDAUSDT", open_spread_pct=1.40)
        ts = ts.model_copy(update={"tradfi_underlying_type": "EQUITY"})
        _seed_pf_memory(mem, tb, ts, now=t0, buckets=22)
        res_t = await engine.evaluate_confluence_opportunities([to], [tb, ts], RiskSettings(), now=t0)
        assert len(res_t) == 1
        tid = res_t[0].signal_id

        offhours_sched = BinanceTradingScheduleSnapshot(
            fetched_at_utc=t1,
            update_time_utc=t1,
            schedules_by_market={
                "EQUITY": (
                    TradfiSessionInterval(
                        start_utc=t1 - timedelta(minutes=5),
                        end_utc=t1 + timedelta(hours=4),
                        session_type="NO_TRADING",
                    ),
                )
            },
        )
        assert (
            await engine.reconcile_active_signals(
                [], markets=[tb, ts], risk_settings=RiskSettings(), trading_schedule=offhours_sched, now=t1
            )
            == 1
        )
        rec_t = await repo.get(tid)
        assert rec_t is not None and rec_t["status"] == "INVALIDATED"
        assert "TradFi 休市半价溢价" in rec_t["dismiss_reason"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_initusdt_live_replay_soft_gates_actionable_with_warnings_and_parallel_spread() -> None:
    """复现 2026-12-23 INITUSDT (gate->bybit) 实盘场景：
    同时命中 60m collapsing + 跨所指数劈叉 + 30m 持续性不足 + 低于 24h P50 + 扩口 P90 超 24h + 同币活跃价差脉冲，
    仍应正常进入待判（ACTIONABLE）并落库触发 PingDeck 通知，同时完整保留风控红标且不影响同币价差脉冲信号。
    """
    now = datetime(2026, 12, 23, 14, 40, 0, tzinfo=UTC)
    now_s = int(now.timestamp())
    now_ms = now_s * 1000

    buy_m = _mk_future(
        "gate",
        "INITUSDT",
        bid=0.19115,
        ask=0.19125,
        funding_rate_pct=-0.276,
        funding_interval_hours=4,
        next_time=now + timedelta(minutes=80),
        now=now,
        premium_index_pct=-0.23,
        index_price=0.19333,
        volume_24h_usdt=25_000_000.0,
    )
    sell_m = _mk_future(
        "bybit",
        "INITUSDT",
        bid=0.19688,
        ask=0.19700,
        funding_rate_pct=0.120,
        funding_interval_hours=1,
        next_time=now + timedelta(minutes=20),
        now=now,
        premium_index_pct=0.64,  # 从 35m 前 2.18% 峰值回落至 <=1.2% 且 <=半峰 -> collapsing=True
        index_price=0.19648,  # 跨所指数差 +1.62% >= 0.40%
        volume_24h_usdt=142_000_000.0,
    )
    opp = _mk_ff_opp(buy_m, sell_m)

    # 1) 构造 60m 溢价尖峰 +2.18%（触发 collapsing）且近 30m 仅 8 个有效桶（触发持续性不足）
    mem = RollingPremiumFundingMemory()
    peak_t = now - timedelta(minutes=34)
    mem.observe_markets(
        [
            buy_m.model_copy(update={"timestamp": peak_t, "premium_index_pct": -0.40}),
            sell_m.model_copy(update={"timestamp": peak_t, "premium_index_pct": 2.18}),
        ],
        now=peak_t,
    )
    _seed_pf_memory(mem, buy_m, sell_m, now=now, buckets=8, buy_prem=-0.23, sell_prem=0.64)

    # 2) 构造 24h 结构性高覆盖基线（P50=5.53%, P90=8.03%），现价差 ~2.90% 远低于 P50 且扩口回本 > 24h
    baseline = RollingSpreadBaseline()
    fwd_rk = baseline_route_key("FF", "INITUSDT", "gate", "future", "bybit", "future")
    for i in range(72):
        val = 8.03 if i >= 62 else 5.53
        baseline.observe(fwd_rk, val, now_s - (72 - i) * 900)

    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        # 3) 同币已有活跃 SPREAD_REVERSION（bitget->gate）
        spread_sig = SemiAutoSignalCandidate(
            signal_id="init-spread-active",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "INITUSDT", "bitget", "future", "gate", "future"),
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route={
                "symbol": "INITUSDT",
                "pair_type": "FF",
                "buy_exchange": "bitget",
                "buy_market_type": "future",
                "sell_exchange": "gate",
                "sell_market_type": "future",
            },
            metrics={"open_spread_pct": 4.5, "conservative_net_edge_pct": 3.8, "net_edge_pct": 3.8},
            red_flags=(),
            score=48.0,
            expires_at_ms=now_ms + 180_000,
            created_at_ms=now_ms - 10_000,
        )
        await repo.upsert_actionable(spread_sig, now_ms=now_ms - 10_000)

        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_ConfluenceStubDepthValidator(book_width_pct=0.14),  # type: ignore[arg-type]
            repo=repo,
            premium_funding_memory=mem,
            semi_confluence_mode="active",
        )
        res = await engine.evaluate_confluence_opportunities([opp], [buy_m, sell_m], RiskSettings(), now=now)
        assert len(res) == 1
        cand = res[0]
        assert cand.tier == "ACTIONABLE"
        assert cand.metrics["trigger_mode"] == CONFLUENCE_TRIGGER_MODE

        flag_codes = {f["code"] for f in cand.red_flags}
        assert {
            "CONFLUENCE_PREMIUM_COLLAPSING",
            "INDEX_ANCHOR_DIVERGENCE",
            "CONFLUENCE_PERSISTENCE_INSUFFICIENT",
            "CONFLUENCE_BELOW_STRUCTURAL_P50",
            "CONFLUENCE_WIDEN_BREAKEVEN_LONG",
            "ACTIVE_SPREAD_REVERSION_EXISTS",
        } <= flag_codes

        # 已落库可推 PingDeck，且原有 SPREAD_REVERSION 仍保持 ACTIVE 并存
        saved_conf = await repo.get(cand.signal_id)
        saved_spread = await repo.get("init-spread-active")
        assert saved_conf is not None and saved_conf["status"] == "ACTIVE" and saved_conf["delivery_state"] == "pending_push"
        assert saved_spread is not None and saved_spread["status"] == "ACTIVE"

        pd_payload = render_semi_signal_pingdeck_payload(saved_conf, is_dismiss=False, now_ms=now_ms + 1000)
        assert pd_payload["title"].startswith("[双正共振] INITUSDT")
        assert "⚠ 风控：" in pd_payload["card"]["markdown"]
    finally:
        await db.close()



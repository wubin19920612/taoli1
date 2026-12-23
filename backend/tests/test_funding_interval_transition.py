"""跨所资费周期变化（1/2/4/8h）套利与研判台升级专项测试。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest

from app.core.config import Settings, get_settings
from app.db.schema import initialize_schema
from app.exchanges.aster import AsterAdapter
from app.exchanges.binance import BinanceAdapter
from app.exchanges.bitget import BitgetAdapter
from app.exchanges.gate import GateAdapter
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AstroCardSettings, FeeSettings, RiskSettings
from app.runtime.cache_census import build_census_targets
from app.services.arb_regime_analyzer import (
    RollingPremiumFundingMemory,
    _market_pf_key,
    analyze_arb_regime,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.funding_interval_transition import (
    FundingHistoryPoint,
    FundingIntervalTransitionTracker,
    LegIntervalTransitionState,
    evaluate_okx_12h_window,
    is_tradfi_market,
)
from app.services.orderbook_validator import NotionalLadderResult, NotionalTierEvaluation
from app.services.semi_param_recommender import recommend_astro_params
from app.services.semi_signal_engine import (
    CONFLUENCE_TRIGGER_MODE,
    INTERVAL_ACCEL_TRIGGER_MODE,
    INTERVAL_REVERT_TRIGGER_MODE,
    INTERVAL_REVERT_WINDOW_CLOSING_FLAG_CODE,
    SINGLE_CARRY_TRIGGER_MODE,
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    _normalize_trigger_mode,
    baseline_route_key,
    render_semi_signal_pingdeck_payload,
    signal_key_for_route,
)
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService
from app.services.triage_equilibrium import (
    analyze_route_equilibrium,
    project_leg_funding,
    simulate_funding_timeline,
    simulate_transition_aware_timeline,
)


def _mkt(
    exchange: str,
    symbol: str = "BTWUSDT",
    *,
    raw_symbol: str | None = None,
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 1.0,
    ask: float = 1.001,
    index_price: float | None = 1.0,
    mark_price: float | None = None,
    no_mark_price: bool = False,
    premium_index_pct: float | None = None,
    funding_rate_pct: float | None = -0.1,
    funding_next_rate_pct: float | None = None,
    funding_interval_hours: int | None = 1,
    funding_next_time: datetime | None = None,
    funding_cap_pct: float | None = 2.0,
    funding_floor_pct: float | None = -2.0,
    funding_method: str | None = None,
    volume_24h_usdt: float = 5_000_000.0,
    quote: str = "USDT",
    original_quote_currency: str | None = None,
    asset_kind: str = "crypto",
    tradfi_underlying_type: str | None = None,
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 22, 12, 30, tzinfo=UTC)
    if raw_symbol is None:
        raw_symbol = f"{symbol.removesuffix('USDT')}-USDT-SWAP" if exchange == "okx" else symbol
    resolved_mark = None if no_mark_price else (mark_price if mark_price is not None else (bid + ask) / 2.0)
    return MarketSnapshot(
        exchange=exchange,
        market_type=market_type,
        symbol=symbol,
        raw_symbol=raw_symbol,
        base=symbol.removesuffix("USDT").removesuffix("USDC"),
        bid=bid,
        ask=ask,
        timestamp=ts,
        index_price=index_price,
        mark_price=resolved_mark,
        premium_index_pct=premium_index_pct,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_next_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=funding_next_time or (ts + timedelta(minutes=30)),
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        funding_method=funding_method,
        volume_24h_usdt=volume_24h_usdt,
        quote=quote,
        original_quote_currency=original_quote_currency,
        asset_kind=asset_kind,
        tradfi_underlying_type=tradfi_underlying_type,
    )


def _opp(
    buy_mkt: MarketSnapshot,
    sell_mkt: MarketSnapshot,
    *,
    open_spread_pct: float = 1.10,
    close_spread_pct: float = 1.25,
    now: datetime | None = None,
) -> Opportunity:
    ts = now or buy_mkt.timestamp
    return Opportunity(
        id=f"opp-{buy_mkt.exchange}-{sell_mkt.exchange}-{buy_mkt.symbol}",
        type=OpportunityType.FF,
        symbol=buy_mkt.symbol,
        buy_exchange=buy_mkt.exchange,
        buy_market_type=buy_mkt.market_type,
        sell_exchange=sell_mkt.exchange,
        sell_market_type=sell_mkt.market_type,
        buy_raw_symbol=buy_mkt.raw_symbol,
        sell_raw_symbol=sell_mkt.raw_symbol,
        buy_ask=buy_mkt.ask,
        sell_bid=sell_mkt.bid,
        buy_bid=buy_mkt.bid,
        sell_ask=sell_mkt.ask,
        open_spread_pct=open_spread_pct,
        close_spread_pct=close_spread_pct,
        spread_width_pct=max(0.0, close_spread_pct - open_spread_pct),
        fee_adjusted_open_pct=open_spread_pct - 0.16,
        risk_labels=[],
        buy_volume_24h_usdt=buy_mkt.volume_24h_usdt,
        sell_volume_24h_usdt=sell_mkt.volume_24h_usdt,
        funding_rate_buy_pct=buy_mkt.funding_rate_pct,
        funding_rate_sell_pct=sell_mkt.funding_rate_pct,
        funding_next_rate_buy_pct=buy_mkt.funding_next_rate_pct,
        funding_next_rate_sell_pct=sell_mkt.funding_next_rate_pct,
        buy_funding_interval_hours=buy_mkt.funding_interval_hours,
        sell_funding_interval_hours=sell_mkt.funding_interval_hours,
        funding_next_time_buy=buy_mkt.funding_next_time,
        funding_next_time_sell=sell_mkt.funding_next_time,
        min_open_depth_usdt=5_000.0,
        last_seen_at=ts,
    )


def _make_ladder(open_pct: float, close_pct: float, *, fully_filled: bool = True, min_depth: float = 3000.0) -> NotionalLadderResult:
    buy_vwap = 1.0
    sell_vwap = buy_vwap * (200.0 + open_pct) / (200.0 - open_pct)
    rev_sell_vwap = 1.0
    rev_buy_vwap = rev_sell_vwap * (200.0 + close_pct) / (200.0 - close_pct)
    tier500 = NotionalTierEvaluation(
        notional_usdt=500.0,
        buy_filled_usdt=500.0 if fully_filled else 200.0,
        sell_filled_usdt=500.0 if fully_filled else 200.0,
        fully_filled=fully_filled,
        buy_vwap=buy_vwap,
        sell_vwap=sell_vwap,
        executable_open_pct=open_pct,
        slippage_loss_pct=0.02,
        cost_pct=0.16,
        funding_edge_pct=0.0,
        net_edge_pct=open_pct - 0.16,
        spread_net_edge_pct=open_pct - 0.16,
    )
    return NotionalLadderResult(
        ok=True,
        fetched_at_ms=1_700_000_000_000,
        price_band_pct=1.0,
        buy_depth_usdt=min_depth,
        sell_depth_usdt=min_depth,
        min_depth_usdt=min_depth,
        buy_book_age_ms=100,
        sell_book_age_ms=100,
        max_positive_edge_usdt=min_depth,
        tiers=(tier500,),
        blockers=(),
        reverse_ref_notional_usdt=500.0,
        reverse_buy_vwap=rev_buy_vwap,
        reverse_sell_vwap=rev_sell_vwap,
        reverse_fully_filled=fully_filled,
        reverse_min_depth_usdt=min_depth,
        top_open_pct=open_pct,
    )


def _seed_baseline(baseline: RollingSpreadBaseline, opp: Opportunity, *, p50: float = 0.05, now_s: int) -> None:
    rk = baseline_route_key("FF", opp.symbol, opp.buy_exchange, "future", opp.sell_exchange, "future")
    for idx in range(24):
        baseline.observe(rk, p50 + ((idx % 3) - 1) * 0.03, now_s - (24 - idx) * 900)


# ---------------------------------------------------------------------------
# 1. Config & Cache Census
# ---------------------------------------------------------------------------

def test_config_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEMI_INTERVAL_TRANSITION_MODE", raising=False)
    monkeypatch.delenv("INTERVAL_TRANSITION_TRACKER_ENABLED", raising=False)
    get_settings.cache_clear()
    s = get_settings()
    assert s.semi_interval_transition_mode == "watch_only"
    assert s.interval_transition_tracker_enabled is True

    monkeypatch.setenv("SEMI_INTERVAL_TRANSITION_MODE", "active")
    monkeypatch.setenv("INTERVAL_TRANSITION_TRACKER_ENABLED", "false")
    get_settings.cache_clear()
    s2 = get_settings()
    assert s2.semi_interval_transition_mode == "active"
    assert s2.interval_transition_tracker_enabled is False
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="SEMI_INTERVAL_TRANSITION_MODE"):
        Settings(semi_interval_transition_mode="invalid")  # type: ignore[arg-type]


def test_cache_census_registers_tracker_and_adapter_meta() -> None:
    tracker = FundingIntervalTransitionTracker()
    tracker.seed_history("binance", "BTWUSDT", [FundingHistoryPoint(ts_ms=1_700_000_000_000, rate_pct=0.01)])
    bn = BinanceAdapter()
    bn._last_known_funding_meta["BTWUSDT"] = (1, 2.0, -2.0)
    collector = SimpleNamespace(adapters=[bn])
    app_state = SimpleNamespace(
        interval_transition_tracker=tracker,
        market_collector=collector,
    )
    target_names = {t.name for t in build_census_targets(app_state)}
    assert "interval_transition_tracker._history_cache" in target_names
    assert "interval_transition_tracker._okx_4h_probe_cache" in target_names
    assert "market_collector.adapters.0._last_known_funding_meta" in target_names


# ---------------------------------------------------------------------------
# 2. Adapter _last_known_funding_meta anti-naked-fallback & Aster cap/floor
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_binance_adapter_reuses_last_known_funding_meta_on_sub_endpoint_error() -> None:
    adapter = BinanceAdapter()
    adapter._last_known_funding_meta["BTWUSDT"] = (1, 2.0, -2.0)

    async def fake_get_json(url: str, **kwargs):
        if "exchangeInfo" in url:
            return {"symbols": [{"symbol": "BTWUSDT", "baseAsset": "BTW", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"}]}
        if "bookTicker" in url:
            return [{"symbol": "BTWUSDT", "bidPrice": "1.0", "askPrice": "1.001", "bidQty": "5000", "askQty": "5000"}]
        if "ticker/24hr" in url:
            return [{"symbol": "BTWUSDT", "quoteVolume": "8000000"}]
        if "premiumIndex" in url:
            return [{"symbol": "BTWUSDT", "markPrice": "1.0005", "indexPrice": "1.0", "lastFundingRate": "-0.002", "nextFundingTime": 1766412000000}]
        if "fundingInfo" in url:
            raise httpx.ConnectTimeout("transient 502")
        return {}

    adapter.get_json = fake_get_json  # type: ignore[method-assign]
    snaps = await adapter.fetch_future_tickers()
    assert len(snaps) == 1
    assert snaps[0].funding_interval_hours == 1
    assert snaps[0].funding_cap_pct == pytest.approx(2.0)
    assert snaps[0].funding_floor_pct == pytest.approx(-2.0)
    await adapter.client.aclose()


@pytest.mark.asyncio
async def test_aster_adapter_parses_funding_fee_cap_floor_and_reuses_cache() -> None:
    adapter = AsterAdapter()
    fail_funding_info = False

    async def fake_get_json(url: str, **kwargs):
        if "exchangeInfo" in url:
            return {"symbols": [{"symbol": "BTWUSDT", "baseAsset": "BTW", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"}]}
        if "bookTicker" in url:
            return [{"symbol": "BTWUSDT", "bidPrice": "1.0", "askPrice": "1.001", "bidQty": "5000", "askQty": "5000"}]
        if "ticker/24hr" in url:
            return [{"symbol": "BTWUSDT", "quoteVolume": "8000000"}]
        if "premiumIndex" in url:
            return [{"symbol": "BTWUSDT", "markPrice": "1.0005", "indexPrice": "1.0", "lastFundingRate": "-0.002", "nextFundingTime": 1766412000000}]
        if "fundingInfo" in url:
            if fail_funding_info:
                raise httpx.ConnectTimeout("aster fundingInfo timeout")
            return [{"symbol": "BTWUSDT", "fundingIntervalHours": 1, "fundingFeeCap": "0.025", "fundingFeeFloor": "-0.025"}]
        return {}

    async def fake_post_json(url: str, payload: dict, **kwargs):
        return {"data": {"brackets": []}}

    adapter.get_json = fake_get_json  # type: ignore[method-assign]
    adapter.post_json = fake_post_json  # type: ignore[method-assign]
    first = await adapter.fetch_future_tickers()
    assert len(first) == 1
    assert first[0].funding_interval_hours == 1
    assert first[0].funding_cap_pct == pytest.approx(2.5)
    assert first[0].funding_floor_pct == pytest.approx(-2.5)

    fail_funding_info = True
    second = await adapter.fetch_future_tickers()
    assert len(second) == 1
    assert second[0].funding_interval_hours == 1
    assert second[0].funding_cap_pct == pytest.approx(2.5)
    await adapter.client.aclose()


@pytest.mark.asyncio
async def test_gate_and_bitget_reuse_last_known_funding_meta() -> None:
    gate = GateAdapter()
    gate._last_known_funding_meta["BTW_USDT"] = (1, 1.5, -1.5)

    async def fake_gate(url: str, **kwargs):
        if "contracts" in url:
            return [{"name": "BTW_USDT", "in_delisting": False, "funding_interval": 0, "funding_rate_indicative": "-0.001", "funding_next_apply": 1766412000}]
        if "tickers" in url:
            return [{"contract": "BTW_USDT", "highest_bid": "1.0", "lowest_ask": "1.001", "highest_size": "5000", "lowest_size": "5000", "volume_24h_quote": "5000000", "mark_price": "1.0", "index_price": "1.0"}]
        return []

    gate.get_json = fake_gate  # type: ignore[method-assign]
    g_snaps = await gate.fetch_future_tickers()
    assert len(g_snaps) == 1
    assert g_snaps[0].funding_interval_hours == 1
    assert g_snaps[0].funding_cap_pct == pytest.approx(1.5)
    await gate.client.aclose()

    bitget = BitgetAdapter()
    bitget._last_known_funding_meta["BTWUSDT"] = (1, 2.0, -2.0)

    async def fake_bg(url: str, **kwargs):
        if "contracts" in url:
            return {"data": [{"symbol": "BTWUSDT", "baseCoin": "BTW", "quoteCoin": "USDT", "symbolStatus": "normal"}]}
        if "tickers" in url:
            return {"data": [{"symbol": "BTWUSDT", "bidPr": "1.0", "askPr": "1.001", "bidSz": "5000", "askSz": "5000", "usdtVolume": "6000000", "markPrice": "1.0", "indexPrice": "1.0", "fundingRate": "-0.001"}]}
        if "current-fund-rate" in url:
            raise httpx.ConnectTimeout("bitget funding endpoint 503")
        return {"data": []}

    bitget.get_json = fake_bg  # type: ignore[method-assign]
    bg_snaps = await bitget.fetch_future_tickers()
    assert len(bg_snaps) == 1
    assert bg_snaps[0].funding_interval_hours == 1
    assert bg_snaps[0].funding_cap_pct == pytest.approx(2.0)
    await bitget.client.aclose()


# ---------------------------------------------------------------------------
# 3. RollingPremiumFundingMemory dual-tick debounce & polarity
# ---------------------------------------------------------------------------

def test_rolling_memory_dual_tick_debounce_and_cap_expansion() -> None:
    mem = RollingPremiumFundingMemory()
    t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    key = _market_pf_key("binance", MarketType.FUTURE, "BTWUSDT", "BTWUSDT")

    # 1) 初始稳定态：4h, cap=1.0%
    mem.observe_markets([_mkt("binance", funding_interval_hours=4, funding_cap_pct=1.0, funding_rate_pct=-0.8, now=t0)], now=t0)
    assert mem.confirmed_interval_jump(key, now_s=int(t0.timestamp())) is None

    # 2) 单拍跳变到 1h（间隔 < 15s 或仅 1 拍）：严禁误触发
    t1 = t0 + timedelta(seconds=10)
    mem.observe_markets([_mkt("binance", funding_interval_hours=1, funding_cap_pct=1.0, funding_rate_pct=-0.8, now=t1)], now=t1)
    assert mem.confirmed_interval_jump(key, now_s=int(t1.timestamp())) is None

    # 3) 当拍 cap=None 时禁止确认跳变（防元接口缺失误判）
    t2 = t1 + timedelta(seconds=20)
    mem.observe_markets([_mkt("binance", funding_interval_hours=1, funding_cap_pct=None, funding_rate_pct=-0.8, now=t2)], now=t2)
    assert mem.confirmed_interval_jump(key, now_s=int(t2.timestamp())) is None

    # 4) 间隔 >= 15s 且实源 cap>0 的第 2 拍确认：正式产出 (4 -> 1)
    t3 = t1 + timedelta(seconds=25)
    mem.observe_markets([_mkt("binance", funding_interval_hours=1, funding_cap_pct=1.0, funding_rate_pct=-0.8, now=t3)], now=t3)
    jump = mem.confirmed_interval_jump(key, now_s=int(t3.timestamp()))
    assert jump is not None
    assert jump[0] == 4 and jump[1] == 1

    # 5) 上限放宽 1.0% -> 2.0% (>= 1.5x) 需双拍间隔 >= 15s 才确认
    t4 = t3 + timedelta(seconds=60)
    mem.observe_markets([_mkt("binance", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-1.2, now=t4)], now=t4)
    assert mem.confirmed_cap_expansion(key, now_s=int(t4.timestamp())) is None
    t5 = t4 + timedelta(seconds=20)
    mem.observe_markets([_mkt("binance", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-1.2, now=t5)], now=t5)
    cap_jump = mem.confirmed_cap_expansion(key, now_s=int(t5.timestamp()))
    assert cap_jump is not None
    assert cap_jump[0] == pytest.approx(1.0) and cap_jump[1] == pytest.approx(2.0)

    # 6) 60m 主导极性为负（贴水）
    assert mem.dominant_polarity_60m(key, now_s=int(t5.timestamp())) == -1


# ---------------------------------------------------------------------------
# 4. Six-exchange rules, OKX left-open window & next_period, Bitget/Aster follow BN, TradFi
# ---------------------------------------------------------------------------

def _make_1h_history(end_dt: datetime, rates_pct: list[float]) -> list[FundingHistoryPoint]:
    n = len(rates_pct)
    return [
        FundingHistoryPoint(
            ts_ms=int((end_dt - timedelta(hours=(n - 1 - i))).timestamp() * 1000),
            rate_pct=r,
        )
        for i, r in enumerate(rates_pct)
    ]


def test_binance_bybit_gate_16h_rules_and_grace_window() -> None:
    now = datetime(2026, 12, 22, 16, 10, tzinfo=UTC)
    last_bar = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    tracker = FundingIntervalTransitionTracker()

    # Binance: 14x <= 0.025% -> target 4h (+15m)
    tracker.seed_history("binance", "BTWUSDT", _make_1h_history(last_bar, [0.025] * 14), default_interval_hours=4, now=now)
    bn_mkt = _mkt("binance", funding_interval_hours=1, funding_rate_pct=0.02, funding_next_time=last_bar + timedelta(hours=1), now=now)
    bn_st = tracker.get_leg_state(bn_mkt, now=now)
    assert bn_st.phase == "REVERTING"
    assert bn_st.target_interval_hours == 4
    assert bn_st.settled_streak == 14
    assert bn_st.urgency == "imminent"
    assert bn_st.earliest_switch_at == last_bar + timedelta(hours=2, minutes=15)

    # Gate: 严格 < 0.025%，恰好 0.025% 断链！
    tracker.seed_history("gate", "BTW_USDT", _make_1h_history(last_bar, [0.025] * 16), default_interval_hours=4, now=now)
    gate_mkt = _mkt("gate", raw_symbol="BTW_USDT", funding_interval_hours=1, funding_rate_pct=0.01, funding_next_time=last_bar + timedelta(hours=1), now=now)
    gate_st = tracker.get_leg_state(gate_mkt, now=now)
    assert gate_st.settled_streak == 0

    # Gate: 0.024% x 15 -> imminent +5m
    tracker.seed_history("gate", "KAT_USDT", _make_1h_history(last_bar, [0.024] * 15), default_interval_hours=4, now=now)
    gate_kat = _mkt("gate", symbol="KATUSDT", raw_symbol="KAT_USDT", funding_interval_hours=1, funding_rate_pct=0.01, funding_next_time=last_bar + timedelta(hours=1), now=now)
    gate_kat_st = tracker.get_leg_state(gate_kat, now=now)
    assert gate_kat_st.settled_streak == 15
    assert gate_kat_st.earliest_switch_at == last_bar + timedelta(hours=1, minutes=5)

    # Bybit: 一步直回原默认 8h (+4m)，且 16 次空窗期不产生负倒计时、超 delay+20m 标 overdue
    tracker.seed_history("bybit", "IOTXUSDT", _make_1h_history(last_bar, [0.02] * 16), default_interval_hours=8, now=now)
    bybit_mkt = _mkt("bybit", symbol="IOTXUSDT", raw_symbol="IOTXUSDT", funding_interval_hours=1, funding_rate_pct=0.01, funding_next_time=last_bar + timedelta(hours=1), now=now)
    st_grace = tracker.get_leg_state(bybit_mkt, now=last_bar + timedelta(minutes=6))
    assert st_grace.target_interval_hours == 8
    assert st_grace.earliest_switch_at is not None
    assert st_grace.earliest_switch_at >= last_bar + timedelta(minutes=7)  # >= now + 60s 无负倒计时
    assert st_grace.switch_overdue is False

    st_overdue = tracker.get_leg_state(bybit_mkt, now=last_bar + timedelta(minutes=30))
    assert st_overdue.switch_overdue is True
    assert st_overdue.confidence == "low"


def test_okx_left_open_window_next_period_locked_and_step_escalation() -> None:
    # 1) 严格左开右闭 (grid - 12h, grid]：grid = 16:00，窗口起点 04:00 处的脏值 0.80% 必须被排除，仅检查 (04:00, 16:00]
    now = datetime(2026, 12, 22, 14, 30, tzinfo=UTC)
    pts = [
        FundingHistoryPoint(ts_ms=int(datetime(2026, 12, 22, 4, 0, tzinfo=UTC).timestamp() * 1000), rate_pct=0.80),
        *[
            FundingHistoryPoint(ts_ms=int(datetime(2026, 12, 22, h, 0, tzinfo=UTC).timestamp() * 1000), rate_pct=0.15)
            for h in range(5, 15)
        ],
    ]
    cur_ok, qual_h, grid, overdue = evaluate_okx_12h_window(
        pts,
        now=now,
        current_interval_hours=1,
        target_interval_hours=4,
        next_settlement=datetime(2026, 12, 22, 15, 0, tzinfo=UTC),
        projected_period0_rate_pct=0.10,
        projected_period1_rate_pct=0.10,
        steady_rate_pct=0.10,
    )
    assert cur_ok is True
    assert grid == datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    assert qual_h >= 10.0
    assert overdue is False

    # 2) OKX method=next_period 锁死当期触 cap -> locked_imminent，且逐级 4h -> 2h，消除 +1 期偏移
    tracker = FundingIntervalTransitionTracker()
    # OKX next_period 下 funding_next_time 报的是再下一期 20:00，真实当期结算是 16:00
    okx_mkt = _mkt(
        "okx",
        symbol="BTWUSDT",
        raw_symbol="BTW-USDT-SWAP",
        funding_interval_hours=4,
        funding_rate_pct=1.50,
        funding_next_rate_pct=0.80,
        funding_cap_pct=1.50,
        funding_floor_pct=-1.50,
        funding_method="next_period",
        funding_next_time=datetime(2026, 12, 22, 20, 0, tzinfo=UTC),
        now=now,
    )
    st = tracker.get_leg_state(okx_mkt, now=now)
    assert st.phase == "ESCALATING"
    assert st.urgency == "locked_imminent"
    assert st.confidence == "locked"
    assert st.target_interval_hours == 2
    assert st.earliest_switch_at == datetime(2026, 12, 22, 16, 0, tzinfo=UTC)


def test_bitget_follow_bn_and_aster_mirror_and_stuck_and_tradfi_exempt() -> None:
    now = datetime(2026, 12, 22, 16, 10, tzinfo=UTC)
    last_bar = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    tracker = FundingIntervalTransitionTracker()

    # 1) Bitget 强锚定 BN：BN 仍 1h（仅 5/16），即便 BG 自身已连达 16/16 也不得误判即将切回
    tracker.seed_history("binance", "BTWUSDT", _make_1h_history(last_bar, [0.50] * 11 + [0.01] * 5), default_interval_hours=4, now=now)
    tracker.seed_history("bitget", "BTWUSDT", _make_1h_history(last_bar, [0.01] * 16), default_interval_hours=4, now=now)
    bn_1h = _mkt("binance", funding_interval_hours=1, funding_rate_pct=0.01, funding_next_time=last_bar + timedelta(hours=1), now=now)
    bg_1h = _mkt("bitget", funding_interval_hours=1, funding_rate_pct=0.01, funding_next_time=last_bar + timedelta(hours=1), now=now)
    bg_wait = tracker.get_leg_state(bg_1h, peer_markets=[bn_1h, bg_1h], now=now)
    assert bg_wait.rule_family == "bitget_follow_bn_waiting"
    assert bg_wait.anchor_exchange == "binance"
    assert bg_wait.anchor_streak == 5
    assert bg_wait.urgency != "imminent"

    # 2) BN 已回 4h（最近有 1h 历史）而 Bitget 仍 1h -> bitget_follow_bn_pending；同币 Aster 仍 1h -> STUCK_1H_LAG_BN
    bn_4h = _mkt("binance", funding_interval_hours=4, funding_rate_pct=0.01, now=now)
    aster_1h = _mkt("aster", funding_interval_hours=1, funding_rate_pct=0.01, now=now)
    bg_pending = tracker.get_leg_state(bg_1h, peer_markets=[bn_4h, bg_1h, aster_1h], now=now)
    assert bg_pending.rule_family == "bitget_follow_bn_pending"
    assert bg_pending.urgency == "pending_follow"
    assert bg_pending.confidence == "medium_high"

    aster_stuck = tracker.get_leg_state(aster_1h, peer_markets=[bn_4h, bg_1h, aster_1h], now=now)
    assert aster_stuck.phase == "STUCK_1H_LAG_BN"
    assert aster_stuck.rule_family == "aster_manual_batch_lag_bn"

    # Aster 严禁进入 A 池拉历史
    pool = tracker.select_fast_pool([bn_4h, bg_1h, aster_1h], now=now)
    assert all(ex != "aster" for ex, _, _ in pool)

    # 3) BN 临切 1h 时，同币 Aster 慢周期腿镜像预警 aster_mirror_bn
    bn_escalating = _mkt(
        "binance",
        symbol="KATUSDT",
        raw_symbol="KATUSDT",
        funding_interval_hours=4,
        funding_rate_pct=-1.98,
        premium_index_pct=-4.5,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        funding_next_time=now + timedelta(minutes=20),
        now=now,
    )
    aster_4h = _mkt(
        "aster",
        symbol="KATUSDT",
        raw_symbol="KATUSDT",
        funding_interval_hours=4,
        funding_rate_pct=-0.20,
        funding_next_time=now + timedelta(minutes=20),
        now=now,
    )
    aster_mirror = tracker.get_leg_state(aster_4h, peer_markets=[bn_escalating, aster_4h], now=now)
    assert aster_mirror.phase == "ESCALATING"
    assert aster_mirror.rule_family == "aster_mirror_bn"

    # 4) 未上 BN 的币（INIT），Bitget 回退自身 16x 启发式参考
    tracker.seed_history("bitget", "INITUSDT", _make_1h_history(last_bar, [0.01] * 14), default_interval_hours=4, now=now)
    bg_init = _mkt("bitget", symbol="INITUSDT", raw_symbol="INITUSDT", funding_interval_hours=1, funding_rate_pct=0.01, funding_next_time=last_bar + timedelta(hours=1), now=now)
    init_st = tracker.get_leg_state(bg_init, peer_markets=[bg_init], now=now)
    assert init_st.rule_family == "bitget_heuristic_16h"
    assert init_st.confidence == "medium_heuristic"

    # 5) TradFi 豁免（含非 BN 所靠同标的 BN peer 传染识别）
    bn_ewy = _mkt("binance", symbol="EWYUSDT", raw_symbol="EWYUSDT", funding_interval_hours=4, tradfi_underlying_type="ETF", now=now)
    bybit_ewy = _mkt("bybit", symbol="EWYUSDT", raw_symbol="EWYUSDT", funding_interval_hours=1, now=now)
    assert is_tradfi_market(bybit_ewy, peer_markets=[bn_ewy, bybit_ewy], now=now) is True
    assert tracker.get_leg_state(bybit_ewy, peer_markets=[bn_ewy, bybit_ewy], now=now).is_tradfi is True


@pytest.mark.asyncio
async def test_binance_sync_uses_starttime_and_0330_delayed_retry() -> None:
    now_0130 = datetime(2026, 12, 22, 16, 1, 35, tzinfo=UTC)
    captured_urls: list[str] = []
    # 第一轮只返回 15:00（滞后于 16:00），触发 pending_0330_hour_ms 标记；第二轮返回 16:00
    call_idx = 0

    async def fake_fetch(url: str):
        nonlocal call_idx
        captured_urls.append(url)
        call_idx += 1
        if call_idx == 1:
            return [{"fundingTime": int(datetime(2026, 12, 22, 15, 0, tzinfo=UTC).timestamp() * 1000), "fundingRate": "0.0001"}]
        return [{"fundingTime": int(datetime(2026, 12, 22, 16, 0, tzinfo=UTC).timestamp() * 1000), "fundingRate": "0.0001"}]

    tracker = FundingIntervalTransitionTracker()
    tracker._fetch_json = fake_fetch  # type: ignore[method-assign]
    await tracker.sync_symbol("binance", "BTWUSDT", current_interval_hours=1, now=now_0130, check_delay_retry=True)
    assert any("startTime=" in u and "limit=28" in u for u in captured_urls)
    assert tracker._history_cache[("binance", "BTWUSDT")].pending_0330_hour_ms is not None

    retried = await tracker.retry_delayed_symbols(now=datetime(2026, 12, 22, 16, 3, 35, tzinfo=UTC))
    assert retried == 1
    assert len(tracker._history_cache[("binance", "BTWUSDT")].points) == 2


# ---------------------------------------------------------------------------
# 5. Dynamic dual-track timeline & three-view alignment & regime disambiguation
# ---------------------------------------------------------------------------

def test_dynamic_timeline_cap_not_scaled_reported_only_and_three_views() -> None:
    now = datetime(2026, 12, 22, 12, 30, tzinfo=UTC)
    # 买腿稳定 8h，卖腿 4h 封顶 -2.0%（逆风付息）且在 13:00 临切 1h
    buy_mkt = _mkt("binance", bid=1.0, ask=1.0005, funding_rate_pct=0.01, funding_interval_hours=8, funding_next_time=datetime(2026, 12, 22, 16, 0, tzinfo=UTC), now=now)
    sell_mkt = _mkt(
        "bybit",
        bid=1.012,
        ask=1.0125,
        index_price=None,
        no_mark_price=True,
        funding_rate_pct=-2.0,
        premium_index_pct=None,  # 检验 reported_only 兜底路径：逆风封顶切 1h 不缩小、cap 不缩放！
        funding_interval_hours=4,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        funding_next_time=datetime(2026, 12, 22, 13, 0, tzinfo=UTC),
        now=now,
    )
    sell_tr = LegIntervalTransitionState(
        exchange="bybit",
        symbol="BTWUSDT",
        raw_symbol="BTWUSDT",
        current_interval_hours=4,
        phase="ESCALATING",
        urgency="imminent",
        confidence="high",
        target_interval_hours=1,
        earliest_switch_at=datetime(2026, 12, 22, 13, 0, tzinfo=UTC),
    )

    b_proj = project_leg_funding(buy_mkt, side="long", now=now)
    s_proj = project_leg_funding(sell_mkt, side="short", now=now)
    static_tl = simulate_funding_timeline(b_proj, s_proj, buy_mkt, sell_mkt, now=now, horizon_hours=8)
    dyn_tl = simulate_transition_aware_timeline(b_proj, s_proj, buy_mkt, sell_mkt, now=now, sell_transition=sell_tr, horizon_hours=8)

    # 切入 1h 后每小时继续按 -2.0% 封顶扣息，8h 累计逆风显著恶化于静态 4h
    assert dyn_tl[-1].cumulative_net_cf_pct < static_tl[-1].cumulative_net_cf_pct - 4.0
    # 核查切后单次结算费率绝对值未缩放（仍达 -2.0%，绝非 -2.0% * 1/4 = -0.5%）
    post_events = [ev for ev in dyn_tl if ev.at_ms > int(datetime(2026, 12, 22, 13, 0, tzinfo=UTC).timestamp() * 1000) and ev.sell_leg_settled]
    assert post_events and all(abs(ev.sell_leg_rate_pct or 0.0) >= 1.9 for ev in post_events)

    # 主路线、反手评估与 Top-6 PK 三视图同源分析（带真实负溢价 -4.5% 对应 4h 封顶 -2.0%）
    sell_mkt_prem = sell_mkt.model_copy(update={"premium_index_pct": -4.5})
    opp = _opp(buy_mkt, sell_mkt_prem, open_spread_pct=1.15, close_spread_pct=1.25, now=now)
    peer_okx = _mkt("okx", bid=1.008, ask=1.009, funding_rate_pct=0.01, funding_interval_hours=8, now=now)
    tr_map = {("bybit", "BTWUSDT"): sell_tr}
    eq_static = analyze_route_equilibrium(
        opp=opp,
        buy_leg=buy_mkt,
        sell_leg=sell_mkt_prem,
        peer_markets=(buy_mkt, sell_mkt_prem, peer_okx),
        raw_history=(),
        history_source="none",
        censored_below_pct=None,
        baseline=None,
        baseline_fwd=None,
        baseline_rev=None,
        ladder=_make_ladder(1.15, 1.25),
        fee_settings=FeeSettings(),
        card_settings=AstroCardSettings(),
        risk_settings=RiskSettings(),
        excluded_exchanges=frozenset(),
        frozen_keys=frozenset(),
        now=now,
    )
    eq_dyn = analyze_route_equilibrium(
        opp=opp,
        buy_leg=buy_mkt,
        sell_leg=sell_mkt_prem,
        peer_markets=(buy_mkt, sell_mkt_prem, peer_okx),
        raw_history=(),
        history_source="none",
        censored_below_pct=None,
        baseline=None,
        baseline_fwd=None,
        baseline_rev=None,
        ladder=_make_ladder(1.15, 1.25),
        fee_settings=FeeSettings(),
        card_settings=AstroCardSettings(),
        risk_settings=RiskSettings(),
        excluded_exchanges=frozenset(),
        frozen_keys=frozenset(),
        now=now,
        transitions_by_leg_key=tr_map,
    )
    # 逆风恶化：动态直接覆写主 BE（更高），并输出 adverse transition_comparison
    assert eq_dyn.breakeven_open_pct > eq_static.breakeven_open_pct
    assert eq_dyn.transition_comparison is not None
    assert eq_dyn.transition_comparison["impact"] == "adverse"

    # 反手方向（买 bybit 临切 1h 吃负费 -2.0%）则是顺风催化：主保守 BE 不透支，但对比块为 favorable
    rev_opp = _opp(sell_mkt_prem, buy_mkt, open_spread_pct=-1.25, close_spread_pct=-1.15, now=now)
    eq_fav_static = analyze_route_equilibrium(
        opp=rev_opp,
        buy_leg=sell_mkt_prem,
        sell_leg=buy_mkt,
        peer_markets=(buy_mkt, sell_mkt_prem),
        raw_history=(),
        history_source="none",
        censored_below_pct=None,
        baseline=None,
        baseline_fwd=None,
        baseline_rev=None,
        ladder=_make_ladder(-1.25, -1.15),
        fee_settings=FeeSettings(),
        card_settings=AstroCardSettings(),
        risk_settings=RiskSettings(),
        excluded_exchanges=frozenset(),
        frozen_keys=frozenset(),
        now=now,
    )
    eq_fav_dyn = analyze_route_equilibrium(
        opp=rev_opp,
        buy_leg=sell_mkt_prem,
        sell_leg=buy_mkt,
        peer_markets=(buy_mkt, sell_mkt_prem),
        raw_history=(),
        history_source="none",
        censored_below_pct=None,
        baseline=None,
        baseline_fwd=None,
        baseline_rev=None,
        ladder=_make_ladder(-1.25, -1.15),
        fee_settings=FeeSettings(),
        card_settings=AstroCardSettings(),
        risk_settings=RiskSettings(),
        excluded_exchanges=frozenset(),
        frozen_keys=frozenset(),
        now=now,
        transitions_by_leg_key=tr_map,
    )
    assert eq_fav_dyn.breakeven_open_pct == pytest.approx(eq_fav_static.breakeven_open_pct, abs=1e-4)
    assert eq_fav_dyn.transition_comparison is not None
    assert eq_fav_dyn.transition_comparison["impact"] == "favorable"


def test_arb_regime_disambiguation_aligned_tailwind_headwind() -> None:
    now = datetime(2026, 12, 22, 12, 30, tzinfo=UTC)
    b = _mkt("bybit", funding_interval_hours=4, funding_rate_pct=-0.05, now=now)
    s = _mkt("binance", funding_interval_hours=4, funding_rate_pct=0.05, now=now)
    opp = _opp(b, s, open_spread_pct=1.0, close_spread_pct=1.1, now=now)

    # 1) JUST_REVERTED 且切后同频 -> INTERVAL_REVERTED_ALIGNED，不机械置 rule_change_active=True
    rev_tr = LegIntervalTransitionState(
        exchange="bybit",
        symbol="BTWUSDT",
        raw_symbol="BTWUSDT",
        current_interval_hours=4,
        phase="JUST_REVERTED",
        urgency="confirmed",
        confidence="high",
        previous_interval_hours=1,
        dominant_fast_polarity=-1,
    )
    rep_aligned = analyze_arb_regime(
        symbol="BTWUSDT",
        buy_exchange="bybit",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[b, s],
        opp=opp,
        buy_market=b,
        sell_market=s,
        buy_transition=rev_tr,
        now=now,
    )
    assert rep_aligned.interval_transition_signal == "INTERVAL_REVERTED_ALIGNED"
    assert rep_aligned.rule_change_active is False

    # 2) JUST_ESCALATED 顺风 vs 逆风
    esc_buy_tr = LegIntervalTransitionState(
        exchange="bybit",
        symbol="BTWUSDT",
        raw_symbol="BTWUSDT",
        current_interval_hours=1,
        phase="JUST_ESCALATED",
        urgency="confirmed",
        confidence="high",
        previous_interval_hours=4,
    )
    b_neg = _mkt("bybit", funding_interval_hours=1, funding_rate_pct=-0.50, now=now)
    rep_tw = analyze_arb_regime(
        symbol="BTWUSDT",
        buy_exchange="bybit",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[b_neg, s],
        opp=_opp(b_neg, s, now=now),
        buy_market=b_neg,
        sell_market=s,
        buy_transition=esc_buy_tr,
        now=now,
    )
    assert rep_tw.interval_transition_signal == "INTERVAL_ACCEL_TAILWIND"

    b_pos = _mkt("bybit", funding_interval_hours=1, funding_rate_pct=0.50, now=now)
    rep_hw = analyze_arb_regime(
        symbol="BTWUSDT",
        buy_exchange="bybit",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        markets=[b_pos, s],
        opp=_opp(b_pos, s, now=now),
        buy_market=b_pos,
        sell_market=s,
        buy_transition=esc_buy_tr,
        now=now,
    )
    assert rep_hw.interval_transition_signal == "INTERVAL_ACCEL_HEADWIND"


# ---------------------------------------------------------------------------
# 6. SemiSignalEngine: 4 modes, _interval_watch_queue, priority/cooldown, D1/M-02/M-03, reconcile, PingDeck
# ---------------------------------------------------------------------------

def test_normalize_trigger_mode_four_modes() -> None:
    assert _normalize_trigger_mode("FUNDING_CARRY", "INTERVAL_ACCEL_ARB") == INTERVAL_ACCEL_TRIGGER_MODE
    assert _normalize_trigger_mode("FUNDING_CARRY", "INTERVAL_REVERT_ARB") == INTERVAL_REVERT_TRIGGER_MODE
    assert _normalize_trigger_mode("FUNDING_CARRY", "BASIS_FUNDING_CONFLUENCE") == CONFLUENCE_TRIGGER_MODE
    assert _normalize_trigger_mode("FUNDING_CARRY", "") == SINGLE_CARRY_TRIGGER_MODE


@pytest.mark.asyncio
async def test_interval_watch_queue_isolation_and_pruning(tmp_path: Path) -> None:
    db = await aiosqlite.connect(str(tmp_path / "semi.db"))
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    repo = SemiSignalRepository(db)
    now = datetime(2026, 12, 22, 12, 30, tzinfo=UTC)
    tracker = FundingIntervalTransitionTracker()
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        repo=repo,
        interval_transition_tracker=tracker,
        semi_interval_transition_mode="watch_only",
    )

    # 非锁死预判态（Bybit 14/16h 临回 4h）按 D1 强制入 _interval_watch_queue，不被 _funding_watch_queue 覆写清空
    last_bar = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    tracker.seed_history("bybit", "BTWUSDT", _make_1h_history(last_bar, [-0.015] * 14), default_interval_hours=4, now=now)
    buy_mkt = _mkt("bybit", funding_interval_hours=1, funding_rate_pct=-0.015, premium_index_pct=-0.02, funding_next_time=last_bar + timedelta(hours=1), now=now)
    sell_mkt = _mkt("binance", funding_interval_hours=4, funding_rate_pct=0.15, premium_index_pct=0.35, now=now)
    opp = _opp(buy_mkt, sell_mkt, open_spread_pct=1.20, close_spread_pct=1.30, now=now)
    _seed_baseline(engine.baseline, opp, p50=0.05, now_s=int(now.timestamp()))

    res = await engine.evaluate_interval_transition_opportunities([opp], [buy_mkt, sell_mkt], RiskSettings(), now=now)
    assert res == []  # D1 + watch_only：不发 ACTIONABLE Push
    assert len(engine._interval_watch_queue) == 1
    watch_id = engine._interval_watch_queue[0].signal_id
    assert engine.get_watch_signal(watch_id) is not None

    # 清空 _funding_watch_queue 绝不影响 _interval_watch_queue
    engine._funding_watch_queue = []
    assert any(item["signal_id"] == watch_id for item in engine.watch_queue)

    # prune_watch_matching 与 prune_watch_matching_exchange 同步裁剪 _interval_watch_queue
    removed = engine.prune_watch_matching("BTWUSDT", buy_exchange="bybit", sell_exchange="binance")
    assert removed == 1
    assert engine._interval_watch_queue == []

    # 重新填充后测试整所裁剪
    await engine.evaluate_interval_transition_opportunities([opp], [buy_mkt, sell_mkt], RiskSettings(), now=now)
    assert len(engine._interval_watch_queue) == 1
    assert engine.prune_watch_matching_exchange("bybit") == 1
    assert engine._interval_watch_queue == []
    await db.close()


@pytest.mark.asyncio
async def test_interval_accel_active_push_m03_peer_co_escalation_and_pingdeck(tmp_path: Path) -> None:
    db = await aiosqlite.connect(str(tmp_path / "semi_accel.db"))
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    repo = SemiSignalRepository(db)
    now = datetime(2026, 12, 22, 12, 30, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()
    tracker = FundingIntervalTransitionTracker(premium_funding_memory=mem)
    validator = SimpleNamespace(evaluate_notional_ladder=AsyncMock(return_value=_make_ladder(0.55, 0.70)))
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=validator,  # type: ignore[arg-type]
        repo=repo,
        premium_funding_memory=mem,
        interval_transition_tracker=tracker,
        semi_interval_transition_mode="active",
        excluded_signal_exchanges=frozenset(),
    )

    # 制造双拍确认的 Bybit 4h->1h JUST_ESCALATED（负费 -1.0%，买 Bybit 顺风收息）
    t0 = now - timedelta(seconds=90)
    t1 = now - timedelta(seconds=50)
    t2 = now - timedelta(seconds=10)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=4, funding_cap_pct=2.0, funding_rate_pct=-1.0, now=t0)], now=t0)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-1.0, now=t1)], now=t1)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-1.0, now=t2)], now=t2)

    buy_mkt = _mkt("bybit", funding_interval_hours=1, funding_rate_pct=-1.0, premium_index_pct=-1.2, funding_cap_pct=2.0, now=now)
    sell_mkt_calm = _mkt("binance", funding_interval_hours=4, funding_rate_pct=0.05, premium_index_pct=0.05, funding_cap_pct=2.0, now=now)
    opp = _opp(buy_mkt, sell_mkt_calm, open_spread_pct=0.55, close_spread_pct=0.70, now=now)

    # 1) 正常实锤 JUST_ESCALATED -> ACTIONABLE Push + PingDeck [周期加速] 卡
    winners = await engine.evaluate_interval_transition_opportunities([opp], [buy_mkt, sell_mkt_calm], RiskSettings(), now=now)
    assert len(winners) == 1
    w = winners[0]
    assert w.metrics["trigger_mode"] == INTERVAL_ACCEL_TRIGGER_MODE
    w_row = await repo.get(w.signal_id)
    assert w_row is not None
    payload = render_semi_signal_pingdeck_payload(w_row, is_dismiss=False, now_ms=int(now.timestamp() * 1000))
    assert "[周期加速]" in payload["title"]
    assert payload["metadata"]["trigger_mode"] == INTERVAL_ACCEL_TRIGGER_MODE

    # 2) M-03 对手腿也处于 ESCALATING(imminent) 导致最差 4h 净息 < +0.80% -> 拦截降 WATCH
    engine2 = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=validator,  # type: ignore[arg-type]
        repo=None,
        premium_funding_memory=mem,
        interval_transition_tracker=tracker,
        semi_interval_transition_mode="active",
    )
    sell_mkt_co_esc = _mkt(
        "binance",
        funding_interval_hours=4,
        funding_rate_pct=-1.98,
        premium_index_pct=-4.5,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        funding_next_time=now + timedelta(minutes=20),
        now=now,
    )
    opp_co = _opp(buy_mkt, sell_mkt_co_esc, open_spread_pct=0.55, close_spread_pct=0.70, now=now)
    winners_co = await engine2.evaluate_interval_transition_opportunities([opp_co], [buy_mkt, sell_mkt_co_esc], RiskSettings(), now=now)
    assert winners_co == []
    assert any(
        any(f.get("code") == "OPPOSING_LEG_CO_ESCALATING" for f in item.red_flags)
        for item in engine2._interval_watch_queue
    )
    await db.close()


@pytest.mark.asyncio
async def test_interval_revert_m02_causal_polarity_and_cross_stream_priority_and_cooldown(tmp_path: Path) -> None:
    db = await aiosqlite.connect(str(tmp_path / "semi_rev.db"))
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    repo = SemiSignalRepository(db)
    now = datetime(2026, 12, 22, 12, 10, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()
    tracker = FundingIntervalTransitionTracker(premium_funding_memory=mem)
    validator = SimpleNamespace(evaluate_notional_ladder=AsyncMock(return_value=_make_ladder(1.10, 1.25)))
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=validator,  # type: ignore[arg-type]
        repo=repo,
        premium_funding_memory=mem,
        interval_transition_tracker=tracker,
        semi_interval_transition_mode="active",
        excluded_signal_exchanges=frozenset(),
    )

    # 双拍确认 Bybit 1h->4h JUST_REVERTED，快周期内主导极性为负费贴水（dominant_fast_polarity=-1）
    t0 = now - timedelta(seconds=90)
    t1 = now - timedelta(seconds=50)
    t2 = now - timedelta(seconds=10)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-0.80, premium_index_pct=-1.1, now=t0)], now=t0)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=4, funding_cap_pct=2.0, funding_rate_pct=-0.02, premium_index_pct=-0.3, now=t1)], now=t1)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=4, funding_cap_pct=2.0, funding_rate_pct=-0.02, premium_index_pct=-0.3, now=t2)], now=t2)

    buy_rev = _mkt("bybit", funding_interval_hours=4, funding_rate_pct=-0.02, now=now)
    sell_peer = _mkt("binance", funding_interval_hours=4, funding_rate_pct=0.02, now=now)
    opp_ok = _opp(buy_rev, sell_peer, open_spread_pct=1.10, close_spread_pct=1.25, now=now)
    _seed_baseline(engine.baseline, opp_ok, p50=0.05, now_s=int(now.timestamp()))

    # M-02 反向验证：卖恢复腿（要求正费升水）被因果极性锁死直接拒绝
    opp_wrong_dir = _opp(sell_peer, buy_rev, open_spread_pct=1.10, close_spread_pct=1.25, now=now)
    _seed_baseline(engine.baseline, opp_wrong_dir, p50=0.05, now_s=int(now.timestamp()))
    wrong_winners = await engine.evaluate_interval_transition_opportunities([opp_wrong_dir], [buy_rev, sell_peer], RiskSettings(), now=now)
    assert wrong_winners == []

    # 正向（买恢复腿，负费贴水修复）：通过并持久化为 INTERVAL_REVERT_ARB
    ok_winners = await engine.evaluate_interval_transition_opportunities([opp_ok], [buy_rev, sell_peer], RiskSettings(), now=now)
    assert len(ok_winners) == 1
    assert ok_winners[0].metrics["trigger_mode"] == INTERVAL_REVERT_TRIGGER_MODE
    rev_row = await repo.get(ok_winners[0].signal_id)
    assert rev_row is not None
    rev_payload = render_semi_signal_pingdeck_payload(rev_row, is_dismiss=False, now_ms=int(now.timestamp() * 1000))
    assert "[周期恢复]" in rev_payload["title"]

    # M-04 防跨流互踢：活跃 INTERVAL_REVERT_ARB 在途时，低优 BASIS_FUNDING_CONFLUENCE 连续 5 拍也绝不能踢除它
    now_ms = int(now.timestamp() * 1000)
    conf_cand = SemiAutoSignalCandidate(
        signal_id="conf-low-1",
        signal_key=signal_key_for_route("FUNDING_CARRY", "FF", "BTWUSDT", "bybit", "future", "binance", "future", epoch_tag="conf"),
        strategy_type="FUNDING_CARRY",
        tier="ACTIONABLE",
        symbol="BTWUSDT",
        pair_type="FF",
        route=ok_winners[0].route,
        metrics={"trigger_mode": CONFLUENCE_TRIGGER_MODE, "open_spread_pct": 1.2, "conservative_net_edge_pct": 0.6},
        red_flags=(),
        score=95.0,
        expires_at_ms=now_ms + 7200_000,
        created_at_ms=now_ms,
    )
    active_rows = await repo.list_recent(active_only=True, now_ms=now_ms)
    active_by_group = {("BTWUSDT", "FUNDING_CARRY"): active_rows}
    for step in range(5):
        suppressed: list[SemiAutoSignalCandidate] = []
        w_conf = await engine._dedupe_and_persist_group_winners(
            "FUNDING_CARRY", [conf_cand], active_by_group, now_ms=now_ms + (step + 1) * 30_000, suppressed_out=suppressed
        )
        assert w_conf == []
        assert len(suppressed) == 1
    still_active = await repo.list_status_active()
    assert len(still_active) == 1
    assert still_active[0]["metrics"]["trigger_mode"] == INTERVAL_REVERT_TRIGGER_MODE

    # 四模式冷却隔离：撤旧 INTERVAL_REVERT_ARB 后，新发 INTERVAL_ACCEL_ARB 绝不继承 2h 恢复冷却
    await repo.record_delivery_outcome(
        still_active[0]["signal_id"], expected_state="pending_push", ok=True, retryable=False, now_ms=now_ms + 1_000
    )
    await repo.mark_pending_dismiss(still_active[0]["signal_id"], status="INVALIDATED", reason="test", now_ms=now_ms + 2_000)
    accel_cand = SemiAutoSignalCandidate(
        signal_id="acc-new-1",
        signal_key=signal_key_for_route("FUNDING_CARRY", "FF", "BTWUSDT", "bybit", "future", "binance", "future", epoch_tag="ivacc"),
        strategy_type="FUNDING_CARRY",
        tier="ACTIONABLE",
        symbol="BTWUSDT",
        pair_type="FF",
        route=ok_winners[0].route,
        metrics={"trigger_mode": INTERVAL_ACCEL_TRIGGER_MODE, "open_spread_pct": 0.6, "conservative_net_edge_pct": 0.9},
        red_flags=(),
        score=85.0,
        expires_at_ms=now_ms + 3600_000,
        created_at_ms=now_ms + 5_000,
    )
    w_acc = await engine._dedupe_and_persist_group_winners(
        "FUNDING_CARRY", [accel_cand], {}, now_ms=now_ms + 5_000
    )
    assert len(w_acc) == 1
    await db.close()


@pytest.mark.asyncio
async def test_reconcile_four_way_and_headwind_defense_and_closing_hint(tmp_path: Path) -> None:
    db = await aiosqlite.connect(str(tmp_path / "semi_rec.db"))
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    repo = SemiSignalRepository(db)
    now = datetime(2026, 12, 22, 16, 10, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    tracker = FundingIntervalTransitionTracker()
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        repo=repo,
        interval_transition_tracker=tracker,
    )

    # 1) 活跃 SPREAD_REVERSION 遇逆风卖腿临切 1h 致动态 4h 拖累击穿净边际 -> 1 拍提前撤旧
    sp_cand = SemiAutoSignalCandidate(
        signal_id="sp-hw-1",
        signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "BTWUSDT", "binance", "future", "bybit", "future"),
        strategy_type="SPREAD_REVERSION",
        tier="ACTIONABLE",
        symbol="BTWUSDT",
        pair_type="FF",
        route={"symbol": "BTWUSDT", "pair_type": "FF", "buy_exchange": "binance", "buy_market_type": "future", "buy_raw_symbol": "BTWUSDT", "sell_exchange": "bybit", "sell_market_type": "future", "sell_raw_symbol": "BTWUSDT"},
        metrics={"open_spread_pct": 1.20, "conservative_net_edge_pct": 0.80},
        red_flags=(),
        score=80.0,
        expires_at_ms=now_ms + 600_000,
        created_at_ms=now_ms - 10_000,
    )
    await repo.upsert_actionable(sp_cand, now_ms=now_ms - 10_000)
    b_calm = _mkt("binance", funding_interval_hours=8, funding_rate_pct=0.01, now=now)
    s_hw = _mkt("bybit", bid=1.012, ask=1.0125, funding_interval_hours=4, funding_rate_pct=-1.98, premium_index_pct=-4.5, funding_cap_pct=2.0, funding_floor_pct=-2.0, funding_next_time=now + timedelta(minutes=20), now=now)
    opp_sp = _opp(b_calm, s_hw, open_spread_pct=1.20, close_spread_pct=1.30, now=now)
    dismissed = await engine.reconcile_active_signals([opp_sp], markets=[b_calm, s_hw], now=now)
    assert dismissed == 1
    sp_row = await repo.get("sp-hw-1")
    assert sp_row is not None and sp_row["status"] == "INVALIDATED"
    assert "逆风腿" in sp_row["dismiss_reason"]

    # 2) 活跃 INTERVAL_REVERT_ARB 恢复腿再次跳回 1h -> 1 拍硬撤
    rv_cand = SemiAutoSignalCandidate(
        signal_id="rv-jump-1",
        signal_key=signal_key_for_route("FUNDING_CARRY", "FF", "KATUSDT", "bybit", "future", "binance", "future", epoch_tag="ivrev"),
        strategy_type="FUNDING_CARRY",
        tier="ACTIONABLE",
        symbol="KATUSDT",
        pair_type="FF",
        route={"symbol": "KATUSDT", "pair_type": "FF", "buy_exchange": "bybit", "buy_market_type": "future", "buy_raw_symbol": "KATUSDT", "sell_exchange": "binance", "sell_market_type": "future", "sell_raw_symbol": "KATUSDT"},
        metrics={"trigger_mode": INTERVAL_REVERT_TRIGGER_MODE, "transition_catalyst_leg": "buy", "open_spread_pct": 1.10},
        red_flags=(),
        score=82.0,
        expires_at_ms=now_ms + 3600_000,
        created_at_ms=now_ms - 60_000,
    )
    await repo.upsert_actionable(rv_cand, now_ms=now_ms - 60_000)
    kat_bybit_1h = _mkt("bybit", symbol="KATUSDT", raw_symbol="KATUSDT", funding_interval_hours=1, funding_rate_pct=-0.5, now=now)
    kat_bn_4h = _mkt("binance", symbol="KATUSDT", raw_symbol="KATUSDT", funding_interval_hours=4, funding_rate_pct=0.02, now=now)
    d2 = await engine.reconcile_active_signals([], markets=[kat_bybit_1h, kat_bn_4h], now=now)
    assert d2 == 1
    rv_row = await repo.get("rv-jump-1")
    assert rv_row is not None and rv_row["status"] == "INVALIDATED"
    assert "跳回 1h" in rv_row["dismiss_reason"]

    # 3) 活跃 SINGLE_SETTLEMENT_CARRY 核心 1h 收息腿达 14/16 -> 静默挂 INTERVAL_REVERT_WINDOW_CLOSING 橙标（不撤旧、不递增 version）
    now_sc = datetime(2026, 12, 22, 15, 45, tzinfo=UTC)
    now_sc_ms = int(now_sc.timestamp() * 1000)
    last_bar = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
    next_grid = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    tracker.seed_history("bybit", "SOLUSDT", _make_1h_history(last_bar, [-0.015] * 14), default_interval_hours=4, now=now_sc)
    sc_cand = SemiAutoSignalCandidate(
        signal_id="sc-close-1",
        signal_key=signal_key_for_route("FUNDING_CARRY", "FF", "SOLUSDT", "bybit", "future", "binance", "future"),
        strategy_type="FUNDING_CARRY",
        tier="ACTIONABLE",
        symbol="SOLUSDT",
        pair_type="FF",
        route={"symbol": "SOLUSDT", "pair_type": "FF", "buy_exchange": "bybit", "buy_market_type": "future", "buy_raw_symbol": "SOLUSDT", "sell_exchange": "binance", "sell_market_type": "future", "sell_raw_symbol": "SOLUSDT"},
        metrics={"trigger_mode": SINGLE_CARRY_TRIGGER_MODE, "open_spread_pct": 0.60, "conservative_net_edge_pct": 0.40},
        red_flags=(),
        score=85.0,
        expires_at_ms=now_sc_ms + 3600_000,
        created_at_ms=now_sc_ms - 60_000,
    )
    await repo.upsert_actionable(sc_cand, now_ms=now_sc_ms - 60_000)
    sol_b = _mkt("bybit", symbol="SOLUSDT", raw_symbol="SOLUSDT", bid=1.0, ask=1.0002, funding_interval_hours=1, funding_rate_pct=-0.02, premium_index_pct=-0.02, funding_next_time=next_grid, now=now_sc)
    sol_s = _mkt("binance", symbol="SOLUSDT", raw_symbol="SOLUSDT", bid=1.005, ask=1.0052, funding_interval_hours=4, funding_rate_pct=0.90, premium_index_pct=0.90, funding_next_time=next_grid, now=now_sc)
    d3 = await engine.reconcile_active_signals([], markets=[sol_b, sol_s], now=now_sc)
    assert d3 == 0
    sc_row = await repo.get("sc-close-1")
    assert sc_row is not None and sc_row["source_version"] == 1
    assert any(f.get("code") == INTERVAL_REVERT_WINDOW_CLOSING_FLAG_CODE for f in sc_row["red_flags"])
    await db.close()


# ---------------------------------------------------------------------------
# 7. SemiParamRecommender 4-mode routing & TriageDossier P2-3 stable fingerprint
# ---------------------------------------------------------------------------

def test_semi_param_recommender_four_modes() -> None:
    now = datetime(2026, 12, 22, 12, 30, tzinfo=UTC)
    b = _mkt("bybit", bid=1.0, ask=1.0005, funding_rate_pct=-0.02, funding_interval_hours=4, now=now)
    s = _mkt("binance", bid=1.012, ask=1.0125, funding_rate_pct=0.02, funding_interval_hours=4, now=now)
    opp = _opp(b, s, open_spread_pct=1.15, close_spread_pct=1.25, now=now)
    eq = analyze_route_equilibrium(
        opp=opp,
        buy_leg=b,
        sell_leg=s,
        peer_markets=(b, s),
        raw_history=(),
        history_source="none",
        censored_below_pct=None,
        baseline=None,
        baseline_fwd=None,
        baseline_rev=None,
        ladder=_make_ladder(1.15, 1.25),
        fee_settings=FeeSettings(),
        card_settings=AstroCardSettings(leverage=5),
        risk_settings=RiskSettings(),
        excluded_exchanges=frozenset(),
        frozen_keys=frozenset(),
        now=now,
    )

    rec_rev = recommend_astro_params(
        opp,
        strategy_type="FUNDING_CARRY",
        card_settings=AstroCardSettings(leverage=5),
        equilibrium=eq,
        trigger_mode=INTERVAL_REVERT_TRIGGER_MODE,
    )
    assert rec_rev.strategy_intent == "SPREAD_REVERSION"
    assert rec_rev.leverage <= 2
    assert rec_rev.disable_close is False

    rec_acc = recommend_astro_params(
        opp,
        strategy_type="FUNDING_CARRY",
        card_settings=AstroCardSettings(leverage=5),
        equilibrium=eq,
        trigger_mode=INTERVAL_ACCEL_TRIGGER_MODE,
    )
    assert rec_acc.leverage <= 2
    assert any("2x" in w or "追高" in w for w in (*rec_acc.warnings, *rec_acc.rationale))


@pytest.mark.asyncio
async def test_triage_dossier_passes_transitions_and_stable_p2_3_warnings() -> None:
    t1 = datetime(2026, 12, 22, 16, 10, tzinfo=UTC)
    t2 = datetime(2026, 12, 22, 16, 17, tzinfo=UTC)  # 7 分钟后再次研判，标题告警指纹必须稳定不变
    last_bar = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    tracker = FundingIntervalTransitionTracker()
    tracker.seed_history("bybit", "BTWUSDT", _make_1h_history(last_bar, [-0.015] * 14), default_interval_hours=4, now=t1)

    b1 = _mkt("bybit", bid=1.0, ask=1.0005, funding_interval_hours=1, funding_rate_pct=-0.015, funding_next_time=last_bar + timedelta(hours=1), now=t1)
    s1 = _mkt("binance", bid=1.01, ask=1.0105, funding_interval_hours=4, funding_rate_pct=0.05, now=t1)
    opp1 = _opp(b1, s1, open_spread_pct=0.95, close_spread_pct=1.05, now=t1)

    store = SimpleNamespace(
        get_all_markets=lambda: [b1, s1],
        get_opportunities=lambda: [opp1],
    )
    app_state = SimpleNamespace(snapshot_store=store, interval_transition_tracker=tracker)
    svc = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        interval_transition_tracker=tracker,
    )
    spec = DossierRouteSpec(
        symbol="BTWUSDT",
        pair_type="FF",
        buy_exchange="bybit",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        strategy_type="FUNDING_CARRY",
        trigger_mode=INTERVAL_REVERT_TRIGGER_MODE,
    )
    d1 = await svc.build_dossier(app_state, spec, force_refresh=True, now=t1)
    d2 = await svc.build_dossier(app_state, spec, force_refresh=True, now=t2)

    buy_tr_dict = d1["regime_analysis"]["buy_leg"]["interval_transition"]
    assert buy_tr_dict is not None
    assert buy_tr_dict["phase"] == "REVERTING"
    assert "14/16h" in buy_tr_dict["badge_text"]

    # P2-3：固定整点时刻与整数进度，跨分钟告警 title 完全一致不抖动
    w1 = [w["title"] for w in d1["verdict"]["soft_warnings"] if str(w.get("code", "")).startswith("INTERVAL_")]
    w2 = [w["title"] for w in d2["verdict"]["soft_warnings"] if str(w.get("code", "")).startswith("INTERVAL_")]
    assert w1 and w1 == w2
    assert "14/16h" in w1[0]


# ---------------------------------------------------------------------------
# 8. L2 Redteam Regression Tests (3 P1 fixes)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_redteam_p1_accel_blocks_bleeding_funding_and_existing_fast_adverse_peer(tmp_path: Path) -> None:
    """即使 500U 基差 >= 0.35%，若对手腿已处 1h/2h 深度逆风致 dyn_4h <= 0，严禁放行 ACTIONABLE。"""
    db = await aiosqlite.connect(str(tmp_path / "rt_bleed.db"))
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    repo = SemiSignalRepository(db)
    now = datetime(2026, 12, 22, 12, 30, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()
    tracker = FundingIntervalTransitionTracker(premium_funding_memory=mem)
    validator = SimpleNamespace(evaluate_notional_ladder=AsyncMock(return_value=_make_ladder(0.60, 0.70)))
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=validator,  # type: ignore[arg-type]
        repo=repo,
        premium_funding_memory=mem,
        interval_transition_tracker=tracker,
        semi_interval_transition_mode="active",
        excluded_signal_exchanges=frozenset(),
    )

    t0, t1, t2 = now - timedelta(seconds=90), now - timedelta(seconds=50), now - timedelta(seconds=10)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=4, funding_cap_pct=2.0, funding_rate_pct=-0.35, now=t0)], now=t0)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-0.35, now=t1)], now=t1)
    mem.observe_markets([_mkt("bybit", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-0.35, now=t2)], now=t2)

    buy_mkt = _mkt("bybit", funding_interval_hours=1, funding_rate_pct=-0.35, premium_index_pct=-0.35, funding_cap_pct=2.0, now=now)
    # 对手卖腿早已处 1h STABLE 深度负费（-1.80%/h，卖腿每小时付 1.80%，远超买腿每小时收 0.35%）
    sell_bleeding = _mkt(
        "binance",
        bid=1.006,
        ask=1.007,
        funding_interval_hours=1,
        funding_rate_pct=-1.80,
        premium_index_pct=-2.20,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        now=now,
    )
    opp = _opp(buy_mkt, sell_bleeding, open_spread_pct=0.60, close_spread_pct=0.70, now=now)
    winners = await engine.evaluate_interval_transition_opportunities([opp], [buy_mkt, sell_bleeding], RiskSettings(), now=now)
    assert winners == []
    assert any(w.symbol == "BTWUSDT" for w in engine._interval_watch_queue)
    await db.close()


@pytest.mark.asyncio
async def test_redteam_p1_bn_just_escalated_aster_mirror_triggers_m03_block(tmp_path: Path) -> None:
    """BN 刚切 1h（JUST_ESCALATED, earliest_switch_at=None）+ Aster 慢腿镜像预警时，须有非空切换时刻并触发 M-03 拦截。"""
    db = await aiosqlite.connect(str(tmp_path / "rt_aster_m03.db"))
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    repo = SemiSignalRepository(db)
    now = datetime(2026, 12, 22, 12, 5, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()
    tracker = FundingIntervalTransitionTracker(premium_funding_memory=mem)
    validator = SimpleNamespace(evaluate_notional_ladder=AsyncMock(return_value=_make_ladder(0.60, 0.70)))
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        orderbook_validator=validator,  # type: ignore[arg-type]
        repo=repo,
        premium_funding_memory=mem,
        interval_transition_tracker=tracker,
        semi_interval_transition_mode="active",
        excluded_signal_exchanges=frozenset(),
    )

    t0, t1, t2 = now - timedelta(seconds=90), now - timedelta(seconds=50), now - timedelta(seconds=10)
    mem.observe_markets([_mkt("binance", funding_interval_hours=4, funding_cap_pct=2.0, funding_rate_pct=-1.5, now=t0)], now=t0)
    mem.observe_markets([_mkt("binance", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-1.5, now=t1)], now=t1)
    mem.observe_markets([_mkt("binance", funding_interval_hours=1, funding_cap_pct=2.0, funding_rate_pct=-1.5, now=t2)], now=t2)

    bn_1h = _mkt(
        "binance",
        funding_interval_hours=1,
        funding_rate_pct=-1.50,
        premium_index_pct=-1.60,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        funding_next_time=datetime(2026, 12, 22, 13, 0, tzinfo=UTC),
        now=now,
    )
    aster_4h = _mkt(
        "aster",
        bid=1.006,
        ask=1.007,
        funding_interval_hours=4,
        funding_rate_pct=-1.95,
        premium_index_pct=-3.50,
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        funding_next_time=datetime(2026, 12, 22, 16, 0, tzinfo=UTC),
        now=now,
    )
    aster_st = tracker.get_leg_state(aster_4h, peer_markets=[bn_1h, aster_4h], now=now)
    assert aster_st.rule_family == "aster_mirror_bn"
    assert aster_st.earliest_switch_at is not None
    assert now < aster_st.earliest_switch_at <= now + timedelta(hours=1)

    opp = _opp(bn_1h, aster_4h, open_spread_pct=0.60, close_spread_pct=0.70, now=now)
    winners = await engine.evaluate_interval_transition_opportunities([opp], [bn_1h, aster_4h], RiskSettings(), now=now)
    assert winners == []
    assert any(
        any(f.get("code") == "OPPOSING_LEG_CO_ESCALATING" for f in w.red_flags)
        for w in engine._interval_watch_queue
    )
    await db.close()


@pytest.mark.asyncio
async def test_redteam_p1_off_mode_disables_all_reconcile_and_confluence_transition_hooks(tmp_path: Path) -> None:
    """SEMI_INTERVAL_TRANSITION_MODE=off 下（即便 tracker.enabled=True），撤旧防守、14/16 静默橙标与双正共振均不读取切换态。"""
    db = await aiosqlite.connect(str(tmp_path / "rt_off.db"))
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    repo = SemiSignalRepository(db)
    now = datetime(2026, 12, 22, 15, 45, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    last_bar = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
    next_grid = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    tracker = FundingIntervalTransitionTracker(enabled=True)
    tracker.seed_history("bybit", "SOLUSDT", _make_1h_history(last_bar, [-0.015] * 14), default_interval_hours=4, now=now)

    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        repo=repo,
        interval_transition_tracker=tracker,
        semi_interval_transition_mode="off",
    )

    sol_b = _mkt("bybit", symbol="SOLUSDT", raw_symbol="SOLUSDT", bid=1.0, ask=1.0002, funding_interval_hours=1, funding_rate_pct=-0.02, premium_index_pct=-0.02, funding_next_time=next_grid, now=now)
    sol_s = _mkt("binance", symbol="SOLUSDT", raw_symbol="SOLUSDT", bid=1.005, ask=1.0052, funding_interval_hours=4, funding_rate_pct=0.90, premium_index_pct=0.90, funding_next_time=next_grid, now=now)
    assert engine._get_symbol_transitions([sol_b, sol_s], now=now) == {}

    # 1) off 模式下：活跃 SPREAD_REVERSION 遇逆风临切腿不触发双向防守撤旧（未切 1h 时 4h 单次 -1.98% 未击穿 2.40% 价差）
    sp_cand = SemiAutoSignalCandidate(
        signal_id="sp-off-1",
        signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "BTWUSDT", "binance", "future", "bybit", "future"),
        strategy_type="SPREAD_REVERSION",
        tier="ACTIONABLE",
        symbol="BTWUSDT",
        pair_type="FF",
        route={"symbol": "BTWUSDT", "pair_type": "FF", "buy_exchange": "binance", "buy_market_type": "future", "buy_raw_symbol": "BTWUSDT", "sell_exchange": "bybit", "sell_market_type": "future", "sell_raw_symbol": "BTWUSDT"},
        metrics={"open_spread_pct": 2.40, "conservative_net_edge_pct": 2.00},
        red_flags=(),
        score=80.0,
        expires_at_ms=now_ms + 600_000,
        created_at_ms=now_ms - 10_000,
    )
    await repo.upsert_actionable(sp_cand, now_ms=now_ms - 10_000)
    b_calm = _mkt("binance", funding_interval_hours=8, funding_rate_pct=0.01, now=now)
    s_hw = _mkt("bybit", bid=1.024, ask=1.0245, funding_interval_hours=4, funding_rate_pct=-1.98, premium_index_pct=-4.5, funding_cap_pct=2.0, funding_floor_pct=-2.0, funding_next_time=now + timedelta(minutes=20), now=now)
    opp_sp = _opp(b_calm, s_hw, open_spread_pct=2.40, close_spread_pct=2.50, now=now)

    # 2) off 模式下：活跃 SINGLE_SETTLEMENT_CARRY 达 14/16 不挂 INTERVAL_REVERT_WINDOW_CLOSING 橙标
    sc_cand = SemiAutoSignalCandidate(
        signal_id="sc-off-1",
        signal_key=signal_key_for_route("FUNDING_CARRY", "FF", "SOLUSDT", "bybit", "future", "binance", "future"),
        strategy_type="FUNDING_CARRY",
        tier="ACTIONABLE",
        symbol="SOLUSDT",
        pair_type="FF",
        route={"symbol": "SOLUSDT", "pair_type": "FF", "buy_exchange": "bybit", "buy_market_type": "future", "buy_raw_symbol": "SOLUSDT", "sell_exchange": "binance", "sell_market_type": "future", "sell_raw_symbol": "SOLUSDT"},
        metrics={"trigger_mode": SINGLE_CARRY_TRIGGER_MODE, "open_spread_pct": 0.60, "conservative_net_edge_pct": 0.40},
        red_flags=(),
        score=85.0,
        expires_at_ms=now_ms + 3600_000,
        created_at_ms=now_ms - 60_000,
    )
    await repo.upsert_actionable(sc_cand, now_ms=now_ms - 60_000)

    dismissed = await engine.reconcile_active_signals([opp_sp], markets=[b_calm, s_hw, sol_b, sol_s], now=now)
    assert dismissed == 0
    sp_row = await repo.get("sp-off-1")
    assert sp_row is not None and sp_row["status"] == "ACTIVE"
    sc_row = await repo.get("sc-off-1")
    assert sc_row is not None
    assert not any(f.get("code") == INTERVAL_REVERT_WINDOW_CLOSING_FLAG_CODE for f in sc_row["red_flags"])
    await db.close()

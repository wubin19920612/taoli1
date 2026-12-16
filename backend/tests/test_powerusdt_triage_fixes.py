"""POWERUSDT 实盘暴露的 3 处高精度缺陷专项对抗回归测试：
1. Gate / OKX / HTX 合约 fetch_order_book 漏乘 quanto_multiplier / ctVal*ctMult / contract_size，
   及 OrderBookDepthValidator 兜底与 TradeAvailability / bn_offhours_funding 防双乘；
2. triage_equilibrium 正反向滑点跨快照误算（live_open_bbo - exec_mid）并翻倍虚抬 BE；
3. semi_param_recommender FUNDING_CARRY 盲用未填满 500U 档 VWAP 致负开仓与 -0.50% 哑占位清仓线误导。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.exchanges.gate import GateAdapter
from app.exchanges.okx import OKXAdapter
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import AstroCardSettings, FeeSettings, RiskSettings
from app.services.bn_offhours_funding import BnOffhoursFundingConfig, normalize_book
from app.services.orderbook_validator import (
    NotionalLadderResult,
    NotionalTierEvaluation,
    OrderBookDepthValidator,
    _apply_funding_override,
)
from app.services.semi_param_recommender import recommend_astro_params
from app.services.semi_signal_engine import BaselineStats
from app.services.spread_engine import build_directional_opportunity
from app.services.trade_availability import _book_metrics
from app.services.triage_equilibrium import RawSpreadSample, analyze_route_equilibrium


def _mk_market(
    exchange: str,
    *,
    symbol: str = "POWERUSDT",
    raw_symbol: str | None = None,
    bid: float = 0.1000,
    ask: float = 0.1001,
    funding_rate_pct: float = 0.01,
    interval_hours: int = 4,
    contract_size_multiplier: float | None = None,
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 16, 11, 30, 0, tzinfo=UTC)
    return MarketSnapshot(
        exchange=exchange,
        market_type=MarketType.FUTURE,
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        raw_symbol=raw_symbol or symbol,
        bid=bid,
        ask=ask,
        last=(bid + ask) / 2.0,
        mark_price=(bid + ask) / 2.0,
        index_price=(bid + ask) / 2.0,
        volume_24h_usdt=8_000_000.0,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_rate_pct,
        funding_interval_hours=interval_hours,
        funding_next_time=ts + timedelta(hours=interval_hours),
        contract_size_multiplier=contract_size_multiplier,
        timestamp=ts,
        upstream_timestamp=ts,
    )


class _StaticAdapter:
    def __init__(self, name: str, book: OrderBookSnapshot) -> None:
        self.name = name
        self.book = book

    async def fetch_order_book(self, symbol: str, market_type: MarketType, raw_symbol: str, limit: int = 20):
        return self.book


@pytest.mark.asyncio
async def test_bug1_gate_powerusdt_multiplier_and_bitget_not_scaled_and_no_double_multiply(
    monkeypatch,
) -> None:
    """复现 POWERUSDT (gate→bitget)：Gate quanto_multiplier=10 应还原 2,726U 实深，且 Bitget sizeMultiplier 绝不误乘。"""
    now = datetime(2026, 12, 16, 11, 30, 0, tzinfo=UTC)

    async def gate_get_json(self, url: str):
        if "/futures/usdt/contracts" in url and "/contracts/" not in url:
            return [{"name": "POWER_USDT", "quanto_multiplier": "10", "funding_interval": 14400}]
        if "/futures/usdt/tickers" in url:
            return [
                {
                    "contract": "POWER_USDT",
                    "highest_bid": "0.0999",
                    "lowest_ask": "0.1000",
                    "funding_rate": "-0.004",
                    "funding_interval": 14400,
                    "volume_24h_quote": "5000000",
                }
            ]
        # 2,726U 实深对应的张数：2,726 / (0.10 * 10) = 2,726 张（前 3 档）
        return {
            "bids": [{"p": "0.0999", "s": "1000"}, {"p": "0.0998", "s": "1726"}],
            "asks": [{"p": "0.1000", "s": "1000"}, {"p": "0.10005", "s": "1000"}, {"p": "0.1001", "s": "726"}],
        }

    monkeypatch.setattr(GateAdapter, "get_json", gate_get_json)
    gate = GateAdapter(batch_quotes_executable=True)
    gate_snaps = await gate.fetch_future_tickers()
    assert len(gate_snaps) == 1
    assert gate_snaps[0].contract_size_multiplier == pytest.approx(10.0)

    # Bitget 盘口已是币数，即使 MarketSnapshot.contract_size_multiplier=0.01（sizeMultiplier 步长），绝不能二次缩放
    bitget_snap = _mk_market(
        "bitget",
        raw_symbol="POWERUSDT",
        bid=0.1003,
        ask=0.1004,
        funding_rate_pct=0.01,
        contract_size_multiplier=0.01,
        now=now,
    )
    bitget_book = OrderBookSnapshot(
        exchange="bitget",
        market_type=MarketType.FUTURE,
        symbol="POWERUSDT",
        raw_symbol="POWERUSDT",
        bids=[OrderBookLevel(price=0.1003, size=30_000.0)],  # 3,009 U
        asks=[OrderBookLevel(price=0.1004, size=30_000.0)],
        timestamp=now,
    )

    opp = build_directional_opportunity(gate_snaps[0], bitget_snap, mode="FF")
    assert opp.buy_contract_size_multiplier == pytest.approx(10.0)
    assert opp.sell_contract_size_multiplier == pytest.approx(0.01)

    validator = OrderBookDepthValidator([gate, _StaticAdapter("bitget", bitget_book)])
    ladder = await validator.evaluate_notional_ladder(
        opp, RiskSettings(orderbook_depth_band_pct=2.0, ticker_collision_symbols=[])
    )
    assert ladder.ok is True
    # Gate 实深 ~2727U（不再是缩水 10 倍的 272U，也不是双倍乘算的 27,270U！）
    assert ladder.buy_depth_usdt == pytest.approx(1000 * 10 * 0.1000 + 1000 * 10 * 0.10005 + 726 * 10 * 0.1001, rel=1e-4)
    # Bitget 实深 ~3009U（绝不被 sizeMultiplier=0.01 误缩成 30U）
    assert ladder.sell_depth_usdt == pytest.approx(3009.0, rel=1e-4)
    t500 = next(t for t in ladder.tiers if t.notional_usdt == 500.0)
    assert t500.fully_filled is True
    assert t500.executable_open_pct is not None and t500.executable_open_pct > 0.25

    # 同步测试 validator 兜底路径：当适配器返回 contract_size_applied=False 时按 opp 面值补乘一次
    raw_unscaled_gate_book = OrderBookSnapshot(
        exchange="gate",
        market_type=MarketType.FUTURE,
        symbol="POWERUSDT",
        raw_symbol="POWER_USDT",
        bids=[OrderBookLevel(price=0.0999, size=1000.0)],
        asks=[OrderBookLevel(price=0.1000, size=1000.0)],  # 1000 张 * 10 = 10,000 币 = 1,000 U
        timestamp=now,
        contract_size_applied=False,
    )
    fallback_validator = OrderBookDepthValidator(
        [_StaticAdapter("gate", raw_unscaled_gate_book), _StaticAdapter("bitget", bitget_book)]
    )
    fallback_ladder = await fallback_validator.evaluate_notional_ladder(
        opp, RiskSettings(orderbook_depth_band_pct=2.0, ticker_collision_symbols=[])
    )
    assert fallback_ladder.buy_depth_usdt == pytest.approx(1000.0)
    val_res = await fallback_validator.validate(
        opp,
        RiskSettings(
            signal_validation_notional_usdt=500.0,
            min_top_of_book_depth_usdt=500.0,
            orderbook_depth_safety_multiple=1.5,
            orderbook_depth_band_pct=2.0,
            min_effective_open_pct=-1.0,
            ticker_collision_symbols=[],
        ),
    )
    assert val_res.buy_depth_usdt == pytest.approx(1000.0)
    assert val_res.sell_depth_usdt == pytest.approx(3009.0)


@pytest.mark.asyncio
async def test_bug1_trade_availability_and_bn_offhours_do_not_double_multiply(monkeypatch) -> None:
    """适配器已换算（contract_size_applied=True）时，trade_availability 与 bn_offhours_funding 不得二次乘算。"""
    now = datetime(2026, 12, 16, 11, 30, 0, tzinfo=UTC)

    async def okx_get_json(self, url: str):
        if "public/instruments" in url:
            return {"data": [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctMult": "1"}]}
        return {
            "data": [
                {
                    "bids": [["100", "1000", "0", "1"]],  # 1000 张 * 0.01 = 10 BTC = 1000 U
                    "asks": [["100.1", "1000", "0", "1"]],
                    "ts": str(int(now.timestamp() * 1000)),
                }
            ]
        }

    monkeypatch.setattr(OKXAdapter, "get_json", okx_get_json)
    okx_book = await OKXAdapter().fetch_order_book("BTCUSDT", MarketType.FUTURE, "BTC-USDT-SWAP", limit=20)
    assert okx_book is not None and okx_book.contract_size_applied is True
    assert okx_book.bids[0].size == pytest.approx(10.0)

    # 1) trade_availability._book_metrics：不二次乘 0.01（应仍为 1000 U，而非 10 U）
    _, _, bid_01, ask_01, bid_1, ask_1 = _book_metrics(okx_book, contract_size_multiplier=0.01)
    assert bid_01 == pytest.approx(1000.0)
    assert ask_01 == pytest.approx(1001.0)
    assert bid_1 == pytest.approx(1000.0)
    assert ask_1 == pytest.approx(1001.0)

    # 对比未换算旧快照（contract_size_applied=False）：仍正常乘一次 0.01
    raw_book = okx_book.model_copy(
        update={
            "bids": [OrderBookLevel(price=100.0, size=1000.0)],
            "asks": [OrderBookLevel(price=100.1, size=1000.0)],
            "contract_size_applied": False,
        }
    )
    _, _, raw_bid_01, _, _, _ = _book_metrics(raw_book, contract_size_multiplier=0.01)
    assert raw_bid_01 == pytest.approx(1000.0)

    # 2) bn_offhours_funding.normalize_book：OKX 已换算时不二次乘 0.01
    okx_leg = _mk_market(
        "okx",
        symbol="BTCUSDT",
        raw_symbol="BTC-USDT-SWAP",
        bid=100.0,
        ask=100.1,
        contract_size_multiplier=0.01,
        now=now,
    )
    norm_applied = normalize_book(okx_book, okx_leg, now, BnOffhoursFundingConfig())
    assert norm_applied.bids[0].size == pytest.approx(10.0)
    norm_raw = normalize_book(raw_book, okx_leg, now, BnOffhoursFundingConfig())
    assert norm_raw.bids[0].size == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_bug2_equilibrium_eliminates_cross_snapshot_phantom_slippage_forward_and_reverse() -> None:
    """缓存 ticker 价差 (+0.737%) 与新 depth20 (+0.12% 顶档 / +0.104% 500U VWAP) 跨快照漂移不得被误算为滑点并翻倍抬高 BE。"""
    now = datetime(2026, 12, 16, 11, 30, 0, tzinfo=UTC)
    # 缓存 ticker 显示 +0.737%（较旧），而新拉回的 depth20 顶档已回到 +0.12%（真正滑点仅 ~0.016%）
    buy_leg = _mk_market("gate", raw_symbol="POWER_USDT", bid=0.0999, ask=0.1000, funding_rate_pct=-0.05, now=now)
    sell_leg = _mk_market("bitget", raw_symbol="POWERUSDT", bid=0.10074, ask=0.10084, funding_rate_pct=0.05, now=now)
    opp = build_directional_opportunity(
        buy_leg, sell_leg, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05, safety_slippage_pct=0.05
    )
    assert opp.open_spread_pct > 0.70

    # 用真实 OrderBookDepthValidator 计算同快照 ladder（带 top_buy_ask/top_sell_bid 及反向顶档）
    buy_book = OrderBookSnapshot(
        exchange="gate",
        market_type=MarketType.FUTURE,
        symbol="POWERUSDT",
        raw_symbol="POWER_USDT",
        bids=[OrderBookLevel(price=0.09995, size=3_000.0), OrderBookLevel(price=0.09990, size=10_000.0)],
        asks=[OrderBookLevel(price=0.10000, size=3_000.0), OrderBookLevel(price=0.10002, size=10_000.0)],
        timestamp=now,
        contract_size_applied=True,
    )
    sell_book = OrderBookSnapshot(
        exchange="bitget",
        market_type=MarketType.FUTURE,
        symbol="POWERUSDT",
        raw_symbol="POWERUSDT",
        bids=[OrderBookLevel(price=0.10012, size=3_000.0), OrderBookLevel(price=0.10010, size=10_000.0)],
        asks=[OrderBookLevel(price=0.10016, size=3_000.0), OrderBookLevel(price=0.10018, size=10_000.0)],
        timestamp=now,
        contract_size_applied=True,
    )
    validator = OrderBookDepthValidator([_StaticAdapter("gate", buy_book), _StaticAdapter("bitget", sell_book)])
    ladder = await validator.evaluate_notional_ladder(
        opp, RiskSettings(orderbook_depth_band_pct=2.0, ticker_collision_symbols=[])
    )
    assert ladder.top_buy_ask == pytest.approx(0.10000)
    assert ladder.top_sell_bid == pytest.approx(0.10012)
    assert ladder.reverse_top_buy_ask == pytest.approx(0.10016)
    assert ladder.reverse_top_sell_bid == pytest.approx(0.09995)

    # _apply_funding_override 必须完整保留 4 个同快照顶档价格字段
    overridden = _apply_funding_override(ladder, 0.10)
    assert overridden.top_buy_ask == pytest.approx(0.10000)
    assert overridden.top_sell_bid == pytest.approx(0.10012)
    assert overridden.reverse_top_buy_ask == pytest.approx(0.10016)
    assert overridden.reverse_top_sell_bid == pytest.approx(0.09995)

    history = [
        RawSpreadSample(ts_ms=int((now - timedelta(minutes=15 * i)).timestamp() * 1000), open_spread_pct=0.05, close_spread_pct=0.15)
        for i in range(1, 40)
    ]
    eq = analyze_route_equilibrium(
        opp=opp,
        buy_leg=buy_leg,
        sell_leg=sell_leg,
        peer_markets=(buy_leg, sell_leg),
        raw_history=history,
        history_source="exchange_light_kline",
        ladder=overridden,
        fee_settings=FeeSettings(future_fee_pct=0.05, safety_slippage_pct=0.05),
        now=now,
        strategy_type="FUNDING_CARRY",
    )
    # 真正 500U 同快照滑点仅 ~0.016%（绝非旧代码误算的 0.633% / 翻倍 1.266%！）
    assert eq.open_slippage_pct < 0.05
    assert eq.close_slippage_pct == pytest.approx(0.05)
    assert eq.total_trade_cost_pct < 0.30
    assert eq.current_reward_pct > 0.0  # 不再因幽灵滑点虚抬 BE 报假「负期望」

    # 反手方向滑点同样仅基于同快照反向顶档，不受跨快照漂移污染
    rev = eq.reverse_evaluation
    assert rev is not None
    assert rev["reverse_open_slippage_pct"] < 0.05


def test_bug3_funding_carry_avoids_unfilled_500u_vwap_and_anchors_close_spread() -> None:
    """FUNDING_CARRY 绝不盲用未填满 500U 档 VWAP 推出负开仓，且清仓线锚定合理回归位而非 -0.50% 哑占位。"""
    now = datetime(2026, 12, 16, 11, 30, 0, tzinfo=UTC)
    buy_leg = _mk_market("gate", raw_symbol="POWER_USDT", bid=0.0999, ask=0.1000, funding_rate_pct=-0.30, now=now)
    sell_leg = _mk_market("bitget", raw_symbol="POWERUSDT", bid=0.1003, ask=0.1004, funding_rate_pct=0.05, now=now)
    opp = build_directional_opportunity(buy_leg, sell_leg, mode="FF", buy_fee_pct=0.05, sell_fee_pct=0.05)
    assert opp.open_spread_pct == pytest.approx(0.30, abs=0.01)

    # 场景 A：浅盘（200U 与 500U 档均未填满），500U 档砸穿 20 档算成 -0.23%，顶档仍为 +0.30%
    thin_ladder = NotionalLadderResult(
        ok=True,
        fetched_at_ms=int(now.timestamp() * 1000),
        price_band_pct=2.0,
        buy_depth_usdt=120.0,
        sell_depth_usdt=3000.0,
        min_depth_usdt=120.0,
        buy_book_age_ms=50,
        sell_book_age_ms=50,
        max_positive_edge_usdt=60.0,
        top_open_pct=0.30,
        tiers=(
            NotionalTierEvaluation(200.0, 120.0, 200.0, False, 0.1004, 0.1003, -0.10, 0.40, 0.10, 0.35, 0.15),
            NotionalTierEvaluation(500.0, 120.0, 500.0, False, 0.10053, 0.1003, -0.23, 0.53, 0.10, 0.35, 0.02),
        ),
    )
    baseline = BaselineStats(
        sample_count=100,
        span_minutes=1440.0,
        p10=-0.02,
        p50=0.08,
        p90=0.45,
        min_val=-0.10,
        max_val=0.80,
        current_percentile=80.0,
        delta_from_p50_pct=0.22,
        new_listing_no_baseline=False,
    )
    rec_thin = recommend_astro_params(
        opp,
        strategy_type="FUNDING_CARRY",
        card_settings=AstroCardSettings(max_trade_usdt=1000, min_notional=10, max_notional=50, leverage=3, card_variant="gc"),
        baseline=baseline,
        ladder=thin_ladder,
    )
    # 开仓线应基于顶档 +0.30% -> +0.27%（绝非 -0.26%！），清仓线锚定 24h P50 (+0.08%，绝非 -0.76%！）
    assert rec_thin.open_spread_pct == pytest.approx(0.27)
    assert rec_thin.close_spread_pct == pytest.approx(0.08)
    assert rec_thin.disable_close is True
    assert rec_thin.open_spread_pct > rec_thin.close_spread_pct
    assert any("占位" in r for r in rec_thin.rationale)

    # 场景 B：200U 档已填满 (+0.25%) 而 500U 档未填满 (-0.23%) -> 应选用已填满的 200U 档
    partial_ladder = NotionalLadderResult(
        ok=True,
        fetched_at_ms=int(now.timestamp() * 1000),
        price_band_pct=2.0,
        buy_depth_usdt=320.0,
        sell_depth_usdt=3000.0,
        min_depth_usdt=320.0,
        buy_book_age_ms=50,
        sell_book_age_ms=50,
        max_positive_edge_usdt=250.0,
        top_open_pct=0.30,
        tiers=(
            NotionalTierEvaluation(200.0, 200.0, 200.0, True, 0.10005, 0.1003, 0.25, 0.05, 0.10, 0.35, 0.50),
            NotionalTierEvaluation(500.0, 320.0, 500.0, False, 0.10053, 0.1003, -0.23, 0.53, 0.10, 0.35, 0.02),
        ),
    )
    rec_partial = recommend_astro_params(
        opp,
        strategy_type="FUNDING_CARRY",
        card_settings=AstroCardSettings(max_trade_usdt=1000, min_notional=10, max_notional=50, leverage=3, card_variant="gc"),
        baseline=baseline,
        ladder=partial_ladder,
    )
    assert rec_partial.open_spread_pct == pytest.approx(0.22)
    assert rec_partial.close_spread_pct == pytest.approx(0.08)
    assert rec_partial.disable_close is True

    # 场景 C：真实负基差 (-0.40%) -> 保留负开仓线 -0.43%，清仓线仅用最小步长 0.05% 占位 (-0.48%，而非 -0.93%)
    neg_opp = Opportunity(
        id="opp-neg",
        type=OpportunityType.FF,
        symbol="POWERUSDT",
        buy_exchange="gate",
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol="POWER_USDT",
        sell_exchange="bitget",
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol="POWERUSDT",
        open_spread_pct=-0.40,
        close_spread_pct=-0.20,
        fee_adjusted_open_pct=-0.50,
        spread_width_pct=0.20,
        buy_bid=0.1003,
        buy_ask=0.1004,
        sell_bid=0.1000,
        sell_ask=0.1001,
        buy_volume_24h_usdt=5_000_000.0,
        sell_volume_24h_usdt=5_000_000.0,
        risk_labels=[],
        last_seen_at=now,
    )
    rec_neg = recommend_astro_params(neg_opp, strategy_type="FUNDING_CARRY")
    assert rec_neg.open_spread_pct == pytest.approx(-0.43)
    assert rec_neg.close_spread_pct == pytest.approx(-0.48)
    assert rec_neg.disable_close is True
    assert rec_neg.open_spread_pct > rec_neg.close_spread_pct

    # 场景 D：极小正价差 (+0.02%) 不被 -0.03% 吃单余量压翻成负值
    tiny_pos_opp = neg_opp.model_copy(update={"open_spread_pct": 0.02, "fee_adjusted_open_pct": -0.08})
    rec_tiny = recommend_astro_params(tiny_pos_opp, strategy_type="FUNDING_CARRY")
    assert rec_tiny.open_spread_pct == pytest.approx(0.0)
    assert rec_tiny.close_spread_pct == pytest.approx(-0.05)
    assert rec_tiny.disable_close is True


@pytest.mark.asyncio
async def test_redteam_p1_1_cross_multiplier_orderbook_price_normalization_and_no_double_scale() -> None:
    """L2 红队 P1-1：1000PEPE vs PEPE 跨倍率盘口自动按 buy/sell_price_multiplier 归一且不二次缩放。"""
    now = datetime(2026, 12, 16, 11, 30, 0, tzinfo=UTC)
    # 买腿 1000PEPEUSDT (1000币报 0.01000, price_multiplier=0.001 -> 单币 0.00001000)
    # 卖腿 PEPEUSDT (1币报 0.00001010, price_multiplier=1.0 -> 价差 +1.0%)
    buy_snap = _mk_market(
        "binance", symbol="PEPEUSDT", raw_symbol="1000PEPEUSDT", bid=0.00000999, ask=0.00001000, now=now
    ).model_copy(update={"symbol_alias_price_multiplier": 0.001})
    sell_snap = _mk_market(
        "okx", symbol="PEPEUSDT", raw_symbol="PEPE-USDT-SWAP", bid=0.00001010, ask=0.00001011, now=now
    )
    opp = build_directional_opportunity(buy_snap, sell_snap, mode="FF")
    assert opp.buy_price_multiplier == pytest.approx(0.001)
    assert opp.sell_price_multiplier == pytest.approx(1.0)

    # 适配器返回原始公开量纲：买腿 1000PEPE 卖一 0.01000 x 100,000 (=1,000U)；卖腿 PEPE 买一 0.00001010 x 100,000,000 (=1,010U)
    raw_buy_book = OrderBookSnapshot(
        exchange="binance",
        market_type=MarketType.FUTURE,
        symbol="PEPEUSDT",
        raw_symbol="1000PEPEUSDT",
        bids=[OrderBookLevel(price=0.00999, size=100_000.0)],
        asks=[OrderBookLevel(price=0.01000, size=100_000.0)],
        timestamp=now,
        contract_size_applied=True,
        price_multiplier_applied=False,
    )
    raw_sell_book = OrderBookSnapshot(
        exchange="okx",
        market_type=MarketType.FUTURE,
        symbol="PEPEUSDT",
        raw_symbol="PEPE-USDT-SWAP",
        bids=[OrderBookLevel(price=0.00001010, size=100_000_000.0)],
        asks=[OrderBookLevel(price=0.00001011, size=100_000_000.0)],
        timestamp=now,
        contract_size_applied=True,
        price_multiplier_applied=False,
    )
    validator = OrderBookDepthValidator([_StaticAdapter("binance", raw_buy_book), _StaticAdapter("okx", raw_sell_book)])
    ladder = await validator.evaluate_notional_ladder(
        opp, RiskSettings(orderbook_depth_band_pct=2.0, ticker_collision_symbols=[])
    )
    assert ladder.ok is True
    assert ladder.buy_depth_usdt == pytest.approx(1000.0)
    assert ladder.sell_depth_usdt == pytest.approx(1010.0)
    assert ladder.top_buy_ask == pytest.approx(0.00001000)
    assert ladder.top_sell_bid == pytest.approx(0.00001010)
    assert ladder.top_open_pct == pytest.approx(1.0, abs=0.01)

    # 已归一过的盘口（如 market_validation_review.py 传入 price_multiplier_applied=True）绝不二次缩放
    pre_norm_buy_book = OrderBookSnapshot(
        exchange="binance",
        market_type=MarketType.FUTURE,
        symbol="PEPEUSDT",
        raw_symbol="1000PEPEUSDT",
        bids=[OrderBookLevel(price=0.00000999, size=100_000_000.0)],
        asks=[OrderBookLevel(price=0.00001000, size=100_000_000.0)],
        timestamp=now,
        contract_size_applied=True,
        price_multiplier_applied=True,
    )
    validator2 = OrderBookDepthValidator([_StaticAdapter("binance", pre_norm_buy_book), _StaticAdapter("okx", raw_sell_book)])
    val_res = await validator2.validate(
        opp,
        RiskSettings(
            signal_validation_notional_usdt=500.0,
            min_top_of_book_depth_usdt=500.0,
            orderbook_depth_safety_multiple=1.5,
            orderbook_depth_band_pct=2.0,
            min_effective_open_pct=-1.0,
            ticker_collision_symbols=[],
        ),
    )
    assert val_res.passed is True
    assert val_res.executable_open_pct == pytest.approx(1.0, abs=0.01)


def test_redteam_p1_2_and_p2_1_unfilled_tier_slippage_floor_and_preset_minimal_placeholder() -> None:
    """L2 红队 P1-2 & P2-1：浅盘断档未填满 500U 时滑点不低于 safety_slippage_pct；负开仓预设用 0.05% 最小步长占位。"""
    from app.services.triage_equilibrium import (
        _build_safe_preset,
        _same_snapshot_open_slippage,
        _same_snapshot_reverse_slippage,
    )

    unfilled_tier = NotionalTierEvaluation(
        notional_usdt=500.0,
        buy_filled_usdt=50.0,
        sell_filled_usdt=50.0,
        fully_filled=False,
        buy_vwap=0.1000,
        sell_vwap=0.1003,
        executable_open_pct=0.30,
        slippage_loss_pct=0.0,
        cost_pct=0.10,
        funding_edge_pct=0.0,
        net_edge_pct=0.20,
    )
    thin_ladder = NotionalLadderResult(
        ok=True,
        fetched_at_ms=1_700_000_000_000,
        price_band_pct=2.0,
        buy_depth_usdt=50.0,
        sell_depth_usdt=50.0,
        min_depth_usdt=50.0,
        buy_book_age_ms=10,
        sell_book_age_ms=10,
        max_positive_edge_usdt=50.0,
        tiers=(unfilled_tier,),
        top_open_pct=0.30,
        top_buy_ask=0.1000,
        top_sell_bid=0.1003,
        reverse_ref_notional_usdt=500.0,
        reverse_buy_vwap=0.1004,
        reverse_sell_vwap=0.0999,
        reverse_fully_filled=False,
        reverse_min_depth_usdt=50.0,
        reverse_top_buy_ask=0.1004,
        reverse_top_sell_bid=0.0999,
    )
    # 虽部分成交价恰好等于顶档（算得 0%），但因未填满，正反向滑点均不得低于 safety_slippage_pct=0.05%
    assert _same_snapshot_open_slippage(thin_ladder, unfilled_tier, fallback_slip_pct=0.05) == pytest.approx(0.05)
    assert _same_snapshot_reverse_slippage(thin_ladder, fallback_slip_pct=0.05) == pytest.approx(0.05)

    # P2-1：_build_safe_preset 负开仓分支与推荐器统一，仅在 close >= open 时按 0.05% 最小步长占位（而非 -0.50%）
    preset = _build_safe_preset(
        key="BALANCED",
        label="平衡推荐 (2.0x)",
        target_rr=2.0,
        open_pct=-0.20,
        close_pct=0.05,
        breakeven_open_pct=-0.50,
        cross_settlement_breakeven_pct=-0.30,
        reward_pct=0.30,
        risk_pct=0.15,
        allow_one_click=True,
        strategy_type="FUNDING_CARRY",
    )
    assert preset.disable_close is True
    assert preset.close_spread_pct == pytest.approx(-0.25)


@pytest.mark.asyncio
async def test_redteam_p2_2_gate_zero_multiplier_guard_and_cached_fallback_on_metadata_outage(
    monkeypatch,
) -> None:
    """L2 红队 P2-2：Gate quanto_multiplier='0' 不抛 ValidationError，且批量元数据偶发失败时保留上次缓存面值。"""
    phase = {"round": 1}

    async def gate_get_json(self, url: str):
        if "/futures/usdt/contracts" in url:
            if phase["round"] == 1:
                return [
                    {"name": "POWER_USDT", "quanto_multiplier": "10", "funding_interval": 14400},
                    {"name": "ZERO_USDT", "quanto_multiplier": "0", "funding_interval": 14400},
                ]
            raise RuntimeError("transient contracts outage")
        return [
            {"contract": "POWER_USDT", "highest_bid": "0.10", "lowest_ask": "0.101", "volume_24h_quote": "1000000"},
            {"contract": "ZERO_USDT", "highest_bid": "1.0", "lowest_ask": "1.01", "volume_24h_quote": "1000000"},
        ]

    monkeypatch.setattr(GateAdapter, "get_json", gate_get_json)
    gate = GateAdapter(batch_quotes_executable=True)
    r1 = await gate.fetch_future_tickers()
    by_raw1 = {s.raw_symbol: s for s in r1}
    assert by_raw1["POWER_USDT"].contract_size_multiplier == pytest.approx(10.0)
    assert by_raw1["ZERO_USDT"].contract_size_multiplier is None  # '0' 已过滤为 None，不抛 ValidationError

    # 第 2 轮批量合约元数据抖动失败 -> POWER_USDT 仍回退缓存 10.0，身份稳定不突变
    phase["round"] = 2
    r2 = await gate.fetch_future_tickers()
    by_raw2 = {s.raw_symbol: s for s in r2}
    assert by_raw2["POWER_USDT"].contract_size_multiplier == pytest.approx(10.0)

    # OKX 同样在批量 instruments 抖动失败时回退上次缓存面值
    okx_phase = {"round": 1}

    async def okx_get_json(self, url: str):
        if "market/tickers" in url:
            return {"data": [{"instId": "BTC-USDT-SWAP", "bidPx": "100", "askPx": "101", "volCcyQuote24h": "5000000"}]}
        if "public/funding-rate" in url:
            return {"data": []}
        if okx_phase["round"] == 1:
            return {"data": [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctMult": "1"}]}
        raise RuntimeError("transient okx instruments outage")

    monkeypatch.setattr(OKXAdapter, "get_json", okx_get_json)
    okx = OKXAdapter()
    o1 = await okx.fetch_future_tickers()
    assert o1[0].contract_size_multiplier == pytest.approx(0.01)
    okx_phase["round"] = 2
    o2 = await okx.fetch_future_tickers()
    assert o2[0].contract_size_multiplier == pytest.approx(0.01)


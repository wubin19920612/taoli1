"""半自动套利首轮实盘优化（L2）专项回归测试：
覆盖 P0 资费崩溃与线程化、24h 基线防 LRU 抖动、30s 跨所锚定、禁所与同币最优去重折叠、
reconcile 索引防漏巡检、Astro 金额语义与负基差自适应推荐、以及取消安全的 card_id 持久化与回执。
"""
from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api import routes_astro
from app.core.config import Settings
from app.core.security import require_dashboard_password
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.models.funding_arbitrage import FundingArbitrageSettings
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import AstroCardSettings, BigSpreadMute, RiskSettings
from app.services.astro_alerts import AstroAlertService
from app.services.astro_card_attempts import AstroCardAttemptRepository
from app.services.astro_drafts import AstroDraftStore, build_authoritative_paused_pair
from app.services.event_intel_context import EventIntelContextReader
from app.services.fake_opportunity import market_key
from app.services.orderbook_validator import (
    NotionalLadderResult,
    NotionalTierEvaluation,
    OrderBookDepthValidator,
)
from app.services.semi_param_recommender import recommend_astro_params
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    baseline_route_key,
    build_venue_anchor,
    signal_key_for_route,
)


def _mk_market(
    exchange: str,
    symbol: str,
    *,
    bid: float,
    ask: float,
    now: datetime,
    market_type: MarketType = MarketType.FUTURE,
    volume_24h_usdt: float = 2_000_000.0,
    funding_rate_pct: float | None = 0.01,
    funding_next_rate_pct: float | None = 0.01,
    funding_interval_hours: int | None = 8,
    funding_next_time: datetime | None = None,
    upstream_timestamp: datetime | None = None,
    raw_symbol: str | None = None,
    dex: str | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        exchange=exchange,
        symbol=symbol,
        base=symbol.removesuffix("USDT").removesuffix("USDC").removesuffix("USD") or symbol,
        market_type=market_type,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
        bid=bid,
        ask=ask,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_next_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=funding_next_time,
        timestamp=now,
        upstream_timestamp=upstream_timestamp or now,
        quote_kind="book",
    )


def _mk_opp(
    symbol: str,
    buy_ex: str,
    sell_ex: str,
    *,
    open_pct: float,
    now: datetime,
    vol: float = 2_000_000.0,
    funding_buy: float = 0.0,
    funding_sell: float = 0.0,
    buy_raw: str | None = None,
    sell_raw: str | None = None,
    buy_dex: str | None = None,
    sell_dex: str | None = None,
) -> Opportunity:
    buy_ask = 100.0
    sell_bid = 100.0 * (1.0 + open_pct / 100.0)
    return Opportunity(
        id=f"opp-{symbol}-{buy_ex}-{sell_ex}",
        type=OpportunityType.FF,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol=buy_raw or symbol,
        buy_dex=buy_dex,
        sell_exchange=sell_ex,
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol=sell_raw or symbol,
        sell_dex=sell_dex,
        open_spread_pct=open_pct,
        close_spread_pct=0.05,
        fee_adjusted_open_pct=open_pct - 0.15,
        spread_width_pct=open_pct - 0.05,
        buy_bid=buy_ask - 0.01,
        buy_ask=buy_ask,
        sell_bid=sell_bid,
        sell_ask=sell_bid + 0.01,
        buy_volume_24h_usdt=vol,
        sell_volume_24h_usdt=vol,
        funding_rate_buy_pct=funding_buy,
        funding_rate_sell_pct=funding_sell,
        funding_next_rate_buy_pct=funding_buy,
        funding_next_rate_sell_pct=funding_sell,
        buy_funding_interval_hours=8,
        sell_funding_interval_hours=8,
        risk_labels=[],
        last_seen_at=now,
    )


class _StubBookAdapter:
    def __init__(self, name: str, books: dict[str, OrderBookSnapshot]) -> None:
        self.name = name
        self._books = books

    async def fetch_order_book(self, symbol: str, market_type: MarketType, raw_symbol: str, limit: int = 20):
        return self._books.get(raw_symbol) or self._books.get(symbol)


@pytest.mark.asyncio
async def test_funding_evaluation_no_validation_error_excludes_aster_and_dedupes() -> None:
    """P0 修复验证：evaluate_funding_opportunities 不再因缺必填字段崩溃，过滤 aster 并做同币最优去重折叠。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
        )
        now = datetime(2026, 12, 16, 7, 15, tzinfo=UTC)
        next_settle = now + timedelta(minutes=45)
        markets = [
            # 买多负费率（收息），卖空正费率（收息），两条合法路线 + 一条 aster 排除路线
            _mk_market(
                "binance", "SOLUSDT", bid=100.0, ask=100.01, now=now,
                volume_24h_usdt=10_000_000, funding_rate_pct=-0.30, funding_next_rate_pct=-0.30,
                funding_next_time=next_settle,
            ),
            _mk_market(
                "bybit", "SOLUSDT", bid=100.30, ask=100.32, now=now,
                volume_24h_usdt=8_000_000, funding_rate_pct=0.25, funding_next_rate_pct=0.25,
                funding_next_time=next_settle,
            ),
            _mk_market(
                "okx", "SOLUSDT", bid=100.15, ask=100.16, now=now,
                volume_24h_usdt=6_000_000, funding_rate_pct=0.15, funding_next_rate_pct=0.15,
                funding_next_time=next_settle,
            ),
            _mk_market(
                "aster", "SOLUSDT", bid=101.0, ask=101.02, now=now,
                volume_24h_usdt=6_000_000, funding_rate_pct=1.20, funding_next_rate_pct=1.20,
                funding_next_time=next_settle,
            ),
        ]
        f_settings = FundingArbitrageSettings(min_volume_24h_usdt=100_000)
        res = await engine.evaluate_funding_opportunities(
            markets, RiskSettings(), funding_settings=f_settings, now=now
        )
        assert len(res) == 1
        win = res[0]
        assert win.symbol == "SOLUSDT"
        assert "aster" not in {win.route["buy_exchange"], win.route["sell_exchange"]}
        assert win.route["buy_exchange"] == "binance" and win.route["sell_exchange"] == "bybit"
        assert len(win.metrics.get("alt_routes", [])) >= 1
        alt0 = win.metrics["alt_routes"][0]
        assert "buy_raw_symbol" in alt0 and "sell_raw_symbol" in alt0
        assert "buy_hl_dex" in alt0 and "sell_hl_dex" in alt0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_baseline_prevents_lru_thrashing_and_fixes_stale_span() -> None:
    """P0 修复验证：前置 vol 过滤杜绝低量路由挤爆基线，且 48h 断流恢复不虚抬 span_minutes。"""
    now = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    now_s = int(now.timestamp())
    rb = RollingSpreadBaseline(max_routes=64)
    core_k = baseline_route_key("FF", "EVAAUSDT", "bitget", "future", "binance", "future")
    # 预先写入 24h 基线（span > 30m）
    for i in range(6):
        rb.observe(core_k, 0.85, now_s - (6 - i) * 900)

    engine = SemiSignalEngine(baseline=rb, event_intel=EventIntelContextReader(""))
    # 灌入 200 条低于 50k 的低量路由与 aster 路由
    noisy_opps = [
        _mk_opp(f"JUNK{i}USDT", "binance", "bybit", open_pct=0.2, now=now, vol=5_000.0)
        for i in range(150)
    ] + [
        _mk_opp(f"AST{i}USDT", "bitget", "aster", open_pct=1.2, now=now, vol=2_000_000.0)
        for i in range(50)
    ]
    engine.observe_baseline(noisy_opps, RiskSettings(), now=now)
    # 核心路由绝不能被挤出缓存
    st = rb.stats(core_k, current_spread_pct=1.0, now_s=now_s)
    assert st.new_listing_no_baseline is False
    assert st.sample_count == 6
    assert st.p50 == pytest.approx(0.85, abs=0.02)

    # 断流 48h 后恢复首拍：必须重置为 new_listing_no_baseline=True（不可沿用旧 first_ts 虚抬 span_minutes）
    gap_k = baseline_route_key("FF", "GAPUSDT", "binance", "future", "bybit", "future")
    rb.observe(gap_k, 0.5, now_s - 48 * 3600)
    rb.observe(gap_k, 0.6, now_s)
    gap_st = rb.stats(gap_k, current_spread_pct=0.6, now_s=now_s)
    assert gap_st.sample_count == 1
    assert gap_st.new_listing_no_baseline is True
    assert gap_st.span_minutes < 30.0


def test_venue_anchor_30s_local_freshness_and_frozen_exclusion() -> None:
    """P1 修复验证：18s 上游时间戳但本地新鲜的报价仍有效，超过 90s 或冻结腿被排除。"""
    now = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    m_bn = _mk_market("binance", "EVAAUSDT", bid=100.0, ask=100.1, now=now, upstream_timestamp=now - timedelta(seconds=18))
    m_bg = _mk_market("bitget", "EVAAUSDT", bid=98.8, ask=98.9, now=now, upstream_timestamp=now - timedelta(seconds=17))
    m_ok = _mk_market("okx", "EVAAUSDT", bid=100.0, ask=100.1, now=now, upstream_timestamp=now - timedelta(seconds=20))
    m_stale_src = _mk_market("bybit", "EVAAUSDT", bid=120.0, ask=120.1, now=now, upstream_timestamp=now - timedelta(seconds=120))
    m_frozen = _mk_market("gate", "EVAAUSDT", bid=80.0, ask=80.1, now=now)

    rep = build_venue_anchor(
        [m_bn, m_bg, m_ok, m_stale_src, m_frozen],
        symbol="EVAAUSDT",
        buy_exchange="bitget",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="binance",
        sell_market_type=MarketType.FUTURE,
        now=now,
        max_age_seconds=30.0,
        frozen_market_keys=frozenset({market_key(m_frozen)}),
    )
    assert rep.healthy_venue_count == 3
    assert rep.outlier_leg == "buy"
    exchanges = {row["exchange"] for row in rep.ladder}
    assert exchanges == {"binance", "bitget", "okx"}


@pytest.mark.asyncio
async def test_spread_dedupe_conservative_net_edge_hysteresis_and_dismiss_order() -> None:
    """验证禁所、保守净边际防顺风资费虚增、同币深盘胜出折叠 alt_routes、防抖与先撤旧再推新顺序。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
        # 构造 3 个所深度：bitget->binance (深盘 6000U), bitget->bybit (浅盘 1000U), bitget->okx (价差仅 0.05% 靠顺风资费 +2% 企图虚增)
        books_bg = {"SOLUSDT": OrderBookSnapshot(exchange="bitget", symbol="SOLUSDT", raw_symbol="SOLUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=99.9, size=100)], asks=[OrderBookLevel(price=100.0, size=100)], timestamp=now)}
        books_bn = {"SOLUSDT": OrderBookSnapshot(exchange="binance", symbol="SOLUSDT", raw_symbol="SOLUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=101.2, size=80)], asks=[OrderBookLevel(price=101.3, size=80)], timestamp=now)}
        books_bb = {"SOLUSDT": OrderBookSnapshot(exchange="bybit", symbol="SOLUSDT", raw_symbol="SOLUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=101.1, size=12)], asks=[OrderBookLevel(price=101.2, size=12)], timestamp=now)}
        books_ok = {"SOLUSDT": OrderBookSnapshot(exchange="okx", symbol="SOLUSDT", raw_symbol="SOLUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=100.2, size=50)], asks=[OrderBookLevel(price=100.3, size=50)], timestamp=now)}
        validator = OrderBookDepthValidator([
            _StubBookAdapter("bitget", books_bg),
            _StubBookAdapter("binance", books_bn),
            _StubBookAdapter("bybit", books_bb),
            _StubBookAdapter("okx", books_ok),
        ])
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,
            repo=repo,
            thresholds=SemiSignalThresholds(
                min_volume_24h_usdt=500_000,
                new_listing_min_volume_24h_usdt=1_000_000,
                max_depth_checks_per_symbol=3,
            ),
        )
        markets = [
            _mk_market("bitget", "SOLUSDT", bid=99.9, ask=100.0, now=now),
            _mk_market("binance", "SOLUSDT", bid=101.2, ask=101.3, now=now),
            _mk_market("bybit", "SOLUSDT", bid=101.1, ask=101.2, now=now),
            _mk_market("okx", "SOLUSDT", bid=100.2, ask=100.3, now=now),
            _mk_market("aster", "SOLUSDT", bid=103.0, ask=103.1, now=now),
        ]
        # 1) bitget->aster 被默认排除；bitget->okx 靠顺风资费被保守净边际拦下；binance 胜过 bybit 且 bybit 折入 alt_routes
        opps = [
            _mk_opp("SOLUSDT", "bitget", "aster", open_pct=3.0, now=now, vol=5_000_000),
            _mk_opp("SOLUSDT", "bitget", "okx", open_pct=1.05, now=now, vol=5_000_000, funding_sell=2.5),
            _mk_opp("SOLUSDT", "bitget", "bybit", open_pct=1.1, now=now, vol=1_200_000),
            _mk_opp("SOLUSDT", "bitget", "binance", open_pct=1.2, now=now, vol=6_000_000),
        ]
        winners = await engine.evaluate_spread_opportunities(opps, markets, RiskSettings(), now=now)
        assert len(winners) == 1
        win = winners[0]
        assert win.route["sell_exchange"] == "binance"
        assert win.metrics["conservative_net_edge_pct"] == pytest.approx(win.metrics["spread_net_edge_pct"], abs=1e-4)
        assert len(win.metrics.get("alt_routes", [])) == 1
        assert win.metrics["alt_routes"][0]["sell_exchange"] == "bybit"
        # okx 虽带 +2.5% 顺风资费，但纯价差 0.05% < 0.20%，应降级至 WATCH 而非 ACTIONABLE
        assert any(w["route"]["sell_exchange"] == "okx" for w in engine.watch_queue)

        # 2) 验证 < 5 分防抖：bybit 略微反超 binance (<5分)，仍保留现存活跃路线 binance 并将 bybit 刷新进 alt_routes
        await repo.record_delivery_outcome(win.signal_id, expected_state="pending_push", ok=True, retryable=False, now_ms=int(now.timestamp() * 1000))
        books_bb["SOLUSDT"] = OrderBookSnapshot(exchange="bybit", symbol="SOLUSDT", raw_symbol="SOLUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=101.28, size=80)], asks=[OrderBookLevel(price=101.35, size=80)], timestamp=now + timedelta(seconds=5))
        validator._ladder_cache.clear()
        opps_slight = [
            _mk_opp("SOLUSDT", "bitget", "bybit", open_pct=1.28, now=now + timedelta(seconds=5), vol=6_000_000),
            _mk_opp("SOLUSDT", "bitget", "binance", open_pct=1.2, now=now + timedelta(seconds=5), vol=6_000_000),
        ]
        w2 = await engine.evaluate_spread_opportunities(opps_slight, markets, RiskSettings(), now=now + timedelta(seconds=5))
        assert len(w2) == 1 and w2[0].route["sell_exchange"] == "binance"
        assert w2[0].metrics["alt_routes"][0]["sell_exchange"] == "bybit"

        # 3) 验证 >= 5 分切换撤旧 + list_pending_deliveries 永远把 pending_dismiss 排在 pending_push 之前
        books_bb["SOLUSDT"] = OrderBookSnapshot(exchange="bybit", symbol="SOLUSDT", raw_symbol="SOLUSDT", market_type=MarketType.FUTURE, bids=[OrderBookLevel(price=102.2, size=80)], asks=[OrderBookLevel(price=102.3, size=80)], timestamp=now + timedelta(seconds=10))
        validator._ladder_cache.clear()
        opps_big = [
            _mk_opp("SOLUSDT", "bitget", "bybit", open_pct=2.2, now=now + timedelta(seconds=10), vol=6_000_000),
            _mk_opp("SOLUSDT", "bitget", "binance", open_pct=1.2, now=now + timedelta(seconds=10), vol=6_000_000),
        ]
        w3 = await engine.evaluate_spread_opportunities(opps_big, markets, RiskSettings(), now=now + timedelta(seconds=10))
        assert len(w3) == 1 and w3[0].route["sell_exchange"] == "bybit"
        pending = await repo.list_pending_deliveries(now_ms=int((now + timedelta(seconds=12)).timestamp() * 1000), limit=10)
        assert [p["delivery_state"] for p in pending[:2]] == ["pending_dismiss", "pending_push"]
        assert pending[0]["route"]["sell_exchange"] == "binance"
        assert pending[1]["route"]["sell_exchange"] == "bybit"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_reconcile_status_active_not_starved_and_reactivate_resets_created_at() -> None:
    """P1 修复验证：120 条高分过期历史记录绝不挤掉低分 ACTIVE 信号巡检，且重激活重置 created_at_ms。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now_dt = datetime.now(UTC)
        base_ms = int((now_dt - timedelta(seconds=70)).timestamp() * 1000)
        # 写入 120 条 95 分的已过期历史信号
        for i in range(120):
            c = SemiAutoSignalCandidate(
                signal_id=f"hist-{i}",
                signal_key=f"semi:spread_reversion:OLD{i}USDT:FF:binance:future:main:bybit:future:main",
                strategy_type="SPREAD_REVERSION",
                tier="ACTIONABLE",
                symbol=f"OLD{i}USDT",
                pair_type="FF",
                route={"symbol": f"OLD{i}USDT", "pair_type": "FF", "buy_exchange": "binance", "buy_market_type": "future", "sell_exchange": "bybit", "sell_market_type": "future"},
                metrics={"open_spread_pct": 2.0, "net_edge_pct": 1.5},
                red_flags=(),
                score=95.0,
                expires_at_ms=base_ms + 60_000,
                created_at_ms=base_ms,
            )
            await repo.upsert_actionable(c, now_ms=base_ms)
            await repo.mark_pending_dismiss(c.signal_id, status="EXPIRED", reason="历史过期", now_ms=base_ms + 61_000)

        # 写入 1 条 40 分的活跃信号（处于静音路线）
        low_cand = SemiAutoSignalCandidate(
            signal_id="active-low",
            signal_key="semi:spread_reversion:SOLUSDT:FF:bitget:future:main:binance:future:main",
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="SOLUSDT",
            pair_type="FF",
            route={"symbol": "SOLUSDT", "pair_type": "FF", "buy_exchange": "bitget", "buy_market_type": "future", "sell_exchange": "binance", "sell_market_type": "future"},
            metrics={"open_spread_pct": 1.0, "net_edge_pct": 0.5},
            red_flags=(),
            score=40.0,
            expires_at_ms=base_ms + 300_000,
            created_at_ms=base_ms + 10_000,
        )
        await repo.upsert_actionable(low_cand, now_ms=base_ms + 10_000)

        engine = SemiSignalEngine(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(""), repo=repo)
        risk = RiskSettings(
            big_spread_alert_mutes=[
                BigSpreadMute(symbol="SOLUSDT", buy_exchange="bitget", sell_exchange="binance", until=now_dt + timedelta(hours=2))
            ]
        )
        live_sol_opp = _mk_opp("SOLUSDT", "bitget", "binance", open_pct=1.0, now=now_dt)
        dismissed = await engine.reconcile_active_signals([live_sol_opp], risk_settings=risk, now=now_dt)
        assert dismissed == 1
        row = await repo.get("active-low")
        assert row is not None and row["status"] == "DISMISSED"

        # 20 分钟后重激活同一 signal_key，created_at_ms 必须刷新为新时刻
        reactivate_ms = base_ms + 1_200_000
        re_cand = SemiAutoSignalCandidate(
            signal_id="ignored-id",
            signal_key=low_cand.signal_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="SOLUSDT",
            pair_type="FF",
            route=low_cand.route,
            metrics={"open_spread_pct": 1.2, "net_edge_pct": 0.7},
            red_flags=(),
            score=65.0,
            expires_at_ms=reactivate_ms + 180_000,
            created_at_ms=reactivate_ms,
        )
        updated = await repo.upsert_actionable(re_cand, now_ms=reactivate_ms)
        assert updated["created_at_ms"] == reactivate_ms
        assert updated["expires_at_ms"] - updated["created_at_ms"] == 180_000
    finally:
        await db.close()


def test_param_recommender_semantics_adaptive_caps_and_negative_basis_funding() -> None:
    """验证金额语义纠偏、保守自适应封顶、变体跟随全局、归一化 global_defaults 与负基差深度锚。"""
    now = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    opp = _mk_opp("SOLUSDT", "bitget", "binance", open_pct=1.2, now=now)
    # 模拟首尔现网全局配置：3000U / 20~30U / 5x / gc
    prod_settings = AstroCardSettings(
        max_trade_usdt=3000.0,
        min_notional=20.0,
        max_notional=30.0,
        leverage=5,
        card_variant="gc",
    )
    deep_ladder = NotionalLadderResult(
        ok=True,
        fetched_at_ms=int(now.timestamp() * 1000),
        price_band_pct=0.2,
        buy_depth_usdt=4000.0,
        sell_depth_usdt=3500.0,
        min_depth_usdt=3500.0,
        buy_book_age_ms=100,
        sell_book_age_ms=100,
        max_positive_edge_usdt=650.0,
        tiers=(
            NotionalTierEvaluation(500.0, 500.0, 500.0, True, 100.0, 101.1, 1.1, 0.1, 0.15, 0.0, 0.95, 0.95),
        ),
    )
    rec = recommend_astro_params(opp, card_settings=prod_settings, ladder=deep_ladder)
    assert rec.card_variant == "gc"  # 跟随全局 gc 偏好
    assert rec.leverage == 2  # Huice v2.3 m06 Layer-1 P0: 从 5x 保守收紧至 2x 双级上限
    assert rec.max_trade_usdt == 650.0  # 受盘口容量 650U 与 1000U 软顶约束
    assert rec.min_notional == 20.0 and rec.max_notional == 30.0
    assert rec.min_notional <= rec.max_notional <= rec.max_trade_usdt
    assert rec.global_defaults["max_trade_usdt"] == 3000.0
    assert rec.global_defaults["leverage"] == 5
    assert rec.global_defaults["card_variant"] == "gc"

    # 负基差 FUNDING_CARRY 下 max_positive_edge_usdt == 0 但 min_depth_usdt=4000，不得误报盘口未就绪
    neg_opp = _mk_opp("SOLUSDT", "bitget", "binance", open_pct=-0.25, now=now)
    neg_ladder = NotionalLadderResult(
        ok=True,
        fetched_at_ms=int(now.timestamp() * 1000),
        price_band_pct=0.2,
        buy_depth_usdt=5000.0,
        sell_depth_usdt=4000.0,
        min_depth_usdt=4000.0,
        buy_book_age_ms=100,
        sell_book_age_ms=100,
        max_positive_edge_usdt=0.0,
        tiers=(
            NotionalTierEvaluation(500.0, 500.0, 500.0, True, 100.0, 99.75, -0.25, 0.0, 0.15, 0.60, 0.20, -0.40),
        ),
    )
    rec_carry = recommend_astro_params(
        neg_opp, strategy_type="FUNDING_CARRY", card_settings=prod_settings, ladder=neg_ladder
    )
    assert rec_carry.disable_close is True
    assert rec_carry.max_trade_usdt == 1000.0  # min(3000, 1000, floor(4000*0.5))
    assert not any("未就绪" in w for w in rec_carry.warnings)

    # 脏全局配置（both + min_notional=0 + max_trade < max_notional）必须自动归一化防 422
    dirty_settings = AstroCardSettings(
        max_trade_usdt=10.0, min_notional=0.0, max_notional=50.0, leverage=1, card_variant="both"
    )
    rec_dirty = recommend_astro_params(opp, card_settings=dirty_settings, ladder=deep_ladder)
    assert rec_dirty.min_notional > 0
    assert rec_dirty.min_notional <= rec_dirty.max_notional <= rec_dirty.max_trade_usdt
    assert rec_dirty.global_defaults["card_variant"] in ("non_gc", "gc")
    assert rec_dirty.global_defaults["min_notional"] > 0
    assert rec_dirty.global_defaults["max_notional"] <= rec_dirty.global_defaults["max_trade_usdt"]

    # build_authoritative_paused_pair 硬拦截 单笔最大额 > 总仓位上限
    pair_bad, errs = build_authoritative_paused_pair(
        pair_type="FR", pair_name="SOL-SOL", buy_exchange="bitget", sell_exchange="binance",
        card_variant="gc", open_spread_pct=1.0, close_spread_pct=0.1,
        max_trade_usdt=20, min_notional=10, max_notional=50, leverage=2,
    )
    assert pair_bad is None
    assert any("单笔最大额不能大于总仓位上限" in e for e in errs)


@pytest.mark.asyncio
async def test_create_paused_persists_card_id_and_is_cancel_safe() -> None:
    """P0-1 / P1-1 验证：CREATE_PAUSED 提取并持久化 card_id，幂等重入带分区提示，且后查中断不污染 confirmed 状态。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        token = "c" * 64
        totp = base64.b32encode(b"12345678901234567890").decode()
        app = FastAPI()
        app.state.db = db
        app.state.settings = Settings(
            environment="test",
            dashboard_password="pw",
            dashboard_totp_secret=totp,
            dashboard_api_token=token,
            astro_draft_hmac_secret="hmac-k",
            astro_dry_run_only=False,
            astro_manual_card_create=True,
        )

        class _ClientWithPostLookup:
            def __init__(self, cancel_post_list: bool = False) -> None:
                self.cards: list[dict[str, Any]] = []
                self.cancel_post_list = cancel_post_list
                self.list_calls = 0

            async def list_pairs(self):
                self.list_calls += 1
                if self.cancel_post_list and self.list_calls >= 3:
                    raise asyncio.CancelledError("client disconnected during post-lookup")
                return [dict(c) for c in self.cards]

            async def add_pair(self, pair: dict[str, Any]):
                created = dict(pair)
                created["id"] = "GRoy9NFovQ"
                self.cards.append(created)
                return None  # 模拟 SDK add_pair 不直接返回 id，靠后查提取

        # 场景 A：正常创建 -> 回查拿到 GRoy9NFovQ -> 写入 SQLite expected_card_id -> 内存淘汰后幂等重入仍返回完整 card_id 与分区提示
        fake = _ClientWithPostLookup()
        app.state.astro_client = fake
        app.state.astro_alert_service = AstroAlertService(fake, app.state.settings)  # type: ignore[arg-type]
        app.state.astro_alert_service.attempts = AstroCardAttemptRepository(db)
        app.state.astro_draft_store = AstroDraftStore(db=db)
        app.include_router(routes_astro.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])

        client = TestClient(app)
        hdr = {"x-api-token": token}
        prev = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "SOLUSDT", "pair_type": "FR", "pair_name": "SOL-SOL",
                "buy_exchange": "bitget", "sell_exchange": "binance", "card_variant": "gc",
                "open_spread_pct": 1.2, "close_spread_pct": 0.2,
                "max_trade_usdt": 500, "min_notional": 20, "max_notional": 30, "leverage": 3,
            },
        )
        assert prev.status_code == 200, prev.text
        draft_id = prev.json()["draft_id"]

        cfm = client.post(
            f"/api/astro/drafts/{draft_id}/confirm",
            headers=hdr,
            json={"confirm_pair_name": "SOL-SOL", "expected_action": "CREATE_PAUSED", "dry_run": False},
        )
        assert cfm.status_code == 200, cfm.text
        body = cfm.json()
        assert body["card_id"] == "GRoy9NFovQ"
        assert body["pair_type"] == "FR"
        assert body["buy_ex"] == "bitget" and body["sell_ex"] == "gc-binance"
        assert "FR" in body["astro_section_hint"]
        assert "GRoy9NFovQ" in body["message"]

        # 清空内存缓存，模拟重启从 SQLite 回读 -> 幂等重入仍保留 expected_card_id
        app.state.astro_draft_store._items.clear()
        cfm2 = client.post(
            f"/api/astro/drafts/{draft_id}/confirm",
            headers=hdr,
            json={"confirm_pair_name": "SOL-SOL", "expected_action": "CREATE_PAUSED", "dry_run": False},
        )
        assert cfm2.status_code == 200
        body2 = cfm2.json()
        assert body2["already_confirmed"] is True
        assert body2["card_id"] == "GRoy9NFovQ"
        assert body2["pair_type"] == "FR"

        # 场景 B：add_pair 成功后在后查 list_pairs 中被 CancelledError 中断 -> 双表必须已落盘 confirmed + created，绝不残留 submitting/unknown
        fake_cancel = _ClientWithPostLookup(cancel_post_list=True)
        app.state.astro_client = fake_cancel
        app.state.astro_alert_service = AstroAlertService(fake_cancel, app.state.settings)  # type: ignore[arg-type]
        app.state.astro_alert_service.attempts = AstroCardAttemptRepository(db)
        prev_b = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "ETHUSDT", "pair_type": "FR", "pair_name": "ETH-ETH",
                "buy_exchange": "bitget", "sell_exchange": "bybit", "card_variant": "non_gc",
                "open_spread_pct": 1.1, "close_spread_pct": 0.2,
                "max_trade_usdt": 300, "min_notional": 20, "max_notional": 30, "leverage": 2,
            },
        )
        assert prev_b.status_code == 200
        draft_b_id = prev_b.json()["draft_id"]

        from starlette.requests import Request
        from app.api.routes_astro import AstroDraftConfirmRequest, execute_confirm_paused_draft

        fake_req = Request({"type": "http", "app": app, "headers": []})
        with pytest.raises(asyncio.CancelledError):
            await execute_confirm_paused_draft(
                fake_req,
                draft_b_id,
                AstroDraftConfirmRequest(confirm_pair_name="ETH-ETH", expected_action="CREATE_PAUSED", dry_run=False),
                allowed_sources=frozenset({"web_session"}),
            )
        app.state.astro_draft_store._items.clear()
        reloaded = await app.state.astro_draft_store.get_async(draft_b_id)
        assert reloaded is not None and reloaded.status == "confirmed"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_depth_candidate_incumbent_priority_prevents_quota_false_dismiss() -> None:
    """跨币 depth20 配额卡边界时，同币现存 ACTIVE 路线必须优先于同币挑战路线送检，防止绕过 <5 分防抖被误撤。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 16, 10, 30, tzinfo=UTC)
        now_s = int(now.timestamp())
        now_ms = now_s * 1000

        baseline = RollingSpreadBaseline()
        for sym, buy_ex, sell_ex in [
            ("ETHUSDT", "binance", "bybit"),
            ("SOLUSDT", "bitget", "binance"),
            ("SOLUSDT", "bitget", "okx"),
        ]:
            rk = baseline_route_key("FF", sym, buy_ex, "future", sell_ex, "future")
            for idx in range(25):
                baseline.observe(rk, 0.05 + (idx % 3) * 0.02, now_s - 3600 + idx * 120)

        # 预先落库一条 SOLUSDT 现存 ACTIVE 路线（bitget→binance）
        incumbent_key = signal_key_for_route(
            "SPREAD_REVERSION", "FF", "SOLUSDT", "bitget", "future", "binance", "future"
        )
        incumbent_cand = SemiAutoSignalCandidate(
            signal_id="sol-incumbent",
            signal_key=incumbent_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="SOLUSDT",
            pair_type="FF",
            route={
                "symbol": "SOLUSDT",
                "pair_type": "FF",
                "buy_exchange": "bitget",
                "buy_market_type": "future",
                "sell_exchange": "binance",
                "sell_market_type": "future",
            },
            metrics={"open_spread_pct": 1.10, "net_edge_pct": 0.90},
            red_flags=(),
            score=78.0,
            expires_at_ms=now_ms + 300_000,
            created_at_ms=now_ms - 60_000,
        )
        await repo.upsert_actionable(incumbent_cand, now_ms=now_ms - 60_000)

        checked_order: list[tuple[str, str, str]] = []

        class _OrderValidator:
            async def evaluate_notional_ladder(self, opp, risk_settings, notionals=(500.0,), leg_timeout_seconds=2.0):
                checked_order.append((opp.symbol, opp.buy_exchange, opp.sell_exchange))
                net = 0.85 if opp.sell_exchange == "binance" else 0.90
                return NotionalLadderResult(
                    ok=True,
                    fetched_at_ms=now_ms,
                    price_band_pct=0.2,
                    buy_depth_usdt=4000.0,
                    sell_depth_usdt=4000.0,
                    min_depth_usdt=4000.0,
                    buy_book_age_ms=80,
                    sell_book_age_ms=80,
                    max_positive_edge_usdt=3000.0,
                    tiers=(
                        NotionalTierEvaluation(
                            500.0, 500.0, 500.0, True, 100.0, 101.0, 1.0, 0.1, 0.1, 0.0, net, net
                        ),
                    ),
                )

        # ETHUSDT 粗排最高占掉第 1 个配额；SOLUSDT 挑战路线粗排高于现存路线，但 max_depth_checks_per_round=2
        opps = [
            _mk_opp("ETHUSDT", "binance", "bybit", open_pct=2.20, now=now),
            _mk_opp("SOLUSDT", "bitget", "okx", open_pct=1.45, now=now),
            _mk_opp("SOLUSDT", "bitget", "binance", open_pct=1.15, now=now),
        ]
        markets = [
            _mk_market("binance", "ETHUSDT", bid=3000.0, ask=3000.5, now=now),
            _mk_market("bybit", "ETHUSDT", bid=3066.0, ask=3066.5, now=now),
            _mk_market("okx", "ETHUSDT", bid=3000.0, ask=3000.5, now=now),
            _mk_market("bitget", "SOLUSDT", bid=100.0, ask=100.05, now=now),
            _mk_market("binance", "SOLUSDT", bid=101.15, ask=101.20, now=now),
            _mk_market("okx", "SOLUSDT", bid=101.45, ask=101.50, now=now),
            _mk_market("bybit", "SOLUSDT", bid=100.0, ask=100.05, now=now),
        ]
        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=_OrderValidator(),  # type: ignore[arg-type]
            repo=repo,
            thresholds=SemiSignalThresholds(
                max_depth_checks_per_round=2,
                max_depth_checks_per_symbol=2,
                route_switch_score_margin=5.0,
            ),
        )
        winners = await engine.evaluate_spread_opportunities(opps, markets, RiskSettings(), now=now)
        # 第 2 个配额必须给 SOLUSDT 现存 ACTIVE 路线（bitget→binance），绝不能让挑战路线抢占配额误撤旧卡
        assert checked_order == [
            ("ETHUSDT", "binance", "bybit"),
            ("SOLUSDT", "bitget", "binance"),
        ]
        sol_winner = next(w for w in winners if w.symbol == "SOLUSDT")
        assert sol_winner.signal_key == incumbent_key
        inc_row = await repo.get("sol-incumbent")
        assert inc_row is not None and inc_row["status"] == "ACTIVE"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_backfill_sql_filters_double_null_volume_and_excluded_exchanges_before_row_limit() -> None:
    """backfill_from_history 必须在 SQL 层过滤双 NULL 成交额与 excluded_exchanges，避免耗尽 max_rows 配额截断有效基线。"""
    db = await connect_database(":memory:")
    try:
        await db.execute(
            """
            CREATE TABLE opportunity_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                opportunity_id TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                type TEXT NOT NULL,
                symbol TEXT NOT NULL,
                buy_exchange TEXT NOT NULL,
                buy_market_type TEXT NOT NULL,
                sell_exchange TEXT NOT NULL,
                sell_market_type TEXT NOT NULL,
                open_spread_scaled INTEGER,
                buy_volume_24h_usdt REAL,
                sell_volume_24h_usdt REAL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE market_invalid_opportunities (
                opportunity_id TEXT NOT NULL,
                observed_at TEXT NOT NULL
            )
            """
        )
        now = datetime.now(UTC)
        rows = [
            # 5 条更早的 aster 排除所记录
            *[
                ("o-aster", (now - timedelta(minutes=60 - i)).isoformat(), "FF", "EVAAUSDT", "bitget", "future", "aster", "future", 15000, 900_000.0, 900_000.0)
                for i in range(5)
            ],
            # 3 条双腿成交额同时为 NULL 的记录
            *[
                ("o-null", (now - timedelta(minutes=50 - i)).isoformat(), "FF", "NULLUSDT", "binance", "future", "bybit", "future", 12000, None, None)
                for i in range(3)
            ],
            # 2 条较近的有效记录（含 1 条单腿 NULL + 单腿达标，1 条双腿达标，跨不同采样桶）
            ("o-ok1", (now - timedelta(minutes=20)).isoformat(), "FF", "SOLUSDT", "binance", "future", "bybit", "future", 8000, 600_000.0, None),
            ("o-ok2", (now - timedelta(minutes=5)).isoformat(), "FF", "SOLUSDT", "binance", "future", "bybit", "future", 9000, 800_000.0, 900_000.0),
        ]
        await db.executemany(
            """
            INSERT INTO opportunity_history (
                opportunity_id, observed_at, type, symbol,
                buy_exchange, buy_market_type, sell_exchange, sell_market_type,
                open_spread_scaled, buy_volume_24h_usdt, sell_volume_24h_usdt
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        await db.commit()

        baseline = RollingSpreadBaseline()
        loaded = await baseline.backfill_from_history(
            db,
            min_volume_24h_usdt=50_000.0,
            excluded_exchanges=frozenset({"aster"}),
            max_rows=2,
        )
        assert loaded == 2
        ok_key = baseline_route_key("FF", "SOLUSDT", "binance", "future", "bybit", "future")
        aster_key = baseline_route_key("FF", "EVAAUSDT", "bitget", "future", "aster", "future")
        null_key = baseline_route_key("FF", "NULLUSDT", "binance", "future", "bybit", "future")
        now_s = int(now.timestamp())
        assert baseline.stats(ok_key, now_s=now_s).sample_count == 2
        assert baseline.stats(aster_key, now_s=now_s).sample_count == 0
        assert baseline.stats(null_key, now_s=now_s).sample_count == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_mobile_triage_permanent_blacklist_add_list_remove_and_permissions() -> None:
    """验证永久黑名单（整币/路线）增查删、双向立即撤旧活跃与 WATCH 队列，以及 mobile_readonly 权限边界。"""
    import time
    from app.api import routes_mobile, routes_triage
    from app.core.security import COOKIE_NAME, SessionScopeMiddleware
    from app.db.auth import AuthStore, session_hash
    from app.db.repositories import SettingsRepository

    db = await connect_database(":memory:")
    await initialize_schema(db)
    auth_store = await AuthStore.open(":memory:")
    try:
        settings_repo = SettingsRepository(db)
        semi_repo = SemiSignalRepository(db)
        baseline = RollingSpreadBaseline()
        engine = SemiSignalEngine(baseline=baseline, event_intel=EventIntelContextReader(""), repo=semi_repo)

        now_dt = datetime.now(UTC)
        now_ms = int(now_dt.timestamp() * 1000)

        # 预置正向 + 反向两条活跃信号，以及 1 条内存 WATCH 信号
        sig_fwd = SemiAutoSignalCandidate(
            signal_id="sig-fwd",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "GIGADEVUSDT", "binance", "future", "hyperliquid", "future"),
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="GIGADEVUSDT",
            pair_type="FF",
            route={"symbol": "GIGADEVUSDT", "pair_type": "FF", "buy_exchange": "binance", "buy_market_type": "future", "sell_exchange": "hyperliquid", "sell_market_type": "future"},
            metrics={"open_spread_pct": 3.5, "net_edge_pct": 3.2},
            red_flags=(),
            score=90.0,
            expires_at_ms=now_ms + 300_000,
            created_at_ms=now_ms,
        )
        sig_rev = SemiAutoSignalCandidate(
            signal_id="sig-rev",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "GIGADEVUSDT", "hyperliquid", "future", "binance", "future"),
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="GIGADEVUSDT",
            pair_type="FF",
            route={"symbol": "GIGADEVUSDT", "pair_type": "FF", "buy_exchange": "hyperliquid", "buy_market_type": "future", "sell_exchange": "binance", "sell_market_type": "future"},
            metrics={"open_spread_pct": 2.5, "net_edge_pct": 2.1},
            red_flags=(),
            score=80.0,
            expires_at_ms=now_ms + 300_000,
            created_at_ms=now_ms,
        )
        watch_item = SemiAutoSignalCandidate(
            signal_id="sig-watch",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "GIGADEVUSDT", "okx", "future", "bybit", "future"),
            strategy_type="SPREAD_REVERSION",
            tier="WATCH",
            symbol="GIGADEVUSDT",
            pair_type="FF",
            route={"symbol": "GIGADEVUSDT", "pair_type": "FF", "buy_exchange": "okx", "buy_market_type": "future", "sell_exchange": "bybit", "sell_market_type": "future"},
            metrics={"open_spread_pct": 1.2, "net_edge_pct": 0.9},
            red_flags=(),
            score=50.0,
            expires_at_ms=now_ms + 300_000,
            created_at_ms=now_ms,
        )
        await semi_repo.upsert_actionable(sig_fwd, now_ms=now_ms)
        await semi_repo.upsert_actionable(sig_rev, now_ms=now_ms)
        engine._watch_queue = [watch_item]

        app = FastAPI()
        app.add_middleware(SessionScopeMiddleware)
        app.include_router(routes_triage.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])
        app.include_router(routes_mobile.router, prefix="/api")
        app.state.settings = Settings(
            environment="test",
            dashboard_password="secret-password",
            dashboard_totp_secret=base64.b32encode(b"12345678901234567890").decode(),
        )
        app.state.auth_store = auth_store
        app.state.settings_repo = settings_repo
        app.state.semi_signal_repo = semi_repo
        app.state.semi_signal_engine = engine

        # 签发真实 mobile_readonly Cookie
        raw_tok = "b2" * 32
        tok_hash = session_hash(raw_tok)
        now_s = time.time()
        await auth_store.db.execute(
            """
            INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (tok_hash, now_s, now_s + 3600, now_s, "127.0.0.1", "astro-mobile", "mobile_readonly"),
        )
        await auth_store.db.commit()

        unauth_client = TestClient(app)
        assert unauth_client.get("/api/mobile/triage/mutes").status_code == 401
        assert unauth_client.post("/api/mobile/triage/mute", json={"symbol": "GIGADEVUSDT"}).status_code == 401

        client = TestClient(app)
        client.cookies.set(COOKIE_NAME, raw_tok)

        # 1) mobile_readonly 不能调管理端 /api/triage/mute（403）
        assert client.post("/api/triage/mute", json={"symbol": "GIGADEVUSDT"}).status_code == 403

        # 2) 手机端添加路线级永久黑名单（双向），应同时撤旧正反两条活跃信号
        r1 = client.post(
            "/api/mobile/triage/mute",
            json={
                "symbol": "GIGADEVUSDT",
                "buy_exchange": "binance",
                "sell_exchange": "hyperliquid",
                "permanent": True,
                "both_directions": True,
                "reason": "手机研判永久拉黑",
            },
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert d1["permanent"] is True
        assert d1["expires_at"] is None
        assert d1["scope"] == "route"
        assert d1["dismissed_signals"] == 2
        assert d1["pruned_watch"] == 0  # okx->bybit 未被 binance<->hyperliquid 匹配

        # 3) 手机端添加整币永久黑名单，应立刻清空 okx->bybit WATCH 信号
        r2 = client.post(
            "/api/mobile/triage/mute",
            json={
                "symbol": "GIGADEVUSDT",
                "buy_exchange": "*",
                "sell_exchange": "*",
                "permanent": True,
                "reason": "整币拉黑",
            },
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["permanent"] is True and d2["scope"] == "symbol" and d2["pruned_watch"] == 1
        assert engine.watch_queue == []

        # 4) 再添加一条 2h 临时静音，验证 GET /mutes 永久黑名单排在临时静音之前
        r3 = client.post(
            "/api/mobile/triage/mute",
            json={"symbol": "SOLUSDT", "buy_exchange": "bitget", "sell_exchange": "binance", "duration_hours": 2},
        )
        assert r3.status_code == 200
        listed = client.get("/api/mobile/triage/mutes")
        assert listed.status_code == 200
        mutes_data = listed.json()
        assert mutes_data["total"] == 3
        assert mutes_data["permanent_count"] == 2
        assert mutes_data["items"][0]["permanent"] is True
        assert mutes_data["items"][1]["permanent"] is True
        assert mutes_data["items"][2]["permanent"] is False and mutes_data["items"][2]["symbol"] == "SOLUSDT"

        # 5) 从黑名单移除整币条目，剩余 2 条
        rem = client.post(
            "/api/mobile/triage/mutes/remove",
            json={"symbol": "GIGADEVUSDT", "buy_exchange": "*", "sell_exchange": "*"},
        )
        assert rem.status_code == 200
        rem_data = rem.json()
        assert rem_data["removed"] is True
        assert len(rem_data["items"]) == 2
        assert all(not (x["symbol"] == "GIGADEVUSDT" and x["scope"] == "symbol") for x in rem_data["items"])

        # 6) 反向双向永久拉黑同一路线（hyperliquid<->binance）应原子合并旧的 binance<->hyperliquid，不留重复项
        r_rev = client.post(
            "/api/mobile/triage/mute",
            json={
                "symbol": "GIGADEVUSDT",
                "buy_exchange": "hyperliquid",
                "sell_exchange": "binance",
                "permanent": True,
                "both_directions": True,
            },
        )
        assert r_rev.status_code == 200
        giga_items = [x for x in r_rev.json()["items"] if x["symbol"] == "GIGADEVUSDT"]
        assert len(giga_items) == 1
        assert engine._matches_runtime_mutes(sig_fwd, datetime.now(UTC)) is True

        # 从任一方向移除双向黑名单均可原子清空，并同步清理引擎运行时黑名单
        rem_giga = client.post(
            "/api/mobile/triage/mutes/remove",
            json={"symbol": "GIGADEVUSDT", "buy_exchange": "binance", "sell_exchange": "hyperliquid"},
        )
        assert rem_giga.status_code == 200 and rem_giga.json()["removed"] is True
        assert all(x["symbol"] != "GIGADEVUSDT" for x in rem_giga.json()["items"])
        assert engine._matches_runtime_mutes(sig_fwd, datetime.now(UTC)) is False

        # 7) 再次移除已不存在条目返回 removed=False 且幂等 200
        rem2 = client.post(
            "/api/mobile/triage/mutes/remove",
            json={"symbol": "GIGADEVUSDT", "buy_exchange": "*", "sell_exchange": "*"},
        )
        assert rem2.status_code == 200 and rem2.json()["removed"] is False

        # 8) 非法标的不允许通配符 *
        bad = client.post("/api/mobile/triage/mute", json={"symbol": "*", "permanent": True})
        assert bad.status_code == 422

        # 9) 交易所永久黑名单：拉黑 hyperliquid -> 立刻撤旧活跃信号 + 清理 WATCH + 阻断大价差 + 不写 ignored_exchanges + 保留于 set_risk_settings + 支持随时移除
        sig_hl = SemiAutoSignalCandidate(
            signal_id="sig-hl-ex",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "AAVEUSDT", "okx", "future", "hyperliquid", "future"),
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="AAVEUSDT",
            pair_type="FF",
            route={"symbol": "AAVEUSDT", "pair_type": "FF", "buy_exchange": "okx", "buy_market_type": "future", "sell_exchange": "hyperliquid", "sell_market_type": "future"},
            metrics={"open_spread_pct": 2.2, "net_edge_pct": 1.8},
            red_flags=(),
            score=85.0,
            expires_at_ms=now_ms + 300_000,
            created_at_ms=now_ms,
        )
        await semi_repo.upsert_actionable(sig_hl, now_ms=now_ms)
        engine._watch_queue = [sig_hl]

        r_ex = client.post(
            "/api/mobile/triage/mute",
            json={"exchange": "HyperLiquid", "permanent": True, "reason": "手机端永久拉黑交易所"},
        )
        assert r_ex.status_code == 200, r_ex.text
        d_ex = r_ex.json()
        assert d_ex["scope"] == "exchange" and d_ex["exchange"] == "hyperliquid"
        assert d_ex["dismissed_signals"] == 1 and d_ex["pruned_watch"] == 1
        assert "hyperliquid" in d_ex["muted_exchanges"]
        assert d_ex["items"][0]["scope"] == "exchange" and d_ex["items"][0]["exchange"] == "hyperliquid"
        assert engine.watch_queue == []
        assert engine._matches_runtime_mutes(sig_hl, datetime.now(UTC)) is True

        # 不污染 RiskSettings.ignored_exchanges（不停止行情采集），且普通保存 RiskSettings 不会误清空 triage_muted_exchanges
        risk_after = await settings_repo.get_risk_settings()
        assert risk_after.ignored_exchanges == []
        assert risk_after.triage_muted_exchanges == ["hyperliquid"]
        from app.services.big_spread_alert import big_spread_is_muted
        hl_opp = _mk_opp("AAVEUSDT", "okx", "hyperliquid", open_pct=2.2, now=now_dt)
        assert big_spread_is_muted(hl_opp, risk_after, now_dt) is True
        await settings_repo.set_risk_settings(RiskSettings(min_volume_24h_usdt=750_000))
        risk_preserved = await settings_repo.get_risk_settings()
        assert risk_preserved.triage_muted_exchanges == ["hyperliquid"]

        # 移除交易所黑名单
        r_ex_rem = client.post("/api/mobile/triage/mutes/remove", json={"exchange": "hyperliquid"})
        assert r_ex_rem.status_code == 200
        assert r_ex_rem.json()["removed"] is True
        assert r_ex_rem.json()["muted_exchanges"] == []
        assert engine._matches_runtime_mutes(sig_hl, datetime.now(UTC)) is False
        assert client.post("/api/mobile/triage/mute", json={"exchange": "*"}).status_code == 422
    finally:
        await auth_store.close()
        await db.close()


@pytest.mark.asyncio
async def test_exchange_symbol_permanent_blacklist_isolation_canonicalization_and_dossier_warning() -> None:
    """验证「单交易所 + 单标的」永久黑名单隔离性、反向规范化、不误判整所及研判单告警/无实时机会静音判定。"""
    import time
    from app.api import routes_mobile, routes_triage
    from app.core.security import COOKIE_NAME, SessionScopeMiddleware
    from app.db.auth import AuthStore, session_hash
    from app.db.repositories import SettingsRepository
    from app.models.settings import BigSpreadMute
    from app.services.big_spread_alert import big_spread_is_muted, route_is_muted
    from app.services.triage_dossier import DossierRouteSpec, TriageDossierService

    db = await connect_database(":memory:")
    await initialize_schema(db)
    auth_store = await AuthStore.open(":memory:")
    try:
        settings_repo = SettingsRepository(db)
        semi_repo = SemiSignalRepository(db)
        baseline = RollingSpreadBaseline()
        engine = SemiSignalEngine(baseline=baseline, event_intel=EventIntelContextReader(""), repo=semi_repo)

        now_dt = datetime.now(UTC)
        now_ms = int(now_dt.timestamp() * 1000)

        def _mk_sig(sid: str, sym: str, buy_ex: str, sell_ex: str, tier: str = "ACTIONABLE") -> SemiAutoSignalCandidate:
            return SemiAutoSignalCandidate(
                signal_id=sid,
                signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", sym, buy_ex, "future", sell_ex, "future"),
                strategy_type="SPREAD_REVERSION",
                tier=tier,
                symbol=sym,
                pair_type="FF",
                route={
                    "symbol": sym,
                    "pair_type": "FF",
                    "buy_exchange": buy_ex,
                    "buy_market_type": "future",
                    "sell_exchange": sell_ex,
                    "sell_market_type": "future",
                },
                metrics={"open_spread_pct": 2.5, "net_edge_pct": 2.0},
                red_flags=(),
                score=85.0,
                expires_at_ms=now_ms + 300_000,
                created_at_ms=now_ms,
            )

        sig_giga_buy_gate = _mk_sig("sig-giga-bg", "GIGADEVUSDT", "gate", "binance")
        sig_giga_sell_gate = _mk_sig("sig-giga-sg", "GIGADEVUSDT", "binance", "gate")
        sig_giga_other = _mk_sig("sig-giga-oth", "GIGADEVUSDT", "binance", "bybit")
        sig_eth_gate = _mk_sig("sig-eth-g", "ETHUSDT", "gate", "binance")
        for s in (sig_giga_buy_gate, sig_giga_sell_gate, sig_giga_other, sig_eth_gate):
            await semi_repo.upsert_actionable(s, now_ms=now_ms)

        watch_giga_gate = _mk_sig("w-giga-gate", "GIGADEVUSDT", "okx", "gate", tier="WATCH")
        watch_giga_other = _mk_sig("w-giga-other", "GIGADEVUSDT", "okx", "bybit", tier="WATCH")
        watch_eth_gate = _mk_sig("w-eth-gate", "ETHUSDT", "gate", "bybit", tier="WATCH")
        engine._watch_queue = [watch_giga_gate, watch_giga_other, watch_eth_gate]

        # 预置一条历史反向单边通配规则 ("*", "gate", both_directions=True)，验证添加时能原子合并无重复
        await settings_repo.mutate_big_spread_mutes_atomic(
            BigSpreadMute(symbol="GIGADEVUSDT", buy_exchange="*", sell_exchange="gate", both_directions=True, until=None),
            mute=BigSpreadMute(symbol="GIGADEVUSDT", buy_exchange="*", sell_exchange="gate", both_directions=True, until=None),
        )

        app = FastAPI()
        app.add_middleware(SessionScopeMiddleware)
        app.include_router(routes_triage.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])
        app.include_router(routes_mobile.router, prefix="/api")
        app.state.settings = Settings(
            environment="test",
            dashboard_password="secret-password",
            dashboard_totp_secret=base64.b32encode(b"12345678901234567890").decode(),
        )
        app.state.auth_store = auth_store
        app.state.settings_repo = settings_repo
        app.state.semi_signal_repo = semi_repo
        app.state.semi_signal_engine = engine

        raw_tok = "c3" * 32
        tok_hash = session_hash(raw_tok)
        now_s = time.time()
        await auth_store.db.execute(
            """
            INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (tok_hash, now_s, now_s + 3600, now_s, "127.0.0.1", "astro-mobile", "mobile_readonly"),
        )
        await auth_store.db.commit()

        client = TestClient(app)
        client.cookies.set(COOKIE_NAME, raw_tok)

        # 1) 传 symbol + exchange（即使同时传了 exchange，因 symbol 非空也不得误判成整所拉黑！）
        r_mute = client.post(
            "/api/mobile/triage/mute",
            json={
                "symbol": "GIGADEV-USDT",
                "exchange": "Gate",
                "permanent": True,
                "reason": "Gate 该币价格异常",
            },
        )
        assert r_mute.status_code == 200, r_mute.text
        d = r_mute.json()
        assert d["scope"] == "exchange_symbol"
        assert d["symbol"] == "GIGADEVUSDT"
        assert d["exchange"] is None  # 必须保持 None，确保旧版 0.22.3 App 不误判为整所黑名单
        assert d["buy_exchange"] == "gate"
        assert d["sell_exchange"] == "*"
        assert d["both_directions"] is True
        assert d["permanent"] is True
        assert d["dismissed_signals"] == 2  # 仅撤旧 GIGADEVUSDT 含 gate 的买/卖双方向
        assert d["pruned_watch"] == 1
        assert d["muted_exchanges"] == []  # 严禁污染整所黑名单
        assert len(d["items"]) == 1  # 已原子去重历史 ("*", "gate") 反向项
        assert d["items"][0]["scope"] == "exchange_symbol" and d["items"][0]["exchange"] is None

        # 2) 验证精准隔离：不伤其他所同币、不伤同所其他币，且不污染 ignored_exchanges
        active_remaining = await semi_repo.list_status_active(limit=20)
        assert {row["signal_id"] for row in active_remaining} == {"sig-giga-oth", "sig-eth-g"}
        assert {item["signal_id"] for item in engine.watch_queue} == {"w-giga-other", "w-eth-gate"}

        risk_after = await settings_repo.get_risk_settings()
        assert risk_after.ignored_exchanges == []
        assert risk_after.triage_muted_exchanges == []
        assert big_spread_is_muted(_mk_opp("GIGADEVUSDT", "gate", "binance", open_pct=3.0, now=now_dt), risk_after, now_dt) is True
        assert big_spread_is_muted(_mk_opp("GIGADEVUSDT", "binance", "gate", open_pct=3.0, now=now_dt), risk_after, now_dt) is True
        assert big_spread_is_muted(_mk_opp("GIGADEVUSDT", "binance", "bybit", open_pct=3.0, now=now_dt), risk_after, now_dt) is False
        assert big_spread_is_muted(_mk_opp("ETHUSDT", "gate", "binance", open_pct=3.0, now=now_dt), risk_after, now_dt) is False
        assert route_is_muted("GIGADEVUSDT", "okx", "gate", risk_after, now_dt) is True
        assert engine._matches_runtime_mutes(sig_giga_sell_gate, now_dt) is True
        assert engine._matches_runtime_mutes(sig_giga_other, now_dt) is False
        assert engine._matches_runtime_mutes(sig_eth_gate, now_dt) is False

        # 3) TriageDossierService 在无实时 opp（opp=None）时仍应准确返回 muted=True 与 USER_MUTED_EXCHANGE_SYMBOL 告警
        class _EmptyStore:
            def get_all_markets(self):
                return []

            def get_opportunities(self):
                return []

        app.state.snapshot_store = _EmptyStore()
        dossier_svc = TriageDossierService(baseline=baseline, event_intel=EventIntelContextReader(""))
        dossier_hit = await dossier_svc.build_dossier(
            app.state,
            DossierRouteSpec(
                symbol="GIGADEVUSDT",
                pair_type="FF",
                buy_exchange="binance",
                buy_market_type=MarketType.FUTURE,
                sell_exchange="gate",
                sell_market_type=MarketType.FUTURE,
            ),
        )
        assert dossier_hit["verdict"]["muted"] is True
        assert any(w["code"] == "USER_MUTED_EXCHANGE_SYMBOL" for w in dossier_hit["verdict"]["soft_warnings"])

        dossier_miss = await dossier_svc.build_dossier(
            app.state,
            DossierRouteSpec(
                symbol="GIGADEVUSDT",
                pair_type="FF",
                buy_exchange="binance",
                buy_market_type=MarketType.FUTURE,
                sell_exchange="bybit",
                sell_market_type=MarketType.FUTURE,
            ),
        )
        assert dossier_miss["verdict"]["muted"] is False
        assert not any(w["code"] == "USER_MUTED_EXCHANGE_SYMBOL" for w in dossier_miss["verdict"]["soft_warnings"])

        # 4) 非法交易所名返回 422
        assert client.post(
            "/api/mobile/triage/mute",
            json={"symbol": "GIGADEVUSDT", "buy_exchange": "gate$bad", "sell_exchange": "*", "permanent": True},
        ).status_code == 422

        # 5) 支持按反向 ("*", "gate") 或 (symbol + exchange) 随时移除，并同步恢复运行时引擎
        r_rem = client.post(
            "/api/mobile/triage/mutes/remove",
            json={"symbol": "GIGADEVUSDT", "buy_exchange": "*", "sell_exchange": "gate"},
        )
        assert r_rem.status_code == 200 and r_rem.json()["removed"] is True
        assert r_rem.json()["items"] == []
        assert engine._matches_runtime_mutes(sig_giga_sell_gate, now_dt) is False

        # 6) 兼容旧单向单边通配项 ("*", "gate", both_directions=False)：升级双方向黑名单时原子覆盖不残留，且支持按 {symbol, exchange} 移除
        uni_old = BigSpreadMute(
            symbol="GIGADEVUSDT",
            buy_exchange="*",
            sell_exchange="gate",
            both_directions=False,
            until=None,
        )
        await settings_repo.mutate_big_spread_mutes_atomic(uni_old, mute=uni_old)
        r_uni_rem = client.post(
            "/api/mobile/triage/mutes/remove",
            json={"symbol": "GIGADEVUSDT", "exchange": "gate"},
        )
        assert r_uni_rem.status_code == 200 and r_uni_rem.json()["removed"] is True
        assert r_uni_rem.json()["items"] == []

        await settings_repo.mutate_big_spread_mutes_atomic(uni_old, mute=uni_old)
        r_upgrade = client.post(
            "/api/mobile/triage/mute",
            json={"symbol": "GIGADEVUSDT", "buy_exchange": "gate", "sell_exchange": "*", "permanent": True, "both_directions": True},
        )
        assert r_upgrade.status_code == 200
        assert len(r_upgrade.json()["items"]) == 1
        assert r_upgrade.json()["items"][0]["buy_exchange"] == "gate"
        assert r_upgrade.json()["items"][0]["both_directions"] is True
    finally:
        await auth_store.close()
        await db.close()


@pytest.mark.asyncio
async def test_delisting_announcement_warning_filters_noise_and_surfaces_across_push_queue_and_dossier() -> None:
    """验证下架公告轻索引精准去噪（防杠杆币/非USD交叉对/纯抵押借贷/暂缓下架误报），并在 PingDeck/队列/研判单全链路显式提醒。"""
    import time
    from app.api import routes_mobile, routes_triage
    from app.core.security import COOKIE_NAME, SessionScopeMiddleware
    from app.db.auth import AuthStore, session_hash
    from app.db.repositories import AnnouncementRepository, SettingsRepository
    from app.models.announcement import (
        AnnouncementEventScheduleItem,
        AnnouncementKind,
        ExchangeAnnouncement,
    )
    from app.services.delisting_context import DELISTING_FLAG_CODE, DelistingContextIndex
    from app.services.semi_signal_engine import render_semi_signal_pingdeck_payload
    from app.services.triage_dossier import DossierRouteSpec, TriageDossierService

    db = await connect_database(":memory:")
    await initialize_schema(db)
    auth_store = await AuthStore.open(":memory:")
    try:
        ann_repo = AnnouncementRepository(db)
        settings_repo = SettingsRepository(db)
        semi_repo = SemiSignalRepository(db)
        now = datetime(2026, 12, 16, 7, 42, 0, tzinfo=UTC)
        now_ms = int(now.timestamp() * 1000)

        # 写入真实生产形态公告集合：3 条真实下架 + 镜像无时间重复行 + 5 类典型误报噪声 + 1 条 >72h 过期旧下架
        anns = [
            ExchangeAnnouncement(
                id="ann-gate-delist",
                exchange="gate",
                announcement_id="103335",
                kind=AnnouncementKind.DELISTING,
                title="Gate Will Delist PNUT, LYN and GUA Perpetual Futures Trading Markets",
                title_zh="Gate将下架PNUT、LYN和GUA永续合约交易市场",
                url="https://www.gate.com/announcements/article/103335",
                source="official",
                symbols=["PNUT", "LYN", "GUA"],
                market_type="futures",
                event_time=datetime(2026, 12, 16, 8, 0, 0, tzinfo=UTC),
                published_at=datetime(2026, 12, 15, 15, 37, 42, tzinfo=UTC),
                fetched_at=now,
                # 真实生产场景：eqn 快讯早到几秒导致官网完整行被标成 duplicate，索引必须仍能读取合并
                alert_status="duplicate",
            ),
            # 镜像无 event_time 同源重复行：不得覆盖官网的精确 event_time
            ExchangeAnnouncement(
                id="ann-gate-mirror",
                exchange="gate",
                announcement_id="mirror-103335",
                kind=AnnouncementKind.DELISTING,
                title="Gate Will Delist PNUT, LYN and GUA Perpetual Futures Trading Markets",
                url="https://eqn.news/103335",
                source="eqn_news",
                symbols=["PNUT"],
                market_type="futures",
                event_time=None,
                published_at=datetime(2026, 12, 15, 15, 37, 46, tzinfo=UTC),
                fetched_at=now,
            ),
            # 5 天前发布的币安永续下架（测试超过旧 24h 公告窗口仍能命中）
            ExchangeAnnouncement(
                id="ann-binance-delist",
                exchange="binance",
                announcement_id="bn-550930",
                kind=AnnouncementKind.DELISTING,
                title="Binance Futures Will Delist Multiple USDⓈ-M Perpetual Contracts",
                title_zh="币安合约将下架多个 U本位永续合约",
                url="https://www.binance.com/en/support/announcement/550930",
                source="official",
                symbols=["PNUTUSDT", "LYNUSDT", "GUAUSDT"],
                market_type="futures",
                event_time=datetime(2026, 12, 17, 8, 30, 0, tzinfo=UTC),
                published_at=datetime(2026, 12, 11, 11, 14, 51, tzinfo=UTC),
                fetched_at=now,
            ),
            # 逐币 event_schedule 精确时间
            ExchangeAnnouncement(
                id="ann-bitget-sched",
                exchange="bitget",
                announcement_id="bg-903313",
                kind=AnnouncementKind.DELISTING,
                title="[Important] Bitget to delist FLEXUSDT futures",
                title_zh="【重要】Bitget 关于 FLEXUSDT 下架合约的公告",
                url="https://www.bitget.com/en/support/articles/903313",
                source="official",
                symbols=["FLEXUSDT"],
                market_type="futures",
                event_time=None,
                event_schedule=[
                    AnnouncementEventScheduleItem(symbol="FLEXUSDT", event_time=datetime(2026, 12, 18, 7, 0, 0, tzinfo=UTC))
                ],
                published_at=datetime(2026, 12, 15, 8, 56, 0, tzinfo=UTC),
                fetched_at=now,
            ),
            # 噪声 1：杠杆代币（不得误报 BTCUSDT）
            ExchangeAnnouncement(
                id="ann-lev-token",
                exchange="gate",
                announcement_id="lev-1",
                kind=AnnouncementKind.DELISTING,
                title="Gate Announcement on the Delisting of BTC3L and BTC3S",
                url="https://www.gate.com/lev",
                source="official",
                symbols=["BTC3L", "BTC3S"],
                market_type="spot",
                event_time=datetime(2026, 12, 17, 7, 0, 0, tzinfo=UTC),
                published_at=now - timedelta(hours=4),
                fetched_at=now,
            ),
            # 噪声 2：非 USD 交叉现货对（不得误报 CELOUSDT / OPENUSDT）
            ExchangeAnnouncement(
                id="ann-non-usd",
                exchange="binance",
                announcement_id="non-usd-1",
                kind=AnnouncementKind.DELISTING,
                title="Notice of Removal of Spot Trading Pairs - 2026-12-18",
                url="https://www.binance.com/nonusd",
                source="official",
                symbols=["CELO/TRY", "OPEN/BNB"],
                market_type="spot",
                event_time=datetime(2026, 12, 18, 3, 0, 0, tzinfo=UTC),
                published_at=now - timedelta(hours=2),
                fetched_at=now,
            ),
            # 噪声 3：纯抵押/借贷移除（不得误报 HNTUSDT / KAVAUSDT）
            ExchangeAnnouncement(
                id="ann-collateral",
                exchange="bybit",
                announcement_id="col-1",
                kind=AnnouncementKind.DELISTING,
                title="Discontinuation of HNT as Collateral and Lending Asset",
                title_zh="關於 Bybit 不再支援 HNT 作爲抵押和可借資產的公告",
                url="https://announcements.bybit.com/col",
                source="official",
                symbols=["HNT"],
                market_type="margin/alpha",
                event_time=datetime(2026, 12, 25, 8, 0, 0, tzinfo=UTC),
                published_at=now - timedelta(hours=12),
                fetched_at=now,
            ),
            ExchangeAnnouncement(
                id="ann-spot-margin",
                exchange="bitget",
                announcement_id="sm-1",
                kind=AnnouncementKind.DELISTING,
                title="关于Bitget 质押借贷下架 KAVA 币种的公告",
                url="https://www.bitget.com/sm",
                source="official",
                symbols=["KAVA"],
                market_type="spot margin",
                event_time=datetime(2026, 12, 22, 3, 0, 0, tzinfo=UTC),
                published_at=now - timedelta(hours=12),
                fetched_at=now,
            ),
            # 噪声 4：暂缓下架公告（不得误报 BCHUSDT）及正式币本位合约下架（不得误报 LTCUSDT）与英文杠杆代币下架（不得误报 DOGEUSDT）
            ExchangeAnnouncement(
                id="ann-postponed",
                exchange="bitget",
                announcement_id="post-1",
                kind=AnnouncementKind.DELISTING,
                title="Bitget关于暂缓下架统一账户的BCHUSD 币本位合约的公告",
                url="https://www.bitget.com/post",
                source="official",
                symbols=["BCHUSD"],
                market_type="futures",
                event_time=datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC),
                published_at=now - timedelta(days=2),
                fetched_at=now,
            ),
            ExchangeAnnouncement(
                id="ann-coin-m",
                exchange="binance",
                announcement_id="cm-1",
                kind=AnnouncementKind.DELISTING,
                title="Binance Futures Will Delist LTCUSD Coin-M Perpetual Contract",
                title_zh="币安合约将下架 LTCUSD 币本位永续合约",
                url="https://www.binance.com/cm",
                source="official",
                symbols=["LTCUSD"],
                market_type="futures",
                event_time=datetime(2026, 12, 19, 8, 0, 0, tzinfo=UTC),
                published_at=now - timedelta(hours=5),
                fetched_at=now,
            ),
            ExchangeAnnouncement(
                id="ann-lev-title",
                exchange="gate",
                announcement_id="lev-title-1",
                kind=AnnouncementKind.DELISTING,
                title="Delisting of DOGE Leveraged Tokens (DOGE3L, DOGE3S)",
                url="https://www.gate.com/lev-doge",
                source="official",
                symbols=["DOGE", "DOGE3L", "DOGE3S"],
                market_type=None,
                event_time=datetime(2026, 12, 19, 8, 0, 0, tzinfo=UTC),
                published_at=now - timedelta(hours=5),
                fetched_at=now,
            ),
            ExchangeAnnouncement(
                id="ann-bitget-usd-cm",
                exchange="bitget",
                announcement_id="bg-cm-1",
                kind=AnnouncementKind.DELISTING,
                title="[Important] Bitget to delist DOTUSD_CM,BCHUSD_CM,XLMUSD_CM futures",
                title_zh="【重要】Bitget 关于 DOTUSD,BCHUSD,XLMUSD 下架合约及相关服务的公告",
                url="https://www.bitget.com/bg-cm",
                source="official",
                symbols=["DOTUSD", "BCHUSD", "XLMUSD"],
                market_type="futures",
                event_time=datetime(2026, 12, 17, 7, 0, 0, tzinfo=UTC),
                published_at=now - timedelta(hours=8),
                fetched_at=now,
            ),
            ExchangeAnnouncement(
                id="ann-gate-disable-lending",
                exchange="gate",
                announcement_id="gate-lend-1",
                kind=AnnouncementKind.DELISTING,
                title="Gate to Disable Lending Feature for Certain Tokens (December)",
                url="https://www.gate.com/lend",
                source="official",
                symbols=["ACX", "GHST"],
                market_type="spot margin/futures/convert",
                event_time=None,
                published_at=now - timedelta(days=3),
                fetched_at=now,
            ),
            ExchangeAnnouncement(
                id="ann-gate-end-collateral",
                exchange="gate",
                announcement_id="gate-col-1",
                kind=AnnouncementKind.DELISTING,
                title="Gate to End Collateral Support for Selected Coins (December 2026)",
                url="https://www.gate.com/col",
                source="official",
                symbols=["SNX", "SUSHI"],
                market_type="futures",
                event_time=None,
                published_at=now - timedelta(days=2),
                fetched_at=now,
            ),
            # 镜像泛化行（无 market_type、无 event_time、晚发布几秒）：不得覆盖官网中文标题，也不得在同所重复展示 scope="all"
            ExchangeAnnouncement(
                id="ann-gate-generic-mirror",
                exchange="gate",
                announcement_id="mirror-generic-103335",
                kind=AnnouncementKind.DELISTING,
                title="Gate Will Delist GUA",
                url="https://eqn.news/generic-103335",
                source="eqn_news",
                symbols=["GUAUSDT_UMCBL", "GUA/USDT:USDT"],
                market_type=None,
                event_time=None,
                published_at=datetime(2026, 12, 15, 15, 38, 10, tzinfo=UTC),
                fetched_at=now,
            ),
            # 噪声 5：已下架超过 72h 的历史旧公告（已过窗口）
            ExchangeAnnouncement(
                id="ann-expired",
                exchange="gate",
                announcement_id="exp-1",
                kind=AnnouncementKind.DELISTING,
                title="Gate Will Delist OLDCOIN Perpetual Futures",
                url="https://www.gate.com/exp",
                source="official",
                symbols=["OLDCOIN"],
                market_type="futures",
                event_time=now - timedelta(hours=80),
                published_at=now - timedelta(days=8),
                fetched_at=now,
            ),
        ]
        for ann in anns:
            await ann_repo.create_if_new(ann)

        delisting_idx = DelistingContextIndex()
        refreshed = await delisting_idx.refresh_if_stale(ann_repo, now=now)
        assert refreshed is True

        # 1) 真实下架精准命中 + 官网时间与中文标题不被镜像覆盖 + 同所无时间 scope="all" 镜像被抑制防重复
        from app.services.delisting_context import _extract_delisting_base

        assert _extract_delisting_base("GUAUSDT_UMCBL") == "GUA"
        assert _extract_delisting_base("GUA-USDT-PERP") == "GUA"
        assert _extract_delisting_base("GUA/USDT:USDT") == "GUA"
        assert _extract_delisting_base("CELO/TRY:TRY") is None

        gua_route_hits, gua_other_hits = delisting_idx.match_route(
            "GUAUSDT", buy_exchange="binance", sell_exchange="gate", now=now
        )
        assert [n.exchange for n in gua_route_hits] == ["gate", "binance"]
        assert gua_other_hits == []
        assert "Gate将下架PNUT、LYN和GUA永续合约交易市场" == gua_route_hits[0].title
        assert "gate.com/announcements/article/103335" in gua_route_hits[0].url

        flag_gua = delisting_idx.build_red_flag(
            "GUAUSDT", buy_exchange="binance", sell_exchange="gate", now=now
        )
        assert flag_gua is not None
        assert flag_gua["code"] == DELISTING_FLAG_CODE
        assert flag_gua["severity"] == "hard"  # Huice v2.3 m01: 命中当前路由腿升格为硬阻断
        assert flag_gua["on_route_leg"] is True
        assert "Gate" in flag_gua["title"] and "币安" in flag_gua["title"]
        assert "12-16 16:00" in flag_gua["title"]  # UTC+8 北京时间
        assert "现货/合约" not in flag_gua["detail"]  # 同所泛化镜像已抑制

        flag_pnut = delisting_idx.build_red_flag(
            "PNUTUSDT", buy_exchange="okx", sell_exchange="bybit", now=now
        )
        assert flag_pnut is not None
        assert flag_pnut["on_route_leg"] is False
        assert "下架提醒" in flag_pnut["title"]

        flag_flex = delisting_idx.build_red_flag(
            "FLEXUSDT", buy_exchange="bitget", sell_exchange="bybit", now=now
        )
        assert flag_flex is not None and "12-18 15:00" in flag_flex["title"]

        # 2) 全部噪声（杠杆代币/非USD交叉对/抵押借贷/暂缓下架/纯币本位含Bitget USD_CM/借贷抵押下线/杠杆代币标题/过期下架）零误报
        for clean_sym in (
            "BTCUSDT", "CELOUSDT", "OPENUSDT", "HNTUSDT", "KAVAUSDT",
            "BCHUSDT", "DOTUSDT", "LTCUSDT", "DOGEUSDT", "ACXUSDT", "SNXUSDT", "OLDCOINUSDT",
        ):
            assert delisting_idx.build_red_flag(clean_sym, buy_exchange="binance", sell_exchange="gate", now=now) is None

        # 3) PingDeck 推送载荷：标题前置 ⚠️【下架币】、红主题、红标签、danger 字段
        sig_gua = SemiAutoSignalCandidate(
            signal_id="sig-gua-1",
            signal_key=signal_key_for_route("FUNDING_CARRY", "FF", "GUAUSDT", "binance", "future", "gate", "future"),
            strategy_type="FUNDING_CARRY",
            tier="ACTIONABLE",
            symbol="GUAUSDT",
            pair_type="FF",
            route={
                "symbol": "GUAUSDT",
                "pair_type": "FF",
                "buy_exchange": "binance",
                "buy_market_type": "future",
                "sell_exchange": "gate",
                "sell_market_type": "future",
            },
            metrics={"open_spread_pct": 4.06, "net_edge_pct": 0.28, "depth_usdt": 110.74},
            red_flags=(),
            score=78.0,
            expires_at_ms=now_ms + 746_000,
            created_at_ms=now_ms,
        )
        # 先写入不含下架标并标记已推送，验证新捕获下架公告时触发一次原地升级推送（source_version + 1）
        row_init = await semi_repo.upsert_actionable(sig_gua, now_ms=now_ms)
        await semi_repo.record_delivery_outcome(
            row_init["signal_id"], expected_state="pending_push", ok=True, retryable=False, now_ms=now_ms
        )
        sig_gua_flagged = SemiAutoSignalCandidate(**{**sig_gua.__dict__, "red_flags": (flag_gua,)})
        row_esc = await semi_repo.upsert_actionable(sig_gua_flagged, now_ms=now_ms + 5_000)
        assert row_esc["delivery_state"] == "pending_push"
        assert row_esc["source_version"] == 2
        # 再次刷同下架标不再重复升级推送
        await semi_repo.record_delivery_outcome(
            row_esc["signal_id"], expected_state="pending_push", ok=True, retryable=False, now_ms=now_ms + 6_000
        )
        row_silent = await semi_repo.upsert_actionable(sig_gua_flagged, now_ms=now_ms + 10_000)
        assert row_silent["delivery_state"] == "active_pushed"
        assert row_silent["source_version"] == 2

        payload = render_semi_signal_pingdeck_payload(
            row_esc, is_dismiss=False, web_base_url="https://t.local", now_ms=now_ms + 5_000
        )
        assert payload["title"].startswith("⚠️【下架币】")
        assert payload["card"]["theme"] == "red"
        assert payload["card"]["tags"][0] == {"text": "下架币", "color": "red"}
        assert payload["card"]["fields"][0]["label"] == "⚠️ 下架提醒"
        assert payload["card"]["fields"][0]["tone"] == "danger"

        # 4) /api/mobile/triage/signals 对旧持久化未带标信号也能即时补全下架标，且 TriageDossier 降级黄灯并带出 >24h 下架公告
        # 锚定 delisting_idx 时钟至测试基准 now，避免硬编码 2026-12-16 样例随真实墙钟推移超 72h 被 refresh/match 淘汰
        _orig_refresh = delisting_idx.refresh_if_stale
        _orig_match_route = delisting_idx.match_route
        _orig_build_red_flag = delisting_idx.build_red_flag
        delisting_idx.refresh_if_stale = lambda repo, *args, **kwargs: _orig_refresh(repo, *args, **{**kwargs, "now": now})  # type: ignore[method-assign]
        delisting_idx.match_route = lambda *args, **kwargs: _orig_match_route(*args, **{**kwargs, "now": now})  # type: ignore[method-assign]
        delisting_idx.build_red_flag = lambda *args, **kwargs: _orig_build_red_flag(*args, **{**kwargs, "now": now})  # type: ignore[method-assign]
        sig_old = SemiAutoSignalCandidate(
            signal_id="sig-lyn-old",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "LYNUSDT", "gate", "future", "bybit", "future"),
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="LYNUSDT",
            pair_type="FF",
            route={
                "symbol": "LYNUSDT",
                "pair_type": "FF",
                "buy_exchange": "gate",
                "buy_market_type": "future",
                "sell_exchange": "bybit",
                "sell_market_type": "future",
            },
            metrics={"open_spread_pct": 6.94, "net_edge_pct": 3.68},
            red_flags=(),
            score=82.0,
            expires_at_ms=int(datetime.now(UTC).timestamp() * 1000) + 600_000,
            created_at_ms=int(datetime.now(UTC).timestamp() * 1000),
        )
        await semi_repo.upsert_actionable(sig_old, now_ms=int(datetime.now(UTC).timestamp() * 1000))

        app = FastAPI()
        app.add_middleware(SessionScopeMiddleware)
        app.include_router(routes_triage.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])
        app.include_router(routes_mobile.router, prefix="/api")
        app.state.settings = Settings(
            environment="test",
            dashboard_password="secret-password",
            dashboard_totp_secret=base64.b32encode(b"12345678901234567890").decode(),
        )
        app.state.auth_store = auth_store
        app.state.settings_repo = settings_repo
        app.state.announcement_repo = ann_repo
        app.state.delisting_context = delisting_idx
        app.state.semi_signal_repo = semi_repo
        app.state.semi_signal_engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=semi_repo,
            delisting_index=delisting_idx,
        )

        class _EmptyStore:
            def get_all_markets(self):
                return []

            def get_opportunities(self):
                return []

        app.state.snapshot_store = _EmptyStore()

        raw_tok = "d4" * 32
        now_s = time.time()
        await auth_store.db.execute(
            """
            INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_hash(raw_tok), now_s, now_s + 3600, now_s, "127.0.0.1", "astro-mobile", "mobile_readonly"),
        )
        await auth_store.db.commit()

        client = TestClient(app)
        client.cookies.set(COOKIE_NAME, raw_tok)
        r_sigs = client.get("/api/mobile/triage/signals")
        assert r_sigs.status_code == 200
        lyn_sig = next(item for item in r_sigs.json()["actionable"] if item["symbol"] == "LYNUSDT")
        assert any(f["code"] == DELISTING_FLAG_CODE for f in lyn_sig["red_flags"])

        dossier_svc = TriageDossierService(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            delisting_index=delisting_idx,
        )
        dossier_gua = await dossier_svc.build_dossier(
            app.state,
            DossierRouteSpec(
                symbol="GUAUSDT",
                pair_type="FF",
                buy_exchange="binance",
                buy_market_type=MarketType.FUTURE,
                sell_exchange="gate",
                sell_market_type=MarketType.FUTURE,
            ),
            now=now,
        )
        assert dossier_gua["verdict"]["level"] == "AMBER_CAUTION"
        assert any(w["code"] == DELISTING_FLAG_CODE for w in dossier_gua["verdict"]["soft_warnings"])
        # 5 天前的币安永续下架公告（超旧 24h 窗口）也应置顶出现在 recent_announcements 中
        recent_anns = dossier_gua["funding_and_events"]["recent_announcements"]
        assert any(a["exchange"] == "binance" and a.get("kind") == "delisting" for a in recent_anns)
        assert any(a["exchange"] == "gate" and a.get("kind") == "delisting" for a in recent_anns)

        # 5) P1 回归：启用 semi_signal_supersede_legacy_spread_push=True 时，夜间大价差电话与审计事件仍携带下架提醒
        from zoneinfo import ZoneInfo
        from app.db.repositories import AlertEventRepository
        from app.main import _process_alert_match
        from app.models.alert import AlertRule
        from app.models.settings import AlertMessageTemplateSettings
        from app.services.alert_delivery_store import AlertDeliveryStore
        from app.services.alert_engine import AlertEngine, AlertMatch
        from app.services.alert_metrics import observe_alert_metrics
        from app.services.big_spread_alert import BIG_SPREAD_RULE_ID, BigSpreadAlertEngine

        phone_msgs: list[str] = []

        class _FeishuPhoneSpy:
            async def send_alert(self, *args, **kwargs):
                raise AssertionError("切流开启时大价差不应走飞书卡片直发")

            async def send_phone_urgent_text(self, text: str):
                phone_msgs.append(text)

        opp_gua_big = _mk_opp("GUAUSDT", "binance", "gate", open_pct=7.5, now=datetime.now(UTC))

        class _BigStore:
            def get_opportunities(self):
                return [opp_gua_big]

        app.state.snapshot_store = _BigStore()
        app.state.alert_engine = AlertEngine()
        app.state.big_spread_alert_engine = BigSpreadAlertEngine()
        app.state.feishu_notifier = _FeishuPhoneSpy()
        app.state.feishu_live_send_enabled = True
        sh_hour = datetime.now(ZoneInfo("Asia/Shanghai")).hour
        risk_phone = RiskSettings(
            big_spread_alert_enabled=True,
            big_spread_alert_pct=3.0,
            big_spread_phone_enabled=True,
            big_spread_phone_min_spread_pct=5.0,
            big_spread_phone_start_hour=sh_hour,
            big_spread_phone_end_hour=(sh_hour + 1) % 24,
            big_spread_phone_max_per_night=5,
            big_spread_phone_new_symbol_days=0,
        )
        await settings_repo.set_risk_settings(risk_phone)
        big_rule = AlertRule(id=BIG_SPREAD_RULE_ID, name="大价差提醒", types=["FF"], min_open_spread_pct=3.0, cooldown_seconds=600)
        big_match = AlertMatch(big_rule, opp_gua_big, [observe_alert_metrics(opp_gua_big, datetime.now(UTC))])
        ev_repo = AlertEventRepository(db)
        await _process_alert_match(
            app,
            big_match,
            risk_phone,
            AlertMessageTemplateSettings(),
            AlertDeliveryStore(db),
            ev_repo,
            asyncio.Lock(),
            Settings(environment="test", semi_signal_supersede_legacy_spread_push=True),
        )
        assert len(phone_msgs) == 1
        assert "下架币" in phone_msgs[0] and "已由半自动 semi-opp 接管" not in phone_msgs[0]
        events = await ev_repo.list(limit=5)
        assert any("下架币" in ev.message for ev in events)
    finally:
        await auth_store.close()
        await db.close()


def test_pingdeck_dismiss_payload_preserves_delisting_badge_and_fields() -> None:
    """撤旧覆写必须保留下架币标题前缀、红色下架标签与下架提醒字段，避免原地覆写洗掉下架风险提示。"""
    from app.services.delisting_context import DELISTING_FLAG_CODE
    from app.services.semi_signal_engine import render_semi_signal_pingdeck_payload

    t0_ms = int(datetime(2026, 12, 17, 3, 12, 49, tzinfo=UTC).timestamp() * 1000)
    dismiss_ms = t0_ms + 29_000
    base_sig = {
        "signal_id": "sig-pnut-dismiss",
        "signal_key": "semi:spread_reversion:PNUTUSDT:FF:hyperliquid:future:main:bybit:future:main",
        "strategy_type": "SPREAD_REVERSION",
        "symbol": "PNUTUSDT",
        "pair_type": "FF",
        "route": {
            "buy_exchange": "hyperliquid",
            "buy_market_type": "future",
            "sell_exchange": "bybit",
            "sell_market_type": "future",
        },
        "metrics": {
            "executable_open_pct": 2.95,
            "conservative_net_edge_pct": 2.40,
            "first_triggered_at_ms": t0_ms,
            "wave_trigger_count": 2,
        },
        "score": 82.0,
        "source_version": 31,
        "expires_at_ms": t0_ms + 180_000,
        "created_at_ms": t0_ms,
        "dismiss_reason": "价差已回落（当前 行情消失 < 失效线 2.28%，连续 3 拍）",
    }

    # 1) 下架币撤旧：标题、正文、tags[0]、fields[0] 均保留下架提醒，主题仍维持灰态撤旧
    sig_delist = {
        **base_sig,
        "red_flags": [
            {
                "code": DELISTING_FLAG_CODE,
                "severity": "warning",
                "title": "下架币：Bybit(合约 12-17 17:00 剩5h47m)",
                "detail": "本路线含下架所：Bybit(合约 12-17 17:00 剩5h47m) | 公告：PNUTUSDT 下架",
            }
        ],
    }
    p_delist = render_semi_signal_pingdeck_payload(sig_delist, is_dismiss=True, now_ms=dismiss_ms)
    assert p_delist["dismiss"] is True
    assert p_delist["priority"] == "info"
    assert p_delist["title"] == "[已撤旧] ⚠️【下架币】PNUTUSDT 价差脉冲"
    assert p_delist["body"].startswith("⚠️ 下架币：Bybit(合约 12-17 17:00 剩5h47m)｜该半自动机会已失效")
    assert "首报 11:12:49" in p_delist["body"]
    assert p_delist["card"]["theme"] == "gray"
    assert "status" not in p_delist["card"]
    assert p_delist["card"]["tags"] == [
        {"text": "下架币", "color": "red"},
        {"text": "已撤旧", "color": "gray"},
    ]
    assert p_delist["card"]["fields"][0]["label"] == "⚠️ 下架提醒"
    assert p_delist["card"]["fields"][0]["tone"] == "danger"
    assert "Bybit(合约 12-17 17:00 剩5h47m)" in p_delist["card"]["fields"][0]["value"]
    assert p_delist["card"]["fields"][1]["label"] == "撤旧原因"
    assert p_delist["card"]["fields"][2]["label"] == "首报时间"

    # 2) 非下架币撤旧：保持原样不引入多余前缀或标签
    sig_normal = {**base_sig, "symbol": "NOTUSDT", "red_flags": []}
    p_normal = render_semi_signal_pingdeck_payload(sig_normal, is_dismiss=True, now_ms=dismiss_ms)
    assert p_normal["title"] == "[已撤旧] NOTUSDT 价差脉冲"
    assert p_normal["card"]["tags"] == [{"text": "已撤旧", "color": "gray"}]
    assert p_normal["card"]["fields"][0]["label"] == "撤旧原因"
    assert not p_normal["body"].startswith("⚠️")

    # 3) 脏 red_flags 元素与非字符串 dismiss_reason 均不抛错
    sig_dirty = {**base_sig, "symbol": "NOTUSDT", "red_flags": [None, "bad-flag"], "dismiss_reason": 503}
    p_dirty_dis = render_semi_signal_pingdeck_payload(sig_dirty, is_dismiss=True, now_ms=dismiss_ms)
    assert "503" in p_dirty_dis["body"]
    p_dirty_act = render_semi_signal_pingdeck_payload(sig_dirty, is_dismiss=False, now_ms=dismiss_ms)
    assert p_dirty_act["dismiss"] is not True if "dismiss" in p_dirty_act else True


def test_delisting_context_recovers_legacy_hyperliquid_vote_announcement_without_symbols() -> None:
    """历史已入库的 Hyperliquid 投票下架公告（symbols=[]、event_time=None）也能即时命中并解析时间与合约范围。"""
    from app.models.announcement import AnnouncementKind, ExchangeAnnouncement
    from app.services.delisting_context import DelistingContextIndex

    now = datetime(2026, 12, 17, 3, 12, 0, tzinfo=UTC)  # 北京时间 11:12
    hl_legacy = ExchangeAnnouncement(
        exchange="hyperliquid",
        source="hyperliquid-official-announcements",
        announcement_id="609",
        title="Validators will vote on whether to delist PNUT around 9:00 UTC on 17 December.",
        url="https://t.me/hyperliquid_announcements/609",
        kind=AnnouncementKind.DELISTING,
        market_type=None,
        symbols=[],
        summary=(
            "Validators will vote on whether to delist PNUT around 9:00 UTC on 17 December.\n\n"
            "If validators vote to delist an asset, the perps will settle to the 1 hour time weighted spot oracle price."
        ),
        published_at=datetime(2026, 12, 16, 17, 10, 55, tzinfo=UTC),
        event_time=None,
        fetched_at=datetime(2026, 12, 16, 17, 11, 0, tzinfo=UTC),
    )
    hl_kpepe = ExchangeAnnouncement(
        exchange="hyperliquid",
        source="hyperliquid-official-announcements",
        announcement_id="610",
        title="Validators will vote on whether to delist kPEPE on 17 December at 9:00 UTC.",
        url="https://t.me/hyperliquid_announcements/610",
        kind=AnnouncementKind.DELISTING,
        market_type=None,
        symbols=[],
        summary="The perps will settle before voting.",
        published_at=datetime(2026, 12, 16, 17, 10, 55, tzinfo=UTC),
        event_time=None,
        fetched_at=datetime(2026, 12, 16, 17, 11, 0, tzinfo=UTC),
    )
    hl_rejected = ExchangeAnnouncement(
        exchange="hyperliquid",
        source="hyperliquid-official-announcements",
        announcement_id="611",
        title="Validators voted not to delist DOGE.",
        url="https://t.me/hyperliquid_announcements/611",
        kind=AnnouncementKind.DELISTING,
        market_type=None,
        symbols=[],
        published_at=datetime(2026, 12, 16, 18, 0, 0, tzinfo=UTC),
        event_time=None,
        fetched_at=datetime(2026, 12, 16, 18, 1, 0, tzinfo=UTC),
    )
    hl_hip3 = ExchangeAnnouncement(
        exchange="hyperliquid",
        source="hyperliquid-official-announcements",
        announcement_id="612",
        title="Validators will vote on whether to delist xyz:GOLD around 9:00 UTC on 17 December.",
        url="https://t.me/hyperliquid_announcements/612",
        kind=AnnouncementKind.DELISTING,
        market_type=None,
        symbols=[],
        published_at=datetime(2026, 12, 16, 18, 0, 0, tzinfo=UTC),
        event_time=None,
        fetched_at=datetime(2026, 12, 16, 18, 1, 0, tzinfo=UTC),
    )

    idx = DelistingContextIndex()
    idx.load_announcements([hl_legacy, hl_kpepe, hl_rejected, hl_hip3], now=now)

    flag_pnut = idx.build_red_flag(
        "PNUTUSDT",
        buy_exchange="hyperliquid",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        buy_raw_symbol="PNUT",
        sell_raw_symbol="PNUTUSDT",
        now=now,
    )
    assert flag_pnut is not None
    assert flag_pnut["on_route_leg"] is True
    assert "Hyperliquid(合约 12-17 17:00 剩5h48m)" in flag_pnut["title"]
    assert flag_pnut["earliest_event_time"] == "2026-12-17T09:00:00+00:00"

    flag_pepe = idx.build_red_flag(
        "1000PEPEUSDT",
        buy_exchange="binance",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        now=now,
    )
    assert flag_pepe is not None
    assert "Hyperliquid" in flag_pepe["title"]

    assert idx.build_red_flag("DOGEUSDT", buy_exchange="hyperliquid", sell_exchange="bybit", now=now) is None
    assert idx.build_red_flag("GOLDUSDT", buy_exchange="hyperliquid", sell_exchange="bybit", now=now) is None

    # 已有 symbols 但缺 event_time 的 HL 行（如镜像源）同样补齐下架倒计时
    hl_sym_only = ExchangeAnnouncement(
        exchange="hyperliquid",
        source="eqn",
        announcement_id="eqn-609",
        title="Validators will vote on whether to delist 1INCH around 9:00 UTC on Dec. 17th.",
        url="https://example.com/609",
        kind=AnnouncementKind.DELISTING,
        market_type="futures",
        symbols=["1INCH"],
        summary="The perps will settle before voting.",
        published_at=datetime(2026, 12, 16, 17, 10, 55, tzinfo=UTC),
        event_time=None,
        fetched_at=datetime(2026, 12, 16, 17, 11, 0, tzinfo=UTC),
    )
    idx2 = DelistingContextIndex()
    idx2.load_announcements([hl_sym_only], now=now)
    flag_1inch = idx2.build_red_flag(
        "1INCHUSDT",
        buy_exchange="hyperliquid",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        now=now,
    )
    assert flag_1inch is not None
    assert flag_1inch["earliest_event_time"] == "2026-12-17T09:00:00+00:00"
    assert "12-17 17:00 剩5h48m" in flag_1inch["title"]

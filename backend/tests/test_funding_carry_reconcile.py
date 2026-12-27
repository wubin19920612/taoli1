import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.db.database import connect_database
from app.db.repositories import AnnouncementRepository, SettingsRepository
from app.db.schema import initialize_schema
from app.models.funding_arbitrage import FundingArbitrageSettings
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import FeeSettings, RiskSettings
from app.services.arb_regime_analyzer import RollingPremiumFundingMemory
from app.services.event_intel_context import EventIntelContextReader
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    signal_key_for_route,
)
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


def _mk_future(
    exchange: str,
    symbol: str,
    *,
    bid: float,
    ask: float,
    funding_rate_pct: float,
    funding_interval_hours: int = 1,
    next_time: datetime,
    now: datetime,
    premium_index_pct: float | None = None,
    funding_cap_pct: float | None = None,
    funding_floor_pct: float | None = None,
    raw_symbol: str | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        exchange=exchange,
        market_type=MarketType.FUTURE,
        bid=bid,
        ask=ask,
        bid_size=500.0,
        ask_size=500.0,
        volume_24h_usdt=5_000_000.0,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=next_time,
        mark_price=(bid + ask) / 2.0,
        index_price=(bid + ask) / 2.0,
        premium_index_pct=premium_index_pct,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        timestamp=now,
        raw_symbol=raw_symbol or symbol,
    )


def _mk_active_fc_candidate(
    *,
    signal_id: str,
    symbol: str,
    buy_exchange: str,
    sell_exchange: str,
    now: datetime,
    settle_time: datetime,
    net_edge_pct: float = 0.30,
    buy_rate: float = -0.55,
    sell_rate: float = 0.01,
    score: float = 74.0,
) -> SemiAutoSignalCandidate:
    now_ms = int(now.timestamp() * 1000)
    epoch = str(int(settle_time.timestamp()) // 3600)
    return SemiAutoSignalCandidate(
        signal_id=signal_id,
        signal_key=signal_key_for_route(
            "FUNDING_CARRY",
            "FF",
            symbol,
            buy_exchange,
            "future",
            sell_exchange,
            "future",
            epoch_tag=epoch,
        ),
        strategy_type="FUNDING_CARRY",
        tier="ACTIONABLE",
        symbol=symbol,
        pair_type="FF",
        route={
            "symbol": symbol,
            "pair_type": "FF",
            "buy_exchange": buy_exchange,
            "buy_market_type": "future",
            "buy_raw_symbol": symbol,
            "sell_exchange": sell_exchange,
            "sell_market_type": "future",
            "sell_raw_symbol": symbol,
        },
        metrics={
            "open_spread_pct": 0.02,
            "close_spread_pct": 0.02,
            "net_edge_pct": net_edge_pct,
            "conservative_net_edge_pct": net_edge_pct,
            "immediate_settlement_net_cashflow_pct": sell_rate - buy_rate,
            "buy_funding_rate_pct": buy_rate,
            "sell_funding_rate_pct": sell_rate,
            "alt_routes": [{"symbol": symbol, "buy_exchange": "okx"}],
        },
        red_flags=(),
        score=score,
        expires_at_ms=int(settle_time.timestamp() * 1000) - 300_000,
        created_at_ms=now_ms - 60_000,
    )


@pytest.mark.asyncio
async def test_funding_carry_reconcile_dismisses_after_consecutive_pnl_drops(tmp_path) -> None:
    t0 = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "fc_drop.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        cand = _mk_active_fc_candidate(
            signal_id="fc-dram-1",
            symbol="DRAMUSDT",
            buy_exchange="lighter",
            sell_exchange="bitget",
            now=t0,
            settle_time=settle,
            net_edge_pct=0.28,
        )
        await repo.upsert_actionable(cand, now_ms=int(t0.timestamp() * 1000))
        await repo.record_delivery_outcome(
            "fc-dram-1",
            expected_state="pending_push",
            ok=True,
            retryable=False,
            now_ms=int(t0.timestamp() * 1000),
        )

        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(
                funding_min_conservative_pnl_pct=0.15,
                invalidation_confirm_ticks=3,
            ),
        )
        # Lighter 修复 ÷8 后真实 1h 费率仅 -0.011%，扣往返费 0.20% 后净收益明显跌破 0.15%
        dropped_mkts = [
            _mk_future("lighter", "DRAMUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.011, funding_interval_hours=1, next_time=settle, now=t0),
            _mk_future("bitget", "DRAMUSDT", bid=100.02, ask=100.04, funding_rate_pct=0.005, funding_interval_hours=1, next_time=settle, now=t0),
        ]
        f_settings = FundingArbitrageSettings()
        fees = FeeSettings()

        # 第 1 拍：防抖暂不撤旧，但实时净值应立刻刷新避免左侧继续显示旧 +0.28%
        assert await engine.reconcile_active_signals(
            [], markets=dropped_mkts, risk_settings=RiskSettings(),
            funding_settings=f_settings, fee_settings=fees, now=t0 + timedelta(seconds=5),
        ) == 0
        rec1 = await repo.get("fc-dram-1")
        assert rec1 is not None
        assert rec1["status"] == "ACTIVE"
        assert rec1["source_version"] == 1
        assert rec1["delivery_state"] == "active_pushed"
        assert rec1["metrics"]["net_edge_pct"] < 0.0
        assert rec1["metrics"]["alt_routes"] == [{"symbol": "DRAMUSDT", "buy_exchange": "okx"}]

        # 第 2 拍：仍处于防抖确认中
        assert await engine.reconcile_active_signals(
            [], markets=dropped_mkts, risk_settings=RiskSettings(),
            funding_settings=f_settings, fee_settings=fees, now=t0 + timedelta(seconds=10),
        ) == 0
        # 第 3 拍：达到 confirm_ticks=3，正式撤旧并进入 pending_dismiss
        assert await engine.reconcile_active_signals(
            [], markets=dropped_mkts, risk_settings=RiskSettings(),
            funding_settings=f_settings, fee_settings=fees, now=t0 + timedelta(seconds=15),
        ) == 1
        rec3 = await repo.get("fc-dram-1")
        assert rec3 is not None
        assert rec3["status"] == "INVALIDATED"
        assert rec3["delivery_state"] == "pending_dismiss"
        assert "资费净收益回落" in rec3["dismiss_reason"]
        assert "连续 3 拍" in rec3["dismiss_reason"]
        assert "fc-dram-1" not in engine._funding_drop_streaks
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_funding_carry_reconcile_single_tick_dip_recovers_without_dismiss(tmp_path) -> None:
    t0 = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "fc_recover.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        cand = _mk_active_fc_candidate(
            signal_id="fc-rec-1",
            symbol="SOXLUSDT",
            buy_exchange="lighter",
            sell_exchange="bitget",
            now=t0,
            settle_time=settle,
            net_edge_pct=0.35,
        )
        await repo.upsert_actionable(cand, now_ms=int(t0.timestamp() * 1000))
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(
                funding_min_conservative_pnl_pct=0.15,
                invalidation_confirm_ticks=3,
            ),
        )
        dipped = [
            _mk_future("lighter", "SOXLUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.10, next_time=settle, now=t0),
            _mk_future("bitget", "SOXLUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0, next_time=settle, now=t0),
        ]
        healthy = [
            _mk_future("lighter", "SOXLUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.55, next_time=settle, now=t0),
            _mk_future("bitget", "SOXLUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0, next_time=settle, now=t0),
        ]
        # 连续 2 拍回落 -> 恢复健康 -> 再回落 2 拍，全程不应误撤
        for sec in (5, 10):
            assert await engine.reconcile_active_signals([], markets=dipped, now=t0 + timedelta(seconds=sec)) == 0
        assert engine._funding_drop_streaks["fc-rec-1"][1] == 2
        assert await engine.reconcile_active_signals([], markets=healthy, now=t0 + timedelta(seconds=15)) == 0
        assert "fc-rec-1" not in engine._funding_drop_streaks
        for sec in (20, 25):
            assert await engine.reconcile_active_signals([], markets=dipped, now=t0 + timedelta(seconds=sec)) == 0
        rec = await repo.get("fc-rec-1")
        assert rec is not None and rec["status"] == "ACTIVE"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_funding_carry_reconcile_reversed_funding_does_not_flip_and_dismisses(tmp_path) -> None:
    t0 = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "fc_rev.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        cand = _mk_active_fc_candidate(
            signal_id="fc-rev-1",
            symbol="SKHYUSDT",
            buy_exchange="lighter",
            sell_exchange="gate",
            now=t0,
            settle_time=settle,
        )
        await repo.upsert_actionable(cand, now_ms=int(t0.timestamp() * 1000))
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(
                funding_min_conservative_pnl_pct=0.15,
                invalidation_confirm_ticks=2,
            ),
        )
        # 费率彻底反号（原多腿 lighter 变为高正费率 +0.80%，若误翻向会看似很赚，锁定原方向则直接负净入账）
        reversed_mkts = [
            _mk_future("lighter", "SKHYUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.80, next_time=settle, now=t0),
            _mk_future("gate", "SKHYUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.01, next_time=settle, now=t0),
        ]
        assert await engine.reconcile_active_signals([], markets=reversed_mkts, now=t0 + timedelta(seconds=5)) == 0
        assert await engine.reconcile_active_signals([], markets=reversed_mkts, now=t0 + timedelta(seconds=10)) == 1
        rec = await repo.get("fc-rev-1")
        assert rec is not None
        assert rec["status"] == "INVALIDATED"
        assert "最近一次结算净入账" in rec["dismiss_reason"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_funding_carry_reconcile_refreshes_metrics_silently_and_throttles_writes(tmp_path) -> None:
    t0 = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "fc_refresh.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        cand = _mk_active_fc_candidate(
            signal_id="fc-ref-1",
            symbol="MSTRUSDT",
            buy_exchange="lighter",
            sell_exchange="bitget",
            now=t0,
            settle_time=settle,
            net_edge_pct=0.55,
            buy_rate=-0.80,
            sell_rate=0.01,
            score=94.0,
        )
        t0_ms = int(t0.timestamp() * 1000)
        await repo.upsert_actionable(cand, now_ms=t0_ms)
        await repo.record_delivery_outcome(
            "fc-ref-1",
            expected_state="pending_push",
            ok=True,
            retryable=False,
            now_ms=t0_ms,
        )
        before = await repo.get("fc-ref-1")
        assert before is not None

        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(funding_min_conservative_pnl_pct=0.15),
        )
        # 仍 >= 0.15% 门槛，但从 +0.55% 明显回落到 ~+0.25%
        lower_healthy = [
            _mk_future("lighter", "MSTRUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.50, next_time=settle, now=t0),
            _mk_future("bitget", "MSTRUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.01, next_time=settle, now=t0),
        ]
        t1 = t0 + timedelta(seconds=5)
        assert await engine.reconcile_active_signals([], markets=lower_healthy, now=t1) == 0
        after1 = await repo.get("fc-ref-1")
        assert after1 is not None
        assert after1["status"] == "ACTIVE"
        assert after1["source_version"] == before["source_version"] == 1
        assert after1["delivery_state"] == "active_pushed"
        assert after1["expires_at_ms"] == before["expires_at_ms"]
        # Huice v2.3 m03 实盘费率表下 lighter 为 0-fee（仅 bitget 5.2bp×2=0.104%），0.51 - 0.104 - 0.05 ≈ +0.356%，仍明显低于原 +0.55%
        assert 0.30 <= after1["metrics"]["net_edge_pct"] <= 0.40
        assert after1["metrics"]["buy_funding_rate_pct"] == pytest.approx(-0.50)
        assert after1["metrics"]["alt_routes"] == [{"symbol": "MSTRUSDT", "buy_exchange": "okx"}]
        async with db.execute("SELECT metrics_json FROM semi_signals WHERE signal_id = ?", ("fc-ref-1",)) as cur:
            raw_row = await cur.fetchone()
        assert raw_row is not None
        raw_metrics = json.loads(raw_row["metrics_json"])
        assert raw_metrics["_active_on_pingdeck"] is True
        assert raw_metrics["_last_pushed_net_edge_pct"] == pytest.approx(0.55)
        assert after1["updated_at_ms"] == int(t1.timestamp() * 1000)

        # 下一拍（5s 后）相同行情不触发无谓 SQLite 写盘（节流生效）
        t2 = t0 + timedelta(seconds=10)
        assert await engine.reconcile_active_signals([], markets=lower_healthy, now=t2) == 0
        after2 = await repo.get("fc-ref-1")
        assert after2 is not None
        assert after2["updated_at_ms"] == after1["updated_at_ms"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_funding_carry_reconcile_respects_top_of_hour_reset_guard(tmp_path) -> None:
    t_reset = datetime(2026, 12, 20, 9, 2, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()
    # 08:52 历史：okx 多腿深度负费率 -0.90%（溢价 -1.5%），bybit 空腿 0.0%（溢价 0.0%）
    prev_mkts = [
        _mk_future(
            "okx", "GUARDUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.90,
            funding_interval_hours=1, next_time=settle, now=t_reset - timedelta(minutes=10),
            premium_index_pct=-1.5, funding_cap_pct=2.0, funding_floor_pct=-2.0,
        ),
        _mk_future(
            "bybit", "GUARDUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0,
            funding_interval_hours=1, next_time=settle, now=t_reset - timedelta(minutes=10),
            premium_index_pct=0.0, funding_cap_pct=2.0, funding_floor_pct=-2.0,
        ),
    ]
    mem.observe_markets(prev_mkts, now=t_reset - timedelta(minutes=10))
    # 09:02 刚过整点：okx 表面费率瞬间归零 -0.01%，但溢价仍 -1.5%，应触发 reset_suspected 防抖保底不误撤
    cur_mkts = [
        _mk_future(
            "okx", "GUARDUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.01,
            funding_interval_hours=1, next_time=settle, now=t_reset,
            premium_index_pct=-1.5, funding_cap_pct=2.0, funding_floor_pct=-2.0,
        ),
        _mk_future(
            "bybit", "GUARDUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0,
            funding_interval_hours=1, next_time=settle, now=t_reset,
            premium_index_pct=0.0, funding_cap_pct=2.0, funding_floor_pct=-2.0,
        ),
    ]
    db = await connect_database(str(tmp_path / "fc_guard.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        cand = _mk_active_fc_candidate(
            signal_id="fc-guard-1",
            symbol="GUARDUSDT",
            buy_exchange="okx",
            sell_exchange="bybit",
            now=t_reset,
            settle_time=settle,
            net_edge_pct=0.60,
            buy_rate=-0.90,
            sell_rate=0.0,
        )
        await repo.upsert_actionable(cand, now_ms=int(t_reset.timestamp() * 1000))
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            premium_funding_memory=mem,
            thresholds=SemiSignalThresholds(
                funding_min_conservative_pnl_pct=0.15,
                invalidation_confirm_ticks=1,
            ),
        )
        assert await engine.reconcile_active_signals([], markets=cur_mkts, now=t_reset) == 0
        rec = await repo.get("fc-guard-1")
        assert rec is not None and rec["status"] == "ACTIVE"
        assert rec["metrics"].get("buy_funding_reset_suspected") is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_funding_carry_reconcile_missing_or_invalid_book_dismisses_cleanly(tmp_path) -> None:
    t0 = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "fc_miss.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        cand = _mk_active_fc_candidate(
            signal_id="fc-miss-1",
            symbol="GONEUSDT",
            buy_exchange="lighter",
            sell_exchange="bitget",
            now=t0,
            settle_time=settle,
        )
        await repo.upsert_actionable(cand, now_ms=int(t0.timestamp() * 1000))
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=2),
        )
        good_long = _mk_future("lighter", "GONEUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.50, next_time=settle, now=t0)
        bad_long = MarketSnapshot.model_construct(**{**good_long.model_dump(), "bid": 0.0, "ask": 0.0})
        bad_book_mkts = [
            bad_long,
            _mk_future("bitget", "GONEUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0, next_time=settle, now=t0),
        ]
        assert await engine.reconcile_active_signals([], markets=bad_book_mkts, now=t0 + timedelta(seconds=5)) == 0
        assert await engine.reconcile_active_signals([], markets=[], now=t0 + timedelta(seconds=10)) == 1
        rec = await repo.get("fc-miss-1")
        assert rec is not None and rec["status"] == "INVALIDATED"
        assert "行情缺失或盘口失效" in rec["dismiss_reason"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_funding_carry_evaluate_and_reconcile_share_fee_settings(tmp_path) -> None:
    t0 = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "fc_e2e_fee.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(
                funding_min_conservative_pnl_pct=0.15,
                invalidation_confirm_ticks=1,
            ),
        )
        # 净息差 0.45%，默认往返 Taker 0.20% + 滑点 0.05% + ADL 罚分后净值约 ~0.19% >= 0.15%
        mkts = [
            _mk_future("lighter", "DRAMUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.45, next_time=settle, now=t0),
            _mk_future("bitget", "DRAMUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0, next_time=settle, now=t0),
        ]
        f_settings = FundingArbitrageSettings()
        default_fees = FeeSettings()

        emitted = await engine.evaluate_funding_opportunities(
            mkts, RiskSettings(), funding_settings=f_settings, fee_settings=default_fees, now=t0
        )
        assert len(emitted) == 1
        sig_id = emitted[0].signal_id

        # 同口径 FeeSettings 巡检不会误撤刚入库信号
        assert await engine.reconcile_active_signals(
            [], markets=mkts, risk_settings=RiskSettings(),
            funding_settings=f_settings, fee_settings=default_fees, now=t0 + timedelta(seconds=5),
        ) == 0

        # 当手续费提高至单边 0.10%（往返 0.40%）时，净值跌破 0.15% 立刻按 confirm_ticks=1 撤旧
        higher_fees = FeeSettings(future_fee_pct=0.10)
        assert await engine.reconcile_active_signals(
            [], markets=mkts, risk_settings=RiskSettings(),
            funding_settings=f_settings, fee_settings=higher_fees, now=t0 + timedelta(seconds=10),
        ) == 1
        rec = await repo.get(sig_id)
        assert rec is not None and rec["status"] == "INVALIDATED"
    finally:
        await db.close()


def test_find_route_market_strict_raw_symbol_and_hl_main_dex_normalization() -> None:
    now = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = now + timedelta(minutes=45)
    hl_main = _mk_future(
        "hyperliquid", "HOODUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.50, next_time=settle, now=now, raw_symbol="HOOD"
    ).model_copy(update={"dex": None})
    hl_xyz = _mk_future(
        "hyperliquid", "HOODUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.10, next_time=settle, now=now, raw_symbol="xyz:HOOD"
    ).model_copy(update={"dex": "xyz"})

    # route.hl_dex="main" 必须精确匹配快照 dex=None 的主站合约，不误判缺失
    matched_main = SemiSignalEngine._find_route_market(
        [hl_main, hl_xyz],
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        raw_symbol="hood",
        hl_dex="main",
    )
    assert matched_main is hl_main

    # 指定 raw_symbol="xyz:HOOD" 但目标子 DEX 断流缺失时，绝不可 fallback 串配主站合约
    missing_xyz = SemiSignalEngine._find_route_market(
        [hl_main],
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        raw_symbol="xyz:HOOD",
        hl_dex="xyz",
    )
    assert missing_xyz is None

    # 非 HL 交易所若显式指定 raw_symbol 缺失，也不得串配同所另一 raw_symbol
    other_raw = _mk_future(
        "bitget", "HOODUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.50, next_time=settle, now=now, raw_symbol="HOOD_ALT"
    )
    assert (
        SemiSignalEngine._find_route_market(
            [other_raw],
            exchange="bitget",
            market_type=MarketType.FUTURE,
            raw_symbol="HOODUSDT",
        )
        is None
    )


@pytest.mark.asyncio
async def test_funding_carry_pending_push_not_polluted_during_drop_debounce(tmp_path) -> None:
    t0 = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "fc_pending_push.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        cand = _mk_active_fc_candidate(
            signal_id="fc-pp-1",
            symbol="PPUSDT",
            buy_exchange="lighter",
            sell_exchange="bitget",
            now=t0,
            settle_time=settle,
            net_edge_pct=0.32,
        )
        # 仅 upsert，保持 delivery_state == 'pending_push'（模拟尚未送达/重试中）
        await repo.upsert_actionable(cand, now_ms=int(t0.timestamp() * 1000))
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(
                funding_min_conservative_pnl_pct=0.15,
                invalidation_confirm_ticks=2,
            ),
        )
        dropped = [
            _mk_future("lighter", "PPUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.01, next_time=settle, now=t0),
            _mk_future("bitget", "PPUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0, next_time=settle, now=t0),
        ]
        # 第 1 拍防抖期间严禁把负净值写回 pending_push 行
        assert await engine.reconcile_active_signals([], markets=dropped, now=t0 + timedelta(seconds=5)) == 0
        rec1 = await repo.get("fc-pp-1")
        assert rec1 is not None
        assert rec1["delivery_state"] == "pending_push"
        assert rec1["metrics"]["net_edge_pct"] == pytest.approx(0.32)
        # 第 2 拍确认后正常失效撤旧（未曾送达 PingDeck，直接 dismissed）
        assert await engine.reconcile_active_signals([], markets=dropped, now=t0 + timedelta(seconds=10)) == 1
        rec2 = await repo.get("fc-pp-1")
        assert rec2 is not None
        assert rec2["status"] == "INVALIDATED"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_evaluate_funding_rechecks_risk_gates_after_reset_guard_recalc(tmp_path) -> None:
    t_reset = datetime(2026, 12, 20, 9, 2, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    mem = RollingPremiumFundingMemory()
    # 历史：买腿 okx -1.60%，卖腿 bybit -0.60%（溢价 -1.5%）
    prev_mkts = [
        _mk_future(
            "okx", "GATEUSDT", bid=100.5, ask=100.5, funding_rate_pct=-1.60,
            funding_interval_hours=1, next_time=settle, now=t_reset - timedelta(minutes=10),
            premium_index_pct=-2.0, funding_cap_pct=2.0, funding_floor_pct=-2.0,
        ),
        _mk_future(
            "bybit", "GATEUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.60,
            funding_interval_hours=1, next_time=settle, now=t_reset - timedelta(minutes=10),
            premium_index_pct=-1.5, funding_cap_pct=2.0, funding_floor_pct=-2.0,
        ),
    ]
    mem.observe_markets(prev_mkts, now=t_reset - timedelta(minutes=10))
    # 09:02 刚过整点：卖腿 bybit 表面费率重置归零 0.0%（表面 next_edge=1.60%，reward/risk=1.66x >= 1.0x -> ENTER）
    # 但命中 sell_leg.reset_suspected 重算恢复 -0.60% 后：net_pnl 约 +0.23% >= 0.15%，却因 adverse_basis=0.50% 触发 POOR_REWARD_RISK(0.46x < 1.0x)
    cur_mkts = [
        _mk_future(
            "okx", "GATEUSDT", bid=100.5, ask=100.5, funding_rate_pct=-1.60,
            funding_interval_hours=1, next_time=settle, now=t_reset,
            premium_index_pct=-2.0, funding_cap_pct=2.0, funding_floor_pct=-2.0,
        ),
        _mk_future(
            "bybit", "GATEUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0,
            funding_interval_hours=1, next_time=settle, now=t_reset,
            premium_index_pct=-1.5, funding_cap_pct=2.0, funding_floor_pct=-2.0,
        ),
    ]
    db = await connect_database(str(tmp_path / "fc_gate_recheck.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            premium_funding_memory=mem,
        )
        emitted = await engine.evaluate_funding_opportunities(
            cur_mkts,
            RiskSettings(),
            funding_settings=FundingArbitrageSettings(),
            fee_settings=FeeSettings(),
            now=t_reset,
        )
        assert emitted == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_funding_carry_reconcile_dismisses_stale_or_crossed_book(tmp_path) -> None:
    t0 = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "fc_stale.db"))
    try:
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        for sid, sym in (("fc-stale-1", "STALEUSDT"), ("fc-cross-1", "CROSSUSDT")):
            await repo.upsert_actionable(
                _mk_active_fc_candidate(
                    signal_id=sid,
                    symbol=sym,
                    buy_exchange="lighter",
                    sell_exchange="bitget",
                    now=t0,
                    settle_time=settle,
                ),
                now_ms=int(t0.timestamp() * 1000),
            )
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=2),
        )
        # STALEUSDT：单腿断流超过 stale_after_seconds=30（已 60s 无更新），但旧费率仍很高 -0.80%
        stale_mkts = [
            _mk_future("lighter", "STALEUSDT", bid=100.0, ask=100.0, funding_rate_pct=-0.80, next_time=settle, now=t0 - timedelta(seconds=60)),
            _mk_future("bitget", "STALEUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0, next_time=settle, now=t0),
        ]
        # CROSSUSDT：单腿盘口倒挂 bid > ask
        crossed_mkts = [
            _mk_future("lighter", "CROSSUSDT", bid=101.0, ask=100.0, funding_rate_pct=-0.80, next_time=settle, now=t0),
            _mk_future("bitget", "CROSSUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0, next_time=settle, now=t0),
        ]
        risk = RiskSettings(stale_after_seconds=30)
        assert await engine.reconcile_active_signals([], markets=stale_mkts + crossed_mkts, risk_settings=risk, now=t0 + timedelta(seconds=5)) == 0
        assert await engine.reconcile_active_signals([], markets=stale_mkts + crossed_mkts, risk_settings=risk, now=t0 + timedelta(seconds=10)) == 2
        rec_stale = await repo.get("fc-stale-1")
        rec_cross = await repo.get("fc-cross-1")
        assert rec_stale is not None and rec_stale["status"] == "INVALIDATED" and "陈旧" in rec_stale["dismiss_reason"]
        assert rec_cross is not None and rec_cross["status"] == "INVALIDATED" and "盘口失效" in rec_cross["dismiss_reason"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_triage_dossier_uses_funding_settings_and_keeps_direction_when_reversed(tmp_path) -> None:
    now = datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC)
    settle = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    db = await connect_database(str(tmp_path / "dossier_fc.db"))
    try:
        await initialize_schema(db)
        settings_repo = SettingsRepository(db)
        await settings_repo.set_funding_arbitrage_settings(
            FundingArbitrageSettings(slippage_buffer_pct=0.25)
        )
        # 买 lighter（反号变成高正费率 +0.40%）-> 卖 bitget（0.0%），原方向结算必为负入账 -0.40%
        mkts = [
            _mk_future("lighter", "REVUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.40, next_time=settle, now=now),
            _mk_future("bitget", "REVUSDT", bid=100.0, ask=100.0, funding_rate_pct=0.0, next_time=settle, now=now),
        ]
        dossier_svc = TriageDossierService(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
        )
        app_state = SimpleNamespace(
            snapshot_store=SimpleNamespace(get_all_markets=lambda: mkts, get_opportunities=lambda: []),
            settings_repo=settings_repo,
            orderbook_validator=None,
            history_repo=None,
            announcement_repo=AnnouncementRepository(db),
            astro_client=None,
            fake_opportunity_scorer=None,
            market_collector=SimpleNamespace(fee_settings=FeeSettings(future_fee_pct=0.05)),
            binance_trading_schedule_cache=None,
            settings=SimpleNamespace(mobile_max_leverage=10),
        )
        spec = DossierRouteSpec(
            symbol="REVUSDT",
            pair_type="FF",
            buy_exchange="lighter",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="bitget",
            sell_market_type=MarketType.FUTURE,
            strategy_type="FUNDING_CARRY",
        )
        result = await dossier_svc.build_dossier(app_state, spec, now=now)
        imm = result["funding_and_events"]["immediate_settlement"]
        assert imm is not None
        assert imm["ok"] is False
        assert imm["immediate_net_cashflow_pct"] == pytest.approx(-0.40)
        # 验证自定义 slippage_buffer_pct=0.25 已生效：Huice v2.3 m03 下 lighter 为 0-fee（往返费 0.104%），-0.40 - 0.104 - 0.25 - adl < -0.75
        assert imm["conservative_expected_pnl_pct"] < -0.75
    finally:
        await db.close()

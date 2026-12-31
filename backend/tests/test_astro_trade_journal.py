"""Astro 实盘自动留档（astro_trade_journal）全链路单测与集成测试。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest
from auth_helpers import TEST_TOTP_SECRET

from app.core.config import Settings
from app.core.totp import totp_at
from app.db.database import connect_database
from app.db.repositories import MobileAlertRepository, MobilePinsRepository
from app.db.schema import initialize_schema
from app.main import create_app
from app.models.market import MarketSnapshot, MarketType
from app.models.mobile import MobileCard, MobileSummary
from app.runtime import cache_census
from app.services.astro_client import AstroClientError, AstroSdkClient, AstroSdkConfig
from app.services.astro_trade_journal import (
    HEARTBEAT_FLUSH_INTERVAL_MS,
    MAX_TRACKED_CARDS,
    AstroTradeJournalRepository,
    AstroTradeJournalService,
    build_symbol_filter_candidates,
)
from app.services.mobile_push import MobilePushService
from app.services.semi_signal_engine import SemiAutoSignalCandidate, SemiSignalRepository
from app.services.snapshot_store import SnapshotStore


def _make_card(
    *,
    card_id: str = "card-init-1",
    name: str = "INITUSDT",
    pair_type: str = "FF",
    buy_ex: str = "gc-gate",
    sell_ex: str = "bybit",
    symbol_a: str | None = "INITUSDT",
    symbol_b: str | None = "INITUSDT",
    raw_symbol_a: str | None = "INIT_USDT",
    raw_symbol_b: str | None = "INITUSDT",
    dex_a: str | None = None,
    dex_b: str | None = None,
    state: str = "running",
    qty_a: float = 0.0,
    qty_b: float = 0.0,
    avg_open_a: float | None = None,
    avg_open_b: float | None = None,
    notional_usdt: float | None = None,
    unrealized_usdt: float | None = None,
    astro_profit: float | None = None,
    realized_profit: float | None = None,
    open_spread_now: float | None = 2.5,
    close_spread_now: float | None = 2.7,
    open_condition: float | None = 2.0,
    close_condition: float | None = 0.2,
    leverage: int | None = 2,
    max_trade_usdt: float | None = 1000.0,
    funding_a: float | None = -0.25,
    funding_b: float | None = 0.12,
    funding_diff: float | None = 0.37,
    metric_error: str = "",
) -> MobileCard:
    holding = bool(qty_a or qty_b)
    leg_a = qty_a * avg_open_a if (qty_a and avg_open_a) else None
    leg_b = qty_b * avg_open_b if (qty_b and avg_open_b) else None
    eff_notional = (
        float(notional_usdt)
        if notional_usdt is not None
        else ((leg_a or 0.0) + (leg_b or 0.0))
    )
    return MobileCard(
        id=card_id,
        name=name,
        type=pair_type,
        buy_ex=buy_ex,
        sell_ex=sell_ex,
        symbol_a=symbol_a,
        symbol_b=symbol_b,
        raw_symbol_a=raw_symbol_a,
        raw_symbol_b=raw_symbol_b,
        dex_a=dex_a,
        dex_b=dex_b,
        enabled=state != "paused",
        disable_open=state == "open_disabled",
        disable_close=state == "close_disabled",
        state=state,  # type: ignore[arg-type]
        holding=holding,
        open_spread_now=open_spread_now,
        close_spread_now=close_spread_now,
        open_condition=open_condition,
        close_condition=close_condition,
        max_trade_usdt=max_trade_usdt,
        leverage=leverage,
        min_notional=50.0,
        max_notional=500.0,
        open_auto=open_condition is not None,
        close_auto=close_condition is not None,
        qty_a=qty_a,
        qty_b=qty_b,
        avg_open_a=avg_open_a,
        avg_open_b=avg_open_b,
        leg_a_notional=leg_a,
        leg_b_notional=leg_b,
        leg_imbalance=holding and (not qty_a or not qty_b),
        notional_usdt=eff_notional,
        unrealized_usdt=unrealized_usdt,
        astro_profit=astro_profit,
        realized_profit=realized_profit,
        funding_a=funding_a,
        funding_b=funding_b,
        funding_diff=funding_diff,
        funding_interval_h_a=4.0,
        funding_interval_h_b=1.0,
        next_funding_at_a=None,
        next_funding_at_b=None,
        metric_error=metric_error,
        quote_age_s=1.2,
    )


def _make_summary(
    cards: list[MobileCard],
    *,
    now: datetime,
    fetch_ok: bool = True,
    stale: bool = False,
) -> MobileSummary:
    obj = MobileSummary(
        updated_at=now,
        astro_cache_age_s=1.0 if fetch_ok else 60.0,
        stale=stale,
        cards=cards,
    )
    obj._astro_fetch_ok = fetch_ok
    return obj


async def _open_mobile_db(tmp_path, *, in_memory: bool):
    if in_memory:
        db = await connect_database(":memory:")
        await initialize_schema(db)
        return db, db
    db_path = str(tmp_path / "radar.db")
    main_db = await connect_database(db_path)
    await initialize_schema(main_db)
    mobile_db = await aiosqlite.connect(db_path, isolation_level=None, timeout=0.9)
    mobile_db.row_factory = aiosqlite.Row
    await mobile_db.execute("PRAGMA synchronous=NORMAL")
    await mobile_db.execute("PRAGMA temp_store=MEMORY")
    await mobile_db.execute("PRAGMA cache_size=-1024")
    return main_db, mobile_db


def _seed_init_store(now: datetime) -> SnapshotStore:
    store = SnapshotStore()
    m_gate = MarketSnapshot(
        exchange="gate",
        symbol="INITUSDT",
        base="INIT",
        raw_symbol="INIT_USDT",
        market_type=MarketType.FUTURE,
        bid=0.999,
        ask=1.000,
        mark_price=1.000,
        index_price=1.002,
        premium_index_pct=-0.20,
        funding_rate_pct=-0.25,
        funding_next_rate_pct=-0.10,
        funding_interval_hours=4,
        funding_next_time=now + timedelta(minutes=45),
        funding_cap_pct=2.0,
        funding_floor_pct=-2.0,
        volume_24h_usdt=12_000_000.0,
        timestamp=now,
    )
    m_bybit = MarketSnapshot(
        exchange="bybit",
        symbol="INITUSDT",
        base="INIT",
        raw_symbol="INITUSDT",
        market_type=MarketType.FUTURE,
        bid=1.028,
        ask=1.030,
        mark_price=1.029,
        index_price=1.018,
        premium_index_pct=1.08,
        funding_rate_pct=0.12,
        funding_next_rate_pct=0.15,
        funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=15),
        funding_cap_pct=5.0,
        funding_floor_pct=-5.0,
        volume_24h_usdt=25_000_000.0,
        timestamp=now,
    )
    store.set_all_markets([m_gate, m_bybit])
    store.set_markets([m_gate, m_bybit])
    return store


@pytest.mark.parametrize("in_memory", [False, True], ids=["file_autocommit", "memory_shared"])
async def test_full_lifecycle_sticky_frame_snapshot_signals_and_reopen(tmp_path, in_memory):
    main_db, mobile_db = await _open_mobile_db(tmp_path, in_memory=in_memory)
    try:
        clock = [datetime(2026, 12, 24, 1, 0, 0, tzinfo=UTC)]
        store = _seed_init_store(clock[0])
        semi_repo = SemiSignalRepository(main_db)
        now_ms = int(clock[0].timestamp() * 1000)
        await semi_repo.upsert_actionable(
            SemiAutoSignalCandidate(
                signal_id="sig-init-confluence-1",
                signal_key="FUNDING_CARRY:INITUSDT:FF:gate:future:main->bybit:future:main",
                strategy_type="FUNDING_CARRY",
                tier="ACTIONABLE",
                symbol="INITUSDT",
                pair_type="FF",
                route={
                    "symbol": "INITUSDT",
                    "pair_type": "FF",
                    "buy_exchange": "gate",
                    "buy_market_type": "future",
                    "sell_exchange": "bybit",
                    "sell_market_type": "future",
                },
                metrics={
                    "trigger_mode": "BASIS_FUNDING_CONFLUENCE",
                    "executable_open_pct": 2.76,
                },
                red_flags=({"code": "INDEX_ANCHOR_DIVERGENCE"},),
                score=52.3,
                expires_at_ms=now_ms + 900_000,
                created_at_ms=now_ms,
            ),
            now_ms=now_ms,
        )
        # 同币不同 HL DEX 信号不应误配为 exact_route
        await semi_repo.upsert_actionable(
            SemiAutoSignalCandidate(
                signal_id="sig-init-hl-io-2",
                signal_key="SPREAD_REVERSION:INITUSDT:FF:bitget:future:main->hyperliquid:future:io",
                strategy_type="SPREAD_REVERSION",
                tier="ACTIONABLE",
                symbol="INITUSDT",
                pair_type="FF",
                route={
                    "symbol": "INITUSDT",
                    "pair_type": "FF",
                    "buy_exchange": "bitget",
                    "buy_market_type": "future",
                    "sell_exchange": "hyperliquid",
                    "sell_market_type": "future",
                    "sell_hl_dex": "io",
                },
                metrics={"trigger_mode": "SPREAD_REVERSION", "executable_open_pct": 3.1},
                red_flags=(),
                score=88.0,
                expires_at_ms=now_ms + 900_000,
                created_at_ms=now_ms,
            ),
            now_ms=now_ms,
        )

        app_state = SimpleNamespace(
            snapshot_store=store,
            semi_signal_repo=semi_repo,
            settings_repo=None,
            premium_funding_memory=None,
            market_validation=None,
        )
        repo = AstroTradeJournalRepository(mobile_db)
        service = AstroTradeJournalService(repo, app_state, now_fn=lambda: clock[0])

        # Tick 0: 初始空仓基线（零落库）
        await service.observe_summary(_make_summary([_make_card()], now=clock[0]))
        res0 = await repo.query_journal()
        assert res0["total"] == 0

        # Tick 1: 单腿先成交 OPEN（仅 A 腿有均价，回退盘口价差）
        clock[0] += timedelta(seconds=10)
        await service.observe_summary(
            _make_summary(
                [
                    _make_card(
                        qty_a=100.0,
                        qty_b=0.0,
                        avg_open_a=1.000,
                        avg_open_b=None,
                        unrealized_usdt=-0.5,
                        open_spread_now=2.76,
                        close_spread_now=2.95,
                    )
                ],
                now=clock[0],
            )
        )
        res1 = await repo.query_journal(include_events=True)
        assert res1["total"] == 1 and res1["open_count"] == 1
        r1 = res1["items"][0]
        assert r1["status"] == "OPEN"
        assert r1["open_signal_strategy"] == "FUNDING_CARRY"
        assert r1["open_signal_trigger_mode"] == "BASIS_FUNDING_CONFLUENCE"
        assert r1["open_snapshot"]["open_spread_source"] == "OPEN_TICK_BOOK"
        assert r1["open_snapshot"]["leg_a"]["premium_pct"] == -0.2
        assert r1["open_snapshot"]["leg_b"]["premium_pct"] == 1.08
        assert r1["open_snapshot"]["pair_metrics"]["index_diff_pct"] is not None
        assert r1["open_snapshot"]["active_signals"][0]["match_level"] == "exact_route"
        assert [e["event_type"] for e in r1["events"]] == ["OPEN"]

        # Tick 2: B 腿补齐 + 加仓 ADD（补全 open_avg_b）
        clock[0] += timedelta(seconds=10)
        await service.observe_summary(
            _make_summary(
                [
                    _make_card(
                        qty_a=200.0,
                        qty_b=200.0,
                        avg_open_a=1.000,
                        avg_open_b=1.030,
                        unrealized_usdt=12.5,
                        open_spread_now=2.40,
                        close_spread_now=1.50,
                    )
                ],
                now=clock[0],
            )
        )

        # Tick 3: 稳态持仓 + 刷新更高浮盈（不写 DB）
        clock[0] += timedelta(seconds=10)
        await service.observe_summary(
            _make_summary(
                [
                    _make_card(
                        qty_a=200.0,
                        qty_b=200.0,
                        avg_open_a=1.000,
                        avg_open_b=1.030,
                        unrealized_usdt=18.8,
                        astro_profit=19.2,
                        open_spread_now=1.10,
                        close_spread_now=0.60,
                    )
                ],
                now=clock[0],
            )
        )

        # Tick 4: 平仓前 1 拍行情瞬时老化导致 unrealized_usdt/close_spread_now 为 None -> 粘性保留 18.8 / 0.60
        clock[0] += timedelta(seconds=10)
        await service.observe_summary(
            _make_summary(
                [
                    _make_card(
                        qty_a=200.0,
                        qty_b=200.0,
                        avg_open_a=1.000,
                        avg_open_b=1.030,
                        unrealized_usdt=None,
                        astro_profit=None,
                        open_spread_now=None,
                        close_spread_now=None,
                    )
                ],
                now=clock[0],
            )
        )

        # Tick 5: 减仓 REDUCE + 两腿调仓 REBALANCE
        clock[0] += timedelta(seconds=10)
        await service.observe_summary(
            _make_summary(
                [
                    _make_card(
                        qty_a=100.0,
                        qty_b=100.0,
                        avg_open_a=1.000,
                        avg_open_b=1.030,
                        unrealized_usdt=9.4,
                        open_spread_now=0.40,
                        close_spread_now=0.50,
                    )
                ],
                now=clock[0],
            )
        )
        clock[0] += timedelta(seconds=10)
        await service.observe_summary(
            _make_summary(
                [
                    _make_card(
                        qty_a=110.0,
                        qty_b=90.0,
                        avg_open_a=1.000,
                        avg_open_b=1.030,
                        unrealized_usdt=15.0,
                        open_spread_now=0.35,
                        close_spread_now=0.45,
                    )
                ],
                now=clock[0],
            )
        )

        # Tick 6: 彻底平仓 CLOSE（Astro 清零 avgOpen*/realizedProfit/unrealized_usdt）
        clock[0] += timedelta(seconds=10)
        await service.observe_summary(
            _make_summary(
                [
                    _make_card(
                        qty_a=0.0,
                        qty_b=0.0,
                        avg_open_a=None,
                        avg_open_b=None,
                        notional_usdt=0.0,
                        unrealized_usdt=None,
                        realized_profit=None,
                        open_spread_now=0.10,
                        close_spread_now=None,  # 连平仓当拍盘口都缺失 -> 应回退粘性最后一帧 0.45
                    )
                ],
                now=clock[0],
            )
        )
        res_closed = await repo.query_journal(include_events=True)
        assert res_closed["total"] == 1
        assert res_closed["open_count"] == 0 and res_closed["closed_count"] == 1
        rc = res_closed["items"][0]
        assert rc["status"] == "CLOSED"
        assert rc["close_reason"] == "FLAT"
        assert rc["open_avg_a"] == 1.0 and rc["open_avg_b"] == 1.03
        assert rc["add_count"] == 1 and rc["reduce_count"] == 1 and rc["fill_count"] == 5
        assert rc["est_pnl_usdt"] == pytest.approx(5.1219, abs=1e-4)
        assert rc["max_unrealized_usdt"] == pytest.approx(18.8)
        assert rc["close_spread_pct"] == pytest.approx(0.45)
        assert rc["close_snapshot"]["close_spread_source"] == "LAST_HOLDING_FRAME"
        assert rc["close_snapshot"]["est_pnl_source"] == "reduce_events_spread_sum"
        assert rc["est_spread_capture_pct"] == pytest.approx(2.525, abs=1e-3)
        assert [e["event_type"] for e in rc["events"]] == ["OPEN", "ADD", "REDUCE", "REBALANCE", "CLOSE"]

        # Tick 7: 同卡再次开仓（双腿齐全 -> 使用真实成交均价算开仓价差 AVG_OPEN_FILL）
        clock[0] += timedelta(seconds=10)
        await service.observe_summary(
            _make_summary(
                [
                    _make_card(
                        qty_a=50.0,
                        qty_b=50.0,
                        avg_open_a=1.000,
                        avg_open_b=1.020,
                        unrealized_usdt=0.8,
                        open_spread_now=0.50,  # 盘口已回落，但真实成交均价差为 +1.9802%
                        close_spread_now=0.60,
                    )
                ],
                now=clock[0],
            )
        )
        res_reopen = await repo.query_journal()
        assert res_reopen["total"] == 2
        assert res_reopen["open_count"] == 1 and res_reopen["closed_count"] == 1
        r2 = res_reopen["items"][0]
        assert r2["status"] == "OPEN"
        assert r2["open_snapshot"]["open_spread_source"] == "AVG_OPEN_FILL"
        assert r2["open_spread_pct"] == pytest.approx(1.9802, abs=1e-3)
        assert r2["open_snapshot"]["open_book_spread_pct"] == pytest.approx(0.50)

        # 验证 SAVEPOINT 执行完毕未滞留未决事务
        assert not mobile_db.in_transaction
    finally:
        if mobile_db is not main_db:
            await mobile_db.close()
        await main_db.close()


async def test_restart_five_scenarios_and_graceful_flush(tmp_path):
    main_db, mobile_db = await _open_mobile_db(tmp_path, in_memory=False)
    try:
        clock = [datetime(2026, 12, 24, 2, 0, 0, tzinfo=UTC)]
        repo = AstroTradeJournalRepository(mobile_db)
        svc1 = AstroTradeJournalService(repo, now_fn=lambda: clock[0])

        # 建立 4 张在途 OPEN 轮次：c1(保持不变但均价漂移), c2(停机期加仓), c3(停机期平仓), c4(停机期删卡)
        await svc1.observe_summary(
            _make_summary(
                [
                    _make_card(card_id="c1", name="AAA"),
                    _make_card(card_id="c2", name="BBB"),
                    _make_card(card_id="c3", name="CCC"),
                    _make_card(card_id="c4", name="DDD"),
                ],
                now=clock[0],
            )
        )
        clock[0] += timedelta(seconds=10)
        await svc1.observe_summary(
            _make_summary(
                [
                    _make_card(card_id="c1", name="AAA", qty_a=10, qty_b=10, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=1.0),
                    _make_card(card_id="c2", name="BBB", qty_a=10, qty_b=10, avg_open_a=2.0, avg_open_b=2.04, unrealized_usdt=2.0),
                    _make_card(card_id="c3", name="CCC", qty_a=10, qty_b=10, avg_open_a=3.0, avg_open_b=3.06, unrealized_usdt=3.0),
                    _make_card(card_id="c4", name="DDD", qty_a=10, qty_b=10, avg_open_a=4.0, avg_open_b=4.08, unrealized_usdt=4.0),
                ],
                now=clock[0],
            )
        )
        # 稳态刷高 c3 浮盈至 22.5 后优雅退出 flush
        clock[0] += timedelta(seconds=10)
        await svc1.observe_summary(
            _make_summary(
                [
                    _make_card(card_id="c1", name="AAA", qty_a=10, qty_b=10, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=1.5),
                    _make_card(card_id="c2", name="BBB", qty_a=10, qty_b=10, avg_open_a=2.0, avg_open_b=2.04, unrealized_usdt=2.5),
                    _make_card(card_id="c3", name="CCC", qty_a=10, qty_b=10, avg_open_a=3.0, avg_open_b=3.06, unrealized_usdt=22.5),
                    _make_card(card_id="c4", name="DDD", qty_a=10, qty_b=10, avg_open_a=4.0, avg_open_b=4.08, unrealized_usdt=4.5),
                ],
                now=clock[0],
            )
        )
        flushed = await svc1.flush_open_frames()
        assert flushed == 4

        # 模拟重启：全新 Service 实例
        clock[0] += timedelta(seconds=30)
        svc2 = AstroTradeJournalService(repo, now_fn=lambda: clock[0])
        await svc2.observe_summary(
            _make_summary(
                [
                    # c1: 同量但均价变了 -> 刷新 last_avg_open_a/b，不增新事件
                    _make_card(card_id="c1", name="AAA", qty_a=10, qty_b=10, avg_open_a=1.1, avg_open_b=1.12, unrealized_usdt=1.8),
                    # c2: 停机期加仓 -> 补记 ADD
                    _make_card(card_id="c2", name="BBB", qty_a=20, qty_b=20, avg_open_a=2.0, avg_open_b=2.04, unrealized_usdt=5.0),
                    # c3: 停机期已平仓 -> 收口 FLAT_DURING_RESTART 并继承 flush 后的 22.5 浮盈
                    _make_card(card_id="c3", name="CCC", qty_a=0, qty_b=0, close_spread_now=0.15),
                    # c4 缺失第 1 拍
                    # c5: 线上已有持仓且 DB 无记录 -> RECOVERED_ON_STARTUP
                    _make_card(card_id="c5", name="EEE", qty_a=5, qty_b=5, avg_open_a=10.0, avg_open_b=10.2, unrealized_usdt=1.0),
                    # c6: 空仓基线
                    _make_card(card_id="c6", name="FFF", qty_a=0, qty_b=0),
                ],
                now=clock[0],
            )
        )
        # c4 尚未满 2 拍缺失 -> 仍 OPEN
        r_c4 = (await repo.query_journal(card_id="c4"))["items"][0]
        assert r_c4["status"] == "OPEN"

        # 再来一拍 c4 仍缺失 -> 满 2 拍收口 CLOSED_DISAPPEARED
        clock[0] += timedelta(seconds=10)
        await svc2.observe_summary(
            _make_summary(
                [
                    _make_card(card_id="c1", name="AAA", qty_a=10, qty_b=10, avg_open_a=1.1, avg_open_b=1.12, unrealized_usdt=1.8),
                    _make_card(card_id="c2", name="BBB", qty_a=20, qty_b=20, avg_open_a=2.0, avg_open_b=2.04, unrealized_usdt=5.0),
                    _make_card(card_id="c5", name="EEE", qty_a=5, qty_b=5, avg_open_a=10.0, avg_open_b=10.2, unrealized_usdt=1.0),
                ],
                now=clock[0],
            )
        )

        all_res = await repo.query_journal(include_events=True)
        by_card = {item["card_id"]: item for item in all_res["items"]}
        assert all_res["total"] == 5
        assert all_res["open_count"] == 3
        assert all_res["closed_count"] == 1
        assert all_res["disappeared_count"] == 1
        assert by_card["c1"]["fill_count"] == 1 and by_card["c1"]["last_avg_open_a"] == pytest.approx(1.1)
        assert by_card["c2"]["add_count"] == 1 and by_card["c2"]["last_qty_a"] == 20.0
        assert by_card["c3"]["status"] == "CLOSED" and by_card["c3"]["close_reason"] == "FLAT_DURING_RESTART"
        assert by_card["c3"]["est_pnl_usdt"] == pytest.approx(22.5)
        assert by_card["c4"]["status"] == "CLOSED_DISAPPEARED" and by_card["c4"]["close_reason"] == "CARD_REMOVED"
        assert by_card["c5"]["open_source"] == "RECOVERED_ON_STARTUP"
        assert [e["event_type"] for e in by_card["c5"]["events"]] == ["RECOVERED_OPEN"]
        assert "c6" not in by_card
    finally:
        await mobile_db.close()
        await main_db.close()


async def test_fail_closed_empty_debounce_malformed_and_collector_defer(tmp_path):
    main_db, mobile_db = await _open_mobile_db(tmp_path, in_memory=False)
    try:
        clock = [datetime(2026, 12, 24, 3, 0, 0, tzinfo=UTC)]
        empty_store = SnapshotStore()
        repo = AstroTradeJournalRepository(mobile_db)
        svc = AstroTradeJournalService(
            repo,
            SimpleNamespace(snapshot_store=empty_store),
            now_fn=lambda: clock[0],
            wait_for_collector=True,
        )

        # 启动采集器宽限：前 2 拍 snapshot_store 为空直接跳过，第 3 拍强制初始化
        c_open = _make_card(card_id="c1", qty_a=10, qty_b=10, avg_open_a=1.0, avg_open_b=1.02)
        for _ in range(2):
            await svc.observe_summary(_make_summary([c_open], now=clock[0]))
            assert not svc._initialized
        await svc.observe_summary(_make_summary([c_open], now=clock[0]))
        assert svc._initialized
        assert (await repo.query_journal())["open_count"] == 1

        # fail-closed：未标记 _astro_fetch_ok 或 False 连续 5 拍空包绝不误平仓
        for _ in range(5):
            clock[0] += timedelta(seconds=10)
            await svc.observe_summary(_make_summary([], now=clock[0], fetch_ok=False, stale=True))
        assert (await repo.query_journal())["open_count"] == 1

        # metric_error="卡片数据格式异常" 连续 4 拍不应触发缺失收口
        for _ in range(4):
            clock[0] += timedelta(seconds=10)
            bad = _make_card(card_id="c1", qty_a=0, qty_b=0, metric_error="卡片数据格式异常")
            await svc.observe_summary(_make_summary([bad], now=clock[0], fetch_ok=True))
        assert (await repo.query_journal())["open_count"] == 1

        # 本拍全空列表要求连续 3 拍才收口（第 1、2 拍保持 OPEN）
        for step in range(1, 4):
            clock[0] += timedelta(seconds=10)
            await svc.observe_summary(_make_summary([], now=clock[0], fetch_ok=True))
            res = await repo.query_journal()
            if step < 3:
                assert res["open_count"] == 1
            else:
                assert res["open_count"] == 0 and res["disappeared_count"] == 1
    finally:
        await mobile_db.close()
        await main_db.close()


async def test_trigger_atomicity_idempotency_concurrent_mobile_db_and_heartbeat(tmp_path):
    main_db, mobile_db = await _open_mobile_db(tmp_path, in_memory=False)
    try:
        clock = [datetime(2026, 12, 24, 4, 0, 0, tzinfo=UTC)]
        repo = AstroTradeJournalRepository(mobile_db)
        svc = AstroTradeJournalService(repo, now_fn=lambda: clock[0])

        await svc.observe_summary(_make_summary([_make_card(card_id="c-atom")], now=clock[0]))

        # 1) 语句级触发器原子回滚：向 open_tx 传入非法 event_type 触发 astro_fill_events CHECK 失败 -> astro_trade_rounds 必须一并回滚无孤儿 OPEN
        now_ms = int(clock[0].timestamp() * 1000)
        with pytest.raises(sqlite3.IntegrityError):
            await repo.record_open_round_and_event(
                round_payload={
                    "round_id": "bad-round-1",
                    "card_id": "c-atom",
                    "card_name": "INITUSDT",
                    "pair_type": "FF",
                    "buy_ex": "gate",
                    "sell_ex": "bybit",
                    "symbol_a": "INITUSDT",
                    "symbol_b": "INITUSDT",
                    "open_source": "LIVE_OPEN",
                    "opened_at_ms": now_ms,
                    "open_signal_id": None,
                    "open_signal_strategy": None,
                    "open_signal_trigger_mode": None,
                    "open_avg_a": 1.0,
                    "open_avg_b": 1.02,
                    "peak_notional_usdt": 100.0,
                    "last_qty_a": 5.0,
                    "last_qty_b": 5.0,
                    "last_avg_open_a": 1.0,
                    "last_avg_open_b": 1.02,
                    "last_notional_usdt": 100.0,
                    "last_unrealized_usdt": 1.0,
                    "max_unrealized_usdt": 1.0,
                    "min_unrealized_usdt": 1.0,
                    "open_spread_pct": 1.9,
                    "open_snapshot_json": "{}",
                    "updated_at_ms": now_ms,
                },
                event_payload={
                    "event_id": "bad-ev-1",
                    "card_id": "c-atom",
                    "event_type": "INVALID_EVENT",  # 故意撞 CHECK 约束
                    "observed_at_ms": now_ms,
                    "qty_a_before": 0.0,
                    "qty_b_before": 0.0,
                    "qty_a_after": 5.0,
                    "qty_b_after": 5.0,
                    "delta_a": 5.0,
                    "delta_b": 5.0,
                    "avg_open_a": 1.0,
                    "avg_open_b": 1.02,
                    "notional_after": 100.0,
                    "unrealized_usdt": 1.0,
                    "open_spread_pct": 1.9,
                    "close_spread_pct": 2.0,
                    "leg_imbalance": False,
                    "card_state": "running",
                    "snapshot_json": "{}",
                },
            )
        assert (await repo.query_journal())["total"] == 0
        assert not mobile_db.in_transaction

        # 2) 正常开仓 + 真实撞 OPEN 唯一索引冲突幂等自愈（绝不重插 OPEN 流水）
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(
            _make_summary(
                [_make_card(card_id="c-atom", qty_a=5, qty_b=5, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=1.0)],
                now=clock[0],
            )
        )
        res = await repo.query_journal(include_events=True)
        assert res["open_count"] == 1 and len(res["items"][0]["events"]) == 1
        existing_round_id = res["items"][0]["round_id"]

        # 强制直接再调用 record_open_round_and_event（模拟极端撞唯一索引重入）
        reentry_ms = int(clock[0].timestamp() * 1000) + 1000
        persisted = await repo.record_open_round_and_event(
            round_payload={
                "round_id": "dup-round-id",
                "card_id": "c-atom",
                "card_name": "INITUSDT",
                "pair_type": "FF",
                "buy_ex": "gate",
                "sell_ex": "bybit",
                "symbol_a": "INITUSDT",
                "symbol_b": "INITUSDT",
                "open_source": "LIVE_OPEN",
                "opened_at_ms": reentry_ms,
                "open_signal_id": None,
                "open_signal_strategy": None,
                "open_signal_trigger_mode": None,
                "open_avg_a": 1.0,
                "open_avg_b": 1.02,
                "peak_notional_usdt": 150.0,
                "last_qty_a": 6.0,
                "last_qty_b": 6.0,
                "last_avg_open_a": 1.0,
                "last_avg_open_b": 1.02,
                "last_notional_usdt": 150.0,
                "last_unrealized_usdt": 2.0,
                "max_unrealized_usdt": 2.0,
                "min_unrealized_usdt": 1.0,
                "open_spread_pct": 1.9,
                "open_snapshot_json": "{}",
                "updated_at_ms": reentry_ms,
            },
            event_payload={
                "event_id": "dup-ev-id",
                "card_id": "c-atom",
                "event_type": "OPEN",
                "observed_at_ms": reentry_ms,
                "qty_a_before": 0.0,
                "qty_b_before": 0.0,
                "qty_a_after": 6.0,
                "qty_b_after": 6.0,
                "delta_a": 6.0,
                "delta_b": 6.0,
                "avg_open_a": 1.0,
                "avg_open_b": 1.02,
                "notional_after": 150.0,
                "unrealized_usdt": 2.0,
                "open_spread_pct": 1.9,
                "close_spread_pct": 2.0,
                "leg_imbalance": False,
                "card_state": "running",
                "snapshot_json": "{}",
            },
        )
        assert persisted["round_id"] == existing_round_id
        res_dup = await repo.query_journal(include_events=True)
        assert res_dup["open_count"] == 1
        assert res_dup["items"][0]["fill_count"] == 1
        assert len(res_dup["items"][0]["events"]) == 1  # 严禁重复插 OPEN 流水

        # 3) 15m 低频心跳同步浮盈极值
        clock[0] += timedelta(milliseconds=HEARTBEAT_FLUSH_INTERVAL_MS + 1000)
        await svc.observe_summary(
            _make_summary(
                [_make_card(card_id="c-atom", qty_a=5, qty_b=5, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=33.3)],
                now=clock[0],
            )
        )
        res_hb = await repo.query_journal()
        assert res_hb["items"][0]["last_unrealized_usdt"] == pytest.approx(33.3)
        assert res_hb["items"][0]["max_unrealized_usdt"] == pytest.approx(33.3)

        # 4) 平仓后再对已 CLOSED 轮次重放 mid / close -> 触发器门禁拦截，绝不插幽灵流水
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(_make_summary([_make_card(card_id="c-atom", qty_a=0, qty_b=0)], now=clock[0]))
        after_close = await repo.query_journal(include_events=True)
        ev_cnt_before = len(after_close["items"][0]["events"])
        await repo.record_mid_round_event(
            round_id=existing_round_id,
            card_name="INITUSDT",
            event_type="ADD",
            qty_a=10,
            qty_b=10,
            avg_open_a=1.0,
            avg_open_b=1.02,
            notional_usdt=20.0,
            peak_notional_usdt=20.0,
            last_unrealized_usdt=0.0,
            max_unrealized_usdt=0.0,
            min_unrealized_usdt=0.0,
            updated_at_ms=reentry_ms + 5000,
            event_payload={
                "event_id": "ghost-mid-1",
                "card_id": "c-atom",
                "qty_a_before": 5.0,
                "qty_b_before": 5.0,
                "delta_a": 5.0,
                "delta_b": 5.0,
                "open_spread_pct": 1.0,
                "close_spread_pct": 1.0,
                "leg_imbalance": False,
                "card_state": "running",
                "snapshot_json": "{}",
            },
        )
        await repo.record_close_round_and_event(
            round_id=existing_round_id,
            status="CLOSED",
            closed_at_ms=reentry_ms + 6000,
            close_reason="FLAT",
            peak_notional_usdt=20.0,
            last_unrealized_usdt=0.0,
            max_unrealized_usdt=0.0,
            min_unrealized_usdt=0.0,
            close_spread_pct=0.1,
            close_realized_profit=None,
            est_pnl_usdt=0.0,
            est_spread_capture_pct=1.0,
            close_snapshot_json="{}",
            event_payload={
                "event_id": "ghost-close-1",
                "card_id": "c-atom",
                "event_type": "CLOSE",
                "qty_a_before": 5.0,
                "qty_b_before": 5.0,
                "avg_open_a": 1.0,
                "avg_open_b": 1.02,
                "open_spread_pct": 1.0,
                "card_state": "running",
            },
        )
        after_ghost = await repo.query_journal(include_events=True)
        assert len(after_ghost["items"][0]["events"]) == ev_cnt_before

        # 5) 共享 mobile_db 并发写压测：兄弟仓库并发 commit() 与留档并发开/加/平仓零冲突零丢数
        alert_repo = MobileAlertRepository(mobile_db)
        pins_repo = MobilePinsRepository(mobile_db)

        async def _sibling_writer():
            for i in range(25):
                await alert_repo.record(
                    kind="general", title=f"alert-{i}", body="body", level="normal"
                )
                await pins_repo.pin(f"pin-card-{i % 5}")

        async def _journal_writer():
            for idx in range(10):
                cid = f"conc-{idx}"
                clock[0] += timedelta(seconds=10)
                await svc.observe_summary(
                    _make_summary(
                        [_make_card(card_id=cid, qty_a=2, qty_b=2, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=1.5)],
                        now=clock[0],
                    )
                )
                clock[0] += timedelta(seconds=10)
                await svc.observe_summary(
                    _make_summary(
                        [_make_card(card_id=cid, qty_a=4, qty_b=4, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=3.0)],
                        now=clock[0],
                    )
                )
                clock[0] += timedelta(seconds=10)
                await svc.observe_summary(
                    _make_summary([_make_card(card_id=cid, qty_a=0, qty_b=0)], now=clock[0])
                )

        await asyncio.gather(_sibling_writer(), _journal_writer())
        alerts = await alert_repo.list(0.0, 100)
        assert len(alerts) == 25
        conc_res = await repo.query_journal(status="CLOSED", include_events=True)
        conc_rounds = [r for r in conc_res["items"] if r["card_id"].startswith("conc-")]
        assert len(conc_rounds) == 10
        assert all(len(r["events"]) == 3 for r in conc_rounds)
        assert not mobile_db.in_transaction
    finally:
        await mobile_db.close()
        await main_db.close()


async def test_multi_round_realized_profit_baseline_delta_and_disappeared_isolation(tmp_path):
    """验证同卡第 2+ 轮累计 realized_profit 按基线取差、未变回退浮盈、删卡不串历史已实现。"""
    main_db, mobile_db = await _open_mobile_db(tmp_path, in_memory=False)
    try:
        clock = [datetime(2026, 12, 24, 4, 30, 0, tzinfo=UTC)]
        repo = AstroTradeJournalRepository(mobile_db)
        svc = AstroTradeJournalService(repo, now_fn=lambda: clock[0])

        # 基线空仓（历史卡面残留 realized_profit=10.0）
        await svc.observe_summary(
            _make_summary([_make_card(card_id="c-pnl", realized_profit=10.0)], now=clock[0])
        )

        # Round A: 带基线 10.0 开仓 -> 平仓累计跳到 16.5 -> 本轮应记差值 +6.5
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(
            _make_summary(
                [_make_card(card_id="c-pnl", qty_a=10, qty_b=10, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=6.0, realized_profit=10.0)],
                now=clock[0],
            )
        )
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(
            _make_summary([_make_card(card_id="c-pnl", qty_a=0, qty_b=0, realized_profit=16.5)], now=clock[0])
        )

        # Round B: 带基线 16.5 开仓 -> 浮亏 -12.0 -> 手动平仓卡面 realized_profit 未变仍是 16.5 -> 回退 -12.0
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(
            _make_summary(
                [_make_card(card_id="c-pnl", qty_a=10, qty_b=10, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=-12.0, realized_profit=16.5)],
                now=clock[0],
            )
        )
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(
            _make_summary([_make_card(card_id="c-pnl", qty_a=0, qty_b=0, realized_profit=16.5)], now=clock[0])
        )

        # Round C: 带基线 16.5 开仓 -> 浮亏 -8.5 -> 直接删卡消失 2 拍 -> CLOSED_DISAPPEARED 严禁采信 16.5，应为 -8.5
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(
            _make_summary(
                [
                    _make_card(card_id="c-pnl", qty_a=10, qty_b=10, avg_open_a=1.0, avg_open_b=1.02, unrealized_usdt=-8.5, realized_profit=16.5),
                    _make_card(card_id="c-other", qty_a=0, qty_b=0),
                ],
                now=clock[0],
            )
        )
        for _ in range(2):
            clock[0] += timedelta(seconds=10)
            await svc.observe_summary(
                _make_summary([_make_card(card_id="c-other", qty_a=0, qty_b=0)], now=clock[0])
            )

        res = await repo.query_journal(card_id="c-pnl")
        assert res["total"] == 3
        # 按最新收口倒序：Round C -> Round B -> Round A
        round_c, round_b, round_a = res["items"]
        assert round_a["close_realized_profit"] == pytest.approx(6.5)
        assert round_a["est_pnl_usdt"] == pytest.approx(6.5)
        assert round_a["close_snapshot"]["est_pnl_source"] == "realized_profit_delta"

        assert round_b["close_realized_profit"] is None
        assert round_b["est_pnl_usdt"] == pytest.approx(-12.0)
        assert round_b["close_snapshot"]["est_pnl_source"] == "last_frame_unrealized"

        assert round_c["status"] == "CLOSED_DISAPPEARED"
        assert round_c["close_realized_profit"] is None
        assert round_c["est_pnl_usdt"] == pytest.approx(-8.5)
        assert round_c["close_snapshot"]["est_pnl_source"] == "last_frame_unrealized"
    finally:
        await mobile_db.close()
        await main_db.close()


async def test_prune_preserves_open_rounds_and_memory_cap_protects_holdings(tmp_path):
    main_db, mobile_db = await _open_mobile_db(tmp_path, in_memory=False)
    try:
        base_time = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [base_time]
        repo = AstroTradeJournalRepository(
            mobile_db, retention_days=30, max_closed_rounds=50, max_fill_events=200
        )
        svc = AstroTradeJournalService(repo, now_fn=lambda: clock[0])

        # 1 个极古老的 OPEN 轮次 + 1 个超龄 CLOSED 轮次
        await svc.observe_summary(
            _make_summary([_make_card(card_id="old-open"), _make_card(card_id="old-closed")], now=clock[0])
        )
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(
            _make_summary(
                [
                    _make_card(card_id="old-open", qty_a=1, qty_b=1, avg_open_a=1.0, avg_open_b=1.02),
                    _make_card(card_id="old-closed", qty_a=1, qty_b=1, avg_open_a=1.0, avg_open_b=1.02),
                ],
                now=clock[0],
            )
        )
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(
            _make_summary(
                [
                    _make_card(card_id="old-open", qty_a=1, qty_b=1, avg_open_a=1.0, avg_open_b=1.02),
                    _make_card(card_id="old-closed", qty_a=0, qty_b=0),
                ],
                now=clock[0],
            )
        )

        # 200 天后执行 prune：old-closed 被清，old-open 及其流水完整保留
        del_r, del_e = await repo.prune(base_time + timedelta(days=200))
        assert del_r == 1 and del_e == 2
        res = await repo.query_journal(include_events=True)
        assert res["total"] == 1 and res["items"][0]["card_id"] == "old-open"
        assert len(res["items"][0]["events"]) == 1

        # 内存硬上限 512 键：放入 600 张空仓卡 + 1 张持仓卡，持仓卡永不被淘汰
        many_cards = [_make_card(card_id="old-open", qty_a=1, qty_b=1, avg_open_a=1.0, avg_open_b=1.02)] + [
            _make_card(card_id=f"flat-{i}", name=f"COIN{i}", qty_a=0, qty_b=0)
            for i in range(MAX_TRACKED_CARDS + 50)
        ]
        clock[0] += timedelta(seconds=10)
        await svc.observe_summary(_make_summary(many_cards, now=clock[0]))
        assert len(svc._last_positions) <= MAX_TRACKED_CARDS
        assert "old-open" in svc._open_rounds and "old-open" in svc._last_positions
    finally:
        await mobile_db.close()
        await main_db.close()


async def test_mobile_push_decouples_fcm_devices_and_isolates_journal_errors():
    now = datetime(2026, 12, 24, 5, 0, 0, tzinfo=UTC)
    summary = _make_summary([_make_card(card_id="c1", qty_a=1, qty_b=1)], now=now)
    load_summary = AsyncMock(return_value=summary)
    journal = SimpleNamespace(
        should_scan=lambda: True,
        observe_summary=AsyncMock(),
    )
    push_repo = SimpleNamespace(scan=AsyncMock(return_value=[]))
    fcm = SimpleNamespace(enabled=False)

    svc = MobilePushService(push_repo, fcm, load_summary, lambda: 100.0, trade_journal=journal)
    await svc.scan()
    load_summary.assert_awaited_once()
    journal.observe_summary.assert_awaited_once_with(summary)
    assert svc.previous is None

    # 留档异常不阻断 FCM 扫描
    journal.observe_summary = AsyncMock(side_effect=RuntimeError("boom"))
    fcm.enabled = True
    push_repo.scan = AsyncMock(
        return_value=[
            {
                "token": "t",
                "token_hash": "h",
                "session_hash": "s",
                "kinds": {"near_open": False, "near_close": False, "fill": True, "leg_alert": False, "big_spread": False, "stale": False},
                "threshold_pp": 0.1,
                "last_error": None,
                "updated_at": 0,
            }
        ]
    )
    await svc.scan()
    assert svc.previous is not None and "c1" in svc.previous


async def test_semi_signal_nonblocking_returns_empty_on_lock_contention(tmp_path):
    main_db, mobile_db = await _open_mobile_db(tmp_path, in_memory=True)
    try:
        semi_repo = SemiSignalRepository(main_db)
        await semi_repo._lock.acquire()
        try:
            got = await semi_repo.list_active_nonblocking(limit=50, lock_timeout_s=0.05)
            assert got == []
        finally:
            semi_repo._lock.release()
    finally:
        await main_db.close()


async def test_journal_api_auth_filtering_dirty_json_and_cache_census(tmp_path):
    settings = Settings(
        environment="production",
        dashboard_password="fixture",
        dashboard_totp_secret=TEST_TOTP_SECRET,
        dashboard_api_token="a" * 64,
        database_url=f"sqlite:///{tmp_path / 'radar.db'}",
    )
    app = create_app(settings=settings, start_background_workers=False)
    async with app.router.lifespan_context(app):
        # 1) 验证 cache_census 登记完整且零错
        targets = cache_census.build_census_targets(app.state)
        by_name = {t.name: t for t in targets}
        for path in (
            "astro_trade_journal._open_rounds",
            "astro_trade_journal._last_positions",
            "astro_trade_journal._last_holding_frames",
            "astro_trade_journal._missing_streaks",
        ):
            assert path in by_name
            assert by_name[path].getter() is not None
        census_res = cache_census.run_census([by_name[p] for p in by_name if p.startswith("astro_trade_journal.")])
        assert not census_res.get("census_errors")

        # 2) 写入 2 条不同标的轮次并注入 1 条损坏 JSON 测试容错
        journal: AstroTradeJournalService = app.state.astro_trade_journal
        t0 = datetime(2026, 12, 24, 6, 0, 0, tzinfo=UTC)
        journal._now_fn = lambda: t0
        await journal.observe_summary(
            _make_summary(
                [
                    _make_card(card_id="p1", name="1000PEPEUSDT", symbol_a="1000PEPEUSDT", symbol_b="PEPEUSDT", qty_a=100, qty_b=100000, avg_open_a=0.01, avg_open_b=0.0000102),
                    _make_card(card_id="e1", name="ETHFIUSDT", symbol_a="ETHFIUSDT", symbol_b="ETHFIUSDT", qty_a=10, qty_b=10, avg_open_a=2.0, avg_open_b=2.04),
                ],
                now=t0,
            )
        )
        # 故意污染 e1 的 open_snapshot_json 测容错
        await journal.repo.db.execute(
            "UPDATE astro_trade_rounds SET open_snapshot_json = '{bad-json' WHERE card_id = 'e1'"
        )
        # 即使关闭 web_astro_card_service，只读留档端点依然可用
        app.state.web_astro_card_service = None

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as client:
            # 未登录 401
            assert (await client.get("/api/astro/cards/journal")).status_code == 401
            # 静态 API Token 拒绝
            assert (
                await client.get("/api/astro/cards/journal", headers={"X-API-Token": "a" * 64})
            ).status_code == 401

            # mobile_readonly 拒绝（用上一 30s 窗口 TOTP 防重放）
            step = int(time.time() // 30)
            login_mobile = await client.post(
                "/api/auth/login",
                json={
                    "password": "fixture",
                    "scope": "mobile_readonly",
                    "code": totp_at(TEST_TOTP_SECRET, step - 1),
                },
            )
            assert login_mobile.status_code == 200
            assert (await client.get("/api/astro/cards/journal")).status_code == 403

            # 清除只读会话 cookie 后以当前窗口登录完整 Web 会话 -> 200
            client.cookies.clear()
            login_full = await client.post(
                "/api/auth/login",
                json={
                    "password": "fixture",
                    "scope": "full",
                    "code": totp_at(TEST_TOTP_SECRET, step),
                },
            )
            assert login_full.status_code == 200

            resp_all = await client.get("/api/astro/cards/journal", params={"include_events": "true"})
            assert resp_all.status_code == 200
            body = resp_all.json()
            assert body["total"] == 2 and body["open_count"] == 2
            assert body["closed_count"] == 0 and body["disappeared_count"] == 0
            e1_item = next(i for i in body["items"] if i["card_id"] == "e1")
            assert e1_item["open_snapshot"] == {}

            # 精确 base 筛选：查 PEPE 命中 1000PEPEUSDT；查 ETH 不串中 ETHFIUSDT
            resp_pepe = await client.get("/api/astro/cards/journal", params={"symbol": "PEPE"})
            assert resp_pepe.status_code == 200
            assert [i["card_id"] for i in resp_pepe.json()["items"]] == ["p1"]

            resp_eth = await client.get("/api/astro/cards/journal", params={"symbol": "ETH"})
            assert resp_eth.status_code == 200
            assert resp_eth.json()["total"] == 0


def test_symbol_filter_candidates_normalizes_1000x_and_quotes():
    cands = build_symbol_filter_candidates("1000pepe-usdt")
    assert "PEPE" in cands
    assert "1000PEPEUSDT" in cands
    assert "PEPEUSDT" in cands


async def test_load_push_summary_marks_fetch_ok_and_uses_readonly_cache(tmp_path):
    settings = Settings(
        environment="production",
        dashboard_password="fixture",
        dashboard_totp_secret=TEST_TOTP_SECRET,
        database_url=f"sqlite:///{tmp_path / 'radar.db'}",
        astro_sdk_base_url="https://astro.example",
        astro_admin_prefix="admin",
        astro_api_key="test-key",
    )
    app = create_app(settings=settings, start_background_workers=False)
    async with app.router.lifespan_context(app):
        astro: AstroSdkClient = app.state.astro_client
        astro.list_pairs = AsyncMock(
            return_value=[
                {
                    "id": "card-live-1",
                    "name": "BTC",
                    "type": "FF",
                    "buyEx": "binance",
                    "sellEx": "bybit",
                    "aExPosition": "1",
                    "bExPosition": "1",
                    "avgOpenAExPrice": "100",
                    "avgOpenBExPrice": "101",
                    "status": True,
                }
            ]
        )
        ok_summary = await app.state.mobile_push.load_summary()
        assert ok_summary._astro_fetch_ok is True
        assert "cards" in ok_summary.model_dump(mode="json")
        assert "_astro_fetch_ok" not in ok_summary.model_dump(mode="json")

        # 强制过期并模拟断连 -> _astro_fetch_ok 必须为 False（fail-closed）
        astro._pairs_cached_at = 0.0
        astro.list_pairs = AsyncMock(side_effect=AstroClientError("network down"))
        degraded = await app.state.mobile_push.load_summary()
        assert degraded._astro_fetch_ok is False
        assert len(degraded.cards) == 1

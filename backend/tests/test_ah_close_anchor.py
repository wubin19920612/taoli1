from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from app.core.config import Settings
from app.db.ah_close_anchor_repo import AhCloseAnchorRepository
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.services.ah_close_anchor import (
    AhCloseAnchorMonitor,
    AhCloseAnchorPairConfig,
    default_ah_close_anchor_pairs,
    estimate_funding_to_deadline,
    symmetric_spread_pct,
    validate_live_bbo,
)
from app.services.market_sessions import CN_HK_TIMEZONE
from app.services.snapshot_store import SnapshotStore


def _cst(year: int, month: int, day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=CN_HK_TIMEZONE).astimezone(UTC)


def _mk_snap(
    *,
    exchange: str,
    raw_symbol: str,
    bid: float,
    ask: float,
    ts: datetime,
    dex: str | None = None,
    funding_rate_pct: float | None = 0.0,
    funding_interval_hours: int | None = 4,
    funding_next_time: datetime | None = None,
    quote_time_source: str = "upstream",
    book_timestamp: datetime | None = None,
    is_estimated: bool = False,
    estimated_fields: list[str] | None = None,
    data_source: str = "live",
    volume_24h_usdt: float = 2_000_000.0,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="GIGADEV/USDT",
        base="GIGADEV",
        quote="USDT",
        exchange=exchange,
        market_type=MarketType.FUTURE,
        bid=bid,
        ask=ask,
        timestamp=ts,
        book_timestamp=ts if book_timestamp is None and quote_time_source in {"upstream", "ws"} else book_timestamp,
        quote_time_source=quote_time_source,
        raw_symbol=raw_symbol,
        dex=dex,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=funding_next_time,
        is_estimated=is_estimated,
        estimated_fields=estimated_fields or [],
        data_source=data_source,
        volume_24h_usdt=volume_24h_usdt,
    )


def _mk_book(
    *,
    exchange: str,
    raw_symbol: str,
    mid: float,
    ts: datetime,
    spread_bps: float = 6.0,
    depth_usdt: float = 20_000.0,
    timestamp_source: str = "upstream",
) -> OrderBookSnapshot:
    half = mid * (spread_bps / 20_000.0)
    bid = mid - half
    ask = mid + half
    qty_bid = depth_usdt / bid
    qty_ask = depth_usdt / ask
    return OrderBookSnapshot(
        exchange=exchange,
        market_type=MarketType.FUTURE,
        symbol="GIGADEV/USDT",
        raw_symbol=raw_symbol,
        bids=[OrderBookLevel(price=bid, size=qty_bid)],
        asks=[OrderBookLevel(price=ask, size=qty_ask)],
        timestamp=ts,
        timestamp_source=timestamp_source,
    )


class FakeAdapter:
    def __init__(self, name: str):
        self.name = name
        self.book: OrderBookSnapshot | None = None
        self.fetch_calls = 0

    async def fetch_order_book(self, symbol: str, market_type: MarketType, raw_symbol: str, limit: int = 20):
        self.fetch_calls += 1
        return self.book


class FakeNotifier:
    def __init__(self, *, fail_exc: Exception | None = None):
        self.sent: list[dict] = []
        self.fail_exc = fail_exc

    async def send_text(
        self,
        text: str,
        *,
        record_mobile: bool = True,
        kind: str | None = None,
        symbol: str | None = None,
        level: str = "normal",
    ) -> None:
        if self.fail_exc is not None:
            raise self.fail_exc
        self.sent.append({"text": text, "kind": kind, "symbol": symbol, "level": level})


async def _make_env(
    *,
    notify_enabled: bool = True,
    feishu_live_send_enabled: bool = True,
    kline_backfill_fetcher=None,
):
    conn = await aiosqlite.connect(":memory:", isolation_level=None)
    conn.row_factory = aiosqlite.Row
    await initialize_schema(conn)
    repo = AhCloseAnchorRepository(conn)
    store = SnapshotStore()
    bn_ad = FakeAdapter("binance")
    hl_ad = FakeAdapter("hyperliquid")
    notifier = FakeNotifier()
    monitor = AhCloseAnchorMonitor(
        repo,
        store,
        {"binance": bn_ad, "hyperliquid": hl_ad},
        notifier=notifier,
        notify_enabled=notify_enabled,
        feishu_live_send_enabled=feishu_live_send_enabled,
        kline_backfill_fetcher=kline_backfill_fetcher,
    )
    return conn, repo, store, bn_ad, hl_ad, notifier, monitor


def _publish_pair(
    store: SnapshotStore,
    bn_ad: FakeAdapter,
    hl_ad: FakeAdapter,
    *,
    bn_mid: float,
    hl_mid: float,
    ts: datetime,
    bn_fr: float = 0.0,
    hl_fr: float = 0.0,
    hl_depth_usdt: float = 25_000.0,
    hl_estimated: bool = False,
    bn_time_source: str = "upstream",
) -> None:
    bn_snap = _mk_snap(
        exchange="binance",
        raw_symbol="GIGADEVUSDT",
        bid=bn_mid - 0.005,
        ask=bn_mid + 0.005,
        ts=ts,
        funding_rate_pct=bn_fr,
        funding_interval_hours=4,
        quote_time_source=bn_time_source,
        book_timestamp=ts if bn_time_source == "upstream" else None,
    )
    hl_snap = _mk_snap(
        exchange="hyperliquid",
        raw_symbol="xyz:GIGADEV",
        dex="xyz",
        bid=hl_mid if hl_estimated else hl_mid - 0.02,
        ask=hl_mid if hl_estimated else hl_mid + 0.02,
        ts=ts,
        funding_rate_pct=hl_fr,
        funding_interval_hours=1,
        is_estimated=hl_estimated,
        data_source="reference midPx" if hl_estimated else "Hyperliquid WS BBO",
    )
    store.set_markets([bn_snap, hl_snap])
    bn_ad.book = _mk_book(exchange="binance", raw_symbol="GIGADEVUSDT", mid=bn_mid, ts=ts, spread_bps=4.0, depth_usdt=150_000.0)
    hl_ad.book = _mk_book(exchange="hyperliquid", raw_symbol="xyz:GIGADEV", mid=hl_mid, ts=ts, spread_bps=12.0, depth_usdt=hl_depth_usdt)


@pytest.mark.asyncio
async def test_1615_anchor_lock_idempotent_and_hk_only_blocked():
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        # 15:30 CST 港股独开时段：不锁锚、不触发信号
        t_hk_only = _cst(2026, 9, 8, 15, 30)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t_hk_only)
        await monitor.step(t_hk_only)
        assert await repo.get_state("gigadev_bn_hl") is None

        # 16:15 CST 锁定当日 live_bbo 锚（BN=35.0, HL=36.0）
        t_anc = _cst(2026, 9, 8, 16, 15)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor.step(t_anc)
        st = await repo.get_state("gigadev_bn_hl")
        assert st is not None
        assert st.anchor_date == "2026-09-08"
        assert st.anchor_source == "live_bbo"
        expected_anc = symmetric_spread_pct(35.0, 36.0)
        assert st.anchor_spread_pct == pytest.approx(expected_anc)

        # 16:20 CST 再次采样不得覆盖已锁锚
        t_anc2 = _cst(2026, 9, 8, 16, 20)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.5, ts=t_anc2)
        await monitor.step(t_anc2)
        st2 = await repo.get_state("gigadev_bn_hl")
        assert st2 is not None and st2.anchor_spread_pct == pytest.approx(expected_anc)
        assert notifier.sent == []
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_kline_fallback_option1_shadow_only_and_anchor_missing():
    # 场景 A：冷启动漏锚 -> K线补锚成功 -> 选项 1 仅记影子、0 次推送
    async def ok_backfill(pair, close_utc, adapters, now_utc):
        return (35.0, 36.0)

    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env(kline_backfill_fetcher=ok_backfill)
    try:
        for idx in range(3):
            t = _cst(2026, 9, 8, 18, 0, idx * 15)
            # BN=34.0, HL=36.0 => diff ≈ -2.90pp (超过 2.0pp)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t)
            await monitor.step(t)

        st = await repo.get_state("gigadev_bn_hl")
        assert st is not None
        assert st.anchor_source == "kline_fallback"
        assert st.state == "ALERTED"
        events = await repo.list_recent_events("gigadev_bn_hl", limit=10)
        entry_ev = next(e for e in events if e.event_type == "ENTRY_SIGNAL")
        assert entry_ev.notify_required is False
        assert entry_ev.delivery_status == "skipped"
        assert json.loads(entry_ev.payload_json)["shadow_only_reason"] == "kline_fallback_uncalibrated"
        assert notifier.sent == []
    finally:
        await conn.close()

    # 场景 B：补锚失败（缺一腿/0 成交）-> anchor_missing 禁入
    async def fail_backfill(pair, close_utc, adapters, now_utc):
        return None

    conn2, repo2, store2, bn_ad2, hl_ad2, notifier2, monitor2 = await _make_env(kline_backfill_fetcher=fail_backfill)
    try:
        for idx in range(3):
            t = _cst(2026, 9, 8, 18, 0, idx * 15)
            _publish_pair(store2, bn_ad2, hl_ad2, bn_mid=34.0, hl_mid=36.0, ts=t)
            await monitor2.step(t)
        st2 = await repo2.get_state("gigadev_bn_hl")
        assert st2 is not None
        assert st2.anchor_source == "anchor_missing"
        assert st2.state == "IDLE"
        assert bn_ad2.fetch_calls == 0
        assert notifier2.sent == []
    finally:
        await conn2.close()


@pytest.mark.asyncio
async def test_rejects_hl_estimated_midpx_and_missing_bn_upstream_time():
    now = _cst(2026, 9, 8, 19, 0)
    est_hl = _mk_snap(
        exchange="hyperliquid",
        raw_symbol="xyz:GIGADEV",
        dex="xyz",
        bid=36.0,
        ask=36.0,
        ts=now,
        is_estimated=True,
        data_source="reference midPx",
    )
    chk_hl = validate_live_bbo(est_hl, now, 30.0)
    assert chk_hl.ok is False
    assert chk_hl.reason == "estimated_quote"

    no_ts_bn = _mk_snap(
        exchange="binance",
        raw_symbol="GIGADEVUSDT",
        bid=34.0,
        ask=34.01,
        ts=now,
        quote_time_source="received",
        book_timestamp=None,
    )
    chk_bn = validate_live_bbo(no_ts_bn, now, 30.0)
    assert chk_bn.ok is False
    assert chk_bn.reason == "missing_upstream_book_time"


@pytest.mark.asyncio
async def test_debounce_requires_advancing_timestamps_and_pre_open_shadow_no_alert():
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        # 锁 16:15 锚
        t_anc = _cst(2026, 9, 8, 16, 15)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor.step(t_anc)

        # 重复读取同一时间戳缓存 5 次，绝不触发 L2 查询
        t_same = _cst(2026, 9, 8, 19, 0, 0)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t_same)
        for sec in range(0, 20, 4):
            await monitor.step(t_same + timedelta(seconds=sec))
        assert bn_ad.fetch_calls == 0
        assert (await repo.get_state("gigadev_bn_hl")).state == "IDLE"  # type: ignore[union-attr]

        # 次日 09:05 CST（PRE_OPEN_SHADOW 港股竞价期）：连续 3 次推进仅写影子不推告警
        for idx in range(3):
            t_pre = _cst(2026, 9, 9, 9, 5, idx * 10)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t_pre)
            await monitor.step(t_pre)
        assert bn_ad.fetch_calls == 0
        assert notifier.sent == []
        events = await repo.list_recent_events("gigadev_bn_hl", limit=10)
        assert any(e.event_type == "PRE_OPEN_SHADOW" and not e.notify_required for e in events)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_depth_gate_1k_ok_3k_insufficient_and_long_weekend_60h_funding_gate():
    # 场景 1：$1k 足额但 $3k 深度不足 -> SKIP_FILTERED
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        t_anc = _cst(2026, 9, 11, 16, 15)  # 周五 16:15
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor.step(t_anc)

        for idx in range(3):
            t = _cst(2026, 9, 11, 18, 0, idx * 10)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t, hl_depth_usdt=1800.0)
            await monitor.step(t)

        events = await repo.list_recent_events("gigadev_bn_hl", limit=10)
        skip_ev = next(e for e in events if e.event_type == "SKIP_FILTERED")
        assert "insufficient_depth_3000u" in json.loads(skip_ev.payload_json)["reject_reasons"]
        assert notifier.sent == []
    finally:
        await conn.close()

    # 场景 2：长周末 63h+ HL 负资费 -0.039%/h 跨全结算点累计（验证未截断在 24h）
    conn2, repo2, store2, bn_ad2, hl_ad2, notifier2, monitor2 = await _make_env()
    try:
        t_anc = _cst(2026, 9, 11, 16, 15)  # 周五 16:15
        _publish_pair(store2, bn_ad2, hl_ad2, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor2.step(t_anc)

        # 周五 18:00 -> 周一 09:45 共 63 个整点结算，63 * 0.039% = 2.457% 磨损 > 2.90% * 50%
        t_fri_eve = _cst(2026, 9, 11, 18, 0)
        for idx in range(3):
            t = t_fri_eve + timedelta(seconds=idx * 10)
            _publish_pair(store2, bn_ad2, hl_ad2, bn_mid=34.0, hl_mid=36.0, ts=t, bn_fr=0.0, hl_fr=-0.039)
            await monitor2.step(t)

        events2 = await repo2.list_recent_events("gigadev_bn_hl", limit=10)
        skip_ev2 = next(e for e in events2 if e.event_type == "SKIP_FILTERED")
        payload2 = json.loads(skip_ev2.payload_json)
        assert payload2["funding_drag_pct"] > 2.3  # 证明跨满 63h 而非被 24h 截断（24h 仅 0.936%）
        assert any(r.startswith("funding_drag_too_high") for r in payload2["reject_reasons"])
        assert notifier2.sent == []
    finally:
        await conn2.close()


@pytest.mark.asyncio
async def test_full_lifecycle_live_bbo_entry_escalation_revert_and_restart_recovery():
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        # 1) 16:15 锁 live_bbo 锚
        t_anc = _cst(2026, 9, 8, 16, 15)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor.step(t_anc)

        # 2) 19:00 连续 3 次推进触发入场（diff ≈ -2.90pp），发送 kind="spread"
        for idx in range(3):
            t = _cst(2026, 9, 8, 19, 0, idx * 10)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t)
            await monitor.step(t)
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["kind"] == "spread"
        assert notifier.sent[0]["symbol"] == "GIGADEV"
        assert "【休市错位】" in notifier.sent[0]["text"]

        # 3) 模拟进程重启（新建 Monitor 共享同一 SQLite DB），相同偏离绝不重复发入场
        monitor_restarted = AhCloseAnchorMonitor(
            repo,
            store,
            {"binance": bn_ad, "hyperliquid": hl_ad},
            notifier=notifier,
            notify_enabled=True,
            feishu_live_send_enabled=True,
        )
        t_after = _cst(2026, 9, 8, 19, 5, 0)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t_after)
        await monitor_restarted.step(t_after)
        assert len(notifier.sent) == 1

        # 4) 偏离同向再扩 >= 1.0pp（BN=33.5, HL=36.0 => diff ≈ -4.38pp），仅发 1 次升级提醒
        for idx in range(4):
            t = _cst(2026, 9, 8, 20, 0, idx * 10)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=33.5, hl_mid=36.0, ts=t)
            await monitor_restarted.step(t)
        assert len(notifier.sent) == 2
        assert "【休市错位·偏离扩大】" in notifier.sent[1]["text"]

        # 5) 反向越锚（BN=35.2, HL=36.0 => diff > 0）连续 2 次触发 REVERT_EXIT 进入 COOLDOWN
        for idx in range(2):
            t = _cst(2026, 9, 8, 21, 0, idx * 10)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=35.2, hl_mid=36.0, ts=t)
            await monitor_restarted.step(t)
        assert len(notifier.sent) == 3
        assert "【休市平仓·回归】" in notifier.sent[2]["text"]
        st_cd = await repo.get_state("gigadev_bn_hl")
        assert st_cd is not None and st_cd.state == "COOLDOWN"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_independent_clock_open_exit_missing_quotes_and_overdue_exit():
    # 场景 A：09:45 断行情无盘口，独立时钟仍强制发 OPEN_EXIT 并标价格未知
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        t_anc = _cst(2026, 9, 8, 16, 15)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor.step(t_anc)
        for idx in range(3):
            t = _cst(2026, 9, 8, 19, 0, idx * 10)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t)
            await monitor.step(t)
        assert len(notifier.sent) == 1

        # 次日 09:45 彻底清空行情与盘口
        store.set_markets([])
        bn_ad.book = None
        hl_ad.book = None
        await monitor.step(_cst(2026, 9, 9, 9, 45))
        assert len(notifier.sent) == 2
        assert "【休市平仓·开盘重锚】" in notifier.sent[1]["text"]
        assert "价格未知" in notifier.sent[1]["text"]
        assert (await repo.get_state("gigadev_bn_hl")).state == "IDLE"  # type: ignore[union-attr]
    finally:
        await conn.close()

    # 场景 B：重启时已超过 10:00 硬截止 -> 补发 1 条 OVERDUE_EXIT
    conn2, repo2, store2, bn_ad2, hl_ad2, notifier2, monitor2 = await _make_env()
    try:
        t_anc = _cst(2026, 9, 8, 16, 15)
        _publish_pair(store2, bn_ad2, hl_ad2, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor2.step(t_anc)
        for idx in range(3):
            t = _cst(2026, 9, 8, 19, 0, idx * 10)
            _publish_pair(store2, bn_ad2, hl_ad2, bn_mid=34.0, hl_mid=36.0, ts=t)
            await monitor2.step(t)
        store2.set_markets([])
        bn_ad2.book = None
        hl_ad2.book = None
        await monitor2.step(_cst(2026, 9, 9, 10, 15))
        assert len(notifier2.sent) == 2
        assert "【休市平仓·逾期强退】" in notifier2.sent[1]["text"]
        events = await repo2.list_recent_events("gigadev_bn_hl", limit=10)
        assert any(e.event_type == "OVERDUE_EXIT" for e in events)
    finally:
        await conn2.close()


def test_default_settings_disabled_and_astro_isolation():
    cfg = Settings()
    assert cfg.ah_close_anchor_enabled is False
    assert cfg.ah_close_anchor_notify_enabled is False
    assert cfg.ah_close_anchor_poll_seconds == 15.0
    assert default_ah_close_anchor_pairs()[0].pair_id == "gigadev_bn_hl"

    # 通过 AST 验证模块完全不导入/引用任何 Astro 建卡或下单模块
    import ast
    import inspect
    import app.services.ah_close_anchor as mod

    tree = ast.parse(inspect.getsource(mod))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name.lower() for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module.lower())
    assert not any("astro" in name or "live_exec" in name or "crossex" in name for name in imported)


def test_funding_settlement_count_covers_60h_weekend():
    now = _cst(2026, 9, 11, 18, 0)  # 10:00 UTC
    dl = _cst(2026, 9, 14, 9, 45)   # 01:45 UTC (跨 16 个 4h 结算点: Fri 12/16/20 + Sat 6 + Sun 6 + Mon 00)
    leg_a = _mk_snap(
        exchange="binance",
        raw_symbol="GIGADEVUSDT",
        bid=34.0,
        ask=34.01,
        ts=now,
        funding_rate_pct=0.01,
        funding_interval_hours=4,
    )
    leg_b = _mk_snap(
        exchange="hyperliquid",
        raw_symbol="xyz:GIGADEV",
        dex="xyz",
        bid=36.0,
        ask=36.02,
        ts=now,
        funding_rate_pct=-0.039,
        funding_interval_hours=1,
    )
    est = estimate_funding_to_deadline(leg_a, leg_b, direction=1, now=now, deadline_utc=dl)
    assert est.known is True
    assert est.leg_b_settlements == 63
    assert est.leg_a_settlements == 16
    assert est.funding_drag_pct == pytest.approx(63 * 0.039 + 16 * 0.01)


@pytest.mark.asyncio
async def test_l2_recomputes_spread_and_rejects_reverted_book_or_missing_funding_interval():
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        t_anc = _cst(2026, 9, 8, 16, 15)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor.step(t_anc)

        # BBO 偏离 -2.90pp，但 L2 盘口返回时已回归到接近锚价（BN=35.0, HL=36.0）-> 门禁必须拦截
        for idx in range(3):
            t = _cst(2026, 9, 8, 19, 0, idx * 10)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t)
            bn_ad.book = _mk_book(exchange="binance", raw_symbol="GIGADEVUSDT", mid=35.0, ts=t)
            hl_ad.book = _mk_book(exchange="hyperliquid", raw_symbol="xyz:GIGADEV", mid=36.0, ts=t)
            await monitor.step(t)

        events = await repo.list_recent_events("gigadev_bn_hl", limit=10)
        skip_ev = next(e for e in events if e.event_type == "SKIP_FILTERED")
        reasons = json.loads(skip_ev.payload_json)["reject_reasons"]
        assert any(r.startswith("l2_reverted_or_flipped") for r in reasons)
        assert notifier.sent == []

        # 币安 funding_interval_hours 缺失 -> 拒绝过门禁（防止少算长假结算）
        leg_a = _mk_snap(exchange="binance", raw_symbol="GIGADEVUSDT", bid=34.0, ask=34.01, ts=t_anc, funding_interval_hours=None)
        leg_b = _mk_snap(exchange="hyperliquid", raw_symbol="xyz:GIGADEV", dex="xyz", bid=36.0, ask=36.02, ts=t_anc, funding_interval_hours=1)
        est = estimate_funding_to_deadline(leg_a, leg_b, direction=1, now=t_anc, deadline_utc=_cst(2026, 9, 9, 9, 45))
        assert est.known is False
        assert est.reason == "missing_funding_interval"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_anchor_lock_enforces_target_window_and_repo_duplicate_event_preserves_state():
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        # 16:15:05 采样但报价时间是 16:14:55（16:15 之前）-> 拒绝锁锚
        t_now = _cst(2026, 9, 8, 16, 15, 5)
        t_pre = _cst(2026, 9, 8, 16, 14, 55)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_pre)
        await monitor.step(t_now)
        assert await repo.get_state("gigadev_bn_hl") is None

        # 16:28:00 报价已超出 16:15+120s 锁锚容差 -> 拒绝当作 16:15 实时锚
        t_late = _cst(2026, 9, 8, 16, 28, 0)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_late)
        await monitor.step(t_late)
        assert await repo.get_state("gigadev_bn_hl") is None

        # 16:15:30 合法锁锚
        t_ok = _cst(2026, 9, 8, 16, 15, 30)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_ok)
        await monitor.step(t_ok)
        st = await repo.get_state("gigadev_bn_hl")
        assert st is not None and st.anchor_source == "live_bbo"

        # 重复 event_key 写入必须返回 False 且不得覆盖 state
        from app.db.ah_close_anchor_repo import AhCloseAnchorEvent, AhCloseAnchorState
        bad_state = AhCloseAnchorState(pair_id="gigadev_bn_hl", anchor_date="2026-09-08", anchor_spread_pct=99.0, anchor_source="corrupted", updated_at=t_ok)
        dup_ev = AhCloseAnchorEvent(event_key="gigadev_bn_hl:anchor:2026-09-08", pair_id="gigadev_bn_hl", event_type="ANCHOR_LOCKED", created_at=t_ok)
        inserted = await repo.save_state_and_event(bad_state, dup_ev)
        assert inserted is False
        st_after = await repo.get_state("gigadev_bn_hl")
        assert st_after is not None and st_after.anchor_source == "live_bbo"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_delivery_preclaim_timeout_no_resend_and_exit_cancels_pending_entry():
    # 场景 A：发送超时 -> 保持 delivery_unknown，后续不再盲目重发
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        notifier.fail_exc = TimeoutError("webhook timeout")
        t_anc = _cst(2026, 9, 8, 16, 15, 10)
        _publish_pair(store, bn_ad, hl_ad, bn_mid=35.0, hl_mid=36.0, ts=t_anc)
        await monitor.step(t_anc)
        for idx in range(3):
            t = _cst(2026, 9, 8, 19, 0, idx * 10)
            _publish_pair(store, bn_ad, hl_ad, bn_mid=34.0, hl_mid=36.0, ts=t)
            await monitor.step(t)

        events = await repo.list_recent_events("gigadev_bn_hl", limit=10)
        entry_ev = next(e for e in events if e.event_type == "ENTRY_SIGNAL")
        assert entry_ev.delivery_status == "delivery_unknown"
        assert entry_ev.delivery_attempts == 1

        # 恢复正常后再次 step，也不得重发 delivery_unknown 的入场事件
        notifier.fail_exc = None
        await monitor.step(_cst(2026, 9, 8, 19, 5))
        assert notifier.sent == []

        # 场景 B：09:45 到期强制离场优先执行并取消任何同 episode 未发入场，直接发离场提醒
        store.set_markets([])
        bn_ad.book = None
        hl_ad.book = None
        await monitor.step(_cst(2026, 9, 9, 9, 45))
        assert len(notifier.sent) == 1
        assert "【休市平仓·开盘重锚】" in notifier.sent[0]["text"]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_run_loop_under_task_supervisor_beats_without_error():
    import asyncio
    from app.runtime.supervisor import TaskSupervisor

    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        monitor.poll_interval_seconds = 0.01
        stop_event = asyncio.Event()
        calls = 0

        async def _fake_step(_now=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient step error")
            stop_event.set()

        monitor.step = _fake_step  # type: ignore[method-assign]
        supervisor = TaskSupervisor(initial_backoff=0.05, max_backoff=0.1)
        recorded_beats: list[tuple[str, bool]] = []
        orig_beat = supervisor.beat

        def _spy_beat(name: str, ok: bool) -> None:
            recorded_beats.append((name, ok))
            orig_beat(name, ok)

        supervisor.beat = _spy_beat  # type: ignore[method-assign]
        supervisor.start(
            "ah-close-anchor",
            lambda: monitor.run(stop_event),
            restart=False,
            critical=False,
        )
        await asyncio.wait_for(supervisor.tasks["ah-close-anchor"], timeout=2.0)
        snap = supervisor.snapshot()["ah-close-anchor"]
        # 第 1 轮异常被捕获并上报 beat(..., False) 继续执行，第 2 轮成功上报 beat(..., True)
        assert calls == 2
        assert recorded_beats == [("ah-close-anchor", False), ("ah-close-anchor", True)]
        assert snap["iterations"] == 2
        assert snap["last_ok_at"] is not None
        assert snap["last_error"] is None
        assert snap["restarts"] == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_quiet_resting_book_allows_one_sided_dislocation_and_rejects_frozen_collector():
    conn, repo, store, bn_ad, hl_ad, notifier, monitor = await _make_env()
    try:
        # 1) 严格保持 16:15 下界：16:15:10 采集到 HL 16:14:50 旧改价时间不得从缓存直接锁锚
        t_anc_early = _cst(2026, 9, 8, 16, 15, 10)
        bn_anc = _mk_snap(exchange="binance", raw_symbol="GIGADEVUSDT", bid=34.995, ask=35.005, ts=t_anc_early)
        hl_anc = _mk_snap(
            exchange="hyperliquid",
            raw_symbol="xyz:GIGADEV",
            dex="xyz",
            bid=35.98,
            ask=36.02,
            ts=t_anc_early,
            book_timestamp=t_anc_early - timedelta(seconds=20),
        )
        store.set_markets([bn_anc, hl_anc])
        await monitor.step(t_anc_early)
        assert await repo.get_state("gigadev_bn_hl") is None

        # 同轮采集但双腿上游改价时间相差 15s (>5s) -> 同样不得从缓存直接锁锚
        t_anc_skew = _cst(2026, 9, 8, 16, 15, 20)
        bn_skew = _mk_snap(
            exchange="binance",
            raw_symbol="GIGADEVUSDT",
            bid=34.995,
            ask=35.005,
            ts=t_anc_skew,
            book_timestamp=_cst(2026, 9, 8, 16, 15, 5),
        )
        hl_skew = _mk_snap(
            exchange="hyperliquid",
            raw_symbol="xyz:GIGADEV",
            dex="xyz",
            bid=35.98,
            ask=36.02,
            ts=t_anc_skew,
            book_timestamp=t_anc_skew,
        )
        store.set_markets([bn_skew, hl_skew])
        await monitor.step(t_anc_skew)
        assert await repo.get_state("gigadev_bn_hl") is None

        # 16:15:35 仍未从 BBO 缓存锁锚时，触发一次并发 L2 实盘快照锁 live_bbo 锚（要求 L2 时间 >= 16:15:00）
        t_anc_l2 = _cst(2026, 9, 8, 16, 15, 35)
        bn_ad.book = _mk_book(exchange="binance", raw_symbol="GIGADEVUSDT", mid=35.0, ts=t_anc_l2, spread_bps=4.0)
        hl_ad.book = _mk_book(exchange="hyperliquid", raw_symbol="xyz:GIGADEV", mid=36.0, ts=t_anc_l2, spread_bps=12.0)
        await monitor.step(t_anc_l2)
        st0 = await repo.get_state("gigadev_bn_hl")
        assert st0 is not None and st0.anchor_source == "live_bbo"
        anc_events = await repo.list_recent_events("gigadev_bn_hl", limit=5)
        assert json.loads(anc_events[0].payload_json)["capture_method"] == "l2_orderbook"

        # 2) 双腿上游盘口时间均未推进时，即使 collector timestamp 刷新，也不得推进防抖计次
        fixed_bn_ts = _cst(2026, 9, 8, 18, 50, 0)
        fixed_hl_ts = _cst(2026, 9, 8, 18, 50, 0)
        bn_calls_before = bn_ad.fetch_calls
        for idx in range(4):
            t_no_upd = fixed_bn_ts + timedelta(seconds=10 + idx * 10)
            bn_s = _mk_snap(
                exchange="binance",
                raw_symbol="GIGADEVUSDT",
                bid=33.995,
                ask=34.005,
                ts=t_no_upd,
                book_timestamp=fixed_bn_ts,
            )
            hl_s = _mk_snap(
                exchange="hyperliquid",
                raw_symbol="xyz:GIGADEV",
                dex="xyz",
                bid=35.98,
                ask=36.02,
                ts=t_no_upd,
                book_timestamp=fixed_hl_ts,
            )
            store.set_markets([bn_s, hl_s])
            await monitor.step(t_no_upd)
        assert bn_ad.fetch_calls == bn_calls_before
        assert notifier.sent == []

        # 3) 单边异动：Binance 异动推进 book_timestamp，Hyperliquid 静默挂单（book_timestamp 停在 45-65s 前，collector timestamp 持续刷新）
        hl_resting_book_ts = _cst(2026, 9, 8, 19, 0, 0)
        for idx in range(3):
            t = hl_resting_book_ts + timedelta(seconds=45 + idx * 10)
            bn_s = _mk_snap(exchange="binance", raw_symbol="GIGADEVUSDT", bid=33.995, ask=34.005, ts=t)
            hl_s = _mk_snap(
                exchange="hyperliquid",
                raw_symbol="xyz:GIGADEV",
                dex="xyz",
                bid=35.98,
                ask=36.02,
                ts=t,
                book_timestamp=hl_resting_book_ts,
            )
            store.set_markets([bn_s, hl_s])
            bn_ad.book = _mk_book(exchange="binance", raw_symbol="GIGADEVUSDT", mid=34.0, ts=t, spread_bps=4.0, depth_usdt=150_000.0)
            hl_ad.book = _mk_book(exchange="hyperliquid", raw_symbol="xyz:GIGADEV", mid=36.0, ts=t, spread_bps=12.0, depth_usdt=25_000.0)
            await monitor.step(t)

        assert len(notifier.sent) == 1
        assert "【休市错位】" in notifier.sent[0]["text"]

        # 4) 采集僵死（timestamp 超 30s）与古旧盘口（book_timestamp 超 120s，且不得被更大的 max_age_seconds 抬高）均被严格拦截
        now = _cst(2026, 9, 8, 20, 0, 0)
        frozen_collector = _mk_snap(
            exchange="hyperliquid",
            raw_symbol="xyz:GIGADEV",
            dex="xyz",
            bid=35.98,
            ask=36.02,
            ts=now - timedelta(seconds=40),
            book_timestamp=now - timedelta(seconds=40),
        )
        chk_frozen = validate_live_bbo(frozen_collector, now, 30.0)
        assert chk_frozen.ok is False
        assert chk_frozen.reason is not None and chk_frozen.reason.startswith("stale_snapshot:")

        ancient_book = _mk_snap(
            exchange="hyperliquid",
            raw_symbol="xyz:GIGADEV",
            dex="xyz",
            bid=35.98,
            ask=36.02,
            ts=now - timedelta(seconds=2),
            book_timestamp=now - timedelta(seconds=135),
        )
        chk_ancient = validate_live_bbo(ancient_book, now, 150.0, max_book_change_age_seconds=120.0)
        assert chk_ancient.ok is False
        assert chk_ancient.reason is not None and chk_ancient.reason.startswith("stale_quote:")
    finally:
        await conn.close()

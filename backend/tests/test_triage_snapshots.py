"""#T062 待判信号快照回溯与通知验真后端单测。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import aiosqlite
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.api.routes_triage import router as triage_router
from app.db.schema import _ensure_semi_feedback_tables
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import canonical_triage_route_key
from app.services.huice_v23_shadow import HuiceV23ShadowEvaluator, V23_SNAPSHOT_DEBOUNCE_MS
from app.services.semi_feedback_store import SemiFeedbackStore
from app.services.triage_snapshots import build_triage_snapshots_payload


def _mkt(
    symbol: str,
    exchange: str,
    bid: float,
    ask: float,
    *,
    now: datetime,
    funding_rate_pct: float = 0.01,
    funding_interval_hours: int = 8,
    premium_index_pct: float = 0.05,
    raw_symbol: str | None = None,
    dex: str | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=MarketType.FUTURE,
        bid=bid,
        ask=ask,
        bid_size=10_000.0,
        ask_size=10_000.0,
        volume_24h_usdt=10_000_000.0,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        premium_index_pct=premium_index_pct,
        timestamp=now,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
    )


class _FakeStore:
    def __init__(self, markets: list[MarketSnapshot]) -> None:
        self._markets = markets

    def find_market(self, exchange: str, market_type: str, raw_symbol: str, dex: str | None = None) -> MarketSnapshot | None:
        for m in self._markets:
            if (
                m.exchange.lower() == exchange.lower()
                and m.market_type.value.lower() == market_type.lower()
                and m.raw_symbol.lower() == raw_symbol.lower()
                and ((m.dex or "").lower() == (dex or "").lower())
            ):
                return m
        return None


async def _init_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA foreign_keys = ON")
    await _ensure_semi_feedback_tables(db)
    await db.commit()
    return db


@pytest.mark.asyncio
async def test_snapshots_debounce_peak_excludes_o_and_verdicts() -> None:
    db = await _init_db()
    try:
        fb = SemiFeedbackStore(db)
        now_dt = datetime(2026, 12, 29, 13, 40, 0, tzinfo=UTC)
        now_ms = int(now_dt.timestamp() * 1000)
        rk_nvd = canonical_triage_route_key(
            symbol="NVDUSDT",
            buy_exchange="bybit",
            buy_market_type="future",
            buy_raw_symbol="NVDUSDT",
            sell_exchange="bitget",
            sell_market_type="future",
            sell_raw_symbol="NVDUSDT",
        )
        route_nvd = {
            "symbol": "NVDUSDT",
            "pair_type": "FF",
            "buy_exchange": "bybit",
            "buy_market_type": "future",
            "buy_raw_symbol": "NVDUSDT",
            "sell_exchange": "bitget",
            "sell_market_type": "future",
            "sell_raw_symbol": "NVDUSDT",
        }
        rk_sky = canonical_triage_route_key(
            symbol="SKYAIUSDT",
            buy_exchange="binance",
            buy_market_type="future",
            buy_raw_symbol="SKYAIUSDT",
            sell_exchange="gate",
            sell_market_type="future",
            sell_raw_symbol="SKYAI_USDT",
        )
        route_sky = {
            "symbol": "SKYAIUSDT",
            "pair_type": "FF",
            "buy_exchange": "binance",
            "buy_market_type": "future",
            "buy_raw_symbol": "SKYAIUSDT",
            "sell_exchange": "gate",
            "sell_market_type": "future",
            "sell_raw_symbol": "SKYAI_USDT",
        }
        rk_o = canonical_triage_route_key(
            symbol="ONLYOUSDT",
            buy_exchange="binance",
            buy_market_type="future",
            buy_raw_symbol="ONLYOUSDT",
            sell_exchange="bybit",
            sell_market_type="future",
            sell_raw_symbol="ONLYOUSDT",
        )
        route_o = {
            "symbol": "ONLYOUSDT",
            "pair_type": "FF",
            "buy_exchange": "binance",
            "buy_market_type": "future",
            "buy_raw_symbol": "ONLYOUSDT",
            "sell_exchange": "bybit",
            "sell_market_type": "future",
            "sell_raw_symbol": "ONLYOUSDT",
        }

        # 1) NVD 波次 #1：2h 前进场，6 分钟后闪退重进（<=10m 必须合并，保留峰值 +4.98%）
        t1 = now_ms - 120 * 60_000
        await fb.write_snapshot_sync(
            event="ENTER", group_key="g:NVD", wave_id="w:NVD:1", signal_id="sig-1",
            symbol="NVDUSDT", tier="J", family="PULSE", h_star="1h", v_star=1.1, score=80.0,
            primary_route_key=rk_nvd,
            features={"open_exec_pct": 4.20, "cost_pct": 0.15, "route": route_nvd},
            ts_ms=t1,
        )
        await fb.write_snapshot_sync(
            event="CLOSE", group_key="g:NVD", wave_id="w:NVD:1", signal_id="sig-1",
            symbol="NVDUSDT", tier="DROPPED", family="PULSE", h_star="1h", v_star=1.1, score=80.0,
            primary_route_key=rk_nvd,
            features={"close_reason": "dip", "route": route_nvd},
            ts_ms=t1 + 2 * 60_000,
        )
        await fb.write_snapshot_sync(
            event="ENTER", group_key="g:NVD", wave_id="w:NVD:1b", signal_id="sig-1b",
            symbol="NVDUSDT", tier="S", family="PULSE", h_star="1h", v_star=1.8, score=92.0,
            primary_route_key=rk_nvd,
            features={"open_exec_pct": 4.98, "cost_pct": 0.15, "route": route_nvd, "source_engine": "v23_shadow"},
            ts_ms=t1 + 8 * 60_000,
        )
        # 2) NVD 波次 #2：间隔 30m（>10m 必须另记一次出现），且当前仍在待判队列
        t2 = t1 + 40 * 60_000
        await fb.write_snapshot_sync(
            event="ENTER", group_key="g:NVD", wave_id="w:NVD:2", signal_id="sig-2",
            symbol="NVDUSDT", tier="S", family="PULSE", h_star="1h", v_star=1.9, score=94.0,
            primary_route_key=rk_nvd,
            features={"open_exec_pct": 3.80, "cost_pct": 0.15, "route": route_nvd},
            ts_ms=t2,
        )
        # 3) SKYAI：已退出，现价差暴跌到 0.05% 且 MFE 薄 -> FALSE_PULSE
        t_sky = now_ms - 50 * 60_000
        s_sky = await fb.write_snapshot_sync(
            event="ENTER", group_key="g:SKY", wave_id="w:SKY:1", signal_id="sig-sky",
            symbol="SKYAIUSDT", tier="J", family="PULSE", h_star="1h", v_star=0.9, score=65.0,
            primary_route_key=rk_sky,
            features={"open_exec_pct": 0.80, "cost_pct": 0.15, "route": route_sky},
            ts_ms=t_sky,
        )
        await db.execute(
            "INSERT INTO semi_outcomes (snapshot_id, horizon_m, recorded_at_ms, pnl_end, funding_realized, settled_n, mfe_pct, mae_pct) VALUES (?, 15, ?, ?, 0.0, 0, ?, ?)",
            (s_sky, t_sky + 15 * 60_000, -0.25, 0.08, -0.30),
        )
        await db.commit()

        # 4) O 级观察与 NEG_SAMPLE / USER_ACTION 必须严格排除
        await fb.write_snapshot_sync(
            event="ENTER", group_key="g:O", wave_id="w:O:1", signal_id="sig-o",
            symbol="ONLYOUSDT", tier="O", family="PULSE", h_star="1h", v_star=0.6, score=40.0,
            primary_route_key=rk_o,
            features={"open_exec_pct": 1.2, "cost_pct": 0.15, "route": route_o},
            ts_ms=now_ms - 20 * 60_000,
        )
        await fb.write_snapshot_sync(
            event="NEG_SAMPLE", group_key="g:NEG", wave_id="w:NEG:1", signal_id=None,
            symbol="NEGUSDT", tier="S", family="PULSE", h_star="1h", v_star=0.2, score=10.0,
            primary_route_key="NEG_KEY",
            features={"open_exec_pct": 0.3, "cost_pct": 0.15, "route": route_o},
            ts_ms=now_ms - 15 * 60_000,
        )
        await fb.write_snapshot_sync(
            event="USER_ACTION", group_key="g:UA", wave_id="w:UA:1", signal_id=None,
            symbol="UAUSDT", tier="S", family="PULSE", h_star="1h", v_star=1.2, score=50.0,
            primary_route_key="UA_KEY",
            features={"open_exec_pct": 1.5, "cost_pct": 0.15, "route": route_o},
            ts_ms=now_ms - 10 * 60_000,
        )

        # 5) 构造实时盘口：NVD 收敛（平仓 2.00%，当时 4.20% -> 净赚约 +2.05% EFFECTIVE）；SKYAI 消散（平仓 0.88% -> 亏损 FALSE_PULSE）
        fake_store = _FakeStore([
            _mkt("NVDUSDT", "bybit", bid=100.0, ask=100.1, now=now_dt, funding_rate_pct=0.01, premium_index_pct=0.2),
            _mkt("NVDUSDT", "bitget", bid=102.0, ask=102.1, now=now_dt, funding_rate_pct=0.09, premium_index_pct=2.4),
            _mkt("SKYAIUSDT", "binance", bid=1.000, ask=1.001, now=now_dt, funding_rate_pct=0.01, premium_index_pct=0.0),
            _mkt("SKYAIUSDT", "gate", bid=1.002, ask=1.0088, now=now_dt, raw_symbol="SKYAI_USDT", funding_rate_pct=0.01, premium_index_pct=0.0),
        ])

        payload = await build_triage_snapshots_payload(
            db=db,
            hours=24,
            limit=50,
            now_ms=now_ms,
            store=fake_store,
            feedback_store=fb,
            legacy_actionable_keys=frozenset({rk_nvd}),
            lookup_leg_market=lambda s, *, symbol, exchange, market_type, raw_symbol, hl_dex: s.find_market(exchange, market_type, raw_symbol or symbol, dex=hl_dex),
            is_market_fresh=lambda m, now, sa: (True, 1.0),
            apply_bbo_overlay=lambda m, **kw: m,
            timestamp_age_seconds=lambda ts, now: 1.0,
            premium_fn=lambda m, **kw: (m.premium_index_pct, m.premium_index_pct, "native", False),
        )

        # O 级、NEG_SAMPLE、USER_ACTION 均不得出现
        syms = {g["symbol"] for g in payload["groups"]}
        assert syms == {"NVDUSDT", "SKYAIUSDT"}
        assert payload["summary"]["occurrence_count"] == 3
        assert payload["summary"]["symbol_count"] == 2
        assert payload["summary"]["in_queue_count"] == 1
        assert payload["summary"]["effective_count"] == 1
        assert payload["summary"]["false_pulse_count"] == 1

        nvd_group = next(g for g in payload["groups"] if g["symbol"] == "NVDUSDT")
        assert nvd_group["occurrence_count"] == 2
        assert nvd_group["verdict"] == "IN_QUEUE"
        occs = nvd_group["occurrences"]
        # 最新波次在队，较早合并波次保留峰值 +4.98%、双中·S 且 EFFECTIVE
        assert occs[0]["in_queue"] is True
        assert occs[0]["verdict"] == "IN_QUEUE"
        assert occs[0]["group_seq"] == 2
        assert occs[1]["peak_open_spread_pct"] == pytest.approx(4.98)
        assert occs[1]["source_kind"] == "both"
        assert occs[1]["source_label"] == "双中·S"
        assert occs[1]["verdict"] == "EFFECTIVE"
        assert occs[1]["est_pnl_now_pct"] is not None and occs[1]["est_pnl_now_pct"] >= 1.5
        assert occs[1]["group_seq"] == 1

        sky_group = next(g for g in payload["groups"] if g["symbol"] == "SKYAIUSDT")
        assert sky_group["verdict"] == "FALSE_PULSE"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v23_shadow_sync_snapshots_records_sj_only_and_debounces() -> None:
    db = await _init_db()
    try:
        fb = SemiFeedbackStore(db)
        ev = HuiceV23ShadowEvaluator(mode="shadow")
        route = {
            "symbol": "INITUSDT",
            "pair_type": "FF",
            "buy_exchange": "binance",
            "buy_market_type": "future",
            "buy_raw_symbol": "INITUSDT",
            "sell_exchange": "hyperliquid",
            "sell_market_type": "future",
            "sell_raw_symbol": "INIT",
            "sell_hl_dex": "main",
        }
        rk = "INITUSDT|binance:future:INITUSDT|hyperliquid:future:INIT:main"
        base_ms = 1_735_450_000_000

        def _set_comp(rows: list[dict]) -> None:
            ev._latest_comparison = {
                "enabled": True,
                "mode": "shadow",
                "summary": {"evaluated_at_ms": base_ms},
                "legacy_only_blocked": [],
                "both_matched": [],
                "v23_only_added": rows,
            }

        row_j = {
            "route_key": rk,
            "symbol": "INITUSDT",
            "route": route,
            "v23": {"tier": "J", "open_spread_pct": 1.42, "eff_cost_pct": 0.15, "v_star": 0.95, "h_star": "1h", "sub_track": "DEX_ZERO_FEE_PULSE"},
        }
        row_o = {
            "route_key": "O_ROUTE",
            "symbol": "THINUSDT",
            "route": {**route, "symbol": "THINUSDT"},
            "v23": {"tier": "O", "open_spread_pct": 0.60, "eff_cost_pct": 0.15, "v_star": 0.62, "h_star": "1h"},
        }

        _set_comp([row_j, row_o])
        w1 = await ev.sync_actionable_snapshots(fb, now_ms=base_ms)
        assert w1 == 1  # 只写 J，严排 O
        assert fb.outcome_tracker.tracked_count == 1

        # 退出再于 5m 内重进（<=10m 防抖），不得新增第 2 条 ENTER；峰值需刷新为 1.88%
        _set_comp([])
        await ev.sync_actionable_snapshots(fb, now_ms=base_ms + 30_000)
        row_j_peak = {**row_j, "v23": {**row_j["v23"], "open_spread_pct": 1.88}}
        _set_comp([row_j_peak])
        await ev.sync_actionable_snapshots(fb, now_ms=base_ms + 5 * 60_000)

        # 间隔 >10m 后重新进队，另开新波次
        _set_comp([])
        await ev.sync_actionable_snapshots(fb, now_ms=base_ms + 6 * 60_000)
        await ev.sync_actionable_snapshots(fb, now_ms=base_ms + 6 * 60_000 + V23_SNAPSHOT_DEBOUNCE_MS + 10_000)
        _set_comp([row_j])
        await ev.sync_actionable_snapshots(fb, now_ms=base_ms + 6 * 60_000 + V23_SNAPSHOT_DEBOUNCE_MS + 20_000)

        async with db.execute("SELECT event, symbol, tier, features_json FROM semi_snapshots ORDER BY id ASC") as cur:
            rows = await cur.fetchall()
        enters = [r for r in rows if r["event"] == "ENTER"]
        assert len(enters) == 2
        assert all(r["symbol"] == "INITUSDT" for r in enters)
        assert json.loads(enters[0]["features_json"])["source_engine"] == "v23_shadow"
        ov = ev.get_snapshot_wave_overlay()
        assert ov[rk]["active"] is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_triage_snapshots_endpoint_validates_hours() -> None:
    app = FastAPI()
    app.include_router(triage_router, prefix="/api")
    app.state.semi_feedback_store = None
    app.state.semi_signal_repo = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_bad = await client.get("/api/triage/snapshots?hours=12")
        assert r_bad.status_code == 422
        r_ok = await client.get("/api/triage/snapshots?hours=6&limit=20")
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["hours"] == 6
        assert body["summary"]["occurrence_count"] == 0
        assert body["groups"] == []
        assert body["occurrences"] == []


@pytest.mark.asyncio
async def test_snapshots_redteam_regressions() -> None:
    db = await _init_db()
    try:
        fb = SemiFeedbackStore(db)
        now_dt = datetime(2026, 12, 29, 13, 40, 0, tzinfo=UTC)
        now_ms = int(now_dt.timestamp() * 1000)

        # 1) 同标双路线：较早路线 A 在队，较新路线 B 已退队 -> group 必须以路线 A 为 representative
        route_a = {
            "symbol": "DUALUSDT", "pair_type": "FF",
            "buy_exchange": "binance", "buy_market_type": "future", "buy_raw_symbol": "DUALUSDT",
            "sell_exchange": "bybit", "sell_market_type": "future", "sell_raw_symbol": "DUALUSDT",
        }
        route_b = {
            "symbol": "DUALUSDT", "pair_type": "FF",
            "buy_exchange": "gate", "buy_market_type": "future", "buy_raw_symbol": "DUAL_USDT",
            "sell_exchange": "okx", "sell_market_type": "future", "sell_raw_symbol": "DUAL-USDT-SWAP",
        }
        rk_a = canonical_triage_route_key(
            symbol="DUALUSDT", buy_exchange="binance", buy_market_type="future", buy_raw_symbol="DUALUSDT",
            sell_exchange="bybit", sell_market_type="future", sell_raw_symbol="DUALUSDT",
        )
        rk_b = canonical_triage_route_key(
            symbol="DUALUSDT", buy_exchange="gate", buy_market_type="future", buy_raw_symbol="DUAL_USDT",
            sell_exchange="okx", sell_market_type="future", sell_raw_symbol="DUAL-USDT-SWAP",
        )
        # 2) 锚点 snapshot 资费与最大 horizon fallback_pnl 锁定验证
        s_a1 = await fb.write_snapshot_sync(
            event="ENTER", group_key="g:DUALA", wave_id="w:DUALA:1", signal_id="sig-a1",
            symbol="DUALUSDT", tier="S", family="PULSE", h_star="1h", v_star=1.5, score=90.0,
            primary_route_key=rk_a,
            features={"open_exec_pct": 2.50, "cost_pct": 0.15, "route": route_a},
            ts_ms=now_ms - 60 * 60_000,
        )
        await fb.write_snapshot_sync(
            event="ENTER", group_key="g:DUALB", wave_id="w:DUALB:1", signal_id="sig-b1",
            symbol="DUALUSDT", tier="J", family="PULSE", h_star="1h", v_star=0.9, score=60.0,
            primary_route_key=rk_b,
            features={"open_exec_pct": 1.10, "cost_pct": 0.15, "route": route_b},
            ts_ms=now_ms - 30 * 60_000,
        )
        # 3) 独立波次验证：15m 亏损 -0.20%，60m 盈利 +0.85%，无实时盘口 -> 回退必须取 60m 的 +0.85%
        route_c = {**route_a, "symbol": "OUTUSDT", "buy_raw_symbol": "OUTUSDT", "sell_raw_symbol": "OUTUSDT"}
        rk_c = canonical_triage_route_key(
            symbol="OUTUSDT", buy_exchange="binance", buy_market_type="future", buy_raw_symbol="OUTUSDT",
            sell_exchange="bybit", sell_market_type="future", sell_raw_symbol="OUTUSDT",
        )
        s_c1 = await fb.write_snapshot_sync(
            event="ENTER", group_key="g:OUT", wave_id="w:OUT:1", signal_id="sig-c1",
            symbol="OUTUSDT", tier="J", family="PULSE", h_star="1h", v_star=1.0, score=70.0,
            primary_route_key=rk_c,
            features={"open_exec_pct": 1.50, "cost_pct": 0.15, "route": route_c},
            ts_ms=now_ms - 90 * 60_000,
        )
        await fb.write_snapshot_sync(
            event="SETTLE", group_key="g:OUT", wave_id="w:OUT:1", signal_id="sig-c1",
            symbol="OUTUSDT", tier="J", family="PULSE", h_star="1h", v_star=1.0, score=70.0,
            primary_route_key=rk_c,
            features={"open_exec_pct": 0.40, "cost_pct": 0.15, "route": route_c},
            ts_ms=now_ms - 88 * 60_000,
        )
        await db.execute(
            "INSERT INTO semi_outcomes (snapshot_id, horizon_m, recorded_at_ms, pnl_end, funding_realized, settled_n, mfe_pct, mae_pct) VALUES (?, 15, ?, -0.20, 0.30, 1, 0.10, -0.25)",
            (s_c1, now_ms - 75 * 60_000),
        )
        await db.execute(
            "INSERT INTO semi_outcomes (snapshot_id, horizon_m, recorded_at_ms, pnl_end, funding_realized, settled_n, mfe_pct, mae_pct) VALUES (?, 60, ?, 0.85, 0.30, 1, 0.90, -0.25)",
            (s_c1, now_ms - 30 * 60_000),
        )
        await db.commit()

        # 4) both_matched 中 legacy_queue="watch" + v23.tier="O" 不得判为 IN_QUEUE
        fake_shadow = SimpleNamespace(
            mode="shadow",
            get_comparison_payload=lambda: {
                "enabled": True,
                "mode": "shadow",
                "both_matched": [
                    {"route_key": rk_b, "legacy": {"legacy_queue": "watch"}, "v23": {"tier": "O"}},
                    {"route_key": rk_a, "legacy": {"legacy_queue": "actionable"}, "v23": {"tier": "S"}},
                ],
                "v23_only_added": [],
                "legacy_only_blocked": [],
            },
            get_snapshot_wave_overlay=lambda: {},
        )
        payload = await build_triage_snapshots_payload(
            db=db, hours=24, limit=50, now_ms=now_ms,
            feedback_store=fb, shadow_svc=fake_shadow,
            lookup_leg_market=lambda *a, **kw: None,
            is_market_fresh=lambda *a, **kw: (False, 999.0),
            apply_bbo_overlay=lambda m, **kw: m,
            timestamp_age_seconds=lambda *a, **kw: 999.0,
            premium_fn=lambda *a, **kw: (None, None, "missing", False),
        )
        dual_g = next(g for g in payload["groups"] if g["symbol"] == "DUALUSDT")
        assert dual_g["primary_route_key"] == rk_a
        assert dual_g["in_queue"] is True
        assert dual_g["now"]["in_queue"] is True
        assert dual_g["verdict"] == "IN_QUEUE"
        assert s_a1 > 0
        out_g = next(g for g in payload["groups"] if g["symbol"] == "OUTUSDT")
        assert out_g["occurrences"][0]["est_pnl_now_pct"] == pytest.approx(0.85)
        assert out_g["occurrences"][0]["funding_realized_pct"] == pytest.approx(0.30)
        assert out_g["occurrences"][0]["verdict"] == "EFFECTIVE"

        # 5) 验证 sync_actionable_snapshots 收录「旧 watch + 新 J」，且晋升「旧 actionable + 新 J」不写假 CLOSE
        ev = HuiceV23ShadowEvaluator(mode="shadow")
        rk_w = "WATCHUSDT|binance:future:WATCHUSDT|bybit:future:WATCHUSDT"
        w_row = {
            "route_key": rk_w, "symbol": "WATCHUSDT",
            "route": {**route_a, "symbol": "WATCHUSDT"},
            "legacy": {"legacy_queue": "watch"},
            "v23": {"tier": "J", "open_spread_pct": 1.35, "eff_cost_pct": 0.15, "v_star": 0.90, "h_star": "1h"},
        }
        ev._latest_comparison = {
            "enabled": True, "mode": "shadow", "summary": {"evaluated_at_ms": now_ms},
            "legacy_only_blocked": [], "both_matched": [w_row], "v23_only_added": [],
        }
        assert await ev.sync_actionable_snapshots(fb, now_ms=now_ms) == 1
        w_row_act = {**w_row, "legacy": {"legacy_queue": "actionable"}}
        ev._latest_comparison["both_matched"] = [w_row_act]
        assert await ev.sync_actionable_snapshots(fb, now_ms=now_ms + 30_000) == 0
        async with db.execute("SELECT event FROM semi_snapshots WHERE symbol='WATCHUSDT'") as cur:
            evs = [r["event"] for r in await cur.fetchall()]
        assert evs == ["ENTER"]
    finally:
        await db.close()

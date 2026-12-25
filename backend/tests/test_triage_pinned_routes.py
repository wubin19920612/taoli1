"""#T027 单测：机会队列一键固定交易对（云端持久化、50条上限422、在队复用vs暂离队零I/O快照拼装、1000x/HIP-3匹配、手机端同源鉴权）。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
import time
from types import SimpleNamespace

import aiosqlite
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api.routes_mobile import router as mobile_router
from app.api.routes_triage import router as triage_router
from app.core.security import COOKIE_NAME, SessionScopeMiddleware
from app.db.auth import AuthStore, initialize_sessions, session_hash
from app.db.database import connect_database
from app.db.repositories import SettingsRepository
from app.db.schema import initialize_auth_schema, initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import MAX_TRIAGE_PINNED_ROUTES, TRIAGE_PINNED_ROUTES_SETTINGS_KEY
from app.services.snapshot_store import SnapshotStore


def _make_market(
    *,
    exchange: str,
    symbol: str,
    raw_symbol: str,
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 1.0,
    ask: float = 1.001,
    volume_24h_usdt: float | None = 5_000_000.0,
    funding_rate_pct: float | None = 0.01,
    funding_interval_hours: int | None = 4,
    funding_cap_pct: float | None = 1.0,
    funding_floor_pct: float | None = -1.0,
    premium_index_pct: float | None = 0.12,
    dex: str | None = None,
    alias_multiplier: float = 1.0,
    timestamp: datetime | None = None,
) -> MarketSnapshot:
    now = timestamp or datetime.now(UTC)
    return MarketSnapshot(
        exchange=exchange,
        market_type=market_type,
        symbol=symbol,
        raw_symbol=raw_symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        bid=bid,
        ask=ask,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        premium_index_pct=premium_index_pct,
        dex=dex,
        symbol_alias_price_multiplier=alias_multiplier,
        timestamp=now,
        quote_kind="book",
    )


async def _setup_test_app(
    db_path: Path,
    *,
    store: SnapshotStore | None = None,
    actionable: list[dict] | None = None,
    watch: list[dict] | None = None,
    delisting: object | None = None,
) -> tuple[FastAPI, aiosqlite.Connection, str, str]:
    db = await connect_database(str(db_path))
    await initialize_schema(db)
    await initialize_auth_schema(db)
    await initialize_sessions(db)
    auth_store = AuthStore(db)
    settings_repo = SettingsRepository(db)

    now_s = time.time()
    mobile_tok = "b2" * 32
    full_tok = "f1" * 32
    await auth_store.db.execute(
        "INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (session_hash(mobile_tok), now_s, now_s + 3600, now_s, "127.0.0.1", "astro-mobile", "mobile_readonly"),
    )
    await auth_store.db.execute(
        "INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (session_hash(full_tok), now_s, now_s + 3600, now_s, "127.0.0.1", "Chrome", "full"),
    )
    await auth_store.db.commit()

    class _FakeRepo:
        async def list_recent(self, *, active_only: bool, limit: int, now_ms: int) -> list[dict]:
            return [dict(item) for item in (actionable or [])[:limit]]

    app = FastAPI()
    app.add_middleware(SessionScopeMiddleware)
    app.include_router(triage_router, prefix="/api")
    app.include_router(mobile_router, prefix="/api")

    app.state.settings = SimpleNamespace(
        dashboard_password="test-only-dummy-value",
        dashboard_totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        dashboard_api_token="",
        environment="production",
        dashboard_auth_disabled=False,
    )
    app.state.auth_store = auth_store
    app.state.settings_repo = settings_repo
    app.state.semi_signal_repo = _FakeRepo()
    app.state.semi_signal_engine = SimpleNamespace(watch_queue=[dict(item) for item in (watch or [])])
    app.state.snapshot_store = store
    if delisting is not None:
        app.state.delisting_context = delisting
    return app, db, mobile_tok, full_tok


def _base_route(symbol: str, buy_ex: str = "binance", sell_ex: str = "bitget", **extra: object) -> dict:
    data: dict = {
        "symbol": symbol,
        "pair_type": "FF",
        "buy_exchange": buy_ex,
        "buy_market_type": "future",
        "buy_raw_symbol": symbol,
        "sell_exchange": sell_ex,
        "sell_market_type": "future",
        "sell_raw_symbol": symbol,
    }
    data.update(extra)
    return data


@pytest.mark.asyncio
async def test_pinned_routes_idempotent_cap_422_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "taoli.db"
    app, db, mobile_tok, full_tok = await _setup_test_app(db_path)
    try:
        client = TestClient(app)
        client.cookies.set(COOKIE_NAME, full_tok)
        route = _base_route("NVDUSDT")

        # 首次固定
        r1 = client.post("/api/triage/pinned-routes", json={"route": route, "pinned": True})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["ok"] is True
        assert body1["changed"] is True
        assert body1["count"] == 1
        assert body1["max_count"] == MAX_TRIAGE_PINNED_ROUTES
        first_key = body1["route_key"]
        first_ts = body1["pinned_routes"][0]["pinned_at_ms"]

        # 重复固定幂等去重且不覆盖原 pinned_at_ms
        r2 = client.post("/api/triage/pinned-routes", json={"route": {**route, "pair_type": "FR"}, "pinned": True})
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["changed"] is False
        assert body2["count"] == 1
        assert body2["route_key"] == first_key
        assert body2["pinned_routes"][0]["pinned_at_ms"] == first_ts

        # 手机同源路由使用真实 mobile_readonly 会话读写并取消固定（无 P-256 指纹）
        m_client = TestClient(app)
        m_client.cookies.set(COOKIE_NAME, mobile_tok)
        m_sig = m_client.get("/api/mobile/triage/signals")
        assert m_sig.status_code == 200
        assert len(m_sig.json()["pinned"]) == 1

        # 凑满 50 条后第 51 条返回清晰 422
        for i in range(MAX_TRIAGE_PINNED_ROUTES - 1):
            res = client.post("/api/triage/pinned-routes", json={"route": _base_route(f"TOK{i}USDT"), "pinned": True})
            assert res.status_code == 200
        over = client.post("/api/triage/pinned-routes", json={"route": _base_route("OVERFLOWUSDT"), "pinned": True})
        assert over.status_code == 422
        assert "50" in over.json()["detail"]

        # 仅凭 route_key 经手机只读会话取消固定
        unpin = m_client.post("/api/mobile/triage/pinned-routes", json={"route": {"route_key": first_key}, "pinned": False})
        assert unpin.status_code == 200
        assert unpin.json()["changed"] is True
        assert unpin.json()["count"] == MAX_TRIAGE_PINNED_ROUTES - 1

        # 重复取消幂等
        unpin2 = client.post("/api/triage/pinned-routes", json={"route": {"route_key": first_key}, "pinned": False})
        assert unpin2.status_code == 200
        assert unpin2.json()["changed"] is False

        # 确认落盘在 app_settings 独立 key（零 DB 迁移）
        row = await (await db.execute("SELECT key FROM app_settings WHERE key = ?", (TRIAGE_PINNED_ROUTES_SETTINGS_KEY,))).fetchone()
        assert row is not None
    finally:
        await db.close()

    # 新连接重启持久化验证
    db2 = await connect_database(str(db_path))
    await initialize_schema(db2)
    try:
        repo2 = SettingsRepository(db2)
        persisted = await repo2.get_triage_pinned_routes()
        assert len(persisted) == MAX_TRIAGE_PINNED_ROUTES - 1
    finally:
        await db2.close()


@pytest.mark.asyncio
async def test_mobile_readonly_session_guard_and_long_route_key_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "auth.db"
    app, db, mobile_tok, _full_tok = await _setup_test_app(db_path)
    try:
        unauth = TestClient(app)
        assert unauth.post("/api/mobile/triage/pinned-routes", json={"route": _base_route("BTCUSDT"), "pinned": True}).status_code == 401

        m_client = TestClient(app)
        m_client.cookies.set(COOKIE_NAME, mobile_tok)
        # mobile_readonly 可正常访问 /api/mobile/triage/pinned-routes（200），但被拒绝访问非 mobile 路径（403）
        assert m_client.post("/api/triage/pinned-routes", json={"route": _base_route("BTCUSDT"), "pinned": True}).status_code == 403
        pin_ok = m_client.post("/api/mobile/triage/pinned-routes", json={"route": _base_route("BTCUSDT"), "pinned": True})
        assert pin_ok.status_code == 200
        assert pin_ok.json()["count"] == 1

        # hl_dex 含分隔符必须 422 拒绝
        bad_dex = m_client.post(
            "/api/mobile/triage/pinned-routes",
            json={"route": _base_route("NVDAUSDT", buy_ex="hyperliquid", buy_hl_dex="xyz:bad"), "pinned": True},
        )
        assert bad_dex.status_code == 422

        # 超 240 字符合法 route_key 可正常固定、重启读取、并凭 route_key 取消固定
        long_route = _base_route(
            "A" * 38,
            buy_ex="hyperliquid",
            sell_ex="hyperliquid",
            buy_hl_dex="d" * 35,
            sell_hl_dex="e" * 35,
            buy_raw_symbol="R" * 78,
            sell_raw_symbol="S" * 78,
        )
        long_pin = m_client.post("/api/mobile/triage/pinned-routes", json={"route": long_route, "pinned": True})
        assert long_pin.status_code == 200
        long_key = long_pin.json()["route_key"]
        assert len(long_key) > 240
    finally:
        await db.close()

    db2 = await connect_database(str(db_path))
    await initialize_schema(db2)
    try:
        repo2 = SettingsRepository(db2)
        rows = await repo2.get_triage_pinned_routes()
        assert any(r.route_key == long_key for r in rows)
        remaining, removed = await repo2.mutate_triage_pinned_routes_atomic(route_key=long_key, pinned=False)
        assert removed is True
        assert all(r.route_key != long_key for r in remaining)
    finally:
        await db2.close()


@pytest.mark.asyncio
async def test_signals_pinned_live_reuse_offline_snapshot_1000x_hip3_and_missing(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    store = SnapshotStore()
    store.set_all_markets(
        [
            # 1) 暂离队普通合约 NVDUSDT (BN -> BG)
            _make_market(
                exchange="binance", symbol="NVDUSDT", raw_symbol="NVDUSDT",
                bid=100.0, ask=100.1, volume_24h_usdt=4_700_000.0,
                funding_rate_pct=-0.5786, funding_interval_hours=8,
                funding_cap_pct=2.0, funding_floor_pct=-2.0, premium_index_pct=-0.072,
                timestamp=now,
            ),
            _make_market(
                exchange="bitget", symbol="NVDUSDT", raw_symbol="NVDUSDT",
                bid=100.78, ask=100.90, volume_24h_usdt=9_200_000.0,
                funding_rate_pct=0.0, funding_interval_hours=8,
                funding_cap_pct=1.0, funding_floor_pct=-1.0, premium_index_pct=0.0542,
                timestamp=now,
            ),
            # 2) 1000x 异名合约 1000PEPEUSDT (BN) -> PEPEUSDT (OKX)（已归一化价格）
            _make_market(
                exchange="binance", symbol="PEPEUSDT", raw_symbol="1000PEPEUSDT",
                bid=0.00001000, ask=0.00001001, volume_24h_usdt=12_000_000.0,
                funding_rate_pct=0.01, funding_interval_hours=8,
                premium_index_pct=0.02, alias_multiplier=0.001,
                timestamp=now,
            ),
            _make_market(
                exchange="okx", symbol="PEPEUSDT", raw_symbol="PEPE-USDT-SWAP",
                bid=0.00001012, ask=0.00001014, volume_24h_usdt=8_000_000.0,
                funding_rate_pct=0.05, funding_interval_hours=8,
                premium_index_pct=0.14,
                timestamp=now,
            ),
            # 3) Hyperliquid HIP-3 xyz:NVDA vs main NVDA（严格隔离子 DEX）
            _make_market(
                exchange="hyperliquid", symbol="NVDAUSDT", raw_symbol="xyz:NVDA",
                dex="xyz", bid=130.0, ask=130.2, volume_24h_usdt=3_000_000.0,
                funding_rate_pct=0.02, funding_interval_hours=1,
                funding_cap_pct=4.0, funding_floor_pct=-4.0, premium_index_pct=0.5,
                timestamp=now,
            ),
            _make_market(
                exchange="hyperliquid", symbol="NVDAUSDT", raw_symbol="flx:NVDA",
                dex="flx", bid=190.0, ask=190.5, volume_24h_usdt=1_000_000.0,
                funding_rate_pct=0.88, funding_interval_hours=1,
                funding_cap_pct=4.0, funding_floor_pct=-4.0, premium_index_pct=9.9,
                timestamp=now,
            ),
            _make_market(
                exchange="binance", symbol="NVDAUSDT", raw_symbol="NVDAUSDT",
                bid=131.5, ask=131.6, volume_24h_usdt=20_000_000.0,
                funding_rate_pct=0.01, funding_interval_hours=4,
                funding_cap_pct=2.0, funding_floor_pct=-2.0, premium_index_pct=0.1,
                timestamp=now,
            ),
        ]
    )

    live_actionable = {
        "signal_id": "sig-live-1",
        "signal_key": "semi:spread_reversion:KORUUSDT:FF:gate:future:main:bitget:future:main",
        "strategy_type": "FUNDING_CARRY",
        "tier": "ACTIONABLE",
        "symbol": "KORUUSDT",
        "pair_type": "FF",
        "route": _base_route("KORUUSDT", buy_ex="gate", sell_ex="bitget"),
        "metrics": {"trigger_mode": "BASIS_FUNDING_CONFLUENCE", "open_spread_pct": 0.92, "close_spread_pct": 1.0},
        "red_flags": [],
        "score": 66.0,
        "expires_at_ms": int((now + timedelta(minutes=5)).timestamp() * 1000),
        "created_at_ms": int(now.timestamp() * 1000),
    }

    class _FakeDelisting:
        def build_red_flag(self, symbol: str, **_kwargs: object) -> dict | None:
            if symbol == "NVDUSDT":
                return {"code": "DELISTING_ANNOUNCED", "severity": "hard", "title": "Upbit下架", "detail": "测试下架"}
            return None

    app, db, _mobile_tok, _full_tok = await _setup_test_app(tmp_path / "signals.db", store=store, actionable=[live_actionable], delisting=_FakeDelisting())
    try:
        client = TestClient(app)
        # 固定 1) 在队 KORU；2) 离队 NVD；3) 1000x PEPE；4) HIP-3 xyz:NVDA（刻意省略 buy_hl_dex 验证前缀推断）；5) 缺行情 GHOST
        assert client.post("/api/triage/pinned-routes", json={"route": _base_route("KORUUSDT", "gate", "bitget"), "pinned": True}).status_code == 200
        assert client.post("/api/triage/pinned-routes", json={"route": _base_route("NVDUSDT", "binance", "bitget"), "pinned": True}).status_code == 200
        assert client.post("/api/triage/pinned-routes", json={
            "route": _base_route("PEPEUSDT", "binance", "okx", buy_raw_symbol="1000PEPEUSDT", sell_raw_symbol="PEPE-USDT-SWAP"),
            "pinned": True,
        }).status_code == 200
        assert client.post("/api/triage/pinned-routes", json={
            "route": _base_route("NVDAUSDT", "hyperliquid", "binance", buy_raw_symbol="xyz:NVDA", sell_raw_symbol="NVDAUSDT"),
            "pinned": True,
        }).status_code == 200
        assert client.post("/api/triage/pinned-routes", json={"route": _base_route("GHOSTUSDT", "binance", "okx"), "pinned": True}).status_code == 200

        resp = client.get("/api/triage/signals")
        assert resp.status_code == 200
        data = resp.json()

        # 在队 actionable 条目已带 pinned=True 与 route_key
        assert data["actionable"][0]["pinned"] is True
        assert data["actionable"][0]["route_key"].startswith("KORUUSDT:gate:future::KORUUSDT->bitget:future::KORUUSDT")

        pinned_by_sym = {item["symbol"]: item for item in data["pinned"]}
        assert set(pinned_by_sym.keys()) == {"KORUUSDT", "NVDUSDT", "PEPEUSDT", "NVDAUSDT", "GHOSTUSDT"}

        # 1) 在队复用：保留活信号评分/策略/倒计时
        p_koru = pinned_by_sym["KORUUSDT"]
        assert p_koru["pinned_source"] == "actionable"
        assert p_koru["signal_id"] == "sig-live-1"
        assert p_koru["score"] == 66.0
        assert p_koru["expires_at_ms"] > 0

        # 2) 暂离队：零 I/O 快照实时拼装 2A 字段 + 下架红标 + 无假倒计时
        p_nvd = pinned_by_sym["NVDUSDT"]
        assert p_nvd["strategy_type"] == "PINNED_OFFLINE"
        assert p_nvd["pinned_source"] == "offline"
        assert p_nvd["expires_at_ms"] == 0
        assert p_nvd["metrics"]["open_spread_pct"] > 0.6
        assert p_nvd["metrics"]["close_spread_pct"] > p_nvd["metrics"]["open_spread_pct"]
        assert p_nvd["metrics"]["funding_diff_pct"] == 0.5786
        assert p_nvd["metrics"]["volume_24h_usdt"] == 4_700_000.0
        assert any(f["code"] == "DELISTING_ANNOUNCED" for f in p_nvd["red_flags"])

        # 3) 1000x 异名匹配正确
        p_pepe = pinned_by_sym["PEPEUSDT"]
        assert p_pepe["metrics"]["open_spread_pct"] is not None
        assert abs(p_pepe["metrics"]["open_spread_pct"] - 1.093) < 0.05
        assert p_pepe["metrics"]["funding_diff_pct"] == 0.04

        # 4) HIP-3 xyz:NVDA 未串线到 flx:NVDA
        p_nvda = pinned_by_sym["NVDAUSDT"]
        assert p_nvda["route"]["buy_hl_dex"] == "xyz"
        assert p_nvda["metrics"]["buy_funding_rate_pct"] == 0.02
        assert p_nvda["metrics"]["buy_premium_pct"] == 0.5
        assert abs(p_nvda["metrics"]["open_spread_pct"] - 0.9935) < 0.05

        # 5) 缺行情优雅降级不报错
        p_ghost = pinned_by_sym["GHOSTUSDT"]
        assert p_ghost["strategy_type"] == "PINNED_OFFLINE"
        assert p_ghost["metrics"].get("open_spread_pct") is None
        assert p_ghost["metrics"].get("volume_24h_usdt") is None
    finally:
        await db.close()

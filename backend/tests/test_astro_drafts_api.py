"""M2-WP4 taoli1 Web Draft 端点与双层认证（X-Draft-Token / TOTP-Session-ApiToken）测试。"""
from __future__ import annotations

import base64
import json
import time
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api import routes_astro
from app.core.config import Settings
from app.core.security import require_dashboard_password
from app.services.astro_alerts import AstroAlertService
from app.services.astro_card_attempts import route_key as attempt_route_key
from app.services.astro_fr import FORMULA_VERSION, compute_fr_positions
from app.tools.astro_pause_card import compute_draft_hash, compute_draft_signature

_VALID_TOTP = base64.b32encode(b"12345678901234567890").decode()
_VALID_API_TOKEN = "a" * 64


class _FakeAstroClient:
    def __init__(self) -> None:
        self.cards: list[dict[str, Any]] = [
            {
                "name": "EWY-EWY",
                "type": "FR",
                "regressionValue": "1",
                "rateMultiply": "1",
                "openPosition": "0.990050",
                "closePosition": "1.000000",
                "status": False,
                "disableOpen": True,
                "disableClose": False,
                "buyEx": "okx",
                "sellEx": "bybit",
            },
            {
                "name": "EDEN-EDEN",
                "type": "FR",
                "regressionValue": "1",
                "rateMultiply": "1",
                "openPosition": "0.970443",
                "closePosition": "1.000000",
                "status": False,
                "disableOpen": True,
                "disableClose": False,
                "buyEx": "okx",
                "sellEx": "bybit",
            },
            {
                "name": "ARTY-ARTYSTOCK",
                "type": "FR",
                "regressionValue": "1",
                "rateMultiply": "1",
                "openPosition": "1.059732",
                "closePosition": "1.162162",
                "status": False,
                "disableOpen": True,
                "disableClose": True,
                "buyEx": "binance",
                "sellEx": "bybit",
            },
        ]
        self.added: list[dict[str, Any]] = []

    async def list_pairs(self) -> list[dict[str, Any]]:
        return list(self.cards)

    async def add_pair(self, pair: dict[str, Any]) -> None:
        self.added.append(dict(pair))
        self.cards.append(dict(pair))


_DEFAULT_HMAC = "unit-test-draft-hmac-secret"


def _make_plan(*, ttl_ms: int = 300_000, tamper: bool = False, hmac_secret: str | None = _DEFAULT_HMAC) -> dict[str, Any]:
    op, cp, dc = compute_fr_positions("-5.8", "-15.0", "REVERSE_FUNDING_CAPTURE")
    now_ms = int(time.time() * 1000)
    plan: dict[str, Any] = {
        "event_id": "corp:OKX:URNM:2026-12-17",
        "revision": 1,
        "pair_type": "FR",
        "pair_name": "URNM-URNMSTOCK",
        "strategy_intent": "REVERSE_FUNDING_CAPTURE",
        "buy_exchange": "binance",
        "buy_raw_symbol": "URNMUSDT",
        "sell_exchange": "bybit",
        "sell_raw_symbol": "URNMSTOCKUSDT",
        "open_spread_pct": "-5.8",
        "close_spread_pct": "-15.0",
        "open_position": op,
        "close_position": cp,
        "status": False,
        "disable_open": True,
        "disable_close": dc,
        "formula_version": FORMULA_VERSION,
        "max_trade_usdt": "10",
        "leverage": "1",
        "min_notional": "10",
        "max_notional": "10",
        "buy_hl_dex": None,
        "sell_hl_dex": None,
        "expires_at_ms": now_ms + ttl_ms,
    }
    plan["draft_hash"] = compute_draft_hash(plan)
    if hmac_secret:
        plan["draft_sig"] = compute_draft_signature(plan["draft_hash"], hmac_secret)
    if tamper:
        plan["open_position"] = "0.999999"
    return plan


class _MemAttemptRepo:
    """隔离单测用的最小内存尝试账本，避免 TestClient 同步线程跨循环触碰 aiosqlite。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def get(self, key: str) -> dict[str, Any] | None:
        return self.rows.get(key)

    async def mark_pending(self, pair: dict[str, Any], *, source: str, open_enabled: bool) -> str:
        rk = attempt_route_key(pair)
        self.rows[rk] = {"route_key": rk, "state": "pending", "source": source, "open_enabled": open_enabled, "message": ""}
        return rk

    async def mark(self, key: str, state: str, message: str = "") -> None:
        row = self.rows.setdefault(key, {"route_key": key})
        row["state"] = state
        row["message"] = message


def _build_client(
    *,
    dry_run_only: bool = False,
    manual_card_create: bool = True,
    auth_enabled: bool = True,
    dashboard_auth_disabled: bool = False,
    hmac_secret: str = _DEFAULT_HMAC,
    attach_attempts: bool = True,
) -> tuple[TestClient, _FakeAstroClient]:
    app = FastAPI()
    app.state.settings = Settings(
        environment="test",
        dashboard_password="admin-secret-pw" if auth_enabled else "",
        dashboard_totp_secret=_VALID_TOTP if auth_enabled else "",
        dashboard_api_token=_VALID_API_TOKEN if auth_enabled else "",
        dashboard_auth_disabled=dashboard_auth_disabled,
        astro_draft_ingest_token="draft-only-token",
        astro_draft_hmac_secret=hmac_secret,
        astro_dry_run_only=dry_run_only,
        astro_manual_card_create=manual_card_create,
    )
    fake = _FakeAstroClient()
    app.state.astro_client = fake
    if attach_attempts:
        svc = AstroAlertService(fake, app.state.settings)  # type: ignore[arg-type]
        svc.attempts = _MemAttemptRepo()  # type: ignore[assignment]
        app.state.astro_alert_service = svc
    app.include_router(routes_astro.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])
    return TestClient(app), fake


def test_draft_ingest_token_isolation_and_confirm_flow() -> None:
    client, fake = _build_client(dry_run_only=False)
    plan = _make_plan()
    b64 = base64.urlsafe_b64encode(json.dumps(plan).encode("utf-8")).decode("ascii")

    # 1) 无任何凭据或错误 draft token 拒收
    assert client.post("/api/astro/drafts", json={"plan_b64": b64}).status_code == 401
    assert client.post("/api/astro/drafts", headers={"X-Draft-Token": "wrong"}, json={"plan_b64": b64}).status_code == 401

    # 2) 合法受限 X-Draft-Token 可提交草案（零 Astro 写入）
    r_create = client.post("/api/astro/drafts", headers={"X-Draft-Token": "draft-only-token"}, json={"plan_b64": b64})
    assert r_create.status_code == 200, r_create.text
    draft = r_create.json()
    draft_id = draft["draft_id"]
    assert draft["authoritative_pair"]["status"] is False
    assert draft["authoritative_pair"]["disableOpen"] is True
    assert draft["authoritative_pair"]["disableClose"] is True
    assert fake.added == []

    # 3) 受限 X-Draft-Token 严禁读取或确认提交（必须 401）
    assert client.get(f"/api/astro/drafts/{draft_id}", headers={"X-Draft-Token": "draft-only-token"}).status_code == 401
    assert (
        client.post(
            f"/api/astro/drafts/{draft_id}/confirm",
            headers={"X-Draft-Token": "draft-only-token"},
            json={"confirm_pair_name": "URNM-URNMSTOCK", "no_deadline_confirmed": True},
        ).status_code
        == 401
    )
    assert fake.added == []

    # 4) 管理员认证（64 字符 API Token）读取 + 错名二次确认被拒
    admin_hdr = {"x-api-token": _VALID_API_TOKEN}
    r_get = client.get(f"/api/astro/drafts/{draft_id}", headers=admin_hdr)
    assert r_get.status_code == 200 and r_get.json()["status"] == "pending"

    r_bad_name = client.post(
        f"/api/astro/drafts/{draft_id}/confirm",
        headers=admin_hdr,
        json={"confirm_pair_name": "WRONG-NAME", "no_deadline_confirmed": True},
    )
    assert r_bad_name.status_code == 400
    assert fake.added == []

    # 5) 死线 T-5m~T+2m 重载禁窗默认阻断
    now_ms = int(time.time() * 1000)
    r_blackout = client.post(
        f"/api/astro/drafts/{draft_id}/confirm",
        headers=admin_hdr,
        json={"confirm_pair_name": "URNM-URNMSTOCK", "deadline_ms": now_ms + 60_000},
    )
    assert r_blackout.status_code == 409
    assert "禁窗" in r_blackout.json()["detail"]
    assert fake.added == []

    # 6) 合法确认落盘暂停卡 + 重复确认幂等
    r_ok = client.post(
        f"/api/astro/drafts/{draft_id}/confirm",
        headers=admin_hdr,
        json={"confirm_pair_name": "URNM-URNMSTOCK", "deadline_ms": now_ms + 3_600_000},
    )
    assert r_ok.status_code == 200 and r_ok.json()["ok"] is True
    assert len(fake.added) == 1
    assert fake.added[0]["status"] is False
    assert fake.added[0]["disableOpen"] is True

    r_dup = client.post(
        f"/api/astro/drafts/{draft_id}/confirm",
        headers=admin_hdr,
        json={"confirm_pair_name": "URNM-URNMSTOCK", "deadline_ms": now_ms + 3_600_000},
    )
    assert r_dup.status_code == 200 and r_dup.json()["already_confirmed"] is True
    assert len(fake.added) == 1


def test_security_and_audit_guards_on_origin_main_auth() -> None:
    # 1) 即使 dashboard_auth_disabled=True 或未配认证，草案路由绝不免登放行（必须 401）
    c_bypass, _ = _build_client(auth_enabled=False, dashboard_auth_disabled=True)
    assert c_bypass.get("/api/astro/drafts").status_code == 401

    # 2) ASTRO_DRY_RUN_ONLY=true / ASTRO_MANUAL_CARD_CREATE=false 双闸门拦截真实提交
    c_dry, fake_dry = _build_client(dry_run_only=True, manual_card_create=True)
    r1 = c_dry.post("/api/astro/drafts", headers={"X-Draft-Token": "draft-only-token"}, json={"plan": _make_plan()})
    assert r1.status_code == 200
    did1 = r1.json()["draft_id"]
    admin_hdr = {"x-api-token": _VALID_API_TOKEN}
    assert c_dry.post(
        f"/api/astro/drafts/{did1}/confirm", headers=admin_hdr,
        json={"confirm_pair_name": "URNM-URNMSTOCK", "dry_run": True},
    ).status_code == 200
    assert c_dry.post(
        f"/api/astro/drafts/{did1}/confirm", headers=admin_hdr,
        json={"confirm_pair_name": "URNM-URNMSTOCK", "no_deadline_confirmed": True},
    ).status_code == 403
    assert fake_dry.added == []

    # 0) 未配置 ASTRO_DRAFT_HMAC_SECRET 强制 Fail-Closed 返回 503，绝不静默跳过验签
    c_no_hmac, _ = _build_client(dry_run_only=False, manual_card_create=True, hmac_secret="")
    r_no_hmac = c_no_hmac.post(
        "/api/astro/drafts",
        headers={"X-Draft-Token": "draft-only-token"},
        json={"plan": _make_plan(hmac_secret=None)},
    )
    assert r_no_hmac.status_code == 503

    # 3) HL DEX 绑定、HMAC 签名、deadline_ms=0 及 add 超时落 unknown 防盲重
    c_hmac, fake_h = _build_client(dry_run_only=False, manual_card_create=True, hmac_secret="top-hmac-key")
    hl_bad = _make_plan(hmac_secret=None)
    hl_bad["buy_exchange"] = "hyperliquid"
    hl_bad["buy_raw_symbol"] = "xyz:URNM"
    hl_bad["buy_hl_dex"] = None
    hl_bad["draft_hash"] = compute_draft_hash(hl_bad)
    hl_bad["draft_sig"] = compute_draft_signature(hl_bad["draft_hash"], "top-hmac-key")
    assert c_hmac.post("/api/astro/drafts", headers={"X-Draft-Token": "draft-only-token"}, json={"plan": hl_bad}).status_code == 422

    p_unsigned = _make_plan(hmac_secret=None)
    assert c_hmac.post("/api/astro/drafts", headers={"X-Draft-Token": "draft-only-token"}, json={"plan": p_unsigned}).status_code == 422
    p_signed = dict(p_unsigned, draft_sig=compute_draft_signature(p_unsigned["draft_hash"], "top-hmac-key"))
    r_s = c_hmac.post("/api/astro/drafts", headers={"X-Draft-Token": "draft-only-token"}, json={"plan": p_signed})
    assert r_s.status_code == 200
    did_s = r_s.json()["draft_id"]

    r_dl0 = c_hmac.post(
        f"/api/astro/drafts/{did_s}/confirm", headers=admin_hdr,
        json={"confirm_pair_name": "URNM-URNMSTOCK", "deadline_ms": 0},
    )
    assert r_dl0.status_code == 409 and "正整数" in r_dl0.json()["detail"]

    add_calls = 0

    async def _timeout_add(pair):
        nonlocal add_calls
        add_calls += 1
        raise TimeoutError("upstream timeout")

    fake_h.add_pair = _timeout_add  # type: ignore[method-assign]
    r_t1 = c_hmac.post(
        f"/api/astro/drafts/{did_s}/confirm", headers=admin_hdr,
        json={"confirm_pair_name": "URNM-URNMSTOCK", "no_deadline_confirmed": True},
    )
    assert r_t1.status_code == 409 and add_calls == 1
    assert c_hmac.get(f"/api/astro/drafts/{did_s}", headers=admin_hdr).json()["status"] == "unknown"
    r_t2 = c_hmac.post(
        f"/api/astro/drafts/{did_s}/confirm", headers=admin_hdr,
        json={"confirm_pair_name": "URNM-URNMSTOCK", "no_deadline_confirmed": True},
    )
    assert r_t2.status_code == 409 and "unknown" in r_t2.json()["detail"] and add_calls == 1


def test_draft_confirm_fails_closed_without_attempts_and_rate_limits_ingest() -> None:
    # 1) 缺少统一 attempts 账本时真实 confirm 必须 Fail-Closed 返回 503 且零写 Astro
    c_no_att, fake_no_att = _build_client(dry_run_only=False, manual_card_create=True, attach_attempts=False)
    r_cr = c_no_att.post("/api/astro/drafts", headers={"X-Draft-Token": "draft-only-token"}, json={"plan": _make_plan()})
    assert r_cr.status_code == 200
    did = r_cr.json()["draft_id"]
    r_cf = c_no_att.post(
        f"/api/astro/drafts/{did}/confirm",
        headers={"x-api-token": _VALID_API_TOKEN},
        json={"confirm_pair_name": "URNM-URNMSTOCK", "no_deadline_confirmed": True},
    )
    assert r_cf.status_code == 503 and "attempts" in r_cf.json()["detail"]
    assert fake_no_att.added == []

    # 2) POST /api/astro/drafts 超过每分钟 30 次触发 429 限流
    c_rl, _ = _build_client(dry_run_only=True)
    plan = _make_plan()
    for _ in range(30):
        resp = c_rl.post("/api/astro/drafts", headers={"X-Draft-Token": "draft-only-token"}, json={"plan": plan})
        assert resp.status_code == 200
    resp_31 = c_rl.post("/api/astro/drafts", headers={"X-Draft-Token": "draft-only-token"}, json={"plan": plan})
    assert resp_31.status_code == 429


def test_t017_clear_finished_drafts_protects_active_submitting_unknown_and_attempts() -> None:
    import asyncio
    import aiosqlite
    from app.services.astro_drafts import AstroDraftRecord, AstroDraftStore

    now_ms = int(time.time() * 1000)

    async def _run_db_checks() -> None:
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        try:
            await db.execute(
                """
                CREATE TABLE astro_drafts (
                    draft_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    route_key TEXT NOT NULL,
                    pair_name TEXT NOT NULL,
                    pair_type TEXT NOT NULL,
                    expected_action TEXT NOT NULL,
                    expected_card_id TEXT,
                    expected_state_fingerprint TEXT,
                    plan_json TEXT NOT NULL,
                    authoritative_pair_json TEXT NOT NULL,
                    diff_json TEXT NOT NULL,
                    warnings_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_message TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    confirmed_at_ms INTEGER,
                    updated_at_ms INTEGER NOT NULL
                )
                """
            )
            await db.execute("CREATE TABLE astro_card_attempts (route_key TEXT PRIMARY KEY, state TEXT NOT NULL)")
            await db.execute("INSERT INTO astro_card_attempts VALUES ('rk-keep', 'confirmed')")
            await db.commit()

            store = AstroDraftStore(db=db)

            def _mk(did: str, status: str, expires_delta_ms: int, in_flight: int = 0) -> AstroDraftRecord:
                return AstroDraftRecord(
                    draft_id=did,
                    plan={"pair_type": "FR", "open_spread_pct": "1.0", "close_spread_pct": "0.2"},
                    authoritative_pair={"name": f"{did}-T", "type": "FR", "buyEx": "okx", "sellEx": "bybit"},
                    created_at_ms=now_ms - 60_000,
                    expires_at_ms=now_ms + expires_delta_ms,
                    source="web_session",
                    status=status,
                    in_flight_refs=in_flight,
                )

            recs = [
                _mk("d_confirmed", "confirmed", 60_000),
                _mk("d_failed", "failed", 60_000),
                _mk("d_expired_status", "expired", 60_000),
                _mk("d_pending_expired", "pending", -1_000),
                _mk("d_pending_active", "pending", 120_000),
                _mk("d_submitting", "submitting", -1_000),
                _mk("d_unknown", "unknown", -1_000),
                _mk("d_inflight", "pending", -1_000, in_flight=1),
            ]
            for r in recs:
                store._items[r.draft_id] = r
                await store.persist(r, now_ms=now_ms)

            # 并发调用两次 clear_finished 验证锁安全与幂等
            res1, res2 = await asyncio.gather(
                store.clear_finished(now_ms=now_ms),
                store.clear_finished(now_ms=now_ms),
            )
            assert res1["deleted"] + res2["deleted"] == 4
            remaining_ids = set(store._items.keys())
            assert remaining_ids == {"d_pending_active", "d_submitting", "d_unknown", "d_inflight"}

            async with db.execute("SELECT draft_id FROM astro_drafts") as cur:
                db_ids = {row[0] for row in await cur.fetchall()}
            assert db_ids == {"d_pending_active", "d_submitting", "d_unknown", "d_inflight"}

            async with db.execute("SELECT COUNT(*) FROM astro_card_attempts") as cur:
                att_cnt = (await cur.fetchone())[0]
            assert att_cnt == 1
        finally:
            await db.close()

    asyncio.run(_run_db_checks())

    # 路由级鉴权校验：未登录 401；管理员 token 200 且仅清空已完成/已过期记录
    client, _ = _build_client(dry_run_only=True)
    assert client.post("/api/astro/drafts/clear-finished", json={}).status_code == 401
    store = client.app.state.astro_draft_store = routes_astro._draft_store(  # type: ignore[attr-defined]
        type("Req", (), {"app": client.app})()
    )
    rec_done, _ = store.create(_make_plan(ttl_ms=120_000))
    assert rec_done is not None
    rec_done.status = "confirmed"
    rec_active, _ = store.create(_make_plan(ttl_ms=120_000))
    assert rec_active is not None
    rec_active.status = "pending"

    r_clear = client.post(
        "/api/astro/drafts/clear-finished",
        headers={"x-api-token": _VALID_API_TOKEN},
        json={},
    )
    assert r_clear.status_code == 200, r_clear.text
    body = r_clear.json()
    assert body["ok"] is True and body["deleted"] == 1 and body["remaining"] == 1
    assert store.get(rec_done.draft_id) is None
    assert store.get(rec_active.draft_id) is not None

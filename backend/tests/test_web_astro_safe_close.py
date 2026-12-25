"""G2：一键安全平仓（Safe Close）L3 控制面全分支单测 + 平仓后追踪 + 路由鉴权。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import COOKIE_NAME
from app.db.auth import AuthStore, session_hash
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.main import create_app
from app.models.market import MarketSnapshot, MarketType
from app.models.web_astro_cards import (
    WebAstroCardCommitRequest,
    WebAstroCardPreviewRequest,
    WebAstroCardSafeCloseInput,
)
from app.services import astro_card_core
from app.services.astro_card_core import check_safe_close_eligibility, prepare_web_mutation
from app.services.astro_client import AstroClientError
from app.services.exchange_open_gate import LegOpenGateVerdict
from app.services.position_guardian import (
    SAFE_CLOSE_RESIDUAL_FIRST_SECONDS,
    SAFE_CLOSE_RESIDUAL_INTERVAL_SECONDS,
    PositionGuardianService,
)
from app.services.snapshot_store import SnapshotStore
from app.services.web_astro_cards import WebAstroCardService, WebAstroConflictError


class _StubAstroClient:
    def __init__(self, pairs: list[dict]) -> None:
        self.config = SimpleNamespace(configured=True)
        self.pairs = [dict(p) for p in pairs]
        self.update_calls: list[dict] = []
        self.update_side_effect: Exception | None = None
        self.apply_before_error = False

    async def list_pairs_cached(self) -> list[dict]:
        return [dict(p) for p in self.pairs]

    async def list_pairs_cached_readonly(self):
        return tuple(dict(p) for p in self.pairs)

    async def list_pairs(self) -> list[dict]:
        return [dict(p) for p in self.pairs]

    async def update_pair(self, pair: dict) -> dict:
        self.update_calls.append(dict(pair))
        if self.update_side_effect is not None:
            if self.apply_before_error:
                for i, p in enumerate(self.pairs):
                    if p.get("id") == pair.get("id"):
                        self.pairs[i] = {**p, **pair}
            raise self.update_side_effect
        for i, p in enumerate(self.pairs):
            if p.get("id") == pair.get("id"):
                self.pairs[i] = {**p, **pair}
        return {"code": 0}


class _StubAlertService:
    def __init__(self, attempts=None) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self.attempts = attempts or _StubAttempts()

    @asynccontextmanager
    async def pair_lock(self, key: str):
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            yield


class _StubAttempts:
    def __init__(self, rows=None, fail=False) -> None:
        self.rows = rows or []
        self.fail = fail

    async def get(self, rk: str):
        if self.fail:
            raise RuntimeError("ledger down")
        return next((r for r in self.rows if r.get("route_key") == rk), None)

    async def list_attempts(self, limit: int = 50, state: str | None = None):
        if self.fail:
            raise RuntimeError("ledger down")
        return [r for r in self.rows if state is None or r.get("state") == state][:limit]


class _StubDraftStore:
    def __init__(self, items=None) -> None:
        self._items = items if items is not None else {}


class _StubOpenGate:
    def __init__(self, *, state: str = "ok", probe_error: bool = False, probe_ret=None) -> None:
        self.state = state
        self.probe_error = probe_error
        self.probe_ret = probe_ret

    async def probe_leg_live(self, exchange, market_type, raw_symbol, *, timeout_seconds=1.2):
        if self.probe_error:
            raise TimeoutError("probe timeout")
        return self.probe_ret

    def evaluate_close_leg(self, *, exchange, market_type, raw_symbol, close_side, **kwargs):
        return LegOpenGateVerdict(
            exchange=exchange,
            market_type=market_type.value if hasattr(market_type, "value") else str(market_type),
            raw_symbol=raw_symbol,
            side=close_side,
            state=self.state,  # type: ignore[arg-type]
            reason_code="SPOT_LIMIT" if self.state == "blocked" else "OK",
            title="现货跌停限价墙" if self.state == "blocked" else "ok",
            detail="买一低于最低卖价" if self.state == "blocked" else "",
            authoritative=(self.state == "blocked"),
        )


def _mk_pair(**overrides) -> dict:
    base = {
        "id": "card-1",
        "name": "INIT",
        "type": "FF",
        "buyEx": "gc-binance",
        "sellEx": "gc-gate",
        "status": False,  # 暂停卡也允许一键安全平仓
        "disableOpen": False,
        "disableClose": True,
        "openPosition": "0.02",
        "closePosition": "0.002",
        "maxTradeUSDT": "5000",
        "minNotional": "50",
        "maxNotional": "500",
        "leverage": "3",
        "aExPosition": "2000",
        "bExPosition": "2000",
        "avgOpenAExPrice": "1.0",
        "avgOpenBExPrice": "1.01",
    }
    base.update(overrides)
    return base


def _mk_markets(
    *,
    a_ex: str = "binance",
    b_ex: str = "gate",
    a_mt: MarketType = MarketType.FUTURE,
    b_mt: MarketType = MarketType.FUTURE,
    sym_a: str = "INITUSDT",
    sym_b: str = "INITUSDT",
    bid_a: float = 1.000,
    ask_a: float = 1.002,
    bid_b: float = 1.110,
    ask_b: float = 1.116,
    age_s: float = 1.0,
) -> list[MarketSnapshot]:
    ts = datetime.fromtimestamp(datetime.now(UTC).timestamp() - age_s, tz=UTC)
    return [
        MarketSnapshot(
            exchange=a_ex,
            symbol=sym_a,
            base=sym_a.removesuffix("USDT"),
            quote="USDT",
            market_type=a_mt,
            bid=bid_a,
            ask=ask_a,
            mark_price=(bid_a + ask_a) / 2,
            index_price=bid_a,
            funding_rate_pct=0.0,
            funding_interval_hours=4,
            timestamp=ts,
            raw_symbol=sym_a,
        ),
        MarketSnapshot(
            exchange=b_ex,
            symbol=sym_b,
            base=sym_b.removesuffix("USDT"),
            quote="USDT",
            market_type=b_mt,
            bid=bid_b,
            ask=ask_b,
            mark_price=(bid_b + ask_b) / 2,
            index_price=bid_b,
            funding_rate_pct=-0.55,
            funding_interval_hours=4,
            timestamp=ts,
            raw_symbol=sym_b,
        ),
    ]


async def _build_svc(
    pairs: list[dict],
    markets: list[MarketSnapshot],
    *,
    allow_enable_live: bool = False,
    allow_safe_close: bool = True,
    max_buf: float = 3.0,
    large_cap: float = 5000.0,
    open_gate=None,
    draft_store=None,
    attempts=None,
    runtime_enabled: bool = True,
    dry_run_only: bool = False,
):
    db = await connect_database(":memory:", uri=False)
    await initialize_schema(db)
    store = SnapshotStore()
    store.set_all_markets(markets)
    store.set_markets(markets)
    client = _StubAstroClient(pairs)
    settings = Settings(
        dashboard_auth_disabled=True,
        astro_dry_run_only=dry_run_only,
        web_astro_card_control_enabled=True,
        web_astro_allow_enable_live=allow_enable_live,
        web_astro_allow_safe_close=allow_safe_close,
        safe_close_max_buffer_pct=max_buf,
        web_astro_large_cap_usdt=large_cap,
    )
    state = SimpleNamespace(
        db=db,
        settings=settings,
        snapshot_store=store,
        astro_client=client,
        astro_alert_service=_StubAlertService(attempts=attempts),
        astro_draft_store=draft_store if draft_store is not None else _StubDraftStore(),
        exchange_open_gate=open_gate,
        position_guardian=None,
        mobile_alert_repo=None,
        mobile_push=None,
    )
    guardian = PositionGuardianService(app_state=state, enabled=True, push_enabled=True)
    state.position_guardian = guardian
    svc = WebAstroCardService(db, state)
    await svc.initialize()
    if runtime_enabled:
        await svc.set_runtime_switch(True, source="web", session_hash="sess12345678", client_ip="127.0.0.1", browser_label="test", confirm=True)
    return db, svc, client, store, guardian, state


@pytest.mark.asyncio
async def test_safe_close_atomic_5_fields_paused_card_bypasses_allow_enable_live(monkeypatch) -> None:
    """单次 update_pair 原子 5 项 + 暂停卡绕过 WEB_ASTRO_ALLOW_ENABLE_LIVE=False + 幂等回放。"""
    pair = _mk_pair(status=False, disableOpen=False, disableClose=True, aExPosition="1000", bExPosition="1000")
    db, svc, client, _, guardian, _ = await _build_svc([pair], _mk_markets(), allow_enable_live=False)
    try:
        prev = await svc.preview(
            "card-1",
            WebAstroCardPreviewRequest(kind="safe_close", safe_close=WebAstroCardSafeCloseInput(slippage_buffer_pct=0.5)),
            session_hash="sess12345678",
        )
        assert prev.kind == "safe_close"
        assert prev.risk_level == "L2"
        assert prev.allow_enable_live_blocked is False
        assert prev.allow_safe_close_blocked is False
        assert prev.preview_token is not None
        assert prev.safe_close_meta is not None
        assert prev.safe_close_meta.ttl_seconds == 45
        assert len(prev.diff) == 5

        # 冷却期内提交应被服务端 400 拦截
        with pytest.raises(HTTPException) as exc_cd:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(
                    kind="safe_close",
                    idempotency_key="idem-sc-0001",
                    preview_token=prev.preview_token,
                    confirm_ack=True,
                ),
                session_hash="sess12345678",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_cd.value.status_code == 400

        # 跳过 2s 服务端冷却提交
        orig_time = __import__("time").time
        monkeypatch.setattr("app.services.web_astro_cards.time.time", lambda: orig_time() + 3.0)
        res = await svc.commit(
            "card-1",
            WebAstroCardCommitRequest(
                kind="safe_close",
                idempotency_key="idem-sc-0001",
                preview_token=prev.preview_token,
                confirm_ack=True,
            ),
            session_hash="sess12345678",
            client_ip="127.0.0.1",
            browser_label="Chrome",
        )
        assert res.ok is True and res.replayed is False and res.status == "confirmed"
        # 严格单次 update_pair + 5 项同步原子写入
        assert len(client.update_calls) == 1
        sent_pair = client.update_calls[0]
        assert sent_pair["disableOpen"] is True
        assert sent_pair["openPosition"] == "Infinity"
        assert sent_pair["disableClose"] is False
        assert sent_pair["status"] is True
        assert sent_pair["closePosition"] != "0.002"
        assert guardian.get_active_safe_close("card-1") is not None

        # 幂等重放 -> 零额外 update_pair
        replay = await svc.commit(
            "card-1",
            WebAstroCardCommitRequest(
                kind="safe_close",
                idempotency_key="idem-sc-0001",
                preview_token=prev.preview_token,
                confirm_ack=True,
            ),
            session_hash="sess12345678",
            client_ip="127.0.0.1",
            browser_label="Chrome",
        )
        assert replay.replayed is True and replay.op_id == res.op_id
        assert len(client.update_calls) == 1

        # 跨卡复用同一幂等键 -> 409 IDEMPOTENCY_KEY_MISMATCH
        with pytest.raises(WebAstroConflictError) as exc_mm:
            await svc.commit(
                "card-other",
                WebAstroCardCommitRequest(
                    kind="safe_close",
                    idempotency_key="idem-sc-0001",
                    preview_token=prev.preview_token,
                    confirm_ack=True,
                ),
                session_hash="sess12345678",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_mm.value.code == "IDEMPOTENCY_KEY_MISMATCH"
    finally:
        await db.close()


def test_safe_close_hard_assertion_500_and_fr_roundtrip(monkeypatch) -> None:
    """prepare_web_mutation 禁开硬断言 500 + FR 比值卡往返编码校验 + 缺 regressionValue 422。"""
    pair = _mk_pair()
    monkeypatch.setattr(astro_card_core, "is_live_switches_open", lambda _p: True)
    with pytest.raises(HTTPException) as exc_500:
        prepare_web_mutation(pair, "safe_close", target_close_pct=2.5)
    assert exc_500.value.status_code == 500
    monkeypatch.undo()

    # FR 比值卡：openPosition 必须原样写 "Infinity"，closePosition 经 encode_web_param 往返校验
    fr_pair = _mk_pair(
        name="ETH-BTC",
        type="FR",
        regressionValue="0.05",
        rateMultiply="1",
        openPosition="0.049",
        closePosition="0.0505",
    )
    updated, diff, _ = prepare_web_mutation(fr_pair, "safe_close", target_close_pct=1.25)
    assert updated["openPosition"] == "Infinity"
    assert updated["disableOpen"] is True
    assert updated["disableClose"] is False
    assert updated["status"] is True
    assert updated["closePosition"] != "0.0505"
    assert any("比值" in d.after for d in diff if d.astro_key == "closePosition")

    # FR 缺 regressionValue -> 422
    fr_broken = dict(fr_pair, regressionValue="0")
    with pytest.raises(HTTPException) as exc_422:
        prepare_web_mutation(fr_broken, "safe_close", target_close_pct=1.25)
    assert exc_422.value.status_code == 422


def test_strict_eligibility_and_d4_imbalance_rules() -> None:
    """严格持仓校验：缺字段/非有限/双0/纯单腿硬拒，双腿失衡 >20% 按 D4 允许并标 imbalance。"""
    ok, code, _, _ = check_safe_close_eligibility({"id": "c1", "name": "INIT", "aExPosition": "10"})
    assert not ok and code == "POSITION_DATA_UNVERIFIED"

    ok, code, _, _ = check_safe_close_eligibility(_mk_pair(aExPosition="0", bExPosition="0"))
    assert not ok and code == "CARD_HAS_NO_POSITION"

    ok, code, _, _ = check_safe_close_eligibility(_mk_pair(aExPosition="100", bExPosition="0"))
    assert not ok and code == "SINGLE_LEG_RESIDUE_MANUAL_REQUIRED"

    ok, code, _, imb = check_safe_close_eligibility(
        _mk_pair(aExPosition="2000", bExPosition="1000", avgOpenAExPrice="1.0", avgOpenBExPrice="1.0")
    )
    assert ok is True and code == "" and imb is True


@pytest.mark.asyncio
async def test_spot_exit_wall_blocked_409_and_probe_unknown_l3() -> None:
    """SF/FS/SS 现货退路墙：权威 blocked 直接 409 硬拒绝；探针超时/未知升 L3。"""
    sf_pair = _mk_pair(type="SF", buyEx="bybit", sellEx="gate", aExPosition="500", bExPosition="500")
    sf_markets = _mk_markets(a_ex="bybit", b_ex="gate", a_mt=MarketType.SPOT, b_mt=MarketType.FUTURE)

    # 1) 权威 blocked -> 409 SPOT_EXIT_BLOCKED 硬拒
    db1, svc1, _, _, _, _ = await _build_svc([sf_pair], sf_markets, open_gate=_StubOpenGate(state="blocked"))
    try:
        with pytest.raises(WebAstroConflictError) as exc_blk:
            await svc1.preview("card-1", WebAstroCardPreviewRequest(kind="safe_close"), session_hash="s1")
        assert exc_blk.value.status_code == 409 and exc_blk.value.code == "SPOT_EXIT_BLOCKED"
    finally:
        await db1.close()

    # 2) 探针超时 -> 升 L3 + SAFE_CLOSE_SPOT_PROBE_UNKNOWN + 需输卡名与勾选
    db2, svc2, _, _, _, _ = await _build_svc([sf_pair], sf_markets, open_gate=_StubOpenGate(state="ok", probe_error=True))
    try:
        prev = await svc2.preview("card-1", WebAstroCardPreviewRequest(kind="safe_close"), session_hash="s1")
        assert prev.risk_level == "L3"
        assert "SAFE_CLOSE_SPOT_PROBE_UNKNOWN" in prev.risk_flag_codes
        assert prev.requires_card_name is True and prev.requires_ack is True
    finally:
        await db2.close()


@pytest.mark.asyncio
async def test_bidirectional_spread_drift_409_toctou_and_three_write_generation_gates(monkeypatch) -> None:
    """双向价差漂移 409、锁内归零 ALREADY_CLOSED_TO_ZERO、量变 >5% 409、45s TTL、三道 write_generation 急停。"""
    pair = _mk_pair(aExPosition="1000", bExPosition="1000")
    db, svc, client, store, _, _ = await _build_svc([pair], _mk_markets(bid_a=1.0, ask_a=1.002, bid_b=1.110, ask_b=1.116))
    try:
        prev = await svc.preview(
            "card-1",
            WebAstroCardPreviewRequest(kind="safe_close", safe_close=WebAstroCardSafeCloseInput(slippage_buffer_pct=0.5)),
            session_hash="s1",
        )
        assert prev.preview_token is not None

        base_time = __import__("time").time()
        # 1) 45s TTL 过期 -> 409 PREVIEW_EXPIRED
        monkeypatch.setattr("app.services.web_astro_cards.time.time", lambda: base_time + 46.0)
        with pytest.raises(WebAstroConflictError) as exc_exp:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-exp-001", preview_token=prev.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_exp.value.code == "PREVIEW_EXPIRED"

        # 2) 逆向漂移逼穿保护带 -> 409 SPREAD_DRIFTED_REPREVIEW
        monkeypatch.setattr("app.services.web_astro_cards.time.time", lambda: base_time + 5.0)
        store.set_all_markets(_mk_markets(bid_a=1.0, ask_a=1.002, bid_b=1.130, ask_b=1.136))
        store.set_markets(store.get_all_markets())
        with pytest.raises(WebAstroConflictError) as exc_adv:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-adv-001", preview_token=prev.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_adv.value.code == "SPREAD_DRIFTED_REPREVIEW" and exc_adv.value.card is not None

        # 3) 有利方向大幅回落 > max(1.0, 2*0.5)=1.0% -> 同样 409 SPREAD_DRIFTED_REPREVIEW
        store.set_all_markets(_mk_markets(bid_a=1.0, ask_a=1.002, bid_b=1.080, ask_b=1.085))
        store.set_markets(store.get_all_markets())
        with pytest.raises(WebAstroConflictError) as exc_fav:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-fav-001", preview_token=prev.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_fav.value.code == "SPREAD_DRIFTED_REPREVIEW"

        # 恢复盘口
        store.set_all_markets(_mk_markets(bid_a=1.0, ask_a=1.002, bid_b=1.110, ask_b=1.116))
        store.set_markets(store.get_all_markets())

        # 4) 锁内已归零 -> 409 ALREADY_CLOSED_TO_ZERO（绝不重开卡）
        client.pairs[0]["aExPosition"] = "0"
        client.pairs[0]["bExPosition"] = "0"
        # 清空 10s 限流窗口以便连续测分支
        svc._rate_limiter._windows.clear()
        with pytest.raises(WebAstroConflictError) as exc_zero:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-zero-001", preview_token=prev.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_zero.value.code == "ALREADY_CLOSED_TO_ZERO"
        assert client.update_calls == []

        # 5) 锁内量变 >5% -> 409 POSITION_CHANGED
        client.pairs[0]["aExPosition"] = "1100"
        client.pairs[0]["bExPosition"] = "1000"
        svc._rate_limiter._windows.clear()
        with pytest.raises(WebAstroConflictError) as exc_qty:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-qty-001", preview_token=prev.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_qty.value.code == "POSITION_CHANGED"

        # 6) 三道 write_generation 急停
        client.pairs[0]["aExPosition"] = "1000"
        client.pairs[0]["bExPosition"] = "1000"
        svc._rate_limiter._windows.clear()
        # 第 1 道：签发后触发急停 -> 409 PREVIEW_STALE
        svc._write_generation += 1
        with pytest.raises(WebAstroConflictError) as exc_g1:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-g1-001", preview_token=prev.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_g1.value.code == "PREVIEW_STALE"

        # 第 3 道：紧贴 update_pair 前一刻写代次递增 -> not_applied + 503，零 update_pair 调用
        prev2 = await svc.preview(
            "card-1",
            WebAstroCardPreviewRequest(kind="safe_close", safe_close=WebAstroCardSafeCloseInput(slippage_buffer_pct=0.5)),
            session_hash="s1",
        )
        orig_insert = svc._insert_submitting_op

        async def _insert_then_bump(*args, **kwargs):
            await orig_insert(*args, **kwargs)
            svc._write_generation += 1

        monkeypatch.setattr(svc, "_insert_submitting_op", _insert_then_bump)
        monkeypatch.setattr("app.services.web_astro_cards.time.time", lambda: base_time + 12.0)
        svc._rate_limiter._windows.clear()
        svc._sdk_bucket._timestamps.clear()
        with pytest.raises(HTTPException) as exc_g3:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-g3-001", preview_token=prev2.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_g3.value.status_code == 503
        assert client.update_calls == []
        ops = await svc.list_ops(card_id="card-1")
        assert ops.ops[0].status == "not_applied"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_ambiguous_disconnect_recheck_unknown_and_diverged_reconcile(monkeypatch) -> None:
    """断链回查 confirmed_by_recheck + 未命中 unknown -> reconcile_op diverged 解锁且推送 🟡。"""
    pair = _mk_pair(aExPosition="1000", bExPosition="1000")
    db, svc, client, _, guardian, state = await _build_svc([pair], _mk_markets())
    div_notices: list[dict] = []

    async def _cap_div(**kwargs):
        div_notices.append(kwargs)
        return True

    monkeypatch.setattr(guardian, "notify_safe_close_diverged", _cap_div)
    try:
        # 1) 断链但实际已生效 -> 锁内 2s 回查 confirmed_by_recheck
        prev1 = await svc.preview(
            "card-1",
            WebAstroCardPreviewRequest(kind="safe_close", safe_close=WebAstroCardSafeCloseInput(slippage_buffer_pct=0.5)),
            session_hash="s1",
        )
        client.update_side_effect = AstroClientError("timeout", 504)
        client.apply_before_error = True
        orig_t = __import__("time").time()
        monkeypatch.setattr("app.services.web_astro_cards.time.time", lambda: orig_t + 5.0)
        res1 = await svc.commit(
            "card-1",
            WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-rec-001", preview_token=prev1.preview_token, confirm_ack=True),
            session_hash="s1",
            client_ip="127.0.0.1",
            browser_label="Chrome",
        )
        assert res1.status == "confirmed_by_recheck"

        # 2) 断链且未生效 -> unknown + 409，随后远端被外部改成其他参数 -> reconcile 判 diverged 解锁并通知 Guardian
        svc._rate_limiter._windows.clear()
        client.update_side_effect = None
        client.apply_before_error = False
        client.pairs[0]["closePosition"] = "0.002"
        client.pairs[0]["openPosition"] = "0.02"
        client.pairs[0]["disableOpen"] = False
        prev2 = await svc.preview(
            "card-1",
            WebAstroCardPreviewRequest(kind="safe_close", safe_close=WebAstroCardSafeCloseInput(slippage_buffer_pct=0.5)),
            session_hash="s1",
        )
        client.update_side_effect = AstroClientError("disconnect", 502)
        client.apply_before_error = False
        monkeypatch.setattr("app.services.web_astro_cards.time.time", lambda: orig_t + 10.0)
        with pytest.raises(WebAstroConflictError) as exc_unk:
            await svc.commit(
                "card-1",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-unk-002", preview_token=prev2.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_unk.value.code == "WRITE_OUTCOME_UNKNOWN"
        op_id = exc_unk.value.op_id
        assert op_id is not None

        # 外部只改了部分字段 -> diverged 解锁且绝不自动补写
        client.pairs[0]["disableOpen"] = True
        client.pairs[0]["openPosition"] = "0.05"
        calls_before = len(client.update_calls)
        rec = await svc.reconcile_op(op_id, session_hash="s1")
        assert rec.status == "diverged"
        assert len(client.update_calls) == calls_before  # 绝不自动补写
        assert len(div_notices) == 1 and div_notices[0]["op_id"] == op_id
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_three_ledgers_rate_limits_and_post_close_tracking() -> None:
    """三账本硬拦截（503 缺失 / 409 在途）+ 90s 残仓追踪（最多 3 次）与双腿归零 2 拍卫生横幅。"""
    pair = _mk_pair()
    # 1) attempts 账本故障 -> 503
    db1, svc1, _, _, _, _ = await _build_svc([pair], _mk_markets(), attempts=_StubAttempts(fail=True))
    try:
        with pytest.raises(HTTPException) as exc_503:
            await svc1.preview("card-1", WebAstroCardPreviewRequest(kind="safe_close"), session_hash="s1")
        assert exc_503.value.status_code == 503
    finally:
        await db1.close()

    # 2) 平仓后追踪：90s 残仓最多推 3 次，随后归零连 2 拍推完成 + 挂卫生横幅
    mono = [1000.0]
    state = SimpleNamespace(feishu_notifier=None)
    guardian = PositionGuardianService(app_state=state, enabled=True, push_enabled=True, mono_fn=lambda: mono[0])
    guardian.register_safe_close(card_id="c1", card_name="INIT", symbol="INITUSDT", target_close_pct=12.1, op_id="op-1")

    # +50s 未达 90s -> 不推
    mono[0] = 1050.0
    p0, h0 = guardian._step_safe_close_tracking(
        holding_cards_by_id={}, all_card_status_by_id={"c1": ("INIT", True, True)}, now_m=mono[0], now_ms=1050_000
    )
    assert p0 == [] and h0 == {}

    # +95s / +400s / +710s / +1020s -> 最多推 3 次
    residual_pushed = 0
    for dt in (1095.0, 1400.0, 1710.0, 2020.0):
        mono[0] = dt
        ps, _ = guardian._step_safe_close_tracking(
            holding_cards_by_id={}, all_card_status_by_id={"c1": ("INIT", True, True)}, now_m=dt, now_ms=int(dt * 1000)
        )
        for p in ps:
            p.commit()
            residual_pushed += 1
    assert residual_pushed == 3

    # 双腿归零连 2 拍 -> 推完成 + 卫生横幅
    p_z1, h_z1 = guardian._step_safe_close_tracking(
        holding_cards_by_id={}, all_card_status_by_id={"c1": ("INIT", True, False)}, now_m=2040.0, now_ms=2040_000
    )
    assert p_z1 == [] and h_z1 == {}
    p_z2, h_z2 = guardian._step_safe_close_tracking(
        holding_cards_by_id={}, all_card_status_by_id={"c1": ("INIT", True, False)}, now_m=2055.0, now_ms=2055_000
    )
    assert len(p_z2) == 1 and "安全平仓完成" in p_z2[0].title
    assert "c1" in h_z2 and h_z2["c1"].badge.post_close_hygiene is True


@pytest.mark.asyncio
async def test_guardian_route_auth_401_and_200(tmp_path) -> None:
    """GET /api/astro/cards/{id}/guardian 强制完整会话（无会话 401，只读会话 403，完整会话 200）。"""
    import time as _time
    import httpx
    from app.core.totp import totp_at

    db_path = str(tmp_path / "guardian_route.db")
    totp_secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    app = create_app(
        settings=Settings(
            dashboard_auth_disabled=False,
            dashboard_password="secret-password",
            dashboard_totp_secret=totp_secret,
            database_url=f"sqlite:///{db_path}",
        ),
        start_background_workers=False,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r401 = await client.get("/api/astro/cards/card-1/guardian")
            assert r401.status_code == 401

            auth_store: AuthStore = app.state.auth_store
            now = _time.time()
            cur_counter = int(now // 30)
            ro_res = await auth_store.login(
                password_ok=True,
                secret=totp_secret,
                code=totp_at(totp_secret, cur_counter - 1),
                ip="127.0.0.1",
                browser="test",
                now=now,
                days=7,
                scope="mobile_readonly",
            )
            assert ro_res.token is not None
            client.cookies.set(COOKIE_NAME, ro_res.token)
            r403 = await client.get("/api/astro/cards/card-1/guardian")
            assert r403.status_code == 403

            full_res = await auth_store.login(
                password_ok=True,
                secret=totp_secret,
                code=totp_at(totp_secret, cur_counter),
                ip="127.0.0.1",
                browser="test",
                now=now,
                days=7,
                scope="full",
            )
            assert full_res.token is not None
            client.cookies.set(COOKIE_NAME, full_res.token)
            r200 = await client.get("/api/astro/cards/card-1/guardian")
            assert r200.status_code == 200
            body = r200.json()
            assert body["card_id"] == "card-1"
            assert body["verdict"] == "NEUTRAL_HOLD"


@pytest.mark.asyncio
async def test_l0_reserve_borrow_cap_two_tokens_per_10s(monkeypatch) -> None:
    """常规令牌耗尽时 Safe Close 最多借用 2 枚/10s L0 预留，保证至少 2 枚留给 L0 刹车。"""
    p1 = _mk_pair(id="card-1", name="INIT", aExPosition="500", bExPosition="500")
    p2 = _mk_pair(id="card-2", name="INIT", buyEx="bybit", sellEx="gate", aExPosition="500", bExPosition="500")
    markets = _mk_markets() + _mk_markets(a_ex="bybit", b_ex="gate")
    db, svc, _, _, _, _ = await _build_svc([p1, p2], markets)
    try:
        # 先占满全部 6 枚常规配额
        assert svc._sdk_bucket.acquire(6, is_l0=False) is True
        prev1 = await svc.preview("card-1", WebAstroCardPreviewRequest(kind="safe_close"), session_hash="s1")
        prev2 = await svc.preview("card-2", WebAstroCardPreviewRequest(kind="safe_close"), session_hash="s1")
        base_time = __import__("time").time()
        monkeypatch.setattr("app.services.web_astro_cards.time.time", lambda: base_time + 3.0)
        # 第一笔借用 2 枚 L0 预留成功
        r1 = await svc.commit(
            "card-1",
            WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-borrow-01", preview_token=prev1.preview_token, confirm_ack=True),
            session_hash="s1",
            client_ip="127.0.0.1",
            browser_label="Chrome",
        )
        assert r1.ok is True
        # 第二笔在 10s 内再借 L0 预留必须被 429 挡住，保留剩余 2 枚给纯 L0 刹车
        with pytest.raises(HTTPException) as exc_429:
            await svc.commit(
                "card-2",
                WebAstroCardCommitRequest(kind="safe_close", idempotency_key="idem-borrow-02", preview_token=prev2.preview_token, confirm_ack=True),
                session_hash="s1",
                client_ip="127.0.0.1",
                browser_label="Chrome",
            )
        assert exc_429.value.status_code == 429
        # 纯 L0 刹车仍可取走剩余 2 枚
        assert svc._sdk_bucket.acquire(2, is_l0=True) is True
    finally:
        await db.close()


def test_check_safe_close_eligibility_missing_avg_price_fail_closed() -> None:
    """缺开仓均价时回退标记价算名义失衡；双缺时按 Fail-Closed 保守判失衡强制升 L3。"""
    p_no_avg = _mk_pair(aExPosition="100", bExPosition="100")
    p_no_avg.pop("avgOpenAExPrice", None)
    p_no_avg.pop("avgOpenBExPrice", None)

    # 双缺 -> Fail-Closed 判失衡
    ok0, _, _, imb0 = check_safe_close_eligibility(p_no_avg)
    assert ok0 is True and imb0 is True

    # 提供均衡标记价 -> 不失衡
    ok1, _, _, imb1 = check_safe_close_eligibility(p_no_avg, mark_price_a=1.0, mark_price_b=1.02)
    assert ok1 is True and imb1 is False

    # 提供显著失衡标记价 -> 判失衡
    ok2, _, _, imb2 = check_safe_close_eligibility(p_no_avg, mark_price_a=1.0, mark_price_b=1.5)
    assert ok2 is True and imb2 is True

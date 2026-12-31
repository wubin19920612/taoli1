"""#T076 Web 端新建暂停卡轻推送（new_paused_card + open_params="1"）回归单测。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.api import routes_astro
from app.core.config import Settings
from app.models.mobile import PushKinds
from app.services.astro_alerts import AstroAlertService
from app.services.astro_card_attempts import route_key as attempt_route_key
from app.services.astro_drafts import AstroDraftRecord, AstroDraftStore, card_full_state_fingerprint
from app.services.fcm import PushMessage, SendResult
from app.services.mobile_push import QUEUE_LIMIT, MobilePushService

_KINDS = {
    "near_open": True,
    "near_close": True,
    "fill": True,
    "leg_alert": True,
    "big_spread": True,
    "stale": True,
}


class _MemAttemptRepo:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, object]] = {}

    async def get(self, key: str) -> dict[str, object] | None:
        return self.rows.get(key)

    async def mark_pending(self, pair: dict[str, object], *, source: str, open_enabled: bool) -> str:
        rk = attempt_route_key(pair)
        self.rows[rk] = {
            "route_key": rk,
            "state": "pending",
            "source": source,
            "open_enabled": open_enabled,
            "message": "",
        }
        return rk

    async def mark(self, key: str, state: str, message: str = "") -> None:
        row = self.rows.setdefault(key, {"route_key": key})
        row["state"] = state
        row["message"] = message


class _FakeAstroClient:
    def __init__(self, *, timeout_once_and_land: bool = False, existing: list[dict[str, object]] | None = None) -> None:
        self.cards: list[dict[str, object]] = list(existing or [])
        self.timeout_once_and_land = timeout_once_and_land
        self.updated: list[dict[str, object]] = []

    async def list_pairs(self) -> list[dict[str, object]]:
        return [dict(c) for c in self.cards]

    async def add_pair(self, pair: dict[str, object]) -> dict[str, object]:
        created = dict(pair)
        created.setdefault("id", "new-card-076")
        self.cards.append(created)
        if self.timeout_once_and_land:
            self.timeout_once_and_land = False
            raise TimeoutError("simulated upstream timeout after land")
        return created

    async def update_pair(self, pair: dict[str, object]) -> dict[str, object]:
        self.updated.append(dict(pair))
        for idx, card in enumerate(self.cards):
            if card.get("id") == pair.get("id"):
                self.cards[idx] = dict(pair)
                break
        return dict(pair)


def _paused_pair(card_id: str | None = None) -> dict[str, object]:
    pair: dict[str, object] = {
        "name": "SOL-SOL",
        "type": "FF",
        "buyEx": "binance",
        "sellEx": "bybit",
        "openPosition": "1.2",
        "closePosition": "0.2",
        "status": False,
        "disableOpen": True,
        "disableClose": False,
        "aExPosition": "0",
        "bExPosition": "0",
        "maxTradeUSDT": "500",
        "minNotional": "20",
        "maxNotional": "40",
        "leverage": "2",
    }
    if card_id is not None:
        pair["id"] = card_id
    return pair


def _make_record(
    store: AstroDraftStore,
    *,
    draft_id: str,
    source: str,
    expected_action: str = "CREATE_PAUSED",
    existing_card: dict[str, object] | None = None,
    status: str = "pending",
) -> AstroDraftRecord:
    now_ms = int(time.time() * 1000)
    pair = _paused_pair()
    plan = {
        "symbol": "SOLUSDT",
        "pair_type": "FF",
        "buy_exchange": "binance",
        "sell_exchange": "bybit",
        "buy_raw_symbol": "SOLUSDT",
        "sell_raw_symbol": "SOLUSDT",
        "open_spread_pct": "1.2",
        "close_spread_pct": "0.2",
        "deadline_ms": now_ms + 3_600_000,
    }
    rec = AstroDraftRecord(
        draft_id=draft_id,
        source=source,
        plan=plan,
        authoritative_pair=pair,
        expected_action=expected_action,
        expected_card_id=str(existing_card["id"]) if existing_card else None,
        expected_state_fingerprint=(
            card_full_state_fingerprint(existing_card) if existing_card else None
        ),
        created_at_ms=now_ms,
        expires_at_ms=now_ms + 300_000,
        status=status,
    )
    store._items[draft_id] = rec
    return rec


def _make_request(
    client: _FakeAstroClient,
    store: AstroDraftStore,
    push_service: object,
    *,
    dry_run_only: bool = False,
) -> SimpleNamespace:
    settings = Settings(
        environment="test",
        astro_dry_run_only=dry_run_only,
        astro_manual_card_create=True,
        astro_draft_hmac_secret="unit-test-hmac",
    )
    alert_svc = AstroAlertService(client, settings)  # type: ignore[arg-type]
    alert_svc.attempts = _MemAttemptRepo()  # type: ignore[assignment]
    state = SimpleNamespace(
        settings=settings,
        astro_client=client,
        astro_draft_store=store,
        astro_alert_service=alert_svc,
        mobile_push=push_service,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


def test_push_kinds_and_fcm_open_params_payload() -> None:
    assert PushKinds(**_KINDS).new_paused_card is True
    assert PushKinds(**_KINDS, new_paused_card=False).new_paused_card is False
    with pytest.raises(ValidationError):
        PushKinds(**_KINDS, new_paused_card="false")  # type: ignore[arg-type]

    default_msg = PushMessage("fill", "t", "b", card_id="c1", card_name="BTC")
    assert "open_params" not in default_msg.payload("tok")["message"]["data"]

    new_card_msg = PushMessage(
        "new_paused_card",
        "新建暂停卡：SOL-SOL",
        "body",
        card_id="c-076",
        card_name="SOL-SOL",
        channel="normal",
        open_params=True,
    )
    payload = new_card_msg.payload("tok")["message"]
    assert payload["android"]["notification"]["channel_id"] == "normal"
    assert payload["data"] == {
        "kind": "new_paused_card",
        "card_id": "c-076",
        "card_name": "SOL-SOL",
        "open_params": "1",
    }


async def test_send_and_schedule_new_paused_card_respect_prefs_and_swallow_errors() -> None:
    devices = [
        {"token": "legacy", "session_hash": "s1", "kinds": {}, "last_error": None},
        {"token": "enabled", "session_hash": "s2", "kinds": {"new_paused_card": True}, "last_error": None},
        {"token": "disabled", "session_hash": "s3", "kinds": {"new_paused_card": False}, "last_error": None},
        {"token": "boom", "session_hash": "s4", "kinds": {"new_paused_card": True}, "last_error": None},
    ]
    repo = SimpleNamespace(scan=AsyncMock(return_value=devices), record_result=AsyncMock())

    async def _send(token: str, msg: PushMessage) -> SendResult:
        if token == "boom":
            raise RuntimeError("fcm timeout")
        assert msg.kind == "new_paused_card"
        assert msg.channel == "normal"
        assert msg.card_id == "cid-1"
        assert msg.open_params is True
        return SendResult(True, "ok")

    fcm = SimpleNamespace(enabled=True, send=AsyncMock(side_effect=_send))
    svc = MobilePushService(repo, fcm, AsyncMock())

    sent = await svc.send_new_paused_card(card_id="cid-1", pair_name="SOL-SOL", route="binance→bybit")
    assert sent == 2
    assert {call.args[0] for call in fcm.send.await_args_list} == {"legacy", "enabled", "boom"}

    # schedule_new_paused_card 异步执行且不阻塞调用方
    svc.schedule_new_paused_card(card_id="cid-2", pair_name="ETH-ETH", route="gate→bybit")
    assert len(svc._bg_tasks) == 1
    await asyncio.gather(*list(svc._bg_tasks))
    assert not svc._bg_tasks

    # 队列满时安全跳过，不堆积无界任务
    dummy = asyncio.create_task(asyncio.sleep(0))
    try:
        svc._bg_tasks.add(dummy)
        from app.services import mobile_push as mp_mod

        old_q = mp_mod.QUEUE_LIMIT
        mp_mod.QUEUE_LIMIT = 1
        try:
            before_calls = fcm.send.await_count
            svc.schedule_new_paused_card(card_id="cid-3", pair_name="XRP-XRP")
            assert fcm.send.await_count == before_calls
        finally:
            mp_mod.QUEUE_LIMIT = old_q
    finally:
        await dummy
        svc._bg_tasks.clear()

    # repo.scan 异常被吞并并返 0；fcm.enabled=False 时不发不建任务
    repo.scan.side_effect = RuntimeError("db busy")
    assert await svc.send_new_paused_card(card_id="cid-4", pair_name="ADA-ADA") == 0
    fcm.enabled = False
    assert await svc.send_new_paused_card(card_id="cid-5", pair_name="ADA-ADA") == 0
    svc.schedule_new_paused_card(card_id="cid-5", pair_name="ADA-ADA")
    assert not svc._bg_tasks
    assert QUEUE_LIMIT > 0


async def test_confirm_paused_draft_push_trigger_matrix() -> None:
    store = AstroDraftStore()
    body = routes_astro.AstroDraftConfirmRequest(
        confirm_pair_name="SOL-SOL",
        expected_action="CREATE_PAUSED",
    )

    # 1) Web CREATE_PAUSED 成功新建 -> 触发轻推送
    pusher = SimpleNamespace(schedule_new_paused_card=MagicMock())
    client = _FakeAstroClient()
    req = _make_request(client, store, pusher)
    _make_record(store, draft_id="d-web-ok", source="web_session")
    res = await routes_astro.execute_confirm_paused_draft(
        req, "d-web-ok", body, allowed_sources=frozenset({"web_session"})
    )
    assert res["ok"] is True
    assert res["card_id"] == "new-card-076"
    pusher.schedule_new_paused_card.assert_called_once_with(
        card_id="new-card-076",
        pair_name="SOL-SOL",
        route="binance→bybit",
    )

    # 2) 超时但回查确认已落地 -> 同样触发轻推送
    pusher_recheck = SimpleNamespace(schedule_new_paused_card=MagicMock())
    client_recheck = _FakeAstroClient(timeout_once_and_land=True)
    req_recheck = _make_request(client_recheck, store, pusher_recheck)
    _make_record(store, draft_id="d-web-timeout-land", source="web_session")
    res_recheck = await routes_astro.execute_confirm_paused_draft(
        req_recheck, "d-web-timeout-land", body, allowed_sources=frozenset({"web_session"})
    )
    assert res_recheck["ok"] is True
    pusher_recheck.schedule_new_paused_card.assert_called_once_with(
        card_id="new-card-076",
        pair_name="SOL-SOL",
        route="binance→bybit",
    )

    # 3) dry_run=True -> 不推送
    pusher_dry = SimpleNamespace(schedule_new_paused_card=MagicMock())
    req_dry = _make_request(_FakeAstroClient(), store, pusher_dry)
    _make_record(store, draft_id="d-web-dry", source="web_session")
    res_dry = await routes_astro.execute_confirm_paused_draft(
        req_dry,
        "d-web-dry",
        routes_astro.AstroDraftConfirmRequest(
            confirm_pair_name="SOL-SOL",
            expected_action="CREATE_PAUSED",
            dry_run=True,
        ),
        allowed_sources=frozenset({"web_session"}),
    )
    assert res_dry["dry_run"] is True
    pusher_dry.schedule_new_paused_card.assert_not_called()

    # 4) already_confirmed -> 不重复推
    pusher_dup = SimpleNamespace(schedule_new_paused_card=MagicMock())
    req_dup = _make_request(_FakeAstroClient(), store, pusher_dup)
    _make_record(store, draft_id="d-web-confirmed", source="web_session", status="confirmed")
    res_dup = await routes_astro.execute_confirm_paused_draft(
        req_dup, "d-web-confirmed", body, allowed_sources=frozenset({"web_session"})
    )
    assert res_dup["already_confirmed"] is True
    pusher_dup.schedule_new_paused_card.assert_not_called()

    # 5) UPDATE_PAUSED_EMPTY -> 不推送
    existing = _paused_pair(card_id="existing-1")
    pusher_upd = SimpleNamespace(schedule_new_paused_card=MagicMock())
    req_upd = _make_request(_FakeAstroClient(existing=[existing]), store, pusher_upd)
    _make_record(
        store,
        draft_id="d-web-update",
        source="web_session",
        expected_action="UPDATE_PAUSED_EMPTY",
        existing_card=existing,
    )
    res_upd = await routes_astro.execute_confirm_paused_draft(
        req_upd,
        "d-web-update",
        routes_astro.AstroDraftConfirmRequest(
            confirm_pair_name="SOL-SOL",
            expected_action="UPDATE_PAUSED_EMPTY",
        ),
        allowed_sources=frozenset({"web_session"}),
    )
    assert res_upd["ok"] is True
    pusher_upd.schedule_new_paused_card.assert_not_called()

    # 6) 手机建卡来源（mobile_p256 / mobile_session_direct） -> 不推送
    for idx, src in enumerate(("mobile_p256", "mobile_session_direct")):
        pusher_m = SimpleNamespace(schedule_new_paused_card=MagicMock())
        req_m = _make_request(_FakeAstroClient(), store, pusher_m)
        did = f"d-mob-{idx}"
        _make_record(store, draft_id=did, source=src)
        res_m = await routes_astro.execute_confirm_paused_draft(
            req_m, did, body, allowed_sources=frozenset({src})
        )
        assert res_m["ok"] is True
        pusher_m.schedule_new_paused_card.assert_not_called()

    # 7) 推送调度抛出异常 -> 建卡仍正常返回成功
    pusher_err = SimpleNamespace(schedule_new_paused_card=MagicMock(side_effect=RuntimeError("boom")))
    req_err = _make_request(_FakeAstroClient(), store, pusher_err)
    _make_record(store, draft_id="d-web-push-err", source="web_session")
    res_err = await routes_astro.execute_confirm_paused_draft(
        req_err, "d-web-push-err", body, allowed_sources=frozenset({"web_session"})
    )
    assert res_err["ok"] is True
    assert res_err["card_id"] == "new-card-076"

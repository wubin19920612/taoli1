"""L3 安全删卡全矩阵后端验收测试（覆盖冻结蓝图 §4.1 全部门禁）。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest

from app.db.schema import initialize_schema
from app.services.astro_card_core import check_delete_eligibility, collect_delete_warnings
from app.services.astro_client import AstroClientError, AstroSdkClient, AstroSdkConfig
from app.services.astro_drafts import AstroDraftRecord
from test_web_astro_cards import (
    CARDS_API,
    SECRET_KEY,
    SECRET_PREFIX,
    SECRET_URL,
    WRITE_HEADERS,
    _login,
    _sample_pair,
    _seed_btc_markets,
    fake_clock as fake_clock,  # noqa: PLC0414
    mobile_app as mobile_app,  # noqa: PLC0414
)


def _make_delete_astro_client(pairs: list[dict]) -> AstroSdkClient:
    client = AstroSdkClient(
        AstroSdkConfig(
            base_url=SECRET_URL,
            admin_prefix=SECRET_PREFIX,
            api_key=SECRET_KEY,
        )
    )
    client.list_pairs = AsyncMock(return_value=[p.copy() for p in pairs])
    client.update_pair = AsyncMock(return_value={"code": 0})
    client.delete_pair = AsyncMock(return_value={"code": 0, "message": "pair deleted"})
    return client


@pytest.fixture
async def delete_env(mobile_app, fake_clock):
    app, client = mobile_app
    pair1 = _sample_pair(card_id="card-del-1", name="BTC", status=False, disable_open=True)
    pair2 = _sample_pair(card_id="card-keep-2", name="ETH", status=True, disable_open=False)
    app.state.astro_client = _make_delete_astro_client([pair1, pair2])
    app.state.settings = replace(
        app.state.settings,
        dashboard_api_token="c" * 64,
        web_astro_card_control_enabled=True,
        astro_dry_run_only=False,
        web_astro_allow_enable_live=False,
        web_astro_allow_delete_card=True,
        web_astro_large_cap_usdt=5000.0,
        web_astro_est_mmr_pct=1.0,
    )
    resp = await _login(client, fake_clock.code(-1), scope="full")
    assert resp.status_code == 200
    _seed_btc_markets(app)
    sw = await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    assert sw.status_code == 200
    assert sw.json()["delete_effective"] is True
    return app, client, fake_clock


# ---------------------------------------------------------------------------
# 1. 物理可删资格全矩阵（Fail-Closed）与非阻断温和提示
# ---------------------------------------------------------------------------

def test_delete_eligibility_matrix_and_warnings():
    # 合法空仓暂停卡（disableOpen=True）
    ok_pair = _sample_pair(status=False, disable_open=True, qty_a="0", qty_b="0.0000")
    assert check_delete_eligibility(ok_pair) == (True, "", "")
    assert collect_delete_warnings(ok_pair) == []

    # P1-A：status=False 但 disableOpen=False 允许删除并给黄色提醒
    p1_pair = _sample_pair(status=False, disable_open=False, qty_a=0, qty_b="-0")
    assert check_delete_eligibility(p1_pair) == (True, "", "")
    warns = collect_delete_warnings(p1_pair)
    assert any("禁止开仓" in w for w in warns)

    # 历史开仓均价/历史利润/Infinity 阈值不误杀，但历史均价给温和提示
    hist_pair = _sample_pair(
        status=False,
        disable_open=True,
        open_pos="Infinity",
        close_pos="-Infinity",
        avg_a="99.5",
        avg_b="0",
    )
    hist_pair["profit"] = "18.5"
    hist_pair["realizedProfit"] = "-2.1"
    hist_pair["avgCloseAExPrice"] = "100.2"
    hist_pair["avgCloseBExPrice"] = "100.1"
    assert check_delete_eligibility(hist_pair) == (True, "", "")
    assert any("历史开仓均价" in w for w in collect_delete_warnings(hist_pair))

    # 缺 ID / 缺名称
    assert check_delete_eligibility({**ok_pair, "id": "  "})[1] == "MISSING_CARD_ID"
    assert check_delete_eligibility({**ok_pair, "name": ""})[1] == "INVALID_CARD_NAME"

    # 开关非严格 bool → SWITCH_STATE_UNVERIFIED
    assert check_delete_eligibility({**ok_pair, "status": 0})[1] == "SWITCH_STATE_UNVERIFIED"
    assert check_delete_eligibility({**ok_pair, "disableOpen": "true"})[1] == "SWITCH_STATE_UNVERIFIED"
    assert check_delete_eligibility({**ok_pair, "disableClose": None})[1] == "SWITCH_STATE_UNVERIFIED"

    # 运行中卡片 → CARD_NOT_PAUSED
    assert check_delete_eligibility({**ok_pair, "status": True})[1] == "CARD_NOT_PAUSED"

    # 正负持仓 → CARD_HAS_POSITION
    assert check_delete_eligibility({**ok_pair, "aExPosition": "0.0001"})[1] == "CARD_HAS_POSITION"
    assert check_delete_eligibility({**ok_pair, "bExPosition": "-0.5"})[1] == "CARD_HAS_POSITION"

    # P4-A：持仓字段缺失 / 空串 / None / NaN / Inf / 非数 / bool → POSITION_DATA_UNVERIFIED
    missing_a = dict(ok_pair)
    missing_a.pop("aExPosition")
    assert check_delete_eligibility(missing_a)[1] == "POSITION_DATA_UNVERIFIED"
    for bad_pos in ("", "  ", None, "NaN", "Infinity", "-Infinity", "abc", True, float("nan"), float("inf")):
        assert check_delete_eligibility({**ok_pair, "bExPosition": bad_pos})[1] == "POSITION_DATA_UNVERIFIED"

    # 纵深防御：活跃挂单 / 在途标记 / 未实现盈亏
    for residue_patch in (
        {"aExOpenOrders": "1"},
        {"bExOpenOrders": 2},
        {"openOrders": [{"id": "o1"}]},
        {"openOrderCount": "1"},
        {"pendingOrders": 1},
        {"hasPendingOrder": True},
        {"inFlight": True},
        {"unrealizedProfit": "-0.01"},
        {"uProfit": "0.5"},
    ):
        assert check_delete_eligibility({**ok_pair, **residue_patch})[1] == "ACTIVE_RUNTIME_RESIDUE"

    # 纵深防御零值不误杀
    zero_residue = {
        **ok_pair,
        "aExOpenOrders": "0",
        "openOrders": [],
        "openOrderCount": 0,
        "hasPendingOrder": False,
        "inFlight": False,
        "unrealizedProfit": "0",
        "uProfit": "",
    }
    assert check_delete_eligibility(zero_residue) == (True, "", "")


# ---------------------------------------------------------------------------
# 2. 5 行开关矩阵 & PUT /switch 拒额外字段
# ---------------------------------------------------------------------------

async def test_delete_switch_matrix_and_put_switch_forbids_extra(delete_env):
    app, client, clk = delete_env
    svc = app.state.web_astro_card_service

    # PUT /switch 严禁接受额外字段（如 allow_delete_card）
    bad_sw = await client.put(
        f"{CARDS_API}/switch",
        headers=WRITE_HEADERS,
        json={"enabled": True, "confirm": True, "allow_delete_card": True},
    )
    assert bad_sw.status_code == 422

    # 场景 ①：allow_delete=False（默认）
    app.state.settings = replace(app.state.settings, web_astro_allow_delete_card=False)
    sw1 = (await client.get(f"{CARDS_API}/switch")).json()
    assert sw1["allow_delete_card"] is False
    assert sw1["delete_effective"] is False

    # ①-a 资格通过 → preview 200 allow_delete_card_blocked=True, preview_token=None
    p1 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    assert p1.status_code == 200
    b1 = p1.json()
    assert b1["allow_delete_card_blocked"] is True
    assert b1["preview_token"] is None
    assert b1["risk_level"] == "L3"
    assert b1["cooldown_seconds"] == 5
    assert b1["requires_ack"] is True
    assert b1["requires_card_name"] is True
    assert b1["diff"][0]["direction"] == "delete"

    # ①-b 资格不通过（运行中卡）→ preview 409 CARD_NOT_PAUSED
    p1_ineligible = await client.post(f"{CARDS_API}/card-keep-2/preview", json={"kind": "delete"})
    assert p1_ineligible.status_code == 409
    assert p1_ineligible.json()["code"] == "CARD_NOT_PAUSED"
    assert p1_ineligible.json()["card"]["id"] == "card-keep-2"

    # ①-c commit → 403 DELETE_DISABLED（锁前，零扣桶、零落盘）
    bucket_before = len(svc._sdk_bucket._timestamps)
    ops_before = len((await svc.list_ops()).ops)
    c1 = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-disabled-1",
            "preview_token": "fake.sig",
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert c1.status_code == 403
    assert c1.json()["code"] == "DELETE_DISABLED"
    assert len(svc._sdk_bucket._timestamps) == bucket_before
    assert len((await svc.list_ops()).ops) == ops_before

    # 场景 ②：演练模式（effective=False, dry_run=True, allow_delete=True）
    app.state.settings = replace(app.state.settings, web_astro_allow_delete_card=True, astro_dry_run_only=True)
    p2 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    assert p2.status_code == 200
    assert p2.json()["allow_delete_card_blocked"] is False
    assert p2.json()["preview_token"] is not None
    clk.now += 6
    c2 = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-dryrun-1",
            "preview_token": p2.json()["preview_token"],
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert c2.status_code == 503
    assert app.state.astro_client.delete_pair.call_count == 0

    # 场景 ③：只读模式（effective=False, dry_run=False, allow_delete=True）
    app.state.settings = replace(app.state.settings, astro_dry_run_only=False)
    await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": False})
    p3 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    assert p3.status_code == 200
    assert p3.json()["allow_delete_card_blocked"] is True
    assert p3.json()["preview_token"] is None
    c3 = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-readonly-1",
            "preview_token": "fake.sig",
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert c3.status_code == 503

    # 场景 ④：放行闭环 + 已删后幂等重放 200
    await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    p4 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    assert p4.status_code == 200
    tok4 = p4.json()["preview_token"]
    assert tok4 is not None
    clk.now += 6
    c4 = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-ok-1",
            "preview_token": tok4,
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert c4.status_code == 200
    body4 = c4.json()
    assert body4["deleted"] is True
    assert body4["deleted_card_id"] == "card-del-1"
    assert body4["card"] is None
    assert body4["status"] == "confirmed"
    app.state.astro_client.delete_pair.assert_awaited_once_with("card-del-1")

    # 模拟远端卡片已消失且 token 已过期（+300s），同幂等键重放仍返回 200 replayed=True
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[_sample_pair(card_id="card-keep-2", name="ETH", status=True)])
    clk.now += 300
    replay = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-ok-1",
            "preview_token": tok4,
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    assert replay.json()["deleted"] is True
    assert replay.json()["deleted_card_id"] == "card-del-1"
    assert app.state.astro_client.delete_pair.call_count == 1

    # 同幂等键换卡 → 409 IDEMPOTENCY_KEY_MISMATCH
    mismatch = await client.post(
        f"{CARDS_API}/card-keep-2/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-ok-1",
            "preview_token": tok4,
            "confirm_card_name": "ETH",
            "confirm_ack": True,
        },
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "IDEMPOTENCY_KEY_MISMATCH"


# ---------------------------------------------------------------------------
# 3. 三账本拦截（ops / drafts 含 in_flight_refs & pending & FF↔FR / attempts & 缺失 503）
# ---------------------------------------------------------------------------

async def test_delete_three_ledgers_and_duplicate_id_blocking(delete_env):
    app, client, clk = delete_env
    svc = app.state.web_astro_card_service
    base_pair = _sample_pair(card_id="card-del-1", name="BTC", status=False, disable_open=True)

    # 3.1 重复 ID → 409 DUPLICATE_CARD_ID
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[base_pair.copy(), base_pair.copy()])
    dup = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    assert dup.status_code == 409
    assert dup.json()["code"] == "DUPLICATE_CARD_ID"

    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[base_pair.copy()])

    # 3.2 astro_draft_store：in_flight_refs > 0（即使 status="pending"）→ DRAFT_IN_FLIGHT
    now_ms = int(clk.now * 1000)
    inflight_rec = AstroDraftRecord(
        draft_id="d-inflight",
        plan={},
        authoritative_pair={**base_pair, "type": "FR", "name": "BTC-BTC"},
        created_at_ms=now_ms,
        expires_at_ms=now_ms + 60_000,
        status="pending",
        in_flight_refs=1,
    )
    app.state.astro_draft_store._items["d-inflight"] = inflight_rec
    try:
        r_inf = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
        assert r_inf.status_code == 409
        assert r_inf.json()["code"] == "DRAFT_IN_FLIGHT"
    finally:
        app.state.astro_draft_store._items.pop("d-inflight", None)

    # 3.3 astro_draft_store：未过期 pending → DRAFT_PENDING_TARGET；过期后放行
    pend_rec = AstroDraftRecord(
        draft_id="d-pend",
        plan={},
        authoritative_pair=base_pair.copy(),
        created_at_ms=now_ms,
        expires_at_ms=now_ms + 60_000,
        expected_card_id="card-del-1",
        status="pending",
    )
    app.state.astro_draft_store._items["d-pend"] = pend_rec
    try:
        r_pend = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
        assert r_pend.status_code == 409
        assert r_pend.json()["code"] == "DRAFT_PENDING_TARGET"
        # 过期后不再拦截
        pend_rec.expires_at_ms = now_ms - 1000
        r_ok = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
        assert r_ok.status_code == 200
    finally:
        app.state.astro_draft_store._items.pop("d-pend", None)

    # 3.4 astro_card_attempts：FF 删卡碰 FR 等价路由 pending/unknown → ATTEMPT_UNRESOLVED
    fr_attempt_pair = {
        "name": "BTC-BTC",
        "type": "FR",
        "buyEx": "binance",
        "sellEx": "bybit",
    }
    await app.state.astro_alert_service.attempts.mark_pending(fr_attempt_pair, "manual", False)
    r_att = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    assert r_att.status_code == 409
    assert r_att.json()["code"] == "ATTEMPT_UNRESOLVED"

    # 标记 created 后放行
    from app.services.astro_card_attempts import route_key
    await app.state.astro_alert_service.attempts.mark(route_key(fr_attempt_pair), "created", "done")
    assert (await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})).status_code == 200

    # 3.5 attempts 或 draft_store 账本缺失 → 均 Fail-Closed 503
    orig_attempts = app.state.astro_alert_service.attempts
    app.state.astro_alert_service.attempts = None
    try:
        r_503 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
        assert r_503.status_code == 503
        assert "建卡尝试账本不可用" in r_503.json()["detail"]
    finally:
        app.state.astro_alert_service.attempts = orig_attempts

    orig_draft_store = app.state.astro_draft_store
    app.state.astro_draft_store = None
    try:
        r_draft_503 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
        assert r_draft_503.status_code == 503
        assert "建卡草案账本不可用" in r_draft_503.json()["detail"]
    finally:
        app.state.astro_draft_store = orig_draft_store

    # 3.6 astro_card_ops 存在 unknown → 删卡严禁穿透
    await svc._insert_submitting_op(
        op_id="op_blk_del",
        idempotency_key="idem-blk-del",
        source="web",
        session_hash="12345678",
        client_ip="127.0.0.1",
        browser_label="Chrome",
        card_id="card-del-1",
        card_name="BTC",
        pair_type="FF",
        kind="params",
        risk_level="L1",
        risk_flag_codes=(),
        holding_at_write=False,
        diff=[],
        diff_hash="h",
        before_fp="a",
        after_fp="b",
    )
    await svc._update_op_status("op_blk_del", "unknown")
    r_unk = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    assert r_unk.status_code == 409
    assert r_unk.json()["code"] == "WRITE_OUTCOME_UNKNOWN"
    assert r_unk.json()["op_id"] == "op_blk_del"


# ---------------------------------------------------------------------------
# 4. commit 对抗、TOCTOU 与三道 write_generation 急停
# ---------------------------------------------------------------------------

async def test_delete_commit_adversarial_toctou_and_three_write_gen_gates(delete_env):
    app, client, clk = delete_env
    svc = app.state.web_astro_card_service
    pair1 = _sample_pair(card_id="card-del-1", name="BTC", status=False, disable_open=True)
    pair2 = _sample_pair(card_id="card-keep-2", name="ETH", status=True, disable_open=False)

    # Pydantic validator：delete 禁止携带 toggle / changes，且缺 confirm_ack 拒绝
    assert (
        await client.post(
            f"{CARDS_API}/card-del-1/preview",
            json={"kind": "delete", "toggle": {"field": "status", "value": False}},
        )
    ).status_code == 422
    assert (
        await client.post(
            f"{CARDS_API}/card-del-1/commit",
            headers=WRITE_HEADERS,
            json={
                "kind": "delete",
                "idempotency_key": "idem-bad-ack-1",
                "preview_token": "a.b",
                "confirm_card_name": "BTC",
                "confirm_ack": False,
            },
        )
    ).status_code == 422

    # 正常预览
    prev = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    assert prev.status_code == 200
    tok = prev.json()["preview_token"]

    # 冷却未到 (<5s) → 400
    clk.now += 2
    too_fast = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-cd-fast",
            "preview_token": tok,
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert too_fast.status_code == 400 and "冷却" in too_fast.json()["detail"]

    # 错卡名 → 422 CARD_NAME_MISMATCH
    clk.now += 4
    wrong_name = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-wrong-name",
            "preview_token": tok,
            "confirm_card_name": "ETH",
            "confirm_ack": True,
        },
    )
    assert wrong_name.status_code == 422
    assert wrong_name.json()["code"] == "CARD_NAME_MISMATCH"

    # TOCTOU：锁内无缓存重读发现卡片产生持仓 → 409 CARD_HAS_POSITION（不落 op、不调 delete）
    holding_pair = _sample_pair(card_id="card-del-1", name="BTC", status=False, disable_open=True, qty_a="0.5")
    app.state.astro_client.list_pairs = AsyncMock(return_value=[holding_pair, pair2.copy()])
    ops_before = len((await svc.list_ops()).ops)
    toctou = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-toctou-pos",
            "preview_token": tok,
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert toctou.status_code == 409
    assert toctou.json()["code"] == "CARD_HAS_POSITION"
    assert toctou.json()["card"]["holding"] is True
    assert app.state.astro_client.delete_pair.call_count == 0
    assert len((await svc.list_ops()).ops) == ops_before

    # 门禁①：锁等待期间触发一键只读 → 503 且零 delete、零 op；且旧 token 重新开启后报 PREVIEW_STALE
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy(), pair2.copy()])
    prev_g1 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    tok_g1 = prev_g1.json()["preview_token"]
    clk.now += 6
    lock = app.state.astro_alert_service.pair_lock("BTC")
    async with lock:
        task_g1 = asyncio.create_task(
            client.post(
                f"{CARDS_API}/card-del-1/commit",
                headers=WRITE_HEADERS,
                json={
                    "kind": "delete",
                    "idempotency_key": "idem-gate-1",
                    "preview_token": tok_g1,
                    "confirm_card_name": "BTC",
                    "confirm_ack": True,
                },
            )
        )
        await asyncio.sleep(0.05)
        await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": False})
    res_g1 = await task_g1
    assert res_g1.status_code == 503
    assert app.state.astro_client.delete_pair.call_count == 0

    # 重开开关后，旧代次 token → 409 PREVIEW_STALE
    await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    stale_res = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-stale-gen",
            "preview_token": tok_g1,
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert stale_res.status_code == 409
    assert stale_res.json()["code"] == "PREVIEW_STALE"

    # 门禁②：锁内无缓存 list_pairs 期间一键只读 → 503 且零 delete、零 op
    svc._sdk_bucket._timestamps.clear()
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy(), pair2.copy()])
    prev_g2 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    tok_g2 = prev_g2.json()["preview_token"]
    clk.now += 6
    entered_reread = asyncio.Event()
    release_reread = asyncio.Event()

    async def _slow_list():
        entered_reread.set()
        await release_reread.wait()
        return [pair1.copy(), pair2.copy()]

    app.state.astro_client.list_pairs = AsyncMock(side_effect=_slow_list)
    task_g2 = asyncio.create_task(
        client.post(
            f"{CARDS_API}/card-del-1/commit",
            headers=WRITE_HEADERS,
            json={
                "kind": "delete",
                "idempotency_key": "idem-gate-2",
                "preview_token": tok_g2,
                "confirm_card_name": "BTC",
                "confirm_ack": True,
            },
        )
    )
    await entered_reread.wait()
    await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": False})
    release_reread.set()
    res_g2 = await task_g2
    assert res_g2.status_code == 503
    assert app.state.astro_client.delete_pair.call_count == 0

    # 门禁③：已写入 submitting 后紧贴发出前触发只读 → 503，op 改 not_applied / ABORTED_BY_READONLY，零 delete
    await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    svc._sdk_bucket._timestamps.clear()
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy(), pair2.copy()])
    prev_g3 = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    tok_g3 = prev_g3.json()["preview_token"]
    clk.now += 6

    orig_insert = svc._insert_submitting_op

    async def _insert_then_kill(**kwargs):
        await orig_insert(**kwargs)
        await svc.set_runtime_switch(
            False, source="web", session_hash="12345678", client_ip="127.0.0.1", browser_label="test", confirm=False
        )

    svc._insert_submitting_op = _insert_then_kill  # type: ignore[method-assign]
    try:
        res_g3 = await client.post(
            f"{CARDS_API}/card-del-1/commit",
            headers=WRITE_HEADERS,
            json={
                "kind": "delete",
                "idempotency_key": "idem-gate-3",
                "preview_token": tok_g3,
                "confirm_card_name": "BTC",
                "confirm_ack": True,
            },
        )
    finally:
        svc._insert_submitting_op = orig_insert  # type: ignore[method-assign]

    assert res_g3.status_code == 503
    assert app.state.astro_client.delete_pair.call_count == 0
    ops_g3 = [o for o in (await svc.list_ops(card_id="card-del-1")).ops if o.idempotency_key == "idem-gate-3"]
    assert len(ops_g3) == 1
    assert ops_g3[0].status == "not_applied"
    assert ops_g3[0].error_code == "ABORTED_BY_READONLY"


# ---------------------------------------------------------------------------
# 5. 上游 HTTP 200 code=-1 / 4xx 拒绝与凭据脱敏 + 2s 回查（空列表防护）+ 反转三态对账
# ---------------------------------------------------------------------------

async def test_delete_rejection_redaction_recheck_empty_guard_and_reconcile(delete_env, caplog):
    app, client, clk = delete_env
    svc = app.state.web_astro_card_service
    pair1 = _sample_pair(card_id="card-del-1", name="BTC", status=False, disable_open=True)
    pair2 = _sample_pair(card_id="card-keep-2", name="ETH", status=True, disable_open=False)

    # 5.1 HTTP 200 code=-1（包含敏感字符串）→ failed / ASTRO_REJECTED, HTTP 502，零泄漏
    prev_rej = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    clk.now += 6
    app.state.astro_client.delete_pair = AsyncMock(
        side_effect=AstroClientError(
            f"pair not found at {SECRET_URL}/{SECRET_PREFIX}?k={SECRET_KEY}",
            502,
            has_response_body=False,
            astro_code=-1,
        )
    )
    with caplog.at_level("INFO"):
        r_rej = await client.post(
            f"{CARDS_API}/card-del-1/commit",
            headers=WRITE_HEADERS,
            json={
                "kind": "delete",
                "idempotency_key": "idem-del-code-neg1",
                "preview_token": prev_rej.json()["preview_token"],
                "confirm_card_name": "BTC",
                "confirm_ack": True,
            },
        )
    assert r_rej.status_code == 502
    assert r_rej.json()["detail"] == "Astro 上游明确拒绝删除请求（未发生变更）"
    ops_all = await client.get(f"{CARDS_API}/ops")
    combined = r_rej.text + ops_all.text + caplog.text
    for secret in (SECRET_URL, SECRET_PREFIX, SECRET_KEY):
        assert secret not in combined
    rej_op = [o for o in ops_all.json()["ops"] if o["idempotency_key"] == "idem-del-code-neg1"][0]
    assert rej_op["status"] == "failed"
    assert rej_op["error_code"] == "ASTRO_REJECTED"

    # 5.2 断链 2s 回查：before_total_cards=2 但回查返回 [] → 空列表防护生效，绝不假阳性确认！
    svc._sdk_bucket._timestamps.clear()
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy(), pair2.copy()])
    prev_empty = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    clk.now += 6
    # 锁内无缓存重读返回 2 张卡；回查返回 []
    app.state.astro_client.list_pairs = AsyncMock(side_effect=[[pair1.copy(), pair2.copy()], []])
    app.state.astro_client.delete_pair = AsyncMock(side_effect=AstroClientError("504 timeout", 504))
    r_empty = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-empty-guard",
            "preview_token": prev_empty.json()["preview_token"],
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert r_empty.status_code == 409
    assert r_empty.json()["code"] == "WRITE_OUTCOME_UNKNOWN"
    op_empty_id = r_empty.json()["op_id"]

    # 5.3 反转对账：远端仍返回 [] 且 before_total_cards=2 → 409 RECONCILE_INCONCLUSIVE，op 保持 unknown
    app.state.astro_client.list_pairs = AsyncMock(return_value=[])
    rec_inc = await client.post(f"{CARDS_API}/ops/{op_empty_id}/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_inc.status_code == 409
    assert rec_inc.json()["code"] == "RECONCILE_INCONCLUSIVE"
    still_unk = [o for o in (await svc.list_ops(card_id="card-del-1")).ops if o.id == op_empty_id][0]
    assert still_unk.status == "unknown"

    # 5.4 反转对账：远端只剩 pair2（card-del-1 已消失）→ confirmed, deleted=True, card=None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair2.copy()])
    rec_gone = await client.post(f"{CARDS_API}/ops/{op_empty_id}/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_gone.status_code == 200
    assert rec_gone.json()["status"] == "confirmed"
    assert rec_gone.json()["deleted"] is True
    assert rec_gone.json()["card"] is None

    # 5.5 反转对账：卡仍在且指纹未变+严格零仓 → not_applied；有持仓或指纹变化 → diverged；重复 ID → diverged
    svc._sdk_bucket._timestamps.clear()
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy(), pair2.copy()])
    prev_stay = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    clk.now += 6
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy(), pair2.copy()])
    app.state.astro_client.delete_pair = AsyncMock(side_effect=AstroClientError("502 bad gw", 502))
    r_stay = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-still-there",
            "preview_token": prev_stay.json()["preview_token"],
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert r_stay.status_code == 409
    op_stay_id = r_stay.json()["op_id"]
    rec_na = await client.post(f"{CARDS_API}/ops/{op_stay_id}/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_na.status_code == 200
    assert rec_na.json()["status"] == "not_applied"
    assert rec_na.json()["deleted"] is False
    assert rec_na.json()["card"]["id"] == "card-del-1"

    # 插入一条 unknown 删卡记录测「指纹相同但出现持仓 → diverged」
    from app.services.astro_card_core import config_fingerprint
    await svc._insert_submitting_op(
        op_id="op_del_div_pos",
        idempotency_key="idem-del-div-pos",
        source="web",
        session_hash="12345678",
        client_ip="127.0.0.1",
        browser_label="Chrome",
        card_id="card-del-1",
        card_name="BTC",
        pair_type="FF",
        kind="delete",
        risk_level="L3",
        risk_flag_codes=("DELETE_PAUSED_EMPTY_CARD",),
        holding_at_write=False,
        diff=[{"field": "card_lifecycle", "before_total_cards": 2}],
        diff_hash="h_del",
        before_fp=config_fingerprint(pair1),
        after_fp="__DELETED__",
    )
    await svc._update_op_status("op_del_div_pos", "unknown")
    app.state.astro_client.list_pairs = AsyncMock(return_value=[{**pair1, "aExPosition": "0.2"}, pair2.copy()])
    rec_div_pos = await client.post(f"{CARDS_API}/ops/op_del_div_pos/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_div_pos.status_code == 200
    assert rec_div_pos.json()["status"] == "diverged"
    assert rec_div_pos.json()["deleted"] is False
    assert rec_div_pos.json()["card"]["holding"] is True

    # 重复 ID 对账 → diverged / DUPLICATE_CARD_ID_ON_RECONCILE
    await svc._insert_submitting_op(
        op_id="op_del_dup",
        idempotency_key="idem-del-dup",
        source="web",
        session_hash="12345678",
        client_ip="127.0.0.1",
        browser_label="Chrome",
        card_id="card-del-1",
        card_name="BTC",
        pair_type="FF",
        kind="delete",
        risk_level="L3",
        risk_flag_codes=("DELETE_PAUSED_EMPTY_CARD",),
        holding_at_write=False,
        diff=[{"field": "card_lifecycle", "before_total_cards": 2}],
        diff_hash="h_del",
        before_fp=config_fingerprint(pair1),
        after_fp="__DELETED__",
    )
    await svc._update_op_status("op_del_dup", "unknown")
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy(), pair1.copy()])
    rec_dup = await client.post(f"{CARDS_API}/ops/op_del_dup/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_dup.status_code == 200
    assert rec_dup.json()["status"] == "diverged"
    assert rec_dup.json()["card"] is None

    # 5.6 断链 2s 回查命中确认删除（唯一卡 before_total_cards=1 且回查返回 [] 应确认成功）
    svc._sdk_bucket._timestamps.clear()
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy()])
    prev_single = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    clk.now += 6
    app.state.astro_client.list_pairs = AsyncMock(side_effect=[[pair1.copy()], []])
    app.state.astro_client.delete_pair = AsyncMock(side_effect=AstroClientError("504 timeout", 504))
    r_single = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "delete",
            "idempotency_key": "idem-del-single-recheck",
            "preview_token": prev_single.json()["preview_token"],
            "confirm_card_name": "BTC",
            "confirm_ack": True,
        },
    )
    assert r_single.status_code == 200
    assert r_single.json()["status"] == "confirmed_by_recheck"
    assert r_single.json()["deleted"] is True

    # 5.7 diff_json 缺失 before_total_cards 时对账遇空列表应 Fail-Closed 返回 409 RECONCILE_INCONCLUSIVE
    await svc._insert_submitting_op(
        op_id="op_del_missing_btc",
        idempotency_key="idem-del-missing-btc",
        source="web",
        session_hash="12345678",
        client_ip="127.0.0.1",
        browser_label="Chrome",
        card_id="card-del-1",
        card_name="BTC",
        pair_type="FF",
        kind="delete",
        risk_level="L3",
        risk_flag_codes=("DELETE_PAUSED_EMPTY_CARD",),
        holding_at_write=False,
        diff=[],
        diff_hash="h_del",
        before_fp=config_fingerprint(pair1),
        after_fp="__DELETED__",
    )
    await svc._update_op_status("op_del_missing_btc", "unknown")
    app.state.astro_client.list_pairs = AsyncMock(return_value=[])
    rec_missing_btc = await client.post(
        f"{CARDS_API}/ops/op_del_missing_btc/reconcile", headers=WRITE_HEADERS, json={}
    )
    assert rec_missing_btc.status_code == 409
    assert rec_missing_btc.json()["code"] == "RECONCILE_INCONCLUSIVE"


# ---------------------------------------------------------------------------
# 6. SQLite 无损幂等迁移（老库迁移 / 双次幂等 / 残留 __mig 自愈 / 早期缺列兼容 / 缺必填列 Fail-Closed）
# ---------------------------------------------------------------------------

async def test_sqlite_astro_card_ops_migration_lossless_idempotent_and_self_healing(tmp_path):
    db_path = tmp_path / "legacy_ops.db"
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        # 构造不含 'delete' 且缺 diff_hash 的早期表 + 残留 __mig 脏表
        await db.executescript(
            """
            CREATE TABLE astro_card_ops (
              id TEXT PRIMARY KEY,
              idempotency_key TEXT NOT NULL UNIQUE,
              created_at_ms INTEGER NOT NULL,
              updated_at_ms INTEGER NOT NULL,
              source TEXT NOT NULL CHECK(source IN ('web','web_l0','mobile_kill')),
              session_hash_prefix TEXT NOT NULL DEFAULT '',
              client_ip TEXT NOT NULL DEFAULT '',
              browser_label TEXT NOT NULL DEFAULT '',
              card_id TEXT NOT NULL DEFAULT '',
              card_name TEXT NOT NULL DEFAULT '',
              pair_type TEXT NOT NULL DEFAULT '',
              kind TEXT NOT NULL CHECK(kind IN ('control','params','switch','reconcile')),
              risk_level TEXT NOT NULL DEFAULT 'L0',
              risk_flag_codes TEXT NOT NULL DEFAULT '[]',
              holding_at_write INTEGER NOT NULL DEFAULT 0,
              diff_json TEXT NOT NULL DEFAULT '[]',
              before_fp TEXT NOT NULL DEFAULT '',
              after_fp TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL CHECK(status IN ('submitting','confirmed','confirmed_by_recheck','failed','unknown','not_applied','diverged')),
              error_code TEXT NOT NULL DEFAULT '',
              message TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO astro_card_ops(
              id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name, kind, status
            ) VALUES ('op_old_1', 'idem_old_1', 1000, 1000, 'web', 'c1', 'BTC', 'params', 'confirmed');
            CREATE TABLE astro_card_ops__mig (junk INTEGER);
            INSERT INTO astro_card_ops__mig VALUES (1);
            """
        )
        await db.commit()

        # 第一次迁移：无损保留老行 + 清理 __mig + 补 diff_hash='' + 允许插入 kind='delete'
        await initialize_schema(db)
        # 第二次运行：幂等短路无错
        await initialize_schema(db)

        async with db.execute("SELECT name FROM sqlite_master WHERE name='astro_card_ops__mig'") as cur:
            assert await cur.fetchone() is None

        async with db.execute("SELECT id, diff_hash, kind FROM astro_card_ops WHERE id='op_old_1'") as cur:
            old_row = await cur.fetchone()
        assert old_row is not None
        assert old_row["diff_hash"] == ""
        assert old_row["kind"] == "params"

        await db.execute(
            """
            INSERT INTO astro_card_ops(
              id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name, kind, status
            ) VALUES ('op_new_del', 'idem_new_del', 2000, 2000, 'web', 'c1', 'BTC', 'delete', 'confirmed')
            """
        )
        await db.commit()

        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='astro_card_ops'"
        ) as cur:
            idx_names = {r["name"] for r in await cur.fetchall()}
        assert "idx_astro_card_ops_card_status" in idx_names
        assert "idx_astro_card_ops_created" in idx_names

    # 破损库缺无默认必需列（status）→ Fail-Closed 抛错
    broken_path = tmp_path / "broken_ops.db"
    async with aiosqlite.connect(broken_path) as db:
        db.row_factory = aiosqlite.Row
        await db.executescript(
            """
            CREATE TABLE astro_card_ops (
              id TEXT PRIMARY KEY,
              idempotency_key TEXT NOT NULL UNIQUE,
              created_at_ms INTEGER NOT NULL,
              updated_at_ms INTEGER NOT NULL,
              source TEXT NOT NULL,
              kind TEXT NOT NULL CHECK(kind IN ('control','params'))
            );
            """
        )
        await db.commit()
        with pytest.raises(RuntimeError, match="缺少必需列"):
            await initialize_schema(db)


# ---------------------------------------------------------------------------
# 7. CancelledError 取消安全落盘 unknown + update_pair HTTP 200 code=-1 不破既有语义
# ---------------------------------------------------------------------------

async def test_delete_cancelled_error_and_update_http200_neg1_compat(delete_env):
    app, client, clk = delete_env
    svc = app.state.web_astro_card_service
    pair1 = _sample_pair(card_id="card-del-1", name="BTC", status=False, disable_open=True)
    pair2 = _sample_pair(card_id="card-keep-2", name="ETH", status=True, disable_open=False)

    # 7.1 update_pair 遇到 HTTP 200 code=-1（astro_code=-1, explicitly_rejected=False）仍走回查→unknown，不破既有语义
    prev_upd = await client.post(
        f"{CARDS_API}/card-del-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 800}},
    )
    assert prev_upd.status_code == 200
    clk.now += 3
    app.state.astro_client.update_pair = AsyncMock(
        side_effect=AstroClientError("biz err", 502, has_response_body=False, astro_code=-1)
    )
    r_upd = await client.post(
        f"{CARDS_API}/card-del-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-upd-code-neg1",
            "preview_token": prev_upd.json()["preview_token"],
            "changes": {"max_trade_usdt": 800},
        },
    )
    assert r_upd.status_code == 409
    assert r_upd.json()["code"] == "WRITE_OUTCOME_UNKNOWN"
    # 清理该 unknown 以便继续测试删卡取消
    await svc._update_op_status(r_upd.json()["op_id"], "not_applied", message="cleanup")

    # 7.2 CancelledError 发生于 delete_pair 时，通过 shield 落盘为 unknown / REQUEST_CANCELLED
    svc._sdk_bucket._timestamps.clear()
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair1.copy(), pair2.copy()])
    prev_c = await client.post(f"{CARDS_API}/card-del-1/preview", json={"kind": "delete"})
    clk.now += 6
    entered = asyncio.Event()

    async def _hang_delete(_cid):
        entered.set()
        await asyncio.sleep(10)

    app.state.astro_client.delete_pair = AsyncMock(side_effect=_hang_delete)
    from app.models.web_astro_cards import WebAstroCardCommitRequest

    sess_hash = (await app.state.auth_store.authenticate(client.cookies.get("taoli1_session"), clk.now))[0]
    task = asyncio.create_task(
        svc.commit(
            "card-del-1",
            WebAstroCardCommitRequest(
                kind="delete",
                idempotency_key="idem-del-cancel-1",
                preview_token=prev_c.json()["preview_token"],
                confirm_card_name="BTC",
                confirm_ack=True,
            ),
            session_hash=sess_hash,
            client_ip="127.0.0.1",
            browser_label="Chrome",
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ops = [o for o in (await svc.list_ops(card_id="card-del-1")).ops if o.idempotency_key == "idem-del-cancel-1"]
    assert len(ops) == 1
    assert ops[0].status == "unknown"
    assert ops[0].error_code == "REQUEST_CANCELLED"


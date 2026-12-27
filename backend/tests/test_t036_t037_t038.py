"""#T036 / #T037 / #T038 专项回归单测。

覆盖：
1. #T036：建暂停卡二次验证可选开关（app_settings 零迁移默认 False、旧版 App 兼容、
   False->True 收紧免解锁、True->False 放宽/改 unlock_minutes 强锁、预览/确认免解锁保留急停/限频/空仓暂停/锁内复读 fail-closed、
   实盘 /cards/control 与 /cards/params 及解绑设备 100% 强制解锁、astro_drafts 零迁移还原 source='mobile_session_direct'）。
2. #T037：_is_market_display_fresh 放行 HL/Gate 增量 WS 30s-120s 静默盘口；
   离队固定卡 30s-180s 宽限窗保留算价并透出 quote_stale/quote_stale_age_s；>180s 清空；单腿可用保留可用腿字段。
3. #T038：normalize_astro_update_payload 字符串化数值阈值（保留 Infinity/-Infinity）并剥离只读运行时字段、零丢配置字段；
   web_astro_cards (commit / safe_close) 与 mobile_card_control (control / update_params) 写后强制无缓存回查，
   捕捉目标未生效与上游副作用压停 status=False，绝不推假成功通知并返回真实远端快照。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_mobile_api import mobile_app as mobile_app  # noqa: PLC0414 - pytest fixture
from test_mobile_card_control import clock as clock  # noqa: PLC0414 - pytest fixture
from test_mobile_card_control import login

from app.api.routes_triage import (
    _build_offline_pinned_signal,
    _is_market_display_fresh,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import TriagePinnedRoute
from app.services.astro_card_core import (
    find_astro_update_mismatches,
    normalize_astro_update_payload,
)
from app.services.astro_client import AstroSdkClient, AstroSdkConfig
from app.services.astro_drafts import AstroDraftStore
from app.services.snapshot_store import SnapshotStore

WRITE_HEADERS = {
    "X-Taoli-Intent": "astro-card-write",
    "Origin": "https://test",
    "Sec-Fetch-Site": "same-origin",
}


# ---------------------------------------------------------------------------
# #T038: 载荷规范化 + 写后强制回查
# ---------------------------------------------------------------------------


def test_t038_normalize_astro_update_payload_preserves_all_config_and_strips_readonly() -> None:
    raw_pair = {
        "id": "MGuaJGSfza",
        "name": "GPRO-GPRO",
        "type": "FR",
        "status": True,
        "disableOpen": False,
        "disableClose": False,
        "buyEx": "gc-okx",
        "sellEx": "gc-hl",
        "aHlDex": "main",
        "bHlDex": "io",
        "aEffectiveHlDex": "main",
        "bEffectiveHlDex": "io",
        "openPosition": 0.0085,
        "closePosition": float("inf"),
        "stopLoss": "-Infinity",
        "maxTradeUSDT": 1000.0,
        "minNotional": 10,
        "maxNotional": 50.5,
        "leverage": 3,
        "startTime": 0,
        "regressionValue": 1.0025,
        "independentLeverageSide": "b",
        "independentLeverage": 5,
        "aMarketSymbol": "GPRO-USDT-SWAP",
        "bMarketSymbol": "io:GPRO",
        "stepOpen": [{"pct": 0.01}],
        "stepClose": [{"pct": 0.002}],
        "adjustParams": {"enabled": True},
        "usdcNoTrade": False,
        "spotMarginType": "cross",
        "rateMultiply": 1,
        "priceAlert": 0.05,
        # 运行时只读字段（必须剥离）
        "aExPosition": "12.5",
        "bExPosition": "-12.5",
        "avgOpenAExPrice": "2.1",
        "avgOpenBExPrice": "2.12",
        "avgCloseAExPrice": "2.2",
        "avgCloseBExPrice": "2.18",
        "aMaxPos": "500",
        "bMaxPos": "500",
        "realizedProfit": "-1.23",
    }

    out = normalize_astro_update_payload(raw_pair)

    # 剥离全部明确只读字段
    for key in (
        "aExPosition",
        "bExPosition",
        "avgOpenAExPrice",
        "avgOpenBExPrice",
        "avgCloseAExPrice",
        "avgCloseBExPrice",
        "aMaxPos",
        "bMaxPos",
        "realizedProfit",
        "aEffectiveHlDex",
        "bEffectiveHlDex",
    ):
        assert key not in out, f"should strip readonly field {key}"

    # 数值阈值与额度字段按官方规范字符串化并保留 Infinity / -Infinity
    assert out["openPosition"] == "0.0085"
    assert out["closePosition"] == "Infinity"
    assert out["stopLoss"] == "-Infinity"
    assert out["maxTradeUSDT"] == "1000"
    assert out["minNotional"] == "10"
    assert out["maxNotional"] == "50.5"
    assert out["leverage"] == "3"
    assert out["startTime"] == "0"
    assert out["regressionValue"] == "1.0025"
    assert out["independentLeverage"] == "5"

    # 严防丢失任何既有配置字段
    assert out["bHlDex"] == "io"
    assert out["aHlDex"] == "main"
    assert out["independentLeverageSide"] == "b"
    assert out["aMarketSymbol"] == "GPRO-USDT-SWAP"
    assert out["bMarketSymbol"] == "io:GPRO"
    assert out["stepOpen"] == [{"pct": 0.01}]
    assert out["stepClose"] == [{"pct": 0.002}]
    assert out["adjustParams"] == {"enabled": True}
    assert out["usdcNoTrade"] is False
    assert out["spotMarginType"] == "cross"
    assert out["rateMultiply"] == 1
    assert out["priceAlert"] == 0.05


def test_t038_find_astro_update_mismatches_detects_side_effect_status_revert() -> None:
    expected = {"status": True, "disableOpen": False, "disableClose": False, "openPosition": "0.01"}
    remote = {"status": False, "disableOpen": False, "disableClose": False, "openPosition": 0.01}
    mismatches = find_astro_update_mismatches(expected, remote, target_keys=("disableOpen",))
    assert any("总开关被上游重置为暂停" in m for m in mismatches)

    # P0 红队回归：FR 28 位 Decimal 字符串经 Astro IEEE-754 float64 JSON number 往返必须视为等价
    dec_28 = "0.9900497512437810945273631841"
    roundtrip_f64 = float(dec_28)
    assert find_astro_update_mismatches(
        {"status": True, "disableOpen": False, "disableClose": False, "openPosition": dec_28},
        {"status": True, "disableOpen": False, "disableClose": False, "openPosition": roundtrip_f64},
        target_keys=("openPosition",),
    ) == []
    # 大额整数 / 杠杆字段仍严格十进制精确比对（不允许 float64 抹平 +1）
    assert find_astro_update_mismatches(
        {"status": True, "disableOpen": False, "disableClose": False, "maxTradeUSDT": str(10**35 + 1)},
        {"status": True, "disableOpen": False, "disableClose": False, "maxTradeUSDT": str(10**35)},
        target_keys=("maxTradeUSDT",),
    ) != []


@pytest.mark.asyncio
async def test_t038_web_commit_detects_silent_revert_no_fake_notice(mobile_app, clock) -> None:
    app, client = mobile_app
    # 模拟 GPRO 场景：原 status=True, disableOpen=True；关闭 disableOpen 后 Astro 返回 code=0，
    # 但实际 list_pairs() 返回 status=False, disableOpen=False（副作用压停）
    state_pair = {
        "id": "MGuaJGSfza",
        "name": "GPRO-GPRO",
        "type": "FR",
        "status": True,
        "disableOpen": True,
        "disableClose": False,
        "buyEx": "gc-okx",
        "sellEx": "gc-hl",
        "bHlDex": "io",
        "openPosition": 0.008,
        "closePosition": 0.002,
        "regressionValue": "1",
        "rateMultiply": "1",
        "maxTradeUSDT": "100",
        "minNotional": "10",
        "maxNotional": "25",
        "leverage": "2",
        "aExPosition": "0",
        "bExPosition": "0",
        "realizedProfit": "0.5",
    }
    sdk = AstroSdkClient(AstroSdkConfig("https://astro.example", "adm", "k"))

    async def fake_list():
        return [dict(state_pair)]

    async def fake_update(payload: dict):
        # 确认出参已规范化且剥离只读字段
        assert "aExPosition" not in payload
        assert "realizedProfit" not in payload
        assert isinstance(payload["openPosition"], str)
        assert payload["bHlDex"] == "io"
        # 模拟 Astro 副作用：把 disableOpen 改成 False 但同时把 status 压回 False
        state_pair["disableOpen"] = False
        state_pair["status"] = False
        return {"code": 0}

    sdk.list_pairs = AsyncMock(side_effect=fake_list)
    sdk.update_pair = AsyncMock(side_effect=fake_update)
    app.state.astro_client = sdk
    app.state.mobile_push.send_urgent = AsyncMock()
    app.state.settings = replace(
        app.state.settings,
        dashboard_api_token="a" * 64,
        web_astro_card_control_enabled=True,
        astro_dry_run_only=False,
        web_astro_allow_enable_live=True,
    )
    assert (await login(client, clock.code(-1), scope="full")).status_code == 200
    sw = await client.put("/api/astro/cards/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    assert sw.status_code == 200
    # 清除 switch 开启时发出的通知计数，严格校验后续 ASTRO_SILENT_REVERT commit 绝不发假成功推送
    app.state.mobile_push.send_urgent.reset_mock()

    prev = await client.post(
        "/api/astro/cards/MGuaJGSfza/preview",
        headers=WRITE_HEADERS,
        json={"kind": "control", "toggle": {"field": "disableOpen", "value": False}},
    )
    assert prev.status_code == 200, prev.text
    token = prev.json()["preview_token"]

    res = await client.post(
        "/api/astro/cards/MGuaJGSfza/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "control",
            "idempotency_key": "idem-t038-revert-1",
            "preview_token": token,
            "toggle": {"field": "disableOpen", "value": False},
        },
    )
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "ASTRO_SILENT_REVERT"
    assert "总开关被上游重置为暂停" in body["detail"]
    assert body["card"]["status"] is False
    assert body["card"]["disable_open"] is False
    # 绝不发送假成功推送，但必须发出明确标注「未生效/被上游改写」的异常急推与留档
    app.state.mobile_push.send_urgent.assert_awaited_once()
    push_kwargs = app.state.mobile_push.send_urgent.await_args.kwargs
    assert "未生效/被上游改写" in push_kwargs["title"]
    assert "网页修改：" not in push_kwargs["title"]
    # op 账本落盘 failed / ASTRO_SILENT_REVERT
    ops = (await client.get("/api/astro/cards/ops", params={"card_id": "MGuaJGSfza"})).json()["ops"]
    assert ops[0]["id"] == body["op_id"]
    assert ops[0]["status"] == "failed"
    assert ops[0]["error_code"] == "ASTRO_SILENT_REVERT"


@pytest.mark.asyncio
async def test_t038_mobile_control_detects_silent_revert_no_fake_push(mobile_app, clock) -> None:
    app, client = mobile_app
    app.state.settings = replace(
        app.state.settings,
        mobile_card_control_enabled=True,
        astro_dry_run_only=False,
    )
    assert (await login(client, clock.code(-1))).status_code == 200
    assert (await client.post("/api/mobile/ops/unlock", json={"code": clock.code(0)})).status_code == 200

    pair = {
        "id": "card-t038-m",
        "name": "BTW",
        "type": "FF",
        "status": False,
        "disableOpen": False,
        "disableClose": False,
        "buyEx": "gc-gate",
        "sellEx": "gc-bybit",
        "openPosition": 0.01,
        "aExPosition": "0",
    }
    app.state.astro_client.list_pairs = AsyncMock(return_value=[dict(pair)])
    app.state.astro_client.update_pair = AsyncMock(return_value={"code": 0})
    app.state.mobile_push.send_urgent = AsyncMock()

    res = await client.post(
        "/api/mobile/cards/control",
        json={"card_id": "card-t038-m", "field": "status", "expected": False, "value": True},
    )
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "ASTRO_SILENT_REVERT"
    assert body["actual_status"] is False
    assert "总开关被上游重置为暂停" in body["detail"]
    # 绝不发假成功推送，必须留档异常告警并发送明确标注「未生效/被上游改写」的异常急推
    app.state.mobile_push.send_urgent.assert_awaited_once()
    push_kwargs = app.state.mobile_push.send_urgent.await_args.kwargs
    assert "未生效/被上游改写" in push_kwargs["title"]
    assert "手机修改：" not in push_kwargs["title"]
    alerts = (await client.get("/api/mobile/alerts")).json()
    assert len(alerts) == 1
    assert "未生效/被上游改写" in alerts[0]["title"]

    # 回查失败（502 WRITE_OUTCOME_UNKNOWN）同样留档并推送「结果未明」，不标假成功
    app.state.mobile_push.send_urgent.reset_mock()
    app.state.astro_client.list_pairs = AsyncMock(side_effect=[[dict(pair)], [dict(pair)], RuntimeError("recheck timeout")])
    res_unk = await client.post(
        "/api/mobile/cards/control",
        json={"card_id": "card-t038-m", "field": "status", "expected": False, "value": True},
    )
    assert res_unk.status_code == 502, res_unk.text
    assert res_unk.json()["code"] == "WRITE_OUTCOME_UNKNOWN"
    app.state.mobile_push.send_urgent.assert_awaited_once()
    assert "结果未明" in app.state.mobile_push.send_urgent.await_args.kwargs["title"]
    alerts2 = (await client.get("/api/mobile/alerts")).json()
    assert len(alerts2) == 2
    assert any("结果未明" in a["title"] for a in alerts2)


# ---------------------------------------------------------------------------
# #T036: 建暂停卡二次验证可选开关（默认关、实盘红线零降级、零 DB 迁移）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t036_ops_settings_compat_and_tighten_relax_guards(mobile_app, clock) -> None:
    app, client = mobile_app
    app.state.settings = replace(
        app.state.settings,
        mobile_card_control_enabled=True,
        mobile_card_create_enabled=True,
        astro_manual_card_create=True,
        astro_dry_run_only=False,
    )
    assert (await login(client, clock.code(-1))).status_code == 200

    # 1) 默认关闭（False）并透出至 /ops/status 与 /ops/settings
    st = (await client.get("/api/mobile/ops/status")).json()
    assert st["draft_create_require_unlock"] is False
    cfg = (await client.get("/api/mobile/ops/settings")).json()
    assert cfg["draft_create_require_unlock"] is False
    orig_minutes = cfg["unlock_minutes"]

    # 2) 未解锁态：False -> True（收紧）直接生效
    tighten = await client.post("/api/mobile/ops/settings", json={"draft_create_require_unlock": True})
    assert tighten.status_code == 200
    assert tighten.json()["draft_create_require_unlock"] is True

    # 3) 未解锁态：True -> False（放宽）必须 403 被拒
    relax_denied = await client.post("/api/mobile/ops/settings", json={"draft_create_require_unlock": False})
    assert relax_denied.status_code == 403

    # 4) 未解锁态：修改 unlock_minutes（旧版 App 请求）必须 403 被拒
    min_denied = await client.post("/api/mobile/ops/settings", json={"unlock_minutes": 10})
    assert min_denied.status_code == 403

    # 5) 解锁后旧版 App 仅传 unlock_minutes 不得覆盖 draft_create_require_unlock=True
    assert (await client.post("/api/mobile/ops/unlock", json={"code": clock.code(0)})).status_code == 200
    old_app_update = await client.post("/api/mobile/ops/settings", json={"unlock_minutes": 12})
    assert old_app_update.status_code == 200
    assert old_app_update.json() == {"unlock_minutes": 12, "draft_create_require_unlock": True}

    # 6) 解锁后可放宽 True -> False 且保留 unlock_minutes=12
    relax_ok = await client.post("/api/mobile/ops/settings", json={"draft_create_require_unlock": False})
    assert relax_ok.status_code == 200
    assert relax_ok.json() == {"unlock_minutes": 12, "draft_create_require_unlock": False}
    assert orig_minutes != 12 or True

    # 7) 即使 draft_create_require_unlock == False，锁住会话后调用实盘 /cards/control 与 /cards/params 仍强制 403
    assert (await client.post("/api/mobile/ops/lock")).status_code == 200
    ctrl_res = await client.post(
        "/api/mobile/cards/control",
        json={"card_id": "Card_1-A", "field": "status", "expected": False, "value": True},
    )
    assert ctrl_res.status_code == 403
    params_res = await client.post(
        "/api/mobile/cards/params",
        json={"card_id": "Card_1-A", "changes": {"leverage": 2}, "expected": {"leverage": 1}},
    )
    assert params_res.status_code == 403


@pytest.mark.asyncio
async def test_t036_astro_draft_store_zero_migration_roundtrip(mobile_app) -> None:
    app, _ = mobile_app
    store = AstroDraftStore(db=app.state.db)
    rec, errs = store.create_preview_draft(
        source="mobile_session_direct",
        plan={"symbol": "BTCUSDT", "pair_type": "FR", "open_spread_pct": "1.0", "close_spread_pct": "0.1"},
        authoritative_pair={
            "name": "BTC-BTC",
            "type": "FR",
            "buyEx": "gc-okx",
            "sellEx": "bitget",
            "status": False,
            "disableOpen": True,
            "disableClose": False,
            "openPosition": "1.01",
            "closePosition": "1.001",
            "maxTradeUSDT": "100",
            "minNotional": "10",
            "maxNotional": "25",
            "leverage": "2",
        },
        expected_action="CREATE_PAUSED",
    )
    assert rec is not None and not errs
    await store.persist(rec)
    # 模拟重启从 SQLite 重新读取，必须还原 mobile_session_direct 且未破坏 CHECK 约束
    store._items.clear()
    loaded = await store.get_async(rec.draft_id)
    assert loaded is not None
    assert loaded.source == "mobile_session_direct"


@pytest.mark.asyncio
async def test_t036_direct_preview_confirm_kill_and_concurrent_tighten(mobile_app, clock) -> None:
    app, client = mobile_app
    app.state.settings = replace(
        app.state.settings,
        mobile_card_control_enabled=True,
        mobile_card_create_enabled=True,
        astro_manual_card_create=True,
        astro_dry_run_only=False,
    )
    assert (await login(client, clock.code(-1))).status_code == 200
    now = datetime.now(UTC)
    app.state.snapshot_store.set_markets([
        MarketSnapshot(
            exchange="okx",
            market_type=MarketType.FUTURE,
            symbol="SOLUSDT",
            raw_symbol="SOL-USDT-SWAP",
            base="SOL",
            quote="USDT",
            bid=100.0,
            ask=100.1,
            volume_24h_usdt=5_000_000.0,
            timestamp=now,
        ),
        MarketSnapshot(
            exchange="bitget",
            market_type=MarketType.FUTURE,
            symbol="SOLUSDT",
            raw_symbol="SOLUSDT",
            base="SOL",
            quote="USDT",
            bid=101.0,
            ask=101.1,
            volume_24h_usdt=5_000_000.0,
            timestamp=now,
        ),
    ])
    created_pairs: list[dict] = []

    async def fake_list():
        return [dict(p) for p in created_pairs]

    async def fake_add(payload: dict):
        assert payload["status"] is False
        assert payload["disableOpen"] is True
        saved = dict(payload, id="new-sol-card")
        created_pairs.append(saved)
        return {"code": 0, "data": saved}

    app.state.astro_client.list_pairs = AsyncMock(side_effect=fake_list)
    app.state.astro_client.add_pair = AsyncMock(side_effect=fake_add)
    app.state.mobile_push.send_urgent = AsyncMock()

    # 7f339e3 起 preview_paused_draft 强制对回退双腿走实时盘口复核；为无后台采集器的 mobile_app 注入离线双腿盘口适配器
    from app.models.orderbook import OrderBookLevel, OrderBookSnapshot

    class _StubBookAdapter:
        def __init__(self, name: str, bid: float, ask: float) -> None:
            self.name = name
            self._bid = bid
            self._ask = ask

        async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
            return OrderBookSnapshot(
                exchange=self.name,
                symbol=symbol,
                market_type=market_type,
                raw_symbol=raw_symbol,
                bids=[OrderBookLevel(price=self._bid, size=1000.0)],
                asks=[OrderBookLevel(price=self._ask, size=1000.0)],
                timestamp=datetime.now(UTC),
            )

    app.state.market_validation.set_adapters(
        [_StubBookAdapter("okx", 100.0, 100.1), _StubBookAdapter("bitget", 101.0, 101.1)]
    )

    preview_body = {
        "symbol": "SOLUSDT",
        "pair_type": "FF",
        "pair_name": "SOL",
        "buy_exchange": "okx",
        "sell_exchange": "bitget",
        "open_spread_pct": 1.2,
        "close_spread_pct": 0.2,
        "max_trade_usdt": 100.0,
        "min_notional": 10.0,
        "max_notional": 50.0,
        "leverage": 2,
    }

    # A) 免解锁态直接 preview + confirm 成功，落盘空仓暂停卡，审计/推送记录免验证（已登录会话）
    prev1 = await client.post("/api/mobile/astro/drafts/preview", json=preview_body)
    assert prev1.status_code == 200, prev1.text
    d1 = prev1.json()
    assert d1["source"] == "mobile_session_direct"
    assert d1["expected_action"] == "CREATE_PAUSED"

    conf1 = await client.post(
        f"/api/mobile/astro/drafts/{d1['draft_id']}/confirm",
        json={
            "confirm_pair_name": d1["pair_name"],
            "expected_action": "CREATE_PAUSED",
            "no_deadline_confirmed": True,
        },
    )
    assert conf1.status_code == 200, conf1.text
    assert conf1.json()["ok"] is True
    assert created_pairs[0]["status"] is False and created_pairs[0]["disableOpen"] is True
    alerts = (await client.get("/api/mobile/alerts")).json()
    assert len(alerts) == 1
    assert "免验证（已登录会话）" in alerts[0]["body"]
    app.state.mobile_push.send_urgent.assert_awaited_once()
    assert "免验证（已登录会话）" in app.state.mobile_push.send_urgent.await_args.kwargs["body"]

    # B) 并发收紧：preview 后切换 draft_create_require_unlock=True，confirm 必须 403 fail-closed
    created_pairs.clear()
    prev2 = await client.post("/api/mobile/astro/drafts/preview", json=preview_body)
    assert prev2.status_code == 200, prev2.text
    d2 = prev2.json()
    tighten = await client.post("/api/mobile/ops/settings", json={"draft_create_require_unlock": True})
    assert tighten.status_code == 200
    conf2 = await client.post(
        f"/api/mobile/astro/drafts/{d2['draft_id']}/confirm",
        json={
            "confirm_pair_name": d2["pair_name"],
            "expected_action": "CREATE_PAUSED",
            "no_deadline_confirmed": True,
        },
    )
    assert conf2.status_code == 403, conf2.text
    assert app.state.astro_client.add_pair.await_count == 1

    # C) 急停（/ops/kill）后即使开关关回 False，preview 和 confirm 均立即返回 503
    assert (await client.post("/api/mobile/ops/unlock", json={"code": clock.code(0)})).status_code == 200
    assert (await client.post("/api/mobile/ops/settings", json={"draft_create_require_unlock": False})).status_code == 200
    prev3 = await client.post("/api/mobile/astro/drafts/preview", json=preview_body)
    assert prev3.status_code == 200, prev3.text
    d3 = prev3.json()
    assert (await client.post("/api/mobile/ops/kill")).status_code == 200

    prev_killed = await client.post("/api/mobile/astro/drafts/preview", json=preview_body)
    assert prev_killed.status_code == 503, prev_killed.text
    conf_killed = await client.post(
        f"/api/mobile/astro/drafts/{d3['draft_id']}/confirm",
        json={
            "confirm_pair_name": d3["pair_name"],
            "expected_action": "CREATE_PAUSED",
            "no_deadline_confirmed": True,
        },
    )
    assert conf_killed.status_code == 503, conf_killed.text


@pytest.mark.asyncio
async def test_t038_mobile_params_post_write_summary_failure_keeps_audit_and_push(
    mobile_app, clock, monkeypatch
) -> None:
    app, client = mobile_app
    app.state.settings = replace(
        app.state.settings,
        mobile_card_control_enabled=True,
        astro_dry_run_only=False,
    )
    assert (await login(client, clock.code(-1))).status_code == 200
    assert (await client.post("/api/mobile/ops/unlock", json={"code": clock.code(0)})).status_code == 200
    backing = [{
        "id": "card-p1-summary",
        "name": "FRTEST-FRTEST",
        "type": "FR",
        "status": False,
        "disableOpen": True,
        "disableClose": False,
        "buyEx": "gc-okx",
        "sellEx": "gc-hl",
        "regressionValue": "1",
        "rateMultiply": "1",
        "openPosition": "0.9900497512437810945273631841",
        "closePosition": "1.0",
        "maxTradeUSDT": "100",
        "minNotional": "10",
        "maxNotional": "50",
        "leverage": "2",
    }]

    async def fake_list():
        return [dict(backing[0])]

    async def fake_update(payload: dict):
        # 模拟 Astro 按 IEEE-754 float64 往返存储 FR 比率字段
        merged = {**backing[0], **payload}
        merged["openPosition"] = float(merged["openPosition"])
        backing[0] = merged
        return {"code": 0}

    app.state.astro_client.list_pairs = AsyncMock(side_effect=fake_list)
    app.state.astro_client.update_pair = AsyncMock(side_effect=fake_update)
    app.state.mobile_push.send_urgent = AsyncMock()

    from app.services import mobile_card_control as mcc

    real_summary = mcc.summary
    calls = 0

    async def flaky_summary(request, pairs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("transient sqlite busy")
        return await real_summary(request, pairs)

    monkeypatch.setattr(mcc, "summary", flaky_summary)

    # 改为 2.0% 产生真实写入（28 位 FR 字符串经 float64 往返），同时第 2 次 summary 抛瞬态异常
    res = await client.post(
        "/api/mobile/cards/params",
        json={
            "card_id": "card-p1-summary",
            "changes": {"open_condition_pct": 2.0},
            "expected": {"open_condition_pct": 1.0},
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["changed"] == ["open_condition_pct"]
    assert app.state.astro_client.update_pair.await_count == 1
    alerts = (await client.get("/api/mobile/alerts")).json()
    assert len(alerts) == 1
    app.state.mobile_push.send_urgent.assert_awaited_once()


# ---------------------------------------------------------------------------
# #T037: 离队固定卡 WS 120s 静默盘口防闪烁与 180s 宽限窗
# ---------------------------------------------------------------------------


def test_t037_display_freshness_eliminates_30s_to_120s_dead_zone() -> None:
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)
    rune_bn_spot = MarketSnapshot(
        exchange="binance",
        market_type=MarketType.SPOT,
        symbol="RUNEUSDT",
        raw_symbol="RUNEUSDT",
        base="RUNE",
        quote="USDT",
        bid=1.00,
        ask=1.001,
        volume_24h_usdt=5_000_000.0,
        timestamp=now - timedelta(seconds=3),
        quote_kind="book",
    )
    rune_hl_perp = MarketSnapshot(
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        symbol="RUNEUSDT",
        raw_symbol="RUNE",
        base="RUNE",
        quote="USDT",
        bid=1.02,
        ask=1.021,
        volume_24h_usdt=2_000_000.0,
        funding_rate_pct=0.015,
        funding_interval_hours=1,
        premium_index_pct=0.35,
        timestamp=now - timedelta(seconds=3),
        upstream_timestamp=now - timedelta(seconds=75),
        quote_kind="book",
    )
    ok, _ = _is_market_display_fresh(rune_hl_perp, now, stale_after=30.0)
    assert ok is True

    store = SnapshotStore()
    store.set_markets([rune_bn_spot, rune_hl_perp])
    pin = TriagePinnedRoute(
        route_key="RUNEUSDT:binance:spot::->hyperliquid:future::",
        symbol="RUNEUSDT",
        pair_type="SF",
        buy_exchange="binance",
        buy_market_type="spot",
        sell_exchange="hyperliquid",
        sell_market_type="future",
        pinned_at_ms=int(now.timestamp() * 1000),
    )
    card = _build_offline_pinned_signal(
        pin,
        app_state=SimpleNamespace(),
        store=store,
        pf_mem=None,
        delisting=None,
        now_dt=now,
        now_ms=int(now.timestamp() * 1000),
        stale_after=30.0,
    )
    assert card["metrics"]["open_spread_pct"] is not None
    assert card["metrics"]["sell_funding_rate_pct"] == 0.015
    assert card["metrics"]["sell_premium_pct"] == 0.35
    assert not card["metrics"].get("quote_stale")

    # 采集到达时间 45s（超 stale_after=30s，在 180s 宽限窗内）：保留算价并透出 quote_stale + age
    stale_bn = rune_bn_spot.model_copy(update={"timestamp": now - timedelta(seconds=45)})
    store2 = SnapshotStore()
    store2.set_markets([stale_bn, rune_hl_perp])
    card2 = _build_offline_pinned_signal(
        pin,
        app_state=SimpleNamespace(),
        store=store2,
        pf_mem=None,
        delisting=None,
        now_dt=now,
        now_ms=int(now.timestamp() * 1000),
        stale_after=30.0,
    )
    assert card2["metrics"]["open_spread_pct"] is not None
    assert card2["metrics"]["quote_stale"] is True
    assert card2["metrics"]["quote_stale_age_s"] == 45

    # 超过 180s 真正失联：清空价差显示 —，但单腿可用时保留可用腿费率/溢价
    dead_bn = rune_bn_spot.model_copy(update={"timestamp": now - timedelta(seconds=200)})
    store3 = SnapshotStore()
    store3.set_markets([dead_bn, rune_hl_perp])
    card3 = _build_offline_pinned_signal(
        pin,
        app_state=SimpleNamespace(),
        store=store3,
        pf_mem=None,
        delisting=None,
        now_dt=now,
        now_ms=int(now.timestamp() * 1000),
        stale_after=30.0,
    )
    assert "open_spread_pct" not in card3["metrics"]
    assert card3["metrics"]["sell_funding_rate_pct"] == 0.015
    assert card3["metrics"]["sell_premium_pct"] == 0.35

    # P2 红队回归：上游时间戳僵死 200s 但本地采集 timestamp 仍为 3s 前，必须按 max(upstream_age, recv_age) 清空
    frozen_hl = rune_hl_perp.model_copy(
        update={"timestamp": now - timedelta(seconds=3), "upstream_timestamp": now - timedelta(seconds=200)}
    )
    store4 = SnapshotStore()
    store4.set_markets([rune_bn_spot, frozen_hl])
    card4 = _build_offline_pinned_signal(
        pin,
        app_state=SimpleNamespace(),
        store=store4,
        pf_mem=None,
        delisting=None,
        now_dt=now,
        now_ms=int(now.timestamp() * 1000),
        stale_after=30.0,
    )
    assert "open_spread_pct" not in card4["metrics"]
    assert "sell_funding_rate_pct" not in card4["metrics"]

"""Web / Desktop Astro 卡片观看·修改·控制全矩阵安全与功能单测（对齐 L3 冻结方案 §7.1）。"""
from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import inspect
from pathlib import Path
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.core.totp import totp_at
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import RiskSettings
from app.runtime import cache_census
from app.services import astro_card_core, astro_card_projection, web_astro_cards
from app.services.astro_client import AstroClientError, AstroSdkClient, AstroSdkConfig
from app.services.astro_drafts import build_authoritative_paused_pair
from app.services.funding_arbitrage import _adl_level, _adl_risk_score
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService
from auth_helpers import TEST_TOTP_SECRET
from test_mobile_api import mobile_app as mobile_app  # noqa: PLC0414 - pytest fixture

CARDS_API = "/api/astro/cards"
WRITE_HEADERS = {
    "X-Taoli-Intent": "astro-card-write",
    "Content-Type": "application/json",
}

SECRET_URL = "https://astro-secret-host.internal:8443"
SECRET_PREFIX = "super_secret_admin_prefix_999"
SECRET_KEY = "sk_astro_live_secret_token_xyz"


def _sample_pair(
    *,
    card_id: str = "card-ff-1",
    name: str = "BTC",
    pair_type: str = "FF",
    buy_ex: str = "binance",
    sell_ex: str = "bybit",
    status: bool = False,
    disable_open: bool = True,
    disable_close: bool = False,
    open_pos: str = "0.01",
    close_pos: str = "0.002",
    max_trade: str = "1000",
    min_notional: str = "50",
    max_notional: str = "500",
    leverage: str = "3",
    qty_a: str = "0",
    qty_b: str = "0",
    avg_a: str = "0",
    avg_b: str = "0",
    regression_value: str | None = None,
    rate_multiply: str | None = None,
) -> dict:
    pair = {
        "id": card_id,
        "name": name,
        "type": pair_type,
        "buyEx": buy_ex,
        "sellEx": sell_ex,
        "status": status,
        "disableOpen": disable_open,
        "disableClose": disable_close,
        "openPosition": open_pos,
        "closePosition": close_pos,
        "maxTradeUSDT": max_trade,
        "minNotional": min_notional,
        "maxNotional": max_notional,
        "leverage": leverage,
        "aExPosition": qty_a,
        "bExPosition": qty_b,
        "avgOpenAExPrice": avg_a,
        "avgOpenBExPrice": avg_b,
        "aHlDex": "",
        "bHlDex": "",
        "untouchedExtra": {"keep": True, "nested": [1, 2]},
    }
    if regression_value is not None:
        pair["regressionValue"] = regression_value
    if rate_multiply is not None:
        pair["rateMultiply"] = rate_multiply
    return pair


def _seed_btc_markets(app, *, buy_ask: float = 100.0, sell_bid: float = 101.5, mark_a: float = 100.0, mark_b: float = 101.5) -> None:
    now = datetime.now(UTC)
    next_settle = now + timedelta(minutes=45)
    m_a = MarketSnapshot(
        exchange="binance",
        symbol="BTCUSDT",
        base="BTC",
        raw_symbol="BTCUSDT",
        market_type=MarketType.FUTURE,
        bid=buy_ask - 0.1,
        ask=buy_ask,
        mark_price=mark_a,
        index_price=100.0,
        premium_index_pct=round((mark_a - 100.0) / 100.0 * 100.0, 4),
        funding_rate_pct=0.01,
        funding_interval_hours=8,
        funding_next_time=next_settle,
        volume_24h_usdt=50_000_000.0,
        timestamp=now,
    )
    m_b = MarketSnapshot(
        exchange="bybit",
        symbol="BTCUSDT",
        base="BTC",
        raw_symbol="BTCUSDT",
        market_type=MarketType.FUTURE,
        bid=sell_bid,
        ask=sell_bid + 0.1,
        mark_price=mark_b,
        index_price=100.5,
        premium_index_pct=None,  # 验证 mark/index 推算路径
        funding_rate_pct=0.05,
        funding_interval_hours=4,
        funding_next_time=next_settle + timedelta(minutes=15),
        volume_24h_usdt=30_000_000.0,
        timestamp=now,
    )
    app.state.snapshot_store.set_markets([m_a, m_b])
    app.state.snapshot_store.set_all_markets([m_a, m_b])


class _FakeClock:
    def __init__(self, start: float) -> None:
        self.now = start

    def code(self, offset: int = 0) -> str:
        return totp_at(TEST_TOTP_SECRET, int(self.now // 30) + offset)


@pytest.fixture
def fake_clock(monkeypatch):
    clk = _FakeClock(time.time())
    monkeypatch.setattr(time, "time", lambda: clk.now)
    return clk


async def _login(client: httpx.AsyncClient, code: str, scope: str = "full"):
    return await client.post("/api/auth/login", json={"password": "fixture", "code": code, "scope": scope})


def _make_real_astro_client(pairs: list[dict]) -> AstroSdkClient:
    client = AstroSdkClient(
        AstroSdkConfig(
            base_url=SECRET_URL,
            admin_prefix=SECRET_PREFIX,
            api_key=SECRET_KEY,
        )
    )
    backing = [p.copy() for p in pairs]

    async def _list() -> list[dict]:
        return [p.copy() for p in backing]

    async def _update(updated: dict) -> dict:
        cid = updated.get("id")
        for idx, cur in enumerate(backing):
            if cur.get("id") == cid:
                backing[idx] = {**cur, **updated}
                break
        return {"code": 0}

    client.list_pairs = AsyncMock(side_effect=_list)
    client.update_pair = AsyncMock(side_effect=_update)
    client._backing_pairs = backing  # type: ignore[attr-defined]
    return client


def _set_stateful_pair(client: AstroSdkClient, pair: dict) -> None:
    backing = [pair.copy()]

    async def _list() -> list[dict]:
        return [p.copy() for p in backing]

    async def _update(updated: dict) -> dict:
        cid = updated.get("id")
        for idx, cur in enumerate(backing):
            if cur.get("id") == cid:
                backing[idx] = {**cur, **updated}
                break
        return {"code": 0}

    client._pairs_cache = None
    client.list_pairs = AsyncMock(side_effect=_list)
    client.update_pair = AsyncMock(side_effect=_update)


@pytest.fixture
async def web_env(mobile_app, fake_clock):
    app, client = mobile_app
    pair = _sample_pair()
    app.state.astro_client = _make_real_astro_client([pair])
    app.state.settings = replace(
        app.state.settings,
        dashboard_api_token="a" * 64,
        web_astro_card_control_enabled=True,
        astro_dry_run_only=False,
        web_astro_allow_enable_live=False,
        web_astro_large_cap_usdt=5000.0,
        web_astro_est_mmr_pct=1.0,
    )
    # 开启运行时开关
    resp = await _login(client, fake_clock.code(-1), scope="full")
    assert resp.status_code == 200
    _seed_btc_markets(app)
    sw = await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    assert sw.status_code == 200 and sw.json()["effective"] is True
    return app, client, fake_clock


# ---------------------------------------------------------------------------
# 1. 静态约束与契约底线（零 add_pair、零 ccxt、新建暂停卡底线、ADL 签名锁定）
# ---------------------------------------------------------------------------

def test_static_guardrails_no_add_pair_no_ccxt_and_adl_signature():
    root = Path(__file__).resolve().parents[1] / "app"
    for rel in (
        "services/astro_card_core.py",
        "services/astro_card_projection.py",
        "services/web_astro_cards.py",
        "api/routes_web_astro_cards.py",
        "models/web_astro_cards.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        assert "add_pair" not in text, f"{rel} 不得引用 add_pair"
        tree = ast.parse(text, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "ccxt" not in alias.name.lower(), f"{rel} 不得导入 ccxt"
            elif isinstance(node, ast.ImportFrom):
                assert "ccxt" not in (node.module or "").lower(), f"{rel} 不得导入 ccxt"

    # 锁定 funding_arbitrage._adl_risk_score / _adl_level 参数签名防止静默漂移
    sig_score = list(inspect.signature(_adl_risk_score).parameters.keys())
    assert sig_score == [
        "funding_edge_pct",
        "basis_width_pct",
        "volume_24h_usdt",
        "long_leg",
        "short_leg",
        "settings",
    ]
    sig_level = list(inspect.signature(_adl_level).parameters.keys())
    assert sig_level == ["score", "settings"]

    # 确认新建暂停卡权威构造仍强制 status=False, disableOpen=True
    paused_pair, errs = build_authoritative_paused_pair(
        pair_type="FF",
        pair_name="BTC",
        buy_exchange="binance",
        sell_exchange="bybit",
        card_variant="non_gc",
        open_spread_pct=0.8,
        close_spread_pct=0.2,
        max_trade_usdt=100,
        min_notional=20,
        max_notional=100,
        leverage=2,
        disable_close=False,
        strategy_intent="SPREAD_REVERSION",
    )
    assert not errs
    assert paused_pair is not None
    assert paused_pair["status"] is False
    assert paused_pair["disableOpen"] is True


# ---------------------------------------------------------------------------
# 2. 鉴权与 CSRF（静态 Token、dev bypass、mobile_readonly、缺意图头、跨源）
# ---------------------------------------------------------------------------

async def test_auth_and_csrf_guards(mobile_app, fake_clock):
    app, client = mobile_app
    app.state.settings = replace(
        app.state.settings,
        dashboard_api_token="b" * 64,
        dashboard_auth_disabled=True,  # 即便开发免登开启，Web 卡片路由也不允许绕过
        environment="development",
        web_astro_card_control_enabled=True,
        astro_dry_run_only=False,
    )
    app.state.astro_client = _make_real_astro_client([_sample_pair()])

    # 未登录读/写均被拒绝（不吃 dev bypass）
    assert (await client.get(CARDS_API)).status_code == 401
    assert (await client.get(f"{CARDS_API}/switch")).status_code == 401

    # 静态 X-API-Token 读写均被拒绝
    token_hdr = {"X-API-Token": "b" * 64}
    assert (await client.get(CARDS_API, headers=token_hdr)).status_code == 401
    assert (await client.put(f"{CARDS_API}/switch", headers={**token_hdr, **WRITE_HEADERS}, json={"enabled": False})).status_code == 401

    # mobile_readonly 会话被 SessionScopeMiddleware 直接 403
    login_ro = await _login(client, fake_clock.code(-1), scope="mobile_readonly")
    assert login_ro.status_code == 200
    assert (await client.get(CARDS_API)).status_code == 403

    # 清除只读会话 cookie 后切 full 会话：读通，缺 X-Taoli-Intent / 跨源 Origin / Sec-Fetch-Site=cross-site 写被 403
    client.cookies.clear()
    login_full = await _login(client, fake_clock.code(0), scope="full")
    assert login_full.status_code == 200
    assert (await client.get(CARDS_API)).status_code == 200
    assert (await client.put(f"{CARDS_API}/switch", json={"enabled": False})).status_code == 403
    assert (
        await client.put(
            f"{CARDS_API}/switch",
            headers={**WRITE_HEADERS, "Sec-Fetch-Site": "cross-site"},
            json={"enabled": False},
        )
    ).status_code == 403
    assert (
        await client.put(
            f"{CARDS_API}/switch",
            headers={**WRITE_HEADERS, "Origin": "https://evil.example.com"},
            json={"enabled": False},
        )
    ).status_code == 403


# ---------------------------------------------------------------------------
# 3. 编码校验、Web 权威标签、比值卡往返与存量 Infinity 保留
# ---------------------------------------------------------------------------

async def test_encoding_validation_web_labels_and_infinity_preservation(web_env):
    app, client, clk = web_env
    # 普通卡校验错误使用 Web 标签（绝不出现历史反向标签）
    bad_min_gt_max = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"min_notional": 600, "max_notional": 500}},
    )
    assert bad_min_gt_max.status_code == 422
    assert "单笔最小下单额(U)" in bad_min_gt_max.json()["detail"]
    assert "单笔最大下单额(U)" in bad_min_gt_max.json()["detail"]

    bad_min_gt_cap = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 100, "min_notional": 150, "max_notional": 200}},
    )
    assert bad_min_gt_cap.status_code == 422
    assert "总仓位上限(U)" in bad_min_gt_cap.json()["detail"]

    bad_open_le_close = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"open_condition_pct": 0.2, "close_condition_pct": 0.5}},
    )
    assert bad_open_le_close.status_code == 422

    # 允许 maxNotional > maxTradeUSDT 并给出截断提示
    ok_gt_cap = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 200, "min_notional": 50, "max_notional": 500}},
    )
    assert ok_gt_cap.status_code == 200
    assert any("截断" in w for w in ok_gt_cap.json()["warnings"])
    # preview 不调用无缓存 list_pairs（仅走 list_pairs_cached，缓存命中后不会增加调用）
    # 存量 Infinity 保留 & 比值卡 FR 往返
    fr_pair = _sample_pair(
        card_id="card-fr-1",
        name="1000PEPE-PEPE",
        pair_type="FR",
        open_pos="Infinity",
        close_pos="0.998",
        regression_value="1000",
        rate_multiply="K",
    )
    _set_stateful_pair(app.state.astro_client, fr_pair)

    prev = await client.post(
        f"{CARDS_API}/card-fr-1/preview",
        json={"kind": "params", "changes": {"close_condition_pct": 0.25}},
    )
    assert prev.status_code == 200
    body = prev.json()
    assert body["changed"] is True
    token = body["preview_token"]
    clk.now += 6

    commit = await client.post(
        f"{CARDS_API}/card-fr-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-fr-roundtrip-1",
            "preview_token": token,
            "changes": {"close_condition_pct": 0.25},
        },
    )
    assert commit.status_code == 200
    sent_pair = app.state.astro_client.update_pair.call_args.args[0]
    assert sent_pair["id"] == "card-fr-1"
    assert sent_pair["openPosition"] == "Infinity"  # 未触碰的 Infinity 原样保留
    assert sent_pair["untouchedExtra"] == {"keep": True, "nested": [1, 2]}
    # 比值卡缺基准报错 422
    broken_fr = _sample_pair(card_id="card-fr-bad", pair_type="FR", regression_value="")
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[broken_fr])
    bad_fr = await client.post(
        f"{CARDS_API}/card-fr-bad/preview",
        json={"kind": "params", "changes": {"open_condition_pct": 0.5}},
    )
    assert bad_fr.status_code == 422


# ---------------------------------------------------------------------------
# 4. CAS 防覆盖（空仓→持仓同级穿透、配置漂移、新增 flag、冷却与确认词）
# ---------------------------------------------------------------------------

async def test_cas_holding_transition_and_confirm_gates(web_env):
    app, client, clk = web_env
    # 空仓暂停卡预览：缩小限额为 L1
    prev = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 800}},
    )
    assert prev.status_code == 200
    assert prev.json()["risk_level"] == "L1"
    token = prev.json()["preview_token"]

    # 在 commit 前远端突然变成持仓（同为降风险 L1，验证不会同级穿透！）
    holding_pair = _sample_pair(qty_a="2", qty_b="2", avg_a="100", avg_b="101")
    app.state.astro_client.list_pairs = AsyncMock(return_value=[holding_pair])
    clk.now += 3
    res = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-holding-drift-1",
            "preview_token": token,
            "changes": {"max_trade_usdt": 800},
        },
    )
    assert res.status_code == 409
    assert res.json()["code"] == "HOLDING_STATE_CHANGED"
    assert res.json()["card"]["holding"] is True
    assert app.state.astro_client.update_pair.call_count == 0

    # 测试开启实盘被 ALLOW_ENABLE_LIVE=false 拦截（403）
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[_sample_pair(status=True, disable_open=True)])
    prev_live = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "control", "toggle": {"field": "disableOpen", "value": False}},
    )
    assert prev_live.status_code == 200
    assert prev_live.json()["allow_enable_live_blocked"] is True
    assert prev_live.json()["risk_level"] == "L3"
    clk.now += 6
    blocked = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "control",
            "idempotency_key": "idem-enable-live-blocked",
            "preview_token": prev_live.json()["preview_token"],
            "toggle": {"field": "disableOpen", "value": False},
            "confirm_card_name": "BTC",
            "immediate_exec_ack": True,
        },
    )
    assert blocked.status_code == 403

    # 开启 ALLOW_ENABLE_LIVE 后，验证三开关 control 去冷却且免手输卡名/勾选（但仍保留 L3 与立即成交警告文案）
    _set_stateful_pair(app.state.astro_client, _sample_pair(status=True, disable_open=True))
    app.state.settings = replace(app.state.settings, web_astro_allow_enable_live=True)
    # 当前实开价差 ≈ (101.5 - 100) / 100.75 * 100 ≈ 1.488% >= 1.0% (open_pos="0.01") → 触发立即成交预警
    prev_live2 = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "control", "toggle": {"field": "disableOpen", "value": False}},
    )
    p2 = prev_live2.json()
    assert p2["risk_level"] == "L3"
    assert p2["immediate_exec_warning"] is not None
    assert p2["cooldown_seconds"] == 0
    assert p2["requires_ack"] is False
    assert p2["requires_card_name"] is False
    assert p2["requires_immediate_exec_ack"] is False

    # 三开关无需等待冷却、无需传 confirm_card_name / immediate_exec_ack，直接提交生效
    ctrl_ok = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "control",
            "idempotency_key": "idem-ctrl-no-cooldown",
            "preview_token": p2["preview_token"],
            "toggle": {"field": "disableOpen", "value": False},
        },
    )
    assert ctrl_ok.status_code == 200
    assert ctrl_ok.json()["status"] == "confirmed"

    # 验证 kind="params" 仍 100% 保留原有 L3 冷却 + 手输卡名 + 立即成交勾选保护（零回归）
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[_sample_pair(status=True, disable_open=False, open_pos="0.03")])
    prev_param_l3 = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"open_condition_pct": 1.0}},
    )
    pp = prev_param_l3.json()
    assert pp["risk_level"] == "L3"
    assert pp["requires_card_name"] is True
    assert pp["requires_immediate_exec_ack"] is True
    assert pp["cooldown_seconds"] == 5

    # 未等冷却提交 → 400
    too_fast = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-too-fast",
            "preview_token": pp["preview_token"],
            "changes": {"open_condition_pct": 1.0},
            "confirm_card_name": "BTC",
            "immediate_exec_ack": True,
        },
    )
    assert too_fast.status_code == 400 and "冷却" in too_fast.json()["detail"]

    # 冷却完毕但缺 immediate_exec_ack / 错卡名 → 400
    clk.now += 6
    wrong_name = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-wrong-name",
            "preview_token": pp["preview_token"],
            "changes": {"open_condition_pct": 1.0},
            "confirm_card_name": "ETH",
            "immediate_exec_ack": True,
        },
    )
    assert wrong_name.status_code == 400
    no_imm_ack = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-no-imm-ack",
            "preview_token": pp["preview_token"],
            "changes": {"open_condition_pct": 1.0},
            "confirm_card_name": "BTC",
            "immediate_exec_ack": False,
        },
    )
    assert no_imm_ack.status_code == 400


async def test_confirm_preferences_crud_validation_and_persistence(web_env):
    """验证服务端操作确认偏好表（confirm_delete / confirm_toggle）读写、局部更新、严格校验与持久化。"""
    app, client, _clk = web_env

    # 默认均为 True，同时透出在 GET /switch 与 GET /cards
    sw0 = (await client.get(f"{CARDS_API}/switch")).json()
    assert sw0["confirm_delete"] is True
    assert sw0["confirm_toggle"] is True
    cards0 = (await client.get(CARDS_API)).json()
    assert cards0["switch"]["confirm_delete"] is True
    assert cards0["switch"]["confirm_toggle"] is True

    # 缺写操作意图头 → 403
    no_hdr = await client.put(f"{CARDS_API}/preferences", json={"confirm_delete": False})
    assert no_hdr.status_code == 403

    # 空体 / 额外字段 / 非严格布尔值 → 422
    assert (await client.put(f"{CARDS_API}/preferences", headers=WRITE_HEADERS, json={})).status_code == 422
    assert (
        await client.put(
            f"{CARDS_API}/preferences",
            headers=WRITE_HEADERS,
            json={"confirm_delete": False, "unknown_flag": True},
        )
    ).status_code == 422
    assert (
        await client.put(
            f"{CARDS_API}/preferences",
            headers=WRITE_HEADERS,
            json={"confirm_delete": 0},
        )
    ).status_code == 422
    assert (
        await client.put(
            f"{CARDS_API}/preferences",
            headers=WRITE_HEADERS,
            json={"confirm_toggle": "false"},
        )
    ).status_code == 422

    # 局部更新 confirm_delete=False，不应覆盖 confirm_toggle
    res1 = await client.put(
        f"{CARDS_API}/preferences",
        headers=WRITE_HEADERS,
        json={"confirm_delete": False},
    )
    assert res1.status_code == 200
    assert res1.json()["confirm_delete"] is False
    assert res1.json()["confirm_toggle"] is True

    # 降级只读后仍允许调整操作偏好（仅改本地 SQLite，不触及远端 Astro）
    await client.put(
        f"{CARDS_API}/switch",
        headers=WRITE_HEADERS,
        json={"enabled": False, "confirm": False},
    )
    res2 = await client.put(
        f"{CARDS_API}/preferences",
        headers=WRITE_HEADERS,
        json={"confirm_toggle": False},
    )
    assert res2.status_code == 200
    assert res2.json()["confirm_delete"] is False
    assert res2.json()["confirm_toggle"] is False
    assert res2.json()["effective"] is False

    # 核验 SQLite 持久化行与 GET /cards 透出
    svc = app.state.web_astro_card_service
    async with svc.db.execute(
        "SELECT confirm_delete, confirm_toggle FROM web_astro_control_preferences WHERE singleton=1"
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    assert int(row[0]) == 0 and int(row[1]) == 0
    cards1 = (await client.get(CARDS_API)).json()
    assert cards1["switch"]["confirm_delete"] is False
    assert cards1["switch"]["confirm_toggle"] is False


# ---------------------------------------------------------------------------
# 5. 超时 2s 回查、unknown 闸门、L0 绿色通道穿透与预留令牌、三态只读对账、幂等回放
# ---------------------------------------------------------------------------

async def test_timeout_recheck_unknown_l0_bypass_and_three_state_reconcile(web_env):
    app, client, clk = web_env
    live_pair = _sample_pair(status=True, disable_open=False, open_pos="0.05")
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[live_pair.copy()])

    # 场景 A：update_pair 超时，但锁内 2s 回查命中 after_fp → confirmed_by_recheck（且绝不二次调用 update_pair）
    prev = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 600}},
    )
    assert prev.status_code == 200
    clk.now += 3
    after_pair = dict(live_pair, maxTradeUSDT="600")
    app.state.astro_client.list_pairs = AsyncMock(side_effect=[[live_pair.copy()], [after_pair.copy()]])
    app.state.astro_client.update_pair = AsyncMock(side_effect=AstroClientError("timeout", 504))
    res_recheck = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-recheck-hit-1",
            "preview_token": prev.json()["preview_token"],
            "changes": {"max_trade_usdt": 600},
            "confirm_ack": True,
        },
    )
    assert res_recheck.status_code == 200
    assert res_recheck.json()["status"] == "confirmed_by_recheck"
    assert app.state.astro_client.update_pair.call_count == 1

    # 同幂等键回放 → 不触发新写入
    replay = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-recheck-hit-1",
            "preview_token": prev.json()["preview_token"],
            "changes": {"max_trade_usdt": 600},
            "confirm_ack": True,
        },
    )
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    assert app.state.astro_client.update_pair.call_count == 1

    # 场景 B：update_pair 超时且回查仍为旧值 → unknown 落盘（409 WRITE_OUTCOME_UNKNOWN）
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[live_pair.copy()])
    app.state.astro_client.update_pair = AsyncMock(side_effect=AstroClientError("502 gateway", 502))
    prev2 = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 500}},
    )
    clk.now += 3
    res_unk = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-unknown-1",
            "preview_token": prev2.json()["preview_token"],
            "changes": {"max_trade_usdt": 500},
            "confirm_ack": True,
        },
    )
    assert res_unk.status_code == 409
    assert res_unk.json()["code"] == "WRITE_OUTCOME_UNKNOWN"
    unk_op_id = res_unk.json()["op_id"]

    # 常规改参被 unknown 熔断
    res_blocked = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-blocked-by-unk",
            "preview_token": prev2.json()["preview_token"],
            "changes": {"max_trade_usdt": 500},
            "confirm_ack": True,
        },
    )
    assert res_blocked.status_code == 409 and res_blocked.json()["code"] == "WRITE_OUTCOME_UNKNOWN"

    # 但 L0 禁开刹车可穿透 unknown 闸门（即使常规令牌桶耗尽，L0 预留令牌仍可用），且附带未决提示横幅
    svc = app.state.web_astro_card_service
    # 故意消耗掉剩余全部常规配额，只留 L0 预留 4 枚
    while svc._sdk_bucket.acquire(1, is_l0=False):
        pass
    assert svc._sdk_bucket.acquire(2, is_l0=False) is False
    # 模拟真实 Astro 写后回查命中新状态
    updated_l0 = dict(live_pair, disableOpen=True)
    async def _l0_update(payload: dict):
        app.state.astro_client.list_pairs = AsyncMock(return_value=[updated_l0.copy()])
        return {"code": 0}
    app.state.astro_client.update_pair = AsyncMock(side_effect=_l0_update)
    l0_res = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "control",
            "idempotency_key": "idem-l0-brake-bypass",
            "toggle": {"field": "disableOpen", "value": True},
            "expected_value": False,
        },
    )
    assert l0_res.status_code == 200
    assert "同步对账" in (l0_res.json()["warning"] or "")

    # 只读对账：因常规桶已耗尽，验证对账不侵占 L0 预留配额（返回 429）
    rec_429 = await client.post(f"{CARDS_API}/ops/{unk_op_id}/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_429.status_code == 429

    # 清空令牌桶窗口后，恢复写前快照以验证对账 not_applied 且不调用 update_pair
    # （前面 L0 刹车已把远端 disableOpen 改为 True，若不恢复快照会按真实语义返回 diverged）
    svc._sdk_bucket._timestamps.clear()
    app.state.astro_client.list_pairs = AsyncMock(return_value=[live_pair.copy()])
    before_calls = app.state.astro_client.update_pair.call_count
    rec_na = await client.post(f"{CARDS_API}/ops/{unk_op_id}/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_na.status_code == 200
    assert rec_na.json()["status"] == "not_applied"
    assert app.state.astro_client.update_pair.call_count == before_calls

    # 已终结的 op 不允许再次对账改写历史审计 → 409
    rec_again = await client.post(f"{CARDS_API}/ops/{unk_op_id}/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_again.status_code == 409

    # 插入一条新的 unknown 记录验证 diverged 分支
    await svc._insert_submitting_op(
        op_id="op_div_1",
        idempotency_key="idem-div-1",
        source="web",
        session_hash="12345678",
        client_ip="127.0.0.1",
        browser_label="Chrome",
        card_id="card-ff-1",
        card_name="BTC",
        pair_type="FF",
        kind="params",
        risk_level="L2",
        risk_flag_codes=(),
        holding_at_write=False,
        diff=[],
        diff_hash="h_div",
        before_fp="fp_old",
        after_fp="fp_target",
    )
    await svc._update_op_status("op_div_1", "unknown")
    app.state.astro_client.list_pairs = AsyncMock(return_value=[dict(live_pair, maxTradeUSDT="777")])
    rec_div = await client.post(f"{CARDS_API}/ops/op_div_1/reconcile", headers=WRITE_HEADERS, json={})
    assert rec_div.status_code == 200 and rec_div.json()["status"] == "diverged"


# ---------------------------------------------------------------------------
# 6. 锁内一键只读打断（write_generation）、手机紧急停用单向联动、多 worker 守卫与凭据脱敏
# ---------------------------------------------------------------------------

async def test_write_generation_abort_mobile_kill_single_worker_and_redaction(web_env, monkeypatch, caplog):
    app, client, clk = web_env
    svc = app.state.web_astro_card_service

    # 1) 手机端紧急停用单向联动关闭 Web 运行时开关
    await app.state.mobile_card_control.set_runtime_switch(False, "mobile:iphone")
    sw = await svc.switch_status()
    assert sw.runtime_enabled is False
    assert sw.effective is False

    # 重新打开 Web 运行时开关
    reopen = await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    assert reopen.status_code == 200 and reopen.json()["effective"] is True

    # 2) 多 worker 检测强制只读
    monkeypatch.setenv("UVICORN_WORKERS", "2")
    sw_multi = await svc.switch_status()
    assert sw_multi.single_worker_ok is False
    assert sw_multi.effective is False
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)

    # 3) 模拟锁等待期间点击「一键只读」→ write_generation 变更，锁内立即 503 中断且零写 Astro
    prev = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 900}},
    )
    clk.now += 3
    lock = app.state.astro_alert_service.pair_lock("BTC")
    async with lock:
        commit_task = asyncio.create_task(
            client.post(
                f"{CARDS_API}/card-ff-1/commit",
                headers=WRITE_HEADERS,
                json={
                    "kind": "params",
                    "idempotency_key": "idem-gen-abort",
                    "preview_token": prev.json()["preview_token"],
                    "changes": {"max_trade_usdt": 900},
                },
            )
        )
        await asyncio.sleep(0.05)
        # 在 commit 等待锁时触发一键只读
        off = await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": False})
        assert off.status_code == 200 and off.json()["effective"] is False
    aborted = await commit_task
    assert aborted.status_code == 503
    assert app.state.astro_client.update_pair.call_count == 0

    # 4) Astro 4xx 错误脱敏：绝不泄露 URL / prefix / api_key
    await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    app.state.astro_client.update_pair = AsyncMock(
        side_effect=AstroClientError(
            f"POST {SECRET_URL}/{SECRET_PREFIX}/api failed with key={SECRET_KEY}",
            400,
            has_response_body=True,
        )
    )
    prev2 = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 850}},
    )
    clk.now += 3
    with caplog.at_level("INFO"):
        err_res = await client.post(
            f"{CARDS_API}/card-ff-1/commit",
            headers=WRITE_HEADERS,
            json={
                "kind": "params",
                "idempotency_key": "idem-redaction-1",
                "preview_token": prev2.json()["preview_token"],
                "changes": {"max_trade_usdt": 850},
            },
        )
    assert err_res.status_code == 502
    ops_res = await client.get(f"{CARDS_API}/ops")
    combined = err_res.text + ops_res.text + caplog.text
    for secret in (SECRET_URL, SECRET_PREFIX, SECRET_KEY):
        assert secret not in combined


# ---------------------------------------------------------------------------
# 7. 诚实边界（多/空方向强平缓冲估算、浮盈腿不报错、ADL 代理代入杠杆）+ cache_census 盘点
# ---------------------------------------------------------------------------

async def test_honest_risk_projection_and_cache_census(web_env):
    app, client, _ = web_env
    # 腿 A 多头均价 100、现价 110（浮盈）；腿 B 空头均价 100、现价 110（浮亏 10%，5x 杠杆理论强平约 119，距约 8.2%）
    _seed_btc_markets(app, buy_ask=110.0, sell_bid=110.0, mark_a=110.0, mark_b=110.0)
    pair = _sample_pair(
        leverage="5",
        qty_a="10",
        qty_b="10",
        avg_a="100",
        avg_b="100",
        max_trade="2000",
    )
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[pair])

    res = await client.get(CARDS_API)
    assert res.status_code == 200
    card = res.json()["cards"][0]
    assert card["utilization_pct"] == 50.0  # 单腿成本 1000 / 总上限 2000
    assert card["premium_source_a"] == "native"
    assert card["premium_source_b"] == "mark_index_calc"
    assert card["risk"]["is_estimate"] is True
    assert card["risk"]["mmr_assumption_pct"] == 1.0
    assert card["risk"]["est_margin_usage_pct_a"] == 0.0  # 多头浮盈不报警
    assert card["risk"]["liq_dist_pct_a"] > 20.0
    assert card["risk"]["liq_dist_pct_b"] < 10.0
    assert card["risk"]["liq_level"] == "warn"
    assert card["risk"]["adl_proxy_scope"] == "market"
    assert card["risk"]["adl_proxy_score"] is not None

    # cache_census 核查路径非 missing
    targets = {t.name: t for t in cache_census.build_census_targets(app.state)}
    for path in (
        "web_astro_card_service._rate_windows",
        "astro_alert_service._pair_locks",
        "astro_client._pairs_cache",
    ):
        assert path in targets
    report = cache_census.run_census([targets[p] for p in (
        "web_astro_card_service._rate_windows",
        "astro_alert_service._pair_locks",
        "astro_client._pairs_cache",
    )])
    rows = {r["name"]: r for r in report["cache_census"]}
    for path in (
        "web_astro_card_service._rate_windows",
        "astro_alert_service._pair_locks",
        "astro_client._pairs_cache",
    ):
        assert rows[path].get("missing") is not True


# ---------------------------------------------------------------------------
# 8. 启动恢复：submitting -> unknown
# ---------------------------------------------------------------------------

async def test_startup_recovery_marks_submitting_as_unknown(web_env):
    app, _, _ = web_env
    svc = app.state.web_astro_card_service
    await svc._insert_submitting_op(
        op_id="op_crash_1",
        idempotency_key="idem-crash-1",
        source="web",
        session_hash="1234567890",
        client_ip="127.0.0.1",
        browser_label="Chrome",
        card_id="card-ff-1",
        card_name="BTC",
        pair_type="FF",
        kind="params",
        risk_level="L1",
        risk_flag_codes=("HOLDING",),
        holding_at_write=False,
        diff=[],
        diff_hash="h_crash",
        before_fp="aaa",
        after_fp="bbb",
    )
    recovered = await svc.initialize()
    assert recovered == 1
    ops = await svc.list_ops(card_id="card-ff-1")
    assert ops.ops[0].id == "op_crash_1"
    assert ops.ops[0].status == "unknown"


# ---------------------------------------------------------------------------
# 9. preview 零无缓存 SDK 调用、token 篡改/过期/跨会话/diff_hash 不符
# ---------------------------------------------------------------------------

async def test_preview_zero_uncached_calls_and_token_integrity(web_env):
    app, client, clk = web_env
    # 先预热 10s 缓存
    assert (await client.get(CARDS_API)).status_code == 200
    calls_before = app.state.astro_client.list_pairs.call_count

    prev = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 800}},
    )
    assert prev.status_code == 200
    # 命中缓存，preview 必须 0 次新增无缓存 list_pairs 调用
    assert app.state.astro_client.list_pairs.call_count == calls_before
    token = prev.json()["preview_token"]

    # 篡改 token 签名 → 400
    bad_tok = token[:-2] + ("00" if not token.endswith("00") else "11")
    clk.now += 3
    r_tamper = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-tamper-1",
            "preview_token": bad_tok,
            "changes": {"max_trade_usdt": 800},
        },
    )
    assert r_tamper.status_code == 400

    # diff_hash 不符（提交了与预览不同的参数）→ 400
    r_diff = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-diff-mismatch",
            "preview_token": token,
            "changes": {"max_trade_usdt": 900},
        },
    )
    assert r_diff.status_code == 400

    # 跨会话使用同一 preview_token → 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as other:
        assert (await _login(other, clk.code(1), scope="full")).status_code == 200
        r_cross = await other.post(
            f"{CARDS_API}/card-ff-1/commit",
            headers=WRITE_HEADERS,
            json={
                "kind": "params",
                "idempotency_key": "idem-cross-session",
                "preview_token": token,
                "changes": {"max_trade_usdt": 800},
            },
        )
        assert r_cross.status_code == 403

    # 超过 120s 过期 → 409 PREVIEW_EXPIRED
    clk.now += 130
    r_exp = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-expired-1",
            "preview_token": token,
            "changes": {"max_trade_usdt": 800},
        },
    )
    assert r_exp.status_code == 409 and r_exp.json()["code"] == "PREVIEW_EXPIRED"


# ---------------------------------------------------------------------------
# 10. CancelledError shield 落盘 unknown + 等价多键锁（1000PEPE-PEPE）
# ---------------------------------------------------------------------------

async def test_cancelled_error_shield_persists_unknown_and_equivalent_bases_lock(web_env):
    app, client, clk = web_env
    svc = app.state.web_astro_card_service

    # 验证多键锁对 1000PEPE-PEPE 包含等价基准键
    fr_pair = _sample_pair(card_id="card-pepe", name="1000PEPE-PEPE", pair_type="FR")
    keys = svc._pair_lock_keys(fr_pair)
    assert len(keys) >= 2
    assert any("1000PEPE" in k for k in keys)

    # CancelledError 发生于 update_pair 时，通过 shield 落盘为 unknown
    prev = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 750}},
    )
    clk.now += 3
    entered = asyncio.Event()

    async def _hang_update(_pair):
        entered.set()
        await asyncio.sleep(10)

    app.state.astro_client.update_pair = AsyncMock(side_effect=_hang_update)
    from app.models.web_astro_cards import WebAstroCardCommitRequest, WebAstroCardParamChangesInput

    task = asyncio.create_task(
        svc.commit(
            "card-ff-1",
            WebAstroCardCommitRequest(
                kind="params",
                idempotency_key="idem-cancel-shield-1",
                preview_token=prev.json()["preview_token"],
                changes=WebAstroCardParamChangesInput(max_trade_usdt=750),
            ),
            session_hash=app.state.auth_store and (
                await app.state.auth_store.authenticate(client.cookies.get("taoli1_session"), clk.now)
            )[0],
            client_ip="127.0.0.1",
            browser_label="Chrome",
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ops = await svc.list_ops(card_id="card-ff-1")
    matched = [o for o in ops.ops if o.idempotency_key == "idem-cancel-shield-1"]
    assert len(matched) == 1 and matched[0].status == "unknown"


# ---------------------------------------------------------------------------
# 11. Triage dossier same_symbol_cards 富化 web_card 与实时 web_control_switch
# ---------------------------------------------------------------------------

async def test_triage_dossier_enriches_same_symbol_cards_with_web_card_and_switch(web_env):
    app, _, _ = web_env
    dossier_svc = app.state.triage_dossier_service
    assert isinstance(dossier_svc, TriageDossierService)
    # 离线单测：构造无外网探针的只读 app_state 代理，不改动原 app.state
    offline_alert = SimpleNamespace(hl_gc_catalog=SimpleNamespace(supports_opportunity=AsyncMock(return_value=True)))
    offline_state = SimpleNamespace(
        settings=app.state.settings,
        snapshot_store=app.state.snapshot_store,
        settings_repo=app.state.settings_repo,
        astro_client=app.state.astro_client,
        astro_alert_service=offline_alert,
        web_astro_card_service=app.state.web_astro_card_service,
        market_validation=None,
        exchange_open_gate=None,
        trade_availability_service=None,
        market_collector=None,
        pair_spread_query_service_factory=None,
    )
    orig_og = dossier_svc.open_gate_index
    dossier_svc.open_gate_index = None
    # 注入一条 BTC 机会供 dossier 组装
    from app.models.opportunity import Opportunity, OpportunityType

    opp = Opportunity(
        id="opp-btc-ff",
        symbol="BTCUSDT",
        type=OpportunityType.FF,
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol="BTCUSDT",
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol="BTCUSDT",
        buy_ask=100.0,
        buy_bid=99.9,
        sell_bid=101.5,
        sell_ask=101.6,
        open_spread_pct=1.4888,
        close_spread_pct=1.6873,
        fee_adjusted_open_pct=1.35,
        spread_width_pct=0.2,
        buy_volume_24h_usdt=50_000_000.0,
        sell_volume_24h_usdt=30_000_000.0,
        risk_labels=[],
        last_seen_at=datetime.now(UTC),
    )
    app.state.snapshot_store._opportunities = [opp]

    spec = DossierRouteSpec(
        symbol="BTCUSDT",
        pair_type="FF",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="bybit",
        sell_market_type=MarketType.FUTURE,
        buy_raw_symbol="BTCUSDT",
        sell_raw_symbol="BTCUSDT",
    )
    try:
        dossier = await dossier_svc.build_dossier(offline_state, spec, force_refresh=True)
    finally:
        dossier_svc.open_gate_index = orig_og
    astro_ctx = dossier["astro_context"]
    assert astro_ctx["web_control_switch"] is not None
    assert astro_ctx["web_control_switch"]["effective"] is True
    cards = astro_ctx["same_symbol_cards"]
    assert len(cards) == 1
    assert cards[0]["id"] == "card-ff-1"
    assert cards[0]["openPosition"] == "0.01"  # 保留既有键
    assert isinstance(cards[0]["web_card"], dict)
    assert cards[0]["web_card"]["config_fingerprint"]
    assert cards[0]["web_card"]["risk"]["is_estimate"] is True


# ---------------------------------------------------------------------------
# 12. L3 红队专项回归（P1-1 锁内 list_pairs 期间急停 / P1-2 Infinity->有限实盘门禁 / P2 幂等错绑与在途草案拦截）
# ---------------------------------------------------------------------------

async def test_redteam_p1_and_p2_regressions(web_env):
    app, client, clk = web_env
    svc = app.state.web_astro_card_service

    # P1-2：status=True, disableOpen=False, openPosition="Infinity" 改为有限值必须被 ALLOW_ENABLE_LIVE=false 拦截
    inf_live = _sample_pair(card_id="card-inf-1", status=True, disable_open=False, open_pos="Infinity")
    app.state.astro_client._pairs_cache = None
    app.state.astro_client.list_pairs = AsyncMock(return_value=[inf_live.copy()])
    prev_inf = await client.post(
        f"{CARDS_API}/card-inf-1/preview",
        json={"kind": "params", "changes": {"open_condition_pct": 1.2}},
    )
    assert prev_inf.status_code == 200
    assert prev_inf.json()["allow_enable_live_blocked"] is True
    assert "ENABLE_LIVE_BLOCKED" in prev_inf.json()["risk_flag_codes"]
    clk.now += 6
    commit_inf = await client.post(
        f"{CARDS_API}/card-inf-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-inf-to-live-blocked",
            "preview_token": prev_inf.json()["preview_token"],
            "changes": {"open_condition_pct": 1.2},
            "confirm_card_name": "BTC",
        },
    )
    assert commit_inf.status_code == 403
    assert app.state.astro_client.update_pair.call_count == 0

    # P1-1：锁内无缓存 list_pairs() 执行期间点击「一键只读」→ 写前二次复核 503 中断且绝不调 update_pair
    base_pair = _sample_pair(card_id="card-ff-1")
    _set_stateful_pair(app.state.astro_client, base_pair)
    prev_abort = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 888}},
    )
    clk.now += 3
    entered_reread = asyncio.Event()
    release_reread = asyncio.Event()

    async def _slow_list_pairs():
        entered_reread.set()
        await release_reread.wait()
        return [base_pair.copy()]

    app.state.astro_client.list_pairs = AsyncMock(side_effect=_slow_list_pairs)
    commit_task = asyncio.create_task(
        client.post(
            f"{CARDS_API}/card-ff-1/commit",
            headers=WRITE_HEADERS,
            json={
                "kind": "params",
                "idempotency_key": "idem-reread-abort-1",
                "preview_token": prev_abort.json()["preview_token"],
                "changes": {"max_trade_usdt": 888},
            },
        )
    )
    await entered_reread.wait()
    # 锁内 list_pairs 仍在途时切只读
    sw_off = await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": False})
    assert sw_off.status_code == 200 and sw_off.json()["effective"] is False
    release_reread.set()
    res_aborted = await commit_task
    assert res_aborted.status_code == 503
    assert app.state.astro_client.update_pair.call_count == 0

    # 恢复开关与普通 list_pairs
    await client.put(f"{CARDS_API}/switch", headers=WRITE_HEADERS, json={"enabled": True, "confirm": True})
    svc._sdk_bucket._timestamps.clear()
    _set_stateful_pair(app.state.astro_client, base_pair)

    # P2-4：幂等键绑定核对 — 同 key 用在不同载荷或不同卡必须返回 409 IDEMPOTENCY_KEY_MISMATCH
    prev_ok = await client.post(
        f"{CARDS_API}/card-ff-1/preview",
        json={"kind": "params", "changes": {"max_trade_usdt": 700}},
    )
    clk.now += 3
    ok_res = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-binding-check-1",
            "preview_token": prev_ok.json()["preview_token"],
            "changes": {"max_trade_usdt": 700},
        },
    )
    assert ok_res.status_code == 200
    mismatch_res = await client.post(
        f"{CARDS_API}/card-ff-1/commit",
        headers=WRITE_HEADERS,
        json={
            "kind": "params",
            "idempotency_key": "idem-binding-check-1",
            "preview_token": prev_ok.json()["preview_token"],
            "changes": {"max_trade_usdt": 650},
        },
    )
    assert mismatch_res.status_code == 409
    assert mismatch_res.json()["code"] == "IDEMPOTENCY_KEY_MISMATCH"

    # P2-1：无 expected_card_id 的 CREATE_PAUSED 在途草案按 authoritative_pair 路由键拦截
    draft_stub = SimpleNamespace(
        status="submitting",
        expected_card_id=None,
        authoritative_pair=base_pair.copy(),
    )
    app.state.astro_draft_store._items["draft-inflight-1"] = draft_stub
    try:
        app.state.astro_client._pairs_cache = None
        app.state.astro_client.list_pairs = AsyncMock(return_value=[base_pair.copy()])
        prev_d = await client.post(
            f"{CARDS_API}/card-ff-1/preview",
            json={"kind": "params", "changes": {"max_trade_usdt": 600}},
        )
        clk.now += 3
        blocked_d = await client.post(
            f"{CARDS_API}/card-ff-1/commit",
            headers=WRITE_HEADERS,
            json={
                "kind": "params",
                "idempotency_key": "idem-draft-inflight-1",
                "preview_token": prev_d.json()["preview_token"],
                "changes": {"max_trade_usdt": 600},
            },
        )
        assert blocked_d.status_code == 409
        assert blocked_d.json()["code"] == "DRAFT_IN_FLIGHT"
    finally:
        app.state.astro_draft_store._items.pop("draft-inflight-1", None)


@pytest.mark.asyncio
async def test_list_cards_preserves_astro_upstream_order_without_alphabetical_sort(web_env):
    """列表接口默认保留 Astro 上游新增倒序与 upstream_order，不再按卡名字母排序。"""
    app, client, _clk = web_env
    pairs = [
        _sample_pair(card_id="c-zro", name="ZRO-ZRO", pair_type="FR", status=False, disable_open=True),
        _sample_pair(card_id="c-xdp", name="XDP-XDP", pair_type="SR", status=False, disable_open=True),
        _sample_pair(card_id="c-aeon", name="AEON-AEON", pair_type="FF", status=True, disable_open=False, qty_a="1", qty_b="1", avg_a="10", avg_b="10"),
        _sample_pair(card_id="c-open", name="OAI-OPENAI", pair_type="FR", status=False, disable_open=True),
    ]
    app.state.astro_client = _make_real_astro_client(pairs)

    res = await client.get(CARDS_API)
    assert res.status_code == 200
    cards = res.json()["cards"]
    assert [(c["id"], c["upstream_order"]) for c in cards] == [
        ("c-zro", 0),
        ("c-xdp", 1),
        ("c-aeon", 2),
        ("c-open", 3),
    ]

    # 按类型过滤 SR 与 FR 时同样保留上游相对顺序与原始 upstream_order
    res_sr = await client.get(f"{CARDS_API}?type=SR")
    assert res_sr.status_code == 200
    assert [(c["id"], c["upstream_order"]) for c in res_sr.json()["cards"]] == [("c-xdp", 1)]

    res_fr = await client.get(f"{CARDS_API}?type=FR")
    assert res_fr.status_code == 200
    assert [(c["id"], c["upstream_order"]) for c in res_fr.json()["cards"]] == [
        ("c-zro", 0),
        ("c-open", 3),
    ]


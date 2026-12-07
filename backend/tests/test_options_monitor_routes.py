"""期权雷达二期 M3 监控告警路由与主应用最小接入全离线 ASGI 集成测试。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from auth_helpers import TEST_TOTP_SECRET, seed_sessions, session_headers

from app import main
from app.core import config
from app.core.config import Settings, get_settings
from app.db.auth import AuthStore, session_hash
from app.db.options_monitor_repo import OptionsMonitorRepository
from app.models.options_monitor import (
    MAX_ALERT_RULES,
    MAX_OPEN_POSITIONS,
    OPTIONS_MONITOR_SETTINGS_KEY,
    TEST_NOTIFY_COOLDOWN_SECONDS,
    OptionsAlertEventCreate,
    OptionsAlertRuleCreate,
    OptionsPositionCreate,
)
from app.models.options_put import ChainSnapshot, D, Instrument, Quote
from app.services.options.monitor_service import MONITOR_TASK_NAME
from app.services.options.providers.base import OptionsUpstreamError

UTC8 = timezone(timedelta(hours=8))
PASSWORD = "options-monitor-test-pw"
# 2026-06-15 10:00:00 UTC+8（非默认静默时段 0-8 点）
BASE_TS = datetime(2026, 6, 15, 10, 0, tzinfo=UTC8).timestamp()
BASE_NOW_MS = int(BASE_TS * 1000)
EXPIRY_7D_MS = BASE_NOW_MS + 7 * 86_400_000
BASE_MONITOR = "/api/options/radar/monitor"
_D_ONE = D(1)
_D_SPOT = D(80000)
_D_STRIKE = D(75000)
_D_BID = D(1450)
_D_ASK = D(1500)


def _mobile_session_headers(label: str = "mobile-readonly") -> dict[str, str]:
    token = hashlib.sha256(f"mobile-session:{label}".encode()).hexdigest()
    return {"Cookie": f"taoli1_session={token}"}


async def _seed_desktop_and_mobile_sessions(store: AuthStore) -> tuple[dict[str, str], dict[str, str]]:
    await seed_sessions(store)
    desktop_headers = session_headers("secret")
    mobile_headers = _mobile_session_headers()
    mobile_token = mobile_headers["Cookie"].split("=", 1)[1]
    now = time.time()
    await store.db.execute(
        "INSERT OR IGNORE INTO auth_sessions "
        "(id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            session_hash(mobile_token),
            now,
            now + 86400,
            now,
            "127.0.0.1",
            "Mobile browser",
            "mobile",
        ),
    )
    await store.db.commit()
    return desktop_headers, mobile_headers


def _make_chain_snapshot(
    *,
    exchange: str = "binance",
    underlying: str = "BTC",
    symbol: str = "BTC-260622-75000-P",
    side: str = "PUT",
    strike: Decimal = _D_STRIKE,
    expiry_ms: int = EXPIRY_7D_MS,
    unit: Decimal = _D_ONE,
    settlement_type: str = "linear",
    spot: Decimal = _D_SPOT,
    bid: Decimal = _D_BID,
    ask: Decimal = _D_ASK,
    as_of_ms: int = BASE_NOW_MS,
) -> ChainSnapshot:
    is_inverse = settlement_type == "inverse"
    inst = Instrument(
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        expiry_ms=expiry_ms,
        strike=strike,
        unit=unit,
        min_qty=D("0.01"),
        max_qty=D(1000),
        step_size=D("0.01"),
        tick_size=D("5"),
        settlement_type=settlement_type,  # type: ignore[arg-type]
        settle_currency=underlying if is_inverse else "USDT",
        quote_currency=underlying if is_inverse else "USDT",
        native_tick_size=D("0.0005") if is_inverse else None,
    )
    quote = Quote(
        instrument=inst,
        bid=bid,
        ask=ask,
        mark=D(1475),
        mark_iv=0.55,
        delta=-0.25 if side == "PUT" else 0.25,
        open_interest=120.0,
        native_bid=D("0.018") if is_inverse else None,
        native_ask=D("0.019") if is_inverse else None,
        native_mark=D("0.0185") if is_inverse else None,
    )
    return ChainSnapshot(
        exchange=exchange,
        underlying=underlying,
        as_of_ms=as_of_ms,
        index_price=spot,
        index_time_ms=as_of_ms,
        quotes=(quote,),
    )


def _sample_rule_payload(name: str = "BTC 卖 Put 机会") -> dict[str, object]:
    return {
        "name": name,
        "rule_type": "sell_put",
        "enabled": True,
        "exchange": "binance",
        "underlying": "BTC",
        "params": {
            "min_net_apr_pct": "18",
            "min_dte_days": 5,
            "max_dte_days": 30,
            "min_abs_delta": 0.1,
            "max_abs_delta": 0.35,
            "max_spread_pct": "8",
            "otm_only": True,
            "capital_usdt": "50000",
        },
        "cooldown_minutes": 60,
        "confirm_hits": 2,
    }


def _sample_position_payload(
    *,
    symbol: str = "BTC-260622-75000-P",
    strike: str = "75000",
    expiry_ms: int = EXPIRY_7D_MS,
    opened_at_ms: int | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {
        "exchange": "binance",
        "underlying": "BTC",
        "symbol": symbol,
        "side": "PUT",
        "position_side": "short",
        "strike": strike,
        "expiry_ms": expiry_ms,
        "unit": "1",
        "settlement_type": "linear",
        "quantity_contracts": "1",
        "entry_price_usd": "1600",
        "entry_fee_amount": "12",
        "entry_fee_currency": "USDT",
        "notes": "测试卖 Put 持仓",
        "alerts_enabled": True,
        "cooldown_minutes": 120,
        "remind_dte_hours": [24, 4],
        "take_profit_pct": "50",
        "stop_loss_pct": "100",
        "itm_alert_buffer_pct": "2",
        "max_abs_delta_alert": 0.45,
    }
    if opened_at_ms is not None:
        body["opened_at_ms"] = opened_at_ms
    return body


@pytest.fixture
def clean_monitor_env(monkeypatch):
    monkeypatch.setattr(config, "find_dotenv", lambda **kwargs: "")
    for key in (
        "OPTIONS_RADAR_MONITOR_ENABLED",
        "OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def monitor_only_workers(monkeypatch):
    """在测试 `start_background_workers=True` 时仅放行期权雷达监控任务，避免无关任务联网。"""
    real_start = main._start_background_task

    def _filtered_start(supervisor, factory, *, name):
        if name == MONITOR_TASK_NAME:
            real_start(supervisor, factory, name=name)

    monkeypatch.setattr(main, "_start_background_task", _filtered_start)


def _make_settings(**overrides) -> Settings:
    base = {
        "database_url": "sqlite:///:memory:",
        "dashboard_password": PASSWORD,
        "dashboard_totp_secret": TEST_TOTP_SECRET,
        "dashboard_auth_disabled": False,
        "feishu_live_send_enabled": False,
        "feishu_webhook_url": "",
        "options_radar_monitor_enabled": False,
        "options_radar_monitor_notify_enabled": False,
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
async def monitor_env():
    """启动真实 lifespan（无后台任务、离线 mock 链与飞书）并返回上下文与可控时钟。"""
    clock = [BASE_TS]
    settings = _make_settings()
    app = main.create_app(settings=settings, start_background_workers=False)
    chain_mock = AsyncMock(side_effect=RuntimeError("offline-no-chain"))
    app.state.options_put_service.get_chain = chain_mock  # type: ignore[method-assign]
    send_text_mock = AsyncMock(return_value=None)
    app.state.feishu_notifier.send_text = send_text_mock  # type: ignore[method-assign]

    async with app.router.lifespan_context(app):
        assert app.state.options_radar_monitor is not None
        assert app.state.options_monitor_repo is not None
        app.state.options_radar_monitor.wall = lambda: clock[0]
        desktop_headers, mobile_headers = await _seed_desktop_and_mobile_sessions(
            app.state.auth_store
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            yield {
                "app": app,
                "client": client,
                "desktop_headers": desktop_headers,
                "mobile_headers": mobile_headers,
                "clock": clock,
                "chain_mock": chain_mock,
                "send_text_mock": send_text_mock,
            }


# ----------------------------------------------------------------------
# 1. 环境变量与默认配置
# ----------------------------------------------------------------------


def test_config_defaults_and_env_overrides(clean_monitor_env, monkeypatch):
    """确认期权雷达监控两个环境变量默认均为 False，且支持标准 bool 覆盖。"""
    for cfg in (Settings(), get_settings()):
        assert cfg.options_radar_monitor_enabled is False
        assert cfg.options_radar_monitor_notify_enabled is False

    monkeypatch.setenv("OPTIONS_RADAR_MONITOR_ENABLED", "true")
    monkeypatch.setenv("OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED", "1")
    get_settings.cache_clear()
    enabled_cfg = get_settings()
    assert enabled_cfg.options_radar_monitor_enabled is True
    assert enabled_cfg.options_radar_monitor_notify_enabled is True


# ----------------------------------------------------------------------
# 2. 三类权限与隔离矩阵（14 个接口全覆盖）
# ----------------------------------------------------------------------


async def test_auth_and_mobile_scope_isolation_matrix(monitor_env):
    """全部 14 个监控路由：未登录均返 401，手机只读均返 403，桌面授权均正常 200/201。"""
    client: httpx.AsyncClient = monitor_env["client"]
    desktop = monitor_env["desktop_headers"]
    mobile = monitor_env["mobile_headers"]

    # 预先写入一条规则和一条持仓，用于未登录 / 手机只读矩阵中的路径参数探测。
    seeded_rule = await client.post(
        f"{BASE_MONITOR}/rules",
        json=_sample_rule_payload("矩阵测试规则"),
        headers=desktop,
    )
    assert seeded_rule.status_code == 201
    rule_id = seeded_rule.json()["id"]

    seeded_pos = await client.post(
        f"{BASE_MONITOR}/positions",
        json=_sample_position_payload(),
        headers=desktop,
    )
    assert seeded_pos.status_code == 201
    pos_id = seeded_pos.json()["id"]

    endpoints: list[tuple[str, str, dict[str, object] | None]] = [
        ("GET", f"{BASE_MONITOR}/status", None),
        ("PUT", f"{BASE_MONITOR}/settings", {"enabled": True}),
        ("PATCH", f"{BASE_MONITOR}/settings", {"enabled": False}),
        ("GET", f"{BASE_MONITOR}/rules", None),
        ("POST", f"{BASE_MONITOR}/rules", _sample_rule_payload("权限探测规则")),
        ("PUT", f"{BASE_MONITOR}/rules/{rule_id}", {"name": "尝试改名"}),
        ("DELETE", f"{BASE_MONITOR}/rules/{rule_id}", None),
        ("GET", f"{BASE_MONITOR}/positions", None),
        ("POST", f"{BASE_MONITOR}/positions", _sample_position_payload()),
        ("PUT", f"{BASE_MONITOR}/positions/{pos_id}", {"notes": "尝试修改"}),
        (
            "POST",
            f"{BASE_MONITOR}/positions/{pos_id}/close",
            {"close_price": "500", "close_price_currency": "USDT"},
        ),
        ("DELETE", f"{BASE_MONITOR}/positions/{pos_id}", None),
        ("GET", f"{BASE_MONITOR}/events", None),
        ("POST", f"{BASE_MONITOR}/test-notify", None),
    ]
    assert len(endpoints) == 14

    # (1) 未登录 / 无效会话 / 旧版密码头：全部严格 401
    for invalid_headers in ({}, session_headers("wrong"), {"X-Dashboard-Password": PASSWORD}):
        for method, path, body in endpoints:
            resp = await client.request(method, path, json=body, headers=invalid_headers)
            assert resp.status_code == 401, (method, path, invalid_headers, resp.text)
            assert resp.json() == {"detail": "Authentication required"}

    # (2) 手机只读会话（scope="mobile"）：全部严格 403
    for method, path, body in endpoints:
        resp = await client.request(method, path, json=body, headers=mobile)
        assert resp.status_code == 403, (method, path, resp.text)
        assert resp.json() == {"detail": "手机只读会话无权访问"}

    # (3) 桌面已授权会话（scope="full"）：按完整生命周期逐一验证全部 14 个路由均返回 200/201
    r_status = await client.get(f"{BASE_MONITOR}/status", headers=desktop)
    assert r_status.status_code == 200

    r_put_settings = await client.put(
        f"{BASE_MONITOR}/settings",
        json={
            "enabled": True,
            "poll_interval_seconds": 60,
            "default_cooldown_minutes": 60,
            "quiet_hours_enabled": False,
            "quiet_start_hour_utc8": 0,
            "quiet_end_hour_utc8": 8,
            "quiet_allow_critical": True,
            "max_notifications_per_cycle": 5,
            "retention_days": 30,
            "record_mobile": True,
        },
        headers=desktop,
    )
    assert r_put_settings.status_code == 200

    r_patch_settings = await client.patch(
        f"{BASE_MONITOR}/settings",
        json={"enabled": False},
        headers=desktop,
    )
    assert r_patch_settings.status_code == 200

    r_post_rule = await client.post(
        f"{BASE_MONITOR}/rules",
        json=_sample_rule_payload("桌面新建规则"),
        headers=desktop,
    )
    assert r_post_rule.status_code == 201
    new_rule_id = r_post_rule.json()["id"]

    r_get_rules = await client.get(f"{BASE_MONITOR}/rules", headers=desktop)
    assert r_get_rules.status_code == 200

    r_put_rule = await client.put(
        f"{BASE_MONITOR}/rules/{new_rule_id}",
        json={"name": "桌面修改规则", "expected_revision": 1},
        headers=desktop,
    )
    assert r_put_rule.status_code == 200

    r_del_rule = await client.delete(f"{BASE_MONITOR}/rules/{new_rule_id}", headers=desktop)
    assert r_del_rule.status_code == 200
    assert r_del_rule.json() == {"deleted": True, "id": new_rule_id}

    r_post_pos = await client.post(
        f"{BASE_MONITOR}/positions",
        json=_sample_position_payload(symbol="BTC-260622-72000-P"),
        headers=desktop,
    )
    assert r_post_pos.status_code == 201
    new_pos_id = r_post_pos.json()["id"]

    r_get_pos = await client.get(f"{BASE_MONITOR}/positions", headers=desktop)
    assert r_get_pos.status_code == 200

    r_put_pos = await client.put(
        f"{BASE_MONITOR}/positions/{new_pos_id}",
        json={"notes": "桌面更新备注", "expected_revision": 1},
        headers=desktop,
    )
    assert r_put_pos.status_code == 200

    r_close_pos = await client.post(
        f"{BASE_MONITOR}/positions/{new_pos_id}/close",
        json={"close_price": "400", "close_price_currency": "USDT", "expected_revision": 2},
        headers=desktop,
    )
    assert r_close_pos.status_code == 200

    r_del_pos = await client.delete(f"{BASE_MONITOR}/positions/{new_pos_id}", headers=desktop)
    assert r_del_pos.status_code == 200
    assert r_del_pos.json() == {"deleted": True, "id": new_pos_id}

    r_events = await client.get(f"{BASE_MONITOR}/events", headers=desktop)
    assert r_events.status_code == 200

    r_test_notify = await client.post(f"{BASE_MONITOR}/test-notify", headers=desktop)
    assert r_test_notify.status_code == 200


async def test_invalid_resource_id_path_rejected(monitor_env):
    """路径参数 rule_id / pos_id 含非法字符或超长时应由 FastAPI 拒绝返回 422。"""
    client: httpx.AsyncClient = monitor_env["client"]
    desktop = monitor_env["desktop_headers"]

    too_long = "a" * 65
    for path in (
        f"{BASE_MONITOR}/rules/{too_long}",
        f"{BASE_MONITOR}/rules/bad.id",
        f"{BASE_MONITOR}/positions/{too_long}",
        f"{BASE_MONITOR}/positions/bad$id",
    ):
        resp = await client.delete(path, headers=desktop)
        assert resp.status_code == 422, (path, resp.text)


# ----------------------------------------------------------------------
# 3. 状态与全局配置（PUT / PATCH / 损坏修复 / 静默时段校验）
# ----------------------------------------------------------------------


async def test_status_and_settings_put_patch_and_corruption_repair(monitor_env):
    """验证 GET /status、PUT /settings、PATCH /settings 局部合并与损坏修复。"""
    client: httpx.AsyncClient = monitor_env["client"]
    app = monitor_env["app"]
    desktop = monitor_env["desktop_headers"]

    # 初始状态检查
    st = await client.get(f"{BASE_MONITOR}/status", headers=desktop)
    assert st.status_code == 200
    body = st.json()
    assert body["env_monitor_enabled"] is False
    assert body["env_notify_enabled"] is False
    assert body["effective_mode"] == "disabled"
    assert body["running"] is False
    assert body["rules_total"] == 0
    assert body["positions_open"] == 0

    # PUT 全量保存含静默时段的配置
    put_resp = await client.put(
        f"{BASE_MONITOR}/settings",
        json={
            "enabled": True,
            "poll_interval_seconds": 120,
            "default_cooldown_minutes": 45,
            "quiet_hours_enabled": True,
            "quiet_start_hour_utc8": 23,
            "quiet_end_hour_utc8": 7,
            "quiet_allow_critical": False,
            "max_notifications_per_cycle": 8,
            "retention_days": 45,
            "record_mobile": False,
        },
        headers=desktop,
    )
    assert put_resp.status_code == 200
    assert put_resp.json()["quiet_start_hour_utc8"] == 23
    assert put_resp.json()["quiet_end_hour_utc8"] == 7

    # PATCH 仅切 enabled=False：不得覆盖静默时段及其他字段
    patch_resp = await client.patch(
        f"{BASE_MONITOR}/settings",
        json={"enabled": False},
        headers=desktop,
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["enabled"] is False
    assert patched["poll_interval_seconds"] == 120
    assert patched["quiet_hours_enabled"] is True
    assert patched["quiet_start_hour_utc8"] == 23
    assert patched["quiet_end_hour_utc8"] == 7
    assert patched["quiet_allow_critical"] is False
    assert patched["record_mobile"] is False

    # PATCH 合并后静默起止相等 → 422
    bad_merge = await client.patch(
        f"{BASE_MONITOR}/settings",
        json={"quiet_end_hour_utc8": 23},
        headers=desktop,
    )
    assert bad_merge.status_code == 422
    assert "静默起止小时不能相同" in bad_merge.json()["detail"]

    # PATCH 直接传入非法起止相等 / 未知字段 / 显式 null → 422
    for bad_body in (
        {"quiet_hours_enabled": True, "quiet_start_hour_utc8": 8, "quiet_end_hour_utc8": 8},
        {"unknown_field": 1},
        {"enabled": None},
    ):
        resp = await client.patch(f"{BASE_MONITOR}/settings", json=bad_body, headers=desktop)
        assert resp.status_code == 422, (bad_body, resp.text)

    # 模拟数据库配置 JSON 损坏：PATCH 局部改 poll_interval_seconds 应按安全默认值合并并修复
    repo = app.state.options_monitor_repo
    async with repo._write():
        await repo.conn.execute(
            "INSERT INTO app_settings (key, payload) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET payload = excluded.payload",
            (OPTIONS_MONITOR_SETTINGS_KEY, "{broken-json"),
        )
    repaired = await client.patch(
        f"{BASE_MONITOR}/settings",
        json={"poll_interval_seconds": 90},
        headers=desktop,
    )
    assert repaired.status_code == 200
    assert repaired.json()["enabled"] is False
    assert repaired.json()["poll_interval_seconds"] == 90
    saved_after, still_corrupted = await repo.get_settings_with_health()
    assert still_corrupted is False
    assert saved_after.enabled is False
    assert saved_after.poll_interval_seconds == 90


# ----------------------------------------------------------------------
# 4. 规则 CRUD + 乐观锁 409 + 40 条配额 409 + 参数校验 422
# ----------------------------------------------------------------------


async def test_rules_crud_conflict_validation_and_quota(monitor_env):
    """覆盖规则 CRUD、expected_revision 409、40 条配额 409 及非法参数 422。"""
    client: httpx.AsyncClient = monitor_env["client"]
    app = monitor_env["app"]
    desktop = monitor_env["desktop_headers"]

    # 非法 rule_type / 多余字段 / 错误 exchange 组合 → 422
    bad_payloads = [
        _sample_rule_payload() | {"rule_type": "invalid_type"},
        _sample_rule_payload() | {"extra_field": "boom"},
        _sample_rule_payload() | {"exchange": "both"},
    ]
    for bad in bad_payloads:
        resp = await client.post(f"{BASE_MONITOR}/rules", json=bad, headers=desktop)
        assert resp.status_code == 422, (bad, resp.text)

    # 创建规则
    created = await client.post(
        f"{BASE_MONITOR}/rules",
        json=_sample_rule_payload("规则一"),
        headers=desktop,
    )
    assert created.status_code == 201
    rule = created.json()
    rule_id = rule["id"]
    assert rule["revision"] == 1

    # 列表查询
    listed = await client.get(f"{BASE_MONITOR}/rules", headers=desktop)
    assert listed.status_code == 200
    assert [r["id"] for r in listed.json()] == [rule_id]

    # 更新规则（正常 + revision 冲突 409 + 跨字段非法 exchange 422 + 不存在 404）
    updated = await client.put(
        f"{BASE_MONITOR}/rules/{rule_id}",
        json={"name": "规则一-更新", "expected_revision": 1},
        headers=desktop,
    )
    assert updated.status_code == 200
    assert updated.json()["revision"] == 2
    assert updated.json()["name"] == "规则一-更新"

    conflict = await client.put(
        f"{BASE_MONITOR}/rules/{rule_id}",
        json={"name": "陈旧修改", "expected_revision": 1},
        headers=desktop,
    )
    assert conflict.status_code == 409

    bad_exchange_update = await client.put(
        f"{BASE_MONITOR}/rules/{rule_id}",
        json={"exchange": "both", "expected_revision": 2},
        headers=desktop,
    )
    assert bad_exchange_update.status_code == 422

    missing_update = await client.put(
        f"{BASE_MONITOR}/rules/nonexistent-rule",
        json={"name": "不存在"},
        headers=desktop,
    )
    assert missing_update.status_code == 404

    # 填满 40 条规则配额，第 41 条通过 HTTP 返回 409
    repo = app.state.options_monitor_repo
    for idx in range(MAX_ALERT_RULES - 1):
        await repo.create_rule(
            OptionsAlertRuleCreate.model_validate(_sample_rule_payload(f"批量规则-{idx}")),
            now_ms=BASE_NOW_MS + idx + 1,
        )
    quota_resp = await client.post(
        f"{BASE_MONITOR}/rules",
        json=_sample_rule_payload("超出配额规则"),
        headers=desktop,
    )
    assert quota_resp.status_code == 409
    assert str(MAX_ALERT_RULES) in quota_resp.json()["detail"]

    # 删除规则成功 200，再删一次返回 404
    deleted = await client.delete(f"{BASE_MONITOR}/rules/{rule_id}", headers=desktop)
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": rule_id}

    deleted_again = await client.delete(f"{BASE_MONITOR}/rules/{rule_id}", headers=desktop)
    assert deleted_again.status_code == 404


# ----------------------------------------------------------------------
# 5. 持仓 CRUD + 实时链核验 + 估值外呼隔离 + 平仓幂等/冲突 + 100 条配额
# ----------------------------------------------------------------------


async def test_positions_contract_verification_valuation_and_close_idempotency(monitor_env):
    """覆盖实时链核验固化、未命中降级、with_valuation 外呼隔离、平仓幂等/冲突与配额。"""
    client: httpx.AsyncClient = monitor_env["client"]
    app = monitor_env["app"]
    desktop = monitor_env["desktop_headers"]
    chain_mock: AsyncMock = monitor_env["chain_mock"]

    # (1) 命中实时新鲜链：自动固化链上 strike/unit/expiry_ms 并标记 contract_verified=True
    live_chain = _make_chain_snapshot(
        symbol="BTC-260622-75000-P",
        strike=D(75000),
        unit=D("0.5"),
        expiry_ms=EXPIRY_7D_MS,
        as_of_ms=BASE_NOW_MS,
    )
    chain_mock.side_effect = None
    chain_mock.return_value = (live_chain, False)

    # 故意传入错误的 strike=70000 与 unit=2，验证被实时链元数据纠正固化
    req_verified = _sample_position_payload(symbol="BTC-260622-75000-P", strike="70000")
    req_verified["unit"] = "2"
    r_verified = await client.post(f"{BASE_MONITOR}/positions", json=req_verified, headers=desktop)
    assert r_verified.status_code == 201
    pos_v = r_verified.json()
    assert pos_v["contract_verified"] is True
    assert pos_v["strike"] == "75000"
    assert pos_v["unit"] == "0.5"

    # (2) 未命中实时链：降级为 contract_verified=False 正常落库
    r_unverified = await client.post(
        f"{BASE_MONITOR}/positions",
        json=_sample_position_payload(symbol="BTC-260629-68000-P", strike="68000"),
        headers=desktop,
    )
    assert r_unverified.status_code == 201
    pos_u = r_unverified.json()
    assert pos_u["contract_verified"] is False
    assert pos_u["strike"] == "68000"

    # (3) 已过期合约未提供 opened_at_ms（now_ms > expiry_ms）→ HTTP 400
    r_bad_time = await client.post(
        f"{BASE_MONITOR}/positions",
        json=_sample_position_payload(
            symbol="BTC-260601-65000-P",
            expiry_ms=BASE_NOW_MS - 3_600_000,
        ),
        headers=desktop,
    )
    assert r_bad_time.status_code == 400

    # (4) GET /positions?with_valuation=false：严格零上游外呼
    chain_mock.reset_mock()
    r_no_val = await client.get(
        f"{BASE_MONITOR}/positions",
        params={"with_valuation": "false"},
        headers=desktop,
    )
    assert r_no_val.status_code == 200
    assert chain_mock.await_count == 0
    assert all(row["valuation"] is None for row in r_no_val.json())

    # (5) GET /positions?with_valuation=true：按 (exchange, underlying) 去重仅拉 1 次缓存链
    r_with_val = await client.get(
        f"{BASE_MONITOR}/positions",
        params={"with_valuation": "true"},
        headers=desktop,
    )
    assert r_with_val.status_code == 200
    assert chain_mock.await_count == 1
    chain_mock.assert_awaited_with("binance", "BTC", force=False)
    by_id = {row["id"]: row for row in r_with_val.json()}
    assert by_id[pos_v["id"]]["valuation"]["quote_available"] is True
    assert by_id[pos_u["id"]]["valuation"]["quote_available"] is False

    # (6) PUT /positions/{pos_id}：正常更新、版本冲突 409、卖方止盈 >100% 400、不存在 404
    r_upd = await client.put(
        f"{BASE_MONITOR}/positions/{pos_v['id']}",
        json={"notes": "提高止盈", "take_profit_pct": "65", "expected_revision": 1},
        headers=desktop,
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["revision"] == 2
    assert r_upd.json()["take_profit_pct"] == "65"

    r_upd_conflict = await client.put(
        f"{BASE_MONITOR}/positions/{pos_v['id']}",
        json={"notes": "陈旧更新", "expected_revision": 1},
        headers=desktop,
    )
    assert r_upd_conflict.status_code == 409

    r_upd_bad = await client.put(
        f"{BASE_MONITOR}/positions/{pos_v['id']}",
        json={"take_profit_pct": "150", "expected_revision": 2},
        headers=desktop,
    )
    assert r_upd_bad.status_code == 400

    assert (
        await client.put(
            f"{BASE_MONITOR}/positions/missing-pos",
            json={"notes": "x"},
            headers=desktop,
        )
    ).status_code == 404

    # (7) POST /positions/{pos_id}/close：非法币种 400、首次平仓 200、同参数幂等 200、冲突 409
    r_bad_ccy = await client.post(
        f"{BASE_MONITOR}/positions/{pos_v['id']}/close",
        json={"close_price": "500", "close_price_currency": "BTC", "expected_revision": 2},
        headers=desktop,
    )
    assert r_bad_ccy.status_code == 400

    close_body = {
        "expected_revision": 2,
        "close_price": "480",
        "close_price_currency": "USDT",
        "close_fee_amount": "5",
        "close_fee_known": True,
        "closed_at_ms": BASE_NOW_MS + 60_000,
        "notes": "止盈手动平仓",
    }
    r_close_1 = await client.post(
        f"{BASE_MONITOR}/positions/{pos_v['id']}/close",
        json=close_body,
        headers=desktop,
    )
    assert r_close_1.status_code == 200
    closed_1 = r_close_1.json()
    assert closed_1["status"] == "closed"
    assert closed_1["close_price"] == "480"

    # 同参数重试幂等返回已有记录 200
    r_close_retry = await client.post(
        f"{BASE_MONITOR}/positions/{pos_v['id']}/close",
        json=close_body,
        headers=desktop,
    )
    assert r_close_retry.status_code == 200
    assert r_close_retry.json() == closed_1

    # 不同参数重试返回 409 冲突
    r_close_conflict = await client.post(
        f"{BASE_MONITOR}/positions/{pos_v['id']}/close",
        json=close_body | {"close_price": "999"},
        headers=desktop,
    )
    assert r_close_conflict.status_code == 409

    # 已平仓持仓再编辑返回 409，且查询 closed 持仓带 with_valuation=true 零外呼
    assert (
        await client.put(
            f"{BASE_MONITOR}/positions/{pos_v['id']}",
            json={"notes": "平仓后禁改"},
            headers=desktop,
        )
    ).status_code == 409

    chain_mock.reset_mock()
    r_closed_list = await client.get(
        f"{BASE_MONITOR}/positions",
        params={"status": "closed", "with_valuation": "true"},
        headers=desktop,
    )
    assert r_closed_list.status_code == 200
    assert chain_mock.await_count == 0
    assert len(r_closed_list.json()) == 1
    assert r_closed_list.json()[0]["valuation"] is None

    # (8) 100 条活跃持仓硬上限（当前已有 1 条活跃 pos_u，再写 99 条，第 101 条返回 409）
    repo = app.state.options_monitor_repo
    for idx in range(MAX_OPEN_POSITIONS - 1):
        await repo.create_position(
            OptionsPositionCreate.model_validate(
                _sample_position_payload(symbol=f"BTC-260629-{50000 + idx}-P")
            ),
            contract_verified=False,
            now_ms=BASE_NOW_MS + idx + 1,
        )
    r_quota = await client.post(
        f"{BASE_MONITOR}/positions",
        json=_sample_position_payload(symbol="BTC-260629-99999-P"),
        headers=desktop,
    )
    assert r_quota.status_code == 409
    assert str(MAX_OPEN_POSITIONS) in r_quota.json()["detail"]

    # (9) 删除持仓与 404
    r_del = await client.delete(f"{BASE_MONITOR}/positions/{pos_u['id']}", headers=desktop)
    assert r_del.status_code == 200
    assert r_del.json() == {"deleted": True, "id": pos_u["id"]}
    assert (await client.delete(f"{BASE_MONITOR}/positions/{pos_u['id']}", headers=desktop)).status_code == 404


# ----------------------------------------------------------------------
# 6. GET /events 筛选与分页上限 100 校验
# ----------------------------------------------------------------------


async def test_events_filtering_and_limit_bounds(monitor_env):
    """验证 GET /events 按 source_type/delivery_status 筛选与 limit 1..100 边界校验。"""
    client: httpx.AsyncClient = monitor_env["client"]
    repo = monitor_env["app"].state.options_monitor_repo
    desktop = monitor_env["desktop_headers"]

    # 写入 3 条不同来源与状态的测试事件（使用仓储直接插库，零外部请求）
    events = [
        OptionsAlertEventCreate(
            event_key="test:e1",
            source_type="test",
            source_id="test_notify",
            trigger_kind="test_notify",
            severity="info",
            title="测试事件1",
            message_text="测试消息1",
            delivery_status="sent",
            created_at_ms=BASE_NOW_MS + 1000,
            delivered_at_ms=BASE_NOW_MS + 1050,
        ),
        OptionsAlertEventCreate(
            event_key="test:e2",
            source_type="test",
            source_id="test_notify",
            trigger_kind="test_notify",
            severity="info",
            title="测试事件2",
            message_text="测试消息2",
            delivery_status="failed",
            delivery_error="Http400",
            created_at_ms=BASE_NOW_MS + 2000,
        ),
        OptionsAlertEventCreate(
            event_key="rule:r1:shadow:1",
            source_type="rule",
            source_id="r1",
            trigger_kind="sell_put",
            severity="info",
            exchange="binance",
            underlying="BTC",
            symbol="BTC-260622-75000-P",
            title="规则影子事件",
            message_text="规则触发",
            delivery_status="shadow",
            created_at_ms=BASE_NOW_MS + 3000,
        ),
    ]
    async with repo._write():
        for evt in events:
            await repo._insert_event_unlocked(evt)

    r_all = await client.get(f"{BASE_MONITOR}/events", params={"limit": 2}, headers=desktop)
    assert r_all.status_code == 200
    assert [row["event_key"] for row in r_all.json()] == ["rule:r1:shadow:1", "test:e2"]

    r_filtered = await client.get(
        f"{BASE_MONITOR}/events",
        params={"source_type": "test", "delivery_status": "sent"},
        headers=desktop,
    )
    assert r_filtered.status_code == 200
    assert [row["event_key"] for row in r_filtered.json()] == ["test:e1"]

    for bad_limit in (0, -1, 101):
        resp = await client.get(
            f"{BASE_MONITOR}/events",
            params={"limit": bad_limit},
            headers=desktop,
        )
        assert resp.status_code == 422, (bad_limit, resp.text)


# ----------------------------------------------------------------------
# 7. POST /test-notify 防刷冷却（429 + Retry-After）与硬门禁
# ----------------------------------------------------------------------


async def test_test_notify_rate_limit_and_retry_after_header():
    """启用飞书实发与 Webhook 时首次 200，冷却期内返 429 + 精确 Retry-After，期满恢复 200。"""
    clock = [BASE_TS]
    settings = _make_settings(
        feishu_live_send_enabled=True,
        feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-fake",
    )
    app = main.create_app(settings=settings, start_background_workers=False)
    send_text_mock = AsyncMock(return_value=None)
    app.state.feishu_notifier.send_text = send_text_mock  # type: ignore[method-assign]

    async with app.router.lifespan_context(app):
        app.state.options_radar_monitor.wall = lambda: clock[0]
        desktop, _ = await _seed_desktop_and_mobile_sessions(app.state.auth_store)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            first = await client.post(f"{BASE_MONITOR}/test-notify", headers=desktop)
            assert first.status_code == 200
            first_body = first.json()
            assert first_body["ok"] is True
            assert first_body["delivery_status"] == "sent"
            assert first_body["cooldown_remaining_seconds"] == TEST_NOTIFY_COOLDOWN_SECONDS
            assert send_text_mock.await_count == 1
            assert send_text_mock.await_args.kwargs["record_mobile"] is False

            # 推进 15 秒后再次触发：必须返回 429 且 Retry-After == "45"
            clock[0] += 15.0
            second = await client.post(f"{BASE_MONITOR}/test-notify", headers=desktop)
            assert second.status_code == 429
            assert second.headers.get("Retry-After") == "45"
            assert "45" in second.json()["detail"]
            assert send_text_mock.await_count == 1

            # 推进到 60 秒期满后可再次触发
            clock[0] += 45.0
            third = await client.post(f"{BASE_MONITOR}/test-notify", headers=desktop)
            assert third.status_code == 200
            assert third.json()["ok"] is True
            assert send_text_mock.await_count == 2


@pytest.mark.parametrize(
    ("live_enabled", "webhook_url"),
    [
        (False, "https://open.feishu.cn/open-apis/bot/v2/hook/test-fake"),
        (True, ""),
        (True, "   "),
    ],
)
async def test_test_notify_blocked_without_live_flag_or_webhook(live_enabled, webhook_url):
    """feishu_live_send_enabled=False 或无 Webhook 时安全返回未实发说明且零外部请求。"""
    settings = _make_settings(
        feishu_live_send_enabled=live_enabled,
        feishu_webhook_url=webhook_url,
    )
    app = main.create_app(settings=settings, start_background_workers=False)
    send_text_mock = AsyncMock(return_value=None)
    app.state.feishu_notifier.send_text = send_text_mock  # type: ignore[method-assign]

    async with app.router.lifespan_context(app):
        desktop, _ = await _seed_desktop_and_mobile_sessions(app.state.auth_store)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.post(f"{BASE_MONITOR}/test-notify", headers=desktop)
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is False
            assert body["delivery_status"] == "failed"
            assert body["event_id"] is None
            assert "飞书实发未启用或 Webhook 未配置" in body["message"]
            assert send_text_mock.await_count == 0


# ----------------------------------------------------------------------
# 8. create_app 启动/关闭兼容与初始化降级 503
# ----------------------------------------------------------------------


async def test_create_app_default_disabled_does_not_start_worker_and_preserves_ready(
    monitor_only_workers,
):
    """默认 OPTIONS_RADAR_MONITOR_ENABLED=False 时后台任务不启动且 /api/health/ready 正常。"""
    app = main.create_app(
        settings=_make_settings(options_radar_monitor_enabled=False),
        start_background_workers=True,
    )
    async with app.router.lifespan_context(app):
        assert app.state.options_radar_monitor is not None
        assert app.state.options_monitor_repo is not None
        assert app.state.options_monitor_db is not None
        assert app.state.options_monitor_db is not app.state.db
        async with app.state.options_monitor_db.execute("PRAGMA cache_size") as cur:
            row = await cur.fetchone()
            assert row is not None and int(row[0]) == -512
        assert MONITOR_TASK_NAME not in app.state.task_supervisor.tasks

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            ready = await client.get("/api/health/ready")
            assert ready.status_code == 200
            assert ready.json() == {"status": "ready"}

    # shutdown 后应释放状态引用
    assert app.state.options_monitor_db is None
    assert app.state.options_monitor_repo is None
    assert app.state.options_radar_monitor is None


async def test_create_app_enabled_registers_non_critical_background_task(
    monitor_only_workers,
):
    """开启 OPTIONS_RADAR_MONITOR_ENABLED=True 时注册非关键后台任务并正常上报心跳与退出。"""
    app = main.create_app(
        settings=_make_settings(options_radar_monitor_enabled=True),
        start_background_workers=True,
    )
    async with app.router.lifespan_context(app):
        assert MONITOR_TASK_NAME in app.state.task_supervisor.tasks
        status = app.state.task_supervisor.statuses[MONITOR_TASK_NAME]
        assert status.critical is False
        # 无规则无持仓时零外呼，快速完成首轮并上报 beat
        async with asyncio.timeout(5):
            while not status.iterations:
                await asyncio.sleep(0.01)
        assert status.last_ok_at is not None

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            ready = await client.get("/api/health/ready")
            assert ready.status_code == 200


async def test_init_failure_degrades_gracefully_and_returns_sanitized_503(
    monkeypatch,
    caplog,
    monitor_only_workers,
):
    """监控专用库初始化失败时绝不阻断主应用启动，且全部监控路由返回脱敏 503。"""
    secret_marker = "secret-webhook-token-xyz"

    async def _boom(*args, **kwargs):
        raise RuntimeError(f"db init exploded with {secret_marker}")

    monkeypatch.setattr(main, "connect_options_monitor_db", _boom)

    app = main.create_app(
        settings=_make_settings(options_radar_monitor_enabled=True),
        start_background_workers=True,
    )
    with caplog.at_level(logging.WARNING, logger="app.main"):
        async with app.router.lifespan_context(app):
            assert app.state.options_radar_monitor is None
            assert app.state.options_monitor_repo is None
            assert app.state.options_monitor_db is None
            assert MONITOR_TASK_NAME not in app.state.task_supervisor.tasks

            desktop, _ = await _seed_desktop_and_mobile_sessions(app.state.auth_store)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                ready = await client.get("/api/health/ready")
                assert ready.status_code == 200
                assert ready.json() == {"status": "ready"}

                for method, path, body in (
                    ("GET", f"{BASE_MONITOR}/status", None),
                    ("PATCH", f"{BASE_MONITOR}/settings", {"enabled": False}),
                    ("GET", f"{BASE_MONITOR}/rules", None),
                    ("GET", f"{BASE_MONITOR}/positions", None),
                    ("GET", f"{BASE_MONITOR}/events", None),
                    ("POST", f"{BASE_MONITOR}/test-notify", None),
                ):
                    resp = await client.request(method, path, json=body, headers=desktop)
                    assert resp.status_code == 503, (method, path, resp.text)
                    assert resp.json() == {"detail": "期权雷达监控服务暂未就绪"}
                    assert secret_marker not in resp.text

    # 确认降级日志仅含异常类名，绝不泄露敏感原文
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in log_text
    assert secret_marker not in log_text


async def test_route_review_hardening_patch_atomic_busy_503_and_valuation_fallback(
    monitor_env,
    monkeypatch,
):
    """验证审查闭环：跨仓储实例单事务 PATCH、建仓解析异常映射、估值失败降级与 SQLITE_BUSY 503。"""
    app = monitor_env["app"]
    client: httpx.AsyncClient = monitor_env["client"]
    desktop = monitor_env["desktop_headers"]

    # 1. 跨仓储实例并发 patch_settings：同一 BEGIN IMMEDIATE 事务保留两方独立字段更新
    repo_a = OptionsMonitorRepository(app.state.options_monitor_db)
    repo_b = OptionsMonitorRepository(app.state.options_monitor_db)
    await asyncio.gather(
        repo_a.patch_settings({"enabled": False}),
        repo_b.patch_settings({"quiet_hours_enabled": True, "quiet_start_hour_utc8": 1, "quiet_end_hour_utc8": 7}),
    )
    final_settings = await repo_a.get_settings()
    assert final_settings.enabled is False
    assert final_settings.quiet_hours_enabled is True
    assert final_settings.quiet_start_hour_utc8 == 1
    assert final_settings.quiet_end_hour_utc8 == 7

    # 2. create_position 合约解析阶段抛 ValueError -> 400、OptionsUpstreamError -> 503
    async def _bad_val(_payload):
        raise ValueError("entry_native_price invalid")

    async def _bad_upstream(_payload):
        raise OptionsUpstreamError("https://secret-upstream.local/token=123")

    monkeypatch.setattr(app.state.options_radar_monitor, "resolve_position_contract", _bad_val)
    r_val = await client.post(
        f"{BASE_MONITOR}/positions",
        json=_sample_position_payload(),
        headers=desktop,
    )
    assert r_val.status_code == 400
    assert "secret-upstream" not in r_val.text

    monkeypatch.setattr(app.state.options_radar_monitor, "resolve_position_contract", _bad_upstream)
    r_up = await client.post(
        f"{BASE_MONITOR}/positions",
        json=_sample_position_payload(),
        headers=desktop,
    )
    assert r_up.status_code == 503
    assert "secret-upstream" not in r_up.text
    assert r_up.json()["detail"] == "公开期权链暂不可用，请稍后重试"

    # 3. list_positions(with_valuation=true) 估值异常时安全回退返回 200 原持仓，绝不炸 500
    monkeypatch.undo()
    r_create = await client.post(
        f"{BASE_MONITOR}/positions",
        json=_sample_position_payload(),
        headers=desktop,
    )
    assert r_create.status_code == 201

    async def _boom_val(_rows):
        raise RuntimeError("valuation crashed")

    monkeypatch.setattr(app.state.options_radar_monitor, "valuate_positions", _boom_val)
    r_list = await client.get(
        f"{BASE_MONITOR}/positions",
        params={"with_valuation": "true"},
        headers=desktop,
    )
    assert r_list.status_code == 200
    assert len(r_list.json()) == 1
    assert r_list.json()[0]["valuation"] is None

    # 4. SQLite 写锁繁忙统一映射为脱敏 503
    async def _busy(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(app.state.options_monitor_repo, "list_rules", _busy)
    r_busy = await client.get(f"{BASE_MONITOR}/rules", headers=desktop)
    assert r_busy.status_code == 503
    assert r_busy.json() == {"detail": "监控数据存储繁忙，请稍后重试"}

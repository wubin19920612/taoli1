import asyncio
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from auth_helpers import TEST_TOTP_SECRET
from test_mobile_pins import login

from app.api import mobile_query_utils, routes_live_exec
from app.core.config import Settings
from app.db.auth import AuthStore
from app.main import create_app

OVERVIEW = "/api/mobile/live-exec/overview"
TRADES = "/api/mobile/live-exec/trades"
DATA = {
    "summary": {"open_pairs": 1},
    "positions": [{"symbol": "xyz:ANT"}],
    "trades": [{"id": 23}],
    "stats": {"closed_pairs": 4},
}


@pytest.fixture
async def client():
    settings = Settings(
        environment="production", database_url="sqlite:///:memory:",
        dashboard_password="fixture", dashboard_totp_secret=TEST_TOTP_SECRET,
        crossex_exec_url="",
    )
    app = create_app(settings=settings, start_background_workers=False)
    app.state.auth_store = await AuthStore.open(":memory:")
    app.state.feishu_notifier = AsyncMock()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test",
        ) as local_client:
            yield local_client
    finally:
        await app.state.auth_store.close()


@pytest.fixture
async def phone(client):
    await login(client, "mobile_readonly", int(time.time() // 30))
    return client


def check_timestamp(data):
    stamp = data.pop("observed_at")
    assert stamp.endswith("Z")
    assert datetime.fromisoformat(stamp).tzinfo == UTC


async def test_anonymous(client):
    for path in (OVERVIEW, TRADES):
        assert (await client.get(path)).status_code == 401


@pytest.mark.parametrize("scope", ["mobile_readonly", "full"])
async def test_session_scope_and_unconfigured_upstream(client, scope):
    await login(client, scope, int(time.time() // 30))
    overview = await client.get(OVERVIEW)
    assert overview.status_code == 200
    assert overview.headers["cache-control"] == "no-store"
    data = overview.json()
    check_timestamp(data)
    assert data == {
        "available": False, "error": "not_configured", "summary": None,
        "positions": None, "trades": None, "stats": None, "section_errors": {},
    }
    trades = await client.get(TRADES)
    assert trades.status_code == 200
    assert trades.json() == {"available": False, "error": "not_configured", "data": None}
    if scope == "mobile_readonly":
        assert (await client.get("/api/live-exec/summary")).status_code == 403
        assert (await client.post(TRADES)).status_code == 403


async def test_concurrent_overview(phone, monkeypatch):
    started = {}
    all_started = asyncio.Event()

    async def proxy(request, resource, params=None):
        started[resource] = params
        if len(started) == 4:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=2)
        return {"available": True, "data": DATA[resource]}

    monkeypatch.setattr(routes_live_exec, "proxy", proxy)
    response = await phone.get(OVERVIEW, params={"stats_days": 30, "trades_limit": 20})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert started == {"summary": None, "positions": None, "trades": {"limit": 20}, "stats": {"days": 30}}
    data = response.json()
    check_timestamp(data)
    assert data == {"available": True, "error": None, **DATA, "section_errors": {}}


@pytest.mark.parametrize(("section", "result", "error"), [
    ("stats", {"available": False, "error": "timeout"}, "timeout"),
    ("positions", {"available": True, "data": {}}, "invalid_json"),
    ("trades", {"available": True, "data": {}}, "invalid_json"),
    ("summary", {"available": True, "data": []}, "invalid_json"),
    ("summary", {"available": False}, "unavailable"),
])
async def test_overview_section_errors(phone, monkeypatch, section, result, error):
    async def proxy(request, resource, params=None):
        if resource == section:
            return result
        return {"available": True, "data": DATA[resource]}

    monkeypatch.setattr(routes_live_exec, "proxy", proxy)
    response = await phone.get(OVERVIEW)
    assert response.status_code == 200
    data = response.json()
    check_timestamp(data)
    if section == "summary":
        assert data == {"available": False, "error": error, **dict.fromkeys(DATA), "section_errors": {}}
    else:
        assert data == {"available": True, "error": None, **DATA, section: None, "section_errors": {section: error}}


async def test_trades_pagination(phone, monkeypatch):
    proxy = AsyncMock(return_value={"available": True, "data": DATA["trades"]})
    monkeypatch.setattr(routes_live_exec, "proxy", proxy)
    params = {"limit": 25, "before": "2026-12-01T12:00:00Z"}
    response = await phone.get(TRADES, params=params)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"available": True, "data": DATA["trades"], "error": None}
    assert proxy.await_args.args[1:] == ("trades", params)


@pytest.mark.parametrize(("result", "error"), [
    ({"available": True, "data": {}}, "invalid_json"),
    ({"available": False}, "unavailable"),
])
async def test_invalid_trades_response(phone, monkeypatch, result, error):
    monkeypatch.setattr(routes_live_exec, "proxy", AsyncMock(return_value=result))
    response = await phone.get(TRADES)
    assert response.status_code == 200
    assert response.json() == {"available": False, "error": error, "data": None}


@pytest.mark.parametrize(("path", "params"), [
    (TRADES, {"before": "2026-12-01T12:00:00+09:00"}), (TRADES, {"before": "invalid"}),
    (TRADES, {"days": 7}), (TRADES, {"limit": 201}),
    (OVERVIEW, {"unknown": 1}), (OVERVIEW, {"stats_days": 91}), (OVERVIEW, {"trades_limit": 0}),
])
async def test_invalid_query(phone, monkeypatch, path, params):
    proxy = AsyncMock()
    monkeypatch.setattr(routes_live_exec, "proxy", proxy)
    assert (await phone.get(path, params=params)).status_code == 422
    proxy.assert_not_awaited()


async def test_independent_limits(phone, monkeypatch):
    now = 100.0
    monkeypatch.setattr(mobile_query_utils, "monotonic", lambda: now)
    for path in (OVERVIEW, TRADES):
        assert (await phone.get(path)).status_code == 200
    for path in (OVERVIEW, TRADES):
        assert (await phone.get(path)).status_code == 429
    now += 1
    for path in (TRADES, OVERVIEW):
        assert (await phone.get(path)).status_code == 200

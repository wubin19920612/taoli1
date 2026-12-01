import asyncio
import time
from dataclasses import replace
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
async def app():
    settings = Settings(
        environment="production", database_url="sqlite:///:memory:",
        dashboard_password="fixture", dashboard_totp_secret=TEST_TOTP_SECRET,
        crossex_exec_url="",
    )
    app = create_app(settings=settings, start_background_workers=False)
    app.state.auth_store = await AuthStore.open(":memory:")
    app.state.feishu_notifier = AsyncMock()
    try:
        yield app
    finally:
        await app.state.auth_store.close()


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test",
    ) as local_client:
        yield local_client


@pytest.fixture
async def phone(client):
    await login(client, "mobile_readonly", int(time.time() // 30))
    return client


@pytest.fixture
def mock_upstream(app, monkeypatch):
    app.state.settings = replace(
        app.state.settings, crossex_exec_url="https://exec.test", crossex_exec_api_key="fixture",
    )
    real_client = httpx.AsyncClient

    def install(handler):
        def client_factory(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(routes_live_exec.httpx, "AsyncClient", client_factory)

    return install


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


@pytest.mark.parametrize("before", [
    "2026-12-01T12:00:00Z", "2026-12-01T12:00:00.123456789+00:00", "2026-12-01T12:00:00-00:00",
])
async def test_trades_pagination(phone, monkeypatch, before):
    proxy = AsyncMock(return_value={"available": True, "data": DATA["trades"]})
    monkeypatch.setattr(routes_live_exec, "proxy", proxy)
    params = {"limit": 25, "before": before}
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
    (TRADES, [("limit", 5), ("limit", 10)]),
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


@pytest.mark.parametrize("body", [
    b"[" * 10000 + b"0" + b"]" * 10000,
    b'[{"price":1e400}]',
    br'[{"error":"\ud800"}]',
], ids=["deep-json", "overflow", "surrogate"])
async def test_invalid_upstream_json(phone, mock_upstream, body):
    def upstream(request):
        resource = request.url.path.rsplit("/", 1)[-1]
        if resource == "trades":
            return httpx.Response(200, content=body)
        return httpx.Response(200, json=DATA[resource])

    mock_upstream(upstream)
    overview = await phone.get(OVERVIEW)
    assert overview.status_code == 200
    data = overview.json()
    check_timestamp(data)
    assert data == {
        **DATA, "available": True, "error": None, "trades": None,
        "section_errors": {"trades": "invalid_json"},
    }
    trades = await phone.get(TRADES)
    assert trades.status_code == 200
    assert trades.json() == {"available": False, "data": None, "error": "invalid_json"}


async def test_summary_redacts_upstream_errors(phone, mock_upstream):
    summary = {
        "last_error": "failed Bearer secret-token",
        "accounts": {
            "crossex": {"error": "at https://exec.test/private api_key=xxx", "balance": 7},
            "other": {"error": None},
        },
    }

    def upstream(request):
        resource = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=summary if resource == "summary" else DATA[resource])

    mock_upstream(upstream)
    response = await phone.get(OVERVIEW)
    assert response.status_code == 200
    assert response.json()["summary"] == {
        "last_error": "failed [已隐藏]",
        "accounts": {"crossex": {"error": "at [已隐藏] [已隐藏]", "balance": 7}, "other": {"error": None}},
    }


@pytest.mark.parametrize("before", [
    "2026-12-01T12:00:00Z:00", "2026-02-30T12:00:00Z", "2026-12-01T12:00:00.1234567890Z",
])
async def test_invalid_before(phone, before):
    response = await phone.get(TRADES, params={"before": before})
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_before"}


async def test_cancelled_overview_holds_slot_until_cleanup(phone, mock_upstream, monkeypatch):
    now = 100.0
    monkeypatch.setattr(mobile_query_utils, "monotonic", lambda: now)
    started = set()
    finished = set()
    all_started = asyncio.Event()
    never_complete = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def upstream(request):
        resource = request.url.path.rsplit("/", 1)[-1]
        if resource not in started:
            started.add(resource)
            if started == DATA.keys():
                all_started.set()
            try:
                await never_complete.wait()
            finally:
                if resource == "stats":
                    cleanup_started.set()
                    await release_cleanup.wait()
                finished.add(resource)
        return httpx.Response(200, json=DATA[resource])

    mock_upstream(upstream)
    slow = asyncio.create_task(phone.get(OVERVIEW))
    try:
        await asyncio.wait_for(all_started.wait(), timeout=2)
        now += 2  # Only an active query can block this session after the start interval.
        assert (await phone.get(OVERVIEW)).status_code == 429
        slow.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        assert (await phone.get(OVERVIEW)).status_code == 429
        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(slow, timeout=2)
        assert finished == DATA.keys()
        retry = await phone.get(OVERVIEW)
        assert retry.status_code == 200
        assert retry.json()["available"]
    finally:
        release_cleanup.set()
        if not slow.done():
            slow.cancel()
        await asyncio.gather(slow, return_exceptions=True)

from auth_helpers import TEST_TOTP_SECRET, session_headers
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app
from app.models.settings import RiskSettings
from app.runtime.supervisor import TaskSupervisor
from app.services import pair_spread_query
from app.services.collector import MarketCollector


@pytest.fixture
def app():
    # ASGITransport deliberately skips lifespan: no external workers or real database.
    return create_app(settings=Settings(dashboard_totp_secret=TEST_TOTP_SECRET, dashboard_password="test-password"), start_collector=True)


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client
    await app.state.task_supervisor.stop()


async def running_critical(app):
    entered = []

    async def worker():
        entered.append(True)
        await asyncio.Event().wait()

    for name in ("market-collector", "alert-loop"):
        app.state.task_supervisor.start(name, worker, restart=True, critical=True)
    while len(entered) < 2:
        await asyncio.sleep(0)


async def test_legacy_health_exact_fields_and_filters_are_preserved(app, client):
    now = datetime.now(UTC)
    exchange_states = {"binance": {"status": "healthy", "last_success_at": now}}
    app.state.market_collector = SimpleNamespace(exchange_states=lambda: exchange_states)
    app.state.snapshot_store.set_exchange_errors({"binance:spot": "offline", "okx": "ignored"})
    app.state.settings_repo = SimpleNamespace(
        get_risk_settings=AsyncMock(return_value=RiskSettings(ignored_exchanges=["okx"])),
    )
    response = await client.get("/api/health", headers=session_headers("test-password"))
    assert response.status_code == 200
    # Capture of the legacy contract; no supervision fields added to it.
    assert response.json() == {
        "status": "ok", "markets": 0, "opportunities": 0,
        "exchange_errors": {"binance:spot": "offline"},
        "exchange_states": {"binance": {"status": "healthy", "last_success_at": now.isoformat().replace("+00:00", "Z")}},
    }


async def test_missing_and_stalled_generation_make_ready_fail(app, client, monkeypatch):
    await running_critical(app)
    assert (await client.get("/api/health/ready")).status_code == 503
    now = datetime.now(UTC)
    app.state.snapshot_store.mark_published(now)
    generation = app.state.snapshot_store.generation
    assert (await client.get("/api/health/ready")).status_code == 200

    class Clock:
        @staticmethod
        def now(_):
            return now + timedelta(seconds=3 * app.state.settings.poll_interval_seconds + 30)

    monkeypatch.setattr("app.api.routes_health.datetime", Clock)
    assert app.state.snapshot_store.generation == generation
    assert (await client.get("/api/health/ready")).status_code == 503
    assert (await client.get("/api/health/live")).status_code == 200
    app.state.snapshot_store.mark_published(Clock.now(UTC))
    assert (await client.get("/api/health/ready")).status_code == 200


@pytest.mark.parametrize("task_state", ["stopped", "failed", "backoff"])
async def test_non_running_critical_task_makes_ready_fail(app, client, task_state):
    await running_critical(app)
    app.state.snapshot_store.mark_published()
    app.state.task_supervisor.statuses["alert-loop"].state = task_state
    assert (await client.get("/api/health/ready")).status_code == 503


async def test_single_exchange_failure_does_not_affect_ready(app, client):
    await running_critical(app)
    failed = SimpleNamespace(
        name="broken", fetch_spot_tickers=AsyncMock(side_effect=RuntimeError("offline")),
        fetch_future_tickers=AsyncMock(side_effect=RuntimeError("offline")),
    )
    healthy = SimpleNamespace(
        name="healthy", fetch_spot_tickers=AsyncMock(return_value=[]),
        fetch_future_tickers=AsyncMock(return_value=[]),
    )
    collector = MarketCollector([failed, healthy], app.state.snapshot_store)
    app.state.market_collector = collector
    await collector.collect_once()
    assert app.state.snapshot_store.get_exchange_errors()
    assert (await client.get("/api/health/ready")).status_code == 200
    detail = (await client.get("/api/health/detail", headers=session_headers("test-password"))).json()
    assert detail["exchanges"]["broken"]["last_success_at"] is None
    assert detail["exchanges"]["broken"]["data_age_seconds"] is None
    assert detail["exchanges"]["healthy"]["data_age_seconds"] >= 0


async def test_api_only_ready_does_not_require_collector(app, client):
    app.state.start_collector = False
    assert not app.state.task_supervisor.tasks
    assert (await client.get("/api/health/ready")).status_code == 200


async def test_detail_password_metrics_and_nested_cache_counts(app, client, monkeypatch):
    assert (await client.get("/api/health/detail")).status_code == 401
    assert (await client.get("/api/health/detail", headers=session_headers("wrong"))).status_code == 401
    caches = {
        "_REALTIME_PAIR_SPREAD_CACHE": {"private-key": [None, None]},
        "_REALTIME_PAIR_FUNDING_CACHE": {"a": [None], "b": []},
        "_REALTIME_PAIR_OPEN_INTEREST_CACHE": {},
        "_REALTIME_SYMBOL_SPREAD_CACHE": {"symbol": {"one": [None], "two": [None, None]}},
    }
    for name, value in caches.items():
        monkeypatch.setattr(pair_spread_query, name, value)
    collector = MarketCollector([], app.state.snapshot_store)
    app.state.market_collector = collector
    await collector.collect_once()
    response = await client.get("/api/health/detail", headers=session_headers("test-password"))
    assert response.status_code == 200
    data = response.json()
    assert data["snapshot"]["generation"] == 1
    assert data["collector_timings"]["stages"]["publish"]["samples"] == 1
    assert data["event_loop_lag"]["window_seconds"] == 300
    assert data["realtime_caches"] == {
        "_REALTIME_PAIR_SPREAD_CACHE": {"keys": 1, "points": 2},
        "_REALTIME_PAIR_FUNDING_CACHE": {"keys": 2, "points": 1},
        "_REALTIME_PAIR_OPEN_INTEREST_CACHE": {"keys": 0, "points": 0},
        "_REALTIME_SYMBOL_SPREAD_CACHE": {"keys": 1, "points": 3},
    }
    assert "private-key" not in response.text
    assert "private-key" in pair_spread_query._REALTIME_PAIR_SPREAD_CACHE


async def test_trade_availability_failure_visible_in_detail_then_recovers(app, client):
    app.state.task_supervisor = TaskSupervisor(initial_backoff=0.1, max_backoff=0.2)
    calls = 0

    async def fail_once():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("secret")
        await asyncio.Event().wait()

    app.state.task_supervisor.start("trade-availability-monitor", fail_once, restart=True, critical=False)
    await asyncio.sleep(0)
    response = await client.get("/api/health/detail", headers=session_headers("test-password"))
    assert response.json()["tasks"]["trade-availability-monitor"]["state"] == "failed"
    assert "secret" not in response.text
    async with asyncio.timeout(1):
        while calls < 2:
            await asyncio.sleep(0.001)
    response = await client.get("/api/health/detail", headers=session_headers("test-password"))
    assert response.json()["tasks"]["trade-availability-monitor"]["state"] == "running"
    assert response.json()["tasks"]["trade-availability-monitor"]["restarts"] == 1


async def test_detail_includes_snapshot_consumer_and_collector_runtime(app, client):
    from app.services.snapshot_consumers import LatestSnapshotSlot, PublishedSnapshot, SnapshotConsumer

    slot = LatestSnapshotSlot()
    consumer = SnapshotConsumer("history-recorder", slot, AsyncMock())
    slot.put(PublishedSnapshot(1, datetime.now(UTC), (), ()))
    slot.put(PublishedSnapshot(2, datetime.now(UTC), (), ()))
    app.state.snapshot_consumers = {consumer.name: consumer}
    app.state.market_collector = MarketCollector([], app.state.snapshot_store)
    response = await client.get("/api/health/detail", headers=session_headers("test-password"))
    assert response.status_code == 200
    assert response.json()["collector_runtime"] == {"risk_settings_fallbacks": 0}
    assert response.json()["snapshot_consumers"][consumer.name] == {
        "processed_generation": 0, "processed": 0, "failed": 0,
        "last_duration_seconds": None, "duration_p95_seconds": None,
        "lag_generations": 2, "latest_generation": 2, "dropped": 1,
    }
    assert slot.stats() == {"latest_generation": 2, "dropped": 1}


@pytest.mark.parametrize("broken_field", ["snapshot_consumers", "collector_runtime"])
async def test_detail_optional_metrics_fail_independently(app, client, monkeypatch, broken_field):
    def broken():
        raise RuntimeError("metric unavailable")

    collector = MarketCollector([], app.state.snapshot_store)
    app.state.market_collector = collector
    app.state.snapshot_consumers = {}
    if broken_field == "snapshot_consumers":
        app.state.snapshot_consumers = {"broken": SimpleNamespace(stats=broken)}
    else:
        monkeypatch.setattr(collector, "runtime_stats", broken)
    response = await client.get("/api/health/detail", headers=session_headers("test-password"))
    data = response.json()
    assert response.status_code == 200
    assert broken_field not in data
    assert ({"snapshot_consumers", "collector_runtime"} - {broken_field}) <= data.keys()
    assert "snapshot" in data and "tasks" in data


async def test_detail_without_collector_omits_runtime(app, client):
    data = (await client.get("/api/health/detail", headers=session_headers("test-password"))).json()
    assert "collector_runtime" not in data


async def test_health_counts_respect_symbol_and_exchange_exclusions_without_extra_copies(app, client, monkeypatch):
    from app.models.market import MarketSnapshot, MarketType
    from app.models.opportunity import Opportunity, OpportunityType

    now = datetime.now(UTC)
    app.state.snapshot_store.set_markets([
        MarketSnapshot(
            symbol="BTCUSDT", base="BTC", exchange="binance",
            market_type=MarketType.SPOT, bid=99, ask=100, timestamp=now, raw_symbol="BTCUSDT",
        ),
        MarketSnapshot(
            symbol="BADUSDT", base="BAD", exchange="binance",
            market_type=MarketType.SPOT, bid=1, ask=2, timestamp=now, raw_symbol="BADUSDT",
        ),
        MarketSnapshot(
            symbol="ETHUSDT", base="ETH", exchange="okx",
            market_type=MarketType.SPOT, bid=10, ask=11, timestamp=now, raw_symbol="ETHUSDT",
        ),
    ])
    app.state.snapshot_store.set_opportunities([
        Opportunity(
            id="opp-keep", type=OpportunityType.FF, symbol="BTCUSDT",
            buy_exchange="binance", buy_market_type=MarketType.FUTURE,
            sell_exchange="gate", sell_market_type=MarketType.FUTURE,
            open_spread_pct=1.0, close_spread_pct=0.5, fee_adjusted_open_pct=0.8,
            spread_width_pct=0.5, buy_bid=99, buy_ask=100, sell_bid=101, sell_ask=102,
            buy_volume_24h_usdt=1_000_000, sell_volume_24h_usdt=1_000_000,
            risk_labels=[], last_seen_at=now,
        ),
        Opportunity(
            id="opp-ignored", type=OpportunityType.FF, symbol="ETHUSDT",
            buy_exchange="okx", buy_market_type=MarketType.FUTURE,
            sell_exchange="gate", sell_market_type=MarketType.FUTURE,
            open_spread_pct=1.0, close_spread_pct=0.5, fee_adjusted_open_pct=0.8,
            spread_width_pct=0.5, buy_bid=9, buy_ask=10, sell_bid=11, sell_ask=12,
            buy_volume_24h_usdt=1_000_000, sell_volume_24h_usdt=1_000_000,
            risk_labels=[], last_seen_at=now,
        ),
    ])
    app.state.settings_repo = SimpleNamespace(
        get_risk_settings=AsyncMock(return_value=RiskSettings()),
    )
    get_markets_spy = AsyncMock()
    monkeypatch.setattr(app.state.snapshot_store, "get_markets", lambda: (_ for _ in ()).throw(AssertionError("get_markets should be skipped when sizes() suffices")))
    unfiltered = await client.get("/api/health", headers=session_headers("test-password"))
    assert unfiltered.status_code == 200
    assert unfiltered.json()["markets"] == 3
    assert unfiltered.json()["opportunities"] == 2
    monkeypatch.undo()
    _ = get_markets_spy

    app.state.settings_repo = SimpleNamespace(
        get_risk_settings=AsyncMock(
            return_value=RiskSettings(excluded_symbols=["BADUSDT"], ignored_exchanges=["okx"])
        ),
    )
    filtered = await client.get("/api/health", headers=session_headers("test-password"))
    assert filtered.status_code == 200
    assert filtered.json()["markets"] == 1
    assert filtered.json()["opportunities"] == 1


pytestmark = pytest.mark.usefixtures("legacy_auth_sessions")

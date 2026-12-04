import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from auth_helpers import TEST_TOTP_SECRET, seed_sessions, session_headers
from test_binance_tradfi_schedule import T, payload, session
from test_mobile_funding import CANDIDATE_FIELDS, markets_for

from app import main
from app.api import routes_funding_arbitrage
from app.core import config
from app.core.config import Settings, get_settings
from app.services import binance_tradfi_schedule
from app.services.binance_tradfi_schedule import BinanceTradingScheduleCache
from app.services.bn_offhours_funding import BnOffhoursFundingConfig, BnOffhoursFundingMonitor


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.setattr(config, "find_dotenv", lambda **kwargs: "")
    for key in list(os.environ):
        if key.startswith("BN_OFFHOURS_FUNDING_"):
            monkeypatch.delenv(key)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_settings_defaults(clean_env):
    for settings in (Settings(), get_settings()):
        assert settings.bn_offhours_funding_enabled is False
        assert settings.bn_offhours_funding_notify_enabled is False
        cfg = settings.bn_offhours_funding_config
        assert cfg == BnOffhoursFundingConfig()
        assert cfg.symbols == ("SKHYNIX", "SAMSUNG", "ZHIPU", "MINIMAX", "ZHONGJI")
        assert cfg.peer_exchanges == ("okx", "bybit", "bitget", "hyperliquid")


def test_environment_overrides(clean_env, monkeypatch):
    for key, value in {
        "ENABLED": "yes", "NOTIFY_ENABLED": "on", "POLL_SECONDS": "5",
        "SYMBOLS": " samsung/usdt, ,zhiPu, /USDT", "MUTED_SYMBOLS": ", zhipu/USDT,",
        "PEER_EXCHANGES": " ByBit, , OKX ", "MIN_GROSS_EDGE_8H_BPS": "0",
        "MIN_NET_EDGE_BPS": "3.5", "MAKER_HYBRID_FEE_RT_BPS": "4.5",
        "TAKER_FEE_RT_BPS": "12.5", "MAX_RT_SLIPPAGE_BPS": "6.5",
        "MIN_VOLUME_24H_USDT": "800000", "CONFIRM_HITS": "10",
    }.items():
        monkeypatch.setenv(f"BN_OFFHOURS_FUNDING_{key}", value)
    settings = get_settings()
    assert settings.bn_offhours_funding_enabled is True
    assert settings.bn_offhours_funding_notify_enabled is True
    assert settings.bn_offhours_funding_config == BnOffhoursFundingConfig(
        poll_interval_seconds=5, symbols=("SAMSUNG", "ZHIPU"), muted_symbols=("ZHIPU",),
        peer_exchanges=("bybit", "okx"), min_gross_edge_8h_bps=0, min_net_edge_bps=3.5,
        maker_hybrid_fee_rt_bps=4.5, taker_fee_rt_bps=12.5, max_rt_slippage_bps=6.5,
        min_volume_24h_usdt=800000, confirm_hits=10,
    )


@pytest.mark.parametrize("field,value", [
    ("poll_seconds", 4.99), ("poll_seconds", float("inf")), ("poll_seconds", float("nan")),
    ("confirm_hits", 0), ("confirm_hits", 11), ("confirm_hits", True), ("confirm_hits", 2.0),
])
def test_invalid_poll_and_confirm_hits(field, value):
    with pytest.raises(ValueError, match=field):
        Settings(**{f"bn_offhours_funding_{field}": value})


@pytest.mark.parametrize("field", [
    "min_gross_edge_8h_bps", "min_net_edge_bps", "maker_hybrid_fee_rt_bps",
    "taker_fee_rt_bps", "max_rt_slippage_bps", "min_volume_24h_usdt",
])
@pytest.mark.parametrize("value", [-0.1, float("nan"), float("inf"), True])
def test_invalid_thresholds(field, value):
    with pytest.raises(ValueError, match=field):
        Settings(**{f"bn_offhours_funding_{field}": value})


@pytest.fixture
def settings():
    return Settings(database_url="sqlite:///:memory:", dashboard_password="fixture",
                    dashboard_totp_secret=TEST_TOTP_SECRET)


@pytest.fixture
def binance(monkeypatch):
    adapter = SimpleNamespace(
        name="binance",
        client=SimpleNamespace(aclose=AsyncMock(), is_closed=True),
        fetch_trading_schedule=AsyncMock(
            return_value=payload(session(-60, 60, "NO_TRADING")),
        ),
    )
    monkeypatch.setattr(main, "default_exchange_adapters", lambda: [adapter])
    monkeypatch.setattr(binance_tradfi_schedule, "utc_now", lambda: T)
    return adapter


@pytest.fixture
def funding_workers(monkeypatch):
    # Exercise the real supervisor for these workers, without polling unrelated services.
    start = main._start_background_task

    def start_funding_worker(supervisor, factory, *, name):
        if name in {"bn-tradfi-schedule", "bn-offhours-funding"}:
            start(supervisor, factory, name=name)

    monkeypatch.setattr(main, "_start_background_task", start_funding_worker)


async def first_iteration(app, name):
    status = app.state.task_supervisor.statuses[name]
    async with asyncio.timeout(5):
        while not status.iterations:
            await asyncio.sleep(0.01)
    return status


async def test_workers_disabled(settings, binance):
    app = main.create_app(settings=replace(settings, bn_offhours_funding_enabled=True),
                          start_background_workers=False)
    async with app.router.lifespan_context(app):
        assert isinstance(app.state.binance_trading_schedule_cache, BinanceTradingScheduleCache)
        assert app.state.bn_offhours_funding_monitor is None
        assert "bn-tradfi-schedule" not in app.state.task_supervisor.tasks
        assert "bn-offhours-funding" not in app.state.task_supervisor.tasks
        binance.fetch_trading_schedule.assert_not_awaited()


async def test_offline_app_without_collector_or_monitor_skips_schedule_fetch(settings, binance, funding_workers):
    app = main.create_app(settings=settings, start_collector=False, start_background_workers=True)
    async with app.router.lifespan_context(app):
        assert "bn-tradfi-schedule" not in app.state.task_supervisor.tasks
        assert "bn-offhours-funding" not in app.state.task_supervisor.tasks
        binance.fetch_trading_schedule.assert_not_awaited()


async def test_schedule_feeds_preview_with_monitor_disabled(settings, binance, funding_workers, monkeypatch):
    monkeypatch.setattr(
        routes_funding_arbitrage, "build_funding_arbitrage_preview",
        partial(routes_funding_arbitrage.build_funding_arbitrage_preview, now=T),
    )
    app = main.create_app(settings=settings, start_collector=True, start_background_workers=True)
    async with app.router.lifespan_context(app):
        assert (await first_iteration(app, "bn-tradfi-schedule")).last_ok_at is not None
        binance.fetch_trading_schedule.assert_awaited_once()
        assert app.state.binance_trading_schedule_cache.get_cached() is not None
        assert app.state.bn_offhours_funding_monitor is None
        assert "bn-offhours-funding" not in app.state.task_supervisor.tasks

        spot, future = markets_for("SKHYNIX")
        app.state.snapshot_store.set_markets([
            spot.model_copy(update={"exchange": "bitget"}),
            future.model_copy(update={"exchange": "binance", "raw_symbol": "SKHYNIXUSDT",
                                      "tradfi_underlying_type": "KR_EQUITY",
                                      "funding_next_time": T + timedelta(minutes=30)}),
        ])
        await seed_sessions(app.state.auth_store)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test",
                                     headers=session_headers("secret")) as client:
            web = await client.get("/api/funding-arbitrage/preview")
            mobile = await client.get("/api/mobile/funding-arbitrage/preview")
        assert web.status_code == mobile.status_code == 200
        [web_row] = web.json()["candidates"]
        [mobile_row] = mobile.json()["candidates"]
        assert web_row["signal_tags"] == ["OFFHOURS_HALF_PREMIUM"]
        assert "signal_tags" not in mobile_row and len(mobile_row) == 38
        assert mobile_row == {key: web_row[key] for key in CANDIDATE_FIELDS}


async def test_monitor_wiring_and_connection_lifecycle(settings, binance, funding_workers):
    settings = replace(settings, bn_offhours_funding_enabled=True, bn_offhours_funding_notify_enabled=True,
                       bn_offhours_funding_confirm_hits=3)
    app = main.create_app(settings=settings, start_background_workers=True)
    async with app.router.lifespan_context(app):
        monitor = app.state.bn_offhours_funding_monitor
        assert isinstance(monitor, BnOffhoursFundingMonitor)
        assert monitor.store is app.state.snapshot_store
        assert monitor.schedule_cache is app.state.binance_trading_schedule_cache
        assert monitor.schedule_fetcher is binance.fetch_trading_schedule
        assert monitor.adapters == {"binance": binance}
        assert monitor.config == settings.bn_offhours_funding_config
        assert monitor.notifier is app.state.feishu_notifier
        assert monitor.settings_repo is app.state.settings_repo
        assert monitor.notify_enabled is True and monitor.feishu_live_send_enabled is False
        conn = monitor.repo.conn
        assert conn is not app.state.db
        assert (await first_iteration(app, "bn-offhours-funding")).last_ok_at is not None
        assert (await first_iteration(app, "bn-tradfi-schedule")).last_ok_at is not None
        binance.fetch_trading_schedule.assert_awaited_once()
        task = app.state.task_supervisor.tasks["bn-offhours-funding"]
        assert not task.done()
    assert task.done()
    with pytest.raises(ValueError, match="no active connection"):
        await conn.execute("SELECT 1")


async def test_schedule_error_reports_failed_heartbeat_and_keeps_running(settings, binance, funding_workers,
                                                                         monkeypatch, caplog):
    app = main.create_app(settings=settings, start_collector=True)
    refresh = AsyncMock(side_effect=RuntimeError("schedule unavailable"))
    monkeypatch.setattr(app.state.binance_trading_schedule_cache, "ensure_fresh", refresh)
    async with app.router.lifespan_context(app):
        status = await first_iteration(app, "bn-tradfi-schedule")
        assert status.last_ok_at is None and status.restarts == 0
        assert not app.state.task_supervisor.tasks["bn-tradfi-schedule"].done()
        refresh.assert_awaited_once_with(binance.fetch_trading_schedule)
        assert "Failed to refresh Binance TradFi trading schedule" in caplog.text


@pytest.mark.parametrize("fail_at", ["connect", "construct"])
async def test_monitor_init_failure_is_isolated(settings, binance, funding_workers, monkeypatch, caplog, fail_at):
    connect = main.connect_database
    connections = []

    async def connect_database(path, **kwargs):
        if kwargs.get("cache_size_kib") != 512:
            return await connect(path, **kwargs)
        if fail_at == "connect":
            raise RuntimeError("monitor connection failed")
        conn = await connect(path, **kwargs)
        connections.append(conn)
        return conn

    def fail_monitor(*args, **kwargs):
        raise RuntimeError("monitor construction failed")

    monkeypatch.setattr(main, "connect_database", connect_database)
    monkeypatch.setattr(main, "BnOffhoursFundingMonitor", fail_monitor)
    app = main.create_app(settings=replace(settings, bn_offhours_funding_enabled=True))
    async with app.router.lifespan_context(app):
        assert "Failed to initialize bn-offhours-funding monitor" in caplog.text
        assert app.state.bn_offhours_funding_monitor is None
        assert "bn-offhours-funding" not in app.state.task_supervisor.tasks
        assert (await first_iteration(app, "bn-tradfi-schedule")).last_ok_at is not None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test") as client:
            assert (await client.get("/api/health")).json()["status"] == "ok"
        if fail_at == "construct":
            [conn] = connections
            with pytest.raises(ValueError, match="no active connection"):
                await conn.execute("SELECT 1")


async def test_monitor_db_close_error_does_not_leak_main_db(settings, binance, funding_workers, monkeypatch, caplog):
    connect = main.connect_database

    async def connect_database(path, **kwargs):
        conn = await connect(path, **kwargs)
        if kwargs.get("cache_size_kib") == 512:
            real_close = conn.close

            async def failing_close():
                await real_close()
                raise RuntimeError("close boom")

            monkeypatch.setattr(conn, "close", failing_close)
        return conn

    monkeypatch.setattr(main, "connect_database", connect_database)
    app = main.create_app(settings=replace(settings, bn_offhours_funding_enabled=True), start_background_workers=True)
    async with app.router.lifespan_context(app):
        main_db = app.state.db
        assert app.state.bn_offhours_funding_monitor is not None
    assert "Failed to close bn-offhours-funding database on shutdown" in caplog.text
    with pytest.raises(ValueError, match="no active connection"):
        await main_db.execute("SELECT 1")

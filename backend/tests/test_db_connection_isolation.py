"""Keep repository rollbacks away from the application's shared writes."""

import ast
import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.db.database import connect_database
from app.main import create_app
from app.services.alert_delivery_store import AlertDeliveryStore


def test_rollback_calls_stay_in_isolated_connection_modules():
    app_root = Path(__file__).resolve().parents[1] / "app"
    allowed = {
        "db/auth.py",  # Dedicated authentication connection, never the shared business writer.
        "db/database.py",  # Recovery releases only a failed read snapshot.
        "db/market_identity_repository.py",
        "services/pair_spread_presets.py",
        "services/pair_spread_compare_groups.py",  # Shares dedicated preset_db + _write_lock with pair_spread_presets.
        "services/astro_card_attempts.py",
        "services/astro_drafts.py",  # Dedicated drafts_db connection, never the shared business writer.
    }
    unexpected = []
    for path in sorted(app_root.rglob("*.py")):
        module = path.relative_to(app_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "rollback" and module not in allowed):
                unexpected.append(f"{module}:{node.lineno}")
    assert not unexpected, (
        "New rollback callers must use an independent connection and join the whitelist: "
        + ", ".join(unexpected)
    )


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "memory"])
async def test_attempts_connection_lifespan(tmp_path, in_memory):
    db_path = ":memory:" if in_memory else str(tmp_path / "radar.db")
    app = create_app(
        settings=Settings(dashboard_auth_disabled=True, database_url=f"sqlite:///{db_path}"),
        start_background_workers=False,
    )
    async with app.router.lifespan_context(app):
        main_db = app.state.alert_event_repo.db
        auth_db = app.state.auth_store.db
        assert auth_db is not main_db
        attempts = app.state.astro_alert_service.attempts
        assert (attempts.db is main_db) is in_memory
        # The dedicated connection sees the schema initialized on the main one.
        assert await attempts.list_attempts() == []
        async with attempts.db.execute("PRAGMA busy_timeout") as cursor:
            assert (await cursor.fetchone())[0] == (5000 if in_memory else 15000)
    with pytest.raises(ValueError, match="no active connection"):
        await attempts.db.execute("SELECT 1")
    with pytest.raises(ValueError, match="no active connection"):
        await main_db.execute("SELECT 1")
    with pytest.raises(ValueError, match="no active connection"):
        await auth_db.execute("SELECT 1")


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, asyncio.CancelledError])
async def test_attempts_rollback_preserves_uncommitted_shared_write(tmp_path, monkeypatch, failure):
    db_path = str(tmp_path / "radar.db")
    app = create_app(
        settings=Settings(dashboard_auth_disabled=True, database_url=f"sqlite:///{db_path}"),
        start_background_workers=False,
    )
    async with app.router.lifespan_context(app):
        store = app.state.alert_delivery_store
        main_db = app.state.alert_event_repo.db
        assert store.db is main_db
        attempts = app.state.astro_alert_service.attempts
        # Stop the real repository after execute, before its actual commit.
        with monkeypatch.context() as paused:
            paused.setattr(main_db, "commit", AsyncMock())
            await store.mark_pending("shared-write", datetime.now(UTC))
        assert main_db.in_transaction

        rollback = AsyncMock(wraps=attempts.db.rollback)
        with monkeypatch.context() as failed:
            failed.setattr(attempts.db, "execute", AsyncMock(side_effect=failure("ledger failure")))
            failed.setattr(attempts.db, "rollback", rollback)
            with pytest.raises(failure, match="ledger failure"):
                await attempts.mark_pending(
                    {"name": "BTC", "type": "FF", "buyEx": "binance", "sellEx": "gate"},
                    "manual", False,
                )
        rollback.assert_awaited_once()
        await main_db.commit()
        # A fresh connection verifies that the original write was persisted.
        observer = await connect_database(db_path)
        try:
            rows = await AlertDeliveryStore(observer).load_all()
            assert [row.key for row in rows] == ["shared-write"]
            assert rows[0].pending_since is not None
        finally:
            await observer.close()


async def _pragma_int(db, name: str) -> int:
    async with db.execute(f"PRAGMA {name}") as cursor:
        return int((await cursor.fetchone())[0])


async def test_sqlite_pragmas_and_bounded_auxiliary_page_caches(tmp_path):
    db_path = str(tmp_path / "pragmas.db")
    custom = await connect_database(db_path, cache_size_kib=2048)
    try:
        assert await _pragma_int(custom, "journal_size_limit") == 67108864
        assert await _pragma_int(custom, "temp_store") == 2
        assert await _pragma_int(custom, "cache_size") == -2048
    finally:
        await custom.close()

    app = create_app(
        settings=Settings(dashboard_auth_disabled=True, database_url=f"sqlite:///{db_path}"),
        start_background_workers=False,
    )
    async with app.router.lifespan_context(app):
        assert await _pragma_int(app.state.db, "journal_size_limit") == 67108864
        assert await _pragma_int(app.state.db, "temp_store") == 2
        aux_connections = [
            app.state.auth_store.db,
            app.state.astro_alert_service.attempts.db,
            app.state.mobile_alert_repo.db,
            app.state.mobile_inbox.db,
            app.state.mobile_price_watch.repo.db,
            app.state.market_identity_repo.db,
            app.state.pair_spread_preset_repo.db,
            app.state.pair_spread_compare_group_repo.db,
            app.state.astro_draft_store._db,
            app.state.semi_signal_repo.db,
        ]
        assert app.state.pair_spread_compare_group_repo.db is app.state.pair_spread_preset_repo.db
        assert app.state.pair_spread_compare_group_repo._lock is app.state.pair_spread_preset_repo._write_lock
        for aux_db in aux_connections:
            assert aux_db is not app.state.db
            assert await _pragma_int(aux_db, "synchronous") == 1
            assert await _pragma_int(aux_db, "temp_store") == 2
            assert await _pragma_int(aux_db, "cache_size") == -1024


async def test_lifespan_shares_query_http_client_and_respects_preinjected_factories():
    app = create_app(
        settings=Settings(dashboard_auth_disabled=True, database_url="sqlite:///:memory:"),
        start_background_workers=False,
    )
    async with app.router.lifespan_context(app):
        pair_a = app.state.pair_spread_query_service_factory()
        pair_b = app.state.pair_spread_query_service_factory()
        premium = app.state.premium_index_query_service_factory()
        assert pair_a is not pair_b
        assert pair_a.client is pair_b.client is premium.client
        shared_client = pair_a.client
        await pair_a.aclose()
        await premium.aclose()
        assert not shared_client.is_closed
    assert shared_client.is_closed
    assert app.state.pair_spread_query_service_factory is None
    assert app.state.premium_index_query_service_factory is None

    custom_app = create_app(
        settings=Settings(dashboard_auth_disabled=True, database_url="sqlite:///:memory:"),
        start_background_workers=False,
    )
    custom_pair_factory = lambda: "custom-pair"
    custom_premium_factory = lambda: "custom-premium"
    custom_app.state.pair_spread_query_service_factory = custom_pair_factory
    custom_app.state.premium_index_query_service_factory = custom_premium_factory
    async with custom_app.router.lifespan_context(custom_app):
        assert custom_app.state.pair_spread_query_service_factory is custom_pair_factory
        assert custom_app.state.premium_index_query_service_factory is custom_premium_factory
    assert custom_app.state.pair_spread_query_service_factory is custom_pair_factory
    assert custom_app.state.premium_index_query_service_factory is custom_premium_factory


async def test_lifespan_shares_single_exchange_adapter_set_and_closes_idempotently(monkeypatch):
    import app.main as main_module
    from app.exchanges.gate import GateAdapter
    from app.exchanges.hyperliquid import HyperliquidAdapter

    calls = 0
    created_adapters = []

    def build_adapters():
        nonlocal calls
        calls += 1
        gate = GateAdapter()
        hl = HyperliquidAdapter()
        created_adapters.extend([gate, hl])
        return [gate, hl]

    monkeypatch.setattr(main_module, "default_exchange_adapters", build_adapters)
    monkeypatch.setattr(main_module, "_start_background_task", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module.GateBboRuntime, "start", AsyncMock())
    monkeypatch.setattr(main_module.GateBboRuntime, "aclose", AsyncMock())

    app = create_app(
        settings=Settings(
            dashboard_auth_disabled=True,
            database_url="sqlite:///:memory:",
            hl_bbo_enabled=True,
        ),
        start_collector=True,
    )
    async with app.router.lifespan_context(app):
        assert calls == 1
        gate, hl = created_adapters
        assert gate.bbo_runtime is app.state.gate_bbo_runtime
        assert hl.bbo_stream is app.state.hyperliquid_bbo_stream
        assert app.state.trade_availability_service.adapters["gate"] is gate
        assert app.state.trade_availability_service.adapters["hyperliquid"] is hl
        assert app.state.market_collector.adapters == [gate, hl]
        assert app.state.market_validation.adapters["gate"] is gate
        assert app.state.orderbook_validator.adapters["gate"] is gate
    assert all(adapter.client.is_closed for adapter in created_adapters)


async def test_prune_mobile_alerts_prunes_60_day_event_repositories_safely(monkeypatch, caplog):
    import app.main as main_module
    from app.db.repositories import AlertEventRepository, PhonePriceAlertEventRepository

    alert_prune = AsyncMock(return_value=3)
    phone_prune = AsyncMock(side_effect=RuntimeError("transient prune error"))
    monkeypatch.setattr(AlertEventRepository, "prune", alert_prune, raising=False)
    monkeypatch.setattr(PhonePriceAlertEventRepository, "prune", phone_prune, raising=False)
    monkeypatch.setattr(main_module, "default_exchange_adapters", list)

    before = datetime.now(UTC)
    app = create_app(
        settings=Settings(dashboard_auth_disabled=True, database_url="sqlite:///:memory:"),
        start_background_workers=False,
    )
    async with app.router.lifespan_context(app):
        after = datetime.now(UTC)
    alert_prune.assert_awaited_once()
    cutoff = alert_prune.await_args.args[0]
    assert before.timestamp() - 30 * 86400 - 5 <= cutoff.timestamp() <= after.timestamp() - 30 * 86400 + 5
    phone_prune.assert_awaited_once()
    assert "Failed to prune phone price alert event history" in caplog.text

    # 显式覆盖 alert_events_retention_days=60 时仍按指定保留天数裁剪
    alert_prune.reset_mock()
    before_custom = datetime.now(UTC)
    app_custom = create_app(
        settings=Settings(
            dashboard_auth_disabled=True,
            database_url="sqlite:///:memory:",
            alert_events_retention_days=60,
        ),
        start_background_workers=False,
    )
    async with app_custom.router.lifespan_context(app_custom):
        after_custom = datetime.now(UTC)
    alert_prune.assert_awaited_once()
    cutoff_custom = alert_prune.await_args.args[0]
    assert (
        before_custom.timestamp() - 60 * 86400 - 5
        <= cutoff_custom.timestamp()
        <= after_custom.timestamp() - 60 * 86400 + 5
    )


pytestmark = pytest.mark.usefixtures("legacy_auth_sessions")

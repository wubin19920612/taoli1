from auth_helpers import TEST_TOTP_SECRET, session_headers
import asyncio

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.database import connect_database
from app.db.repositories import SettingsRepository
from app.db.schema import initialize_schema
from app.main import create_app
from app.models.settings import FloatingWatchMutation, FloatingWatchSettings


@pytest.mark.asyncio
async def test_floating_watch_repository_round_trip() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)

        assert await repo.get_floating_watch_settings() == FloatingWatchSettings()

        await asyncio.gather(
            repo.mutate_floating_watch_settings(
                FloatingWatchMutation(action="add", item_type="symbol", value="btc")
            ),
            repo.mutate_floating_watch_settings(
                FloatingWatchMutation(action="add", item_type="symbol", value="eth/usdt")
            ),
            repo.mutate_floating_watch_settings(
                FloatingWatchMutation(action="add", item_type="pair", value=" pair-a ")
            ),
        )
        loaded = await repo.get_floating_watch_settings()

        assert loaded.symbols == ["BTCUSDT", "ETHUSDT"]
        assert loaded.pair_ids == ["pair-a"]
    finally:
        await db.close()


def test_floating_watch_api_syncs_devices_and_protects_writes() -> None:
    app = create_app(
        settings=Settings(dashboard_totp_secret=TEST_TOTP_SECRET,
            dashboard_password="secret",
            database_url="sqlite:///:memory:",
        )
    )

    with TestClient(app) as client:
        assert client.get("/api/settings/floating-watch", headers=session_headers("secret")).json() == {
            "symbols": [],
            "pair_ids": [],
            "hidden_positions": [],
        }

        unauthorized = client.post(
            "/api/settings/floating-watch/items",
            json={"action": "add", "item_type": "symbol", "value": "btc"},
        )
        assert unauthorized.status_code == 401

        saved = client.post(
            "/api/settings/floating-watch/items",
            headers=session_headers("secret"),
            json={"action": "add", "item_type": "symbol", "value": "btc"},
        )
        assert saved.status_code == 200
        assert saved.json() == {
            "symbols": ["BTCUSDT"],
            "pair_ids": [],
            "hidden_positions": [],
        }

        pair_saved = client.post(
            "/api/settings/floating-watch/items",
            headers=session_headers("secret"),
            json={"action": "add", "item_type": "pair", "value": "pair-a"},
        )
        assert pair_saved.json()["pair_ids"] == ["pair-a"]

        second_device = client.get("/api/settings/floating-watch", headers=session_headers("secret"))
        assert second_device.json() == pair_saved.json()


def test_index_component_auto_watch_switch_syncs_server_watchlist() -> None:
    app = create_app(settings=Settings(dashboard_totp_secret=TEST_TOTP_SECRET, dashboard_password="secret", database_url="sqlite:///:memory:"))
    with TestClient(app) as client:
        async def astro_pairs():
            return [{"name": "VANRY", "type": "FF", "status": False, "aExPosition": "1"}]

        app.state.astro_client.list_pairs = astro_pairs
        assert client.get("/api/index-components/auto-watch").status_code == 401
        headers = session_headers("secret")
        assert client.get("/api/index-components/auto-watch", headers=headers).json() == {
            "enabled": False, "items": [], "error": None
        }
        unauthorized = client.put("/api/index-components/auto-watch", json={"enabled": True})
        assert unauthorized.status_code == 401
        client.post(
            "/api/settings/floating-watch/items", headers=headers,
            json={"action": "add", "item_type": "symbol", "value": "ttwo"},
        )

        enabled = client.put(
            "/api/index-components/auto-watch", headers=headers, json={"enabled": True}
        )
        assert enabled.status_code == 200
        assert {(item["source"], item["symbol"]) for item in enabled.json()["items"]} == {
            ("floating_symbols", "TTWOUSDT"), ("positions", "VANRYUSDT")
        }
        assert client.get("/api/index-components/auto-watch", headers=headers).json()["enabled"] is True
        assert client.post("/api/index-components/auto-watch/sync").status_code == 401

        disabled = client.put(
            "/api/index-components/auto-watch", headers=headers, json={"enabled": False}
        )
        assert disabled.json()["items"] == []


def test_index_component_notification_switch_requires_password_and_persists() -> None:
    app = create_app(settings=Settings(dashboard_totp_secret=TEST_TOTP_SECRET, dashboard_password="secret", database_url="sqlite:///:memory:"))
    with TestClient(app) as client:
        path = "/api/index-components/notifications"
        headers = session_headers("secret")
        assert client.get(path).status_code == 401
        assert client.put(path, json={"enabled": False}).status_code == 401
        assert client.get(path, headers=headers).json() == {"enabled": True}
        assert client.put(path, headers=headers, json={"enabled": False}).json() == {"enabled": False}
        assert client.get(path, headers=headers).json() == {"enabled": False}


def test_pair_spread_query_route_supports_lightweight_floating_watch_and_legacy_stubs() -> None:
    from datetime import UTC, datetime, timedelta

    from app.models.pair_spread import (
        PairSpreadCurrentLeg,
        PairSpreadLegQuery,
        PairSpreadPriceField,
        PairSpreadQueryResult,
        PairSpreadValueStats,
    )
    from app.services.pair_spread_query import (
        _REALTIME_PAIR_FUNDING_CACHE,
        _REALTIME_PAIR_OPEN_INTEREST_CACHE,
        _REALTIME_PAIR_SPREAD_CACHE,
        PairSpreadQueryService,
    )

    _REALTIME_PAIR_SPREAD_CACHE.clear()
    _REALTIME_PAIR_FUNDING_CACHE.clear()
    _REALTIME_PAIR_OPEN_INTEREST_CACHE.clear()

    base = datetime(2026, 7, 10, 8, 0, tzinfo=UTC)

    class OfflineRealtimeService(PairSpreadQueryService):
        right_price = 101.0

        async def _fetch_current_leg(self, exchange: str, symbol: str, market_type=None):
            price = 100.0 if exchange == "binance" else self.right_price
            return PairSpreadCurrentLeg(
                exchange=exchange,
                symbol=symbol,
                raw_symbol=symbol,
                price=price,
                price_field=PairSpreadPriceField.MID_PRICE,
                bid_price=price - 0.05,
                ask_price=price + 0.05,
                mid_price=price,
                funding_rate_pct=0.01,
                open_interest_usdt=10_000.0,
                timestamp=base,
            )

    app = create_app(
        settings=Settings(
            dashboard_totp_secret=TEST_TOTP_SECRET,
            dashboard_password="secret",
            database_url="sqlite:///:memory:",
        )
    )
    app.state.pair_spread_query_service_factory = OfflineRealtimeService
    headers = session_headers("secret")

    try:
        with TestClient(app) as client:
            first_4h = client.get(
                "/api/pair-spread/query",
                headers=headers,
                params={
                    "leg1_exchange": "binance",
                    "leg1_symbol": "BTCUSDT",
                    "leg2_exchange": "okx",
                    "leg2_symbol": "BTCUSDT",
                    "hours": 4,
                    "interval_seconds": 5,
                    "end_at": base.isoformat(),
                },
            )
            assert first_4h.status_code == 200
            assert len(first_4h.json()["points"]) == 1

            OfflineRealtimeService.right_price = 103.0
            floating_1h = client.get(
                "/api/pair-spread/query",
                headers=headers,
                params={
                    "leg1_exchange": "binance",
                    "leg1_symbol": "BTCUSDT",
                    "leg2_exchange": "okx",
                    "leg2_symbol": "BTCUSDT",
                    "hours": 1,
                    "interval_seconds": 5,
                    "include_current": "true",
                    "include_series": "false",
                    "end_at": (base + timedelta(hours=3, minutes=30)).isoformat(),
                },
            )
            assert floating_1h.status_code == 200
            floating_payload = floating_1h.json()
            assert floating_payload["points"] == []
            assert floating_payload["open_interest"] == []
            assert floating_payload["realtime_funding"] == []
            assert floating_payload["funding_history"] == []
            assert floating_payload["point_count"] == 1
            assert floating_payload["current"]["spread_abs"] == pytest.approx(3.0)

            resumed_4h = client.get(
                "/api/pair-spread/query",
                headers=headers,
                params={
                    "leg1_exchange": "binance",
                    "leg1_symbol": "BTCUSDT",
                    "leg2_exchange": "okx",
                    "leg2_symbol": "BTCUSDT",
                    "hours": 4,
                    "interval_seconds": 5,
                    "end_at": (base + timedelta(hours=3, minutes=30)).isoformat(),
                },
            )
            assert resumed_4h.status_code == 200
            assert len(resumed_4h.json()["points"]) == 2

            # Verify legacy fake service.query stubs without include_series remain compatible.
            class LegacyStubService:
                async def query(
                    self,
                    leg1: PairSpreadLegQuery,
                    leg2: PairSpreadLegQuery,
                    *,
                    hours: int,
                    interval_minutes: int = 1,
                    interval_seconds: int | None = None,
                    leg2_multiplier: float = 1.0,
                    now: datetime | None = None,
                    include_current: bool = True,
                ) -> PairSpreadQueryResult:
                    return PairSpreadQueryResult(
                        leg1=leg1,
                        leg2=leg2,
                        hours=hours,
                        interval_minutes=interval_minutes,
                        interval_seconds=interval_seconds or 60,
                        leg2_multiplier=leg2_multiplier,
                        observed_at=now or base,
                        point_count=0,
                        spread_abs=PairSpreadValueStats(),
                        spread_pct=PairSpreadValueStats(),
                        points=[],
                    )

            app.state.pair_spread_query_service_factory = LegacyStubService
            legacy_ok = client.get(
                "/api/pair-spread/query",
                headers=headers,
                params={
                    "leg1_exchange": "binance",
                    "leg1_symbol": "BTCUSDT",
                    "leg2_exchange": "okx",
                    "leg2_symbol": "BTCUSDT",
                    "hours": 1,
                },
            )
            assert legacy_ok.status_code == 200
    finally:
        _REALTIME_PAIR_SPREAD_CACHE.clear()
        _REALTIME_PAIR_FUNDING_CACHE.clear()
        _REALTIME_PAIR_OPEN_INTEREST_CACHE.clear()


pytestmark = pytest.mark.usefixtures("legacy_auth_sessions")

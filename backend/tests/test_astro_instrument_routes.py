from auth_helpers import TEST_TOTP_SECRET, session_headers
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.models.astro import AstroAlertActionResult
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import DepthValidationResult, OrderBookLevel, OrderBookSnapshot
from app.models.settings import AstroCardSettings, RiskSettings
from app.services.astro_alerts import AstroAlertService
from app.services.gate_crossex_hyperliquid import GateCrossExHyperliquidCatalog
from app.services.snapshot_store import SnapshotStore

pytestmark = pytest.mark.usefixtures("astro_attempts_for_services")


def _install_exact_books(app, *, snapshot_timestamp=False):
    class ExactBookAdapter:
        def __init__(self, row):
            self.name, self.row = row.exchange, row

        async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
            return OrderBookSnapshot(exchange=self.name, symbol=symbol, market_type=market_type, raw_symbol=raw_symbol,
                                     bids=[OrderBookLevel(price=self.row.bid, size=100000)],
                                     asks=[OrderBookLevel(price=self.row.ask, size=100000)],
                                     timestamp=self.row.timestamp if snapshot_timestamp else datetime.now(UTC))

    app.state.market_validation.set_adapters([ExactBookAdapter(row) for row in app.state.snapshot_store.get_all_markets()])


def market(
    exchange: str,
    bid: float,
    ask: float,
    *,
    timestamp: datetime | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="BTCUSDT",
        base="BTC",
        exchange=exchange,
        market_type=MarketType.FUTURE,
        bid=bid,
        ask=ask,
        volume_24h_usdt=1_000_000,
        funding_rate_pct=0.01,
        funding_interval_hours=8,
        timestamp=timestamp or datetime.now(UTC),
        raw_symbol="BTC-USDT-SWAP" if exchange == "okx" else "BTCUSDT",
    )


def route() -> dict[str, str]:
    return {
        "symbol": "BTCUSDT",
        "buy_exchange": "okx",
        "buy_market_type": "future",
        "sell_exchange": "binance",
        "sell_market_type": "future",
    }


class FakeAstroSubmitService:
    def __init__(self) -> None:
        self.calls = []
        self.requests = []
        self.settings_requests = []
        self.card_settings = AstroCardSettings()
        self.risk_settings_loader = None

    async def handle_manual_create(
        self, opportunity, card_request, card_settings=None, *, manual_review=None, depth_check=None,
    ):
        if depth_check is not None:
            await depth_check()
        self.calls.append(opportunity)
        self.requests.append(card_request)
        self.settings_requests.append(card_settings)
        return AstroAlertActionResult(
            enabled=True,
            status="created",
            action="add",
            message="created from instrument lookup",
            pair_name="BTC",
            pair_type="FF",
        )


class RecordingAstroClient:
    def __init__(self) -> None:
        self.added = []

    async def list_pairs(self):
        return []

    async def add_pair(self, pair):
        self.added.append(pair)
        return {"code": 0}

    async def update_pair(self, pair):
        raise AssertionError("Manual acceptance must not update an existing card")


class FakeOrderBookValidator:
    def __init__(self, result: DepthValidationResult) -> None:
        self.result = result

    async def validate(
        self,
        opportunity,
        risk_settings,
        card_settings=None,
        override_notional_usdt=None,
    ) -> DepthValidationResult:
        return self.result


class RiskSettingsRepository:
    def __init__(self, settings: RiskSettings | None = None) -> None:
        self.settings = settings or RiskSettings(excluded_symbols=["BTCUSDT"])

    async def get_risk_settings(self) -> RiskSettings:
        return self.settings

    async def find_astro_card_settings(self):
        return None


class FailingRiskSettingsRepository(RiskSettingsRepository):
    async def get_risk_settings(self) -> RiskSettings:
        raise RuntimeError("database unavailable")

    async def find_astro_card_settings(self):
        raise RuntimeError("database unavailable")

    async def set_astro_card_settings(self, settings: AstroCardSettings):
        raise RuntimeError("database unavailable")


class FailingAstroSettingsWriteRepository(RiskSettingsRepository):
    async def find_astro_card_settings(self):
        return AstroCardSettings(max_trade_usdt=11, leverage=3)

    async def set_astro_card_settings(self, settings: AstroCardSettings):
        raise RuntimeError("database unavailable")


def instrument_app(
    *, dashboard_password: str = "", astro_dry_run_only: bool = True,
    astro_manual_card_create: bool = False,
):
    store = SnapshotStore()
    store.set_all_markets(
        [
            market("okx", bid=99, ask=100),
            market("binance", bid=101, ask=102),
        ]
    )
    return create_app(
        snapshot_store=store,
        settings=Settings(dashboard_totp_secret=TEST_TOTP_SECRET,
            database_url="sqlite:///:memory:",
            dashboard_password=dashboard_password, dashboard_auth_disabled=not dashboard_password,
            astro_dry_run_only=astro_dry_run_only,
            astro_manual_card_create=astro_manual_card_create,
        ),
    )


@pytest.mark.parametrize("preference,kind,opening", [
    (None, "FR", "0.990099"), ("FF", "FF", "0.009950"), ("FR", "FR", "0.990099"),
])
def test_instrument_astro_preview_uses_selected_live_market_direction(preference, kind, opening) -> None:
    app = instrument_app()

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post("/api/astro/instrument/preview", json={**route(), "futures_card_type": preference})

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is True
    assert payload["pair"]["type"] == kind
    assert payload["pair"]["buyEx"] == "okx"
    assert payload["pair"]["sellEx"] == "binance"
    assert payload["pair"]["openPosition"] == opening
    assert "系统当前处于 dry-run 模式" in payload["warnings"][0]
    assert not any("Dry-run only" in warning for warning in payload["warnings"])


def test_instrument_astro_preview_offers_plain_and_gc_lighter_routes() -> None:
    app = instrument_app()
    app.state.snapshot_store.set_all_markets([
        market("lighter", bid=99, ask=100), market("binance", bid=101, ask=102)
    ])
    selected = {
        **route(), "buy_exchange": "lighter", "sell_exchange": "binance"
    }
    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post("/api/astro/instrument/preview", json=selected)
    assert response.status_code == 200
    payload = response.json()
    pair = payload["pair"]
    assert pair["buyEx"] == "lighter"
    assert pair["sellEx"] == "binance"
    assert [
        (route["card_variant"], route["buy_exchange"], route["sell_exchange"])
        for route in payload["route_variants"]
    ] == [
        ("non_gc", "lighter", "binance"),
        ("gc", "gc-lighter", "gc-binance"),
    ]


@pytest.mark.parametrize("aster_buy", [False, True])
def test_instrument_astro_preview_offers_gc_aster_routes(aster_buy: bool) -> None:
    app = instrument_app()
    buy_exchange, sell_exchange = ("aster", "gate") if aster_buy else ("gate", "aster")
    app.state.snapshot_store.set_all_markets([
        market(buy_exchange, bid=99, ask=100), market(sell_exchange, bid=101, ask=102)
    ])
    selected = {**route(), "buy_exchange": buy_exchange, "sell_exchange": sell_exchange}

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post("/api/astro/instrument/preview", json=selected)

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is True
    assert [
        (item["card_variant"], item["buy_exchange"], item["sell_exchange"])
        for item in payload["route_variants"]
    ] == [
        ("non_gc", buy_exchange, sell_exchange),
        ("gc", "gc-aster", "gc-gate") if aster_buy else ("gc", "gc-gate", "gc-aster"),
    ]


@pytest.mark.parametrize("dex,supported", [("para", False), ("io", False), ("xyz", True)])
@pytest.mark.parametrize("hl_buy", [False, True])
def test_hl_preview_matches_exact_gate_dex_with_gc_default(
    dex: str, supported: bool, hl_buy: bool,
) -> None:
    app = instrument_app()

    class GcSettingsRepository(RiskSettingsRepository):
        async def find_astro_card_settings(self):
            return AstroCardSettings(card_variant="gc")

    async def fetch_symbol(symbols):
        return [{
            "symbol": symbols.split(",")[-1], "exchange_type": "HYPERLIQUID", "business_type": "FUTURE",
            "state": "live", "tag": "xyz", "support_cross": "false",
        }]

    app.state.astro_hl_gc_catalog = GateCrossExHyperliquidCatalog(fetch_symbol)
    buy, sell = ("hyperliquid", "bitget") if hl_buy else ("bitget", "hyperliquid")
    app.state.snapshot_store.set_all_markets([
        market(buy, bid=99, ask=100).model_copy(update={
            "raw_symbol": f"{dex}:BTC" if hl_buy else "BTCUSDT",
        }),
        market(sell, bid=101, ask=102).model_copy(update={
            "raw_symbol": "BTCUSDT" if hl_buy else f"{dex}:BTC",
        }),
    ])

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        app.state.settings_repo = GcSettingsRepository(RiskSettings(excluded_symbols=[]))
        response = client.post("/api/astro/instrument/preview", json={
            **route(), "buy_exchange": buy, "sell_exchange": sell,
        })

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is True
    assert payload["card_variant"] == ("gc" if supported else "non_gc")
    assert payload["pair"]["aHlDex" if hl_buy else "bHlDex"] == dex
    expected = [{
        "card_variant": "non_gc",
        "buy_exchange": "hl" if hl_buy else "bitget",
        "sell_exchange": "bitget" if hl_buy else "hl",
    }]
    if supported:
        expected.append({
            "card_variant": "gc",
            "buy_exchange": "gc-hl" if hl_buy else "bitget",
            "sell_exchange": "bitget" if hl_buy else "gc-hl",
        })
    assert payload["route_variants"] == expected


@pytest.mark.parametrize("rh_buy", [False, True])
@pytest.mark.parametrize("counterparty", ["bitget", "binance", "lighter"])
def test_rh_lighter_market_allows_authenticated_manual_create(
    counterparty: str, rh_buy: bool,
) -> None:
    app = instrument_app(dashboard_password="secret")
    buy, sell = ("rh-lighter", counterparty) if rh_buy else (counterparty, "rh-lighter")
    app.state.snapshot_store.set_all_markets([
        market(buy, bid=99, ask=100), market(sell, bid=101, ask=102)
    ])
    service = FakeAstroSubmitService()
    app.state.astro_alert_service = service
    app.state.orderbook_validator = FakeOrderBookValidator(
        DepthValidationResult(
            passed=True, target_notional_usdt=1000,
            buy_filled_usdt=1000, sell_filled_usdt=1000, buy_vwap=100, sell_vwap=101,
            quoted_open_pct=1, executable_open_pct=1, effective_executable_edge_pct=1,
            slippage_loss_pct=0, blockers=[], warnings=[],
        )
    )
    selected = {
        **route(), "buy_exchange": buy, "sell_exchange": sell
    }

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        _install_exact_books(app)
        preview = client.post("/api/astro/instrument/preview", headers=session_headers("secret"), json=selected)
        unauthorized = client.post("/api/astro/instrument/card", json={
            "route": selected, "card": {"open_enabled": False, "card_variant": "non_gc"},
            "expected_open_spread_pct": 1,
        })
        create = client.post(
            "/api/astro/instrument/card",
            headers=session_headers("secret"),
            json={
                "route": selected,
                "card": {"open_enabled": False, "card_variant": "non_gc"},
                "expected_open_spread_pct": 1,
            },
        )
    assert preview.status_code == 200
    assert preview.json()["can_submit"] is True
    assert preview.json()["blockers"] == []
    assert preview.json()["pair"]["buyEx"] == buy
    assert preview.json()["pair"]["sellEx"] == sell
    assert not any("gc-rh-lighter" in str(item) for item in preview.json()["route_variants"])
    assert unauthorized.status_code == 401
    assert create.status_code == 200
    assert len(service.calls) == 1
    assert service.calls[0].buy_exchange == buy
    assert service.calls[0].sell_exchange == sell
    assert service.requests[0].open_enabled is False


def test_instrument_astro_preview_explains_when_confirm_will_write_to_astro() -> None:
    app = instrument_app(astro_dry_run_only=False)

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post("/api/astro/instrument/preview", json=route())

    assert response.status_code == 200
    assert "确认创建后会实际写入 Astro" in response.json()["warnings"][0]


def test_rh_lighter_manual_api_reaches_sdk_with_exact_paused_openai_card() -> None:
    app = instrument_app(
        dashboard_password="secret", astro_dry_run_only=False, astro_manual_card_create=True,
    )
    selected = {
        **route(), "symbol": "OPENAIUSDT", "buy_exchange": "bitget",
        "sell_exchange": "rh-lighter",
    }
    app.state.snapshot_store.set_all_markets([
        market("bitget", bid=99, ask=100).model_copy(update={
            "symbol": "OPENAIUSDT", "base": "OPENAI", "raw_symbol": "OPENAIUSDT",
        }),
        market("rh-lighter", bid=101, ask=102).model_copy(update={
            "symbol": "OPENAIUSDT", "base": "OPENAI", "raw_symbol": "OPENAI",
            "funding_interval_hours": 1,
        }),
    ])
    sdk_client = RecordingAstroClient()
    app.state.astro_alert_service = AstroAlertService(
        sdk_client, app.state.settings, add_restart_delay_seconds=0,
    )
    app.state.orderbook_validator = FakeOrderBookValidator(
        DepthValidationResult(
            passed=True, target_notional_usdt=1000,
            buy_filled_usdt=1000, sell_filled_usdt=1000, buy_vwap=100, sell_vwap=101,
            quoted_open_pct=1, executable_open_pct=1, effective_executable_edge_pct=1,
            slippage_loss_pct=0, blockers=[], warnings=[],
        )
    )
    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        _install_exact_books(app)
        preview = client.post("/api/astro/instrument/preview", headers=session_headers("secret"), json=selected)
        response = client.post(
            "/api/astro/instrument/card", headers=session_headers("secret"),
            json={
                "route": selected,
                "expected_open_spread_pct": preview.json()["source_open_spread_pct"],
                "card": {
                    "open_enabled": False, "card_variant": "non_gc", "max_trade_usdt": 3000,
                    "leverage": 5, "min_notional": 20, "max_notional": 30,
                },
            },
        )

    assert response.status_code == 200
    assert response.json()["status"] == "created"
    assert len(sdk_client.added) == 1
    assert sdk_client.added[0].items() >= {
        "name": "OPENAI-OPENAI", "type": "FR", "buyEx": "bitget", "sellEx": "rh-lighter",
        "status": False, "disableOpen": True, "maxTradeUSDT": "3000", "leverage": "5",
        "minNotional": "20", "maxNotional": "30",
    }.items()


def test_instrument_astro_preview_surfaces_global_blacklist() -> None:
    app = instrument_app()

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        app.state.settings_repo = RiskSettingsRepository()
        response = client.post("/api/astro/instrument/preview", json=route())

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is True
    assert payload["pair"] is not None
    assert payload["blockers"] == []
    assert any("BTCUSDT 已在全局黑名单" in warning for warning in payload["warnings"])
    assert any("仅作风险提示，未拦截创建" in warning for warning in payload["warnings"])


def test_instrument_astro_preview_allows_selected_negative_spread_direction() -> None:
    app = instrument_app()
    reverse_route = {
        **route(),
        "buy_exchange": "binance",
        "sell_exchange": "okx",
    }

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post("/api/astro/instrument/preview", json=reverse_route)

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is True
    assert payload["pair"]["buyEx"] == "binance"
    assert payload["pair"]["sellEx"] == "okx"
    assert payload["pair"]["openPosition"] == "1.030303"
    assert payload["pair"]["closePosition"] == "1.031334"
    assert any("Open spread must be positive" in warning for warning in payload["warnings"])


def test_instrument_astro_preview_maps_future_to_spot_route_to_fs() -> None:
    app = instrument_app()
    app.state.snapshot_store.set_all_markets(
        [
            market("binance", bid=99, ask=100),
            market("okx", bid=101, ask=102).model_copy(
                update={"market_type": MarketType.SPOT}
            ),
        ]
    )
    reverse_sf_route = {
        "symbol": "BTCUSDT",
        "buy_exchange": "binance",
        "buy_market_type": "future",
        "sell_exchange": "okx",
        "sell_market_type": "spot",
    }

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post(
            "/api/astro/instrument/preview",
            json=reverse_sf_route,
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is True
    assert payload["pair"]["type"] == "FS"
    assert payload["pair"]["buyEx"] == "binance"
    assert payload["pair"]["sellEx"] == "okx"
    assert any("Astro FS" in warning for warning in payload["warnings"])


def test_instrument_astro_preview_warns_when_risk_settings_cannot_be_loaded() -> None:
    app = instrument_app()

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        app.state.settings_repo = FailingRiskSettingsRepository()
        response = client.post("/api/astro/instrument/preview", json=route())

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is True
    assert payload["pair"] is not None
    assert any("读取全局风险设置失败" in warning for warning in payload["warnings"])
    assert any("读取 Astro 建卡设置失败" in warning for warning in payload["warnings"])
    assert any("仅作风险提示，未拦截创建" in warning for warning in payload["warnings"])


def test_instrument_astro_create_rebuilds_route_and_passes_sizing_to_shared_service() -> None:
    app = instrument_app(dashboard_password="secret")
    service = FakeAstroSubmitService()
    app.state.astro_alert_service = service

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post(
            "/api/astro/instrument/card",
            headers=session_headers("secret"),
            json={
                "route": route(),
                "card": {
                    "max_trade_usdt": 25,
                    "leverage": 2,
                    "min_notional": 10,
                    "max_notional": 25,
                    "open_enabled": False,
                },
                "expected_open_spread_pct": 1,
            },
        )

    assert response.status_code == 200
    assert response.json()["status"] == "created"
    assert len(service.calls) == 1
    opportunity = service.calls[0]
    assert opportunity.buy_exchange == "okx"
    assert opportunity.buy_raw_symbol == "BTC-USDT-SWAP"
    assert opportunity.sell_exchange == "binance"
    assert opportunity.sell_raw_symbol == "BTCUSDT"
    assert service.requests[0].max_trade_usdt == 25
    assert service.requests[0].leverage == 2


def test_instrument_astro_create_warns_but_continues_when_order_book_validation_fails() -> None:
    app = instrument_app(dashboard_password="secret")
    service = FakeAstroSubmitService()
    app.state.astro_alert_service = service
    app.state.orderbook_validator = FakeOrderBookValidator(
        DepthValidationResult(
            passed=False,
            target_notional_usdt=100,
            required_depth_usdt=200,
            price_band_pct=0.2,
            buy_filled_usdt=7.03,
            sell_filled_usdt=100,
            buy_vwap=100,
            sell_vwap=101,
            quoted_open_pct=1,
            executable_open_pct=0.8,
            effective_executable_edge_pct=0.5,
            slippage_loss_pct=0.2,
            blockers=["买入侧价格带深度不足：7.03/200.00 USDT"],
            warnings=[],
        )
    )

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post(
            "/api/astro/instrument/card",
            headers=session_headers("secret"),
            json={
                "route": route(),
                "card": {"max_trade_usdt": 100, "max_notional": 100},
                "expected_open_spread_pct": 1,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "created"
    assert "created from instrument lookup" in payload["message"]
    assert "订单簿校验未通过" in payload["warnings"][0]
    assert "人工建卡，仅作风险提示，未拦截创建" in payload["warnings"][0]
    assert len(service.calls) == 1


def test_instrument_astro_create_requires_dashboard_password() -> None:
    app = instrument_app(dashboard_password="secret")

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post(
            "/api/astro/instrument/card",
            json={
                "route": route(),
                "card": {},
                "expected_open_spread_pct": 1,
            },
        )

    assert response.status_code == 401


def test_instrument_astro_preview_warns_for_ignored_exchange_without_blocking() -> None:
    app = instrument_app()

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        app.state.settings_repo = RiskSettingsRepository(
            RiskSettings(ignored_exchanges=["okx"])
        )
        response = client.post("/api/astro/instrument/preview", json=route())

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is True
    assert payload["pair"] is not None
    assert any("okx 已在全局忽略交易所列表" in warning for warning in payload["warnings"])


def test_instrument_astro_preview_blocks_stale_market_snapshot_even_for_manual_create() -> None:
    app = instrument_app()
    now = datetime.now(UTC)
    app.state.snapshot_store.set_all_markets(
        [
            market("okx", bid=99, ask=100, timestamp=now - timedelta(seconds=31)),
            market("binance", bid=101, ask=102, timestamp=now),
        ]
    )

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post("/api/astro/instrument/preview", json=route())

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_submit"] is False
    assert payload["pair"] is None
    assert any("报价已过期" in blocker for blocker in payload["blockers"])
    assert any("买入侧 okx future 行情已过期" in warning for warning in payload["warnings"])


def test_instrument_astro_create_warns_for_spread_drift_and_continues() -> None:
    app = instrument_app(dashboard_password="secret")
    service = FakeAstroSubmitService()
    app.state.astro_alert_service = service

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        response = client.post(
            "/api/astro/instrument/card",
            headers=session_headers("secret"),
            json={
                "route": route(),
                "card": {},
                "expected_open_spread_pct": 0.2,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "created"
    assert len(service.calls) == 1
    assert any("预览后可成交价差变化过大" in warning for warning in payload["warnings"])
    assert any("仅作风险提示，未拦截创建" in warning for warning in payload["warnings"])


def test_instrument_astro_create_warns_when_risk_settings_cannot_be_loaded() -> None:
    app = instrument_app(dashboard_password="secret")
    service = FakeAstroSubmitService()
    cached_settings = AstroCardSettings(max_trade_usdt=1000, leverage=5, open_enabled=True)
    service.card_settings = cached_settings
    app.state.astro_alert_service = service

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        app.state.settings_repo = FailingRiskSettingsRepository()
        response = client.post(
            "/api/astro/instrument/card",
            headers=session_headers("secret"),
            json={
                "route": route(),
                "card": {"leverage": 2},
                "expected_open_spread_pct": 1,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "created"
    assert len(service.calls) == 1
    assert service.card_settings == cached_settings
    assert service.settings_requests == [
        app.state.settings.astro_card_settings.model_copy(update={"leverage": 2})
    ]
    assert any("读取全局风险设置失败" in warning for warning in payload["warnings"])
    assert any("读取 Astro 建卡设置失败" in warning for warning in payload["warnings"])


def test_instrument_astro_create_warns_when_default_settings_cannot_be_saved() -> None:
    app = instrument_app(dashboard_password="secret", astro_dry_run_only=False)
    service = FakeAstroSubmitService()
    original_settings = AstroCardSettings(max_trade_usdt=11, leverage=3)
    service.card_settings = original_settings
    app.state.astro_alert_service = service

    with TestClient(app) as client:
        _install_exact_books(app, snapshot_timestamp=True)
        app.state.settings_repo = FailingAstroSettingsWriteRepository()
        response = client.post(
            "/api/astro/instrument/card",
            headers=session_headers("secret"),
            json={
                "route": route(),
                "card": {
                    "max_trade_usdt": 25,
                    "save_as_default": True,
                },
                "expected_open_spread_pct": 1,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "created"
    assert len(service.calls) == 1
    assert len(service.requests) == 1
    assert service.requests[0].max_trade_usdt == 25
    assert service.card_settings == original_settings
    assert any("保存 Astro 默认建卡设置失败" in warning for warning in payload["warnings"])


pytestmark = [*([pytestmark] if "pytestmark" in globals() and not isinstance(pytestmark, list) else globals().get("pytestmark", [])), pytest.mark.usefixtures("legacy_auth_sessions")]

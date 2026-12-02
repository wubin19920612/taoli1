from datetime import UTC, datetime
from typing import Any

import pytest

from app.core.config import Settings
from app.models.astro import AstroCardCreateRequest
from app.models.market import MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AstroCardSettings, RiskSettings
from app.services.astro_alerts import AstroAlertService
from app.services.astro_client import AstroClientError
from app.services.gate_crossex_hyperliquid import GateCrossExHyperliquidCatalog

pytestmark = pytest.mark.usefixtures("astro_attempts_for_services")


@pytest.fixture(autouse=True)
def stub_gate_hl_symbols(monkeypatch):
    async def fetch_symbol(self, symbols):
        symbol = symbols.split(",")[-1]  # legacy name; prefixed HIP-3 names are not listed here
        coin = symbol.removeprefix("HYPERLIQUID_FUTURE_").removesuffix("_USDC")
        dex = {"TTWO": "para", "CIFR": "para", "NET": "xyz", "BTC": ""}.get(coin)
        return [] if dex is None else [{
            "symbol": symbol, "exchange_type": "HYPERLIQUID", "business_type": "FUTURE",
            "state": "live", "tag": dex, "support_cross": "false",
        }]

    monkeypatch.setattr(GateCrossExHyperliquidCatalog, "_fetch_symbol", fetch_symbol)


def opportunity(
    opportunity_type: OpportunityType = OpportunityType.FF,
    buy_market_type: MarketType = MarketType.FUTURE,
    sell_market_type: MarketType = MarketType.FUTURE,
) -> Opportunity:
    return Opportunity(
        id="opp-1",
        type=opportunity_type,
        symbol="BTCUSDT",
        buy_exchange="binance",
        buy_market_type=buy_market_type,
        sell_exchange="okx",
        sell_market_type=sell_market_type,
        open_spread_pct=0.8,
        close_spread_pct=0.35,
        fee_adjusted_open_pct=0.55,
        spread_width_pct=0.45,
        buy_bid=99,
        buy_ask=100,
        sell_bid=100.8,
        sell_ask=101,
        buy_volume_24h_usdt=10_000_000,
        sell_volume_24h_usdt=12_000_000,
        funding_rate_buy_pct=0.01,
        funding_rate_sell_pct=0.02,
        funding_next_rate_buy_pct=0.01,
        funding_next_rate_sell_pct=0.03,
        funding_next_time_buy=datetime(2026, 5, 20, 8, tzinfo=UTC),
        funding_next_time_sell=datetime(2026, 5, 20, 8, tzinfo=UTC),
        net_funding_pct=0.01,
        net_funding_next_pct=0.02,
        buy_funding_interval_hours=8,
        sell_funding_interval_hours=8,
        net_funding_hourly_pct=0.00125,
        net_funding_daily_pct=0.03,
        net_funding_next_hourly_pct=0.0025,
        net_funding_next_daily_pct=0.06,
        mark_index_diff_buy_pct=0.01,
        mark_index_diff_sell_pct=0.01,
        risk_labels=[],
        last_seen_at=datetime(2026, 5, 20, 1, tzinfo=UTC),
    )


class FakeAstroClient:
    def __init__(
        self,
        pairs: list[dict[str, Any]] | None = None,
        error: AstroClientError | None = None,
        add_errors: dict[str, AstroClientError] | None = None,
    ):
        self.pairs = pairs or []
        self.error = error
        self.add_errors = add_errors or {}
        self.added: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        self.list_calls = 0

    async def list_pairs(self) -> list[dict[str, Any]]:
        self.list_calls += 1
        if self.error is not None:
            raise self.error
        return self.pairs

    async def list_pairs_cached(self):
        raise AssertionError("Card creation must use the realtime list")

    async def add_pair(self, pair: dict[str, Any]) -> dict[str, Any]:
        route = f"{pair.get('buyEx')}->{pair.get('sellEx')}"
        if error := self.add_errors.get(route):
            raise error
        self.added.append(pair)
        return {"code": 0}

    async def update_pair(self, pair: dict[str, Any]) -> dict[str, Any]:
        self.updated.append(pair)
        return {"code": 0}


@pytest.mark.asyncio
async def test_auto_create_disabled_does_not_call_astro() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(client, Settings(astro_alert_auto_create=False))

    result = await service.handle_alert(opportunity())

    assert result.status == "disabled"
    assert result.action == "none"
    assert "未开启" in result.message
    assert result.format_message() == f"Astro: {result.message}"
    assert client.list_calls == 0


@pytest.mark.asyncio
async def test_dry_run_mode_skips_astro_writes() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=True),
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "skipped"
    assert result.action == "dry_run"
    assert "dry-run" in result.message
    assert client.list_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name",
    [
        "handle_alert",
    ],
)
async def test_global_blacklist_blocks_automatic_astro_create_paths(handler_name: str) -> None:
    async def load_risk_settings() -> RiskSettings:
        return RiskSettings(excluded_symbols=["BTCUSDT"])

    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=True,
            astro_manual_card_create=True,
            astro_dry_run_only=False,
        ),
        risk_settings_loader=load_risk_settings,
    )

    result = await getattr(service, handler_name)(opportunity())

    assert result.status == "skipped"
    assert result.action == "excluded_symbol"
    assert "BTCUSDT 已在全局黑名单" in result.message
    assert client.list_calls == 0
    assert not client.added


@pytest.mark.asyncio
async def test_global_blacklist_warns_but_does_not_block_manual_create() -> None:
    async def load_risk_settings() -> RiskSettings:
        return RiskSettings(excluded_symbols=["BTCUSDT"])

    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        risk_settings_loader=load_risk_settings,
        add_restart_delay_seconds=0,
    )

    result = await service.handle_manual_create(opportunity())

    assert result.status == "created"
    assert client.added
    assert any("BTCUSDT 已在全局黑名单" in warning for warning in result.warnings)
    assert any("仅作风险提示，未拦截创建" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_risk_settings_failure_blocks_astro_write() -> None:
    async def fail_to_load_risk_settings() -> RiskSettings:
        raise RuntimeError("database unavailable")

    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        risk_settings_loader=fail_to_load_risk_settings,
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "failed"
    assert result.action == "risk_settings"
    assert "已阻止创建" in result.message
    assert client.list_calls == 0
    assert not client.added


@pytest.mark.asyncio
async def test_manual_create_disabled_does_not_call_astro() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=False,
            astro_manual_card_create=False,
            astro_dry_run_only=False,
        ),
    )

    result = await service.handle_manual_create(opportunity())

    assert result.status == "disabled"
    assert result.action == "none"
    assert client.list_calls == 0


@pytest.mark.asyncio
async def test_manual_create_uses_manual_switch_instead_of_alert_switch() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=False,
            astro_manual_card_create=True,
            astro_dry_run_only=False,
        ),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_manual_create(opportunity())

    assert result.status == "created"
    assert result.action == "add"
    assert client.added[0]["status"] is False
    assert client.added[0]["disableOpen"] is True


@pytest.mark.asyncio
async def test_manual_create_can_override_open_enabled() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=False,
            astro_manual_card_create=True,
            astro_dry_run_only=False,
        ),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_manual_create(
        opportunity(),
        AstroCardCreateRequest(open_enabled=True),
    )

    assert result.status == "created"
    assert client.added[0]["status"] is True
    assert client.added[0]["disableOpen"] is False


@pytest.mark.asyncio
async def test_manual_create_allows_reverse_sf_with_negative_open_spread() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    reverse_sf = opportunity(
        OpportunityType.SF,
        MarketType.FUTURE,
        MarketType.SPOT,
    ).model_copy(
        update={
            "open_spread_pct": -0.8,
            "close_spread_pct": -0.35,
        }
    )

    result = await service.handle_manual_create(reverse_sf)

    assert result.status == "created"
    assert client.added[0]["type"] == "FS"
    assert client.added[0]["openPosition"] == "-0.008000"
    assert client.added[0]["closePosition"] == "-0.009000"
    assert any("Astro FS" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_unsupported_type_is_skipped() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
    )

    result = await service.handle_alert(
        opportunity(OpportunityType.SS, MarketType.SPOT, MarketType.SPOT)
    )

    assert result.status == "skipped"
    assert result.action == "unsupported"
    assert "SS" in result.message
    assert client.list_calls == 0


@pytest.mark.asyncio
async def test_invalid_open_close_position_order_is_adjusted_before_create() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(
        opportunity().model_copy(
                update={
                    "open_spread_pct": 0.88,
                    "close_spread_pct": 0.94,
                    "net_funding_next_pct": -1.6,
                }
            )
        )

    assert result.status == "created"
    assert result.action == "add"
    assert client.list_calls == 1
    assert client.added[0]["openPosition"] == "0.991239"
    assert client.added[0]["closePosition"] == "0.992230"


@pytest.mark.asyncio
async def test_missing_pair_creates_paused_disable_open_card() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "created"
    assert result.action == "add"
    assert result.pair_name == "BTC-BTC"
    assert result.pair_type == "FR"
    assert "已创建暂停卡片 BTC-BTC FR binance->okx" in result.message
    assert "同步创建 gc-binance->gc-okx（共 2 张）" in result.message
    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("binance", "okx"),
        ("gc-binance", "gc-okx"),
    ]
    assert client.added[0]["status"] is False
    assert client.added[0]["disableOpen"] is True
    assert client.added[0]["type"] == "FR"


@pytest.mark.asyncio
@pytest.mark.parametrize("card_variant, expected", [
    ("non_gc", ("binance", "okx")),
    ("gc", ("gc-binance", "gc-okx")),
])
@pytest.mark.parametrize("entrypoint", [
    "handle_alert", "handle_manual_create", "handle_preadd",
])
async def test_card_variant_applies_to_every_create_entrypoint(
    card_variant: str, expected: tuple[str, str], entrypoint: str,
) -> None:
    client = FakeAstroClient()
    card_settings = AstroCardSettings(card_variant=card_variant)
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=True,
            astro_manual_card_create=True,
            astro_dry_run_only=False,
        ),
        card_settings=card_settings,
        add_restart_delay_seconds=0,
    )

    if entrypoint == "handle_preadd":
        result = await service.handle_preadd(opportunity(), card_settings)
    else:
        result = await getattr(service, entrypoint)(opportunity())

    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [expected]


@pytest.mark.asyncio
async def test_manual_variant_overrides_global_default() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(card_variant="non_gc"),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_manual_create(
        opportunity(), AstroCardCreateRequest(card_variant="gc")
    )

    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [
        ("gc-binance", "gc-okx")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("card_variant, existing, expected", [
    ("gc", ("binance", "okx"), ("gc-binance", "gc-okx")),
    ("non_gc", ("gc-binance", "gc-okx"), ("binance", "okx")),
])
async def test_selected_variant_is_not_blocked_by_existing_sibling(
    card_variant: str, existing: tuple[str, str], expected: tuple[str, str],
) -> None:
    client = FakeAstroClient(pairs=[{
        "name": "BTC", "type": "FF", "buyEx": existing[0], "sellEx": existing[1],
    }])
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(card_variant=card_variant),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [expected]


@pytest.mark.asyncio
async def test_non_gc_selection_creates_plain_lighter_route() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(card_variant="non_gc"),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(
        opportunity().model_copy(update={"buy_exchange": "lighter"})
    )

    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [
        ("lighter", "okx")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_lighter_creation_adds_missing_gc_sibling_to_existing_plain_card(manual: bool) -> None:
    client = FakeAstroClient(pairs=[{"name": "BTC-BTC", "type": "FR", "buyEx": "lighter", "sellEx": "okx"}])
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_manual_card_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    opp = opportunity().model_copy(update={"buy_exchange": "lighter"})
    result = await (service.handle_manual_create(opp) if manual else service.handle_alert(opp))
    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [
        ("gc-lighter", "gc-okx")
    ]
    assert client.updated == []


@pytest.mark.asyncio
@pytest.mark.parametrize("card_variant, expected", [
    ("non_gc", [("lighter", "okx")]),
    ("gc", [("gc-lighter", "gc-okx")]),
    ("both", [("lighter", "okx"), ("gc-lighter", "gc-okx")]),
])
@pytest.mark.parametrize("entrypoint", [
    "handle_alert", "handle_manual_create", "handle_preadd",
])
async def test_lighter_card_variant_applies_to_every_create_entrypoint(
    card_variant: str, expected: list[tuple[str, str]], entrypoint: str,
) -> None:
    client = FakeAstroClient()
    card_settings = AstroCardSettings(card_variant=card_variant)
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=True,
            astro_manual_card_create=True,
            astro_dry_run_only=False,
        ),
        card_settings=card_settings,
        add_restart_delay_seconds=0,
    )
    opp = opportunity().model_copy(update={"buy_exchange": "lighter"})
    result = (
        await service.handle_preadd(opp, card_settings)
        if entrypoint == "handle_preadd"
        else await getattr(service, entrypoint)(opp)
    )

    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == expected


@pytest.mark.asyncio
async def test_lighter_non_gc_sibling_is_created_when_gc_card_exists() -> None:
    client = FakeAstroClient(pairs=[{
        "name": "BTC", "type": "FF", "buyEx": "gc-lighter", "sellEx": "gc-okx",
    }])
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(card_variant="non_gc"),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(
        opportunity().model_copy(update={"buy_exchange": "lighter"})
    )

    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [
        ("lighter", "okx")
    ]


@pytest.mark.asyncio
async def test_lighter_unknown_counterparty_never_calls_astro() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client, Settings(astro_manual_card_create=True, astro_dry_run_only=False)
    )
    result = await service.handle_manual_create(
        opportunity().model_copy(update={"buy_exchange": "lighter", "sell_exchange": "htx"})
    )
    assert result.action == "unsupported"
    assert client.list_calls == 0
    assert client.added == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name",
    [
        "handle_alert",
        "handle_preadd",
    ],
)
async def test_rh_lighter_remains_blocked_for_automatic_astro_create_paths(
    handler_name: str,
) -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=True,
            astro_manual_card_create=True,
            astro_dry_run_only=False,
        ),
    )
    rh_opportunity = opportunity().model_copy(
        update={"sell_exchange": "rh-lighter"}
    )

    if handler_name == "handle_preadd":
        result = await service.handle_preadd(rh_opportunity, AstroCardSettings())
    else:
        result = await getattr(service, handler_name)(rh_opportunity)

    assert result.status == "skipped"
    assert result.action == "unsupported"
    assert "人工建卡" in result.message
    assert "自动建卡" in result.message
    assert client.list_calls == 0
    assert client.added == []
    assert client.updated == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rh_buy", [False, True])
@pytest.mark.parametrize("card_variant", ["both", "non_gc"])
async def test_manual_rh_lighter_create_keeps_the_native_route_and_paused_state(
    rh_buy: bool, card_variant: str,
) -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    buy, sell = ("rh-lighter", "bitget") if rh_buy else ("bitget", "rh-lighter")
    selected = opportunity().model_copy(update={"buy_exchange": buy, "sell_exchange": sell})

    result = await service.handle_manual_create(
        selected, AstroCardCreateRequest(card_variant=card_variant, open_enabled=False)
    )

    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [(buy, sell)]
    assert client.added[0]["status"] is False
    assert client.added[0]["disableOpen"] is True
    assert client.updated == []


@pytest.mark.asyncio
async def test_manual_rh_lighter_create_does_not_rewrite_an_existing_card() -> None:
    client = FakeAstroClient(pairs=[{
        "name": "BTC-BTC", "type": "FR", "buyEx": "bitget", "sellEx": "rh-lighter",
        "status": True, "disableOpen": False,
    }])
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    selected = opportunity().model_copy(update={
        "buy_exchange": "bitget", "sell_exchange": "rh-lighter",
    })

    result = await service.handle_manual_create(selected)

    assert result.action == "existing"
    assert client.added == []
    assert client.updated == []
    assert client.pairs[0]["status"] is True


@pytest.mark.asyncio
async def test_manual_rh_lighter_gc_selection_is_rejected_before_sdk_access() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    selected = opportunity().model_copy(update={
        "buy_exchange": "bitget", "sell_exchange": "rh-lighter",
    })

    result = await service.handle_manual_create(
        selected, AstroCardCreateRequest(card_variant="gc")
    )

    assert result.action == "unsupported"
    assert "GC/非 GC" in result.message
    assert client.list_calls == 0
    assert client.added == []


@pytest.mark.asyncio
async def test_manual_rh_lighter_preserves_hyperliquid_raw_market_and_dex() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    selected = opportunity().model_copy(update={
        "symbol": "OPENAIUSDT", "buy_exchange": "hyperliquid", "buy_raw_symbol": "io:OAI",
        "sell_exchange": "rh-lighter", "sell_raw_symbol": "OPENAI",
    })

    result = await service.handle_manual_create(
        selected, AstroCardCreateRequest(card_variant="non_gc", open_enabled=False)
    )

    assert result.status == "created"
    assert client.added[0]["buyEx"] == "hl"
    assert client.added[0]["sellEx"] == "rh-lighter"
    assert client.added[0]["aHlDex"] == "io"
    assert client.added[0]["name"] == "OAI-OPENAI"
    assert client.added[0]["type"] == "FR"
    assert client.added[0]["status"] is False
    assert client.added[0]["disableOpen"] is True


@pytest.mark.asyncio
async def test_new_listing_risk_label_does_not_override_card_defaults() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(
        opportunity().model_copy(
            update={
                "symbol": "UNITREEUSDT",
                "risk_labels": ["NEW_LISTING"],
            }
        )
    )

    assert result.status == "created"
    assert "已创建暂停卡片 UNITREE-UNITREE FR binance->okx，禁开=true" in result.message
    assert client.added[0]["status"] is False
    assert client.added[0]["disableOpen"] is True


@pytest.mark.asyncio
async def test_alert_create_uses_supplied_astro_card_settings() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(
            max_trade_usdt=66,
            leverage=2,
            min_notional=12,
            max_notional=66,
            open_enabled=True,
            close_position_buffer_pct=0.2,
            unfavorable_funding_weight=1,
            close_position_floor_pct=0,
        ),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "created"
    assert client.added[0]["maxTradeUSDT"] == "66"
    assert client.added[0]["leverage"] == "2"
    assert client.added[0]["minNotional"] == "12"
    assert client.added[0]["maxNotional"] == "66"
    assert client.added[0]["status"] is True
    assert client.added[0]["disableOpen"] is False


@pytest.mark.asyncio
async def test_regular_alert_uses_configured_card_defaults() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(
            max_trade_usdt=10,
            leverage=1,
            min_notional=10,
            max_notional=10,
            open_enabled=False,
        ),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "created"
    assert client.added[0]["status"] is False
    assert client.added[0]["disableOpen"] is True
    assert client.added[0]["maxTradeUSDT"] == "10"
    assert client.added[0]["maxNotional"] == "10"


@pytest.mark.asyncio
async def test_existing_same_route_pair_is_skipped_without_update() -> None:
    client = FakeAstroClient(
        [
            {
                "id": "Ab12Cd34Ef",
                "name": "BTC",
                "type": "FF",
                "buyEx": "binance",
                "sellEx": "okx",
                "status": True,
                "disableOpen": False,
            }
        ]
    )
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity())

    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("gc-binance", "gc-okx")
    ]
    assert not client.updated
    assert result.status == "created"
    assert result.action == "add"
    assert "已存在 binance->okx" in result.message


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_dex,expected_action", [("para", "existing"), ("main", "conflict")])
async def test_existing_hl_card_must_match_dex_even_when_route_variants_allowed(
    existing_dex: str, expected_action: str
) -> None:
    existing = [
        {
            "name": "TTWO", "type": "FF", "buyEx": "binance", "sellEx": "hl",
            "bEffectiveHlDex": existing_dex,
        },
        {
            "name": "TTWO", "type": "FF", "buyEx": "gc-binance", "sellEx": "gc-hl",
            "bEffectiveHlDex": existing_dex,
        },
    ]
    client = FakeAstroClient(existing)
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    service.allow_same_name_variants = True
    pair = opportunity().model_copy(
        update={
            "symbol": "TTWOUSDT", "sell_exchange": "hyperliquid",
            "sell_raw_symbol": "para:TTWO",
        }
    )

    result = await service.handle_alert(pair)

    assert result.status == "skipped"
    assert result.action == expected_action
    assert not client.added
    assert "hl(para)" in result.message
    if expected_action == "conflict":
        assert "hl(main)" in result.message


@pytest.mark.asyncio
async def test_manual_hl_card_without_market_does_not_use_astro_default() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    pair = opportunity().model_copy(update={"sell_exchange": "hyperliquid"})

    result = await service.handle_manual_create(pair)

    assert result.status == "skipped"
    assert "HL 市场未确认" in result.message
    assert not client.added


@pytest.mark.asyncio
@pytest.mark.parametrize("buy_exchange", ["binance", "aster"])
async def test_ff_hl_card_submits_supported_para_market_on_base_and_gc_routes(buy_exchange: str) -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    pair = opportunity().model_copy(
        update={
            "symbol": "TTWOUSDT", "buy_exchange": buy_exchange, "sell_exchange": "hyperliquid",
            "sell_raw_symbol": "para:TTWO",
        }
    )

    result = await service.handle_alert(pair)

    assert result.status == "created"
    assert [(card["sellEx"], card["bHlDex"]) for card in client.added] == [
        ("hl", "para"), ("gc-hl", "para")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_symbol,coin,supported", [
    ("para:NET", "NET", False), ("io:ANTH", "ANTH", False),
    ("xyz:NET", "NET", True), ("para:CIFR", "CIFR", True),
    ("BTC", "BTC", True), ("NEW", "NEW", False),
])
@pytest.mark.parametrize("hl_buy", [False, True])
@pytest.mark.parametrize("card_variant", ["both", "non_gc", "gc"])
@pytest.mark.parametrize("entrypoint", [
    "handle_alert", "handle_manual_create", "handle_preadd",
])
async def test_hl_gc_requires_exact_market_for_every_create_entrypoint(
    raw_symbol: str, coin: str, supported: bool,
    hl_buy: bool, card_variant: str, entrypoint: str,
) -> None:
    client = FakeAstroClient()
    card_settings = AstroCardSettings(card_variant=card_variant)
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=True,
            astro_manual_card_create=True,
            astro_dry_run_only=False,
        ),
        card_settings=card_settings,
        add_restart_delay_seconds=0,
    )
    selected = opportunity().model_copy(update={
        "symbol": f"{coin}USDT",
        "buy_exchange": "hyperliquid" if hl_buy else "bitget",
        "sell_exchange": "bitget" if hl_buy else "hyperliquid",
        "buy_raw_symbol": raw_symbol if hl_buy else f"{coin}USDT",
        "sell_raw_symbol": f"{coin}USDT" if hl_buy else raw_symbol,
    })

    if entrypoint == "handle_preadd":
        result = await service.handle_preadd(selected, card_settings)
    else:
        result = await getattr(service, entrypoint)(selected)

    assert result.status == "created"
    native = ("hl", "bitget") if hl_buy else ("bitget", "hl")
    gc = ("gc-hl", "bitget") if hl_buy else ("bitget", "gc-hl")
    expected = [native]
    if supported:
        expected = [native, gc] if card_variant == "both" else [
            gc if card_variant == "gc" else native
        ]
    assert [(card["buyEx"], card["sellEx"]) for card in client.added] == expected
    for card in client.added:
        if ":" in raw_symbol:
            assert card["aHlDex" if hl_buy else "bHlDex"] == raw_symbol.split(":")[0]
        assert card["name"] == f"{coin}-{coin}"
    assert client.updated == []


@pytest.mark.asyncio
@pytest.mark.parametrize("card_variant", ["both", "non_gc", "gc"])
@pytest.mark.parametrize("aster_buy", [False, True])
@pytest.mark.parametrize("entrypoint", [
    "handle_alert", "handle_manual_create", "handle_preadd",
])
async def test_aster_card_variant_applies_to_every_create_entrypoint(
    card_variant: str, aster_buy: bool, entrypoint: str,
) -> None:
    client = FakeAstroClient()
    card_settings = AstroCardSettings(card_variant=card_variant)
    service = AstroAlertService(
        client,
        Settings(
            astro_alert_auto_create=True,
            astro_manual_card_create=True,
            astro_dry_run_only=False,
        ),
        card_settings=card_settings,
        add_restart_delay_seconds=0,
    )
    ordinary = ("aster", "gate") if aster_buy else ("gate", "aster")
    gc_route = ("gc-aster", "gc-gate") if aster_buy else ("gc-gate", "gc-aster")
    selected = opportunity().model_copy(update={
        "symbol": "ZCATUSDT",
        "buy_exchange": ordinary[0],
        "sell_exchange": ordinary[1],
        "buy_raw_symbol": "ZCATUSDT" if aster_buy else "ZCAT_USDT",
        "sell_raw_symbol": "ZCAT_USDT" if aster_buy else "ZCATUSDT",
        "risk_labels": ["FUNDING_AGAINST_MARK_INDEX_DEVIATION"],
    })

    if entrypoint == "handle_preadd":
        result = await service.handle_preadd(selected, card_settings)
    else:
        result = await getattr(service, entrypoint)(selected)

    expected = [ordinary, gc_route] if card_variant == "both" else [
        ordinary if card_variant == "non_gc" else gc_route
    ]
    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == expected
    assert all(pair["name"] == "ZCAT-ZCAT" and pair["type"] == "FR" for pair in client.added)
    assert client.updated == []


@pytest.mark.asyncio
@pytest.mark.parametrize("card_variant", ["non_gc", "gc"])
@pytest.mark.parametrize("aster_buy", [False, True])
async def test_existing_aster_sibling_only_backfills_selected_route(
    card_variant: str, aster_buy: bool,
) -> None:
    ordinary = ("aster", "gate") if aster_buy else ("gate", "aster")
    gc_route = ("gc-aster", "gc-gate") if aster_buy else ("gc-gate", "gc-aster")
    existing, expected = (ordinary, gc_route) if card_variant == "gc" else (gc_route, ordinary)
    client = FakeAstroClient(pairs=[{
        "name": "BTC", "type": "FF", "buyEx": existing[0], "sellEx": existing[1],
    }])
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(card_variant=card_variant),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity().model_copy(update={
        "buy_exchange": ordinary[0], "sell_exchange": ordinary[1],
    }))

    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [expected]
    assert client.updated == []


@pytest.mark.asyncio
@pytest.mark.parametrize("aster_buy", [False, True])
async def test_old_mixed_aster_card_does_not_block_new_gc_aster(aster_buy: bool) -> None:
    old = ("aster", "gc-gate") if aster_buy else ("gc-gate", "aster")
    expected = ("gc-aster", "gc-gate") if aster_buy else ("gc-gate", "gc-aster")
    client = FakeAstroClient(pairs=[{
        "name": "BTC", "type": "FF", "buyEx": old[0], "sellEx": old[1],
    }])
    service = AstroAlertService(
        client, Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(card_variant="gc"), add_restart_delay_seconds=0,
    )
    result = await service.handle_alert(opportunity().model_copy(update={
        "buy_exchange": "aster" if aster_buy else "gate",
        "sell_exchange": "gate" if aster_buy else "aster",
    }))
    assert result.status == "created"
    assert [(pair["buyEx"], pair["sellEx"]) for pair in client.added] == [expected]
    assert client.updated == []


@pytest.mark.asyncio
async def test_existing_base_and_gc_routes_are_both_skipped_when_variants_allowed() -> None:
    client = FakeAstroClient(
        [
            {"name": "BTC-BTC", "type": "FR", "buyEx": "binance", "sellEx": "okx"},
            {"name": "BTC-BTC", "type": "FR", "buyEx": "gc-binance", "sellEx": "gc-okx"},
        ]
    )
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
    )
    service.allow_same_name_variants = True

    result = await service.handle_alert(opportunity())

    assert not client.added
    assert result.status == "skipped"
    assert result.action == "existing"
    assert "binance->okx、gc-binance->gc-okx" in result.message


@pytest.mark.asyncio
async def test_existing_gc_route_only_backfills_base_route() -> None:
    client = FakeAstroClient(
        [
            {"name": "BTC", "type": "FF", "buyEx": "gc-binance", "sellEx": "gc-okx"},
        ]
    )
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity())

    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("binance", "okx")
    ]
    assert result.status == "created"
    assert "已存在 gc-binance->gc-okx" in result.message


@pytest.mark.asyncio
async def test_bitget_route_creates_plain_and_other_leg_gc_versions() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    bitget_opportunity = opportunity().model_copy(update={"buy_exchange": "bitget"})

    result = await service.handle_alert(bitget_opportunity)

    assert result.status == "created"
    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("bitget", "okx"),
        ("bitget", "gc-okx"),
    ]


@pytest.mark.asyncio
async def test_reverse_bitget_route_only_adds_gc_to_other_leg() -> None:
    client = FakeAstroClient()
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    bitget_opportunity = opportunity().model_copy(update={"sell_exchange": "bitget"})

    result = await service.handle_alert(bitget_opportunity)

    assert result.status == "created"
    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("binance", "bitget"),
        ("gc-binance", "bitget"),
    ]


@pytest.mark.asyncio
async def test_partial_gc_create_failure_is_reported_after_base_success() -> None:
    client = FakeAstroClient(
        add_errors={
            "gc-binance->gc-okx": AstroClientError("Astro HTTP 503: restarting", 503),
        }
    )
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "failed"
    assert result.action == "add_partial"
    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("binance", "okx")
    ]
    assert "已创建 binance->okx" in result.message
    assert "gc-binance->gc-okx 结果未知，请在 Astro 核实" in result.message


@pytest.mark.asyncio
async def test_existing_same_name_different_type_is_not_overwritten() -> None:
    client = FakeAstroClient(
        [
            {
                "name": "BTC",
                "type": "SF",
                "buyEx": "binance",
                "sellEx": "okx",
            }
        ]
    )
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(futures_card_type="FF"),
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "skipped"
    assert result.action == "conflict"
    assert "同名 BTC" in result.message
    assert not client.added
    assert not client.updated


@pytest.mark.asyncio
async def test_manual_create_warns_for_same_name_conflict_and_adds_new_route() -> None:
    client = FakeAstroClient(
        [
            {
                "name": "BTC",
                "type": "SF",
                "buyEx": "gate",
                "sellEx": "bybit",
            }
        ]
    )
    service = AstroAlertService(
        client,
        Settings(astro_manual_card_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
        card_settings=AstroCardSettings(futures_card_type="FF"),
    )

    result = await service.handle_manual_create(opportunity())

    assert result.status == "created"
    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("binance", "okx"),
        ("gc-binance", "gc-okx"),
    ]
    assert any("Astro 已存在同名 BTC" in warning for warning in result.warnings)
    assert any("仅作风险提示，未拦截创建" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_existing_same_name_different_type_can_be_created_when_variants_allowed() -> None:
    client = FakeAstroClient(
        [
            {
                "name": "BTC",
                "type": "SF",
                "buyEx": "binance",
                "sellEx": "okx",
            }
        ]
    )
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
        card_settings=AstroCardSettings(futures_card_type="FF"),
    )
    service.allow_same_name_variants = True

    result = await service.handle_alert(opportunity())

    assert result.status == "created"
    assert result.action == "add"
    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("binance", "okx"),
        ("gc-binance", "gc-okx"),
    ]


@pytest.mark.asyncio
async def test_existing_same_name_same_type_different_route_is_blocked_by_default() -> None:
    client = FakeAstroClient(
        [
            {
                "name": "BTC",
                "type": "FF",
                "buyEx": "gate",
                "sellEx": "bybit",
            }
        ]
    )
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "skipped"
    assert result.action == "conflict"
    assert not client.added


@pytest.mark.asyncio
async def test_existing_same_name_same_type_different_route_can_be_created_when_variants_allowed() -> None:
    client = FakeAstroClient(
        [
            {
                "name": "BTC",
                "type": "FF",
                "buyEx": "gate",
                "sellEx": "bybit",
            }
        ]
    )
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
        add_restart_delay_seconds=0,
    )
    service.allow_same_name_variants = True

    result = await service.handle_alert(opportunity())

    assert result.status == "created"
    assert result.action == "add"
    assert [(item["buyEx"], item["sellEx"]) for item in client.added] == [
        ("binance", "okx"),
        ("gc-binance", "gc-okx"),
    ]


@pytest.mark.asyncio
async def test_sdk_failure_returns_failed_result_without_raising() -> None:
    client = FakeAstroClient(error=AstroClientError("Astro HTTP 429: rate limit", 429))
    service = AstroAlertService(
        client,
        Settings(astro_alert_auto_create=True, astro_dry_run_only=False),
    )

    result = await service.handle_alert(opportunity())

    assert result.status == "failed"
    assert result.action == "list"
    assert "Astro HTTP 429" in result.message
    assert not client.added
    assert not client.updated


def coexistence_service(cards):
    return AstroAlertService(
        FakeAstroClient(cards),
        Settings(astro_alert_auto_create=True, astro_manual_card_create=True, astro_dry_run_only=False),
        card_settings=AstroCardSettings(card_variant="non_gc", open_enabled=True),
        add_restart_delay_seconds=0,
    )


def legacy_ff(**updates):
    return {"name": "BTC", "type": "FF", "buyEx": "binance", "sellEx": "okx",
            "status": False, "disableOpen": True, "aExPosition": "0.00", "bExPosition": 0, **updates}


@pytest.mark.parametrize("entry", ["alert", "big_spread_alert", "preadd"])
@pytest.mark.asyncio
async def test_automatic_paths_skip_occupied_ff_route(entry):
    service = coexistence_service([legacy_ff(status=True, disableOpen=False)])
    if entry == "preadd":
        result = await service.handle_preadd(opportunity(), service.card_settings)
    else:
        result = await getattr(service, f"handle_{entry}")(opportunity())
    assert (result.status, result.action) == ("skipped", "existing")
    assert "BTC" in result.message and "FF" in result.message
    if entry == "big_spread_alert":
        assert result.message.startswith("已有卡片 BTC（FF），当前开仓：开")
    assert service.client.added == service.client.updated == []


@pytest.mark.parametrize("changed", [
    {"status": True}, {"status": 0}, {"disableOpen": False}, {"disableOpen": 1},
    {"aExPosition": "0.000001"}, {"bExPosition": -1}, {"aExPosition": None},
    {"bExPosition": " "}, {"aExPosition": "NaN"}, {"bExPosition": False}, {},
])
@pytest.mark.asyncio
async def test_any_unverified_legacy_card_blocks_confirmed_manual_create(changed):
    suspect = legacy_ff(**changed)
    if not changed:
        del suspect["bExPosition"]
    service = coexistence_service([legacy_ff(), suspect])
    result = await service.handle_manual_create(opportunity(), AstroCardCreateRequest(confirm_paused_ff_override=True))
    assert (result.status, result.action) == ("skipped", "conflict")
    assert "BTC（FF）" in result.message and "binance->okx" in result.message
    assert service.client.added == service.client.updated == []


@pytest.mark.asyncio
async def test_verified_legacy_card_requires_confirmation_and_forces_paused_submission():
    old = legacy_ff()
    service = coexistence_service([old])
    pending = await service.handle_manual_create(opportunity())
    assert (pending.status, pending.action) == ("skipped", "confirm_paused_ff_override")
    assert "BTC（FF）" in pending.message and "binance->okx" in pending.message
    assert not service.client.added
    result = await service.handle_manual_create(
        opportunity(), AstroCardCreateRequest(open_enabled=True, confirm_paused_ff_override=True),
    )
    assert result.status == "created" and any("删除旧卡" in msg and "双倍敞口" in msg for msg in result.warnings)
    [new] = service.client.added
    assert (new["name"], new["type"]) == ("BTC-BTC", "FR")
    assert new["status"] is False and new["disableOpen"] is True
    [attempt] = await service.attempts.list_attempts()
    assert attempt["open_enabled"] is False
    assert old == legacy_ff() and not service.client.updated


@pytest.mark.asyncio
@pytest.mark.parametrize("first_type,second_type", [("FF", "FR"), ("FR", "FF")])
@pytest.mark.parametrize("state", ["pending", "unknown"])
async def test_switching_type_keeps_unresolved_barrier_until_exact_card_visible(first_type, second_type, state):
    from app.services.astro_card_attempts import route_key

    ff = legacy_ff()
    fr = dict(ff, name="BTC-BTC", type="FR")
    first, second = (ff, fr) if first_type == "FF" else (fr, ff)
    service = coexistence_service([second])
    key = route_key(first)
    await service.attempts.mark_pending(first, "alert", False)
    await service.attempts.mark(key, state, "上次提交未决")
    for preference in (first_type, second_type):
        settings = service.card_settings.model_copy(update={"futures_card_type": preference})
        result = await service.handle_alert(opportunity(), card_settings_override=settings)
        assert (result.status, result.action) == ("skipped", "uncertain")
        assert (await service.attempts.get(key))["state"] == state
    service.client.pairs.append(first)
    result = await service.handle_alert(opportunity(), card_settings_override=settings)
    assert result.action == "existing"
    assert (await service.attempts.get(key))["state"] == "reconciled"
    assert not service.client.added


def test_ff_fr_and_spot_future_names_share_pair_lock():
    service = coexistence_service([])
    assert service.pair_lock("BTC") is service.pair_lock(" btc-btc ")
    assert service.pair_lock("BTC") is not service.pair_lock("BTC-ETH")


@pytest.mark.asyncio
@pytest.mark.parametrize("planned_type", ["FR", "FF"])
@pytest.mark.parametrize("state", ["pending", "unknown"])
async def test_alias_ff_fr_share_locks_occupancy_and_exact_attempt_barrier(planned_type, state, monkeypatch):
    from app.services.astro_card_attempts import route_key

    opp = opportunity().model_copy(update={
        "symbol": "EDGEUSDT", "buy_raw_symbol": "EDGEXUSDT", "sell_raw_symbol": "EDGEX-USDT-SWAP",
    })
    ff = legacy_ff(name="EDGE", status=True, disableOpen=False)
    fr = dict(ff, name="EDGEX-EDGEX", type="FR")
    old, planned = (ff, fr) if planned_type == "FR" else (fr, ff)
    service = coexistence_service([old])
    request = AstroCardCreateRequest(futures_card_type=planned_type, confirm_paused_ff_override=True)
    locks = [service.pair_lock(name) for name in ("EDGE", "EDGEX-EDGEX")]
    list_pairs = service.client.list_pairs

    async def list_while_locked():
        assert all(lock.locked() for lock in locks)
        return await list_pairs()

    monkeypatch.setattr(service.client, "list_pairs", list_while_locked)
    result = await service.handle_manual_create(opp, request)
    assert (result.status, result.action) == ("skipped", "conflict")
    assert not any(lock.locked() for lock in locks)

    # Only the other SDK identity is visible during the retry.
    service.client.pairs = [planned]
    key = route_key(old)
    await service.attempts.mark_pending(old, "alert", False)
    if state == "unknown":
        await service.attempts.mark(key, state, "timeout")
    result = await service.handle_manual_create(opp, request)
    assert (result.status, result.action) == ("skipped", "uncertain")
    assert (await service.attempts.get(key))["state"] == state
    service.client.pairs.append(old)
    assert (await service.handle_manual_create(opp, request)).action == "existing"
    assert (await service.attempts.get(key))["state"] == "reconciled"
    assert service.client.added == service.client.updated == []


@pytest.mark.asyncio
async def test_single_name_fr_is_existing_even_with_confirmed_override():
    service = coexistence_service([legacy_ff(type="FR")])
    result = await service.handle_manual_create(opportunity(), AstroCardCreateRequest(confirm_paused_ff_override=True))
    assert (result.status, result.action) == ("skipped", "existing")
    assert service.client.added == service.client.updated == []


@pytest.mark.asyncio
async def test_alias_route_preserves_hl_dex_and_does_not_merge_custom_assets():
    old = legacy_ff(name="EDGE", buyEx="hl", aHlDex="abc", status=True, disableOpen=False)
    service = coexistence_service([old])
    opp = opportunity().model_copy(update={
        "symbol": "EDGEUSDT", "buy_exchange": "hyperliquid", "buy_dex": "xyz",
        "buy_raw_symbol": "xyz:EDGEX", "sell_raw_symbol": "EDGEUSDT",
    })
    result = await service.handle_manual_create(opp)
    assert (result.status, result.action) == ("skipped", "conflict")
    assert "hl(abc)" in result.message and "hl(xyz)" in result.message
    assert not service.client.added

    custom = opp.model_copy(update={"comparison_kind": "custom_cross_asset"})
    assert (await service.handle_manual_create(custom)).status == "created"
    [card] = service.client.added
    assert (card["type"], card["name"], card["aHlDex"]) == ("FR", "EDGEX-EDGE", "xyz")


@pytest.mark.asyncio
@pytest.mark.parametrize("big", [False, True])
async def test_alert_submit_honors_preflight_card_settings(big):
    service = coexistence_service([])
    snapshot = AstroCardSettings(futures_card_type="FF", open_enabled=True, card_variant="gc", leverage=3)
    handler = service.handle_big_spread_alert if big else service.handle_alert
    result = await handler(opportunity(), card_settings_override=snapshot)
    assert result.status == "created"
    [card] = service.client.added
    assert (card["name"], card["type"], card["leverage"], card["buyEx"]) == ("BTC", "FF", "3", "gc-binance")
    assert card["status"] is (not big) and card["disableOpen"] is big
    assert snapshot.open_enabled is True

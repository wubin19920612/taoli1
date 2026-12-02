from datetime import UTC, datetime

import pytest
from test_market_identity_validation import binding, market

from app.core.config import Settings
from app.models.settings import AstroCardSettings
from app.services.astro_alerts import AstroAlertService
from app.services.market_identity import MarketIdentityRegistry
from app.services.market_validation_review import MarketValidationService
from app.services.snapshot_store import SnapshotStore
from app.services.spread_engine import build_directional_opportunity


class Client:
    def __init__(self):
        self.added = []

    async def list_pairs(self):
        return []

    async def add_pair(self, pair):
        self.added.append(pair)


@pytest.mark.parametrize("name,left,right,expected", [
    ("BTC-BTC", "BTC", "BTC", "same_asset"),
    ("SOL", "SOL", "SOL", "same_asset"),
    ("XAU-CL", "XAU", "CL", "custom_cross_asset"),
])
def test_audit_fr_uses_matched_market_symbols(name, left, right, expected):
    store = SnapshotStore()
    store.set_all_markets([
        market(exchange, base + "USDT").model_copy(update={"symbol": base + "USDT", "base": base})
        for exchange, base in [("bitget", left), ("bybit", right)]
    ])
    review = MarketValidationService(None, store)
    card = {"name": name, "type": "FR", "buyEx": "bitget", "sellEx": "bybit"}
    valid, invalid = review.audit_cards([card, dict(card, name="BTC-")])
    assert valid["errors"] == []
    assert valid["validation"].comparison_kind == expected
    assert invalid["errors"] == ["卡片标的无法解析"]
    assert invalid["markets"] == [] and invalid["validation"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["manual", "alert", "preadd"])
async def test_all_astro_entries_block_confirmed_wrong_asset_even_in_shadow(entry):
    now = datetime.now(UTC)
    a = market().model_copy(update={"timestamp": now})
    b = market("hyperliquid", "io:PRL", 1.94, "io").model_copy(update={"timestamp": now})
    store = SnapshotStore()
    store.set_all_markets([a, b])
    validation = MarketValidationService(None, store)
    validation.registry = MarketIdentityRegistry([binding(a), binding(b, "pearl")], mode="shadow")
    client = Client()
    service = AstroAlertService(
        client,
        Settings(
            astro_manual_card_create=True, astro_alert_auto_create=True, astro_dry_run_only=False
        ),
    )
    service.market_validation = validation
    opportunity = build_directional_opportunity(a, b, mode="FF")
    if entry == "manual":
        result = await service.handle_manual_create(opportunity)
    elif entry == "alert":
        result = await service.handle_alert(opportunity)
    elif entry == "preadd":
        result = await service.handle_preadd(opportunity, AstroCardSettings())
    assert result.status == "skipped" and result.action == "market_validation"
    assert not client.added

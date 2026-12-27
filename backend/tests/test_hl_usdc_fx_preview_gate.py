"""工作线 A 专项回归测试：HL USDC FX 单飞刷新、预览门禁防绕过、研判台回填与 HIP-3 抵押品解析。"""
from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api import routes_astro
from app.core.config import Settings
from app.core.security import require_dashboard_password
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.models.market import MarketSnapshot, MarketType
from app.models.market_identity import (
    IdentityEvidence,
    MarketBinding,
    MarketKey,
    PairCapabilities,
    PairValidationResult,
    ValidationIssue,
)
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import RiskSettings
from app.services.astro_alerts import AstroAlertService
from app.services.event_intel_context import EventIntelContextReader
from app.services.market_identity import MarketIdentityRegistry
from app.services.market_validation_review import (
    FX_RETRY_BACKOFF_SECONDS,
    FX_TTL_SECONDS,
    MarketValidationService,
)
from app.services.pair_validation import format_manual_card_blockers, validate_pair
from app.services.semi_param_recommender import recommend_astro_params
from app.services.semi_signal_engine import RollingSpreadBaseline
from app.services.snapshot_store import SnapshotStore
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


def _mk_snapshot(
    exchange: str,
    symbol: str = "SOFTBANKUSDT",
    *,
    raw_symbol: str | None = None,
    dex: str | None = None,
    bid: float = 100.0,
    ask: float = 100.1,
    original_quote_currency: str | None = None,
    quote_kind: str = "book",
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime.now(UTC)
    base = symbol.removesuffix("USDT")
    return MarketSnapshot(
        symbol=symbol,
        base=base,
        quote="USDT",
        exchange=exchange,
        market_type=MarketType.FUTURE,
        raw_symbol=raw_symbol or (f"{dex}:{base}" if dex else f"{base}-USDT-SWAP"),
        dex=dex,
        bid=bid,
        ask=ask,
        bid_size=1000.0,
        ask_size=1000.0,
        mark_price=(bid + ask) / 2,
        index_price=(bid + ask) / 2,
        volume_24h_usdt=2_000_000.0,
        timestamp=ts,
        upstream_timestamp=ts,
        book_timestamp=ts if quote_kind == "book" else None,
        quote_time_source="upstream",
        quote_kind=quote_kind,
        original_quote_currency=original_quote_currency,
    )


def _mk_verified_binding(row: MarketSnapshot, asset_id: str, now: datetime) -> MarketBinding:
    return MarketBinding(
        market=MarketKey.from_snapshot(row),
        asset_id=asset_id,
        display_name=asset_id.upper(),
        identity_status="verified",
        unit_status="verified",
        quote_currency=row.original_quote_currency or "USDT",
        verified_at=now,
        valid_until=now + timedelta(days=30),
        evidence=[
            IdentityEvidence(
                source_type="official_announcement",
                url="https://example.invalid/spec",
                summary="Offline test fixture",
                fetched_at=now,
            )
        ],
    )


class _BookAdapter:
    def __init__(self, name: str, price_map: dict[str, tuple[float, float]]):
        self.name = name
        self.price_map = price_map
        self.calls = 0

    async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
        self.calls += 1
        bid, ask = self.price_map[raw_symbol]
        return OrderBookSnapshot(
            exchange=self.name,
            symbol=symbol,
            market_type=market_type,
            raw_symbol=raw_symbol,
            bids=[OrderBookLevel(price=bid, size=10_000.0)],
            asks=[OrderBookLevel(price=ask, size=10_000.0)],
            timestamp=datetime.now(UTC),
        )


@pytest.mark.asyncio
async def test_expired_fx_triggers_single_on_demand_refresh_and_clears_fx_task():
    now = datetime.now(UTC)
    # Huice v2.3 m03: 真 USDC 定价盘口 (binance *USDC) 走单飞 FX 折算；HL/Lighter 永续标价锚定 USD 恒守 1.0
    bn_usdc = _mk_snapshot("binance", raw_symbol="SOFTBANKUSDC", bid=100.0, ask=100.1, original_quote_currency="USDC", now=now)
    okx = _mk_snapshot("okx", raw_symbol="SOFTBANK-USDT-SWAP", bid=100.4, ask=100.5, original_quote_currency="USDT", now=now)
    store = SnapshotStore()
    store.set_all_markets([bn_usdc, okx])
    adapters = [
        _BookAdapter("binance", {"SOFTBANKUSDC": (100.0, 100.1)}),
        _BookAdapter("okx", {"SOFTBANK-USDT-SWAP": (100.4, 100.5)}),
    ]
    service = MarketValidationService(None, store, adapters)
    service.registry = MarketIdentityRegistry(
        [_mk_verified_binding(bn_usdc, "softbank", now), _mk_verified_binding(okx, "softbank", now)],
        mode="shadow",
    )
    # Expired FX cache triggers on-demand refresh in _review()
    service.fx = (0.99, 0.991, now - timedelta(seconds=60), now - timedelta(seconds=1))
    refresh_calls = 0

    async def fake_refresh():
        nonlocal refresh_calls
        refresh_calls += 1
        t = datetime.now(UTC)
        service.fx = (1.0002, 1.0004, t, t + timedelta(seconds=FX_TTL_SECONDS))

    service._refresh_fx = fake_refresh  # type: ignore[method-assign]
    try:
        result, buy, _sell = await service.review(bn_usdc, okx, RiskSettings())
        assert refresh_calls == 1
        assert "QUOTE_CONVERSION_UNVERIFIED" not in result.reason_codes
        assert result.capabilities.manual_card is True
        assert buy.quote_conversion_bid == pytest.approx(1.0002)
        assert buy.bid == pytest.approx(100.0 * 1.0002)
        assert service.fx_task is None
        assert FX_TTL_SECONDS == 60
        assert FX_RETRY_BACKOFF_SECONDS == 5

        # 验证 HL/Lighter 永续不乘 USDC/USDT FX，消除 +8~10bp 假溢价
        hl_perp = _mk_snapshot("hyperliquid", raw_symbol="xyz:SOFTBANK", dex="xyz", bid=100.0, ask=100.1, original_quote_currency="USDC", now=now)
        annotated_hl = service._apply_fx(hl_perp, now)
        assert annotated_hl.bid == pytest.approx(100.0)
        assert annotated_hl.ask == pytest.approx(100.1)
        assert annotated_hl.quote_conversion_rate == pytest.approx(1.0)
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_five_concurrent_reviews_coalesce_into_single_fx_refresh():
    now = datetime.now(UTC)
    pairs = []
    bn_prices = {}
    okx_prices = {}
    bindings = []
    all_rows = []
    for i in range(5):
        sym = f"COIN{i}USDT"
        raw_bn = f"COIN{i}USDC"
        raw_okx = f"COIN{i}-USDT-SWAP"
        bn = _mk_snapshot("binance", symbol=sym, raw_symbol=raw_bn, bid=100.0 + i, ask=100.1 + i, original_quote_currency="USDC", now=now)
        okx = _mk_snapshot("okx", symbol=sym, raw_symbol=raw_okx, bid=100.3 + i, ask=100.4 + i, original_quote_currency="USDT", now=now)
        pairs.append((bn, okx))
        all_rows.extend([bn, okx])
        bn_prices[raw_bn] = (100.0 + i, 100.1 + i)
        okx_prices[raw_okx] = (100.3 + i, 100.4 + i)
        bindings.append(_mk_verified_binding(bn, f"coin{i}", now))
        bindings.append(_mk_verified_binding(okx, f"coin{i}", now))

    store = SnapshotStore()
    store.set_all_markets(all_rows)
    service = MarketValidationService(
        None, store, [_BookAdapter("binance", bn_prices), _BookAdapter("okx", okx_prices)]
    )
    service.registry = MarketIdentityRegistry(bindings, mode="shadow")
    service.fx = None

    refresh_calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_refresh():
        nonlocal refresh_calls
        refresh_calls += 1
        started.set()
        await release.wait()
        t = datetime.now(UTC)
        service.fx = (0.9998, 1.0001, t, t + timedelta(seconds=FX_TTL_SECONDS))

    service._refresh_fx = slow_refresh  # type: ignore[method-assign]
    try:
        tasks = [
            asyncio.create_task(service.review(bn, okx, RiskSettings(), priority=True))
            for bn, okx in pairs
        ]
        await started.wait()
        await asyncio.sleep(0.02)
        release.set()
        results = await asyncio.gather(*tasks)
        assert refresh_calls == 1
        assert all(res.capabilities.manual_card for res, _, _ in results)
        assert service.fx_task is None
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_passes_two_refreshes_fx_consistently_across_rounds(monkeypatch):
    now = datetime.now(UTC)
    # Huge spread (>= 10%) forces passes=2
    bn = _mk_snapshot("binance", raw_symbol="SOFTBANKUSDC", bid=100.0, ask=100.1, original_quote_currency="USDC", now=now)
    okx = _mk_snapshot("okx", raw_symbol="SOFTBANK-USDT-SWAP", bid=120.0, ask=120.1, original_quote_currency="USDT", now=now)
    store = SnapshotStore()
    store.set_all_markets([bn, okx])
    adapters = [
        _BookAdapter("binance", {"SOFTBANKUSDC": (100.0, 100.1)}),
        _BookAdapter("okx", {"SOFTBANK-USDT-SWAP": (120.0, 120.1)}),
    ]
    service = MarketValidationService(None, store, adapters)
    service.registry = MarketIdentityRegistry(
        [_mk_verified_binding(bn, "softbank", now), _mk_verified_binding(okx, "softbank", now)],
        mode="shadow",
    )
    # Pass 0 sees valid FX with 14s remaining (>= 12s, so no refresh before pass 0)
    service.fx = (0.9990, 0.9995, now, now + timedelta(seconds=14))

    refresh_calls = 0

    async def fake_refresh():
        nonlocal refresh_calls
        refresh_calls += 1
        t = datetime.now(UTC)
        service.fx = (1.0020, 1.0025, t, t + timedelta(seconds=FX_TTL_SECONDS))

    service._refresh_fx = fake_refresh  # type: ignore[method-assign]

    async def fast_sleep(_delay):
        # Simulate FX aging to <10s remaining between pass 0 and pass 1
        t = datetime.now(UTC)
        service.fx = (0.9990, 0.9995, t - timedelta(seconds=55), t + timedelta(seconds=5))

    monkeypatch.setattr("app.services.market_validation_review.asyncio.sleep", fast_sleep)
    try:
        result, buy, sell = await service.review(bn, okx, RiskSettings())
        assert refresh_calls == 1
        assert all(adapter.calls == 2 for adapter in adapters)
        assert result.anomaly_status == "passed"
        assert result.capabilities.manual_card is True
        # Final leg, book cache, and review cache must all share pass-1 FX (1.0020, 1.0025)
        assert buy.quote_conversion_bid == pytest.approx(1.0020)
        assert buy.quote_conversion_ask == pytest.approx(1.0025)
        assert buy.bid == pytest.approx(100.0 * 1.0020)
        assert buy.ask == pytest.approx(100.1 * 1.0025)
        cached_book = service.books[MarketKey.from_snapshot(buy).key]
        assert cached_book[3] == pytest.approx(1.0020)
        assert cached_book[4] == pytest.approx(1.0025)
        revalidated = service.validate(buy, sell, RiskSettings())
        assert revalidated.anomaly_status == "passed"
        assert revalidated.capabilities.manual_card is True
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_far_future_fx_retry_at_performs_zero_network_calls():
    now = datetime.now(UTC)
    bn = _mk_snapshot("binance", raw_symbol="SOFTBANKUSDC", bid=100.0, ask=100.1, original_quote_currency="USDC", now=now)
    okx = _mk_snapshot("okx", raw_symbol="SOFTBANK-USDT-SWAP", bid=100.4, ask=100.5, original_quote_currency="USDT", now=now)
    store = SnapshotStore()
    store.set_all_markets([bn, okx])
    service = MarketValidationService(None, store, [])
    service.fx = None
    service.fx_retry_at = now + timedelta(days=1)
    mock_refresh = AsyncMock()
    service._refresh_fx = mock_refresh  # type: ignore[method-assign]
    try:
        service.schedule_fx_refresh_if_needed([bn, okx], min_remaining_seconds=20.0)
        result, _, _ = await service.review(bn, okx, RiskSettings())
        assert mock_refresh.await_count == 0
        assert service.fx_task is None
        assert "QUOTE_CONVERSION_UNVERIFIED" in result.reason_codes
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_refresh_fx_sets_short_backoff_and_propagates_cancellation(monkeypatch):
    service = MarketValidationService(None, SnapshotStore(), [])

    class _BoomClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            raise RuntimeError("transient transport failure")

    monkeypatch.setattr("app.services.market_validation_review.httpx.AsyncClient", _BoomClient)
    before = datetime.now(UTC)
    await service._refresh_fx()
    delta = (service.fx_retry_at - before).total_seconds()
    assert 3.0 <= delta <= FX_RETRY_BACKOFF_SECONDS + 2.0

    class _CancelClient(_BoomClient):
        async def get(self, *args, **kwargs):
            raise asyncio.CancelledError()

    monkeypatch.setattr("app.services.market_validation_review.httpx.AsyncClient", _CancelClient)
    with pytest.raises(asyncio.CancelledError):
        await service._refresh_fx()


def test_format_manual_card_blockers_and_preview_fallback_gate():
    now = datetime.now(UTC)
    # 1) Shadow mode filters unverified noise and surfaces QUOTE_CONVERSION_UNVERIFIED
    shadow_val = PairValidationResult(
        identity_relation="unresolved",
        blockers=[
            ValidationIssue(code="ASSET_IDENTITY_UNVERIFIED", message="资产身份待核验或证据已过期", leg="buy"),
            ValidationIssue(code="UNIT_UNVERIFIED", message="价格与合约单位待核验", leg="buy"),
            ValidationIssue(code="QUOTE_CONVERSION_UNVERIFIED", message="USDC 到 USDT 缺少有效换算", leg="buy"),
        ],
        capabilities=PairCapabilities(manual_card=False),
        validated_at=now,
        expires_at=now + timedelta(seconds=15),
    )
    msg = format_manual_card_blockers(shadow_val, mode="shadow")
    assert "QUOTE_CONVERSION_UNVERIFIED" in msg
    assert "ASSET_IDENTITY_UNVERIFIED" not in msg

    # 2) Expired without blockers
    expired_val = PairValidationResult(
        identity_relation="same",
        blockers=[],
        capabilities=PairCapabilities(manual_card=True),
        validated_at=now - timedelta(seconds=30),
        expires_at=now - timedelta(seconds=1),
    )
    assert "市场核验已过期" in format_manual_card_blockers(expired_val, mode="shadow")

    # 3) preview_paused_draft matched_opp is None fallback must NOT bypass conflict gate
    hl = _mk_snapshot("hyperliquid", symbol="PRLUSDT", raw_symbol="io:PRL", dex="io", bid=100.0, ask=100.1, original_quote_currency="USDT", now=now)
    okx = _mk_snapshot("okx", symbol="PRLUSDT", raw_symbol="PRL-USDT-SWAP", bid=101.0, ask=101.1, original_quote_currency="USDT", now=now)
    store = SnapshotStore()
    store.set_all_markets([hl, okx])
    store.set_opportunities([])  # Force matched_opp is None fallback!

    mv = MarketValidationService(None, store, [])
    mv.registry = MarketIdentityRegistry(
        [_mk_verified_binding(hl, "asset_a", now), _mk_verified_binding(okx, "asset_b", now)],
        mode="shadow",
    )

    class _FakeAstro:
        async def list_pairs(self):
            return []

    token = "b" * 64
    valid_totp = base64.b32encode(b"12345678901234567890").decode()
    app = FastAPI()
    app.state.settings = Settings(
        environment="test",
        dashboard_password="pw",
        dashboard_totp_secret=valid_totp,
        dashboard_api_token=token,
        astro_dry_run_only=False,
        astro_manual_card_create=True,
    )
    app.state.snapshot_store = store
    app.state.astro_client = _FakeAstro()
    # Attach ONLY on astro_alert_service.market_validation to verify fallback resolution too
    alert_svc = AstroAlertService(_FakeAstro(), app.state.settings)  # type: ignore[arg-type]
    alert_svc.market_validation = mv
    app.state.astro_alert_service = alert_svc
    app.include_router(routes_astro.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])

    client = TestClient(app)
    resp = client.post(
        "/api/astro/drafts/preview",
        headers={"x-api-token": token},
        json={
            "symbol": "PRLUSDT",
            "pair_type": "FR",
            "pair_name": "PRL-PRL",
            "buy_exchange": "hyperliquid",
            "sell_exchange": "okx",
            "buy_raw_symbol": "io:PRL",
            "sell_raw_symbol": "PRL-USDT-SWAP",
            "buy_hl_dex": "io",
            "card_variant": "non_gc",
            "open_spread_pct": 1.0,
            "close_spread_pct": 0.1,
            "max_trade_usdt": 50,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 1,
        },
    )
    assert resp.status_code == 422
    assert "DIFFERENT_UNDERLYING_ASSET" in str(resp.json()["detail"])

    # 3b) matched_opp is not None 且无实时 market_validation 时，过期 validation 亦必须 422 拦截并透出过期原因
    sb_hl = _mk_snapshot("hyperliquid", symbol="SOFTBANKUSDT", raw_symbol="xyz:SOFTBANK", dex="xyz", bid=100.0, ask=100.1, original_quote_currency="USDC", now=now)
    sb_okx = _mk_snapshot("okx", symbol="SOFTBANKUSDT", raw_symbol="SOFTBANK-USDT-SWAP", bid=101.1, ask=101.2, original_quote_currency="USDT", now=now)
    base_sb_opp = build_directional_opportunity(sb_hl, sb_okx, mode="FF", validate_identity=False)
    app_exp = FastAPI()
    app_exp.state.settings = app.state.settings
    store_exp = SnapshotStore()
    expired_opp = base_sb_opp.model_copy(
        update={"validation": expired_val, "identity_enforced": True}
    )
    store_exp.set_opportunities([expired_opp])
    app_exp.state.snapshot_store = store_exp
    app_exp.state.astro_client = _FakeAstro()
    app_exp.include_router(routes_astro.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])
    resp_exp = TestClient(app_exp).post(
        "/api/astro/drafts/preview",
        headers={"x-api-token": token},
        json={
            "symbol": "SOFTBANKUSDT",
            "pair_type": "FR",
            "pair_name": "SOFTBANK-SOFTBANK",
            "buy_exchange": "hyperliquid",
            "sell_exchange": "okx",
            "buy_raw_symbol": "xyz:SOFTBANK",
            "sell_raw_symbol": "SOFTBANK-USDT-SWAP",
            "buy_hl_dex": "xyz",
            "card_variant": "non_gc",
            "open_spread_pct": 1.0,
            "close_spread_pct": 0.1,
            "max_trade_usdt": 50,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 1,
        },
    )
    assert resp_exp.status_code == 422
    assert "市场核验已过期" in str(resp_exp.json()["detail"])

    # 4) recommend_astro_params surfaces real blocker reason & blocks expired validation
    opp = base_sb_opp.model_copy(update={"validation": shadow_val, "identity_enforced": True})
    rec = recommend_astro_params(opp, validation_mode="shadow")
    assert rec.can_create_paused is False
    assert any("QUOTE_CONVERSION_UNVERIFIED" in w for w in rec.warnings)

    opp_expired = opp.model_copy(update={"validation": expired_val})
    rec_exp = recommend_astro_params(opp_expired, validation_mode="shadow")
    assert rec_exp.can_create_paused is False
    assert any("市场核验已过期" in w for w in rec_exp.warnings)


@pytest.mark.asyncio
async def test_triage_dossier_backfills_validation_for_fallback_opportunity(tmp_path):
    now = datetime.now(UTC)
    hl = _mk_snapshot("hyperliquid", symbol="PRLUSDT", raw_symbol="io:PRL", dex="io", bid=100.0, ask=100.1, original_quote_currency="USDT", now=now)
    okx = _mk_snapshot("okx", symbol="PRLUSDT", raw_symbol="PRL-USDT-SWAP", bid=101.2, ask=101.3, original_quote_currency="USDT", now=now)
    store = SnapshotStore()
    store.set_all_markets([hl, okx])
    store.set_opportunities([])  # Force fallback reconstruction in _resolve_live_opportunity

    mv = MarketValidationService(None, store, [])
    mv.registry = MarketIdentityRegistry(
        [_mk_verified_binding(hl, "asset_a", now), _mk_verified_binding(okx, "asset_b", now)],
        mode="shadow",
    )

    app_state = SimpleNamespace(
        snapshot_store=store,
        market_validation=mv,
        settings=Settings(environment="test"),
        settings_repo=None,
        market_collector=None,
        fake_opportunity_scorer=None,
        astro_alert_service=None,
        astro_client=None,
        order_book_validator=None,
        history_repo=None,
    )
    service = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(str(tmp_path / "missing_intel.json")),
    )
    spec = DossierRouteSpec(
        symbol="PRLUSDT",
        pair_type="FF",
        buy_exchange="hyperliquid",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
        buy_raw_symbol="io:PRL",
        sell_raw_symbol="PRL-USDT-SWAP",
        buy_hl_dex="io",
    )
    dossier = await service.build_dossier(app_state, spec)
    rec = dossier["astro_context"]["recommended_params"]
    assert rec is not None
    assert rec["can_create_paused"] is False
    assert any("DIFFERENT_UNDERLYING_ASSET" in w for w in rec["warnings"])


@pytest.mark.asyncio
async def test_hyperliquid_lazy_loads_spot_meta_for_unknown_hip3_collateral():
    calls = []

    async def fake_post(_url, payload):
        calls.append(payload)
        req_type = payload.get("type")
        if req_type == "perpDexs":
            return [{"name": "flx"}, {"name": "hyna"}]
        if req_type == "metaAndAssetCtxs" and "dex" not in payload:
            return [{"collateralToken": 0, "universe": [{"name": "BTC"}]}, [{"midPx": "90000"}]]
        if req_type == "predictedFundings":
            return []
        if req_type == "metaAndAssetCtxs" and payload.get("dex") == "flx":
            return [{"collateralToken": 360, "universe": [{"name": "flx:TSLA"}]}, [{"midPx": "350"}]]
        if req_type == "metaAndAssetCtxs" and payload.get("dex") == "hyna":
            return [{"collateralToken": 235, "universe": [{"name": "hyna:NVDA"}]}, [{"midPx": "140"}]]
        if req_type == "spotMeta":
            return {
                "tokens": [
                    {"index": 0, "name": "USDC"},
                    {"index": 360, "name": "USDH"},
                    {"index": 235, "name": "USDE"},
                ],
                "universe": [],
            }
        raise AssertionError(f"unexpected request: {payload}")

    adapter = HyperliquidAdapter(client=object())
    adapter.post_json = fake_post  # type: ignore[method-assign]

    rows = await adapter.fetch_future_tickers()
    by_raw = {row.raw_symbol: row for row in rows}
    assert by_raw["BTC"].original_quote_currency == "USDC"
    assert by_raw["flx:TSLA"].original_quote_currency == "USDH"
    assert by_raw["hyna:NVDA"].original_quote_currency == "USDE"
    assert sum(1 for c in calls if c.get("type") == "spotMeta") == 1

    # Second round uses cached collateral map with zero extra spotMeta calls
    await adapter.fetch_future_tickers()
    assert sum(1 for c in calls if c.get("type") == "spotMeta") == 1

    # Non-USDC collateral (USDH) remains Fail-Closed with clear currency name
    now = datetime.now(UTC)
    usdh_leg = by_raw["flx:TSLA"].model_copy(update={"quote_kind": "book", "estimated_fields": [], "timestamp": now, "upstream_timestamp": now, "book_timestamp": now})
    okx_leg = _mk_snapshot("okx", symbol="TSLAUSDT", raw_symbol="TSLA-USDT-SWAP", bid=350.0, ask=350.1, original_quote_currency="USDT", now=now)
    val = validate_pair(usdh_leg, okx_leg, now=now)
    assert "QUOTE_CONVERSION_UNVERIFIED" in val.reason_codes
    assert "USDH 到 USDT 缺少有效换算" in format_manual_card_blockers(val, mode="shadow")


@pytest.mark.asyncio
async def test_redteam_p1_p2_regressions(monkeypatch, tmp_path):
    now = datetime.now(UTC)

    # 1) preview_paused_draft: symbol="PRL" 归一化命中冲突门禁 & 缺腿 Fail-Closed
    hl = _mk_snapshot("hyperliquid", symbol="PRLUSDT", raw_symbol="io:PRL", dex="io", bid=100.0, ask=100.1, original_quote_currency="USDT", now=now)
    okx = _mk_snapshot("okx", symbol="PRLUSDT", raw_symbol="PRL-USDT-SWAP", bid=101.0, ask=101.1, original_quote_currency="USDT", now=now)
    store = SnapshotStore()
    store.set_all_markets([hl, okx])
    store.set_opportunities([])
    mv = MarketValidationService(None, store, [])
    mv.registry = MarketIdentityRegistry(
        [_mk_verified_binding(hl, "asset_a", now), _mk_verified_binding(okx, "asset_b", now)],
        mode="shadow",
    )

    class _FakeAstro:
        async def list_pairs(self):
            return []

    token = "c" * 64
    valid_totp = base64.b32encode(b"12345678901234567890").decode()
    app = FastAPI()
    app.state.settings = Settings(
        environment="test",
        dashboard_password="pw",
        dashboard_totp_secret=valid_totp,
        dashboard_api_token=token,
        astro_dry_run_only=False,
        astro_manual_card_create=True,
    )
    app.state.snapshot_store = store
    app.state.astro_client = _FakeAstro()
    app.state.market_validation = mv
    app.include_router(routes_astro.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])
    client = TestClient(app)

    # 未带 USDT 后缀的 symbol="PRL" 仍须被归一化并拦下冲突
    resp_unnorm = client.post(
        "/api/astro/drafts/preview",
        headers={"x-api-token": token},
        json={
            "symbol": "PRL",
            "pair_type": "FR",
            "pair_name": "PRL-PRL",
            "buy_exchange": "hyperliquid",
            "sell_exchange": "okx",
            "buy_raw_symbol": "io:PRL",
            "sell_raw_symbol": "PRL-USDT-SWAP",
            "buy_hl_dex": "io",
            "card_variant": "non_gc",
            "open_spread_pct": 1.0,
            "close_spread_pct": 0.1,
            "max_trade_usdt": 50,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 1,
        },
    )
    assert resp_unnorm.status_code == 422
    assert "DIFFERENT_UNDERLYING_ASSET" in str(resp_unnorm.json()["detail"])

    # 快照缺失目标交易腿时必须 Fail-Closed 拦截（禁止绕过 manual_card 门禁返回 200）
    resp_missing = client.post(
        "/api/astro/drafts/preview",
        headers={"x-api-token": token},
        json={
            "symbol": "MISSINGUSDT",
            "pair_type": "FR",
            "pair_name": "MISSING-MISSING",
            "buy_exchange": "hyperliquid",
            "sell_exchange": "okx",
            "buy_raw_symbol": "io:MISSING",
            "sell_raw_symbol": "MISSING-USDT-SWAP",
            "buy_hl_dex": "io",
            "card_variant": "non_gc",
            "open_spread_pct": 1.0,
            "close_spread_pct": 0.1,
            "max_trade_usdt": 50,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 1,
        },
    )
    assert resp_missing.status_code == 422
    assert "缺少对应交易腿" in str(resp_missing.json()["detail"])

    # 2) passes=2 期间若 collector 在 sleep(1) 窗口并发刷新了 self.fx，真 USDC 定价合约次轮须重同步新 FX 且零额外外网调用
    sb_bn = _mk_snapshot("binance", symbol="SOFTBANKUSDT", raw_symbol="SOFTBANKUSDC", bid=100.0, ask=100.1, original_quote_currency="USDC", now=now)
    sb_okx = _mk_snapshot("okx", symbol="SOFTBANKUSDT", raw_symbol="SOFTBANK-USDT-SWAP", bid=120.0, ask=120.1, original_quote_currency="USDT", now=now)
    store2 = SnapshotStore()
    store2.set_all_markets([sb_bn, sb_okx])
    adapters2 = [
        _BookAdapter("binance", {"SOFTBANKUSDC": (100.0, 100.1)}),
        _BookAdapter("okx", {"SOFTBANK-USDT-SWAP": (120.0, 120.1)}),
    ]
    svc2 = MarketValidationService(None, store2, adapters2)
    svc2.registry = MarketIdentityRegistry(
        [_mk_verified_binding(sb_bn, "softbank", now), _mk_verified_binding(sb_okx, "softbank", now)],
        mode="shadow",
    )
    svc2.fx = (0.9990, 0.9995, now, now + timedelta(seconds=16))
    extra_refresh = AsyncMock()
    svc2._refresh_fx = extra_refresh  # type: ignore[method-assign]

    async def bg_collector_updates_fx(_delay):
        t = datetime.now(UTC)
        svc2.fx = (1.0015, 1.0018, t, t + timedelta(seconds=FX_TTL_SECONDS))

    monkeypatch.setattr("app.services.market_validation_review.asyncio.sleep", bg_collector_updates_fx)
    try:
        res2, buy2, sell2 = await svc2.review(sb_bn, sb_okx, RiskSettings())
        assert extra_refresh.await_count == 0
        assert res2.anomaly_status == "passed"
        assert buy2.quote_conversion_bid == pytest.approx(1.0015)
        assert buy2.bid == pytest.approx(100.0 * 1.0015)
        assert svc2.validate(buy2, sell2, RiskSettings()).anomaly_status == "passed"
    finally:
        await svc2.aclose()

    # 3) triage_dossier 对已过期的 live opp.validation 执行纯内存刷新，不再误锁建卡按钮
    ok_hl = _mk_snapshot("hyperliquid", symbol="ETHUSDT", raw_symbol="main:ETH", dex="main", bid=2000.0, ask=2000.5, original_quote_currency="USDT", now=now)
    ok_okx = _mk_snapshot("okx", symbol="ETHUSDT", raw_symbol="ETH-USDT-SWAP", bid=2030.0, ask=2030.5, original_quote_currency="USDT", now=now)
    stale_val = PairValidationResult(
        identity_relation="same",
        blockers=[],
        capabilities=PairCapabilities(manual_card=True, same_asset_opportunity=True, strategy_alert=True),
        validated_at=now - timedelta(seconds=30),
        expires_at=now - timedelta(seconds=5),
    )
    live_opp = build_directional_opportunity(ok_hl, ok_okx, mode="FF", validate_identity=False).model_copy(
        update={"validation": stale_val, "identity_enforced": True}
    )
    store3 = SnapshotStore()
    store3.set_all_markets([ok_hl, ok_okx])
    store3.set_opportunities([live_opp])
    mv3 = MarketValidationService(None, store3, [])
    mv3.registry = MarketIdentityRegistry(
        [_mk_verified_binding(ok_hl, "eth", now), _mk_verified_binding(ok_okx, "eth", now)],
        mode="shadow",
    )
    app_state3 = SimpleNamespace(
        snapshot_store=store3,
        market_validation=mv3,
        settings=Settings(environment="test"),
        settings_repo=None,
        market_collector=None,
        fake_opportunity_scorer=None,
        astro_alert_service=None,
        astro_client=None,
        order_book_validator=None,
        history_repo=None,
    )
    dossier_svc = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(str(tmp_path / "missing_intel2.json")),
    )
    spec3 = DossierRouteSpec(
        symbol="ETHUSDT",
        pair_type="FF",
        buy_exchange="hyperliquid",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
        buy_raw_symbol="main:ETH",
        sell_raw_symbol="ETH-USDT-SWAP",
        buy_hl_dex="main",
    )
    dossier3 = await dossier_svc.build_dossier(app_state3, spec3)
    rec3 = dossier3["astro_context"]["recommended_params"]
    assert rec3 is not None
    assert rec3["can_create_paused"] is True
    assert not any("市场核验已过期" in w for w in rec3["warnings"])

    # 4) Hyperliquid spotMeta 返回 {"tokens": null} 不抛 TypeError
    adapter_null = HyperliquidAdapter(client=object())

    async def fake_post_null(_url, payload):
        req_type = payload.get("type")
        if req_type == "perpDexs":
            return [{"name": "flx"}]
        if req_type == "metaAndAssetCtxs" and "dex" not in payload:
            return [{"collateralToken": 0, "universe": []}, []]
        if req_type == "predictedFundings":
            return []
        if req_type == "metaAndAssetCtxs" and payload.get("dex") == "flx":
            return [{"collateralToken": 360, "universe": [{"name": "flx:TSLA"}]}, [{"midPx": "350"}]]
        if req_type == "spotMeta":
            return {"tokens": None, "universe": []}
        raise AssertionError(f"unexpected: {payload}")

    adapter_null.post_json = fake_post_null  # type: ignore[method-assign]
    rows_null = await adapter_null.fetch_future_tickers()
    assert len(rows_null) == 1
    assert rows_null[0].original_quote_currency == "HL_TOKEN_360"


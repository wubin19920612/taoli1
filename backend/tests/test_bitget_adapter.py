from datetime import UTC, datetime, timedelta

import pytest

from app.db.database import connect_database
from app.db.market_identity_repository import (
    MarketIdentityRepository,
    initialize_market_identity_schema,
)
from app.exchanges.bitget import BitgetAdapter, rtoken_spot_symbols
from app.models.market import MarketSnapshot, MarketType
from app.models.market_identity import IdentityEvidence, MarketBinding, MarketKey
from app.models.settings import RiskSettings
from app.services.market_validation_review import MarketValidationService
from app.services.spread_engine import build_all_opportunities


def test_rtoken_spot_symbols_only_accept_verified_bitget_stock_products() -> None:
    products = [
        {"symbol": "RAAPLUSDT", "baseCoin": "rAAPL", "areaSymbol": "yes"},
        {"symbol": "RDIAUSDT", "baseCoin": "rDIA", "areaSymbol": "yes"},
        {"symbol": "RWAUSDT", "baseCoin": "RWA", "areaSymbol": "no"},
        {"symbol": "RANDOMUSDT", "baseCoin": "RANDOM", "areaSymbol": "yes"},
        {"symbol": "RAAPLUSDT", "baseCoin": "rAAPL", "areaSymbol": "no"},
        {"symbol": "RBTCUSDC", "baseCoin": "rBTC", "areaSymbol": "yes"},
    ]

    assert rtoken_spot_symbols(products) == {"RAAPLUSDT", "RDIAUSDT"}


@pytest.mark.asyncio
async def test_bitget_spot_parser_skips_verified_rtoken_stock_symbols() -> None:
    adapter = BitgetAdapter()
    try:
        rows = adapter._parse(
            [
                {
                    "symbol": "RAAPLUSDT",
                    "bidPr": "311.18",
                    "askPr": "311.29",
                    "usdtVolume": "1000000",
                },
                {
                    "symbol": "RDIAUSDT",
                    "bidPr": "497.55",
                    "askPr": "497.62",
                    "usdtVolume": "573376734",
                },
                {
                    "symbol": "RWAUSDT",
                    "bidPr": "1.18",
                    "askPr": "1.19",
                    "usdtVolume": "1000000",
                },
                {
                    "symbol": "DIAUSDT",
                    "bidPr": "0.2429",
                    "askPr": "0.2430",
                    "usdtVolume": "2584539",
                },
            ],
            MarketType.SPOT,
            rtoken_symbols={"RAAPLUSDT", "RDIAUSDT"},
        )
    finally:
        # This unit test only exercises parsing, so close the adapter's real client.
        await adapter.client.aclose()

    assert [row.raw_symbol for row in rows] == ["RWAUSDT", "DIAUSDT"]
    assert [row.symbol for row in rows] == ["RWAUSDT", "DIAUSDT"]
    assert all(row.asset_kind is None for row in rows)
    assert all(row.symbol_alias_original_symbol is None for row in rows)


@pytest.mark.asyncio
async def test_bitget_future_parser_does_not_remap_r_prefixed_symbols() -> None:
    adapter = BitgetAdapter()
    try:
        rows = adapter._parse(
            [{"symbol": "RAAPLUSDT", "bidPr": "311.18", "askPr": "311.29"}],
            MarketType.FUTURE,
            rtoken_symbols={"RAAPLUSDT"},
        )
    finally:
        await adapter.client.aclose()

    assert rows[0].symbol == "RAAPLUSDT"
    assert rows[0].raw_symbol == "RAAPLUSDT"


@pytest.mark.asyncio
async def test_bitget_rtoken_spot_no_longer_blinds_verified_same_ticker_crypto(tmp_path) -> None:
    """回归：Bitget 现货 RDIAUSDT（道琼斯 ETF）不得污染同名加密币 DIAUSDT，
    即使仅 Gate 合约单腿 verified 且其余加密腿仍为 pending，也必须正常生成跨所价差机会。"""
    now = datetime.now(UTC)
    adapter = BitgetAdapter()
    try:
        bitget_spots = adapter._parse(
            [
                {
                    "symbol": "RDIAUSDT",
                    "bidPr": "497.55",
                    "askPr": "497.62",
                    "usdtVolume": "573376734",
                }
            ],
            MarketType.SPOT,
            rtoken_symbols={"RDIAUSDT"},
        )
    finally:
        await adapter.client.aclose()

    assert bitget_spots == []

    def fut(exchange: str, raw_symbol: str, bid: float, ask: float) -> MarketSnapshot:
        return MarketSnapshot(
            symbol="DIAUSDT",
            base="DIA",
            quote="USDT",
            exchange=exchange,
            market_type=MarketType.FUTURE,
            bid=bid,
            ask=ask,
            volume_24h_usdt=2_000_000.0,
            timestamp=now,
            upstream_timestamp=now,
            raw_symbol=raw_symbol,
        )

    gate_fut = fut("gate", "DIA_USDT", 0.2440, 0.2442)
    bn_fut = fut("binance", "DIAUSDT", 0.2400, 0.2402)
    bybit_fut = fut("bybit", "DIAUSDT", 0.2520, 0.2522)

    db = await connect_database(str(tmp_path / "radar.db"))
    try:
        await initialize_market_identity_schema(db)
        repo = MarketIdentityRepository(db)
        await repo.import_catalog(
            [
                MarketBinding(
                    market=MarketKey(exchange="gate", market_type="future", raw_symbol="DIA_USDT"),
                    asset_id="crypto.contract.8dfe72577d4a52e84b180e4f",
                    display_name="DIA",
                    asset_kind="crypto",
                    identity_status="verified",
                    unit_status="verified",
                    verified_at=now,
                    valid_until=now + timedelta(days=7),
                    evidence=[
                        IdentityEvidence(
                            source_type="official_metadata",
                            url="https://api.gateio.ws/api/v4/spot/currencies",
                            summary="Gate 官方资产 DIA",
                            response_hash="abc123",
                            fetched_at=now,
                        )
                    ],
                )
            ]
        )
        # 模拟历史库中残留的 RDIAUSDT equity pending 记录，确认不会污染实时 prepare()
        await repo.discover(
            [
                MarketSnapshot(
                    symbol="DIAUSDT",
                    base="DIA",
                    quote="USDT",
                    exchange="bitget",
                    market_type=MarketType.SPOT,
                    bid=497.55,
                    ask=497.62,
                    timestamp=now,
                    raw_symbol="RDIAUSDT",
                    asset_kind="equity",
                )
            ]
        )
        service = MarketValidationService(repo, None)
        await service.initialize()
        prepared = await service.prepare([*bitget_spots, gate_fut, bn_fut, bybit_fut], RiskSettings())
    finally:
        await db.close()

    assert "DIAUSDT" not in service.collision_symbols
    assert all(not row.identity_collision for row in prepared)
    opps = build_all_opportunities(prepared, now=now)
    ff_routes = {(opp.buy_exchange, opp.sell_exchange) for opp in opps if opp.type == "FF"}
    assert ("binance", "gate") in ff_routes
    assert ("binance", "bybit") in ff_routes
    assert ("gate", "bybit") in ff_routes


@pytest.mark.asyncio
async def test_bitget_spot_fetch_fails_closed_when_cold_rtoken_metadata_unavailable(monkeypatch) -> None:
    """首次拉取 R-Token 符号表失败或为空且行情非空时必须 fail-closed，避免 rARE/rLC 等美股涌入错配。"""
    adapter = BitgetAdapter()

    async def fake_get_json_error(self, url: str):
        if "spot/public/symbols" in url:
            raise RuntimeError("symbols timeout")
        return {
            "data": [
                {"symbol": "RAREUSDT", "bidPr": "100.0", "askPr": "100.1", "usdtVolume": "5000000"},
                {"symbol": "DIAUSDT", "bidPr": "0.24", "askPr": "0.25", "usdtVolume": "2000000"},
            ]
        }

    monkeypatch.setattr(BitgetAdapter, "get_json", fake_get_json_error)
    try:
        with pytest.raises(RuntimeError, match="R-token symbol metadata unavailable"):
            await adapter.fetch_spot_tickers()
        assert adapter._rtoken_symbols_refreshed_at is None
    finally:
        await adapter.client.aclose()


@pytest.mark.asyncio
async def test_bitget_spot_empty_symbols_response_retains_warm_rtoken_cache_without_locking(monkeypatch) -> None:
    """热缓存已有 3,000+ R-Token 后，上游瞬时返回空 symbols 不得覆写为 27 个回退集，也不得锁死 300s。"""
    adapter = BitgetAdapter(rtoken_symbol_refresh_seconds=0.0)
    symbols_responses = iter(
        [
            {"data": [{"symbol": " RDIAUSDT ", "baseCoin": "rDIA", "areaSymbol": " yes "}]},
            {"data": []},
            {"data": [{"symbol": "RDIAUSDT", "baseCoin": "rDIA", "areaSymbol": "yes"}, {"symbol": "RENSUSDT", "baseCoin": "rENS", "areaSymbol": "yes"}]},
        ]
    )

    async def fake_get_json(self, url: str):
        if "spot/public/symbols" in url:
            return next(symbols_responses)
        return {
            "data": [
                {"symbol": " rdiausdt ", "bidPr": "497.55", "askPr": "497.62", "usdtVolume": "1000000"},
                {"symbol": "USDT", "bidPr": "1.0", "askPr": "1.0", "usdtVolume": "1000000"},
                {"symbol": " diausdt ", "bidPr": "0.2429", "askPr": "0.2430", "usdtVolume": "2584539"},
            ]
        }

    monkeypatch.setattr(BitgetAdapter, "get_json", fake_get_json)
    try:
        rows1 = await adapter.fetch_spot_tickers()
        assert [row.symbol for row in rows1] == ["DIAUSDT"]
        assert adapter._rtoken_spot_symbols == {"RDIAUSDT"}
        first_refreshed_at = adapter._rtoken_symbols_refreshed_at
        assert first_refreshed_at is not None

        # 第 2 次 symbols 返回空列表：必须保留已缓存的 {"RDIAUSDT"}，继续过滤 RDIAUSDT 且不覆写刷新时间戳
        adapter._rtoken_symbol_refresh_seconds = 300.0
        adapter._rtoken_symbols_refreshed_at = first_refreshed_at - 301.0
        stale_ts = adapter._rtoken_symbols_refreshed_at
        rows2 = await adapter.fetch_spot_tickers()
        assert [row.symbol for row in rows2] == ["DIAUSDT"]
        assert adapter._rtoken_spot_symbols == {"RDIAUSDT"}
        assert adapter._rtoken_symbols_refreshed_at == stale_ts

        # 第 3 次因未锁死 300s，立刻重试并拿到最新符号表
        rows3 = await adapter.fetch_spot_tickers()
        assert [row.symbol for row in rows3] == ["DIAUSDT"]
        assert adapter._rtoken_spot_symbols == {"RDIAUSDT", "RENSUSDT"}
    finally:
        await adapter.client.aclose()

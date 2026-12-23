from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.exchanges.aster import AsterAdapter
from app.exchanges.base import ExchangeAdapter, ExchangeRequestError
from app.exchanges.binance import BinanceAdapter
from app.exchanges.bitget import BitgetAdapter
from app.exchanges.bybit import BybitAdapter
from app.exchanges.gate import GateAdapter
from app.exchanges.htx import HTXAdapter
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.exchanges.okx import OKXAdapter, okx_ticker_volume_24h_usdt
from app.models.alert import AlertRule
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import RiskSettings
from app.services.alert_engine import AlertEngine
from app.services.risk_labels import apply_risk_labels
from app.services.spread_engine import build_opportunities


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload

    async def aclose(self):
        return None


def test_okx_future_ticker_converts_base_volume_to_quote_volume() -> None:
    volume = okx_ticker_volume_24h_usdt(
        {
            "last": "208.11",
            "volCcy24h": "10631.506",
        },
        MarketType.FUTURE,
    )

    assert volume == pytest.approx(2_212_522.71366)


def test_okx_ticker_prefers_explicit_quote_volume() -> None:
    volume = okx_ticker_volume_24h_usdt(
        {
            "last": "208.11",
            "volCcy24h": "10631.506",
            "volCcyQuote24h": "2257828.35308",
        },
        MarketType.FUTURE,
    )

    assert volume == pytest.approx(2_257_828.35308)


def test_okx_spot_ticker_keeps_quote_currency_volume() -> None:
    volume = okx_ticker_volume_24h_usdt(
        {
            "last": "208.11",
            "volCcy24h": "10631.506",
        },
        MarketType.SPOT,
    )

    assert volume == pytest.approx(10_631.506)


class FakeClient:
    def __init__(self):
        self.urls: list[str] = []

    async def get(self, url: str):
        self.urls.append(url)
        if "market/tickers?instType=SWAP" in url:
            return FakeResponse(
                {
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "bidPx": "100",
                            "askPx": "101",
                            "bidSz": "1",
                            "askSz": "1",
                            "volCcy24h": "1000000",
                        }
                    ]
                }
            )
        if "funding-rate?instId=ANY" in url:
            return FakeResponse(
                {
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "fundingRate": "0.0001",
                            "nextFundingRate": "0.0002",
                            "fundingTime": "1779192000000",
                            "nextFundingTime": "1779206400000",
                        }
                    ]
                }
            )
        raise AssertionError(f"unexpected url: {url}")


class FundingIntervalClient:
    def __init__(self, responses: dict[str, object]):
        self.responses = responses
        self.urls: list[str] = []

    async def get(self, url: str):
        self.urls.append(url)
        for fragment, payload in self.responses.items():
            if fragment in url:
                return FakeResponse(payload)
        raise AssertionError(f"unexpected url: {url}")


class FailingFragmentClient(FundingIntervalClient):
    def __init__(self, responses: dict[str, object], failing_fragment: str):
        super().__init__(responses)
        self.failing_fragment = failing_fragment

    async def get(self, url: str):
        if self.failing_fragment in url:
            self.urls.append(url)
            raise httpx.TimeoutException("funding interval timeout")
        return await super().get(url)


class FailingFundingClient(FakeClient):
    async def get(self, url: str):
        self.urls.append(url)
        if "funding-rate?instId=ANY" in url:
            raise httpx.TimeoutException("funding timeout")
        if "market/tickers?instType=SWAP" in url:
            return FakeResponse(
                {
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "bidPx": "100",
                            "askPx": "101",
                            "bidSz": "1",
                            "askSz": "1",
                            "volCcy24h": "1000000",
                        }
                    ]
                }
            )
        raise AssertionError(f"unexpected url: {url}")


class ClosingResponse:
    def __init__(self, payload=None, exc: Exception | None = None):
        self.payload = payload
        self.exc = exc
        self.closed = False

    def raise_for_status(self):
        if self.exc is not None:
            raise self.exc

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    async def aclose(self):
        self.closed = True


class ClosingClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    async def get(self, url: str):
        self.calls += 1
        return self.responses.pop(0)

    async def post(self, url: str, json: dict):
        self.calls += 1
        return self.responses.pop(0)


class AlwaysFailingClient:
    def __init__(self, exc: Exception):
        self.exc = exc
        self.urls: list[str] = []

    async def get(self, url: str):
        self.urls.append(url)
        raise self.exc


class FakePostClient:
    def __init__(self, payloads: dict[object, object]):
        self.payloads = payloads
        self.posts: list[tuple[str, dict]] = []

    async def post(self, url: str, json: dict):
        self.posts.append((url, json))
        key = (json["type"], json.get("dex"))
        if key in self.payloads:
            return FakeResponse(self.payloads[key])
        response_type = json["type"]
        if response_type in self.payloads:
            return FakeResponse(self.payloads[response_type])
        raise AssertionError(f"unexpected body: {json}")


class ConcurrencyPostClient:
    def __init__(self, payloads: dict[object, object]):
        self.payloads = payloads
        self.current = 0
        self.max_seen = 0

    async def post(self, url: str, json: dict):
        import asyncio

        self.current += 1
        self.max_seen = max(self.max_seen, self.current)
        try:
            await asyncio.sleep(0.01)
            key = (json["type"], json.get("dex"))
            if key in self.payloads:
                return FakeResponse(self.payloads[key])
            response_type = json["type"]
            if response_type in self.payloads:
                return FakeResponse(self.payloads[response_type])
            raise AssertionError(f"unexpected body: {json}")
        finally:
            self.current -= 1


@pytest.mark.asyncio
async def test_okx_fetches_all_funding_rates_in_one_request() -> None:
    client = FakeClient()
    adapter = OKXAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert rows[0].symbol == "BTCUSDT"
    assert rows[0].volume_24h_usdt == pytest.approx(100_500_000)
    assert rows[0].funding_rate_pct == 0.01
    assert rows[0].funding_next_rate_pct == 0.02
    assert rows[0].funding_interval_hours == 4
    assert any("funding-rate?instId=ANY" in url for url in client.urls)
    assert not any("funding-rate?instType=SWAP" in url for url in client.urls)
    assert not any("funding-rate?instId=BTC-USDT-SWAP" in url for url in client.urls)


@pytest.mark.asyncio
async def test_binance_spot_uses_market_data_only_endpoint() -> None:
    client = FundingIntervalClient(
        {
            "ticker/bookTicker": [
                {
                    "symbol": "BTCUSDT",
                    "bidPrice": "100",
                    "askPrice": "101",
                    "bidQty": "1",
                    "askQty": "1",
                }
            ]
        }
    )
    adapter = BinanceAdapter(client=client)

    rows = await adapter.fetch_spot_tickers()

    assert rows[0].symbol == "BTCUSDT"
    assert client.urls == ["https://data-api.binance.vision/api/v3/ticker/bookTicker"]


@pytest.mark.asyncio
async def test_binance_uses_funding_info_interval_over_default() -> None:
    client = FundingIntervalClient(
        {
            "ticker/bookTicker": [
                {
                    "symbol": "LPTUSDT",
                    "bidPrice": "10",
                    "askPrice": "10.1",
                    "bidQty": "1",
                    "askQty": "1",
                }
            ],
            "premiumIndex": [
                {
                    "symbol": "LPTUSDT",
                    "lastFundingRate": "0.0001",
                    "nextFundingTime": "1779206400000",
                    "markPrice": "10",
                    "indexPrice": "10",
                }
            ],
            "fundingInfo": [
                {
                    "symbol": "LPTUSDT",
                    "fundingIntervalHours": 4,
                }
            ],
        }
    )
    adapter = BinanceAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert rows[0].funding_interval_hours == 4
    assert any("fundingInfo" in url for url in client.urls)


@pytest.mark.asyncio
async def test_binance_anthropic_contract_quantity_is_base_asset() -> None:
    client = FundingIntervalClient(
        {
            "ticker/bookTicker": [
                {
                    "symbol": "ANTHROPICUSDT",
                    "bidPrice": "2158.1",
                    "askPrice": "2158.2",
                    "bidQty": "0.1",
                    "askQty": "0.2",
                }
            ],
            "premiumIndex": [
                {
                    "symbol": "ANTHROPICUSDT",
                    "lastFundingRate": "0.0001",
                }
            ],
            "fundingInfo": [],
            "exchangeInfo": {
                "symbols": [
                    {
                        "symbol": "ANTHROPICUSDT",
                        "contractType": "TRADIFI_PERPETUAL",
                        "status": "TRADING",
                        "baseAsset": "ANTHROPIC",
                    }
                ]
            },
        }
    )

    [row] = await BinanceAdapter(client=client).fetch_future_tickers()

    assert row.contract_size_multiplier == 1
    assert any("exchangeInfo" in url for url in client.urls)


@pytest.mark.asyncio
async def test_okx_anthropic_contract_multiplier_uses_ct_val_and_ct_mult() -> None:
    client = FundingIntervalClient(
        {
            "market/tickers?instType=SWAP": {
                "data": [
                    {
                        "instId": "ANTHROPIC-USDT-SWAP",
                        "bidPx": "210.1",
                        "askPx": "210.2",
                    }
                ]
            },
            "funding-rate?instId=ANY": {"data": []},
            "public/instruments?instType=SWAP": {
                "data": [
                    {
                        "instId": "ANTHROPIC-USDT-SWAP",
                        "ctVal": "1",
                        "ctMult": "1",
                    }
                ]
            },
        }
    )

    [row] = await OKXAdapter(client=client).fetch_future_tickers()

    assert row.contract_size_multiplier == 1
    assert any("public/instruments" in url for url in client.urls)


@pytest.mark.asyncio
async def test_aster_spot_uses_api_base_url() -> None:
    client = FundingIntervalClient(
        {
            "ticker/bookTicker": [
                {
                    "symbol": "SBETUSDT",
                    "bidPrice": "1",
                    "askPrice": "1.01",
                    "bidQty": "1",
                    "askQty": "1",
                }
            ],
        }
    )
    adapter = AsterAdapter(client=client)

    rows = await adapter.fetch_spot_tickers()

    assert rows[0].symbol == "SBETUSDT"
    assert client.urls == ["https://sapi.asterdex.com/api/v1/ticker/bookTicker"]


@pytest.mark.asyncio
async def test_aster_uses_funding_info_interval_over_default() -> None:
    client = FundingIntervalClient(
        {
            "ticker/bookTicker": [
                {
                    "symbol": "SBETUSDT",
                    "bidPrice": "1",
                    "askPrice": "1.01",
                    "bidQty": "1",
                    "askQty": "1",
                }
            ],
            "fundingInfo": [
                {
                    "symbol": "SBETUSDT",
                    "fundingIntervalHours": 4,
                }
            ],
            "premiumIndex": [],
            "ticker/24hr": [],
        }
    )
    adapter = AsterAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert rows[0].funding_interval_hours == 4
    assert any("fundingInfo" in url for url in client.urls)


@pytest.mark.asyncio
async def test_aster_futures_metadata_enables_gate_spot_alert() -> None:
    client = FundingIntervalClient({
        "ticker/bookTicker": [{
            "symbol": "TAKEUSDT", "bidPrice": "0.160060", "askPrice": "0.160700",
        }],
        "fundingInfo": [{"symbol": "TAKEUSDT", "fundingIntervalHours": 4}],
        "premiumIndex": [{
            "symbol": "TAKEUSDT", "lastFundingRate": "0.00285410",
            "nextFundingTime": 1790164800000, "time": 1790150955000,
            "markPrice": "0.16581116", "indexPrice": "0.16535568",
        }],
        "ticker/24hr": [{"symbol": "TAKEUSDT", "quoteVolume": "4902707.75"}],
    })
    [future] = await AsterAdapter(client=client).fetch_future_tickers()

    assert future.funding_rate_pct == pytest.approx(0.285410)
    assert future.funding_next_rate_pct is None
    assert future.funding_interval_hours == 4
    assert future.funding_next_time == datetime.fromtimestamp(1790164800, UTC)
    assert future.volume_24h_usdt == pytest.approx(4_902_707.75)
    assert future.mark_price == pytest.approx(0.16581116)
    assert future.index_price == pytest.approx(0.16535568)
    assert future.upstream_timestamp is None

    now = datetime.now(UTC)
    spot = MarketSnapshot(
        symbol="TAKEUSDT", base="TAKE", exchange="gate", market_type=MarketType.SPOT,
        bid=0.157748, ask=0.158922, volume_24h_usdt=2_470_465,
        timestamp=now, raw_symbol="TAKE_USDT",
    )
    settings = RiskSettings()
    [opportunity] = build_opportunities([spot, future], mode="SF")
    opportunity = apply_risk_labels(opportunity, settings, now=now)
    assert "MISSING_FUNDING" not in opportunity.risk_labels
    rule = AlertRule(
        name="gate-aster", types=["SF"], min_open_spread_pct=1,
        favorable_funding_open_spread_pct=0.7, min_volume_24h_usdt=1_000_000,
        consecutive_hits=3, cooldown_seconds=300,
    )
    engine = AlertEngine()
    for step in range(2):
        assert engine.evaluate([opportunity], [rule], now=now + timedelta(seconds=step * 5), risk_settings=settings) == []
    assert len(engine.evaluate([opportunity], [rule], now=now + timedelta(seconds=10), risk_settings=settings)) == 1


@pytest.mark.asyncio
async def test_aster_missing_premium_preserves_book() -> None:
    client = FailingFragmentClient({
        "ticker/bookTicker": [{
            "symbol": "TAKEUSDT", "bidPrice": "0.160060", "askPrice": "0.160700",
        }],
        "fundingInfo": [{"symbol": "TAKEUSDT", "fundingIntervalHours": 4}],
        "ticker/24hr": [{"symbol": "TAKEUSDT", "quoteVolume": "4902707.75"}],
    }, failing_fragment="premiumIndex")
    [future] = await AsterAdapter(client=client).fetch_future_tickers()

    assert future.funding_rate_pct is None
    assert future.volume_24h_usdt == pytest.approx(4_902_707.75)
    now = datetime.now(UTC)
    spot = MarketSnapshot(
        symbol="TAKEUSDT", base="TAKE", exchange="gate", market_type=MarketType.SPOT,
        bid=0.157748, ask=0.158922, volume_24h_usdt=2_470_465,
        timestamp=now, raw_symbol="TAKE_USDT",
    )
    [candidate] = build_opportunities([spot, future], mode="SF")
    candidate = apply_risk_labels(candidate, RiskSettings(), now=now)
    assert "MISSING_FUNDING" in candidate.risk_labels
    assert AlertEngine().evaluate([candidate], [AlertRule(name="default", consecutive_hits=1)], now=now) == []


@pytest.mark.asyncio
async def test_aster_leaves_interval_unknown_when_funding_info_fails() -> None:
    client = FailingFragmentClient(
        {
            "ticker/bookTicker": [
                {
                    "symbol": "SBETUSDT",
                    "bidPrice": "1",
                    "askPrice": "1.01",
                    "bidQty": "1",
                    "askQty": "1",
                }
            ],
            "premiumIndex": [{"symbol": "SBETUSDT", "lastFundingRate": "0.0001"}],
            "ticker/24hr": [],
        },
        failing_fragment="fundingInfo",
    )
    adapter = AsterAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert rows[0].funding_interval_hours is None
    assert rows[0].funding_rate_pct == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_aster_24h_volume_failure_preserves_funding() -> None:
    client = FailingFragmentClient(
        {
            "ticker/bookTicker": [
                {"symbol": "TAKEUSDT", "bidPrice": "0.16", "askPrice": "0.161"}
            ],
            "fundingInfo": [{"symbol": "TAKEUSDT", "fundingIntervalHours": 4}],
            "premiumIndex": [{"symbol": "TAKEUSDT", "lastFundingRate": "-0.0005"}],
        },
        failing_fragment="ticker/24hr",
    )

    [future] = await AsterAdapter(client=client).fetch_future_tickers()

    assert future.funding_rate_pct == pytest.approx(-0.05)
    assert future.volume_24h_usdt is None


@pytest.mark.asyncio
async def test_gate_uses_contract_funding_interval_when_ticker_omits_it() -> None:
    client = FundingIntervalClient(
        {
            "futures/usdt/tickers": [
                {
                    "contract": "2Z_USDT",
                    "highest_bid": "0.1",
                    "lowest_ask": "0.101",
                    "funding_rate": "-0.000154",
                    "funding_rate_indicative": "-0.0001",
                    "funding_next_apply": "1779364800",
                    "volume_24h_quote": "1000000",
                }
            ],
            "futures/usdt/contracts": [
                {
                    "name": "2Z_USDT",
                    "funding_interval": 14400,
                    "quanto_multiplier": "0.01",
                }
            ],
        }
    )
    adapter = GateAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert rows[0].funding_interval_hours == 4
    assert rows[0].contract_size_multiplier == 0.01
    assert any("futures/usdt/contracts" in url for url in client.urls)


@pytest.mark.asyncio
async def test_bitget_anthropic_contract_multiplier_uses_size_multiplier() -> None:
    client = FundingIntervalClient(
        {
            "mix/market/tickers": {
                "data": [
                    {
                        "symbol": "ANTHROPICUSDT",
                        "bidPr": "2108.87",
                        "askPr": "2109.27",
                    }
                ]
            },
            "current-fund-rate": {"data": []},
            "mix/market/contracts": {
                "data": [
                    {
                        "symbol": "ANTHROPICUSDT",
                        "sizeMultiplier": "0.01",
                    }
                ]
            },
        }
    )

    [row] = await BitgetAdapter(client=client).fetch_future_tickers()

    assert row.contract_size_multiplier == 0.01
    assert any("mix/market/contracts" in url for url in client.urls)


@pytest.mark.asyncio
async def test_htx_uses_contract_info_settlement_period_over_default() -> None:
    client = FundingIntervalClient(
        {
            "batch_merged": {
                "ticks": [
                    {
                        "contract_code": "MASK-USDT",
                        "tick": {
                            "bid": [1.0],
                            "ask": [1.01],
                            "amount": "1000000",
                        },
                    }
                ]
            },
            "swap_contract_info": {
                "status": "ok",
                "data": [
                    {
                        "contract_code": "MASK-USDT",
                        "settlement_period": "4",
                        "settlement_date": "1779364800000",
                    }
                ],
            },
        }
    )
    adapter = HTXAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert rows[0].funding_interval_hours == 4
    assert rows[0].funding_next_time is not None
    assert any("swap_contract_info" in url for url in client.urls)


@pytest.mark.asyncio
async def test_okx_keeps_future_tickers_when_funding_request_times_out() -> None:
    client = FailingFundingClient()
    adapter = OKXAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert rows[0].symbol == "BTCUSDT"
    assert rows[0].funding_rate_pct is None
    assert any("funding-rate?instId=ANY" in url for url in client.urls)


def test_exchange_adapter_uses_short_timeout_and_headers() -> None:
    adapter = OKXAdapter()

    assert isinstance(adapter, ExchangeAdapter)
    assert adapter.client.timeout.connect <= 3
    assert adapter.client.timeout.pool >= 5
    assert adapter.client.headers["User-Agent"].startswith("taoli1-radar")


def test_exchange_adapter_respects_system_proxy_settings(monkeypatch) -> None:
    import app.exchanges.base as base_module

    captured: dict[str, dict] = {}

    class FakeTransport:
        def __init__(self, **kwargs):
            captured["transport"] = kwargs

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured["client"] = kwargs
            self.timeout = kwargs["timeout"]
            self.headers = kwargs["headers"]
            self.is_closed = False

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(base_module.httpx, "AsyncHTTPTransport", FakeTransport)
    monkeypatch.setattr(base_module.httpx, "AsyncClient", FakeAsyncClient)

    adapter = OKXAdapter()

    assert adapter.client is not None
    assert "transport" not in captured["client"]
    assert captured["client"]["trust_env"] is True


@pytest.mark.asyncio
async def test_exchange_adapter_closes_failed_responses_before_retrying() -> None:
    first = ClosingResponse(exc=httpx.TimeoutException("timeout"))
    second = ClosingResponse(payload={"ok": True})
    client = ClosingClient([first, second])
    adapter = OKXAdapter(client=client)

    payload = await adapter.get_json("https://example.com/test")

    assert payload == {"ok": True}
    assert first.closed is True
    assert second.closed is True


@pytest.mark.asyncio
async def test_exchange_adapter_adds_method_and_url_to_request_failures() -> None:
    client = AlwaysFailingClient(httpx.ConnectTimeout(""))
    adapter = OKXAdapter(client=client)

    with pytest.raises(ExchangeRequestError) as exc_info:
        await adapter.get_json("https://www.okx.com/api/v5/market/tickers?instType=SPOT")

    message = str(exc_info.value)
    assert message == "GET https://www.okx.com/api/v5/market/tickers?instType=SPOT failed: ConnectTimeout"
    assert isinstance(exc_info.value.__cause__, httpx.ConnectTimeout)
    assert client.urls == [
        "https://www.okx.com/api/v5/market/tickers?instType=SPOT",
        "https://www.okx.com/api/v5/market/tickers?instType=SPOT",
    ]


@pytest.mark.asyncio
async def test_hyperliquid_parses_perp_contexts_from_info_endpoint() -> None:
    client = FakePostClient(
        {
            ("perpDexs", None): [],
            ("metaAndAssetCtxs", None): [
                {"universe": [{"name": "BTC"}, {"name": "ETH"}]},
                [
                    {
                        "midPx": "100.5",
                        "markPx": "100.7",
                        "oraclePx": "100.2",
                        "funding": "0.0000125",
                        "dayNtlVlm": "1234567.89",
                    },
                    {
                        "midPx": "200.1",
                        "markPx": "200.3",
                        "oraclePx": "199.8",
                        "funding": "-0.00001",
                        "dayNtlVlm": "987654.32",
                    },
                ],
            ]
        }
    )
    adapter = HyperliquidAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert [(url, body) for url, body in client.posts] == [
        ("https://api.hyperliquid.xyz/info", {"type": "perpDexs"}),
        ("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"}),
        ("https://api.hyperliquid.xyz/info", {"type": "predictedFundings"}),
        ("https://api.hyperliquid.xyz/info", {"type": "perpsAtOpenInterestCap"}),
    ]
    assert rows[0].symbol == "BTCUSDT"
    assert rows[0].exchange == "hyperliquid"
    assert rows[0].market_type == MarketType.FUTURE
    assert rows[0].bid == 100.5
    assert rows[0].ask == 100.5
    assert rows[0].mark_price == 100.7
    assert rows[0].index_price == 100.2
    assert rows[0].funding_rate_pct == 0.00125
    assert rows[0].funding_interval_hours == 1
    assert rows[0].volume_24h_usdt == 1234567.89


def test_hyperliquid_ignores_delisted_perp_assets_with_residual_prices() -> None:
    adapter = HyperliquidAdapter(client=FakePostClient({}))

    rows = adapter._parse_perp_payload(
        [
            {
                "universe": [
                    {"name": "vntl:ANTHROPIC", "isDelisted": True},
                    {"name": "io:ANTH", "isDelisted": False},
                ]
            },
            [
                {"midPx": "2100", "markPx": "2100", "dayNtlVlm": "1000000"},
                {"midPx": "2200", "markPx": "2200", "dayNtlVlm": "2000000"},
            ],
        ]
    )

    assert [row.raw_symbol for row in rows] == ["io:ANTH"]


@pytest.mark.asyncio
async def test_hyperliquid_fetches_stock_perp_dexes_without_merging_same_ticker() -> None:
    client = FakePostClient(
        {
            ("perpDexs", None): [
                None,
                {"name": "xyz", "fullName": "XYZ"},
                {"name": "cash", "fullName": "dreamcash"},
            ],
            ("metaAndAssetCtxs", None): [
                {"universe": [{"name": "BTC"}]},
                [
                    {
                        "midPx": "100.5",
                        "markPx": "100.7",
                        "oraclePx": "100.2",
                        "funding": "0.0000125",
                        "dayNtlVlm": "1234567.89",
                    }
                ],
            ],
            ("metaAndAssetCtxs", "xyz"): [
                {"universe": [{"name": "xyz:TSLA"}, {"name": "xyz:AAPL"}]},
                [
                    {
                        "midPx": "400.0",
                        "markPx": "401.0",
                        "oraclePx": "399.5",
                        "funding": "0.00000625",
                        "dayNtlVlm": "1000000",
                    },
                    {
                        "midPx": "200.0",
                        "markPx": "201.0",
                        "oraclePx": "199.5",
                        "funding": "0.00000625",
                        "dayNtlVlm": "2500000",
                    },
                ],
            ],
            ("metaAndAssetCtxs", "cash"): [
                {"universe": [{"name": "cash:TSLA"}]},
                [
                    {
                        "midPx": "405.0",
                        "markPx": "406.0",
                        "oraclePx": "404.5",
                        "funding": "0.0000057078",
                        "dayNtlVlm": "5000000",
                    }
                ],
            ],
        }
    )
    adapter = HyperliquidAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert [
        (url, body["type"], body.get("dex"))
        for url, body in client.posts
    ] == [
        ("https://api.hyperliquid.xyz/info", "perpDexs", None),
        ("https://api.hyperliquid.xyz/info", "metaAndAssetCtxs", None),
        ("https://api.hyperliquid.xyz/info", "predictedFundings", None),
        ("https://api.hyperliquid.xyz/info", "perpsAtOpenInterestCap", None),
        ("https://api.hyperliquid.xyz/info", "perpsAtOpenInterestCap", "xyz"),
        ("https://api.hyperliquid.xyz/info", "perpsAtOpenInterestCap", "cash"),
        ("https://api.hyperliquid.xyz/info", "metaAndAssetCtxs", "xyz"),
        ("https://api.hyperliquid.xyz/info", "metaAndAssetCtxs", "cash"),
    ]
    assert {row.symbol for row in rows} == {"BTCUSDT", "TSLAUSDT", "AAPLUSDT"}
    tsla = [row for row in rows if row.symbol == "TSLAUSDT"]
    assert {(row.dex, row.raw_symbol) for row in tsla} == {
        ("cash", "cash:TSLA"),
        ("xyz", "xyz:TSLA"),
    }
    cash_tsla = next(row for row in tsla if row.dex == "cash")
    assert cash_tsla.bid == 405.0
    assert cash_tsla.ask == 405.0
    assert cash_tsla.mark_price == 406.0
    assert cash_tsla.volume_24h_usdt == 5_000_000


@pytest.mark.asyncio
async def test_hyperliquid_anth_uses_real_l2_book_and_keeps_dex_identity() -> None:
    client = FakePostClient(
        {
            ("perpDexs", None): [{"name": "io", "fullName": "Hyperliquid IO"}],
            ("metaAndAssetCtxs", None): [{"universe": []}, []],
            ("predictedFundings", None): [],
            ("metaAndAssetCtxs", "io"): [
                {"universe": [{"name": "io:ANTH", "szDecimals": 3}]},
                [{"midPx": "2165", "markPx": "2166", "dayNtlVlm": "123456"}],
            ],
            ("l2Book", None): {
                "time": 1790092800123,
                "levels": [
                    [{"px": "2164", "sz": "2"}],
                    [{"px": "2166", "sz": "3"}],
                ],
            },
        }
    )

    rows = await HyperliquidAdapter(client=client).fetch_future_tickers()

    [anth] = [row for row in rows if row.raw_symbol == "io:ANTH"]
    assert anth.dex == "io"
    assert anth.bid == 2164
    assert anth.ask == 2166
    assert anth.bid_size == 2
    assert anth.ask_size == 3
    assert anth.contract_size_multiplier == 1
    assert anth.upstream_timestamp is not None
    assert anth.is_estimated is False
    assert anth.estimated_fields == []
    assert "l2Book" in (anth.data_source or "")


@pytest.mark.asyncio
async def test_hyperliquid_anth_book_failure_keeps_other_markets_and_reports_error() -> None:
    client = FakePostClient(
        {
            ("perpDexs", None): [{"name": "io"}],
            ("metaAndAssetCtxs", None): [
                {"universe": [{"name": "BTC", "szDecimals": 5}]},
                [{"midPx": "100", "markPx": "100", "dayNtlVlm": "1000"}],
            ],
            ("predictedFundings", None): [],
            ("metaAndAssetCtxs", "io"): [
                {"universe": [{"name": "io:ANTH", "szDecimals": 3}]},
                [{"midPx": "2165", "markPx": "2166", "dayNtlVlm": "123456"}],
            ],
        }
    )
    adapter = HyperliquidAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    assert {row.raw_symbol for row in rows} == {"BTC", "io:ANTH"}
    anth = next(row for row in rows if row.raw_symbol == "io:ANTH")
    assert anth.is_estimated is True
    assert {"bid", "ask"}.issubset(anth.estimated_fields)
    assert "hyperliquid:future:io:ANTH" in adapter.market_errors


@pytest.mark.asyncio
async def test_hyperliquid_limits_perp_dex_request_concurrency() -> None:
    dex_names = [f"dex{i}" for i in range(10)]
    payloads: dict[object, object] = {
        ("perpDexs", None): [{"name": name} for name in dex_names],
        ("metaAndAssetCtxs", None): [{"universe": []}, []],
        ("predictedFundings", None): [],
    }
    for name in dex_names:
        payloads[("metaAndAssetCtxs", name)] = [{"universe": []}, []]
    client = ConcurrencyPostClient(payloads)
    adapter = HyperliquidAdapter(client=client)

    await adapter.fetch_future_tickers()

    assert client.max_seen <= adapter.perp_dex_concurrency


@pytest.mark.asyncio
async def test_hyperliquid_parses_canonical_spot_usdc_pairs_as_usdt_symbols() -> None:
    client = FakePostClient(
        {
            "spotMetaAndAssetCtxs": [
                {
                    "tokens": [
                        {"index": 0, "name": "USDC"},
                        {"index": 1, "name": "PURR"},
                        {"index": 150, "name": "HYPE"},
                        {"index": 151, "name": "BTC"},
                    ],
                    "universe": [
                        {"name": "PURR/USDC", "tokens": [1, 0], "isCanonical": True},
                        {"name": "@107", "tokens": [150, 0], "isCanonical": False},
                        {"name": "@108", "tokens": [150, 151], "isCanonical": False},
                    ]
                },
                [
                    {
                        "coin": "PURR/USDC",
                        "midPx": "0.0724",
                        "markPx": "0.0725",
                        "dayNtlVlm": "1196478.61",
                    },
                    {"coin": "@107", "midPx": "42.5", "markPx": "42.6", "dayNtlVlm": "16071"},
                    {"coin": "@108", "midPx": "0.027", "dayNtlVlm": "500"},
                ],
            ]
        }
    )
    adapter = HyperliquidAdapter(client=client)

    rows = await adapter.fetch_spot_tickers()

    assert [(url, body) for url, body in client.posts] == [
        ("https://api.hyperliquid.xyz/info", {"type": "spotMetaAndAssetCtxs"})
    ]
    assert len(rows) == 2
    assert rows[0].symbol == "PURRUSDT"
    assert rows[0].base == "PURR"
    assert rows[0].quote == "USDT"
    assert rows[0].exchange == "hyperliquid"
    assert rows[0].market_type == MarketType.SPOT
    assert rows[0].bid == 0.0724
    assert rows[0].ask == 0.0724
    assert rows[0].mark_price == 0.0725
    assert rows[0].volume_24h_usdt == 1196478.61
    assert rows[1].symbol == "HYPEUSDT"
    assert rows[1].base == "HYPE"
    assert rows[1].bid == 42.5
    assert rows[1].ask == 42.5
    assert rows[1].mark_price == 42.6


@pytest.mark.asyncio
async def test_hyperliquid_uses_predicted_fundings_for_next_rate_and_time() -> None:
    client = FakePostClient(
        {
            ("perpDexs", None): [],
            ("metaAndAssetCtxs", None): [
                {"universe": [{"name": "BTC"}]},
                [
                    {
                        "midPx": "100.5",
                        "markPx": "100.7",
                        "oraclePx": "100.2",
                        "funding": "0.0000125",
                        "dayNtlVlm": "1234567.89",
                    }
                ],
            ],
            ("predictedFundings", None): [
                ["BTC", [["HlPerp", {"fundingRate": "0.000025", "nextFundingTime": 1779170400000, "fundingIntervalHours": 1}]]]
            ],
        }
    )
    adapter = HyperliquidAdapter(client=client)

    rows = await adapter.fetch_future_tickers()

    btc = next(row for row in rows if row.symbol == "BTCUSDT")
    assert btc.funding_rate_pct == 0.00125
    assert btc.funding_next_rate_pct == 0.0025
    assert btc.funding_interval_hours == 1
    assert btc.funding_next_time is not None


@pytest.mark.parametrize(
    "adapter_cls",
    [AsterAdapter, BitgetAdapter, BybitAdapter, GateAdapter, HTXAdapter],
)
def test_exchange_adapters_use_shared_get_json(adapter_cls, monkeypatch) -> None:
    called_urls: list[str] = []
    called_post_urls: list[str] = []

    async def fake_get_json(self, url: str):
        called_urls.append(url)
        if adapter_cls is AsterAdapter:
            return []
        if adapter_cls is BybitAdapter:
            return {"result": {"list": []}}
        if adapter_cls is BitgetAdapter:
            return {"data": []}
        if adapter_cls is GateAdapter:
            return []
        if adapter_cls is HTXAdapter:
            return {"data": [], "ticks": []}
        return {}

    async def fake_post_json(self, url: str, payload: dict):
        called_post_urls.append(url)
        return {"data": {"brackets": []}}

    monkeypatch.setattr(adapter_cls, "get_json", fake_get_json)
    monkeypatch.setattr(adapter_cls, "post_json", fake_post_json)

    adapter = adapter_cls()
    if adapter_cls is HTXAdapter:
        # HTX spot uses "data", future uses "ticks"; exercise both response shapes.
        assert called_urls == []

    import asyncio

    asyncio.run(adapter.fetch_spot_tickers())
    asyncio.run(adapter.fetch_future_tickers())

    expected_calls_by_adapter = {
        AsterAdapter: 6,
        BitgetAdapter: 5,
        BybitAdapter: 4,
        GateAdapter: 3,
        HTXAdapter: 3,
    }
    expected_calls = expected_calls_by_adapter[adapter_cls]
    assert len(called_urls) == expected_calls
    assert len(called_post_urls) == (1 if adapter_cls is AsterAdapter else 0)

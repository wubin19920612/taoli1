from datetime import UTC

import pytest

from app.exchanges.aster import AsterAdapter
from app.exchanges.binance import BinanceAdapter
from app.exchanges.bitget import BitgetAdapter
from app.exchanges.bybit import BybitAdapter
from app.exchanges.gate import GateAdapter
from app.exchanges.htx import HTXAdapter
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.exchanges.okx import OKXAdapter
from app.models.market import MarketType


@pytest.mark.asyncio
async def test_binance_fetches_spot_order_book_from_market_data_only_endpoint(monkeypatch) -> None:
    urls: list[str] = []

    async def fake_get_json(self, url: str):
        urls.append(url)
        return {"bids": [["101", "2"]], "asks": [["100", "3"]]}

    monkeypatch.setattr(BinanceAdapter, "get_json", fake_get_json)

    book = await BinanceAdapter().fetch_order_book("BTCUSDT", MarketType.SPOT, "BTCUSDT", limit=20)

    assert urls == ["https://data-api.binance.vision/api/v3/depth?symbol=BTCUSDT&limit=20"]
    assert book is not None
    assert book.raw_symbol == "BTCUSDT"
    assert book.bids[0].price == 101
    assert book.asks[0].size == 3


@pytest.mark.asyncio
async def test_binance_fetches_future_order_book(monkeypatch) -> None:
    urls: list[str] = []

    async def fake_get_json(self, url: str):
        urls.append(url)
        return {"bids": [["101", "2"]], "asks": [["100", "3"]]}

    monkeypatch.setattr(BinanceAdapter, "get_json", fake_get_json)

    book = await BinanceAdapter().fetch_order_book("BTCUSDT", MarketType.FUTURE, "BTCUSDT", limit=20)

    assert urls == ["https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=20"]
    assert book is not None
    assert book.bids[0].price == 101
    assert book.bids[0].size == 2
    assert book.asks[0].price == 100
    assert book.raw_symbol == "BTCUSDT"


@pytest.mark.asyncio
async def test_okx_fetches_swap_order_book(monkeypatch) -> None:
    urls: list[str] = []

    async def fake_get_json(self, url: str):
        urls.append(url)
        if "public/instruments" in url:
            return {"data": [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctMult": "1"}]}
        return {
            "data": [
                {
                    "bids": [["101", "2", "0", "1"]],
                    "asks": [["100", "3", "0", "1"]],
                    "ts": "1779192000000",
                }
            ]
        }

    monkeypatch.setattr(OKXAdapter, "get_json", fake_get_json)

    adapter = OKXAdapter()
    book = await adapter.fetch_order_book("BTCUSDT", MarketType.FUTURE, "BTCUSDT", limit=20)

    assert urls == [
        "https://www.okx.com/api/v5/market/books?instId=BTC-USDT-SWAP&sz=20",
        "https://www.okx.com/api/v5/public/instruments?instType=SWAP&instId=BTC-USDT-SWAP",
    ]
    assert book is not None
    assert book.raw_symbol == "BTC-USDT-SWAP"
    assert book.timestamp.tzinfo == UTC
    assert book.contract_size_applied is True
    assert book.bids[0].price == 101
    assert book.bids[0].size == pytest.approx(0.02)
    assert book.asks[0].size == pytest.approx(0.03)

    # 二次拉取命中面值缓存，仅发起 1 次盘口请求
    urls.clear()
    book2 = await adapter.fetch_order_book("BTCUSDT", MarketType.FUTURE, "BTCUSDT", limit=20)
    assert urls == ["https://www.okx.com/api/v5/market/books?instId=BTC-USDT-SWAP&sz=20"]
    assert book2 is not None and book2.contract_size_applied is True
    assert book2.asks[0].size == pytest.approx(0.03)


@pytest.mark.asyncio
async def test_gate_okx_htx_future_order_books_scale_contract_multipliers_and_degrade_safely(
    monkeypatch,
) -> None:
    # 1) Gate: POWER_USDT quanto_multiplier=10（1张=10币），冷查后缓存命中不重复拉合约接口
    gate_urls: list[str] = []

    async def gate_get_json(self, url: str):
        gate_urls.append(url)
        if "/futures/usdt/contracts/POWER_USDT" in url:
            return {"name": "POWER_USDT", "quanto_multiplier": "10"}
        return {"bids": [{"p": "0.10", "s": "20"}], "asks": [{"p": "0.101", "s": "30"}]}

    monkeypatch.setattr(GateAdapter, "get_json", gate_get_json)
    gate = GateAdapter()
    gate_book = await gate.fetch_order_book("POWERUSDT", MarketType.FUTURE, "POWER_USDT", limit=20)
    assert gate_book is not None
    assert gate_book.raw_symbol == "POWER_USDT"
    assert gate_book.contract_size_applied is True
    assert gate_book.bids[0].size == pytest.approx(200.0)
    assert gate_book.asks[0].size == pytest.approx(300.0)
    assert gate_urls == [
        "https://api.gateio.ws/api/v4/futures/usdt/order_book?contract=POWER_USDT&limit=20",
        "https://api.gateio.ws/api/v4/futures/usdt/contracts/POWER_USDT",
    ]
    gate_urls.clear()
    gate_book_warm = await gate.fetch_order_book("POWERUSDT", MarketType.FUTURE, "POWER_USDT", limit=20)
    assert gate_book_warm is not None and gate_book_warm.bids[0].size == pytest.approx(200.0)
    assert gate_urls == [
        "https://api.gateio.ws/api/v4/futures/usdt/order_book?contract=POWER_USDT&limit=20",
    ]

    # Gate 现货不查合约接口，直接返回币数并标记 contract_size_applied=True
    gate_urls.clear()
    gate_spot = await gate.fetch_order_book("POWERUSDT", MarketType.SPOT, "POWER_USDT", limit=20)
    assert gate_spot is not None and gate_spot.contract_size_applied is True
    assert gate_spot.bids[0].size == pytest.approx(20.0)
    assert gate_urls == [
        "https://api.gateio.ws/api/v4/spot/order_book?currency_pair=POWER_USDT&limit=20",
    ]

    # 2) HTX: 合约张数按 contract_size 换算，且 fetch_future_tickers 同步回填 contract_size_multiplier
    htx_urls: list[str] = []

    async def htx_get_json(self, url: str):
        htx_urls.append(url)
        if "batch_merged" in url:
            return {
                "ticks": [
                    {
                        "contract_code": "BTC-USDT",
                        "bid": [101.0, 2],
                        "ask": [102.0, 3],
                        "amount": 500000,
                    }
                ]
            }
        if "swap_contract_info" in url:
            return {"data": [{"contract_code": "BTC-USDT", "contract_size": 0.001, "settlement_period": 8}]}
        return {"tick": {"bids": [[101, 20]], "asks": [[100, 30]], "ts": 1779192000000}}

    monkeypatch.setattr(HTXAdapter, "get_json", htx_get_json)
    htx = HTXAdapter()
    htx_tickers = await htx.fetch_future_tickers()
    assert len(htx_tickers) == 1
    assert htx_tickers[0].contract_size_multiplier == pytest.approx(0.001)
    htx_urls.clear()
    # 热缓存命中，不二次请求 swap_contract_info
    htx_book = await htx.fetch_order_book("BTCUSDT", MarketType.FUTURE, "BTC-USDT", limit=20)
    assert htx_urls == [
        "https://api.hbdm.com/linear-swap-ex/market/depth?contract_code=BTC-USDT&type=step0&depth=20",
    ]
    assert htx_book is not None and htx_book.contract_size_applied is True
    assert htx_book.bids[0].size == pytest.approx(0.02)
    assert htx_book.asks[0].size == pytest.approx(0.03)

    # 3) 元数据拉取失败时安全降级返回原盘口且 contract_size_applied=False（不抛穿主流程）
    async def gate_meta_fail(self, url: str):
        if "/futures/usdt/contracts/" in url:
            raise RuntimeError("metadata down")
        return {"bids": [{"p": "0.10", "s": "20"}], "asks": [{"p": "0.101", "s": "30"}]}

    monkeypatch.setattr(GateAdapter, "get_json", gate_meta_fail)
    gate_degraded = await GateAdapter().fetch_order_book("POWERUSDT", MarketType.FUTURE, "POWER_USDT", limit=20)
    assert gate_degraded is not None
    assert gate_degraded.contract_size_applied is False
    assert gate_degraded.bids[0].size == pytest.approx(20.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_cls", "market_type", "expected_url", "payload", "expected_raw"),
    [
        (
            BybitAdapter,
            MarketType.FUTURE,
            "https://api.bybit.com/v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=20",
            {"result": {"b": [["101", "2"]], "a": [["100", "3"]]}},
            "BTCUSDT",
        ),
        (
            BitgetAdapter,
            MarketType.FUTURE,
            "https://api.bitget.com/api/v2/mix/market/orderbook?symbol=BTCUSDT&productType=USDT-FUTURES&limit=20",
            {"data": {"bids": [["101", "2"]], "asks": [["100", "3"]]}},
            "BTCUSDT",
        ),
        (
            AsterAdapter,
            MarketType.SPOT,
            "https://sapi.asterdex.com/api/v1/depth?symbol=BTCUSDT&limit=20",
            {"bids": [["101", "2"]], "asks": [["100", "3"]]},
            "BTCUSDT",
        ),
        (
            AsterAdapter,
            MarketType.FUTURE,
            "https://fapi.asterdex.com/fapi/v1/depth?symbol=BTCUSDT&limit=20",
            {"bids": [["101", "2"]], "asks": [["100", "3"]]},
            "BTCUSDT",
        ),
    ],
)
async def test_common_adapters_fetch_order_books(
    adapter_cls,
    market_type: MarketType,
    expected_url: str,
    payload: dict,
    expected_raw: str,
    monkeypatch,
) -> None:
    urls: list[str] = []

    async def fake_get_json(self, url: str):
        urls.append(url)
        return payload

    monkeypatch.setattr(adapter_cls, "get_json", fake_get_json)

    book = await adapter_cls().fetch_order_book("BTCUSDT", market_type, "BTCUSDT", limit=20)

    assert urls == [expected_url]
    assert book is not None
    assert book.raw_symbol == expected_raw
    assert book.bids[0].price == 101
    assert book.bids[0].size == 2
    assert book.asks[0].price == 100
    assert book.asks[0].size == 3


@pytest.mark.asyncio
async def test_hyperliquid_fetches_future_l2_book() -> None:
    class FakePostClient:
        def __init__(self):
            self.posts: list[tuple[str, dict]] = []

        async def post(self, url: str, json: dict):
            self.posts.append((url, json))

            class Response:
                def raise_for_status(self):
                    return None

                def json(self):
                    return {
                        "time": 1779192000000,
                        "levels": [
                            [{"px": "101", "sz": "2"}],
                            [{"px": "100", "sz": "3"}],
                        ],
                    }

                async def aclose(self):
                    return None

            return Response()

    client = FakePostClient()
    adapter = HyperliquidAdapter(client=client)

    book = await adapter.fetch_order_book("BTCUSDT", MarketType.FUTURE, "BTCUSDT", limit=20)

    assert client.posts == [("https://api.hyperliquid.xyz/info", {"type": "l2Book", "coin": "BTC"})]
    assert book is not None
    assert book.raw_symbol == "BTC"
    assert book.bids[0].price == 101
    assert book.asks[0].size == 3

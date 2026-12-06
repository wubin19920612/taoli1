"""期权雷达底座模型向后兼容、common 数学公式、OKX Provider 与服务层离线单测。"""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from math import inf, nan, sqrt
from zlib import compress

import httpx
import pytest

from app.models.options_put import (
    ChainSnapshot,
    Instrument,
    OptionsOrderBookResponse,
    OptionsPutScanResponse,
    PutContract,
    Quote,
    ScanParams,
)
from app.services.options.analytics import build_scan
from app.services.options.cache import SNAPSHOT, OptionsPutService
from app.services.options.common import (
    bs_option_price,
    calc_open_fee,
    floor_step_qty,
    interpolate_atm_iv_30d,
    parse_int,
    parse_iv,
    parse_iv_pct,
    resolve_fee_schedule,
    round_to_tick,
)
from app.services.options.providers.base import (
    OptionsProviderRegistry,
    OptionsUpstreamError,
    UnknownContract,
)
from app.services.options.providers.binance import BinanceOptionsProvider
from app.services.options.providers.okx import OKXOptionsProvider

D = Decimal
DAY_MS = 86_400_000
START = int(datetime(2026, 12, 4, 8, tzinfo=UTC).timestamp())
START_MS = START * 1000

EXPECTED_PUT_SCAN_TOP_KEYS = {
    "exchange",
    "underlying",
    "as_of_ms",
    "index_time_ms",
    "index_price",
    "price_basis",
    "stale",
    "partial_warnings",
    "anchor_30d_atm_iv",
    "term_structure",
    "contracts",
    "recommendations",
    "matrix",
    "pyramid",
}

EXPECTED_PUT_CONTRACT_KEYS = {
    "symbol",
    "net_apr_pct",
    "daily_yield_per_contract",
    "capital_daily_yield_usdt",
    "mark_iv",
    "skew_abs",
    "net_breakeven",
    "safety_cushion_pct",
    "spread_pct",
    "abs_delta",
    "score",
    "meets_filter",
    "meets_target_price",
    "expiry_date",
    "expiry_ms",
    "expiry_type",
    "is_major_expiry",
    "dte_days",
    "strike",
    "unit",
    "min_qty",
    "max_qty",
    "step_size",
    "tick_size",
    "bid",
    "ask",
    "mid",
    "mark",
    "last",
    "premium",
    "bid_iv",
    "ask_iv",
    "atm_iv",
    "bid_skew_abs",
    "skew_ratio",
    "term_spread_vs_30d",
    "delta",
    "theta",
    "gamma",
    "vega",
    "volume",
    "amount",
    "trade_count",
    "open_interest",
    "open_interest_usd",
    "collateral_per_contract",
    "sell_qty",
    "collateral_used_usdt",
    "idle_usdt",
    "fee_per_contract",
    "fee_cap_applied",
    "fee_drag_pct",
    "net_premium_per_contract",
    "gross_period_roi_pct",
    "net_period_roi_pct",
    "gross_apr_pct",
    "total_net_premium_usdt",
    "gross_breakeven",
    "otm_pct",
    "bid_vs_mark_pct",
    "suggested_limit_price",
    "score_components",
    "flags",
    "dual_invest_apr_pct",
}


class OKXMarket:
    """离线模拟 OKX v5 期权公开行情与盘口。"""

    def __init__(self) -> None:
        self.seconds: float = 0.0
        self.calls: Counter[str] = Counter()
        self.http_fail: set[str] = set()
        self.bad_code: set[str] = set()
        self.empty_books: bool = False
        self.yield_on_get: bool = False
        self.override_data: dict[str, list[dict[str, object]]] = {}
        self.on_books: object = None

        self.spots = {"BTC-USD": "100000", "ETH-USD": "3000"}
        expiry_7d = START_MS + 7 * DAY_MS
        expiry_short = START_MS + 50_000  # 50 秒后到期，用于测试 instruments 缓存内过期过滤
        self.btc_put = "BTC-USD-261211-90000-P"
        self.btc_call = "BTC-USD-261211-110000-C"
        self.btc_short_put = "BTC-USD-261204-95000-P"
        self.eth_put = "ETH-USD-261211-2800-P"
        self.eth_call = "ETH-USD-261211-3200-C"

        self.instruments: dict[str, list[dict[str, object]]] = {
            "BTC-USD": [
                {
                    "instId": self.btc_put,
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "90000",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "live",
                },
                {
                    "instId": self.btc_call,
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "C",
                    "stk": "110000",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "live",
                },
                {
                    "instId": self.btc_short_put,
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "95000",
                    "expTime": str(expiry_short),
                    "ctVal": "0.01",
                    "ctMult": "2",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "live",
                },
                # 应被过滤：USDT 保证金家族
                {
                    "instId": "BTC-USD_UM-261211-90000-P",
                    "instFamily": "BTC-USD_UM",
                    "ctType": "linear",
                    "optType": "P",
                    "stk": "90000",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "USDT",
                    "state": "live",
                },
                # 应被过滤：instFamily 匹配但 instId 含 _UM
                {
                    "instId": "BTC-USD_UM-261211-91000-P",
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "91000",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "live",
                },
                # 应被过滤：ctType 缺失或非 inverse
                {
                    "instId": "BTC-USD-261211-92000-P",
                    "instFamily": "BTC-USD",
                    "optType": "P",
                    "stk": "92000",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "live",
                },
                {
                    "instId": "BTC-USD-261211-93000-P",
                    "instFamily": "BTC-USD",
                    "ctType": "linear",
                    "optType": "P",
                    "stk": "93000",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "live",
                },
                # 应被过滤：settleCcy 缺失或与标的不符
                {
                    "instId": "BTC-USD-261211-94000-P",
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "94000",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "state": "live",
                },
                {
                    "instId": "BTC-USD-261211-94500-P",
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "94500",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "USDT",
                    "state": "live",
                },
                # 应被过滤：非 live 状态
                {
                    "instId": "BTC-USD-261211-85000-P",
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "85000",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "suspend",
                },
                # 应被过滤：恰好到期与已过期
                {
                    "instId": "BTC-USD-261204-80000-P",
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "80000",
                    "expTime": str(START_MS),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "live",
                },
                {
                    "instId": "BTC-USD-261203-80000-P",
                    "instFamily": "BTC-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "80000",
                    "expTime": str(START_MS - DAY_MS),
                    "ctVal": "0.01",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "1000",
                    "tickSz": "0.0005",
                    "settleCcy": "BTC",
                    "state": "live",
                },
            ],
            "ETH-USD": [
                {
                    "instId": self.eth_put,
                    "instFamily": "ETH-USD",
                    "ctType": "inverse",
                    "optType": "P",
                    "stk": "2800",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.1",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "2000",
                    "tickSz": "0.001",
                    "settleCcy": "ETH",
                    "state": "live",
                },
                {
                    "instId": self.eth_call,
                    "instFamily": "ETH-USD",
                    "ctType": "inverse",
                    "optType": "C",
                    "stk": "3200",
                    "expTime": str(expiry_7d),
                    "ctVal": "0.1",
                    "ctMult": "1",
                    "minSz": "1",
                    "lotSz": "1",
                    "maxLmtSz": "2000",
                    "tickSz": "0.001",
                    "settleCcy": "ETH",
                    "state": "live",
                },
            ],
        }

        self.books: dict[str, dict[str, object]] = {
            self.btc_put: {
                "ts": str(START_MS + 123),
                "bids": [
                    ["0.015", "2", "0", "1"],
                    ["0.014", "3", "0", "1"],
                    ["0.013", "5", "0", "2"],
                ],
                "asks": [
                    ["0.016", "4", "0", "1"],
                    ["0.017", "6", "0", "2"],
                    ["0.018", "10", "0", "3"],
                ],
            },
            self.btc_call: {
                "ts": str(START_MS + 456),
                "bids": [
                    ["0.011", "3", "0", "1"],
                    ["0.010", "5", "0", "1"],
                ],
                "asks": [
                    ["0.012", "2", "0", "1"],
                    ["0.013", "4", "0", "1"],
                    ["0.014", "6", "0", "1"],
                ],
            },
        }

    def _tickers(self, family: str) -> list[dict[str, str]]:
        if family == "BTC-USD":
            return [
                {
                    "instId": self.btc_put,
                    "bidPx": "0.015",
                    "askPx": "0.016",
                    "last": "0.0155",
                    "volCcy24h": "12.5",
                },
                {
                    "instId": self.btc_call,
                    "bidPx": "0.011",
                    "askPx": "0.012",
                    "last": "0.0115",
                    "volCcy24h": "8",
                },
                {
                    "instId": self.btc_short_put,
                    "bidPx": "0.005",
                    "askPx": "0.006",
                    "last": "0.0055",
                    "volCcy24h": "1",
                },
            ]
        return [
            {
                "instId": self.eth_put,
                "bidPx": "0.04",
                "askPx": "0.042",
                "last": "0.041",
                "volCcy24h": "50",
            },
            {
                "instId": self.eth_call,
                "bidPx": "0.03",
                "askPx": "0.032",
                "last": "0.031",
                "volCcy24h": "25",
            },
        ]

    def _marks(self, family: str) -> list[dict[str, str]]:
        if family == "BTC-USD":
            return [
                {"instId": self.btc_put, "markPx": "0.0152"},
                {"instId": self.btc_call, "markPx": "0.0114"},
                {"instId": self.btc_short_put, "markPx": "0.0052"},
            ]
        return [
            {"instId": self.eth_put, "markPx": "0.041"},
            {"instId": self.eth_call, "markPx": "0.031"},
        ]

    def _opt_summary(self, family: str) -> list[dict[str, str]]:
        if family == "BTC-USD":
            return [
                {
                    "instId": self.btc_put,
                    "fwdPx": "100250.5",
                    # 保证金调整版（不得被使用）
                    "delta": "-0.19",
                    "gamma": "0.00001",
                    "theta": "-10",
                    "vega": "50",
                    # BS 标准希腊值（必须严格取用）
                    "deltaBS": "-0.26",
                    "gammaBS": "0.00003",
                    "thetaBS": "-45.5",
                    "vegaBS": "120.25",
                    "markVol": "0.58",
                    "bidVol": "0.0005",  # <= 0.001 噪点应过滤为 None
                    "askVol": "5.2",  # > 5 噪点应过滤为 None
                },
                {
                    "instId": self.btc_call,
                    "fwdPx": "100250.5",
                    "delta": "0.21",
                    "gamma": "0.00002",
                    "theta": "-15",
                    "vega": "60",
                    "deltaBS": "0.24",
                    "gammaBS": "0.00004",
                    "thetaBS": "-40.0",
                    "vegaBS": "115.0",
                    "markVol": "0.55",
                    "bidVol": "0.53",
                    "askVol": "0.57",
                },
                {
                    "instId": self.btc_short_put,
                    "fwdPx": "100100",
                    "deltaBS": "-0.15",
                    "gammaBS": "0.00002",
                    "thetaBS": "-20",
                    "vegaBS": "30",
                    "markVol": "0.50",
                    "bidVol": "0.001",  # 边界值 0.001 应过滤
                    "askVol": "5.0",  # 边界值 5.0 应保留
                },
            ]
        return [
            {
                "instId": self.eth_put,
                "fwdPx": "3010",
                "delta": "-0.10",
                "deltaBS": "-0.30",
                "gamma": "0.001",
                "gammaBS": "0.002",
                "theta": "-1",
                "thetaBS": "-3.5",
                "vega": "2",
                "vegaBS": "4.5",
                "markVol": "0.62",
                "bidVol": "0.60",
                "askVol": "0.64",
            },
            {
                "instId": self.eth_call,
                "fwdPx": "3010",
                "deltaBS": "0.28",
                "gammaBS": "0.002",
                "thetaBS": "-3.2",
                "vegaBS": "4.4",
                "markVol": "0.61",
                "bidVol": "0.59",
                "askVol": "0.63",
            },
        ]

    def _open_interest(self, family: str) -> list[dict[str, str]]:
        if family == "BTC-USD":
            return [
                {"instId": self.btc_put, "oiCcy": "42.5", "oiUsd": "4250000"},
                {"instId": self.btc_call, "oiCcy": "30.0", "oiUsd": "3000000"},
            ]
        return [
            {"instId": self.eth_put, "oiCcy": "120", "oiUsd": "360000"},
            {"instId": self.eth_call, "oiCcy": "80", "oiUsd": "240000"},
        ]

    async def http(self, req: httpx.Request) -> httpx.Response:
        assert req.url.host == "www.okx.com" and req.method == "GET"
        path = req.url.path.removeprefix("/api/v5/")
        params = dict(req.url.params)
        self.calls[path] += 1
        if self.yield_on_get:
            await asyncio.sleep(0)
        if path in self.http_fail:
            return httpx.Response(503)
        if path in self.bad_code:
            return httpx.Response(200, json={"code": "50011", "msg": "upstream error", "data": []})

        if path in self.override_data:
            data = self.override_data[path]
        elif path == "public/instruments":
            assert params["instType"] == "OPTION"
            data = self.instruments[params["instFamily"]]
        elif path == "market/index-tickers":
            inst_id = params["instId"]
            data = [{"instId": inst_id, "idxPx": self.spots[inst_id], "ts": str(START_MS)}]
        elif path == "market/tickers":
            data = self._tickers(params["instFamily"])
        elif path == "public/mark-price":
            data = self._marks(params["instFamily"])
        elif path == "public/opt-summary":
            data = self._opt_summary(params["instFamily"])
        elif path == "public/open-interest":
            data = self._open_interest(params["instFamily"])
        elif path == "market/books":
            if callable(self.on_books):
                self.on_books(params["instId"])
            if self.empty_books:
                data = []
            else:
                data = [self.books[params["instId"]]]
        else:
            pytest.fail(f"意外 OKX 请求: {path}")
        return httpx.Response(200, json={"code": "0", "msg": "", "data": data})


class BinanceMarket:
    """轻量离线模拟 Binance 期权接口，覆盖 CALL/PUT 与盘口。"""

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()
        self.yield_on_get: bool = False
        expiry_7d = START_MS + 7 * DAY_MS
        self.btc_put = "BTC-261211-90000-P"
        self.btc_call = "BTC-261211-110000-C"
        self.rows = [
            {
                "symbol": self.btc_put,
                "side": "PUT",
                "strikePrice": "90000",
                "expiryDate": expiry_7d,
                "underlying": "BTCUSDT",
                "quoteAsset": "USDT",
                "unit": "1",
                "minQty": "0.01",
                "maxQty": "100",
                "status": "TRADING",
                "filters": [
                    {"filterType": "LOT_SIZE", "stepSize": "0.01"},
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                ],
            },
            {
                "symbol": self.btc_call,
                "side": "CALL",
                "strikePrice": "110000",
                "expiryDate": expiry_7d,
                "underlying": "BTCUSDT",
                "quoteAsset": "USDT",
                "unit": "1",
                "minQty": "0.01",
                "maxQty": "100",
                "status": "TRADING",
                "filters": [
                    {"filterType": "LOT_SIZE", "stepSize": "0.01"},
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                ],
            },
        ]
        self.books: dict[str, dict[str, list[list[str]]]] = {
            self.btc_put: {
                "bids": [["1500", "0.5"], ["1480", "1.0"], ["1450", "2.0"]],
                "asks": [["1520", "0.4"], ["1550", "0.8"], ["1600", "1.5"]],
            },
            self.btc_call: {
                "bids": [["1100", "0.5"], ["1080", "1.5"]],
                "asks": [["1120", "0.6"], ["1150", "1.4"], ["1200", "2.0"]],
            },
        }

    async def http(self, req: httpx.Request) -> httpx.Response:
        assert req.url.host == "eapi.binance.com" and req.method == "GET"
        path = req.url.path.removeprefix("/eapi/v1/")
        params = dict(req.url.params)
        self.calls[path] += 1
        if self.yield_on_get:
            await asyncio.sleep(0)
        if path == "exchangeInfo":
            data = {"optionSymbols": self.rows}
        elif path == "index":
            data = {"indexPrice": "100000", "time": START_MS}
        elif path == "mark":
            data = [
                {
                    "symbol": r["symbol"],
                    "markPrice": "1510" if r["side"] == "PUT" else "1110",
                    "markIV": "0.55",
                    "bidIV": "0.53",
                    "askIV": "0.57",
                    "delta": "-0.25" if r["side"] == "PUT" else "0.24",
                    "theta": "-40",
                    "gamma": "0.00003",
                    "vega": "110",
                }
                for r in self.rows
            ]
        elif path == "ticker":
            data = [
                {
                    "symbol": r["symbol"],
                    "bidPrice": "1500" if r["side"] == "PUT" else "1100",
                    "askPrice": "1520" if r["side"] == "PUT" else "1120",
                    "lastPrice": "1510" if r["side"] == "PUT" else "1110",
                    "volume": "10",
                    "amount": "15000",
                    "tradeCount": 5,
                }
                for r in self.rows
            ]
        elif path == "openInterest":
            data = [
                {"symbol": r["symbol"], "sumOpenInterest": "50", "sumOpenInterestUsd": "5000000"}
                for r in self.rows
            ]
        elif path == "depth":
            data = self.books[params["symbol"]]
        else:
            pytest.fail(f"意外 Binance 请求: {path}")
        return httpx.Response(200, json=data)


@pytest.fixture
async def dual_env():
    okx_market = OKXMarket()
    binance_market = BinanceMarket()

    def clock() -> float:
        return okx_market.seconds

    def wall() -> float:
        return START + okx_market.seconds

    okx_client = httpx.AsyncClient(transport=httpx.MockTransport(okx_market.http))
    binance_client = httpx.AsyncClient(transport=httpx.MockTransport(binance_market.http))
    okx_provider = OKXOptionsProvider(okx_client, clock=clock, wall=wall)
    binance_provider = BinanceOptionsProvider(binance_client, clock=clock, wall=wall)
    service = OptionsPutService(
        OptionsProviderRegistry([binance_provider, okx_provider]),
        clock=clock,
        wall=wall,
    )
    yield okx_market, binance_market, okx_provider, service
    await service.aclose()
    assert okx_client.is_closed
    assert binance_client.is_closed


# ---------------------------------------------------------------------------
# 1. 一期向后兼容锁死
# ---------------------------------------------------------------------------


def test_legacy_positional_instrument_and_quote_defaults():
    inst = Instrument(
        "BTC-261211-90000-P",
        "PUT",
        START_MS + 7 * DAY_MS,
        D("90000"),
        D("1"),
        D("0.01"),
        D("100"),
        D("0.01"),
        D("0.1"),
    )
    assert inst.settlement_type == "linear"
    assert inst.settle_currency == "USDT"
    assert inst.quote_currency == "USDT"
    assert inst.native_tick_size is None

    # 仅传 instrument 的最小位置构造
    minimal_quote = Quote(inst)
    assert minimal_quote.native_bid is None
    assert minimal_quote.native_ask is None
    assert minimal_quote.native_mark is None
    assert minimal_quote.forward_price is None

    # 使用一期全部 17 个位置参数构造 Quote
    full_legacy_quote = Quote(
        inst,
        D("400"),
        D("410"),
        D("405"),
        D("406"),
        0.52,
        0.50,
        0.54,
        -0.24,
        -12.5,
        0.00003,
        95.0,
        20.0,
        8100.0,
        15,
        100.0,
        9_000_000.0,
    )
    assert full_legacy_quote.bid == D("400")
    assert full_legacy_quote.open_interest_usd == 9_000_000.0
    assert full_legacy_quote.native_bid is None
    assert full_legacy_quote.native_ask is None
    assert full_legacy_quote.native_mark is None
    assert full_legacy_quote.forward_price is None


def test_legacy_chain_snapshot_json_unpacks_losslessly():
    legacy_payload = {
        "exchange": "binance",
        "underlying": "BTC",
        "as_of_ms": START_MS,
        "index_price": "98765.4321",
        "index_time_ms": START_MS - 500,
        "quotes": [
            {
                "instrument": {
                    "symbol": "BTC-261211-90000-P",
                    "side": "PUT",
                    "expiry_ms": START_MS + 7 * DAY_MS,
                    "strike": "90000",
                    "unit": "1",
                    "min_qty": "0.01",
                    "max_qty": "100",
                    "step_size": "0.01",
                    "tick_size": "0.1",
                },
                "bid": "400.25",
                "ask": "410.75",
                "last": "405.5",
                "mark": "406.0",
                "mark_iv": 0.52,
                "bid_iv": 0.5,
                "ask_iv": 0.54,
                "delta": -0.24,
                "theta": -12.5,
                "gamma": 0.00003,
                "vega": 95.0,
                "volume": 12.0,
                "amount": 4860.0,
                "trade_count": 7,
                "open_interest": 30.0,
                "open_interest_usd": 2700000.0,
            }
        ],
        "partial_warnings": [],
    }
    blob = compress(json.dumps(legacy_payload).encode("utf-8"), level=1)
    snap = SNAPSHOT.unpack(blob)

    assert snap.exchange == "binance"
    assert snap.index_price == D("98765.4321")
    assert len(snap.quotes) == 1
    q = snap.quotes[0]
    assert q.bid == D("400.25")
    assert q.instrument.settlement_type == "linear"
    assert q.instrument.settle_currency == "USDT"
    assert q.instrument.quote_currency == "USDT"
    assert q.instrument.native_tick_size is None
    assert q.native_bid is None
    assert q.native_ask is None
    assert q.native_mark is None
    assert q.forward_price is None


def test_put_scan_response_and_put_contract_schema_locked():
    assert set(OptionsPutScanResponse.model_fields) == EXPECTED_PUT_SCAN_TOP_KEYS
    assert set(PutContract.model_fields) == EXPECTED_PUT_CONTRACT_KEYS
    assert set(OptionsOrderBookResponse.model_fields) == {
        "exchange",
        "underlying",
        "symbol",
        "as_of_ms",
        "bids",
        "asks",
        "sell_qty",
        "fillable_at_bid1",
        "filled_qty",
        "estimated_fill_vwap",
        "depth_coverage_ratio",
    }

    inst = Instrument(
        "BTC-261211-90000-P",
        "PUT",
        START_MS + 7 * DAY_MS,
        D("90000"),
        D("1"),
        D("0.01"),
        D("100"),
        D("0.01"),
        D("0.1"),
    )
    snap = ChainSnapshot(
        "binance",
        "BTC",
        START_MS,
        D("100000"),
        START_MS,
        (
            Quote(
                inst,
                bid=D("1500"),
                ask=D("1520"),
                mark=D("1510"),
                last=D("1510"),
                mark_iv=0.55,
                bid_iv=0.54,
                ask_iv=0.56,
                delta=-0.25,
                volume=100.0,
            ),
        ),
    )
    resp = build_scan(snap, ScanParams(min_premium_usdt=0), now_ms=START_MS)
    dumped = resp.model_dump(mode="json")
    assert set(dumped.keys()) == EXPECTED_PUT_SCAN_TOP_KEYS
    assert len(dumped["contracts"]) == 1
    assert set(dumped["contracts"][0].keys()) == EXPECTED_PUT_CONTRACT_KEYS


async def test_legacy_depth_rejects_call_and_converts_okx_put_to_usd(dual_env):
    okx_market, _, _, service = dual_env

    # 一期 depth 必须继续拒绝 CALL 合约且不触发上游盘口查询
    with pytest.raises(UnknownContract):
        await service.depth("okx", "BTC", okx_market.btc_call, 10, None)
    with pytest.raises(UnknownContract):
        await service.depth("binance", "BTC", "BTC-261211-110000-C", 10, None)
    assert okx_market.calls["market/books"] == 0

    # OKX PUT 原生币盘口按 index_price=100000 折算回 USDT
    res = await service.depth("okx", "BTC", okx_market.btc_put, 10, D("4"))
    assert res.exchange == "okx"
    assert res.bids == [
        (D("1500"), D("2")),
        (D("1400"), D("3")),
        (D("1300"), D("5")),
    ]
    assert res.asks == [
        (D("1600"), D("4")),
        (D("1700"), D("6")),
        (D("1800"), D("10")),
    ]
    assert res.fillable_at_bid1 is False
    assert res.filled_qty == D("4")
    # 2 张 @ 1500 + 2 张 @ 1400 -> VWAP = 1450 USDT
    assert res.estimated_fill_vwap == D("1450")
    assert res.depth_coverage_ratio == D("1")

    # 缓存内保留的仍是原生报价，后续 radar_depth 复用不会重复乘指数价
    radar = await service.radar_depth(
        "okx", "BTC", okx_market.btc_put, 10, order_side="sell", order_qty=D("4")
    )
    assert okx_market.calls["market/books"] == 1
    assert radar.bids[0].native_price == D("0.015")
    assert radar.bids[0].price_usd == D("1500")
    assert radar.estimated_fill_vwap_native == D("0.0145")
    assert radar.estimated_fill_vwap_usd == D("1450")


# ---------------------------------------------------------------------------
# 2. common.py 数值与公式测试
# ---------------------------------------------------------------------------


def test_resolve_fee_schedule_defaults_and_overrides():
    assert resolve_fee_schedule("binance") == (D("0.00024"), D("0.10"))
    assert resolve_fee_schedule("BINANCE") == (D("0.00024"), D("0.10"))
    assert resolve_fee_schedule("okx") == (D("0.0003"), D("0.125"))
    assert resolve_fee_schedule("OKX") == (D("0.0003"), D("0.125"))
    # 单侧和零值覆盖
    assert resolve_fee_schedule("binance", fee_rate=D("0.0001")) == (D("0.0001"), D("0.10"))
    assert resolve_fee_schedule("okx", fee_cap_ratio=D("0.08")) == (D("0.0003"), D("0.08"))
    assert resolve_fee_schedule("okx", fee_rate=D("0"), fee_cap_ratio=D("0")) == (D("0"), D("0"))
    with pytest.raises(KeyError):
        resolve_fee_schedule("deribit")


def test_calc_open_fee_linear_inverse_cap_and_boundaries():
    # 正向线性：未触发封顶
    fee_usd, fee_native, capped, drag = calc_open_fee(
        spot=D("100000"),
        unit=D("1"),
        price_usd=D("400"),
        fee_rate=D("0.00024"),
        fee_cap_ratio=D("0.10"),
        settlement_type="linear",
    )
    assert fee_usd == D("24")
    assert fee_native is None
    assert capped is False
    assert drag == D("6")

    # 正向线性：触发封顶
    fee_usd, fee_native, capped, drag = calc_open_fee(
        spot=D("100000"),
        unit=D("0.5"),
        price_usd=D("100"),
        fee_rate=D("0.00024"),
        fee_cap_ratio=D("0.10"),
        settlement_type="linear",
    )
    assert fee_usd == D("5")
    assert fee_native is None
    assert capped is True
    assert drag == D("10")

    # 正向线性：恰好等于封顶不算触发封顶（nominal > cap 为 False）
    fee_usd, _, capped, _ = calc_open_fee(
        spot=D("100000"),
        unit=D("1"),
        price_usd=D("240"),
        fee_rate=D("0.00024"),
        fee_cap_ratio=D("0.10"),
        settlement_type="linear",
    )
    assert fee_usd == D("24")
    assert capped is False

    # 反向币本位：未触发封顶，校验 fee_native * spot == fee_usd
    spot = D("100000")
    fee_usd, fee_native, capped, drag = calc_open_fee(
        spot=spot,
        unit=D("0.01"),
        price_usd=D("500"),
        fee_rate=D("0.0003"),
        fee_cap_ratio=D("0.125"),
        settlement_type="inverse",
        native_price=D("0.005"),
    )
    assert fee_native == D("0.000003")
    assert fee_usd == D("0.3")
    assert fee_native * spot == fee_usd
    assert capped is False
    assert drag == D("6")

    # 反向币本位：触发封顶，校验 fee_native * spot == fee_usd
    fee_usd, fee_native, capped, drag = calc_open_fee(
        spot=spot,
        unit=D("0.01"),
        price_usd=D("100"),
        fee_rate=D("0.0003"),
        fee_cap_ratio=D("0.125"),
        settlement_type="inverse",
        native_price=D("0.001"),
    )
    assert fee_native == D("0.00000125")
    assert fee_usd == D("0.125")
    assert fee_native * spot == fee_usd
    assert capped is True
    assert drag == D("12.5")

    # 反向币本位缺少 native_price 时按 price_usd / spot 推算原生价，保持原生费率口径
    inferred_usd, inferred_native, inferred_capped, inferred_drag = calc_open_fee(
        spot=spot,
        unit=D("0.01"),
        price_usd=D("500"),
        fee_rate=D("0.0003"),
        fee_cap_ratio=D("0.125"),
        settlement_type="inverse",
        native_price=None,
    )
    assert inferred_native == D("0.000003")
    assert inferred_usd == D("0.3")
    assert inferred_capped is False
    assert inferred_drag == D("6")

    inferred_cap_usd, inferred_cap_native, inferred_cap_flag, inferred_cap_drag = calc_open_fee(
        spot=spot,
        unit=D("0.01"),
        price_usd=D("100"),
        fee_rate=D("0.0003"),
        fee_cap_ratio=D("0.125"),
        settlement_type="inverse",
        native_price=D("0"),
    )
    assert inferred_cap_native == D("0.00000125")
    assert inferred_cap_usd == D("0.125")
    assert inferred_cap_flag is True
    assert inferred_cap_drag == D("12.5")

    # spot <= 0 或 unit <= 0 守卫（含反向带有效 native_price）
    for bad_spot, bad_unit in [(D("0"), D("0.01")), (D("-100"), D("0.01")), (spot, D("0")), (spot, D("-1"))]:
        assert calc_open_fee(
            spot=bad_spot,
            unit=bad_unit,
            price_usd=D("500"),
            fee_rate=D("0.0003"),
            fee_cap_ratio=D("0.125"),
            settlement_type="inverse",
            native_price=D("0.005"),
        ) == (D("0"), None, False, D("0"))

    # price_usd <= 0 边界（含反向缺少正原生价的边界）
    for bad_price in (D("0"), D("-10")):
        assert calc_open_fee(
            spot=spot,
            unit=D("1"),
            price_usd=bad_price,
            fee_rate=D("0.00024"),
            fee_cap_ratio=D("0.10"),
        ) == (D("0"), None, False, D("0"))
        assert calc_open_fee(
            spot=spot,
            unit=D("0.01"),
            price_usd=bad_price,
            fee_rate=D("0.0003"),
            fee_cap_ratio=D("0.125"),
            settlement_type="inverse",
            native_price=D("0"),
        ) == (D("0"), None, False, D("0"))


def test_floor_step_qty_and_round_to_tick_boundaries():
    # floor_step_qty 常规、最小张数截断、最大张数上限、高精度与非正入参
    assert floor_step_qty(D("59.999999999999"), D("20"), D("0.01"), D("0.01"), D("100")) == D(
        "2.99"
    )
    assert floor_step_qty(D("19.99"), D("20"), D("0.1"), D("1"), D("100")) == D("0")
    assert floor_step_qty(D("10000"), D("10"), D("0.1"), D("0.1"), D("1.25")) == D("1.2")
    assert floor_step_qty(D("0"), D("10"), D("0.1"), D("0.1"), D("10")) == D("0")
    assert floor_step_qty(D("100"), D("-1"), D("0.1"), D("0.1"), D("10")) == D("0")
    assert floor_step_qty(D("100"), D("10"), D("0"), D("0.1"), D("10")) == D("0")

    # round_to_tick down / up / 归零边界 / 非法输入
    assert round_to_tick(D("10.5"), D("0.5"), direction="down") == D("10.5")
    assert round_to_tick(D("10.79"), D("0.5"), direction="down") == D("10.5")
    assert round_to_tick(D("0.49"), D("0.5"), direction="down") is None  # 归零保护
    assert round_to_tick(D("10.5"), D("0.5"), direction="up") == D("10.5")
    assert round_to_tick(D("10.01"), D("0.5"), direction="up") == D("10.5")
    assert round_to_tick(D("0.01"), D("0.5"), direction="up") == D("0.5")
    assert round_to_tick(None, D("0.5")) is None
    assert round_to_tick(D("10"), None) is None
    assert round_to_tick(D("0"), D("0.5"), direction="up") is None
    assert round_to_tick(D("10"), D("0"), direction="down") is None


def test_parse_int_and_parse_iv_pct_and_iv_boundaries():
    assert parse_int(True) is None
    assert parse_int(False) is None
    assert parse_int(None) is None
    assert parse_int("123") == 123
    assert parse_int("123.0") == 123
    assert parse_int("123.5") is None
    assert parse_int("NaN") is None

    assert parse_iv_pct("55.5") == pytest.approx(0.555)
    assert parse_iv_pct("0.11") == pytest.approx(0.0011)
    assert parse_iv_pct("500") == pytest.approx(5.0)
    assert parse_iv_pct("0.1") is None
    assert parse_iv_pct("500.01") is None
    assert parse_iv_pct("-5") is None
    assert parse_iv_pct("NaN") is None

    assert parse_iv("0.001") is None
    assert parse_iv("0.0011") == pytest.approx(0.0011)
    assert parse_iv("5") == pytest.approx(5.0)
    assert parse_iv("5.001") is None


def test_interpolate_atm_iv_30d_total_variance_dedup_and_fallbacks():
    # 总方差线性插值：20D IV=0.6 与 40D IV=0.8 夹 30D
    iv30, interpolated = interpolate_atm_iv_30d([(20.0, 0.6, True), (40.0, 0.8, True)])
    expected = sqrt((0.36 * 20 + 0.64 * 40) / 2 / 30)
    assert interpolated is True
    assert iv30 == pytest.approx(expected)

    # 精确命中 30D（实测值不标为插值，含普通期限精确 30D 优先于单侧主要期限）
    exact_iv, exact_flag = interpolate_atm_iv_30d(
        [(14.0, 0.5, True), (30.0, 0.63, True), (60.0, 0.7, True)]
    )
    assert exact_flag is False
    assert exact_iv == pytest.approx(0.63)

    daily_exact_iv, daily_exact_flag = interpolate_atm_iv_30d(
        [(7.0, 0.5, True), (30.0, 0.61, False)]
    )
    assert daily_exact_flag is False
    assert daily_exact_iv == pytest.approx(0.61)

    # 主要到期日无法夹住 30D 时，回退用全量期限夹住 30D 插值
    mixed_iv, mixed_flag = interpolate_atm_iv_30d([(20.0, 0.6, True), (40.0, 0.8, False)])
    assert mixed_flag is True
    assert mixed_iv == pytest.approx(expected)

    # 主要到期日可夹住 30D 时，优先使用主要到期日而非更近的普通到期日
    major_pref_iv, major_pref_flag = interpolate_atm_iv_30d(
        [(20.0, 0.6, True), (29.0, 0.9, False), (31.0, 0.9, False), (40.0, 0.8, True)]
    )
    assert major_pref_flag is True
    assert major_pref_iv == pytest.approx(expected)

    # 重复 DTE 聚合（均值且不除零）
    dedup_iv, dedup_flag = interpolate_atm_iv_30d(
        [
            (20.0, 0.5, True),
            (20.0, 0.7, False),
            (40.0, 0.7, True),
            (40.0, 0.9, True),
        ]
    )
    assert dedup_flag is True
    assert dedup_iv == pytest.approx(expected)

    # 仅存在重复单侧 DTE 不除零且回退
    single_dte_iv, single_dte_flag = interpolate_atm_iv_30d(
        [(21.0, 0.5, True), (21.0, 0.7, True)]
    )
    assert single_dte_flag is False
    assert single_dte_iv == pytest.approx(0.6)

    # 仅左侧或仅右侧：回退最近期限且 is_interpolated=False
    left_iv, left_flag = interpolate_atm_iv_30d([(7.0, 0.5, True), (21.0, 0.62, True)])
    assert left_flag is False
    assert left_iv == pytest.approx(0.62)

    right_iv, right_flag = interpolate_atm_iv_30d([(45.0, 0.71, True), (60.0, 0.8, True)])
    assert right_flag is False
    assert right_iv == pytest.approx(0.71)

    # 全部无效或空输入
    assert interpolate_atm_iv_30d([]) == (None, False)
    assert interpolate_atm_iv_30d([(0.0, 0.5, True), (20.0, nan, True), (40.0, -0.2, True)]) == (
        None,
        False,
    )


def test_bs_option_price_parity_expiry_and_invalid_inputs():
    # Put-Call Parity (r = 0): C - P == S - K
    for spot, strike, t_years, sigma in [
        (100.0, 100.0, 30 / 365, 0.6),
        (100000.0, 90000.0, 14 / 365, 0.55),
        (95000.0, 110000.0, 90 / 365, 0.75),
    ]:
        call = bs_option_price("CALL", spot, strike, t_years, sigma)
        put = bs_option_price("PUT", spot, strike, t_years, sigma)
        assert call is not None and put is not None
        assert call - put == pytest.approx(spot - strike, abs=1e-9)

    # T <= 0 返回确定性内在值（即使 sigma == 0）
    assert bs_option_price("CALL", 110.0, 100.0, 0.0, 0.5) == pytest.approx(10.0)
    assert bs_option_price("CALL", 110.0, 100.0, 0.0, 0.0) == pytest.approx(10.0)
    assert bs_option_price("CALL", 90.0, 100.0, -0.5, 0.5) == pytest.approx(0.0)
    assert bs_option_price("PUT", 90.0, 100.0, 0.0, 0.0) == pytest.approx(10.0)
    assert bs_option_price("PUT", 110.0, 100.0, -1.0, 0.5) == pytest.approx(0.0)

    # sigma == 0 或极小有效波动率 vol <= 1e-12 返回确定性内在值（不除零）
    assert bs_option_price("CALL", 110.0, 100.0, 0.5, 0.0) == pytest.approx(10.0)
    assert bs_option_price("PUT", 100.0, 100.0, 0.5, 0.0) == pytest.approx(0.0)
    assert bs_option_price("PUT", 90.0, 100.0, 1e-20, 1e-5) == pytest.approx(10.0)
    assert bs_option_price("CALL", 90.0, 100.0, 1.0, 1e-13) == pytest.approx(0.0)

    # 深度虚值尾部使用 erfc 保持正值，避免 (1 + erf) 浮点抵消归零
    deep_otm_call = bs_option_price("CALL", 100.0, 1000.0, 0.25, 0.5)
    deep_otm_put = bs_option_price("PUT", 1000.0, 100.0, 0.25, 0.5)
    assert deep_otm_call is not None and deep_otm_call > 0.0
    assert deep_otm_put is not None and deep_otm_put > 0.0

    # 非法入参返回 None
    for args in [
        ("CALL", 0.0, 100.0, 0.5, 0.5),
        ("CALL", -100.0, 100.0, 0.5, 0.5),
        ("PUT", 100.0, 0.0, 0.5, 0.5),
        ("PUT", 100.0, 100.0, 0.5, -0.1),
        ("CALL", nan, 100.0, 0.5, 0.5),
        ("CALL", 100.0, inf, 0.5, 0.5),
        ("PUT", 100.0, 100.0, nan, 0.5),
        ("PUT", 100.0, 100.0, 0.5, inf),
        ("PUT", 100.0, 100.0, 0.5, nan),
    ]:
        assert bs_option_price(*args) is None


# ---------------------------------------------------------------------------
# 3. OKXOptionsProvider 测试
# ---------------------------------------------------------------------------


async def test_okx_provider_filters_normalizes_greeks_and_iv_noise(dual_env):
    okx_market, _, provider, _ = dual_env

    btc_snap = await provider.fetch_snapshot("BTC")
    assert btc_snap.exchange == "okx"
    assert btc_snap.underlying == "BTC"
    assert btc_snap.index_price == D("100000")
    assert btc_snap.index_time_ms == START_MS
    assert btc_snap.partial_warnings == ()

    # BTC-USD_UM、suspend、已到期/恰好到期合约均已被过滤
    symbols = {q.instrument.symbol for q in btc_snap.quotes}
    assert symbols == {okx_market.btc_put, okx_market.btc_call, okx_market.btc_short_put}

    by_symbol = {q.instrument.symbol: q for q in btc_snap.quotes}
    put_q = by_symbol[okx_market.btc_put]
    assert put_q.instrument.unit == D("0.01")
    assert put_q.instrument.settlement_type == "inverse"
    assert put_q.instrument.settle_currency == "BTC"
    assert put_q.instrument.quote_currency == "BTC"
    assert put_q.instrument.native_tick_size == D("0.0005")

    # 折 USD 与原生币报价保留
    assert put_q.bid == D("1500")
    assert put_q.ask == D("1600")
    assert put_q.last == D("1550")
    assert put_q.mark == D("1520")
    assert put_q.native_bid == D("0.015")
    assert put_q.native_ask == D("0.016")
    assert put_q.native_mark == D("0.0152")
    assert put_q.forward_price == D("100250.5")
    assert put_q.volume == pytest.approx(12.5)
    assert put_q.amount == pytest.approx(1_250_000.0)
    assert put_q.open_interest == pytest.approx(42.5)
    assert put_q.open_interest_usd == pytest.approx(4_250_000.0)

    # 严格取 deltaBS/gammaBS/thetaBS/vegaBS（非保证金调整版 delta/theta）
    assert put_q.delta == pytest.approx(-0.26)
    assert put_q.gamma == pytest.approx(0.00003)
    assert put_q.theta == pytest.approx(-45.5)
    assert put_q.vega == pytest.approx(120.25)

    # IV 噪点过滤
    assert put_q.mark_iv == pytest.approx(0.58)
    assert put_q.bid_iv is None
    assert put_q.ask_iv is None
    short_q = by_symbol[okx_market.btc_short_put]
    assert short_q.instrument.unit == D("0.02")  # ctVal(0.01) * ctMult(2)
    assert short_q.bid_iv is None  # 0.001 边界被过滤
    assert short_q.ask_iv == pytest.approx(5.0)  # 5.0 边界保留

    # ETH unit = ctVal(0.1) * ctMult(1) = 0.1
    eth_snap = await provider.fetch_snapshot("ETH")
    eth_put = next(q for q in eth_snap.quotes if q.instrument.symbol == okx_market.eth_put)
    assert eth_put.instrument.unit == D("0.1")
    assert eth_put.instrument.settle_currency == "ETH"
    assert eth_put.bid == D("120")
    assert eth_put.native_bid == D("0.04")
    assert eth_put.delta == pytest.approx(-0.30)


async def test_okx_tiered_cache_ttls_and_expiry_recheck(dual_env):
    okx_market, _, _, service = dual_env

    # t=0: 首次拉取（instruments=1, oi=1, tickers=1）
    snap0, stale0 = await service.get_chain("okx", "BTC")
    assert not stale0 and len(snap0.quotes) == 3
    assert (
        okx_market.calls["public/instruments"],
        okx_market.calls["public/open-interest"],
        okx_market.calls["market/tickers"],
    ) == (1, 1, 1)

    # t=11.9: market 12s 缓存命中，全部不触发外呼
    okx_market.seconds = 11.9
    await service.get_chain("okx", "BTC")
    assert (
        okx_market.calls["public/instruments"],
        okx_market.calls["public/open-interest"],
        okx_market.calls["market/tickers"],
    ) == (1, 1, 1)

    # t=12: market 刷新，但 instruments(300s) 与 open-interest(90s) 仍命中缓存
    okx_market.seconds = 12.0
    await service.get_chain("okx", "BTC")
    assert (
        okx_market.calls["public/instruments"],
        okx_market.calls["public/open-interest"],
        okx_market.calls["market/tickers"],
    ) == (1, 1, 2)

    # t=55: instruments 仍走缓存，但短合约（50s 到期）在解包时被动态剔除
    okx_market.seconds = 55.0
    snap55, _ = await service.get_chain("okx", "BTC")
    assert {q.instrument.symbol for q in snap55.quotes} == {
        okx_market.btc_put,
        okx_market.btc_call,
    }
    assert (
        okx_market.calls["public/instruments"],
        okx_market.calls["public/open-interest"],
        okx_market.calls["market/tickers"],
    ) == (1, 1, 3)

    # t=90: open-interest 90s 过期刷新，instruments 仍复用
    okx_market.seconds = 90.0
    await service.get_chain("okx", "BTC")
    assert (
        okx_market.calls["public/instruments"],
        okx_market.calls["public/open-interest"],
        okx_market.calls["market/tickers"],
    ) == (1, 2, 4)

    # t=300: instruments 300s 过期刷新，open-interest 再次刷新
    okx_market.seconds = 300.0
    await service.get_chain("okx", "BTC")
    assert (
        okx_market.calls["public/instruments"],
        okx_market.calls["public/open-interest"],
        okx_market.calls["market/tickers"],
    ) == (2, 3, 5)


async def test_okx_open_interest_degrades_with_warning_and_nonzero_code_raises(dual_env):
    okx_market, _, provider, _ = dual_env

    # open-interest 返回 code != "0" 时局部降级为 warning，不中断快照
    okx_market.bad_code.add("public/open-interest")
    snap = await provider.fetch_snapshot("BTC")
    assert snap.partial_warnings == ("OKX BTC 持仓量不可用",)
    assert all(q.open_interest is None and q.open_interest_usd is None for q in snap.quotes)

    # open-interest 返回 HTTP 503 时同样局部降级
    okx_market.bad_code.clear()
    okx_market.http_fail.add("public/open-interest")
    snap_http = await provider.fetch_snapshot("ETH")
    assert snap_http.partial_warnings == ("OKX ETH 持仓量不可用",)
    assert all(q.open_interest is None for q in snap_http.quotes)
    okx_market.http_fail.clear()

    # 关键接口 code != "0" 必须抛出 OptionsUpstreamError
    provider._info.clear()
    okx_market.bad_code.add("public/instruments")
    with pytest.raises(OptionsUpstreamError):
        await provider.fetch_snapshot("BTC")
    okx_market.bad_code.clear()

    for endpoint in (
        "market/index-tickers",
        "market/tickers",
        "public/mark-price",
        "public/opt-summary",
    ):
        okx_market.bad_code.add(endpoint)
        with pytest.raises(OptionsUpstreamError):
            await provider.fetch_snapshot("BTC")
        okx_market.bad_code.clear()

    okx_market.bad_code.add("market/books")
    with pytest.raises(OptionsUpstreamError):
        await provider.fetch_depth(okx_market.btc_put, 5)
    okx_market.bad_code.clear()


async def test_okx_fetch_depth_merges_duplicates_sorts_and_trims(dual_env):
    okx_market, _, provider, _ = dual_env
    okx_market.books[okx_market.btc_put] = {
        "ts": str(START_MS + 777),
        "bids": [
            ["0.012", "4", "0", "1"],
            ["0.015", "2", "0", "1"],
            ["0.0150", "3.5", "0", "2"],
            ["0.014", "1", "0", "1"],
            ["0", "9", "0", "1"],  # 非正价忽略
            ["0.020", "0", "0", "1"],  # 非正量忽略
        ],
        "asks": [
            ["0.019", "6", "0", "1"],
            ["0.016", "1.5", "0", "1"],
            ["0.0160", "2.5", "0", "1"],
            ["0.017", "5", "0", "1"],
        ],
    }

    book = await provider.fetch_depth(okx_market.btc_put, limit=2)
    assert book.as_of_ms == START_MS + 777
    # bids 聚合并按价格降序裁切前 2 档
    assert book.bids == ((D("0.015"), D("5.5")), (D("0.014"), D("1")))
    # asks 聚合并按价格升序裁切前 2 档
    assert book.asks == ((D("0.016"), D("4.0")), (D("0.017"), D("5")))

    # 空盘口返回抛 OptionsUpstreamError
    okx_market.empty_books = True
    with pytest.raises(OptionsUpstreamError):
        await provider.fetch_depth(okx_market.btc_put, limit=2)


# ---------------------------------------------------------------------------
# 4. OptionsPutService.get_chain 与 radar_depth 测试
# ---------------------------------------------------------------------------


async def test_get_chain_single_flight_shared_cache_and_stale_fallback(dual_env):
    okx_market, binance_market, _, service = dual_env
    okx_market.yield_on_get = True
    binance_market.yield_on_get = True

    # 并发 10 路 get_chain("okx", "BTC") 共享单飞，只调用上游一次
    results = await asyncio.gather(*(service.get_chain("okx", "BTC") for _ in range(10)))
    assert len(results) == 10
    assert all(not stale for _, stale in results)
    assert len({snap.as_of_ms for snap, _ in results}) == 1
    assert okx_market.calls["market/tickers"] == 1

    # 同 TTL 内串行调用 get_chain 与 scan 共享缓存（Binance 同样单飞共享）
    b_snaps = await asyncio.gather(
        service.get_chain("binance", "BTC"),
        service.get_chain("binance", "BTC"),
        service.scan(ScanParams(exchange="binance", underlying="BTC", min_premium_usdt=0)),
    )
    assert b_snaps[0][1] is False and b_snaps[1][1] is False
    assert binance_market.calls["ticker"] == 1

    # 3 秒冷却期内 force=True 不重拉，3 秒后重拉
    okx_market.seconds = 2.9
    await service.get_chain("okx", "BTC", force=True)
    assert okx_market.calls["market/tickers"] == 1
    okx_market.seconds = 3.0
    await service.get_chain("okx", "BTC", force=True)
    assert okx_market.calls["market/tickers"] == 2

    # 刷新失败且仍在 60s 旧快照窗口内，返回 stale=True
    okx_market.seconds = 20.0
    okx_market.http_fail.add("market/tickers")
    stale_snap, is_stale = await service.get_chain("okx", "BTC")
    assert is_stale is True
    assert stale_snap.exchange == "okx"


async def test_radar_depth_binance_and_okx_call_put_buy_and_sell(dual_env):
    okx_market, binance_market, _, service = dual_env

    # 1) OKX PUT + order_side="sell" 跨档成交（扫 bids: 0.015x2, 0.014x3, 0.013x5）
    okx_put_sell = await service.radar_depth(
        "okx", "BTC", okx_market.btc_put, 10, order_side="sell", order_qty=D("4")
    )
    assert okx_put_sell.exchange == "okx"
    assert okx_put_sell.side == "PUT"
    assert okx_put_sell.settlement_type == "inverse"
    assert okx_put_sell.quote_currency == "BTC"
    assert okx_put_sell.unit == D("0.01")
    assert okx_put_sell.fillable_at_top is False
    assert okx_put_sell.filled_qty == D("4")
    assert okx_put_sell.remaining_qty == D("0")
    assert okx_put_sell.covered_underlying_qty == D("0.04")
    assert okx_put_sell.estimated_fill_vwap_native == D("0.0145")
    assert okx_put_sell.estimated_fill_vwap_usd == D("1450")
    assert okx_put_sell.depth_coverage_ratio == D("1")
    # 首档 notional 核验：0.015 BTC * 2 张 * 0.01 BTC/张 = 0.0003 BTC = 30 USD
    assert okx_put_sell.bids[0].covered_underlying_qty == D("0.02")
    assert okx_put_sell.bids[0].native_notional == D("0.0003")
    assert okx_put_sell.bids[0].usd_notional == D("30")
    assert len(okx_put_sell.notes) == 1
    assert "BTC" in okx_put_sell.notes[0] and "0.01" in okx_put_sell.notes[0]

    # 2) OKX CALL + order_side="buy" 部分成交（扫 asks: 0.012x2, 0.013x4, 0.014x6 -> 总 12 张）
    okx_call_buy = await service.radar_depth(
        "okx", "BTC", okx_market.btc_call, 10, order_side="buy", order_qty=D("15")
    )
    assert okx_call_buy.side == "CALL"
    assert okx_call_buy.order_side == "buy"
    assert okx_call_buy.fillable_at_top is False
    assert okx_call_buy.filled_qty == D("12")
    assert okx_call_buy.remaining_qty == D("3")
    assert okx_call_buy.covered_underlying_qty == D("0.12")
    with localcontext(prec=128):
        expected_vwap_native = (D("0.012") * 2 + D("0.013") * 4 + D("0.014") * 6) / D("12")
        expected_vwap_usd = expected_vwap_native * D("100000")
    assert okx_call_buy.estimated_fill_vwap_native == expected_vwap_native
    assert okx_call_buy.estimated_fill_vwap_usd == expected_vwap_usd
    assert okx_call_buy.depth_coverage_ratio == D("12") / D("15")
    assert okx_call_buy.notes

    # 3) Binance CALL + order_side="buy" 顶档完全成交（扫 asks: 1120x0.6）
    bn_call_buy = await service.radar_depth(
        "binance", "BTC", binance_market.btc_call, 10, order_side="buy", order_qty=D("0.5")
    )
    assert bn_call_buy.exchange == "binance"
    assert bn_call_buy.side == "CALL"
    assert bn_call_buy.settlement_type == "linear"
    assert bn_call_buy.quote_currency == "USDT"
    assert bn_call_buy.notes == []
    assert bn_call_buy.fillable_at_top is True
    assert bn_call_buy.filled_qty == D("0.5")
    assert bn_call_buy.remaining_qty == D("0")
    assert bn_call_buy.covered_underlying_qty == D("0.5")
    assert bn_call_buy.estimated_fill_vwap_usd == D("1120")
    assert bn_call_buy.estimated_fill_vwap_native == D("1120")
    assert bn_call_buy.depth_coverage_ratio == D("1")

    # 4) Binance PUT + order_side="sell" 跨档成交（扫 bids: 1500x0.5, 1480x1.0）
    bn_put_sell = await service.radar_depth(
        "binance", "BTC", binance_market.btc_put, 10, order_side="sell", order_qty=D("1.0")
    )
    assert bn_put_sell.side == "PUT"
    assert bn_put_sell.fillable_at_top is False
    assert bn_put_sell.filled_qty == D("1.0")
    assert bn_put_sell.remaining_qty == D("0")
    assert bn_put_sell.estimated_fill_vwap_usd == D("1490")
    assert bn_put_sell.estimated_fill_vwap_native == D("1490")

    # 5) order_qty=None 时不计算吃单估算
    no_qty = await service.radar_depth("binance", "BTC", binance_market.btc_put, 10)
    assert no_qty.fillable_at_top is None
    assert no_qty.filled_qty is None
    assert no_qty.remaining_qty is None
    assert no_qty.covered_underlying_qty is None
    assert no_qty.estimated_fill_vwap_usd is None
    assert no_qty.estimated_fill_vwap_native is None
    assert no_qty.depth_coverage_ratio is None


async def test_radar_depth_reuses_deeper_cached_book_and_validates_inputs(dual_env):
    okx_market, _, _, service = dual_env
    # 准备 15 档深度，便于验证 limit=20 -> limit=10 裁切复用
    okx_market.books[okx_market.btc_put] = {
        "ts": str(START_MS + 999),
        "bids": [[f"{0.020 - idx * 0.0005:.4f}", "2", "0", "1"] for idx in range(15)],
        "asks": [[f"{0.021 + idx * 0.0005:.4f}", "2", "0", "1"] for idx in range(15)],
    }

    # 先查 limit=20（外呼 +1）
    deep = await service.radar_depth("okx", "BTC", okx_market.btc_put, 20)
    assert len(deep.bids) == 15 and len(deep.asks) == 15
    assert okx_market.calls["market/books"] == 1

    # 5s 内查更浅 limit=10 -> 直接裁切复用，不增加外呼
    okx_market.seconds = 2.0
    shallow = await service.radar_depth(
        "okx", "BTC", okx_market.btc_put, 10, order_side="sell", order_qty=D("4")
    )
    assert len(shallow.bids) == 10 and len(shallow.asks) == 10
    assert shallow.bids == deep.bids[:10]
    assert shallow.asks == deep.asks[:10]
    assert okx_market.calls["market/books"] == 1

    # 查更深 limit=25 -> 必须重新外呼（外呼 +1）
    deeper = await service.radar_depth("okx", "BTC", okx_market.btc_put, 25)
    assert len(deeper.bids) == 15
    assert okx_market.calls["market/books"] == 2

    # 再查 limit=5 -> 命中最新缓存（外呼仍为 2）
    tiny = await service.radar_depth("okx", "BTC", okx_market.btc_put, 5)
    assert len(tiny.bids) == 5 and len(tiny.asks) == 5
    assert okx_market.calls["market/books"] == 2

    # 超过 5s TTL 后失效重拉（外呼 +1）
    okx_market.seconds = 8.0
    await service.radar_depth("okx", "BTC", okx_market.btc_put, 5)
    assert okx_market.calls["market/books"] == 3

    # 非法入参与未知合约校验（不增加盘口外呼）
    for kwargs in [
        {"limit": 0},
        {"limit": -5},
        {"limit": 5, "order_side": "invalid"},
        {"limit": 5, "order_qty": D("0")},
        {"limit": 5, "order_qty": D("-1")},
        {"limit": 5, "order_qty": D("NaN")},
    ]:
        with pytest.raises(ValueError):
            await service.radar_depth("okx", "BTC", okx_market.btc_put, **kwargs)

    with pytest.raises(UnknownContract):
        await service.radar_depth("okx", "BTC", "BTC-USD-261211-999999-P", 5)

    assert okx_market.calls["market/books"] == 3


# ---------------------------------------------------------------------------
# 5. WP-A 审查修复回归测试（OKX 边界防错、损坏缓存恢复、depth 校验与到期复核）
# ---------------------------------------------------------------------------


async def test_okx_malformed_rows_index_exact_match_and_outer_wrapping(dual_env):
    okx_market, _, provider, service = dual_env

    # 1) _by_symbol 忽略非字符串 instId（如 list / int / None / 空串），不抛 TypeError
    okx_market.override_data["market/tickers"] = [
        {"instId": ["bad"], "bidPx": "0.02"},
        {"instId": 123, "bidPx": "0.02"},
        {"instId": None, "bidPx": "0.02"},
        {"instId": "", "bidPx": "0.02"},
        *okx_market._tickers("BTC-USD"),
    ]
    # 2) _open_interest 逐行安全读取：单行缺/坏 instId 或坏数值跳过并记局部告警，其余有效 OI 保留
    okx_market.override_data["public/open-interest"] = [
        {"oiCcy": "99", "oiUsd": "9900000"},
        {"instId": ["bad"], "oiCcy": "1", "oiUsd": "100000"},
        {"instId": okx_market.btc_put, "oiCcy": "42.5", "oiUsd": "4250000"},
        {"instId": okx_market.btc_call, "oiCcy": "bad", "oiUsd": "bad"},
    ]
    snap = await provider.fetch_snapshot("BTC")
    by_sym = {q.instrument.symbol: q for q in snap.quotes}
    assert by_sym[okx_market.btc_put].bid == D("1500")
    assert by_sym[okx_market.btc_put].open_interest == pytest.approx(42.5)
    assert by_sym[okx_market.btc_call].open_interest is None
    assert len(snap.partial_warnings) == 1 and "3" in snap.partial_warnings[0]

    # 90s 缓存命中时保留局部告警不丢失
    snap_cached = await provider.fetch_snapshot("BTC")
    assert snap_cached.partial_warnings == snap.partial_warnings
    assert okx_market.calls["public/open-interest"] == 1

    # 全部 OI 行损坏时不缓存空字典，降级为不可用告警
    okx_market.seconds = 91.0
    okx_market.override_data["public/open-interest"] = [{"oiCcy": "1", "oiUsd": "1"}]
    snap_all_bad = await provider.fetch_snapshot("BTC")
    assert snap_all_bad.partial_warnings == ("OKX BTC 持仓量不可用",)
    okx_market.override_data.clear()

    # 3) 指数行严格精确匹配 r.get("instId") == family（缺 instId 或错标的均报错）
    okx_market.override_data["market/index-tickers"] = [{"idxPx": "100000", "ts": str(START_MS)}]
    with pytest.raises(OptionsUpstreamError, match="指数价无效"):
        await provider.fetch_snapshot("BTC")

    okx_market.override_data["market/index-tickers"] = [
        {"instId": "ETH-USD", "idxPx": "3000", "ts": str(START_MS)}
    ]
    with pytest.raises(OptionsUpstreamError, match="指数价无效"):
        await provider.fetch_snapshot("BTC")
    okx_market.override_data.clear()

    # 4) fetch_snapshot 外层异常包装：意外 TypeError/AttributeError 转为 OptionsUpstreamError 并触发 stale 降级
    okx_market.seconds = 0.0
    fresh, stale = await service.get_chain("okx", "BTC")
    assert not stale
    okx_market.seconds = 20.0
    orig_snapshot = provider._snapshot

    async def boom(_underlying: str):
        raise AttributeError("unexpected payload shape")

    provider._snapshot = boom  # type: ignore[method-assign]
    try:
        with pytest.raises(OptionsUpstreamError, match="OKX 快照字段无效"):
            await provider.fetch_snapshot("BTC")
        fallback, is_stale = await service.get_chain("okx", "BTC")
        assert is_stale is True
        assert fallback.as_of_ms == fresh.as_of_ms
    finally:
        provider._snapshot = orig_snapshot  # type: ignore[method-assign]


async def test_okx_levels_rejects_unparseable_nonempty_side_but_allows_empty(dual_env):
    okx_market, _, provider, _ = dual_env

    # 明确空侧允许正常返回空元组
    okx_market.books[okx_market.btc_put] = {
        "ts": str(START_MS + 100),
        "bids": [],
        "asks": [["0.016", "4", "0", "1"]],
    }
    book = await provider.fetch_depth(okx_market.btc_put, limit=5)
    assert book.bids == () and book.asks == ((D("0.016"), D("4")),)

    # 非空侧全部解析失败必须抛 OptionsUpstreamError，防止坏数据当作空盘口缓存
    okx_market.books[okx_market.btc_put] = {
        "ts": str(START_MS + 200),
        "bids": [["bad", "1"], ["0", "2"], "not-a-list"],
        "asks": [["0.016", "4", "0", "1"]],
    }
    with pytest.raises(OptionsUpstreamError, match="盘口档位解析失败"):
        await provider.fetch_depth(okx_market.btc_put, limit=5)


async def test_cache_corrupted_snapshot_depth_validation_and_expiry_recheck(dual_env):
    okx_market, _, _, service = dual_env

    # 1) _chain 损坏缓存（坏 zlib 与不兼容 JSON 载荷）自动清空并重新拉取
    await service.get_chain("okx", "BTC")
    assert okx_market.calls["market/tickers"] == 1
    slot = service._slots[("okx", "BTC")]
    slot.snapshot = b"corrupted-zlib-payload"
    repaired, stale = await service.get_chain("okx", "BTC")
    assert stale is False
    assert repaired.exchange == "okx"
    assert okx_market.calls["market/tickers"] == 2
    assert slot.snapshot is not None and SNAPSHOT.unpack(slot.snapshot).exchange == "okx"

    # 不兼容 JSON 载荷（触发 Pydantic ValidationError）同样清空并重拉
    slot.snapshot = compress(b'{"exchange": "okx", "bad_schema": true}', level=1)
    repaired_schema, stale_schema = await service.get_chain("okx", "BTC")
    assert stale_schema is False
    assert repaired_schema.exchange == "okx"
    assert okx_market.calls["market/tickers"] == 3

    # 上游同时失败且缓存损坏时，清空损坏缓存并抛出 OptionsUpstreamError（不透出底层解码异常）
    okx_market.seconds = 20.0
    slot.snapshot = b"corrupted-again"
    okx_market.http_fail.add("market/tickers")
    with pytest.raises(OptionsUpstreamError):
        await service.get_chain("okx", "BTC")
    assert slot.snapshot is None
    okx_market.http_fail.clear()

    # 2) depth() 入口参数校验（不触发上游请求）
    okx_market.seconds = 25.0
    before_books = okx_market.calls["market/books"]
    for bad_limit, bad_qty in [
        (0, None),
        (-1, None),
        (5, D("0")),
        (5, D("-2")),
        (5, D("NaN")),
        (5, D("Infinity")),
    ]:
        with pytest.raises(ValueError):
            await service.depth("okx", "BTC", okx_market.btc_put, bad_limit, bad_qty)
    assert okx_market.calls["market/books"] == before_books

    # 3) _active_book 拉盘口期间合约过期，返回前复核抛 UnknownContract 且不写入盘口缓存
    okx_market.seconds = 49.0
    await service.get_chain("okx", "BTC", force=True)
    okx_market.books[okx_market.btc_short_put] = {
        "ts": str(START_MS + 49_500),
        "bids": [["0.005", "3", "0", "1"]],
        "asks": [["0.006", "3", "0", "1"]],
    }

    def advance_past_expiry(_inst_id: str) -> None:
        okx_market.seconds = 50.0  # 推进至恰好到期时刻（expiry_short = START_MS + 50_000）

    okx_market.on_books = advance_past_expiry
    try:
        with pytest.raises(UnknownContract):
            await service.depth("okx", "BTC", okx_market.btc_short_put, 5, D("1"))
    finally:
        okx_market.on_books = None
    assert all(sym != okx_market.btc_short_put for sym, _ in slot.books)

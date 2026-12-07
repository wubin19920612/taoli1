"""期权雷达二期 M2 套利扫描路由全离线 ASGI 集成测试。"""

import asyncio
import logging
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes_options_put import router as put_router
from app.api.routes_options_radar import router as radar_router
from app.core.config import get_settings
from app.core.security import require_dashboard_password
from app.main import _close_state_resources, create_app
from app.models.options_arb import CalendarArbParams, CrossArbParams, ParityArbParams
from app.services.options.cache import OptionsPutService
from app.services.options.providers.base import (
    OptionsProviderRegistry,
    OptionsUpstreamError,
    UnsupportedMarket,
)
from app.services.options.providers.binance import BinanceOptionsProvider
from app.services.options.providers.okx import OKXOptionsProvider
from app.services.options.providers.perp import HOUR_MS, PerpReferenceProvider
from app.services.options.providers.volatility import (
    DAY_MS,
    VolatilityBenchmarkProvider,
)
from app.services.options.radar_service import OptionsRadarService

START = int(datetime(2026, 12, 4, 8, tzinfo=UTC).timestamp())

SELL_PUT = "/api/options/radar/sell-put"
REGIME = "/api/options/radar/regime"
PUT_SCAN = "/api/options/put/scan"
ARB_CROSS = "/api/options/radar/arb/cross-exchange"
ARB_PARITY = "/api/options/radar/arb/parity-perp"
ARB_CALENDAR = "/api/options/radar/arb/calendar"


class ArbMockMarket:
    """全离线统一 Mock 市场：覆盖 Binance/OKX 期权链、永续盘口与资金费、现货及 Deribit。"""

    def __init__(self) -> None:
        self.seconds: float = 0.0
        self.calls: Counter[str] = Counter()
        self.fail_hosts: set[str] = set()
        self.fail_paths: set[str] = set()
        self.spot_btc = Decimal(100000)
        self.spot_eth = Decimal(3000)

        # 2 个到期日：7D（近月）与 35D（远月），覆盖跨所、平价与日历（跨期 28D >= 7D）。
        self.expiries = [(START + d * 86400) * 1000 for d in (7, 35)]

        # 规格字段：(expiry_idx, strike, side, bn_bid, bn_ask, bn_mark,
        #          okx_nbid, okx_nask, okx_nmark, delta, bid_iv, ask_iv, mark_iv)
        self.btc_specs = [
            # 7D 近月（高 IV 0.72/0.74/0.73，制造日历倒挂）
            (
                0, 95000, "PUT", "950", "970", "960",
                "0.0068", "0.0070", "0.0069", "-0.34", "0.72", "0.74", "0.73",
            ),
            (
                0, 100000, "PUT", "2300", "2340", "2320",
                "0.0230", "0.0234", "0.0232", "-0.48", "0.72", "0.74", "0.73",
            ),
            (
                0, 100000, "CALL", "2680", "2720", "2700",
                "0.0268", "0.0272", "0.0270", "0.52", "0.72", "0.74", "0.73",
            ),
            (
                0, 105000, "CALL", "780", "800", "790",
                "0.0104", "0.0106", "0.0105", "0.35", "0.72", "0.74", "0.73",
            ),
            # 35D 远月（较低 IV 0.53/0.55/0.54，与 7D 形成 +0.17 IV 倒挂；100000 具备显著正平价基差）
            (
                1, 95000, "PUT", "1700", "1740", "1720",
                "0.0168", "0.0172", "0.0170", "-0.36", "0.53", "0.55", "0.54",
            ),
            (
                1, 100000, "PUT", "2900", "2950", "2925",
                "0.0290", "0.0295", "0.02925", "-0.47", "0.53", "0.55", "0.54",
            ),
            (
                1, 100000, "CALL", "3600", "3650", "3625",
                "0.0360", "0.0365", "0.03625", "0.53", "0.53", "0.55", "0.54",
            ),
            (
                1, 105000, "CALL", "1800", "1840", "1820",
                "0.0182", "0.0186", "0.0184", "0.38", "0.53", "0.55", "0.54",
            ),
        ]

        self.eth_specs = [
            (
                0, 3000, "PUT", "110", "113", "111.5",
                "0.0300", "0.0310", "0.0305", "-0.48", "0.76", "0.78", "0.77",
            ),
            (
                0, 3000, "CALL", "124", "127", "125.5",
                "0.0410", "0.0420", "0.0415", "0.52", "0.76", "0.78", "0.77",
            ),
            (
                1, 3000, "PUT", "165", "169", "167",
                "0.0550", "0.0563", "0.0556", "-0.47", "0.56", "0.58", "0.57",
            ),
            (
                1, 3000, "CALL", "210", "214", "212",
                "0.0700", "0.0713", "0.0706", "0.53", "0.56", "0.58", "0.57",
            ),
        ]

    @property
    def now_ms(self) -> int:
        return int((START + self.seconds) * 1000)

    def bn_symbol(self, underlying: str, expiry_idx: int, strike: int, side: str) -> str:
        expiry_ms = self.expiries[expiry_idx]
        code = datetime.fromtimestamp(expiry_ms / 1000, UTC).strftime("%y%m%d")
        return f"{underlying}-{code}-{strike}-{side[0]}"

    def okx_symbol(self, underlying: str, expiry_idx: int, strike: int, side: str) -> str:
        expiry_ms = self.expiries[expiry_idx]
        code = datetime.fromtimestamp(expiry_ms / 1000, UTC).strftime("%y%m%d")
        return f"{underlying}-USD-{code}-{strike}-{side[0]}"

    def _specs_for(self, underlying: str):
        return self.btc_specs if underlying == "BTC" else self.eth_specs

    def _spot_for(self, underlying: str) -> Decimal:
        return self.spot_btc if underlying == "BTC" else self.spot_eth

    def perp_call_count(self, exchange: str | None = None) -> int:
        bn_keys = ("bn_perp:bookTicker", "bn_perp:premiumIndex", "bn_perp:fundingInfo")
        okx_keys = ("okx_perp:ticker", "okx_perp:funding-rate")
        if exchange == "binance":
            return sum(self.calls[k] for k in bn_keys)
        if exchange == "okx":
            return sum(self.calls[k] for k in okx_keys)
        return sum(self.calls[k] for k in (*bn_keys, *okx_keys))

    async def http(self, req: httpx.Request) -> httpx.Response:
        assert req.method == "GET"
        host = req.url.host
        path = req.url.path
        params = dict(req.url.params)
        key = f"{host}{path}"
        self.calls[key] += 1

        if host in self.fail_hosts or key in self.fail_paths:
            return httpx.Response(503, json={"error": "upstream unavailable"}, request=req)

        if host == "eapi.binance.com":
            return self._handle_binance_options(path, params, req)
        if host == "fapi.binance.com":
            return self._handle_binance_perp(path, params, req)
        if host == "www.okx.com":
            if path in ("/api/v5/market/ticker", "/api/v5/public/funding-rate"):
                return self._handle_okx_perp(path, params, req)
            return self._handle_okx_options(path, params, req)
        if host == "api.binance.com":
            return self._handle_binance_spot(path, params, req)
        if host == "www.deribit.com":
            return self._handle_deribit(path, params, req)
        pytest.fail(f"禁止外网请求：{req.url}")

    def _handle_binance_options(
        self, path: str, params: dict[str, str], req: httpx.Request
    ) -> httpx.Response:
        ep = path.removeprefix("/eapi/v1/")
        self.calls[f"bn:{ep}"] += 1

        if ep == "exchangeInfo":
            rows = []
            for base in ("BTC", "ETH"):
                for expiry_idx, strike, side, *_ in self._specs_for(base):
                    rows.append(
                        {
                            "symbol": self.bn_symbol(base, expiry_idx, strike, side),
                            "side": side,
                            "strikePrice": str(strike),
                            "expiryDate": self.expiries[expiry_idx],
                            "underlying": f"{base}USDT",
                            "quoteAsset": "USDT",
                            "unit": 1,
                            "minQty": "0.01",
                            "maxQty": "100",
                            "status": "TRADING",
                            "filters": [
                                {"filterType": "LOT_SIZE", "stepSize": "0.01"},
                                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                            ],
                        }
                    )
            return httpx.Response(200, json={"optionSymbols": rows}, request=req)

        if ep == "index":
            base = params["underlying"].removesuffix("USDT")
            return httpx.Response(
                200,
                json={"indexPrice": str(self._spot_for(base)), "time": self.now_ms},
                request=req,
            )

        if ep == "mark":
            rows = []
            for base in ("BTC", "ETH"):
                for (
                    expiry_idx,
                    strike,
                    side,
                    _bid,
                    _ask,
                    mark,
                    _nbid,
                    _nask,
                    _nmark,
                    delta,
                    bid_iv,
                    ask_iv,
                    mark_iv,
                ) in self._specs_for(base):
                    rows.append(
                        {
                            "symbol": self.bn_symbol(base, expiry_idx, strike, side),
                            "markPrice": mark,
                            "bidIV": bid_iv,
                            "askIV": ask_iv,
                            "markIV": mark_iv,
                            "delta": delta,
                            "theta": "-40.0" if expiry_idx == 0 else "-18.0",
                            "gamma": "0.00002",
                            "vega": "55.0" if expiry_idx == 0 else "120.0",
                        }
                    )
            return httpx.Response(200, json=rows, request=req)

        if ep == "ticker":
            rows = []
            for base in ("BTC", "ETH"):
                for expiry_idx, strike, side, bid, ask, mark, *_ in self._specs_for(base):
                    rows.append(
                        {
                            "symbol": self.bn_symbol(base, expiry_idx, strike, side),
                            "bidPrice": bid,
                            "askPrice": ask,
                            "lastPrice": mark,
                            "volume": "42",
                            "amount": "21000",
                            "tradeCount": 24,
                        }
                    )
            return httpx.Response(200, json=rows, request=req)

        if ep == "openInterest":
            base = params["underlyingAsset"]
            exp_code = params["expiration"]
            rows = []
            for expiry_idx, strike, side, *_ in self._specs_for(base):
                expiry_ms = self.expiries[expiry_idx]
                if datetime.fromtimestamp(expiry_ms / 1000, UTC).strftime("%y%m%d") != exp_code:
                    continue
                rows.append(
                    {
                        "symbol": self.bn_symbol(base, expiry_idx, strike, side),
                        "sumOpenInterest": "50",
                        "sumOpenInterestUsd": "25000",
                    }
                )
            return httpx.Response(200, json=rows, request=req)

        pytest.fail(f"意外 Binance 期权接口：{ep}")

    def _handle_okx_options(
        self, path: str, params: dict[str, str], req: httpx.Request
    ) -> httpx.Response:
        ep = path.removeprefix("/api/v5/")
        self.calls[f"okx:{ep}"] += 1

        if ep == "public/instruments":
            base = params["instFamily"].split("-")[0]
            ct_val = "0.01" if base == "BTC" else "0.1"
            rows = []
            for expiry_idx, strike, side, *_ in self._specs_for(base):
                rows.append(
                    {
                        "instId": self.okx_symbol(base, expiry_idx, strike, side),
                        "expTime": str(self.expiries[expiry_idx]),
                        "state": "live",
                        "instFamily": f"{base}-USD",
                        "ctType": "inverse",
                        "settleCcy": base,
                        "optType": side[0],
                        "stk": str(strike),
                        "ctVal": ct_val,
                        "ctMult": "1",
                        "minSz": "1",
                        "lotSz": "1",
                        "tickSz": "0.0005",
                        "maxLmtSz": "5000",
                    }
                )
            return httpx.Response(200, json={"code": "0", "data": rows}, request=req)

        if ep == "market/index-tickers":
            family = params["instId"]
            base = family.split("-")[0]
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "instId": family,
                            "idxPx": str(self._spot_for(base)),
                            "ts": str(self.now_ms),
                        }
                    ],
                },
                request=req,
            )

        if ep == "market/tickers":
            base = params["instFamily"].split("-")[0]
            rows = []
            for (
                expiry_idx,
                strike,
                side,
                _bb,
                _ba,
                _bm,
                nbid,
                nask,
                nmark,
                *_rest,
            ) in self._specs_for(base):
                rows.append(
                    {
                        "instId": self.okx_symbol(base, expiry_idx, strike, side),
                        "bidPx": nbid,
                        "askPx": nask,
                        "last": nmark,
                        "volCcy24h": "30",
                    }
                )
            return httpx.Response(200, json={"code": "0", "data": rows}, request=req)

        if ep == "public/mark-price":
            base = params["instFamily"].split("-")[0]
            rows = []
            for (
                expiry_idx,
                strike,
                side,
                _bb,
                _ba,
                _bm,
                _nbid,
                _nask,
                nmark,
                *_rest,
            ) in self._specs_for(base):
                rows.append(
                    {
                        "instId": self.okx_symbol(base, expiry_idx, strike, side),
                        "markPx": nmark,
                    }
                )
            return httpx.Response(200, json={"code": "0", "data": rows}, request=req)

        if ep == "public/opt-summary":
            base = params["instFamily"].split("-")[0]
            spot = str(self._spot_for(base))
            rows = []
            for (
                expiry_idx,
                strike,
                side,
                _bb,
                _ba,
                _bm,
                _nbid,
                _nask,
                _nmark,
                delta,
                bid_iv,
                ask_iv,
                mark_iv,
            ) in self._specs_for(base):
                rows.append(
                    {
                        "instId": self.okx_symbol(base, expiry_idx, strike, side),
                        "fwdPx": spot,
                        "deltaBS": delta,
                        "thetaBS": "-38.0" if expiry_idx == 0 else "-17.0",
                        "gammaBS": "0.00002",
                        "vegaBS": "52.0" if expiry_idx == 0 else "118.0",
                        "markVol": mark_iv,
                        "bidVol": bid_iv,
                        "askVol": ask_iv,
                    }
                )
            return httpx.Response(200, json={"code": "0", "data": rows}, request=req)

        if ep == "public/open-interest":
            base = params["instFamily"].split("-")[0]
            rows = []
            for expiry_idx, strike, side, *_ in self._specs_for(base):
                rows.append(
                    {
                        "instId": self.okx_symbol(base, expiry_idx, strike, side),
                        "oiCcy": "35",
                        "oiUsd": "15000",
                    }
                )
            return httpx.Response(200, json={"code": "0", "data": rows}, request=req)

        pytest.fail(f"意外 OKX 期权接口：{ep}")

    def _handle_binance_perp(
        self, path: str, params: dict[str, str], req: httpx.Request
    ) -> httpx.Response:
        if path == "/fapi/v1/ticker/bookTicker":
            self.calls["bn_perp:bookTicker"] += 1
            sym = params["symbol"]
            bid, ask = ("100000.0", "100010.0") if sym == "BTCUSDT" else ("3000.0", "3000.5")
            return httpx.Response(
                200,
                json={"symbol": sym, "bidPrice": bid, "askPrice": ask, "time": self.now_ms - 200},
                request=req,
            )

        if path == "/fapi/v1/premiumIndex":
            self.calls["bn_perp:premiumIndex"] += 1
            sym = params["symbol"]
            mark, idx = ("100005.0", "100000.0") if sym == "BTCUSDT" else ("3000.2", "3000.0")
            rate = "0.0001" if sym == "BTCUSDT" else "0.00005"
            return httpx.Response(
                200,
                json={
                    "symbol": sym,
                    "markPrice": mark,
                    "indexPrice": idx,
                    "lastFundingRate": rate,
                    "nextFundingTime": self.now_ms + 4 * HOUR_MS,
                    "time": self.now_ms - 150,
                },
                request=req,
            )

        if path == "/fapi/v1/fundingInfo":
            self.calls["bn_perp:fundingInfo"] += 1
            return httpx.Response(
                200,
                json=[
                    {"symbol": "BTCUSDT", "fundingIntervalHours": 8},
                    {"symbol": "ETHUSDT", "fundingIntervalHours": 4},
                ],
                request=req,
            )

        pytest.fail(f"意外 Binance 永续接口：{path}")

    def _handle_okx_perp(
        self, path: str, params: dict[str, str], req: httpx.Request
    ) -> httpx.Response:
        inst_id = params["instId"]
        if path == "/api/v5/market/ticker":
            self.calls["okx_perp:ticker"] += 1
            bid, ask, last = (
                ("100000.0", "100010.0", "100005.0")
                if inst_id == "BTC-USDT-SWAP"
                else ("3000.0", "3000.5", "3000.2")
            )
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "instId": inst_id,
                            "bidPx": bid,
                            "askPx": ask,
                            "last": last,
                            "ts": str(self.now_ms - 200),
                        }
                    ],
                },
                request=req,
            )

        if path == "/api/v5/public/funding-rate":
            self.calls["okx_perp:funding-rate"] += 1
            funding_time = self.now_ms + 4 * HOUR_MS
            next_funding_time = funding_time + 8 * HOUR_MS
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "instId": inst_id,
                            "fundingRate": "0.0001",
                            "fundingTime": str(funding_time),
                            "nextFundingTime": str(next_funding_time),
                            "ts": str(self.now_ms - 150),
                        }
                    ],
                },
                request=req,
            )

        pytest.fail(f"意外 OKX 永续接口：{path}")

    def _handle_binance_spot(
        self, path: str, params: dict[str, str], req: httpx.Request
    ) -> httpx.Response:
        assert path == "/api/v3/klines"
        self.calls["spot:klines"] += 1
        base = params["symbol"].removesuffix("USDT")
        anchor = float(self._spot_for(base))
        today_utc_start = (self.now_ms // DAY_MS) * DAY_MS
        candles = []
        for offset in range(35, 0, -1):
            open_ms = today_utc_start - offset * DAY_MS
            close_ms = open_ms + DAY_MS - 1
            close_px = anchor * (0.995 if offset == 1 else 1.0 + ((-1) ** offset) * 0.005)
            candles.append(
                [
                    open_ms,
                    f"{close_px * 0.998:.2f}",
                    f"{close_px * 1.01:.2f}",
                    f"{close_px * 0.99:.2f}",
                    f"{close_px:.2f}",
                    "1000",
                    close_ms,
                ]
            )
        return httpx.Response(200, json=candles, request=req)

    def _handle_deribit(
        self, path: str, params: dict[str, str], req: httpx.Request
    ) -> httpx.Response:
        ep = path.removeprefix("/api/v2/public/")
        self.calls[f"deribit:{ep}"] += 1
        today_utc_start = (self.now_ms // DAY_MS) * DAY_MS
        if ep == "get_volatility_index_data":
            if str(params["resolution"]) == "1D":
                data = [
                    [today_utc_start - i * DAY_MS, 50.0, 52.0, 48.0, 50.0]
                    for i in range(40, 0, -1)
                ]
                return httpx.Response(200, json={"result": {"data": data}}, request=req)
            return httpx.Response(
                200,
                json={"result": {"data": [[self.now_ms - 1_800_000, 54.0, 56.0, 53.5, 55.0]]}},
                request=req,
            )
        if ep == "get_historical_volatility":
            return httpx.Response(
                200, json={"result": [[self.now_ms - 3_600_000, 40.0]]}, request=req
            )
        if ep == "get_book_summary_by_currency":
            return httpx.Response(200, json={"result": []}, request=req)
        pytest.fail(f"意外 Deribit 接口：{ep}")


@pytest.fixture
async def arb_env():
    market = ArbMockMarket()
    transport = httpx.MockTransport(market.http)
    bn_client = httpx.AsyncClient(transport=transport)
    okx_client = httpx.AsyncClient(transport=transport)
    vol_client = httpx.AsyncClient(transport=transport)
    perp_client = httpx.AsyncClient(transport=transport)

    def clock() -> float:
        return market.seconds

    def wall() -> float:
        return START + market.seconds

    bn_provider = BinanceOptionsProvider(bn_client, clock=clock, wall=wall)
    okx_provider = OKXOptionsProvider(okx_client, clock=clock, wall=wall)
    put_service = OptionsPutService(
        OptionsProviderRegistry([bn_provider, okx_provider]), clock=clock, wall=wall
    )
    bench_provider = VolatilityBenchmarkProvider(vol_client, clock=clock, wall=wall)
    perp_provider = PerpReferenceProvider(perp_client, clock=clock, wall=wall)
    radar_service = OptionsRadarService(
        put_service, bench_provider, perp_provider, wall=wall
    )

    app = FastAPI()
    app.state.options_put_service = put_service
    app.state.options_radar_service = radar_service
    app.include_router(put_router, prefix="/api")
    app.include_router(radar_router, prefix="/api")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        yield market, put_service, radar_service, api

    await radar_service.aclose()
    assert vol_client.is_closed
    assert not bn_client.is_closed
    assert not okx_client.is_closed
    await perp_client.aclose()
    await put_service.aclose()
    assert bn_client.is_closed
    assert okx_client.is_closed


async def test_arb_endpoints_normal_200_binance_and_okx(arb_env):
    """验证 3 个套利端点在正常行情下返回 200 且满足最新引擎审查字段要求。"""
    _, _, _, api = arb_env

    # 1. 跨所同合约套利（支持大小写/空格规范化）
    r_cross = await api.get(ARB_CROSS, params={"underlying": " btc "})
    assert r_cross.status_code == 200, r_cross.text
    cross = r_cross.json()
    assert cross["underlying"] == "BTC"
    assert cross["stale"] is False
    assert cross["summary"]["freshness_ok"] is True
    assert cross["summary"]["matched_count"] > 0
    assert len(cross["opportunities"]) >= 2
    directions = {item["direction"] for item in cross["opportunities"]}
    assert directions == {"sell_binance_buy_okx", "sell_okx_buy_binance"}
    for item in cross["opportunities"]:
        assert item["executable_flag"] is True
        assert item["abs_delta"] is not None
        assert item["okx_native_price"] is not None
        if item["direction"] == "sell_binance_buy_okx":
            assert item["okx_signed_coin_flow"] < 0
        else:
            assert item["okx_signed_coin_flow"] > 0

    # 2. 平价合成永续（Binance 线性正向）
    r_par_bn = await api.get(ARB_PARITY, params={"exchange": "BINANCE", "underlying": "btc"})
    assert r_par_bn.status_code == 200, r_par_bn.text
    par_bn = r_par_bn.json()
    assert par_bn["exchange"] == "binance"
    assert par_bn["underlying"] == "BTC"
    assert par_bn["stale"] is False
    assert par_bn["summary"]["freshness_ok"] is True
    assert par_bn["summary"]["perp_funding_as_of_ms"] is not None
    assert par_bn["perp"]["symbol"] == "BTCUSDT"
    assert par_bn["perp"]["funding_as_of_ms"] is not None
    assert par_bn["perp"]["funding_interval_hours"] == 8
    assert len(par_bn["opportunities"]) > 0
    bn_short = next(
        o for o in par_bn["opportunities"]
        if o["direction"] == "short_syn_long_perp" and o["dte_days"] > 20
    )
    assert bn_short["settlement_type"] == "linear"
    assert bn_short["hedge_perp_qty_per_coin"] == pytest.approx(1.0)
    assert bn_short["executable_flag"] is True
    assert bn_short["net_basis_usd"] > 0
    assert bn_short["perp_funding_effect_apr_pct"] is not None
    assert bn_short["combined_ref_apr_pct"] is not None

    # 3. 平价合成永续（OKX 币本位反向：q = 1 - d != 1 且带原币盘口与 tick 敏感度）
    r_par_okx = await api.get(ARB_PARITY, params={"exchange": "okx", "underlying": "BTC"})
    assert r_par_okx.status_code == 200, r_par_okx.text
    par_okx = r_par_okx.json()
    assert par_okx["exchange"] == "okx"
    assert par_okx["summary"]["freshness_ok"] is True
    assert par_okx["perp"]["symbol"] == "BTC-USDT-SWAP"
    assert par_okx["perp"]["funding_as_of_ms"] is not None
    assert par_okx["perp"]["funding_interval_hours"] == 8
    okx_short = next(
        o for o in par_okx["opportunities"]
        if o["direction"] == "short_syn_long_perp" and o["dte_days"] > 20
    )
    assert okx_short["settlement_type"] == "inverse"
    assert okx_short["hedge_perp_qty_per_coin"] == pytest.approx(0.9935)
    assert okx_short["call_native_price"] is not None
    assert okx_short["put_native_price"] is not None
    assert okx_short["tick_sensitivity_usd"] is not None and okx_short["tick_sensitivity_usd"] > 0
    assert okx_short["combined_ref_apr_pct"] is not None

    # 4. 日历倒挂（Binance 与 OKX）
    for ex in ("binance", "okx"):
        r_cal = await api.get(ARB_CALENDAR, params={"exchange": ex, "underlying": "BTC"})
        assert r_cal.status_code == 200, r_cal.text
        cal = r_cal.json()
        assert cal["exchange"] == ex
        assert cal["stale"] is False
        assert cal["summary"]["freshness_ok"] is True
        assert cal["summary"]["positive_iv_spread_count"] > 0
        assert len(cal["opportunities"]) > 0
        top = cal["opportunities"][0]
        assert top["iv_spread_pts"] >= 0.03
        assert top["scenario_pnl_at_k_base_usd"] is not None
        assert top["scenario_pnl_at_k_iv_down_5_usd"] is not None
        assert top["scenario_pnl_at_k_iv_down_10_usd"] is not None
        if ex == "okx":
            assert top["settlement_type"] == "inverse"
            assert top["near_native_bid"] is not None
            assert top["far_native_ask"] is not None
            assert top["native_net_debit_per_contract"] is not None
        else:
            assert top["settlement_type"] == "linear"


async def test_shared_single_flight_and_minimal_upstream_calls_across_tabs(arb_env):
    """验证跨 Tab 共享单飞与最小外呼：双所链各 1 次；跨所/日历零永续；平价仅拉所选所永续。"""
    market, _, _, api = arb_env

    # 1. 先进入卖 Put（拉取 Binance 期权链）
    r_put = await api.get(SELL_PUT, params={"exchange": "binance", "underlying": "BTC"})
    assert r_put.status_code == 200, r_put.text
    assert market.calls["bn:ticker"] == 1
    assert market.calls["okx:market/tickers"] == 0
    assert market.perp_call_count() == 0

    # 2. 切跨所套利（复用 Binance 缓存，仅补拉 OKX 链，零永续外呼、零 Deribit 外呼）
    r_cross = await api.get(ARB_CROSS, params={"underlying": "BTC"})
    assert r_cross.status_code == 200, r_cross.text
    assert market.calls["bn:ticker"] == 1
    assert market.calls["okx:market/tickers"] == 1
    assert market.perp_call_count() == 0
    assert market.calls["spot:klines"] == 0

    # 3. 切 Binance/OKX 日历倒挂（完全命中期权链缓存，零永续外呼）
    r_cal_bn = await api.get(ARB_CALENDAR, params={"exchange": "binance", "underlying": "BTC"})
    r_cal_okx = await api.get(ARB_CALENDAR, params={"exchange": "okx", "underlying": "BTC"})
    assert r_cal_bn.status_code == 200, r_cal_bn.text
    assert r_cal_okx.status_code == 200, r_cal_okx.text
    assert market.perp_call_count() == 0

    # 4. 切 Binance 平价套利（复用 Binance 期权链，仅拉 Binance 永续，OKX 永续仍为 0）
    r_par_bn = await api.get(ARB_PARITY, params={"exchange": "binance", "underlying": "BTC"})
    assert r_par_bn.status_code == 200, r_par_bn.text
    bn_perp_after_bn_parity = market.perp_call_count("binance")
    assert bn_perp_after_bn_parity > 0
    assert market.perp_call_count("okx") == 0

    # 5. 平价之后再切日历倒挂（完全命中期权链缓存，永续外呼零增量）
    r_cal_bn_2 = await api.get(ARB_CALENDAR, params={"exchange": "binance", "underlying": "BTC"})
    assert r_cal_bn_2.status_code == 200, r_cal_bn_2.text
    assert market.perp_call_count("binance") == bn_perp_after_bn_parity
    assert market.perp_call_count("okx") == 0

    # 6. 再切 OKX 平价套利（复用 OKX 期权链，仅补拉 OKX 永续，不重复拉 Binance 永续）
    r_par_okx = await api.get(ARB_PARITY, params={"exchange": "okx", "underlying": "BTC"})
    assert r_par_okx.status_code == 200, r_par_okx.text
    assert market.perp_call_count("binance") == bn_perp_after_bn_parity
    assert market.perp_call_count("okx") == 2  # ticker + funding-rate

    # 核心单飞验收：全程连续访问 7 次路由，Binance 与 OKX 期权链各自仅外呼 1 次！
    assert market.calls["bn:ticker"] == 1
    assert market.calls["bn:index"] == 1
    assert market.calls["bn:mark"] == 1
    assert market.calls["okx:market/tickers"] == 1
    assert market.calls["okx:market/index-tickers"] == 1
    assert market.calls["okx:public/opt-summary"] == 1


@pytest.mark.parametrize(
    ("path", "params", "expected_status"),
    [
        # 非法市场：400 且零外呼
        (ARB_CROSS, {"underlying": "SOL"}, 400),
        (ARB_CROSS, {"underlying": "DOGE"}, 400),
        (ARB_CROSS, {"underlying": "   "}, 400),
        (ARB_PARITY, {"exchange": "deribit", "underlying": "BTC"}, 400),
        (ARB_PARITY, {"exchange": "bybit", "underlying": "BTC"}, 400),
        (ARB_PARITY, {"exchange": "binance", "underlying": "SOL"}, 400),
        (ARB_PARITY, {"exchange": "okx", "underlying": "DOGE"}, 400),
        (ARB_CALENDAR, {"exchange": "deribit", "underlying": "BTC"}, 400),
        (ARB_CALENDAR, {"exchange": "binance", "underlying": "SOL"}, 400),
        # 非法范围或多余参数：422 且零外呼
        (ARB_CROSS, {"min_dte_days": 30, "max_dte_days": 5}, 422),
        (ARB_CROSS, {"max_abs_delta": 0}, 422),
        (ARB_CROSS, {"max_coin_exposure": -1}, 422),
        (ARB_CROSS, {"spot_hedge_fee_rate": 0.5}, 422),
        (ARB_CROSS, {"side": "BOTH"}, 422),
        (ARB_CROSS, {"unknown_field": "x"}, 422),
        (ARB_PARITY, {"min_dte_days": 40, "max_dte_days": 10}, 422),
        (ARB_PARITY, {"max_moneyness_pct": 0}, 422),
        (ARB_PARITY, {"perp_fee_rate": 0.2}, 422),
        (ARB_PARITY, {"unknown_field": "x"}, 422),
        (ARB_CALENDAR, {"near_min_dte_days": 20, "near_max_dte_days": 5}, 422),
        (ARB_CALENDAR, {"far_min_dte_days": 90, "far_max_dte_days": 30}, 422),
        (ARB_CALENDAR, {"near_min_dte_days": 10, "far_max_dte_days": 14, "min_dte_gap_days": 7}, 422),
        (ARB_CALENDAR, {"min_iv_spread_pts": 10}, 422),
        (ARB_CALENDAR, {"unknown_field": "x"}, 422),
    ],
)
async def test_arb_invalid_market_400_and_invalid_params_422_zero_upstream_calls(
    arb_env, path, params, expected_status
):
    """非法交易所/标的返回 400、非法范围参数返回 422，且绝不触发任何期权或永续外呼。"""
    market, _, _, api = arb_env
    res = await api.get(path, params=params)
    assert res.status_code == expected_status, res.text
    assert not market.calls


async def test_arb_cross_exchange_single_leg_degradation_sanitization_and_both_down_502(arb_env):
    """验证跨所套利单所降级 200（脱敏且去重告警）与双所全挂 502。"""
    market, put_service, _, api = arb_env

    # 1. OKX 故障 -> 200 局部降级
    market.fail_hosts.add("www.okx.com")
    r_okx_down = await api.get(ARB_CROSS, params={"underlying": "BTC"})
    assert r_okx_down.status_code == 200, r_okx_down.text
    d1 = r_okx_down.json()
    assert d1["summary"]["freshness_ok"] is False
    assert d1["summary"]["binance_as_of_ms"] is not None
    assert d1["summary"]["okx_as_of_ms"] is None
    assert d1["opportunities"] == []
    assert "OKX 期权链暂不可用" in d1["partial_warnings"]
    assert len(d1["partial_warnings"]) == len(set(d1["partial_warnings"]))
    assert market.perp_call_count() == 0

    # 2. Binance 故障（换 ETH 避开 BTC 缓存）-> 200 局部降级
    market.fail_hosts.clear()
    market.fail_hosts.add("eapi.binance.com")
    r_bn_down = await api.get(ARB_CROSS, params={"underlying": "ETH"})
    assert r_bn_down.status_code == 200, r_bn_down.text
    d2 = r_bn_down.json()
    assert d2["summary"]["freshness_ok"] is False
    assert d2["summary"]["binance_as_of_ms"] is None
    assert d2["summary"]["okx_as_of_ms"] is not None
    assert d2["opportunities"] == []
    assert "Binance 期权链暂不可用" in d2["partial_warnings"]

    # 3. 原始异常含敏感 URL 时，绝不透传给前端
    market.fail_hosts.clear()
    market.seconds = 200.0
    original_get_chain = put_service.get_chain

    async def _secret_okx_failure(exchange: str, underlying: str, *, force: bool = False):
        if exchange == "okx":
            raise OptionsUpstreamError("https://internal.okx.local/secret?token=abc123")
        return await original_get_chain(exchange, underlying, force=force)

    put_service.get_chain = _secret_okx_failure  # type: ignore[method-assign]
    try:
        r_sanitized = await api.get(ARB_CROSS, params={"underlying": "BTC"})
        assert r_sanitized.status_code == 200, r_sanitized.text
        text = r_sanitized.text
        assert "internal.okx.local" not in text
        assert "abc123" not in text
        assert "OKX 期权链暂不可用" in r_sanitized.json()["partial_warnings"]
    finally:
        put_service.get_chain = original_get_chain  # type: ignore[method-assign]

    # 4. 双所均故障（推进时间绕过 60s 宽限缓存）-> 502 脱敏响应
    market.seconds = 400.0
    market.fail_hosts.update({"eapi.binance.com", "www.okx.com"})
    r_both = await api.get(ARB_CROSS, params={"underlying": "BTC"})
    assert r_both.status_code == 502
    assert r_both.json()["detail"] == "跨所套利期权行情暂不可用，请稍后重试"


async def test_arb_parity_perp_degradation_funding_warning_and_option_down_502(arb_env):
    """验证平价套利永续全挂 200 降级脱敏、资费局部失败合并告警及期权链挂 502。"""
    market, _, radar_service, api = arb_env

    # 1. 永续 BBO 故障 -> 200 局部降级（perp=None, freshness_ok=False, 含脱敏告警）
    market.fail_hosts.add("fapi.binance.com")
    r_perp_down = await api.get(ARB_PARITY, params={"exchange": "binance", "underlying": "BTC"})
    assert r_perp_down.status_code == 200, r_perp_down.text
    d_down = r_perp_down.json()
    assert d_down["perp"] is None
    assert d_down["stale"] is False
    assert d_down["summary"]["freshness_ok"] is False
    assert d_down["opportunities"] == []
    assert "永续参考行情暂不可用" in d_down["partial_warnings"]
    assert len(d_down["partial_warnings"]) == len(set(d_down["partial_warnings"]))

    # 2. 永续异常含敏感 URL 时，响应绝不泄露原始异常文本
    market.fail_hosts.clear()
    original_fetch_perp = radar_service.perp_provider.fetch_perp

    async def _secret_perp_failure(*_args, **_kwargs):
        raise RuntimeError("https://secret-perp.internal/v1?api_key=leak999")

    radar_service.perp_provider.fetch_perp = _secret_perp_failure  # type: ignore[method-assign]
    try:
        r_secret = await api.get(ARB_PARITY, params={"exchange": "binance", "underlying": "BTC"})
        assert r_secret.status_code == 200, r_secret.text
        assert "secret-perp.internal" not in r_secret.text
        assert "leak999" not in r_secret.text
        assert "永续参考行情暂不可用" in r_secret.json()["partial_warnings"]
    finally:
        radar_service.perp_provider.fetch_perp = original_fetch_perp  # type: ignore[method-assign]

    # 3. OKX 永续 BBO 正常但资金费接口故障 -> 200 返回纯基差 + 合并永续局部告警（不填 0 资费）
    market.fail_paths.add("www.okx.com/api/v5/public/funding-rate")
    r_funding_down = await api.get(ARB_PARITY, params={"exchange": "okx", "underlying": "BTC"})
    assert r_funding_down.status_code == 200, r_funding_down.text
    d_fund = r_funding_down.json()
    assert d_fund["summary"]["freshness_ok"] is True
    assert d_fund["perp"] is not None
    assert d_fund["perp"]["funding_rate"] is None
    assert len(d_fund["opportunities"]) > 0
    assert all(o["combined_ref_apr_pct"] is None for o in d_fund["opportunities"])
    assert any("funding-rate" in w for w in d_fund["partial_warnings"])

    # 4. 期权链故障（无缓存的 ETH）-> 502
    market.fail_paths.clear()
    market.fail_hosts.add("eapi.binance.com")
    r_opt_down = await api.get(ARB_PARITY, params={"exchange": "binance", "underlying": "ETH"})
    assert r_opt_down.status_code == 502
    assert r_opt_down.json()["detail"] == "平价套利行情暂不可用，请稍后重试"


async def test_arb_calendar_upstream_502_and_stale_degradation(arb_env):
    """验证日历倒挂上游故障 502（零永续外呼）与缓存宽限期 stale 降级。"""
    market, _, _, api = arb_env

    # 1. 冷启动期权链故障 -> 502 且永续外呼为 0
    market.fail_hosts.add("eapi.binance.com")
    r_502 = await api.get(ARB_CALENDAR, params={"exchange": "binance", "underlying": "ETH"})
    assert r_502.status_code == 502
    assert r_502.json()["detail"] == "日历套利期权行情暂不可用，请稍后重试"
    assert market.perp_call_count() == 0

    # 2. 正常建立缓存后推进 20s（>12s TTL 且 <=60s stale 宽限）再断网 -> 200 stale=True
    market.fail_hosts.clear()
    r_ok = await api.get(ARB_CALENDAR, params={"exchange": "binance", "underlying": "BTC"})
    assert r_ok.status_code == 200
    assert r_ok.json()["stale"] is False

    market.seconds = 20.0
    market.fail_hosts.add("eapi.binance.com")
    r_stale = await api.get(ARB_CALENDAR, params={"exchange": "binance", "underlying": "BTC"})
    assert r_stale.status_code == 200, r_stale.text
    d_stale = r_stale.json()
    assert d_stale["stale"] is True
    assert d_stale["summary"]["freshness_ok"] is False
    assert market.perp_call_count() == 0


async def test_create_app_auth_guard_401_and_legacy_compatibility(arb_env):
    """验证 create_app 下 3 条新套利路径均受 401 鉴权保护，且一期与 M1 路由 100% 兼容。"""
    market, put_service, radar_service, _ = arb_env
    settings = replace(get_settings(), dashboard_auth_disabled=False)
    app = create_app(settings=settings, start_background_workers=False)

    # 确认 main.py 无需修改，单参构造自动装配 perp_provider
    assert isinstance(app.state.options_put_service, OptionsPutService)
    assert isinstance(app.state.options_radar_service, OptionsRadarService)
    assert isinstance(app.state.options_radar_service.perp_provider, PerpReferenceProvider)
    assert app.state.options_radar_service.put_service is app.state.options_put_service

    # 关闭默认服务并替换为全离线 mock 服务
    await _close_state_resources(app, "options_radar_service", "options_put_service")
    app.state.options_put_service = put_service
    app.state.options_radar_service = radar_service

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        # 未登录访问全部 3 条 M2 新端点 + 一期/M1 端点必须严格返回 401 且零上游调用
        for protected_path in (
            ARB_CROSS,
            ARB_PARITY,
            ARB_CALENDAR,
            SELL_PUT,
            REGIME,
            PUT_SCAN,
        ):
            res = await api.get(protected_path)
            assert res.status_code == 401, protected_path
        assert not market.calls

        # 登录后新旧端点均正常 200 且共享同一期权链单飞缓存
        app.dependency_overrides[require_dashboard_password] = lambda: None
        assert (await api.get(PUT_SCAN, params={"underlying": "BTC"})).status_code == 200
        assert (await api.get(SELL_PUT, params={"exchange": "binance"})).status_code == 200
        assert (await api.get(ARB_CROSS, params={"underlying": "BTC"})).status_code == 200
        assert (await api.get(ARB_PARITY, params={"exchange": "binance"})).status_code == 200
        assert (await api.get(ARB_CALENDAR, params={"exchange": "okx"})).status_code == 200
        assert market.calls["bn:ticker"] == 1
        assert market.calls["okx:market/tickers"] == 1


async def test_aclose_fault_tolerance_idempotency_and_cancelled_error_propagation(arb_env, caplog):
    """验证向后兼容构造、aclose() 双提供器容错幂等脱敏日志与 CancelledError 透传。"""
    _, put_service, radar_service, _ = arb_env

    # 1. 向后兼容：单参 / 两参构造均自动创建 PerpReferenceProvider，且 aclose 幂等不关 put_service
    compat_one_arg = OptionsRadarService(put_service)
    assert isinstance(compat_one_arg.perp_provider, PerpReferenceProvider)
    await compat_one_arg.aclose()
    await compat_one_arg.aclose()

    # 2. benchmark.aclose 失败不阻断 perp.aclose，且日志脱敏不泄露敏感 URL
    events: list[str] = []

    class _BoomBench:
        async def aclose(self) -> None:
            events.append("bench")
            raise RuntimeError("https://secret-bench.local/token=111")

    class _OkPerp:
        async def aclose(self) -> None:
            events.append("perp")

    with caplog.at_level(logging.WARNING):
        svc1 = OptionsRadarService(
            put_service,
            _BoomBench(),  # type: ignore[arg-type]
            _OkPerp(),  # type: ignore[arg-type]
        )
        await svc1.aclose()
        await svc1.aclose()
    # 单飞幂等：重复调用 aclose() 仅执行一次底层清理
    assert events == ["bench", "perp"]
    assert "secret-bench.local" not in caplog.text
    assert "RuntimeError" in caplog.text

    # 2b. 借用模式（close_injected_providers=False）绝不关闭外部注入的 provider
    borrowed_events: list[str] = []

    class _BorrowedProvider:
        async def aclose(self) -> None:
            borrowed_events.append("closed")

    svc_borrowed = OptionsRadarService(
        put_service,
        _BorrowedProvider(),  # type: ignore[arg-type]
        _BorrowedProvider(),  # type: ignore[arg-type]
        close_injected_providers=False,
    )
    await svc_borrowed.aclose()
    assert borrowed_events == []

    # 2c. aclose() 等待期间被取消时：调用方收到 CancelledError，同时后台完成双侧清理不跳过第二侧
    shield_events: list[str] = []
    bench_started = asyncio.Event()
    bench_release = asyncio.Event()

    class _SlowBench:
        async def aclose(self) -> None:
            shield_events.append("bench_start")
            bench_started.set()
            await bench_release.wait()
            shield_events.append("bench_done")

    class _SecondPerp:
        async def aclose(self) -> None:
            shield_events.append("perp_done")

    svc_shield = OptionsRadarService(
        put_service,
        _SlowBench(),  # type: ignore[arg-type]
        _SecondPerp(),  # type: ignore[arg-type]
    )
    close_caller = asyncio.create_task(svc_shield.aclose())
    await bench_started.wait()
    close_caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_caller
    bench_release.set()
    await svc_shield.aclose()
    assert shield_events == ["bench_start", "bench_done", "perp_done"]

    # 3. perp.aclose 失败也不向外抛异常
    events2: list[str] = []

    class _OkBench:
        async def aclose(self) -> None:
            events2.append("bench")

    class _BoomPerp:
        async def aclose(self) -> None:
            events2.append("perp")
            raise RuntimeError("https://secret-perp.local/token=222")

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        svc2 = OptionsRadarService(
            put_service,
            _OkBench(),  # type: ignore[arg-type]
            _BoomPerp(),  # type: ignore[arg-type]
        )
        await svc2.aclose()
    assert events2 == ["bench", "perp"]
    assert "secret-perp.local" not in caplog.text
    assert "RuntimeError" in caplog.text

    # 4. CancelledError 必须在 scan_arb_cross_exchange 与 scan_arb_parity_perp 中直接透传
    async def _cancel(*_args, **_kwargs):
        raise asyncio.CancelledError

    orig_get_chain = put_service.get_chain
    orig_fetch_perp = radar_service.perp_provider.fetch_perp

    put_service.get_chain = _cancel  # type: ignore[method-assign]
    try:
        with pytest.raises(asyncio.CancelledError):
            await radar_service.scan_arb_cross_exchange(CrossArbParams(underlying="BTC"))
        with pytest.raises(asyncio.CancelledError):
            await radar_service.scan_arb_parity_perp(
                ParityArbParams(exchange="binance", underlying="BTC")
            )
    finally:
        put_service.get_chain = orig_get_chain  # type: ignore[method-assign]

    radar_service.perp_provider.fetch_perp = _cancel  # type: ignore[method-assign]
    try:
        with pytest.raises(asyncio.CancelledError):
            await radar_service.scan_arb_parity_perp(
                ParityArbParams(exchange="binance", underlying="BTC")
            )
    finally:
        radar_service.perp_provider.fetch_perp = orig_fetch_perp  # type: ignore[method-assign]

    # 5. 日历扫描遇到未包装传输异常应转为 OptionsUpstreamError（502）而非 500；
    #    跨所扫描中动态 UnsupportedMarket 应优先重抛（400）而非降级
    async def _boom_transport(*_args, **_kwargs):
        raise RuntimeError("https://secret-upstream.local/key=999")

    async def _unsupported_chain(*_args, **_kwargs):
        raise UnsupportedMarket("no market")

    put_service.get_chain = _boom_transport  # type: ignore[method-assign]
    try:
        with pytest.raises(OptionsUpstreamError):
            await radar_service.scan_arb_calendar(
                CalendarArbParams(exchange="binance", underlying="BTC")
            )
    finally:
        put_service.get_chain = orig_get_chain  # type: ignore[method-assign]

    put_service.get_chain = _unsupported_chain  # type: ignore[method-assign]
    try:
        with pytest.raises(UnsupportedMarket):
            await radar_service.scan_arb_cross_exchange(CrossArbParams(underlying="BTC"))
    finally:
        put_service.get_chain = orig_get_chain  # type: ignore[method-assign]

    # 6. perp_warnings 若意外含 URL 必须被脱敏且按序去重
    async def _leaky_perp(*_args, **_kwargs):
        return (
            None,
            False,
            (
                "https://secret-perp.local/api?token=abc",
                "永续资金费暂不可用",
                "永续资金费暂不可用",
            ),
        )

    radar_service.perp_provider.fetch_perp = _leaky_perp  # type: ignore[method-assign]
    try:
        resp = await radar_service.scan_arb_parity_perp(
            ParityArbParams(exchange="binance", underlying="BTC")
        )
        assert all("secret-perp.local" not in w for w in resp.partial_warnings)
        assert "永续参考行情部分字段降级" in resp.partial_warnings
        assert resp.partial_warnings.count("永续资金费暂不可用") == 1
    finally:
        radar_service.perp_provider.fetch_perp = orig_fetch_perp  # type: ignore[method-assign]

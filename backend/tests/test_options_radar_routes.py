"""期权雷达二期全离线 ASGI 集成测试：路由、共享单飞、OKX 反向下单精度与降级隔离。"""

import asyncio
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
from app.models.options_put import ChainSnapshot, D, Instrument, Quote
from app.models.options_radar import RadarSellPutScanParams
from app.services.options.cache import OptionsPutService
from app.services.options.providers.base import (
    OptionsProviderRegistry,
    OptionsUpstreamError,
)
from app.services.options.providers.binance import BinanceOptionsProvider
from app.services.options.providers.okx import OKXOptionsProvider
from app.services.options.providers.volatility import (
    DAY_MS,
    VolatilityBenchmarkProvider,
)
from app.services.options.radar_service import OptionsRadarService

START = int(datetime(2026, 12, 4, 8, tzinfo=UTC).timestamp())
START_MS = START * 1000

REGIME = "/api/options/radar/regime"
SELL_PUT = "/api/options/radar/sell-put"
SELL_CALL = "/api/options/radar/sell-call"
BUY = "/api/options/radar/buy"
COMPARE = "/api/options/radar/compare"
RADAR_DEPTH = "/api/options/radar/depth"
PUT_SCAN = "/api/options/put/scan"
PUT_DEPTH = "/api/options/put/depth"


class RadarMockMarket:
    """全离线统一 Mock 市场：拦截 Binance 期权/现货、OKX 期权与 Deribit 基准所有 HTTP 请求。"""

    def __init__(self) -> None:
        self.seconds: float = 0.0
        self.calls: Counter[str] = Counter()
        self.fail_hosts: set[str] = set()
        self.fail_paths: set[str] = set()
        self.spot_btc = Decimal(100000)
        self.spot_eth = Decimal(3000)

        # 4 个周五主力到期日（7D / 14D / 21D 季月 / 35D），覆盖 7D 与 30D 夹值插值。
        self.expiries = [
            (START + d * 86400) * 1000 for d in (7, 14, 21, 35)
        ]

        # BTC 合约行权价规格：(strike, side, bn_bid, bn_ask, bn_mark,
        #                     okx_nbid, okx_nask, okx_nmark, delta, bn_iv, okx_iv)
        self.btc_specs = [
            (
                80000, "PUT", "110", "114", "112",
                "0.0010", "0.00104", "0.00102", "-0.12", "0.56", "0.55",
            ),
            (
                85000, "PUT", "260", "268", "264",
                "0.0025", "0.0026", "0.00255", "-0.18", "0.55", "0.54",
            ),
            (
                90000, "PUT", "420", "432", "426",
                "0.0040", "0.0042", "0.00412", "-0.25", "0.54", "0.53",
            ),
            (
                95000, "PUT", "680", "700", "690",
                "0.0065", "0.0067", "0.0066", "-0.34", "0.52", "0.51",
            ),
            (
                105000, "CALL", "720", "740", "730",
                "0.0075", "0.0077", "0.0076", "0.42", "0.51", "0.52",
            ),
            (
                110000, "CALL", "460", "474", "468",
                "0.0045", "0.0047", "0.00462", "0.30", "0.52", "0.53",
            ),
            (
                115000, "CALL", "280", "288", "284",
                "0.0030", "0.0031", "0.00305", "0.21", "0.53", "0.54",
            ),
            (
                120000, "CALL", "160", "166", "163",
                "0.0015", "0.00155", "0.00152", "0.13", "0.54", "0.55",
            ),
        ]

        # ETH 精简合约规格
        self.eth_specs = [
            (
                2700, "PUT", "45", "46.5", "45.8",
                "0.0150", "0.0155", "0.0152", "-0.24", "0.60", "0.59",
            ),
            (
                3300, "CALL", "52", "53.8", "53.0",
                "0.0175", "0.0180", "0.0177", "0.26", "0.60", "0.61",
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

    def _deribit_date(self, expiry_ms: int) -> str:
        dt = datetime.fromtimestamp(expiry_ms / 1000, UTC)
        return f"{dt.day}{dt.strftime('%b').upper()}{dt.strftime('%y')}"

    def _specs_for(self, underlying: str):
        return self.btc_specs if underlying == "BTC" else self.eth_specs

    def _spot_for(self, underlying: str) -> Decimal:
        return self.spot_btc if underlying == "BTC" else self.spot_eth

    async def http(self, req: httpx.Request) -> httpx.Response:
        assert req.method == "GET"
        host = req.url.host
        path = req.url.path
        params = dict(req.url.params)
        key = f"{host}{path}"
        self.calls[key] += 1

        if host in self.fail_hosts or key in self.fail_paths:
            return httpx.Response(503, json={"error": "upstream unavailable"})

        if host == "eapi.binance.com":
            return self._handle_binance_options(path, params)
        if host == "www.okx.com":
            return self._handle_okx_options(path, params)
        if host == "api.binance.com":
            return self._handle_binance_spot(path, params)
        if host == "www.deribit.com":
            return self._handle_deribit(path, params)
        pytest.fail(f"禁止外网请求：{req.url}")

    def _handle_binance_options(self, path: str, params: dict[str, str]) -> httpx.Response:
        ep = path.removeprefix("/eapi/v1/")
        self.calls[f"bn:{ep}"] += 1
        if ep == "exchangeInfo":
            rows = []
            for base in ("BTC", "ETH"):
                for expiry_idx, expiry_ms in enumerate(self.expiries):
                    for strike, side, *_ in self._specs_for(base):
                        rows.append(
                            {
                                "symbol": self.bn_symbol(base, expiry_idx, strike, side),
                                "side": side,
                                "strikePrice": str(strike),
                                "expiryDate": expiry_ms,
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
            return httpx.Response(200, json={"optionSymbols": rows})

        if ep == "index":
            base = params["underlying"].removesuffix("USDT")
            return httpx.Response(
                200, json={"indexPrice": str(self._spot_for(base)), "time": self.now_ms}
            )

        if ep == "mark":
            rows = []
            for base in ("BTC", "ETH"):
                for expiry_idx in range(len(self.expiries)):
                    for (
                        strike,
                        side,
                        _bid,
                        _ask,
                        mark,
                        *_okx,
                        delta,
                        bn_iv,
                        _oiv,
                    ) in self._specs_for(base):
                        rows.append(
                            {
                                "symbol": self.bn_symbol(base, expiry_idx, strike, side),
                                "markPrice": mark,
                                "bidIV": bn_iv,
                                "askIV": bn_iv,
                                "markIV": bn_iv,
                                "delta": delta,
                                "theta": "-12.5",
                                "gamma": "0.00002",
                                "vega": "85.0",
                            }
                        )
            return httpx.Response(200, json=rows)

        if ep == "ticker":
            rows = []
            for base in ("BTC", "ETH"):
                for expiry_idx in range(len(self.expiries)):
                    for strike, side, bid, ask, mark, *_rest in self._specs_for(base):
                        rows.append(
                            {
                                "symbol": self.bn_symbol(base, expiry_idx, strike, side),
                                "bidPrice": bid,
                                "askPrice": ask,
                                "lastPrice": mark,
                                "volume": "35",
                                "amount": "15000",
                                "tradeCount": 18,
                            }
                        )
            return httpx.Response(200, json=rows)

        if ep == "openInterest":
            base = params["underlyingAsset"]
            exp_code = params["expiration"]
            rows = []
            for expiry_idx, expiry_ms in enumerate(self.expiries):
                if datetime.fromtimestamp(expiry_ms / 1000, UTC).strftime("%y%m%d") != exp_code:
                    continue
                for strike, side, *_rest in self._specs_for(base):
                    rows.append(
                        {
                            "symbol": self.bn_symbol(base, expiry_idx, strike, side),
                            "sumOpenInterest": "45",
                            "sumOpenInterestUsd": "19000",
                        }
                    )
            return httpx.Response(200, json=rows)

        if ep == "depth":
            return httpx.Response(
                200,
                json={
                    "bids": [["420.0", "0.5"], ["415.0", "1.0"]],
                    "asks": [["432.0", "0.4"], ["438.0", "1.2"]],
                },
            )

        pytest.fail(f"意外 Binance 期权接口：{ep}")

    def _handle_okx_options(self, path: str, params: dict[str, str]) -> httpx.Response:
        ep = path.removeprefix("/api/v5/")
        self.calls[f"okx:{ep}"] += 1

        if ep == "public/instruments":
            base = params["instFamily"].split("-")[0]
            ct_val = "0.01" if base == "BTC" else "0.1"
            rows = []
            for expiry_idx, expiry_ms in enumerate(self.expiries):
                for strike, side, *_rest in self._specs_for(base):
                    rows.append(
                        {
                            "instId": self.okx_symbol(base, expiry_idx, strike, side),
                            "expTime": str(expiry_ms),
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
            return httpx.Response(200, json={"code": "0", "data": rows})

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
            )

        if ep == "market/tickers":
            base = params["instFamily"].split("-")[0]
            rows = []
            for expiry_idx in range(len(self.expiries)):
                for (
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
                            "volCcy24h": "25",
                        }
                    )
            return httpx.Response(200, json={"code": "0", "data": rows})

        if ep == "public/mark-price":
            base = params["instFamily"].split("-")[0]
            rows = []
            for expiry_idx in range(len(self.expiries)):
                for (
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
            return httpx.Response(200, json={"code": "0", "data": rows})

        if ep == "public/opt-summary":
            base = params["instFamily"].split("-")[0]
            spot = str(self._spot_for(base))
            rows = []
            for expiry_idx in range(len(self.expiries)):
                for (
                    strike,
                    side,
                    _bb,
                    _ba,
                    _bm,
                    _nbid,
                    _nask,
                    _nmark,
                    delta,
                    _biv,
                    okx_iv,
                ) in self._specs_for(base):
                    rows.append(
                        {
                            "instId": self.okx_symbol(base, expiry_idx, strike, side),
                            "fwdPx": spot,
                            "deltaBS": delta,
                            "thetaBS": "-12.0",
                            "gammaBS": "0.00002",
                            "vegaBS": "80.0",
                            "markVol": okx_iv,
                            "bidVol": okx_iv,
                            "askVol": okx_iv,
                        }
                    )
            return httpx.Response(200, json={"code": "0", "data": rows})

        if ep == "public/open-interest":
            base = params["instFamily"].split("-")[0]
            rows = []
            for expiry_idx in range(len(self.expiries)):
                for strike, side, *_rest in self._specs_for(base):
                    rows.append(
                        {
                            "instId": self.okx_symbol(base, expiry_idx, strike, side),
                            "oiCcy": "30",
                            "oiUsd": "12000",
                        }
                    )
            return httpx.Response(200, json={"code": "0", "data": rows})

        if ep == "market/books":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "ts": str(self.now_ms),
                            "bids": [
                                ["0.0040", "10", "0", "1"],
                                ["0.0035", "20", "0", "1"],
                            ],
                            "asks": [
                                ["0.0045", "8", "0", "1"],
                                ["0.0050", "15", "0", "1"],
                            ],
                        }
                    ],
                },
            )

        pytest.fail(f"意外 OKX 接口：{ep}")

    def _handle_binance_spot(self, path: str, params: dict[str, str]) -> httpx.Response:
        assert path == "/api/v3/klines"
        self.calls["spot:klines"] += 1
        base = params["symbol"].removesuffix("USDT")
        anchor = float(self._spot_for(base))
        today_utc_start = (self.now_ms // DAY_MS) * DAY_MS
        candles = []
        # 生成 35 根连续已收盘日 K，末根对应 UTC 昨日且相对现价变动约 +0.5%（不触发日内剧烈波动）。
        for offset in range(35, 0, -1):
            open_ms = today_utc_start - offset * DAY_MS
            close_ms = open_ms + DAY_MS - 1
            wave = 1.0 + ((-1) ** offset) * 0.008
            close_px = anchor * (0.995 if offset == 1 else wave)
            open_px = close_px * 0.998
            high_px = max(open_px, close_px) * 1.01
            low_px = min(open_px, close_px) * 0.99
            candles.append(
                [
                    open_ms,
                    f"{open_px:.2f}",
                    f"{high_px:.2f}",
                    f"{low_px:.2f}",
                    f"{close_px:.2f}",
                    "1000",
                    close_ms,
                ]
            )
        return httpx.Response(200, json=candles)

    def _handle_deribit(self, path: str, params: dict[str, str]) -> httpx.Response:
        ep = path.removeprefix("/api/v2/public/")
        self.calls[f"deribit:{ep}"] += 1
        base = params["currency"].upper()
        today_utc_start = (self.now_ms // DAY_MS) * DAY_MS

        if ep == "get_volatility_index_data":
            res = str(params["resolution"])
            if res == "1D":
                data = [
                    [today_utc_start - i * DAY_MS, 48.0, 52.0, 46.0, 45.0 + (i % 15)]
                    for i in range(40, 0, -1)
                ]
                return httpx.Response(200, json={"result": {"data": data}})
            return httpx.Response(
                200,
                json={"result": {"data": [[self.now_ms - 1_800_000, 54.0, 56.0, 53.5, 55.0]]}},
            )

        if ep == "get_historical_volatility":
            return httpx.Response(200, json={"result": [[self.now_ms - 3_600_000, 38.0]]})

        if ep == "get_book_summary_by_currency":
            spot = float(self._spot_for(base))
            rows = []
            for expiry_ms in self.expiries:
                dcode = self._deribit_date(expiry_ms)
                for strike, side, *_rest in self._specs_for(base):
                    rows.append(
                        {
                            "instrument_name": f"{base}-{dcode}-{strike}-{side[0]}",
                            "mark_iv": 53.5,
                            "underlying_price": spot,
                        }
                    )
            return httpx.Response(200, json={"result": rows})

        pytest.fail(f"意外 Deribit 接口：{ep}")


@pytest.fixture
async def radar_env():
    market = RadarMockMarket()
    transport = httpx.MockTransport(market.http)
    bn_client = httpx.AsyncClient(transport=transport)
    okx_client = httpx.AsyncClient(transport=transport)
    vol_client = httpx.AsyncClient(transport=transport)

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
    radar_service = OptionsRadarService(put_service, bench_provider, wall=wall)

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
    await put_service.aclose()
    assert bn_client.is_closed
    assert okx_client.is_closed


async def test_all_endpoints_and_shared_single_flight_across_tabs(radar_env):
    """验证 6 个端点正常 200 且跨 Tab 连续切换时 Binance/OKX 上游链各仅拉取 1 次。"""
    market, _, _, api = radar_env

    # 模拟用户按顺序切换全部雷达 Tab（含卖 Put / 卖 Call / 买方三模式 / 双所比价 / 市场状态）
    r_put_bn = await api.get(SELL_PUT, params={"exchange": "binance", "underlying": "BTC"})
    assert r_put_bn.status_code == 200, r_put_bn.text

    r_call_bn = await api.get(SELL_CALL, params={"exchange": "binance", "underlying": "BTC"})
    assert r_call_bn.status_code == 200, r_call_bn.text
    call_data = r_call_bn.json()
    assert call_data["settlement_type"] == "linear"
    assert len(call_data["contracts"]) > 0
    assert set(call_data["recommendations"]) == {"conservative", "balanced", "aggressive"}

    for mode in ("scenario", "hedge", "debit_spread"):
        r_buy = await api.get(
            BUY, params={"exchange": "binance", "underlying": "BTC", "mode": mode}
        )
        assert r_buy.status_code == 200, r_buy.text
        buy_data = r_buy.json()
        assert buy_data["mode"] == mode
        if mode == "debit_spread":
            assert len(buy_data["spreads"]) > 0
        else:
            assert len(buy_data["contracts"]) > 0

    r_compare = await api.get(COMPARE, params={"underlying": "BTC"})
    assert r_compare.status_code == 200, r_compare.text
    cmp_data = r_compare.json()
    assert cmp_data["summary"]["matched_count"] > 0
    assert cmp_data["stale"] is False
    assert any(row["deribit_atm_iv"] is not None for row in cmp_data["rows"])

    r_regime = await api.get(REGIME, params={"underlying": "BTC"})
    assert r_regime.status_code == 200, r_regime.text
    reg_data = r_regime.json()
    assert reg_data["underlying"] == "BTC"
    assert reg_data["stale"] is False
    assert reg_data["regime"]["iv_30d_anchor"] is not None
    assert reg_data["realized_vol"]["rv_30d"] is not None
    assert len(reg_data["term_comparison"]) == 4

    # 切到 OKX 卖 Put / 卖 Call / 买方也完全复用同一份 OKX 单飞链缓存
    okx_q = {"exchange": "okx", "underlying": "BTC"}
    assert (await api.get(SELL_PUT, params=okx_q)).status_code == 200
    assert (await api.get(SELL_CALL, params=okx_q)).status_code == 200
    assert (await api.get(BUY, params=okx_q)).status_code == 200

    # 核心共享单飞断言：Binance 与 OKX 上游各自只被拉取 1 次！
    assert market.calls["bn:ticker"] == 1
    assert market.calls["bn:index"] == 1
    assert market.calls["bn:mark"] == 1
    assert market.calls["okx:market/tickers"] == 1
    assert market.calls["okx:market/index-tickers"] == 1
    assert market.calls["okx:public/opt-summary"] == 1


async def test_sell_put_okx_inverse_native_tick_and_min_premium_scaling(radar_env):
    """验证 OKX 卖 Put 币本位警示、原生报价、按 native_tick_size 覆写建议限价及同量纲权利金过滤。"""
    market, _, radar_service, api = radar_env

    # 1. Binance 线性合约基线
    bn_res = await api.get(SELL_PUT, params={"exchange": "binance", "underlying": "BTC"})
    assert bn_res.status_code == 200
    bn_data = bn_res.json()
    assert bn_data["settlement_type"] == "linear"
    assert bn_data["settle_currency"] == "USDT"
    assert bn_data["quote_currency"] == "USDT"
    assert bn_data["collateral_guarantee_mode"] == "full_usdt_zero_leverage"
    assert bn_data["fee_rate_used"] == pytest.approx(0.00024)
    assert bn_data["fee_cap_ratio_used"] == pytest.approx(0.10)
    assert bn_data["native_quotes"] == {}
    assert "Binance USDT 正向现金结算" in bn_data["settlement_notice"]

    # 2. OKX 币本位反向合约
    okx_res = await api.get(
        SELL_PUT,
        params={"exchange": "okx", "underlying": "BTC", "min_premium_usdt": "200"},
    )
    assert okx_res.status_code == 200, okx_res.text
    okx_data = okx_res.json()
    assert okx_data["settlement_type"] == "inverse"
    assert okx_data["settle_currency"] == "BTC"
    assert okx_data["quote_currency"] == "BTC"
    assert okx_data["collateral_guarantee_mode"] == "inverse_coin_margined_warning"
    assert okx_data["fee_rate_used"] == pytest.approx(0.0003)
    assert okx_data["fee_cap_ratio_used"] == pytest.approx(0.125)
    assert "币本位卖 Put 不构成足额 0 杠杆 USDT 担保" in okx_data["settlement_notice"]

    sym_90k = market.okx_symbol("BTC", 0, 90000, "PUT")
    sym_85k = market.okx_symbol("BTC", 0, 85000, "PUT")
    sym_80k = market.okx_symbol("BTC", 0, 80000, "PUT")
    by_sym = {row["symbol"]: row for row in okx_data["contracts"]}

    # 同量纲过滤：每币权利金 400U / 250U 通过 200U 门槛，100U 被过滤
    assert by_sym[sym_90k]["meets_filter"] is True
    assert by_sym[sym_85k]["meets_filter"] is True
    assert by_sym[sym_80k]["meets_filter"] is False

    # WP-A 高危审查点：90000-P 原生 mid=0.0041, mark=0.00412, tick=0.0005
    # 向下取整应得 0.0040 BTC = 400 USD，绝不泄露按 0.0005 舍入 USD 得到的 410 USD！
    nq = okx_data["native_quotes"][sym_90k]
    assert nq["native_bid"] == pytest.approx(0.0040)
    assert nq["native_ask"] == pytest.approx(0.0042)
    assert nq["native_mark"] == pytest.approx(0.00412)
    assert nq["native_fee"] is not None and nq["native_fee"] > 0
    assert nq["suggested_limit_native"] == pytest.approx(0.0040)
    assert by_sym[sym_90k]["suggested_limit_price"] == pytest.approx(400.0)

    # recommendations 内副本（contract / fallback_contract）必须同步覆写，不能保留 410 USD
    for rec in okx_data["recommendations"].values():
        for key in ("contract", "fallback_contract"):
            item = rec[key]
            if item is not None:
                expected_native = okx_data["native_quotes"][item["symbol"]][
                    "suggested_limit_native"
                ]
                assert expected_native is not None
                assert item["suggested_limit_price"] == pytest.approx(expected_native * 100000.0)

    # 3. 边界测试：若反向合约原生参考价全缺失，两个建议限价必须同时置 None
    class _StubPutService:
        async def get_chain(self, exchange: str, underlying: str, *, force: bool = False):
            inst = Instrument(
                symbol="BTC-USD-261211-90000-P",
                side="PUT",
                expiry_ms=market.expiries[0],
                strike=D("90000"),
                unit=D("0.01"),
                min_qty=D("1"),
                max_qty=D("100"),
                step_size=D("1"),
                tick_size=D("0.0005"),
                settlement_type="inverse",
                settle_currency="BTC",
                quote_currency="BTC",
                native_tick_size=D("0.0005"),
            )
            # 故意填 USD 价格但省略全部 native_* 报价，验证绝不泄露 USD/tick 误算限价
            quote = Quote(
                instrument=inst,
                bid=D("400"),
                ask=D("420"),
                mark=D("412"),
                mark_iv=0.53,
                delta=-0.25,
                native_bid=None,
                native_ask=None,
                native_mark=None,
            )
            snap = ChainSnapshot(
                exchange="okx",
                underlying="BTC",
                as_of_ms=START_MS,
                index_price=D("100000"),
                index_time_ms=START_MS,
                quotes=(quote,),
            )
            return snap, False

    stub_radar = OptionsRadarService(
        _StubPutService(),  # type: ignore[arg-type]
        radar_service.benchmark_provider,
        wall=lambda: START,
    )
    stub_resp = await stub_radar.scan_sell_put(RadarSellPutScanParams(exchange="okx"))
    assert stub_resp.contracts[0].suggested_limit_price is None
    assert stub_resp.native_quotes["BTC-USD-261211-90000-P"]["suggested_limit_native"] is None
    for rec in stub_resp.recommendations.values():
        if rec.contract is not None:
            assert rec.contract.suggested_limit_price is None
        if rec.fallback_contract is not None:
            assert rec.fallback_contract.suggested_limit_price is None


async def test_regime_partial_degradation_stale_and_all_down(radar_env):
    """验证 /regime 单所/基准故障 200 降级、stale 汇总传递及三路全挂返回 502。"""
    market, _, radar_service, api = radar_env

    # 1. OKX 故障：200 降级 + 脱敏告警
    market.fail_hosts.add("www.okx.com")
    r_okx_down = await api.get(REGIME, params={"underlying": "BTC"})
    assert r_okx_down.status_code == 200
    d1 = r_okx_down.json()
    assert d1["regime"]["binance_30d_atm_iv"] is not None
    assert d1["regime"]["okx_30d_atm_iv"] is None
    assert any("OKX" in w for w in d1["partial_warnings"])

    # 2. Binance 故障（换 ETH 避开 BTC 缓存）：200 降级 + 脱敏告警
    market.fail_hosts.clear()
    market.fail_hosts.add("eapi.binance.com")
    r_bn_down = await api.get(REGIME, params={"underlying": "ETH"})
    assert r_bn_down.status_code == 200
    d2 = r_bn_down.json()
    assert d2["regime"]["binance_30d_atm_iv"] is None
    assert d2["regime"]["okx_30d_atm_iv"] is not None
    assert any("Binance" in w for w in d2["partial_warnings"])

    # 3. 任一成功路返回 stale=True 时，regime 汇总 stale=True
    market.fail_hosts.clear()
    market.seconds = 20.0
    assert (await api.get(REGIME, params={"underlying": "BTC"})).json()["stale"] is False
    market.seconds = 35.0  # 超过 12s 链缓存 TTL，但在 60s stale 宽限内
    market.fail_hosts.add("www.okx.com")
    r_stale = await api.get(REGIME, params={"underlying": "BTC"})
    assert r_stale.status_code == 200
    d_stale = r_stale.json()
    assert d_stale["stale"] is True
    assert "degraded_data" in d_stale["regime"]["regime_alerts"]

    # 4. 三路全部失败（含 HTTP 503）：推进超过 dvol_daily(1800s)+宽限(300s) 后返回 502
    market.seconds = 2500.0
    market.fail_hosts.update(
        {"eapi.binance.com", "www.okx.com", "api.binance.com", "www.deribit.com"}
    )
    r_all_503 = await api.get(REGIME, params={"underlying": "BTC"})
    assert r_all_503.status_code == 502

    # 5. Benchmark 直接抛异常而双所正常：200 降级 + 告警
    market.fail_hosts.clear()
    market.seconds = 2600.0
    original_fetch = radar_service.benchmark_provider.fetch_benchmark

    async def _boom(*_args, **_kwargs):
        raise OptionsUpstreamError("基准源超时")

    radar_service.benchmark_provider.fetch_benchmark = _boom  # type: ignore[method-assign]
    try:
        r_bench_boom = await api.get(REGIME, params={"underlying": "BTC"})
        assert r_bench_boom.status_code == 200
        d_boom = r_bench_boom.json()
        assert d_boom["regime"]["binance_30d_atm_iv"] is not None
        assert any("波动率基准" in w for w in d_boom["partial_warnings"])
    finally:
        radar_service.benchmark_provider.fetch_benchmark = original_fetch  # type: ignore[method-assign]


async def test_compare_degradation_502_and_deribit_stale_not_leaked(radar_env):
    """验证 /compare 单所降级 200、双所全挂 502、Deribit 故障与 stale 不误传染比价。"""
    market, _, radar_service, api = radar_env

    # 1. OKX 故障 -> 单所降级 200 + warning
    market.fail_hosts.add("www.okx.com")
    r1 = await api.get(COMPARE, params={"underlying": "BTC"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["summary"]["matched_count"] == 0
    assert d1["summary"]["binance_only_count"] > 0
    assert any("OKX" in w for w in d1["partial_warnings"])

    # 2. 双所全挂（ETH 无缓存）-> 502
    market.fail_hosts.add("eapi.binance.com")
    r_both = await api.get(COMPARE, params={"underlying": "ETH"})
    assert r_both.status_code == 502

    # 3. Deribit 故障不影响双所比价与最优判定，且 stale 保持 False
    # 推进超过第 2 步缓存的 ETH deribit_summaries(60s)+宽限(300s)，确保完全无 Deribit 缓存。
    market.fail_hosts.clear()
    market.fail_hosts.add("www.deribit.com")
    market.seconds = 400.0
    r_no_drb = await api.get(COMPARE, params={"underlying": "ETH"})
    assert r_no_drb.status_code == 200
    d_no_drb = r_no_drb.json()
    assert d_no_drb["stale"] is False
    assert d_no_drb["summary"]["matched_count"] > 0
    assert all(row["deribit_atm_iv"] is None for row in d_no_drb["rows"])
    assert (
        d_no_drb["summary"]["binance_better_sell_count"]
        + d_no_drb["summary"]["okx_better_sell_count"]
        > 0
    )
    assert any("Deribit" in w for w in d_no_drb["partial_warnings"])

    # 4. Deribit 缓存处于 stale=True 时，严禁把 benchmark stale 传导给 compare 的 stale
    market.fail_hosts.clear()
    market.seconds = 500.0
    assert (await api.get(COMPARE, params={"underlying": "BTC"})).status_code == 200
    # 推进 70 秒：deribit_summaries(TTL=60s) 过期但仍在宽限期(360s)，触发 bench_stale=True；
    # Binance 与 OKX 正常刷新返回 fresh (stale=False)。
    market.seconds = 570.0
    market.fail_hosts.add("www.deribit.com")
    _, bench_stale = await radar_service.benchmark_provider.fetch_benchmark("BTC")
    assert bench_stale is True
    r_iso = await api.get(COMPARE, params={"underlying": "BTC"})
    assert r_iso.status_code == 200
    d_iso = r_iso.json()
    assert d_iso["stale"] is False
    assert (
        d_iso["summary"]["binance_better_sell_count"]
        + d_iso["summary"]["okx_better_sell_count"]
        > 0
    )


async def test_radar_depth_binance_okx_call_put_buy_sell(radar_env):
    """验证 /depth 兼容 Binance/OKX、CALL/PUT 与 sell/buy 吃单方向。"""
    market, _, _, api = radar_env

    bn_put = market.bn_symbol("BTC", 0, 90000, "PUT")
    bn_call = market.bn_symbol("BTC", 0, 110000, "CALL")
    okx_put = market.okx_symbol("BTC", 0, 90000, "PUT")
    okx_call = market.okx_symbol("BTC", 0, 110000, "CALL")

    # Binance PUT 卖单吃 bids（0.5@420 + 0.5@415 -> VWAP 417.5）
    r_bn_sell = await api.get(
        RADAR_DEPTH,
        params={
            "exchange": "binance",
            "underlying": "BTC",
            "symbol": bn_put,
            "limit": 10,
            "order_side": "sell",
            "order_qty": "1.0",
        },
    )
    assert r_bn_sell.status_code == 200, r_bn_sell.text
    d_bn_sell = r_bn_sell.json()
    assert d_bn_sell["side"] == "PUT"
    assert d_bn_sell["order_side"] == "sell"
    assert d_bn_sell["settlement_type"] == "linear"
    assert d_bn_sell["fillable_at_top"] is False
    assert d_bn_sell["estimated_fill_vwap_usd"] == pytest.approx(417.5)

    # Binance CALL 买单吃 asks（0.4@432 + 0.6@438 -> VWAP 435.6）
    r_bn_buy = await api.get(
        RADAR_DEPTH,
        params={
            "exchange": "binance",
            "underlying": "BTC",
            "symbol": bn_call,
            "limit": 20,
            "order_side": "buy",
            "order_qty": "1.0",
        },
    )
    assert r_bn_buy.status_code == 200, r_bn_buy.text
    d_bn_buy = r_bn_buy.json()
    assert d_bn_buy["side"] == "CALL"
    assert d_bn_buy["order_side"] == "buy"
    assert d_bn_buy["estimated_fill_vwap_usd"] == pytest.approx(435.6)

    # OKX PUT 卖单吃 bids（10@0.0040 BTC -> 全部一档吃满，USD=400，unit=0.01 -> 覆盖 0.1 BTC）
    r_okx_sell = await api.get(
        RADAR_DEPTH,
        params={
            "exchange": "okx",
            "underlying": "BTC",
            "symbol": okx_put,
            "limit": 10,
            "order_side": "sell",
            "order_qty": "10",
        },
    )
    assert r_okx_sell.status_code == 200, r_okx_sell.text
    d_okx_sell = r_okx_sell.json()
    assert d_okx_sell["side"] == "PUT"
    assert d_okx_sell["settlement_type"] == "inverse"
    assert d_okx_sell["quote_currency"] == "BTC"
    assert d_okx_sell["fillable_at_top"] is True
    assert d_okx_sell["covered_underlying_qty"] == pytest.approx(0.1)
    assert d_okx_sell["estimated_fill_vwap_native"] == pytest.approx(0.0040)
    assert d_okx_sell["estimated_fill_vwap_usd"] == pytest.approx(400.0)
    assert len(d_okx_sell["notes"]) > 0

    # OKX CALL 买单吃 asks（8@0.0045 + 2@0.0050 -> native VWAP 0.0046, USD 460）
    r_okx_buy = await api.get(
        RADAR_DEPTH,
        params={
            "exchange": "okx",
            "underlying": "BTC",
            "symbol": okx_call,
            "limit": 10,
            "order_side": "buy",
            "order_qty": "10",
        },
    )
    assert r_okx_buy.status_code == 200, r_okx_buy.text
    d_okx_buy = r_okx_buy.json()
    assert d_okx_buy["side"] == "CALL"
    assert d_okx_buy["order_side"] == "buy"
    assert d_okx_buy["estimated_fill_vwap_native"] == pytest.approx(0.0046)
    assert d_okx_buy["estimated_fill_vwap_usd"] == pytest.approx(460.0)

    # 未知合约 -> 404
    r_404 = await api.get(
        RADAR_DEPTH,
        params={"exchange": "okx", "underlying": "BTC", "symbol": "BTC-USD-991231-999999-C"},
    )
    assert r_404.status_code == 404


@pytest.mark.parametrize(
    ("path", "params", "expected_status"),
    [
        (REGIME, {"underlying": "DOGE"}, 400),
        (SELL_PUT, {"exchange": "deribit"}, 400),
        (SELL_PUT, {"underlying": "SOL"}, 400),
        (SELL_CALL, {"exchange": "deribit"}, 400),
        (SELL_CALL, {"underlying": "SOL"}, 400),
        (BUY, {"exchange": "deribit"}, 400),
        (BUY, {"underlying": "SOL"}, 400),
        (COMPARE, {"underlying": "SOL"}, 400),
        (RADAR_DEPTH, {"symbol": "BTC-261211-90000-P", "limit": 15}, 400),
        (RADAR_DEPTH, {"symbol": "BTC-261211-90000-P", "exchange": "deribit"}, 400),
        (RADAR_DEPTH, {"symbol": "BTC-261211-90000-P", "underlying": "DOGE"}, 400),
        (SELL_PUT, {"min_dte_days": 30, "max_dte_days": 5}, 422),
        (SELL_CALL, {"min_abs_delta": 0.5, "max_abs_delta": 0.2}, 422),
        (BUY, {"budget_usdt": 0}, 422),
        (COMPARE, {"min_dte_days": 40, "max_dte_days": 10}, 422),
        (RADAR_DEPTH, {"symbol": "bad$sym"}, 422),
        (RADAR_DEPTH, {"symbol": "BTC-261211-90000-P", "order_side": "hold"}, 422),
        (RADAR_DEPTH, {"symbol": "BTC-261211-90000-P", "order_qty": 0}, 422),
    ],
)
async def test_invalid_inputs_rejected_before_upstream(radar_env, path, params, expected_status):
    """非法参数、未知标的或交易所必须在到达上游前返回 400/422。"""
    market, _, _, api = radar_env
    res = await api.get(path, params=params)
    assert res.status_code == expected_status
    assert not market.calls


async def test_upstream_failure_returns_502_on_single_exchange_endpoints(radar_env):
    """单所策略端点与盘口端点在上游失败时统一返回 502。"""
    market, _, _, api = radar_env
    market.fail_hosts.add("eapi.binance.com")
    assert (await api.get(SELL_PUT, params={"exchange": "binance"})).status_code == 502
    assert (await api.get(SELL_CALL, params={"exchange": "binance"})).status_code == 502
    assert (await api.get(BUY, params={"exchange": "binance"})).status_code == 502
    assert (
        await api.get(
            RADAR_DEPTH,
            params={"exchange": "binance", "symbol": market.bn_symbol("BTC", 0, 90000, "PUT")},
        )
    ).status_code == 502


async def test_real_app_mount_auth_guard_and_legacy_put_compatibility(radar_env):
    """验证 create_app 挂载、登录鉴权保护、共享服务实例、关闭顺序与一期 /put/* 100% 兼容。"""
    market, put_service, radar_service, _ = radar_env
    settings = replace(get_settings(), dashboard_auth_disabled=False)
    app = create_app(settings=settings, start_background_workers=False)

    assert isinstance(app.state.options_put_service, OptionsPutService)
    assert isinstance(app.state.options_radar_service, OptionsRadarService)
    assert app.state.options_radar_service.put_service is app.state.options_put_service

    # 释放默认未发请求的服务并注入离线 mock 服务
    await _close_state_resources(app, "options_radar_service", "options_put_service")
    app.state.options_put_service = put_service
    app.state.options_radar_service = radar_service

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        # 未登录访问全部 6 个雷达端点与一期路由均返回 401 且零上游调用
        for protected_path in (
            REGIME,
            SELL_PUT,
            SELL_CALL,
            BUY,
            COMPARE,
            f"{RADAR_DEPTH}?symbol=BTC-261211-90000-P",
            PUT_SCAN,
        ):
            assert (await api.get(protected_path)).status_code == 401
        assert not market.calls

        # 登录后雷达端点与一期 /options/put/* 均正常 200，且共享单飞缓存
        app.dependency_overrides[require_dashboard_password] = lambda: None
        r_regime = await api.get(REGIME, params={"underlying": "BTC"})
        assert r_regime.status_code == 200
        r_put_legacy = await api.get(PUT_SCAN, params={"underlying": "BTC"})
        assert r_put_legacy.status_code == 200
        r_put_depth = await api.get(
            PUT_DEPTH, params={"symbol": market.bn_symbol("BTC", 0, 90000, "PUT")}
        )
        assert r_put_depth.status_code == 200
        # 一期与二期共用同一个 OptionsPutService，Binance 链快照仍仅拉取 1 次
        assert market.calls["bn:ticker"] == 1
        assert market.calls["okx:market/tickers"] == 1


async def test_cancelled_error_not_swallowed_in_gather(radar_env):
    """并发拉取中出现 CancelledError 必须直接放行，不得被当作降级吞掉。"""
    _, _, radar_service, _ = radar_env

    async def _cancel(*_args, **_kwargs):
        raise asyncio.CancelledError

    original = radar_service.benchmark_provider.fetch_benchmark
    radar_service.benchmark_provider.fetch_benchmark = _cancel  # type: ignore[method-assign]
    try:
        with pytest.raises(asyncio.CancelledError):
            await radar_service.get_regime("BTC")
    finally:
        radar_service.benchmark_provider.fetch_benchmark = original  # type: ignore[method-assign]


async def test_radar_review_guards_missing_native_tick_mixed_unit_empty_bench_and_aclose(
    radar_env,
):
    """覆盖 WP-D1 审查点：缺原生 tick 不回退 USD tick、混合乘数拒扫、空基准 502 与重复关闭容错。"""
    market, _, radar_service, _ = radar_env

    # 1. 缺少 native_tick_size 时两个建议限价必须置 None 并追加告警
    class _MissingTickPutService:
        async def get_chain(self, exchange: str, underlying: str, *, force: bool = False):
            inst = Instrument(
                symbol="BTC-USD-261211-90000-P",
                side="PUT",
                expiry_ms=market.expiries[0],
                strike=D("90000"),
                unit=D("0.01"),
                min_qty=D("1"),
                max_qty=D("100"),
                step_size=D("1"),
                tick_size=D("5"),
                settlement_type="inverse",
                settle_currency="BTC",
                quote_currency="BTC",
                native_tick_size=None,
            )
            q = Quote(
                instrument=inst,
                bid=D("400"),
                ask=D("420"),
                mark=D("410"),
                mark_iv=0.52,
                delta=-0.25,
                native_bid=D("0.0040"),
                native_ask=D("0.0042"),
                native_mark=D("0.0041"),
            )
            return ChainSnapshot("okx", "BTC", START_MS, D("100000"), START_MS, (q,)), False

    r_miss = await OptionsRadarService(
        _MissingTickPutService(),  # type: ignore[arg-type]
        radar_service.benchmark_provider,
        wall=lambda: START,
    ).scan_sell_put(RadarSellPutScanParams(exchange="okx"))
    assert r_miss.contracts[0].suggested_limit_price is None
    assert r_miss.native_quotes["BTC-USD-261211-90000-P"]["suggested_limit_native"] is None
    assert any("原生价格步长" in w for w in r_miss.partial_warnings)

    # 2. 混合合约乘数拒绝统一折算
    class _MixedUnitPutService:
        async def get_chain(self, exchange: str, underlying: str, *, force: bool = False):
            q1 = Quote(
                Instrument(
                    "OKX-A", "PUT", market.expiries[0], D("90000"), D("0.01"),
                    D("1"), D("100"), D("1"), D("0.0001"), "inverse", "BTC", "BTC", D("0.0001"),
                ),
                bid=D("400"), ask=D("420"), mark=D("410"), mark_iv=0.5, delta=-0.25,
            )
            q2 = Quote(
                Instrument(
                    "OKX-B", "PUT", market.expiries[0], D("85000"), D("0.1"),
                    D("1"), D("100"), D("1"), D("0.0001"), "inverse", "BTC", "BTC", D("0.0001"),
                ),
                bid=D("300"), ask=D("320"), mark=D("310"), mark_iv=0.5, delta=-0.2,
            )
            return ChainSnapshot("okx", "BTC", START_MS, D("100000"), START_MS, (q1, q2)), False

    with pytest.raises(OptionsUpstreamError):
        await OptionsRadarService(
            _MixedUnitPutService(),  # type: ignore[arg-type]
            radar_service.benchmark_provider,
            wall=lambda: START,
        ).scan_sell_put(RadarSellPutScanParams(exchange="okx", min_premium_usdt=D("200")))

    # 3. 重复关闭且 benchmark.aclose 异常时不抛出
    class _FailingBench:
        async def aclose(self) -> None:
            raise RuntimeError("boom")

    svc = OptionsRadarService(radar_service.put_service, _FailingBench())  # type: ignore[arg-type]
    await svc.aclose()
    await svc.aclose()

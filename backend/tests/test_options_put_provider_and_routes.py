"""离线测试币安字段、分层缓存、单飞、降级和 ASGI 接口。"""

import asyncio
from collections import Counter
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes_options_put import router
from app.models.options_put import ScanParams
from app.services.options.cache import OptionsPutService
from app.services.options.providers.base import OptionsProviderRegistry
from app.services.options.providers.binance import BinanceOptionsProvider

START = int(datetime(2026, 12, 4, 8, tzinfo=UTC).timestamp())


class Market:
    def __init__(self):
        self.seconds = 0
        self.calls = Counter()
        self.bad = set()
        self.fail_oi = set()
        self.active_oi = self.peak_oi = 0
        self.bids = [["9", "0.2"], ["10", "0.03"], ["10.00", "0.07"]]
        self.rows = []
        for base in ("BTC", "ETH"):
            for day in range(7, 13):
                expiry = START + day * 86400
                code = datetime.fromtimestamp(expiry, UTC).strftime("%y%m%d")
                for side in ("PUT", "CALL"):
                    self.rows.append(
                        {
                            "symbol": f"{base}-{code}-90000-{side[0]}",
                            "side": side,
                            "strikePrice": "90000",
                            "expiryDate": expiry * 1000,
                            "underlying": base + "USDT",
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
        self.rows.extend(
            self.rows[0] | change
            for change in [
                {"status": "BREAK", "symbol": "STOPPED"},
                {"quoteAsset": "BTC", "symbol": "INVERSE"},
                {"expiryDate": START * 1000, "symbol": "EXPIRED"},
            ]
        )

    async def http(self, req):
        assert req.url.host == "eapi.binance.com" and req.method == "GET"
        path = req.url.path.removeprefix("/eapi/v1/")
        params = dict(req.url.params)
        self.calls[path] += 1
        if path in self.bad:
            return httpx.Response(503)
        if path == "exchangeInfo":
            data = {"optionSymbols": self.rows}
        elif path == "index":
            assert params["underlying"] in ("BTCUSDT", "ETHUSDT")
            data = {"indexPrice": "100000.00", "time": START * 1000}
        elif path == "mark":
            data = [
                {
                    "symbol": r["symbol"],
                    "markPrice": "410",
                    "bidIV": "0.00000060",
                    "askIV": "5.1",
                    "markIV": "0.52",
                    "delta": "-0.22",
                    "theta": "-1",
                    "gamma": "0.2",
                    "vega": "0.8",
                }
                for r in self.rows
            ]
        elif path == "ticker":
            data = [
                {
                    "symbol": r["symbol"],
                    "bidPrice": "400",
                    "askPrice": "412",
                    "lastPrice": "411",
                    "volume": "12",
                    "amount": "4800",
                    "tradeCount": 9,
                }
                for r in self.rows
            ]
        elif path == "openInterest":
            base, code = params["underlyingAsset"], params["expiration"]
            assert base in ("BTC", "ETH") and code.isdigit() and len(code) == 6
            self.active_oi += 1
            self.peak_oi = max(self.peak_oi, self.active_oi)
            try:
                await asyncio.sleep(0)
                if code in self.fail_oi:
                    return httpx.Response(503)
                data = [
                    {"symbol": r["symbol"], "sumOpenInterest": "21", "sumOpenInterestUsd": "8400"}
                    for r in self.rows
                    if r["symbol"].startswith(f"{base}-{code}-")
                ]
            finally:
                self.active_oi -= 1
        elif path == "depth":
            assert params["symbol"] == self.rows[0]["symbol"]
            data = {"bids": self.bids, "asks": [["11", "3"]]}
        else:
            pytest.fail(f"意外请求 {path}")
        return httpx.Response(200, json=data)


@pytest.fixture
async def env():
    market = Market()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(market.http))

    def clock():
        return market.seconds

    def wall():
        return START + market.seconds

    provider = BinanceOptionsProvider(upstream, clock=clock, wall=wall)
    service = OptionsPutService(OptionsProviderRegistry([provider]), clock=clock, wall=wall)
    app = FastAPI()
    app.state.options_put_service = service
    app.include_router(router, prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        yield market, service, api
    await service.aclose()
    assert upstream.is_closed


SCAN = "/api/options/put/scan"
DEPTH = "/api/options/put/depth"


async def test_normalization_registry_and_partial_oi(env):
    m, _, api = env
    m.fail_oi.add("261212")
    res = await api.get(SCAN)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["underlying"] == "BTC" and data["index_price"] == 100000
    assert data["index_time_ms"] == START * 1000 and not data["stale"]
    assert "261212" in data["partial_warnings"][0]
    assert m.peak_oi == 4 and m.calls["depth"] == 0
    assert len(data["contracts"]) == 6
    for r in data["contracts"]:
        assert r["symbol"].startswith("BTC-") and r["symbol"].endswith("-P")
        assert r["min_qty"] == r["step_size"] == 0.01 and r["tick_size"] == 0.1
        assert r["bid_iv"] is r["ask_iv"] is None
        assert r["mark_iv"] == 0.52 and r["gamma"] == 0.2 and r["vega"] == 0.8
        assert r["last"] == 411 and r["amount"] == 4800 and r["trade_count"] == 9
        assert r["fee_per_contract"] == 24
        if "261212" in r["symbol"]:
            assert r["open_interest"] is r["open_interest_usd"] is None
        else:
            assert r["open_interest"] == 21 and r["open_interest_usd"] == 8400
    assert (await api.get(SCAN, params={"underlying": "eth"})).json()["underlying"] == "ETH"


async def test_single_flight_ttls_and_per_request_budget(env):
    m, service, _ = env
    p = ScanParams(force=True)
    scans = await asyncio.gather(*(service.scan(p) for _ in range(12)))
    assert len(scans) == 12 and m.calls["ticker"] == 1
    m.seconds = 2.99
    await service.scan(p)
    assert m.calls["ticker"] == 1
    m.seconds = 3
    await service.scan(p)
    assert m.calls["ticker"] == 2 and m.calls["openInterest"] == 6
    m.seconds = 14.99
    snap = await service.scan(ScanParams(capital_usdt=1))
    assert all(r.sell_qty == 0 for r in snap.contracts) and m.calls["ticker"] == 2
    for now, tickers, oi, info in [(15, 3, 6, 1), (90, 4, 12, 1), (300, 5, 18, 2)]:
        m.seconds = now
        await service.scan(ScanParams())
        assert (m.calls["ticker"], m.calls["openInterest"], m.calls["exchangeInfo"]) == (
            tickers,
            oi,
            info,
        )


async def test_refresh_failure_does_not_extend_stale_window(env):
    m, _, api = env
    old = (await api.get(SCAN)).json()
    m.seconds = 12
    m.bad.add("index")
    for now in (12, 13, 60):
        m.seconds = now
        r = (await api.get(SCAN)).json()
        assert r["stale"] and r["as_of_ms"] == old["as_of_ms"]
    m.seconds = 60.001
    assert (await api.get(SCAN)).status_code == 502
    assert (await api.get(SCAN, params={"underlying": "ETH"})).status_code == 502
    m.seconds = 64
    m.bad.clear()
    assert not (await api.get(SCAN)).json()["stale"]


@pytest.mark.parametrize(
    ("path", "params", "status"),
    [
        (SCAN, {"exchange": "deribit"}, 400),
        (SCAN, {"underlying": "DOGE"}, 400),
        (SCAN, {"max_dte_days": 1}, 422),
        (SCAN, {"min_abs_delta": 0.9}, 422),
        (SCAN, {"pyramid_weights": "0,100"}, 422),
        (SCAN, {"fee_rate": "NaN"}, 422),
        (SCAN, {"capital_usdt": -1}, 422),
        (DEPTH, {}, 422),
        (DEPTH, {"symbol": "??"}, 422),
        (DEPTH, {"symbol": "BTC", "sell_qty": 0}, 422),
        (DEPTH, {"symbol": "BTC", "limit": -1}, 400),
        (DEPTH, {"symbol": "BTC", "exchange": "fake"}, 400),
        (DEPTH, {"symbol": "BTC", "underlying": "DOGE"}, 400),
    ],
)
async def test_invalid_inputs_do_not_reach_upstream(env, path, params, status):
    m, _, api = env
    assert (await api.get(path, params=params)).status_code == status
    assert not m.calls


@pytest.mark.parametrize("symbol", ["ETH-261211-90000-P", "UNKNOWN", "EXPIRED", "STOPPED"])
async def test_symbol_must_be_in_active_chain(env, symbol):
    m, _, api = env
    assert (await api.get(DEPTH, params={"symbol": symbol})).status_code == 404
    assert m.calls["depth"] == 0


async def test_depth_cache_and_partial_fill_vwap(env):
    m, _, api = env
    params = {"symbol": m.rows[0]["symbol"]}
    data = (await api.get(DEPTH, params=params)).json()
    assert data["bids"] == [[10, 0.1], [9, 0.2]] and data["fillable_at_bid1"] is None
    for qty, ratio, filled, vwap, at_bid in [
        (0.1, 1, 0.1, 10, True),
        (0.2, 1, 0.2, 9.5, False),
        (0.4, 0.75, 0.3, 28 / 3, False),
    ]:
        data = (await api.get(DEPTH, params=params | {"sell_qty": qty})).json()
        assert data["depth_coverage_ratio"] == ratio and data["filled_qty"] == filled
        assert data["fillable_at_bid1"] is at_bid
        assert data["estimated_fill_vwap"] == pytest.approx(vwap)
    assert m.calls["depth"] == 1
    m.seconds = 5
    m.bids = []
    data = (await api.get(DEPTH, params=params | {"sell_qty": "0.1"})).json()
    assert data["estimated_fill_vwap"] is None and data["depth_coverage_ratio"] == 0
    assert m.calls["depth"] == 2
    m.seconds = 10
    m.bad.add("depth")
    assert (await api.get(DEPTH, params=params)).status_code == 502


async def test_compact_cache_for_two_large_chains(env):
    """两个标的、六个到期日、每期百档行权价，核对常驻行情载荷。"""
    m, service, _ = env
    m.rows = [
        row | {"symbol": row["symbol"].replace("90000", str(k)), "strikePrice": str(k)}
        for row in m.rows
        if row["symbol"].endswith(("-P", "-C"))
        for k in range(70100, 100001, 300)
    ]
    for underlying in ("BTC", "ETH"):
        _, _, chain, _ = await service._chain("binance", underlying)
        assert len(chain.quotes) == 1200
    provider = service.registry.resolve("binance", "BTC")
    payload_bytes = sum(len(s.snapshot) for s in service._slots.values())
    payload_bytes += sum(len(blob) for _, blob in provider._info.values())
    payload_bytes += sum(len(blob) for _, blob in provider._oi.values())
    assert payload_bytes < 1_000_000


async def test_real_app_mount_and_guard(env):
    from dataclasses import replace

    from app.core.config import get_settings
    from app.core.security import require_dashboard_password
    from app.main import create_app

    m, service, _ = env
    settings = replace(get_settings(), dashboard_auth_disabled=False)
    app = create_app(settings=settings, start_background_workers=False)
    assert isinstance(app.state.options_put_service, OptionsPutService)
    app.state.options_put_service = service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        assert (await api.get(SCAN)).status_code == 401
        assert not m.calls
        app.dependency_overrides[require_dashboard_password] = lambda: None
        assert (await api.get(SCAN)).status_code == 200
        assert (await api.get(DEPTH, params={"symbol": m.rows[0]["symbol"]})).status_code == 200


async def test_depth_rejects_call_symbol_and_int_fields_degrade(env):
    m, _, api = env
    call_symbol = next(r["symbol"] for r in m.rows if r["side"] == "CALL" and r["underlying"] == "BTCUSDT")
    assert (await api.get(DEPTH, params={"symbol": call_symbol})).status_code == 404
    m.trade_count_override = "1.5"
    # _int 对非整型降级为 None，不阻断快照
    from app.services.options.providers.binance import _int

    assert _int("12") == 12
    assert _int("1.5") is None
    assert _int(True) is None
    assert _int("bad") is None

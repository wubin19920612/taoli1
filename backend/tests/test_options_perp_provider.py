"""永续参考行情提供器与 M2 套利数据契约全离线单元测试。"""

import asyncio
import gzip
from collections.abc import Callable
from decimal import Decimal
from unittest.mock import patch
from zlib import compress, decompress

import httpx
import pytest
from pydantic import ValidationError

from app.models.options_arb import (
    CalendarArbCandidate,
    CalendarArbParams,
    CalendarArbResponse,
    CalendarArbSummary,
    CrossArbCandidate,
    CrossArbParams,
    CrossArbResponse,
    CrossArbSummary,
    ParityArbCandidate,
    ParityArbParams,
    ParityArbResponse,
    ParityArbSummary,
    PerpLegSummary,
    PerpSnapshot,
)
from app.models.options_put import D
from app.services.options.providers import perp as perp_module
from app.services.options.providers.base import OptionsUpstreamError, UnsupportedMarket
from app.services.options.providers.perp import (
    FUNDING_INFO_CODEC,
    HOUR_MS,
    MAX_FUTURE_TS_SKEW_MS,
    PERP_SNAPSHOT_CODEC,
    PerpReferenceProvider,
    calc_funding_apr_pct,
)

NOW_MS = 1_780_000_000_000


class _Clock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ChunkedAsyncStream(httpx.AsyncByteStream):
    """可控分块异步字节流，用于验证流式字节上限与拒绝压缩时不读取流。"""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks
        self.yielded_chunks = 0

    async def __aiter__(self):
        for chunk in self._chunks:
            self.yielded_chunks += 1
            yield chunk

    async def aclose(self) -> None:
        return None


class _MockPerpUpstream:
    """可控离线永续上游桩（支持延迟、故障注入、响应覆写、原始响应钩子与外呼计数）。"""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {
            "bn_book": 0,
            "bn_premium": 0,
            "bn_funding_info": 0,
            "okx_ticker": 0,
            "okx_funding": 0,
        }
        self.fail: set[str] = set()
        self.overrides: dict[str, object] = {}
        self.raw_overrides: dict[str, Callable[[httpx.Request], httpx.Response]] = {}
        self.seen_accept_encodings: list[str | None] = []
        self.gate: asyncio.Event | None = None
        self.started: asyncio.Event | None = None
        self.on_request: Callable[[str], None] | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host
        path = request.url.path
        params = dict(request.url.params)
        self.seen_accept_encodings.append(request.headers.get("accept-encoding"))

        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()

        if host == "fapi.binance.com" and path == "/fapi/v1/ticker/bookTicker":
            self.counts["bn_book"] += 1
            if self.on_request is not None:
                self.on_request("bn_book")
            if "bn_book" in self.raw_overrides:
                return self.raw_overrides["bn_book"](request)
            if "bn_book" in self.fail:
                return httpx.Response(503, json={"msg": "unavailable"}, request=request)
            if "bn_book" in self.overrides:
                return httpx.Response(200, json=self.overrides["bn_book"], request=request)
            sym = params.get("symbol", "BTCUSDT")
            bid, ask = ("70000.50", "70001.00") if sym == "BTCUSDT" else ("3500.20", "3500.40")
            return httpx.Response(
                200,
                json={"symbol": sym, "bidPrice": bid, "askPrice": ask, "time": NOW_MS - 200},
                request=request,
            )

        if host == "fapi.binance.com" and path == "/fapi/v1/premiumIndex":
            self.counts["bn_premium"] += 1
            if self.on_request is not None:
                self.on_request("bn_premium")
            if "bn_premium" in self.raw_overrides:
                return self.raw_overrides["bn_premium"](request)
            if "bn_premium" in self.fail:
                return httpx.Response(502, json={"msg": "bad gateway"}, request=request)
            if "bn_premium" in self.overrides:
                return httpx.Response(200, json=self.overrides["bn_premium"], request=request)
            sym = params.get("symbol", "BTCUSDT")
            mark, idx = ("70002.25", "69998.75") if sym == "BTCUSDT" else ("3500.30", "3500.10")
            rate = "0.0001" if sym == "BTCUSDT" else "-0.0002"
            return httpx.Response(
                200,
                json={
                    "symbol": sym,
                    "markPrice": mark,
                    "indexPrice": idx,
                    "lastFundingRate": rate,
                    "nextFundingTime": NOW_MS + 4 * HOUR_MS,
                    "time": NOW_MS - 150,
                },
                request=request,
            )

        if host == "fapi.binance.com" and path == "/fapi/v1/fundingInfo":
            self.counts["bn_funding_info"] += 1
            if self.on_request is not None:
                self.on_request("bn_funding_info")
            if "bn_funding_info" in self.raw_overrides:
                return self.raw_overrides["bn_funding_info"](request)
            if "bn_funding_info" in self.fail:
                return httpx.Response(500, json={"msg": "internal error"}, request=request)
            if "bn_funding_info" in self.overrides:
                return httpx.Response(200, json=self.overrides["bn_funding_info"], request=request)
            return httpx.Response(
                200,
                json=[
                    {"symbol": "BTCUSDT", "fundingIntervalHours": 8},
                    {"symbol": "ETHUSDT", "fundingIntervalHours": 4},
                    {"symbol": "ALTUSDT", "fundingIntervalHours": 1},
                ],
                request=request,
            )

        if host == "www.okx.com" and path == "/api/v5/market/ticker":
            self.counts["okx_ticker"] += 1
            if self.on_request is not None:
                self.on_request("okx_ticker")
            if "okx_ticker" in self.raw_overrides:
                return self.raw_overrides["okx_ticker"](request)
            if "okx_ticker" in self.fail:
                return httpx.Response(503, json={"code": "50001", "data": []}, request=request)
            if "okx_ticker" in self.overrides:
                return httpx.Response(200, json=self.overrides["okx_ticker"], request=request)
            inst_id = params.get("instId", "BTC-USDT-SWAP")
            bid, ask, last = (
                ("70010.1", "70010.9", "70010.5")
                if inst_id == "BTC-USDT-SWAP"
                else ("3501.1", "3501.5", "3501.3")
            )
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "instId": inst_id,
                            "bidPx": bid,
                            "askPx": ask,
                            "last": last,
                            "ts": str(NOW_MS - 100),
                        }
                    ],
                },
                request=request,
            )

        if host == "www.okx.com" and path == "/api/v5/public/funding-rate":
            self.counts["okx_funding"] += 1
            if self.on_request is not None:
                self.on_request("okx_funding")
            if "okx_funding" in self.raw_overrides:
                return self.raw_overrides["okx_funding"](request)
            if "okx_funding" in self.fail:
                return httpx.Response(500, json={"code": "50000", "data": []}, request=request)
            if "okx_funding" in self.overrides:
                return httpx.Response(200, json=self.overrides["okx_funding"], request=request)
            inst_id = params.get("instId", "BTC-USDT-SWAP")
            interval_h = 8 if inst_id == "BTC-USDT-SWAP" else 4
            ft = NOW_MS + 2 * HOUR_MS
            nft = ft + interval_h * HOUR_MS
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "instId": inst_id,
                            "fundingRate": "0.00015",
                            "fundingTime": str(ft),
                            "nextFundingTime": str(nft),
                            "ts": str(NOW_MS - 50),
                        }
                    ],
                },
                request=request,
            )

        raise AssertionError(f"未预期请求: {url}")


def _make_provider(
    upstream: _MockPerpUpstream,
    clock: _Clock,
    *,
    wall_ms: int = NOW_MS,
    max_response_bytes: int = 4 * 1024 * 1024,
) -> PerpReferenceProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handle))
    return PerpReferenceProvider(
        client=client,
        clock=clock,
        wall=lambda: wall_ms / 1000.0,
        max_response_bytes=max_response_bytes,
    )


async def test_binance_and_okx_normal_fetch_exact_intervals_and_apr():
    upstream = _MockPerpUpstream()
    clock = _Clock(1000.0)
    provider = _make_provider(upstream, clock)
    try:
        # 1) Binance BTC (8h 精确周期) 与 ETH (4h 精确周期 + 负资金费)
        bn_btc, stale, warnings = await provider.fetch_perp("Binance", "btc")
        assert stale is False
        assert warnings == ()
        assert bn_btc.exchange == "binance"
        assert bn_btc.underlying == "BTC"
        assert bn_btc.symbol == "BTCUSDT"
        assert bn_btc.bid == D("70000.50")
        assert bn_btc.ask == D("70001.00")
        assert bn_btc.mark_price == D("70002.25")
        assert bn_btc.index_price == D("69998.75")
        assert bn_btc.bbo_as_of_ms == NOW_MS - 200
        assert bn_btc.funding_as_of_ms == NOW_MS - 150
        assert bn_btc.next_funding_time_ms == NOW_MS + 4 * HOUR_MS
        assert bn_btc.funding_rate == pytest.approx(0.0001)
        assert bn_btc.funding_interval_hours == 8
        assert bn_btc.funding_interval_assumed is False
        assert bn_btc.funding_apr_pct == pytest.approx(0.0001 * (24 / 8) * 365 * 100)

        # 验证 fundingInfo 独立 300s 压缩缓存复用且仅保留受支持标的（不含 ALTUSDT）
        bn_eth, stale_eth, warn_eth = await provider.fetch_perp("binance", "ETH")
        assert stale_eth is False
        assert warn_eth == ()
        assert bn_eth.funding_interval_hours == 4
        assert bn_eth.funding_interval_assumed is False
        assert bn_eth.funding_apr_pct == pytest.approx(-0.0002 * (24 / 4) * 365 * 100)
        assert upstream.counts["bn_funding_info"] == 1
        packed_info = provider._binance_funding_info.payload
        assert packed_info is not None
        assert b"ALTUSDT" not in decompress(packed_info)
        assert FUNDING_INFO_CODEC.unpack(packed_info) == {"BTCUSDT": 8, "ETHUSDT": 4}

        # 2) OKX BTC (8h) 与 ETH (4h)
        okx_btc, okx_stale, okx_warn = await provider.fetch_perp("OKX", "BTC")
        assert okx_stale is False
        assert okx_warn == ()
        assert okx_btc.exchange == "okx"
        assert okx_btc.symbol == "BTC-USDT-SWAP"
        assert okx_btc.bid == D("70010.1")
        assert okx_btc.ask == D("70010.9")
        assert okx_btc.bbo_as_of_ms == NOW_MS - 100
        assert okx_btc.funding_as_of_ms == NOW_MS - 50
        assert okx_btc.next_funding_time_ms == NOW_MS + 2 * HOUR_MS
        assert okx_btc.funding_rate == pytest.approx(0.00015)
        assert okx_btc.funding_interval_hours == 8
        assert okx_btc.funding_interval_assumed is False
        assert okx_btc.funding_apr_pct == pytest.approx(0.00015 * 3 * 365 * 100)

        okx_eth, _, _ = await provider.fetch_perp("okx", "eth")
        assert okx_eth.funding_interval_hours == 4
        assert okx_eth.funding_apr_pct == pytest.approx(0.00015 * 6 * 365 * 100)

        # 所有请求均显式声明 Accept-Encoding: identity
        assert upstream.seen_accept_encodings
        assert all(enc == "identity" for enc in upstream.seen_accept_encodings)
    finally:
        await provider.aclose()


async def test_strict_contract_identity_matching():
    upstream = _MockPerpUpstream()
    clock = _Clock(1500.0)
    provider = _make_provider(upstream, clock)
    try:
        # 1) Binance bookTicker 缺失 symbol / 错配 symbol / 小写不匹配 -> 直接拒收抛错
        for bad_book in (
            {"bidPrice": "70000.5", "askPrice": "70001.0", "time": NOW_MS},
            {"symbol": None, "bidPrice": "70000.5", "askPrice": "70001.0", "time": NOW_MS},
            {"symbol": "ETHUSDT", "bidPrice": "70000.5", "askPrice": "70001.0", "time": NOW_MS},
            {"symbol": "btcusdt", "bidPrice": "70000.5", "askPrice": "70001.0", "time": NOW_MS},
            {"symbol": 123, "bidPrice": "70000.5", "askPrice": "70001.0", "time": NOW_MS},
        ):
            upstream.overrides["bn_book"] = bad_book
            clock.advance(5.0)
            with pytest.raises(OptionsUpstreamError):
                await provider.fetch_perp("binance", "BTC")

        # 2) Binance premiumIndex 缺失/错配 symbol -> 保留有效 BBO，资金费置 None 并告警
        upstream.overrides.pop("bn_book", None)
        for bad_premium in (
            {
                "markPrice": "70002",
                "indexPrice": "70000",
                "lastFundingRate": "0.0001",
                "nextFundingTime": NOW_MS + HOUR_MS,
                "time": NOW_MS,
            },
            {
                "symbol": "ETHUSDT",
                "markPrice": "3500",
                "indexPrice": "3500",
                "lastFundingRate": "0.0001",
                "nextFundingTime": NOW_MS + HOUR_MS,
                "time": NOW_MS,
            },
        ):
            upstream.overrides["bn_premium"] = bad_premium
            clock.advance(15.0)
            summary, stale, warnings = await provider.fetch_perp("binance", "BTC")
            assert stale is False
            assert summary.bid == D("70000.50")
            assert summary.funding_rate is None
            assert summary.funding_apr_pct is None
            assert any("premiumIndex" in w for w in warnings)

        # 3) OKX ticker 缺失 instId 或仅有不匹配行 -> 拒收抛错
        for bad_rows in (
            [{"bidPx": "70010", "askPx": "70011", "ts": str(NOW_MS)}],
            [{"instId": None, "bidPx": "70010", "askPx": "70011", "ts": str(NOW_MS)}],
            [{"instId": "ETH-USDT-SWAP", "bidPx": "3500", "askPx": "3501", "ts": str(NOW_MS)}],
        ):
            upstream.overrides["okx_ticker"] = {"code": "0", "msg": "", "data": bad_rows}
            clock.advance(5.0)
            with pytest.raises(OptionsUpstreamError):
                await provider.fetch_perp("okx", "BTC")

        # 4) OKX ticker 多行响应中首行缺 instId、次行精确匹配 -> 跳过首行仅选中精确匹配行
        upstream.overrides["okx_ticker"] = {
            "code": "0",
            "msg": "",
            "data": [
                {"bidPx": "100", "askPx": "101", "ts": str(NOW_MS - 10)},
                {
                    "instId": "BTC-USDT-SWAP",
                    "bidPx": "70020.1",
                    "askPx": "70020.9",
                    "last": "70020.5",
                    "ts": str(NOW_MS - 20),
                },
            ],
        }
        clock.advance(5.0)
        okx_ok, stale_okx, warn_okx = await provider.fetch_perp("okx", "BTC")
        assert stale_okx is False
        assert warn_okx == ()
        assert okx_ok.bid == D("70020.1")
        assert okx_ok.ask == D("70020.9")

        # 5) OKX funding-rate 缺 instId -> 保留有效 BBO，资金费置 None 并告警
        upstream.overrides["okx_funding"] = {
            "code": "0",
            "msg": "",
            "data": [
                {
                    "fundingRate": "0.00015",
                    "fundingTime": str(NOW_MS + 2 * HOUR_MS),
                    "nextFundingTime": str(NOW_MS + 10 * HOUR_MS),
                    "ts": str(NOW_MS - 50),
                }
            ],
        }
        clock.advance(15.0)
        okx_part, _, warn_part = await provider.fetch_perp("okx", "BTC")
        assert okx_part.bid == D("70020.1")
        assert okx_part.funding_rate is None
        assert okx_part.funding_apr_pct is None
        assert any("funding-rate" in w for w in warn_part)
    finally:
        await provider.aclose()


async def test_upstream_timestamps_never_forged_with_local_time():
    upstream = _MockPerpUpstream()
    clock = _Clock(1800.0)
    provider = _make_provider(upstream, clock, wall_ms=NOW_MS)
    try:
        # 1) Binance 缺失/非正/超前未来 (> NOW_MS + 300_000) 时间戳 -> 保持 None，绝不用本地时间冒充
        for bad_ts in (None, 0, -500, NOW_MS + MAX_FUTURE_TS_SKEW_MS + 1):
            upstream.overrides["bn_book"] = {
                "symbol": "BTCUSDT",
                "bidPrice": "70000.5",
                "askPrice": "70001.0",
                **({} if bad_ts is None else {"time": bad_ts}),
            }
            upstream.overrides["bn_premium"] = {
                "symbol": "BTCUSDT",
                "markPrice": "70002.0",
                "indexPrice": "69999.0",
                "lastFundingRate": "0.0001",
                "nextFundingTime": NOW_MS + 4 * HOUR_MS,
                **({} if bad_ts is None else {"time": bad_ts}),
            }
            clock.advance(15.0)
            bn, stale, _ = await provider.fetch_perp("binance", "BTC")
            assert stale is False
            assert bn.bbo_as_of_ms is None
            assert bn.funding_as_of_ms is None
            assert bn.next_funding_time_ms == NOW_MS + 4 * HOUR_MS
            assert bn.funding_rate == pytest.approx(0.0001)

        # 恰好在 +300_000ms 允许偏斜边界内仍可接受
        exact_future = NOW_MS + MAX_FUTURE_TS_SKEW_MS
        upstream.overrides["bn_book"] = {
            "symbol": "BTCUSDT",
            "bidPrice": "70000.5",
            "askPrice": "70001.0",
            "time": exact_future,
        }
        upstream.overrides["bn_premium"] = {
            "symbol": "BTCUSDT",
            "markPrice": "70002.0",
            "indexPrice": "69999.0",
            "lastFundingRate": "0.0001",
            "nextFundingTime": NOW_MS + 4 * HOUR_MS,
            "time": exact_future,
        }
        clock.advance(15.0)
        bn_edge, _, _ = await provider.fetch_perp("binance", "BTC")
        assert bn_edge.bbo_as_of_ms == exact_future
        assert bn_edge.funding_as_of_ms == exact_future

        # 2) OKX 缺失/非正/超前未来 ts -> 保持 None，绝不用本地时间冒充
        ft = NOW_MS + 2 * HOUR_MS
        nft = ft + 8 * HOUR_MS
        for bad_ts in (None, "0", "-10", str(NOW_MS + MAX_FUTURE_TS_SKEW_MS + 1)):
            ticker_row = {"instId": "ETH-USDT-SWAP", "bidPx": "3501.1", "askPx": "3501.5"}
            funding_row = {
                "instId": "ETH-USDT-SWAP",
                "fundingRate": "0.00015",
                "fundingTime": str(ft),
                "nextFundingTime": str(nft),
            }
            if bad_ts is not None:
                ticker_row["ts"] = bad_ts
                funding_row["ts"] = bad_ts
            upstream.overrides["okx_ticker"] = {"code": "0", "msg": "", "data": [ticker_row]}
            upstream.overrides["okx_funding"] = {"code": "0", "msg": "", "data": [funding_row]}
            clock.advance(15.0)
            okx, stale, _ = await provider.fetch_perp("okx", "ETH")
            assert stale is False
            assert okx.bbo_as_of_ms is None
            assert okx.funding_as_of_ms is None
            assert okx.next_funding_time_ms == ft
            assert okx.funding_interval_hours == 8
    finally:
        await provider.aclose()


async def test_binance_funding_info_absent_vs_bad_value_and_endpoint_failure():
    upstream = _MockPerpUpstream()
    clock = _Clock(2000.0)
    provider = _make_provider(upstream, clock)
    try:
        # 1) fundingInfo 接口 500：端点不可用时降级不阻断，标注 assumed=True (8h) 并附告警
        upstream.fail.add("bn_funding_info")
        summary, stale, warnings = await provider.fetch_perp("binance", "BTC")
        assert stale is False
        assert summary.bid == D("70000.50")
        assert summary.funding_rate == pytest.approx(0.0001)
        assert summary.funding_interval_hours == 8
        assert summary.funding_interval_assumed is True
        assert summary.funding_apr_pct == pytest.approx(0.0001 * 3 * 365 * 100)
        assert any("fundingInfo" in w for w in warnings)

        # 2) fundingInfo 正常返回但列表未包含 BTCUSDT（仅含 ETHUSDT）：BTC 按缺省 8h assumed=True
        upstream.fail.clear()
        upstream.overrides["bn_funding_info"] = [
            {"symbol": "ETHUSDT", "fundingIntervalHours": 4},
        ]
        clock.advance(20.0)
        btc_absent, stale_absent, warn_absent = await provider.fetch_perp("binance", "BTC")
        assert stale_absent is False
        assert warn_absent == ()
        assert btc_absent.funding_interval_hours == 8
        assert btc_absent.funding_interval_assumed is True
        assert btc_absent.funding_apr_pct == pytest.approx(0.0001 * 3 * 365 * 100)

        eth_exact, _, warn_eth = await provider.fetch_perp("binance", "ETH")
        assert warn_eth == ()
        assert eth_exact.funding_interval_hours == 4
        assert eth_exact.funding_interval_assumed is False

        # 3) fundingInfo 已出现目标 symbol 但周期值为非法/越界（0 / -4 / 3 / 5 / 25 / 缺失 / 非整数）：
        #    绝不静默退回 8h 发布假年化；必须记坏值告警并将周期与年化置 None
        for bad_btc, bad_eth in (
            (0, -4),
            (3, 5),
            (25, "bad"),
            (None, True),
        ):
            upstream.overrides["bn_funding_info"] = [
                {"symbol": "BTCUSDT", "fundingIntervalHours": bad_btc},
                {"symbol": "ETHUSDT", "fundingIntervalHours": bad_eth},
            ]
            clock.advance(310.0)  # 超过 300s fundingInfo TTL
            btc_bad, stale_bad, warn_bad = await provider.fetch_perp("binance", "BTC")
            assert stale_bad is False
            assert btc_bad.funding_rate == pytest.approx(0.0001)
            assert btc_bad.funding_interval_hours is None
            assert btc_bad.funding_interval_assumed is False
            assert btc_bad.funding_apr_pct is None
            assert any("fundingInfo" in w and "周期无效" in w for w in warn_bad)

            eth_bad, _, warn_eth_bad = await provider.fetch_perp("binance", "ETH")
            assert eth_bad.funding_rate == pytest.approx(-0.0002)
            assert eth_bad.funding_interval_hours is None
            assert eth_bad.funding_interval_assumed is False
            assert eth_bad.funding_apr_pct is None
            assert any("fundingInfo" in w and "周期无效" in w for w in warn_eth_bad)
    finally:
        await provider.aclose()


@pytest.mark.parametrize(
    ("ft", "nft"),
    [
        (NOW_MS + 2 * HOUR_MS, NOW_MS + 2 * HOUR_MS),  # nextFundingTime == fundingTime
        (NOW_MS + 4 * HOUR_MS, NOW_MS + 2 * HOUR_MS),  # nextFundingTime < fundingTime
        (NOW_MS + 2 * HOUR_MS, NOW_MS + 2 * HOUR_MS + 90 * 60_000),  # 1.5h 非整数小时
        (NOW_MS + 2 * HOUR_MS, NOW_MS + 5 * HOUR_MS),  # 3h 不在白名单 {1,2,4,6,8,12,24}
        (NOW_MS + 2 * HOUR_MS, NOW_MS + 7 * HOUR_MS),  # 5h 不在白名单
        (NOW_MS + 2 * HOUR_MS, NOW_MS + 12 * HOUR_MS),  # 10h 不在白名单
        (NOW_MS + 2 * HOUR_MS, NOW_MS + 27 * HOUR_MS),  # 25h 越界
    ],
)
async def test_okx_invalid_funding_interval_never_fabricates_apr(ft: int, nft: int):
    upstream = _MockPerpUpstream()
    upstream.overrides["okx_funding"] = {
        "code": "0",
        "msg": "",
        "data": [
            {
                "instId": "BTC-USDT-SWAP",
                "fundingRate": "0.00012",
                "fundingTime": str(ft),
                "nextFundingTime": str(nft),
                "ts": str(NOW_MS - 30),
            }
        ],
    }
    clock = _Clock(3000.0)
    provider = _make_provider(upstream, clock)
    try:
        summary, stale, warnings = await provider.fetch_perp("okx", "BTC")
        assert stale is False
        assert summary.bid == D("70010.1")
        assert summary.funding_rate == pytest.approx(0.00012)
        assert summary.funding_interval_hours is None
        assert summary.funding_interval_assumed is False
        assert summary.funding_apr_pct is None
        assert any("周期" in w for w in warnings)
    finally:
        await provider.aclose()


@pytest.mark.parametrize("hours", [1, 2, 4, 6, 8, 12, 24])
async def test_okx_valid_funding_interval_whitelist_computes_apr(hours: int):
    upstream = _MockPerpUpstream()
    ft = NOW_MS + 2 * HOUR_MS
    upstream.overrides["okx_funding"] = {
        "code": "0",
        "msg": "",
        "data": [
            {
                "instId": "BTC-USDT-SWAP",
                "fundingRate": "0.0001",
                "fundingTime": str(ft),
                "nextFundingTime": str(ft + hours * HOUR_MS),
                "ts": str(NOW_MS - 30),
            }
        ],
    }
    clock = _Clock(3200.0)
    provider = _make_provider(upstream, clock)
    try:
        summary, stale, warnings = await provider.fetch_perp("okx", "BTC")
        assert stale is False
        assert warnings == ()
        assert summary.funding_interval_hours == hours
        assert summary.funding_interval_assumed is False
        assert summary.funding_apr_pct == pytest.approx(0.0001 * (24 / hours) * 365 * 100)
    finally:
        await provider.aclose()


async def test_funding_failure_and_unexpected_parse_exception_isolation():
    upstream = _MockPerpUpstream()
    clock = _Clock(4000.0)
    provider = _make_provider(upstream, clock)
    try:
        # 1) Binance premiumIndex 失败：保留 BBO，funding_rate 与 funding_apr_pct 均为 None
        upstream.fail.add("bn_premium")
        bn, bn_stale, bn_warn = await provider.fetch_perp("binance", "BTC")
        assert bn_stale is False
        assert bn.bid == D("70000.50")
        assert bn.ask == D("70001.00")
        assert bn.mark_price is None
        assert bn.index_price is None
        assert bn.funding_rate is None
        assert bn.funding_apr_pct is None
        assert bn.funding_as_of_ms is None
        assert any("premiumIndex" in w for w in bn_warn)

        # 2) Binance premiumIndex 解析抛非 OptionsUpstreamError 异常：全面隔离，保留 BBO
        upstream.fail.clear()
        clock.advance(15.0)
        with patch.object(
            perp_module,
            "_parse_binance_premium_index",
            side_effect=RuntimeError("unexpected-bn-parse-bug"),
        ):
            bn_iso, bn_iso_stale, bn_iso_warn = await provider.fetch_perp("binance", "BTC")
        assert bn_iso_stale is False
        assert bn_iso.bid == D("70000.50")
        assert bn_iso.ask == D("70001.00")
        assert bn_iso.funding_rate is None
        assert bn_iso.funding_apr_pct is None
        assert bn_iso.funding_as_of_ms is None
        assert any("unexpected-bn-parse-bug" in w for w in bn_iso_warn)

        # 3) OKX funding-rate 返回非 0 code：局部降级保留 BBO，不填 0
        upstream.overrides["okx_funding"] = {"code": "51000", "msg": "err", "data": []}
        okx, okx_stale, okx_warn = await provider.fetch_perp("okx", "BTC")
        assert okx_stale is False
        assert okx.bid == D("70010.1")
        assert okx.ask == D("70010.9")
        assert okx.funding_rate is None
        assert okx.funding_interval_hours is None
        assert okx.funding_apr_pct is None
        assert okx.funding_as_of_ms is None
        assert any("funding-rate" in w for w in okx_warn)

        # 4) OKX funding-rate 解析抛非 OptionsUpstreamError 异常：全面隔离，保留 BBO
        upstream.overrides.pop("okx_funding", None)
        clock.advance(15.0)
        with patch.object(
            perp_module,
            "_parse_okx_funding",
            side_effect=KeyError("unexpected-okx-key"),
        ):
            okx_iso, okx_iso_stale, okx_iso_warn = await provider.fetch_perp("okx", "BTC")
        assert okx_iso_stale is False
        assert okx_iso.bid == D("70010.1")
        assert okx_iso.ask == D("70010.9")
        assert okx_iso.funding_rate is None
        assert okx_iso.funding_interval_hours is None
        assert okx_iso.funding_apr_pct is None
        assert any("unexpected-okx-key" in w for w in okx_iso_warn)

        # 5) 资金费解析边界必须放行 CancelledError，绝不吞掉取消信号
        clock.advance(15.0)
        with (
            patch.object(
                perp_module,
                "_parse_okx_funding",
                side_effect=asyncio.CancelledError(),
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await provider.fetch_perp("okx", "BTC")
    finally:
        await provider.aclose()


async def test_bbo_failure_stale_grace_boundaries_60_to_72s_and_over_72s():
    upstream = _MockPerpUpstream()
    clock = _Clock(5000.0)
    provider = _make_provider(upstream, clock)
    try:
        # 1) 无缓存时 BBO 失败直接抛 OptionsUpstreamError
        upstream.fail.add("okx_ticker")
        with pytest.raises(OptionsUpstreamError):
            await provider.fetch_perp("okx", "ETH")

        # 2) Binance 首次成功缓存于 t=5000.0；15s 后（>12s TTL 且 <=72s）BBO 失败回退 stale=True
        upstream.fail.clear()
        fresh, stale0, _ = await provider.fetch_perp("binance", "BTC")
        assert stale0 is False
        assert upstream.counts["bn_book"] == 1

        clock.advance(15.0)  # t=5015.0, age=15s
        upstream.fail.add("bn_book")
        degraded, stale1, warn1 = await provider.fetch_perp("binance", "BTC")
        assert stale1 is True
        assert degraded.bid == fresh.bid
        assert degraded.ask == fresh.ask
        assert any("降级使用历史缓存" in w for w in warn1)
        assert upstream.counts["bn_book"] == 2

        # 失败 3s 冷却期内直接复用 stale 缓存，不重复外呼
        clock.advance(1.5)  # t=5016.5, age=16.5s
        degraded2, stale2, _ = await provider.fetch_perp("binance", "BTC", force=True)
        assert stale2 is True
        assert degraded2.bid == fresh.bid
        assert upstream.counts["bn_book"] == 2

        # 3) 60–72s 边界：t=5065.0 (age=65s) 与 t=5072.0 (age=72s) 仍允许降级返回 stale=True
        clock.advance(48.5)  # t=5065.0, age=65.0s（超过 60s，仍在 TTL+60s=72s 内）
        degraded_65, stale_65, warn_65 = await provider.fetch_perp("binance", "BTC")
        assert stale_65 is True
        assert degraded_65.bid == fresh.bid
        assert any("降级使用历史缓存" in w for w in warn_65)
        assert upstream.counts["bn_book"] == 3

        clock.advance(7.0)  # t=5072.0, age=72.0s 精确宽限截止点
        degraded_72, stale_72, _ = await provider.fetch_perp("binance", "BTC")
        assert stale_72 is True
        assert degraded_72.bid == fresh.bid
        assert upstream.counts["bn_book"] == 4

        # 4) >72s 边界：即使仍处于上次失败后的 3s 冷却期内，超过 72s 也必须拒用并抛错
        clock.advance(0.5)  # t=5072.5, age=72.5s > 72s，但距上次失败仅 0.5s < 3s
        with pytest.raises(OptionsUpstreamError):
            await provider.fetch_perp("binance", "BTC")
        assert upstream.counts["bn_book"] == 4

        # 冷却结束后再次尝试外呼仍失败 -> 抛 OptionsUpstreamError 且清槽
        clock.advance(4.0)  # t=5076.5, age=76.5s > 72s
        with pytest.raises(OptionsUpstreamError):
            await provider.fetch_perp("binance", "BTC")
        assert upstream.counts["bn_book"] == 5
        assert provider._slots[("binance", "BTC")].payload is None

        # 5) 盘口倒挂（bid > ask）同样按无效 BBO 抛 OptionsUpstreamError
        upstream.fail.clear()
        upstream.overrides["bn_book"] = {
            "symbol": "ETHUSDT",
            "bidPrice": "3510",
            "askPrice": "3500",
            "time": NOW_MS,
        }
        with pytest.raises(OptionsUpstreamError):
            await provider.fetch_perp("binance", "ETH")
    finally:
        await provider.aclose()


async def test_single_flight_ttl_from_completed_and_age_checked_on_coalesce_and_cooldown():
    upstream = _MockPerpUpstream()
    upstream.gate = asyncio.Event()
    upstream.started = asyncio.Event()
    clock = _Clock(6000.0)
    provider = _make_provider(upstream, clock)
    try:
        # 1) 5 路并发单飞：慢请求耗时 5s（t=6000 -> t=6005 完成），TTL 应按完成时间 6005 起算
        tasks = [
            asyncio.create_task(provider.fetch_perp("binance", "BTC"))
            for _ in range(5)
        ]
        await upstream.started.wait()
        clock.advance(5.0)  # t=6005.0 请求完成
        upstream.gate.set()
        results = await asyncio.gather(*tasks)

        assert all(not stale for _, stale, _ in results)
        assert upstream.counts["bn_book"] == 1
        assert upstream.counts["bn_premium"] == 1
        assert upstream.counts["bn_funding_info"] == 1

        upstream.gate = None
        upstream.started = None

        # 3s 冷却期内 force=True 不穿透上游
        clock.advance(2.0)  # t=6007.0, age=2s
        _, stale_cd, _ = await provider.fetch_perp("binance", "BTC", force=True)
        assert stale_cd is False
        assert upstream.counts["bn_book"] == 1

        # 距请求开始已 16s，但距完成仅 11s (< 12s TTL)：force=False 仍命中新鲜缓存
        clock.advance(9.0)  # t=6016.0, age=11s
        _, stale_ttl, _ = await provider.fetch_perp("binance", "BTC", force=False)
        assert stale_ttl is False
        assert upstream.counts["bn_book"] == 1

        # 冷却外（11s > 3s）但仍在 12s TTL 内：force=True 主动刷新
        await provider.fetch_perp("binance", "BTC", force=True)
        assert upstream.counts["bn_book"] == 2
        assert upstream.counts["bn_funding_info"] == 1

        # 超过 12s TTL 后自动刷新
        clock.advance(13.0)  # t=6029.0
        await provider.fetch_perp("binance", "BTC", force=False)
        assert upstream.counts["bn_book"] == 3
        assert upstream.counts["bn_funding_info"] == 1

        # 2) 冷却期内若数据年龄已超 12s TTL（在 12–72s 内）必须标 stale=True，而非假装新鲜
        slot = provider._slots[("binance", "BTC")]
        slot.data_completed = clock.now - 15.0  # 数据已 15s（>12s TTL, <=72s）
        slot.completed = clock.now - 1.0  # 仍在 3s 冷却内
        _, stale_aged_cd, _ = await provider.fetch_perp("binance", "BTC", force=True)
        assert stale_aged_cd is True
        assert upstream.counts["bn_book"] == 3

        # 若数据年龄超过 72s（即使在 3s 冷却内）则绝不作为缓存返回，直接穿透刷新
        slot.data_completed = clock.now - 75.0
        slot.completed = clock.now - 1.0
        _, stale_over_grace, _ = await provider.fetch_perp("binance", "BTC", force=True)
        assert stale_over_grace is False
        assert upstream.counts["bn_book"] == 4

        # 3) generation != slot.generation 合并等待方在进入锁时若已超 12s TTL 仍应标 stale=True
        await slot.lock.acquire()
        waiter = asyncio.create_task(provider.fetch_perp("binance", "BTC"))
        await asyncio.sleep(0)  # waiter 已记录旧 generation 并阻塞于 slot.lock
        slot.generation += 1
        slot.data_completed = clock.now - 20.0  # 20s > 12s TTL 且 <= 72s
        slot.completed = clock.now - 20.0
        slot.lock.release()
        _, stale_coalesced, _ = await waiter
        assert stale_coalesced is True
        assert upstream.counts["bn_book"] == 4

        # generation != slot.generation 但年龄超过 72s 时不返回过龄数据，穿透刷新
        await slot.lock.acquire()
        waiter_expired = asyncio.create_task(provider.fetch_perp("binance", "BTC"))
        await asyncio.sleep(0)
        slot.generation += 1
        slot.data_completed = clock.now - 80.0  # 80s > 72s
        slot.completed = clock.now - 80.0
        slot.lock.release()
        _, stale_coalesced_fresh, _ = await waiter_expired
        assert stale_coalesced_fresh is False
        assert upstream.counts["bn_book"] == 5
    finally:
        await provider.aclose()


async def test_corrupt_invalid_cache_and_to_summary_validation_self_heal():
    upstream = _MockPerpUpstream()
    clock = _Clock(7000.0)
    provider = _make_provider(upstream, clock)
    try:
        # 1) 主快照损坏（坏 zlib 与非法 JSON）：锁内清空并立刻重取自愈
        await provider.fetch_perp("binance", "BTC")
        assert upstream.counts["bn_book"] == 1
        slot = provider._slots[("binance", "BTC")]
        slot.payload = b"corrupted-zlib-bytes"

        healed, stale, warnings = await provider.fetch_perp("binance", "BTC")
        assert stale is False
        assert warnings == ()
        assert healed.bid == D("70000.50")
        assert upstream.counts["bn_book"] == 2

        slot.payload = compress(b'{"broken": 1}')
        healed2, stale2, _ = await provider.fetch_perp("binance", "BTC")
        assert stale2 is False
        assert healed2.ask == D("70001.00")
        assert upstream.counts["bn_book"] == 3

        # 2) 可解包但载荷非法（错所 / 错标的 / 缺盘口 / 非正盘口 / 倒挂盘口）同样清槽重取
        bad_snapshots = [
            PerpSnapshot(
                exchange="okx",
                underlying="BTC",
                symbol="BTC-USDT-SWAP",
                bid=D("70000"),
                ask=D("70001"),
            ),
            PerpSnapshot(
                exchange="binance",
                underlying="ETH",
                symbol="ETHUSDT",
                bid=D("3500"),
                ask=D("3501"),
            ),
            PerpSnapshot(
                exchange="binance",
                underlying="BTC",
                symbol="BTCUSDT",
                bid=None,
                ask=D("70001"),
            ),
            PerpSnapshot(
                exchange="binance",
                underlying="BTC",
                symbol="BTCUSDT",
                bid=D("0"),
                ask=D("70001"),
            ),
            PerpSnapshot(
                exchange="binance",
                underlying="BTC",
                symbol="BTCUSDT",
                bid=D("70005"),
                ask=D("70001"),
            ),
        ]
        expected_calls = 3
        for bad_snap in bad_snapshots:
            slot.payload = PERP_SNAPSHOT_CODEC.pack(bad_snap)
            healed_snap, healed_stale, _ = await provider.fetch_perp("binance", "BTC")
            expected_calls += 1
            assert healed_stale is False
            assert healed_snap.exchange == "binance"
            assert healed_snap.underlying == "BTC"
            assert healed_snap.bid == D("70000.50")
            assert upstream.counts["bn_book"] == expected_calls

        # 3) 缓存命中时 to_summary() 失败 -> 锁内清槽并自愈重取，绝不泄漏转换异常
        orig_to_summary = PerpSnapshot.to_summary
        fail_once = {"done": False}

        def flaky_to_summary(self):
            if not fail_once["done"]:
                fail_once["done"] = True
                raise ValueError("cached-to-summary-failed")
            return orig_to_summary(self)

        with patch.object(PerpSnapshot, "to_summary", flaky_to_summary):
            healed_conv, stale_conv, _ = await provider.fetch_perp("binance", "BTC")
        expected_calls += 1
        assert stale_conv is False
        assert healed_conv.bid == D("70000.50")
        assert upstream.counts["bn_book"] == expected_calls

        # 4) 首次刷新时 to_summary() 失败 -> 先转换再提交，绝不污染缓存，并包装为 OptionsUpstreamError
        with (
            patch.object(PerpSnapshot, "to_summary", side_effect=ValueError("fresh-conv-boom")),
            pytest.raises(OptionsUpstreamError),
        ):
            await provider.fetch_perp("okx", "ETH")
        okx_slot = provider._slots[("okx", "ETH")]
        assert okx_slot.payload is None

        # 5) fundingInfo 缓存损坏（坏字节 + 非白名单周期 + 越权合约）同样清槽重取自愈
        provider._binance_funding_info.payload = b"corrupt-funding-info"
        clock.advance(15.0)
        healed3, _, _ = await provider.fetch_perp("binance", "BTC")
        assert healed3.funding_interval_hours == 8
        assert healed3.funding_interval_assumed is False
        assert upstream.counts["bn_funding_info"] == 2

        provider._binance_funding_info.payload = FUNDING_INFO_CODEC.pack({"BTCUSDT": 5})
        clock.advance(15.0)
        healed4, _, _ = await provider.fetch_perp("binance", "BTC")
        assert healed4.funding_interval_hours == 8
        assert upstream.counts["bn_funding_info"] == 3

        # 6) 缓存损坏且上游同时失败：清空槽位并仅抛 OptionsUpstreamError
        clock.advance(15.0)
        slot.payload = b"corrupt-again"
        upstream.fail.add("bn_book")
        with pytest.raises(OptionsUpstreamError):
            await provider.fetch_perp("binance", "BTC")
        assert slot.payload is None
    finally:
        await provider.aclose()


async def test_rejects_compressed_responses_and_enforces_streaming_byte_limit():
    upstream = _MockPerpUpstream()
    clock = _Clock(7500.0)
    provider = _make_provider(upstream, clock, max_response_bytes=256)
    try:
        # 1) 上游忽略 Accept-Encoding: identity 强行返回 gzip 流 -> 响应头阶段直接拒收，一字节不读
        gzip_payload = gzip.compress(b'{"symbol":"BTCUSDT","bidPrice":"70000","askPrice":"70001"}')
        bomb_stream = _ChunkedAsyncStream([gzip_payload])
        upstream.raw_overrides["bn_book"] = lambda req: httpx.Response(
            200,
            stream=bomb_stream,
            headers={"content-encoding": "gzip"},
            request=req,
        )
        with pytest.raises(OptionsUpstreamError, match="拒绝压缩响应编码"):
            await provider.fetch_perp("binance", "BTC")
        assert bomb_stream.yielded_chunks == 0
        assert all(enc == "identity" for enc in upstream.seen_accept_encodings)

        # 2) 复合编码 identity, deflate 同样拒绝
        clock.advance(5.0)
        upstream.raw_overrides["bn_book"] = lambda req: httpx.Response(
            200,
            content=b"{}",
            headers={"content-encoding": "identity, deflate"},
            request=req,
        )
        with pytest.raises(OptionsUpstreamError, match="拒绝压缩响应编码"):
            await provider.fetch_perp("binance", "BTC")

        # 3) Content-Encoding: identity 允许通过
        clock.advance(5.0)
        ok_body = (
            f'{{"symbol":"BTCUSDT","bidPrice":"70000.5","askPrice":"70001.0","time":{NOW_MS}}}'
        ).encode()
        upstream.raw_overrides["bn_book"] = lambda req: httpx.Response(
            200,
            stream=_ChunkedAsyncStream([ok_body]),
            headers={"content-encoding": "identity"},
            request=req,
        )
        ok_summary, stale, _ = await provider.fetch_perp("binance", "BTC")
        assert stale is False
        assert ok_summary.bid == D("70000.5")

        # 4) 无 Content-Length 的分块原始流超过 max_response_bytes (256B) 时中途立即终止
        oversized_stream = _ChunkedAsyncStream([b"x" * 100, b"y" * 100, b"z" * 100, b"w" * 100])
        upstream.raw_overrides["okx_ticker"] = lambda req: httpx.Response(
            200,
            stream=oversized_stream,
            request=req,
        )
        with pytest.raises(OptionsUpstreamError, match="响应体积超限"):
            await provider.fetch_perp("okx", "BTC")
        assert oversized_stream.yielded_chunks == 3  # 第 3 块触达 300B > 256B 即停，不读第 4 块

        # 5) Content-Length 声明超限时在读取流之前即拒收
        decl_stream = _ChunkedAsyncStream([b"{}"])
        upstream.raw_overrides["okx_ticker"] = lambda req: httpx.Response(
            200,
            stream=decl_stream,
            headers={"content-length": "9999"},
            request=req,
        )
        clock.advance(5.0)
        with pytest.raises(OptionsUpstreamError, match="响应体积超限"):
            await provider.fetch_perp("okx", "BTC")
        assert decl_stream.yielded_chunks == 0
    finally:
        await provider.aclose()


async def test_aclose_waits_for_inflight_rejects_new_and_is_idempotent():
    upstream = _MockPerpUpstream()
    upstream.gate = asyncio.Event()
    upstream.started = asyncio.Event()
    clock = _Clock(7800.0)
    external_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handle))
    provider = PerpReferenceProvider(
        client=external_client,
        clock=clock,
        wall=lambda: NOW_MS / 1000.0,
    )
    try:
        # 1) 在途请求运行中调用 aclose()：先阻断新请求，等待在途完成后再清理，不关闭外部 client
        inflight_task = asyncio.create_task(provider.fetch_perp("binance", "BTC"))
        await upstream.started.wait()

        close_task = asyncio.create_task(provider.aclose())
        await asyncio.sleep(0)
        assert not close_task.done()

        # 关闭阶段新请求立即被拒绝
        with pytest.raises(OptionsUpstreamError, match="已关闭"):
            await provider.fetch_perp("okx", "ETH")

        # 放行在途请求 -> 在途成功完成后 aclose() 才结束
        upstream.gate.set()
        summary, stale, _ = await inflight_task
        assert stale is False
        assert summary.bid == D("70000.50")

        await close_task
        assert provider.client is None
        assert provider._slots == {}
        assert external_client.is_closed is False

        # 重复调用 aclose() 幂等安全，且关闭后不可复用
        await provider.aclose()
        with pytest.raises(OptionsUpstreamError, match="已关闭"):
            await provider.fetch_perp("binance", "BTC")
    finally:
        await external_client.aclose()

    # 2) 自建 client 模式：aclose() 真正关闭自建 client 并置 self.client = None，并发/重复调用幂等
    owned_upstream = _MockPerpUpstream()
    created_clients: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient

    def fake_async_client(**kwargs):
        c = real_async_client(
            transport=httpx.MockTransport(owned_upstream.handle),
            headers=kwargs.get("headers"),
        )
        created_clients.append(c)
        return c

    owned_provider = PerpReferenceProvider(clock=clock, wall=lambda: NOW_MS / 1000.0)
    with patch.object(perp_module.httpx, "AsyncClient", side_effect=fake_async_client):
        owned_summary, _, _ = await owned_provider.fetch_perp("binance", "BTC")
    assert owned_summary.bid == D("70000.50")
    assert len(created_clients) == 1
    assert owned_provider.client is created_clients[0]
    assert created_clients[0].headers.get("accept-encoding") == "identity"
    assert created_clients[0].is_closed is False

    await asyncio.gather(owned_provider.aclose(), owned_provider.aclose())
    assert owned_provider.client is None
    assert created_clients[0].is_closed is True
    await owned_provider.aclose()  # 再次调用幂等
    with pytest.raises(OptionsUpstreamError, match="已关闭"):
        await owned_provider.fetch_perp("binance", "BTC")


async def test_unsupported_market_and_cancelled_error_propagation():
    upstream = _MockPerpUpstream()
    clock = _Clock(8000.0)
    provider = _make_provider(upstream, clock)
    try:
        with pytest.raises(UnsupportedMarket):
            await provider.fetch_perp("bybit", "BTC")
        with pytest.raises(UnsupportedMarket):
            await provider.fetch_perp("binance", "SOL")
        with pytest.raises(UnsupportedMarket):
            await provider.fetch_perp("deribit", "ETH")

        # 验证 CancelledError 绝不被吞掉
        upstream.gate = asyncio.Event()
        upstream.started = asyncio.Event()
        task = asyncio.create_task(provider.fetch_perp("binance", "BTC"))
        await upstream.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await provider.aclose()


def test_options_arb_models_validation_and_codec_roundtrip():
    # 1) CrossArbParams 边界与负边际支持
    cross_ok = CrossArbParams(min_net_edge_usd=D("-250.5"), max_coin_exposure=D("10"))
    assert cross_ok.min_net_edge_usd == D("-250.5")
    assert cross_ok.spot_hedge_fee_rate == D("0.001")

    with pytest.raises(ValidationError):
        CrossArbParams(min_dte_days=30, max_dte_days=7)
    with pytest.raises(ValidationError):
        CrossArbParams(max_abs_delta=0)
    with pytest.raises(ValidationError):
        CrossArbParams(max_coin_exposure=D("10.01"))
    with pytest.raises(ValidationError):
        CrossArbParams(min_net_edge_usd=D("-100001"))
    with pytest.raises(ValidationError):
        CrossArbParams(unknown_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        CrossArbParams(min_dte_days=float("nan"))
    with pytest.raises(ValidationError):
        CrossArbParams(min_net_edge_usd=D("NaN"))
    assert calc_funding_apr_pct(0.0, 8) == 0.0

    # 2) ParityArbParams 边界校验
    parity_ok = ParityArbParams(exchange="okx", underlying="ETH", perp_fee_rate=D("0.0002"))
    assert parity_ok.max_moneyness_pct == D(12)

    with pytest.raises(ValidationError):
        ParityArbParams(min_dte_days=10, max_dte_days=5)
    with pytest.raises(ValidationError):
        ParityArbParams(max_moneyness_pct=D(0))
    with pytest.raises(ValidationError):
        ParityArbParams(perp_fee_rate=D("0.06"))
    with pytest.raises(ValidationError):
        ParityArbParams(max_dte_days=float("inf"))

    # 3) CalendarArbParams 边界校验
    cal_ok = CalendarArbParams(min_iv_spread_pts=-0.05)
    assert cal_ok.near_min_dte_days == 2
    assert cal_ok.far_max_dte_days == 90

    with pytest.raises(ValidationError):
        CalendarArbParams(near_min_dte_days=25, near_max_dte_days=10)
    with pytest.raises(ValidationError):
        CalendarArbParams(far_min_dte_days=95, far_max_dte_days=30)
    with pytest.raises(ValidationError):
        CalendarArbParams(min_dte_gap_days=0)
    with pytest.raises(ValidationError):
        CalendarArbParams(min_iv_spread_pts=-1.5)
    with pytest.raises(ValidationError):
        CalendarArbParams(extra_param="nope")  # type: ignore[call-arg]

    # 4) PerpSnapshot 无损压缩往返 + JSON 展示序列化 + 响应默认风险披露
    snap = PerpSnapshot(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D("70000.123456"),
        ask=D("70000.654321"),
        funding_rate=0.0001,
        funding_interval_hours=8,
        funding_apr_pct=calc_funding_apr_pct(0.0001, 8),
        partial_warnings=("test-warn",),
    )
    unpacked = PERP_SNAPSHOT_CODEC.unpack(PERP_SNAPSHOT_CODEC.pack(snap))
    assert unpacked == snap
    assert isinstance(unpacked.bid, Decimal)

    summary = unpacked.to_summary()
    assert isinstance(summary.bid, Decimal)
    dumped_json = summary.model_dump(mode="json")
    assert isinstance(dumped_json["bid"], float)
    assert dumped_json["bid"] == pytest.approx(70000.123456)

    cross_resp = CrossArbResponse(
        underlying="BTC", as_of_ms=NOW_MS, summary=CrossArbSummary(), opportunities=[]
    )
    parity_resp = ParityArbResponse(
        exchange="binance",
        underlying="BTC",
        as_of_ms=NOW_MS,
        index_price=D("70000"),
        summary=ParityArbSummary(),
        opportunities=[],
    )
    cal_resp = CalendarArbResponse(
        exchange="binance",
        underlying="BTC",
        as_of_ms=NOW_MS,
        index_price=D("70000"),
        summary=CalendarArbSummary(),
        opportunities=[],
    )
    assert "TWAP" in cross_resp.risk_disclaimer
    assert "行权费" in parity_resp.risk_disclaimer
    assert "entry_credit" in cal_resp.risk_disclaimer
    assert calc_funding_apr_pct(None, 8) is None
    assert calc_funding_apr_pct(0.0001, None) is None
    assert calc_funding_apr_pct(0.0001, 0) is None
    assert calc_funding_apr_pct(0.0001, True) is None


def test_options_arb_models_validation_hardening():
    # 1) 非有限浮点数在 PerpSnapshot / PerpLegSummary / 响应模型均被拒收
    with pytest.raises(ValidationError):
        PerpSnapshot(exchange="binance", underlying="BTC", symbol="BTCUSDT", funding_rate=float("nan"))
    with pytest.raises(ValidationError):
        PerpLegSummary(
            exchange="binance", underlying="BTC", symbol="BTCUSDT", funding_apr_pct=float("inf")
        )

    # 2) CrossArbParams.min_net_edge_usd 拒绝超精度小数
    with pytest.raises(ValidationError):
        CrossArbParams(min_net_edge_usd=D("1.1234567890123"))

    # 3) CalendarArbParams 拒绝 far_max_dte_days - near_min_dte_days < min_dte_gap_days
    with pytest.raises(ValidationError):
        CalendarArbParams(
            near_min_dte_days=10, near_max_dte_days=15, far_min_dte_days=12, far_max_dte_days=16, min_dte_gap_days=7
        )

    # 4) CrossArbCandidate / ParityArbCandidate 的 executable_flag 默认 False
    cross_c = CrossArbCandidate(
        expiry_date="2026-12-25",
        expiry_ms=NOW_MS + 10 * 86_400_000,
        expiry_type="monthly",
        is_major_expiry=True,
        dte_days=10.0,
        strike=D("70000"),
        side="PUT",
        direction="sell_binance_buy_okx",
        sell_exchange="binance",
        buy_exchange="okx",
        sell_symbol="BTC-261225-70000-P",
        buy_symbol="BTC-USD-261225-70000-P",
        sell_unit=D("1"),
        buy_unit=D("0.01"),
        sell_bid_usd=D("1200"),
        buy_ask_usd=D("1100"),
        okx_quote_currency="BTC",
        sell_open_fee_usd=D("10"),
        buy_open_fee_usd=D("10"),
        gross_spread_usd=D("100"),
        net_open_edge_usd=D("80"),
        okx_signed_coin_flow=D("-0.015"),
        spot_1pct_coin_exposure_usd=D("10.5"),
        spot_fx_hedge_fee_usd=D("1.05"),
        spot_hedged_edge_usd=D("78.95"),
        edge_pct_of_spot=D("0.11"),
    )
    assert cross_c.executable_flag is False

    parity_c = ParityArbCandidate(
        exchange="binance",
        settlement_type="linear",
        quote_currency="USDT",
        expiry_date="2026-12-25",
        expiry_ms=NOW_MS + 10 * 86_400_000,
        expiry_type="monthly",
        is_major_expiry=True,
        dte_days=10.0,
        strike=D("70000"),
        moneyness_pct=D("0"),
        direction="short_syn_long_perp",
        call_symbol="BTC-261225-70000-C",
        put_symbol="BTC-261225-70000-P",
        option_unit=D("1"),
        call_action="sell",
        put_action="buy",
        perp_action="buy",
        call_price_usd=D("2200"),
        put_price_usd=D("1800"),
        perp_price_used=D("70100"),
        hedge_perp_qty_per_coin=D("1"),
        synthetic_forward_usd=D("70400"),
        gross_basis_usd=D("300"),
        call_open_fee_usd=D("20"),
        put_open_fee_usd=D("20"),
        perp_roundtrip_fee_usd=D("70"),
        total_est_fee_usd=D("110"),
        net_basis_usd=D("190"),
        basis_net_apr_pct=D("9.89"),
    )
    assert parity_c.executable_flag is False

    # 5) CalendarArbCandidate 强制 entry_credit 与 net_debit_per_contract_usd <= 0 一致
    base_cal = {
        "exchange": "binance",
        "settlement_type": "linear",
        "quote_currency": "USDT",
        "side": "CALL",
        "strike": D("70000"),
        "moneyness_pct": D("0"),
        "unit": D("1"),
        "near_symbol": "BTC-261211-70000-C",
        "far_symbol": "BTC-261225-70000-C",
        "near_expiry_date": "2026-12-11",
        "far_expiry_date": "2026-12-25",
        "near_expiry_ms": NOW_MS + 4 * 86_400_000,
        "far_expiry_ms": NOW_MS + 18 * 86_400_000,
        "near_dte_days": 4.0,
        "far_dte_days": 18.0,
        "dte_gap_days": 14.0,
        "near_bid_usd": D("1000"),
        "far_ask_usd": D("1200"),
        "near_open_fee_usd": D("10"),
        "far_open_fee_usd": D("10"),
        "breakeven_status": "bounded",
    }
    with pytest.raises(ValidationError):
        CalendarArbCandidate(
            **base_cal, net_debit_per_contract_usd=D("220"), entry_credit=True
        )
    with pytest.raises(ValidationError):
        CalendarArbCandidate(
            **base_cal, net_debit_per_contract_usd=D("-10"), entry_credit=False
        )
    valid_credit = CalendarArbCandidate(
        **base_cal, net_debit_per_contract_usd=D("0"), entry_credit=True
    )
    assert valid_credit.entry_credit is True

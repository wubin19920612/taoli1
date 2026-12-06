"""波动率基准提供器与 IV vs RV 市场状态引擎全离线单元测试。"""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from math import exp, log, sqrt
from statistics import stdev
from zlib import decompress

import httpx
import pytest

from app.models.options_put import ChainSnapshot, D, Instrument, Quote
from app.services.options.providers.base import UnsupportedMarket
from app.services.options.providers.volatility import (
    DAY_MS,
    HOUR_MS,
    DeribitSummaryPoint,
    DvolCandle,
    SpotCandle,
    VolatilityBenchmarkProvider,
    VolatilityBenchmarkSnapshot,
    parse_deribit_instrument_name,
)
from app.services.options.regime import (
    build_market_regime,
    compute_deribit_benchmark,
    compute_realized_vol,
    extract_chain_term_ivs,
    extract_deribit_term_ivs,
)

NOW_DT = datetime(2026, 6, 5, 8, 0, tzinfo=UTC)
NOW_MS = int(NOW_DT.timestamp() * 1000)
TODAY_UTC_START_MS = (NOW_MS // DAY_MS) * DAY_MS
YESTERDAY_UTC_CLOSE_MS = TODAY_UTC_START_MS - 1
DEFAULT_HL_RATIO = D("1.02")


class _Clock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_spot_candles(
    closes: list[Decimal],
    *,
    end_close_ms: int = YESTERDAY_UTC_CLOSE_MS,
    hl_ratio: Decimal = DEFAULT_HL_RATIO,
    gap_before_last: int | None = None,
) -> tuple[SpotCandle, ...]:
    """按收盘价序列倒推构造连续 UTC 整日 K；可选在倒数第 gap_before_last 根前插入 1 天缺口。"""
    n = len(closes)
    candles: list[SpotCandle] = []
    for idx, close_px in enumerate(closes):
        days_from_end = n - 1 - idx
        extra_gap = 1 if (gap_before_last is not None and days_from_end >= gap_before_last) else 0
        close_ms = end_close_ms - (days_from_end + extra_gap) * DAY_MS
        open_ms = close_ms - DAY_MS + 1
        high_px = close_px * hl_ratio
        low_px = close_px / hl_ratio
        candles.append(SpotCandle(open_ms, close_ms, close_px, high_px, low_px, close_px))
    return tuple(candles)


def _make_dvol_series(
    closes: list[float],
    *,
    end_ts_ms: int = TODAY_UTC_START_MS - DAY_MS,
) -> tuple[DvolCandle, ...]:
    n = len(closes)
    return tuple(
        DvolCandle(
            ts_ms=end_ts_ms - (n - 1 - idx) * DAY_MS,
            open=val,
            high=val + 0.02,
            low=max(0.01, val - 0.02),
            close=val,
        )
        for idx, val in enumerate(closes)
    )


def _make_instrument(
    symbol: str,
    side: str,
    expiry_ms: int,
    strike: Decimal,
    *,
    exchange: str = "binance",
) -> Instrument:
    return Instrument(
        symbol=symbol,
        side=side,
        expiry_ms=expiry_ms,
        strike=strike,
        unit=D("0.01") if exchange == "okx" else D("1"),
        min_qty=D("1") if exchange == "okx" else D("0.01"),
        max_qty=D("1000"),
        step_size=D("1") if exchange == "okx" else D("0.01"),
        tick_size=D("0.0001") if exchange == "okx" else D("5"),
        settlement_type="inverse" if exchange == "okx" else "linear",
        settle_currency="BTC" if exchange == "okx" else "USDT",
        quote_currency="BTC" if exchange == "okx" else "USDT",
    )


def _make_chain_snapshot(
    exchange: str,
    spot: Decimal,
    expiries: dict[int, list[tuple[Decimal, str, float, float | None, Decimal | None]]],
    *,
    underlying: str = "BTC",
    warnings: tuple[str, ...] = (),
) -> ChainSnapshot:
    quotes: list[Quote] = []
    for expiry_ms, items in expiries.items():
        for strike, side, mark_iv, delta, fwd in items:
            sym = f"{exchange.upper()}-{underlying}-{expiry_ms}-{strike}-{side[0]}"
            inst = _make_instrument(sym, side, expiry_ms, strike, exchange=exchange)
            quotes.append(
                Quote(
                    instrument=inst,
                    mark_iv=mark_iv,
                    delta=delta,
                    forward_price=fwd,
                )
            )
    return ChainSnapshot(
        exchange=exchange,
        underlying=underlying,
        as_of_ms=NOW_MS,
        index_price=spot,
        index_time_ms=NOW_MS,
        quotes=tuple(quotes),
        partial_warnings=warnings,
    )


def _make_mock_provider(
    *,
    clock: _Clock,
    wall_sec: float = NOW_MS / 1000.0,
    fail_endpoints: set[str] | None = None,
) -> tuple[VolatilityBenchmarkProvider, dict[str, int]]:
    fail_set = fail_endpoints if fail_endpoints is not None else set()
    counts: dict[str, int] = {
        "spot_candles": 0,
        "dvol_daily": 0,
        "dvol_latest": 0,
        "deribit_hv_15d": 0,
        "deribit_summaries": 0,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.binance.com/api/v3/klines" in url:
            counts["spot_candles"] += 1
            if "spot_candles" in fail_set:
                return httpx.Response(500, json={"msg": "binance error"})
            base_open = TODAY_UTC_START_MS - 10 * DAY_MS
            rows = [
                # 正常 UTC 整日已收盘 K 线
                [base_open, "80000", "82000", "79000", "81000", "10", base_open + DAY_MS - 1],
                [
                    base_open + DAY_MS,
                    "81000",
                    "83000",
                    "80000",
                    "82000",
                    "12",
                    base_open + 2 * DAY_MS - 1,
                ],
                # 脏数据：未收盘当日日 K，应过滤
                [
                    TODAY_UTC_START_MS,
                    "82000",
                    "84000",
                    "81500",
                    "83500",
                    "8",
                    TODAY_UTC_START_MS + DAY_MS - 1,
                ],
                # 脏数据：high < close，应过滤
                [
                    base_open + 2 * DAY_MS,
                    "82000",
                    "81000",
                    "80000",
                    "82500",
                    "5",
                    base_open + 3 * DAY_MS - 1,
                ],
                # 脏数据：low <= 0，应过滤
                [
                    base_open + 3 * DAY_MS,
                    "82000",
                    "83000",
                    "0",
                    "82500",
                    "5",
                    base_open + 4 * DAY_MS - 1,
                ],
            ]
            return httpx.Response(200, json=rows)

        if "get_volatility_index_data" in url:
            resolution = request.url.params.get("resolution")
            if resolution == "1D":
                counts["dvol_daily"] += 1
                if "dvol_daily" in fail_set:
                    return httpx.Response(503, json={"error": {"message": "down"}})
                return httpx.Response(
                    200,
                    json={
                        "result": {
                            "data": [
                                [NOW_MS - 3 * DAY_MS, 50.0, 52.0, 48.0, 51.0],
                                [NOW_MS - 2 * DAY_MS, 51.0, 55.0, 50.0, 54.0],
                                [NOW_MS - 1 * DAY_MS, 54.0, 60.0, 53.0, 58.5],
                            ]
                        }
                    },
                )
            counts["dvol_latest"] += 1
            if "dvol_latest" in fail_set:
                return httpx.Response(503, json={"error": {"message": "down"}})
            return httpx.Response(
                200,
                json={
                    "result": {
                        "data": [
                            [NOW_MS - 2 * HOUR_MS, 85.0, 86.0, 84.0, 85.5],
                            [NOW_MS - HOUR_MS, 85.5, 88.0, 85.0, 87.29],
                        ]
                    }
                },
            )

        if "get_historical_volatility" in url:
            counts["deribit_hv_15d"] += 1
            if "deribit_hv_15d" in fail_set:
                return httpx.Response(500, json={"error": {"message": "hv down"}})
            return httpx.Response(
                200,
                json={
                    "result": [
                        [NOW_MS - 2 * HOUR_MS, 44.2],
                        [NOW_MS - HOUR_MS, 46.8],
                    ]
                },
            )

        if "get_book_summary_by_currency" in url:
            counts["deribit_summaries"] += 1
            if "deribit_summaries" in fail_set:
                return httpx.Response(502, json={"error": {"message": "summary down"}})
            return httpx.Response(
                200,
                json={
                    "result": [
                        # 有效未过期 BTC 合约（附带大字段应被裁剪丢弃）
                        {
                            "instrument_name": "BTC-26MAR27-75000-P",
                            "mark_iv": 62.5,
                            "underlying_price": 80000.0,
                            "extra_blob": "x" * 2048,
                        },
                        {
                            "instrument_name": "BTC-26MAR27-85000-C",
                            "mark_iv": 58.0,
                            "underlying_price": 80000.0,
                        },
                        # 已过期合约，应剔除
                        {
                            "instrument_name": "BTC-1MAY26-75000-P",
                            "mark_iv": 55.0,
                            "underlying_price": 80000.0,
                        },
                        # USDC 合约，应剔除
                        {
                            "instrument_name": "BTC_USDC-26MAR27-75000-P",
                            "mark_iv": 60.0,
                            "underlying_price": 80000.0,
                        },
                        # 非期权，应剔除
                        {
                            "instrument_name": "BTC-PERPETUAL",
                            "mark_iv": 60.0,
                            "underlying_price": 80000.0,
                        },
                        # 无效 mark_iv / underlying_price，应剔除
                        {
                            "instrument_name": "BTC-26MAR27-90000-C",
                            "mark_iv": 0.0,
                            "underlying_price": 80000.0,
                        },
                        {
                            "instrument_name": "BTC-26MAR27-95000-C",
                            "mark_iv": 55.0,
                            "underlying_price": -10,
                        },
                    ]
                },
            )

        raise AssertionError(f"未预期请求: {url}")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = VolatilityBenchmarkProvider(client, clock=clock, wall=lambda: wall_sec)
    return provider, counts


def test_parse_deribit_instrument_name():
    parsed = parse_deribit_instrument_name("BTC-26MAR27-75000-P", expected_underlying="BTC")
    assert parsed is not None
    underlying, expiry_ms, strike, side = parsed
    assert underlying == "BTC"
    assert expiry_ms == int(datetime(2027, 3, 26, 8, 0, tzinfo=UTC).timestamp() * 1000)
    assert strike == D("75000")
    assert side == "PUT"

    # 单位数日期 + 小数行权价（Deribit d 分隔）
    eth_parsed = parse_deribit_instrument_name("ETH-8NOV26-2500d5-C", expected_underlying="ETH")
    assert eth_parsed is not None
    assert eth_parsed[0] == "ETH"
    assert eth_parsed[1] == int(datetime(2026, 11, 8, 8, 0, tzinfo=UTC).timestamp() * 1000)
    assert eth_parsed[2] == D("2500.5")
    assert eth_parsed[3] == "CALL"

    # 非法名称、跨标的与 USDC 合约过滤
    assert parse_deribit_instrument_name("BTC_USDC-26MAR27-75000-P", expected_underlying="BTC") is None
    assert parse_deribit_instrument_name("ETH-26MAR27-3000-P", expected_underlying="BTC") is None
    assert parse_deribit_instrument_name("BTC-31FEB27-75000-P") is None
    assert parse_deribit_instrument_name("BTC-PERPETUAL") is None
    assert parse_deribit_instrument_name("BTC-26MAR27-0-P") is None
    assert parse_deribit_instrument_name("BTC-26MAR27-75000-X") is None


async def test_provider_fetch_normalization_compression_and_ttls():
    clock = _Clock(1000.0)
    provider, counts = _make_mock_provider(clock=clock)
    try:
        snapshot, stale = await provider.fetch_benchmark("btc")
        assert stale is False
        assert snapshot.underlying == "BTC"
        assert snapshot.partial_warnings == ()
        # 仅保留 2 根有效 OHLC 日 K
        assert len(snapshot.spot_candles) == 2
        assert snapshot.spot_candles[-1].close == D("82000")
        # DVOL 百分数除以 100 归一化
        assert snapshot.dvol_daily[-1].close == pytest.approx(0.585)
        assert snapshot.dvol_latest == pytest.approx(0.8729)
        assert snapshot.dvol_latest_ms == NOW_MS - HOUR_MS
        assert snapshot.deribit_hv_15d == pytest.approx(0.468)
        # book_summary 裁剪后仅保留 2 个有效未过期 BTC 合约，无 extra_blob 残留
        assert len(snapshot.deribit_summaries) == 2
        assert {p.strike for p in snapshot.deribit_summaries} == {D("75000"), D("85000")}
        summary_blob = provider._slots[("deribit_summaries", "BTC")].payload
        assert isinstance(summary_blob, bytes)
        assert b"extra_blob" not in decompress(summary_blob)

        # 65s 后：仅 60s TTL 的 dvol_latest 与 deribit_summaries 重新拉取
        clock.advance(65.0)
        _, stale2 = await provider.fetch_benchmark("BTC")
        assert stale2 is False
        assert counts == {
            "spot_candles": 1,
            "dvol_daily": 1,
            "dvol_latest": 2,
            "deribit_hv_15d": 1,
            "deribit_summaries": 2,
        }

        # 再过 240s（累计 305s）：spot_candles 与 deribit_hv_15d 刷新，dvol_daily 仍缓存
        clock.advance(240.0)
        await provider.fetch_benchmark("BTC")
        assert counts["spot_candles"] == 2
        assert counts["deribit_hv_15d"] == 2
        assert counts["dvol_daily"] == 1

        # 超过 1800s：dvol_daily 刷新
        clock.advance(1500.0)
        await provider.fetch_benchmark("BTC")
        assert counts["dvol_daily"] == 2

        with pytest.raises(UnsupportedMarket):
            await provider.fetch_benchmark("SOL")
    finally:
        await provider.aclose()


async def test_provider_singleflight_and_force_cooldown():
    clock = _Clock(2000.0)
    provider, counts = _make_mock_provider(clock=clock)
    try:
        # 5 个并发请求严格单飞，每源只打 1 次
        results = await asyncio.gather(*(provider.fetch_benchmark("BTC") for _ in range(5)))
        assert all(not stale for _, stale in results)
        assert all(c == 1 for c in counts.values())

        # 1s 内强制刷新命中 3s 冷却，不触发外呼
        clock.advance(1.0)
        await provider.fetch_benchmark("BTC", force=True)
        assert all(c == 1 for c in counts.values())

        # 超过 3s 冷却后强制刷新，5 源全部重拉
        clock.advance(2.5)
        await provider.fetch_benchmark("BTC", force=True)
        assert all(c == 2 for c in counts.values())
    finally:
        await provider.aclose()


async def test_provider_single_source_degradation_and_stale_grace():
    clock = _Clock(3000.0)
    fail_set: set[str] = {"deribit_hv_15d"}
    provider, _ = _make_mock_provider(clock=clock, fail_endpoints=fail_set)
    try:
        # 首次请求即有 1 源失败：其余 4 源成功，不抛错，记录告警
        snap1, stale1 = await provider.fetch_benchmark("BTC")
        assert stale1 is False
        assert snap1.deribit_hv_15d is None
        assert snap1.dvol_latest == pytest.approx(0.8729)
        assert len(snap1.spot_candles) == 2
        assert len(snap1.partial_warnings) == 1
        assert "15D HV" in snap1.partial_warnings[0]

        # dvol_latest 60s 过期后故障：在 300s 宽限内降级返回历史缓存并标 stale=True
        fail_set.clear()
        fail_set.add("dvol_latest")
        clock.advance(65.0)
        snap2, stale2 = await provider.fetch_benchmark("BTC")
        assert stale2 is True
        assert snap2.dvol_latest == pytest.approx(0.8729)
        assert snap2.deribit_hv_15d == pytest.approx(0.468)
        assert any("DVOL 1H" in w for w in snap2.partial_warnings)

        # 超过 ttl(60s) + grace(300s) = 360s 后仍故障：放弃超期历史缓存返回 None
        clock.advance(305.0)
        snap3, _ = await provider.fetch_benchmark("BTC")
        assert snap3.dvol_latest is None
        assert snap3.dvol_latest_ms is None
        assert any("DVOL 1H" in w for w in snap3.partial_warnings)
    finally:
        await provider.aclose()


def test_compute_realized_vol_windows_unclosed_exclusion_and_parkinson():
    # 31 根连续已收盘 UTC 整日 K（末根为 UTC 昨日）+ 1 根今日未收盘日 K
    closes = [D("80000") * (D("1.02") if i % 2 == 0 else D("0.99")) for i in range(31)]
    closed = _make_spot_candles(closes, end_close_ms=YESTERDAY_UTC_CLOSE_MS, hl_ratio=D("1.05"))
    unclosed = SpotCandle(
        open_time_ms=TODAY_UTC_START_MS,
        close_time_ms=TODAY_UTC_START_MS + DAY_MS - 1,
        open=D("81000"),
        high=D("95000"),
        low=D("70000"),
        close=D("92000"),
    )
    metrics = compute_realized_vol(
        (*closed, unclosed),
        spot_price=closed[-1].close * D("1.025"),
        now_ms=NOW_MS,
    )
    assert metrics.valid_days == 31
    assert metrics.last_close_price == closed[-1].close
    assert metrics.intraday_move_pct == pytest.approx(2.5)
    assert metrics.rv_60d is None

    # 手工校验 RV30 与 RV7
    log_rets = [log(float(closes[i] / closes[i - 1])) for i in range(1, len(closes))]
    assert metrics.rv_30d == pytest.approx(stdev(log_rets[-30:]) * sqrt(365.0))
    assert metrics.rv_7d == pytest.approx(stdev(log_rets[-7:]) * sqrt(365.0))
    assert metrics.rv_14d == pytest.approx(stdev(log_rets[-14:]) * sqrt(365.0))

    # Parkinson 精确公式校验：每根 H/L = 1.05 / (1/1.05) = 1.05^2
    expected_parkinson = log(1.05 * 1.05) * sqrt(365.0 / (4.0 * log(2.0)))
    assert metrics.parkinson_30d == pytest.approx(expected_parkinson, rel=1e-9)

    # 若仅 30 根已收盘（加上 1 根未收盘）：rv_30d 必须为 None，parkinson_30d 仍有效
    metrics_30 = compute_realized_vol((*closed[1:], unclosed), spot_price=None, now_ms=NOW_MS)
    assert metrics_30.valid_days == 30
    assert metrics_30.rv_30d is None
    assert metrics_30.parkinson_30d is not None
    assert metrics_30.intraday_move_pct is None


def test_compute_realized_vol_gap_truncation_and_zero_rv():
    # 40 根日 K 在倒数第 15 根前缺 1 天 -> 尾部连续段严格为 15 根
    closes = [D("50000") + D(i * 300) for i in range(40)]
    gapped = _make_spot_candles(closes, gap_before_last=15)
    metrics = compute_realized_vol(gapped, spot_price=D("60000"), now_ms=NOW_MS)
    assert metrics.valid_days == 15
    assert metrics.rv_7d is not None
    assert metrics.rv_14d is not None
    assert metrics.rv_30d is None
    assert metrics.parkinson_30d is None

    # 31 根恒定收盘价 -> RV = 0，不能在市场状态判定中触发除零
    flat = _make_spot_candles([D("80000")] * 31, hl_ratio=D("1"))
    flat_rv = compute_realized_vol(flat, spot_price=D("80000"), now_ms=NOW_MS)
    assert flat_rv.rv_30d == 0.0
    assert flat_rv.parkinson_30d == 0.0

    bench = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=flat,
        dvol_daily=_make_dvol_series([0.45, 0.50, 0.55, 0.60, 0.65]),
        dvol_latest=0.60,
        dvol_latest_ms=NOW_MS,
        deribit_hv_15d=0.40,
        deribit_summaries=(),
    )
    resp = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=bench,
        binance_chain=None,
        okx_chain=None,
    )
    assert resp.realized_vol.rv_30d == 0.0
    assert resp.regime.iv_rv_ratio_30d is None
    assert resp.regime.iv_rv_ratio_7d is None
    assert resp.regime.status == "neutral"
    assert resp.regime.strategy_bias == "neutral"
    assert "波动率数据不足，暂缓方向判断" in resp.regime.headline
    assert "大致均衡" not in resp.regime.headline


def test_compute_deribit_benchmark_ties_edge_cases_and_isolation():
    # 并列值中点秩校验：[0.4, 0.5, 0.5, 0.5, 0.6] 在 now=0.5 -> 50*(1+4)/5 = 50.0
    candles = _make_dvol_series([0.4, 0.5, 0.5, 0.5, 0.6])
    bm = compute_deribit_benchmark(candles, 0.5, NOW_MS)
    assert bm.dvol_now == pytest.approx(0.5)
    assert bm.iv_rank_1y == pytest.approx(50.0)
    assert bm.iv_percentile_1y == pytest.approx(50.0)
    assert bm.dvol_1y_low == pytest.approx(0.4)
    assert bm.dvol_1y_high == pytest.approx(0.6)
    assert bm.history_days == 5

    # 非对称并列：[0.4, 0.5, 0.5, 0.6, 0.7] 在 now=0.5 -> 50*(1+3)/5 = 40.0
    bm_asym = compute_deribit_benchmark(
        _make_dvol_series([0.4, 0.5, 0.5, 0.6, 0.7]),
        0.5,
        NOW_MS,
    )
    assert bm_asym.iv_percentile_1y == pytest.approx(40.0)

    # high == low：iv_rank 返回 None，iv_percentile 为 50.0
    bm_flat = compute_deribit_benchmark(_make_dvol_series([0.55] * 6), 0.55, NOW_MS)
    assert bm_flat.iv_rank_1y is None
    assert bm_flat.iv_percentile_1y == pytest.approx(50.0)

    # 样本不足 5 天：IVR/IVP 均返回 None
    bm_small = compute_deribit_benchmark(_make_dvol_series([0.4, 0.5, 0.6, 0.7]), 0.65, NOW_MS)
    assert bm_small.iv_rank_1y is None
    assert bm_small.iv_percentile_1y is None

    # 超出极值时 IVR clip 到 [0, 100]，且 dvol_latest=None 回退到日收盘
    bm_clip = compute_deribit_benchmark(candles, 0.90, NOW_MS)
    assert bm_clip.iv_rank_1y == pytest.approx(100.0)
    assert bm_clip.iv_percentile_1y == pytest.approx(100.0)

    bm_fallback = compute_deribit_benchmark(candles, None, None)
    assert bm_fallback.dvol_now == pytest.approx(0.6)
    assert bm_fallback.dvol_as_of_ms == candles[-1].ts_ms

    # 52W 与 90D 窗口独立性校验：前 30 天极高(0.90)，近 90 天在 [0.40, 0.60] 区间
    long_series = _make_dvol_series([0.90] * 30 + [0.40] * 45 + [0.60] * 45)
    bm_long = compute_deribit_benchmark(long_series, 0.50, NOW_MS)
    assert bm_long.history_days == 120
    assert bm_long.dvol_1y_low == pytest.approx(0.40)
    assert bm_long.dvol_1y_high == pytest.approx(0.90)
    assert bm_long.iv_rank_1y == pytest.approx(20.0)
    assert bm_long.iv_rank_90d == pytest.approx(50.0)
    assert bm_long.iv_percentile_90d == pytest.approx(50.0)
    assert bm_long.iv_percentile_1y == pytest.approx(37.5)

    # DVOL 完全缺失：绝不混入交易所 IV 污染 IVR/IVP
    exp30 = NOW_MS + 30 * DAY_MS
    bn_chain = _make_chain_snapshot(
        "binance",
        D("80000"),
        {exp30: [(D("80000"), "PUT", 0.72, -0.50, None)]},
    )
    empty_bench = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=_make_spot_candles([D("80000") + D((i % 2) * 1000) for i in range(31)]),
        dvol_daily=(),
        dvol_latest=None,
        dvol_latest_ms=None,
        deribit_hv_15d=None,
        deribit_summaries=(),
    )
    resp = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=empty_bench,
        binance_chain=bn_chain,
        okx_chain=None,
    )
    assert resp.regime.iv_30d_source == "binance_30d_atm"
    assert resp.regime.iv_30d_anchor == pytest.approx(0.72)
    assert resp.deribit.dvol_now is None
    assert resp.deribit.iv_rank_1y is None
    assert resp.deribit.iv_percentile_1y is None
    assert resp.deribit.iv_rank_90d is None
    assert resp.deribit.iv_percentile_90d is None


def test_chain_and_deribit_term_structure_alignment():
    # NOW_DT 为周五 08:00 UTC，以下期限分别为 +7D(周五主力)、+21D(周五主力)、+35D(周五主力)、+56D(周五主力)
    exp7 = NOW_MS + 7 * DAY_MS
    exp21 = NOW_MS + 21 * DAY_MS
    exp35 = NOW_MS + 35 * DAY_MS
    exp56 = NOW_MS + 56 * DAY_MS

    bn_chain = _make_chain_snapshot(
        "binance",
        D("80000"),
        {
            exp7: [
                (D("78000"), "PUT", 0.56, -0.25, None),
                (D("80000"), "PUT", 0.52, -0.50, None),
                (D("82000"), "CALL", 0.51, 0.25, None),
            ],
            exp21: [
                (D("75000"), "PUT", 0.60, -0.25, None),
                (D("80000"), "CALL", 0.55, 0.50, None),
                (D("85000"), "CALL", 0.54, 0.25, None),
            ],
            exp35: [
                (D("80000"), "PUT", 0.65, -0.50, None),
            ],
        },
    )
    # OKX 含 forward_price（81000 != spot 80000），验证以 forward_price 为锚插值
    okx_chain = _make_chain_snapshot(
        "okx",
        D("80000"),
        {
            exp21: [
                (D("80000"), "PUT", 0.50, -0.25, D("81000")),
                (D("82000"), "CALL", 0.60, 0.25, D("81000")),
            ],
            exp35: [
                (D("80000"), "PUT", 0.59, -0.50, D("80000")),
            ],
            exp56: [
                (D("80000"), "PUT", 0.58, -0.30, D("80000")),
            ],
        },
    )
    drb_points = (
        DeribitSummaryPoint(exp7, D("80000"), "PUT", 0.50, D("80000")),
        DeribitSummaryPoint(exp21, D("79000"), "PUT", 0.52, D("80000")),
        DeribitSummaryPoint(exp21, D("81000"), "CALL", 0.54, D("80000")),
        # 已过期合约应被忽略
        DeribitSummaryPoint(NOW_MS - 1000, D("80000"), "PUT", 0.99, D("80000")),
    )

    okx_terms, okx_30d, okx_interp, okx_7d = extract_chain_term_ivs(okx_chain, now_ms=NOW_MS)
    # forward=81000 正好在 80000(0.50) 与 82000(0.60) 中点 -> atm_iv=0.55
    assert okx_terms[exp21]["atm_iv"] == pytest.approx(0.55)
    assert okx_terms[exp21]["put_call_25d_skew"] == pytest.approx(-0.10)
    # exp56 只有 PUT 没有 CALL -> skew 为 None
    assert okx_terms[exp56]["put_call_25d_skew"] is None
    # 21D(0.55) 与 35D(0.59) 总方差夹值插值到 30D
    w21, w35 = 0.55**2 * 21.0, 0.59**2 * 35.0
    expected_okx_30d = sqrt((w21 + (w35 - w21) * (30.0 - 21.0) / (35.0 - 21.0)) / 30.0)
    assert okx_30d == pytest.approx(expected_okx_30d)
    assert okx_interp is True
    assert okx_7d is None

    drb_terms = extract_deribit_term_ivs(drb_points, now_ms=NOW_MS)
    assert set(drb_terms) == {exp7, exp21}
    assert drb_terms[exp21] == pytest.approx(0.53)

    bench = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=_make_spot_candles([D("80000") + D((i % 2) * 1000) for i in range(31)]),
        dvol_daily=_make_dvol_series([0.45, 0.50, 0.55, 0.60, 0.65]),
        dvol_latest=0.53,
        dvol_latest_ms=NOW_MS,
        deribit_hv_15d=0.42,
        deribit_summaries=drb_points,
    )
    resp = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=bench,
        binance_chain=bn_chain,
        okx_chain=okx_chain,
    )
    assert [p.expiry_ms for p in resp.term_comparison] == [exp7, exp21, exp35, exp56]
    p21 = resp.term_comparison[1]
    assert p21.binance_atm_iv == pytest.approx(0.55)
    assert p21.okx_atm_iv == pytest.approx(0.55)
    assert p21.deribit_atm_iv == pytest.approx(0.53)
    assert p21.binance_vs_deribit_pts == pytest.approx(0.02)
    assert p21.okx_vs_deribit_pts == pytest.approx(0.02)
    assert p21.binance_put_call_25d_skew == pytest.approx(0.06)
    assert p21.okx_put_call_25d_skew == pytest.approx(-0.10)

    # DVOL 与 Binance 均缺失时，主锚与现货价均正确回退到 OKX
    empty_dvol_bench = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=bench.spot_candles,
        dvol_daily=(),
        dvol_latest=None,
        dvol_latest_ms=None,
        deribit_hv_15d=None,
        deribit_summaries=(),
    )
    okx_only_resp = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=empty_dvol_bench,
        binance_chain=None,
        okx_chain=okx_chain,
    )
    assert okx_only_resp.spot_price == D("80000")
    assert okx_only_resp.regime.iv_30d_source == "okx_30d_atm"
    assert okx_only_resp.regime.iv_30d_interpolated is True
    assert okx_only_resp.regime.iv_30d_anchor == pytest.approx(expected_okx_30d)


def _calibrated_candles_for_rv30(target_rv30: float) -> tuple[SpotCandle, ...]:
    """构造 31 根交替涨跌日 K，使 Close-to-Close RV30 精确等于 target_rv30。"""
    # 交替对数收益 +a, -a（30 个点均值=0，样本方差 = 30*a^2 / 29）
    step_log = target_rv30 / sqrt(365.0) * sqrt(29.0 / 30.0)
    factor_up = Decimal(repr(exp(step_log)))
    closes: list[Decimal] = [D("80000")]
    for i in range(30):
        if i % 2 == 0:
            closes.append(closes[-1] * factor_up)
        else:
            closes.append(D("80000"))
    return _make_spot_candles(closes)


def test_regime_four_statuses_and_guardrail_overrides():
    # 精确校准 RV30 = 0.50
    candles = _calibrated_candles_for_rv30(0.50)
    last_close = candles[-1].close
    dvol_history = _make_dvol_series([0.40, 0.45, 0.50, 0.55, 0.60, 0.65])

    def run_case(
        *,
        dvol_now: float,
        spot: Decimal | None = None,
        bn_iv_7d: float | None = 0.52,
        bn_iv_30d: float | None = 0.50,
        stale: bool = False,
        history: tuple[DvolCandle, ...] = dvol_history,
        spot_candles: tuple[SpotCandle, ...] = candles,
        benchmark_warnings: tuple[str, ...] = (),
        dvol_latest_ms: int | None = NOW_MS,
    ):
        exp7 = NOW_MS + 7 * DAY_MS
        exp30 = NOW_MS + 30 * DAY_MS
        chain_expiries: dict[
            int, list[tuple[Decimal, str, float, float | None, Decimal | None]]
        ] = {}
        spot_used = spot if spot is not None else spot_candles[-1].close
        if bn_iv_7d is not None:
            chain_expiries[exp7] = [(spot_used, "PUT", bn_iv_7d, -0.50, None)]
        if bn_iv_30d is not None:
            chain_expiries[exp30] = [(spot_used, "PUT", bn_iv_30d, -0.50, None)]
        summaries = (
            (DeribitSummaryPoint(exp7, D("80000"), "PUT", bn_iv_7d, D("80000")),)
            if bn_iv_7d is not None
            else ()
        )
        chain = _make_chain_snapshot(
            "binance",
            spot_used,
            chain_expiries,
        )
        bench = VolatilityBenchmarkSnapshot(
            underlying="BTC",
            as_of_ms=NOW_MS,
            spot_candles=spot_candles,
            dvol_daily=history,
            dvol_latest=dvol_now,
            dvol_latest_ms=dvol_latest_ms,
            deribit_hv_15d=0.48,
            deribit_summaries=summaries,
            partial_warnings=benchmark_warnings,
        )
        return build_market_regime(
            underlying="BTC",
            now_ms=NOW_MS,
            benchmark=bench,
            binance_chain=chain,
            okx_chain=None,
            stale=stale,
        )

    # 1) rich_sell 分支 A：ratio = 0.60/0.50 = 1.20，vrp = 0.10 >= 0.08
    r_rich = run_case(dvol_now=0.60)
    assert r_rich.regime.status == "rich_sell"
    assert r_rich.regime.strategy_bias == "sell"
    assert r_rich.regime.regime_alerts == []

    # 1b) rich_sell 分支 B：低波环境 ratio = 0.31/0.25 = 1.24 >= 1.20，vrp = 0.06 < 0.08，但 ivp >= 70
    low_rv_candles = _calibrated_candles_for_rv30(0.25)
    r_rich_ivp = run_case(
        dvol_now=0.31,
        spot_candles=low_rv_candles,
        history=_make_dvol_series([0.20, 0.22, 0.24, 0.26, 0.28, 0.30]),
    )
    assert r_rich_ivp.deribit.iv_percentile_1y == pytest.approx(100.0)
    assert r_rich_ivp.regime.status == "rich_sell"
    assert r_rich_ivp.regime.strategy_bias == "sell"

    # 2) favorable_sell（ratio = 0.55/0.50 = 1.10 >= 1.05，vrp = 0.05 >= 0.03）
    r_fav_sell = run_case(dvol_now=0.55)
    assert r_fav_sell.regime.status == "favorable_sell"
    assert r_fav_sell.regime.strategy_bias == "sell"

    # 3) neutral（ratio = 0.51/0.50 = 1.02，vrp = 0.01）
    r_neutral = run_case(dvol_now=0.51)
    assert r_neutral.regime.status == "neutral"
    assert r_neutral.regime.strategy_bias == "neutral"

    # 4a) favorable_buy 分支 A（ratio = 0.44/0.50 = 0.88 < 0.90）
    r_buy = run_case(dvol_now=0.44)
    assert r_buy.regime.status == "favorable_buy"
    assert r_buy.regime.strategy_bias == "buy"

    # 4b) favorable_buy 分支 B：高波环境 ratio = 0.74/0.80 = 0.925 >= 0.90，vrp = -0.06 <= -0.05 且 ivp <= 35
    high_rv_candles = _calibrated_candles_for_rv30(0.80)
    r_buy_vrp = run_case(
        dvol_now=0.74,
        spot_candles=high_rv_candles,
        history=_make_dvol_series([0.75, 0.80, 0.85, 0.90, 0.95]),
    )
    assert r_buy_vrp.deribit.iv_percentile_1y == pytest.approx(0.0)
    assert r_buy_vrp.regime.status == "favorable_buy"
    assert r_buy_vrp.regime.strategy_bias == "buy"

    # 4c) 反例：vrp <= -0.05 但 ivp > 35 且 ratio >= 0.90，不触发 favorable_buy
    r_not_buy = run_case(
        dvol_now=0.74,
        spot_candles=high_rv_candles,
        history=_make_dvol_series([0.40, 0.50, 0.60, 0.70, 0.80]),
    )
    assert r_not_buy.regime.status == "neutral"

    # 5) 暴跌当日 |intraday_move_pct| >= 5% -> 保留 rich_sell 观测档位，强制 strategy_bias="neutral"
    r_crash = run_case(dvol_now=0.62, spot=last_close * D("0.94"))
    assert r_crash.realized_vol.intraday_move_pct == pytest.approx(-6.0)
    assert r_crash.regime.status == "rich_sell"
    assert r_crash.regime.strategy_bias == "neutral"
    assert "intraday_shock" in r_crash.regime.regime_alerts
    assert "暂缓方向偏向" in r_crash.regime.headline
    assert any("暂缓方向偏向" in reason for reason in r_crash.regime.reasons)

    # 6) 近月倒挂 term_slope_7d_vs_30d == 0.66 - 0.60 = 0.06（同所同口径，含浮点尾差防线）
    r_back = run_case(dvol_now=0.60, bn_iv_7d=0.66, bn_iv_30d=0.60)
    assert r_back.regime.term_slope_7d_vs_30d == pytest.approx(0.06)
    assert r_back.regime.status == "rich_sell"
    assert r_back.regime.strategy_bias == "neutral"
    assert "term_backwardation" in r_back.regime.regime_alerts
    assert "暂缓方向偏向" in r_back.regime.headline

    # 7) 数据退化（stale=True）同样强制降级 strategy_bias="neutral"
    r_stale = run_case(dvol_now=0.62, stale=True)
    assert r_stale.regime.status == "rich_sell"
    assert r_stale.regime.strategy_bias == "neutral"
    assert "degraded_data" in r_stale.regime.regime_alerts
    assert "暂缓方向偏向" in r_stale.regime.headline

    # 验证响应模型可无损序列化为 JSON
    dumped = r_crash.model_dump(mode="json")
    assert dumped["regime"]["strategy_bias"] == "neutral"
    assert isinstance(dumped["spot_price"], float)
    assert r_crash.model_dump_json()


async def test_provider_spot_candles_strict_closed_whole_day_and_utc_midnight_rollover():
    clock = _Clock(5000.0)
    day_june3 = int(datetime(2026, 6, 3, 0, 0, tzinfo=UTC).timestamp() * 1000)
    day_june4 = day_june3 + DAY_MS
    day_june5 = day_june4 + DAY_MS
    # 初始时刻：2026-06-04 23:59:00 UTC（June 4 尚未收盘）
    wall_state = [day_june4 + DAY_MS - 60_000]
    counts = {"spot": 0, "dvol_daily": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.binance.com/api/v3/klines" in url:
            counts["spot"] += 1
            # 第一次抓取时 June 4 处于盘中（close=77777）；跨过 UTC 零点后第二次抓取为真实收盘价 88888
            june4_close = "77777" if wall_state[0] < day_june5 else "88888"
            rows = [
                # 合法已收盘整日 K（June 3）
                [day_june3, "80000", "81000", "79000", "80500", "10", day_june3 + DAY_MS - 1],
                # 非 UTC 零点开盘，应剔除
                [
                    day_june3 + HOUR_MS,
                    "80000",
                    "81000",
                    "79000",
                    "80500",
                    "10",
                    day_june3 + HOUR_MS + DAY_MS - 1,
                ],
                # 开收盘时间相等（分钟/退化 K），应剔除
                [day_june3 - DAY_MS, "79000", "80000", "78000", "79500", "5", day_june3 - DAY_MS],
                # 非整日长度，应剔除
                [day_june3 - 2 * DAY_MS, "79000", "80000", "78000", "79500", "5", day_june3 - DAY_MS],
                # June 4：第一次未收盘应过滤，跨 UTC 零点后已收盘应保留
                [day_june4, "80500", "89000", "77000", june4_close, "15", day_june4 + DAY_MS - 1],
                # June 5：跨日后仍未收盘，应过滤
                [day_june5, "88888", "89500", "88000", "89000", "3", day_june5 + DAY_MS - 1],
            ]
            return httpx.Response(200, json=rows)
        if "get_volatility_index_data" in url:
            if request.url.params.get("resolution") == "1D":
                counts["dvol_daily"] += 1
                return httpx.Response(
                    200,
                    json={"result": {"data": [[day_june3, 50.0, 52.0, 48.0, 51.0]]}},
                )
            return httpx.Response(
                200,
                json={"result": {"data": [[wall_state[0] - HOUR_MS, 50.0, 52.0, 49.0, 51.5]]}},
            )
        if "get_historical_volatility" in url:
            return httpx.Response(200, json={"result": [[wall_state[0] - HOUR_MS, 45.0]]})
        if "get_book_summary_by_currency" in url:
            return httpx.Response(
                200,
                json={
                    "result": [
                        {
                            "instrument_name": "BTC-26MAR27-80000-P",
                            "mark_iv": 55.0,
                            "underlying_price": 80000.0,
                        }
                    ]
                },
            )
        raise AssertionError(f"未预期请求: {url}")

    provider = VolatilityBenchmarkProvider(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=clock,
        wall=lambda: wall_state[0] / 1000.0,
    )
    try:
        snap1, stale1 = await provider.fetch_benchmark("BTC")
        assert stale1 is False
        assert counts["spot"] == 1
        # 仅缓存已收盘的 June 3 整日 K，绝不包含盘中的 June 4（77777）
        assert [c.open_time_ms for c in snap1.spot_candles] == [day_june3]
        assert snap1.spot_candles[-1].close == D("80500")

        # 跨 UTC 零点推进 2 分钟（2026-06-05 00:01:00 UTC），仍在 300s TTL 内，但必须触发换日刷新
        clock.advance(120.0)
        wall_state[0] = day_june5 + 60_000
        snap2, stale2 = await provider.fetch_benchmark("BTC")
        assert stale2 is False
        assert counts["spot"] == 2
        # dvol_daily 1800s TTL 未过期且无需换日重拉
        assert counts["dvol_daily"] == 1
        # 新缓存包含已收盘的 June 4（88888），且排除未收盘的 June 5
        assert [c.open_time_ms for c in snap2.spot_candles] == [day_june3, day_june4]
        assert snap2.spot_candles[-1].close == D("88888")

        # 同一 UTC 日内再请求 10s 后直接命中缓存
        clock.advance(10.0)
        wall_state[0] += 10_000
        await provider.fetch_benchmark("BTC")
        assert counts["spot"] == 2
    finally:
        await provider.aclose()


async def test_provider_dvol_ohlc_hv_timestamp_and_summary_dedup_size_guard():
    clock = _Clock(6000.0)
    oversize_mode = [None]  # None | "header" | "stream"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.binance.com/api/v3/klines" in url:
            open_ms = TODAY_UTC_START_MS - DAY_MS
            return httpx.Response(
                200,
                json=[[open_ms, "80000", "81000", "79000", "80500", "10", open_ms + DAY_MS - 1]],
            )
        if "get_volatility_index_data" in url:
            if request.url.params.get("resolution") == "1D":
                return httpx.Response(
                    200,
                    json={
                        "result": {
                            "data": [
                                # 合法 OHLC
                                [TODAY_UTC_START_MS - 3 * DAY_MS, 50.0, 52.0, 48.0, 51.0],
                                # 非法：close > high，应丢弃
                                [TODAY_UTC_START_MS - 2 * DAY_MS, 50.0, 52.0, 48.0, 55.0],
                                # 非法：open < low，应丢弃
                                [TODAY_UTC_START_MS - DAY_MS, 45.0, 52.0, 48.0, 50.0],
                            ]
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "result": {
                        "data": [
                            [NOW_MS - 2 * HOUR_MS, 50.0, 53.0, 49.0, 52.0],
                            # 非法：close < low，应丢弃，回退到上一根合法 52.0
                            [NOW_MS - HOUR_MS, 50.0, 53.0, 49.0, 47.0],
                        ]
                    }
                },
            )
        if "get_historical_volatility" in url:
            return httpx.Response(
                200,
                json={
                    "result": [
                        [NOW_MS - HOUR_MS, 48.5],
                        # 旧时间戳不应覆盖最大正时间戳
                        [NOW_MS - 3 * HOUR_MS, 41.0],
                        # 缺失/非正时间戳必须跳过，绝不能覆盖 48.5
                        [None, 99.0],
                        [0, 98.0],
                        [-100, 97.0],
                        ["bad", 96.0],
                    ]
                },
            )
        if "get_book_summary_by_currency" in url:
            if oversize_mode[0] == "header":
                return httpx.Response(
                    200,
                    headers={"content-length": str(20 * 1024 * 1024)},
                    content=b'{"result":[]}',
                )
            if oversize_mode[0] == "stream":
                return httpx.Response(
                    200,
                    content=b'{"result":[{"pad":"' + b"x" * 2048 + b'"}]}',
                )
            return httpx.Response(
                200,
                json={
                    "result": [
                        # 重复合约键（含行权价等价写法）应按 (expiry_ms, strike, side) 去重
                        {
                            "instrument_name": "BTC-26MAR27-75000-P",
                            "mark_iv": 60.0,
                            "underlying_price": 80000.0,
                        },
                        {
                            "instrument_name": "BTC-26MAR27-75000-P",
                            "mark_iv": 62.5,
                            "underlying_price": 80000.0,
                        },
                        {
                            "instrument_name": "BTC-26MAR27-75000-C",
                            "mark_iv": 59.0,
                            "underlying_price": 80000.0,
                        },
                    ]
                },
            )
        raise AssertionError(f"未预期请求: {url}")

    provider = VolatilityBenchmarkProvider(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=clock,
        wall=lambda: NOW_MS / 1000.0,
        max_response_bytes=1024,
    )
    try:
        snap, stale = await provider.fetch_benchmark("BTC")
        assert stale is False
        assert snap.partial_warnings == ()
        # DVOL 日线与 1H 均过滤了 OHLC 越界行
        assert len(snap.dvol_daily) == 1
        assert snap.dvol_daily[0].close == pytest.approx(0.51)
        assert snap.dvol_latest == pytest.approx(0.52)
        assert snap.dvol_latest_ms == NOW_MS - 2 * HOUR_MS
        # HV 仅取最大有效正时间戳
        assert snap.deribit_hv_15d == pytest.approx(0.485)
        # book_summary 按 (expiry_ms, strike, side) 去重：PUT 保留最新 0.625，CALL 独立保留 0.59
        assert len(snap.deribit_summaries) == 2
        by_side = {p.side: p.mark_iv for p in snap.deribit_summaries}
        assert by_side == {"PUT": pytest.approx(0.625), "CALL": pytest.approx(0.59)}

        # Content-Length 超限：仅 summary 槽失败（降级旧缓存或告警），不拖垮其他 4 槽
        oversize_mode[0] = "header"
        clock.advance(400.0)  # 超过 TTL+grace，确保不命中宽限缓存
        snap_hdr, _ = await provider.fetch_benchmark("BTC")
        assert snap_hdr.deribit_summaries == ()
        assert any("响应体积超限" in w for w in snap_hdr.partial_warnings)
        assert snap_hdr.deribit_hv_15d == pytest.approx(0.485)

        # 流式响应体超限（无 Content-Length 头）：同样在解析前截断并隔离
        oversize_mode[0] = "stream"
        clock.advance(10.0)
        snap_stream, _ = await provider.fetch_benchmark("BTC")
        assert snap_stream.deribit_summaries == ()
        assert any("响应体积超限" in w for w in snap_stream.partial_warnings)
        assert snap_stream.dvol_latest == pytest.approx(0.52)
    finally:
        await provider.aclose()


async def test_provider_corrupt_cache_self_heal_and_slot_exception_isolation(monkeypatch):
    clock = _Clock(7000.0)
    provider, counts = _make_mock_provider(clock=clock)
    try:
        # 1) 首次抓取成功
        snap0, stale0 = await provider.fetch_benchmark("BTC")
        assert stale0 is False
        assert snap0.dvol_latest == pytest.approx(0.8729)
        assert counts["dvol_latest"] == 1

        # 2) 冷却期内损坏缓存：清空损坏 payload 并尊重冷却，不立刻重打上游
        clock.advance(1.0)
        slot = provider._slots[("dvol_latest", "BTC")]
        slot.payload = b"not-valid-zlib"
        snap_cool, _ = await provider.fetch_benchmark("BTC")
        assert snap_cool.dvol_latest is None
        assert slot.payload is None
        assert counts["dvol_latest"] == 1
        assert any("DVOL 1H" in w for w in snap_cool.partial_warnings)

        # 冷却期结束后再次请求：自动重拉并自愈
        clock.advance(3.0)
        snap_heal1, stale_heal1 = await provider.fetch_benchmark("BTC")
        assert stale_heal1 is False
        assert snap_heal1.dvol_latest == pytest.approx(0.8729)
        assert counts["dvol_latest"] == 2
        assert slot.payload is not None

        # 3) 冷却期外（仍在 60s TTL 内）损坏缓存：单次请求内自动清空并重取自愈
        clock.advance(5.0)
        slot.payload = b"corrupt-again"
        snap_heal2, stale_heal2 = await provider.fetch_benchmark("BTC")
        assert stale_heal2 is False
        assert snap_heal2.dvol_latest == pytest.approx(0.8729)
        assert counts["dvol_latest"] == 3
        assert snap_heal2.partial_warnings == ()

        # 4) 单槽抛出 RuntimeError 与 codec.pack 异常：必须局部隔离，不拖垮另外 4 槽
        # deribit_hv_15d TTL=300s、宽限=300s：先验宽限期内降级旧缓存，再验超宽限返回 None
        clock.advance(350.0)

        async def boom_hv(_underlying: str) -> float:
            raise RuntimeError("unexpected hv crash")

        monkeypatch.setattr(provider, "_fetch_deribit_hv_15d", boom_hv)
        snap_grace, stale_grace = await provider.fetch_benchmark("BTC")
        assert stale_grace is True
        assert snap_grace.deribit_hv_15d == pytest.approx(0.468)
        assert any("unexpected hv crash" in w for w in snap_grace.partial_warnings)

        clock.advance(300.0)
        snap_iso, _ = await provider.fetch_benchmark("BTC")
        assert snap_iso.deribit_hv_15d is None
        assert any("unexpected hv crash" in w for w in snap_iso.partial_warnings)
        # 另外 4 槽正常返回
        assert len(snap_iso.spot_candles) == 2
        assert snap_iso.dvol_latest == pytest.approx(0.8729)
        assert len(snap_iso.dvol_daily) == 3
        assert len(snap_iso.deribit_summaries) == 2

        # 模拟 codec.pack 失败：保留旧宽限缓存并记录告警，绝不外抛
        from app.services.options.providers import volatility as vol_mod

        orig_pack = vol_mod.DVOL_LATEST_CODEC.pack

        def broken_pack(_val):
            raise RuntimeError("pack boom")

        monkeypatch.setattr(vol_mod.DVOL_LATEST_CODEC, "pack", broken_pack)
        clock.advance(65.0)
        snap_pack, stale_pack = await provider.fetch_benchmark("BTC")
        assert stale_pack is True
        assert snap_pack.dvol_latest == pytest.approx(0.8729)
        assert any("pack boom" in w for w in snap_pack.partial_warnings)
        monkeypatch.setattr(vol_mod.DVOL_LATEST_CODEC, "pack", orig_pack)

        # 5) asyncio.CancelledError 绝不被吞掉
        clock.advance(10.0)

        async def cancel_spot(_underlying: str, _fetch_now_ms: int):
            raise asyncio.CancelledError()

        monkeypatch.setattr(provider, "_fetch_spot_candles", cancel_spot)
        with pytest.raises(asyncio.CancelledError):
            await provider.fetch_benchmark("BTC", force=True)
    finally:
        await provider.aclose()


def test_realized_vol_missing_yesterday_and_non_whole_day_rejection():
    # 末根已收盘日 K 为前天（缺少 UTC 昨日），即使连续 31 天，也不得把多日涨跌当作日内涨跌
    stale_candles = _make_spot_candles(
        [D("80000") + D((i % 2) * 1000) for i in range(31)],
        end_close_ms=YESTERDAY_UTC_CLOSE_MS - DAY_MS,
    )
    rv = compute_realized_vol(
        stale_candles,
        spot_price=stale_candles[-1].close * D("0.90"),
        now_ms=NOW_MS,
    )
    assert rv.valid_days == 31
    assert rv.rv_30d is not None
    assert rv.intraday_move_pct is None

    # 非整日/非零点开盘的 SpotCandle 直接传给 compute_realized_vol 也应被拒绝
    bad_candle = SpotCandle(
        open_time_ms=TODAY_UTC_START_MS - DAY_MS + HOUR_MS,
        close_time_ms=TODAY_UTC_START_MS - 1 + HOUR_MS,
        open=D("80000"),
        high=D("81000"),
        low=D("79000"),
        close=D("80500"),
    )
    assert compute_realized_vol((bad_candle,), spot_price=D("80500"), now_ms=NOW_MS).valid_days == 0

    # 上层 build_market_regime 在缺昨日日 K 时必须触发 degraded_data 并强制中性
    exp7 = NOW_MS + 7 * DAY_MS
    exp30 = NOW_MS + 30 * DAY_MS
    bn_chain = _make_chain_snapshot(
        "binance",
        D("80000"),
        {
            exp7: [(D("80000"), "PUT", 0.52, -0.50, None)],
            exp30: [(D("80000"), "PUT", 0.50, -0.50, None)],
        },
    )
    bench = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=_make_spot_candles(
            [c.close for c in _calibrated_candles_for_rv30(0.50)],
            end_close_ms=YESTERDAY_UTC_CLOSE_MS - DAY_MS,
        ),
        dvol_daily=_make_dvol_series([0.40, 0.45, 0.50, 0.55, 0.60, 0.65]),
        dvol_latest=0.65,
        dvol_latest_ms=NOW_MS,
        deribit_hv_15d=0.48,
        deribit_summaries=(),
    )
    resp = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=bench,
        binance_chain=bn_chain,
        okx_chain=None,
    )
    assert resp.realized_vol.intraday_move_pct is None
    assert "degraded_data" in resp.regime.regime_alerts
    assert resp.regime.strategy_bias == "neutral"


def test_term_slope_same_exchange_only_and_no_cross_exchange_mixing():
    candles = _calibrated_candles_for_rv30(0.50)
    dvol_history = _make_dvol_series([0.40, 0.45, 0.50, 0.55, 0.60, 0.65])
    exp7 = NOW_MS + 7 * DAY_MS
    exp30 = NOW_MS + 30 * DAY_MS

    bench = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=candles,
        dvol_daily=dvol_history,
        dvol_latest=0.62,
        dvol_latest_ms=NOW_MS,
        deribit_hv_15d=0.48,
        deribit_summaries=(DeribitSummaryPoint(exp7, D("80000"), "PUT", 0.70, D("80000")),),
    )

    # 1) Binance 仅 7D（不得被误当成 30D）、OKX 仅 30D、Deribit 有 DVOL+7D：绝不跨所或减 DVOL
    bn_only_7d = _make_chain_snapshot(
        "binance", D("80000"), {exp7: [(D("80000"), "PUT", 0.72, -0.50, None)]}
    )
    okx_only_30d = _make_chain_snapshot(
        "okx", D("80000"), {exp30: [(D("80000"), "PUT", 0.55, -0.50, None)]}
    )
    resp_cross = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=bench,
        binance_chain=bn_only_7d,
        okx_chain=okx_only_30d,
    )
    assert resp_cross.regime.binance_30d_atm_iv is None
    assert resp_cross.regime.okx_30d_atm_iv == pytest.approx(0.55)
    assert resp_cross.regime.term_slope_7d_vs_30d is None
    assert "degraded_data" in resp_cross.regime.regime_alerts
    assert "term_backwardation" not in resp_cross.regime.regime_alerts
    assert resp_cross.regime.strategy_bias == "neutral"

    # 2) Binance 缺 30D，但 OKX 双齐：回退使用 OKX 同所斜率
    okx_both = _make_chain_snapshot(
        "okx",
        D("80000"),
        {
            exp7: [(D("80000"), "PUT", 0.66, -0.50, None)],
            exp30: [(D("80000"), "PUT", 0.60, -0.50, None)],
        },
    )
    resp_okx = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=bench,
        binance_chain=bn_only_7d,
        okx_chain=okx_both,
    )
    assert resp_okx.regime.term_slope_7d_vs_30d == pytest.approx(0.06)
    assert "term_backwardation" in resp_okx.regime.regime_alerts
    assert resp_okx.regime.strategy_bias == "neutral"

    # 3) Binance 与 OKX 均双齐：优先使用 Binance 同所斜率
    bn_both = _make_chain_snapshot(
        "binance",
        D("80000"),
        {
            exp7: [(D("80000"), "PUT", 0.53, -0.50, None)],
            exp30: [(D("80000"), "PUT", 0.51, -0.50, None)],
        },
    )
    resp_bn = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=bench,
        binance_chain=bn_both,
        okx_chain=okx_both,
    )
    assert resp_bn.regime.term_slope_7d_vs_30d == pytest.approx(0.02)
    assert resp_bn.regime.regime_alerts == []
    assert resp_bn.regime.status == "rich_sell"
    assert resp_bn.regime.strategy_bias == "sell"


def test_regime_degraded_subslot_warning_and_zero_rv_headline():
    candles = _calibrated_candles_for_rv30(0.50)
    dvol_history = _make_dvol_series([0.40, 0.45, 0.50, 0.55, 0.60, 0.65])
    exp7 = NOW_MS + 7 * DAY_MS
    exp30 = NOW_MS + 30 * DAY_MS
    bn_chain = _make_chain_snapshot(
        "binance",
        candles[-1].close,
        {
            exp7: [(candles[-1].close, "PUT", 0.52, -0.50, None)],
            exp30: [(candles[-1].close, "PUT", 0.50, -0.50, None)],
        },
    )

    # 1) 子槽无缓存失败（stale=False 但 partial_warnings 非空）必须触发 degraded_data 并强制中性
    bench_warn = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=candles,
        dvol_daily=dvol_history,
        dvol_latest=0.62,
        dvol_latest_ms=NOW_MS,
        deribit_hv_15d=None,
        deribit_summaries=(),
        partial_warnings=("Deribit BTC 15D HV不可用（timeout）",),
    )
    resp_warn = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=bench_warn,
        binance_chain=bn_chain,
        okx_chain=None,
        stale=False,
    )
    assert resp_warn.regime.status == "rich_sell"
    assert "degraded_data" in resp_warn.regime.regime_alerts
    assert resp_warn.regime.strategy_bias == "neutral"

    # 2) RV30 为 0 且其余门禁全部正常：headline 必须提示数据不足而非“大致均衡”
    flat = _make_spot_candles([D("80000")] * 31, hl_ratio=D("1"))
    bench_flat = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=flat,
        dvol_daily=dvol_history,
        dvol_latest=0.62,
        dvol_latest_ms=NOW_MS,
        deribit_hv_15d=0.40,
        deribit_summaries=(),
    )
    resp_flat = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=bench_flat,
        binance_chain=bn_chain,
        okx_chain=None,
    )
    assert resp_flat.regime.iv_rv_ratio_30d is None
    assert resp_flat.regime.status == "neutral"
    assert resp_flat.regime.strategy_bias == "neutral"
    assert resp_flat.regime.headline == "波动率数据不足，暂缓方向判断"


def test_deribit_benchmark_calendar_windows_unclosed_and_freshness():
    # 1) 日历窗口 + 排除未收盘今日日线 + 自然日去重 + OHLC 越界过滤
    # 90D 内仅 4 天（<5），100-119 天前有 20 天（在 52W 内），370 天前有 5 天（在 52W 外）
    candles_90d = [
        DvolCandle(TODAY_UTC_START_MS - d * DAY_MS, 0.50, 0.56, 0.48, 0.50 + d * 0.01)
        for d in (1, 2, 3, 4)
    ]
    # OHLC 非法（close > high）应被过滤，不计入样本
    invalid_ohlc = DvolCandle(TODAY_UTC_START_MS - 5 * DAY_MS, 0.50, 0.52, 0.48, 0.99)
    # 同一天重复记录应去重为 1 条
    dup_same_day = DvolCandle(TODAY_UTC_START_MS - DAY_MS + HOUR_MS, 0.50, 0.55, 0.48, 0.51)
    # 今日未收盘日线（ts_ms >= today_utc_start）应被排除
    unclosed_today = DvolCandle(TODAY_UTC_START_MS, 0.90, 0.95, 0.85, 0.92)
    candles_old_in_1y = [
        DvolCandle(TODAY_UTC_START_MS - (100 + i) * DAY_MS, 0.40, 0.45, 0.35, 0.40)
        for i in range(20)
    ]
    candles_outside_1y = [
        DvolCandle(TODAY_UTC_START_MS - (370 + i) * DAY_MS, 0.95, 0.99, 0.90, 0.95)
        for i in range(5)
    ]
    bm = compute_deribit_benchmark(
        (
            *candles_outside_1y,
            *candles_old_in_1y,
            invalid_ohlc,
            *candles_90d,
            dup_same_day,
            unclosed_today,
        ),
        0.55,
        NOW_MS,
        now_ms=NOW_MS,
    )
    assert bm.history_days == 24
    assert bm.dvol_1y_high == pytest.approx(0.54)  # 排除 370 天前(0.95)与今日未收盘(0.92)
    assert bm.iv_rank_1y is not None
    assert bm.iv_percentile_1y is not None
    # 90D 日历窗口内仅 4 个唯一自然日，不得拉入 100 天前样本
    assert bm.iv_rank_90d is None
    assert bm.iv_percentile_90d is None

    # 2) dvol_latest_ms 时效边界：未来 <= 300s、过去 <= 6h 有效；超限拒绝
    fresh_series = _make_dvol_series([0.40, 0.45, 0.50, 0.55, 0.60])
    assert (
        compute_deribit_benchmark(
            fresh_series, 0.70, NOW_MS + 300_000, now_ms=NOW_MS
        ).dvol_now
        == pytest.approx(0.70)
    )
    assert (
        compute_deribit_benchmark(
            fresh_series, 0.70, NOW_MS - 6 * HOUR_MS, now_ms=NOW_MS
        ).dvol_now
        == pytest.approx(0.70)
    )
    # 超未来 300s 或超陈旧 6h -> 拒绝 0.70，不会成为当前锚
    bm_future = compute_deribit_benchmark(fresh_series, 0.70, NOW_MS + 300_001, now_ms=NOW_MS)
    assert bm_future.dvol_now == pytest.approx(0.60)
    bm_old_1h = compute_deribit_benchmark(
        fresh_series, 0.70, NOW_MS - 6 * HOUR_MS - 1, now_ms=NOW_MS
    )
    assert bm_old_1h.dvol_now == pytest.approx(0.60)

    # 3) 回退日线时效边界：距 today_utc_start <= 2 天有效，3 天前陈旧拒绝
    series_2d = _make_dvol_series(
        [0.40, 0.45, 0.50, 0.55, 0.60], end_ts_ms=TODAY_UTC_START_MS - 2 * DAY_MS
    )
    assert (
        compute_deribit_benchmark(series_2d, None, None, now_ms=NOW_MS).dvol_now
        == pytest.approx(0.60)
    )
    series_3d = _make_dvol_series(
        [0.40, 0.45, 0.50, 0.55, 0.60], end_ts_ms=TODAY_UTC_START_MS - 3 * DAY_MS
    )
    assert compute_deribit_benchmark(series_3d, None, None, now_ms=NOW_MS).dvol_now is None

    # 4) 在 build_market_regime 中陈旧 1H DVOL 与陈旧日线回退均触发 degraded_data 并强制中性
    candles = _calibrated_candles_for_rv30(0.50)
    exp7 = NOW_MS + 7 * DAY_MS
    exp30 = NOW_MS + 30 * DAY_MS
    bn_chain = _make_chain_snapshot(
        "binance",
        candles[-1].close,
        {
            exp7: [(candles[-1].close, "PUT", 0.52, -0.50, None)],
            exp30: [(candles[-1].close, "PUT", 0.50, -0.50, None)],
        },
    )
    for bench_case in (
        VolatilityBenchmarkSnapshot(
            underlying="BTC",
            as_of_ms=NOW_MS,
            spot_candles=candles,
            dvol_daily=fresh_series,
            dvol_latest=0.70,
            dvol_latest_ms=NOW_MS - 7 * HOUR_MS,
            deribit_hv_15d=0.45,
            deribit_summaries=(),
        ),
        VolatilityBenchmarkSnapshot(
            underlying="BTC",
            as_of_ms=NOW_MS,
            spot_candles=candles,
            dvol_daily=fresh_series,
            dvol_latest=0.70,
            dvol_latest_ms=NOW_MS + 600_000,
            deribit_hv_15d=0.45,
            deribit_summaries=(),
        ),
        VolatilityBenchmarkSnapshot(
            underlying="BTC",
            as_of_ms=NOW_MS,
            spot_candles=candles,
            dvol_daily=series_3d,
            dvol_latest=None,
            dvol_latest_ms=None,
            deribit_hv_15d=0.45,
            deribit_summaries=(),
        ),
    ):
        resp = build_market_regime(
            underlying="BTC",
            now_ms=NOW_MS,
            benchmark=bench_case,
            binance_chain=bn_chain,
            okx_chain=None,
        )
        assert "degraded_data" in resp.regime.regime_alerts
        assert resp.regime.strategy_bias == "neutral"


def test_build_market_regime_underlying_mismatch_protection():
    candles = _calibrated_candles_for_rv30(0.50)
    dvol_history = _make_dvol_series([0.40, 0.45, 0.50, 0.55, 0.60, 0.65])
    exp7 = NOW_MS + 7 * DAY_MS
    exp30 = NOW_MS + 30 * DAY_MS

    eth_bench = VolatilityBenchmarkSnapshot(
        underlying="ETH",
        as_of_ms=NOW_MS,
        spot_candles=candles,
        dvol_daily=dvol_history,
        dvol_latest=0.65,
        dvol_latest_ms=NOW_MS,
        deribit_hv_15d=0.48,
        deribit_summaries=(DeribitSummaryPoint(exp7, D("3000"), "PUT", 0.60, D("3000")),),
    )
    btc_bn = _make_chain_snapshot(
        "binance",
        D("80000"),
        {
            exp7: [(D("80000"), "PUT", 0.52, -0.50, None)],
            exp30: [(D("80000"), "PUT", 0.50, -0.50, None)],
        },
        underlying="BTC",
    )
    eth_bn = _make_chain_snapshot(
        "binance",
        D("3000"),
        {
            exp7: [(D("3000"), "PUT", 0.70, -0.50, None)],
            exp30: [(D("3000"), "PUT", 0.68, -0.50, None)],
        },
        underlying="ETH",
    )
    btc_okx = _make_chain_snapshot(
        "okx",
        D("80000"),
        {
            exp7: [(D("80000"), "PUT", 0.53, -0.50, None)],
            exp30: [(D("80000"), "PUT", 0.51, -0.50, None)],
        },
        underlying="BTC",
    )
    btc_bench = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=NOW_MS,
        spot_candles=candles,
        dvol_daily=dvol_history,
        dvol_latest=0.65,
        dvol_latest_ms=NOW_MS,
        deribit_hv_15d=0.48,
        deribit_summaries=(),
    )

    # 1) benchmark 标的错配（ETH 传入 BTC 请求）：完全忽略 ETH 基准
    resp_bm = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=eth_bench,
        binance_chain=btc_bn,
        okx_chain=None,
    )
    assert resp_bm.realized_vol.valid_days == 0
    assert resp_bm.deribit.dvol_now is None
    assert any("波动率基准标的" in w for w in resp_bm.partial_warnings)
    assert "degraded_data" in resp_bm.regime.regime_alerts
    assert resp_bm.regime.strategy_bias == "neutral"
    assert "波动率数据不足，暂缓方向判断" in resp_bm.regime.headline

    # 2) Binance 链标的错配（ETH 链传入 BTC 请求）：忽略 Binance 链，不污染价格与 IV，回退 OKX
    resp_chain = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=btc_bench,
        binance_chain=eth_bn,
        okx_chain=btc_okx,
    )
    assert resp_chain.spot_price == D("80000")
    assert resp_chain.regime.binance_30d_atm_iv is None
    assert resp_chain.regime.okx_30d_atm_iv == pytest.approx(0.51)
    assert any("Binance 期权链标的" in w for w in resp_chain.partial_warnings)
    assert "degraded_data" in resp_chain.regime.regime_alerts
    assert resp_chain.regime.strategy_bias == "neutral"

    # 3) OKX 链标的错配（ETH 链传入 BTC 请求）：忽略 OKX 链并告警
    eth_okx = _make_chain_snapshot(
        "okx",
        D("3000"),
        {exp30: [(D("3000"), "PUT", 0.68, -0.50, None)]},
        underlying="ETH",
    )
    resp_okx = build_market_regime(
        underlying="BTC",
        now_ms=NOW_MS,
        benchmark=btc_bench,
        binance_chain=btc_bn,
        okx_chain=eth_okx,
    )
    assert resp_okx.regime.okx_30d_atm_iv is None
    assert any("OKX 期权链标的" in w for w in resp_okx.partial_warnings)
    assert "degraded_data" in resp_okx.regime.regime_alerts
    assert resp_okx.regime.strategy_bias == "neutral"

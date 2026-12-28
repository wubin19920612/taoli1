from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import ValidationError

import app.services.pair_spread_query as pair_spread_query_module
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.models.market import MarketType
from app.models.pair_spread import (
    PairSpreadCurrentLeg,
    PairSpreadFundingPoint,
    PairSpreadFundingRecordRequest,
    PairSpreadKlinePoint,
    PairSpreadLegQuery,
    PairSpreadOpenInterestPoint,
    PairSpreadPoint,
    PairSpreadPriceField,
)
from app.services.pair_spread_funding_recorder import (
    PairSpreadFundingRecorder,
    PairSpreadFundingRepository,
)
from app.services.pair_spread_query import (
    _REALTIME_PAIR_FUNDING_CACHE,
    _REALTIME_PAIR_OPEN_INTEREST_CACHE,
    _REALTIME_PAIR_SPREAD_CACHE,
    _REALTIME_SYMBOL_SPREAD_CACHE,
    PairSpreadQueryError,
    PairSpreadQueryService,
    _append_realtime_open_interest_point,
    _current_leg,
    _historical_interval_adjustment_warning,
    _hyperliquid_history_limit_warning,
    _resolve_historical_interval_seconds,
    build_pair_hourly_volume_points,
    build_pair_open_interest_points,
    build_pair_spread_points,
    build_symbol_spread_points,
)


def kline(minutes: int, close: float) -> PairSpreadKlinePoint:
    return PairSpreadKlinePoint(
        bucket_at=datetime(2026, 7, 10, 12, minutes, tzinfo=UTC),
        close=close,
    )


def kline_at(bucket_at: datetime, close: float, volume_usdt: float | None = None) -> PairSpreadKlinePoint:
    return PairSpreadKlinePoint(bucket_at=bucket_at, close=close, volume_usdt=volume_usdt)


def current_leg(
    exchange: str,
    symbol: str,
    price: float,
    market_type: MarketType = MarketType.FUTURE,
    volume_24h_usdt: float | None = None,
) -> PairSpreadCurrentLeg:
    return PairSpreadCurrentLeg(
        exchange=exchange,
        symbol=symbol,
        market_type=market_type,
        raw_symbol=symbol,
        price=price,
        price_field=PairSpreadPriceField.MID_PRICE,
        bid_price=price - 0.01,
        ask_price=price + 0.01,
        mark_price=price,
        mid_price=price,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=0.01,
        funding_next_time=datetime(2026, 7, 10, 16, 0, tzinfo=UTC),
        timestamp=datetime(2026, 7, 10, 12, 2, tzinfo=UTC),
    )


def test_pair_spread_points_align_by_minute() -> None:
    points = build_pair_spread_points(
        [kline(0, 100), kline(1, 101), kline(2, 102)],
        [kline(1, 103), kline(2, 105), kline(3, 106)],
    )

    assert [point.bucket_at.minute for point in points] == [1, 2]
    assert points[0].spread_abs == 2
    assert points[0].spread_pct == pytest.approx((103 - 101) / ((101 + 103) / 2) * 100)
    assert points[1].spread_abs == 3


def test_pair_spread_points_apply_right_side_multiplier() -> None:
    points = build_pair_spread_points(
        [kline(0, 100)],
        [kline(0, 1050)],
        leg2_multiplier=10,
    )

    assert points[0].leg2_close == 105
    assert points[0].spread_abs == 5
    assert points[0].spread_pct == pytest.approx(5 / ((100 + 105) / 2) * 100)


def test_current_snapshot_uses_midpoint_and_exposes_executable_spreads() -> None:
    observed_at = datetime(2026, 9, 12, 0, 0, tzinfo=UTC)
    left = _current_leg(
        exchange="bitget",
        symbol="OPENAIUSDT",
        raw_symbol="OPENAIUSDT",
        bid_price=1529,
        ask_price=1531,
        mark_price=1520,
        index_price=1519,
        mid_price=1530,
        last_price=1530.5,
        funding_rate_pct=None,
        funding_next_rate_pct=None,
        funding_next_time=None,
    )
    right = _current_leg(
        exchange="hyperliquid",
        symbol="OAIUSDT",
        dex="io",
        raw_symbol="io:OAI",
        bid_price=1684,
        ask_price=1686,
        mark_price=1660,
        index_price=1661,
        mid_price=1685,
        last_price=None,
        funding_rate_pct=None,
        funding_next_rate_pct=None,
        funding_next_time=None,
    )

    snapshot = PairSpreadQueryService()._build_current_snapshot(left, right, observed_at)

    assert left.price == pytest.approx(1530)
    assert left.price_field == PairSpreadPriceField.MID_PRICE
    assert snapshot.spread_abs == pytest.approx(155)
    assert snapshot.spread_pct == pytest.approx(155 / 1607.5 * 100)
    assert snapshot.open_spread_abs == pytest.approx(153)
    assert snapshot.open_spread_pct == pytest.approx(153 / ((1531 + 1684) / 2) * 100)
    assert snapshot.close_spread_abs == pytest.approx(157)
    assert snapshot.close_spread_pct == pytest.approx(157 / ((1529 + 1686) / 2) * 100)
    assert snapshot.mark_spread_abs == pytest.approx(140)
    assert snapshot.mark_spread_pct == pytest.approx(140 / 1590 * 100)


def test_pair_open_interest_change_points_calculate_leg_and_net_deltas() -> None:
    points = []
    _append_realtime_open_interest_point(
        points,
        PairSpreadOpenInterestPoint(
            bucket_at=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
            leg1_open_interest_usdt=100,
            leg2_open_interest_usdt=250,
        ),
    )
    _append_realtime_open_interest_point(
        points,
        PairSpreadOpenInterestPoint(
            bucket_at=datetime(2026, 7, 10, 12, 5, tzinfo=UTC),
            leg1_open_interest_usdt=130,
            leg2_open_interest_usdt=260,
        ),
    )

    assert points[0].leg1_change_usdt is None
    assert points[1].leg1_change_usdt == pytest.approx(30)
    assert points[1].leg2_change_usdt == pytest.approx(10)
    assert points[1].net_change_usdt == pytest.approx(-20)


def test_pair_open_interest_incremental_updates_trim_and_out_of_order_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pair_spread_query_module, "PAIR_SPREAD_REALTIME_MAX_POINTS", 3)
    rebuild_calls = 0
    original_rebuild = pair_spread_query_module._rebuild_open_interest_changes

    def counting_rebuild(items: list[PairSpreadOpenInterestPoint]) -> None:
        nonlocal rebuild_calls
        rebuild_calls += 1
        original_rebuild(items)

    monkeypatch.setattr(pair_spread_query_module, "_rebuild_open_interest_changes", counting_rebuild)
    base = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    points: list[PairSpreadOpenInterestPoint] = []

    _append_realtime_open_interest_point(
        points,
        PairSpreadOpenInterestPoint(
            bucket_at=base,
            leg1_open_interest_usdt=100,
            leg2_open_interest_usdt=200,
        ),
    )
    first_ref = points[0]
    _append_realtime_open_interest_point(
        points,
        PairSpreadOpenInterestPoint(
            bucket_at=base + timedelta(seconds=5),
            leg1_open_interest_usdt=120,
            leg2_open_interest_usdt=210,
        ),
    )
    assert points[0] is first_ref
    assert points[1].leg1_change_usdt == pytest.approx(20)
    assert points[1].leg2_change_usdt == pytest.approx(10)
    assert points[1].net_change_usdt == pytest.approx(-10)

    # Same-bucket replacement only updates tail without copying earlier items.
    _append_realtime_open_interest_point(
        points,
        PairSpreadOpenInterestPoint(
            bucket_at=base + timedelta(seconds=5),
            leg1_open_interest_usdt=125,
            leg2_open_interest_usdt=230,
        ),
    )
    assert points[0] is first_ref
    assert len(points) == 2
    assert points[1].leg1_change_usdt == pytest.approx(25)
    assert points[1].leg2_change_usdt == pytest.approx(30)
    assert points[1].net_change_usdt == pytest.approx(5)

    _append_realtime_open_interest_point(
        points,
        PairSpreadOpenInterestPoint(
            bucket_at=base + timedelta(seconds=10),
            leg1_open_interest_usdt=140,
            leg2_open_interest_usdt=225,
        ),
    )
    third_ref = points[2]

    # Appending 4th point triggers MAX_POINTS=3 head trim: new head resets deltas to None,
    # middle point keeps exact object identity, and new tail computes delta from middle point.
    _append_realtime_open_interest_point(
        points,
        PairSpreadOpenInterestPoint(
            bucket_at=base + timedelta(seconds=15),
            leg1_open_interest_usdt=150,
            leg2_open_interest_usdt=255,
        ),
    )
    assert rebuild_calls == 0
    assert [point.bucket_at for point in points] == [
        base + timedelta(seconds=5),
        base + timedelta(seconds=10),
        base + timedelta(seconds=15),
    ]
    assert points[0].leg1_change_usdt is None
    assert points[0].leg2_change_usdt is None
    assert points[0].net_change_usdt is None
    assert points[1] is third_ref
    assert points[2].leg1_change_usdt == pytest.approx(10)
    assert points[2].leg2_change_usdt == pytest.approx(30)
    assert points[2].net_change_usdt == pytest.approx(20)

    # Non-monotonic out-of-order point falls back to full rebuild.
    _append_realtime_open_interest_point(
        points,
        PairSpreadOpenInterestPoint(
            bucket_at=base + timedelta(seconds=12),
            leg1_open_interest_usdt=160,
            leg2_open_interest_usdt=245,
        ),
    )
    assert rebuild_calls == 1
    assert points[-1].leg1_change_usdt == pytest.approx(10)
    assert points[-1].leg2_change_usdt == pytest.approx(-10)
    assert points[-1].net_change_usdt == pytest.approx(-20)


def test_pair_open_interest_history_points_keep_per_leg_sources() -> None:
    start = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    points = build_pair_open_interest_points(
        {start: 100, start + timedelta(hours=1): 130},
        {start + timedelta(hours=1): 250},
        leg1_source="exchange_history",
        leg2_source="not_applicable",
    )

    assert [point.bucket_at for point in points] == [start, start + timedelta(hours=1)]
    assert points[0].leg1_change_usdt is None
    assert points[1].leg1_change_usdt == pytest.approx(30)
    assert points[1].leg2_open_interest_usdt == pytest.approx(250)
    assert points[0].source == "mixed"
    assert points[0].leg1_source == "exchange_history"
    assert points[0].leg2_source == "not_applicable"


@pytest.mark.asyncio
async def test_binance_open_interest_history_uses_usdt_value_and_time_window() -> None:
    start = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    end = start + timedelta(hours=1)
    requested_urls: list[str] = []
    service = PairSpreadQueryService()

    async def fake_get_json(url: str):
        requested_urls.append(url)
        query = parse_qs(urlparse(url).query)
        assert query["symbol"] == ["BTCUSDT"]
        assert query["period"] == ["1h"]
        assert query["limit"] == ["500"]
        return [
            {
                "timestamp": str(int(start.timestamp() * 1000)),
                "sumOpenInterestValue": "1000.5",
            },
            {
                "timestamp": str(int(end.timestamp() * 1000)),
                "sumOpenInterestValue": "1100.5",
            },
        ]

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        values = await service._fetch_binance_open_interest_history("BTCUSDT", start, end, 60)
    finally:
        await service.aclose()

    assert len(requested_urls) == 1
    assert values == {
        start: pytest.approx(1000.5),
        end: pytest.approx(1100.5),
    }


@pytest.mark.asyncio
async def test_bybit_open_interest_history_converts_linear_size_with_matching_kline_price() -> None:
    start = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    end = start + timedelta(hours=1)
    service = PairSpreadQueryService()

    async def fake_get_json(url: str):
        query = parse_qs(urlparse(url).query)
        assert query["category"] == ["linear"]
        assert query["intervalTime"] == ["1h"]
        assert query["limit"] == ["200"]
        return {
            "retCode": 0,
            "result": {
                "list": [
                    {
                        "timestamp": str(int(end.timestamp() * 1000)),
                        "openInterest": "3",
                    },
                    {
                        "timestamp": str(int(start.timestamp() * 1000)),
                        "openInterest": "2",
                    },
                ],
                "nextPageCursor": "",
            },
        }

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        values = await service._fetch_bybit_open_interest_history(
            "BTCUSDT",
            start,
            end,
            60,
            [kline_at(start, 100), kline_at(end, 110)],
        )
    finally:
        await service.aclose()

    assert values == {start: pytest.approx(200), end: pytest.approx(330)}


@pytest.mark.asyncio
async def test_gate_open_interest_history_uses_open_interest_usd() -> None:
    start = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    end = start + timedelta(hours=1)
    requested_urls: list[str] = []
    service = PairSpreadQueryService()

    async def fake_get_json(url: str):
        requested_urls.append(url)
        query = parse_qs(urlparse(url).query)
        assert query["contract"] == ["BTC_USDT"]
        assert query["interval"] == ["1h"]
        assert query["limit"] == ["1000"]
        return [
            {"time": int(start.timestamp()), "open_interest_usd": "2000"},
            {"time": int(end.timestamp()), "open_interest_usd": "2200"},
        ]

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        values = await service._fetch_gate_open_interest_history("BTCUSDT", start, end, 60)
    finally:
        await service.aclose()

    assert len(requested_urls) == 1
    assert values == {start: pytest.approx(2000), end: pytest.approx(2200)}


def test_pair_hourly_volume_points_bucket_by_beijing_hour() -> None:
    points = build_pair_hourly_volume_points(
        [
            kline_at(datetime(2026, 7, 10, 15, 50, tzinfo=UTC), 100, 1_000),
            kline_at(datetime(2026, 7, 10, 16, 5, tzinfo=UTC), 101, 2_000),
        ],
        [
            kline_at(datetime(2026, 7, 10, 16, 15, tzinfo=UTC), 102, 5_000),
        ],
    )

    assert [point.bucket_at for point in points] == [
        datetime(2026, 7, 10, 15, 0, tzinfo=UTC),
        datetime(2026, 7, 10, 16, 0, tzinfo=UTC),
    ]
    assert points[0].leg1_volume_usdt == pytest.approx(1_000)
    assert points[0].leg2_volume_usdt is None
    assert points[0].total_volume_usdt == pytest.approx(1_000)
    assert points[1].leg1_volume_usdt == pytest.approx(2_000)
    assert points[1].leg2_volume_usdt == pytest.approx(5_000)
    assert points[1].total_volume_usdt == pytest.approx(7_000)
    assert points[1].volume_diff_usdt == pytest.approx(3_000)
    assert points[1].volume_ratio == pytest.approx(2.5)


def test_symbol_spread_points_align_against_base_exchange() -> None:
    points = build_symbol_spread_points(
        [kline(0, 100), kline(1, 101), kline(2, 102)],
        [kline(1, 102), kline(2, 105), kline(3, 108)],
    )

    assert [point.bucket_at.minute for point in points] == [1, 2]
    assert points[0].base_close == 101
    assert points[0].exchange_close == 102
    assert points[0].spread_abs == 1
    assert points[0].spread_pct == pytest.approx(1 / ((101 + 102) / 2) * 100)
    assert points[1].spread_abs == 3


def test_hyperliquid_history_limit_warning_recommends_15_minutes_for_30_days() -> None:
    warning = _hyperliquid_history_limit_warning(
        {"hyperliquid"},
        hours=720,
        interval_minutes=5,
    )

    assert warning is not None
    assert "最近5000根K线" in warning
    assert "需要约8640根" in warning
    assert "最多约17.4天" in warning
    assert "切换到15分钟可覆盖30天" in warning


def test_hyperliquid_history_limit_warning_is_not_needed_for_15_minutes() -> None:
    assert (
        _hyperliquid_history_limit_warning(
            {"hyperliquid"},
            hours=720,
            interval_minutes=15,
        )
        is None
    )


@pytest.mark.parametrize(
    ("hours", "requested_interval_seconds", "expected_interval_seconds"),
    [
        (168, 5, 5),
        (169, 5, 3_600),
        (169, 900, 3_600),
        (169, 14_400, 14_400),
        (8_761, 3_600, 86_400),
        (8_761, 14_400, 86_400),
    ],
)
def test_historical_interval_resolution_scales_with_query_window(
    hours: int,
    requested_interval_seconds: int,
    expected_interval_seconds: int,
) -> None:
    resolved = _resolve_historical_interval_seconds(hours, requested_interval_seconds)

    assert resolved == expected_interval_seconds
    if resolved != requested_interval_seconds:
        warning = _historical_interval_adjustment_warning(
            hours,
            requested_interval_seconds,
            resolved,
        )
        assert warning
        assert "自动调整" in warning


@pytest.mark.parametrize(
    ("interval_minutes", "binance", "okx", "bybit", "gate", "bitget_future", "bitget_spot", "hyperliquid"),
    [
        (60, "1h", "1H", "60", "1h", "1H", "1h", "1h"),
        (240, "4h", "4H", "240", "4h", "4H", "4h", "4h"),
        (1440, "1d", "1D", "D", "1d", "1D", "1day", "1d"),
    ],
)
def test_exchange_kline_interval_mapping_supports_hourly_and_daily_history(
    interval_minutes: int,
    binance: str,
    okx: str,
    bybit: str,
    gate: str,
    bitget_future: str,
    bitget_spot: str,
    hyperliquid: str,
) -> None:
    assert pair_spread_query_module._binance_interval(interval_minutes) == binance
    assert pair_spread_query_module._okx_interval(interval_minutes) == okx
    assert pair_spread_query_module._bybit_interval(interval_minutes) == bybit
    assert pair_spread_query_module._gate_interval(interval_minutes) == gate
    assert pair_spread_query_module._bitget_future_interval(interval_minutes) == bitget_future
    assert pair_spread_query_module._bitget_spot_interval(interval_minutes) == bitget_spot
    assert pair_spread_query_module._hyperliquid_interval(interval_minutes) == hyperliquid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interval_seconds", "expected_interval_minutes"),
    [(3_600, 60), (14_400, 240), (86_400, 1440)],
)
async def test_pair_spread_query_uses_large_intervals_as_historical_klines(
    interval_seconds: int,
    expected_interval_minutes: int,
) -> None:
    class FakePairSpreadService(PairSpreadQueryService):
        def __init__(self) -> None:
            super().__init__()
            self.requested_intervals: list[int] = []

        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            self.requested_intervals.append(interval_minutes)
            close = 100 if exchange == "binance" else 101
            return [kline_at(end - timedelta(minutes=interval_minutes), close)]

        async def _fetch_open_interest_history(self, *args, **kwargs):
            return {}

    service = FakePairSpreadService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            hours=720,
            interval_seconds=interval_seconds,
            now=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
            include_current=False,
        )
    finally:
        await service.aclose()

    assert result.interval_seconds == interval_seconds
    assert result.interval_minutes == expected_interval_minutes
    assert result.point_count == 1
    assert service.requested_intervals == [expected_interval_minutes, expected_interval_minutes]


@pytest.mark.asyncio
@pytest.mark.parametrize("interval_seconds", [5, 60])
async def test_pair_spread_query_returns_automatically_resolved_hyperliquid_dex(
    interval_seconds: int,
) -> None:
    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            return [kline_at(end - timedelta(minutes=interval_minutes), 100 if exchange == "lighter" else 101)]

        async def _fetch_current_with_warning(self, leg: PairSpreadLegQuery, warnings: list[str]):
            price = 100 if leg.exchange == "lighter" else 101
            snapshot = current_leg(leg.exchange, leg.symbol, price)
            return snapshot.model_copy(update={"dex": "xyz", "raw_symbol": "xyz:CL"}) if leg.exchange == "hyperliquid" else snapshot

        async def _query_open_interest(self, *args, **kwargs):
            return [], ("unavailable", "unavailable", "unavailable")

        async def _resolve_hyperliquid_coin(self, symbol: str, *, dex: str | None = None):
            assert (symbol, dex) == ("CLUSDT", None)
            return "xyz:CL", "xyz"

    service = FakePairSpreadService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="lighter", symbol="XAU"),
            PairSpreadLegQuery(exchange="hyperliquid", symbol="CL"),
            hours=4,
            interval_seconds=interval_seconds,
            now=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
            include_current=interval_seconds == 5,
        )
    finally:
        await service.aclose()
        _REALTIME_PAIR_SPREAD_CACHE.clear()

    assert result.leg1.dex is None
    assert result.leg2.symbol == "CLUSDT"
    assert result.leg2.dex == "xyz"
    assert result.point_count == 1


@pytest.mark.asyncio
async def test_pair_spread_query_builds_stats_current_and_funding() -> None:
    _REALTIME_PAIR_FUNDING_CACHE.clear()

    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            assert interval_minutes == 5
            first_bucket = start + timedelta(minutes=5)
            if exchange == "binance":
                return [
                    kline_at(first_bucket, 100, 100_000),
                    kline_at(first_bucket + timedelta(minutes=5), 101, 110_000),
                    kline_at(first_bucket + timedelta(minutes=10), 102, 120_000),
                ]
            return [
                kline_at(first_bucket, 1010, 200_000),
                kline_at(first_bucket + timedelta(minutes=5), 1030, 210_000),
                kline_at(first_bucket + timedelta(minutes=10), 1050, 220_000),
            ]

        async def _fetch_current_leg(self, exchange: str, symbol: str):
            return current_leg(
                exchange,
                symbol,
                100 if exchange == "binance" else 1040,
                volume_24h_usdt=1_000_000 if exchange == "binance" else 2_000_000,
            )

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            return [
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=datetime(2026, 7, 10, 8, 0, tzinfo=UTC),
                    funding_rate_pct=0.01 if exchange == "binance" else 0.02,
                )
            ]

        async def _fetch_open_interest_history(
            self,
            exchange: str,
            symbol: str,
            start,
            end,
            interval_minutes: int,
            price_klines,
        ):
            if exchange != "binance":
                return {}
            return {
                point.bucket_at: 1_000 + index * 100
                for index, point in enumerate(price_klines)
            }

    service = FakePairSpreadService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="BTC-USDT-SWAP"),
            hours=24,
            interval_minutes=5,
            leg2_multiplier=10,
            now=datetime(2026, 7, 10, 12, 2, 30, tzinfo=UTC),
        )
    finally:
        await service.aclose()

    assert result.leg1.symbol == "BTCUSDT"
    assert result.leg2.symbol == "BTCUSDT"
    assert result.point_count == 3
    assert result.spread_abs.current == 3
    assert result.spread_pct.current == pytest.approx((105 - 102) / ((102 + 105) / 2) * 100)
    assert result.current is not None
    assert result.current.leg2.price == 104
    assert result.current.leg1.volume_24h_usdt == pytest.approx(1_000_000)
    assert result.current.leg2.volume_24h_usdt == pytest.approx(2_000_000)
    assert result.current.spread_pct == pytest.approx((104 - 100) / ((100 + 104) / 2) * 100)
    assert result.interval_minutes == 5
    assert result.leg2_multiplier == 10
    assert len(result.hourly_volume) == 1
    assert result.hourly_volume[0].leg1_volume_usdt == pytest.approx(330_000)
    assert result.hourly_volume[0].leg2_volume_usdt == pytest.approx(630_000)
    assert result.hourly_volume[0].total_volume_usdt == pytest.approx(960_000)
    assert result.hourly_volume[0].volume_ratio == pytest.approx(630_000 / 330_000)
    assert len(result.funding_history) == 2
    assert len(result.realtime_funding) == 1
    assert result.realtime_funding[0].net_rate_pct == pytest.approx(0)
    assert result.warnings == []
    _REALTIME_PAIR_FUNDING_CACHE.clear()


@pytest.mark.asyncio
async def test_pair_spread_query_combines_exchange_history_with_realtime_oi_fallback() -> None:
    _REALTIME_PAIR_OPEN_INTEREST_CACHE.clear()
    now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    start = now - timedelta(hours=2)

    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            close = 100 if exchange == "binance" else 101
            return [kline_at(start, close), kline_at(start + timedelta(hours=1), close)]

        async def _fetch_current_leg(self, exchange: str, symbol: str):
            open_interest = 150 if exchange == "binance" else 250
            return current_leg(exchange, symbol, 100 if exchange == "binance" else 101).model_copy(
                update={"open_interest_usdt": open_interest}
            )

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            return []

        async def _fetch_open_interest_history(
            self,
            exchange: str,
            symbol: str,
            start,
            end,
            interval_minutes: int,
            price_klines,
        ):
            assert exchange == "binance"
            return {start: 100, start + timedelta(hours=1): 120}

    service = FakePairSpreadService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            hours=2,
            interval_seconds=3_600,
            now=now,
        )
    finally:
        await service.aclose()
        _REALTIME_PAIR_OPEN_INTEREST_CACHE.clear()

    assert result.open_interest_source == "mixed"
    assert result.open_interest_leg1_source == "exchange_history"
    assert result.open_interest_leg2_source == "realtime_snapshot"
    assert [point.bucket_at for point in result.open_interest] == [start, start + timedelta(hours=1), now]
    assert result.open_interest[1].leg1_change_usdt == pytest.approx(20)
    assert result.open_interest[-1].leg2_change_usdt is None


@pytest.mark.asyncio
async def test_pair_spread_funding_history_fetches_only_funding_points() -> None:
    start = datetime(2026, 7, 10, 0, 0, tzinfo=UTC)
    end = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)

    class FakePairSpreadService(PairSpreadQueryService):
        def __init__(self) -> None:
            super().__init__()
            self.kline_calls = 0
            self.current_calls = 0
            self.funding_windows: list[tuple[str, datetime, datetime]] = []

        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            self.kline_calls += 1
            return []

        async def _fetch_current_leg(self, exchange: str, symbol: str):
            self.current_calls += 1
            return current_leg(exchange, symbol, 100)

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            self.funding_windows.append((exchange, start, end))
            inside_time = start + timedelta(hours=8)
            return [
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=inside_time,
                    funding_rate_pct=0.01 if exchange == "binance" else 0.03,
                ),
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=end + timedelta(hours=8),
                    funding_rate_pct=0.99,
                ),
            ]

    service = FakePairSpreadService()
    try:
        result = await service.query_funding_history(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            start=start,
            end=end,
        )
    finally:
        await service.aclose()

    assert result.start_at == start
    assert result.end_at == end
    assert len(result.funding_history) == 2
    assert {point.exchange for point in result.funding_history} == {"binance", "okx"}
    assert all(start <= point.funding_time <= end for point in result.funding_history)
    assert service.kline_calls == 0
    assert service.current_calls == 0
    assert service.funding_windows == [("binance", start, end), ("okx", start, end)]


@pytest.mark.asyncio
async def test_symbol_spread_query_falls_back_to_available_base_exchange() -> None:
    now = datetime(2026, 7, 10, 12, 2, 30, tzinfo=UTC)

    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            first_bucket = start + timedelta(minutes=interval_minutes)
            if exchange == "binance":
                return []
            if exchange == "okx":
                return [
                    kline_at(first_bucket, 100),
                    kline_at(first_bucket + timedelta(minutes=interval_minutes), 101),
                ]
            return [
                kline_at(first_bucket, 102),
                kline_at(first_bucket + timedelta(minutes=interval_minutes), 104),
            ]

        async def _fetch_current_leg(self, exchange: str, symbol: str):
            price = {"binance": 99, "okx": 101, "bybit": 104}[exchange]
            return current_leg(exchange, symbol, price)

    service = FakePairSpreadService()
    try:
        result = await service.query_symbol_spreads(
            "btc",
            base_exchange="binance",
            exchanges=["binance", "okx", "bybit"],
            hours=1,
            interval_seconds=60,
            now=now,
        )
    finally:
        await service.aclose()

    assert result.symbol == "BTCUSDT"
    assert result.base_exchange == "okx"
    assert result.exchanges == ["okx", "bybit"]
    assert result.series[0].exchange == "bybit"
    assert result.series[0].point_count == 2
    assert result.series[0].spread_abs.current == 3
    assert result.series[0].current is not None
    assert result.series[0].current.spread_abs == 3
    assert "已改用 okx 做基准" in "；".join(result.warnings)


@pytest.mark.asyncio
async def test_pair_spread_query_historical_compare_skips_current_and_funding() -> None:
    class FakePairSpreadService(PairSpreadQueryService):
        def __init__(self) -> None:
            super().__init__()
            self.kline_windows: list[tuple[str, datetime, datetime, int]] = []
            self.current_calls = 0
            self.funding_calls = 0

        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            self.kline_windows.append((exchange, start, end, interval_minutes))
            close = 100 if exchange == "binance" else 101
            return [kline_at(end - timedelta(minutes=interval_minutes), close)]

        async def _fetch_current_leg(self, exchange: str, symbol: str):
            self.current_calls += 1
            return current_leg(exchange, symbol, 100)

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            self.funding_calls += 1
            return []

    service = FakePairSpreadService()
    historical_end = datetime(2026, 7, 9, 12, 2, 45, tzinfo=UTC)
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            hours=6,
            interval_seconds=60,
            now=historical_end,
            include_current=False,
        )
    finally:
        await service.aclose()

    floored_end = datetime(2026, 7, 9, 12, 2, tzinfo=UTC)
    assert result.observed_at == historical_end
    assert result.first_seen_at == floored_end - timedelta(minutes=1)
    assert result.last_seen_at == floored_end - timedelta(minutes=1)
    assert result.current is None
    assert result.funding_history == []
    assert result.realtime_funding == []
    assert service.current_calls == 0
    assert service.funding_calls == 0
    assert sorted((exchange, end, interval_minutes) for exchange, _, end, interval_minutes in service.kline_windows) == [
        ("binance", floored_end, 1),
        ("okx", floored_end, 1),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("interval_seconds", [5, 60])
@pytest.mark.parametrize("historical_end", [False, True])
async def test_pair_current_ages_use_clock_after_fetch(
    monkeypatch: pytest.MonkeyPatch, interval_seconds: int, historical_end: bool,
) -> None:
    request_time = datetime(2026, 11, 1, 8, tzinfo=UTC)
    clock_time = request_time
    window_end = request_time - timedelta(hours=1) if historical_end else request_time
    legs = [PairSpreadLegQuery(exchange=exchange, symbol="btc") for exchange in ("binance", "okx")]

    async def fetch_current(exchange: str, symbol: str, **kwargs):
        nonlocal clock_time
        clock_time = request_time + timedelta(seconds=3)
        return current_leg(exchange, symbol, 100).model_copy(update={
            "timestamp": request_time,
            "upstream_timestamp": request_time - timedelta(seconds=2),
            "mid_price": None, "funding_rate_pct": None,
        })

    service = PairSpreadQueryService()
    monkeypatch.setattr(pair_spread_query_module, "utc_now", lambda: clock_time)
    monkeypatch.setattr(service, "_fetch_current_leg", fetch_current)
    monkeypatch.setattr(service, "_fetch_klines", AsyncMock(return_value=[
        kline_at(window_end - timedelta(minutes=1), 100),
    ]))
    monkeypatch.setattr(service, "_fetch_funding_history", AsyncMock(return_value=[]))
    monkeypatch.setattr(service, "_fetch_open_interest_history", AsyncMock(return_value={}))
    try:
        result = await service.query(
            *legs, hours=1, interval_seconds=interval_seconds,
            now=window_end if historical_end else None,
        )
        assert result.observed_at == window_end
        assert result.current is not None
        for leg in (result.current.leg1, result.current.leg2):
            assert leg.age_ms == 3000
            assert leg.source_age_ms == 5000
            assert leg.time_source == "upstream"
    finally:
        await service.aclose()
        _REALTIME_PAIR_SPREAD_CACHE.clear()


@pytest.mark.asyncio
async def test_historical_window_keeps_newer_realtime_samples_in_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_time = datetime(2026, 11, 1, 8, tzinfo=UTC)
    historical_end = request_time - timedelta(hours=1)
    legs = [PairSpreadLegQuery(exchange=exchange, symbol="btc") for exchange in ("binance", "okx")]
    key = pair_spread_query_module._realtime_cache_key(
        *legs, leg2_multiplier=1, interval_seconds=5,
    )
    timestamps = [
        historical_end - timedelta(hours=1, seconds=5),
        historical_end - timedelta(seconds=5), historical_end,
        request_time - timedelta(seconds=5), request_time,
    ]
    _REALTIME_PAIR_SPREAD_CACHE[key] = [PairSpreadPoint(
        bucket_at=timestamp, leg1_close=100, leg2_close=101, spread_abs=1, spread_pct=1,
    ) for timestamp in timestamps]
    service = PairSpreadQueryService()
    monkeypatch.setattr(pair_spread_query_module, "utc_now", lambda: request_time)
    monkeypatch.setattr(service, "_fetch_current_leg", AsyncMock(side_effect=[
        current_leg(exchange, "BTCUSDT", 100).model_copy(update={
            "mid_price": None, "funding_rate_pct": None,
        }) for exchange in ("binance", "okx", "binance", "okx", "binance", "okx")
    ]))
    try:
        historical = await service.query(*legs, hours=1, interval_seconds=5, now=historical_end)
        assert [point.bucket_at for point in historical.points] == timestamps[1:3]
        assert historical.actual_samples == 2
        assert [point.bucket_at for point in _REALTIME_PAIR_SPREAD_CACHE[key]] == timestamps

        realtime = await service.query(*legs, hours=1, interval_seconds=5)
        assert [point.bucket_at for point in realtime.points] == timestamps[2:]
        assert realtime.actual_samples == 3
        assert [point.bucket_at for point in _REALTIME_PAIR_SPREAD_CACHE[key]] == timestamps

        wider = await service.query(*legs, hours=3, interval_seconds=5)
        assert [point.bucket_at for point in wider.points] == timestamps
    finally:
        await service.aclose()
        _REALTIME_PAIR_SPREAD_CACHE.clear()


@pytest.mark.asyncio
async def test_short_window_lightweight_floating_watch_preserves_4h_realtime_caches_and_appends_sample() -> None:
    _REALTIME_PAIR_SPREAD_CACHE.clear()
    _REALTIME_PAIR_FUNDING_CACHE.clear()
    _REALTIME_PAIR_OPEN_INTEREST_CACHE.clear()

    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_current_leg(
            self,
            exchange: str,
            symbol: str,
            market_type: MarketType = MarketType.FUTURE,
        ):
            is_left = exchange == "binance"
            price = 100.0 if is_left else self.right_price
            funding = 0.01 if is_left else self.right_funding
            oi = self.left_oi if is_left else self.right_oi
            return current_leg(exchange, symbol, price, market_type).model_copy(
                update={
                    "funding_rate_pct": funding,
                    "open_interest_usdt": oi,
                }
            )

    legs = (
        PairSpreadLegQuery(exchange="binance", symbol="btc"),
        PairSpreadLegQuery(exchange="okx", symbol="btc"),
    )
    base = datetime(2026, 7, 10, 8, 30, 0, tzinfo=UTC)
    t0 = base
    t1 = base + timedelta(hours=1, minutes=30)
    t2 = base + timedelta(hours=3)
    t3 = base + timedelta(hours=3, minutes=30)
    t4 = t3 + timedelta(seconds=5)

    service = FakePairSpreadService()
    try:
        for ts, right_price, right_funding, left_oi, right_oi in (
            (t0, 101.0, 0.02, 1_000.0, 2_000.0),
            (t1, 102.0, 0.03, 1_050.0, 2_100.0),
            (t2, 103.0, 0.04, 1_100.0, 2_150.0),
        ):
            service.right_price = right_price
            service.right_funding = right_funding
            service.left_oi = left_oi
            service.right_oi = right_oi
            initial_4h = await service.query(*legs, hours=4, interval_seconds=5, now=ts)

        assert [point.bucket_at for point in initial_4h.points] == [t0, t1, t2]

        # Floating watch refreshes 1h window with include_series=False.
        service.right_price = 104.0
        service.right_funding = 0.05
        service.left_oi = 1_160.0
        service.right_oi = 2_250.0
        floating_1h = await service.query(
            *legs,
            hours=1,
            interval_seconds=5,
            now=t3,
            include_series=False,
        )
        assert floating_1h.points == []
        assert floating_1h.open_interest == []
        assert floating_1h.realtime_funding == []
        assert floating_1h.funding_history == []
        assert floating_1h.point_count == 2
        assert floating_1h.spread_abs.current == pytest.approx(4.0)
        assert floating_1h.current is not None
        assert floating_1h.current.spread_abs == pytest.approx(4.0)

        # Monitor page queries 4h again: 1h~4h history AND floating watch sample must all be intact.
        service.right_price = 105.0
        service.right_funding = 0.06
        service.left_oi = 1_200.0
        service.right_oi = 2_300.0
        resumed_4h = await service.query(*legs, hours=4, interval_seconds=5, now=t4)

        assert [point.bucket_at for point in resumed_4h.points] == [t0, t1, t2, t3, t4]
        assert [point.spread_abs for point in resumed_4h.points] == pytest.approx([1, 2, 3, 4, 5])
        assert [point.bucket_at for point in resumed_4h.realtime_funding] == [t0, t1, t2, t3, t4]
        assert [point.bucket_at for point in resumed_4h.open_interest] == [t0, t1, t2, t3, t4]
        assert resumed_4h.open_interest[0].leg1_change_usdt is None
        assert resumed_4h.open_interest[3].leg1_change_usdt == pytest.approx(60.0)
        assert resumed_4h.open_interest[3].leg2_change_usdt == pytest.approx(100.0)
        assert resumed_4h.open_interest[4].leg1_change_usdt == pytest.approx(40.0)
        assert resumed_4h.open_interest[4].leg2_change_usdt == pytest.approx(50.0)
    finally:
        await service.aclose()
        _REALTIME_PAIR_SPREAD_CACHE.clear()
        _REALTIME_PAIR_FUNDING_CACHE.clear()
        _REALTIME_PAIR_OPEN_INTEREST_CACHE.clear()


@pytest.mark.asyncio
async def test_symbol_spread_short_window_preserves_4h_realtime_cache() -> None:
    _REALTIME_SYMBOL_SPREAD_CACHE.clear()

    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_current_leg(
            self,
            exchange: str,
            symbol: str,
            market_type: MarketType = MarketType.FUTURE,
        ):
            price = 100.0 if exchange == "binance" else self.okx_price
            return current_leg(exchange, symbol, price, market_type)

    base = datetime(2026, 7, 10, 8, 30, 0, tzinfo=UTC)
    t0 = base
    t1 = base + timedelta(hours=3)
    t2 = base + timedelta(hours=3, minutes=30)

    service = FakePairSpreadService()
    try:
        service.okx_price = 101.0
        await service.query_symbol_spreads(
            "btc",
            base_exchange="binance",
            exchanges=["binance", "okx"],
            hours=4,
            interval_seconds=5,
            now=t0,
        )
        service.okx_price = 102.0
        await service.query_symbol_spreads(
            "btc",
            base_exchange="binance",
            exchanges=["binance", "okx"],
            hours=4,
            interval_seconds=5,
            now=t1,
        )
        service.okx_price = 103.0
        short_window = await service.query_symbol_spreads(
            "btc",
            base_exchange="binance",
            exchanges=["binance", "okx"],
            hours=1,
            interval_seconds=5,
            now=t2,
        )
        assert [point.bucket_at for point in short_window.series[0].points] == [t1, t2]

        resumed_4h = await service.query_symbol_spreads(
            "btc",
            base_exchange="binance",
            exchanges=["binance", "okx"],
            hours=4,
            interval_seconds=5,
            now=t2,
        )
        assert [point.bucket_at for point in resumed_4h.series[0].points] == [t0, t1, t2]
    finally:
        await service.aclose()
        _REALTIME_SYMBOL_SPREAD_CACHE.clear()


@pytest.mark.asyncio
async def test_pair_spread_query_accumulates_realtime_second_points() -> None:
    _REALTIME_PAIR_SPREAD_CACHE.clear()
    _REALTIME_PAIR_FUNDING_CACHE.clear()

    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_current_leg(
            self,
            exchange: str,
            symbol: str,
            market_type: MarketType = MarketType.FUTURE,
        ):
            price = 100 if exchange == "binance" else self.right_price
            leg = current_leg(exchange, symbol, price, market_type)
            rate = 0.01 if exchange == "binance" else self.right_funding
            return leg.model_copy(update={"funding_rate_pct": rate})

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            return []

    service = FakePairSpreadService()
    service.right_price = 101
    service.right_funding = 0.02
    try:
        first = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            hours=1,
            interval_seconds=5,
            now=datetime(2026, 7, 10, 12, 0, 3, tzinfo=UTC),
        )
        service.right_price = 102
        service.right_funding = 0.03
        updated_same_bucket = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            hours=1,
            interval_seconds=5,
            now=datetime(2026, 7, 10, 12, 0, 4, tzinfo=UTC),
        )
        service.right_price = 103
        service.right_funding = 0.04
        next_bucket = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            hours=1,
            interval_seconds=5,
            now=datetime(2026, 7, 10, 12, 0, 8, tzinfo=UTC),
        )
    finally:
        await service.aclose()
        _REALTIME_PAIR_SPREAD_CACHE.clear()
        _REALTIME_PAIR_FUNDING_CACHE.clear()

    assert first.interval_seconds == 5
    assert first.interval_minutes == 1
    assert first.points[0].bucket_at == datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    assert first.point_count == 1
    assert "实时采样" in first.warnings[0]
    assert updated_same_bucket.point_count == 1
    assert updated_same_bucket.spread_abs.current == 2
    assert updated_same_bucket.realtime_funding[0].net_rate_pct == pytest.approx(0.02)
    assert next_bucket.point_count == 2
    assert [point.bucket_at.second for point in next_bucket.points] == [0, 5]
    assert next_bucket.spread_abs.current == 3
    assert [point.bucket_at.second for point in next_bucket.realtime_funding] == [0, 5]
    assert next_bucket.realtime_funding[-1].net_rate_pct == pytest.approx(0.03)


@pytest.mark.asyncio
async def test_symbol_spread_query_accumulates_realtime_second_points() -> None:
    _REALTIME_SYMBOL_SPREAD_CACHE.clear()

    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_current_leg(
            self,
            exchange: str,
            symbol: str,
            market_type: MarketType = MarketType.FUTURE,
        ):
            price = 100 if exchange == "binance" else self.okx_price
            return current_leg(exchange, symbol, price, market_type)

    service = FakePairSpreadService()
    service.okx_price = 101
    try:
        first = await service.query_symbol_spreads(
            "btc",
            base_exchange="binance",
            exchanges=["binance", "okx"],
            hours=1,
            interval_seconds=5,
            now=datetime(2026, 7, 10, 12, 0, 3, tzinfo=UTC),
        )
        service.okx_price = 102
        updated_same_bucket = await service.query_symbol_spreads(
            "btc",
            base_exchange="binance",
            exchanges=["binance", "okx"],
            hours=1,
            interval_seconds=5,
            now=datetime(2026, 7, 10, 12, 0, 4, tzinfo=UTC),
        )
        service.okx_price = 103
        next_bucket = await service.query_symbol_spreads(
            "btc",
            base_exchange="binance",
            exchanges=["binance", "okx"],
            hours=1,
            interval_seconds=5,
            now=datetime(2026, 7, 10, 12, 0, 8, tzinfo=UTC),
        )
    finally:
        await service.aclose()
        _REALTIME_SYMBOL_SPREAD_CACHE.clear()

    assert first.interval_seconds == 5
    assert first.point_count == 1
    assert first.series[0].points[0].bucket_at == datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    assert "实时采样" in first.warnings[0]
    assert updated_same_bucket.point_count == 1
    assert updated_same_bucket.series[0].spread_abs.current == 2
    assert next_bucket.point_count == 2
    assert [point.bucket_at.second for point in next_bucket.series[0].points] == [0, 5]
    assert next_bucket.series[0].spread_abs.current == 3


@pytest.mark.asyncio
async def test_pair_spread_funding_recorder_persists_minute_samples() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    right_funding = {"value": 0.02}

    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_current_leg(
            self,
            exchange: str,
            symbol: str,
            market_type: MarketType = MarketType.FUTURE,
        ):
            leg = current_leg(exchange, symbol, 100 if exchange == "binance" else 101, market_type)
            rate = 0.01 if exchange == "binance" else right_funding["value"]
            return leg.model_copy(update={"funding_rate_pct": rate})

    repo = PairSpreadFundingRepository(db)
    recorder = PairSpreadFundingRecorder(repo, service_factory=FakePairSpreadService)
    request = PairSpreadFundingRecordRequest(
        leg1=PairSpreadLegQuery(exchange="binance", symbol="btc"),
        leg2=PairSpreadLegQuery(exchange="okx", symbol="btc"),
        leg2_multiplier=1,
    )

    try:
        first = await recorder.upsert_watch(
            request,
            hours=1,
            now=datetime(2026, 7, 10, 12, 0, 30, tzinfo=UTC),
        )
        right_funding["value"] = 0.04
        await recorder.collect_once(now=datetime(2026, 7, 10, 12, 1, 30, tzinfo=UTC))
        second = await recorder.status_for(
            request,
            hours=1,
            now=datetime(2026, 7, 10, 12, 2, tzinfo=UTC),
        )
        stopped = await recorder.delete_watch(
            request,
            hours=1,
            now=datetime(2026, 7, 10, 12, 2, tzinfo=UTC),
        )
    finally:
        await db.close()

    assert first.watched is True
    assert len(first.samples) == 1
    assert first.samples[0].bucket_at == datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    assert first.samples[0].net_rate_pct == pytest.approx(0.01)
    assert second.watched is True
    assert [sample.bucket_at.minute for sample in second.samples] == [0, 1]
    assert [sample.net_rate_pct for sample in second.samples] == pytest.approx([0.01, 0.03])
    assert second.item is not None
    assert second.item.sample_count == 2
    assert stopped.watched is False


@pytest.mark.asyncio
async def test_pair_spread_query_keeps_spot_and_future_legs_separate() -> None:
    now = datetime(2026, 7, 10, 12, 2, 30, tzinfo=UTC)

    class FakePairSpreadService(PairSpreadQueryService):
        def __init__(self) -> None:
            super().__init__()
            self.kline_market_types: list[MarketType] = []
            self.funding_markets: list[tuple[str, str]] = []

        async def _fetch_klines(
            self,
            exchange: str,
            symbol: str,
            start,
            end,
            interval_minutes: int,
            market_type: MarketType = MarketType.FUTURE,
        ):
            self.kline_market_types.append(market_type)
            first_bucket = start + timedelta(minutes=interval_minutes)
            close = 101 if market_type == MarketType.FUTURE else 100
            return [kline_at(first_bucket, close)]

        async def _fetch_current_leg(
            self,
            exchange: str,
            symbol: str,
            market_type: MarketType = MarketType.FUTURE,
        ):
            return current_leg(exchange, symbol, 101 if market_type == MarketType.FUTURE else 100, market_type)

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            self.funding_markets.append((exchange, symbol))
            return []

    service = FakePairSpreadService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="bybit", symbol="dexe", market_type=MarketType.FUTURE),
            PairSpreadLegQuery(exchange="bybit", symbol="dexe", market_type=MarketType.SPOT),
            hours=1,
            interval_minutes=1,
            now=now,
        )
    finally:
        await service.aclose()

    assert result.leg1.market_type == MarketType.FUTURE
    assert result.leg2.market_type == MarketType.SPOT
    assert result.point_count == 1
    assert result.current is not None
    assert result.current.leg1.market_type == MarketType.FUTURE
    assert result.current.leg2.market_type == MarketType.SPOT
    assert sorted(service.kline_market_types) == [MarketType.FUTURE, MarketType.SPOT]
    assert service.funding_markets == [("bybit", "DEXEUSDT")]


@pytest.mark.asyncio
async def test_pair_spread_query_falls_back_to_available_window() -> None:
    now = datetime(2026, 7, 10, 12, 30, tzinfo=UTC)
    point_time = now - timedelta(hours=2)

    class FakePairSpreadService(PairSpreadQueryService):
        def __init__(self) -> None:
            super().__init__()
            self.window_hours: list[int] = []

        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            self.window_hours.append(round((end - start).total_seconds() / 3600))
            if start < end - timedelta(hours=168):
                return []
            close = 100 if exchange == "binance" else 103
            return [kline_at(point_time, close)]

        async def _fetch_current_leg(self, exchange: str, symbol: str):
            return current_leg(exchange, symbol, 100 if exchange == "binance" else 103)

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            return []

        async def _fetch_open_interest_history(self, *args, **kwargs):
            return {}

    service = FakePairSpreadService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            hours=720,
            interval_minutes=5,
            now=now,
        )
    finally:
        await service.aclose()

    assert 720 in service.window_hours
    assert 168 in service.window_hours
    assert result.hours == 720
    assert result.point_count == 1
    assert result.first_seen_at == point_time
    assert any("自动改查最近7天" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_pair_spread_query_dedupes_repeated_kline_failures() -> None:
    class FakePairSpreadService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            raise RuntimeError("Hyperliquid 接口返回 HTTP 500，可能是该合约未上线、名称不匹配，或接口临时异常")

    service = FakePairSpreadService()
    try:
        with pytest.raises(PairSpreadQueryError) as exc_info:
            await service.query(
                PairSpreadLegQuery(exchange="hyperliquid", symbol="skhy"),
                PairSpreadLegQuery(exchange="hyperliquid", symbol="skhynix"),
                hours=24,
                interval_minutes=1,
                now=datetime(2026, 7, 10, 12, 30, tzinfo=UTC),
            )
    finally:
        await service.aclose()

    message = str(exc_info.value)
    assert message.count("hyperliquid:合约:SKHYUSDT 分钟K线失败") == 1
    assert message.count("hyperliquid:合约:SKHYNIXUSDT 分钟K线失败") == 1
    assert "developer.mozilla.org" not in message


@pytest.mark.asyncio
async def test_hyperliquid_klines_resolve_prefixed_hip3_coin() -> None:
    start = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    bodies: list[dict[str, Any]] = []

    service = PairSpreadQueryService()

    async def fake_post_json(url: str, body: dict[str, Any]):
        bodies.append(body)
        if body.get("type") == "perpDexs":
            return [None, {"name": "xyz"}]
        if body.get("type") == "allPerpMetas":
            return [
                {"universe": [{"name": "BTC"}]},
                {"universe": [{"name": "xyz:SKHY"}]},
            ]
        if body.get("type") == "candleSnapshot":
            assert body["req"]["coin"] == "xyz:SKHY"
            return [{"t": int(start.timestamp() * 1000), "c": "10"}]
        raise AssertionError(f"unexpected body: {body}")

    service._post_json = fake_post_json  # type: ignore[method-assign]
    try:
        points = await service._fetch_hyperliquid_klines("SKHYUSDT", start, end, 1)
    finally:
        await service.aclose()

    assert points == [PairSpreadKlinePoint(bucket_at=start, close=10)]
    assert [body.get("type") for body in bodies] == [
        "perpDexs",
        "allPerpMetas",
        "candleSnapshot",
    ]


def test_pair_spread_hyperliquid_symbol_extracts_dex() -> None:
    embedded = PairSpreadLegQuery(exchange="hyperliquid", symbol="io:OAI")
    assert embedded.symbol == "OAIUSDT"
    assert embedded.dex == "io"

    selected = PairSpreadLegQuery(exchange="hyperliquid", symbol="OAI", dex="IO")
    assert selected.symbol == "OAIUSDT"
    assert selected.dex == "io"

    main = PairSpreadLegQuery(exchange="hyperliquid", symbol="BTC", dex="MAIN")
    assert main.symbol == "BTCUSDT"
    assert main.dex == "main"

    with pytest.raises(ValidationError):
        PairSpreadLegQuery(exchange="hyperliquid", symbol="io:OAI", dex="xyz")
    with pytest.raises(ValidationError):
        PairSpreadLegQuery(exchange="hyperliquid", symbol="OAI", market_type=MarketType.SPOT, dex="io")
    with pytest.raises(ValidationError):
        PairSpreadLegQuery(exchange="binance", symbol="OAI", dex="io")


@pytest.mark.asyncio
async def test_hyperliquid_selected_dex_uses_raw_coin_for_all_market_requests() -> None:
    start = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    end = start + timedelta(hours=1)
    bodies: list[dict[str, Any]] = []
    service = PairSpreadQueryService()

    async def fake_post_json(url: str, body: dict[str, Any]):
        bodies.append(body)
        if body.get("type") == "metaAndAssetCtxs":
            assert body.get("dex") == "io"
            return [
                {"universe": [{"name": "io:OAI"}]},
                [
                    {
                        "markPx": "1.25",
                        "oraclePx": "1.24",
                        "midPx": "1.245",
                        "openInterest": "10",
                        "funding": "0.001",
                        "dayNtlVlm": "1000",
                    }
                ],
            ]
        if body.get("type") == "candleSnapshot":
            assert body["req"]["coin"] == "io:OAI"
            return [{"t": int(start.timestamp() * 1000), "c": "1.20"}]
        if body.get("type") == "fundingHistory":
            assert body["coin"] == "io:OAI"
            return [
                {
                    "time": int(start.timestamp() * 1000),
                    "fundingRate": "0.001",
                }
            ]
        if body.get("type") == "l2Book":
            assert body["coin"] == "io:OAI"
            return {"levels": [[{"px": "1.24"}], [{"px": "1.25"}]]}
        raise AssertionError(f"unexpected body: {body}")

    service._post_json = fake_post_json  # type: ignore[method-assign]
    try:
        klines = await service._fetch_hyperliquid_klines(
            "OAIUSDT",
            start,
            end,
            60,
            dex="io",
        )
        current = await service._fetch_hyperliquid_current("OAIUSDT", dex="io")
        funding = await service._fetch_hyperliquid_funding(
            "OAIUSDT",
            start,
            end,
            dex="io",
        )
    finally:
        await service.aclose()

    assert klines == [PairSpreadKlinePoint(bucket_at=start, close=1.2)]
    assert current.dex == "io"
    assert current.raw_symbol == "io:OAI"
    assert current.open_interest_usdt == pytest.approx(12.5)
    assert len(funding) == 1
    assert funding[0].dex == "io"
    assert funding[0].symbol == "OAIUSDT"
    assert [body.get("type") for body in bodies] == [
        "metaAndAssetCtxs",
        "candleSnapshot",
        "l2Book",
        "fundingHistory",
    ]


@pytest.mark.asyncio
async def test_hyperliquid_without_dex_rejects_ambiguous_same_name_asset() -> None:
    service = PairSpreadQueryService()

    async def fake_post_json(url: str, body: dict[str, Any]):
        if body.get("type") == "perpDexs":
            return [{"name": "xyz"}, {"name": "io"}]
        if body.get("type") == "allPerpMetas":
            return [
                {"universe": [{"name": "BTC"}]},
                {"universe": [{"name": "xyz:COIN"}]},
                {"universe": [{"name": "io:COIN"}]},
            ]
        raise AssertionError(f"unexpected body: {body}")

    service._post_json = fake_post_json  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="多个 perp DEX"):
            await service._resolve_hyperliquid_coin("COINUSDT")
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_hyperliquid_without_dex_ignores_delisted_markets() -> None:
    service = PairSpreadQueryService()

    async def fake_post_json(url: str, body: dict[str, Any]):
        if body.get("type") == "perpDexs":
            return [{"name": "para"}, {"name": "io"}]
        if body.get("type") == "allPerpMetas":
            return [
                {"universe": []},
                {"universe": [{"name": "para:ANTH", "isDelisted": True}]},
                {"universe": [{"name": "io:ANTH", "isDelisted": False}]},
            ]
        raise AssertionError(f"unexpected body: {body}")

    service._post_json = fake_post_json  # type: ignore[method-assign]
    try:
        resolved = await service._resolve_hyperliquid_coin("ANTHUSDT")
    finally:
        await service.aclose()

    assert resolved == ("io:ANTH", "io")


@pytest.mark.asyncio
async def test_hyperliquid_main_dex_is_explicit_but_uses_main_api_payload() -> None:
    service = PairSpreadQueryService()
    bodies: list[dict[str, Any]] = []

    async def fake_post_json(url: str, body: dict[str, Any]):
        bodies.append(body)
        if body.get("type") == "metaAndAssetCtxs":
            assert "dex" not in body
            return [
                {"universe": [{"name": "BTC"}]},
                [
                    {
                        "markPx": "100",
                        "oraclePx": "99",
                        "midPx": "100",
                        "openInterest": "10",
                        "funding": "0.001",
                    }
                ],
            ]
        if body.get("type") == "l2Book":
            assert body["coin"] == "BTC"
            return {"levels": [[{"px": "99.9"}], [{"px": "100.1"}]]}
        raise AssertionError(f"unexpected body: {body}")

    service._post_json = fake_post_json  # type: ignore[method-assign]
    try:
        resolved = await service._resolve_hyperliquid_coin("BTCUSDT", dex="main")
        current = await service._fetch_hyperliquid_current("BTCUSDT", dex="main")
    finally:
        await service.aclose()

    assert resolved == ("BTC", "")
    assert current.dex == "main"
    assert [body.get("type") for body in bodies] == ["metaAndAssetCtxs", "l2Book"]


@pytest.mark.asyncio
async def test_list_hyperliquid_markets_returns_each_perp_dex() -> None:
    service = PairSpreadQueryService()

    async def fake_post_json(url: str, body: dict[str, Any]):
        if body.get("type") == "perpDexs":
            return [
                {"name": "xyz", "fullName": "XYZ"},
                {"name": "io", "fullName": "EntropyIO"},
            ]
        if body.get("type") == "allPerpMetas":
            return [
                {"universe": [{"name": "BTC"}]},
                {"universe": [{"name": "xyz:COIN"}]},
                {"universe": [{"name": "io:OAI"}]},
            ]
        raise AssertionError(f"unexpected body: {body}")

    service._post_json = fake_post_json  # type: ignore[method-assign]
    try:
        markets = await service.list_hyperliquid_markets()
    finally:
        await service.aclose()

    assert [market.dex for market in markets] == ["main", "xyz", "io"]
    assert markets[1].full_name == "XYZ"
    assert markets[2].assets[0].raw_symbol == "io:OAI"
    assert markets[2].assets[0].base == "OAI"


@pytest.mark.asyncio
async def test_bitget_klines_continue_after_empty_early_chunk() -> None:
    start = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)
    end = start + timedelta(minutes=1001)
    first_data_bucket = start + timedelta(minutes=1000)
    requested_starts: list[int] = []

    service = PairSpreadQueryService()

    async def fake_get_json(url: str):
        query = parse_qs(urlparse(url).query)
        start_ms = int(query["startTime"][0])
        requested_starts.append(start_ms)
        if len(requested_starts) == 1:
            return {"data": []}
        return {"data": [[int(first_data_bucket.timestamp() * 1000), "0", "0", "0", "10"]]}

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        points = await service._fetch_bitget_klines("BTCUSDT", start, end, 1)
    finally:
        await service.aclose()

    assert len(requested_starts) == 2
    assert points == [PairSpreadKlinePoint(bucket_at=first_data_bucket, close=10)]


@pytest.mark.asyncio
async def test_bitget_spot_klines_use_spot_endpoint_and_granularity() -> None:
    start = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)
    end = start + timedelta(minutes=1)
    requested_urls: list[str] = []
    service = PairSpreadQueryService()

    async def fake_get_json(url: str):
        requested_urls.append(url)
        query = parse_qs(urlparse(url).query)
        assert "/api/v2/spot/market/candles" in url
        assert query["symbol"] == ["DEXEUSDT"]
        assert query["granularity"] == ["1min"]
        return {"data": [[int(start.timestamp() * 1000), "0", "0", "0", "10"]]}

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        points = await service._fetch_bitget_spot_klines("DEXEUSDT", start, end, 1)
    finally:
        await service.aclose()

    assert requested_urls
    assert points == [PairSpreadKlinePoint(bucket_at=start, close=10)]


@pytest.mark.asyncio
async def test_bybit_spot_current_uses_spot_ticker_without_funding() -> None:
    service = PairSpreadQueryService()
    requested_urls: list[str] = []

    async def fake_get_json(url: str):
        requested_urls.append(url)
        return {
            "result": {
                "list": [
                    {
                        "symbol": "DEXEUSDT",
                        "bid1Price": "10",
                        "ask1Price": "10.2",
                        "lastPrice": "10.1",
                        "turnover24h": "123456.78",
                    }
                ]
            }
        }

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        leg = await service._fetch_bybit_spot_current("DEXEUSDT")
    finally:
        await service.aclose()

    assert requested_urls == ["https://api.bybit.com/v5/market/tickers?category=spot&symbol=DEXEUSDT"]
    assert leg.market_type == MarketType.SPOT
    assert leg.price == pytest.approx(10.1)
    assert leg.price_field == PairSpreadPriceField.MID_PRICE
    assert leg.volume_24h_usdt == pytest.approx(123456.78)
    assert leg.funding_rate_pct is None
    assert leg.funding_next_time is None


@pytest.mark.asyncio
async def test_bybit_current_uses_instruments_info_for_funding_interval_and_limits() -> None:
    service = PairSpreadQueryService()
    requested_urls: list[str] = []

    async def fake_get_json(url: str):
        requested_urls.append(url)
        if "market/tickers" in url:
            return {
                "result": {
                    "list": [
                        {
                            "symbol": "HOMEUSDT",
                            "markPrice": "0.009126",
                            "indexPrice": "0.009291",
                            "bid1Price": "0.00910",
                            "ask1Price": "0.009115",
                            "lastPrice": "0.00912",
                            "turnover24h": "234567.89",
                            "fundingRate": "-0.019844",
                            "nextFundingTime": "1784256000000",
                        }
                    ]
                }
            }
        if "market/instruments-info" in url:
            return {
                "result": {
                    "list": [
                        {
                            "symbol": "HOMEUSDT",
                            "fundingInterval": "240",
                            "upperFundingRate": "0.020000",
                            "lowerFundingRate": "-0.020000",
                        }
                    ]
                }
            }
        if "market/open-interest" in url:
            return {
                "result": {
                    "list": [
                        {
                            "openInterest": "2000000",
                        }
                    ]
                }
            }
        if "market/account-ratio" in url:
            return {
                "result": {
                    "list": [
                        {
                            "buyRatio": "0.55",
                            "sellRatio": "0.45",
                        }
                    ]
                }
            }
        raise AssertionError(f"unexpected url: {url}")

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        leg = await service._fetch_bybit_current("HOMEUSDT")
    finally:
        await service.aclose()

    assert any("market/tickers" in url for url in requested_urls)
    assert any("market/instruments-info" in url for url in requested_urls)
    assert leg.mid_price == pytest.approx((0.00910 + 0.009115) / 2)
    assert leg.volume_24h_usdt == pytest.approx(234567.89)
    assert leg.funding_rate_pct == pytest.approx(-1.9844)
    assert leg.funding_interval_hours == pytest.approx(4)
    assert leg.funding_rate_upper_pct == pytest.approx(2)
    assert leg.funding_rate_lower_pct == pytest.approx(-2)
    assert leg.open_interest_contracts == pytest.approx(2_000_000)
    assert leg.open_interest_usdt == pytest.approx(2_000_000 * 0.009126)
    assert leg.long_account_pct == pytest.approx(55)
    assert leg.short_account_pct == pytest.approx(45)
    assert leg.long_short_ratio == pytest.approx(0.55 / 0.45)


@pytest.mark.asyncio
async def test_binance_like_current_uses_funding_info_for_interval_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 7, 17, 10, 40, tzinfo=UTC)
    monkeypatch.setattr(pair_spread_query_module, "utc_now", lambda: now)
    service = PairSpreadQueryService()
    requested_urls: list[str] = []

    async def fake_get_json(url: str):
        requested_urls.append(url)
        if "premiumIndex" in url:
            return {
                "symbol": "HOMEUSDT",
                "markPrice": "0.009126",
                "indexPrice": "0.009291",
                "lastFundingRate": "-0.019844",
            }
        if "ticker/bookTicker" in url:
            return {
                "symbol": "HOMEUSDT",
                "bidPrice": "0.00910",
                "askPrice": "0.009115",
                "time": "1790092800123",
            }
        if "fundingInfo" in url:
            return [
                {
                    "symbol": "HOMEUSDT",
                    "fundingIntervalHours": "4",
                    "adjustedFundingRateCap": "0.020000",
                    "adjustedFundingRateFloor": "-0.020000",
                }
            ]
        if "openInterest" in url:
            return {
                "symbol": "HOMEUSDT",
                "openInterest": "3000000",
            }
        if "globalLongShortAccountRatio" in url:
            return [
                {
                    "longAccount": "0.54",
                    "shortAccount": "0.46",
                    "longShortRatio": "1.1739",
                }
            ]
        if "exchangeInfo" in url:
            return {
                "symbols": [
                    {
                        "symbol": "HOMEUSDT",
                        "contractType": "PERPETUAL",
                        "status": "TRADING",
                        "baseAsset": "HOME",
                    }
                ]
            }
        raise AssertionError(f"unexpected url: {url}")

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        leg = await service._fetch_binance_like_current("https://fapi.binance.com", "binance", "HOMEUSDT")
    finally:
        await service.aclose()

    assert any("fapi/v1/fundingInfo" in url for url in requested_urls)
    assert leg.mid_price == pytest.approx((0.00910 + 0.009115) / 2)
    assert leg.funding_rate_pct == pytest.approx(-1.9844)
    assert leg.funding_next_time == datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
    assert leg.funding_interval_hours == pytest.approx(4)
    assert leg.funding_rate_upper_pct == pytest.approx(2)
    assert leg.funding_rate_lower_pct == pytest.approx(-2)
    assert leg.open_interest_contracts == pytest.approx(3_000_000)
    assert leg.open_interest_usdt == pytest.approx(3_000_000 * 0.009126)
    assert leg.long_account_pct == pytest.approx(54)
    assert leg.short_account_pct == pytest.approx(46)
    assert leg.long_short_ratio == pytest.approx(1.1739)
    assert leg.contract_size_multiplier == 1
    assert leg.upstream_timestamp == datetime(2026, 9, 22, 16, 0, 0, 123000, tzinfo=UTC)
    assert leg.data_source == "binance public premiumIndex + bookTicker + exchangeInfo"


@pytest.mark.asyncio
async def test_okx_current_uses_funding_interval_and_limits() -> None:
    funding_time = datetime(2026, 7, 17, 8, 0, tzinfo=UTC)
    next_funding_time = funding_time + timedelta(hours=4)
    service = PairSpreadQueryService()
    requested_urls: list[str] = []

    async def fake_get_json(url: str):
        requested_urls.append(url)
        if "market/ticker" in url:
            return {
                "data": [
                    {
                        "bidPx": "100.4",
                        "askPx": "100.6",
                        "last": "100.5",
                        "volCcy24h": "1234",
                    }
                ]
            }
        if "funding-rate" in url:
            return {
                "data": [
                    {
                        "fundingRate": "-0.010000",
                        "nextFundingRate": "-0.005000",
                        "fundingTime": str(int(funding_time.timestamp() * 1000)),
                        "nextFundingTime": str(int(next_funding_time.timestamp() * 1000)),
                        "minFundingRate": "-0.010000",
                        "maxFundingRate": "0.010000",
                    }
                ]
            }
        if "open-interest" in url:
            return {
                "data": [
                    {
                        "oi": "3159609.84",
                        "oiCcy": "31596.0984",
                        "oiUsd": "2058959752.24",
                    }
                ]
            }
        if "long-short-account-ratio" in url:
            return {
                "data": [
                    ["1784253600000", "1.2"],
                    ["1784253900000", "1.25"],
                ]
            }
        if "public/instruments" in url:
            return {
                "data": [
                    {
                        "instId": "O-USDT-SWAP",
                        "ctVal": "1",
                        "ctMult": "1",
                    }
                ]
            }
        raise AssertionError(f"unexpected url: {url}")

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        leg = await service._fetch_okx_current("OUSDT")
    finally:
        await service.aclose()

    assert any("market/ticker?instId=O-USDT-SWAP" in url for url in requested_urls)
    assert any("funding-rate?instId=O-USDT-SWAP" in url for url in requested_urls)
    assert leg.raw_symbol == "O-USDT-SWAP"
    assert leg.price == pytest.approx(100.5)
    assert leg.volume_24h_usdt == pytest.approx(1234 * 100.5)
    assert leg.funding_rate_pct == pytest.approx(-1.0)
    assert leg.funding_next_rate_pct == pytest.approx(-0.5)
    assert leg.funding_next_time == next_funding_time
    assert leg.funding_interval_hours == pytest.approx(4)
    assert leg.funding_rate_lower_pct == pytest.approx(-1.0)
    assert leg.funding_rate_upper_pct == pytest.approx(1.0)
    assert leg.open_interest_contracts == pytest.approx(31596.0984)
    assert leg.open_interest_usdt == pytest.approx(2058959752.24)
    assert leg.long_account_pct == pytest.approx(1.25 / 2.25 * 100)
    assert leg.short_account_pct == pytest.approx(1 / 2.25 * 100)
    assert leg.long_short_ratio == pytest.approx(1.25)
    assert leg.contract_size_multiplier == 1
    assert leg.data_source == "OKX public ticker + funding-rate + instruments"


@pytest.mark.asyncio
async def test_gate_current_uses_contract_interval_and_limit() -> None:
    next_funding_time = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
    service = PairSpreadQueryService()
    requested_urls: list[str] = []

    async def fake_get_json(url: str):
        requested_urls.append(url)
        if "futures/usdt/tickers" in url:
            return [
                {
                    "contract": "MIRA_USDT",
                    "mark_price": "0.04726",
                    "index_price": "0.04761",
                    "highest_bid": "0.04725",
                    "lowest_ask": "0.04727",
                    "last": "0.04726",
                    "funding_rate": "-0.003588",
                    "funding_rate_indicative": "-0.002500",
                }
            ]
        if "futures/usdt/contracts/MIRA_USDT" in url:
            return {
                "name": "MIRA_USDT",
                "funding_interval": 14400,
                "funding_next_apply": int(next_funding_time.timestamp()),
                "funding_rate_limit": "0.020000",
                "quanto_multiplier": "0.01",
            }
        if "contract_stats" in url:
            return {
                "open_interest": 665877432,
                "open_interest_usd": 4339589146.21,
                "lsr_account": 0.921960928,
                "long_users": 17603,
                "short_users": 19093,
            }
        raise AssertionError(f"unexpected url: {url}")

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        leg = await service._fetch_gate_current("MIRAUSDT")
    finally:
        await service.aclose()

    assert any("futures/usdt/contracts/MIRA_USDT" in url for url in requested_urls)
    assert leg.raw_symbol == "MIRA_USDT"
    assert leg.mid_price == pytest.approx((0.04725 + 0.04727) / 2)
    assert leg.funding_rate_pct == pytest.approx(-0.3588)
    assert leg.funding_next_rate_pct == pytest.approx(-0.25)
    assert leg.funding_next_time == next_funding_time
    assert leg.funding_interval_hours == pytest.approx(4)
    assert leg.funding_rate_upper_pct == pytest.approx(2)
    assert leg.funding_rate_lower_pct == pytest.approx(-2)
    assert leg.open_interest_contracts == pytest.approx(665877432)
    assert leg.open_interest_usdt == pytest.approx(4339589146.21)
    assert leg.long_account_count == pytest.approx(17603)
    assert leg.short_account_count == pytest.approx(19093)
    assert leg.long_account_pct == pytest.approx(17603 / (17603 + 19093) * 100)
    assert leg.short_account_pct == pytest.approx(19093 / (17603 + 19093) * 100)
    assert leg.long_short_ratio == pytest.approx(0.921960928)
    assert leg.contract_size_multiplier == pytest.approx(0.01)
    assert leg.data_source == "Gate public futures ticker + contract metadata"


@pytest.mark.asyncio
async def test_bitget_current_uses_ticker_holding_and_account_ratio() -> None:
    service = PairSpreadQueryService()
    requested_urls: list[str] = []

    async def fake_get_json(url: str):
        requested_urls.append(url)
        if "mix/market/ticker" in url:
            return {
                "data": [
                    {
                        "symbol": "BTCUSDT",
                        "lastPr": "65160.7",
                        "askPr": "65160.7",
                        "bidPr": "65160.6",
                        "quoteVolume": "1100170977.67",
                        "indexPrice": "65196.521",
                        "fundingRate": "0.000054",
                        "holdingAmount": "37730.0454",
                        "markPrice": "65161.8",
                    }
                ]
            }
        if "current-fund-rate" in url:
            return {
                "data": [
                    {
                        "fundingRate": "0.000054",
                        "fundingRateInterval": "4",
                        "maxFundingRate": "0.02",
                        "minFundingRate": "-0.015",
                        "nextUpdate": "1784256000000",
                    }
                ]
            }
        if "account-long-short" in url:
            return {
                "data": [
                    {
                        "longAccountRatio": "0.5705",
                        "shortAccountRatio": "0.4295",
                        "longShortAccountRatio": "1.3282",
                        "ts": "1786333500000",
                    },
                    {
                        "longAccountRatio": "0.5734",
                        "shortAccountRatio": "0.4266",
                        "longShortAccountRatio": "1.3441",
                        "ts": "1786341600000",
                    },
                ]
            }
        if "mix/market/contracts" in url:
            return {
                "data": [
                    {
                        "symbol": "BTCUSDT",
                        "sizeMultiplier": "0.01",
                    }
                ]
            }
        raise AssertionError(f"unexpected url: {url}")

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        leg = await service._fetch_bitget_current("BTCUSDT")
    finally:
        await service.aclose()

    assert any("mix/market/ticker" in url for url in requested_urls)
    assert any("account-long-short" in url for url in requested_urls)
    assert leg.raw_symbol == "BTCUSDT"
    assert leg.mid_price == pytest.approx((65160.6 + 65160.7) / 2)
    assert leg.volume_24h_usdt == pytest.approx(1100170977.67)
    assert leg.open_interest_contracts == pytest.approx(37730.0454)
    assert leg.open_interest_usdt == pytest.approx(37730.0454 * 65161.8)
    assert leg.long_account_pct == pytest.approx(57.34)
    assert leg.short_account_pct == pytest.approx(42.66)
    assert leg.long_short_ratio == pytest.approx(1.3441)
    assert leg.funding_interval_hours == pytest.approx(4.0)
    assert leg.funding_rate_upper_pct == pytest.approx(2.0)
    assert leg.funding_rate_lower_pct == pytest.approx(-1.5)
    assert leg.contract_size_multiplier == pytest.approx(0.01)
    assert leg.data_source == "Bitget public ticker + funding + contracts"


@pytest.mark.asyncio
async def test_bitget_current_falls_back_to_contracts_interval_and_ignores_zero_rate_caps() -> None:
    service = PairSpreadQueryService()

    async def fake_get_json(url: str):
        if "mix/market/ticker" in url:
            return {
                "data": [
                    {
                        "symbol": "INITUSDT",
                        "lastPr": "0.1812",
                        "askPr": "0.18123",
                        "bidPr": "0.18117",
                        "indexPrice": "0.1805",
                        "markPrice": "0.1812",
                        "fundingRate": "-0.004551",
                    }
                ]
            }
        if "current-fund-rate" in url:
            return {
                "data": [
                    {
                        "fundingRate": "-0.004551",
                        "fundingRateInterval": "0",
                        "maxFundingRate": "0",
                        "minFundingRate": "0",
                        "nextUpdate": "1784256000000",
                    }
                ]
            }
        if "account-long-short" in url:
            return {"data": []}
        if "mix/market/contracts" in url:
            return {
                "data": [
                    {
                        "symbol": "INITUSDT",
                        "fundInterval": "8",
                        "maxFundingRate": "0.02",
                        "minFundingRate": "0.02",
                        "sizeMultiplier": "1",
                    }
                ]
            }
        raise AssertionError(f"unexpected url: {url}")

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        leg = await service._fetch_bitget_current("INITUSDT")
    finally:
        await service.aclose()

    assert leg.funding_interval_hours == pytest.approx(8.0)
    assert leg.funding_rate_upper_pct == pytest.approx(2.0)
    assert leg.funding_rate_lower_pct == pytest.approx(-2.0)


@pytest.mark.asyncio
async def test_hyperliquid_current_sets_hourly_interval_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 7, 17, 10, 40, tzinfo=UTC)
    monkeypatch.setattr(pair_spread_query_module, "utc_now", lambda: now)

    class FakePairSpreadService(PairSpreadQueryService):
        async def _resolve_hyperliquid_coin(self, symbol: str):
            assert symbol == "BTCUSDT"
            return "BTC", ""

        async def _fetch_hyperliquid_meta_contexts(self, dex: str = ""):
            assert dex == ""
            return (
                {"universe": [{"name": "BTC"}]},
                [
                    {
                        "markPx": "101",
                        "oraclePx": "100",
                        "midPx": "100.5",
                        "openInterest": "12345.6",
                        "funding": "-0.002500",
                    }
                ],
            )

        async def _post_json(self, url: str, body: dict[str, Any]):
            assert url == "https://api.hyperliquid.xyz/info"
            assert body == {"type": "l2Book", "coin": "BTC"}
            return {
                "levels": [
                    [{"px": "100.4", "sz": "2"}],
                    [{"px": "100.6", "sz": "3"}],
                ],
                "time": int(now.timestamp() * 1000),
            }

    service = FakePairSpreadService()
    try:
        leg = await service._fetch_hyperliquid_current("BTCUSDT")
    finally:
        await service.aclose()

    assert leg.raw_symbol == "BTC"
    assert leg.price == pytest.approx(100.5)
    assert leg.price_field == PairSpreadPriceField.MID_PRICE
    assert leg.bid_price == pytest.approx(100.4)
    assert leg.ask_price == pytest.approx(100.6)
    assert leg.funding_rate_pct == pytest.approx(-0.25)
    assert leg.funding_next_time == datetime(2026, 7, 17, 11, 0, tzinfo=UTC)
    assert leg.funding_interval_hours == pytest.approx(1)
    assert leg.funding_rate_upper_pct == pytest.approx(4)
    assert leg.funding_rate_lower_pct == pytest.approx(-4)
    assert leg.open_interest_contracts == pytest.approx(12345.6)
    assert leg.open_interest_usdt == pytest.approx(12345.6 * 101)
    assert leg.contract_size_multiplier == 1
    assert leg.upstream_timestamp == now
    assert leg.is_estimated is False
    assert leg.estimated_fields == []


@pytest.mark.asyncio
async def test_hyperliquid_current_marks_missing_l2_book_as_estimated() -> None:
    class FakePairSpreadService(PairSpreadQueryService):
        async def _resolve_hyperliquid_coin(self, symbol: str, *, dex: str | None = None):
            assert dex == "io"
            return "io:ANTH", "io"

        async def _fetch_hyperliquid_meta_contexts(self, dex: str = ""):
            return (
                {"universe": [{"name": "io:ANTH"}]},
                [
                    {
                        "markPx": "2155",
                        "oraclePx": "2152.8",
                        "midPx": "2155.85",
                        "funding": "0.0000126639",
                    }
                ],
            )

        async def _post_json(self, url: str, body: dict[str, Any]):
            raise TimeoutError("l2Book timeout")

    service = FakePairSpreadService()
    try:
        leg = await service._fetch_hyperliquid_current("ANTHROPICUSDT", dex="io")
    finally:
        await service.aclose()

    assert leg.dex == "io"
    assert leg.raw_symbol == "io:ANTH"
    assert leg.price == pytest.approx(2155.85)
    assert leg.bid_price is None
    assert leg.ask_price is None
    assert leg.is_estimated is True
    assert leg.estimated_fields == ["bid", "ask"]
    assert leg.data_source == "Hyperliquid public metaAndAssetCtxs; l2Book unavailable"


def test_pair_spread_rejects_htx() -> None:
    with pytest.raises(ValidationError):
        PairSpreadLegQuery(exchange="htx", symbol="BTCUSDT")


def test_pair_spread_symbol_normalization() -> None:
    assert PairSpreadLegQuery(exchange="okx", symbol="btc-usdt-swap").symbol == "BTCUSDT"
    assert PairSpreadLegQuery(exchange="gate", symbol="eth").symbol == "ETHUSDT"
    assert PairSpreadLegQuery(exchange="binance", symbol="btc").market_type == MarketType.FUTURE
    assert PairSpreadLegQuery(exchange="binance", symbol="btc", market_type="spot").market_type == MarketType.SPOT
    assert (
        PairSpreadLegQuery(
            exchange="binance_alpha",
            symbol="ALPHA_331USDT",
            market_type=MarketType.SPOT,
        ).symbol
        == "ALPHA_331USDT"
    )
    assert (
        PairSpreadLegQuery(
            exchange="binance_alpha",
            symbol="331",
            market_type=MarketType.SPOT,
        ).symbol
        == "ALPHA_331USDT"
    )


def test_pair_spread_rejects_binance_alpha_future_leg() -> None:
    with pytest.raises(ValidationError):
        PairSpreadLegQuery(exchange="binance_alpha", symbol="ALPHA_331USDT")


@pytest.mark.asyncio
async def test_binance_alpha_spot_klines_unwrap_bapi_payload() -> None:
    start = datetime(2026, 7, 25, 10, 0, tzinfo=UTC)
    end = start + timedelta(minutes=1)
    requested_urls: list[str] = []
    service = PairSpreadQueryService()

    async def fake_get_json(url: str):
        requested_urls.append(url)
        query = parse_qs(urlparse(url).query)
        assert "alpha-trade/klines" in url
        assert query["symbol"] == ["ALPHA_331USDT"]
        assert query["interval"] == ["1m"]
        return {
            "success": True,
            "data": [
                [
                    str(int(start.timestamp() * 1000)),
                    "0.0026",
                    "0.0027",
                    "0.0025",
                    "0.00265",
                    "1000",
                    str(int((start + timedelta(minutes=1)).timestamp() * 1000) - 1),
                ]
            ],
        }

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        points = await service._fetch_binance_alpha_spot_klines("ALPHA_331USDT", start, end, 1)
    finally:
        await service.aclose()

    assert requested_urls
    assert points == [PairSpreadKlinePoint(bucket_at=start, close=0.00265, volume_usdt=2.65)]


@pytest.mark.asyncio
async def test_binance_alpha_spot_klines_stop_when_start_exceeds_latest_alpha_end() -> None:
    start = datetime(2026, 7, 25, 10, 0, tzinfo=UTC)
    end = start + timedelta(minutes=3)
    service = PairSpreadQueryService()
    requested_urls: list[str] = []

    async def fake_get_json(url: str):
        requested_urls.append(url)
        if len(requested_urls) == 1:
            return {
                "success": True,
                "data": [
                    [
                        str(int(start.timestamp() * 1000)),
                        "0.0026",
                        "0.0027",
                        "0.0025",
                        "0.00265",
                        "1000",
                        str(int((start + timedelta(minutes=1)).timestamp() * 1000) - 1),
                    ]
                ],
            }
        return {
            "success": False,
            "code": "-1023",
            "message": "Start time is greater than end time.",
            "messageDetail": None,
            "data": None,
        }

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        points = await service._fetch_binance_alpha_spot_klines("ALPHA_331USDT", start, end, 1)
    finally:
        await service.aclose()

    assert len(requested_urls) == 2
    assert points == [PairSpreadKlinePoint(bucket_at=start, close=0.00265, volume_usdt=2.65)]


@pytest.mark.asyncio
async def test_binance_alpha_spot_current_uses_alpha_ticker() -> None:
    service = PairSpreadQueryService()
    requested_urls: list[str] = []

    async def fake_get_json(url: str):
        requested_urls.append(url)
        assert "alpha-trade/ticker" in url
        assert parse_qs(urlparse(url).query)["symbol"] == ["ALPHA_331USDT"]
        return {
            "success": True,
            "data": {
                "symbol": "ALPHA_331USDT",
                "lastPrice": "0.00270610",
            },
        }

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        leg = await service._fetch_binance_alpha_spot_current("331")
    finally:
        await service.aclose()

    assert requested_urls
    assert leg.exchange == "binance_alpha"
    assert leg.symbol == "ALPHA_331USDT"
    assert leg.raw_symbol == "ALPHA_331USDT"
    assert leg.market_type == MarketType.SPOT
    assert leg.price == pytest.approx(0.00270610)
    assert leg.price_field == PairSpreadPriceField.LAST_PRICE
    assert leg.funding_rate_pct is None


@pytest.mark.asyncio
async def test_pair_spread_query_shortfall_warning_identifies_bottleneck_hl_dex_leg() -> None:
    now = datetime(2026, 12, 25, 11, 15, tzinfo=UTC)
    gate_start = now - timedelta(hours=72)
    hl_xyz_first = datetime(2026, 12, 24, 14, 30, tzinfo=UTC)

    class FakeShortfallService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            if exchange == "gate":
                return [kline_at(gate_start + timedelta(minutes=15), 100), kline_at(hl_xyz_first, 100), kline_at(now, 101)]
            return []

        async def _fetch_hyperliquid_klines(
            self, symbol: str, start, end, interval_minutes: int, *, dex: str | None = None
        ):
            assert dex == "xyz"
            return [kline_at(hl_xyz_first, 102), kline_at(now, 103)]

        async def _fetch_current_leg(self, exchange: str, symbol: str, market_type=MarketType.FUTURE):
            return current_leg(exchange, symbol, 101)

        async def _fetch_hyperliquid_current(self, symbol: str, *, dex: str | None = None):
            return current_leg("hyperliquid", symbol, 103).model_copy(update={"dex": dex})

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            return []

        async def _fetch_hyperliquid_funding(self, symbol: str, start, end, *, dex: str | None = None):
            return []

        async def _fetch_open_interest_history(self, *args, **kwargs):
            return {}

    service = FakeShortfallService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="gate", symbol="OPENAI"),
            PairSpreadLegQuery(exchange="hyperliquid", symbol="OPENAI", dex="xyz"),
            hours=72,
            interval_minutes=15,
            now=now,
        )
    finally:
        await service.aclose()

    assert result.first_seen_at == hl_xyz_first
    assert result.warnings
    assert "最早可对齐K线" in result.warnings[0]
    assert "右腿 hyperliquid(xyz) 最早 2026-12-24 22:30" in result.warnings[0]


@pytest.mark.asyncio
async def test_pair_spread_query_populates_funding_anchors_without_polluting_history() -> None:
    _REALTIME_PAIR_FUNDING_CACHE.clear()
    # 复现 2026-12-25 19:30 ~ 2026-12-26 07:25 CST（11:30 ~ 23:25 UTC）12h 窗口：
    # Gate 8h（锚点 08:00 UTC + 窗内 16:00 UTC），HL io:OAI 1h（锚点 11:00 UTC + 窗内 12:00..23:00 UTC）。
    now = datetime(2026, 12, 25, 23, 25, tzinfo=UTC)
    window_start = datetime(2026, 12, 25, 11, 30, tzinfo=UTC)
    seen_funding_starts: list[tuple[str, datetime]] = []

    class FakeAnchorService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            return [kline_at(window_start, 100), kline_at(now, 101)]

        async def _fetch_hyperliquid_klines(
            self, symbol: str, start, end, interval_minutes: int, *, dex: str | None = None
        ):
            return [kline_at(window_start, 102), kline_at(now, 103)]

        async def _fetch_current_leg(self, exchange: str, symbol: str, market_type=MarketType.FUTURE):
            return current_leg(exchange, symbol, 101)

        async def _fetch_hyperliquid_current(self, symbol: str, *, dex: str | None = None):
            return current_leg("hyperliquid", symbol, 103).model_copy(update={"dex": dex})

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            seen_funding_starts.append((exchange, start))
            return [
                # 超出 12h lookback，必须被丢弃
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=window_start - timedelta(hours=13),
                    funding_rate_pct=-0.01,
                ),
                # 距 window_start 11.5h，应被更新的 08:00 覆盖（每腿仅留最近 1 条）
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
                    funding_rate_pct=-0.02,
                ),
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=datetime(2026, 12, 25, 8, 0, tzinfo=UTC),
                    funding_rate_pct=-0.03,
                ),
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=datetime(2026, 12, 25, 16, 0, tzinfo=UTC),
                    funding_rate_pct=-0.04,
                ),
            ]

        async def _fetch_hyperliquid_funding(self, symbol: str, start, end, *, dex: str | None = None):
            seen_funding_starts.append((f"hyperliquid:{dex}", start))
            pts = [
                PairSpreadFundingPoint(
                    exchange="hyperliquid",
                    dex=dex,
                    symbol=symbol,
                    funding_time=datetime(2026, 12, 25, 10, 0, tzinfo=UTC),
                    funding_rate_pct=0.01,
                ),
                PairSpreadFundingPoint(
                    exchange="hyperliquid",
                    dex=dex,
                    symbol=symbol,
                    funding_time=datetime(2026, 12, 25, 11, 0, tzinfo=UTC),
                    funding_rate_pct=0.02,
                ),
            ]
            for hour in range(12, 24):
                pts.append(
                    PairSpreadFundingPoint(
                        exchange="hyperliquid",
                        dex=dex,
                        symbol=symbol,
                        funding_time=datetime(2026, 12, 25, hour, 0, tzinfo=UTC),
                        funding_rate_pct=0.03,
                    )
                )
            return pts

        async def _fetch_open_interest_history(self, *args, **kwargs):
            return {}

    service = FakeAnchorService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="gate", symbol="OPENAI"),
            PairSpreadLegQuery(exchange="hyperliquid", symbol="OAI", dex="io"),
            hours=12,
            interval_minutes=5,
            now=now,
        )
    finally:
        await service.aclose()
        _REALTIME_PAIR_FUNDING_CACHE.clear()

    first_window_start = now - timedelta(hours=12)
    assert len(seen_funding_starts) == 2
    assert all(start == first_window_start - timedelta(hours=12) for _, start in seen_funding_starts)
    # funding_history 严格仅含 13 条窗内真实结算（Gate 1 + HL 12），绝不掺入前置锚点
    assert len(result.funding_history) == 13
    assert all(window_start <= item.funding_time <= now for item in result.funding_history)
    # funding_anchors 每腿恰好保留距 window_start 最近且 <= 12h 的 1 条
    assert [(a.exchange, a.dex, a.funding_time, a.funding_rate_pct) for a in result.funding_anchors] == [
        ("gate", None, datetime(2026, 12, 25, 8, 0, tzinfo=UTC), -0.03),
        ("hyperliquid", "io", datetime(2026, 12, 25, 11, 0, tzinfo=UTC), 0.02),
    ]


@pytest.mark.asyncio
async def test_pair_spread_query_short_window_and_new_listing_funding_anchors() -> None:
    _REALTIME_PAIR_FUNDING_CACHE.clear()
    # 09:00 ~ 13:00 CST（01:00 ~ 05:00 UTC）未跨 8h 整点，左腿窗内 0 条、锚点 00:00 UTC；右腿新上线无锚点
    window_start = datetime(2026, 12, 26, 1, 0, tzinfo=UTC)
    now = datetime(2026, 12, 26, 5, 0, tzinfo=UTC)

    class FakeNonParallelService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            return [kline_at(window_start, 100), kline_at(now, 101)]

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            if exchange == "gate":
                assert start == window_start - timedelta(hours=12)
                return [
                    PairSpreadFundingPoint(
                        exchange="gate",
                        symbol=symbol,
                        funding_time=datetime(2026, 12, 26, 0, 0, tzinfo=UTC),
                        funding_rate_pct=0.05,
                    )
                ]
            return []

        async def _fetch_open_interest_history(self, *args, **kwargs):
            return {}

    service = FakeNonParallelService()
    try:
        # 显式强制走 non-parallel 分支，确保两条拉取路径均前移 12h 并正确隔离锚点
        service._can_parallelize_current_with_klines = lambda: False  # type: ignore[method-assign]
        service._fetch_current_with_warning = AsyncMock(return_value=None)  # type: ignore[method-assign]
        result = await service.query(
            PairSpreadLegQuery(exchange="gate", symbol="OPENAI"),
            PairSpreadLegQuery(exchange="bybit", symbol="OPENAI"),
            hours=4,
            interval_minutes=5,
            now=now,
        )
    finally:
        await service.aclose()
        _REALTIME_PAIR_FUNDING_CACHE.clear()

    assert result.funding_history == []
    assert len(result.funding_anchors) == 1
    assert result.funding_anchors[0].exchange == "gate"
    assert result.funding_anchors[0].funding_time == datetime(2026, 12, 26, 0, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_pair_spread_query_new_listing_has_empty_funding_anchors() -> None:
    now = datetime(2026, 12, 25, 11, 0, tzinfo=UTC)
    window_start = datetime(2026, 12, 25, 7, 0, tzinfo=UTC)

    class FakeNewListingService(PairSpreadQueryService):
        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            return [kline_at(window_start, 100), kline_at(now, 101)]

        async def _fetch_current_leg(self, exchange: str, symbol: str):
            return current_leg(exchange, symbol, 101)

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            return [
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=datetime(2026, 12, 25, 9, 0, tzinfo=UTC),
                    funding_rate_pct=0.01,
                )
            ]

        async def _fetch_open_interest_history(self, *args, **kwargs):
            return {}

    service = FakeNewListingService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="gate", symbol="NEWCOIN"),
            PairSpreadLegQuery(exchange="okx", symbol="NEWCOIN"),
            hours=4,
            interval_minutes=5,
            now=now,
        )
    finally:
        await service.aclose()

    assert result.funding_anchors == []
    assert len(result.funding_history) == 2


@pytest.mark.asyncio
async def test_pair_spread_query_shortfall_warning_uses_resolved_hl_dex_when_input_dex_is_none() -> None:
    now = datetime(2026, 12, 25, 11, 15, tzinfo=UTC)
    gate_start = now - timedelta(hours=72)
    hl_xyz_first = datetime(2026, 12, 24, 14, 30, tzinfo=UTC)

    class FakeAutoDexService(PairSpreadQueryService):
        async def _resolve_hyperliquid_coin(self, symbol: str, dex: str | None = None):
            return ("xyz:OPENAI", "xyz")

        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            if exchange == "gate":
                return [kline_at(gate_start + timedelta(minutes=15), 100), kline_at(hl_xyz_first, 100), kline_at(now, 101)]
            return [kline_at(hl_xyz_first, 102), kline_at(now, 103)]

        async def _fetch_current_leg(self, exchange: str, symbol: str, market_type=MarketType.FUTURE):
            return current_leg(exchange, symbol, 101 if exchange == "gate" else 103)

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            return []

        async def _fetch_open_interest_history(self, *args, **kwargs):
            return {}

    service = FakeAutoDexService()
    try:
        result = await service.query(
            PairSpreadLegQuery(exchange="gate", symbol="OPENAI"),
            PairSpreadLegQuery(exchange="hyperliquid", symbol="OPENAI"),
            hours=72,
            interval_minutes=15,
            now=now,
        )
    finally:
        await service.aclose()

    assert result.leg2.dex == "xyz"
    assert "右腿 hyperliquid(xyz) 最早 2026-12-24 22:30" in result.warnings[0]

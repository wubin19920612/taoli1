from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

import app.services.premium_index_query as premium_index_query
from app.models.pair_spread import PairSpreadCurrentLeg, PairSpreadPriceField
from app.models.premium_index import PremiumIndexCurrentSnapshot, PremiumIndexMarketQuery, PremiumIndexPoint
from app.services.premium_index_query import (
    PremiumIndexQueryService,
    _filter_interval_points,
    build_premium_points_from_mark_index,
)


def test_build_premium_points_from_mark_index_aligns_by_time() -> None:
    first = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)
    points = build_premium_points_from_mark_index(
        [(first, 101), (first + timedelta(minutes=1), 102)],
        [(first, 100), (first + timedelta(minutes=2), 103)],
    )

    assert len(points) == 1
    assert points[0].bucket_at == first
    assert points[0].premium_pct == pytest.approx(1.0)
    assert points[0].mark_price == 101
    assert points[0].index_price == 100


def test_premium_index_hyperliquid_symbol_extracts_dex() -> None:
    market = PremiumIndexMarketQuery(exchange="hyperliquid", symbol="io:OAI")
    assert market.symbol == "OAIUSDT"
    assert market.dex == "io"

    with pytest.raises(ValidationError):
        PremiumIndexMarketQuery(exchange="binance", symbol="OAI", dex="io")


def test_filter_interval_points_buckets_hourly_and_daily_data() -> None:
    points = [
        PremiumIndexPoint(
            bucket_at=datetime(2026, 7, 11, 1, 15, tzinfo=UTC),
            premium_pct=0.1,
            source="test",
        ),
        PremiumIndexPoint(
            bucket_at=datetime(2026, 7, 11, 3, 45, tzinfo=UTC),
            premium_pct=0.2,
            source="test",
        ),
        PremiumIndexPoint(
            bucket_at=datetime(2026, 7, 12, 0, 20, tzinfo=UTC),
            premium_pct=0.3,
            source="test",
        ),
    ]

    hourly = _filter_interval_points(points, 240)
    daily = _filter_interval_points(points, 1440)

    assert [point.bucket_at for point in hourly] == [
        datetime(2026, 7, 11, 0, 0, tzinfo=UTC),
        datetime(2026, 7, 12, 0, 0, tzinfo=UTC),
    ]
    assert [point.premium_pct for point in hourly] == [0.2, 0.3]
    assert [point.bucket_at for point in daily] == [
        datetime(2026, 7, 11, 0, 0, tzinfo=UTC),
        datetime(2026, 7, 12, 0, 0, tzinfo=UTC),
    ]


@pytest.mark.asyncio
async def test_hyperliquid_premium_query_returns_real_hourly_anchors_without_candle_interpolation() -> None:
    now = datetime(2026, 7, 11, 12, 37, 25, tzinfo=UTC)
    t09 = datetime(2026, 7, 11, 9, 0, tzinfo=UTC)
    t10 = datetime(2026, 7, 11, 10, 0, tzinfo=UTC)
    t11 = datetime(2026, 7, 11, 11, 0, tzinfo=UTC)
    t12 = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)
    post_types: list[str] = []
    current_calls = 0

    class FakeHyperliquidPremiumService(PremiumIndexQueryService):
        async def _resolve_hyperliquid_coin(self, symbol: str, *, dex: str | None = None):
            assert symbol == "INITUSDT"
            return "INIT", ""

        async def _post_json(self, url: str, payload: dict):
            post_types.append(str(payload.get("type")))
            assert payload["type"] == "fundingHistory"
            return [
                {"time": int(t09.timestamp() * 1000), "premium": "-0.0020"},
                {"time": int(t10.timestamp() * 1000), "premium": "-0.0035"},
                {"time": int(t11.timestamp() * 1000), "premium": "-0.0040"},
                {"time": int(t12.timestamp() * 1000), "premium": "-0.0050"},
            ]

        async def _fetch_hyperliquid_klines(self, *args, **kwargs):
            raise AssertionError("Hyperliquid premium query must not fetch candles to linearly interpolate oracle")

        async def current(self, market):
            nonlocal current_calls
            current_calls += 1
            return PremiumIndexCurrentSnapshot(
                observed_at=now,
                exchange="hyperliquid",
                symbol="INITUSDT",
                raw_symbol="INIT",
                mark_price=0.1837,
                index_price=0.1959,
                premium_pct=-6.2277,
                source="mark_index",
            )

    service = FakeHyperliquidPremiumService()
    try:
        result = await service.query(
            PremiumIndexMarketQuery(exchange="hyperliquid", symbol="INITUSDT"),
            hours=4,
            interval_minutes=5,
            now=now,
        )
    finally:
        await service.aclose()

    assert post_types == ["fundingHistory"]
    assert current_calls == 1
    assert len(result.points) == 5
    # 历史整点锚点绝不伪造 index_price，仅实时末点携带真实 oracle index_price
    for pt in result.points[:-1]:
        assert pt.source == "hyperliquid_funding_premium"
        assert pt.index_price is None
        assert pt.mark_price is None
    assert result.points[-1].bucket_at == datetime(2026, 7, 11, 12, 37, tzinfo=UTC)
    assert result.points[-1].source == "hyperliquid_current_anchor"
    assert result.points[-1].index_price == pytest.approx(0.1959)
    assert any("整点资金费溢价锚点" in w for w in result.warnings)
    # 09:00 对 08:37 起点按 60m 步长验收，不应误报“最早可用数据”残缺告警
    assert not any("最早可用数据" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_hyperliquid_premium_query_buckets_current_anchor_for_hourly_interval() -> None:
    now = datetime(2026, 7, 11, 12, 37, 25, tzinfo=UTC)
    t11 = datetime(2026, 7, 11, 11, 0, tzinfo=UTC)
    t12 = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)

    class FakeHyperliquidHourlyService(PremiumIndexQueryService):
        async def _resolve_hyperliquid_coin(self, symbol: str, *, dex: str | None = None):
            return "INIT", ""

        async def _post_json(self, url: str, payload: dict):
            return [
                {"time": int(t11.timestamp() * 1000), "premium": "-0.0040"},
                {"time": int(t12.timestamp() * 1000), "premium": "-0.0050"},
            ]

        async def current(self, market):
            return PremiumIndexCurrentSnapshot(
                observed_at=now,
                exchange="hyperliquid",
                symbol="INITUSDT",
                raw_symbol="INIT",
                mark_price=0.1837,
                index_price=0.1959,
                premium_pct=-6.2277,
                source="mark_index",
            )

    service = FakeHyperliquidHourlyService()
    try:
        result = await service.query(
            PremiumIndexMarketQuery(exchange="hyperliquid", symbol="INITUSDT"),
            hours=2,
            interval_minutes=60,
            now=now,
        )
    finally:
        await service.aclose()

    assert [pt.bucket_at for pt in result.points] == [t11, t12]
    assert result.points[0].source == "hyperliquid_funding_premium"
    assert result.points[1].source == "hyperliquid_current_anchor"
    assert result.points[1].index_price == pytest.approx(0.1959)
    assert not any("整点资金费溢价锚点" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_bybit_current_uses_official_premium_index_over_mark_deviation() -> None:
    now = datetime(2026, 7, 17, 10, 40, tzinfo=UTC)

    class FakePremiumIndexService(PremiumIndexQueryService):
        async def _fetch_bybit_current(self, symbol):
            assert symbol == "HOMEUSDT"
            return PairSpreadCurrentLeg(
                exchange="bybit",
                symbol="HOMEUSDT",
                raw_symbol="HOMEUSDT",
                price=0.009126,
                price_field=PairSpreadPriceField.MARK_PRICE,
                mark_price=0.009126,
                index_price=0.009291,
                mid_price=0.0091075,
                last_price=0.00912,
                funding_rate_pct=-1.9844,
                funding_next_time=now + timedelta(hours=2),
                funding_interval_hours=4,
                funding_rate_upper_pct=2,
                funding_rate_lower_pct=-2,
                timestamp=now,
            )

        async def _fetch_bybit_premium(self, symbol, start, end, interval_minutes):
            assert symbol == "HOMEUSDT"
            assert interval_minutes == 1
            return [
                PremiumIndexPoint(
                    bucket_at=now - timedelta(minutes=1),
                    premium_pct=-1.2345,
                    source="bybit_premium_index",
                )
            ]

    service = FakePremiumIndexService()
    try:
        current = await service.current(PremiumIndexMarketQuery(exchange="bybit", symbol="HOMEUSDT"))
    finally:
        await service.aclose()

    mark_deviation = (0.009126 - 0.009291) / 0.009291 * 100
    assert current.source == "bybit_premium_index"
    assert current.premium_pct == pytest.approx(-1.2345)
    assert current.premium_pct != pytest.approx(mark_deviation)
    assert current.mid_premium_pct == pytest.approx((0.0091075 - 0.009291) / 0.009291 * 100)
    assert current.funding_interval_hours == pytest.approx(4)
    assert current.funding_rate_upper_pct == pytest.approx(2)
    assert current.funding_rate_lower_pct == pytest.approx(-2)


@pytest.mark.parametrize("exchange", ["binance", "aster", "gate"])
@pytest.mark.asyncio
async def test_current_uses_official_premium_history_when_exchange_supports_it(exchange: str) -> None:
    now = datetime(2026, 7, 17, 10, 40, tzinfo=UTC)

    class FakePremiumIndexService(PremiumIndexQueryService):
        async def _fetch_current_leg(self, requested_exchange, symbol):
            assert requested_exchange == exchange
            assert symbol == "BTCUSDT"
            return PairSpreadCurrentLeg(
                exchange=requested_exchange,
                symbol="BTCUSDT",
                raw_symbol="BTCUSDT",
                price=101,
                price_field=PairSpreadPriceField.MARK_PRICE,
                mark_price=101,
                index_price=100,
                mid_price=100.5,
                last_price=101.2,
                funding_rate_pct=0.01,
                timestamp=now,
            )

        async def _fetch_history(self, requested_exchange, symbol, start, end, interval_minutes):
            assert requested_exchange == exchange
            assert symbol == "BTCUSDT"
            assert interval_minutes == 1
            return [
                PremiumIndexPoint(
                    bucket_at=now - timedelta(minutes=1),
                    premium_pct=0.1234,
                    source=f"{exchange}_premium_index",
                )
            ]

    service = FakePremiumIndexService()
    try:
        current = await service.current(PremiumIndexMarketQuery(exchange=exchange, symbol="BTCUSDT"))
    finally:
        await service.aclose()

    assert current.source == f"{exchange}_premium_index"
    assert current.premium_pct == pytest.approx(0.1234)
    assert current.premium_pct != pytest.approx(1.0)
    assert current.mid_premium_pct == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_okx_official_premium_history_keeps_latest_sample_per_minute() -> None:
    first = datetime(2026, 7, 17, 10, 40, tzinfo=UTC)
    rows = [
        {"ts": str(int((first + timedelta(seconds=5)).timestamp() * 1000)), "premium": "0.001"},
        {"ts": str(int((first + timedelta(seconds=45)).timestamp() * 1000)), "premium": "0.002"},
        {"ts": str(int((first + timedelta(minutes=1, seconds=10)).timestamp() * 1000)), "premium": "-0.0015"},
        {"ts": str(int((first - timedelta(seconds=1)).timestamp() * 1000)), "premium": "0.009"},
    ]

    service = PremiumIndexQueryService()

    async def fake_get_json(url: str):
        assert "premium-history" in url
        return {"data": rows}

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        points = await service._fetch_okx_official_premium_history(
            "BTCUSDT",
            first,
            first + timedelta(minutes=2),
        )
    finally:
        await service.aclose()

    assert [(point.bucket_at, point.premium_pct, point.source) for point in points] == [
        (first, pytest.approx(0.2), "okx_premium_index"),
        (first + timedelta(minutes=1), pytest.approx(-0.15), "okx_premium_index"),
    ]


@pytest.mark.asyncio
async def test_okx_current_premium_uses_imminent_funding_time_for_current_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_at = datetime(2026, 8, 19, 7, 47, tzinfo=UTC)
    funding_time = datetime(2026, 8, 19, 8, 0, tzinfo=UTC)
    next_funding_time = datetime(2026, 8, 19, 16, 0, tzinfo=UTC)
    requested_urls: list[str] = []
    service = PremiumIndexQueryService()
    monkeypatch.setattr(premium_index_query, "utc_now", lambda: observed_at)

    async def fake_get_json(url: str):
        requested_urls.append(url)
        if "mark-price" in url:
            return {"data": [{"markPx": "101"}]}
        if "index-tickers" in url:
            return {"data": [{"idxPx": "100"}]}
        if "market/ticker" in url:
            return {"data": [{"bidPx": "100.4", "askPx": "100.6", "last": "100.5"}]}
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
        if "premium-history" in url:
            return {"data": []}
        raise AssertionError(f"unexpected url: {url}")

    service._get_json = fake_get_json  # type: ignore[method-assign]
    try:
        current = await service._fetch_okx_current_premium("OUSDT")
    finally:
        await service.aclose()

    assert any("funding-rate?instId=O-USDT-SWAP" in url for url in requested_urls)
    assert current.raw_symbol == "O-USDT-SWAP"
    assert current.premium_pct == pytest.approx(1.0)
    assert current.funding_rate_pct == pytest.approx(-1.0)
    assert current.funding_next_rate_pct == pytest.approx(-0.5)
    assert current.funding_next_time == funding_time
    assert current.funding_interval_hours == pytest.approx(8)
    assert current.funding_rate_lower_pct == pytest.approx(-1.0)
    assert current.funding_rate_upper_pct == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_premium_index_query_builds_stats_and_current() -> None:
    now = datetime(2026, 7, 11, 12, 3, 40, tzinfo=UTC)
    first = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)

    class FakePremiumIndexService(PremiumIndexQueryService):
        async def _fetch_history(self, exchange, symbol, start, end, interval_minutes):
            assert exchange == "binance"
            assert symbol == "BTCUSDT"
            assert interval_minutes == 1
            return [
                PremiumIndexPoint(bucket_at=first, premium_pct=0.1, source="test"),
                PremiumIndexPoint(bucket_at=first + timedelta(minutes=1), premium_pct=0.2, source="test"),
            ]

        async def current(self, market):
            return PremiumIndexCurrentSnapshot(
                observed_at=now,
                exchange=market.exchange,
                symbol=market.symbol,
                raw_symbol=market.symbol,
                mark_price=101,
                index_price=100,
                premium_pct=1.0,
                source="mark_index",
            )

    service = FakePremiumIndexService()
    try:
        result = await service.query(
            PremiumIndexMarketQuery(exchange="binance", symbol="btc"),
            hours=6,
            interval_minutes=1,
            now=now,
        )
    finally:
        await service.aclose()

    assert result.symbol == "BTCUSDT"
    assert result.point_count == 2
    assert result.premium_pct.min == pytest.approx(0.1)
    assert result.premium_pct.max == pytest.approx(0.2)
    assert result.current is not None
    assert result.current.premium_pct == pytest.approx(1.0)

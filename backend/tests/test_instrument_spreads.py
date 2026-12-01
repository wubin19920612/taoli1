from datetime import UTC, datetime, timedelta

import pytest

from app.models.market import MarketSnapshot, MarketType
from app.services.instrument_spreads import build_instrument_spreads


def market(
    exchange: str,
    market_type: MarketType,
    *,
    bid: float,
    ask: float,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="BTCUSDT",
        base="BTC",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        timestamp=datetime(2026, 9, 13, tzinfo=UTC),
        raw_symbol="BTCUSDT",
    )


def test_build_instrument_spreads_keeps_best_executable_direction_and_sorts() -> None:
    now = datetime(2026, 9, 13, tzinfo=UTC)
    comparisons = build_instrument_spreads(
        [
            market("binance", MarketType.SPOT, bid=99, ask=100),
            market("binance", MarketType.FUTURE, bid=101, ask=102),
            market("okx", MarketType.FUTURE, bid=98, ask=99),
        ],
        now=now,
    )

    assert len(comparisons) == 3
    assert [item.id for item in comparisons] == [
        "okx:future::BTCUSDT:1->binance:future::BTCUSDT:1",
        "binance:spot::BTCUSDT:1->binance:future::BTCUSDT:1",
        "okx:future::BTCUSDT:1->binance:spot::BTCUSDT:1",
    ]
    assert comparisons[0].executable_spread_pct == pytest.approx(2.0)
    assert comparisons[0].buy_bid == 98
    assert comparisons[0].buy_ask == 99
    assert comparisons[0].sell_bid == 101
    assert comparisons[0].sell_ask == 102
    assert comparisons[0].close_spread_pct == pytest.approx(4.0)
    assert comparisons[0].price_difference == 2
    assert comparisons[0].opportunity_type == "FF"
    assert comparisons[0].astro_supported is True
    assert comparisons[1].executable_spread_pct == pytest.approx(200 / 201)
    assert comparisons[1].close_spread_pct == pytest.approx(600 / 201)
    assert comparisons[1].opportunity_type == "SF"
    assert comparisons[1].astro_supported is True
    assert comparisons[2].executable_spread_pct == 0
    assert comparisons[2].opportunity_type is None
    assert comparisons[2].astro_supported is False


def test_build_instrument_spreads_lists_spot_pair_but_marks_astro_unsupported() -> None:
    now = datetime(2026, 9, 13, tzinfo=UTC)
    [comparison] = build_instrument_spreads(
        [
            market("binance", MarketType.SPOT, bid=99, ask=100),
            market("gate", MarketType.SPOT, bid=102, ask=103),
        ],
        now=now,
    )

    assert comparison.id == "binance:spot::BTCUSDT:1->gate:spot::BTCUSDT:1"
    assert comparison.opportunity_type == "SS"
    assert comparison.astro_supported is False
    assert comparison.astro_blocker == "Astro 暂不支持现货对现货卡片"


def test_build_instrument_spreads_excludes_stale_market_snapshots() -> None:
    now = datetime(2026, 9, 13, 1, tzinfo=UTC)
    fresh = market("binance", MarketType.FUTURE, bid=101, ask=102).model_copy(
        update={"timestamp": now - timedelta(seconds=30)}
    )
    stale = market("okx", MarketType.FUTURE, bid=98, ask=99).model_copy(
        update={"timestamp": now - timedelta(seconds=31)}
    )

    comparisons = build_instrument_spreads(
        [fresh, stale],
        stale_after_seconds=30,
        now=now,
    )

    assert comparisons == []


def test_build_instrument_spreads_uses_upstream_timestamp_for_freshness() -> None:
    now = datetime(2026, 9, 13, 1, tzinfo=UTC)
    delayed = market("lighter", MarketType.FUTURE, bid=101, ask=102).model_copy(
        update={"timestamp": now, "upstream_timestamp": now - timedelta(seconds=31)}
    )
    fresh = market("binance", MarketType.FUTURE, bid=98, ask=99).model_copy(
        update={"timestamp": now}
    )

    assert build_instrument_spreads(
        [delayed, fresh],
        stale_after_seconds=30,
        now=now,
    ) == []


def test_lighter_spread_is_visible_with_gc_route() -> None:
    now = datetime(2026, 9, 13, tzinfo=UTC)
    [comparison] = build_instrument_spreads(
        [
            market("lighter", MarketType.FUTURE, bid=99, ask=100),
            market("binance", MarketType.FUTURE, bid=102, ask=103),
        ],
        now=now,
    )

    assert comparison.executable_spread_pct > 0
    assert comparison.astro_supported is True
    assert comparison.astro_blocker is None


def test_build_instrument_spreads_deduplicates_two_leg_validation_reasons() -> None:
    now = datetime(2026, 9, 13, tzinfo=UTC)
    gate = market("gate", MarketType.FUTURE, bid=99, ask=100).model_copy(
        update={"identity_checked": True, "quote_kind": "reference"}
    )
    bybit = market("bybit", MarketType.FUTURE, bid=102, ask=103).model_copy(
        update={"identity_checked": True}
    )

    [comparison] = build_instrument_spreads([gate, bybit], now=now)

    assert comparison.astro_supported is False
    assert comparison.reference_only is True
    assert len(comparison.validation_reasons) == len(set(comparison.validation_reasons))
    assert comparison.astro_blocker == "；".join(comparison.validation_reasons)

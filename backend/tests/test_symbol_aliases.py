from datetime import UTC, datetime

import pytest

from app.models.market import MarketSnapshot, MarketType
from app.models.pair_spread import (
    PairSpreadCurrentLeg,
    PairSpreadCurrentSnapshot,
    PairSpreadLegQuery,
    PairSpreadPoint,
    PairSpreadPriceField,
    PairSpreadQueryResult,
    PairSpreadValueStats,
)
from app.models.settings import RiskSettings, SymbolAlias
from app.services.spread_engine import build_opportunities
from app.services.symbol_aliases import (
    apply_pair_spread_symbol_aliases,
    apply_symbol_aliases,
    resolve_symbol_alias,
)


def snapshot(
    exchange: str,
    symbol: str,
    market_type: MarketType = MarketType.SPOT,
    raw_symbol: str | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=99,
        ask=100,
        volume_24h_usdt=10_000_000,
        timestamp=datetime(2026, 6, 3, tzinfo=UTC),
        raw_symbol=raw_symbol or symbol,
    )


def test_default_symbol_alias_maps_gate_edgex_to_edge() -> None:
    settings = RiskSettings(ticker_collision_symbols=[])

    gate = snapshot("gate", "EDGEXUSDT", raw_symbol="EDGEX_USDT")
    binance = snapshot("binance", "EDGEXUSDT")
    aliased = apply_symbol_aliases([gate, binance], settings.symbol_aliases)

    assert aliased[0].symbol == "EDGEUSDT"
    assert aliased[0].base == "EDGE"
    assert aliased[0].raw_symbol == "EDGEX_USDT"
    assert aliased[0].symbol_alias_original_symbol == "EDGEXUSDT"
    assert aliased[0].symbol_alias_price_multiplier == 1
    assert aliased[1].symbol == "EDGEXUSDT"


def test_symbol_alias_normalizes_case_and_optional_market_type() -> None:
    alias = SymbolAlias(
        exchange="Gate",
        symbol="edgex",
        canonical_symbol="edge",
        market_type=MarketType.FUTURE,
    )
    spot = snapshot("gate", "EDGEXUSDT", MarketType.SPOT, "EDGEX_USDT")
    future = snapshot("gate", "EDGEXUSDT", MarketType.FUTURE, "EDGEX_USDT")

    aliased = apply_symbol_aliases([spot, future], [alias])

    assert aliased[0].symbol == "EDGEXUSDT"
    assert aliased[1].symbol == "EDGEUSDT"


def test_symbol_alias_price_multiplier_scales_prices_but_not_usdt_volume() -> None:
    nex = snapshot("bitget", "NEXUSDT", MarketType.SPOT, "NEXUSDT").model_copy(
        update={
            "bid": 0.0101,
            "ask": 0.0102,
            "bid_size": 20_000,
            "ask_size": 30_000,
            "mark_price": None,
            "index_price": 0.01015,
            "volume_24h_usdt": 123_456,
        }
    )
    aliased = apply_symbol_aliases(
        [nex],
        [
            SymbolAlias(
                exchange="bitget",
                symbol="NEX",
                canonical_symbol="10000NEX",
                market_type=MarketType.SPOT,
                price_multiplier=10_000,
            )
        ],
    )

    assert aliased[0].symbol == "10000NEXUSDT"
    assert aliased[0].base == "10000NEX"
    assert aliased[0].bid == pytest.approx(101)
    assert aliased[0].ask == pytest.approx(102)
    assert aliased[0].bid_size == pytest.approx(2)
    assert aliased[0].ask_size == pytest.approx(3)
    assert aliased[0].index_price == pytest.approx(101.5)
    assert aliased[0].volume_24h_usdt == pytest.approx(123_456)
    assert aliased[0].symbol_alias_original_symbol == "NEXUSDT"
    assert aliased[0].symbol_alias_price_multiplier == pytest.approx(10_000)


def test_pair_spread_alias_multiplier_recalculates_executable_spreads() -> None:
    observed_at = datetime(2026, 9, 12, tzinfo=UTC)
    leg1_query = PairSpreadLegQuery(
        exchange="bitget",
        symbol="NEXUSDT",
        market_type=MarketType.SPOT,
    )
    leg2_query = PairSpreadLegQuery(exchange="gate", symbol="10000NEXUSDT")
    leg1 = PairSpreadCurrentLeg(
        exchange="bitget",
        symbol="NEXUSDT",
        market_type=MarketType.SPOT,
        raw_symbol="NEXUSDT",
        price=0.0104,
        price_field=PairSpreadPriceField.MID_PRICE,
        bid_price=0.0103,
        ask_price=0.0105,
        mark_price=0.0102,
        mid_price=0.0104,
        timestamp=observed_at,
    )
    leg2 = PairSpreadCurrentLeg(
        exchange="gate",
        symbol="10000NEXUSDT",
        raw_symbol="10000NEX_USDT",
        price=100,
        price_field=PairSpreadPriceField.MID_PRICE,
        bid_price=99,
        ask_price=101,
        mark_price=98,
        mid_price=100,
        timestamp=observed_at,
    )
    result = PairSpreadQueryResult(
        leg1=leg1_query,
        leg2=leg2_query,
        hours=1,
        observed_at=observed_at,
        point_count=1,
        first_seen_at=observed_at,
        last_seen_at=observed_at,
        spread_abs=PairSpreadValueStats(current=99.9896),
        spread_pct=PairSpreadValueStats(current=199.9584),
        current=PairSpreadCurrentSnapshot(
            observed_at=observed_at,
            leg1=leg1,
            leg2=leg2,
            spread_abs=99.9896,
            spread_pct=199.9584,
        ),
        points=[
            PairSpreadPoint(
                bucket_at=observed_at,
                leg1_close=0.0104,
                leg2_close=100,
                spread_abs=99.9896,
                spread_pct=199.9584,
            )
        ],
    )
    aliases = [
        SymbolAlias(
            exchange="bitget",
            symbol="NEX",
            canonical_symbol="10000NEX",
            market_type=MarketType.SPOT,
            price_multiplier=10_000,
        )
    ]

    aliased = apply_pair_spread_symbol_aliases(
        result,
        leg1_alias=resolve_symbol_alias(
            aliases,
            exchange="bitget",
            symbol="10000NEX",
            market_type=MarketType.SPOT,
        ),
        leg2_alias=resolve_symbol_alias(
            aliases,
            exchange="gate",
            symbol="10000NEX",
            market_type=MarketType.FUTURE,
        ),
    )

    assert aliased.current is not None
    assert aliased.current.leg1.bid_price == pytest.approx(103)
    assert aliased.current.leg1.ask_price == pytest.approx(105)
    assert aliased.current.leg1.mark_price == pytest.approx(102)
    assert aliased.current.open_spread_abs == pytest.approx(-6)
    assert aliased.current.open_spread_pct == pytest.approx(-6 / 102 * 100)
    assert aliased.current.close_spread_abs == pytest.approx(-2)
    assert aliased.current.close_spread_pct == pytest.approx(-2 / 102 * 100)
    assert aliased.current.mark_spread_abs == pytest.approx(-4)
    assert aliased.current.mark_spread_pct == pytest.approx(-4 / 100 * 100)


def test_symbol_alias_resolver_accepts_canonical_or_raw_symbol() -> None:
    aliases = [
        SymbolAlias(
            exchange="gate",
            symbol="NEX",
            canonical_symbol="10000NEX",
            market_type=MarketType.FUTURE,
            price_multiplier=10_000,
        )
    ]

    from_canonical = resolve_symbol_alias(
        aliases,
        exchange="gate",
        symbol="10000NEX",
        market_type=MarketType.FUTURE,
    )
    from_raw = resolve_symbol_alias(
        aliases,
        exchange="gate",
        symbol="NEX",
        market_type=MarketType.FUTURE,
    )

    assert from_canonical.raw_symbol == "NEXUSDT"
    assert from_canonical.canonical_symbol == "10000NEXUSDT"
    assert from_canonical.price_multiplier == pytest.approx(10_000)
    assert from_raw.requested_symbol == "NEXUSDT"
    assert from_raw.raw_symbol == from_canonical.raw_symbol
    assert from_raw.canonical_symbol == from_canonical.canonical_symbol
    assert from_raw.price_multiplier == from_canonical.price_multiplier


def test_known_hyperliquid_anth_alias_resolves_canonical_symbol_and_dex() -> None:
    resolved = resolve_symbol_alias(
        [],
        exchange="hyperliquid",
        symbol="ANTHROPIC",
        market_type=MarketType.FUTURE,
    )

    assert resolved.raw_symbol == "ANTHUSDT"
    assert resolved.canonical_symbol == "ANTHROPICUSDT"
    assert resolved.dex == "io"

    market = snapshot(
        "hyperliquid",
        "ANTHUSDT",
        MarketType.FUTURE,
        raw_symbol="io:ANTH",
    )
    [aliased] = apply_symbol_aliases([market], [])

    assert aliased.symbol == "ANTHROPICUSDT"
    assert aliased.raw_symbol == "io:ANTH"
    assert aliased.symbol_alias_original_symbol == "ANTHUSDT"


@pytest.mark.parametrize(("ticker", "canonical"), [("SKHX", "SKHYNIX"), ("SMSN", "SAMSUNG")])
def test_xyz_korean_stock_aliases(ticker, canonical):
    raw = f"xyz:{ticker}"
    market = snapshot("hyperliquid", ticker + "USDT", MarketType.FUTURE, raw)
    [aliased] = apply_symbol_aliases([market], [])
    assert (aliased.symbol, aliased.base, aliased.raw_symbol) == (canonical + "USDT", canonical, raw)
    assert aliased.symbol_alias_original_symbol == market.symbol
    assert (aliased.bid, aliased.ask, aliased.symbol_alias_price_multiplier) == (market.bid, market.ask, 1)

    for query in (raw, ticker, canonical):
        resolved = resolve_symbol_alias(
            [], exchange="hyperliquid", symbol=query, market_type=MarketType.FUTURE, dex="xyz"
        )
        assert (resolved.raw_symbol, resolved.canonical_symbol) == (market.symbol, aliased.symbol)
        assert (resolved.dex, resolved.price_multiplier) == ("xyz", 1)

    # SMSN 仍唯一位于 xyz；SKHX 现已同时存在于 xyz 与 io，未指明 dex 时严禁猜测单一 DEX。
    inferred = resolve_symbol_alias([], exchange="hyperliquid", symbol=canonical, market_type=MarketType.FUTURE)
    if ticker == "SMSN":
        assert (inferred.raw_symbol, inferred.dex) == (market.symbol, "xyz")
    else:
        assert inferred.dex is None


@pytest.mark.parametrize(("exchange", "raw", "dex", "market_type"), [
    ("hyperliquid", "SKHX", "main", MarketType.FUTURE),
    ("hyperliquid", "SMSN", "main", MarketType.FUTURE),
    ("hyperliquid", "flx:SKHX", "flx", MarketType.FUTURE),
    ("hyperliquid", "xyz:SKHY", "xyz", MarketType.FUTURE),
    ("hyperliquid", "xyz:SKHX", "xyz", MarketType.SPOT),
    ("binance", "SKHX", None, MarketType.FUTURE),
    ("lighter", "SKHX", None, MarketType.FUTURE),
    ("binance", "SMSN", None, MarketType.FUTURE),
])
def test_xyz_korean_stock_aliases_do_not_cross_markets(exchange, raw, dex, market_type):
    ticker = raw.split(":")[-1]
    market = snapshot(exchange, ticker + "USDT", market_type, raw).model_copy(update={"dex": dex})
    assert apply_symbol_aliases([market], []) == [market]
    resolved = resolve_symbol_alias([], exchange=exchange, symbol=raw, market_type=market_type, dex=dex)
    assert (resolved.raw_symbol, resolved.canonical_symbol, resolved.dex) == (market.symbol, market.symbol, dex)


def test_known_hyperliquid_raw_anth_alias_infers_unique_dex() -> None:
    resolved = resolve_symbol_alias(
        [],
        exchange="hyperliquid",
        symbol="ANTH",
        market_type=MarketType.FUTURE,
    )

    assert resolved.raw_symbol == "ANTHUSDT"
    assert resolved.canonical_symbol == "ANTHROPICUSDT"
    assert resolved.dex == "io"


@pytest.mark.parametrize("symbol", ["ANTH", "ANTHROPIC", "ANTHROPICUSDT"])
def test_anthropic_query_alias_resolves_lighter_public_market(symbol: str) -> None:
    resolved = resolve_symbol_alias(
        [],
        exchange="lighter",
        symbol=symbol,
        market_type=MarketType.FUTURE,
    )

    assert resolved.raw_symbol == "ANTHROPICUSDT"
    assert resolved.canonical_symbol == "ANTHROPICUSDT"
    assert resolved.dex is None


def test_known_okx_anthropic_tenth_price_is_scaled_to_canonical_unit() -> None:
    resolved = resolve_symbol_alias(
        [],
        exchange="okx",
        symbol="ANTHROPIC",
        market_type=MarketType.FUTURE,
    )
    market = snapshot(
        "okx",
        "ANTHROPICUSDT",
        MarketType.FUTURE,
        raw_symbol="ANTHROPIC-USDT-SWAP",
    ).model_copy(update={"bid": 216.4, "ask": 216.5, "bid_size": 10, "ask_size": 20})

    [aliased] = apply_symbol_aliases([market], [])

    assert resolved.price_multiplier == 10
    assert resolved.raw_symbol == "ANTHROPICUSDT"
    assert aliased.symbol == "ANTHROPICUSDT"
    assert aliased.raw_symbol == "ANTHROPIC-USDT-SWAP"
    assert aliased.bid == pytest.approx(2164)
    assert aliased.ask == pytest.approx(2165)
    assert aliased.bid_size == pytest.approx(1)
    assert aliased.ask_size == pytest.approx(2)
    assert aliased.symbol_alias_price_multiplier == 10


def test_hyperliquid_alias_does_not_guess_between_multiple_dexes() -> None:
    aliases = [
        SymbolAlias(
            exchange="hyperliquid",
            dex="io",
            symbol="COIN",
            canonical_symbol="ASSET",
            market_type=MarketType.FUTURE,
        ),
        SymbolAlias(
            exchange="hyperliquid",
            dex="xyz",
            symbol="COIN2",
            canonical_symbol="ASSET",
            market_type=MarketType.FUTURE,
        ),
    ]

    ambiguous = resolve_symbol_alias(
        aliases,
        exchange="hyperliquid",
        symbol="ASSET",
        market_type=MarketType.FUTURE,
    )
    explicit = resolve_symbol_alias(
        aliases,
        exchange="hyperliquid",
        symbol="ASSET",
        market_type=MarketType.FUTURE,
        dex="io",
    )

    assert ambiguous.raw_symbol == "ASSETUSDT"
    assert ambiguous.dex is None
    assert explicit.raw_symbol == "COINUSDT"
    assert explicit.dex == "io"


def test_known_hyperliquid_anth_alias_does_not_override_explicit_other_dex() -> None:
    resolved = resolve_symbol_alias(
        [],
        exchange="hyperliquid",
        symbol="ANTHROPIC",
        market_type=MarketType.FUTURE,
        dex="main",
    )

    assert resolved.raw_symbol == "ANTHROPICUSDT"
    assert resolved.canonical_symbol == "ANTHROPICUSDT"
    assert resolved.dex == "main"


def test_alias_enables_cross_exchange_opportunity_with_raw_leg_symbols() -> None:
    gate = snapshot("gate", "EDGEXUSDT", MarketType.SPOT, "EDGEX_USDT")
    binance = snapshot("binance", "EDGEUSDT", MarketType.FUTURE, "EDGEUSDT").model_copy(
        update={"bid": 103, "ask": 104}
    )
    markets = apply_symbol_aliases(
        [gate, binance],
        [SymbolAlias(exchange="gate", symbol="EDGEXUSDT", canonical_symbol="EDGEUSDT")],
    )

    opportunities = build_opportunities(markets, mode="SF")

    assert len(opportunities) == 1
    assert opportunities[0].symbol == "EDGEUSDT"
    assert opportunities[0].buy_exchange == "gate"
    assert opportunities[0].buy_raw_symbol == "EDGEX_USDT"
    assert opportunities[0].sell_exchange == "binance"
    assert opportunities[0].sell_raw_symbol == "EDGEUSDT"


def test_hyperliquid_alias_rejects_conflicting_raw_symbol_and_dex() -> None:
    conflicting = snapshot(
        "hyperliquid",
        "SKHXUSDT",
        MarketType.FUTURE,
        raw_symbol="xyz:SKHX",
    ).model_copy(update={"dex": "main"})
    [result] = apply_symbol_aliases([conflicting], [])
    assert result.symbol == "SKHXUSDT"
    assert result.symbol_alias_original_symbol is None


def test_apply_pair_spread_symbol_aliases_maps_funding_anchors() -> None:
    from app.models.pair_spread import PairSpreadFundingPoint

    observed_at = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    anchor_time = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
    leg1_query = PairSpreadLegQuery(exchange="gate", symbol="SKHYNIXUSDT", market_type=MarketType.FUTURE)
    leg2_query = PairSpreadLegQuery(
        exchange="hyperliquid", symbol="SKHXUSDT", dex="xyz", market_type=MarketType.FUTURE
    )
    result = PairSpreadQueryResult(
        leg1=leg1_query,
        leg2=leg2_query,
        hours=4,
        observed_at=observed_at,
        point_count=0,
        spread_abs=PairSpreadValueStats(),
        spread_pct=PairSpreadValueStats(),
        points=[],
        funding_history=[
            PairSpreadFundingPoint(
                exchange="hyperliquid",
                dex="xyz",
                symbol="SKHXUSDT",
                funding_time=observed_at,
                funding_rate_pct=0.01,
            )
        ],
        funding_anchors=[
            PairSpreadFundingPoint(
                exchange="hyperliquid",
                dex="xyz",
                symbol="SKHXUSDT",
                funding_time=anchor_time,
                funding_rate_pct=0.02,
            ),
            PairSpreadFundingPoint(
                exchange="hyperliquid",
                dex="io",
                symbol="SKHXUSDT",
                funding_time=anchor_time,
                funding_rate_pct=0.03,
            ),
        ],
    )
    aliased = apply_pair_spread_symbol_aliases(
        result,
        leg1_alias=resolve_symbol_alias([], exchange="gate", symbol="SKHYNIXUSDT", market_type=MarketType.FUTURE),
        leg2_alias=resolve_symbol_alias(
            [], exchange="hyperliquid", symbol="SKHXUSDT", market_type=MarketType.FUTURE, dex="xyz"
        ),
    )
    assert aliased.funding_history[0].symbol == "SKHYNIXUSDT"
    assert aliased.funding_anchors[0].symbol == "SKHYNIXUSDT"
    # dex 不匹配的锚点不得被误改写
    assert aliased.funding_anchors[1].symbol == "SKHXUSDT"

from datetime import UTC, datetime, timedelta
from typing import Any

from app.models.market import MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.alert import DEFAULT_EXCLUDED_RISK_LABELS
from app.models.settings import DEFAULT_HIDDEN_RISK_LABELS, RiskSettings
from app.services.risk_labels import apply_risk_labels, has_non_actionable_risk


def test_signal_validation_notional_defaults_to_1000_usdt() -> None:
    assert RiskSettings().signal_validation_notional_usdt == 1000


def test_orderbook_depth_band_defaults_to_0_6_pct() -> None:
    # Huice v2.3 m03: 默认盘口深度统计带由 0.1% 放宽至 0.60%（60bp，匹配 Top-20 深度聚合）
    assert RiskSettings().orderbook_depth_band_pct == 0.60


def opportunity(**overrides) -> Opportunity:
    base: dict[str, Any] = dict(
        id="abc",
        type=OpportunityType.FF,
        symbol="AIUSDT",
        buy_exchange="gate",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
        open_spread_pct=12.0,
        close_spread_pct=16.5,
        fee_adjusted_open_pct=11.75,
        spread_width_pct=4.5,
        buy_bid=1.0,
        buy_ask=1.01,
        sell_bid=1.15,
        sell_ask=1.17,
        buy_volume_24h_usdt=50_000,
        sell_volume_24h_usdt=20_000_000,
        funding_rate_buy_pct=0.05,
        funding_rate_sell_pct=-0.02,
        net_funding_pct=-0.07,
        buy_funding_interval_hours=8,
        sell_funding_interval_hours=1,
        mark_index_diff_buy_pct=1.1,
        mark_index_diff_sell_pct=0.1,
        risk_labels=[],
        last_seen_at=datetime.now(UTC) - timedelta(seconds=90),
    )
    base.update(overrides)
    return Opportunity.model_validate(base)


def test_applies_expected_risk_labels() -> None:
    settings = RiskSettings(
        min_volume_24h_usdt=100_000,
        stale_after_seconds=30,
        huge_spread_pct=10,
        wide_spread_pct=3,
        mark_index_deviation_pct=1,
        ticker_collision_symbols=["AIUSDT"],
    )

    labeled = apply_risk_labels(opportunity(), settings=settings, now=datetime.now(UTC))

    assert "LOW_VOLUME" in labeled.risk_labels
    assert "STALE_DATA" in labeled.risk_labels
    assert "HUGE_SPREAD_VERIFY" in labeled.risk_labels
    assert "WIDE_SPREAD" in labeled.risk_labels
    assert "SAME_TICKER_RISK" in labeled.risk_labels
    assert "FUNDING_AGAINST" in labeled.risk_labels
    assert "MARK_INDEX_DEVIATION" in labeled.risk_labels


def test_clean_opportunity_has_no_labels() -> None:
    settings = RiskSettings(ticker_collision_symbols=[])
    labeled = apply_risk_labels(
        opportunity(
            symbol="BTCUSDT",
            open_spread_pct=0.4,
            close_spread_pct=0.5,
            spread_width_pct=0.1,
            buy_volume_24h_usdt=100_000_000,
            sell_volume_24h_usdt=100_000_000,
            funding_rate_buy_pct=0.0,
            funding_rate_sell_pct=0.02,
            net_funding_pct=0.02,
            buy_funding_interval_hours=8,
            sell_funding_interval_hours=8,
            mark_index_diff_buy_pct=0.01,
            mark_index_diff_sell_pct=0.02,
            last_seen_at=datetime.now(UTC),
        ),
        settings=settings,
        now=datetime.now(UTC),
    )

    assert labeled.risk_labels == []


def test_missing_volume_alone_does_not_trigger_low_volume() -> None:
    settings = RiskSettings(min_volume_24h_usdt=100_000, ticker_collision_symbols=[])
    labeled = apply_risk_labels(
        opportunity(
            buy_volume_24h_usdt=None,
            sell_volume_24h_usdt=None,
            symbol="BTCUSDT",
            open_spread_pct=0.4,
            close_spread_pct=0.5,
            spread_width_pct=0.1,
            funding_rate_buy_pct=0.0,
            funding_rate_sell_pct=0.02,
            net_funding_pct=0.02,
            buy_funding_interval_hours=8,
            sell_funding_interval_hours=8,
            mark_index_diff_buy_pct=0.01,
            mark_index_diff_sell_pct=0.02,
            last_seen_at=datetime.now(UTC),
        ),
        settings=settings,
        now=datetime.now(UTC),
    )

    assert "LOW_VOLUME" not in labeled.risk_labels


def test_thin_top_of_book_depth_does_not_hide_realtime_opportunity() -> None:
    settings = RiskSettings(
        signal_validation_notional_usdt=100,
        orderbook_depth_safety_multiple=3,
        min_top_of_book_depth_usdt=250,
        ticker_collision_symbols=[],
    )
    labeled = apply_risk_labels(
        opportunity(
            symbol="BTCUSDT",
            open_spread_pct=0.6,
            close_spread_pct=0.2,
            fee_adjusted_open_pct=0.4,
            spread_width_pct=0.4,
            buy_volume_24h_usdt=100_000_000,
            sell_volume_24h_usdt=100_000_000,
            funding_rate_buy_pct=0.0,
            funding_rate_sell_pct=0.02,
            net_funding_pct=0.02,
            buy_funding_interval_hours=8,
            sell_funding_interval_hours=8,
            buy_ask_depth_usdt=220,
            sell_bid_depth_usdt=2_000,
            min_open_depth_usdt=220,
            mark_index_diff_buy_pct=0.01,
            mark_index_diff_sell_pct=0.02,
            last_seen_at=datetime.now(UTC),
        ),
        settings=settings,
        now=datetime.now(UTC),
    )

    assert "THIN_ORDER_BOOK" not in labeled.risk_labels
    assert not has_non_actionable_risk(labeled)


def test_slippage_buffer_can_mark_small_effective_edge_non_actionable() -> None:
    settings = RiskSettings(
        signal_slippage_buffer_pct=0.10,
        min_effective_open_pct=0.05,
        ticker_collision_symbols=[],
    )
    labeled = apply_risk_labels(
        opportunity(
            symbol="BTCUSDT",
            open_spread_pct=0.32,
            close_spread_pct=0.10,
            fee_adjusted_open_pct=0.12,
            spread_width_pct=0.22,
            buy_volume_24h_usdt=100_000_000,
            sell_volume_24h_usdt=100_000_000,
            funding_rate_buy_pct=0.0,
            funding_rate_sell_pct=0.02,
            net_funding_pct=0.02,
            buy_funding_interval_hours=8,
            sell_funding_interval_hours=8,
            mark_index_diff_buy_pct=0.01,
            mark_index_diff_sell_pct=0.02,
            last_seen_at=datetime.now(UTC),
        ),
        settings=settings,
        now=datetime.now(UTC),
    )

    assert "EDGE_AFTER_SLIPPAGE_TOO_SMALL" in labeled.risk_labels
    assert has_non_actionable_risk(labeled)


def test_known_zero_volume_triggers_low_volume_even_when_other_side_is_missing() -> None:
    settings = RiskSettings(min_volume_24h_usdt=100_000, ticker_collision_symbols=[])
    labeled = apply_risk_labels(
        opportunity(
            buy_volume_24h_usdt=0.0,
            sell_volume_24h_usdt=None,
            symbol="METAUSDT",
            open_spread_pct=0.4,
            close_spread_pct=0.5,
            spread_width_pct=0.1,
            funding_rate_buy_pct=0.0,
            funding_rate_sell_pct=0.02,
            net_funding_pct=0.02,
            buy_funding_interval_hours=8,
            sell_funding_interval_hours=8,
            mark_index_diff_buy_pct=0.01,
            mark_index_diff_sell_pct=0.02,
            last_seen_at=datetime.now(UTC),
        ),
        settings=settings,
        now=datetime.now(UTC),
    )

    assert "LOW_VOLUME" in labeled.risk_labels


def test_non_actionable_filter_blocks_obvious_bad_opportunities() -> None:
    assert has_non_actionable_risk(
        opportunity(risk_labels=["HUGE_SPREAD_VERIFY"])
    )
    assert has_non_actionable_risk(
        opportunity(risk_labels=["LOW_VOLUME", "FUNDING_AGAINST"])
    )
    assert has_non_actionable_risk(
        opportunity(risk_labels=["SAME_TICKER_RISK"])
    )
    assert not has_non_actionable_risk(
        opportunity(risk_labels=["FUNDING_AGAINST"])
    )


def test_funding_against_uses_single_cycle_edge_without_hourly_normalization() -> None:
    settings = RiskSettings(funding_against_pct=0.01, ticker_collision_symbols=[])
    labeled = apply_risk_labels(
        opportunity(
            symbol="BTCUSDT",
            funding_rate_buy_pct=0.08,
            funding_rate_sell_pct=0.02,
            buy_funding_interval_hours=8,
            sell_funding_interval_hours=1,
            net_funding_pct=-0.06,
            funding_next_rate_buy_pct=None,
            funding_next_rate_sell_pct=None,
            net_funding_next_pct=None,
            mark_index_diff_buy_pct=None,
            mark_index_diff_sell_pct=None,
            last_seen_at=datetime.now(UTC),
        ),
        settings=settings,
        now=datetime.now(UTC),
    )

    assert "FUNDING_AGAINST" in labeled.risk_labels


def test_mark_index_deviation_is_visible_by_default() -> None:
    assert "MARK_INDEX_DEVIATION" not in DEFAULT_HIDDEN_RISK_LABELS
    assert "MARK_INDEX_DEVIATION" not in DEFAULT_EXCLUDED_RISK_LABELS


def test_large_and_wide_spread_labels_are_visible_and_alertable_by_default() -> None:
    assert "HUGE_SPREAD_VERIFY" not in DEFAULT_HIDDEN_RISK_LABELS
    assert "WIDE_SPREAD" not in DEFAULT_HIDDEN_RISK_LABELS
    assert "HUGE_SPREAD_VERIFY" not in DEFAULT_EXCLUDED_RISK_LABELS
    assert "WIDE_SPREAD" not in DEFAULT_EXCLUDED_RISK_LABELS

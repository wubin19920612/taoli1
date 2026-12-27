from datetime import UTC, datetime, timedelta

import pytest

from app.models.funding_arbitrage import FundingArbitrageSettings
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import FeeSettings
from app.services.binance_tradfi_schedule import BinanceTradingScheduleSnapshot, TradfiSessionInterval
from app.services.funding_arbitrage import (
    build_funding_arbitrage_preview,
    evaluate_funding_arbitrage_pair,
)


def market(
    exchange: str,
    market_type: MarketType,
    *,
    bid: float,
    ask: float,
    funding_next_rate_pct: float | None = None,
    funding_rate_pct: float | None = None,
    mark_price: float | None = None,
    index_price: float | None = None,
    volume_24h_usdt: float | None = 5_000_000,
    bid_size: float = 200,
    ask_size: float = 200,
    funding_interval_hours: int | None = 8,
    next_time: datetime | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="BTCUSDT",
        base="BTC",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        volume_24h_usdt=volume_24h_usdt,
        funding_next_rate_pct=funding_next_rate_pct,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=(
            funding_interval_hours if market_type == MarketType.FUTURE else None
        ),
        funding_next_time=next_time,
        mark_price=mark_price,
        index_price=index_price,
        timestamp=datetime(2026, 5, 26, 8, 0, tzinfo=UTC),
        raw_symbol="BTCUSDT",
    )


@pytest.mark.parametrize(("session", "age_seconds", "underlying", "binance_rate", "expected_tags"), [
    ("NO_TRADING", 0, "KR_EQUITY", -0.3, ["OFFHOURS_HALF_PREMIUM"]),  # Binance long
    ("NO_TRADING", 0, "KR_EQUITY", 0.3, ["OFFHOURS_HALF_PREMIUM"]),   # Binance short
    ("REGULAR", 0, "KR_EQUITY", 0.3, []),
    ("OVERNIGHT", 0, "KR_EQUITY", 0.3, []),
    ("NO_TRADING", 3601, "KR_EQUITY", 0.3, []),
    ("NO_TRADING", 0, None, 0.3, []),
])
def test_offhours_signal_only_changes_signal_tags(session, age_seconds, underlying, binance_rate, expected_tags):
    now = datetime(2026, 12, 4, tzinfo=UTC)
    schedule = BinanceTradingScheduleSnapshot(
        fetched_at_utc=now - timedelta(seconds=age_seconds),
        update_time_utc=None,
        schedules_by_market={"KR_EQUITY": (TradfiSessionInterval(now, now + timedelta(hours=1), session),)},
    )
    markets = [
        market("binance", MarketType.FUTURE, bid=100, ask=100.1, funding_next_rate_pct=binance_rate,
               next_time=now + timedelta(minutes=30)).model_copy(update={"tradfi_underlying_type": underlying}),
        market("okx", MarketType.FUTURE, bid=100, ask=100.1, funding_next_rate_pct=0.1),
    ]
    [baseline] = build_funding_arbitrage_preview(markets, now=now, trading_schedule=None).candidates
    [candidate] = build_funding_arbitrage_preview(markets, now=now, trading_schedule=schedule).candidates
    assert baseline.signal_tags == []
    assert candidate.signal_tags == expected_tags
    assert candidate.model_dump(exclude={"signal_tags"}) == baseline.model_dump(exclude={"signal_tags"})


def test_sf_positive_funding_can_enter_when_basis_and_adl_are_low() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.25,
                ask=100.35,
                funding_next_rate_pct=0.45,
                mark_price=100.3,
                index_price=100.0,
                next_time=now + timedelta(minutes=30),
            ),
        ],
        FundingArbitrageSettings(min_entry_edge_pct=0.01, min_funding_edge_pct=0.01),
        now=now,
    )

    assert preview.displayed_candidates == 1
    candidate = preview.candidates[0]
    assert candidate.type == "SF"
    assert candidate.decision == "ENTER"
    assert candidate.long_market_type == "spot"
    assert candidate.short_market_type == "future"
    assert candidate.long_current_funding_pct == 0
    assert candidate.short_current_funding_pct is None
    assert candidate.long_next_funding_pct == 0
    assert candidate.short_next_funding_pct == 0.45
    assert candidate.next_funding_edge_pct == 0.45
    assert candidate.estimated_open_cost_pct == pytest.approx(0.15)
    assert candidate.estimated_close_cost_pct == pytest.approx(0.15)
    assert candidate.long_funding_interval_hours is None
    assert candidate.short_funding_interval_hours == 8
    assert candidate.funding_comparison_interval_hours == 8
    assert candidate.long_next_settlement_time is None
    assert candidate.short_next_settlement_time == now + timedelta(minutes=30)
    assert candidate.next_settlement_time == now + timedelta(minutes=30)
    assert candidate.expected_cycle_pnl_pct > 0


def test_sf_bitget_rtoken_candidate_preserves_stock_spot_raw_symbol() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    spot = market("bitget", MarketType.SPOT, bid=99.9, ask=100.0).model_copy(
        update={
            "symbol": "SOXLUSDT",
            "base": "SOXL",
            "raw_symbol": "RSOXLUSDT",
        }
    )
    future = market(
        "okx",
        MarketType.FUTURE,
        bid=100.25,
        ask=100.35,
        funding_next_rate_pct=0.12,
        mark_price=100.3,
        index_price=100.0,
        next_time=now + timedelta(minutes=30),
    ).model_copy(
        update={
            "symbol": "SOXLUSDT",
            "base": "SOXL",
            "raw_symbol": "SOXL-USDT-SWAP",
        }
    )

    preview = build_funding_arbitrage_preview(
        [spot, future],
        FundingArbitrageSettings(min_entry_edge_pct=0.01, min_funding_edge_pct=0.01),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.long_exchange == "bitget"
    assert candidate.long_market_type == "spot"
    assert candidate.long_raw_symbol == "RSOXLUSDT"
    assert candidate.short_raw_symbol == "SOXL-USDT-SWAP"


def test_ff_orients_higher_funding_leg_as_short() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market(
                "binance",
                MarketType.FUTURE,
                bid=100.0,
                ask=100.1,
                funding_next_rate_pct=0.01,
                mark_price=100.0,
                index_price=100.0,
                next_time=now + timedelta(minutes=20),
            ),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.2,
                ask=100.3,
                funding_next_rate_pct=0.18,
                mark_price=100.2,
                index_price=100.0,
                next_time=now + timedelta(minutes=20),
            ),
        ],
        FundingArbitrageSettings(min_entry_edge_pct=0.01, min_funding_edge_pct=0.01),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.type == "FF"
    assert candidate.long_exchange == "binance"
    assert candidate.short_exchange == "okx"
    assert candidate.next_funding_edge_pct == 0.17
    assert candidate.long_funding_interval_hours == 8
    assert candidate.short_funding_interval_hours == 8
    assert candidate.funding_comparison_interval_hours == 8


def test_ff_funding_edge_is_scaled_to_same_comparison_cycle() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market(
                "binance",
                MarketType.FUTURE,
                bid=100.0,
                ask=100.1,
                funding_next_rate_pct=0.03,
                funding_interval_hours=8,
                mark_price=100.0,
                index_price=100.0,
                next_time=now + timedelta(minutes=20),
            ),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.2,
                ask=100.3,
                funding_next_rate_pct=0.02,
                funding_interval_hours=2,
                mark_price=100.2,
                index_price=100.0,
                next_time=now + timedelta(minutes=20),
            ),
        ],
        FundingArbitrageSettings(min_entry_edge_pct=0.01, min_funding_edge_pct=0.01),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.long_exchange == "binance"
    assert candidate.short_exchange == "okx"
    assert candidate.long_next_funding_pct == 0.03
    assert candidate.short_next_funding_pct == 0.02
    assert candidate.long_funding_interval_hours == 8
    assert candidate.short_funding_interval_hours == 2
    assert candidate.funding_comparison_interval_hours == 8
    assert candidate.next_funding_edge_pct == 0.05
    assert "INTERVAL_MISMATCH" in candidate.opportunity_types


def test_missing_funding_interval_blocks_same_cycle_comparison() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.25,
                ask=100.35,
                funding_next_rate_pct=0.12,
                funding_interval_hours=None,
                next_time=now + timedelta(minutes=30),
            ),
        ],
        FundingArbitrageSettings(min_entry_edge_pct=0.01, min_funding_edge_pct=0.01),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.decision == "BLOCKED"
    assert candidate.next_funding_edge_pct is None
    assert "MISSING_FUNDING_INTERVAL" in candidate.risk_labels
    assert "same-cycle" in " ".join(candidate.decision_reasons)


def test_missing_funding_blocks_futures_candidate() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.25,
                ask=100.35,
                funding_next_rate_pct=None,
                funding_rate_pct=None,
                next_time=now + timedelta(minutes=30),
            ),
        ],
        FundingArbitrageSettings(min_entry_edge_pct=0.01, min_funding_edge_pct=0.01),
        now=now,
    )

    assert preview.displayed_candidates == 1
    assert preview.candidates[0].decision == "BLOCKED"
    assert "missing funding" in " ".join(preview.candidates[0].decision_reasons).lower()
    assert preview.blocked_missing_funding == 1


def test_current_funding_fallback_adds_confidence_penalty() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.25,
                ask=100.35,
                funding_next_rate_pct=None,
                funding_rate_pct=0.12,
                next_time=now + timedelta(minutes=30),
            ),
        ],
        FundingArbitrageSettings(
            min_entry_edge_pct=0.01,
            min_funding_edge_pct=0.01,
            confidence_penalty_pct=0.02,
        ),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.funding_source == "fallback_current"
    assert candidate.confidence_penalty_pct == 0.02
    assert candidate.next_funding_edge_pct == 0.12


def test_conflicted_basis_with_poor_reward_risk_blocks_entry() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market(
                "bybit",
                MarketType.FUTURE,
                bid=101.0,
                ask=101.1,
                funding_next_rate_pct=-0.35,
                funding_interval_hours=4,
                mark_price=101.0,
                index_price=100.9,
                next_time=now + timedelta(minutes=50),
            ),
            market(
                "bitget",
                MarketType.FUTURE,
                bid=100.0,
                ask=100.1,
                funding_next_rate_pct=0.001,
                funding_interval_hours=1,
                mark_price=100.0,
                index_price=100.0,
                next_time=now + timedelta(minutes=50),
            ),
        ],
        FundingArbitrageSettings(
            min_entry_edge_pct=0.01,
            min_funding_edge_pct=0.01,
            conflicted_basis_min_check_pct=0.3,
            min_conflicted_reward_risk_ratio=1.0,
        ),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.next_funding_edge_pct == 0.354
    assert candidate.entry_basis_pct < -1
    assert candidate.adverse_entry_basis_pct > 1
    assert candidate.conflicted_reward_risk_ratio is not None
    assert candidate.conflicted_reward_risk_ratio < 1
    assert candidate.decision == "BLOCKED"
    assert "POOR_REWARD_RISK" in candidate.risk_labels
    assert "reward/risk" in " ".join(candidate.decision_reasons)


def test_ss_routes_are_not_built() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0),
            market("okx", MarketType.SPOT, bid=100.2, ask=100.3),
        ],
        FundingArbitrageSettings(),
        now=now,
    )

    assert preview.total_pairs_evaluated == 0
    assert preview.candidates == []


def test_high_adl_proxy_blocks_entry() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0),
            market(
                "okx",
                MarketType.FUTURE,
                bid=105.0,
                ask=105.2,
                funding_next_rate_pct=0.25,
                mark_price=105.0,
                index_price=100.0,
                next_time=now + timedelta(minutes=30),
            ),
        ],
        FundingArbitrageSettings(
            min_entry_edge_pct=0.01,
            min_funding_edge_pct=0.01,
            max_mark_index_deviation_pct=1,
            adl_block_score=50,
        ),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.adl_risk_level == "BLOCKED"
    assert candidate.decision == "BLOCKED"
    assert preview.blocked_adl_risk == 1


def test_settlement_window_blocks_premature_funding_entry() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.25,
                ask=100.35,
                funding_next_rate_pct=0.12,
                mark_price=100.3,
                index_price=100.0,
                next_time=now + timedelta(minutes=180),
            ),
        ],
        FundingArbitrageSettings(
            min_entry_edge_pct=0.01,
            min_funding_edge_pct=0.01,
            max_minutes_to_settlement=90,
        ),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.decision == "BLOCKED"
    assert "settlement window" in " ".join(candidate.decision_reasons).lower()


def test_missing_volume_blocks_funding_entry() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0, volume_24h_usdt=None),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.25,
                ask=100.35,
                funding_next_rate_pct=0.12,
                mark_price=100.3,
                index_price=100.0,
                volume_24h_usdt=5_000_000,
                next_time=now + timedelta(minutes=30),
            ),
        ],
        FundingArbitrageSettings(min_entry_edge_pct=0.01, min_funding_edge_pct=0.01),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.decision == "BLOCKED"
    assert "LOW_VOLUME" in candidate.risk_labels
    assert preview.blocked_liquidity == 1


def test_known_thin_depth_blocks_funding_entry() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market("binance", MarketType.SPOT, bid=99.9, ask=100.0, ask_size=0.2),
            market(
                "okx",
                MarketType.FUTURE,
                bid=100.25,
                ask=100.35,
                bid_size=0.2,
                funding_next_rate_pct=0.12,
                mark_price=100.3,
                index_price=100.0,
                next_time=now + timedelta(minutes=30),
            ),
        ],
        FundingArbitrageSettings(
            min_entry_edge_pct=0.01,
            min_funding_edge_pct=0.01,
            notional_per_symbol_usdt=100,
        ),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.decision == "BLOCKED"
    assert "THIN_DEPTH" in candidate.risk_labels
    assert preview.blocked_liquidity == 1


def test_gate_hyperliquid_preview_marks_exchange_scope_and_specialized_type() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    preview = build_funding_arbitrage_preview(
        [
            market(
                "gate",
                MarketType.FUTURE,
                bid=100.0,
                ask=100.1,
                funding_next_rate_pct=-0.6,
                funding_interval_hours=4,
                mark_price=100.0,
                index_price=100.0,
                next_time=now + timedelta(minutes=20),
            ),
            market(
                "hyperliquid",
                MarketType.FUTURE,
                bid=100.25,
                ask=100.35,
                funding_next_rate_pct=0.2,
                funding_interval_hours=1,
                mark_price=100.2,
                index_price=100.0,
                next_time=now + timedelta(minutes=20),
            ),
        ],
        FundingArbitrageSettings(
            min_entry_edge_pct=0.01,
            min_funding_edge_pct=0.01,
            strong_funding_pct=0.5,
            near_settlement_minutes=30,
            small_basis_threshold_pct=0.5,
        ),
        now=now,
    )

    candidate = preview.candidates[0]
    assert candidate.uses_gate
    assert candidate.uses_hyperliquid
    assert candidate.primary_opportunity_type == "BASIS_AND_FUNDING_ALIGNED"
    assert "STRONG_FUNDING_NEAR_SETTLEMENT" in candidate.opportunity_types
    assert "INTERVAL_MISMATCH" in candidate.opportunity_types
    assert "FORMULA_DIVERGENCE" in candidate.opportunity_types


def test_fee_settings_round_trip_cost_applies_to_ff_sf_and_custom_fee_for() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    f_settings = FundingArbitrageSettings(
        min_entry_edge_pct=0.01,
        min_funding_edge_pct=0.01,
        slippage_buffer_pct=0.05,
        basis_risk_weight=0.0,
    )
    lighter_long = market(
        "lighter",
        MarketType.FUTURE,
        bid=100.0,
        ask=100.0,
        funding_next_rate_pct=-0.30,
        funding_interval_hours=1,
        mark_price=100.0,
        index_price=100.0,
        next_time=now + timedelta(minutes=30),
    )
    bitget_short = market(
        "bitget",
        MarketType.FUTURE,
        bid=100.0,
        ask=100.0,
        funding_next_rate_pct=0.0,
        funding_interval_hours=1,
        mark_price=100.0,
        index_price=100.0,
        next_time=now + timedelta(minutes=30),
    )

    # 默认 FeeSettings 按 Huice v2.3 m03 实盘费率表：Lighter 0-fee + Bitget 5.0bp = 单边 0.05%，且不重复扣 safety_slippage_pct
    [ff_default] = build_funding_arbitrage_preview(
        [lighter_long, bitget_short],
        f_settings,
        now=now,
        fee_settings=FeeSettings(spot_fee_pct=0.1, future_fee_pct=0.05, safety_slippage_pct=0.99),
    ).candidates
    assert ff_default.estimated_open_cost_pct == pytest.approx(0.05)
    assert ff_default.estimated_close_cost_pct == pytest.approx(0.05)
    assert ff_default.slippage_buffer_pct == pytest.approx(0.05)
    expected_without_adl = 0.30 - 0.05 - 0.05 - 0.05
    assert ff_default.expected_cycle_pnl_pct == pytest.approx(
        expected_without_adl - ff_default.adl_risk_penalty_pct
    )

    # 自定义 fee_for 可无缝生效（例如未来按所配置独立费率）
    class CustomFeeSettings(FeeSettings):
        def fee_for(self, exchange: str, market_type: MarketType) -> float:
            if exchange.lower() == "lighter":
                return 0.02
            return 0.06 if market_type == MarketType.FUTURE else 0.12

    [ff_custom] = build_funding_arbitrage_preview(
        [lighter_long, bitget_short],
        f_settings,
        now=now,
        fee_settings=CustomFeeSettings(),
    ).candidates
    assert ff_custom.estimated_open_cost_pct == pytest.approx(0.08)
    assert ff_custom.estimated_close_cost_pct == pytest.approx(0.08)
    assert ff_custom.expected_cycle_pnl_pct < ff_default.expected_cycle_pnl_pct


def test_adverse_entry_basis_deducted_but_positive_basis_not_credited() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    f_settings = FundingArbitrageSettings(
        min_entry_edge_pct=0.01,
        min_funding_edge_pct=0.01,
        slippage_buffer_pct=0.05,
        basis_risk_weight=0.0,
    )
    fees = FeeSettings(spot_fee_pct=0.1, future_fee_pct=0.05)

    # 基准：开仓零基差，净息差 0.40%，往返费 0.20%，滑点 0.05% -> 扣 ADL 前净值 +0.15%
    long_flat = market(
        "binance", MarketType.FUTURE, bid=100.0, ask=100.0,
        funding_next_rate_pct=0.0, funding_interval_hours=8,
        mark_price=100.0, index_price=100.0, next_time=now + timedelta(minutes=30),
    )
    short_flat = market(
        "okx", MarketType.FUTURE, bid=100.0, ask=100.0,
        funding_next_rate_pct=0.40, funding_interval_hours=8,
        mark_price=100.0, index_price=100.0, next_time=now + timedelta(minutes=30),
    )
    [cand_flat] = build_funding_arbitrage_preview([long_flat, short_flat], f_settings, now=now, fee_settings=fees).candidates

    # 负开仓基差（买贵卖便宜约 -0.20%）：全额扣除进 expected_cycle_pnl_pct
    short_adverse = short_flat.model_copy(update={"bid": 99.8, "ask": 99.8})
    [cand_adverse] = build_funding_arbitrage_preview([long_flat, short_adverse], f_settings, now=now, fee_settings=fees).candidates
    assert cand_adverse.entry_basis_pct < -0.19
    assert cand_adverse.adverse_entry_basis_pct == pytest.approx(abs(cand_adverse.entry_basis_pct))
    assert cand_adverse.expected_cycle_pnl_pct == pytest.approx(
        cand_flat.expected_cycle_pnl_pct - cand_adverse.adverse_entry_basis_pct,
        abs=1e-6,
    )
    assert cand_adverse.expected_cycle_pnl_pct < 0

    # 正开仓基差（+0.30%）：不提前计入资费确定净收益，不能把弱资费虚抬进 ENTER
    long_pos = long_flat.model_copy(update={"funding_next_rate_pct": 0.0})
    short_pos = short_flat.model_copy(update={"bid": 100.3, "ask": 100.3, "funding_next_rate_pct": 0.20})
    [cand_pos] = build_funding_arbitrage_preview([long_pos, short_pos], f_settings, now=now, fee_settings=fees).candidates
    assert cand_pos.entry_basis_pct > 0.29
    assert cand_pos.adverse_entry_basis_pct == 0.0
    assert cand_pos.expected_cycle_pnl_pct < 0
    assert cand_pos.decision != "ENTER"


def test_evaluate_funding_arbitrage_pair_preserves_requested_direction_when_funding_reverses() -> None:
    now = datetime(2026, 5, 26, 8, 0, tzinfo=UTC)
    long_leg = market(
        "lighter", MarketType.FUTURE, bid=100.0, ask=100.0,
        funding_next_rate_pct=0.25, funding_interval_hours=1,
        mark_price=100.0, index_price=100.0, next_time=now + timedelta(minutes=30),
    )
    short_leg = market(
        "bitget", MarketType.FUTURE, bid=100.0, ask=100.0,
        funding_next_rate_pct=0.01, funding_interval_hours=1,
        mark_price=100.0, index_price=100.0, next_time=now + timedelta(minutes=30),
    )
    cand = evaluate_funding_arbitrage_pair(
        "FF", "DRAMUSDT", long_leg, short_leg, now=now, fee_settings=FeeSettings()
    )
    assert cand.long_exchange == "lighter"
    assert cand.short_exchange == "bitget"
    assert cand.next_funding_edge_pct == pytest.approx(-0.24)
    # Huice v2.3 m03: lighter 0-fee + bitget 0.05%×2 往返费 0.10% + 滑点 0.05% -> -0.24 - 0.15 - adl < -0.35
    assert cand.expected_cycle_pnl_pct < -0.35

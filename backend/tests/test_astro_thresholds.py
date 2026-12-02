from decimal import Decimal
from itertools import pairwise

import pytest

from app.services.astro_thresholds import (
    astro_pair_bases,
    canonical_pair_lock_key,
    effective_ratio_scale,
    position_to_pct,
    ratio_position,
)

SPREAD_PCTS = tuple(map(Decimal, ("-20", "-2", "-0.9", "0", "0.5", "0.88", "2.55", "2.98", "30")))
REGRESSION_VALUES = (Decimal(1), Decimal(10), Decimal("0.001"))
RATE_MULTIPLIERS = {
    "1": Decimal(1),
    "K": Decimal(1000),
    "1/K": Decimal("0.001"),
    "M": Decimal(1000000),
}


@pytest.mark.parametrize("spread_pct", SPREAD_PCTS, ids=str)
@pytest.mark.parametrize("regression_value", REGRESSION_VALUES, ids=str)
@pytest.mark.parametrize("rate_label", RATE_MULTIPLIERS)
def test_ratio_position_round_trip(
    spread_pct: Decimal, regression_value: Decimal, rate_label: str,
) -> None:
    position, _ = ratio_position(
        spread_pct, regression_value=regression_value, rate_multiply=RATE_MULTIPLIERS[rate_label],
    )

    decoded_pct = position_to_pct(
        position, "FR", regression_value=regression_value, rate_multiply=rate_label,
    )

    assert abs(decoded_pct - float(spread_pct)) < 1e-3, f"wire position: {position}"


@pytest.mark.parametrize("regression_value", REGRESSION_VALUES, ids=str)
@pytest.mark.parametrize("rate_label", RATE_MULTIPLIERS)
def test_ratio_position_strictly_decreases_as_spread_increases(
    regression_value: Decimal, rate_label: str,
) -> None:
    rate_multiply = RATE_MULTIPLIERS[rate_label]
    positions = [
        Decimal(ratio_position(pct, regression_value=regression_value, rate_multiply=rate_multiply)[0])
        for pct in SPREAD_PCTS
    ]

    for close_position, open_position in pairwise(positions):
        assert open_position < close_position


@pytest.mark.parametrize("position,spread_pct", [("9.706375", "2.98"), ("9.719004", "2.85")])
def test_anthropic_self_pair_production_thresholds(position: str, spread_pct: str) -> None:
    regression_value = Decimal(10)

    encoded_position, _ = ratio_position(Decimal(spread_pct), regression_value=regression_value)
    decoded_pct = position_to_pct(position, "FR", regression_value=regression_value, rate_multiply="1")

    assert encoded_position == position
    assert abs(decoded_pct - float(spread_pct)) < 1e-3


def test_bybit_negative_open_still_uses_ascending_ratio_thresholds() -> None:
    open_position, _ = ratio_position(Decimal("-0.9"))
    close_position, _ = ratio_position(Decimal("-1.0"))

    assert open_position == "1.009041"
    assert close_position == "1.010050"
    assert Decimal(open_position) < Decimal(close_position)
    assert abs(position_to_pct(open_position, "FR") + 0.9) < 1e-3
    assert abs(position_to_pct(close_position, "FR") + 1.0) < 1e-3


@pytest.mark.parametrize("spread_pct", [-201, -200, 200, 201, Decimal("NaN"), Decimal("Infinity")])
def test_ratio_position_rejects_out_of_range_spreads(spread_pct: Decimal | int) -> None:
    with pytest.raises(ValueError):
        ratio_position(spread_pct)


@pytest.mark.parametrize("invalid_value", [Decimal(0), Decimal(-1), Decimal("Infinity")])
def test_ratio_conversions_reject_invalid_scaling(invalid_value: Decimal) -> None:
    with pytest.raises(ValueError):
        ratio_position(0, regression_value=invalid_value)
    with pytest.raises(ValueError):
        ratio_position(0, rate_multiply=invalid_value)
    with pytest.raises(ValueError):
        position_to_pct("1", "FR", regression_value=invalid_value)
    with pytest.raises(ValueError):
        position_to_pct("1", "FR", rate_multiply=invalid_value)


def test_position_to_pct_rejects_unknown_rate_multiply() -> None:
    with pytest.raises(ValueError):
        position_to_pct("1", "FR", rate_multiply="unknown")


@pytest.mark.parametrize("position", ["0", "-1", "NaN", "Infinity"])
def test_position_to_pct_rejects_invalid_ratios(position: str) -> None:
    with pytest.raises(ValueError):
        position_to_pct(position, "FR")


@pytest.mark.parametrize(
    "name,expected",
    [
        ("BTC-BTC", ("BTC", "BTC")),
        ("OPENAI-OAI", ("OPENAI", "OAI")),
        ("SOL", ("SOL", "SOL")),
        ("-BTC", None),
    ],
)
def test_astro_pair_bases(name: str, expected: tuple[str, str] | None) -> None:
    assert astro_pair_bases({"name": name, "type": "FR"}) == expected


@pytest.mark.parametrize(
    "pair_or_name,expected",
    [
        ("BTC", "BTC"),
        ("BTC-BTC", "BTC"),
        ({"name": "BTC-BTC", "type": "FR"}, "BTC"),
        ("OPENAI-OAI", "OPENAI-OAI"),
    ],
)
def test_canonical_pair_lock_key(pair_or_name: str | dict[str, str], expected: str) -> None:
    assert canonical_pair_lock_key(pair_or_name) == expected


@pytest.mark.parametrize(
    "pair,expected",
    [
        ({"type": "FR"}, Decimal(1)),
        ({"type": "FR", "regressionValue": "10", "rateMultiply": "K"}, Decimal("0.01")),
        ({"type": "FR", "regressionValue": "0.001", "rateMultiply": "1/K"}, Decimal(1)),
        ({"type": "FR", "rateMultiply": "unknown"}, None),
        ({"type": "FR", "regressionValue": "-5"}, None),
        ({"type": "FR", "regressionValue": "0"}, None),
        ({"type": "FF", "regressionValue": "10", "rateMultiply": "K"}, Decimal(1)),
    ],
)
def test_effective_ratio_scale(pair: dict[str, str], expected: Decimal | None) -> None:
    assert effective_ratio_scale(pair) == expected


def test_decimal_and_ratio_reject_non_finite_or_empty_with_value_error() -> None:
    from app.services.astro_thresholds import decimal_position

    for bad in ("", "   ", float("nan"), float("inf")):
        with pytest.raises(ValueError):
            decimal_position(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ratio_position(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            position_to_pct(bad, "FF")  # type: ignore[arg-type]

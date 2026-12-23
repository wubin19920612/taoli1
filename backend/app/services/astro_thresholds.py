"""Astro card names, scaling and on-wire position thresholds."""

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, Overflow, localcontext
from math import isfinite
from typing import Any


ASTRO_POSITION_QUANTUM = Decimal("0.000001")
ASTRO_RATE_MULTIPLY_MAP = {
    "T": Decimal("1e12"),
    "B": Decimal("1e9"),
    "M": Decimal("1e6"),
    "K": Decimal("1e3"),
    "1": Decimal("1"),
    "1/K": Decimal("1e-3"),
    "1/M": Decimal("1e-6"),
    "1/B": Decimal("1e-9"),
    "1/T": Decimal("1e-12"),
}


def is_ratio_pair_type(pair_type: str | None) -> bool:
    return str(pair_type or "").strip().upper().endswith("R")


def parse_finite_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or "_" in text:
            return None
    else:
        text = str(value)
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    try:
        as_float = float(number)
    except OverflowError:
        return None
    return number if isfinite(as_float) else None


def parse_positive_decimal(value: Any) -> Decimal | None:
    number = parse_finite_decimal(value)
    if number is None or number <= 0:
        return None
    as_float = float(number)
    return number if isfinite(as_float) and as_float > 0 else None


def parse_rate_multiply(value: Any) -> Decimal | None:
    if value is None or value == "":
        return Decimal("1")
    if isinstance(value, str):
        label = value.strip().upper()
        if not label:
            return None
        if label in ASTRO_RATE_MULTIPLY_MAP:
            return ASTRO_RATE_MULTIPLY_MAP[label]
    return parse_positive_decimal(value)


def astro_pair_bases(pair: Mapping[str, Any]) -> tuple[str, str] | None:
    name = str(pair.get("name") or "").strip()
    if not name:
        return None
    if is_ratio_pair_type(pair.get("type")) and "-" in name:
        left, right = (part.strip() for part in name.split("-", 1))
        return (left, right) if left and right else None
    return name, name


def canonical_pair_lock_key(pair_or_name: Mapping[str, Any] | str) -> str:
    name = pair_or_name.get("name") if isinstance(pair_or_name, Mapping) else pair_or_name
    name = str(name or "").strip().upper()
    left, separator, right = name.partition("-")
    if separator and left.strip() and left.strip() == right.strip():
        return left.strip()
    return name


def compact_decimal(value: Decimal | float | int) -> str:
    parsed = parse_finite_decimal(value)
    if parsed is None:
        raise ValueError("数值必须为有限数")
    text = format(parsed, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def decimal_position(percent_value: float | Decimal) -> str:
    pct = parse_finite_decimal(percent_value)
    if pct is None:
        raise ValueError("价差必须为有限数")
    fraction = pct / Decimal(100)
    return format(fraction.quantize(ASTRO_POSITION_QUANTUM, rounding=ROUND_HALF_UP), "f")


def ratio_position(
    percent_value: float | Decimal,
    *,
    regression_value: Decimal = Decimal("1"),
    rate_multiply: Decimal = Decimal("1"),
) -> tuple[str, Decimal]:
    ref = parse_positive_decimal(regression_value)
    mult = parse_positive_decimal(rate_multiply)
    if ref is None or mult is None:
        raise ValueError("regressionValue 和 rateMultiply 必须为正的有限数")
    pct = parse_finite_decimal(percent_value)
    if pct is None or not -200 < pct < 200:
        raise ValueError("FR 价差必须在 (-200%, 200%) 内")
    raw = ref * (Decimal(200) - pct) / (Decimal(200) + pct) / mult
    quantum = min(ASTRO_POSITION_QUANTUM, Decimal(10) ** (raw.adjusted() - 5))
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, raw.adjusted() - quantum.adjusted() + 2)
        quantized = raw.quantize(quantum, rounding=ROUND_HALF_UP)
    if quantized <= 0:
        raise ValueError("FR 比率换算后必须大于零")
    return format(quantized, "f"), quantum


def strict_close_position(
    open_position: str, close_position: str, *, is_ratio: bool, quantum: Decimal = ASTRO_POSITION_QUANTUM,
) -> tuple[str, bool]:
    opening = parse_finite_decimal(open_position)
    closing = parse_finite_decimal(close_position)
    if opening is None or closing is None:
        raise ValueError("开平仓阈值必须为有限数")
    if (is_ratio and closing > opening) or (not is_ratio and closing < opening):
        return close_position, False
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, opening.adjusted() - quantum.adjusted() + 2)
        adjusted = (opening + quantum if is_ratio else opening - quantum).quantize(quantum, rounding=ROUND_HALF_UP)
    return format(adjusted, "f"), True


def position_to_pct(
    position: str | int | float | Decimal, pair_type: str, *, regression_value: Any = None, rate_multiply: Any = None,
) -> float:
    if not is_ratio_pair_type(pair_type):
        parsed = parse_finite_decimal(position)
        if parsed is None:
            raise ValueError("价差阈值必须为有限数")
        return float(parsed * Decimal(100))
    value = parse_positive_decimal(position)
    ref = Decimal("1") if regression_value in (None, "") else parse_positive_decimal(regression_value)
    mult = parse_rate_multiply(rate_multiply)
    if value is None or ref is None or mult is None:
        raise ValueError("比率、regressionValue 和 rateMultiply 必须为正的有限数")
    try:
        scaled = value * mult
        pct = Decimal(200) * (ref - scaled) / (ref + scaled)
        scaled_float = float(scaled)
        pct_float = float(pct)
    except (InvalidOperation, Overflow, OverflowError) as exc:
        raise ValueError("比率换算溢出或无效") from exc
    if not (isfinite(scaled_float) and scaled_float > 0 and isfinite(pct_float)):
        raise ValueError("比率换算溢出或无效")
    return pct_float


def effective_ratio_scale(pair: dict[str, Any]) -> Decimal | None:
    if not is_ratio_pair_type(pair.get("type")):
        return Decimal("1")
    raw_ref = pair.get("regressionValue")
    ref = Decimal("1") if raw_ref in (None, "") else parse_positive_decimal(raw_ref)
    mult = parse_rate_multiply(pair.get("rateMultiply"))
    if ref is None or mult is None:
        return None
    try:
        scale = ref / mult
        scale_float = float(scale)
    except (InvalidOperation, Overflow, OverflowError):
        return None
    return scale if isfinite(scale_float) and scale_float > 0 else None

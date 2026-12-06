"""期权行情解析、开仓费用、期限结构与欧式期权估值。"""

from bisect import bisect_left
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from math import erfc, isfinite, log, sqrt
from statistics import fmean
from typing import Literal

from app.models.options_put import D, ExpiryKind

EXCHANGE_FEE_DEFAULTS: dict[str, tuple[Decimal, Decimal]] = {
    "binance": (D("0.00024"), D("0.10")),
    "okx": (D("0.0003"), D("0.125")),
}


def resolve_fee_schedule(
    exchange: str, fee_rate: Decimal | None = None, fee_cap_ratio: Decimal | None = None
) -> tuple[Decimal, Decimal]:
    rate, cap = EXCHANGE_FEE_DEFAULTS[exchange.lower()]
    return rate if fee_rate is None else fee_rate, cap if fee_cap_ratio is None else fee_cap_ratio


def parse_decimal(value) -> Decimal | None:
    try:
        n = D(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not n.is_finite() or abs(n.adjusted()) > 20 or len(n.as_tuple().digits) > 24:
        return None
    return n


def parse_positive_decimal(value) -> Decimal | None:
    n = parse_decimal(value)
    return n if n is not None and n > 0 else None


def parse_float(value) -> float | None:
    n = parse_decimal(value)
    return float(n) if n is not None else None


def parse_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    n = parse_decimal(value)
    return int(n) if n is not None and n == n.to_integral_value() else None


def parse_iv(value) -> float | None:
    n = parse_float(value)
    return n if n is not None and 0.001 < n <= 5 else None


def parse_iv_pct(value) -> float | None:
    n = parse_float(value)
    return n / 100 if n is not None and 0.1 < n <= 500 else None


def calc_open_fee(
    *,
    spot: Decimal,
    unit: Decimal,
    price_usd: Decimal,
    fee_rate: Decimal,
    fee_cap_ratio: Decimal,
    settlement_type: str = "linear",
    native_price: Decimal | None = None,
) -> tuple[Decimal, Decimal | None, bool, Decimal]:
    if not spot.is_finite() or spot <= 0 or not unit.is_finite() or unit <= 0:
        return D(0), None, False, D(0)
    with localcontext(prec=128):
        if settlement_type == "inverse":
            effective_native = (
                native_price
                if native_price is not None and native_price.is_finite() and native_price > 0
                else (price_usd / spot if price_usd.is_finite() and price_usd > 0 else None)
            )
            if effective_native is None:
                return D(0), None, False, D(0)
            gross = effective_native * unit
            nominal = fee_rate * unit
            cap = fee_cap_ratio * gross
            fee = min(nominal, cap)
            drag = fee / gross * 100 if gross else D(0)
            return fee * spot, fee, nominal > cap, drag
        if not price_usd.is_finite() or price_usd <= 0:
            return D(0), None, False, D(0)
        gross = price_usd * unit
        nominal = fee_rate * spot * unit
        cap = fee_cap_ratio * gross
        fee = min(nominal, cap)
        drag = fee / gross * 100 if gross else D(0)
        return fee, None, nominal > cap, drag


def floor_step_qty(
    budget_or_capacity: Decimal, per_unit_need: Decimal, step: Decimal,
    minimum: Decimal, maximum: Decimal,
) -> Decimal:
    if min(budget_or_capacity, per_unit_need, step, maximum) <= 0:
        return D(0)
    with localcontext(prec=128):
        qty = min(budget_or_capacity // (per_unit_need * step), maximum // step) * step
        return qty if qty >= minimum else D(0)


def round_to_tick(
    price: Decimal | None, tick: Decimal | None, *, direction: Literal["down", "up"] = "down"
) -> Decimal | None:
    if price is None or tick is None or price <= 0 or tick <= 0:
        return None
    with localcontext(prec=128):
        ticks, remainder = divmod(price, tick)
        result = (ticks + int(direction == "up" and bool(remainder))) * tick
        return result if result > 0 else None


def classify_expiry(expiry_ms: int) -> tuple[str, ExpiryKind, bool]:
    day = datetime.fromtimestamp(expiry_ms / 1000, UTC).date()
    kind: ExpiryKind = "daily"
    if day.weekday() == 4:
        kind = "weekly"
        if (day + timedelta(days=7)).month != day.month:
            kind = "quarterly" if day.month % 3 == 0 else "monthly"
    return day.isoformat(), kind, kind != "daily"


def interpolate_linear(
    points: dict[float | Decimal, list[float]], target: float | Decimal
) -> float | None:
    xs = sorted(x for x in points if points[x])
    if not xs:
        return None
    i = bisect_left(xs, target)
    if i == 0 or i == len(xs) or xs[i] == target:
        return fmean(points[xs[min(i, len(xs) - 1)]])
    lo, hi = xs[i - 1], xs[i]
    left, right = fmean(points[lo]), fmean(points[hi])
    with localcontext(prec=128):
        weight = (D(str(target)) - D(str(lo))) / (D(str(hi)) - D(str(lo)))
    return left + (right - left) * float(weight)


def interpolate_atm_iv_30d(
    terms: Iterable[tuple[float, float, bool]],
) -> tuple[float | None, bool]:
    valid = [
        (t, iv, m)
        for t, iv, m in terms
        if isfinite(t) and t > 0 and iv and isfinite(iv) and iv > 0
    ]
    if not valid:
        return None, False
    grouped: dict[float, list[tuple[float, bool]]] = {}
    for t, iv, m in valid:
        grouped.setdefault(t, []).append((iv, m))
    deduped = sorted(
        (t, fmean(iv for iv, _ in items), any(m for _, m in items))
        for t, items in grouped.items()
    )
    for t, iv, _ in deduped:
        if t == 30.0:
            return iv, False
    majors = [v for v in deduped if v[2]]
    for series in (majors, deduped):
        if not series:
            continue
        i = bisect_left(series, 30.0, key=lambda v: v[0])
        if 0 < i < len(series):
            t1, iv1, _ = series[i - 1]
            t2, iv2, _ = series[i]
            w1, w2 = iv1**2 * t1, iv2**2 * t2
            return sqrt((w1 + (w2 - w1) * (30.0 - t1) / (t2 - t1)) / 30.0), True
    candidates = [v for v in deduped if 5 <= v[0] <= 90]
    return min(candidates or deduped, key=lambda v: abs(v[0] - 30))[1], False


def bs_option_price(
    side: Literal["CALL", "PUT"], spot: float, strike: float, t_years: float, sigma: float
) -> float | None:
    if not all(map(isfinite, (spot, strike, t_years))) or spot <= 0 or strike <= 0:
        return None
    sign = 1 if side == "CALL" else -1
    intrinsic = max(0.0, sign * (spot - strike))
    if t_years <= 0:
        return intrinsic
    if not isfinite(sigma) or sigma < 0:
        return None
    vol = sigma * sqrt(t_years)
    if not isfinite(vol):
        return None
    if sigma == 0 or vol <= 1e-12:
        return intrinsic
    d1 = (log(spot) - log(strike)) / vol + vol / 2
    d2 = d1 - vol

    def cdf(x: float) -> float:
        return 0.5 * erfc(-x / sqrt(2))

    return max(0.0, sign * (spot * cdf(sign * d1) - strike * cdf(sign * d2)))

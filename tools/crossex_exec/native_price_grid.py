"""原生价格格点与跨所 tick 交集投影（纯 Decimal，零 I/O）。

覆盖：
1. FixedTickGrid：常规固定 tick_size 交易所（CEX / Aster / Lighter）；
2. HyperliquidPriceGrid：Hyperliquid 永续动态格点（最多 5 位有效数字 + 最多 6 - szDecimals 位小数，
   含正整数特例）与 Gate CrossEx tick_size 的精确交集投影。
"""
from dataclasses import dataclass
from decimal import Decimal, localcontext

from tools.fill_sim.core import common_step, dec


def _exact_prec(*values: Decimal) -> int:
    max_digits = 28
    max_span = 28
    for v in values:
        t = v.as_tuple()
        max_digits += len(t.digits) + 8
        max_span = max(max_span, abs(v.adjusted()) + abs(t.exponent) + 16)
    return max(max_digits, max_span)


def _format_decimal(value: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, _exact_prec(value))
        norm = value.normalize()
        if norm == 0:
            return "0"
        if norm == norm.to_integral_value():
            return format(norm.to_integral_value(), "f")
        return format(norm, "f")


def _check_positive_decimal(value, err="invalid_price") -> Decimal:
    if isinstance(value, bool):
        raise ValueError(err)
    d = dec(value)
    if not d.is_finite() or d <= 0:
        raise ValueError(err)
    return d


def _exact_divmod(num: Decimal, denom: Decimal):
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, _exact_prec(num, denom))
        return divmod(num, denom)


def _exact_mul(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, _exact_prec(a, b))
        return a * b


def _is_multiple(price: Decimal, step: Decimal) -> bool:
    _, rem = _exact_divmod(price, step)
    return rem == 0


class PriceGrid:
    """价格格点基类：提供合法性检验与有界内外向投影。"""

    def accept(self, price) -> bool:
        raise NotImplementedError

    def project(self, price, direction: str) -> Decimal:
        raise NotImplementedError

    def project_aggressive(self, price, side: str) -> Decimal:
        if side not in ("buy", "sell"):
            raise ValueError("invalid_side")
        return self.project(price, "up" if side == "buy" else "down")

    def project_passive(self, price, side: str) -> Decimal:
        if side not in ("buy", "sell"):
            raise ValueError("invalid_side")
        return self.project(price, "down" if side == "buy" else "up")

    def project_bounded(self, price, direction: str, *, min_price=None, max_price=None) -> Decimal:
        projected = self.project(price, direction)
        if min_price is not None and projected < _check_positive_decimal(min_price):
            raise ValueError("invalid_price")
        if max_price is not None and projected > _check_positive_decimal(max_price):
            raise ValueError("invalid_price")
        return projected

    def format_price(self, price: Decimal) -> str:
        if not self.accept(price):
            raise ValueError("invalid_price")
        return _format_decimal(dec(price))


@dataclass(frozen=True)
class FixedTickGrid(PriceGrid):
    tick_size: Decimal

    def __init__(self, tick_size):
        step = _check_positive_decimal(tick_size, err="invalid_tick")
        object.__setattr__(self, "tick_size", step)

    def accept(self, price) -> bool:
        try:
            p = _check_positive_decimal(price)
        except (ValueError, TypeError):
            return False
        return _is_multiple(p, self.tick_size)

    def project(self, price, direction: str) -> Decimal:
        if direction not in ("down", "up"):
            raise ValueError("invalid_direction")
        target = _check_positive_decimal(price)
        q, rem = _exact_divmod(target, self.tick_size)
        if direction == "up" and rem:
            q += 1
        candidate = _exact_mul(q, self.tick_size)
        direction_ok = (candidate <= target) if direction == "down" else (candidate >= target)
        if candidate <= 0 or not direction_ok or not self.accept(candidate):
            raise ValueError("invalid_price")
        return candidate


@dataclass(frozen=True)
class HyperliquidPriceGrid(PriceGrid):
    """Hyperliquid 永续价格规则 ∩ CrossEx tick_size 精确投影。

    Hyperliquid 永续价格合法当且仅当：
    1. price > 0；
    2. 为正整数（整数特例，不限有效数字位数），或同时满足：
       - 小数位数 <= 6 - sz_decimals；
       - 有效数字位数 <= 5；
    3. 与 CrossEx tick_size 取交集：price % tick_size == 0。
    """

    sz_decimals: int
    tick_size: Decimal
    max_decimals: int

    def __init__(self, sz_decimals: int, tick_size):
        if type(sz_decimals) is not int or not 0 <= sz_decimals <= 6:
            raise ValueError("invalid_sz_decimals")
        step = _check_positive_decimal(tick_size, err="invalid_tick")
        object.__setattr__(self, "sz_decimals", sz_decimals)
        object.__setattr__(self, "tick_size", step)
        object.__setattr__(self, "max_decimals", 6 - sz_decimals)

    def hl_accept(self, price) -> bool:
        try:
            p = _check_positive_decimal(price)
        except (ValueError, TypeError):
            return False
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, _exact_prec(p))
            norm = p.normalize()
        frac_digits = max(0, -norm.as_tuple().exponent)
        if frac_digits == 0:
            return True  # Hyperliquid 整数特例。
        return frac_digits <= self.max_decimals and len(norm.as_tuple().digits) <= 5

    def accept(self, price) -> bool:
        try:
            p = _check_positive_decimal(price)
        except (ValueError, TypeError):
            return False
        return _is_multiple(p, self.tick_size) and self.hl_accept(p)

    def _hl_step_for_decade(self, decade: int) -> Decimal:
        # 区间 [10^decade, 10^(decade+1)) 内，p 满足 HL 规则当且仅当 p 为该步长的整数倍。
        if decade >= 4:
            return Decimal(1)
        exp = max(decade - 4, -self.max_decimals)
        return Decimal(10) ** exp

    def _joint_step(self, decade: int) -> Decimal:
        return common_step(self._hl_step_for_decade(decade), self.tick_size)

    def project(self, price, direction: str) -> Decimal:
        if direction not in ("down", "up"):
            raise ValueError("invalid_direction")
        target = _check_positive_decimal(price)
        if self.accept(target):
            return target
        min_pos = max(self.tick_size, Decimal(10) ** (-self.max_decimals))
        if direction == "down":
            if target < min_pos:
                raise ValueError("invalid_price")
            start_decade = target.adjusted()
            min_decade = min_pos.adjusted()
            for decade in range(start_decade, min_decade - 1, -1):
                lo = Decimal(10) ** decade
                hi = Decimal(10) ** (decade + 1)
                step = self._joint_step(decade)
                if decade == start_decade:
                    q, _ = _exact_divmod(target, step)
                    cand = _exact_mul(q, step)
                else:
                    q, rem = _exact_divmod(hi, step)
                    cand = _exact_mul(q - 1 if rem == 0 else q, step)
                if cand >= lo and cand <= target and self.accept(cand):
                    return cand
            raise ValueError("invalid_price")
        # 向上投影直接从 max(target, tick_size, 10^-max_decimals) 对应数量级起步，避免任意固定步数截断。
        floor_start = max(target, min_pos)
        start_decade = floor_start.adjusted()
        for decade in range(start_decade, start_decade + 64):
            lo = Decimal(10) ** decade
            hi = Decimal(10) ** (decade + 1)
            step = self._joint_step(decade)
            floor_val = floor_start if decade == start_decade else lo
            q, rem = _exact_divmod(floor_val, step)
            cand = _exact_mul(q + (1 if rem else 0), step)
            if cand < hi and cand >= target and self.accept(cand):
                return cand
        raise ValueError("invalid_price")

"""Opening sizing in common base units, with no rounding up to meet minimums."""
from decimal import ROUND_CEILING, ROUND_FLOOR

from tools.fill_sim.core import common_step, dec, walk
from .policy import limit_price


def _quote(instruments, books, quantity):
    fills = [walk(books[0].asks, quantity=quantity), walk(books[1].bids, quantity=quantity)]
    limits = [limit_price(f['deepest'], side, i.tick) for f, side, i in zip(fills, ('buy', 'sell'), instruments)]
    return fills, limits


def _smaller_plan(instruments, books, step, quantity, fills, limits, cap_usd, edge_check):
    boundaries = {dec(0), quantity}
    for levels in (books[0].asks, books[1].bids):
        cumulative = dec(0)
        for _, volume in levels:
            cumulative += dec(volume)
            if cumulative >= quantity:
                break
            boundaries.add((cumulative // step) * step)

    # 相邻边界之间两腿限价都恒定，可直接计算该段满足交易所下限的首个步长。
    ordered = sorted(boundaries, reverse=True)
    minimum = None
    for high, low in zip(ordered, ordered[1:]):
        if high != quantity:
            fills, limits = _quote(instruments, books, high)
        lower = low + step
        upper = high
        for instrument, price in zip(instruments, map(dec, limits)):
            spec = instrument.spec
            lower = max(lower, dec(spec.min_qty), dec(spec.min_notional) / price)
            upper = min(upper, dec(spec.max_qty), cap_usd / price)
        first = (lower / step).to_integral_value(rounding=ROUND_CEILING) * step
        if first > upper:
            continue
        if high != quantity and high <= upper and edge_check(high, fills, limits):
            return high, limits
        # 档位边界已检查过，兜底只需要再检查严格位于段内的最小合规数量。
        minimum = first if first < high else None
    if minimum is not None:
        fills, limits = _quote(instruments, books, minimum)
        if edge_check(minimum, fills, limits):
            return minimum, limits
    return None


def size_plan(instruments, books, interests, config, remaining_total, now, *, hard_leg_usd=150, edge_check=None):
    if len(instruments) != 2 or len(books) != 2 or len(interests) != 2:
        raise ValueError('two_legs_required')
    valid = []
    for leg, (i, oi) in enumerate(zip(instruments, interests)):
        try:
            if (oi['unit_verified'] is True and oi['market_key'] == i.market.key
                    and 0 <= dec(now)-dec(oi['at']) <= 300 and dec(oi['usd']) >= 0):
                valid.append((leg, dec(oi['usd'])))
        except (KeyError, TypeError, ValueError):
            pass
    if not valid:
        raise ValueError('oi_missing')
    depths, prices = [], []
    for i, book, side in zip(instruments, books, ('buy', 'sell')):
        levels = book.asks if side == 'buy' else book.bids
        if not levels:
            raise ValueError('size_too_small')
        band = dec(limit_price(levels[0][0], side, i.tick))
        eligible = [(dec(p), dec(q)) for p, q in levels
                    if (dec(p) <= band if side == 'buy' else dec(p) >= band)]
        if any(p <= 0 or q < 0 for p, q in eligible):
            raise ValueError('invalid_depth')
        depths.append(sum((p*q for p, q in eligible), dec(0)))
        # Include outward tick rounding in the budget before flooring quantity.
        deepest = max((p for p, q in eligible), default=band) if side == 'buy' else min((p for p, q in eligible), default=band)
        top_sell = max(dec(levels[0][0]), dec(limit_price(levels[0][0], side, i.tick)))
        prices.append(dec(limit_price(deepest, side, i.tick)) if side == 'buy' else top_sell)
    remaining = max(dec(0), dec(remaining_total))
    cap_usd = min(dec(config['order_usd_max']), dec(hard_leg_usd), dec(150))
    constraints = dict(order_usd_max=cap_usd,
                       depth=min(depths)*dec(config['depth_fraction']),
                       oi=min(v for _, v in valid)*dec(config['oi_fraction']),
                       remaining_total=remaining*max(prices)/sum(prices))
    max_qty_cap = min(dec(i.spec.max_qty) for i in instruments)
    constraints['exchange_max'] = max_qty_cap * max(prices)
    limiting = min(constraints, key=constraints.get)
    budget = constraints[limiting]
    step = common_step(*(i.spec.qty_step for i in instruments))
    raw_qty = min(budget/max(prices), max_qty_cap)
    quantity = (raw_qty/step).to_integral_value(rounding=ROUND_FLOOR)*step
    if quantity <= 0:
        raise ValueError('size_too_small')
    fills, limits = _quote(instruments, books, quantity)
    if any(quantity * dec(p) > cap_usd for p in limits):
        quantity = (min(cap_usd / max(map(dec, limits)), max_qty_cap) / step).to_integral_value(rounding=ROUND_FLOOR) * step
        if quantity <= 0:
            raise ValueError('size_too_small')
        fills, limits = _quote(instruments, books, quantity)
    if any(quantity > dec(i.spec.max_qty) for i in instruments):
        raise ValueError('final_size_above_max')
    plan = dict(quantity=str(quantity), limits=limits, depth_usd=list(map(str, depths)),
                oi_usd=[str(next((v for leg, v in valid if leg == n), '')) or None for n in (0, 1)],
                oi_legs_used=[leg for leg, _ in valid], constraints={k: str(v) for k, v in constraints.items()},
                remaining_total_usd=str(remaining), budget_usd=str(budget), limiting=limiting)
    below_minimum = any(quantity < dec(i.spec.min_qty) or quantity*dec(p) < dec(i.spec.min_notional)
                        for i, p in zip(instruments, limits))
    if below_minimum or (edge_check is not None and not edge_check(quantity, fills, limits)):
        smaller = _smaller_plan(instruments, books, step, quantity, fills, limits, cap_usd,
                                edge_check or (lambda *_: True))
        if smaller is not None:
            q, limits = smaller
            plan.update(quantity=str(q), limits=limits, stepped_down_from=str(quantity))
        elif below_minimum:
            raise ValueError('size_too_small')
    return plan

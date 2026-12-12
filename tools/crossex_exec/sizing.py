"""按两腿共同的基础币单位定仓，数量始终向下取整。"""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext

from tools.fill_sim.core import common_step, dec, walk
from .policy import limit_price


def _passive_price(book, side, tick, *, grid=None):
    raw = dec((book.bids if side == 'buy' else book.asks)[0][0])
    if grid is not None:
        return grid.project_passive(raw, side)
    tick = dec(tick)
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, len(raw.as_tuple().digits), len(tick.as_tuple().digits),
                       raw.adjusted() - tick.as_tuple().exponent + 2)
        units, rem = divmod(raw, tick)
        if side == 'sell' and rem:
            units += 1
        return units * tick


def _instrument_grid(inst):
    return inst.price_grid() if getattr(inst, 'price_grid_kind', None) else None


def _grid_bounds(deepest, side, bps=3, max_slippage_bps=50):
    d = dec(deepest)
    cap_bps = max(dec(bps), dec(max_slippage_bps))
    if side == 'buy':
        return dict(min_price=d, max_price=d * (1 + cap_bps / 10000))
    return dict(min_price=max(dec('1e-18'), d * (1 - cap_bps / 10000)), max_price=d)


def _quote(instruments, books, quantity, active_depth_legs=(0, 1), *,
           passive_prices: dict[int, Decimal] | None = None):
    fills, limits = [], []
    for leg, (i, book, side) in enumerate(zip(instruments, books, ('buy', 'sell'))):
        grid = _instrument_grid(i)
        if leg in active_depth_legs:
            fill = walk(book.asks if side == 'buy' else book.bids, quantity=quantity)
            bounds = _grid_bounds(fill['deepest'], side) if grid is not None else {}
            limit = limit_price(fill['deepest'], side, i.tick, grid=grid, **bounds)
        else:
            if passive_prices is not None and leg in passive_prices:
                # 调用方传入的共同单位挂单价已按原生市场价格格点校验，直接按共同单位格式化避免倍率合约二次格点错判。
                price = passive_prices[leg]
                limit = format(price, 'f')
            else:
                price = _passive_price(book, side, i.tick, grid=grid)
                limit = grid.format_price(price) if grid is not None else format(price, 'f')
            fill = dict(qty=str(quantity), notional=str(quantity * price), vwap=limit,
                        deepest=limit, levels=1, slippage_bps='0')
        fills.append(fill)
        limits.append(limit)
    return fills, limits


def _smaller_plan(instruments, books, step, quantity, fills, limits, cap_usd, edge_check,
                  active_depth_legs=(0, 1), *, extra_step_levels=(), extra_quantities=(),
                  search_all_segments=False, passive_prices: dict[int, Decimal] | None = None):
    boundaries = {dec(0), quantity}
    active_levels = [books[0].asks if leg == 0 else books[1].bids for leg in active_depth_legs]
    for levels in (*active_levels, *extra_step_levels):
        cumulative = dec(0)
        for _, volume in levels:
            cumulative += dec(volume)
            if cumulative >= quantity:
                break
            boundaries.add((cumulative // step) * step)
    for candidate in extra_quantities:
        q_cand = (dec(candidate) // step) * step
        if 0 < q_cand < quantity:
            boundaries.add(q_cand)

    # 相邻边界之间两腿限价都恒定：先按降序检查各段最大合法步长，再回退检查段内最小合法步长。
    ordered = sorted(boundaries, reverse=True)
    minimums = []
    for high, low in zip(ordered, ordered[1:]):
        if high != quantity:
            fills, limits = _quote(instruments, books, high, active_depth_legs, passive_prices=passive_prices)
        lower = low + step
        upper = high
        for instrument, price in zip(instruments, map(dec, limits)):
            spec = instrument.spec
            lower = max(lower, dec(spec.min_qty), dec(spec.min_notional) / price)
            upper = min(upper, cap_usd / price)
            if spec.max_qty is not None:
                upper = min(upper, dec(spec.max_qty))
        first = (lower / step).to_integral_value(rounding=ROUND_CEILING) * step
        upper_q = (upper / step).to_integral_value(rounding=ROUND_FLOOR) * step
        if first > upper_q:
            continue
        if upper_q == high:
            if high != quantity and edge_check(high, fills, limits):
                return high, limits
        elif upper_q != quantity:
            u_fills, u_limits = _quote(instruments, books, upper_q, active_depth_legs, passive_prices=passive_prices)
            if edge_check(upper_q, u_fills, u_limits):
                return upper_q, u_limits
        if first < upper_q and first != quantity:
            minimums.append(first)
    # 存在非单调下限（如 Maker min_reduce_qty/oi_budget）时逐段回退所有段内最小量；单调双吃保留末尾最小量兜底。
    fallbacks = minimums if search_all_segments else minimums[-1:]
    for cand in fallbacks:
        f_fills, f_limits = _quote(instruments, books, cand, active_depth_legs, passive_prices=passive_prices)
        if edge_check(cand, f_fills, f_limits):
            return cand, f_limits
    return None


def size_plan(instruments, books, interests, config, remaining_total, now, *, hard_leg_usd=150,
              edge_check=None, depth_band_bps=3, active_depth_legs=(0, 1), extra_step_levels=(),
              extra_quantities=(), allow_step_down=True, search_all_segments=False, passive_prices: dict[int, Decimal] | None = None):
    if len(instruments) != 2 or len(books) != 2 or len(interests) != 2:
        raise ValueError('two_legs_required')
    if active_depth_legs not in ((0,), (1,), (0, 1)) or any(type(leg) is not int for leg in active_depth_legs):
        raise ValueError('invalid_active_legs')
    depth_band_bps = dec(depth_band_bps)
    if depth_band_bps < 0:
        raise ValueError('invalid_depth_band_bps')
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
    depths, prices, available_quantities = [], [], []
    for leg, (i, book, side) in enumerate(zip(instruments, books, ('buy', 'sell'))):
        grid = _instrument_grid(i)
        if leg not in active_depth_legs:
            resting = book.bids if side == 'buy' else book.asks
            if not resting:
                raise ValueError('size_too_small')
            raw_price, volume = map(dec, resting[0])
            if raw_price <= 0 or volume <= 0:
                raise ValueError('invalid_depth')
            price = (passive_prices[leg] if passive_prices is not None and leg in passive_prices
                     else _passive_price(book, side, i.tick, grid=grid))
            if price <= 0:
                raise ValueError('invalid_depth')
            depths.append(None)
            prices.append(price)
            continue
        levels = book.asks if side == 'buy' else book.bids
        if not levels:
            raise ValueError('size_too_small')
        levels = [(dec(p), dec(q)) for p, q in levels]
        if any(p <= 0 or q < 0 for p, q in levels):
            raise ValueError('invalid_depth')
        available_quantities.append(sum((q for _, q in levels), dec(0)))
        top = levels[0][0]
        offset = top * depth_band_bps / 10000
        raw_band = top + offset if side == 'buy' else top - offset
        eligible = [(p, q) for p, q in levels if (p <= raw_band if side == 'buy' else p >= raw_band)]
        depths.append(sum((p*q for p, q in eligible), dec(0)))
        # 先把限价向外取整计入预算，再把数量向下取整。
        if side == 'buy':
            deepest = max(p for p, _ in eligible)
            bounds = _grid_bounds(deepest, side) if grid is not None else {}
            prices.append(dec(limit_price(deepest, side, i.tick, grid=grid, **bounds)))
        else:
            bounds = _grid_bounds(top, side) if grid is not None else {}
            prices.append(max(top, dec(limit_price(top, side, i.tick, grid=grid, **bounds))))
    remaining = max(dec(0), dec(remaining_total))
    cap_usd = min(dec(config['order_usd_max']), dec(hard_leg_usd), dec(150))
    constraints = dict(order_usd_max=cap_usd,
                       depth=min(depths[leg] for leg in active_depth_legs)*dec(config['depth_fraction']),
                       oi=min(v for _, v in valid)*dec(config['oi_fraction']),
                       remaining_total=remaining*max(prices)/sum(prices))
    native_max_caps = [dec(i.spec.max_qty) for i in instruments if i.spec.max_qty is not None]
    if native_max_caps:
        max_qty_cap = min(native_max_caps)
        constraints['exchange_max'] = max_qty_cap * max(prices)
    else:
        max_qty_cap = None
    limiting = min(constraints, key=constraints.get)
    budget = constraints[limiting]
    step = common_step(*(i.spec.qty_step for i in instruments))
    book_qty_cap = min(available_quantities)
    budget_qty = budget / max(prices) if max_qty_cap is None else min(budget/max(prices), max_qty_cap)
    raw_qty = min(budget_qty, book_qty_cap)
    quantity = (raw_qty/step).to_integral_value(rounding=ROUND_FLOOR)*step
    if quantity <= 0:
        raise ValueError('size_too_small')
    fills, limits = _quote(instruments, books, quantity, active_depth_legs, passive_prices=passive_prices)
    if any(quantity * dec(p) > cap_usd for p in limits):
        quantity = (min(cap_usd / max(map(dec, limits)), quantity) / step).to_integral_value(rounding=ROUND_FLOOR) * step
        if quantity <= 0:
            raise ValueError('size_too_small')
        fills, limits = _quote(instruments, books, quantity, active_depth_legs, passive_prices=passive_prices)
    if any(i.spec.max_qty is not None and quantity > dec(i.spec.max_qty) for i in instruments):
        raise ValueError('final_size_above_max')
    plan = dict(quantity=str(quantity), limits=limits, depth_usd=[str(d) if d is not None else '0' for d in depths],
                oi_usd=[str(next((v for leg, v in valid if leg == n), '')) or None for n in (0, 1)],
                oi_legs_used=[leg for leg, _ in valid], constraints={k: str(v) for k, v in constraints.items()},
                remaining_total_usd=str(remaining), budget_usd=str(budget), limiting=limiting)
    below_minimum = any(quantity < dec(i.spec.min_qty) or quantity*dec(p) < dec(i.spec.min_notional)
                        for i, p in zip(instruments, limits))
    if below_minimum and book_qty_cap < budget_qty:
        raise ValueError('size_too_small')
    if not allow_step_down:
        if below_minimum:
            raise ValueError('size_too_small')
        return plan
    if below_minimum or (edge_check is not None and not edge_check(quantity, fills, limits)):
        smaller = _smaller_plan(instruments, books, step, quantity, fills, limits, cap_usd,
                                edge_check or (lambda *_: True), active_depth_legs,
                                extra_step_levels=extra_step_levels, extra_quantities=extra_quantities,
                                search_all_segments=search_all_segments, passive_prices=passive_prices)
        if smaller is not None:
            q, limits = smaller
            plan.update(quantity=str(q), limits=limits, stepped_down_from=str(quantity))
        elif below_minimum:
            raise ValueError('size_too_small')
    return plan

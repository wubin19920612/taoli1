"""双方向挂单报价、盘口撤单条件和预留对冲的单笔授权。"""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from typing import TypedDict

from tools.fill_sim.core import common_step, day, dec, walk
from .admission import book_dict, book_time
from .adapters import validate_intent
from .external_accounting import history_index
from .external import route_symbol
from .inventory import leg_inventory, replay_pair_cashflows
from .policy import (Instrument, UNBOUNDED_MAX_SIZE_VENUES, _convergence_fraction,
                     _review_funding_cost, reduction_limit_price, validate_spec)
from .position_values import key_currency, usd_value
from .ownership import journal_positions, program_contracts
from .program_accounting import funding_view, program_floating
from .program_funding import allocate_funding
from .program_risk import journal_fingerprint, require_program_proof
from .settlement_policy import open_buffer_seconds
from .settings import check_dex_open_switches, risk_settings, volume_floor
from .sizing import size_plan


REDUCTION_BPS = (5, 15, 30)


class MakerReservation(TypedDict, total=False):
    """价格及数量默认使用共同单位，两组带原生语义的逐腿数组用于敞口核算。"""
    maker_leg: int
    hedge_leg: int
    quantity: str
    maker_price: str
    hedge_limit_price: str
    hedge_emergency_limit_price: str
    hedge_max_usd: str
    maker_fee_rate: str
    hedge_fee_rate: str
    reserved_leg_native_qty: list[str]
    reserved_upper_price: list[str]


class MakerQuote(TypedDict):
    maker_leg: int
    hedge_leg: int
    quantity: str
    maker_price: str
    maker_price_bound: str
    hedge_limit_price: str
    limits: list[str]
    baseline_bps: str
    excess_bps: str
    net_bps: str
    target_net_bps: str
    fee_bps: str
    funding_cost_bps: str
    min_hedgeable_qty: str
    min_reduce_qty: str
    hedge_depth_usd: str
    hedge_depth_mult: str
    reservation: MakerReservation
    sizing: dict
    open_interests: list


class _AnchorEvidence(TypedDict, total=False):
    pair_cash_lower: str
    program_upnl: str
    anchor_delta: str


class Permit(_AnchorEvidence):
    cid: str
    pair_id: str
    path: str
    snapshot_version: int
    proof_snapshot_version: int
    unhedged_gap: str
    quantity: str
    price: str
    hedge_pnl_lower: str
    worst_daily: str
    worst_total: str


def _round(value, step, rounding, *, allow_zero=False):
    value, step = dec(value), dec(step)
    if step <= 0 or value < 0 or (not value and not allow_zero):
        raise ValueError('invalid_price_or_step')
    # 用整除及精确余数判定边界，避免先舍入商导致差一个刻度。
    with localcontext() as context:
        context.prec = max(context.prec, len(value.as_tuple().digits), len(step.as_tuple().digits),
                           value.adjusted() - step.as_tuple().exponent + 2)
        units, remainder = divmod(value, step)
        if remainder and rounding == ROUND_CEILING:
            units += 1
        return units * step


def floor_tick(price, tick) -> Decimal:
    return _round(price, tick, ROUND_FLOOR)


def ceil_tick(price, tick) -> Decimal:
    return _round(price, tick, ROUND_CEILING)


def ceil_step(qty, step) -> Decimal:
    return _round(qty, step, ROUND_CEILING, allow_zero=True)


def floor_step(qty, step) -> Decimal:
    return _round(qty, step, ROUND_FLOOR, allow_zero=True)


def _levels(rows, *, bids):
    levels = [(dec(p), dec(q)) for p, q in rows]
    if (not levels or any(min(p, q) <= 0 for p, q in levels)
            or any((a <= b if bids else a >= b) for (a, _), (b, _) in zip(levels, levels[1:]))):
        raise ValueError('invalid_depth')
    return levels


def _reserved_edge(m, price, hedge, fees, maker_rate, funding, baseline, values, now):
    h = 1 - m
    fees = tuple(map(dec, fees))
    minimum = dec(values['min_excess_bps'])
    target = dec(values.get('min_target_net_bps', 5))
    frac = _convergence_fraction(values.get('convergence_fraction', .5))
    buy, sell = (hedge, price) if m else (price, hedge)
    fee = ((price * maker_rate + hedge * fees[h] + buy * fees[0] + sell * fees[1]) * 10000 / buy)
    carry = _review_funding_cost(funding, now, values.get('funding_stress_seconds', -1),
                                 [dict(notional=buy), dict(notional=sell)])
    cost = fee + carry
    excess = (sell / buy - 1) * 10000 - baseline
    required = max(minimum + cost, (target + cost) / frac)
    return fee, carry, excess, required


def _hedge_price_allowed(reservation, order_price_common) -> bool:
    h = reservation['hedge_leg']
    limit = dec(reservation['hedge_limit_price'])
    if 'hedge_emergency_limit_price' not in reservation:
        return order_price_common == limit
    emerg = dec(reservation['hedge_emergency_limit_price'])
    if h == 0:
        return limit <= order_price_common <= emerg
    return emerg <= order_price_common <= limit


def select_hedge_price(reservation, pair, hedge_book, maker_book, quantity, instruments, fees, now,
                       max_book_age_seconds, *, maker_fill_price=None) -> tuple[Decimal | None, str | None]:
    """Maker 成交后选择对冲限价：原限价内优先直走原限价；越过原限价时在预留紧急带内比较对冲与强平成本。"""
    h = reservation['hedge_leg']
    m = reservation['maker_leg']
    limit = dec(reservation['hedge_limit_price'])
    qty = dec(quantity)
    try:
        book = book_dict(hedge_book)
        if not all(0 <= dec(now) - t <= dec(max_book_age_seconds)
                   for t in (dec(book['received_at']), book_time(book))):
            return None, 'maker_hedge_book_stale'
        levels = _levels(book['bids' if h else 'asks'], bids=bool(h))
        fill = walk(levels, quantity=qty)
        if dec(fill['qty']) != qty:
            return None, 'maker_adverse_book'
        deepest = dec(fill['deepest'])
        vwap_h = dec(fill['vwap'])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None, 'maker_adverse_book'
    if (deepest >= limit if h else deepest <= limit):
        return limit, None
    if 'hedge_emergency_limit_price' not in reservation:
        return None, 'maker_adverse_book'
    emerg = dec(reservation['hedge_emergency_limit_price'])
    if (deepest < emerg if h else deepest > emerg):
        return None, 'maker_adverse_book'
    if maker_fill_price is None or isinstance(maker_fill_price, bool):
        return None, 'hedge_worse_than_reduce'
    try:
        p_m = dec(maker_fill_price)
    except (TypeError, ValueError, ArithmeticError):
        return None, 'hedge_worse_than_reduce'
    if not p_m.is_finite() or p_m <= 0:
        return None, 'hedge_worse_than_reduce'
    baseline = dec(pair.get('baseline_at_open', 0))
    f_h = dec(fees[h]) * 10000
    f_close = (dec(fees[0]) + dec(fees[1])) * 10000
    f_m = dec(fees[m]) * 10000

    def _hedge_loss(px):
        s = (p_m / px - 1) * 10000 if m == 1 else (px / p_m - 1) * 10000
        return max(dec(0), baseline + f_h + f_close - s)

    loss_reduce = None
    if maker_book is not None:
        try:
            m_book = book_dict(maker_book)
            if all(0 <= dec(now) - t <= dec(max_book_age_seconds)
                   for t in (dec(m_book['received_at']), book_time(m_book))):
                m_levels = _levels(m_book['asks' if m == 1 else 'bids'], bids=(m == 0))
                m_fill = walk(m_levels, quantity=qty)
                if dec(m_fill['qty']) == qty:
                    v_r = dec(m_fill['vwap'])
                    slip = ((v_r / p_m - 1) * 10000 if m == 1 else (1 - v_r / p_m) * 10000)
                    loss_reduce = max(dec(0), slip) + dec(REDUCTION_BPS[0]) + f_m
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            loss_reduce = None
    if loss_reduce is None:
        return None, 'hedge_worse_than_reduce'
    if loss_reduce <= 0 or _hedge_loss(vwap_h) >= loss_reduce:
        return None, 'hedge_worse_than_reduce'

    common_h = instruments[h].common()
    tick_h = dec(common_h.tick)
    max_notional = min(dec(reservation['hedge_max_usd']), dec(150))
    cfg_vals = (pair.get('config_at_open') or {}).get('values')
    if isinstance(cfg_vals, dict) and 'order_usd_max' in cfg_vals:
        max_notional = min(max_notional, dec(cfg_vals['order_usd_max']))
    min_notional = dec(instruments[h].spec.min_notional)
    if max_notional <= 0 or min_notional > max_notional:
        return None, 'maker_adverse_book'
    notional_ceil = floor_tick(max_notional / qty, tick_h)
    notional_floor = ceil_tick(min_notional / qty, tick_h)

    s_min = baseline + f_h + f_close - loss_reduce
    denom = dec(1) + s_min / 10000
    cushion = max(dec(8) / 10000, 2 * tick_h / deepest)
    if h == 0:
        low = max(limit, ceil_tick(deepest, tick_h))
        if denom > 0:
            p_indiff = p_m / denom
            t_ceil = floor_tick(p_indiff, tick_h)
            if t_ceil >= p_indiff:
                t_ceil -= tick_h
            indiff_high = min(emerg, t_ceil)
        else:
            indiff_high = emerg
        if low <= 0 or low > indiff_high:
            return None, 'hedge_worse_than_reduce'
        low = max(low, notional_floor)
        high = min(indiff_high, notional_ceil)
        if low > high:
            return None, 'maker_adverse_book'
        cand = ceil_tick(deepest * (1 + cushion), tick_h)
        target_px = min(high, max(low, cand))
    else:
        high = min(limit, floor_tick(deepest, tick_h))
        if denom <= 0:
            t_floor = tick_h
        else:
            p_indiff = p_m * denom
            t_floor = ceil_tick(p_indiff, tick_h)
            if t_floor <= p_indiff:
                t_floor += tick_h
        indiff_low = max(emerg, t_floor)
        if high <= 0 or indiff_low > high:
            return None, 'hedge_worse_than_reduce'
        low = max(indiff_low, notional_floor)
        high = min(high, notional_ceil)
        if low > high:
            return None, 'maker_adverse_book'
        raw_cand = deepest * (1 - cushion)
        cand = floor_tick(raw_cand, tick_h) if raw_cand > 0 else low
        target_px = max(low, min(high, cand))

    if target_px <= 0 or not _hedge_price_allowed(reservation, target_px):
        return None, 'maker_adverse_book'
    if (target_px > deepest if h else target_px < deepest):
        return None, 'maker_adverse_book'
    if _hedge_loss(target_px) >= loss_reduce:
        return None, 'hedge_worse_than_reduce'
    native_qty = qty / instruments[h].multiplier
    native_px = target_px * instruments[h].multiplier
    if not (min_notional <= native_qty * native_px <= max_notional):
        return None, 'maker_adverse_book'
    return target_px, 'emergency_hedge'


def release_edge(reservation, books, order, instruments, fees, maker_rate, funding, baseline, values, limits, now):
    m, h = reservation['maker_leg'], reservation['hedge_leg']
    price, hedge = dec(reservation['maker_price']), dec(reservation['hedge_limit_price'])
    leg = order['leg']
    quantity = dec(order['quantity']) * instruments[leg].multiplier
    posting = order['role'] == 'maker_open'
    order_price_common = dec(order['price']) / instruments[leg].multiplier
    price_ok = (order_price_common == price) if posting else _hedge_price_allowed(reservation, order_price_common)
    if (leg != (m if posting else h) or not price_ok
            or not 0 < quantity <= dec(reservation['quantity']) or posting and quantity != dec(reservation['quantity'])):
        raise ValueError('maker_reservation_changed')
    book_reservation = reservation if posting else dict(reservation, hedge_limit_price=str(order_price_common))
    require_reserved_book(book_reservation, books[h], quantity, now, limits.book_age_seconds)
    if posting:
        if (price <= dec(books[m].bids[0][0]) if m else price >= dec(books[m].asks[0][0])):
            raise ValueError('maker_would_cross')
        levels = _levels(books[h].bids if h else books[h].asks, bids=bool(h))
        depth = sum(p * q for p, q in levels if (p >= hedge if h else p <= hedge))
        if depth < dec(values.get('maker_min_hedge_depth_mult', 3)) * quantity * levels[0][0]:
            raise ValueError('maker_adverse_book')
    if (any(not 0 <= dec(f) < dec('.02') for f in fees) or not 0 <= maker_rate < dec('.02')
            or any(not row['history_ok'] or not 0 <= now-row['captured_at'] <= 300
                   or dec(row['next'])-dec(now) < open_buffer_seconds(row)
                   or max(abs(dec(row['rate'])), dec(row['max_abs_24h'])) > dec('.005') for row in funding)):
        raise ValueError('open_gate_changed')
    limits.funding(funding)
    _, _, excess, required = _reserved_edge(m, price, hedge, fees, maker_rate, funding, baseline, values, now)
    if excess < required:
        raise ValueError('review_rejected')
    return excess


def _candidate(m, instruments, common, books, fees, maker_rate, funding, baseline,
               values, available, leg_cap, interests, now, gaps, *, parsed_books=None):
    h = 1 - m
    steps = [i.spec.qty_step for i in common]
    step = common_step(*steps)
    if parsed_books is not None:
        m_bids, m_asks = parsed_books[m]
        bid, ask = m_bids[0][0], m_asks[0][0]
    else:
        bid, ask = dec(books[m].bids[0][0]), dec(books[m].asks[0][0])
    price = ceil_tick(ask, common[m].tick) if m else floor_tick(bid, common[m].tick)
    if not (price > bid > 0 if m else 0 < price < ask):
        return None
    if parsed_books is not None:
        levels = parsed_books[h][0] if h else parsed_books[h][1]
    else:
        levels = books[h].bids if h else books[h].asks
        levels = [(dec(p), dec(q)) for p, q in levels]
    ref = levels[0][0]
    buffer = dec(values.get('maker_hedge_buffer_bps', 3))
    exit_levels = books[0].bids if m == 0 else books[1].asks
    exit_bps = max(buffer, dec(max(REDUCTION_BPS)))
    depth_mult = dec(values.get('maker_min_hedge_depth_mult', 3))
    cap = min(dec(values['order_usd_max']), dec(leg_cap), dec(150))
    maker_cap = min(cap, dec(values.get('maker_order_usd_max', 15)))
    frac = _convergence_fraction(values.get('convergence_fraction', .5))
    minimum, target = dec(values['min_excess_bps']), dec(values.get('min_target_net_bps', 5))
    if not 1 <= buffer <= 15 or not 2 <= depth_mult <= 10:
        raise ValueError('invalid_config')

    def pricing(deepest):
        hedge = (floor_tick(deepest * (1 - buffer / 10000), common[h].tick) if h else
                 ceil_tick(deepest * (1 + buffer / 10000), common[h].tick))
        if hedge <= 0:
            raise ValueError('invalid_price')
        fee, carry, excess, required = _reserved_edge(m, price, hedge, fees, maker_rate, funding, baseline, values, now)
        rho = 1 + (baseline + required) / 10000
        bound = ceil_tick(hedge * rho, common[m].tick) if m else floor_tick(hedge / rho, common[m].tick)
        return hedge, fee, carry, excess, required - excess, bound

    hedge0, fee0, carry0, excess0, gap0, _ = pricing(ref)
    gaps.append(gap0)
    buy0, sell0 = (hedge0, price) if m else (price, hedge0)
    var_fee = (maker_rate + fees[1]) if m else (2 * fees[1])
    monotone = (maker_cap >= 0 and abs(baseline) <= 100000
                and carry0 * buy0 < (frac - var_fee) * 9999 * sell0)
    eps = dec('1e-9')
    if monotone and (gap0 > eps or excess0 - fee0 - carry0 < minimum - eps
                     or excess0 * frac - fee0 - carry0 < target - eps):
        # 顶档零滑点下仍无盈利空间时跳过 size_plan，同时保留相同的 OI 与参数校验异常语义。
        valid_oi = False
        for inst_leg, oi in zip(common, interests):
            try:
                if (oi['unit_verified'] is True and oi['market_key'] == inst_leg.market.key
                        and 0 <= dec(now) - dec(oi['at']) <= 300 and dec(oi['usd']) >= 0):
                    valid_oi = True
                    break
            except (KeyError, TypeError, ValueError):
                pass
        if not valid_oi:
            raise ValueError('oi_missing')
        dec(available)
        dec(values['depth_fraction'])
        dec(values['oi_fraction'])
        return None
    def evaluate(q, fills, _limits):
        if dec(fills[h]['qty']) != q:
            return None
        hedge, fee, carry, excess, gap, bound = pricing(dec(fills[h]['deepest']))
        net = excess - fee - carry
        target_net = excess * frac - fee - carry
        if gap > 0 or net < minimum or target_net < target or (price < bound if m else price > bound):
            return None
        depth = sum((p * qty for p, qty in levels if (p >= hedge if h else p <= hedge)), dec(0))
        if depth < depth_mult * q * ref:
            return None
        # 买入减空取对齐 tick 后的卖挂限价作名义额下界，卖出减多取吃满数量后的保护卖价。
        deepest = walk(exit_levels, quantity=q)['deepest']
        m_grid = common[m].price_grid() if getattr(common[m], 'price_grid_kind', None) else None
        exit_price = price if m else dec(reduction_limit_price(deepest, 'sell', common[m].tick, exit_bps, grid=m_grid))
        def min_quantity(leg, at_price, increment):
            spec = common[leg].spec
            return ceil_step(max(dec(spec.min_qty), dec(spec.min_notional) / at_price), increment)

        emerg_bps = dec(max(REDUCTION_BPS))
        tick_h = dec(common[h].tick)
        if h == 0:
            emerg_hedge = max(ceil_tick(hedge * (1 + emerg_bps / 10000), tick_h), hedge + tick_h)
            hedge_upper = emerg_hedge
            min_hedge = min_quantity(h, hedge, step)
        else:
            raw_emerg = floor_tick(hedge * (1 - emerg_bps / 10000), tick_h)
            stepped = hedge - tick_h
            emerg_hedge = min(raw_emerg, stepped) if stepped > 0 else raw_emerg
            if emerg_hedge <= 0:
                emerg_hedge = hedge
            hedge_upper = hedge
            min_hedge = min_quantity(h, emerg_hedge, step)
        min_reduce = min_quantity(m, exit_price, steps[m])
        buy_limit, sell_limit = (hedge, price) if m else (price, hedge)
        buy_upper = hedge_upper if m else buy_limit
        upper = [buy_upper, max(sell_limit, dec(books[1].asks[0][0]))]
        if (q < max(min_hedge, min_reduce, min_quantity(m, price, steps[m]))
                or q * price > maker_cap or q * hedge_upper > cap or q * sum(upper) > available):
            return None
        reservation = dict(maker_leg=m, hedge_leg=h, quantity=str(q), maker_price=str(price),
                           hedge_limit_price=str(hedge), hedge_emergency_limit_price=str(emerg_hedge),
                           hedge_max_usd=str(q * hedge_upper),
                           maker_fee_rate=str(maker_rate), hedge_fee_rate=str(fees[h]),
                           reserved_leg_native_qty=[str(q / i.multiplier) for i in instruments],
                           reserved_upper_price=[str(p * i.multiplier) for p, i in zip(upper, instruments)])
        return dict(maker_leg=m, hedge_leg=h, quantity=str(q), maker_price=str(price),
                    limits=[str(buy_limit), str(sell_limit)],
                    hedge_limit_price=str(hedge), maker_price_bound=str(bound), excess_bps=str(excess),
                    net_bps=str(net), target_net_bps=str(target_net), fee_bps=str(fee),
                    funding_cost_bps=str(carry), baseline_bps=str(baseline), min_hedgeable_qty=str(min_hedge),
                    min_reduce_qty=str(min_reduce), hedge_depth_usd=str(depth),
                    hedge_depth_mult=str(depth / (q * ref)), reservation=reservation)

    accepted = {}
    def edge_check(q, fills, limits):
        try:
            result = evaluate(q, fills, limits)
        except ValueError as error:
            if str(error) != 'too_thin':
                raise
            result = None
        if result is not None:
            accepted[q] = result
        return result is not None

    # 先按挂单价限制最大合法数量，再由对冲盘口和逐档收益决定最终数量。
    sizing_instruments = list(common)
    maker_spec = common[m].spec
    maker_cap_qty = floor_step(maker_cap / price, step)
    max_qty = maker_cap_qty if maker_spec.max_qty is None else min(dec(maker_spec.max_qty), maker_cap_qty)
    sizing_instruments[m] = replace(common[m], spec=replace(maker_spec, max_qty=str(max_qty)))
    extra_q = []
    hedge_cum = dec(0)
    for p_lvl, q_lvl in levels:
        hedge_cum += p_lvl * q_lvl
        extra_q.append(floor_step(hedge_cum / (depth_mult * ref), step))
    m_grid = common[m].price_grid() if getattr(common[m], 'price_grid_kind', None) else None
    for ex_p, _ in exit_levels:
        ex_price = price if m else dec(reduction_limit_price(ex_p, 'sell', common[m].tick, exit_bps, grid=m_grid))
        min_red = ceil_step(max(dec(maker_spec.min_qty), dec(maker_spec.min_notional) / ex_price), steps[m])
        extra_q.append(ceil_step(min_red, step))
    config = dict(values, order_usd_max=maker_cap)
    plan = size_plan(sizing_instruments, books, interests, config, available, now,
                     hard_leg_usd=leg_cap, edge_check=edge_check,
                     depth_band_bps=max(dec(3), buffer), active_depth_legs=(h,),
                     extra_step_levels=(exit_levels,), extra_quantities=extra_q)
    # 首版估量器在所有阶梯都不合格时仍可能返回原计划，只接受回调已验证的数量。
    quote = accepted.get(dec(plan['quantity']))
    if quote:
        quote.update(sizing=plan, open_interests=deepcopy(interests))
    return quote


def quote_maker(instruments, books, taker_fees, maker_fees, funding, turnovers,
                baseline_bps, values, available_usd, leg_cap_usd, open_interests, now) -> MakerQuote:
    """在同一份共同单位盘口上按目标净收益、对冲深度倍数依次选腿。"""
    if any(len(rows) != 2 for rows in (instruments, books, taker_fees, funding, turnovers, open_interests)):
        raise ValueError('two_legs_required')
    common = [i.common() for i in instruments]
    fees = list(map(dec, taker_fees))
    if common[0].base != common[1].base or instruments[0].market.exchange == instruments[1].market.exchange:
        raise ValueError('identity_mismatch')
    check_dex_open_switches(instruments, values, maker_open=True)
    parsed_books = []
    for i, book, volume, rate, schedule in zip(instruments, books, turnovers, fees, funding):
        is_dex = i.market.exchange in UNBOUNDED_MAX_SIZE_VENUES
        validate_spec(i.spec, i.market, allow_usdc=is_dex, allow_unbounded_max_qty=is_dex)
        if i.market.market_type != 'future' or not 0 <= rate < dec('.02'):
            raise ValueError('fee_or_market_invalid')
        try:
            floor = volume_floor(i.market.exchange, values)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            raise ValueError('volume_too_low') from None
        if isinstance(volume, bool) or not dec(volume).is_finite() or dec(volume) < floor:
            raise ValueError('volume_too_low')
        if not all(0 <= dec(now) - at <= dec(values.get('max_book_age_seconds', 1))
                   for at in (dec(book.received_at), book_time(book))):
            raise ValueError('stale_book')
        if (not schedule or not schedule.get('history_ok') or not 0 <= dec(now)-dec(schedule['captured_at']) <= 300
                or dec(schedule['next']) - dec(now) < open_buffer_seconds(schedule) or dec(schedule['interval']) <= 0):
            raise ValueError('funding_unknown_or_near')
        if max(abs(dec(schedule['rate'])), dec(schedule['max_abs_24h'])) > dec('.005'):
            raise ValueError('funding_blacklist')
        bids, asks = _levels(book.bids, bids=True), _levels(book.asks, bids=False)
        if bids[0][0] > asks[0][0]:
            raise ValueError('invalid_depth')
        parsed_books.append((bids, asks))
    quotes, gaps = [], []
    for leg, inst in enumerate(instruments):
        if inst.market.key not in maker_fees:
            continue
        rate = dec(maker_fees[inst.market.key])
        try:
            quote = _candidate(leg, instruments, common, books, fees, max(dec(0), rate), funding,
                               dec(baseline_bps), values, dec(available_usd), dec(leg_cap_usd),
                               open_interests, now, gaps, parsed_books=parsed_books)
        except ValueError as error:
            if str(error) not in ('size_too_small', 'too_thin', 'invalid_price'):
                raise
            continue
        if quote:
            quotes.append(quote)
    if not quotes:
        error = ValueError('review_rejected')
        error.top_gap_bps = min(gaps, default=Decimal('Infinity'))
        raise error
    return max(quotes, key=lambda q: (dec(q['target_net_bps']), dec(q['hedge_depth_mult'])))


def check_resting_hedge_book(pair_reservation, hedge_book, remaining_qty, now, max_book_age_seconds) -> tuple[bool, str | None]:
    """同时验证本地收包、交易所时间和剩余量的最深成交档。"""
    try:
        book = book_dict(hedge_book)
        if not all(0 <= dec(now) - t <= dec(max_book_age_seconds)
                   for t in (dec(book['received_at']), book_time(book))):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        return False, 'maker_hedge_book_stale'
    try:
        h, limit = pair_reservation['hedge_leg'], dec(pair_reservation['hedge_limit_price'])
        if type(h) is not int or h not in (0, 1) or limit <= 0:
            raise ValueError
        levels = _levels(book['bids' if h else 'asks'], bids=bool(h))
        fill = walk(levels, quantity=remaining_qty)
        deepest = dec(fill['deepest'])
        if dec(fill['qty']) != dec(remaining_qty) or (deepest < limit if h else deepest > limit):
            raise ValueError
    except (IndexError, KeyError, TypeError, ValueError):
        return False, 'maker_adverse_book'
    return True, None


def require_reserved_book(reservation, book, quantity, now, age):
    ok, reason = check_resting_hedge_book(reservation, book, quantity, now, age)
    if not ok:
        raise ValueError(reason)


def _terminal_entries(store, pair, intent, reservation):
    """以权威终态数量锁定缺口，成交明细未归集时预扣冻结费率上界。"""
    rows = []
    for order in store.iter_orders(pair_id=pair['id'], exclude_states=('SHADOW', 'UNSENT')):
        if order['cid'] == intent['cid']:
            fields = ('pair_id', 'leg', 'instrument', 'side', 'position_side', 'quantity', 'price', 'role',
                      'reduce_only', 'time_in_force')
            if (order['state'] != 'INTENT' or dec(order.get('filled', 0)) != 0
                    or any(order.get(k) != intent.get(k) for k in fields)):
                raise ValueError('reserved_hedge_cid_conflict')
            continue
        leg = order['leg']
        if (type(leg) is not int or leg not in (0, 1) or order.get('reduce_only') is not False
                or order['instrument'] != pair['instruments'][leg]
                or order['position_side'] != ('long', 'short')[leg] or order['side'] != ('buy', 'sell')[leg]
                or order['state'] not in ('REJECTED', 'TERMINAL')):
            raise ValueError('reserved_hedge_unconfirmed')
        qty = dec(order['filled'])
        if not 0 <= qty <= dec(order['quantity']):
            raise ValueError('reserved_hedge_unconfirmed')
        if qty:
            price = dec(order.get('vwap') or order.get('average_price'))
            if price <= 0:
                raise ValueError('program_entry_unverifiable')
            order = dict(order, vwap=str(price))
        if order.get('accounting_pending'):
            rate = dec(reservation['hedge_fee_rate' if leg == reservation['hedge_leg'] else 'maker_fee_rate'])
            if rate < 0:
                raise ValueError('invalid_open_fee')
            fee = qty * dec(order['vwap']) * rate if qty else dec(0)
            order = dict(order, fee=str(max(fee, dec(order.get('fee') or 0))), fills_detail=None)
        else:
            dec(order['fee'])
        rows.append(order)
    return rows


def _hedge_terms(store, pair, intent, snapshot, now):
    validate_intent(intent)
    reservation = pair['maker_reservation']
    h = reservation['hedge_leg']
    if (type(h) is not int or h not in (0, 1) or reservation['maker_leg'] != 1-h
            or type(intent.get('leg')) is not int or intent['leg'] != h or intent.get('pair_id') != pair['id']
            or intent['instrument'] != pair['instruments'][h] or intent.get('role') != 'hedge_open'
            or intent['reduce_only'] is not False or intent['side'] != ('buy', 'sell')[h]
            or intent['position_side'] != ('long', 'short')[h]
            or intent.get('time_in_force', 'IOC') not in ('IOC', 'ioc')):
        raise ValueError('reserved_hedge_identity')
    instruments = [Instrument.load(i) for i in pair['instruments']]
    inst = instruments[h]
    qty, price = dec(intent['quantity']), dec(intent['price'])
    effective_limit = price / inst.multiplier
    price_ok = (inst.price_grid().accept(price) if getattr(inst, 'price_grid_kind', None)
                else floor_tick(price, inst.tick) == price)
    qty_in_max = inst.spec.max_qty is None or qty <= dec(inst.spec.max_qty)
    if (not _hedge_price_allowed(reservation, effective_limit) or not price_ok
            or floor_step(qty, inst.spec.qty_step) != qty or qty < dec(inst.spec.min_qty) or not qty_in_max
            or not dec(inst.spec.min_notional) <= qty * price <= dec(reservation['hedge_max_usd'])):
        raise ValueError('reserved_hedge_limit')
    existing = store.order(intent['cid'])
    if existing and (existing['pair_id'] != pair['id'] or existing['state'] != 'INTENT'):
        raise ValueError('reserved_hedge_cid_conflict')
    rows = _terminal_entries(store, pair, intent, reservation)
    maker = leg_inventory(rows, 1-h)
    hedged = leg_inventory(rows, h)['native_qty']
    gap = maker['native_qty'] * instruments[1-h].multiplier - hedged * inst.multiplier
    if qty * inst.multiplier > gap or qty + hedged > dec(reservation['reserved_leg_native_qty'][h]):
        raise ValueError('reserved_hedge_gap')
    entry = maker['avg_entry_native'] / instruments[1-h].multiplier
    spread = (effective_limit - entry) * (1 if h else -1)
    rate = dec(reservation['hedge_fee_rate'])
    if not 0 <= rate < dec('.02'):
        raise ValueError('invalid_open_fee')
    # 盈利价差不增加停损空间，手续费使用冻结的卖盘估值上界或保护买价。
    fee = qty * max(price, dec(reservation['reserved_upper_price'][h])) * rate
    others = [o for o in store.iter_orders(exclude_states=('SHADOW', 'UNSENT')) if o['pair_id'] != pair['id']]
    other_positions = journal_positions(_OrderView(others))
    if any(dec(snapshot['positions'].get(k, 0)) < q for k, q in other_positions.items()):
        raise ValueError('program_position_mismatch')
    marks = _pair_marks(rows, snapshot, other_positions)
    key, seen, mark, seen_pnl = marks[1-h]
    multiplier = instruments[1-h].multiplier
    locked = qty * inst.multiplier
    if gap > locked and mark is None:
        raise ValueError('program_position_mark_unknown')
    mark_spread = (mark / multiplier - entry) * (1 if h else -1) if mark is not None else dec(0)
    adverse = min(dec(0), mark_spread)
    # 已对冲数量优先分配快照已见量。缺口只补提尚未入账的浮亏和保护价更差的差额。
    seen_gap = max(dec(0), seen * multiplier - hedged * inst.multiplier)
    loss = (gap - seen_gap) * adverse + locked * (min(adverse, spread) - adverse)
    if 0 < seen < maker['native_qty']:
        # 快照内成本改善时，后续分笔可能更差。未见缺口仍须覆盖它自己的浮亏。
        direction = 1 if h else -1
        blended_pnl = (mark - maker['avg_entry_native']) * direction
        if seen_pnl > seen * blended_pnl:
            unseen = (maker['native_qty'] - seen) * multiplier
            unseen_mark = (maker['native_qty'] * blended_pnl - seen_pnl) / unseen
            price_drop = (effective_limit - mark / multiplier) * direction
            loss = min(loss, (gap - seen_gap) * min(dec(0), unseen_mark) + locked * min(dec(0), price_drop))
    fx = snapshot.get('external_fx', {})
    worst = usd_value(loss, key_currency(key), fx, now, upper=False)
    worst += usd_value(-fee, key_currency('|'.join((*route_symbol(intent['instrument']), intent['position_side']))),
                       fx, now, upper=False)
    return rows, gap, worst, others, marks


def _filled_by(row, captured):
    """取快照前已确认的累计成交和逐笔成交下界，兼容只有末次观测的旧订单。"""
    details = row.get('fills_detail') or []
    known = sum((dec(d['qty']) for d in details if dec(d['ts_ms']) <= captured * 1000), dec(0))
    for at, qty in row.get('prior_fill_observations', []):
        if dec(at) <= captured:
            known = max(known, dec(qty))
    observed = row.get('fill_observed_at')
    if ((observed is not None and dec(observed) <= captured)
            or row.get('fill_ms') is not None and dec(row['fill_ms']) <= captured * 1000
            or observed is None and not details and row.get('fill_ms') is None):
        return dec(row['filled'])
    return known


def _pair_marks(rows, snapshot, other_positions):
    marks = {}
    for leg in (0, 1):
        entries = [o for o in rows if o['leg'] == leg and dec(o['filled'])]
        if not entries:
            continue
        inventory = leg_inventory(entries, leg)
        key = '|'.join((*route_symbol(entries[0]['instrument']), entries[0]['position_side']))
        remote = dec(snapshot['positions'].get(key, 0))
        seen = min(inventory['native_qty'], max(dec(0), remote - other_positions.get(key, dec(0))))
        if seen < sum(_filled_by(o, dec(snapshot['captured_at'])) for o in entries):
            raise ValueError('program_position_mismatch')
        mark = None
        if remote:
            mark = dec(snapshot['notionals'].get(key, 0)) / remote
            if mark <= 0:
                raise ValueError('program_position_mark_unknown')
        entry = inventory['avg_entry_native']
        if 0 < seen < inventory['native_qty']:
            if all(o.get('fills_detail') and not o.get('accounting_pending') for o in entries):
                before = leg_inventory(entries, leg, cutoff_ms=dec(snapshot['captured_at']) * 1000)
                if before['native_qty'] != seen:
                    raise ValueError('reserved_hedge_unverifiable')
                entry = before['avg_entry_native']
            else:
                # 无分笔时，只有同一挂单限价且均按限价成交，才能确定快照内的成本。
                if not all(o.get('time_in_force') == 'POC' and
                           dec(o.get('vwap') or o.get('average_price')) == dec(o['price']) == entry
                           for o in entries):
                    raise ValueError('reserved_hedge_unverifiable')
        pnl = seen * (mark - entry) * (1 if leg == 0 else -1) if seen else dec(0)
        marks[leg] = (key, seen, mark, pnl)
    return marks


class _OrderView:
    """为已有指纹和浮盈算法提供同一把锁下读取的订单切片。"""
    def __init__(self, orders):
        self.orders = orders

    def iter_orders(self, *, exclude_states):
        return (o for o in self.orders if o['state'] not in exclude_states)


def _check_anchor_funding(store, snapshot, anchor, orders, now):
    """刷新会推进归属观测版本；逐项核对已认证资费是否仍可沿用。"""
    ownership = store.meta('program_funding_ownership', {})
    if 'activity' not in snapshot:
        if ownership.get('revision', 0) != anchor.get('funding_ownership_revision', 0):
            raise ValueError('reserved_hedge_funding_unverifiable')
        return
    activity = funding_view(snapshot, program_contracts(store), orders)['activity']
    if activity['complete'] is not True:
        raise ValueError('reserved_hedge_funding_unverifiable')
    index = history_index(activity)
    previous = store.meta('program_verified_history', {})
    total = daily = dec(0)
    for route in ('bitget', 'crossex'):
        name = route + '_book'
        if index[name] != previous.get(name, {}):
            raise ValueError('reserved_hedge_funding_unverifiable')
        for row in activity[name]:
            if route == 'bitget':
                value, at = dec(row['amount']) + dec(row['fee']), int(row['ts'])
            else:
                value, at = dec(row['change']), int(row['create_time'])
            value, _ = allocate_funding(ownership, route, row, at, value)
            value = usd_value(value, row['coin'], snapshot.get('external_fx', {}), now, upper=False)
            total += value
            if day(at / 1000) == anchor['day']:
                daily += value
    offset = store.meta('program_funding_baseline', {})
    total -= dec(offset.get('total', 0))
    if offset.get('day') == anchor['day']:
        daily -= dec(offset.get('daily', 0))
    if total != dec(anchor['program_funding_total']) or daily != dec(anchor['program_funding']):
        raise ValueError('reserved_hedge_funding_unverifiable')


def _anchor_basis(store, snapshot, pair, rows, others, marks, now):
    pending = store.meta('external_income', {})
    anchor = pair.get('certified_proof_anchor') or {}
    version = snapshot['snapshot_version']
    unchanged = pending == anchor and version == anchor.get('snapshot_version')
    if (not unchanged and (pending.get('reason') != 'external_refresh_pending' or pending.get('verified') is not False)
            or pending.get('snapshot_version') != version or store.meta('account_snapshot_error')
            or anchor.get('verified') is not True or anchor.get('scope') != 'program'
            or not (anchor.get('funding_verified') is True and anchor.get('funding_daily_verified') is True)
            or anchor.get('day') != day(now) or anchor.get('day') != day(float(anchor['captured_at']))
            or not 0 <= dec(now) - dec(anchor['captured_at']) <= 15
            or not dec(anchor['captured_at']) <= dec(snapshot['captured_at'])
            or type(anchor.get('snapshot_version')) is not int or not unchanged and anchor['snapshot_version'] >= version
            or anchor.get('equity_revision') != store.meta('equity_baseline_revision', 0)
            or anchor.get('revision') != store.meta('external_attribution_revision', 0)):
        raise ValueError('reserved_hedge_anchor_invalid')

    # 锚点是新父单预留前的完整证书。其他交易对出现成交或未决委托就不能沿用该证书。
    if (journal_fingerprint(_OrderView(others)) != anchor['program_journal']
            or any(o['state'] not in ('TERMINAL', 'REJECTED') or o.get('accounting_pending') for o in others)
            or any(dec(o['created_at']) < dec(anchor['captured_at']) for o in rows)):
        raise ValueError('reserved_hedge_anchor_invalid')

    # 快照间若可能发生资费结算，必须等待完整账单证明。
    for active in store.iter_pairs(active=True):
        schedules = active.get('funding', [])
        if len(schedules) != 2 or any(dec(s['next']) <= dec(now) for s in schedules):
            raise ValueError('reserved_hedge_funding_unverifiable')
    orders = others + rows
    _check_anchor_funding(store, snapshot, anchor, orders, now)
    cash = sum((min(dec(0), value) for _, _, value in replay_pair_cashflows(rows)), dec(0))
    totals = program_floating(_OrderView(others), snapshot)
    floating = sum((usd_value(value, key_currency(key), snapshot.get('external_fx', {}), now, upper=False)
                    for key, value in totals.items()), dec(0))
    pair_loss = sum((usd_value(min(dec(0), pnl), key_currency(key), snapshot.get('external_fx', {}), now,
                               upper=False) for key, _, _, pnl in marks.values()), dec(0))
    delta = cash + min(dec(0), floating - dec(anchor['program_upnl'])) + pair_loss
    floating += sum((usd_value(pnl, key_currency(key), snapshot.get('external_fx', {}), now, upper=False)
                     for key, _, _, pnl in marks.values()), dec(0))
    return anchor, delta, dict(pair_cash_lower=str(cash), program_upnl=str(floating), anchor_delta=str(delta))


def authorize_reserved_hedge(store, limits, snapshot, pair, hedge_intent, now, *, stop_active=False) -> Permit:
    """核准当前快照中指定父单、指定委托号的一次对冲，不重签全局证书。"""
    with store.lock:
        if stop_active or store.meta('state') in ('HALTING', 'HALTED') or store.meta('flatten_requested'):
            raise ValueError('reserved_hedge_stopped')
        try:
            current = store.get_pair(pair['id'])
            if (not current or current['state'] in ('CLOSED', 'SKIPPED', 'SHADOW')
                    or current.get('entry_mode') != 'maker_taker' or current.get('maker_phase') != 'HEDGE_PENDING'):
                raise ValueError('reserved_hedge_inactive')
            version = snapshot.get('snapshot_version')
            if (type(version) is not int or version != store.meta('account_snapshot_version')
                    or store.meta('account_snapshot_error') or not 0 <= dec(now) - dec(snapshot['captured_at']) <= 10):
                raise ValueError('account_snapshot_stale')
            if limits.check_equity(snapshot):
                raise ValueError('account_equity_halt')
            margins = snapshot['margins']
            if any(m is not None and dec(m) < 2 for m in margins):
                store.set_meta('flatten_requested', True)
            if len(margins) != 2 or any(m is None or dec(m) < 3 for m in margins):
                raise ValueError('margin_open_limit')
            if limits.liabilities(snapshot)['blocking']:
                raise ValueError('account_liability')
            if (store.meta('position_mismatch') or 'position_mismatch' in store.meta('stop_locks', {})
                    or store.meta('stop_reason') == 'position_mismatch'):
                raise ValueError('position_mismatch')
            if any(o['pair_id'] != current['id'] for o in store.iter_orders(states=('UNKNOWN',))):
                raise ValueError('unknown_order')
            rows, gap, worst, others, marks = _hedge_terms(store, current, hedge_intent, snapshot, now)
            try:
                proof = require_program_proof(store, snapshot, now)
            except ValueError as error:
                if str(error) != 'external_income_unverifiable':
                    raise
                proof, delta, evidence = _anchor_basis(store, snapshot, current, rows, others, marks, now)
                path = 'anchor'
            else:
                path, delta, evidence = 'current', dec(0), {}
                # 当前证书已包含浮盈，对本次锁定的数量撤回有利标记估值。
                leg = current['maker_reservation']['maker_leg']
                key, seen, _, pnl = marks[leg]
                if pnl > 0:
                    locked = dec(hedge_intent['quantity']) * Instrument.load(hedge_intent['instrument']).multiplier
                    share = min(dec(1), locked / (seen * Instrument.load(current['instruments'][leg]).multiplier))
                    delta = -usd_value(pnl * share, key_currency(key), snapshot.get('external_fx', {}), now, upper=False)
            daily = dec(proof['program_daily']) + delta + worst
            total = dec(proof['program_total']) + delta + worst
            settings = risk_settings(store)
            if daily <= -dec(settings['daily_loss_stop_usd']) or total <= -dec(settings['total_loss_stop_usd']):
                raise ValueError('runtime_loss_limit')
            if total <= -min(limits.drop, dec(settings['max_equity_drop_usd'])):
                raise ValueError('account_equity_halt')
            return dict(evidence, cid=hedge_intent['cid'], pair_id=current['id'], path=path, snapshot_version=version,
                        quantity=str(hedge_intent['quantity']), price=str(hedge_intent['price']),
                        proof_snapshot_version=proof['snapshot_version'], unhedged_gap=str(gap),
                        hedge_pnl_lower=str(worst), worst_daily=str(daily), worst_total=str(total))
        except (KeyError, TypeError, IndexError, ArithmeticError) as error:
            raise ValueError('reserved_hedge_unverifiable') from error

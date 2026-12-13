"""Manual taker/taker quotes and release checks. Inputs are offline evidence only."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import hashlib
import json
import re

from tools.fill_sim.core import Book, common_step, dec, walk
from . import policy, settings
from ._parse import check_funding_blacklist_row, risk_decimal_context, validate_pair_books_sides
from .quote_pricing import entry_gross_bps, require_trading_fx
from .settlement_policy import open_buffer_seconds


def parse_strict_decimal(raw, *, positive=False, min_val=None, max_val=None) -> Decimal:
    if not isinstance(raw, str) or not re.fullmatch(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?', raw):
        raise ValueError('invalid_decimal')
    d = dec(raw)
    if ((not d and d.is_signed()) or (positive and d <= 0)
            or (min_val is not None and d < dec(min_val))
            or (max_val is not None and d > dec(max_val))):
        raise ValueError('invalid_decimal')
    return d


def fmt_decimal(d):
    value = dec(d)
    if not value:
        return '0'
    s = format(value, 'f')
    return s.rstrip('0').rstrip('.') if '.' in s else s


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False, default=fmt_decimal)


def _digest(obj):
    return hashlib.sha256(_canonical(obj).encode()).hexdigest()


def make_pair_ref(buy_market_key, sell_market_key, mapping_id=''):
    keys = []
    for key in (buy_market_key, sell_market_key):
        if isinstance(key, dict):
            if key.get('tag') or key.get('dex'):
                raise ValueError('dex_disabled')
            key = key.get('market_key')
        if not isinstance(key, str) or not re.fullmatch(r'[a-z0-9_]+\|future\|[\w.-]+', key):
            raise ValueError('market_unavailable')
        keys.append(key)
    if (keys[0] == keys[1] or not isinstance(mapping_id, str)
            or (mapping_id and not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', mapping_id))):
        raise ValueError('market_unavailable')
    return f'{keys[0]}/{keys[1]}' + (f':{mapping_id}' if mapping_id else '')


def parse_pair_ref(pair_ref):
    try:
        if not isinstance(pair_ref, str) or pair_ref.count('/') != 1:
            raise ValueError
        buy, rest = pair_ref.split('/', 1)
        if ':' in rest:
            sell, mapping = rest.split(':', 1)
            if not mapping:
                raise ValueError
        else:
            sell, mapping = rest, ''
        if make_pair_ref(buy, sell, mapping) == pair_ref:
            return buy, sell, mapping
    except (TypeError, ValueError):
        pass
    raise ValueError('market_unavailable')


def project_limit_price(inst, raw_price, side):
    try:
        with risk_decimal_context():
            if inst.market.exchange == 'hyperliquid' and inst.price_grid_kind != 'hyperliquid':
                raise ValueError
            return inst.price_grid().project_passive(raw_price, side)
    except (TypeError, ValueError, ArithmeticError):
        raise ValueError('price_grid_invalid') from None


def _book(raw):
    b = raw.to_dict() if isinstance(raw, Book) else dict(raw)
    b.setdefault('received_at', b.get('captured_at', b.get('ts')))
    return b


def _check_books(insts, books, values, now):
    age = min(dec(1), dec(values.get('max_book_age_seconds', 1)))
    skew = min(dec(300), dec(values.get('max_book_skew_ms', 300)))
    if len(books) != 2 or any(not policy._book_timestamps_fresh(b, now, age) for b in books):
        raise ValueError('book_stale')
    for field in ('received_at', 'exchange_at'):
        a, b = (book.get(field) for book in books)
        if a is not None and b is not None and abs(dec(a)-dec(b))*1000 > skew:
            raise ValueError('book_skew')
    for i, b in zip(insts, books):
        if b.get('market_key', i.market.key) != i.market.key:
            raise ValueError('release_rejected')
        if i.market.exchange in ('lighter', 'hyperliquid') and b.get('book_source') != 'ws':
            raise ValueError('lighter_ws_unavailable' if i.market.exchange == 'lighter' else 'book_stale')
    try:
        validate_pair_books_sides(books)
    except ValueError:
        raise ValueError('depth_insufficient') from None


def _check_mapping_ratio(common_books):
    mids = [dec(b['asks'][0][0]) + dec(b['bids'][0][0]) for b in common_books]
    if max(mids) > min(mids)*dec('1.01'):
        raise ValueError('mapping_ratio_mismatch')


def _funding(rows, now, ttl=None):
    if not rows or len(rows) != 2:
        raise ValueError('funding_unknown_or_near')
    for r in rows:
        try:
            if (r['history_ok'] is not True or dec(r['interval']) <= 0
                    or not 0 <= dec(now)-dec(r['captured_at']) <= 300
                    or (ttl is not None and dec(now)-dec(r['captured_at']) >= dec(ttl))
                    or dec(r['next'])-dec(now) < open_buffer_seconds(r)):
                raise ValueError
            dec(r['rate'])
        except (ValueError, KeyError, TypeError):
            raise ValueError('funding_unknown_or_near') from None
        check_funding_blacklist_row(r)


def _upper(i, fx_band, now):
    if i.spec.quote == 'USDT':
        return dec(1)
    band = require_trading_fx(fx_band, now, coin=i.spec.quote)
    return max(dec(band['ask_max']), dec(band['upper']))


def _review(pair, orders, fees, now, fx_band, funding_ttl, cap, frozen, minimum, *, sending):
    """Both preflight and send use the same common-unit walks and native limits."""
    _funding(pair.get('funding'), now, funding_ttl)
    try:
        ctx = policy.validate_common_send_safety(pair, orders, fees, now, fx_band=fx_band,
                                                 funding_ttl=funding_ttl, max_leg_usd=cap)
    except ValueError as exc:
        code = {'too_thin': 'depth_insufficient', 'send_size_changed': 'depth_insufficient',
                'send_fees_missing': 'fees_unavailable', 'send_funding_stale': 'funding_unknown_or_near'}
        raise ValueError(code.get(str(exc), str(exc))) from None

    q = ctx['quantities'][0]
    fills, values = ctx['fills'], ctx['values']
    limits, amounts, depths = [], [], []
    with risk_decimal_context(rounding=ROUND_CEILING):
        for n, (inst, order, fill, book) in enumerate(zip(ctx['insts'], orders, fills, pair['last_books'])):
            price = dec(order['price'])
            if not inst.price_grid().accept(price):
                raise ValueError('price_grid_invalid')
            if (price < frozen[n] if n else price > frozen[n]):
                raise ValueError('release_rejected')
            limit = frozen[n] / inst.multiplier
            limits.append(limit)
            bound = price / inst.multiplier
            deepest = dec(fill['deepest'])
            if dec(fill['qty']) != q or (deepest < bound if n else deepest > bound):
                raise ValueError('depth_insufficient')
            levels = book['bids' if n else 'asks']
            depth = sum(dec(p)*dec(v) for p, v in levels if (dec(p) >= bound if n else dec(p) <= bound))
            depths.append(depth)
            nominal = q*limit
            if n:
                nominal = max(nominal, dec(fill['notional']))
                if sending:
                    nominal = max(nominal, q*dec(levels[0][0]))
            if nominal > depth*dec(values.get('depth_fraction', '.20')):
                raise ValueError('depth_insufficient')
            amounts.append(nominal*_upper(inst, fx_band, now))
        if max(amounts) > ctx['leg_cap']*dec('.97'):
            raise ValueError('leg_notional_limit')

    gross = entry_gross_bps(ctx['bq'], ctx['sq'], *limits, fx_band=fx_band, now=now)
    limit_fills = [dict(notional=q*p) for p in limits]
    cost = max(ctx['cost'], policy._review_funding_cost(ctx['funding'], now,
               values.get('funding_stress_seconds', -1), limit_fills, pricing_bounds=ctx['cross_bounds']))
    # Express both legs' round trip fees in bps of the buy leg, never below P0.
    bounds = ctx['cross_bounds'] or ((dec(1), dec(1)),)*2
    fee = ctx['fee_bps']
    with risk_decimal_context(rounding=ROUND_CEILING):
        for scenario in (fills, limit_fills):
            total = sum(dec(f['notional'])*hi*dec(rate) for f, (_, hi), rate in zip(scenario, bounds, fees))
            fee = max(fee, total*20000/(dec(scenario[0]['notional'])*bounds[0][0]))
    deductions = fee + ctx['fx_buf'] + cost
    pricing = dict(gross_vwap_bps=ctx['gross'], gross_limit_bps=gross, roundtrip_fee_bps=fee,
                   fx_buffer_bps=ctx['fx_buf'], funding_cost_bps=cost,
                   net_vwap_bps=ctx['gross']-deductions, net_limit_bps=gross-deductions)
    if min(pricing['net_vwap_bps'], pricing['net_limit_bps']) < minimum:
        raise ValueError('spread_below_min')
    return {k: fmt_decimal(v) for k, v in pricing.items()}, amounts, fills, depths


def _accounts(legs, accounts, now):
    result = []
    for route in sorted({leg['route'] for leg in legs}):
        with risk_decimal_context(rounding=ROUND_CEILING):
            required = sum(dec(leg['est_initial_margin_usd']) for leg in legs if leg['route'] == route)
        try:
            row = accounts[route]
            free = dec(row['available_margin_usd'])
            at = dec(row['evidence_at_ms'])/1000 if 'evidence_at_ms' in row else dec(row['captured_at'])
            if not 0 <= dec(now)-at <= 10:
                raise ValueError
            multiple = dec(row['margin_multiple']) if row.get('margin_multiple') is not None else None
            if 'maintenance_margin_usd' in row:
                mm = dec(row['maintenance_margin_usd'])
                equity = dec(row['equity_usd'])
                if mm < 0:
                    raise ValueError
                # Conservatively bound incremental maintenance by the entire IM reserve.
                with risk_decimal_context(rounding=ROUND_CEILING):
                    combined = mm + required
                with risk_decimal_context(rounding=ROUND_FLOOR):
                    after = equity/combined
                    if mm:
                        multiple = equity/mm if multiple is None else min(multiple, equity/mm)
            else:
                after = dec(row['margin_multiple_after_est'])
                if multiple is None:
                    raise ValueError
        except (KeyError, TypeError, ValueError, ArithmeticError):
            raise ValueError('margin_unverified') from None
        if free < required or after < 3 or (multiple is not None and multiple < 3):
            raise ValueError('margin_insufficient')
        result.append(dict(route=route, available_margin_usd=free, est_incremental_margin_usd=required,
                           est_free_after_usd=free-required, margin_multiple=multiple,
                           margin_multiple_after_est=after, evidence_at_ms=int(at*1000)))
    return result


def _metric(info, n, i, now):
    if not info:
        return None
    try:
        row = info.get(i.market.key) if isinstance(info, dict) else info[n]
        if isinstance(row, dict):
            if (row.get('market_key', i.market.key) != i.market.key or row.get('unit_verified', True) is not True
                    or not 0 <= dec(now)-dec(row.get('at', now)) <= 300):
                return None
            row = row['usd']
        return dec(row) if dec(row) >= 0 else None
    except (ValueError, KeyError, IndexError, TypeError):
        return None

def build_manual_open_plan(instruments, books, fees, funding, fx_band, accounts_margin, caps,
                           size_spec, max_slippage_bps, min_net_spread_bps, oi_info, turnover_info,
                           cooldown_blocked, now, leverage_statuses, pause_epoch, stop_epoch, ws_epochs,
                           *, values=None, funding_ttl=None, floor=None):
    """Native books in. Persist common books for P0 and native prices/quantities for IOC."""
    with risk_decimal_context(rounding=ROUND_FLOOR) as ctx:
        ctx.prec = 80
        values = dict(values or {})
        if any(cooldown_blocked) if isinstance(cooldown_blocked, (tuple, list)) else cooldown_blocked:
            raise ValueError('instrument_cooldown')
        if caps.get('open_pairs', 0) >= min(3, caps['effective_max_pairs']):
            raise ValueError('position_limit')
        if caps.get('manual_open_pairs', 0) >= caps['manual_max_open_pairs']:
            raise ValueError('manual_position_limit')
        floor = max(settings.manual_min_net_spread_floor_bps(), dec(floor or 0),
                    dec(caps.get('manual_min_net_spread_floor_bps', 0)))
        try:
            slip = parse_strict_decimal(max_slippage_bps, min_val=1, max_val=30)
            minimum = parse_strict_decimal(min_net_spread_bps, min_val=floor, max_val=300)
        except ValueError:
            raise ValueError('invalid_protection') from None
        try:
            size = parse_strict_decimal(size_spec['value'], positive=True)
            kind = size_spec['kind']
        except (KeyError, TypeError, ValueError):
            raise ValueError('invalid_size') from None
        buy, sell = instruments
        mapping = buy.mapping_id or sell.mapping_id or ''
        ref = make_pair_ref(buy.market.key, sell.market.key, mapping)
        if (buy.base != sell.base or (buy.mapping_id and sell.mapping_id and buy.mapping_id != sell.mapping_id)
                or any(i.multiplier != 1 and not i.mapping_id for i in instruments)):
            raise ValueError('mapping_unconfirmed')
        books = [_book(b) for b in books]
        _check_books(instruments, books, values, now)
        step = common_step(buy.common().spec.qty_step, sell.common().spec.qty_step)
        common, limits, unit = [], [], []
        for n, (i, b) in enumerate(zip(instruments, books)):
            book = Book(b['bids'], b['asks'], b['received_at'], b.get('exchange_at'))
            common.append(dict(i.common_book(book).to_dict(), book_source=b.get('book_source'),
                               market_key=i.market.key))
            top = dec((book.bids if n else book.asks)[0][0])
            price = project_limit_price(i, top*(1+(-slip if n else slip)/10000), 'sell' if n else 'buy')
            limits.append(price)
            unit.append(max(top, price)*_upper(i, fx_band, now)/i.multiplier)
        if mapping:
            _check_mapping_ratio(common)
        if kind == 'common_base_qty':
            q = size
            if q % step:
                error = ValueError('invalid_size')
                down = q//step*step
                error.candidates = dict(lower=fmt_decimal(down) if down else None, upper=fmt_decimal(down+step))
                raise error
        elif kind == 'notional_usdt':
            q = (size/max(unit)/step).to_integral_value(rounding=ROUND_FLOOR)*step
        else:
            raise ValueError('invalid_size')
        orders = []
        for i, p in zip(instruments, limits):
            native, s = q/i.multiplier, i.spec
            if (native <= 0 or native*i.multiplier != q or native % dec(s.qty_step)
                    or native < dec(s.min_qty) or native*p < dec(s.min_notional)
                    or (s.max_qty is not None and native > dec(s.max_qty))):
                raise ValueError('invalid_size')
            orders.append(dict(quantity=fmt_decimal(native), price=fmt_decimal(p)))
        pair = dict(origin='manual', entry_mode='taker_taker', exit_profile='manual_v1',
                    instruments=[i.dump() for i in instruments], last_books=common, funding=funding,
                    config_at_open=dict(values=values))
        cap = dec(caps['effective_leg_cap_usd'])
        pricing, amounts, fills, depths = _review(pair, orders, fees, now, fx_band, funding_ttl,
                                                 cap, limits, minimum, sending=False)
        if kind == 'notional_usdt' and max(amounts) > size:
            raise ValueError('invalid_size')
        current = dec(caps.get('current_open_usd', caps.get('current_open', 0)))
        reserved = dec(caps.get('reserved_usd', caps.get('reserved', 0)))
        with risk_decimal_context(rounding=ROUND_CEILING):
            used = current + reserved + sum(amounts)
        if min(current, reserved) < 0 or used > min(dec(600), dec(caps['effective_total_cap_usd'])):
            raise ValueError('total_notional_limit')
        legs, warnings = [], set()
        for n, i in enumerate(instruments):
            oi = _metric(oi_info, n, i, now)
            volume = _metric(turnover_info, n, i, now)
            if oi is None:
                warnings.add('oi_missing')
            elif amounts[n] > oi*dec(values.get('oi_fraction', '.0005')):
                raise ValueError('oi_fraction_exceeded')
            if volume is None or volume < settings.volume_floor(i.market.exchange, settings._DEFAULTS | values):
                warnings.add('volume_too_low')
            lev = dec(policy._crossex_leverage_target(i.default_leverage))
            with risk_decimal_context(rounding=ROUND_CEILING):
                im = amounts[n]/lev + amounts[n]*dec(fees[n])*2
            leg = dict(market_key=i.market.key, raw_symbol=i.market.raw_symbol, execution_symbol=i.symbol,
                       exchange=i.market.exchange, quote=i.spec.quote, quantity_multiplier=i.multiplier,
                       route='bitget' if i.market.exchange == 'bitget' else 'crossex',
                       side='sell' if n else 'buy', native_qty=orders[n]['quantity'], limit_price=limits[n],
                       best_bid=dec(books[n]['bids'][0][0]), best_ask=dec(books[n]['asks'][0][0]),
                       vwap=dec(fills[n]['vwap'])*i.multiplier, slippage_bps=dec(fills[n]['slippage_bps']),
                       notional_usd=amounts[n], depth_usd_within_limit=depths[n], oi_usd=oi, turnover_24h_usd=volume,
                       taker_fee_rate=dec(fees[n]), fee_usd=amounts[n]*dec(fees[n]), leverage=lev,
                       leverage_status=leverage_statuses[n] if leverage_statuses else None,
                       est_initial_margin_usd=im, funding_rate=dec(funding[n]['rate']),
                       funding_interval_s=int(funding[n]['interval']),
                       next_funding_at_ms=int(dec(funding[n]['next'])*1000),
                       book_source=common[n]['book_source'],
                       book_age_ms=int((dec(now)-dec(common[n]['received_at']))*1000))
            legs.append(leg)
        accounts = _accounts(legs, accounts_margin, now)
        quoted = int(dec(now)*1000)
        warnings = sorted(warnings)
        if pause_epoch is None or stop_epoch is None or ws_epochs is None:
            raise ValueError('release_rejected')
        guard = dict(max_slippage_bps=slip, min_net_spread_bps=minimum, long_limit_px=limits[0],
                     short_limit_px=limits[1], net_limit_bps=pricing['net_limit_bps'], quoted_at_ms=quoted,
                     pause_epoch=pause_epoch, stop_epoch=stop_epoch, ws_epochs=ws_epochs,
                     effective_leg_cap_usd=cap, common_qty=q, instruments_hash=_digest(pair['instruments']),
                     notional_usdt=size if kind == 'notional_usdt' else None)
        preview = dict(quoted_at_ms=quoted, common_qty=q, common_step=step, legs=legs, accounts=accounts,
                       pricing=pricing, capacity=dict(caps, total_after_usd=used),
                       risk=dict(warning_codes=warnings, required_acks=warnings),
                       exit_policy_preview=dict(exit_profile='manual_v1', converged=False, max_age=False,
                                                loss_limit_fraction='0.01', adverse_spread_bps='50', stale_seconds=60))
        plan = dict(pair, manual_guard=guard, orders=orders, pair_ref=ref, common_qty=q, fees=list(map(fmt_decimal, fees)))
        digest = _digest([plan, preview])
        guard['quote_hash'] = preview['quote_hash'] = digest
        return json.loads(_canonical(dict(quote_hash=digest, plan=plan, preview=preview,
                                          warning_codes=warnings, required_acks=warnings)))


def evaluate_manual_send_guard(pair, orders, fees, now, *, fx_band=None, funding_ttl=None,
                               max_leg_usd=None, current_pause_epoch=None, current_stop_epoch=None,
                               ws_epochs=None):
    guard = pair.get('manual_guard')
    required = ('max_slippage_bps', 'min_net_spread_bps', 'long_limit_px', 'short_limit_px',
                'net_limit_bps', 'quote_hash', 'quoted_at_ms', 'pause_epoch', 'stop_epoch',
                'ws_epochs', 'effective_leg_cap_usd', 'common_qty', 'instruments_hash')
    if (pair.get('origin') != 'manual' or not isinstance(guard, dict)
            or any(guard.get(k) is None for k in required)):
        raise ValueError('manual_guard_required')
    if (guard['pause_epoch'] != current_pause_epoch or guard['stop_epoch'] != current_stop_epoch
            or guard['ws_epochs'] != ws_epochs or guard['instruments_hash'] != _digest(pair['instruments'])
            or len(orders) != 2 or not guard['quote_hash']):
        raise ValueError('release_rejected')
    with risk_decimal_context(rounding=ROUND_FLOOR) as ctx:
        ctx.prec = 80
        insts = [policy.Instrument.load(r) for r in pair['instruments']]
        values = pair.get('config_at_open', {}).get('values', {})
        _check_books(insts, pair.get('last_books') or [], values, now)
        if any(i.mapping_id for i in insts):
            _check_mapping_ratio(pair['last_books'])
        for i, order, side in zip(insts, orders, ('buy', 'sell')):
            if (dec(order['quantity'])*i.multiplier != dec(guard['common_qty'])
                    or order.get('side', side) != side or order.get('reduce_only')
                    or order.get('instrument', i.dump()) != i.dump()):
                raise ValueError('release_rejected')
        cap = dec(guard['effective_leg_cap_usd'])
        if max_leg_usd is not None:
            cap = min(cap, dec(max_leg_usd))
        minimum = max(dec(guard['min_net_spread_bps']), settings.manual_min_net_spread_floor_bps())
        limits = [dec(guard[k]) for k in ('long_limit_px', 'short_limit_px')]
        pricing, amounts, _, _ = _review(pair, orders, fees, now, fx_band, funding_ttl, cap,
                                         limits, minimum, sending=True)
        if guard.get('notional_usdt') is not None and max(amounts) > dec(guard['notional_usdt']):
            raise ValueError('leg_notional_limit')
        return pricing

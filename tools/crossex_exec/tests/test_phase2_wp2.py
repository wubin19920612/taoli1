"""首筛、双向定价、预留移交和快照换版授权的离线验收。"""
from dataclasses import asdict, replace

import pytest

from tools.crossex_exec.admission import exec_trigger_reason
from tools.crossex_exec.background import SnapshotCache
from tools.crossex_exec.external import route_symbol
from tools.crossex_exec.limits import HardLimits
from tools.crossex_exec.maker import (authorize_reserved_hedge, ceil_step, ceil_tick, check_resting_hedge_book,
                                     floor_step, floor_tick, quote_maker)
from tools.crossex_exec.ownership import journal_positions, program_contracts, retain_crash_claims
from tools.crossex_exec.program_funding import observe_funding_ownership
from tools.crossex_exec.program_risk import journal_fingerprint
from tools.crossex_exec.settings import SCHEMA, Settings, validate
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import Book, day, dec
from test_exec import instrument


NOW = 172800 + 18000


@pytest.fixture
def store():
    with Store(':memory:') as journal:
        yield journal


@pytest.mark.parametrize('name,default,low,high', [
    ('maker_enabled', 0, 0, 1), ('maker_order_usd_max', 15, 5, 150),
    ('maker_ttl_seconds', 8, 2, 20), ('maker_hedge_buffer_bps', 3, 1, 15),
    ('maker_min_hedge_depth_mult', 3, 2, 10)])
def test_settings(store, name, default, low, high):
    store.set_meta('runtime_config', dict(version=1, values=dict(order_usd_max=35)))
    settings = Settings(store)
    assert settings.read()['values'][name] == default
    for v in (low, high):
        record = settings.update({name: v}, source='admin_api')
        assert settings.read() == record and record['values']['order_usd_max'] == 35
        assert record['values'][name] == v
    for v in (low - 1, high + 1, False, float('nan')):
        with pytest.raises(ValueError, match='invalid_config'):
            validate({name: v})
    if name == 'maker_enabled':
        with pytest.raises(ValueError):
            validate({name: .5})


@pytest.mark.parametrize('tier', ['0.2–0.3%', '0.3–0.5%', '<0.2%'])
@pytest.mark.parametrize('liquidity', ['gt50k', '5k-50k', '500-5k', 'lt500', 'unknown'])
def test_trigger(tier, liquidity):
    payload = dict(strategy_version='shadow-v2', variant='conv-half', spread_tier=tier, symbol='BTC',
                   fake_flag=False, opened_at=NOW, liquidity=liquidity, buy_market_key=asdict(instrument().market),
                   sell_market_key=asdict(instrument('bitget').market))
    assert exec_trigger_reason(payload, NOW) == (
        'skipped_filter' if tier == '<0.2%' or liquidity in ('lt500', 'unknown') else None)
    for flag in (True, 0, None):
        assert exec_trigger_reason(dict(payload, fake_flag=flag), NOW) == 'skipped_filter'


def inputs():
    instruments = [instrument(), instrument('bitget')]
    return dict(instruments=instruments,
                books=[Book([['100', 10]], [['100.01', 10]], NOW), Book([['101', 10]], [['101.01', 10]], NOW)],
                taker_fees=['.0002', '.0003'], maker_fees={i.market.key: '0' for i in instruments},
                funding=[dict(rate='0', history_ok=True, captured_at=NOW, interval=28800, next=NOW+3600,
                              max_abs_24h='0') for _ in instruments],
                turnovers=[2000000]*2, baseline_bps=0, values={k: v['default'] for k, v in SCHEMA.items()},
                available_usd=300, leg_cap_usd=150, open_interests=[
                    dict(usd=1000000, unit_verified=True, at=NOW, market_key=i.market.key) for i in instruments],
                now=NOW)


@pytest.mark.parametrize('rounder,expected', [(floor_tick, '1.15'), (ceil_tick, '1.20'),
                                             (floor_step, '1.15'), (ceil_step, '1.20')])
def test_round(rounder, expected):
    assert rounder('1.171', '.05') == dec(expected)
    for value, step in [(-1, 1), (1, 0), ('NaN', 1), (1, 'inf')]:
        with pytest.raises(ValueError):
            rounder(value, step)


def test_tick_next_to_exact_boundary():
    assert floor_tick('1.' + '9'*35, '1') == 1
    assert ceil_tick('2.' + '0'*35 + '1', '1') == 3


@pytest.mark.parametrize('leg', [0, 1])
def test_quote_directions_and_frozen_cost(leg):
    args = inputs()
    keys = [i.market.key for i in args['instruments']]
    args['maker_fees'][keys[1-leg]] = '.004'
    quote = quote_maker(**args)
    args['maker_fees'] = {keys[leg]: '-.0002'}
    assert quote_maker(**args) == quote
    assert quote['maker_leg'] == leg and quote['hedge_leg'] == 1-leg
    price, hedge = map(dec, (quote['maker_price'], quote['hedge_limit_price']))
    buy, sell = (hedge, price) if leg else (price, hedge)
    buy_fee, sell_fee = map(dec, args['taker_fees'])
    fees = ((buy*buy_fee + sell*sell_fee) + (buy*buy_fee if leg else sell*sell_fee)) * 10000 / buy
    assert dec(quote['fee_bps']) == fees
    assert hedge == (dec('100.05') if leg else dec('100.96'))
    excess = (sell/buy - 1)*10000
    assert dec(quote['net_bps']) == excess - fees
    assert dec(quote['target_net_bps']) == excess * dec('.5') - fees
    rho = 1 + max(15+fees, (5+fees)/dec('.5'))/10000
    bound = ceil_tick(hedge*rho, '.01') if leg else floor_tick(hedge/rho, '.01')
    assert dec(quote['maker_price_bound']) == bound
    assert price >= bound if leg else price <= bound
    args['maker_fees'] = {}
    with pytest.raises(ValueError, match='^review_rejected$') as error:
        quote_maker(**args)
    assert error.value.top_gap_bps > 0


def test_depth_and_exit_minimum():
    args = inputs()
    args['maker_fees'].pop(args['instruments'][1].market.key)
    args['instruments'][1].spec = replace(args['instruments'][1].spec, min_qty='.1')
    args['books'][1].bids[0][1] = '.24'
    args['values']['depth_fraction'] = .5
    with pytest.raises(ValueError, match='review_rejected'):
        quote_maker(**args)
    args['values']['maker_min_hedge_depth_mult'] = 2
    assert dec(quote_maker(**args)['hedge_depth_mult']) >= 2
    args['books'][0].bids[0][1] = '.01'
    with pytest.raises(ValueError, match='review_rejected'):
        quote_maker(**args)


def test_walk_steps_down_and_reports_top_gap():
    args = inputs()
    args['taker_fees'] = [0, 0]
    args['maker_fees'].pop(args['instruments'][1].market.key)
    args['books'][1] = Book([['100.25', '.1'], ['100.23', 10]], [['100.26', 10]], NOW)
    args['values']['min_excess_bps'] = 20
    quote = quote_maker(**args)
    assert dec(quote['quantity']) == dec('.1') < dec(quote['sizing']['stepped_down_from'])
    assert dec(quote['hedge_limit_price']) == dec('100.21')
    args['values']['min_excess_bps'] = 22
    with pytest.raises(ValueError, match='review_rejected') as error:
        quote_maker(**args)
    assert error.value.top_gap_bps == 1


def test_funding_cost_and_native_reservation():
    args = inputs()
    i = args['instruments'][1]
    i.quantity_multiplier = '1000'
    i.tick = '10'
    i.spec = replace(i.spec, qty_step='.000001', min_qty='.000001')
    args['maker_fees'] = {args['instruments'][0].market.key: 0}
    args['funding'][1].update(rate='-.0001', next=NOW+3600)
    quote = quote_maker(**args)
    assert dec(quote['funding_cost_bps']) == dec('.25')
    args['values']['funding_stress_seconds'] = 300
    quote = quote_maker(**args)
    assert dec(quote['funding_cost_bps']) == dec(quote['hedge_limit_price']) / dec(quote['maker_price'])
    reservation = quote['reservation']
    assert dec(reservation['reserved_leg_native_qty'][1]) * 1000 == dec(quote['quantity'])
    assert dec(reservation['reserved_upper_price'][1]) == dec('101.01') * 1000


def test_equal_target_prefers_deeper_hedge():
    args = inputs()
    # 同比缩放两组价格，使两方向保护后的价比严格相等。
    args['taker_fees'] = [0, 0]
    args['books'] = [Book([['100', 10]], [['100.96', 10]], NOW),
                     Book([['101.04', 20]], [['102.01', 10]], NOW)]
    # 买挂单的保护卖价为 101，卖挂单的保护买价为 101，价比均为 1.01。
    quote = quote_maker(**args)
    assert quote['maker_leg'] == 0
    args['books'][0].asks[0][1] = 30
    assert quote_maker(**args)['maker_leg'] == 1


@pytest.mark.parametrize('leg', [0, 1])
def test_resting_depth_and_age(leg):
    r = dict(hedge_leg=leg, hedge_limit_price='100')
    b = Book([[100, '.1'], [99, '1']], [[100, '.1'], [101, '1']], NOW, NOW)
    check = lambda book, qty: check_resting_hedge_book(r, book, qty, NOW, 1)
    assert check(b, '.1') == (True, None)
    for stale in (None, replace(b, received_at=NOW-2), replace(b, exchange_at=NOW-2), replace(b, exchange_at=NOW+1)):
        assert check(stale, '.1') == (False, 'maker_hedge_book_stale')
    for qty in ('.101', '2'):
        assert check(b, qty) == (False, 'maker_adverse_book')


def scenario(store, *, maker_leg=0):
    args = inputs()
    instruments = args['instruments']
    args['maker_fees'] = {instruments[maker_leg].market.key: '.0001'}
    quote = quote_maker(**args)
    pair = dict(id='p', state='OPENING', maker_phase='RESERVED', entry_mode='maker_taker',
                instruments=[i.dump() for i in instruments], maker_reservation=quote['reservation'],
                config_at_open=dict(values=args['values']), funding=args['funding'])
    store.pair(pair)
    snapshot = dict(equity_by_venue=dict(crossex='200', bitget='200'), margins=[4, 4],
                    liabilities=[], positions={}, notionals={}, captured_at=NOW, snapshot_version=1)
    store.set_meta('account_equity_baseline', snapshot['equity_by_venue'])
    store.set_meta('account_snapshot_version', 1)
    limits = HardLimits(store, lambda: snapshot, clock=lambda: NOW)
    return pair, snapshot, limits


def opening(pair, leg, qty, price, cid, **changes):
    return dict(dict(pair_id=pair['id'], cid=cid, leg=leg, side=('buy', 'sell')[leg],
                     instrument=pair['instruments'][leg], position_side=('long', 'short')[leg], reduce_only=False,
                     role='hedge_open' if leg == pair['maker_reservation']['hedge_leg'] else 'maker_open',
                     created_at=NOW-2, quantity=str(qty), price=str(price)), **changes)


def test_reservation_exposure_transfers_exactly_once(store):
    pair, snap, limits = scenario(store)
    claims = {route_symbol(i) for i in pair['instruments']}
    assert program_contracts(store) == claims and journal_positions(store) == {}
    retain_crash_claims(store)
    assert set(map(tuple, store.meta('program_crash_claims'))) == claims
    r = pair['maker_reservation']
    qty = dec(r['quantity'])
    upper0, upper1 = map(dec, r['reserved_upper_price'])
    assert upper1 == dec('101.01') > dec(r['hedge_limit_price'])
    assert limits.exposure(snap) == qty * (upper0+upper1)
    maker = opening(pair, 0, qty, r['maker_price'], 'maker')
    expected = qty * (dec(maker['price'])+upper1)
    assert limits.exposure(snap, maker) == expected
    for state in ('INTENT', 'SENT', 'ACK', 'UNKNOWN'):
        store.save_order(dict(maker, state=state, filled='0.02'))
        assert limits.exposure(snap, maker) == expected
    store.save_order(dict(maker, state='TERMINAL', filled='.1', vwap=maker['price']))
    hedge = opening(pair, 1, '.1', r['hedge_limit_price'], 'hedge')
    expected = dec('.1') * (dec(maker['price']) + dec(hedge['price'])) + (qty-dec('.1'))*(upper0+upper1)
    assert limits.exposure(snap, hedge) == expected
    store.save_order(dict(hedge, state='TERMINAL', filled='.1'))
    assert limits.exposure(snap) == expected
    store.pair(dict(pair, maker_phase='SETTLING'))
    assert limits.exposure(snap) == dec('.1') * (dec(maker['price']) + dec(hedge['price']))


def certificate(store, at, version, daily='0', total='0'):
    return dict(verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                snapshot_version=version, revision=0, equity_revision=0, day=day(at), captured_at=at,
                program_daily=daily, program_total=total, program_upnl='0', program_journal=journal_fingerprint(store),
                program_funding='0', program_funding_total='0')


def hedge_case(store, *, refresh=False, leg=0, daily='0', total='0'):
    pair, snap, limits = scenario(store, maker_leg=leg)
    r = pair['maker_reservation']
    pair.update(maker_phase='HEDGE_PENDING', certified_proof_anchor=certificate(store, NOW-6, 1, daily, total))
    store.pair(pair)
    price = r['maker_price']
    maker = opening(pair, leg, '.12', price, 'maker', state='TERMINAL', time_in_force='POC', filled='.1', average_price=price,
                    accounting_pending=refresh, vwap=None if refresh else price, fee=None if refresh else '.001')
    store.save_order(maker)
    key = '|'.join((*route_symbol(maker['instrument']), maker['position_side']))
    snap.update(positions={key: '.1'}, notionals={key: str(dec(price)*dec('.1'))})
    if refresh:
        cache = SnapshotCache(lambda: NOW, store)
        cache.publish(snap, NOW-1)
        snap.update(cache.read())
    else:
        store.set_meta('external_income', certificate(store, NOW, 1, daily, total))
    intent = opening(pair, 1-leg, '.1', r['hedge_limit_price'], 'hedge', reserved_hedge_authorized=True)
    return pair, snap, limits, intent


@pytest.mark.parametrize('refresh', [False, True])
@pytest.mark.parametrize('leg', [0, 1])
def test_permit_bound_to_order_and_snapshot(store, refresh, leg):
    pair, snap, limits, intent = hedge_case(store, refresh=refresh, leg=leg)
    before = store.meta('external_income')
    permit = authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)
    assert permit['path'] == ('anchor' if refresh else 'current')
    assert permit['cid'] == intent['cid'] and dec(permit['worst_total']) < 0
    if refresh:
        assert dec(permit['pair_cash_lower']) == -dec('.1')*dec(pair['maker_reservation']['maker_price'])*dec('.0001')
    store.save_order(dict(intent, state='INTENT', filled='0'))
    limits.check_order(intent)
    with pytest.raises(ValueError):
        limits.check_order(dict(intent, cid='second'))
    store.save_order(dict(intent, state='SENT', filled='0'))
    with pytest.raises(ValueError, match='cid_conflict'):
        limits.check_order(intent)
    assert store.meta('external_income') == before


@pytest.mark.parametrize('change', [dict(captured_at=NOW-16), dict(day=day(NOW-86400)),
                                   dict(captured_at=NOW+1), dict(equity_revision=1), dict(verified=False)])
def test_bad_anchor(store, change):
    pair, snap, limits, intent = hedge_case(store, refresh=True)
    pair['certified_proof_anchor'].update(change)
    store.pair(pair)
    with pytest.raises(ValueError, match='anchor_invalid'):
        authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)


def test_funding_observation_advances_during_real_refresh(store):
    pair, snap, limits, intent = hedge_case(store, refresh=True)
    raw = dict(symbol=pair['instruments'][0]['symbol'], position_qty='.1', position_side='LONG')
    snap.update(program_origin=NOW-10, raw_positions=dict(crossex=[raw], bitget=[]),
                activity=dict(complete=True, from_ms=(NOW-10)*1000, to_ms=NOW*1000, crossex_trades=[],
                              crossex_book=[], bitget_book=[], crossex_position_history=[], bitget_position_history=[]))
    observe_funding_ownership(store, snap, NOW, list(store.iter_orders()))
    assert store.meta('program_funding_ownership')['revision'] > 0
    assert authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)['path'] == 'anchor'
    snap['activity']['complete'] = False
    with pytest.raises(ValueError, match='funding_unverifiable'):
        authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)


def test_current_marks_can_breach_stop_during_refresh(store):
    pair, snap, limits, intent = hedge_case(store, refresh=True, daily='-19.5')
    key = next(iter(snap['notionals']))
    snap['notionals'][key] = '9'
    with pytest.raises(ValueError, match='runtime_loss_limit'):
        limits.check_order(intent)
    snap['positions'].clear()
    with pytest.raises(ValueError, match='position_mismatch'):
        limits.check_order(intent)


def test_previous_day_within_fifteen_seconds(store):
    pair, snap, limits, intent = hedge_case(store, refresh=True)
    midnight = 3*86400
    pair['certified_proof_anchor'].update(captured_at=midnight-2, day=day(midnight-2))
    store.pair(pair)
    snap['captured_at'] = midnight+1
    with pytest.raises(ValueError, match='anchor_invalid'):
        authorize_reserved_hedge(store, limits, snap, pair, intent, midnight+2)


def test_snapshot_precedes_maker_fill(store):
    pair, snap, limits, intent = hedge_case(store, refresh=True)
    order = next(store.iter_orders(pair_id=pair['id']))
    store.save_order(dict(order, fill_observed_at=NOW))
    snap.update(positions={}, notionals={})
    permit = authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)
    assert permit['path'] == 'anchor' and dec(permit['pair_cash_lower']) < 0


@pytest.mark.parametrize('locked', ['.1', '.06'])
def test_partial_fill_across_snapshot_hits_daily_stop(store, locked):
    pair, snap, limits, intent = hedge_case(store, refresh=True, daily='-19.5')
    order = store.order('maker')
    store.save_order(dict(order, average_price='100', fill_observed_at=NOW))
    key = next(iter(snap['positions']))
    snap.update(positions={key: '.08'}, notionals={key: '7.2'})
    with pytest.raises(ValueError, match='^runtime_loss_limit$'):
        limits.check_order(dict(intent, quantity=locked))
    pair['certified_proof_anchor']['program_daily'] = '0'
    store.pair(pair)
    permit = authorize_reserved_hedge(store, limits, snap, pair, dict(intent, quantity=locked), NOW)
    assert dec(permit['program_upnl']) == dec('-.8')
    fee = dec(locked) * dec(pair['maker_reservation']['reserved_upper_price'][1]) * dec('.0003')
    assert dec(permit['hedge_pnl_lower']) == dec('-.2') - fee


@pytest.mark.parametrize('leg', [0, 1])
def test_partial_snapshot_uses_only_fills_through_cutoff(store, leg):
    pair, snap, limits, intent = hedge_case(store, refresh=True, leg=leg)
    order = store.order('maker')
    price = dec(order['price'])
    sign = 1 if leg == 0 else -1
    mark = price - sign
    key = next(iter(snap['positions']))
    snap.update(positions={key: '.05'}, notionals={key: str(mark * dec('.05'))})
    cutoff = snap['captured_at'] * 1000
    store.save_order(dict(order, vwap=str(price - 2 * sign), fill_observed_at=NOW, fee='0', accounting_pending=False,
                          fills_detail=[dict(tid='a', ts_ms=cutoff, qty='.05', price=str(price), fee='0'),
                                        dict(tid='b', ts_ms=cutoff+1, qty='.05', price=str(price-4*sign), fee='0')]))
    permit = authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)
    assert dec(permit['program_upnl']) == dec('-.05')
    pair['certified_proof_anchor']['program_daily'] = '-19.95'
    store.pair(pair)
    with pytest.raises(ValueError, match='^runtime_loss_limit$'):
        authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)
    snap['positions'][key] = '.06'
    with pytest.raises(ValueError, match='^reserved_hedge_unverifiable$'):
        authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)


@pytest.mark.parametrize('tif,improvement', [('POC', 1), ('IOC', 0)])
def test_partial_snapshot_requires_provable_pending_price(store, tif, improvement):
    pair, snap, limits, intent = hedge_case(store, refresh=True)
    order = store.order('maker')
    store.save_order(dict(order, time_in_force=tif, average_price=str(dec(order['price'])-improvement),
                          fill_observed_at=NOW))
    key = next(iter(snap['positions']))
    snap.update(positions={key: '.05'}, notionals={key: '5'})
    with pytest.raises(ValueError, match='^reserved_hedge_unverifiable$'):
        authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)


def test_better_early_fills_do_not_hide_later_loss(store):
    pair, snap, limits, intent = hedge_case(store, refresh=True, daily='-19.95')
    order = store.order('maker')
    price = dec(order['price'])
    cutoff = snap['captured_at']*1000
    store.save_order(dict(order, vwap=str(price-2), fill_observed_at=NOW, fee='0', accounting_pending=False,
                          fills_detail=[dict(tid='a', ts_ms=cutoff, qty='.05', price=str(price-4), fee='0'),
                                        dict(tid='b', ts_ms=cutoff+1, qty='.05', price=str(price), fee='0')]))
    key = next(iter(snap['positions']))
    snap.update(positions={key: '.05'}, notionals={key: str((price-2)*dec('.05'))})
    with pytest.raises(ValueError, match='^runtime_loss_limit$'):
        authorize_reserved_hedge(store, limits, snap, pair, intent, NOW)


@pytest.mark.parametrize('source', ['detail', 'observation', 'terminal'])
def test_snapshot_requires_all_known_earlier_fills(store, source):
    pair, snap, limits, intent = hedge_case(store, refresh=True)
    order = dict(store.order('maker'), fill_observed_at=NOW)
    if source == 'detail':
        order.update(accounting_pending=False, vwap='100', fee='0', fills_detail=[
            dict(tid=str(n), ts_ms=(NOW-n)*1000, qty=q, price='100', fee='0') for n, q in [(2,'.08'), (0,'.02')]])
    elif source == 'observation':
        order['prior_fill_observations'] = [[NOW-2, '.08']]
    else:
        order['fill_observed_at'] = NOW-2
    store.save_order(order)
    key = next(iter(snap['positions']))
    snap['positions'][key] = '.07'
    with pytest.raises(ValueError, match='^program_position_mismatch$'):
        limits.check_order(intent)


@pytest.mark.parametrize('seen,notional', [('.08', None), ('.08', '0'), ('0', None)])
def test_unpriced_partial_hedge_is_refused(store, seen, notional):
    pair, snap, limits, intent = hedge_case(store, refresh=True)
    store.save_order(dict(store.order('maker'), fill_observed_at=NOW))
    key = next(iter(snap['positions']))
    snap.update(positions={key: seen}, notionals={key: notional} if notional is not None else {})
    with pytest.raises(ValueError, match='^program_position_mark_unknown$'):
        authorize_reserved_hedge(store, limits, snap, pair, dict(intent, quantity='.06'), NOW)


def test_authorization_rechecks_database_on_retry(store):
    pair, snap, limits, intent = hedge_case(store, refresh=True)
    limits.check_order(intent)
    first = dict(intent, cid='partial', quantity='.1', filled='.04', vwap=intent['price'],
                 state='TERMINAL', fee='.0002', accounting_pending=False)
    store.save_order(first)
    key = '|'.join((*route_symbol(intent['instrument']), intent['position_side']))
    snap['positions'][key] = '.04'
    snap['notionals'][key] = str(dec('.04')*dec(intent['price']))
    with pytest.raises(ValueError, match='reserved_hedge_gap'):
        limits.check_order(intent)
    assert authorize_reserved_hedge(store, limits, snap, pair, dict(intent, quantity='.06'), NOW)['unhedged_gap'] == '0.06'


@pytest.mark.parametrize('refresh', [False, True])
@pytest.mark.parametrize('daily,total', [('-19.99999', '0'), ('0', '-99.99999'), ('-20', '-100')])
def test_loss_limits_include_cost_of_send(store, refresh, daily, total):
    pair, snap, limits, intent = hedge_case(store, refresh=refresh, daily=daily, total=total)
    with pytest.raises(ValueError, match='runtime_loss_limit'):
        limits.check_order(intent)


@pytest.mark.parametrize('block,reason', [
    ('stop', 'stopped'), ('HALTING', 'stopped'), ('flatten_requested', 'stopped'),
    ('low_margin', 'margin_open_limit'), ('flatten_margin', 'margin_open_limit'),
    ('liability', 'account_liability'), ('unknown', 'unknown_order'), ('lock', 'position_mismatch'),
    ('quantity', 'reserved_hedge_gap'), ('side', 'reserved_hedge_identity'), ('price', 'reserved_hedge_limit'),
    ('instrument', 'reserved_hedge_identity'), ('closed', 'inactive'), ('reduce_only', 'reserved_hedge_identity')])
def test_reserved_hard_blocks(store, block, reason):
    pair, snap, limits, intent = hedge_case(store)
    if block == 'HALTING':
        store.set_meta('state', block)
    elif block == 'flatten_requested':
        store.set_meta(block, True)
    elif block in ('low_margin', 'flatten_margin'):
        snap['margins'][0] = 2 if block == 'low_margin' else 1
    elif block == 'liability':
        snap['liabilities'] = [dict(route='bitget', coin='USDT', liability='1')]
    elif block == 'unknown':
        store.save_order(dict(intent, cid='other', state='UNKNOWN', pair_id='other'))
    elif block == 'lock':
        store.set_meta('stop_locks', dict(position_mismatch=['global']))
    elif block == 'closed':
        store.pair(dict(pair, state='CLOSED'))
    elif block in ('quantity', 'side', 'price', 'instrument', 'reduce_only'):
        intent[block] = dict(quantity='.101', side='buy', price='100', instrument=pair['instruments'][0],
                             reduce_only=True)[block]
    with pytest.raises(ValueError, match=reason):
        authorize_reserved_hedge(store, limits, snap, pair, intent, NOW, stop_active=block=='stop')
    if block == 'flatten_margin':
        assert store.meta('flatten_requested') is True


def test_maker_cap_and_slippage_allowance(store):
    pair, snap, limits = scenario(store, maker_leg=1)
    r = pair['maker_reservation']
    r.update(hedge_max_usd='15.0045')
    store.pair(pair)
    store.set_meta('external_income', certificate(store, NOW, 1))
    maker = opening(pair, 1, '.15', '100', 'maker')
    limits.check_order(maker)
    with pytest.raises(ValueError, match='leg_notional_limit'):
        limits.check_order(dict(maker, price='100.01'))
    hedge = opening(pair, 0, '.15', '100.03', 'hedge')
    limits.check_order(hedge)
    with pytest.raises(ValueError, match='leg_notional_limit'):
        limits.check_order(dict(hedge, price='100.04'))
    store.set_meta('external_income', {})
    for order in (dict(maker, reserved_hedge_authorized=True), hedge):
        with pytest.raises(ValueError, match='external_income_unverifiable'):
            limits.check_order(order)

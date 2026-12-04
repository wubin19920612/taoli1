"""用离线账户、盘口和交易所复现实盘开仓卡点。"""
from dataclasses import replace
from unittest.mock import patch

import pytest

from round15_simulator import ProgramWorld
from test_auto_leverage import (BG_LEVERAGE, BG_ORDERS, BG_POSITIONS, BG_SETTINGS, BG_STRATEGIES,
                                BITGET, GATE, LeverageHTTP, events)
from test_exec import setUpModule, tearDownModule
from test_phase1_wp2 import active, enqueue, price, settings, sim
from test_phase2_wp2 import inputs
from tools.crossex_exec import engine, maker
from tools.crossex_exec.accounts import Accounts, BitgetLeverageSkipped, FeeSnapshot
from tools.crossex_exec.adapters import Bitget, CrossEx
from tools.crossex_exec.sizing import size_plan
from tools.fill_sim.core import Book, dec


def test_watch_uses_confirmed_bitget_leverage(sim):
    http = LeverageHTTP()
    http.responses[BG_SETTINGS]['symbolConfigList'][0]['leverage'] = '5'
    accounts = Accounts(CrossEx(http), Bitget(http), risk_confirmed=True, clock=sim.engine.clock)
    accounts.leverages[GATE] = '3'
    accounts.fee_snapshots = sim.accounts.fee_snapshots
    accounts.position_snapshot = sim.snapshot
    sim.engine.accounts = accounts
    assert sim.engine.live and sim.engine.executor.live
    settings(sim, watch_window_seconds=12)
    price(sim, 22)
    sim.engine.ingest(sim.trigger('leverage-watch'))
    assert active(sim) == 1 and not sim.store.all_orders()
    assert not http.writes and not sim.store.meta('leverage_set_window', [])

    sim.now[0] += 1
    price(sim, 52)
    http.calls.clear()
    timeline = []
    orig_request = http.request

    def tracked_request(method, path, *args, **kwargs):
        if method == 'GET':
            timeline.append((method, path))
        else:
            timeline.append((method, path)) if kwargs.get('before_send') is None else None
            orig_bs = kwargs.get('before_send')
            if orig_bs is not None:
                def wrapped_bs():
                    return orig_bs()
                def wrapped_on_send():
                    timeline.append((method, path))
                    return orig_bs.on_send()
                wrapped_bs.on_send = wrapped_on_send
                kwargs['before_send'] = wrapped_bs
        return orig_request(method, path, *args, **kwargs)

    # Only the controlled write (prechecks, POST, confirmation) uses private HTTP in one exact timeline.
    with patch.object(http, 'request', side_effect=tracked_request), \
            patch.object(accounts, 'check_instruments', wraps=accounts.check_instruments) as check:
        assert sim.engine.step_watch()
        assert check.call_args_list[0].kwargs == dict(use_cached_settings=True, cache_only=True)
        assert check.call_args_list[1].kwargs == dict(use_cached_settings=True, cache_only=True)
    assert timeline == [
        ('GET', BG_SETTINGS),
        ('GET', BG_STRATEGIES),
        ('GET', BG_ORDERS),
        ('GET', BG_POSITIONS),
        ('GET', BG_STRATEGIES),
        ('GET', BG_ORDERS),
        ('POST', BG_LEVERAGE),
        ('GET', BG_SETTINGS),
    ]
    assert http.writes == [(BG_LEVERAGE, dict(symbol=BITGET, category='USDT-FUTURES',
                                             marginMode='crossed', leverage='3'))]
    change, = events(sim.engine, 'LEVERAGE_SET')
    assert change['before']['leverage'] == '5' and change['result'] == 'success'
    assert active(sim) == 0 and sim.skips() == []
    assert sim.store.pairs()[0]['state'] == 'OPEN'
    assert all(venue.quantity > 0 for venue in sim.venues)


@pytest.fixture
def world():
    desk = ProgramWorld(path=':memory:')
    try:
        for inst in desk.instruments:
            inst.spec = replace(inst.spec, min_notional='5')
        desk.prices = desk.entry_prices = [dec(100), dec('100.5')]
        desk.engine.settings.update(dict(maker_enabled=1), source='admin_api')
        desk.advance()
        yield desk
    finally:
        desk.close()


def shallow_maker_books(world, maker_leg):
    bid_qty = ['.30', '.80'] if maker_leg == 0 else ['1', '.02']
    ask_qty = ['.02', '1'] if maker_leg == 0 else ['.80', '.30']
    return [Book([[str(p), bid_qty[n]]], [[str(p + dec('.01')), ask_qty[n]]], world.now, world.now)
            for n, p in enumerate(world.prices)]


def prepare_maker(world, leg):
    world.market.books = lambda _: shallow_maker_books(world, leg)
    world.accounts.maker_fee_snapshots = {world.instruments[leg].market.key: FeeSnapshot('0', world.now)}


@pytest.mark.parametrize('leg', [0, 1])
def test_passive_leg_shallow_opposite_book_places_post_only(world, leg):
    prepare_maker(world, leg)
    orders = []

    def accept(order, before_send):
        before_send()
        before_send.on_send()
        orders.append(order.copy())
        return order['cid']

    world.venues[leg].place = accept
    with pytest.raises(ValueError, match='^size_too_small$') as rejected:
        world.engine.opening_review(world.instruments, ['.0002'] * 2, world.funding(world.instruments),
                                    [10000000] * 2, dict(baseline_bps='5'))
    assert hasattr(rejected.value, 'maker_context')
    world.open()
    pair, = world.store.pairs()
    order, = orders
    assert pair['maker_phase'] == 'RESTING'
    assert (order['leg'], order['side'], order['time_in_force']) == (leg, ('buy', 'sell')[leg], 'POC')
    assert dec('14.8') <= dec(order['price']) * dec(order['quantity']) <= 15
    assert pair['sizing']['depth_usd'][leg] == '0'
    assert dec(pair['fill']['hedge_depth_mult']) >= 3


def test_maker_requires_all_routed_oi_before_reserving(world):
    prepare_maker(world, 0)
    real_size_plan = maker.size_plan

    def size_without_hedge_oi(*args, **kwargs):
        return dict(real_size_plan(*args, **kwargs), oi_legs_used=[0])

    with patch.object(maker, 'size_plan', side_effect=size_without_hedge_oi):
        world.open()
    skip, = events(world.engine, 'SKIP')
    failure, = skip['oi_failures']
    assert skip['reason'] == 'oi_missing'
    assert (failure['leg'], failure['stage'], failure['kind']) == (1, 'sizing', 'not_used_by_sizing')
    assert not world.store.pairs() and not world.store.all_orders()


def test_maker_counts_hedge_depth_inside_configured_buffer(world):
    prepare_maker(world, 0)
    books = shallow_maker_books(world, 0)
    books[1].bids = [['100.50', '.10'], ['100.42', '.70']]
    world.market.books = lambda _: books
    world.engine.settings.update(dict(maker_hedge_buffer_bps=12), source='admin_api')
    world.open()
    pair, = world.store.pairs()
    assert pair['maker_phase'] == 'RESTING' and dec(pair['fill']['quantity']) > dec('.14')
    assert dec(pair['fill']['hedge_limit_price']) < dec('100.42')
    assert dec(pair['fill']['hedge_depth_mult']) >= 3


@pytest.mark.parametrize('recovers', [True, False])
def test_watch_retries_shallow_books_until_fill_or_expiry(sim, recovers):
    settings(sim, watch_window_seconds=12, maker_enabled=1)
    sim.accounts.maker_fee_snapshots = {key: FeeSnapshot('0', sim.now[0]) for key in sim.market.mapping}
    sim.market.books = lambda _: [Book([[p, '.02']], [[str(dec(p) + dec('.01')), '.02']], sim.now[0])
                                  for p in ('100', '100.5')]
    sim.engine.ingest(sim.trigger('depth-watch'))
    item, = sim.engine._watch.values()
    assert item.last_reason == 'size_too_small'
    assert active(sim) == 1 and sim.skips() == []
    sim.now[0] += 1
    if recovers:
        price(sim, 50)
    assert sim.engine.step_watch()
    if recovers:
        assert active(sim) == 0 and sim.store.pairs()[0]['state'] == 'OPEN'
        assert len(sim.store.all_orders()) == 2 and sim.skips() == []
    else:
        assert item.last_reason == 'size_too_small' and item.attempts == 2
        assert active(sim) == 1 and sim.skips() == []
        sim.now[0] += 11
        sim.engine.step_watch()
        assert active(sim) == 0 and not sim.store.all_orders()
        assert sim.skips() == [dict(id='depth-watch', reason='size_too_small', stage='watch_expired', watch_attempts=2)]


def test_watch_merges_gaps_but_keeps_maker_spread_rejection(sim):
    settings(sim, watch_window_seconds=12, watch_max_gap_bps=0, maker_enabled=1, maker_hedge_buffer_bps=15)
    key = next(iter(sim.market.mapping))
    sim.accounts.maker_fee_snapshots = {key: FeeSnapshot('0', sim.now[0])}
    sim.market.books = lambda _: [Book([['99.99', '.02']], [['100', '.02']], sim.now[0]),
                                  Book([['100.28', '.02']], [['100.29', '.02']], sim.now[0])]
    sim.engine.ingest(sim.trigger('spread-watch'))
    item, = sim.engine._watch.values()
    assert item.last_reason == 'review_rejected' and sim.skips() == []


def test_missing_maker_fees_preserves_size_reason_and_far_gap(sim):
    settings(sim, watch_window_seconds=12, maker_enabled=1)
    sim.accounts.maker_fee_snapshots = {}
    sim.market.books = lambda _: [Book([['100', '.02']], [['100.01', '.02']], sim.now[0]) for _ in range(2)]
    sim.engine.ingest(sim.trigger('far-gap'))
    assert active(sim) == 0 and not sim.store.all_orders()
    assert sim.skips() == [dict(id='far-gap', reason='size_too_small', stage='review')]


@pytest.mark.parametrize('second,erode_sell,reason', [
    ('100.08', False, None), ('101', False, 'size_too_small'), ('100.20', True, 'review_rejected'),
])
def test_dynamic_taker_band_and_actual_vwap(sim, second, erode_sell, reason):
    trigger = sim.trigger()
    legs = list(sim.market.mapping.values())
    for inst in legs:
        inst.spec = replace(inst.spec, min_notional='25')
    asks = [['100', '.1'], [second, '5']]
    bids = [['100.48', '.001'], ['100.28', '5']] if erode_sell else [['100.48', '5']]
    sim.market.books = lambda _: [Book([['99.99', '10']], asks, sim.now[0]),
                                  Book(bids, [['100.49', '10']], sim.now[0])]
    args = (legs, ['.0002'] * 2, sim.market.funding(legs), [5000000] * 2, dict(baseline_bps='0'))
    if reason:
        with pytest.raises(ValueError, match=f'^{reason}$'):
            sim.engine.opening_review(*args)
    else:
        _, fill, _ = sim.engine.opening_review(*args)
        assert fill['buy']['levels'] == 2 and dec(fill['buy']['notional']) >= 25
        assert dec(fill['buy']['vwap']) > 100 and fill['limits'][0] == '100.12'
        assert dec(fill['net_bps']) >= 15 and dec(fill['target_net_bps']) >= 5
        pair = sim.engine.ingest(trigger)
        assert pair['state'] == 'OPEN' and sim.skips() == []
        assert all(venue.quantity == dec(fill['quantity']) for venue in sim.venues)
        # 即使初审允许吃第二档，发送时价差收窄也必须按新带宽重新定仓。
        pair['last_books'][1]['bids'] = [['100.32', '5']]
        with pytest.raises(ValueError, match='^size_too_small$'):
            sim.engine.check_send_size(pair, sim.store.all_orders(), legs, stage='release')


def test_large_top_excess_still_caps_depth_at_25_bps(sim):
    sim.trigger()
    legs = list(sim.market.mapping.values())
    sim.market.books = lambda _: [Book([['100', '10']], [['100', '.02'], ['100.26', '5']], sim.now[0]),
                                  Book([['102', '5']], [['102', '10']], sim.now[0])]
    with pytest.raises(ValueError, match='^size_too_small$'):
        sim.engine.opening_review(legs, ['.0002'] * 2, sim.market.funding(legs), [5000000] * 2, dict(baseline_bps='0'))


def sizing(args, **options):
    return size_plan(args['instruments'], args['books'], args['open_interests'], args['values'],
                     args['available_usd'], args['now'], **options)


@pytest.mark.parametrize('active_legs', [(), (0, 0), (2,), (1, 0), (False,)])
def test_invalid_active_legs(active_legs):
    with pytest.raises(ValueError, match='^invalid_active_legs$'):
        sizing(inputs(), active_depth_legs=active_legs)


def test_invalid_band_and_out_of_band_depth():
    args = inputs()
    with pytest.raises(ValueError, match='^invalid_depth_band_bps$'):
        sizing(args, depth_band_bps=-1)
    args['books'][0].asks.append(['102', '-1'])
    with pytest.raises(ValueError, match='^invalid_depth$'):
        sizing(args, depth_band_bps=0)


def test_active_book_qty_cap_never_rounds_up():
    args = inputs()
    args['books'][1].bids = [['101', '.0885']]
    args['values']['depth_fraction'] = 2
    plan = sizing(args, active_depth_legs=(1,), depth_band_bps=15)
    assert dec(plan['quantity']) == dec('.088')
    args['instruments'][0].spec = replace(args['instruments'][0].spec, min_qty='.089')
    with pytest.raises(ValueError, match='^size_too_small$'):
        sizing(args, active_depth_legs=(1,), depth_band_bps=15)


def test_maker_respects_configured_depth_fraction():
    args = inputs()
    args['maker_fees'] = {args['instruments'][0].market.key: '0'}
    args['values']['depth_fraction'] = '.01'
    quote = maker.quote_maker(**args)
    assert dec(quote['sizing']['constraints']['depth']) == dec('10.10')
    assert dec(quote['quantity']) == dec('.100')
    assert dec(quote['hedge_depth_mult']) >= 3


def test_watch_release_fee_jump_rejects_both_legs(sim):
    settings(sim, watch_window_seconds=12)
    for inst in sim.market.mapping.values():
        inst.spec = replace(inst.spec, min_notional='25')
    enqueue(sim)
    sim.now[0] += 1
    sim.market.books = lambda _: [Book([['99.99', '10']], [['100', '.1'], ['100.08', '5']], sim.now[0]),
                                  Book([['100.48', '5']], [['100.49', '10']], sim.now[0])]
    runtime = sim.engine
    low, high = ['.0002'] * 2, ['.0003875'] * 2
    send_review = engine.send_review

    def release(orders):
        with patch.object(runtime, 'fees_for', side_effect=[low, high]) as fees:
            with pytest.raises(ValueError, match='^size_too_small$') as rejected:
                runtime.check_release(list(reversed(orders)))
        assert fees.call_count == 2
        raise rejected.value

    with patch.object(runtime.executor, 'check_release', side_effect=release) as gate, \
            patch.object(runtime, 'check_send_size', wraps=runtime.check_send_size) as size, \
            patch.object(engine, 'send_review', wraps=engine.send_review) as review:
        assert runtime.step_watch()
    gate.assert_called_once()
    review.assert_called_once()
    send, early_release, final_release = size.call_args_list
    assert send.kwargs['fees'] is review.call_args.args[2]
    assert send.kwargs['now'] == review.call_args.args[3]
    assert early_release.kwargs == dict(stage='release')
    assert final_release.kwargs['fees'] is high and final_release.kwargs['now'] == sim.now[0]
    pair, = sim.store.pairs()
    assert pair['release_rejection'] == 'size_too_small'
    # 新费率下收益仍合格，拒单来自带宽收窄后第二档不能计入深度预算。
    assert dec(send_review(pair, send.args[1], high, sim.now[0])['target_net_bps']) >= 5
    skip, = sim.skips()
    assert (skip['stage'], skip['reason']) == ('release', 'size_too_small')
    assert [o['state'] for o in sim.store.all_orders()] == ['UNSENT', 'UNSENT']
    assert not any(event[0] == 'place' for event in sim.trace)


def test_depth_band_excludes_levels_beyond_unrounded_boundary():
    args = inputs()
    for inst in args['instruments']:
        inst.tick = '.1'
    args['values'].update(order_usd_max=150, depth_fraction='.5')
    args['books'][0].asks = [['100', '1'], ['100.2', '1'], ['100.3', '10']]
    args['books'][1].bids = [['100', '1'], ['99.8', '1'], ['99.7', '10']]
    plan = sizing(args, depth_band_bps=25)
    assert list(map(dec, plan['depth_usd'])) == [dec('200.2'), dec('199.8')]
    # 深度预算为 99.9 U，买腿按带内最深价 100.2 的保护限价 100.3 折算数量。
    assert dec(plan['quantity']) == dec('.996')


def test_release_reuses_exposure_before_final_clock(sim):
    runtime = sim.engine
    epoch_check = runtime._check_watch_epoch
    final_sql = []

    def finish_prechecks(pair):
        epoch_check(pair)
        sim.store.db.set_trace_callback(final_sql.append)

    def release(orders):
        try:
            with (patch.object(runtime, '_check_watch_epoch', side_effect=finish_prechecks) as epoch,
                  patch.object(engine, '_call_size_plan', wraps=engine._call_size_plan) as sizing):
                runtime.check_release(orders)
        finally:
            sim.store.db.set_trace_callback(None)
        epoch.assert_called_once()
        early, final = sizing.call_args_list
        assert early.args[4] == final.args[4] > 0

    with patch.object(runtime.executor, 'check_release', side_effect=release) as gate:
        pair = runtime.ingest(sim.trigger('release-io'))
    gate.assert_called_once()
    assert pair['state'] == 'OPEN' and final_sql == []


@pytest.mark.parametrize('stage,final', [('send', False), ('release', False), ('release', True)])
def test_watch_rejects_routed_leg_omitted_by_sizing(sim, stage, final):
    runtime = sim.engine
    settings(sim, watch_window_seconds=12)
    trigger = enqueue(sim)
    sim.now[0] += 1
    price(sim, 52)
    check_size = runtime.check_send_size

    def expire_one_leg(pair, orders, instruments, **kwargs):
        if kwargs.get('stage', 'send') == stage and (stage == 'send' or ('now' in kwargs) == final):
            pair['open_interests'][1]['at'] = sim.now[0] - 301
        return check_size(pair, orders, instruments, **kwargs)

    with patch.object(runtime, 'check_send_size', side_effect=expire_one_leg):
        assert runtime.step_watch()
    pair, = sim.store.pairs()
    market = pair['instruments'][1]['market']
    assert sim.skips() == [dict(id=trigger['id'], reason='oi_missing', stage=stage, pair_id=pair['id'],
                                oi_failures=[dict(leg=1, exchange=market['exchange'], raw_symbol=market['raw_symbol'],
                                                  stage=stage, kind='not_used_by_sizing')])]
    assert [order['state'] for order in sim.store.all_orders()] == ['UNSENT', 'UNSENT']
    assert not any(event[0] == 'place' for event in sim.trace)


@pytest.mark.parametrize('leg', [0, 1])
def test_maker_steps_down_to_own_exit_depth(leg):
    args = inputs()
    args['maker_fees'] = {args['instruments'][leg].market.key: '0'}
    if leg == 0:
        args['books'][0].bids = [['100', '.060'], ['99.99', '.0405']]
    else:
        args['books'][1].asks = [['101.01', '.060'], ['150', '.0405']]
    quote = maker.quote_maker(**args)
    assert dec(quote['quantity']) == dec('.100') < dec(quote['sizing']['stepped_down_from'])
    if leg == 1:
        assert dec(quote['min_reduce_qty']) == dec('.050')


def test_buy_maker_requires_min_notional_at_third_round_exit_price():
    args = inputs()
    buy = args['instruments'][0]
    args['maker_fees'] = {buy.market.key: '0'}
    args['books'][0].bids = [['100', '.001'], ['99.80', '10']]
    buy.spec = replace(buy.spec, min_notional='14.74')
    # 0.148 at the deepest bid passes with 3 bp (99.77) but fails with 30 bp (99.50).
    with pytest.raises(ValueError, match='^review_rejected$'):
        maker.quote_maker(**args)
    buy.spec = replace(buy.spec, min_notional='14.72')
    quote = maker.quote_maker(**args)
    assert dec(quote['min_reduce_qty']) == dec(quote['quantity']) == dec('.148')


def test_buy_maker_one_tick_exit_remains_reducible():
    args = inputs()
    buy = args['instruments'][0]
    args['maker_fees'] = {buy.market.key: '0'}
    buy.tick = '100'
    args['books'][0].asks = [['200', '10']]
    quote = maker.quote_maker(**args)
    assert dec(quote['min_reduce_qty']) == dec('.050')


@pytest.mark.parametrize('class_override', [False, True])
def test_bitget_settings_override_bypasses_and_preserves_cache(class_override):
    http = LeverageHTTP()
    accounts = Accounts(CrossEx(http), Bitget(http), risk_confirmed=True)
    original = accounts._bitget_leverage(BITGET)
    data = dict(http.responses[BG_SETTINGS], symbolConfigList=[
        dict(row, leverage='9') for row in http.responses[BG_SETTINGS]['symbolConfigList']])
    target = Bitget if class_override else accounts.bitget
    with patch.object(target, 'settings', return_value=data) as read:
        assert accounts._bitget_leverage(BITGET, use_cached_settings=True) == 9
        read.assert_called_once_with()
        read.reset_mock()
        assert accounts._bitget_leverage(BITGET, deadline=lambda: 42) == 9
    read.assert_called_once_with(deadline=42)
    assert original != 9
    with patch.object(target, 'settings', side_effect=TimeoutError):
        with pytest.raises(BitgetLeverageSkipped):
            accounts._bitget_leverage(BITGET, deadline=lambda: 42)
    assert accounts._bitget_leverage(BITGET, use_cached_settings=True, cache_only=True) == original


def test_missing_bitget_leverage_replaces_stale_cached_symbol_entry():
    http = LeverageHTTP()
    accounts = Accounts(CrossEx(http), Bitget(http), risk_confirmed=True)
    assert accounts._bitget_leverage(BITGET) is not None
    http.responses[BG_SETTINGS]['symbolConfigList'] = []
    assert accounts._bitget_leverage(BITGET, allow_missing=True) is None
    assert accounts._bitget_leverage(BITGET, allow_missing=True, use_cached_settings=True, cache_only=True) is None
    with pytest.raises(BitgetLeverageSkipped):
        accounts._bitget_leverage(BITGET, use_cached_settings=True, cache_only=True)


def test_maker_steps_down_to_hedge_depth_multiple_ceiling():
    args = inputs()
    buy = args['instruments'][0]
    args['maker_fees'] = {buy.market.key: '0'}
    args['values'].update(depth_fraction=.5, maker_min_hedge_depth_mult=3)
    args['books'][1].bids = [['101', '.36']]
    buy.spec = replace(buy.spec, min_qty='.051')
    quote = maker.quote_maker(**args)
    assert dec(quote['quantity']) == dec('.120') < dec(quote['sizing']['stepped_down_from'])
    assert dec(quote['hedge_depth_mult']) == 3


def test_static_infeasible_min_notional_skips_immediately_without_watching():
    from round15_simulator import ProgramWorld
    world = ProgramWorld(path=':memory:')
    try:
        world.engine.settings.update(dict(watch_window_seconds=12), source='admin_api')
        world.instruments[0].spec = replace(world.instruments[0].spec, min_notional='51')
        world.prices = world.entry_prices = [dec('100'), dec('100.52')]
        world.advance()
        world.open()
        assert not world.engine._watch
    finally:
        world.close()


def test_sell_maker_off_grid_ask_uses_tick_aligned_maker_price():
    args = inputs()
    sell = args['instruments'][1]
    sell.tick = '.1'
    sell.spec = replace(sell.spec, min_notional='14.96')
    args['maker_fees'] = {sell.market.key: '0'}
    args['books'][1].asks = [['101.01', '10']]
    quote = maker.quote_maker(**args)
    assert dec(quote['maker_price']) == dec('101.1')
    assert dec(quote['quantity']) * dec(quote['maker_price']) >= dec('14.96')


def test_incremental_fee_refresh_skips_fresh_bitget_symbols():
    from test_exec import instrument
    http = LeverageHTTP()
    now = [1000.0]
    accounts = Accounts(CrossEx(http), Bitget(http), clock=lambda: now[0], risk_confirmed=True)
    bg1 = instrument('bitget')
    bg2 = replace(instrument('bitget'), symbol='ETHUSDT')
    bg2.market = replace(bg2.market, raw_symbol='ETHUSDT')
    calls = []
    with patch.object(accounts.bitget, 'fee_rates', side_effect=lambda sym: (calls.append(sym) or ('.0006', '.0002'))):
        accounts.fees([bg1], prune=True)
        assert calls == ['BTCUSDT']
        calls.clear()
        now[0] += 60
        rates = accounts.fees([bg1, bg2], prune=True, max_age_seconds=2700)
        assert calls == ['ETHUSDT']
        assert set(rates) == {bg1.market.key, bg2.market.key}
        calls.clear()
        now[0] += 2800
        accounts.fees([bg1, bg2], prune=True, max_age_seconds=2700)
        assert calls == ['BTCUSDT', 'ETHUSDT']


def test_consume_triggers_prioritizes_higher_spread_candidates():
    from collections import deque
    from unittest.mock import Mock
    from tools.crossex_exec import __main__ as cli
    from tools.crossex_exec.storage import Store
    with Store(':memory:') as store:
        seen = []

        class Stub:
            last_ingest_yielded = True
            def can_open(self): return True
            def ingest(self, row):
                seen.append(row['id'])
                store.claim(row['id'], {'received_at': 1.0})

        source = Mock()
        source.poll.side_effect = [[
            {'id': 'huge', 'open_spread_pct': 10 ** 309},
            {'id': 'low', 'open_spread_pct': 0.21},
            {'id': 'high', 'open_spread_pct': 0.72},
            {'id': 'mid', 'open_spread_pct': 0.38},
        ], None, None, None]
        pending = deque()
        stub = Stub()
        for _ in range(4):
            cli.consume_triggers(stub, store, source, pending)
        assert seen == ['high', 'mid', 'low', 'huge']

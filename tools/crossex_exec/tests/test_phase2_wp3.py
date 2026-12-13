"""双通道路由和挂单生命周期的离线故障注入。"""
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from round15_simulator import ProgramWorld
from tools.crossex_exec.flatness import require_local_flat
from tools.crossex_exec.transport import APIError
from tools.fill_sim.core import Book, dec


class VenueTape:
    def __init__(self, world):
        self.world = world
        self.events = []
        self.order = None
        self.cancelled = self.bounce = self.reject = False
        self.venue = world.venues[0]
        self.place_original = self.venue.place
        self.venue.place = self.place
        self.detail_original = self.venue.detail
        self.venue.detail = self.detail
        self.venue.cancel = self.cancel
        for venue in world.venues:
            original = venue.fills
            def fills(order, original=original):
                self.events.append(('fills',order['cid']))
                return original(order)
            venue.fills = fills

    def place(self, order, before_send):
        if order.get('role') != 'maker_open':
            return self.place_original(order, before_send)
        before_send()
        before_send.on_send()
        self.order = order.copy()
        self.events.append(('place',order['cid']))
        if self.reject:
            error = APIError('rejected')
            error.post_only_cancelled = self.bounce
            raise error
        return order['cid']

    def match(self, quantity):
        row = dict(self.order, quantity=str(quantity))
        if row['cid'] not in self.venue.orders:
            self.place_original(row, lambda: None)
        else:
            data = self.venue.orders[row['cid']]
            self.venue.quantity += dec(quantity)
            data.update(filled=str(dec(data['filled'])+dec(quantity)), at=self.world.now)

    def detail(self, order, deadline=None):
        if order.get('role') != 'maker_open':
            return self.detail_original(order,deadline)
        self.events.append(('detail',order['cid']))
        filled = self.venue.orders.get(order['cid'],{}).get('filled','0')
        return dict(oid=order['cid'], filled=filled, average_price='100', rejected=False,
                    venue_state='CANCELLED' if self.cancelled or self.bounce else 'OPEN',
                    terminal=self.cancelled or self.bounce, post_only_cancelled=self.bounce)

    def cancel(self, order):
        self.events.append(('cancel',order['cid']))
        self.cancelled = True


@pytest.fixture
def desk():
    directory = TemporaryDirectory()
    world = ProgramWorld(path=Path(directory.name)/'desk.db')
    try:
        world.prices = world.entry_prices = [dec(100), dec('100.31')]
        world.instruments[1].spec = replace(world.instruments[1].spec,min_notional='3')
        world.market.books = lambda instruments: [Book([[str(world.prices[n]),'20']],
            [[str(world.prices[n]+dec('.08')),'20']],world.now,world.now)
            for inst in instruments for n in [int(inst.market.exchange=='bitget')]]
        world.engine.settings.update(dict(maker_enabled=1,convergence_fraction=.7),source='admin_api')
        world.advance()
        world.accounts.maker_fee_snapshots = {world.instruments[0].market.key:SimpleNamespace(rate='0',captured_at=world.now)}
        world.engine.executor.confirm_timeout = 2
        yield world, VenueTape(world)
    finally:
        world.close()
        directory.cleanup()


def reserve(world):
    world.open()
    pairs = list(world.store.iter_pairs())
    assert pairs, list(world.store.db.execute('SELECT value FROM triggers'))
    return pairs[-1]


def step(world, pair, delay=.26):
    world.now += delay
    world.engine.step_maker()
    return world.store.get_pair(pair['id'])


def finish(world, pair):
    for _ in range(14):
        pair = step(world,pair)
        if pair['maker_phase']=='DONE':
            return pair
    pytest.fail(str((pair['maker_phase'],world.engine.stops.reasons)))


def test_taker_priority(desk):
    world, tape = desk
    world.prices[1] = dec(102)
    world.advance()
    pair = reserve(world)
    assert pair['state']=='OPEN' and tape.order is None
    assert len(world.sends)==2


@pytest.mark.parametrize('refresh',[False,True])
def test_late_fill_hedge_then_converge(desk,refresh):
    world, tape = desk
    pair = reserve(world)
    assert pair['maker_phase']=='RESTING' and tape.order['time_in_force']=='POC'
    assert not world.engine.can_open()
    with pytest.raises(ValueError,match='local_orders_pending'):
        require_local_flat(world.store)
    if refresh:
        world.now += 5
        world.engine.refresh_accounts()
        assert world.store.meta('external_income')['reason']=='external_refresh_pending'
    world.now += .1
    tape.match('.08')
    world.engine.tick()
    pair = world.store.get_pair(pair['id'])
    assert pair['cancel_reason']=='fill_lock_cancel'
    tape.match('.02')
    assert dec(step(world,pair)['M_final'])==dec('.1')
    assert step(world,pair)['maker_phase']=='SETTLING'
    assert 'fills' not in [event for event,_ in tape.events]
    orders=world.engine.executor.orders(pair_id=pair['id'])
    hedge=next(o for o in orders if o.get('role')=='hedge_open')
    assert dec(hedge['filled'])==dec('.1') and hedge['price']==pair['maker_reservation']['hedge_limit_price']
    pair=finish(world,pair)
    assert pair['state']=='OPEN' and world.engine.risk=='RUN'
    assert dec(pair['excess_at_open'])==(world.prices[1]/world.prices[0]-1)*10000-dec(pair['baseline_at_open'])
    world.prices=[dec('100.14'),dec('100.15')]
    world.now+=1
    world.engine.track(pair)
    closed = world.store.get_pair(pair['id'])
    assert closed['state']=='CLOSED' and closed['fill_sim_close'] is not None


def test_two_partial_hedges_then_reduce(desk):
    world,tape=desk
    pair=reserve(world)
    tape.match('.12')
    world.fractions[1]=dec('.5')
    pair=finish(world,pair)
    rows=world.engine.executor.orders(pair_id=pair['id'])
    hedges=[o for o in rows if o.get('role')=='hedge_open']
    assert len({o['cid'] for o in hedges})==2
    assert [dec(o['filled']) for o in hedges]==[dec('.06'),dec('.03')]
    assert [(o['leg'],dec(o['filled'])) for o in rows if o['reduce_only']]==[(0,dec('.03'))]
    assert pair['state']=='OPEN'


@pytest.mark.parametrize('reason',['post_only_rejected','maker_ttl','maker_adverse_book','placement'])
def test_zero_fill_releases_slot(desk,reason):
    world,tape=desk
    tape.bounce=reason in ('post_only_rejected','placement')
    tape.reject=reason=='placement'
    pair=reserve(world)
    if reason=='maker_ttl':
        world.now=pair['expires_at']
    if reason=='maker_adverse_book':
        world.prices[1]=dec(99)
        world.now+=.61
    if pair['maker_phase']!='DONE':
        pair=finish(world,pair)
    assert pair['state']=='CLOSED' and pair['exit_reason']==('post_only_rejected' if tape.reject else reason)
    assert world.engine.can_open()


@pytest.mark.parametrize('phase,timeout', [('SETTLING', False), ('SETTLING', True), ('DONE', False)])
def test_flatten_waits_for_terminal_hedge_position(desk, monkeypatch, phase, timeout):
    world, tape = desk
    engine = world.engine
    pair = reserve(world)
    tape.match('.08')
    for expected in ('CANCEL_PENDING', 'HEDGE_PENDING', 'SETTLING'):
        assert step(world, pair)['maker_phase'] == expected
    if phase == 'DONE':
        assert finish(world, pair)['state'] == 'OPEN'
    world.store.set_meta('state', 'HALTING')
    original = world.accounts.position_snapshot
    def lagging_snapshot():
        snapshot = original()
        key = engine.position_key(pair, 1)
        snapshot['positions'].pop(key)
        snapshot['upnl_by_position'].pop(key)
        return snapshot

    with monkeypatch.context() as patch:
        patch.setattr(world.accounts, 'position_snapshot', lagging_snapshot)
        engine.flatten_all('circuit_breaker')
        waiting = world.store.get_pair(pair['id'])
        assert list(map(dec, waiting['remaining'])) == [dec('.08')] * 2
        assert list(map(dec, waiting['remote_remaining'])) == [dec('.08'), 0]
        assert waiting['maker_position_wait'] and not world.store.meta('position_mismatch')
        assert 'unhedged_position' not in engine.stops.reasons
        if timeout:
            world.now = waiting['maker_position_deadline']
            engine.flatten_all('circuit_breaker')
            assert world.store.meta('position_mismatch') and 'position_mismatch' in engine.stops.reasons
        if phase == 'SETTLING':
            assert not any(event == 'fills' for event, _ in tape.events)
        assert not any(s['order']['reduce_only'] for s in world.sends)
    world.now = max(engine.next_halt, world.store.get_pair(pair['id'])['next_close']) + .01 if timeout else world.now + .26
    engine.flatten_all('circuit_breaker')
    assert sorted(s['order']['leg'] for s in world.sends if s['order']['reduce_only']) == [0, 1]
    assert [v.quantity for v in world.venues] == [0, 0]


def test_one_tick_sell_reduction_still_enforces_min_notional(desk):
    world, tape = desk
    instrument = world.instruments[0]
    instrument.spec = replace(instrument.spec, min_notional='.1')
    pair = reserve(world)
    pair['remote_remaining'] = ['10', '0']
    tick = dec(instrument.tick)
    book = Book([[str(tick), '10']], [[str(2*tick), '10']], world.now, world.now)
    intent = world.engine.reduction_intent(pair, 0, 10, 30, book)
    assert dec(intent['price']) == tick and intent['reduce_only'] and intent['side'] == 'sell'
    with pytest.raises(ValueError, match='^reduction_below_min_notional$'):
        world.engine.reduction_intent(pair, 0, 9, 30, book)


@pytest.mark.parametrize('timeout', [False, True])
def test_pending_reduction_polls_once_outside_coordinator(desk, monkeypatch, timeout):
    world, tape = desk
    engine = world.engine
    pair = reserve(world)
    tape.match('.08')
    assert step(world, pair)['maker_phase'] == 'CANCEL_PENDING'
    world.prices[1] = dec('99')
    assert step(world, pair)['maker_phase'] == 'HEDGE_PENDING'
    assert step(world, pair)['maker_phase'] == 'REDUCING'
    polls = []
    def detail(order, deadline=None):
        current = world.store.get_pair(pair['id'])
        polls.append((order['cid'], current.get('pending_reduce_cid'), engine._coordinator_lock._is_owned()))
        status = tape.detail(order, deadline)
        if len(polls) == 1 or timeout and len(polls) == 2:
            status.update(terminal=False, filled='0', venue_state='OPEN')
        return status

    monkeypatch.setattr(world.venues[0], 'detail', detail)
    pending = step(world, pair)
    cid = pending['pending_reduce_cid']
    assert polls == [(cid, cid, False)] and pending['maker_reductions'] == 1
    world.now = pending['pending_reduce_deadline'] if timeout else world.now + .26
    current = step(world, pair, 0)
    assert polls == [(cid, cid, False)] * 2
    if timeout:
        assert current['maker_phase'] == 'RECOVERY' and 'unknown_order' in engine.stops.reasons
        current = step(world, pair)
    assert 'pending_reduce_cid' not in current and 'pending_reduce_deadline' not in current
    assert finish(world, pair)['state'] == 'CLOSED'
    assert len([s for s in world.sends if s['order']['reduce_only']]) == 1


def test_late_account_refresh_preserves_newer_publication(desk, monkeypatch):
    world, _ = desk
    engine = world.engine
    read = engine.read_account_snapshot
    newest = {}
    def late_read():
        older = read()
        world.now += 1
        monkeypatch.setattr(engine, 'read_account_snapshot', read)
        engine.refresh_accounts()
        engine.reconcile(use_cached_snapshot=True)
        for key in ('account_snapshot', 'account_risk_snapshot', 'external_income'):
            newest[key] = world.store.meta(key)
        return older

    monkeypatch.setattr(engine, 'read_account_snapshot', late_read)
    engine.refresh_accounts()
    assert all(world.store.meta(k) == value for k, value in newest.items())
    assert engine.account_cache.read()['captured_at'] == world.now
    assert any(e['kind'] == 'ACCOUNT_REFRESH_SUPERSEDED' for e in world.store.events())


def test_reconcile_released_contract_waits_for_new_snapshot(desk, monkeypatch):
    world, tape = desk
    pair = reserve(world)
    world.now += 1
    world.engine.refresh_accounts()
    held = world.store.meta('account_snapshot')
    monkeypatch.setattr(world.engine, '_reconcile_maker_done', lambda pair: None)
    tape.bounce = True
    assert finish(world, pair)['state'] == 'CLOSED'
    world.engine.reconcile(use_cached_snapshot=True)
    assert world.engine.risk == 'STOP'
    assert world.store.meta('external_income') == dict(verified=False, reason='external_refresh_pending', at=world.now)
    assert 'program_income_unverifiable' not in world.engine.stops.reasons
    world.engine.refresh_accounts()
    world.engine.reconcile(use_cached_snapshot=True)
    assert world.store.meta('external_income')['verified']
    assert len(world.store.meta('account_snapshot')['program_contracts']) < len(held['program_contracts'])
    assert world.engine.can_open()


def test_dust_timer_never_renews(desk):
    world,tape=desk
    pair=reserve(world)
    tape.match('.01')
    first=step(world,pair)['oldest_unhedged_at']
    tape.match('.005')
    assert step(world,pair,.75)['oldest_unhedged_at']==first
    assert step(world,pair,.26)['cancel_reason']=='dust_timeout'
    assert finish(world,pair)['state']=='CLOSED'
    assert [(row['order']['leg'],row['filled']) for row in world.sends if row['order']['reduce_only']]==[(0,dec('.015'))]


@pytest.mark.parametrize('signal',['STOP','HALTING','authorization'])
def test_blocked_hedge_reduces_instead(desk,signal):
    world,tape=desk
    pair=reserve(world)
    tape.match('.08')
    if signal=='STOP':
        world.engine.stop_file=world.path.with_name('STOP')
        world.engine.stop_file.touch()
    elif signal=='HALTING':
        world.store.set_meta('state','HALTING')
    else:
        world.store.set_meta('position_mismatch',True)
    assert finish(world,pair)['state']=='CLOSED'
    assert not any(row['order'].get('role')=='hedge_open' for row in world.sends)
    assert world.venues[0].quantity==0


@pytest.mark.parametrize('foreign',[None,'bitget','crossex'])
def test_restart_cancels_and_checks_each_venue(desk,foreign):
    world,tape=desk
    pair=reserve(world)
    tape.match('.08')
    world.accounts.validate_startup=lambda:dict(world.snapshot(),open_orders=[{'clientOid':'other'}] if foreign=='bitget' else [],
                    crossex_open_orders=[{'text':'other','symbol':'OTHER'}] if foreign=='crossex' else [])
    if foreign:
        with pytest.raises(ValueError,match='foreign_'+foreign+'_unfilled_orders'):
            world.restart()
    else:
        world.restart()
        assert finish(world,pair)['state']=='CLOSED' and world.venues[0].quantity==0
    assert ('cancel',pair['maker_cid']) in tape.events


def test_cancel_retry_deadline_and_unknown_lock(desk):
    world,tape=desk
    pair=reserve(world)
    tape.match('.05')
    assert step(world,pair)['maker_phase']=='CANCEL_PENDING'
    tape.cancelled=False
    assert step(world,pair,1.51)['cancel_count']==2
    tape.cancelled=False
    assert step(world,pair,.51)['maker_phase']=='RECOVERY'
    assert 'unknown_order' in world.engine.stops.reasons and not world.engine.can_open()
    assert len([event for event,_ in tape.events if event=='cancel'])==2


def test_retreating_cumulative_fill_never_hedges(desk):
    world,tape=desk
    pair=reserve(world)
    tape.match('.02')
    step(world,pair)
    tape.venue.orders[pair['maker_cid']]['filled']='.01'
    with pytest.raises(APIError,match='invalid_response'):
        world.engine.executor.poll_order_once(pair['maker_cid'])
    persisted=world.store.order(pair['maker_cid'])
    assert persisted['state']=='UNKNOWN' and dec(persisted['filled'])==dec('.02')
    assert step(world,pair)['maker_phase']=='RECOVERY'
    assert world.venues[1].quantity==0


@pytest.mark.parametrize('below_min', [False, 'notional', 'qty', 'unaligned_step', 'shared_below_min_qty'])
def test_reduction_failure_preserves_owned_residual(desk, below_min):
    world, tape = desk
    if below_min == 'notional':
        # 严格整腿全量平仓（.01 == remote_remaining[0]）豁免本地 min_notional，仍尝试发 reduce_only；
        # 远端零成交时必须继续保留 repair_stopped 与归属残仓。
        world.instruments[0].spec = replace(world.instruments[0].spec, min_notional='1.5')
    elif below_min == 'qty':
        # 专属账户低于 min_qty 的 CrossEx 独占整腿残仓允许走 POST /crossex/position（零成交仍保留锁与归属残仓）。
        world.engine.limits.scope = 'dedicated_account'
        world.instruments[0].spec = replace(world.instruments[0].spec, min_qty='.02')
    elif below_min == 'unaligned_step':
        # 专属账户低于 qty_step 的 CrossEx 独占整腿残仓使用未取整精确仓位走 POST /crossex/position（零成交仍保留锁与归属残仓）。
        world.engine.limits.scope = 'dedicated_account'
        world.instruments[0].spec = replace(world.instruments[0].spec, qty_step='.02', min_qty='.02')
    elif below_min == 'shared_below_min_qty':
        # 共享账户（program_scope）禁止自动走 POST /crossex/position，低于 min_qty 本地拒绝且保留锁与归属残仓。
        world.engine.limits.scope = 'program'
        world.instruments[0].spec = replace(world.instruments[0].spec, qty_step='.02', min_qty='.02')
    pair = reserve(world)
    tape.match('.01')
    world.fractions[0] = dec(0)
    pair = finish(world, pair)
    assert pair['repair_stopped'] and not world.engine.can_open()
    assert list(map(dec, pair['remote_remaining'])) == [dec('.01'), dec(0)]
    reductions = [o for o in world.engine.executor.orders(pair_id=pair['id']) if o['reduce_only']]
    assert len(reductions) == (0 if below_min == 'shared_below_min_qty' else 3)
    assert all(o['leg'] == 0 for o in reductions)


def test_limiter_delay_invalidates_hedge_book(desk):
    world,tape=desk
    pair=reserve(world)
    tape.match('.08')
    original=world.venues[1].place
    def delayed(order,before_send):
        world.now+=2
        return original(order,before_send)
    world.venues[1].place=delayed
    assert finish(world,pair)['state']=='CLOSED'
    hedge=next(o for o in world.engine.executor.orders() if o.get('role')=='hedge_open')
    assert hedge['state']=='UNSENT' and world.venues[1].quantity==0


def test_cold_prefetch_and_expired_maker_fee(desk):
    world,_=desk
    engine=world.engine
    values=engine.settings.read()['values']
    baseline=engine.baseline.require('BTC','binance','bitget')
    def prefetch():
        return engine._prefetch_review_books(world.instruments,engine.fees_for(world.instruments),baseline,
                                              values,engine.opening_limits.restricted(values))
    assert len(prefetch()[0])==2
    world.accounts.maker_fee_snapshots[world.instruments[0].market.key].captured_at-=3601
    with pytest.raises(ValueError,match='review_rejected'):
        prefetch()


def test_shadow_poc_never_reaches_venue(desk):
    world,tape=desk
    world.engine.live=world.engine.executor.live=False
    pair=reserve(world)
    assert pair['maker_phase']=='DONE' and pair['state']=='SHADOW'
    assert world.store.order(pair['maker_cid'])['state']=='SHADOW' and tape.order is None


def test_watch_uses_maker_gap_and_commits_once(desk):
    world,tape=desk
    world.engine.settings.update(dict(watch_window_seconds=12,watch_max_gap_bps=10),source='admin_api')
    world.prices[1]=dec('100.24')
    world.open()
    items=list(world.engine._watch.values())
    assert len(items)==1 and not world.store.pairs(active=True)
    world.prices[1]=dec('100.31')
    world.now+=1
    assert world.engine.step_watch() and not world.engine._watch
    pair=world.engine.active_maker_pair()
    assert pair['maker_phase']=='RESTING' and tape.order['pair_id']==pair['id']
    assert world.store.db.execute("SELECT json_extract(value,'$.pair_id') FROM triggers WHERE id=?",
                                  (items[0].trigger_id,)).fetchone()[0]==pair['id']


def test_shutdown_cancels_before_reduce_and_requires_both_lists(desk):
    world,tape=desk
    pair=reserve(world)
    tape.match('.08')
    world.now+=1
    world.venues[1].open_orders=lambda:[{'clientOid':'foreign'}]
    status=world.engine.flatten_all('shutdown')
    assert not status['verified'] and not status['program_flat']
    assert ('cancel',pair['maker_cid']) in tape.events and world.venues[0].quantity==0
    assert world.store.get_pair(pair['id'])['state']=='CLOSED'
    world.venues[1].open_orders=lambda:[]
    world.venues[0].open_orders=lambda:[{'text':'foreign','symbol':'unknown'}]
    assert not world.engine.flatten_all('shutdown')['verified']
    world.venues[0].open_orders=lambda:[]
    assert world.engine.flatten_all('shutdown')['program_flat']


def test_stale_skip_set_cannot_hide_halting_order(desk):
    world,tape=desk
    pair=reserve(world)
    world.store.set_meta('state','HALTING')
    world.engine.executor.recover(startup=False,skip_cids={pair['maker_cid']})
    assert ('cancel',pair['maker_cid']) in tape.events
    assert world.store.order(pair['maker_cid'])['state']=='TERMINAL'


def test_balanced_fills_wait_for_lagging_hedge_position(desk, monkeypatch):
    world, tape = desk
    world.engine.settings.update(dict(order_usd_max=150, maker_order_usd_max=150), source='admin_api')
    pair = reserve(world)
    assert dec(tape.order['quantity']) >= 1
    tape.match('1')
    assert step(world, pair)['maker_phase'] == 'CANCEL_PENDING'
    assert step(world, pair)['maker_phase'] == 'HEDGE_PENDING'
    assert step(world, pair)['maker_phase'] == 'SETTLING'
    orders = world.engine.executor.orders(pair_id=pair['id'])
    assert sorted((o['leg'], o['state'], dec(o['filled'])) for o in orders) == [
        (0, 'TERMINAL', 1), (1, 'TERMINAL', 1)]

    original = world.accounts.position_snapshot
    hedge_key = world.engine.position_key(pair, 1)
    def lagging_snapshot():
        snapshot = original()
        snapshot['positions'].pop(hedge_key)
        snapshot['upnl_by_position'].pop(hedge_key)
        return snapshot

    with monkeypatch.context() as patch:
        patch.setattr(world.accounts, 'position_snapshot', lagging_snapshot)
        waiting = step(world, pair)
        assert waiting['maker_phase'] == 'SETTLING'
        assert list(map(dec, waiting['remaining'])) == [1, 1]
        assert list(map(dec, waiting['remote_remaining'])) == [1, 0]
    assert step(world, pair)['settling_account_tried']
    opened = step(world, pair)
    assert (opened['maker_phase'], opened['state']) == ('DONE', 'OPEN')
    assert list(map(dec, opened['remote_remaining'])) == [1, 1]
    assert not any(o['reduce_only'] for o in world.engine.executor.orders(pair_id=pair['id']))


@pytest.mark.parametrize('risk', ['liability', 'margin'])
def test_resting_account_risk_cancels_on_next_tick(desk, monkeypatch, risk):
    world, tape = desk
    pair = reserve(world)
    assert pair['maker_phase'] == 'RESTING'
    snapshot = world.snapshot()
    if risk == 'liability':
        snapshot['liabilities'] = [dict(route='bitget', coin='USDT', liability='1')]
    else:
        snapshot['margins'][1] = '2.5'
    monkeypatch.setattr(world.accounts, 'snapshot', lambda: snapshot)
    world.now += .1
    world.engine.refresh_accounts()
    assert not world.store.meta('account_snapshot_error')
    pair = step(world, pair, .01)
    assert (pair['maker_phase'], pair['cancel_reason']) == ('CANCEL_PENDING', 'maker_risk_gate')
    assert tape.events.count(('cancel', pair['maker_cid'])) == 1
    assert world.store.order(pair['maker_cid'])['state'] != 'TERMINAL'
    assert finish(world, pair)['state'] == 'CLOSED'


def test_invalid_reduction_price_persists_attempt_and_runs_halt(desk):
    world, tape = desk
    pair = reserve(world)
    tape.match('.08')
    assert step(world, pair)['maker_phase'] == 'CANCEL_PENDING'
    world.store.set_meta('state', 'HALTING')
    assert step(world, pair)['maker_phase'] == 'REDUCING'
    world.prices[0] = dec(world.instruments[0].tick) / 2
    world.now += .26
    world.engine.tick()
    stopped = world.store.get_pair(pair['id'])
    assert (stopped['maker_phase'], stopped['maker_reductions'], stopped['repair_stopped']) == ('DONE', 1, True)
    assert stopped['next_close'] > world.now
    assert pair['id'] in world.engine.stops.reasons['unhedged_position']
    failures = [json.loads(e['value']) for e in world.store.events() if e['kind'] == 'MAKER_REDUCTION_FAILED']
    assert [(e['pair_id'], e['attempt'], e['cause']) for e in failures] == [(pair['id'], 1, 'invalid_price')]
    assert world.store.meta('flatten_status')['reason'] == 'circuit_breaker'
    assert world.store.meta('state') == 'HALTING'
    world.prices[0] = dec(100)
    world.now = max(stopped['next_close'], world.engine.next_halt) + .01
    world.engine.tick()
    assert world.store.get_pair(pair['id'])['state'] == 'CLOSED'
    assert world.store.meta('state') == 'HALTED'


@pytest.mark.parametrize('outcome', ['terminal', 'timeout', 'halt'])
def test_pending_hedge_polled_once_outside_coordinator(desk, monkeypatch, outcome):
    world, tape = desk
    engine = world.engine
    pair = reserve(world)
    tape.match('.08')
    assert step(world, pair)['maker_phase'] == 'CANCEL_PENDING'
    assert step(world, pair)['maker_phase'] == 'HEDGE_PENDING'
    hedge = world.venues[1]
    original = hedge.detail
    polls, cancels = [], []
    def detail(order, deadline=None):
        status = original(order, deadline)
        if order.get('role') == 'hedge_open':
            current = world.store.get_pair(pair['id'])
            polls.append((order['cid'], current.get('pending_hedge_cid'), engine._coordinator_lock._is_owned()))
            if len(polls) == 1 or (outcome != 'terminal' and len(polls) == 2):
                status.update(terminal=False, filled='0', venue_state='OPEN')
        return status

    def cancel(order, deadline=None):
        cancels.append((order['cid'], engine._coordinator_lock._is_owned()))

    monkeypatch.setattr(hedge, 'detail', detail)
    monkeypatch.setattr(hedge, 'cancel', cancel)
    world.now += .26
    engine.tick()
    pending = world.store.get_pair(pair['id'])
    cid = pending['pending_hedge_cid']
    assert pending['maker_phase'] == 'HEDGE_PENDING' and pending['hedge_attempts'] == 0
    assert polls == [(cid, cid, False)]
    if outcome == 'halt':
        world.store.set_meta('state', 'HALTING')
    world.now = pending['pending_hedge_deadline'] if outcome == 'timeout' else world.now + .26
    engine.tick()
    assert polls == [(cid, cid, False)] * 2
    current = world.store.get_pair(pair['id'])
    if outcome == 'terminal':
        assert (current['maker_phase'], current['hedge_attempts']) == ('SETTLING', 1)
        assert dec(current['H_filled']) == dec('.08')
        assert not cancels
    else:
        assert current['maker_phase'] == 'RECOVERY'
        world.now += .26
        engine.tick()
        assert polls == [(cid, cid, False)] * 3
        assert cancels == [(cid, False)]
        current = world.store.get_pair(pair['id'])
        assert current['maker_phase'] == 'REDUCING'
    assert 'pending_hedge_cid' not in current
    assert len([s for s in world.sends if s['order'].get('role') == 'hedge_open']) == 1


def test_pending_accounting_allows_funding_exit(desk, monkeypatch):
    world, tape = desk
    settlement = world.now + 3600
    monkeypatch.setattr(world.market, 'funding', lambda instruments: [
        dict(row, next=settlement) for row in world.funding(instruments)])
    pair = reserve(world)
    tape.match('.08')
    delayed = []
    def missing_fills(order):
        delayed.append((order['cid'], world.engine._coordinator_lock._is_owned()))
        raise APIError('not_found')

    monkeypatch.setattr(world.venues[0], 'fills', missing_fills)
    pair = finish(world, pair)
    assert delayed == [(pair['maker_cid'], False)]
    assert (pair['state'], pair['accounting_pending']) == ('OPEN', True)
    assert list(map(dec, pair['remaining'])) == list(map(dec, pair['remote_remaining'])) == [dec('.08')] * 2
    assert not world.engine.can_open()
    assert min(s['next'] for s in pair['funding']) == settlement
    world.now = settlement - 299
    world.engine.track(pair)
    closed = world.store.get_pair(pair['id'])
    assert (closed['state'], closed['exit_reason'], closed['accounting_pending']) == ('CLOSED', 'funding_exit', True)
    assert [v.quantity for v in world.venues] == [0, 0]
    assert [cid for cid, _ in delayed].count(pair['maker_cid']) == 1


def test_zero_fill_refreshes_released_contract_before_reconcile(desk, monkeypatch):
    world, tape = desk
    pair = reserve(world)
    maker_contract = ['crossex', world.instruments[0].symbol]
    hedge_contract = ['bitget', world.instruments[1].symbol]
    world.now += 5
    world.engine.refresh_accounts()
    snapshot = world.store.meta('account_snapshot')
    assert snapshot['program_contracts'] == sorted([maker_contract, hedge_contract])
    assert world.store.meta('external_income')['reason'] == 'external_refresh_pending'
    # 模拟后台账户线程已启用，协调器重签时只读取已发布的快照。
    monkeypatch.setattr(world.engine, 'workers', [SimpleNamespace(close=lambda: None)])
    world.now = pair['expires_at']
    closed = finish(world, pair)
    assert (closed['state'], closed['exit_reason']) == ('CLOSED', 'maker_ttl')
    assert dec(closed['M_final']) == 0 and tape.cancelled
    fresh = world.store.meta('account_snapshot')
    proof = world.store.meta('external_income')
    assert fresh['program_contracts'] == [maker_contract]
    assert proof['verified'] and proof['snapshot_version'] == fresh['snapshot_version'] > snapshot['snapshot_version']
    assert 'program_income_unverifiable' not in world.engine.stops.reasons
    assert not any(e['kind'] == 'ALERT' and json.loads(e['value'])['reason'] == 'program_income_unverifiable'
                   for e in world.store.events())
    assert world.engine.can_open()

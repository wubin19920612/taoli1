'''Offline coordinator, durable barrier and recovery fault injection.'''
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
import time

import pytest

from tools.fill_sim.core import dec
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.manual_open import ManualOpenService, ManualOpenError
from tools.crossex_exec.ownership import program_contracts, retain_crash_claims
from tools.crossex_exec.quote_worker import ManualQuoteWorker, QuoteCache
from tools.crossex_exec.storage import Store
from tools.crossex_exec.transport import APIError
from test_crossex_fx_pricing import _inst, _book, _funding
from test_manual_open_p0_foundation import assert_no_network_while_locked

KEY = 'a'*32
AUTH = dict(idempotency_key=KEY, actor_scope_hash='actor', session_binding_hash='session')


class Venue:
    def __init__(self):
        self.sent = []
        self.positions = {}
        self.amounts = ['0.4', '0.4']
        self.unknown = self.fail_repair = False

    def place(self, order, before_send):
        before_send()
        before_send.on_send()
        self.sent.append(order.copy())
        n = order['leg']
        q = ('0' if self.fail_repair else order['quantity']) if order['reduce_only'] else self.amounts[n]
        if q == 'reject':
            raise APIError('rejected')
        key = '|'.join(('crossex', order['instrument']['symbol'], order['position_side']))
        self.positions[key] = str(dec(self.positions.get(key, 0))+dec(q)*(-1 if order['reduce_only'] else 1))
        return order['cid']

    def detail(self, order, deadline):
        if self.unknown and order['leg']:
            raise APIError('unknown')
        qty = ('0' if self.fail_repair else order['quantity']) if order['reduce_only'] else self.amounts[order['leg']]
        return dict(terminal=True, venue_state='done', rejected=False, filled=qty, oid=order['cid'])

    def fills(self, order):
        return dict(vwap=['100','101'][order['leg']], fee='0.01', accounting_pending=False,
                    trade_ids=[order['cid']], fill_ms=10000000)


class Market:
    def __init__(self):
        self.insts = [replace(_inst(ex), category='crypto') for ex in ('binance','okx')]
        self.mapping = {i.market.key:i for i in self.insts}
        self.prices = [('99.99','100'), ('101','101.01')]
        self.rest = []

    def books(self, insts):
        self.rest.extend(i.market.exchange for i in insts)
        return [_book(*self.prices[self.insts.index(i)], 10000) for i in insts]

    def funding(self, insts):
        return [_funding(10000) for i in insts]

    def turnovers(self, insts):
        return ['2000000']*2

    def open_interests(self, insts, books):
        return ['1000000']*2


@pytest.fixture
def env(tmp_path):
    config = dict(CROSSEX_RISK_SCOPE='dedicated_account', CROSSEX_MANUAL_OPEN_MODE='live',
                  CROSSEX_MANUAL_OPEN_ENABLED='1', CROSSEX_STOP_FILE=str(tmp_path/'STOP'))
    path = tmp_path/'exec.db'
    market, venue = Market(), Venue()
    clock = [10000.]
    accounts = SimpleNamespace(cross=venue, bitget=venue, leverages={i.symbol:'3' for i in market.insts},
        fee_snapshots={k:SimpleNamespace(rate='.0002', captured_at=10000) for k in market.mapping},
        ensure_opening_leverage=Mock(), position_snapshot=lambda:dict(positions=venue.positions, captured_at=clock[0]))
    with Store(path) as s:
        e = Engine(s, market, accounts, config=config, live=True, clock=lambda:clock[0], stop_file=config['CROSSEX_STOP_FILE'])
        e.executor.confirm_timeout = .1
        e.executor.poll_interval = .005
        e.risk, e.last_reconcile = 'RUN', clock[0]
        s.set_meta('live_mode', True)
        s.event('RECONCILE', dict(risk='RUN'))
        s.set_meta('mapping', dict(at=10000, instruments={k:i.dump() for k,i in market.mapping.items()}))
        snapshot = dict(positions={}, notionals={}, margins=['10','10'], liabilities=[], upnl='0',
            equity_by_venue=dict(crossex='500',bitget='500'),
            raw_accounts=dict(crossex=dict(available_margin='300',maintenance_margin='50',margin_balance='500')))
        e.limits.initialize(snapshot)

        def publish():
            e.account_cache.publish(dict(snapshot, positions=venue.positions,
                program_contracts=[list(k) for k in sorted(program_contracts(s))]))
            s.set_meta('external_income', dict(verified=True))
        publish()
        worker = ManualQuoteWorker(QuoteCache(), e.compute_manual_preflight, clock=e.clock)
        api = ManualOpenService(path, config, quote_worker=worker, catalog_provider=e.manual_open_catalog,
                                status_projector=e.project_manual_open_status, clock=e.clock)
        try:
            yield SimpleNamespace(e=e, s=s, api=api, clock=clock, publish=publish, v=venue, m=market,
                                  row=lambda:s.get_manual_open_request(KEY))
        finally:
            worker.stop()
            e.close()


def quote(x):
    catalog = x.api.list_candidates({})
    draft = dict(client_request_id=KEY, pair_ref=catalog['items'][0]['pair_ref'],
                 catalog_revision=catalog['catalog_revision'], entry_mode='taker_taker',
                 size=dict(kind='common_base_qty', value='0.4'), max_slippage_bps='10',
                 min_net_spread_bps='0', reason='offline')
    token = x.api.start_preflight(draft, **AUTH)['preflight_token']
    for _ in range(150):
        status = x.api.get_status(KEY)
        if status['state'] != 'PREFLIGHTING':
            break
        time.sleep(.01)
    assert status['state'] == 'READY', status
    return dict(client_request_id=KEY, preflight_token=token, quote_hash=status['preview']['quote_hash'],
                confirm=True, acks={})


def accept(x):
    body = quote(x)
    assert x.api.accept_request(body, **AUTH)[0] == 202
    assert x.row()['state'] == 'ACCEPTED'
    return body


def verify(x):
    x.clock[0] += 1
    x.publish()
    x.e.reconcile_manual_open_requests()
    return x.api.get_status(KEY)


def test_live(env):
    x = env
    assert x.e.can_open()
    x.s.set_meta('auto_opening_paused', True)
    assert not x.e.can_open()
    with assert_no_network_while_locked(x.e, x.m, x.v):
        accept(x)
        x.e.run_manual_open()
    assert x.row()['state'] == 'VERIFYING', (x.row()['error_code'], x.e.executor.orders())
    assert x.api.get_status(KEY)['state'] == 'VERIFYING'
    assert len(x.v.sent) == len(program_contracts(x.s)) == 2
    assert len(x.s.pairs(active=True)) == 1
    assert all(len(o['cid']) == 32 for o in x.v.sent)
    assert verify(x)['state'] == 'OPENED'
    assert x.api.get_status(KEY)['filled_ratio'] == '1'
    assert x.s.get_open_slot() is None
    assert 80 <= x.e.limits.exposure(x.e.account_cache.read()) < 81


def test_shadow(env):
    x = env
    x.s.set_meta('manual_open_mode', 'shadow')
    accept(x)
    x.e.run_manual_open()
    assert x.row()['state'] == 'NO_FILL', x.row()['error_code']
    assert x.row()['result']['shadow']
    assert not x.v.sent and len(x.e.executor.orders(states=('SHADOW',))) == 2
    assert not x.s.db.execute("SELECT 1 FROM events WHERE kind IN ('INTENT','SENT')").fetchone()
    retain_crash_claims(x.s)
    assert not program_contracts(x.s) and not x.s.meta('program_crash_claims', [])



@pytest.mark.parametrize('phase', ['check_pair','check_release'])
@pytest.mark.parametrize('fault', ['drift','depth','funding','fx','epoch','pause','refresh','expired'])
def test_double_gate(env, phase, fault):
    x = env
    accept(x)
    original = getattr(x.e.executor, phase)
    hit = []

    def inject(orders):
        pair = x.s.get_pair(x.row()['pair_id'])
        hit.append([x.s.order(o['cid'])['state'] for o in orders])
        if fault == 'drift':
            pair['last_books'][0]['asks'][0][0] = '105'
        elif fault == 'depth':
            pair['last_books'][0]['asks'][0][1] = '.01'
        elif fault == 'funding':
            pair['funding'][0]['next'] = 10002
        elif fault == 'fx':
            x.e._trading_fx_band = Mock(side_effect=ValueError('fx_unavailable'))
        elif fault == 'epoch':
            x.e._manual_ws = lambda i: (_book('99','100',10000), [i.market.key, 2])
        elif fault == 'pause':
            x.s.event('OPENING_PAUSED', {})
            x.s.event('OPENING_RESUMED', {})
        elif fault == 'refresh':
            x.e.account_cache.publish(x.e.account_cache.read())
        else:
            x.clock[0] += 12
        x.s.pair(pair)
        return original(orders)

    setattr(x.e.executor, phase, inject)
    x.e.run_manual_open()
    assert hit == [['SENT' if phase == 'check_release' else 'INTENT']*2]
    assert not x.v.sent and not program_contracts(x.s)
    assert len(x.e.executor.orders(states=('UNSENT',))) == 2
    assert not x.s.get_open_slot()


@pytest.mark.parametrize('phase', ['ACCEPTED','DISPATCHING','INTENT','SENT','ACK','TERMINAL','VERIFYING'])
def test_restart(env, phase):
    x = env
    body = accept(x)
    if phase == 'DISPATCHING':
        x.e._manual_claim()
    elif phase in ('INTENT','SENT','ACK'):
        def crash(intents):
            if phase != 'INTENT':
                x.s.save_orders([dict(x.s.order(i['cid']), state=phase) for i in intents], phase)
            raise SystemExit
        x.e.executor.execute_pair = crash
        with pytest.raises(SystemExit):
            x.e.run_manual_open()
    elif phase in ('TERMINAL','VERIFYING'):
        reconcile = x.e.reconcile_manual_open_requests
        if phase == 'TERMINAL':
            x.e.reconcile_manual_open_requests = lambda:None
        x.e.run_manual_open()
        x.e.reconcile_manual_open_requests = reconcile
    sent = len(x.v.sent)
    retain_crash_claims(x.s)
    x.e.executor.recover()
    x.e.recover_manual_open_on_startup()
    x.e.run_manual_open()
    assert len(x.v.sent) == sent
    if phase in ('ACCEPTED','DISPATCHING'):
        assert x.row()['state'] == 'EXPIRED' and x.row()['error_code'] == 'restart_before_send'
        assert not x.s.get_open_slot()
    elif phase == 'INTENT':
        assert x.row()['state'] == 'REJECTED'
    else:
        assert x.row()['state'] == 'VERIFYING' and x.s.get_open_slot()
    assert ManualOpenService(x.api.path, x.api.config).accept_request(body, **AUTH)[0] == 200


@pytest.mark.parametrize('amounts,fail,state', [
    (['0','0'],False,'NO_FILL'), (['0.4','reject'],False,'RECOVERED_FLAT'),
    (['0.2','0.4'],False,'OPENED'), (['0.4','0'],True,'ATTENTION')])
def test_repair(env, amounts, fail, state):
    x = env
    accept(x)
    x.v.amounts, x.v.fail_repair = amounts, fail
    x.e.run_manual_open()
    status = verify(x)
    assert status['state'] == state, (status, x.e.executor.orders())
    assert bool(x.s.get_open_slot()) == fail
    assert all(o['reduce_only'] and not o.get('close_position_api') for o in x.v.sent[2:])
    if fail:
        assert len(x.v.sent) == 5 and not status['terminal']
    if state == 'OPENED':
        assert status['filled_ratio'] == '0.5'


def test_unknown_original_cid(env):
    x = env
    accept(x)
    x.v.unknown = True
    x.e.run_manual_open()
    assert x.row()['state'] == 'RECOVERING' and x.s.get_open_slot()
    x.v.unknown = False
    x.e.executor.recover()
    x.e.recover_manual_open_on_startup()
    assert verify(x)['state'] == 'OPENED'
    assert len(x.v.sent) == 2


def test_slot(env):
    x = env
    body = accept(x)
    assert x.e._opening_block() == 'manual_open_pending'
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(lambda _:x.api.accept_request(body, **AUTH)[0], range(100))) == [200]*100
        assert sum(bool(c) for c in pool.map(lambda _:x.e._manual_claim(), range(5))) == 1
    assert not x.e.can_open()
    assert not program_contracts(x.s)
    assert x.e.limits.exposure(x.e.account_cache.read()) == dec(x.s.get_open_slot()['reserved_usd'])
    with pytest.raises(ManualOpenError, match='idempotency_conflict'):
        x.api.accept_request(dict(body, acks=dict(oi_missing=True)), **AUTH)


@pytest.mark.parametrize('failure', ['stop','stale','leverage','maker'])
def test_pre_send(env, failure):
    x = env
    accept(x)
    if failure == 'stop':
        x.e.stop_file.touch()
        assert not x.e.can_open()
    elif failure == 'stale':
        x.e.account_cache.invalidate()
    elif failure == 'leverage':
        x.e.accounts.ensure_opening_leverage.side_effect = ValueError
    else:
        x.e.active_maker_pair = lambda:dict(maker_phase='RESTING')
    x.e.run_manual_open()
    if failure in ('maker','stale'):
        assert x.row()['state'] == 'ACCEPTED'
        x.clock[0] += 11
        x.e.run_manual_open()
    assert x.row()['error_code'] == dict(stop='opening_paused', stale='snapshot_pending',
        maker='maker_busy_timeout', leverage='leverage_setup_failed')[failure]
    assert not x.e.executor.orders() and not x.s.get_open_slot()


def test_lighter(env):
    x = env
    x.e.manual_prewarm = Mock()
    with pytest.raises(ValueError, match='lighter_ws_unavailable'):
        x.e._manual_books([x.m.insts[0], _inst('lighter')])
    assert not x.m.rest
    x.e.manual_prewarm.assert_called_once()


@pytest.mark.parametrize('reason', ['converged','max_age','stale_exit','funding_exit','loss_limit','adverse_spread'])
def test_exit(env, reason):
    x = env
    accept(x)
    p = x.e.run_manual_open()
    x.e.close_pair = Mock()
    p['funding_checked_at'] = 10000
    if reason == 'max_age':
        p['opened_at'] -= 7201
    if reason == 'converged':
        x.m.prices[1] = ('100','100.01')
    if reason == 'stale_exit':
        p['last_good'] = [9900]*2
        x.m.books = lambda _: [None,None]
    if reason == 'funding_exit':
        p['funding'][0]['next'] = 10100
    if reason in ('loss_limit','adverse_spread'):
        x.m.prices[1] = ('101','102.5' if reason=='loss_limit' else '101.6')
    x.e.track(p)
    if reason in ('converged','max_age'):
        x.e.close_pair.assert_not_called()
    else:
        x.e.close_pair.assert_called_once_with(p, reason)


def test_admin_close(env):
    x = env
    accept(x)
    p = x.e.run_manual_open()
    assert verify(x)['state'] == 'OPENED'
    result = x.e.manual_close_admin(p['id'], confirm=True, reason='offline')
    assert result['accepted'] and not result['allow_close_position_api']
    pair = x.s.get_pair(p['id'])
    assert pair['exit_reason'] == 'manual_close'
    x.e.recover_pair(pair)
    assert all(not dec(q) for q in x.v.positions.values())
    assert all(o['reduce_only'] and not o.get('close_position_api') for o in x.v.sent[2:])


def test_extra_remote_and_owned(env):
    x = env
    accept(x)
    pair = x.e.run_manual_open()
    with x.e.executor.ownership(x.v.sent):
        assert not x.e.needs_recovery(dict(pair, repair_stopped=True))
    x.v.positions[x.e.position_key(pair, 0)] = '1'
    assert verify(x)['state'] == 'ATTENTION'
    assert x.s.get_open_slot()
    assert not x.e.resolve_exposure(pair)
    assert pair['maker_position_wait'] and len(x.v.sent) == 2


def test_rebuild_missing_slot(env):
    x = env
    accept(x)
    p = x.e.run_manual_open()
    x.s.release_open_slot(p['id'])
    x.e.recover_manual_open_on_startup()
    assert x.s.get_open_slot()['owner_pair_id'] == p['id']
    assert verify(x)['state'] == 'OPENED'

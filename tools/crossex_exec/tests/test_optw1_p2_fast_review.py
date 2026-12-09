"""Admission, exposure and wire-reuse boundaries on a real SQLite journal."""
from contextlib import closing, contextmanager
from copy import copy, deepcopy
from decimal import Decimal, FloatOperation, Inexact, localcontext
from functools import partial
import json
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tools.fill_sim.core import day
from tools.crossex_exec import alerts, engine, limits, ws_books
from tools.crossex_exec.background import SnapshotCache
from tools.crossex_exec._parse import FrozenDict, FrozenList, freeze_json_strict, strict_json_eq
from tools.crossex_exec.external import ExternalRegistry
from tools.crossex_exec.external_fx import quote_band
from tools.crossex_exec.ownership import ProgramOwnership
from tools.crossex_exec.program_risk import journal_fingerprint, require_program_proof
from tools.crossex_exec.storage import Store
from test_optw1_preflight import review
from test_optw1_shadow_prefetch import desk
from test_phase1_wp2 import sim
from test_ws_books import instrument


FAST = 'CROSSEX_OPTW_P2_FAST_REVIEW'
NOW = 86400 * 20000 - 1  # A second before UTC midnight.
VALUES = dict(daily_loss_stop_usd=50, total_loss_stop_usd=90, max_equity_drop_usd=100)


def pending_order(store, price):
    store.save_order(dict(cid='pending', pair_id='pair', leg=0, state='ACK', position_side='long', reduce_only=False,
                          instrument=dict(market=dict(exchange='bitget'), symbol='BTCUSDT'),
                          quantity='2', filled='0', price=str(price)))


@pytest.mark.parametrize('kind, methods', [
    (dict, [('__setitem__', ('x', 3)), ('__delitem__', ('x',)), ('pop', ('x',)), ('popitem', ()),
            ('clear', ()), ('update', ({},)), ('setdefault', ('x',)), ('__ior__', ({},))]),
    (list, [('__setitem__', (0, 3)), ('__delitem__', (0,)), ('append', (3,)), ('extend', ([],)),
            ('insert', (0, 3)), ('pop', ()), ('remove', (1,)), ('clear', ()), ('reverse', ()),
            ('sort', ()), ('__iadd__', ([],)), ('__imul__', (2,))]),
])
def test_frozen_json_operations(kind, methods):
    raw = {'x': [None, True]} if kind is dict else [{'x': 1}]
    frozen = freeze_json_strict(raw)
    assert isinstance(frozen, kind) and json.dumps(frozen) == json.dumps(raw)
    for method, args in methods:
        with pytest.raises(TypeError, match='^read-only cached value$'):
            getattr(frozen, method)(*args)
    assert type(copy(frozen)) is type(deepcopy(frozen)) is kind
    assert strict_json_eq(freeze_json_strict(frozen), raw)
    assert not strict_json_eq(freeze_json_strict([True]), [1])
    assert not strict_json_eq(freeze_json_strict((True,)), [True])
    assert freeze_json_strict({('tuple',): 1}) is None
    assert freeze_json_strict({'x': (None, bytearray())}) is None


def test_snapshot_proof_immutable_and_unknown_fallback(risk):
    e, _, _ = risk
    snap, proof = e.account_cache.read_readonly_proof()
    assert proof.valid(snap, store=e.store)
    with pytest.raises(TypeError, match='^read-only cached value$'):
        snap['equity_by_venue']['bitget'] = '1'
    with pytest.raises(TypeError, match='^read-only cached value$'):
        snap['liabilities'].append('poison')
    detached = e.account_cache.read()
    detached['liabilities'].append(1)
    assert type(detached['equity_by_venue']) is dict and type(detached['liabilities']) is list
    assert snap['liabilities'] == [] and snap['equity_by_venue']['bitget'] == '500'
    assert e.store.meta('account_snapshot') == snap
    cache = SnapshotCache(e.clock)
    cache.publish({'unknown': [bytearray(b'abc')]})
    detached, fallback = cache.read_readonly_proof()
    assert fallback is None
    detached['unknown'][0].clear()
    assert cache.read()['unknown'][0] == b'abc'


def test_frozen_meta_never_enters_raw_cache_or_full_proof(risk):
    e, _, _ = risk
    store = e.store
    loss = store.meta_readonly('external_income')
    with pytest.raises(TypeError, match='^read-only cached value$'):
        loss['external_fx']['USDC']['sources'][0]['ask'] = '999'
    for reader in [store.cached_meta, lambda k: store.meta_with_revision(k)[1],
                   lambda k: store.meta_if_changed(k, None)[1]]:
        detached = reader('external_income')
        assert type(detached) is dict and type(detached['external_fx']['USDC']['sources']) is list
        detached['external_fx'].clear()
    assert require_program_proof(store, e.account_cache.read(), NOW) == loss
    assert store.meta('external_income')['external_fx']['USDC']['sources'][0]['ask'] == '1'
    assert all(type(value) not in (FrozenDict, FrozenList) for _, value in store._ro_cache.values())
    with store.transaction():
        store.set_meta('empty', [])
        with pytest.raises(TypeError, match='^read-only cached value$'):
            store.meta_readonly('empty').append(1)


def test_remote_publication_supersedes_warm_exposure(risk):
    e, _, path = risk
    pending_order(e.store, 7)
    snap, proof = e.account_cache.read_readonly_proof()
    assert e.limits.exposure_readonly(snap, _proof=proof) == 14
    with Store(path) as other:
        assert not proof.valid(snap, store=other)
        SnapshotCache(e.clock, other).publish(snap)
    with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
        e.limits.exposure_readonly(snap, _proof=proof)


def test_switch_store_at_equal_revision_revalues_pending_order(risk, tmp_path):
    e, _, _ = risk
    e.limits.scope = 'dedicated_account'
    snap, proof = e.account_cache.read_readonly_proof()
    pending_order(e.store, 3)
    assert e.limits.exposure_readonly(snap, _proof=proof) == 6
    with Store(tmp_path / 'second.db') as other:
        pending_order(other, 11)
        assert other.orders_version() == e.store.orders_version()
        e.limits.store = other
        with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
            e.limits.exposure_readonly(snap, _proof=proof)
        assert e.limits._exposure_full_cache is None
        cache = SnapshotCache(e.clock, other)
        cache.publish(snap)
        fresh, fresh_proof = cache.read_readonly_proof()
        assert fresh_proof.valid(fresh, store=other)
        assert e.limits.exposure_readonly(fresh, _proof=fresh_proof) == 22


def test_savepoint_rollback_never_issues_token(risk):
    e, _, _ = risk
    db = e.store.db
    db.execute('SAVEPOINT review')
    try:
        db.execute("INSERT INTO meta VALUES ('uncommitted', '1')")
        changes = db.total_changes
        assert e.store.mutation_token() is None
        db.execute('ROLLBACK TO review')
        assert e.store.mutation_token() is None and db.total_changes == changes
        assert e.store.meta('uncommitted') is None
    finally:
        db.execute('RELEASE review')
    assert e.store.mutation_token() is not None


@pytest.mark.parametrize('change', ['invalidate', 'bool_version'])
def test_remote_revocation_at_same_numeric_version(risk, change):
    e, _, path = risk
    snap, proof = e.account_cache.read_readonly_proof()
    pending_order(e.store, 6)
    assert e.limits.exposure_readonly(snap, _proof=proof) == 12
    with Store(path) as other:
        if change == 'invalidate':
            SnapshotCache(e.clock, other).invalidate()
            assert other.meta('account_snapshot_error')['reason'] == 'account_snapshot_unavailable'
        else:
            other.set_meta('account_snapshot_version', True)
            assert other.meta('account_snapshot_version') is True
        assert other.meta('account_snapshot_version') == snap['snapshot_version'] == 1
    with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
        e.limits.exposure_readonly(snap, _proof=proof)


def test_republication_at_read_transaction_entry(risk, monkeypatch):
    e, _, _ = risk
    cache = e.account_cache
    snap, proof = cache.read_readonly_proof()
    read_snapshot = e.store.read_snapshot
    @contextmanager
    def republish_before_begin():
        cache.publish(snap)
        with read_snapshot():
            yield
    monkeypatch.setattr(e.store, 'read_snapshot', republish_before_begin)
    with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
        e.limits.exposure_readonly(snap, _proof=proof)


def test_nested_publish_and_rollback_never_issue_proof(risk):
    e, _, _ = risk
    cache = e.account_cache
    old, proof = cache.read_readonly_proof()
    with pytest.raises(RuntimeError, match='^rollback$'), e.store.transaction():
        cache.publish(old)
        snap, nested = cache.read_readonly_proof()
        assert snap['snapshot_version'] == old['snapshot_version'] + 1
        assert type(cache.value) is dict and nested is None
        assert cache._publish_token is cache._published_owner is None
        raise RuntimeError('rollback')
    assert e.store.meta('account_snapshot_version') == old['snapshot_version']
    assert not proof.valid(old, store=e.store)
    with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
        cache.read_readonly_proof()


def test_disabled_publish_restores_mutable_snapshot(risk, monkeypatch):
    e, _, _ = risk
    cache = e.account_cache
    old, proof = cache.read_readonly_proof()
    monkeypatch.setenv(FAST, '0')
    cache.publish(old)
    assert type(cache.value) is dict and type(cache.value['notionals']) is dict
    cache.value['notionals']['bitget|BTCUSDT|long'] = '7'
    snap, current = cache.read_readonly_proof()
    assert snap['notionals'] == {'bitget|BTCUSDT|long': '7'}
    assert current is cache._publish_token is cache._published_owner is None
    assert not proof.valid(old, store=e.store)


def test_same_store_replaced_connection_revokes_proof(risk, monkeypatch):
    e, _, path = risk
    cache = e.account_cache
    snap, proof = cache.read_readonly_proof()
    pending_order(e.store, 9)
    assert e.limits.exposure_readonly(snap, _proof=proof) == 18
    with Store(path) as other, monkeypatch.context() as mp:
        mp.setattr(e.store, 'db', other.db)
        assert not proof.valid(snap, store=e.store)
        assert cache.read_readonly_proof()[1] is None
        with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
            e.limits.exposure_readonly(snap, _proof=proof)
        cache.publish(snap)
        current, new_proof = cache.read_readonly_proof()
        assert new_proof.valid(current, store=e.store)
        assert e.limits.exposure_readonly(current, _proof=new_proof) == 18


@pytest.mark.parametrize('enabled', ['0', '1'])
def test_foreign_account_cache_denied_before_equity(risk, monkeypatch, enabled):
    e, _, path = risk
    monkeypatch.setenv(FAST, enabled)
    with Store(path) as other:
        e.account_cache = SnapshotCache(e.clock, other)
        with calls_to(limits.HardLimits._check_equity) as checks:
            with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
                e.check_new_risk(VALUES, return_snapshot=False)
        assert not checks


def test_opening_review_rejects_foreign_cache_before_exposure(desk):
    e, legs, _, _ = desk
    baseline = e._require_pair_baseline(legs[0].base, legs)
    with Store(':memory:') as other:
        foreign = SnapshotCache(e.clock, other)
        foreign.publish(e.account_cache.read())
        e.account_cache = foreign
        with calls_to(limits.HardLimits._exposure) as exposures:
            with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
                e.opening_review(legs, ['.0002', '.0002'], e.market.funding(legs),
                                 e.market.turnovers(legs), baseline)
        assert not exposures


def test_constant_mutation_token_forces_durable_verification(risk, monkeypatch):
    e, _, _ = risk
    snap = e.account_cache.read()
    loss = e.store.meta('external_income')
    token = e.store.mutation_token()
    forged = Mock(return_value=token)
    monkeypatch.setattr(e.store, 'mutation_token', forged)
    assert e.limits.check_equity_details(snap, persist_unchanged=False)[2:] == (None, None)
    with calls_to(require_program_proof) as proofs:
        assert e.check_new_risk(VALUES, return_snapshot=False) is None
    assert len(proofs) == 2 and all(type(p['snapshot']) is dict for p in proofs)
    e.store.set_meta('external_income', dict(loss, verified=False))
    with pytest.raises(ValueError, match='^external_income_unverifiable$'):
        e._review_program_proof(snap, loss, token)
    forged.assert_not_called()


def test_store_switch_revokes_send_certificates_before_ttl(risk, tmp_path):
    e, _, _ = risk
    guard = e.limits
    guard._open_certs['send'] = ({}, None, (), False)
    guard._last_reserved_proof = guard._last_equity_halt = object()
    old_stops = guard.stops
    cache_names = ('_program_scope_cache', '_usdc_order_ms_cache', '_exposure_order_cache',
                   '_exposure_full_cache', '_active_pairs_res_cache', '_orders_clean_ver', '_pairs_clean_ver')
    for name in cache_names:
        setattr(guard, name, object())
    with Store(tmp_path / 'new.db') as other:
        guard.store = other
        with pytest.raises(ValueError, match='^account_snapshot_stale$'):
            guard.recheck_open_ttl('send', NOW)
        assert guard.lock is other.lock and guard.stops is not old_stops and guard.stops.store is other
        assert guard._open_certs == {} and guard._last_reserved_proof is guard._last_equity_halt is None
        assert all(getattr(guard, name) is None for name in cache_names)


def test_none_clock_sample_is_not_retried_on_cache_miss(risk):
    e, _, _ = risk
    e.limits.scope = 'dedicated_account'
    snap, proof = e.account_cache.read_readonly_proof()
    pending_order(e.store, 4)
    assert e.limits.exposure_readonly(snap, _proof=proof) == 8
    assert e.limits._exposure_full_cache is not None
    e.limits.clock = Mock(side_effect=[None, AssertionError('second clock sample')])
    with pytest.raises(ValueError, match='^account_snapshot_stale$'):
        e.limits.exposure_readonly(snap, _proof=proof)
    e.limits.clock.assert_called_once_with()


@pytest.mark.parametrize('name', ['check_equity_details', '_check_equity', 'iter_orders',
                                  'meta_if_changed', 'meta_readonly', 'read_readonly'])
def test_review_hooks_force_detached_full_check(risk, monkeypatch, name):
    e, _, _ = risk
    owner = (e.limits if 'equity' in name else e.account_cache if name == 'read_readonly' else e.store)
    monkeypatch.setattr(owner, name, Mock(wraps=getattr(owner, name)))
    with calls_to(require_program_proof) as proofs:
        assert e.check_new_risk(VALUES, return_snapshot=False) is None
    assert len(proofs) == 2
    assert all(type(p['snapshot']) is dict for p in proofs)


def test_mixed_clock_trap_and_single_read_after_clock_reversal(risk):
    e, _, _ = risk
    pending_order(e.store, 4)
    snap, proof = e.account_cache.read_readonly_proof()
    clock = Mock(side_effect=[float(NOW + 2), Decimal(NOW + 3), float(NOW + 1)])
    e.limits.clock = clock
    with localcontext() as ctx, calls_to(limits.notional_values) as valuations:
        ctx.traps[FloatOperation] = True
        for i, count in enumerate((1, 1, 2), start=1):
            assert e.limits.exposure_readonly(snap, _proof=proof) == 8
            assert clock.call_count == i and len(valuations) == count


def test_proof_account_ttl_expires_before_fx_ttl(risk):
    e, clock, _ = risk
    e.limits.scope = 'dedicated_account'
    pending_order(e.store, 4)
    snap, proof = e.account_cache.read_readonly_proof()
    assert e.limits.exposure_readonly(snap, _proof=proof) == 8
    clock[0] = NOW + 10
    with calls_to(limits.notional_values) as valuations:
        assert e.limits.exposure_readonly(snap, _proof=proof) == 8
        assert not valuations
    clock[0] = NOW + Decimal('10.000001')
    with pytest.raises(ValueError, match='^account_snapshot_stale$'):
        e.limits.exposure_readonly(snap, _proof=proof)


def test_cross_store_proof_rejects_without_acquiring_foreign_cache_lock(risk, tmp_path):
    e, _, _ = risk
    snap, proof = e.account_cache.read_readonly_proof()
    called = []
    class ExplodingLock:
        def __enter__(self):
            called.append(True)
            raise AssertionError('must not acquire foreign cache lock')
        def __exit__(self, *args):
            return False
    e.account_cache.lock = ExplodingLock()
    with Store(tmp_path / 'other.db') as other:
        assert not proof.valid(snap, store=other)
        assert not called


def test_mutation_token_binds_sqlite_connection_identity(risk, tmp_path):
    e, _, _ = risk
    t1 = e.store.mutation_token()
    with Store(tmp_path / 'other.db') as other:
        t2 = other.mutation_token()
        assert t1 is not None and t2 is not None
        assert t1[0] is e.store.db and t2[0] is other.db
        assert t1 != t2


def test_program_review_clock_error_propagates(risk):
    e, _, _ = risk
    e.clock = Mock(side_effect=[RuntimeError('clock failed'), NOW])
    with pytest.raises(RuntimeError, match='^clock failed$'), calls_to(require_program_proof) as proofs:
        e._review_program_proof(e.account_cache.value, {}, e.store.mutation_token())
    e.clock.assert_called_once_with()
    assert not proofs


def test_denied_version_probe_revalues_detached_snapshot(risk):
    e, _, _ = risk
    pending_order(e.store, 5)
    snap, proof = e.account_cache.read_readonly_proof()
    assert e.limits.exposure_readonly(snap, _proof=proof) == 10
    denied = []
    def authorize(action, table, column, db, trigger):
        if action == sqlite3.SQLITE_READ and table == 'pragma_data_version':
            denied.append(column)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    e.store.db.set_authorizer(authorize)
    with calls_to(limits.program_notionals) as projections:
        assert e.limits.exposure_readonly(snap, _proof=proof) == 10
    assert denied and len(projections) == 1
    assert type(projections[0]['snapshot']) is dict


def test_liability_status_uses_direct_meta():
    store = SimpleNamespace(meta_readonly=Mock(return_value=True),
                            meta=Mock(return_value=[['gate', 'BINANCE', 'USDT', '2', True]]))
    assert limits._external_liability_prior(store) == (True, {('gate', 'BINANCE', 'USDT', '2')})
    store.meta_readonly.assert_called_once_with('external_liability_active', False)
    store.meta.assert_called_once_with('external_liability_status', [])


@contextmanager
def calls_to(fn):
    """Count original calls without replacing a method and disabling its fast path."""
    calls = []
    previous = sys.getprofile()
    def profile(frame, event, arg):
        if event == 'call' and frame.f_code is fn.__code__:
            calls.append(frame.f_locals.copy())
        if previous is not None:
            previous(frame, event, arg)
    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def sources(at):
    return [dict(venue=venue, base='USDC', quote='USDT', market_type='spot', symbol=symbol,
                 at=str(at), received_at=str(at), bid='1', ask='1')
            for venue, symbol in [('okx', 'USDC-USDT'), ('bitget', 'USDCUSDT')]]


@pytest.fixture
def risk(tmp_path, monkeypatch):
    monkeypatch.setenv(FAST, '1')
    path = tmp_path / 'review.db'
    with Store(path) as store:
        clock = [NOW]
        e = engine.Engine.__new__(engine.Engine)
        e.phase3_mode, e.store, e.clock = 2, store, lambda: clock[0]
        e.account_cache = SnapshotCache(e.clock, store)
        equity = dict(bitget='500', crossex='500')
        e.account_cache.publish(dict(equity_by_venue=equity, liabilities=[], positions={}, notionals={}))
        store.set_meta('account_equity_baseline', equity)
        e.limits = limits.HardLimits(store, e.account_cache.read, clock=e.clock)
        store.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            snapshot_version=e.account_cache.version, revision=0, equity_revision=0,
            captured_at=NOW, day=day(NOW), program_journal=journal_fingerprint(store),
            program_daily='0', program_total='0', external_fx={'USDC': quote_band('USDC', sources(NOW-60), NOW)}))
        # Establish the observation before measuring proof reuse on an unchanged journal.
        assert not e.limits.check_equity(e.account_cache.read(), persist_unchanged=False)
        yield e, clock, path


def update_other(path, key, value):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                   (key, json.dumps(value)))


@pytest.mark.parametrize('hook', ['meta', 'meta_with_revision', 'cached_meta', 'disabled'])
def test_readonly_meta_identity_and_fallback(risk, monkeypatch, hook):
    e, _, _ = risk
    store = e.store
    key = 'account_equity_baseline'
    cached = store.meta_readonly(key)
    assert cached is store.meta_readonly(key)
    if hook == 'disabled':
        monkeypatch.setenv(FAST, '0')
    else:
        spy = Mock(wraps=getattr(store, hook))
        monkeypatch.setattr(store, hook, spy)
    detached = store.meta_readonly(key)
    if hook != 'disabled':
        spy.assert_called_once()
    assert detached == cached and detached is not cached
    detached.clear()
    assert store.meta_readonly(key) == cached


def test_proof_nested_copy_and_borrow(risk):
    e, _, _ = risk
    snap = e.account_cache.value
    cached = e.store.meta_readonly('external_income')
    owned = require_program_proof(e.store, snap, NOW)
    assert owned == cached
    owned['external_fx']['USDC']['sources'][0]['ask'] = '99'
    owned['program_daily'] = '99'
    with patch('tools.crossex_exec.program_risk.copy.deepcopy', side_effect=AssertionError('copied')):
        assert require_program_proof(e.store, snap, NOW, readonly=True) is cached
    assert cached['external_fx']['USDC']['sources'][0]['ask'] == '1'
    assert cached['program_daily'] == '0'


@pytest.mark.parametrize('with_proof', [False, True])
def test_readonly_snapshot_freshness_and_manual_assignment(risk, with_proof):
    e, clock, _ = risk
    cache = e.account_cache
    published = cache.read_readonly()
    assert cache.is_published(published) and published is cache.value
    cache.value = deepcopy(published)
    with patch.object(cache, 'clock', side_effect=[NOW + 10, NOW + 11]) as clock_read:
        if with_proof:
            detached, proof = cache.read_readonly_proof()
            assert proof is None
        else:
            detached = cache.read_readonly()
        clock_read.assert_called_once_with()
    assert detached == cache.value and not cache.is_published(detached)
    detached['equity_by_venue'].clear()
    assert cache.value['equity_by_venue'] == published['equity_by_venue']
    clock[0] += 10.001
    with pytest.raises(ValueError, match='^account_snapshot_stale$'):
        cache.read_readonly()
    clock[0] = NOW
    e.store.set_meta('account_snapshot_version', cache.version+1)
    with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
        cache.read_readonly()


@pytest.mark.parametrize('enabled, count', [('0', 2), ('1', 1)])
def test_internal_and_public_risk_results(risk, monkeypatch, enabled, count):
    e, _, _ = risk
    monkeypatch.setenv(FAST, enabled)
    with calls_to(require_program_proof) as proof:
        assert e.check_new_risk(VALUES, return_snapshot=False) is None
    assert len(proof) == count
    assert (proof[0]['snapshot'] is e.account_cache.value) == (enabled == '1')
    result = e._check_review_risk(VALUES)
    result['equity_by_venue'].clear()
    assert e.account_cache.value['equity_by_venue'] == dict(bitget='500', crossex='500')


@pytest.mark.parametrize('edge, reason', [
    ('ttl', 'external_income_unverifiable'), ('day', 'external_income_unverifiable'),
    ('fx', 'external_fx_stale'), ('revoke', 'external_income_unverifiable'),
    ('local_revoke', 'external_income_unverifiable'),
    ('snapshot_error', 'external_income_unverifiable'), ('missing', 'external_income_unverifiable'),
])
def test_second_proof_on_changed_evidence(risk, monkeypatch, edge, reason):
    e, clock, path = risk
    # Isolate the time limits so an unrelated boundary cannot make the test pass.
    value = e.store.meta('external_income')
    if edge != 'fx':
        value['external_fx'] = {}
    if edge == 'ttl':
        value['captured_at'] -= 10
    if edge == 'missing':
        value.update(verified=False, reason='external_refresh_pending')
    e.store.set_meta('external_income', value)
    review_proof = e._review_program_proof
    def between(snapshot, loss, token):
        assert (loss is None) == (edge == 'missing')
        if edge in ('ttl', 'fx'):
            clock[0] += 0.5
        elif edge == 'day':
            clock[0] += 1
        elif edge == 'revoke':
            update_other(path, 'external_income', dict(value, verified=False, reason='external_refresh_pending'))
        elif edge == 'local_revoke':
            e.store.set_meta('external_income', dict(value, verified=False, reason='external_refresh_pending'))
        elif edge == 'snapshot_error':
            e.store.set_meta('account_snapshot_error', 'revoked')
        return review_proof(snapshot, loss, token)
    monkeypatch.setattr(e, '_review_program_proof', between)
    with calls_to(require_program_proof) as proof, pytest.raises(ValueError, match='^'+reason+'$') as err:
        e.check_new_risk(VALUES, return_snapshot=False)
    assert len(proof) == 2 and proof[-1]['now'] == clock[0]
    assert err.value.refresh_pending is (edge in ('revoke', 'local_revoke', 'missing'))


def test_revoke_before_details_returns(risk):
    e, _, path = risk
    details_results = []
    revoked = False
    def profiler(frame, event, arg):
        nonlocal revoked
        if event == 'return' and frame.f_code is limits.HardLimits._check_equity.__code__ and not revoked:
            revoked = True
            update_other(path, 'external_attribution_revision', 1)
        elif event == 'return' and frame.f_code is limits.HardLimits.check_equity_details.__code__:
            details_results.append(arg)
    old_profiler = sys.getprofile()
    sys.setprofile(profiler)
    try:
        with pytest.raises(ValueError, match='external_income_unverifiable') as err:
            e.check_new_risk(VALUES, return_snapshot=False)
    finally:
        sys.setprofile(old_profiler)
    assert revoked and len(details_results) == 1
    assert details_results[0][2] is None and details_results[0][3] is None
    assert err.value.refresh_pending is False


def test_mutation_token_detects_raw_writes_and_closed_store(tmp_path):
    path = tmp_path / 'token.db'
    with Store(path) as store:
        original = store.mutation_token()
        store.db.execute("INSERT INTO meta VALUES ('raw_token', '1')")
        local = store.mutation_token()
        assert original[0] is local[0] and original[1] == local[1] and original[2] < local[2]
        update_other(path, 'raw_token', 2)
        remote = store.mutation_token()
        assert local[0] is remote[0] and local[1] != remote[1] and local[2] == remote[2]
    assert store.mutation_token() is None


@pytest.mark.parametrize('failed_sample', [1, 2])
def test_token_failure_forces_full_program_review(risk, failed_sample):
    e, _, _ = risk
    samples = []
    def authorize(action, name, arg, db, trigger):
        if (action == sqlite3.SQLITE_PRAGMA and name == 'data_version'
                and sys._getframe(1).f_code is Store.mutation_token.__code__):
            samples.append(name)
            if len(samples) == failed_sample:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    e.store.db.set_authorizer(authorize)
    with calls_to(require_program_proof) as proofs:
        assert e.check_new_risk(VALUES, return_snapshot=False) is None
    assert len(samples) == failed_sample
    assert [p['readonly'] for p in proofs] == [True, False]


def test_local_revocation_during_reuse_checks(risk, monkeypatch):
    e, _, _ = risk
    verify_fx = engine.require_fresh_fx
    def revoke(proofs, now):
        verify_fx(proofs, now)
        e.store.set_meta('external_income', dict(verified=False, reason='external_refresh_pending'))
    monkeypatch.setattr(engine, 'require_fresh_fx', revoke)
    with pytest.raises(ValueError, match='^external_income_unverifiable$') as error:
        e.check_new_risk(VALUES, return_snapshot=False)
    assert error.value.refresh_pending is True


def test_public_equity_details_detach_debts_and_loss(risk, monkeypatch):
    e, _, _ = risk
    shared_debts = {'external': [], 'blocking': []}
    monkeypatch.setattr(e.limits, 'liabilities', lambda snapshot: shared_debts)
    breached, debts, loss, token = e.limits.check_equity_details(
        e.account_cache.value, persist_unchanged=False)
    assert not breached and token == e.store.mutation_token()
    debts['blocking'].append('changed')
    loss['external_fx']['USDC']['sources'][0]['ask'] = '99'
    assert shared_debts['blocking'] == []
    assert e.store.meta_readonly('external_income')['external_fx']['USDC']['sources'][0]['ask'] == '1'


def test_custom_account_cache_runs_full_verifier(risk):
    e, _, _ = risk
    custom = SimpleNamespace(read=Mock(wraps=e.account_cache.read))
    e.account_cache = custom
    with calls_to(require_program_proof) as proofs, calls_to(e.limits.check_equity_details) as details:
        assert e.check_new_risk(VALUES, return_snapshot=False) is None
    assert len(proofs) == 2 and not details
    custom.read.assert_called_once_with()


@pytest.mark.parametrize('hook', ['read', 'check_equity', 'liabilities', 'equities', 'engine_proof', 'limits_proof'])
def test_risk_hooks_use_original_interfaces(risk, monkeypatch, hook):
    e, _, _ = risk
    owner = {'read': e.account_cache, 'check_equity': e.limits, 'liabilities': e.limits, 'equities': e.limits,
             'engine_proof': engine, 'limits_proof': limits}[hook]
    name = 'require_program_proof' if hook.endswith('_proof') else hook
    original = getattr(owner, name)
    def legacy_proof(store, snapshot, now):
        return original(store, snapshot, now)
    spy = Mock(side_effect=legacy_proof if hook.endswith('_proof') else original)
    monkeypatch.setattr(owner, name, spy)
    with calls_to(require_program_proof) as proofs:
        assert e.check_new_risk(VALUES, return_snapshot=False) is None
    assert spy.called and all(p['snapshot'] is not e.account_cache.value for p in proofs)
    assert len(proofs) == 2


def test_recheck_fx_in_callers_decimal_context(risk):
    e, _, _ = risk
    rows = sources(NOW)
    for row in rows:
        row.update(bid='1.23456789', ask='1.23456789')
    proof = e.store.meta('external_income')
    proof['external_fx'] = {'USDC': quote_band('USDC', rows, NOW)}
    e.store.set_meta('external_income', proof)
    with localcontext() as ctx:
        ctx.prec = 4
        with calls_to(require_program_proof) as calls, pytest.raises(ValueError, match='external_fx_evidence') as err:
            e.check_new_risk(VALUES, return_snapshot=False)
    assert [call['readonly'] for call in calls] == [True, False]
    assert err.value.refresh_pending is False


@pytest.mark.parametrize('field, value', [('snapshot_version', -1), ('program_daily', 'NaN'),
                                        ('program_total', 'Infinity')])
def test_unusable_details_recheck_durable_proof(risk, monkeypatch, field, value):
    e, _, _ = risk
    review_proof = e._review_program_proof
    def changed(snapshot, proof, token):
        assert proof is not None and token is not None
        return review_proof(snapshot, dict(proof, **{field: value}), token)
    monkeypatch.setattr(e, '_review_program_proof', changed)
    with calls_to(require_program_proof) as calls:
        assert e.check_new_risk(VALUES, return_snapshot=False) is None
    assert len(calls) == 2


@pytest.mark.parametrize('field, value, reason', [
    ('program_daily', '-50', 'runtime_loss_limit'), ('program_total', '-90', 'runtime_loss_limit'),
    ('program_total', '-25', 'runtime_equity_limit'),
])
def test_reused_proof_keeps_runtime_thresholds(risk, field, value, reason):
    e, _, _ = risk
    proof = e.store.meta('external_income')
    proof[field] = value
    e.store.set_meta('external_income', proof)
    with pytest.raises(ValueError, match=reason):
        e.check_new_risk(dict(VALUES, max_equity_drop_usd=25), return_snapshot=False)


@pytest.mark.parametrize('deny_token', [False, True])
def test_equity_halt_committed_before_flatten_and_alert_is_detached(risk, monkeypatch, deny_token):
    e, _, path = risk
    prior = e.store.meta_readonly('account_equity_baseline')
    e.store.set_meta('external_income', dict(e.store.meta('external_income'), program_total='-150'))
    def alert(reason, *, details, event_kind):
        assert reason == 'account_equity_drop' and event_kind == 'EQUITY_HALT'
        details['baseline'].clear()
        details['current'].clear()
    def flatten(reason):
        assert reason == 'account_equity_drop'
        with closing(sqlite3.connect(path)) as other:
            assert json.loads(other.execute("SELECT value FROM meta WHERE key='state'").fetchone()[0]) == 'HALTING'
    monkeypatch.setattr(e.limits, 'alert', Mock(side_effect=alert))
    monkeypatch.setattr(e, 'flatten_all', Mock(side_effect=flatten))
    denied = []
    def authorizer(action, name, arg, db, trigger):
        if deny_token and action == sqlite3.SQLITE_PRAGMA and name == 'data_version':
            denied.append(name)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    e.store.db.set_authorizer(authorizer)
    with pytest.raises(ValueError, match='^account_equity_halt$'):
        e.check_new_risk(VALUES, return_snapshot=False)
    assert e.limits.alert.call_count == e.flatten_all.call_count == 1
    assert denied == (['data_version'] if deny_token else [])
    assert prior == e.store.meta_readonly('account_equity_current') == dict(bitget='500', crossex='500')


@pytest.mark.parametrize('persist', [False, True])
def test_mutating_debt_callbacks_and_store_writes(risk, monkeypatch, persist):
    e, _, _ = risk
    debt = dict(route='crossex', exchange_type='BINANCE', coin='USDT', details=['original'])
    e.account_cache.publish(dict(e.account_cache.read(), liabilities=[debt]))
    snap = e.account_cache.read_readonly()
    def debts(snapshot):
        return dict(external=snapshot['liabilities'], blocking=snapshot['liabilities'])
    def mutate(details):
        details['assets'][0]['details'].append('callback')
    def emit(store, clock, kind, details, **kwargs):
        mutate(details)
    def alert(kind, *, details, event_kind):
        mutate(details)
    original_write = e.store.set_meta
    def write(key, value):
        original_write(key, value)
        if key == 'liabilities':
            value[0]['details'].append('write')
        if key == 'liability_attribution':
            value['blocking'][0]['details'].append('write')
        if key == 'account_equity_current':
            value.clear()
    monkeypatch.setattr(e.store, 'set_meta', write)
    monkeypatch.setattr(e.limits, 'liabilities', debts)
    monkeypatch.setattr(alerts, 'emit', Mock(side_effect=emit))
    monkeypatch.setattr(e.limits, 'alert', Mock(side_effect=alert))
    assert not e.limits.check_equity(snap, persist_unchanged=persist)
    assert e.limits.alert.call_count == alerts.emit.call_count == 1
    assert snap['liabilities'] == e.store.meta_readonly('liabilities') == [debt]
    assert e.store.meta_readonly('liability_attribution')['external'] == [debt]


@pytest.mark.parametrize('change', ['program_crash_claims', 'external_contracts', 'account_snapshot_version',
                                   'orders', 'pairs', 'connection', 'context', 'clock', 'identity'])
def test_exposure_full_key_invalidation(risk, change):
    e, clock, path = risk
    snap, proof = e.account_cache.read_readonly_proof()
    exposure = partial(e.limits.exposure_readonly, _proof=proof)
    if change == 'clock':
        clock[0] = NOW + 1
    with localcontext() as ctx, calls_to(ProgramOwnership.split) as split:
        assert exposure(snap) == exposure(snap) == 0
        assert len(split) == 1
        if change == 'program_crash_claims':
            e.store.set_meta(change, [['bitget', 'BTCUSDT']])
        elif change == 'external_contracts':
            e.store.set_meta(change, {})
        elif change == 'account_snapshot_version':
            e.store.set_meta(change, 2)
            with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
                exposure(snap)
            assert len(split) == 1
            return
        elif change == 'orders':
            e.store.save_order(dict(cid='o1', state='SHADOW'))
        elif change == 'pairs':
            e.store.pair(dict(id='p1', state='SHADOW'))
        elif change == 'connection':
            update_other(path, 'unrelated', 42)
        elif change == 'context':
            ctx.prec = 80
        elif change == 'clock':
            clock[0] -= .001
        else:
            snap = deepcopy(snap)
            with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
                exposure(snap)
            assert len(split) == 1
            return
        assert exposure(snap) == exposure(snap) == 0
        assert len(split) == 2


def test_mutable_exposure_never_reuses_full_result(risk):
    e, _, _ = risk
    e.limits.scope = 'dedicated_account'
    snap = e.account_cache.read()
    assert e.limits.exposure(snap) == 0
    snap['notionals']['bitget|BTCUSDT|long'] = '5'
    assert e.limits.exposure(snap) == 5
    assert e.limits._exposure_full_cache is None


@pytest.mark.parametrize('mode', ['missing', 'impostor', 'other_snapshot', 'republished', 'manual'])
def test_exposure_requires_current_publication_proof(risk, mode):
    e, _, _ = risk
    e.limits.scope = 'dedicated_account'
    snap, proof = e.account_cache.read_readonly_proof()
    if mode in ('missing', 'impostor', 'other_snapshot'):
        snap = deepcopy(snap)
        if mode == 'missing':
            proof = None
        elif mode == 'impostor':
            proof = SimpleNamespace(valid=lambda value: True)
    elif mode == 'republished':
        e.account_cache.publish(dict(snap, notionals={'bitget|BTCUSDT|long': '5'}))
    else:
        e.account_cache.value = deepcopy(snap)
    if mode in ('other_snapshot', 'republished', 'manual'):
        with pytest.raises(ValueError, match='^account_snapshot_superseded$'):
            e.limits.exposure_readonly(snap, _proof=proof)
        if mode == 'republished':
            fresh, fresh_proof = e.account_cache.read_readonly_proof()
            assert fresh_proof.valid(fresh, store=e.store)
            assert e.limits.exposure_readonly(fresh, _proof=fresh_proof) == 5
        return
    assert e.limits.exposure_readonly(snap, _proof=proof) == 0
    snap['notionals']['bitget|BTCUSDT|long'] = '5'
    assert e.limits.exposure_readonly(snap, _proof=proof) == 5
    assert e.limits._exposure_full_cache is None


@pytest.mark.parametrize('as_band', [False, True])
def test_trading_fx_band_detaches_nested_sources(risk, as_band):
    e, _, _ = risk
    rows = sources(NOW)
    raw = engine.trading_fx_band('USDC', rows, NOW) if as_band else rows
    e.account_cache.publish(dict(e.account_cache.read(), external_fx={'USDC': raw}))
    legs = [SimpleNamespace(spec=SimpleNamespace(quote='USDC'))]
    band = e._trading_fx_band(legs, NOW)
    band['sources'][0]['ask'] = '99'
    band['sources'].pop()
    assert e.account_cache.value['external_fx']['USDC'] == raw


def test_program_scope_uses_meta_if_changed_hook(risk, monkeypatch):
    e, _, _ = risk
    e.limits.scope = 'dedicated_account'
    assert not e.limits.program_scope
    known = e.limits._program_scope_cache[1]
    next_revision = (known[0] + 1, True)
    hook = Mock(side_effect=[(next_revision, {'contract': 1}, True), (next_revision, None, False)])
    monkeypatch.setattr(e.store, 'meta_if_changed', hook)
    assert e.limits.program_scope and e.limits.program_scope
    assert [c.args for c in hook.call_args_list] == [
        ('external_contracts', known, {}), ('external_contracts', next_revision, {})]


def test_zero_liability_anchor_rereads_transaction_directly(risk, monkeypatch):
    e, _, _ = risk
    key = limits.USDC_LIABILITY_ZERO_KEY
    e.store.set_meta(key, {'LIGHTER|USDC': NOW + 1})
    reads = []
    def cached(name, default=None):
        assert name == key
        reads.append(e.store.db.in_transaction)
        return {}
    monkeypatch.setattr(e.store, 'cached_meta', cached)
    e.limits._record_zero_usdc_liabilities(dict(captured_at=NOW, liabilities=[],
        raw_accounts={'crossex': {'assets': [dict(exchange_type='HYPERLIQUID', coin='USDC', liability=0)]}}))
    assert reads == [False]
    assert e.store.meta(key) == {'HYPERLIQUID|USDC': NOW, 'LIGHTER|USDC': NOW + 1}


def test_warm_fx_exposure_replays_decimal_inexact_for_each_source(risk):
    e, clock, _ = risk
    e.limits.scope = 'dedicated_account'
    clock[0] = 101
    rows = sources(101)
    rows[1].update(at='100', received_at='101')
    e.account_cache.publish(dict(e.account_cache.value,
                                notionals={'bitget|BTCUSDC|long': '3'}, external_fx={'USDC': rows}))
    snap, proof = e.account_cache.read_readonly_proof()
    with localcontext() as ctx:
        ctx.prec = 50
        ctx.traps[Inexact] = True
        assert e.limits.exposure_readonly(snap, _proof=proof) > 0
        assert e.limits._exposure_full_cache is not None
        clock[0] = Decimal('101.' + '0' * 51 + '1')
        with pytest.raises(Inexact):
            e.limits.exposure(snap)
        with pytest.raises(Inexact):
            e.limits.exposure_readonly(snap, _proof=proof)


@pytest.mark.parametrize('enabled', ['0', '1'])
def test_opening_cap_error_precedes_stale_snapshot(desk, monkeypatch, enabled):
    e, legs, _, _ = desk
    monkeypatch.setenv(FAST, enabled)
    baseline = e._require_pair_baseline(legs[0].base, legs)
    config = e.settings.read()
    config['values']['max_total_open_usd'] = 'invalid'
    e.account_cache.at = e.clock() - 11
    with pytest.raises(ValueError, match='^invalid_number$'):
        e.opening_review(legs, ['.0002', '.0002'], e.market.funding(legs), e.market.turnovers(legs), baseline, config)


@pytest.mark.parametrize('mode', ['published', 'manual', 'read_hook', 'exposure_hook', 'disabled',
                                  'read_readonly_proof', 'exposure_readonly'])
def test_opening_review_borrows_only_published_account_snapshot(desk, monkeypatch, mode):
    e, legs, _, _ = desk
    monkeypatch.setenv(FAST, '0' if mode == 'disabled' else '1')
    if mode == 'manual':
        e.account_cache.value = deepcopy(e.account_cache.value)
    elif mode in ('read_readonly_proof', 'exposure_readonly'):
        owner = e.limits if mode == 'exposure_readonly' else e.account_cache
        monkeypatch.setattr(owner, mode, Mock(side_effect=AssertionError('hook bypass failed')))
    elif mode in ('read_hook', 'exposure_hook'):
        owner, name = (e.account_cache, 'read') if mode == 'read_hook' else (e.limits, 'exposure')
        monkeypatch.setattr(owner, name, Mock(wraps=getattr(owner, name)))
    baseline = e._require_pair_baseline(legs[0].base, legs)
    with calls_to(limits.HardLimits._exposure) as exposures:
        e.opening_review(legs, ['.0002', '.0002'], e.market.funding(legs), e.market.turnovers(legs), baseline)
    assert exposures
    for call in exposures:
        assert (call['_proof'] is not None) == (mode == 'published')
        assert (call['snapshot'] is e.account_cache.value) == (mode == 'published')


@pytest.mark.parametrize('enabled', [True, False])
def test_ws_screening_scope_ends_before_preflight_and_baseline(review, monkeypatch, enabled):
    e, _, candidate, _ = review
    monkeypatch.setenv(FAST, str(int(enabled)))
    phases = {}
    def observe(owner, name):
        original = getattr(owner, name)
        def run(*args, **kwargs):
            if sys._getframe(1).f_code is engine.Engine._review_claimed_with_stack.__code__:
                phases[name] = e.store._review_cache_depth
            return original(*args, **kwargs)
        monkeypatch.setattr(owner, name, run)
    for owner, name in [(e.settings, 'read'), (e.universe, 'resolve'), (e, '_check_ws_preflight'),
                        (e, '_require_pair_baseline')]:
        observe(owner, name)
    e.ingest_ws(candidate)
    assert phases == dict(read=0, resolve=0, _check_ws_preflight=0, _require_pair_baseline=0)


@pytest.mark.parametrize('origin', ['account', 'pending', 'maker', 'history'])
def test_exact_fx_expiry_for_each_valuation_path(risk, origin):
    e, clock, _ = risk
    e.limits.scope = 'dedicated_account'
    at = Decimal('120.000000000000000001')
    clock[0] = at+1
    fx = sources(at)
    fx[1].update(at=str(at+1), received_at=str(at+1))
    snap = dict(e.account_cache.value, external_fx={'USDC': fx})
    inst = dict(market=dict(exchange='bitget'), symbol='BTCUSDC')
    if origin == 'account':
        snap['notionals'] = {'bitget|BTCUSDC|long': '3'}
    elif origin == 'maker':
        native = dict(inst, symbol='BTCUSDT')
        e.store.pair(dict(id='m', state='OPEN', entry_mode='maker_taker', maker_phase='RESERVED',
                          instruments=[inst, native], maker_reservation=dict(
                              reserved_leg_native_qty=['1', '1'], reserved_upper_price=['3', '3'])))
    else:
        pending = origin == 'pending'
        e.store.save_order(dict(cid='o', state='ACK' if pending else 'TERMINAL', instrument=inst,
                                position_side='long', reduce_only=False, quantity='1', price='3',
                                filled='0' if pending else '1'))
    # Publish the account snapshot within its 10s TTL while keeping FX quotes near their exact 60s expiry.
    clock[0] = at + 55
    e.account_cache.publish(snap, at=175)
    snap, proof = e.account_cache.read_readonly_proof()
    exposure = partial(e.limits.exposure_readonly, snap, _proof=proof)
    value = exposure()
    clock[0] = at + 60
    with calls_to(limits.notional_values) as valuations:
        assert exposure() == value > 0
        assert not valuations
    clock[0] += Decimal('0.000000000000000001')
    with pytest.raises(ValueError, match='external_fx_stale'):
        exposure()


@pytest.mark.parametrize('hook', ['iter_orders', 'iter_pairs', '_pages', 'pairs', 'exposure_rows', 'orders_version',
                                 'meta', 'meta_with_revision', 'cached_meta', 'records', 'split', 'disabled',
                                 'order', 'notional_values', 'usd_value', 'program_notionals', 'ownership_records',
                                 'transaction', 'bool_version', 'meta_if_changed', 'meta_readonly',
                                 'position_usd', 'position_notional', 'quote_band', 'checked_quote',
                                 'module_program', 'external_bundle', 'ownership_bundle'])
def test_exposure_guards_bypass_warm_result(risk, monkeypatch, hook):
    e, _, _ = risk
    snap, proof = e.account_cache.read_readonly_proof()
    exposure = partial(e.limits.exposure_readonly, _proof=proof)
    assert exposure(snap) == 0 and e.limits._exposure_full_cache is not None
    owner = {'records': ExternalRegistry, 'ownership_records': ProgramOwnership, 'split': ProgramOwnership,
             'notional_values': limits, 'usd_value': limits, 'program_notionals': limits}.get(hook, e.store)
    if hook == 'ownership_records':
        hook = 'records'
    bindings = {
        'position_usd': (limits.position_values_module, 'usd_value'),
        'position_notional': (limits.position_values_module, 'notional_values'),
        'quote_band': (limits.position_values_module, 'quote_band'),
        'checked_quote': (limits.external_fx_module, 'checked_quote'),
        'module_program': (limits.program_risk_module, 'program_notionals'),
        'external_bundle': (ExternalRegistry, '_records_bundle'),
        'ownership_bundle': (ProgramOwnership, '_records_bundle'),
    }
    owner, hook = bindings.get(hook, (owner, hook))
    if hook == 'disabled':
        monkeypatch.setenv(FAST, '0')
    elif hook == 'bool_version':
        cache = SnapshotCache(e.clock)
        cache.publish(snap)
        cache.value = dict(cache.value, snapshot_version=True)
        snap, proof = cache.read_readonly_proof()
        exposure = partial(e.limits.exposure_readonly, _proof=proof)
    elif hook != 'transaction':
        original = getattr(owner, hook)
        monkeypatch.setattr(owner, hook, lambda *a, **kw: original(*a, **kw))
    with calls_to(limits._ORIG_PROGRAM_NOTIONALS) as projections:
        if hook == 'transaction':
            with e.store.transaction():
                assert exposure(snap) == 0
        else:
            assert exposure(snap) == exposure(snap) == 0
    assert len(projections) == (1 if hook == 'transaction' else 2)


@pytest.mark.parametrize('first, second, enabled, reuse', [
    (3, 3, '1', True), ('3', '3', '1', True), ('3', 3, '1', False), (3, '3', '1', False),
    (True, True, '1', False), (1, True, '1', False), (3, 3, '0', False), ('3', '3', '0', True),
])
def test_hyperliquid_wire_n_reuse(monkeypatch, first, second, enabled, reuse):
    monkeypatch.setenv('CROSSEX_OPTW_WS_SNAPSHOT_REUSE', '1')
    monkeypatch.setenv('CROSSEX_OPTW_P2_WS_HL_REUSE', enabled)
    state = ws_books._State(1, instrument('hyperliquid'))
    def book(n, stamp):
        row = dict(levels=[[dict(px=p, sz='1', n=n)] for p in ('1', '2')])
        return ws_books._book('hyperliquid', state, row, {}, 100, 1, stamp)
    first_view = book(first, 1000)
    with calls_to(ws_books._apply) as parsed:
        next_view = book(second, 1001)
    assert len(parsed) == (0 if reuse else 2)
    assert (first_view.bids is next_view.bids) == reuse
    assert (first_view.asks is next_view.asks) == reuse

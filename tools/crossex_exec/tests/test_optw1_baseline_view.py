"""Exact-window, bounded-memory and durable latch contracts for OptW.1 WP-1."""
from decimal import Decimal, localcontext
import os
import sqlite3
from unittest.mock import patch

import pytest

from tools.crossex_exec import baseline as module
from tools.crossex_exec import baseline_cache
from tools.crossex_exec.baseline import Baseline, WINDOW_SECONDS, pair_key, pair_key_v2
from tools.crossex_exec.baseline_cache import WindowCache
from tools.crossex_exec.storage import Store


FLAG = 'CROSSEX_OPTW_BASELINE_VIEW'
NOW = 120000
V1 = ('BTC', 'binance', 'bitget')
V2 = (*V1, 'BTCUSDT', 'BTCUSDT', 'USDT', 'USDT')


def sample(key, at, value):
    return key, int(at // 30), at, value


@pytest.fixture(autouse=True)
def default_view_switch(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / 'exec.db')
    try:
        yield db
    finally:
        db.close()


def test_pinned_admission_and_reclamation(monkeypatch):
    monkeypatch.setattr(baseline_cache, 'CACHE_ENTRIES', 4)
    cache = WindowCache(17000)
    hot = [pair_key(*V1), pair_key_v2(*V2)]

    def put(key, *, size=1, evict=False):
        cache.put(key, NOW-600, NOW, (1,), [(NOW, '1'*size)], {'latest_at': NOW}, evict=evict)
        assert cache.bytes == sum(e.charge for e in cache.entries.values()) <= cache.budget
        assert len(cache.entries) <= 4

    cache.pin_hot_keys([*hot, *hot, *map(str, range(3000))])
    assert all(cache.is_hot(k) for k in hot)
    assert cache.is_hot('2045') and not cache.is_hot('2046')
    cache.pin_hot_keys(hot)
    put(hot[0])
    for i in range(2500):
        put(str(i))
    assert not cache.admit_new
    put(hot[1])
    assert list(cache.entries) == [hot[0], '1', '2', hot[1]]
    put('2', size=2000)  # An existing cold window cannot grow at a pinned window's expense.
    for i in range(2500):
        put(f'cold{i}', evict=(i % 5 == 0))
        assert all(k in cache.entries for k in hot)
    cache.retain(set(), include_v2=False)
    assert list(cache.entries) == [hot[1]]
    cache.prune_expired_v2(NOW+1)
    assert not cache.entries and cache.bytes == 0 and cache.admit_new


@pytest.mark.parametrize('budget,limit', [(8500, 8), (20000, 2)])
def test_pins_yield_to_hard_limits_in_lru_order(monkeypatch, budget, limit):
    monkeypatch.setattr(baseline_cache, 'CACHE_ENTRIES', limit)
    cache = WindowCache(budget)
    cache.pin_hot_keys('ABC')
    for key in 'AB':
        cache.put(key, 0, 0, (1,), [(0, '1')], {})
    cache.get('A')
    cache.put('C', 0, 0, (1,), [(0, '1')], {})
    assert list(cache.entries) == ['A', 'C']
    assert cache.bytes <= budget


@pytest.mark.parametrize('v2', [False, True])
def test_malformed_previous_state_requires_durable_write(store, v2):
    baseline = Baseline(store)
    args = V2 if v2 else V1
    status = baseline.status_v2 if v2 else baseline.status
    previous = status(*args, now=NOW)
    for invalid in (dict(at=True), dict(at='bad'), dict(ready=0), dict(blocked=0)):
        with patch.object(store, 'baseline_state', side_effect=[dict(previous, **invalid), previous]), \
             patch.object(store, 'transaction', wraps=store.transaction) as txn, \
             patch.object(store, 'save_baseline_state', wraps=store.save_baseline_state) as save:
            assert status(*args, now=NOW, persist_unchanged=False) == previous
        assert (txn.call_count, save.call_count) == (1, 1)


@pytest.mark.parametrize('v2', [False, True])
def test_sliding_window_writes_only_durable_latch_transitions(store, v2):
    key = pair_key_v2(*V2) if v2 else pair_key(*V1)
    args = V2 if v2 else V1
    baseline = Baseline(store)
    store.add_baseline_samples([
        sample(key, NOW-WINDOW_SECONDS+i*30, '90' if i < 361 else '94')
        for i in range(721)], NOW)

    def check(offset, writes):
        status = baseline.status_v2 if v2 else baseline.status
        with patch.object(store, 'transaction', wraps=store.transaction) as txn, \
             patch.object(store, 'save_baseline_state', wraps=store.save_baseline_state) as save:
            result = status(*args, now=NOW+offset, persist_unchanged=False)
        assert (txn.call_count, save.call_count) == (writes, writes)
        return result

    assert store.db.execute('PRAGMA synchronous').fetchone()[0] == 2
    first = check(0, 1)
    moved = check(1, 0)
    for field in ('count', 'first_at', 'baseline_bps'):
        assert moved[field] != first[field]
    assert moved['blocked'] and moved['ready'] and moved['checked_at'] == NOW
    assert store.baseline_state(key) == first
    with patch.dict(os.environ, {FLAG: '0'}):
        assert check(1, 1) == moved
    assert not check(91, 1)['ready']
    store.add_baseline_samples([sample(key, NOW+120, '94')], NOW+120)
    assert check(120, 1)['ready']
    store.add_baseline_samples([sample(key, NOW+600, '94')], NOW+600)
    renewed = check(600, 1)
    assert renewed['blocked'] and renewed['checked_at'] == NOW+600
    path = store._baseline_path
    store.close()
    reopened = Store(path)
    try:
        store = reopened
        baseline = Baseline(store)
        assert store.baseline_state(key) == renewed
        store.db.execute('UPDATE baseline_samples SET bps=? WHERE pair_key=?', ('1', key))
        store.add_baseline_samples([sample(key, NOW+1170, '1')], NOW+1170)
        assert check(1199, 0)['blocked']
        released = check(1200, 1)
        assert not released['blocked'] and released['checked_at'] == NOW+1200
        assert store.baseline_state(key) == released
        assert check(1199, 1)['at'] == NOW+1199  # A clock reversal always enters the writer.
    finally:
        reopened.close()


@pytest.mark.parametrize('direction', ['forward', 'reverse', 'v2'])
def test_short_view_matches_direction_context_and_gross_boundary(store, direction):
    reverse = direction == 'reverse'
    v2 = direction == 'v2'
    key = pair_key_v2(*V2) if v2 else pair_key(*V1)
    args = (V1[0], V1[2], V1[1]) if reverse else V1
    levels = ('-10.300', '-2000', '-2200.123456789') if reverse else ('1.00', '12.500', '14.234567890')
    texts = [levels[0]]*5 + [levels[1]]*5 + [levels[2]]*11
    store.add_baseline_samples([sample(key, NOW-600+i*30, text) for i, text in enumerate(texts)], NOW)
    baseline = Baseline(store)
    oracle = Baseline(store)
    boundary = Decimal('5000' if reverse else '25')

    def assess(obj, now, gross):
        return obj.short_window_assessment(*args, gross, now, baseline_6h_bps='0.00',
                                           key=key if v2 else None)

    with localcontext() as ctx:
        for precision in (28, 9):
            ctx.prec = precision
            if precision == 9:  # A populated view computed at precision 28 is now unusable.
                with patch.dict(os.environ, {FLAG: '0'}):
                    expected = assess(oracle, NOW, boundary)
                assert assess(baseline, NOW, boundary) == expected
            baseline._calculate(key, NOW)
            for gross, persistent in [(boundary, True), (boundary + Decimal('.001'), False),
                                     (boundary - Decimal('.001'), True), (0, False)]:
                with patch.dict(os.environ, {FLAG: '0'}):
                    expected = assess(oracle, NOW, gross)
                assert expected['persistent'] is persistent
                assert assess(baseline, NOW, gross) == expected
                with patch.object(module, 'median', side_effect=AssertionError('sorted again')):
                    assert assess(baseline, NOW, gross) == expected
            view = baseline._cache.get(key).short_views[reverse]
            assert view is not None and len(view.values) == 21
            assert baseline._cache.bytes <= baseline._cache.budget
            for offset in (1, 2, 61, 3, 181):
                with patch.dict(os.environ, {FLAG: '0'}):
                    expected = assess(oracle, NOW+offset, boundary)
                with patch.object(module, 'median', wraps=module.median) as med:
                    assert assess(baseline, NOW+offset, boundary) == expected
                if offset == 3:  # Rewound from a stale read, with the same bounds as the last live hit.
                    med.assert_called_once()
    store.db.execute('DELETE FROM baseline_samples WHERE pair_key=? AND at<?', (key, NOW-14*30))
    with patch.dict(os.environ, {FLAG: '0'}):
        expected = assess(oracle, NOW, boundary)
    assert expected['sample_count'] == 15 and not expected['active']
    assert assess(baseline, NOW, boundary) == expected


@pytest.mark.parametrize('v2', [False, True])
def test_future_revision_pruning_and_rollback_match_cold_reads(store, v2):
    key = pair_key_v2(*V2) if v2 else pair_key(*V1)
    rows = [sample(key, NOW-i*30, '12.00') for i in range(21)]
    rows.append(sample(key, NOW+60, '201'))
    store.add_baseline_samples(rows, NOW)
    baseline = Baseline(store)
    oracle = Baseline(store)

    def compare(now):
        def read(obj):
            return (obj._calculate(key, now, reverse=not v2),
                    obj.short_window_assessment(*V1, '24', now, baseline_6h_bps='0',
                                                key=key if v2 else None))
        with patch.dict(os.environ, {FLAG: '0'}):
            expected = read(oracle)
        assert read(baseline) == expected
        return expected

    compare(NOW)
    assert not baseline._cache.get(key).no_future
    assert compare(NOW+30)[0][0]['count'] == 21
    assert compare(NOW+60)[0][0]['count'] == 22
    assert baseline._cache.get(key).no_future
    store._no_future_after.clear()  # The bounded Store proof map can expire independently.
    trace = []
    store.db.set_trace_callback(trace.append)
    try:
        with patch.object(module, 'median', side_effect=AssertionError('recomputed')):
            assert baseline._calculate(key, NOW+61, reverse=not v2)[0]['count'] == 22
    finally:
        store.db.set_trace_callback(None)
    assert not any('FROM baseline_samples ' in q for q in trace)

    writer = sqlite3.connect(store._baseline_path, isolation_level=None)
    try:
        writer.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)', sample(key, NOW+90, '0.0000'))
        assert compare(NOW+90)[0][0]['count'] == 23
        writer.execute('DELETE FROM baseline_samples WHERE pair_key=? AND at=?', (key, NOW-300))
        assert compare(NOW+90)[0][0]['count'] == 22
    finally:
        writer.close()
    compare(NOW+30)
    store.add_baseline_samples([], NOW+36000-540)
    stats, short = compare(NOW)
    assert stats[0]['count'] >= 16 and stats[0]['latest_at'] == NOW
    assert not short['active'] and short['sample_count'] == 0
    store.add_baseline_samples([], NOW+36000+60)
    stats, short = compare(NOW)
    assert stats[0]['count'] == 0
    assert not short['active'] and short['sample_count'] == 0


def test_short_view_cannot_exceed_parent_cache_budget(store):
    key = pair_key(*V1)
    store.add_baseline_samples([sample(key, NOW-i*30, '12.00') for i in range(21)], NOW)
    baseline = Baseline(store, cache_budget=5500)
    baseline.status(*V1, now=NOW)
    baseline._cache.pin_hot_keys([key])
    parent = baseline._cache.get(key)
    for _ in range(2):
        assert baseline.short_window_assessment(*V1, 24, NOW, baseline_6h_bps=0)['persistent']
        assert baseline._cache.get(key).short_views == (None, None)
        assert baseline._cache.bytes == parent.charge <= baseline._cache.budget

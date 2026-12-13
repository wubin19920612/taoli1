"""Round ordering, bounded maintenance, cold coverage and native writer routing."""
from collections import Counter
from contextlib import closing
from dataclasses import replace
import sqlite3
import time
from unittest.mock import Mock
from zlib import crc32

import pytest

from tools.crossex_exec import baseline as module, baseline_cache
from tools.crossex_exec.baseline import Baseline, BATCH_URLS, pair_key, pair_key_v2
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.storage import Store
from test_exec import instrument


NOW = 120000
OBS = ('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC', '100', '101', '1')
V1 = pair_key('BTC', 'binance', 'bitget')
V2 = pair_key_v2(*OBS[:7])
FLAG = 'CROSSEX_OPTW_BASELINE_PIPELINE'
COLD = 'CROSSEX_OPTW_BASELINE_COLD_MIN_KEYS'


@pytest.fixture(autouse=True)
def default_switches(monkeypatch):
    for flag in (FLAG, COLD, 'CROSSEX_OPTW_BASELINE_VIEW'):
        monkeypatch.delenv(flag, raising=False)


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / 'round.db') as db:
        yield db


def run_round(baseline, mids, bases, now=NOW, *, observations=(OBS,), pinned=(),
              quotes_valid=lambda: True, on_v2_error=pytest.fail):
    baseline.record_pipeline(mids, bases, now, observations, now + 2, pinned, active=lambda: True,
                             quotes_valid=quotes_valid, on_v2_error=on_v2_error)


def test_both_buckets_commit_before_statistics_then_one_checkpoint(store, monkeypatch):
    bases = tuple(f'C{i}' for i in range(100))
    mids = {ex: dict.fromkeys(bases, '100') for ex in BATCH_URLS}
    baseline = Baseline(store)
    stages = []
    valid = [True]
    original = baseline._record_key_states

    def compute(keys, *args, **kwargs):
        if not stages:
            # A separate connection sees committed timestamps, even across a bucket boundary.
            with closing(sqlite3.connect(store._path)) as read:
                assert read.execute('SELECT count(*) FROM baseline_samples').fetchone()[0] == 1501
                assert read.execute('SELECT bucket, at FROM baseline_samples WHERE pair_key=?',
                                    (V2,)).fetchone() == ((NOW + 31) // 30, NOW + 31)
                assert read.execute('SELECT count(*) FROM baseline_state').fetchone()[0] == 0
            assert store.meta('baseline_quotes') is None
            valid[0] = False
        stages.append('v2' if kwargs.get('v2') else 'v1')
        return original(keys, *args, **kwargs)

    def wrap(obj, name):
        original = getattr(obj, name)
        def observed(*args, **kwargs):
            stages.append(name)
            return original(*args, **kwargs)
        monkeypatch.setattr(obj, name, observed)

    monkeypatch.setattr(baseline, '_record_key_states', compute)
    for name in ('prune_expired_baseline_samples', 'prune_baseline_states', 'checkpoint_wal'):
        wrap(store, name)
    wrap(baseline._cache, 'prune_expired_v2')
    wrap(module, '_trim_heap')
    run_round(baseline, mids, bases, NOW + 29, quotes_valid=lambda: valid[0])
    assert stages == ['v2', 'v1', 'prune_expired_baseline_samples', 'prune_baseline_states',
                      'prune_expired_v2', 'checkpoint_wal', '_trim_heap']
    assert store.meta('baseline_quotes') == dict(at=NOW + 29, mids={})
    assert store.baseline_state(V2)['latest_at'] == NOW + 31


def test_retention_budget_tombstone_and_cancellation(store):
    cutoff = NOW - module.BASELINE_SAMPLE_RETENTION_SECONDS
    rows = [(V1, i, cutoff - 2500 + i, '2') for i in range(2500)]
    store.add_baseline_samples([*rows, (V1, 2500, cutoff, '3')], NOW, prune=False)
    prune = store.prune_expired_baseline_samples
    assert prune(NOW, max_rows=1000, batch_size=256) == 1000
    assert store.meta('baseline_samples_pruned_before') == cutoff
    assert store.db.execute('SELECT count(*) FROM baseline_samples').fetchone()[0] == 1501
    calls = iter((True, False))
    assert prune(NOW - 1, lambda: next(calls), max_rows=1000, batch_size=256) is None
    assert store.meta('baseline_samples_pruned_before') == cutoff
    assert prune(NOW, max_rows=0) == 0
    assert prune(NOW, max_rows=1000) == 1000
    assert prune(NOW, max_rows=None) == 244
    assert prune(NOW) == 0
    assert list(map(tuple, store.db.execute('SELECT at,bps FROM baseline_samples'))) == [(cutoff, '3')]


@pytest.mark.parametrize('flag,override,expected', [('1', None, 256), ('0', None, 256), ('1', 1024, 1024), ('1', 77, 77)])
def test_sample_commit_batch_size(store, monkeypatch, flag, override, expected):
    monkeypatch.setenv(FLAG, flag)
    calls = iter((True, False))
    rows = ((V1, n, NOW, '1') for n in range(1100))
    assert not store.add_baseline_samples(rows, NOW, lambda: next(calls), prune=False, batch_size=override)
    assert store.db.execute('SELECT count(*) FROM baseline_samples').fetchone()[0] == expected


@pytest.mark.parametrize('trim', ['0', '1'])
def test_rotation_hot_pins_quiet_rows_and_watermark(store, monkeypatch, trim):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_LOCK_TRIM', trim)
    monkeypatch.setattr(baseline_cache, 'CACHE_ENTRIES', 4)
    baseline = Baseline(store, clock=lambda: NOW)
    bases = ('BTC', 'ETH', 'SOL', 'QUIET')
    mids = {ex: dict.fromkeys(bases[:-1], '100') for ex in BATCH_URLS}
    obs = (OBS, ('ETH', *OBS[1:]))
    hot = {V1, V2}
    baseline._cache.pin_hot_keys(hot)
    run_round(baseline, mids, bases, observations=obs, pinned=hot)
    monkeypatch.setenv(COLD, '0')
    visited = Counter()
    original = baseline._record_key_states

    def compute(keys, *args, **kwargs):
        visited.update(keys)
        return original(keys, *args, **kwargs)

    monkeypatch.setattr(baseline, '_record_key_states', compute)
    sql = []
    store.db.set_trace_callback(sql.append)
    for n in range(1, 11):
        at = NOW + 30*n
        run_round(baseline, mids, bases, at, observations=obs, pinned=hot)
        assert store.baseline_state(V1)['at'] == at
        assert store.baseline_state(V2)['at'] == at + 2
        assert all(baseline._cache.get(k) is not None for k in hot)
    store.db.set_trace_callback(None)
    all_keys = set(baseline._v1_round_keys(bases)) | {pair_key_v2(*row[:7]) for row in obs}
    assert visited == Counter({k: 10 if k in hot else 1 for k in all_keys})
    assert store.baseline_state('QUIET|binance|bitget')['at'] == NOW
    assert not any('INSERT INTO baseline_state ' in stmt and "'QUIET|" in stmt for stmt in sql)

    newer = baseline.status('BTC', 'binance', 'bitget', now=NOW + 600)
    run_round(baseline, mids, bases, NOW + 330, pinned=hot)
    assert store.baseline_state(V1) == newer


def test_new_and_due_off_shard_and_exact_on_demand(store, monkeypatch):
    baseline = Baseline(store, clock=lambda: NOW)
    bases = ('BTC', 'ETH')
    mids = {ex: dict.fromkeys(bases, '1') for ex in BATCH_URLS}
    run_round(baseline, mids, bases, NOW - 30)
    off_shard = [k for k in baseline._v1_round_keys(bases) if crc32(k.encode()) % 10 != 1]
    missing, due, stale = off_shard[:3]
    store.db.execute('DELETE FROM baseline_state WHERE key=?', (missing,))
    store.db.execute('UPDATE baseline_state SET ready=1, checked_at=? WHERE key IN (?,?)',
                     (NOW - 600, due, stale))
    store.db.execute('UPDATE baseline_state SET checked_at=? WHERE key=?', (NOW - 30, stale))
    monkeypatch.setenv(COLD, '0')
    run_round(baseline, mids, bases)
    for key in (missing, due):
        assert store.baseline_state(key)['at'] == NOW
    assert store.baseline_state(stale)['ready'] is True
    with pytest.raises(ValueError, match='baseline_warming'):
        baseline.require(*stale.split('|'), persist_unchanged=False)
    assert store.baseline_state(stale)['ready'] is False


@pytest.fixture
def engine(store):
    market = Mock(spec=['sample_quotes'])
    market.sample_quotes.return_value = ({'binance': {'BTC': '100'}, 'bitget': {'BTC': '101'}}, ('BTC',))
    engine = Engine(store, market, Mock(), config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
    engine._capture_v2_observations = lambda started: ((OBS,), started + 2)
    try:
        yield engine
    finally:
        engine.close()


@pytest.mark.parametrize('guard', ['off', 'record', 'record_v2'])
def test_engine_guard_keeps_sequential_writer(engine, monkeypatch, guard):
    monkeypatch.setattr(engine.baseline, 'record_pipeline', Mock(side_effect=AssertionError('pipeline')))
    if guard == 'off':
        monkeypatch.setenv(FLAG, '0')
    else:
        monkeypatch.setattr(engine.baseline, guard, Mock(wraps=getattr(engine.baseline, guard)))
    trim = Mock()
    monkeypatch.setattr(module, '_trim_heap', trim)
    engine.refresh_baselines()
    engine.baseline.record_pipeline.assert_not_called()
    assert trim.call_count == 2
    assert engine.store.baseline_state(V2)['count'] == 1


def test_v1_wait_preserves_captured_v2_sample(tmp_path, monkeypatch):
    """V1 阻塞超 20s 应清空过期报价，同时 V2 仍保留原始 sample_now 采样时间。"""
    from test_crossex_phase2_e2e_runtime import _fx_rows

    stamp = time.time()
    wall = [stamp]
    with Store(tmp_path / 'slow.db') as db:
        market = Mock(spec=['sample_quotes', 'mapping', 'last_ticker_rows'])
        market.sample_quotes.return_value = ({'binance': {'BTC': '100'}, 'bitget': {'BTC': '101'}}, ('BTC',))
        eng = Engine(db, market, Mock(), clock=lambda: wall[0],
                     config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        try:
            bn = instrument()
            hl = replace(bn, market=replace(bn.market, exchange='hyperliquid', raw_symbol='BTC'),
                         spec=replace(bn.spec, quote='USDC'))
            eng.snapshot = {'external_fx': {'USDC': _fx_rows(stamp)}}
            eng.market.mapping = {i.market.key: i for i in (bn, hl)}
            eng.market.last_ticker_rows = lambda: {
                k: {'at': stamp, 'volume': '1000', 'mid': '100'} for k in eng.market.mapping}
            monkeypatch.setattr(eng.settings, 'read', lambda: {
                'values': {'hl_data_enabled': 1, 'sampling_min_quote_volume_usd': 100}})
            record_v1 = eng._record_baseline
            def slow_v1(*args):
                wall[0] += 25
                record_v1(*args)
            monkeypatch.setattr(eng, '_record_baseline', slow_v1)
            eng.refresh_baselines()
            assert db.meta('baseline_quotes')['mids'] == {}
            assert db.baseline_state(V2)['latest_at'] == stamp
        finally:
            eng.close()


def test_baseline_reader_class_hook_disables_native_writer(tmp_path, monkeypatch):
    """BaselineReader 类级 hook 必须使 _native_baseline_writer() 返回 False 且异常正常传播。"""
    from tools.crossex_exec.storage import BaselineReader

    with Store(tmp_path / 'reader_hook.db') as db:
        market = Mock(spec=['sample_quotes'])
        market.sample_quotes.return_value = ({'binance': {'BTC': '100'}, 'bitget': {'BTC': '101'}}, ('BTC',))
        eng = Engine(db, market, Mock(), config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        try:
            def broken_iter(*args, **kwargs):
                raise ValueError('reader_hook_triggered')

            monkeypatch.setattr(BaselineReader, 'iter_baseline_windows', broken_iter)
            assert not eng._native_baseline_writer()
            with pytest.raises(ValueError, match='reader_hook_triggered'):
                eng.refresh_baselines()
        finally:
            eng.close()


def test_engine_pins_ws_directions_and_expires_recent_reviews(engine):
    bn, bg = instrument(), instrument('bitget')
    hl = replace(bn, market=replace(bn.market, exchange='hyperliquid', raw_symbol='BTC'),
                 spec=replace(bn.spec, quote='USDC'))
    engine.ws_markets = {i.market.key: i for i in (bn, bg, hl)}
    engine.refresh_baselines()
    reverse = engine._v2_baseline_key('BTC', (hl, bn))
    assert all(engine.baseline._cache.is_hot(k) for k in (V1, V2, reverse))
    engine.ws_markets = {}
    for legs in ((bn, bg), (bn, hl)):
        with pytest.raises(ValueError, match='baseline_warming'):
            engine._require_pair_baseline('BTC', legs, persist_unchanged=False)
    stamp = engine.clock()
    assert engine._sync_baseline_hot_keys(stamp) == {V1, V2}
    assert engine._sync_baseline_hot_keys(stamp + 3600) == set()


def test_ws_pins_respect_both_limits_and_prefer_recent_reviews(engine, monkeypatch):
    bn, bg = instrument(), instrument('bitget')
    monkeypatch.setattr(engine.baseline, 'require', Mock())
    for i in range(1030):
        engine._require_pair_baseline(f'R{i}', (bn, bg), persist_unchanged=False)
    assert len(engine._recent_ws_baseline_keys) == 1024
    assert 'R5|binance|bitget' not in engine._recent_ws_baseline_keys
    assert 'R6|binance|bitget' in engine._recent_ws_baseline_keys
    for i in range(1100):
        for leg in (bn, bg):
            inst = replace(leg, canonical_base=f'C{i}',
                           market=replace(leg.market, raw_symbol=f'C{i}USDT'))
            engine.ws_markets[inst.market.key] = inst
    pinned = engine._sync_baseline_hot_keys(engine.clock())
    assert len(pinned) == 2048
    assert set(engine._recent_ws_baseline_keys) <= pinned


def test_v2_error_isolated_and_v1_failure_revokes_published_quotes(store, monkeypatch):
    baseline = Baseline(store)
    mids = {'binance': {'BTC': '1'}, 'bitget': {'BTC': '2'}}
    errors = []
    run_round(baseline, mids, ('BTC',), observations=[('invalid',)], on_v2_error=errors.append)
    assert len(errors) == 1 and store.meta('baseline_quotes')['mids'] == mids
    original = baseline._record_key_states
    def fail_v1(*args, **kwargs):
        if not kwargs.get('v2'):
            raise ValueError('failed')
        return original(*args, **kwargs)
    monkeypatch.setattr(baseline, '_record_key_states', fail_v1)
    with pytest.raises(ValueError, match='failed'):
        run_round(baseline, mids, ('BTC',))
    assert store.meta('baseline_quotes')['mids'] == {}
    assert store.baseline_state(V2)['count'] == 1


def test_due_blocked_latch_not_crowded_out_by_cold_quota(tmp_path, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_COLD_MIN_KEYS', '1')
    now = 1796800000.0
    with Store(tmp_path / 'p0_latch.db') as store:
        bl = Baseline(store, clock=lambda: now)
        bases = [f'LATCH{n}' for n in range(40)]
        # Seed 25 due blocked=1 pairs (checked_at = now - 600) + 15 brand-new unblocked pairs (no state row)
        rows = []
        for idx, base in enumerate(bases):
            k = f'{base}|binance|bitget'
            bps = '100' if idx < 25 else '0'
            for step in range(1, 362):
                rows.append((k, int((now - 30 * step) // 30), now - 30 * step, bps))
        store.add_baseline_samples(rows, now)
        for idx in range(25):
            k = f'LATCH{idx}|binance|bitget'
            store.save_baseline_state(dict(
                key=k, baseline_bps='100', mad_bps='0', count=361,
                first_at=now - 30 * 361, latest_at=now - 30,
                ready=True, blocked=True, checked_at=now - 600.0, at=now - 600.0,
            ))
        mids = {'binance': dict.fromkeys(bases, '100'), 'bitget': dict.fromkeys(bases, '101')}
        bl.record_pipeline(mids, bases, now, [], now, set(),
                           active=lambda: True, quotes_valid=lambda: True, on_v2_error=lambda e: None)
        # EVERY single one of the 25 due blocked=1 pairs MUST be renewed at exact timestamp `now` (never crowded out by 16-key cap!)
        for idx in range(25):
            st = store.baseline_state(f'LATCH{idx}|binance|bitget')
            assert st['blocked'] is True and st['checked_at'] == now, (idx, st)


def test_v2_failure_does_not_block_v1_prune_and_checkpoint(tmp_path, monkeypatch):
    now = 1796800000.0
    with Store(tmp_path / 'v2_fail.db') as store:
        bl = Baseline(store, clock=lambda: now)
        # Insert an expired (>10h) V1 sample
        store.add_baseline_samples([('BTC|binance|bitget', int((now - 40000) // 30), now - 40000, '0')], now, prune=False)
        assert store.db.execute('SELECT count(*) FROM baseline_samples').fetchone()[0] == 1
        checkpoints = []
        orig_cp = store.checkpoint_wal
        monkeypatch.setattr(store, 'checkpoint_wal', lambda **kw: (checkpoints.append(1), orig_cp(**kw)))
        v2_errors = []
        # Pass an invalid V2 observation to trigger on_v2_error
        bad_obs = [('BTC', 'hyperliquid', 'binance', 'BTC', 'BTCUSDT', 'USDC', 'USDT', '0', '100', '1')]
        mids = {'binance': {'BTC': '100'}, 'bitget': {'BTC': '100.01'}}
        bl.record_pipeline(mids, ('BTC',), now, bad_obs, now, set(),
                           active=lambda: True, quotes_valid=lambda: True, on_v2_error=v2_errors.append)
        assert len(v2_errors) == 1
        assert checkpoints == [1]
        expired = store.db.execute('SELECT count(*) FROM baseline_samples WHERE at < ?', (now - 36000,)).fetchone()[0]
        assert expired == 0


def test_priority_baseline_keys_legacy_revision_and_bucket_order_parity(tmp_path, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_COLD_MIN_KEYS', '0')
    now = 1800000000.0
    key = 'BTC|binance|bitget'
    with Store(tmp_path / 'legacy_rev.db') as store:
        bl = Baseline(store, clock=lambda: now)
        rows = [(key, int((now - i * 30) // 30), now - i * 30, '70' if i < 150 else '90') for i in range(299)]
        store.add_baseline_samples(rows, now, prune=False)
        store.db.execute('DELETE FROM baseline_revision WHERE pair_key=?', (key,))
        state = bl.status('BTC', 'binance', 'bitget', now=now - 1)
        assert not state['ready'] and not state['blocked']
        # 300th sample leaves baseline_revision.inserted=1 on legacy DB; priority query must still catch it.
        store.add_baseline_samples([(key, int((now - 10800) // 30), now - 10800, '90')], now, prune=False)
        assert store.baseline_revision(key)[0] == 1
        assert store.priority_baseline_keys([key], now, 600, lambda: True, limit=1) == [key]
        bl.record_pipeline({}, ('BTC',), now, [], now, set(),
                           active=lambda: True, quotes_valid=lambda: True, on_v2_error=lambda e: None)
        assert store.baseline_state(key)['blocked'] is True

    with Store(tmp_path / 'bucket_order.db') as store:
        bl = Baseline(store, clock=lambda: now)
        bl.status('BTC', 'binance', 'bitget', now=now - 30)
        # Out-of-order mis-bucketed row: bucket-order first_at is now-10799 -> span 10799 < 10800 (not ready).
        rows = [(key, int((now - i * 30) // 30), now - i * 30, '80') for i in range(299)]
        rows.append((key, int((now - 10799) // 30), now - 10799, '80'))
        rows.append((key, int((now - 10800) // 30) + 1, now - 10800, '80'))
        store.add_baseline_samples(rows, now, prune=False)
        for step in range(5):
            assert store.priority_baseline_keys([key], now + step * 30, 600, lambda: True, limit=1) == []


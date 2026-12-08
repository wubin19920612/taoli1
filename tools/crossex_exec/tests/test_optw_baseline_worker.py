"""File-backed, real-spawn regressions for the optional public sample writer."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from decimal import ROUND_DOWN, localcontext
import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tools.crossex_exec import __main__ as cli
from tools.crossex_exec import baseline_worker as ipc
from tools.crossex_exec.baseline import Baseline, pair_key_v2
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.storage import Store
from baseline_fixtures import seed_baseline


BASES = ('BTC',)
MIDS = {'binance': {'BTC': '97.123'}, 'bitget': {'BTC': '100.45'}}
OBS = [('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC',
        '97.123', '100.45', '.999')]
V1 = 'BTC|binance|bitget'
V2 = pair_key_v2(*OBS[0][:7])


def unexpected_fallback():
    pytest.fail('unexpected parent fallback')


def record(client, started, mids=MIDS, deadline=None, fallback=unexpected_fallback, active=lambda: True):
    client.record(mids, BASES, started=started, quotes_deadline=deadline,
                  active=active, fallback=fallback)


def rows(store, table):
    return sorted(map(tuple, store.db.execute('SELECT * FROM ' + table)))


def test_spawn_matches_every_stored_field_across_buckets(tmp_path):
    first = int((time.time() + 20) // 30) * 30 - 121
    with ExitStack() as cleanup:
        ref, other = [cleanup.enter_context(Store(tmp_path / name)) for name in ('ref.db', 'worker.db')]
        for store in (ref, other):
            seed_baseline(store, first - 30)
            store.add_baseline_samples([(V2, int(first // 30) - n, first - 30*n, '.125')
                                        for n in range(1, 362)], first)
        baseline = Baseline(ref)
        client = ipc.BaselineWorkerClient(tmp_path / 'worker.db', synchronous_mode='FULL')
        cleanup.callback(client.close)
        assert client.stats()['pid'] is None
        for index in range(5):
            started = first + 30 * index
            sample_now = started + 2
            assert int(sample_now // 30) == int(started // 30) + 1
            # Include expired, missing, and valid quote deadlines.
            deadline = None if index in (0, 2) else started + 20
            with localcontext() as ctx:
                ctx.prec = 15 + index
                ctx.rounding = ROUND_DOWN
                baseline.record(MIDS, BASES, at=started,
                                quotes_valid=lambda: deadline is not None and started <= time.time() <= deadline)
                record(client, started, deadline=deadline)
                baseline.record_v2(OBS, now=sample_now)
                client.record_v2(OBS, sample_now=sample_now, active=lambda: True, fallback=unexpected_fallback)
            for table in ('baseline_samples', 'baseline_state', 'baseline_revision', 'baseline_quotes',
                          'public_round'):
                assert rows(other, table) == rows(ref, table), table
            assert other.baseline_state(V2)['latest_at'] == sample_now
        stats = client.stats()
        assert stats['pid'] != os.getpid() and stats['rounds_ok'] == 10
        assert stats['restarts'] == stats['rounds_fallback'] == 0
        proc, conn = client._child
        conn.send({'op': 'ping'})
        assert conn.poll(3)
        ping = conn.recv()
        assert ping['ok'] and ping['pid'] == proc.pid and ping['cpu_seconds'] >= stats['cpu_seconds'] > 0
        assert client.close() and not proc.is_alive() and proc.exitcode == 0


def make_engine(store, clock=time.time):
    market = Mock(spec=['sample_quotes'])
    market.sample_quotes.return_value = MIDS, BASES
    return Engine(store, market, Mock(), clock=clock, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})


def _lose_reply(conn, db_path, *args):
    msg = conn.recv()
    with Store(db_path) as store:
        Baseline(store).record(msg['mids'], msg['bases'], at=msg['started'])
    conn.close()


def test_lost_ack_replays_current_round_and_permanently_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    monkeypatch.setattr(ipc, '_worker_main', _lose_reply)
    with Store(tmp_path / 'failed.db') as store:
        engine = make_engine(store)
        try:
            client = engine._baseline_worker
            for n in range(4):
                started = time.time() + n * 30
                engine._record_baseline(MIDS, BASES, started, started + 20)
                assert len(rows(store, 'baseline_samples')) == n + 1
                assert store.baseline_state(V1)['count'] == n + 1
                assert store.baseline_revision(V1)[0] == n + 1
                assert client.stats()['rounds_fallback'] == n + 1
                assert client.degraded is (n >= 2)
            assert client.stats()['restarts'] == 2 and client.stats()['pid'] is None
            assert client.consecutive_failures == 3
            assert [r['kind'] for r in store.events()].count('BASELINE_WORKER_FALLBACK') == 1
        finally:
            assert engine.close()


def _stuck(conn, *args):
    conn.recv()
    time.sleep(60)


def _ignores_shutdown(conn, *args):
    conn.recv()
    conn.send({'ok': True, 'duration_ms': 1.})
    _stuck(conn)


def test_idle_worker_ignoring_shutdown_is_reaped(tmp_path, monkeypatch):
    monkeypatch.setattr(ipc, '_worker_main', _ignores_shutdown)
    client = ipc.BaselineWorkerClient(tmp_path / 'idle.db')
    try:
        record(client, time.time())
        proc, _ = client._child
        started = time.monotonic()
        assert client.close(timeout=.5)
        assert time.monotonic() - started < .5
        assert not proc.is_alive() and proc.exitcode != 0
    finally:
        client.close()


def test_worker_error_then_success_resets_failure_streak(tmp_path):
    with Store(tmp_path / 'retry.db') as store:
        client = ipc.BaselineWorkerClient(store._path)
        fallback = Mock()
        try:
            started = time.time()
            client.record_v2([('invalid',)], sample_now=started, active=lambda: True, fallback=fallback)
            fallback.assert_called_once_with()
            assert client.consecutive_failures == 1 and client.stats()['pid'] is None
            # Exercise a real multi-frame payload, then inspect the durable result.
            mids = dict(MIDS, ignored='padding' * 2000)
            record(client, started, mids, started + 20)
            assert store.meta('baseline_quotes')['mids'] == MIDS
            assert client.consecutive_failures == 1 and not client.degraded
            assert client.stats()['restarts'] == client.stats()['rounds_ok'] == 1
            client.record_v2(OBS, sample_now=started, active=lambda: True, fallback=unexpected_fallback)
            assert client.consecutive_failures == 0
        finally:
            assert client.close()


def test_force_close_during_blocked_large_request(tmp_path, monkeypatch):
    monkeypatch.setattr(ipc, '_worker_main', _stuck)
    client = ipc.BaselineWorkerClient(tmp_path / 'stuck.db')
    with ThreadPoolExecutor(1) as pool:
        try:
            work = pool.submit(record, client, time.time(), {'binance': {'BTC': '9' * 250000}})
            until = time.monotonic() + 3
            while client.stats()['pid'] is None and time.monotonic() < until:
                time.sleep(.005)
            proc, _ = client._child
            start = time.monotonic()
            assert client.close(timeout=.5)
            assert time.monotonic() - start < .5
            assert not proc.is_alive()
            work.result(timeout=1)
        finally:
            client.close()


def test_round_timeout_and_active_cancellation(tmp_path, monkeypatch):
    monkeypatch.setattr(ipc, '_worker_main', _stuck)
    client = ipc.BaselineWorkerClient(tmp_path / 'timeout.db', round_timeout=.25)
    fallback = Mock()
    try:
        record(client, time.time(), fallback=fallback)
        fallback.assert_called_once_with()
        assert client.consecutive_failures == 1 and client.stats()['pid'] is None
        client.round_timeout = 10
        cancelled = threading.Event()
        with ThreadPoolExecutor(1) as pool:
            work = pool.submit(record, client, time.time(), active=lambda: not cancelled.is_set())
            try:
                until = time.monotonic() + 3
                while client.stats()['pid'] is None and time.monotonic() < until:
                    time.sleep(.005)
                proc, _ = client._child
            finally:
                cancelled.set()
            work.result(timeout=1)
        assert not proc.is_alive() and client.consecutive_failures == 1
    finally:
        client.close()


@pytest.mark.parametrize('guard', ['memory', 'clock', 'time', 'record', 'record_v2', '_record_round',
                                   '_record_states', '_record_v2_states', 'instance', 'off', 'default'])
def test_engine_guards_never_spawn(tmp_path, monkeypatch, guard):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '0' if guard == 'off' else '1')
    if guard == 'default':
        monkeypatch.delenv('CROSSEX_OPTW_BASELINE_SUBPROCESS')
    monkeypatch.setattr(ipc.BaselineWorkerClient, '_start', lambda *_: pytest.fail('unexpected spawn'))
    if guard == 'time':
        monkeypatch.setattr(time, 'time', lambda: 12345.)
    if guard in ('record', 'record_v2', '_record_round', '_record_states', '_record_v2_states'):
        native = getattr(Baseline, guard)
        monkeypatch.setattr(Baseline, guard, lambda *args, **kwargs: native(*args, **kwargs))
    with Store(':memory:' if guard == 'memory' else tmp_path / 'guard.db') as store:
        engine = make_engine(store, (lambda: 12345.) if guard == 'clock' else time.time)
        try:
            if guard == 'instance':
                monkeypatch.setattr(engine.baseline, 'record', Mock(wraps=engine.baseline.record))
            else:
                assert engine._baseline_worker is None
            engine.refresh_baselines()
            assert store.baseline_state(V1)['count'] == 1
        finally:
            engine.close()


@patch.dict(os.environ)
def test_enabled_engine_env_budget_metrics_and_quote_invalidation(tmp_path, monkeypatch):
    config = dict(CROSSEX_OPTW_BASELINE_SUBPROCESS='1', CROSSEX_OPTW_REVIEW_READ_CACHE='0',
                  CROSSEX_BASELINE_WORKER_CACHE_MB='13', CROSSEX_BASELINE_PARENT_CACHE_MB='5')
    for key in config:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    with Store(tmp_path / 'engine.db') as store:
        for custom in (False, True):
            if custom:
                from tools.crossex_exec import security
                env_file = tmp_path / 'writer.env'
                env_file.write_text(''.join(f'{k}={v}\n' for k, v in config.items()))
                env_file.chmod(0o600)
                if os.name == 'nt':
                    monkeypatch.setattr(security.stat, 'S_IMODE', lambda _: 0o600)
                monkeypatch.setattr(cli, 'run_maintenance', lambda *_: 0)
                assert cli.main(['rebaseline', '--env-file', str(env_file), '--confirm']) == 0
                assert all(os.environ[k] == v for k, v in config.items())
            engine = make_engine(store)
            worker = engine._baseline_worker
            try:
                assert worker.stats()['pid'] is None
                assert engine.baseline._cache.budget == (5 if custom else 24) * 1024**2
                assert worker.child_cache_budget == (13 if custom else 72) * 1024**2
                assert worker.synchronous_mode == 'FULL'
                engine.refresh_baselines()
                assert store.meta('baseline_quotes')['mids'] == MIDS
                engine.market.sample_quotes.side_effect = ValueError('fixture')
                with pytest.raises(ValueError, match='fixture'):
                    engine.refresh_baselines()
                assert store.meta('baseline_quotes')['mids'] == {}
                metrics = cli.Phase3Coordinator(engine, store, {}, ()).metrics()
                assert metrics['baseline_worker'] == worker.stats()
                assert worker.stats()['rounds_ok'] == 2
            finally:
                assert engine.close(worker_timeout=1)


def test_engine_v2_worker_uses_observation_time_and_native_market(tmp_path, monkeypatch):
    from test_crossex_phase2_e2e_runtime import _fx_rows
    from test_exec import instrument

    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    with Store(tmp_path / 'v2.db') as store:
        engine = make_engine(store)
        try:
            now = time.time()
            engine.snapshot = {'external_fx': {'USDC': _fx_rows(now)}}
            monkeypatch.setattr(engine.settings, 'read', lambda: {
                'values': {'hl_data_enabled': 1, 'sampling_min_quote_volume_usd': 100}})
            bn = instrument()
            hl = replace(bn, market=replace(bn.market, exchange='hyperliquid', raw_symbol='BTC'),
                         spec=replace(bn.spec, quote='USDC'))
            engine.market.mapping = {i.market.key: i for i in (bn, hl)}
            engine.market.last_ticker_rows = lambda: {
                k: {'at': now, 'volume': '1000', 'mid': '100'} for k in engine.market.mapping}
            with engine.baseline.inflight_round(now - 5):
                engine._persist_v2_observations(*engine._capture_v2_observations(now - 5))
            assert engine._baseline_worker.stats()['rounds_ok'] == 1
            assert store.baseline_state(V2)['latest_at'] >= now
        finally:
            assert engine.close()


def test_future_quote_round_matches_parent_after_clock_rollback(tmp_path):
    with Store(tmp_path / 'rollback.db') as store:
        client = ipc.BaselineWorkerClient(store._path)
        try:
            started = time.time() + 300
            record(client, started, deadline=started + 20)
            assert store.meta('baseline_quotes')['mids'] == {}
            assert client.stats()['rounds_ok'] == 1
        finally:
            client.close()


def test_v1_wait_preserves_captured_v2_sample(tmp_path, monkeypatch):
    from test_crossex_phase2_e2e_runtime import _fx_rows
    from test_exec import instrument

    stamp = time.time()
    wall = [stamp]
    with Store(tmp_path / 'slow.db') as store:
        engine = make_engine(store, lambda: wall[0])
        try:
            bn = instrument()
            hl = replace(bn, market=replace(bn.market, exchange='hyperliquid', raw_symbol='BTC'),
                         spec=replace(bn.spec, quote='USDC'))
            engine.snapshot = {'external_fx': {'USDC': _fx_rows(stamp)}}
            engine.market.mapping = {i.market.key: i for i in (bn, hl)}
            engine.market.last_ticker_rows = lambda: {
                k: {'at': stamp, 'volume': '1000', 'mid': '100'} for k in engine.market.mapping}
            monkeypatch.setattr(engine.settings, 'read', lambda: {
                'values': {'hl_data_enabled': 1, 'sampling_min_quote_volume_usd': 100}})
            record_v1 = engine._record_baseline
            def slow_v1(*args):
                wall[0] += 25
                record_v1(*args)
            monkeypatch.setattr(engine, '_record_baseline', slow_v1)
            engine.refresh_baselines()
            assert store.meta('baseline_quotes')['mids'] == {}
            assert store.baseline_state(V2)['latest_at'] == stamp
        finally:
            engine.close()


def test_reap_failure_still_retries_locked_fallback(monkeypatch, tmp_path):
    client = ipc.BaselineWorkerClient(tmp_path / 'failed.db')
    monkeypatch.setattr(client, '_exchange', Mock(side_effect=TimeoutError))
    monkeypatch.setattr(client, '_stop', Mock(return_value=False))
    with Store(client.db_path) as store, Store(client.db_path) as external:
        store.db.execute('PRAGMA busy_timeout=0')
        external.db.execute('BEGIN IMMEDIATE')
        baseline = Baseline(store)
        attempts = []
        def write():
            attempts.append(100.)
            try:
                baseline.record(MIDS, BASES, at=100.)
            except sqlite3.OperationalError:
                external.db.rollback()
                raise
        record(client, 100., fallback=write)
        assert not attempts
        assert client._unreaped
        monkeypatch.setattr(client, '_stop', Mock(return_value=True))
        monkeypatch.setattr(client, '_exchange', Mock(return_value={'ok': True, 'duration_ms': 1}))
        client.record_v2(OBS, sample_now=101., active=lambda: True, fallback=unexpected_fallback)
        assert attempts == [100., 100.]
        assert store.baseline_state(V1)['latest_at'] == 100.
    assert client.stats()['consecutive_failures'] == client.rounds_fallback == 1


def test_unreaped_writer_cannot_overwrite_newer_quote(tmp_path, monkeypatch):
    client = ipc.BaselineWorkerClient(tmp_path / 'late.db')
    resume, exited = threading.Event(), threading.Event()
    dispatch = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(client, '_exchange', dispatch)
    monkeypatch.setattr(client, '_stop', lambda deadline: exited.is_set())
    with Store(client.db_path) as parent, Store(client.db_path) as child, ThreadPoolExecutor(1) as pool:
        baseline = Baseline(parent)
        replayed = []

        def old_writer():
            assert resume.wait(2)
            Baseline(child).record({}, BASES, at=100.)
            exited.set()

        def submit(stamp):
            def replay():
                baseline.record(MIDS, BASES, at=stamp)
                replayed.append(stamp)
            record(client, stamp, fallback=replay)

        old = pool.submit(old_writer)
        try:
            submit(100.)
            submit(130.)
            assert not replayed and parent.meta('baseline_quotes') is None
            assert client.rounds_fallback == 2
            dispatch.assert_called_once()
        finally:
            resume.set()
        old.result(1)
        assert parent.meta('baseline_quotes') == {'at': 100., 'mids': {}}
        monkeypatch.setattr(client, '_exchange', Mock(return_value={'ok': True, 'duration_ms': 1}))
        client.record_v2(OBS, sample_now=131., active=lambda: True, fallback=unexpected_fallback)
        assert replayed == [100., 130.]
        assert not client._pending_replays and not client._unreaped
        assert parent.meta('baseline_quotes') == {'at': 130., 'mids': MIDS}
        assert parent.baseline_state(V1)['count'] == 2


@pytest.mark.parametrize('busy_ms', [0, 300])
def test_locked_round_retained_and_replayed_in_order(tmp_path, monkeypatch, busy_ms):
    client = ipc.BaselineWorkerClient(tmp_path / 'busy.db')
    client.degraded = True
    with Store(client.db_path) as store, sqlite3.connect(client.db_path) as writer:
        baseline = Baseline(store)
        store.db.execute(f'PRAGMA busy_timeout={busy_ms}')
        attempts = []
        def submit(stamp):
            def replay():
                attempts.append((stamp, time.monotonic()))
                baseline.record_v2(OBS, now=stamp)
            client.record_v2(OBS, sample_now=stamp, active=lambda: True, fallback=replay)

        writer.execute('BEGIN IMMEDIATE')
        start = time.monotonic()
        submit(100.)
        assert len(attempts) >= 2
        assert time.monotonic() - start < .45
        assert all(at - start < .26 for _, at in attempts)
        assert store.db.execute('PRAGMA busy_timeout').fetchone()[0] == busy_ms
        submit(130.)
        assert all(stamp == 100. for stamp, _ in attempts)
        assert len(client._pending_replays) == 2 and client.rounds_fallback == 2
        writer.rollback()
        attempts.clear()
        submit(160.)
        assert [stamp for stamp, _ in attempts] == [100., 130., 160.]
        assert not client._pending_replays and client.rounds_fallback == 3
        assert store.baseline_state(V2)['count'] == 3
        assert [row[0] for row in store.db.execute(
            'SELECT at FROM baseline_samples WHERE pair_key=? ORDER BY at', (V2,))] == [100., 130., 160.]


def test_per_operation_degradation_and_idempotent_event_retry(monkeypatch, tmp_path):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    with Store(tmp_path / 'event.db') as store:
        engine = make_engine(store)
        client = engine._baseline_worker
        try:
            monkeypatch.setattr(client, '_exchange', lambda msg, active: (
                {'ok': True, 'duration_ms': 1} if msg['op'] == 'record' else {'ok': False, 'error_type': 'V2Error'}))
            publish = client.on_fallback_event
            attempts = []
            def publish_event(event_id, reason):
                attempts.append(event_id)
                if len(attempts) == 1:
                    raise sqlite3.OperationalError('database is locked')
                publish(event_id, reason)
                if len(attempts) == 2:
                    raise OSError('lost acknowledgement')
            client.on_fallback_event = publish_event
            fallback = Mock()
            for n in range(3):
                record(client, 100 + n)
                client.record_v2(OBS, sample_now=100 + n, active=lambda: True, fallback=fallback)
                assert client.stats()['consecutive_failures'] == n + 1
                assert client.degraded == (n == 2)
            assert not store.events() and fallback.call_count == 3
            for n in range(3):
                record(client, 200 + n, fallback=fallback)
            events = [row for row in store.events() if row['kind'] == 'BASELINE_WORKER_FALLBACK']
            assert len(events) == 1 and attempts == [events[0]['cid']] * 3
            assert client._pending_fallback_event is None
        finally:
            engine.close()


def submit_v2(client, baseline, stamp, observations=OBS):
    client.record_v2(observations, sample_now=stamp, active=lambda: True,
                     fallback=lambda: baseline.record_v2(observations, now=stamp))


def test_locked_replay_preserves_decimal_admission_decision(tmp_path):
    now = 120000
    observations = [(*OBS[0][:7], '1', '1.007999', '1')]
    history = [(V2, now // 30 - i, now - i * 30, '79' if i <= 180 else '81') for i in range(1, 361)]
    with Store(tmp_path / 'replay.db') as store, Store(tmp_path / 'direct.db') as direct:
        client = ipc.BaselineWorkerClient(store._path)
        client.degraded = True
        replay, reference = Baseline(store, lambda: now), Baseline(direct, lambda: now)
        for target in (store, direct):
            target.add_baseline_samples(history, now)
        with sqlite3.connect(store._path) as writer:
            writer.execute('BEGIN IMMEDIATE')
            with localcontext() as ctx:
                ctx.prec = 4
                reference.record_v2(observations, now=now)
                submit_v2(client, replay, now, observations)
            assert len(client._pending_replays) == 1
            writer.rollback()
            assert client.close()
        assert store.baseline_samples(V2, now, now) == direct.baseline_samples(V2, now, now)
        assert store.baseline_state(V2) == direct.baseline_state(V2)
        assert store.baseline_state(V2)['count'] == 361
        for baseline in (reference, replay):
            with pytest.raises(ValueError, match='^structural_spread$'):
                baseline.require_v2(*OBS[0][:7])


def test_default_busy_timeout_never_blocks_foreground_reader(tmp_path):
    with Store(tmp_path / 'budget.db') as store, ThreadPoolExecutor(2) as pool:
        baseline = Baseline(store)
        client = ipc.BaselineWorkerClient(store._path)
        client.degraded = True
        assert store.db.execute('PRAGMA busy_timeout').fetchone()[0] == 5000
        locked, attempting = threading.Event(), threading.Event()

        def hold_writer():
            with sqlite3.connect(store._path) as external:
                external.execute('BEGIN IMMEDIATE')
                locked.set()
                time.sleep(.6)
                external.rollback()

        def submit():
            start = time.monotonic()
            submit_v2(client, baseline, 100.)
            return time.monotonic() - start

        writer = pool.submit(hold_writer)
        assert locked.wait(2)
        store.db.set_trace_callback(lambda sql: attempting.set() if sql == 'BEGIN IMMEDIATE' else None)
        attempt = pool.submit(submit)
        assert attempting.wait(1)
        start = time.monotonic()
        store.meta('state')
        assert time.monotonic() - start < .05
        assert attempt.result(1) <= .35
        assert len(client._pending_replays) == 1
        assert store.db.execute('PRAGMA busy_timeout').fetchone()[0] == 5000
        writer.result(2)
        assert client.close()
        assert store.baseline_state(V2)['count'] == 1
        assert store.db.execute('PRAGMA busy_timeout').fetchone()[0] == 5000


def test_replay_respects_store_lock_deadline(tmp_path):
    with Store(tmp_path / 'store-lock.db') as store, ThreadPoolExecutor(1) as pool:
        baseline = Baseline(store)
        client = ipc.BaselineWorkerClient(store._path)
        client.degraded = True
        with store.lock:
            pool.submit(submit_v2, client, baseline, 100.).result(.35)
            assert len(client._pending_replays) == 1
        assert client.close()
        assert store.baseline_state(V2)['latest_at'] == 100.


def test_engine_close_retries_delivery_after_writer_unlocks(tmp_path, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    path = tmp_path / 'close.db'
    with Store(path) as store, sqlite3.connect(path) as writer:
        engine = make_engine(store)
        engine._baseline_worker.degraded = True
        writer.execute('BEGIN IMMEDIATE')
        engine._persist_v2_observations(OBS, 100.)
        assert not engine.close(worker_timeout=.05)
        assert len(engine._baseline_worker._pending_replays) == 1
        writer.rollback()
        assert engine.close(worker_timeout=2)
        assert not engine._baseline_worker._pending_replays
    with Store(path) as reopened:
        assert [r[0] for r in reopened.baseline_samples(V2, 0, 100)] == [100.]
        assert reopened.baseline_state(V2)['latest_at'] == 100.


def test_overlapping_engine_close_preserves_longer_drain(tmp_path, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    with Store(tmp_path / 'overlap.db') as store, sqlite3.connect(store._path) as writer, ThreadPoolExecutor(1) as pool:
        engine = make_engine(store)
        engine._baseline_worker.degraded = True
        writer.execute('BEGIN IMMEDIATE')
        engine._persist_v2_observations(OBS, 100.)
        draining = threading.Event()
        store.db.set_trace_callback(lambda sql: draining.set() if sql == 'BEGIN IMMEDIATE' else None)
        first = pool.submit(engine.close, worker_timeout=2)
        assert draining.wait(1)
        try:
            assert not engine.close(worker_timeout=.05)
        finally:
            writer.rollback()
        assert first.result(2)
        assert store.baseline_state(V2)['latest_at'] == 100.


def test_eighteen_locked_rounds_all_reach_sqlite(tmp_path):
    with Store(tmp_path / 'backlog.db') as store, sqlite3.connect(store._path) as writer:
        baseline = Baseline(store)
        client = ipc.BaselineWorkerClient(store._path)
        client.degraded = True
        writer.execute('BEGIN IMMEDIATE')
        for n in range(18):
            submit_v2(client, baseline, n * 30)
        assert len(client._pending_replays) == 18
        writer.rollback()
        submit_v2(client, baseline, 540)
        assert [at for at, _ in store.baseline_samples(V2, 0, 540)] == list(range(0, 541, 30))
        assert store.baseline_state(V2)['count'] == 19
        assert client.close()


def test_over_1200_queued_rounds_only_expire_outside_ten_hours(tmp_path, monkeypatch):
    client = ipc.BaselineWorkerClient(tmp_path / 'retention.db')
    client._unreaped = True
    monkeypatch.setattr(client, '_stop', lambda *args, **kwargs: False)
    delivered = []
    # The newest stamp arrives first and an undated parent hook must survive pruning.
    stamps = [36001, None, 0, 1, *range(2, 1201)]
    for stamp in stamps:
        client.replay('record', lambda: True, lambda at=stamp: delivered.append(at), started=stamp)
    monkeypatch.setattr(client, '_stop', lambda *args, **kwargs: True)
    assert client.close()
    assert delivered == [stamp for stamp in stamps if stamp != 0]


def test_locked_invalid_identity_and_queued_failure_do_not_block_later_rounds(tmp_path, caplog):
    with Store(tmp_path / 'invalid.db') as store, sqlite3.connect(store._path) as writer:
        baseline = Baseline(store)
        client = ipc.BaselineWorkerClient(store._path)
        client.degraded = True
        writer.execute('BEGIN IMMEDIATE')
        submit_v2(client, baseline, 30)
        invalid = [('unsupported', *OBS[0][1:])]
        with pytest.raises(ValueError, match='baseline_identity_invalid'):
            submit_v2(client, baseline, 60, invalid)
        assert len(client._pending_replays) == 1

        def invalid_write():
            raise TypeError('private observation contents')

        client.record_v2(OBS, sample_now=60, active=lambda: True, fallback=invalid_write)
        assert len(client._pending_replays) == 2
        writer.rollback()
        for stamp in (90, 150):
            record(client, stamp, fallback=lambda: baseline.record(MIDS, BASES, at=stamp))
            submit_v2(client, baseline, stamp + 30)
        assert [at for at, _ in store.baseline_samples(V1, 0, 180)] == [90, 150]
        assert [at for at, _ in store.baseline_samples(V2, 0, 180)] == [30, 120, 180]
        assert 'baseline_replay_failed' in caplog.text and 'private observation' not in caplog.text
        with pytest.raises(TypeError, match='private observation'):
            client.record_v2(OBS, sample_now=210, active=lambda: True, fallback=invalid_write)
        assert client.close()


@pytest.mark.skipif(os.name != 'nt', reason='Windows process sentinel')
def test_windows_parent_exit_stops_active_batch(monkeypatch, tmp_path):
    parent = SimpleNamespace(pid=os.getpid(), is_alive=Mock(return_value=True))
    monkeypatch.setattr(ipc.multiprocessing, 'parent_process', lambda: parent)
    conn = Mock()
    conn.recv.return_value = dict(op='record_v2', observations=OBS, sample_now=time.time())
    def write(*args, active, **kwargs):
        assert active()
        parent.is_alive.return_value = False
        assert not active()
    baseline = Mock()
    baseline.record_v2.side_effect = write
    monkeypatch.setattr(ipc, 'budgeted_baseline', lambda *_: baseline)
    ipc._worker_main(conn, tmp_path / 'parent.db', 100, None, parent.pid)
    baseline.record_v2.assert_called_once()
    conn.close.assert_called_once()


def test_nice_denied_reports_startup_failure_and_falls_back(monkeypatch, tmp_path):
    nice = Mock(side_effect=PermissionError('nice denied'))
    monkeypatch.setattr(ipc, 'os', SimpleNamespace(name='posix', nice=nice))
    client = ipc.BaselineWorkerClient(tmp_path / 'nice.db')
    conn = Mock()
    def exchange(*_):
        ipc._worker_main(conn, client.db_path, 100, None, 123)
        return conn.send.call_args.args[0]
    monkeypatch.setattr(client, '_exchange', exchange)
    fallback = Mock()
    record(client, 123., fallback=fallback)
    conn.send.assert_called_once_with(dict(ok=False, error_type='NiceError', error='nice denied'))
    fallback.assert_called_once_with()
    assert client.stats()['consecutive_failures'] == 1
    assert not client.db_path.exists()


def test_sqlite_full_retains_pending_replay_until_space_recovers(tmp_path, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    path = tmp_path / 'full.db'
    obs = [(f'T{i}', 'binance', 'hyperliquid', f'T{i}USDT', f'T{i}', 'USDT', 'USDC',
            '100', '100.5', '1') for i in range(120)]
    with Store(path) as store, sqlite3.connect(path) as writer:
        engine = make_engine(store)
        engine._baseline_worker.degraded = True
        writer.execute('BEGIN IMMEDIATE')
        engine._persist_v2_observations(obs, 100.)
        assert len(engine._baseline_worker._pending_replays) == 1
        writer.rollback()
        pages = store.db.execute('PRAGMA page_count').fetchone()[0]
        store.db.execute(f'PRAGMA max_page_count={pages}')
        try:
            assert not engine.close(worker_timeout=.5)
            assert len(engine._baseline_worker._pending_replays) == 1
        finally:
            store.db.execute('PRAGMA max_page_count=1073741823')
        assert engine.close(worker_timeout=5)
        assert not engine._baseline_worker._pending_replays
        assert store.db.execute('SELECT count(*) FROM baseline_samples').fetchone()[0] == 120


def test_large_unlocked_degraded_v1_round_completes_without_starving_v2(tmp_path):
    with Store(tmp_path / 'large.db') as store:
        baseline = Baseline(store)
        client = ipc.BaselineWorkerClient(store._path, store=store)
        client.degraded = True
        bases = tuple(f'C{i}' for i in range(256))
        mids = {ex: {b: '100' for b in bases} for ex in ('binance', 'bitget')}
        orig_save = baseline._save_round_states

        def slow_batch(*args, **kwargs):
            time.sleep(.15)
            return orig_save(*args, **kwargs)

        with patch.object(baseline, '_save_round_states', side_effect=slow_batch):
            client.record(mids, bases, started=100., quotes_deadline=120., active=lambda: True,
                          fallback=lambda: baseline.record(mids, bases, at=100.))
        assert not client._pending_replays
        for n in range(4):
            submit_v2(client, baseline, 130. + n * 30)
        assert not client._pending_replays
        assert store.baseline_state(V2)['count'] == 4
        assert client.close()


def test_v1_quote_revocation_with_unsupported_base_enqueues_and_revokes(tmp_path, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    path = tmp_path / 'revoke.db'
    with Store(path) as store, sqlite3.connect(path) as writer:
        engine = make_engine(store)
        engine.bases = ('BTC', '牛来')
        engine._baseline_worker.degraded = True
        engine.refresh_baselines()
        assert store.meta('baseline_quotes')['mids'] == MIDS
        engine.market.sample_quotes.side_effect = RuntimeError('feed_down')
        writer.execute('BEGIN IMMEDIATE')
        with pytest.raises(RuntimeError, match='feed_down'):
            engine.refresh_baselines()
        assert len(engine._baseline_worker._pending_replays) == 1
        writer.rollback()
        assert engine.close(worker_timeout=2)
        assert store.meta('baseline_quotes')['mids'] == {}


def test_baseline_reader_class_hook_disables_subprocess(tmp_path, monkeypatch):
    from tools.crossex_exec.storage import BaselineReader

    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    monkeypatch.setattr(ipc.BaselineWorkerClient, '_start', lambda *_: pytest.fail('unexpected spawn'))
    with Store(tmp_path / 'reader_hook.db') as store:
        engine = make_engine(store)
        try:
            def broken_iter(*args, **kwargs):
                raise ValueError('reader_hook_triggered')

            monkeypatch.setattr(BaselineReader, 'iter_baseline_windows', broken_iter)
            assert not engine._native_baseline_writer()
            with pytest.raises(ValueError, match='reader_hook_triggered'):
                engine.refresh_baselines()
        finally:
            engine.close()


def test_direct_sqlite_full_on_empty_queue_enqueues_and_recovers(tmp_path, monkeypatch):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    path = tmp_path / 'direct_full.db'
    obs = [(f'D{i}', 'binance', 'hyperliquid', f'D{i}USDT', f'D{i}', 'USDT', 'USDC',
            '100', '100.5', '1') for i in range(120)]
    with Store(path) as store:
        engine = make_engine(store)
        engine._baseline_worker.degraded = True
        pages = store.db.execute('PRAGMA page_count').fetchone()[0]
        store.db.execute(f'PRAGMA max_page_count={pages}')
        try:
            engine._persist_v2_observations(obs, 100.)
            assert len(engine._baseline_worker._pending_replays) == 1
        finally:
            store.db.execute('PRAGMA max_page_count=1073741823')
        assert engine.close(worker_timeout=5)
        assert not engine._baseline_worker._pending_replays
        assert store.db.execute('SELECT count(*) FROM baseline_samples').fetchone()[0] == 120


def test_locked_large_v2_submission_stays_under_250ms_budget(tmp_path):
    with Store(tmp_path / 'large_locked.db') as store, sqlite3.connect(store._path) as writer:
        baseline = Baseline(store)
        client = ipc.BaselineWorkerClient(store._path, store=store)
        client.degraded = True
        large_obs = [(f'S{i}', 'binance', 'hyperliquid', f'S{i}USDT', f'S{i}', 'USDT', 'USDC',
                      '100', '100.5', '1') for i in range(4000)]
        writer.execute('BEGIN IMMEDIATE')
        submit_v2(client, baseline, 100.)
        started = time.monotonic()
        submit_v2(client, baseline, 130., large_obs)
        elapsed = time.monotonic() - started
        assert elapsed <= .25, elapsed
        assert len(client._pending_replays) == 2
        writer.rollback()
        assert client.close(timeout=5)
        assert store.db.execute('SELECT count(*) FROM baseline_samples').fetchone()[0] == 4001

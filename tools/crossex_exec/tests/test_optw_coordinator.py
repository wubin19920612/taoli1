"""WP-3B coordinator regressions, with controlled deadlines and no live transports."""
from collections import deque
from pathlib import Path
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools.crossex_exec import __main__ as cli
from tools.crossex_exec.tests.benchmarks import benchmark_latency
from tools.crossex_exec.settings import Settings
from tools.crossex_exec.storage import Store
from tools.crossex_exec.tests.benchmarks.benchmark_latency import instruments


def test_stop_obeys_review_cache_lock_deadline_and_retries(tmp_path):
    with Store(tmp_path / 'stop.db') as store:
        engine = cli.Engine(store, Mock(), Mock())
        coord = cli.Phase3Coordinator(engine, store, {'CROSSEX_OPTW_COLD_PREFETCH': '1'}, ())
        acquired = threading.Event()

        def hold():
            with engine._review_cache_lock:
                acquired.set()
                time.sleep(.2)

        worker = threading.Thread(target=hold)
        worker.start()
        try:
            assert acquired.wait(1)
            started = time.monotonic()
            assert coord.stop(worker_timeout=.01) is False
            assert time.monotonic() - started < .05
        finally:
            worker.join()
            assert coord.stop(worker_timeout=1)
            assert engine.close()


def test_stop_with_wall_clock_only(running, monkeypatch):
    coord, _ = running
    monkeypatch.setattr(cli, 'time', SimpleNamespace(time=time.time, sleep=time.sleep))
    assert coord.stop()


def test_gil_interval(monkeypatch):
    setter = Mock()
    monkeypatch.setattr(sys, 'setswitchinterval', setter)
    for raw in [None, '', 'abc', True, False, 0, 'nan', float('inf'), '-inf', .499, 5.001, -1]:
        assert cli._apply_gil_switch_interval(raw) is None
    setter.assert_not_called()
    for raw, seconds in [('0.5', .0005), (2, .002), (5., .005)]:
        assert cli._apply_gil_switch_interval(raw) == seconds
        setter.assert_called_with(seconds)


@pytest.fixture
def running(tmp_path, monkeypatch):
    with Store(tmp_path/'exec.db') as store:
        clock = [100.]
        engine = SimpleNamespace(market=SimpleNamespace(mapping={}), bases=(), universe=object(),
                                 clock=lambda: clock[0], settings=Settings(store), accounts=object(),
                                 risk='RUN', active_maker_pair=lambda: None, stop_file=tmp_path/'STOP')
        monkeypatch.setattr(cli.WsBooks, 'start', lambda self: None)
        monkeypatch.setattr(cli.Prewarmer, 'start', lambda self: None)
        coord = cli.Phase3Coordinator(engine, store, {'CROSSEX_PHASE3_MODE':'2'}, ())
        try:
            coord.refresh()
            coord.next_catalog = float('inf')
            yield coord, clock
        finally:
            coord.stop()


def test_refresh_steady_and_external_invalidations(running, monkeypatch):
    coord, wall = running
    store, ws = coord.store, coord.ws
    snap = Mock(wraps=ws.status_snapshot)
    monkeypatch.setattr(ws, 'status_snapshot', snap)
    occupancy = Mock(side_effect=AssertionError('full slot scan'))
    monkeypatch.setattr(ws, 'occupancy', occupancy)
    read = Mock(wraps=coord._read_plan_settings)
    monkeypatch.setattr(coord, '_read_plan_settings', read)

    def steady():
        coord.next_catalog = float('inf')
        coord.refresh()
        read.reset_mock()
        queries = []
        store.db.set_trace_callback(queries.append)
        try:
            coord.refresh()
        finally:
            store.db.set_trace_callback(None)
        assert len(queries) <= 2, queries
        assert not read.called

    def full():
        read.reset_mock()
        coord.refresh()
        assert read.called

    steady()
    with Store(store._baseline_path) as external:
        external.set_meta('phase3_runtime', dict(mode=3, version=1, source='admin_api', updated_at=100))
        full()
        assert coord.engine.phase3_mode == 3
        steady()
        external.set_meta('runtime_config', dict(version=1, values={'min_excess_bps':20}))
        full()
        steady()
        for table in ('orders', 'pairs'):
            external.db.execute('INSERT INTO table_revision(name,rev) VALUES (?,1) '
                                'ON CONFLICT(name) DO UPDATE SET rev=rev+1', (table,))
            full()
            steady()
        key = 'binance|future|BTCUSDT'
        external.set_meta('instrument_cooldowns', {key: {'until':105}})
        full()
        assert coord._last_instrument_cooldown_active == {key}
        steady()
        wall[0] = 105.
        full()
        assert not coord._last_instrument_cooldown_active
        steady()
        wall[0] = 101.
        full()
        assert coord._last_instrument_cooldown_active == {key}
        steady()
        coord.engine.stop_file.touch()
        full()
        full()
        coord.engine.stop_file.unlink()
        steady()
        external.set_meta('state', 'HALTED')
        full()
        full()
        external.set_meta('state', 'RUNNING')
        steady()
        version = ws.topology_version()
        snap.return_value = (version, 1)
        coord._next_pending_drain = 0
        drains = coord._reconcile_count
        full()
        assert coord._reconcile_count == drains+1
        snap.return_value = (version+1, 0)
        full()
        assert snap.call_count >= 10
        occupancy.assert_not_called()
        external.set_meta('phase3_runtime', dict(mode=0, version=1, source='admin_api', updated_at=101))
        full()
        assert coord.ws is None and coord.engine.phase3_mode == 0


def test_steady_sql_with_native_stop_locks(running):
    coord, _ = running
    store = coord.store
    coord.engine.stops = cli.StopLocks(store)
    coord.refresh()
    def trace_refresh():
        statements = []
        store.db.set_trace_callback(statements.append)
        try:
            coord.refresh()
        finally:
            store.db.set_trace_callback(None)
        return statements
    fast = trace_refresh()
    coord._refresh_fast = False
    legacy = trace_refresh()
    assert len(fast) <= 2 and len(fast) < len(legacy), (fast, legacy)
    print(f'steady_refresh_sql baseline={len(legacy)} optw={len(fast)}')


def test_projection_read_failure_and_disabled_switch(running, monkeypatch):
    coord, _ = running
    coord.refresh()
    read = Mock(wraps=coord._read_plan_settings)
    monkeypatch.setattr(coord, '_read_plan_settings', read)
    monkeypatch.setattr(coord.store, 'orders_pairs_version', Mock(side_effect=RuntimeError('read failed')))
    coord.refresh()
    read.assert_called_once()
    coord._refresh_fast = False
    coord.refresh()
    coord.refresh()
    assert read.call_count == 3
    coord._refresh_fast = True
    monkeypatch.setattr(coord, 'store', Mock(wraps=coord.store))
    coord.refresh()
    coord.refresh()
    assert read.call_count == 5


def test_catalog_signature_reuse_requires_published_identity_and_revision(running, monkeypatch):
    coord, _ = running
    market = object.__new__(cli.MarketData)
    leg, _ = instruments('TEST')
    market.mapping = {leg.market.key:leg}
    coord.engine.market = market
    coord.engine.bases = ('OTHER',)
    coord.store.set_meta('mapping', {'at':123})
    reads = []
    cls = type(leg)
    original = cls.__getattribute__
    def traced(inst, field):
        if field == 'tick':
            reads.append(inst)
        return original(inst, field)
    monkeypatch.setattr(cls, '__getattribute__', traced)
    coord._select()
    assert len(reads) == 1
    coord._select()
    assert len(reads) == 1
    coord.store.set_meta('mapping', {'at':123})
    coord._select()
    assert len(reads) == 2
    market.mapping = dict(market.mapping)
    coord._select()
    assert len(reads) == 3
    coord.engine.market = SimpleNamespace(mapping=market.mapping)
    leg.tick = '.02'
    coord._select()
    assert len(reads) == 4 and coord._select_cache[0][0][4] == '.02'


@pytest.mark.parametrize('interruption', ['count', 'single', 'urgent', 'tick', 'time', 'account', 'watch', 'maker',
                                          'halt', 'stop'])
def test_fifo_and_preemption(interruption, monkeypatch):
    clock, log, waits = [10.], [], []
    queue = deque(range(6))
    data = {'state':'RUNNING'}
    stopped = [False]
    store = SimpleNamespace(meta=data.get, pairs=lambda **kw: [])
    engine = SimpleNamespace(risk='RUN', phase3_mode=3, ws_counts={}, ws_latency={})
    config = {'CROSSEX_OPTW_WS_BURST_MAX':'1' if interruption == 'single' else '4'}
    coord = cli.Phase3Coordinator(engine, store, config, ())
    monkeypatch.setattr(cli, 'time', SimpleNamespace(time=lambda: 400., monotonic=lambda: clock[0]))
    monkeypatch.setattr(cli, 'emit', lambda *a, **kw: None)
    urgent = [False]
    def take_urgent():
        before, urgent[0] = urgent[0], False
        return before
    coord.ws = SimpleNamespace(read_books=lambda *_: (None, None),
                               bus=SimpleNamespace(take_maker_urgent=take_urgent,
                                                   pop=lambda: (queue.popleft(),) if queue else None))
    coord.refresh = lambda: None
    engine.tick = lambda: log.append('tick')
    engine.step_maker = lambda urgent=False: log.append('urgent' if urgent else 'maker')
    def publish():
        data.update(account_snapshot_version=2, external_income={'reason':'external_refresh_pending'})
        coord.hub.notify('account_refresh')
    def watch():
        if interruption == 'watch' and 'account_snapshot_version' not in data:
            publish()
        return False
    engine.step_watch = watch
    def certify():
        if data.pop('external_income', None):
            log.append('certify')
    engine.reconcile_if_refresh_pending = certify
    def ingest(item):
        n, = item
        log.append(n)
        if n == 0:
            if interruption == 'urgent':
                urgent[0] = True
            elif interruption in ('tick', 'time'):
                clock[0] += .101 if interruption == 'tick' else .005
            elif interruption == 'account':
                publish()
            elif interruption == 'maker':
                coord.hub.notify('maker_step')
            elif interruption == 'halt':
                data['state'] = 'HALTED'
            elif interruption == 'stop':
                stopped[0] = True
    engine.ingest_ws = ingest
    old_wait = coord.hub.wait_next
    def wait(seq, timeout):
        waits.append((len(queue), timeout))
        if not queue or len(waits) > 20:
            stopped[0] = True
        return old_wait(seq, 0)
    coord.hub.wait_next = wait
    coord.run(SimpleNamespace(has_pending=lambda: False), False, lambda: stopped[0])
    observed = [x for x in log if isinstance(x, int)]
    assert observed == ([0] if interruption in ('halt', 'stop') else list(range(6)))
    if interruption == 'count':
        assert waits[0] == (2, 0)
        assert list(coord._timings['dispatch_burst']) == [4, 2]
        assert waits[-1][1] > 0  # final empty pop permits sleep
    elif interruption == 'watch':
        assert log.index('certify') < log.index(0)
    else:
        assert waits[0] == (5, 0)
        expected = {'urgent':'urgent', 'tick':'tick', 'account':'certify', 'maker':'maker'}.get(interruption)
        if expected:
            assert expected in log[log.index(0)+1:log.index(1)]


def test_cold_prefetch_lifecycle_and_empty_gate(monkeypatch):
    with Store(':memory:') as store:
        started, release = threading.Event(), threading.Event()
        worker_threads = []
        def prefetch(legs, *, deadline, generation, monotonic):
            assert deadline == pytest.approx(monotonic() + .75)
            worker_threads.append(threading.get_ident())
            started.set()
            assert release.wait(3)
        engine = SimpleNamespace(phase3_mode=3, can_open=Mock(return_value=True), ingest=Mock(),
                                 cold_shadow_prefetch_spec=lambda r: ('key', (1, 2)),
                                 prefetch_cold_instruments=prefetch, last_ingest_yielded=True)
        coord = cli.Phase3Coordinator(engine, store, {}, ())
        poller = cli.ShadowPoller(None, coord.hub)
        rows = deque()
        now = [10.]
        def consume():
            cli.consume_triggers(engine, store, poller, rows, cold_prefetch=coord._cold_prefetch,
                                 monotonic=lambda: now[0])
        try:
            consume()
            engine.can_open.assert_not_called()
            poller.rows.update(a={'id':'a'}, b={'id':'b'})
            assert poller.has_pending()
            consume()
            assert not poller.has_pending() and started.wait(1)
            assert len(worker_threads) == 1 and worker_threads[0] != threading.get_ident()
            engine.ingest.assert_not_called()
            assert [r['id'] for r in rows] == ['a', 'b']
            now[0] += .81
            rows.appendleft({'id':'new-normal'})
            consume()
            engine.ingest.assert_called_once_with({'id':'a'})
            release.set()
            assert 'shadow' in coord.hub.wait_next(0, 2)[1]
            consume()
            assert engine.ingest.call_args.args == ({'id':'b'},)
            assert rows.popleft() == {'id':'new-normal'} and not rows
            # A new completed prefetch is serviced immediately before the deadline.
            poller.rows['c'] = {'id':'c'}
            seq = coord.hub.wake_seq
            consume()
            assert 'shadow' in coord.hub.wait_next(seq, 2)[1]
            consume()
            assert engine.ingest.call_args.args == ({'id':'c'},)
        finally:
            release.set()
            coord.stop()
        monkeypatch.setenv('CROSSEX_OPTW_COLD_PREFETCH', '0')
        off = cli.Phase3Coordinator(engine, store, {}, ())
        try:
            assert off._cold_prefetch is None
            rows.append({'id':'direct'})
            cli.consume_triggers(engine, store, poller, rows, cold_prefetch=off._cold_prefetch)
            assert engine.ingest.call_args.args == ({'id':'direct'},)
        finally:
            off.stop()


def test_prefetch_queue_saturation_and_submit_failure_fall_through():
    with Store(':memory:') as store:
        release = threading.Event()
        engine = SimpleNamespace(phase3_mode=3, can_open=lambda: True, ingest=Mock(), last_ingest_yielded=True,
                                 cold_shadow_prefetch_spec=lambda r: (r['id'], [r['id']]),
                                 prefetch_cold_instruments=lambda _, **context: release.wait(5))
        coord = cli.Phase3Coordinator(engine, store, {}, ())
        prefetch = coord._cold_prefetch
        source = SimpleNamespace(poll=lambda: [])
        pending = deque({'id':str(n)} for n in range(9))
        try:
            cli.consume_triggers(engine, store, source, pending, cold_prefetch=prefetch)
            engine.ingest.assert_called_once_with({'id':'8'})
            assert list(prefetch.jobs) == [str(n) for n in range(8)]
            assert len(pending) == 8
            release.set()
            prefetch.pool.shutdown()
            # Rejected submissions cannot postpone or consume the row.
            pending.appendleft({'id':'new'})
            for _ in range(9):
                cli.consume_triggers(engine, store, source, pending, cold_prefetch=prefetch)
            assert not pending
            assert sorted(call.args[0]['id'] for call in engine.ingest.call_args_list) == [
                '0', '1', '2', '3', '4', '5', '6', '7', '8', 'new']
        finally:
            release.set()
            coord.stop()


def test_metrics_are_additive_and_read_only(running):
    coord, _ = running
    coord.engine.ws_latency = {'enqueue_to_review':[1, 5]}
    coord.engine.ws_counts = {'received':2}
    coord.engine.ws_diag_metrics = lambda: {'counts': {'stale_dropped':1}}
    changes = coord.store.db.total_changes
    for i in range(300):
        coord._timings['tick_ms'].append(i)
    result = coord.metrics()
    assert result.pop('ws_diag') == {'counts': {'stale_dropped':1}}
    assert set(result.pop('store_lock')) == {'wait_ms', 'hold_ms'}
    timings = result.pop('loop_timing')
    assert set(timings) == {'pre_dispatch_ms', 'tick_ms', 'shadow_ms', 'refresh_ms', 'dispatch_burst'}
    assert timings['tick_ms'] == dict(count=256, p50=171, p95=287, max=299)
    assert result == dict(mode=2, eligible=0, subscribed=0, valid_books=0, candidates={'received':2},
                          reconciles=0, retires=0, occupancy=coord.ws.occupancy(),
                          residency=dict(pinned=0, pinned_overflow=False, buckets=dict(coord._last_plan.buckets)),
                          enqueue_to_review=dict(count=2, p50_ms=1, p95_ms=5))
    assert coord.store.db.total_changes == changes


def test_offline_benchmark_compare():
    proc = subprocess.run([sys.executable, '-B', '-m', 'tools.crossex_exec.tests.benchmarks.benchmark_latency', '--mode', 'compare',
                           '--duration', '1', '--keys', '32', '--rest-ms', '30',
                           '--gil-switch-ms', '1', '--writer-interval', '.3'],
                          cwd=Path(__file__).resolve().parents[3], capture_output=True, text=True, timeout=40)
    assert proc.returncode == 0, proc.stderr
    results = json.loads(proc.stdout)
    for mode in ('baseline', 'optw'):
        result = results[mode]
        assert result['slots'] == 192 and result['processed_candidates'] > 0
        assert result['baseline_rounds'] and result['cold_rest_calls']
        assert {'review_rejected', 'funding_diff'} <= result['review_by_reason'].keys()
        assert result['store_lock']['hold_ms']['count'] > 0
        assert result['gil_switch_ms'] == pytest.approx(5 if mode == 'baseline' else 1)
        assert result['writer_interval'] == .3
        assert result['parent_cpu_seconds'] > 0
        assert (result['child_cpu_seconds'] > 0) == (mode == 'optw')
        assert result['cpu_seconds'] == result['total_cpu_seconds'] == (
            result['parent_cpu_seconds'] + result['child_cpu_seconds'])
    ratios = results['optw_over_baseline']
    for metric in ('parent_cpu_seconds', 'total_cpu_seconds', 'cpu_seconds'):
        assert ratios[metric] == results['optw'][metric] / results['baseline'][metric]
    for metric in ('enqueue_to_review', 'local_receipt_to_review', 'first_enqueue_to_review'):
        for percentile in ('p50', 'p95'):
            old, new = (results[m][metric][percentile + '_ms'] for m in ('baseline', 'optw'))
            assert ratios[metric + '_' + percentile] == (new / old if old else None)


@pytest.mark.parametrize('mode', ['baseline', 'optw'])
def test_benchmark_preserves_callers_gil_interval_on_error(monkeypatch, mode):
    original = sys.getswitchinterval()
    try:
        sys.setswitchinterval(.003)
        def fail(*_):
            assert sys.getswitchinterval() == pytest.approx(.003 if mode == 'baseline' else .001)
            raise ValueError('measurement interrupted')
        monkeypatch.setattr(benchmark_latency, 'measure', fail)
        with pytest.raises(ValueError, match='measurement interrupted'):
            benchmark_latency.main(['--mode', mode, '--gil-switch-ms', '1'])
        assert sys.getswitchinterval() == pytest.approx(.003)
    finally:
        sys.setswitchinterval(original)


def test_due_shadow_served_between_slow_ws_reviews(monkeypatch):
    clock = [10.]
    log = []
    store = SimpleNamespace(meta=lambda *a: None)
    engine = SimpleNamespace(phase3_mode=3, tick=lambda: log.append('tick'),
                             step_maker=lambda: False, step_watch=lambda: False,
                             reconcile_if_refresh_pending=lambda: None)
    coord = cli.Phase3Coordinator(engine, store, {}, ())
    coord.ws = object()
    coord.urgent = coord.refresh = lambda: False
    def dispatch():
        log.append('ws')
        clock[0] += .110
        return True
    coord.dispatch = dispatch
    coord.hub.wait_next = lambda *_: (0, set())
    monkeypatch.setattr(cli, 'time', SimpleNamespace(time=lambda: 1., monotonic=lambda: clock[0]))
    def consume(*args, budget_seconds):
        assert budget_seconds == .001
        log.append('shadow')
    monkeypatch.setattr(cli, 'consume_triggers', consume)
    coord.run(None, False, lambda: log.count('ws') == 10)
    assert log.count('ws') == log.count('tick') == 10
    assert log.count('shadow') >= 9
    assert ['tick', 'shadow', 'ws'] == log[2:5]


def test_env_file_applies_only_explicit_optw_switches(monkeypatch, tmp_path):
    from tools.crossex_exec import security
    env_file = tmp_path / 'options.env'
    env_file.write_text('CROSSEX_OPTW_LOCK_METRICS=0\nCROSSEX_OPTW_REFRESH_FAST=0\nOTHER_SETTING=file\n')
    env_file.chmod(0o600)
    if os.name == 'nt':
        monkeypatch.setattr(security.stat, 'S_IMODE', lambda _: 0o600)
    monkeypatch.setenv('CROSSEX_OPTW_LOCK_METRICS', '1')
    monkeypatch.setenv('CROSSEX_OPTW_REFRESH_FAST', '1')
    monkeypatch.setenv('CROSSEX_OPTW_COLD_PREFETCH', '0')
    monkeypatch.setenv('OTHER_SETTING', 'original')
    def check(config, args):
        with Store(':memory:') as store:
            assert not hasattr(store.lock, 'samples')
            coord = cli.Phase3Coordinator(SimpleNamespace(), store, {}, ())
            assert not coord._refresh_fast
        assert os.environ['CROSSEX_OPTW_COLD_PREFETCH'] == '0'
        assert os.environ['OTHER_SETTING'] == 'original'
        return 0
    monkeypatch.setattr(cli, 'run_maintenance', check)
    assert cli.main(['rebaseline', '--env-file', str(env_file), '--confirm']) == 0

@pytest.mark.parametrize('mode, stopping', [(2, False), (3, True)])
def test_runtime_change_cancels_queued_prefetch_and_stop_is_bounded(mode, stopping):
    with Store(':memory:') as store:
        release = threading.Event()
        both_running = threading.Barrier(3)
        def read(legs, **context):
            both_running.wait(2)
            release.wait(2)
        engine = SimpleNamespace(phase3_mode=3, cold_shadow_prefetch_spec=lambda row: (row['id'], [row['id']]),
                                 prefetch_cold_instruments=read)
        coord = cli.Phase3Coordinator(engine, store, {}, ())
        prefetch = coord._cold_prefetch
        try:
            for key in ('a', 'b', 'queued'):
                assert prefetch.defer({'id': key}, cli.time.monotonic)
            both_running.wait(2)
            queued = prefetch.jobs['queued'][1]
            generation = prefetch.generation
            prefetch.set_runtime(mode, stopping)
            assert queued.cancelled() and prefetch.generation > generation
            assert not prefetch.defer({'id':'later'}, cli.time.monotonic)
            started = cli.time.perf_counter()
            assert not coord.stop(worker_timeout=.025)
            assert cli.time.perf_counter() - started < .5
        finally:
            release.set()
            coord.stop()

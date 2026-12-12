"""Offline steady-state WS latency through Phase3Coordinator.run. Run with python -m tools.crossex_exec.tests.benchmarks.benchmark_latency."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
import io
import inspect
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

if __name__ == '__main__' and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
    __package__ = 'tools.crossex_exec.tests.benchmarks'

# multiprocessing re-executes this module as __mp_main__. Only the parent
# runs the benchmark or needs its market, account and websocket fixtures.
if __name__ != '__mp_main__':
    from tools.fill_sim.core import Market, Spec
    from tools.crossex_exec import __main__ as coordinator
    from .benchmark_steady import OfflineAccounts
    from tools.crossex_exec.engine import Engine
    from tools.crossex_exec.policy import Instrument
    from tools.crossex_exec.prewarm import Prewarmer
    from tools.crossex_exec.storage import Store, _MeasuredRLock
    from tools.crossex_exec.ws_books import WsBooks, _book


FLAGS = ('REFRESH_FAST', 'COLD_PREFETCH', 'BASELINE_KEYED', 'BASELINE_LOCK_TRIM',
         'WS_SNAPSHOT_REUSE', 'WS_REAP_FLAG', 'MAKER_MEMO', 'DIRECT_SIZE_PLAN', 'LOCK_METRICS',
         'REVIEW_READ_CACHE')
REVIEW_LATENCIES = ('enqueue_to_review', 'local_receipt_to_review', 'first_enqueue_to_review')
LATENCIES = (*REVIEW_LATENCIES, 'rx_to_enqueue')


def instruments(base):
    raw = base + 'USDT'
    return [Instrument(Market(ex, 'future', raw), Spec(base, 'USDT', '1', '.001', '.001', '1'),
                       raw if ex == 'bitget' else 'BINANCE_FUTURE_' + base + '_USDT',
                       '.01', category='crypto') for ex in ('binance', 'bitget')]


class MarketFixture:
    clock = staticmethod(time.time)

    def __init__(self, legs, rest_ms):
        self.mapping = {i.market.key: i for i in legs}
        self.rest_seconds = rest_ms / 1000
        self.lock = threading.Lock()
        self.fresh_until = {}
        self.rest_calls = 0

    def cached_turnovers(self, legs):
        return ['50000000'] * len(legs)

    def phase3_funding(self, legs, now, *, cache_only, timeout=None):
        for leg in legs:
            with self.lock:
                if now < self.fresh_until.get(leg.market.key, 0):
                    continue
                if cache_only:
                    raise ValueError('funding_unavailable')
                self.rest_calls += 1
            if timeout is not None and self.rest_seconds > timeout:
                time.sleep(timeout)
                raise TimeoutError('fixture_deadline')
            time.sleep(self.rest_seconds)
            with self.lock:
                self.fresh_until[leg.market.key] = time.time() + 60.
        return self.funding(legs, time.time())

    def funding(self, legs, now):
        return [dict(rate='.004' if i.base == 'COLD' or (
                    int(i.base[4:]) % 2 and i.market.exchange == 'bitget') else '0',
                    interval=28800, next=now+16000, captured_at=now, history_ok=True,
                    max_abs_24h='.004') for i in legs]

    def open_interest_payloads(self, legs, **kwargs):
        stamp = int(time.time() * 1000)
        return [([dict(symbol=i.market.raw_symbol, openInterest='100000', time=stamp),
                  dict(symbol=i.market.raw_symbol, markPrice='100', time=stamp)]
                 if i.market.exchange == 'binance' else
                 [dict(code='00000', data=dict(ts=stamp, openInterestList=[
                     dict(symbol=i.market.raw_symbol, size='100000')]))]) for i in legs]


def publish_books(ws, done, arrival_seconds, start_gate):
    """Replace sockets with acknowledged feeds, then parse/publish at the native book boundary."""
    states = []
    for shard, slot in ws._index.values():
        if shard.active is None:
            shard.active = SimpleNamespace(shard=shard, epoch=shard.epoch, states={})
        state = slot.new_state()
        state.ack = True
        raw = slot.inst.market.raw_symbol
        shard.active.states[raw] = state
        states.append((shard.active, raw, state))
    # Adjacent legs arrive together, in bursts of eight opportunities.
    states.sort(key=lambda entry: (entry[1], entry[0].shard.exchange))
    book_options = {}
    if 'snapshot_reuse' in inspect.signature(_book).parameters:
        reuse = getattr(ws, '_snapshot_reuse', False)
        if reuse is None:  # Native feeds resolve this lazily on the first frame.
            reuse = os.environ.get('CROSSEX_OPTW_WS_SNAPSHOT_REUSE', '0') == '1'
        book_options['snapshot_reuse'] = reuse
    seq = 0
    start_gate.wait()
    while not done.is_set():
        seq += 1
        for index, (feed, raw, state) in enumerate(states):
            ex = feed.shard.exchange
            qty = str(100 + seq % 2)
            if ex == 'binance':
                row = dict(u=seq, b=[['99.99', qty]], a=[['100', qty]])
            else:
                row = dict(bids=[['100.02', qty]], asks=[['100.03', qty]])
            at = time.time()
            view = _book(ex, state, row, {}, at, feed.epoch, int(at * 1000), **book_options)
            if view is not None:
                ws._publish(feed, raw, state, view)
            if index % 16 == 15 and done.wait(arrival_seconds):
                return


def seed(store, bases, sample_keys):
    now = time.time()
    # Ready, flat 3h histories for WS reviews; independent multi-key writer corpus.
    with store.transaction():
        store.db.executemany('INSERT INTO baseline_samples VALUES (?,?,?,?)', (
            (base+'|binance|bitget', int(now//30)-n, now-30*n, '0')
            for group, samples in ((bases, 361), (sample_keys, 8))
            for base in group for n in range(1, samples+1)))


def sample(engine, bases, mids, done, start_gate, writer_interval):
    start_gate.wait()
    rounds = 0
    while not done.is_set():
        started = time.time()
        with engine.baseline.inflight_round(started):
            engine._record_baseline(mids, bases, started, started + 20.)
        rounds += 1
        done.wait(writer_interval)
    return rounds


def rss_mib(pid):
    """Linux anonymous RSS (VmRSS fallback), or Windows working set if available."""
    if pid is None:
        return None
    if sys.platform.startswith('linux'):
        try:
            fields = dict(line.split(':', 1) for line in
                          Path(f'/proc/{pid}/status').read_text().splitlines() if ':' in line)
            return int((fields.get('RssAnon') or fields['VmRSS']).split()[0]) / 1024
        except (OSError, KeyError, ValueError):
            return None
    if os.name == 'nt':
        try:
            import psutil
        except ImportError:
            return None
        try:
            return psutil.Process(pid).memory_info().rss / 1024**2
        except psutil.Error:
            return None
    return None


def measure(mode, args, path):
    enabled = mode == 'optw'
    subprocess = int(enabled and args.baseline_subprocess)
    switches = {'CROSSEX_OPTW_'+key: str(int(enabled)) for key in FLAGS}
    switches.update(CROSSEX_OPTW_BASELINE_SUBPROCESS=str(subprocess),
                    CROSSEX_OPTW_WS_BURST_MAX='4' if enabled else '1',
                    CROSSEX_OPTW_WS_BURST_MS='4' if enabled else '0')
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, switches))
        store = stack.enter_context(Store(path))
        if not enabled:
            # Benchmark-only observer: comparable bounded lock samples with the flag off.
            store.lock = _MeasuredRLock(store.lock)
        store.db.execute('PRAGMA synchronous=FULL')
        bases = ['COIN'+str(n) for n in range(96)]
        writer_keys = ['LOAD'+str(n) for n in range(args.keys)]
        seed(store, [*bases, 'COLD'], writer_keys)
        all_bases = [*bases, 'COLD', *writer_keys]
        mids = {ex: dict.fromkeys(all_bases, '100') for ex in ('binance', 'bitget')}
        hot_keys = {base + '|binance|bitget' for base in [*bases, 'COLD']}
        def check_hot_states():
            states = store.baseline_states(hot_keys)
            if not all(states.get(key, {}).get('ready') for key in hot_keys):
                raise RuntimeError('incomplete hot baseline')
        store.db.execute("""CREATE TRIGGER preserve_hot BEFORE DELETE ON baseline_state
                            WHEN OLD.key LIKE 'COIN%|binance|bitget' OR OLD.key='COLD|binance|bitget'
                            BEGIN SELECT RAISE(ABORT, 'hot baseline pruned'); END""")
        hot = [i for base in bases for i in instruments(base)]
        cold = instruments('COLD')
        market = MarketFixture(hot+cold, args.rest_ms)
        store.set_meta('mapping', dict(at=time.time(), instruments={k:i.dump() for k,i in market.mapping.items()}))
        at = time.time()
        store.write_public('market_tickers', {i.market.key: dict(
            mid='100', volume='50000000', at=at, received_at=at) for i in hot})
        accounts = OfflineAccounts()
        accounts.fees(hot+cold)
        config = dict(CROSSEX_PHASE3_MODE='3', CROSSEX_RISK_SCOPE='dedicated_account')
        engine = Engine(store, market, accounts, config=config, clock=time.time, stop_file=path.with_suffix('.stop'))
        stack.callback(engine.close)
        engine.baseline.record(mids, all_bases)
        check_hot_states()
        # Keep the full run for percentile comparisons. Production uses the last 256.
        for name in LATENCIES:
            engine.ws_latency[name] = []
        def fail_cycle(reason):
            raise RuntimeError(reason)
        engine.alert = fail_cycle
        snapshot = accounts.snapshot()
        engine.limits.initialize(snapshot)
        engine.account_cache.publish(snapshot)
        engine.risk = 'RUN'
        engine.last_reconcile = time.time()
        risk_tick = engine.tick
        def tick():
            if time.time() - engine.account_cache.at >= 5:
                engine.account_cache.publish(snapshot)
                engine.last_reconcile = time.time()
            risk_tick()
        engine.tick = tick
        coord = coordinator.Phase3Coordinator(engine, store, config, ())
        stack.callback(coord.stop)
        with patch.object(WsBooks, 'start'), patch.object(Prewarmer, 'start'):
            coord.refresh()
        if set(coord.markets) != {i.market.key for i in hot}:
            raise RuntimeError(f'Expected 192 hot slots, planner selected {len(coord.markets)}')
        coord.warmer.funding = market.funding
        coord.warmer.interests = lambda legs, now: market.open_interest_payloads(legs)
        serial = 0
        def poll():
            nonlocal serial
            serial += 1
            return [dict(id=f'cold-{serial}', symbol='COLD', opened_at=time.time(), strategy_version='shadow-v2',
                         variant='conv-half', spread_tier='0.5–1%', liquidity='gt50k', fake_flag=False,
                         buy_market_key=cold[0].dump()['market'], sell_market_key=cold[1].dump()['market'])]
        poller = coordinator.ShadowPoller(SimpleNamespace(poll=poll), coord.hub, interval_fn=lambda: .35)
        done = threading.Event()
        workers = stack.enter_context(ThreadPoolExecutor(2))
        stack.callback(poller.stop)
        stack.callback(done.set)
        stamps = []
        def begin():
            store.lock._samples.clear()
            stamps.extend((time.monotonic(), time.process_time()))
        start_gate = threading.Barrier(3, action=begin, timeout=10)
        books = workers.submit(publish_books, coord.ws, done, args.arrival_ms / 1000, start_gate)
        writer = workers.submit(sample, engine, all_bases, mids, done, start_gate, args.writer_interval)
        start_gate.wait()
        start, cpu = stamps
        poller.thread.start()
        with redirect_stdout(io.StringIO()):
            coord.run(poller, False, lambda: time.monotonic()-start >= args.duration or books.done() or writer.done())
        done.set()
        books.result()
        rounds = writer.result()
        elapsed, parent_cpu_seconds = time.monotonic()-start, time.process_time()-cpu
        lock_metrics = store.lock_metrics()
        check_hot_states()
        metrics = coord.metrics()
        worker = metrics.get('baseline_worker', {})
        if subprocess and (worker.get('rounds_ok') != rounds or worker.get('rounds_fallback')):
            raise RuntimeError('incomplete subprocess writer workload')
        child_cpu_seconds = worker['cpu_seconds'] if subprocess else 0.
        total_cpu_seconds = parent_cpu_seconds + child_cpu_seconds
        diag = metrics['ws_diag']
        if not {'review_rejected', 'funding_diff'} <= diag['review_by_reason'].keys():
            raise RuntimeError(f"Incomplete review workload: {diag}, {dict(engine.ws_counts)}")
        return dict(mode=mode, slots=len(coord.markets), baseline_keys=args.keys, baseline_rounds=rounds,
                    baseline_subprocess=subprocess, parent_rss_mib=rss_mib(os.getpid()),
                    child_rss_mib=rss_mib(worker.get('pid')),
                    gil_switch_ms=sys.getswitchinterval() * 1000, writer_interval=args.writer_interval,
                    elapsed_seconds=elapsed, cpu_seconds=total_cpu_seconds, rest_ms=args.rest_ms,
                    parent_cpu_seconds=parent_cpu_seconds, child_cpu_seconds=child_cpu_seconds,
                    total_cpu_seconds=total_cpu_seconds,
                    arrival_ms=args.arrival_ms, hot_states_verified=len(hot_keys),
                    cold_rest_calls=market.rest_calls, processed_candidates=engine.ws_counts['received'],
                    stale_dropped=diag['counts'].get('stale_dropped', 0), review_by_reason=diag['review_by_reason'],
                    store_lock=lock_metrics, loop_timing=metrics['loop_timing'],
                    **{name: metrics[name] for name in LATENCIES})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('baseline', 'optw', 'compare'), default='compare')
    parser.add_argument('--baseline-subprocess', choices=(0, 1), type=int, default=1,
                        help='use the spawned baseline writer in the optw group')
    parser.add_argument('--duration', type=float, default=10)
    parser.add_argument('--keys', type=int, default=2048)
    parser.add_argument('--gil-switch-ms', type=float, default=0)
    parser.add_argument('--rest-ms', type=float, default=120)
    parser.add_argument('--writer-interval', type=float, default=.25, help='seconds between baseline writes')
    parser.add_argument('--arrival-ms', type=float, default=200, help='milliseconds between bursts of eight pairs')
    args = parser.parse_args(argv)
    if args.gil_switch_ms and not .5 <= args.gil_switch_ms <= 5:
        parser.error('gil-switch-ms must be 0 or 0.5 through 5')
    if not 0 < args.writer_interval < math.inf:
        parser.error('writer-interval must be finite and positive')
    if not (0 < args.arrival_ms < math.inf and 0 < args.duration < math.inf and args.keys > 0 and 0 <= args.rest_ms < math.inf):
        parser.error('arrival-ms, duration and keys must be positive, REST latency must be finite and nonnegative')
    original = sys.getswitchinterval()
    with ExitStack() as stack:
        # Both processes use the native epoch clock. Use a high-resolution
        # monotonic clock for elapsed intervals on older Windows Python.
        stack.enter_context(patch.object(time, 'monotonic', time.perf_counter))
        results = {}
        for mode in (('baseline', 'optw') if args.mode == 'compare' else (args.mode,)):
            with tempfile.NamedTemporaryFile(prefix='crossex-latency-', suffix='.db', delete=False) as f:
                path = Path(f.name)
            stack.callback(path.unlink, missing_ok=True)
            with ExitStack() as group:
                if mode == 'optw' and args.gil_switch_ms:
                    group.callback(sys.setswitchinterval, original)
                    coordinator._apply_gil_switch_interval(args.gil_switch_ms)
                results[mode] = measure(mode, args, path)
        if args.mode == 'compare':
            old, new = results['baseline'], results['optw']
            def ratio(a, b):
                return a/b if b else None
            results['optw_over_baseline'] = {
                **{name+'_'+p: ratio(new[name][p+'_ms'], old[name][p+'_ms'])
                   for name in REVIEW_LATENCIES for p in ('p50', 'p95')},
                **{name: ratio(new[name], old[name]) for name in
                   ('parent_cpu_seconds', 'total_cpu_seconds', 'cpu_seconds')}}
        print(json.dumps(results if args.mode == 'compare' else results[args.mode], allow_nan=False, indent=2))


if __name__ == '__main__':
    main()

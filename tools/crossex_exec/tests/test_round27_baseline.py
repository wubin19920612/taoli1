"""Bounded baseline work must not own the account/admission lock for a round."""
from concurrent.futures import ThreadPoolExecutor
from decimal import localcontext
from itertools import combinations
from pathlib import Path
import random
from statistics import median
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.crossex_exec import baseline as module
from tools.crossex_exec.baseline import Baseline, BATCH_URLS, pair_key
from tools.crossex_exec.baseline_cache import Window, WindowCache
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.storage import Store, BaselineReader
from tools.fill_sim.core import dec
from round27_fixtures import LegacyBaseline
from test_exec import setUpModule, tearDownModule


NOW = 1794556800.0


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'exec.db'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.old = Store(Path(self.tmp.name)/'old.db')
        self.addCleanup(self.old.close)
        self.now = NOW
        self.baseline = Baseline(self.store, lambda: self.now)
        self.legacy = LegacyBaseline(self.old, lambda: self.now)

    def seed(self, bases, count=721):
        rng = random.Random(27)
        for base in bases:
            for a, b in combinations(sorted(BATCH_URLS), 2):
                key = pair_key(base, a, b)
                rows = [(key, int((NOW-n*30)//30), NOW-n*30,
                         str(rng.randrange(-100000, 100000)/1000)) for n in range(count)]
                for store in (self.store, self.old):
                    store.add_baseline_samples(rows, NOW)

    def compare(self, bases):
        for base in bases:
            for a, b in combinations(sorted(BATCH_URLS), 2):
                for buy, sell in ((a, b), (b, a)):
                    self.assertEqual(self.baseline.status(base, buy, sell),
                                     self.legacy.status(base, buy, sell), (base, buy, sell, self.now))

    def engine(self, bases):
        mids = {ex: {base: str(100+n/100) for base in bases}
                for n, ex in enumerate(BATCH_URLS)}
        market = SimpleNamespace(sample_quotes=lambda minimum: (mids, bases))
        engine = Engine(self.store, market, SimpleNamespace(cross=None, bitget=None),
                        config={'CROSSEX_RISK_SCOPE': 'dedicated_account'},
                        clock=lambda: self.now, stop_file=Path(self.tmp.name)/'STOP')
        snapshot = dict(positions={}, margins=['4', '4'], upnl='0',
                        equity_by_venue={'crossex': '1000', 'bitget': '30000'},
                        notionals={}, liabilities=[])
        engine.read_account_snapshot = lambda: snapshot
        engine.limits.initialize(snapshot)
        self.addCleanup(engine.close)
        return engine

    def test_scaled_round_allows_account_refresh_and_store_reads_during_statistics(self):
        bases = tuple('COIN'+str(n) for n in range(8))  # 120 pairs x 721
        self.seed(bases)
        engine = self.engine(bases)
        entered, release = threading.Event(), threading.Event()
        original = module.median

        def slow(values):
            if threading.current_thread().name.startswith('baseline') and not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError('statistics_not_released')
            return original(values)

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='baseline') as background, \
             ThreadPoolExecutor(max_workers=2) as foreground, patch.object(module, 'median', slow):
            work = background.submit(engine.refresh_baselines)
            try:
                self.assertTrue(entered.wait(3))
                account = foreground.submit(engine.refresh_accounts)
                read = foreground.submit(self.store.meta, 'state')
                account.result(timeout=.75)
                read.result(timeout=.75)
                self.assertEqual(engine.account_cache.read()['captured_at'], NOW)
                self.assertFalse(work.done())
            finally:
                release.set()
                work.result(timeout=10)

    def test_decimal_direction_even_odd_and_window_edges_match_frozen_implementation(self):
        bases = ('BTC', 'ETH')
        self.seed(bases)
        for seconds in (0, .01, 30, 90, 90.01, 599, 600, 21600, 21600.01, -30):
            self.now = NOW+seconds
            self.compare(bases)

    def test_duplicate_bucket_backfill_edit_delete_and_other_connection_match_db(self):
        bases = ('BTC',)
        self.seed(bases, 400)
        self.compare(bases)
        key = pair_key('BTC', 'binance', 'bitget')
        # The first row in a bucket wins; future rows and a backfill are valid DB data.
        for at, value in ((NOW+1, '999'), (NOW+90, '79.99999999999999999999999999'),
                          (NOW-15000, '-80.00000000000000000000000001')):
            for store in (self.store, self.old):
                store.add_baseline_samples([(key, int(at//30), at, value)], NOW)
            self.compare(bases)
        for sql, params in (
            ('UPDATE baseline_samples SET bps=? WHERE pair_key=? AND bucket=?', ('40', key, int(NOW//30))),
            ('DELETE FROM baseline_samples WHERE pair_key=? AND bucket=?', (key, int((NOW-60)//30))),
        ):
            # A second connection and direct SQL must invalidate a warm cache too.
            with Store(self.path) as writer:
                writer.db.execute(sql, params)
            self.old.db.execute(sql, params)
            self.compare(bases)
        self.now += 90
        self.compare(bases)
        self.baseline = Baseline(self.store, lambda: self.now)
        self.compare(bases)

    def test_record_quotes_removal_empty_round_and_latches_match(self):
        self.seed(('BTC', 'ETH'), 361)
        for seconds, mids, bases in (
            (0, {'binance': {'BTC': '100'}, 'bitget': {'BTC': '100.8'}}, ('BTC', 'ETH')),
            (30, {'binance': {'BTC': '100'}, 'bitget': {'BTC': '100.4'}}, ('BTC',)),
            (600, {}, ('BTC',)),
        ):
            self.now = NOW+seconds
            for baseline in (self.baseline, self.legacy):
                baseline.record(mids, bases)
            for key in ('baseline_status', 'baseline_quotes'):
                self.assertEqual(self.store.meta(key), self.old.meta(key))

    def test_close_during_calculation_returns_promptly_and_prevents_late_publication(self):
        self.seed(('BTC',), 361)
        engine = self.engine(('BTC',))
        entered, release = threading.Event(), threading.Event()
        original = module.median

        def slow(values):
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError('statistics_not_released')
            return original(values)

        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(module, 'median', slow):
            work = pool.submit(engine.refresh_baselines)
            try:
                self.assertTrue(entered.wait(3))
                pool.submit(engine.close).result(timeout=.75)
                changes = self.store.db.total_changes
            finally:
                release.set()
                work.result(timeout=10)
            self.assertEqual(self.store.db.total_changes, changes)

    def test_sampling_delay_still_revokes_quotes(self):
        engine = self.engine(('BTC',))
        engine.refresh_baselines()
        sample = engine.market.sample_quotes

        def delayed(minimum):
            self.now += 21
            return sample(minimum)

        engine.market.sample_quotes = delayed
        engine.refresh_baselines()
        self.assertEqual(self.baseline.latest('BTC')['mids'], {})

    def test_warm_window_reads_only_new_buckets_and_unchanged_round_skips_statistics(self):
        self.seed(('BTC',))
        self.baseline.status('BTC', 'binance', 'bitget')
        self.legacy.status('BTC', 'binance', 'bitget')
        observed = []
        original = self.store.baseline_samples

        def read(*args):
            rows = original(*args)
            observed.append(len(rows))
            return rows

        key = pair_key('BTC', 'binance', 'bitget')
        self.now += 30
        for store in (self.store, self.old):
            store.add_baseline_samples([(key, int(self.now//30), self.now, '0.000000000000000000000000001')], self.now)
        with patch.object(self.store, 'baseline_samples', side_effect=read):
            self.assertEqual(self.baseline.status('BTC', 'binance', 'bitget'),
                             self.legacy.status('BTC', 'binance', 'bitget'))
        self.assertLessEqual(max(observed), 2)
        with patch.object(module, 'median', side_effect=AssertionError('unchanged_window_recalculated')):
            self.baseline.status('BTC', 'binance', 'bitget')

    def test_cache_eviction_stays_within_budget_and_recovers_from_database(self):
        self.baseline._cache = WindowCache(32*1024)
        self.seed(('BTC', 'ETH'))
        self.compare(('BTC', 'ETH'))
        self.assertLessEqual(self.baseline._cache.bytes, 32*1024)
        self.assertLess(len(self.baseline._cache.entries), 30)
        self.compare(('BTC', 'ETH'))

    def test_on_demand_eviction_preserves_lru_and_both_limits(self):
        rows = [(NOW, '1')]
        for budget, limit in ((3*4200, 8), (100000, 3)):
            with self.subTest(budget=budget, limit=limit), patch('tools.crossex_exec.baseline_cache.CACHE_ENTRIES', limit):
                cache = WindowCache(budget)
                for key in ('A', 'B', 'C', 'D'):
                    cache.put(key, NOW, NOW, (1,), rows, {})
                self.assertFalse(cache.admit_new)
                self.assertEqual(list(cache.entries), ['A', 'B', 'C'])
                cache.get('A')
                cache.put('Z', NOW, NOW, (1,), [(NOW, '1'*5000)], {}, evict=True)
                self.assertEqual(list(cache.entries), ['Z'] if limit == 8 else ['C', 'A', 'Z'])
                self.assertLessEqual(cache.bytes, budget)
                self.assertLessEqual(len(cache.entries), limit)
                self.assertEqual(cache.bytes, sum(entry.charge for entry in cache.entries.values()))
                cache.put('D', NOW, NOW, (1,), rows, {})
                self.assertIsNone(cache.get('D'))

    def test_reversed_cache_matches_cold_after_sample_or_context_change(self):
        key = pair_key('BTC', 'binance', 'bitget')
        args = ('BTC', 'bitget', 'binance')
        self.seed(('BTC',), 720)
        with localcontext() as context:
            for precision, append in ((28, False), (28, True), (12, False)):
                context.prec = precision
                if append:
                    self.now += 30
                    for store in (self.store, self.old):
                        store.add_baseline_samples([(key, int(self.now//30), self.now, '3.14159')], self.now)
                self.baseline.status('BTC', 'binance', 'bitget')
                self.assertIsNone(self.baseline._cache.get(key).reversed_stats)
                expected = self.legacy.status(*args)
                with patch.object(module, 'median', wraps=median) as calculate:
                    self.assertEqual(self.baseline.status(*args), expected)
                    self.assertEqual(calculate.call_count, 2)
                self.baseline._cache.get(key).reversed_stats['mad_bps'] = 'mutated'
                with patch.object(Window, 'rows', side_effect=AssertionError('decoded')), \
                     patch.object(module, 'median', side_effect=AssertionError('recalculated')):
                    self.assertEqual(self.baseline.status(*args), expected)

    def test_late_reversed_result_cannot_attach_to_another_window_of_same_revision(self):
        args = ('BTC', 'bitget', 'binance')
        self.seed(('BTC',), 3)
        publish = self.baseline._cache.put_reversed

        def delayed(*args, **kwargs):
            self.baseline.status('BTC', 'binance', 'bitget', NOW)
            publish(*args, **kwargs)

        with patch.object(self.baseline._cache, 'put_reversed', side_effect=delayed):
            self.assertEqual(self.baseline.status(*args, NOW-30), self.legacy.status(*args, NOW-30))
        self.assertEqual(self.baseline.status(*args), self.legacy.status(*args))

    def test_require_skips_only_unchanged_writes(self):
        args = ('BTC', 'bitget', 'binance')
        key = pair_key(*args)
        rows = [(key, int(NOW//30)-n, NOW-30*n, '7.00') for n in range(361)]
        self.store.add_baseline_samples(rows, NOW)
        with patch.object(self.store, 'transaction', wraps=self.store.transaction) as transaction, \
             patch.object(self.store, 'save_baseline_state', wraps=self.store.save_baseline_state) as save:
            def check(offset, writes, **options):
                self.now = NOW+offset
                transaction.reset_mock()
                save.reset_mock()
                state = self.baseline.require(*args, **options)
                self.assertEqual((transaction.call_count, save.call_count), (writes, writes))
                self.assertEqual(state['at'], self.now)
                return state

            first = check(0, 1, persist_unchanged=False)
            self.assertEqual(check(1, 0, persist_unchanged=False), dict(first, at=NOW+1))
            self.assertEqual(self.store.baseline_state(key)['at'], NOW)
            check(2, 1)
            self.store.add_baseline_samples([(key, int((NOW+570)//30), NOW+570, '11')], NOW+570)
            changed = check(570, 1, persist_unchanged=False)
            self.assertEqual((changed['count'], changed['latest_at'], changed['checked_at']), (362, NOW+570, NOW))
            check(599, 0, persist_unchanged=False)
            self.assertEqual(check(600, 1, persist_unchanged=False)['checked_at'], NOW+600)
            self.assertEqual(self.store.baseline_state(key)['checked_at'], NOW+600)

    def test_rolled_back_observation_cannot_poison_reused_database_revision(self):
        key = pair_key('BTC', 'binance', 'bitget')
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.store.transaction():
                self.store.add_baseline_samples([(key, int(NOW//30), NOW, '79')], NOW)
                self.assertEqual(self.baseline.status('BTC', 'binance', 'bitget')['baseline_bps'], '79')
                raise RuntimeError('rollback')
        for store in (self.store, self.old):
            store.add_baseline_samples([(key, int(NOW//30), NOW, '0')], NOW)
        self.compare(('BTC',))

    def test_sample_changed_during_statistics_retries_without_publishing_stale_result(self):
        self.seed(('BTC',), 361)
        key = pair_key('BTC', 'binance', 'bitget')
        original = module.median
        changed = []

        def mutate(values):
            if not changed:
                changed.append(True)
                for store in (self.store, self.old):
                    store.db.execute('UPDATE baseline_samples SET bps=? WHERE pair_key=?', ('80', key))
            return original(values)

        with patch.object(module, 'median', mutate):
            self.assertEqual(self.baseline.status('BTC', 'binance', 'bitget'),
                             self.legacy.status('BTC', 'binance', 'bitget'))
        self.assertTrue(self.store.baseline_state(key)['blocked'])

    def test_previous_quotes_remain_readable_during_statistics(self):
        engine = self.engine(('BTC',))
        engine.refresh_baselines()
        previous = self.baseline.latest('BTC')
        self.assertTrue(previous['mids'])
        self.now += 30
        entered, release = threading.Event(), threading.Event()

        def slow(values):
            entered.set()
            if not release.wait(5):
                raise AssertionError('statistics_not_released')
            return median(values)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(module, 'median', slow):
            work = pool.submit(engine.refresh_baselines)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.baseline.latest('BTC'), previous)
            finally:
                release.set()
            work.result(5)
        self.assertEqual(self.baseline.latest('BTC')['at'], self.now)

    def test_fake_database_revokes_initially_invalid_quotes_and_base_exceptions(self):
        from test_invariants import FakeDatabase
        baseline = Baseline(FakeDatabase(), lambda: self.now)
        mids = {'binance': {'BTC': '100'}, 'bitget': {'BTC': '101'}}
        baseline.record(mids, ('BTC',))
        self.assertTrue(baseline.latest('BTC')['mids'])
        self.now += 30
        observed = []

        def observe(values):
            observed.append(baseline.latest('BTC')['mids'])
            return median(values)

        with patch.object(module, 'median', observe):
            baseline.record(mids, ('BTC',), quotes_valid=lambda: False)
        self.assertTrue(observed)
        self.assertTrue(all(row == {} for row in observed))
        baseline.record(mids, ('BTC',))
        with patch.object(module, 'median', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                baseline.record(mids, ('BTC',))
        self.assertEqual(baseline.latest('BTC')['mids'], {})

    def test_failed_calculation_leaves_reference_set_revoked(self):
        engine = self.engine(('BTC',))
        engine.refresh_baselines()
        self.assertTrue(self.baseline.latest('BTC')['mids'])
        self.now += 30
        with patch.object(module, 'median', side_effect=RuntimeError('statistics_failed')):
            with self.assertRaises(RuntimeError):
                engine.refresh_baselines()
        self.assertEqual(self.baseline.latest('BTC')['mids'], {})

    def test_retention_is_batched_and_closed_callback_stops_before_more_writes(self):
        key = pair_key('BTC', 'binance', 'bitget')
        rows = [(key, int((NOW-90000-n*30)//30), NOW-90000-n*30, '0') for n in range(400)]
        self.store.db.executemany('INSERT INTO baseline_samples VALUES (?,?,?,?)', rows)
        calls = []

        def active():
            calls.append(True)
            return len(calls) == 1

        self.assertFalse(self.store.add_baseline_samples([], NOW, active))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM baseline_samples').fetchone()[0], 272)
        self.store.add_baseline_samples([], NOW)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM baseline_samples').fetchone()[0], 0)

    def test_decimal_context_and_noncanonical_imports_never_reuse_wrong_statistics(self):
        key = pair_key('BTC', 'binance', 'bitget')
        rows = [(key, int((NOW-n*30)//30), NOW-n*30, value) for n, value in enumerate(
            ('1.12345678901234567890123456789', '2.12345678901234567890123456789'))]
        for store in (self.store, self.old):
            store.add_baseline_samples(rows, NOW)
        for precision in (28, 12, 38):
            with localcontext() as context:
                context.prec = precision
                self.compare(('BTC',))
        for store in (self.store, self.old):
            store.db.execute('UPDATE baseline_samples SET bps=? WHERE pair_key=?', ('1\n', key))
        self.compare(('BTC',))
        self.compare(('BTC',))

    def test_empty_combinations_do_not_displace_windows_and_entry_limit_is_independent(self):
        self.seed(('BTC',), 1)
        with patch('tools.crossex_exec.baseline_cache.CACHE_ENTRIES', 3):
            self.compare(('BTC',))
            self.assertEqual(len(self.baseline._cache.entries), 3)
            self.compare(('EMPTY',))
            self.assertEqual(len(self.baseline._cache.entries), 3)

    def test_computation_delay_revokes_quotes_without_retimestamping_samples(self):
        engine = self.engine(('BTC',))
        original = module.median
        delayed = []

        def slow(values):
            if not delayed:
                delayed.append(True)
                self.now += 21
            return original(values)

        with patch.object(module, 'median', slow):
            engine.refresh_baselines()
        self.assertEqual(self.baseline.latest('BTC'), dict(at=NOW, mids={}))
        self.assertEqual(self.store.baseline_state(pair_key('BTC', 'binance', 'bitget'))['latest_at'], NOW)

    def test_round_retry_cannot_overwrite_a_newer_on_demand_window(self):
        self.seed(('BTC',), 361)
        key = pair_key('BTC', 'binance', 'bitget')
        original = self.baseline._calculate
        changed = []
        newer = []

        def calculate(identity, *args, **kwargs):
            result = original(identity, *args, **kwargs)
            if identity == key and not changed:
                changed.append(True)
                self.now += 30
                self.store.add_baseline_samples([(key, int(self.now//30), self.now, '81')], self.now)
                newer.append(Baseline(self.store, lambda: self.now).status('BTC', 'binance', 'bitget'))
            return result

        with patch.object(self.baseline, '_calculate', side_effect=calculate):
            self.baseline.record({}, ('BTC',), at=NOW)
        self.assertEqual(self.store.baseline_state(key), newer[0])

    def test_full_scan_larger_than_budget_keeps_a_useful_warm_working_set(self):
        self.baseline._cache = WindowCache(16*1024)
        self.seed(('BTC',), 100)
        self.baseline.record({}, ('BTC',))
        keys = set(self.baseline._cache.entries)
        self.assertTrue(keys)
        original = BaselineReader.baseline_samples
        with patch.object(BaselineReader, 'baseline_samples', autospec=True, side_effect=original) as read:
            self.baseline.record({}, ('BTC',))
        self.assertEqual(read.call_count, 15)
        full_reads = sum(call.args[2] == NOW-21600 for call in read.call_args_list)
        self.assertLessEqual(full_reads, 15-len(keys))
        self.assertEqual(set(self.baseline._cache.entries), keys)

    def test_close_during_sampling_does_not_touch_the_closed_database(self):
        engine = self.engine(('BTC',))
        sample = engine.market.sample_quotes

        def close(minimum):
            engine.close()
            self.store.close()
            return sample(minimum)

        engine.market.sample_quotes = close
        engine.refresh_baselines()

    def test_slow_readonly_window_does_not_hold_the_account_lock(self):
        self.seed(('BTC',), 361)
        engine = self.engine(('BTC',))
        entered, release = threading.Event(), threading.Event()
        original = BaselineReader.baseline_samples

        def read(reader, *args):
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError('read_not_released')
            return original(reader, *args)

        with ThreadPoolExecutor(max_workers=2) as pool, \
             patch.object(BaselineReader, 'baseline_samples', read):
            work = pool.submit(engine.refresh_baselines)
            try:
                self.assertTrue(entered.wait(3))
                pool.submit(engine.refresh_accounts).result(timeout=.75)
                self.assertEqual(engine.account_cache.read()['captured_at'], NOW)
            finally:
                release.set()
                work.result(timeout=10)

    def test_mad_ties_keep_legacy_decimal_scale_and_rounding(self):
        rng = random.Random(2701)
        key = pair_key('BTC', 'binance', 'bitget')
        values = ('40', '40.00', '-40.0', '-40.000', '0', '0.00000',
                  '79.99999999999999999999999999', '-0.000000000000000000000000001')
        for count in (1, 2, 3, 300, 361, 720, 721):
            rows = [(key, int((NOW-n*30)//30), NOW-n*30, rng.choice(values)) for n in range(count)]
            for store in (self.store, self.old):
                store.db.execute('DELETE FROM baseline_samples')
                store.add_baseline_samples(rows, NOW)
            for precision in (12, 28, 38):
                with localcontext() as context:
                    context.prec = precision
                    for a, b in (('binance', 'bitget'), ('bitget', 'binance')):
                        self.assertEqual(self.baseline.status('BTC', a, b), self.legacy.status('BTC', a, b))

    def test_rounded_even_center_outside_middle_bracket_still_matches(self):
        key = pair_key('BTC', 'binance', 'bitget')
        rows = [(key, int((NOW-n*30)//30), NOW-n*30, value) for n, value in enumerate(
            ('100.001', '100.002', '100.003', '100.004'))]
        for store in (self.store, self.old):
            store.add_baseline_samples(rows, NOW)
        with localcontext() as context:
            context.prec = 2
            self.compare(('BTC',))

    def test_mad_matches_legacy_sort_across_random_scales_and_rounding(self):
        rng = random.Random(2702)
        for _ in range(150):
            values = [dec(str(rng.randrange(-10**28, 10**28))+'E-'+str(rng.randrange(28)))
                      for _ in range(rng.randrange(1, 722))]
            with localcontext() as context:
                context.prec = rng.choice((2, 4, 12, 28, 38))
                context.rounding = rng.choice(('ROUND_FLOOR', 'ROUND_CEILING', 'ROUND_HALF_EVEN'))
                center = median(values)
                expected = median(abs(v-center) for v in values)
                actual = module.median_deviation(values, sorted(values), center)
                self.assertEqual(str(actual), str(expected))

    def test_large_decimal_statistic_text_is_charged_to_the_cache_budget(self):
        self.baseline._cache = WindowCache(64*1024)
        key = pair_key('BTC', 'binance', 'bitget')
        value = '1'*40000
        for store in (self.store, self.old):
            store.add_baseline_samples([(key, int(NOW//30), NOW, value)], NOW)
        self.assertEqual(self.baseline.status('BTC', 'binance', 'bitget'),
                         self.legacy.status('BTC', 'binance', 'bitget'))
        self.assertTrue(self.baseline._cache.get(key) is None, 'over_budget_window_cached')

    def test_columns_incremental_window_preserves_exact_rows_and_reversed_cache_identity(self):
        key = pair_key('BTC', 'binance', 'bitget')
        rows = [(NOW - (60 - i) * 30, f'{(i - 30) / 7:.18f}') for i in range(60)]
        for store in (self.store, self.old):
            store.add_baseline_samples([(key, int(at // 30), at, bps) for at, bps in rows], NOW)
        expected_fwd = self.legacy.status('BTC', 'binance', 'bitget')
        expected_rev = self.legacy.status('BTC', 'bitget', 'binance')
        self.assertEqual(self.baseline.status('BTC', 'binance', 'bitget'), expected_fwd)
        entry = self.baseline._cache.get(key)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.rows(), rows)
        self.assertEqual(self.baseline.status('BTC', 'bitget', 'binance'), expected_rev)
        entry_after = self.baseline._cache.get(key)
        self.assertIsNotNone(entry_after.reversed_stats)
        with patch.object(Window, 'rows', side_effect=AssertionError('decoded')):
            self.assertEqual(self.baseline.status('BTC', 'bitget', 'binance'), expected_rev)
        # Incremental append + reverse directly uses the updated window, never stale entry.rows().
        self.now = NOW + 30
        for store in (self.store, self.old):
            store.add_baseline_samples([(key, int(self.now // 30), self.now, '12.3456789012345678')], self.now)
        self.assertEqual(self.baseline.status('BTC', 'bitget', 'binance'),
                         self.legacy.status('BTC', 'bitget', 'binance'))

    def test_prune_baseline_states_skips_write_txn_when_clean_and_deletes_across_pages(self):
        bases = tuple(f'C{n}' for n in range(40))  # 600 keys > 512 page size
        self.baseline.record({}, bases, at=NOW)
        self.assertEqual(len(self.store.meta('baseline_status')), 600)
        with patch.object(self.store, 'transaction', wraps=self.store.transaction) as txn:
            self.store.prune_baseline_states(bases)
            self.assertEqual(txn.call_count, 0)
        keep = bases[:2]  # 30 keys survive; 570 stale keys span both 512-key pages
        self.store.prune_baseline_states(keep)
        remaining = self.store.meta('baseline_status')
        self.assertEqual(len(remaining), 30)
        self.assertTrue(all(k.split('|')[0] in keep for k in remaining))

    def test_batched_record_states_across_512_boundary_matches_legacy(self):
        bases = tuple(f'B{n}' for n in range(72))  # 1080 keys > 1024 batch size
        self.seed(bases[:3], 25)
        for offset, mids in (
            (0, {'binance': {'B0': '100', 'B1': '200'}, 'bitget': {'B0': '100.5', 'B1': '201'}}),
            (30, {'binance': {'B0': '100.1', 'B1': '199.9'}, 'bitget': {'B0': '100.4', 'B1': '200.5'}}),
        ):
            self.now = NOW + offset
            for impl in (self.baseline, self.legacy):
                impl.record(mids, bases)
            for key in ('baseline_status', 'baseline_quotes'):
                self.assertEqual(self.store.meta(key), self.old.meta(key))

    def test_incremental_indexed_window_matches_legacy_over_820_sliding_rounds(self):
        rng = random.Random(2709)
        key = pair_key('BTC', 'binance', 'bitget')
        pool = ('40', '40.00', '40.000', '-40', '-40.00', '0', '0.000', '12.3456789',
                '-12.345678900', '79.99999999999999999999999999', '-0.000000000000000000000000001')
        # Grow 1 -> 721 and slide 100 more rounds with expirations and scale ties.
        check_steps = {0, 1, 2, 10, 299, 300, 719, 720, 721, 722, 750, 819}
        for step in range(820):
            self.now = NOW + step * 30
            val = rng.choice(pool) if step % 3 == 0 else f'{rng.randrange(-95000, 95000) / 1000:.6f}'
            for store in (self.store, self.old):
                store.add_baseline_samples([(key, int(self.now // 30), self.now, val)], self.now)
            got = self.baseline.status('BTC', 'binance', 'bitget')
            if step in check_steps or step % 40 == 0:
                exp = self.legacy.status('BTC', 'binance', 'bitget')
                for field in ('baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at', 'ready', 'blocked', 'at'):
                    self.assertEqual(got[field], exp[field], f'step={step} field={field}')
                rev_got = self.baseline.status('BTC', 'bitget', 'binance')
                rev_exp = self.legacy.status('BTC', 'bitget', 'binance')
                for field in ('baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at', 'ready', 'blocked', 'at'):
                    self.assertEqual(rev_got[field], rev_exp[field], f'rev step={step} field={field}')
        # Context/rounding changes, bulk jump rebase, and noncanonical '\n' fallback.
        for prec, rounding in ((2, 'ROUND_FLOOR'), (12, 'ROUND_CEILING'), (28, 'ROUND_HALF_EVEN'), (38, 'ROUND_HALF_EVEN')):
            with localcontext() as ctx:
                ctx.prec = prec
                ctx.rounding = rounding
                got = self.baseline.status('BTC', 'binance', 'bitget')
                exp = self.legacy.status('BTC', 'binance', 'bitget')
                for field in ('baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at', 'ready', 'blocked'):
                    self.assertEqual(got[field], exp[field], f'ctx prec={prec} field={field}')
        self.now += 30 * 300  # bulk expiration > count//4 triggers rebase
        for store in (self.store, self.old):
            store.add_baseline_samples([(key, int(self.now // 30), self.now, '5.50')], self.now)
        got = self.baseline.status('BTC', 'binance', 'bitget')
        exp = self.legacy.status('BTC', 'binance', 'bitget')
        for field in ('baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at', 'ready', 'blocked'):
            self.assertEqual(got[field], exp[field])
        self.now += 30
        for store in (self.store, self.old):
            store.add_baseline_samples([(key, int(self.now // 30), self.now, '6.5\n')], self.now)
        got = self.baseline.status('BTC', 'binance', 'bitget')
        exp = self.legacy.status('BTC', 'binance', 'bitget')
        for field in ('baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at', 'ready', 'blocked'):
            self.assertEqual(got[field], exp[field])

    def test_incremental_hot_path_parses_o_log_n_decimals_on_720_window(self):
        from decimal import Decimal as RealDecimal
        import tools.crossex_exec.baseline_cache as bc
        rng = random.Random(2710)
        key = pair_key('BTC', 'binance', 'bitget')
        # Realistic non-symmetric spread series so MAD deviations are strictly unique.
        rows = [(key, int((NOW - (720 - i) * 30) // 30), NOW - (720 - i) * 30,
                 f'{rng.uniform(-30.0, 30.0):.8f}') for i in range(720)]
        for store in (self.store, self.old):
            store.add_baseline_samples(rows, NOW)
        self.assertEqual(self.baseline.status('BTC', 'binance', 'bitget'),
                         self.legacy.status('BTC', 'binance', 'bitget'))
        self.now = NOW + 30
        for store in (self.store, self.old):
            store.add_baseline_samples([(key, int(self.now // 30), self.now, '3.14159265')], self.now)
        calls = 0
        def counting_decimal(v):
            nonlocal calls
            calls += 1
            return RealDecimal(v)
        with patch.object(bc, 'Decimal', side_effect=counting_decimal), \
             patch.object(Window, 'rows', side_effect=AssertionError('decoded')):
            actual = self.baseline.status('BTC', 'binance', 'bitget')
        self.assertEqual(actual, self.legacy.status('BTC', 'binance', 'bitget'))
        self.assertLessEqual(calls, 64, f'expected O(log N) Decimal parses, got {calls}')

    def test_baseline_state_row_fast_numeric_rejects_bool_and_nonfinite(self):
        key = pair_key('BTC', 'binance', 'bitget')
        base = dict(key=key, baseline_bps='1.25', mad_bps='0.50', count=300,
                    first_at=NOW - 10800, latest_at=NOW, ready=True, blocked=False,
                    checked_at=NOW, at=NOW)
        row = self.store._baseline_state_row(base)
        self.assertEqual(row[3], 300.0)
        for bad_field, bad_val in (('count', True), ('at', float('nan')), ('latest_at', float('inf'))):
            with self.subTest(field=bad_field, val=bad_val):
                invalid = dict(base, **{bad_field: bad_val})
                with self.assertRaises(ValueError):
                    self.store._baseline_state_row(invalid)


if __name__ == '__main__':
    unittest.main()

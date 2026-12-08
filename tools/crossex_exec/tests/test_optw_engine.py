"""WP-1/3A engine regressions. All market and account reads are local fixtures."""
import inspect
import json
import os
import threading
import time
import unittest
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import pytest
from tools.crossex_exec import engine as module
from tools.crossex_exec import external
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.public_store import PublicStore
from tools.crossex_exec.prewarm import PublicBudget
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import Candidate
from tools.crossex_exec.watch import WatchCandidate
from tools.fill_sim.network import Limiter, PublicClient
from baseline_fixtures import seed_baseline
from test_engine import FakeAccounts, FakeMarket, oi_payloads, trigger
from test_exec import setUpModule, tearDownModule
from test_funnel_e4_latency import PublicFeed
from test_phase1_wp2 import sim
from test_phase3_direct_drive import feed as feed_ws


@pytest.mark.parametrize('hook_before_init', [True, False])
@pytest.mark.parametrize(('owner', 'name'), [(PublicStore, '_baseline_state_row'), (module.Baseline, '_round_row')])
def test_state_encoder_hook_forces_parent_validation(tmp_path, monkeypatch, hook_before_init, owner, name):
    monkeypatch.setenv('CROSSEX_OPTW_BASELINE_SUBPROCESS', '1')
    monkeypatch.setattr(module.BaselineWorkerClient, '_start', lambda *_: pytest.fail('unexpected spawn'))

    def reject(*args):
        raise ValueError('rejected_state')

    with Store(tmp_path / 'encoder.db') as store:
        if hook_before_init:
            monkeypatch.setattr(owner, name, staticmethod(reject))
        eng = module.Engine(store, FakeMarket(), Mock())
        try:
            if hook_before_init:
                assert eng._baseline_worker is None
            else:
                assert eng._native_baseline_writer()
                monkeypatch.setattr(owner, name, staticmethod(reject))
            assert not eng._native_baseline_writer()
            with pytest.raises(ValueError, match='rejected_state'):
                eng._record_baseline({'binance': {'BTC': '100'}, 'bitget': {'BTC': '102'}},
                                     ('BTC',), time.time(), time.time() + 10)
        finally:
            assert eng.close()


class TimedMarket(FakeMarket):
    def funding(self, instruments, *, timeout=None):
        return super().funding(instruments)


class EngineFixture(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.market = TimedMarket()
        self.accounts = FakeAccounts(Mock(), Mock(), self.market)
        self.engine = module.Engine(self.store, self.market, self.accounts,
                                    config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(self.engine.close)
        self.legs = list(self.market.mapping.values())
        self.key = tuple(self.market.mapping)


class WsDiagnosticsTests(EngineFixture):
    def setUp(self):
        super().setUp()
        eng = self.engine
        eng.phase3_mode = 3
        eng.prewarmer = Mock()
        eng.ws_markets = self.market.mapping
        eng.ws_books = SimpleNamespace(bus=SimpleNamespace(allows=lambda *_: True))
        eng._ws_snapshot = Mock()
        eng.can_open = Mock(return_value=True)
        now = eng.clock()
        self.candidate = Candidate(*self.key, now, now, now, (), SimpleNamespace(epochs=(1, 1), revisions=(1, 1)))

    def test_stop_journal_is_flushed_before_review_reads(self):
        eng, store = self.engine, self.store
        store.db.execute('BEGIN')
        eng.stops.add('manual', 'global')
        store.db.execute('COMMIT')
        self.assertTrue(eng.stops._uncommitted_adds)
        deletes, gates = [], []
        def gate():
            gates.append((store._review_cache_depth, bool(eng.stops)))
            return False
        eng.can_open = gate
        store.db.set_trace_callback(lambda sql: deletes.append(store._review_cache_depth)
                                    if 'DELETE FROM TEMP._STOP_LOCK_JOURNAL' in sql.upper() else None)
        try:
            eng.ingest_ws(self.candidate)
        finally:
            store.db.set_trace_callback(None)
        self.assertEqual(gates, [(1, True)])
        self.assertEqual(deletes, [0])

    def test_stale_refresh_dedup_and_review_rejection_do_not_change_old_denominators(self):
        eng, candidate = self.engine, self.candidate
        now = candidate.received_at
        changes = self.store.db.total_changes
        self.assertEqual(eng.ws_diag_metrics()['review_ms']['count'], 0)
        eng.ingest_ws(candidate, now=now + 1.01)
        with (patch.object(eng, 'limits', SimpleNamespace(program_scope=True)),
              patch.object(eng, '_refresh_pending', return_value=True),
              patch.object(eng, '_certify_refresh_pending_locally', side_effect=[False, True]),
              patch.object(eng, 'clock', return_value=now + 1.01)):
            eng.ingest_ws(candidate, now=now)
            eng.ingest_ws(candidate, now=now)
        self.assertEqual(list(eng.ws_latency['enqueue_to_review']), [])
        with (patch.object(eng.external, 'check_order', side_effect=AdmissionError('book_stale')),
              patch.object(module, 'time', SimpleNamespace(monotonic=Mock(side_effect=[10, 10.125])))):
            eng.ingest_ws(candidate, now=now)
            eng.ingest_ws(candidate, now=now)
        self.assertEqual(dict(eng.ws_counts), dict(received=5, valid=5, book_stale=1))
        self.assertEqual(list(eng.ws_latency['enqueue_to_review']), [0])
        self.assertEqual(list(eng.ws_latency['local_receipt_to_review']), [0])
        sample = dict(count=1, p50_ms=125., p95_ms=125., max_ms=125.)
        self.assertEqual(eng.ws_diag_metrics(), dict(
            counts=dict(stale_dropped=2, dedup_skipped=1, refresh_certify_dropped=1),
            review_ms=sample, first_enqueue_to_review_ms=dict(count=1, p50_ms=0, p95_ms=0, max_ms=0),
            review_by_reason={'book_stale': sample}))
        self.assertEqual(self.store.db.total_changes, changes)

    def test_new_stop_journal_between_flush_and_review_is_reconciled_outside_cache(self):
        eng, store = self.engine, self.store
        review = store.review_read_cache
        entries, deletes = [], []

        @contextmanager
        def enter_review():
            if not entries:
                store.db.execute('BEGIN')
                eng.stops.add('manual', 'global')
                store.db.execute('COMMIT')
            entries.append(True)
            with review():
                yield

        eng.can_open = Mock(return_value=False)
        with (patch.object(store, 'review_read_cache', enter_review),
              patch.object(eng.stops, 'has_uncommitted', create=True,
                           side_effect=lambda: bool(eng.stops._uncommitted_adds))):
            store.db.set_trace_callback(lambda sql: deletes.append(store._review_cache_depth)
                                        if 'DELETE FROM TEMP._STOP_LOCK_JOURNAL' in sql.upper() else None)
            try:
                eng.ingest_ws(self.candidate)
            finally:
                store.db.set_trace_callback(None)
        self.assertEqual(len(entries), 2)
        self.assertEqual(deletes, [0])
        eng.can_open.assert_called_once_with()

    def test_success_and_exception_preserve_returns_and_bound_samples(self):
        eng, candidate = self.engine, self.candidate
        pair = {'state': 'OPEN'}
        with patch.object(eng, '_review_claimed', return_value=pair):
            for n in range(300):
                pair['state'] = 'OPEN' if n < 280 else f'state-{n}'
                token = SimpleNamespace(epochs=(1, 1), revisions=(1, n))
                self.assertIs(eng.ingest_ws(replace(candidate, token=token), now=candidate.received_at), pair)
        with patch.object(eng, '_review_claimed', side_effect=RuntimeError('test')):
            with self.assertRaises(RuntimeError):
                eng.ingest_ws(candidate, now=candidate.received_at)
        diag = eng.ws_diag_metrics()
        self.assertEqual(diag['review_ms']['count'], 256)
        self.assertEqual(diag['first_enqueue_to_review_ms']['count'], 256)
        self.assertEqual(len(diag['review_by_reason']), 16)
        self.assertEqual(diag['review_by_reason']['OPEN']['count'], 64)
        self.assertNotIn('state-299', diag['review_by_reason'])


    def test_overwrite_keeps_first_queue_wait(self):
        candidate = replace(self.candidate, enqueued_at=self.candidate.received_at - .5,
                            updated_at=self.candidate.received_at)
        with patch.object(self.engine, '_review_claimed'):
            self.engine.ingest_ws(candidate, now=candidate.received_at)
        self.assertEqual(list(self.engine.ws_latency['enqueue_to_review']), [0])
        self.assertEqual(self.engine.ws_diag_metrics()['first_enqueue_to_review_ms']['p95_ms'], 500)


class DirectSizePlanTests(EngineFixture):
    def test_native_and_compatibility_paths(self):
        now = self.engine.clock()
        interests = [dict(unit_verified=True, market_key=k, at=now, usd='100000') for k in self.key]
        args = ([i.common() for i in self.legs], self.market.books(self.legs), interests,
                dict(order_usd_max=70, depth_fraction='.1', oi_fraction='.01'), 300, now, 37)
        edge = Mock(return_value=True)
        options = dict(edge_check=edge, depth_band_bps=7)
        with patch.dict(os.environ, CROSSEX_OPTW_DIRECT_SIZE_PLAN='1'):
            with patch.object(inspect, 'signature', side_effect=AssertionError('unexpected reflection')):
                native = module._call_size_plan(*args, **options)
            edge.assert_called_once()
            def narrow(common, books, oi, values, available, at, *, hard_leg_usd):
                return module._ORIG_SIZE_PLAN(common, books, oi, values, available, at, hard_leg_usd=hard_leg_usd)
            with patch.object(module, 'size_plan', narrow):
                self.assertEqual(module._call_size_plan(*args, **options), native)
        with (patch.dict(os.environ, CROSSEX_OPTW_DIRECT_SIZE_PLAN='0'),
              patch.object(inspect, 'signature', wraps=inspect.signature) as signature):
            self.assertEqual(module._call_size_plan(*args, **options), native)
            signature.assert_called_once_with(module._ORIG_SIZE_PLAN)
        self.assertEqual(edge.call_count, 2)
        self.assertEqual(native['constraints']['order_usd_max'], '37')


class ColdPrefetchTests(EngineFixture):
    def setUp(self):
        super().setUp()
        self.engine.risk = 'RUN'

    def test_phase3_shadow_uses_native_funding_and_oi_caches_but_reads_fresh_depth(self):
        eng = self.engine
        feed = PublicFeed()
        feed.now = time.time()
        feed.settlement = feed.now + 10000
        budget = PublicBudget()
        eng.prewarmer = SimpleNamespace(budget=budget)
        def delayed_funding(url, **_):
            if urlsplit(url).path.rsplit('/', 1)[-1] in ('fundingRate', 'history-fund-rate'):
                self.assertIsNot(threading.current_thread(), threading.main_thread())
                time.sleep(.12)
            return feed(url)
        public = PublicClient(Limiter(clock=count(1).__next__, opening_book_reserve=True),
                              delayed_funding)
        market = MarketData(self.store, clock=feed.clock, client=public)
        self.addCleanup(market.close)
        market.mapping = self.market.mapping
        eng.market, eng.phase3_env, eng.phase3_mode = market, '3', 3
        eng.clock = eng.baseline.clock = feed.clock
        eng.risk, eng.last_reconcile = 'RUN', feed.now
        eng.limits.initialize(self.accounts.data)
        eng.account_cache.publish(self.accounts.data)
        self.store.set_meta('mapping', dict(at=feed.now))
        self.store.set_meta('market_tickers', {
            k: dict(at=feed.now, mid='100', volume='5000000') for k in self.key})
        seed_baseline(self.store, feed.now)
        eng.baseline.record({ex: {'BTC': '100'} for ex in ('binance', 'bitget', 'bybit')}, ('BTC',))
        row = trigger()
        changes = self.store.db.total_changes
        start = time.perf_counter()
        self.assertTrue(eng.prefetch_cold_instruments(self.legs, timeout_seconds=.75))
        prefetch_ms = (time.perf_counter() - start) * 1000
        self.assertLess(prefetch_ms, 200)
        self.assertFalse(budget.in_flight)
        self.assertEqual(budget.global_due, 0)
        self.assertIsNone(eng.cold_shadow_prefetch_spec(row))
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertIn('openInterest', feed.calls)
        self.assertIn('fundingRate', feed.calls)
        feed.calls.clear()
        with (patch.object(eng, '_check_review_risk', wraps=eng._check_review_risk) as risk,
              patch.object(eng.external, 'check_order', wraps=eng.external.check_order) as external):
            start = time.perf_counter()
            pair = eng.ingest(row)
            shadow_ms = (time.perf_counter() - start) * 1000
        self.assertLess(shadow_ms, 30)
        print(f'cold_prefetch_ms={prefetch_ms:.1f} shadow_ms={shadow_ms:.1f}')
        self.assertIsNotNone(pair, self.store.events()[-1])
        self.assertEqual(pair['state'], 'SHADOW')
        self.assertTrue(risk.called)
        self.assertGreaterEqual(external.call_count, 2)
        self.assertCountEqual(feed.calls, ['depth', 'merge-depth'])

    def test_spec_filters_and_uses_ordered_raw_keys(self):
        eng, row = self.engine, trigger()
        eng.phase3_mode = 3
        changes = self.store.db.total_changes
        with patch.object(eng, '_has_cold_review_dependency', wraps=eng._has_cold_review_dependency) as cold:
            self.assertIsNone(eng.cold_shadow_prefetch_spec(dict(row, fake_flag=True)))
            self.assertIsNone(eng.cold_shadow_prefetch_spec(
                dict(row, sell_market_key=dict(row['sell_market_key'], raw_symbol='UNMAPPED'))))
            with patch.object(eng, 'ws_covered', return_value=True):
                self.assertIsNone(eng.cold_shadow_prefetch_spec(row))
            cold.assert_not_called()
            eng.bases = ('OTHER',)
            self.assertIsNone(eng.cold_shadow_prefetch_spec(row))
            cold.assert_not_called()
            eng.bases = None
            self.assertEqual(eng.cold_shadow_prefetch_spec(row), (self.key, self.legs))
            eng.phase3_mode = 0
            self.assertIsNone(eng.cold_shadow_prefetch_spec(row))
        self.assertEqual(self.store.db.total_changes, changes)

    def test_parallel_reads_publish_existing_caches_without_coordinator_or_db_writes(self):
        eng = self.engine
        eng.phase3_mode = 3
        rendezvous = threading.Barrier(2)
        funding = self.market.funding
        changes = self.store.db.total_changes
        def read(legs, *, timeout):
            self.assertGreater(timeout, 0)
            rendezvous.wait(1)
            return funding(legs)
        original_fees = dict(self.accounts.fee_snapshots)
        self.accounts.fee_snapshots.clear()
        def fees(legs, *, refresh_leverage, timeout):
            self.assertFalse(refresh_leverage)
            key = legs[0].market.key
            self.accounts.fee_snapshots[key] = original_fees[key]
        with (patch.object(self.market, 'funding', side_effect=read) as fetch,
              patch.object(self.accounts, 'fees', side_effect=fees) as fee_reads,
              eng._coordinator_lock):
            self.assertTrue(eng.prefetch_cold_instruments(self.legs, timeout_seconds=2))
        self.assertCountEqual([c.args[0][0].market.key for c in fetch.call_args_list], self.key)
        self.assertEqual(fee_reads.call_count, 2)
        self.assertIsNone(eng.cold_shadow_prefetch_spec(trigger()))
        self.assertEqual(set(eng._oi_payload_cache), set(self.key))
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertFalse(eng.requested_markets or eng._watch)

    def test_failure_and_timeout_leave_trade_state_untouched(self):
        eng = self.engine
        eng.phase3_mode = 3
        changes = self.store.db.total_changes
        now = [100.]
        clock = lambda: now[0]
        with patch.object(self.market, 'funding', side_effect=OSError('offline')) as fetch:
            self.assertFalse(eng.prefetch_cold_instruments(self.legs, monotonic=clock))
            self.assertFalse(eng.prefetch_cold_instruments(self.legs, monotonic=clock))
            self.assertEqual(fetch.call_count, 2)
        now[0] += .25
        release = threading.Event()
        entered = threading.Event()
        def slow_read(legs, *, timeout):
            entered.set()
            release.wait(3)
            raise TimeoutError()
        with patch.object(self.market, 'funding', side_effect=slow_read):
            try:
                started = time.monotonic()
                self.assertFalse(eng.prefetch_cold_instruments(self.legs, timeout_seconds=.1, monotonic=clock))
                self.assertLess(time.monotonic() - started, 1)
                self.assertTrue(entered.is_set())
            finally:
                release.set()
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertFalse(eng.requested_markets or eng._watch)

    def test_slow_prefetch_cannot_replace_a_newer_cached_observation(self):
        eng = self.engine
        leg = self.legs[:1]
        key = self.key[0]
        now = eng.clock()
        funding, = self.market.funding(leg)
        old_funding = dict(funding, captured_at=now - 1, rate='0')
        new_funding = dict(funding, captured_at=now, rate='.001')
        def overlap_funding(_):
            with patch.object(self.market, 'funding', return_value=[new_funding]):
                eng._cached_or_fetch_funding(leg, watch_enabled=True)
            return [old_funding]
        with patch.object(self.market, 'funding', side_effect=overlap_funding):
            eng._cached_or_fetch_funding(leg, watch_enabled=True)
        self.assertEqual(eng._cached_or_fetch_funding(leg, cache_only=True), [new_funding])
        new_oi = oi_payloads(leg, now)
        def overlap_oi(*_args, **_kwargs):
            with patch.object(self.market, 'open_interest_payloads', return_value=new_oi):
                eng._cached_or_fetch_oi_payloads(leg, watch_enabled=True)
            return oi_payloads(leg, now - 1)
        with patch.object(self.market, 'open_interest_payloads', side_effect=overlap_oi):
            eng._cached_or_fetch_oi_payloads(leg, watch_enabled=True)
        self.assertEqual(eng._cached_or_fetch_oi_payloads(leg, cache_only=True), new_oi)

    def test_distinct_markets_on_one_venue_wait_or_cancel_before_rest(self):
        eng = self.engine
        eng.phase3_mode = 3
        leg = self.legs[0]
        other = replace(leg, market=replace(leg.market, raw_symbol='ETHUSDT'))
        self.accounts.fee_snapshots[other.market.key] = self.accounts.fee_snapshots[leg.market.key]
        budget = PublicBudget()
        eng.prewarmer = SimpleNamespace(budget=budget)
        for cancel in (False, True):
            eng._funding_review_cache.clear()
            entered, waiting, release = threading.Event(), threading.Event(), threading.Event()
            condition = eng._cold_budget.condition
            wait = condition.wait
            def observe_wait(timeout):
                waiting.set()
                return wait(timeout)
            def fetch(legs, *, timeout):
                if legs[0] is leg:
                    entered.set()
                    self.assertTrue(release.wait(2))
                return TimedMarket.funding(self.market, legs)
            def submit(inst):
                return eng._cold_prefetch_pool.submit(eng._prefetch_cold_leg, inst,
                    time.monotonic() + 2, eng.cold_generation, time.monotonic)
            with (patch.object(condition, 'wait', side_effect=observe_wait),
                  patch.object(self.market, 'funding', side_effect=fetch) as rest):
                first = submit(leg)
                try:
                    self.assertTrue(entered.wait(1))
                    second = submit(other)
                    self.assertTrue(waiting.wait(1))
                    self.assertEqual(rest.call_count, 1)
                    self.assertFalse(budget.in_flight)
                    if cancel:
                        eng.invalidate_cold_prefetch()
                        with self.assertRaises(TimeoutError):
                            second.result(1)
                finally:
                    release.set()
                if cancel:
                    with self.assertRaises(TimeoutError):
                        first.result(1)
                else:
                    self.assertTrue(first.result(1) and second.result(1))
                self.assertEqual(rest.call_count, 1 if cancel else 2)
                self.assertEqual(budget.global_due, 0)

    def test_warm_shadow_and_watch_recheck_external_risk_and_config_version(self):
        eng, row = self.engine, trigger()
        eng.phase3_mode = 3
        self.assertTrue(eng.prefetch_cold_instruments(self.legs))
        eng.phase3_mode = 0
        eng.can_open = Mock(return_value=True)
        with (patch.object(eng.external, 'check_order', wraps=eng.external.check_order) as external,
              patch.object(eng, '_check_review_risk', side_effect=AdmissionError('open_gate_changed')) as risk):
            self.assertIsNone(eng.ingest(row))
            self.assertEqual(external.call_count, 2)
            risk.assert_called_once()
            now = eng.clock()
            watch_row = trigger('watch')
            self.store.claim('watch', {'received_at': now - 2})
            self.store.mark_watching('watch')
            item = WatchCandidate('watch', self.key, watch_row, now - 2, now + 10,
                                  eng.settings.read()['version'], eng._current_pause_epoch(), 'book_stale')
            eng._watch[self.key] = item
            eng.settings.update(dict(watch_window_seconds=12), source='admin_api')
            self.assertFalse(eng.step_watch())
            self.assertEqual(external.call_count, 4)
            risk.assert_called_once()  # The watch version check precedes the risk check.
        skips = [json.loads(e['value']) for e in self.store.events() if e['kind'] == 'SKIP']
        self.assertEqual([r['reason'] for r in skips], ['open_gate_changed', 'config_version_changed'])
        self.assertFalse(self.store.all_orders() or self.store.pairs() or eng._watch)


    def _race_funding(self, newer_valid):
        eng, leg = self.engine, self.legs[:1]
        valid, = self.market.funding(leg)
        old = dict(valid, history_ok=not newer_valid)
        new = dict(valid, history_ok=newer_valid)
        started, release = threading.Event(), threading.Event()
        def fetch(_):
            if threading.current_thread() is not threading.main_thread():
                started.set()
                if not release.wait(2):
                    raise TimeoutError()
                return [old]
            return [new]
        with patch.object(self.market, 'funding', side_effect=fetch), ThreadPoolExecutor(1) as pool:
            worker = pool.submit(eng._cached_or_fetch_funding, leg, watch_enabled=True)
            try:
                self.assertTrue(started.wait(1))
                self.assertEqual(eng._cached_or_fetch_funding(leg, watch_enabled=True), [new])
            finally:
                release.set()
            if newer_valid:
                self.assertEqual(worker.result(2), [new])
            else:
                with self.assertRaisesRegex(ValueError, 'funding_unavailable'):
                    worker.result(2)
        if newer_valid:
            self.assertEqual(eng._cached_or_fetch_funding(leg, cache_only=True), [new])
        else:
            with self.assertRaisesRegex(AdmissionError, 'funding_unavailable'):
                eng._cached_or_fetch_funding(leg, cache_only=True)

    def test_late_valid_cannot_resurrect_revoked_funding(self):
        self._race_funding(False)

    def test_late_invalid_cannot_revoke_newer_valid_funding(self):
        self._race_funding(True)

    def test_pair_rechecks_first_leg_after_waiting_for_second(self):
        eng = self.engine
        a, b = self.legs
        for valid in (False, True):
            with self.subTest(valid=valid), ThreadPoolExecutor(2) as pool:
                wall = [100.]
                eng.clock = lambda: wall[0]
                original = dict(history_ok=True, captured_at=100., next=10000.)
                updated = dict(original, captured_at=101., history_ok=valid)
                eng._funding_review_cache = {b.market.key: dict(original, captured_at=100.5 - eng._funding_ttl)}
                first, newer, second = (threading.Event() for _ in range(3))
                release = threading.Event()

                def fetch_pair(legs):
                    if legs == [a]:
                        first.set()
                        self.assertTrue(newer.wait(2))
                        wall[0] = 101.
                        return [original]
                    self.assertEqual(legs, [b])
                    second.set()
                    self.assertTrue(release.wait(2))
                    return [original]

                def fetch_newer(legs):
                    self.assertEqual(legs, [a])
                    newer.set()
                    self.assertTrue(second.wait(2))
                    return [updated]

                pair = pool.submit(eng._cached_or_fetch_funding, [a, b], watch_enabled=True, fetch=fetch_pair)
                try:
                    self.assertTrue(first.wait(2))
                    self.assertEqual(eng._cached_or_fetch_funding([a], watch_enabled=True, fetch=fetch_newer), [updated])
                finally:
                    release.set()
                if valid:
                    self.assertEqual(pair.result(2), [updated, original])
                else:
                    with self.assertRaisesRegex(ValueError, 'funding_unavailable'):
                        pair.result(2)

    def test_shared_legs_keep_original_deadline_and_leave_prewarmer_budget_alone(self):
        eng = self.engine
        eng.phase3_mode = 3
        entered, release = threading.Event(), threading.Event()
        budget = PublicBudget()
        self.assertTrue(budget.try_start('binance', 100.))
        eng.prewarmer = SimpleNamespace(budget=budget)
        clock = [100.]
        def slow(legs, *, timeout):
            self.assertEqual(timeout, .5)
            entered.set()
            release.wait(2)
            return TimedMarket.funding(self.market, legs)
        def prefetch():
            return eng.prefetch_cold_instruments(self.legs, generation=eng.cold_generation,
                                                 deadline=100.5, monotonic=lambda: clock[0])
        with (patch.object(self.market, 'funding', side_effect=slow) as funding,
              patch.object(self.market, 'open_interest_payloads') as oi):
            worker = threading.Thread(target=prefetch)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertFalse(prefetch())
                self.assertEqual(funding.call_count, 2)
                clock[0] += .51
            finally:
                release.set()
                worker.join(2)
                self.assertTrue(eng.close(worker_timeout=1.))
            oi.assert_not_called()
        self.assertTrue(budget.in_flight)
        self.assertEqual(budget.global_due, 0)

    def test_close_deadline_cancels_successor_io(self):
        eng = self.engine
        eng.phase3_mode = 3
        entered, release = threading.Event(), threading.Event()
        def slow(legs, *, timeout):
            entered.set()
            release.wait(2)
            return TimedMarket.funding(self.market, legs)
        with (patch.object(self.market, 'funding', side_effect=slow),
              patch.object(self.market, 'open_interest_payloads') as oi):
            worker = threading.Thread(target=eng.prefetch_cold_instruments, args=(self.legs,))
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                now = time.perf_counter()
                self.assertFalse(eng.close(worker_timeout=.025))
                self.assertLess(time.perf_counter() - now, .5)
            finally:
                release.set()
                worker.join(2)
            self.assertTrue(eng.close(worker_timeout=1.))
            oi.assert_not_called()

    def test_native_private_fee_reads_share_cache_and_deadline(self):
        eng = self.engine
        eng.phase3_mode = 3
        def http(method, path, *args, deadline, group):
            self.assertEqual((method, group), ('GET', 'fee'))
            self.assertGreater(deadline, time.monotonic())
            self.assertLessEqual(deadline, end + .02)
            if path.endswith('/fee-rate'):
                return dict(takerFeeRate='.0002', makerFeeRate='.0001')
            return [dict(exchange_type='BINANCE', future_taker_fee='.0003',
                         future_maker_fee='.0001', special_fee_list=[])]
        transport = SimpleNamespace(request=http)
        accounts = module.Accounts(module.CrossEx(transport), module.Bitget(transport), risk_confirmed=True)
        eng.accounts = accounts
        end = time.monotonic() + .75
        self.assertTrue(eng.prefetch_cold_instruments(self.legs, deadline=end))
        self.assertEqual(eng.fees_for(self.legs), ['.0003', '.0002'])

    def test_cancelled_native_fee_get_does_not_publish(self):
        eng = self.engine
        eng.phase3_mode = 3
        leg = next(i for i in self.legs if i.market.exchange == 'bitget')
        entered, release = threading.Event(), threading.Event()
        def http(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return dict(takerFeeRate='.0002', makerFeeRate='.0001')
        transport = SimpleNamespace(request=http)
        accounts = module.Accounts(module.CrossEx(transport), module.Bitget(transport), risk_confirmed=True)
        eng.accounts = accounts
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(eng._prefetch_cold_leg, leg, time.monotonic() + 3, eng.cold_generation, time.monotonic)
            try:
                self.assertTrue(entered.wait(1))
                eng.invalidate_cold_prefetch()
            finally:
                release.set()
            with self.assertRaises(TimeoutError):
                future.result(1)
        with self.assertRaisesRegex(ValueError, 'actual_fee_missing_or_stale'):
            eng.fees_for([leg])
        self.assertFalse(accounts.maker_fee_snapshots or accounts._fee_refresh_times)

    def test_adapter_fee_refresh_is_isolated_until_publication(self):
        eng, leg = self.engine, self.legs[0]
        eng.phase3_mode = 3
        snapshot = self.accounts.fee_snapshots[leg.market.key]
        class SlowAccounts(FakeAccounts):
            def fees(self, instruments, **kwargs):
                self.fee_snapshots[leg.market.key] = snapshot
                eng.invalidate_cold_prefetch()
        eng.accounts = SlowAccounts(Mock(), Mock(), self.market)
        eng.accounts.fee_snapshots.clear()
        with self.assertRaises(TimeoutError):
            eng._prefetch_cold_leg(leg, time.monotonic() + 1, eng.cold_generation, time.monotonic)
        with self.assertRaisesRegex(ValueError, 'actual_fee_missing_or_stale'):
            eng.fees_for([leg])

    def test_native_funding_history_timeout_discards_current_and_history(self):
        eng = self.engine
        eng.phase3_mode = 3
        feed = PublicFeed()
        feed.now = time.time()
        feed.settlement = feed.now + 10000
        mono = [10.]
        def fetch(url, **kwargs):
            if urlsplit(url).path.endswith('/fundingRate'):
                mono[0] = 11.
            return feed(url)
        market = MarketData(self.store, clock=feed.clock,
                            client=PublicClient(Limiter(clock=count(1).__next__), fetch))
        self.addCleanup(market.close)
        eng.market = market
        leg = next(i for i in self.legs if i.market.exchange == 'binance')
        with self.assertRaises(TimeoutError):
            eng._prefetch_cold_leg(leg, 11., eng.cold_generation, lambda: mono[0])
        self.assertFalse(market._current_rates or market._settlements or market._funding_versions
                         or market._funding_info_cache or eng._funding_review_cache)
        with self.assertRaisesRegex(ValueError, 'funding_unavailable'):
            market.phase3_funding([leg], eng.clock(), cache_only=True)

    def test_cancelled_funding_and_oi_replies_never_publish(self):
        eng, leg = self.engine, self.legs[0]
        eng.phase3_mode = 3
        for name, original in [('funding', self.market.funding), ('open_interest_payloads', self.market.open_interest_payloads)]:
            def fetch(legs, **_):
                response = original(legs)
                eng.invalidate_cold_prefetch()
                return response
            with patch.object(self.market, name, side_effect=fetch), self.assertRaises(TimeoutError):
                eng._prefetch_cold_leg(leg, time.monotonic() + 2, eng.cold_generation, time.monotonic)
            if name == 'funding':
                self.assertFalse(eng._funding_review_cache)
            self.assertFalse(eng._oi_payload_cache)

    def test_turnover_wait_releases_network_slot(self):
        eng, leg = self.engine, self.legs[0]
        eng.phase3_mode = 3
        mono, entered = [10.], threading.Event()
        def turnovers(_):
            entered.set()
            with self.store.lock:
                return []
        with ThreadPoolExecutor(1) as pool, patch.object(self.market, 'cached_turnovers', turnovers):
            with self.store.lock:
                work = pool.submit(eng._prefetch_cold_leg, leg, 11., eng.cold_generation, lambda: mono[0])
                self.assertTrue(entered.wait(1))
                mono[0] = 12.
                self.assertFalse(work.done())
                self.assertNotIn(leg.market.exchange, eng._cold_budget.in_flight)
            with self.assertRaises(TimeoutError):
                work.result(1)

    def test_close_obeys_total_budget_while_lock_is_held(self):
        eng = self.engine
        for lock in (eng._coordinator_lock, eng._lifecycle_lock):
            acquired = threading.Event()
            def hold():
                with lock:
                    acquired.set()
                    time.sleep(.2)
            with ThreadPoolExecutor(1) as pool:
                pool.submit(hold)
                self.assertTrue(acquired.wait(1))
                start = time.perf_counter()
                self.assertFalse(eng.close(worker_timeout=.01))
                self.assertLess(time.perf_counter() - start, .05)
        self.assertTrue(eng.close())

    def test_native_account_lock_shares_engine_close_deadline(self):
        eng = self.engine
        eng.accounts = module.Accounts(Mock(), Mock())
        acquired = threading.Event()

        def hold():
            with eng.accounts._dual_lock:
                acquired.set()
                time.sleep(.2)

        with ThreadPoolExecutor(1) as pool:
            pool.submit(hold)
            self.assertTrue(acquired.wait(1))
            start = time.monotonic()
            self.assertFalse(eng.close(worker_timeout=.01))
            self.assertLess(time.monotonic() - start, .05)
        self.assertTrue(eng.close(worker_timeout=1))

    def test_cold_hl_config_lock_expires_and_disabled_gate_stays_closed(self):
        eng, base = self.engine, self.legs[0]
        leg = replace(base, market=replace(base.market, exchange='hyperliquid', raw_symbol='BTC'))
        eng.accounts.fee_snapshots[leg.market.key] = eng.accounts.fee_snapshots[base.market.key]
        eng.market = MarketData(self.store)
        self.addCleanup(eng.market.close)
        eng.phase3_mode = 3
        self.store.set_meta('runtime_config', {'values': {'hl_data_enabled': 0}})
        with (ThreadPoolExecutor(1) as pool, patch.object(eng.market, '_dex_post') as send):
            with self.store.lock:
                future = pool.submit(eng._prefetch_cold_leg, leg, time.monotonic() + .05,
                                     eng.cold_generation, time.monotonic)
                with self.assertRaisesRegex(TimeoutError, 'cold_prefetch_cancelled'):
                    future.result(.2)
                self.assertFalse(eng._cold_budget.in_flight)
            mono = lambda: time.monotonic() + 1
            with self.assertRaisesRegex(ValueError, 'dex_data_disabled'):
                eng._prefetch_cold_leg(leg, mono() + 1., eng.cold_generation, mono)
            send.assert_not_called()

    def test_timed_close_retains_running_account_pool_for_retry(self):
        eng = self.engine
        eng.accounts = module.Accounts(Mock(), Mock())
        release = threading.Event()
        pool = eng.accounts._dual_pool = ThreadPoolExecutor(1)
        started = threading.Event()
        def hold():
            started.set()
            release.wait(2)
        pool.submit(hold)
        try:
            self.assertTrue(started.wait(1))
            self.assertFalse(eng.close(worker_timeout=.01))
            self.assertIs(eng.accounts._closing_dual_pool, pool)
        finally:
            release.set()
        self.assertTrue(eng.close(worker_timeout=1))
        self.assertIsNone(eng.accounts._closing_dual_pool)

    def test_close_retries_the_same_blocked_legacy_join(self):
        eng = self.engine
        release = threading.Event()
        close = Mock(side_effect=lambda: release.wait(2))
        eng.workers = [SimpleNamespace(close=close, stopped=threading.Event())]
        try:
            start = time.perf_counter()
            self.assertFalse(eng.close(worker_timeout=.01))
            self.assertLess(time.perf_counter() - start, .05)
            self.assertTrue(eng.workers[0].stopped.is_set())
        finally:
            release.set()
        self.assertTrue(eng.close())
        close.assert_called_once_with()


@pytest.mark.parametrize('stage', ['opening', 'leverage', 'release'])
@pytest.mark.parametrize('stop', ['HALTING', 'STOP'])
def test_ws_gates_see_external_stop_after_screening(sim, monkeypatch, stage, stop):
    sim.trigger()
    eng, store = sim.engine, sim.store
    books = sim.market.books(list(sim.market.mapping.values()))
    for book in books:
        book.asks = [[str(module.dec(book.bids[0][0]) + module.dec('.01')), '10']]
    active = False
    cache = getattr(store, 'review_read_cache', nullcontext)
    @contextmanager
    def tracked():
        nonlocal active
        with cache():
            active = True
            try:
                yield
            finally:
                active = False
    monkeypatch.setattr(store, 'review_read_cache', tracked, raising=False)
    reviews, gates = [], []
    review = eng._review_entry
    def screen(*args, **options):
        reviews.append(active)
        return review(*args, **options)
    monkeypatch.setattr(eng, '_review_entry', screen)
    with Store(store._baseline_path) as writer, patch('time.time', side_effect=eng.clock):
        ws = feed_ws(eng, books)
        def stop_now():
            gates.append(active)
            if stop == 'HALTING':
                writer.set_meta('state', 'HALTING')
            else:
                eng.stop_file.touch()
        if stage == 'leverage':
            eng.accounts.check_instruments.side_effect = module.LeverageMismatch([('bitget', 'BTCUSDT')])
            def ensure(contracts, store, can_open, **_):
                stop_now()
                if not can_open():
                    raise ValueError('leverage_set_skipped')
                pytest.fail('leverage authorized after stop')
            eng.accounts.ensure_opening_leverage.side_effect = ensure
        elif stage == 'release':
            release = eng.executor.check_release
            def before_release(intents):
                assert [eng.executor.order(i['cid'])['state'] for i in intents] == ['SENT', 'SENT']
                stop_now()
                return release(intents)
            monkeypatch.setattr(eng.executor, 'check_release', before_release)
        else:
            opening = eng._opening_inflight
            @contextmanager
            def before_open():
                with opening():
                    stop_now()
                    yield
            monkeypatch.setattr(eng, '_opening_inflight', before_open)
        result = eng.ingest_ws(ws.bus.pop())
    assert reviews == [True] and gates == [False]
    if stage == 'release':
        assert result['state'] == 'SKIPPED'
        assert [o['state'] for o in store.all_orders()] == ['UNSENT', 'UNSENT']
    else:
        assert result is None and not store.all_orders() and not store.pairs()
    assert not any(row[0] == 'place' for row in sim.trace)


def test_ws_rejection_sql(sim, monkeypatch):
    sim.trigger()
    eng, store = sim.engine, sim.store
    # A steady-state journal contains past orders and pairs even when flat.
    store.save_order(dict(cid='finished', state='SHADOW'))
    store.pair(dict(id='finished', state='CLOSED'))
    books = sim.market.books(list(sim.market.mapping.values()))
    books[0].asks, books[1].bids, books[1].asks = [['101','10']], [['100.01','10']], [['100.02','10']]
    with patch('time.time', side_effect=eng.clock):
        candidate = feed_ws(eng, books).bus.pop()
        def trace(enabled):
            monkeypatch.setenv('CROSSEX_OPTW_REVIEW_READ_CACHE', str(int(enabled)))
            eng._ws_recent.clear()
            sql = []
            store.db.set_trace_callback(sql.append)
            try:
                assert eng.ingest_ws(candidate) is None
                assert eng._ws_review_reason == 'review_rejected'
            finally:
                store.db.set_trace_callback(None)
            return len(sql)
        trace(False)  # warm the same baseline, risk journal and revision caches
        baseline = trace(False)
        trace(True)
        cached = trace(True)
    if hasattr(store, 'review_read_cache'):
        assert cached <= baseline * .90, (cached, baseline)
    print(f'ws_rejection_sql baseline={baseline} cached={cached}')


def test_qualified_ws_book_rechecks_mapping_before_claim(sim, monkeypatch):
    sim.trigger()
    eng, store = sim.engine, sim.store
    books = sim.market.books(list(sim.market.mapping.values()))
    for book in books:
        book.asks = [[str(module.dec(book.bids[0][0]) + module.dec('.01')), '10']]
    review = eng._review_entry
    claim = Mock()
    monkeypatch.setattr(eng, '_claim_ws', claim)
    with Store(store._baseline_path) as writer, patch('time.time', side_effect=eng.clock):
        def expire_mapping(*args, **kwargs):
            result = review(*args, **kwargs)
            writer.set_meta('mapping', {'at': eng.clock() - 21601})
            return result
        monkeypatch.setattr(eng, '_review_entry', expire_mapping)
        assert eng.ingest_ws(feed_ws(eng, books).bus.pop()) is None
    claim.assert_not_called()
    assert not store.all_orders()
    failed = [json.loads(row['value']) for row in store.events() if row['kind'] == 'WS_REVIEW_FAILED_CLOSED']
    assert failed[-1]['cause'] == 'reference_data_stale'


def test_external_revision_hits_avoid_registry_copies(sim):
    store, eng = sim.store, sim.engine
    identity = external.symbol_identity('BINANCE_FUTURE_ETH_USDT')
    rows = {external.digest(identity): dict(identity=identity, registered=True, forbidden=True)}
    store.set_meta('external_contracts', rows)
    def forbidden():
        return eng.external.forbidden('crossex', identity['symbol'])
    assert forbidden() and eng.limits.program_scope
    if hasattr(store, 'meta_if_changed'):
        import tools.crossex_exec.storage as storage
        with (patch.object(storage, 'deepcopy', side_effect=AssertionError('unchanged meta copied')),
              patch.object(external.copy, 'deepcopy', side_effect=AssertionError('registry copied'))):
            for _ in range(8):
                assert eng.limits.program_scope and forbidden()
    with pytest.raises(RuntimeError, match='rollback'), store.transaction():
        store.set_meta('external_contracts', {})
        assert not forbidden() and not eng.limits.program_scope
        raise RuntimeError('rollback')
    assert eng.limits.program_scope and forbidden()
    with patch.object(store, 'meta', return_value={}):
        assert not forbidden() and not eng.limits.program_scope
    store.set_meta('external_contracts', {})
    assert not forbidden() and not eng.limits.program_scope

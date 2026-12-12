"""Offline tests for atomic actual-fee refresh and private prewarm."""
from collections import Counter
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.adapters import Bitget
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.prewarm import Prewarmer


NOW = 10000


def instrument(symbol, exchange='binance'):
    market = SimpleNamespace(exchange=exchange, key=f'{exchange}:{symbol}', raw_symbol=symbol)
    return SimpleNamespace(market=market, symbol=symbol, spec=SimpleNamespace(base=symbol))


def cross_rows(*specials):
    return [dict(exchange_type='BINANCE', future_taker_fee='.0002', future_maker_fee='.0001',
                 special_fee_list=list(specials))]


class CountingLock:
    def __init__(self):
        self.lock = threading.Lock()
        self.entries = Counter()

    def __enter__(self):
        if not self.lock.acquire(timeout=2):
            raise TimeoutError('fee lock held during a snapshot read')
        self.entries[threading.get_ident()] += 1

    def __exit__(self, *_):
        self.lock.release()


class FeePublicationTests(unittest.TestCase):
    def test_atomic_batch_and_version(self):
        markets = [instrument(str(n)) for n in range(100)]
        network_entered, network_release = threading.Event(), threading.Event()
        cross = SimpleNamespace(fees=Mock(return_value=cross_rows()))
        accounts = Accounts(cross, None, clock=lambda: NOW)
        lock = accounts._fee_lock = CountingLock()
        notifications, results = [], []

        def on_change():
            notifications.append(accounts.fee_snapshot_bundle()[2])

        accounts.register_fee_change_callback(Mock(side_effect=ValueError('advisory callback')))
        accounts.register_fee_change_callback(on_change)

        def fetch():
            network_entered.set()
            if not network_release.wait(2):
                raise TimeoutError
            return cross_rows()

        cross.fees.side_effect = fetch
        writer = threading.Thread(
            target=lambda: results.append(accounts.fees(markets, refresh_leverage=False)), daemon=True)
        writer.start()
        self.addCleanup(writer.join, 2)
        self.addCleanup(network_release.set)
        self.assertTrue(network_entered.wait(2))
        self.assertEqual(accounts.fee_snapshot_bundle(), ({}, {}, 0))
        network_release.set()
        while writer.is_alive():
            taker, maker, version = accounts.fee_snapshot_bundle()
            self.assertIn((len(taker), len(maker), version), {(0, 0, 0), (100, 100, 1)})
            writer.join(.01)
        self.assertEqual(len(results[0]), 100)
        self.assertEqual(lock.entries[writer.ident], 2)  # One publication and the callback's read.
        self.assertEqual(notifications, [1])
        self.assertEqual(accounts._fee_refresh_stats, dict(
            last_at=NOW, requested=100, taker_ok=100, maker_ok=100,
            taker_missing=0, maker_missing=0, targeted_bitget_fallbacks=0))

        before = lock.entries[threading.get_ident()]
        accounts.fees(markets, refresh_leverage=False)
        self.assertEqual(lock.entries[threading.get_ident()] - before, 1)
        self.assertEqual(accounts.fee_version, 1)
        accounts.fees(markets[:1], prune=True, refresh_leverage=False)
        self.assertEqual(notifications, [1, 2])
        accounts.fees(markets[:1], prune=True, refresh_leverage=False)
        self.assertEqual(accounts.fee_version, 2)
        cross.fees.side_effect = None
        cross.fees.return_value = []
        accounts.fees(markets[:1], refresh_leverage=False)
        self.assertEqual(accounts.fee_snapshot_bundle(), ({}, {}, 3))
        accounts.fees((), prune=True, refresh_leverage=False)
        accounts.fees((), prune=True, refresh_leverage=False)
        self.assertEqual(notifications, [1, 2, 3, 4])

    def test_special_fee_ambiguity_revokes_and_older_success_cannot_restore(self):
        special = dict(symbol='A', taker_fee_rate='.0004', maker_fee_rate='-.0001')
        a, b = instrument('A'), instrument('B')
        now = [NOW]
        cross = SimpleNamespace(fees=Mock(return_value=cross_rows(special)))
        accounts = Accounts(cross, None, clock=lambda: now[0])
        accounts.fees((a, b), refresh_leverage=False)
        self.assertEqual(accounts.fees_by_market, {a.market.key: '.0004', b.market.key: '.0002'})
        self.assertEqual(accounts.maker_fees_by_market, {a.market.key: '-.0001', b.market.key: '.0001'})
        entered, release = threading.Event(), threading.Event()

        def race():
            if threading.current_thread() is slow:
                entered.set()
                if not release.wait(2):
                    raise TimeoutError
                return cross_rows(special)
            return cross_rows(special, special)

        cross.fees.side_effect = race
        slow = threading.Thread(target=accounts.fees, args=((a,),),
                                kwargs={'refresh_leverage': False}, daemon=True)
        now[0] += 1
        slow.start()
        self.addCleanup(slow.join, 2)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(2))
        now[0] += 1
        self.assertEqual(accounts.fees((a,), refresh_leverage=False), {})
        revoked = accounts.fee_snapshot_bundle()
        self.assertEqual([set(snapshots) for snapshots in revoked[:2]], [{b.market.key}] * 2)
        release.set()
        slow.join(2)
        self.assertFalse(slow.is_alive())
        self.assertEqual(accounts.fee_snapshot_bundle(), revoked)
        self.assertEqual(accounts._fee_refresh_times[a.market.key], NOW + 2)


class BitgetGapTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(takerFeeRate='.0003', makerFeeRate='.0001')
        self.rows = []
        self.targeted = []

        def request(method, path, params, *, group):
            self.assertEqual((method, group), ('GET', 'fee'))
            if path.endswith('/all-fee-rate'):
                if isinstance(self.rows, Exception):
                    raise self.rows
                return self.rows
            self.assertTrue(path.endswith('/fee-rate'))
            self.targeted.append(params['symbol'])
            return self.row

        self.bitget = Bitget(SimpleNamespace(request=request))
        self.accounts = Accounts(None, self.bitget, clock=lambda: NOW)

    def refresh(self, count):
        markets = [instrument(str(n), 'bitget') for n in range(count)]
        rates = self.accounts.fees(markets, bulk_bitget=True, refresh_leverage=False)
        return markets, rates

    def test_fills_absent_symbol_and_missing_maker(self):
        self.rows = [dict(symbol='0', **self.row), dict(symbol='1', takerFeeRate='.0003')]
        markets, rates = self.refresh(3)
        self.assertEqual(self.targeted, ['1', '2'])
        self.assertEqual(set(rates), {i.market.key for i in markets})
        self.assertEqual(self.accounts.fee_coverage_for(markets)['maker_missing'], 0)
        self.assertEqual(self.accounts._fee_refresh_stats['targeted_bitget_fallbacks'], 2)
        with patch.object(self.bitget, 'fee_rates', side_effect=RuntimeError('targeted unavailable')) as fetch:
            _, rates = self.refresh(3)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(rates, {markets[0].market.key: '.0003'})
        self.assertEqual(self.accounts.fee_coverage_for(markets)['maker_missing'], 2)

    def test_budget_and_failed_batch_revocation(self):
        self.rows = [dict(symbol='unrelated', **self.row)]
        markets, rates = self.refresh(15)
        self.assertEqual(self.targeted, [str(n) for n in range(8)])
        self.assertEqual(len(rates), 8)
        self.assertEqual(self.accounts._fee_refresh_stats['targeted_bitget_fallbacks'], 8)
        self.assertEqual(self.accounts.fee_coverage_for(markets)['taker_missing'], 7)
        self.targeted.clear()
        self.rows = RuntimeError('batch unavailable')
        _, rates = self.refresh(15)
        self.assertEqual((self.targeted, rates), ([], {}))
        self.assertEqual(self.accounts.fee_snapshot_bundle(), ({}, {}, 2))
        self.assertEqual(self.accounts._fee_refresh_stats['targeted_bitget_fallbacks'], 0)

    def test_bulk_respects_mocked_fee_contract(self):
        self.bitget.fee = Mock(return_value='.0003')
        self.rows = [dict(symbol='0', takerFeeRate='.0003')]
        markets, rates = self.refresh(2)
        self.assertEqual(rates, {markets[0].market.key: '.0003'})
        self.assertEqual(self.targeted, [])
        self.bitget.fee.assert_not_called()


class PrivatePrewarmTests(unittest.TestCase):
    def test_backoff_cap_and_both_reset_paths(self):
        a, b = instrument('A'), instrument('B')
        elapsed, attempts, diagnostics = [0], [], []
        accounts = Accounts(Mock(), Mock(), clock=lambda: NOW + elapsed[0])
        warmer = Prewarmer(None, accounts, (a,))

        def fees(markets, *, bulk_bitget, refresh_leverage):
            self.assertTrue(bulk_bitget)
            self.assertFalse(refresh_leverage)
            attempts.append(elapsed[0])
            rates = {} if elapsed[0] == 836 else {markets[0].market.key: '.0003'}
            accounts.fee_snapshots = {k: FeeSnapshot(v, accounts.clock()) for k, v in rates.items()}
            return rates

        def wait(seconds):
            if len(diagnostics) < len(attempts):
                diagnostics.append(warmer._fee_diag.copy())
            elapsed[0] += seconds
            if elapsed[0] == 806:
                warmer.reconcile((b,))
            if elapsed[0] >= 898:
                warmer.stop_event.set()

        with patch.object(accounts, 'fees', side_effect=fees), patch.object(
                warmer.stop_event, 'wait', side_effect=wait), patch(
                'tools.crossex_exec.prewarm.time.monotonic', side_effect=lambda: elapsed[0]):
            warmer._private_loop()
        self.assertEqual(attempts, [0, 30, 60, 120, 240, 480, 780, 806, 836, 866, 896])
        self.assertEqual([d['maker_retry_streak'] for d in diagnostics], [1, 2, 3, 4, 5, 6, 7, 1, 0, 1, 2])
        self.assertEqual(diagnostics[0], dict(total=1, taker_covered=1, maker_covered=0,
                                              taker_missing=0, maker_missing=1, maker_retry_streak=1))
        self.assertEqual(diagnostics[8]['taker_missing'], 1)


class EngineFeeCoverageTests(unittest.TestCase):
    def test_ws_coverage_is_in_memory_and_uses_only_fresh_actual_rates(self):
        a, b, cold = map(instrument, ('A', 'B', 'C'))
        cross = SimpleNamespace(fees=lambda: cross_rows(
            dict(symbol='B', taker_fee_rate='.0004', maker_fee_rate=None)))
        accounts = Accounts(cross, None, clock=lambda: NOW - 3601)
        accounts.fees((a, b, cold), refresh_leverage=False)
        accounts.clock = lambda: NOW
        accounts.fees((a, b), refresh_leverage=False)
        engine = Engine.__new__(Engine)
        engine.accounts, engine.clock, engine.store = accounts, accounts.clock, Mock()
        engine.ws_markets = {i.market.key: i for i in (a, b, cold)}
        engine.baseline = SimpleNamespace()
        engine._ws_post_diag = engine._ws_bus_shadow = engine.ws_diag_counts = {}
        engine._ws_review_ms, engine._ws_review_by_reason = [], {}
        engine.ws_latency = {'first_enqueue_to_review': []}
        self.assertEqual(engine.ws_diag_metrics()['fee_coverage'], dict(
            total=3, taker_covered=2, maker_covered=1, taker_missing=1, maker_missing=2, fee_version=2))
        self.assertEqual(engine.maker_fees_for((a, b, cold)), {a.market.key: '.0001'})
        with self.assertRaisesRegex(ValueError, 'actual_fee_missing_or_stale'):
            engine.fees_for((a, cold))
        self.assertEqual(engine.store.mock_calls, [])
        with patch.object(accounts, 'fee_coverage_for', side_effect=ValueError):
            self.assertNotIn('fee_coverage', engine.ws_diag_metrics())

    def test_reference_persists_one_bundle_and_retries_cold_missing_maker(self):
        a = instrument('A')
        key = a.market.key
        engine = Engine.__new__(Engine)
        engine.accounts = SimpleNamespace(fees=lambda instruments, prune: {key: '.0003'},
                                          fee_snapshot_bundle=Mock(return_value=(
                                              {key: FeeSnapshot('.0003', NOW)}, {}, 1)))
        engine.clock, engine.store = lambda: NOW, Mock()
        engine.market = SimpleNamespace(mapping={key: a})
        engine.bases, engine.requested_markets, engine.ws_markets = ('A',), set(), {}
        engine.next_catalog, engine.next_fees, engine.fee_keys = NOW + 1, 0, set()
        engine._last_dex_data_flags, engine._closed, engine._lifecycle_lock = None, False, threading.Lock()
        engine.refresh_reference()
        engine.accounts.fee_snapshot_bundle.assert_called_once_with()
        engine.store.set_meta.assert_called_once_with('actual_fees', dict(
            at=NOW, rates={key: '.0003'}, times={key: NOW}, maker_rates={}))
        self.assertEqual(engine.next_fees, NOW + 30)

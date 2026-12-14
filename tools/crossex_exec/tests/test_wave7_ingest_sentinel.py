"""Offline coordinator tests with SQLite, frozen FastIO books and the real opening review."""
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import sys
import time
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec.accounts import LeverageMismatch
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.fast_io import FastBundle, _BookSnapshot
from tools.crossex_exec.sentinel import OpenGateSnapshot, SentinelHint
from tools.crossex_exec.settings import DEPLOYMENT_CEILING_ENV
from tools.crossex_exec.storage import Store
from tools.crossex_exec.tests import test_wave6_6_tick_and_3v as three
from tools.fill_sim.core import Book, day, dec

# Existing unittest fixtures use sibling imports when run through discovery.
_tests = str(Path(__file__).parent)
sys.path.insert(0, _tests)
try:
    from test_engine import FakeAccounts, FakeMarket, oi_payloads, seed_baseline
finally:
    sys.path.remove(_tests)


class SentinelOpeningTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.market = FakeMarket(lambda: self.now)
        self.legs = list(self.market.mapping.values())
        self.keys = tuple(self.market.mapping)
        self.accounts = FakeAccounts(None, None, self.market)
        self.now = time.time()
        self.accounts.ensure_opening_leverage = Mock()
        self.eng = e = Engine(self.store, self.market, self.accounts, live=False,
                              clock=lambda: self.now, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(e.close)
        e.phase3_mode = 3
        e._runtime_current = lambda: True
        e.limits.initialize(self.accounts.snapshot())
        e.account_cache.publish(self.accounts.snapshot())
        e.risk = 'RUN'
        e.last_reconcile = self.now
        for name in ('mapping', 'actual_fees'):
            self.store.set_meta(name, {'at': self.now})
        self.store.set_meta('daily_upnl', dict(day=day(self.now), upnl='0', positions={}))
        seed_baseline(self.store, self.now)
        e.baseline.record(self.market.baseline_quotes(('BTC',)), ('BTC',))
        self.funding = [dict(row, captured_at=self.now, history_captured_at=self.now) for row in self.market.funding(self.legs)]
        self.market.phase3_funding = Mock(side_effect=lambda insts, now, *, cache_only: [
            self.funding[self.keys.index(i.market.key)] for i in insts])
        e.fetch_opening_books = Mock(side_effect=AssertionError('unexpected public read'))
        self.market.open_interest_payloads = Mock(side_effect=AssertionError('unexpected public read'))
        self.hint = SentinelHint(*self.keys, 'BTC', 'taker', 99, 100, 102, 103, 100, 90, self.now, 1, 1, 1)
        self.bundle = self.make_bundle()
        self.fast = Mock()
        self.fast.cached_oi.side_effect = lambda i: oi_payloads([i], self.now)[0]
        self.store.claim = Mock(wraps=self.store.claim)
        self.store.pair = Mock(wraps=self.store.pair)
        e.executor.execute_pair = Mock(wraps=e.executor.execute_pair)
        e.executor.execute_maker_open = Mock(wraps=e.executor.execute_maker_open)

    def make_bundle(self, ages=(0, 0)):
        ts = tuple(self.now - a for a in ages)
        books = tuple(_BookSnapshot.freeze(Book([[bid, '10']], [[ask, '10']], t, t))
                      for (bid, ask), t in zip([('99', '100'), ('102', '103')], ts))
        return FastBundle(books, ts, (time.monotonic(),) * 2, {}, {}, {}, True, 1, {},
                          leg_instruments=tuple(self.eng.universe.resolve(self.legs)), mapping_at=self.now,
                          mapping_rev=self.store.meta_with_revision('mapping')[0])

    def resume(self, result, bundle):
        self.assertEqual(result['status'], 'needs_reprepare', result)
        self.fast.prepare.assert_not_called()
        return self.eng.ingest_sentinel(result['hint'], bundle, w7_mode='live', w7_gen=result['w7_gen'],
                                        fast_io=self.fast, post_leverage=True, expected_stop_epoch=result['stop_epoch'])

    def ingest(self, mode='live', gen=1):
        return self.eng.ingest_sentinel(self.hint, self.bundle, w7_mode=mode, w7_gen=gen, fast_io=self.fast)

    def assert_no_open(self):
        self.store.claim.assert_not_called()
        self.store.pair.assert_not_called()
        self.eng.executor.execute_pair.assert_not_called()
        self.eng.executor.execute_maker_open.assert_not_called()
        self.assertFalse(self.store.pairs(active=False))
        self.eng.fetch_opening_books.assert_not_called()

    def mismatch(self):
        self.eng.live = True
        self.accounts.check_instruments = Mock(side_effect=[
            LeverageMismatch([('bitget', 'BTCUSDT')]), None])

    def test_cross_leg_publication_retries_once_then_closes(self):
        buy, sell = self.keys
        self.market._current_rates = {buy: self.funding[0]}
        self.market._funding_versions = {buy: 0}

        def read(insts, now, *, cache_only):
            if insts[0].market.key == sell:
                self.funding[0]['rate'] = '0.00012'
                return [self.funding[1]]
            return [dict(self.funding[0])]

        self.market.phase3_funding.side_effect = read
        rows = self.eng._w7_funding(self.legs)
        self.assertEqual(self.market.phase3_funding.call_count, 4)
        self.assertEqual(rows[0]['rate'], '0.00012')

        def churn(insts, now, *, cache_only):
            if insts[0].market.key == sell:
                self.market._funding_versions[buy] += 1
            return read(insts, now, cache_only=cache_only)

        self.market.phase3_funding.side_effect = churn
        with self.assertRaisesRegex(AdmissionError, 'funding_unavailable'):
            self.eng._w7_funding(self.legs)
        self.assertEqual(self.market._funding_versions[buy], 2)

    def test_final_gate_rejects_republication_and_small_pricing_drift(self):
        values = self.eng.settings.read()['values']
        expected = [dict(row, rate=str(row['rate'])) for row in self.funding]
        context = dict(w7_mode='live', w7_gen=1, funding=expected)
        self.assertTrue(self.eng._w7_funding_equivalent(self.funding, expected))
        for key in ('rate', 'interval', 'next', 'max_abs_24h', 'captured_at', 'history_captured_at'):
            with self.subTest(key=key):
                old = expected[0][key]
                expected[0][key] = dec(old) - dec('0.00001')
                with self.assertRaisesRegex(AdmissionError, 'funding_unavailable'):
                    self.eng._w7_final_gate(context, self.bundle.books, values, bundle=self.bundle)
                expected[0][key] = old

    def test_maker_account_ttl_includes_last_funding_read(self):
        self.force_maker()
        e = self.eng
        outcomes = []

        def send(intent, *, authorize_send):
            e.check_send_config = e.check_cached_volumes = e.check_order = Mock()
            e._can_open = Mock(return_value=True)
            e._maker_stopped = Mock(return_value=False)
            e.limits.check_order = Mock()
            e._maker_release = Mock(return_value=self.bundle.books)
            e.account_cache.read = Mock(return_value=dict(captured_at=self.now - 9.99))
            e._check_open_config = Mock(wraps=e._check_open_config)
            prepare = e._w7_final_gate_prepare

            def delayed(*args, **kwargs):
                e.account_cache.read.assert_called()
                e._maker_stopped.assert_called()
                e.limits.check_order.assert_called()
                e._check_open_config.assert_called()
                result = prepare(*args, **kwargs)
                self.now += .02
                return result

            e._w7_final_gate_prepare = delayed
            release = authorize_send(intent)
            for read in (e.account_cache.read, e._maker_stopped, e.limits.check_order, e._check_open_config):
                read.reset_mock()
            try:
                release()
            except ValueError as error:
                outcomes.append(str(error))
            return dict(intent, state='UNSENT')

        e.executor.execute_maker_open.side_effect = send
        result = self.ingest()
        self.assertEqual(outcomes, ['account_snapshot_stale'], result)

    def test_memory_gate_never_rereads_store_or_wall_clock(self):
        e = self.eng
        context = dict(w7_mode='live', w7_gen=1, funding=self.funding)
        values = e.settings.read()['values']
        args = context, self.bundle.books, values
        prepared = e._w7_final_gate_prepare(*args, bundle=self.bundle)
        with patch.object(e, 'clock', side_effect=AssertionError), patch.object(
                e, '_runtime_current', side_effect=AssertionError):
            e._w7_final_gate_memory(*args, *prepared, self.now)
            e.phase3_version += 1
            with self.assertRaisesRegex(AdmissionError, 'open_gate_changed'):
                e._w7_final_gate_memory(*args, *prepared, self.now)

    def test_live_switch_during_account_check_never_materializes_baseline(self):
        with self.store.transaction():
            self.store.db.execute('DELETE FROM baseline_state')
        before = self.store.db.total_changes
        self.accounts.check_instruments = lambda *a, **kw: self.eng.set_w7_runtime(
            sentinel_mode='shadow', adopt_mode='off')
        self.assertEqual(self.ingest()['status'], 'shadow_qualified')
        self.assertEqual(self.store.db.total_changes, before)
        self.assert_no_open()

    def test_missing_hot_history_does_not_hide_new_current(self):
        self.funding[0].update(rate='0.0001', captured_at=self.now-40, history_captured_at=self.now-40)
        hot = dict(rate='0.006', captured_at=self.now-5)
        self.eng.prewarmer = SimpleNamespace(current={self.keys[0]: hot}, history={},
                                              funding=Mock(side_effect=ValueError('funding_unavailable')))
        self.assertEqual(self.ingest('shadow')['reason'], 'funding_unavailable')
        self.assert_no_open()

    def test_final_runtime_read_pushes_history_over_sixty_seconds(self):
        self.funding[1]['history_captured_at'] = self.now - 59.99
        context = dict(w7_mode='live', w7_gen=1, funding=self.funding)
        def gate(*args):
            if self.eng._w7_live_allowed.call_count == 2:
                self.now += .02
            return True
        self.eng._w7_live_allowed = Mock(side_effect=gate)
        with self.assertRaisesRegex(AdmissionError, 'funding_unavailable'):
            self.eng._w7_final_gate(context, self.bundle.books, self.eng.settings.read()['values'],
                                    bundle=self.bundle)

    def test_final_gate_reloads_hot_current_after_runtime_read(self):
        self.funding[0]['captured_at'] -= 1
        context = dict(w7_mode='live', w7_gen=1, funding=self.funding)
        hot = {}
        self.eng.prewarmer = SimpleNamespace(current=hot, funding=Mock(side_effect=ValueError()))
        def gate(*args):
            if self.eng._w7_live_allowed.call_count == 2:
                hot[self.keys[0]] = dict(rate='0.006', captured_at=self.now)
            return True
        self.eng._w7_live_allowed = Mock(side_effect=gate)
        with self.assertRaisesRegex(AdmissionError, 'funding_unavailable'):
            self.eng._w7_final_gate(context, self.bundle.books, self.eng.settings.read()['values'], bundle=self.bundle)

    def test_final_gate_rejects_new_adverse_differential(self):
        context = dict(w7_mode='live', w7_gen=1, funding=self.funding.copy())
        self.funding = [dict(row, interval=28800, rate=rate) for row, rate in
                        zip(self.funding, ('0.0049', '-0.0049'))]
        with self.assertRaisesRegex(AdmissionError, 'funding_diff'):
            self.eng._w7_final_gate(context, self.bundle.books, self.eng.settings.read()['values'], bundle=self.bundle)

    def test_final_clock_expiry_and_favorable_horizon(self):
        values = dict(self.eng.settings.read()['values'], funding_stress_seconds=900)
        context = dict(w7_mode='live', w7_gen=1, funding=self.funding)
        for posting in (True, False):
            context['expires_at'] = self.now + .01
            if not posting:
                context['optw3_funding_grant'] = {}
                self.funding[0]['next'] = self.now + 8100.01
            def gate(*args):
                if self.eng._w7_live_allowed.call_count == 2:
                    self.now += .02
                return True
            self.eng._w7_live_allowed = Mock(side_effect=gate)
            with self.assertRaisesRegex(AdmissionError, 'open_gate_changed'):
                self.eng._w7_final_gate(context, self.bundle.books, values, bundle=self.bundle, posting=posting)

    def test_leverage_callback_rechecks_snapshot_and_fx_after_prepare(self):
        self.mismatch()
        checks = []
        e = self.eng
        prepare = e._w7_final_gate_prepare

        def delayed(*args, **kwargs):
            result = prepare(*args, **kwargs)
            self.now += .02
            return result

        def change(contracts, store, gate, **kwargs):
            with patch.object(e, '_w7_final_gate_prepare', side_effect=delayed):
                for age, fx_age in ((1, 1), (9.99, 1), (1, 59.99)):
                    at = self.now - fx_age
                    rows = [dict(venue=v, base='USDC', quote='USDT', market_type='spot',
                                 symbol='USDCUSDT', bid='1', ask='1', at=at, received_at=at)
                            for v in ('bybit', 'bitget')]
                    snap = dict(captured_at=self.now - age, external_fx={'USDC': rows})
                    with patch.object(e, '_check_w7_shadow_risk_readonly', return_value=snap):
                        checks.append(gate())
            raise AdmissionError('open_gate_changed')

        self.accounts.ensure_opening_leverage.side_effect = change
        self.assertEqual(self.ingest()['reason'], 'open_gate_changed')
        self.assertEqual(checks, [True, False, False])
        self.assert_no_open()

    def test_leverage_callback_rechecks_new_adverse_funding(self):
        self.mismatch()
        def change(contracts, store, gate, **kwargs):
            self.assertTrue(gate())
            self.funding[0] = dict(self.funding[0], rate='0.006')
            self.assertFalse(gate())
            raise AdmissionError('open_gate_changed')
        self.accounts.ensure_opening_leverage.side_effect = change
        self.assertEqual(self.ingest()['reason'], 'open_gate_changed')
        self.assert_no_open()

    def test_unchanged_mapping_at_cannot_save_leverage_callback(self):
        self.mismatch()
        checks = []
        def change(contracts, store, gate, **kwargs):
            checks.append(gate())
            store.set_meta('mapping', dict(at=self.now))
            checks.append(gate())
            raise AdmissionError('mapping_changed')
        self.accounts.ensure_opening_leverage.side_effect = change
        self.assertEqual(self.ingest()['reason'], 'mapping_changed')
        self.assertEqual(checks, [True, False])
        self.assert_no_open()

    def test_peer_spec_changed_even_without_new_mapping_revision(self):
        from tools.crossex_exec.tests.test_ws_books import instrument
        peer = instrument('bybit')
        self.market.mapping[peer.market.key] = peer
        bundle = replace(self.bundle, peer_books={'bybit': self.bundle.books[0]},
                         peer_monos={'bybit': time.monotonic()}, peer_sources={'bybit': 'rest'},
                         peer_instruments={'bybit': peer})
        context = dict(w7_mode='live', w7_gen=1, funding=self.funding)
        values = self.eng.settings.read()['values']
        self.eng._w7_final_gate(context, bundle.books, values, bundle=bundle)
        self.market.mapping[peer.market.key] = replace(peer, tick='0.0001')
        with self.assertRaisesRegex(AdmissionError, 'mapping_changed'):
            self.eng._w7_final_gate(context, bundle.books, values, bundle=bundle)

    def test_taker_two_explicit_zero_fill_rejections_are_terminal(self):
        self.eng.executor.execute_pair.side_effect = lambda intents: [
            dict(order, state='REJECTED', filled='0') for order in intents]
        result = self.ingest()
        self.assertEqual(result['status'], 'rejected', result)
        self.assertEqual(self.store.get_pair(result['pair_id'])['state'], 'CLOSED')
        self.assertFalse(self.store.pairs(active=True))
        self.assertNotIn('opened_taker', self.eng.w7_diag_snapshot())

    def test_shadow_first_baseline_is_sqlite_read_only(self):
        with self.store.transaction():
            self.store.db.execute('DELETE FROM baseline_state')
        for mode, phase in [('shadow', 3), ('live', 2)]:
            self.eng.phase3_mode = phase
            before = self.store.db.total_changes
            result = self.ingest(mode)
            self.assertEqual(result['status'], 'shadow_qualified', result)
            self.assertEqual(self.store.db.total_changes, before)
            self.assertFalse(self.store.db.execute('SELECT 1 FROM baseline_state').fetchone())


    def test_shadow_and_nonlive_phases_never_write(self):
        for mode, phase in [('shadow', 3), ('live', 0), ('live', 1), ('live', 2)]:
            with self.subTest(mode=mode, phase=phase):
                self.eng.phase3_mode = phase
                self.mismatch()
                result = self.ingest(mode)
                self.assertEqual(result['status'], 'shadow_qualified', result)
                self.assert_no_open()
                self.accounts.ensure_opening_leverage.assert_not_called()
        self.assertEqual(self.eng.w7_diag_snapshot()['shadow_qualified_taker'], 4)

    def test_gate_snapshot_and_old_generation(self):
        self.eng.can_open = Mock(return_value=True)
        self.assertEqual(self.eng.publish_open_gate(), OpenGateSnapshot(True, 1, self.now))
        self.assertEqual(self.eng.bump_w7_generation(), 2)
        self.eng.can_open.side_effect = RuntimeError()
        self.assertEqual(self.eng.publish_open_gate(), OpenGateSnapshot(False, 2, self.now))
        for mode, gen in [('live', 1), ('off', 2)]:
            self.assertEqual(self.ingest(mode, gen), dict(status='rejected', reason='w7_mode_or_gen_invalid', pair_id=None))
        self.market.phase3_funding.assert_not_called()
        self.assert_no_open()

    def test_generation_changes_after_review(self):
        self.mismatch()
        review = self.eng._review_entry

        def change(*args, **kw):
            result = review(*args, **kw)
            self.eng.bump_w7_generation()
            return result

        self.eng._review_entry = change
        self.assertEqual(self.ingest()['status'], 'shadow_qualified')
        self.accounts.ensure_opening_leverage.assert_not_called()
        self.assert_no_open()

    def test_live_routes_persist_with_dry_executor(self):
        result = self.ingest()
        self.assertEqual(result['status'], 'shadow_opened', result)
        pair = self.store.get_pair(result['pair_id'])
        self.assertEqual(pair['state'], 'SHADOW')
        self.assertEqual(pair['w7_source'], 'sentinel')
        self.assertEqual(pair['source'], 'sentinel')
        self.assertEqual(pair['leg_routes'], dict.fromkeys(self.keys, 'rest'))
        self.assertNotIn('ws_epochs', pair)
        self.store.claim.assert_called_once()
        self.eng.executor.execute_pair.assert_called_once()
        self.eng.fetch_opening_books.assert_not_called()
        self.market.open_interest_payloads.assert_not_called()

    def test_dry_maker_is_shadow_opened(self):
        self.force_maker()
        result = self.ingest()
        self.assertEqual(result['status'], 'shadow_opened', result)
        self.assertEqual(self.store.get_pair(result['pair_id'])['state'], 'SHADOW')
        self.assertNotIn('opened_maker', self.eng.w7_diag_snapshot())

    def test_post_only_rejected_is_terminal(self):
        self.force_maker()
        self.eng.executor.execute_maker_open.return_value = dict(state='REJECTED', post_only_cancelled=True)
        self.eng._reconcile_maker_done = Mock()
        result = self.ingest()
        self.assertEqual((result['status'], result['reason']), ('rejected', 'post_only_rejected'))
        self.assertEqual(self.store.get_pair(result['pair_id'])['state'], 'CLOSED')
        self.assertNotIn('opened_maker', self.eng.w7_diag_snapshot())

    def force_maker(self):
        # Isolate the routing decision from the price thresholds for maker fallback.
        review = self.eng._review_entry

        def maker_review(*args, **kw):
            books, fill, evidence, _ = review(*args, **kw)
            quote = dict(fill, reservation={'maker_leg': 0, 'hedge_leg': 1},
                         maker_price='99', taker_fees=args[1])
            return books, quote, evidence, True

        self.eng._review_entry = maker_review
        config = self.eng.settings.read()
        config['values']['maker_ttl_seconds'] = 20
        self.eng.settings.read = Mock(return_value=config)

    def test_maker_shadow_and_persisted_routes(self):
        self.force_maker()
        manual = dict(manual_close_requested=True, manual_close_request_id='request',
                      manual_close_allow_close_position_api=True, exit_reason='manual_close')

        def ack(intent, **kwargs):
            self.assertTrue(self.eng._coordinator_lock._is_owned())
            current = self.store.get_pair(intent['pair_id'])
            self.store.pair(dict(current, **manual))
            return dict(intent, state='ACK')

        self.eng.executor.execute_maker_open.side_effect = ack
        self.assertEqual(self.ingest('shadow')['status'], 'shadow_qualified')
        self.assertEqual(self.eng.w7_diag_snapshot()['shadow_qualified_maker'], 1)
        self.assert_no_open()
        result = self.ingest()
        self.assertEqual(result['status'], 'opened', result)
        self.assertTrue(result['maker_entry'])
        pair = self.store.get_pair(result['pair_id'])
        self.assertEqual(pair['entry_mode'], 'maker_taker')
        self.assertEqual(pair['maker_phase'], 'RESTING')
        self.assertEqual(pair['expires_at'] - pair['opened_at'], 12)
        self.assertEqual({k: pair[k] for k in manual}, manual)
        self.assertEqual(pair['w7_source'], 'sentinel')
        self.assertEqual(pair['leg_routes'], dict.fromkeys(self.keys, 'rest'))
        self.assertNotIn('ws_epochs', pair)
        self.eng.executor.execute_maker_open.assert_called_once()
        self.eng.fetch_opening_books.assert_not_called()

    def test_shadow_stop_loss_cannot_halt_or_flatten(self):
        self.store.set_meta('account_equity_baseline', dict(crossex='100000000', bitget='100000000'))
        state = self.store.meta('state')
        self.eng.flatten_all = Mock()
        self.eng._check_review_risk = Mock(side_effect=AssertionError)
        for mode, phase in [('shadow', 3), ('live', 2), ('live', 3)]:
            self.eng.phase3_mode = phase
            before = self.store.db.total_changes
            self.assertEqual(self.ingest(mode)['reason'], 'runtime_loss_limit')
            self.assertEqual(self.store.db.total_changes, before)
            self.assertEqual(self.store.meta('state'), state)
        self.eng._check_review_risk.assert_not_called()
        self.eng.flatten_all.assert_not_called()
        self.assert_no_open()

    def test_stale_and_future_history_cold_fallback(self):
        fresh = dict(self.funding[0])
        self.eng.prewarmer = Mock()
        self.eng.prewarmer.funding.side_effect = lambda legs, now: [self.funding[0]] if legs[0] == self.legs[0] else []
        for age in (-1, 60, 90, 1800):
            self.funding[0]['history_captured_at'] = self.now - age
            self.assertEqual(self.ingest('shadow')['reason'], 'funding_unavailable')
        self.market.phase3_funding.side_effect = lambda legs, *a, **kw: [
            fresh if legs[0] == self.legs[0] else self.funding[1]]
        self.assertEqual(self.ingest('shadow')['status'], 'shadow_qualified')
        self.market.phase3_funding.assert_any_call([self.legs[0]], self.now, cache_only=True)
        self.assert_no_open()

    def test_old_cold_never_masks_new_adverse_rate(self):
        hot = dict(self.funding[0], rate='0.006', captured_at=self.now-5, history_captured_at=self.now-61)
        cold = self.funding[0]
        cold.update(rate='0.0001', captured_at=self.now-40)
        self.eng.prewarmer = Mock()
        self.eng.prewarmer.funding.return_value = [hot]
        with self.assertRaisesRegex(AdmissionError, 'funding_unavailable'):
            self.eng._w7_funding(self.legs[:1], self.now)
        hot['history_captured_at'] = self.now
        self.assertEqual(self.eng._w7_funding(self.legs[:1]), [hot])
        cold['captured_at'] = self.now
        self.assertEqual(self.eng._w7_funding(self.legs[:1]), [cold])
        self.eng.prewarmer.funding.side_effect = [ValueError(), [self.funding[1]]]
        self.market.phase3_funding.side_effect = [[cold], ValueError()]
        self.assertEqual(self.eng._w7_funding(self.legs), self.funding)

    def test_dual_clocks_and_mapping_release_rechecks(self):
        original = self.bundle
        for stamp in (None, 0, float('inf'), float('nan'), time.monotonic()+10, time.monotonic()-1.1):
            self.bundle = replace(original, recv_mono=(stamp, original.recv_mono[1]))
            self.assertEqual(self.ingest()['reason'], 'book_stale')
            self.bundle = replace(original, peer_books={'gate': original.books[0]}, peer_monos={'gate': stamp})
            self.assertEqual(self.ingest()['reason'], 'book_stale')
        self.bundle = replace(original, mapping_at=self.now-1)
        self.assertEqual(self.ingest()['reason'], 'mapping_changed')
        self.bundle = replace(original, leg_instruments=tuple(reversed(original.leg_instruments)))
        self.assertEqual(self.ingest()['reason'], 'mapping_changed')
        context = dict(w7_mode='live', w7_gen=1, funding=self.funding,
                       instruments=[i.dump() for i in original.leg_instruments])
        values = self.eng.settings.read()['values']
        def gate(bundle):
            self.eng._w7_final_gate(context, original.books, values, bundle=bundle)
        gate(original)
        with self.assertRaisesRegex(AdmissionError, 'book_stale'):
            gate(replace(original, recv_mono=()))
        with self.assertRaisesRegex(AdmissionError, 'mapping_changed'):
            gate(self.bundle)
        self.funding[1]['history_captured_at'] -= 60
        with self.assertRaisesRegex(AdmissionError, 'funding_unavailable'):
            gate(original)
        self.eng.set_w7_runtime(sentinel_mode='shadow', adopt_mode='off')
        with self.assertRaisesRegex(AdmissionError, 'open_gate_changed'):
            gate(original)
        self.assert_no_open()

    def test_post_leverage_stop_epoch_revoked(self):
        self.mismatch()
        result = self.ingest()
        self.eng._stop_epoch += 1
        self.assertEqual(self.resume(result, self.make_bundle())['reason'], 'open_gate_changed')
        self.accounts.check_instruments.assert_called_once()
        self.assert_no_open()

    def test_revoke_immediately_before_claim(self):
        build = self.eng._new_taker_pair

        def revoke(*args):
            pair = build(*args)
            self.eng.bump_w7_generation()
            return pair

        self.eng._new_taker_pair = revoke
        self.assertEqual(self.ingest()['reason'], 'open_gate_changed')
        self.assert_no_open()

    def test_expired_replacement_books_block_leverage_followup(self):
        self.mismatch()
        result = self.ingest()
        self.assertEqual(self.resume(result, self.make_bundle((1.1, 1.1)))['reason'], 'book_stale')
        self.accounts.ensure_opening_leverage.assert_called_once()
        self.assert_no_open()

    def test_unsupported_exchanges_and_covered_edge(self):
        for ex in ('aster', 'hyperliquid', 'lighter'):
            leg = replace(self.legs[0], market=replace(self.legs[0].market, exchange=ex))
            self.market.mapping[leg.market.key] = leg
            self.hint = replace(self.hint, buy_key=leg.market.key)
            self.assertEqual(self.ingest()['reason'], 'unsupported_exchange')
        self.hint = replace(self.hint, buy_key=self.keys[0])
        self.eng.ws_covered = lambda legs: True
        self.assertEqual(self.ingest()['reason'], 'ws_covered')
        self.assert_no_open()

    def test_bad_books_and_tick(self):
        for ages, reason in [((1.01, 1.01), 'book_stale'), ((0, .501), 'book_skew')]:
            self.bundle = self.make_bundle(ages)
            self.assertEqual(self.ingest()['reason'], reason)
        for books in [(), (None, None)]:
            self.bundle = replace(self.bundle, books=books)
            self.assertEqual(self.ingest()['reason'], 'book_stale')
        self.bundle = self.make_bundle()
        self.market.mapping[self.keys[0]] = replace(self.legs[0], tick='.2')
        self.assertEqual(self.ingest()['reason'], 'mapping_changed')
        self.legs = list(self.market.mapping.values())
        self.bundle = self.make_bundle()
        self.assertEqual(self.ingest()['reason'], 'tick_too_coarse')
        self.assert_no_open()

    def test_cache_only_and_funding_ttl(self):
        self.fast = None
        self.assertEqual(self.ingest()['reason'], 'oi_missing')
        self.market.open_interest_payloads.assert_not_called()
        self.funding[0]['captured_at'] -= 60
        self.assertEqual(self.ingest()['reason'], 'funding_unavailable')
        self.assertTrue(all(c.kwargs['cache_only'] for c in self.market.phase3_funding.call_args_list))
        self.assert_no_open()

    def test_all_deployment_caps(self):
        for name in DEPLOYMENT_CEILING_ENV:
            with self.subTest(name=name):
                self.eng.limits.deploy_ceilings = {name: 0}
                self.assertEqual(self.ingest()['reason'], 'deployment_cap_exceeded')
        self.assert_no_open()

    def test_leverage_refresh_and_review(self):
        self.mismatch()
        fresh = self.make_bundle()
        self.fast.prepare.return_value = fresh
        self.eng._review_entry = Mock(wraps=self.eng._review_entry)
        self.eng._open_maker_pair = Mock()
        self.eng._execute_taker_open = Mock(return_value=dict(id='test', state='OPENING'))
        self.accounts.ensure_opening_leverage.side_effect = lambda contracts, store, gate, **kw: self.assertTrue(gate())
        result = self.resume(self.ingest(), fresh)
        self.assertEqual(result['status'], 'opened', result)
        self.assertFalse(self.accounts.check_instruments.call_args.kwargs['allow_snapshot_cache'])
        self.fast.prepare.assert_not_called()
        calls = self.eng._review_entry.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[0].kwargs['sentinel_bundle'], self.bundle)
        self.assertIs(calls[1].kwargs['sentinel_bundle'], fresh)

    def test_leverage_missing_fast_io(self):
        self.mismatch()
        self.fast = None
        self.eng._cached_or_fetch_oi_payloads = Mock(return_value=oi_payloads(self.legs, self.now))
        self.assertEqual(self.ingest()['status'], 'needs_reprepare')
        self.accounts.ensure_opening_leverage.assert_called_once()
        self.assertTrue(self.eng._cached_or_fetch_oi_payloads.call_args.kwargs['cache_only'])
        self.assert_no_open()

    def test_generation_change_inside_leverage_callback(self):
        self.mismatch()

        def revoke(contracts, store, gate, **kw):
            self.eng.bump_w7_generation()
            self.assertFalse(gate())

        self.accounts.ensure_opening_leverage.side_effect = revoke
        self.assertEqual(self.ingest()['reason'], 'open_gate_changed')
        self.fast.prepare.assert_not_called()
        self.assert_no_open()

    def test_rest_only_peer_cannot_rescue_3v(self):
        legs = [three._inst(ex, 'JOE') for ex in ('binance', 'gate', 'bitget')]
        e = three.TestWave66BStrictFullCoverage3V()._build_3v_engine(mapping_insts=legs, peer_books={})
        e.ws_markets = {}
        now = three.NOW
        refs = dict(at=now - 10, mids=dict.fromkeys(('binance', 'gate', 'bitget'), '100'))
        books = [three._mid_book(ex, px, ts=now - .1)
                 for ex, px in [('binance', '100.20'), ('gate', '100.55')]]
        peer = three._book('bitget', '100.19', '100.21', ts=now - .1)
        bundle = replace(self.bundle, peer_books={'bitget': peer}, peer_sources={'bitget': 'rest'},
                         peer_instruments={'bitget': legs[2]}, peer_monos={'bitget': time.monotonic()})
        def collect_rest():
            return e._optw3_collect_ws_peers(
                'JOE', ('binance', 'gate'), ['bitget'], OpeningLimits(), now, {},
                books=books, ref_mids={'bitget': dec(100)}, sentinel_bundle=bundle)[0]

        self.assertIn('bitget', collect_rest())
        e.market.mapping[legs[2].market.key] = replace(legs[2], symbol='JOE-B')
        self.assertEqual(collect_rest(), {})
        e.market.mapping[legs[2].market.key] = legs[2]
        args = OpeningLimits(), legs[:2], books, refs, dec('30'), now
        with patch.dict(os.environ, CROSSEX_OPTW3_WS_PEER_REFRESH='live', CROSSEX_OPTW3_WS_SYNC_3V='live'):
            with self.assertRaises(AdmissionError):
                e._check_outlier(*args, sentinel_bundle=bundle)
            self.assertEqual(e._ws_optw3_diag['ws_sync:ws_sync_3v_rest_only'], 1)
            ws = replace(bundle, peer_sources={'bitget': 'ws'}, peer_monos={'bitget': time.monotonic()})
            with self.assertRaises(AdmissionError):
                e._check_outlier(*args, sentinel_bundle=ws)
            e.ws_session = 'current'
            e.ws_markets = {legs[2].market.key: legs[2]}
            token = dict(inst=legs[2], session='current', epoch=(legs[2].market.key, 1, 1),
                         received_at=peer.received_at, received_mono=ws.peer_monos['bitget'])
            ws = replace(ws, peer_tokens={'bitget': token})
            for status in ('inactive_book', 'book_epoch', 'unknown_market'):
                e.ws_books.hedge_stale_status = Mock(return_value=(status,))
                with self.assertRaises(AdmissionError):
                    e._check_outlier(*args, sentinel_bundle=ws)
            e.ws_books.hedge_stale_status = Mock(return_value=('fresh',))
            self.assertEqual(e._check_outlier(*args, sentinel_bundle=ws)['optw3_rule'], 'ws_sync_3v')
            for invalid in ({}, {'bitget': replace(legs[2], symbol='JOE-B')}):
                with self.assertRaises(AdmissionError):
                    e._check_outlier(*args, sentinel_bundle=replace(ws, peer_instruments=invalid))
            for stamp in (time.monotonic() - 5, float('nan'), 0, time.monotonic() + 10):
                stale = replace(ws, peer_monos={'bitget': stamp},
                                peer_tokens={'bitget': dict(token, received_mono=stamp)})
                with self.assertRaises(AdmissionError):
                    e._check_outlier(*args, sentinel_bundle=stale)
            with self.assertRaises(AdmissionError):
                e._check_outlier(*args, sentinel_bundle=replace(ws, peer_monos={'bitget': token['received_mono'] - .01}))
        self.assertEqual(refs['mids']['bitget'], '100')


if __name__ == '__main__':
    unittest.main()

"""Offline coordinator tests with SQLite, frozen FastIO books and the real opening review."""
import os
from dataclasses import replace
from pathlib import Path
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
        self.funding = [dict(row, captured_at=self.now) for row in self.market.funding(self.legs)]
        e._phase3_funding = Mock(return_value=self.funding)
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
        return FastBundle(books, ts, (1, 1), {}, {}, {}, True, 1, {})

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
        self.eng._phase3_funding.assert_not_called()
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
        self.assertEqual(result['status'], 'opened', result)
        pair = self.store.get_pair(result['pair_id'])
        self.assertEqual(pair['w7_source'], 'sentinel')
        self.assertEqual(pair['source'], 'sentinel')
        self.assertEqual(pair['leg_routes'], dict.fromkeys(self.keys, 'rest'))
        self.assertNotIn('ws_epochs', pair)
        self.store.claim.assert_called_once()
        self.eng.executor.execute_pair.assert_called_once()
        self.eng.fetch_opening_books.assert_not_called()
        self.market.open_interest_payloads.assert_not_called()

    def test_maker_shadow_and_persisted_routes(self):
        # Isolate the routing decision from the price thresholds for maker fallback.
        review = self.eng._review_entry

        def maker_review(*args, **kw):
            books, fill, evidence, _ = review(*args, **kw)
            quote = dict(fill, reservation={'maker_leg': 0, 'hedge_leg': 1},
                         maker_price='99', taker_fees=args[1])
            return books, quote, evidence, True

        self.eng._review_entry = maker_review
        self.assertEqual(self.ingest('shadow')['status'], 'shadow_qualified')
        self.assertEqual(self.eng.w7_diag_snapshot()['shadow_qualified_maker'], 1)
        self.assert_no_open()
        result = self.ingest()
        self.assertEqual(result['status'], 'opened', result)
        self.assertTrue(result['maker_entry'])
        pair = self.store.get_pair(result['pair_id'])
        self.assertEqual(pair['entry_mode'], 'maker_taker')
        self.assertEqual(pair['w7_source'], 'sentinel')
        self.assertEqual(pair['leg_routes'], dict.fromkeys(self.keys, 'rest'))
        self.assertNotIn('ws_epochs', pair)
        self.eng.executor.execute_maker_open.assert_called_once()
        self.eng.fetch_opening_books.assert_not_called()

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
        self.fast.prepare.return_value = self.make_bundle((1.1, 1.1))
        self.assertEqual(self.ingest()['reason'], 'book_stale')
        self.accounts.ensure_opening_leverage.assert_called_once()
        self.fast.prepare.assert_called_once()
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
        self.assertEqual(self.ingest()['reason'], 'tick_too_coarse')
        self.assert_no_open()

    def test_cache_only_and_funding_ttl(self):
        self.fast = None
        self.assertEqual(self.ingest()['reason'], 'oi_missing')
        self.market.open_interest_payloads.assert_not_called()
        self.funding[0]['captured_at'] -= 60
        self.assertEqual(self.ingest()['reason'], 'funding_unknown_or_near')
        self.assertTrue(all(c.kwargs['cache_only'] for c in self.eng._phase3_funding.call_args_list))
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
        result = self.ingest()
        self.assertEqual(result['status'], 'opened', result)
        self.assertFalse(self.accounts.check_instruments.call_args.kwargs['allow_snapshot_cache'])
        self.fast.prepare.assert_called_once()
        calls = self.eng._review_entry.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[0].kwargs['sentinel_bundle'], self.bundle)
        self.assertIs(calls[1].kwargs['sentinel_bundle'], fresh)

    def test_leverage_missing_fast_io(self):
        self.mismatch()
        self.fast = None
        self.eng._cached_or_fetch_oi_payloads = Mock(return_value=oi_payloads(self.legs, self.now))
        self.assertEqual(self.ingest()['reason'], 'book_stale')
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
        bundle = replace(self.bundle, peer_books={'bitget': peer}, peer_sources={'bitget': 'rest'})
        args = OpeningLimits(), legs[:2], books, refs, dec('30'), now
        with patch.dict(os.environ, CROSSEX_OPTW3_WS_PEER_REFRESH='live', CROSSEX_OPTW3_WS_SYNC_3V='live'):
            with self.assertRaises(AdmissionError):
                e._check_outlier(*args, sentinel_bundle=bundle)
            self.assertEqual(e._ws_optw3_diag['ws_sync:ws_sync_3v_rest_only'], 1)
            ws = replace(bundle, peer_sources={'bitget': 'ws'})
            self.assertEqual(e._check_outlier(*args, sentinel_bundle=ws)['optw3_rule'], 'ws_sync_3v')
        self.assertEqual(refs['mids']['bitget'], '100')


if __name__ == '__main__':
    unittest.main()

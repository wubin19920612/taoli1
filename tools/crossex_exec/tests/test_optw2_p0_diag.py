"""Offline coverage for the in-memory WS and Maker diagnostics."""
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec import maker
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.engine import Engine, _inc_bounded
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store
from tools.crossex_exec.ws_books import WsBooks
from tools.fill_sim.core import Book, Market, Spec, dec


NOW = 190800


def quote_inputs():
    instruments = [
        Instrument(Market(ex, 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '.001', '.001', '10', '1', '10000'),
                   f'{ex.upper()}_FUTURE_ETH_USDT', '.01', category='crypto')
        for ex in ('binance', 'bitget')
    ]
    values = {key: spec['default'] for key, spec in SCHEMA.items()}
    values.update(maker_enabled=1, watch_window_seconds=0, min_excess_bps=5, min_target_net_bps=5)
    return dict(
        instruments=instruments, books=[Book([['100', '10']], [['100.01', '10']], NOW, NOW),
                                        Book([['101', '10']], [['101.01', '10']], NOW, NOW)],
        taker_fees=['.0002', '.0003'], maker_fees={i.market.key: '0' for i in instruments},
        funding=[dict(rate='0', history_ok=True, captured_at=NOW, interval=28800,
                      next=NOW + 3600, max_abs_24h='0') for _ in instruments],
        turnovers=[2000000, 2000000], baseline_bps=0, values=values, available_usd=300,
        leg_cap_usd=150, open_interests=[
            dict(usd=1000000, unit_verified=True, at=NOW, market_key=i.market.key) for i in instruments],
        now=NOW,
    )


class BookDiagnostics(unittest.TestCase):
    def test_stale_subreasons(self):
        inst, other = quote_inputs()['instruments']
        books = WsBooks([])
        view = SimpleNamespace(shard_epoch=2, slot_epoch=3)
        state = SimpleNamespace(view=view, ack=True)
        feed = SimpleNamespace(states={inst.market.raw_symbol: state})
        shard = SimpleNamespace(active=feed, epoch=2)
        slot = SimpleNamespace(enabled=True, inst=inst, epoch=3)
        books._index[inst.market.key] = shard, slot
        self.assertEqual(books.diagnose_book_stale(other, NOW), 'unknown_market')
        slot.enabled = False
        self.assertEqual(books.diagnose_book_stale(inst, NOW), 'inactive_book')
        slot.enabled = True
        state.ack = False
        self.assertEqual(books.diagnose_book_stale(inst, NOW), 'book_epoch')
        state.ack = True
        for local, exchange, rx, expected in (
                (-1, 0, 0, 'future_ts'), (0, -1, 0, 'future_ts'),
                (1, 2, 0, 'exchange_ts_lag'), (2, 2, 1, 'contract_quiet'),
                (2, 2, 2, 'feed_quiet_or_local_stall'), (1, 1, 2, 'fresh')):
            with self.subTest(expected=expected), patch('tools.crossex_exec.ws_books.time.monotonic', return_value=10):
                view.received_at, view.exchange_at, feed.last_rx = NOW - local, NOW - exchange, 10 - rx
                self.assertEqual(books.diagnose_book_stale(inst, NOW), expected)


class MakerDiagnostics(unittest.TestCase):
    def result(self, args, diag=None):
        try:
            return maker.quote_maker(**args, _leg_diag=diag)
        except ValueError as error:
            return type(error), error.args, vars(error)

    def assert_reasons(self, args, expected):
        for flag in ('0', '1'):
            with self.subTest(flag=flag, expected=expected), patch.dict(os.environ, CROSSEX_OPTW_P4A_FAST_PATH=flag):
                diag = Counter()
                self.assertEqual(self.result(args, diag), self.result(args))
                self.assertEqual(sum(diag.values()), 2)
                self.assertEqual(diag, expected)

    def test_quotes_and_missing_fee(self):
        args = quote_inputs()
        self.assert_reasons(args, {'quoted': 2})
        del args['maker_fees'][args['instruments'][1].market.key]
        self.assert_reasons(args, {'quoted': 1, 'fee_missing': 1})

    def test_top_skip_reasons(self):
        for carry, excess, required, expected in (
                (10, 20, 30, 'top_skip_funding'),
                (0, 8, 10, 'top_skip_target'),
                (0, 20, 30, 'top_skip_net')):
            args = quote_inputs()
            if expected == 'top_skip_net':
                args['values']['min_excess_bps'] = 30
            edge = tuple(map(dec, (0, carry, excess, required)))
            with patch.object(maker, '_reserved_edge', return_value=edge):
                self.assert_reasons(args, {expected: 2})

    def test_deepest_sizing_rejection(self):
        for reason, quantity in (('hedge_depth', '.13'), ('min_reduce_qty', '.1'),
                                 ('oi_budget', '.12'), ('notional_cap', '.2')):
            args = quote_inputs()
            del args['maker_fees'][args['instruments'][1].market.key]
            if reason == 'hedge_depth':
                args['books'][1] = Book([['101', '.25']], [['101.01', '10']], NOW, NOW)
            if reason == 'oi_budget':
                args['values']['oi_fraction'] = .01
                for oi in args['open_interests']:
                    oi['usd'] = 1100

            def probe(*_args, edge_check, **_kwargs):
                q = dec(quantity)
                for filled in (q, q / 2, q):
                    self.assertFalse(edge_check(q, [None, dict(qty=filled, deepest='101')], None))
                return {'quantity': quantity}

            with patch.object(maker, 'size_plan', side_effect=probe):
                self.assert_reasons(args, {reason: 1, 'fee_missing': 1})

    def test_adverse_buckets_on_both_sides(self):
        for side in (0, 1):
            reserve = dict(hedge_leg=side, hedge_limit_price='100')
            key = 'bids' if side else 'asks'
            for bps, expected in ((0, 'within_limit'), (2, 'breach_le_2bps'), (4, 'breach_2_4bps'),
                                  (6, 'breach_4_6bps'), (10, 'breach_6_10bps'), (11, 'breach_gt_10bps')):
                with self.subTest(side=side, bps=bps):
                    price = dec(100) + dec(bps) * dec('.01') * (-1 if side else 1)
                    book = {key: [[str(price), '1']]}
                    self.assertEqual(maker.diagnose_resting_hedge_adverse(reserve, book, 1), expected)
                    self.assertEqual(maker.diagnose_resting_hedge_adverse(reserve, book, 2), 'insufficient_qty')
            self.assertEqual(maker.diagnose_resting_hedge_adverse(reserve, {key: [['0', '1']]}, 1), 'book_invalid')


class EngineDiagnostics(unittest.TestCase):
    def setUp(self):
        self.args = quote_inputs()
        self.instruments = self.args['instruments']
        self.now = NOW
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        store = Store(':memory:')
        self.stack.callback(store.close)
        mapping = {i.market.key: i for i in self.instruments}
        self.engine = Engine(store, SimpleNamespace(mapping=mapping), Mock(cross=None, bitget=None),
                             config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: self.now)
        self.stack.callback(self.engine.close)
        self.config = dict(version=1, values=self.args['values'])
        self.hook(self.engine.settings, 'read', self.config)
        self.stack.enter_context(patch.dict(os.environ, CROSSEX_OPTW_REJECT_PREFLIGHT='0',
                                           CROSSEX_OPTW_P4A_FAST_PATH='0'))

    def hook(self, obj, name, value=None, *, fail=None):
        return self.stack.enter_context(patch.object(obj, name, return_value=value, side_effect=fail))

    def review(self, *, fees=None, outlier=None, stale=False):
        engine, args = self.engine, self.args
        engine.phase3_mode = 1
        engine.ws_markets = engine.market.mapping
        self.hook(engine, 'ws_covered', True)
        self.hook(engine, '_ws_legs', self.instruments)
        self.hook(engine, '_require_pair_baseline', 0)
        self.hook(engine.opening_limits, 'restricted', Mock(book_age_seconds=1))
        engine.prewarmer = SimpleNamespace(prioritize=Mock(), close=Mock())
        token = SimpleNamespace(epochs=())
        self.hook(engine, '_ws_snapshot', (True, token), fail=AdmissionError('book_stale') if stale else None)
        if stale:
            engine.ws_books = SimpleNamespace(diagnose_book_stale=Mock(side_effect=['fresh', 'contract_quiet']),
                                               close=Mock())
        self.hook(engine, 'fees_for', args['taker_fees'])
        self.hook(engine.accounts, 'check_instruments')
        self.hook(engine, '_phase3_funding', args['funding'])
        self.hook(engine, 'check_cached_volumes', args['turnovers'])
        self.hook(engine, '_require_current_mapping')
        self.hook(engine, 'maker_fees_for', args['maker_fees'] if fees is None else fees)
        self.hook(engine, 'reference_snapshot')
        self.hook(engine, '_check_outlier', {}, fail=outlier)
        failure = ValueError('review_rejected')
        failure.maker_context = args['books'], 0, args['open_interests'], args['available_usd']
        self.hook(engine, 'opening_review', fail=failure)
        candidate = SimpleNamespace(buy_key=self.instruments[0].market.key, sell_key=self.instruments[1].market.key,
                                    token=token, first_seen_at=NOW, received_at=NOW)
        engine._review_claimed({}, NOW, candidate=candidate)
        return engine.ws_diag_metrics()

    def test_review_fee_missing(self):
        self.assertEqual(self.review(fees={})['funnel'],
                         dict(reviewed=1, fee_ready=1, taker_evaluated=1, maker_fallback_entered=1,
                              maker_fee_missing=1))

    def test_review_outlier(self):
        metrics = self.review(outlier=AdmissionError('outlier'))
        self.assertEqual(metrics['funnel']['maker_outlier_rejected'], 1)
        self.assertEqual(metrics['funnel']['maker_quoted'], 1)
        self.assertEqual(metrics['maker_leg_rejects'], {'quoted': 2})
        self.assertNotIn('maker_qualified', metrics['funnel'])

    def test_review_qualified(self):
        self.assertEqual(self.review()['funnel']['maker_qualified'], 1)

    def test_review_stale_picks_first_nonfresh_leg(self):
        self.assertEqual(self.review(stale=True)['stale_subreasons'], {'review:contract_quiet': 1})

    def test_release_resting_cancel_and_fill(self):
        e, a = self.engine, self.args
        quote = maker.quote_maker(**a)
        quote['taker_fees'] = a['taker_fees']
        for name in ('_check_instrument_cooldowns', '_check_watch_epoch', 'check_send_config',
                     'check_cached_volumes', 'check_order'):
            self.hook(e, name)
        self.hook(e, 'can_open', True)
        self.hook(e, '_can_open', True)
        self.hook(e.executor, 'prepare')
        self.hook(e.executor, 'adapter', Mock())
        self.hook(e, 'new_intent', dict(cid='maker'))
        self.hook(e, '_maker_release', fail=ValueError('maker_hedge_book_stale'))

        def unsent(order, authorize_send):
            release = authorize_send(order)
            with self.assertRaisesRegex(ValueError, '^maker_hedge_book_stale$'):
                release()
            return dict(state='UNSENT')

        open_args = ('trigger', 'ETH', self.instruments, a['books'], quote, a['funding'],
                     a['turnovers'], {}, self.config)
        with patch.object(e.executor, 'execute_maker_open', side_effect=unsent):
            self.assertEqual(e._open_maker_pair(*open_args)['state'], 'SKIPPED')
        with patch.object(e.executor, 'execute_maker_open', return_value=dict(state='ACK')):
            pair = e._open_maker_pair(*open_args)
        self.assertNotIn('resting_started_at', e.store.get_pair(pair['id']))
        self.now += .5
        row = dict(state='TERMINAL', filled=quote['quantity'], cid='maker')
        e._cancel_maker(pair, row, 'maker_ttl')
        e._cancel_maker(pair, row, 'maker_ttl')
        self.hook(e.executor, 'order', row)
        self.hook(e.executor, 'poll_order_once', row)
        self.hook(e, '_maker_stopped', True)
        e._step_maker_impl(pair)
        metrics = e.ws_diag_metrics()
        self.assertEqual(metrics['funnel'], dict(maker_release_rejected=1, maker_resting=1,
                                                maker_filled=1, maker_reduced=1))
        self.assertEqual(metrics['maker_lifecycle'], dict(
            unsent_reasons={'release:maker_hedge_book_stale': 1}, cancel_reasons={'maker_ttl': 1},
            resting_dwell_ms=dict(count=1, p50_ms=500, p95_ms=500, max_ms=500)))

    def test_resting_checks_reuse_fetched_book(self):
        e = self.engine
        e.ws_books = SimpleNamespace(bus=Mock(), diagnose_book_stale=Mock(return_value='contract_quiet'),
                                     close=Mock())
        pair = dict(id='p', maker_phase='RESTING', maker_cid='m',
                    instruments=[i.dump() for i in self.instruments],
                    maker_reservation=dict(maker_leg=0, hedge_leg=1, quantity='1', hedge_limit_price='100'),
                    fill=dict(min_hedgeable_qty='.01'), config_at_open=self.config)
        self.hook(e.executor, 'order', dict(filled='0'))
        cancel = self.hook(e, '_cancel_maker')
        fetch = self.hook(e, 'fetch_opening_books')
        for sub, book, fault in (
                ('exchange_ts_lag', Book([['100', '2']], [['101', '2']], NOW, NOW-2), False),
                ('contract_quiet', Book([['100', '2']], [['101', '2']], NOW-2, NOW-2), False),
                ('breach_2_4bps', Book([['99.97', '2']], [['101', '2']], NOW, NOW), False),
                ('hedge_fault_recovered', Book([['100', '2']], [['101', '2']], NOW, NOW), True)):
            with self.subTest(sub=sub):
                fetch.reset_mock()
                fetch.return_value = [book]
                e.ws_books.bus.hedge_fault.return_value = fault
                e._step_maker_impl(deepcopy(pair), urgent=True)
                fetch.assert_called_once()
        mismatch = dict(pair, hedge_ws_epoch=(), hedge_ws_session='old')
        e.ws_session = 'new'
        fetch.reset_mock()
        e._step_maker_impl(mismatch, urgent=True)
        fetch.assert_not_called()
        self.assertEqual(cancel.call_count, 5)
        metrics = e.ws_diag_metrics()
        self.assertEqual(metrics['stale_subreasons'], {'maker_hedge:exchange_ts_lag': 1,
            'maker_hedge:contract_quiet': 1, 'maker_hedge:ws_session_or_phase3_mismatch': 1})
        self.assertEqual(metrics['maker_lifecycle']['adverse_subreasons'],
                         {'breach_2_4bps': 1, 'hedge_fault_recovered': 1})

    def test_counter_overflow(self):
        counter = self.engine._ws_maker_unsent_reasons
        for n in range(40):
            _inc_bounded(counter, f'reason:{n}')
        _inc_bounded(counter, 'reason:0')
        self.assertEqual((len(counter), counter['other'], counter['reason:0'], sum(counter.values())),
                         (32, 9, 2, 41))


if __name__ == '__main__':
    unittest.main()


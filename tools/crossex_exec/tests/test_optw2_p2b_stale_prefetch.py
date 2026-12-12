"""Offline checks for the resting hedge REST shadow prefetch."""
from dataclasses import replace
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec.engine import Engine, stale_prefetch_mode
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store
from tools.crossex_exec.ws_books import BookView, WsBooks
from tools.fill_sim.core import Book, Market, Spec


NOW = 1024.0
MODE = 'CROSSEX_OPTW2_STALE_PREFETCH_MODE'
BIDS, ASKS = (('101', '10'),), (('102', '10'),)


def instrument(exchange):
    return Instrument(Market(exchange, 'future', 'ETHUSDT'),
                      Spec('ETH', 'USDT', '1', '.001', '.001', '5', '1', '10000'),
                      f'{exchange.upper()}_FUTURE_ETH_USDT', '.01', category='crypto')


def attach_view(books, inst):
    shard, slot = books._index[inst.market.key]
    view = BookView(BIDS, ASKS, NOW, NOW, shard.epoch, slot.epoch)
    state = slot.new_state()
    state.ack, state.view = True, view
    shard.active = SimpleNamespace(states={inst.market.raw_symbol: state}, last_rx=time.monotonic())
    return shard, slot, state


class BookAgeSnapshotTests(unittest.TestCase):
    def test_requires_current_acknowledged_view(self):
        inst, other = instrument('binance'), instrument('bitget')
        books = WsBooks([inst])
        self.assertIsNone(books.book_age_snapshot(other, NOW))
        self.assertIsNone(books.book_age_snapshot(inst, NOW))
        shard, slot, state = attach_view(books, inst)
        self.assertIsNone(books.book_age_snapshot(replace(inst, tick='.02'), NOW))
        slot.enabled = False
        self.assertIsNone(books.book_age_snapshot(inst, NOW))
        slot.enabled = True
        view = replace(state.view, received_at=NOW - .25, exchange_at=NOW - 1.25)
        for invalid in (None, replace(view, slot_epoch=slot.epoch + 1),
                        replace(view, shard_epoch=shard.epoch + 1)):
            state.view = invalid
            self.assertIsNone(books.book_age_snapshot(inst, NOW))
        state.view, state.ack = view, False
        self.assertIsNone(books.book_age_snapshot(inst, NOW))
        state.ack = True
        self.assertEqual(books.book_age_snapshot(inst, NOW), (.25, 1.25))
        self.assertIs(state.view, view)


class ShadowPrefetchTests(unittest.TestCase):
    def setUp(self):
        self.enter_patch(patch.dict(os.environ, {}, clear=True))
        self.hedge = instrument('binance')
        legs = [instrument('bitget'), self.hedge]
        store = Store(':memory:')
        self.addCleanup(store.close)
        mapping = {inst.market.key: inst for inst in legs}
        self.e = Engine(store, SimpleNamespace(mapping=mapping), Mock(cross=None, bitget=None),
                        config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        self.addCleanup(self.e.close)
        self.books = WsBooks([self.hedge])
        _, _, self.state = attach_view(self.books, self.hedge)
        self.e.phase3_mode = 3
        self.e.ws_markets = mapping
        self.e.ws_books = self.books
        values = {key: rule['default'] for key, rule in SCHEMA.items()}
        values['max_book_age_seconds'] = 1
        self.pair = dict(id='maker-pair', maker_phase='RESTING', maker_cid='m', M_seen='0',
                         instruments=[inst.dump() for inst in legs],
                         config_at_open=dict(values=values),
                         fill=dict(min_hedgeable_qty='.1'), funding=[dict(next=NOW + 10000)] * 2,
                         expires_at=NOW + 100, last_poll_at=NOW, last_hedge_book_at=NOW - 1,
                         maker_reservation=dict(maker_leg=0, hedge_leg=1, quantity='1',
                                                hedge_limit_price='100'))
        self.row = dict(cid='m', state='ACK', filled='0')
        self.enter_patch(patch.object(self.e.executor, 'order', return_value=self.row))
        self.adapter = self.enter_patch(patch.object(self.e.executor, 'adapter')).return_value
        self.enter_patch(patch.object(self.e.store, 'pair'))
        self.enter_patch(patch.object(self.e, '_maker_risk_breached', return_value=False))
        self.enter_patch(patch.object(self.e, '_maker_stopped', return_value=False))
        self.fetch = self.enter_patch(patch.object(self.e, 'fetch_opening_books', return_value=[self.rest_book()]))
        self.pool = self.e._cold_prefetch_pool
        self.futures = []
        self.submit = self.enter_patch(patch.object(self.pool, 'submit', side_effect=self.submit_recorded))

    def enter_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def set_age(self, local, exchange=None):
        self.state.view = replace(self.state.view, received_at=NOW - local,
                                  exchange_at=NOW - (local if exchange is None else exchange))

    def rest_book(self, bid='101', local_age=0, exchange_age=0):
        return Book([[bid, '10']], ASKS, NOW - local_age, NOW - exchange_age)

    def submit_recorded(self, *args):
        future = type(self.pool).submit(self.pool, *args)
        self.futures.append(future)
        return future

    def diagnostics(self):
        return self.e.ws_diag_metrics()['stale_prefetch']

    def test_default_off_and_invalid_modes(self):
        self.set_age(.65)
        self.assertEqual(stale_prefetch_mode(), 'off')
        self.e._step_maker(self.pair)
        for invalid in ('live', 'foo'):
            with self.subTest(invalid=invalid), patch.dict(os.environ, {MODE: invalid}):
                with self.assertRaisesRegex(ValueError, '^invalid_stale_prefetch_mode$'):
                    stale_prefetch_mode()
                self.e._step_maker(self.pair)
        self.submit.assert_not_called()
        self.fetch.assert_not_called()
        self.assertNotIn('stale_prefetch', self.e.ws_diag_metrics())
        self.assertEqual(self.pair['maker_phase'], 'RESTING')

    def test_window_nonblocking_and_limits(self):
        os.environ[MODE] = 'shadow'
        self.set_age(.4)
        self.e._step_maker(self.pair)
        self.submit.assert_not_called()
        self.set_age(.4, .65)
        started = threading.Event()

        def slow_fetch(*args, **kwargs):
            started.set()
            time.sleep(.25)
            return [self.rest_book()]

        self.fetch.side_effect = slow_fetch
        before = time.perf_counter()
        self.e._step_maker(self.pair)
        self.assertLess(time.perf_counter() - before, .05)
        self.assertTrue(started.wait(1))
        self.assertFalse(self.futures[0].done())
        self.assertTrue(self.e._coordinator_lock.acquire(blocking=False))
        self.e._coordinator_lock.release()
        self.e._step_maker(self.pair)
        self.e._step_maker(dict(self.pair, id='another-pair'))
        self.futures[0].result(timeout=1)
        self.e._step_maker(self.pair)
        self.submit.assert_called_once()
        self.fetch.assert_called_once_with([self.hedge], timeout_seconds=.5)
        self.assertEqual(self.diagnostics()['counts'], dict(triggered=1, skipped_inflight=2,
                                                            skipped_cooldown=1, rest_fresh_ok=1))

    def test_public_step_releases_coordinator_before_submit(self):
        os.environ[MODE] = 'shadow'
        self.set_age(.65)
        self.e._coordinator_lock = threading.Lock()

        def check_submit(*args):
            self.assertTrue(self.e._coordinator_lock.acquire(blocking=False))
            self.e._coordinator_lock.release()
            return self.submit_recorded(*args)

        self.submit.side_effect = check_submit
        with patch.object(self.e, 'active_maker_pair', return_value=self.pair):
            self.assertTrue(self.e.step_maker())
        self.futures[0].result(timeout=1)
        self.assertEqual(self.diagnostics()['counts'], dict(triggered=1, rest_fresh_ok=1))

    def test_rest_comparison_classes_and_submit_error(self):
        os.environ[MODE] = 'shadow'
        self.set_age(.65)
        expected = {}
        for reason, book in (('rest_fresh_ok', self.rest_book()),
                             ('rest_fresh_adverse', self.rest_book(bid='99')),
                             ('rest_stale', self.rest_book(exchange_age=1.01)),
                             ('rest_error', None)):
            with self.subTest(reason=reason):
                self.fetch.return_value = [book]
                self.fetch.side_effect = OSError('offline') if book is None else None
                self.e._step_maker(dict(self.pair, id=reason))
                self.futures[-1].result(timeout=1)
                expected[reason] = 1
        self.pool.shutdown(wait=True)
        self.assertEqual(self.e._stale_prefetch_inflight, {})
        self.e._step_maker(dict(self.pair, id='closed-pool'))
        self.assertEqual(self.diagnostics()['counts'], dict(expected, triggered=4, submit_error=1))
        self.assertEqual(self.diagnostics()['latency_ms']['count'], 3)
        self.assertEqual(self.e._ws_stale_prefetch_ms.maxlen, 64)

    def test_fresh_rest_cannot_extend_either_ws_timestamp_or_clear_fault(self):
        os.environ[MODE] = 'shadow'
        self.set_age(.65)
        self.e._step_maker(self.pair)
        self.futures[0].result(timeout=1)
        self.assertEqual(self.diagnostics()['counts']['rest_fresh_ok'], 1)
        for local_age, exchange_age in ((1.01, .65), (.65, 1.01)):
            with self.subTest(local_age=local_age, exchange_age=exchange_age):
                pair = dict(self.pair, last_hedge_book_at=NOW - 1)
                self.set_age(local_age, exchange_age)
                self.e._step_maker(pair)
                self.assertEqual(pair['cancel_reason'], 'maker_hedge_book_stale')
                self.adapter.cancel.assert_called_with(self.row)
        self.set_age(.65)
        key = self.hedge.market.key
        self.books.bus.register_hedge(key)
        self.books.bus.invalidate([key])
        self.e._step_maker(self.pair)
        self.assertEqual(self.pair['cancel_reason'], 'maker_adverse_book')
        self.assertTrue(self.books.bus.hedge_fault(key))
        self.assertEqual(self.adapter.cancel.call_count, 3)
        self.fetch.assert_called_once()


if __name__ == '__main__':
    unittest.main()

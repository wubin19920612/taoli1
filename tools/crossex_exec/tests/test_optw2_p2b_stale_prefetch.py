"""Offline checks for the resting hedge REST shadow prefetch."""
from dataclasses import replace
from decimal import Decimal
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
        self.enter_patch(patch.object(self.e, '_runtime_current', return_value=True))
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
        with patch.dict(os.environ, {MODE: 'live'}):
            self.assertEqual(stale_prefetch_mode(), 'live')
        for invalid in ('foo', 'auto'):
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


class HedgeStaleStatusAndFaultFlagsTests(unittest.TestCase):
    def test_hedge_stale_status_classifies_all_cases_atomically(self):
        inst, other = instrument('binance'), instrument('bitget')
        books = WsBooks([inst])
        self.assertEqual(books.hedge_stale_status(other, NOW, 1.0)[0], 'unknown_market')
        self.assertEqual(books.hedge_stale_status(inst, NOW, 1.0)[0], 'inactive_book')
        self.assertEqual(books.hedge_stale_status(inst, NOW, 0.0)[0], 'invalid_book_limits')
        shard, slot, state = attach_view(books, inst)
        expected = (inst.market.key, shard.epoch, slot.epoch)
        self.assertEqual(books.hedge_stale_status(inst, NOW, 1.0, expected)[0], 'fresh')
        self.assertEqual(
            books.hedge_stale_status(inst, NOW, 1.0, (inst.market.key, shard.epoch, slot.epoch + 1))[0],
            'book_epoch',
        )
        state.view = replace(state.view, received_at=NOW + 0.1, exchange_at=NOW)
        self.assertEqual(books.hedge_stale_status(inst, NOW, 1.0, expected)[0], 'future_ts')
        state.view = replace(state.view, received_at=NOW - 0.2, exchange_at=NOW - 1.2)
        shard.active.last_rx = time.monotonic()
        self.assertEqual(books.hedge_stale_status(inst, NOW, 1.0, expected)[0], 'exchange_ts_lag')
        state.view = replace(state.view, received_at=NOW - 1.2, exchange_at=NOW - 1.2)
        shard.active.last_rx = time.monotonic()
        self.assertEqual(books.hedge_stale_status(inst, NOW, 1.0, expected)[0], 'contract_quiet')
        shard.active.last_rx = time.monotonic() - 2.0
        self.assertEqual(books.hedge_stale_status(inst, NOW, 1.0, expected)[0], 'feed_quiet_or_local_stall')
        state.view = replace(state.view, received_at=NOW - 0.2, exchange_at=NOW - 1.2)
        self.assertEqual(books.hedge_stale_status(inst, NOW, 1.0, expected)[0], 'feed_quiet_or_local_stall')
        # Decimal now works cleanly; NaN timestamp must never fall through to contract_quiet.
        shard.active.last_rx = time.monotonic()
        self.assertEqual(books.hedge_stale_status(inst, Decimal(str(NOW)), 1.0, expected)[0], 'exchange_ts_lag')
        state.view = replace(state.view, received_at=float('nan'), exchange_at=NOW)
        self.assertEqual(books.hedge_stale_status(inst, NOW, 1.0, expected)[0], 'future_ts')

    def test_trigger_bus_distinguishes_integrity_and_adverse_faults(self):
        inst = instrument('binance')
        books = WsBooks([inst])
        _, _, state = attach_view(books, inst)
        key = inst.market.key
        books.bus.register_hedge(key, 'sell', max_age=1.0, limit_price='100', remaining_qty='1')
        self.assertEqual(books.bus.hedge_fault_flags(key), (False, False))
        # Adverse WS update sets adverse flag only.
        prev = replace(state.view, bids=((Decimal('101'), Decimal('10')),),
                       asks=((Decimal('102'), Decimal('10')),))
        adverse = replace(prev, bids=((Decimal('99'), Decimal('10')),),
                          received_at=time.time(), exchange_at=time.time())
        books.bus.check_top(key, prev, adverse, time.time())
        self.assertTrue(books.bus.hedge_fault(key))
        self.assertEqual(books.bus.hedge_fault_flags(key), (False, True))
        # Re-registering same key keeps latched flags.
        books.bus.register_hedge(key, 'sell', max_age=1.0, limit_price='100', remaining_qty='0.5')
        self.assertEqual(books.bus.hedge_fault_flags(key), (False, True))
        # Invalidate latches integrity fault as well.
        books.bus.invalidate((key,))
        self.assertEqual(books.bus.hedge_fault_flags(key), (True, True))
        # Mismatched key must NOT disturb active hedge B and must fail closed as (True, False).
        other_key = instrument('okx').market.key
        self.assertEqual(books.bus.unregister_hedge_snapshot(other_key), (True, False))
        self.assertEqual(books.bus._hedge_key, key)
        self.assertEqual(books.bus.hedge_fault_flags(key), (True, True))
        # Atomic unregister_hedge_snapshot returns both flags and clears bus under one lock.
        self.assertEqual(books.bus.unregister_hedge_snapshot(key), (True, True))
        self.assertIsNone(books.bus._hedge_key)
        self.assertEqual(books.bus.hedge_fault_flags(key), (False, False))


class LivePrefetchTests(unittest.TestCase):
    def setUp(self):
        self.enter_patch(patch.dict(os.environ, {MODE: 'live'}, clear=True))
        self.now = NOW
        self.mono = 5000.0
        self.hedge = instrument('binance')
        self.maker_inst = instrument('bitget')
        self.legs = [self.maker_inst, self.hedge]
        store = Store(':memory:')
        self.addCleanup(store.close)
        mapping = {inst.market.key: inst for inst in self.legs}
        self.e = Engine(store, SimpleNamespace(mapping=mapping), Mock(cross=None, bitget=None),
                        config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: self.now)
        self.addCleanup(self.e.close)
        self.books = WsBooks([self.hedge])
        self.shard, self.slot, self.state = attach_view(self.books, self.hedge)
        self.shard.active.last_rx = self.mono
        self.e.phase3_mode = 3
        self.e.risk = 'RUN'
        self.e.ws_session = 7
        self.e.phase3_version = 1
        self.e.ws_markets = mapping
        self.e.ws_books = self.books
        values = {key: rule['default'] for key, rule in SCHEMA.items()}
        values['max_book_age_seconds'] = 1
        self.hedge_epoch = (self.hedge.market.key, self.shard.epoch, self.slot.epoch)
        self.pair = dict(
            id='live-pair', base='ETH', maker_phase='RESTING', maker_cid='m1', M_seen='0',
            M_final='0', H_filled='0', hedge_attempts=0,
            instruments=[inst.dump() for inst in self.legs],
            config_at_open=dict(values=values),
            baseline_at_open='0',
            watch_pause_epoch=[0, 0],
            ws_session=7, phase3_version=1,
            hedge_ws_epoch=self.hedge_epoch, hedge_ws_session=7,
            last_books=[Book(BIDS, ASKS, NOW, NOW).to_dict(), Book(BIDS, ASKS, NOW, NOW).to_dict()],
            fill=dict(min_hedgeable_qty='.1', taker_fees=['.0005', '.0005'],
                      buy=dict(vwap='100'), sell=dict(vwap='101')),
            funding=[dict(next=NOW + 10000, captured_at=NOW, rate='0', interval_hours=8, history_ok=True)] * 2,
            expires_at=NOW + 12, last_poll_at=NOW, last_hedge_book_at=NOW,
            maker_reservation=dict(
                maker_leg=0, hedge_leg=1, quantity='1',
                maker_price='100', hedge_limit_price='100',
                hedge_fee_rate='.0005', maker_fee_rate='0',
            ),
        )
        self.row = dict(cid='m1', state='ACK', filled='0')
        self.enter_patch(patch.object(self.e.executor, 'order', return_value=self.row))
        self.adapter = self.enter_patch(patch.object(self.e.executor, 'adapter')).return_value
        self.enter_patch(patch.object(self.e.store, 'pair'))
        self.enter_patch(patch.object(self.e, '_maker_risk_breached', return_value=False))
        self.enter_patch(patch.object(self.e, '_maker_stopped', return_value=False))
        self.enter_patch(patch.object(self.e, '_runtime_current', return_value=True))
        self.fetch = self.enter_patch(patch.object(self.e, 'fetch_opening_books',
                                                   side_effect=lambda insts, **kw: [self.rest_book()]))
        self.pool = self.e._cold_prefetch_pool
        self.futures = []
        self.submit = self.enter_patch(patch.object(self.pool, 'submit', side_effect=self.submit_recorded))
        self.e._reset_stale_order_gen(self.pair)
        self.books.bus.register_hedge(self.hedge.market.key, 'sell', max_age=1.0,
                                      limit_price='100', remaining_qty='1')

    def enter_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def set_ws_age(self, local, exchange=None, *, feed_age=0.0):
        self.state.view = replace(self.state.view, received_at=self.now - local,
                                  exchange_at=self.now - (local if exchange is None else exchange))
        self.shard.active.last_rx = self.mono - feed_age

    def rest_book(self, bid='101', local_age=0.0, exchange_age=0.0):
        return Book([[bid, '10']], ASKS, self.now - local_age, self.now - exchange_age)

    def submit_recorded(self, *args, **kwargs):
        future = type(self.pool).submit(self.pool, *args, **kwargs)
        self.futures.append(future)
        return future

    def advance(self, dt, pair=None):
        self.now += dt
        self.mono += dt
        (pair if pair is not None else self.pair)['last_poll_at'] = self.now
        self.shard.active.last_rx = self.mono

    def test_live_rescues_exchange_ts_lag_and_contract_quiet_continuously_without_mutating_ws(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            # Trigger first prefetch at 0.55s before expiry.
            self.set_ws_age(0.20, 0.55)
            orig_view = self.state.view
            self.e._step_maker(self.pair)
            self.assertEqual(len(self.futures), 1)
            self.futures[-1].result(timeout=1)

            # Advance past 1.0s into exchange_ts_lag and trigger urgent=True (fault=False).
            self.advance(0.50)
            self.set_ws_age(0.20, 1.05)
            orig_view = self.state.view
            self.e._step_maker(self.pair, urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            self.assertIs(self.state.view, orig_view)
            self.assertFalse(self.books.bus.hedge_fault(self.hedge.market.key))
            # Urgent step also scheduled next refresh once REST age >= 0.50s.
            self.futures[-1].result(timeout=1)

            # Continue across contract_quiet for >2.0s in 0.45s steps without gap.
            for _ in range(4):
                self.advance(0.50)
                self.set_ws_age(1.50, 1.50)
                self.e._step_maker(self.pair)
                self.assertEqual(self.pair['maker_phase'], 'RESTING')
                self.futures[-1].result(timeout=1)

            counts = self.e.ws_diag_metrics()['stale_prefetch']['counts']
            self.assertGreaterEqual(counts['live_resting_rescued'], 5)
            self.adapter.cancel.assert_not_called()

    def test_live_hard_rejects_fault_epoch_session_feed_stall_and_future_ts(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.futures[-1].result(timeout=1)
            self.advance(0.10)

            cases = ('feed_stall', 'book_epoch', 'ws_session', 'future_ts', 'integrity_fault')
            for case in cases:
                with self.subTest(case=case):
                    pair = dict(self.pair, maker_phase='RESTING', cancel_count=0)
                    pair.pop('cancel_reason', None)
                    self.e._reset_stale_order_gen(pair)
                    self.set_ws_age(0.20, 0.55)
                    self.e._step_maker(pair)
                    self.futures[-1].result(timeout=1)
                    self.advance(0.50)
                    self.set_ws_age(1.20, 1.20)
                    if case == 'feed_stall':
                        self.set_ws_age(1.20, 1.20, feed_age=1.50)
                    elif case == 'book_epoch':
                        self.slot.epoch += 1
                    elif case == 'ws_session':
                        self.e.ws_session = 99
                    elif case == 'future_ts':
                        self.set_ws_age(-0.1, 1.20)
                    elif case == 'integrity_fault':
                        self.books.bus.invalidate((self.hedge.market.key,))
                    self.e._step_maker(pair)
                    self.assertEqual(pair['maker_phase'], 'CANCEL_PENDING')
                    # Restore for next subtest.
                    if case == 'book_epoch':
                        self.slot.epoch -= 1
                    elif case == 'ws_session':
                        self.e.ws_session = 7
                    elif case == 'integrity_fault':
                        self.books.bus.register_hedge(None)
                        self.books.bus.register_hedge(self.hedge.market.key, 'sell', max_age=1.0,
                                                      limit_price='100', remaining_qty='1')

    def test_live_adverse_rest_wakes_and_cancels_even_before_ws_expires(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono), \
             patch.object(self.e, '_notify_maker_step') as notify_mock:
            self.fetch.side_effect = lambda insts, **kw: [self.rest_book(bid='99')]
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.futures[-1].result(timeout=1)
            notify_mock.assert_called_once()
            # WS is STILL fresh (0.65s < 1.0s), yet latched REST adverse immediately cancels.
            self.advance(0.10)
            self.set_ws_age(0.20, 0.65)
            self.e._step_maker(self.pair)
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(self.pair['cancel_reason'], 'maker_adverse_book')
            counts = self.e.ws_diag_metrics()['stale_prefetch']['counts']
            self.assertEqual(counts['live_adverse_wake'], 1)

    def test_live_continuous_and_cumulative_caps_without_extending_ttl(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            # Case A: continuous bridge capped right past 6.0s.
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.futures[-1].result(timeout=1)
            for _ in range(12):  # 0.05 + 11 * 0.50 = 5.55s continuous stale
                self.advance(0.50)
                self.set_ws_age(1.05, 1.05)
                self.e._step_maker(self.pair)
                self.assertEqual(self.pair['maker_phase'], 'RESTING')
                self.futures[-1].result(timeout=1)
            self.advance(0.60)  # 6.15s > 6.0s continuous
            self.set_ws_age(1.05, 1.05)
            self.e._step_maker(self.pair)
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(self.pair['cancel_reason'], 'maker_hedge_book_stale')
            self.assertGreaterEqual(self.e.ws_diag_metrics()['stale_prefetch']['counts']['live_bridge_capped'], 1)

            # Case B: brief WS recovery resets continuous timer, but 8.0s cumulative cap still stops infinite bridge.
            pair2 = dict(self.pair, id='live-pair-cum', maker_phase='RESTING', cancel_count=0,
                         expires_at=self.now + 30, last_poll_at=self.now, last_hedge_book_at=self.now)
            pair2.pop('cancel_reason', None)
            self.e._reset_stale_order_gen(pair2)
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(pair2)
            self.futures[-1].result(timeout=1)
            for _ in range(9):  # ~4.5s continuous
                self.advance(0.50, pair2)
                self.set_ws_age(1.05, 1.05)
                self.e._step_maker(pair2)
                self.assertEqual(pair2['maker_phase'], 'RESTING')
                self.futures[-1].result(timeout=1)
            # Brief WS recovery resets continuous timer only.
            self.advance(0.50, pair2)
            self.set_ws_age(0.10, 0.10)
            self.e._step_maker(pair2)
            self.assertEqual(pair2['maker_phase'], 'RESTING')
            # Second stale stretch: prime prefetch then bridge until cumulative > 8.0s (well under 6.0s continuous).
            self.advance(0.45, pair2)
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(pair2)
            self.futures[-1].result(timeout=1)
            cancelled = False
            for _ in range(10):
                self.advance(0.50, pair2)
                self.set_ws_age(1.05, 1.05)
                self.e._step_maker(pair2)
                if pair2['maker_phase'] == 'CANCEL_PENDING':
                    cancelled = True
                    break
                self.futures[-1].result(timeout=1)
            self.assertTrue(cancelled)
            self.assertEqual(pair2['cancel_reason'], 'maker_hedge_book_stale')

    def test_live_async_aba_late_replies_cannot_pollute_reopened_order(self):
        gate = threading.Event()
        started = threading.Event()

        def gated_fetch(insts, **kw):
            started.set()
            gate.wait(2)
            return [self.rest_book(bid='99')]  # late adverse reply from order A

        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.fetch.side_effect = gated_fetch
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.assertTrue(started.wait(1))
            # Order A closes and Order B reopens with same pair_id + same WS epoch but fresh generation.
            self.e._clear_stale_order_state(self.pair['id'])
            pair_b = dict(self.pair, maker_cid='m2', maker_phase='RESTING')
            self.e._reset_stale_order_gen(pair_b)
            # Release A's late adverse reply.
            gate.set()
            self.futures[-1].result(timeout=1)
            # Order B must be completely unaffected (no adverse cache, no cancel).
            self.row['cid'] = 'm2'
            self.set_ws_age(0.10, 0.10)
            self.e._step_maker(pair_b)
            self.assertEqual(pair_b['maker_phase'], 'RESTING')
            self.adapter.cancel.assert_not_called()

    def test_live_partial_fill_reregister_and_terminal_guard(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            # Initial registration (initial=True) STILL fails closed when WS is stale.
            self.set_ws_age(1.20, 1.20)
            self.e._register_resting(self.pair, initial=True)
            self.assertTrue(self.books.bus.hedge_fault(self.hedge.market.key))
            # Reset fault & prime fresh REST cache.
            self.books.bus.register_hedge(None)
            self.books.bus.register_hedge(self.hedge.market.key, 'sell', max_age=1.0,
                                          limit_price='100', remaining_qty='1')
            self.e._reset_stale_order_gen(self.pair)
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.futures[-1].result(timeout=1)
            # Partial fill (initial=False) while WS is contract_quiet succeeds without invalidate!
            self.advance(0.50)
            self.set_ws_age(1.20, 1.20)
            self.pair['M_seen'] = '0.4'
            self.e._register_resting(self.pair, initial=False)
            self.assertFalse(self.books.bus.hedge_fault(self.hedge.market.key))
            # Terminal partial fill skips _register_resting entirely (even with expired cache).
            self.advance(1.50)
            self.set_ws_age(2.50, 2.50)
            self.row.update(state='TERMINAL', filled='0.4')
            self.e._step_maker(self.pair)
            self.assertEqual(self.pair['maker_phase'], 'HEDGE_PENDING')
            self.assertFalse(self.books.bus.hedge_fault(self.hedge.market.key))

    def test_live_cancel_pending_fault_inheritance_and_hedge_pending_toctou(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            # Prime a pre-fault REST cache.
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.futures[-1].result(timeout=1)
            # WS adverse price breach -> RESTING cancels into CANCEL_PENDING, bus stays registered!
            prev_view = replace(self.state.view, bids=((Decimal('101'), Decimal('10')),),
                                asks=((Decimal('102'), Decimal('10')),))
            adverse_view = replace(self.state.view, bids=((Decimal('99'), Decimal('10')),),
                                   asks=((Decimal('102'), Decimal('10')),),
                                   received_at=self.now, exchange_at=self.now)
            self.state.view = adverse_view
            self.books.bus.check_top(self.hedge.market.key, prev_view, adverse_view, self.now)
            with patch.object(self.e, 'active_maker_pair', return_value=self.pair):
                self.e.step_maker(urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            # Bus must STILL be registered during CANCEL_PENDING!
            self.assertEqual(self.books.bus._hedge_key, self.hedge.market.key)
            # Pre-fault REST cache must have been evicted!
            gen = self.e._ensure_stale_order_gen(self.pair, create=False)
            self.assertNotIn(gen, self.e._stale_prefetch_cache)
            # Scenario A: Integrity fault happens DURING CANCEL_PENDING, then order fills -> HEDGE_PENDING must block REST!
            self.books.bus.invalidate((self.hedge.market.key,))
            self.row.update(state='TERMINAL', filled='0.5')
            with patch.object(self.e, 'active_maker_pair', return_value=self.pair):
                self.e.step_maker()
            self.assertEqual(self.pair['maker_phase'], 'HEDGE_PENDING')
            # Bus is now unregistered, yet integrity fault was inherited!
            self.assertIsNone(self.books.bus._hedge_key)
            self.advance(1.20)
            self.set_ws_age(1.20, 1.20)
            ok_h, _, reason_h = self.e._check_live_hedge_ws_integrity(self.pair, self.hedge, self.now, 1.0)
            self.assertFalse(ok_h)
            self.assertEqual(reason_h, 'integrity_fault')

    def test_live_hedge_release_rescues_stale_ws_and_blocks_toctou_and_posting(self):
        from tools.crossex_exec.engine import AdmissionError
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono), \
             patch.object(self.e, '_runtime_current', return_value=True), \
             patch.object(self.e, '_release_funding', return_value=self.pair['funding']), \
             patch.object(self.e, 'fees_for', return_value=['.0005', '.0005']), \
             patch.object(self.e, 'maker_fees_for', return_value={self.maker_inst.market.key: '0'}), \
             patch.object(self.e, '_trading_fx_band', return_value=None), \
             patch('tools.crossex_exec.maker.release_edge', return_value=15):
            # WS is contract_quiet, REST book is fresh.
            self.set_ws_age(1.20, 1.20)
            rest = self.rest_book(bid='101', local_age=0.05, exchange_age=0.05)
            hedge_order = dict(role='hedge_open', leg=1, quantity='1', price='100')
            gen = self.e._ensure_stale_order_gen(self.pair, create=False)
            meta = dict(book=rest, gen=gen, epoch=self.hedge_epoch,
                        fetched_mono=self.mono, fault_ver=self.e._stale_fault_ver)
            # 0) Without verified live_rest_meta provenance -> MUST reject fail-closed!
            with self.assertRaises(AdmissionError) as ctx_no_meta:
                self.e._maker_release(self.pair, hedge_order, self.legs, [rest, rest])
            self.assertEqual(ctx_no_meta.exception.reason, 'book_stale')
            # 1) hedge_open with verified live_rest_meta succeeds via live REST bridge!
            used = self.e._maker_release(self.pair, hedge_order, self.legs, [rest, rest], live_rest_meta=meta)
            self.assertIs(used[1], rest)
            # 2) TOCTOU: slot.epoch bumps right before final_book_now -> MUST raise AdmissionError('book_epoch')!
            def bump_epoch(*args, **kwargs):
                self.slot.epoch += 1
                return 15
            with patch('tools.crossex_exec.maker.release_edge', side_effect=bump_epoch):
                with self.assertRaises(AdmissionError) as ctx:
                    self.e._maker_release(self.pair, hedge_order, self.legs, [rest, rest], live_rest_meta=meta)
                self.assertEqual(ctx.exception.reason, 'book_epoch')
            self.slot.epoch -= 1
            # 3) TOCTOU: late async REST adverse bumps fault_ver before final_book_now -> MUST reject maker_adverse_book!
            def bump_fault_ver(*args, **kwargs):
                self.e._stale_fault_ver += 1
                return 15
            with patch('tools.crossex_exec.maker.release_edge', side_effect=bump_fault_ver):
                with self.assertRaisesRegex(ValueError, 'maker_adverse_book'):
                    self.e._maker_release(self.pair, hedge_order, self.legs, [rest, rest], live_rest_meta=meta)
            meta['fault_ver'] = self.e._stale_fault_ver
            # 4) TOCTOU: WS turns fresh AND adverse before final_book_now -> fresh WS overrides REST and rejects!
            def ws_turns_adverse(*args, **kwargs):
                self.state.view = replace(self.state.view, bids=(('99', '10'),),
                                          received_at=self.now, exchange_at=self.now)
                return 15
            with patch('tools.crossex_exec.maker.release_edge', side_effect=ws_turns_adverse):
                with self.assertRaisesRegex(ValueError, 'maker_adverse_book'):
                    self.e._maker_release(self.pair, hedge_order, self.legs, [rest, rest], live_rest_meta=meta)
            # 5) maker_open (posting=True) is NEVER relaxed even in live mode!
            self.set_ws_age(1.20, 1.20)
            posting_order = dict(role='maker_open', leg=0, quantity='1', price='100')
            with patch.object(self.e, '_check_instrument_cooldowns'), \
                 patch.object(self.e, '_require_pair_baseline', return_value=SimpleNamespace(flat=True)), \
                 patch.object(self.e.opening_limits, 'restricted', return_value=SimpleNamespace(
                     book_age_seconds=1, book_skew_ms=500, flat=lambda s: None)), \
                 self.assertRaises(AdmissionError) as ctx_post:
                self.e._maker_release(self.pair, posting_order, self.legs, [rest, rest], live_rest_meta=meta)
            self.assertEqual(ctx_post.exception.reason, 'book_stale')

    def test_live_500ms_rtt_expired_cache_cancels_promptly(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            # Prefetch completes with REST book already 0.4s old.
            self.fetch.side_effect = lambda insts, **kw: [self.rest_book(local_age=0.40, exchange_age=0.40)]
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.futures[-1].result(timeout=1)
            # 0.70s later: REST book age is 1.10s > max_age (1.0s) and next fetch has not arrived -> cancel!
            self.advance(0.70)
            self.set_ws_age(1.25, 1.25)
            self.e._step_maker(self.pair)
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(self.pair['cancel_reason'], 'maker_hedge_book_stale')

    def test_live_hedge_pending_load_books_cache_sync_and_toctou_abort(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono), \
             patch.object(self.e, 'fees_for', return_value=['.0005', '.0005']), \
             patch.object(self.e, '_trading_fx_band', return_value=None), \
             patch.object(self.e.executor, 'execute_reserved_hedge',
                          return_value=dict(cid='h1', state='SENT', filled='0')) as send_mock:
            # 1) Cache reuse (age <= 0.50s) when entering HEDGE_PENDING with stale WS.
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.futures[-1].result(timeout=1)
            self.advance(0.20)
            self.set_ws_age(1.20, 1.20)
            hp1 = dict(self.pair, maker_phase='HEDGE_PENDING', M_final='0.4', H_filled='0',
                       maker_reservation=dict(self.pair['maker_reservation'],
                                              quantity='0.4', hedge_emergency_limit_price='99'))
            self.e._step_maker(hp1)
            self.assertEqual(send_mock.call_count, 1)
            self.assertEqual(self.e.ws_diag_metrics()['stale_prefetch']['counts']['live_hedge_cache_rescued'], 1)

            # 2) Aging cache (>0.50s) falls back to bounded sync REST fetch.
            self.advance(0.45)  # cache now 0.65s old
            self.set_ws_age(1.65, 1.65)
            hp2 = dict(self.pair, maker_phase='HEDGE_PENDING', M_final='0.4', H_filled='0',
                       maker_reservation=dict(self.pair['maker_reservation'],
                                              quantity='0.4', hedge_emergency_limit_price='99'))
            self.e._step_maker(hp2)
            self.assertEqual(send_mock.call_count, 2)
            self.assertEqual(self.e.ws_diag_metrics()['stale_prefetch']['counts']['live_hedge_sync_rescued'], 1)

            # 3) TOCTOU: slot.epoch bumps DURING sync REST fetch -> MUST abort into REDUCING!
            def bump_during_sync(insts, **kw):
                self.slot.epoch += 1
                return [self.rest_book(bid='101')]

            self.fetch.side_effect = bump_during_sync
            hp3 = dict(self.pair, maker_phase='HEDGE_PENDING', M_final='0.4', H_filled='0',
                       maker_reservation=dict(self.pair['maker_reservation'],
                                              quantity='0.4', hedge_emergency_limit_price='99'))
            self.e._step_maker(hp3)
            self.assertEqual(send_mock.call_count, 2)
            self.assertEqual(hp3['maker_phase'], 'REDUCING')
            self.assertEqual(hp3['hedge_rejection']['reason'], 'maker_hedge_book_stale')
            self.slot.epoch -= 1

    def test_live_non_usdt_hedge_fx_exec_cap_enforced_in_prefetch(self):
        usdc_hedge = Instrument(
            Market('hyperliquid', 'future', 'ETH'),
            Spec('ETH', 'USDC', '1', '.001', '.001', '5', '1', '10000'),
            'HYPERLIQUID_FUTURE_ETH_USDC', '.01', category='crypto',
        )
        legs = [self.maker_inst, usdc_hedge]
        books = WsBooks([usdc_hedge])
        shard, slot, state = attach_view(books, usdc_hedge)
        shard.active.last_rx = self.mono
        self.e.ws_books = books
        self.e.ws_markets = {i.market.key: i for i in legs}
        pair = dict(
            self.pair, id='usdc-pair', instruments=[i.dump() for i in legs],
            hedge_ws_epoch=(usdc_hedge.market.key, shard.epoch, slot.epoch),
            maker_reservation=dict(self.pair['maker_reservation'], hedge_exec_max_usd='101.5'),
        )
        self.e._reset_stale_order_gen(pair)
        # WS bid=100 * ~1.0015 <= 101.0 (passes WS check); REST bid=101 * ~1.0015 > 101.0 -> rest_fresh_adverse!
        from tools.crossex_exec.quote_pricing import trading_fx_band
        fx_rows = [
            dict(venue='okx', base='USDC', quote='USDT', market_type='spot',
                 symbol='USDC-USDT', bid='1.0000', ask='1.0002', at=self.now, received_at=self.now),
            dict(venue='bybit', base='USDC', quote='USDT', market_type='spot',
                 symbol='USDCUSDT', bid='1.0000', ask='1.0002', at=self.now, received_at=self.now),
        ]
        fx_band = trading_fx_band('USDC', fx_rows, self.now)
        pair['maker_reservation']['hedge_exec_max_usd'] = '101.0'
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono), \
             patch.object(self.e, '_trading_fx_band', return_value=fx_band), \
             patch.object(self.e, '_notify_maker_step') as notify_mock:
            state.view = replace(state.view, bids=(('100', '10'),),
                                 received_at=self.now - 0.20, exchange_at=self.now - 0.55)
            self.e._step_maker(pair)
            self.futures[-1].result(timeout=1)
            notify_mock.assert_called_once()
            self.assertEqual(self.e.ws_diag_metrics()['stale_prefetch']['counts']['rest_fresh_adverse'], 1)
            self.advance(0.10, pair)
            state.view = replace(state.view, bids=(('100', '10'),),
                                 received_at=self.now - 0.20, exchange_at=self.now - 0.65)
            self.e._step_maker(pair)
            self.assertEqual(pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(pair['cancel_reason'], 'maker_adverse_book')

    def test_live_audit_hardening_untruncated_overshoot_capacity_and_snapshot_fail_closed(self):
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            # 1) Untruncated ws_overshoot: WS already stale by 7.5s on first bridge tick -> immediately capped!
            self.set_ws_age(0.20, 0.55)
            self.e._step_maker(self.pair)
            self.futures[-1].result(timeout=1)
            self.advance(0.10)
            self.set_ws_age(7.50, 7.50)
            self.e._step_maker(self.pair)
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertGreaterEqual(self.e.ws_diag_metrics()['stale_prefetch']['counts']['live_bridge_capped'], 1)

            # 2) Capacity cap (64) refuses to evict existing orders' fault records AND bans overflow order until cleared.
            for i in range(64):
                self.e._stale_prefetch_active_gen[(f'p-{i}', f'm-{i}')] = 1000 + i
            self.e._stale_order_faults[1000] = [True, False, self.mono]
            overflow_pair = dict(id='overflow', maker_cid='m-x')
            self.assertIsNone(self.e._ensure_stale_order_gen(overflow_pair, create=True))
            self.assertIn(1000, self.e._stale_order_faults)
            self.e._stale_prefetch_active_gen.clear()
            # Even after capacity frees up, overflow order remains banned until lifecycle cleanup.
            self.assertIsNone(self.e._ensure_stale_order_gen(overflow_pair, create=True))
            self.e._clear_stale_order_state('overflow')
            self.assertIsNotNone(self.e._ensure_stale_order_gen(overflow_pair, create=True))
            self.e._stale_prefetch_active_gen.clear()

            # 3) _snapshot_and_unregister_hedge failure fails closed as integrity_fault=True.
            p_fail = dict(self.pair, id='snap-fail', maker_cid='m-snap')
            gen_fail = self.e._reset_stale_order_gen(p_fail)
            with patch.object(self.books.bus, 'unregister_hedge_snapshot', side_effect=RuntimeError('boom')):
                self.e._snapshot_and_unregister_hedge(p_fail)
            self.assertTrue(self.e._stale_order_faults[gen_fail][0])

            # 4) Provenance with gen=None is hard-rejected fail-closed.
            rest = self.rest_book(bid='101')
            ok_none, _, r_none = self.e._validate_live_rest_meta(
                self.pair, self.hedge, rest,
                dict(book=rest, gen=None, epoch=self.hedge_epoch, fetched_mono=self.mono, fault_ver=0),
                self.now, 1.0,
            )
            self.assertFalse(ok_none)
            self.assertEqual(r_none, 'provenance_mismatch')

            # 5) Independent _stale_adverse_cache cannot be evicted by 4-entry normal cache churn.
            p_adv = dict(self.pair, id='adv-keep', maker_cid='m-adv')
            gen_adv = self.e._reset_stale_order_gen(p_adv)
            self.e._stale_adverse_cache[gen_adv] = SimpleNamespace(gen=gen_adv)
            for k in range(6):
                pk = dict(self.pair, id=f'norm-{k}', maker_cid=f'm-n{k}')
                gk = self.e._reset_stale_order_gen(pk)
                self.e._stale_prefetch_cache[gk] = SimpleNamespace(gen=gk)
            self.assertIn(gen_adv, self.e._stale_adverse_cache)


if __name__ == '__main__':
    unittest.main()

"""Offline Wave 7 coordination, using SQLite, recorded WS frames and a fake clock."""
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace
import threading
from tempfile import TemporaryDirectory
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.execution import NONTERMINAL
import unittest
from unittest.mock import Mock, mock_open, patch

from tools.crossex_exec import __main__ as main, maker
from tools.crossex_exec.emergency_lease import BOUND, FREE, PINNED, READY, WARMING
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.fast_io import FastIO, LiteTransport
from tools.crossex_exec.sentinel import Sentinel, SentinelHint
from tools.crossex_exec.storage import Store
from tools.crossex_exec.tests.test_wave7_emergency_lease import deliver, subscribed
from tools.crossex_exec.tests.test_wave7_sentinel import make_plan, market_round
from tools.crossex_exec.tests.test_ws_books import instrument, snapshot
from tools.crossex_exec.ws_books import WsBooks
from tools.crossex_exec.ws_wire import Frame
from tools.fill_sim.core import Book


class Wave7AdoptionTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.
        self.mb = 700
        self.legs = (instrument('binance'), instrument('bybit'))
        self.keys = tuple(i.market.key for i in self.legs)
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        market = SimpleNamespace(mapping=dict(zip(self.keys, self.legs)), clock=lambda: self.now)
        self.e = Engine(self.store, market, SimpleNamespace(cross=None, bitget=None), clock=market.clock)
        self.addCleanup(self.e.close)
        self.e.phase3_mode, self.e.phase3_version, self.e.ws_session = 3, 1, 'current'
        self.e.can_open = lambda: True
        self.e._runtime_current = lambda: True
        self.e._cancel_maker = Mock()
        self.config = dict(CROSSEX_W7_SENTINEL_MODE='live', CROSSEX_W7_ADOPT_MODE='live',
                           CROSSEX_W7_EMERGENCY_SLOTS='16')
        self.c = main.Phase3Coordinator(self.e, self.store, self.config, [], mem_reader=lambda: self.mb)
        self.addCleanup(self.c.stop)
        self.ws = self.e.ws_books = self.c.ws = WsBooks([], capacity=184)
        self.c._ensure_w7_session()
        self.table = self.c.lease_table
        self.pair = dict(id='p', state='OPENING', maker_phase='RESTING', maker_cid='maker',
                         instruments=[i.dump() for i in self.legs], leg_routes=dict.fromkeys(self.keys, 'rest'),
                         config_at_open={'values': self.e.settings.read()['values']}, M_seen='0',
                         maker_reservation=dict(hedge_leg=1, maker_leg=0, quantity='1',
                                                hedge_limit_price='99', hedge_emergency_limit_price='98'))
        self.store.pair(self.pair)
        self.hint = SentinelHint(*self.keys, 'BTC', 'taker', 99, 100, 102, 103, 100, 90, self.now, 1, 7, 1)

    def ready(self, legs=None, *, skew=0):
        lease = self.table.request(legs or self.legs, owner_pair_id='p', w7_gen=self.e._w7_gate_gen)
        for n, inst in enumerate(lease.insts):
            feed = subscribed(self.ws, inst)
            deliver(feed, snapshot(inst, int(self.now * 1000) - n * skew), self.now)
        self.table.tick(self.now)
        self.assertEqual(lease.state, READY)
        return lease

    def complete(self, status, pid='p'):
        future = Future()
        future.set_result(object())
        self.c._w7_pending[future] = (self.hint, self.e._w7_gate_gen)
        self.e.ingest_sentinel = Mock(return_value=dict(status=status, pair_id=pid, instruments=self.legs))
        self.c._step_wave7()
        self.e.ingest_sentinel.assert_called_once()

    def test_ack_half_ready_resting_and_first_ioc_freeze_retry(self):
        a, b = self.legs
        lease = self.table.request(self.legs, owner_pair_id='p', w7_gen=self.e._w7_gate_gen)
        first = subscribed(self.ws, a)
        backup = subscribed(self.ws, b, warming=True)
        e, p = self.e, self.pair
        book = Book([['100', '10']], [['101', '10']], self.now, self.now)
        e.fetch_opening_books = Mock(side_effect=lambda legs, **kw: [book for _ in legs])
        e._maker_stopped = e._maker_risk_breached = lambda p: False
        e.executor.order = Mock(return_value=dict(state='OPEN', filled='0'))
        e.executor.poll_order_once = Mock()
        p.update(fill={'min_hedgeable_qty': '1'}, last_books=[book.to_dict()] * 2, last_poll_at=self.now,
                 funding=[dict(next=self.now + 10000, interval=8)] * 2, expires_at=self.now + 12)
        with patch.object(self.ws, 'read_books', side_effect=AssertionError('half-ready WS read')):
            for feed, inst in ((None, None), (first, a), (backup, b)):
                if feed:
                    deliver(feed, snapshot(inst, int(self.now * 1000)), self.now)
                self.c._step_wave7()
                self.assertEqual(lease.state, WARMING)
                e._step_maker(p, urgent=True)
                self.assertEqual(p['maker_phase'], 'RESTING')
                self.assertEqual(e._ws_pair_books_with_token(p, self.legs, e.opening_limits, hedge_leg=1),
                                 (None, None))
            self.assertEqual(lease.ready_keys, {a.market.key})
            self.assertGreaterEqual(e.fetch_opening_books.call_count, 3)
            e._cancel_maker.assert_not_called()
            p.update(maker_phase='HEDGE_PENDING', hedge_attempts=0, M_final='1', H_filled='0')
            e.fees_for = lambda *args: [0, 0]
            e._trading_fx_band = lambda *args: None
            e.new_intent = Mock(return_value=dict(cid='ioc'))
            e.executor.execute_reserved_hedge = Mock(return_value=dict(state='SENT', cid='ioc'))
            observed = []

            def select(*args, **kwargs):
                observed.append(self.store.get_pair('p').get('hedge_track_frozen'))
                return '99', None

            with patch.object(maker, 'select_hedge_price', side_effect=select):
                for attempt in (0, 1):
                    self.assertEqual(p['hedge_attempts'], attempt)
                    work = e._step_maker(p)
                    self.assertEqual(p['maker_phase'], 'HEDGE_PENDING', p.get('hedge_rejection'))
                    # The fake executor skips release, so supply its IOC receipt explicitly.
                    p['pending_hedge_book_exch_at'] = str(self.now - .1)
                    self.store.pair(p)
                    e.executor.order.return_value = dict(cid='ioc', state='TERMINAL', filled=str(attempt),
                                                        instrument=b.dump())
                    e._poll_maker_work(p, work)
                    p = self.store.get_pair('p')
                    self.assertNotIn('hedge_retry_watermark', p)
                    self.assertEqual(e._active_hedge_retry_watermark(p, b), (False, None))
                    if not attempt:
                        self.ws._rotate(backup.shard, self.now)
                        self.c._step_wave7()
                        self.assertEqual(lease.state, READY)
                        self.assertEqual(self.store.get_pair('p')['leg_routes'], dict.fromkeys(self.keys, 'rest'))
            self.assertEqual(observed, [True, True])
            self.assertEqual(p['maker_phase'], 'SETTLING')
            self.assertNotIn('hedge_track_frozen', p)
            self.assertFalse(e._ws_stale_subreasons)
            self.assertFalse(any('missing_watermark' in k for k in e._ws_stale_prefetch))

    def test_two_leg_cas_lock_separation_shadow_guard_and_pin(self):
        lease = self.ready()
        original_read, original_write = self.ws.read_books, self.store.pair
        trace = []

        def read(*args, **kwargs):
            self.assertFalse(self.store.lock._is_owned())
            trace.append('read')
            return original_read(*args, **kwargs)

        def write(pair):
            self.assertTrue(self.store.lock._is_owned())
            self.assertFalse(self.ws._lock.locked())
            trace.append('write')
            original_write(pair)

        with patch.object(self.ws, 'read_books', read), patch.object(self.store, 'pair', write):
            res = self.e.adopt_emergency_lease('p', lease, mode='shadow')
            self.assertEqual(res, dict(status='shadow_eligible', adopted=self.keys))
            self.assertEqual(trace, ['read'])
            self.assertEqual(self.store.get_pair('p'), self.pair)
            trace.clear()
            with patch.object(self.ws.bus, 'register_hedge', wraps=self.ws.bus.register_hedge) as guard:
                self.c._step_wave7()
                guard.assert_called_once()
            self.assertEqual(trace[:3], ['read', 'write', 'read'])
        p = self.store.get_pair('p')
        self.assertEqual(p['leg_routes'], dict.fromkeys(self.keys, 'ws'))
        self.assertEqual(p['hedge_ws_epoch'][0], self.keys[1])
        self.assertEqual(p['hedge_ws_session'], 'current')
        self.assertEqual(lease.state, BOUND)
        self.store.pair(dict(p, state='OPEN', maker_phase='DONE'))
        self.c._step_wave7()
        self.assertEqual(lease.state, PINNED)
        self.assertEqual(self.e.w7_diag_snapshot(), dict(adopt_live_ok=1, adopt_shadow_eligible=1))

    def test_lease_expires_inside_adoption_cas(self):
        lease = self.ready()
        lease.expires_mono = .001
        self.assertEqual(self.e.adopt_emergency_lease('p', lease),
                         dict(status='skipped', reason='lease_expired'))
        self.assertEqual(self.store.get_pair('p'), self.pair)

    def test_expired_bind_restores_route_and_keeps_unrelated_writes(self):
        lease = self.ready()
        bind = self.table.bind

        def expire(lease_id, pid, **kwargs):
            cur = self.store.get_pair(pid)
            self.assertEqual(cur['lease_generation'], lease.generation)
            self.store.pair(dict(cur, manual_close_requested=True))
            lease.expires_mono = kwargs['mono']
            return bind(lease_id, pid, **kwargs)

        with patch.object(self.table, 'bind', side_effect=expire), patch.object(self.e, '_register_resting') as watch:
            self.c._tick_w7_leases(self.c._w7)
            watch.assert_not_called()
        self.assertNotIn('adopt_live_ok', self.e.w7_diag_snapshot())
        self.assertEqual(self.store.get_pair('p'), dict(self.pair, manual_close_requested=True))
        self.assertEqual(lease.state, FREE)
        self.assertEqual(self.table.snapshot_metrics()['released']['lease_expired'], 1)

    def test_revert_never_overwrites_replaced_epoch_or_terminal_pair(self):
        lease = self.ready()
        result = self.e.adopt_emergency_lease('p', lease)
        adopted = self.store.get_pair('p')
        for pair in (dict(adopted, state='CLOSED'), dict(adopted, hedge_ws_epoch=['changed', 2, 4])):
            self.store.pair(pair)
            self.assertFalse(self.e.revert_emergency_lease('p', lease, prev=result['prev']))
            self.assertEqual(self.store.get_pair('p'), pair)

    def test_single_leg_epoch_rollback_preserves_unrelated_writes(self):
        lease = self.ready(self.legs[1:])
        before = dict(self.pair, ws_session='older', phase3_version=0, lease_generation=99)
        self.store.pair(before)
        read = self.e._ws_snapshot

        def rotate(*args):
            self.assertFalse(self.store.lock._is_owned())
            cur = self.store.get_pair('p')
            self.assertEqual(cur['leg_routes'], {self.keys[0]: 'rest', self.keys[1]: 'ws'})
            self.store.pair(dict(cur, manual_close_requested=True))
            with self.ws._lock:
                self.ws._index[self.keys[1]][0].epoch += 1
            return read(*args)

        with patch.object(self.e, '_ws_snapshot', rotate), patch.object(self.e, '_register_resting') as guard:
            self.assertEqual(self.e.adopt_emergency_lease('p', lease), dict(status='rolled_back_epoch', adopted=()))
            guard.assert_not_called()
        self.assertEqual(self.store.get_pair('p'), dict(before, manual_close_requested=True))
        self.e._cancel_maker.assert_not_called()
        self.assertEqual(self.e.w7_diag_snapshot()['adopt_rolled_back_epoch'], 1)

    def test_cas_conflict_during_token_and_retry_whitelist(self):
        lease = self.ready()
        read = self.ws.read_books

        def change(*args, **kwargs):
            result = read(*args, **kwargs)
            self.store.pair(dict(self.pair, M_seen='0.25'))
            return result

        with patch.object(self.ws, 'read_books', change):
            self.assertEqual(self.e.adopt_emergency_lease('p', lease)['status'], 'cas_conflict')
        for kw in (dict(hedge_attempts=1), dict(hedge_track_frozen=True), dict(pending_hedge_cid='ioc'),
                   dict(hedge_retry_watermark={'cid': 'ioc'}), dict(state='CLOSED')):
            p = dict(self.pair, maker_phase='HEDGE_PENDING', **kw)
            self.store.pair(p)
            self.assertEqual(self.e.adopt_emergency_lease('p', lease)['status'], 'noop')
            self.assertEqual(self.store.get_pair('p'), p)

    def test_adoption_runtime_and_maker_whitelist(self):
        lease = self.ready()
        for phase in ('RESTING', 'HEDGE_PENDING'):
            for kw in (dict(hedge_retry_watermark={}), dict(rest_hedge_retry_anchor={}),
                       dict(hedge_track_frozen=True), dict(hedge_attempts=1), dict(pending_hedge_cid='ioc')):
                self.assertFalse(self.e._w7_adopt_eligible(dict(self.pair, maker_phase=phase, **kw)))
        holding = dict(self.pair, state='OPEN', maker_phase='DONE', hedge_attempts=1)
        self.assertTrue(self.e._w7_adopt_eligible(holding))
        order = dict(state=next(iter(NONTERMINAL)), reduce_only=True)
        with patch.object(self.store, 'iter_orders', return_value=[order]):
            self.assertFalse(self.e._w7_adopt_eligible(holding))
        self.e.phase3_mode = 1
        self.assertEqual(self.e.adopt_emergency_lease('p', lease)['status'], 'mode_off')
        self.e.phase3_mode = 3
        self.e._runtime_current = Mock(side_effect=[True, False])
        self.assertEqual(self.e.adopt_emergency_lease('p', lease)['status'], 'cas_conflict')
        self.assertEqual(self.store.get_pair('p'), self.pair)

    def test_stale_snapshot_does_not_mask_epoch_or_lease_loss(self):
        lease = self.ready()
        with patch.object(self.e, '_ws_snapshot', side_effect=AdmissionError('book_stale')):
            for reason in ('inactive_book', 'book_epoch', 'unknown_market'):
                with patch.object(self.ws, 'hedge_stale_status', return_value=(reason,)):
                    self.assertEqual(self.e.adopt_emergency_lease('p', lease)['status'], 'rolled_back_epoch')
                    self.assertEqual(self.store.get_pair('p'), self.pair)
            with patch.object(self.ws, 'has_active_lease', side_effect=[True, True, False, True]):
                self.assertEqual(self.e.adopt_emergency_lease('p', lease)['status'], 'rolled_back_epoch')
                self.assertEqual(self.store.get_pair('p'), self.pair)

    def test_hedge_rejects_small_rate_drift_at_both_release_reads(self):
        with patch.object(main.sys, 'path', [str(main.Path(__file__).parent), *main.sys.path]):
            from tools.crossex_exec.tests.test_wave6_10_causal_hedge_retry import Wave610CausalHedgeRetryTests

        for drift_on in (1, 2):
            with self.subTest(drift_on=drift_on), TemporaryDirectory() as tmp:
                world, eng, pair, *_ = Wave610CausalHedgeRetryTests()._make_phase3_retry_world(tmp)
                try:
                    pair['w7_source'] = 'sentinel'
                    for row in pair['funding']:
                        row.update(captured_at=world.now, history_captured_at=world.now)
                    world.store.pair(pair)
                    guard = eng._w7_release_guard
                    reads = []

                    def drift(*args, **kwargs):
                        rows, now = guard(*args, **kwargs)
                        if kwargs.get('hedge'):
                            reads.append(rows)
                            if len(reads) == drift_on:
                                rows[0]['rate'] = '0.000001'
                        return rows, now

                    with patch.object(eng, '_w7_release_guard', side_effect=drift):
                        eng._step_maker(pair)
                    self.assertEqual(len(reads), drift_on)
                    self.assertEqual(pair['hedge_rejection'], dict(stage='release', reason='funding_unavailable'))
                    self.assertEqual(pair['maker_phase'], 'REDUCING')
                finally:
                    world.close()

    def test_rest_hedge_rejects_lock_contention_after_final_clock(self):
        with patch.object(main.sys, 'path', [str(main.Path(__file__).parent), *main.sys.path]):
            from tools.crossex_exec.tests.test_wave6_10_causal_hedge_retry import Wave610CausalHedgeRetryTests, _book

        fixture = Wave610CausalHedgeRetryTests()
        with TemporaryDirectory() as tmp:
            world, eng, pair, inst, _, ws, _ = fixture._make_phase3_retry_world(tmp)
            try:
                now = eng.clock()
                px = str(pair['maker_reservation']['hedge_limit_price'])
                ws.book = _book(now - .3, now - .4, bid=px, ask=px, qty='50')
                pair = fixture._simulate_ioc1_terminal_and_bind(world, eng, pair, inst, ws, ioc1_exch=now - .4)
                world.now = now + .05
                rest = _book(world.now, now + .04, bid=px, ask=px, qty='50')
                check = eng._recheck_live_rest_meta_memory
                calls = []

                def contend(*args, blocking=True):
                    calls.append(blocking)
                    if blocking:
                        return check(*args)
                    lock = Mock()
                    lock.acquire.return_value = False
                    with patch.object(eng, '_stale_prefetch_lock', lock):
                        ok = check(*args, blocking=False)
                        lock.acquire.assert_called_once_with(blocking=False)
                        return ok

                with patch.object(eng, 'fetch_opening_books', return_value=[rest]), patch.object(
                        eng, '_recheck_live_rest_meta_memory', side_effect=contend):
                    eng._step_maker(pair)
                self.assertEqual(calls[-2:], [True, False], pair.get('hedge_rejection'))
                self.assertEqual(pair['hedge_rejection'], dict(stage='release', reason='maker_adverse_book'))
            finally:
                world.close()

    def test_hedge_release_expires_history_after_db_with_and_without_certificate(self):
        # The simulator imports its sibling fixtures by module name.
        with patch.object(main.sys, 'path', [str(main.Path(__file__).parent), *main.sys.path]):
            from tools.crossex_exec.tests.test_wave6_10_causal_hedge_retry import Wave610CausalHedgeRetryTests

        for certified in (True, False):
            with self.subTest(certified=certified), TemporaryDirectory() as tmp:
                world, eng, pair, *_ = Wave610CausalHedgeRetryTests()._make_phase3_retry_world(tmp)
                try:
                    pair['w7_source'] = 'sentinel'
                    for row in pair['funding']:
                        row.update(captured_at=world.now, history_captured_at=world.now - 59.99)
                    world.store.pair(pair)
                    check = eng.limits.recheck_reserved_release
                    certificates = []

                    def delayed_check(*args, **kwargs):
                        certificate = check(*args, **kwargs)
                        certificates.append(certificate)
                        world.now += .02
                        return certificate if certified else None

                    with patch.object(eng.limits, 'recheck_reserved_release', side_effect=delayed_check):
                        eng._step_maker(pair)
                    self.assertTrue(certificates, pair.get('hedge_rejection'))
                    self.assertIsNotNone(certificates[0])
                    self.assertEqual(pair['maker_phase'], 'REDUCING')
                    self.assertEqual(pair['hedge_rejection'], dict(stage='release', reason='funding_unavailable'))
                finally:
                    world.close()


    def test_file_and_runtime_overrides_invalidate_inflight(self):
        with TemporaryDirectory() as tmp:
            path = main.Path(tmp) / 'switches'
            path.write_text('CROSSEX_W7_SENTINEL_MODE=live\nCROSSEX_W7_SECRET=ignored\nCROSSEX_DEPLOY_X=0')
            self.assertEqual(main.read_w7_env_snapshot(path)[0], {'CROSSEX_W7_SENTINEL_MODE': 'live'})
            c = main.Phase3Coordinator(self.e, self.store, self.config, [], env_file=path)
            self.addCleanup(c.stop)
            gen = self.e._w7_gate_gen
            self.assertTrue(self.e._w7_live_allowed('live', gen))
            stamp = path.stat().st_mtime_ns
            path.write_text('CROSSEX_W7_SENTINEL_MODE=shadow')
            main.os.utime(path, ns=(stamp, stamp))
            self.assertEqual(path.stat().st_mtime_ns, stamp)
            self.assertFalse(self.e._w7_live_allowed('live', gen))
            c._sync_w7_settings()
            self.assertEqual(self.e._w7_gate_gen, gen + 1)
            self.store.set_meta('w7_runtime', dict(sentinel_mode='live', capacity_total=170))
            c._sync_w7_settings()
            self.assertEqual(c.capacity_total, 170)
            self.assertTrue(self.e._w7_live_allowed('live', gen + 2))

    def test_same_content_file_replacement_revokes_open_and_adopt(self):
        with TemporaryDirectory() as tmp:
            path = main.Path(tmp) / 'switches'
            data = (b'CROSSEX_W7_SENTINEL_MODE=live\nCROSSEX_W7_ADOPT_MODE=live\n'
                    b'CROSSEX_W7_CONFIG_VERSION=17')
            path.write_bytes(data)
            c = main.Phase3Coordinator(self.e, self.store, self.config, [], env_file=path)
            self.addCleanup(c.stop)
            gen = self.e._w7_gate_gen
            self.assertEqual(main.read_w7_env_snapshot(path)[0]['CROSSEX_W7_CONFIG_VERSION'], '17')
            self.assertTrue(self.e._w7_live_allowed('live', gen))
            self.assertTrue(self.e._w7_adopt_allowed('live', gen))
            path.write_bytes(data.replace(b'live', b'off'))
            alternate = path.with_suffix('.new')
            alternate.write_bytes(data)
            alternate.replace(path)
            self.assertFalse(self.e._w7_adopt_allowed('live', gen))
            self.assertFalse(self.e._w7_live_allowed('live', gen))
            self.assertEqual(self.e._w7_gate_gen, gen + 1)
            self.assertTrue(self.e._w7_live_allowed('live', gen + 1))
            stamp = path.stat().st_mtime_ns + 1000000000
            main.os.utime(path, ns=(stamp, stamp))
            self.assertFalse(self.e._w7_live_allowed('live', gen + 1))
            self.assertEqual(self.e._w7_gate_gen, gen + 2)
            self.assertEqual(self.e.adopt_emergency_lease('p', self.ready(), w7_gen=gen)['status'], 'mode_off')
            self.store.set_meta('w7_runtime', dict(sentinel_mode='live'))
            rev = self.store.meta_with_revision('w7_runtime')[0]
            self.store.set_meta('w7_runtime', dict(sentinel_mode='live'))
            self.assertGreater(self.store.meta_with_revision('w7_runtime')[0], rev)

    def test_urgent_funding_breach_precedes_fault_and_book_reads(self):
        e = self.e
        pair = dict(self.pair, w7_source='sentinel', fill={'min_hedgeable_qty': '1'})
        e.executor.order = Mock(return_value=dict(state='OPEN', filled='0'))
        e._w7_resting_funding_breach = Mock(return_value=True)
        e.fetch_opening_books = Mock(side_effect=AssertionError)
        with patch.object(self.ws.bus, 'hedge_fault', side_effect=AssertionError):
            e._advance_maker(pair, urgent=True)
        e._cancel_maker.assert_called_once_with(pair, e.executor.order.return_value, 'funding_near')
        e.fetch_opening_books.assert_not_called()

    def test_resting_blacklisted_rate_cancels_without_poll(self):
        e, p = self.e, self.pair
        e._maker_stopped = e._maker_risk_breached = lambda pair: False
        e.executor.order = Mock(return_value=dict(state='OPEN', filled='0'))
        e.executor.poll_order_once = Mock()
        row = dict(rate='0.0001', interval=28800, next=self.now+10000, history_ok=True,
                   max_abs_24h='0.0001', captured_at=self.now, history_captured_at=self.now)
        p.update(w7_source='sentinel', fill={'min_hedgeable_qty': '1'}, last_poll_at=self.now,
                 funding=[row, row], expires_at=self.now+12)
        e._w7_funding = Mock(return_value=[dict(row, rate='0.006'), row])
        with patch.object(e, '_check_funding', wraps=e._check_funding) as check:
            e._step_maker(p)
            check.assert_called_once()
        e._cancel_maker.assert_called_once_with(p, e.executor.order.return_value, 'funding_near')
        e.executor.poll_order_once.assert_not_called()

    def test_resting_rechecks_after_poll_and_book(self):
        e = self.e
        e._maker_stopped = e._maker_risk_breached = lambda p: False
        order = dict(state='OPEN', filled='0')
        e.executor.order = Mock(return_value=order)
        row = dict(rate='0.0001', interval=28800, next=self.now+10000, history_ok=True,
                   max_abs_24h='0.0001', captured_at=self.now, history_captured_at=self.now)
        for stage in ('poll', 'book'):
            p = dict(self.pair, w7_source='sentinel', fill={'min_hedgeable_qty': '1'},
                     funding=[row, row], expires_at=self.now+12)
            e._w7_funding = Mock(return_value=[row, row])
            def adverse(*args, **kwargs):
                e._w7_funding.return_value = [dict(row, rate='0.006'), row]
                return order if stage == 'poll' else [Book([['100', '10']], [['101', '10']], self.now, self.now)]
            e.executor.poll_order_once = Mock(return_value=order, side_effect=adverse if stage == 'poll' else None)
            e.fetch_opening_books = Mock(side_effect=adverse)
            e._cancel_maker.reset_mock()
            e._step_maker(p)
            e._cancel_maker.assert_called_once_with(p, order, 'funding_near')
            self.assertEqual(e.fetch_opening_books.call_count, int(stage == 'book'))

    def test_lease_generation_and_revision_round_trip(self):
        lease = self.ready()
        self.e.bump_w7_generation()
        self.c._tick_w7_leases(self.c._w7)
        self.assertEqual(lease.state, READY)
        self.assertEqual(self.store.get_pair('p')['leg_routes'], self.pair['leg_routes'])
        warming = self.table.request([instrument('gate')], w7_gen=self.e._w7_gate_gen)
        for mode in ('off', 'live'):
            self.store.set_meta('w7_runtime', dict(sentinel_mode=mode))
        self.c._sync_w7_settings()
        self.assertEqual((lease.state, warming.state), (FREE, FREE))

    def test_shadow_or_terminal_pair_never_reserves_slots(self):
        self.c.sentinel = Sentinel()
        self.complete('shadow_opened')
        for state in ('SHADOW', 'CLOSED', 'FAILED', 'SKIPPED'):
            self.store.pair(dict(self.pair, state=state))
            self.complete('opened')
            self.assertEqual(self.table.snapshot_metrics()['active_slots'], 0)

    def test_runtime_revision_revokes_round_trip_even_inside_claim(self):
        self.store.set_meta('w7_runtime', dict(sentinel_mode='live'))
        self.c._sync_w7_settings()
        gen = self.e._w7_gate_gen
        with self.store.transaction():
            self.assertTrue(self.e._w7_live_allowed('live', gen))
        for mode in ('off', 'live'):
            self.store.set_meta('w7_runtime', dict(sentinel_mode=mode))
        with self.store.transaction():
            self.assertFalse(self.e._w7_live_allowed('live', gen))
        self.c._sync_w7_settings()
        self.assertEqual(self.e._w7_gate_gen, gen + 1)

    def test_adopt_hot_switch_inside_cas(self):
        lease = self.ready()
        read = self.ws.read_books
        def switch(*args, **kwargs):
            result = read(*args, **kwargs)
            self.store.set_meta('w7_runtime', dict(adopt_mode='shadow'))
            return result
        with patch.object(self.ws, 'read_books', side_effect=switch):
            result = self.e.adopt_emergency_lease('p', lease, w7_gen=self.e._w7_gate_gen)
        self.assertEqual(result['status'], 'cas_conflict')
        self.assertEqual(self.store.get_pair('p'), self.pair)

    def test_fees_alone_trigger_cold_prepare(self):
        inst = self.legs[0]
        self.c.fast_io = Mock()
        self.c.fast_io.cached_oi.return_value = {'at': self.now}
        self.c.fast_io.fee_missing.side_effect = [False, True]
        self.e._w7_funding = Mock(return_value=[dict(history_ok=True, captured_at=self.now,
                                                    history_captured_at=self.now)])
        self.assertFalse(self.c._w7_needs_cold(inst))
        self.assertTrue(self.c._w7_needs_cold(inst))
        self.c.fast_io.fee_missing.assert_called_with(inst, self.e.accounts, self.now)


    def test_async_post_leverage_reprepare(self):
        c = self.c
        c.sentinel, c.fast_io = Sentinel(), Mock()
        c._w7_pool = main.ThreadPoolExecutor(max_workers=1)
        c._w7_plan = make_plan(self.legs)
        c._w7_plan_mapping_at = self.now
        self.store.set_meta('mapping', dict(at=self.now + 1))
        initial = Future()
        initial.set_result('first')
        c._w7_pending[initial] = (self.hint, self.e._w7_gate_gen)
        self.e.ingest_sentinel = Mock(side_effect=[
            dict(status='needs_reprepare', stop_epoch=7, instruments=self.legs),
            dict(status='rejected')])
        worker = []
        c.fast_io.prepare.side_effect = lambda *a, **kw: worker.append(threading.get_ident()) or 'second'
        c._step_wave7()
        second, = c._w7_pending
        self.assertEqual(second.result(timeout=2), 'second')
        self.assertNotEqual(worker[0], threading.get_ident())
        self.assertEqual(c.fast_io.prepare.call_args.kwargs['mapping_at'], self.now)
        c._step_wave7()
        call = self.e.ingest_sentinel.call_args
        self.assertEqual(call.args[1], 'second')
        self.assertTrue(call.kwargs['post_leverage'])
        self.assertEqual(call.kwargs['expected_stop_epoch'], 7)

    def test_dual_leg_skew_and_expired_generation(self):
        lease = self.ready(skew=600)
        self.assertEqual(self.e.adopt_emergency_lease('p', lease)['status'], 'not_ready')
        self.assertEqual(self.e.adopt_emergency_lease('p', replace(lease, generation=99,
                                                                 ready_keys={self.keys[0]}))['status'], 'not_ready')
        self.assertEqual(self.store.get_pair('p'), self.pair)

    def test_restart_repairs_only_eligible_routes(self):
        p = dict(self.pair, leg_routes=dict.fromkeys(self.keys, 'ws'), ws_session='old',
                 hedge_ws_session='old', hedge_ws_epoch=[self.keys[1], 1, 1], lease_generation=4)
        retry = dict(p, id='retry', maker_phase='HEDGE_PENDING', hedge_attempts=1)
        for row in (p, dict(p, id='open', state='OPEN', maker_phase='DONE', ws_session='current'), retry):
            self.store.pair(row)
        self.assertEqual(self.e.recover_wave7_routes_on_startup(), 2)
        self.assertEqual(self.e.recover_wave7_routes_on_startup(), 0)
        for pid in ('open', 'p'):
            repaired = self.store.get_pair(pid)
            self.assertEqual(repaired['leg_routes'], self.pair['leg_routes'])
            self.assertTrue({'lease_generation', 'hedge_ws_session', 'hedge_ws_epoch'}.isdisjoint(repaired))
        self.assertEqual(self.store.get_pair('retry'), retry)

    def test_memory_hysteresis_protects_bound_and_pinned(self):
        self.c.sentinel = Sentinel()
        self.mb = 798
        self.complete('opened')
        self.assertEqual(self.c.mem_gate, 'soft')
        self.assertEqual(self.c.sentinel.snapshot_metrics()['poll_interval_s'], 3.)
        self.assertEqual(self.table.snapshot_metrics()['active_slots'], 0)
        bound = self.ready()
        pinned = self.table.request(self.legs, owner_pair_id='holding')
        self.store.pair(dict(self.pair, id='holding', state='OPEN', maker_phase='DONE'))
        self.table.tick(self.now)
        self.table.bind(bound.lease_id, 'p')
        self.table.bind(pinned.lease_id, 'holding')
        self.table.pin(pinned.lease_id, 'holding')
        idle = self.table.request(self.legs)
        reserved = self.table.request([instrument('gate')], owner_pair_id='p')
        for self.mb, gate in ((802, 'hard'), (798, 'soft'), (793, 'soft'), (792, 'normal')):
            self.c._step_wave7()
            self.assertEqual(self.c.mem_gate, gate)
            self.assertEqual(self.c.sentinel.snapshot_metrics()['paused'], gate == 'hard')
            self.assertEqual((bound.state, pinned.state, idle.state, reserved.state), (BOUND, PINNED, FREE, FREE))
        self.assertEqual(self.c.metrics()['wave7']['sentinel']['poll_interval_s'], 1.)

    def test_probe_uses_larger_reading_and_handles_missing_linux_files(self):
        with patch.object(main.Path, 'read_text', return_value=str(798 * 1024**2)) as cgroup:
            with patch('builtins.open', mock_open(read_data='VmRSS: 819200 kB\n')):
                self.assertEqual(main.read_process_memory_mb(), 800.)
            with patch('builtins.open', side_effect=OSError):
                self.assertEqual(main.read_process_memory_mb(), 798.)
                cgroup.side_effect = OSError
                self.assertEqual(main.read_process_memory_mb(), 0.)

    def test_post_review_lease_off_generation_and_terminal_release(self):
        self.c.sentinel = Sentinel()
        with patch.object(self.c.sentinel, 'record_reject', wraps=self.c.sentinel.record_reject) as reject:
            self.complete('rejected', 'closed-pair')
            reject.assert_called_once()
            self.assertEqual(reject.call_args.args[:2], self.keys)
            self.assertEqual(self.c.sentinel._cooldown_until[self.keys], reject.call_args.args[2] + 10)
            self.assertEqual(self.table.snapshot_metrics()['active_leases'], 0)
        self.complete('opened')
        lease, = self.table.find_by_pair('p')
        for inst in self.legs:
            deliver(subscribed(self.ws, inst), snapshot(inst, int(self.now * 1000)), self.now)
        self.c._step_wave7()
        self.assertEqual(lease.state, BOUND)
        queued, running = Future(), Future()
        running.set_running_or_notify_cancel()
        self.c._w7_pending.update(dict.fromkeys([queued, running], (self.hint, 1)))
        idle = self.table.request(self.legs)
        self.config.clear()
        self.c._step_wave7()
        self.assertTrue(queued.cancelled())
        self.assertEqual(self.e._w7_gate_gen, 2)
        self.assertTrue(self.c.sentinel.snapshot_metrics()['paused'])
        self.assertEqual((lease.state, idle.state), (BOUND, FREE))
        self.assertEqual((self.c.capacity_total, self.c.planner.capacity), (192, 192))
        running.set_result(object())
        self.store.pair(dict(self.store.get_pair('p'), state='CLOSED'))
        self.c._step_wave7()
        self.assertEqual(lease.state, FREE)
        self.assertFalse(self.c._w7_pending)
        self.assertEqual(self.table.snapshot_metrics()['released'], {'w7_config_changed': 1, 'pair_terminal': 1})
        self.e.ingest_sentinel.assert_called_once()

    def test_ws_peer_wall_clock_rollback_cannot_rejuvenate_receipt(self):
        peer = instrument('gate')
        self.e.ws_markets = {peer.market.key: peer}
        self.c._w7_plan = make_plan([*self.legs, peer])
        self.c.fast_io = Mock()
        self.c._w7_pool = main.ThreadPoolExecutor(max_workers=1)
        for stamps in ((), (0,), (main.time.monotonic() - 10,)):
            token = SimpleNamespace(epochs=((peer.market.key, 1, 1),), received_at=(self.now,),
                                    received_mono=stamps)
            with patch.object(self.ws, 'read_books', return_value=([Mock()], token)):
                self.c._prepare_w7(self.hint, self.e._w7_gate_gen)
            future, = self.c._w7_pending
            future.result(timeout=2)
            self.c._w7_pending.clear()
            peers = self.c.fast_io.prepare.call_args.kwargs['ws_peer_books']
            if stamps and stamps[0] > 0:
                self.assertEqual(peers['gate'][1], stamps[0])
            else:
                self.assertNotIn('gate', peers)

    def test_async_bound_peer_and_wakeup(self):
        peer = instrument('gate')
        self.e.ws_markets = {peer.market.key: peer}
        self.ws.reconcile(self.e.ws_markets, capacity=184)
        subscribed(self.ws, peer).handle(Frame(
            1, main.json.dumps(snapshot(peer, int(self.now * 1000))), self.now, main.time.monotonic()))
        _, token = self.ws.read_books([peer], self.now, max_age=1., max_skew_ms=500.)
        self.c._w7_plan = make_plan([*self.legs, peer])
        self.c.fast_io = Mock()
        self.c.fast_io.cached_oi.return_value = None
        self.c._w7_pool = main.ThreadPoolExecutor(max_workers=2)
        self.c.sentinel = Sentinel()
        release, notified = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.c.fast_io.prepare.side_effect = lambda *a, **kw: release.wait(2)
        self.c.hub.notify = lambda kind: notified.set() if kind == 'sentinel' else None
        with patch.object(self.c.sentinel, 'pop_ready', return_value=self.hint) as pop:
            self.c._step_wave7()
            self.c._step_wave7()
            self.assertEqual(pop.call_count, 2)
            self.assertEqual(len(self.c._w7_pending), 2)
            self.assertFalse(notified.is_set())
            release.set()
            self.assertTrue(notified.wait(2))
        args = self.c.fast_io.prepare.call_args.kwargs
        self.assertEqual(set(args['ws_peer_books']), {'gate'})
        book, mono, meta = args['ws_peer_books']['gate']
        self.assertGreater(mono, 0)
        self.assertEqual(meta['received_mono'], mono)
        self.assertEqual(mono, token.received_mono[0])
        self.assertEqual((meta['session'], meta['inst'], meta['received_at']), ('current', peer, book.received_at))
        self.assertEqual(meta['epoch'][0], peer.market.key)
        self.assertEqual(args['need_cold_insts'], self.legs)

    def test_hundred_candidates_and_rate_limit_storm_stay_isolated(self):
        plan, quotes = market_round({f'COIN{i}': .50 for i in range(100)}, mono=10.)
        sentinel = Sentinel(open_gate=self.e.publish_open_gate(), mono_clock=lambda: 10.)
        hints, _ = sentinel.scan(plan, quotes, self.now, 10.)
        self.assertEqual(len(hints), 2)
        self.assertTrue(sentinel.snapshot_metrics()['storm_active'])
        self.assertEqual(sentinel.scan(plan, quotes, self.now, 10.)[0], [])
        self.assertIsNone(sentinel.pop_ready(10., current_inflight=2))
        self.e.market.client = Mock()
        opener = Mock(return_value=(429, {'Retry-After': '30'}, b''))
        fast = FastIO(self.e.market, transport=LiteTransport(transport_fn=opener, mono=lambda: 10.))
        self.addCleanup(fast.close)
        for _ in range(100):
            self.assertIsNone(fast.tickers('binance', 11.))
        opener.assert_called_once()
        self.assertEqual(fast.snapshot_metrics()['circuit_open'], 99)
        self.assertFalse(self.e.market.client.mock_calls)

    def test_refresh_plan_capacity_hidden_funding_and_pending_drain(self):
        self.assertEqual((self.c.planner.capacity, self.c.capacity_total), (168, 184))
        self.store.set_meta('phase3_runtime', dict(mode=3, version=1, source='admin_api', updated_at=self.now))
        self.e.universe.eligibility_details = lambda *a, **kw: dict(category='crypto', underlying_market=None)
        self.e.active_maker_pair = lambda: None
        self.c.warmer = Mock()
        self.c.fast_io, self.c.sentinel = Mock(), Sentinel()
        self.e.market.phase3_funding = Mock(return_value=[{'source': 'cold'}])
        lease = self.ready()
        with patch.object(self.ws, 'reconcile', wraps=self.ws.reconcile) as reconcile:
            self.c.refresh()
            self.assertEqual(set(self.c._w7_plan.instruments_by_key), set(self.keys))
            self.c.fast_io.prune_oi.assert_any_call(valid_keys=self.c._w7_plan.instruments_by_key)
            self.assertEqual(self.c._w7_plan.mapping_rev, self.store.meta_with_revision('mapping')[0])
            with patch.object(self.ws, 'status_snapshot', return_value=(self.ws.topology_version(), True)):
                self.c._next_pending_drain = 0
                self.c.refresh()
            self.assertGreaterEqual(reconcile.call_count, 2)
            for call in reconcile.call_args_list:
                self.assertEqual(call.kwargs['capacity'], 184)
                self.assertTrue(set(self.keys).isdisjoint(call.kwargs['priority_keys']))
        self.assertEqual(self.ws.active_markets(), {})
        self.assertTrue(all(not list(call.args[0]) for call in self.c.warmer.reconcile.call_args_list))
        self.assertEqual(self.e._phase3_funding(self.legs, cache_only=True), [{'source': 'cold'}] * 2)
        self.assertTrue(all(self.ws.has_active_lease(k, generation=lease.generation) for k in self.keys))

    def test_hidden_funding_renewal_respects_soft_gate_and_open_gate(self):
        lease = self.ready()
        self.assertTrue(self.table.bind(lease.lease_id, 'p'))
        self.c.sentinel = Sentinel()
        self.c.fast_io = Mock()
        self.c.fast_io.cached_oi.return_value = None
        self.c._w7_pool = main.ThreadPoolExecutor(max_workers=1)
        release = threading.Event()
        self.addCleanup(release.set)
        self.c._w7_pool.submit(release.wait, 4)
        self.e.can_open = lambda: False
        self.mb = 798
        self.c._step_wave7()
        self.c._w7_renewal.result(timeout=2)
        self.c.fast_io.refresh_funding_only.assert_called_once_with(list(self.legs), force_refresh=True)
        self.c.fast_io.refresh_cold.assert_not_called()

    def test_existing_sentinel_renews_at_45_even_off_and_hard(self):
        self.config.clear()
        self.c.mem_gate = 'hard'
        self.c.fast_io = Mock()
        self.store.pair(dict(self.pair, w7_source='sentinel'))
        row = dict(history_ok=True, captured_at=self.now, history_captured_at=self.now-44)
        self.e._w7_funding = Mock(return_value=[row])
        self.c._step_wave7()
        self.c.fast_io.refresh_cold.assert_not_called()
        self.c.fast_io.refresh_funding_only.assert_not_called()
        row['history_captured_at'] -= 1
        self.c._w7_next_renew = 0
        self.c._step_wave7()
        self.c._w7_renewal.result(timeout=2)
        self.c.fast_io.refresh_funding_only.assert_called_once_with(list(self.legs), force_refresh=True)
        self.c.fast_io.refresh_cold.assert_not_called()

    def test_default_off_no_resources(self):
        c = main.Phase3Coordinator(self.e, self.store, {}, [], mem_reader=Mock(side_effect=AssertionError))
        self.addCleanup(c.stop)
        c._step_wave7()
        self.assertEqual((c.capacity_total, c.planner.capacity), (192, 192))
        self.assertIsNone(c.fast_io)
        self.assertIsNone(c.sentinel)
        self.assertNotIn('wave7', c.metrics())

    def test_w7_prepare_hot_cold_budgets_and_background_warm_lane(self):
        self.c._ensure_w7_io()
        real_io = self.c.fast_io
        self.addCleanup(real_io.close)
        self.assertEqual(real_io.transport.pool._max_workers, 6)
        self.assertEqual(real_io.transport._pending_sem._value, 24)
        self.c._w7_plan = make_plan(self.legs)
        self.c.fast_io = Mock()
        self.c.fast_io.prepare.return_value = Mock()
        with patch.object(self.c, '_w7_needs_cold', return_value=True), \
                patch.object(main.time, 'monotonic', return_value=100.0):
            self.c._prepare_w7(self.hint, self.e._w7_gate_gen)
        f_cold, = self.c._w7_pending
        f_cold.result(timeout=2)
        self.c._w7_pending.clear()
        self.assertAlmostEqual(self.c.fast_io.prepare.call_args.kwargs['deadline_mono'], 101.20, places=6)

        with patch.object(self.c, '_w7_needs_cold', return_value=False), \
                patch.object(main.time, 'monotonic', return_value=200.0):
            self.c._prepare_w7(self.hint, self.e._w7_gate_gen)
        f_hot, = self.c._w7_pending
        f_hot.result(timeout=2)
        self.c._w7_pending.clear()
        self.assertAlmostEqual(self.c.fast_io.prepare.call_args.kwargs['deadline_mono'], 200.50, places=6)

        # 验证 _drain_ready_w7_pending 校验 WS 拓扑同步、Maker 占用、临时门禁保留与精确 handoff_ms
        self.c.sentinel = Sentinel()
        self.e.ingest_sentinel = Mock(return_value=dict(status='rejected', reason='review_rejected', pair_id=None))
        with patch.object(self.c, '_w7_needs_cold', return_value=False):
            self.c._prepare_w7(self.hint, self.e._w7_gate_gen)
        done_f, = self.c._w7_pending
        done_f.result(timeout=2)
        # WS 拓扑版本未同步时必须等待 refresh()，不提前排空
        self.c._synced_ws_topology_ver = self.ws.topology_version() - 1
        self.assertFalse(self.c._drain_ready_w7_pending())
        self.e.ingest_sentinel.assert_not_called()
        self.c._synced_ws_topology_ver = self.ws.topology_version()
        # Maker 占用时不抢跑
        self.e.active_maker_pair = lambda: {'id': 'm1'}
        self.assertFalse(self.c._drain_ready_w7_pending())
        self.e.ingest_sentinel.assert_not_called()
        self.e.active_maker_pair = lambda: None
        # 临时门禁关闭（gate.allowed=False）在 drain_only=True 下保留 pending 供常规 _step_wave7 复核
        self.e.can_open = lambda: False
        self.assertTrue(self.c._drain_ready_w7_pending())
        self.e.ingest_sentinel.assert_not_called()
        self.assertIn(done_f, self.c._w7_pending)
        self.assertEqual(self.c.metrics()['wave7']['handoff_ms']['count'], 0)
        # 门禁恢复后立刻消费，且 done_stamp 在 Future 完成前已写入（无回调竞态）
        self.e.can_open = lambda: True
        self.assertTrue(self.c._drain_ready_w7_pending())
        self.e.ingest_sentinel.assert_called_once()
        self.assertEqual(self.c.metrics()['wave7']['handoff_ms']['count'], 1)

        # 验证后台预热走 background=True 独立通道
        self.c.mem_gate = 'normal'
        self.c._w7_next_warm = 0
        self.c._w7_warm.append(list(self.keys))
        self.c._warm_w7(True)
        self.c._w7_warming.result(timeout=2)
        self.c.fast_io.refresh_cold.assert_called_once_with(
            list(self.legs), accounts=self.e.accounts, background=True,
        )

        # 验证 mem_gate 进入 soft 时主动撤销在途后台预热，以及 close() 失败时保留引用并在重试后才清空
        mock_io = self.c.fast_io
        self.mb = 798
        self.c._apply_w7_mem_gate(self.c._w7)
        mock_io.cancel_background_warm.assert_called_once_with()
        mock_io.close.return_value = False
        self.assertFalse(self.c.close(timeout=.2))
        self.assertIs(self.c.fast_io, mock_io)
        self.assertIn('timeout', mock_io.close.call_args.kwargs)
        # 再次 close 仍重试并返回 False，直到真正退出才返回 True 并清空引用
        self.assertFalse(self.c.close(timeout=.2))
        mock_io.close.return_value = True
        self.assertTrue(self.c.close(timeout=.2))
        self.assertIsNone(self.c.fast_io)


if __name__ == '__main__':
    unittest.main()

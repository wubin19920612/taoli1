"""Wave 3A (stale_prefetch=live non-blocking sync grace) + Wave 3B (synchronized live-WS outlier reference) tests.

Pure stdlib unittest so this suite runs identically on both Windows pytest and Linux/WSL unittest.
"""
from collections import Counter, OrderedDict, deque
from dataclasses import replace
from decimal import Decimal
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.optw3_policy import evaluate_ws_synchronized_outlier
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store
from tools.crossex_exec.ws_books import BookView, WsBooks
from tools.fill_sim.core import Book, Market, Spec, dec


NOW = 1_797_100_000.0
MODE = 'CROSSEX_OPTW2_STALE_PREFETCH_MODE'
BIDS, ASKS = (('101', '10'),), (('102', '10'),)


def _inst(exchange, base='ETH', *, quote='USDT', raw_base=None, quantity_multiplier='1', category='crypto'):
    rb = raw_base or base
    sym = f'{rb}{quote}'
    return Instrument(
        Market(exchange, 'future', sym),
        Spec(rb, quote, '0.1', '0.1', '5', '1', '1', '100000'),
        f'{exchange.upper()}_FUTURE_{rb}_{quote}',
        '0.0001',
        category=category,
        canonical_base=base,
        quantity_multiplier=quantity_multiplier,
    )


def _book(mid, *, spread_bps='2', qty='100', ts=NOW, recv=None):
    m = dec(mid)
    half = m * dec(spread_bps) / dec('20000')
    return Book([[str(m - half), qty]], [[str(m + half), qty]], ts if recv is None else recv, ts)


def _attach_view(books, inst, *, bids=BIDS, asks=ASKS, ts=NOW, last_rx=None):
    shard, slot = books._index[inst.market.key]
    view = BookView(bids, asks, ts, ts, shard.epoch, slot.epoch)
    state = slot.new_state()
    state.ack, state.view = True, view
    shard.active = SimpleNamespace(
        states={inst.market.raw_symbol: state},
        last_rx=time.monotonic() if last_rx is None else last_rx,
    )
    return shard, slot, state


class Wave3ALiveSyncGraceTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {MODE: 'live'}, clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)
        self.now = NOW
        self.mono = 8000.0
        self.hedge = _inst('binance', 'OG')
        self.maker_inst = _inst('bybit', 'OG')
        self.legs = [self.maker_inst, self.hedge]
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        mapping = {inst.market.key: inst for inst in self.legs}
        self.e = Engine(
            self.store, SimpleNamespace(mapping=mapping), Mock(cross=None, bitget=None),
            config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: self.now,
        )
        self.addCleanup(self.e.close)
        self.books = WsBooks([self.hedge])
        self.shard, self.slot, self.state = _attach_view(self.books, self.hedge, ts=self.now, last_rx=self.mono)
        self.e.phase3_mode = 3
        self.e.risk = 'RUN'
        self.e.ws_session = 11
        self.e.phase3_version = 1
        self.e.ws_markets = mapping
        self.e.ws_books = self.books
        values = {k: rule['default'] for k, rule in SCHEMA.items()}
        values['max_book_age_seconds'] = 1
        self.hedge_epoch = (self.hedge.market.key, self.shard.epoch, self.slot.epoch)
        self.pair = dict(
            id='w3a-pair', base='OG', maker_phase='RESTING', maker_cid='m-w3a', M_seen='0',
            M_final='0', H_filled='0', hedge_attempts=0,
            instruments=[inst.dump() for inst in self.legs],
            config_at_open=dict(values=values),
            baseline_at_open='0',
            watch_pause_epoch=[0, 0],
            ws_session=11, phase3_version=1,
            hedge_ws_epoch=self.hedge_epoch, hedge_ws_session=11,
            last_books=[Book(BIDS, ASKS, self.now, self.now).to_dict()] * 2,
            fill=dict(min_hedgeable_qty='0.1', taker_fees=['.0005', '.0005'],
                      buy=dict(vwap='100'), sell=dict(vwap='101')),
            funding=[dict(next=self.now + 10000, captured_at=self.now, rate='0', interval_hours=8, history_ok=True)] * 2,
            expires_at=self.now + 12, last_poll_at=self.now, last_hedge_book_at=self.now,
            maker_reservation=dict(
                maker_leg=0, hedge_leg=1, quantity='1',
                maker_price='100', hedge_limit_price='100',
                hedge_fee_rate='.0005', maker_fee_rate='0',
            ),
        )
        self.row = dict(cid='m-w3a', state='ACK', filled='0')
        self.poll_mock = self._patch(patch.object(self.e.executor, 'poll_order_once', side_effect=lambda r: self.row))
        self._patch(patch.object(self.e.executor, 'order', side_effect=lambda cid: self.row))
        self.adapter = self._patch(patch.object(self.e.executor, 'adapter')).return_value
        self._patch(patch.object(self.e.store, 'pair'))
        self._patch(patch.object(self.e, 'active_maker_pair', side_effect=lambda: self.pair))
        self._patch(patch.object(self.e, '_maker_risk_breached', return_value=False))
        self._patch(patch.object(self.e, '_maker_stopped', return_value=False))
        self._patch(patch.object(self.e, '_runtime_current', return_value=True))
        self.notify_mock = self._patch(patch.object(self.e, '_notify_maker_step'))
        self.fetch = self._patch(patch.object(
            self.e, 'fetch_opening_books', side_effect=lambda insts, **kw: [self.rest_book()],
        ))
        self.pool = self.e._cold_prefetch_pool
        self.futures = []
        self.submit = self._patch(patch.object(self.pool, 'submit', side_effect=self._submit_recorded))
        self.e._reset_stale_order_gen(self.pair)
        self.books.bus.register_hedge(self.hedge.market.key, 'sell', max_age=1.0, limit_price='100', remaining_qty='1')

    def _patch(self, p):
        res = p.start()
        self.addCleanup(p.stop)
        return res

    def _submit_recorded(self, *args, **kwargs):
        fut = type(self.pool).submit(self.pool, *args, **kwargs)
        self.futures.append(fut)
        return fut

    def set_ws_age(self, local, exchange=None, *, feed_age=0.0):
        self.state.view = replace(
            self.state.view,
            received_at=self.now - local,
            exchange_at=self.now - (local if exchange is None else exchange),
        )
        self.shard.active.last_rx = self.mono - feed_age

    def rest_book(self, bid='101', local_age=0.0, exchange_age=0.20):
        return Book([[bid, '10']], ASKS, self.now - local_age, self.now - exchange_age)

    def advance(self, dt):
        self.now += dt
        self.mono += dt
        self.shard.active.last_rx = self.mono

    def test_urgent_cold_cache_miss_nonblocking_grace_and_rest_rescue(self):
        started = threading.Event()
        gate = threading.Event()

        def slow_rest(insts, **kw):
            started.set()
            gate.wait(2)
            return [self.rest_book(bid='101', local_age=0.01, exchange_age=0.15)]

        self.fetch.side_effect = slow_rest
        self.pair['last_poll_at'] = self.now - 1.0
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.set_ws_age(0.20, 1.05)
            t0 = time.perf_counter()
            self.assertTrue(self.e.step_maker(urgent=True))
            self.assertLess(time.perf_counter() - t0, 0.15)
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            self.poll_mock.assert_called_once()
            self.assertTrue(started.wait(1))
            self.adapter.cancel.assert_not_called()

            self.advance(0.05)
            self.set_ws_age(0.25, 1.10)
            gate.set()
            self.futures[-1].result(timeout=1)
            self.notify_mock.assert_called_once()

            self.assertTrue(self.e.step_maker())
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            self.adapter.cancel.assert_not_called()
            counts = self.e.ws_diag_metrics()['stale_prefetch']['counts']
            self.assertEqual(counts['live_sync_armed'], 1)
            self.assertEqual(counts['live_sync_submit'], 1)
            self.assertEqual(counts['live_sync_rescued'], 1)

    def test_sustained_bridge_cache_expiry_during_inflight_survives(self):
        started2 = threading.Event()
        gate2 = threading.Event()
        call_n = [0]

        def fetch_seq(insts, **kw):
            call_n[0] += 1
            if call_n[0] == 1:
                return [self.rest_book(bid='101', local_age=0.0, exchange_age=0.30)]
            started2.set()
            gate2.wait(2)
            return [self.rest_book(bid='101', local_age=0.0, exchange_age=0.15)]

        self.fetch.side_effect = fetch_seq
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.set_ws_age(0.20, 0.36)
            self.e.step_maker()
            self.futures[-1].result(timeout=1)

            self.advance(0.65)
            self.set_ws_age(1.05, 1.05)
            self.e.step_maker()
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            self.assertTrue(started2.wait(1))

            self.advance(0.08)
            self.set_ws_age(1.13, 1.13)
            self.e.step_maker()
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            self.adapter.cancel.assert_not_called()

            self.advance(0.04)
            self.set_ws_age(1.17, 1.17)
            gate2.set()
            self.futures[-1].result(timeout=1)
            self.e.step_maker()
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            counts = self.e.ws_diag_metrics()['stale_prefetch']['counts']
            self.assertGreaterEqual(counts['live_sync_wait'], 1)
            self.assertEqual(counts['live_sync_rescued'], 1)

    def test_ws_adverse_fill_and_ttl_preempt_grace_immediately(self):
        gate = threading.Event()
        self.fetch.side_effect = lambda insts, **kw: (gate.wait(2), [self.rest_book()])[1]
        self.addCleanup(gate.set)
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.set_ws_age(0.20, 1.05)
            self.e.step_maker(urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            prev = replace(self.state.view, bids=((Decimal('101'), Decimal('10')),),
                           asks=((Decimal('102'), Decimal('10')),))
            adv = replace(prev, bids=((Decimal('99'), Decimal('10')),),
                          received_at=self.now, exchange_at=self.now)
            self.state.view = adv
            self.books.bus.check_top(self.hedge.market.key, prev, adv, self.now)
            self.e.step_maker(urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(self.pair['cancel_reason'], 'maker_adverse_book')

        self.pair.update(maker_phase='RESTING', cancel_count=0, expires_at=self.now - 0.1)
        self.pair.pop('cancel_reason', None)
        self.books.bus.register_hedge(None)
        self.books.bus.register_hedge(self.hedge.market.key, 'sell', max_age=1.0, limit_price='100', remaining_qty='1')
        self.e._reset_stale_order_gen(self.pair)
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.set_ws_age(0.20, 1.05)
            self.e.step_maker(urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(self.pair['cancel_reason'], 'maker_ttl')

        self.pair.update(maker_phase='RESTING', cancel_count=0, expires_at=self.now + 12, last_poll_at=self.now - 1)
        self.pair.pop('cancel_reason', None)
        self.e._reset_stale_order_gen(self.pair)
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.set_ws_age(0.20, 1.05)
            self.row.update(state='TERMINAL', filled='0.5')
            self.e.step_maker(urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'HEDGE_PENDING')

    def test_grace_fails_closed_on_rest_stale_late_deadline_timeout_and_per_gen_cap(self):
        # Subcase A: REST returns stale -> 1-shot cancel immediately upon completion.
        self.fetch.side_effect = lambda insts, **kw: [self.rest_book(exchange_age=1.20)]
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.set_ws_age(0.20, 1.05)
            self.e.step_maker(urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            self.futures[-1].result(timeout=1)
            self.advance(0.05)
            self.set_ws_age(0.25, 1.10)
            self.e.step_maker()
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(self.pair['cancel_reason'], 'maker_hedge_book_stale')

        # Subcase B (Codex P1 #3): Late REST arrives AFTER 350ms grace deadline -> MUST reject sync_expired, NOT rescue!
        gate = threading.Event()
        self.fetch.side_effect = lambda insts, **kw: (gate.wait(2), [self.rest_book(bid='101', exchange_age=0.05)])[1]
        self.pair.update(id='w3a-late', maker_phase='RESTING', cancel_count=0, expires_at=self.now + 12)
        self.pair.pop('cancel_reason', None)
        self.e._reset_stale_order_gen(self.pair)
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            self.set_ws_age(0.20, 1.05)
            self.e.step_maker(urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'RESTING')
            self.advance(0.40)  # Past 0.35s grace deadline BEFORE REST completes!
            gate.set()
            self.futures[-1].result(timeout=1)
            self.set_ws_age(0.60, 1.45)
            self.e.step_maker()
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(self.pair['cancel_reason'], 'maker_hedge_book_stale')
            self.assertGreaterEqual(self.e.ws_diag_metrics()['stale_prefetch']['counts']['live_sync_timeout'], 1)

        # Subcase C (Codex P1 #4): Same gen exceeds per-gen sync budget (3) -> 4th miss cancels immediately!
        self.fetch.side_effect = lambda insts, **kw: [self.rest_book(bid='101', exchange_age=0.05)]
        self.pair.update(id='w3a-cap', maker_phase='RESTING', cancel_count=0, expires_at=self.now + 30)
        self.pair.pop('cancel_reason', None)
        self.e._reset_stale_order_gen(self.pair)
        with patch('tools.crossex_exec.engine.time.monotonic', side_effect=lambda: self.mono), \
             patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: self.mono):
            for i in range(3):
                self.set_ws_age(0.20, 1.05)
                self.e.step_maker(urgent=True)
                self.assertEqual(self.pair['maker_phase'], 'RESTING', f'cycle {i}')
                self.futures[-1].result(timeout=1)
                self.advance(0.05)
                self.set_ws_age(0.25, 1.10)
                self.e.step_maker()
                self.assertEqual(self.pair['maker_phase'], 'RESTING', f'rescued {i}')
                # Expire REST cache cleanly for next separate gap.
                self.advance(1.10)
            # 4th cold cache miss in same gen -> budget exhausted -> immediate cancel!
            self.set_ws_age(0.20, 1.05)
            self.e.step_maker(urgent=True)
            self.assertEqual(self.pair['maker_phase'], 'CANCEL_PENDING')
            self.assertEqual(self.pair['cancel_reason'], 'maker_hedge_book_stale')


def _bare_optw3_engine():
    eng = Engine.__new__(Engine)
    eng.clock = lambda: NOW
    eng._ws_optw3_diag = Counter()
    eng._ws_funnel = Counter()
    eng._ws_retry_lock = threading.Lock()
    eng._ws_recent = {}
    eng._ws_indep_reject = OrderedDict()
    eng._ws_post_gate_funding_reject = OrderedDict()
    eng._ws_preflight_retry = OrderedDict()
    eng._ws_retry_ready = set()
    eng.ws_books = None
    eng.ws_markets = {}
    eng.ws_counts = Counter()
    eng.ws_diag_counts = Counter()
    eng.ws_latency = {k: deque(maxlen=16) for k in (
        'local_receipt_to_review', 'local_receipt_to_write', 'rx_to_enqueue',
        'enqueue_to_review', 'first_enqueue_to_review')}
    eng.universe = SimpleNamespace(eligibility=lambda inst: ('crypto', 'confirmed'), mappings=lambda: [])
    eng.market = SimpleNamespace(mapping={}, _last_ticker_rows={})
    eng.baseline = SimpleNamespace(
        short_window_assessment=lambda *a, **k: dict(active=False, b10m_bps=None, sample_count=0),
    )
    eng.phase3_mode = 3
    eng.opening_limits = OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '6'})
    return eng


class Wave3BSynchronizedOutlierTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        for k in ('CROSSEX_OPTW3_WS_PEER_REFRESH', 'CROSSEX_OPTW3_PEER_CONSENSUS',
                  'CROSSEX_OPTW3_MISSING_LEG_REF', 'CROSSEX_OPTW3_FAVORABLE_FUNDING'):
            os.environ.pop(k, None)

    def test_market_drift_and_2pct_jump_rescued_with_4v_sync_snapshot(self):
        os.environ['CROSSEX_OPTW3_WS_PEER_REFRESH'] = 'live'
        eng = _bare_optw3_engine()
        buy_i, sell_i = _inst('binance', 'H'), _inst('bybit', 'H')
        okx_i, gate_i = _inst('okx', 'H'), _inst('gate', 'H')
        eng.market.mapping = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i)}
        eng.ws_markets = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i)}

        peer_books = {
            okx_i.market.key: _book('100.20', ts=NOW - 0.12),
            gate_i.market.key: _book('100.21', ts=NOW - 0.18),
        }
        eng.ws_books = SimpleNamespace(read_books=lambda insts, now, **kw: ([peer_books[insts[0].market.key]], None))
        limits = OpeningLimits()
        books = [_book('100.20', ts=NOW - 0.05), _book('100.55', ts=NOW - 0.08)]
        refs = dict(at=NOW - 25, mids={
            'binance': '100.00', 'bybit': '100.00', 'okx': '100.00', 'gate': '100.00', 'bitget': '100.00',
        })
        ev = eng._check_outlier(limits, (buy_i, sell_i), books, refs, dec('32'), NOW)
        self.assertEqual(ev['outlier_exchange'], 'bybit')
        self.assertEqual(ev['optw3_rule'], 'ws_peer_refresh')
        self.assertEqual(ev['optw3_subreason'], 'ws_sync_snapshot')
        self.assertAlmostEqual(ev['reference_at'], NOW - 0.18, places=6)
        self.assertEqual(ev['optw3_sync_assembled_at'], NOW)
        self.assertEqual(ev['optw3_sync_venues'], ['binance', 'bybit', 'gate', 'okx'])
        self.assertEqual(ev['optw3_missing_venues'], ['bitget'])
        self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_sync_snapshot'], 1)

        # Full-market +2% jump with single-venue spike -> rescued; without spike -> rejected.
        peer_books[okx_i.market.key] = _book('102.00', ts=NOW - 0.10)
        peer_books[gate_i.market.key] = _book('102.01', ts=NOW - 0.15)
        ev2 = eng._check_outlier(
            limits, (buy_i, sell_i),
            [_book('102.00', ts=NOW - 0.05), _book('102.36', ts=NOW - 0.06)],
            refs, dec('32'), NOW,
        )
        self.assertEqual(ev2['outlier_exchange'], 'bybit')
        with self.assertRaises(AdmissionError):
            eng._check_outlier(
                limits, (buy_i, sell_i),
                [_book('102.00', ts=NOW - 0.05), _book('102.02', ts=NOW - 0.06)],
                refs, dec('2'), NOW,
            )

    def test_codex_counterexamples_near_threshold_2v2_skew_and_post_ratio_ts(self):
        limits = OpeningLimits()
        mids = {'binance': '100', 'bybit': '100', 'okx': '100', 'gate': '100'}
        # Near-threshold 2-vs-2: legs 99.84 / 100.02, peers 99.93 / 100.04 (peers span 11 bps > 10 bps).
        ev, sub, valid_sync = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'), [_book('99.84', ts=NOW), _book('100.02', ts=NOW)], mids,
            {'okx': dec('99.93'), 'gate': dec('100.04')}, dec('16'), limits, now=NOW, ref_at=NOW, min_live_peers=2,
        )
        self.assertIsNone(ev)
        self.assertEqual(sub, 'ws_sync_peer_range_gt_10')
        self.assertIsNotNone(valid_sync)

        # Obvious 2-vs-2 split.
        ev2, sub2, _ = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'), [_book('99.70', ts=NOW), _book('100.30', ts=NOW)], mids,
            {'okx': dec('99.70'), 'gate': dec('100.30')}, dec('55'), limits, now=NOW, ref_at=NOW, min_live_peers=2,
        )
        self.assertIsNone(ev2)
        self.assertEqual(sub2, 'ws_sync_peer_range_gt_10')

        # Normal leg differs >10 bps from one peer even when peers agree within 8 bps.
        ev3, sub3, _ = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'), [_book('99.97', ts=NOW), _book('100.40', ts=NOW)], mids,
            {'okx': dec('100.00'), 'gate': dec('100.08')}, dec('40'), limits, now=NOW, ref_at=NOW, min_live_peers=2,
        )
        self.assertIsNone(ev3)
        self.assertEqual(sub3, 'ws_sync_normal_range_gt_10')

        # Codex P2 #5: NaN/Inf/exceeded skew_ms is rejected inside pure policy!
        for bad_skew in (float('nan'), float('inf'), 600.0):
            ev_s, sub_s, _ = evaluate_ws_synchronized_outlier(
                ('binance', 'bybit'), [_book('100.20', ts=NOW), _book('100.55', ts=NOW)], mids,
                {'okx': dec('100.20'), 'gate': dec('100.20')}, dec('30'), limits,
                now=NOW, ref_at=NOW, sync_skew_ms=bad_skew, min_live_peers=2,
            )
            self.assertIsNone(ev_s)
            self.assertEqual(sub_s, 'ws_sync_skew_exceeded')

        # Codex P2 #4: Ratio-guard-rejected peer's old timestamp MUST NOT pollute final ref_at/skew_ms!
        mids5 = dict(mids, bitget='100')
        ev4, sub4, _ = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'), [_book('100.20', ts=NOW - 0.05), _book('100.55', ts=NOW - 0.05)], mids5,
            {'okx': dec('100.20'), 'gate': dec('100.20'), 'bitget': dec('99999')},
            dec('30'), limits, now=NOW, ref_at=NOW - 0.90, min_live_peers=2,
            leg_ts=(NOW - 0.05, NOW - 0.05),
            peer_ts={'okx': NOW - 0.10, 'gate': NOW - 0.12, 'bitget': NOW - 0.90},
        )
        self.assertEqual(sub4, 'ws_sync_ok')
        self.assertAlmostEqual(ev4['reference_at'], NOW - 0.12, places=6)
        self.assertAlmostEqual(ev4['optw3_sync_skew_ms'], 70.0, places=2)

    def test_a2_authoritative_over_a1_optimal_skew_window_3v_shadow_and_cache_binding(self):
        os.environ['CROSSEX_OPTW3_WS_PEER_REFRESH'] = 'live'
        os.environ['CROSSEX_OPTW3_PEER_CONSENSUS'] = 'live'
        eng = _bare_optw3_engine()
        buy_i, sell_i = _inst('binance', 'OG'), _inst('bybit', 'OG')
        okx_i, gate_i, bitget_i = _inst('okx', 'OG'), _inst('gate', 'OG'), _inst('bitget', 'OG')
        eng.market.mapping = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i, bitget_i)}
        eng.ws_markets = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i, bitget_i)}
        limits = OpeningLimits({'CROSSEX_MAX_BOOK_SKEW_MS': '100'})

        # 1) Codex P2 #3: Optimal skew window with legs at 0ms, max_skew=100ms, peers at -49/+52/+60ms -> keeps +52/+60ms!
        t_base = NOW - 0.20
        peer_books = {
            bitget_i.market.key: _book('100.20', ts=t_base - 0.049),
            okx_i.market.key: _book('100.20', ts=t_base + 0.052),
            gate_i.market.key: _book('100.20', ts=t_base + 0.060),
        }
        eng.ws_books = SimpleNamespace(read_books=lambda insts, now, **kw: ([peer_books[insts[0].market.key]], None))
        refs_opt = dict(at=NOW - 20, mids={
            'binance': '100.00', 'bybit': '100.00', 'okx': '100.00', 'gate': '100.00', 'bitget': '100.00',
        })
        ev_opt = eng._check_outlier(
            limits, (buy_i, sell_i),
            [_book('100.20', ts=t_base), _book('100.55', ts=t_base)],
            refs_opt, dec('32'), NOW,
        )
        self.assertEqual(ev_opt['optw3_refreshed_peers'], ['gate', 'okx'])
        self.assertAlmostEqual(ev_opt['optw3_sync_skew_ms'], 60.0, places=1)

        # 2) Codex P1 #1: A2 rejects live 2-vs-2 split (okx=100.00, gate=100.30) -> old A1 MUST NOT bypass A2!
        limits500 = OpeningLimits()
        eng.ws_markets = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i)}
        peer_books[okx_i.market.key] = _book('100.00', ts=NOW - 0.10)
        peer_books[gate_i.market.key] = _book('100.30', ts=NOW - 0.10)
        # Stale snapshot had ONLY okx as old outlier (100.25), while gate was 100.00 in stale snapshot -> A1 alone would refresh okx->100.00 and FALSELY PASS!
        refs_a1_bypass = dict(at=NOW - 15, mids={
            'binance': '100.00', 'bybit': '100.50', 'okx': '100.25', 'gate': '100.00', 'bitget': '100.00',
        })
        with self.assertRaises(AdmissionError):
            eng._check_outlier(
                limits500, (buy_i, sell_i),
                [_book('100.00', ts=NOW - 0.10), _book('100.50', ts=NOW - 0.10)],
                refs_a1_bypass, dec('45'), NOW,
            )
        self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_peer_refresh'], 0)
        self.assertEqual(eng._ws_optw3_diag['live_rescued:peer_consensus_5v'], 0)

        # 3) 3v shadow-only & unrefreshed old outlier peer reject.
        peer_books[okx_i.market.key] = _book('100.20', ts=NOW - 0.55)
        peer_books[gate_i.market.key] = _book('100.20', ts=NOW - 0.02)
        with self.assertRaises(AdmissionError):
            eng._check_outlier(
                limits500, (buy_i, sell_i),
                [_book('100.20', ts=NOW - 0.30), _book('100.55', ts=NOW - 0.25)],
                refs_opt, dec('32'), NOW,
            )
        self.assertEqual(eng._ws_optw3_diag['shadow_rescued:ws_sync_snapshot_3v'], 1)

        # 4) Codex P1 #2: _sync_cache locks both snapshot AND chosen path across excess & raw_excess dual check!
        peer_books[okx_i.market.key] = _book('100.20', ts=NOW - 0.10)
        peer_books[gate_i.market.key] = _book('100.20', ts=NOW - 0.10)
        cache = {}
        ev_a = eng._check_outlier(
            limits500, (buy_i, sell_i),
            [_book('100.20', ts=NOW - 0.10), _book('100.55', ts=NOW - 0.10)],
            refs_opt, dec('30'), NOW, _sync_cache=cache,
        )
        peer_books[okx_i.market.key] = _book('100.55', ts=NOW - 0.10)
        ev_b = eng._check_outlier(
            limits500, (buy_i, sell_i),
            [_book('100.20', ts=NOW - 0.10), _book('100.55', ts=NOW - 0.10)],
            refs_opt, dec('34'), NOW, record_diag=False, _sync_cache=cache,
        )
        self.assertEqual(ev_a['reference_median'], ev_b['reference_median'])
        self.assertEqual(ev_a['reference_at'], ev_b['reference_at'])
        self.assertEqual(cache['chosen_path'], 'a2_sync')


if __name__ == '__main__':
    unittest.main()

"""OptM 性能优化的精确一致性、边界与回归测试。"""
from array import array
from decimal import Decimal, DivisionByZero, localcontext
import random
from statistics import median
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec import admission, baseline, maker
from tools.crossex_exec.baseline import (
    Baseline,
    _LazyReversedValues,
    _exact_order_at,
    median_deviation,
)
from tools.crossex_exec.baseline_cache import LazySortedValues, build_indexed_window
from tools.crossex_exec.policy import BinanceCategory, Instrument
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.crossex_exec.ws_books import BookView, WsBooks
from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.fill_sim.core import Book, Market, Spec, dec


def _legacy_mad(values, center):
    return median(abs(v - center) for v in values)


def _make_inst(exchange, base='RIVER', *, tick='0.001', qty_step='1', min_qty='1',
               min_notional='5', category='crypto', multiplier='1', mapping_id=None):
    raw = (f'{base}_USDT' if exchange == 'gate'
           else f'{base}-USDT-SWAP' if exchange == 'okx' else f'{base}USDT')
    market = Market(exchange, 'future', raw)
    spec = Spec(base, 'USDT', '1', qty_step, min_qty, min_notional, '1', '100000')
    sym = raw if exchange == 'bitget' else f'{exchange.upper()}_FUTURE_{base}_USDT'
    return Instrument(market, spec, sym, tick, category=category,
                      quantity_multiplier=multiplier, mapping_id=mapping_id)


def _build_lazy(val_strs):
    stamps = array('d', [1000.0 + i * 30.0 for i in range(len(val_strs))])
    built = build_indexed_window(stamps, val_strs)
    assert built is not None
    _, vb, off, ord_, base_off, base_seq, _ = built
    return LazySortedValues(vb, off, ord_, base_seq, base_off)


class OptMBaselineParityTests(unittest.TestCase):
    def test_median_deviation_exact_scale_parity_and_no_all_values_fallback(self):
        cases = [
            ['0', '0.0', '0.00', '0.000', '0.0'],
            ['0.00', '0', '0.0', '0.000'],
            ['1.0', '1.00', '2.0', '2.00', '3.0', '3.00'],
            ['1.00', '2.0', '2.00', '3.0', '3.000', '4.0'],
            ['-5.0', '0.00', '5.000', '-5.00', '5.0', '0'],
            ['10000000000000000000000000000', '1', '2', '3', '10000000000000000000000000000'],
            ['1.234567890123456789012345678', '1.234567890123456789012345679',
             '1.234567890123456789012345678', '1.234567890123456789012345677'],
        ]
        rng = random.Random(20261205)
        for length in (1, 2, 3, 4, 5, 16, 17, 64, 65, 300, 301):
            pool = ['0', '0.0', '0.00', '1.5', '1.50', '-1.5', '-1.50', '3.25', '-3.25', '10.000']
            cases.append([rng.choice(pool) for _ in range(length)])
        for val_strs in cases:
            lazy = _build_lazy(val_strs)
            vals = [Decimal(s) for s in val_strs]
            n = len(vals)
            center = median((lazy[n // 2],)) if n % 2 else median((lazy[n // 2 - 1], lazy[n // 2]))
            legacy_center = median(vals)
            self.assertEqual(str(center), str(legacy_center))
            got = median_deviation(lazy.all_values, lazy, center)
            want = _legacy_mad(vals, legacy_center)
            self.assertEqual(str(got), str(want))
            self.assertIsNone(lazy._all, 'O(log N) tie-resolver must not invoke all_values()')

    def test_reversed_lazy_exact_parity_and_unchanged_cache_hit(self):
        rng = random.Random(42)
        pool = ['0', '0.0', '0.00', '-12.5', '-12.50', '12.5', '12.50', '0.001', '-0.001', '50.123456']
        for length in (1, 2, 3, 4, 5, 20, 21, 120, 121):
            val_strs = [rng.choice(pool) for _ in range(length)]
            lazy = _build_lazy(val_strs)
            rev_view = _LazyReversedValues(lazy)
            n = len(rev_view)
            got_c = (_exact_order_at(rev_view, n // 2) if n % 2
                     else median((_exact_order_at(rev_view, n // 2 - 1), _exact_order_at(rev_view, n // 2))))
            got_m = median_deviation(rev_view.all_values, rev_view, got_c)
            rev_legacy = [(1 / (1 + Decimal(s) / 10000) - 1) * 10000 for s in val_strs]
            want_c = median(rev_legacy)
            want_m = _legacy_mad(rev_legacy, want_c)
            self.assertEqual(str(got_c), str(want_c))
            self.assertEqual(str(got_m), str(want_m))
            self.assertIsNone(lazy._all)

        # Verify Baseline.status(buy > sell) after forward round uses lazy reversed path
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 't.db')
            try:
                now = 100000.0
                bl = Baseline(store, lambda: now)
                rows = [('BTC|binance|okx', int((now - i * 30) // 30), now - i * 30,
                         pool[i % len(pool)]) for i in range(40, -1, -1)]
                store.add_baseline_samples(rows, now)
                fwd = bl.status('BTC', 'binance', 'okx', now)
                self.assertIsNotNone(fwd)
                # Now query reversed on unchanged cache (reversed_stats initially None)
                entry = bl._cache.get('BTC|binance|okx')
                self.assertIsNone(entry.reversed_stats)
                rev = bl.status('BTC', 'okx', 'binance', now, persist_unchanged=False)
                rev_legacy = [(1 / (1 + Decimal(r[3]) / 10000) - 1) * 10000 for r in rows]
                want_c = median(rev_legacy)
                want_m = _legacy_mad(rev_legacy, want_c)
                self.assertEqual(rev['baseline_bps'], str(want_c))
                self.assertEqual(rev['mad_bps'], str(want_m))
                # Verify reversed_stats is now cached on entry
                entry2 = bl._cache.get('BTC|binance|okx')
                self.assertEqual(entry2.reversed_stats,
                                 dict(baseline_bps=str(want_c), mad_bps=str(want_m)))
            finally:
                store.close()

    def test_reversed_fallback_below_floor(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 't.db')
            try:
                now = 100000.0
                bl = Baseline(store, lambda: now)
                rows = [('BTC|binance|okx', int((now - 60) // 30), now - 60, '-15000'),
                        ('BTC|binance|okx', int((now - 30) // 30), now - 30, '10')]
                store.add_baseline_samples(rows, now)
                rev = bl.status('BTC', 'okx', 'binance', now)
                rev_legacy = [(1 / (1 + Decimal(r[3]) / 10000) - 1) * 10000 for r in rows]
                self.assertEqual(rev['baseline_bps'], str(median(rev_legacy)))
            finally:
                store.close()

    def test_reversed_pole_raises_division_by_zero_like_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 't.db')
            try:
                now = 100000.0
                bl = Baseline(store, lambda: now)
                vals = ['-9999.9999999999999999999999995'] + [str(i) for i in range(1, 20)]
                rows = [('BTC|binance|okx', int((now - (len(vals) - i) * 30) // 30),
                         now - (len(vals) - i) * 30, v) for i, v in enumerate(vals)]
                store.add_baseline_samples(rows, now)
                bl.status('BTC', 'binance', 'okx', now)
                with self.assertRaises(DivisionByZero):
                    bl.status('BTC', 'okx', 'binance', now, persist_unchanged=False)
                # With DivisionByZero trap disabled, falls back cleanly to exact legacy result
                with localcontext() as ctx:
                    ctx.traps[DivisionByZero] = False
                    rev = bl.status('BTC', 'okx', 'binance', now, persist_unchanged=False)
                    rev_legacy = [(1 / (1 + Decimal(v) / 10000) - 1) * 10000 for v in vals]
                    self.assertEqual(rev['baseline_bps'], str(median(rev_legacy)))
            finally:
                store.close()


class OptMAdmissionAndMakerTests(unittest.TestCase):
    def test_book_time_and_limits_avoid_to_dict(self):
        class NoToDictBook(Book):
            def to_dict(self):
                raise AssertionError('to_dict must not be called for direct Book attributes')

        now = 1000.0
        b0 = NoToDictBook([['100', '10']], [['100.1', '10']], now - 0.1, now - 0.2)
        b1 = NoToDictBook([['100.2', '10']], [['100.3', '10']], now - 0.1, None)
        self.assertEqual(admission.book_time(b0), dec(now - 0.2))
        self.assertEqual(admission.book_time(b1), dec(now - 0.1))
        limits = admission.OpeningLimits()
        skew = limits.books([b0, b1], now)
        self.assertEqual(skew, dec('100.0'))

        # Dict, Mock(to_dict=...) & to_dict-only fallback remain intact
        d0 = {'received_at': now - 0.1, 'exchange_at': now - 0.2}
        class LegacyOnly:
            def to_dict(self):
                return {'received_at': now - 0.1, 'exchange_at': now - 0.25}
        mock_book = Mock(to_dict=lambda: {'received_at': now - 0.1, 'exchange_at': now - 0.15})
        self.assertEqual(admission.book_time(d0), dec(now - 0.2))
        self.assertEqual(admission.book_time(mock_book), dec(now - 0.15))
        self.assertEqual(limits.books([d0, LegacyOnly()], now), dec('50.0'))
        self.assertEqual(limits.books([d0, mock_book], now), dec('50.0'))

    def test_quote_maker_short_circuit_skips_size_plan_and_preserves_oi_and_gap(self):
        now = 10000.0
        insts = [_make_inst('bitget', tick='0.001'), _make_inst('okx', tick='0.0001')]
        books = [
            Book([['0.511', '500'], ['0.510', '500']], [['0.512', '500']], now - 0.05, now - 0.05),
            Book([['0.5112', '500'], ['0.5110', '500']], [['0.5115', '500']], now - 0.05, now - 0.05),
        ]
        funding = [
            {'rate': '0.0001', 'interval': 28800, 'next': now + 7200, 'captured_at': now - 5, 'history_ok': True, 'max_abs_24h': '0.0002'},
            {'rate': '0.0001', 'interval': 28800, 'next': now + 7200, 'captured_at': now - 5, 'history_ok': True, 'max_abs_24h': '0.0002'},
        ]
        values = {
            'min_quote_volume_usd': 500000, 'order_usd_max': 50, 'maker_order_usd_max': 15,
            'maker_hedge_buffer_bps': 2, 'maker_min_hedge_depth_mult': 3,
            'depth_fraction': 0.2, 'oi_fraction': 0.0005, 'min_excess_bps': 8,
            'min_target_net_bps': 2, 'convergence_fraction': 0.7, 'funding_stress_seconds': 600,
        }
        ois = [
            {'unit_verified': True, 'market_key': insts[0].market.key, 'at': now - 10, 'usd': '10000000'},
            {'unit_verified': True, 'market_key': insts[1].market.key, 'at': now - 10, 'usd': '10000000'},
        ]
        fees = ['0.0006', '0.00035']
        mfees = {insts[0].market.key: '0.0002', insts[1].market.key: '0.00014'}

        # Spread is tiny (~+3.9 bps vs ~15 bps fees): size_plan must NOT be called!
        with patch('tools.crossex_exec.maker.size_plan', side_effect=AssertionError('should short-circuit')):
            with self.assertRaises(ValueError) as ctx:
                maker.quote_maker(insts, books, fees, mfees, funding, ['10000000', '10000000'],
                                  '0', values, '300', '150', ois, now)
        self.assertEqual(str(ctx.exception), 'review_rejected')
        self.assertGreater(ctx.exception.top_gap_bps, 0)

        # Invalid OI must still raise oi_missing even when short-circuiting!
        with patch('tools.crossex_exec.maker.size_plan', side_effect=AssertionError('should validate oi before size_plan')):
            with self.assertRaises(ValueError) as ctx_oi:
                maker.quote_maker(insts, books, fees, mfees, funding, ['10000000', '10000000'],
                                  '0', values, '300', '150', [None, None], now)
        self.assertEqual(str(ctx_oi.exception), 'oi_missing')

        # Profitable spread must still run size_plan and produce valid quote!
        good_books = [
            Book([['0.511', '500'], ['0.510', '500']], [['0.512', '500']], now - 0.05, now - 0.05),
            Book([['0.5140', '500'], ['0.5138', '500']], [['0.5145', '500']], now - 0.05, now - 0.05),
        ]
        q = maker.quote_maker(insts, good_books, fees, mfees, funding, ['10000000', '10000000'],
                              '0', values, '300', '150', ois, now)
        self.assertEqual(q['maker_leg'], 0)
        self.assertGreater(dec(q['net_bps']), 8)

    def test_quote_maker_non_monotone_high_maker_fee_and_negative_cap_parity(self):
        now = 10000.0
        insts = [_make_inst('bitget', tick='0.01', qty_step='0.01', min_qty='0.01'),
                 _make_inst('okx', tick='0.01', qty_step='0.01', min_qty='0.01')]
        books = [
            Book([['99.90', '100']], [['100.00', '0.01'], ['100.09', '100']], now - 0.05, now - 0.05),
            Book([['100.05', '100']], [['100.10', '100']], now - 0.05, now - 0.05),
        ]
        funding = [
            {'rate': '0', 'interval': 28800, 'next': now + 7200, 'captured_at': now - 5, 'history_ok': True, 'max_abs_24h': '0'},
            {'rate': '0', 'interval': 28800, 'next': now + 7200, 'captured_at': now - 5, 'history_ok': True, 'max_abs_24h': '0'},
        ]
        values = {
            'min_quote_volume_usd': 500000, 'order_usd_max': 150, 'maker_order_usd_max': 150,
            'maker_hedge_buffer_bps': 10, 'maker_min_hedge_depth_mult': 2,
            'depth_fraction': 0.5, 'oi_fraction': 0.005, 'min_excess_bps': 8,
            'min_target_net_bps': 4000.5, 'convergence_fraction': 0.5, 'funding_stress_seconds': 600,
        }
        ois = [{'unit_verified': True, 'market_key': i.market.key, 'at': now - 10, 'usd': '10000000'} for i in insts]
        # var_fee = 0.6 + 0 >= frac = 0.5 -> must NOT short-circuit!
        q = maker.quote_maker(insts, books, ['0', '0'], {insts[1].market.key: '0.6'},
                              funding, ['10000000', '10000000'], '-20000', values, '300', '150', ois, now)
        self.assertEqual(q['maker_leg'], 1)
        self.assertGreater(dec(q['target_net_bps']), dec('4000.5'))

        # Negative maker_order_usd_max must still raise invalid_price_or_step (not review_rejected/oi_missing)
        bad_vals = dict(values, maker_order_usd_max=-1, min_target_net_bps=2)
        with self.assertRaises(ValueError) as ctx:
            maker.quote_maker(insts, books, ['0.00035', '0.00035'], {insts[0].market.key: '0.0002'},
                              funding, ['10000000', '10000000'], '0', bad_vals, '300', '150', [None, None], now)
        self.assertEqual(str(ctx.exception), 'invalid_price_or_step')


class OptMWsBooksAndControllerTests(unittest.TestCase):
    def test_ws_check_books_and_unit_fast_path(self):
        a = _make_inst('binance', 'BTC', tick='0.1', qty_step='0.001', min_qty='0.001')
        b = _make_inst('okx', 'BTC', tick='0.1', qty_step='0.001', min_qty='0.001')
        bus = CandidateBus()
        ws = WsBooks([a, b], bus=bus)
        now = 1000.0
        for inst, bid, ask in ((a, Decimal('100.10'), Decimal('100.20')),
                               (b, Decimal('100.50'), Decimal('100.60'))):
            shard, slot = ws._index[inst.market.key]
            state = SimpleNamespace(
                ack=True,
                epoch=slot.epoch,
                revision=1,
                view=BookView(((bid, Decimal('2.50')),), ((ask, Decimal('3.00')),),
                              now - 0.05, now - 0.05, shard.epoch, slot.epoch, int((now - 0.05) * 1000)),
            )
            shard.active = SimpleNamespace(states={inst.market.raw_symbol: state})
        ok, tok1 = ws.check_books([a, b], now)
        self.assertTrue(ok)
        books, tok2 = ws.read_books([a, b], now)
        self.assertEqual(tok1, tok2)
        self.assertEqual(books[0].bids, [['100.10', '2.50']])
        self.assertEqual(books[1].asks, [['100.60', '3.00']])
        # Verify CandidateBus.pop uses check_books instead of read_books
        self.assertEqual(bus._checker, ws.check_books)
        # Stale check returns exact same failure reason
        res_stale, rsn = ws.check_books([a, b], now + 5.0)
        self.assertIsNone(res_stale)
        self.assertEqual(rsn, 'book_stale')

    def test_phase3_select_cache_and_invalidation(self):
        a = _make_inst('binance', 'BTC', tick='0.1', qty_step='0.001', min_qty='0.001',
                       category=BinanceCategory.VERIFIED_CRYPTO)
        b = _make_inst('okx', 'BTC', tick='0.1', qty_step='0.001', min_qty='0.001', category='crypto')
        c = _make_inst('binance', 'ETH', tick='0.1', qty_step='0.001', min_qty='0.001',
                       category=BinanceCategory.VERIFIED_CRYPTO)
        d = _make_inst('okx', 'ETH', tick='0.1', qty_step='0.001', min_qty='0.001', category='crypto')
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 't.db')
            try:
                store.set_meta('market_tickers', {
                    a.market.key: {'mid': '100', 'volume': '10000000', 'at': 1000.0, 'received_at': 1000.0, 'volume_basis': 'quote_volume'},
                    b.market.key: {'mid': '100', 'volume': '10000000', 'at': 1000.0, 'received_at': 1000.0, 'volume_basis': 'quote_volume'},
                    c.market.key: {'mid': '100', 'volume': '5000000', 'at': 1000.0, 'received_at': 1000.0, 'volume_basis': 'quote_volume'},
                    d.market.key: {'mid': '100', 'volume': '5000000', 'at': 1000.0, 'received_at': 1000.0, 'volume_basis': 'quote_volume'},
                })
                calls = []
                def fake_elig(inst, *, catalog, decisions):
                    calls.append((inst.market.key, type(inst.category)))
                    return {'category': 'crypto', 'underlying_market': None}
                engine = SimpleNamespace(
                    market=SimpleNamespace(mapping={i.market.key: i for i in (a, b, c, d)}),
                    universe=SimpleNamespace(eligibility_details=fake_elig),
                    bases=None,
                )
                ctrl = Phase3Coordinator(engine, store, {}, [])
                m1, _ = ctrl._select()
                self.assertEqual(len(m1), 4)
                self.assertEqual(len(calls), 4)
                # Second call with unchanged catalog/decisions/mappings skips eligibility_details
                m2, _ = ctrl._select()
                self.assertEqual(m1, m2)
                self.assertEqual(len(calls), 4)
                # Switching BinanceCategory.VERIFIED_CRYPTO -> plain 'crypto' invalidates cache!
                a_plain = _make_inst('binance', 'BTC', tick='0.1', qty_step='0.001', min_qty='0.001',
                                     category='crypto')
                engine.market.mapping[a.market.key] = a_plain
                ctrl._select()
                self.assertEqual(len(calls), 8)
                # Changing universe_decisions invalidates cache!
                store.set_meta('universe_decisions', {'BTC': {'excluded': True}})
                ctrl._select()
                self.assertEqual(len(calls), 12)
                # In-place mutation of Instrument in catalog invalidates cache!
                a_plain.category = 'pre_ipo'
                ctrl._select()
                self.assertEqual(len(calls), 16)
                # Replacing universe.eligibility_details invalidates cache!
                engine.universe.eligibility_details = lambda inst, *, catalog, decisions: (
                    calls.append((inst.market.key, 'v2')) or {'category': 'crypto', 'underlying_market': None}
                )
                ctrl._select()
                self.assertEqual(len(calls), 20)
            finally:
                store.close()

    def test_maker_release_rejection_recorded_and_sanitized(self):
        from tools.crossex_exec.admission import AdmissionError
        from tools.crossex_exec.engine import Engine

        # Exercise _open_maker_pair with a failing _maker_release and failing authorize
        for stage_fail, err, expect_key, expect_val in (
            ('release', AdmissionError('book_stale', send=True), 'release_rejection', 'book_stale'),
            ('release', ValueError('maker_would_cross'), 'release_rejection', 'maker_would_cross'),
            ('release', ValueError('secret token leak!'), 'release_rejection', 'ValueError'),
            ('send', ValueError('open_gate_changed'), 'send_rejection', 'open_gate_changed'),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                store = Store(Path(tmp) / 't.db')
                try:
                    now = 10000.0
                    a = _make_inst('bitget', 'RIVER', tick='0.001')
                    b = _make_inst('okx', 'RIVER', tick='0.0001')
                    books = [
                        Book([['0.511', '500']], [['0.512', '500']], now - 0.05, now - 0.05),
                        Book([['0.514', '500']], [['0.515', '500']], now - 0.05, now - 0.05),
                    ]
                    config = {'version': 1, 'values': {'max_open_pairs': 3, 'maker_ttl_seconds': 8,
                                                       'convergence_fraction': 0.7}}
                    reservation = {
                        'maker_leg': 0, 'hedge_leg': 1, 'quantity': '29', 'maker_price': '0.511',
                        'hedge_limit_price': '0.5135', 'hedge_max_usd': '14.89',
                        'maker_fee_rate': '0.0002', 'hedge_fee_rate': '0.00035',
                        'reserved_leg_native_qty': ['29', '29'], 'reserved_upper_price': ['0.511', '0.5139'],
                    }
                    quote = {
                        'maker_leg': 0, 'hedge_leg': 1, 'quantity': '29', 'maker_price': '0.511',
                        'limits': ['0.511', '0.5135'], 'taker_fees': ['0.0006', '0.00035'],
                        'baseline_bps': '0', 'excess_bps': '30', 'reservation': reservation,
                        'sizing': {'oi_legs_used': [0, 1]},
                        'open_interests': [{'at': now - 5}, {'at': now - 5}],
                    }
                    class FakeExec:
                        lock = store.lock
                        def prepare(self, intent):
                            row = dict(intent, state='INTENT', filled='0', oid=None, accounting_pending=True)
                            store.save_order(row, 'INTENT')
                            return row
                        def execute_maker_open(self, intent, *, authorize_send):
                            row = dict(intent, state='INTENT', filled='0', oid=None, accounting_pending=True)
                            try:
                                rel = authorize_send(row)
                                if rel:
                                    rel()
                            except Exception:
                                row.update(state='UNSENT', reason='unknown', accounting_pending=False)
                                store.save_order(row, 'UNSENT')
                                return row
                            raise AssertionError('expected rejection')

                    eng = Engine.__new__(Engine)
                    eng.store = store
                    eng.clock = lambda: now
                    eng.live = False
                    eng.executor = FakeExec()
                    eng.settings = SimpleNamespace(read=lambda: config)
                    eng.can_open = lambda: True
                    eng._can_open = lambda *a, **kw: True
                    eng._current_pause_epoch = lambda: (0, 0)
                    eng._check_watch_epoch = lambda p: None
                    eng.check_send_config = lambda p, insts: None
                    eng.check_cached_volumes = lambda insts, vals: None
                    eng.check_order = (lambda o: (_ for _ in ()).throw(err)) if stage_fail == 'send' else (lambda o: None)
                    eng._maker_release = (lambda *a: (_ for _ in ()).throw(err)) if stage_fail == 'release' else (lambda *a: None)
                    eng._record_ws_write = lambda *a: None
                    eng.new_intent = Engine.new_intent.__get__(eng, Engine)
                    pair = eng._open_maker_pair('ws-1', 'RIVER', [a, b], books, quote, [{}, {}], ['1', '1'], {}, config)
                    self.assertEqual(pair['state'], 'SKIPPED')
                    self.assertEqual(pair.get(expect_key), expect_val)
                    saved = store.get_pair(pair['id'])
                    self.assertEqual(saved.get(expect_key), expect_val)
                finally:
                    store.close()


if __name__ == '__main__':
    unittest.main()

"""Stage 1 CPU/GIL & tail-latency fast-path regression and adversarial tests."""
from decimal import Decimal
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.crossex_exec import __main__ as cli
from tools.crossex_exec import ownership, program_accounting, program_funding
from tools.crossex_exec._parse import FrozenDict, FrozenList, stage1_perf_fast_path_enabled
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.fast_io import FastBundle
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.sentinel import OpenGateSnapshot, Sentinel, SentinelPlan, TickerQuote
from tools.crossex_exec.storage import Store, readonly_non_excluded_orders
from tools.fill_sim.core import Book
from test_exec import instrument


FLAG = 'CROSSEX_STAGE1_PERF_FAST_PATH'


def _inst(ex='binance', base='BTC', symbol=None):
    inst = instrument(ex)
    if base == 'BTC' and symbol is None:
        return inst
    raw_sym = symbol or (f'{base}_USDT' if ex == 'gate' else (f'{base}-USDT-SWAP' if ex == 'okx' else f'{base}USDT'))
    d = inst.dump()
    d['market']['raw_symbol'] = raw_sym
    d['spec']['base'] = base
    d['symbol'] = f'{ex.upper()}_FUTURE_{base}_USDT' if ex != 'bitget' else raw_sym
    return Instrument.load(d)


def _order(cid, pair_id='p1', *, ex='binance', base='BTC', sym=None, state='TERMINAL',
           filled='1', price='100', fee='0.05', reduce_only=False, side='long',
           created_at=1_700_000_000.0, fill_ms=1_700_000_001_000):
    inst = _inst(ex, base, symbol=sym)
    return {
        'cid': cid,
        'pair_id': pair_id,
        'leg': 0,
        'instrument': inst.dump(),
        'position_side': side,
        'reduce_only': reduce_only,
        'state': state,
        'quantity': filled,
        'filled': filled,
        'price': price,
        'vwap': price,
        'fee': fee,
        'created_at': created_at,
        'sent_ms': int(created_at * 1000),
        'fill_ms': fill_ms,
        'fills_detail': [{'ts_ms': fill_ms, 'qty': filled, 'price': price}],
        'accounting_pending': False,
    }


class TestStage1WP1MetaRevisionOnly(unittest.TestCase):
    def setUp(self):
        self._old_flag = os.environ.get(FLAG)
        os.environ[FLAG] = '1'

    def tearDown(self):
        if self._old_flag is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = self._old_flag

    def test_meta_revision_only_parity_zero_value_read_hooks_and_flag(self):
        with Store(':memory:') as store:
            # Missing key returns strict bool False (not None)
            missing = store.meta_revision_only('mapping')
            self.assertEqual(missing, (0, False))
            self.assertIs(type(missing[1]), bool)
            self.assertEqual(missing, store.meta_with_revision('mapping')[0])

            payload = {'at': 100.0, 'instruments': {f'k{i}': {'v': i} for i in range(200)}}
            store.set_meta('mapping', payload)

            # Trace SQL + verify json.loads / deepcopy are NEVER invoked
            sqls = []
            store.db.set_trace_callback(sqls.append)
            try:
                with patch('tools.crossex_exec.storage.json.loads', side_effect=AssertionError('must_not_json_loads')), \
                        patch('tools.crossex_exec.storage.deepcopy', side_effect=AssertionError('must_not_deepcopy')):
                    rev = store.meta_revision_only('mapping')
            finally:
                store.db.set_trace_callback(None)

            self.assertEqual(rev, (1, True))
            self.assertIs(type(rev[1]), bool)
            self.assertTrue(sqls)
            self.assertFalse(any('SELECT value' in s for s in sqls), sqls)
            self.assertEqual(rev, store.meta_with_revision('mapping')[0])

            # Inside write transaction -> None (matching meta_with_revision)
            with store.transaction():
                self.assertIsNone(store.meta_revision_only('mapping'))

            # Inside clean read_snapshot -> exact tuple
            with store.read_snapshot():
                self.assertEqual(store.meta_revision_only('mapping'), (1, True))

            # Inside review_read_cache -> shares _review_reads cleanly with strict bool
            with store.review_read_cache():
                r_miss = store.meta_revision_only('absent_key')
                self.assertEqual(r_miss, (0, False))
                self.assertIs(type(r_miss[1]), bool)
                self.assertEqual(store.meta_with_revision('absent_key')[0], (0, False))

            # Hook fallback: patching _read_meta_revision must be respected
            with patch.object(store, '_read_meta_revision', wraps=store._read_meta_revision) as spy:
                self.assertEqual(store.meta_revision_only('mapping'), (1, True))
                spy.assert_called_once()

            # Flag='0' fallback calls meta_with_revision
            os.environ[FLAG] = '0'
            with patch.object(store, 'meta_with_revision', wraps=store.meta_with_revision) as spy:
                self.assertEqual(store.meta_revision_only('mapping'), (1, True))
                spy.assert_called_once()

    def test_w7_check_bundle_uses_meta_revision_only_and_fixes_intxn_fallback(self):
        with Store(':memory:') as store:
            store.set_meta('mapping', {'at': 123.0, 'instruments': {}})
            # Simulate legacy DB row with mapping present in meta but absent in meta_revision
            store.db.execute("DELETE FROM meta_revision WHERE key='mapping'")
            store.db.commit()

            inst0 = _inst('binance', 'BTC')
            inst1 = _inst('gate', 'BTC')
            now = 1_700_000_000.0
            mono = 100.0
            b0 = Book(bids=((Decimal('100'), Decimal('5')),), asks=((Decimal('100.1'), Decimal('5')),),
                      received_at=now, exchange_at=now)
            b1 = Book(bids=((Decimal('100.2'), Decimal('5')),), asks=((Decimal('100.3'), Decimal('5')),),
                      received_at=now, exchange_at=now)
            bundle = FastBundle(
                books=(b0, b1),
                peer_books={},
                peer_sources={},
                peer_monos={},
                cold_ok=True,
                elapsed_ms=10.0,
                errors={},
                recv_mono=(mono, mono),
                recv_wall=(now, now),
                leg_instruments=(inst0, inst1),
                mapping_at=store.meta_at('mapping'),
                mapping_rev=(0, True),
            )
            fake_engine = SimpleNamespace(
                store=store,
                clock=lambda: now,
                _w7_check_book_times=lambda *a, **kw: None,
                market=SimpleNamespace(mapping={}),
            )
            limits = OpeningLimits()
            # Outside txn: uses meta_revision_only (never reads/decodes full mapping payload)
            sqls = []
            store.db.set_trace_callback(sqls.append)
            try:
                with patch('tools.crossex_exec.storage.json.loads', side_effect=AssertionError('should_not_load_mapping')):
                    Engine._w7_check_bundle(fake_engine, bundle, (inst0, inst1), limits)
            finally:
                store.db.set_trace_callback(None)
            self.assertFalse(any('SELECT value' in s or 'SELECT (SELECT value' in s for s in sqls), sqls)

            # Inside txn: meta_revision_only returns None, fallback SQL must yield (0, True) instead of (0, False)
            with store.transaction():
                Engine._w7_check_bundle(fake_engine, bundle, (inst0, inst1), limits)

            # Mismatched rev raises mapping_changed
            bad_bundle = FastBundle(
                books=(b0, b1),
                peer_books={},
                peer_sources={},
                peer_monos={},
                cold_ok=True,
                elapsed_ms=10.0,
                errors={},
                recv_mono=(mono, mono),
                recv_wall=(now, now),
                leg_instruments=(inst0, inst1),
                mapping_at=store.meta_at('mapping'),
                mapping_rev=(99, True),
            )
            with self.assertRaises(AdmissionError) as ctx:
                Engine._w7_check_bundle(fake_engine, bad_bundle, (inst0, inst1), limits)
            self.assertEqual(ctx.exception.reason, 'mapping_changed')


class TestStage1WP2OrdersReadonlyAndTxnCache(unittest.TestCase):
    def setUp(self):
        self._old_flag = os.environ.get(FLAG)
        os.environ[FLAG] = '1'

    def tearDown(self):
        if self._old_flag is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = self._old_flag

    def test_frozen_single_store_and_mutable_iter_orders_clone(self):
        with Store(':memory:') as store:
            store.save_order(_order('c1', pair_id='p1'))
            store.save_order(_order('c2', pair_id='p2', ex='gate'))

            snap1 = store.iter_orders_readonly()
            snap2 = store.iter_orders_readonly()
            self.assertIs(snap1, snap2)  # O(1) zero-copy identity
            self.assertEqual(len(snap1), 2)
            self.assertIsInstance(snap1[0], FrozenDict)
            self.assertIsInstance(snap1[0]['fills_detail'], FrozenList)
            with self.assertRaises(TypeError):
                snap1[0]['state'] = 'MUTATED'
            with self.assertRaises(TypeError):
                snap1[0]['fills_detail'].append({})

            # Regular iter_orders still returns fresh mutable dict/list clones
            mut = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            self.assertIs(type(mut[0]), dict)
            self.assertIs(type(mut[0]['fills_detail']), list)
            mut[0]['state'] = 'TAMPERED'
            self.assertEqual(store.iter_orders_readonly()[0]['state'], 'TERMINAL')

            # Incremental standalone save_order freezes only the new row
            store.save_order(_order('c3', pair_id='p3'))
            snap3 = store.iter_orders_readonly()
            self.assertEqual(len(snap3), 3)
            self.assertIsInstance(snap3[2], FrozenDict)
            self.assertEqual(snap3[2]['cid'], 'c3')

    def test_write_txn_meta_only_hits_cache_and_fp_without_mutating_hwm_and_preserves_orders_version(self):
        with Store(':memory:') as store:
            store.save_order(_order('c1', pair_id='p1'))
            # Warm cache outside transaction
            warm_snap = store.iter_orders_readonly()
            warm_fp = store.journal_fp_version()
            self.assertIsNotNone(warm_fp)
            orig_epoch = store._orders_rev_epoch
            orig_accounted = store._accounted_total_changes

            with store.transaction():
                store.set_meta('account_risk_snapshot', {'v': 1})
                # P0-2: orders_version and orders_pairs_version MUST remain None inside dirty write txn
                self.assertIsNone(store.orders_version())
                self.assertIsNone(store.orders_pairs_version())

                sqls = []
                store.db.set_trace_callback(sqls.append)
                try:
                    in_txn_snap = store.iter_orders_readonly()
                    in_txn_fp = store.journal_fp_version()
                finally:
                    store.db.set_trace_callback(None)

                self.assertIs(in_txn_snap, warm_snap)
                self.assertEqual(in_txn_fp, warm_fp)
                # Verify zero full orders scan and zero sqlite_master trigger rescan
                self.assertFalse(any('FROM main.orders' in s for s in sqls), sqls)
                self.assertFalse(any('sqlite_master' in s for s in sqls), sqls)
                # P0-1: HWM & accounted_total_changes MUST NOT be mutated inside txn
                self.assertEqual(store._orders_rev_epoch, orig_epoch)
                self.assertEqual(store._accounted_total_changes, orig_accounted)

            # Verify rollback after meta write + cache read keeps accounting intact
            with self.assertRaises(RuntimeError):
                with store.transaction():
                    store.set_meta('rollback_probe', {'x': 2})
                    self.assertIs(store.iter_orders_readonly(), warm_snap)
                    raise RuntimeError('abort_txn')
            self.assertEqual(store._accounted_total_changes, store.db.total_changes)
            self.assertEqual(len(store.iter_orders_readonly()), 1)

    def test_write_txn_orders_mutation_raw_sql_and_temp_ddl_bypass_cache(self):
        with Store(':memory:') as store:
            store.save_order(_order('c1', pair_id='p1'))
            warm = store.iter_orders_readonly()
            self.assertEqual(len(warm), 1)

            # Case A: save_order inside txn -> must bypass cache and see uncommitted c2
            with store.transaction():
                store.set_meta('m1', 1)
                self.assertIs(store.iter_orders_readonly(), warm)
                store.save_order(_order('c2', pair_id='p2'))
                self.assertIsNone(store.journal_fp_version())
                rows = list(store.iter_orders_readonly())
                self.assertEqual([r['cid'] for r in rows], ['c1', 'c2'])

            warm2 = store.iter_orders_readonly()
            self.assertEqual(len(warm2), 2)

            # Case B: raw SQL DML bypassing Store inside txn -> total_changes mismatch -> bypass cache
            with store.transaction():
                store.set_meta('m2', 2)
                self.assertIs(store.iter_orders_readonly(), warm2)
                store.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('raw', '1')")
                self.assertIsNone(store.journal_fp_version())
                self.assertIsNot(store.iter_orders_readonly(), warm2)

            # Case C: raw SQL INSERT into orders inside txn -> sees new row immediately
            warm3 = store.iter_orders_readonly()
            with store.transaction():
                store.set_meta('m3', 3)
                c3 = _order('c3', pair_id='p3')
                store.db.execute("INSERT INTO orders(cid, value) VALUES (?, ?)", ('c3', json.dumps(c3)))
                self.assertIsNone(store.journal_fp_version())
                rows = list(store.iter_orders_readonly())
                self.assertEqual([r['cid'] for r in rows], ['c1', 'c2', 'c3'])

            # Case D: TEMP table shadowing inside txn -> temp_schema_version changes -> fail closed
            warm4 = store.iter_orders_readonly()
            with store.transaction():
                store.set_meta('m4', 4)
                store.db.execute("CREATE TEMP TABLE orders(cid TEXT, value TEXT)")
                self.assertIsNone(store.journal_fp_version())
                self.assertIsNot(store.iter_orders_readonly(), warm4)

    def test_consumers_pair_id_filter_list_parity_funding_store_and_hooks(self):
        with Store(':memory:') as store:
            store.save_order(_order('c1', pair_id='p1', ex='binance', base='BTC', filled='2'))
            store.save_order(_order('c2', pair_id='p2', ex='gate', base='ETH', filled='3'))

            # P0-3: journal_positions(pair_id=...) must strictly filter single pair
            all_pos = ownership.journal_positions(store)
            p1_pos = ownership.journal_positions(store, pair_id='p1')
            p2_pos = ownership.journal_positions(store, pair_id='p2')
            self.assertEqual(len(all_pos), 2)
            self.assertEqual(len(p1_pos), 1)
            self.assertEqual(len(p2_pos), 1)
            self.assertIn('crossex|BINANCE_FUTURE_BTC_USDT|long', p1_pos)
            self.assertNotIn('crossex|GATE_FUTURE_ETH_USDT|long', p1_pos)

            # P1-4: _FundingStore delegates zero-copy when unhooked, respects monkeypatch when hooked
            wrapper = program_accounting._FundingStore(store)
            warm = store.iter_orders_readonly()
            self.assertIs(readonly_non_excluded_orders(wrapper), warm)
            called = []
            wrapper.iter_orders = lambda **kw: (called.append(kw), iter([]))[1]
            self.assertEqual(list(readonly_non_excluded_orders(wrapper)), [])
            self.assertEqual(len(called), 1)

            # P1-3: observe_funding_ownership accepts both list and tuple orders cleanly
            snap = {
                'positions': {},
                'notionals': {},
                'raw_positions': {'crossex': [], 'bitget': []},
                'raw_accounts': {'crossex': {'assets': []}, 'bitget': {'assets': []}},
            }
            orders_list = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            orders_tuple = tuple(orders_list)
            program_funding.observe_funding_ownership(store, snap, 1_700_000_010.0, orders_list, only_if_stable=True)
            own1 = store.meta(program_funding.OWNERSHIP_KEY)
            self.assertIsNotNone(own1)
            program_funding.observe_funding_ownership(store, snap, 1_700_000_020.0, orders_tuple, only_if_stable=True)
            own2 = store.meta(program_funding.OWNERSHIP_KEY)
            self.assertGreater(own2['revision'], own1['revision'])

            # 1) FLAG='1': monkeypatching store.iter_orders must be respected (fallback to iter_orders)
            os.environ[FLAG] = '1'
            with patch.object(store, 'iter_orders', wraps=store.iter_orders) as spy:
                self.assertEqual(len(list(readonly_non_excluded_orders(store))), 2)
                spy.assert_called_once()

            # 2) FLAG='1': monkeypatching store.iter_orders_readonly must be invoked AND invalidate ownership cache
            with patch.object(store, 'iter_orders_readonly', wraps=store.iter_orders_readonly) as spy_ro:
                pos_ro = ownership.journal_positions(store)
                self.assertEqual(len(pos_ro), 2)
                spy_ro.assert_called_once()

            # 3) FLAG='0': cleanly falls back to baseline store.iter_orders
            os.environ[FLAG] = '0'
            with patch.object(store, 'iter_orders', wraps=store.iter_orders) as spy_off:
                self.assertEqual(len(list(readonly_non_excluded_orders(store))), 2)
                spy_off.assert_called_once()


class TestStage1WP3SentinelParity(unittest.TestCase):
    def setUp(self):
        self._old_flag = os.environ.get(FLAG)

    def tearDown(self):
        if self._old_flag is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = self._old_flag

    def test_sentinel_scan_parity_and_mutable_plan_no_stale_cache(self):
        i_bin = _inst('binance', 'BTC')
        i_okx = _inst('okx', 'BTC', symbol='BTC-USDT-SWAP')
        i_gate = _inst('gate', 'BTC', symbol='BTC_USDT')
        fees = {'binance': 4.0, 'okx': 4.0, 'gate': 4.0}
        mfees = {'binance': 1.0, 'okx': 1.0, 'gate': 1.0}
        bs = {
            f'v2|BTC|binance|okx|{i_bin.market.raw_symbol}|{i_okx.market.raw_symbol}|USDT|USDT': {'ready': True, 'blocked': False, 'baseline_bps': 0.0, 'mad_bps': 1.0},
            f'v2|BTC|okx|binance|{i_okx.market.raw_symbol}|{i_bin.market.raw_symbol}|USDT|USDT': {'ready': True, 'blocked': False, 'baseline_bps': 0.0, 'mad_bps': 1.0},
            f'v2|BTC|binance|gate|{i_bin.market.raw_symbol}|{i_gate.market.raw_symbol}|USDT|USDT': {'ready': True, 'blocked': False, 'baseline_bps': 0.0, 'mad_bps': 1.0},
        }
        plan = SentinelPlan(
            plan_gen=1,
            instruments_by_key={i_bin.market.key: i_bin, i_okx.market.key: i_okx, i_gate.market.key: i_gate},
            ws_covered_keys=frozenset(),
            ws_covered_edges=frozenset(),
            baseline_states=bs,
            volumes_by_key={i_bin.market.key: 1e7, i_okx.market.key: 1e7, i_gate.market.key: 1e7},
            cooldown_keys=frozenset(),
            excluded_exchanges=frozenset({'gate'}),
            fee_bps_by_exchange=fees,
            maker_fee_bps_by_exchange=mfees,
            maker_enabled=True,
            min_excess_bps=20.0,
            min_target_net_bps=5.0,
            convergence_fraction=0.7,
            fx_drift_buffer_bps=2.0,
            max_baseline_bps=50.0,
            max_baseline_mad_bps=20.0,
            min_quote_volume_usd=1e6,
            max_open_tick_bps=20.0,
        )
        quotes = {
            i_bin.market.key: TickerQuote(100.0, 100.02, 1_700_000_000.0, 100.0, True),
            i_okx.market.key: TickerQuote(100.40, 100.42, 1_700_000_000.0, 100.0, True),
            i_gate.market.key: TickerQuote(101.00, 101.02, 1_700_000_000.0, 100.0, False),
        }
        gate_open = OpenGateSnapshot(True, 1, 1_700_000_000.0)

        os.environ[FLAG] = '0'
        s0 = Sentinel(plan=plan, open_gate=gate_open)
        h0, p0 = s0.scan(plan, quotes, 1_700_000_000.1, 100.1)

        os.environ[FLAG] = '1'
        s1 = Sentinel(plan=plan, open_gate=gate_open)
        h1, p1 = s1.scan(plan, quotes, 1_700_000_000.1, 100.1)
        self.assertEqual(len(h1), len(h0))
        self.assertEqual([(h.buy_key, h.sell_key, h.side_mode, round(h.net_bps, 9)) for h in h1],
                         [(h.buy_key, h.sell_key, h.side_mode, round(h.net_bps, 9)) for h in h0])
        self.assertEqual(p1, p0)

        # P1-6: mutating underlying fee dict between scans must take effect immediately (no stale instance cache)
        fees['binance'] = 50.0
        fees['okx'] = 50.0
        h1_after, _ = s1.scan(plan, quotes, 1_700_000_000.2, 100.2)
        self.assertEqual(h1_after, [])


class TestStage1EnvOverride(unittest.TestCase):
    def setUp(self):
        self._old_flag = os.environ.get(FLAG)

    def tearDown(self):
        if self._old_flag is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = self._old_flag

    def test_apply_optw_env_overrides_propagates_stage1_flag(self):
        os.environ.pop(FLAG, None)
        cli._apply_optw_env_overrides({FLAG: '0', 'UNRELATED': '1'})
        self.assertEqual(os.environ.get(FLAG), '0')
        self.assertFalse(stage1_perf_fast_path_enabled())
        cli._apply_optw_env_overrides({FLAG: '1'})
        self.assertTrue(stage1_perf_fast_path_enabled())


if __name__ == '__main__':
    unittest.main()

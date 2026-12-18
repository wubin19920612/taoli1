"""发单前本地门禁延迟专项优化（CROSSEX_SEND_LATENCY_TRIM）对抗性单元测试。

所有测试在 TRIM='1' 与 TRIM='0' 两种开关下参数化验证：
- P1: T-S1 ~ T-S16, T-V1 ~ T-V2（storage multi-op、触发器复用、latest_fill_observation、版本探针）
- P2: T-V3 ~ T-V4, T-L1, T-O1, T-B1（将在 P2 阶段追加）
- P3: T-L2, T-M1 ~ T-M2, T-E1 ~ T-E2, T-X1（将在 P3 阶段追加）
"""
import copy
import json
import os
import random
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import patch

from tools.crossex_exec import background as background_mod
from tools.crossex_exec import engine as engine_mod
from tools.crossex_exec import limits as limits_mod
from tools.crossex_exec import maker as maker_mod
from tools.crossex_exec import ownership as ownership_mod
from tools.crossex_exec import storage as storage_mod
from tools.crossex_exec._parse import FrozenDict, FrozenList, freeze_json_strict, send_latency_trim_enabled
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.background import SnapshotCache, _thaw, latest_published
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.external import ExternalUnverifiable, digest
from tools.crossex_exec.limits import HardLimits, _journal_exposure
from tools.crossex_exec.ownership import ProgramOwnership, journal_positions
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.program_risk import journal_fingerprint
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import Book, Market, Spec, day, dec


NOW = 1_797_300_000.0


@contextmanager
def _trim_env(val):
    with patch.dict(os.environ, {'CROSSEX_SEND_LATENCY_TRIM': str(val)}):
        yield


def _sample_order(cid, *, state='INTENT', filled='0', pair_id='p-1', ex='binance', sym='BTCUSDT',
                  quote='USDT', extra=None):
    row = {
        'cid': cid,
        'pair_id': pair_id,
        'leg': 0,
        'role': 'ioc_open',
        'side': 'buy',
        'position_side': 'long',
        'quantity': '10',
        'price': '100',
        'filled': filled,
        'state': state,
        'reduce_only': False,
        'accounting_pending': state in ('INTENT', 'SENT', 'ACK', 'UNKNOWN'),
        'created_ms': int(NOW * 1000),
        'exchange': ex,
        'symbol': sym,
        'instrument': {
            'symbol': sym,
            'market': {
                'exchange': ex,
                'market_type': 'future',
                'raw_symbol': sym,
            },
            'spec': {'quote': quote, 'base': sym.replace(quote, '') or 'BTC'},
        },
    }
    if extra:
        row.update(extra)
    return row


def _sample_snapshot(version=1, *, positions=None, raw_positions=None, upnl_by_position=None):
    pos = positions if positions is not None else {'crossex|BINANCE_FUTURE_BTC_USDT|long': '2'}
    raw = raw_positions if raw_positions is not None else {
        'crossex': [{
            'symbol': 'BINANCE_FUTURE_BTC_USDT',
            'exchange_type': 'BINANCE',
            'business_type': 'FUTURE',
            'position_side': 'LONG',
            'position_qty': '2',
            'quote': 'USDT',
        }],
        'bitget': [],
    }
    upnl = upnl_by_position if upnl_by_position is not None else {k: '0' for k in pos}
    return {
        'snapshot_version': version,
        'captured_at': NOW,
        'positions': pos,
        'raw_positions': raw,
        'upnl_by_position': upnl,
        'equity_by_venue': {'crossex': '1000', 'bitget': '1000'},
        'liabilities': [],
        'raw_accounts': {'crossex': {'assets': []}, 'bitget': {}},
    }


def _sample_pair(pair_id, *, state='OPENING'):
    return {
        'id': pair_id,
        'base': 'BTC',
        'state': state,
        'created_at': NOW,
        'instruments': [
            {'exchange': 'binance', 'symbol': 'BTCUSDT', 'quote': 'USDT', 'base': 'BTC'},
            {'exchange': 'bitget', 'symbol': 'BTCUSDT', 'quote': 'USDT', 'base': 'BTC'},
        ],
        'remaining': ['10', '10'],
    }


def _cold_non_excluded(store):
    saved = store._non_excluded_orders_cache
    store._non_excluded_orders_cache = None
    try:
        rows = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
    finally:
        store._non_excluded_orders_cache = saved
    return rows


class TestP1StorageMultiOpAndTriggers(unittest.TestCase):
    """P1 底座对抗测试：T-S1 ~ T-S16, T-V1 ~ T-V2。"""

    def test_ts1_save_orders_zero_cold_rebuild_and_equivalent(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed-1', state='TERMINAL', filled='2', pair_id='p0'))
                _ = store.iter_orders_readonly()
                self.assertIsNotNone(store._non_excluded_orders_cache)
                rebuilds_before = store._orders_cache_rebuilds
                sqls = []
                store.db.set_trace_callback(sqls.append)
                try:
                    store.save_orders([
                        _sample_order('b-1', state='INTENT', filled='0', pair_id='p1'),
                        _sample_order('b-2', state='INTENT', filled='0', pair_id='p1'),
                    ], 'INTENT')
                    rows = list(store.iter_orders_readonly())
                finally:
                    store.db.set_trace_callback(None)
                if flag == '1':
                    self.assertIsNotNone(store._non_excluded_orders_cache)
                    self.assertEqual(store._orders_cache_rebuilds, rebuilds_before)
                    self.assertFalse(any('ORDER BY rowid ASC' in s for s in sqls), sqls)
                else:
                    self.assertGreater(store._orders_cache_rebuilds, rebuilds_before)
                cold = _cold_non_excluded(store)
                self.assertEqual([dict(r) for r in rows], cold)
                self.assertEqual([r['cid'] for r in rows], ['seed-1', 'b-1', 'b-2'])

    def test_ts2_same_txn_fold_same_cid_and_preserve_rowid(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                rebuilds_before = store._orders_cache_rebuilds
                with store.transaction():
                    store.save_order(_sample_order('a', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                    store.save_order(_sample_order('a', state='SENT', filled='0', pair_id='p1',
                                                   extra={'sent_persisted_ms': int(NOW * 1000)}), 'SENT')
                    store.save_order(_sample_order('b', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                if flag == '1':
                    self.assertIsNotNone(store._non_excluded_orders_cache)
                    self.assertEqual(store._orders_cache_rebuilds, rebuilds_before)
                    # 验证缓存中 rowid 与数据库完全一致
                    db_rowids = dict(store.db.execute("SELECT cid, rowid FROM main.orders").fetchall())
                    for cid, entry in store._non_excluded_orders_cache.rows_by_cid.items():
                        self.assertEqual(entry[0], db_rowids[cid])
                else:
                    self.assertIsNone(store._non_excluded_orders_cache)
                got = [dict(r) for r in store.iter_orders_readonly()]
                self.assertEqual(got, _cold_non_excluded(store))
                by_cid = {r['cid']: r for r in got}
                self.assertEqual(by_cid['a']['state'], 'SENT')
                self.assertEqual(by_cid['b']['state'], 'INTENT')

    def test_ts3_new_cid_intent_to_unsent_never_enters_cache_p0_1(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                rebuilds_before = store._orders_cache_rebuilds
                with store.transaction():
                    store.save_order(_sample_order('x', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                    store.save_order(_sample_order('x', state='UNSENT', filled='0', pair_id='p1'), 'UNSENT')
                if flag == '1':
                    self.assertIsNotNone(store._non_excluded_orders_cache)
                    self.assertNotIn('x', store._non_excluded_orders_cache.rows_by_cid)
                    self.assertEqual(store._orders_cache_rebuilds, rebuilds_before)
                else:
                    self.assertIsNone(store._non_excluded_orders_cache)
                rows = [dict(r) for r in store.iter_orders_readonly()]
                self.assertEqual(rows, _cold_non_excluded(store))
                self.assertNotIn('x', {r['cid'] for r in rows})

    def test_ts4_shadow_batch_zero_insert_and_pop_recomputes_max_rowid(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('a1', state='TERMINAL', filled='1', pair_id='p0'))
                store.save_order(_sample_order('a2', state='INTENT', filled='0', pair_id='p1'))
                _ = store.iter_orders_readonly()
                store.save_orders([
                    _sample_order('shadow-0', state='SHADOW', filled='0', pair_id='ps'),
                    _sample_order('shadow-1', state='SHADOW', filled='0', pair_id='ps'),
                ], 'SHADOW')
                if flag == '1':
                    self.assertIsNotNone(store._non_excluded_orders_cache)
                    self.assertNotIn('shadow-0', store._non_excluded_orders_cache.rows_by_cid)
                    self.assertNotIn('shadow-1', store._non_excluded_orders_cache.rows_by_cid)
                # 将末尾缓存行 a2 改为 UNSENT 并同事务插入 c1，验证 pop 后 max_rowid 重算正确
                _ = store.iter_orders_readonly()
                rebuilds_before = store._orders_cache_rebuilds
                with store.transaction():
                    store.save_order(_sample_order('a2', state='UNSENT', filled='0', pair_id='p1'), 'UNSENT')
                    store.save_order(_sample_order('c1', state='INTENT', filled='0', pair_id='p2'), 'INTENT')
                if flag == '1':
                    self.assertIsNotNone(store._non_excluded_orders_cache)
                    self.assertNotIn('a2', store._non_excluded_orders_cache.rows_by_cid)
                    self.assertIn('c1', store._non_excluded_orders_cache.rows_by_cid)
                    db_c1_rowid = store.db.execute("SELECT rowid FROM main.orders WHERE cid='c1'").fetchone()[0]
                    self.assertEqual(store._non_excluded_orders_cache.max_rowid, db_c1_rowid)
                    self.assertEqual(store._orders_cache_rebuilds, rebuilds_before)
                rows = [dict(r) for r in store.iter_orders_readonly()]
                self.assertEqual(rows, _cold_non_excluded(store))
                self.assertEqual([r['cid'] for r in rows], ['a1', 'c1'])

    def test_ts5_savepoint_rollback_batch(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                with store.transaction():
                    store.pair(_sample_pair('p-sp'))
                    store.db.execute('SAVEPOINT sp_batch')
                    store.save_orders([
                        _sample_order('sp-1', state='INTENT', filled='0', pair_id='p-sp'),
                        _sample_order('sp-2', state='INTENT', filled='0', pair_id='p-sp'),
                    ], 'INTENT')
                    store.db.execute('ROLLBACK TO sp_batch')
                    store.db.execute('RELEASE sp_batch')
                self.assertIsNone(store._non_excluded_orders_cache)
                rows = [dict(r) for r in store.iter_orders_readonly()]
                self.assertEqual([r['cid'] for r in rows], ['seed'])

    def test_ts6_savepoint_rollback_middle_op_taints(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                with store.transaction():
                    store.save_order(_sample_order('a', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                    store.db.execute('SAVEPOINT sp_mid')
                    store.save_order(_sample_order('b', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                    store.db.execute('ROLLBACK TO sp_mid')
                    store.db.execute('RELEASE sp_mid')
                    store.save_order(_sample_order('c', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                self.assertIsNone(store._non_excluded_orders_cache)
                rows = [dict(r) for r in store.iter_orders_readonly()]
                self.assertEqual([r['cid'] for r in rows], ['seed', 'a', 'c'])

    def test_ts7_raw_sql_between_ops_disables_merge(self):
        for flag in ('1', '0'):
            for mode in ('raw_orders', 'raw_meta'):
                with self.subTest(trim=flag, mode=mode), _trim_env(flag), Store(':memory:') as store:
                    store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                    _ = store.iter_orders_readonly()
                    with store.transaction():
                        store.save_order(_sample_order('a', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                        if mode == 'raw_orders':
                            raw_a = dict(_sample_order('a', state='TERMINAL', filled='7', pair_id='p1'))
                            store.db.execute("UPDATE main.orders SET value=? WHERE cid='a'", (json.dumps(raw_a),))
                        else:
                            store.db.execute("INSERT OR REPLACE INTO main.meta(key, value) VALUES ('raw_k', '1')")
                        store.save_order(_sample_order('b', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                    self.assertIsNone(store._non_excluded_orders_cache)
                    rows = [dict(r) for r in store.iter_orders_readonly()]
                    self.assertEqual(rows, _cold_non_excluded(store))
                    if mode == 'raw_orders':
                        by_cid = {r['cid']: r for r in rows}
                        self.assertEqual(by_cid['a']['filled'], '7')

    def test_ts8_temp_trigger_or_temp_table_fail_closed(self):
        for flag in ('1', '0'):
            for ddl in (
                "CREATE TEMP TRIGGER tmp_bad AFTER INSERT ON orders BEGIN SELECT 1; END",
                "CREATE TEMP TABLE orders(cid TEXT, value TEXT)",
            ):
                with self.subTest(trim=flag, ddl=ddl[:25]), _trim_env(flag), Store(':memory:') as store:
                    store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                    _ = store.iter_orders_readonly()
                    with store.transaction():
                        store.save_order(_sample_order('a', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                        store.db.execute(ddl)
                        store.save_order(_sample_order('b', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                    self.assertIsNone(store._non_excluded_orders_cache)
                    self.assertIsNone(store.orders_full_version())

    def test_ts9_external_connection_write_before_merge_invalidates(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / 'ext_race.db'
                with Store(db_path) as store:
                    store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                    _ = store.iter_orders_readonly()
                    self.assertIsNotNone(store._non_excluded_orders_cache)
                    ext = sqlite3.connect(db_path, isolation_level=None)
                    try:
                        orig_apply = store._apply_order_ops_cache_locked
                        orig_single = store._apply_standalone_order_cache_locked
                        injected = [False]

                        def _inject_then_apply(ops, fp_inc=0):
                            if not injected[0]:
                                injected[0] = True
                                ext_row = _sample_order('ext-race', state='TERMINAL', filled='3', pair_id='pe')
                                ext.execute(
                                    "INSERT INTO main.orders(cid, value) VALUES (?, ?)",
                                    ('ext-race', json.dumps(ext_row)),
                                )
                            return orig_apply(ops, fp_inc)

                        def _inject_then_single(op, fp_inc=0):
                            if not injected[0]:
                                injected[0] = True
                                ext_row = _sample_order('ext-race', state='TERMINAL', filled='3', pair_id='pe')
                                ext.execute(
                                    "INSERT INTO main.orders(cid, value) VALUES (?, ?)",
                                    ('ext-race', json.dumps(ext_row)),
                                )
                            return orig_single(op, fp_inc)

                        with patch.object(store, '_apply_order_ops_cache_locked', side_effect=_inject_then_apply), \
                             patch.object(store, '_apply_standalone_order_cache_locked', side_effect=_inject_then_single):
                            store.save_orders([
                                _sample_order('m1', state='INTENT', filled='0', pair_id='p1'),
                                _sample_order('m2', state='INTENT', filled='0', pair_id='p1'),
                            ], 'INTENT')
                        self.assertIsNone(store._non_excluded_orders_cache)
                        cids = {r['cid'] for r in store.iter_orders_readonly()}
                        if flag == '1':
                            self.assertTrue(injected[0])
                            self.assertIn('ext-race', cids)
                        self.assertIn('m1', cids)
                        self.assertIn('m2', cids)
                    finally:
                        ext.close()

    def test_ts10_row_and_byte_limits_fail_closed_to_pages(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag, kind='rows'), _trim_env(flag), Store(':memory:') as store:
                # 预置 4095 行（通过单事务直插再预热缓存）
                rows_to_insert = [
                    (f'r-{i:04d}', json.dumps(_sample_order(f'r-{i:04d}', state='TERMINAL', filled='1', pair_id='p0')))
                    for i in range(4095)
                ]
                with store.lock:
                    store.db.execute('BEGIN IMMEDIATE')
                    store.db.executemany('INSERT INTO main.orders(cid, value) VALUES (?, ?)', rows_to_insert)
                    store.db.execute('COMMIT')
                    store._accounted_total_changes = store.db.total_changes
                snap = store.iter_orders_readonly()
                self.assertEqual(len(snap), 4095)
                self.assertIsNotNone(store._non_excluded_orders_cache)
                # 双笔插入推至 4097 > 4096 -> 必须 fail-closed 置 None，且读路径退回 _pages 返回完整 4097 行
                store.save_orders([
                    _sample_order('over-1', state='INTENT', filled='0', pair_id='p-over'),
                    _sample_order('over-2', state='INTENT', filled='0', pair_id='p-over'),
                ], 'INTENT')
                self.assertIsNone(store._non_excluded_orders_cache)
                all_rows = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
                self.assertEqual(len(all_rows), 4097)
                self.assertIsNone(store._non_excluded_orders_cache)

            with self.subTest(trim=flag, kind='bytes'), _trim_env(flag), Store(':memory:') as store:
                # 使用受控小字节上限验证 16MB 同逻辑触发 fail-closed（同时覆盖单批字节超限）
                store.save_order(_sample_order('b0', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                self.assertIsNotNone(store._non_excluded_orders_cache)
                big_pad = 'x' * 4096
                with patch.object(storage_mod, '_NON_EXCLUDED_ORDERS_MAX_BYTES', 2048):
                    store.save_orders([
                        _sample_order('big-1', state='INTENT', filled='0', pair_id='pb', extra={'note': big_pad}),
                        _sample_order('big-2', state='INTENT', filled='0', pair_id='pb', extra={'note': big_pad}),
                    ], 'INTENT')
                    self.assertIsNone(store._non_excluded_orders_cache)
                    all_rows = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
                    self.assertEqual(len(all_rows), 3)
                    self.assertIsNone(store._non_excluded_orders_cache)

    def test_ts11_fp_harmless_increment_vs_filled_advance(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                fp0 = journal_fingerprint(store)
                v0 = store.journal_fp_version()
                exp0 = store._expected_fp_harmless_rev
                ep0 = store._orders_rev_epoch
                # 两笔零成交 INTENT
                store.save_orders([
                    _sample_order('i1', state='INTENT', filled='0', pair_id='p1'),
                    _sample_order('i2', state='INTENT', filled='0', pair_id='p1'),
                ], 'INTENT')
                if flag == '1':
                    self.assertEqual(store._expected_fp_harmless_rev, exp0 + 2)
                    self.assertEqual(store._orders_rev_epoch, ep0)
                    self.assertEqual(store.journal_fp_version(), v0)
                else:
                    self.assertGreater(store._orders_rev_epoch, ep0)
                self.assertEqual(journal_fingerprint(store), fp0)
                # 同批含一笔成交 -> fp 版本必须推进，指纹必须变更
                v1 = store.journal_fp_version()
                store.save_orders([
                    _sample_order('i3', state='INTENT', filled='0', pair_id='p2'),
                    _sample_order('f1', state='TERMINAL', filled='5', pair_id='p2'),
                ], 'TERMINAL')
                self.assertNotEqual(store.journal_fp_version(), v1)
                self.assertNotEqual(journal_fingerprint(store), fp0)

    def test_ts12_hooks_and_runtime_trim_flip_taint(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag, kind='save_order_hook'), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                orig = Store.save_order
                calls = []

                def _wrapped_save_order(order, kind=None):
                    calls.append(order['cid'])
                    return orig(store, order, kind)

                with patch.object(store, 'save_order', side_effect=_wrapped_save_order):
                    store.save_orders([
                        _sample_order('h1', state='INTENT', filled='0', pair_id='p1'),
                        _sample_order('h2', state='INTENT', filled='0', pair_id='p1'),
                    ], 'INTENT')
                self.assertEqual(calls, ['h1', 'h2'])
                self.assertIsNone(store._non_excluded_orders_cache)

            with self.subTest(trim=flag, kind='event_hook'), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                orig_ev = Store.event

                def _wrapped_event(kind, value=None, cid=None):
                    return orig_ev(store, kind, value, cid)

                with patch.object(store, 'event', side_effect=_wrapped_event):
                    store.save_orders([
                        _sample_order('e1', state='INTENT', filled='0', pair_id='p1'),
                        _sample_order('e2', state='INTENT', filled='0', pair_id='p1'),
                    ], 'INTENT')
                self.assertIsNone(store._non_excluded_orders_cache)

        # 运行期在 op 记录与提交间翻转 TRIM -> 必 taint
        with _trim_env('1'), Store(':memory:') as store:
            store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
            _ = store.iter_orders_readonly()
            with store.transaction():
                store.save_order(_sample_order('f1', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                os.environ['CROSSEX_SEND_LATENCY_TRIM'] = '0'
            self.assertIsNone(store._non_excluded_orders_cache)
            self.assertIn('f1', {r['cid'] for r in store.iter_orders_readonly()})

        with _trim_env('0'), Store(':memory:') as store:
            store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
            _ = store.iter_orders_readonly()
            with store.transaction():
                store.save_order(_sample_order('f2', state='INTENT', filled='0', pair_id='p1'), 'INTENT')
                os.environ['CROSSEX_SEND_LATENCY_TRIM'] = '1'
            self.assertIsNone(store._non_excluded_orders_cache)
            self.assertIn('f2', {r['cid'] for r in store.iter_orders_readonly()})

    def test_ts13_exceeding_max_txn_order_ops_taints(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                _ = store.iter_orders_readonly()
                # 16 笔：TRIM=1 仍合入
                store.save_orders([
                    _sample_order(f'ok-{i}', state='INTENT', filled='0', pair_id='p16')
                    for i in range(16)
                ], 'INTENT')
                if flag == '1':
                    self.assertIsNotNone(store._non_excluded_orders_cache)
                    self.assertEqual(len(store.iter_orders_readonly()), 17)
                # 17 笔：必须 taint
                _ = store.iter_orders_readonly()
                store.save_orders([
                    _sample_order(f'over-{i}', state='INTENT', filled='0', pair_id='p17')
                    for i in range(17)
                ], 'INTENT')
                self.assertIsNone(store._non_excluded_orders_cache)
                self.assertEqual(len(store.iter_orders_readonly()), 34)

    def test_ts14_randomized_state_machine_three_seeds(self):
        for flag in ('1', '0'):
            for seed in (20261111, 20261112, 20261113):
                with self.subTest(trim=flag, seed=seed), _trim_env(flag), tempfile.TemporaryDirectory() as td:
                    db_path = Path(td) / f'rand_{flag}_{seed}.db'
                    rng = random.Random(seed)
                    with Store(db_path) as store:
                        ext = sqlite3.connect(db_path, isolation_level=None)
                        try:
                            known_cids = []
                            cid_seq = 0
                            states = ('INTENT', 'SENT', 'ACK', 'TERMINAL', 'UNSENT', 'SHADOW')

                            def _make_ord(cid=None):
                                nonlocal cid_seq
                                if cid is None:
                                    cid_seq += 1
                                    cid = f'c-{cid_seq}'
                                    known_cids.append(cid)
                                st = rng.choice(states)
                                filled = '0' if st in ('INTENT', 'SENT', 'UNSENT', 'SHADOW') else rng.choice(('0', '1', '2.5'))
                                return _sample_order(cid, state=st, filled=filled, pair_id=f'p-{cid_seq % 4}',
                                                     extra={'nonce': rng.randint(1, 100000)})

                            for step in range(45):
                                action = rng.choice([
                                    'single', 'batch', 'multi_same_cid', 'savepoint_rb',
                                    'raw_in_txn', 'outer_rollback', 'ext_write', 'noop_replay',
                                ])
                                if action == 'single':
                                    cid = rng.choice(known_cids) if (known_cids and rng.random() < 0.4) else None
                                    store.save_order(_make_ord(cid), 'INTENT')
                                elif action == 'batch':
                                    n = rng.randint(1, 5)
                                    batch = [_make_ord(rng.choice(known_cids) if (known_cids and rng.random() < 0.3) else None)
                                             for _ in range(n)]
                                    store.save_orders(batch, 'INTENT')
                                elif action == 'multi_same_cid':
                                    o1 = _make_ord()
                                    o2 = dict(o1, state=rng.choice(('SENT', 'UNSENT', 'TERMINAL')),
                                              filled=rng.choice(('0', '3')), nonce=o1['nonce'] + 1)
                                    with store.transaction():
                                        store.save_order(o1, 'INTENT')
                                        store.save_order(o2, 'SENT')
                                elif action == 'savepoint_rb':
                                    with store.transaction():
                                        store.save_order(_make_ord(), 'INTENT')
                                        store.db.execute('SAVEPOINT r_sp')
                                        store.save_orders([_make_ord(), _make_ord()], 'INTENT')
                                        store.db.execute('ROLLBACK TO r_sp')
                                        store.db.execute('RELEASE r_sp')
                                        if rng.random() < 0.5:
                                            store.save_order(_make_ord(), 'INTENT')
                                elif action == 'raw_in_txn':
                                    with store.transaction():
                                        store.save_order(_make_ord(), 'INTENT')
                                        store.db.execute(
                                            "INSERT OR REPLACE INTO main.meta(key, value) VALUES (?, ?)",
                                            (f'rk-{step}', '1'),
                                        )
                                        store.save_order(_make_ord(), 'INTENT')
                                elif action == 'outer_rollback':
                                    try:
                                        with store.transaction():
                                            store.save_orders([_make_ord(), _make_ord()], 'INTENT')
                                            raise RuntimeError('sim_abort')
                                    except RuntimeError:
                                        pass
                                elif action == 'ext_write':
                                    o = _make_ord()
                                    ext.execute("INSERT OR REPLACE INTO main.orders(cid, value) VALUES (?, ?)",
                                                (o['cid'], json.dumps(o)))
                                elif action == 'noop_replay' and known_cids:
                                    cid = rng.choice(known_cids)
                                    existing = store.order(cid)
                                    if existing is not None:
                                        store.save_order(existing, 'INTENT')

                                # 核心不变量：缓存 ∈ {None, 冷重建精确结果}
                                if store._non_excluded_orders_cache is not None:
                                    cached_rows = [dict(r) for r in store.iter_orders_readonly()]
                                    cold_rows = _cold_non_excluded(store)
                                    self.assertEqual(cached_rows, cold_rows, f'step={step} action={action}')
                                else:
                                    # 预热以便下一步持续检验增量正确性
                                    warm_rows = [dict(r) for r in store.iter_orders_readonly()]
                                    cold_rows = _cold_non_excluded(store)
                                    self.assertEqual(warm_rows, cold_rows, f'step={step} action={action}')
                        finally:
                            ext.close()

    def test_ts15_trigger_cache_reuse_in_read_snapshot_raw_write_and_external_drop(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / f'trig_{flag}.db'
                with Store(db_path) as store:
                    store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                    _ = store.iter_orders_readonly()
                    _ = store.orders_full_version()
                    # 1) 暖态 read_snapshot 内探针与读快照：TRIM=1 零 sqlite_master / foreign_key_list
                    sqls = []
                    store.db.set_trace_callback(sqls.append)
                    try:
                        with store.read_snapshot():
                            v1 = store.orders_full_version()
                            v2 = store.journal_fp_version()
                            rows = store.iter_orders_readonly()
                            with store.lock:
                                pv = store._table_cache_version_locked('pairs')
                    finally:
                        store.db.set_trace_callback(None)
                    self.assertIsNotNone(v1)
                    self.assertIsNotNone(v2)
                    self.assertIsNotNone(pv)
                    self.assertEqual(len(rows), 1)
                    has_trig_scan = any('sqlite_master' in s or 'foreign_key_list' in s for s in sqls)
                    if flag == '1':
                        self.assertFalse(has_trig_scan, sqls)
                    else:
                        self.assertTrue(has_trig_scan, sqls)

                    # 2) 事务内含未归账 raw 写时，save_order 写前探针仍必须全扫（P0-5）
                    raw_sqls = []
                    with store.transaction():
                        store.db.execute("INSERT OR REPLACE INTO main.meta(key, value) VALUES ('unacct', '1')")
                        store.db.set_trace_callback(raw_sqls.append)
                        try:
                            store.save_order(_sample_order('after-raw', state='INTENT', filled='0', pair_id='p1'))
                        finally:
                            store.db.set_trace_callback(None)
                    self.assertTrue(any('sqlite_master' in s for s in raw_sqls), raw_sqls)

                    # 3) 外连 DROP TRIGGER orders_update -> 即使在 read_snapshot 内也必须立即拒绝
                    _ = store.iter_orders_readonly()
                    ext = sqlite3.connect(db_path, isolation_level=None)
                    try:
                        ext.execute("DROP TRIGGER orders_update")
                    finally:
                        ext.close()
                    with store.read_snapshot():
                        self.assertIsNone(store.orders_full_version())
                        self.assertIsNone(store.journal_fp_version())
                    self.assertIsNone(store._non_excluded_orders_cache)

    def test_ts16_latest_fill_observation_fp_key_and_duplicate_key_defense(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order(
                    'filled-1', state='TERMINAL', filled='2', pair_id='p0',
                    extra={'fill_observed_at': 1000.0},
                ))
                self.assertEqual(store.latest_fill_observation(), 1000.0)
                # 零成交 INTENT 写后：TRIM=1 命中缓存零扫描 main.orders；TRIM=0 穿透重扫
                store.save_orders([
                    _sample_order('z1', state='INTENT', filled='0', pair_id='p1'),
                    _sample_order('z2', state='INTENT', filled='0', pair_id='p1'),
                ], 'INTENT')
                sqls = []
                store.db.set_trace_callback(sqls.append)
                try:
                    obs = store.latest_fill_observation()
                finally:
                    store.db.set_trace_callback(None)
                self.assertEqual(obs, 1000.0)
                scanned = any('SELECT value FROM main.orders' in s for s in sqls)
                if flag == '1':
                    self.assertFalse(scanned, sqls)
                else:
                    self.assertTrue(scanned, sqls)

                # 成交写后必须失效并反映新时间戳
                store.save_order(_sample_order(
                    'filled-2', state='TERMINAL', filled='1', pair_id='p2',
                    extra={'fill_observed_at': 2000.0},
                ))
                self.assertEqual(store.latest_fill_observation(), 2000.0)

                # 含重复键的伪零成交行：原行 {"filled":"5","filled":"0"} 被 raw 注入，后续覆盖更新绝不视为 fp 无害
                dup_raw = '{"cid":"dup-1","state":"INTENT","filled":"5","filled":"0","fill_observed_at":3000.0}'
                store.db.execute("INSERT INTO main.orders(cid, value) VALUES ('dup-1', ?)", (dup_raw,))
                # 未归账 raw 写后观测应正确重算
                obs_dup = store.latest_fill_observation()
                expected_dup = Store._compute_latest_fill_observation(store.iter_orders())
                self.assertEqual(obs_dup, expected_dup)
                # 用 save_order 覆盖 dup-1 为零成交：prev_raw 含重复键 -> _order_fp_excluded_raw(prev_raw) 为 False -> 必推进 fp 版本
                v_pre = store.journal_fp_version()
                store.save_order(_sample_order('dup-1', state='INTENT', filled='0', pair_id='pd'))
                self.assertNotEqual(store.journal_fp_version(), v_pre)
                self.assertEqual(store.latest_fill_observation(), 2000.0)

    def test_tv1_dirty_pair_txn_versions_contract(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                warm = store.iter_orders_readonly()
                v_full = store.orders_full_version()
                self.assertIsNotNone(v_full)
                with store.transaction():
                    store.pair(_sample_pair('p-dirty'))
                    # R1：orders_version / orders_pairs_version 保持 None 不变
                    self.assertIsNone(store.orders_version())
                    self.assertIsNone(store.orders_pairs_version())
                    sqls = []
                    store.db.set_trace_callback(sqls.append)
                    try:
                        self.assertEqual(store.orders_full_version(), v_full)
                        self.assertIs(store.iter_orders_readonly(), warm)
                    finally:
                        store.db.set_trace_callback(None)
                    self.assertFalse(any('FROM main.orders' in s for s in sqls), sqls)

    def test_tv2_rollback_advances_epoch_and_versions(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0'))
                v_full_before = store.orders_full_version()
                v_fp_before = store.journal_fp_version()
                ep_before = store._orders_rev_epoch
                with self.assertRaises(RuntimeError):
                    with store.transaction():
                        store.save_orders([
                            _sample_order('rb-1', state='INTENT', filled='0', pair_id='prb'),
                            _sample_order('rb-2', state='INTENT', filled='0', pair_id='prb'),
                        ], 'INTENT')
                        raise RuntimeError('force_rollback')
                self.assertGreater(store._orders_rev_epoch, ep_before)
                self.assertNotEqual(store.orders_full_version(), v_full_before)
                self.assertNotEqual(store.journal_fp_version(), v_fp_before)
                self.assertEqual([r['cid'] for r in store.iter_orders_readonly()], ['seed'])


def _assert_same_structure_and_types(tc, a, b):
    tc.assertIs(type(a), type(b))
    if isinstance(a, dict):
        tc.assertEqual(list(a.keys()), list(b.keys()))
        for k in a:
            _assert_same_structure_and_types(tc, a[k], b[k])
    elif isinstance(a, (list, tuple)):
        tc.assertEqual(len(a), len(b))
        for x, y in zip(a, b):
            _assert_same_structure_and_types(tc, x, y)
    elif isinstance(a, frozenset):
        tc.assertEqual(a, b)
    else:
        tc.assertEqual(a, b)


class TestP2DerivedCachesAndMemo(unittest.TestCase):
    """P2 派生层对抗测试：T-V1(扩展)、T-V2(扩展)、T-V3~T-V4、T-L1、T-O1、T-B1。"""

    def test_tv1_dirty_pair_txn_derived_caches_zero_orders_scan(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order(
                    'usdc-1', state='TERMINAL', filled='2', pair_id='p0',
                    ex='hyperliquid', sym='HYPERLIQUID_FUTURE_BTC_USDC', quote='USDC',
                ))
                lim = HardLimits(store, lambda: _sample_snapshot(), clock=lambda: NOW)
                # 预热三个派生缓存
                ms0 = lim._usdc_max_order_ms()
                pos0 = journal_positions(store)
                ids0 = ownership_mod._orders_crossex_identities_snapshot(store)
                with store.transaction():
                    store.pair(_sample_pair('p-dirty-derived'))
                    self.assertIsNone(store.orders_version())
                    self.assertIsNone(store.orders_pairs_version())
                    self.assertIsNotNone(store.orders_full_version())
                    sqls = []
                    store.db.set_trace_callback(sqls.append)
                    try:
                        ms1 = lim._usdc_max_order_ms()
                        pos1 = journal_positions(store)
                        ids1 = ownership_mod._orders_crossex_identities_snapshot(store)
                    finally:
                        store.db.set_trace_callback(None)
                self.assertEqual(ms1, ms0)
                self.assertEqual(pos1, pos0)
                self.assertEqual(ids1, ids0)
                if flag == '1':
                    self.assertFalse(any('FROM main.orders' in s for s in sqls), sqls)

    def test_tv2_rollback_invalidates_derived_caches(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order(
                    'o1', state='TERMINAL', filled='2', pair_id='p0',
                    ex='hyperliquid', sym='HYPERLIQUID_FUTURE_BTC_USDC', quote='USDC',
                ))
                lim = HardLimits(store, lambda: _sample_snapshot(), clock=lambda: NOW)
                _ = lim._usdc_max_order_ms()
                _ = journal_positions(store)
                _ = ownership_mod._orders_crossex_identities_snapshot(store)
                prev_ms_key = lim._usdc_order_ms_cache[0]
                prev_pos_key = ownership_mod._JOURNAL_POS_CACHE.get(store)[0]
                prev_ids_key = ownership_mod._ORDER_CROSSEX_IDS_CACHE.get(store)[0]
                with self.assertRaises(RuntimeError):
                    with store.transaction():
                        store.save_orders([
                            _sample_order('rb-a', state='INTENT', filled='0', pair_id='prb',
                                          ex='hyperliquid', sym='HYPERLIQUID_FUTURE_BTC_USDC', quote='USDC'),
                            _sample_order('rb-b', state='INTENT', filled='0', pair_id='prb',
                                          ex='hyperliquid', sym='HYPERLIQUID_FUTURE_BTC_USDC', quote='USDC'),
                        ], 'INTENT')
                        raise RuntimeError('rollback_derived')
                _ = lim._usdc_max_order_ms()
                _ = journal_positions(store)
                _ = ownership_mod._orders_crossex_identities_snapshot(store)
                if flag == '1':
                    self.assertNotEqual(lim._usdc_order_ms_cache[0], prev_ms_key)
                    self.assertNotEqual(ownership_mod._JOURNAL_POS_CACHE.get(store)[0], prev_pos_key)
                    self.assertNotEqual(ownership_mod._ORDER_CROSSEX_IDS_CACHE.get(store)[0], prev_ids_key)

    def test_tv3_two_memory_stores_identical_writes_no_cross_db_collision_r2(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as s1, Store(':memory:') as s2:
                o_btc = _sample_order('c1', state='TERMINAL', filled='2', pair_id='p1',
                                      ex='binance', sym='BINANCE_FUTURE_BTC_USDT', quote='USDT')
                o_eth = _sample_order('c1', state='TERMINAL', filled='5', pair_id='p1',
                                      ex='binance', sym='BINANCE_FUTURE_ETH_USDT', quote='USDT')
                s1.save_order(o_btc)
                s2.save_order(o_eth)
                self.assertEqual(s1.orders_full_version(), s2.orders_full_version())
                p1 = journal_positions(s1)
                p2 = journal_positions(s2)
                self.assertNotEqual(p1, p2)
                self.assertIn('crossex|BINANCE_FUTURE_BTC_USDT|long', p1)
                self.assertIn('crossex|BINANCE_FUTURE_ETH_USDT|long', p2)
                c1, _ = ownership_mod._orders_crossex_identities_snapshot(s1)
                c2, _ = ownership_mod._orders_crossex_identities_snapshot(s2)
                self.assertNotEqual(c1, c2)
                # 同一 Store 若底层 db 连接对象变更，也不得误命中旧 db 条目
                sc1 = SnapshotCache(clock=lambda: NOW, store=s1)
                sc1.publish(_sample_snapshot(1), at=NOW)
                snap1 = sc1.read_readonly()
                self.assertIs(latest_published(s1), snap1)
                own1 = ProgramOwnership(s1, clock=lambda: NOW)
                _ = own1.split(snap1)
                orig_db = s1.db
                try:
                    s1.db = s2.db
                    self.assertIsNone(latest_published(s1))
                    self.assertEqual(journal_positions(s1), p2)
                finally:
                    s1.db = orig_db

    def test_tv4_read_snapshot_never_writes_back_or_regresses_cache_r4(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order(
                    'o1', state='TERMINAL', filled='2', pair_id='p1',
                    ex='hyperliquid', sym='HYPERLIQUID_FUTURE_BTC_USDC', quote='USDC',
                ))
                lim = HardLimits(store, lambda: _sample_snapshot(), clock=lambda: NOW)
                sc = SnapshotCache(clock=lambda: NOW, store=store)
                sc.publish(_sample_snapshot(
                    1,
                    positions={'crossex|HYPERLIQUID_FUTURE_BTC_USDC|long': '2'},
                    raw_positions={
                        'crossex': [{
                            'symbol': 'HYPERLIQUID_FUTURE_BTC_USDC',
                            'exchange_type': 'HYPERLIQUID',
                            'business_type': 'FUTURE',
                            'position_side': 'LONG',
                            'position_qty': '2',
                            'quote': 'USDC',
                        }],
                        'bitget': [],
                    },
                ), at=NOW)
                snap = sc.read_readonly()
                own = ProgramOwnership(store, clock=lambda: NOW)
                # 清空全部派生缓存并在 read_snapshot 内调用
                lim._usdc_order_ms_cache = None
                ownership_mod._JOURNAL_POS_CACHE.pop(store, None)
                ownership_mod._ORDER_CONTRACTS_CACHE.pop(store, None)
                ownership_mod._ORDER_CROSSEX_IDS_CACHE.pop(store, None)
                ownership_mod._SPLIT_VERIFIED_CACHE.pop(store, None)
                with store.read_snapshot():
                    _ = lim._usdc_max_order_ms()
                    _ = journal_positions(store)
                    _ = ownership_mod._orders_contracts_snapshot(store)
                    _ = ownership_mod._orders_crossex_identities_snapshot(store)
                    _ = own.split(snap)
                if flag == '1':
                    self.assertIsNone(lim._usdc_order_ms_cache)
                    self.assertIsNone(ownership_mod._JOURNAL_POS_CACHE.get(store))
                    self.assertIsNone(ownership_mod._ORDER_CONTRACTS_CACHE.get(store))
                    self.assertIsNone(ownership_mod._ORDER_CROSSEX_IDS_CACHE.get(store))
                    self.assertIsNone(ownership_mod._SPLIT_VERIFIED_CACHE.get(store))

                # 预置更新版本条目（rev + 5），验证旧版本不得倒退覆盖
                if flag == '1':
                    cur_ver = store.orders_full_version()
                    newer_ver = (cur_ver[0] + 5, *cur_ver[1:])
                    lim._usdc_order_ms_cache = (('full', newer_ver), {'SENTINEL': 999}, frozenset())
                    ownership_mod._JOURNAL_POS_CACHE[store] = ((('full', newer_ver), ownership_mod.decimal_context_key()), store.db, {'SENTINEL': Decimal('1')})
                    ownership_mod._ORDER_CONTRACTS_CACHE[store] = (('full', newer_ver), store.db, frozenset([('SENTINEL', 'X')]))
                    ownership_mod._ORDER_CROSSEX_IDS_CACHE[store] = (('full', newer_ver), store.db, frozenset([('SENTINEL', 'X')]), {})
                    _ = lim._usdc_max_order_ms()
                    _ = journal_positions(store)
                    _ = ownership_mod._orders_contracts_snapshot(store)
                    _ = ownership_mod._orders_crossex_identities_snapshot(store)
                    self.assertEqual(lim._usdc_order_ms_cache[0], ('full', newer_ver))
                    self.assertEqual(ownership_mod._JOURNAL_POS_CACHE[store][0][0], ('full', newer_ver))
                    self.assertEqual(ownership_mod._ORDER_CONTRACTS_CACHE[store][0], ('full', newer_ver))
                    self.assertEqual(ownership_mod._ORDER_CROSSEX_IDS_CACHE[store][0], ('full', newer_ver))

    def test_tl1_journal_exposure_702_rows_zero_second_pass_miss_and_dup_key(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                rows = [
                    (f'e-{i:04d}', json.dumps(_sample_order(
                        f'e-{i:04d}', state='TERMINAL', filled='1', pair_id=f'p-{i}',
                        ex='binance', sym='BINANCE_FUTURE_BTC_USDT',
                        extra={'price': str(100 + (i % 50))},
                    )))
                    for i in range(702)
                ]
                with store.lock:
                    store.db.execute('BEGIN IMMEDIATE')
                    store.db.executemany('INSERT INTO main.orders(cid, value) VALUES (?, ?)', rows)
                    store.db.execute('COMMIT')
                    store._accounted_total_changes = store.db.total_changes
                lim = HardLimits(store, lambda: _sample_snapshot(), clock=lambda: NOW)
                _journal_exposure.cache_clear()
                lim._snapshot_raw_ledger('none-cid', 'none-pair', None)
                m1 = _journal_exposure.cache_info().misses
                lim._snapshot_raw_ledger('none-cid', 'none-pair', None)
                m2 = _journal_exposure.cache_info().misses
                self.assertEqual(m1, 702)
                if flag == '1':
                    self.assertEqual(m2 - m1, 0)
                else:
                    self.assertEqual(m2 - m1, 702)
                # 重复键行连续两次均必须抛 ValueError('duplicate_json_key')
                dup_raw = '{"cid":"dup","state":"TERMINAL","filled":"1","filled":"2"}'
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
                        _journal_exposure(dup_raw)

    def test_to1_program_ownership_split_memo_invalidation_and_guards_p0_2(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order(
                    'o-btc', state='TERMINAL', filled='2', pair_id='p-btc',
                    ex='binance', sym='BINANCE_FUTURE_BTC_USDT', quote='USDT',
                ))
                sc = SnapshotCache(clock=lambda: NOW, store=store)
                sc.publish(_sample_snapshot(1), at=NOW)
                snap = sc.read_readonly()
                own = ProgramOwnership(store, clock=lambda: NOW)

                verify_calls = [0]
                orig_verify = ownership_mod._verify_split_inputs

                def _spy_verify(*args, **kwargs):
                    verify_calls[0] += 1
                    return orig_verify(*args, **kwargs)

                with patch.object(ownership_mod, '_verify_split_inputs', side_effect=_spy_verify):
                    r1 = own.split(snap)
                    r2 = own.split(snap)
                    self.assertEqual(r1, r2)
                    self.assertIsNot(r1, r2)  # 返回字典每次重建
                    if flag == '1':
                        self.assertEqual(verify_calls[0], 1)
                    else:
                        self.assertEqual(verify_calls[0], 2)

                    # 1) 变更 external_contracts -> 失配
                    ext_id = {
                        'route': 'crossex', 'exchange_type': 'BINANCE', 'business': 'FUTURE',
                        'symbol': 'BINANCE_FUTURE_ETH_USDT', 'quote': 'USDT', 'dex': '',
                    }
                    before = verify_calls[0]
                    store.set_meta('external_contracts', {
                        digest(ext_id): {'identity': ext_id, 'forbidden': True, 'registered': True}
                    })
                    _ = own.split(snap)
                    self.assertEqual(verify_calls[0], before + 1)

                    # 2) 变更 orders -> 失配
                    before = verify_calls[0]
                    store.save_order(_sample_order(
                        'o-extra', state='INTENT', filled='0', pair_id='p-extra',
                        ex='binance', sym='BINANCE_FUTURE_BTC_USDT', quote='USDT',
                    ))
                    _ = own.split(snap)
                    self.assertEqual(verify_calls[0], before + 1)

                    # 3) 变更 pairs -> 失配
                    before = verify_calls[0]
                    store.pair(_sample_pair('p-new-pair'))
                    _ = own.split(snap)
                    self.assertEqual(verify_calls[0], before + 1)

                    # 4) 变更 program_crash_claims -> 失配
                    before = verify_calls[0]
                    store.set_meta('program_crash_claims', [['crossex', 'BINANCE_FUTURE_SOL_USDT']])
                    _ = own.split(snap)
                    self.assertEqual(verify_calls[0], before + 1)

                    # 5) 变更 Decimal 上下文 -> 失配（R5）
                    before = verify_calls[0]
                    with localcontext() as ctx:
                        ctx.prec = 34
                        _ = own.split(snap)
                    self.assertEqual(verify_calls[0], before + 1)

                    # 6) 非 latest_published 的 FrozenDict（手工构造或 meta_readonly）-> 绝不记忆
                    forged = freeze_json_strict(copy.deepcopy(_sample_snapshot(1)))
                    meta_ro_snap = store.meta_readonly('account_snapshot')
                    for fake_snap in (forged, meta_ro_snap):
                        before = verify_calls[0]
                        _ = own.split(fake_snap)
                        _ = own.split(fake_snap)
                        self.assertEqual(verify_calls[0], before + 2)

                    # 7) monkeypatch store.meta / store.iter_pairs -> 不命中且走 hook（P0-2）
                    _ = own.split(snap)  # 确保先暖机
                    meta_hits = [0]
                    orig_meta = Store.meta

                    def _hook_meta(key, default=None):
                        meta_hits[0] += 1
                        return orig_meta(store, key, default)

                    before = verify_calls[0]
                    with patch.object(store, 'meta', side_effect=_hook_meta):
                        _ = own.split(snap)
                    self.assertEqual(verify_calls[0], before + 1)
                    self.assertGreater(meta_hits[0], 0)

                    pairs_hits = [0]
                    orig_iter_pairs = Store.iter_pairs

                    def _hook_iter_pairs(*args, **kwargs):
                        pairs_hits[0] += 1
                        return orig_iter_pairs(store, *args, **kwargs)

                    before = verify_calls[0]
                    with patch.object(store, 'iter_pairs', side_effect=_hook_iter_pairs):
                        _ = own.split(snap)
                    self.assertEqual(verify_calls[0], before + 1)
                    self.assertGreater(pairs_hits[0], 0)

                # 8) 首轮抛 ExternalUnverifiable，第二轮仍抛（异常绝不入缓存，R3）
                bad_snap_raw = _sample_snapshot(
                    2,
                    positions={'crossex|BINANCE_FUTURE_BTC_USDT|long': '999'},  # 与 raw_positions=2 失配
                )
                sc.publish(bad_snap_raw, at=NOW)
                bad_snap = sc.read_readonly()
                for _ in range(2):
                    with self.assertRaises(ExternalUnverifiable):
                        own.split(bad_snap)

    def test_tb1_thaw_type_parity_and_isolation(self):
        sample = {
            'none': None,
            'bool_t': True,
            'bool_f': False,
            'int': 42,
            'float': 3.14,
            'str': 'hello',
            'bytes': b'abc',
            'dec': Decimal('123.456'),
            'empty_dict': {},
            'empty_list': [],
            'empty_tuple': (),
            'empty_fset': frozenset(),
            'nested': {
                'list': [{'k': (1, Decimal('2.5'), frozenset(('a', 'b')))}, []],
                'tuple': ({'inner': [1, 2]}, 'x'),
            },
        }
        frozen = freeze_json_strict(sample)
        self.assertIsInstance(frozen, FrozenDict)
        thawed = _thaw(frozen)
        deep = copy.deepcopy(frozen)
        _assert_same_structure_and_types(self, thawed, deep)
        # 修改返回值不影响冻结源
        thawed['nested']['list'][0]['k'] = 'MUTATED'
        thawed['empty_list'].append(1)
        self.assertNotEqual(frozen['nested']['list'][0]['k'], 'MUTATED')
        self.assertEqual(len(frozen['empty_list']), 0)
        # SnapshotCache.read() 在 TRIM=1/0 下修改返回值均不影响 read_readonly()
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                sc = SnapshotCache(clock=lambda: NOW, store=store)
                sc.publish(_sample_snapshot(1), at=NOW)
                r = sc.read()
                self.assertIs(type(r), dict)
                self.assertIs(type(r['raw_positions']['crossex']), list)
                r['positions']['INJECTED'] = '999'
                r['raw_positions']['crossex'].append({'fake': 1})
                ro = sc.read_readonly()
                self.assertNotIn('INJECTED', ro['positions'])
                self.assertEqual(len(ro['raw_positions']['crossex']), 1)


def _mk_inst(exchange, base='ETH', quote='USDT', symbol=None, raw_symbol=None):
    raw = raw_symbol or f'{base}{quote}'
    sym = symbol or (
        f'{exchange.upper()}_FUTURE_{base}_{quote}'
        if exchange != 'bitget' else f'{base}{quote}'
    )
    return Instrument(
        Market(exchange, 'future', raw),
        Spec(base, quote, '1', '0.01', '0.01', '5'),
        sym,
        '0.01',
    )


def _build_hedge_world(store, *, now=NOW, pair_id='p-hg', anchor_mode=False):
    inst_bn = _mk_inst('binance', 'ETH', 'USDT')
    inst_bg = _mk_inst('bitget', 'ETH', 'USDT')
    funding_ok = [
        {'rate': '0.0001', 'max_abs_24h': '0.0005', 'interval': 8,
         'captured_at': now - 5, 'next': now + 3600, 'history_ok': True},
        {'rate': '0.0001', 'max_abs_24h': '0.0005', 'interval': 8,
         'captured_at': now - 5, 'next': now + 3600, 'history_ok': True},
    ]
    vals = {
        'order_usd_max': 150, 'maker_order_usd_max': 150, 'max_total_open_usd': 600,
        'daily_loss_stop_usd': 100, 'total_loss_stop_usd': 150, 'max_equity_drop_usd': 150,
        'max_book_age_seconds': 2, 'maker_enabled': 1,
    }
    res = {
        'maker_leg': 0, 'hedge_leg': 1, 'quantity': '0.14', 'maker_price': '100.00',
        'hedge_limit_price': '101.00', 'hedge_emergency_limit_price': '100.20',
        'hedge_max_usd': '20.00', 'hedge_max_native_notional': '20.00',
        'maker_fee_rate': '0', 'hedge_fee_rate': '0',
        'reserved_leg_native_qty': ['0.14', '0.14'],
        'reserved_upper_price': ['100.00', '101.00'],
    }
    # 先放一笔历史其它交易对的终态单以供 others 记忆路径测试
    store.save_order({
        'pair_id': 'p-hist', 'cid': 'hist-1', 'leg': 0, 'side': 'buy',
        'instrument': inst_bn.dump(), 'position_side': 'long', 'reduce_only': False,
        'role': 'ioc_open', 'time_in_force': 'IOC', 'created_at': now - 100,
        'quantity': '0.10', 'price': '100.00', 'state': 'TERMINAL',
        'filled': '0.10', 'vwap': '100.00', 'fee': '0',
        'fill_ms': int((now - 100) * 1000), 'accounting_pending': False,
    })
    hist_fp = journal_fingerprint(store)
    anchor = {
        'verified': True, 'scope': 'program', 'funding_verified': True,
        'funding_daily_verified': True, 'snapshot_version': 1, 'revision': 0,
        'equity_revision': 0, 'funding_ownership_revision': 0, 'day': day(now),
        'captured_at': now - 2, 'program_daily': '0', 'program_total': '0',
        'program_upnl': '0', 'program_funding': '0', 'program_funding_total': '0',
        'external_fx': {}, 'program_journal': hist_fp,
    }
    pair = {
        'id': pair_id, 'state': 'OPENING', 'maker_phase': 'HEDGE_PENDING',
        'entry_mode': 'maker_taker', 'instruments': [inst_bn.dump(), inst_bg.dump()],
        'maker_reservation': res, 'config_at_open': {'values': vals},
        'funding': funding_ok, 'baseline_at_open': '0', 'maker_cid': 'mk-' + pair_id,
    }
    if anchor_mode:
        pair['certified_proof_anchor'] = anchor
    store.pair(pair)
    store.save_order({
        'pair_id': pair_id, 'cid': 'mk-' + pair_id, 'leg': 0, 'side': 'buy',
        'instrument': inst_bn.dump(), 'position_side': 'long', 'reduce_only': False,
        'role': 'maker_open', 'time_in_force': 'POC', 'created_at': now - 1,
        'quantity': '0.14', 'price': '100.00', 'state': 'TERMINAL',
        'filled': '0.14', 'vwap': '100.00', 'fee': '0',
        'fill_ms': int((now - 1) * 1000), 'accounting_pending': False,
    })
    hedge_intent = {
        'pair_id': pair_id, 'cid': 'hg-' + pair_id, 'leg': 1, 'side': 'sell',
        'instrument': inst_bg.dump(), 'position_side': 'short', 'reduce_only': False,
        'role': 'hedge_open', 'time_in_force': 'IOC', 'created_at': now,
        'quantity': '0.14', 'price': '101.00', 'reserved_hedge_authorized': True,
    }
    store.save_order(dict(hedge_intent, state='INTENT', filled='0'))
    store.set_meta('state', 'RUNNING')
    store.set_meta('account_equity_baseline', {'crossex': '1000', 'bitget': '1000'})
    store.set_meta('external_attribution_revision', 0)
    store.set_meta('equity_baseline_revision', 0)
    store.set_meta('stop_locks', {})
    snap_raw = {
        'captured_at': now, 'margins': [10, 10], 'liabilities': [],
        'equity_by_venue': {'crossex': '1000', 'bitget': '1000'},
        'positions': {'crossex|BINANCE_FUTURE_ETH_USDT|long': '0.24'},
        'raw_positions': {
            'crossex': [{
                'symbol': 'BINANCE_FUTURE_ETH_USDT', 'exchange_type': 'BINANCE',
                'business_type': 'FUTURE', 'position_side': 'LONG',
                'position_qty': '0.24', 'quote': 'USDT',
            }],
            'bitget': [],
        },
        'upnl_by_position': {'crossex|BINANCE_FUTURE_ETH_USDT|long': '0'},
        'notionals': {'crossex|BINANCE_FUTURE_ETH_USDT|long': '24.00'},
        'marks': {'crossex|BINANCE_FUTURE_ETH_USDT|long': '100.00'},
        'external_fx': {},
    }
    sc = SnapshotCache(clock=lambda: now, store=store)
    sc.publish(snap_raw, at=now)
    if anchor_mode:
        # 发布第 2 版快照令 external_income 处于 external_refresh_pending（走 anchor 路径）
        sc.publish(snap_raw, at=now)
    else:
        store.set_meta('external_income', {
            'verified': True, 'scope': 'program', 'funding_verified': True,
            'funding_daily_verified': True, 'snapshot_version': sc.version,
            'revision': 0, 'equity_revision': 0, 'funding_ownership_revision': 0,
            'day': day(now), 'captured_at': now, 'program_daily': '0',
            'program_total': '0', 'program_upnl': '0', 'program_funding': '0',
            'program_funding_total': '0', 'external_fx': {},
            'program_journal': journal_fingerprint(store),
        })
    lim = HardLimits(store, sc.read, clock=lambda: now)
    return sc, lim, pair, hedge_intent, inst_bn, inst_bg


class TestP3ExecutionLayerAndErrorMatrix(unittest.TestCase):
    """P3 执行层对抗测试：T-L2, T-M1~2, T-E1~2, T-X1 及 T-S15 扩展。"""

    def test_tl2_hardlimits_zero_copy_and_hook_fallback(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                sc, lim, pair, _, inst_bn, _ = _build_hedge_world(store)
                ioc_intent = {
                    'pair_id': 'p-ioc', 'cid': 'ioc-1', 'leg': 0, 'side': 'buy',
                    'instrument': inst_bn.dump(), 'position_side': 'long',
                    'reduce_only': False, 'role': 'ioc_open', 'time_in_force': 'IOC',
                    'created_at': NOW, 'quantity': '0.10', 'price': '100.00',
                }
                # 预热一次使 liability_attribution 落库、缓存预热
                lim.check_order(ioc_intent)
                snap_obj = sc.read_readonly()
                deepcopy_snap_calls = [0]
                orig_deepcopy = copy.deepcopy

                def _spy_deepcopy(x, *args, **kwargs):
                    if x is snap_obj or (isinstance(x, dict) and 'raw_positions' in x and 'equity_by_venue' in x):
                        deepcopy_snap_calls[0] += 1
                    return orig_deepcopy(x, *args, **kwargs)

                sqls = []
                store.db.set_trace_callback(sqls.append)
                try:
                    with patch('copy.deepcopy', side_effect=_spy_deepcopy):
                        lim.check_order(ioc_intent)
                finally:
                    store.db.set_trace_callback(None)
                if flag == '1':
                    self.assertEqual(deepcopy_snap_calls[0], 0)
                    # T-S15 扩展：暖态 check_order 内零 sqlite_master / foreign_key_list
                    self.assertFalse(
                        any('sqlite_master' in s or 'foreign_key_list' in s for s in sqls),
                        sqls,
                    )

                # Hook 1: account_cache.read 被 hook -> 不走 read_readonly()
                ro_calls = [0]
                orig_ro = SnapshotCache.read_readonly

                def _spy_ro():
                    ro_calls[0] += 1
                    return orig_ro(sc)

                orig_read = SnapshotCache.read
                with patch.object(sc, 'read_readonly', side_effect=_spy_ro), \
                     patch.object(sc, 'read', side_effect=lambda: orig_read(sc)):
                    lim.check_order(ioc_intent)
                self.assertEqual(ro_calls[0], 0)

                # Hook 2: limits.liabilities 被 hook -> 回退 self.snapshot()（不走 read_readonly()）
                orig_liab = HardLimits.liabilities
                with patch.object(sc, 'read_readonly', side_effect=_spy_ro), \
                     patch.object(lim, 'liabilities', side_effect=lambda s: orig_liab(lim, s)):
                    lim.check_order(ioc_intent)
                self.assertEqual(ro_calls[0], 0)

    def test_tm1_maker_hooks_signature_and_cache_r2_r4(self):
        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                sc, lim, pair, hedge_intent, _, _ = _build_hedge_world(store, anchor_mode=True)
                # 1) monkeypatch limits.check_equity -> 按原单参签名调用（绝不传 persist_unchanged）
                seen_args = []

                def _hook_check_equity(snap):
                    seen_args.append(snap)
                    return False

                with patch.object(lim, 'check_equity', side_effect=_hook_check_equity):
                    maker_mod.authorize_reserved_hedge(
                        store, lim, sc.read(), pair, hedge_intent, NOW
                    )
                self.assertEqual(len(seen_args), 1)

                # 2) monkeypatch maker.authorize_reserved_hedge -> limits.check_order 必须调到替身
                auth_hits = [0]
                orig_auth = maker_mod.authorize_reserved_hedge

                def _hook_auth(*args, **kwargs):
                    auth_hits[0] += 1
                    return orig_auth(*args, **kwargs)

                with patch.object(maker_mod, 'authorize_reserved_hedge', side_effect=_hook_auth):
                    lim.check_order(hedge_intent)
                self.assertEqual(auth_hits[0], 1)

                # 3) R4：直接调 _verify_reserved_hedge_in_snapshot 在 read_snapshot() 内绝不写回
                maker_mod._OTHER_POS_CACHE.pop(store, None)
                maker_mod._OTHER_FP_CACHE.pop(store, None)
                with store.read_snapshot():
                    maker_mod._verify_reserved_hedge_in_snapshot(
                        store, lim, sc.read_readonly(), pair, hedge_intent, NOW
                    )
                self.assertIsNone(maker_mod._OTHER_POS_CACHE.get(store))
                self.assertIsNone(maker_mod._OTHER_FP_CACHE.get(store))

                # 4) 经 authorize_reserved_hedge 成功退出后才写回（_read_snapshot_depth==0），第 2 遍命中
                maker_mod.authorize_reserved_hedge(store, lim, sc.read_readonly(), pair, hedge_intent, NOW)
                if flag == '1':
                    self.assertIsNotNone(maker_mod._OTHER_POS_CACHE.get(store))
                    self.assertIsNotNone(maker_mod._OTHER_FP_CACHE.get(store))
                else:
                    self.assertIsNone(maker_mod._OTHER_POS_CACHE.get(store))
                    self.assertIsNone(maker_mod._OTHER_FP_CACHE.get(store))

        # 5) R2：双 :memory: 库相同写入序列，maker 记忆互不碰撞
        with _trim_env('1'), Store(':memory:') as s1, Store(':memory:') as s2:
            sc1, lim1, p1, h1, _, _ = _build_hedge_world(s1, pair_id='p-same', anchor_mode=True)
            sc2, lim2, p2, h2, _, _ = _build_hedge_world(s2, pair_id='p-same', anchor_mode=True)
            self.assertEqual(s1.orders_full_version(), s2.orders_full_version())
            maker_mod.authorize_reserved_hedge(s1, lim1, sc1.read_readonly(), p1, h1, NOW)
            self.assertIsNotNone(maker_mod._OTHER_POS_CACHE.get(s1))
            self.assertIsNone(maker_mod._OTHER_POS_CACHE.get(s2))
            self.assertIsNotNone(maker_mod._OTHER_FP_CACHE.get(s1))
            self.assertIsNone(maker_mod._OTHER_FP_CACHE.get(s2))

    def test_tm2_hedge_commit_counts_unchanged_and_snap_ver_bump(self):
        def _count_wal_commits(store, fn):
            """精确统计 SQLite WAL 提交次数（含显式 COMMIT 与事务外顶层 autocommit DML，排除触发器子句）。"""
            commits = []
            in_tx = [False]
            # SQLite 触发器会对 meta_revision/table_revision 产生伴随 SQL，仅统计显式 COMMIT 与事务外主表 DML
            top_dml = ('INSERT INTO MAIN.META', 'INSERT INTO META', 'UPDATE MAIN.META',
                       'INSERT INTO MAIN.ORDERS', 'INSERT INTO MAIN.PAIRS', 'INSERT INTO EVENTS')

            def _trace(sql):
                s = sql.strip().upper()
                if s.startswith('BEGIN'):
                    in_tx[0] = True
                elif s == 'COMMIT':
                    if in_tx[0]:
                        commits.append('COMMIT')
                    in_tx[0] = False
                elif s.startswith('ROLLBACK') and not s.startswith('ROLLBACK TO'):
                    in_tx[0] = False
                elif not in_tx[0] and any(s.startswith(p) for p in top_dml):
                    # 同一 autocommit 语句在带触发器时 SQLite 会重复回调外层 SQL，按 total_changes 变化去重
                    tc = store.db.total_changes
                    if not commits or commits[-1] != ('AUTO', tc):
                        commits.append(('AUTO', tc))

            store.db.set_trace_callback(_trace)
            try:
                fn()
            finally:
                store.db.set_trace_callback(None)
            return len(commits), commits

        for flag in ('1', '0'):
            with self.subTest(trim=flag), _trim_env(flag), Store(':memory:') as store:
                sc, lim, pair, hedge_intent, _, _ = _build_hedge_world(store)
                # 先跑一次使 account_equity_current / liabilities / liability_attribution 落库对齐快照 v1
                maker_mod.authorize_reserved_hedge(store, lim, sc.read_readonly(), pair, hedge_intent, NOW)
                # 1) 同快照复跑（权益/负债/归因未变）：TRIM=1 必须 0 次 WAL 提交，TRIM=0 >= 3 次 WAL 提交
                n1, c1 = _count_wal_commits(
                    store,
                    lambda: maker_mod.authorize_reserved_hedge(store, lim, sc.read_readonly(), pair, hedge_intent, NOW),
                )
                if flag == '1':
                    self.assertEqual(n1, 0, c1)
                else:
                    self.assertGreaterEqual(n1, 3, c1)

                # 2) 仅 snapshot_version 递增（重新 publish 同数据）：TRIM=1 恰 1 次单事务 COMMIT（P1-4）
                snap2_raw = copy.deepcopy(sc.read())
                sc.publish(snap2_raw, at=NOW)
                store.set_meta('external_income', {
                    'verified': True, 'scope': 'program', 'funding_verified': True,
                    'funding_daily_verified': True, 'snapshot_version': sc.version,
                    'revision': 0, 'equity_revision': 0, 'funding_ownership_revision': 0,
                    'day': day(NOW), 'captured_at': NOW, 'program_daily': '0',
                    'program_total': '0', 'program_upnl': '0', 'program_funding': '0',
                    'program_funding_total': '0', 'external_fx': {},
                    'program_journal': journal_fingerprint(store),
                })
                n2, c2 = _count_wal_commits(
                    store,
                    lambda: maker_mod.authorize_reserved_hedge(store, lim, sc.read_readonly(), pair, hedge_intent, NOW),
                )
                if flag == '1':
                    self.assertEqual(n2, 1, c2)
                else:
                    self.assertGreaterEqual(n2, 3, c2)

    def test_te1_cold_release_passes_and_ttl_crossing_p0_3(self):
        def _run_cold_release(flag, clock_fn, *, book_ts=NOW, watch_exp=NOW + 100.0,
                              funding_cap=NOW - 5, config_fx_at=None):
            with _trim_env(flag), Store(':memory:') as store:
                inst0 = _mk_inst('binance', 'BTC', 'USDT')
                inst1 = _mk_inst('bitget', 'BTC', 'USDT')
                bk0 = Book(bids=[['99.9', '10']], asks=[['100.0', '10']],
                           received_at=book_ts, exchange_at=book_ts).to_dict()
                bk1 = Book(bids=[['100.5', '10']], asks=[['100.6', '10']],
                           received_at=book_ts, exchange_at=book_ts).to_dict()
                funding_ok = [
                    {'rate': '0.0001', 'max_abs_24h': '0.0005', 'interval': 8,
                     'captured_at': funding_cap, 'next': NOW + 3600, 'history_ok': True},
                    {'rate': '0.0001', 'max_abs_24h': '0.0005', 'interval': 8,
                     'captured_at': funding_cap, 'next': NOW + 3600, 'history_ok': True},
                ]
                pair = {
                    'id': 'p-rel', 'state': 'OPENING', 'entry_mode': 'taker',
                    'instruments': [inst0.dump(), inst1.dump()],
                    'last_books': [bk0, bk1], 'funding': funding_ok,
                    'baseline_at_open': '0', 'watch_expires_at': watch_exp,
                    'fill': {'quantity': '0.1'},
                }
                if config_fx_at is not None:
                    pair['config_at_open'] = {
                        'values': {
                            'order_usd_max': 150, 'max_total_open_usd': 600,
                            'max_book_age_seconds': 5, 'max_book_skew_ms': 5000,
                            'max_funding_diff_bps_h': 50, 'max_funding_rate_8h': 0.005,
                            'max_baseline_bps': 50, 'max_baseline_mad_bps': 10,
                            'max_normal_deviation_bps': 50, 'max_reference_age_seconds': 300,
                            'min_outlier_share': 0.5, 'min_venues': 2,
                            'min_excess_bps': 1, 'min_target_net_bps': 1,
                        },
                    }
                store.pair(pair)
                intents = [
                    {'pair_id': 'p-rel', 'cid': 'rel-0', 'leg': 0, 'side': 'buy',
                     'instrument': inst0.dump(), 'position_side': 'long', 'reduce_only': False,
                     'quantity': '0.1', 'price': '100.0'},
                    {'pair_id': 'p-rel', 'cid': 'rel-1', 'leg': 1, 'side': 'sell',
                     'instrument': inst1.dump(), 'position_side': 'short', 'reduce_only': False,
                     'quantity': '0.1', 'price': '100.5'},
                ]
                eng = object.__new__(Engine)
                eng.store = store
                eng.clock = clock_fn
                eng.phase3_mode = 0
                eng.phase3_version = 1
                eng.phase3_env = {}
                eng.ws_markets = {}
                eng.opening_limits = OpeningLimits()
                eng.settings = None
                eng.executor = type('ExStub', (), {'lock': threading.RLock(), '_active_pair_timing': {}})()
                eng.limits = type('LimStub', (), {'leg': dec('150'), 'total': dec('600')})()
                passes = [0]
                eng.check_send_config = lambda p, i: None
                eng.check_cached_volumes = lambda *a, **kw: None
                eng._check_instrument_cooldowns = lambda i: None
                eng.check_order = lambda i: None
                eng.can_open = lambda *a, **kw: True
                eng._batch_can_open = lambda *a, **kw: True
                eng._send_room = lambda cfg, ords: dec('600')
                eng._check_funding = lambda *a, **kw: None
                eng._check_open_config = lambda cfg: None
                eng._check_outlier = lambda *a, **kw: None
                eng._check_watch_epoch = lambda p: None
                eng._require_current_mapping = lambda now: None
                eng.fees_for = lambda insts, now: (dec('0'), dec('0'))
                if config_fx_at is not None:
                    def _fx_check(insts, now):
                        if now - config_fx_at > 10.0:
                            raise ValueError('fx_quote_stale')
                        return None
                    eng._trading_fx_band = _fx_check
                else:
                    eng._trading_fx_band = lambda insts, now: None

                def _spy_send_size(*args, **kwargs):
                    passes[0] += 1

                eng.check_send_size = _spy_send_size
                err_code = None
                try:
                    with patch('tools.crossex_exec.engine.send_review', return_value=None):
                        eng.check_release(intents)
                except Exception as exc:
                    err_code = (type(exc).__name__, str(exc))
                # check_release 在冷循环前有 1 次预检 check_send_size，故冷循环遍数 = passes[0] - 1
                loop_passes = max(0, passes[0] - 1)
                return loop_passes, getattr(eng, '_last_release_passes', None), err_code

        # 1) 静态时钟：TRIM=1/0 均为 1 遍
        for flag in ('1', '0'):
            p, diag_p, err = _run_cold_release(flag, lambda: NOW)
            self.assertIsNone(err)
            self.assertEqual(p, 1)
            if flag == '1':
                self.assertEqual(diag_p, 1)

        # 2) 大步进（+20ms > 10ms eps，仍未超盘口鲜度）：TRIM=1/0 均为 4 遍
        for flag in ('1', '0'):
            t2 = [NOW]

            def _step_20ms():
                v = t2[0]
                t2[0] += 0.020
                return v

            p2, diag_p2, err2 = _run_cold_release(flag, _step_20ms)
            self.assertIsNone(err2)
            self.assertEqual(p2, 4)
            if flag == '1':
                self.assertEqual(diag_p2, 4)

        # 3) +1ms 步进：TRIM=1 2 遍，TRIM=0 4 遍
        for flag, expected_passes in (('1', 2), ('0', 4)):
            t = [NOW]

            def _step_1ms():
                v = t[0]
                t[0] += 0.001
                return v

            p, diag_p, err = _run_cold_release(flag, _step_1ms)
            self.assertIsNone(err)
            self.assertEqual(p, expected_passes)
            if flag == '1':
                self.assertEqual(diag_p, 2)

        # 4) 第 1 遍内跨越 watch_expires_at / 资费 TTL / FX TTL（+2ms 跨界）：TRIM=1 与 TRIM=0 同码拒单（P0-3）
        for scenario, kwargs, expected_err in (
            ('watch_ttl', dict(watch_exp=NOW + 0.003), ('ValueError', 'open_gate_changed')),
            ('funding_ttl', dict(funding_cap=NOW - 299.997), ('ValueError', 'send_funding_stale')),
            ('fx_ttl', dict(config_fx_at=NOW - 9.997), ('ValueError', 'fx_quote_stale')),
        ):
            results = {}
            for flag in ('1', '0'):
                t = [NOW]

                def _cross_ttl():
                    v = t[0]
                    t[0] += 0.002
                    return v

                results[flag] = _run_cold_release(flag, _cross_ttl, **kwargs)
            self.assertEqual(results['1'][2], expected_err, scenario)
            self.assertEqual(results['1'][2], results['0'][2], scenario)

    def test_te2_sentinel_book_age_knob_and_telemetry(self):
        # 1) 直接验证 _w7_max_book_age_s 合法域与回退语义
        for raw, base_cap, expected in (
            (None, 1.0, 1.0),
            ('', 1.0, 1.0),
            ('abc', 1.0, 1.0),
            ('nan', 1.0, 1.0),
            ('inf', 1.0, 1.0),
            ('-5', 1.0, 1.0),
            ('49', 1.0, 1.0),
            ('1001', 1.0, 1.0),
            ('50', 1.0, 0.05),
            ('600', 1.0, 0.6),
            ('1000', 1.0, 1.0),
            ('600', 0.4, 0.4),  # 只收紧不放宽 limits.book_age_seconds
        ):
            env = {} if raw is None else {'CROSSEX_W7_MAX_BOOK_AGE_MS': raw}
            with patch.dict(os.environ, env, clear=False):
                if raw is None:
                    os.environ.pop('CROSSEX_W7_MAX_BOOK_AGE_MS', None)
                self.assertAlmostEqual(engine_mod._w7_max_book_age_s(base_cap), expected, places=6)

        # 2) _w7_final_gate_memory 端到端验证：TRIM=1 生效且写 w7_book_age_ms；TRIM=0 不读取环境变量
        class _FakeBundle:
            def __init__(self, age_s, mono_now):
                self.books = [None, None]
                self.recv_mono = [mono_now - age_s, mono_now - age_s]
                self.recv_wall = [NOW - age_s, NOW - age_s]
                self.peer_books = {}
                self.peer_monos = {}

        eng = object.__new__(Engine)
        eng._w7_gate_gen = 1
        eng.phase3_mode = 3
        eng.phase3_version = 1
        eng._w7_release_guard_memory = lambda *a, **kw: None
        eng._w7_funding_equivalent = lambda *a, **kw: True
        eng._require_w7_release_funding = lambda *a, **kw: None
        eng.executor = type('ExStub', (), {'_active_pair_timing': {}})()

        seen_ages = []
        eng._w7_check_book_times = lambda bundle, age, now, mono: seen_ages.append(age)
        lim_stub = type('LStub', (), {'book_age_seconds': 2.0, '_w7_runtime': (3, 1), 'books': lambda self, *a, **kw: None})()
        ctx = {'w7_gen': 1}
        mono = 1000.0
        bundle = _FakeBundle(0.35, mono)

        with _trim_env('1'), patch.dict(os.environ, {'CROSSEX_W7_MAX_BOOK_AGE_MS': '600'}), \
             patch('tools.crossex_exec.engine.time.monotonic', return_value=mono):
            eng._w7_final_gate_memory(ctx, [], {}, bundle, lim_stub, [], NOW)
        self.assertEqual(seen_ages[-1], 0.6)
        self.assertEqual(eng.executor._active_pair_timing.get('w7_book_age_ms'), 350)

        # TRIM=0 不读取 CROSSEX_W7_MAX_BOOK_AGE_MS 且不写 w7_book_age_ms
        eng.executor._active_pair_timing.clear()
        with _trim_env('0'), patch.dict(os.environ, {'CROSSEX_W7_MAX_BOOK_AGE_MS': '600'}), \
             patch.object(os.environ, 'get', wraps=os.environ.get) as env_get, \
             patch('tools.crossex_exec.engine.time.monotonic', return_value=mono):
            eng._w7_final_gate_memory(ctx, [], {}, bundle, lim_stub, [], NOW)
        self.assertEqual(seen_ages[-1], 1.0)
        self.assertNotIn('w7_book_age_ms', eng.executor._active_pair_timing)
        self.assertEqual(
            sum(1 for c in env_get.call_args_list if c.args and c.args[0] == 'CROSSEX_W7_MAX_BOOK_AGE_MS'),
            0,
        )

    def test_tx1_error_code_priority_matrix_parity(self):
        """错误码优先级矩阵在 TRIM=1 与 TRIM=0 下逐一完全一致。"""
        def _run_case(case_name, flag):
            with _trim_env(flag), Store(':memory:') as store:
                sc, lim, pair, hedge_intent, inst_bn, inst_bg = _build_hedge_world(store)
                if case_name == 'equity_halt_vs_leg_limit':
                    store.set_meta('state', 'HALTED')
                    big_intent = {
                        'pair_id': 'p-big', 'cid': 'big-1', 'leg': 0, 'side': 'buy',
                        'instrument': inst_bn.dump(), 'position_side': 'long',
                        'reduce_only': False, 'role': 'ioc_open', 'time_in_force': 'IOC',
                        'created_at': NOW, 'quantity': '50', 'price': '100.00',  # $5000 >> $150 leg limit
                    }
                    try:
                        lim.check_order(big_intent)
                    except Exception as exc:
                        return type(exc).__name__, str(exc)
                elif case_name == 'reserved_hedge_gap_vs_account_liability':
                    bad_snap = copy.deepcopy(sc.read())
                    bad_snap['liabilities'] = [{'route': 'crossex', 'coin': 'USDT', 'exchange_type': 'BINANCE', 'liability': '50'}]
                    sc.publish(bad_snap, at=NOW)
                    over_gap = dict(hedge_intent, quantity='0.99')  # 超 gap 同时存在负债
                    try:
                        lim.check_order(over_gap)
                    except Exception as exc:
                        return type(exc).__name__, str(exc)
                elif case_name == 'margin_open_limit_vs_total_notional_limit':
                    low_margin = copy.deepcopy(sc.read())
                    low_margin['margins'] = [2.5, 10]  # < 3 -> margin_open_limit
                    low_margin['notionals'] = {'crossex|BINANCE_FUTURE_ETH_USDT|long': '590.00'}
                    sc.publish(low_margin, at=NOW)
                    store.set_meta('external_income', {
                        'verified': True, 'scope': 'program', 'funding_verified': True,
                        'funding_daily_verified': True, 'snapshot_version': sc.version,
                        'revision': 0, 'equity_revision': 0, 'funding_ownership_revision': 0,
                        'day': day(NOW), 'captured_at': NOW, 'program_daily': '0',
                        'program_total': '0', 'program_upnl': '0', 'program_funding': '0',
                        'program_funding_total': '0', 'external_fx': {},
                        'program_journal': journal_fingerprint(store),
                    })
                    over_total = {
                        'pair_id': 'p-tot', 'cid': 'tot-1', 'leg': 0, 'side': 'buy',
                        'instrument': inst_bn.dump(), 'position_side': 'long',
                        'reduce_only': False, 'role': 'ioc_open', 'time_in_force': 'IOC',
                        'created_at': NOW, 'quantity': '0.50', 'price': '100.00',  # $50 + $590 > $600
                    }
                    try:
                        lim.check_order(over_total)
                    except Exception as exc:
                        return type(exc).__name__, str(exc)
                elif case_name == 'external_contract_forbidden_vs_snapshot_stale':
                    ext_id = {
                        'route': 'crossex', 'exchange_type': 'BINANCE', 'business': 'FUTURE',
                        'symbol': 'BINANCE_FUTURE_SOL_USDT', 'quote': 'USDT', 'dex': '',
                    }
                    store.set_meta('external_contracts', {
                        digest(ext_id): {'identity': ext_id, 'forbidden': True, 'registered': True},
                    })
                    sc.invalidate()  # 快照同时失效
                    eng = object.__new__(Engine)
                    eng.store = store
                    eng.limits = lim
                    eng.external = ProgramOwnership(store, clock=lambda: NOW)
                    eng.account_cache = sc
                    eng._risk_journal = lambda *a, **kw: contextmanager(lambda: (yield))()
                    eng.require_external_income = lambda: None
                    sol_inst = _mk_inst('binance', 'SOL', 'USDT')
                    forb_intent = {
                        'pair_id': 'p-forb', 'cid': 'forb-1', 'leg': 0, 'side': 'buy',
                        'instrument': sol_inst.dump(), 'position_side': 'long',
                        'reduce_only': False, 'role': 'ioc_open', 'time_in_force': 'IOC',
                        'created_at': NOW, 'quantity': '0.10', 'price': '100.00',
                    }
                    try:
                        eng.check_order(forb_intent)
                    except Exception as exc:
                        return type(exc).__name__, str(exc)
                return None

        for case_name in (
            'equity_halt_vs_leg_limit',
            'reserved_hedge_gap_vs_account_liability',
            'margin_open_limit_vs_total_notional_limit',
            'external_contract_forbidden_vs_snapshot_stale',
        ):
            with self.subTest(case=case_name):
                r1 = _run_case(case_name, '1')
                r0 = _run_case(case_name, '0')
                self.assertIsNotNone(r1)
                self.assertEqual(r1, r0)


if __name__ == '__main__':
    unittest.main()

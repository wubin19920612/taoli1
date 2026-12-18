"""S3 (CROSSEX_FAST_EXPOSURE_ROWS) 开关 0/1 等价、对抗与 hook 回落单测。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_send_latency_trim import NOW, _sample_order, _sample_snapshot
from tools.crossex_exec._parse import (
    FrozenDict,
    fast_exposure_rows_enabled,
    fast_path_stats_snapshot,
    reset_fast_path_stats,
)
from tools.crossex_exec.limits import HardLimits, _journal_exposure_impl
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import dec


@contextmanager
def _s3_env(val):
    with patch.dict(os.environ, {'CROSSEX_FAST_EXPOSURE_ROWS': str(val)}):
        yield


def _snap_with_notionals(ver=1):
    s = _sample_snapshot(ver, positions={}, raw_positions={'crossex': [], 'bitget': []}, upnl_by_position={})
    s['notionals'] = {}
    s['margins'] = ['100', '100']
    s['external_fx'] = {}
    return s


class TestS3FastExposureRows(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()

    def tearDown(self):
        reset_fast_path_stats()

    def test_default_disabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_FAST_EXPOSURE_ROWS', None)
            self.assertFalse(fast_exposure_rows_enabled())

    def test_exposure_rows_and_limits_zero_page_scan_and_equivalent(self):
        results = {}
        for flag in ('0', '1'):
            reset_fast_path_stats()
            with self.subTest(s3=flag), _s3_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('o-1', state='TERMINAL', filled='2', pair_id='p0', sym='BINANCE_FUTURE_BTC_USDT'))
                store.save_order(_sample_order('o-2', state='SHADOW', filled='0', pair_id='p_sh', sym='BINANCE_FUTURE_BTC_USDT'))
                store.save_orders([
                    _sample_order('o-3', state='INTENT', filled='0', pair_id='p1', sym='BINANCE_FUTURE_BTC_USDT'),
                    _sample_order('o-4', state='INTENT', filled='0', pair_id='p1', ex='bitget', sym='BTCUSDT'),
                ], 'INTENT')
                snap = _snap_with_notionals()
                lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
                # 预热缓存（模拟运行态 HardLimits 已初始化后的稳态缓存）
                ro = store.iter_orders_readonly()
                self.assertTrue(all(isinstance(r, FrozenDict) for r in ro))
                rebuilds_before = store._orders_cache_rebuilds
                sqls = []
                store.db.set_trace_callback(sqls.append)
                try:
                    exp_normal = lim._exposure(snap, None)
                    # 多 cid price_overrides 触发 limits.py:979 覆写分支
                    exp_ov = lim._exposure(snap, None, price_overrides={'o-3': dec('120'), 'o-4': dec('130')})
                finally:
                    store.db.set_trace_callback(None)
                results[flag] = (exp_normal, exp_ov)
                self.assertEqual(store._orders_cache_rebuilds, rebuilds_before)
                if flag == '1':
                    self.assertFalse(any('ORDER BY rowid LIMIT' in s for s in sqls), sqls)
                    self.assertFalse(any('SELECT cid, value FROM orders' in s for s in sqls), sqls)
                    self.assertGreaterEqual(fast_path_stats_snapshot()['s3_exposure_rows']['hit'], 2)
                else:
                    self.assertTrue(any('ORDER BY rowid LIMIT' in s for s in sqls), sqls)
        self.assertEqual(results['0'], results['1'])

    def test_uncommitted_order_write_in_txn_falls_back(self):
        for flag in ('0', '1'):
            reset_fast_path_stats()
            with self.subTest(s3=flag), _s3_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('o-1', state='TERMINAL', filled='2', pair_id='p0'))
                _ = store.iter_orders_readonly()
                with store.transaction():
                    store.save_order(_sample_order('o-uncommitted', state='INTENT', filled='0', pair_id='p1'))
                    rows = list(store.exposure_rows(_journal_exposure_impl))
                    cids = [r[10] for r in rows if r is not None]
                    self.assertEqual(cids, ['o-1', 'o-uncommitted'])
                if flag == '1':
                    self.assertGreaterEqual(
                        fast_path_stats_snapshot()['s3_exposure_rows'].get('fallback.cache_unavailable', 0), 1
                    )

    def test_duplicate_json_key_and_subnormal_1e400_equivalent(self):
        for flag in ('0', '1'):
            with self.subTest(case='dup_non_excluded', s3=flag), _s3_env(flag), Store(':memory:') as store:
                order = _sample_order('dup-1', state='INTENT', filled='0', pair_id='p1')
                raw = json.dumps(order)
                # 注入重复 price 键
                dup_raw = raw[:-1] + ',"price":"999"}'
                store.db.execute("INSERT INTO main.orders(cid, value) VALUES (?, ?)", ('dup-1', dup_raw))
                _ = store.iter_orders_readonly()
                snap = _snap_with_notionals()
                lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
                with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
                    lim._exposure(snap, None)

            with self.subTest(case='dup_hidden_shadow', s3=flag), _s3_env(flag), Store(':memory:') as store:
                order = _sample_order('sh-dup', state='SHADOW', filled='0', pair_id='p2')
                raw = json.dumps(order)
                dup_raw = raw[:-1] + ',"state":"INTENT"}'
                store.db.execute("INSERT INTO main.orders(cid, value) VALUES (?, ?)", ('sh-dup', dup_raw))
                _ = store.iter_orders_readonly()
                snap = _snap_with_notionals()
                lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
                with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
                    lim._exposure(snap, None)

            with self.subTest(case='subnormal_1e400', s3=flag), _s3_env(flag), Store(':memory:') as store:
                order = _sample_order('tiny-1', state='TERMINAL', filled='0', pair_id='p3')
                raw = json.dumps(order).replace('"filled": "0"', '"filled": 1e-400')
                store.db.execute("INSERT INTO main.orders(cid, value) VALUES (?, ?)", ('tiny-1', raw))
                _ = store.iter_orders_readonly()
                rows = list(store.exposure_rows(_journal_exposure_impl))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][1], dec('1e-400'))

    def test_hooks_and_cross_conn_fall_back(self):
        # 实例级 hook _pages 必须回落调用被 hook 的 _pages
        with _s3_env('1'), Store(':memory:') as store:
            store.save_order(_sample_order('o-1', state='TERMINAL', filled='1', pair_id='p0'))
            _ = store.iter_orders_readonly()
            page_calls = []
            orig_pages = store._pages
            def spy_pages(*a, **kw):
                page_calls.append(1)
                return orig_pages(*a, **kw)
            store._pages = spy_pages
            reset_fast_path_stats()
            rows = list(store.exposure_rows(_journal_exposure_impl))
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(page_calls), 1)
            self.assertGreaterEqual(fast_path_stats_snapshot()['s3_exposure_rows'].get('fallback.hooked', 0), 1)

        # 跨连接写入推进 data_version 后必须看到新订单
        with _s3_env('1'), TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 's3_cross.db'
            with Store(db_path) as s1, Store(db_path) as s2:
                s1.save_order(_sample_order('o-1', state='TERMINAL', filled='1', pair_id='p0'))
                _ = s1.iter_orders_readonly()
                s2.save_order(_sample_order('o-2', state='INTENT', filled='0', pair_id='p1'))
                cids = [r[10] for r in s1.exposure_rows(_journal_exposure_impl) if r is not None]
                self.assertEqual(cids, ['o-1', 'o-2'])


if __name__ == '__main__':
    unittest.main()

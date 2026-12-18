"""S3B (CROSSEX_FAST_EXPOSURE_DELTA) 增量敞口折叠、不可逆 max、断链回落与 1/20 影子自降单测。"""
from contextlib import contextmanager
import json
import os
import unittest
from unittest.mock import patch

from test_send_latency_trim import NOW, _sample_order, _sample_pair, _sample_snapshot
from tools.crossex_exec import limits as limits_mod
from tools.crossex_exec._parse import (
    fast_exposure_delta_enabled,
    fast_path_stats_snapshot,
    reset_fast_path_stats,
)
from tools.crossex_exec.limits import HardLimits, _reset_s3b_process_state
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import dec


@contextmanager
def _s3b_env(s3b='1', s3='1'):
    with patch.dict(os.environ, {
        'CROSSEX_FAST_EXPOSURE_DELTA': str(s3b),
        'CROSSEX_FAST_EXPOSURE_ROWS': str(s3),
    }):
        yield


def _snap(ver=1):
    s = _sample_snapshot(ver, positions={}, raw_positions={'crossex': [], 'bitget': []}, upnl_by_position={})
    s['notionals'] = {}
    s['margins'] = ['100', '100']
    s['external_fx'] = {}
    return s


def _maker_pair(pid):
    p = _sample_pair(pid, state='OPENING')
    p['entry_mode'] = 'maker_taker'
    p['maker_phase'] = 'RESTING'
    p['instruments'] = [
        {'symbol': 'BINANCE_FUTURE_BTC_USDT', 'market': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'}, 'spec': {'quote': 'USDT', 'base': 'BTC'}},
        {'symbol': 'BTCUSDT', 'market': {'exchange': 'bitget', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'}, 'spec': {'quote': 'USDT', 'base': 'BTC'}},
    ]
    p['maker_reservation'] = {
        'reserved_leg_native_qty': ['5', '5'],
        'reserved_upper_price': ['110', '110'],
    }
    return p


class TestS3BFastExposureDelta(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()
        _reset_s3b_process_state()

    def tearDown(self):
        reset_fast_path_stats()
        _reset_s3b_process_state()

    def test_default_disabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_FAST_EXPOSURE_DELTA', None)
            self.assertFalse(fast_exposure_delta_enabled())

    def test_lifecycle_irreversible_max_and_reservations_0_1_equivalent(self):
        traces = {}
        for flag in ('0', '1'):
            reset_fast_path_stats()
            _reset_s3b_process_state()
            with self.subTest(s3b=flag), _s3b_env(flag, flag), Store(':memory:') as store:
                snap = _snap()
                lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
                seq = []

                def sample():
                    seq.append(lim._exposure(snap, None))

                # Step 1: 种子历史单 + 预热缓存
                store.save_order(_sample_order('o-base', state='TERMINAL', filled='2', pair_id='p0',
                                               sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '100', 'vwap': '100'}))
                _ = store.iter_orders_readonly()
                rebuilds_start = store._orders_cache_rebuilds
                sample()

                # Step 2: 新增高价 INTENT（price=500 -> 抬高同 pos_key max_upper）
                store.save_order(_sample_order('o-hi', state='INTENT', filled='0', pair_id='p1',
                                               sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '500', 'quantity': '1'}))
                sample()

                # Step 3: 同组新增 SHADOW（不破坏增量链）
                store.save_order(_sample_order('o-sh', state='SHADOW', filled='0', pair_id='psh',
                                               sym='BINANCE_FUTURE_BTC_USDT'))
                sample()

                # Step 4: 高价 INTENT 撤回为 UNSENT -> 不可逆 max 必须回落回 100！
                store.save_order(_sample_order('o-hi', state='UNSENT', filled='0', pair_id='p1',
                                               sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '500', 'quantity': '1'}))
                sample()

                # Step 5: 双腿批量 INTENT -> SENT -> TERMINAL + 部分平仓 reduce_only
                store.save_orders([
                    _sample_order('o-b0', state='INTENT', filled='0', pair_id='p2',
                                  sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '120', 'quantity': '3', 'leg': 0}),
                    _sample_order('o-b1', state='INTENT', filled='0', pair_id='p2', ex='bitget',
                                  sym='BTCUSDT', extra={'price': '125', 'quantity': '3', 'leg': 1}),
                ], 'INTENT')
                sample()
                store.save_orders([
                    _sample_order('o-b0', state='TERMINAL', filled='3', pair_id='p2',
                                  sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '120', 'vwap': '121', 'quantity': '3', 'leg': 0}),
                    _sample_order('o-b1', state='TERMINAL', filled='3', pair_id='p2', ex='bitget',
                                  sym='BTCUSDT', extra={'price': '125', 'vwap': '124', 'quantity': '3', 'leg': 1}),
                ], 'TERMINAL')
                sample()
                # reduce_only 平掉 1 枚
                store.save_order(_sample_order('o-close', state='TERMINAL', filled='1', pair_id='p2',
                                               sym='BINANCE_FUTURE_BTC_USDT',
                                               extra={'reduce_only': True, 'price': '130', 'quantity': '1'}))
                sample()

                # Step 6: 新增 maker reservation pair（orders 未变，仅 pairs 变 -> O(1) 合成 covered）
                store.pair(_maker_pair('p2'))
                sample()
                # 关联写事务：先写 pair 再在事务内调 _exposure（模拟 IOC engine.py:2058）
                with store.transaction():
                    store.pair(_maker_pair('p3'))
                    sample()

                self.assertEqual(store._orders_cache_rebuilds, rebuilds_start)
                if flag == '1':
                    stats = fast_path_stats_snapshot()['s3b_exposure_delta']
                    self.assertEqual(stats.get('rebuild', 0), 1)
                    self.assertGreaterEqual(stats.get('hit', 0), 8)
                traces[flag] = seq
        self.assertEqual(traces['0'], traces['1'])

    def test_delta_chain_overflow_rebuilds_then_resumes_hits(self):
        with _s3b_env('1', '1'), Store(':memory:') as store:
            snap = _snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p0',
                                           sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '100'}))
            _ = store.iter_orders_readonly()
            _ = lim._exposure(snap, None)
            # 连续提交 20 次超出 recent_deltas(maxlen=16)
            for i in range(20):
                store.save_order(_sample_order(f'burst-{i}', state='INTENT', filled='0', pair_id=f'pb-{i}',
                                               sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '10', 'quantity': '1'}))
            got_s3b = lim._exposure(snap, None)
            stats = fast_path_stats_snapshot()['s3b_exposure_delta']
            self.assertEqual(stats.get('rebuild', 0), 2)
            # 断链重建后下一笔恢复 O(delta) 命中
            store.save_order(_sample_order('after-burst', state='INTENT', filled='0', pair_id='pa',
                                           sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '15', 'quantity': '1'}))
            got_after = lim._exposure(snap, None)
            self.assertEqual(fast_path_stats_snapshot()['s3b_exposure_delta'].get('hit', 0), 1)
            with _s3b_env('0', '0'):
                lim_ref = HardLimits(store, lambda: snap, clock=lambda: NOW)
                self.assertEqual(got_after, lim_ref._exposure(snap, None))

    def test_duplicate_json_key_does_not_mutate_index(self):
        with _s3b_env('1', '1'), Store(':memory:') as store:
            snap = _snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            store.save_order(_sample_order('ok-1', state='TERMINAL', filled='2', pair_id='p0',
                                           sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '100'}))
            _ = store.iter_orders_readonly()
            exp_before = lim._exposure(snap, None)
            idx_before = lim._exposure_inc_index
            ver_before = idx_before.ver
            pos_before = dict(idx_before.positions)
            # 直接在缓存差分链中注入含 duplicate_json_key 的原始行，验证解码前置抛错且零半写污染
            bad_raw = json.dumps(_sample_order('bad-1', state='INTENT', filled='0', pair_id='p1',
                                               sym='BINANCE_FUTURE_BTC_USDT'))[:-1] + ',"price":"999"}'
            good_raw = json.dumps(_sample_order('good-2', state='INTENT', filled='0', pair_id='p1',
                                                sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '50'}))
            fake_ver = (ver_before[0] + 2, *ver_before[1:])
            orig_ods = limits_mod._ORIG_STORE_ORDERS_DELTA_SINCE
            def fake_ods(self_store, from_ver, from_gen=None):
                return (fake_ver, idx_before.cache_gen,
                        (('good-2', 2, good_raw, None), ('bad-1', 3, bad_raw, None)),
                        None, None)
            with patch.object(Store, 'orders_delta_since', fake_ods), \
                 patch.object(limits_mod, '_ORIG_STORE_ORDERS_DELTA_SINCE', fake_ods):
                lim._exposure_order_cache = None
                with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
                    lim._exposure(snap, None)
            # 索引零半写污染
            self.assertEqual(idx_before.ver, ver_before)
            self.assertEqual(idx_before.positions, pos_before)
            self.assertNotIn('good-2', idx_before.by_cid)
            self.assertEqual(lim._exposure(snap, None), exp_before)
            # 实例 hook orders_delta_since 必须被守卫拦下回落
            reset_fast_path_stats()
            store.orders_delta_since = lambda *a, **kw: orig_ods(store, *a, **kw)
            lim._exposure_order_cache = None
            self.assertEqual(lim._exposure(snap, None), exp_before)
            self.assertGreaterEqual(fast_path_stats_snapshot()['s3b_exposure_delta'].get('fallback.hooked', 0), 1)

    def test_shadow_1_of_20_mismatch_triggers_alert_and_disables_process_wide(self):
        with _s3b_env('1', '1'), Store(':memory:') as store:
            snap = _snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            store.save_order(_sample_order('o-1', state='TERMINAL', filled='2', pair_id='p0',
                                           sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '100'}))
            _ = store.iter_orders_readonly()
            ref_exp = lim._exposure(snap, None)  # call 1 (rebuild)
            # 将计数推进到第 19 次并刻意篡改内存索引制造差异
            lim._s3b_call_count = 19
            lim._exposure_inc_index.positions['crossex|BINANCE_FUTURE_BTC_USDT|long'] = (dec('999'), dec('999'))
            lim._exposure_order_cache = None
            got = lim._exposure(snap, None)  # 第 20 次触发影子校验 -> 检出差异并自降返回权威值！
            self.assertEqual(got, ref_exp)
            self.assertTrue(limits_mod._S3B_PROCESS_DISABLED)
            self.assertIsNone(lim._exposure_inc_index)
            self.assertEqual(
                fast_path_stats_snapshot()['s3b_exposure_delta'].get('fallback.shadow_mismatch_disabled', 0), 1
            )
            # 告警事件已延迟落库
            ev_kinds = [e['kind'] for e in store.events()]
            self.assertIn('EXPOSURE_DELTA_SHADOW_MISMATCH', ev_kinds)
            # 同一进程内新建 HardLimits 实例亦保持禁用
            lim2 = HardLimits(store, lambda: snap, clock=lambda: NOW)
            self.assertEqual(lim2._exposure(snap, None), ref_exp)
            self.assertGreaterEqual(
                fast_path_stats_snapshot()['s3b_exposure_delta'].get('fallback.process_disabled', 0), 1
            )

    def test_journal_exposure_hook_falls_back(self):
        with _s3b_env('1', '1'), Store(':memory:') as store:
            snap = _snap()
            lim = HardLimits(store, lambda: snap, clock=lambda: NOW)
            store.save_order(_sample_order('o-1', state='TERMINAL', filled='1', pair_id='p0',
                                           sym='BINANCE_FUTURE_BTC_USDT', extra={'price': '100'}))
            _ = store.iter_orders_readonly()
            calls = []
            orig = limits_mod._journal_exposure_impl
            def spy_dec(raw):
                calls.append(1)
                return orig(raw)
            with patch.object(limits_mod, '_journal_exposure', spy_dec):
                _ = lim._exposure(snap, None)
            self.assertEqual(len(calls), 1)
            self.assertGreaterEqual(fast_path_stats_snapshot()['s3b_exposure_delta'].get('fallback.hooked', 0), 1)


if __name__ == '__main__':
    unittest.main()

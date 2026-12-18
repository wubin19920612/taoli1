"""S4 (CROSSEX_FAST_JOURNAL_FP) 白名单 journal_fill_fp、乱序平仓对抗与 hook 回落单测。"""
from contextlib import contextmanager
import os
import unittest
from unittest.mock import patch

from test_send_latency_trim import NOW, _sample_order, _sample_pair
from tools.crossex_exec import ownership as ownership_mod
from tools.crossex_exec._parse import (
    fast_journal_fp_enabled,
    fast_path_stats_snapshot,
    reset_fast_path_stats,
)
from tools.crossex_exec.ownership import journal_positions
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import dec


@contextmanager
def _s4_env(val):
    with patch.dict(os.environ, {'CROSSEX_FAST_JOURNAL_FP': str(val)}):
        yield


class TestS4FastJournalFp(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()

    def tearDown(self):
        reset_fast_path_stats()

    def test_default_disabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_FAST_JOURNAL_FP', None)
            self.assertFalse(fast_journal_fp_enabled())

    def test_intent_and_unsent_zero_fill_hits_cache_without_recomputing(self):
        for flag in ('0', '1'):
            reset_fast_path_stats()
            with self.subTest(s4=flag), _s4_env(flag), Store(':memory:') as store:
                store.save_order(_sample_order('o-0', state='TERMINAL', filled='2', pair_id='p0',
                                               sym='BINANCE_FUTURE_BTC_USDT'))
                base_pos = journal_positions(store)
                self.assertEqual(base_pos, {'crossex|BINANCE_FUTURE_BTC_USDT|long': dec('2')})

                recompute_calls = []
                orig_from_rows = ownership_mod._journal_positions_from_rows
                def spy_from_rows(rows):
                    recompute_calls.append(1)
                    return orig_from_rows(rows)

                with patch.object(ownership_mod, '_journal_positions_from_rows', side_effect=spy_from_rows):
                    # 1) 批量双腿 INTENT 落盘（IOC precheck 路径）
                    store.save_orders([
                        _sample_order('o-i0', state='INTENT', filled='0', pair_id='p1', sym='BINANCE_FUTURE_BTC_USDT', extra={'leg': 0}),
                        _sample_order('o-i1', state='INTENT', filled='0', pair_id='p1', ex='bitget', sym='BTCUSDT', extra={'leg': 1}),
                    ], 'INTENT')
                    pos1 = journal_positions(store)
                    # 2) 单腿 Maker pair + INTENT 嵌套事务
                    with store.transaction():
                        store.pair(_sample_pair('p2'))
                        store.save_order(_sample_order('o-m0', state='INTENT', filled='0', pair_id='p2',
                                                       sym='BINANCE_FUTURE_BTC_USDT', extra={'leg': 0}), 'INTENT')
                    pos2 = journal_positions(store)
                    # 3) INTENT -> UNSENT
                    store.save_order(_sample_order('o-m0', state='UNSENT', filled='0', pair_id='p2',
                                                   sym='BINANCE_FUTURE_BTC_USDT', extra={'leg': 0}), 'UNSENT')
                    pos3 = journal_positions(store)

                self.assertEqual(pos1, base_pos)
                self.assertEqual(pos2, base_pos)
                self.assertEqual(pos3, base_pos)
                if flag == '1':
                    self.assertEqual(len(recompute_calls), 0)
                    self.assertGreaterEqual(fast_path_stats_snapshot()['s4_journal_fp']['hit'], 3)
                else:
                    self.assertEqual(len(recompute_calls), 3)

    def test_out_of_order_close_negative_position_intent_rejects_sent_allows(self):
        """对抗测试：乱序平仓负持仓在 INTENT 必须拒（negative_local_position），转 SENT 后必须立即放行（0）。"""
        for flag in ('0', '1'):
            with self.subTest(s4=flag), _s4_env(flag), Store(':memory:') as store:
                # 先缓存一个正常状态（非空种子）
                store.save_order(_sample_order('seed', state='TERMINAL', filled='1', pair_id='p-seed',
                                               sym='BINANCE_FUTURE_ETH_USDT'))
                self.assertEqual(journal_positions(store), {'crossex|BINANCE_FUTURE_ETH_USDT|long': dec('1')})
                # 写入一条已成交平仓单 + 一条未发开仓 INTENT（同 pair/leg）
                store.save_order(_sample_order('close-1', state='TERMINAL', filled='5', pair_id='p-ooo',
                                               sym='BINANCE_FUTURE_BTC_USDT',
                                               extra={'leg': 0, 'reduce_only': True, 'quantity': '5'}))
                store.save_order(_sample_order('open-1', state='INTENT', filled='0', pair_id='p-ooo',
                                               sym='BINANCE_FUTURE_BTC_USDT',
                                               extra={'leg': 0, 'reduce_only': False, 'quantity': '5'}))
                with self.assertRaisesRegex(ValueError, 'negative_local_position'):
                    journal_positions(store)
                # 开仓单转入 SENT -> 必须推进 journal_fill_fp -> unresolved=5 吸收 -5，放行！
                store.save_order(_sample_order('open-1', state='SENT', filled='0', pair_id='p-ooo',
                                               sym='BINANCE_FUTURE_BTC_USDT',
                                               extra={'leg': 0, 'reduce_only': False, 'quantity': '5'}))
                pos = journal_positions(store)
                self.assertEqual(pos, {'crossex|BINANCE_FUTURE_ETH_USDT|long': dec('1')})

    def test_sent_fill_evidence_idempotent_replay_and_tainted_all_advance_fp(self):
        with _s4_env('1'), Store(':memory:') as store:
            store.save_order(_sample_order('o-0', state='TERMINAL', filled='1', pair_id='p0',
                                           sym='BINANCE_FUTURE_BTC_USDT'))
            fp0 = store.journal_fill_fp()
            # 1) SENT 推进
            store.save_order(_sample_order('o-s', state='SENT', filled='0', pair_id='p1',
                                           sym='BINANCE_FUTURE_BTC_USDT'))
            fp1 = store.journal_fill_fp()
            self.assertGreater(fp1[0], fp0[0])
            # 2) INTENT 带成交证据（vwap/fills_detail/fee）推进
            store.save_order(_sample_order('o-ev', state='INTENT', filled='0', pair_id='p2',
                                           sym='BINANCE_FUTURE_BTC_USDT', extra={'vwap': '100'}))
            fp2 = store.journal_fill_fp()
            self.assertGreater(fp2[0], fp1[0])
            # 3) INTENT 零成交无证据不推进
            intent_row = _sample_order('o-clean', state='INTENT', filled='0', pair_id='p3',
                                       sym='BINANCE_FUTURE_BTC_USDT')
            store.save_order(intent_row)
            fp3 = store.journal_fill_fp()
            self.assertEqual(fp3[0], fp2[0])
            # 4) 幂等重放（prev_raw == encoded）必须 fail-closed 推进
            store.save_order(intent_row)
            fp4 = store.journal_fill_fp()
            self.assertGreater(fp4[0], fp3[0])

    def test_hooks_fall_back_safely(self):
        with _s4_env('1'), Store(':memory:') as store:
            store.save_order(_sample_order('o-0', state='TERMINAL', filled='1', pair_id='p0',
                                           sym='BINANCE_FUTURE_BTC_USDT'))
            orig = store.journal_fill_fp
            store.journal_fill_fp = lambda: orig()
            reset_fast_path_stats()
            pos = journal_positions(store)
            self.assertEqual(pos, {'crossex|BINANCE_FUTURE_BTC_USDT|long': dec('1')})
            self.assertGreaterEqual(fast_path_stats_snapshot()['s4_journal_fp'].get('fallback.hooked', 0), 1)


if __name__ == '__main__':
    unittest.main()

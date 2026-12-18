"""S9B (CROSSEX_PREWARM_BINANCE_GAP_S, D5) 夹逼、默认关闭与三端 429/418 联锁 30 分钟退回单测。"""
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.crossex_exec._parse import prewarm_binance_gap_seconds
from tools.crossex_exec.prewarm import (
    Prewarmer,
    PublicBudget,
    _BINANCE_RL_FALLBACK_DURATION_S,
    reset_binance_rate_limit_fallback,
)


class TestS9BBinancePrewarmGap(unittest.TestCase):
    def setUp(self):
        reset_binance_rate_limit_fallback()

    def tearDown(self):
        reset_binance_rate_limit_fallback()

    def test_default_disabled_and_clamping(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_PREWARM_BINANCE_GAP_S', None)
            self.assertIsNone(prewarm_binance_gap_seconds())
        for raw, expected in (
            ('0', None),
            ('', None),
            ('-0.5', None),
            ('nan', None),
            ('inf', None),
            ('abc', None),
            ('0.1', 0.5),
            ('0.5', 0.5),
            ('1.2', 1.2),
            ('5.0', 2.0),
        ):
            with patch.dict(os.environ, {'CROSSEX_PREWARM_BINANCE_GAP_S': raw}):
                self.assertEqual(prewarm_binance_gap_seconds(), expected, f'raw={raw}')

    def test_binance_gap_applied_and_other_venues_unchanged(self):
        with patch.dict(os.environ, {'CROSSEX_PREWARM_BINANCE_GAP_S': '0.5'}):
            b = PublicBudget(global_gap=0.2)
            self.assertTrue(b.try_start('binance', 100.0))
            b.finish('binance', 100.1)
            self.assertAlmostEqual(b.venue_due['binance'], 100.6)
            # 其他交易所仍为 4/3s
            self.assertTrue(b.try_start('bitget', 101.0))
            b.finish('bitget', 101.1)
            self.assertAlmostEqual(b.venue_due['bitget'], 101.1 + 4 / 3)

        # 关闭时 binance 也恢复 4/3s
        with patch.dict(os.environ, {'CROSSEX_PREWARM_BINANCE_GAP_S': '0'}):
            b0 = PublicBudget(global_gap=0.2)
            self.assertTrue(b0.try_start('binance', 100.0))
            b0.finish('binance', 100.1)
            self.assertAlmostEqual(b0.venue_due['binance'], 100.1 + 4 / 3)

    def test_429_from_all_three_sources_reverts_to_4_3s_for_30_minutes(self):
        """LiteTransport / Rust sidecar / Prewarmer 三端任一观测 binance 429/418 均立即退回 4/3s 30 分钟，30 分钟后恢复。"""
        with patch.dict(os.environ, {'CROSSEX_PREWARM_BINANCE_GAP_S': '0.5'}):
            # 1) Rust sidecar (_on_md_venue_rate_limit) 与 LiteTransport (_on_py_venue_rate_limit)
            for source_name in ('rust_md', 'lite_transport'):
                reset_binance_rate_limit_fallback()
                budget = PublicBudget(global_gap=0.2)
                coord = object.__new__(Phase3Coordinator)
                coord.warmer = SimpleNamespace(budget=budget)
                coord.engine = SimpleNamespace(prewarmer=coord.warmer)
                coord.fast_io = None
                coord._md_link = None

                t0 = time.monotonic()
                if source_name == 'rust_md':
                    coord._on_md_venue_rate_limit({'venue': 'binance', 'retry_after_s': 10.0})
                else:
                    coord._on_py_venue_rate_limit('binance', 10.0, 429)

                self.assertGreaterEqual(budget.venue_due.get('binance', 0), t0 + 9.5)
                # 新建的同进程 PublicBudget 也必须受进程级 30 分钟退避约束
                b_new = PublicBudget(global_gap=0.2)
                b_new.finish('binance', t0 + 20.0)
                self.assertAlmostEqual(b_new.venue_due['binance'], t0 + 20.0 + 4 / 3, places=4)
                # 超过 30 分钟后恢复 0.5s
                t_after = t0 + _BINANCE_RL_FALLBACK_DURATION_S + 5.0
                b_new.finish('binance', t_after)
                self.assertAlmostEqual(b_new.venue_due['binance'], t_after + 0.5, places=4)

            # 2) Prewarmer 自身 _public_loop 遇到 HTTP 418 / 429
            reset_binance_rate_limit_fallback()
            inst = SimpleNamespace(market=SimpleNamespace(exchange='binance', raw_symbol='BTCUSDT', key='binance:BTCUSDT'), symbol='BTCUSDT')
            market = SimpleNamespace(clock=time.time)
            accounts = SimpleNamespace()
            budget_pw = PublicBudget(global_gap=0.15)
            warmer = Prewarmer(market, accounts, [inst], budget=budget_pw)
            hit_ev = threading.Event()
            def _fail_418(job):
                hit_ev.set()
                raise HTTPError('https://fapi.binance.com', 418, 'IP banned', {}, None)
            warmer._fetch = _fail_418
            th = threading.Thread(target=warmer._public_loop, daemon=True)
            th.start()
            try:
                self.assertTrue(hit_ev.wait(timeout=2.0))
                time.sleep(0.05)
            finally:
                warmer.stop_event.set()
                th.join(timeout=2.0)

            now_chk = time.monotonic()
            b_check = PublicBudget(global_gap=0.2)
            b_check.finish('binance', now_chk + 1.0)
            self.assertAlmostEqual(b_check.venue_due['binance'], now_chk + 1.0 + 4 / 3, places=4)

    def test_all_flags_off_preserves_baseline_no_prewarm_429_drift(self):
        """红队红线①：当 S9B='0' 且 S8='0' 时，429 回调绝不触碰 Prewarmer budget，保持 2d7d2f5 零漂移。"""
        with patch.dict(os.environ, {
            'CROSSEX_PREWARM_BINANCE_GAP_S': '0',
            'CROSSEX_PREWARM_PER_VENUE_CONCURRENCY': '0',
        }):
            budget = PublicBudget(global_gap=0.2)
            coord = object.__new__(Phase3Coordinator)
            coord.warmer = SimpleNamespace(budget=budget)
            coord.engine = SimpleNamespace(prewarmer=coord.warmer)
            coord.fast_io = None
            coord._md_link = None
            coord._on_md_venue_rate_limit({'venue': 'binance', 'retry_after_s': 30.0})
            coord._on_py_venue_rate_limit('binance', 30.0, 429)
            self.assertNotIn('binance', budget.venue_due)


if __name__ == '__main__':
    unittest.main()

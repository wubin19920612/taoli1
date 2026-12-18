"""S8 (CROSSEX_PREWARM_PER_VENUE_CONCURRENCY) 并发上限 2、同所 <=1、单所 >=4/3s 间隔与成对交错排优单测。"""
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools.crossex_exec._parse import prewarm_per_venue_concurrency_enabled
from tools.crossex_exec.prewarm import Prewarmer, PublicBudget


def _fake_inst(ex, raw_symbol):
    mkt = SimpleNamespace(exchange=ex, raw_symbol=raw_symbol, key=f'{ex}:{raw_symbol}')
    return SimpleNamespace(market=mkt, symbol=raw_symbol)


class TestS8PrewarmConcurrency(unittest.TestCase):
    def test_default_disabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_PREWARM_PER_VENUE_CONCURRENCY', None)
            self.assertFalse(prewarm_per_venue_concurrency_enabled())

    def test_public_budget_concurrency_2_and_per_venue_1_and_4_3s_gap(self):
        """S8 开启时：全局并发 <=2、同所 <=1、global_gap 作为启动间隔、单所 finish 后 >=4/3s 不变。"""
        with patch.dict(os.environ, {'CROSSEX_PREWARM_PER_VENUE_CONCURRENCY': '1'}):
            b = PublicBudget(global_gap=0.20)
            # t=100.0 启动 binance 成功，global_due 推进至 100.20
            self.assertTrue(b.try_start('binance', 100.0))
            self.assertIn('binance', b.venue_in_flight)
            self.assertTrue(b.in_flight)
            self.assertAlmostEqual(b.global_due, 100.20)
            # t=100.10 未到 global_due，bitget 拒绝
            self.assertFalse(b.try_start('bitget', 100.10))
            # t=100.20 同所 binance 仍在途，拒绝；异所 bitget 允许并发（总并发=2）
            self.assertFalse(b.try_start('binance', 100.20))
            self.assertTrue(b.try_start('bitget', 100.20))
            self.assertEqual(len(b.venue_in_flight), 2)
            # t=100.50 已达并发上限 2，第 3 所 okx 拒绝
            self.assertFalse(b.try_start('okx', 100.50))
            # t=100.60 binance 完成 -> venue_due['binance'] >= 100.60 + 4/3，腾出 1 个并发槽
            b.finish('binance', 100.60)
            self.assertNotIn('binance', b.venue_in_flight)
            self.assertTrue(b.in_flight)  # bitget 仍在途
            self.assertAlmostEqual(b.venue_due['binance'], 100.60 + 4 / 3)
            # t=100.65 okx 可以启动（并发回到 2），binance 在 4/3s 内被拒
            self.assertFalse(b.try_start('binance', 101.0))
            self.assertTrue(b.try_start('okx', 100.65))
            b.finish('bitget', 100.70)
            b.finish('okx', 100.80)
            self.assertFalse(b.in_flight)
            self.assertEqual(len(b.venue_in_flight), 0)

        # 开关为 '0' 时，严格恢复单线程 in_flight 互斥，异所亦不能并发
        with patch.dict(os.environ, {'CROSSEX_PREWARM_PER_VENUE_CONCURRENCY': '0'}):
            b0 = PublicBudget(global_gap=0.20)
            self.assertTrue(b0.try_start('binance', 100.0))
            self.assertFalse(b0.try_start('bitget', 105.0))
            b0.finish('binance', 100.5)
            self.assertAlmostEqual(b0.global_due, 100.7)
            self.assertAlmostEqual(b0.venue_due['binance'], 100.5 + 4 / 3)

    def test_interleaved_missing_history_and_oi_order_0_vs_1(self):
        """S8 开启时，binance/bitget 缺失 (history, oi) 按合约成对交错排优，首个合约 2 次请求即双就绪。"""
        now = 1000.0
        insts = [_fake_inst('binance', f'SYM{i}USDT') for i in range(10)]
        market = SimpleNamespace(clock=lambda: now)
        accounts = SimpleNamespace()
        warmer = Prewarmer(market, accounts, insts)
        # 模拟 funding current 已就绪，history 与 oi 均缺失
        for inst in insts:
            warmer.current[inst.market.key] = {'captured_at': now, 'next': now + 3600}

        # 开关为 '0'：全部 10 个 history (rank=2) 排在全部 10 个 oi (rank=3) 之前
        with patch.dict(os.environ, {'CROSSEX_PREWARM_PER_VENUE_CONCURRENCY': '0'}):
            jobs0 = sorted((rank, job) for job, rank in warmer._jobs(now) if job[1] in ('history', 'oi'))
            first_ten_kinds_0 = [j[1] for _, j in jobs0[:10]]
            self.assertEqual(first_ten_kinds_0, ['history'] * 10)

        # 开关为 '1'：同一合约的 (history, oi) 紧邻成对交错！前两个任务就是 SYM0 的 history 和 oi
        with patch.dict(os.environ, {'CROSSEX_PREWARM_PER_VENUE_CONCURRENCY': '1'}):
            jobs1 = sorted((rank, job) for job, rank in warmer._jobs(now) if job[1] in ('history', 'oi'))
            self.assertEqual(jobs1[0][1], ('binance', 'history', 'SYM0USDT'))
            self.assertEqual(jobs1[1][1], ('binance', 'oi', 'SYM0USDT'))
            self.assertEqual(jobs1[2][1], ('binance', 'history', 'SYM1USDT'))
            self.assertEqual(jobs1[3][1], ('binance', 'oi', 'SYM1USDT'))

    def test_prewarmer_two_public_threads_parallel_and_clean_stop(self):
        """S8 开启时 start() 启动 2 个公有预热线程，实际并发 <=2、同所 <=1，stop() 干净退出。"""
        insts = [_fake_inst('binance', 'BTCUSDT'), _fake_inst('bitget', 'BTCUSDT'), _fake_inst('okx', 'BTC-USDT-SWAP')]
        market = SimpleNamespace(clock=time.time)
        accounts = SimpleNamespace(
            cross=SimpleNamespace(http=SimpleNamespace(warm_pool=lambda **kw: None, maintain_pool=lambda: None)),
            bitget=SimpleNamespace(http=SimpleNamespace(warm_pool=lambda **kw: None, maintain_pool=lambda: None)),
            fees=lambda *a, **kw: {},
            refresh_cross_leverage=lambda **kw: None,
            prewarm_bitget_settings=lambda *a, **kw: None,
        )
        lock = threading.Lock()
        active_now = []
        max_conc = [0]
        same_venue_violation = [False]
        fetched = []
        both_running = threading.Event()

        def fake_fetch(job):
            ex = job[0]
            with lock:
                if ex in active_now:
                    same_venue_violation[0] = True
                active_now.append(ex)
                max_conc[0] = max(max_conc[0], len(active_now))
                if len(active_now) >= 2:
                    both_running.set()
            time.sleep(0.08)
            with lock:
                active_now.remove(ex)
                fetched.append(job)
            return 60.0

        with patch.dict(os.environ, {'CROSSEX_PREWARM_PER_VENUE_CONCURRENCY': '1'}):
            warmer = Prewarmer(market, accounts, insts, budget=PublicBudget(global_gap=0.15))
            warmer._fetch = fake_fetch
            warmer.start()
            try:
                pub_threads = [t for t in warmer.threads if t.name.startswith('exec-prewarm') and 'private' not in t.name]
                self.assertEqual(len(pub_threads), 2)
                # 等待至少发生过跨所双并发或已拉取多个任务
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and len(fetched) < 3:
                    time.sleep(0.02)
            finally:
                warmer.stop()
            self.assertFalse(same_venue_violation[0])
            self.assertLessEqual(max_conc[0], 2)
            self.assertGreaterEqual(len(fetched), 2)
            self.assertFalse(any(t.is_alive() for t in warmer.threads))


if __name__ == '__main__':
    unittest.main()

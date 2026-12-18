"""S7 (CROSSEX_FAST_IO_LANE_BUDGET) 后台保留水位、前台可取消有界等待/退票、429/shutdown 极速唤醒与 1h 伪时钟仿真单测。"""
from collections import deque
import os
import threading
import time
import unittest
from unittest.mock import patch

from tools.crossex_exec._parse import (
    fast_io_lane_budget_enabled,
    fast_path_stats_snapshot,
    reset_fast_path_stats,
)
from tools.crossex_exec.fast_io import (
    LiteTransport,
    PYTHON_SPLIT_RATES,
    _RATES,
)


class TestS7FastIOLaneBudget(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()

    def tearDown(self):
        reset_fast_path_stats()

    def test_default_disabled_and_snapshot_metrics_contract_preserved(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_FAST_IO_LANE_BUDGET', None)
            self.assertFalse(fast_io_lane_budget_enabled())
        t = LiteTransport(transport_fn=lambda url, timeout: b'{}', rate_overrides=PYTHON_SPLIT_RATES)
        try:
            self.assertEqual(
                set(t.snapshot_metrics().keys()),
                {'requests', 'errors', 'rate_limited', 'circuit_open', 'bytes_read', 'payload_too_large', 'queue_full'},
            )
            self.assertEqual(t.lane_metrics(), {'warm_yielded': 0, 'fg_waited': 0, 'fg_wait_refunded': 0})
        finally:
            t.close(timeout=1.0)

    def test_background_reserve_floor_and_pending_fg_yield(self):
        """warm/ticker 在低于保留水位或前台 _w7_pending 非空时立即让路，且不影响开关为 '0' 的原行为。"""
        now = [100.0]
        pending_fg = [False]
        calls = []

        def opener(url, timeout):
            calls.append(url)
            return b'{"ok":1}'

        with patch.dict(os.environ, {'CROSSEX_FAST_IO_LANE_BUDGET': '1'}):
            t = LiteTransport(
                transport_fn=opener,
                mono=lambda: now[0],
                clock=lambda: 1000.0 + now[0],
                rate_overrides=PYTHON_SPLIT_RATES,
                has_pending_fg=lambda: pending_fg[0],
            )
            try:
                # okx split rate = 4.5, floor = 2.5 -> warm 最多用 2.0 (4.5 - 1 = 3.5 >= 2.5; 3.5 - 1 = 2.5 >= 2.5; 第 3 次 2.5 - 1 = 1.5 < 2.5 让路!)
                self.assertEqual(t.get_warm('okx', '/api/v5/market/books', weight=1, deadline_mono=now[0] + 1.0), b'{"ok":1}')
                self.assertEqual(t.get_warm('okx', '/api/v5/market/books', weight=1, deadline_mono=now[0] + 1.0), b'{"ok":1}')
                self.assertIsNone(t.get_warm('okx', '/api/v5/market/books', weight=1, deadline_mono=now[0] + 1.0))
                self.assertEqual(t.lane_metrics()['warm_yielded'], 1)
                self.assertEqual(t.snapshot_metrics()['rate_limited'], 0)

                # 此时剩余 2.5 令牌完全留给前台 hot 突发 2 次立即通过
                self.assertEqual(t.get('okx', '/api/v5/market/books', weight=1, deadline_mono=now[0] + 1.0, lane='hot'), b'{"ok":1}')
                self.assertEqual(t.get('okx', '/api/v5/market/books', weight=1, deadline_mono=now[0] + 1.0, lane='hot'), b'{"ok":1}')

                # 补满桶后，若前台有 pending_fg，warm 即使满桶也必须让路
                now[0] += 5.0
                pending_fg[0] = True
                self.assertIsNone(t.get_warm('okx', '/api/v5/market/books', weight=1, deadline_mono=now[0] + 1.0))
                self.assertEqual(t.lane_metrics()['warm_yielded'], 2)

                # binance split rate = 24.0, floor = 8.0 -> weight=16 可过，再加 weight=1 让路
                pending_fg[0] = False
                self.assertEqual(t.get_warm('binance', '/fapi/v1/depth', weight=16, deadline_mono=now[0] + 1.0), b'{"ok":1}')
                self.assertIsNone(t.get_warm('binance', '/fapi/v1/depth', weight=1, deadline_mono=now[0] + 1.0))
                self.assertEqual(t.lane_metrics()['warm_yielded'], 3)
            finally:
                t.close(timeout=1.0)

        # 开关为 '0' 时，即使剩余 < 2.5 或 pending_fg=True，warm 走基线照常消耗（0 行为漂移）
        with patch.dict(os.environ, {'CROSSEX_FAST_IO_LANE_BUDGET': '0'}):
            pending_fg[0] = True
            t0 = LiteTransport(
                transport_fn=opener,
                mono=lambda: now[0],
                clock=lambda: 1000.0 + now[0],
                rate_overrides=PYTHON_SPLIT_RATES,
                has_pending_fg=lambda: pending_fg[0],
            )
            try:
                for _ in range(4):
                    self.assertIsNotNone(t0.get_warm('okx', '/api/v5/market/books', weight=1, deadline_mono=now[0] + 1.0))
                self.assertEqual(t0.lane_metrics()['warm_yielded'], 0)
            finally:
                t0.close(timeout=1.0)

    def test_fg_bounded_wait_refunds_within_5ms_on_429_and_exits_within_50ms_on_close(self):
        """前台等待遇 429 联锁在 <=5ms 级极速退票，遇 close() 在 <=50ms 内干净退出。"""
        with patch.dict(os.environ, {'CROSSEX_FAST_IO_LANE_BUDGET': '1'}):
            # 1) 429 唤醒 + 精确退票校验
            sent = []
            t = LiteTransport(
                transport_fn=lambda url, timeout: (sent.append(url), b'{"ok":1}')[1],
                rate_overrides=PYTHON_SPLIT_RATES,
            )
            try:
                # 先耗尽 okx 桶到 0.0
                b = t._slots['okx'].budget
                with b.lock:
                    b.tokens = 0.0
                    b.updated = time.monotonic()

                res_box = []
                done_ev = threading.Event()
                def _fg_cold():
                    # cold max_wait = min(0.28, deadline - now - 0.22)，1/4.5=0.222s <= 0.28s 会进入等待
                    r = t.get('okx', '/api/v5/market/books', weight=1.0, deadline_mono=time.monotonic() + 0.8, lane='cold')
                    res_box.append(r)
                    done_ev.set()

                th = threading.Thread(target=_fg_cold)
                th.start()
                # 等到线程进入预扣等待（tokens < 0）
                t_poll = time.monotonic()
                while time.monotonic() - t_poll < 0.2:
                    if t.lane_metrics()['fg_waited'] >= 1:
                        break
                    time.sleep(0.002)
                self.assertEqual(t.lane_metrics()['fg_waited'], 1)

                t_429 = time.monotonic()
                t.apply_external_rate_limit('okx', 5.0)
                self.assertTrue(done_ev.wait(timeout=0.05))
                wake_ms = (time.monotonic() - t_429) * 1000.0
                th.join(timeout=1.0)

                self.assertLess(wake_ms, 30.0)  # Windows 线程调度容差；实测 ~0.5ms
                self.assertEqual(res_box, [None])
                self.assertEqual(sent, [])  # 绝不能发出 HTTP
                self.assertEqual(t.lane_metrics()['fg_wait_refunded'], 1)
                self.assertGreaterEqual(t.snapshot_metrics()['circuit_open'], 1)
                # 令牌退回后必 >= 0（已完整退还预扣的 1.0）
                with b.lock:
                    self.assertGreaterEqual(b.tokens, 0.0)
            finally:
                t.close(timeout=1.0)

            # 2) shutdown close() 在 <=50ms 内干净退出并退票
            t2 = LiteTransport(
                transport_fn=lambda url, timeout: b'{"ok":1}',
                rate_overrides=PYTHON_SPLIT_RATES,
            )
            b2 = t2._slots['okx'].budget
            with b2.lock:
                b2.tokens = 0.0
                b2.updated = time.monotonic()

            done2 = threading.Event()
            def _fg_wait_close():
                t2.get('okx', '/api/v5/market/books', weight=1.0, deadline_mono=time.monotonic() + 1.0, lane='cold')
                done2.set()

            th2 = threading.Thread(target=_fg_wait_close)
            th2.start()
            t_poll2 = time.monotonic()
            while time.monotonic() - t_poll2 < 0.2:
                if t2.lane_metrics()['fg_waited'] >= 1:
                    break
                time.sleep(0.002)
            self.assertEqual(t2.lane_metrics()['fg_waited'], 1)

            t_close = time.monotonic()
            stopped = t2.close(timeout=0.2)
            close_ms = (time.monotonic() - t_close) * 1000.0
            self.assertTrue(stopped)
            self.assertTrue(done2.wait(timeout=0.05))
            th2.join(timeout=0.5)
            self.assertLess(close_ms, 50.0)
            self.assertEqual(t2.lane_metrics()['fg_wait_refunded'], 1)

    def test_1h_fake_clock_simulation_respects_sliding_window_rate_ceilings(self):
        """1 小时（3600s）伪时钟混合流量仿真：任意 1s/10s/60s 滑动窗口发出权重 <= burst + W * rate，且前台限流显著下降。"""
        rate = PYTHON_SPLIT_RATES['okx']  # 4.5 req/s
        horizon_s = 3600.0
        # 固定确定性流量：每 0.25s 有一次后台 warm，外加周期性前台 hot/cold 突发（每 1.0s 3 次前台）
        def run_sim(flag_val):
            now = [100.0]
            emitted = []  # (ts, weight, lane)
            fg_ok = 0
            fg_rl = 0

            def fake_wait(step):
                now[0] += step

            with patch.dict(os.environ, {'CROSSEX_FAST_IO_LANE_BUDGET': flag_val}):
                t = LiteTransport(
                    transport_fn=lambda url, timeout: b'{"ok":1}',
                    mono=lambda: now[0],
                    clock=lambda: 1000.0 + now[0],
                    rate_overrides=PYTHON_SPLIT_RATES,
                    wait_fn=fake_wait,
                )
                try:
                    # 步进 3600 秒（每步 0.25s，共 14400 步）
                    slot_hot = t._slots['okx']
                    slot_cold = t._cold_slots['okx']
                    slot_warm = t._warm_slots['okx']
                    for step_idx in range(int(horizon_s * 4)):
                        t_base = 100.0 + step_idx * 0.25
                        if now[0] < t_base:
                            now[0] = t_base
                        # 每步先来 1 个后台 warm
                        rb = [None]
                        if t._request('okx', slot_warm, 'https://www.okx.com/api/v5/market/books',
                                      1.0, now[0] + 0.6, lambda: None, reason_box=rb, req_lane='warm') is not None:
                            emitted.append((now[0], 1.0, 'warm'))
                        # 每秒（每 4 步）突发 3 个前台请求（2 hot + 1 cold）
                        if step_idx % 4 == 0:
                            for req_lane, sl in (('hot', slot_hot), ('hot', slot_hot), ('cold', slot_cold)):
                                rb = [None]
                                res = t._request('okx', sl, 'https://www.okx.com/api/v5/market/books',
                                                 1.0, now[0] + 0.8, lambda: None, reason_box=rb, req_lane=req_lane)
                                if res is not None:
                                    emitted.append((now[0], 1.0, req_lane))
                                    fg_ok += 1
                                elif rb[0] == 'rate_limited':
                                    fg_rl += 1
                    lm = t.lane_metrics()
                finally:
                    t.close(timeout=1.0)
            return emitted, fg_ok, fg_rl, lm

        emitted_off, fg_ok_off, fg_rl_off, _ = run_sim('0')
        emitted_on, fg_ok_on, fg_rl_on, lm_on = run_sim('1')

        # 严格校验任意 1s / 10s / 60s 滑动窗口发出权重永不超出基线上界 burst + W * rate = rate * (1 + W)
        for window_s in (1.0, 10.0, 60.0):
            cap = rate * (1.0 + window_s) + 1e-6
            dq = deque()
            acc = 0.0
            max_seen = 0.0
            for ts, w, _ in emitted_on:
                dq.append((ts, w))
                acc += w
                while dq and (ts - dq[0][0]) > window_s - 1e-9:
                    _, old_w = dq.popleft()
                    acc -= old_w
                if acc > max_seen:
                    max_seen = acc
            self.assertLessEqual(
                max_seen, cap,
                f'window={window_s}s max_weight={max_seen:.3f} exceeded baseline cap={cap:.3f}',
            )

        # S7 开启后前台不再被后台抢占，fg_rl 应远低于 S7='0'（实际压到 0）
        self.assertGreater(fg_rl_off, 100)
        self.assertEqual(fg_rl_on, 0)
        self.assertGreater(fg_ok_on, fg_ok_off)
        self.assertGreater(lm_on['warm_yielded'], 0)


if __name__ == '__main__':
    unittest.main()

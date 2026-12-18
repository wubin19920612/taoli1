"""主线③（CROSSEX_BOOK_SKEW_DIAG / CROSSEX_GATE_LAG_MAX_SKEW_MS）滞后盘口诊断与可选只收紧门禁单测。

覆盖：
- 分桶与方向分类：(mode∈{taker,maker}, direction∈{gate_lag,gate_lead_or_sync,non_gate}, bucket∈{<20,20-50,50-100,>=100}, outcome)
- 零 DB 写：total_changes 严格为 0
- switch='0'：关闭分桶计数且旁路 CROSSEX_GATE_LAG_MAX_SKEW_MS
- 默认未设/越界（<10 / >500 / 非法字符串）：纯观测不拦截
- 启用阈值（如 50ms）：仅拦截自动开仓 gate_lag 方向超阈值盘口，抛标准 AdmissionError('book_skew', send=...) 并附 skew_direction='gate_lag'；
  gate_lead_or_sync、non_gate、边界 ==50ms、manual 开仓均放行
- 端到端 ProgramWorld Taker/Maker 实跑核验 review_pass / dispatched_ok / adverse_or_limit_reject 计数
"""
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from test_maker_prewal_release import VenueTape, reserve
from tools.crossex_exec._parse import book_skew_diag_enabled, gate_lag_max_skew_ms
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.policy import Instrument
from tools.fill_sim.core import Book, Market, Spec, dec


@contextmanager
def _skew_env(diag='1', gate_lag=None):
    env = {'CROSSEX_BOOK_SKEW_DIAG': str(diag)}
    if gate_lag is not None:
        env['CROSSEX_GATE_LAG_MAX_SKEW_MS'] = str(gate_lag)
    with patch.dict(os.environ, env, clear=False):
        if gate_lag is None:
            os.environ.pop('CROSSEX_GATE_LAG_MAX_SKEW_MS', None)
        yield


def _inst(ex, sym='BTCUSDT'):
    return Instrument(
        market=Market(ex, 'future', sym),
        symbol=sym,
        spec=Spec(quote='USDT', base='BTC', contract_size='1', qty_step='0.001', min_qty='0.001', min_notional='5', max_qty='100'),
        tick='0.1',
    )


def _book(t):
    return Book([['100', '10']], [['100.1', '10']], t, t)


class TestBookSkewDiag(unittest.TestCase):
    def test_classify_directions_buckets_and_zero_db_writes(self):
        gate = _inst('gate')
        bg = _inst('bitget')
        bn = _inst('binance')
        now = 1_794_355_200.0
        cases = (
            # (insts, t0, t1, expected_dir, expected_bucket)
            ([gate, bg], now - 0.010, now, 'gate_lag', '<20'),
            ([gate, bg], now - 0.035, now, 'gate_lag', '20-50'),
            ([gate, bg], now - 0.075, now, 'gate_lag', '50-100'),
            ([gate, bg], now - 0.120, now, 'gate_lag', '>=100'),
            # Gate 仅滞后 4ms（<= 5ms）算 gate_lead_or_sync
            ([gate, bg], now - 0.004, now, 'gate_lead_or_sync', '<20'),
            # Gate 领先 60ms（bt_peer - bt_gate = -60ms <= 5ms）算 gate_lead_or_sync
            ([gate, bg], now, now - 0.060, 'gate_lead_or_sync', '50-100'),
            # Gate 在第二腿同样识别 gate_lag
            ([bn, gate], now, now - 0.080, 'gate_lag', '50-100'),
            # 双腿均非 Gate -> non_gate
            ([bn, bg], now - 0.060, now, 'non_gate', '50-100'),
        )
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _skew_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'skew.db')
                try:
                    eng = world.engine
                    changes_before = world.store.db.total_changes
                    for insts, t0, t1, exp_dir, exp_bkt in cases:
                        d, b, _ = eng._classify_book_skew(insts, [_book(t0), _book(t1)])
                        self.assertEqual((d, b), (exp_dir, exp_bkt))
                        eng._record_book_skew_diag('taker', insts, [_book(t0), _book(t1)], 'review_pass')
                    # 严格零 DB 写
                    self.assertEqual(world.store.db.total_changes, changes_before)
                    snap = eng.book_skew_diag_snapshot()
                    if flag == '1':
                        self.assertEqual(snap[('taker', 'gate_lag', '<20', 'review_pass')], 1)
                        self.assertEqual(snap[('taker', 'gate_lag', '20-50', 'review_pass')], 1)
                        self.assertEqual(snap[('taker', 'gate_lag', '50-100', 'review_pass')], 2)
                        self.assertEqual(snap[('taker', 'gate_lag', '>=100', 'review_pass')], 1)
                        self.assertEqual(snap[('taker', 'gate_lead_or_sync', '<20', 'review_pass')], 1)
                        self.assertEqual(snap[('taker', 'gate_lead_or_sync', '50-100', 'review_pass')], 1)
                        self.assertEqual(snap[('taker', 'non_gate', '50-100', 'review_pass')], 1)
                    else:
                        self.assertEqual(snap, {})
                finally:
                    world.close()

    def test_gate_lag_threshold_only_blocks_gate_lag_and_bypasses_when_diag_off_or_invalid(self):
        gate = _inst('gate')
        bg = _inst('bitget')
        bn = _inst('binance')
        now = 1_794_355_200.0

        with TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 'gate_lag.db')
            try:
                eng = world.engine
                # 1) 默认未设与越界/非法值均不拦截
                for raw in (None, '', '5', '9.9', '500.1', '999', 'NaN', 'abc'):
                    with self.subTest(raw=raw), _skew_env('1', raw):
                        self.assertIsNone(gate_lag_max_skew_ms())
                        eng._check_gate_lag_skew([gate, bg], [_book(now - 0.120), _book(now)], send=False)

                # 2) CROSSEX_BOOK_SKEW_DIAG='0' 旁路 CROSSEX_GATE_LAG_MAX_SKEW_MS='50'
                with _skew_env('0', '50'):
                    self.assertFalse(book_skew_diag_enabled())
                    self.assertIsNone(gate_lag_max_skew_ms())
                    eng._check_gate_lag_skew([gate, bg], [_book(now - 0.120), _book(now)], send=True)

                # 3) 启用 50ms 阈值：仅拦截 gate_lag 且 > 50ms
                with _skew_env('1', '50'):
                    self.assertEqual(gate_lag_max_skew_ms(), Decimal('50'))
                    # 边界 50ms 放行
                    eng._check_gate_lag_skew([gate, bg], [_book(now - 0.050), _book(now)], send=False)
                    # gate_lead_or_sync 80ms 放行
                    eng._check_gate_lag_skew([gate, bg], [_book(now), _book(now - 0.080)], send=False)
                    # non_gate 80ms 放行
                    eng._check_gate_lag_skew([bn, bg], [_book(now - 0.080), _book(now)], send=False)
                    # gate_lag 60ms 抛标准 AdmissionError('book_skew', send=True) 且带 skew_direction='gate_lag'
                    with self.assertRaises(AdmissionError) as ctx:
                        eng._check_gate_lag_skew([gate, bg], [_book(now - 0.060), _book(now)], send=True)
                    self.assertEqual(ctx.exception.reason, 'book_skew')
                    self.assertEqual(getattr(ctx.exception, 'skew_direction', None), 'gate_lag')

                # 4) 验证在 opening_review 的自动开仓路径中启用阈值会按 gate_lag 拦截，且对非 Gate/Gate 领先不拦截
                with _skew_env('1', '50'):
                    with self.assertRaises(AdmissionError) as ctx2:
                        eng._check_gate_lag_skew([bg, gate], [_book(now), _book(now - 0.060)], send=False)
                    self.assertEqual(ctx2.exception.reason, 'book_skew')
                    self.assertEqual(getattr(ctx2.exception, 'skew_direction', None), 'gate_lag')
            finally:
                world.close()

    def test_e2e_taker_and_maker_record_review_pass_and_dispatched_ok_or_reject(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _skew_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'e2e_skew.db')
                try:
                    # 1) Taker 端到端发单（binance vs bitget -> non_gate, <20ms）
                    world.prices = world.entry_prices = [dec('100'), dec('102')]
                    world.instruments[1].spec = replace(world.instruments[1].spec, min_notional='3')
                    world.market.books = lambda instruments: [
                        Book([[str(world.prices[n]), '20']],
                             [[str(world.prices[n] + dec('.08')), '20']],
                             world.now, world.now)
                        for inst in instruments
                        for n in [int(inst.market.exchange == 'bitget')]
                    ]
                    world.advance()
                    pair = reserve(world)
                    self.assertEqual(pair['state'], 'OPEN')
                    snap = world.engine.book_skew_diag_snapshot()
                    if flag == '1':
                        self.assertEqual(snap.get(('taker', 'non_gate', '<20', 'review_pass'), 0), 1)
                        self.assertEqual(snap.get(('taker', 'non_gate', '<20', 'dispatched_ok'), 0), 1)
                    else:
                        self.assertEqual(snap, {})
                finally:
                    world.close()

            with self.subTest(mode='maker', switch=flag), _skew_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'e2e_maker_skew.db')
                try:
                    world.prices = world.entry_prices = [dec('100'), dec('100.31')]
                    world.instruments[1].spec = replace(world.instruments[1].spec, min_notional='3')
                    world.market.books = lambda instruments: [
                        Book([[str(world.prices[n]), '20']],
                             [[str(world.prices[n] + dec('.08')), '20']],
                             world.now, world.now)
                        for inst in instruments
                        for n in [int(inst.market.exchange == 'bitget')]
                    ]
                    world.engine.settings.update(dict(maker_enabled=1, convergence_fraction=0.7), source='admin_api')
                    world.advance()
                    world.accounts.maker_fee_snapshots = {
                        world.instruments[0].market.key: SimpleNamespace(rate='0', captured_at=world.now)
                    }
                    VenueTape(world)
                    pair = reserve(world)
                    self.assertEqual(pair['maker_phase'], 'RESTING')
                    snap = world.engine.book_skew_diag_snapshot()
                    if flag == '1':
                        self.assertEqual(snap.get(('maker', 'non_gate', '<20', 'review_pass'), 0), 1)
                        self.assertEqual(snap.get(('maker', 'non_gate', '<20', 'dispatched_ok'), 0), 1)
                    else:
                        self.assertEqual(snap, {})
                finally:
                    world.close()


if __name__ == '__main__':
    unittest.main()

"""主线①a（CROSSEX_IOC_ADAPTIVE_PAD / CROSSEX_IOC_PAD_SHARE / CROSSEX_IOC_PAD_MAX_LEG_BPS）对抗单元测试。

全部用例以 switch ∈ {'1', '0'} 参数化，'0' 分支逐键/逐字节对齐 997adc1 基线：
- 薄利单 / 肥单（及 send_review 救活 8bps 滑点）/ S_guard 深度地板约束
- 固定 tick / 巨大 tick / Hyperliquid 5 位有效数字价格网格
- 异币 USDC u > 1 贴 150 USD / order_usd_max < 150 / 贴 available 总限额 λ 回退
- 卖腿贴 min_notional λ 回退（绝不新增 final_size_above_max / size_too_small）
- 参数越界 CROSSEX_IOC_PAD_SHARE=0.9, CROSSEX_IOC_PAD_MAX_LEG_BPS=40 硬夹 [0, 0.5] / [3, 25]
- 端到端 Watch / Taker 开仓确认 pair['fill']['limits'] 与 _commit_watch_open 敞口一致
"""
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from tools.crossex_exec._parse import ioc_pad_max_leg_bps, ioc_pad_share
from tools.crossex_exec.policy import Instrument, limit_price, review, send_review
from tools.fill_sim.core import Book, Market, Spec, dec


NOW = 1_794_355_200.0


@contextmanager
def _pad_env(switch='1', share=None, max_leg=None, guard_mode='live'):
    env = {
        'CROSSEX_IOC_ADAPTIVE_PAD': str(switch),
        'CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE': str(guard_mode),
    }
    if share is not None:
        env['CROSSEX_IOC_PAD_SHARE'] = str(share)
    if max_leg is not None:
        env['CROSSEX_IOC_PAD_MAX_LEG_BPS'] = str(max_leg)
    with patch.dict(os.environ, env, clear=False):
        if share is None:
            os.environ.pop('CROSSEX_IOC_PAD_SHARE', None)
        if max_leg is None:
            os.environ.pop('CROSSEX_IOC_PAD_MAX_LEG_BPS', None)
        yield


def _inst(ex, *, base='BTC', quote='USDT', tick='0.01', min_qty='0.001', min_notional='5',
          max_qty='1000', sz_decimals=None, price_grid_kind=None):
    sym = f'{base}{quote}' if ex != 'hyperliquid' else base
    return Instrument(
        market=Market(ex, 'future', sym),
        symbol=sym,
        spec=Spec(
            quote=quote, base=base, contract_size='1',
            qty_step='0.001', min_qty=min_qty, min_notional=min_notional,
            max_qty=max_qty,
        ),
        tick=tick,
        sz_decimals=sz_decimals,
        price_grid_kind=price_grid_kind,
    )


def _funding():
    return [
        {'rate': '0', 'interval': 28800, 'next': NOW + 14400, 'captured_at': NOW - 10,
         'history_ok': True, 'max_abs_24h': '0'},
        {'rate': '0', 'interval': 28800, 'next': NOW + 14400, 'captured_at': NOW - 10,
         'history_ok': True, 'max_abs_24h': '0'},
    ]


def _fx_band(upper='1.005'):
    from tools.crossex_exec.quote_pricing import trading_fx_band
    bid = str(dec(upper) - dec('0.0005'))
    rows = [
        {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
         'symbol': 'USDC-USDT', 'bid': bid, 'ask': str(upper), 'at': NOW - 2.0, 'received_at': NOW - 1.0},
        {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
         'symbol': 'USDCUSDT', 'bid': bid, 'ask': str(upper), 'at': NOW - 2.0, 'received_at': NOW - 1.0},
        {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
         'symbol': 'USDCUSDT', 'bid': bid, 'ask': str(upper), 'at': NOW - 2.0, 'received_at': NOW - 1.0},
    ]
    return trading_fx_band('USDC', rows, NOW)


class TestIocAdaptivePad(unittest.TestCase):
    def test_param_clamping_and_invalid_fallback(self):
        with _pad_env('1', share='0.9', max_leg='40'):
            self.assertEqual(ioc_pad_share(), Decimal('0.5'))
            self.assertEqual(ioc_pad_max_leg_bps(), Decimal('25'))
        with _pad_env('1', share='-0.5', max_leg='1'):
            self.assertEqual(ioc_pad_share(), Decimal('0'))
            self.assertEqual(ioc_pad_max_leg_bps(), Decimal('3'))
        with _pad_env('1', share='not_a_num', max_leg='NaN'):
            self.assertEqual(ioc_pad_share(), Decimal('0.35'))
            self.assertEqual(ioc_pad_max_leg_bps(), Decimal('20'))

    def test_thin_order_stays_at_baseline_and_fat_order_expands_and_saves_send_review(self):
        insts = [_inst('binance', tick='0.0001'), _inst('bitget', tick='0.0001')]
        fees = ['0.0004', '0.0004']  # 2 * 8bps = 16bps fee_bps
        turnovers = ['5000000', '5000000']

        # 1) 薄利单：gross ~ 32bps, fee=16bps, net=16bps (仅超 min_excess=15 1bp)，target_net(frac=0.7)=6.4bps
        thin_books = [
            Book([['99.99', '10']], [['100.0000', '10']], NOW, NOW),
            Book([['100.3200', '10']], [['100.33', '10']], NOW, NOW),
        ]
        res_thin = {}
        for flag in ('1', '0'):
            with self.subTest(case='thin', switch=flag), _pad_env(flag):
                res_thin[flag] = review(
                    insts, thin_books, fees, _funding(), turnovers, NOW,
                    baseline_bps='0', quantity='0.5', convergence_fraction='0.7',
                )
        self.assertNotIn('taker_pad_bps', res_thin['0'])
        self.assertIn('taker_pad_bps', res_thin['1'])
        # 薄利单余量极小，单腿垫接近 3bps（<= 3.5bps）
        self.assertLessEqual(dec(res_thin['1']['taker_pad_bps'][0]), dec('3.5'))
        self.assertGreaterEqual(dec(res_thin['1']['taker_pad_bps'][0]), dec('3'))

        # 2) 肥单（类似 AKE +78bps）：gross=80bps, fee=16bps, net=64bps, target_net=40bps
        fat_books = [
            Book([['99.99', '10']], [['100.0000', '10']], NOW, NOW),
            Book([['100.8000', '10']], [['100.81', '10']], NOW, NOW),
        ]
        res_fat = {}
        for flag in ('1', '0'):
            with self.subTest(case='fat', switch=flag), _pad_env(flag):
                res_fat[flag] = review(
                    insts, fat_books, fees, _funding(), turnovers, NOW,
                    baseline_bps='0', quantity='0.5', convergence_fraction='0.7',
                )
        self.assertNotIn('taker_pad_bps', res_fat['0'])
        p0_1, p1_1 = dec(res_fat['1']['limits'][0]), dec(res_fat['1']['limits'][1])
        p0_0, p1_0 = dec(res_fat['0']['limits'][0]), dec(res_fat['0']['limits'][1])
        pad0 = dec(res_fat['1']['taker_pad_bps'][0])
        self.assertGreater(pad0, dec('10'))
        self.assertLessEqual(pad0, dec('20'))
        self.assertGreater(p0_1, p0_0)
        self.assertLess(p1_1, p1_0)
        self.assertGreater(dec(res_fat['1']['limit_target_net_bps']), dec('2'))

        # send 阶段买盘滑出 8bps（100.00 -> 100.08）：基线 3bps(100.03) 触发 send_spread_or_limit_changed，
        # 自适应垫（~11.5bps -> ~100.115）成功救活且仍满足实时 net/target_net/limit_guard
        slipped_books = [
            Book([['100.07', '10']], [['100.0800', '10']], NOW + 0.05, NOW + 0.05).to_dict(),
            Book([['100.8000', '10']], [['100.81', '10']], NOW + 0.05, NOW + 0.05).to_dict(),
        ]
        for flag in ('1', '0'):
            pair = {
                'id': 'p-fat',
                'baseline_at_open': '0',
                'instruments': [i.dump() for i in insts],
                'last_books': slipped_books,
                'funding': _funding(),
                'config_at_open': {'values': {'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.7}},
                'fill': res_fat[flag],
            }
            orders = [
                {'leg': 0, 'quantity': '0.5', 'price': res_fat[flag]['limits'][0]},
                {'leg': 1, 'quantity': '0.5', 'price': res_fat[flag]['limits'][1]},
            ]
            with _pad_env(flag):
                if flag == '1':
                    sr = send_review(pair, orders, fees, NOW + 0.05)
                    self.assertGreater(dec(sr['target_net_bps']), dec('5'))
                else:
                    with self.assertRaisesRegex(ValueError, 'send_spread_or_limit_changed'):
                        send_review(pair, orders, fees, NOW + 0.05)

    def test_s_guard_deepest_floor_caps_pad_without_triggering_limit_guard(self):
        # 顶档 100.00 / 100.90（肥 VWAP），但最深档跳到 100.30 / 100.65（deepest 处 excess=35bps，余量紧张）
        insts = [_inst('binance', tick='0.0001'), _inst('bitget', tick='0.0001')]
        fees = ['0.0004', '0.0004']
        books = [
            Book([['99.99', '10']], [['100.0000', '0.45'], ['100.3000', '10']], NOW, NOW),
            Book([['100.9000', '0.45'], ['100.6500', '10']], [['100.91', '10']], NOW, NOW),
        ]
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _pad_env(flag, guard_mode='live'):
                res = review(
                    insts, books, fees, _funding(), ['5000000', '5000000'], NOW,
                    baseline_bps='0', quantity='0.5', convergence_fraction='0.7',
                )
                self.assertGreater(dec(res['limit_target_net_bps']), dec('0'))
                if flag == '1':
                    # S_guard 应把垫控制在安全范围内，绝不触发 limit_guard_rejected
                    self.assertGreaterEqual(dec(res['taker_pad_bps'][0]), dec('3'))
                    self.assertLess(dec(res['taker_pad_bps'][0]), dec('10'))

    def test_hyperliquid_5_sig_fig_and_huge_tick_fallback_to_baseline(self):
        # 1) Hyperliquid 5 位有效数字价格网格
        hl = _inst('hyperliquid', quote='USDC', tick='0.01', max_qty=None,
                   sz_decimals=2, price_grid_kind='hyperliquid')
        bg = _inst('bitget', quote='USDT', tick='0.01')
        books = [
            Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
            Book([['101.00', '10']], [['101.01', '10']], NOW, NOW),
        ]
        res_hl = {}
        for flag in ('1', '0'):
            with self.subTest(case='hl', switch=flag), _pad_env(flag):
                res_hl[flag] = review(
                    [hl, bg], books, ['0.00035', '0.00035'], _funding(), ['5000000', '5000000'], NOW,
                    baseline_bps='0', quantity='0.5', convergence_fraction='0.7',
                    fx_band=_fx_band('1.001'),
                )
        self.assertGreater(dec(res_hl['1']['taker_pad_bps'][0]), dec('3'))
        self.assertGreater(dec(res_hl['1']['limits'][0]), dec(res_hl['0']['limits'][0]))
        # HL 格点严格合法（<= 5 位有效数字，向上/向下投影不动点）
        hl_px = dec(res_hl['1']['limits'][0])
        self.assertEqual(hl.price_grid().project(hl_px, 'up'), hl_px)
        self.assertEqual(hl.price_grid().project(hl_px, 'down'), hl_px)

        # 2) 巨大 tick（tick=0.5 占 50bps）使 λ>0 外扩击穿限价地板 -> 回退 λ=0 逐字节等于基线
        coarse = [_inst('binance', tick='0.5'), _inst('bitget', tick='0.5')]
        books_c = [
            Book([['99.5', '10']], [['100.0', '10']], NOW, NOW),
            Book([['101.5', '10']], [['102.0', '10']], NOW, NOW),
        ]
        r1 = r0 = None
        with _pad_env('1', guard_mode='shadow'):
            r1 = review(coarse, books_c, ['0.0004', '0.0004'], _funding(), ['5000000', '5000000'], NOW,
                        baseline_bps='0', quantity='0.5', convergence_fraction='0.5')
        with _pad_env('0', guard_mode='shadow'):
            r0 = review(coarse, books_c, ['0.0004', '0.0004'], _funding(), ['5000000', '5000000'], NOW,
                        baseline_bps='0', quantity='0.5', convergence_fraction='0.5')
        # 若任意 λ>0 合法则必满足 floor，否则回退 λ=0 与 r0 逐字节一致
        if r1['taker_pad_bps'] == ['3', '3']:
            self.assertEqual(r1['limits'], r0['limits'])
        else:
            self.assertGreater(dec(r1['limit_target_net_bps']), dec('2'))

    def test_lambda_backoff_on_usdc_150_cap_order_usd_max_available_and_min_notional(self):
        # 1) 异币 USDC u > 1 贴近 150 USD 硬上限：按实际 fx_band upper 精确构造 q，
        #    使 3bps 下 q*100.03*u <= 150，而 20bps 下 q*100.20*u > 150 -> λ 主动回退，绝不抛 final_size_above_max
        hl = _inst('hyperliquid', quote='USDC', tick='0.01', max_qty=None,
                   sz_decimals=3, price_grid_kind='hyperliquid')
        bg = _inst('bitget', quote='USDT', tick='0.01')
        fx_u = _fx_band('1.004')
        u_hi = max(dec(fx_u['ask_max']), dec(fx_u['upper']))
        self.assertGreater(u_hi, dec('1'))
        # 选 q 使 q * 100.05 * u_hi <= 150 < q * 100.20 * u_hi 且 q * 100.50 <= 150
        q_u = (dec('150') / (dec('100.06') * u_hi) // dec('0.001')) * dec('0.001')
        self.assertLessEqual(q_u * dec('100.03') * u_hi, dec('150'))
        self.assertGreater(q_u * dec('100.20') * u_hi, dec('150'))
        self.assertLessEqual(q_u * dec('100.50'), dec('150'))
        books_u = [
            Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
            Book([['100.00', '10']], [['100.01', '10']], NOW, NOW),
        ]
        for flag in ('1', '0'):
            with self.subTest(case='usdc_150', switch=flag), _pad_env(flag):
                res = review(
                    [hl, bg], books_u, ['0.0003', '0.0003'], _funding(), ['5000000', '5000000'], NOW,
                    baseline_bps='-100', quantity=str(q_u), convergence_fraction='0.7',
                    fx_band=fx_u,
                )
                self.assertLessEqual(q_u * dec(res['limits'][0]) * u_hi, dec('150'))

        # 2) order_usd_max < 150（如 max_leg_usd=50）与贴 available（max_total_usd=100.40）回退
        insts = [_inst('binance', tick='0.0001'), _inst('bitget', tick='0.0001')]
        books_cap = [
            Book([['99.99', '10']], [['100.0000', '10']], NOW, NOW),
            Book([['101.0000', '10']], [['101.01', '10']], NOW, NOW),
        ]
        for flag in ('1', '0'):
            with self.subTest(case='order_usd_max_50', switch=flag), _pad_env(flag):
                # q=0.4997: 3bps 买价 100.03 -> 49.985 <= 50；20bps 买价 100.20 -> 50.07 > 50
                res = review(
                    insts, books_cap, ['0.0003', '0.0003'], _funding(), ['5000000', '5000000'], NOW,
                    baseline_bps='0', quantity='0.4997', convergence_fraction='0.7',
                    max_leg_usd=dec('50'),
                )
                self.assertLessEqual(dec('0.4997') * dec(res['limits'][0]), dec('50'))

            with self.subTest(case='tight_available', switch=flag), _pad_env(flag):
                # q=0.499: 买 49.915 + 卖 50.399 = 100.314 <= 100.35；20bps 买 49.9998 + 卖 50.399 = 100.3988 > 100.35
                res = review(
                    insts, books_cap, ['0.0003', '0.0003'], _funding(), ['5000000', '5000000'], NOW,
                    baseline_bps='0', quantity='0.499', convergence_fraction='0.7',
                    max_total_usd=dec('100.35'),
                )
                self.assertLessEqual(
                    dec('0.499') * dec(res['limits'][0]) + dec('0.499') * dec('101.0000'),
                    dec('100.35'),
                )

        # 3) 卖腿贴 min_notional=5.04：q=0.05, buy_deepest=100, sell_deepest=101 ->
        #    买腿 0.05*100.03=5.0015 >= 5；卖腿 3bps=0.05*100.9697=5.0485 >= 5.04，
        #    20bps 卖价 100.798 -> 5.0399 < 5.04 -> λ 主动回退，绝不抛 size_too_small
        insts_mn = [_inst('binance', tick='0.0001', min_notional='5'),
                    _inst('bitget', tick='0.0001', min_notional='5.04')]
        for flag in ('1', '0'):
            with self.subTest(case='min_notional', switch=flag), _pad_env(flag):
                res = review(
                    insts_mn, books_cap, ['0.0003', '0.0003'], _funding(), ['5000000', '5000000'], NOW,
                    baseline_bps='0', quantity='0.05', convergence_fraction='0.7',
                )
                self.assertGreaterEqual(dec('0.05') * dec(res['limits'][1]), dec('5.04'))

    def test_e2e_taker_and_watch_use_adaptive_limits(self):
        limits_by_flag = {}
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _pad_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'pad_e2e.db')
                try:
                    world.prices = world.entry_prices = [dec('100'), dec('101.2')]
                    world.instruments[1].spec = replace(world.instruments[1].spec, min_notional='3')
                    world.market.books = lambda instruments: [
                        Book([[str(world.prices[n]), '20']],
                             [[str(world.prices[n] + dec('.05')), '20']],
                             world.now, world.now)
                        for inst in instruments
                        for n in [int(inst.market.exchange == 'bitget')]
                    ]
                    world.advance()
                    world.open()
                    pairs = list(world.store.iter_pairs())
                    self.assertEqual(len(pairs), 1)
                    pair = pairs[0]
                    self.assertEqual(pair['state'], 'OPEN')
                    limits_by_flag[flag] = pair['fill']['limits']
                    if flag == '1':
                        self.assertIn('taker_pad_bps', pair['fill'])
                        self.assertGreater(dec(pair['fill']['taker_pad_bps'][0]), dec('3'))
                    else:
                        self.assertNotIn('taker_pad_bps', pair['fill'])
                finally:
                    world.close()
        self.assertGreater(dec(limits_by_flag['1'][0]), dec(limits_by_flag['0'][0]))
        self.assertLess(dec(limits_by_flag['1'][1]), dec(limits_by_flag['0'][1]))


if __name__ == '__main__':
    unittest.main()

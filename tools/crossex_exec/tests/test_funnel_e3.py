"""执行漏斗 E3 端到端集成测试：主循环快扫、1000x 映射、5s 刷新重认、资金费独立归因与止盈净利守卫。"""
from collections import deque
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec import __main__ as cli
from tools.crossex_exec.accounts import FeeSnapshot
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.settings import Settings
from tools.crossex_exec.storage import Store
from tools.crossex_exec.universe import Universe
from tools.fill_sim.core import Book, Market, Spec, day, dec
from baseline_fixtures import seed_baseline
from test_engine import oi_payloads
from test_exec import instrument, setUpModule, tearDownModule  # noqa: F401
from test_round11_external import ExternalFixture, position
import test_round7 as r7


class FunnelE3EngineTests(unittest.TestCase):
    """基于模拟场馆与真实 SQLite 账本验证 E3 全链路准入与平仓闭环。"""

    setUp = r7.EngineAdmissionTests.setUp
    snapshot = r7.EngineAdmissionTests.snapshot
    pair = r7.EngineAdmissionTests.pair
    trigger = r7.EngineAdmissionTests.trigger
    skips = r7.EngineAdmissionTests.skips

    def test_spot_and_same_exchange_fast_skip_while_500_5k_reaches_opening(self):
        """spot 腿与同所触发直接记 filter_or_open_gate 且不让权；500-5k 正常放行开仓。"""
        spot_trigger = dict(
            self.trigger('spot-leg'),
            buy_market_key=dict(exchange='binance', market_type='spot', raw_symbol='BTCUSDT'),
        )
        same_ex = dict(
            self.trigger('same-ex'),
            sell_market_key=dict(exchange='binance', market_type='future', raw_symbol='ETHUSDT'),
        )
        with patch.object(self.market, 'funding', side_effect=AssertionError('must not touch network')):
            self.assertIsNone(self.engine.ingest(spot_trigger))
            self.assertFalse(self.engine.last_ingest_yielded)
            self.assertIsNone(self.engine.ingest(same_ex))
            self.assertFalse(self.engine.last_ingest_yielded)

        reasons = [s['reason'] for s in self.skips()]
        self.assertEqual(reasons, ['filter_or_open_gate', 'filter_or_open_gate'])

        # 500-5k 档位正常进入重度审查并完成开仓
        self.engine.live = self.engine.executor.live = False
        tier_trigger = dict(self.trigger('liq-500-5k'), liquidity='500-5k')
        opened = self.engine.ingest(tier_trigger)
        self.assertIsNotNone(opened)
        self.assertTrue(self.engine.last_ingest_yielded)

    def test_cached_low_volume_fast_skips_with_zero_network_and_cold_cache_fetches(self):
        """热缓存低成交额在 0 网络阶段直接秒退且不置 yielded；冷缓存正常走网络阶段拉取。"""
        with (patch.object(self.market, 'cached_turnovers', return_value=['500000', '8000000']),
              patch.object(self.accounts, 'fees', side_effect=AssertionError('no fee fetch')),
              patch.object(self.market, 'funding', side_effect=AssertionError('no funding fetch')),
              patch.object(self.market, 'turnovers', side_effect=AssertionError('no turnover fetch')),
              patch.object(self.market, 'open_interest_payloads', side_effect=AssertionError('no oi fetch'))):
            self.assertIsNone(self.engine.ingest(self.trigger('cached-low-vol')))
            self.assertFalse(self.engine.last_ingest_yielded)
        self.assertEqual(self.skips()[-1]['reason'], 'volume_too_low')

        # 冷缓存抛 volume_unknown 时不在本地门禁误杀，进入重度阶段调 check_volumes 成功开仓
        self.engine.live = self.engine.executor.live = False
        with (patch.object(self.market, 'cached_turnovers', side_effect=ValueError('volume_unknown')),
              patch.object(self.market, 'turnovers', return_value=['5000000', '5000000']) as fetch_vol):
            # SHADOW 模式下跳过 check_release 对 cached_turnovers 的终检调用
            opened = self.engine.ingest(self.trigger('cold-vol-ok'))
        self.assertIsNotNone(opened)
        self.assertTrue(self.engine.last_ingest_yielded)
        fetch_vol.assert_called_once()

    def test_confirmed_1000x_mapping_accepts_common_price_multiplier_and_both_symbols(self):
        """已确认 1000x 映射在 buy_market_key 携带 price_multiplier='.001' 时正常通过全链路审查。"""
        self.engine.live = self.engine.executor.live = False
        bn_pepe = Instrument(
            Market('binance', 'future', '1000PEPEUSDT'),
            Spec('1000PEPE', 'USDT', '1', '1', '1', '5'),
            'BINANCE_FUTURE_1000PEPE_USDT',
            '.0001',
            category='crypto',
        )
        bg_pepe = Instrument(
            Market('bitget', 'future', 'PEPEUSDT'),
            Spec('PEPE', 'USDT', '1', '1000', '1000', '5'),
            'PEPEUSDT',
            '.0000001',
            category='crypto',
        )
        # 先调用一次 self.trigger 发布账户快照与 funding 替身，避免其重置 mapping 元数据
        base_trigger = self.trigger('pepe-seed')
        self.market.mapping = {bn_pepe.market.key: bn_pepe, bg_pepe.market.key: bg_pepe}
        self.store.set_meta('mapping', dict(
            at=self.now[0],
            instruments={bn_pepe.market.key: bn_pepe.dump(), bg_pepe.market.key: bg_pepe.dump()},
        ))
        self.store.set_meta('market_tickers', {
            bn_pepe.market.key: dict(mid='10', volume='8000000', at=self.now[0]),
            bg_pepe.market.key: dict(mid='0.01', volume='8000000', at=self.now[0]),
        })
        universe = Universe(self.store, clock=lambda: self.now[0])
        universe.discover()
        mapping_row = universe.mappings()[0]
        universe.decide_mapping(mapping_row['id'], 'confirmed')

        self.accounts.fee_snapshots = {
            bn_pepe.market.key: FeeSnapshot('.0002', self.now[0]),
            bg_pepe.market.key: FeeSnapshot('.0002', self.now[0]),
        }
        seed_baseline(self.store, self.now[0], '0', base='PEPE')
        self.engine.baseline.record({'binance': {'PEPE': '0.01'}, 'bitget': {'PEPE': '0.01005'}, 'bybit': {'PEPE': '0.01'}}, ('PEPE',))

        def pepe_books(legs):
            result = []
            for leg in legs:
                if leg.market.exchange == 'binance':
                    result.append(Book([['10.0000', '5000']], [['10.0000', '5000']], self.now[0], self.now[0]))
                else:
                    result.append(Book([['0.01005', '5000000']], [['0.01005', '5000000']], self.now[0], self.now[0]))
            return result

        def pepe_oi(legs, **_):
            stamp = int(self.now[0] * 1000)
            return [
                [dict(symbol='1000PEPEUSDT', openInterest='500000', time=stamp),
                 dict(symbol='1000PEPEUSDT', markPrice='10', time=stamp)],
                [dict(code='00000', data=dict(openInterestList=[dict(symbol='PEPEUSDT', size='500000000')], ts=stamp))],
            ]

        self.market.books = pepe_books
        self.market.open_interest_payloads = pepe_oi

        for sym_idx, trig_symbol in enumerate(('PEPEUSDT', '1000PEPEUSDT')):
            payload = dict(
                base_trigger,
                id=f'pepe-1000x-{sym_idx}',
                symbol=trig_symbol,
                buy_market_key=dict(exchange='binance', market_type='future', raw_symbol='1000PEPEUSDT', price_multiplier='.001'),
                sell_market_key=dict(exchange='bitget', market_type='future', raw_symbol='PEPEUSDT'),
            )
            opened = self.engine.ingest(payload)
            self.assertIsNotNone(opened)
            self.assertEqual(opened['base'], 'PEPE')

    def test_funding_unavailable_is_attributed_distinctly_from_funding_diff(self):
        """market.funding 异常或残缺响应归因为 funding_unavailable；费差超限仍归因为 funding_diff。"""
        t_down = self.trigger('fund-down')
        with patch.object(self.market, 'funding', side_effect=ValueError('public_data_unavailable')):
            self.assertIsNone(self.engine.ingest(t_down))
        self.assertEqual(self.skips()[-1]['reason'], 'funding_unavailable')

        t_malformed = self.trigger('fund-malformed')
        with patch.object(self.market, 'funding', return_value=[{}]):
            self.assertIsNone(self.engine.ingest(t_malformed))
        self.assertEqual(self.skips()[-1]['reason'], 'funding_unavailable')

        t_diff = self.trigger('fund-diff')
        bad_rate = [dict(rate='.0019', interval=28800, next=self.now[0] + 5000, captured_at=self.now[0],
                         history_ok=True, max_abs_24h='.0019'),
                    dict(rate='0', interval=28800, next=self.now[0] + 5000, captured_at=self.now[0],
                         history_ok=True, max_abs_24h='0')]
        with patch.object(self.market, 'funding', return_value=bad_rate):
            self.assertIsNone(self.engine.ingest(t_diff))
        self.assertEqual(self.skips()[-1]['reason'], 'funding_diff')

    def test_hard_leg_cap_min_target_net_and_refresh_reference_fee_preservation(self):
        """验证 hard_leg_usd、min_target_net_bps 接线以及 refresh_reference 异常保留既有费率快照。"""
        self.engine.live = self.engine.executor.live = False
        self.engine.limits.leg = dec('20')
        opened = self.engine.ingest(self.trigger('hard-leg-20'))
        self.assertIsNotNone(opened)
        self.assertLessEqual(
            max(dec(opened['fill']['quantity']) * dec(p) for p in opened['fill']['limits']),
            dec('20'),
        )

        # 提高 min_target_net_bps 超出半收敛净利时拒绝开仓
        Settings(self.store).update({'min_target_net_bps': 120}, source='admin_api')
        self.assertIsNone(self.engine.ingest(self.trigger('target-net-high')))
        self.assertEqual(self.skips()[-1]['reason'], 'review_failed_closed')

        # refresh_reference 遇到异常时不清空现有有效 fee_snapshots
        existing = dict(self.accounts.fee_snapshots)
        self.assertTrue(existing)
        self.engine.bases = ('BTC',)
        self.engine.next_fees = 0
        with patch.object(self.accounts, 'fees', side_effect=RuntimeError('transient error')):
            self.engine.refresh_reference()
        self.assertEqual(self.accounts.fee_snapshots, existing)

    def test_voluntary_converged_requires_positive_net_bps_while_forced_exits_proceed(self):
        """自愿 converged 扣费净亏时暂不平仓，继续收敛转正后平仓；强制退出即使净亏也无条件执行。"""
        p = self.pair(('1', '1'))
        # 设定开仓成交价 100 / 100.12（12 bps 毛利），双边手续费各 4 bps（往返共 16 bps > 12 bps）
        p.update(baseline_at_open='0', excess_at_open='12')
        p['fill'].update(buy={'vwap': '100', 'notional': '100'}, sell={'vwap': '100.12', 'notional': '100.12'},
                         fee_a='.0004', fee_b='.0004')
        self.store.pair(p)
        for o in self.store.all_orders():
            o.update(vwap='100' if o['leg'] == 0 else '100.12', fee='.04', accounting_pending=False)
            self.store.save_order(o)
        self.accounts.fee_snapshots = {k: FeeSnapshot('.0004', self.now[0]) for k in self.market.mapping}

        # 盘口价差收敛到 6 bps（触发 exit_reason == 'converged'），但毛利 6 bps < 往返费 16 bps，N_close = -10 bps <= 0
        self.market.books = lambda instruments: [
            Book([['100', '10']], [['100', '10']], self.now[0]),
            Book([['100.06', '10']], [['100.06', '10']], self.now[0]),
        ][:len(instruments)]
        self.engine.track(p)
        self.assertEqual(p['state'], 'OPEN')
        self.assertIsNone(p.get('exit_reason'))
        self.assertEqual([e for e in self.store.events() if e['kind'] == 'ALERT'], [])

        # 盘口进一步倒挂至买腿 100.20 / 卖腿 100.00（毛利 32 bps - 16 bps 费 = +16 bps > 0），正常止盈平仓
        self.market.books = lambda instruments: [
            Book([['100.20', '10']], [['100.20', '10']], self.now[0]),
            Book([['100.00', '10']], [['100.00', '10']], self.now[0]),
        ][:len(instruments)]
        self.engine.track(p)
        self.assertEqual(p['state'], 'CLOSED')
        self.assertEqual(p['exit_reason'], 'converged')

        # 强制退出（max_age）即使净收益为负也必须无条件平仓
        with self.store.transaction():
            self.store.db.execute('DELETE FROM orders')
            self.store.db.execute('DELETE FROM pairs')
        p_forced = self.pair(('1', '1'))
        p_forced['opened_at'] = self.now[0] - 7201
        self.store.pair(p_forced)
        self.market.books = lambda instruments: [
            Book([['100', '10']], [['100', '10']], self.now[0]),
            Book([['102.1', '10']], [['102.1', '10']], self.now[0]),
        ][:len(instruments)]
        self.engine.track(p_forced)
        self.assertEqual(p_forced['state'], 'CLOSED')
        self.assertEqual(p_forced['exit_reason'], 'max_age')


class ProgramScopeRefreshReconcileTests(ExternalFixture, unittest.TestCase):
    """验证 program_scope 下 5s refresh_accounts 触发 external_refresh_pending 时的门禁只读性与自动重认。"""

    def test_refresh_pending_keeps_can_open_readonly_and_recertifies_during_ingest(self):
        self.engine.reconcile()
        self.assertTrue(self.engine.can_open())

        # 模拟 5s 后台刷新：裸调 can_open() 仍必须保持 False（纯只读谓词）
        self.now += 1
        self.engine.refresh_accounts()
        self.assertEqual(self.store.meta('external_income')['reason'], 'external_refresh_pending')
        self.assertFalse(self.engine.can_open())

        # reconcile_if_refresh_pending 复用已发布缓存，零私有 snapshot 网络重读即可恢复 can_open()
        with patch.object(self.accounts, 'snapshot', side_effect=AssertionError('must reuse cached snapshot')):
            self.assertTrue(self.engine.reconcile_if_refresh_pending())
        self.assertTrue(self.engine.can_open())

        # 模拟 opening_review 期间并发发生 5s refresh_accounts：收尾自动重认成功，不报 open_gate_changed
        legs = [instrument(), instrument('bitget')]
        self.market.mapping = {i.market.key: i for i in legs}
        self.store.set_meta('mapping', dict(at=self.now, instruments={i.market.key: i.dump() for i in legs}))
        self.market.open_interest_payloads = lambda instruments, **_: oi_payloads(instruments, self.now)
        self.market.funding = lambda instruments: [
            dict(rate='0', interval=28800, next=self.now + 5000, captured_at=self.now,
                 history_ok=True, max_abs_24h='0')
            for _ in instruments
        ]
        self.market.turnovers = lambda instruments: ['5000000'] * len(instruments)
        self.market.cached_turnovers = lambda instruments: ['5000000'] * len(instruments)
        self.accounts.fee_snapshots = {i.market.key: FeeSnapshot('.0002', self.now) for i in legs}
        self.accounts.check_instruments = lambda instruments: None
        seed_baseline(self.store, self.now, '0')
        self.engine.baseline.record({'binance': {'BTC': '100'}, 'bitget': {'BTC': '102'}, 'bybit': {'BTC': '100'}}, ('BTC',))

        def books_with_concurrent_account_refresh(instruments):
            self.now += 0.2
            self.engine.refresh_accounts()
            self.assertFalse(self.engine.can_open())
            return [
                Book([['100', '10']], [['100', '10']], self.now, self.now),
                Book([['102', '10']], [['102', '10']], self.now, self.now),
            ]

        self.market.books = books_with_concurrent_account_refresh
        self.engine.live = self.engine.executor.live = False
        payload = dict(
            id='race-5s-refresh',
            strategy_version='shadow-v2',
            variant='conv-half',
            spread_tier='1–2%',
            liquidity='500-5k',
            fake_flag=False,
            symbol='BTCUSDT',
            opened_at=self.now,
            buy_market_key=legs[0].dump()['market'],
            sell_market_key=legs[1].dump()['market'],
        )
        opened = self.engine.ingest(payload)
        self.assertIsNotNone(opened)
        self.assertEqual(opened['state'], 'SHADOW')
        skips = [json.loads(e['value']) for e in self.store.events() if e['kind'] == 'SKIP']
        self.assertEqual(skips, [])

    def test_ensure_opening_leverage_recertifies_refresh_pending_and_respects_risk(self):
        from tools.crossex_exec.accounts import LeverageMismatch
        self.engine.reconcile()
        self.assertTrue(self.engine.can_open())

        legs = [instrument(), instrument('bitget')]
        self.market.mapping = {i.market.key: i for i in legs}
        self.store.set_meta('mapping', dict(at=self.now, instruments={i.market.key: i.dump() for i in legs}))
        self.market.open_interest_payloads = lambda instruments, **_: oi_payloads(instruments, self.now)
        self.market.funding = lambda instruments: [
            dict(rate='0', interval=28800, next=self.now + 5000, captured_at=self.now,
                 history_ok=True, max_abs_24h='0')
            for _ in instruments
        ]
        self.market.turnovers = lambda instruments: ['5000000'] * len(instruments)
        self.market.cached_turnovers = lambda instruments: ['5000000'] * len(instruments)
        self.market.books = lambda instruments: [
            Book([['100', '10']], [['100', '10']], self.now, self.now),
            Book([['102', '10']], [['102', '10']], self.now, self.now),
        ]
        self.accounts.fee_snapshots = {i.market.key: FeeSnapshot('.0002', self.now) for i in legs}
        seed_baseline(self.store, self.now, '0')
        self.engine.baseline.record({'binance': {'BTC': '100'}, 'bitget': {'BTC': '102'}, 'bybit': {'BTC': '100'}}, ('BTC',))

        def check_raises_mismatch(instruments):
            raise LeverageMismatch([('crossex', instruments[0].symbol)])

        self.accounts.check_instruments = check_raises_mismatch
        captured_checks = []

        def fake_ensure(contracts, store, can_open, *, instruments=()):
            # 模拟改杠杆前瞬间 5s 后台刷新将证明标成 external_refresh_pending
            self.now += 0.5
            self.engine.refresh_accounts()
            captured_checks.append(('before_recert', self.engine.can_open()))
            with patch.object(self.accounts, 'snapshot', side_effect=AssertionError('must reuse cached snapshot')):
                captured_checks.append(('recertified', can_open()))
            # 若存在 STOP 文件，必须拒绝
            self.engine.stop_file.touch()
            try:
                captured_checks.append(('with_stop', can_open()))
            finally:
                self.engine.stop_file.unlink()
            # 若重认后 check_new_risk 失败，必须拒绝
            self.now += 0.5
            self.engine.refresh_accounts()
            with patch.object(self.engine, 'check_new_risk', side_effect=ValueError('runtime_loss_limit')):
                captured_checks.append(('risk_fail', can_open()))
            raise ValueError('leverage_set_skipped')

        self.accounts.ensure_opening_leverage = fake_ensure
        self.engine.live = self.engine.executor.live = True
        payload = dict(
            id='lev-5s-refresh',
            strategy_version='shadow-v2',
            variant='conv-half',
            spread_tier='1–2%',
            liquidity='500-5k',
            fake_flag=False,
            symbol='BTCUSDT',
            opened_at=self.now,
            buy_market_key=legs[0].dump()['market'],
            sell_market_key=legs[1].dump()['market'],
        )
        self.assertIsNone(self.engine.ingest(payload))
        self.assertEqual(captured_checks, [
            ('before_recert', False),
            ('recertified', True),
            ('with_stop', False),
            ('risk_fail', False),
        ])


class MainLoopFastScanTests(unittest.TestCase):
    """验证 __main__.py ShadowAPI(limit=200, status='open') 参数与页内同步快扫/让权逻辑。"""

    def test_consume_triggers_fast_scans_local_skips_and_yields_on_heavy_or_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / 'exec.db')
            try:
                # 预写入已处理 ID 'seen-0'
                store.claim('seen-0', {'received_at': 1000.0})

                ingested = []
                mono_now = [100.0]

                class StubEngine:
                    last_ingest_yielded = False

                    def can_open(self):
                        return True

                    def ingest(self, row):
                        ingested.append(row['id'])
                        store.claim(row['id'], {'received_at': 1000.0})
                        # 'heavy-3' 模拟进入网络审查让权；'budget-5' 模拟耗时满 1.0s
                        if row['id'] == 'heavy-3':
                            self.last_ingest_yielded = True
                        else:
                            self.last_ingest_yielded = False
                        if row['id'] == 'budget-5':
                            mono_now[0] += 1.05
                        return None

                engine = StubEngine()
                rows = [
                    {'id': 'seen-0'},
                    {'id': 'local-1'},
                    {'id': 'local-2'},
                    {'id': 'heavy-3'},
                    {'id': 'local-4'},
                    {'id': 'budget-5'},
                    {'id': 'tail-6'},
                ]
                source = Mock()
                source.poll.side_effect = [rows, None, None]
                pending = deque()

                # 第 1 轮：跳过 seen-0，快扫 local-1、local-2，遇到 heavy-3 立即让权
                cli.consume_triggers(engine, store, source, pending, monotonic=lambda: mono_now[0])
                self.assertEqual(ingested, ['local-1', 'local-2', 'heavy-3'])
                self.assertEqual([r['id'] for r in pending], ['local-4', 'budget-5', 'tail-6'])

                # 第 2 轮：poll() 在 1s 冷却期内返回 None，继续消费 pending，在 budget-5 满 1s 时让权
                cli.consume_triggers(engine, store, source, pending, monotonic=lambda: mono_now[0])
                self.assertEqual(ingested, ['local-1', 'local-2', 'heavy-3', 'local-4', 'budget-5'])
                self.assertEqual([r['id'] for r in pending], ['tail-6'])

                # 第 3 轮：消费最后剩余的 tail-6
                cli.consume_triggers(engine, store, source, pending, monotonic=lambda: mono_now[0])
                self.assertEqual(ingested[-1], 'tail-6')
                self.assertEqual(len(pending), 0)
            finally:
                store.close()

    def test_cli_main_instantiates_shadow_api_with_limit_200_and_open_status(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'exec.db'
            config = {
                'CROSSEX_DB': str(path),
                'TAOLI_BASE_URL': 'http://127.0.0.1:8123',
                'TAOLI_API_TOKEN': 'tok-test',
            }
            fake_fcntl = types.SimpleNamespace(flock=lambda *a: None, LOCK_EX=1, LOCK_NB=2)
            engine = Mock()
            engine.can_open.return_value = False

            def stop_loop():
                with Store(path) as writer:
                    writer.set_meta('state', 'HALTED')

            engine.tick.side_effect = stop_loop
            with (patch.dict(sys.modules, {'fcntl': fake_fcntl}),
                  patch.object(cli, 'load_env', return_value=config),
                  patch.object(cli, 'Engine', return_value=engine),
                  patch.object(cli, 'MarketData'),
                  patch.object(cli, 'Accounts'),
                  patch.object(cli, 'ShadowAPI') as shadow_cls,
                  patch.object(cli, 'start_api', return_value=None),
                  patch.object(cli.signal, 'signal'),
                  patch.object(cli.time, 'sleep'),
                  patch.object(cli, 'emit')):
                self.assertEqual(cli.main(['run', '--env-file', 'unused']), 0)
                shadow_cls.assert_called_once_with(
                    'http://127.0.0.1:8123', 'tok-test', limit=200, status='open', poll_interval=0.25
                )
                engine.reconcile_if_refresh_pending.assert_called_once()

    def test_shadow_api_poll_interval_cadence_and_validation(self):
        from tools.fill_sim.network import ShadowAPI
        now = [100.0]
        calls = []
        api = ShadowAPI('http://127.0.0.1:8123', 'tok',
                        transport=lambda url, **kw: (calls.append(url), [])[1],
                        clock=lambda: now[0], limit=200, status='open', poll_interval=0.25)
        self.assertEqual(api.poll(), [])
        now[0] += 0.20
        self.assertIsNone(api.poll())
        now[0] += 0.05
        self.assertEqual(api.poll(), [])
        self.assertEqual(len(calls), 2)
        for bad in (0, -0.5, 0.05, 61, True, float('nan'), '0.25'):
            with self.assertRaisesRegex(ValueError, '^invalid_shadow_query$'):
                ShadowAPI('http://127.0.0.1:8123', poll_interval=bad)

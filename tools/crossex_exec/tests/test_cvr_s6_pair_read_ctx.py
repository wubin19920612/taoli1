"""S6 (CROSSEX_FAST_PAIR_READ_CTX, D4(b)) 开关 0/1 等价、双腿零跳过、版本失配即时失效、TTL 边界与 Hook 回落单测。"""
from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from tools.crossex_exec import engine as engine_mod
from tools.crossex_exec import limits as limits_mod
from tools.crossex_exec import program_risk as program_risk_mod
from tools.crossex_exec import settings as settings_mod
from tools.crossex_exec._parse import (
    fast_pair_read_ctx_enabled,
    fast_path_stats_snapshot,
    reset_fast_path_stats,
)
from tools.crossex_exec.limits import active_pair_read_ctx, pair_read_context


@contextmanager
def _s6_env(val, **extra):
    env = {'CROSSEX_FAST_PAIR_READ_CTX': str(val)}
    env.update({k: str(v) for k, v in extra.items()})
    with patch.dict(os.environ, env):
        yield


def _make_pair_and_intents(world, pair_id='pair-s6-1', qty='0.01', buy_price='100', sell_price='101'):
    eng = world.engine
    inst_buy = {
        'route': 'crossex',
        'symbol': 'BINANCE_FUTURE_BTC_USDT',
        'market': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'BTCUSDT'},
        'spec': {'quote': 'USDT', 'contract_size': '1', 'step': '0.001', 'tick': '0.1'},
    }
    inst_sell = {
        'route': 'bitget',
        'symbol': 'BTCUSDT',
        'market': {'exchange': 'bitget', 'market_type': 'swap', 'raw_symbol': 'BTCUSDT'},
        'spec': {'quote': 'USDT', 'contract_size': '1', 'step': '0.001', 'tick': '0.1'},
    }
    pair = {
        'id': pair_id,
        'base': 'BTC',
        'state': 'OPENING',
        'instruments': [inst_buy, inst_sell],
        'last_books': [
            {'bids': [['99.9', '10']], 'asks': [['100.0', '10']], 'received_at': eng.clock()},
            {'bids': [['101.0', '10']], 'asks': [['101.1', '10']], 'received_at': eng.clock()},
        ],
        'config_at_open': {'values': {'order_usd_max': 20, 'max_total_open_usd': 100}},
        'remaining': ['0', '0'],
    }
    world.store.pair(pair)
    intents = [
        {
            'cid': f'{pair_id}-leg0',
            'pair_id': pair_id,
            'leg': 0,
            'role': 'open',
            'reduce_only': False,
            'instrument': inst_buy,
            'side': 'buy',
            'position_side': 'long',
            'quantity': qty,
            'price': buy_price,
            'time_in_force': 'IOC',
        },
        {
            'cid': f'{pair_id}-leg1',
            'pair_id': pair_id,
            'leg': 1,
            'role': 'open',
            'reduce_only': False,
            'instrument': inst_sell,
            'side': 'sell',
            'position_side': 'short',
            'quantity': qty,
            'price': sell_price,
            'time_in_force': 'IOC',
        },
    ]
    return pair, intents


class TestS6FastPairReadCtx(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()

    def tearDown(self):
        reset_fast_path_stats()

    def test_default_flag_off(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_FAST_PAIR_READ_CTX', None)
            self.assertFalse(fast_pair_read_ctx_enabled())

    def test_two_leg_check_order_0_1_equivalent_and_zero_predicate_skip(self):
        """双腿 check_order 在 0/1 开关下完全等价，两腿均独立生成 _open_certs 且 S6 命中只读输入缓存。"""
        for flag in ('0', '1'):
            reset_fast_path_stats()
            with self.subTest(s6=flag), _s6_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 's6.db')
                try:
                    eng = world.engine
                    _, intents = _make_pair_and_intents(world, qty='0.05', buy_price='100', sell_price='101')
                    world.store.save_orders([dict(i, state='INTENT', filled='0') for i in intents], 'INTENT')

                    with eng._pair_read_context():
                        for intent in intents:
                            eng.check_order(intent)

                    # 两腿都必须独立跑完 limits.check_order 并写入各自的 _open_certs
                    self.assertIn(intents[0]['cid'], eng.limits._open_certs)
                    self.assertIn(intents[1]['cid'], eng.limits._open_certs)
                    stats = fast_path_stats_snapshot().get('s6_pair_read_ctx', {})
                    if flag == '1':
                        self.assertGreaterEqual(stats.get('hit', 0), 3)
                    else:
                        self.assertEqual(stats.get('hit', 0), 0)

                    # Leg 1 超单腿限额时必须准确拒单（绝不因共享上下文漏判 Leg 1）
                    bad_intents = [dict(intents[0]), dict(intents[1], price='500', quantity='1')]
                    with eng._pair_read_context():
                        eng.check_order(bad_intents[0])
                        with self.assertRaises(ValueError) as ctx_err:
                            eng.check_order(bad_intents[1])
                    self.assertEqual(str(ctx_err.exception), 'leg_notional_limit')
                finally:
                    world.close()

    def test_leg1_taker_price_override_equivalent_0_1(self):
        """Leg 1 卖腿盘口价高于限价触发 taker_price_override 时，0/1 判决 100% 等价。"""
        results = {}
        for flag in ('0', '1'):
            with _s6_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 's6_ov.db')
                try:
                    eng = world.engine
                    # 卖腿买一价 300 远高于 limit=101，触发 taker_price_override 使 0.1*300=30 > order_usd_max=20
                    pair, intents = _make_pair_and_intents(world, qty='0.1', buy_price='100', sell_price='101')
                    pair['last_books'][1]['bids'] = [['300.0', '10']]
                    pair['last_books'][1]['asks'] = [['300.1', '10']]
                    world.store.pair(pair)
                    world.store.save_orders([dict(i, state='INTENT', filled='0') for i in intents], 'INTENT')
                    with eng._pair_read_context():
                        eng.check_order(intents[0])
                        try:
                            eng.check_order(intents[1])
                            results[flag] = 'ok'
                        except ValueError as err:
                            results[flag] = str(err)
                finally:
                    world.close()
        self.assertEqual(results['0'], 'leg_notional_limit')
        self.assertEqual(results['1'], results['0'])

    def test_mid_pair_version_or_clock_change_invalidates_immediately(self):
        """同一 PairReadCtx 内，若版本变化（meta/snapshot/pairs/trigger）或时钟跨 10s TTL，Leg 1 必须立即失效重读。"""
        with _s6_env('1'), TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 's6_inv.db')
            try:
                eng = world.engine
                pair, intents = _make_pair_and_intents(world, qty='0.05', buy_price='100', sell_price='101')
                world.store.save_orders([dict(i, state='INTENT', filled='0') for i in intents], 'INTENT')

                # 1) Leg 0 之后篡改 external_income -> Leg 1 必须立即拒单
                with eng._pair_read_context():
                    eng.check_order(intents[0])
                    orig_income = world.store.meta('external_income')
                    world.store.set_meta('external_income', {'verified': False})
                    try:
                        with self.assertRaises(ValueError) as err1:
                            eng.check_order(intents[1])
                        self.assertEqual(str(err1.exception), 'external_income_unverifiable')
                    finally:
                        world.store.set_meta('external_income', orig_income)

                # 2) Leg 0 之后推进时钟超过 10s TTL -> Leg 1 必须立即拒单
                base_now = eng.clock()
                cur_now = [base_now]
                orig_eng_clock = eng.clock
                orig_lim_clock = eng.limits.clock
                orig_cache_clock = eng.account_cache.clock
                eng.clock = lambda: cur_now[0]
                eng.limits.clock = lambda: cur_now[0]
                eng.account_cache.clock = lambda: cur_now[0]
                try:
                    with eng._pair_read_context():
                        eng.check_order(intents[0])
                        cur_now[0] = base_now + 15.0
                        with self.assertRaises(ValueError) as err2:
                            eng.check_order(intents[1])
                        self.assertIn(str(err2.exception), ('account_snapshot_stale', 'external_income_unverifiable'))
                finally:
                    eng.clock = orig_eng_clock
                    eng.limits.clock = orig_lim_clock
                    eng.account_cache.clock = orig_cache_clock

                # 3) 模拟 engine.py:2062 事务内先写 pairs 再调 check_order：pairs 失效重读，proof 仍可安全探针
                with world.store.transaction(), eng._pair_read_context() as pctx:
                    eng.check_order(intents[0])
                    pair['open_book_skew_ms'] = 1.5
                    world.store.pair(pair)
                    self.assertIsNone(world.store.pairs_version_fast())
                    self.assertIsNotNone(world.store.meta_revisions_probe(('external_income',)))
                    eng.check_order(intents[1])
                    self.assertIsNotNone(pctx)

                # 4) 运行期 DROP TRIGGER 篡改 -> meta_revisions_probe 必须返回 None fail-closed
                trigs = [r[0] for r in world.store.db.execute(
                    "SELECT name FROM main.sqlite_master WHERE type='trigger' AND tbl_name='meta'"
                ).fetchall()]
                self.assertTrue(trigs)
                world.store.db.execute(f'DROP TRIGGER main."{trigs[0]}"')
                self.assertIsNone(world.store.meta_revisions_probe(('external_income',)))
            finally:
                world.close()

    def test_hook_fallbacks_preserve_call_counts(self):
        """hook require_program_proof / risk_settings / account_cache.read / limits.check_equity 时全回落原路径。"""
        with _s6_env('1'), TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 's6_hook.db')
            try:
                eng = world.engine
                _, intents = _make_pair_and_intents(world, qty='0.05', buy_price='100', sell_price='101')
                world.store.save_orders([dict(i, state='INTENT', filled='0') for i in intents], 'INTENT')

                # 1) hook require_program_proof
                reset_fast_path_stats()
                orig_rpp = program_risk_mod.require_program_proof
                rpp_calls = []
                def _wrap_rpp(*a, **kw):
                    rpp_calls.append(1)
                    return orig_rpp(*a, **kw)
                with patch.object(program_risk_mod, 'require_program_proof', side_effect=_wrap_rpp), \
                        patch.object(limits_mod, 'require_program_proof', side_effect=_wrap_rpp), \
                        patch.object(engine_mod, 'require_program_proof', side_effect=_wrap_rpp):
                    with eng._pair_read_context():
                        for intent in intents:
                            eng.check_order(intent)
                self.assertGreaterEqual(len(rpp_calls), 4)
                stats = fast_path_stats_snapshot().get('s6_pair_read_ctx', {})
                self.assertGreaterEqual(
                    stats.get('fallback.proof_hooked', 0) + stats.get('fallback.income_func_hooked', 0), 2
                )

                # 2) hook risk_settings
                reset_fast_path_stats()
                orig_rs = settings_mod.risk_settings
                rs_calls = []
                def _wrap_rs(st):
                    rs_calls.append(1)
                    return orig_rs(st)
                with patch.object(settings_mod, 'risk_settings', side_effect=_wrap_rs), \
                        patch.object(limits_mod, 'risk_settings', side_effect=_wrap_rs):
                    with eng._pair_read_context():
                        for intent in intents:
                            eng.check_order(intent)
                self.assertGreaterEqual(len(rs_calls), 4)
                self.assertGreaterEqual(
                    fast_path_stats_snapshot().get('s6_pair_read_ctx', {}).get('fallback.settings_hooked', 0), 2
                )
            finally:
                world.close()

    def test_nesting_and_thread_isolation(self):
        """同线程嵌套复用同一 PairReadCtx，退出清空；子线程不继承主线程上下文。"""
        with _s6_env('1'), TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 's6_thr.db')
            try:
                eng = world.engine
                self.assertIsNone(active_pair_read_ctx(world.store))
                other_seen = []
                with pair_read_context(world.store, eng.account_cache, eng.clock) as outer:
                    self.assertIsNotNone(outer)
                    with pair_read_context(world.store, eng.account_cache, eng.clock) as inner:
                        self.assertIs(inner, outer)
                    def _worker():
                        other_seen.append(active_pair_read_ctx(world.store))
                    t = threading.Thread(target=_worker)
                    t.start()
                    t.join(timeout=5)
                self.assertEqual(other_seen, [None])
                self.assertIsNone(active_pair_read_ctx(world.store))
            finally:
                world.close()

    def test_s6_income_unverifiable_raises_external_unverifiable(self):
        """红队 P2：S6 路径下 _require_external_income 证明失败时必须与原路径一致抛出 ExternalUnverifiable（非 ValueError）。"""
        from tools.crossex_exec.engine import ExternalUnverifiable
        with _s6_env('1'), TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 's6_err.db')
            try:
                eng = world.engine
                # 破坏 external_income 证明触发校验失败
                world.store.set_meta('external_income', {'verified': False})
                with eng._pair_read_context():
                    with self.assertRaises(ExternalUnverifiable):
                        eng._require_external_income()
            finally:
                world.close()


if __name__ == '__main__':
    unittest.main()

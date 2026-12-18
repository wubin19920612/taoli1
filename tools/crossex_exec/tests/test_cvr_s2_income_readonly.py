"""S2 (CROSSEX_FAST_INCOME_READONLY) 开关 0/1 等价、零深拷贝、split 指针命中与 hook 回落单测。"""
from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from test_maker_prewal_release import VenueTape, reserve
from tools.crossex_exec import engine as engine_mod
from tools.crossex_exec import ownership as ownership_mod
from tools.crossex_exec._parse import (
    FrozenDict,
    fast_income_readonly_enabled,
    fast_path_stats_snapshot,
    reset_fast_path_stats,
)
from tools.crossex_exec.background import SnapshotCache, latest_published
from tools.crossex_exec.external import ExternalUnverifiable
from tools.fill_sim.core import Book, dec
from dataclasses import replace


@contextmanager
def _s2_env(val):
    with patch.dict(os.environ, {'CROSSEX_FAST_INCOME_READONLY': str(val)}):
        yield


class TestS2FastIncomeReadonly(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()

    def tearDown(self):
        reset_fast_path_stats()

    def test_default_disabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_FAST_INCOME_READONLY', None)
            self.assertFalse(fast_income_readonly_enabled())

    def test_require_external_income_switch_0_1_and_split_pointer_hit(self):
        for flag in ('0', '1'):
            reset_fast_path_stats()
            with self.subTest(s2=flag), _s2_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 's2.db')
                try:
                    eng = world.engine
                    # 确保发布冻结快照并进入稳态
                    pub = latest_published(world.store)
                    self.assertIsInstance(pub, FrozenDict)
                    # 首调预热 _SPLIT_VERIFIED_CACHE
                    eng.require_external_income()
                    verify_calls = []
                    orig_verify = ownership_mod._verify_split_inputs
                    def spy_verify(*a, **kw):
                        verify_calls.append(1)
                        return orig_verify(*a, **kw)
                    with patch.object(ownership_mod, '_verify_split_inputs', side_effect=spy_verify):
                        eng.require_external_income()
                        eng.require_external_income()
                    if flag == '1':
                        # 指针绑定 latest_published(store) is snapshot 命中 _SPLIT_VERIFIED_CACHE，零重验
                        self.assertEqual(len(verify_calls), 0)
                        self.assertGreaterEqual(fast_path_stats_snapshot()['s2_income_ro']['hit'], 3)
                    else:
                        # flag='0' 走 account_cache.read() 深拷贝，指针失配，每次重验
                        self.assertEqual(len(verify_calls), 2)
                finally:
                    world.close()

    def test_require_external_income_rejection_identical_on_tampered_proof(self):
        for flag in ('0', '1'):
            with self.subTest(s2=flag), _s2_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 's2_rej.db')
                try:
                    world.store.set_meta('external_income', {'verified': False})
                    with self.assertRaises(ExternalUnverifiable):
                        world.engine.require_external_income()
                finally:
                    world.close()

    def test_maker_open_certified_proof_anchor_detached_plain_dict(self):
        for flag in ('0', '1'):
            reset_fast_path_stats()
            with self.subTest(s2=flag), _s2_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 's2_maker.db')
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
                    anchor = pair['certified_proof_anchor']
                    self.assertIs(type(anchor), dict)
                    self.assertNotIsInstance(anchor, FrozenDict)
                    # 必须是可写独立副本
                    anchor['_test_mut'] = 1
                    self.assertEqual(anchor['_test_mut'], 1)
                    if flag == '1':
                        self.assertGreaterEqual(fast_path_stats_snapshot()['s2_income_ro']['hit'], 1)
                finally:
                    world.close()

    def test_hooks_fall_back_safely(self):
        with _s2_env('1'), TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 's2_hooks.db')
            try:
                eng = world.engine
                # 1) 实例级 hook account_cache.read
                read_calls = []
                orig_read = eng.account_cache.read
                eng.account_cache.read = lambda: (read_calls.append(1), orig_read())[1]
                reset_fast_path_stats()
                eng.require_external_income()
                self.assertEqual(len(read_calls), 1)
                self.assertGreaterEqual(fast_path_stats_snapshot()['s2_income_ro'].get('fallback.cache_hooked', 0), 1)
                del eng.account_cache.read

                # 2) 模块符号级 hook require_program_proof
                proof_calls = []
                orig_proof = engine_mod.require_program_proof
                def spy_proof(*a, **kw):
                    proof_calls.append(kw)
                    return orig_proof(*a, **kw)
                reset_fast_path_stats()
                with patch.object(engine_mod, 'require_program_proof', side_effect=spy_proof):
                    eng.require_external_income()
                self.assertEqual(len(proof_calls), 1)
                self.assertNotIn('readonly', proof_calls[0])
                self.assertGreaterEqual(fast_path_stats_snapshot()['s2_income_ro'].get('fallback.func_hooked', 0), 1)
            finally:
                world.close()


if __name__ == '__main__':
    unittest.main()

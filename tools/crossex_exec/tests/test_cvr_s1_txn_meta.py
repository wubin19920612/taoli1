"""S1 (CROSSEX_FAST_TXN_META_READONLY) 开关 0/1 等价、对抗与 hook 回落单测。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.crossex_exec import storage as storage_mod
from tools.crossex_exec._parse import (
    FrozenDict,
    fast_path_stats_snapshot,
    fast_txn_meta_readonly_enabled,
    reset_fast_path_stats,
)
from tools.crossex_exec.storage import Store


@contextmanager
def _s1_env(val):
    with patch.dict(os.environ, {'CROSSEX_FAST_TXN_META_READONLY': str(val)}):
        yield


class TestS1FastTxnMetaReadonly(unittest.TestCase):
    def setUp(self):
        reset_fast_path_stats()

    def tearDown(self):
        reset_fast_path_stats()

    def test_default_disabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_FAST_TXN_META_READONLY', None)
            self.assertFalse(fast_txn_meta_readonly_enabled())

    def test_global_frozen_hit_in_clean_prewrite_and_after_trusted_pair_write(self):
        payload = {'revision': 42, 'rows': {f'k{i}': i for i in range(50)}}
        for flag in ('0', '1'):
            reset_fast_path_stats()
            with self.subTest(s1=flag), _s1_env(flag), Store(':memory:') as store:
                store.set_meta('program_funding_ownership', payload)
                # 事务外预热 _ro_frozen_cache
                warm = store.meta_readonly('program_funding_ownership')
                self.assertIsInstance(warm, FrozenDict)
                self.assertEqual(warm['revision'], 42)

                freeze_calls = []
                orig_freeze = storage_mod.freeze_json_strict
                def spy_freeze(v):
                    freeze_calls.append(1)
                    return orig_freeze(v)

                with patch.object(storage_mod, 'freeze_json_strict', side_effect=spy_freeze):
                    with store.transaction():
                        # 1) clean_prewrite 阶段（如 Maker prewrite_checks）
                        v1 = store.meta_readonly('program_funding_ownership')
                        v2 = store.meta_readonly('program_funding_ownership')
                        # 2) 先写 pairs 再读（兼容 IOC engine.py:2058）
                        store.pair({'id': 'p-1', 'base': 'BTC', 'state': 'OPENING'})
                        v3 = store.meta_readonly('program_funding_ownership')
                self.assertEqual(dict(v1), payload)
                self.assertEqual(dict(v2), payload)
                self.assertEqual(dict(v3), payload)
                if flag == '1':
                    self.assertIs(v1, warm)
                    self.assertIs(v2, warm)
                    self.assertIs(v3, warm)
                    self.assertEqual(len(freeze_calls), 0)
                    self.assertGreaterEqual(fast_path_stats_snapshot()['s1_txn_meta']['hit'], 3)
                else:
                    self.assertEqual(len(freeze_calls), 3)

    def test_txn_private_memo_never_backfills_global_cache_and_clears_on_exit(self):
        payload = {'revision': 7, 'items': [1, 2, 3]}
        with _s1_env('1'), Store(':memory:') as store:
            store.set_meta('program_funding_ownership', payload)
            # 刻意不预热全局 _ro_frozen_cache
            self.assertEqual(len(store._ro_frozen_cache), 0)
            with store.transaction():
                v1 = store.meta_readonly('program_funding_ownership')
                self.assertEqual(len(store._ro_frozen_cache), 0)
                with patch.object(storage_mod, 'freeze_json_strict', side_effect=AssertionError('must_not_refreeze')):
                    v2 = store.meta_readonly('program_funding_ownership')
                self.assertIs(v1, v2)
                self.assertEqual(len(store._ro_frozen_cache), 0)
            self.assertEqual(len(store._txn_ro_frozen_memo), 0)
            self.assertEqual(len(store._ro_frozen_cache), 0)

    def test_set_meta_in_txn_and_savepoint_rollback_stay_consistent(self):
        for flag in ('0', '1'):
            with self.subTest(s1=flag), _s1_env(flag), Store(':memory:') as store:
                store.set_meta('k1', {'v': 1})
                store.set_meta('k2', {'v': 10})
                _ = store.meta_readonly('k1')
                _ = store.meta_readonly('k2')
                with store.transaction():
                    self.assertEqual(store.meta_readonly('k1')['v'], 1)
                    store.db.execute('SAVEPOINT sp1')
                    store.set_meta('k1', {'v': 2})
                    self.assertEqual(store.meta_readonly('k1')['v'], 2)
                    # 未改动的 k2 仍等价读取
                    self.assertEqual(store.meta_readonly('k2')['v'], 10)
                    store.db.execute('ROLLBACK TO sp1')
                    # k1 已标脏，回滚 SAVEPOINT 后必须读回 1（绝不读脏 memo）
                    self.assertEqual(store.meta_readonly('k1')['v'], 1)
                    store.db.execute('RELEASE sp1')

    def test_untrusted_raw_sql_write_inside_txn_falls_back(self):
        with _s1_env('1'), Store(':memory:') as store:
            store.set_meta('k1', {'v': 1})
            _ = store.meta_readonly('k1')
            with store.transaction():
                self.assertEqual(store.meta_readonly('k1')['v'], 1)
                store.db.execute("UPDATE main.meta SET value=? WHERE key='k1'", (json.dumps({'v': 99}),))
                self.assertEqual(store.meta_readonly('k1')['v'], 99)
                self.assertGreaterEqual(
                    fast_path_stats_snapshot()['s1_txn_meta'].get('fallback.untrusted_txn_write', 0), 1
                )

    def test_cross_connection_data_version_tear_falls_back(self):
        with _s1_env('1'), TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 's1_dv.db'
            with Store(db_path) as s1, Store(db_path) as s2:
                s1.set_meta('k1', {'v': 1})
                warm = s1.meta_readonly('k1')
                self.assertEqual(warm['v'], 1)
                # 外部连接修改 k1（推进 data_version）
                s2.set_meta('k1', {'v': 2})
                with s1.transaction():
                    got = s1.meta_readonly('k1')
                    self.assertEqual(got['v'], 2)
                    self.assertIsNot(got, warm)

    def test_trigger_tampering_and_temp_shadow_fall_back(self):
        for sql in (
            'DROP TRIGGER meta_update',
            "CREATE TEMP TRIGGER evil_meta AFTER INSERT ON meta BEGIN SELECT 1; END",
            "CREATE TEMP TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        ):
            reset_fast_path_stats()
            with self.subTest(sql=sql), _s1_env('1'), Store(':memory:') as store:
                store.set_meta('k1', {'v': 1})
                _ = store.meta_readonly('k1')
                with store.transaction():
                    store.db.execute(sql)
                    if 'TEMP TABLE meta' in sql:
                        store.db.execute("INSERT INTO temp.meta VALUES ('k1', '{\"v\": 777}')")
                        got = store.meta_readonly('k1')
                        self.assertEqual(got['v'], 777)
                    else:
                        store.db.execute("UPDATE main.meta SET value='{\"v\": 88}' WHERE key='k1'")
                        got = store.meta_readonly('k1')
                        self.assertEqual(got['v'], 88)
                    stats = fast_path_stats_snapshot().get('s1_txn_meta', {})
                    self.assertTrue(
                        any(k.startswith('fallback.') for k in stats),
                        stats,
                    )

    def test_method_hooks_class_subclass_instance_fall_back(self):
        class SubStore(Store):
            def meta_readonly(self, key, default=None):
                return super().meta_readonly(key, default)

        # 子类覆写 meta_readonly
        reset_fast_path_stats()
        with _s1_env('1'), SubStore(':memory:') as sub:
            sub.set_meta('k1', {'v': 5})
            _ = sub.meta_readonly('k1')
            with sub.transaction():
                self.assertEqual(sub.meta_readonly('k1')['v'], 5)
            self.assertGreaterEqual(fast_path_stats_snapshot()['s1_txn_meta'].get('fallback.hooked', 0), 1)

        # 实例级 hook set_meta / _read_meta_revision / cached_meta
        for method_name in ('set_meta', 'cached_meta', '_read_meta_revision'):
            reset_fast_path_stats()
            with self.subTest(hook=method_name), _s1_env('1'), Store(':memory:') as store:
                store.set_meta('k1', {'v': 6})
                _ = store.meta_readonly('k1')
                orig = getattr(store, method_name)
                setattr(store, method_name, lambda *a, _o=orig, **kw: _o(*a, **kw))
                with store.transaction():
                    got = store._read_meta_revision('k1', None, None, copy_value=False)[1]
                    self.assertEqual(got['v'], 6)
                self.assertGreaterEqual(fast_path_stats_snapshot()['s1_txn_meta'].get('fallback.hooked', 0), 1)


if __name__ == '__main__':
    unittest.main()

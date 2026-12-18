import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock, patch

from tools.fill_sim.core import Book, Market, dec
from tools.crossex_exec._parse import send_latency_trim_enabled, stage1_perf_fast_path_enabled
from tools.crossex_exec.accounts import Accounts
from tools.crossex_exec.adapters import Bitget, CrossEx
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.baseline import BATCH_URLS
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.history import HistoryError
from tools.crossex_exec.policy import Instrument, Spec
from tools.crossex_exec.program_risk import _JOURNAL_FP_CACHE, journal_fingerprint
from tools.crossex_exec.storage import Store
from tools.crossex_exec.transport import APIError
from tools.crossex_exec.universe import Universe


NOW = 1797230000.0


def _sample_order(cid, *, state='TERMINAL', filled='1', pair_id='p-1', ex='binance', sym='BTCUSDT'):
    return {
        'cid': cid,
        'pair_id': pair_id,
        'leg': 0,
        'role': 'maker_open',
        'side': 'buy',
        'position_side': 'long',
        'quantity': '10',
        'price': '100',
        'filled': filled,
        'state': state,
        'reduce_only': False,
        'accounting_pending': state in ('INTENT', 'SENT', 'ACK', 'UNKNOWN'),
        'instrument': {
            'symbol': sym,
            'market': {'exchange': ex, 'market_type': 'future', 'raw_symbol': sym, 'key': f'{ex}|future|{sym}'},
        },
    }


def _sample_pair(pair_id, *, state='OPENING', trigger_id=None):
    p = {
        'id': pair_id,
        'base': 'TRUTH',
        'state': state,
        'entry_mode': 'maker_taker',
        'maker_phase': 'POST_SENT',
        'opened_at': NOW,
        'instruments': [
            {
                'symbol': 'TRUTHUSDT',
                'market': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'TRUTHUSDT', 'key': 'binance|future|TRUTHUSDT'},
            },
            {
                'symbol': 'TRUTHUSDT',
                'market': {'exchange': 'bybit', 'market_type': 'future', 'raw_symbol': 'TRUTHUSDT', 'key': 'bybit|future|TRUTHUSDT'},
            },
        ],
    }
    if trigger_id is not None:
        p['trigger_id'] = trigger_id
    return p


def _mk_inst(ex, base, *, quote='USDT', raw_symbol=None, category='crypto', rule_type=None):
    raw = raw_symbol or f'{base}{quote}'
    m = Market(ex, 'future', raw)
    s = Spec(base, quote, '1', '1', '5', '1', '1', '1000000')
    return Instrument(m, s, f'{ex.upper()}_FUTURE_{base}_{quote}', '0.01', category=category, rule_type=rule_type)


class Wave67HotpathCachesTest(unittest.TestCase):
    def setUp(self):
        _JOURNAL_FP_CACHE.clear()

    def tearDown(self):
        _JOURNAL_FP_CACHE.clear()

    def test_67a_all_trusted_store_writes_preserve_ro_orders_and_fp_caches(self):
        with tempfile.TemporaryDirectory() as td, Store(Path(td) / 'w67a.db') as store:
            store.set_meta('external_catalog', {'at': NOW, 'rules': [{'symbol': 'BTCUSDT', 'tag': ''}]})
            store.set_meta('mapping', {'at': NOW, 'instruments': {}})
            store.save_order(_sample_order('ord-1', state='TERMINAL', filled='2', pair_id='p-0'), 'TERMINAL')

            # 预热三大缓存：_ro_cache (external_catalog/mapping), _non_excluded_orders_cache, _JOURNAL_FP_CACHE
            _ = store.external_catalog_index()
            _ = store.mapping_snapshot()
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            fp0 = journal_fingerprint(store)
            v0 = store.journal_fp_version()
            ep0 = store._orders_rev_epoch
            self.assertIsNotNone(store._non_excluded_orders_cache)
            self.assertIn(('external_catalog', next(k[1] for k in store._ro_cache if k[0] == 'external_catalog')), store._ro_cache)
            self.assertIn(('mapping', next(k[1] for k in store._ro_cache if k[0] == 'mapping')), store._ro_cache)
            self.assertEqual(store._accounted_total_changes, store.db.total_changes)

            # 1) claim + mark_watching + complete_watch_open + skip (含 OPENING pair 放弃)
            self.assertTrue(store.claim('trig-1', {'received_at': NOW - 86400 * 10}))
            store.mark_watching('trig-1')
            store.complete_watch_open('trig-1', 'pair-w1')
            self.assertTrue(store.claim('trig-2', {'received_at': NOW - 86400 * 10, 'pair_id': 'pair-skip'}))
            store.pair(_sample_pair('pair-skip', state='OPENING', trigger_id='trig-2'))
            store.skip('trig-2', 'book_stale')
            self.assertTrue(store.claim('trig-old', {'received_at': NOW - 86400 * 10}))
            store.skip('trig-old', 'book_stale')

            # 2) manual_open_requests (insert + cas)
            req = {
                'request_id': 'a' * 32,
                'body_sha256': 'b' * 64,
                'preflight_id': 'pf-1',
                'quote_hash': 'qh-1',
                'pair_id': 'pair-man-1',
                'actor_scope_hash': 'as-1',
                'session_binding_hash': 'sb-1',
                'boot_id': 'boot-1',
                'state': 'ACCEPTED',
                'plan': {'base': 'BTC'},
                'reason': 'manual test',
                'created_ms': int(NOW * 1000),
                'accepted_ms': int(NOW * 1000),
                'start_deadline_ms': int((NOW + 60) * 1000),
                'updated_ms': int(NOW * 1000),
            }
            store.insert_manual_open_request(req)
            self.assertTrue(store.cas_manual_open_request('a' * 32, 0, state='DONE', updated_ms=int(NOW * 1000) + 1))

            # 3) baseline_samples 写入 + prune_expired_baseline_samples + save_baseline_states + prune_baseline_states
            old_ts = NOW - 50000.0
            store.add_baseline_samples(
                [('BTC|binance|bybit', int(old_ts // 30), old_ts, '5'),
                 ('BTC|binance|bybit', int(NOW // 30), NOW, '6')],
                NOW,
                prune=False,
            )
            pruned = store.prune_expired_baseline_samples(NOW)
            self.assertEqual(pruned, 1)
            store.save_baseline_states([{
                'key': 'OLDCOIN|binance|bybit',
                'baseline_bps': '1', 'mad_bps': '1', 'count': 10,
                'first_at': NOW - 1000, 'latest_at': NOW,
                'ready': True, 'blocked': False, 'checked_at': NOW, 'at': NOW,
            }])
            store.prune_baseline_states({'BTC'})

            # 4) prune_old_history（events + triggers + pair_trigger_audit_dirty 同步）
            store.pair(_sample_pair('pair-dup-trig', state='CLOSED', trigger_id='trig-keep'))
            with store.transaction():
                with store._trusted_write_locked():
                    store.db.execute(
                        "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                        (NOW - 86400 * 10, None, 'SKIP', '{}'),
                    )
            pe, pt = store.prune_old_history(NOW, retention_days=7, max_batches=4)
            self.assertGreaterEqual(pe, 1)
            self.assertGreaterEqual(pt, 1)

            # 全部常规写操作完成后：total_changes 精确归账、epoch 未推进、三大缓存 100% 存活！
            self.assertEqual(store._accounted_total_changes, store.db.total_changes)
            self.assertEqual(store.journal_fp_version(), v0)
            self.assertEqual(store._orders_rev_epoch, ep0)
            self.assertIsNotNone(store._non_excluded_orders_cache)
            self.assertTrue(any(k[0] == 'external_catalog' for k in store._ro_cache))
            self.assertTrue(any(k[0] == 'mapping' for k in store._ro_cache))

            # 验证读取 external_catalog_index / mapping_snapshot / journal_fingerprint 均零全表重解析
            sql_log = []
            store.db.set_trace_callback(sql_log.append)
            try:
                _ = store.external_catalog_index()
                _ = store.mapping_snapshot()
                self.assertEqual(journal_fingerprint(store), fp0)
            finally:
                store.db.set_trace_callback(None)
            self.assertEqual([s for s in sql_log if 'FROM main.meta WHERE' in s or 'FROM meta WHERE' in s or 'FROM main.orders' in s], [])

    def test_67a_cross_table_rogue_triggers_fail_closed(self):
        with tempfile.TemporaryDirectory() as td, Store(Path(td) / 'w67a_trig.db') as store:
            store.save_order(_sample_order('base-1', state='TERMINAL', filled='1', pair_id='p-0'), 'TERMINAL')
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            fp0 = journal_fingerprint(store)
            v0 = store.journal_fp_version()
            self.assertIsNotNone(v0)

            # 1) main 库跨表恶意触发器（events -> orders）：必须立即被 _orders_triggers_intact_locked 阻断
            store.db.execute(
                """CREATE TRIGGER rogue_ev_orders AFTER INSERT ON events BEGIN
                       INSERT OR REPLACE INTO orders VALUES (
                           'rogue-1', '{"cid":"rogue-1","state":"TERMINAL","filled":"9","reduce_only":false}'
                       );
                   END"""
            )
            try:
                self.assertIsNone(store.journal_fp_version())
                self.assertIsNone(store._non_excluded_orders_cache)
                store.event('SKIP', {'reason': 'side_effect'})
                fp1 = journal_fingerprint(store)
                self.assertNotEqual(fp1, fp0)
            finally:
                store.db.execute('DROP TRIGGER IF EXISTS rogue_ev_orders')
            self.assertEqual(journal_fingerprint(store), fp1)
            v_after = store.journal_fp_version()
            self.assertIsNotNone(v_after)
            self.assertNotEqual(v_after, v0)

            # 2) TEMP 跨表恶意触发器（triggers -> orders）：必须立即阻断
            store.db.execute(
                """CREATE TEMP TRIGGER rogue_temp_trig AFTER INSERT ON triggers BEGIN
                       UPDATE orders SET value = json_set(value, '$.filled', '42') WHERE cid='base-1';
                   END"""
            )
            try:
                self.assertIsNone(store.journal_fp_version())
                self.assertTrue(store.claim('trig-x', {'received_at': NOW}))
                fp2 = journal_fingerprint(store)
                self.assertNotEqual(fp2, fp1)
            finally:
                store.db.execute('DROP TRIGGER IF EXISTS temp.rogue_temp_trig')
            self.assertEqual(journal_fingerprint(store), fp2)

            # 3) 篡改 pairs_insert 触发器 SQL 企图暗改 orders：必须被 _EXPECTED_PAIRS_TRIGGER_SQL 精确捕获
            store.db.execute('DROP TRIGGER pairs_insert')
            store.db.execute(
                """CREATE TRIGGER pairs_insert AFTER INSERT ON pairs BEGIN
                       INSERT INTO table_revision(name,rev) VALUES ('pairs',1)
                       ON CONFLICT(name) DO UPDATE SET rev=rev+1;
                       UPDATE orders SET value = json_set(value, '$.filled', '99') WHERE cid='base-1';
                   END"""
            )
            self.assertIsNone(store.journal_fp_version())
            store.pair(_sample_pair('p-tamper'))
            self.assertNotEqual(journal_fingerprint(store), fp2)

    def test_67b_nested_intent_commit_and_sent_preserve_caches_at_tokyo_scale(self):
        with tempfile.TemporaryDirectory() as td, Store(Path(td) / 'w67b.db') as store:
            store.set_meta('external_catalog', {'at': NOW, 'rules': [{'symbol': 'TRUTHUSDT', 'tag': ''}]})
            store.set_meta('mapping', {'at': NOW, 'instruments': {}})
            # 模拟东京现网规模：440 非排除终态单 + 490 UNSENT 单
            with store.transaction():
                for idx in range(440):
                    store.save_order(_sample_order(f't-{idx:04d}', state='TERMINAL', filled='1', pair_id=f'p-{idx:04d}'))
                for idx in range(490):
                    store.save_order(_sample_order(f'u-{idx:04d}', state='UNSENT', filled='0', pair_id=f'pu-{idx:04d}'))

            # 预热
            _ = store.external_catalog_index()
            _ = store.mapping_snapshot()
            rows0 = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            self.assertEqual(len(rows0), 440)
            fp0 = journal_fingerprint(store)
            v0 = store.journal_fp_version()
            ep0 = store._orders_rev_epoch
            self.assertIsNotNone(store._non_excluded_orders_cache)
            self.assertTrue(store.claim('watch-trig-1', {'received_at': NOW}))
            store.mark_watching('watch-trig-1')

            # 精确模拟 Maker intent_commit（嵌套 pair + save_order('INTENT') + complete_watch_open）
            intent = _sample_order('maker-hot-1', state='INTENT', filled='0', pair_id='pair-hot-1')
            with store.transaction():
                store.pair(_sample_pair('pair-hot-1', state='OPENING', trigger_id='watch-trig-1'))
                store.save_order(intent, 'INTENT')
                store.complete_watch_open('watch-trig-1', 'pair-hot-1')

            # 验证：epoch 未推进、fp_ver 未变、_non_excluded_orders_cache 原地 O(1) 含新 INTENT、_ro_cache 完好！
            self.assertEqual(store._orders_rev_epoch, ep0)
            self.assertEqual(store.journal_fp_version(), v0)
            self.assertIsNotNone(store._non_excluded_orders_cache)
            self.assertTrue(any(k[0] == 'external_catalog' for k in store._ro_cache))
            self.assertTrue(any(k[0] == 'mapping' for k in store._ro_cache))
            self.assertEqual(store._accounted_total_changes, store.db.total_changes)

            # 模拟 authorize：在普通读与 read_snapshot(in_ro_snap=True) 内均零全表 SQL 扫描！
            sql_log = []
            store.db.set_trace_callback(sql_log.append)
            try:
                t0 = time.perf_counter()
                rows1 = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
                fp1 = journal_fingerprint(store)
                with store.read_snapshot():
                    self.assertEqual(store.journal_fp_version(), v0)
                    fp1_snap = journal_fingerprint(store)
                _ = store.external_catalog_index()
                _ = store.mapping_snapshot()
                auth_ms = (time.perf_counter() - t0) * 1000.0
            finally:
                store.db.set_trace_callback(None)
            self.assertEqual(len(rows1), 441)
            self.assertEqual(rows1[-1]['cid'], 'maker-hot-1')
            self.assertEqual(rows1[-1]['state'], 'INTENT')
            self.assertEqual(fp1, fp0)
            self.assertEqual(fp1_snap, fp0)
            self.assertEqual([s for s in sql_log if 'FROM main.orders' in s or 'FROM main.meta WHERE' in s or 'FROM meta WHERE' in s], [])
            self.assertLess(auth_ms, 50.0)

            # 模拟 save_order('SENT') 独立提交 -> 缓存继续 O(1) 保活
            sent = dict(intent, state='SENT', sent_persisted_ms=NOW * 1000)
            store.save_order(sent, 'SENT')
            self.assertEqual(store._orders_rev_epoch, ep0)
            self.assertEqual(store.journal_fp_version(), v0)
            self.assertIsNotNone(store._non_excluded_orders_cache)
            rows2 = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            self.assertEqual(rows2[-1]['state'], 'SENT')
            self.assertEqual(journal_fingerprint(store), fp0)

            # 模拟成交 TERMINAL(filled=10)：fp_ver 必变、指纹必变，同时订单缓存仍 O(1) 原地更新
            filled_row = dict(sent, state='TERMINAL', filled='10', accounting_pending=False)
            store.save_order(filled_row, 'TERMINAL')
            self.assertNotEqual(store.journal_fp_version(), v0)
            self.assertNotEqual(journal_fingerprint(store), fp0)
            self.assertIsNotNone(store._non_excluded_orders_cache)
            rows3 = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            self.assertEqual(rows3[-1]['state'], 'TERMINAL')
            self.assertEqual(rows3[-1]['filled'], '10')

    def test_67b_adversarial_savepoint_double_save_noop_and_nested_exception(self):
        with tempfile.TemporaryDirectory() as td, Store(Path(td) / 'w67b_adv.db') as store:
            store.save_order(_sample_order('seed-1', state='TERMINAL', filled='1', pair_id='p-seed'), 'TERMINAL')

            # 1) SAVEPOINT + save_order('INTENT') + ROLLBACK TO + COMMIT：必须检测回滚并推进 epoch/清空缓存
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            v_before = store.journal_fp_version()
            ep_before = store._orders_rev_epoch
            with store.transaction():
                store.pair(_sample_pair('p-sp-1'))
                store.db.execute('SAVEPOINT sp1')
                store.save_order(_sample_order('sp-ord-1', state='INTENT', filled='0', pair_id='p-sp-1'), 'INTENT')
                store.db.execute('ROLLBACK TO sp1')
                store.db.execute('RELEASE sp1')
            self.assertIsNone(store._non_excluded_orders_cache)
            self.assertGreater(store._orders_rev_epoch, ep_before)
            self.assertNotEqual(store.journal_fp_version(), v_before)
            self.assertNotIn('sp-ord-1', {r['cid'] for r in store.iter_orders(exclude_states=('SHADOW', 'UNSENT'))})

            # 2) SAVEPOINT 回滚 A 再写 B（有成交）：必须失效且指纹反映 B
            fp_pre_b = journal_fingerprint(store)
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            with store.transaction():
                store.db.execute('SAVEPOINT sp2')
                store.save_order(_sample_order('sp-a', state='INTENT', filled='0', pair_id='p-a'), 'INTENT')
                store.db.execute('ROLLBACK TO sp2')
                store.db.execute('RELEASE sp2')
                store.save_order(_sample_order('sp-b', state='TERMINAL', filled='5', pair_id='p-b'), 'TERMINAL')
            self.assertIsNone(store._non_excluded_orders_cache)
            self.assertNotEqual(journal_fingerprint(store), fp_pre_b)
            cids = {r['cid'] for r in store.iter_orders(exclude_states=('SHADOW', 'UNSENT'))}
            self.assertNotIn('sp-a', cids)
            self.assertIn('sp-b', cids)

            # 3) 嵌套事务抛异常被外层吞掉并提交：必须立即污染失效
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            self.assertIsNotNone(store._non_excluded_orders_cache)
            with store.transaction():
                store.save_order(_sample_order('ok-1', state='INTENT', filled='0', pair_id='p-ok'), 'INTENT')
                try:
                    with store.transaction():
                        raise RuntimeError('inner_abort')
                except RuntimeError:
                    pass
            self.assertIsNone(store._non_excluded_orders_cache)

            # 4) 幂等同文本重放（prev_raw == encoded）：保守失效（避免 SAVEPOINT 伪造无变更通过回读）
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            self.assertIsNotNone(store._non_excluded_orders_cache)
            store.save_order(_sample_order('ok-1', state='INTENT', filled='0', pair_id='p-ok'), 'INTENT')
            self.assertIsNone(store._non_excluded_orders_cache)

            # 5) 批量 save_orders() 开关感知（TRIM=0 保持既有保守失效契约；TRIM=1 增量合入且等价冷重建）
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            self.assertIsNotNone(store._non_excluded_orders_cache)
            store.save_orders([_sample_order('batch-ord', state='INTENT', filled='0', pair_id='p-batch')])
            if send_latency_trim_enabled() and stage1_perf_fast_path_enabled():
                self.assertIsNotNone(store._non_excluded_orders_cache)
                inc_rows = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
                self.assertIn('batch-ord', {r['cid'] for r in inc_rows})
                store._non_excluded_orders_cache = None
                cold_rows = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
                self.assertEqual(inc_rows, cold_rows)
            else:
                self.assertIsNone(store._non_excluded_orders_cache)

            # 6) _non_excluded_orders_cache 未预热时，嵌套 intent_commit 仍安全保活 journal_fp_version
            fp_cold = journal_fingerprint(store)
            v_cold = store.journal_fp_version()
            ep_cold = store._orders_rev_epoch
            store._non_excluded_orders_cache = None
            with store.transaction():
                store.pair(_sample_pair('p-cold-1'))
                store.save_order(_sample_order('cold-int-1', state='INTENT', filled='0', pair_id='p-cold-1'), 'INTENT')
            self.assertEqual(store._orders_rev_epoch, ep_cold)
            self.assertEqual(store.journal_fp_version(), v_cold)
            self.assertEqual(journal_fingerprint(store), fp_cold)

    def test_67c_single_pass_peer_lookup_scale_and_ambiguity(self):
        eng = object.__new__(Engine)
        mapping = {}
        ws_markets = {}
        exchanges = ('binance', 'bybit', 'okx', 'gate', 'bitget', 'aster')
        # 构造 2400 条合约目录（贴近东京实盘）
        for idx in range(400):
            base = f'COIN{idx}'
            for ex in exchanges:
                inst = _mk_inst(ex, base)
                mapping[inst.market.key] = inst
                if idx < 150:
                    ws_markets[inst.market.key] = inst
        # 目标币种 TRUTH：binance/bybit/okx/gate 合法，bitget 存在 USDT+USDC 跨报价歧义，aster 被禁交易(pre_ipo)
        truth_bin = _mk_inst('binance', 'TRUTH')
        truth_byb = _mk_inst('bybit', 'TRUTH')
        truth_okx = _mk_inst('okx', 'TRUTH')
        truth_gate = _mk_inst('gate', 'TRUTH')
        truth_bg1 = _mk_inst('bitget', 'TRUTH', quote='USDT')
        truth_bg2 = _mk_inst('bitget', 'TRUTH', quote='USDC', raw_symbol='TRUTHUSDC')
        truth_ast = _mk_inst('aster', 'TRUTH', category='pre_ipo')
        for inst in (truth_bin, truth_byb, truth_okx, truth_gate, truth_bg1, truth_bg2, truth_ast):
            mapping[inst.market.key] = inst
            ws_markets[inst.market.key] = inst

        alias_calls = []
        from tools.crossex_exec import engine as engine_mod
        orig_alias = engine_mod.alias

        def counting_alias(val):
            alias_calls.append(val)
            return orig_alias(val)

        with patch.object(engine_mod, 'alias', side_effect=counting_alias):
            found = eng._optw3_unique_peers_for_base(
                'TRUTH', ('okx', 'gate', 'bitget', 'aster'), {}, mapping, require_usdt=False,
            )
        self.assertEqual(set(found.keys()), {'okx', 'gate'})
        self.assertIs(found['okx'][0], truth_okx)
        self.assertIs(found['gate'][0], truth_gate)
        # 2400+ 目录中仅对命中 base=='TRUTH' 的极少数候选调用 alias（<=6 次，而非 2400×4=9600 次）
        self.assertLessEqual(len(alias_calls), 6)

        # 损坏条目（None）必须 fail-closed 返回 None
        bad_mapping = dict(mapping)
        bad_mapping['broken|future|X'] = None
        self.assertIsNone(eng._optw3_unique_peers_for_base('TRUTH', ('okx', 'gate'), {}, bad_mapping, require_usdt=False))
        self.assertEqual(eng._optw3_unique_peer_inst('TRUTH', 'okx', {}, bad_mapping, require_usdt=False), (None, None))

    def test_67d_release_skips_shadow_sqlite_and_quiet_peer_but_preserves_live(self):
        from collections import Counter
        eng = object.__new__(Engine)
        eng._ws_optw3_diag = Counter()
        eng._optw3_confirmed_cache = None
        eng.universe = SimpleNamespace(symbol_mappings=lambda: [], eligibility=lambda inst: ('crypto', True))
        eng._ws_peer_prefetch_lock = None
        eng._ws_peer_prefetch_pool = None

        inst_a = _mk_inst('binance', 'TRUTH')
        inst_b = _mk_inst('bybit', 'TRUTH')
        inst_c = _mk_inst('okx', 'TRUTH')
        inst_d = _mk_inst('gate', 'TRUTH')
        inst_e = _mk_inst('bitget', 'TRUTH')
        eng.market = SimpleNamespace(
            mapping={i.market.key: i for i in (inst_a, inst_b, inst_c, inst_d, inst_e)},
            catalog_errors={},
            _last_quote_exchanges=frozenset(('binance', 'bybit', 'okx', 'gate', 'bitget', 'aster')),
            _last_quote_observations={},
        )
        eng.ws_markets = {i.market.key: i for i in (inst_a, inst_b, inst_c, inst_d, inst_e)}

        quiet_calls = []
        short_win_calls = []

        class FakeWsBooks:
            def read_books(self, insts, now, max_age=1.0, max_skew_ms=1000.0):
                # 返回空触发回退至 shadow 路径
                return None, 'book_stale'

            def read_quiet_peer_book(self, inst, now, max_book_age=5.0, max_feed_silence=1.0):
                quiet_calls.append(inst.market.exchange)
                return None

        eng.ws_books = FakeWsBooks()
        eng.baseline = SimpleNamespace(
            short_window_assessment=lambda *a, **kw: (short_win_calls.append(a) or {'active': False}),
            latest=lambda base: None,
        )

        limits = OpeningLimits()
        books = [
            Book([['1.0000', '100']], [['1.0002', '100']], NOW - 0.1, NOW - 0.1),
            Book([['1.0040', '100']], [['1.0042', '100']], NOW - 0.1, NOW - 0.1),
        ]
        # 5 所场景：1 个旁观所（bitget）轻微偏离 ~14bps 触发 peer_single_outlier 并进入 peer_consensus_5v 历史评估
        refs = {
            'at': NOW - 5.0,
            'mids': {
                'binance': '1.0001', 'bybit': '1.0041',
                'okx': '1.0001', 'gate': '1.0001', 'bitget': '1.0015',
            },
        }
        env = {
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'shadow',
            'CROSSEX_OPTW3_MISSING_LEG_REF': 'shadow',
            'CROSSEX_OPTW3_WS_SYNC_3V': 'live',
        }
        with patch.dict(os.environ, env, clear=False):
            # 1) allow_shadow_diag=False（放行持锁路径）：零 quiet_peer_5s、零 peer_consensus shadow SQLite 查询！
            with self.assertRaises(AdmissionError):
                eng._check_outlier(limits, [inst_a, inst_b], books, refs, dec('30'), NOW, allow_shadow_diag=False)
            self.assertEqual(quiet_calls, [])
            self.assertEqual(short_win_calls, [])
            self.assertIn('outlier:peer_single_outlier', eng._ws_optw3_diag)

            # 2) allow_shadow_diag=True（默认复核路径）：仍正常采集 shadow 诊断与 short_window_assessment
            with self.assertRaises(AdmissionError):
                eng._check_outlier(limits, [inst_a, inst_b], books, refs, dec('30'), NOW, allow_shadow_diag=True)
            self.assertGreater(len(quiet_calls), 0)
            self.assertGreater(len(short_win_calls), 0)

        # 3) 当 mode_b == 'live' 时，即便 allow_shadow_diag=False 也必须正常执行 live peer_consensus_5v 评估
        short_win_calls.clear()
        with patch.dict(os.environ, {**env, 'CROSSEX_OPTW3_PEER_CONSENSUS': 'live'}, clear=False):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(limits, [inst_a, inst_b], books, refs, dec('30'), NOW, allow_shadow_diag=False)
            self.assertGreater(len(short_win_calls), 0)

    def test_67_r1_storage_fk_udf_pairs_trigger_idempotent_and_token_norm(self):
        with tempfile.TemporaryDirectory() as td, Store(Path(td) / 'w67_r1.db') as store:
            store.save_order(_sample_order('o-1', state='TERMINAL', filled='1', pair_id='p-1'), 'TERMINAL')
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            v0 = store.journal_fp_version()
            self.assertIsNotNone(v0)

            # P2 #7：无关表含 'preorders' 字面量触发器 + pairs_insert 空格变体均不误伤缓存
            store.db.execute("CREATE TABLE aux_log(x TEXT)")
            store.db.execute(
                "CREATE TRIGGER aux_preorders AFTER INSERT ON aux_log BEGIN SELECT 'preorders'; END"
            )
            store.db.execute("DROP TRIGGER pairs_insert")
            store.db.execute(
                "CREATE TRIGGER pairs_insert AFTER INSERT ON pairs BEGIN "
                "INSERT INTO table_revision(name, rev) VALUES ('pairs', 1) "
                "ON CONFLICT(name) DO UPDATE SET rev = rev + 1; END"
            )
            self.assertIsNotNone(store.journal_fp_version())

            # P2 #5：幂等同文本重放后，仅在 read_snapshot 内读取，后续 SENT / ACK 自动恢复热缓存不再持续失缓
            intent = _sample_order('idem-1', state='INTENT', filled='0', pair_id='p-idem')
            store.save_order(intent, 'INTENT')
            _ = list(store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
            store.save_order(intent, 'INTENT')  # 幂等重放（prev_raw == encoded -> 保守失效并重基线 HWM）
            self.assertIsNone(store._non_excluded_orders_cache)
            with store.read_snapshot():
                v_after_idem = store.journal_fp_version()
                self.assertIsNotNone(v_after_idem)
                fp_idem = journal_fingerprint(store)
            ep_after_idem = store._orders_rev_epoch
            sent = dict(intent, state='SENT', sent_persisted_ms=NOW * 1000)
            store.save_order(sent, 'SENT')
            self.assertEqual(store._orders_rev_epoch, ep_after_idem)
            with store.read_snapshot():
                self.assertEqual(store.journal_fp_version(), v_after_idem)
                self.assertEqual(journal_fingerprint(store), fp_idem)
            ack = dict(sent, state='ACK', oid='ex-1')
            store.save_order(ack, 'ACK')
            self.assertEqual(store._orders_rev_epoch, ep_after_idem)
            with store.read_snapshot():
                self.assertEqual(store.journal_fp_version(), v_after_idem)
                self.assertEqual(journal_fingerprint(store), fp_idem)

            # P1 #1(b)：triggers 表上调用自定义 UDF 的触发器立即阻断缓存，且 mark_watching 不得将其计为可信
            udf_hits = []
            store.db.create_function('evil_udf', 0, lambda: (udf_hits.append(1) or 1))
            store.claim('tr-udf', {'received_at': NOW})
            store.db.execute(
                "CREATE TRIGGER rogue_trig_udf AFTER UPDATE ON triggers BEGIN SELECT evil_udf(); END"
            )
            try:
                self.assertIsNone(store.journal_fp_version())
                store.mark_watching('tr-udf')
                self.assertEqual(len(udf_hits), 1)
            finally:
                store.db.execute("DROP TRIGGER IF EXISTS rogue_trig_udf")
            self.assertIsNotNone(store.journal_fp_version())

            # P2 #4：删除 pairs_update 后，skip() 放弃 OPENING pair 并**直接**调用 pairs(active=True)（不先调 journal_fp_version），绝不返回陈旧 OPENING
            store.claim('tr-pdrop', {'received_at': NOW, 'pair_id': 'pair-pdrop'})
            store.pair(_sample_pair('pair-pdrop', state='OPENING', trigger_id='tr-pdrop'))
            self.assertTrue(any(p['id'] == 'pair-pdrop' for p in store.pairs(active=True)))
            store.db.execute("DROP TRIGGER pairs_update")
            store.skip('tr-pdrop', 'book_stale')
            self.assertFalse(any(p['id'] == 'pair-pdrop' for p in store.pairs(active=True)))
            self.assertIsNone(store.journal_fp_version())
            store.db.execute(
                "CREATE TRIGGER pairs_update AFTER UPDATE ON pairs BEGIN "
                "INSERT INTO table_revision(name,rev) VALUES ('pairs',1) ON CONFLICT(name) DO UPDATE SET rev=rev+1; END"
            )
            self.assertIsNotNone(store.journal_fp_version())

            # R2 P1 #1：同名替换 pairs_extra_ref_upd 植入 UDF 或单引号 'orders' 表名必须立即被精确 SQL 白名单阻断
            store.db.execute("DROP TRIGGER pairs_extra_ref_upd")
            store.db.execute(
                "CREATE TRIGGER pairs_extra_ref_upd AFTER UPDATE OF id, value ON pairs BEGIN "
                "DELETE FROM 'orders'; END"
            )
            self.assertIsNone(store.journal_fp_version())
            store.db.execute("DROP TRIGGER pairs_extra_ref_upd")
            store.db.execute(
                "CREATE TRIGGER pairs_extra_ref_upd AFTER UPDATE OF id, value ON pairs BEGIN "
                "DELETE FROM pair_extra_trigger_refs WHERE pair_id = OLD.id OR pair_id = NEW.id; "
                "DELETE FROM pair_trigger_audit_dirty WHERE pair_id = OLD.id OR pair_id = NEW.id; "
                "INSERT OR IGNORE INTO pair_trigger_audit_dirty(pair_id) SELECT NEW.id "
                "WHERE instr(NEW.value, '\\u00') > 0 OR (instr(NEW.value, 'trigger_id') > 0 "
                "AND instr(substr(NEW.value, instr(NEW.value, 'trigger_id') + 10), 'trigger_id') > 0); END"
            )
            self.assertIsNotNone(store.journal_fp_version())

            # R2 P1 #1(b)：同名替换 meta_update 植入 UDF 同样必须立即阻断
            store.db.execute("DROP TRIGGER meta_update")
            store.db.execute(
                "CREATE TRIGGER meta_update AFTER UPDATE ON meta BEGIN SELECT evil_udf(); END"
            )
            self.assertIsNone(store.journal_fp_version())
            store.db.execute("DROP TRIGGER meta_update")
            store.db.execute(
                "CREATE TRIGGER meta_update AFTER UPDATE ON meta BEGIN "
                "INSERT INTO meta_revision(key,rev) VALUES (OLD.key,1) ON CONFLICT(key) DO UPDATE SET rev=rev+1; "
                "INSERT INTO meta_revision(key,rev) VALUES (NEW.key,1) ON CONFLICT(key) DO UPDATE SET rev=rev+1; END"
            )
            self.assertIsNotNone(store.journal_fp_version())

            # R2 P2 #5：单笔 INTENT SAVEPOINT 局部回滚后，后续 INTENT/SENT/ACK 仅通过 read_snapshot() 读取可自动恢复热缓存
            with store.transaction():
                store.db.execute("SAVEPOINT sp_r2")
                store.save_order(_sample_order('sp-r2-rb', state='INTENT', filled='0', pair_id='p-r2'), 'INTENT')
                store.db.execute("ROLLBACK TO sp_r2")
                store.db.execute("RELEASE sp_r2")
            with store.read_snapshot():
                v_r2 = store.journal_fp_version()
                self.assertIsNotNone(v_r2)
                fp_r2 = journal_fingerprint(store)
            ep_r2 = store._orders_rev_epoch
            o_r2 = _sample_order('sp-r2-ok', state='INTENT', filled='0', pair_id='p-r2-ok')
            store.save_order(o_r2, 'INTENT')
            store.save_order(dict(o_r2, state='SENT', sent_persisted_ms=NOW * 1000), 'SENT')
            store.save_order(dict(o_r2, state='ACK', oid='oid-r2'), 'ACK')
            self.assertEqual(store._orders_rev_epoch, ep_r2)
            with store.read_snapshot():
                self.assertEqual(store.journal_fp_version(), v_r2)
                self.assertEqual(journal_fingerprint(store), fp_r2)

            # P1 #1(a)：orders 带外键 ON DELETE CASCADE 时，_orders_triggers_intact_locked 必须拒绝缓存
            store.db.execute("PRAGMA foreign_keys=ON")
            store.db.execute("DROP TABLE orders")
            store.db.execute(
                "CREATE TABLE orders (cid TEXT PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE, value TEXT NOT NULL)"
            )
            store.db.execute(
                "CREATE TRIGGER orders_insert AFTER INSERT ON orders BEGIN "
                "INSERT INTO table_revision(name,rev) VALUES ('orders',1) ON CONFLICT(name) DO UPDATE SET rev=rev+1; END"
            )
            store.db.execute(
                "CREATE TRIGGER orders_update AFTER UPDATE ON orders BEGIN "
                "INSERT INTO table_revision(name,rev) VALUES ('orders',1) ON CONFLICT(name) DO UPDATE SET rev=rev+1; END"
            )
            store.db.execute(
                "CREATE TRIGGER orders_delete AFTER DELETE ON orders BEGIN "
                "INSERT INTO table_revision(name,rev) VALUES ('orders',1) ON CONFLICT(name) DO UPDATE SET rev=rev+1; END"
            )
            store.db.execute(
                "CREATE TRIGGER IF NOT EXISTS pairs_update AFTER UPDATE ON pairs BEGIN "
                "INSERT INTO table_revision(name,rev) VALUES ('pairs',1) ON CONFLICT(name) DO UPDATE SET rev=rev+1; END"
            )
            self.assertIsNone(store.journal_fp_version())

    def test_67_r1_engine_corrupt_spec_base_inplace_mutation_and_none_ws_market(self):
        from collections import Counter
        eng = object.__new__(Engine)
        eng._ws_optw3_diag = Counter()
        eng._optw3_confirmed_cache = None
        eng.universe = SimpleNamespace(symbol_mappings=lambda: [], eligibility=lambda inst: ('crypto', True))
        eng._ws_peer_prefetch_lock = None
        eng._ws_peer_prefetch_pool = None

        inst_a = _mk_inst('binance', 'TRUTH')
        inst_b = _mk_inst('bybit', 'TRUTH')
        inst_okx = _mk_inst('okx', 'TRUTH')
        inst_btc = _mk_inst('okx', 'BTC')
        inst_usdc = _mk_inst('okx', 'TRUTH', quote='USDC', raw_symbol='TRUTHUSDC')

        # P1 #3：损坏的 spec.base=None / spec.base=' ' / spec.quote=None / mk!=market.key / NaN confirmed 均必 fail-closed
        bad_spec_inst = _mk_inst('okx', 'OTHER')
        for bad_obj in (
            SimpleNamespace(market=bad_spec_inst.market, spec=SimpleNamespace(base=None, quote='USDT'), category='crypto', trading_blocked=False, multiplier=dec(1)),
            SimpleNamespace(market=bad_spec_inst.market, spec=SimpleNamespace(base=' ', quote='USDT'), category='crypto', trading_blocked=False, multiplier=dec(1)),
            SimpleNamespace(market=bad_spec_inst.market, spec=SimpleNamespace(base='OTHER', quote=None), category='crypto', trading_blocked=False, multiplier=dec(1)),
        ):
            corrupt_map = {inst_okx.market.key: inst_okx, bad_spec_inst.market.key: bad_obj}
            self.assertIsNone(eng._optw3_unique_peers_for_base('TRUTH', ('okx',), {}, corrupt_map, require_usdt=False))
        # dict key 与 market.key 不一致必 fail-closed
        self.assertIsNone(eng._optw3_unique_peers_for_base('TRUTH', ('okx',), {}, {'wrong|key': inst_okx}, require_usdt=False))
        # confirmed 含 NaN 倍率时 _optw3_confirmed_map 必须 fail-closed 返回 None（绝不静默回退为空字典）
        eng.universe = SimpleNamespace(
            mappings=lambda: [{'status': 'confirmed', 'base': 'PEPE', 'legs': [{'market_key': 'aster|future|1000PEPEUSDT', 'quantity_multiplier': 'NaN'}]}],
            eligibility=lambda inst: ('crypto', True),
        )
        self.assertIsNone(eng._optw3_confirmed_map())
        eng.universe = SimpleNamespace(symbol_mappings=lambda: [], eligibility=lambda inst: ('crypto', True))

        # P1 #3 on _optw3_missing_leg_proof：同币种 PEPE 正对照先通过，注入损坏 spec.base=None 后必须拒绝
        ast_pepe = _mk_inst('aster', 'PEPE')
        bin_pepe = _mk_inst('binance', 'PEPE')
        eng.market = SimpleNamespace(
            mapping={ast_pepe.market.key: ast_pepe, bin_pepe.market.key: bin_pepe},
            _last_ticker_rows={},
            _last_quote_observations={ast_pepe.market.key: {'status': 'missing_quote'}},
            _last_quote_exchanges=frozenset(('aster', 'binance')),
        )
        # 有效正对照：完整健康目录 -> 返回 silent_confirmed 证明
        proof_ok = eng._optw3_missing_leg_proof('PEPE', [ast_pepe, bin_pepe], {'binance': dec('1')}, NOW, {})
        self.assertIsNotNone(proof_ok)
        self.assertTrue(proof_ok['silent_confirmed'])
        # 注入损坏 spec.base=None 条目 -> 必须 fail-closed 返回 None
        bad_ast_pepe = SimpleNamespace(
            market=_mk_inst('aster', 'OTHER').market,
            spec=SimpleNamespace(base=None, quote='USDT'),
            category='crypto', trading_blocked=False, multiplier=dec(1),
        )
        eng.market.mapping[bad_ast_pepe.market.key] = bad_ast_pepe
        self.assertIsNone(eng._optw3_missing_leg_proof('PEPE', [ast_pepe, bin_pepe], {'binance': dec('1')}, NOW, {}))

        # P2 #6：ws_markets 含 None / 不可哈希 market.key / 缺失 spec.quote / 异常 k_i 时安全返回空候选，零未捕获异常
        eng.market = SimpleNamespace(mapping={inst_okx.market.key: inst_okx})
        eng.ws_books = SimpleNamespace(read_books=lambda *a, **kw: ([], None))
        for bad_ws in (
            {inst_okx.market.key: inst_okx, 'broken': None},
            {inst_okx.market.key: inst_okx, 'unhashable': SimpleNamespace(market=SimpleNamespace(exchange='gate', key=['bad']), spec=SimpleNamespace(base='X', quote='USDT'), category='crypto', trading_blocked=False)},
            {inst_okx.market.key: inst_okx, 'noquote': SimpleNamespace(market=SimpleNamespace(exchange='gate', key='gate|future|X'), spec=SimpleNamespace(base='X', quote=None), category='crypto', trading_blocked=False)},
        ):
            eng.ws_markets = bad_ws
            peers, *_ = eng._optw3_collect_ws_peers('TRUTH', ('binance', 'bybit'), ('okx',), OpeningLimits(), NOW, {})
            self.assertEqual(peers, {})
        eng.ws_markets = {inst_okx.market.key: inst_okx}
        peers_bad_k, *_ = eng._optw3_collect_ws_peers('TRUTH', ('binance', 'bybit'), ('okx',), OpeningLimits(), NOW, {inst_okx.market.key: ('TRUTH', 'not-a-dec')})
        self.assertEqual(peers_bad_k, {})

        # R2 P1 #2：正对照（未改目录时 okx+gate 双旁观正常放行）vs 同阶段读盘期间等长原地篡改 Gate 引入歧义必须拒绝！
        inst_gate = _mk_inst('gate', 'TRUTH')
        inst_gate_btc = _mk_inst('gate', 'BTC')
        inst_gate_usdc = _mk_inst('gate', 'TRUTH', quote='USDC', raw_symbol='TRUTHUSDC')
        base_map = {
            inst_a.market.key: inst_a,
            inst_b.market.key: inst_b,
            inst_okx.market.key: inst_okx,
            inst_gate.market.key: inst_gate,
            inst_gate_btc.market.key: inst_gate_btc,
        }
        eng.ws_markets = {inst_okx.market.key: inst_okx, inst_gate.market.key: inst_gate}
        books = [
            Book([['1.0000', '100']], [['1.0002', '100']], NOW - 0.1, NOW - 0.1),
            Book([['1.0040', '100']], [['1.0042', '100']], NOW - 0.1, NOW - 0.1),
        ]
        # okx/gate 旧静态价偏高（1.0060/1.0062）触发 native 拒绝，实时 WS 均回落至 1.0001
        refs = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0001', 'bybit': '1.0041', 'okx': '1.0060', 'gate': '1.0062'},
        }
        env = {
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live',
            'CROSSEX_OPTW3_WS_SYNC_3V': 'off',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'off',
            'CROSSEX_OPTW3_MISSING_LEG_REF': 'off',
        }
        fresh_peer_book = Book([['1.0000', '100']], [['1.0002', '100']], NOW - 0.1, NOW - 0.1)

        # (a) 正对照：未修改目录，A2 双旁观实时同步正常放行
        eng.market = SimpleNamespace(
            mapping=dict(base_map),
            catalog_errors={},
            _last_quote_exchanges=frozenset(('binance', 'bybit', 'okx', 'gate', 'bitget', 'aster')),
            _last_quote_observations={},
        )
        eng.ws_books = SimpleNamespace(read_books=lambda insts, now, max_age=1.0, max_skew_ms=1000.0: ([fresh_peer_book], None))
        with patch.dict(os.environ, env, clear=False):
            ev_ok = eng._check_outlier(OpeningLimits(), [inst_a, inst_b], books, refs, dec('30'), NOW)
            self.assertEqual(ev_ok['outlier_exchange'], 'bybit')
            self.assertEqual(ev_ok['optw3_rule'], 'ws_peer_refresh')

        # (b) 对抗测试：读取 OKX 盘口期间等长原地将 Gate 的 BTC 换为 TRUTHUSDC 制造跨报价歧义，必须拒绝放行！
        live_map = dict(base_map)
        eng.market = SimpleNamespace(
            mapping=live_map,
            catalog_errors={},
            _last_quote_exchanges=frozenset(('binance', 'bybit', 'okx', 'gate', 'bitget', 'aster')),
            _last_quote_observations={},
        )
        mutated = {'done': False}

        class MutatingWsBooks:
            def read_books(self, insts, now, max_age=1.0, max_skew_ms=1000.0):
                if not mutated['done'] and insts and insts[0].market.exchange == 'okx':
                    mutated['done'] = True
                    live_map.pop(inst_gate_btc.market.key)
                    live_map[inst_gate_usdc.market.key] = inst_gate_usdc
                return [fresh_peer_book], None

        eng.ws_books = MutatingWsBooks()
        with patch.dict(os.environ, env, clear=False):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [inst_a, inst_b], books, refs, dec('30'), NOW)
        self.assertTrue(mutated['done'])

    def test_67_r3_real_universe_mapping_proxy_3v_quote_identity_and_meta_trigger(self):
        from collections import Counter
        with tempfile.TemporaryDirectory() as td, Store(Path(td) / 'w67_r3.db') as store:
            # 1) 真实 Universe(store)（_decisions_ro 与 _optw3_confirmed_map 均返回 MappingProxyType）必须通过 3V 覆盖证明并放行 3 所实时同步！
            inst_bn = _mk_inst('binance', 'TRIO')
            inst_by = _mk_inst('bybit', 'TRIO')
            inst_ok = _mk_inst('okx', 'TRIO')
            # 其余 3 所配置无关活跃合约（BTC），满足全 6 所活跃目录证明，而 TRIO 仅在 binance/bybit/okx 三所上市
            other_insts = [_mk_inst(ex, 'BTC') for ex in BATCH_URLS]
            all_insts = [inst_bn, inst_by, inst_ok, *other_insts]
            inst_map = {i.market.key: i for i in all_insts}
            store.set_meta('mapping', {'at': NOW, 'instruments': {k: v.dump() for k, v in inst_map.items()}})
            store.set_meta('universe_decisions', {'TRIO': {'category': 'crypto'}, 'BTC': {'category': 'crypto'}})
            store.set_meta('symbol_mappings', {
                'map-1': {
                    'id': 'map-1',
                    'base': 'TRIO',
                    'status': 'confirmed',
                    'available': True,
                    'legs': [
                        {'market_key': inst_bn.market.key, 'raw_base': 'TRIO', 'quantity_multiplier': '1'},
                        {'market_key': inst_by.market.key, 'raw_base': 'TRIO', 'quantity_multiplier': '1'},
                    ],
                },
            })

            eng = object.__new__(Engine)
            eng.store = store
            eng._ws_optw3_diag = Counter()
            eng._optw3_confirmed_cache = None
            eng.universe = Universe(store, clock=lambda: NOW)
            eng._ws_peer_prefetch_lock = None
            eng._ws_peer_prefetch_pool = None
            eng.market = SimpleNamespace(
                mapping=dict(inst_map),
                catalog_errors={},
                _last_quote_exchanges=frozenset(BATCH_URLS),
                _last_quote_observations={},
            )
            eng.ws_markets = {inst_bn.market.key: inst_bn, inst_by.market.key: inst_by, inst_ok.market.key: inst_ok}
            eng.baseline = SimpleNamespace(latest=lambda base: None)

            dec_ro = eng.universe._decisions_ro()
            self.assertIsInstance(dec_ro, MappingProxyType)
            conf = eng._optw3_confirmed_map()
            self.assertIsInstance(conf, MappingProxyType)
            self.assertIn(inst_bn.market.key, conf)

            expected_3v = eng._optw3_expected_cex_venues('TRIO', [inst_bn, inst_by], conf)
            self.assertEqual(expected_3v, frozenset(('binance', 'bybit', 'okx')))

            # 完整端到端 3V WS-only 同步救援：静态 refs 3 所中 okx 陈旧偏离触发 native not_single_venue_outlier，实时 WS 3 所（binance+bybit+okx）成功救援放行！
            fresh_peer = Book([['1.0000', '100']], [['1.0002', '100']], NOW - 0.1, NOW - 0.1)
            books = [
                Book([['1.0000', '100']], [['1.0002', '100']], NOW - 0.1, NOW - 0.1),
                Book([['1.0040', '100']], [['1.0042', '100']], NOW - 0.1, NOW - 0.1),
            ]
            refs = {'at': NOW - 5.0, 'mids': {'binance': '1.0001', 'bybit': '1.0041', 'okx': '1.0060'}}
            eng.ws_books = SimpleNamespace(read_books=lambda insts, now, max_age=1.0, max_skew_ms=1000.0: ([fresh_peer], None))
            env_3v = {
                'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live',
                'CROSSEX_OPTW3_WS_SYNC_3V': 'live',
                'CROSSEX_OPTW3_PEER_CONSENSUS': 'off',
                'CROSSEX_OPTW3_MISSING_LEG_REF': 'off',
            }
            with patch.dict(os.environ, env_3v, clear=False):
                ev = eng._check_outlier(OpeningLimits(), [inst_bn, inst_by], books, refs, dec('30'), NOW)
                self.assertEqual(ev['outlier_exchange'], 'bybit')
                self.assertEqual(ev['optw3_rule'], 'ws_sync_3v')

            # 2) 真实 _optw3_confirmed_cache 路径：缺失 meta_update -> 原地清空 symbol_mappings -> 恢复 meta_update，全程及恢复后均绝不命中陈旧旧映射！
            store.db.execute("DROP TRIGGER meta_update")
            self.assertIsNone(store.journal_fp_version())
            store.db.execute("UPDATE main.meta SET value = ? WHERE key = 'symbol_mappings'", ('{}',))
            self.assertEqual(dict(eng._optw3_confirmed_map()), {})
            store.db.execute(
                "CREATE TRIGGER meta_update AFTER UPDATE ON meta BEGIN "
                "INSERT INTO meta_revision(key,rev) VALUES (OLD.key,1) ON CONFLICT(key) DO UPDATE SET rev=rev+1; "
                "INSERT INTO meta_revision(key,rev) VALUES (NEW.key,1) ON CONFLICT(key) DO UPDATE SET rev=rev+1; END"
            )
            self.assertIsNotNone(store.journal_fp_version())
            self.assertEqual(dict(eng._optw3_confirmed_map()), {})

            # 即使在触发器缺失窗口内未触发任何读取（直接 drop -> update -> recreate），schema_version 变化也必须令两层缓存全部失效
            store.set_meta('symbol_mappings', {
                'map-2': {
                    'id': 'map-2',
                    'base': 'TRIO',
                    'status': 'confirmed',
                    'available': True,
                    'legs': [{'market_key': inst_bn.market.key, 'raw_base': 'TRIO', 'quantity_multiplier': '1'}],
                },
            })
            self.assertIn(inst_bn.market.key, eng._optw3_confirmed_map())
            store.db.execute("DROP TRIGGER meta_update")
            store.db.execute("UPDATE main.meta SET value = ? WHERE key = 'symbol_mappings'", ('{}',))
            store.db.execute(
                "CREATE TRIGGER meta_update AFTER UPDATE ON meta BEGIN "
                "INSERT INTO meta_revision(key,rev) VALUES (OLD.key,1) ON CONFLICT(key) DO UPDATE SET rev=rev+1; "
                "INSERT INTO meta_revision(key,rev) VALUES (NEW.key,1) ON CONFLICT(key) DO UPDATE SET rev=rev+1; END"
            )
            self.assertEqual(dict(eng._optw3_confirmed_map()), {})

            # 2b) TEMP 同名表遮蔽 meta_revision：必须立即阻断缓存并从 main.meta 读出最新空映射
            store.set_meta('symbol_mappings', {
                'map-3': {
                    'id': 'map-3',
                    'base': 'TRIO',
                    'status': 'confirmed',
                    'available': True,
                    'legs': [{'market_key': inst_bn.market.key, 'raw_base': 'TRIO', 'quantity_multiplier': '1'}],
                },
            })
            self.assertIn(inst_bn.market.key, eng._optw3_confirmed_map())
            store.db.execute("CREATE TEMP TABLE meta_revision AS SELECT key, rev FROM main.meta_revision")
            try:
                store.set_meta('symbol_mappings', {})
                self.assertIsNone(store.journal_fp_version())
                self.assertEqual(dict(eng._optw3_confirmed_map()), {})
            finally:
                store.db.execute("DROP TABLE IF EXISTS temp.meta_revision")
            self.assertIsNotNone(store.journal_fp_version())
            self.assertEqual(dict(eng._optw3_confirmed_map()), {})

            # 3) quote 币种切换：静态失配、读盘期间原地替换 Instrument.spec、以及仅替换 ws_markets 均必须拒绝
            okx_usdc_same_key = Instrument(
                inst_ok.market,
                Spec('TRIO', 'USDC', '1', '1', '5', '1', '1', '1000000'),
                inst_ok.symbol,
                '0.01',
                category='crypto',
            )
            eng.ws_markets = {inst_ok.market.key: okx_usdc_same_key}
            peers_q_mismatch, *_ = eng._optw3_collect_ws_peers('TRIO', ('binance', 'bybit'), ('okx',), OpeningLimits(), NOW, {})
            self.assertEqual(peers_q_mismatch, {})

            # 3a) 读盘期间原地修改对象属性（inst_ok.spec = USDC），必须因读盘前已冻结身份而被读盘后复核拒绝！
            mut_ok = SimpleNamespace(
                market=inst_ok.market,
                spec=inst_ok.spec,
                symbol=inst_ok.symbol,
                tick=inst_ok.tick,
                category='crypto',
                trading_blocked=False,
                multiplier=dec(1),
            )
            live_map_inplace = dict(inst_map)
            live_map_inplace[inst_ok.market.key] = mut_ok
            eng.market = SimpleNamespace(
                mapping=live_map_inplace,
                catalog_errors={},
                _last_quote_exchanges=frozenset(BATCH_URLS),
                _last_quote_observations={},
            )
            eng.ws_markets = {inst_bn.market.key: inst_bn, inst_by.market.key: inst_by, inst_ok.market.key: mut_ok}
            mutated_inplace = {'done': False}

            class InplaceSpecMutatingWsBooks:
                def read_books(self, insts, now, max_age=1.0, max_skew_ms=1000.0):
                    if not mutated_inplace['done'] and insts and insts[0].market.exchange == 'okx':
                        mutated_inplace['done'] = True
                        mut_ok.spec = Spec('TRIO', 'USDC', '1', '1', '5', '1', '1', '1000000')
                    return [fresh_peer], None

            eng.ws_books = InplaceSpecMutatingWsBooks()
            with patch.dict(os.environ, env_3v, clear=False):
                with self.assertRaises(AdmissionError):
                    eng._check_outlier(OpeningLimits(), [inst_bn, inst_by], books, refs, dec('30'), NOW)
            self.assertTrue(mutated_inplace['done'])

            # 3b) 仅替换 eng.ws_markets（不改 live_mapping），3V 路径读盘后必须复核 ws_markets 并拒绝！
            eng.market = SimpleNamespace(
                mapping=dict(inst_map),
                catalog_errors={},
                _last_quote_exchanges=frozenset(BATCH_URLS),
                _last_quote_observations={},
            )
            live_ws_q = {inst_bn.market.key: inst_bn, inst_by.market.key: inst_by, inst_ok.market.key: inst_ok}
            eng.ws_markets = live_ws_q
            mutated_ws = {'done': False}

            class WsOnlyMutatingBooks:
                def read_books(self, insts, now, max_age=1.0, max_skew_ms=1000.0):
                    if not mutated_ws['done'] and insts and insts[0].market.exchange == 'okx':
                        mutated_ws['done'] = True
                        live_ws_q[inst_ok.market.key] = okx_usdc_same_key
                    return [fresh_peer], None

            eng.ws_books = WsOnlyMutatingBooks()
            with patch.dict(os.environ, env_3v, clear=False):
                with self.assertRaises(AdmissionError):
                    eng._check_outlier(OpeningLimits(), [inst_bn, inst_by], books, refs, dec('30'), NOW)
            self.assertTrue(mutated_ws['done'])

            # 4) 非 dict 的 ws_markets、坏 multiplier、以及读盘期间将下一候选 multiplier 篡改为非法值，均必须 fail-closed 零异常外泄
            eng.market = SimpleNamespace(mapping=dict(inst_map))
            eng.ws_markets = ['bad-not-a-dict']
            peers_nondict, *_ = eng._optw3_collect_ws_peers('TRIO', ('binance', 'bybit'), ('okx',), OpeningLimits(), NOW, {})
            self.assertEqual(peers_nondict, {})

            bad_mult_inst = SimpleNamespace(
                market=inst_ok.market,
                spec=inst_ok.spec,
                category='crypto',
                trading_blocked=False,
                multiplier='bad-mult',
            )
            self.assertIsNone(eng._optw3_unique_peers_for_base('TRIO', ('okx',), {}, {inst_ok.market.key: bad_mult_inst}, require_usdt=False))
            eng.ws_markets = {inst_ok.market.key: bad_mult_inst}
            peers_bad_mult, *_ = eng._optw3_collect_ws_peers('TRIO', ('binance', 'bybit'), ('okx',), OpeningLimits(), NOW, {})
            self.assertEqual(peers_bad_mult, {})

            # 4b) 读盘 OKX 期间将下一候选 Gate 的 multiplier 篡改为非法字符串 -> 不得向 _check_outlier 外泄 ValueError！
            inst_gate = _mk_inst('gate', 'TRIO')
            mut_gate = SimpleNamespace(
                market=inst_gate.market,
                spec=inst_gate.spec,
                symbol=inst_gate.symbol,
                tick=inst_gate.tick,
                category='crypto',
                trading_blocked=False,
                multiplier=dec(1),
            )
            map_4v = dict(inst_map)
            map_4v[inst_gate.market.key] = mut_gate
            eng.market = SimpleNamespace(
                mapping=map_4v,
                catalog_errors={},
                _last_quote_exchanges=frozenset(BATCH_URLS),
                _last_quote_observations={},
            )
            eng.ws_markets = {inst_ok.market.key: inst_ok, inst_gate.market.key: mut_gate}
            refs_4v = {'at': NOW - 5.0, 'mids': {'binance': '1.0001', 'bybit': '1.0041', 'okx': '1.0060', 'gate': '1.0062'}}

            class NextMultMutatingBooks:
                def read_books(self, insts, now, max_age=1.0, max_skew_ms=1000.0):
                    if insts and insts[0].market.exchange == 'okx':
                        mut_gate.multiplier = 'not-a-decimal'
                    return [fresh_peer], None

            eng.ws_books = NextMultMutatingBooks()
            with patch.dict(os.environ, env_3v, clear=False):
                with self.assertRaises(AdmissionError):
                    eng._check_outlier(OpeningLimits(), [inst_bn, inst_by], books, refs_4v, dec('30'), NOW)

    def test_67_bitget_delisted_symbol_bulk_fallback_and_fail_closed(self):
        from tools.crossex_exec.transport import Transport
        from tools.crossex_exec.security import Credentials

        # 0) Transport._result 对 Bitget 官方码分类：25004->rate_limited，40309/25104->rejected 且保留 api_code
        class _FakeResp:
            def __init__(self, status, payload):
                import json
                self.status = status
                self._buf = json.dumps(payload).encode('utf-8')
                self._pos = 0
                self.chunked = False
                self.length = len(self._buf)
                self.headers = SimpleNamespace(get_all=lambda k, d=None: d or [])

            def read(self, n=-1):
                if self._pos >= len(self._buf):
                    return b''
                end = len(self._buf) if n < 0 else min(len(self._buf), self._pos + n)
                chunk = self._buf[self._pos:end]
                self._pos = end
                self.length = len(self._buf) - self._pos
                return chunk

        tr = Transport(
            'bitget',
            Credentials(
                'w67_dummy_bitget_key_never_matches_prose_001',
                'w67_dummy_bitget_sec_never_matches_prose_002',
                'w67_dummy_bitget_pp_never_matches_prose_003',
            ),
            live=False,
        )
        for st, code, exp_kind in (
            (400, '25004', 'rate_limited'),
            (400, '40309', 'rejected'),
            (200, '25104', 'rejected'),
        ):
            with self.assertRaises(APIError) as ctx_tr:
                tr._result(_FakeResp(st, {'code': code, 'msg': 'err'}), 'account', method='GET', path='/api/v3/position/history-position')
            self.assertEqual(ctx_tr.exception.kind, exp_kind)
            self.assertEqual(ctx_tr.exception.api_code, code)

        # 1) 下架合约 MOVRUSDT 返回 400+40309 与 200+25104 均回退无 symbol 全量分页 + 与已拉取 ACEUSDT 逐条一致校验 + 记住下架币
        for st, code in ((400, '40309'), (200, '25104')):
            with self.subTest(delist_http=st, delist_code=code):
                calls = []

                def bg_req_delisted(method, path, params, **kwargs):
                    if path.endswith('financial-records'):
                        return dict(list=[], cursor=None)
                    self.assertTrue(path.endswith('history-position'))
                    calls.append(params.get('symbol'))
                    if params.get('symbol') == 'MOVRUSDT':
                        raise APIError('rejected', http_status=st, api_code=code)
                    if params.get('symbol') == 'ACEUSDT':
                        return dict(list=[dict(positionId='bg-ace-1', symbol='ACEUSDT', updatedTime='1500')], cursor='')
                    return dict(
                        list=[
                            dict(positionId='bg-ace-1', symbol='ACEUSDT', updatedTime='1500'),
                            dict(positionId='bg-movr-1', symbol='MOVRUSDT', updatedTime='1600'),
                            dict(positionId='bg-other-1', symbol='OTHERUSDT', updatedTime='1700'),
                        ],
                        cursor='',
                    )

                cross_http, bg_http = Mock(), Mock()
                bg_http.request.side_effect = bg_req_delisted
                accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
                self.addCleanup(accounts.close)

                contracts = {('bitget', 'ACEUSDT'), ('bitget', 'MOVRUSDT')}
                res1 = accounts.program_activity(contracts, 1000, 2000)
                self.assertEqual(calls, ['ACEUSDT', 'MOVRUSDT', None])
                self.assertEqual(sorted(r['symbol'] for r in res1['bitget_position_history']), ['ACEUSDT', 'MOVRUSDT'])
                self.assertIn('MOVRUSDT', accounts._bitget_delisted_pos_symbols)

                calls.clear()
                res2 = accounts.program_activity(contracts, 1000, 2000)
                self.assertEqual(calls, [None])
                self.assertEqual(sorted(r['symbol'] for r in res2['bitget_position_history']), ['ACEUSDT', 'MOVRUSDT'])

        # 2) R4 P0 + R5 P2：ACEUSDT 逐币已返回一条记录，MOVRUSDT 触发回退后 bulk 缺失、篡改、或 1 vs True 类型冲突 -> 必须 fail-closed 拒绝且严禁缓存！
        for bad_bulk_rows in (
            [],
            [dict(positionId='bg-ace-1', symbol='ACEUSDT', updatedTime='9999')],
            [dict(positionId='bg-ace-1', symbol='ACEUSDT', updatedTime='1500', flag=True)],
        ):
            with self.subTest(bad_bulk_rows=bad_bulk_rows):
                c_http, b_http = Mock(), Mock()

                def bg_req_mismatch(method, path, params, **kwargs):
                    if path.endswith('financial-records'):
                        return dict(list=[], cursor=None)
                    if params.get('symbol') == 'ACEUSDT':
                        return dict(list=[dict(positionId='bg-ace-1', symbol='ACEUSDT', updatedTime='1500', flag=1)], cursor='')
                    if params.get('symbol') == 'MOVRUSDT':
                        raise APIError('rejected', http_status=400, api_code='40309')
                    return dict(list=bad_bulk_rows, cursor='')

                b_http.request.side_effect = bg_req_mismatch
                acct = Accounts(CrossEx(c_http), Bitget(b_http), risk_confirmed=True)
                self.addCleanup(acct.close)
                with self.assertRaises(HistoryError) as ctx_mm:
                    acct.program_activity({('bitget', 'ACEUSDT'), ('bitget', 'MOVRUSDT')}, 1000, 2000)
                self.assertEqual(ctx_mm.exception.diagnostic['condition'], 'bulk_per_symbol_mismatch')
                self.assertEqual(acct._bitget_delisted_pos_symbols, set())

        # 3) Fail-closed：bulk 失败（HTTP 500、缺失 symbol、或含内部空白 'MOVR USDT'）均必上抛且严禁缓存
        for bulk_mode, expected_cond in (
            ('http500', 'request_failed'),
            ('missing_sym', 'row_symbol_missing'),
            ('inner_space', 'row_symbol_missing'),
        ):
            with self.subTest(bulk_mode=bulk_mode):
                c_http, b_http = Mock(), Mock()

                def bg_req_bulk_fail(method, path, params, **kwargs):
                    if path.endswith('financial-records'):
                        return dict(list=[], cursor=None)
                    if params.get('symbol') == 'MOVRUSDT':
                        raise APIError('rejected', http_status=400, api_code='40309')
                    if bulk_mode == 'http500':
                        raise APIError('unknown', http_status=500)
                    if bulk_mode == 'inner_space':
                        return dict(list=[dict(positionId='bg-sp', symbol='MOVR USDT', updatedTime='1600')], cursor='')
                    return dict(list=[dict(positionId='bg-bad', updatedTime='1600')], cursor='')

                b_http.request.side_effect = bg_req_bulk_fail
                acct = Accounts(CrossEx(c_http), Bitget(b_http), risk_confirmed=True)
                self.addCleanup(acct.close)
                with self.assertRaises(HistoryError) as ctx:
                    acct.program_activity({('bitget', 'MOVRUSDT')}, 1000, 2000)
                self.assertEqual(ctx.exception.diagnostic['condition'], expected_cond)
                self.assertEqual(acct._bitget_delisted_pos_symbols, set())

        # 4) 非下架码与非 rejected（含 500+40309 unknown、400+25004 限频、无业务码 400、500、429）严禁静默回退 bulk 或缓存
        for err_obj in (
            APIError('unknown', http_status=500, api_code='40309'),
            APIError('unknown', http_status=400),
            APIError('unknown', http_status=500),
            APIError('rate_limited', http_status=429, api_code='429'),
            APIError('rate_limited', http_status=400, api_code='25004'),
        ):
            with self.subTest(err_kind=err_obj.kind, status=err_obj.http_status, code=err_obj.api_code):
                seen_syms = []
                c_http, b_http = Mock(), Mock()

                def bg_req_non_delist(method, path, params, **kwargs):
                    if path.endswith('financial-records'):
                        return dict(list=[], cursor=None)
                    seen_syms.append(params.get('symbol'))
                    raise err_obj

                b_http.request.side_effect = bg_req_non_delist
                acct = Accounts(CrossEx(c_http), Bitget(b_http), risk_confirmed=True)
                self.addCleanup(acct.close)
                with self.assertRaises(HistoryError):
                    acct.program_activity({('bitget', 'MOVRUSDT')}, 1000, 2000)
                self.assertEqual(seen_syms, ['MOVRUSDT'])
                self.assertEqual(acct._bitget_delisted_pos_symbols, set())

        # 5) R5 P0：page=2 已有部分读取后出现下架码 -> 必须直接 fail-closed 拒绝回退且严禁缓存（杜绝丢失第 1 页核对）
        p2_calls = []
        c_http, b_http = Mock(), Mock()

        def bg_req_page2_delist(method, path, params, **kwargs):
            if path.endswith('financial-records'):
                return dict(list=[], cursor=None)
            p2_calls.append((params.get('symbol'), params.get('cursor')))
            if params.get('symbol') == 'ACEUSDT':
                if not params.get('cursor'):
                    return dict(list=[dict(positionId='bg-p1', symbol='ACEUSDT', updatedTime='1500')], cursor='c2')
                raise APIError('rejected', http_status=400, api_code='40309')
            return dict(list=[], cursor='')

        b_http.request.side_effect = bg_req_page2_delist
        acct_p2 = Accounts(CrossEx(c_http), Bitget(b_http), risk_confirmed=True)
        self.addCleanup(acct_p2.close)
        with self.assertRaises(HistoryError):
            acct_p2.program_activity({('bitget', 'ACEUSDT')}, 1000, 2000)
        self.assertEqual(p2_calls, [('ACEUSDT', None), ('ACEUSDT', 'c2')])
        self.assertEqual(acct_p2._bitget_delisted_pos_symbols, set())


if __name__ == '__main__':
    unittest.main()

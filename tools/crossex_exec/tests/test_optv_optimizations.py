"""OptV 优化与 V2 写盘/内存治理专属回归测试（覆盖去重、缓存失效、批量 V2、裁剪红线、盈利修复与 API 隔离）。"""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import patch

from tools.fill_sim.core import Book, day, dec
from tools.crossex_exec._parse import (
    coerce_finite_float,
    coerce_nonneg_float,
    coerce_pos_float,
    finite_dec,
    strict_json_loads,
    strict_nonneg_float,
    strict_pos_float,
)
from tools.crossex_exec.api_data import CROSSEX_EXCHANGES, EXCHANGES, JournalView
from tools.crossex_exec.baseline import (
    BASELINE_SAMPLE_RETENTION_SECONDS,
    RETENTION_SECONDS,
    SAMPLE_SECONDS,
    Baseline,
    cooldown_for,
    pair_key,
    pair_key_v2,
)
from tools.crossex_exec.baseline_cache import CACHE_BYTES, WindowCache, _default_cache_bytes
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.external import ExternalRegistry, checked_identity, digest
from tools.crossex_exec.limits import HardLimits
from tools.crossex_exec.ownership import ProgramOwnership, journal_positions
from tools.crossex_exec.program_risk import (
    PROGRAM_USDC_LIABILITY_GROUPS,
    journal_fingerprint,
    require_program_proof,
)
from tools.crossex_exec.settings import Settings
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import Candidate, CandidateBus, WakeHub
from test_exec import instrument


NOW = 1796690000.0


def _inst_dict(exchange='binance', base='BTC', quote='USDT', raw_symbol=None, symbol=None):
    raw = raw_symbol or (base if exchange in ('hyperliquid', 'lighter') else f'{base}{quote}')
    sym = symbol or f'{exchange.upper()}_FUTURE_{raw}_{quote}'
    return {
        'market': {'exchange': exchange, 'market_type': 'future', 'raw_symbol': raw},
        'spec': {
            'base': base, 'quote': quote, 'lot_size': '0.001', 'min_size': '0.001',
            'tick_size': '0.1', 'max_limit_size': '100',
        },
        'symbol': sym, 'tick': '0.1', 'category': 'crypto', 'canonical_base': base,
        'quantity_multiplier': '1', 'mapping_id': None, 'rule_type': None, 'default_leverage': 3,
    }


class ParseHelpersTests(unittest.TestCase):
    def test_shared_parse_helpers_strict_boundaries(self):
        self.assertEqual(strict_json_loads('{"a":1,"b":2}'), {'a': 1, 'b': 2})
        with self.assertRaises(ValueError):
            strict_json_loads('{"a":1,"a":2}')
        with self.assertRaises(TypeError):
            strict_json_loads(b'{"a":1}')
        self.assertEqual(finite_dec('1.25'), Decimal('1.25'))
        for bad in (None, True, False, 'NaN', 'Infinity', 'bad'):
            with self.assertRaises(ValueError):
                finite_dec(bad, label='custom_err')
        self.assertEqual(strict_nonneg_float(0), 0.0)
        self.assertIsNone(strict_nonneg_float(-0.1))
        self.assertIsNone(strict_nonneg_float('1.0'))
        self.assertIsNone(strict_nonneg_float(True))
        self.assertIsNone(strict_nonneg_float(10 ** 400))
        self.assertIsNone(strict_pos_float(0))
        self.assertEqual(strict_pos_float(0.5), 0.5)
        self.assertIsNone(strict_pos_float('0.5'))
        self.assertEqual(coerce_finite_float('-2.5'), -2.5)
        self.assertEqual(coerce_nonneg_float('0'), 0.0)
        self.assertIsNone(coerce_nonneg_float('-1'))
        self.assertEqual(coerce_pos_float('3.5'), 3.5)
        self.assertEqual(coerce_pos_float('0'), 0.0)


class StoreCacheAndPruningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'optv.db'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def test_cached_meta_and_settings_invalidate_across_txn_rollback_raw_sql_and_cross_conn(self):
        settings = Settings(self.store, clock=lambda: NOW)
        r0 = settings.read()
        self.assertEqual(r0['version'], 0)
        self.assertFalse(r0['fallback'])
        # 突变返回值不得污染内部缓存
        r0['values']['order_usd_max'] = 999999
        self.assertNotEqual(settings.read()['values']['order_usd_max'], 999999)

        # 事务内未提交修改可见，异常回滚后自动恢复，绝不产生脏缓存
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.store.set_meta('state', 'HALTING')
                self.assertEqual(self.store.cached_meta('state'), 'HALTING')
                self.assertIsNone(self.store.orders_version())
                self.assertIsNone(self.store.orders_pairs_version())
                raise RuntimeError('rollback')
        self.assertIsNone(self.store.cached_meta('state'))

        # 常规更新立即失效 Settings 缓存
        settings.update({'order_usd_max': 12}, source='admin_api')
        self.assertEqual(settings.read()['values']['order_usd_max'], 12)

        # 跨连接 SQLite 直接改 meta 经由 meta_revision 触发器立即可见
        with closing(sqlite3.connect(str(self.path))) as other:
            other.execute(
                "INSERT INTO meta VALUES ('state', '\"RUNNING\"') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
            )
            other.commit()
        self.assertEqual(self.store.cached_meta('state'), 'RUNNING')

        # 跨连接改 orders / pairs 立即经由 table_revision 触发器变更 orders_version 与 orders_pairs_version
        ov0 = self.store.orders_version()
        opv0 = self.store.orders_pairs_version()
        self.assertIsNotNone(ov0)
        self.assertIsNotNone(opv0)
        with closing(sqlite3.connect(str(self.path))) as other:
            other.execute("INSERT INTO orders VALUES ('ext-o1', '{\"cid\":\"ext-o1\",\"state\":\"UNSENT\"}')")
            other.commit()
        self.assertNotEqual(self.store.orders_version(), ov0)
        self.assertNotEqual(self.store.orders_pairs_version(), opv0)

        # Codex #5：即使 SQL 触发器在 store.event() 期间旁路写入 orders，orders_version 与 journal_fingerprint 也必须立即失效
        fp0 = journal_fingerprint(self.store)
        ov1 = self.store.orders_version()
        self.store.db.execute(
            """CREATE TRIGGER rogue_event_order AFTER INSERT ON events BEGIN
                   INSERT OR REPLACE INTO orders VALUES (
                       'trig-ord',
                       '{"cid":"trig-ord","state":"TERMINAL","filled":"1","reduce_only":false}'
                   );
               END"""
        )
        self.store.event('SKIP', {'reason': 'trigger_side_effect'})
        self.store.db.execute('DROP TRIGGER rogue_event_order')
        self.assertNotEqual(self.store.orders_version(), ov1)
        self.assertNotEqual(journal_fingerprint(self.store), fp0)

        # Codex #11：最新 RECONCILE 查询必须走 events_reconcile_id 部分索引（O(1)），绝不扫非 RECONCILE 行
        plan = ' '.join(
            str(r[3]) for r in self.store.db.execute(
                "EXPLAIN QUERY PLAN SELECT coalesce(max(id),0) FROM events WHERE kind='RECONCILE'"
            ).fetchall()
        )
        self.assertIn('events_reconcile_id', plan)

    def test_baseline_10h_sample_retention_keeps_24h_pair_cooldown_intact(self):
        self.assertEqual(BASELINE_SAMPLE_RETENTION_SECONDS, 36000)
        self.assertEqual(RETENTION_SECONDS, 86400)
        key = pair_key('BTC', 'binance', 'bitget')
        old_11h = NOW - 39600
        mid_8h = NOW - 28800
        recent = NOW - 60
        rows = [
            (key, int(old_11h // SAMPLE_SECONDS), old_11h, '1'),
            (key, int(mid_8h // SAMPLE_SECONDS), mid_8h, '2'),
            (key, int(recent // SAMPLE_SECONDS), recent, '3'),
        ]
        self.store.add_baseline_samples(rows, NOW)
        kept = self.store.db.execute('SELECT at FROM baseline_samples ORDER BY at').fetchall()
        self.assertEqual([r[0] for r in kept], [mid_8h, recent])

        # 24h 配对冷却仍严格使用 RETENTION_SECONDS = 86400
        cd = cooldown_for({
            'base': 'BTC', 'state': 'CLOSED', 'exit_reason': 'loss_limit', 'closed_at': NOW,
            'accounting_pending': False, 'funding_known': True, 'net_usd': '-1.0',
            'instruments': [_inst_dict('binance', 'BTC'), _inst_dict('bitget', 'BTC')],
        })
        self.assertEqual(cd, (key, NOW + 86400))

    def test_prune_old_history_protects_audit_trails_latest_reconcile_watches_and_traded_triggers(self):
        old_at = NOW - 10 * 86400
        recent_at = NOW - 3600
        # 1) 插入受保护与可清理事件
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                (old_at, None, 'SKIP', '{}'),
            )
            self.store.db.execute(
                "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                (old_at, None, 'WS_REVIEW_FAILED_CLOSED', '{}'),
            )
            self.store.db.execute(
                "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                (old_at, 'ord-1', 'SKIP', '{}'),  # cid 非空：绝不可删
            )
            self.store.db.execute(
                "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                (old_at, None, 'OPENING_PAUSED', '{}'),  # 暂停纪元：绝不可删
            )
            self.store.db.execute(
                "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                (old_at, None, 'CONFIG_CHANGED', '{}'),  # 审计：绝不可删
            )
            self.store.db.execute(
                "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                (old_at, None, 'RECONCILE', '{"seq":1}'),  # 旧 RECONCILE：可删（因后面有更新的）
            )
            self.store.db.execute(
                "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                (old_at + 10, None, 'RECONCILE', '{"seq":2}'),  # 最新 RECONCILE：哪怕超 7 天也必保留
            )
            self.store.db.execute(
                "INSERT INTO events(at,cid,kind,value) VALUES (?,?,?,?)",
                (recent_at, None, 'SKIP', '{}'),  # 7 天内：保留
            )
            # 2) 插入受保护与可清理 triggers
            self.store.db.execute(
                "INSERT INTO triggers VALUES (?,?)",
                ('t-old-skip', json.dumps({'received_at': old_at, 'skip_reason': 'review_rejected'})),
            )
            self.store.db.execute(
                "INSERT INTO triggers VALUES (?,?)",
                ('t-old-pair', json.dumps({'received_at': old_at, 'pair_id': 'p1', 'skip_reason': 'x'})),
            )
            self.store.db.execute(
                "INSERT INTO triggers VALUES (?,?)",
                ('t-old-watch', json.dumps({'received_at': old_at, 'watching': True, 'skip_reason': 'x'})),
            )
            self.store.db.execute(
                "INSERT INTO triggers VALUES (?,?)",
                ('t-old-abandoned', json.dumps({'received_at': old_at, 'abandoned_pair_id': 'p2', 'skip_reason': 'x'})),
            )
            self.store.db.execute(
                "INSERT INTO triggers VALUES (?,?)",
                ('t-recent-skip', json.dumps({'received_at': recent_at, 'skip_reason': 'review_rejected'})),
            )

        ev_del, tr_del = self.store.prune_old_history(NOW)
        self.assertEqual(ev_del, 3)  # SKIP + WS_REVIEW_FAILED_CLOSED + 旧 RECONCILE
        self.assertEqual(tr_del, 1)  # 仅 t-old-skip

        kept_ev = [(r['cid'], r['kind'], r['value']) for r in self.store.events()]
        self.assertEqual(kept_ev, [
            ('ord-1', 'SKIP', '{}'),
            (None, 'OPENING_PAUSED', '{}'),
            (None, 'CONFIG_CHANGED', '{}'),
            (None, 'RECONCILE', '{"seq":2}'),
            (None, 'SKIP', '{}'),
        ])
        kept_tr = {r[0] for r in self.store.db.execute('SELECT id FROM triggers').fetchall()}
        self.assertEqual(kept_tr, {'t-old-pair', 't-old-watch', 't-old-abandoned', 't-recent-skip'})


class V2BaselineCacheAndBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'v2.db')
        self.addCleanup(self.store.close)

    def test_window_cache_default_96m_env_override_and_v2_retain(self):
        self.assertEqual(CACHE_BYTES, 96 * 1024 * 1024)
        with patch.dict(os.environ, {'CROSSEX_BASELINE_CACHE_MB': '64'}):
            self.assertEqual(_default_cache_bytes(), 64 * 1024 * 1024)
            self.assertEqual(WindowCache().budget, 64 * 1024 * 1024)
        with patch.dict(os.environ, {'CROSSEX_BASELINE_CACHE_MB': 'bad'}):
            self.assertEqual(_default_cache_bytes(), CACHE_BYTES)

        bl = Baseline(self.store, clock=lambda: NOW)
        k_v1 = pair_key('BTC', 'binance', 'gate')
        k_v2 = pair_key_v2('ETH', 'binance', 'hyperliquid', 'ETHUSDT', 'ETH', 'USDT', 'USDC')
        k_v2_drop = pair_key_v2('SOL', 'binance', 'hyperliquid', 'SOLUSDT', 'SOL', 'USDT', 'USDC')
        obs = [
            ('ETH', 'binance', 'hyperliquid', 'ETHUSDT', 'ETH', 'USDT', 'USDC', '100', '100.2', '1.0'),
            ('SOL', 'binance', 'hyperliquid', 'SOLUSDT', 'SOL', 'USDT', 'USDC', '100', '100.2', '1.0'),
        ]
        # 写入 V1 与 V2 缓存
        bl.record({'binance': {'BTC': '50000'}, 'gate': {'BTC': '50010'}}, ('BTC',), at=NOW - 30)
        bl.record_v2(obs, now=NOW - 30)
        self.assertIn(k_v1, bl._cache.entries)
        self.assertIn(k_v2, bl._cache.entries)
        self.assertIn(k_v2_drop, bl._cache.entries)

        # V1 record() 调用 retain(include_v2=False) 绝不清空 V2 缓存
        bl.record({'binance': {'BTC': '50000'}, 'gate': {'BTC': '50012'}}, ('BTC',), at=NOW)
        self.assertIn(k_v2, bl._cache.entries)
        self.assertIn(k_v2_drop, bl._cache.entries)

        # 显式 retain(('BTC', 'ETH')) 精确按 v2|BASE|... 保留 ETH、驱逐 SOL
        bl._cache.retain(('BTC', 'ETH'))
        self.assertIn(k_v1, bl._cache.entries)
        self.assertIn(k_v2, bl._cache.entries)
        self.assertNotIn(k_v2_drop, bl._cache.entries)

    def test_record_v2_batches_writes_and_status_v2_persist_unchanged_false_is_zero_write(self):
        bl = Baseline(self.store, clock=lambda: NOW)
        obs = [
            (f'C{i}', 'binance', 'hyperliquid', f'C{i}USDT', f'C{i}', 'USDT', 'USDC', '100', '100.1', '1.0')
            for i in range(40)
        ]
        tx_count = 0
        orig_tx = self.store.transaction

        def counted_tx():
            nonlocal tx_count
            if not self.store.db.in_transaction:
                tx_count += 1
            return orig_tx()

        with patch.object(self.store, 'transaction', side_effect=counted_tx):
            written = bl.record_v2(obs, now=NOW - 30)
        self.assertEqual(written, 40)
        # 仅 1 次样本写入事务 + 1 次过期裁剪事务 + 1 次 40 键批量 save_baseline_states 事务（远小于旧版 42 次）
        self.assertLessEqual(tx_count, 4)
        self.assertEqual(len(bl._cache.entries), 40)

        # 再次调用 status_v2(..., persist_unchanged=False) 应零写库
        changes_before = self.store.db.total_changes
        st = bl.status_v2('C0', 'binance', 'hyperliquid', 'C0USDT', 'C0', 'USDT', 'USDC',
                          now=NOW, persist_unchanged=False)
        self.assertIsNotNone(st)
        self.assertEqual(self.store.db.total_changes, changes_before)


class HotPathLimitsAndOwnershipCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'limits.db')
        self.addCleanup(self.store.close)
        self.clock_now = NOW
        Settings(self.store).update({'order_usd_max': 15}, source='admin_api')
        self.store.set_meta('state', 'RUNNING')
        self.store.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '320'})
        self.store.set_meta('account_snapshot_version', 7)
        rule = {
            'symbol': 'BINANCE_FUTURE_DOGE_USDT', 'exchange_type': 'BINANCE',
            'business_type': 'FUTURE', 'tag': '', 'state': 'live', 'support_cross': 'true',
            'delist_time': '0', 'lot_size': '1', 'min_size': '1', 'tick_size': '0.0001',
            'max_limit_size': '100000',
        }
        self.store.set_meta('external_catalog', {'at': NOW, 'rules': [rule]})
        ident = checked_identity({
            'route': 'crossex', 'exchange_type': 'BINANCE', 'business': 'FUTURE',
            'symbol': 'BINANCE_FUTURE_DOGE_USDT', 'quote': 'USDT', 'dex': '',
        })
        self.store.set_meta('external_contracts', {
            digest(ident): {'identity': ident, 'rule': rule, 'forbidden': True, 'registered': True}
        })
        self.pair = {
            'id': 'p-open', 'trigger_id': 't-open', 'base': 'ETH', 'state': 'OPENING',
            'opened_at': NOW, 'entry_mode': 'maker_taker', 'maker_phase': 'POST_SENT',
            'instruments': [_inst_dict('binance', 'ETH'), _inst_dict('gate', 'ETH')],
            'config_at_open': Settings(self.store).read(),
            'maker_reservation': {
                'maker_leg': 0, 'hedge_leg': 1, 'quantity': '0.005', 'hedge_max_usd': '15',
                'reserved_leg_native_qty': ['0.005', '0.005'], 'reserved_upper_price': ['2000', '2002'],
            },
            'remaining': ['0', '0'],
        }
        self.store.pair(self.pair)
        self.store.set_meta('external_income', {
            'verified': True, 'scope': 'program', 'accounting_basis': 'own_fills_funding_marks',
            'funding_verified': True, 'funding_daily_verified': True,
            'captured_at': NOW, 'snapshot_version': 7,
            'revision': 0, 'equity_revision': 0, 'funding_ownership_revision': 0,
            'day': day(NOW), 'program_journal': journal_fingerprint(self.store),
            'external_fx': {}, 'program_daily': '0', 'program_total': '0',
            'program_upnl': '0', 'program_funding': '0', 'program_funding_total': '0',
        })
        self.snapshot = {
            'snapshot_version': 7, 'captured_at': NOW,
            'equity_by_venue': {'crossex': '500', 'bitget': '320'},
            'margins': ['10', '10'], 'liabilities': [],
            'positions': {}, 'raw_positions': {'crossex': [], 'bitget': []},
            'upnl': '0', 'upnl_by_position': {}, 'notional_by_position': {}, 'notionals': {},
            'external_fx': {},
            'raw_accounts': {
                'crossex': {
                    'assets': [
                        {'exchange_type': g[0], 'coin': g[1], 'liability': '0'}
                        for g in PROGRAM_USDC_LIABILITY_GROUPS
                    ]
                }
            },
        }
        self.intent = {
            'cid': 'm-1', 'pair_id': 'p-open', 'leg': 0,
            'instrument': self.pair['instruments'][0], 'side': 'buy', 'position_side': 'long',
            'reduce_only': False, 'role': 'maker_open', 'quantity': '0.005', 'price': '2000',
        }

    def test_check_order_zero_writes_when_unchanged_and_still_halts_on_loss_or_new_order(self):
        limits = HardLimits(self.store, lambda: self.snapshot, clock=lambda: self.clock_now)
        limits.check_equity(self.snapshot, persist_unchanged=True)

        changes_before = self.store.db.total_changes
        limits.check_order(self.intent)
        limits.check_order(self.intent)
        self.assertEqual(self.store.db.total_changes, changes_before)

        # 新写入一笔已成交订单后，journal_fingerprint 与 journal_positions 缓存立即失效，拒绝旧证明
        fp_before = journal_fingerprint(self.store)
        self.store.save_order({
            'cid': 'ord-fill-1', 'pair_id': 'p-open', 'leg': 0,
            'instrument': self.pair['instruments'][0], 'side': 'buy', 'position_side': 'long',
            'reduce_only': False, 'state': 'TERMINAL', 'quantity': '0.005', 'filled': '0.005',
            'price': '2000', 'vwap': '2000', 'accounting_pending': False, 'created_at': NOW,
        })
        self.assertNotEqual(journal_fingerprint(self.store), fp_before)
        self.assertIn('crossex|BINANCE_FUTURE_ETHUSDT_USDT|long', journal_positions(self.store))
        with self.assertRaises(ValueError) as ctx:
            limits.check_order(self.intent)
        self.assertEqual(str(ctx.exception), 'external_income_unverifiable')

        # 权益止损击穿时 persist_unchanged=False 仍必须原子写 HALTING 并拒绝下单
        inc = self.store.meta('external_income')
        inc['program_journal'] = journal_fingerprint(self.store)
        inc['program_total'] = '-200'
        self.store.set_meta('external_income', inc)
        with self.assertRaises(ValueError) as ctx:
            limits.check_order(self.intent)
        self.assertEqual(str(ctx.exception), 'account_equity_halt')
        self.assertEqual(self.store.meta('state'), 'HALTING')

    def test_external_registry_owner_cache_invalidates_on_new_order(self):
        ext = ExternalRegistry(self.store, clock=lambda: NOW)
        ext.split(self.snapshot)
        # 第二次命中缓存不再重复全扫，但插入冲突订单后立即失效并拒绝
        self.store.save_order({
            'cid': 'conflict-doge', 'pair_id': 'p-x', 'leg': 0,
            'instrument': _inst_dict('binance', 'DOGE', raw_symbol='DOGEUSDT', symbol='BINANCE_FUTURE_DOGE_USDT'),
            'side': 'buy', 'position_side': 'long', 'reduce_only': False, 'state': 'TERMINAL',
            'quantity': '10', 'filled': '10', 'price': '0.1', 'vwap': '0.1', 'accounting_pending': False,
        })
        with self.assertRaises(ValueError):
            ext.split(self.snapshot)


class ProfitabilityAndApiDataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'api.db'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def test_stale_book_value_error_maps_to_book_stale_not_failed_closed(self):
        # 直接构造最小 Engine 路径验证 ValueError('stale_book') 归类为 book_stale 且不写 WS_REVIEW_FAILED_CLOSED
        class _Dummy:
            pass

        eng = object.__new__(Engine)
        eng.store = self.store
        eng.clock = lambda: NOW
        eng.ws_counts = __import__('collections').Counter()
        inst_a, inst_b = instrument('binance'), instrument('gate')
        eng.ws_markets = {inst_a.market.key: inst_a, inst_b.market.key: inst_b}
        eng.market = type('M', (), {'mapping': dict(eng.ws_markets)})()
        eng.external = ExternalRegistry(self.store, clock=lambda: NOW)
        eng.opening_limits = type('OL', (), {'restricted': lambda self_, v: self_})()
        eng.phase3_mode = 3
        eng._watch = {}
        eng._watch_recent_until = {}
        eng._last_stop_mtime_ns = None
        eng._stop_epoch = 0
        eng.settings = Settings(self.store, clock=lambda: NOW)
        eng.can_open = lambda: True
        eng._current_pause_epoch = lambda: 0
        eng._record_ws_review_failure = lambda cand, err: self.store.event('WS_REVIEW_FAILED_CLOSED', {'err': str(err)})
        eng._observe_stop_file = lambda: None
        eng._review_entry = lambda *a, **kw: (_ for _ in ()).throw(ValueError('stale_book'))

        cand = Candidate(inst_a.market.key, inst_b.market.key, NOW, NOW, NOW, (0.01, 0.01, 0.01), None)
        # 触发 _review_claimed 异常归类分支，验证 ValueError('stale_book') 归类为 book_stale
        with patch.object(eng, '_open_gate_block_reason', return_value=None), \
             patch.object(eng, '_runtime_current', return_value=True), \
             patch.object(eng, '_check_review_risk', side_effect=ValueError('stale_book')):
            eng._review_claimed({'id': 'ws-1'}, NOW, candidate=cand)
        self.assertEqual(eng.ws_counts['book_stale'], 1)
        self.assertEqual(eng.ws_counts['review_failed_closed'], 0)
        self.assertEqual([e for e in self.store.events() if e['kind'] == 'WS_REVIEW_FAILED_CLOSED'], [])

    def test_step_maker_notifies_hub_on_hedge_to_reducing_transition(self):
        hub = WakeHub()
        bus = CandidateBus(hub=hub)
        ws_stub = type('WsStub', (), {'bus': bus})()
        eng = object.__new__(Engine)
        eng.store = self.store
        eng.ws_books = ws_stub
        eng._maker_step_lock = __import__('threading').Lock()
        eng._coordinator_lock = __import__('threading').RLock()
        pair = {
            'id': 'pm-1', 'state': 'OPENING', 'entry_mode': 'maker_taker',
            'maker_phase': 'HEDGE_PENDING', 'remaining': ['1', '0'],
        }
        self.store.pair(pair)
        eng.active_maker_pair = lambda: self.store.get_pair('pm-1')

        def fake_step(p, urgent=False):
            p['maker_phase'] = 'REDUCING'
            return None

        eng._step_maker = fake_step
        seq0 = hub.wake_seq
        self.assertTrue(eng.step_maker())
        seq1, kinds = hub.wait_next(seq0, timeout=0)
        self.assertGreater(seq1, seq0)
        self.assertIn('maker_step', kinds)

        # 状态无推进时（例如等待远端仓位同步）不再重复唤醒，杜绝忙等自旋
        eng._step_maker = lambda p, urgent=False: None
        self.assertTrue(eng.step_maker())
        seq2, kinds2 = hub.wait_next(seq1, timeout=0)
        self.assertEqual(seq2, seq1)
        self.assertEqual(kinds2, frozenset())

        # Codex #8：REDUCING 阶段若仅更新 remote_captured_at（如 roll_daily_upnl 失败），绝不触发连续自唤醒
        def only_timestamp(p, urgent=False):
            p['remote_captured_at'] = NOW + 1
            return None

        eng._step_maker = only_timestamp
        self.assertTrue(eng.step_maker())
        seq3, kinds3 = hub.wait_next(seq2, timeout=0)
        self.assertEqual(seq3, seq2)
        self.assertEqual(kinds3, frozenset())

    def test_api_data_excludes_unfilled_maker_cancels_from_summary_stats_and_supports_dex_exchanges(self):
        self.assertIn('hyperliquid', EXCHANGES)
        self.assertIn('lighter', EXCHANGES)
        self.assertEqual(
            CROSSEX_EXCHANGES,
            ('gate', 'binance', 'bybit', 'okx', 'aster', 'hyperliquid', 'lighter'),
        )

        # 1) 真实盈利成交（Binance USDT + Hyperliquid USDC）
        hl_inst = _inst_dict('hyperliquid', 'ETH', quote='USDC', raw_symbol='ETH', symbol='HYPERLIQUID_FUTURE_ETH_USDC')
        bn_inst = _inst_dict('binance', 'ETH', quote='USDT', raw_symbol='ETHUSDT', symbol='BINANCE_FUTURE_ETHUSDT_USDT')
        real_pair = dict(
            id='p-real', trigger_id='t-real', base='ETH', state='CLOSED', entry_mode='maker_taker',
            maker_cid='real-open-0', maker_phase='DONE',
            opened_at=NOW - 120, closed_at=NOW - 10, instruments=[bn_inst, hl_inst],
            remaining=['0', '0'], accounting_pending=False, funding_known=True,
            net_usd='1.50', exit_reason='converged', single_failure=False, M_final='1', H_filled='1',
        )
        self.store.pair(real_pair)
        for leg, px in enumerate(('2000', '2005')):
            self.store.save_order(dict(
                cid=f'real-open-{leg}', pair_id='p-real', leg=leg, reduce_only=False,
                role='maker_open' if leg == 0 else 'hedge_open',
                state='TERMINAL', filled='1', vwap=px, fee='0.10', accounting_pending=False,
            ))
            self.store.save_order(dict(
                cid=f'real-close-{leg}', pair_id='p-real', leg=leg, reduce_only=True,
                state='TERMINAL', filled='1', vwap='2002', fee='0.10', accounting_pending=False,
            ))

        # 2) 零成交 Maker 撤单（M_final=0, H_filled=0, maker_ttl）
        cancel_pair = dict(
            id='p-cancel', trigger_id='t-cancel', base='ETH', state='CLOSED', entry_mode='maker_taker',
            maker_cid='cancel-open-0', maker_phase='DONE',
            opened_at=NOW - 50, closed_at=NOW - 40, instruments=[bn_inst, hl_inst],
            remaining=['0', '0'], accounting_pending=False, funding_known=True,
            net_usd='0', exit_reason='maker_ttl', cancel_reason='maker_ttl',
            single_failure=False, M_final='0', H_filled='0',
        )
        self.store.pair(cancel_pair)
        self.store.save_order(dict(
            cid='cancel-open-0', pair_id='p-cancel', leg=0, reduce_only=False, role='maker_open',
            state='TERMINAL', filled='0', vwap=None, fee='0', accounting_pending=False,
        ))

        # 2b) Codex #10：下单即 post_only_rejected（父单未写 accounting_pending），必须归为零成交撤单并从汇总剔除
        rej_pair = dict(
            id='p-post-rej', trigger_id='t-post-rej', base='ETH', state='CLOSED', entry_mode='maker_taker',
            maker_cid='rej-open-0', maker_phase='DONE',
            opened_at=NOW - 45, closed_at=NOW - 44, instruments=[bn_inst, hl_inst],
            exit_reason='post_only_rejected',
        )
        self.store.pair(rej_pair)
        self.store.save_order(dict(
            cid='rej-open-0', pair_id='p-post-rej', leg=0, reduce_only=False, role='maker_open',
            state='REJECTED', filled='0', vwap=None, fee='0', accounting_pending=False,
            post_only_cancelled=True,
        ))

        # 3) 记账异常 / 单腿异常 / 缺失 Maker 订单 + UNKNOWN 对冲腿：绝不可被误判为零成交撤单，filled=None 且保留在汇总中
        incident_pair = dict(
            id='p-inc', trigger_id='t-inc', base='ETH', state='CLOSED', entry_mode='maker_taker',
            maker_cid='inc-open-0', maker_phase='DONE',
            opened_at=NOW - 30, closed_at=NOW - 20, instruments=[bn_inst, hl_inst],
            remaining=['0', '0'], accounting_pending=False, funding_known=True,
            net_usd='-0.50', exit_reason='one_leg', single_failure=True, M_final='0', H_filled='0',
        )
        self.store.pair(incident_pair)
        self.store.save_order(dict(
            cid='inc-open-0', pair_id='p-inc', leg=0, reduce_only=False, role='maker_open',
            state='TERMINAL', filled='0', vwap=None, fee='0', accounting_pending=False,
        ))

        orphan_pair = dict(
            id='p-orphan', trigger_id='t-orphan', base='ETH', state='CLOSED', entry_mode='maker_taker',
            maker_cid='missing-maker-cid', maker_phase='DONE',
            opened_at=NOW - 25, closed_at=NOW - 22, instruments=[bn_inst, hl_inst],
            remaining=['0', '0'], accounting_pending=False, funding_known=True,
            net_usd='0', exit_reason='maker_ttl', M_final='0', H_filled='0',
        )
        self.store.pair(orphan_pair)
        self.store.save_order(dict(
            cid='orphan-hedge-1', pair_id='p-orphan', leg=1, reduce_only=False, role='hedge_open',
            state='UNKNOWN', filled='0', vwap=None, fee='0', accounting_pending=False,
        ))

        # 4) Codex #14：taker_taker 入场模式必须原样输出，不可投影为 None
        tt_pair = dict(
            id='p-tt', trigger_id='t-tt', base='ETH', state='CLOSED', entry_mode='taker_taker',
            opened_at=NOW - 15, closed_at=NOW - 5, instruments=[bn_inst, hl_inst],
            remaining=['0', '0'], accounting_pending=False, funding_known=True,
            net_usd='0.20', exit_reason='converged', single_failure=False,
        )
        self.store.pair(tt_pair)
        self.store.save_order(dict(
            cid='tt-open-0', pair_id='p-tt', leg=0, reduce_only=False,
            state='TERMINAL', filled='1', vwap='2000', fee='0.05', accounting_pending=False,
        ))

        view = JournalView(self.path, {'CROSSEX_STOP_FILE': str(Path(self.tmp.name) / 'STOP')}, clock=lambda: NOW)
        summary = view.get('summary', {})
        # summary 与 stats 必须排除 p-cancel 与 p-post-rej（保留 p-real、p-inc、p-orphan、p-tt 共 4 笔）
        self.assertEqual(summary['total']['trades'], 4)
        self.assertEqual(summary['total']['wins'], 2)
        self.assertAlmostEqual(summary['total']['net_usd'], 1.20)

        stats = view.get('stats', {'days': '7'})
        self.assertEqual(stats['n'], 4)

        # trades 保留全部 6 条并准确标注三态 filled / cancel_reason / entry_mode
        trades = {r['id']: r for r in view.get('trades', {})}
        self.assertEqual(set(trades), {'p-real', 'p-cancel', 'p-post-rej', 'p-inc', 'p-orphan', 'p-tt'})
        self.assertEqual(trades['p-real']['pair'], 'binance|hyperliquid')
        self.assertEqual(trades['p-real']['symbol'], 'ETHUSDT')
        self.assertTrue(trades['p-real']['filled'])
        self.assertIsNone(trades['p-real']['cancel_reason'])
        self.assertEqual(trades['p-real']['entry_mode'], 'maker_taker')
        self.assertFalse(trades['p-cancel']['filled'])
        self.assertEqual(trades['p-cancel']['cancel_reason'], 'maker_ttl')
        self.assertFalse(trades['p-post-rej']['filled'])
        self.assertEqual(trades['p-post-rej']['cancel_reason'], 'post_only_rejected')
        self.assertIsNone(trades['p-inc']['filled'])
        self.assertIsNone(trades['p-inc']['cancel_reason'])
        self.assertIsNone(trades['p-orphan']['filled'])
        self.assertIsNone(trades['p-orphan']['cancel_reason'])
        self.assertTrue(trades['p-tt']['filled'])
        self.assertEqual(trades['p-tt']['entry_mode'], 'taker_taker')

        # Codex #14：同属 CrossEx 路由的 Gate 与 Hyperliquid 费率存在分歧时，crossex_taker 必须诚实返回 None
        self.store.set_meta('actual_fees', {
            'at': NOW,
            'rates': {
                'gate|future|BTCUSDT': '.00048',
                'hyperliquid|future|ETH': '.00030',
                'bitget|future|BTCUSDT': '.0006',
            },
        })
        fees = view.get('summary', {})['fees']
        self.assertEqual(fees, {'crossex_taker': None, 'bitget_taker': 0.0006})

        # 全部 CrossEx 路由费率一致时正常聚合发布
        self.store.set_meta('actual_fees', {
            'at': NOW,
            'rates': {
                'gate|future|BTCUSDT': '.00048',
                'hyperliquid|future|ETH': '.00048',
                'bitget|future|BTCUSDT': '.0006',
            },
        })
        self.assertEqual(view.get('summary', {})['fees'], {'crossex_taker': 0.00048, 'bitget_taker': 0.0006})


class CodexR1AdversarialRegressionTests(unittest.TestCase):
    """逐项固化 Codex R1 复审定位的全部高/中/低危并发、时钟回拨、hook 与精度边界回归。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'r1_adv.db'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def _base_snapshot(self, ver=7, eq_cx='500', eq_bg='500', positions=None):
        return dict(
            snapshot_version=ver, captured_at=NOW,
            equity_by_venue={'crossex': eq_cx, 'bitget': eq_bg},
            liabilities=[], margins=['10', '10'],
            positions=positions or {}, notionals={},
            upnl='0', upnl_by_position={}, external_fx={},
            raw_positions={'crossex': [], 'bitget': []},
            raw_accounts={'crossex': {'assets': []}, 'bitget': {}},
        )

    def test_r1_1_refresh_accounts_commits_equity_halt_before_downstream_failure(self):
        import threading
        from collections import deque
        eng = Engine.__new__(Engine)
        eng.store = self.store
        eng.clock = lambda: NOW
        eng.limits = HardLimits(self.store, lambda: self._base_snapshot(eq_cx='300'),
                                config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        eng.stops = eng.limits.stops
        eng.risk = 'RUN'
        eng.last_reconcile = NOW
        eng._closed = False
        eng._lifecycle_lock = threading.RLock()
        eng._account_refresh_seq = 0
        eng._account_published_seq = 0
        eng._pending_ownership = threading.local()
        eng._refresh_timing_local = threading.local()
        eng._account_read_durations = deque(maxlen=16)
        eng._equity_admin_active = False
        eng._account_fresh_streak = 0
        eng._liability_clear_streak = 0
        eng.account_cache = type('FakeCache', (), {
            'version': 1,
            'publish': lambda self_c, snap, started, on_publish=None: on_publish() if on_publish else None,
            'invalidate': lambda self_c: None,
        })()
        eng.read_account_snapshot = lambda: self._base_snapshot(eq_cx='300')
        eng._has_inflight_open = lambda: False
        eng.alert = lambda *a, **kw: None
        eng.preserve_account_failure = lambda err: self.store.set_meta('account_snapshot_error', str(err))
        eng._record_refresh_timing = lambda t, **kw: t

        self.store.set_meta('state', 'RUNNING')
        self.store.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        # 故意写入缺少 'day' 的 daily_upnl 使 roll_daily_upnl 抛 KeyError
        self.store.set_meta('daily_upnl', {'baseline': '0'})

        eng.refresh_accounts()
        # EQUITY_HALT 与 HALTING 必须已独立提交，绝不可被 roll_daily_upnl 异常回滚
        self.assertEqual(self.store.meta('state'), 'HALTING')
        self.assertEqual(self.store.meta('halt_reason'), 'account_equity_drop')
        self.assertTrue(any(e['kind'] == 'EQUITY_HALT' for e in self.store.events()))

    def test_r1_2_check_order_rejects_concurrently_revoked_snapshot_version(self):
        snap = self._base_snapshot(ver=7)
        self.store.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        self.store.set_meta('account_snapshot_version', 7)
        self.store.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            snapshot_version=7, revision=0, equity_revision=0, funding_ownership_revision=0,
            day=day(NOW), captured_at=NOW, program_journal=journal_fingerprint(self.store),
            program_daily='0', program_total='0', external_fx={},
        ))
        limits = HardLimits(self.store, lambda: snap, clock=lambda: NOW)
        orig_ce = limits._check_equity

        def mutate_ver_after_ce(s, **kw):
            res = orig_ce(s, **kw)
            with closing(sqlite3.connect(str(self.path))) as other:
                other.execute(
                    "INSERT INTO meta VALUES ('account_snapshot_version','8') "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
                )
                other.commit()
            return res

        limits._check_equity = mutate_ver_after_ce
        intent = dict(
            cid='ord-rev-check', pair_id='p-rev', leg=0, reduce_only=False,
            instrument=_inst_dict('binance', 'BTC'), position_side='long',
            quantity='0.001', price='10000',
        )
        with self.assertRaisesRegex(ValueError, 'external_income_unverifiable'):
            limits.check_order(intent)

    def test_r1_3_exposure_retries_when_concurrent_conn_inserts_intent_cid(self):
        snap = self._base_snapshot(ver=1)
        inst = _inst_dict('binance', 'BTC')
        for idx in range(4):
            self.store.save_order(dict(
                cid=f'sent-{idx}', pair_id=f'p-{idx}', leg=0, reduce_only=False,
                state='SENT', filled='0', quantity='147.5', price='1',
                instrument=inst, position_side='long',
            ))
        limits = HardLimits(self.store, lambda: snap, clock=lambda: NOW)
        # 预热缓存（590 USD）
        self.assertEqual(limits.exposure(snap), Decimal('590'))

        intent = dict(
            cid='new-cid-15', pair_id='p-new', leg=0, reduce_only=False,
            state='SENT', filled='0', quantity='15', price='1',
            instrument=inst, position_side='long',
        )
        # 真实并发探针（R1 #3 + R2 #5）：预热 590 USD 缓存，在透传 store.order() 前由第二连接插入 15 USD 新 CID，
        # 单一只读 MVCC 快照保证不会混合新旧视图，精确计算 605 USD 并触发 total_notional_limit。
        inserted = {'done': False}
        orig_order = self.store.order

        def passthrough_order_with_race(cid):
            if cid == 'new-cid-15' and not inserted['done']:
                inserted['done'] = True
                with closing(sqlite3.connect(str(self.path))) as other:
                    other.execute("INSERT INTO orders VALUES (?,?)", ('new-cid-15', json.dumps(intent)))
                    other.commit()
            return orig_order(cid)

        with patch.object(self.store, 'order', side_effect=passthrough_order_with_race):
            total = limits.exposure(snap, intent)
        self.assertEqual(total, Decimal('605'))

        # R2 #5：覆盖 iter_orders 注入 600 USD 挂单时必须走 iter_orders 数据源，绝不可被 exposure_rows 绕过
        injected = dict(
            cid='hook-600', pair_id='p-hook', leg=0, reduce_only=False,
            state='SENT', filled='0', quantity='600', price='1',
            instrument=inst, position_side='long',
        )
        with patch.object(self.store, 'iter_orders', return_value=iter([injected])) as mock_iter:
            exp_val = limits.exposure(snap, dict(intent, cid='other-10', quantity='10'))
        self.assertGreaterEqual(mock_iter.call_count, 1)
        self.assertEqual(exp_val, Decimal('610'))

    def test_r1_4_and_12_prune_rechecks_concurrent_mutations_reverse_pair_fk_and_reused_tail_rowid(self):
        old_at = NOW - 10 * 86400
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO events(id,at,cid,kind,value) VALUES (1,?,NULL,'SKIP','{}')", (old_at,)
            )
            self.store.db.execute(
                "INSERT INTO triggers VALUES ('t-race', ?)",
                (json.dumps({'received_at': old_at, 'skip_reason': 'x'}),),
            )
            self.store.db.execute(
                "INSERT INTO triggers VALUES ('t-linked', ?)",
                (json.dumps({'received_at': old_at, 'skip_reason': 'x'}),),
            )
            self.store.db.execute(
                "INSERT INTO pairs VALUES ('p-linked', ?)",
                (json.dumps({'id': 'p-linked', 'trigger_id': 't-linked', 'state': 'CLOSED'}),),
            )
        # 在删除事务执行前，模拟第二连接把事件改为受保护审计行、把 t-race 改为 watching=true
        orig_tx = self.store.transaction

        class _RaceTx:
            def __init__(self, path):
                self.path = path
                self.raced = False

            def __call__(self):
                if not self.raced:
                    self.raced = True
                    with closing(sqlite3.connect(str(self.path))) as other:
                        other.execute("UPDATE events SET cid='c1', kind='OPENING_PAUSED' WHERE id=1")
                        other.execute(
                            "UPDATE triggers SET value=json_set(value,'$.watching',json('true')) WHERE id='t-race'"
                        )
                        other.commit()
                return orig_tx()

        self.store.transaction = _RaceTx(self.path)
        try:
            pe, pt = self.store.prune_old_history(NOW)
        finally:
            del self.store.transaction
        self.assertEqual((pe, pt), (0, 0))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM events WHERE id=1").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM triggers WHERE id='t-race'").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM triggers WHERE id='t-linked'").fetchone()[0], 1)

        # Codex #12：保留 rowid 1、裁剪尾部 rowid 2 后再插入新 trigger（SQLite 复用 rowid 2），下一轮必须正常裁剪
        fresh_store = Store(Path(self.tmp.name) / 'rowid_reuse.db')
        self.addCleanup(fresh_store.close)
        with fresh_store.transaction():
            fresh_store.db.execute(
                "INSERT INTO triggers VALUES ('t-keep-1', ?)",
                (json.dumps({'received_at': old_at, 'pair_id': 'p1'}),),
            )
            fresh_store.db.execute(
                "INSERT INTO triggers VALUES ('t-tail-2', ?)",
                (json.dumps({'received_at': old_at, 'skip_reason': 'old'}),),
            )
        self.assertEqual(fresh_store.prune_old_history(NOW), (0, 1))
        with fresh_store.transaction():
            fresh_store.db.execute(
                "INSERT INTO triggers VALUES ('t-reused-2', ?)",
                (json.dumps({'received_at': old_at + 1, 'skip_reason': 'reused'}),),
            )
        self.assertEqual(fresh_store.prune_old_history(NOW), (0, 1))
        self.assertEqual([r[0] for r in fresh_store.db.execute("SELECT id FROM triggers").fetchall()], ['t-keep-1'])

    def test_r1_6_class_level_hooks_and_iter_orders_hook_never_bypassed(self):
        # 1) 类级 Store.meta hook 不可被 Settings.read 绕过
        settings = Settings(self.store, clock=lambda: NOW)
        settings.read()  # 预热缓存
        meta_calls = []
        orig_meta = Store.meta

        def spy_meta(self_s, key, default=None):
            meta_calls.append(key)
            return orig_meta(self_s, key, default)

        with patch.object(Store, 'meta', spy_meta):
            settings.read()
        self.assertIn('runtime_config', meta_calls)

        # 2) 类级 HardLimits.check_equity hook 不可被 check_order 绕过
        snap = self._base_snapshot(ver=1)
        self.store.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        limits = HardLimits(self.store, lambda: snap, clock=lambda: NOW)
        eq_calls = []

        def deny_equity(self_l, s):
            eq_calls.append(True)
            raise ValueError('class_hook_denied')

        intent = dict(
            cid='cls-hook', pair_id='p-cls', leg=0, reduce_only=False,
            instrument=_inst_dict('binance', 'BTC'), position_side='long',
            quantity='0.001', price='10000',
        )
        with patch.object(HardLimits, 'check_equity', deny_equity):
            with self.assertRaisesRegex(ValueError, 'class_hook_denied'):
                limits.check_order(intent)
        self.assertEqual(len(eq_calls), 1)

        # 3) ExternalRegistry.split 预热后注入实例 iter_orders 冲突，不可被 _no_owner_cache 绕过
        ident = checked_identity(dict(
            route='crossex', exchange_type='BINANCE', business='FUTURE',
            symbol='BINANCE_FUTURE_ETHUSDT_USDT', quote='USDT', dex='',
        ))
        rule = dict(
            symbol=ident['symbol'], exchange_type='BINANCE', business_type='FUTURE', tag='',
            state='live', support_cross='true', delist_time='0',
            lot_size='0.001', min_size='0.001', tick_size='0.1', max_limit_size='100',
        )
        self.store.set_meta('external_catalog', dict(at=NOW, rules=[rule]))
        self.store.set_meta('external_contracts', {
            digest(ident): dict(identity=ident, rule=rule, forbidden=True, registered=True),
        })
        reg = ExternalRegistry(self.store, clock=lambda: NOW)
        reg.split(snap)  # 预热 _no_owner_cache
        conflict_order = dict(instrument=_inst_dict('binance', 'ETH', symbol=ident['symbol']))
        with patch.object(self.store, 'iter_orders', return_value=iter([conflict_order])) as mock_iter:
            with self.assertRaises(ValueError):
                reg.split(snap)
            self.assertGreaterEqual(mock_iter.call_count, 1)

    def test_r1_7_decimal_context_prec_does_not_poison_ownership_or_exposure_cache(self):
        inst = _inst_dict('binance', 'BTC')
        self.store.save_order(dict(
            cid='dec-o1', pair_id='p-dec', leg=0, reduce_only=False,
            state='TERMINAL', filled='1.251', quantity='1.251', price='10',
            instrument=inst, position_side='long',
        ))
        key = 'crossex|BINANCE_FUTURE_BTCUSDT_USDT|long'
        self.store.set_meta('account_snapshot', {'positions': {key: '1.29'}})
        # 即使在 prec=2 下也固定使用高安全精度聚合，绝不舍入为 1.3
        with localcontext() as ctx:
            ctx.prec = 2
            self.assertEqual(journal_positions(self.store)[key], Decimal('1.251'))
        self.assertEqual(journal_positions(self.store)[key], Decimal('1.251'))
        ownership = ProgramOwnership(self.store, clock=lambda: NOW)
        with self.assertRaisesRegex(ValueError, 'external_contract_forbidden'):
            ownership.check_order(dict(instrument=inst, reduce_only=False))

        # R2 #7：localcontext(prec=4) 下单腿 150.01 与总敞口 600.01 仍必须被硬上限精准拒绝
        snap = self._base_snapshot(ver=1)
        self.store.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        self.store.set_meta('account_snapshot_version', 1)
        limits = HardLimits(self.store, lambda: snap, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        over_leg = dict(
            cid='leg-150-01', pair_id='p-leg', leg=0, reduce_only=False,
            instrument=inst, position_side='long', quantity='1', price='150.01',
        )
        with localcontext() as ctx:
            ctx.prec = 4
            with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
                limits.check_order(over_leg)
        for idx in range(4):
            self.store.save_order(dict(
                cid=f'cap-{idx}', pair_id=f'p-cap-{idx}', leg=0, reduce_only=False,
                state='SENT', filled='0', quantity='150', price='1',
                instrument=inst, position_side='long',
            ))
        over_tot = dict(
            cid='tot-001', pair_id='p-tot', leg=0, reduce_only=False,
            instrument=inst, position_side='long', quantity='0.01', price='1',
        )
        with localcontext() as ctx:
            ctx.prec = 4
            self.assertGreater(limits.exposure(snap, over_tot), Decimal('600'))
            with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
                limits.check_order(over_tot)

    def test_r2_savepoint_rollback_preserves_cooldown_and_prune_search_plans_and_duplicate_keys(self):
        # R2 #4：SAVEPOINT 回滚 save_order(SENT) 后写入真实拒单，绝不可漏掉 1h 单合约冷却
        self.assertEqual(self.store.instrument_cooldowns(), {})
        inst = _inst_dict('binance', 'BTC')
        with self.store.transaction():
            self.store.db.execute('SAVEPOINT sp1')
            self.store.save_order(dict(
                cid='sp-sent', pair_id='p-sp', leg=0, reduce_only=False,
                state='SENT', filled='0', quantity='1', price='100',
                instrument=inst, position_side='long',
            ))
            self.store.db.execute('ROLLBACK TO sp1')
            self.store.db.execute('RELEASE sp1')
        self.store.save_order(dict(
            cid='real-rej', pair_id='p-rej', leg=0, reduce_only=False,
            state='REJECTED', rejected=True, filled='0', quantity='1', price='100',
            created_at=NOW - 0.2, sent_persisted_ms=(NOW - 0.1) * 1000.0,
            sent_ms=(NOW - 0.05) * 1000.0, terminal_ms=NOW * 1000.0,
            accounting_pending=False,
            instrument=inst, position_side='long', reason='exchange_rejected',
        ))
        cds = self.store.instrument_cooldowns()
        self.assertIn('binance|future|BTCUSDT', cds)

        # R2 #9：pairs_trigger_id_text 在候选与删除两条查询中均为 SEARCH 而非 SCAN
        for sql, params in (
            ("EXPLAIN QUERY PLAN SELECT t.rowid, t.id, EXISTS(SELECT 1 FROM pairs p "
             "WHERE CAST(json_extract(p.value,'$.trigger_id') AS TEXT)=t.id "
             "AND json_extract(p.value,'$.trigger_id') IS NOT NULL) FROM triggers t WHERE t.rowid > 0 ORDER BY t.rowid LIMIT 512", ()),
            ("EXPLAIN QUERY PLAN SELECT 1 FROM pairs p "
             "WHERE CAST(json_extract(p.value,'$.trigger_id') AS TEXT)=? "
             "AND json_extract(p.value,'$.trigger_id') IS NOT NULL LIMIT 1", ('t1',)),
        ):
            plan = ' '.join(str(r[3]) for r in self.store.db.execute(sql, params).fetchall())
            self.assertIn('SEARCH p USING INDEX pairs_trigger_id_text', plan)
            self.assertNotIn('SCAN p', plan)

        # R2 #8 + #10：重复 watching 键绝不误删、损坏事件 at='bad' 不阻挡后续事件、watching=null 正常清理
        old_at = NOW - 10 * 86400
        with self.store.transaction():
            self.store.db.execute("INSERT INTO events(at,cid,kind,value) VALUES ('bad',NULL,'SKIP','{}')")
            self.store.db.execute("INSERT INTO events(at,cid,kind,value) VALUES (?,NULL,'SKIP','{}')", (old_at,))
            self.store.db.execute(
                "INSERT INTO triggers VALUES ('t-dup-watch', ?)",
                ('{"received_at":' + str(old_at) + ',"skip_reason":"x","watching":false,"watching":true}',),
            )
            self.store.db.execute(
                "INSERT INTO triggers VALUES ('t-null-watch', ?)",
                (json.dumps({'received_at': old_at, 'skip_reason': 'x', 'watching': None}),),
            )
        pe, pt = self.store.prune_old_history(NOW)
        self.assertEqual((pe, pt), (1, 1))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM triggers WHERE id='t-dup-watch'").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM triggers WHERE id='t-null-watch'").fetchone()[0], 0)

    def test_r2_proof_atomic_snapshot_equity_halt_ttl_and_usdc_bad_ts_isolation(self):
        # R2 #2 + #3：最终证明复核同时执行权益跌幅停机与读取后 10s TTL 校验
        now_box = [NOW]
        snap = self._base_snapshot(ver=7)
        self.store.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        self.store.set_meta('account_snapshot_version', 7)
        self.store.set_meta('runtime_config', {'version': 1, 'values': {'max_equity_drop_usd': 10}})
        fp = journal_fingerprint(self.store)
        self.store.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            snapshot_version=7, revision=0, equity_revision=0, funding_ownership_revision=0,
            day=day(NOW), captured_at=NOW, program_journal=fp,
            program_daily='0', program_total='0', external_fx={},
        ))
        limits = HardLimits(self.store, lambda: snap, clock=lambda: now_box[0])
        orig_ce = limits._check_equity

        def drop_equity_after_ce(s, **kw):
            res = orig_ce(s, **kw)
            with closing(sqlite3.connect(str(self.path))) as other:
                inc = dict(
                    verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                    snapshot_version=7, revision=0, equity_revision=0, funding_ownership_revision=0,
                    day=day(NOW), captured_at=NOW, program_journal=fp,
                    program_daily='-11', program_total='-11', external_fx={},
                )
                other.execute(
                    "INSERT INTO meta VALUES ('external_income',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps(inc),),
                )
                other.commit()
            return res

        limits._check_equity = drop_equity_after_ce
        intent = dict(
            cid='eq-drop-ord', pair_id='p-eq', leg=0, reduce_only=False,
            instrument=_inst_dict('binance', 'BTC'), position_side='long',
            quantity='0.001', price='10000',
        )
        with self.assertRaisesRegex(ValueError, 'account_equity_halt'):
            limits.check_order(intent)
        self.assertEqual(self.store.meta('state'), 'HALTING')

        # R2 #3b：读前 9s、读取期间推进 2s（到达 11s）必须被后置 TTL 拒绝
        self.store.set_meta('state', 'RUNNING')
        self.store.set_meta('stop_locks', {})
        self.store.set_meta('stop_reason', None)
        self.store.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            snapshot_version=7, revision=0, equity_revision=0, funding_ownership_revision=0,
            day=day(NOW), captured_at=NOW - 9, program_journal=fp,
            program_daily='0', program_total='0', external_fx={},
        ))
        limits._check_equity = orig_ce
        orig_rs = __import__('tools.crossex_exec.limits', fromlist=['risk_settings']).risk_settings
        with patch('tools.crossex_exec.limits.risk_settings', side_effect=lambda st: (now_box.__setitem__(0, NOW + 2), orig_rs(st))[1]):
            with self.assertRaisesRegex(ValueError, 'external_income_unverifiable'):
                limits.check_order(intent)

        # R2 #6：Lighter 坏 fill_ms 绝不可阻断 Hyperliquid 零负债锚点推进
        hl_inst = _inst_dict('hyperliquid', 'ETH', quote='USDC', raw_symbol='ETH', symbol='HYPERLIQUID_FUTURE_ETH_USDC')
        lt_inst = _inst_dict('lighter', 'ETH', quote='USDC', raw_symbol='ETH', symbol='LIGHTER_FUTURE_ETH_USDC')
        self.store.save_order(dict(
            cid='hl-o1', pair_id='p-hl', leg=0, reduce_only=False,
            state='TERMINAL', filled='1', quantity='1', price='100', fill_ms=int((NOW - 10) * 1000),
            instrument=hl_inst, position_side='long',
        ))
        self.store.save_order(dict(
            cid='lt-bad', pair_id='p-lt', leg=0, reduce_only=False,
            state='TERMINAL', filled='1', quantity='1', price='100', fill_ms='bad',
            instrument=lt_inst, position_side='long',
        ))
        self.store.set_meta('usdc_liability_zero_at', {'HYPERLIQUID|USDC': NOW - 100, 'LIGHTER|USDC': NOW - 100})
        zero_snap = dict(
            self._base_snapshot(ver=8), captured_at=NOW,
            raw_accounts={'crossex': {'assets': [
                {'exchange_type': 'HYPERLIQUID', 'coin': 'USDC', 'liability': '0'},
                {'exchange_type': 'LIGHTER', 'coin': 'USDC', 'liability': '0'},
            ]}, 'bitget': {}},
        )
        limits._record_zero_usdc_liabilities(zero_snap)
        anchors = self.store.meta('usdc_liability_zero_at')
        self.assertEqual(anchors['HYPERLIQUID|USDC'], NOW)
        self.assertEqual(anchors['LIGHTER|USDC'], NOW)

    def test_r2_api_cross_quote_fx_exact_tiny_fill_decimal_fees_and_empty_v2_eviction(self):
        # R2 #13 + #14 + #16：跨币 DEX 价差按汇率折算、无汇率返 None、1e-400 成交不被误判零成交、高精度费率分歧返 None
        from tools.crossex_exec.api_data import position as api_position, trade as api_trade
        bn_inst = _inst_dict('binance', 'ETH', quote='USDT', raw_symbol='ETHUSDT', symbol='BINANCE_FUTURE_ETHUSDT_USDT')
        hl_inst = _inst_dict('hyperliquid', 'ETH', quote='USDC', raw_symbol='ETH', symbol='HYPERLIQUID_FUTURE_ETH_USDC')
        pair_no_fx = dict(
            id='p-nofx', state='CLOSED', entry_mode='taker_taker', opened_at=NOW - 10, closed_at=NOW,
            instruments=[bn_inst, hl_inst], remaining=['1', '1'], accounting_pending=False, funding_known=True, net_usd='0',
        )
        orders_100 = [
            dict(cid='o0', pair_id='p-nofx', leg=0, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
            dict(cid='o1', pair_id='p-nofx', leg=1, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
        ]
        self.assertIsNone(api_trade(pair_no_fx, orders_100)['entry_spread_bps'])
        pos_no_fx = api_position(pair_no_fx, orders_100, NOW)
        self.assertIsNone(pos_no_fx['entry_spread_bps'])
        self.assertIsNone(pos_no_fx['legs'][1]['notional_usd'])

        pair_with_fx = dict(pair_no_fx, fx_band={'bid_min': '0.99', 'ask_max': '0.99'})
        self.assertAlmostEqual(api_trade(pair_with_fx, orders_100)['entry_spread_bps'], -100.0, places=4)

        # R2 #14：1e-400 原始 JSON 数值绝不可经 float 下溢为 0 进而误判 unfilled_cancel
        self.store.pair(dict(
            id='p-tiny', trigger_id='t-tiny', base='ETH', state='CLOSED', entry_mode='maker_taker',
            maker_cid='m-tiny', maker_phase='DONE', opened_at=NOW - 20, closed_at=NOW - 5,
            instruments=[bn_inst, hl_inst], remaining=['0', '0'], accounting_pending=False,
            funding_known=True, net_usd='0', exit_reason='maker_status_unavailable',
        ))
        self.store.db.execute(
            "INSERT INTO orders VALUES ('m-tiny', ?)",
            ('{"cid":"m-tiny","pair_id":"p-tiny","leg":0,"reduce_only":false,"role":"maker_open",'
             '"state":"TERMINAL","filled":1e-400,"vwap":"100","fee":"0","accounting_pending":false}',),
        )
        self.store.set_meta('actual_fees', {
            'at': NOW,
            'rates': {
                'gate|future|BTCUSDT': '0.00048000000000000000',
                'hyperliquid|future|ETH': '0.00048000000000000001',
                'bitget|future|BTCUSDT': '0.0006',
            },
        })
        view = JournalView(self.path, {'CROSSEX_STOP_FILE': str(Path(self.tmp.name) / 'STOP')}, clock=lambda: NOW)
        trades = {r['id']: r for r in view.get('trades', {})}
        self.assertTrue(trades['p-tiny']['filled'])
        summary = view.get('summary', {})
        self.assertEqual(summary['total']['trades'], 1)
        self.assertIsNone(summary['fees']['crossex_taker'])

        # R2 #15：空轮次 record_v2([]) 亦回收过期 V2 键并重开 admit_new
        bl = Baseline(self.store, clock=lambda: NOW)
        bl._cache = WindowCache(budget=6000)
        obs_a = ('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC', '100', '100.1', '1')
        obs_b = ('ETH', 'binance', 'hyperliquid', 'ETHUSDT', 'ETH', 'USDT', 'USDC', '200', '200.2', '1')
        bl.record_v2([obs_a, obs_b], now=NOW)
        self.assertFalse(bl._cache.admit_new)
        bl.record_v2([], now=NOW + 7 * 3600)
        self.assertEqual(len(bl._cache.entries), 0)
        self.assertTrue(bl._cache.admit_new)

    def test_r1_9_clock_rollback_past_pruned_baseline_marks_unready_and_preserves_block(self):
        t0 = NOW
        bl = Baseline(self.store, clock=lambda: t0)
        key = pair_key_v2('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC')
        rows = []
        for idx in range(721):
            ts = t0 - 21600 + idx * 30
            bps = '100' if idx < 381 else '0'
            rows.append((key, int(ts // SAMPLE_SECONDS), ts, bps))
        self.store.add_baseline_samples(rows, t0)
        s0 = bl.status_v2('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC', now=t0)
        self.assertTrue(s0['ready'])
        self.assertTrue(s0['blocked'])
        # 在 T+5h 执行裁剪（截断了 T 的 6h 窗口头部 120 个 100bps 样本）
        self.store.add_baseline_samples([], t0 + 5 * 3600)
        # 时钟回拨回 T：窗口已残缺，必须标记 ready=False 且保留 blocked=True，绝不可解除阻断
        s1 = bl.status_v2('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC', now=t0)
        self.assertFalse(s1['ready'])
        self.assertTrue(s1['blocked'])
        with self.assertRaisesRegex(ValueError, 'baseline_warming'):
            bl.require_v2('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC')

    def test_r1_13_stopped_v2_key_evicted_after_window_reopens_cache_admission(self):
        t0 = NOW
        bl = Baseline(self.store, clock=lambda: t0)
        # 预算仅够容纳 1 个窗口条目
        bl._cache = WindowCache(budget=6000)
        obs_a = ('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC', '100', '100.1', '1')
        obs_b = ('ETH', 'binance', 'hyperliquid', 'ETHUSDT', 'ETH', 'USDT', 'USDC', '200', '200.2', '1')
        bl.record_v2([obs_a, obs_b], now=t0)
        key_a = pair_key_v2('BTC', 'binance', 'hyperliquid', 'BTCUSDT', 'BTC', 'USDT', 'USDC')
        key_b = pair_key_v2('ETH', 'binance', 'hyperliquid', 'ETHUSDT', 'ETH', 'USDT', 'USDC')
        self.assertIn(key_a, bl._cache.entries)
        self.assertNotIn(key_b, bl._cache.entries)
        self.assertFalse(bl._cache.admit_new)
        # 停采 A 超过 10 小时，继续采样 B：A 必须被回收并允许 B 入驻缓存
        bl.record_v2([obs_b], now=t0 + 10 * 3600)
        self.assertNotIn(key_a, bl._cache.entries)
        self.assertIn(key_b, bl._cache.entries)

    def test_r3_all_residual_boundaries(self):
        from decimal import ROUND_DOWN
        from tools.crossex_exec.api_data import position as api_position
        from tools.crossex_exec.ownership import bounded_pair_positions
        from tools.crossex_exec.program_risk import valid_order_timestamp_ms

        # R3 #4：fill_ms=None 且 created_at=-1 必须被共享校验器标为无效
        self.assertIsNone(valid_order_timestamp_ms({'fill_ms': None, 'created_at': -1}))

        # R3 #6：专用账户在 prec=2, ROUND_DOWN 下 500 - 350.8 = 149.2 >= 149 必须触发停机
        snap_eq = self._base_snapshot(ver=1, eq_cx='350.8')
        self.store.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        self.store.set_meta('runtime_config', {'version': 1, 'values': {'max_equity_drop_usd': 149}})
        limits_ded = HardLimits(self.store, lambda: snap_eq,
                                config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        with localcontext() as ctx:
            ctx.prec = 2
            ctx.rounding = ROUND_DOWN
            self.assertTrue(limits_ded.check_equity(snap_eq))
        self.assertEqual(self.store.meta('state'), 'HALTING')

        # R3 #7：bounded_pair_positions 在 prec=2 下绝不放大减仓授权（1.26 - 0.001 = 1.259，非 1.29）
        inst = _inst_dict('binance', 'BTC')
        self.store.save_order(dict(
            cid='bp-open', pair_id='p-bp', leg=0, reduce_only=False,
            state='TERMINAL', filled='1.26', quantity='1.26', price='10',
            instrument=inst, position_side='long',
        ))
        self.store.save_order(dict(
            cid='bp-red', pair_id='p-bp', leg=0, reduce_only=True,
            state='SENT', filled='0', quantity='0.001', price='10',
            instrument=inst, position_side='long',
        ))
        pos_key = 'crossex|BINANCE_FUTURE_BTCUSDT_USDT|long'
        with localcontext() as ctx:
            ctx.prec = 2
            bounded = bounded_pair_positions(self.store, {'id': 'p-bp'}, {'positions': {pos_key: '1.29'}})
        self.assertEqual(bounded['positions'][pos_key], Decimal('1.259'))

        # R3 #8 + #9：read_snapshot 写保护 + 延后持久化 CONFIG_DEFAULTS_ALERT + 初始化失败必清理
        self.store.set_meta('runtime_config', {'version': 'corrupt'})
        with self.store.read_snapshot():
            with self.assertRaisesRegex(RuntimeError, 'write_inside_read_snapshot'):
                self.store.set_meta('state', 'RUNNING')
            cfg = Settings(self.store, clock=lambda: NOW).read()
            self.assertTrue(cfg['fallback'])
        self.assertTrue(any(e['kind'] == 'CONFIG_DEFAULTS_ALERT' for e in self.store.events()))

        # R3 #10 + #14：重复 trigger_id 历史 pair 保护触发器 + 未来时间首行不阻塞后续过期行裁剪
        old_at = NOW - 10 * 86400
        future_at = NOW + 3600
        s2 = Store(Path(self.tmp.name) / 'r3_prune.db')
        self.addCleanup(s2.close)
        with s2.transaction():
            s2.db.execute("INSERT INTO events(at,cid,kind,value) VALUES (?,NULL,'SKIP','{}')", (future_at,))
            s2.db.execute("INSERT INTO events(at,cid,kind,value) VALUES (?,NULL,'SKIP','{}')", (old_at,))
            s2.db.execute(
                "INSERT INTO triggers VALUES ('t-future', ?)",
                (json.dumps({'received_at': future_at, 'skip_reason': 'f'}),),
            )
            s2.db.execute(
                "INSERT INTO triggers VALUES ('t-old-ok', ?)",
                (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),),
            )
            s2.db.execute(
                "INSERT INTO triggers VALUES ('t-dup-ref', ?)",
                (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),),
            )
            s2.db.execute(
                "INSERT INTO pairs VALUES ('p-dup-tid', ?)",
                ('{"id":"p-dup-tid","trigger_id":"a","trigger_id":"t-dup-ref","state":"CLOSED"}',),
            )
        self.assertEqual(s2.prune_old_history(NOW), (1, 1))
        self.assertEqual(s2.db.execute("SELECT count(*) FROM triggers WHERE id='t-dup-ref'").fetchone()[0], 1)
        self.assertEqual(s2.db.execute("SELECT count(*) FROM triggers WHERE id='t-old-ok'").fetchone()[0], 0)

        # R3 #12 + #13：跨币 position 按上界算名义额（100.1）、按下界算浮盈（-0.005），且过期入场汇率绝不用于 1h 后当前估值
        bn_inst = _inst_dict('binance', 'ETH', quote='USDT', raw_symbol='ETHUSDT', symbol='BINANCE_FUTURE_ETHUSDT_USDT')
        hl_inst = _inst_dict('hyperliquid', 'ETH', quote='USDC', raw_symbol='ETH', symbol='HYPERLIQUID_FUTURE_ETH_USDC')
        fx_sources = [
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': '0.999', 'ask': '1.001', 'at': NOW, 'received_at': NOW},
            {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '0.999', 'ask': '1.001', 'at': NOW, 'received_at': NOW},
            {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '0.999', 'ask': '1.001', 'at': NOW, 'received_at': NOW},
        ]
        pair_pos = dict(
            id='p-xquote', state='OPEN', opened_at=NOW, instruments=[bn_inst, hl_inst],
            remaining=['1', '1'],
            fx_band={'coin': 'USDC', 'bid_min': '0.999', 'ask_max': '1.001', 'sources': fx_sources, 'at': NOW},
            last_books=[
                {'bids': [['90.005', '10']], 'asks': [['90.01', '10']], 'received_at': NOW},
                {'bids': [['89.99', '10']], 'asks': [['90.0', '10']], 'received_at': NOW},
            ],
        )
        pos_orders = [
            dict(cid='po0', pair_id='p-xquote', leg=0, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
            dict(cid='po1', pair_id='p-xquote', leg=1, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
        ]
        p_now = api_position(pair_pos, pos_orders, NOW)
        self.assertAlmostEqual(p_now['legs'][1]['notional_usd'], 90.09, places=6)
        self.assertAlmostEqual(p_now['unrealized_usd'], -0.005, places=6)

        later = NOW + 3600
        pair_later = dict(pair_pos, last_books=[
            {'bids': [['90.005', '10']], 'asks': [['90.01', '10']], 'received_at': later},
            {'bids': [['89.99', '10']], 'asks': [['90.0', '10']], 'received_at': later},
        ])
        p_later = api_position(pair_later, pos_orders, later)
        self.assertIsNotNone(p_later['entry_spread_bps'])
        self.assertIsNone(p_later['current_spread_bps'])
        self.assertIsNone(p_later['unrealized_usd'])
        self.assertIsNone(p_later['legs'][1]['notional_usd'])

    def test_r4_findings_1_to_14_regressions(self):
        """覆盖 Codex R4 全部 14 项核心代码缺陷（#15 在 test_phase3_direct_drive 状态机直接覆盖）。"""
        from decimal import ROUND_DOWN
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.api_data import position as api_position, trade as api_trade
        from tools.crossex_exec.ownership import bounded_pair_positions
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import (
            USDC_LIABILITY_ZERO_KEY,
            debt_attribution,
            valid_order_timestamp_ms,
        )
        from tools.crossex_exec.stops import StopLocks
        from tools.fill_sim.core import Market, Spec
        from tools.crossex_exec.background import SnapshotCache
        from tools.crossex_exec.external import route_symbol

        def _make_hedge_case(st, *, refresh=False, leg=0, scope='program', extra_fx=None, anchor_fx=None):
            """纯标准库预留对冲夹具（零 pytest 依赖，兼容 Ubuntu 3.10.12 门禁）。"""
            from tools.crossex_exec.settings import SCHEMA as _S
            insts = [
                Instrument(Market('binance', 'future', 'BTCUSDT'),
                           Spec('BTC', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'),
                           'BINANCE_FUTURE_BTCUSDT_USDT', '0.01'),
                Instrument(Market('bitget', 'future', 'BTCUSDT'),
                           Spec('BTC', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'),
                           'BTCUSDT', '0.01'),
            ]
            books_hc = [
                Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
                Book(bids=[['101.00', '50']], asks=[['101.01', '50']], received_at=NOW, exchange_at=NOW),
            ]
            funding_hc = [
                {'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW, 'history_ok': True},
                {'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW, 'history_ok': True},
            ]
            oi_hc = [
                {'market_key': insts[0].market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
                {'market_key': insts[1].market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
            ]
            vals_hc = {k: r['default'] for k, r in _S.items()} | {
                'order_usd_max': 15, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
                'min_excess_bps': 5, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
                'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
                'maker_enabled': 1,
            }
            quote_hc = maker_mod.quote_maker(
                insts, books_hc, ['0.0002', '0.0002'], {insts[leg].market.key: '0.0001'},
                funding_hc, ['10000000', '10000000'], '0', vals_hc, '500', '150', oi_hc, NOW,
            )
            r = quote_hc['reservation']
            def _cert(at, ver, fx_map=None):
                c = dict(verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                         snapshot_version=ver, revision=0, equity_revision=0, day=day(at), captured_at=at,
                         program_daily='0', program_total='0', program_upnl='0',
                         program_journal=journal_fingerprint(st), program_funding='0', program_funding_total='0')
                if fx_map is not None:
                    c['external_fx'] = fx_map
                return c
            pair = dict(id='p-hc', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                        instruments=[i.dump() for i in insts], maker_reservation=r,
                        config_at_open=dict(values=vals_hc), funding=funding_hc,
                        certified_proof_anchor=_cert(NOW - 6, 1, anchor_fx))
            st.pair(pair)
            price_m = r['maker_price']
            maker_row = dict(
                pair_id=pair['id'], cid='maker-hc', leg=leg, side=('buy', 'sell')[leg],
                instrument=pair['instruments'][leg], position_side=('long', 'short')[leg],
                reduce_only=False, role='maker_open', created_at=NOW - 2, quantity=r['quantity'],
                price=price_m, state='TERMINAL', time_in_force='POC', filled='0.1',
                average_price=price_m, accounting_pending=refresh,
                vwap=None if refresh else price_m, fee=None if refresh else '0.001',
            )
            st.save_order(maker_row)
            key_m = '|'.join((*route_symbol(maker_row['instrument']), maker_row['position_side']))
            snap = dict(equity_by_venue=dict(crossex='200', bitget='200'), margins=[4, 4], liabilities=[],
                        positions={key_m: '0.1'}, notionals={key_m: str(dec(price_m) * dec('0.1'))},
                        captured_at=NOW, snapshot_version=1, external_fx=dict(extra_fx or {}))
            st.set_meta('account_equity_baseline', snap['equity_by_venue'])
            st.set_meta('account_snapshot_version', 1)
            if refresh:
                cache = SnapshotCache(lambda: NOW, st)
                cache.publish(snap, NOW - 1)
                snap.update(cache.read())
            else:
                st.set_meta('external_income', _cert(NOW, 1, extra_fx))
            h_leg = 1 - leg
            intent = dict(
                pair_id=pair['id'], cid='hedge-hc', leg=h_leg, side=('buy', 'sell')[h_leg],
                instrument=pair['instruments'][h_leg], position_side=('long', 'short')[h_leg],
                reduce_only=False, role='hedge_open', created_at=NOW - 1, quantity='0.1',
                price=r['hedge_limit_price'], reserved_hedge_authorized=True,
            )
            lim = HardLimits(st, lambda: snap, config={'CROSSEX_RISK_SCOPE': scope}, clock=lambda: NOW)
            return pair, snap, lim, intent

        # R4 #1：专用账户跨连接“撤旧单 + 降阈值”组合不得被 check_order 拼成放行
        p1 = Path(self.tmp.name) / 'r4_1.db'
        s1 = Store(p1)
        self.addCleanup(s1.close)
        s1.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        s1.set_meta('runtime_config', {'version': 1, 'values': {'max_equity_drop_usd': 150}})
        inst = _inst_dict('binance', 'BTC')
        s1.save_order(dict(
            cid='old-590', pair_id='p-old', leg=0, reduce_only=False,
            state='SENT', filled='0', quantity='5.9', price='100',
            instrument=inst, position_side='long', created_at=NOW,
        ))
        snap1 = self._base_snapshot(ver=1, eq_cx='450', eq_bg='500')
        lim1 = HardLimits(s1, lambda: snap1, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        orig_ce = lim1.check_equity
        def splice_after_ce(s):
            res = orig_ce(s)
            c2 = sqlite3.connect(str(p1), isolation_level=None)
            try:
                c2.execute('BEGIN IMMEDIATE')
                c2.execute("DELETE FROM orders WHERE cid='old-590'")
                c2.execute(
                    "INSERT OR REPLACE INTO meta(key,value) VALUES ('runtime_config', ?)",
                    (json.dumps({'version': 2, 'values': {'max_equity_drop_usd': 40}}),),
                )
                c2.execute('COMMIT')
            finally:
                c2.close()
            return res
        lim1.check_equity = splice_after_ce
        intent15 = dict(
            cid='new-15', pair_id='p-new', leg=0, reduce_only=False,
            quantity='0.15', price='100', instrument=inst, position_side='long',
        )
        with self.assertRaisesRegex(ValueError, 'account_equity_halt'):
            lim1.check_order(intent15)
        self.assertEqual(s1.meta('state'), 'HALTING')

        # R4 #2：预留对冲授权与最终准入共享同一只读快照并按 now_after 复核当前证明与锚点各自的有效期
        clock2 = [NOW]
        p2a = Path(self.tmp.name) / 'r4_2a.db'
        s2 = Store(p2a)
        self.addCleanup(s2.close)
        pair2, snap2, lim2, intent2 = _make_hedge_case(s2)
        lim2.clock = lambda: clock2[0]
        orig_auth = maker_mod.authorize_reserved_hedge
        def mutate_phase_after_auth(*a, **kw):
            res = orig_auth(*a, **kw)
            c2 = sqlite3.connect(str(p2a), isolation_level=None)
            try:
                p_mut = dict(s2.get_pair(pair2['id']), maker_phase='REDUCING')
                c2.execute("UPDATE pairs SET value=? WHERE id=?", (json.dumps(p_mut), pair2['id']))
            finally:
                c2.close()
            return res
        with patch.object(maker_mod, 'authorize_reserved_hedge', side_effect=mutate_phase_after_auth):
            with self.assertRaisesRegex(ValueError, 'reserved_hedge_inactive'):
                lim2.check_order(intent2)

        p2b = Path(self.tmp.name) / 'r4_2b.db'
        s2b = Store(p2b)
        self.addCleanup(s2b.close)
        pair2b, snap2b, lim2b, intent2b = _make_hedge_case(s2b)
        clock2b = [NOW]
        lim2b.clock = lambda: clock2b[0]
        orig_exp2b = lim2b.exposure
        def expire_during_exposure(s, i=None):
            val = orig_exp2b(s, i)
            clock2b[0] += 11
            return val
        lim2b.exposure = expire_during_exposure
        with self.assertRaisesRegex(ValueError, 'account_snapshot_stale'):
            lim2b.check_order(intent2b)

        # anchor 路径：anchor captured_at=NOW-6、snapshot captured_at=NOW-1；推进 10 秒后 snapshot=11s 过期且 anchor=16s 过期
        p2c = Path(self.tmp.name) / 'r4_2c.db'
        s2c = Store(p2c)
        self.addCleanup(s2c.close)
        pair2c, snap2c, lim2c, intent2c = _make_hedge_case(s2c, refresh=True)
        clock2c = [NOW]
        lim2c.clock = lambda: clock2c[0]
        orig_exp2c = lim2c.exposure
        def expire_anchor_during_exposure(s, i=None):
            val = orig_exp2c(s, i)
            clock2c[0] += 9.5  # snapshot 年龄 10.5s > 10s，anchor 年龄 15.5s > 15s
            return val
        lim2c.exposure = expire_anchor_during_exposure
        with self.assertRaises(ValueError):
            lim2c.check_order(intent2c)

        # R4 #3：透传包装 exposure() 仍把敞口估算使用的 USDC 传回最终 TTL 检查
        s3 = Store(Path(self.tmp.name) / 'r4_3.db')
        self.addCleanup(s3.close)
        s3.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        s3.set_meta('account_snapshot_version', 1)
        clock3 = [NOW + 59.0]
        fx_at = NOW
        fx_rows3 = [
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': '0.999', 'ask': '1.001', 'at': fx_at, 'received_at': fx_at},
            {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '0.999', 'ask': '1.001', 'at': fx_at, 'received_at': fx_at},
            {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '0.999', 'ask': '1.001', 'at': fx_at, 'received_at': fx_at},
        ]
        snap3 = dict(
            self._base_snapshot(ver=1, eq_cx='500', eq_bg='500'),
            captured_at=clock3[0],
            positions={'crossex|HYPERLIQUID_FUTURE_ETH_USDC|long': '1'},
            notionals={'crossex|HYPERLIQUID_FUTURE_ETH_USDC|long': '100'},
            external_fx={'USDC': fx_rows3},
        )
        lim3 = HardLimits(s3, lambda: snap3, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: clock3[0])
        orig_exp3 = lim3.exposure
        exp3_returned = []
        def passthrough_exp3(s, i=None):
            res = orig_exp3(s, i)
            exp3_returned.append(res)
            clock3[0] += 2.0  # USDC FX 从 59s 推进至 61s 过期
            return res
        lim3.exposure = passthrough_exp3
        usdt_intent3 = dict(
            cid='usdt-3', pair_id='p-3', leg=0, reduce_only=False,
            quantity='0.1', price='100', instrument=inst, position_side='long',
        )
        with self.assertRaises(ValueError):
            lim3.check_order(usdt_intent3)
        self.assertEqual(len(exp3_returned), 1)

        # R4 #4：缺失 fill_ms 与 created_at 返回 None（非 0.0），绝不豁免真实 USDC 负债
        self.assertIsNone(valid_order_timestamp_ms({'fills_detail': [{'ts_ms': 980000}]}))
        self.assertEqual(
            valid_order_timestamp_ms({'fill_ms': None, 'created_at': 800, 'fills_detail': [{'ts_ms': 980000}]}),
            980000.0,
        )
        s4 = Store(Path(self.tmp.name) / 'r4_4.db')
        self.addCleanup(s4.close)
        hl_inst = _inst_dict('hyperliquid', 'ETH', quote='USDC', raw_symbol='ETH', symbol='HYPERLIQUID_FUTURE_ETH_USDC')
        s4.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        s4.set_meta(USDC_LIABILITY_ZERO_KEY, {'HYPERLIQUID|USDC': 900.0})
        for cid, ts_ms, red in (('u4-open', 980000, False), ('u4-close', 981000, True)):
            s4.save_order(dict(
                cid=cid, pair_id='p-u4', leg=0, reduce_only=red, state='TERMINAL',
                filled='1', quantity='1', price='100', vwap='100', fee='0.5',
                accounting_pending=False, instrument=hl_inst, position_side='long',
                fills_detail=[{'ts_ms': ts_ms, 'tid': cid, 'qty': '1', 'price': '100', 'fee': '0.5'}],
            ))
        snap4_zero = dict(
            self._base_snapshot(ver=1),
            captured_at=1000.0,
            raw_positions={'crossex': [], 'bitget': []},
            raw_accounts={'crossex': {'assets': [
                {'exchange_type': 'HYPERLIQUID', 'coin': 'USDC', 'liability': '0', 'futures_initial_margin': '0'}
            ]}},
        )
        lim4 = HardLimits(s4, lambda: snap4_zero, clock=lambda: 1000.0)
        lim4._record_zero_usdc_liabilities(snap4_zero)
        self.assertEqual(s4.meta(USDC_LIABILITY_ZERO_KEY)['HYPERLIQUID|USDC'], 1000.0)
        snap4_debt = dict(
            snap4_zero, captured_at=1005.0,
            liabilities=[{'route': 'crossex', 'source_field': 'liability', 'exchange_type': 'HYPERLIQUID', 'coin': 'USDC', 'liability': '1'}],
            raw_accounts={'crossex': {'assets': [
                {'exchange_type': 'HYPERLIQUID', 'coin': 'USDC', 'liability': '1', 'futures_initial_margin': '0'}
            ]}},
        )
        debts4 = debt_attribution(s4, snap4_debt, 1005.0)
        self.assertEqual(len(debts4['blocking']), 1)

        # R4 #5：bounded_pair_positions 在同一 read_snapshot 内仅扫一次订单，杜绝跨提交幽灵减仓额度
        p5 = Path(self.tmp.name) / 'r4_5.db'
        s5 = Store(p5)
        self.addCleanup(s5.close)
        scan_calls = []
        orig_iter5 = s5.iter_orders
        def interleave_iter5(*a, **kw):
            scan_calls.append(1)
            rows = list(orig_iter5(*a, **kw))
            if len(scan_calls) == 1:
                c2 = sqlite3.connect(str(p5), isolation_level=None)
                try:
                    c2.execute('BEGIN IMMEDIATE')
                    o1 = dict(cid='o5-open', pair_id='p5', leg=0, reduce_only=False, state='TERMINAL',
                              filled='1', quantity='1', price='100', instrument=inst, position_side='long')
                    o2 = dict(cid='o5-red', pair_id='p5', leg=0, reduce_only=True, state='SENT',
                              filled='0', quantity='1', price='100', instrument=inst, position_side='long')
                    c2.execute("INSERT INTO orders VALUES (?, ?)", ('o5-open', json.dumps(o1)))
                    c2.execute("INSERT INTO orders VALUES (?, ?)", ('o5-red', json.dumps(o2)))
                    c2.execute('COMMIT')
                finally:
                    c2.close()
            return iter(rows)
        pos_key5 = 'crossex|BINANCE_FUTURE_BTCUSDT_USDT|long'
        with patch.object(s5, 'iter_orders', side_effect=interleave_iter5):
            bounded5 = bounded_pair_positions(s5, {'id': 'p5'}, {'positions': {pos_key5: '1'}})
        self.assertEqual(len(scan_calls), 1)
        self.assertEqual(bounded5['positions'][pos_key5], Decimal('0'))

        # R4 #6：prec=2 下 save_remote 与 reduction_intent 绝不把 1.259 放大为 1.3
        s6 = Store(Path(self.tmp.name) / 'r4_6.db')
        self.addCleanup(s6.close)
        inst6 = Instrument(
            Market('binance', 'future', 'BTCUSDT'),
            Spec('BTC', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'),
            'BINANCE_FUTURE_BTCUSDT_USDT', '0.1',
        ).dump()
        s6.save_order(dict(
            cid='o6-open', pair_id='p6', leg=0, reduce_only=False, state='TERMINAL',
            filled='1.26', quantity='1.26', price='10', instrument=inst6, position_side='long',
        ))
        s6.save_order(dict(
            cid='o6-red', pair_id='p6', leg=0, reduce_only=True, state='SENT',
            filled='0', quantity='0.001', price='10', instrument=inst6, position_side='long',
        ))
        pair6 = dict(
            id='p6', instruments=[inst6, inst6], remaining=['1.26', '0'],
            fill={'buy': {'vwap': '10'}, 'sell': {'vwap': '10'}, 'min_hedgeable_qty': '0.001'},
            last_books=[
                {'bids': [['10', '5']], 'asks': [['10.1', '5']], 'received_at': NOW},
                {'bids': [['10', '5']], 'asks': [['10.1', '5']], 'received_at': NOW},
            ],
            last_good=[NOW, NOW],
        )
        eng6 = object.__new__(Engine)
        eng6.store = s6
        eng6.clock = lambda: NOW
        eng6.ws_books = None
        eng6.limits = HardLimits(s6, lambda: self._base_snapshot(), clock=lambda: NOW)
        with localcontext() as ctx:
            ctx.prec = 2
            eng6.save_remote(pair6, {'positions': {pos_key5: '1.29'}, 'captured_at': NOW})
            self.assertEqual(pair6['remote_remaining'][0], '1.259')
            red_intent = eng6.reduction_intent(pair6, 0, '1.29', 5, book=Book(bids=[['10', '5']], asks=[['10.1', '5']], received_at=NOW))
            self.assertEqual(red_intent['quantity'], '1.259')
            self.assertLessEqual(dec(red_intent['quantity']), dec('1.259'))

        # R4 #7：外层事务 COMMIT 回滚时内存 StopLocks 自动恢复，后续新锁绝不抹掉旧 account_liability 锁
        s7 = Store(Path(self.tmp.name) / 'r4_7.db')
        self.addCleanup(s7.close)
        stops7 = StopLocks(s7)
        stops7.add('account_liability')
        with self.assertRaisesRegex(RuntimeError, 'commit_fail'):
            with s7.transaction():
                stops7.recovered('account_liability', 'ACCOUNT_LIABILITY_RECOVERED', {'consecutive': 3})
                raise RuntimeError('commit_fail')
        self.assertIn('account_liability', stops7.reasons)
        self.assertIn('account_liability', s7.meta('stop_locks', {}))
        self.assertFalse(any(e['kind'] == 'ACCOUNT_LIABILITY_RECOVERED' for e in s7.events()))
        stops7.add('account_snapshot_unavailable')
        self.assertEqual(set(s7.meta('stop_locks', {}).keys()), {'account_liability', 'account_snapshot_unavailable'})

        # R4 #8 + #9：嵌套事务中 read_snapshot 写保护、保留既有 query_only=ON、异常退出仍落库 CONFIG_DEFAULTS_ALERT
        s8 = Store(Path(self.tmp.name) / 'r4_8.db')
        self.addCleanup(s8.close)
        with s8.transaction():
            with s8.read_snapshot():
                with self.assertRaisesRegex(RuntimeError, 'write_inside_read_snapshot'):
                    s8.set_meta('nested_w', 1)
                with self.assertRaises(sqlite3.OperationalError):
                    s8.db.execute("INSERT INTO meta VALUES ('nested_raw', '1')")
        s8.db.execute('PRAGMA query_only=ON')
        with s8.read_snapshot():
            self.assertEqual(s8.db.execute('PRAGMA query_only').fetchone()[0], 1)
        self.assertEqual(s8.db.execute('PRAGMA query_only').fetchone()[0], 1)
        with self.assertRaises(sqlite3.OperationalError):
            s8.db.execute("INSERT INTO meta VALUES ('ro_after', '1')")
        s8.db.execute('PRAGMA query_only=OFF')
        s8.set_meta('runtime_config', {'version': 'corrupt'})
        with self.assertRaisesRegex(ValueError, 'reject_after_corrupt'):
            with s8.read_snapshot():
                cfg8 = Settings(s8, clock=lambda: NOW).read()
                self.assertTrue(cfg8['fallback'])
                raise ValueError('reject_after_corrupt')
        self.assertTrue(any(e['kind'] == 'CONFIG_DEFAULTS_ALERT' for e in s8.events()))

        # R4 #10 + #11：Unicode 转义键/数字重复 trigger_id 保护 + 空 trigger 零全扫 pairs
        old_at = NOW - 10 * 86400
        s10 = Store(Path(self.tmp.name) / 'r4_10.db')
        self.addCleanup(s10.close)
        with s10.transaction():
            for tid in ('a', 'b', 'x', '42', 'drop-me'):
                s10.db.execute(
                    "INSERT INTO triggers VALUES (?, ?)",
                    (tid, json.dumps({'received_at': old_at, 'skip_reason': 'old'})),
                )
            s10.db.execute(
                "INSERT INTO pairs VALUES ('p-uni', ?)",
                ('{"id":"p-uni","trigger_id":"a","trigg\\u0065r_id":"b","state":"CLOSED"}',),
            )
            s10.db.execute(
                "INSERT INTO pairs VALUES ('p-num', ?)",
                ('{"id":"p-num","trigger_id":"x","trigger_id":42,"state":"CLOSED"}',),
            )
        self.assertEqual(s10.prune_old_history(NOW), (0, 1))
        rem_tids = {r[0] for r in s10.db.execute("SELECT id FROM triggers").fetchall()}
        self.assertEqual(rem_tids, {'a', 'b', 'x', '42'})

        s11 = Store(Path(self.tmp.name) / 'r4_11.db')
        self.addCleanup(s11.close)
        with s11.transaction():
            s11.db.executemany(
                "INSERT INTO pairs VALUES (?, ?)",
                [(f'p{i}', json.dumps({'id': f'p{i}', 'trigger_id': f't{i}', 'state': 'CLOSED'})) for i in range(500)],
            )
        self.assertEqual(s11.db.execute("SELECT count(*) FROM pair_trigger_audit_dirty").fetchone()[0], 0)
        sql_seen = []
        s11.db.set_trace_callback(sql_seen.append)
        try:
            self.assertEqual(s11.prune_old_history(NOW, max_batches=1), (0, 0))
        finally:
            s11.db.set_trace_callback(None)
        self.assertFalse(any('pair_trigger_audit_dirty' in q for q in sql_seen))
        plan_extra = ' '.join(str(tuple(r)) for r in s11.db.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM pair_extra_trigger_refs WHERE trigger_id=? LIMIT 1", ('t0',)
        ).fetchall()).upper()
        self.assertIn('SEARCH', plan_extra)

        # R4 #12 + #13：过期入场汇率与坏时间戳当前 FX 均不得产出当前 USDC 名义额/价差/浮盈及 summary.total_open_usd
        bn_inst = _inst_dict('binance', 'ETH', quote='USDT', raw_symbol='ETHUSDT', symbol='BINANCE_FUTURE_ETHUSDT_USDT')
        fx_sources = [
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': '0.999', 'ask': '1.001', 'at': NOW, 'received_at': NOW},
            {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '0.999', 'ask': '1.001', 'at': NOW, 'received_at': NOW},
            {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '0.999', 'ask': '1.001', 'at': NOW, 'received_at': NOW},
        ]
        pair12 = dict(
            id='p-12', state='OPEN', opened_at=NOW, instruments=[bn_inst, hl_inst], remaining=['1', '1'],
            fx_band={'coin': 'USDC', 'bid_min': '0.999', 'ask_max': '1.001', 'sources': fx_sources, 'at': NOW},
            last_books=[
                {'bids': [['99', '10']], 'asks': [['100', '10']], 'received_at': NOW + 3600},
                {'bids': [['99', '10']], 'asks': [['100', '10']], 'received_at': NOW + 3600},
            ],
        )
        ords12 = [
            dict(cid='o12-0', pair_id='p-12', leg=0, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
            dict(cid='o12-1', pair_id='p-12', leg=1, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
        ]
        p_stale = api_position(pair12, ords12, NOW + 3600)
        self.assertIsNone(p_stale['legs'][1]['notional_usd'])
        self.assertIsNone(p_stale['current_spread_bps'])
        self.assertIsNone(p_stale['unrealized_usd'])
        p_bad_fx = api_position(pair12, ords12, NOW, current_fx={'bid_min': '.5', 'ask_max': '1.5', 'at': 'bad'})
        self.assertIsNone(p_bad_fx['legs'][1]['notional_usd'])
        self.assertIsNone(p_bad_fx['current_spread_bps'])
        self.assertIsNone(p_bad_fx['unrealized_usd'])
        p12 = Path(self.tmp.name) / 'r4_12.db'
        s12 = Store(p12)
        self.addCleanup(s12.close)
        s12.pair(pair12)
        for o in ords12:
            s12.save_order(o)
        view12 = JournalView(p12, {}, clock=lambda: NOW + 3600)
        self.assertIsNone(view12.get('summary', {})['caps']['total_open_usd'])

        # R4 #14：跨币种 maker 入场路径（quote_maker + _open_maker_pair）持久化 fx_band 并供 /positions & /trades 重建入场价差
        inst_bn = Instrument(
            Market('binance', 'future', 'ETHUSDT'),
            Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'),
            'BINANCE_FUTURE_ETHUSDT_USDT', '0.01',
        )
        inst_hl = Instrument(
            Market('hyperliquid', 'future', 'ETH'),
            Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None),
            'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid',
        )
        fx_band14 = {'coin': 'USDC', 'bid_min': '0.999', 'ask_max': '1.001', 'sources': fx_sources, 'at': NOW}
        books14 = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['101.00', '50']], asks=[['101.01', '50']], received_at=NOW, exchange_at=NOW),
        ]
        funding14 = [
            {'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
            {'rate': '0', 'max_abs_24h': '0', 'interval': 3600, 'next': NOW + 3000, 'captured_at': NOW, 'history_ok': True},
        ]
        oi14 = [
            {'market_key': inst_bn.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_hl.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
        ]
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        vals14 = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 15, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 5, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'usdc_live_enabled': 1, 'usdc_maker_enabled': 1,
            'maker_ttl_seconds': 30,
        }
        q14 = maker_mod.quote_maker(
            [inst_bn, inst_hl], books14, ['0.0002', '0.0002'],
            {inst_bn.market.key: '0.0001'}, funding14, ['10000000', '10000000'],
            '0', vals14, '500', '150', oi14, NOW, fx_band=fx_band14,
        )
        self.assertIn('fx_band', q14)
        self.assertEqual(q14['fx_band']['bid_min'], '0.999')
        # 跨币种 quote_maker 缺 fx_band 必须 fail-closed 拒绝（R5 #1）
        with self.assertRaisesRegex(ValueError, 'fx_unavailable'):
            maker_mod.quote_maker(
                [inst_bn, inst_hl], books14, ['0.0002', '0.0002'],
                {inst_bn.market.key: '0.0001'}, funding14, ['10000000', '10000000'],
                '0', vals14, '500', '150', oi14, NOW,
            )
        # 即使调用方传入不含 fx_band 的报价字典，Engine._open_maker_pair 也必原子补齐并核验落库 fx_band
        q14_nofx = dict(q14, taker_fees=['0.0002', '0.0002'])
        q14_nofx.pop('fx_band', None)
        p14_db = Path(self.tmp.name) / 'r4_14.db'
        s14 = Store(p14_db)
        self.addCleanup(s14.close)
        cfg14 = {'version': 1, 'values': vals14}
        from contextlib import nullcontext as _nc
        import threading as _th
        class _DummyExec:
            lock = _th.RLock()
            def prepare(self, intent):
                s14.save_order(dict(intent, state='INTENT', filled='0'))
            def execute_maker_open(self, intent, authorize_send=None):
                row = dict(intent, state='ACK', filled='0')
                s14.save_order(row)
                return row
        class _DummySettings:
            def read(self):
                return cfg14
        eng14 = object.__new__(Engine)
        eng14.store = s14
        eng14.clock = lambda: NOW
        eng14.live = False
        eng14.executor = _DummyExec()
        eng14.settings = _DummySettings()
        eng14.account_cache = type('AC', (), {'value': {'external_fx': {'USDC': fx_sources}}})()
        eng14.snapshot = None
        eng14._opening_inflight = lambda: _nc()
        eng14._check_instrument_cooldowns = lambda *a, **kw: None
        eng14.can_open = lambda: True
        eng14._current_pause_epoch = lambda: (0, 0)
        eng14._aster_bucket = lambda *a, **kw: None
        eng14._register_resting = lambda *a, **kw: None
        eng14._watch = {}
        eng14.ws_latency = {'local_receipt_to_write': []}
        eng14._sanitize_reject_reason = lambda err: str(err)
        pair14_saved = eng14._open_maker_pair(
            'trig-m14', 'ETH', [inst_bn, inst_hl], books14, q14_nofx,
            funding14, ['10000000', '10000000'], {}, cfg14,
        )
        persisted14 = s14.get_pair(pair14_saved['id'])
        self.assertIn('fx_band', persisted14['fill'])
        self.assertEqual(persisted14['fill']['fx_band']['bid_min'], '0.999')
        # 模拟双腿成交（更新真实 maker_cid 至 TERMINAL + 保存对冲腿成交）后由 JournalView /positions & /trades 重建入场价差
        persisted14.update(state='OPEN', maker_phase='DONE', remaining=[q14_nofx['quantity'], q14_nofx['quantity']])
        s14.pair(persisted14)
        s14.set_meta('account_snapshot', {'external_fx': {'USDC': fx_sources}, 'captured_at': NOW})
        maker_ord = dict(s14.order(persisted14['maker_cid']), state='TERMINAL', filled=q14_nofx['quantity'], vwap='100', fee='0', accounting_pending=False)
        s14.save_order(maker_ord)
        s14.save_order(dict(cid='m14-l1', pair_id=persisted14['id'], leg=1, reduce_only=False, state='TERMINAL', filled=q14_nofx['quantity'], vwap='101', fee='0', accounting_pending=False))
        view14 = JournalView(p14_db, {}, clock=lambda: NOW)
        pos14_list = view14.get('positions', {})
        self.assertEqual(len(pos14_list), 1)
        self.assertIsNotNone(pos14_list[0]['entry_spread_bps'])
        self.assertIsNotNone(pos14_list[0]['legs'][1]['notional_usd'])
        persisted14.update(state='CLOSED', closed_at=NOW + 10, accounting_pending=False, funding_known=True, net_usd='0.1')
        s14.pair(persisted14)
        tr14_list = view14.get('trades', {})
        self.assertEqual(len(tr14_list), 1)
        self.assertIsNotNone(tr14_list[0]['entry_spread_bps'])

    def test_r5_findings_1_to_16_regressions(self):
        """覆盖 Codex R5 全部 16 项对抗性复现（跨币种 Maker FX/预留单位、专用账户与普通开仓快照绑定、双路径时效、减仓精度、停止锁事务/保存点、快照初始化/延后告警、空键/迁移/O(1) 裁剪与 API 估值/预算）。"""
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.api_data import _maker_fill_status, position as api_position
        from tools.crossex_exec.background import SnapshotCache
        from tools.crossex_exec.external import route_symbol
        from tools.crossex_exec.external_fx import quote_band as _quote_band
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        from tools.crossex_exec.stops import StopLocks
        from tools.crossex_exec.storage import _pending_extra_trigger_ids
        from tools.fill_sim.core import Market, Spec

        def _fx_rows(bid, ask, at):
            return [
                {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
            ]

        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        funding_x = [
            {'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
            {'rate': '0', 'max_abs_24h': '0', 'interval': 3600, 'next': NOW + 3000, 'captured_at': NOW, 'history_ok': True},
        ]
        oi_x = [
            {'market_key': inst_bn.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_hl.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
        ]
        vals_x = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 15, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 5, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'usdc_live_enabled': 1, 'usdc_maker_enabled': 1,
        }

        # R5 #1：跨币种 Maker 报价必须按已核验 FX 折算价差，100 USDT / 100.26 USDC @ 0.996（毛价差 -14.1bp）必拒
        fx_neg = {'coin': 'USDC', 'bid_min': '0.996', 'ask_max': '0.996', 'sources': _fx_rows('0.996', '0.996', NOW)}
        books_neg = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['100.30', '50']], asks=[['100.31', '50']], received_at=NOW, exchange_at=NOW),
        ]
        with self.assertRaisesRegex(ValueError, 'review_rejected'):
            maker_mod.quote_maker(
                [inst_bn, inst_hl], books_neg, ['0.0002', '0.0002'],
                {inst_bn.market.key: '0.0001'}, funding_x, ['10000000', '10000000'],
                '0', vals_x, '500', '150', oi_x, NOW, fx_band=fx_neg,
            )

        # R5 #2：USDC 对冲腿足额成交后，预留的 hedge_max_usd 按 USD 上界覆盖且 check_order() 放行
        fx_ok_rows = _fx_rows('0.999', '1.001', NOW)
        fx_ok = {'coin': 'USDC', 'bid_min': '0.999', 'ask_max': '1.001', 'sources': fx_ok_rows}
        books_ok = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['101.00', '50']], asks=[['101.01', '50']], received_at=NOW, exchange_at=NOW),
        ]
        q2 = maker_mod.quote_maker(
            [inst_bn, inst_hl], books_ok, ['0.0002', '0.0002'],
            {inst_bn.market.key: '0.0001'}, funding_x, ['10000000', '10000000'],
            '0', vals_x, '500', '150', oi_x, NOW, fx_band=fx_ok,
        )
        r2 = q2['reservation']
        self.assertIn('hedge_max_native_notional', r2)
        self.assertGreater(dec(r2['hedge_max_usd']), dec(r2['hedge_max_native_notional']))
        self.assertLessEqual(dec(r2['hedge_max_usd']), dec('15'))
        p_r5_2 = Path(self.tmp.name) / 'r5_2.db'
        s_r5_2 = Store(p_r5_2)
        self.addCleanup(s_r5_2.close)
        pair_r5_2 = dict(
            id='p-r5-2', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=r2,
            config_at_open=dict(values=vals_x), funding=funding_x,
        )
        s_r5_2.pair(pair_r5_2)
        m_leg, h_leg = r2['maker_leg'], r2['hedge_leg']
        qty2 = r2['quantity']
        m_row = dict(
            pair_id='p-r5-2', cid='m-r5-2', leg=m_leg, side=('buy', 'sell')[m_leg],
            instrument=pair_r5_2['instruments'][m_leg], position_side=('long', 'short')[m_leg],
            reduce_only=False, role='maker_open', created_at=NOW - 1, quantity=qty2,
            price=r2['maker_price'], state='TERMINAL', time_in_force='POC', filled=qty2,
            vwap=r2['maker_price'], average_price=r2['maker_price'], fee='0.001', accounting_pending=False,
        )
        s_r5_2.save_order(m_row)
        k_m2 = '|'.join((*route_symbol(m_row['instrument']), m_row['position_side']))
        snap_r5_2 = dict(
            equity_by_venue={'crossex': '200', 'bitget': '200'}, margins=[4, 4], liabilities=[],
            positions={k_m2: qty2}, notionals={k_m2: str(dec(qty2) * dec(r2['maker_price']))},
            captured_at=NOW, snapshot_version=1, external_fx={'USDC': fx_ok_rows},
        )
        s_r5_2.set_meta('account_equity_baseline', snap_r5_2['equity_by_venue'])
        s_r5_2.set_meta('account_snapshot_version', 1)
        s_r5_2.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            snapshot_version=1, revision=0, equity_revision=0, day=day(NOW), captured_at=NOW,
            program_daily='0', program_total='0', program_upnl='0',
            program_journal=journal_fingerprint(s_r5_2), program_funding='0', program_funding_total='0',
            external_fx={'USDC': _quote_band('USDC', fx_ok_rows, NOW)},
        ))
        h_intent2 = dict(
            pair_id='p-r5-2', cid='h-r5-2', leg=h_leg, side=('buy', 'sell')[h_leg],
            instrument=pair_r5_2['instruments'][h_leg], position_side=('long', 'short')[h_leg],
            reduce_only=False, role='hedge_open', created_at=NOW, quantity=qty2,
            price=r2['hedge_limit_price'], reserved_hedge_authorized=True,
        )
        lim_r5_2 = HardLimits(s_r5_2, lambda: snap_r5_2, clock=lambda: NOW)
        lim_r5_2.check_order(h_intent2)  # 足额对冲顺利放行

        # R5 #3：专用账户预留对冲在最终快照同样重判基线与权益跌幅并落库停机
        p_r5_3 = Path(self.tmp.name) / 'r5_3.db'
        s_r5_3 = Store(p_r5_3)
        self.addCleanup(s_r5_3.close)
        s_r5_3.pair(pair_r5_2)
        s_r5_3.save_order(m_row)
        s_r5_3.set_meta('account_equity_baseline', {'crossex': '200', 'bitget': '200'})
        s_r5_3.set_meta('account_snapshot_version', 1)
        s_r5_3.set_meta('external_income', s_r5_2.meta('external_income'))
        lim_r5_3 = HardLimits(s_r5_3, lambda: snap_r5_2, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        orig_auth3 = maker_mod.authorize_reserved_hedge
        def raise_baseline_after_auth(*a, **kw):
            res = orig_auth3(*a, **kw)
            c2 = sqlite3.connect(str(p_r5_3), isolation_level=None)
            try:
                c2.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('account_equity_baseline', ?)",
                           (json.dumps({'crossex': '500', 'bitget': '500'}),))
            finally:
                c2.close()
            return res
        with patch.object(maker_mod, 'authorize_reserved_hedge', side_effect=raise_baseline_after_auth):
            with self.assertRaisesRegex(ValueError, 'account_equity_halt'):
                lim_r5_3.check_order(h_intent2)
        self.assertEqual(s_r5_3.meta('state'), 'HALTING')

        # R5 #4：专用账户普通开仓在最终快照绑定 account_snapshot_version 并在 now_after 复核 10s TTL
        p_r5_4 = Path(self.tmp.name) / 'r5_4.db'
        s_r5_4 = Store(p_r5_4)
        self.addCleanup(s_r5_4.close)
        clk4 = [NOW]
        cache4 = SnapshotCache(lambda: clk4[0], s_r5_4)
        base_snap4 = dict(equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4],
                          liabilities=[], positions={}, notionals={}, external_fx={})
        s_r5_4.set_meta('account_equity_baseline', {'crossex': '500', 'bitget': '500'})
        cache4.publish(base_snap4, NOW)
        lim4 = HardLimits(s_r5_4, cache4.read, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: clk4[0])
        taker_i4 = dict(cid='t4', pair_id='p4', leg=0, reduce_only=False, quantity='0.1', price='100',
                        instrument=inst_bn.dump(), position_side='long')
        orig_exp4 = lim4.exposure
        def age_during_exp(s, i=None):
            v = orig_exp4(s, i)
            clk4[0] += 11
            return v
        lim4.exposure = age_during_exp
        with self.assertRaisesRegex(ValueError, 'account_snapshot_stale'):
            lim4.check_order(taker_i4)
        clk4[0] = NOW
        lim4.exposure = orig_exp4
        orig_ce4 = lim4.check_equity
        def bump_ver_after_ce(s):
            r = orig_ce4(s)
            c2 = sqlite3.connect(str(p_r5_4), isolation_level=None)
            try:
                c2.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('account_snapshot_version', '99')")
            finally:
                c2.close()
            return r
        lim4.check_equity = bump_ver_after_ce
        with self.assertRaisesRegex(ValueError, 'account_snapshot_superseded'):
            lim4.check_order(taker_i4)

        # R5 #5：预留对冲锚点路径 FX 59s->61s 必拒 + 当前证明路径活跃仓位跨过资费结算窗口必拒
        p_r5_5a = Path(self.tmp.name) / 'r5_5a.db'
        s_r5_5a = Store(p_r5_5a)
        self.addCleanup(s_r5_5a.close)
        clk5a = [NOW + 59.0]
        fx5a = _fx_rows('0.999', '1.001', NOW)
        # 用纯 USDT 对冲夹具，仅锚点携带 59s 的 USDC FX，在 exposure() 内推进 2s 至 61s
        inst_bg = Instrument(Market('bitget', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'ETHUSDT', '0.01')
        books5 = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW + 59.0, exchange_at=NOW + 59.0),
            Book(bids=[['101.00', '50']], asks=[['101.01', '50']], received_at=NOW + 59.0, exchange_at=NOW + 59.0),
        ]
        q5 = maker_mod.quote_maker(
            [inst_bn, inst_bg], books5, ['0.0002', '0.0002'], {inst_bn.market.key: '0.0001'},
            [{'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW + 59.0, 'history_ok': True}] * 2,
            ['10000000', '10000000'], '0', vals_x, '500', '150',
            [{'market_key': inst_bn.market.key, 'usd': '10000000', 'at': NOW + 59.0, 'unit_verified': True},
             {'market_key': inst_bg.market.key, 'usd': '10000000', 'at': NOW + 59.0, 'unit_verified': True}],
            NOW + 59.0,
        )
        r5 = q5['reservation']
        anchor5 = dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            snapshot_version=1, revision=0, equity_revision=0, day=day(NOW + 55.0), captured_at=NOW + 55.0,
            program_daily='0', program_total='0', program_upnl='0',
            program_journal=journal_fingerprint(s_r5_5a), program_funding='0', program_funding_total='0',
            external_fx={'USDC': _quote_band('USDC', fx5a, NOW + 55.0)},
        )
        pair5a = dict(
            id='p-r5-5a', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_bg.dump()], maker_reservation=r5,
            config_at_open=dict(values=vals_x),
            funding=[{'history_ok': True, 'captured_at': NOW + 58.0, 'next': NOW + 3600},
                     {'history_ok': True, 'captured_at': NOW + 58.0, 'next': NOW + 3600}],
            certified_proof_anchor=anchor5,
        )
        s_r5_5a.pair(pair5a)
        m5_row = dict(
            pair_id='p-r5-5a', cid='m-5a', leg=0, side='buy', instrument=pair5a['instruments'][0],
            position_side='long', reduce_only=False, role='maker_open', created_at=NOW + 56.0,
            quantity=r5['quantity'], price=r5['maker_price'], state='TERMINAL', time_in_force='POC',
            filled='0.1', average_price=r5['maker_price'], accounting_pending=True, vwap=None, fee=None,
        )
        s_r5_5a.save_order(m5_row)
        k5a = '|'.join((*route_symbol(m5_row['instrument']), 'long'))
        snap5a = dict(equity_by_venue={'crossex': '200', 'bitget': '200'}, margins=[4, 4], liabilities=[],
                      positions={k5a: '0.1'}, notionals={k5a: str(dec('0.1') * dec(r5['maker_price']))},
                      captured_at=NOW + 58.0, snapshot_version=1)
        s_r5_5a.set_meta('account_equity_baseline', snap5a['equity_by_venue'])
        s_r5_5a.set_meta('account_snapshot_version', 1)
        cache5a = SnapshotCache(lambda: clk5a[0], s_r5_5a)
        cache5a.publish(snap5a, NOW + 58.0)
        snap5a.update(cache5a.read())
        h5a = dict(pair_id='p-r5-5a', cid='h-5a', leg=1, side='sell', instrument=pair5a['instruments'][1],
                   position_side='short', reduce_only=False, role='hedge_open', created_at=NOW + 58.5,
                   quantity='0.1', price=r5['hedge_limit_price'], reserved_hedge_authorized=True)
        lim5a = HardLimits(s_r5_5a, lambda: snap5a, clock=lambda: clk5a[0])
        orig_exp5a = lim5a.exposure
        def stale_anchor_fx_during_exp(s, i=None):
            v = orig_exp5a(s, i)
            clk5a[0] += 2.0  # anchor USDC FX 59s -> 61s
            return v
        lim5a.exposure = stale_anchor_fx_during_exp
        with self.assertRaisesRegex(ValueError, 'external_fx_stale'):
            lim5a.check_order(h5a)

        # 当前证明路径：另一活跃仓位 funding.next = NOW + 1，在 exposure 内推进 2s 跨结算点必拒
        p_r5_5b = Path(self.tmp.name) / 'r5_5b.db'
        s_r5_5b = Store(p_r5_5b)
        self.addCleanup(s_r5_5b.close)
        s_r5_5b.pair(dict(pair5a, id='p-r5-5b', funding=[
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600},
        ]))
        s_r5_5b.pair(dict(id='p-other-active', state='OPEN', funding=[{'next': NOW + 1.0}, {'next': NOW + 3600}],
                          instruments=[inst_bn.dump(), inst_bg.dump()]))
        s_r5_5b.save_order(dict(m5_row, pair_id='p-r5-5b', cid='m-5b', created_at=NOW - 1,
                                accounting_pending=False, vwap=r5['maker_price'], fee='0.001'))
        snap5b = dict(equity_by_venue={'crossex': '200', 'bitget': '200'}, margins=[4, 4], liabilities=[],
                      positions={k5a: '0.1'}, notionals={k5a: str(dec('0.1') * dec(r5['maker_price']))},
                      captured_at=NOW, snapshot_version=1)
        s_r5_5b.set_meta('account_equity_baseline', snap5b['equity_by_venue'])
        s_r5_5b.set_meta('account_snapshot_version', 1)
        s_r5_5b.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            snapshot_version=1, revision=0, equity_revision=0, day=day(NOW), captured_at=NOW,
            program_daily='0', program_total='0', program_upnl='0',
            program_journal=journal_fingerprint(s_r5_5b), program_funding='0', program_funding_total='0',
        ))
        clk5b = [NOW]
        lim5b = HardLimits(s_r5_5b, lambda: snap5b, clock=lambda: clk5b[0])
        orig_exp5b = lim5b.exposure
        def cross_funding_during_exp(s, i=None):
            v = orig_exp5b(s, i)
            clk5b[0] += 2.0  # NOW+2 >= NOW+1
            return v
        lim5b.exposure = cross_funding_during_exp
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_funding_unverifiable'):
            lim5b.check_order(dict(h5a, pair_id='p-r5-5b', cid='h-5b'))

        # R5 #6：_step_maker REDUCING 分支在 Decimal.prec=2 下，2.259 vs 1 精确生成减仓量 1.259（非 1.3）
        s6 = Store(Path(self.tmp.name) / 'r5_6.db')
        self.addCleanup(s6.close)
        s6.save_order(dict(cid='o6-0', pair_id='p-r5-6', leg=0, side='buy', reduce_only=False, state='TERMINAL',
                           filled='2.259', quantity='2.259', price='10', vwap='10', fee='0',
                           accounting_pending=False, instrument=inst_bn.dump(), position_side='long'))
        s6.save_order(dict(cid='o6-1', pair_id='p-r5-6', leg=1, side='sell', reduce_only=False, state='TERMINAL',
                           filled='1', quantity='1', price='10', vwap='10', fee='0',
                           accounting_pending=False, instrument=inst_bg.dump(), position_side='short'))
        pair6 = dict(
            id='p-r5-6', state='OPENING', entry_mode='maker_taker', maker_phase='REDUCING',
            maker_reservation=r5,
            instruments=[inst_bn.dump(), inst_bg.dump()], remaining=['2.259', '1'],
            remote_remaining=['2.259', '1'], maker_observed_remaining=['2.259', '1'],
            fill={'buy': {'vwap': '10'}, 'sell': {'vwap': '10'}, 'min_hedgeable_qty': '0.001'},
            funding=[{'next': NOW + 3600}, {'next': NOW + 3600}],
            last_books=[
                {'bids': [['10', '10']], 'asks': [['10.1', '10']], 'received_at': NOW},
                {'bids': [['10', '10']], 'asks': [['10.1', '10']], 'received_at': NOW},
            ],
            last_good=[NOW, NOW],
        )
        s6.pair(pair6)
        sent_intents6 = []
        class _FakeExec6:
            pending_writes = False
            confirm_timeout = 10
            def orders(self, **kw):
                return list(s6.iter_orders(**kw))
            def execute(self, intent, defer_confirm=False):
                sent_intents6.append(intent)
                return dict(intent, state='TERMINAL', filled=intent['quantity'])
        eng6 = object.__new__(Engine)
        eng6.store = s6
        eng6.live = True
        eng6.clock = lambda: NOW
        eng6.ws_books = None
        eng6.executor = _FakeExec6()
        eng6.limits = HardLimits(s6, lambda: self._base_snapshot(), clock=lambda: NOW)
        eng6.resolve_exposure = lambda p: True
        eng6._reduction_books = lambda p, insts: [Book(bids=[['10', '10']], asks=[['10.1', '10']], received_at=NOW)]
        with localcontext() as ctx:
            ctx.prec = 2
            eng6._step_maker(pair6)
        self.assertEqual(len(sent_intents6), 1)
        self.assertEqual(sent_intents6[0]['quantity'], '1.259')

        # R5 #7：原生 BEGIN IMMEDIATE 回滚与 SAVEPOINT ROLLBACK TO 后提交，StopLocks 与 DB 始终一致
        s7 = Store(Path(self.tmp.name) / 'r5_7.db')
        self.addCleanup(s7.close)
        st7 = StopLocks(s7)
        st7.add('account_liability')
        s7.db.execute('BEGIN IMMEDIATE')
        st7.recovered('account_liability', 'ACCOUNT_LIABILITY_RECOVERED', {'consecutive': 3})
        s7.db.execute('ROLLBACK')
        self.assertTrue(bool(st7))
        self.assertIn('account_liability', st7.reasons)
        with s7.transaction():
            s7.db.execute('SAVEPOINT sp7')
            st7.recovered('account_liability', 'ACCOUNT_LIABILITY_RECOVERED', {'consecutive': 3})
            s7.db.execute('ROLLBACK TO sp7')
            s7.db.execute('RELEASE sp7')
        self.assertTrue(bool(st7))
        st7.add('account_snapshot_unavailable')
        self.assertEqual(set(s7.meta('stop_locks', {}).keys()), {'account_liability', 'account_snapshot_unavailable'})

        # R5 #8：BEGIN 后首条 SELECT 异常必回滚，绝不残留打开事务
        s8 = Store(Path(self.tmp.name) / 'r5_8.db')
        self.addCleanup(s8.close)
        s8.db.execute('DROP TABLE table_revision')
        with self.assertRaises(sqlite3.OperationalError):
            with s8.read_snapshot():
                pass
        self.assertFalse(s8.db.in_transaction)
        self.assertEqual(s8.db.execute('PRAGMA query_only').fetchone()[0], 0)

        # R5 #9：延后告警在外层捕获提交、外层回滚、预设 query_only=ON 三种路径均落库且保持原 PRAGMA
        for mode in ('catch_commit', 'outer_rollback', 'preset_ro_file', 'preset_ro_mem'):
            s9 = Store(':memory:' if mode == 'preset_ro_mem' else Path(self.tmp.name) / f'r5_9_{mode}.db')
            self.addCleanup(s9.close)
            s9.set_meta('runtime_config', {'version': 'corrupt'})
            if mode == 'catch_commit':
                with s9.transaction():
                    try:
                        with s9.read_snapshot():
                            Settings(s9, clock=lambda: NOW).read()
                            raise ValueError('inner_reject')
                    except ValueError:
                        pass
            elif mode == 'outer_rollback':
                with self.assertRaisesRegex(RuntimeError, 'outer_abort'):
                    with s9.transaction():
                        with s9.read_snapshot():
                            Settings(s9, clock=lambda: NOW).read()
                        raise RuntimeError('outer_abort')
            else:
                s9.db.execute('PRAGMA query_only=ON')
                ro_trace9 = []
                if mode == 'preset_ro_file':
                    s9.db.set_trace_callback(ro_trace9.append)
                try:
                    with self.assertRaisesRegex(ValueError, 'ro_reject'):
                        with s9.read_snapshot():
                            Settings(s9, clock=lambda: NOW).read()
                            raise ValueError('ro_reject')
                finally:
                    if mode == 'preset_ro_file':
                        s9.db.set_trace_callback(None)
                if mode == 'preset_ro_file':
                    self.assertFalse(any('QUERY_ONLY=OFF' in q.upper() for q in ro_trace9))
                self.assertEqual(s9.db.execute('PRAGMA query_only').fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    s9.db.execute("INSERT INTO meta VALUES ('blocked', '1')")
                s9.db.execute('PRAGMA query_only=OFF')
            self.assertTrue(any(e['kind'] == 'CONFIG_DEFAULTS_ALERT' for e in s9.events()), mode)

        # R5 #10：首个重复 trigger_id 为 null 时仍保护第二个有效数字 trigger_id
        old_at = NOW - 10 * 86400
        s10 = Store(Path(self.tmp.name) / 'r5_10.db')
        self.addCleanup(s10.close)
        with s10.transaction():
            s10.db.execute("INSERT INTO triggers VALUES ('42', ?)", (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),))
            s10.db.execute("INSERT INTO triggers VALUES ('drop', ?)", (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),))
            s10.db.execute("INSERT INTO pairs VALUES ('p-null-dup', ?)", ('{"id":"p-null-dup","trigger_id":null,"trigger_id":42,"state":"CLOSED"}',))
        self.assertEqual(s10.prune_old_history(NOW), (0, 1))
        self.assertEqual(s10.db.execute("SELECT count(*) FROM triggers WHERE id='42'").fetchone()[0], 1)

        # R5 #11：旧库回填失败后重启必重试，不永久丢失重复 trigger_id 保护
        p11 = Path(self.tmp.name) / 'r5_11.db'
        c11 = sqlite3.connect(str(p11), isolation_level=None)
        c11.executescript(
            "CREATE TABLE pairs (id TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE triggers (id TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "INSERT INTO pairs VALUES ('p-leg', '{\"id\":\"p-leg\",\"trigger_id\":\"a\",\"trigger_id\":\"b\",\"state\":\"CLOSED\"}');"
        )
        c11.execute("INSERT INTO triggers VALUES ('b', ?)", (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),))
        c11.close()
        s11 = Store(p11)
        # 模拟首启回填失败后未写入 schema_migrations 标记
        with s11.transaction():
            s11.db.execute("DELETE FROM pair_trigger_audit_dirty")
            s11.db.execute("DELETE FROM schema_migrations WHERE name='pair_extra_refs_v1'")
        s11.close()
        s11_re = Store(p11)
        self.addCleanup(s11_re.close)
        self.assertEqual(s11_re.db.execute("SELECT count(*) FROM pair_trigger_audit_dirty WHERE pair_id='p-leg'").fetchone()[0], 1)
        self.assertEqual(s11_re.prune_old_history(NOW), (0, 0))
        self.assertEqual(s11_re.db.execute("SELECT count(*) FROM triggers WHERE id='b'").fetchone()[0], 1)

        # R5 #12：有 trigger、脏表为空时 _pending_extra_trigger_ids 零接触 pairs 表（O(1)）
        s12 = Store(Path(self.tmp.name) / 'r5_12.db')
        self.addCleanup(s12.close)
        with s12.transaction():
            s12.db.executemany(
                "INSERT INTO pairs VALUES (?, ?)",
                [(f'p{i}', json.dumps({'id': f'p{i}', 'trigger_id': f't{i}', 'state': 'CLOSED'})) for i in range(1000)],
            )
            s12.db.execute("INSERT INTO triggers VALUES ('old-t', ?)", (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),))
        traced12 = []
        s12.db.set_trace_callback(traced12.append)
        try:
            self.assertEqual(_pending_extra_trigger_ids(s12.db), (frozenset(), False, False))
        finally:
            s12.db.set_trace_callback(None)
        self.assertFalse(any('FROM pairs' in q for q in traced12))

        # R5 #13：当前敞口使用新鲜退出盘口价（199/200 -> 199.0 & 200.2），缺新鲜盘口返回 None
        pair13 = dict(
            id='p-r5-13', state='OPEN', opened_at=NOW, instruments=[inst_bn.dump(), inst_hl.dump()],
            remaining=['1', '1'], fx_band=dict(fx_ok, at=NOW),
            last_books=[
                {'bids': [['199', '10']], 'asks': [['199.5', '10']], 'received_at': NOW},
                {'bids': [['199.5', '10']], 'asks': [['200', '10']], 'received_at': NOW},
            ],
        )
        ords13 = [
            dict(cid='o13-0', pair_id='p-r5-13', leg=0, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
            dict(cid='o13-1', pair_id='p-r5-13', leg=1, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
        ]
        pos13 = api_position(pair13, ords13, NOW, current_fx=fx_ok_rows)
        self.assertAlmostEqual(pos13['legs'][0]['notional_usd'], 199.0, places=6)
        self.assertAlmostEqual(pos13['legs'][1]['notional_usd'], 200.2, places=6)
        pair13_stale_book = dict(pair13, last_books=[
            {'bids': [['199', '10']], 'asks': [['199.5', '10']], 'received_at': NOW - 65},
            {'bids': [['199.5', '10']], 'asks': [['200', '10']], 'received_at': NOW - 65},
        ])
        pos13_stale = api_position(pair13_stale_book, ords13, NOW, current_fx=fx_ok_rows)
        self.assertIsNone(pos13_stale['legs'][0]['notional_usd'])
        self.assertIsNone(pos13_stale['legs'][1]['notional_usd'])

        # R5 #14：累计 filled='0' 但 fills_detail 含正成交的 Maker 单不得被判为零成交撤单
        pair14_c = dict(id='p-r5-14', state='CLOSED', entry_mode='maker_taker', maker_cid='m14c',
                        maker_phase='DONE', accounting_pending=False, M_final='0', H_filled='0',
                        remaining=['0', '0'], exit_reason='maker_ttl', single_failure=False)
        ord14_c = [dict(cid='m14c', pair_id='p-r5-14', role='maker_open', state='TERMINAL',
                        accounting_pending=False, filled='0', fills_detail=[{'qty': '0.1', 'price': '100'}])]
        self.assertEqual(_maker_fill_status(pair14_c, ord14_c), 'unknown')

        # R5 #15：account_snapshot 含 ~9MB activity 且无持仓时 /positions 仅投影 FX 不触发 api_read_budget
        p15 = Path(self.tmp.name) / 'r5_15.db'
        s15 = Store(p15)
        self.addCleanup(s15.close)
        s15.db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES ('account_snapshot', ?)",
            (json.dumps({'external_fx': {}, 'activity': 'x' * (9 * 1024 * 1024)}),),
        )
        view15 = JournalView(p15, {}, clock=lambda: NOW)
        self.assertEqual(view15.get('positions', {}), [])

        # R5 #16：带有效 sources 但顶层 at='bad' 的 FX 字典必拒
        pos16 = api_position(pair13, ords13, NOW, current_fx={'sources': fx_ok_rows, 'at': 'bad'})
        self.assertIsNone(pos16['legs'][1]['notional_usd'])
        self.assertIsNone(pos16['current_spread_bps'])
        self.assertIsNone(pos16['unrealized_usd'])

    def test_r6_findings_1_to_20_regressions(self):
        """覆盖 Codex R6 全部 20 项对抗性复现（交易放行/定价限额精度/SQLite 审计裁剪/API 风控展示，纯 stdlib）。"""
        from decimal import localcontext
        from types import SimpleNamespace
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.api_data import _maker_fill_status, position as api_position
        from tools.crossex_exec.background import SnapshotCache
        from tools.crossex_exec.external import route_symbol
        from tools.crossex_exec.external_fx import quote_band as _quote_band
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        from tools.crossex_exec.stops import StopLocks
        from tools.crossex_exec.storage import _extract_top_level_trigger_ids
        from tools.fill_sim.core import Market, Spec

        def _fx_rows(bid, ask, at):
            return [
                {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
            ]

        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        inst_lt = Instrument(Market('lighter', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'LIGHTER_FUTURE_ETH_USDC', '0.01')
        funding_x = [
            {'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
            {'rate': '0', 'max_abs_24h': '0', 'interval': 3600, 'next': NOW + 3000, 'captured_at': NOW, 'history_ok': True},
        ]
        oi_x = [
            {'market_key': inst_bn.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_hl.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
        ]
        vals_x = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 15, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        # R6 #1：预留对冲在 SENT 提交后若时钟跨过另一活跃仓位 funding.next，recheck_reserved_release 必须拒发
        s1 = Store(Path(self.tmp.name) / 'r6_1.db')
        self.addCleanup(s1.close)
        clk1 = [NOW]
        fx1_rows = _fx_rows('1.0', '1.0', NOW)
        fx1 = {'coin': 'USDC', 'bid_min': '1.0', 'ask_max': '1.0', 'sources': fx1_rows}
        books1 = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['101.00', '50']], asks=[['101.01', '50']], received_at=NOW, exchange_at=NOW),
        ]
        q1 = maker_mod.quote_maker(
            [inst_bn, inst_hl], books1, ['0', '0'], {inst_bn.market.key: '0'},
            funding_x, ['10000000', '10000000'], '0', vals_x, '500', '150', oi_x, NOW, fx_band=fx1,
        )
        r1 = q1['reservation']
        pair1 = dict(
            id='p-r6-1', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=r1,
            config_at_open=dict(values=vals_x), funding=funding_x,
        )
        other_active1 = dict(
            id='p-r6-1-other', state='OPEN', instruments=[inst_bn.dump(), inst_hl.dump()],
            funding=[{'next': NOW + 0.6}, {'next': NOW + 3600}],
        )
        s1.pair(pair1)
        s1.pair(other_active1)
        m1_row = dict(
            pair_id='p-r6-1', cid='m-r6-1', leg=0, side='buy', instrument=pair1['instruments'][0],
            position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
            quantity=r1['quantity'], price=r1['maker_price'], state='TERMINAL', time_in_force='POC',
            filled=r1['quantity'], vwap=r1['maker_price'], average_price=r1['maker_price'], fee='0', accounting_pending=False,
        )
        s1.save_order(m1_row)
        k1 = '|'.join((*route_symbol(m1_row['instrument']), 'long'))
        snap1 = dict(
            equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4], liabilities=[],
            positions={k1: r1['quantity']}, notionals={k1: str(dec(r1['quantity']) * dec(r1['maker_price']))},
            captured_at=NOW, snapshot_version=1, external_fx={'USDC': fx1_rows},
        )
        s1.set_meta('account_equity_baseline', snap1['equity_by_venue'])
        s1.set_meta('account_snapshot_version', 1)
        s1.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            day=day(NOW), captured_at=NOW, snapshot_version=1, equity_revision=0, revision=0,
            program_daily='0', program_total='0', program_upnl='0', program_funding='0',
            program_funding_total='0', program_journal=_jfp(s1), external_fx={'USDC': _quote_band('USDC', fx1_rows, NOW)},
        ))
        lim1 = HardLimits(s1, lambda: snap1, clock=lambda: clk1[0])
        h1_intent = dict(
            pair_id='p-r6-1', cid='h-r6-1', leg=1, side='sell', instrument=pair1['instruments'][1],
            position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
            reserved_hedge_authorized=True, quantity=r1['reserved_leg_native_qty'][1],
            price=str(dec(r1['hedge_limit_price']) * inst_hl.multiplier),
        )
        lim1.check_order(h1_intent)
        s1.save_order(dict(h1_intent, state='SENT', filled='0'), 'SENT')
        clk1[0] = NOW + 0.65  # 模拟 SENT 提交后时钟跨过另一活跃仓位 funding.next (NOW+0.6)
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_funding_unverifiable'):
            lim1.recheck_reserved_release(h1_intent['cid'], snap1)

        # R6 #2：紧急对冲选价与放行必须用同一份已核验 FX 比较，且 release_edge 评估本次实际委托价而非原预留价
        fx2_rows = _fx_rows('0.995', '0.995', NOW)
        fx2 = {'coin': 'USDC', 'bid_min': '0.995', 'ask_max': '0.995', 'sources': fx2_rows}
        books2 = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['100.70', '50']], asks=[['100.71', '50']], received_at=NOW, exchange_at=NOW),
        ]
        q2 = maker_mod.quote_maker(
            [inst_bn, inst_hl], books2, ['0', '0'], {inst_bn.market.key: '0'},
            funding_x, ['10000000', '10000000'], '0', vals_x, '500', '150', oi_x, NOW, fx_band=fx2,
        )
        r2 = q2['reservation']
        pair2 = dict(id='p-r6-2', baseline_at_open='0', config_at_open=dict(values=vals_x), fill=q2)
        adverse_h2 = Book(bids=[['100.40', '50']], asks=[['100.41', '50']], received_at=NOW, exchange_at=NOW)
        flat_m2 = Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW)
        chosen2, note2 = maker_mod.select_hedge_price(
            r2, pair2, adverse_h2, flat_m2, r2['quantity'], [inst_bn, inst_hl], ['0', '0'], NOW, 2,
            maker_fill_price='100.00', fx_band=fx2,
        )
        self.assertIsNone(chosen2)
        self.assertEqual(note2, 'hedge_worse_than_reduce')
        emerg_ord2 = dict(
            leg=1, role='hedge_open', quantity=r2['reserved_leg_native_qty'][1],
            price=str(dec(r2['hedge_emergency_limit_price']) * inst_hl.multiplier),
        )
        with self.assertRaisesRegex(ValueError, 'review_rejected'):
            maker_mod.release_edge(
                r2, [flat_m2, Book(bids=[[r2['hedge_emergency_limit_price'], '50']], asks=[['101', '50']], received_at=NOW, exchange_at=NOW)],
                emerg_ord2, [inst_bn, inst_hl], ['0', '0'], dec(0), funding_x, dec(0), vals_x, OpeningLimits(), NOW,
                fx_band=fx2, maker_fill_price=dec('100.00'),
            )
        # 当 Maker 腿强平滑点远差于紧急对冲时，release_edge 放行并返回实际委托价对应的负 excess（非原预留价正值）
        bad_m2 = Book(bids=[['98.50', '50']], asks=[['98.51', '50']], received_at=NOW, exchange_at=NOW)
        emerg_ex2 = maker_mod.release_edge(
            r2, [bad_m2, Book(bids=[[r2['hedge_emergency_limit_price'], '50']], asks=[['101', '50']], received_at=NOW, exchange_at=NOW)],
            emerg_ord2, [inst_bn, inst_hl], ['0', '0'], dec(0), funding_x, dec(0), vals_x, OpeningLimits(), NOW,
            fx_band=fx2, maker_fill_price=dec('100.00'),
        )
        self.assertLess(emerg_ex2, dec(0))

        # R6 #3：_hedge_terms 异币对先分别折汇再求最坏损失，不得绕过 -20 USD 日亏损线
        s3 = Store(Path(self.tmp.name) / 'r6_3.db')
        self.addCleanup(s3.close)
        r3 = dict(
            maker_leg=0, hedge_leg=1, quantity='0.148', maker_price='100.00',
            hedge_limit_price='100.15', hedge_emergency_limit_price='100.00',
            hedge_max_usd='14.95', hedge_max_native_notional='14.95',
            maker_fee_rate='0', hedge_fee_rate='0.0002',
            reserved_leg_native_qty=['0.148', '0.148'], reserved_upper_price=['100.00', '100.15'],
        )
        pair3 = dict(
            id='p-r6-3', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=r3,
            config_at_open=dict(values=vals_x), funding=funding_x,
        )
        s3.pair(pair3)
        m3_row = dict(
            pair_id='p-r6-3', cid='m-r6-3', leg=0, side='buy', instrument=pair3['instruments'][0],
            position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
            quantity='0.148', price='100.00', state='TERMINAL', time_in_force='POC',
            filled='0.148', vwap='100.00', average_price='100.00', fee='0', accounting_pending=False,
        )
        s3.save_order(m3_row)
        k3 = '|'.join((*route_symbol(m3_row['instrument']), 'long'))
        snap3 = dict(
            equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4], liabilities=[],
            positions={k3: '0.148'}, notionals={k3: '14.8'},
            captured_at=NOW, snapshot_version=1, external_fx={'USDC': fx2_rows},
        )
        s3.set_meta('account_equity_baseline', snap3['equity_by_venue'])
        s3.set_meta('account_snapshot_version', 1)
        s3.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            day=day(NOW), captured_at=NOW, snapshot_version=1, equity_revision=0, revision=0,
            program_daily='-19.97', program_total='-19.97', program_upnl='0', program_funding='0',
            program_funding_total='0', program_journal=_jfp(s3), external_fx={'USDC': _quote_band('USDC', fx2_rows, NOW)},
        ))
        lim3 = HardLimits(s3, lambda: snap3, clock=lambda: NOW)
        h3_intent = dict(
            pair_id='p-r6-3', cid='h-r6-3', leg=1, side='sell', instrument=pair3['instruments'][1],
            position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
            reserved_hedge_authorized=True, quantity='0.148', price='100.15',
        )
        with self.assertRaisesRegex(ValueError, 'runtime_loss_limit'):
            lim3.check_order(h3_intent)

        # R6 #4：专用账户在最终快照前 account_snapshot_version 被删（变 None）必拒 account_snapshot_superseded
        p4 = Path(self.tmp.name) / 'r6_4.db'
        s4 = Store(p4)
        self.addCleanup(s4.close)
        cache4 = SnapshotCache(lambda: NOW, s4)
        snap4 = dict(equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4],
                     liabilities=[], positions={}, notionals={}, captured_at=NOW, snapshot_version=1)
        s4.set_meta('account_equity_baseline', snap4['equity_by_venue'])
        cache4.publish(snap4)
        lim4 = HardLimits(s4, cache4.read, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        c4_ext = sqlite3.connect(str(p4), isolation_level=None)
        self.addCleanup(c4_ext.close)
        orig_ce4 = lim4._check_equity
        def _del_ver_after_precheck(*a, **kw):
            res = orig_ce4(*a, **kw)
            c4_ext.execute("DELETE FROM meta WHERE key='account_snapshot_version'")
            return res
        lim4._check_equity = _del_ver_after_precheck
        ord4 = dict(cid='o-r6-4', pair_id='p-r6-4', leg=0, reduce_only=False, quantity='0.1',
                    price='100', instrument=inst_bn.dump(), position_side='long')
        with self.assertRaisesRegex(ValueError, 'account_snapshot_superseded'):
            lim4.check_order(ord4)

        # R6 #5：当前证明路径绝不跳过其他活跃仓位缺失/空 funding.next
        s5 = Store(Path(self.tmp.name) / 'r6_5.db')
        self.addCleanup(s5.close)
        s5.pair(pair1)
        s5.pair(dict(id='p-r6-5-bad', state='OPEN', instruments=[inst_bn.dump(), inst_hl.dump()],
                     funding=[{'next': None}, {}]))
        s5.save_order(m1_row)
        s5.set_meta('account_equity_baseline', snap1['equity_by_venue'])
        s5.set_meta('account_snapshot_version', 1)
        s5.set_meta('external_income', dict(s1.meta('external_income'), program_journal=_jfp(s5)))
        lim5 = HardLimits(s5, lambda: snap1, clock=lambda: NOW)
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_funding_unverifiable'):
            lim5.check_order(h1_intent)

        # R6 #6：StopLocks 读取失败保持阻断，且失败加锁在回滚后 flush() 与当前 DB 合并（绝不覆盖 account_liability）
        s6 = Store(Path(self.tmp.name) / 'r6_6.db')
        self.addCleanup(s6.close)
        stops6 = StopLocks(s6)
        stops6.add('account_liability')
        s6.db.execute('BEGIN IMMEDIATE')
        stops6.discard('account_liability')
        s6.db.execute('ROLLBACK')
        with patch.object(s6, 'cached_meta', side_effect=OSError('db_read_err')), \
                patch.object(s6, 'meta', side_effect=OSError('db_read_err')):
            self.assertTrue(bool(stops6))
        s6.db.execute('BEGIN IMMEDIATE')
        stops6.discard('account_liability')
        orig_set6 = s6.set_meta
        def _fail_pm(k, v):
            if k == 'stop_locks' and 'position_mismatch' in v:
                raise OSError('disk_full')
            return orig_set6(k, v)
        with patch.object(s6, 'set_meta', side_effect=_fail_pm):
            stops6.add('position_mismatch')
        s6.db.execute('ROLLBACK')
        stops6.flush()
        saved6 = s6.meta('stop_locks', {})
        self.assertIn('account_liability', saved6)
        self.assertIn('position_mismatch', saved6)

        # R6 #7：Hyperliquid ETH (sz_decimals=3, tick=0.01, bid=2020) 报价与选价均满足 price_grid().accept()
        books7 = [
            Book(bids=[['2000.00', '5']], asks=[['2000.01', '5']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['2020.00', '5']], asks=[['2020.10', '5']], received_at=NOW, exchange_at=NOW),
        ]
        vals7 = dict(vals_x, order_usd_max=50, maker_order_usd_max=50)
        q7 = maker_mod.quote_maker(
            [inst_bn, inst_hl], books7, ['0.0002', '0.0002'], {inst_bn.market.key: '0.0001'},
            funding_x, ['10000000', '10000000'], '0', vals7, '500', '150', oi_x, NOW, fx_band=fx1,
        )
        r7 = q7['reservation']
        hl_grid = inst_hl.price_grid()
        self.assertTrue(hl_grid.accept(r7['hedge_limit_price']))
        self.assertTrue(hl_grid.accept(r7['hedge_emergency_limit_price']))
        chosen7, note7 = maker_mod.select_hedge_price(
            r7, dict(id='p-r6-7', baseline_at_open='0', config_at_open=dict(values=vals7), fill=q7),
            Book(bids=[['2016.00', '5']], asks=[['2016.50', '5']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['1950.00', '5']], asks=[['1950.50', '5']], received_at=NOW, exchange_at=NOW),
            r7['quantity'], [inst_bn, inst_hl], ['0.0002', '0.0002'], NOW, 2,
            maker_fill_price=r7['maker_price'], fx_band=fx1,
        )
        self.assertEqual(note7, 'emergency_hedge')
        self.assertTrue(hl_grid.accept(chosen7))

        # R6 #8：新预留 USDC<1 原生上限不被 USD 15 压低；旧预留（仅 hedge_max_usd 原生值）check_order 放行足额对冲
        fx8_low_rows = _fx_rows('0.995', '0.995', NOW)
        fx8_low = {'coin': 'USDC', 'bid_min': '0.995', 'ask_max': '0.995', 'sources': fx8_low_rows}
        r8_new = dict(
            maker_leg=0, hedge_leg=1, quantity='0.149', maker_price='100.00',
            hedge_limit_price='101.00', hedge_emergency_limit_price='100.60',
            hedge_max_usd='14.999', hedge_max_native_notional='15.049',
            maker_fee_rate='0', hedge_fee_rate='0',
            reserved_leg_native_qty=['0.149', '0.149'], reserved_upper_price=['100.00', '101.00'],
        )
        chosen8, note8 = maker_mod.select_hedge_price(
            r8_new, dict(id='p-r6-8a', baseline_at_open='0', config_at_open=dict(values=vals_x)),
            Book(bids=[['100.90', '50']], asks=[['100.91', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['98.00', '50']], asks=[['98.01', '50']], received_at=NOW, exchange_at=NOW),
            '0.149', [inst_bn, inst_hl], ['0', '0'], NOW, 2,
            maker_fill_price='100.00', fx_band=fx8_low,
        )
        self.assertEqual(note8, 'emergency_hedge')
        self.assertGreater(dec('0.149') * chosen8, dec('15'))
        # 旧格式预留（无 hedge_max_native_notional），USDC FX=1.002 下 14.94208 USDC = 14.97196 USD <= 15 USD 放行
        s8 = Store(Path(self.tmp.name) / 'r6_8.db')
        self.addCleanup(s8.close)
        fx8_hi_rows = _fx_rows('1.000', '1.000', NOW)  # quote_band upper = 1.002
        r8_legacy = dict(
            maker_leg=0, hedge_leg=1, quantity='0.148', maker_price='100.00',
            hedge_limit_price='100.96', hedge_max_usd='14.94208',
            maker_fee_rate='0', hedge_fee_rate='0',
            reserved_leg_native_qty=['0.148', '0.148'], reserved_upper_price=['100.00', '100.96'],
        )
        pair8 = dict(
            id='p-r6-8b', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=r8_legacy,
            config_at_open=dict(values=vals_x), funding=funding_x,
        )
        s8.pair(pair8)
        m8_row = dict(m3_row, pair_id='p-r6-8b', cid='m-r6-8b')
        s8.save_order(m8_row)
        snap8 = dict(
            equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4], liabilities=[],
            positions={k3: '0.148'}, notionals={k3: '14.8'},
            captured_at=NOW, snapshot_version=1, external_fx={'USDC': fx8_hi_rows},
        )
        s8.set_meta('account_equity_baseline', snap8['equity_by_venue'])
        s8.set_meta('account_snapshot_version', 1)
        s8.set_meta('external_income', dict(
            s1.meta('external_income'), program_journal=_jfp(s8), external_fx={'USDC': _quote_band('USDC', fx8_hi_rows, NOW)},
        ))
        lim8 = HardLimits(s8, lambda: snap8, clock=lambda: NOW)
        lim8.check_order(dict(
            pair_id='p-r6-8b', cid='h-r6-8b', leg=1, side='sell', instrument=pair8['instruments'][1],
            position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
            reserved_hedge_authorized=True, quantity='0.148', price='100.96',
        ))

        # R6 #9：OI 14000 USD * 0.001 = 14 USD 预算在 USDC=1.005 时不得被突破
        fx9_rows = _fx_rows('1.005', '1.005', NOW)
        fx9 = {'coin': 'USDC', 'bid_min': '1.005', 'ask_max': '1.005', 'sources': fx9_rows}
        oi9 = [
            {'market_key': inst_bn.market.key, 'usd': '14000', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_hl.market.key, 'usd': '14000', 'at': NOW, 'unit_verified': True},
        ]
        q9 = maker_mod.quote_maker(
            [inst_bn, inst_hl], books1, ['0', '0'], {inst_bn.market.key: '0'},
            funding_x, ['10000000', '10000000'], '0', dict(vals_x, oi_fraction=0.001),
            '500', '150', oi9, NOW, fx_band=fx9,
        )
        self.assertLessEqual(dec(q9['reservation']['hedge_max_usd']), dec('14'))

        # R6 #10：默认 funding_stress_seconds=-1 异币对按折汇名义额计算净资费成本（0.027525 bp）
        f10 = [
            {'rate': '-0.001', 'max_abs_24h': '0.001', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
            {'rate': '-0.001', 'max_abs_24h': '0.001', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
        ]
        _, carry10, _, _ = maker_mod._reserved_edge(
            0, dec('100'), dec('101'), ['0', '0'], dec('0'), f10, dec('0'),
            dict(vals_x, funding_stress_seconds=-1), NOW,
            pricing_bounds=((dec(1), dec(1)), (dec('0.999'), dec('1.001'))), fx_buf=dec(0), cross_quote=True,
        )
        self.assertEqual(carry10, dec('0.027525'))

        # R6 #11：同币 USDC/USDC（HL↔Lighter）价格比与挂单边界不重复扣 FX 买卖价差
        fx11_wide = {'coin': 'USDC', 'bid_min': '0.999', 'ask_max': '1.001', 'sources': _fx_rows('0.999', '1.001', NOW)}
        oi11 = [
            {'market_key': inst_hl.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_lt.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
        ]
        books11 = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['100.34', '50']], asks=[['100.35', '50']], received_at=NOW, exchange_at=NOW),
        ]
        q11_eq = maker_mod.quote_maker(
            [inst_hl, inst_lt], books11, ['0', '0'], {inst_hl.market.key: '0'},
            funding_x, ['10000000', '10000000'], '0', vals_x, '500', '150', oi11, NOW, fx_band=fx1,
        )
        q11_wide = maker_mod.quote_maker(
            [inst_hl, inst_lt], books11, ['0', '0'], {inst_hl.market.key: '0'},
            funding_x, ['10000000', '10000000'], '0', vals_x, '500', '150', oi11, NOW, fx_band=fx11_wide,
        )
        self.assertEqual(dec(q11_eq['excess_bps']), dec(q11_wide['excess_bps']))
        self.assertEqual(dec(q11_eq['net_bps']), dec(q11_wide['net_bps']))

        # R6 #12：prec=2 下 CANCEL_PENDING -> HEDGE_PENDING 保持精确 M_final='0.148'，不被舍入为 '0.15'
        s12 = Store(Path(self.tmp.name) / 'r6_12.db')
        self.addCleanup(s12.close)
        eng12 = Engine.__new__(Engine)
        eng12.store = s12
        eng12.clock = lambda: NOW
        eng12.ws_books = None
        eng12.phase3_mode = 0
        eng12.stops = StopLocks(s12)
        eng12._maker_stopped = lambda _p: False
        eng12.alert = lambda *a, **kw: None
        term_m12 = dict(m3_row, cid='m-r6-12', pair_id='p-r6-12', filled='0.148', state='TERMINAL')
        eng12.executor = SimpleNamespace(order=lambda cid: term_m12, poll_order_once=lambda r, **kw: term_m12)
        pair12 = dict(
            id='p-r6-12', state='OPENING', maker_phase='CANCEL_PENDING', entry_mode='maker_taker',
            maker_cid='m-r6-12', maker_reservation=r3, instruments=[inst_bn.dump(), inst_hl.dump()],
            fill={'min_hedgeable_qty': '0.05'}, config_at_open=dict(values=vals_x),
            funding=funding_x, H_filled='0', hedge_attempts=0,
        )
        with localcontext() as ctx:
            ctx.prec = 2
            eng12._step_maker(pair12)
        self.assertEqual(pair12['M_final'], '0.148')
        self.assertEqual(pair12['maker_phase'], 'HEDGE_PENDING')

        # R6 #13：Maker SETTLING 保留已折汇的入场价差（100 USDT / 100.96 USDC @ bid_min=0.999 -> 85.904 bp）
        s13 = Store(Path(self.tmp.name) / 'r6_13.db')
        self.addCleanup(s13.close)
        fx13 = {'coin': 'USDC', 'bid_min': '0.999', 'ask_max': '1.001', 'sources': _fx_rows('0.999', '1.001', NOW)}
        eng13 = Engine.__new__(Engine)
        eng13.store = s13
        eng13.clock = lambda: NOW + 10
        eng13.ws_books = None
        eng13.phase3_mode = 0
        eng13.executor = SimpleNamespace(
            orders=lambda pair_id=None, exclude_states=(): [
                dict(leg=0, reduce_only=False, state='TERMINAL', filled='0.148', vwap='100', fee='0', accounting_pending=False),
                dict(leg=1, reduce_only=False, state='TERMINAL', filled='0.148', vwap='100.96', fee='0', accounting_pending=False),
            ],
            pending_writes={},
        )
        eng13.refresh_pair = lambda p: p.update(remaining=['0.148', '0.148'])
        eng13.resolve_exposure = lambda p: True
        eng13.quantities = lambda p: ['0.148', '0.148']
        eng13._entry_prices = lambda p, rows, fallback=True: (dec('100'), dec('100.96'))
        pair13 = dict(
            id='p-r6-13', state='OPENING', maker_phase='SETTLING', entry_mode='maker_taker',
            opened_at=NOW, baseline_at_open='0', excess_at_open='85.904',
            maker_reservation=r3, instruments=[inst_bn.dump(), inst_hl.dump()],
            fill={'min_hedgeable_qty': '0.05', 'fx_band': fx13}, config_at_open=dict(values=vals_x),
            funding=funding_x, remaining=['0.148', '0.148'], M_final='0.148', H_filled='0.148',
        )
        eng13._step_maker(pair13)
        self.assertEqual(pair13['maker_phase'], 'DONE')
        self.assertEqual(dec(pair13['excess_at_open']), dec('85.904'))

        # R6 #14：原生 BEGIN IMMEDIATE 内延后告警回滚后不丢失；文件库 query_only=ON 遇写锁绝不切 query_only=OFF 且解锁后补写
        s14a = Store(Path(self.tmp.name) / 'r6_14a.db')
        self.addCleanup(s14a.close)
        s14a.db.execute('BEGIN IMMEDIATE')
        with s14a.transaction():
            with s14a.read_snapshot():
                s14a.defer_event('ALERT', {'reason': 'raw_tx_deferred'})
        s14a.db.execute('ROLLBACK')
        evs14a = [e for e in s14a.events() if e['kind'] == 'ALERT']
        self.assertEqual(len(evs14a), 1)
        p14b = Path(self.tmp.name) / 'r6_14b.db'
        s14b = Store(p14b)
        self.addCleanup(s14b.close)
        c14_lock = sqlite3.connect(str(p14b), isolation_level=None)
        self.addCleanup(c14_lock.close)
        s14b.db.execute('PRAGMA query_only=ON')
        traced14b = []
        s14b.db.set_trace_callback(traced14b.append)
        try:
            c14_lock.execute('BEGIN IMMEDIATE')
            with s14b.read_snapshot():
                s14b.defer_event('ALERT', {'reason': 'locked_ro'})
            c14_lock.execute('ROLLBACK')
            evs14b = [e for e in s14b.events() if e['kind'] == 'ALERT']
        finally:
            s14b.db.set_trace_callback(None)
            s14b.db.execute('PRAGMA query_only=OFF')
        self.assertFalse(any('QUERY_ONLY=OFF' in q.upper().replace(' ', '') for q in traced14b))
        self.assertEqual(len(evs14b), 1)

        # R6 #15：超 4300 位整数导致 JSON 解析失败时保留脏标记并 fail-closed 阻断删除被引用 trigger
        s15 = Store(Path(self.tmp.name) / 'r6_15.db')
        self.addCleanup(s15.close)
        old_at = NOW - 10 * 86400
        big_json = '{"trigger_id":null,"trigger_id":"42","big":' + ('9' * 4500) + '}'
        self.assertEqual(_extract_top_level_trigger_ids(big_json), (False, 0, ()))
        with s15.transaction():
            s15.db.execute("INSERT INTO pairs VALUES ('p-big', ?)", (big_json,))
            s15.db.execute("INSERT INTO triggers VALUES ('42', ?)", (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),))
        self.assertEqual(s15.prune_old_history(NOW), (0, 0))
        self.assertEqual(s15.db.execute("SELECT count(*) FROM triggers WHERE id='42'").fetchone()[0], 1)
        self.assertEqual(s15.db.execute("SELECT count(*) FROM pair_trigger_audit_dirty WHERE pair_id='p-big'").fetchone()[0], 1)

        # R6 #16：无删除候选时，600 条脏 pair 按有界批次独立同步，第二次裁剪零查询 pairs
        s16 = Store(Path(self.tmp.name) / 'r6_16.db')
        self.addCleanup(s16.close)
        with s16.transaction():
            s16.db.executemany(
                "INSERT INTO pairs VALUES (?, ?)",
                [(f'pd{i:04d}', f'{{"trigger_id":"a{i}","trigger_id":"b{i}"}}') for i in range(600)],
            )
            s16.db.executemany(
                "INSERT INTO triggers VALUES (?, ?)",
                [(f'fresh-{i}', json.dumps({'received_at': NOW - 60, 'skip_reason': 'o'})) for i in range(513)],
            )
        self.assertEqual(s16.prune_old_history(NOW, max_batches=5), (0, 0))
        self.assertEqual(s16.db.execute("SELECT count(*) FROM pair_trigger_audit_dirty").fetchone()[0], 0)
        traced16 = []
        s16.db.set_trace_callback(traced16.append)
        try:
            self.assertEqual(s16.prune_old_history(NOW, max_batches=4), (0, 0))
        finally:
            s16.db.set_trace_callback(None)
        self.assertEqual(sum(1 for q in traced16 if 'SELECT value FROM pairs WHERE id=' in q), 0)

        # R6 #17 & #18：过期 exchange_at 不用于当前敞口；USDC 买入腿 unrealized_bps 分母锁定入场 FX
        fx_e18_rows = _fx_rows('0.995', '0.995', NOW - 30)
        fx_e18 = {'coin': 'USDC', 'bid_min': '0.995', 'ask_max': '0.995', 'sources': fx_e18_rows}
        fx_c18_rows = _fx_rows('1.005', '1.005', NOW)
        pair17 = dict(
            id='p-r6-17', state='OPEN', opened_at=NOW - 30, instruments=[inst_hl.dump(), inst_bn.dump()],
            remaining=['1', '1'], fx_band=fx_e18,
            last_books=[
                {'bids': [['199', '10']], 'asks': [['199.5', '10']], 'received_at': NOW, 'exchange_at': NOW - 3600},
                {'bids': [['199.5', '10']], 'asks': [['200', '10']], 'received_at': NOW, 'exchange_at': NOW - 3600},
            ],
        )
        ords17 = [
            dict(cid='o17-0', pair_id='p-r6-17', leg=0, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
            dict(cid='o17-1', pair_id='p-r6-17', leg=1, reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
        ]
        pos17 = api_position(pair17, ords17, NOW, current_fx=fx_c18_rows)
        self.assertIsNone(pos17['legs'][0]['notional_usd'])
        self.assertIsNone(pos17['legs'][1]['notional_usd'])
        pair18 = dict(pair17, last_books=[
            {'bids': [['102', '10']], 'asks': [['102.5', '10']], 'received_at': NOW, 'exchange_at': NOW},
            {'bids': [['100.5', '10']], 'asks': [['101', '10']], 'received_at': NOW, 'exchange_at': NOW},
        ])
        pos18 = api_position(pair18, ords17, NOW, current_fx=fx_c18_rows)
        self.assertIsNotNone(pos18['unrealized_usd'])
        self.assertIsNotNone(pos18['unrealized_bps'])
        implied_denom = pos18['unrealized_usd'] / pos18['unrealized_bps'] * 10000
        self.assertAlmostEqual(implied_denom, 99.5, places=6)

        # R6 #19：损坏 fills_detail（含 0 成交坏字段或正成交非列表）一律返回 unknown
        pair19 = dict(id='p-r6-19', state='CLOSED', entry_mode='maker_taker', maker_cid='m19',
                      maker_phase='DONE', accounting_pending=False, M_final='0', H_filled='0',
                      remaining=['0', '0'], exit_reason='maker_ttl', single_failure=False)
        self.assertEqual(
            _maker_fill_status(pair19, [dict(
                cid='m19', pair_id='p-r6-19', role='maker_open', state='TERMINAL',
                accounting_pending=False, filled='0', fills_detail=[{'qty': 0, 'price': 'bad', 'ts_ms': 'bad'}],
            )]),
            'unknown',
        )
        self.assertEqual(
            _maker_fill_status(pair19, [dict(
                cid='m19', pair_id='p-r6-19', role='maker_open', state='TERMINAL',
                accounting_pending=False, filled='1', fills_detail='bad',
            )]),
            'unknown',
        )

        # R6 #20：account_snapshot.external_fx.USDC="bad" 标量字符串不使 /positions 崩溃
        p20 = Path(self.tmp.name) / 'r6_20.db'
        s20 = Store(p20)
        self.addCleanup(s20.close)
        s20.db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES ('account_snapshot', ?)",
            (json.dumps({'external_fx': {'USDC': 'bad'}}),),
        )
        self.assertEqual(JournalView(p20, {}, clock=lambda: NOW).get('positions', {}), [])

    def test_r7_findings_1_to_15_regressions(self):
        """覆盖 Codex R7 全部 15 项对抗性复现（锚点 USDC 费折汇、release 修订与时钟顺序、StopLocks 原子性与回滚、紧急对冲/OI/精度/旧仓、json_type 白名单、明细冲突、Taker FX 资费与 SQLite 有界裁剪）。"""
        from decimal import localcontext
        from types import SimpleNamespace
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.api_data import _maker_fill_status
        from tools.crossex_exec.engine import _taker_depth_band
        from tools.crossex_exec.external import route_symbol
        from tools.crossex_exec.external_fx import quote_band as _quote_band
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        from tools.crossex_exec.stops import StopLocks
        from tools.fill_sim.core import Market, Spec

        def _fx_rows(bid, ask, at):
            return [
                {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
            ]

        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        funding_x = [
            {'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
            {'rate': '0', 'max_abs_24h': '0', 'interval': 3600, 'next': NOW + 3000, 'captured_at': NOW, 'history_ok': True},
        ]
        oi_x = [
            {'market_key': inst_bn.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_hl.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
        ]
        vals_x = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 15, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'usdc_live_enabled': 1, 'usdc_maker_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        # R7 #1：锚点路径 USDC 手续费按保守上界折汇（-19.98997 - 0.01*1.00701 = -20.0000401 <= -20 必阻断）
        s1 = Store(Path(self.tmp.name) / 'r7_1.db')
        self.addCleanup(s1.close)
        fx1_rows = _fx_rows('1.005', '1.005', NOW)
        r1 = dict(
            maker_leg=1, hedge_leg=0, quantity='0.14', maker_price='101.00',
            hedge_limit_price='100.00', hedge_emergency_limit_price='100.30',
            hedge_max_usd='14.042', hedge_max_native_notional='14.042',
            maker_fee_rate='0', hedge_fee_rate='0',
            reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.30', '101.00'],
        )
        anchor1 = dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            day=day(NOW), captured_at=NOW - 2, snapshot_version=1, equity_revision=0, revision=0,
            program_daily='-19.98997', program_total='-19.98997', program_upnl='0', program_funding='0',
            program_funding_total='0', program_journal=_jfp(s1),
            external_fx={'USDC': _quote_band('USDC', _fx_rows('1.005', '1.005', NOW - 2), NOW - 2)},
        )
        pair1 = dict(
            id='p-r7-1', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=r1,
            config_at_open=dict(values=vals_x), funding=funding_x, certified_proof_anchor=anchor1,
        )
        s1.pair(pair1)
        m1_row = dict(
            pair_id='p-r7-1', cid='m-r7-1', leg=1, side='sell', instrument=pair1['instruments'][1],
            position_side='short', reduce_only=False, role='maker_open', created_at=NOW - 1,
            quantity='0.14', price='101.00', state='TERMINAL', time_in_force='POC',
            filled='0.14', vwap='101.00', average_price='101.00', fee='0.01', accounting_pending=False,
        )
        s1.save_order(m1_row)
        k1 = '|'.join((*route_symbol(m1_row['instrument']), 'short'))
        snap1 = dict(
            equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4], liabilities=[],
            positions={k1: '0.14'}, notionals={k1: str(dec('0.14') * dec('101.00'))},
            captured_at=NOW, snapshot_version=2, external_fx={'USDC': fx1_rows},
        )
        s1.set_meta('account_equity_baseline', snap1['equity_by_venue'])
        s1.set_meta('account_snapshot_version', 2)
        s1.set_meta('external_income', dict(verified=False, reason='external_refresh_pending', snapshot_version=2))
        lim1 = HardLimits(s1, lambda: snap1, clock=lambda: NOW)
        h1_intent = dict(
            pair_id='p-r7-1', cid='h-r7-1', leg=0, side='buy', instrument=pair1['instruments'][0],
            position_side='long', reduce_only=False, role='hedge_open', time_in_force='IOC',
            reserved_hedge_authorized=True, quantity='0.14', price='100.00',
        )
        with self.assertRaisesRegex(ValueError, 'runtime_loss_limit'):
            lim1.check_order(h1_intent)

        # R7 #2 & #3：recheck_reserved_release 复核 external_attribution_revision，且最终取时在最后一次读库之后
        s2 = Store(Path(self.tmp.name) / 'r7_2.db')
        self.addCleanup(s2.close)
        fx2_rows = _fx_rows('1.0', '1.0', NOW)
        pair2 = dict(
            id='p-r7-2', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()],
            maker_reservation=dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.60',
                hedge_max_usd='14.2', hedge_max_native_notional='14.14',
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            ),
            config_at_open=dict(values=vals_x), funding=funding_x,
        )
        s2.pair(pair2)
        s2.pair(dict(id='p-r7-2-other', state='OPEN', instruments=[inst_bn.dump(), inst_hl.dump()],
                     funding=[{'next': NOW + 0.6}, {'next': NOW + 3600}]))
        m2_row = dict(
            pair_id='p-r7-2', cid='m-r7-2', leg=0, side='buy', instrument=pair2['instruments'][0],
            position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
            quantity='0.14', price='100.00', state='TERMINAL', time_in_force='POC',
            filled='0.14', vwap='100.00', average_price='100.00', fee='0', accounting_pending=False,
        )
        s2.save_order(m2_row)
        k2 = '|'.join((*route_symbol(m2_row['instrument']), 'long'))
        snap2 = dict(
            equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4], liabilities=[],
            positions={k2: '0.14'}, notionals={k2: '14.0'},
            captured_at=NOW, snapshot_version=1, external_fx={'USDC': fx2_rows},
        )
        s2.set_meta('account_equity_baseline', snap2['equity_by_venue'])
        s2.set_meta('account_snapshot_version', 1)
        s2.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            day=day(NOW), captured_at=NOW, snapshot_version=1, equity_revision=0, revision=0,
            program_daily='0', program_total='0', program_upnl='0', program_funding='0',
            program_funding_total='0', program_journal=_jfp(s2), external_fx={'USDC': _quote_band('USDC', fx2_rows, NOW)},
        ))
        clk2 = [NOW]
        lim2 = HardLimits(s2, lambda: snap2, clock=lambda: clk2[0])
        h2_intent = dict(
            pair_id='p-r7-2', cid='h-r7-2', leg=1, side='sell', instrument=pair2['instruments'][1],
            position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
            reserved_hedge_authorized=True, quantity='0.14', price='101.00',
        )
        lim2.check_order(h2_intent)
        s2.save_order(dict(h2_intent, state='SENT', filled='0'), 'SENT')
        # #2: 提高 external_attribution_revision 但保持 account_snapshot_version 不变 -> 必须拒放
        s2.set_meta('external_attribution_revision', 1)
        with self.assertRaisesRegex(ValueError, 'external_income_unverifiable'):
            lim2.recheck_reserved_release(h2_intent['cid'], snap2)
        s2.set_meta('external_attribution_revision', 0)
        # #3: 在读 account_snapshot_version 期间时钟跨过 funding.next (NOW+0.6) -> 必须拒放
        orig_cm2 = s2.cached_meta
        def _slow_cm(key, default=None):
            res = orig_cm2(key, default)
            if key == 'account_snapshot_version':
                clk2[0] = NOW + 0.65
            return res
        with patch.object(s2, 'cached_meta', side_effect=_slow_cm):
            with self.assertRaisesRegex(ValueError, 'reserved_hedge_funding_unverifiable'):
                lim2.recheck_reserved_release(h2_intent['cid'], snap2)

        # R7 #4 & #5：StopLocks 单写事务防并发丢锁；Store.transaction 回滚后保留待落库加锁并可 flush 恢复
        p4 = Path(self.tmp.name) / 'r7_4.db'
        s4a = Store(p4)
        self.addCleanup(s4a.close)
        s4b = Store(p4)
        self.addCleanup(s4b.close)
        stops4a = StopLocks(s4a)
        stops4b = StopLocks(s4b)
        stops4b.add('account_liability')
        stops4a.add('unknown_order')
        saved4 = s4a.meta('stop_locks', {})
        self.assertIn('account_liability', saved4)
        self.assertIn('unknown_order', saved4)
        s5 = Store(Path(self.tmp.name) / 'r7_5.db')
        self.addCleanup(s5.close)
        stops5 = StopLocks(s5)
        with self.assertRaises(RuntimeError):
            with s5.transaction():
                stops5.add('unknown_order')
                raise RuntimeError('rollback_after_add')
        self.assertTrue(bool(stops5))
        stops5.flush()
        self.assertIn('unknown_order', s5.meta('stop_locks', {}))

        # R7 #6：即使紧急委托价本身 excess >= required，缺少 Maker 盘口时 release_edge 仍必须拒绝
        r6 = dict(
            maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
            hedge_limit_price='100.96', hedge_emergency_limit_price='100.65',
            hedge_max_usd='14.2', hedge_max_native_notional='14.1344',
            maker_fee_rate='0', hedge_fee_rate='0',
            reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '100.96'],
        )
        with self.assertRaisesRegex(ValueError, 'review_rejected'):
            maker_mod.release_edge(
                r6, [None, Book(bids=[['100.65', '50']], asks=[['100.66', '50']], received_at=NOW, exchange_at=NOW)],
                dict(leg=1, role='hedge_open', quantity='0.14', price='100.65'),
                [inst_bn, inst_hl], ['0', '0'], dec(0), funding_x, dec(0), vals_x, OpeningLimits(), NOW,
                fx_band={'coin': 'USDC', 'bid_min': '1.0', 'ask_max': '1.0', 'sources': fx2_rows},
            )

        # R7 #7 & #8：卖出对冲腿按可成交买一核算 OI 预算；prec=3 调用上下文不破坏 quote_maker 预算精度
        fx7 = {'coin': 'USDC', 'bid_min': '1.005', 'ask_max': '1.005', 'sources': fx1_rows}
        books7 = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['101.50', '50']], asks=[['101.60', '50']], received_at=NOW, exchange_at=NOW),
        ]
        oi7 = [
            {'market_key': inst_bn.market.key, 'usd': '12612', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_hl.market.key, 'usd': '12612', 'at': NOW, 'unit_verified': True},
        ]
        q7 = maker_mod.quote_maker(
            [inst_bn, inst_hl], books7, ['0', '0'], {inst_bn.market.key: '0'},
            funding_x, ['10000000', '10000000'], '0', dict(vals_x, oi_fraction=0.001, maker_hedge_buffer_bps=5),
            '500', '150', oi7, NOW, fx_band=fx7,
        )
        self.assertLessEqual(dec(q7['quantity']) * dec('101.50') * dec('1.005'), dec('12.612'))
        oi8 = [
            {'market_key': inst_bn.market.key, 'usd': '13991', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_hl.market.key, 'usd': '13991', 'at': NOW, 'unit_verified': True},
        ]
        books8 = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['101.00', '50']], asks=[['101.01', '50']], received_at=NOW, exchange_at=NOW),
        ]
        with localcontext() as ctx:
            ctx.prec = 3
            q8 = maker_mod.quote_maker(
                [inst_bn, inst_hl], books8, ['0', '0'], {inst_bn.market.key: '0'},
                funding_x, ['10000000', '10000000'], '0', dict(vals_x, oi_fraction=0.001),
                '500', '150', oi8, NOW, fx_band={'coin': 'USDC', 'bid_min': '1.0', 'ask_max': '1.0', 'sources': fx2_rows},
            )
        self.assertLess(dec(q8['quantity']), dec('0.139'))

        # R7 #9：缺少 fill.fx_band 的基线遗留异币仓位在 SETTLING 顺利进入 DONE（不抛 fx_unavailable 卡死）
        s9 = Store(Path(self.tmp.name) / 'r7_9.db')
        self.addCleanup(s9.close)
        eng9 = Engine.__new__(Engine)
        eng9.store = s9
        eng9.clock = lambda: NOW + 10
        eng9.ws_books = None
        eng9.phase3_mode = 0
        eng9._trading_fx_band = lambda insts, now: (_ for _ in ()).throw(ValueError('fx_unavailable'))
        eng9.executor = SimpleNamespace(
            orders=lambda pair_id=None, exclude_states=(): [
                dict(leg=0, reduce_only=False, state='TERMINAL', filled='0.14', vwap='100', fee='0', accounting_pending=False),
                dict(leg=1, reduce_only=False, state='TERMINAL', filled='0.14', vwap='100.96', fee='0', accounting_pending=False),
            ],
            pending_writes={},
        )
        eng9.refresh_pair = lambda p: p.update(remaining=['0.14', '0.14'])
        eng9.resolve_exposure = lambda p: True
        eng9.quantities = lambda p: ['0.14', '0.14']
        eng9._entry_prices = lambda p, rows, fallback=True: (dec('100'), dec('100.96'))
        pair9 = dict(
            id='p-r7-9', state='OPENING', maker_phase='SETTLING', entry_mode='maker_taker',
            opened_at=NOW, baseline_at_open='0', excess_at_open='96',
            maker_reservation=r6, instruments=[inst_bn.dump(), inst_hl.dump()],
            fill={'min_hedgeable_qty': '0.05'}, config_at_open=dict(values=vals_x),
            funding=funding_x, remaining=['0.14', '0.14'], M_final='0.14', H_filled='0.14',
        )
        eng9._step_maker(pair9)
        self.assertEqual(pair9['maker_phase'], 'DONE')

        # R7 #10：真实 SQLite 只读连接放行 json_type，/positions 正确返回有效 USDC 腿名义额
        p10 = Path(self.tmp.name) / 'r7_10.db'
        s10 = Store(p10)
        self.addCleanup(s10.close)
        s10.set_meta('account_snapshot', {'external_fx': {'USDC': _fx_rows('1.0', '1.0', NOW)}})
        book10 = {'bids': [['100', '5']], 'asks': [['101', '5']], 'received_at': NOW, 'exchange_at': NOW}
        s10.pair(dict(
            id='p-r7-10', state='OPEN', remaining=['1', '1'], opened_at=NOW - 300,
            instruments=[inst_bn.dump(), inst_hl.dump()], last_books=[book10, book10],
        ))
        pos10 = JournalView(p10, {}, clock=lambda: NOW).get('positions', {})
        self.assertEqual(len(pos10), 1)
        self.assertAlmostEqual(pos10[0]['legs'][0]['notional_usd'], 100.0, places=6)
        self.assertIsNotNone(pos10[0]['legs'][1]['notional_usd'])
        self.assertAlmostEqual(pos10[0]['legs'][1]['notional_usd'], 101.0, places=6)

        # R7 #11：fills_detail 缺少必填字段（{"qty":0}）或明细合计与 filled 冲突一律返回 unknown
        pair11 = dict(id='p-r7-11', state='CLOSED', entry_mode='maker_taker', maker_cid='m11',
                      maker_phase='DONE', accounting_pending=False, M_final='0', H_filled='0',
                      remaining=['0', '0'], exit_reason='maker_ttl', single_failure=False)
        self.assertEqual(
            _maker_fill_status(pair11, [dict(
                cid='m11', pair_id='p-r7-11', role='maker_open', state='TERMINAL',
                accounting_pending=False, filled='0', fills_detail=[{'qty': 0}],
            )]),
            'unknown',
        )
        self.assertEqual(
            _maker_fill_status(pair11, [dict(
                cid='m11', pair_id='p-r7-11', role='maker_open', state='TERMINAL',
                accounting_pending=False, filled='1', fills_detail=[{'qty': 2, 'price': '100', 'ts_ms': 1000}],
            )]),
            'unknown',
        )

        # R7 #12：_taker_depth_band 传入异币 pricing_bounds 后与 review() 使用同一资金费门槛（0.027525 bps）
        f12 = [
            {'rate': '-0.001', 'max_abs_24h': '0.001', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
            {'rate': '-0.001', 'max_abs_24h': '0.001', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
        ]
        _, gap_no_fx = _taker_depth_band((dec('100'), dec('101')), dec('15'), dec('0'), f12, vals_x, NOW)
        _, gap_fx = _taker_depth_band(
            (dec('100'), dec('101')), dec('15'), dec('0'), f12, vals_x, NOW,
            pricing_bounds=((dec(1), dec(1)), (dec('0.999'), dec('1.001'))),
        )
        self.assertEqual(gap_fx - gap_no_fx, dec('0.027525'))

        # R7 #13：延后审计事件整批单事务提交，第二条瞬时失败整批回滚，重试后无重复事件
        s13 = Store(Path(self.tmp.name) / 'r7_13.db')
        self.addCleanup(s13.close)
        s13.db.execute("CREATE TEMP TRIGGER fail_b_once BEFORE INSERT ON events WHEN NEW.kind='B' BEGIN SELECT RAISE(ABORT, 'tmp_b_fail'); END;")
        ok13 = s13._flush_deferred_events([('A', {'n': 1}, None), ('B', {'n': 2}, None)], preset_ro=False)
        self.assertFalse(ok13)
        self.assertEqual(len(s13.events()), 0)
        s13.db.execute("DROP TRIGGER temp.fail_b_once")
        ok13_retry = s13._flush_deferred_events([('A', {'n': 1}, None), ('B', {'n': 2}, None)], preset_ro=False)
        self.assertTrue(ok13_retry)
        self.assertEqual([e['kind'] for e in s13.events()], ['A', 'B'])

        # R7 #14：关闭带待写 ALERT 的 Store 时若遇写锁失败则绝不关库丢弃，释放写锁后重调 close() 成功落库
        p14 = Path(self.tmp.name) / 'r7_14.db'
        s14 = Store(p14)
        c14 = sqlite3.connect(str(p14), isolation_level=None)
        self.addCleanup(c14.close)
        s14.db.execute('PRAGMA query_only=ON')
        c14.execute('BEGIN IMMEDIATE')
        with s14.read_snapshot():
            s14.defer_event('ALERT', {'reason': 'close_under_lock'})
        with self.assertRaisesRegex(sqlite3.OperationalError, 'pending_audit_events_unflushed'):
            s14.close()
        self.assertFalse(s14.closed)
        c14.execute('ROLLBACK')
        s14.close()
        self.assertTrue(s14.closed)
        self.assertEqual(c14.execute("SELECT count(*) FROM events WHERE kind='ALERT'").fetchone()[0], 1)

        # R7 #15：1500 条脏 pair + 1 条可删 trigger + max_batches=1 时严格有界同步（<=256 点查）
        s15 = Store(Path(self.tmp.name) / 'r7_15.db')
        self.addCleanup(s15.close)
        old_at = NOW - 10 * 86400
        with s15.transaction():
            s15.db.executemany(
                "INSERT INTO pairs VALUES (?, ?)",
                [(f'p15_{i:04d}', f'{{"trigger_id":"x{i}","trigger_id":"y{i}"}}') for i in range(1500)],
            )
            s15.db.execute("INSERT INTO triggers VALUES ('prunable-1', ?)", (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),))
        traced15 = []
        s15.db.set_trace_callback(traced15.append)
        try:
            self.assertEqual(s15.prune_old_history(NOW, max_batches=1), (0, 0))
        finally:
            s15.db.set_trace_callback(None)
        point_lookups = sum(1 for q in traced15 if 'SELECT value FROM pairs WHERE id=' in q)
        self.assertGreaterEqual(point_lookups, 1)
        self.assertLessEqual(point_lookups, 256)
        self.assertEqual(s15.db.execute("SELECT count(*) FROM pair_trigger_audit_dirty").fetchone()[0], 1372)

    def test_r8_findings_1_to_11_regressions(self):
        """覆盖 Codex R8 全部 11 项对抗性复现（卖对冲 150 USD 硬顶、SENT 后账本与父单状态、紧急对冲读费率后重取时、StopLocks 原生新事务/保存点与跨实例解锁、close 事务内告警、损坏标量不回退入场 FX、1+1e-30 精度、单 pair 2048 重复键上限）。"""
        from types import SimpleNamespace
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.api_data import _maker_fill_status
        from tools.crossex_exec.external import route_symbol
        from tools.crossex_exec.external_fx import quote_band as _quote_band
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        from tools.crossex_exec.stops import StopLocks
        from tools.fill_sim.core import Market, Spec

        def _fx_rows(bid, ask, at):
            return [
                {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
            ]

        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        funding_x = [
            {'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
            {'rate': '0', 'max_abs_24h': '0', 'interval': 3600, 'next': NOW + 3000, 'captured_at': NOW, 'history_ok': True},
        ]
        oi_x = [
            {'market_key': inst_bn.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_hl.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
        ]
        vals_x = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 150, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'usdc_live_enabled': 1, 'usdc_maker_enabled': 1,
            'maker_hedge_buffer_bps': 15, 'fx_drift_buffer_bps': 0,
        }

        # R8 #1：卖出对冲逐档成交名义额不得突破 150 USD 硬上限（101.50*1.46 + 101.35*50, USDC=1.005）
        fx1_rows = _fx_rows('1.005', '1.005', NOW)
        fx1 = {'coin': 'USDC', 'bid_min': '1.005', 'ask_max': '1.005', 'sources': fx1_rows}
        books1 = [
            Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['101.50', '1.46'], ['101.35', '50']], asks=[['101.60', '50']], received_at=NOW, exchange_at=NOW),
        ]
        q1 = maker_mod.quote_maker(
            [inst_bn, inst_hl], books1, ['0', '0'], {inst_bn.market.key: '0'},
            funding_x, ['10000000', '10000000'], '0', vals_x, '600', '150', oi_x, NOW, fx_band=fx1,
        )
        self.assertLessEqual(dec(q1['quantity']) * dec('101.50') * dec('1.005'), dec('150'))

        # R8 #2 & #6：SENT 后父单关闭、新增在途单或其他订单成交均被 recheck_reserved_release 拒发，且不接受旧 now_rel
        s2 = Store(Path(self.tmp.name) / 'r8_2.db')
        self.addCleanup(s2.close)
        fx2_rows = _fx_rows('1.0', '1.0', NOW)
        pair2 = dict(
            id='p-r8-2', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()],
            maker_reservation=dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.60',
                hedge_max_usd='14.2', hedge_max_native_notional='14.14',
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            ),
            config_at_open=dict(values=vals_x), funding=funding_x,
        )
        s2.pair(pair2)
        m2 = dict(
            pair_id='p-r8-2', cid='m-r8-2', leg=0, side='buy', instrument=pair2['instruments'][0],
            position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
            quantity='0.14', price='100.00', state='TERMINAL', time_in_force='POC',
            filled='0.14', vwap='100.00', average_price='100.00', fee='0', accounting_pending=False,
        )
        s2.save_order(m2)
        k2 = '|'.join((*route_symbol(m2['instrument']), 'long'))
        snap2 = dict(
            equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4], liabilities=[],
            positions={k2: '0.14'}, notionals={k2: '14.0'},
            captured_at=NOW, snapshot_version=1, external_fx={'USDC': fx2_rows},
        )
        s2.set_meta('account_equity_baseline', snap2['equity_by_venue'])
        s2.set_meta('account_snapshot_version', 1)
        s2.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            day=day(NOW), captured_at=NOW, snapshot_version=1, equity_revision=0, revision=0,
            program_daily='0', program_total='0', program_upnl='0', program_funding='0',
            program_funding_total='0', program_journal=_jfp(s2), external_fx={'USDC': _quote_band('USDC', fx2_rows, NOW)},
        ))
        clk2 = [NOW]
        lim2 = HardLimits(s2, lambda: snap2, clock=lambda: clk2[0])
        h2 = dict(
            pair_id='p-r8-2', cid='h-r8-2', leg=1, side='sell', instrument=pair2['instruments'][1],
            position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
            reserved_hedge_authorized=True, quantity='0.14', price='101.00',
        )
        lim2.check_order(h2)
        s2.save_order(dict(h2, state='SENT', filled='0'), 'SENT')
        # 2a) 父单已 CLOSED/DONE -> 必拒
        s2.pair(dict(pair2, state='CLOSED', maker_phase='DONE'))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_inactive'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        s2.pair(pair2)
        # 2b) 新增在途订单破坏账本/敞口 -> 必拒
        s2.save_order(dict(m2, cid='extra-inflight', pair_id='p-other', state='SENT', quantity='6.5', filled='0'))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_unverifiable'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        s2.db.execute("DELETE FROM orders WHERE cid='extra-inflight'")
        # 6) recheck_reserved_release 不接受外部传入旧时钟（仅 2 参），快照满 11s 必拒
        clk2[0] = NOW + 11.0
        with self.assertRaisesRegex(ValueError, 'account_snapshot_stale'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        with self.assertRaises(TypeError):
            lim2.recheck_reserved_release(h2['cid'], snap2, NOW)

        # R8 #3：紧急对冲在读费率耗时后盘口超 1s 年龄（0.9s + 0.2s = 1.1s）必拒
        s3 = Store(Path(self.tmp.name) / 'r8_3.db')
        self.addCleanup(s3.close)
        clk3 = [NOW + 0.9]
        eng3 = Engine.__new__(Engine)
        eng3.store = s3
        eng3.clock = lambda: clk3[0]
        eng3.opening_limits = OpeningLimits()
        eng3._maker_stopped = lambda _p: False
        eng3._ws_pair_books = lambda *a, **kw: None
        eng3._release_funding = lambda pair, *a, **kw: pair['funding']
        eng3._trading_fx_band = lambda insts, now: {'coin': 'USDC', 'bid_min': '1.0', 'ask_max': '1.0', 'sources': _fx_rows('1.0', '1.0', now)}
        def _slow_fees(insts, now):
            clk3[0] += 0.2  # 盘口年龄由 0.9s 变为 1.1s (>1s 红线)
            return ['0', '0']
        eng3.fees_for = _slow_fees
        eng3.maker_fees_for = lambda insts, now: {inst_bn.market.key: '0'}
        eng3.executor = SimpleNamespace(order=lambda cid: {'vwap': '100.00'})
        eng3.shutdown_requested = False
        eng3.risk = 'RUN'
        pair3 = dict(
            id='p-r8-3', maker_cid='m3', baseline_at_open='0',
            maker_reservation=pair2['maker_reservation'],
            config_at_open=dict(values=dict(vals_x, max_book_age_seconds=1)),
            funding=funding_x, fill={'taker_fees': ['0', '0']},
        )
        stale_after_fee_books = [
            Book(bids=[['98.00', '50']], asks=[['98.01', '50']], received_at=NOW, exchange_at=NOW),
            Book(bids=[['100.65', '50']], asks=[['100.66', '50']], received_at=NOW, exchange_at=NOW),
        ]
        with self.assertRaisesRegex(ValueError, 'maker_hedge_book_stale'):
            eng3._maker_release(
                pair3, dict(leg=1, role='hedge_open', quantity='0.14', price='100.65'),
                [inst_bn, inst_hl], stale_after_fee_books,
            )

        # R8 #4 & #5：StopLocks 原生回滚后立即开新事务仍阻断、保存点回滚后外层提交仍保锁、跨实例合法解锁不复活
        p4 = Path(self.tmp.name) / 'r8_4.db'
        s4a = Store(p4)
        self.addCleanup(s4a.close)
        s4b = Store(p4)
        self.addCleanup(s4b.close)
        st4a = StopLocks(s4a)
        st4b = StopLocks(s4b)
        # 4a) 原生事务加锁 -> 回滚 -> 立即开新原生事务 -> bool(st4a) 必为 True
        s4a.db.execute('BEGIN IMMEDIATE')
        st4a.add('unknown_order')
        s4a.db.execute('ROLLBACK')
        s4a.db.execute('BEGIN IMMEDIATE')
        try:
            self.assertTrue(bool(st4a))
        finally:
            s4a.db.execute('ROLLBACK')
        st4a.flush()
        self.assertIn('unknown_order', s4a.meta('stop_locks', {}))
        st4a.discard('unknown_order')
        # 4b) Store.transaction 内保存点加锁 -> ROLLBACK TO 保存点 -> 外层提交 -> 内存与库中均有该锁
        with s4a.transaction():
            s4a.db.execute('SAVEPOINT sp_lock')
            st4a.add('unknown_order')
            s4a.db.execute('ROLLBACK TO sp_lock')
            s4a.db.execute('RELEASE sp_lock')
        self.assertTrue(bool(st4a))
        self.assertIn('unknown_order', s4a.meta('stop_locks', {}))
        st4a.discard('unknown_order')
        # 5) 原生事务加锁并提交 -> 实例 2 合法解锁 -> 实例 1 不得误判回滚并复活锁
        s4a.db.execute('BEGIN IMMEDIATE')
        st4a.add('unknown_order')
        s4a.db.execute('COMMIT')
        st4b.discard('unknown_order')
        self.assertFalse(bool(st4a))
        st4a.flush()
        self.assertNotIn('unknown_order', s4a.meta('stop_locks', {}))

        # R8 #7：外层 Store.transaction 内存在 _txn_post_exit_events 时 close() 拒关库，退出事务后告警正常落库
        s7 = Store(Path(self.tmp.name) / 'r8_7.db')
        self.addCleanup(s7.close)
        with s7.transaction():
            with s7.read_snapshot():
                s7.defer_event('ALERT', {'reason': 'close_inside_txn'})
            with self.assertRaisesRegex(sqlite3.OperationalError, 'pending_audit_events_unflushed'):
                s7.close()
            self.assertFalse(s7.closed)
        self.assertEqual(len([e for e in s7.events() if e['kind'] == 'ALERT']), 1)

        # R8 #8：account_snapshot.external_fx.USDC="bad" 时 /positions 绝不回退到仍在有效期内的入场 FX
        p8 = Path(self.tmp.name) / 'r8_8.db'
        s8 = Store(p8)
        self.addCleanup(s8.close)
        s8.set_meta('account_snapshot', {'external_fx': {'USDC': 'bad'}})
        book8 = {'bids': [['100', '5']], 'asks': [['101', '5']], 'received_at': NOW, 'exchange_at': NOW}
        s8.pair(dict(
            id='p-r8-8', state='OPEN', remaining=['1', '1'], opened_at=NOW - 5,
            fx_band={'coin': 'USDC', 'bid_min': '1.0', 'ask_max': '1.0', 'sources': fx2_rows},
            instruments=[inst_bn.dump(), inst_hl.dump()], last_books=[book8, book8],
        ))
        pos8 = JournalView(p8, {}, clock=lambda: NOW).get('positions', {})
        self.assertEqual(len(pos8), 1)
        self.assertIsNone(pos8[0]['legs'][1]['notional_usd'])

        # R8 #9：filled='1' 但 fills_detail 为 1 + 1e-30（超 28 位精度）必判冲突 unknown
        pair9 = dict(id='p-r8-9', state='CLOSED', entry_mode='maker_taker', maker_cid='m9',
                     maker_phase='DONE', accounting_pending=False, M_final='1', H_filled='1',
                     remaining=['0', '0'], exit_reason='converged', single_failure=False)
        self.assertEqual(
            _maker_fill_status(pair9, [dict(
                cid='m9', pair_id='p-r8-9', role='maker_open', state='TERMINAL',
                accounting_pending=False, filled='1',
                fills_detail=[
                    {'qty': '1', 'price': '100', 'ts_ms': 1000},
                    {'qty': '1e-30', 'price': '100', 'ts_ms': 1001},
                ],
            )]),
            'unknown',
        )

        # R8 #10：单条脏 pair 含 2048 个重复 trigger_id 时 max_batches=1 不得写入 2048 行且 fail-closed 保住被引用 trigger
        s10 = Store(Path(self.tmp.name) / 'r8_10.db')
        self.addCleanup(s10.close)
        old_at = NOW - 10 * 86400
        huge_dup_pair = '{' + ','.join(f'"trigger_id":"t{i}"' for i in range(2048)) + '}'
        with s10.transaction():
            s10.db.execute("INSERT INTO pairs VALUES ('p-huge', ?)", (huge_dup_pair,))
            s10.db.execute("INSERT INTO triggers VALUES ('t2047', ?)", (json.dumps({'received_at': old_at, 'skip_reason': 'o'}),))
        self.assertEqual(s10.prune_old_history(NOW, max_batches=1), (0, 0))
        self.assertEqual(s10.db.execute("SELECT count(*) FROM pair_extra_trigger_refs").fetchone()[0], 0)
        self.assertEqual(s10.db.execute("SELECT count(*) FROM triggers WHERE id='t2047'").fetchone()[0], 1)

    def test_r9_findings_1_to_10_regressions(self):
        """覆盖 Codex R9 全部 10 项极端边界复现（发单前买一跳升破 150 USD、SENT 后新增活跃预留/删改本单/改他单费用、Maker 开仓读盘超 10s 快照 TTL、最终盘口年龄、StopLocks 私有事务日志抗跨实例 rev 递增、快照内 close 拒关库、4100 笔明细精确求和与不可哈希 entry_mode）。"""
        from types import SimpleNamespace
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.api_data import _maker_fill_status, trade as api_trade
        from tools.crossex_exec.external import route_symbol
        from tools.crossex_exec.external_fx import quote_band as _quote_band
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        from tools.crossex_exec.stops import StopLocks
        from tools.fill_sim.core import Market, Spec

        def _fx_rows(bid, ask, at):
            return [
                {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
                {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': bid, 'ask': ask, 'at': at, 'received_at': at},
            ]

        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        funding_x = [
            {'rate': '0', 'max_abs_24h': '0', 'interval': 28800, 'next': NOW + 7200, 'captured_at': NOW, 'history_ok': True},
            {'rate': '0', 'max_abs_24h': '0', 'interval': 3600, 'next': NOW + 3000, 'captured_at': NOW, 'history_ok': True},
        ]
        vals_x = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 150, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 1,
            'maker_enabled': 1, 'hl_enabled': 1, 'usdc_live_enabled': 1, 'usdc_maker_enabled': 1,
            'maker_hedge_buffer_bps': 15, 'fx_drift_buffer_bps': 0,
        }

        # R9 #1：卖出对冲发单前买一跳升至 104（可成交 153.33 USD > 150 USD），select 与 release_edge 均必拒 leg_notional_limit
        fx1_rows = _fx_rows('1.005', '1.005', NOW)
        fx1 = {'coin': 'USDC', 'bid_min': '1.005', 'ask_max': '1.005', 'sources': fx1_rows}
        r1 = dict(
            maker_leg=0, hedge_leg=1, quantity='1.467', maker_price='100.00',
            hedge_limit_price='101.19', hedge_emergency_limit_price='100.80',
            hedge_max_usd='149.99', hedge_max_native_notional='148.44573',
            maker_fee_rate='0', hedge_fee_rate='0',
            reserved_leg_native_qty=['1.467', '1.467'], reserved_upper_price=['100.00', '101.50'],
        )
        surged_h1 = Book(bids=[['104.00', '50']], asks=[['104.10', '50']], received_at=NOW, exchange_at=NOW)
        flat_m1 = Book(bids=[['100.00', '50']], asks=[['100.01', '50']], received_at=NOW, exchange_at=NOW)
        chosen1, note1 = maker_mod.select_hedge_price(
            r1, dict(id='p-r9-1', baseline_at_open='0', config_at_open=dict(values=vals_x)),
            surged_h1, flat_m1, '1.467', [inst_bn, inst_hl], ['0', '0'], NOW, 1,
            maker_fill_price='100.00', fx_band=fx1,
        )
        self.assertIsNone(chosen1)
        self.assertEqual(note1, 'leg_notional_limit')
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            maker_mod.release_edge(
                r1, [flat_m1, surged_h1],
                dict(leg=1, role='hedge_open', quantity='1.467', price='101.19'),
                [inst_bn, inst_hl], ['0', '0'], dec(0), funding_x, dec(0), vals_x, OpeningLimits(), NOW,
                fx_band=fx1,
            )

        # R9 #2, #5, #6：SENT 后新增活跃 Maker 预留超 600 USD、删/改本单 SENT 行、改他单 fee 均必拒
        s2 = Store(Path(self.tmp.name) / 'r9_2.db')
        self.addCleanup(s2.close)
        fx2_rows = _fx_rows('1.0', '1.0', NOW)
        pair2 = dict(
            id='p-r9-2', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()],
            maker_reservation=dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.60',
                hedge_max_usd='14.2', hedge_max_native_notional='14.14',
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            ),
            config_at_open=dict(values=vals_x), funding=funding_x,
        )
        s2.pair(pair2)
        m2 = dict(
            pair_id='p-r9-2', cid='m-r9-2', leg=0, side='buy', instrument=pair2['instruments'][0],
            position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
            quantity='0.14', price='100.00', state='TERMINAL', time_in_force='POC',
            filled='0.14', vwap='100.00', average_price='100.00', fee='0', accounting_pending=False,
        )
        s2.save_order(m2)
        k2 = '|'.join((*route_symbol(m2['instrument']), 'long'))
        snap2 = dict(
            equity_by_venue={'crossex': '500', 'bitget': '500'}, margins=[4, 4], liabilities=[],
            positions={k2: '0.14'}, notionals={k2: '14.0'},
            captured_at=NOW, snapshot_version=1, external_fx={'USDC': fx2_rows},
        )
        s2.set_meta('account_equity_baseline', snap2['equity_by_venue'])
        s2.set_meta('account_snapshot_version', 1)
        s2.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            day=day(NOW), captured_at=NOW, snapshot_version=1, equity_revision=0, revision=0,
            program_daily='0', program_total='0', program_upnl='0', program_funding='0',
            program_funding_total='0', program_journal=_jfp(s2), external_fx={'USDC': _quote_band('USDC', fx2_rows, NOW)},
        ))
        lim2 = HardLimits(s2, lambda: snap2, clock=lambda: NOW)
        h2 = dict(
            pair_id='p-r9-2', cid='h-r9-2', leg=1, side='sell', instrument=pair2['instruments'][1],
            position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
            reserved_hedge_authorized=True, quantity='0.14', price='101.00',
        )
        lim2.check_order(h2)
        # #5a: 本单 SENT 行不存在 -> 必拒
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        # #5b: 本单退回 INTENT -> 必拒
        s2.save_order(dict(h2, state='INTENT', filled='0'), 'INTENT')
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        # #5c: 本单改为 reduce_only=True -> 必拒
        s2.save_order(dict(h2, state='SENT', filled='0', reduce_only=True), 'SENT')
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        s2.save_order(dict(h2, state='SENT', filled='0'), 'SENT')
        # #6: 改写已成交 Maker 单 fee 0 -> 500 -> 必拒
        s2.save_order(dict(m2, fee='500'))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_unverifiable'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        s2.save_order(m2)
        # #2: 新增活跃 Maker 预留推高总敞口 -> 必拒
        s2.pair(dict(
            id='p-r9-2-extra', state='OPENING', maker_phase='RESTING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], funding=funding_x,
            maker_reservation=dict(
                maker_leg=0, hedge_leg=1, quantity='3', maker_price='100',
                hedge_limit_price='101', reserved_leg_native_qty=['3', '3'],
                reserved_upper_price=['100', '101'],
            ),
        ))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_unverifiable'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        s2.db.execute("DELETE FROM pairs WHERE id='p-r9-2-extra'")
        # 恢复正常后通过
        self.assertIsNotNone(lim2.recheck_reserved_release(h2['cid'], snap2))

        # R9 #7：StopLocks 原生事务回滚后，另一实例添加并解除无关锁递增 rev，原实例仍能精确检出回滚并保锁
        p7 = Path(self.tmp.name) / 'r9_7.db'
        s7a = Store(p7)
        self.addCleanup(s7a.close)
        s7b = Store(p7)
        self.addCleanup(s7b.close)
        st7a = StopLocks(s7a)
        st7b = StopLocks(s7b)
        s7a.db.execute('BEGIN IMMEDIATE')
        st7a.add('unknown_order')
        s7a.db.execute('ROLLBACK')
        st7b.add('other_unrelated_lock')
        st7b.discard('other_unrelated_lock')
        self.assertTrue(bool(st7a))
        st7a.flush()
        self.assertIn('unknown_order', s7a.meta('stop_locks', {}))
        # 且跨实例合法解锁原已提交锁仍绝不复活
        st7b.discard('unknown_order')
        self.assertFalse(bool(st7a))

        # R9 #8：在 read_snapshot() 内 defer_event 后立即 close() 必拒关库，退出快照后告警成功落库
        s8 = Store(Path(self.tmp.name) / 'r9_8.db')
        self.addCleanup(s8.close)
        with s8.read_snapshot():
            s8.defer_event('ALERT', {'reason': 'close_inside_snapshot'})
            with self.assertRaisesRegex(sqlite3.OperationalError, 'pending_audit_events_unflushed'):
                s8.close()
            self.assertFalse(s8.closed)
        self.assertEqual(len([e for e in s8.events() if e['kind'] == 'ALERT']), 1)

        # R9 #9：4100 笔 0.001 成交明细精确等于 filled='4.100'，应判 filled（不误触发 4096 跨度上限）
        pair9 = dict(id='p-r9-9', state='CLOSED', entry_mode='maker_taker', maker_cid='m9',
                     maker_phase='DONE', accounting_pending=False, M_final='4.100', H_filled='4.100',
                     remaining=['0', '0'], exit_reason='converged', single_failure=False)
        fills_4100 = [{'qty': '0.001', 'price': '100', 'ts_ms': 1000 + i} for i in range(4100)]
        self.assertEqual(
            _maker_fill_status(pair9, [dict(
                cid='m9', pair_id='p-r9-9', role='maker_open', state='TERMINAL',
                accounting_pending=False, filled='4.100', fills_detail=fills_4100,
            )]),
            'filled',
        )

        # R9 #10：不可哈希的 entry_mode={} / exit_reason={} 不使 /trades 抛 TypeError
        bad_pair10 = dict(
            id='p-r9-10', state='CLOSED', entry_mode={}, exit_reason={}, cancel_reason={},
            opened_at=NOW - 10, closed_at=NOW, instruments=[inst_bn.dump(), inst_hl.dump()],
            accounting_pending=False, funding_known=True, net_usd='0',
        )
        row10 = api_trade(bad_pair10, [])
        self.assertIsNone(row10['entry_mode'])
        self.assertIsNone(row10['exit_reason'])

    def test_r10_findings_1_to_9_regressions(self):
        """覆盖 Codex R10 全部 9 项极端边界复现（卖对冲盘口总敞口破 600、CROSSEX_MAX_LEG_USD 硬顶、Maker 退快照超 10s TTL、1h 低费率 600s 避让窗口、父单预留条款修改、任意停机锁、嵌套保存点解锁回滚、缺失 filled 与子 ULP 浮点篡改）。"""
        import json
        import os
        from tools.fill_sim.core import Book, Market, Spec
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        from tools.crossex_exec.stops import StopLocks

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        fx_rows = [
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
            {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
            {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
        ]
        fx_band = quote_band('USDC', fx_rows, NOW)
        ext_fx = {'USDC': fx_band}
        funding_std = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        def _make_reserved_env(db_name, *, config=None, funding_rows=None, extra_notional='0', hedge_max_usd='14.20'):
            st = Store(Path(self.tmp.name) / db_name)
            self.addCleanup(st.close)
            stem = db_name.replace('.db', '')
            res = dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.20',
                hedge_max_usd=hedge_max_usd, hedge_max_native_notional=hedge_max_usd,
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            )
            f_use = funding_rows if funding_rows is not None else funding_std
            pair = dict(
                id='p-' + stem, state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=res,
                config_at_open=dict(values=vals), funding=f_use, baseline_at_open='0',
            )
            st.pair(pair)
            m_ord = dict(
                pair_id=pair['id'], cid='m-' + stem, leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
                quantity='0.14', price='100.00', state='TERMINAL', time_in_force='POC',
                filled='0.14', vwap='100.00', average_price='100.00', fee=1.0, accounting_pending=False,
            )
            st.save_order(m_ord)
            h_int = dict(
                pair_id=pair['id'], cid='h-' + stem, leg=1, side='sell', instrument=inst_hl.dump(),
                position_side='short', reduce_only=False, role='hedge_open', created_at=NOW,
                quantity='0.14', price='101.00', time_in_force='IOC', reserved_hedge_authorized=True,
            )
            st.save_order(dict(h_int, state='INTENT', filled='0'))
            notionals = {'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '14'}
            positions = {'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '0.14'}
            if dec(extra_notional) > 0:
                inst_btc = Instrument(Market('binance', 'future', 'BTCUSDT'), Spec('BTC', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_BTCUSDT_USDT', '0.01')
                st.save_order(dict(
                    pair_id='p-existing-' + stem, cid='ex-' + stem, leg=0, side='buy',
                    instrument=inst_btc.dump(), position_side='long', reduce_only=False,
                    role='taker_open', created_at=NOW - 10, quantity='1', price=str(extra_notional),
                    state='TERMINAL', time_in_force='IOC', filled='1', vwap=str(extra_notional),
                    average_price=str(extra_notional), fee='0', accounting_pending=False,
                ))
                notionals['crossex|BINANCE_FUTURE_BTCUSDT_USDT|long'] = str(extra_notional)
                positions['crossex|BINANCE_FUTURE_BTCUSDT_USDT|long'] = '1'
            snap = dict(
                equity_by_venue={'crossex': '1000', 'bitget': '1000'}, margins=[4, 4], liabilities=[],
                positions=positions, notionals=notionals,
                marks={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '100.00'},
                external_fx={'USDC': fx_rows}, snapshot_version=1, captured_at=NOW,
            )
            st.set_meta('account_equity_baseline', snap['equity_by_venue'])
            st.set_meta('account_snapshot_version', 1)
            st.set_meta('external_income', dict(
                verified=True, scope='program', snapshot_version=1, captured_at=NOW,
                day=day(NOW), revision=0, equity_revision=0, funding_verified=True,
                funding_daily_verified=True, program_daily='0', program_total='0',
                program_upnl='0', program_funding='0', program_funding_total='0',
                external_fx=ext_fx, program_journal=_jfp(st),
            ))
            clk = [NOW]
            lim = HardLimits(st, lambda: snap, config=config, clock=lambda: clk[0])
            return st, pair, m_ord, h_int, snap, lim, clk

        # R10 #1：卖出对冲总敞口复核使用盘口可执行跳升价（571.60 + 14 + 0.14*104*1.002 = 600.18912 > 600）必拒
        s1, p1, m1, h1, snap1, lim1, _ = _make_reserved_env(
            'r10_1.db', extra_notional='571.60', hedge_max_usd='15.00',
        )
        lim1.check_order(h1)
        s1.save_order(dict(h1, state='SENT', filled='0'))
        with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
            lim1.recheck_reserved_release(h1['cid'], snap1, hedge_exec_price='104.00')
        # 盘口未跳升（101.00 → 599.76828 <= 600）正常放行
        self.assertIsNotNone(lim1.recheck_reserved_release(h1['cid'], snap1, hedge_exec_price='101.00'))

        # R10 #2：CROSSEX_MAX_LEG_USD=14.30 下，买一 104（14.58912 USD）在选价、release_edge 与最终放行全链路拦截
        s2, p2, m2, h2, snap2, lim2, _ = _make_reserved_env(
            'r10_2.db', config={'CROSSEX_MAX_LEG_USD': '14.30'},
        )
        res2 = dict(p2['maker_reservation'], hedge_max_usd='150', hedge_max_native_notional='150')
        p2_hi = dict(p2, maker_reservation=res2)
        s2.pair(p2_hi)
        bid_surge_bk = Book(bids=[['104.00', '10']], asks=[['104.10', '10']], received_at=NOW, exchange_at=NOW)
        flat_m_bk = Book(bids=[['100.00', '10']], asks=[['100.01', '10']], received_at=NOW, exchange_at=NOW)
        chosen2, note2 = maker_mod.select_hedge_price(
            res2, p2_hi, bid_surge_bk, flat_m_bk, '0.14', [inst_bn, inst_hl], ['0', '0'], NOW, 2,
            maker_fill_price='100.00', fx_band=fx_band, max_leg_usd='14.30',
        )
        self.assertIsNone(chosen2)
        self.assertEqual(note2, 'leg_notional_limit')
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            maker_mod.release_edge(
                res2, [flat_m_bk, bid_surge_bk], h2, [inst_bn, inst_hl], ['0', '0'], dec(0),
                funding_std, dec(0), vals, OpeningLimits(), NOW, fx_band=fx_band, max_leg_usd='14.30',
            )
        # 环境变量兜底同样生效
        prev_env = os.environ.get('CROSSEX_MAX_LEG_USD')
        try:
            os.environ['CROSSEX_MAX_LEG_USD'] = '14.30'
            with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
                maker_mod.release_edge(
                    res2, [flat_m_bk, bid_surge_bk], h2, [inst_bn, inst_hl], ['0', '0'], dec(0),
                    funding_std, dec(0), vals, OpeningLimits(), NOW, fx_band=fx_band,
                )
        finally:
            if prev_env is None:
                os.environ.pop('CROSSEX_MAX_LEG_USD', None)
            else:
                os.environ['CROSSEX_MAX_LEG_USD'] = prev_env
        lim2.check_order(h2)
        s2.save_order(dict(h2, state='SENT', filled='0'))
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            lim2.recheck_reserved_release(h2['cid'], snap2, hedge_exec_price='104.00')

        # R10 #3：Maker 开仓 check_order 退出读快照期间时钟从 9.9s 跨到 10.1s，recheck_open_ttl 必拒
        s3, p3, _, _, snap3, lim3, clk3 = _make_reserved_env('r10_3.db')
        snap3['captured_at'] = NOW - 9.9
        open_ord3 = dict(
            pair_id=p3['id'], cid='post-r10-3', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='maker_open', created_at=NOW,
            quantity='0.14', price='100.00', time_in_force='POC',
        )
        lim3.check_order(open_ord3)
        self.assertIsNone(lim3.recheck_open_ttl(open_ord3['cid'], NOW))
        with self.assertRaisesRegex(ValueError, 'account_snapshot_stale'):
            lim3.recheck_open_ttl(open_ord3['cid'], NOW + 0.2)

        # R10 #4：1h 低费率合约初检距结算 600.2s，账本复核推进 0.4s 至 599.8s 必被 600s 避让窗口拦截
        funding_1h = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 600.2, 'rate': '0.0001', 'max_abs_24h': '0.0001', 'interval': 3600},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        s4, p4, _, h4, snap4, lim4, clk4 = _make_reserved_env('r10_4.db', funding_rows=funding_1h)
        lim4.check_order(h4)
        s4.save_order(dict(h4, state='SENT', filled='0'))
        clk4[0] = NOW + 0.4  # 距结算仅剩 599.8s < 600s
        with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
            lim4.recheck_reserved_release(h4['cid'], snap4)

        # R10 #5：SENT 后保持 HEDGE_PENDING 但篡改父单 hedge_max_usd（14.20 → 7）必被拒
        s5, p5, _, h5, snap5, lim5, _ = _make_reserved_env('r10_5.db')
        lim5.check_order(h5)
        s5.save_order(dict(h5, state='SENT', filled='0'))
        p5_mut = dict(p5, maker_reservation=dict(p5['maker_reservation'], hedge_max_usd='7'))
        s5.pair(p5_mut)
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_inactive'):
            lim5.recheck_reserved_release(h5['cid'], snap5)

        # R10 #6：最终只读快照内发现任意全局停机锁（如 unknown_order）必拒
        s6, p6, _, h6, snap6, lim6, _ = _make_reserved_env('r10_6.db')
        lim6.check_order(h6)
        s6.save_order(dict(h6, state='SENT', filled='0'))
        s6.set_meta('stop_locks', {'unknown_order': ['global']})
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_stopped'):
            lim6.recheck_reserved_release(h6['cid'], snap6)

        # R10 #7：原生事务加锁 -> 保存点内解除 -> 先回滚保存点再回滚外层事务，锁必须完整保留并可落库
        s7 = Store(Path(self.tmp.name) / 'r10_7.db')
        self.addCleanup(s7.close)
        st7 = StopLocks(s7)
        s7.db.execute('BEGIN IMMEDIATE')
        st7.add('unknown_order')
        s7.db.execute('SAVEPOINT sp_r10')
        st7.discard('unknown_order')
        s7.db.execute('ROLLBACK TO sp_r10')
        self.assertTrue(bool(st7))
        s7.db.execute('ROLLBACK')
        self.assertTrue(bool(st7))
        st7.flush()
        self.assertIn('unknown_order', s7.meta('stop_locks', {}))
        # 对照：若保存点 RELEASE 且外层 COMMIT，解锁生效且不再复活
        s7.db.execute('BEGIN IMMEDIATE')
        st7.discard('unknown_order')
        s7.db.execute('COMMIT')
        self.assertFalse(bool(st7))
        self.assertEqual(s7.meta('stop_locks', {}), {})

        # R10 #8：SENT 行 JSON 删除 filled 字段不得默认 0 放行
        s8, p8, _, h8, snap8, lim8, _ = _make_reserved_env('r10_8.db')
        lim8.check_order(h8)
        sent8 = dict(h8, state='SENT')
        sent8.pop('filled', None)
        s8.save_order(sent8)
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim8.recheck_reserved_release(h8['cid'], snap8)

        # R10 #9：直接改写他单 JSON 数值 fee 1.0 → 1.0000000000000001（低于 float64 ULP）必被原文比对拦截
        s9, p9, m9, h9, snap9, lim9, _ = _make_reserved_env('r10_9.db')
        lim9.check_order(h9)
        s9.save_order(dict(h9, state='SENT', filled='0'))
        raw9 = s9.db.execute('SELECT value FROM orders WHERE cid=?', (m9['cid'],)).fetchone()[0]
        raw9_mut = raw9.replace('"fee":1.0', '"fee":1.0000000000000001').replace('"fee": 1.0', '"fee": 1.0000000000000001')
        self.assertNotEqual(raw9_mut, raw9)
        s9.db.execute('UPDATE orders SET value=? WHERE cid=?', (raw9_mut, m9['cid']))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_unverifiable'):
            lim9.recheck_reserved_release(h9['cid'], snap9)

    def test_r11_findings_1_to_8_regressions(self):
        """覆盖 Codex R11 全部 8 项极端边界复现（行内 cid 篡改、重复 JSON 键、Maker 开仓快照内停机锁、预留单腿可执行上限、external_income.verified true->1、资金费率 60/180s 时效、history_ok 字符串 'false' 与买入对冲单腿硬顶）。"""
        from tools.fill_sim.core import Book, Market, Spec
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        fx_rows = [
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
            {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
            {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
        ]
        fx_band = quote_band('USDC', fx_rows, NOW)
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        def _setup(db_name, *, hedge_max_usd='15.00', extra_notional='571.60', funding_rows=None):
            st = Store(Path(self.tmp.name) / db_name)
            self.addCleanup(st.close)
            stem = db_name.replace('.db', '')
            res = dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.20',
                hedge_max_usd=hedge_max_usd, hedge_max_native_notional=hedge_max_usd,
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            )
            pair = dict(
                id='p-' + stem, state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=res,
                config_at_open=dict(values=vals), funding=funding_rows or funding_ok, baseline_at_open='0',
            )
            st.pair(pair)
            m_ord = dict(
                pair_id=pair['id'], cid='m-' + stem, leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
                quantity='0.14', price='100.00', state='TERMINAL', time_in_force='POC',
                filled='0.14', vwap='100.00', average_price='100.00', fee='0', accounting_pending=False,
            )
            st.save_order(m_ord)
            h_int = dict(
                pair_id=pair['id'], cid='h-' + stem, leg=1, side='sell', instrument=inst_hl.dump(),
                position_side='short', reduce_only=False, role='hedge_open', created_at=NOW,
                quantity='0.14', price='101.00', time_in_force='IOC', reserved_hedge_authorized=True,
            )
            st.save_order(dict(h_int, state='INTENT', filled='0'))
            notionals = {'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '14'}
            positions = {'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '0.14'}
            if dec(extra_notional) > 0:
                inst_btc = Instrument(Market('binance', 'future', 'BTCUSDT'), Spec('BTC', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_BTCUSDT_USDT', '0.01')
                st.save_order(dict(
                    pair_id='p-ex-' + stem, cid='ex-' + stem, leg=0, side='buy',
                    instrument=inst_btc.dump(), position_side='long', reduce_only=False,
                    role='taker_open', created_at=NOW - 10, quantity='1', price=str(extra_notional),
                    state='TERMINAL', time_in_force='IOC', filled='1', vwap=str(extra_notional),
                    average_price=str(extra_notional), fee='0', accounting_pending=False,
                ))
                notionals['crossex|BINANCE_FUTURE_BTCUSDT_USDT|long'] = str(extra_notional)
                positions['crossex|BINANCE_FUTURE_BTCUSDT_USDT|long'] = '1'
            snap = dict(
                equity_by_venue={'crossex': '1000', 'bitget': '1000'}, margins=[4, 4], liabilities=[],
                positions=positions, notionals=notionals,
                marks={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '100.00'},
                external_fx={'USDC': fx_rows}, snapshot_version=1, captured_at=NOW,
            )
            st.set_meta('account_equity_baseline', snap['equity_by_venue'])
            st.set_meta('account_snapshot_version', 1)
            st.set_meta('external_income', dict(
                verified=True, scope='program', snapshot_version=1, captured_at=NOW,
                day=day(NOW), revision=0, equity_revision=0, funding_verified=True,
                funding_daily_verified=True, program_daily='0', program_total='0',
                program_upnl='0', program_funding='0', program_funding_total='0',
                external_fx={'USDC': fx_band}, program_journal=_jfp(st),
            ))
            clk = [NOW]
            lim = HardLimits(st, lambda: snap, clock=lambda: clk[0])
            return st, pair, h_int, snap, lim, clk

        # R11 #1：仅修改 SENT 行 JSON 内 cid 字段（保留主键不变）必触发 reserved_hedge_cid_conflict
        s1, _, h1, snap1, lim1, _ = _setup('r11_1.db')
        lim1.check_order(h1)
        s1.save_order(dict(h1, state='SENT', filled='0'))
        raw1 = s1.db.execute('SELECT value FROM orders WHERE cid=?', (h1['cid'],)).fetchone()[0]
        s1.db.execute('UPDATE orders SET value=? WHERE cid=?', (raw1.replace(h1['cid'], 'tampered-cid'), h1['cid']))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim1.recheck_reserved_release(h1['cid'], snap1, hedge_exec_price='104.00')

        # R11 #2：SENT 行注入重复键 {"state":"SHADOW",...,"state":"SENT"} 必触发 reserved_hedge_cid_conflict
        s2, _, h2, snap2, lim2, _ = _setup('r11_2.db')
        lim2.check_order(h2)
        s2.save_order(dict(h2, state='SENT', filled='0'))
        raw2 = s2.db.execute('SELECT value FROM orders WHERE cid=?', (h2['cid'],)).fetchone()[0]
        s2.db.execute('UPDATE orders SET value=? WHERE cid=?', ('{"state":"SHADOW",' + raw2[1:], h2['cid']))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict|duplicate_json_key'):
            lim2.recheck_reserved_release(h2['cid'], snap2, hedge_exec_price='104.00')

        # R11 #3：Maker 开仓最终 HardLimits.check_order 快照内检出已提交 stop_locks / stop_reason 必拒
        s3, p3, _, snap3, lim3, _ = _setup('r11_3.db', extra_notional='0')
        open_ord3 = dict(
            pair_id=p3['id'], cid='post-r11-3', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='maker_open', created_at=NOW,
            quantity='0.14', price='100.00', time_in_force='POC',
        )
        s3.set_meta('stop_locks', {'unknown_order': ['global']})
        s3.set_meta('stop_reason', 'unknown_order')
        with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
            lim3.check_order(open_ord3)

        # R11 #4：预留 hedge_max_usd=14.20 下，买一跳升至 104（14.58912 USD）在选价、release_edge 与最终放行全链路拦截
        s4, p4, h4, snap4, lim4, _ = _setup('r11_4.db', hedge_max_usd='14.20', extra_notional='0')
        bid104 = Book(bids=[['104.00', '10']], asks=[['104.10', '10']], received_at=NOW, exchange_at=NOW)
        flat_m = Book(bids=[['100.00', '10']], asks=[['100.01', '10']], received_at=NOW, exchange_at=NOW)
        chosen4, note4 = maker_mod.select_hedge_price(
            p4['maker_reservation'], p4, bid104, flat_m, '0.14', [inst_bn, inst_hl], ['0', '0'], NOW, 2,
            maker_fill_price='100.00', fx_band=fx_band,
        )
        self.assertIsNone(chosen4)
        self.assertEqual(note4, 'leg_notional_limit')
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            maker_mod.release_edge(
                p4['maker_reservation'], [flat_m, bid104], h4, [inst_bn, inst_hl], ['0', '0'], dec(0),
                funding_ok, dec(0), vals, OpeningLimits(), NOW, fx_band=fx_band,
            )
        lim4.check_order(h4)
        s4.save_order(dict(h4, state='SENT', filled='0'))
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            lim4.recheck_reserved_release(h4['cid'], snap4, hedge_exec_price='104.00')

        # R11 #5：SENT 后将 external_income.verified 从 JSON true 改为数字 1 必被原文比对拦截
        s5, _, h5, snap5, lim5, _ = _setup('r11_5.db', extra_notional='0')
        lim5.check_order(h5)
        s5.save_order(dict(h5, state='SENT', filled='0'))
        raw_inc = s5.db.execute("SELECT value FROM meta WHERE key='external_income'").fetchone()[0]
        raw_inc_1 = raw_inc.replace('"verified":true', '"verified":1').replace('"verified": true', '"verified": 1')
        self.assertNotEqual(raw_inc_1, raw_inc)
        s5.db.execute("UPDATE meta SET value=? WHERE key='external_income'", (raw_inc_1,))
        with self.assertRaisesRegex(ValueError, 'external_income_unverifiable'):
            lim5.recheck_reserved_release(h5['cid'], snap5)

        # R11 #6：REST 180s / WS 60s 资金费率时效在 release_edge 与 recheck_reserved_release 严格生效（180.1s 必拒）
        funding_rest_edge = [
            {'history_ok': True, 'captured_at': NOW - 179.9, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW - 179.9, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        s6, _, h6, snap6, lim6, clk6 = _setup('r11_6.db', extra_notional='0', funding_rows=funding_rest_edge)
        lim6.check_order(h6)
        s6.save_order(dict(h6, state='SENT', filled='0'))
        self.assertIsNotNone(lim6.recheck_reserved_release(h6['cid'], snap6, funding_ttl=180))
        clk6[0] = NOW + 0.2  # age = 180.1s >= 180s
        with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
            lim6.recheck_reserved_release(h6['cid'], snap6, funding_ttl=180)

        # R11 #7：funding.history_ok 写入非布尔真值字符串 "false" 在预授权与最终放行均必拒
        funding_str_false = [
            {'history_ok': 'false', 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': 'false', 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        s7, p7, h7, snap7, lim7, _ = _setup('r11_7.db', extra_notional='0', funding_rows=funding_str_false)
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_funding_unverifiable'):
            lim7.check_order(h7)
        with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
            maker_mod.release_edge(
                p7['maker_reservation'], [flat_m, Book(bids=[['101.00', '10']], asks=[['101.10', '10']], received_at=NOW, exchange_at=NOW)],
                h7, [inst_bn, inst_hl], ['0', '0'], dec(0), funding_str_false, dec(0), vals, OpeningLimits(), NOW, fx_band=fx_band,
            )

        # R11 #8：买入对冲（h==0）原限价可成交时，select_hedge_price 与 release_edge 同样执行单腿额度硬顶（14.14 > 10 USD 必拒）
        res_buy = dict(
            maker_leg=1, hedge_leg=0, quantity='0.14', maker_price='102.00',
            hedge_limit_price='101.00', hedge_emergency_limit_price='101.50',
            hedge_max_usd='20.00', hedge_max_native_notional='20.00',
            maker_fee_rate='0', hedge_fee_rate='0',
            reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['101.00', '102.00'],
        )
        pair_buy = dict(id='p-r11-8', baseline_at_open='0', config_at_open=dict(values=vals), funding=funding_ok)
        ask100 = Book(bids=[['99.90', '10']], asks=[['100.00', '10']], received_at=NOW, exchange_at=NOW)
        chosen8, note8 = maker_mod.select_hedge_price(
            res_buy, pair_buy, ask100, flat_m, '0.14', [inst_bn, inst_hl], ['0', '0'], NOW, 2,
            maker_fill_price='102.00', fx_band=fx_band, max_leg_usd='10',
        )
        self.assertIsNone(chosen8)
        self.assertEqual(note8, 'leg_notional_limit')
        ord_buy = dict(
            pair_id='p-r11-8', cid='h-r11-8', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='hedge_open',
            quantity='0.14', price='101.00', time_in_force='IOC',
        )
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            maker_mod.release_edge(
                res_buy, [ask100, flat_m], ord_buy, [inst_bn, inst_hl], ['0', '0'], dec(0),
                funding_ok, dec(0), vals, OpeningLimits(), NOW, fx_band=fx_band, max_leg_usd='10',
            )

    def test_r12_findings_1_to_6_regressions(self):
        """覆盖 Codex R12 全部 6 项极端边界 + dedicated 基线篡改复现（他单重复 state 键、撤销负债豁免与基线篡改、双腿 IOC 退出后快照 10.2s 过期、REST phase3_mode=0 严格资金费率、WS 刷新费率不误杀已成交 Maker、紧急买入对冲遵循 hedge_exec_max_usd）。"""
        from tools.fill_sim.core import Book, Market, Spec
        from tools.crossex_exec import maker as maker_mod
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.policy import Instrument, send_review
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        fx_rows = [
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
            {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
            {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
        ]
        fx_band = quote_band('USDC', fx_rows, NOW)
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        def _setup(db_name, *, config=None, funding_rows=None, liabilities=None):
            st = Store(Path(self.tmp.name) / db_name)
            self.addCleanup(st.close)
            stem = db_name.replace('.db', '')
            res = dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.20',
                hedge_max_usd='15.00', hedge_max_native_notional='15.00',
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            )
            pair = dict(
                id='p-' + stem, state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=res,
                config_at_open=dict(values=vals), funding=funding_rows or funding_ok, baseline_at_open='0',
            )
            st.pair(pair)
            m_ord = dict(
                pair_id=pair['id'], cid='m-' + stem, leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
                quantity='0.14', price='100.00', state='TERMINAL', time_in_force='POC',
                filled='0.14', vwap='100.00', average_price='100.00', fee='0', accounting_pending=False,
            )
            st.save_order(m_ord)
            h_int = dict(
                pair_id=pair['id'], cid='h-' + stem, leg=1, side='sell', instrument=inst_hl.dump(),
                position_side='short', reduce_only=False, role='hedge_open', created_at=NOW,
                quantity='0.14', price='101.00', time_in_force='IOC', reserved_hedge_authorized=True,
            )
            st.save_order(dict(h_int, state='INTENT', filled='0'))
            snap = dict(
                equity_by_venue={'crossex': '1000', 'bitget': '1000'}, margins=[4, 4],
                liabilities=list(liabilities or []),
                positions={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '0.14'},
                notionals={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '14'},
                marks={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '100.00'},
                external_fx={'USDC': fx_rows}, snapshot_version=1, captured_at=NOW,
            )
            st.set_meta('account_equity_baseline', snap['equity_by_venue'])
            st.set_meta('account_snapshot_version', 1)
            st.set_meta('external_income', dict(
                verified=True, scope='program', snapshot_version=1, captured_at=NOW,
                day=day(NOW), revision=0, equity_revision=0, funding_verified=True,
                funding_daily_verified=True, program_daily='0', program_total='0',
                program_upnl='0', program_funding='0', program_funding_total='0',
                external_fx={'USDC': fx_band}, program_journal=_jfp(st),
            ))
            clk = [NOW]
            lim = HardLimits(st, lambda: snap, config=config, clock=lambda: clk[0])
            return st, pair, h_int, snap, lim, clk

        # R12 #1：另一笔订单注入重复键 {"state":"SHADOW",...,"state":"SENT"} 在敞口与最终复核均必拒
        s1, _, h1, snap1, lim1, _ = _setup('r12_1.db')
        lim1.check_order(h1)
        s1.save_order(dict(h1, state='SENT', filled='0'))
        other_ord = dict(
            pair_id='p-other', cid='dup-other', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='taker_open', created_at=NOW,
            quantity='0.1', price='100', state='SENT', filled='0',
        )
        s1.save_order(other_ord)
        raw_other = s1.db.execute('SELECT value FROM orders WHERE cid=?', ('dup-other',)).fetchone()[0]
        s1.db.execute('UPDATE orders SET value=? WHERE cid=?', ('{"state":"SHADOW",' + raw_other[1:], 'dup-other'))
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            lim1.recheck_reserved_release(h1['cid'], snap1)

        # R12 #2 & Bonus：SENT 后撤销负债豁免（account_liability）或篡改专用账户基线（account_equity_halt）均必拒
        s2, _, h2, snap2, lim2, _ = _setup('r12_2.db')
        s2.set_meta('external_liability_allowances', {
            'revision': 1,
            'items': [{'route': 'crossex', 'exchange_type': 'BINANCE', 'coin': 'USDT', 'cap': '10'}],
        })
        lim2.check_order(h2)
        s2.save_order(dict(h2, state='SENT', filled='0'))
        s2.set_meta('external_liability_allowances', {'revision': 2, 'items': []})
        with self.assertRaisesRegex(ValueError, 'account_liability'):
            lim2.recheck_reserved_release(h2['cid'], snap2)

        s2d, _, h2d, snap2d, lim2d, _ = _setup('r12_2d.db', config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        lim2d.check_order(h2d)
        s2d.save_order(dict(h2d, state='SENT', filled='0'))
        s2d.set_meta('account_equity_baseline', {'crossex': '1200', 'bitget': '1000'})
        with self.assertRaisesRegex(ValueError, 'account_equity_halt'):
            lim2d.recheck_reserved_release(h2d['cid'], snap2d)

        # R12 #3：双腿 IOC 逐腿 check_order 各自登记证书，后续盘口/定价耗时让快照跨过 10s 时双腿均被 recheck_open_ttl 拦截
        s3, p3, _, snap3, lim3, _ = _setup('r12_3.db')
        snap3['captured_at'] = NOW - 9.9
        leg0 = dict(pair_id=p3['id'], cid='ioc-leg0', leg=0, side='buy', instrument=inst_bn.dump(),
                    position_side='long', reduce_only=False, role='taker_open', quantity='0.1', price='100')
        leg1 = dict(pair_id=p3['id'], cid='ioc-leg1', leg=1, side='sell', instrument=inst_hl.dump(),
                    position_side='short', reduce_only=False, role='taker_open', quantity='0.1', price='101')
        lim3.check_order(leg0)
        lim3.check_order(leg1)
        self.assertIsNone(lim3.recheck_open_ttl('ioc-leg0', NOW))
        self.assertIsNone(lim3.recheck_open_ttl('ioc-leg1', NOW))
        with self.assertRaisesRegex(ValueError, 'account_snapshot_stale'):
            lim3.recheck_open_ttl('ioc-leg0', NOW + 0.3)
        with self.assertRaisesRegex(ValueError, 'account_snapshot_stale'):
            lim3.recheck_open_ttl('ioc-leg1', NOW + 0.3)

        # R12 #4：send_review 严格检查 history_ok is True 与 funding_ttl=180（字符串 "false" 或 200s 均报 send_funding_stale）
        bk_a = Book(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk_b = Book(bids=[['102.0', '10']], asks=[['102.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        p_sr = dict(
            id='p-r12-4', instruments=[inst_bn.dump(), inst_hl.dump()], last_books=[bk_a, bk_b],
            baseline_at_open='0', config_at_open=dict(values=vals),
            funding=[
                {'history_ok': 'false', 'captured_at': NOW - 200, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
                {'history_ok': 'false', 'captured_at': NOW - 200, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            ],
        )
        with self.assertRaisesRegex(ValueError, 'send_funding_stale'):
            send_review(p_sr, [leg0, leg1], ['0', '0'], NOW, fx_band=fx_band, funding_ttl=180)
        p_sr['funding'] = [
            {'history_ok': True, 'captured_at': NOW - 200, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW - 200, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        with self.assertRaisesRegex(ValueError, 'send_funding_stale'):
            send_review(p_sr, [leg0, leg1], ['0', '0'], NOW, fx_band=fx_band, funding_ttl=180)

        # R12 #5：DB 父单旧费率满 60s，但 WS 释放阶段已在内存刷新 pair_funding，recheck_reserved_release 应放行而非误转减仓
        old_funding = [
            {'history_ok': True, 'captured_at': NOW - 59.8, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW - 59.8, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        s5, _, h5, snap5, lim5, clk5 = _setup('r12_5.db', funding_rows=old_funding)
        lim5.check_order(h5)
        s5.save_order(dict(h5, state='SENT', filled='0'))
        clk5[0] = NOW + 0.5  # DB 旧费率满 60.3s >= 60s
        fresh_funding = [
            {'history_ok': True, 'captured_at': NOW + 0.5, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW + 0.5, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        self.assertIsNotNone(lim5.recheck_reserved_release(
            h5['cid'], snap5, funding_ttl=60, pair_funding=fresh_funding,
        ))

        # R12 #6：紧急买入对冲（h==0）同样受 hedge_exec_max_usd=14.14 约束（不返回 0.14*101.29=14.1806 USD）
        res_em_buy = dict(
            maker_leg=1, hedge_leg=0, quantity='0.14', maker_price='102.00',
            hedge_limit_price='101.00', hedge_emergency_limit_price='101.50',
            hedge_max_usd='20.00', hedge_exec_max_usd='14.14', hedge_max_native_notional='20.00',
            maker_fee_rate='0', hedge_fee_rate='0',
            reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['101.00', '102.00'],
        )
        pair_em_buy = dict(id='p-r12-6', baseline_at_open='0', config_at_open=dict(values=vals), funding=funding_ok)
        ask1012 = Book(bids=[['101.10', '10']], asks=[['101.20', '10']], received_at=NOW, exchange_at=NOW)
        bad_m_sell = Book(bids=[['105.00', '10']], asks=[['105.10', '10']], received_at=NOW, exchange_at=NOW)
        chosen6, note6 = maker_mod.select_hedge_price(
            res_em_buy, pair_em_buy, ask1012, bad_m_sell, '0.14', [inst_bn, inst_hl], ['0', '0'], NOW, 2,
            maker_fill_price='102.00', fx_band=fx_band,
        )
        self.assertIsNone(chosen6)

    def test_r13_findings_1_to_9_regressions(self):
        """覆盖 Codex R13 全部 9 项复现（双 Taker 卖腿可成交超 150 USD、活跃父单重复 state 键、program_crash_claims 归属变更、SENT 行成交明细冲突、内存停机锁未落库阻断、旧父单空 funding 阻断、快照版本 true==1、跨币种平仓折汇净损益及 513 SHADOW 不冲刷 512 LRU）。"""
        from types import SimpleNamespace
        from unittest.mock import patch
        from tools.fill_sim.core import Book, Market, Spec
        from tools.crossex_exec.engine import Engine
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.limits import _journal_exposure
        from tools.crossex_exec.policy import Instrument, send_review
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp, require_program_proof
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        fx_rows = [
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDC-USDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
            {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
            {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot', 'symbol': 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW},
        ]
        fx_band = quote_band('USDC', fx_rows, NOW)
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        def _setup(db_name):
            st = Store(Path(self.tmp.name) / db_name)
            self.addCleanup(st.close)
            stem = db_name.replace('.db', '')
            res = dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.20',
                hedge_max_usd='15.00', hedge_max_native_notional='15.00',
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            )
            pair = dict(
                id='p-' + stem, state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=res,
                config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
            )
            st.pair(pair)
            m_ord = dict(
                pair_id=pair['id'], cid='m-' + stem, leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 1,
                quantity='0.14', price='100.00', state='TERMINAL', time_in_force='POC',
                filled='0.14', vwap='100.00', average_price='100.00', fee='0', accounting_pending=False,
            )
            st.save_order(m_ord)
            h_int = dict(
                pair_id=pair['id'], cid='h-' + stem, leg=1, side='sell', instrument=inst_hl.dump(),
                position_side='short', reduce_only=False, role='hedge_open', created_at=NOW,
                quantity='0.14', price='101.00', time_in_force='IOC', reserved_hedge_authorized=True,
            )
            st.save_order(dict(h_int, state='INTENT', filled='0'))
            snap = dict(
                equity_by_venue={'crossex': '1000', 'bitget': '1000'}, margins=[4, 4], liabilities=[],
                positions={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '0.14'},
                notionals={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '14'},
                marks={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '100.00'},
                external_fx={'USDC': fx_rows}, snapshot_version=1, captured_at=NOW,
            )
            st.set_meta('account_equity_baseline', snap['equity_by_venue'])
            st.set_meta('account_snapshot_version', 1)
            st.set_meta('external_income', dict(
                verified=True, scope='program', snapshot_version=1, captured_at=NOW,
                day=day(NOW), revision=0, equity_revision=0, funding_verified=True,
                funding_daily_verified=True, program_daily='0', program_total='0',
                program_upnl='0', program_funding='0', program_funding_total='0',
                external_fx={'USDC': fx_band}, program_journal=_jfp(st),
            ))
            lim = HardLimits(st, lambda: snap, clock=lambda: NOW)
            return st, pair, h_int, snap, lim

        # R13 #1：双 Taker 卖腿限价 99.4、买一 100、数量 1.5、汇率 1.002（可执行 150.30 USD > 150）在 check_order 与 send_review 均必拒
        s1, _, _, snap1, lim1 = _setup('r13_1.db')
        bk0 = Book(bids=[['98.0', '10']], asks=[['98.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk1 = Book(bids=[['100.0', '10']], asks=[['100.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        pair_t = dict(
            id='p-taker-r13', state='OPENING', entry_mode='taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], last_books=[bk0, bk1],
            config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
        )
        s1.pair(pair_t)
        t_buy = dict(pair_id='p-taker-r13', cid='tb-r13', leg=0, side='buy', instrument=inst_bn.dump(),
                     position_side='long', reduce_only=False, role='taker_open', quantity='1.5', price='98.5')
        t_sell = dict(pair_id='p-taker-r13', cid='ts-r13', leg=1, side='sell', instrument=inst_hl.dump(),
                      position_side='short', reduce_only=False, role='taker_open', quantity='1.5', price='99.4')
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            lim1.check_order(t_sell)
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            send_review(pair_t, [t_buy, t_sell], ['0', '0'], NOW, fx_band=fx_band, funding_ttl=180)

        # R13 #2：pairs 表藏匿重复 state 键（含 SHADOW+OPENING 与 \u0073tate 转义）必被拦截
        s2, p2, h2, snap2, lim2 = _setup('r13_2.db')
        lim2.check_order(h2)
        s2.save_order(dict(h2, state='SENT', filled='0'))
        s2.pair(dict(p2, id='p-dup-r13', state='OPENING'))
        raw_p2 = s2.db.execute('SELECT value FROM pairs WHERE id=?', ('p-dup-r13',)).fetchone()[0]
        s2.db.execute('UPDATE pairs SET value=? WHERE id=?', ('{"state":"SHADOW",' + raw_p2[1:], 'p-dup-r13'))
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            lim2.recheck_reserved_release(h2['cid'], snap2)
        s2.db.execute('UPDATE pairs SET value=? WHERE id=?', ('{"state":"SHADOW","\\u0073tate":"OPENING",' + raw_p2[1:], 'p-dup-r13'))
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            lim2.recheck_reserved_release(h2['cid'], snap2)

        # R13 #3：SENT 后写入 program_crash_claims 必触发 account_liability
        s3, _, h3, snap3, lim3 = _setup('r13_3.db')
        lim3.check_order(h3)
        s3.save_order(dict(h3, state='SENT', filled='0'))
        s3.set_meta('program_crash_claims', {'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': {'at': NOW}})
        with self.assertRaisesRegex(ValueError, 'account_liability'):
            lim3.recheck_reserved_release(h3['cid'], snap3)

        # R13 #4：SENT 行 filled="0" 但带正成交明细 fills_detail 必触发 reserved_hedge_cid_conflict
        s4, _, h4, snap4, lim4 = _setup('r13_4.db')
        lim4.check_order(h4)
        s4.save_order(dict(h4, state='SENT', filled='0', fills_detail=[{'qty': '0.14', 'price': '101', 'ts_ms': int(NOW * 1000)}]))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim4.recheck_reserved_release(h4['cid'], snap4)

        # R13 #5：停机锁写库失败（bool(lim.stops)==True 而库中 stop_locks 为空）直接调用 check_order 必拒
        s5, p5, _, snap5, lim5 = _setup('r13_5.db')
        with patch.object(s5, 'set_meta', side_effect=OSError('disk_full')):
            lim5.stops.add('unknown_order')
        self.assertTrue(bool(lim5.stops))
        self.assertEqual(s5.meta('stop_locks', {}), {})
        open5 = dict(pair_id=p5['id'], cid='open-r13-5', leg=0, side='buy', instrument=inst_bn.dump(),
                     position_side='long', reduce_only=False, role='taker_open', quantity='0.1', price='100')
        with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
            lim5.check_order(open5)

        # R13 #6：phase3_mode=0 旧父单缺 config_at_open 且 funding=[]，check_release 必报 send_funding_stale
        s6, _, _, snap6, lim6 = _setup('r13_6.db')
        eng6 = Engine.__new__(Engine)
        eng6.store = s6
        eng6.executor = SimpleNamespace(lock=s6.lock)
        eng6.limits = lim6
        eng6.clock = lambda: NOW
        eng6.phase3_mode = 0
        eng6.opening_limits = __import__('tools.crossex_exec.admission', fromlist=['OpeningLimits']).OpeningLimits()
        eng6.check_send_config = lambda p, i: None
        eng6._check_instrument_cooldowns = lambda i: None
        eng6.check_send_size = lambda *a, **k: None
        eng6.can_open = lambda **k: True
        eng6._risk_journal = lambda *a, **k: __import__('contextlib').nullcontext()
        eng6.check_order = lambda o: lim6.check_order(o)
        eng6._check_watch_epoch = lambda p: None
        p6 = dict(id='p-empty-f6', state='OPENING', instruments=[inst_bn.dump(), inst_hl.dump()],
                  last_books=[bk0, bk1], funding=[])
        s6.pair(p6)
        i6a = dict(pair_id='p-empty-f6', cid='i6a', leg=0, side='buy', instrument=inst_bn.dump(),
                   position_side='long', reduce_only=False, role='taker_open', quantity='0.1', price='98.5')
        i6b = dict(pair_id='p-empty-f6', cid='i6b', leg=1, side='sell', instrument=inst_hl.dump(),
                   position_side='short', reduce_only=False, role='taker_open', quantity='0.1', price='99.4')
        with self.assertRaisesRegex(ValueError, 'send_funding_stale'):
            eng6.check_release([i6a, i6b])

        # R13 #7：account_snapshot_version 改为 JSON true 时 require_program_proof 必拒（防 1 == True）
        s7, _, _, snap7, _ = _setup('r13_7.db')
        s7.db.execute("UPDATE meta SET value='true' WHERE key='account_snapshot_version'")
        with self.assertRaisesRegex(ValueError, 'external_income_unverifiable'):
            require_program_proof(s7, snap7, NOW)

        # R13 #8：跨币种平仓（+10 USDT、-9.99 USDC、FX 1.002）refresh_pair 计得净亏 -0.00998 USD 而非 +0.01
        s8, _, _, snap8, lim8 = _setup('r13_8.db')
        eng8 = Engine.__new__(Engine)
        eng8.store = s8
        eng8.limits = lim8
        eng8.clock = lambda: NOW
        eng8.account_cache = SimpleNamespace(read=lambda: snap8)
        eng8.alert = lambda *a, **k: None
        p8 = dict(id='p-cross-pnl', state='CLOSING', instruments=[inst_bn.dump(), inst_hl.dump()],
                  funding=funding_ok, remote_remaining=['0', '0'], remote_pending=False)
        s8.pair(p8)
        o8_list = [
            dict(pair_id='p-cross-pnl', cid='o8-0o', leg=0, side='buy', instrument=inst_bn.dump(),
                 position_side='long', reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
            dict(pair_id='p-cross-pnl', cid='o8-0c', leg=0, side='sell', instrument=inst_bn.dump(),
                 position_side='long', reduce_only=True, state='TERMINAL', filled='1', vwap='110', fee='0', accounting_pending=False),
            dict(pair_id='p-cross-pnl', cid='o8-1o', leg=1, side='sell', instrument=inst_hl.dump(),
                 position_side='short', reduce_only=False, state='TERMINAL', filled='1', vwap='100', fee='0', accounting_pending=False),
            dict(pair_id='p-cross-pnl', cid='o8-1c', leg=1, side='buy', instrument=inst_hl.dump(),
                 position_side='short', reduce_only=True, state='TERMINAL', filled='1', vwap='109.99', fee='0', accounting_pending=False),
        ]
        eng8.executor = SimpleNamespace(orders=lambda **kw: o8_list)
        eng8.refresh_pair(p8)
        self.assertEqual(dec(p8['net_usd']), dec('-0.00998'))

        # R13 #9：513 条不同 SHADOW 订单不得冲刷 512 项 _journal_exposure LRU（连续两次扫描 0 次因 SHADOW 产生 miss）
        s9, p9, h9, snap9, lim9 = _setup('r13_9.db')
        for idx in range(513):
            s9.save_order(dict(
                pair_id=f'p-sh-{idx}', cid=f'sh-{idx}', leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='taker_open', created_at=NOW - 100 - idx,
                quantity='0.1', price=str(100 + idx), state='SHADOW', filled='0',
            ))
        _journal_exposure.cache_clear()
        lim9._snapshot_raw_ledger(h9['cid'], p9['id'], p9)
        misses_after_first = _journal_exposure.cache_info().misses
        lim9._snapshot_raw_ledger(h9['cid'], p9['id'], p9)
        misses_after_second = _journal_exposure.cache_info().misses
        self.assertLessEqual(misses_after_first, 5)
        self.assertEqual(misses_after_second, misses_after_first)

    def test_r14_findings_1_to_11_regressions(self):
        """回归验证 Codex R14 全部 11 项对抗发现彻底闭环（纯 stdlib，无 pytest 依赖）。"""
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import patch
        from tools.fill_sim.core import Book, Market, Spec, day, dec
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.api_data import JournalView, _maker_fill_status
        from tools.crossex_exec.engine import Engine
        from tools.crossex_exec.external import digest
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.limits import HardLimits
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import (
            USDC_LIABILITY_ZERO_KEY, journal_fingerprint as _jfp, require_program_proof,
        )
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        from tools.crossex_exec.stops import StopLocks

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        inst_hl_1000 = Instrument(Market('hyperliquid', 'future', '1000PEPE'), Spec('1000PEPE', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_1000PEPE_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid', quantity_multiplier='1000')
        fx_hi_rows = [
            {'venue': v, 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDC-USDT' if v == 'okx' else 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW}
            for v in ('okx', 'bitget', 'bybit')
        ]
        fx_lo_rows = [
            {'venue': v, 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDC-USDT' if v == 'okx' else 'USDCUSDT', 'bid': '0.997', 'ask': '0.997', 'at': NOW, 'received_at': NOW}
            for v in ('okx', 'bitget', 'bybit')
        ]
        fx_hi = quote_band('USDC', fx_hi_rows, NOW)
        fx_lo = quote_band('USDC', fx_lo_rows, NOW)
        # fx_lo['upper'] == 0.997 * 1.002 == 0.998994
        self.assertEqual(dec(fx_lo['upper']), dec('0.998994'))
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        def _setup(name, fx_rows=fx_hi_rows):
            st = Store(Path(self.tmp.name) / name)
            self.addCleanup(st.close)
            stem = name.replace('.db', '')
            res = dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.20',
                hedge_max_usd='15.00', hedge_max_native_notional='15.00',
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            )
            pair = dict(
                id='p-' + stem, state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=res,
                config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
                maker_cid='mk-' + stem,
            )
            st.pair(pair)
            st.save_order(dict(
                pair_id=pair['id'], cid='mk-' + stem, leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='maker_open', time_in_force='POC',
                created_at=NOW - 1, quantity='0.14', price='100.00', state='TERMINAL',
                filled='0.14', vwap='100.00', fee='0', fill_ms=int((NOW - 1) * 1000),
                accounting_pending=False,
            ))
            h_int = dict(
                pair_id=pair['id'], cid='hg-' + stem, leg=1, side='sell', instrument=inst_hl.dump(),
                position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
                created_at=NOW, quantity='0.14', price='101.00', reserved_hedge_authorized=True,
            )
            st.save_order(dict(h_int, state='INTENT', filled='0'))
            st.set_meta('state', 'RUNNING')
            st.set_meta('account_snapshot_version', 1)
            st.set_meta('account_equity_baseline', {'crossex': '1000', 'bitget': '1000'})
            st.set_meta('external_attribution_revision', 0)
            st.set_meta('equity_baseline_revision', 0)
            st.set_meta('stop_locks', {})
            fx_b = fx_lo if fx_rows is fx_lo_rows else fx_hi
            snap = dict(
                snapshot_version=1, captured_at=NOW, margins=[10, 10], liabilities=[],
                equity_by_venue={'crossex': '1000', 'bitget': '1000'},
                positions={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '0.14'},
                notionals={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '14.00'},
                marks={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '100.00'},
                external_fx={'USDC': fx_rows},
            )
            st.set_meta('external_income', dict(
                verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                snapshot_version=1, revision=0, equity_revision=0, funding_ownership_revision=0,
                day=day(NOW), captured_at=NOW, program_daily='0', program_total='0', program_upnl='0',
                program_funding='0', program_funding_total='0',
                external_fx={'USDC': fx_b}, program_journal=_jfp(st),
            ))
            lim = HardLimits(st, lambda: snap, clock=lambda: NOW)
            return st, pair, h_int, snap, lim

        # R14 #1：_send_room 按原币加回会虚增可用额度，使 600 USD 总敞口超限（401.65 + 98.5 + 100*0.998994 = 600.0494）
        s1, p1_old, h1_old, snap1, lim1 = _setup('r14_1.db', fx_rows=fx_lo_rows)
        s1.db.execute("DELETE FROM orders WHERE cid IN (?,?)", ('mk-r14_1', h1_old['cid']))
        s1.db.execute("DELETE FROM pairs WHERE id=?", (p1_old['id'],))
        s1.save_order(dict(
            pair_id='p-exist-r14', cid='exist-r14', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='taker_open', created_at=NOW - 10,
            quantity='4.0165', price='100', state='SENT', filled='0',
        ))
        snap1['positions'] = {}
        snap1['notionals'] = {}
        bk1_0 = Book(bids=[['98.4', '10']], asks=[['98.5', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk1_1 = Book(bids=[['100.0', '10']], asks=[['100.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        pair_t1 = dict(
            id='p-taker-r14', state='OPENING', entry_mode='taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], last_books=[bk1_0, bk1_1],
            config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
            open_interests=[
                dict(market_key=inst_bn.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
                dict(market_key=inst_hl.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
            ],
            sizing=dict(depth_band_bps='3'),
        )
        s1.pair(pair_t1)
        t1_buy = dict(pair_id='p-taker-r14', cid='t1-buy', leg=0, side='buy', instrument=inst_bn.dump(),
                      position_side='long', reduce_only=False, role='taker_open', quantity='1', price='98.5',
                      state='SENT', filled='0')
        t1_sell = dict(pair_id='p-taker-r14', cid='t1-sell', leg=1, side='sell', instrument=inst_hl.dump(),
                       position_side='short', reduce_only=False, role='taker_open', quantity='1', price='99.9',
                       state='SENT', filled='0')
        s1.save_orders([t1_buy, t1_sell])
        eng1 = Engine.__new__(Engine)
        eng1.store = s1
        eng1.limits = lim1
        eng1.clock = lambda: NOW
        eng1.account_cache = SimpleNamespace(read=lambda: snap1)
        eng1._trading_fx_band = lambda insts, now: fx_lo
        eng1._expected_oi_market_id = lambda inst: None
        room1 = eng1._send_room(pair_t1['config_at_open'], [t1_buy, t1_sell])
        self.assertEqual(room1, dec('198.35'))
        with self.assertRaisesRegex(ValueError, 'send_size_changed|total_notional_limit'):
            eng1.check_send_size(pair_t1, [t1_buy, t1_sell], [inst_bn, inst_hl], stage='release', now=NOW, available=room1)
        # 当 FX 上界 > 1（1.002）且剩余空间 198.55 >= 原币和 198.5 时，size_plan 放行 qty=1，但折汇总敞口 198.70 > 198.55 仍被 total_notional_limit 拦住
        eng1._trading_fx_band = lambda insts, now: fx_hi
        with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
            eng1.check_send_size(pair_t1, [t1_buy, t1_sell], [inst_bn, inst_hl], stage='release', now=NOW, available=dec('198.55'))

        # R14 #2：quantity_multiplier=1000，原生数量 1.5、原生限价 99.4、盘口买一 0.100、FX 1.002 -> 150.30 USD > 150 必拒
        s2, _, _, snap2, lim2 = _setup('r14_2.db', fx_rows=fx_hi_rows)
        inst_bn_1000 = Instrument(Market('binance', 'future', '1000PEPEUSDT'), Spec('1000PEPE', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_1000PEPEUSDT_USDT', '0.01', quantity_multiplier='1000')
        bk2_0 = Book(bids=[['0.098', '10000']], asks=[['0.099', '10000']], received_at=NOW, exchange_at=NOW).to_dict()
        bk2_1 = Book(bids=[['0.100', '10000']], asks=[['0.101', '10000']], received_at=NOW, exchange_at=NOW).to_dict()
        pair_m2 = dict(
            id='p-mult-r14', state='OPENING', entry_mode='taker',
            instruments=[inst_bn_1000.dump(), inst_hl_1000.dump()],
            last_books=[bk2_0, bk2_1], config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
        )
        s2.pair(pair_m2)
        t2_sell = dict(
            pair_id='p-mult-r14', cid='t2-sell', leg=1, side='sell', instrument=inst_hl_1000.dump(),
            position_side='short', reduce_only=False, role='taker_open', quantity='1.5', price='99.4',
        )
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            lim2.check_order(t2_sell)

        # R14 #3：卖腿盘口深度不足（买档仅 1.4 x 110 < 数量 1.5），局部可成交已达 154.308 USD > 150，严禁回退限价放行
        s3, _, _, snap3, lim3 = _setup('r14_3.db', fx_rows=fx_hi_rows)
        bk3_1 = Book(bids=[['110.0', '1.4']], asks=[['111.0', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        pair_m3 = dict(
            id='p-thin-r14', state='OPENING', entry_mode='taker',
            instruments=[inst_bn.dump(), inst_hl.dump()], last_books=[bk1_0, bk3_1],
            config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
        )
        s3.pair(pair_m3)
        t3_sell = dict(
            pair_id='p-thin-r14', cid='t3-sell', leg=1, side='sell', instrument=inst_hl.dump(),
            position_side='short', reduce_only=False, role='taker_open', quantity='1.5', price='99.4',
        )
        with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
            lim3.check_order(t3_sell)

        # R14 #4：活跃父单追加第二个 "maker_reservation":null 重复键，_exposure / check_order 必报 duplicate_json_key
        s4, p4, _, snap4, lim4 = _setup('r14_4.db')
        raw_p4 = s4.db.execute('SELECT value FROM pairs WHERE id=?', (p4['id'],)).fetchone()[0]
        s4.db.execute('UPDATE pairs SET value=? WHERE id=?', (raw_p4[:-1] + ',"maker_reservation":null}', p4['id']))
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            lim4.exposure(snap4)

        # R14 #5：SENT 后变更真实负债零点锚点 usdc_liability_zero_at，recheck_reserved_release 必报 account_liability
        s5, _, h5, snap5, lim5 = _setup('r14_5.db')
        lim5.check_order(h5)
        s5.save_order(dict(h5, state='SENT', filled='0'))
        s5.set_meta(USDC_LIABILITY_ZERO_KEY, {'HYPERLIQUID|USDC': NOW - 5})
        with self.assertRaisesRegex(ValueError, 'account_liability'):
            lim5.recheck_reserved_release(h5['cid'], snap5)

        # R14 #6：Engine 构造方式（alert=eng.alert，有无显式 stops）及独立 HardLimits 预留对冲分支，内存锁生效必拦截
        s6, p6, h6, snap6, _ = _setup('r14_6.db')
        stops6 = StopLocks(s6)
        class _AlertHost:
            def __init__(self, stops):
                self.stops = stops
            def alert(self, *a, **k):
                return None
        host6 = _AlertHost(stops6)
        lim6_via_alert = HardLimits(s6, lambda: snap6, alert=host6.alert, clock=lambda: NOW)
        lim6_via_stops = HardLimits(s6, lambda: snap6, alert=host6.alert, clock=lambda: NOW, stops=stops6)
        with patch.object(s6, 'set_meta', side_effect=OSError('disk_full')):
            stops6.add('unknown_order')
        self.assertTrue(bool(stops6))
        self.assertEqual(s6.meta('stop_locks', {}), {})
        open6 = dict(pair_id=p6['id'], cid='open-r14-6', leg=0, side='buy', instrument=inst_bn.dump(),
                     position_side='long', reduce_only=False, role='taker_open', quantity='0.1', price='100')
        with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
            lim6_via_alert.check_order(open6)
        with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
            lim6_via_stops.check_order(open6)
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_stopped'):
            lim6_via_alert.check_order(h6)
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_stopped'):
            lim6_via_stops.check_order(h6)
        s6b, _, h6b, _, lim6b = _setup('r14_6b.db')
        with patch.object(s6b, 'set_meta', side_effect=OSError('disk_full')):
            lim6b.stops.add('manual_review')
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_stopped'):
            lim6b.check_order(h6b)

        # R14 #7：SENT 本单复核拒绝对立成交证据（prior_fill_observations / fill_observed_at）及 bool/int 身份混淆（leg=true, reduce_only=0）
        s7, _, h7, snap7, lim7 = _setup('r14_7.db')
        lim7.check_order(h7)
        s7.save_order(dict(h7, state='SENT', filled='0', prior_fill_observations=[[NOW - 1, '0.05']], fill_observed_at=NOW))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim7.recheck_reserved_release(h7['cid'], snap7)
        s7.save_order(dict(h7, state='SENT', filled='0'))
        raw_h7 = s7.db.execute('SELECT value FROM orders WHERE cid=?', (h7['cid'],)).fetchone()[0]
        tampered_h7 = raw_h7.replace('"leg":1', '"leg":true').replace('"reduce_only":false', '"reduce_only":0')
        self.assertNotEqual(tampered_h7, raw_h7)
        s7.db.execute('UPDATE orders SET value=? WHERE cid=?', (tampered_h7, h7['cid']))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim7.recheck_reserved_release(h7['cid'], snap7)

        # R14 #8：锚点 revision=1 且库内 external_attribution_revision=true，预留对冲不得走 anchor 绕过
        s8, p8, h8, snap8, lim8 = _setup('r14_8.db')
        anchor8 = dict(s8.meta('external_income'), captured_at=NOW - 2, revision=1, program_journal=digest([]))
        p8['certified_proof_anchor'] = anchor8
        s8.pair(p8)
        s8.set_meta('external_income', anchor8)
        s8.set_meta('external_attribution_revision', True)
        with self.assertRaisesRegex(ValueError, 'external_income_unverifiable'):
            require_program_proof(s8, snap8, NOW)
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_anchor_invalid'):
            lim8.check_order(h8)

        # R14 #9：program_funding_ownership 改为 JSON false / [] / null 不得被折成 revision 0 放行
        s9, _, _, snap9, _ = _setup('r14_9.db')
        for bad_raw in ('false', '[]', 'null'):
            s9.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('program_funding_ownership', ?)", (bad_raw,))
            with self.assertRaisesRegex(ValueError, 'external_income_unverifiable'):
                require_program_proof(s9, snap9, NOW)

        # R14 #10：phase3_mode=0 且旧父单缺 config_at_open，funding 仅含 history_ok/captured_at/next 而缺 rate/interval 必拒
        s10, _, _, _, lim10 = _setup('r14_10.db')
        eng10 = Engine.__new__(Engine)
        eng10.store = s10
        eng10.executor = SimpleNamespace(lock=s10.lock)
        eng10.limits = lim10
        eng10.clock = lambda: NOW
        eng10.phase3_mode = 0
        eng10.opening_limits = OpeningLimits()
        eng10.check_send_config = lambda p, i: None
        eng10._check_instrument_cooldowns = lambda i: None
        eng10.check_send_size = lambda *a, **k: None
        eng10.can_open = lambda **k: True
        eng10._risk_journal = lambda *a, **k: __import__('contextlib').nullcontext()
        eng10.check_order = lambda o: lim10.check_order(o)
        eng10._check_watch_epoch = lambda p: None
        p10 = dict(
            id='p-norate-r14', state='OPENING', instruments=[inst_bn.dump(), inst_hl.dump()],
            last_books=[bk1_0, bk1_1],
            funding=[
                dict(history_ok=True, captured_at=NOW, next=NOW + 7200),
                dict(history_ok=True, captured_at=NOW, next=NOW + 7200),
            ],
        )
        s10.pair(p10)
        i10a = dict(pair_id='p-norate-r14', cid='i10a', leg=0, side='buy', instrument=inst_bn.dump(),
                    position_side='long', reduce_only=False, role='taker_open', quantity='0.1', price='98.5')
        i10b = dict(pair_id='p-norate-r14', cid='i10b', leg=1, side='sell', instrument=inst_hl.dump(),
                    position_side='short', reduce_only=False, role='taker_open', quantity='0.1', price='99.4')
        with self.assertRaisesRegex(ValueError, 'send_funding_stale'):
            eng10.check_release([i10a, i10b])

        # R14 #11：api_data 零成交 Maker 撤单分类不得忽略 trade_ids / vwap / fill_ms / fill_observed_at 成交证据
        p11 = dict(
            id='p-api-r14', state='CLOSED', entry_mode='maker_taker', maker_phase='DONE',
            maker_cid='mk-11', accounting_pending=False, closed_at=NOW, created_at=NOW - 5,
            instruments=[inst_bn.dump(), inst_hl.dump()], exit_reason='maker_cancelled',
        )
        o11_conflict = dict(
            pair_id='p-api-r14', cid='mk-11', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='maker_open', state='TERMINAL',
            filled='0', accounting_pending=False, trade_ids=['t-1'], vwap='100', fill_ms=int(NOW * 1000),
        )
        self.assertEqual(_maker_fill_status(p11, [o11_conflict]), 'unknown')
        db11 = Path(self.tmp.name) / 'r14_11.db'
        s11 = Store(db11)
        self.addCleanup(s11.close)
        s11.pair(p11)
        s11.save_order(o11_conflict)
        jv11 = JournalView(db11, {}, clock=lambda: NOW)
        summ11 = jv11.get('summary', {})
        self.assertEqual(summ11['total']['trades'], 1)
        stats11 = jv11.get('stats', {})
        self.assertEqual(stats11['n'], 1)

    def test_r15_findings_1_to_9_regressions(self):
        """回归验证 Codex R15 全部 9 项对抗发现彻底闭环（纯 stdlib，无 pytest 依赖）。"""
        from decimal import localcontext
        from types import SimpleNamespace
        from tools.fill_sim.core import Book, Market, Spec, day, dec
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.api_data import JournalView, _maker_fill_status
        from tools.crossex_exec.engine import Engine
        from tools.crossex_exec.execution import Executor
        from tools.crossex_exec.external import digest
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.limits import HardLimits
        from tools.crossex_exec.policy import Instrument, send_review
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_okx = Instrument(Market('okx', 'future', 'ETH-USDT-SWAP'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'OKX_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        fx_rows = [
            {'venue': v, 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDC-USDT' if v == 'okx' else 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW}
            for v in ('okx', 'bitget', 'bybit')
        ]
        fx_band = quote_band('USDC', fx_rows, NOW)
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        def _setup(name):
            st = Store(Path(self.tmp.name) / name)
            self.addCleanup(st.close)
            stem = name.replace('.db', '')
            res = dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.20',
                hedge_max_usd='15.00', hedge_max_native_notional='15.00',
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            )
            pair = dict(
                id='p-' + stem, state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=res,
                config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
                maker_cid='mk-' + stem,
            )
            st.pair(pair)
            st.save_order(dict(
                pair_id=pair['id'], cid='mk-' + stem, leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='maker_open', time_in_force='POC',
                created_at=NOW - 1, quantity='0.14', price='100.00', state='TERMINAL',
                filled='0.14', vwap='100.00', fee='0', fill_ms=int((NOW - 1) * 1000),
                accounting_pending=False,
            ))
            h_int = dict(
                pair_id=pair['id'], cid='hg-' + stem, leg=1, side='sell', instrument=inst_hl.dump(),
                position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
                created_at=NOW, quantity='0.14', price='101.00', reserved_hedge_authorized=True,
            )
            st.save_order(dict(h_int, state='INTENT', filled='0'))
            st.set_meta('state', 'RUNNING')
            st.set_meta('account_snapshot_version', 1)
            st.set_meta('account_equity_baseline', {'crossex': '1000', 'bitget': '1000'})
            st.set_meta('external_attribution_revision', 0)
            st.set_meta('equity_baseline_revision', 0)
            st.set_meta('stop_locks', {})
            snap = dict(
                snapshot_version=1, captured_at=NOW, margins=[10, 10], liabilities=[],
                equity_by_venue={'crossex': '1000', 'bitget': '1000'},
                positions={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '0.14'},
                notionals={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '14.00'},
                marks={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '100.00'},
                external_fx={'USDC': fx_rows},
            )
            st.set_meta('external_income', dict(
                verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                snapshot_version=1, revision=0, equity_revision=0, funding_ownership_revision=0,
                day=day(NOW), captured_at=NOW, program_daily='0', program_total='0', program_upnl='0',
                program_funding='0', program_funding_total='0',
                external_fx={'USDC': fx_band}, program_journal=_jfp(st),
            ))
            lim = HardLimits(st, lambda: snap, clock=lambda: NOW)
            return st, pair, h_int, snap, lim

        # R15 #1：无 config_at_open 的旧父单在 WS 刷新后卖盘从 99 涨至 101（402+98+101=601 > 600）必拒
        s1, p1_old, h1_old, snap1, lim1 = _setup('r15_1.db')
        s1.db.execute("DELETE FROM orders WHERE cid IN (?,?)", ('mk-r15_1', h1_old['cid']))
        s1.db.execute("DELETE FROM pairs WHERE id=?", (p1_old['id'],))
        s1.save_order(dict(
            pair_id='p-exist-r15', cid='exist-r15', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='taker_open', created_at=NOW - 10,
            quantity='4.02', price='100', state='SENT', filled='0',
        ))
        snap1['positions'] = {}
        snap1['notionals'] = {}
        snap1['marks'] = {}
        bk1_0 = Book(bids=[['97.9', '10']], asks=[['98.0', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk1_1_old = Book(bids=[['99.0', '10']], asks=[['99.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk1_1_new = Book(bids=[['101.0', '10']], asks=[['101.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        pair_ws1 = dict(
            id='p-legacy-ws', state='OPENING', entry_mode='taker', ws_epochs={'a': 1},
            instruments=[inst_bn.dump(), inst_okx.dump()], last_books=[bk1_0, bk1_1_old],
            funding=funding_ok, baseline_at_open='0',
        )
        s1.pair(pair_ws1)
        o1a = dict(pair_id='p-legacy-ws', cid='o1a', leg=0, side='buy', instrument=inst_bn.dump(),
                   position_side='long', reduce_only=False, role='taker_open', quantity='1', price='98', state='SENT', filled='0')
        o1b = dict(pair_id='p-legacy-ws', cid='o1b', leg=1, side='sell', instrument=inst_okx.dump(),
                   position_side='short', reduce_only=False, role='taker_open', quantity='1', price='99', state='SENT', filled='0')
        s1.save_orders([o1a, o1b])
        ext1 = dict(s1.meta('external_income'), program_journal=_jfp(s1))
        s1.set_meta('external_income', ext1)
        eng1 = Engine.__new__(Engine)
        eng1.store = s1
        eng1.executor = SimpleNamespace(lock=s1.lock)
        eng1.limits = lim1
        eng1.clock = lambda: NOW
        eng1.phase3_mode = 3
        eng1.account_cache = SimpleNamespace(read=lambda: snap1)
        eng1.opening_limits = OpeningLimits()
        eng1.check_send_config = lambda p, i: None
        eng1._check_instrument_cooldowns = lambda i: None
        eng1.can_open = lambda **k: True
        eng1._risk_journal = lambda *a, **k: __import__('contextlib').nullcontext()
        eng1.check_order = lambda o: lim1.check_order(o)
        eng1._check_watch_epoch = lambda p: None
        eng1.reference_snapshot = lambda i: {}
        eng1.fees_for = lambda i, n: ['0', '0']
        eng1._trading_fx_band = lambda i, n: None
        eng1._expected_oi_market_id = lambda i: None
        def _refresh_books(p, insts, lims):
            p['last_books'] = [bk1_0, bk1_1_new]
        eng1._ws_pair_books = _refresh_books
        with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
            eng1.check_release([o1a, o1b])

        # R15 #2：调用方 prec=3 时 send_review 卖腿买一 150.1 x 1 不得截断为 150 放行
        pair_p2 = dict(
            id='p-prec3', state='OPENING', entry_mode='taker',
            instruments=[inst_bn.dump(), inst_okx.dump()],
            last_books=[
                Book(bids=[['147.0', '10']], asks=[['148.0', '10']], received_at=NOW, exchange_at=NOW).to_dict(),
                Book(bids=[['150.1', '10']], asks=[['150.2', '10']], received_at=NOW, exchange_at=NOW).to_dict(),
            ],
            config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
        )
        o2a = dict(pair_id='p-prec3', cid='o2a', leg=0, side='buy', instrument=inst_bn.dump(),
                   position_side='long', reduce_only=False, quantity='1', price='149')
        o2b = dict(pair_id='p-prec3', cid='o2b', leg=1, side='sell', instrument=inst_okx.dump(),
                   position_side='short', reduce_only=False, quantity='1', price='149')
        with localcontext() as ctx:
            ctx.prec = 3
            with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
                send_review(pair_p2, [o2a, o2b], ['0', '0'], NOW, funding_ttl=180)

        # R15 #3：卖盘 bids 为 null / false / [] 时 check_order 必拒（不得跳过盘口估值）
        s3, _, _, _, lim3 = _setup('r15_3.db')
        for bad_bids in (None, False, []):
            p3 = dict(
                id='p-badb', state='OPENING', entry_mode='taker',
                instruments=[inst_bn.dump(), inst_okx.dump()],
                last_books=[bk1_0, dict(bids=bad_bids, asks=[['100', '1']], received_at=NOW, exchange_at=NOW)],
                funding=funding_ok, baseline_at_open='0',
            )
            s3.pair(p3)
            o3b = dict(pair_id='p-badb', cid='o3b', leg=1, side='sell', instrument=inst_okx.dump(),
                       position_side='short', reduce_only=False, role='taker_open', quantity='1', price='99')
            with self.assertRaisesRegex(ValueError, 'invalid_book'):
                lim3.check_order(o3b)

        # R15 #4：替换门禁兼容路径下 fallback check_order 耗时推进时钟 2.2s，必须复检 check_release 拒发过期盘口
        s4, _, _, _, _ = _setup('r15_4.db')
        clk4 = [NOW]
        rel_times = []
        def _rel4(intents):
            rel_times.append(clk4[0])
            if clk4[0] - NOW > 2.0:
                raise ValueError('send_book_stale')
        def _co4(intent):
            row = s4.order(intent['cid'])
            if row is not None and row.get('state') == 'SENT':
                clk4[0] += 1.1
        class _DummyVenue:
            def __init__(self):
                self.placed = 0
            def place(self, i, before_send=None):
                if before_send:
                    before_send()
                self.placed += 1
                raise AssertionError('should_never_place_stale_book')
        v4 = _DummyVenue()
        ex4 = Executor(s4, {'crossex': v4}, live=True, can_open=lambda: True,
                       check_order=_co4, check_release=_rel4, clock=lambda: clk4[0])
        ex4.external = SimpleNamespace(check_order=lambda i: None)
        i4a = ex4.prepare(dict(pair_id='p-ex4', cid='ex4-a', leg=0, side='buy', instrument=inst_bn.dump(),
                               position_side='long', reduce_only=False, quantity='0.1', price='100', created_at=NOW))
        i4b = ex4.prepare(dict(pair_id='p-ex4', cid='ex4-b', leg=1, side='sell', instrument=inst_okx.dump(),
                               position_side='short', reduce_only=False, quantity='0.1', price='101', created_at=NOW))
        res4 = ex4.execute_pair([i4a, i4b])
        self.assertEqual(v4.placed, 0)
        self.assertGreaterEqual(len(rel_times), 2)
        self.assertEqual([r['state'] for r in res4], ['UNSENT', 'UNSENT'])

        # R15 #5：pending == anchor 必须严格区分类型（revision=false / verified=1 不得走 unchanged anchor 绕过）
        s5, p5, h5, _, lim5 = _setup('r15_5.db')
        anchor5 = dict(s5.meta('external_income'), captured_at=NOW - 1, program_journal=digest([]))
        p5['certified_proof_anchor'] = anchor5
        s5.pair(p5)
        for mutated in (dict(anchor5, revision=False), dict(anchor5, verified=1)):
            s5.set_meta('external_income', mutated)
            with self.assertRaisesRegex(ValueError, 'reserved_hedge_anchor_invalid'):
                lim5.check_order(h5)

        # R15 #6：原始 JSON 数值 1e-400 在 INTENT filled 与 SENT fee 上均不得下溢为零绕过
        s6, _, h6, snap6, lim6 = _setup('r15_6.db')
        raw_i6 = s6.db.execute('SELECT value FROM orders WHERE cid=?', (h6['cid'],)).fetchone()[0]
        s6.db.execute('UPDATE orders SET value=? WHERE cid=?', (raw_i6.replace('"filled":"0"', '"filled":1e-400'), h6['cid']))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim6.check_order(h6)
        s6.save_order(dict(h6, state='INTENT', filled='0'))
        lim6.check_order(h6)
        s6.save_order(dict(h6, state='SENT', filled='0'))
        raw_s6 = s6.db.execute('SELECT value FROM orders WHERE cid=?', (h6['cid'],)).fetchone()[0]
        s6.db.execute('UPDATE orders SET value=? WHERE cid=?', (raw_s6[:-1] + ',"fee":1e-400}', h6['cid']))
        with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
            lim6.recheck_reserved_release(h6['cid'], snap6)

        # R15 #7：phase3_mode=0 旧父单缺 max_abs_24h / null / 负数，或当前费率 0.6%/24h（> 0.5%）必报 funding_blacklist
        s7, _, _, snap7, lim7 = _setup('r15_7.db')
        eng7 = Engine.__new__(Engine)
        eng7.store = s7
        eng7.executor = SimpleNamespace(lock=s7.lock)
        eng7.limits = lim7
        eng7.clock = lambda: NOW
        eng7.phase3_mode = 0
        eng7.account_cache = SimpleNamespace(read=lambda: snap7)
        eng7.opening_limits = OpeningLimits()
        eng7.check_send_config = lambda p, i: None
        eng7._check_instrument_cooldowns = lambda i: None
        eng7.check_send_size = lambda *a, **k: None
        eng7.can_open = lambda **k: True
        eng7._risk_journal = lambda *a, **k: __import__('contextlib').nullcontext()
        eng7.check_order = lambda o: lim7.check_order(o)
        eng7._check_watch_epoch = lambda p: None
        for bad_funding in (
            [{'history_ok': True, 'captured_at': NOW, 'next': NOW + 7200, 'rate': '0', 'interval': 28800}] * 2,
            [{'history_ok': True, 'captured_at': NOW, 'next': NOW + 7200, 'rate': '0', 'interval': 28800, 'max_abs_24h': None}] * 2,
            [{'history_ok': True, 'captured_at': NOW, 'next': NOW + 7200, 'rate': '0', 'interval': 28800, 'max_abs_24h': '-0.001'}] * 2,
            [{'history_ok': True, 'captured_at': NOW, 'next': NOW + 7200, 'rate': '0.006', 'interval': 86400, 'max_abs_24h': '0.001'}] * 2,
        ):
            p7 = dict(id='p-f7', state='OPENING', instruments=[inst_bn.dump(), inst_okx.dump()],
                      last_books=[bk1_0, bk1_1_old], funding=bad_funding)
            s7.pair(p7)
            i7a = dict(pair_id='p-f7', cid='i7a', leg=0, side='buy', instrument=inst_bn.dump(),
                       position_side='long', reduce_only=False, role='taker_open', quantity='0.1', price='98')
            i7b = dict(pair_id='p-f7', cid='i7b', leg=1, side='sell', instrument=inst_okx.dump(),
                       position_side='short', reduce_only=False, role='taker_open', quantity='0.1', price='99')
            with self.assertRaisesRegex(ValueError, 'funding_blacklist'):
                eng7.check_release([i7a, i7b])

        # R15 #8：api_data 逐笔明细含 qty=0, fee=0.02 不得归为 unfilled_cancel，在 summary 与 stats 均计入
        p8 = dict(
            id='p-api-r15-8', state='CLOSED', entry_mode='maker_taker', maker_phase='DONE',
            maker_cid='mk-r15-8', accounting_pending=False, closed_at=NOW, created_at=NOW - 5,
            instruments=[inst_bn.dump(), inst_hl.dump()], exit_reason='maker_cancelled',
        )
        o8 = dict(
            pair_id='p-api-r15-8', cid='mk-r15-8', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='maker_open', state='TERMINAL',
            filled='0', accounting_pending=False,
            fills_detail=[{'qty': '0', 'price': '100', 'ts_ms': int(NOW * 1000), 'fee': '0.02'}],
        )
        self.assertEqual(_maker_fill_status(p8, [o8]), 'unknown')
        db8 = Path(self.tmp.name) / 'r15_8.db'
        s8 = Store(db8)
        self.addCleanup(s8.close)
        s8.pair(p8)
        s8.save_order(o8)
        jv8 = JournalView(db8, {}, clock=lambda: NOW)
        self.assertEqual(jv8.get('summary', {})['total']['trades'], 1)
        self.assertEqual(jv8.get('stats', {})['n'], 1)

        # R15 #9：终态 Maker 订单含重复键 "filled":"0.1","filled":"0" 时，API 严格 fail-closed（绝不掩盖返回 0）
        db9 = Path(self.tmp.name) / 'r15_9.db'
        s9 = Store(db9)
        self.addCleanup(s9.close)
        p9 = dict(p8, id='p-api-r15-9', maker_cid='mk-r15-9')
        o9 = dict(
            pair_id='p-api-r15-9', cid='mk-r15-9', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='maker_open', state='TERMINAL',
            filled='0', accounting_pending=False,
        )
        s9.pair(p9)
        s9.save_order(o9)
        raw_o9 = s9.db.execute('SELECT value FROM orders WHERE cid=?', ('mk-r15-9',)).fetchone()[0]
        s9.db.execute('UPDATE orders SET value=? WHERE cid=?', ('{"filled":"0.1",' + raw_o9[1:], 'mk-r15-9'))
        jv9 = JournalView(db9, {}, clock=lambda: NOW)
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            jv9.get('summary', {})
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            jv9.get('stats', {})

    def test_r16_findings_1_to_8_regressions(self):
        """回归验证 Codex R16 全部 8 项对抗发现彻底闭环（纯 stdlib，无 pytest 依赖）。"""
        from decimal import Decimal, localcontext
        from types import SimpleNamespace
        from unittest.mock import patch
        from tools.fill_sim.core import Book, Market, Spec, day, dec
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.api_data import Budget, JournalView
        from tools.crossex_exec.engine import Engine
        from tools.crossex_exec.execution import Executor
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.limits import HardLimits
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp, require_program_proof
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA
        from tools.crossex_exec.ws_books import BookView, WsBooks

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_okx = Instrument(Market('okx', 'future', 'ETH-USDT-SWAP'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'OKX_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        fx_rows = [
            {'venue': v, 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDC-USDT' if v == 'okx' else 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW}
            for v in ('okx', 'bitget', 'bybit')
        ]
        fx_band = quote_band('USDC', fx_rows, NOW)
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 15, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }

        def _setup(name):
            st = Store(Path(self.tmp.name) / name)
            self.addCleanup(st.close)
            stem = name.replace('.db', '')
            res = dict(
                maker_leg=0, hedge_leg=1, quantity='0.14', maker_price='100.00',
                hedge_limit_price='101.00', hedge_emergency_limit_price='100.20',
                hedge_max_usd='15.00', hedge_max_native_notional='15.00',
                maker_fee_rate='0', hedge_fee_rate='0',
                reserved_leg_native_qty=['0.14', '0.14'], reserved_upper_price=['100.00', '101.00'],
            )
            pair = dict(
                id='p-' + stem, state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                instruments=[inst_bn.dump(), inst_hl.dump()], maker_reservation=res,
                config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
                maker_cid='mk-' + stem,
            )
            st.pair(pair)
            st.save_order(dict(
                pair_id=pair['id'], cid='mk-' + stem, leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='maker_open', time_in_force='POC',
                created_at=NOW - 1, quantity='0.14', price='100.00', state='TERMINAL',
                filled='0.14', vwap='100.00', fee='0', fill_ms=int((NOW - 1) * 1000),
                accounting_pending=False,
            ))
            h_int = dict(
                pair_id=pair['id'], cid='hg-' + stem, leg=1, side='sell', instrument=inst_hl.dump(),
                position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
                created_at=NOW, quantity='0.14', price='101.00', reserved_hedge_authorized=True,
            )
            st.save_order(dict(h_int, state='INTENT', filled='0'))
            st.set_meta('state', 'RUNNING')
            st.set_meta('account_snapshot_version', 1)
            st.set_meta('account_equity_baseline', {'crossex': '1000', 'bitget': '1000'})
            st.set_meta('external_attribution_revision', 0)
            st.set_meta('equity_baseline_revision', 0)
            st.set_meta('stop_locks', {})
            snap = dict(
                snapshot_version=1, captured_at=NOW, margins=[10, 10], liabilities=[],
                equity_by_venue={'crossex': '1000', 'bitget': '1000'},
                positions={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '0.14'},
                notionals={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '14.00'},
                marks={'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '100.00'},
                external_fx={'USDC': fx_rows},
            )
            st.set_meta('external_income', dict(
                verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                snapshot_version=1, revision=0, equity_revision=0, funding_ownership_revision=0,
                day=day(NOW), captured_at=NOW, program_daily='0', program_total='0', program_upnl='0',
                program_funding='0', program_funding_total='0',
                external_fx={'USDC': fx_band}, program_journal=_jfp(st),
            ))
            lim = HardLimits(st, lambda: snap, clock=lambda: NOW)
            return st, pair, h_int, snap, lim

        # R16 #1：已有 4 单位同向空仓按 99 估值，买腿 98、新卖腿 1 单位 WS 刷新至 101 -> 4*101+98+101=603 > 600 必拒
        s1, p1_old, h1_old, snap1, lim1 = _setup('r16_1.db')
        s1.db.execute("DELETE FROM orders WHERE cid IN (?,?)", ('mk-r16_1', h1_old['cid']))
        s1.db.execute("DELETE FROM pairs WHERE id=?", (p1_old['id'],))
        s1.save_order(dict(
            pair_id='p-exist-short', cid='exist-short-4', leg=1, side='sell', instrument=inst_okx.dump(),
            position_side='short', reduce_only=False, role='taker_open', created_at=NOW - 20,
            quantity='4', price='99', state='TERMINAL', filled='4', vwap='99', fee='0',
            fill_ms=int((NOW - 20) * 1000), accounting_pending=False,
        ))
        snap1['positions'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '4'}
        snap1['notionals'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '396'}
        snap1['marks'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '99'}
        bk1_0 = Book(bids=[['97.9', '10']], asks=[['98.0', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk1_1_old = Book(bids=[['99.0', '10']], asks=[['99.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk1_1_new = Book(bids=[['101.0', '10']], asks=[['101.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        p1 = dict(
            id='p-r16-1', state='OPENING', entry_mode='taker', ws_epochs={'a': 1},
            instruments=[inst_bn.dump(), inst_okx.dump()], last_books=[bk1_0, bk1_1_old],
            config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
            open_interests=[
                dict(market_key=inst_bn.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
                dict(market_key=inst_okx.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
            ],
            sizing=dict(depth_band_bps='3'),
        )
        s1.pair(p1)
        o1a = dict(pair_id='p-r16-1', cid='r16-o1a', leg=0, side='buy', instrument=inst_bn.dump(),
                   position_side='long', reduce_only=False, role='taker_open', quantity='1', price='98', state='SENT', filled='0')
        o1b = dict(pair_id='p-r16-1', cid='r16-o1b', leg=1, side='sell', instrument=inst_okx.dump(),
                   position_side='short', reduce_only=False, role='taker_open', quantity='1', price='99', state='SENT', filled='0')
        s1.save_orders([o1a, o1b])
        s1.set_meta('external_income', dict(s1.meta('external_income'), program_journal=_jfp(s1)))
        eng1 = Engine.__new__(Engine)
        eng1.store = s1
        eng1.executor = SimpleNamespace(lock=s1.lock)
        eng1.limits = lim1
        eng1.clock = lambda: NOW
        eng1.phase3_mode = 3
        eng1.account_cache = SimpleNamespace(read=lambda: snap1)
        eng1.opening_limits = OpeningLimits()
        eng1.check_send_config = lambda p, i: None
        eng1._check_instrument_cooldowns = lambda i: None
        eng1.check_cached_volumes = lambda i, v: None
        eng1.can_open = lambda **k: True
        eng1._risk_journal = lambda *a, **k: __import__('contextlib').nullcontext()
        eng1.check_order = lambda o: lim1.check_order(o)
        eng1._check_watch_epoch = lambda p: None
        eng1.reference_snapshot = lambda i: {}
        eng1.fees_for = lambda i, n: ['0', '0']
        eng1._trading_fx_band = lambda i, n: None
        eng1._expected_oi_market_id = lambda i: None
        def _ws_refresh(p, insts, lims):
            p['last_books'] = [bk1_0, bk1_1_new]
        eng1._ws_pair_books = _ws_refresh
        with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
            eng1.check_release([o1a, o1b])

        # R16 #2：prec=3 时 WsBooks.read_books 不得把 150.1 截断为 150
        ws2 = WsBooks([])
        view2 = BookView(
            bids=((Decimal('150.1'), Decimal('10')),),
            asks=((Decimal('150.2'), Decimal('10')),),
            received_at=NOW, exchange_at=NOW, shard_epoch=1, slot_epoch=1, exchange_ms=int(NOW * 1000),
        )
        slot2 = SimpleNamespace(enabled=True, inst=inst_okx, epoch=1)
        state2 = SimpleNamespace(view=view2, revision=1, ack=True)
        shard2 = SimpleNamespace(epoch=1, slots={inst_okx.market.raw_symbol: slot2}, active=SimpleNamespace(states={inst_okx.market.raw_symbol: state2}))
        ws2._index = {inst_okx.market.key: (shard2, slot2)}
        with localcontext() as ctx:
            ctx.prec = 3
            bks2, _ = ws2.read_books([inst_okx], NOW, max_age=2.0, max_skew_ms=500.0)
        self.assertEqual(bks2[0].bids[0][0], '150.1')

        # R16 #3：替换 check_order 在 SENT 后写 flatten_requested=True 且时钟不变，执行器必复检 check_release 拒发
        s3, _, _, _, _ = _setup('r16_3.db')
        def _co3(intent):
            row = s3.order(intent['cid'])
            if row is not None and row.get('state') == 'SENT':
                s3.set_meta('flatten_requested', True)
        def _rel3(intents):
            if s3.meta('flatten_requested'):
                raise ValueError('open_gate_changed')
        class _DummyV3:
            def __init__(self):
                self.placed = 0
            def place(self, i, before_send=None):
                if before_send:
                    before_send()
                self.placed += 1
                raise AssertionError('should_never_place_after_flatten')
        v3 = _DummyV3()
        ex3 = Executor(s3, {'crossex': v3}, live=True, can_open=lambda: not s3.meta('flatten_requested'),
                       check_order=_co3, check_release=_rel3, clock=lambda: NOW)
        ex3.external = SimpleNamespace(check_order=lambda i: None)
        i3a = ex3.prepare(dict(pair_id='p-ex3', cid='ce-r16a', leg=0, side='buy', instrument=inst_bn.dump(),
                               position_side='long', reduce_only=False, quantity='0.1', price='100', created_at=NOW))
        i3b = ex3.prepare(dict(pair_id='p-ex3', cid='ce-r16b', leg=1, side='sell', instrument=inst_okx.dump(),
                               position_side='short', reduce_only=False, quantity='0.1', price='101', created_at=NOW))
        res3 = ex3.execute_pair([i3a, i3b])
        self.assertEqual(v3.placed, 0)
        self.assertEqual([r['state'] for r in res3], ['UNSENT', 'UNSENT'])

        # R16 #4：prec=3 时当前费率 0.005004（max_abs_24h=0.005，24h 周期）不得被舍入至 0.005 放行
        s4, _, _, snap4, lim4 = _setup('r16_4.db')
        eng4 = Engine.__new__(Engine)
        eng4.store = s4
        eng4.executor = SimpleNamespace(lock=s4.lock)
        eng4.limits = lim4
        eng4.clock = lambda: NOW
        eng4.phase3_mode = 0
        eng4.account_cache = SimpleNamespace(read=lambda: snap4)
        eng4.opening_limits = OpeningLimits()
        eng4.check_send_config = lambda p, i: None
        eng4._check_instrument_cooldowns = lambda i: None
        eng4.check_send_size = lambda *a, **k: None
        eng4.can_open = lambda **k: True
        eng4._risk_journal = lambda *a, **k: __import__('contextlib').nullcontext()
        eng4.check_order = lambda o: lim4.check_order(o)
        eng4._check_watch_epoch = lambda p: None
        f4 = [{'history_ok': True, 'captured_at': NOW, 'next': NOW + 7200, 'rate': '0.005004', 'interval': 86400, 'max_abs_24h': '0.005'}] * 2
        p4 = dict(id='p-f4', state='OPENING', instruments=[inst_bn.dump(), inst_okx.dump()], last_books=[bk1_0, bk1_1_old], funding=f4)
        s4.pair(p4)
        i4a = dict(pair_id='p-f4', cid='r16-i4a', leg=0, side='buy', instrument=inst_bn.dump(),
                   position_side='long', reduce_only=False, role='taker_open', quantity='0.1', price='98')
        i4b = dict(pair_id='p-f4', cid='r16-i4b', leg=1, side='sell', instrument=inst_okx.dump(),
                   position_side='short', reduce_only=False, role='taker_open', quantity='0.1', price='99')
        with localcontext() as ctx:
            ctx.prec = 3
            with self.assertRaisesRegex(ValueError, 'funding_blacklist'):
                eng4.check_release([i4a, i4b])

        # R16 #5：SENT 订单原始 JSON filled=1e-400 必改变 journal_fingerprint，require_program_proof 必拒
        s5, _, _, snap5, _ = _setup('r16_5.db')
        s5.save_order(dict(
            pair_id='p-other-5', cid='other-s5', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='taker_open', created_at=NOW,
            quantity='0.1', price='100', state='SENT', filled='0',
        ))
        s5.set_meta('external_income', dict(s5.meta('external_income'), program_journal=_jfp(s5)))
        raw5 = s5.db.execute('SELECT value FROM orders WHERE cid=?', ('other-s5',)).fetchone()[0]
        s5.db.execute('UPDATE orders SET value=? WHERE cid=?', (raw5.replace('"filled":"0"', '"filled":1e-400'), 'other-s5'))
        with self.assertRaisesRegex(ValueError, 'external_income_unverifiable'):
            require_program_proof(s5, snap5, NOW)

        # R16 #6：给 Store.iter_orders / Store.order 加上透传观测包装，INTENT filled=1e-400 与 SENT fee=1e-400 仍必拒
        s6, _, h6, snap6, lim6 = _setup('r16_6.db')
        orig_iter = s6.iter_orders
        orig_ord = s6.order
        raw_i6 = s6.db.execute('SELECT value FROM orders WHERE cid=?', (h6['cid'],)).fetchone()[0]
        s6.db.execute('UPDATE orders SET value=? WHERE cid=?', (raw_i6.replace('"filled":"0"', '"filled":1e-400'), h6['cid']))
        with patch.object(s6, 'iter_orders', side_effect=lambda *a, **k: orig_iter(*a, **k)):
            with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
                lim6.check_order(h6)
        s6.save_order(dict(h6, state='INTENT', filled='0'))
        lim6.check_order(h6)
        s6.save_order(dict(h6, state='SENT', filled='0'))
        raw_s6 = s6.db.execute('SELECT value FROM orders WHERE cid=?', (h6['cid'],)).fetchone()[0]
        s6.db.execute('UPDATE orders SET value=? WHERE cid=?', (raw_s6[:-1] + ',"fee":1e-400}', h6['cid']))
        with patch.object(s6, 'order', side_effect=lambda *a, **k: orig_ord(*a, **k)):
            with self.assertRaisesRegex(ValueError, 'reserved_hedge_cid_conflict'):
                lim6.recheck_reserved_release(h6['cid'], snap6)

        # R16 #7：有配置 bids=null/false/[] 均报 invalid_book；无配置负价档 [-1,10] 报 invalid_book；last_books 缺卖腿 check_order 报 invalid_book
        s7, _, _, snap7, lim7 = _setup('r16_7.db')
        eng7 = Engine.__new__(Engine)
        eng7.store = s7
        eng7.limits = lim7
        eng7.clock = lambda: NOW
        eng7.account_cache = SimpleNamespace(read=lambda: snap7)
        eng7._trading_fx_band = lambda i, n: None
        eng7._expected_oi_market_id = lambda i: None
        for bad_bids in (None, False, []):
            p7_cfg = dict(p1, id='p7-cfg', last_books=[bk1_0, dict(bids=bad_bids, asks=[['100', '1']], received_at=NOW, exchange_at=NOW)])
            with self.assertRaisesRegex(ValueError, 'invalid_book'):
                eng7.check_send_size(p7_cfg, [o1a, o1b], [inst_bn, inst_okx], stage='release', now=NOW, available=dec('300'))
        p7_neg = dict(id='p7-neg', state='OPENING', instruments=[inst_bn.dump(), inst_okx.dump()],
                      last_books=[bk1_0, dict(bids=[['-1', '10']], asks=[['100', '1']], received_at=NOW, exchange_at=NOW)])
        with self.assertRaisesRegex(ValueError, 'invalid_book'):
            eng7.check_send_size(p7_neg, [o1a, o1b], [inst_bn, inst_okx], stage='release', now=NOW, available=dec('300'))
        p7_short = dict(id='p7-short', state='OPENING', entry_mode='taker',
                        instruments=[inst_bn.dump(), inst_okx.dump()], last_books=[bk1_0])
        s7.pair(p7_short)
        o7b = dict(pair_id='p7-short', cid='r16-o7b', leg=1, side='sell', instrument=inst_okx.dump(),
                   position_side='short', reduce_only=False, role='taker_open', quantity='1', price='99')
        with self.assertRaisesRegex(ValueError, 'invalid_book'):
            lim7.check_order(o7b)

        # R16 #8：Budget.decode 加 test_final_review 同型观测包装后，filled=1e-400 仍保留为正成交不被过滤
        db8 = Path(self.tmp.name) / 'r16_8.db'
        s8 = Store(db8)
        self.addCleanup(s8.close)
        p8 = dict(
            id='p-api-r16-8', state='CLOSED', entry_mode='maker_taker', maker_phase='DONE',
            maker_cid='mk-r16-8', accounting_pending=False, closed_at=NOW, created_at=NOW - 5,
            instruments=[inst_bn.dump(), inst_hl.dump()], exit_reason='maker_cancelled',
        )
        o8 = dict(
            pair_id='p-api-r16-8', cid='mk-r16-8', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='maker_open', state='TERMINAL',
            filled='0', accounting_pending=False,
        )
        s8.pair(p8)
        s8.save_order(o8)
        raw8 = s8.db.execute('SELECT value FROM orders WHERE cid=?', ('mk-r16-8',)).fetchone()[0]
        s8.db.execute('UPDATE orders SET value=? WHERE cid=?', (raw8.replace('"filled":"0"', '"filled":1e-400'), 'mk-r16-8'))
        orig_decode = Budget.decode
        observed_count = [0]
        def _obs_decode(budget, raw):
            observed_count[0] += 1
            return orig_decode(budget, raw)
        with patch.object(Budget, 'decode', _obs_decode):
            jv8 = JournalView(db8, {}, clock=lambda: NOW)
            self.assertEqual(jv8.get('summary', {})['total']['trades'], 1)
            self.assertEqual(jv8.get('stats', {})['n'], 1)
        self.assertGreater(observed_count[0], 0)

    def test_r17_findings_1_to_7_regressions(self):
        """回归验证 R17 独立门禁审查全部 7 项发现彻底闭环（纯 stdlib，无 pytest 依赖）。"""
        from decimal import Decimal, localcontext
        from types import SimpleNamespace
        from unittest.mock import patch
        from tools.fill_sim.core import Book, Market, Spec, day, dec
        from tools.crossex_exec import maker as maker_mod, policy as policy_mod
        from tools.crossex_exec._parse import strict_json_loads
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.engine import Engine
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.limits import HardLimits
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_okx = Instrument(Market('okx', 'future', 'ETH-USDT-SWAP'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'OKX_FUTURE_ETHUSDT_USDT', '0.01')
        fx_rows = [
            {'venue': v, 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDC-USDT' if v == 'okx' else 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW}
            for v in ('okx', 'bitget', 'bybit')
        ]
        fx_band = quote_band('USDC', fx_rows, NOW)
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 150, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'maker_enabled': 1, 'hl_enabled': 1, 'lighter_enabled': 1,
            'usdc_live_enabled': 1, 'usdc_maker_enabled': 1, 'lighter_live_enabled': 1,
            'fx_drift_buffer_bps': 0,
        }
        bk_buy = Book(bids=[['97.9', '10']], asks=[['98.0', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk_sell_99 = Book(bids=[['99.0', '10']], asks=[['99.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk_sell_101 = Book(bids=[['101.0', '10']], asks=[['101.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()

        def _base_store(name):
            st = Store(Path(self.tmp.name) / name)
            self.addCleanup(st.close)
            st.set_meta('state', 'RUNNING')
            st.set_meta('account_snapshot_version', 1)
            st.set_meta('account_equity_baseline', {'crossex': '1000', 'bitget': '1000'})
            st.set_meta('external_attribution_revision', 0)
            st.set_meta('equity_baseline_revision', 0)
            st.set_meta('stop_locks', {})
            snap = dict(
                snapshot_version=1, captured_at=NOW, margins=[10, 10], liabilities=[],
                equity_by_venue={'crossex': '1000', 'bitget': '1000'},
                positions={}, notionals={}, marks={}, external_fx={'USDC': fx_rows},
            )
            return st, snap

        def _refresh_proof(st):
            st.set_meta('external_income', dict(
                verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                snapshot_version=1, revision=0, equity_revision=0, funding_ownership_revision=0,
                day=day(NOW), captured_at=NOW, program_daily='0', program_total='0', program_upnl='0',
                program_funding='0', program_funding_total='0',
                external_fx={'USDC': fx_band}, program_journal=_jfp(st),
            ))

        # R17 #1：limits.exposure 被观测包装剥离 price_overrides 后，check_order 与 recheck_reserved_release 仍按新盘口重估旧空仓（603 > 600）必拒
        s1a, snap1a = _base_store('r17_1a.db')
        s1a.save_order(dict(
            pair_id='p-exist-short', cid='exist-short-4', leg=1, side='sell', instrument=inst_okx.dump(),
            position_side='short', reduce_only=False, role='taker_open', created_at=NOW - 20,
            quantity='4', price='99', state='TERMINAL', filled='4', vwap='99', fee='0',
            fill_ms=int((NOW - 20) * 1000), accounting_pending=False,
        ))
        snap1a['positions'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '4'}
        snap1a['notionals'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '396'}
        snap1a['marks'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '99'}
        p1a = dict(
            id='p-r17-1a', state='OPENING', entry_mode='taker', ws_epochs={'a': 1},
            instruments=[inst_bn.dump(), inst_okx.dump()], last_books=[bk_buy, bk_sell_99],
            config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
            open_interests=[
                dict(market_key=inst_bn.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
                dict(market_key=inst_okx.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
            ],
            sizing=dict(depth_band_bps='3'),
        )
        s1a.pair(p1a)
        o1a = dict(pair_id='p-r17-1a', cid='r17-o1a', leg=0, side='buy', instrument=inst_bn.dump(),
                   position_side='long', reduce_only=False, role='taker_open', quantity='1', price='98', state='SENT', filled='0')
        o1b = dict(pair_id='p-r17-1a', cid='r17-o1b', leg=1, side='sell', instrument=inst_okx.dump(),
                   position_side='short', reduce_only=False, role='taker_open', quantity='1', price='99', state='SENT', filled='0')
        s1a.save_orders([o1a, o1b])
        _refresh_proof(s1a)
        lim1a = HardLimits(s1a, lambda: snap1a, clock=lambda: NOW)
        orig_exp1a = lim1a.exposure
        exp1a_calls = [0]
        def _wrap_exp1a(snapshot, intent=None):
            exp1a_calls[0] += 1
            return orig_exp1a(snapshot, intent)
        with patch.object(lim1a, 'exposure', _wrap_exp1a):
            with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
                lim1a.check_order(o1b, books=[bk_buy, bk_sell_101])
        self.assertGreaterEqual(exp1a_calls[0], 1)

        s1b, snap1b = _base_store('r17_1b.db')
        s1b.save_order(dict(
            pair_id='p-exist-short', cid='exist-short-4b', leg=1, side='sell', instrument=inst_okx.dump(),
            position_side='short', reduce_only=False, role='taker_open', created_at=NOW - 20,
            quantity='4', price='99', state='TERMINAL', filled='4', vwap='99', fee='0',
            fill_ms=int((NOW - 20) * 1000), accounting_pending=False,
        ))
        res1b = dict(
            maker_leg=0, hedge_leg=1, quantity='1', maker_price='98.00',
            hedge_limit_price='99.00', hedge_emergency_limit_price='98.50',
            hedge_max_usd='150.00', hedge_max_native_notional='150.00',
            maker_fee_rate='0', hedge_fee_rate='0',
            reserved_leg_native_qty=['1', '1'], reserved_upper_price=['98.00', '99.00'],
        )
        p1b = dict(
            id='p-r17-1b', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
            instruments=[inst_bn.dump(), inst_okx.dump()], maker_reservation=res1b,
            config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
            maker_cid='mk-r17-1b', last_books=[bk_buy, bk_sell_99],
        )
        s1b.pair(p1b)
        s1b.save_order(dict(
            pair_id='p-r17-1b', cid='mk-r17-1b', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='maker_open', time_in_force='POC',
            created_at=NOW - 1, quantity='1', price='98', state='TERMINAL',
            filled='1', vwap='98', fee='0', fill_ms=int((NOW - 1) * 1000), accounting_pending=False,
        ))
        h1b = dict(
            pair_id='p-r17-1b', cid='hg-r17-1b', leg=1, side='sell', instrument=inst_okx.dump(),
            position_side='short', reduce_only=False, role='hedge_open', time_in_force='IOC',
            created_at=NOW, quantity='1', price='99', reserved_hedge_authorized=True,
        )
        s1b.save_order(dict(h1b, state='INTENT', filled='0'))
        snap1b['positions'] = {
            'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '4',
            'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '1',
        }
        snap1b['notionals'] = {
            'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '396',
            'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '98',
        }
        snap1b['marks'] = {
            'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '99',
            'crossex|BINANCE_FUTURE_ETHUSDT_USDT|long': '98',
        }
        _refresh_proof(s1b)
        lim1b = HardLimits(s1b, lambda: snap1b, clock=lambda: NOW, config={'CROSSEX_MAX_LEG_USD': '150'})
        lim1b.check_order(h1b)  # 4*99 + 98 + 99 = 593 <= 600，发证成功
        s1b.save_order(dict(h1b, state='SENT', filled='0'), 'SENT')
        orig_exp1b = lim1b.exposure
        exp1b_calls = [0]
        def _wrap_exp1b(snapshot, intent=None):
            exp1b_calls[0] += 1
            return orig_exp1b(snapshot, intent)
        with patch.object(lim1b, 'exposure', _wrap_exp1b):
            with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
                lim1b.recheck_reserved_release(h1b['cid'], snap1b, hedge_exec_price=dec('101.0'))
        self.assertGreaterEqual(exp1b_calls[0], 1)

        # R17 #2：check_release hot 路径中 limits.check_order 被 1 参观测包装时，仍通过 _override_books 传入 WS 新盘口并拒 603 > 600
        eng2 = Engine.__new__(Engine)
        eng2.store = s1a
        eng2.executor = SimpleNamespace(lock=s1a.lock)
        eng2.limits = lim1a
        eng2.clock = lambda: NOW
        eng2.phase3_mode = 3
        eng2.account_cache = SimpleNamespace(read=lambda: snap1a)
        eng2.opening_limits = OpeningLimits()
        eng2.check_send_config = lambda p, i: None
        eng2._check_instrument_cooldowns = lambda i: None
        eng2.check_cached_volumes = lambda i, v: None
        eng2.can_open = lambda **k: True
        eng2._risk_journal = lambda *a, **k: __import__('contextlib').nullcontext()
        eng2.check_order = lambda o: lim1a.check_order(o)
        eng2._check_watch_epoch = lambda p: None
        eng2.reference_snapshot = lambda i: {}
        eng2.fees_for = lambda i, n: ['0', '0']
        eng2._trading_fx_band = lambda i, n: None
        eng2._expected_oi_market_id = lambda i: None
        def _ws_refresh2(p, insts, lims):
            p['last_books'] = [bk_buy, bk_sell_101]
        eng2._ws_pair_books = _ws_refresh2
        orig_co2 = lim1a.check_order
        co2_calls = [0]
        def _wrap_co2(order):
            co2_calls[0] += 1
            return orig_co2(order)
        with patch.object(lim1a, 'check_order', _wrap_co2):
            with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
                eng2.check_release([o1a, o1b])
        self.assertGreaterEqual(co2_calls[0], 2)
        self.assertIsNone(lim1a._override_books)

        # R17 #3：负值/空/缺失 max_abs_24h 在 policy.review、maker.quote_maker、maker.release_edge 均严格 fail-closed
        b3_buy = Book(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=NOW, exchange_at=NOW)
        b3_sell = Book(bids=[['101.0', '10']], asks=[['101.1', '10']], received_at=NOW, exchange_at=NOW)
        oi3 = [
            {'market_key': inst_bn.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
            {'market_key': inst_okx.market.key, 'usd': '10000000', 'at': NOW, 'unit_verified': True},
        ]
        q3 = maker_mod.quote_maker(
            [inst_bn, inst_okx], [b3_buy, b3_sell], ['0', '0'], {inst_bn.market.key: '0'},
            funding_ok, ['10000000', '10000000'], '0', vals, '500', '150', oi3, NOW,
        )
        r3 = q3['reservation']
        ord3 = dict(leg=1, role='hedge_open', quantity=r3['reserved_leg_native_qty'][1], price=r3['hedge_limit_price'])
        for bad_row in (
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '-0.01', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': None, 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'interval': 28800},
        ):
            bad_f = [bad_row, funding_ok[1]]
            with self.assertRaisesRegex(ValueError, 'funding_blacklist'):
                policy_mod.review([inst_bn, inst_okx], [b3_buy, b3_sell], ['0', '0'], bad_f, ['10000000', '10000000'], NOW, baseline_bps='0')
            with self.assertRaisesRegex(ValueError, 'funding_blacklist'):
                maker_mod.quote_maker(
                    [inst_bn, inst_okx], [b3_buy, b3_sell], ['0', '0'], {inst_bn.market.key: '0'},
                    bad_f, ['10000000', '10000000'], '0', vals, '500', '150', oi3, NOW,
                )
            with self.assertRaisesRegex(ValueError, 'open_gate_changed'):
                maker_mod.release_edge(
                    r3, [b3_buy, b3_sell], ord3, [inst_bn, inst_okx], ['0', '0'], dec(0),
                    bad_f, dec(0), vals, OpeningLimits(), NOW,
                )

        # R17 #4：caller prec=3 下 policy.review 对 1.002 * 150.0 = 150.300 > 150 必报 final_size_above_max
        b4_buy = Book(bids=[['148.0', '10']], asks=[['148.1', '10']], received_at=NOW, exchange_at=NOW)
        b4_sell = Book(bids=[['150.0', '10']], asks=[['150.1', '10']], received_at=NOW, exchange_at=NOW)
        with localcontext() as ctx:
            ctx.prec = 3
            with self.assertRaisesRegex(ValueError, 'final_size_above_max'):
                policy_mod.review(
                    [inst_bn, inst_okx], [b4_buy, b4_sell], ['0', '0'], funding_ok,
                    ['10000000', '10000000'], NOW, baseline_bps='0', quantity='1.002',
                )

        # R17 #5：无 config_at_open 的 stage='send' 中，limits.check_order 对双腿盘口负价/非数/零量统一报 invalid_book（覆盖 leg=0 与 leg=1）
        s5, snap5 = _base_store('r17_5.db')
        _refresh_proof(s5)
        lim5 = HardLimits(s5, lambda: snap5, clock=lambda: NOW)
        for bad_books in (
            [bk_buy, dict(bids=[['-1', '10']], asks=[['100', '10']], received_at=NOW, exchange_at=NOW)],
            [bk_buy, dict(bids=[['abc', '10']], asks=[['100', '10']], received_at=NOW, exchange_at=NOW)],
            [dict(bids=[['97.9', '0']], asks=[['98.0', '10']], received_at=NOW, exchange_at=NOW), bk_sell_99],
            [bk_buy, dict(bids=[['99.5', '10']], asks=[['99.6', '10'], ['-5', '10']], received_at=NOW, exchange_at=NOW)],
        ):
            p5 = dict(
                id='p-r17-5', state='OPENING', entry_mode='taker',
                instruments=[inst_bn.dump(), inst_okx.dump()], last_books=bad_books,
            )
            s5.pair(p5)
            o5a = dict(pair_id='p-r17-5', cid='r17-o5a', leg=0, side='buy', instrument=inst_bn.dump(),
                       position_side='long', reduce_only=False, role='taker_open', quantity='1', price='98')
            o5b = dict(pair_id='p-r17-5', cid='r17-o5b', leg=1, side='sell', instrument=inst_okx.dump(),
                       position_side='short', reduce_only=False, role='taker_open', quantity='1', price='99')
            with self.assertRaisesRegex(ValueError, 'invalid_book'):
                lim5.check_order(o5a)
            with self.assertRaisesRegex(ValueError, 'invalid_book'):
                lim5.check_order(o5b)

        # R17 #6：_exposure 慢路径（部分成交绕过 fast_override）与活跃对读取均保留 150.00000000000000001 完整精度（> 600）
        s6, snap6 = _base_store('r17_6.db')
        s6.save_order(dict(
            pair_id='p-r17-6-ex', cid='r17-6-ex', leg=1, side='sell', instrument=inst_okx.dump(),
            position_side='short', reduce_only=False, role='taker_open', created_at=NOW - 20,
            quantity='3', price='150', state='TERMINAL', filled='3', vwap='150', fee='0',
            fill_ms=int((NOW - 20) * 1000), accounting_pending=False,
        ))
        raw6_ex = s6.db.execute('SELECT value FROM orders WHERE cid=?', ('r17-6-ex',)).fetchone()[0]
        s6.db.execute('UPDATE orders SET value=? WHERE cid=?',
                      (raw6_ex.replace('"price":"150"', '"price":150.00000000000000001'), 'r17-6-ex'))
        s6.save_order(dict(
            pair_id='p-r17-6-part', cid='r17-6-part', leg=1, side='sell', instrument=inst_okx.dump(),
            position_side='short', reduce_only=False, role='taker_open', created_at=NOW - 1,
            quantity='1', price='149', state='SENT', filled='0.5', vwap='149', fee='0',
        ))
        snap6['positions'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '3.5'}
        snap6['notionals'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '525'}
        snap6['marks'] = {'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '150'}
        _refresh_proof(s6)
        lim6 = HardLimits(s6, lambda: snap6, clock=lambda: NOW)
        total6_slow = lim6._exposure(snap6, None, price_overrides={'r17-6-part': dec('150')})
        self.assertGreater(total6_slow, dec('600'))
        # 活跃 Maker 预留对中未加引号浮点 reserved_upper_price 同样不截断
        s6b, snap6b = _base_store('r17_6b.db')
        p6b = dict(
            id='p-r17-6b', state='OPENING', entry_mode='maker_taker', maker_phase='HEDGE_PENDING',
            instruments=[inst_bn.dump(), inst_okx.dump()],
            maker_reservation=dict(
                reserved_leg_native_qty=['2', '2'],
                reserved_upper_price=['150', '150'],
            ),
        )
        s6b.pair(p6b)
        raw6b = s6b.db.execute('SELECT value FROM pairs WHERE id=?', ('p-r17-6b',)).fetchone()[0]
        s6b.db.execute(
            'UPDATE pairs SET value=? WHERE id=?',
            (raw6b.replace('["150","150"]', '[150.00000000000000001,150.00000000000000001]'), 'p-r17-6b'),
        )
        lim6b = HardLimits(s6b, lambda: snap6b, clock=lambda: NOW)
        self.assertGreater(lim6b._exposure(snap6b, None), dec('600'))

        # R17 #7：strict_json_loads 与 Store._resolve_instrument_cooldowns 均保留 1e-400（不因 float64 下溢误判为零成交）
        decoded7 = strict_json_loads('{"filled":1e-400}')
        self.assertEqual(decoded7['filled'], '1e-400')
        self.assertGreater(dec(decoded7['filled']), 0)
        s7, _ = _base_store('r17_7.db')
        s7.save_order(dict(
            pair_id='p-r17-7', cid='r17-7-ord', leg=0, side='buy', instrument=inst_bn.dump(),
            position_side='long', reduce_only=False, role='taker_open', created_at=NOW,
            sent_ms=int(NOW * 1000), terminal_ms=int(NOW * 1000),
            quantity='0.1', price='100', state='REJECTED', rejected=True, filled='0',
        ))
        raw7 = s7.db.execute('SELECT value FROM orders WHERE cid=?', ('r17-7-ord',)).fetchone()[0]
        s7.db.execute('UPDATE orders SET value=? WHERE cid=?',
                      (raw7.replace('"filled":"0"', '"filled":1e-400'), 'r17-7-ord'))
        # 因 filled=1e-400 > 0，classify_opening_rejection_order 必须排除（不误触发零成交拒单冷却）
        self.assertEqual(s7.instrument_cooldowns(), {})

        # R18 写事务只读缓存安全：BEGIN IMMEDIATE 内未改表时 O(1) 命中已提交缓存；未提交写入立刻失效；ROLLBACK 后绝不污染缓存
        s8, snap8 = _base_store('r18_tx_cache.db')
        lim8 = HardLimits(s8, lambda: snap8, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        self.assertEqual(lim8._exposure(snap8, None), dec('0'))
        s8.db.execute('BEGIN IMMEDIATE')
        try:
            traced_hit = []
            s8.db.set_trace_callback(traced_hit.append)
            try:
                self.assertEqual(lim8._exposure(snap8, None), dec('0'))
            finally:
                s8.db.set_trace_callback(None)
            self.assertFalse(any('FROM orders' in q or 'FROM pairs' in q for q in traced_hit))
            s8.save_order(dict(
                pair_id='p-r18-tx', cid='r18-tx-ord', leg=0, side='buy', instrument=inst_bn.dump(),
                position_side='long', reduce_only=False, role='taker_open', created_at=NOW,
                quantity='1', price='100', state='SENT', filled='0',
            ))
            self.assertEqual(lim8._exposure(snap8, None), dec('100'))
        finally:
            s8.db.execute('ROLLBACK')
        self.assertEqual(lim8._exposure(snap8, None), dec('0'))

    def test_r18_findings_1_to_5_regressions(self):
        """回归验证 R18 独立门禁审查全部 5 项发现彻底闭环（纯 stdlib，无 pytest 依赖）。"""
        from decimal import localcontext
        from types import SimpleNamespace
        from unittest.mock import patch
        from tools.fill_sim.core import Book, Market, Spec, day, dec
        from tools.crossex_exec import policy as policy_mod
        from tools.crossex_exec._parse import validate_pair_books_sides
        from tools.crossex_exec.admission import OpeningLimits
        from tools.crossex_exec.engine import Engine
        from tools.crossex_exec.external_fx import quote_band
        from tools.crossex_exec.limits import HardLimits
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.program_risk import journal_fingerprint as _jfp
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_okx = Instrument(Market('okx', 'future', 'ETH-USDT-SWAP'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'OKX_FUTURE_ETHUSDT_USDT', '0.01')
        inst_hl = Instrument(Market('hyperliquid', 'future', 'ETH'), Spec('ETH', 'USDC', '1', '0.001', '0.001', '5', max_qty=None), 'HYPERLIQUID_FUTURE_ETH_USDC', '0.01', sz_decimals=3, price_grid_kind='hyperliquid')
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        fx_rows = [
            {'venue': v, 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDC-USDT' if v == 'okx' else 'USDCUSDT', 'bid': '1.0', 'ask': '1.0', 'at': NOW, 'received_at': NOW}
            for v in ('okx', 'bitget', 'bybit')
        ]
        fx_band = quote_band('USDC', fx_rows, NOW)
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'maker_order_usd_max': 150, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'fx_drift_buffer_bps': 0,
        }

        # R18 #1a：prec=3 下 policy.review 买腿 walk 不得截断（真实吃到 300 档 -> 300.69 > 150 必报 final_size_above_max）
        b1_buy = Book(bids=[['139.9', '10']], asks=[['140.0', '0.001'], ['140.0', '1.000'], ['300.0', '10']], received_at=NOW, exchange_at=NOW)
        b1_sell = Book(bids=[['145.0', '10']], asks=[['145.1', '10']], received_at=NOW, exchange_at=NOW)
        with localcontext() as ctx:
            ctx.prec = 3
            with self.assertRaisesRegex(ValueError, 'final_size_above_max'):
                policy_mod.review([inst_bn, inst_okx], [b1_buy, b1_sell], ['0', '0'], funding_ok, ['10000000', '10000000'], NOW, baseline_bps='0', quantity='1.002')

        # R18 #1b：prec=3 下 policy.review 净利门槛不得被 100.51/100 -> 1.01 虚抬绕过（quantity='1' 与 None 均必拒）
        b1b_buy = Book(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=NOW, exchange_at=NOW)
        b1b_sell = Book(bids=[['100.51', '10']], asks=[['100.60', '10']], received_at=NOW, exchange_at=NOW)
        with localcontext() as ctx:
            ctx.prec = 3
            for qty in ('1', None):
                with self.assertRaisesRegex(ValueError, 'review_rejected'):
                    policy_mod.review([inst_bn, inst_okx], [b1b_buy, b1b_sell], ['0', '0'], funding_ok, ['10000000', '10000000'], NOW, baseline_bps='50', quantity=qty)

        # R18 #1c：prec=3 下 policy.send_review 买腿 walk 不得截断（真实 deepest=500 > limit=100.05 必拒）
        pair_sr = dict(
            id='p-r18-sr', state='OPENING', instruments=[inst_bn.dump(), inst_okx.dump()],
            last_books=[
                dict(bids=[['99.9', '10']], asks=[['100.0', '0.001'], ['100.0', '1.000'], ['500.0', '10']], received_at=NOW, exchange_at=NOW),
                dict(bids=[['102.0', '10']], asks=[['102.1', '10']], received_at=NOW, exchange_at=NOW),
            ],
            funding=funding_ok, baseline_at_open='0', config_at_open=dict(values=vals),
        )
        ord_sr0 = dict(pair_id='p-r18-sr', cid='sr0', leg=0, side='buy', quantity='1.002', price='100.05')
        ord_sr1 = dict(pair_id='p-r18-sr', cid='sr1', leg=1, side='sell', quantity='1.002', price='101.95')
        with localcontext() as ctx:
            ctx.prec = 3
            with self.assertRaisesRegex(ValueError, 'send_spread_or_limit_changed'):
                policy_mod.send_review(pair_sr, [ord_sr0, ord_sr1], ['0', '0'], NOW)

        # R18 #2：limits.check_order 被 (*a, **kw) 包装且不转发 kwargs 时，check_release hot 路径仍注入 _override_books 并拒 603 > 600
        s2 = Store(Path(self.tmp.name) / 'r18_2.db')
        self.addCleanup(s2.close)
        s2.set_meta('state', 'RUNNING')
        s2.set_meta('account_snapshot_version', 1)
        s2.set_meta('account_equity_baseline', {'crossex': '1000', 'bitget': '1000'})
        s2.set_meta('external_attribution_revision', 0)
        s2.set_meta('equity_baseline_revision', 0)
        s2.set_meta('stop_locks', {})
        s2.save_order(dict(
            pair_id='p-ex-s', cid='ex-s-4', leg=1, side='sell', instrument=inst_okx.dump(),
            position_side='short', reduce_only=False, role='taker_open', created_at=NOW - 20,
            quantity='4', price='99', state='TERMINAL', filled='4', vwap='99', fee='0',
            fill_ms=int((NOW - 20) * 1000), accounting_pending=False,
        ))
        bk_buy = Book(bids=[['97.9', '10']], asks=[['98.0', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk_sell_99 = Book(bids=[['99.0', '10']], asks=[['99.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        bk_sell_101 = Book(bids=[['101.0', '10']], asks=[['101.1', '10']], received_at=NOW, exchange_at=NOW).to_dict()
        p2 = dict(
            id='p-r18-2', state='OPENING', entry_mode='taker', ws_epochs={'a': 1},
            instruments=[inst_bn.dump(), inst_okx.dump()], last_books=[bk_buy, bk_sell_99],
            config_at_open=dict(values=vals), funding=funding_ok, baseline_at_open='0',
            open_interests=[
                dict(market_key=inst_bn.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
                dict(market_key=inst_okx.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
            ],
            sizing=dict(depth_band_bps='3'),
        )
        s2.pair(p2)
        o2a = dict(pair_id='p-r18-2', cid='r18-o2a', leg=0, side='buy', instrument=inst_bn.dump(),
                   position_side='long', reduce_only=False, role='taker_open', quantity='1', price='98', state='SENT', filled='0')
        o2b = dict(pair_id='p-r18-2', cid='r18-o2b', leg=1, side='sell', instrument=inst_okx.dump(),
                   position_side='short', reduce_only=False, role='taker_open', quantity='1', price='99', state='SENT', filled='0')
        s2.save_orders([o2a, o2b])
        snap2 = dict(
            snapshot_version=1, captured_at=NOW, margins=[10, 10], liabilities=[],
            equity_by_venue={'crossex': '1000', 'bitget': '1000'},
            positions={'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '4'},
            notionals={'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '396'},
            marks={'crossex|OKX_FUTURE_ETHUSDT_USDT|short': '99'},
            external_fx={'USDC': fx_rows},
        )
        s2.set_meta('external_income', dict(
            verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
            snapshot_version=1, revision=0, equity_revision=0, funding_ownership_revision=0,
            day=day(NOW), captured_at=NOW, program_daily='0', program_total='0', program_upnl='0',
            program_funding='0', program_funding_total='0',
            external_fx={'USDC': fx_band}, program_journal=_jfp(s2),
        ))
        lim2 = HardLimits(s2, lambda: snap2, clock=lambda: NOW)
        eng2 = Engine.__new__(Engine)
        eng2.store = s2
        eng2.executor = SimpleNamespace(lock=s2.lock)
        eng2.limits = lim2
        eng2.clock = lambda: NOW
        eng2.phase3_mode = 3
        eng2.account_cache = SimpleNamespace(read=lambda: snap2)
        eng2.opening_limits = OpeningLimits()
        eng2.check_send_config = lambda p, i: None
        eng2._check_instrument_cooldowns = lambda i: None
        eng2.check_cached_volumes = lambda i, v: None
        eng2.can_open = lambda **k: True
        eng2._risk_journal = lambda *a, **k: __import__('contextlib').nullcontext()
        eng2.check_order = lambda o: lim2.check_order(o)
        eng2._check_watch_epoch = lambda p: None
        eng2.reference_snapshot = lambda i: {}
        eng2.fees_for = lambda i, n: ['0', '0']
        eng2._trading_fx_band = lambda i, n: None
        eng2._expected_oi_market_id = lambda i: None
        def _ws_refresh(p, insts, lims):
            p['last_books'] = [bk_buy, bk_sell_101]
        eng2._ws_pair_books = _ws_refresh
        orig_co2 = lim2.check_order
        def _wrap_var_kw(order, *a, **kw):
            return orig_co2(order)
        with patch.object(lim2, 'check_order', _wrap_var_kw):
            with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
                eng2.check_release([o2a, o2b])
        self.assertIsNone(lim2._override_books)

        # R18 #3：乱序 bids、前导零量档与倒挂盘口在 validate_pair_books_sides / review / send_review / check_send_size 均统一报 invalid_book
        unsorted_sell = Book(bids=[['101.0', '10'], ['200.0', '10']], asks=[['201.0', '10']], received_at=NOW, exchange_at=NOW)
        zero_lead_sell = Book(bids=[['100.0', '0'], ['500.0', '10']], asks=[['501.0', '10']], received_at=NOW, exchange_at=NOW)
        crossed_sell = Book(bids=[['101.0', '10']], asks=[['100.0', '10']], received_at=NOW, exchange_at=NOW)
        good_buy = Book(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=NOW, exchange_at=NOW)
        for bad_bk in (unsorted_sell, zero_lead_sell, crossed_sell):
            with self.assertRaisesRegex(ValueError, 'invalid_book'):
                validate_pair_books_sides([good_buy, bad_bk])
            p_bad = dict(pair_sr, last_books=[good_buy.to_dict(), bad_bk.to_dict()])
            if bad_bk is not crossed_sell:
                with self.assertRaisesRegex(ValueError, 'invalid_book'):
                    policy_mod.review([inst_bn, inst_okx], [good_buy, bad_bk], ['0', '0'], funding_ok, ['10000000', '10000000'], NOW, baseline_bps='0', quantity='1')
                with self.assertRaisesRegex(ValueError, 'invalid_book'):
                    policy_mod.send_review(p_bad, [dict(ord_sr0, quantity='1', price='100.05'), dict(ord_sr1, quantity='1', price='100.95')], ['0', '0'], NOW)
            with self.assertRaisesRegex(ValueError, 'invalid_book'):
                eng2.check_send_size(p_bad, [o2a, o2b], [inst_bn, inst_okx], stage='release', now=NOW, available=dec('300'))

        # R18 #4：policy.review 跨币 USDC 单腿 150 USD 硬顶须包含 0.2% FX upper 缓冲（149.9 * 1.002 = 150.1998 > 150）
        b4_buy = Book(bids=[['148.4', '10']], asks=[['148.5', '10']], received_at=NOW, exchange_at=NOW)
        b4_sell = Book(bids=[['149.9', '10']], asks=[['150.0', '10']], received_at=NOW, exchange_at=NOW)
        with self.assertRaisesRegex(ValueError, 'final_size_above_max'):
            policy_mod.review(
                [inst_bn, inst_hl], [b4_buy, b4_sell], ['0', '0'], funding_ok,
                ['10000000', '10000000'], NOW, baseline_bps='0', quantity='1', fx_band=fx_band, fx_drift_buffer_bps='0',
            )

        # R18 #5：_release_funding 与 policy.review 均须拒绝 bool captured_at=True
        eng5 = Engine.__new__(Engine)
        eng5.phase3_mode = 0
        eng5.market = None
        eng5.clock = lambda: 1.0
        bad_bool_f = [
            {'history_ok': True, 'captured_at': True, 'next': 7200.0, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': 1.0, 'next': 7200.0, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        with self.assertRaisesRegex(ValueError, 'funding_unknown_or_near'):
            eng5._release_funding({'funding': bad_bool_f}, [inst_bn, inst_okx], SimpleNamespace(funding=lambda rows: None))
        with self.assertRaisesRegex(ValueError, 'funding_unknown_or_near'):
            policy_mod.review(
                [inst_bn, inst_okx],
                [Book(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=1.0, exchange_at=1.0),
                 Book(bids=[['101.0', '10']], asks=[['101.1', '10']], received_at=1.0, exchange_at=1.0)],
                ['0', '0'], bad_bool_f, ['10000000', '10000000'], 1.0, baseline_bps='0',
            )

        # R19 局部索引 O(1) 与重复/转义 state 拦截：确保两个局部索引精确命中且绝不漏报 CLOSED/SHADOW 重复 state 键
        from tools.crossex_exec.storage import _EXCLUDED_STATE_INDEXES
        s_idx = Store(Path(self.tmp.name) / 'r19_idx.db')
        self.addCleanup(s_idx.close)
        for (tbl, _), (idx_name, idx_where) in _EXCLUDED_STATE_INDEXES.items():
            plan_txt = ' '.join(
                str(r[-1]) for r in s_idx.db.execute(
                    f"EXPLAIN QUERY PLAN SELECT value FROM {tbl} INDEXED BY {idx_name} WHERE {idx_where}"
                ).fetchall()
            )
            self.assertIn(idx_name, plan_txt)
        lim_idx = HardLimits(s_idx, lambda: snap2, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: NOW)
        s_idx.db.execute(
            "INSERT INTO pairs VALUES ('p-dup-r19', ?)",
            ('{"id":"p-dup-r19","state":"CLOSED","state":"OPEN"}',),
        )
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            lim_idx._ensure_table_states_clean('pairs', ('CLOSED', 'SHADOW', 'SKIPPED'))
        s_idx.db.execute("DELETE FROM pairs WHERE id='p-dup-r19'")
        s_idx.db.execute(
            "INSERT INTO orders VALUES ('o-uni-r19', ?)",
            (r'{"cid":"o-uni-r19","state":"SHADOW","st\u0061te":"SENT"}',),
        )
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            lim_idx._ensure_table_states_clean('orders', ('SHADOW', 'UNSENT'))

    def test_r19_findings_1_to_2_regressions(self):
        """回归验证 R19 独立门禁审查全部 2 项发现彻底闭环（纯 stdlib，无 pytest 依赖）。"""
        from decimal import Decimal, ROUND_FLOOR, localcontext
        from types import SimpleNamespace
        from tools.fill_sim.core import Book, Market, Spec, dec
        from tools.crossex_exec import policy as policy_mod
        from tools.crossex_exec.engine import Engine
        from tools.crossex_exec.policy import Instrument
        from tools.crossex_exec.settings import SCHEMA as _SCHEMA

        NOW = 1796700000.0
        inst_bn = Instrument(Market('binance', 'future', 'ETHUSDT'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'BINANCE_FUTURE_ETHUSDT_USDT', '0.01')
        inst_okx = Instrument(Market('okx', 'future', 'ETH-USDT-SWAP'), Spec('ETH', 'USDT', '1', '0.001', '0.001', '5', max_qty='100'), 'OKX_FUTURE_ETHUSDT_USDT', '0.01')
        funding_ok = [
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': NOW, 'next': NOW + 3600, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        vals = {k: r['default'] for k, r in _SCHEMA.items()} | {
            'order_usd_max': 150, 'max_total_open_usd': 600,
            'min_excess_bps': 15, 'min_target_net_bps': 5, 'convergence_fraction': 0.5,
            'depth_fraction': 0.5, 'oi_fraction': 0.1, 'max_book_age_seconds': 2,
            'fx_drift_buffer_bps': 0,
        }

        # R19 #1：prec=3（默认 ROUND_HALF_EVEN 及 ROUND_FLOOR）下 check_send_size 不得绕过 send_size_changed 放行超量单
        eng = Engine.__new__(Engine)
        eng.limits = SimpleNamespace(leg=dec('150'))
        eng.clock = lambda: NOW
        eng.fees_for = lambda i, n: ['0', '0']
        eng._trading_fx_band = lambda i, n: None
        eng._expected_oi_market_id = lambda i: None
        pair1 = dict(
            id='p-r19-1', state='OPENING', entry_mode='taker',
            instruments=[inst_bn.dump(), inst_okx.dump()],
            last_books=[
                dict(bids=[['98.99', '10']], asks=[['99.00', '0.2'], ['99.15', '2.0']], received_at=NOW, exchange_at=NOW),
                dict(bids=[['99.50', '10']], asks=[['99.51', '10']], received_at=NOW, exchange_at=NOW),
            ],
            funding=funding_ok, baseline_at_open='35',
            config_at_open=dict(values=vals),
            sizing=dict(depth_band_bps='25'),
            open_interests=[
                dict(market_key=inst_bn.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
                dict(market_key=inst_okx.market.key, usd='10000000', at=NOW, unit='USD', unit_verified=True, source='test', evidence={}),
            ],
        )
        o1a = dict(pair_id='p-r19-1', cid='r19-o1a', leg=0, side='buy', quantity='1.0', price='99.20')
        o1b = dict(pair_id='p-r19-1', cid='r19-o1b', leg=1, side='sell', quantity='1.0', price='99.45')
        with localcontext() as ctx:
            ctx.prec = 3
            with self.assertRaisesRegex(ValueError, 'send_size_changed'):
                eng.check_send_size(pair1, [o1a, o1b], [inst_bn, inst_okx], stage='release', fees=['0', '0'], now=NOW, available=dec('300'))
        pair1b = dict(
            pair1, sizing=dict(depth_band_bps='3'),
            last_books=[
                dict(bids=[['98.99', '10']], asks=[['100.00', '1.0']], received_at=NOW, exchange_at=NOW),
                dict(bids=[['101.00', '10']], asks=[['101.01', '10']], received_at=NOW, exchange_at=NOW),
            ],
        )
        with localcontext() as ctx:
            ctx.prec = 3
            ctx.rounding = ROUND_FLOOR
            with self.assertRaisesRegex(ValueError, 'send_size_changed'):
                eng.check_send_size(
                    pair1b,
                    [dict(o1a, quantity='0.5004', price='100.05'), dict(o1b, quantity='0.5004', price='100.95')],
                    [inst_bn, inst_okx], stage='release', fees=['0', '0'], now=NOW, available=dec('300'),
                )

        # R19 #2：prec=3 过期盘口、bool 时间戳、以及 [None, None] 损坏盘口在 review 与 send_review 均严格报 ValueError
        pair2 = dict(
            id='p-r19-2', state='OPENING', instruments=[inst_bn.dump(), inst_okx.dump()],
            last_books=[
                dict(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=Decimal('1796699997.996'), exchange_at=Decimal('1796699997.996')),
                dict(bids=[['102.0', '10']], asks=[['102.1', '10']], received_at=Decimal('1796699997.996'), exchange_at=Decimal('1796699997.996')),
            ],
            funding=funding_ok, baseline_at_open='0', config_at_open=dict(values=vals),
        )
        o2a = dict(pair_id='p-r19-2', cid='r19-2a', leg=0, side='buy', quantity='0.5', price='100.05')
        o2b = dict(pair_id='p-r19-2', cid='r19-2b', leg=1, side='sell', quantity='0.5', price='101.95')
        with localcontext() as ctx:
            ctx.prec = 3
            with self.assertRaisesRegex(ValueError, 'send_book_stale'):
                policy_mod.send_review(pair2, [o2a, o2b], ['0', '0'], Decimal('1796700000'))
        f_t1 = [
            {'history_ok': True, 'captured_at': 1.0, 'next': 7200.0, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
            {'history_ok': True, 'captured_at': 1.0, 'next': 7200.0, 'rate': '0', 'max_abs_24h': '0', 'interval': 28800},
        ]
        bool_bks = [
            Book(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=True, exchange_at=True),
            Book(bids=[['102.0', '10']], asks=[['102.1', '10']], received_at=True, exchange_at=True),
        ]
        with self.assertRaisesRegex(ValueError, 'stale_book'):
            policy_mod.review([inst_bn, inst_okx], bool_bks, ['0', '0'], f_t1, ['10000000', '10000000'], 1.0, baseline_bps='0')
        with self.assertRaisesRegex(ValueError, 'send_book_stale'):
            policy_mod.send_review(dict(pair2, last_books=[b.to_dict() for b in bool_bks], funding=f_t1), [o2a, o2b], ['0', '0'], 1.0)
        with self.assertRaisesRegex(ValueError, 'stale_book'):
            policy_mod.review([inst_bn, inst_okx], [None, None], ['0', '0'], funding_ok, ['10000000', '10000000'], NOW, baseline_bps='0')
        with self.assertRaisesRegex(ValueError, 'send_book_stale'):
            policy_mod.send_review(dict(pair2, last_books=[None, None]), [o2a, o2b], ['0', '0'], NOW)


if __name__ == '__main__':
    unittest.main()

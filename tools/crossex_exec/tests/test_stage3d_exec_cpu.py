"""阶段 3D（WP-9A ~ WP-9F）专项与对抗单测：覆盖零假阴性数学边界、原子性、防篡改、SSL 契约与秒级回滚。"""
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal, localcontext
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import sqlite3
import ssl
import tempfile
import threading
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.fill_sim.network import Limiter, PublicClient
from tools.crossex_exec import (
    baseline as baseline_mod,
    baseline_cache as baseline_cache_mod,
    engine as engine_mod,
    external_accounting as ea_mod,
    limits as limits_mod,
    maker as maker_mod,
    market as market_mod,
    md_books as md_books_mod,
    policy as policy_mod,
    storage as storage_mod,
    trigger_bus as bus_mod,
    universe as universe_mod,
)
from tools.crossex_exec._parse import (
    FrozenDict,
    shared_public_ssl_context,
    stage3d_perf_fast_path_enabled,
)
from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.background import SnapshotCache
from tools.crossex_exec.baseline import Baseline, WINDOW_SECONDS, pair_key
from tools.crossex_exec.baseline_cache import WindowCache, arithmetic_context
from tools.crossex_exec.limits import HardLimits
from tools.crossex_exec.market import MarketData, _TrackedCatalogDict, _public_http_json
from tools.crossex_exec.md_books import MdBooks, _LazyBookView
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store, _ProofMap, _remember_window_proof
from tools.crossex_exec.trigger_bus import CandidateBus, _FloorExt
from tools.crossex_exec.universe import Universe
from tools.crossex_exec import _md_layout as L


NOW = 1_750_000_000.0


def _inst(venue, base='ETH', quote='USDT', *, tick='.0001', mult='1', category='crypto',
          price_grid_kind=None, sz_decimals=None):
    raw_sym = f'{base}{quote}' if venue != 'okx' else f'{base}-{quote}-SWAP'
    spec = Spec(base, quote, '1', '.001', '.0001', '10', '1', '10000')
    inst = policy_mod.Instrument(
        Market(venue, 'future', raw_sym),
        spec,
        f'{venue.upper()}_FUTURE_{base}_{quote}',
        tick,
        category=category,
        quantity_multiplier=mult,
    )
    if price_grid_kind is not None:
        inst = replace(inst, price_grid_kind=price_grid_kind)
    if sz_decimals is not None:
        inst = replace(inst, sz_decimals=sz_decimals)
    return inst


def _values(**overrides):
    vals = {k: rule['default'] for k, rule in SCHEMA.items()}
    vals.update(
        min_excess_bps=10,
        min_target_net_bps=5,
        convergence_fraction=0.5,
        maker_enabled=1,
        maker_hedge_buffer_bps=3,
        order_usd_max=15,
        maker_order_usd_max=15,
        max_total_open_usd=300,
    )
    vals.update(overrides)
    return vals


@contextmanager
def _local_http_server(handler_fn):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_GET(self):
            handler_fn(self)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    t = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    t.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2)


class Stage3DSwitchTests(unittest.TestCase):
    def test_switch_default_and_master_gate(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_STAGE3_PERF_FAST_PATH', None)
            os.environ.pop('CROSSEX_STAGE3D_PERF_FAST_PATH', None)
            self.assertTrue(stage3d_perf_fast_path_enabled())
        with patch.dict(os.environ, {'CROSSEX_STAGE3D_PERF_FAST_PATH': '0'}):
            self.assertFalse(stage3d_perf_fast_path_enabled())
        with patch.dict(os.environ, {'CROSSEX_STAGE3_PERF_FAST_PATH': '0',
                                     'CROSSEX_STAGE3D_PERF_FAST_PATH': '1'}):
            self.assertFalse(stage3d_perf_fast_path_enabled())


class WP9ALimitsAndUniverseTests(unittest.TestCase):
    def _make_limits_env(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        clock = [NOW]
        cache = SnapshotCache(clock=lambda: clock[0], store=store)
        snap = dict(
            captured_at=NOW,
            equities={'crossex': '500', 'bitget': '500'},
            margins=['10', '10'],
            positions={},
            notionals={},
            liabilities=[],
            external_fx={},
        )
        cache.publish(snap)
        lim = HardLimits(store, cache.read, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'}, clock=lambda: clock[0])
        return store, cache, lim, clock

    def test_exposure_readonly_1select_skips_read_snapshot_and_guards_precision_and_audit(self):
        store, cache, lim, clock = self._make_limits_env()
        snap, proof = cache.read_readonly_proof()
        orig_rs = Store.read_snapshot
        calls = [0]

        with patch.dict(os.environ, {'CROSSEX_STAGE3D_PERF_FAST_PATH': '1'}):
            # 首次冷调用进 read_snapshot 填充 _exposure_full_cache。
            self.assertEqual(lim.exposure_readonly(snap, _proof=proof), dec(0))
            # 检查热命中严格仅执行 1 条原子 SELECT 且零 PRAGMA query_only / BEGIN。
            sql_log = []
            store.db.set_trace_callback(sql_log.append)
            try:
                self.assertEqual(lim.exposure_readonly(snap, _proof=proof), dec(0))
                user_sql = [s for s in sql_log if not s.lstrip().startswith('--')]
                self.assertEqual(len(user_sql), 1, f'WP-9A 热命中应仅执行 1 条原子 SELECT，实测: {user_sql}')
                self.assertFalse(any('query_only' in s.lower() or 'begin' in s.lower() for s in sql_log))

                # Carbon [P0-4] 对抗：低精度 prec=2 上下文下，11.5s 陈旧快照必须仍抛 account_snapshot_stale！
                clock[0] = NOW + 11.5
                with localcontext() as ctx:
                    ctx.prec = 2
                    with self.assertRaisesRegex(ValueError, '^account_snapshot_stale$'):
                        lim.exposure_readonly(snap, _proof=proof)
                clock[0] = NOW + 1.0

                # Carbon [P1-2] 对抗：存在 _pending_audit_events 时必须穿透进入 read_snapshot 排空！
                sql_log.clear()
                store._pending_audit_events.append(([('AUDIT_TEST', {'k': 1}, None)], False))
                self.assertEqual(lim.exposure_readonly(snap, _proof=proof), dec(0))
                self.assertTrue(any('query_only' in s.lower() for s in sql_log))
                self.assertEqual(store._pending_audit_events, [])

                # 关开关 CROSSEX_STAGE3D_PERF_FAST_PATH=0 必回退原 read_snapshot 路径。
                sql_log.clear()
                with patch.dict(os.environ, {'CROSSEX_STAGE3D_PERF_FAST_PATH': '0'}):
                    self.assertEqual(lim.exposure_readonly(snap, _proof=proof), dec(0))
                self.assertTrue(any('query_only' in s.lower() for s in sql_log))
            finally:
                store.db.set_trace_callback(None)

        # hook read_snapshot 时必须回退调用被 hook 方法。
        def wrapped_rs(*a, **kw):
            calls[0] += 1
            return orig_rs(store, *a, **kw)
        with patch.object(store, 'read_snapshot', side_effect=wrapped_rs):
            self.assertEqual(lim.exposure_readonly(snap, _proof=proof), dec(0))
        self.assertEqual(calls[0], 1)

    def test_universe_check_identity_prices_reads_decisions_once_and_preserves_excluded(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        u = Universe(store, clock=lambda: NOW)
        legs = [_inst('binance', 'ETH'), _inst('bitget', 'ETH')]
        books = [Book([['100', '1']], [['100.1', '1']], NOW, NOW),
                 Book([['100', '1']], [['100.1', '1']], NOW, NOW)]
        with patch.object(u, '_decisions_ro', wraps=u._decisions_ro) as dec_spy:
            u.check_identity_prices(legs, books)
            self.assertEqual(dec_spy.call_count, 1)
        # 管理员拉黑后必须仍抛 excluded（绝不短路绕过）。
        u.exclude('ETH', True)
        with self.assertRaisesRegex(ValueError, '^excluded$'):
            u.check_identity_prices(legs, books)

    def test_indep_reject_key_token_deferred_and_sandwich_guard(self):
        """Carbon [P1-1]：post 未命中+P4A=1 时入口零 10 列 SQL；可缓存 funding 拒单懒查并通过三明治防并发写入污染；3D=0 回退预查。"""
        import test_round7 as fixtures
        import test_ws_books as wire
        from test_engine import oi_payloads
        from tools.crossex_exec.prewarm import Prewarmer
        from tools.crossex_exec.ws_books import WsBooks

        def _feed_ws(eng, books, *, mode=1):
            legs = list(eng.market.mapping.values())
            eng.phase3_env = str(mode)
            eng.phase3_mode = mode
            eng.market.clock = eng.clock
            hot = Prewarmer(eng.market, eng.accounts, legs)
            now_at = eng.clock()
            for inst, raw in zip(legs, oi_payloads(legs, now_at)):
                k = inst.market.key
                hot.current[k] = dict(rate='0', interval=28800, next=now_at + 10000, captured_at=now_at)
                hot.history[k] = (now_at, now_at + 1800, tuple((dec(now_at) - n * 28800, dec(0)) for n in reversed(range(5))))
                hot.oi[k] = raw
            eng.prewarmer = hot
            eng.ws_markets = {i.market.key: i for i in legs}
            eng.ws_books = ws = WsBooks(legs, shard_size=1)
            for inst, book in zip(legs, books):
                src = wire.feed_for(ws, inst)
                wire.deliver(src, wire.ack(src, src.wire.commands()[0]), at=now_at)
                wire.deliver(src, wire.snapshot(inst, int(now_at * 1000), book.bids, book.asks), at=now_at)
            return ws

        def _make_live_case():
            case = fixtures.EngineAdmissionTests()
            case.setUp()
            self.addCleanup(case.doCleanups)
            case.trigger()
            eng = case.engine
            legs = list(case.market.mapping.values())
            books = case.market.books(legs)
            for b in books:
                b.asks = [[str(dec(b.bids[0][0]) + dec('.01')), '10']]
            with patch('time.time', side_effect=eng.clock):
                ws = _feed_ws(eng, books, mode=1)
                cand = ws.bus.pop()
                self.assertIsNotNone(cand)
                state = eng._require_pair_baseline(legs[0].base, legs)
                self.assertTrue(state['ready'] and not state['blocked'])
            eng.phase3_mode, eng.phase3_env = 3, '3'
            return case, eng, legs, cand

        # 场景 1：3D=1 且发生不可缓存 preflight 拒单（oi_missing）-> 入口完全跳过 10 列 SQL！
        case1, eng1, legs1, cand1 = _make_live_case()
        eng1.prewarmer.oi.pop(legs1[1].market.key)
        sql1 = []
        eng1.store.db.set_trace_callback(sql1.append)
        try:
            with patch.dict(os.environ, {'CROSSEX_OPTW_REJECT_PREFLIGHT': '1',
                                         'CROSSEX_OPTW_P4B_FAST_PATH': '1',
                                         'CROSSEX_STAGE3D_PERF_FAST_PATH': '1'}):
                eng1.ingest_ws(cand1)
        finally:
            eng1.store.db.set_trace_callback(None)
        self.assertEqual(eng1.ws_counts['oi_missing'], 1)
        self.assertEqual(sum('baseline_state_revision' in s for s in sql1), 0,
                         'WP-9A 3D=1 时非缓存拒单不应执行 indep_reject_key_token 10 列 SQL')

        # 场景 2：3D=0 回退 -> 同样 oi_missing 时入口立即执行 10 列 SQL。
        case2, eng2, legs2, cand2 = _make_live_case()
        eng2.prewarmer.oi.pop(legs2[1].market.key)
        sql2 = []
        eng2.store.db.set_trace_callback(sql2.append)
        try:
            with patch.dict(os.environ, {'CROSSEX_OPTW_REJECT_PREFLIGHT': '1',
                                         'CROSSEX_OPTW_P4B_FAST_PATH': '1',
                                         'CROSSEX_STAGE3D_PERF_FAST_PATH': '0'}):
                eng2.ingest_ws(cand2)
        finally:
            eng2.store.db.set_trace_callback(None)
        self.assertGreaterEqual(sum('baseline_state_revision' in s for s in sql2), 1)

        # 场景 3：3D=1 + 可缓存 funding_diff 拒单 -> 异常块懒查 1 次并通过三明治写入 _ws_post_gate_funding_reject。
        case3, eng3, legs3, cand3 = _make_live_case()
        eng3.prewarmer.current[legs3[1].market.key]['rate'] = '.02'
        sql3 = []
        eng3.store.db.set_trace_callback(sql3.append)
        try:
            with patch.dict(os.environ, {'CROSSEX_OPTW_REJECT_PREFLIGHT': '1',
                                         'CROSSEX_OPTW_P4B_FAST_PATH': '1',
                                         'CROSSEX_STAGE3D_PERF_FAST_PATH': '1'}):
                eng3.ingest_ws(cand3)
        finally:
            eng3.store.db.set_trace_callback(None)
        self.assertEqual(eng3.ws_counts['funding_diff'], 1)
        self.assertEqual(sum('baseline_state_revision' in s for s in sql3), 1)
        self.assertIn((cand3.buy_key, cand3.sell_key), eng3._ws_post_gate_funding_reject)

        # 场景 4：三明治防并发写入对抗 —— 在异常块懒查 10 列 SQL 时由外部连接并发写入 DB，
        # 触发第二次 _mutation_sample != pre_tok -> 必须放弃写入 _ws_post_gate_funding_reject！
        case4, eng4, legs4, cand4 = _make_live_case()
        eng4.prewarmer.current[legs4[1].market.key]['rate'] = '.02'
        injected = [False]
        race_errs = []

        def race_trace(stmt):
            if not injected[0] and 'baseline_state_revision' in stmt:
                injected[0] = True
                try:
                    ext_conn = sqlite3.connect(str(eng4.store._path), timeout=5.0)
                    try:
                        ext_conn.execute(
                            "INSERT OR REPLACE INTO meta(key, value) VALUES('race_probe', '\"1\"')"
                        )
                        ext_conn.commit()
                    finally:
                        ext_conn.close()
                except Exception as exc:
                    race_errs.append(exc)

        eng4.store.db.set_trace_callback(race_trace)
        try:
            with patch.dict(os.environ, {'CROSSEX_OPTW_REJECT_PREFLIGHT': '1',
                                         'CROSSEX_OPTW_P4B_FAST_PATH': '1',
                                         'CROSSEX_STAGE3D_PERF_FAST_PATH': '1'}):
                eng4.ingest_ws(cand4)
        finally:
            eng4.store.db.set_trace_callback(None)
        self.assertEqual(race_errs, [])
        self.assertTrue(injected[0])
        self.assertNotIn((cand4.buy_key, cand4.sell_key), eng4._ws_post_gate_funding_reject,
                         '懒查期间发生并发 DB 写入时必须丢弃 post 缓存写入！')

    def test_mutation_token_detects_attached_public_db_writes(self):
        """红队 [P1-1]：Store.mutation_token() 必须感知 ATTACH 库的跨连接写入，避免三明治盲区。"""
        with tempfile.TemporaryDirectory() as td:
            main_path = Path(td) / 'main.db'
            pub_path = Path(td) / 'public.db'
            ext = sqlite3.connect(str(pub_path))
            ext.execute("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT)")
            ext.execute("INSERT INTO kv VALUES('a', '1')")
            ext.commit()
            store = Store(main_path)
            try:
                tok_single = store.mutation_token()
                self.assertEqual(len(tok_single), 3)
                store.db.execute(f"ATTACH DATABASE '{pub_path.as_posix()}' AS public")
                tok_before = store.mutation_token()
                self.assertEqual(len(tok_before), 4)
                # 外部连接仅写 ATTACH public 库（main 库完全未动）-> mutation_token 必须立即变化！
                ext.execute("UPDATE kv SET v='2' WHERE k='a'")
                ext.commit()
                tok_after = store.mutation_token()
                self.assertNotEqual(tok_before, tok_after, 'ATTACH 库外部写入未触发 Store.mutation_token() 变更！')
            finally:
                store.close()
                ext.close()


class WP9BZeroFalseNegativeTests(unittest.TestCase):
    def test_carbon_p0_2_counterexample_no_1_over_frac_amplification(self):
        """Carbon [P0-2] 精确反例：frac=0.5, min=2, target=10, buf=4 => 门槛 ~24.01 bps 而非错误 28 bps。"""
        legs = [_inst('binance', 'ETH'), _inst('bitget', 'ETH')]
        vals = _values(min_excess_bps=2, min_target_net_bps=10, convergence_fraction=0.5,
                       maker_enabled=1, maker_hedge_buffer_bps=4)
        split = engine_mod._floor_levels_split(legs, vals, NOW, dec(0), None)
        self.assertIsNotNone(split)
        e0, e1, e2, _ = split
        # Taker: req = max(2, 10/0.5) = 20 bps -> 0.0020
        self.assertAlmostEqual(e0 * 10000, 20.0, places=3)
        # M0: (0 + 20 + 4) / (10000 - 4) * 10000 ≈ 24.0096 bps（严禁是 28 bps！）
        self.assertLess(e1 * 10000, 24.02)
        self.assertGreater(e1 * 10000, 23.99)
        # M1: ((1 + 0.0020) * (1 + 0.0004) - 1) * 10000 = 24.008 bps
        self.assertLess(e2 * 10000, 24.02)
        self.assertGreater(e2 * 10000, 23.99)

        # 验证 b1 = 24.5 bps 真实通过 maker.quote_maker 且通过总线！
        books = [Book([['100.0000', '10']], [['100.0010', '10']], NOW, NOW),
                 Book([['100.2450', '10']], [['100.2460', '10']], NOW, NOW)]
        funding = [dict(rate='0', history_ok=True, captured_at=NOW, interval=28800,
                        next=NOW + 3600, max_abs_24h='0') for _ in legs]
        oi = [dict(usd=30000, at=NOW, unit_verified=True, market_key=i.market.key) for i in legs]
        q = maker_mod.quote_maker(legs, books, ['0', '0'], {legs[0].market.key: '0'},
                                  funding, [2_000_000, 2_000_000], dec(0), vals, 300, 15, oi, NOW)
        self.assertEqual(q['maker_leg'], 0)
        bus = CandidateBus(enter_bps=0.5, exit_bps=0.0)
        pair = (legs[0].market.key, legs[1].market.key)
        bus.compile(legs, lambda *a, **kw: (books, SimpleNamespace(epochs=(1, 1), revisions=(1, 1), received_at=(NOW, NOW))))
        ext = _FloorExt(e0, e1, e2)
        bus.set_pair_floors({pair: (0.0019, NOW + 15.0, False, None, ext)}, now=NOW)
        bus.update(pair[0], NOW, bus._reader, NOW)
        self.assertIsNotNone(bus.pop(NOW), '24.5 bps 合格 Maker 单严禁被总线误杀')

    def test_split_floor_zero_false_negative_grid(self):
        """遍历 baseline / frac / buffer 网格对拍真实 policy.review 与 maker.quote_maker，严格 0 假阴性。"""
        legs = [_inst('binance', 'ETH'), _inst('bitget', 'ETH')]
        pair = (legs[0].market.key, legs[1].market.key)
        t_snaps = {pair[0]: FeeSnapshot('.00035', NOW), pair[1]: FeeSnapshot('.0006', NOW)}
        m_snaps = {pair[0]: FeeSnapshot('.00014', NOW), pair[1]: FeeSnapshot('.0002', NOW)}
        fees = ['.00035', '.0006']
        funding = [dict(rate='0', history_ok=True, captured_at=NOW, interval=28800,
                        next=NOW + 3600, max_abs_24h='0') for _ in legs]
        oi = [dict(usd=30000, at=NOW, unit_verified=True, market_key=k) for k in pair]
        passed = [0, 0, 0]
        for frac in (0.5, 0.7):
            for buf in (1, 3, 6):
                vals = _values(min_excess_bps=8, min_target_net_bps=5, convergence_fraction=frac,
                               maker_enabled=1, maker_hedge_buffer_bps=buf)
                for base_bps in (-120, 0, 120):
                    bps = dec(base_bps)
                    e0, e1, e2, _ = engine_mod._floor_levels_split(legs, vals, NOW, bps, (t_snaps, m_snaps))
                    for offset in (22, 26, 30, 35, 42, 50, 60):
                        sell_bid = dec('100') * (1 + (bps + offset) / 10000)
                        books = [
                            Book([['99.9990', '10']], [['100.0000', '10']], NOW, NOW),
                            Book([[str(sell_bid), '10']], [[str(sell_bid + dec('.0010')), '10']], NOW, NOW),
                        ]
                        b0 = float(sell_bid / dec('100.0000') - 1)
                        b1 = float(sell_bid / dec('99.9990') - 1)
                        b2 = float((sell_bid + dec('.0010')) / dec('100.0000') - 1)
                        # Route 0: Taker
                        try:
                            policy_mod.review(legs, books, fees, funding, [2_000_000, 2_000_000], NOW,
                                              baseline_bps=bps, quantity='.12', min_excess_bps=8,
                                              min_target_net_bps=5, convergence_fraction=frac, limit_guard_mode='off')
                        except ValueError:
                            pass
                        else:
                            passed[0] += 1
                            self.assertGreaterEqual(b0, e0, (frac, buf, base_bps, offset))
                        # Route 1 & 2: Maker
                        for leg_idx, b_leg, e_leg in ((0, b1, e1), (1, b2, e2)):
                            try:
                                maker_mod.quote_maker(legs, books, fees, {pair[leg_idx]: m_snaps[pair[leg_idx]].rate},
                                                      funding, [2_000_000, 2_000_000], bps, vals, 300, 15, oi, NOW)
                            except ValueError:
                                pass
                            else:
                                passed[leg_idx + 1] += 1
                                self.assertGreaterEqual(b_leg, e_leg, (leg_idx, frac, buf, base_bps, offset))
        self.assertTrue(all(p > 0 for p in passed), passed)

    def test_10m_floor_hard_block_persistent_interval_and_debounce_safety(self):
        """验证 10m hot_short_window（含 hi<len fail-open、-1e-5s、hard_blocked 禁 math.inf）、持续区间清 _crossings 防 debounce 吞单及过期 relaxed。"""
        cache = WindowCache()
        key = 'ETH|binance|bitget'
        ctx = arithmetic_context()
        # 20 个 10m 样本（每 30s 一个），中位数 15 bps，v_16 = 15 bps。
        stamps = [NOW - 570 + i * 30 for i in range(20)]
        vals_str = ['15'] * 20
        stats = dict(baseline_bps='0', mad_bps='0', count=20, first_at=stamps[0], latest_at=stamps[-1])
        cache.pin_hot_keys([key])
        cache.put_columns(key, NOW - WINDOW_SECONDS, NOW, (20, 0, None), stamps, vals_str, stats, no_future=True)
        info = cache.hot_short_window(key, False, NOW, context=ctx)
        self.assertIsNotNone(info)
        b10m, v16, valid_10m, rev = info
        self.assertEqual(b10m, dec('15'))
        self.assertEqual(v16, dec('15'))
        self.assertAlmostEqual(valid_10m, min(stamps[0] + 600.0, stamps[-1] + 60.0) - 1e-5, places=6)

        # Carbon [P0-3]：若存在未来样本（now < stamps[-1] 导致 hi < len(stamps)），必须 fail-open 返回 None！
        self.assertIsNone(cache.hot_short_window(key, False, NOW - 10.0, context=ctx))

        # 持续区间防 debounce 吞单（Carbon [P1-3]）：
        legs = [_inst('binance', 'ETH'), _inst('bitget', 'ETH')]
        pair = (legs[0].market.key, legs[1].market.key)
        cur_books = [None]
        epoch = [1]

        def reader(*a, **kw):
            return cur_books[0], SimpleNamespace(epochs=(epoch[0], epoch[0]), revisions=(1, 1), received_at=(NOW, NOW))

        bus = CandidateBus(enter_bps=5.0, exit_bps=3.0, debounce_bps=0.5)
        bus.set_allowed_edges([pair])
        bus.compile(legs, reader)
        # 持续区间 (5 bps, 25 bps) -> 比率 (0.0005, 0.0025)，地板 e0=0.0005
        ext = _FloorExt(0.0005, 0.0005, 0.0005, hard_blocked=False, p_lo=0.0005, p_hi=0.0025)
        bus.set_pair_floors({pair: (0.0005, NOW + 20.0, False, None, ext)}, now=NOW)

        # t1: 冲破上界 28.0 bps -> 入队并记入 _crossings
        cur_books[0] = [Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
                        Book([['100.280', '10']], [['100.281', '10']], NOW, NOW)]
        bus.update(pair[0], NOW, reader, NOW, depth_changed=False)
        self.assertIsNotNone(bus.pop(NOW))
        self.assertIn(pair, bus._crossings)

        # t2: 回落至 20.0 bps（落入持续区间 (5, 25)）-> 必须原子清 _crossings！
        cur_books[0] = [Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
                        Book([['100.200', '10']], [['100.201', '10']], NOW, NOW)]
        bus.update(pair[0], NOW, reader, NOW, depth_changed=False)
        self.assertIsNone(bus.pop(NOW))
        self.assertNotIn(pair, bus._crossings)

        # t3: 再次突破至 28.2 bps（仅差 0.2 bps < 0.5 bps debounce！）-> 必须入队绝不吞单！
        cur_books[0] = [Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
                        Book([['100.282', '10']], [['100.283', '10']], NOW, NOW)]
        bus.update(pair[0], NOW, reader, NOW, depth_changed=False)
        self.assertIsNotNone(bus.pop(NOW), '持续区间回落后再次突破被 debounce 吞单！')

        # 持续区间解除 / hard_blocked 解除 -> 静默盘口经 relaxed 立即唤醒！
        cur_books[0] = [Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
                        Book([['100.200', '10']], [['100.201', '10']], NOW, NOW)]
        hb_ext = _FloorExt(0.0005, 0.0005, 0.0005, hard_blocked=True)
        bus.set_pair_floors({pair: (0.0005, NOW + 20.0, False, None, hb_ext)}, now=NOW)
        self.assertTrue(math.isfinite(bus._pair_floors[pair][0]))  # 绝非 math.inf！
        bus.update(pair[0], NOW, reader, NOW)
        self.assertIsNone(bus.pop(NOW))
        # 解除 hard_blocked -> 无新帧到达，经 relaxed 立即入队！
        bus.set_pair_floors({pair: (0.0005, NOW + 20.0, False, None)}, read_books=reader, now=NOW)
        self.assertIsNotNone(bus.pop(NOW), 'hard_blocked 解除后静默盘口未触发 relaxed 重评！')

        # 3-腿迟滞：b2 合法越线后停在 [e2-hyst, e0-hyst) 之间绝不误删 _crossings。
        split_ext = _FloorExt(0.0030, 0.0025, 0.0015)
        bus.set_pair_floors({pair: (0.0010, NOW + 20.0, False, None, split_ext)}, now=NOW)
        cur_books[0] = [Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
                        Book([['100.14', '10']], [['100.17', '10']], NOW, NOW)]  # b0=14bps<30, b2=17bps>=15
        bus.update(pair[0], NOW, reader, NOW)
        self.assertIsNotNone(bus.pop(NOW))
        self.assertIn(pair, bus._crossings)
        # b2 回落至 14 bps（>= e2-hyst = 13 bps，但 < e0-hyst = 28 bps）-> 保留 _crossings！
        cur_books[0] = [Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
                        Book([['100.13', '10']], [['100.14', '10']], NOW, NOW)]
        bus.update(pair[0], NOW, reader, NOW)
        self.assertIn(pair, bus._crossings)

    def test_coarse_tick_dynamic_env_and_non_sentinel_safety(self):
        """Carbon [P1-4]：动态环境变量切换、动态格点豁免、默认关闭时不误套 Sentinel 15 bps。"""
        legs = [_inst('binance', 'LOW', tick='0.001'), _inst('bitget', 'LOW', tick='0.001')]
        pair = (legs[0].market.key, legs[1].market.key)
        # bid = 0.25 -> tick/bid = 0.001/0.25 = 40 bps
        books = [Book([['0.250', '100']], [['0.251', '100']], NOW, NOW),
                 Book([['0.260', '100']], [['0.261', '100']], NOW, NOW)]
        reader = lambda *a, **kw: (books, SimpleNamespace(epochs=(1, 1), revisions=(1, 1), received_at=(NOW, NOW)))
        bus = CandidateBus(enter_bps=5.0, exit_bps=0.0)
        bus.compile(legs, reader)

        # 未设 CROSSEX_MAX_OPEN_TICK_BPS 时绝不按 15 bps 拦截！
        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': ''}):
            bus.update(pair[0], NOW, reader, NOW)
            self.assertIsNotNone(bus.pop(NOW))
        bus.clear_key(pair[0])

        # 设为 20 bps -> 40 bps > 20 bps 被拦截。
        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': '20'}):
            g_before = bus._global_relax_gen
            bus.update(pair[0], NOW, reader, NOW)
            self.assertIsNone(bus.pop(NOW))
        # 动态放宽为 50 bps -> 递增 _global_relax_gen 并立即放行！
        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': '50'}):
            bus.update(pair[0], NOW, reader, NOW)
            self.assertGreater(bus._global_relax_gen, g_before)
            self.assertIsNotNone(bus.pop(NOW))

    def test_redteam_p0_1_dynamic_grid_joint_projection_zero_false_negative(self):
        """红队 [P0-1] 精确反例：联合动态格点 tick=0.25, sz_decimals=2, bid=1000.4 必须三路径 100% 放行。"""
        legs = [
            _inst('binance', 'ETH', tick='0.25', price_grid_kind='hyperliquid', sz_decimals=2),
            _inst('bitget', 'ETH', tick='0.01'),
        ]
        pair = (legs[0].market.key, legs[1].market.key)
        vals = _values(min_excess_bps=2, min_target_net_bps=5, convergence_fraction=0.5,
                       maker_enabled=1, maker_hedge_buffer_bps=3,
                       order_usd_max=50, maker_order_usd_max=50)
        split = engine_mod._floor_levels_split(legs, vals, NOW, dec(0), None)
        self.assertIsNotNone(split)
        e0, e1, e2, _ = split
        books = [
            Book([['1000.4', '10']], [['1000.6', '10']], NOW, NOW),
            Book([['1001.45', '10']], [['1001.55', '10']], NOW, NOW),
        ]
        funding = [dict(rate='0', history_ok=True, captured_at=NOW, interval=28800,
                        next=NOW + 3600, max_abs_24h='0') for _ in legs]
        oi = [dict(usd=30000, at=NOW, unit_verified=True, market_key=i.market.key) for i in legs]
        q = maker_mod.quote_maker(legs, books, ['0', '0'], {pair[0]: '0'},
                                  funding, [2_000_000, 2_000_000], dec(0), vals, 300, 50, oi, NOW)
        self.assertEqual(q['maker_leg'], 0)
        self.assertEqual(dec(q['maker_price']), dec('1000.0'))

        tok = SimpleNamespace(epochs=(1, 1), revisions=(1, 1), received_at=(NOW, NOW))
        reader = lambda *a, **kw: (books, tok)
        ext = _FloorExt(e0, e1, e2)
        for mode in ('slow', 'fast', 'batch'):
            with self.subTest(mode=mode):
                bus = CandidateBus(enter_bps=0.5, exit_bps=0.0)
                bus.set_allowed_edges([pair])
                bus.compile(legs, reader)
                bus.set_pair_floors({pair: (e0, NOW + 20.0, False, None, ext)}, now=NOW)
                fast_snap = {
                    pair[0]: (legs[0], books[0], 1, 1, NOW * 1000),
                    pair[1]: (legs[1], books[1], 1, 1, NOW * 1000),
                }
                if mode == 'slow':
                    bus.update(pair[0], NOW, reader, NOW)
                elif mode == 'fast':
                    bus.update(pair[0], NOW, reader, NOW, fast_snap=fast_snap,
                               token_factory=lambda *a: tok)
                else:
                    bus.update_batch([(pair[0], NOW, NOW, False, True)], reader, fast_snap,
                                     lambda *a: tok)
                self.assertIsNotNone(bus.pop(NOW), f'动态格点合规 Maker 单在 {mode} 路径被误杀！')

    def test_redteam_p1_2_tightened_floor_clears_crossings_and_hard_blocked_pending(self):
        """红队 [P1-2]：地板变严（持续区间扩大/hard_blocked）必须清理残留 _crossings 与 _pending，绝不 debounce 吞单或吐出被禁候选。"""
        legs = [_inst('binance', 'ETH'), _inst('bitget', 'ETH')]
        pair = (legs[0].market.key, legs[1].market.key)
        cur_books = [None]
        reader = lambda *a, **kw: (cur_books[0], SimpleNamespace(epochs=(1, 1), revisions=(1, 1), received_at=(NOW, NOW)))

        for use_patch in (False, True):
            with self.subTest(use_patch=use_patch):
                bus = CandidateBus(enter_bps=5.0, exit_bps=3.0, debounce_bps=0.5)
                bus.set_allowed_edges([pair])
                bus.compile(legs, reader)
                apply_floor = (lambda m: bus.patch_pair_floors(m, now=NOW)) if use_patch else (lambda m: bus.set_pair_floors(m, now=NOW))

                # t1: 持续区间 (5, 25) bps，盘口 28.0 bps 突破并 pop，_crossings 记为 28.0 bps
                apply_floor({pair: (0.0005, NOW + 20.0, False, None,
                                    _FloorExt(0.0005, 0.0005, 0.0005, False, 0.0005, 0.0025))})
                cur_books[0] = [Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
                                Book([['100.280', '10']], [['100.281', '10']], NOW, NOW)]
                bus.update(pair[0], NOW, reader, NOW, depth_changed=False)
                self.assertIsNotNone(bus.pop(NOW))
                self.assertIn(pair, bus._crossings)

                # t2: 盘口静默，持续区间扩大（变严）至 (5, 28.1) bps -> 必须原子清除残留 _crossings！
                apply_floor({pair: (0.0005, NOW + 20.0, False, None,
                                    _FloorExt(0.0005, 0.0005, 0.0005, False, 0.0005, 0.00281))})
                self.assertNotIn(pair, bus._crossings)

                # t3: 盘口小幅跳至 28.3 bps（相对 28.0 仅 +0.3 bps < 0.5 bps debounce）-> 必须入队绝不吞单！
                cur_books[0] = [Book([['99.99', '10']], [['100.00', '10']], NOW, NOW),
                                Book([['100.283', '10']], [['100.284', '10']], NOW, NOW)]
                bus.update(pair[0], NOW, reader, NOW, depth_changed=False)
                # 暂不 pop（留在 _pending），紧接着设为 hard_blocked=True -> pop() 必须返回 None！
                self.assertIn(pair, bus._pending)
                apply_floor({pair: (0.0005, NOW + 20.0, False, None,
                                    _FloorExt(0.0005, 0.0005, 0.0005, hard_blocked=True))})
                self.assertIsNone(bus.pop(NOW), 'hard_blocked=True 后残留 _pending 旧候选仍被吐出！')

    def test_redteam_p2_2_maker_disabled_does_not_shorten_taker_expiry(self):
        """红队 [P2-2]：maker_enabled=0 时 _floor_levels_split 不应使用 maker_snaps 缩短纯 Taker 地板 expiry。"""
        legs = [_inst('binance', 'ETH'), _inst('bitget', 'ETH')]
        pair = (legs[0].market.key, legs[1].market.key)
        t_snaps = {pair[0]: FeeSnapshot('.0004', NOW - 10), pair[1]: FeeSnapshot('.0005', NOW - 10)}
        m_snaps = {pair[0]: FeeSnapshot('.0001', NOW - 3500), pair[1]: FeeSnapshot('.0001', NOW - 3500)}
        vals = _values(maker_enabled=0)
        split = engine_mod._floor_levels_split(legs, vals, NOW, dec(0), (t_snaps, m_snaps))
        self.assertIsNotNone(split)
        self.assertEqual(split[3], NOW - 10 + 3600)


class WP9CCatalogAndExternalAccountingTests(unittest.TestCase):
    def test_tracked_catalog_dict_and_expected_cex_decisions_invalidation(self):
        """Carbon [P0-5]：_TrackedCatalogDict 原地变异递增 _gen，且 universe.classify 动态拉黑立即失效 _optw3_expected_cex_venues 缓存。"""
        d = _TrackedCatalogDict({'a': 1})
        self.assertIsInstance(d, dict)
        self.assertEqual(d._gen, 0)
        d['b'] = 2
        self.assertEqual(d._gen, 1)
        d.update({'c': 3})
        self.assertEqual(d._gen, 2)
        d.pop('c')
        self.assertEqual(d._gen, 3)
        d.setdefault('z', 9)
        self.assertEqual(d._gen, 4)
        d |= {'w': 8}
        self.assertEqual(d._gen, 5)
        del d['w']
        self.assertEqual(d._gen, 6)
        d.clear()
        self.assertEqual(d._gen, 7)

        # 构造全 6 所活跃目录，验证缓存命中及 universe.classify 拉黑立即失效！
        store = Store(':memory:')
        self.addCleanup(store.close)
        all_ex = sorted(baseline_mod.BATCH_URLS)
        mapping = _TrackedCatalogDict()
        for ex in all_ex:
            # 每所放一个 BTCUSDT（确保 6 所目录健康）
            btc = _inst(ex, 'BTC')
            mapping[btc.market.key] = btc
        # 目标币 RARE 仅上线前 3 所
        rare_legs = [_inst(ex, 'RARE') for ex in all_ex[:3]]
        for inst in rare_legs:
            mapping[inst.market.key] = inst
        # 持久化 mapping 供 universe.classify 校验
        store.set_meta('mapping', dict(at=NOW, errors={}, instruments={k: v.dump() for k, v in mapping.items()}))
        market = SimpleNamespace(
            mapping=mapping,
            catalog_errors={},
            _last_quote_exchanges=frozenset(all_ex),
            _last_quote_observations={},
            _mapping_lock=threading.Lock(),
        )
        eng = engine_mod.Engine(store, market, SimpleNamespace(cross=None, bitget=None), clock=lambda: NOW)
        self.addCleanup(eng.close)
        confirmed = MappingProxyType({})
        res1 = eng._optw3_expected_cex_venues('RARE', rare_legs[:2], confirmed)
        self.assertEqual(res1, frozenset(all_ex[:3]))
        # 第 2 次命中缓存
        with patch.object(eng, '_optw3_expected_cex_index', wraps=eng._optw3_expected_cex_index) as idx_spy:
            res2 = eng._optw3_expected_cex_venues('RARE', rare_legs[:2], confirmed)
            self.assertEqual(res2, frozenset(all_ex[:3]))
            self.assertEqual(idx_spy.call_count, 1)

        # 管理员拉黑 RARE 为 commodity（market.mapping 与 confirmed 零变动！）-> 必须立即失效返回 None！
        eng.universe.classify('RARE', dict(category='commodity', underlying_market=None,
                                           markets=[rare_legs[0].market.key]))
        res3 = eng._optw3_expected_cex_venues('RARE', rare_legs[:2], confirmed)
        self.assertIsNone(res3, '动态拉黑后 _optw3_expected_cex_venues 仍命中旧缓存！')

        # 验证 _optw3_unique_peers_for_base 缓存命中 + 原地修改立即失效。
        peers1 = eng._optw3_unique_peers_for_base('RARE', all_ex, confirmed, mapping)
        self.assertEqual(set(peers1), set(all_ex[:3]))
        extra = _inst(all_ex[3], 'RARE')
        mapping[extra.market.key] = extra
        peers2 = eng._optw3_unique_peers_for_base('RARE', all_ex, confirmed, mapping)
        self.assertEqual(set(peers2), set(all_ex[:4]))

    def test_external_accounting_order_cache_invalidation_and_dec_ctx(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        inst = _inst('binance', 'ETH')
        order = dict(
            cid='o1', pair_id='p1', leg=0, side='buy', position_side='long',
            reduce_only=False, state='TERMINAL', quantity='1', price='100',
            filled='1', vwap='100', fee='0.05', fill_ms=int(NOW * 1000),
            created_at=NOW, instrument=inst.dump(),
        )
        store.save_order(order)
        activity = dict(
            complete=True,
            from_ms=int((NOW - 86400) * 1000),
            to_ms=int((NOW + 60) * 1000),
            crossex_book=[dict(id='cb1', symbol=inst.symbol, exchange_type='CROSSEX',
                               business_type='FUTURE', coin='USDT', statement_type='TRADING_FEE',
                               change='-0.05', create_time=int(NOW * 1000))],
            bitget_book=[],
        )
        with patch.object(ea_mod, 'replay_pair_cashflows', wraps=ea_mod.replay_pair_cashflows) as spy:
            # 注意：补丁会触发 unhooked 检查降级，先在不 patch 时验证缓存写入，再直接核对 _EXT_ACCOUNTING_ORDER_CACHE。
            pass
        f1 = ea_mod.program_activity(store, activity, NOW)
        self.assertEqual(f1, dec(0))
        self.assertIn(store, ea_mod._EXT_ACCOUNTING_ORDER_CACHE)
        first_ver = ea_mod._EXT_ACCOUNTING_ORDER_CACHE[store][0]
        # 第二次命中同一版本缓存
        f2 = ea_mod.program_activity(store, activity, NOW)
        self.assertEqual(f2, dec(0))
        self.assertEqual(ea_mod._EXT_ACCOUNTING_ORDER_CACHE[store][0], first_ver)
        # 新增未完成订单立即失效并抛 program_accounting_pending（不污染缓存）。
        store.save_order(dict(order, cid='o2', state='ACK', accounting_pending=True))
        with self.assertRaisesRegex(ValueError, '^program_accounting_pending$'):
            ea_mod.program_activity(store, activity, NOW)

    def test_dual_maker_leg_shared_peer_ctx_isolates_decision_keys(self):
        """Carbon [P1-5]：双 Maker 腿共享只读采集键，绝不泄漏 chosen_path/reference_variant/outlier_exchange 致第二腿误杀。"""
        store = Store(':memory:')
        self.addCleanup(store.close)
        legs = [_inst('binance', 'ETH'), _inst('bitget', 'ETH')]
        eng = engine_mod.Engine(store, SimpleNamespace(mapping=_TrackedCatalogDict()), SimpleNamespace(cross=None, bitget=None), clock=lambda: NOW)
        self.addCleanup(eng.close)
        books = [Book([['100', '10']], [['100.01', '10']], NOW, NOW),
                 Book([['100.30', '10']], [['100.31', '10']], NOW, NOW)]
        cands = (
            dict(maker_leg=0, excess_bps='20', target_net_bps='10', hedge_depth_mult='6',
                 hedge_depth_usd='100', quantity='0.1', sizing=dict(oi_legs_used=(0, 1))),
            dict(maker_leg=1, excess_bps='22', target_net_bps='11', hedge_depth_mult='6',
                 hedge_depth_usd='100', quantity='0.1', sizing=dict(oi_legs_used=(0, 1))),
        )
        seen_caches = []

        def fake_check_outlier(limits, instruments, bks, ref, excess_bps, now, **kw):
            sc = kw['_sync_cache']
            seen_caches.append(dict(sc))
            if len(seen_caches) == 1:
                sc['sync_ctx'] = {'peer_mids': {'okx': dec('100')}}
                sc['chosen_path'] = 'native'
                sc['reference_variant'] = 'full'
                sc['outlier_exchange'] = 'binance'
                raise engine_mod.AdmissionError('not_single_venue_outlier')
            # 第二腿必须看到 sync_ctx，且绝不可看到第一腿的 chosen_path/reference_variant/outlier_exchange！
            self.assertIn('sync_ctx', sc)
            self.assertNotIn('chosen_path', sc)
            self.assertNotIn('reference_variant', sc)
            self.assertNotIn('outlier_exchange', sc)
            return {'outlier_exchange': 'bitget'}

        taker_err = ValueError('review_rejected')
        taker_err.maker_context = (books, dec('0'), [None, None], dec('300'))
        vals = _values(maker_enabled=1)
        with patch.object(eng, 'opening_review', side_effect=taker_err), \
             patch.object(eng, 'maker_fees_for', return_value={legs[0].market.key: '0', legs[1].market.key: '0'}), \
             patch.object(eng, '_trading_fx_band', return_value=None), \
             patch.object(eng, '_check_funding', return_value=None), \
             patch.object(eng, 'reference_snapshot', return_value={'at': NOW, 'mids': {}}), \
             patch.object(eng, '_check_outlier', side_effect=fake_check_outlier), \
             patch.object(maker_mod, 'quote_maker_candidates', return_value=cands), \
             patch.object(maker_mod, '_ORIG_QUOTE_MAKER_CANDIDATES', maker_mod.quote_maker_candidates), \
             patch.object(maker_mod, '_ORIG_QUOTE_MAKER', maker_mod.quote_maker):
            _, quote, ev, is_maker = eng._review_entry(
                legs, ['0', '0'], [{}, {}], [1e7, 1e7], {'baseline_bps': '0'}, {'values': vals},
            )
        self.assertTrue(is_maker)
        self.assertEqual(quote['maker_leg'], 1)
        self.assertEqual(ev['outlier_exchange'], 'bitget')
        self.assertEqual(len(seen_caches), 2)


class WP9CExternalAccountingFixtureTests(unittest.TestCase):
    def test_external_accounting_skips_unchanged_anchor_and_daily_upnl_writes(self):
        """WP-9C：ExternalAccounting 同日未变时跳过 external_equity_anchor 与 program_daily_upnl 重复写盘，关开关恢复原写盘。"""
        from round19_fixtures import ObservedFixture

        class _Harness(ObservedFixture, unittest.TestCase):
            def runTest(self):
                pass

        fx = _Harness()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.assertTrue(fx.prove()['verified'])

        written_on = []
        orig_set_meta = fx.store.set_meta

        def spy_set_meta(k, v):
            written_on.append(k)
            return orig_set_meta(k, v)

        with patch.dict(os.environ, {'CROSSEX_STAGE3D_PERF_FAST_PATH': '1'}), \
             patch.object(fx.store, 'set_meta', side_effect=spy_set_meta):
            self.assertTrue(fx.prove()['verified'])
        self.assertIn('external_income', written_on)
        self.assertIn('program_last_upnl', written_on)
        self.assertNotIn('external_equity_anchor', written_on)
        self.assertNotIn('program_daily_upnl', written_on)

        written_off = []

        def spy_set_meta_off(k, v):
            written_off.append(k)
            return orig_set_meta(k, v)

        with patch.dict(os.environ, {'CROSSEX_STAGE3D_PERF_FAST_PATH': '0'}), \
             patch.object(fx.store, 'set_meta', side_effect=spy_set_meta_off):
            self.assertTrue(fx.prove()['verified'])
        self.assertIn('external_equity_anchor', written_off)
        self.assertIn('program_daily_upnl', written_off)


class WP9DMdBooksTests(unittest.TestCase):
    def test_idx_to_slot_check_top_fast_path_and_hook_respect(self):
        legs = [_inst('binance', 'ETH'), _inst('bitget', 'ETH')]
        bus = CandidateBus()
        md = MdBooks(legs, bus=bus)
        md._connected = True
        md._session_gen = 1
        key = legs[0].market.key
        slot = md._slots[key]
        slot.ack = True
        slot.rust_shard_epoch = 1
        self.assertEqual(md._idx_to_slot[slot.idx], (key, slot))

        blob = b'100\x001\x00100.1\x001\x00'
        rec = (L.RECORD_KIND_TOP, slot.idx, slot.epoch, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED,
               1, 10_000_000_000, int(NOW * 1e9), int(NOW * 1000), 1, 1, b'100', b'100.1', blob)
        # 无活跃对冲时跳过 check_top 计时（_stage_check_top_ns == 0），盘口镜像仍正常更新。
        md._on_book_batch(10_000_000_000, 0, [rec])
        self.assertIsNotNone(slot.view)
        self.assertEqual(md._stage_check_top_ns, 0)

        # monkeypatch bus.check_top 必须被尊重调用！
        with patch.object(bus, 'check_top', wraps=bus.check_top) as ct_spy:
            rec2 = (L.RECORD_KIND_TOUCH, slot.idx, slot.epoch, 1, 0,
                    2, 10_100_000_000, int((NOW + 0.1) * 1e9), int((NOW + 0.1) * 1000))
            md._on_book_batch(10_100_000_000, 0, [rec2])
            self.assertEqual(ct_spy.call_count, 1)


class WP9ESSLContextAndTransportTests(unittest.TestCase):
    def test_shared_ssl_context_singleton_and_override_fallback(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('SSL_CERT_FILE', None)
            os.environ.pop('SSL_CERT_DIR', None)
            c1 = shared_public_ssl_context()
            c2 = shared_public_ssl_context()
            self.assertIsNotNone(c1)
            self.assertIs(c1, c2)
            with patch.object(ssl, '_create_default_https_context', lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)):
                self.assertIsNone(shared_public_ssl_context())
            # 红队 [P2-1]：合法 SSL_CERT_DIR 环境变量常驻时按 (SSL_CERT_FILE, SSL_CERT_DIR) 键控缓存复用，变更即重建。
            with tempfile.TemporaryDirectory() as td:
                with patch.dict(os.environ, {'SSL_CERT_DIR': td}):
                    c_dir1 = shared_public_ssl_context()
                    c_dir2 = shared_public_ssl_context()
                    self.assertIsNotNone(c_dir1)
                    self.assertIs(c_dir1, c_dir2)
                    self.assertIsNot(c_dir1, c1)
            # SSL_CERT_FILE 变化时必须重建独立上下文，绝不复用旧默认上下文。
            with patch.dict(os.environ, {'SSL_CERT_FILE': '/nonexistent_stage3d_ca_bundle.pem'}):
                c_file = shared_public_ssl_context()
                self.assertIsNot(c_file, c1)

    def test_market_data_uses_transport_and_public_http_json_parity(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        md = MarketData(store, clock=lambda: NOW)
        self.assertIs(md.client.transport, _public_http_json)

        with self.assertRaisesRegex(ValueError, '^invalid_http_url$'):
            _public_http_json('ftp://example.com/a')

        mode = ['ok']

        def serve(h):
            if mode[0] == 'ok':
                body = b'{"code":"0","data":[]}'
                h.send_response(200)
                h.send_header('Content-Length', str(len(body)))
                h.end_headers()
                h.wfile.write(body)
            elif mode[0] == 'truncated':
                # 声明 Content-Length=100 但只写 5 字节即断连 -> 必须抛 IncompleteRead（PublicClient 映为 network_error）！
                h.send_response(200)
                h.send_header('Content-Length', '100')
                h.end_headers()
                h.wfile.write(b'{"a":')
                h.close_connection = True
            elif mode[0] == 'http500':
                h.send_response(500)
                h.send_header('Content-Length', '0')
                h.end_headers()

        with _local_http_server(serve) as base_url:
            self.assertEqual(_public_http_json(base_url + '/ok'), {'code': '0', 'data': []})
            mode[0] = 'truncated'
            with self.assertRaises(http.client.IncompleteRead):
                _public_http_json(base_url + '/trunc')
            # PublicClient 经 _public_http_json 必须统一转 ValueError('network_error')！
            cli = PublicClient(Limiter(), transport=_public_http_json)
            with self.assertRaisesRegex(ValueError, '^network_error$'):
                cli.fetch('okx', base_url + '/trunc')
            mode[0] = 'http500'
            with self.assertRaises(HTTPError) as ctx:
                _public_http_json(base_url + '/err')
            self.assertEqual(ctx.exception.code, 500)
            # 关闭开关时委托原 fill_sim.network.get_json。
            mode[0] = 'ok'
            with patch.dict(os.environ, {'CROSSEX_STAGE3D_PERF_FAST_PATH': '0'}), \
                 patch.object(market_mod, '_fill_sim_get_json', return_value={'fallback': True}) as fb:
                self.assertEqual(_public_http_json(base_url + '/ok'), {'fallback': True})
                fb.assert_called_once()


class WP9FBaselineAndProofTests(unittest.TestCase):
    def test_zero_empty_single_slot_eliminates_slot_evict(self):
        proofs = _ProofMap()
        for r in range(20):
            _remember_window_proof(proofs, 'ZERO|binance|bitget', (0, 0, None),
                                   NOW - WINDOW_SECONDS + r * 30, NOW + r * 30, single_slot=True)
        self.assertEqual(proofs._diag.get('slot_evict', 0), 0)
        self.assertEqual(len(proofs['ZERO|binance|bitget']), 1)

        # 关闭 3D 开关时恢复原 8 槽行为。
        proofs_off = _ProofMap()
        with patch.dict(os.environ, {'CROSSEX_STAGE3D_PERF_FAST_PATH': '0'}):
            for r in range(20):
                _remember_window_proof(proofs_off, 'ZERO|binance|bitget', (0, 0, None),
                                       NOW - WINDOW_SECONDS + r * 30, NOW + r * 30, single_slot=True)
        self.assertGreater(proofs_off._diag.get('slot_evict', 0), 0)

    def test_compressed_unchanged_cold_key_zero_decompress_in_record_key_states(self):
        with patch.dict(os.environ, {'CROSSEX_OPTW_BASELINE_CACHE_COMPRESS': '1',
                                     'CROSSEX_STAGE3D_PERF_FAST_PATH': '1'}):
            with tempfile.TemporaryDirectory() as td:
                store = Store(Path(td) / 'baseline_3d.db')
                try:
                    bl = Baseline(store, clock=lambda: NOW)
                    key = 'COLD|binance|bitget'
                    # 写入 40 条样本（>=32 触发冷键压缩），全部位于 6h 窗口内。
                    rows = [(key, int((NOW - 1200 + i * 30) // 30), NOW - 1200 + i * 30, '1.5') for i in range(40)]
                    store.add_baseline_samples(rows, NOW, prune=False)
                    # 第一轮冷键入缓存并压缩（使用真实文件库触发 BaselineReader.iter_baseline_windows）。
                    with store.baseline_reader() as reader:
                        bl._record_key_states([key], NOW, lambda: True, reader, pipeline=True)
                    with bl._cache.lock:
                        self.assertTrue(bool(bl._cache.entries[key].compressed))
                    # 第二轮时间推进 10s 但无新样本且左端未过期 -> 必须零 zlib 解压！
                    with patch.object(baseline_cache_mod, '_unpack_cold_window',
                                      wraps=baseline_cache_mod._unpack_cold_window) as unpack_spy:
                        with store.baseline_reader() as reader:
                            bl._record_key_states([key], NOW + 10.0, lambda: True, reader, pipeline=True)
                        self.assertEqual(unpack_spy.call_count, 0, '未变压缩冷键不应触发 _unpack_cold_window 解压！')
                    with bl._cache.lock:
                        self.assertEqual(bl._cache.entries[key].until, NOW + 10.0)
                    # 红队 [P1-3]：monkeypatch bl._calculate 时必须退出零解压快路径并真实调用 hook！
                    with patch.object(bl, '_calculate', wraps=bl._calculate) as calc_spy:
                        with store.baseline_reader() as reader:
                            bl._record_key_states([key], NOW + 20.0, lambda: True, reader, pipeline=True)
                        self.assertEqual(calc_spy.call_count, 1, '_calculate hook 不得被零解压快路径绕过！')
                finally:
                    store.close()


if __name__ == '__main__':
    unittest.main()

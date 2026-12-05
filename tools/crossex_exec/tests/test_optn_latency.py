"""OptN 性能与严格等价性回归测试（批量基线快照、Universe 投影、WS 顶档缓存与零分配快路径）。"""
import heapq
import math
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from tools.crossex_exec.baseline import Baseline, SAMPLE_SECONDS, WINDOW_SECONDS, pair_key
from tools.crossex_exec.policy import BinanceCategory, Instrument
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.crossex_exec.universe import Universe
from tools.crossex_exec import ws_books
from tools.fill_sim.core import Book, Market, Spec, dec


NOW = 1_796_450_000.0


def _inst(exchange, base, raw_symbol=None, *, tick='0.01', category='crypto',
          contract_size='1', quantity_multiplier='1', mapping_id=None, canonical_base=None):
    raw = raw_symbol or f'{base}USDT'
    market = Market(exchange, 'future', raw)
    spec = Spec(base, 'USDT', contract_size, '0.01', '0.01', '5', '1', '100000')
    symbol = raw if exchange == 'bitget' else f'{exchange.upper()}_FUTURE_{base}_USDT'
    return Instrument(market, spec, symbol, tick, category=category,
                      canonical_base=canonical_base, quantity_multiplier=quantity_multiplier,
                      mapping_id=mapping_id)


class OptNBaselineStorageTests(unittest.TestCase):
    def test_iter_baseline_windows_matches_single_key_across_cold_warm_subinterval_and_legacy_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'optn.db'
            store = Store(db_path)
            try:
                base_a, base_b, base_empty, base_legacy = 'BTC', 'ETH', 'DEAD', 'LEGACY'
                k_a = pair_key(base_a, 'binance', 'bitget')
                k_b = pair_key(base_b, 'binance', 'okx')
                k_e = pair_key(base_empty, 'binance', 'bitget')
                k_l = pair_key(base_legacy, 'binance', 'bitget')

                # 准备 400 个样本（覆盖 >3h，ready=True）
                rows = []
                for idx in range(400):
                    ts = NOW - (400 - idx) * SAMPLE_SECONDS
                    rows.append((k_a, int(ts // SAMPLE_SECONDS), ts, f'{(idx % 9) - 4}.250'))
                    rows.append((k_b, int(ts // SAMPLE_SECONDS), ts, f'{(idx % 5) - 2}.5'))
                rows.append((k_l, int((NOW - 60) // SAMPLE_SECONDS), NOW - 60, '3.5'))
                store.add_baseline_samples(rows, NOW)

                # 模拟遗留无 trigger 数据库：删除 k_l 的 baseline_revision 行但保留样本
                with store.transaction():
                    store.db.execute('DELETE FROM baseline_revision WHERE pair_key=?', (k_l,))

                b_fast = Baseline(store, clock=lambda: NOW)
                # 冷启动轮次
                mids = {
                    'binance': {base_a: '100', base_b: '50', base_legacy: '10'},
                    'bitget': {base_a: '100.05', base_legacy: '10.005'},
                    'okx': {base_b: '50.02'},
                }
                b_fast.record(mids, (base_a, base_b, base_empty, base_legacy), at=NOW)
                s_a1 = store.baseline_state(k_a)
                s_b1 = store.baseline_state(k_b)
                s_e1 = store.baseline_state(k_e)
                s_l1 = store.baseline_state(k_l)
                self.assertEqual(s_a1['count'], 401)
                self.assertTrue(s_a1['ready'])
                self.assertEqual(s_b1['count'], 401)
                self.assertEqual(s_e1['count'], 0)
                self.assertEqual(s_l1['count'], 2)

                # 热增量轮次（前进 30s）
                t2 = NOW + SAMPLE_SECONDS
                mids2 = {
                    'binance': {base_a: '100', base_b: '50'},
                    'bitget': {base_a: '100.08'},
                    'okx': {base_b: '50.03'},
                }
                b_fast.record(mids2, (base_a, base_b, base_empty, base_legacy), at=t2)

                # 与完全冷读（无缓存）逐字段核对完全一致
                b_cold = Baseline(store, clock=lambda: t2)
                for base, ex_a, ex_b in (
                    (base_a, 'binance', 'bitget'),
                    (base_b, 'binance', 'okx'),
                    (base_empty, 'binance', 'bitget'),
                    (base_legacy, 'binance', 'bitget'),
                ):
                    k = pair_key(base, ex_a, ex_b)
                    got = store.baseline_state(k)
                    cold = b_cold.status(base, ex_a, ex_b, t2, persist_unchanged=False)
                    for field in ('baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at', 'ready', 'blocked'):
                        self.assertEqual(got[field], cold[field], f'{k}.{field}')

                # 真正的子区间快路径命中：entry.since <= sub_since <= sub_until < entry.until 且 latest_at > sub_until
                # 用更宽窗口先缓存 [NOW - WINDOW_SECONDS, t2]，再以同一 since 回查 [NOW - WINDOW_SECONDS, NOW + 10]
                # 验证 baseline_window 返回 (rev, True, []) 且 _calculate 的 latest_at <= now 守卫不被绕过！
                with patch.object(b_fast, '_calculate', wraps=b_fast._calculate):
                    # 放入一个覆盖 [NOW - WINDOW_SECONDS - 60, t2] 的缓存项（模拟已包含 t2 样本但 since 更早）
                    wide_since = NOW - WINDOW_SECONDS - 60
                    rev_now, _, full_rows = store.baseline_window(k_a, wide_since, t2, None)
                    b_fast._cache.put(k_a, wide_since, t2, rev_now, full_rows, {
                        'baseline_bps': s_a1['baseline_bps'], 'mad_bps': s_a1['mad_bps'],
                        'count': len(full_rows), 'first_at': full_rows[0][0], 'latest_at': full_rows[-1][0],
                    })
                    entry_wide = b_fast._cache.get(k_a)
                    # 验证 baseline_window 直接命中子区间零 SQL 快路径
                    sub_t = NOW + 10.0  # t2 = NOW + 30.0，entry_wide.since < sub_t - WINDOW_SECONDS < sub_t < t2
                    sub_rev, sub_inc, sub_added = store.baseline_window(k_a, sub_t - WINDOW_SECONDS, sub_t, entry_wide)
                    self.assertTrue(sub_inc)
                    self.assertEqual(sub_added, [])
                    self.assertEqual(sub_rev, rev_now)
                    # 验证 _calculate 不误复用包含 t2 的 entry_wide.stats
                    sub_fast = b_fast.status(base_a, 'binance', 'bitget', sub_t, persist_unchanged=False)
                    sub_cold = Baseline(store, clock=lambda: sub_t).status(
                        base_a, 'binance', 'bitget', sub_t, persist_unchanged=False)
                    for field in ('baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at'):
                        self.assertEqual(sub_fast[field], sub_cold[field], f'sub.{field}')
                    self.assertEqual(sub_fast['count'], 401)
                    self.assertLessEqual(sub_fast['latest_at'], sub_t)
            finally:
                store.close()

    def test_iter_baseline_windows_falls_back_on_future_sample_and_respects_active_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'optn_edge.db'
            store = Store(db_path)
            try:
                k = pair_key('SOL', 'binance', 'bitget')
                # 提前插入一条未来时间戳样本（at = NOW + 30），随后在 NOW 缓存窗口
                store.add_baseline_samples([
                    (k, int((NOW - 30) // SAMPLE_SECONDS), NOW - 30, '1.0'),
                    (k, int(NOW // SAMPLE_SECONDS), NOW, '2.0'),
                    (k, int((NOW + 30) // SAMPLE_SECONDS), NOW + 30, '9.0'),
                ], NOW)
                b = Baseline(store, clock=lambda: NOW)
                st1 = b.status('SOL', 'binance', 'bitget', NOW, persist_unchanged=False)
                self.assertEqual(st1['count'], 2)

                # 在 NOW + 30 通过 BaselineReader 批量读取：revision[0] 没变但 (NOW, NOW+30] 有 1 行 -> 回退全量！
                with store.baseline_reader() as reader:
                    with reader.snapshot():
                        entries = {k: b._cache.get(k)}
                        items = list(reader.iter_baseline_windows(
                            [k], NOW + 30 - WINDOW_SECONDS, NOW + 30, entries))
                        self.assertEqual(len(items), 1)
                        key, rev, inc, rows = items[0]
                        self.assertEqual(key, k)
                        self.assertFalse(inc)
                        self.assertEqual(len(rows), 3)
                        self.assertEqual(rows[-1][1], '9.0')

                # active() 在迭代中途返回 False 时不提交半截 batch
                calls = [0]

                def active():
                    calls[0] += 1
                    return calls[0] <= 2

                with store.baseline_reader() as reader:
                    b._record_states(('SOL', 'ETH'), NOW + 60, active, reader)
                # 不应崩溃且未覆盖未完成的 key
                self.assertEqual(store.baseline_state(pair_key('ETH', 'binance', 'bitget')), {})

                # MAJOR-2 回归：未包 reader.snapshot() 直接调 iter_baseline_windows 时必须走单键原子快照，不可撕裂读
                k2 = pair_key('ADA', 'binance', 'bitget')
                store.add_baseline_samples([(k2, int(NOW // SAMPLE_SECONDS), NOW, '1.5')], NOW)
                with store.baseline_reader() as reader:
                    self.assertFalse(reader.db.in_transaction)
                    orig_bw = reader.baseline_window
                    seen = []

                    def traced_bw(*args, **kwargs):
                        seen.append(True)
                        return orig_bw(*args, **kwargs)

                    with patch.object(reader, 'baseline_window', side_effect=traced_bw):
                        items = list(reader.iter_baseline_windows([k2], NOW - WINDOW_SECONDS, NOW, {}))
                    self.assertEqual(len(seen), 1)
                    self.assertEqual(items[0][1][0], len(items[0][3]))

                # MINOR-2 回归：批次内有 1 个 >600s 静默旧 key 不得拖垮同批其他热 key 的批量查询
                k_hot = pair_key('XRP', 'binance', 'bitget')
                k_quiet = pair_key('DOGE', 'binance', 'bitget')
                store.add_baseline_samples([
                    (k_hot, int((NOW - 30) // SAMPLE_SECONDS), NOW - 30, '1.0'),
                    (k_quiet, int((NOW - 1200) // SAMPLE_SECONDS), NOW - 1200, '2.0'),
                ], NOW)
                b_mix = Baseline(store, clock=lambda: NOW)
                b_mix.status('XRP', 'binance', 'bitget', NOW - 30, persist_unchanged=False)
                b_mix.status('DOGE', 'binance', 'bitget', NOW - 1200, persist_unchanged=False)
                store.add_baseline_samples([(k_hot, int(NOW // SAMPLE_SECONDS), NOW, '3.0')], NOW)
                with store.baseline_reader() as reader:
                    with reader.snapshot():
                        entries = {k_hot: b_mix._cache.get(k_hot), k_quiet: b_mix._cache.get(k_quiet)}
                        orig_bs = reader.db.execute
                        # 用 SQLite trace 确认 k_hot 走单条批量查询而非回退单键查 k_hot
                        sql_log = []
                        reader.db.set_trace_callback(sql_log.append)
                        try:
                            out = list(reader.iter_baseline_windows([k_hot, k_quiet], NOW - WINDOW_SECONDS, NOW, entries))
                        finally:
                            reader.db.set_trace_callback(None)
                        self.assertEqual(len(out), 2)
                        self.assertTrue(out[0][2])  # k_hot 增量命中
                        self.assertEqual(out[0][3], [(NOW, '3.0')])
                        # 批量查询只扫 WHERE at> 一次、不带 SQL ORDER BY（避免 temp B-tree 落盘），且未单键查 k_hot
                        self.assertTrue(any('WHERE at>' in s for s in sql_log))
                        self.assertFalse(any('WHERE at>' in s and 'ORDER BY' in s for s in sql_log))
                        self.assertFalse(any("pair_key='XRP|binance|bitget'" in s and 'baseline_samples' in s for s in sql_log))

                # OptO 回归：1) 90s 批窗隔离（120s 旧键不拉宽 batch）；2) bucket 与 at 逆序时 Python matched.sort() 严格按 bucket 排序；
                #           3) unchanged 推进 entry.since/until、保留 reversed_stats、且拒绝 CPython 单字节 b'0' ABA 竞态！
                k_m = pair_key('AVAX', 'binance', 'bitget')
                k_q = pair_key('LINK', 'binance', 'bitget')
                b_base = int((NOW - 30) // SAMPLE_SECONDS)
                store.add_baseline_samples([
                    (k_m, int((NOW - 60) // SAMPLE_SECONDS), NOW - 60, '1.0'),
                    (k_q, int((NOW - 120) // SAMPLE_SECONDS), NOW - 120, '2.0'),
                ], NOW)
                b_o = Baseline(store, clock=lambda: NOW)
                b_o.status('AVAX', 'binance', 'bitget', NOW - 60, persist_unchanged=False)
                # 用反向查询预填 reversed_stats，确认 touch() 后完整保留
                b_o.status('LINK', 'bitget', 'binance', NOW - 120, persist_unchanged=False)
                old_q = b_o._cache.get(k_q)
                self.assertIsNotNone(old_q.reversed_stats)
                # 插入两桶，故意让 bucket 与 at 逆序（b_base 对应 NOW，b_base+1 对应 NOW-10）
                store.add_baseline_samples([
                    (k_m, b_base, NOW, '4.0'),
                    (k_m, b_base + 1, NOW - 10, '5.0'),
                ], NOW)
                with store.baseline_reader() as reader:
                    with reader.snapshot():
                        entries = {k_m: b_o._cache.get(k_m), k_q: b_o._cache.get(k_q)}
                        sql_o = []
                        reader.db.set_trace_callback(sql_o.append)
                        try:
                            out = list(reader.iter_baseline_windows([k_m, k_q], NOW - WINDOW_SECONDS, NOW, entries))
                        finally:
                            reader.db.set_trace_callback(None)
                        # 严格按 bucket 升序（b_base -> b_base+1），即 (NOW, '4.0') 在 (NOW-10, '5.0') 前！
                        self.assertEqual(out[0][3], [(NOW, '4.0'), (NOW - 10, '5.0')])
                        self.assertTrue(out[1][2])
                        self.assertEqual(out[1][3], [])
                        # 批量查询下界必须是 NOW - 60，绝未被 120s 旧键 k_q 拉宽至 NOW - 120！
                        batch_sqls = [s for s in sql_o if 'WHERE at>' in s]
                        self.assertEqual(len(batch_sqls), 1)
                        self.assertIn(str(NOW - 60), batch_sqls[0])
                        self.assertNotIn(str(NOW - 120), batch_sqls[0])
                        self.assertTrue(any("pair_key='LINK|binance|bitget'" in s and 'baseline_samples' in s for s in sql_o))
                # unchanged 命中时 touch() 推进 since/until 至 NOW、零拷贝 payload/stamps_bytes 且保留 reversed_stats
                b_o.status('LINK', 'binance', 'bitget', NOW, persist_unchanged=False)
                new_q = b_o._cache.get(k_q)
                self.assertEqual(new_q.since, NOW - WINDOW_SECONDS)
                self.assertEqual(new_q.until, NOW)
                self.assertIs(new_q.payload, old_q.payload)
                self.assertIs(new_q.stamps_bytes, old_q.stamps_bytes)
                self.assertEqual(new_q.reversed_stats, old_q.reversed_stats)

                # CPython 单字节 b'0' 驻留 ABA 回归：两个不同窗口共享 payload=b'0' 但 stamps_bytes 不同，touch() 必须拒绝！
                k_aba = pair_key('UNI', 'binance', 'bitget')
                t_e1, t_e2 = 10000.0, 30000.0
                store.add_baseline_samples([
                    (k_aba, int(t_e1 // SAMPLE_SECONDS), t_e1, '0'),
                    (k_aba, int(t_e2 // SAMPLE_SECONDS), t_e2, '0'),
                ], 45000.0)
                b_aba = Baseline(store, clock=lambda: 45000.0)
                b_aba.status('UNI', 'binance', 'bitget', 35000.0, persist_unchanged=False)
                entry1 = b_aba._cache.get(k_aba)
                self.assertEqual(entry1.payload, b'0')
                b_aba.status('UNI', 'binance', 'bitget', 25000.0, persist_unchanged=False)
                entry2 = b_aba._cache.get(k_aba)
                self.assertEqual(entry2.payload, b'0')
                self.assertIsNot(entry1.stamps_bytes, entry2.stamps_bytes)
                # 显式传入与 entry2 相同的 payload 对象标识（兼容 Python 3.10 与 3.12 驻留差异），仅凭 entry1.stamps_bytes 必须拒绝！
                b_aba._cache.touch(k_aba, 45000.0 - WINDOW_SECONDS, 45000.0, entry1.revision,
                                   payload=entry2.payload, stamps_bytes=entry1.stamps_bytes)
                after_aba = b_aba._cache.get(k_aba)
                self.assertEqual(after_aba.until, 25000.0)
                self.assertIs(after_aba.stamps_bytes, entry2.stamps_bytes)
                # 随后在 45000.0 查询必须得到真值 count=1, first_at=30000.0，绝不丢失样本！
                st_aba = b_aba.status('UNI', 'binance', 'bitget', 45000.0, persist_unchanged=False)
                self.assertEqual(st_aba['count'], 1)
                self.assertEqual(st_aba['first_at'], t_e2)
                self.assertEqual(st_aba['baseline_bps'], '0')
            finally:
                store.close()

    def test_short_window_assessment_matches_cold_store_for_cached_incremental_and_reversed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'optn_swa.db'
            store = Store(db_path)
            try:
                k = pair_key('RIVER', 'bitget', 'okx')
                rows = []
                for idx in range(25):
                    ts = NOW - (24 - idx) * SAMPLE_SECONDS
                    rows.append((k, int(ts // SAMPLE_SECONDS), ts, f'{5 + (idx % 4)}.125'))
                store.add_baseline_samples(rows, NOW)

                b_cached = Baseline(store, clock=lambda: NOW)
                # 先填满缓存（until = NOW）
                b_cached.status('RIVER', 'bitget', 'okx', NOW, persist_unchanged=False)

                # 1) 子区间命中（now == NOW <= entry.until）：0 次全量 baseline_samples 查询
                b_cold = Baseline(store, clock=lambda: NOW)
                for buy, sell in (('bitget', 'okx'), ('okx', 'bitget')):
                    got = b_cached.short_window_assessment('RIVER', buy, sell, dec('20'), NOW, baseline_6h_bps='5.0')
                    exp = b_cold.short_window_assessment('RIVER', buy, sell, dec('20'), NOW, baseline_6h_bps='5.0')
                    self.assertEqual(got, exp)
                    self.assertTrue(got['active'])

                # 2) 新增 1 个 30s 样本后增量命中（now = NOW + 30 > entry.until）
                t2 = NOW + SAMPLE_SECONDS
                store.add_baseline_samples([(k, int(t2 // SAMPLE_SECONDS), t2, '18.5')], t2)
                for buy, sell in (('bitget', 'okx'), ('okx', 'bitget')):
                    got = b_cached.short_window_assessment('RIVER', buy, sell, dec('22'), t2, baseline_6h_bps='5.0')
                    exp = Baseline(store, clock=lambda: t2).short_window_assessment(
                        'RIVER', buy, sell, dec('22'), t2, baseline_6h_bps='5.0')
                    self.assertEqual(got, exp)

                # 3) MINOR-3 回归：滑动驱逐后 entry.base_off > 0 场景下 short_window_assessment 仍与冷读逐字段一致
                t_slide = NOW + WINDOW_SECONDS - 18 * SAMPLE_SECONDS
                slide_rows = [(k, int((t_slide - i * SAMPLE_SECONDS) // SAMPLE_SECONDS),
                               t_slide - i * SAMPLE_SECONDS, f'{7 + (i % 3)}.25')
                              for i in range(19, -1, -1)]
                store.add_baseline_samples(slide_rows, t_slide)
                b_cached.status('RIVER', 'bitget', 'okx', t_slide, persist_unchanged=False)
                # 再推进 1 桶驱逐最早 1 桶，强制 entry.base_off > 0
                t_slide2 = t_slide + SAMPLE_SECONDS
                store.add_baseline_samples([(k, int(t_slide2 // SAMPLE_SECONDS), t_slide2, '9.75')], t_slide2)
                b_cached.status('RIVER', 'bitget', 'okx', t_slide2, persist_unchanged=False)
                e_slide = b_cached._cache.get(k)
                self.assertIsNotNone(e_slide)
                self.assertGreater(e_slide.base_off, 0)
                for buy, sell in (('bitget', 'okx'), ('okx', 'bitget')):
                    got = b_cached.short_window_assessment('RIVER', buy, sell, dec('22'), t_slide2, baseline_6h_bps='5.0')
                    exp = Baseline(store, clock=lambda: t_slide2).short_window_assessment(
                        'RIVER', buy, sell, dec('22'), t_slide2, baseline_6h_bps='5.0')
                    self.assertEqual(got, exp)
            finally:
                store.close()


class OptNUniverseProjectionTests(unittest.TestCase):
    def test_fast_instrument_clone_isolation_and_projection_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'optn_uni.db')
            try:
                insts = [
                    _inst('okx', 'ETH', 'ETH-USDT-SWAP', category='crypto'),
                    _inst('bitget', 'ETH', 'ETHUSDT', category='crypto'),
                    _inst('bybit', 'ETH', 'ETHUSDT', category='unconfirmed'),
                    _inst('binance', 'ETH', 'ETHUSDT', category=BinanceCategory.VERIFIED_CRYPTO),
                    _inst('binance', '1000PEPE', '1000PEPEUSDT', category=BinanceCategory.VERIFIED_CRYPTO),
                    _inst('okx', 'PEPE', 'PEPE-USDT-SWAP', category='crypto'),
                ]
                store.set_meta('mapping', {
                    'at': NOW,
                    'instruments': {i.market.key: i.dump() for i in insts},
                })
                store.set_meta('market_tickers', {
                    i.market.key: {'mid': '100', 'volume': '1000000', 'at': NOW, 'received_at': NOW}
                    for i in insts
                })
                store.set_meta('symbol_mappings', {
                    'm_pepe': {
                        'id': 'm_pepe', 'base': 'PEPE', 'status': 'confirmed', 'available': True, 'at': NOW,
                        'legs': [
                            {'market_key': 'binance|future|1000PEPEUSDT', 'raw_base': '1000PEPE', 'quantity_multiplier': '1000'},
                            {'market_key': 'okx|future|PEPE-USDT-SWAP', 'raw_base': 'PEPE', 'quantity_multiplier': '1'},
                        ],
                    },
                    'm_pending': {
                        'id': 'm_pending', 'base': 'PEPE', 'status': 'pending', 'available': True, 'at': NOW,
                        'legs': [
                            {'market_key': 'bybit|future|ETHUSDT', 'raw_base': 'ETH', 'quantity_multiplier': '1'},
                            {'market_key': 'okx|future|PEPE-USDT-SWAP', 'raw_base': 'PEPE', 'quantity_multiplier': '1'},
                        ],
                    },
                })

                # 1) 修改 mapping_snapshot 返回的 Instrument 不得污染缓存
                _, cmap, by_base = store.mapping_snapshot()
                eth_copy = cmap['okx|future|ETH-USDT-SWAP']
                eth_copy.category = 'commodity'
                eth_copy.tick = '999'
                eth_fresh = store.mapping_snapshot()[1]['okx|future|ETH-USDT-SWAP']
                self.assertEqual(eth_fresh.category, 'crypto')
                self.assertEqual(eth_fresh.tick, '0.01')
                grp_copy = by_base['ETH']
                grp_copy[0].category = 'pre_ipo'
                self.assertEqual(store.mapping_snapshot()[2]['ETH'][0].category, 'crypto')

                # 2) compatible_markets / resolve / volume_venues 正确命中投影并感知失效
                uni = Universe(store, clock=lambda: NOW)
                vals = {'min_quote_volume_usd': 500000}
                eth_okx = cmap['okx|future|ETH-USDT-SWAP']
                eth_bybit = cmap['bybit|future|ETHUSDT']
                self.assertEqual(uni.volume_venues([eth_okx, eth_bybit], vals), {'okx', 'bitget', 'bybit', 'binance'})

                # 1000PEPE <-> PEPE 确认映射走 symbol_mappings_snapshot 索引
                pepe_bn = cmap['binance|future|1000PEPEUSDT']
                pepe_okx = cmap['okx|future|PEPE-USDT-SWAP']
                resolved = uni.resolve([pepe_bn, pepe_okx])
                self.assertEqual([r.base for r in resolved], ['PEPE', 'PEPE'])
                self.assertEqual(uni.volume_venues(resolved, vals), {'binance', 'okx'})

                # exclude() 写入后 universe_decisions_snapshot 立即失效
                uni.exclude('ETH', True)
                with self.assertRaisesRegex(ValueError, 'excluded'):
                    uni.resolve([eth_okx, eth_bybit])
                self.assertEqual(uni.volume_venues([eth_okx, eth_bybit], vals), set())

                # 回滚事务不得污染缓存
                uni.exclude('ETH', False)
                self.assertEqual(uni.volume_venues([eth_okx, eth_bybit], vals), {'okx', 'bitget', 'bybit', 'binance'})
                try:
                    with store.transaction():
                        store.set_meta('universe_decisions', {'ETH': {'excluded': True, 'revision': 99}})
                        raise RuntimeError('abort_tx')
                except RuntimeError:
                    pass
                self.assertEqual(uni.volume_venues([eth_okx, eth_bybit], vals), {'okx', 'bitget', 'bybit', 'binance'})

                # decide_mapping 拒绝后 symbol_mappings_snapshot 立即失效
                uni.decide_mapping('m_pepe', 'rejected')
                with self.assertRaisesRegex(ValueError, 'mapping_unconfirmed'):
                    uni.resolve([pepe_bn, pepe_okx])

                # MINOR-1 回归：显式传入不含 crypto 供体的 custom_catalog（且未传 by_base）时，resolve 必须遵守 custom_catalog
                custom_catalog = {
                    eth_bybit.market.key: eth_bybit,
                    'gate|future|ETH_USDT': _inst('gate', 'ETH', 'ETH_USDT', category='unconfirmed'),
                }
                with self.assertRaisesRegex(ValueError, 'category_unconfirmed'):
                    uni.resolve([eth_bybit, custom_catalog['gate|future|ETH_USDT']], catalog=custom_catalog)
            finally:
                store.close()


class OptNWsBooksAndBusTests(unittest.TestCase):
    def test_top_sorted_matches_heapq_and_px_cache_works_for_all_exchanges(self):
        for size in (1, 5, 12, 50, 65):
            table_a = {Decimal(f'{100 + i * 0.01:.2f}'): Decimal(f'{i + 1}') for i in range(size)}
            table_b = dict(table_a)
            for rev in (True, False):
                ta, tb = dict(table_a), dict(table_b)
                got = ws_books._top(ta, rev)
                if len(tb) > 50:
                    ws_books._trim(tb, rev)
                prices = heapq.nlargest(5, tb) if rev else heapq.nsmallest(5, tb)
                exp = tuple((p, tb[p]) for p in prices)
                self.assertEqual(got, exp)

        # 全五所（含 binance/okx/bitget）均启用 px_cache 且保持非法数值拦截
        for ex, row, env in (
            ('binance', {'u': 1, 'T': int(NOW * 1000), 'b': [['100.1', '2']], 'a': [['100.2', '3']]}, {}),
            ('okx', {'ts': str(int(NOW * 1000)), 'bids': [['100.1', '2']], 'asks': [['100.2', '3']]}, {}),
            ('bitget', {'ts': str(int(NOW * 1000)), 'bids': [['100.1', '2']], 'asks': [['100.2', '3']]}, {}),
        ):
            inst = _inst(ex, 'BTC')
            st = ws_books._State(epoch=1, inst=inst)
            v1 = ws_books._book(ex, st, row, env, NOW, 1, int(NOW * 1000))
            self.assertIsNotNone(v1)
            self.assertIsNotNone(st.px_cache)
            self.assertIn('100.1', st.px_cache)
            self.assertIn('100.2', st.px_cache)
            # 非法 0 价格仍抛出 ValueError
            bad_row = dict(row)
            bad_row['b' if ex == 'binance' else 'bids'] = [['0', '2']]
            if ex == 'binance':
                bad_row['u'] = 2
            with self.assertRaises(ValueError):
                ws_books._book(ex, st, bad_row, env, NOW, 1, int(NOW * 1000) + 1)

    def test_trigger_bus_fast_path_exact_parity_active_tracking_and_overflow_isolation(self):
        a = _inst('binance', 'ETH', 'ETHUSDT', tick='0.01')
        b = _inst('bitget', 'ETH', 'ETHUSDT', tick='0.01')
        ak, bk = a.market.key, b.market.key

        def make_view(bid, ask, ts_ms, rev=1):
            return ws_books.BookView(
                ((Decimal(bid), Decimal('10')),),
                ((Decimal(ask), Decimal('10')),),
                NOW, ts_ms / 1000.0, 1, 0, exchange_ms=ts_ms,
            )

        def snap_of(va, vb, rev_a=1, rev_b=1):
            return {
                ak: (a, va, (ak, 1, 0), rev_a, va.exchange_ms),
                bk: (b, vb, (bk, 1, 0), rev_b, vb.exchange_ms),
            }

        def read_of(va, vb):
            def _read(legs, now, max_skew_ms=500):
                views = [va if i.market.key == ak else vb for i in legs]
                if abs(views[0].exchange_ms - views[1].exchange_ms) > max_skew_ms:
                    return None, 'book_skew'
                books = [Book(v.bids, v.asks, v.received_at, v.exchange_at) for v in views]
                tok = ws_books.BookToken(tuple((i.market.key, 1, 0) for i in legs),
                                         tuple(v.received_at for v in views), (1, 1))
                return books, tok
            return _read

        bus_fast = CandidateBus(enter_bps=5.0, exit_bps=1.0, debounce_bps=0.5)
        bus_slow = CandidateBus(enter_bps=5.0, exit_bps=1.0, debounce_bps=0.5)
        bus_fast.compile([a, b])
        bus_slow.compile([a, b])

        ts_ms = int(NOW * 1000)
        # 1) 非越线帧：fast 路径零入队且 _active_by_key 为空
        va0, vb0 = make_view('100.00', '100.02', ts_ms), make_view('100.00', '100.02', ts_ms)
        bus_fast.update(ak, NOW, None, NOW, fast_snap=snap_of(va0, vb0), token_factory=ws_books.BookToken)
        bus_slow.update(ak, NOW, read_of(va0, vb0), NOW)
        self.assertFalse(bus_fast.has_active(ak))
        self.assertFalse(bus_fast.has_active(bk))
        self.assertIsNone(bus_fast.pop(NOW))
        self.assertIsNone(bus_slow.pop(NOW))

        # 2) 越线帧：bounds 逐比特与 slow 路径完全一致，且 _active_by_key 同步更新
        va1, vb1 = make_view('100.00', '100.01', ts_ms), make_view('100.10', '100.12', ts_ms)
        bus_fast.update(bk, NOW, None, NOW, fast_snap=snap_of(va1, vb1, 1, 2), token_factory=ws_books.BookToken)
        bus_slow.update(bk, NOW, read_of(va1, vb1), NOW)
        self.assertTrue(bus_fast.has_active(ak))
        self.assertTrue(bus_fast.has_active(bk))
        c_fast = bus_fast.pop(NOW)
        c_slow = bus_slow.pop(NOW)
        self.assertIsNotNone(c_fast)
        self.assertIsNotNone(c_slow)
        self.assertEqual(c_fast.bounds, c_slow.bounds)
        # pop 后仍在 _crossings 中，has_active 仍为 True！
        self.assertTrue(bus_fast.has_active(ak))

        # 3) 跌破 exit_bps 后 _crossings 与 _active_by_key 同步清空
        bus_fast.update(bk, NOW, None, NOW, fast_snap=snap_of(va0, vb0, 1, 3), token_factory=ws_books.BookToken)
        self.assertFalse(bus_fast.has_active(ak))
        self.assertFalse(bus_fast.has_active(bk))

        # 4) 大阈值 enter_bps 边界校验（enter_safe 按 ULP 而非固定 1e-12 缩减）
        bus_big = CandidateBus(enter_bps=1e10, exit_bps=0.0)
        bus_big.compile([a, b])
        bus_big.update(ak, NOW, None, NOW, fast_snap=snap_of(va1, vb1), token_factory=ws_books.BookToken)
        self.assertIsNone(bus_big.pop(NOW))

        # 5) 极端溢出价格仅在对应侧实际使用时抛出 OverflowError("float_overflow")
        bus_ov = CandidateBus(compatible=lambda x, y: x.market.exchange == 'binance' and y.market.exchange == 'bitget')
        a_ov = _inst('binance', 'ETH', 'ETHUSDT', tick='1e308')
        b_ov = _inst('bitget', 'ETH', 'ETHUSDT', tick='1')
        bus_ov.compile([a_ov, b_ov])
        # a_ov 仅在买侧：ask = 1.7976931348623157e308 可转为有限 float，
        # 但 ceil_tick(ask, 1e308) = 2e308 溢出 float 导致 ma_hi=None；因为 a_ov 不在卖侧，绝不应误抛！
        va_buy_only_edge = make_view('100', '1.7976931348623157e308', ts_ms)
        vb_ok = make_view('100', '101', ts_ms)
        bus_ov.update(a_ov.market.key, NOW, None, NOW,
                      fast_snap={
                          a_ov.market.key: (a_ov, va_buy_only_edge, (a_ov.market.key, 1, 0), 1, ts_ms),
                          b_ov.market.key: (b_ov, vb_ok, (b_ov.market.key, 1, 0), 1, ts_ms),
                      }, token_factory=ws_books.BookToken)
        self.assertIsNone(bus_ov.pop(NOW))
        # 而卖侧真正使用 ma_hi 时，OverflowError("float_overflow") 仍必须抛出！
        va_ok = make_view('100', '101', ts_ms)
        vb_huge_ask = make_view('100', '1e400', ts_ms)
        with self.assertRaisesRegex(OverflowError, 'float_overflow'):
            bus_ov.update(a_ov.market.key, NOW, None, NOW,
                          fast_snap={
                              a_ov.market.key: (a_ov, va_ok, (a_ov.market.key, 1, 0), 1, ts_ms),
                              b_ov.market.key: (b_ov, vb_huge_ask, (b_ov.market.key, 1, 0), 1, ts_ms),
                          }, token_factory=ws_books.BookToken)

        # 6) MAJOR-1 回归：并发 compile() 替换图后，陈旧 fast_snap 不得重放到新图并错误清除新图活跃越线！
        c = _inst('okx', 'ETH', 'ETH-USDT-SWAP', tick='0.01')
        ck = c.market.key
        bus_conc = CandidateBus(enter_bps=5.0, exit_bps=1.0, debounce_bps=0.5)
        bus_conc.compile([a, b])
        vc_cross = make_view('100.20', '100.22', ts_ms)
        snap1 = snap_of(va0, vb0)

        # 用自定义 dict 拦截 snap1.get(bk) 在无锁读完首轮后、到达末尾判定前触发并发 compile([a, b, c]) 与 (ak, ck) 越线
        triggered = [False]

        class _RaceSnap(dict):
            def get(self, key, default=None):
                res = super().get(key, default)
                if not triggered[0] and key == bk:
                    triggered[0] = True
                    bus_conc.compile([a, b, c])
                    bus_conc.update(ck, NOW, None, NOW, fast_snap={
                        ak: (a, va0, (ak, 1, 0), 1, ts_ms),
                        bk: (b, vb0, (bk, 1, 0), 1, ts_ms),
                        ck: (c, vc_cross, (ck, 1, 0), 1, ts_ms),
                    }, token_factory=ws_books.BookToken)
                return res

        bus_conc.update(ak, NOW, None, NOW, fast_snap=_RaceSnap(snap1), token_factory=ws_books.BookToken)
        self.assertTrue(triggered[0])
        self.assertIn((ak, ck), bus_conc._pending)
        self.assertIn((ak, ck), bus_conc._crossings)
        self.assertTrue(bus_conc.has_active(ck))

    def test_ws_publish_top_unchanged_skips_only_when_inactive_and_reenqueues_when_active(self):
        a = _inst('binance', 'ETH', 'ETHUSDT', tick='0.01')
        b = _inst('bitget', 'ETH', 'ETHUSDT', tick='0.01')
        bus = CandidateBus(enter_bps=5.0, exit_bps=1.0, debounce_bps=0.5)
        ws = ws_books.WsBooks([a, b], bus=bus)
        shard_a, slot_a = ws._index[a.market.key]
        shard_b, slot_b = ws._index[b.market.key]
        feed_a = ws_books._Feed(ws, shard_a, object(), 1)
        feed_b = ws_books._Feed(ws, shard_b, object(), 1)
        st_a = ws_books._State(epoch=0, inst=a, ack=True)
        st_b = ws_books._State(epoch=0, inst=b, ack=True)
        feed_a.states[a.market.raw_symbol] = st_a
        feed_b.states[b.market.raw_symbol] = st_b
        shard_a.active, shard_b.active = feed_a, feed_b

        now = NOW
        ms = int((now - 0.1) * 1000)

        def view(bid, ask, q0='10', q1='20', ex_ms=ms):
            return ws_books.BookView(
                ((Decimal(bid), Decimal(q0)), (Decimal(bid) - Decimal('0.01'), Decimal(q1))),
                ((Decimal(ask), Decimal(q0)), (Decimal(ask) + Decimal('0.01'), Decimal(q1))),
                now - 0.05, ex_ms / 1000.0, 1, 0, exchange_ms=ex_ms,
            )

        with patch('tools.crossex_exec.ws_books.time.time', return_value=now):
            # 1) 非越线状态下，顶档价格未变仅二档/数量变动 -> 应当安全跳过 _update_candidates
            ws._publish(feed_a, a.market.raw_symbol, st_a, view('100.00', '100.02'))
            ws._publish(feed_b, b.market.raw_symbol, st_b, view('100.00', '100.02'))
            with patch.object(ws, '_update_candidates', wraps=ws._update_candidates) as spy:
                ws._publish(feed_b, b.market.raw_symbol, st_b, view('100.00', '100.02', q0='15', q1='25', ex_ms=ms + 5))
                self.assertEqual(spy.call_count, 0)

            # 2) 越线后消费掉队列（仍在 _crossings，had_active=True）：顶档价不变但深度变动 MUST 触发重算并重新入队！
            ws._publish(feed_b, b.market.raw_symbol, st_b, view('100.10', '100.12', q0='10', ex_ms=ms + 10))
            c1 = bus.pop(now)
            self.assertIsNotNone(c1)
            self.assertTrue(bus.has_active(b.market.key))
            with patch.object(ws, '_update_candidates', wraps=ws._update_candidates) as spy:
                ws._publish(feed_b, b.market.raw_symbol, st_b, view('100.10', '100.12', q0='50', ex_ms=ms + 15))
                self.assertEqual(spy.call_count, 1)
            c2 = bus.pop(now)
            self.assertIsNotNone(c2)

    def test_optp_inflight_round_prevents_backfill_and_inversion_full_scans(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'optp_inflight.db'
            store = Store(db_path)
            try:
                # 校验 WAL journal_size_limit 生效且 synchronous=FULL 保持不变
                self.assertEqual(store.db.execute('PRAGMA journal_size_limit').fetchone()[0], 16777216)
                self.assertEqual(store.db.execute('PRAGMA synchronous').fetchone()[0], 2)

                k = pair_key('BTC', 'binance', 'bitget')
                t0 = NOW - 30.0
                rows = [(k, int((t0 - i * SAMPLE_SECONDS) // SAMPLE_SECONDS), t0 - i * SAMPLE_SECONDS, f'{(i % 5) + 1}.5')
                        for i in range(40, -1, -1)]
                store.add_baseline_samples(rows, t0)

                clk = [t0]
                b = Baseline(store, clock=lambda: clk[0])
                # 首次 _record_states 建立缓存锚点（until = t0）
                b.record({}, ('BTC',), at=t0)
                anchor = b._cache.get(k)
                self.assertIsNotNone(anchor)
                self.assertEqual(anchor.until, t0)

                # 模拟新一轮 refresh_baselines(started = NOW) 在途期间（sample_quotes + add_baseline_samples + _record_states）：
                # 1) 在 add_baseline_samples 写入 NOW 样本前，主线程在同刻 NOW 与 NOW+2 并发调用 status()（含反向 buy > sell）
                with b.inflight_round(NOW):
                    clk[0] = NOW
                    st_same = b.status('BTC', 'bitget', 'binance', NOW, persist_unchanged=False)
                    self.assertEqual(b._cache.get(k).until, t0)
                    self.assertEqual(st_same['count'], 41)
                    clk[0] = NOW + 2.0
                    st_pre = b.status('BTC', 'binance', 'bitget', NOW + 2.0, persist_unchanged=False)
                    # 缓存锚点绝未被推高到 NOW+2
                    self.assertEqual(b._cache.get(k).until, t0)
                    self.assertEqual(st_pre['count'], 41)

                    # 2) add_baseline_samples 写入 at = NOW（< NOW+2！）
                    store.add_baseline_samples([(k, int(NOW // SAMPLE_SECONDS), NOW, '9.5')], NOW)

                    # 3) 主线程在 NOW+4 再次调用 status()：必须命中增量，零 6h 全扫！
                    sql_main = []
                    store.db.set_trace_callback(sql_main.append)
                    try:
                        st_mid = b.status('BTC', 'binance', 'bitget', NOW + 4.0, persist_unchanged=False)
                    finally:
                        store.db.set_trace_callback(None)
                    self.assertEqual(st_mid['count'], 42)
                    self.assertEqual(st_mid['latest_at'], NOW)
                    # 缓存仍锚定在 t0（未倒挂到 NOW+4）
                    self.assertEqual(b._cache.get(k).until, t0)
                    # 主线程未触发 6h 全量扫表（since = NOW+4-21600 不应出现在 baseline_samples 查询）
                    self.assertFalse(any('baseline_samples' in s and str(NOW + 4.0 - WINDOW_SECONDS) in s for s in sql_main))

                    # 4) _record_states(now = NOW) 运行：100% 命中 batch_inc 增量，零 6h 全扫，并推进锚点至 NOW！
                    with store.baseline_reader() as reader:
                        sql_rec = []
                        reader.db.set_trace_callback(sql_rec.append)
                        try:
                            b._record_states(('BTC',), NOW, lambda: True, reader)
                        finally:
                            reader.db.set_trace_callback(None)
                    self.assertEqual(b._cache.get(k).until, NOW)
                    self.assertEqual(b._cache.get(k).stats['count'], 42)
                    # 无任何逐键 6h 全量扫描（仅有批量 WHERE at>? AND at<=? 与 zero_keys probe）
                    self.assertFalse(any(f"pair_key='{k}'" in s and 'baseline_samples' in s for s in sql_rec))
            finally:
                store.close()

    def test_optp_bounds_cache_tracking_churn_and_exchange_fast_routing(self):
        a = _inst('binance', 'SOL', 'SOLUSDT', tick='0.01')
        b = _inst('bitget', 'SOL', 'SOLUSDT', tick='0.01')
        ak, bk = a.market.key, b.market.key
        bus = CandidateBus(enter_bps=5.0, exit_bps=1.0, debounce_bps=0.5)
        bus.compile([a, b])

        ts_ms = int(NOW * 1000)

        def mv(bid, ask, q='10'):
            return ws_books.BookView(
                ((Decimal(bid), Decimal(q)),),
                ((Decimal(ask), Decimal(q)),),
                NOW, ts_ms / 1000.0, 1, 0, exchange_ms=ts_ms,
            )

        def snap_of(va, vb, ra=1, rb=1):
            return {
                ak: (a, va, (ak, 1, 0), ra, ts_ms),
                bk: (b, vb, (bk, 1, 0), rb, ts_ms),
            }

        # 1) 首次越线入队：_active_ver +1，bounds_cache 填充
        v0 = bus._active_ver
        va1, vb1 = mv('100.00', '100.01', '10'), mv('100.20', '100.22', '10')
        bus.update(bk, NOW, None, NOW, fast_snap=snap_of(va1, vb1, 1, 1), token_factory=ws_books.BookToken)
        self.assertEqual(bus._active_ver, v0 + 1)
        self.assertIn((ak, bk), bus._bounds_cache)
        c1 = bus.pop(NOW)
        self.assertIsNotNone(c1)

        # 2) 顶档价格不变仅数量变化再次入队：反向边 (bk, ak) 首次在 active=True 时填入 bounds_cache，
        # 随后再次深度变动必须 0 次 math.nextafter 且不递增 _active_ver！
        va1_q = mv('100.00', '100.01', '25')
        bus.update(ak, NOW, None, NOW, depth_changed=True, changed=True,
                   fast_snap=snap_of(va1_q, vb1, 2, 1), token_factory=ws_books.BookToken)
        self.assertEqual(bus._active_ver, v0 + 1)
        c2 = bus.pop(NOW)
        self.assertIsNotNone(c2)
        self.assertEqual(c2.bounds, c1.bounds)

        va1_q2 = mv('100.00', '100.01', '35')
        with patch('tools.crossex_exec.trigger_bus.math.nextafter', wraps=math.nextafter) as spy_na:
            bus.update(ak, NOW, None, NOW, depth_changed=True, changed=True,
                       fast_snap=snap_of(va1_q2, vb1, 3, 1), token_factory=ws_books.BookToken)
            self.assertEqual(spy_na.call_count, 0)
        self.assertEqual(bus._active_ver, v0 + 1)
        c3 = bus.pop(NOW)
        self.assertIsNotNone(c3)
        self.assertEqual(c3.bounds, c1.bounds)

        # 3) 跌破 exit_bps 后同步清理 _active_by_key，且再次空更新不触发冗余 _untrack
        va_flat, vb_flat = mv('100.00', '100.02'), mv('100.00', '100.02')
        bus.update(bk, NOW, None, NOW, fast_snap=snap_of(va_flat, vb_flat, 2, 2), token_factory=ws_books.BookToken)
        self.assertFalse(bus.has_active(ak))
        self.assertFalse(bus.has_active(bk))
        with patch.object(bus, '_untrack_pair_locked', wraps=bus._untrack_pair_locked) as spy_untrack:
            bus.update(bk, NOW, None, NOW, fast_snap=snap_of(va_flat, vb_flat, 2, 3), token_factory=ws_books.BookToken)
            self.assertEqual(spy_untrack.call_count, 0)

        # 4) binance / okx / bitget 快路径路由仍严格拦截 error / code / success=False，且正常数据帧走快路径
        c = _inst('okx', 'SOL', 'SOL-USDT-SWAP', tick='0.01')
        ws = ws_books.WsBooks([a, b, c])
        shard_a, _ = ws._index[ak]
        feed_a = ws_books._Feed(ws, shard_a, object(), 1)
        with self.assertRaisesRegex(ws_books.ws_wire.ProtocolError, 'subscription_rejected'):
            feed_a.handle(ws_books.ws_wire.Frame(1, '{"stream":"solusdt@depth5@100ms","code":-1,"data":{}}', NOW, NOW, 1))
        with patch.object(feed_a, '_ack', wraps=feed_a._ack) as spy_ack:
            feed_a.handle(ws_books.ws_wire.Frame(1, '{"stream":"solusdt@depth5@100ms","data":{"s":"SOLUSDT","u":1,"T":1796450000000,"b":[["100","1"]],"a":[["101","1"]]}}', NOW, NOW, 1))
            self.assertEqual(spy_ack.call_count, 0)
        shard_b, _ = ws._index[bk]
        feed_b = ws_books._Feed(ws, shard_b, object(), 1)
        with self.assertRaisesRegex(ws_books.ws_wire.ProtocolError, 'subscription_rejected'):
            feed_b.handle(ws_books.ws_wire.Frame(1, '{"data":[],"error":"bad"}', NOW, NOW, 1))
        shard_c, _ = ws._index[c.market.key]
        feed_c = ws_books._Feed(ws, shard_c, object(), 1)
        with self.assertRaisesRegex(ws_books.ws_wire.ProtocolError, 'subscription_rejected'):
            feed_c.handle(ws_books.ws_wire.Frame(1, '{"arg":{"channel":"books5","instId":"SOL-USDT-SWAP"},"data":[],"success":false}', NOW, NOW, 1))
        with patch.object(feed_c, '_ack', wraps=feed_c._ack) as spy_ack_c:
            feed_c.handle(ws_books.ws_wire.Frame(1, '{"arg":{"channel":"books5","instId":"SOL-USDT-SWAP"},"data":[{"ts":"1796450000000","bids":[["100","1"]],"asks":[["101","1"]]}]}', NOW, NOW, 1))
            self.assertEqual(spy_ack_c.call_count, 0)

    def test_optq_zero_verified_skips_repeat_probes_and_invalidates_on_insert_and_wal_truncates(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'optq.db'
            store = Store(db_path)
            try:
                k_empty = pair_key('DOGE', 'binance', 'bitget')
                k_legacy = pair_key('XRP', 'binance', 'bitget')
                # 1) 构造预触发器遗留行（rev == (0,0,None) 但 baseline_samples 中有旧行）：绝不可进入 zero_verified！
                store.db.execute('DROP TRIGGER baseline_insert')
                store.db.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)',
                                 (k_legacy, int((NOW - 40000) // SAMPLE_SECONDS), NOW - 40000, '3.0'))
                store.db.execute('''CREATE TRIGGER baseline_insert AFTER INSERT ON baseline_samples BEGIN
                    INSERT INTO baseline_revision(pair_key,inserted) VALUES (NEW.pair_key,1)
                    ON CONFLICT(pair_key) DO UPDATE SET inserted=inserted+1;
                END''')

                b = Baseline(store, clock=lambda: NOW)
                # 第 1 轮：k_empty 进入 zero_verified，k_legacy 因全局探针非空不进入 zero_verified
                b.record({}, ('DOGE', 'XRP'), at=NOW)
                self.assertIn(k_empty, b._zero_verified)
                self.assertNotIn(k_legacy, b._zero_verified)

                # 第 2 轮：仅查 k_empty，必须零 baseline_samples SQL 探测！
                with store.baseline_reader() as reader:
                    with reader.snapshot():
                        sqls = []
                        reader.db.set_trace_callback(sqls.append)
                        try:
                            out = list(reader.iter_baseline_windows(
                                [k_empty], NOW - WINDOW_SECONDS, NOW, {}, zero_verified=b._zero_verified))
                        finally:
                            reader.db.set_trace_callback(None)
                self.assertEqual(out, [(k_empty, (0, 0, None), False, [])])
                self.assertFalse(any('baseline_samples' in s for s in sqls))

                # 2) k_empty 写入首个样本后，baseline_insert 递增 rev[0]，自动移出 zero_verified 并读回真实样本
                t2 = NOW + SAMPLE_SECONDS
                store.add_baseline_samples([(k_empty, int(t2 // SAMPLE_SECONDS), t2, '12.5')], t2)
                with store.baseline_reader() as reader:
                    with reader.snapshot():
                        out2 = list(reader.iter_baseline_windows(
                            [k_empty], t2 - WINDOW_SECONDS, t2, {}, zero_verified=b._zero_verified))
                self.assertNotIn(k_empty, b._zero_verified)
                self.assertEqual(out2[0][3], [(t2, '12.5')])

                # 3) bases 缩容时 _zero_verified 同步裁剪
                k_drop = pair_key('DOGE', 'binance', 'okx')
                self.assertIn(k_drop, b._zero_verified)
                b.record({}, ('XRP',), at=t2)
                self.assertNotIn(k_drop, b._zero_verified)

                # 4) 外部 ro 读者持快照时 checkpoint_wal 零阻塞返回且恢复 busy_timeout=5000
                wal_path = Path(str(db_path) + '-wal')
                for i in range(20):
                    store.set_meta(f'optq_pad_{i}', 'x' * 4096)
                self.assertGreater(wal_path.stat().st_size, 0)
                ro = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, isolation_level=None)
                try:
                    ro.execute('BEGIN')
                    ro.execute('SELECT count(*) FROM meta').fetchone()
                    store.checkpoint_wal()
                    self.assertEqual(store.db.execute('PRAGMA busy_timeout').fetchone()[0], 5000)
                finally:
                    ro.execute('ROLLBACK')
                    ro.close()

                # 5) 无读者时将非空 WAL 截断为 0 字节，且不破坏 synchronous=FULL
                store.checkpoint_wal()
                self.assertEqual(wal_path.stat().st_size, 0)
                self.assertEqual(store.db.execute('PRAGMA synchronous').fetchone()[0], 2)
                self.assertEqual(store.meta('optq_pad_19'), 'x' * 4096)
            finally:
                store.close()
            # 关闭并删除库文件后调用 checkpoint_wal 不重建文件也不抛错
            for suf in ('', '-wal', '-shm'):
                p = Path(str(db_path) + suf)
                if p.exists():
                    p.unlink()
            store.checkpoint_wal()
            self.assertFalse(db_path.exists())


if __name__ == '__main__':
    unittest.main()

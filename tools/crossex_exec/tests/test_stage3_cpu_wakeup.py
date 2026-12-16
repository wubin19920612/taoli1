"""阶段 3A（WP-1 ~ WP-4B）8 组零假阴性、锁序与退化对抗回归套件。

覆盖蓝图 D:\\知识库\\30-投资与研究\\taoli1\\blueprints\\crossex-stage3-cpu-wakeup-v1.md 第七节全部 8 组门禁：
1. 冷币刷费 / 未过期同费率续期零清 WS 地板；
2. WS 费率下降精准清除受影响边 + 拓扑晋升竞态防锁死高地板；
3. 费率从缺失/过期恢复即时清 actual_fee_missing_or_stale 抑制并唤醒静态盘口；
4. 压缩热键零 floor_refresh 活锁 + CAS 晋升保留 token/reversed_stats + exec-baseline 在途只读内存滑窗；
5. set_pair_floors 竞态失败与空地板有界短退避消灭 10s 黑窗；
6. Class A 抑制绝不吞 10m structural_spread 脉冲、解除抑制后静止盘口零死锁即刻唤醒、method_unhooked 旁路、无锁 _stale_floors 失活；
7. decode_book_batch_fast / _LazyBookView / 顶档 bytes 缓存 / MdBooks 三段批量锁 + 同批两帧瞬时深度击穿 maker_urgent & adverse_fault 零漏报 + 非法顶档值隔离；
8. CROSSEX_STAGE3_PERF_FAST_PATH=0 100% 退化 + WP-4B 增量基线缓存全边界（写入/裁剪/回滚/外部连接 data_version/原始 SQL 绕过）。
"""
from array import array
from dataclasses import replace
from decimal import Decimal
import os
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.crossex_exec import _md_layout as L, engine as engine_mod, policy
from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.baseline import Baseline, WINDOW_SECONDS, pair_key
from tools.crossex_exec.baseline_cache import WindowCache, arithmetic_context
from tools.crossex_exec.md_books import MdBooks, _LazyBookView
from tools.crossex_exec.md_link import ProtocolError, decode_book_batch, decode_book_batch_fast
from tools.crossex_exec.prewarm import Prewarmer
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import Candidate, CandidateBus, _Suppression
from tools.crossex_exec.ws_books import BookToken
from tools.crossex_exec.ws_residency import ResidencyPlanner, _PlanQuotes, build_pair_baseline_keys, collect_baseline_keys


NOW = 250_000.0


def _inst(exchange: str, base: str, quote: str = 'USDT', tick: str = '0.01', contract_size: str = '1'):
    raw = f'{base}{quote}'
    return policy.Instrument(
        market=Market(exchange, 'future', raw),
        spec=Spec(base, quote, contract_size, '0.001', '0.001', '5', '1', '100000'),
        symbol=raw,
        tick=tick,
        category='crypto',
    )


def _pack_top_record(
    idx: int,
    slot_epoch: int,
    rust_se: int,
    flags: int,
    rev: int,
    recv_mono_ns: int,
    recv_wall_ns: int,
    exch_ms: int,
    bids: list[tuple[bytes, bytes]],
    asks: list[tuple[bytes, bytes]],
) -> bytes:
    hdr = L.TOP_RECORD_HEADER_STRUCT.pack(
        idx, slot_epoch, rust_se, L.RECORD_KIND_TOP, flags, rev,
        recv_mono_ns, recv_wall_ns, exch_ms, rev, len(bids), len(asks),
    )
    body = bytearray()
    for px, qty in bids:
        body.append(len(px))
        body.extend(px)
        body.append(len(qty))
        body.extend(qty)
    for px, qty in asks:
        body.append(len(px))
        body.extend(px)
        body.append(len(qty))
        body.extend(qty)
    raw = hdr + bytes(body)
    rem = len(raw) % 8
    if rem:
        raw += b'\x00' * (8 - rem)
    return raw


def _pack_touch_record(
    idx: int,
    slot_epoch: int,
    rust_se: int,
    flags: int,
    rev: int,
    recv_mono_ns: int,
    recv_wall_ns: int,
    exch_ms: int,
) -> bytes:
    return L.TOUCH_RECORD_STRUCT.pack(
        idx, slot_epoch, rust_se, L.RECORD_KIND_TOUCH, flags, rev,
        recv_mono_ns, recv_wall_ns, exch_ms, rev,
    )


def _pack_batch(batch_mono_ns: int, record_blobs: list[bytes], batch_flags: int = 0) -> bytes:
    hdr = L.BATCH_HEADER_STRUCT.pack(batch_mono_ns, len(record_blobs), batch_flags)
    return hdr + b''.join(record_blobs)


def _seed_baseline_rows(store: Store, key: str, end_at: float, *, count: int = 720, spacing: float = 30.0, bps: str = '0'):
    start = end_at - (count - 1) * spacing
    rows = [(key, int((start + i * spacing) // 30), start + i * spacing, bps) for i in range(count)]
    store.add_baseline_samples(rows, end_at, prune=False)


class Stage3WP1AndWP4ATests(unittest.TestCase):
    """覆盖对抗组 ①、②、③、④、⑤。"""

    def setUp(self):
        self._env = patch.dict(os.environ, {
            'CROSSEX_STAGE3_PERF_FAST_PATH': '1',
            'CROSSEX_OPTW_P4B_FAST_PATH': '1',
            'CROSSEX_OPTW_P4A_FAST_PATH': '1',
            'CROSSEX_OPTW2_BUS_FLOOR_F1_MODE': 'live',
            'CROSSEX_OPTW_BASELINE_CACHE_COMPRESS': '1',
            'CROSSEX_MAX_LEG_USD': '15',
        })
        self._env.start()
        self.addCleanup(self._env.stop)

        self.now = [NOW]
        self.clock = lambda: self.now[0]
        self.eth_bn = _inst('binance', 'ETH')
        self.eth_bg = _inst('bitget', 'ETH')
        self.btc_bn = _inst('binance', 'BTC')
        self.btc_bg = _inst('bitget', 'BTC')
        self.cold_sol = _inst('bitget', 'SOL')

        self.cross_rows = [
            dict(exchange_type='BINANCE', future_taker_fee='.00035', future_maker_fee='.00014', special_fee_list=[]),
        ]
        self.bg_rates = {
            'ETHUSDT': ('.0006', '.0002'),
            'BTCUSDT': ('.0006', '.0002'),
            'SOLUSDT': ('.0006', '.0002'),
        }

        def bg_fee_rates(sym):
            return self.bg_rates[sym]

        self.bitget = SimpleNamespace(
            fee=lambda sym: self.bg_rates[sym][0],
            maker_fee=lambda sym: self.bg_rates[sym][1],
            fee_rates=bg_fee_rates,
        )
        self.accounts = Accounts(SimpleNamespace(fees=lambda: list(self.cross_rows)), self.bitget, clock=self.clock)
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.values = {k: rule['default'] for k, rule in SCHEMA.items()}
        self.values.update(
            min_excess_bps=10, min_target_net_bps=4, convergence_fraction=.7,
            maker_enabled=1, order_usd_max=15, max_total_open_usd=300, maker_hedge_buffer_bps=3,
        )
        self.engine = engine_mod.Engine(self.store, None, self.accounts, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.engine.settings.read = lambda: dict(version=1, values=self.values)

        self.bus = CandidateBus()
        self.bus.compile([self.eth_bn, self.eth_bg, self.btc_bn, self.btc_bg])
        self.engine.ws_books = SimpleNamespace(bus=self.bus)
        self.accounts.fees([self.eth_bn, self.eth_bg, self.btc_bn, self.btc_bg], refresh_leverage=False)

        self.eth_key = self.engine._floor_edge_key([self.eth_bn, self.eth_bg])[0]
        self.btc_key = self.engine._floor_edge_key([self.btc_bn, self.btc_bg])[0]
        for key in (self.eth_key, self.btc_key):
            _seed_baseline_rows(self.store, key, NOW)
            self.engine.baseline._cache.pin_hot_keys({self.eth_key, self.btc_key})
        with self.store.baseline_reader() as reader:
            self.engine.baseline._record_key_states([self.eth_key, self.btc_key], NOW, lambda: True, reader, pipeline=True)

    def test_01_cold_coin_fee_refresh_and_same_rate_renewal_zero_floor_clear(self):
        """对抗组 ①：冷币刷费与未过期同费率续期 0 清 WS 地板、0 唤醒，且兼容旧 fee_version / 无参回调。"""
        self.engine.sync_bus_floors()
        self.assertEqual(self.bus.floor_metrics(NOW)['valid'], 4)
        legacy_hits = []
        self.accounts.register_fee_change_callback(lambda: legacy_hits.append(self.accounts.fee_version))

        with patch.object(self.bus, 'clear_pair_floors', wraps=self.bus.clear_pair_floors) as clear_spy, \
                patch.object(self.bus.hub, 'notify', wraps=self.bus.hub.notify) as wake_spy:
            # 1) 冷币 SOL 新增刷费
            self.accounts.fees([self.cold_sol], refresh_leverage=False)
            self.assertEqual(clear_spy.call_count, 0)
            self.assertEqual(wake_spy.call_count, 0)
            self.assertEqual(self.bus.floor_metrics(NOW)['valid'], 4)
            self.assertEqual(len(legacy_hits), 1)

            # 2) WS 币 ETH 未过期同费率续期（仅刷新 captured_at）
            self.now[0] += 120.0
            self.accounts.fees([self.eth_bn, self.eth_bg], refresh_leverage=False)
            self.assertEqual(clear_spy.call_count, 0)
            self.assertEqual(wake_spy.call_count, 0)
            self.assertEqual(self.accounts.fee_rate_ver(self.eth_bg.market.key), 0)
            self.assertEqual(len(legacy_hits), 2)

    def test_02_ws_fee_drop_targeted_clear_and_promotion_race_abort(self):
        """对抗组 ②：WS 费率下降仅清除受影响边（BTC 地板纹丝不动）+ 并发降费中止旧高地板提交（防拓扑晋升锁死）。"""
        self.engine.sync_bus_floors()
        self.assertEqual(self.bus.floor_metrics(NOW)['valid'], 4)
        eth_pair = (self.eth_bn.market.key, self.eth_bg.market.key)
        eth_rev = (self.eth_bg.market.key, self.eth_bn.market.key)
        btc_pair = (self.btc_bn.market.key, self.btc_bg.market.key)
        btc_rev = (self.btc_bg.market.key, self.btc_bn.market.key)
        old_eth_floor = self.bus._pair_floors[eth_pair][0]
        old_btc_floor = self.bus._pair_floors[btc_pair][0]

        # 仅 ETH bitget 费率下降 -> 仅清除 ETH 双向 2 边，BTC 双向 2 边保留
        self.bg_rates['ETHUSDT'] = ('.0001', '.0000')
        self.accounts.fees([self.eth_bg], refresh_leverage=False)
        self.assertNotIn(eth_pair, self.bus._pair_floors)
        self.assertNotIn(eth_rev, self.bus._pair_floors)
        self.assertIn(btc_pair, self.bus._pair_floors)
        self.assertIn(btc_rev, self.bus._pair_floors)
        self.assertEqual(self.bus._pair_floors[btc_pair][0], old_btc_floor)
        self.assertEqual(self.bus.floor_metrics(NOW)['valid'], 2)

        # 拓扑晋升/发布竞态：在 _sync_bus_floors 采样后、set_pair_floors 提交前，ETH 再次降费 -> 必须返回 False 中止旧高地板
        self.bg_rates['ETHUSDT'] = ('.0006', '.0002')
        self.accounts.fees([self.eth_bg], refresh_leverage=False)
        orig_set = self.bus.set_pair_floors
        committed_flags = []

        def race_set(*args, **kwargs):
            # 模拟提交前冷币刷费不影响，但若 WS 腿降费则中止
            self.bg_rates['ETHUSDT'] = ('.00005', '.0000')
            self.accounts.fees([self.eth_bg], refresh_leverage=False)
            ok = orig_set(*args, **kwargs)
            committed_flags.append(ok)
            return ok

        with patch.object(self.bus, 'set_pair_floors', side_effect=race_set):
            self.engine.sync_bus_floors()
        self.assertEqual(committed_flags, [False])
        self.assertEqual(self.engine._last_floor_sync_meta[0], False)
        self.assertNotIn(eth_pair, self.bus._pair_floors)

        # 下一拍发布新低地板，确认低于 old_eth_floor
        self.engine.sync_bus_floors()
        self.assertLess(self.bus._pair_floors[eth_pair][0], old_eth_floor)

        # 对比验证：在 set_pair_floors 提交前仅有冷币刷费，绝不中止 WS 地板提交！
        committed_cold = []

        def cold_race_set(*args, **kwargs):
            self.accounts.fees([self.cold_sol], refresh_leverage=False)
            ok = orig_set(*args, **kwargs)
            committed_cold.append(ok)
            return ok

        with patch.object(self.bus, 'set_pair_floors', side_effect=cold_race_set):
            self.engine.sync_bus_floors()
        self.assertEqual(committed_cold, [True])
        self.assertEqual(self.bus.floor_metrics(NOW)['valid'], 4)

    def test_03_fee_recovery_clears_actual_fee_suppression_without_wiping_lower_floor(self):
        """对抗组 ③：费率从缺失/过期恢复即时清 actual_fee_missing_or_stale 抑制 + 唤醒静止盘口 + 不清空旧低地板。"""
        eth_pair = (self.eth_bn.market.key, self.eth_bg.market.key)
        # 模拟静态高价差盘口镜像（按方向映射，确保反向为负价差不干扰断言）
        b_buy = Book([['100.00', '10']], [['100.01', '10']], NOW, NOW)
        b_sell = Book([['101.00', '10']], [['101.01', '10']], NOW, NOW)
        token = BookToken((('e1', 1, 1), ('e2', 1, 1)), (NOW, NOW), (1, 1))
        by_key = {self.eth_bn.market.key: b_buy, self.eth_bg.market.key: b_sell}
        read_books = lambda legs, now, **kw: ((by_key[legs[0].market.key], by_key[legs[1].market.key]), token)
        self.bus.compile([self.eth_bn, self.eth_bg], read_books=read_books)

        # 撤销 ETH bitget 费率，先发布 F0 低地板
        self.bg_rates['ETHUSDT'] = ('bad', 'bad')
        self.accounts.fees([self.eth_bg], refresh_leverage=False)
        self.engine.sync_bus_floors()
        f0_floor = self.bus._pair_floors[eth_pair][0]
        self.assertGreater(f0_floor, 0.0)

        # 写入 actual_fee_missing_or_stale 抑制（模拟 P0-4）
        sup = _Suppression(
            reason='actual_fee_missing_or_stale',
            until_wall=NOW + 30.0,
            until_mono=time.monotonic() + 30.0,
            epochs=token.epochs,
            token=(),
            min_wall=NOW,
        )
        self.assertTrue(self.bus.suppress_pair(eth_pair, sup))
        self.assertEqual(self.bus.suppression_count(), 1)

        # 恢复 ETH bitget 有效费率：应立即清除抑制并通过 _relaxed 唤醒静态盘口，且不清除既有 F0 低地板、同时发 floor_refresh
        self.bg_rates['ETHUSDT'] = ('.0006', '.0002')
        with patch.object(self.bus, 'clear_pair_floors', wraps=self.bus.clear_pair_floors) as clear_spy, \
                patch.object(self.bus.hub, 'notify', wraps=self.bus.hub.notify) as wake_spy:
            self.accounts.fees([self.eth_bg], refresh_leverage=False)
            self.assertEqual(clear_spy.call_count, 0)
            self.assertIn(eth_pair, self.bus._pair_floors)
            self.assertEqual(self.bus.suppression_count(), 0)
            wake_kinds = [call.args[0] for call in wake_spy.call_args_list]
            self.assertIn('floor_refresh', wake_kinds)
            self.assertIn('candidate', wake_kinds)
        popped = self.bus.pop(NOW)
        self.assertIsNotNone(popped)
        self.assertEqual((popped.buy_key, popped.sell_key), eth_pair)

    def test_04_compressed_hotkey_no_livelock_cas_promotion_and_inflight_transient_slide(self):
        """对抗组 ④：压缩热键 peek_meta 零解压 + CAS 晋升保 token/reversed_stats 不驱逐热键 + inflight 只读滑窗发地板。"""
        # 1) 构造冷压缩条目后 pin 为热键，验证 peek_meta 零解压、get() CAS 晋升且保留 token 与 reversed_stats
        cache = WindowCache(budget=200_000)
        stamps = array('d', (NOW - 30 * (64 - i) for i in range(64)))
        vals = ['1.5'] * 64
        stats = dict(baseline_bps='1.5', mad_bps='0', count=64, first_at=stamps[0], latest_at=stamps[-1])
        cache.put_columns('HOT|binance|bitget', stamps[0], stamps[-1], (64, 0, None), stamps, vals, stats, no_future=True)
        cache.put_columns('COLD|binance|bitget', stamps[0], stamps[-1], (64, 0, None), stamps, vals, stats, no_future=True)
        orig_hot = cache.entries['HOT|binance|bitget']
        self.assertTrue(bool(orig_hot.compressed))
        cache.put_reversed(
            'HOT|binance|bitget', orig_hot.revision, orig_hot.context,
            dict(baseline_bps='-1.5', mad_bps='0'), payload=orig_hot.compressed, token=orig_hot.token,
        )
        orig_hot = cache.entries['HOT|binance|bitget']
        self.assertIsNotNone(orig_hot.reversed_stats)
        cache.pin_hot_keys({'HOT|binance|bitget'})

        with patch('tools.crossex_exec.baseline_cache._unpack_cold_window',
                   wraps=__import__('tools.crossex_exec.baseline_cache', fromlist=['_unpack_cold_window'])._unpack_cold_window) as unpack_spy:
            meta = cache.peek_meta('HOT|binance|bitget')
            self.assertIsNotNone(meta)
            self.assertTrue(meta.compressed and meta.has_stamps)
            self.assertEqual(unpack_spy.call_count, 0)

            # 首次 get 解压并 CAS 晋升；第二次 get 零解压
            w1 = cache.get('HOT|binance|bitget')
            self.assertEqual(unpack_spy.call_count, 1)
            promoted = cache.entries['HOT|binance|bitget']
            self.assertFalse(bool(promoted.compressed))
            self.assertIs(promoted.token, orig_hot.token)
            self.assertEqual(promoted.reversed_stats, orig_hot.reversed_stats)
            self.assertEqual(promoted.since, orig_hot.since)
            self.assertEqual(promoted.until, orig_hot.until)
            self.assertEqual(promoted.no_future, orig_hot.no_future)

            w2 = cache.get('HOT|binance|bitget')
            self.assertEqual(unpack_spy.call_count, 1)
            self.assertEqual(w1.stats, w2.stats)

        # 超预算时 CAS 晋升仅驱逐非热冷键、绝不驱逐热键
        tight_cache = WindowCache(budget=16_000)
        tight_cache.put_columns('H1|binance|bitget', stamps[0], stamps[-1], (64, 0, None), stamps, vals, stats, no_future=True)
        tight_cache.put_columns('H2|binance|bitget', stamps[0], stamps[-1], (64, 0, None), stamps, vals, stats, no_future=True)
        tight_cache.pin_hot_keys({'H1|binance|bitget', 'H2|binance|bitget'})
        _ = tight_cache.get('H1|binance|bitget')
        self.assertIn('H1|binance|bitget', tight_cache.entries)
        self.assertIn('H2|binance|bitget', tight_cache.entries)
        self.assertEqual(tight_cache.hot_evictions, 0)

        # 2) 滑窗保底 >=1 键推进（彻底消灭 (0, True) 零进展活锁）
        entry_eth = self.engine.baseline._cache.get(self.eth_key)
        t_later = entry_eth.stats['first_at'] + WINDOW_SECONDS + 5.0
        self.now[0] = t_later
        slid, more = self.engine.baseline.slide_cached_for_floors(
            {self.eth_key: True, self.btc_key: True}, t_later, budget_seconds=0.0,
        )
        self.assertGreaterEqual(slid, 1)
        self.assertTrue(more)

        # 3) exec-baseline 在途期间：不污染 WindowCache，且分片预算超时后下一拍跳过 _transient_floor_cache 已滑键，零活锁收敛并全部发布！
        entry_eth2 = self.engine.baseline._cache.get(self.eth_key)
        entry_btc = self.engine.baseline._cache.get(self.btc_key)
        t_inflight = max(entry_eth2.stats['first_at'], entry_btc.stats['first_at']) + WINDOW_SECONDS + 5.0
        self.now[0] = t_inflight
        with self.engine.baseline.inflight_round(t_inflight - 1.0):
            # 确认默认无 transient_out 保持旧行为 (0, False)
            self.assertEqual(self.engine.baseline.slide_cached_for_floors({self.btc_key: True}, t_inflight), (0, False))
            # 经 sync_bus_floors(slide_budget_seconds=0.0) 触发分片预算提前让出：第 1 拍滑 1 键并返回 more=True；第 2 拍跳过已滑键完成第 2 键并收敛 more=False！
            m1 = self.engine.sync_bus_floors(slide_budget_seconds=0.0)
            self.assertTrue(m1)
            self.assertEqual(len(self.engine._transient_floor_cache), 1)
            m2 = self.engine.sync_bus_floors(slide_budget_seconds=0.0)
            self.assertFalse(m2)
            self.assertEqual(len(self.engine._transient_floor_cache), 2)
            # 第 3 拍在途静态命中零重滑直接返回 False，且 4 条边全部发布有效地板、WindowCache 原封不动
            with patch.object(self.engine.baseline, 'slide_cached_for_floors',
                              wraps=self.engine.baseline.slide_cached_for_floors) as slide_spy:
                self.assertFalse(self.engine.sync_bus_floors(slide_budget_seconds=0.0))
                self.assertEqual(slide_spy.call_count, 0)
            self.assertEqual(self.engine.baseline._cache.get(self.btc_key), entry_btc)
            self.assertEqual(self.bus.floor_metrics(t_inflight)['valid'], 4)
        # 在途退出后下一拍自动清空 _transient_floor_cache 并回归正常 WindowCache 滑窗
        self.assertFalse(self.engine.sync_bus_floors())
        self.assertEqual(len(self.engine._transient_floor_cache), 0)
        self.assertEqual(self.bus.floor_metrics(t_inflight)['valid'], 4)

    def test_05_refresh_floors_short_backoff_eliminates_10s_blackout(self):
        """对抗组 ⑤：set_pair_floors 竞态失败或空地板时走 0.25 -> 0.5 -> 1.0 -> 2.0s 有界短退避，消灭 10s 黑窗。"""
        coord = Phase3Coordinator.__new__(Phase3Coordinator)
        coord.engine = self.engine
        coord.ws = SimpleNamespace(bus=self.bus)
        coord._timings = dict(refresh_ms=[10.0], tick_ms=[5.0])
        coord._floor_empty_backoff_idx = 0

        # 模拟 set_pair_floors 持续竞态返回 False -> 退避序列 0.25, 0.5, 1.0, 2.0, 2.0
        delays = []
        with patch.object(self.bus, 'set_pair_floors', return_value=False), \
                patch('time.monotonic', return_value=1000.0):
            for _ in range(5):
                coord._refresh_floors()
                delays.append(round(coord._next_floor_refresh - 1000.0, 3))
        self.assertEqual(delays, [0.25, 0.5, 1.0, 2.0, 2.0])

        # 恢复正常发布后立即重置退避索引并回到正常到期调度
        with patch('time.monotonic', return_value=1000.0):
            coord._refresh_floors()
            self.assertEqual(coord._floor_empty_backoff_idx, 0)
            self.assertGreater(coord._next_floor_refresh - 1000.0, 2.0)


class Stage3WP2ClassASuppressionTests(unittest.TestCase):
    """覆盖对抗组 ⑥：纯 Class A 抑制、10m 脉冲零吞、静止盘口零死锁唤醒、method_unhooked 旁路、无锁 _stale_floors 失活。"""

    def setUp(self):
        self._env = patch.dict(os.environ, {
            'CROSSEX_STAGE3_PERF_FAST_PATH': '1',
            'CROSSEX_OPTW_REJECT_PREFLIGHT': '1',
            'CROSSEX_OPTW_P3_FAST_PATH': '1',
            'CROSSEX_OPTW_P4A_FAST_PATH': '1',
            'CROSSEX_OPTW_P4B_FAST_PATH': '1',
            'CROSSEX_OPTW2_BUS_FLOOR_F1_MODE': 'off',
            'CROSSEX_MAX_LEG_USD': '15',
        })
        self._env.start()
        self.addCleanup(self._env.stop)

        self.now = [NOW]
        self.clock = lambda: self.now[0]
        self.buy_i = _inst('binance', 'ETH')
        self.sell_i = _inst('bitget', 'ETH')
        self.legs = [self.buy_i, self.sell_i]
        self.pair = (self.buy_i.market.key, self.sell_i.market.key)

        self.b_buy = Book([['100.00', '10']], [['100.01', '10']], NOW, NOW)
        self.b_sell = Book([['101.00', '10']], [['101.01', '10']], NOW, NOW)
        self.epochs = (('e_buy', 1, 1), ('e_sell', 1, 1))
        self.token = BookToken(self.epochs, (NOW, NOW), (1, 1))
        self._books_by_key = {self.buy_i.market.key: self.b_buy, self.sell_i.market.key: self.b_sell}
        self._read_books = lambda legs, now, **kw: (
            (self._books_by_key[legs[0].market.key], self._books_by_key[legs[1].market.key]),
            self.token,
        )

        self.bus = CandidateBus()
        self.bus.compile(self.legs, read_books=self._read_books)

    def test_06a_suppression_clears_crossings_and_wakes_static_book_immediately(self):
        """写入/命中抑制原子清 _crossings（防防抖死锁）；解除抑制与无锁 _stale_floors 均立即唤醒静态盘口。"""
        # 1) 静态高价差先触发一次入队，建立 _crossings
        self.bus.update(self.pair[0], NOW, self._read_books, NOW)
        c1 = self.bus.pop(NOW)
        self.assertIsNotNone(c1)
        self.assertIn(self.pair, self.bus._crossings)

        # 2) 写入 Class A 抑制 -> 原子清除 _crossings/_pending；后续同价帧命中抑制绝不重建 _crossings
        sup = _Suppression(
            reason='funding_diff',
            until_wall=NOW + 30.0,
            until_mono=time.monotonic() + 30.0,
            epochs=self.epochs,
            token=(),
            min_wall=NOW,
            baseline_key='ETH|binance|bitget',
        )
        self.assertTrue(self.bus.suppress_pair(self.pair, sup))
        self.assertNotIn(self.pair, self.bus._crossings)
        self.assertNotIn(self.pair, self.bus._pending)

        self.bus.update(self.pair[0], NOW, self._read_books, NOW, changed=False, depth_changed=False)
        self.assertIsNone(self.bus.pop(NOW))
        self.assertNotIn(self.pair, self.bus._crossings)

        # 3) 事件解除抑制 -> 静态盘口（零新帧）经 _relaxed <1ms 即刻唤醒！
        removed = self.bus.clear_suppressions_for_keys((self.pair[1],), now=NOW)
        self.assertEqual(removed, 1)
        c2 = self.bus.pop(NOW)
        self.assertIsNotNone(c2)
        self.assertEqual((c2.buy_key, c2.sell_key), self.pair)

        # 4) 无锁 _stale_floors 失活验证：store.lock 场景仅调 enqueue_floor_invalidation（不拿 bus._lock）
        self.assertTrue(self.bus.suppress_pair(self.pair, sup))
        self.bus.floor_source_key = lambda legs: ('ETH|binance|bitget', False)
        self.bus.enqueue_floor_invalidation({'ETH|binance|bitget'})
        # 随后的 clear_pair_floors / update 排空 _stale_floors 立即清抑制并唤醒静态盘口
        self.bus.clear_pair_floors(pairs=(), now=NOW)
        self.assertEqual(self.bus.suppression_count(), 0)
        c3 = self.bus.pop(NOW)
        self.assertIsNotNone(c3)

    def test_06b_10m_structural_spread_pulse_and_class_b_never_suppressed_plus_unhook_bypass(self):
        """绝不吞 10m _top_pricing structural_spread 脉冲；绝不抑制 Class B；method_unhooked 自动旁路 _suppressed。"""
        store = Store(':memory:')
        self.addCleanup(store.close)
        cross = SimpleNamespace(fees=lambda: [dict(exchange_type='BINANCE', future_taker_fee='.00035', future_maker_fee='.00014')])
        bitget = SimpleNamespace(fee=lambda sym: '.0006', maker_fee=lambda sym: '.0002', fee_rates=lambda sym: ('.0006', '.0002'))
        accounts = Accounts(cross, bitget, clock=self.clock)
        accounts.fees(self.legs, refresh_leverage=False)
        market = SimpleNamespace(
            mapping={i.market.key: i for i in self.legs},
            clock=self.clock,
            cached_turnovers=lambda legs: ['5000000', '5000000'],
            lighter_routing=lambda: {},
        )
        eng = engine_mod.Engine(store, market, accounts, clock=self.clock)
        self.addCleanup(eng.close)
        eng.phase3_mode = 3
        eng.ws_markets = {i.market.key: i for i in self.legs}
        eng.ws_books = SimpleNamespace(
            bus=self.bus,
            check_books=self._read_books,
            read_books=self._read_books,
        )
        eng.prewarmer = Prewarmer(market, accounts, self.legs)
        # 注入健康 6h 基线与健康资费
        bkey = pair_key('ETH', 'binance', 'bitget')
        _seed_baseline_rows(store, bkey, NOW)
        with store.baseline_reader() as reader:
            eng.baseline._record_key_states([bkey], NOW, lambda: True, reader, pipeline=True)
        for inst in self.legs:
            k = inst.market.key
            eng.prewarmer.current[k] = dict(rate='0', next=NOW + 3600, interval=28800, captured_at=NOW)
            eng.prewarmer.history[k] = (NOW - 3600, NOW + 3600, ((NOW - 3600, dec('0')),))
            eng.prewarmer.oi[k] = dict(openInterest='10000', time=int(NOW * 1000))
            eng.prewarmer.oi_at[k] = NOW

        # 1) 验证 _stage3_suppression_active 对 method_unhooked 敏感：monkeypatch 任一方法立即旁路 _suppressed
        eng._ensure_bus_suppression_hooks(self.bus)
        self.assertTrue(eng._stage3_suppression_active())
        sup = _Suppression(
            reason='funding_diff',
            until_wall=NOW + 30.0,
            until_mono=time.monotonic() + 30.0,
            epochs=self.epochs,
            token=(
                eng.prewarmer.preflight_versions(self.pair),
                store.baseline_revision(bkey),
                accounts.fee_presence_versions(self.pair),
                eng.settings.read()['version'],
                eng._stop_epoch,
                (None, eng._stage3_env_limits_fp()),
                engine_mod.decimal_context_key(),
                eng.account_cache.version,
                store.meta_revision_only('pair_cooldowns'),
            ),
            min_wall=NOW,
            baseline_key=bkey,
        )
        self.assertTrue(self.bus.suppress_pair(self.pair, sup))
        # 未 monkeypatch 时，bus.update 静默跳过
        self.bus.update(self.pair[0], NOW, self._read_books, NOW)
        self.assertIsNone(self.bus.pop(NOW))
        # monkeypatch Prewarmer.funding 后，suppression_active_fn 返回 False -> 自动旁路 _suppressed 放行候选！
        with patch.object(eng.prewarmer, 'funding', wraps=eng.prewarmer.funding):
            self.assertFalse(eng._stage3_suppression_active())
            self.bus.update(self.pair[0], NOW, self._read_books, NOW)
            self.assertIsNotNone(self.bus.pop(NOW))
        self.bus.clear_suppressions(now=NOW, reevaluate=False)

        # 2) 验证 10m _top_pricing / _review_entry 抛出 structural_spread 与 Class B 绝不写入 _suppressed！
        cand = Candidate(*self.pair, NOW, NOW, NOW, (0.01, 0.01, 0.01), self.token, NOW, 0)
        for reject_reason in ('structural_spread', 'baseline_not_flat', 'review_rejected', 'top_skip', 'size_too_small'):
            with patch.object(eng, 'can_open', return_value=True), \
                    patch.object(eng, '_check_review_risk', return_value={}), \
                    patch.object(eng.accounts, 'check_instruments', return_value=None), \
                    patch.object(eng, '_review_entry', side_effect=AdmissionError(reject_reason)):
                eng._ws_recent.clear()
                eng.ingest_ws(cand, now=NOW)
            self.assertEqual(self.bus.suppression_count(), 0, f'{reject_reason} from _review_entry must NEVER suppress')

        # 3) 验证 6h 基线 state['blocked']==True 抛出的 structural_spread 允许写入 _suppressed，且解除 blocked 后经无锁 _stale_floors 自动失活
        st = store.baseline_state(bkey)
        store.save_baseline_state(dict(st, blocked=True))
        with patch.object(eng, 'can_open', return_value=True), \
                patch.object(eng, '_check_review_risk', return_value={}):
            eng._ws_recent.clear()
            eng.ingest_ws(cand, now=NOW)
        self.assertEqual(self.bus.suppression_count(), 1)
        self.assertEqual(self.bus.get_suppression(self.pair, NOW).reason, 'structural_spread')
        # 解除 blocked -> store 写路径自动通知 _stale_floors，清抑制
        store.save_baseline_state(dict(st, blocked=False))
        self.assertIsNone(self.bus.get_suppression(self.pair, NOW))

        # 3b) 红队 P1 TOCTOU 复现：
        #   ① structural_spread 失败后、suppress_pair 写入前，并发 exec-baseline 写入 blocked=False（不改 baseline_revision）-> 必须拒绝写入过时抑制
        store.save_baseline_state(dict(st, blocked=True))
        orig_suppress = self.bus.suppress_pair

        def race_unblock(pair_arg, sup_arg, **kw):
            store.save_baseline_state(dict(st, blocked=False))
            return orig_suppress(pair_arg, sup_arg, **kw)

        with patch.object(eng, 'can_open', return_value=True), \
                patch.object(eng, '_check_review_risk', return_value={}), \
                patch.object(self.bus, 'suppress_pair', side_effect=race_unblock):
            eng._ws_recent.clear()
            eng.ingest_ws(cand, now=NOW)
        self.assertEqual(self.bus.suppression_count(), 0)

        #   ② actual_fee_missing_or_stale 失败后、suppress_pair 写入前，并发 accounts.fees 恢复费率 -> 必须拒绝写入过时抑制
        orig_fees_for = eng.fees_for

        def fail_then_recover_fees(*args, **kwargs):
            accounts.fees(self.legs, refresh_leverage=False)
            raise ValueError('actual_fee_missing_or_stale')

        with patch.object(eng, 'can_open', return_value=True), \
                patch.object(eng, '_check_review_risk', return_value={}), \
                patch.object(eng, 'fees_for', side_effect=fail_then_recover_fees):
            # 先制造一次 revoke 让 fee_presence_versions 相对调用后变化
            with accounts._fee_lock:
                old_snaps = dict(accounts.fee_snapshots)
                old_maker = dict(accounts.maker_fee_snapshots)
                accounts._publish_fee_snapshots_locked(
                    {k: v for k, v in old_snaps.items() if k != self.sell_i.market.key},
                    old_maker,
                )
            eng._ws_recent.clear()
            eng.ingest_ws(cand, now=NOW)
        self.assertEqual(self.bus.suppression_count(), 0)
        _ = orig_fees_for

        # 4) 验证 trigger_bus depth_changed=True 绕过 debounce 完整保留（绝不破坏 size_too_small 深度恢复唤醒）
        #    同时验证红队 P2：P4B=0 时 clear_suppressions _relaxed 仍可即时唤醒静态盘口
        with patch.dict(os.environ, {'CROSSEX_OPTW_P4B_FAST_PATH': '0'}):
            p2_sup = _Suppression('funding_diff', NOW + 30.0, time.monotonic() + 30.0, self.epochs, (), NOW)
            # P4B=0 下使用无 validator 的 bus 独立测试 clear_suppressions _relaxed
            raw_bus = CandidateBus()
            raw_bus.compile(self.legs, read_books=self._read_books)
            self.assertTrue(raw_bus.suppress_pair(self.pair, p2_sup))
            self.assertEqual(raw_bus.clear_suppressions(pairs=(self.pair,), now=NOW), 1)
            self.assertIsNotNone(raw_bus.pop(NOW))
        self.bus.update(self.pair[0], NOW, self._read_books, NOW)
        self.assertIsNotNone(self.bus.pop(NOW))
        # 同价差下 depth_changed=False 被 debounce 挡住，depth_changed=True 必须放行！
        self.bus.update(self.pair[0], NOW, self._read_books, NOW, depth_changed=False)
        self.assertIsNone(self.bus.pop(NOW))
        self.bus.update(self.pair[0], NOW, self._read_books, NOW, depth_changed=True)
        self.assertIsNotNone(self.bus.pop(NOW))


class Stage3WP3FastDecodeAndBatchLockTests(unittest.TestCase):
    """覆盖对抗组 ⑦：decode_book_batch_fast、_LazyBookView、顶档 bytes 缓存、三段锁、同批两帧 check_top 零漏报、非法顶档隔离。"""

    def setUp(self):
        self._env = patch.dict(os.environ, {
            'CROSSEX_STAGE3_PERF_FAST_PATH': '1',
            'CROSSEX_OPTW_P4B_FAST_PATH': '1',
        })
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_07a_decode_book_batch_fast_parity_and_fail_closed(self):
        """decode_book_batch_fast 与原 decode_book_batch 全字段一致且严格保留所有协议 fail-closed 报错。"""
        top_blob = _pack_top_record(
            1, 1, 7, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 10,
            1_000_000_000, int(NOW * 1e9), int(NOW * 1000),
            [(b'100.5', b'12.5'), (b'100.4', b'8')],
            [(b'100.6', b'9.25'), (b'100.7', b'15')],
        )
        touch_blob = _pack_touch_record(
            1, 1, 7, 0, 11, 1_100_000_000, int((NOW + 0.1) * 1e9), int((NOW + 0.1) * 1000),
        )
        payload = _pack_batch(1_200_000_000, [top_blob, touch_blob], batch_flags=3)
        m1, f1, r1 = decode_book_batch(payload)
        m2, f2, r2 = decode_book_batch_fast(payload)
        self.assertEqual((m1, f1), (m2, f2))
        self.assertEqual(len(r2), 2)
        t_rec = r2[0]
        self.assertEqual(t_rec[0], L.RECORD_KIND_TOP)
        self.assertEqual(t_rec[11], b'100.5')
        self.assertEqual(t_rec[12], b'100.6')

        # 惰性视图从 blob 构建：仅访问 raw_top_* 时零物化，访问 .bids/.asks 还原精确 Decimal 并支持 contract_size 缩放
        view = _LazyBookView.from_levels_blob(
            t_rec[13], t_rec[9], t_rec[10], t_rec[11], t_rec[12], Decimal('10'),
            received_at=NOW, exchange_at=NOW, shard_epoch=1, slot_epoch=1,
            exchange_ms=int(NOW * 1000), received_mono=1.0,
        )
        self.assertIsNone(view._bids)
        self.assertIsNone(view._raw_bids)
        touch_v = view.touch_copy(
            received_at=NOW + 0.1, exchange_at=NOW + 0.1, shard_epoch=1, slot_epoch=1,
            exchange_ms=int((NOW + 0.1) * 1000), received_mono=1.1,
        )
        self.assertIs(touch_v._levels_blob, view._levels_blob)
        self.assertEqual(view.bids, ((Decimal('100.5'), Decimal('125.0')), (Decimal('100.4'), Decimal('80'))))
        self.assertEqual(view.asks, ((Decimal('100.6'), Decimal('92.50')), (Decimal('100.7'), Decimal('150'))))

        # 截断 / 超 5 档 / 未知 kind / 缺 8 字节 padding 全部 fail-closed 抛 ProtocolError
        for bad in (payload[:8], payload[:-2], _pack_batch(0, [top_blob[:-1]])):
            with self.assertRaises(ProtocolError):
                decode_book_batch_fast(bad)
        over_levels = L.TOP_RECORD_HEADER_STRUCT.pack(
            1, 1, 7, L.RECORD_KIND_TOP, 0, 1, 1, 1, 1, 1, L.TOP_LEVELS_N + 1, 1,
        )
        with self.assertRaises(ProtocolError):
            decode_book_batch_fast(_pack_batch(0, [over_levels]))

    def test_07b_same_batch_two_frames_hedge_adverse_zero_miss_and_bad_top_isolated(self):
        """对抗组 ⑦ 核心：同批两帧（帧1瞬时深度击穿、帧2恢复）必锁存 maker_urgent & adverse_fault；非法顶档隔离不崩整批；顶档 bytes 缓存零物化；三段锁次数 <= 3。"""
        now = NOW
        mono = [100.0]
        bn_eth = _inst('binance', 'ETH')
        bg_eth = _inst('bitget', 'ETH')
        bn_btc = _inst('binance', 'BTC')
        bg_btc = _inst('bitget', 'BTC')
        bus = CandidateBus()
        md = MdBooks(
            [bn_eth, bg_eth, bn_btc, bg_btc],
            bus=bus,
            mono_clock=lambda: mono[0],
            wall_clock=lambda: now,
        )
        with md._lock:
            md._connected = True
            md._session_gen = 1
            for s in md._slots.values():
                s.ack = True
                s.rust_shard_epoch = 1

        k_bn_eth, k_bg_eth = bn_eth.market.key, bg_eth.market.key
        k_bn_btc, k_bg_btc = bn_btc.market.key, bg_btc.market.key
        s_bn_eth = md._slots[k_bn_eth]
        s_bg_eth = md._slots[k_bg_eth]
        s_bn_btc = md._slots[k_bn_btc]
        s_bg_btc = md._slots[k_bg_btc]

        # 1) 初始健康盘口（ETH 平价无套利；验证 top_bytes_cache 零 .bids/.asks 物化）
        init_payload = _pack_batch(int(mono[0] * 1e9), [
            _pack_top_record(s_bn_eth.idx, s_bn_eth.epoch, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 1,
                             int(mono[0] * 1e9), int(now * 1e9), int(now * 1000),
                             [(b'100.00', b'10'), (b'99.90', b'10')], [(b'100.01', b'10'), (b'100.10', b'10')]),
            _pack_top_record(s_bg_eth.idx, s_bg_eth.epoch, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 1,
                             int(mono[0] * 1e9), int(now * 1e9), int(now * 1000),
                             [(b'100.00', b'10'), (b'99.90', b'10')], [(b'100.01', b'10'), (b'100.10', b'10')]),
        ])
        _, _, init_recs = decode_book_batch_fast(init_payload)
        md._on_book_batch(int(mono[0] * 1e9), 0, init_recs)
        # 顶档 bytes 缓存命中路径下，_LazyBookView 从未触发全 5 档物化（_bids/_asks 仍为 None）！
        self.assertIsNone(s_bn_eth.view._bids)
        self.assertIsNone(s_bg_eth.view._asks)

        # 2) 注册对冲腿监控（买 5 手，限价 100.05），然后在同一 batch 中连续塞入：
        #    帧 1：卖一价跳至 100.50（深度完全击穿）
        #    帧 2：卖一价瞬间恢复 100.01（深度恢复）
        #    严守 P0-5：逐帧不折叠 check_top 必须永久锁存 maker_urgent & _hedge_adverse_fault！
        with patch('time.time', return_value=now):
            bus.register_hedge(k_bn_eth, 'buy', max_age=1.0, limit_price='100.05', remaining_qty='5')
            self.assertFalse(bus.maker_urgent)
            self.assertEqual(bus.hedge_fault_flags(k_bn_eth), (False, False))

            mono[0] += 0.01
            f1 = _pack_top_record(
                s_bn_eth.idx, s_bn_eth.epoch, 1,
                L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED | L.BOOK_FLAG_DEPTH_CHANGED, 2,
                int(mono[0] * 1e9), int(now * 1e9), int(now * 1000),
                [(b'100.00', b'10')], [(b'100.50', b'10')],
            )
            mono[0] += 0.01
            f2 = _pack_top_record(
                s_bn_eth.idx, s_bn_eth.epoch, 1,
                L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED | L.BOOK_FLAG_DEPTH_CHANGED, 3,
                int(mono[0] * 1e9), int(now * 1e9), int(now * 1000),
                [(b'100.00', b'10')], [(b'100.01', b'10')],
            )
            _, _, two_recs = decode_book_batch_fast(_pack_batch(int(mono[0] * 1e9), [f1, f2]))
            md._on_book_batch(int(mono[0] * 1e9), 0, two_recs)

            self.assertTrue(bus.maker_urgent)
            self.assertEqual(bus.hedge_fault_flags(k_bn_eth), (False, True))
            bus.unregister_hedge_snapshot(k_bn_eth)

        # 3) 非法顶档值（NaN / -1）隔离不崩整批，同批健康 BTC 币对正常产出候选 + 验证每批持锁次数 <= 3
        mono[0] += 0.02
        bad_eth = _pack_top_record(
            s_bn_eth.idx, s_bn_eth.epoch, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 4,
            int(mono[0] * 1e9), int(now * 1e9), int(now * 1000),
            [(b'NaN', b'10')], [(b'-1', b'10')],
        )
        good_btc_buy = _pack_top_record(
            s_bn_btc.idx, s_bn_btc.epoch, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 5,
            int(mono[0] * 1e9), int(now * 1e9), int(now * 1000),
            [(b'50000.00', b'2')], [(b'50001.00', b'2')],
        )
        good_btc_sell = _pack_top_record(
            s_bg_btc.idx, s_bg_btc.epoch, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 6,
            int(mono[0] * 1e9), int(now * 1e9), int(now * 1000),
            [(b'50500.00', b'2')], [(b'50501.00', b'2')],
        )
        _, _, mixed_recs = decode_book_batch_fast(_pack_batch(int(mono[0] * 1e9), [bad_eth, good_btc_buy, good_btc_sell]))

        class _CountingLock:
            def __init__(self, real):
                self._real = real
                self.enters = 0

            def __enter__(self):
                self.enters += 1
                return self._real.__enter__()

            def __exit__(self, *args):
                return self._real.__exit__(*args)

        counting_lock = _CountingLock(md._lock)
        md._lock = counting_lock
        try:
            with patch('time.time', return_value=now):
                md._on_book_batch(int(mono[0] * 1e9), 0, mixed_recs)
        finally:
            md._lock = counting_lock._real

        self.assertLessEqual(counting_lock.enters, 3)
        cand = bus.pop(now)
        self.assertIsNotNone(cand)
        self.assertEqual((cand.buy_key, cand.sell_key), (k_bn_btc, k_bg_btc))


class Stage3WP4BAndFallbackTests(unittest.TestCase):
    """覆盖对抗组 ⑧：CROSSEX_STAGE3_PERF_FAST_PATH=0 100% 退化 + WP-4B 增量基线缓存一致性。"""

    def test_08a_stage3_switch_zero_full_fallback(self):
        """总开关 CROSSEX_STAGE3_PERF_FAST_PATH=0 时全部 5 个工作包 100% 退回 7a31d7b 语义。"""
        with patch.dict(os.environ, {
            'CROSSEX_STAGE3_PERF_FAST_PATH': '0',
            'CROSSEX_OPTW_P4B_FAST_PATH': '1',
            'CROSSEX_OPTW2_BUS_FLOOR_F1_MODE': 'live',
            'CROSSEX_OPTW_BASELINE_CACHE_COMPRESS': '1',
        }):
            # 1) WindowCache.get 不做热键 CAS 晋升
            cache = WindowCache(budget=200_000)
            stamps = array('d', (NOW - 30 * (64 - i) for i in range(64)))
            vals = ['1.5'] * 64
            stats = dict(baseline_bps='1.5', mad_bps='0', count=64, first_at=stamps[0], latest_at=stamps[-1])
            cache.put_columns('H|binance|bitget', stamps[0], stamps[-1], (64, 0, None), stamps, vals, stats, no_future=True)
            cache.pin_hot_keys({'H|binance|bitget'})
            _ = cache.get('H|binance|bitget')
            self.assertTrue(bool(cache.entries['H|binance|bitget'].compressed))

            # 2) 冷币刷费恢复旧 _on_fee_change 全局清地板
            bn = _inst('binance', 'ETH')
            bg = _inst('bitget', 'ETH')
            cold = _inst('bitget', 'SOL')
            accts = Accounts(
                SimpleNamespace(fees=lambda: [dict(exchange_type='BINANCE', future_taker_fee='.00035', future_maker_fee='.00014')]),
                SimpleNamespace(fee=lambda sym: '.0006', maker_fee=lambda sym: '.0002', fee_rates=lambda sym: ('.0006', '.0002')),
                clock=lambda: NOW,
            )
            store = Store(':memory:')
            self.addCleanup(store.close)
            eng = engine_mod.Engine(store, None, accts, clock=lambda: NOW)
            self.addCleanup(eng.close)
            bus = CandidateBus()
            bus.compile([bn, bg])
            eng.ws_books = SimpleNamespace(bus=bus)
            with patch.object(bus, 'clear_pair_floors', wraps=bus.clear_pair_floors) as clear_spy:
                accts.fees([cold], refresh_leverage=False)
                self.assertEqual(clear_spy.call_count, 1)

            # 3) _refresh_floors 退回 10.0s（不走 0.25s 短退避）
            coord = Phase3Coordinator.__new__(Phase3Coordinator)
            coord.engine = eng
            coord.ws = SimpleNamespace(bus=bus)
            coord._timings = dict(refresh_ms=[10.0], tick_ms=[5.0])
            with patch.object(bus, 'set_pair_floors', return_value=False), \
                    patch('time.monotonic', return_value=500.0):
                coord._refresh_floors()
                self.assertEqual(coord._next_floor_refresh, 510.0)

            # 4) CandidateBus 旁路 _suppressed
            b_buy = Book([['100.00', '10']], [['100.01', '10']], NOW, NOW)
            b_sell = Book([['101.00', '10']], [['101.01', '10']], NOW, NOW)
            tok = BookToken((('a', 1, 1), ('b', 1, 1)), (NOW, NOW), (1, 1))
            pair = (bn.market.key, bg.market.key)
            by_key = {bn.market.key: b_buy, bg.market.key: b_sell}
            rb = lambda legs, now, **kw: ((by_key[legs[0].market.key], by_key[legs[1].market.key]), tok)
            bus.compile([bn, bg], read_books=rb)
            bus.suppress_pair(pair, _Suppression('funding_diff', NOW + 30.0, time.monotonic() + 30.0, tok.epochs, (), NOW))
            bus.update(pair[0], NOW, rb, NOW)
            self.assertIsNotNone(bus.pop(NOW))

    def test_08b_wp4b_store_planner_incremental_cache_consistency(self):
        """WP-4B：增量基线缓存覆盖 save/prune/write_public/rollback/外部连接 data_version/原始 SQL 绕过 100% 一致。"""
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'CROSSEX_STAGE3_PERF_FAST_PATH': '1'}):
            db_path = os.path.join(td, 'wp4b.db')
            store = Store(db_path)
            try:
                k1 = 'BTC|binance|bitget'
                k2 = 'ETH|binance|bitget'
                s1 = dict(key=k1, baseline_bps='1.5', mad_bps='0.4', count=100, first_at=NOW - 3000,
                          latest_at=NOW, ready=True, blocked=False, checked_at=NOW, at=NOW)
                s2 = dict(key=k2, baseline_bps='2.5', mad_bps='0.6', count=100, first_at=NOW - 3000,
                          latest_at=NOW, ready=True, blocked=False, checked_at=NOW, at=NOW)
                store.save_baseline_states([s1, s2])

                # 首次读建缓存，二次读零 baseline_state SQL
                first = store.baseline_states_for_planner([k1, k2])
                self.assertEqual(first[k1]['baseline_bps'], '1.5')
                sql_log = []
                store.db.set_trace_callback(sql_log.append)
                try:
                    second = store.baseline_states_for_planner([k1, k2])
                finally:
                    store.db.set_trace_callback(None)
                self.assertEqual(second, first)
                self.assertFalse(any('baseline_state' in q.lower() for q in sql_log))

                # save_baseline_state 增量更新
                store.save_baseline_state(dict(s1, baseline_bps='3.25', blocked=True))
                third = store.baseline_states_for_planner([k1, k2])
                self.assertEqual(third[k1], {'ready': True, 'blocked': True, 'baseline_bps': '3.25', 'mad_bps': '0.4'})

                # 事务回滚不污染缓存
                try:
                    with store.transaction():
                        store.save_baseline_state(dict(s1, baseline_bps='99.0', blocked=False))
                        raise RuntimeError('abort_txn')
                except RuntimeError:
                    pass
                after_rb = store.baseline_states_for_planner([k1])
                self.assertEqual(after_rb[k1]['baseline_bps'], '3.25')
                self.assertTrue(after_rb[k1]['blocked'])

                # prune_baseline_states 增量删除
                store.prune_baseline_states({'BTC'})
                after_prune = store.baseline_states_for_planner([k1, k2])
                self.assertIn(k1, after_prune)
                self.assertNotIn(k2, after_prune)

                # write_public('baseline_status', ...) 清理并同步
                store.write_public('baseline_status', {k2: dict(s2, baseline_bps='4.5')})
                after_pub = store.baseline_states_for_planner([k1, k2])
                self.assertNotIn(k1, after_pub)
                self.assertEqual(after_pub[k2]['baseline_bps'], '4.5')

                # 外部独立 SQLite 连接写入（触发 PRAGMA data_version 递增）立即失效并重建缓存
                ext = sqlite3.connect(db_path)
                try:
                    ext.execute(
                        "UPDATE baseline_state SET baseline_bps='7.75' WHERE key=?", (k2,),
                    )
                    ext.commit()
                finally:
                    ext.close()
                after_ext = store.baseline_states_for_planner([k2])
                self.assertEqual(after_ext[k2]['baseline_bps'], '7.75')

                # 同连接原始 SQL 绕过 _trusted_write_locked 写入（unaccounted != 0）自动失效直读真实 DB
                store.db.execute("UPDATE baseline_state SET baseline_bps='8.88' WHERE key=?", (k2,))
                after_raw = store.baseline_states_for_planner([k2])
                self.assertEqual(after_raw[k2]['baseline_bps'], '8.88')

                # STAGE3=0 关闭缓存，直查 SQL 结果一致
                with patch.dict(os.environ, {'CROSSEX_STAGE3_PERF_FAST_PATH': '0'}):
                    fallback_res = store.baseline_states_for_planner([k2])
                    self.assertEqual(fallback_res[k2]['baseline_bps'], '8.88')
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()

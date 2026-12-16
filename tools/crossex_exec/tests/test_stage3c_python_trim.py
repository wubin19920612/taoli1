"""阶段 3C（WP-6 / WP-7 / WP-8，纯 Python）12 组红队对抗与零假阴性回归套件。

覆盖蓝图 D:\\知识库\\30-投资与研究\\taoli1\\blueprints\\crossex-stage3bc-rust-python-trim-v1.md §6.2 全部 12 组门禁：
1. 跨币 fx_version / _fx_expiry_seq + Touch 与 6 项 peer 校验不漏单（P0-2）；
2. 被抑制对 _stop_epoch / opening_limits / universe_decisions 恢复仅收 2 档深度 <10ms 唤醒（P0-2）；
3. funding_unavailable / oi_missing 过期后同值刷新强制递增并解封 + 缺数据 30s / 确定性 120s 上限（P0-4）；
4. funding_blacklist 历史 24h 尖峰 max(t_spike)+86400 精确滚出解封（P0-4）；
5. storage.py len(key_epochs)>8192 (9000) 不全清 + 版本记账与热基线通知分离 + _WINDOW_PROOF_LIMIT=32768（P0-5）；
6. delete_stale_v2_baseline_states 不破 _baseline_planner_cache + PlannerBaselineRow 不可变 + epoch 零拷贝（P0-6）；
7. market_tickers 与 active_pairs 事务回滚 + 外部连接 data_version + ATTACH public 零脏读（P1-5）；
8. MdLink 游标切分 + MSG_BOOK_BATCH/MSG_PONG/MSG_SLOT_EVENT/半帧/ProtocolError 混排零 BufferError（P0-3）；
9. phase3_mode=0 与 UNSUB_ACK 0ms 响应 + refresh() 快跳 + _apply_w7_mem_gate 1.0s TTL（P0-7）；
10. 差量 _refresh_floors (patch_pair_floors) 绝不掉无关 F0 + reconcile() 5 元组跳 plain() 与双表缓存（P2-4, P1-6）；
11. 非基线 Class A 解耦 sup_bkey=None + Class B 绝不入 _suppressed + 零 dump / resolve 缓存 / BASELINE_HINT_SQL 2->1 / short_view 零 replace / D3 shadow 开关 / SSLContext 复用；
12. CROSSEX_STAGE3C_PERF_FAST_PATH=0 与 CROSSEX_STAGE3_PERF_FAST_PATH=0 100% 退化回 0bc337d 语义。
"""
from array import array
from dataclasses import replace
from decimal import Decimal
import json
import os
import socket
import sqlite3
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.crossex_exec import _md_layout as L, engine as engine_mod, market as market_mod, policy
from tools.crossex_exec import __main__ as main_mod
from tools.crossex_exec.__main__ import Phase3Coordinator, read_process_memory_mb
from tools.crossex_exec._parse import PlannerBaselineRow, stage3c_perf_fast_path_enabled
from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.baseline import Baseline, WINDOW_SECONDS, pair_key, pair_key_v2
from tools.crossex_exec.baseline_cache import WindowCache
from tools.crossex_exec.external import ExternalRegistry
from tools.crossex_exec.md_books import MdBooks
from tools.crossex_exec.md_link import MdLink, ProtocolError, decode_book_batch_fast, encode_frame
from tools.crossex_exec.ownership import ProgramOwnership, journal_positions, program_contracts
from tools.crossex_exec.prewarm import LIVE_FUNDING_TTL, Prewarmer
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store, _effective_window_proof_limit
from tools.crossex_exec.trigger_bus import Candidate, CandidateBus, _Suppression
from tools.crossex_exec.universe import Universe
from tools.crossex_exec.ws_books import BookToken


NOW = 260_000.0


def _inst(exchange: str, base: str, quote: str = 'USDT', tick: str = '0.01', contract_size: str = '1'):
    raw = f'{base}{quote}' if exchange != 'hyperliquid' else base
    symbol = f'{exchange.upper()}_FUTURE_{raw}_{quote}' if exchange != 'bitget' else f'{base}{quote}'
    return policy.Instrument(
        market=Market(exchange, 'future', raw),
        spec=Spec(base, quote, contract_size, '0.001', '0.001', '5', '1', '100000'),
        symbol=symbol,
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


class _DummyMarket:
    def __init__(self, insts, now_ref):
        self.mapping = {i.market.key: i for i in insts}
        self._now_ref = now_ref
        self.lighter_market_ids = {}
        self.client = SimpleNamespace(fetch=lambda ex, url: [])

    def clock(self):
        return self._now_ref[0]

    def cached_turnovers(self, instruments):
        return ['10000000' for _ in instruments]


class _DummyAccounts(Accounts):
    def __init__(self, market, now_ref):
        cross = SimpleNamespace(http=SimpleNamespace(warm_pool=lambda **kw: None, maintain_pool=lambda: None))
        bitget = SimpleNamespace(http=SimpleNamespace(warm_pool=lambda **kw: None, maintain_pool=lambda: None))
        super().__init__(cross, bitget, clock=lambda: now_ref[0])
        self.market = market

    def fee_snapshot(self, inst):
        with self._fee_lock:
            snap = self.fee_snapshots.get(inst.market.key)
            if snap is None:
                raise ValueError('actual_fee_missing_or_stale')
            return snap

    def check_instruments(self, instruments, **kwargs):
        return None


def _feed_batch(md, batch_blob, now_val):
    b_mono, b_flags, recs = decode_book_batch_fast(batch_blob)
    with patch('time.time', return_value=now_val):
        md._on_book_batch(b_mono, b_flags, recs)


def _make_md_env(insts, now_ref, *, allowed_edges=None, mono_ref=None):
    bus = CandidateBus(enter_bps=5.0, exit_bps=2.0)
    if allowed_edges is None:
        allowed_edges = [(insts[0].market.key, insts[1].market.key)]
    bus.set_allowed_edges(allowed_edges)
    mono_fn = (lambda: mono_ref[0]) if mono_ref is not None else time.monotonic
    md = MdBooks(insts, bus=bus, mono_clock=mono_fn, wall_clock=lambda: now_ref[0])
    with md._lock:
        md._connected = True
        md._session_gen = 1
        for inst in insts:
            st = md._slots[inst.market.key]
            st.epoch = 1
            st.rust_shard_epoch = 1
            st.ack = True
            st.remote_subscribed = True
    return md, bus


def _build_engine_harness(tmpdir, now_ref, insts, *, mono_ref=None):
    db_path = os.path.join(tmpdir, 'stage3c.db')
    store = Store(db_path)
    try:
        store.set_meta('mapping', {'at': now_ref[0], 'instruments': {i.market.key: i.dump() for i in insts}})
        store.set_meta('runtime_config', {'version': 1, 'values': {k: v['default'] for k, v in SCHEMA.items()}})
        store.set_meta('phase3_runtime', {'mode': 3, 'version': 1, 'source': 'admin_api', 'updated_at': now_ref[0]})
        store.set_meta('state', 'RUNNING')
        store.set_meta('pair_cooldowns', {})
        store.set_meta('universe_decisions', {})
        store.set_meta('symbol_mappings', {})
        store.set_meta('external_contracts', {})
        store.set_meta('account_equity_baseline', {'crossex': '10000', 'bitget': '10000'})
        store.set_meta('account_loss_current', {'daily': '0', 'total': '0'})
        market = _DummyMarket(insts, now_ref)
        accounts = _DummyAccounts(market, now_ref)
        taker_map = {inst.market.key: FeeSnapshot(rate='0.0004', captured_at=now_ref[0]) for inst in insts}
        maker_map = {inst.market.key: FeeSnapshot(rate='0.0001', captured_at=now_ref[0]) for inst in insts}
        with accounts._fee_lock:
            accounts._publish_fee_snapshots_locked(taker_map, maker_map)
        eng = engine_mod.Engine(
            store, market, accounts,
            config={'CROSSEX_RISK_SCOPE': 'dedicated_account'},
            clock=lambda: now_ref[0],
        )
        snap = {
            'captured_at': now_ref[0],
            'snapshot_version': 1,
            'equity': '20000',
            'equity_by_venue': {'crossex': '10000', 'bitget': '10000'},
            'positions': {},
            'notionals': {},
            'raw_positions': {'crossex': [], 'bitget': []},
            'liabilities': [],
            'external_fx': {},
            'raw_accounts': {},
        }
        eng.snapshot = snap
        eng.account_cache.publish(snap)
        eng.phase3_mode = 3
        eng.phase3_version = 1
        eng.ws_session = 'sess-3c'
        eng.risk = 'RUN'
        eng.last_reconcile = now_ref[0]
        md, bus = _make_md_env(insts, now_ref, mono_ref=mono_ref)
        eng.ws_books = md
        eng.ws_markets = {i.market.key: i for i in insts}
        warmer = Prewarmer(market, accounts, insts)
        eng.prewarmer = warmer
        return store, market, accounts, eng, md, bus, warmer
    except Exception:
        store.close()
        raise


class Stage3CAdversarialTests(unittest.TestCase):
    """覆盖阶段 3C 蓝图 §6.2 全部 12 组红队对抗用例。"""

    def setUp(self):
        self._env_backup = {
            k: os.environ.get(k)
            for k in (
                'CROSSEX_STAGE3_PERF_FAST_PATH',
                'CROSSEX_STAGE3C_PERF_FAST_PATH',
                'CROSSEX_OPTW_P4A_FAST_PATH',
                'CROSSEX_OPTW_P4B_FAST_PATH',
                'CROSSEX_OPTW_P3_FAST_PATH',
                'CROSSEX_OPTW_REJECT_PREFLIGHT',
                'CROSSEX_OPTW2_BUS_FLOOR_F1_MODE',
                'CROSSEX_BUS_SHADOW_DIAG',
            )
        }
        os.environ['CROSSEX_STAGE3_PERF_FAST_PATH'] = '1'
        os.environ['CROSSEX_STAGE3C_PERF_FAST_PATH'] = '1'
        os.environ['CROSSEX_OPTW_P4A_FAST_PATH'] = '1'
        os.environ['CROSSEX_OPTW_P4B_FAST_PATH'] = '1'
        os.environ['CROSSEX_OPTW_P3_FAST_PATH'] = '1'
        os.environ['CROSSEX_OPTW_REJECT_PREFLIGHT'] = '1'
        os.environ.pop('CROSSEX_BUS_SHADOW_DIAG', None)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = self._tmp.name

    def tearDown(self):
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 对抗组 1：跨币 fx_version / _fx_expiry_seq + Touch 与 6 项 peer 校验不漏单（P0-2）
    # ------------------------------------------------------------------
    def test_01_cross_quote_fx_version_and_touch_never_miss_candidate(self):
        now = [NOW]
        mono = [10_000.0]
        leg_usdt = _inst('binance', 'BTC', 'USDT')
        leg_usdc = _inst('hyperliquid', 'BTC', 'USDC')
        md, bus = _make_md_env([leg_usdt, leg_usdc], now, mono_ref=mono)
        # 初始 FX 汇率使跨币毛价差刚好未穿越 enter=5bps（100.02 * 0.9998 / 100.00 - 1 = 0bps）
        bus.set_fx_bounds('USDC', Decimal('0.9998'), Decimal('0.9999'), now[0] + 60.0)
        mono_ns = int(mono[0] * 1e9)
        wall_ns = int(now[0] * 1e9)
        exch_ms = int(now[0] * 1000)

        idx0 = md._slots[leg_usdt.market.key].idx
        idx1 = md._slots[leg_usdc.market.key].idx
        # 首帧：写入两腿初始盘口（不触发），建立 _eval_state
        b0 = _pack_batch(mono_ns, [
            _pack_top_record(idx0, 1, 1, 0, 1, mono_ns, wall_ns, exch_ms, [(b'99.99', b'10')], [(b'100.00', b'10')]),
            _pack_top_record(idx1, 1, 1, 0, 1, mono_ns, wall_ns, exch_ms, [(b'100.02', b'10')], [(b'100.03', b'10')]),
        ])
        _feed_batch(md, b0, now[0])
        self.assertIsNone(bus.pop(now[0]))
        self.assertIn(leg_usdt.market.key, md._eval_state)
        self.assertIn(leg_usdc.market.key, md._eval_state)

        # 变更 FX 上下界使同一顶档盘口穿越 enter=5bps（100.02 * 1.0020 / 100.00 - 1 = +22bps）
        bus.set_fx_bounds('USDC', Decimal('1.0020'), Decimal('1.0021'), now[0] + 60.0)
        # 仅发送 Touch 帧（顶档不变！）：因 _eval_state 绑定 (bus._fx_version, bus._fx_expiry_seq)，绝不可跳过！
        now[0] += 0.05
        mono[0] += 0.05
        m1 = int(mono[0] * 1e9)
        b1 = _pack_batch(m1, [
            _pack_touch_record(idx0, 1, 1, 0, 2, m1, int(now[0] * 1e9), int(now[0] * 1000)),
        ])
        _feed_batch(md, b1, now[0])
        cand = bus.pop(now[0])
        self.assertIsNotNone(cand, 'fx_version 变更后 Touch 帧必须打破 skip 缓存并唤醒候选')
        self.assertEqual((cand.buy_key, cand.sell_key), (leg_usdt.market.key, leg_usdc.market.key))

        # 验证仅延长 FX 过期时间（_fx_expiry_seq 变化，_fx_version 不变）时 _eval_state 亦不会误复用旧状态
        # 先在无穿越下重建 _eval_state，再延长 FX 过期时间验证 _can_skip_eval_locked 返回 False
        bus.set_fx_bounds('USDC', Decimal('0.9998'), Decimal('0.9999'), now[0] + 60.0)
        now[0] += 0.05
        mono[0] += 0.05
        m2 = int(mono[0] * 1e9)
        b2 = _pack_batch(m2, [
            _pack_touch_record(idx0, 1, 1, 0, 3, m2, int(now[0] * 1e9), int(now[0] * 1000)),
        ])
        _feed_batch(md, b2, now[0])
        self.assertIsNone(bus.pop(now[0]))
        self.assertIn(leg_usdt.market.key, md._eval_state)
        prev_fx_ver = bus._fx_version
        prev_exp_seq = bus._fx_expiry_seq
        bus.set_fx_bounds('USDC', Decimal('0.9998'), Decimal('0.9999'), now[0] + 120.0)
        self.assertEqual(bus._fx_version, prev_fx_ver)
        self.assertGreater(bus._fx_expiry_seq, prev_exp_seq)
        with md._lock:
            self.assertFalse(md._can_skip_eval_locked(leg_usdt.market.key, md._slots[leg_usdt.market.key].view, now[0], top_only=False))

        # 验证 peer 6 项校验：peer 新鲜度翻转（ack=False）与 peer skew 翻转均打破 _can_skip_eval_locked
        now[0] += 0.05
        mono[0] += 0.05
        m3 = int(mono[0] * 1e9)
        _feed_batch(md, _pack_batch(m3, [
            _pack_touch_record(idx0, 1, 1, 0, 4, m3, int(now[0] * 1e9), int(now[0] * 1000)),
        ]), now[0])
        with md._lock:
            self.assertTrue(md._can_skip_eval_locked(leg_usdt.market.key, md._slots[leg_usdt.market.key].view, now[0], top_only=False))
            # peer 新鲜度翻转
            md._slots[leg_usdc.market.key].ack = False
            self.assertFalse(md._can_skip_eval_locked(leg_usdt.market.key, md._slots[leg_usdt.market.key].view, now[0], top_only=False))
            md._slots[leg_usdc.market.key].ack = True
            self.assertTrue(md._can_skip_eval_locked(leg_usdt.market.key, md._slots[leg_usdt.market.key].view, now[0], top_only=False))
            # peer skew 翻转（自身 exchange_ms 偏斜超 max_skew_ms=500ms，仍保持 <1s 新鲜）
            skewed_view = md._slots[leg_usdt.market.key].view.touch_copy(
                received_at=now[0], exchange_at=now[0] - 0.75,
                shard_epoch=md._slots[leg_usdt.market.key].view.shard_epoch,
                slot_epoch=1, exchange_ms=int((now[0] - 0.75) * 1000), received_mono=mono[0],
            )
            self.assertFalse(md._can_skip_eval_locked(leg_usdt.market.key, skewed_view, now[0], top_only=False))

        # P0 红队回归：无关币种批次无参排空 _stale_floors 弹掉 A 对抑制后，
        # 既保留 _unsuppressed_pending 供 patch_pair_floors 消费，又推进 _key_relax_gen 打破 A 对 _eval_state 绝不漏单！
        a0, a1 = _inst('binance', 'ADA', 'USDT'), _inst('bitget', 'ADA', 'USDT')
        b_leg0, b_leg1 = _inst('binance', 'XRP', 'USDT'), _inst('bitget', 'XRP', 'USDT')
        pair_a = (a0.market.key, a1.market.key)
        pair_b = (b_leg0.market.key, b_leg1.market.key)
        now_p0 = [NOW]
        mono_p0 = [15_000.0]
        md_p0, bus_p0 = _make_md_env([a0, a1, b_leg0, b_leg1], now_p0, allowed_edges=[pair_a, pair_b], mono_ref=mono_p0)
        bus_p0.floor_source_key = lambda legs: (pair_key(legs[0].base, legs[0].market.exchange, legs[1].market.exchange), None)
        ia0, ia1 = md_p0._slots[a0.market.key].idx, md_p0._slots[a1.market.key].idx
        ib0, ib1 = md_p0._slots[b_leg0.market.key].idx, md_p0._slots[b_leg1.market.key].idx
        m_p0 = int(mono_p0[0] * 1e9)
        _feed_batch(md_p0, _pack_batch(m_p0, [
            _pack_top_record(ia0, 1, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 1, m_p0, int(now_p0[0] * 1e9), int(now_p0[0] * 1000), [(b'99.99', b'10')], [(b'100.00', b'10')]),
            _pack_top_record(ia1, 1, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 1, m_p0, int(now_p0[0] * 1e9), int(now_p0[0] * 1000), [(b'100.30', b'10')], [(b'100.31', b'10')]),
            _pack_top_record(ib0, 1, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 1, m_p0, int(now_p0[0] * 1e9), int(now_p0[0] * 1000), [(b'50.00', b'10')], [(b'50.01', b'10')]),
            _pack_top_record(ib1, 1, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 1, m_p0, int(now_p0[0] * 1e9), int(now_p0[0] * 1000), [(b'50.00', b'10')], [(b'50.01', b'10')]),
        ]), now_p0[0])
        ca0 = bus_p0.pop(now_p0[0])
        self.assertIsNotNone(ca0)
        bkey_a = pair_key('ADA', 'binance', 'bitget')
        self.assertTrue(bus_p0.suppress_pair(pair_a, _Suppression(
            reason='structural_spread', until_wall=now_p0[0] + 60.0, until_mono=time.monotonic() + 60.0,
            epochs=ca0.token.epochs, token=None, min_wall=now_p0[0], baseline_key=bkey_a,
        )))
        # 在被抑制态建立 A 的 10 元组 _eval_state
        now_p0[0] += 0.05
        mono_p0[0] += 0.05
        m_p1 = int(mono_p0[0] * 1e9)
        _feed_batch(md_p0, _pack_batch(m_p1, [
            _pack_touch_record(ia0, 1, 1, 0, 2, m_p1, int(now_p0[0] * 1e9), int(now_p0[0] * 1000)),
        ]), now_p0[0])
        self.assertIsNone(bus_p0.pop(now_p0[0]))
        self.assertIn(a0.market.key, md_p0._eval_state)
        # 入队 A 的基线失效，由无关币种 B 的批次无参排空 _stale_floors
        bus_p0.enqueue_floor_invalidation(frozenset({bkey_a}))
        now_p0[0] += 0.05
        mono_p0[0] += 0.05
        m_p2 = int(mono_p0[0] * 1e9)
        _feed_batch(md_p0, _pack_batch(m_p2, [
            _pack_top_record(ib0, 1, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED, 2, m_p2, int(now_p0[0] * 1e9), int(now_p0[0] * 1000), [(b'49.99', b'10')], [(b'50.02', b'10')]),
        ]), now_p0[0])
        # A 抑制已被 B 批次排空且登记在 _unsuppressed_pending，随后 A 仅收 1 帧 Touch 必须立即打破 _eval_state 唤醒！
        self.assertIn(pair_a, bus_p0._unsuppressed_pending)
        now_p0[0] += 0.05
        mono_p0[0] += 0.05
        m_p3 = int(mono_p0[0] * 1e9)
        _feed_batch(md_p0, _pack_batch(m_p3, [
            _pack_touch_record(ia0, 1, 1, 0, 3, m_p3, int(now_p0[0] * 1e9), int(now_p0[0] * 1000)),
        ]), now_p0[0])
        woken_a = bus_p0.pop(now_p0[0])
        self.assertIsNotNone(woken_a, '无关批次排空 _stale_floors 解封 A 后，A 收 Touch 帧必须打破 _eval_state 立即唤醒')
        self.assertEqual((woken_a.buy_key, woken_a.sell_key), pair_a)
        # 且 patch_pair_floors 消费 _unsuppressed_pending 不漏重评
        bus_p0.patch_pair_floors({}, pairs=set(), now=now_p0[0])
        self.assertEqual(len(bus_p0._unsuppressed_pending), 0)

    # ------------------------------------------------------------------
    # 对抗组 2：被抑制对 _stop_epoch / opening_limits / universe_decisions 恢复仅收 2 档深度 <10ms 唤醒（P0-2）
    # ------------------------------------------------------------------
    def test_02_suppressed_pair_wakes_under_10ms_on_depth2_after_recovery(self):
        now = [NOW]
        mono = [20_000.0]
        leg0 = _inst('binance', 'ETH', 'USDT')
        leg1 = _inst('bitget', 'ETH', 'USDT')
        store, market, accounts, eng, md, bus, warmer = _build_engine_harness(self.tmpdir, now, [leg0, leg1], mono_ref=mono)
        try:
            eng._ensure_bus_suppression_hooks(bus)
            pair = (leg0.market.key, leg1.market.key)
            mono_ns = int(mono[0] * 1e9)
            wall_ns = int(now[0] * 1e9)
            exch_ms = int(now[0] * 1000)

            idx0 = md._slots[leg0.market.key].idx
            idx1 = md._slots[leg1.market.key].idx
            # 注入穿越盘口（100.00 -> 100.20 = +20bps > 5bps）
            b0 = _pack_batch(mono_ns, [
                _pack_top_record(idx0, 1, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED | L.BOOK_FLAG_DEPTH_CHANGED,
                                 1, mono_ns, wall_ns, exch_ms,
                                 [(b'99.99', b'10'), (b'99.98', b'10')], [(b'100.00', b'10'), (b'100.01', b'10')]),
                _pack_top_record(idx1, 1, 1, L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_TOP_PX_CHANGED | L.BOOK_FLAG_DEPTH_CHANGED,
                                 1, mono_ns, wall_ns, exch_ms,
                                 [(b'100.20', b'10'), (b'100.19', b'10')], [(b'100.21', b'10'), (b'100.22', b'10')]),
            ])
            _feed_batch(md, b0, now[0])
            init_cand = bus.pop(now[0])
            self.assertIsNotNone(init_cand)
            pair_epochs = init_cand.token.epochs
            depth2_flags = L.BOOK_FLAG_CHANGED | L.BOOK_FLAG_DEPTH_CHANGED  # 顶档不变，仅 2 档深度变更（走 skip_top 路径）

            # 写入有效 Class A 抑制（sup.baseline_key=None），先确认 2 档深度帧被抑制且建立 _eval_state
            def _install_sup():
                pre_v = warmer.preflight_versions(pair)
                fee_v = accounts.fee_presence_versions(pair)
                env_fp = eng._stage3_env_limits_fp()
                st_ep = store.baseline_floor_key_epoch(None)
                sup = _Suppression(
                    reason='funding_diff',
                    until_wall=now[0] + 120.0,
                    until_mono=time.monotonic() + 120.0,
                    epochs=pair_epochs,
                    token=(pre_v, (None, st_ep), fee_v, 1, eng._stop_epoch, (None, env_fp),
                           engine_mod.decimal_context_key(), None, None),
                    min_wall=now[0],
                    baseline_key=None,
                )
                self.assertTrue(bus.suppress_pair(pair, sup))

            def _send_depth2(rev: int, d_bid: bytes, d_ask: bytes):
                now[0] += 0.05
                mono[0] += 0.05
                m_ns = int(mono[0] * 1e9)
                blob = _pack_batch(m_ns, [
                    _pack_top_record(idx0, 1, 1, depth2_flags, rev, m_ns, int(now[0] * 1e9), int(now[0] * 1000),
                                     [(b'99.99', b'10'), (d_bid, b'12')], [(b'100.00', b'10'), (d_ask, b'12')]),
                ])
                _feed_batch(md, blob, now[0])

            _install_sup()
            _send_depth2(2, b'99.97', b'100.02')
            self.assertIsNone(bus.pop(now[0]))
            self.assertIsNotNone(bus.get_suppression(pair, now[0]))
            # 确认已建立 _eval_state，后续 2 档深度帧将真正命中 skip_top -> filter_skippable_keys P0-2 硬闸门
            self.assertIn(leg0.market.key, md._eval_state)

            # 场景 A：_stop_epoch 变更后，仅发送 2 档深度变化帧（顶档 100.00 不变）必须在 <10ms 内清抑制并唤醒！
            eng._stop_epoch += 1
            t0 = time.perf_counter()
            _send_depth2(3, b'99.96', b'100.03')
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            cand = bus.pop(now[0])
            self.assertIsNotNone(cand, '_stop_epoch 恢复后仅 2 档深度帧必须唤醒候选')
            self.assertLess(elapsed_ms, 10.0)
            self.assertIsNone(bus.get_suppression(pair, now[0]))

            # 场景 B：opening_limits（funding_rate_8h）变化后仅 2 档深度帧立即唤醒
            _install_sup()
            _send_depth2(4, b'99.95', b'100.04')
            self.assertIsNone(bus.pop(now[0]))
            eng.opening_limits = OpeningLimits({'CROSSEX_MAX_FUNDING_RATE_8H': '0.004'})
            _send_depth2(5, b'99.94', b'100.05')
            self.assertIsNotNone(bus.pop(now[0]), 'opening_limits 变化后仅 2 档深度帧必须唤醒候选')

            # 场景 C：universe_decisions 写入变更后仅 2 档深度帧立即唤醒
            _install_sup()
            _send_depth2(6, b'99.93', b'100.06')
            self.assertIsNone(bus.pop(now[0]))
            store.set_meta('universe_decisions', {'ETH': {'excluded': False, 'revision': 1}})
            _send_depth2(7, b'99.92', b'100.07')
            self.assertIsNotNone(bus.pop(now[0]), 'universe_decisions 变更后仅 2 档深度帧必须唤醒候选')
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 3：Prewarmer 语义值版本 + stale->fresh 同值必递增唤醒 + 30s vs 120s 上限（P0-4）
    # ------------------------------------------------------------------
    def test_03_prewarmer_semantic_version_stale_to_fresh_and_ttl_caps(self):
        now = [NOW]
        leg0 = _inst('binance', 'SOL', 'USDT')
        leg1 = _inst('bitget', 'SOL', 'USDT')
        store, market, accounts, eng, md, bus, warmer = _build_engine_harness(self.tmpdir, now, [leg0, leg1])
        try:
            k0 = leg0.market.key
            notified = []
            warmer.set_update_callback(lambda keys: notified.append(set(keys)))

            snap1 = {'rate': '0.0001', 'next': now[0] + 3600.0, 'interval': 28800, 'captured_at': now[0]}
            with warmer.lock:
                c1 = warmer._replace_current_locked(k0, {k0: snap1}, at=now[0])
            self.assertTrue(c1)
            v_after_1 = warmer.funding_versions[k0]

            # 未过期（now + 20 < now + LIVE_FUNDING_TTL）且同值刷新：不递增 funding_versions！
            snap2 = {'rate': '0.0001', 'next': now[0] + 3600.0, 'interval': 28800, 'captured_at': now[0] + 20.0}
            with warmer.lock:
                c2 = warmer._replace_current_locked(k0, {k0: snap2}, at=now[0] + 20.0)
            self.assertFalse(c2)
            self.assertEqual(warmer.funding_versions[k0], v_after_1)

            # 过期恢复（stale -> fresh，at >= prev_valid_until）：即使完全同值，必须递增 funding_versions！
            stale_at = now[0] + 20.0 + LIVE_FUNDING_TTL + 5.0
            snap3 = {'rate': '0.0001', 'next': now[0] + 3600.0, 'interval': 28800, 'captured_at': stale_at}
            with warmer.lock:
                c3 = warmer._replace_current_locked(k0, {k0: snap3}, at=stale_at)
            self.assertTrue(c3, 'funding stale->fresh 同值跃迁必须触发版本递增与唤醒')
            self.assertGreater(warmer.funding_versions[k0], v_after_1)

            # 同理校验真实 Binance OI 载荷：
            # 1) 无效/0 值 -> 正常高 OI（300s 内）必递增 oi_versions（P1-4 防假阴性）；
            # 2) 数值变化（1000 -> 2500，300s 内）必递增；
            # 3) 完全同值（仅时间推进，未过 300s）不递增；
            # 4) 过期（+305s > 300s）同值必递增！
            raw_sym = leg0.market.raw_symbol
            oi_bad = [{'symbol': raw_sym, 'openInterest': '0', 'time': int(now[0] * 1000)},
                      {'symbol': raw_sym, 'markPrice': '100', 'time': int(now[0] * 1000)}]
            oi_ok1 = [{'symbol': raw_sym, 'openInterest': '1000', 'time': int((now[0] + 5) * 1000)},
                      {'symbol': raw_sym, 'markPrice': '100', 'time': int((now[0] + 5) * 1000)}]
            oi_ok2 = [{'symbol': raw_sym, 'openInterest': '2500', 'time': int((now[0] + 10) * 1000)},
                      {'symbol': raw_sym, 'markPrice': '100', 'time': int((now[0] + 10) * 1000)}]
            oi_same = [{'symbol': raw_sym, 'openInterest': '2500', 'time': int((now[0] + 60) * 1000)},
                       {'symbol': raw_sym, 'markPrice': '100', 'time': int((now[0] + 60) * 1000)}]
            oi_stale = [{'symbol': raw_sym, 'openInterest': '2500', 'time': int((now[0] + 370) * 1000)},
                        {'symbol': raw_sym, 'markPrice': '100', 'time': int((now[0] + 370) * 1000)}]
            with warmer.lock:
                self.assertTrue(warmer._replace_oi_locked(k0, {k0: oi_bad}, {k0: now[0]}, at=now[0]))
                ov_bad = warmer.oi_versions[k0]
                self.assertTrue(warmer._replace_oi_locked(k0, {k0: oi_ok1}, {k0: now[0] + 5.0}, at=now[0] + 5.0),
                                'OI 从无效/0 恢复正常值在 TTL 内必须递增 oi_versions')
                ov1 = warmer.oi_versions[k0]
                self.assertGreater(ov1, ov_bad)
                self.assertTrue(warmer._replace_oi_locked(k0, {k0: oi_ok2}, {k0: now[0] + 10.0}, at=now[0] + 10.0),
                                'OI 数值变化在 TTL 内必须递增 oi_versions')
                ov2 = warmer.oi_versions[k0]
                self.assertGreater(ov2, ov1)
                self.assertFalse(warmer._replace_oi_locked(k0, {k0: oi_same}, {k0: now[0] + 60.0}, at=now[0] + 60.0),
                                 'OI 同值未过期刷新不应递增 oi_versions')
                self.assertEqual(warmer.oi_versions[k0], ov2)
                self.assertTrue(warmer._replace_oi_locked(k0, {k0: oi_stale}, {k0: now[0] + 370.0}, at=now[0] + 370.0),
                                'OI stale->fresh 同值跃迁必须触发版本递增与唤醒')
                self.assertGreater(warmer.oi_versions[k0], ov2)

            # 验证 _preflight_ver_snap 原子快照已同步反映最新版本
            _, fsnap, osnap, _ = warmer._preflight_ver_snap
            self.assertEqual(fsnap[k0], warmer.funding_versions[k0])
            self.assertEqual(osnap[k0], warmer.oi_versions[k0])

            # 端到端验证缺数据类（oi_missing）抑制严格保持 30s TTL 上限且 sup.baseline_key=None
            mono_t3 = [25_000.0]
            md3, bus3 = _make_md_env([leg0, leg1], now, mono_ref=mono_t3)
            eng.ws_books = md3
            bkey_sol = pair_key('SOL', 'binance', 'bitget')
            _seed_baseline_rows(store, bkey_sol, now[0])
            eng._require_pair_baseline('SOL', [leg0, leg1])
            ser_ok = tuple((Decimal(str(now[0] - 86400.0 + i * 28800.0)), Decimal('0.0001')) for i in range(4))
            for leg in (leg0, leg1):
                k = leg.market.key
                with warmer.lock:
                    warmer.current[k] = {'rate': '0.0001', 'next': now[0] + 3600.0, 'interval': 28800, 'captured_at': now[0]}
                    warmer.history[k] = (now[0], now[0] + 1200.0, ser_ok)
                    warmer.oi.pop(k, None)
                    warmer.oi_at.pop(k, None)
                    warmer._publish_preflight_ver_snap_locked()
            m_ns3 = int(mono_t3[0] * 1e9)
            _feed_batch(md3, _pack_batch(m_ns3, [
                _pack_top_record(md3._slots[leg0.market.key].idx, 1, 1, 0, 1, m_ns3, int(now[0] * 1e9), int(now[0] * 1000), [(b'99.99', b'10')], [(b'100.00', b'10')]),
                _pack_top_record(md3._slots[leg1.market.key].idx, 1, 1, 0, 1, m_ns3, int(now[0] * 1e9), int(now[0] * 1000), [(b'100.30', b'10')], [(b'100.31', b'10')]),
            ]), now[0])
            cand3 = bus3.pop(now[0])
            self.assertIsNotNone(cand3)
            eng.ingest_ws(cand3)
            sup_oi = bus3.get_suppression((leg0.market.key, leg1.market.key), now[0])
            self.assertIsNotNone(sup_oi)
            self.assertEqual(sup_oi.reason, 'oi_missing')
            self.assertIsNone(sup_oi.baseline_key)
            self.assertLessEqual(sup_oi.until_wall, now[0] + 30.0)
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 4：funding_blacklist 历史 24h 尖峰 max(t_spike)+86400 滚出精确解封（P0-4）
    # ------------------------------------------------------------------
    def test_04_funding_blacklist_24h_spike_rollout_exact_unblock(self):
        now = [NOW]
        mono = [30_000.0]
        leg0 = _inst('binance', 'DOGE', 'USDT')
        leg1 = _inst('bitget', 'DOGE', 'USDT')
        store, market, accounts, eng, md, bus, warmer = _build_engine_harness(self.tmpdir, now, [leg0, leg1], mono_ref=mono)
        try:
            bkey = pair_key('DOGE', 'binance', 'bitget')
            _seed_baseline_rows(store, bkey, now[0])
            eng._require_pair_baseline('DOGE', [leg0, leg1])

            # 两条腿当前 |rate|=0.0001 <= 0.005，但 leg0 在 t_spike = now - 86390 有一次 |r|=0.008 > 0.005 尖峰
            # 保留完整 8h 连续采样使 history_ok=True，确保进入 funding_blacklist 判定
            t_spike = Decimal(str(now[0] - 86390.0))
            series_spike = (
                (Decimal(str(now[0] - 90000.0)), Decimal('0.0001')),
                (t_spike, Decimal('0.0080')),
                (Decimal(str(now[0] - 57600.0)), Decimal('0.0001')),
                (Decimal(str(now[0] - 28800.0)), Decimal('0.0001')),
                (Decimal(str(now[0] - 60.0)), Decimal('0.0001')),
            )
            series_clean = (
                (Decimal(str(now[0] - 86400.0)), Decimal('0.0001')),
                (Decimal(str(now[0] - 57600.0)), Decimal('0.0001')),
                (Decimal(str(now[0] - 28800.0)), Decimal('0.0001')),
                (Decimal(str(now[0] - 60.0)), Decimal('0.0001')),
            )
            ts_ms = int(now[0] * 1000)
            for leg, ser in ((leg0, series_spike), (leg1, series_clean)):
                k = leg.market.key
                raw = leg.market.raw_symbol
                oi_payload = (
                    [{'symbol': raw, 'openInterest': '5000000', 'time': ts_ms},
                     {'symbol': raw, 'markPrice': '1', 'time': ts_ms}]
                    if leg.market.exchange == 'binance'
                    else [{'code': '00000', 'data': {'openInterestList': [{'symbol': raw, 'size': '5000000'}], 'ts': str(ts_ms)}}]
                )
                with warmer.lock:
                    warmer.current[k] = {
                        'rate': '0.0001', 'next': now[0] + 3600.0, 'interval': 28800, 'captured_at': now[0],
                    }
                    warmer.history[k] = (now[0], now[0] + 1200.0, ser)
                    warmer.oi[k] = oi_payload
                    warmer.oi_at[k] = now[0]
                    warmer._publish_preflight_ver_snap_locked()

            # 喂盘口产出候选并进入 ingest_ws 触发 funding_blacklist 抑制
            mono_ns = int(mono[0] * 1e9)
            idx0 = md._slots[leg0.market.key].idx
            idx1 = md._slots[leg1.market.key].idx
            b0 = _pack_batch(mono_ns, [
                _pack_top_record(idx0, 1, 1, 0, 1, mono_ns, int(now[0] * 1e9), int(now[0] * 1000),
                                 [(b'99.99', b'10')], [(b'100.00', b'10')]),
                _pack_top_record(idx1, 1, 1, 0, 1, mono_ns, int(now[0] * 1e9), int(now[0] * 1000),
                                 [(b'100.30', b'10')], [(b'100.31', b'10')]),
            ])
            _feed_batch(md, b0, now[0])
            cand = bus.pop(now[0])
            self.assertIsNotNone(cand)
            eng.ingest_ws(cand)
            self.assertEqual(eng.ws_counts['funding_blacklist'], 1)
            pair = (leg0.market.key, leg1.market.key)
            sup = bus.get_suppression(pair, now[0])
            self.assertIsNotNone(sup)
            self.assertEqual(sup.reason, 'funding_blacklist')
            self.assertIsNone(sup.baseline_key)
            # 精确验证：until_wall 被收紧至 t_spike + 86400 (= now + 10.0)，而非 120s！
            expected_rollout = float(t_spike + Decimal(86400))
            self.assertLessEqual(sup.until_wall, expected_rollout)
            self.assertGreater(sup.until_wall, now[0] + 9.0)
            # 到达滚出时刻后抑制自动到期解封
            self.assertIsNone(bus.get_suppression(pair, expected_rollout + 0.01))
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 5：storage.py len(key_epochs)>8192 不全清 + 版本记账与热基线通知分离 + PROOF=32768（P0-5）
    # ------------------------------------------------------------------
    def test_05_key_epochs_32768_and_hot_key_notification_separation(self):
        store = Store(os.path.join(self.tmpdir, 'p05.db'))
        try:
            self.assertEqual(_effective_window_proof_limit(), 32768)
            stale_events = []
            notify_count = [0]
            hot_set = {'HOT|binance|bitget'}
            store.register_floor_invalidator(
                lambda _keys: notify_count.__setitem__(0, notify_count[0] + 1),
                mark_stale=lambda ks: stale_events.append(ks),
                hot_keys_fn=lambda: hot_set,
            )
            g_before = store._floor_state.global_clear_epoch

            # 写入 9,000 个不同冷键（>旧上限 8192，<=新上限 32768）
            rows = [(f'COLD{i}|binance|bitget', 100, NOW, '1.0') for i in range(9000)]
            store.add_baseline_samples(rows, NOW, prune=False)
            self.assertEqual(store._floor_state.global_clear_epoch, g_before, '9000 键绝不可触发 global_clear_epoch 全清')
            self.assertGreaterEqual(len(store._floor_state.key_epochs), 9000)
            # 版本记账已精确递增冷键 epoch，但热通知过滤拦截了冷键，0 次 hub.notify / mark_stale！
            self.assertGreater(store.baseline_floor_key_epoch('COLD42|binance|bitget')[1], 0)
            self.assertEqual(notify_count[0], 0)
            self.assertEqual(stale_events, [])

            # 混合写入 1 热键 + 5 冷键：冷键仍记账，但只向 mark_stale 投递该 1 个热键且唤醒 1 次
            mix_rows = [('HOT|binance|bitget', 101, NOW + 30, '1.2')] + [
                (f'COLD{i}|binance|bitget', 101, NOW + 30, '1.2') for i in range(5)
            ]
            c0_before = store.baseline_floor_key_epoch('COLD0|binance|bitget')[1]
            store.add_baseline_samples(mix_rows, NOW + 30, prune=False)
            self.assertEqual(store.baseline_floor_key_epoch('COLD0|binance|bitget')[1], c0_before + 1)
            self.assertEqual(notify_count[0], 1)
            self.assertEqual(stale_events, [frozenset({'HOT|binance|bitget'})])
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 6：delete_stale_v2_baseline_states 不破 _baseline_planner_cache + 行不可变 + epoch 零拷贝（P0-6）
    # ------------------------------------------------------------------
    def test_06_stale_v2_delete_preserves_planner_cache_and_immutable_rows(self):
        store = Store(os.path.join(self.tmpdir, 'p06.db'))
        try:
            k_keep = pair_key_v2('KEEP', 'binance', 'bitget', 'KEEPUSDT', 'KEEPUSDT', 'USDT', 'USDT')
            k_stale = pair_key_v2('STALE', 'binance', 'bitget', 'STALEUSDT', 'STALEUSDT', 'USDT', 'USDT')
            st_keep = dict(key=k_keep,
                           baseline_bps='1.0', mad_bps='0.5', count=400, first_at=NOW - 12000,
                           latest_at=NOW, ready=True, blocked=False, checked_at=NOW, at=NOW)
            st_stale = dict(st_keep, key=k_stale)
            store.save_baseline_states([st_keep, st_stale])

            ep1, snap1 = store.baseline_states_for_planner_ro()
            self.assertIsNotNone(ep1)
            self.assertIn(st_keep['key'], snap1)
            self.assertIn(st_stale['key'], snap1)
            row_obj = snap1[st_keep['key']]
            self.assertIsInstance(row_obj, dict)
            self.assertIsInstance(row_obj, PlannerBaselineRow)
            with self.assertRaises(TypeError):
                row_obj['ready'] = False
            with self.assertRaises(TypeError):
                row_obj.pop('ready')

            # epoch 未变时零拷贝命中返回 (ep1, None)
            ep_same, snap_none = store.baseline_states_for_planner_ro(known_epoch=ep1)
            self.assertEqual(ep_same, ep1)
            self.assertIsNone(snap_none)

            # 经 delete_stale_v2_baseline_states 删除陈旧键：不清空 _baseline_planner_cache 且 epoch 精确推进
            cache_id_before = id(store._baseline_planner_cache)
            deleted = store.delete_stale_v2_baseline_states([st_stale['key']])
            self.assertEqual(deleted, 1)
            self.assertIsNotNone(store._baseline_planner_cache)
            self.assertEqual(id(store._baseline_planner_cache), cache_id_before)
            ep2, snap2 = store.baseline_states_for_planner_ro(known_epoch=ep1)
            self.assertGreater(ep2, ep1)
            self.assertIn(st_keep['key'], snap2)
            self.assertNotIn(st_stale['key'], snap2)
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 7：market_tickers & active_pairs 事务回滚 + 外部连接 data_version + ATTACH public 零脏读（P1-5）
    # ------------------------------------------------------------------
    def test_07_market_tickers_and_active_pairs_rollback_external_and_attach(self):
        db_path = os.path.join(self.tmpdir, 'p15.db')
        store = Store(db_path)
        try:
            k = 'binance:future:BTCUSDT'
            cols = ('market_key', 'mid', 'volume', 'at', 'received_at', 'volume_basis')
            store.replace_public_rows('market_tickers', cols, 1, [(k, '100', '5000000', NOW, NOW, 'quote')])
            t0 = store.market_tickers([k])
            self.assertEqual(t0[k]['mid'], '100')

            # 事务内改 market_tickers 后回滚：零脏读！
            try:
                with store.transaction():
                    store.replace_public_rows('market_tickers', cols, 1, [
                        (k, '999', '5000000', NOW + 1, NOW + 1, 'quote')
                    ])
                    raise RuntimeError('force_rollback_tickers')
            except RuntimeError:
                pass
            t_after_rb = store.market_tickers([k])
            self.assertEqual(t_after_rb[k]['mid'], '100', 'market_tickers 回滚后绝不可返回脏缓存')

            # 外部独立连接直接更新 market_tickers：PRAGMA data_version 立即失效缓存！
            ext_conn = sqlite3.connect(db_path, isolation_level=None)
            try:
                ext_conn.execute(
                    "UPDATE market_tickers SET mid='123.45' WHERE market_key=?", (k,)
                )
            finally:
                ext_conn.close()
            t_after_ext = store.market_tickers([k])
            self.assertEqual(t_after_ext[k]['mid'], '123.45', '外部连接更新 market_tickers 必须立即穿透缓存')

            # active_pairs_ro() 与 pairs(active=True) 事务回滚 + 外部连接写入 + 只读不可变性
            p1 = {'id': 'pair-1', 'base': 'BTC', 'state': 'OPEN', 'instruments': []}
            store.pair(p1)
            ap1 = store.active_pairs_ro()
            self.assertEqual(len(ap1), 1)
            self.assertEqual(ap1[0]['id'], 'pair-1')
            with self.assertRaises(TypeError):
                ap1[0]['state'] = 'CLOSED'

            try:
                with store.transaction():
                    store.pair({'id': 'pair-rb', 'base': 'ETH', 'state': 'OPEN', 'instruments': []})
                    self.assertEqual(len(store.active_pairs_ro()), 2)
                    raise RuntimeError('force_rollback_pairs')
            except RuntimeError:
                pass
            self.assertEqual([p['id'] for p in store.active_pairs_ro()], ['pair-1'])

            ext_conn2 = sqlite3.connect(db_path, isolation_level=None)
            try:
                ext_conn2.execute(
                    "INSERT INTO pairs(id, value) VALUES (?, ?)",
                    ('pair-ext', json.dumps({'id': 'pair-ext', 'base': 'SOL', 'state': 'OPEN', 'instruments': []})),
                )
            finally:
                ext_conn2.close()
            self.assertEqual({p['id'] for p in store.active_pairs_ro()}, {'pair-1', 'pair-ext'})
            # P1-1 红队回归：外连写库后，二次调用 active_pairs_ro() 必须命中缓存（0 次 SELECT FROM main.pairs），
            # 且重复 quick_unchanged_since() 绝不可持续递增 universe_decisions_rev_hint()！
            ap_sql = []
            store.db.set_trace_callback(ap_sql.append)
            try:
                self.assertEqual({p['id'] for p in store.active_pairs_ro()}, {'pair-1', 'pair-ext'})
            finally:
                store.db.set_trace_callback(None)
            self.assertFalse(any('FROM main.pairs' in s for s in ap_sql), f'外连写后二次 active_pairs_ro 应命中缓存: {ap_sql}')
            tok_q = store.quick_change_token()
            h_before = store.universe_decisions_rev_hint()
            self.assertTrue(store.quick_unchanged_since(tok_q))
            self.assertTrue(store.quick_unchanged_since(tok_q))
            self.assertEqual(store.universe_decisions_rev_hint(), h_before, '稳态 quick_unchanged_since 不得反复递增 hint_seq')

            # ATTACH public 库场景：外部连接修改 ATTACHed public 库，_public_db_version_locked 必须感知 data_version 变化
            pub_path = os.path.join(self.tmpdir, 'public_attach.db')
            pub_init = sqlite3.connect(pub_path, isolation_level=None)
            try:
                pub_init.execute("CREATE TABLE public_ping (id INTEGER PRIMARY KEY, v TEXT)")
                pub_init.execute("INSERT INTO public_ping VALUES (1, 'v1')")
            finally:
                pub_init.close()
            with store.lock:
                store.db.execute("ATTACH DATABASE ? AS public", (pub_path,))
            t_pub1 = store.market_tickers([k])
            self.assertEqual(t_pub1[k]['mid'], '123.45')
            ver_before_pub = store._market_tickers_cache_ver
            self.assertIsNotNone(ver_before_pub)
            self.assertTrue(any(entry[0] == 'public' for entry in ver_before_pub[3]))
            pub_ext = sqlite3.connect(pub_path, isolation_level=None)
            try:
                pub_ext.execute("UPDATE public_ping SET v='v2' WHERE id=1")
            finally:
                pub_ext.close()
            with store.lock:
                ver_after_pub = store._public_db_version_locked()
            self.assertNotEqual(ver_after_pub, ver_before_pub, 'ATTACH public 库外部写入必须推进 _public_db_version_locked')
            ep_before_pub = store._market_tickers_cache_epoch
            store.market_tickers([k])
            self.assertGreater(store._market_tickers_cache_epoch, ep_before_pub, 'ATTACH public data_version 变化必须刷新 market_tickers 缓存')
            with store.lock:
                store.db.execute("DETACH DATABASE public")
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 8：MdLink 游标切分 + 多帧混排（BOOK_BATCH + PONG + SLOT_EVENT + 半帧 + 坏帧）零 BufferError（P0-3）
    # ------------------------------------------------------------------
    def test_08_md_link_mixed_frames_partial_and_protocol_error_zero_buffer_error(self):
        link = MdLink(socket_path='unused', verify_clock_proof=False)
        received_batches = []
        received_events = []

        def on_batch(batch_mono_ns, batch_flags, records):
            # 刻意走 _accepts_fast_records=True 触发显式 with memoryview(rx_buf) 零拷贝路径
            self.assertIsInstance(records, list)
            self.assertEqual(len(records), 1)
            received_batches.append((batch_mono_ns, batch_flags, records))

        on_batch._accepts_fast_records = True

        def on_slot_event(msg):
            self.assertIsInstance(msg, dict)
            received_events.append(msg)

        link.set_handlers(on_book_batch=on_batch, on_slot_event=on_slot_event)

        mono_ns = int(time.monotonic() * 1e9)
        wall_ns = int(NOW * 1e9)
        batch_blob = _pack_batch(mono_ns, [
            _pack_top_record(0, 1, 1, 0, 1, mono_ns, wall_ns, int(NOW * 1000),
                             [(b'100.0', b'5')], [(b'100.1', b'5')]),
        ])
        f_batch1 = encode_frame(L.MSG_BOOK_BATCH, batch_blob, seq_or_req_id=1)
        f_pong = encode_frame(
            L.MSG_PONG,
            json.dumps({'t0_mono_ns': mono_ns, 't1_mono_ns': mono_ns}).encode('utf-8'),
            seq_or_req_id=99,
        )
        slot_blob = L.SLOT_EVENT_STRUCT.pack(1, 1, 1, 1, 0, int(NOW * 1000), mono_ns)
        f_slot = encode_frame(L.MSG_SLOT_EVENT, slot_blob, seq_or_req_id=2)
        f_batch2 = encode_frame(L.MSG_BOOK_BATCH, batch_blob, seq_or_req_id=3)
        f_bye = encode_frame(L.MSG_GOODBYE, b'{"reason":"bye"}', seq_or_req_id=100)
        stream1 = f_batch1 + f_pong + f_slot + f_batch2 + f_bye

        # 使用真实 TCP loopback 套接字按碎片切分发送（跨帧头/帧体半帧）验证 0 BufferError
        s_client, s_server = socket.socketpair()
        try:
            def sender():
                try:
                    pos = 0
                    for step in (7, 13, 19, 11, 29, 1024):
                        if pos >= len(stream1):
                            break
                        s_server.sendall(stream1[pos:pos + step])
                        pos += step
                        time.sleep(0.002)
                    if pos < len(stream1):
                        s_server.sendall(stream1[pos:])
                    s_server.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

            th = threading.Thread(target=sender, daemon=True)
            th.start()
            reason = link._session_loop(s_client, mono_ns, wall_ns)
            th.join(timeout=2.0)
            self.assertEqual(reason, 'peer_eof')
            self.assertEqual(len(received_batches), 2)
            self.assertEqual(len(received_events), 1)
            self.assertEqual(received_events[0]['idx'], 1)
        finally:
            s_client.close()
            s_server.close()

        # 第二段：先送有效 MSG_BOOK_BATCH，紧跟非法魔数触发 ProtocolError，验证 finally 压缩无 BufferError
        s_client2, s_server2 = socket.socketpair()
        try:
            bad_stream = f_batch1 + b'\xde\xad\xbe\xef' + b'\x00' * 32
            s_server2.sendall(bad_stream)
            s_server2.shutdown(socket.SHUT_WR)
            with self.assertRaises(ProtocolError):
                link._session_loop(s_client2, mono_ns, wall_ns)
            self.assertEqual(len(received_batches), 3)
        finally:
            s_client2.close()
            s_server2.close()

    # ------------------------------------------------------------------
    # 对抗组 9：phase3_mode=0 与 UNSUB_ACK 0ms 响应 + refresh() 快跳 + procfs 1.0s TTL（P0-7）
    # ------------------------------------------------------------------
    def test_09_refresh_fast_skip_zero_ms_mode0_unsub_ack_and_mem_ttl(self):
        now = [NOW]
        leg0 = _inst('binance', 'BTC', 'USDT')
        leg1 = _inst('bitget', 'BTC', 'USDT')
        store, market, accounts, eng, md, bus, warmer = _build_engine_harness(self.tmpdir, now, [leg0, leg1])
        try:
            store.set_meta('phase3_runtime', {'mode': 3, 'version': 7, 'source': 'admin_api', 'updated_at': now[0]})
            coord = Phase3Coordinator(eng, store, {'CROSSEX_PHASE3_MODE': '3'}, ())
            coord.ws = md
            coord.warmer = warmer
            coord.markets = {i.market.key: i for i in (leg0, leg1)}
            coord.version = 7
            coord.next_catalog = time.monotonic() + 30.0
            coord._synced_ws_topology_ver = md.topology_version()
            eng.phase3_mode = 3
            eng.phase3_version = 7
            # 预热 cooldown active cache 并跑 2 轮 refresh 建立 _projection 与 _refresh_fast_token
            store.active_instrument_cooldown_keys(now[0], allow_replay=True)
            coord.refresh()
            coord.refresh()
            self.assertIsNotNone(coord._refresh_fast_token)

            # 稳态第 3 轮：命中快跳，不触发 _refresh_projection！
            with patch.object(coord, '_refresh_projection', side_effect=AssertionError('should_fast_skip')):
                coord.refresh()

            # 模拟外部独立 SQLite 连接将 phase3_runtime 改为 mode=0：0ms 立即退出快跳并停机！
            ext = sqlite3.connect(str(store._baseline_path), isolation_level=None)
            try:
                ext.execute(
                    "UPDATE main.meta SET value=? WHERE key='phase3_runtime'",
                    (json.dumps({'mode': 0, 'version': 8, 'source': 'admin_api', 'updated_at': now[0] + 1}),),
                )
            finally:
                ext.close()
            with patch.object(coord, '_retire') as retire_spy:
                coord.refresh()
            retire_spy.assert_called_once()
            self.assertEqual(eng.phase3_mode, 0)
            self.assertIsNone(coord._refresh_fast_token)

            # 恢复 mode=3 并测试 UNSUB_ACK 拓扑变化 0ms 响应
            store.set_meta('phase3_runtime', {'mode': 3, 'version': 9, 'source': 'admin_api', 'updated_at': now[0] + 2})
            coord.ws = md
            coord.warmer = warmer
            coord.markets = {i.market.key: i for i in (leg0, leg1)}
            coord.version = 9
            coord.next_catalog = time.monotonic() + 30.0
            coord._synced_ws_topology_ver = md.topology_version()
            eng.phase3_mode = 3
            eng.phase3_version = 9
            coord.refresh()
            coord.refresh()
            self.assertIsNotNone(coord._refresh_fast_token)
            # 模拟 WS 收到 UNSUB_ACK 推进 topology_version
            with md._lock:
                md._topology_ver += 1
            with patch.object(coord, '_refresh_projection', wraps=coord._refresh_projection) as proj_spy:
                coord.refresh()
            self.assertEqual(coord._synced_ws_topology_ver, md.topology_version())
            self.assertIsNone(coord._refresh_fast_token)
            self.assertEqual(proj_spy.call_count, 0)  # topo_changed => steady=False 走拓扑同步分支

            # 验证 _apply_w7_mem_gate 对默认 read_process_memory_mb 1.0s 节流，自定义 mem_reader 不节流
            read_calls = [0]
            def fake_proc_read():
                read_calls[0] += 1
                return 200.0

            w7 = {'mem_hard_mb': 1024, 'mem_soft_mb': 800, 'sentinel_mode': 'off'}
            with patch.object(main_mod, 'read_process_memory_mb', fake_proc_read):
                coord_proc = Phase3Coordinator(eng, store, {}, (), mem_reader=fake_proc_read)
                coord_proc._apply_w7_mem_gate(w7)
                coord_proc._apply_w7_mem_gate(w7)
                self.assertEqual(read_calls[0], 1, '默认 procfs 读取器 1.0s 内应节流仅读 1 次')
            custom_calls = [0]
            def custom_reader():
                custom_calls[0] += 1
                return 250.0
            coord_custom = Phase3Coordinator(eng, store, {}, (), mem_reader=custom_reader)
            coord_custom._apply_w7_mem_gate(w7)
            coord_custom._apply_w7_mem_gate(w7)
            self.assertEqual(custom_calls[0], 2, '自定义 mem_reader 不受 1.0s 节流影响')
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 10：差量 _refresh_floors (patch_pair_floors) 不掉无关 F0 + reconcile() 5 元组与双表缓存（P2-4, P1-6）
    # ------------------------------------------------------------------
    def test_10_delta_patch_pair_floors_and_reconcile_caches(self):
        now = [NOW]
        b0 = _inst('binance', 'BTC', 'USDT')
        b1 = _inst('bitget', 'BTC', 'USDT')
        e0 = _inst('binance', 'ETH', 'USDT')
        e1 = _inst('bitget', 'ETH', 'USDT')
        p_btc = (b0.market.key, b1.market.key)
        p_eth = (e0.market.key, e1.market.key)
        store, market, accounts, eng, md, bus, warmer = _build_engine_harness(self.tmpdir, now, [b0, b1, e0, e1])
        try:
            bus.set_allowed_edges([p_btc, p_eth])
            bus.compile([b0, b1, e0, e1], md.read_books, topology_version=2)
            # 先设置两条边的高地板
            self.assertTrue(bus.set_pair_floors({
                p_btc: (0.015, now[0] + 15.0, False, None),
                p_eth: (0.018, now[0] + 15.0, False, None),
            }, now=now[0]))
            eth_row_before = bus._pair_floors[p_eth]
            # 仅差量更新 p_btc，p_eth 地板必须原封不动，绝不掉回 F0！
            self.assertTrue(bus.patch_pair_floors({
                p_btc: (0.012, now[0] + 15.0, False, None),
            }, pairs={p_btc}, now=now[0]))
            self.assertAlmostEqual(bus._pair_floors[p_btc][0], 0.012)
            self.assertEqual(bus._pair_floors[p_eth], eth_row_before)
            self.assertEqual(bus.floor_metrics(now[0])['active'], 2)

            # 验证双表缓存（program_contracts & journal_positions）：orders 或 pairs 任一写入立即失效！
            self.assertEqual(program_contracts(store), set())
            self.assertEqual(journal_positions(store), {})
            # 仅写 pairs 表（活跃 maker_taker 预留）：program_contracts 必须立即看见新合约
            store.pair({
                'id': 'mk-1',
                'base': 'BTC',
                'state': 'OPENING',
                'entry_mode': 'maker_taker',
                'maker_phase': 'RESTING',
                'instruments': [b0.dump(), b1.dump()],
            })
            pc = program_contracts(store)
            self.assertIn(('crossex', b0.symbol), pc)
            self.assertIn(('bitget', b1.symbol), pc)
            # 仅写 orders 表（零成交 INTENT）：orders_full_version 递增，program_contracts 立即看见
            store.save_order({
                'cid': 'cid-intent-1',
                'pair_id': 'pair-o1',
                'leg': 0,
                'reduce_only': False,
                'position_side': 'LONG',
                'state': 'INTENT',
                'quantity': '1',
                'filled': '0',
                'price': '100',
                'instrument': e0.dump(),
            })
            pc2 = program_contracts(store)
            self.assertIn(('crossex', e0.symbol), pc2)

            # P2-1 红队回归：read_snapshot() 内 journal_positions 仍回退 orders_full_version 缓存而非丧失缓存
            with store.read_snapshot():
                jp_snap1 = journal_positions(store)
                jp_snap2 = journal_positions(store)
            self.assertEqual(jp_snap1, jp_snap2)

            # 真实调用 eng.reconcile(use_cached_snapshot=True) 验证 5 元组跳过 plain() 与 account_risk_snapshot 重写
            snap = {
                'captured_at': now[0],
                'snapshot_version': 42,
                'equity': '20000',
                'equity_by_venue': {'crossex': '10000', 'bitget': '10000'},
                'positions': {},
                'notionals': {},
                'margins': {},
                'raw_positions': {'crossex': [], 'bitget': []},
                'liabilities': [],
                'external_fx': {},
                'raw_accounts': {},
                'program_contracts': [list(k) for k in sorted(program_contracts(store))],
            }
            eng.account_cache.publish(snap)
            pub_ver = eng.account_cache.read()['snapshot_version']
            store.set_meta('account_snapshot_version', pub_ver)
            with patch.object(eng.external, 'records', return_value={'ext-1': {'forbidden': True}}), \
                 patch.object(engine_mod, 'plain', wraps=engine_mod.plain) as plain_spy, \
                 patch.object(eng, 'reconcile_positions', return_value=True), \
                 patch.object(eng, '_evaluate_program_snapshot', return_value=None):
                eng.reconcile(use_cached_snapshot=True)
                self.assertIsNotNone(store.meta('account_risk_snapshot'), '首次 reconcile 必须真实落盘 account_risk_snapshot')
                self.assertIsNotNone(eng._last_persisted_risk_snap_key)
                calls_after_1 = plain_spy.call_count
                self.assertGreaterEqual(calls_after_1, 1, '首次 reconcile 应调用 plain() 落盘 account_risk_snapshot')
                eng.reconcile(use_cached_snapshot=True)
                self.assertEqual(plain_spy.call_count, calls_after_1, '未变快照二次 reconcile 必须由 5 元组跳过 plain()')
                # 外部修改 account_risk_snapshot 后 rev 变更，第 3 次 reconcile 必须重新调用 plain()
                store.set_meta('account_risk_snapshot', {'captured_at': now[0] - 1, 'snapshot_version': 41})
                eng.reconcile(use_cached_snapshot=True)
                self.assertGreater(plain_spy.call_count, calls_after_1, 'account_risk_snapshot 变更后必须重新调用 plain()')

            # P1-3 红队回归：_sync_bus_floors 在 store.lock 内预采样 bkey_epochs，提交间隙并发写新样本绝不被吞！
            bkey_btc = pair_key('BTC', 'binance', 'bitget')
            _seed_baseline_rows(store, bkey_btc, now[0])
            eng._require_pair_baseline('BTC', [b0, b1])
            ep_before_sync = store.baseline_floor_key_epoch(bkey_btc)
            orig_set_floors = bus.set_pair_floors
            def _race_set_floors(*args, **kwargs):
                res = orig_set_floors(*args, **kwargs)
                # 模拟 set_pair_floors 刚提交完成、_floor_delta_ctx 写入前 exec-baseline 并发写入新样本
                store.add_baseline_samples([(bkey_btc, int((now[0] + 30) // 30), now[0] + 30, '9.5')], now[0] + 30, prune=False)
                return res
            with patch.object(bus, 'set_pair_floors', side_effect=_race_set_floors):
                eng._sync_bus_floors(bus=bus, now=now[0], record_delta_ctx=True)
            ep_after_race = store.baseline_floor_key_epoch(bkey_btc)
            self.assertNotEqual(ep_after_race, ep_before_sync)
            self.assertIsNotNone(eng._floor_delta_ctx)
            self.assertEqual(
                eng._floor_delta_ctx['bkey_epochs'][bkey_btc],
                ep_before_sync,
                '_floor_delta_ctx 必须记录 store.lock 预采样旧 epoch，绝不可吞掉并发新样本',
            )
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 11：WP-8B/8C 综合不变式（非基线解耦 + Class B 不入抑制 + 零 dump + resolve 缓存 + HINT 2->1 + short_view 零 replace + D3 + SSL）
    # ------------------------------------------------------------------
    def test_11_class_a_decouple_class_b_never_suppressed_and_wp8c_speedups(self):
        now = [NOW]
        mono = [40_000.0]
        leg0 = _inst('binance', 'AVAX', 'USDT')
        leg1 = _inst('bitget', 'AVAX', 'USDT')
        store, market, accounts, eng, md, bus, warmer = _build_engine_harness(self.tmpdir, now, [leg0, leg1], mono_ref=mono)
        try:
            bkey = pair_key('AVAX', 'binance', 'bitget')
            _seed_baseline_rows(store, bkey, now[0])
            eng._require_pair_baseline('AVAX', [leg0, leg1])
            pair = (leg0.market.key, leg1.market.key)

            # 1) 非基线 Class A (funding_diff) 抑制解耦 sup_bkey=None：基线新样本绝不清除 bus._suppressed！
            series_ok = tuple(
                (Decimal(str(now[0] - 86400.0 + i * 28800.0)), Decimal('0.0001')) for i in range(4)
            )
            for leg, rate in ((leg0, '0.0040'), (leg1, '-0.0040')):
                k = leg.market.key
                with warmer.lock:
                    warmer.current[k] = {'rate': rate, 'next': now[0] + 3600.0, 'interval': 28800, 'captured_at': now[0]}
                    warmer.history[k] = (now[0], now[0] + 1200.0, series_ok)
                    warmer._publish_preflight_ver_snap_locked()
            mono_ns = int(mono[0] * 1e9)
            idx0 = md._slots[leg0.market.key].idx
            idx1 = md._slots[leg1.market.key].idx
            b0 = _pack_batch(mono_ns, [
                _pack_top_record(idx0, 1, 1, 0, 1, mono_ns, int(now[0] * 1e9), int(now[0] * 1000),
                                 [(b'99.99', b'10')], [(b'100.00', b'10')]),
                _pack_top_record(idx1, 1, 1, 0, 1, mono_ns, int(now[0] * 1e9), int(now[0] * 1000),
                                 [(b'100.30', b'10')], [(b'100.31', b'10')]),
            ])
            _feed_batch(md, b0, now[0])
            cand = bus.pop(now[0])
            self.assertIsNotNone(cand)
            eng.ingest_ws(cand)
            sup = bus.get_suppression(pair, now[0])
            self.assertIsNotNone(sup)
            self.assertEqual(sup.reason, 'funding_diff')
            self.assertIsNone(sup.baseline_key)
            # 确定性超标类上限放宽至 120s（LIVE_FUNDING_TTL=60s 不再被旧 30s 截断）
            self.assertGreaterEqual(sup.until_wall, now[0] + 60.0)
            self.assertGreater(sup.until_wall, now[0] + 30.0)
            # 插入基线样本并投递 stale invalidation：bus._suppressed 必须依然有效且不被清！
            store.add_baseline_samples([(bkey, int((now[0] + 30) // 30), now[0] + 30, '0.5')], now[0] + 30, prune=False)
            bus.enqueue_floor_invalidation(frozenset({bkey}))
            self.assertIsNotNone(bus.get_suppression(pair, now[0]))

            # 2) Class B (review_rejected) 绝不入 _suppressed
            bus.clear_suppressions(now=now[0], reevaluate=False)
            for leg in (leg0, leg1):
                k = leg.market.key
                with warmer.lock:
                    warmer.current[k] = {'rate': '0.0001', 'next': now[0] + 3600.0, 'interval': 28800, 'captured_at': now[0]}
                    warmer.history[k] = (now[0], now[0] + 1200.0, series_ok)
                    warmer._publish_preflight_ver_snap_locked()
            with patch.object(warmer, 'interests', return_value=[[{'ok': 1}], [{'ok': 1}]]), \
                 patch.object(eng, '_review_entry', side_effect=ValueError('review_rejected')):
                eng.ingest_ws(cand)
            self.assertEqual(eng.ws_counts['review_rejected'], 1)
            self.assertIsNone(bus.get_suppression(pair, now[0]), 'Class B 拒单严禁写入 CandidateBus._suppressed')

            # 3) P2-2: ExternalRegistry 零 i.dump() 直调 forbidden；ProgramOwnership 亦零 dump 且拦截外部仓
            dump_spy = Mock(side_effect=AssertionError('should_not_call_dump'))
            inst_no_dump = SimpleNamespace(market=leg0.market, symbol=leg0.symbol, dump=dump_spy)
            eng._check_external_instrument(inst_no_dump)
            self.assertEqual(dump_spy.call_count, 0)
            prog = ProgramOwnership(store, lambda: now[0])
            store.set_meta('account_snapshot', {'positions': {f'crossex|{leg0.symbol}|LONG': '1'}})
            eng.external = prog
            with self.assertRaisesRegex(ValueError, '^external_contract_forbidden$'):
                eng._check_external_instrument(inst_no_dump)
            self.assertEqual(dump_spy.call_count, 0)
            eng.external = ExternalRegistry(store, lambda: now[0])

            # 4) Universe.resolve 缓存命中（0 次 meta SQL）+ 多线程并发零 KeyError + catalog hook 安全旁路 + universe_decisions 变更立即失效
            uni = Universe(store, lambda: now[0])
            r1 = uni.resolve([leg0, leg1])
            self.assertIn((id(leg0), id(leg1)), uni._resolve_cache)
            uni_sql = []
            store.db.set_trace_callback(uni_sql.append)
            try:
                r2 = uni.resolve([leg0, leg1])
            finally:
                store.db.set_trace_callback(None)
            self.assertEqual(r1, r2)
            self.assertFalse(any('FROM meta' in s for s in uni_sql), f'resolve 命中缓存不应再查 meta: {uni_sql}')
            # 多线程并发读写 _resolve_cache 零 KeyError（P1-2 红队回归）
            race_errs = []
            def _worker_resolve():
                try:
                    for _ in range(40):
                        uni.resolve([leg0, leg1])
                except Exception as exc:
                    race_errs.append(exc)
            threads = [threading.Thread(target=_worker_resolve) for _ in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
            self.assertEqual(race_errs, [], f'并发 Universe.resolve 出现异常: {race_errs}')
            store.set_meta('universe_decisions', {'AVAX': {'excluded': True, 'revision': 1}})
            with self.assertRaisesRegex(ValueError, '^excluded$'):
                uni.resolve([leg0, leg1])
            store.set_meta('universe_decisions', {})

            # 5) P1-5: BASELINE_HINT_SQL 双查合一 + 热键 LRU
            now[0] += 31.0
            eng._require_pair_baseline('AVAX', [leg0, leg1])
            hints = []
            self.assertTrue(eng._ws_baseline_ready('AVAX', [leg0, leg1], now[0], eng.opening_limits, out_hint=hints))
            self.assertEqual(len(hints), 1)
            self.assertIsNotNone(hints[0].state_row_data)
            sql_log = []
            store.db.set_trace_callback(sql_log.append)
            try:
                # 第二次 _ws_baseline_ready 命中热键 LRU（0 次 FROM baseline_state SQL！）
                hints2 = []
                self.assertTrue(eng._ws_baseline_ready('AVAX', [leg0, leg1], now[0], eng.opening_limits, out_hint=hints2))
                # 紧随其后的 _require_pair_baseline 复用 hint 跳过 SQL #2（0 次 FROM baseline_state SQL！）
                res = eng._require_pair_baseline('AVAX', [leg0, leg1], persist_unchanged=False, baseline_hint=hints2[0])
                self.assertTrue(res['ready'])
            finally:
                store.db.set_trace_callback(None)
            self.assertFalse(any('FROM baseline_state' in s for s in sql_log), f'预期 0 次 BASELINE_HINT_SQL，实际: {sql_log}')

            # 6) P2-3: WindowCache.short_view 命中不替换 entries[key]（0 dataclasses.replace）
            wc = eng.baseline._cache
            ent_before = wc.entries[bkey]
            stamps = memoryview(ent_before.stamps_bytes).cast('d')
            wc.put_short_view(bkey, ent_before, False, 0, len(stamps), now[0], (Decimal('0'),), Decimal('0'))
            ent_with_view = wc.entries[bkey]
            sv = wc.short_view(bkey, ent_with_view, False, 0, len(stamps), now[0] + 1.0)
            self.assertIsNotNone(sv)
            self.assertIs(wc.entries[bkey], ent_with_view, 'short_view 命中严禁 replace(entry, short_at=now) 整对象分配')

            # 7) D3: CROSSEX_OPTW2_BUS_FLOOR_F1_MODE=live 默认关闭 bus_shadow，显式设 1 恢复
            os.environ['CROSSEX_OPTW2_BUS_FLOOR_F1_MODE'] = 'live'
            os.environ.pop('CROSSEX_BUS_SHADOW_DIAG', None)
            self.assertFalse(eng._bus_shadow_diag_enabled())
            os.environ['CROSSEX_BUS_SHADOW_DIAG'] = '1'
            self.assertTrue(eng._bus_shadow_diag_enabled())
            os.environ['CROSSEX_BUS_SHADOW_DIAG'] = '0'
            self.assertFalse(eng._bus_shadow_diag_enabled())

            # 8) market.py:_dex_ssl_context 复用单一默认 SSLContext
            self.assertIs(market_mod._dex_ssl_context(), market_mod._dex_ssl_context())
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 对抗组 12：CROSSEX_STAGE3C_PERF_FAST_PATH=0 与 STAGE3=0 100% 退化回 0bc337d 语义
    # ------------------------------------------------------------------
    def test_12_rollback_switch_zero_restores_0bc337d_semantics(self):
        # 总门控 STAGE3=0 联动关闭 STAGE3C
        os.environ['CROSSEX_STAGE3_PERF_FAST_PATH'] = '0'
        os.environ['CROSSEX_STAGE3C_PERF_FAST_PATH'] = '1'
        self.assertFalse(stage3c_perf_fast_path_enabled())

        # 单独关闭 STAGE3C=0（STAGE3=1）
        os.environ['CROSSEX_STAGE3_PERF_FAST_PATH'] = '1'
        os.environ['CROSSEX_STAGE3C_PERF_FAST_PATH'] = '0'
        self.assertFalse(stage3c_perf_fast_path_enabled())
        self.assertEqual(_effective_window_proof_limit(), 16384)

        # 1) storage.py:1380 退回 8192 上限（写入 8200 键触发 global_clear_epoch += 1）
        store = Store(os.path.join(self.tmpdir, 'rb12.db'))
        try:
            g0 = store._floor_state.global_clear_epoch
            store.add_baseline_samples([(f'RB{i}|binance|bitget', 100, NOW, '0') for i in range(8200)], NOW, prune=False)
            self.assertEqual(store._floor_state.global_clear_epoch, g0 + 1)

            # 2) Prewarmer 退回每次同值刷新均递增版本
            now = [NOW]
            leg0 = _inst('binance', 'BTC', 'USDT')
            market = _DummyMarket([leg0], now)
            accounts = _DummyAccounts(market, now)
            warmer = Prewarmer(market, accounts, [leg0])
            k0 = leg0.market.key
            snap = {'rate': '0.0001', 'next': NOW + 3600.0, 'interval': 28800, 'captured_at': NOW}
            with warmer.lock:
                warmer._replace_current_locked(k0, {k0: snap}, at=NOW)
                v1 = warmer.funding_versions[k0]
                warmer._replace_current_locked(k0, {k0: dict(snap, captured_at=NOW + 5.0)}, at=NOW + 5.0)
                v2 = warmer.funding_versions[k0]
            self.assertEqual(v2, v1 + 1)

            # 3) WindowCache.short_view 退回原 replace(entry, short_at=now)
            wc = WindowCache()
            stamps = array('d', (NOW - 30 * (32 - i) for i in range(32)))
            vals = ['0'] * 32
            stats = dict(baseline_bps='0', mad_bps='0', count=32, first_at=stamps[0], latest_at=stamps[-1])
            wc.put_columns('K|a|b', stamps[0], stamps[-1], (32, 0, None), stamps, vals, stats, no_future=True, evict=True)
            e0 = wc.entries['K|a|b']
            wc.put_short_view('K|a|b', e0, False, 0, 32, NOW, (Decimal('0'),), Decimal('0'))
            e1 = wc.entries['K|a|b']
            wc.short_view('K|a|b', e1, False, 0, 32, NOW + 1.0)
            self.assertIsNot(wc.entries['K|a|b'], e1)
            self.assertEqual(wc.entries['K|a|b'].short_at, NOW + 1.0)

            # 4) D3 退回默认开启 shadow
            os.environ['CROSSEX_OPTW2_BUS_FLOOR_F1_MODE'] = 'live'
            os.environ.pop('CROSSEX_BUS_SHADOW_DIAG', None)
            eng = engine_mod.Engine(store, market, accounts, clock=lambda: now[0])
            self.assertTrue(eng._bus_shadow_diag_enabled())
        finally:
            store.close()


if __name__ == '__main__':
    unittest.main()

"""Wave 4 non-market opening bottleneck tests (pure stdlib unittest for Windows + WSL Py3.10)."""
from collections import Counter, OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.baseline import (
    BATCH_URLS,
    Baseline,
    _baseline_cold_shards,
    _baseline_due_ready_cap,
    pair_key,
)
from tools.crossex_exec.engine import Engine, _ws_sync_peer_prefetch_mode
from tools.crossex_exec.optw3_policy import evaluate_ws_synchronized_outlier
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.storage import Store
from tools.crossex_exec.ws_books import BookView, WsBooks
from tools.crossex_exec.ws_residency import ResidencyPlanner, _ws_dex_peers

NOW = 1700000000.0


def _inst(exchange, base='H', *, quote='USDT', multiplier='1', raw_symbol=None):
    rb = base
    if raw_symbol is None:
        if exchange == 'gate':
            raw_symbol = f'{base}_{quote}'
        elif exchange == 'okx':
            raw_symbol = f'{base}-{quote}-SWAP'
        else:
            raw_symbol = f'{base}{quote}'
    m = Market(exchange, 'future', raw_symbol)
    spec = Spec(rb, quote, '0.1', '0.1', '5', '1', '1', '100000')
    return Instrument(
        m, spec, f'{exchange.upper()}_FUTURE_{rb}_{quote}', '0.0001',
        category='crypto', canonical_base=base, quantity_multiplier=str(multiplier),
    )


def _book(mid, *, ts=NOW, recv=None, spread='0.02'):
    m = dec(mid)
    half = dec(spread) / 2
    r = ts if recv is None else recv
    return Book([[str(m - half), '100']], [[str(m + half), '100']], r, ts)


def _bare_engine():
    eng = Engine.__new__(Engine)
    eng.clock = lambda: NOW
    eng._closed = False
    eng.shutdown_requested = False
    eng._ws_optw3_diag = Counter()
    eng._ws_funnel = Counter()
    eng._ws_peer_prefetch_lock = threading.Lock()
    eng._ws_peer_prefetch_closed = False
    eng._ws_peer_prefetch_gen = 0
    eng._ws_peer_prefetch_seq = 0
    eng._ws_peer_prefetch_inflight = {}
    eng._ws_peer_prefetch_futures = set()
    eng._ws_peer_prefetch_last_at = OrderedDict()
    eng._ws_peer_prefetch_ex_last_at = {}
    eng._ws_peer_rest_cache = OrderedDict()
    eng._ws_peer_prefetch_diag = Counter()
    eng._ws_peer_prefetch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='test-peer-pf')
    eng._ws_retry_lock = threading.Lock()
    eng._ws_recent = {}
    eng._ws_indep_reject = OrderedDict()
    eng._ws_post_gate_funding_reject = OrderedDict()
    eng._ws_preflight_retry = OrderedDict()
    eng._ws_retry_ready = set()
    eng.ws_books = None
    eng.ws_markets = {}
    eng.ws_counts = Counter()
    eng.ws_diag_counts = Counter()
    eng.ws_latency = {k: deque(maxlen=16) for k in (
        'local_receipt_to_review', 'local_receipt_to_write', 'rx_to_enqueue',
        'enqueue_to_review', 'first_enqueue_to_review')}
    eng.universe = SimpleNamespace(eligibility=lambda inst: ('crypto', 'confirmed'), mappings=lambda: [])
    eng.market = SimpleNamespace(mapping={}, _last_ticker_rows={}, peer_reference_books=MagicMock(return_value=[]))
    eng.baseline = SimpleNamespace(
        short_window_assessment=lambda *a, **k: dict(active=False, b10m_bps=None, sample_count=0),
    )
    eng.phase3_mode = 3
    eng.opening_limits = OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '6'})
    return eng


class Wave4ABaselineTuningTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        for k in ('CROSSEX_OPTW_BASELINE_COLD_SHARDS', 'CROSSEX_OPTW_BASELINE_COLD_MIN_KEYS',
                  'CROSSEX_OPTW_BASELINE_DUE_READY_CAP',
                  'CROSSEX_BASELINE_READER_CACHE_KB', 'CROSSEX_OPTW_P4A_FAST_PATH'):
            os.environ.pop(k, None)

    def test_cold_shards_parsing_and_18_shard_full_coverage_with_metrics(self):
        self.assertEqual(_baseline_cold_shards(), 10)
        for bad in ('', '0', '9', '41', '-5', '18.0', 'abc', 'true', '9' * 10000):
            os.environ['CROSSEX_OPTW_BASELINE_COLD_SHARDS'] = bad
            self.assertEqual(_baseline_cold_shards(), 10, bad[:20])
        os.environ['CROSSEX_OPTW_BASELINE_COLD_SHARDS'] = '18'
        self.assertEqual(_baseline_cold_shards(), 18)

        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / 'w4a.db') as store:
                baseline = Baseline(store, clock=lambda: NOW)
                # 未跑轮次前不注入多余轮次字段（兼容 P4A 空诊断断言）。
                self.assertNotIn('rounds', baseline.diag_metrics())

                bases = ('BTC', 'ETH', 'SOL')
                mids = {ex: dict.fromkeys(bases, '100') for ex in BATCH_URLS}
                os.environ['CROSSEX_OPTW_BASELINE_COLD_MIN_KEYS'] = '0'
                # 首轮建立 baseline_state，避免新键优先通道干扰 18 轮纯分片统计。
                os.environ['CROSSEX_OPTW_BASELINE_COLD_SHARDS'] = '10'
                os.environ['CROSSEX_OPTW_BASELINE_COLD_MIN_KEYS'] = '99999'
                baseline.record_pipeline(
                    mids, bases, NOW, (), NOW, set(),
                    active=lambda: True, quotes_valid=lambda: True, on_v2_error=lambda e: self.fail(e),
                )
                os.environ['CROSSEX_OPTW_BASELINE_COLD_SHARDS'] = '18'
                os.environ['CROSSEX_OPTW_BASELINE_COLD_MIN_KEYS'] = '0'
                visited = Counter()
                orig = baseline._record_key_states

                def track(keys, *a, **kw):
                    visited.update(keys)
                    return orig(keys, *a, **kw)

                with patch.object(baseline, '_record_key_states', side_effect=track):
                    for n in range(1, 19):
                        at = NOW + 30 * n
                        baseline.record_pipeline(
                            mids, bases, at, (), at, set(),
                            active=lambda: True, quotes_valid=lambda: True,
                            on_v2_error=lambda e: self.fail(e),
                        )
                all_v1 = set(baseline._v1_round_keys(bases))
                self.assertEqual(visited, Counter({k: 1 for k in all_v1}))
                dm = baseline.diag_metrics()
                self.assertEqual(dm['cold_shards'], 18)
                self.assertEqual(dm['rounds'], 19)
                self.assertEqual(dm.get('quotes_wiped', 0), 0)
                self.assertGreaterEqual(dm['last_publish_ms'], 0.0)

                # quotes_valid=False 必须清空 baseline_quotes 并递增 quotes_wiped。
                baseline.record_pipeline(
                    mids, bases, NOW + 600, (), NOW + 600, set(),
                    active=lambda: True, quotes_valid=lambda: False,
                    on_v2_error=lambda e: self.fail(e),
                )
                self.assertEqual(baseline.latest('BTC'), dict(at=NOW + 600, mids={}))
                self.assertEqual(baseline.diag_metrics()['quotes_wiped'], 1)

    def test_baseline_reader_cache_kb_config_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / 'rc.db') as store:
                with store.baseline_reader() as reader:
                    self.assertEqual(reader.db.execute('PRAGMA cache_size').fetchone()[0], -4096)
                os.environ['CROSSEX_BASELINE_READER_CACHE_KB'] = '16384'
                with store.baseline_reader() as reader:
                    self.assertEqual(reader.db.execute('PRAGMA cache_size').fetchone()[0], -16384)
                for bad in ('1024', '99999', 'abc', '-8192', '9' * 10000):
                    os.environ['CROSSEX_BASELINE_READER_CACHE_KB'] = bad
                    with store.baseline_reader() as reader:
                        self.assertEqual(reader.db.execute('PRAGMA cache_size').fetchone()[0], -4096, bad[:20])

    def test_due_ready_cap_shatters_thundering_herd_while_keeping_blocked_unbounded(self):
        self.assertIsNone(_baseline_due_ready_cap())
        for bad in ('', '0', '31', '2049', '-1', 'abc', '9' * 10000):
            os.environ['CROSSEX_OPTW_BASELINE_DUE_READY_CAP'] = bad
            self.assertIsNone(_baseline_due_ready_cap(), bad[:20])
        os.environ['CROSSEX_OPTW_BASELINE_DUE_READY_CAP'] = '384'
        self.assertEqual(_baseline_due_ready_cap(), 384)

        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / 'herd.db') as store:
                keys = [f'C{i}|binance|bybit' for i in range(10)]
                with store.transaction():
                    # 2 个 blocked=1 到期 + 1 个 checked_at=NULL 脏行 + 7 个常规 ready=1 到期（不同过期时间）
                    for idx, k in enumerate(keys):
                        if idx < 2:
                            store.db.execute(
                                'INSERT INTO baseline_state VALUES (?,?,?,?,?,?,?,?,?,?)',
                                (k, '100', '1', 500, NOW - 20000, NOW, 1, 1, NOW - 610, NOW - 610),
                            )
                        elif idx == 2:
                            store.db.execute(
                                'INSERT INTO baseline_state VALUES (?,?,?,?,?,?,?,?,?,?)',
                                (k, '1', '1', 500, NOW - 20000, NOW, 1, 0, None, NOW - 610),
                            )
                        else:
                            # idx=3 最老 (NOW-700)，idx=9 最新 (NOW-640)
                            store.db.execute(
                                'INSERT INTO baseline_state VALUES (?,?,?,?,?,?,?,?,?,?)',
                                (k, '1', '1', 500, NOW - 20000, NOW, 1, 0, NOW - 700 + (idx - 3) * 10, NOW - 610),
                            )
                # ready_due_limit=None（默认）返回全部 10 个
                unbounded = store.priority_baseline_keys(keys, NOW, 600, lambda: True, limit=16)
                self.assertEqual(set(unbounded), set(keys))
                # ready_due_limit=2：全部 3 个 critical (2 blocked + 1 NULL) 必须全返回 + 最老 2 个 ready (idx 3, 4)
                capped = store.priority_baseline_keys(keys, NOW, 600, lambda: True, limit=16, ready_due_limit=2)
                self.assertEqual(capped[:3], keys[:3])
                self.assertEqual(capped[3:], [keys[3], keys[4]])


class Wave4B1DexPeersResidencyTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        os.environ.pop('CROSSEX_WS_DEX_PEERS', None)

    def test_dex_peers_env_parsing_and_4_venue_aster_pack(self):
        self.assertEqual(_ws_dex_peers(), 2)
        for bad in ('', '0', '1', '5', 'abc', '3.0', '9' * 10000):
            os.environ['CROSSEX_WS_DEX_PEERS'] = bad
            self.assertEqual(_ws_dex_peers(), 2, bad[:20])
        os.environ['CROSSEX_WS_DEX_PEERS'] = '3'
        self.assertEqual(_ws_dex_peers(), 3)

        group = (
            _inst('aster', 'IDOL'),
            _inst('binance', 'IDOL'),
            _inst('bybit', 'IDOL'),
            _inst('okx', 'IDOL'),
            _inst('gate', 'IDOL'),
        )
        quotes = {i.market.key: {'mid': '100', 'volume': '5000000'} for i in group}
        # 默认 2 旁观 -> 3 槽
        os.environ.pop('CROSSEX_WS_DEX_PEERS', None)
        p2 = ResidencyPlanner(capacity=16).plan(
            [('IDOL', group)], quotes, now=NOW, dex_live_exchanges={'aster'},
        )
        self.assertEqual(len(p2.markets), 3)

        # 配置 CROSSEX_WS_DEX_PEERS=3 -> 4 槽 (aster + 3 CEX)
        os.environ['CROSSEX_WS_DEX_PEERS'] = '3'
        p3 = ResidencyPlanner(capacity=16).plan(
            [('IDOL', group)], quotes, now=NOW, dex_live_exchanges={'aster'},
        )
        self.assertEqual(len(p3.markets), 4)
        self.assertIn('aster|future|IDOLUSDT', p3.markets)
        self.assertEqual(p3.buckets['dex'], 4)


class Wave4B2And4B3WsSyncPeerPrefetchTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        for k in ('CROSSEX_OPTW3_WS_PEER_REFRESH', 'CROSSEX_OPTW3_PEER_CONSENSUS',
                  'CROSSEX_OPTW3_MISSING_LEG_REF', 'CROSSEX_OPTW3_FAVORABLE_FUNDING',
                  'CROSSEX_OPTW3_WS_SYNC_PEER_PREFETCH'):
            os.environ.pop(k, None)

    def test_leg_skew_and_age_never_relaxed_by_max_peer_skew_ms(self):
        limits = OpeningLimits({'CROSSEX_MAX_BOOK_SKEW_MS': '500', 'CROSSEX_MAX_BOOK_AGE_SECONDS': '1'})
        mids = {'binance': '100', 'bybit': '100', 'okx': '100', 'gate': '100'}
        # 交易双腿偏斜 600ms > 500ms：即使 max_peer_skew_ms=5000 也必须严格拒绝！
        ev, sub, _ = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'),
            [_book('100.20', ts=NOW - 0.10), _book('100.55', ts=NOW - 0.70)],
            mids, {'okx': dec('100.20'), 'gate': dec('100.20')}, dec('30'), limits,
            now=NOW, ref_at=NOW - 0.70, min_live_peers=2,
            leg_ts=(NOW - 0.10, NOW - 0.70), peer_ts={'okx': NOW - 0.20, 'gate': NOW - 0.20},
            max_peer_skew_ms=5000.0,
        )
        self.assertIsNone(ev)
        self.assertEqual(sub, 'ws_sync_skew_exceeded')

        # 交易腿年龄 1.2s > 1s：即使 max_peer_skew_ms=5000 也必须拒绝！
        ev2, sub2, _ = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'),
            [_book('100.20', ts=NOW - 1.20), _book('100.55', ts=NOW - 1.10)],
            mids, {'okx': dec('100.20'), 'gate': dec('100.20')}, dec('30'), limits,
            now=NOW, ref_at=NOW - 1.20, min_live_peers=2,
            leg_ts=(NOW - 1.20, NOW - 1.10), peer_ts={'okx': NOW - 0.20, 'gate': NOW - 0.20},
            max_peer_skew_ms=5000.0,
        )
        # max_peer_skew_ms 超过 5000ms 上限必须被策略层拒绝！
        ev3, sub3, _ = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'),
            [_book('100.20', ts=NOW - 0.10), _book('100.55', ts=NOW - 0.10)],
            mids, {'okx': dec('100.20'), 'gate': dec('100.20')}, dec('30'), limits,
            now=NOW, ref_at=NOW - 0.10, min_live_peers=2,
            leg_ts=(NOW - 0.10, NOW - 0.10), peer_ts={'okx': NOW - 0.20, 'gate': NOW - 0.20},
            max_peer_skew_ms=60000.0,
        )
        self.assertIsNone(ev3)
        self.assertEqual(sub3, 'ws_sync_invalid')

        # 策略层直接校验 peer_sources：纯 rest 必报 ws_sync_no_ws_peer，未知来源报 ws_sync_invalid！
        ev4, sub4, _ = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'),
            [_book('100.20', ts=NOW - 0.10), _book('100.55', ts=NOW - 0.10)],
            mids, {'okx': dec('100.20'), 'gate': dec('100.20')}, dec('30'), limits,
            now=NOW, ref_at=NOW - 0.10, min_live_peers=2,
            leg_ts=(NOW - 0.10, NOW - 0.10), peer_ts={'okx': NOW - 0.10, 'gate': NOW - 0.10},
            peer_sources={'okx': 'rest', 'gate': 'rest'},
        )
        self.assertIsNone(ev4)
        self.assertEqual(sub4, 'ws_sync_no_ws_peer')
        ev5, sub5, _ = evaluate_ws_synchronized_outlier(
            ('binance', 'bybit'),
            [_book('100.20', ts=NOW - 0.10), _book('100.55', ts=NOW - 0.10)],
            mids, {'okx': dec('100.20'), 'gate': dec('100.20')}, dec('30'), limits,
            now=NOW, ref_at=NOW - 0.10, min_live_peers=2,
            leg_ts=(NOW - 0.10, NOW - 0.10), peer_ts={'okx': NOW - 0.10, 'gate': NOW - 0.10},
            peer_sources={'okx': 'ws', 'gate': 'bogus'},
        )
        self.assertIsNone(ev5)
        self.assertEqual(sub5, 'ws_sync_invalid')

    def test_read_quiet_peer_book_requires_live_shard_and_stays_shadow_only(self):
        mono = [1000.0]
        okx_i = _inst('okx', 'H')
        gate_i = _inst('gate', 'H')
        wb = WsBooks([okx_i, gate_i])
        for inst in (okx_i, gate_i):
            shard, slot = wb._index[inst.market.key]
            view = BookView(
                bids=((dec('100.19'), dec('10')),), asks=((dec('100.21'), dec('10')),),
                received_at=NOW - 2.5, exchange_at=NOW - 2.5,
                shard_epoch=shard.epoch, slot_epoch=slot.epoch,
                exchange_ms=int((NOW - 2.5) * 1000),
            )
            shard.active = SimpleNamespace(
                last_rx=mono[0] - 0.2,
                states={inst.market.raw_symbol: SimpleNamespace(ack=True, epoch=slot.epoch, revision=1, view=view)},
            )
        with patch('tools.crossex_exec.ws_books.time.monotonic', side_effect=lambda: mono[0]):
            # 分片活跃（0.2s 前收包）-> quiet peer book 可读（仅 shadow 用）。
            self.assertIsNotNone(wb.read_quiet_peer_book(okx_i, NOW, max_book_age=5.0, max_feed_silence=1.0))
            # 分片沉默 1.5s > 1.0s（疑似假死）-> 必须拒绝！
            wb._index[okx_i.market.key][0].active.last_rx = mono[0] - 1.5
            self.assertIsNone(wb.read_quiet_peer_book(okx_i, NOW, max_book_age=5.0, max_feed_silence=1.0))
            # 恢复分片活跃，验证 _check_outlier 中 5s quiet peer 仅记 shadow 绝不 live 放行！
            wb._index[okx_i.market.key][0].active.last_rx = mono[0] - 0.2

            os.environ['CROSSEX_OPTW3_WS_PEER_REFRESH'] = 'live'
            eng = _bare_engine()
            self.addCleanup(lambda: eng._ws_peer_prefetch_pool.shutdown(wait=True))
            buy_i, sell_i = _inst('binance', 'H'), _inst('bybit', 'H')
            eng.market.mapping = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i)}
            eng.ws_markets = dict(eng.market.mapping)
            eng.ws_books = wb
            limits = OpeningLimits()
            refs = dict(at=NOW - 25, mids={'binance': '100', 'bybit': '100', 'okx': '100', 'gate': '100'})
            with self.assertRaises(AdmissionError):
                eng._check_outlier(
                    limits, (buy_i, sell_i),
                    [_book('100.20', ts=NOW - 0.05), _book('100.55', ts=NOW - 0.06)],
                    refs, dec('32'), NOW,
                )
            self.assertEqual(eng._ws_optw3_diag['ws_sync:sync_ctx_none'], 1)
            self.assertEqual(eng._ws_optw3_diag['shadow_rescued:ws_sync_quiet_peer_5s'], 1)
            self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_sync_snapshot'], 0)

    def test_nonblocking_rest_peer_prefetch_rescues_unsubscribed_old_outlier_and_blocks_real_rally(self):
        self.assertEqual(_ws_sync_peer_prefetch_mode(), 'off')
        os.environ['CROSSEX_OPTW3_WS_PEER_REFRESH'] = 'live'
        os.environ['CROSSEX_OPTW3_WS_SYNC_PEER_PREFETCH'] = 'live'
        self.assertEqual(_ws_sync_peer_prefetch_mode(), 'live')

        eng = _bare_engine()
        self.addCleanup(lambda: eng._ws_peer_prefetch_pool.shutdown(wait=True))
        buy_i, sell_i = _inst('binance', 'ARC'), _inst('bybit', 'ARC')
        okx_i, gate_i = _inst('okx', 'ARC'), _inst('gate', 'ARC')
        # bitget 未订阅 WS，且 1000x 倍率测试（multiplier=1000, k_peer=1000）验证倍率只应用一次！
        bitget_i = _inst('bitget', 'ARC', multiplier='1000', raw_symbol='1000ARCUSDT')
        eng.market.mapping = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i, bitget_i)}
        eng.ws_markets = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i)}
        eng.universe = SimpleNamespace(
            eligibility=lambda inst: ('crypto', 'confirmed'),
            mappings=lambda: [dict(
                status='confirmed', base='ARC',
                legs=[dict(market_key=bitget_i.market.key, quantity_multiplier='1000')],
            )],
        )
        ws_map = {
            okx_i.market.key: _book('100.20', ts=NOW - 0.10),
            gate_i.market.key: _book('100.21', ts=NOW - 0.12),
        }
        eng.ws_books = SimpleNamespace(
            read_books=lambda insts, now, **kw: ([ws_map[insts[0].market.key]], None) if insts[0].market.key in ws_map else (None, 'unknown_market')
        )

        # REST 返回原始合约价 100200 (k_peer=1000 -> 归算至 100.20 与 okx/gate 对齐！)
        rest_gate = threading.Event()
        rest_started = threading.Event()
        rest_price = ['100200']

        def fake_peer_books(insts, deadline=None, errors=None):
            rest_started.set()
            rest_gate.wait(2)
            return [_book(rest_price[0], ts=NOW - 0.08, recv=NOW - 0.02, spread='2')]

        eng.market.peer_reference_books = MagicMock(side_effect=fake_peer_books)
        limits = OpeningLimits()
        # 30s 旧 baseline_quotes 中未订阅的 bitget 偏离 -25bps（旧异常旁观所）
        refs = dict(at=NOW - 30, mids={
            'binance': '100.00', 'bybit': '100.00', 'okx': '100.00', 'gate': '100.00', 'bitget': '99.75',
        })
        books = [_book('100.20', ts=NOW - 0.05), _book('100.55', ts=NOW - 0.06)]

        # 第一次调用：主循环 0ms 不阻塞，按旧门禁拒绝 ws_sync_unrefreshed_outlier_peer 并后台触发 REST 预取！
        t0 = time.perf_counter()
        with self.assertRaises(AdmissionError):
            eng._check_outlier(limits, (buy_i, sell_i), books, refs, dec('32'), NOW)
        self.assertLess(time.perf_counter() - t0, 0.15)
        self.assertTrue(rest_started.wait(1))
        self.assertEqual(eng._ws_optw3_diag['ws_sync:ws_sync_unrefreshed_outlier_peer'], 1)

        # 放行 REST 完成；下一次调用命中缓存 -> 成功放行且记录 peer_sources！
        rest_gate.set()
        for fut in list(eng._ws_peer_prefetch_futures):
            fut.result(timeout=2)
        ev = eng._check_outlier(limits, (buy_i, sell_i), books, refs, dec('32'), NOW)
        self.assertEqual(ev['outlier_exchange'], 'bybit')
        self.assertEqual(ev['optw3_subreason'], 'ws_sync_snapshot')
        self.assertEqual(ev['optw3_sync_peer_sources'], {'bitget': 'rest', 'gate': 'ws', 'okx': 'ws'})
        self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_sync_snapshot'], 1)
        self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_sync_snapshot_with_rest'], 1)
        self.assertEqual(eng._ws_peer_prefetch_diag['rest_ok'], 1)
        self.assertEqual(eng._ws_peer_prefetch_diag['cache_hit'], 1)

        # 真多所同向拉升：若 bitget REST 实盘也涨到 +35bps (100550 / 1000 = 100.55)，必须严格拦截！
        with eng._ws_peer_prefetch_lock:
            eng._ws_peer_rest_cache[('ARC', 'bitget')]['mid'] = dec('100.55')
        with self.assertRaises(AdmissionError):
            eng._check_outlier(limits, (buy_i, sell_i), books, refs, dec('32'), NOW)
        self.assertEqual(eng._ws_optw3_diag['ws_sync:ws_sync_peer_range_gt_10'], 1)

    def test_rest_prefetch_safety_invariants_no_ws_peer_clock_jump_stale_gen_and_sync_cache_freeze(self):
        os.environ['CROSSEX_OPTW3_WS_PEER_REFRESH'] = 'live'
        os.environ['CROSSEX_OPTW3_WS_SYNC_PEER_PREFETCH'] = 'live'
        eng = _bare_engine()
        self.addCleanup(lambda: eng._ws_peer_prefetch_pool.shutdown(wait=True))

        buy_i, sell_i = _inst('binance', 'Z'), _inst('bybit', 'Z')
        okx_i, gate_i = _inst('okx', 'Z'), _inst('gate', 'Z')
        eng.market.mapping = {i.market.key: i for i in (buy_i, sell_i, okx_i, gate_i)}
        eng.ws_markets = {i.market.key: i for i in (buy_i, sell_i)}  # 0 个 WS 旁观所！
        eng.ws_books = SimpleNamespace(read_books=lambda *a, **kw: (None, 'unknown_market'))
        limits = OpeningLimits()
        refs = dict(at=NOW - 20, mids={'binance': '100', 'bybit': '100', 'okx': '100', 'gate': '100'})
        books = [_book('100.20', ts=NOW - 0.05), _book('100.55', ts=NOW - 0.06)]

        # 1) 纯 REST（0 个实时 WS 旁观）必须被 ws_sync_no_ws_peer 拦截！
        mono_now = time.monotonic()
        with eng._ws_peer_prefetch_lock:
            for ex, inst in (('okx', okx_i), ('gate', gate_i)):
                eng._ws_peer_rest_cache[('Z', ex)] = dict(
                    gen=0, market_key=inst.market.key, raw_symbol=inst.market.raw_symbol,
                    multiplier=inst.multiplier, k_peer=dec(1), mid=dec('100.20'),
                    exchange_at=NOW - 0.05, received_at=NOW - 0.02, recv_mono=mono_now,
                )
        with self.assertRaises(AdmissionError):
            eng._check_outlier(limits, (buy_i, sell_i), books, refs, dec('32'), NOW)
        self.assertEqual(eng._ws_optw3_diag['ws_sync:ws_sync_no_ws_peer'], 1)

        # 1b) 决策 now 早于新发布缓存时仅返回未命中，绝不误删缓存！
        res_early = eng._read_ws_peer_rest_cache('Z', 'okx', okx_i, dec(1), {'okx': dec('100')}, NOW - 0.10, 1.0)
        self.assertIsNone(res_early)
        self.assertIn(('Z', 'okx'), eng._ws_peer_rest_cache)

        # 2) 双钟跳变检测：墙钟偏移 >0.5s 立即作废缓存！
        with eng._ws_peer_prefetch_lock:
            eng._ws_peer_rest_cache[('Z', 'okx')]['received_at'] = NOW - 0.80  # wall_age=0.80 vs mono_age~0.0
        res = eng._read_ws_peer_rest_cache('Z', 'okx', okx_i, dec(1), {'okx': dec('100')}, NOW, 1.0)
        self.assertIsNone(res)
        self.assertEqual(eng._ws_peer_prefetch_diag['rest_clock_jump'], 1)

        # 3) 过代写入拦截：catalog 刷新后旧代次 REST 返回不得写入缓存！
        eng._invalidate_ws_peer_prefetch_cache()

        def _mock_books_with_mono(insts, deadline=None, errors=None, mono_out=None):
            if mono_out is not None:
                mono_out.append(time.monotonic())
            return [_book('100.20', ts=NOW - 0.05, recv=NOW - 0.01)]

        eng.market.peer_reference_books = MagicMock(side_effect=_mock_books_with_mono)
        eng._run_ws_peer_prefetch('Z', 'okx', okx_i, dec(1), req_gen=0, token=99, max_age=1.0)
        self.assertNotIn(('Z', 'okx'), eng._ws_peer_rest_cache)
        self.assertEqual(eng._ws_peer_prefetch_diag['rest_gen_stale'], 1)

        # 3b) Codex P1 #2：支持 mono_out 却未填充接收单调钟 -> 必须 fail-closed 记 rest_bad_ts！
        eng.market.peer_reference_books = MagicMock(return_value=[_book('100.20', ts=NOW - 0.05, recv=NOW - 0.01)])
        eng._run_ws_peer_prefetch('Z', 'okx', okx_i, dec(1), req_gen=eng._ws_peer_prefetch_gen, token=100, max_age=1.0)
        self.assertNotIn(('Z', 'okx'), eng._ws_peer_rest_cache)
        self.assertEqual(eng._ws_peer_prefetch_diag['rest_bad_ts'], 1)

        # 4) A1 严格隔离：A1 _optw3_ws_peer_mids 绝不消费 REST 缓存，且同所 USDT+USDC 双合约歧义必拦截！
        cur_gen = eng._ws_peer_prefetch_gen
        with eng._ws_peer_prefetch_lock:
            eng._ws_peer_rest_cache[('Z', 'okx')] = dict(
                gen=cur_gen, market_key=okx_i.market.key, raw_symbol=okx_i.market.raw_symbol,
                multiplier=okx_i.multiplier, k_peer=dec(1), mid=dec('100.00'),
                exchange_at=NOW - 0.05, received_at=NOW - 0.01, recv_mono=time.monotonic(),
            )
        a1_peers = eng._optw3_ws_peer_mids(
            'Z', ('binance', 'bybit'),
            {'binance': dec('100'), 'bybit': dec('100'), 'okx': dec('100.30'), 'gate': dec('100')},
            limits, NOW, {}, books=books,
        )
        self.assertEqual(a1_peers, {})

        # 4b) Codex P1 #1：目录换约后旧 WS 订阅与当前目录身份不匹配 -> WS 候选必须被丢弃！
        stale_ws_okx = _inst('okx', 'Z', multiplier='10', raw_symbol='Z-USDT-OLD')
        eng.ws_markets = {i.market.key: i for i in (buy_i, sell_i, stale_ws_okx)}
        eng.ws_books = SimpleNamespace(read_books=lambda insts, now, **kw: ([_book('100.20', ts=NOW - 0.05)], None))
        peers_mismatch, _, _, _, _, _ = eng._optw3_collect_ws_peers(
            'Z', ('binance', 'bybit'), ['okx'], limits, NOW, {}, books=books, allow_rest_cache=False,
        )
        self.assertEqual(peers_mismatch, {})

        # 4c) Codex P2 #8：同所同 base 同时存在 USDT 与 USDC 合约 -> 歧义必须拒绝！
        okx_usdc = _inst('okx', 'Z', quote='USDC')
        eng.market.mapping[okx_usdc.market.key] = okx_usdc
        eng.ws_markets = {i.market.key: i for i in (buy_i, sell_i, okx_i)}
        peers_ambig, _, _, _, _, _ = eng._optw3_collect_ws_peers(
            'Z', ('binance', 'bybit'), ['okx'], limits, NOW, {}, books=books, allow_rest_cache=False,
        )
        self.assertEqual(peers_ambig, {})
        del eng.market.mapping[okx_usdc.market.key]

        # 5) _sync_cache 在 excess/raw_excess 双次调用间冻结快照，并发 REST 落盘不影响第二次！
        eng.ws_markets = {i.market.key: i for i in (buy_i, sell_i, okx_i)}
        eng.ws_books = SimpleNamespace(
            read_books=lambda insts, now, **kw: ([_book('100.20', ts=NOW - 0.05)], None) if insts[0].market.key == okx_i.market.key else (None, 'unknown_market')
        )
        with eng._ws_peer_prefetch_lock:
            eng._ws_peer_rest_cache.clear()
        sync_cache = {}
        with self.assertRaises(AdmissionError):
            eng._check_outlier(limits, (buy_i, sell_i), books, refs, dec('30'), NOW, _sync_cache=sync_cache)
        # 模拟两次调用之间 REST 刚好落盘 gate 缓存 -> 第二次 raw_excess 必须复用冻结的 sync_cache（依然拒绝）！
        with eng._ws_peer_prefetch_lock:
            eng._ws_peer_rest_cache[('Z', 'gate')] = dict(
                gen=cur_gen, market_key=gate_i.market.key, raw_symbol=gate_i.market.raw_symbol,
                multiplier=gate_i.multiplier, k_peer=dec(1), mid=dec('100.20'),
                exchange_at=NOW - 0.05, received_at=NOW - 0.01, recv_mono=time.monotonic(),
            )
        with self.assertRaises(AdmissionError):
            eng._check_outlier(limits, (buy_i, sell_i), books, refs, dec('34'), NOW, record_diag=False, _sync_cache=sync_cache)


if __name__ == '__main__':
    unittest.main()

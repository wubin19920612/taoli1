"""Wave 6.1–6.3 回归与对抗单测：
- Wave 6.1: Bitget 设置缓存复用、杠杆写入屏障、请求起始时间计龄、恢复重入队。
- Wave 6.2: 基线精确证明保活（停止 hint 冲刷、内层 LRU、零写入预检不触发证明清空、空键保护与全量差分一致性）。
- Wave 6.3: 写前干净事务 O(1) 账本缓存、release VerifiedBaselineHint、确认映射版本缓存、分段计时、stale_prefetch sync_token 与错误拆分。
"""
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import Counter, OrderedDict, deque
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.crossex_exec import accounts as accounts_mod
from tools.crossex_exec import baseline as baseline_mod
from tools.crossex_exec import engine as engine_mod
from tools.crossex_exec import storage as storage_mod
from tools.crossex_exec.accounts import Accounts, BitgetLeverageSkipped, _LeverageAttempt
from tools.crossex_exec.adapters import Bitget
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.baseline import Baseline, WINDOW_SECONDS, pair_key
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.program_risk import journal_fingerprint
from tools.crossex_exec.storage import Store, _ProofMap, _remember_window_proof, _window_proven
from tools.crossex_exec.trigger_bus import Candidate
from tools.fill_sim.core import Book, Market, Spec, dec

from baseline_fixtures import seed_baseline


NOW = 1_794_355_200.0


def _make_inst(exchange, base='ETH', quote='USDT', symbol=None):
    raw = symbol or f'{base}{quote}'
    mkt = Market(exchange=exchange, market_type='future', raw_symbol=raw, price_multiplier='1')
    spec = Spec(
        base=base, quote=quote, contract_size='1', qty_step='0.001',
        min_qty='0.001', min_notional='5', price_multiplier='1', max_qty='10000',
    )
    sym = raw if exchange == 'bitget' else f'{exchange.upper()}_FUTURE_{base}_{quote}'
    return Instrument(market=mkt, spec=spec, symbol=sym, tick='0.01', category='crypto')


def _bitget_settings_payload(symbol='ETHUSDT', lev='2', hold_mode='one_way_mode', margin_mode='crossed'):
    return {
        'accountMode': 'unified',
        'holdMode': hold_mode,
        'assetMode': 'multi_assets',
        'symbolConfigList': [
            {
                'category': 'USDT-FUTURES',
                'symbol': symbol,
                'marginMode': margin_mode,
                'longLeverage': lev,
                'shortLeverage': lev,
                'leverage': lev,
            }
        ],
    }


def _bitget_account_payload():
    return {
        'usdtEquity': '500',
        'effEquity': '500',
        'mmr': '10',
        'assets': [{'coin': 'USDT', 'debt': '0'}],
    }


def _cross_account_payload():
    return {
        'position_mode': 'ONE_WAY',
        'account_mode': 'CROSS_EXCHANGE',
        'exchange_type': 'CROSSEX',
        'margin_balance': '500',
        'maintenance_margin': '10',
        'maintenance_margin_rate': '50',
        'assets': [{'coin': 'USDT', 'exchange_type': 'CROSSEX', 'liability': '0'}],
    }


class _FakeBitgetHTTP:
    def __init__(self, settings_fn, account_fn=None, positions_fn=None, set_lev_fn=None,
                 open_orders_fn=None, open_strategy_fn=None):
        self._settings_fn = settings_fn
        self._account_fn = account_fn or (lambda: _bitget_account_payload())
        self._positions_fn = positions_fn or (lambda: {'list': []})
        self._set_lev_fn = set_lev_fn or (lambda body: 'success')
        self._open_orders_fn = open_orders_fn or (lambda: {'list': [], 'cursor': ''})
        self._open_strategy_fn = open_strategy_fn or (lambda: [])
        self.settings_calls = 0

    def request(self, method, path, params=None, *, body=None, group=None, before_send=None, deadline=None, **kw):
        if path == '/api/v3/account/settings':
            self.settings_calls += 1
            return self._settings_fn()
        if path == '/api/v3/account/assets':
            return self._account_fn()
        if path == '/api/v3/position/current-position':
            return self._positions_fn()
        if path == '/api/v3/account/set-leverage':
            if before_send is not None:
                before_send()
                before_send.on_send()
            return self._set_lev_fn(body or params or {})
        if path == '/api/v3/trade/unfilled-orders':
            return self._open_orders_fn()
        if path == '/api/v3/trade/unfilled-strategy-orders':
            return self._open_strategy_fn()
        raise AssertionError(f'unexpected bitget request: {method} {path}')


class _FakeCross:
    mode = 'ONE_WAY'

    def account(self):
        return _cross_account_payload()

    def positions(self):
        return []


class TestWave61BitgetSettingsCache(unittest.TestCase):
    def _make_accounts(self, settings_fn, *, now_ref=None, set_lev_fn=None):
        now_box = now_ref if now_ref is not None else [NOW]
        http = _FakeBitgetHTTP(settings_fn, set_lev_fn=set_lev_fn)
        bg = Bitget(http, mode='one_way_mode')
        acct = Accounts(_FakeCross(), bg, risk_confirmed=True, clock=lambda: now_box[0])
        inst = _make_inst('bitget', 'ETH', 'USDT', 'ETHUSDT')
        acct.fee_snapshots[inst.market.key] = SimpleNamespace(rate='0.0006', captured_at=now_box[0])
        return acct, bg, http, inst, now_box

    def test_snapshot_populates_cache_for_native_bitget_and_blocks_monkeypatch(self):
        acct, bg, http, inst, now_box = self._make_accounts(lambda: _bitget_settings_payload('ETHUSDT', '2'))
        try:
            acct.snapshot()
            self.assertEqual(http.settings_calls, 1)
            self.assertIsNotNone(acct._bitget_settings_cache)
            self.assertEqual(acct._bitget_settings_cache[0], NOW)
            self.assertEqual(acct._bitget_settings_version, 1)
            diag = acct.bitget_settings_diag()
            self.assertEqual(diag['snapshot_publish'], 1)

            # 热路径 cache_only=True 命中缓存，零额外 HTTP
            acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
            self.assertEqual(http.settings_calls, 1)
            self.assertEqual(acct.bitget_settings_diag()['cache_hit'], 1)

            # 实例级 monkeypatch settings 必须被跳过，不得写入缓存
            acct._bitget_settings_cache = None
            bg.settings = lambda: _bitget_settings_payload('ETHUSDT', '2')
            acct.snapshot()
            self.assertIsNone(acct._bitget_settings_cache)
            self.assertEqual(acct.bitget_settings_diag()['snapshot_skip_hook'], 1)
            with self.assertRaises(BitgetLeverageSkipped) as ctx:
                acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
            self.assertEqual(ctx.exception.cause, 'settings_cache_miss')
        finally:
            acct.close()

    def test_snapshot_error_or_mode_mismatch_invalidates_stale_cache(self):
        state = {'bad': False}
        def settings_fn():
            if state['bad']:
                return _bitget_settings_payload('ETHUSDT', '2', hold_mode='hedge_mode')
            return _bitget_settings_payload('ETHUSDT', '2')
        acct, _, _, inst, _ = self._make_accounts(settings_fn)
        try:
            acct.snapshot()
            self.assertIsNotNone(acct._bitget_settings_cache)
            state['bad'] = True
            with self.assertRaisesRegex(ValueError, 'bitget_account_mode_mismatch'):
                acct.snapshot()
            self.assertIsNone(acct._bitget_settings_cache)
            self.assertEqual(acct.bitget_settings_diag()['snapshot_invalidate'], 1)
            with self.assertRaises(BitgetLeverageSkipped) as ctx:
                acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
            self.assertEqual(ctx.exception.cause, 'settings_cache_miss')
        finally:
            acct.close()

    def test_delayed_response_exceeding_60s_rejected_using_start_time(self):
        now_box = [100.0]
        delay_mode = {'step': 61.0}
        def settings_fn():
            now_box[0] += delay_mode['step']
            return _bitget_settings_payload('ETHUSDT', '2')
        acct, _, _, inst, _ = self._make_accounts(settings_fn, now_ref=now_box)
        try:
            # 请求始于 t=100、返回于 t=161：必须拒收，绝不按返回时刻 161 续命
            acct.snapshot()
            self.assertIsNone(acct._bitget_settings_cache)
            self.assertEqual(acct.bitget_settings_diag()['snapshot_skip_stale'], 1)
            self.assertEqual(acct.bitget_settings_diag()['stale_response_rejected'], 1)

            # 请求始于 t=200、返回于 t=220：入库时间戳为起始时刻 200，于 t=260 立即过期
            now_box[0] = 200.0
            delay_mode['step'] = 20.0
            acct.snapshot()
            self.assertIsNotNone(acct._bitget_settings_cache)
            self.assertEqual(acct._bitget_settings_cache[0], 200.0)
            now_box[0] = 259.0
            acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
            now_box[0] = 260.0
            with self.assertRaises(BitgetLeverageSkipped) as ctx:
                acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
            self.assertEqual(ctx.exception.cause, 'settings_cache_miss')
            self.assertEqual(acct.bitget_settings_diag()['cache_miss_stale'], 1)
        finally:
            acct.close()

    def test_leverage_write_barrier_blocks_prewarm_snapshot_and_cache_only(self):
        """复现 Codex 写后确认竞态：杠杆写入期间后台 prewarm/snapshot 禁止抢占发布或失效。"""
        store = Store(':memory:')
        self.addCleanup(store.close)
        lev_state = {'val': '20'}
        in_readback = threading.Event()
        release_readback = threading.Event()
        readback_started = {'n': 0}

        def settings_fn():
            if lev_state['val'] != '20' and readback_started['n'] == 0:
                readback_started['n'] += 1
                in_readback.set()
                release_readback.wait(timeout=3.0)
            return _bitget_settings_payload('ETHUSDT', lev_state['val'])

        def set_lev_fn(params):
            lev_state['val'] = str(params['leverage'])
            return 'success'

        acct, _, _, inst, _ = self._make_accounts(settings_fn, set_lev_fn=set_lev_fn)
        self.addCleanup(acct.close)

        err_box = []
        def run_ensure():
            try:
                acct.ensure_opening_leverage([('bitget', 'ETHUSDT')], store, lambda: True, instruments=(inst,))
            except Exception as exc:
                err_box.append(exc)

        t = threading.Thread(target=run_ensure)
        t.start()
        self.assertTrue(in_readback.wait(timeout=3.0))

        # 写入屏障生效期间：
        # 1) cache_only 必须拒绝
        with self.assertRaises(BitgetLeverageSkipped) as ctx:
            acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
        self.assertEqual(ctx.exception.cause, 'settings_cache_miss')
        # 2) prewarm 和 snapshot 不得抢占序号/覆盖写后确认
        acct.prewarm_bitget_settings('ETHUSDT')
        acct.snapshot()

        release_readback.set()
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(err_box, [])
        diag = acct.bitget_settings_diag()
        self.assertEqual(diag['writes_inflight'], 0)
        self.assertGreaterEqual(diag['confirm_publish'], 1)
        self.assertGreaterEqual(diag['prewarm_skip_write'], 1)
        self.assertGreaterEqual(diag['snapshot_skip_write'], 1)
        self.assertGreaterEqual(diag['cache_miss_write_inflight'], 1)
        # 确认完成后热路径 cache_only 立即可命中，且 bitget_symbol_configs 保持 3x
        acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
        self.assertEqual(acct.bitget_symbol_configs['ETHUSDT'], {'marginMode': 'crossed', 'leverage': '3'})

        # P2-01: 写后确认成功、审计尚未结束时并发执行 prewarm，不得把 bitget_symbol_configs 清成 {}
        lev_state['val'] = '20'
        readback_started['n'] = 1
        orig_finish = _LeverageAttempt.finish
        def finish_with_prewarm(attempt_self, err):
            if err is None:
                acct.prewarm_bitget_settings('ETHUSDT')
            return orig_finish(attempt_self, err)
        with patch.object(_LeverageAttempt, 'finish', finish_with_prewarm):
            acct.ensure_opening_leverage([('bitget', 'ETHUSDT')], store, lambda: True, instruments=(inst,))
        self.assertEqual(acct.bitget_symbol_configs['ETHUSDT'], {'marginMode': 'crossed', 'leverage': '3'})

        # P2-01: 审计（finish）失败时必须在释放写屏障前同时失效缓存和 bitget_symbol_configs（fail-closed）
        lev_state['val'] = '20'
        with patch.object(_LeverageAttempt, 'finish', side_effect=RuntimeError('audit_boom')):
            with self.assertRaisesRegex(ValueError, 'leverage_set_failed'):
                acct.ensure_opening_leverage([('bitget', 'ETHUSDT')], store, lambda: True, instruments=(inst,))
        self.assertEqual(acct._bitget_leverage_writes_inflight, 0)
        self.assertIsNone(acct._bitget_settings_cache)
        self.assertNotIn('ETHUSDT', acct.bitget_symbol_configs)
        with self.assertRaises(BitgetLeverageSkipped) as ctx2:
            acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
        self.assertEqual(ctx2.exception.cause, 'settings_cache_miss')

    def test_p1_01_stale_response_and_owner_swap_rejected_by_check_instruments(self):
        """P1-01 回归：61s 过期响应与请求期间切换 Bitget 实例均必须拒绝杠杆放行与配置落盘。"""
        now_box = [100.0]
        def slow_settings():
            now_box[0] += 61.0
            return _bitget_settings_payload('ETHUSDT', '2')
        acct, bg1, _, inst, _ = self._make_accounts(slow_settings, now_ref=now_box)
        self.addCleanup(acct.close)

        with self.assertRaises(BitgetLeverageSkipped) as ctx:
            acct.check_instruments([inst])
        self.assertEqual(ctx.exception.cause, 'settings_read_failed')
        self.assertNotIn('ETHUSDT', acct.bitget_symbol_configs)
        self.assertEqual(acct.bitget_settings_diag()['stale_response_rejected'], 1)

        # 请求期间替换 Bitget 实例（新实例为 20x，旧实例返回 3x）：必须拒绝放行
        now_box[0] = 300.0
        bg2_http = _FakeBitgetHTTP(lambda: _bitget_settings_payload('ETHUSDT', '20'))
        bg2 = Bitget(bg2_http, mode='one_way_mode')
        def swap_settings():
            acct.bitget = bg2
            return _bitget_settings_payload('ETHUSDT', '3')
        bg1.http._settings_fn = swap_settings
        acct.bitget = bg1
        with self.assertRaises(BitgetLeverageSkipped) as ctx2:
            acct.check_instruments([inst])
        self.assertEqual(ctx2.exception.cause, 'settings_read_failed')
        self.assertNotIn('ETHUSDT', acct.bitget_symbol_configs)

        # P1-01 补充：缓存命中在解析期间跨过 60.01s 边界必须拒放，且 allow_snapshot_cache=False 拒收 snapshot 源
        now_box[0] = 500.0
        bg1.http._settings_fn = lambda: _bitget_settings_payload('ETHUSDT', '2')
        acct.bitget = bg1
        acct.snapshot()
        with self.assertRaises(BitgetLeverageSkipped) as ctx3:
            acct.check_instruments([inst], use_cached_settings=True, cache_only=True, allow_snapshot_cache=False)
        self.assertEqual(ctx3.exception.cause, 'settings_cache_miss')
        # 解析期间时钟跨过 60.01s
        now_box[0] = 559.99
        orig_cfg_lev = accounts_mod._bitget_config_leverage
        def crossing_parse(*args, **kwargs):
            now_box[0] = 560.01
            return orig_cfg_lev(*args, **kwargs)
        with patch.object(accounts_mod, '_bitget_config_leverage', crossing_parse):
            with self.assertRaises(BitgetLeverageSkipped) as ctx4:
                acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
        self.assertEqual(ctx4.exception.cause, 'settings_cache_miss')
        self.assertNotIn('ETHUSDT', acct.bitget_symbol_configs)

        # P2-01 补充：ensure_opening_leverage 入口冷却/can_open 提前失败也必须清除旧 bitget_symbol_configs
        now_box[0] = 600.0
        acct.snapshot()
        acct.check_instruments([inst], use_cached_settings=True, cache_only=True)
        self.assertEqual(acct.bitget_symbol_configs['ETHUSDT']['leverage'], '2')
        store_cd = Store(':memory:')
        self.addCleanup(store_cd.close)
        with self.assertRaisesRegex(ValueError, 'leverage_set_skipped'):
            acct.ensure_opening_leverage([('bitget', 'ETHUSDT')], store_cd, lambda: False, instruments=(inst,))
        self.assertNotIn('ETHUSDT', acct.bitget_symbol_configs)

    def test_bitget_settings_recovery_requeue_in_engine(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        inst_a = _make_inst('binance', 'ETH', 'USDT', 'ETHUSDT')
        inst_b = _make_inst('bitget', 'ETH', 'USDT', 'ETHUSDT')
        now_box = [NOW]
        acct, _, _, _, _ = self._make_accounts(lambda: _bitget_settings_payload('ETHUSDT', '2'), now_ref=now_box)
        self.addCleanup(acct.close)
        market = SimpleNamespace(
            mapping={inst_a.market.key: inst_a, inst_b.market.key: inst_b},
            close=lambda: None,
        )
        eng = Engine(store, market, acct, clock=lambda: now_box[0],
                     config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(eng.close)

        key = (inst_a.market.key, inst_b.market.key)
        cand = Candidate(*key, NOW, NOW, NOW, (), SimpleNamespace(epochs=(1, 1), revisions=(1, 1)))
        hub_notified = []
        bus = SimpleNamespace(
            _lock=threading.Lock(),
            _crossings={key: SimpleNamespace(epochs=(1, 1), first_seen_at=NOW)},
            _instruments={inst_a.market.key: inst_a, inst_b.market.key: inst_b},
            _pending={},
            capacity=64,
            hub=SimpleNamespace(notify=hub_notified.append),
        )
        eng.ws_books = SimpleNamespace(bus=bus)
        eng._ws_recent[key] = ((1, 1), (1, 1))

        # 记录 settings_cache_miss 候选
        eng._remember_bitget_settings_retry(cand, (inst_a, inst_b), seen_ver=0)
        self.assertIn(key, eng._ws_bitget_settings_retry)
        self.assertEqual(bus._pending, {})

        # 后台 snapshot 成功后自动触发一次受限重入队，并清空去重旧版本
        acct.snapshot()
        self.assertIn(key, bus._pending)
        self.assertIsNone(eng._ws_recent[key])
        self.assertEqual(hub_notified, ['candidate'])
        self.assertEqual(len(eng._ws_bitget_settings_retry), 0)

        # 过期候选（>1s）不得重入队
        bus._pending.clear()
        hub_notified.clear()
        stale_cand = Candidate(*key, NOW - 2.0, NOW - 2.0, NOW - 2.0, (), SimpleNamespace(epochs=(1, 1), revisions=(1, 1)))
        eng._ws_bitget_settings_retry[key] = (stale_cand, (inst_a, inst_b))
        eng._on_bitget_settings_ready()
        self.assertEqual(bus._pending, {})
        self.assertEqual(hub_notified, [])

        # P2-02: 总线满时多个等待候选全部标为 ready，依次释放槽位后两个候选均可恢复
        inst_c = _make_inst('binance', 'SOL', 'USDT', 'SOLUSDT')
        inst_d = _make_inst('bitget', 'SOL', 'USDT', 'SOLUSDT')
        key2 = (inst_c.market.key, inst_d.market.key)
        cand2 = Candidate(*key2, NOW, NOW, NOW, (), SimpleNamespace(epochs=(2, 2), revisions=(1, 1)))
        bus._crossings[key2] = SimpleNamespace(epochs=(2, 2), first_seen_at=NOW)
        bus._instruments[inst_c.market.key] = inst_c
        bus._instruments[inst_d.market.key] = inst_d
        bus.capacity = 1
        bus._pending[('other', 'pair')] = object()
        eng._ws_bitget_settings_retry[key] = (cand, (inst_a, inst_b))
        eng._ws_bitget_settings_retry[key2] = (cand2, (inst_c, inst_d))
        eng._on_bitget_settings_ready()
        self.assertIn(key, eng._ws_bitget_settings_retry)
        self.assertIn(key2, eng._ws_bitget_settings_retry)
        self.assertIn(key, eng._ws_retry_ready)
        self.assertIn(key2, eng._ws_retry_ready)
        # 释放两个槽位（每次 1 个）-> 两个候选均应恢复，不依赖 set 哈希迭代顺序
        restored = []
        for _ in range(2):
            bus._pending.clear()
            eng._drain_ws_preflight_retries()
            self.assertEqual(len(bus._pending), 1)
            restored.extend(bus._pending.keys())
        self.assertEqual(set(restored), {key, key2})
        self.assertEqual(len(eng._ws_bitget_settings_retry), 0)
        self.assertEqual(len(eng._ws_retry_ready), 0)


class TestWave62BaselineProofs(unittest.TestCase):
    def test_hint_reuse_100x_never_evicts_active_window_proof_and_zero_fs_unproven(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        store = Store(os.path.join(td.name, 'wave6_hint.db'))
        self.addCleanup(store.close)
        key = pair_key('BTC', 'binance', 'bybit')
        seed_baseline(store, NOW, base='BTC', venues=('binance', 'bybit'), count=400, spacing=30)
        now_box = [NOW]
        bl = Baseline(store, clock=lambda: now_box[0])
        bl._cache.pin_hot_keys({key})
        with store.baseline_reader() as reader:
            bl._record_key_states([key], NOW, lambda: True, reader, pipeline=True)
        entry = bl._cache.get(key)
        self.assertIsNotNone(entry)
        self.assertTrue(entry.no_future)
        self.assertTrue(_window_proven(store._no_future_after, key, entry))

        # 连续 100 次通过 hint 复用读取，验证活跃 Window 的精确证明永不被冲刷
        from tools.crossex_exec.baseline import VerifiedBaselineHint
        from tools.crossex_exec.baseline_cache import arithmetic_context
        hint = VerifiedBaselineHint(
            baseline=bl, store=store, key=key, is_v2=False, reverse=False,
            context=arithmetic_context(), revision=entry.revision, since=entry.since,
            until=entry.until, no_future=entry.no_future, stats=dict(entry.stats),
            reversed_stats=entry.reversed_stats, stamps_bytes=entry.stamps_bytes,
        )
        for step in range(1, 101):
            now_box[0] = NOW + step * 0.2
            st = bl.require('BTC', 'binance', 'bybit', persist_unchanged=False, _hint=hint)
            self.assertTrue(st['ready'])

        self.assertEqual(bl.diag_metrics()['reuse_hit'], 100)
        self.assertEqual(bl.diag_metrics().get('proof_slot_evict', 0), 0)
        self.assertTrue(_window_proven(store._no_future_after, key, entry))

        # 下一轮批量扫描追加新样本，验证 fs_unproven == 0 且走增量路径
        store.add_baseline_samples([(key, int((NOW + 30) // 30), NOW + 30, '1.5')], NOW + 30)
        diag = {}
        with store.baseline_reader() as reader, reader.snapshot():
            rows = list(reader.iter_baseline_windows(
                [key], NOW + 30 - WINDOW_SECONDS, NOW + 30,
                {key: entry}, lambda: True, diag_counts=diag,
            ))
        self.assertEqual(diag.get('fs_unproven', 0), 0)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0][2])  # incremental=True

    def test_inner_proof_lru_protects_hot_anchor_and_exact_differential_parity(self):
        # 内层 8 槽真 LRU：频繁命中的热锚点在连续 20 次冷时间戳写入后依然存活
        proofs = _ProofMap()
        rev = (5, 0, None)
        hot = SimpleNamespace(revision=rev, since=0.0, until=90.0)
        _remember_window_proof(proofs, 'k', rev, 0.0, 90.0)
        for i in range(1, 21):
            _remember_window_proof(proofs, 'k', rev, 0.0, 90.0 + i)
            if i % 3 == 0:
                self.assertTrue(_window_proven(proofs, 'k', hot))
        self.assertTrue(_window_proven(proofs, 'k', hot))
        self.assertGreater(proofs._diag.get('slot_evict', 0), 0)

        # Codex 补写反例差分一致性：回填 at=75 后优化路径与强制全量扫描完全逐位一致
        store = Store(':memory:')
        self.addCleanup(store.close)
        key = pair_key('ETH', 'binance', 'bybit')
        store.add_baseline_samples([(key, 1, 30.0, '10'), (key, 4, 120.0, '50')], 120.0)
        bl_opt = Baseline(store, clock=lambda: 120.0)
        bl_ref = Baseline(store, clock=lambda: 120.0)
        bl_opt._calculate(key, 90.0)
        bl_opt._calculate(key, 120.0)
        # 补写 at=75, bps=90
        store.add_baseline_samples([(key, 2, 75.0, '90')], 120.0)
        opt_stats, _, _ = bl_opt._calculate(key, 120.0)
        ref_stats, _, _ = bl_ref._calculate(key, 120.0)
        self.assertEqual(opt_stats, ref_stats)
        self.assertEqual(opt_stats['baseline_bps'], '50')
        self.assertEqual(opt_stats['count'], 3)

    def test_slide_cached_for_floors_preempted_does_not_publish_proof(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        key = pair_key('SOL', 'binance', 'bybit')
        seed_baseline(store, NOW, base='SOL', venues=('binance', 'bybit'), count=721, spacing=30)
        bl = Baseline(store, clock=lambda: NOW)
        bl._cache.pin_hot_keys({key})
        with store.baseline_reader() as reader:
            bl._record_key_states([key], NOW, lambda: True, reader, pipeline=True)
        before_proofs = deepcopy(dict(store._no_future_after))
        slid, yielded = bl.slide_cached_for_floors({key: False}, NOW + 10.0, should_yield=lambda: True)
        self.assertEqual((slid, yielded), (0, True))
        self.assertEqual(dict(store._no_future_after), before_proofs)

    def test_zero_empty_cannot_evict_hot_keys_near_cap(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        store = Store(os.path.join(td.name, 'wave6_empty.db'))
        self.addCleanup(store.close)
        with patch.object(storage_mod, '_WINDOW_PROOF_LIMIT', 2060):
            # proof_cap = 2060 - 2048 = 12
            hot_keys = [f'HOT{i}|binance|bybit' for i in range(12)]
            for k in hot_keys:
                _remember_window_proof(store._no_future_after, k, (1, 0, None), 0.0, NOW)
            empty_keys = [f'EMPTY{i}|binance|bybit' for i in range(40)]
            zv = set()
            with store.baseline_reader() as reader, reader.snapshot():
                list(reader.iter_baseline_windows(
                    empty_keys, NOW - WINDOW_SECONDS, NOW, {}, lambda: True, zero_verified=zv,
                ))
            for k in hot_keys:
                self.assertIn(k, store._no_future_after)
            self.assertEqual(store._no_future_after._diag.get('key_evict', 0), 0)
            self.assertEqual(store._no_future_after._diag.get('zero_empty_skipped', 0), 40)

    def test_zero_write_precheck_rejections_preserve_proofs_while_dirty_rollback_clears(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        key = pair_key('BTC', 'binance', 'bybit')
        _remember_window_proof(store._no_future_after, key, (1, 0, None), 0.0, NOW)

        # 1) _claim_ws 重复触发：零写入退出事务，证明保留
        market = SimpleNamespace(mapping={}, close=lambda: None)
        acct = SimpleNamespace(cross=Mock(), bitget=Mock(), close=lambda: None)
        eng = Engine(store, market, acct, clock=lambda: NOW, config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(eng.close)
        eng._claim_ws('trig-1', {'source': 'ws'})
        with self.assertRaises(AdmissionError):
            eng._claim_ws('trig-1', {'source': 'ws'})
        self.assertIn(key, store._no_future_after)

        # 2) _LeverageAttempt 冷却期零写入拒绝：证明保留
        store.set_meta('leverage_set_cooldown_until', NOW + 300)
        attempt = _LeverageAttempt(
            'bitget', 'ETHUSDT',
            SimpleNamespace(open_strategy_orders=lambda **kw: [], open_orders=lambda **kw: [], positions=lambda **kw: []),
            store, lambda: True, lambda: NOW, lambda: time.monotonic() + 5, None, 2,
        )
        # 冷却检查在事务内通过 window(now) 抛错；为测试事务内零写入路径，绕过外部 precheck 直接设 cooldown
        store.set_meta('leverage_set_cooldown_until', 0)
        store.set_meta('leverage_set_window', [{'exchange': 'bitget', 'symbol': 'ETHUSDT', 'at': NOW, 'failed_at': NOW}])
        with self.assertRaisesRegex(ValueError, 'leverage_set_skipped'):
            attempt()
        self.assertIn(key, store._no_future_after)

        # 3) 真实脏回滚必须清空证明并计数
        with self.assertRaisesRegex(RuntimeError, 'dirty_fail'):
            with store.transaction():
                store.set_meta('some_key', 'val')
                raise RuntimeError('dirty_fail')
        self.assertFalse(store._no_future_after)
        self.assertEqual(store._no_future_after._diag.get('rollback_other_dirty', 0), 1)


class TestWave63LatencyAndTelemetry(unittest.TestCase):
    def test_clean_prewrite_txn_hits_caches_and_invalidates_on_first_write(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        # 写入 200 条终态订单与 1 个活跃 pair
        with store.transaction():
            for i in range(200):
                cid = f'ce-{i:04d}'
                store.save_order({
                    'cid': cid, 'pair_id': f'p-{i:04d}', 'leg': 0,
                    'state': 'TERMINAL', 'filled': '1', 'side': 'buy',
                    'position_side': 'long', 'reduce_only': False,
                    'sent_ms': int((NOW - 7200) * 1000),
                    'instrument': _make_inst('binance', 'BTC', 'USDT', 'BTCUSDT').dump(),
                })
            store.pair({'id': 'active-1', 'base': 'BTC', 'state': 'OPENING'})

        # 预热只读缓存
        fp0 = journal_fingerprint(store)
        p0 = store.pairs(active=True)
        self.assertEqual(len(p0), 1)
        r0 = store.recent_rejections((NOW - 3600) * 1000, ())
        self.assertEqual(r0, (0, 0))

        # 进入写事务但尚未写入任何行：orders_version / orders_pairs_version / pairs / recent_rejections 全命中 O(1) 缓存
        sql_log = []
        with store.transaction():
            ov = store.orders_version()
            opv = store.orders_pairs_version()
            self.assertIsNotNone(ov)
            self.assertIsNotNone(opv)
            store.db.set_trace_callback(sql_log.append)
            try:
                self.assertEqual(journal_fingerprint(store), fp0)
                self.assertEqual(len(store.pairs(active=True)), 1)
                self.assertEqual(store.recent_rejections((NOW - 3600) * 1000, ()), (0, 0))
            finally:
                store.db.set_trace_callback(None)
            # 确认没有全表扫描 orders 或 pairs 业务行
            order_scans = [s for s in sql_log if 'FROM orders' in s]
            pair_scans = [s for s in sql_log if 'FROM pairs' in s]
            self.assertEqual(order_scans, [], f'unexpected order scans: {order_scans}')
            self.assertEqual(pair_scans, [], f'unexpected pair scans: {pair_scans}')

            # 一旦执行任意写入（包括 set_meta 或原始 SQL），立即退回 fail-closed (None)
            store.set_meta('probe', 1)
            self.assertIsNone(store.orders_version())
            self.assertIsNone(store.orders_pairs_version())

        # 独立连接提交新订单后，BEGIN IMMEDIATE 内立即感知新版本并重新计算
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, 'cross.db')
            s1 = Store(db_path)
            try:
                fp_before = journal_fingerprint(s1)
                ov_before = s1.orders_version()
                other = sqlite3.connect(db_path, isolation_level=None)
                try:
                    other.execute(
                        "INSERT INTO orders VALUES ('ce-ext', '{\"cid\":\"ce-ext\",\"state\":\"TERMINAL\",\"filled\":\"1\"}')"
                    )
                finally:
                    other.close()
                with s1.transaction():
                    self.assertNotEqual(s1.orders_version(), ov_before)
                    self.assertNotEqual(journal_fingerprint(s1), fp_before)
            finally:
                s1.close()

    def test_optw3_confirmed_map_version_cache_invalidates_on_meta_change(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        inst_a = _make_inst('binance', 'PEPE', 'USDT', '1000PEPEUSDT')
        inst_b = _make_inst('bybit', 'PEPE', 'USDT', 'PEPEUSDT')
        store.set_meta('mapping', {
            'at': NOW, 'errors': {},
            'instruments': {inst_a.market.key: inst_a.dump(), inst_b.market.key: inst_b.dump()},
        })
        store.set_meta('symbol_mappings', {
            'm1': {
                'id': 'm1', 'base': 'PEPE', 'status': 'confirmed', 'available': True, 'at': NOW,
                'legs': [
                    {'market_key': inst_a.market.key, 'quantity_multiplier': '1000'},
                    {'market_key': inst_b.market.key, 'quantity_multiplier': '1'},
                ],
            }
        })
        market = SimpleNamespace(mapping={inst_a.market.key: inst_a, inst_b.market.key: inst_b}, close=lambda: None)
        eng = Engine(store, market, SimpleNamespace(cross=Mock(), bitget=Mock(), close=lambda: None), clock=lambda: NOW,
                     config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(eng.close)

        c1 = eng._optw3_confirmed_map()
        self.assertEqual(c1[inst_a.market.key], ('PEPE', Decimal('1000')))
        # 二次调用命中版本缓存（返回同一只读映射对象）
        c2 = eng._optw3_confirmed_map()
        self.assertIs(c1, c2)

        # 更新 symbol_mappings 后立即失效并反映最新状态
        store.set_meta('symbol_mappings', {
            'm1': {
                'id': 'm1', 'base': 'PEPE', 'status': 'rejected', 'available': True, 'at': NOW,
                'legs': [
                    {'market_key': inst_a.market.key, 'quantity_multiplier': '1000'},
                    {'market_key': inst_b.market.key, 'quantity_multiplier': '1'},
                ],
            }
        })
        c3 = eng._optw3_confirmed_map()
        self.assertEqual(dict(c3), {})

        # P2-03: monkeypatch universe_decisions_snapshot 时必须绕过缓存，不得返回旧映射
        store.set_meta('symbol_mappings', {
            'm1': {
                'id': 'm1', 'base': 'PEPE', 'status': 'confirmed', 'available': True, 'at': NOW,
                'legs': [
                    {'market_key': inst_a.market.key, 'quantity_multiplier': '1000'},
                    {'market_key': inst_b.market.key, 'quantity_multiplier': '1'},
                ],
            }
        })
        self.assertIn(inst_a.market.key, eng._optw3_confirmed_map())
        with patch.object(store, 'universe_decisions_snapshot', return_value={'PEPE': {'category': 'commodity'}}):
            self.assertEqual(dict(eng._optw3_confirmed_map()), {})
        with patch.object(eng.universe, '_mapping_leg_allowed', return_value=False):
            self.assertEqual(dict(eng._optw3_confirmed_map()), {})

    def test_stale_prefetch_sync_token_isolation_and_rest_error_subreasons(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        inst_h = _make_inst('binance', 'ETH', 'USDT', 'ETHUSDT')
        market = SimpleNamespace(mapping={inst_h.market.key: inst_h}, close=lambda: None)
        eng = Engine(store, market, SimpleNamespace(cross=Mock(), bitget=Mock(), close=lambda: None), clock=lambda: NOW,
                     config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(eng.close)

        # 1) sync_token 不匹配时旧预取任务不得把新宽限窗口标为 completed
        tok_old = object()
        tok_new = object()
        gen = 7
        eng._stale_prefetch_active_gen[('p1', 'c1')] = gen
        eng._stale_sync_pending[gen] = {
            'token': tok_new, 'deadline_mono': time.monotonic() + 5,
            'pair_id': 'p1', 'maker_cid': 'c1', 'market_key': inst_h.market.key,
            'ws_session': 's1', 'phase3_version': 1, 'expected_epoch': (1, 1),
            'fault_ver': 0, 'completed': False, 'submit_failed': False,
        }
        eng.fetch_opening_books = Mock(return_value=[None])
        live_ctx_old = ('live', 'p1', 'c1', gen, (1, 1), 's1', 1, {}, [inst_h], 0, tok_old)
        eng._run_hedge_shadow_prefetch(inst_h, {'hedge_leg': 1}, dec('1'), 1.0, 0.5, live_ctx=live_ctx_old)
        self.assertFalse(eng._stale_sync_pending[gen]['completed'])

        # 匹配 tok_new 时正常标为 completed
        live_ctx_new = ('live', 'p1', 'c1', gen, (1, 1), 's1', 1, {}, [inst_h], 0, tok_new)
        eng._run_hedge_shadow_prefetch(inst_h, {'hedge_leg': 1}, dec('1'), 1.0, 0.5, live_ctx=live_ctx_new)
        self.assertTrue(eng._stale_sync_pending[gen]['completed'])

        # 2) rest_error 按类型细分进入 rest_error_subreasons，且不污染 counts
        eng._ws_stale_prefetch.clear()
        eng._ws_stale_prefetch_err_sub.clear()
        for err, expected_sub in (
            (TimeoutError('public_deadline'), 'rest_err_timeout'),
            (OSError('conn reset'), 'rest_err_http'),
            (ValueError('bad json'), 'rest_err_parse'),
        ):
            eng.fetch_opening_books = Mock(side_effect=err)
            eng._run_hedge_shadow_prefetch(inst_h, {'hedge_leg': 1}, dec('1'), 1.0, 0.5)
            self.assertEqual(eng._ws_stale_prefetch_err_sub[expected_sub], 1)

        diag = eng.ws_diag_metrics()['stale_prefetch']
        self.assertEqual(diag['counts'], {'rest_error': 3})
        self.assertEqual(diag['rest_error_subreasons'], {
            'rest_err_timeout': 1, 'rest_err_http': 1, 'rest_err_parse': 1,
        })

    def test_p1_02_stale_sync_token_cannot_reuse_publish_or_rescue_new_window(self):
        """P1-02 回归：旧宽限窗 token A 的在途任务/缓存不得复用、发布或救援新宽限窗 token B。"""
        store = Store(':memory:')
        self.addCleanup(store.close)
        inst_h = _make_inst('binance', 'ETH', 'USDT', 'ETHUSDT')
        market = SimpleNamespace(mapping={inst_h.market.key: inst_h}, close=lambda: None)
        eng = Engine(store, market, SimpleNamespace(cross=Mock(), bitget=Mock(), close=lambda: None), clock=lambda: NOW,
                     config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(eng.close)

        tok_a = object()
        tok_b = object()
        gen = 9
        pair = {'id': 'p9', 'maker_cid': 'c9'}
        eng.ws_session = 's1'
        eng.phase3_version = 1
        eng._stale_prefetch_active_gen[('p9', 'c9')] = gen
        eng._stale_sync_pending[gen] = {
            'token': tok_b, 'deadline_mono': time.monotonic() + 5,
            'pair_id': 'p9', 'maker_cid': 'c9', 'market_key': inst_h.market.key,
            'ws_session': 's1', 'phase3_version': 1, 'expected_epoch': (1, 1),
            'fault_ver': 0, 'completed': False, 'submit_failed': False,
        }
        # 1) token A 仍在途时，token B 提交不得复用（live_sync_wait 保持 0 且 B 标记 submit_failed）
        eng._stale_prefetch_inflight['p9'] = (
            time.monotonic() + 5, object(), gen, inst_h.market.key,
            's1', 1, (1, 1), 0, engine_mod._PREFETCH_SUBMITTING, tok_a,
        )
        eng._maybe_submit_hedge_shadow_prefetch(
            pair, inst_h, {'hedge_leg': 1}, dec('1'), 1.0,
            mode='live', gen=gen, expected_epoch=(1, 1),
            ws_session='s1', phase3_version=1, values={}, instruments=[inst_h],
            bypass_cooldown=True, sync_token=tok_b, fault_ver=0,
        )
        self.assertEqual(eng._ws_stale_prefetch['live_sync_wait'], 0)
        self.assertTrue(eng._stale_sync_pending[gen]['submit_failed'])

        # 2) token A 返回新鲜盘口时不得发布进 _stale_prefetch_cache，也不得标记 B completed
        eng._stale_sync_pending[gen]['submit_failed'] = False
        fresh_book = Book(
            bids=[(dec('100'), dec('10'))], asks=[(dec('100.01'), dec('10'))],
            received_at=NOW, exchange_at=NOW,
        )
        eng.fetch_opening_books = Mock(return_value=[fresh_book])
        resv = {
            'hedge_leg': 1, 'hedge_limit_price': '99',
        }
        live_ctx_a = ('live', 'p9', 'c9', gen, (1, 1), 's1', 1, {}, [inst_h], 0, tok_a)
        eng._run_hedge_shadow_prefetch(inst_h, resv, dec('1'), 1.0, 0.5, live_ctx=live_ctx_a)
        self.assertEqual(eng._ws_stale_prefetch['rest_fresh_ok'], 1)
        self.assertNotIn(gen, eng._stale_prefetch_cache)
        self.assertNotIn(gen, eng._stale_adverse_cache)
        self.assertFalse(eng._stale_sync_pending[gen]['completed'])

        # 3) 即使缓存中存在携带 tok_a 的记录，窗口 B 消费时也必须拒绝（cache_miss）
        eng._stale_prefetch_cache[gen] = engine_mod._StalePrefetchRecord(
            gen, 'p9', 'c9', inst_h.market.key, 's1', 1, (1, 1),
            fresh_book, time.monotonic(), False, dec('1'), tok_a,
        )
        with (patch.object(engine_mod, '_safe_stale_prefetch_mode', return_value='live'),
              patch.object(eng, '_live_hedge_ws_status', return_value=('contract_quiet', 1.1, 1.1, (1, 1))),
              patch.object(eng, '_bus_hedge_fault_flags', return_value=(False, False))):
            book_out, status = eng._try_live_rest_bridge(pair, inst_h, NOW, 1.0)
        self.assertIsNone(book_out)
        self.assertEqual(status, 'cache_miss')
        self.assertEqual(eng._ws_stale_prefetch['live_sync_rescued'], 0)

        # 4) P1-02 补充：宽限窗已过期（deadline_mono 已过）但 pending 尚存时，迟到 REST 不得发布；
        #    且即使 WS 恢复清除 pending 后，携带旧 sync_token 的缓存也不得在下一次失鲜中复用
        eng._stale_prefetch_cache.clear()
        eng._stale_sync_pending[gen] = {
            'token': tok_a, 'deadline_mono': time.monotonic() - 0.05,
            'pair_id': 'p9', 'maker_cid': 'c9', 'market_key': inst_h.market.key,
            'ws_session': 's1', 'phase3_version': 1, 'expected_epoch': (1, 1),
            'fault_ver': 0, 'completed': False, 'submit_failed': False,
        }
        eng._run_hedge_shadow_prefetch(inst_h, resv, dec('1'), 1.0, 0.5, live_ctx=live_ctx_a)
        self.assertNotIn(gen, eng._stale_prefetch_cache)
        # 即使手动注入带 tok_a 的记录，在 pending 被清除后再次失鲜也必须拒绝复用
        eng._stale_sync_pending.pop(gen, None)
        eng._stale_prefetch_cache[gen] = engine_mod._StalePrefetchRecord(
            gen, 'p9', 'c9', inst_h.market.key, 's1', 1, (1, 1),
            fresh_book, time.monotonic(), False, dec('1'), tok_a,
        )
        with (patch.object(engine_mod, '_safe_stale_prefetch_mode', return_value='live'),
              patch.object(eng, '_live_hedge_ws_status', return_value=('contract_quiet', 1.1, 1.1, (1, 1))),
              patch.object(eng, '_bus_hedge_fault_flags', return_value=(False, False))):
            book_out2, status2 = eng._try_live_rest_bridge(pair, inst_h, NOW, 1.0)
        self.assertIsNone(book_out2)
        self.assertEqual(status2, 'cache_miss')

    def test_p2_04_real_market_batch_error_types_classified_end_to_end(self):
        """P2-04 回归：经真实 MarketData.opening_books -> batch() -> PublicClient._perform() 的错误必须精准归类。"""
        from tools.crossex_exec.market import MarketData
        from tools.fill_sim.network import RateLimited
        store = Store(':memory:')
        self.addCleanup(store.close)
        inst_h = _make_inst('binance', 'ETH', 'USDT', 'ETHUSDT')
        md = MarketData(store, clock=lambda: NOW)
        self.addCleanup(md.close)
        transport_mock = Mock()
        md.client.transport = transport_mock
        eng = Engine(store, md, SimpleNamespace(cross=Mock(), bitget=Mock(), close=lambda: None), clock=lambda: NOW,
                     config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(eng.close)

        for side_eff, expected_sub in (
            (TimeoutError('wire_timeout'), 'rest_err_timeout'),
            (OSError('connection reset'), 'rest_err_http'),
            ({'bad': 'payload'}, 'rest_err_parse'),
            (ValueError('rate_limited'), 'rest_err_limiter'),
        ):
            transport_mock.reset_mock()
            if isinstance(side_eff, Exception):
                transport_mock.side_effect = side_eff
            else:
                transport_mock.side_effect = None
                transport_mock.return_value = side_eff
            eng._run_hedge_shadow_prefetch(inst_h, {'hedge_leg': 1}, dec('1'), 1.0, 0.5)
            self.assertEqual(eng._ws_stale_prefetch_err_sub[expected_sub], 1,
                             f'expected {expected_sub}, got {dict(eng._ws_stale_prefetch_err_sub)}')
        self.assertEqual(eng._ws_stale_prefetch_err_sub.get('rest_err_other', 0), 0)

        # P2-04 补充：短暂等待限流后实际发出并报网络错误应计 rest_err_http；dex_rate_limited 应计 rest_err_limiter
        eng._ws_stale_prefetch_err_sub.clear()
        def fake_opening_books(insts, *, timings=None, deadline=None, errors=None, error_types=None):
            if timings is not None:
                timings.append({'queue_wait_ms': 12.0, 'wire_ms': 40.0, 'limiter_blocked': True})
            if error_types is not None:
                error_types.append((ValueError, 'network_error'))
            return [None]
        with patch.object(md, 'opening_books', side_effect=fake_opening_books):
            eng._run_hedge_shadow_prefetch(inst_h, {'hedge_leg': 1}, dec('1'), 1.0, 0.5)
        self.assertEqual(eng._ws_stale_prefetch_err_sub['rest_err_http'], 1)
        self.assertEqual(eng._ws_stale_prefetch_err_sub.get('rest_err_limiter', 0), 0)

        def fake_dex_rl(insts, *, timings=None, deadline=None, errors=None, error_types=None):
            if timings is not None:
                timings.append({'queue_wait_ms': 0.0, 'wire_ms': 15.0, 'limiter_blocked': False})
            if error_types is not None:
                error_types.append((ValueError, 'dex_rate_limited'))
            return [None]
        with patch.object(md, 'opening_books', side_effect=fake_dex_rl):
            eng._run_hedge_shadow_prefetch(inst_h, {'hedge_leg': 1}, dec('1'), 1.0, 0.5)
        self.assertEqual(eng._ws_stale_prefetch_err_sub['rest_err_limiter'], 1)

    def test_maker_release_passes_baseline_hint_and_rejects_on_cooldown(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        store = Store(os.path.join(td.name, 'wave6_rel.db'))
        self.addCleanup(store.close)
        inst_a = _make_inst('binance', 'BTC', 'USDT', 'BTCUSDT')
        inst_b = _make_inst('bybit', 'BTC', 'USDT', 'BTCUSDT')
        key = pair_key('BTC', 'binance', 'bybit')
        seed_baseline(store, NOW, base='BTC', venues=('binance', 'bybit'), count=400, spacing=30)
        market = SimpleNamespace(mapping={inst_a.market.key: inst_a, inst_b.market.key: inst_b}, close=lambda: None)
        eng = Engine(store, market, SimpleNamespace(cross=Mock(), bitget=Mock(), close=lambda: None), clock=lambda: NOW,
                     config={'CROSSEX_RISK_SCOPE': 'dedicated_account'})
        self.addCleanup(eng.close)
        eng.baseline._cache.pin_hot_keys({key})
        with store.baseline_reader() as reader:
            eng.baseline._record_key_states([key], NOW, lambda: True, reader, pipeline=True)
        hints = []
        self.assertTrue(eng._ws_baseline_ready('BTC', [inst_a, inst_b], NOW, eng.opening_limits, out_hint=hints))
        self.assertEqual(len(hints), 1)

        pair = {
            'id': 'p-rel', 'base': 'BTC', 'baseline_at_open': '0',
            'maker_reservation': {'maker_leg': 0, 'hedge_leg': 1},
            'config_at_open': eng.settings.read(),
            'watch_pause_epoch': eng._current_pause_epoch(),
        }
        eng.risk = 'RUN'
        eng._maker_stopped = lambda p: False
        eng._check_instrument_cooldowns([inst_a, inst_b])
        order = {'cid': 'ce-m1', 'role': 'maker_open'}
        # 第一次进入 _maker_release：命中 hint（reuse_hit=1），随后在 _ws_pair_books 处停止
        with patch.object(eng, '_ws_pair_books', side_effect=RuntimeError('stop_after_baseline')):
            with self.assertRaisesRegex(RuntimeError, 'stop_after_baseline'):
                eng._maker_release(pair, order, [inst_a, inst_b], [None, None], baseline_hint=hints[0])
        self.assertEqual(eng.baseline.diag_metrics()['reuse_hit'], 1)

        # DB 写入 pair_cooldowns 后，即便传入原 hint 也必须 fail-closed 拒绝
        store.set_meta('pair_cooldowns', {key: NOW + 600})
        with patch.object(eng, '_ws_pair_books', side_effect=AssertionError('must_not_reach')):
            with self.assertRaisesRegex(ValueError, 'pair_cooldown'):
                eng._maker_release(pair, order, [inst_a, inst_b], [None, None], baseline_hint=hints[0])


class TestBitgetPositionCreateLagFunding(unittest.TestCase):
    def _make_store_and_snapshot(self, *, route='bitget', created_ms, closed_ms):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        store = Store(os.path.join(td.name, 'wave6_fund.db'))
        self.addCleanup(store.close)
        activity = dict(
            from_ms=created_ms - 60000,
            to_ms=closed_ms + 1000,
            complete=True,
            crossex_book=[],
            bitget_book=[],
            crossex_trades=[],
            crossex_position_history=[],
            bitget_position_history=[],
        )
        if route == 'bitget':
            activity['bitget_position_history'] = [dict(
                positionId='1516161238068064259',
                symbol='MOVRUSDT',
                posSide='short',
                createdTime=str(created_ms),
                updatedTime=str(closed_ms),
                totalFunding='0',
            )]
        else:
            activity['crossex_position_history'] = [dict(
                position_id='p1',
                symbol='GATE_FUTURE_MOVR_USDT',
                position_side='SHORT',
                closed_type='COMPLETE_CLOSED',
                create_time=str(created_ms),
                update_time=str(closed_ms),
                funding_fee='0',
            )]
        snapshot = dict(raw_positions=dict(crossex=[], bitget=[]), activity=activity)
        anchor = dict(captured_at=(created_ms - 60000) / 1000.0, funding_positions={}, history_index={})
        return store, anchor, snapshot

    def _order_row(self, *, cid, route='bitget', reduce_only=False, ts_ms, pair_id='p-movr'):
        if route == 'bitget':
            inst = {
                'market': {'exchange': 'bitget', 'market_type': 'future', 'raw_symbol': 'MOVRUSDT'},
                'spec': {'base': 'MOVR', 'quote': 'USDT', 'contract_size': '1'},
                'symbol': 'MOVRUSDT',
            }
        else:
            inst = {
                'market': {'exchange': 'gate', 'market_type': 'future', 'raw_symbol': 'MOVR_USDT'},
                'spec': {'base': 'MOVR', 'quote': 'USDT', 'contract_size': '0.01'},
                'symbol': 'GATE_FUTURE_MOVR_USDT',
            }
        return {
            'cid': cid,
            'pair_id': pair_id,
            'leg': 1,
            'instrument': inst,
            'side': 'buy' if reduce_only else 'sell',
            'position_side': 'short',
            'quantity': '54.63',
            'price': '0.2744',
            'reduce_only': reduce_only,
            'state': 'TERMINAL',
            'filled': '54.63',
            'fill_ms': ts_ms,
            'fills_detail': [{'tid': f't-{cid}', 'qty': '54.63', 'price': '0.2744', 'fee': '0.009', 'ts_ms': ts_ms}],
        }

    def test_bitget_observed_1ms_and_50ms_open_lag_passes_same_utc_hour(self):
        from tools.crossex_exec.funding import funding_continuity
        # 复现 2026-12-14 东京 MOVRUSDT 实盘：open fill=1797206928745，pos.createdTime=1797206928746 (+1ms)
        created_ms = 1797206928746
        closed_ms = 1797206937672
        for lag in (1, 50):
            with self.subTest(lag=lag):
                store, anchor, snapshot = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=closed_ms)
                store.save_order(self._order_row(cid='open-1', reduce_only=False, ts_ms=created_ms - lag))
                store.save_order(self._order_row(cid='close-1', reduce_only=True, ts_ms=closed_ms))
                after = funding_continuity(store, anchor, snapshot)
                self.assertEqual(len(after), 1)

    def test_bitget_open_lag_rejects_over_cap_and_utc_hour_or_day_boundary(self):
        from tools.crossex_exec.funding import certify_daily, daily_continuity, funding_continuity
        from tools.crossex_exec.external_accounting import history_index
        # 1) 写死字面量上限：51ms 必拒绝（避免与实现常量耦合）
        created_ms = 1797206928746
        closed_ms = 1797206937672
        store, anchor, snapshot = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=closed_ms)
        store.save_order(self._order_row(cid='open-over', reduce_only=False, ts_ms=created_ms - 51))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            funding_continuity(store, anchor, snapshot)

        # 2) 仅差 1ms 但跨越 UTC 整点必拒绝
        hour_boundary = (created_ms // 3600000 + 1) * 3600000
        store2, anchor2, snapshot2 = self._make_store_and_snapshot(created_ms=hour_boundary, closed_ms=hour_boundary + 5000)
        store2.save_order(self._order_row(cid='open-hour', reduce_only=False, ts_ms=hour_boundary - 1))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            funding_continuity(store2, anchor2, snapshot2)

        # 3) 跨 UTC 午夜边界下 daily_continuity 必拒绝
        day_boundary = (created_ms // 86400000 + 1) * 86400000
        store3, anchor3, snapshot3 = self._make_store_and_snapshot(created_ms=day_boundary, closed_ms=day_boundary + 5000)
        snapshot3['captured_at'] = snapshot3['activity']['to_ms'] / 1000.0
        cert = certify_daily(dict(anchor3, revision=1, history_index=history_index(snapshot3['activity'])), 'initial_flat', 0)
        store3.save_order(self._order_row(cid='open-day', reduce_only=False, ts_ms=day_boundary - 1))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            daily_continuity(store3, cert, snapshot3)

    def test_bitget_p1_missing_old_position_cannot_borrow_new_position_or_cross_settlement(self):
        from tools.crossex_exec.funding import funding_continuity
        created_ms = 1797206928746
        closed_ms = 1797206937672

        # Codex P1 复现：旧仓 T-20 开、T 平且缺失，新仓 T 开且 createdTime=T，必须拒绝旧开仓借壳匹配新仓
        store, anchor, snapshot = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=closed_ms)
        store.save_order(self._order_row(cid='old-open', pair_id='p-old', reduce_only=False, ts_ms=created_ms - 20))
        store.save_order(self._order_row(cid='old-close', pair_id='p-old', reduce_only=True, ts_ms=created_ms))
        store.save_order(self._order_row(cid='new-open', pair_id='p-new', reduce_only=False, ts_ms=created_ms))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            funding_continuity(store, anchor, snapshot)

        # 独立覆盖 bg_open_pairs 拦截（无 old-close，仅靠异 pair_id 或缺失 pair_id 开仓阻断）
        for other_pid in ('p-new', None):
            with self.subTest(other_pid=other_pid):
                st_op, anc_op, snap_op = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=closed_ms)
                st_op.save_order(self._order_row(cid='op-old', pair_id='p-old', reduce_only=False, ts_ms=created_ms - 20))
                st_op.save_order(self._order_row(cid='op-new', pair_id=other_pid, reduce_only=False, ts_ms=created_ms))
                with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
                    funding_continuity(st_op, anc_op, snap_op)

        # 即使无新仓订单（例如外部手工仓在 T 建立），旧仓在 T 的平仓单也阻断旧开仓借壳
        store2, anchor2, snapshot2 = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=closed_ms)
        store2.save_order(self._order_row(cid='old-open-2', pair_id='p-old', reduce_only=False, ts_ms=created_ms - 20))
        store2.save_order(self._order_row(cid='old-close-2', pair_id='p-old', reduce_only=True, ts_ms=created_ms))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            funding_continuity(store2, anchor2, snapshot2)

        # Codex P2 复现：同 UTC 小时内若 [at, created_ms] 间存在同标的资金费结算流水，拒绝滞后放行
        store3, anchor3, snapshot3 = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=closed_ms)
        snapshot3['activity']['bitget_book'] = [dict(
            id='bf-1', symbol='MOVRUSDT', coin='USDT',
            type='CONTRACT_MAIN_SETTLE_FEE_USER_OUT', amount='-0.01', fee='0', ts=str(created_ms - 10),
        )]
        store3.save_order(self._order_row(cid='open-fund', reduce_only=False, ts_ms=created_ms - 20))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            funding_continuity(store3, anchor3, snapshot3)

    def test_bitget_current_position_multifill_preepoch_and_nonbool_reduce_only(self):
        from tools.crossex_exec.funding import certify_daily, daily_continuity, funding_continuity
        from tools.crossex_exec.external_accounting import history_index
        created_ms = 1797206928746

        # 1) 未平仓（raw_positions['bitget']）+ 多笔成交全部在 <=100ms 滞后内 -> daily_continuity 通过
        store, anchor, snapshot = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=created_ms + 5000)
        snapshot['activity']['bitget_position_history'] = []
        snapshot['raw_positions']['bitget'] = [dict(
            symbol='MOVRUSDT', total='54.63', posSide='short',
            marginMode='crossed', createdTime=str(created_ms), totalFunding='0',
        )]
        snapshot['captured_at'] = snapshot['activity']['to_ms'] / 1000.0
        cert = certify_daily(dict(anchor, revision=1, history_index=history_index(snapshot['activity'])), 'initial_flat', 0)
        row = self._order_row(cid='open-live-mf', reduce_only=False, ts_ms=created_ms + 5)
        row['fills_detail'] = [
            {'tid': 't1', 'qty': '20', 'price': '0.2744', 'fee': '0.003', 'ts_ms': created_ms - 5},
            {'tid': 't2', 'qty': '34.63', 'price': '0.2744', 'fee': '0.006', 'ts_ms': created_ms + 5},
        ]
        store.save_order(row)
        self.assertTrue(daily_continuity(store, cert, snapshot))

        # 2) 多笔成交中仅 1 笔越界（-51ms）必拒绝
        row['fills_detail'][0]['ts_ms'] = created_ms - 51
        store.save_order(row)
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            daily_continuity(store, cert, snapshot)

        # 3) reduce_only 非 bool（0 / None / 'false' / 缺失）一律拒绝滞后容差
        for bad_red in (0, None, 'false', 'MISSING'):
            with self.subTest(bad_red=bad_red):
                st, anc, snap = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=created_ms + 5000)
                o = self._order_row(cid='open-bad-red', reduce_only=False, ts_ms=created_ms - 1)
                if bad_red == 'MISSING':
                    o.pop('reduce_only', None)
                else:
                    o['reduce_only'] = bad_red
                st.save_order(o)
                with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
                    funding_continuity(st, anc, snap)

        # 4) Codex P2 复现：早于 epoch 且缺少 position_side 的历史订单必须跳过而不抛 KeyError
        st4, anc4, snap4 = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=created_ms + 5000)
        legacy = self._order_row(cid='legacy-preepoch', reduce_only=False, ts_ms=int(anc4['captured_at'] * 1000) - 10)
        legacy.pop('position_side', None)
        st4.save_order(legacy)
        self.assertEqual(len(funding_continuity(st4, anc4, snap4)), 1)

    def test_bitget_close_and_crossex_open_remain_strict_zero_lag(self):
        from tools.crossex_exec.funding import funding_continuity
        created_ms = 1797206928746
        closed_ms = 1797206937672

        # Bitget 平仓单不允许早于 created_ms 哪怕 1ms
        store, anchor, snapshot = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=closed_ms)
        store.save_order(self._order_row(cid='open-ghost', reduce_only=False, ts_ms=created_ms - 50))
        store.save_order(self._order_row(cid='close-ghost', reduce_only=True, ts_ms=created_ms - 1))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            funding_continuity(store, anchor, snapshot)

        # Bitget 平仓单晚于 closed_ms 哪怕 1ms 必拒绝
        store2, anchor2, snapshot2 = self._make_store_and_snapshot(created_ms=created_ms, closed_ms=closed_ms)
        store2.save_order(self._order_row(cid='close-late', reduce_only=True, ts_ms=closed_ms + 1))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            funding_continuity(store2, anchor2, snapshot2)

        # CrossEx 开仓单仍严格要求 0ms
        store3, anchor3, snapshot3 = self._make_store_and_snapshot(route='crossex', created_ms=created_ms, closed_ms=closed_ms)
        store3.save_order(self._order_row(cid='cx-open', route='crossex', reduce_only=False, ts_ms=created_ms - 1))
        with self.assertRaisesRegex(ValueError, 'program_funding_lifetime_missing'):
            funding_continuity(store3, anchor3, snapshot3)


if __name__ == '__main__':
    unittest.main()

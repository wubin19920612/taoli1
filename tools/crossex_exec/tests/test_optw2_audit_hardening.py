"""OptW.2 Gate C 高危审计全部 10 项修复的专项回归测试（纯标准库 unittest）。"""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
import os
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec import __main__ as cli
from tools.crossex_exec import engine, limits as limits_mod, maker, policy, settings
from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.baseline import BASELINE_SAMPLE_RETENTION_SECONDS, Baseline, WINDOW_SECONDS, pair_key
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.quote_pricing import trading_fx_band
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.fill_sim.core import Book, Market, Spec, dec


NOW = 1800000000.0


def _inst(ex, base='BTC', symbol=None, quote='USDT', tick='.001', step='.001',
          min_qty='.001', min_notional='5', max_qty='1000', mult='1',
          sz_decimals=None, price_grid_kind=None, canonical_base=None):
    sym = symbol or (f'{base}_USDT' if ex == 'gate' else f'{base}USDT')
    return Instrument(
        Market(ex, 'future', sym),
        Spec(base, quote, '1', step, min_qty, min_notional, max_qty=max_qty),
        f'{ex.upper()}_FUTURE_{base}_{quote}',
        tick,
        sz_decimals=sz_decimals,
        price_grid_kind=price_grid_kind,
        quantity_multiplier=mult,
        canonical_base=canonical_base or base,
    )


def _book(bid, ask, bq='10', aq='10', at=NOW):
    return Book([[str(bid), str(bq)]], [[str(ask), str(aq)]], at, at)


def _funding(rate='0', at=NOW):
    return dict(rate=rate, next=at + 3600, interval=28800, captured_at=at,
                history_ok=True, max_abs_24h=str(abs(dec(rate))))


class OptW2AuditHardeningTests(unittest.TestCase):
    def setUp(self):
        self._env_backup = os.environ.copy()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_backup)

    def test_01_env_file_forwards_all_optw2_overrides(self):
        opts = dict(
            CROSSEX_OPTW2_SELL_HEDGE_EXEC_HEADROOM_BPS='5',
            CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE='live',
            CROSSEX_OPTW2_BUS_FLOOR_F1_MODE='shadow',
            CROSSEX_OPTW2_DYNAMIC_HEDGE_MODE='live',
            CROSSEX_OPTW2_DYNAMIC_HEDGE_MAX_BPS='4',
            CROSSEX_OPTW2_INSIDE_TICK_MODE='live',
            CROSSEX_OPTW2_INSIDE_TICK_MAX_COST_BPS='1',
            CROSSEX_OPTW2_LEG_PREF_MODE='live',
            CROSSEX_OPTW2_LEG_PREF_TOLERANCE_BPS='2',
            CROSSEX_OPTW2_STALE_PREFETCH_MODE='shadow',
        )
        for key in opts:
            os.environ.pop(key, None)
        cli._apply_optw_env_overrides(opts)
        self.assertEqual(maker._sell_hedge_headroom_bps(), dec(5))
        self.assertEqual(policy.taker_limit_guard_mode(), 'live')
        self.assertEqual(engine.bus_floor_f1_mode(), 'shadow')
        self.assertEqual(maker.dynamic_hedge_config(), ('live', dec(4)))
        self.assertEqual(maker.inside_tick_config(), ('live', dec(1)))
        self.assertEqual(maker.leg_pref_config(), ('live', dec(2)))
        self.assertEqual(engine.stale_prefetch_mode(), 'shadow')

    def test_02_maker_release_double_checks_raw_excess_outlier(self):
        os.environ.update(CROSSEX_OPTW2_DYNAMIC_HEDGE_MODE='live', CROSSEX_OPTW2_DYNAMIC_HEDGE_MAX_BPS='4')
        legs = [_inst('gate'), _inst('bybit')]
        books = [_book('100.000', '100.020', '20', '20'), _book('100.340', '100.342', '20', '20')]
        values = {k: v['default'] for k, v in settings.SCHEMA.items()}
        values.update(order_usd_max=15, maker_order_usd_max=15, min_excess_bps=10,
                      min_target_net_bps=4, convergence_fraction=.7, maker_hedge_buffer_bps=2,
                      maker_min_hedge_depth_mult=3, max_book_age_seconds=1)
        funding = [_funding(), _funding()]
        oi = [dict(unit_verified=True, market_key=i.market.key, at=NOW, usd=1000000) for i in legs]
        quote = maker.quote_maker(legs, books, ['.00035', '.00035'], {legs[0].market.key: '.00014'},
                                  funding, [2000000, 2000000], 0, values, 300, 15, oi, NOW)
        self.assertTrue(quote.get('dynamic_hedge_widened'))
        self.assertGreater(dec(quote['raw_excess_bps']), dec(quote['excess_bps']))

        # 构造参考中位价使 gate 偏离 -9.49 bps (<=10)，bybit 偏离 +23.57 bps 介于 0.7*excess (21.0) 与 0.7*raw_excess (23.8) 之间。
        center = dec('100.105')
        ref_snap = dict(at=NOW, mids=dict(gate='100.010', bybit='100.341', binance=str(center)))
        ol = OpeningLimits(values)
        # 先确认仅查 excess 通过、查 raw_excess 必拒：
        ol.outlier(('gate', 'bybit'), books, ref_snap, quote['excess_bps'], NOW)
        with self.assertRaises(AdmissionError) as exc:
            ol.outlier(('gate', 'bybit'), books, ref_snap, quote['raw_excess_bps'], NOW)
        self.assertEqual(exc.exception.reason, 'not_single_venue_outlier')

        eng = engine.Engine.__new__(engine.Engine)
        eng.clock = lambda: NOW
        eng.phase3_mode = 0
        eng.shutdown_requested = False
        eng.risk = 'RUN'
        eng.opening_limits = OpeningLimits(values)
        eng.limits = SimpleNamespace(leg=dec(15))
        eng._maker_stopped = lambda p: False
        eng._check_instrument_cooldowns = lambda *a, **k: None
        eng._require_pair_baseline = lambda *a, **k: dict(ready=True, blocked=False, baseline_bps='0', mad_bps='0')
        eng._ws_pair_books = lambda *a, **k: None
        eng._release_funding = lambda *a, **k: funding
        eng._trading_fx_band = lambda *a, **k: None
        eng._top_pricing = lambda *a, **k: (dec(0), dec(35), (dec('100.020'), dec('100.350')))
        eng.fees_for = lambda *a, **k: ['.00035', '.00035']
        eng.maker_fees_for = lambda *a, **k: {legs[0].market.key: '.00014'}
        eng.reference_snapshot = lambda *a, **k: ref_snap
        pair = dict(
            base='BTC', baseline_at_open='0', funding=funding,
            config_at_open=dict(values=values),
            fill=dict(taker_fees=['.00035', '.00035']),
            maker_reservation=quote['reservation'],
        )
        order = dict(role='maker_open', leg=0, quantity=quote['quantity'], price=quote['maker_price'])
        with self.assertRaises(AdmissionError) as caught:
            eng._maker_release(pair, order, legs, books)
        self.assertEqual(caught.exception.reason, 'not_single_venue_outlier')

    def test_03_send_review_rechecks_live_taker_limit_guard(self):
        os.environ['CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE'] = 'live'
        legs = [_inst('gate'), _inst('bybit')]
        books = [_book('99.990', '100.000', '10', '10'), _book('100.265', '100.275', '10', '10')]
        funding = [_funding(), _funding()]
        values = dict(min_excess_bps=10, min_target_net_bps=4, convergence_fraction='.7',
                      funding_stress_seconds=-1, order_usd_max=15)
        res = policy.review(legs, books, ['.00035', '.00035'], funding, [2000000, 2000000], NOW,
                            baseline_bps=0, quantity='.1', min_excess_bps=10, min_target_net_bps=4,
                            convergence_fraction='.7', limit_guard_mode='live')
        self.assertGreater(dec(res['limit_target_net_bps']), 0)
        pair = dict(
            baseline_at_open='0',
            instruments=[i.dump() for i in legs],
            last_books=[b.to_dict() for b in books],
            funding=funding,
            config_at_open=dict(values=values),
            fill=res,
        )
        orders = [
            dict(leg=0, quantity='.1', price=res['limits'][0]),
            dict(leg=1, quantity='.1', price=res['limits'][1]),
        ]
        # 费率小幅上调后 VWAP 仍合格（target_net > 4），但双限价最坏目标净利跌破 0 -> send_review 必须拦下！
        policy.send_review(pair, orders, ['.00035', '.00035'], NOW, max_leg_usd=15)
        with self.assertRaisesRegex(ValueError, '^send_spread_or_limit_changed$'):
            policy.send_review(pair, orders, ['.00035', '.00040'], NOW, max_leg_usd=15)

    def test_04_posting_release_and_resting_check_sell_hedge_exec_cap(self):
        legs = [_inst('gate'), _inst('bybit')]
        values = {k: v['default'] for k, v in settings.SCHEMA.items()}
        values.update(order_usd_max=15, maker_order_usd_max=15, min_excess_bps=10,
                      min_target_net_bps=4, convergence_fraction=.7, maker_hedge_buffer_bps=2,
                      maker_min_hedge_depth_mult=3, max_book_age_seconds=1)
        funding = [_funding(), _funding()]
        oi = [dict(unit_verified=True, market_key=i.market.key, at=NOW, usd=1000000) for i in legs]
        books = [_book('100.000', '100.180', '10', '10'), _book('100.381', '100.461', '10', '10')]
        quote = maker.quote_maker(legs, books, ['.00035', '.00035'], {legs[0].market.key: '.00014'},
                                  funding, [2000000, 2000000], 0, values, 300, 15, oi, NOW)
        r = quote['reservation']
        # 卖出对冲腿买一改善 1 tick 超出冻结 hedge_exec_max_usd
        improved_books = [books[0], _book('100.450', '100.500', '10', '10')]
        ok, reason = maker.check_resting_hedge_book(r, improved_books[1], quote['quantity'], NOW, 1)
        self.assertFalse(ok)
        self.assertEqual(reason, 'maker_adverse_book')
        self.assertEqual(maker.diagnose_resting_hedge_adverse(r, improved_books[1], quote['quantity']),
                         'sell_exec_cap_exceeded')
        order = dict(role='maker_open', leg=0, quantity=quote['quantity'], price=quote['maker_price'])
        with self.assertRaisesRegex(ValueError, '^leg_notional_limit$'):
            maker.release_edge(r, improved_books, order, legs, ['.00035', '.00035'], dec('.00014'),
                               funding, dec(0), values, OpeningLimits(values), NOW, max_leg_usd=15)

    def test_05_stale_prefetch_no_deadlock_on_concurrent_shutdown(self):
        eng = engine.Engine.__new__(engine.Engine)
        eng.shutdown_requested = False
        eng._closed = False
        eng._ws_stale_prefetch = Counter()
        eng._ws_stale_prefetch_ms = deque(maxlen=64)
        eng._stale_prefetch_lock = threading.Lock()
        eng._stale_prefetch_inflight = {}
        eng._stale_prefetch_last_at = {}
        pool = ThreadPoolExecutor(max_workers=1)
        eng._cold_prefetch_pool = pool
        eng.clock = lambda: NOW
        blocker = threading.Event()
        eng.fetch_opening_books = lambda *a, **k: (blocker.wait(0.2), [_book('100', '100.1')])[1]
        leg = _inst('bybit')
        res = dict(maker_leg=0, hedge_leg=1, hedge_limit_price='99')

        # 并发提交与线程池 shutdown(cancel_futures=True) 绝不得发生 AB-BA 死锁。
        def worker():
            for i in range(10):
                eng._maybe_submit_hedge_shadow_prefetch(dict(id=f'p{i}'), leg, res, dec('0.1'), 1.0)

        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.02)
        eng.shutdown_requested = True
        pool.shutdown(wait=True, cancel_futures=True)
        blocker.set()
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())

    def test_06_hyperliquid_1000x_inside_tick_matches_sizing_limit(self):
        os.environ.update(CROSSEX_OPTW2_INSIDE_TICK_MODE='live', CROSSEX_OPTW2_INSIDE_TICK_MAX_COST_BPS='1')
        hl = _inst('hyperliquid', base='1000PEPE', symbol='1000PEPE', quote='USDC',
                   tick='.01', step='.001', min_qty='.001', min_notional='5', max_qty=None,
                   mult='1000', sz_decimals=3, price_grid_kind='hyperliquid', canonical_base='PEPE')
        bn = _inst('binance', base='PEPE', symbol='PEPEUSDT', quote='USDT',
                   tick='.00001', step='1', min_qty='1', min_notional='5', max_qty='1000000')
        fx_rows = [
            dict(venue='okx', base='USDC', quote='USDT', market_type='spot', symbol='USDC-USDT',
                 bid='0.9999', ask='1.0001', at=NOW, received_at=NOW),
            dict(venue='bitget', base='USDC', quote='USDT', market_type='spot', symbol='USDCUSDT',
                 bid='0.9999', ask='1.0001', at=NOW, received_at=NOW),
            dict(venue='bybit', base='USDC', quote='USDT', market_type='spot', symbol='USDCUSDT',
                 bid='0.9999', ask='1.0001', at=NOW, received_at=NOW),
        ]
        fx_band = trading_fx_band('USDC', fx_rows, NOW)
        values = {k: v['default'] for k, v in settings.SCHEMA.items()}
        values.update(order_usd_max=15, maker_order_usd_max=15, min_excess_bps=10,
                      min_target_net_bps=4, convergence_fraction=.7, maker_hedge_buffer_bps=2,
                      usdc_live_enabled=1, usdc_maker_enabled=1, hl_data_enabled=1)
        oi = [dict(unit_verified=True, market_key=i.market.key, at=NOW, usd=1000000) for i in (hl, bn)]
        books = [_book('.10000', '.10005', '100000', '100000'), _book('.10100', '.10105', '100000', '100000')]
        quote = maker.quote_maker([hl, bn], books, ['.00035', '.00035'], {hl.market.key: '0'},
                                  [_funding(), _funding()], [2000000, 2000000], 0, values, 300, 15, oi, NOW,
                                  fx_band=fx_band)
        self.assertTrue(quote.get('inside_tick_applied'))
        self.assertEqual(dec(quote['maker_price']), dec('0.10001'))
        self.assertEqual(dec(quote['sizing']['limits'][0]), dec('0.10001'))

    def test_07_f1_shadow_skips_stale_bounds_on_book_move(self):
        os.environ.update(CROSSEX_OPTW2_BUS_FLOOR_F1_MODE='shadow', CROSSEX_OPTW_REJECT_PREFLIGHT='0')
        with tempfile.TemporaryDirectory() as td:
            with Store(f'{td}/s.db') as store:
                legs = [_inst('binance'), _inst('bitget')]
                pair = tuple(i.market.key for i in legs)
                cross = dict(exchange_type='BINANCE', future_taker_fee='.00035', future_maker_fee='.00014')
                bitget = SimpleNamespace(fee=Mock(return_value='.0006'), maker_fee=Mock(return_value='.0002'))
                accounts = Accounts(SimpleNamespace(fees=lambda: [cross]), bitget, clock=lambda: NOW)
                accounts.fees(legs, refresh_leverage=False)
                eng = engine.Engine(store, None, accounts, clock=lambda: NOW)
                self.addCleanup(eng.close)
                eng.settings.update(dict(min_excess_bps=10, min_target_net_bps=4, convergence_fraction=.7,
                                         maker_enabled=1, maker_hedge_buffer_bps=3), source='admin_api')
                eng.phase3_mode = 1
                eng.ws_markets = dict(zip(pair, legs))
                eng.market = SimpleNamespace(mapping=eng.ws_markets)
                eng.universe.resolve = lambda x: x
                eng.external = Mock()
                eng.opening_limits = Mock()
                eng.ws_covered = lambda x: True
                eng._ws_legs = lambda x: []
                eng._observe_stop_file = Mock()
                eng._require_pair_baseline = Mock(return_value=dict(ready=True, blocked=False, baseline_bps='0'))
                eng._require_current_mapping = Mock()
                eng.accounts.check_instruments = Mock()
                eng.fees_for = Mock(return_value=['.00035', '.0006'])
                eng._phase3_funding = Mock(return_value=[_funding(), _funding()])
                eng.check_cached_volumes = Mock(return_value=[2000000, 2000000])
                # 入队时 candidate.bounds 低于 F1 地板（20 bps < 26.14 bps），复审时行情已走阔至 40 bps
                moved_books = [_book('100.000', '100.010'), _book('100.410', '100.420')]
                eng._review_entry = Mock(return_value=(moved_books, {}, {}, False))
                cand = SimpleNamespace(buy_key=pair[0], sell_key=pair[1], first_seen_at=NOW,
                                       received_at=(NOW, NOW), bounds=(.002, .001, .001))
                with patch.object(engine, 'validate_resolved_market'):
                    eng._review_claimed({}, NOW, candidate=cand)
                self.assertEqual(eng._ws_f1_shadow['would_reject'], 1)
                self.assertEqual(eng._ws_f1_shadow['false_reject'], 0)
                self.assertEqual(eng._ws_f1_shadow['stale_bounds_skip'], 1)

    def test_08_prune_invalidates_floors_on_forward_clock_jump(self):
        with tempfile.TemporaryDirectory() as td:
            with Store(f'{td}/p.db') as store:
                key = pair_key('BTC', 'gate', 'bybit')
                store.add_baseline_samples([(key, int((NOW - 100) // 30), NOW - 100, '2')], NOW, prune=False)
                invalidated = []
                store.register_floor_invalidator(lambda keys: invalidated.append(keys))
                # 时钟突然前跳 5 小时：cutoff = NOW+18000-36000 = NOW-18000，已落入最新样本前 6h 窗口内，必须全局失效地板！
                old_at = NOW - 20000
                store.add_baseline_samples([(key, int(old_at // 30), old_at, '2')], NOW, prune=False)
                invalidated.clear()
                removed = store.prune_expired_baseline_samples(NOW + 18000, max_rows=10, batch_size=10)
                self.assertGreaterEqual(removed, 1)
                self.assertIn(None, invalidated)
                # 已记录水位后再发生 >10h 大跨度前跳也必须全局失效地板
                store.add_baseline_samples([(key, int((NOW + 18000) // 30), NOW + 18000, '2')], NOW + 18000, prune=False)
                invalidated.clear()
                removed2 = store.prune_expired_baseline_samples(NOW + 18000 + 43200, max_rows=10, batch_size=10)
                self.assertGreaterEqual(removed2, 1)
                self.assertIn(None, invalidated)

    def test_09_bare_engine_can_open_without_last_deployment_alert(self):
        with tempfile.TemporaryDirectory() as td:
            with Store(f'{td}/b.db') as store:
                cfg = dict(CROSSEX_DEPLOY_MAX_ORDER_USD='15')
                s = settings.Settings(store, clock=lambda: NOW, config=cfg)
                store.set_meta('runtime_config', dict(version=1, values=dict(order_usd_max=50)))
                eng = engine.Engine.__new__(engine.Engine)
                eng.shutdown_requested = False
                eng._runtime_current = lambda: True
                eng.settings = s
                eng.clock = lambda: NOW
                eng.alert = Mock()
                self.assertFalse(eng._can_open())
                eng.alert.assert_called_once()

    def test_10_non_usdt_sell_hedge_fx_consistency_and_fail_closed(self):
        # 1) USDC 卖出对冲 FX 上界 < 1 时，require_reserved_book 传入 verified notional_upper_h 必须与 check_resting 一致放行
        r = dict(maker_leg=0, hedge_leg=1, hedge_limit_price='100', hedge_exec_max_usd='9.99044100')
        bk = _book('100.000', '100.010', '10', '10')
        ok, reason = maker.check_resting_hedge_book(r, bk, dec('0.1'), NOW, 1, notional_upper_h=dec('0.99904410'))
        self.assertTrue(ok)
        self.assertIsNone(reason)
        maker.require_reserved_book(r, bk, dec('0.1'), NOW, 1, notional_upper_h=dec('0.99904410'))
        # 2) step_maker 驻留检查中非 USDT 卖对冲 FX 缺失必须 fail-closed 撤单（记录 fx_unavailable）
        with tempfile.TemporaryDirectory() as td:
            with Store(f'{td}/fx.db') as store:
                legs = [_inst('gate', quote='USDT'), _inst('hyperliquid', quote='USDC')]
                values = {k: v['default'] for k, v in settings.SCHEMA.items()}
                values.update(max_book_age_seconds=1)
                pair = dict(
                    id='p_fx', base='BTC', maker_phase='RESTING', maker_cid='m1',
                    instruments=[i.dump() for i in legs],
                    fill=dict(min_hedgeable_qty='0.01'),
                    funding=[_funding(), _funding()],
                    config_at_open=dict(values=values),
                    maker_reservation=dict(r, quantity='0.1', maker_price='99.5'),
                )
                eng = engine.Engine.__new__(engine.Engine)
                eng.store = store
                eng.clock = lambda: NOW
                eng.phase3_mode = 0
                eng.ws_books = None
                eng._ws_maker_adverse_subreasons = Counter()
                eng.executor = SimpleNamespace(order=lambda cid: dict(cid=cid, state='OPEN', filled='0'))
                eng.fetch_opening_books = lambda *a, **k: [bk]
                eng._trading_fx_band = Mock(side_effect=ValueError('fx_missing'))
                eng._cancel_maker = Mock()
                eng._advance_maker(pair, urgent=True)
                eng._cancel_maker.assert_called_once()
                self.assertEqual(eng._cancel_maker.call_args.args[2], 'maker_adverse_book')
                self.assertEqual(eng._ws_maker_adverse_subreasons['fx_unavailable'], 1)

    def test_11_prefetch_concurrent_overlap_no_attribute_error(self):
        eng = engine.Engine.__new__(engine.Engine)
        eng.shutdown_requested = False
        eng._closed = False
        eng._ws_stale_prefetch = Counter()
        eng._ws_stale_prefetch_ms = deque(maxlen=64)
        eng._stale_prefetch_lock = threading.Lock()
        eng._stale_prefetch_inflight = {}
        eng._stale_prefetch_last_at = {}
        entered_submit = threading.Event()
        release_submit = threading.Event()
        real_pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(real_pool.shutdown, wait=True)

        class PausingPool:
            def submit(self, fn, *args, **kwargs):
                entered_submit.set()
                release_submit.wait(2.0)
                return real_pool.submit(fn, *args, **kwargs)

        eng._cold_prefetch_pool = PausingPool()
        eng.clock = lambda: NOW
        eng.fetch_opening_books = lambda *a, **k: [_book('100', '100.1')]
        leg = _inst('bybit')
        res = dict(maker_leg=0, hedge_leg=1, hedge_limit_price='99')

        t1 = threading.Thread(
            target=eng._maybe_submit_hedge_shadow_prefetch,
            args=(dict(id='p1'), leg, res, dec('0.1'), 1.0),
        )
        t1.start()
        self.assertTrue(entered_submit.wait(2.0))
        # 线程 1 正卡在锁外 pool.submit 中，线程 2 重叠进入不得抛出 AttributeError，应计为 skipped_inflight。
        eng._maybe_submit_hedge_shadow_prefetch(dict(id='p2'), leg, res, dec('0.1'), 1.0)
        release_submit.set()
        t1.join(timeout=3.0)
        self.assertFalse(t1.is_alive())
        self.assertEqual(eng._ws_stale_prefetch['skipped_inflight'], 1)
        self.assertEqual(eng._ws_stale_prefetch['triggered'], 1)

    def test_12_first_prune_over_10h_forward_jump_invalidates_floors(self):
        with tempfile.TemporaryDirectory() as td:
            with Store(f'{td}/p12.db') as store:
                key = pair_key('BTC', 'gate', 'bybit')
                store.add_baseline_samples([
                    (key, int((NOW - 120) // 30), NOW - 120, '2'),
                    (key, int((NOW - 60) // 30), NOW - 60, '2'),
                    (key, int(NOW // 30), NOW, '2'),
                ], NOW, prune=False)
                self.assertIsNone(store.meta('baseline_samples_pruned_before', None))
                invalidated = []
                store.register_floor_invalidator(lambda keys: invalidated.append(keys))
                # 首次裁剪无历史水位且时钟前跳 12h 删光全部样本 -> 必须保守全局失效地板 {None}！
                removed = store.prune_expired_baseline_samples(NOW + 43200, max_rows=10, batch_size=10)
                self.assertEqual(removed, 3)
                self.assertIn(None, invalidated)

    def test_13_register_resting_passes_non_usdt_fx_upper_bound(self):
        # 复现 nu=0.99904410 < 1 时 _register_resting 必须透传 FX 上界避免误触发 bus.invalidate；FX 缺失时必须失效。
        legs = [_inst('gate', quote='USDT'), _inst('hyperliquid', quote='USDC')]
        values = {k: v['default'] for k, v in settings.SCHEMA.items()}
        values.update(max_book_age_seconds=1)
        r = dict(maker_leg=0, hedge_leg=1, quantity='0.15', maker_price='99.000',
                 hedge_limit_price='99.9800', hedge_exec_max_usd='14.9856615000')
        bk = _book('100.000', '100.010', '10', '10')
        pair = dict(
            id='p_reg_fx', base='BTC', maker_phase='RESTING', maker_cid='m1',
            instruments=[i.dump() for i in legs],
            config_at_open=dict(values=values),
            maker_reservation=r,
        )
        bus = SimpleNamespace(register_hedge=Mock(), invalidate=Mock())
        eng = engine.Engine.__new__(engine.Engine)
        eng.clock = lambda: NOW
        eng.phase3_mode = 2
        eng.ws_session = 1
        eng.ws_books = SimpleNamespace(bus=bus)
        eng.ws_markets = {legs[1].market.key: legs[1]}
        eng.opening_limits = OpeningLimits(values)
        eng._ws_snapshot = lambda *a, **k: ([bk], SimpleNamespace(epochs=[(legs[1].market.key, 1)]))
        fx_rows = [
            dict(venue='okx', base='USDC', quote='USDT', market_type='spot', symbol='USDC-USDT',
                 bid='0.9970', ask='0.9972', at=NOW, received_at=NOW),
            dict(venue='bitget', base='USDC', quote='USDT', market_type='spot', symbol='USDCUSDT',
                 bid='0.9970', ask='0.9972', at=NOW, received_at=NOW),
            dict(venue='bybit', base='USDC', quote='USDT', market_type='spot', symbol='USDCUSDT',
                 bid='0.9970', ask='0.9972', at=NOW, received_at=NOW),
        ]
        fx_band = trading_fx_band('USDC', fx_rows, NOW)
        _, _, nu_all, _ = maker._maker_fx_factors(legs, fx_band, NOW, values)
        self.assertLess(nu_all[1], dec(1))
        # 令预留上限恰等于 15 * nu_all[1]（< 15），若按默认 nu=1 折算必误拒，透传 nu_all[1] 则正常放行。
        r['hedge_exec_max_usd'] = str(dec('15') * nu_all[1])
        eng._trading_fx_band = Mock(return_value=fx_band)
        eng._register_resting(pair)
        bus.invalidate.assert_not_called()
        # FX 缺失时必须 fail-closed 触发 bus.invalidate
        eng._trading_fx_band = Mock(side_effect=ValueError('fx_missing'))
        eng._register_resting(pair)
        bus.invalidate.assert_called_once_with((legs[1].market.key,))


if __name__ == '__main__':
    unittest.main()

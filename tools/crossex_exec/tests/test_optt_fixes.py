"""OptT 专项测试：CrossEx 批量历史、双所并发、同锁版本一致读、WakeHub 补证与 P0 脱敏埋点。"""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.crossex_exec.accounts import Accounts
from tools.crossex_exec.adapters import CrossEx, Bitget
from tools.crossex_exec.background import PeriodicWorker
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.history import HistoryError, HistoryStatsCollector, collect_history_stats
from tools.crossex_exec.program_accounting import read_program_snapshot
from tools.crossex_exec.program_funding import OWNERSHIP_KEY, record_funding_ownership
from tools.crossex_exec.security import Credentials
from tools.crossex_exec.transport import AdmitWaitCollector, Transport, collect_admit_wait
from round15_simulator import ProgramWorld
from test_exec import intent, setUpModule, tearDownModule


def _gate_account():
    return dict(
        user_id='secret-user-123',
        position_mode='DUAL',
        account_mode='CROSS_EXCHANGE',
        margin_balance='500',
        maintenance_margin='0',
        maintenance_margin_rate='0',
        assets=[dict(coin='USDT', exchange_type='BINANCE', equity='500', liability='0')],
    )


def _bg_account():
    return dict(
        effEquity='300',
        usdtEquity='300',
        mmr='0',
        assets=[dict(coin='USDT', equity='300', debt='0')],
    )


def _bg_settings():
    return dict(accountMode='unified', holdMode='hedge_mode', assetMode='multi_assets', symbolConfigList=[])


class OptTAccountsConcurrencyTests(unittest.TestCase):
    def test_crossex_bulk_position_history_equivalence_and_single_contract_compat(self):
        own_a = 'BINANCE_FUTURE_BTC_USDT'
        own_b = 'BYBIT_FUTURE_ETH_USDT'
        ext_sym = 'OKX_FUTURE_DOGE_USDT'
        calls = []

        def cross_req(method, path, params, **kwargs):
            calls.append((path, dict(params)))
            if path.endswith('account_book'):
                self.assertEqual(params['statement_type'], 'FUNDING_FEE')
                return [
                    dict(id='f1', symbol=own_a, statement_type='FUNDING_FEE', change='-0.1', coin='USDT', create_time='1000'),
                    dict(id='f2', symbol=ext_sym, statement_type='FUNDING_FEE', change='-9.9', coin='USDT', create_time='1000'),
                    dict(id='f3', symbol=own_b, statement_type='FUNDING_FEE', change='0.2', coin='USDT', create_time='1500'),
                ]
            self.assertTrue(path.endswith('history_positions'))
            if 'symbol' in params:
                sym = params['symbol']
                if sym == own_a:
                    return [dict(position_id='p1', symbol=own_a, update_time='1200', closed_type='FULL', realized_pnl='0')]
                if sym == own_b:
                    return [dict(position_id='p2', symbol=own_b, update_time='1600', closed_type='FULL', realized_pnl='0')]
                return []
            # 多合约批量模式：构造 3 页，其中第 2 页全为外部合约（1000 行）
            page = params['page']
            if page == 1:
                batch = [dict(position_id='p1', symbol=own_a, update_time='1200', closed_type='FULL', realized_pnl='0')]
                batch.extend(dict(position_id=f'ext-1-{i}', symbol=ext_sym, update_time='1201', closed_type='FULL', realized_pnl='0') for i in range(999))
                return batch
            if page == 2:
                return [dict(position_id=f'ext-2-{i}', symbol=ext_sym, update_time='1202', closed_type='FULL', realized_pnl='0') for i in range(1000)]
            if page == 3:
                return [
                    dict(position_id='p2', symbol=own_b, update_time='1600', closed_type='FULL', realized_pnl='0'),
                    dict(position_id='ext-3-0', symbol=ext_sym, update_time='1601', closed_type='FULL', realized_pnl='0'),
                ]
            return []

        cross_http, bg_http = Mock(), Mock()
        cross_http.request.side_effect = cross_req
        accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
        self.addCleanup(accounts.close)

        # 分别执行两个单合约逐合约查询，验证保留 symbol 参数并合并作为等价性对照基准
        single_a = accounts.program_activity({('crossex', own_a)}, 1000, 2000)
        pos_calls_a = [p for path, p in calls if path.endswith('history_positions')]
        self.assertEqual(len(pos_calls_a), 1)
        self.assertEqual(pos_calls_a[0]['symbol'], own_a)

        calls.clear()
        single_b = accounts.program_activity({('crossex', own_b)}, 1000, 2000)
        pos_calls_b = [p for path, p in calls if path.endswith('history_positions')]
        self.assertEqual(len(pos_calls_b), 1)
        self.assertEqual(pos_calls_b[0]['symbol'], own_b)

        expected_pos = sorted(
            single_a['crossex_position_history'] + single_b['crossex_position_history'],
            key=lambda r: r['position_id'],
        )
        expected_book = sorted(
            single_a['crossex_book'] + single_b['crossex_book'],
            key=lambda r: r['id'],
        )

        # 多合约批量读取：不含 symbol 参数，翻完 3 页并精确过滤本地合约，与两次单合约合并完整行完全等价
        calls.clear()
        stats = HistoryStatsCollector()
        with collect_history_stats(stats):
            bulk = accounts.program_activity({('crossex', own_a), ('crossex', own_b)}, 1000, 2000)
        pos_calls_bulk = [p for path, p in calls if path.endswith('history_positions')]
        self.assertEqual([p['page'] for p in pos_calls_bulk], [1, 2, 3])
        self.assertTrue(all('symbol' not in p for p in pos_calls_bulk))
        self.assertEqual(sorted(bulk['crossex_position_history'], key=lambda r: r['position_id']), expected_pos)
        self.assertEqual(sorted(bulk['crossex_book'], key=lambda r: r['id']), expected_book)

        snap = stats.snapshot()
        self.assertEqual(snap['filtered_rows']['crossex_position_history'], 2)
        pos_stat = next(r for r in snap['reads'] if r['endpoint'].endswith('history_positions'))
        self.assertFalse(pos_stat['symbol_filtered'])
        self.assertEqual(pos_stat['raw_pages'], 3)
        self.assertEqual(pos_stat['raw_rows'], 2002)

    def test_symbol_validation_rejects_missing_whitespace_non_str_on_single_bulk_page2_and_bitget(self):
        own_a, own_b = 'BINANCE_FUTURE_BTC_USDT', 'BYBIT_FUTURE_ETH_USDT'
        bad_symbols = (
            dict(position_id='p-bad', update_time='1200', closed_type='FULL'),
            dict(position_id='p-bad', symbol=None, update_time='1200', closed_type='FULL'),
            dict(position_id='p-bad', symbol='', update_time='1200', closed_type='FULL'),
            dict(position_id='p-bad', symbol='   ', update_time='1200', closed_type='FULL'),
            dict(position_id='p-bad', symbol=' ' + own_a, update_time='1200', closed_type='FULL'),
            dict(position_id='p-bad', symbol=own_a + ' ', update_time='1200', closed_type='FULL'),
            dict(position_id='p-bad', symbol=123, update_time='1200', closed_type='FULL'),
        )
        # 1) CrossEx 单合约与批量（把坏行放到第 2 页）均必须拒绝，绝不修剪匹配或静默丢弃
        for bad_row in bad_symbols:
            with self.subTest(mode='crossex_single', bad_row=bad_row):
                cross_http, bg_http = Mock(), Mock()
                cross_http.request.side_effect = lambda m, p, params, **kw: (
                    [] if p.endswith('account_book') else [bad_row]
                )
                accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
                self.addCleanup(accounts.close)
                with self.assertRaises(HistoryError) as ctx:
                    accounts.program_activity({('crossex', own_a)}, 1000, 2000)
                self.assertEqual(ctx.exception.diagnostic['condition'], 'row_symbol_missing')

            with self.subTest(mode='crossex_bulk_page2', bad_row=bad_row):
                cross_http, bg_http = Mock(), Mock()
                def page2_bad(method, path, params, **kwargs):
                    if path.endswith('account_book'):
                        return []
                    if params['page'] == 1:
                        return [dict(position_id=f'ok-{i}', symbol=own_a, update_time='1200', closed_type='FULL') for i in range(1000)]
                    return [bad_row]
                cross_http.request.side_effect = page2_bad
                accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
                self.addCleanup(accounts.close)
                with self.assertRaises(HistoryError) as ctx:
                    accounts.program_activity({('crossex', own_a), ('crossex', own_b)}, 1000, 2000)
                self.assertEqual(ctx.exception.diagnostic['condition'], 'row_symbol_missing')

        # 2) Bitget 逐合约同样拒绝纯空白、首尾空白及缺失 symbol
        for bad_bg in (
            dict(positionId='bg-bad', updatedTime='1500'),
            dict(positionId='bg-bad', symbol='   ', updatedTime='1500'),
            dict(positionId='bg-bad', symbol=' BTCUSDT', updatedTime='1500'),
            dict(positionId='bg-bad', symbol='BTCUSDT ', updatedTime='1500'),
            dict(positionId='bg-bad', symbol=456, updatedTime='1500'),
        ):
            with self.subTest(mode='bitget', bad_bg=bad_bg):
                cross_http, bg_http = Mock(), Mock()
                bg_http.request.side_effect = lambda m, p, params, **kw: (
                    dict(list=[], cursor=None) if p.endswith('financial-records')
                    else dict(list=[bad_bg], cursor='')
                )
                accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
                self.addCleanup(accounts.close)
                with self.assertRaises(HistoryError) as ctx:
                    accounts.program_activity({('bitget', 'BTCUSDT')}, 1000, 2000)
                self.assertEqual(ctx.exception.diagnostic['condition'], 'row_symbol_missing')

        # 3) 跨页重复 position_id 必须 fail-closed 拒绝
        cross_http, bg_http = Mock(), Mock()
        def dup_req(method, path, params, **kwargs):
            if path.endswith('account_book'):
                return []
            if params['page'] == 1:
                return [dict(position_id='dup-1', symbol=own_a, update_time='1200', closed_type='FULL')] + [
                    dict(position_id=f'u-{i}', symbol=own_b, update_time='1200', closed_type='FULL') for i in range(999)
                ]
            return [dict(position_id='dup-1', symbol=own_a, update_time='1200', closed_type='FULL')]
        cross_http.request.side_effect = dup_req
        accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
        self.addCleanup(accounts.close)
        with self.assertRaises(HistoryError) as ctx:
            accounts.program_activity({('crossex', own_a), ('crossex', own_b)}, 1000, 2000)
        self.assertEqual(ctx.exception.diagnostic['condition'], 'duplicate_id')

    def test_bitget_keeps_per_symbol_for_multi_contract(self):
        symbols = {'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'ZECUSDT'}
        pos_symbols = []

        def bg_req(method, path, params, **kwargs):
            if path.endswith('financial-records'):
                return dict(list=[], cursor=None)
            self.assertTrue(path.endswith('history-position'))
            self.assertIn('symbol', params)
            pos_symbols.append(params['symbol'])
            return dict(list=[dict(positionId='bg-' + params['symbol'], symbol=params['symbol'], updatedTime='1500')], cursor='')

        cross_http, bg_http = Mock(), Mock()
        bg_http.request.side_effect = bg_req
        accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
        self.addCleanup(accounts.close)

        res = accounts.program_activity({('bitget', s) for s in symbols}, 1000, 2000)
        self.assertEqual(pos_symbols, sorted(symbols))
        self.assertEqual(len(res['bitget_position_history']), 4)

    def test_dual_venue_concurrency_partial_evidence_all_stages_and_error_priority(self):
        # 1) 有界双向屏障硬证明 _snapshot（两阶段）与 program_activity 均真实并发重叠（不依赖易抖动的耗时阈值）
        cross_http, bg_http = Mock(), Mock()
        acct_barrier = threading.Barrier(2, timeout=2.0)
        pos_barrier = threading.Barrier(2, timeout=2.0)
        hist_barrier = threading.Barrier(2, timeout=2.0)

        def cross_conc(method, path, params=None, **kwargs):
            if path.endswith('/accounts'):
                acct_barrier.wait()
                return _gate_account()
            if path.endswith('/positions'):
                pos_barrier.wait()
                return []
            if path.endswith('account_book'):
                hist_barrier.wait()
                return []
            return []

        def bg_conc(method, path, params=None, **kwargs):
            if path.endswith('/assets'):
                acct_barrier.wait()
                return _bg_account()
            if path.endswith('/settings'):
                return _bg_settings()
            if path.endswith('current-position'):
                pos_barrier.wait()
                return dict(list=[])
            if path.endswith('financial-records') and params.get('type', '').endswith('_IN'):
                hist_barrier.wait()
            return dict(list=[], cursor=None)

        cross_http.request.side_effect = cross_conc
        bg_http.request.side_effect = bg_conc
        accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
        self.addCleanup(accounts.close)

        snap = accounts.snapshot()
        self.assertIn('equity_by_venue', snap)
        act = accounts.program_activity({('crossex', 'BINANCE_FUTURE_BTC_USDT'), ('bitget', 'BTCUSDT')}, 1000, 2000)
        self.assertTrue(act['complete'])

        # 2) 阶段 1 Bitget 账户失败：保留 CrossEx raw_accounts，且绝不触发 positions 阶段
        pos_called = []
        cross_http.request.side_effect = lambda m, p, params=None, **kw: (
            _gate_account() if p.endswith('/accounts') else pos_called.append(p) or []
        )
        bg_http.request.side_effect = RuntimeError('bitget_acct_down')
        with self.assertRaises(RuntimeError) as ctx:
            accounts.snapshot()
        self.assertEqual(str(ctx.exception), 'bitget_acct_down')
        self.assertIn('crossex', ctx.exception.account_snapshot['raw_accounts'])
        self.assertNotIn('bitget', ctx.exception.account_snapshot['raw_accounts'])
        self.assertEqual(pos_called, [])

        # 3) 阶段 1 CrossEx 账户失败：保留 Bitget raw_accounts
        cross_http.request.side_effect = RuntimeError('gate_acct_down')
        bg_http.request.side_effect = lambda m, p, params=None, **kw: (
            _bg_account() if p.endswith('/assets') else _bg_settings()
        )
        with self.assertRaises(RuntimeError) as ctx:
            accounts.snapshot()
        self.assertEqual(str(ctx.exception), 'gate_acct_down')
        self.assertIn('bitget', ctx.exception.account_snapshot['raw_accounts'])
        self.assertNotIn('crossex', ctx.exception.account_snapshot['raw_accounts'])

        # 4) 阶段 1 Bitget settings 失败：双侧 raw_accounts 均保留，且不触发 positions 阶段
        pos_called.clear()
        cross_http.request.side_effect = lambda m, p, params=None, **kw: (
            _gate_account() if p.endswith('/accounts') else pos_called.append(p) or []
        )
        bg_http.request.side_effect = lambda m, p, params=None, **kw: (
            _bg_account() if p.endswith('/assets') else (_ for _ in ()).throw(ValueError('bitget_account_mode_mismatch'))
        )
        with self.assertRaises(ValueError) as ctx:
            accounts.snapshot()
        self.assertEqual(str(ctx.exception), 'bitget_account_mode_mismatch')
        self.assertEqual(set(ctx.exception.account_snapshot['raw_accounts'].keys()), {'crossex', 'bitget'})
        self.assertEqual(pos_called, [])

        # 5) 阶段 2 单侧 positions 失败（分别覆盖 CrossEx 失败与 Bitget 失败）：保留双侧 raw_accounts 与存活侧 raw_positions
        cx_row = dict(symbol='BINANCE_FUTURE_BTC_USDT', position_side='LONG', position_qty='1', mark_price='10', upnl='0', margin_mode='CROSS')
        bg_row = dict(symbol='BTCUSDT', posSide='long', total='1', markPrice='10', unrealisedPnl='0', marginMode='crossed')
        # 5a) Bitget positions 失败
        cross_http.request.side_effect = lambda m, p, params=None, **kw: (
            _gate_account() if p.endswith('/accounts') else [cx_row]
        )
        bg_http.request.side_effect = lambda m, p, params=None, **kw: (
            _bg_account() if p.endswith('/assets')
            else _bg_settings() if p.endswith('/settings')
            else (_ for _ in ()).throw(RuntimeError('bg_pos_down'))
        )
        with self.assertRaises(RuntimeError) as ctx:
            accounts.snapshot()
        self.assertEqual(str(ctx.exception), 'bg_pos_down')
        self.assertEqual(ctx.exception.account_snapshot['raw_positions']['crossex'], [cx_row])
        self.assertNotIn('bitget', ctx.exception.account_snapshot['raw_positions'])

        # 5b) CrossEx positions 失败
        cross_http.request.side_effect = lambda m, p, params=None, **kw: (
            _gate_account() if p.endswith('/accounts') else (_ for _ in ()).throw(RuntimeError('cx_pos_down'))
        )
        bg_http.request.side_effect = lambda m, p, params=None, **kw: (
            _bg_account() if p.endswith('/assets')
            else _bg_settings() if p.endswith('/settings')
            else dict(list=[bg_row])
        )
        with self.assertRaises(RuntimeError) as ctx:
            accounts.snapshot()
        self.assertEqual(str(ctx.exception), 'cx_pos_down')
        self.assertEqual(ctx.exception.account_snapshot['raw_positions']['bitget'], [bg_row])
        self.assertNotIn('crossex', ctx.exception.account_snapshot['raw_positions'])

        # 6) 双侧均失败时优先抛 CrossEx 异常，且必须排空 Bitget 工作线程后才返回
        bg_done = threading.Event()
        def cross_fail(*a, **kw):
            raise ValueError('gate_boom')
        def bg_slow_fail(*a, **kw):
            time.sleep(0.08)
            bg_done.set()
            raise RuntimeError('bg_boom')
        cross_http.request.side_effect = cross_fail
        bg_http.request.side_effect = bg_slow_fail
        with self.assertRaises(ValueError) as ctx:
            accounts.snapshot()
        self.assertEqual(str(ctx.exception), 'gate_boom')
        self.assertTrue(bg_done.is_set(), 'Bitget worker must be drained before raising CrossEx error')

    def test_shutdown_parallel_drain_blocked_worker_and_closed_accounts_rejects_new_reads(self):
        # 1) PeriodicWorker.close 排空正在执行的 0.25s 任务
        started = threading.Event()
        finished = threading.Event()
        def slow_fn():
            started.set()
            time.sleep(0.25)
            finished.set()
        worker = PeriodicWorker(slow_fn, 60, 'test-drain')
        self.assertTrue(started.wait(2.0))
        self.assertTrue(worker.close(timeout=5.0))
        self.assertTrue(finished.is_set())
        self.assertFalse(worker.thread.is_alive())

        # 2) Engine.close() 正常关闭：并行通知所有 worker 停止并排空，随后关闭 Accounts 池且拒绝后续读取（绝不同步回退）
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = ProgramWorld(path=Path(tmp.name) / 'close.db')
        self.addCleanup(w.close)
        cross_http, bg_http = Mock(), Mock()
        cross_http.request.side_effect = lambda m, p, params=None, **kw: _gate_account() if p.endswith('/accounts') else []
        bg_http.request.side_effect = lambda m, p, params=None, **kw: (
            _bg_account() if p.endswith('/assets')
            else _bg_settings() if p.endswith('/settings')
            else dict(list=[])
        )
        real_accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
        w.engine.accounts = real_accounts
        real_accounts.snapshot()
        self.assertIsNotNone(real_accounts._dual_pool)

        # 并行停机验证：列表赋值后再放行两个 worker，各自在退出前检查这两个确定 worker 的 stopped 事件
        w1_go, w2_go = threading.Event(), threading.Event()
        workers_assigned = threading.Event()
        saw_both_stopped = []
        worker_refs = []
        def make_worker_fn(own_flag):
            def fn():
                workers_assigned.wait(2.0)
                own_flag.set()
                w1_ref, w2_ref = worker_refs
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if w1_ref.stopped.is_set() and w2_ref.stopped.is_set():
                        saw_both_stopped.append(True)
                        return
                    time.sleep(0.01)
                saw_both_stopped.append(False)
            return fn
        w1 = PeriodicWorker(make_worker_fn(w1_go), 60, 'test-w1')
        w2 = PeriodicWorker(make_worker_fn(w2_go), 60, 'test-w2')
        worker_refs.extend((w1, w2))
        w.engine.workers = [w1, w2]
        workers_assigned.set()
        self.assertTrue(w1_go.wait(2.0) and w2_go.wait(2.0))
        self.assertTrue(w.engine.close(worker_timeout=5.0))
        self.assertEqual(saw_both_stopped, [True, True])
        self.assertTrue(w.engine.close_complete)
        self.assertIsNone(real_accounts._dual_pool)
        self.assertTrue(all(not wk.thread.is_alive() for wk in w.engine.workers))

        # 关闭后再次发起账户读取必须直接拒绝（accounts_closed），绝不发起新 HTTP 请求
        cross_http.request.reset_mock()
        bg_http.request.reset_mock()
        with self.assertRaisesRegex(RuntimeError, 'accounts_closed'):
            real_accounts.snapshot()
        with self.assertRaisesRegex(RuntimeError, 'accounts_closed'):
            real_accounts.program_activity({('crossex', 'BINANCE_FUTURE_BTC_USDT')}, 1000, 2000)
        cross_http.request.assert_not_called()
        bg_http.request.assert_not_called()

        # 3) 在途请求中断场景：Bitget account() 正在阻塞时调用 Engine.close(worker_timeout=0.05)，
        #    close 显式返回 False；随后放行 account()，settings() 与 positions() 绝不得被调用
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        w2 = ProgramWorld(path=Path(tmp2.name) / 'hung.db')
        self.addCleanup(w2.close)
        in_bg_account = threading.Event()
        unblock_bg_account = threading.Event()
        after_close_calls = []

        def c2_req(method, path, params=None, **kw):
            if path.endswith('/accounts'):
                return _gate_account()
            after_close_calls.append(('crossex', path))
            return []

        def b2_req(method, path, params=None, **kw):
            if path.endswith('/assets'):
                in_bg_account.set()
                unblock_bg_account.wait(5.0)
                return _bg_account()
            after_close_calls.append(('bitget', path))
            return _bg_settings() if path.endswith('/settings') else dict(list=[])

        c2, b2 = Mock(), Mock()
        c2.request.side_effect = c2_req
        b2.request.side_effect = b2_req
        acct2 = Accounts(CrossEx(c2), Bitget(b2), risk_confirmed=True)
        w2.engine.accounts = acct2

        snap_errors = []
        def inflight_snapshot_worker():
            try:
                acct2.snapshot()
            except Exception as exc:
                snap_errors.append(exc)

        w2.engine.workers = [PeriodicWorker(inflight_snapshot_worker, 60, 'test-inflight')]
        self.assertTrue(in_bg_account.wait(2.0))
        closed_ok = w2.engine.close(worker_timeout=0.05)
        self.assertFalse(closed_ok)
        self.assertFalse(w2.engine.close_complete)
        unblock_bg_account.set()
        w2.engine.workers[0].thread.join(timeout=2.0)
        self.assertFalse(w2.engine.workers[0].thread.is_alive())
        self.assertEqual(len(snap_errors), 1)
        self.assertIsInstance(snap_errors[0], RuntimeError)
        self.assertEqual(str(snap_errors[0]), 'accounts_closed')
        self.assertEqual(after_close_calls, [])

        # 4) 历史分页在途停机场景：卡住 CrossEx 历史第 1 页（返回满页 1000 行）后调用 Engine.close，
        #    放行第 1 页后，第 2 页绝不得发起 HTTP 请求
        tmp3 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp3.cleanup)
        w3 = ProgramWorld(path=Path(tmp3.name) / 'hung_hist.db')
        self.addCleanup(w3.close)
        in_page1 = threading.Event()
        unblock_page1 = threading.Event()
        pages_requested = []

        def c3_hist(method, path, params=None, **kw):
            if path.endswith('account_book'):
                return []
            page = params['page']
            pages_requested.append(page)
            if page == 1:
                in_page1.set()
                unblock_page1.wait(5.0)
                return [
                    dict(position_id=f'p-{i}', symbol='BINANCE_FUTURE_BTC_USDT', update_time='1200', closed_type='FULL')
                    for i in range(1000)
                ]
            return []

        c3, b3 = Mock(), Mock()
        c3.request.side_effect = c3_hist
        acct3 = Accounts(CrossEx(c3), Bitget(b3), risk_confirmed=True)
        w3.engine.accounts = acct3
        hist_errors = []
        def inflight_hist_worker():
            try:
                acct3.program_activity(
                    {('crossex', 'BINANCE_FUTURE_BTC_USDT'), ('crossex', 'BYBIT_FUTURE_ETH_USDT')}, 1000, 2000
                )
            except Exception as exc:
                hist_errors.append(exc)

        w3.engine.workers = [PeriodicWorker(inflight_hist_worker, 60, 'test-inflight-hist')]
        self.assertTrue(in_page1.wait(2.0))
        self.assertFalse(w3.engine.close(worker_timeout=0.05))
        unblock_page1.set()
        w3.engine.workers[0].thread.join(timeout=2.0)
        self.assertFalse(w3.engine.workers[0].thread.is_alive())
        self.assertEqual(pages_requested, [1])
        self.assertEqual(len(hist_errors), 1)
        self.assertIsInstance(hist_errors[0], RuntimeError)
        self.assertEqual(str(hist_errors[0]), 'accounts_closed')


class OptTPreGroupingAndRiskTests(unittest.TestCase):
    def test_funding_ownership_pregrouping_matches_multi_contract_orders(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = ProgramWorld(path=Path(tmp.name) / 'pg.db')
        self.addCleanup(w.close)
        symbols_cx = [f'BINANCE_FUTURE_COIN{i}_USDT' for i in range(8)]
        symbols_bg = [f'COIN{i}USDT' for i in range(4)]
        for i, sym in enumerate(symbols_cx):
            o = dict(intent(), cid=f'cx-{i}', pair_id=f'p-cx-{i}', leg=0,
                     state='TERMINAL', filled='0' if i < 5 else '2', fee='0', created_at=w.now - 10)
            o['instrument'] = dict(o['instrument'], symbol=sym)
            w.store.save_order(o)
        for i, sym in enumerate(symbols_bg):
            o = dict(intent(), cid=f'bg-{i}', pair_id=f'p-bg-{i}', leg=1,
                     state='TERMINAL', filled='0' if i < 2 else '3', fee='0', created_at=w.now - 10)
            o['instrument'] = dict(o['instrument'], symbol=sym,
                                   market=dict(o['instrument']['market'], exchange='bitget', raw_symbol=sym, key=f'bitget:future:{sym}'))
            w.store.save_order(o)

        snap = w.accounts.snapshot()
        snap['raw_positions']['crossex'] = [
            dict(symbol=symbols_cx[5], position_side='LONG', position_qty='3', margin_mode='CROSS'),
            dict(symbol=symbols_cx[6], position_side='LONG', position_qty='2', margin_mode='CROSS'),
        ]
        snap['raw_positions']['bitget'] = [
            dict(symbol=symbols_bg[2], posSide='long', total='3', marginMode='crossed'),
        ]
        snap['positions'][f'crossex|{symbols_cx[5]}|long'] = '3'
        snap['positions'][f'crossex|{symbols_cx[6]}|long'] = '2'
        snap['positions'][f'bitget|{symbols_bg[2]}|long'] = '3'
        orders = list(w.store.iter_orders(exclude_states=('SHADOW', 'UNSENT')))
        record_funding_ownership(w.store, snap, w.now, orders)
        state = w.store.meta(OWNERSHIP_KEY)
        c5 = state['contracts'][f'crossex|{symbols_cx[5]}']
        self.assertTrue(c5['intervals'], 'mixed contract must open an interval')
        c6 = state['contracts'][f'crossex|{symbols_cx[6]}']
        self.assertEqual(c6['intervals'], [])
        c0 = state['contracts'][f'crossex|{symbols_cx[0]}']
        self.assertTrue(c0['flat_periods'])

    def test_check_new_risk_blocks_real_publisher_until_proof_done_and_releases_before_flatten(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = ProgramWorld(path=Path(tmp.name) / 'race.db')
        self.addCleanup(w.close)
        w.advance()
        engine = w.engine
        values = engine.risk_settings()
        ver_n = engine.account_cache.version
        # 预准备 N+1 快照，在真实 refresh_accounts 路径中发布，不绕过任何锁
        w.now += 1
        next_snap = engine.read_account_snapshot()

        pub_ready_to_commit = threading.Event()
        release_pub_read = threading.Event()
        pub_finished = threading.Event()
        pub_errors = []
        events_order = []
        orig_check_eq = engine.limits.check_equity
        orig_publish = engine.account_cache.publish

        def staged_read():
            # refresh_accounts 已拿完 seq 并完成读数，停在 publish 锁门前
            pub_ready_to_commit.set()
            self.assertTrue(release_pub_read.wait(2.0))
            return next_snap

        main_thread = threading.current_thread()

        lock_held_during_check = []

        def hooked_check_eq(snapshot, **kwargs):
            # 在 check_equity 内部用另一线程非阻塞探测 store.lock，硬证明互斥锁已被持有
            if threading.current_thread() is main_thread:
                got = []
                def probe_lock():
                    if engine.store.lock.acquire(blocking=False):
                        got.append(True)
                        engine.store.lock.release()
                    else:
                        got.append(False)
                pt = threading.Thread(target=probe_lock)
                pt.start()
                pt.join(timeout=1.0)
                lock_held_during_check.append(got == [False])
                release_pub_read.set()
                self.assertEqual(engine.account_cache.version, ver_n)
            return orig_check_eq(snapshot, **kwargs)

        def hooked_publish(value, at=None, **kwargs):
            res = orig_publish(value, at, **kwargs)
            events_order.append(('published', engine.account_cache.version))
            return res

        def real_publisher():
            try:
                with patch.object(engine, 'read_account_snapshot', side_effect=staged_read):
                    engine.refresh_accounts()
                pub_finished.set()
            except BaseException as exc:
                pub_errors.append(exc)

        from tools.crossex_exec import engine as engine_mod
        orig_require_proof = engine_mod.require_program_proof

        def hooked_require_proof(store, snapshot, now):
            res = orig_require_proof(store, snapshot, now)
            events_order.append(('proof_verified', snapshot['snapshot_version']))
            return res

        t = threading.Thread(target=real_publisher, daemon=True)
        t.start()
        self.assertTrue(pub_ready_to_commit.wait(2.0))
        with patch.object(engine.limits, 'check_equity', side_effect=hooked_check_eq), \
             patch.object(engine.account_cache, 'publish', side_effect=hooked_publish), \
             patch.object(engine_mod, 'require_program_proof', side_effect=hooked_require_proof):
            checked_snap = engine.check_new_risk(values)
            t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(pub_errors, [])
        self.assertTrue(pub_finished.is_set())
        # 版本 N 的 require_program_proof 在 store.lock 内严格先于 N+1 发布完成，且锁互斥成立
        self.assertEqual(lock_held_during_check, [True])
        self.assertEqual(checked_snap['snapshot_version'], ver_n)
        self.assertEqual(engine.account_cache.version, ver_n + 1)
        self.assertEqual(events_order, [('proof_verified', ver_n), ('published', ver_n + 1)])

        # 补证后验证权益击穿时 flatten_all 必须在释放 store.lock 之后调用
        engine.reconcile_if_refresh_pending()
        lock_free_in_flatten = []
        def check_lock_free(reason):
            got = []
            def probe():
                if engine.store.lock.acquire(blocking=False):
                    got.append(True)
                    engine.store.lock.release()
                else:
                    got.append(False)
            pt = threading.Thread(target=probe)
            pt.start()
            pt.join(timeout=1.0)
            lock_free_in_flatten.append(got == [True])

        with patch.object(engine.limits, 'check_equity', return_value=True), \
             patch.object(engine, 'flatten_all', side_effect=check_lock_free):
            with self.assertRaises(ValueError) as ctx:
                engine.check_new_risk(values)
            self.assertEqual(str(ctx.exception), 'account_equity_halt')
        self.assertEqual(lock_free_in_flatten, [True])

        # 坏 journal 仍按非 refresh_pending 拒绝
        proof = engine.store.meta('external_income')
        engine.store.set_meta('external_income', dict(proof, program_journal='corrupted'))
        with self.assertRaises(ValueError) as ctx:
            engine.check_new_risk(values)
        self.assertEqual(str(ctx.exception), 'external_income_unverifiable')
        self.assertFalse(getattr(ctx.exception, 'refresh_pending', True))


class OptTWakeHubAndTelemetryTests(unittest.TestCase):
    def test_wakehub_first_post_wake_dispatch_sees_certified_new_version(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = ProgramWorld(path=Path(tmp.name) / 'wake.db')
        self.addCleanup(w.close)
        w.advance()
        engine = w.engine

        # 1) 裸 refresh_accounts() 必须继续保持 external_refresh_pending（守住第 25 轮契约）
        w.now += 1
        engine.refresh_accounts()
        self.assertEqual(engine.store.meta('external_income')['reason'], 'external_refresh_pending')
        engine.reconcile_if_refresh_pending()
        self.assertTrue(engine.store.meta('external_income')['verified'])

        # 2) Phase3Coordinator 通过 WakeHub 接收 account_refresh：记录唤醒后的每次 dispatch，
        #    断言第一次 dispatch 就已看到新版本被认证，并设独立循环上限防挂死
        transports = (SimpleNamespace(keepalive=False), SimpleNamespace(keepalive=False))
        coord = Phase3Coordinator(engine, w.store, {}, transports)
        self.addCleanup(coord.stop)
        coord.ws = SimpleNamespace(
            bus=SimpleNamespace(take_maker_urgent=lambda: False, pop=lambda: None),
            request_stop=lambda: None,
            stop=lambda: None,
        )

        old_version = engine.account_cache.version
        mono_val = [100.0]
        loop_ready = threading.Event()
        wake_received = [False]
        post_wake_dispatches = []
        iterations = [0]
        stop_flag = [False]

        orig_wait = coord.hub.wait_next
        wait_calls = [0]
        def traced_wait(last_seq, timeout=None):
            wait_calls[0] += 1
            if wait_calls[0] == 1:
                mono_val[0] = 100.01  # 远小于 next_tick=100.1，下一轮 tick_due 必为 False
                loop_ready.set()
                new_seq, kinds = orig_wait(last_seq, 2.0)
                if 'account_refresh' in kinds:
                    wake_received[0] = True
                return new_seq, kinds
            return orig_wait(last_seq, 0.01)

        def wrapped_dispatch():
            iterations[0] += 1
            if wake_received[0]:
                inc = engine.store.meta('external_income') or {}
                post_wake_dispatches.append((inc.get('verified'), inc.get('snapshot_version'), engine.account_cache.version))
                stop_flag[0] = True
            if iterations[0] >= 10:
                stop_flag[0] = True
            return False

        def trigger_refresh():
            self.assertTrue(loop_ready.wait(2.0))
            w.now += 1
            engine.refresh_accounts()

        bg = threading.Thread(target=trigger_refresh, daemon=True)
        bg.start()
        with patch.object(coord, 'refresh', lambda: None), \
             patch.object(coord, 'dispatch', side_effect=wrapped_dispatch), \
             patch.object(coord.hub, 'wait_next', side_effect=traced_wait), \
             patch.object(engine, 'tick', lambda: None), \
             patch.object(engine, 'step_maker', lambda **kw: False), \
             patch.object(engine, 'step_watch', lambda: False), \
             patch('tools.crossex_exec.__main__.consume_triggers', lambda *a, **kw: None), \
             patch('tools.crossex_exec.__main__.time.monotonic', side_effect=lambda: mono_val[0]):
            coord.run(Mock(), False, lambda: stop_flag[0])
        bg.join(timeout=2.0)
        self.assertFalse(bg.is_alive())

        # 第一次唤醒后的 dispatch 就已看到新版本认证完成（绝不是先 dispatch 后补证）
        self.assertEqual(len(post_wake_dispatches), 1)
        self.assertEqual(post_wake_dispatches[0], (True, old_version + 1, old_version + 1))
        metrics = engine.account_refresh_metrics()
        self.assertIn('publish_to_certify_ms', metrics)
        self.assertGreaterEqual(metrics['publish_to_certify_ms']['count'], 1)

    def test_p0_end_to_end_dual_thread_telemetry_strict_allowlist_and_fault_isolation(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = ProgramWorld(path=Path(tmp.name) / 'tel.db')
        self.addCleanup(w.close)
        w.advance(); w.open(); w.advance()
        engine = w.engine

        # 确认 account_refresh 原 schema 未被改动
        first_ar = w.store.meta('account_refresh')
        self.assertEqual(set(first_ar.keys()), {'captured_at', 'completed_at', 'age_seconds', 'fresh'})

        # 1) 端到端跨线程透传：使用真实 Accounts + Transport.admit 验证 Bitget 工作线程采集到的
        #    HistoryStatsCollector（USER_IN / USER_OUT 分离）与 AdmitWaitCollector 均汇总进 account_refresh_timing
        gate_tr = Transport('gate', Credentials('SECRET_KEY_CANARY', 'SECRET_VAL_CANARY'), live=False)
        bg_tr = Transport('bitget', Credentials('BG_KEY_CANARY', 'BG_SEC_CANARY', 'BG_PASS_CANARY'), live=False)
        own_cx = w.instruments[0].symbol
        own_bg = w.instruments[1].symbol

        def gate_req(method, path, params=None, group='account', **kwargs):
            gate_tr.admit(group)
            with gate_tr.lock:
                gate_tr.inflight[group] -= 1
            if path.endswith('/accounts'):
                return _gate_account()
            if path.endswith('/positions'):
                return []
            if path.endswith('account_book'):
                return [dict(id='secret_bill_cx_1', symbol=own_cx, statement_type='FUNDING_FEE',
                             change='0', coin='USDT', create_time=str(int(w.now * 1000)))]
            return []

        def bg_req(method, path, params=None, group='account', **kwargs):
            bg_tr.admit(group)
            with bg_tr.lock:
                bg_tr.inflight[group] -= 1
            if path.endswith('/assets'):
                return _bg_account()
            if path.endswith('/settings'):
                return _bg_settings()
            if path.endswith('current-position'):
                return dict(list=[])
            if path.endswith('financial-records'):
                return dict(list=[], cursor=None)
            return dict(list=[], cursor=None)

        cross_http = SimpleNamespace(request=gate_req)
        bg_http = SimpleNamespace(request=bg_req)
        real_accounts = Accounts(CrossEx(cross_http), Bitget(bg_http), risk_confirmed=True)
        self.addCleanup(real_accounts.close)

        w.now += 1
        with patch.object(engine, 'accounts', real_accounts):
            engine.refresh_accounts()
        timing = w.store.meta('account_refresh_timing')
        self.assertIsNotNone(timing)
        self.assertEqual(timing['outcome'], 'ok')
        for key in ('refresh_seq', 'snapshot_version', 'contracts_count', 'earliest_from_ms',
                    'first_snapshot_ms', 'first_ownership_ms', 'history_ms', 'second_snapshot_ms',
                    'second_ownership_ms', 'read_ms', 'publish_ms', 'total_ms',
                    'window_days', 'days_remaining_to_90d', 'history', 'admit_wait_ms'):
            self.assertIn(key, timing, f'missing timing key: {key}')
        self.assertIn('gate:account', timing['admit_wait_ms'])
        self.assertIn('bitget:account', timing['admit_wait_ms'])
        bg_kinds = {
            row['filter_kind'] for row in timing['history']['endpoints']
            if row['route'] == 'bitget' and row['endpoint'] == '/api/v3/account/financial-records'
        }
        self.assertEqual(bg_kinds, {'CONTRACT_MAIN_SETTLE_FEE_USER_IN', 'CONTRACT_MAIN_SETTLE_FEE_USER_OUT'})
        self.assertGreater(timing['days_remaining_to_90d'], 80.0)
        self.assertNotIn('retention_90d_exceeded', timing)

        # 2) 验证 90 天留存告警标志：距离 90 天尚余 5 分钟时绝不提前越界，超过 90 天才标越界
        t_near = {}
        near_anchor = dict(w.store.meta('program_funding_anchor') or {}, captured_at=w.now - (90 * 86400 - 300))
        w.store.set_meta('program_funding_anchor', near_anchor)
        read_program_snapshot(w.accounts, w.store, lambda: w.now, timing=t_near)
        self.assertNotIn('retention_90d_exceeded', t_near)

        t_over = {}
        old_anchor = dict(w.store.meta('program_funding_anchor') or {}, captured_at=w.now - 91 * 86400)
        w.store.set_meta('program_funding_anchor', old_anchor)
        read_program_snapshot(w.accounts, w.store, lambda: w.now, timing=t_over)
        self.assertTrue(t_over.get('retention_90d_exceeded'))
        self.assertLess(t_over['days_remaining_to_90d'], 0)

        # 3) 严格白名单脱敏：直接向 endpoint / failure_reason / admit_wait_ms 键注入金丝雀文本，必须全部被丢弃或归一为 unknown
        sanitized = Engine._sanitized_refresh_timing(dict(
            outcome='failed',
            failure_reason='secret_token_like_reason',
            admit_wait_ms={'gate:account': 12.3, 'evil:secret_token': 9.9, 'gate:leak_group': 1.0},
            history=dict(
                reads=[
                    dict(route='crossex', endpoint='/api/v4/crossex/account_book?secret=abc999',
                         filter_kind='FUNDING_FEE', symbol_filtered=False, windows=1, raw_pages=1, raw_rows=1, duration_ms=1.0, ok=True),
                    dict(route='crossex', endpoint='/api/v4/crossex/account_book',
                         filter_kind='EVIL_KIND', symbol_filtered=False, windows=1, raw_pages=1, raw_rows=1, duration_ms=1.0, ok=True),
                ],
                filtered_rows={'crossex_book': 1, 'evil_stream': 99},
            ),
        ))
        self.assertEqual(sanitized['failure_reason'], 'unknown')
        self.assertEqual(sanitized['admit_wait_ms'], {'gate:account': 12.3})
        self.assertEqual(len(sanitized['history']['endpoints']), 1)
        self.assertIsNone(sanitized['history']['endpoints'][0]['filter_kind'])
        self.assertEqual(sanitized['history']['filtered_rows'], {'crossex_book': 1})
        rendered_s = json.dumps(sanitized)
        for forbidden in ('secret_token_like_reason', 'evil:secret_token', 'leak_group', 'abc999', 'EVIL_KIND', 'evil_stream'):
            self.assertNotIn(forbidden, rendered_s)

        # 4) 故障异常文本不泄漏
        canary_err = RuntimeError('SECRET_TOKEN_XYZ cursor=abc999 order_id=ord_secret_888')
        with patch.object(engine, 'read_account_snapshot', side_effect=canary_err):
            engine.refresh_accounts()
        rendered = json.dumps(dict(meta=w.store.meta('account_refresh_timing'), metrics=engine.account_refresh_metrics()))
        for forbidden in ('SECRET_TOKEN_XYZ', 'abc999', 'ord_secret_888', 'SECRET_KEY_CANARY',
                          'BG_SEC_CANARY', 'secret_bill_cx_1', own_cx, own_bg):
            self.assertNotIn(forbidden, rendered)

    def test_telemetry_write_and_read_failures_are_strictly_isolated(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = ProgramWorld(path=Path(tmp.name) / 'iso.db')
        self.addCleanup(w.close)
        w.advance()
        engine = w.engine

        # 1) set_meta('account_refresh_timing', ...) 抛错不得阻断 publish 与 on_account_publish 唤醒
        woke = []
        engine.on_account_publish = lambda: woke.append(True)
        orig_set_meta = w.store.set_meta
        def fail_timing_meta(key, value):
            if key == 'account_refresh_timing':
                raise OSError('disk_full_for_diag')
            return orig_set_meta(key, value)
        w.now += 1
        with patch.object(w.store, 'set_meta', side_effect=fail_timing_meta):
            engine.refresh_accounts()
        self.assertEqual(woke, [True])
        self.assertEqual(engine.store.meta('external_income')['reason'], 'external_refresh_pending')
        self.assertIsNotNone(engine.account_cache.value)

        # 2) _record_publish_to_certify 内部抛错不得影响本地补证或 reconcile（RECONCILE 事件照常落盘）
        class BrokenLock:
            def __enter__(self):
                raise RuntimeError('timing_lock_boom')
            def __exit__(self, *a):
                return False

        with patch.object(engine, '_refresh_timing_lock', BrokenLock()):
            self.assertTrue(engine.reconcile_if_refresh_pending())
            self.assertTrue(engine.store.meta('external_income')['verified'])
            self.assertEqual(engine.account_refresh_metrics(), {})
            reconcile_events = [e for e in w.store.events() if e['kind'] == 'RECONCILE']
            self.assertTrue(reconcile_events)

        # 3) Phase3Coordinator 状态上报中 account_refresh_metrics() 抛错不得触发 cycle_failed_closed
        alerts = []
        transports = (SimpleNamespace(keepalive=False), SimpleNamespace(keepalive=False))
        coord = Phase3Coordinator(engine, w.store, {}, transports)
        self.addCleanup(coord.stop)
        loops = [0]
        def stop_after_one():
            loops[0] += 1
            return loops[0] > 1
        with patch.object(engine, 'account_refresh_metrics', side_effect=RuntimeError('metrics_boom')), \
             patch.object(engine, 'alert', side_effect=lambda r, **kw: alerts.append(r)), \
             patch.object(coord, 'refresh', lambda: None), \
             patch.object(engine, 'tick', lambda: None), \
             patch.object(engine, 'step_maker', lambda **kw: False), \
             patch.object(engine, 'step_watch', lambda **kw: False), \
             patch.object(engine, 'reconcile_if_refresh_pending', lambda: False), \
             patch('tools.crossex_exec.__main__.consume_triggers', lambda *a, **kw: None), \
             patch('tools.crossex_exec.__main__.emit', lambda *a, **kw: None), \
             patch('tools.crossex_exec.__main__.time.sleep', lambda *a, **kw: None):
            coord.run(Mock(), False, stop_after_one)
        self.assertEqual(alerts, [])


if __name__ == '__main__':
    unittest.main()

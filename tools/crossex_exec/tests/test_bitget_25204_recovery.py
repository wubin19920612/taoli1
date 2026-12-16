"""Bitget UTA v3 25204 映射、RECOVERY 退避/节流与受审计 UNKNOWN 幽灵单收口专项测试。"""
import copy
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.fill_sim.core import Book, dec, day
from tools.crossex_exec import __main__ as cli
from tools.crossex_exec.adapters import Bitget, CrossEx
from tools.crossex_exec.api_data import _maker_fill_status
from tools.crossex_exec.baseline import classify_opening_rejection_order
from tools.crossex_exec.equity import EquityAdmin
from tools.crossex_exec.execution import Executor
from tools.crossex_exec.flatness import require_local_flat
from tools.crossex_exec.program_risk import journal_pnl
from tools.crossex_exec.security import Credentials
from tools.crossex_exec.storage import Store
from tools.crossex_exec.transport import APIError, Transport
from tools.crossex_exec.unknown_order_admin import UnknownOrderAdmin, MIN_RETIRE_AGE_SECONDS

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)
from test_exec import instrument, intent  # noqa: E402
from round15_simulator import ProgramWorld  # noqa: E402


class _FakeResp:
    def __init__(self, status, payload):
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


def _make_transport(venue):
    if venue == 'bitget':
        creds = Credentials('dummy_bg_key_001', 'dummy_bg_sec_002', 'dummy_bg_pp_003')
    else:
        creds = Credentials('dummy_gt_key_001', 'dummy_gt_sec_002')
    return Transport(venue, creds, live=False)


class BitgetUtaErrorMappingTests(unittest.TestCase):
    def test_25204_and_25212_mapping_and_api_code_allowlist(self):
        bg = _make_transport('bitget')
        gt = _make_transport('gate')

        with self.assertRaises(APIError) as ctx:
            bg._result(_FakeResp(400, {'code': '25204', 'msg': 'Order does not exist'}),
                       'query', method='GET', path='/api/v3/trade/order-info')
        self.assertEqual((ctx.exception.kind, ctx.exception.api_code, ctx.exception.http_status),
                         ('not_found', '25204', 400))

        with self.assertRaises(APIError) as ctx_dup:
            bg._result(_FakeResp(400, {'code': '25212', 'msg': 'Duplicate clientOid'}),
                       'write', method='POST', path='/api/v3/trade/place-order')
        self.assertEqual((ctx_dup.exception.kind, ctx_dup.exception.api_code), ('duplicate', '25212'))

        # Gate 不会把 Bitget 数字码误分类
        with self.assertRaises(APIError) as ctx_gate:
            gt._result(_FakeResp(400, {'label': '25204', 'message': 'unexpected'}),
                       'query', method='GET', path='/api/v4/crossex/orders/x')
        self.assertEqual(ctx_gate.exception.kind, 'unknown')

        # 传统 v2 码保持兼容且保留 api_code
        for code, exp_kind in (('43001', 'not_found'), ('45057', 'not_found'), ('45034', 'duplicate')):
            with self.subTest(code=code), self.assertRaises(APIError) as c:
                bg._result(_FakeResp(400, {'code': code, 'msg': 'v2'}), 'query')
            self.assertEqual((c.exception.kind, c.exception.api_code), (exp_kind, code))

    def test_bitget_uta_place_reject_codes_are_path_and_status_gated(self):
        bg = _make_transport('bitget')
        for status in (400, 200):
            for code in ('25100', '25101', '25102', '25105', '25106', '25108',
                         '25200', '25201', '25202', '25203', '25205', '25206',
                         '25207', '25208', '25211', '25225', '25226', '25227',
                         '25230', '25231', '25232', '25233', '25234', '25235', '25236', '25237'):
                with self.subTest(status=status, code=code), self.assertRaises(APIError) as ctx:
                    bg._result(_FakeResp(status, {'code': code, 'msg': 'rejected'}),
                               'write', method='POST', path='/api/v3/trade/place-order')
                self.assertEqual((ctx.exception.kind, ctx.exception.api_code), ('rejected', code))

        # HTTP 500 或非 place-order 端点必须 fail-closed 保持 unknown，但保留合法 api_code
        with self.assertRaises(APIError) as ctx500:
            bg._result(_FakeResp(500, {'code': '25203', 'msg': 'server error'}),
                       'write', method='POST', path='/api/v3/trade/place-order')
        self.assertEqual((ctx500.exception.kind, ctx500.exception.api_code), ('unknown', '25203'))

        with self.assertRaises(APIError) as ctx_ep:
            bg._result(_FakeResp(400, {'code': '25203', 'msg': 'wrong path'}),
                       'query', method='GET', path='/api/v3/trade/order-info')
        self.assertEqual((ctx_ep.exception.kind, ctx_ep.exception.api_code), ('unknown', '25203'))

        # 歧义码（超时/并发/系统错/流动性/剧烈波动）即使在 place-order 400 也必须保持 unknown
        for amb in ('25000', '25001', '25003', '25209', '25210'):
            with self.subTest(amb=amb), self.assertRaises(APIError) as ctx_amb:
                bg._result(_FakeResp(400, {'code': amb, 'msg': 'ambiguous'}),
                           'write', method='POST', path='/api/v3/trade/place-order')
            self.assertEqual((ctx_amb.exception.kind, ctx_amb.exception.api_code), ('unknown', amb))


class BitgetDetailHistoryFallbackTests(unittest.TestCase):
    def test_detail_falls_back_to_history_orders_on_25204(self):
        row = dict(intent('ce-bg-hist', ex='bitget'), created_at=1700000000.0, oid=None)
        match = dict(
            orderId='bg-999', clientOid='ce-bg-hist', symbol='BTCUSDT',
            category='USDT-FUTURES', orderStatus='filled', cumExecQty='1', avgPrice='100',
        )
        other = dict(match, orderId='bg-888', clientOid='ce-other')
        http = Mock()
        http.request.side_effect = [
            APIError('not_found', http_status=400, api_code='25204'),
            dict(list=[other], cursor='c2'),
            dict(list=[match], cursor=''),
        ]
        with patch('tools.crossex_exec.adapters.time.time', return_value=1700000100.0):
            status = Bitget(http).detail(row, deadline=55.0)
        self.assertEqual(status['oid'], 'bg-999')
        self.assertTrue(status['terminal'])
        self.assertEqual(status['filled'], '1')
        self.assertEqual(http.request.call_count, 3)
        self.assertEqual(http.request.call_args_list[1].args[:2], ('GET', '/api/v3/trade/history-orders'))
        self.assertEqual(http.request.call_args_list[2].args[2]['cursor'], 'c2')

    def test_detail_history_null_terminal_reraises_original_not_found(self):
        row = dict(intent('ce-bg-absent', ex='bitget'), created_at=1700000000.0, oid=None)
        orig = APIError('not_found', http_status=400, api_code='25204')
        http = Mock()
        http.request.side_effect = [orig, dict(list=None, cursor=None)]
        with patch('tools.crossex_exec.adapters.time.time', return_value=1700000100.0):
            with self.assertRaises(APIError) as ctx:
                Bitget(http).detail(row)
        self.assertIs(ctx.exception, orig)

    def test_detail_history_duplicate_match_raises_invalid_response(self):
        row = dict(intent('ce-bg-dup', ex='bitget'), created_at=1700000000.0, oid=None)
        match = dict(
            orderId='bg-999', clientOid='ce-bg-dup', symbol='BTCUSDT',
            category='USDT-FUTURES', orderStatus='cancelled', cumExecQty='0', avgPrice='0',
        )
        http = Mock()
        http.request.side_effect = [
            APIError('not_found', http_status=400, api_code='25204'),
            dict(list=[match, dict(match, orderId='bg-998')], cursor=''),
        ]
        with patch('tools.crossex_exec.adapters.time.time', return_value=1700000100.0):
            with self.assertRaisesRegex(APIError, 'invalid_response'):
                Bitget(http).detail(row)

    def test_detail_skips_truncated_window_over_30_days(self):
        row = dict(intent('ce-bg-old', ex='bitget'), created_at=1700000000.0, oid=None)
        orig = APIError('not_found', http_status=400, api_code='25204')
        http = Mock()
        http.request.side_effect = [orig]
        with patch('tools.crossex_exec.adapters.time.time', return_value=1700000000.0 + 31 * 86400):
            with self.assertRaises(APIError) as ctx:
                Bitget(http).detail(row)
        self.assertIs(ctx.exception, orig)
        self.assertEqual(http.request.call_count, 1)


class MakerRecoveryBackoffAndThrottleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _enter_unknown_recovery(self):
        world = ProgramWorld(path=Path(self.tmp.name) / 'desk.db')
        self.addCleanup(world.close)
        world.prices = world.entry_prices = [dec(100), dec('100.31')]
        world.instruments[1].spec = replace(world.instruments[1].spec, min_notional='3')
        world.market.books = lambda instruments: [
            Book([[str(world.prices[n]), '20']], [[str(world.prices[n] + dec('.08')), '20']], world.now, world.now)
            for inst in instruments for n in [int(inst.market.exchange == 'bitget')]
        ]
        world.engine.settings.update(dict(maker_enabled=1, convergence_fraction=.7), source='admin_api')
        world.advance()
        world.accounts.maker_fee_snapshots = {
            world.instruments[0].market.key: SimpleNamespace(rate='0', captured_at=world.now)
        }
        world.engine.executor.confirm_timeout = 2

        orig_place = world.venues[0].place

        def maker_place(order, before_send):
            if order.get('role') != 'maker_open':
                return orig_place(order, before_send)
            before_send()
            before_send.on_send()
            raise APIError('unknown')

        world.venues[0].place = maker_place
        world.open()
        pair = list(world.store.iter_pairs())[-1]
        cid = pair['maker_cid']
        self.assertEqual(pair['maker_phase'], 'RECOVERY')
        self.assertEqual(world.store.order(cid)['state'], 'UNKNOWN')
        self.assertIsNone(world.store.order(cid)['oid'])
        return world, pair, cid

    def test_recovery_exponential_backoff_and_cancel_unknown_throttle(self):
        world, pair, cid = self._enter_unknown_recovery()
        venue = world.venues[0]
        cancel_times = []
        detail_times = []
        current_err = [APIError('not_found', http_status=400, api_code='25204')]

        def fake_cancel(order, deadline=None):
            cancel_times.append(round(world.now, 2))
            raise current_err[0]

        def fake_detail(order, deadline=None):
            detail_times.append(round(world.now, 2))
            raise current_err[0]

        venue.cancel = fake_cancel
        venue.detail = fake_detail

        t0 = world.now
        # 首拍立即执行一次（不破坏既有快速恢复语义）
        world.engine.step_maker()
        self.assertEqual(len(cancel_times), 1)
        self.assertEqual(len(detail_times), 1)
        cu_events = [e for e in world.store.events() if e['kind'] == 'CANCEL_UNKNOWN']
        self.assertEqual(len(cu_events), 1)
        self.assertEqual(json.loads(cu_events[0]['value']),
                         dict(kind='not_found', api_code='25204', http_status=400))

        # 连续 120 秒内按 0.1s（10Hz）高频驱动 1,200 拍：按 1,2,4,8,16,32,60s 退避，仅再触发 7 次且不再刷 CANCEL_UNKNOWN
        for _ in range(1200):
            world.now += 0.1
            world.engine.step_maker()
        self.assertLessEqual(len(cancel_times), 8)
        self.assertEqual(len(cancel_times), len(detail_times))
        cu_events = [e for e in world.store.events() if e['kind'] == 'CANCEL_UNKNOWN']
        self.assertEqual(len(cu_events), 1)

        # 推进到 300s 节流窗之后：下一次到点恢复必须补发 1 条带 suppressed 计数的汇总 CANCEL_UNKNOWN
        world.now = t0 + 365.0
        world.engine.step_maker()
        cu_events = [e for e in world.store.events() if e['kind'] == 'CANCEL_UNKNOWN']
        self.assertEqual(len(cu_events), 2)
        summary = json.loads(cu_events[-1]['value'])
        self.assertEqual(summary['api_code'], '25204')
        self.assertGreaterEqual(summary['suppressed'], 6)

        # 错误签名变化（25204 -> 25004）必须立刻落一条新事件，不吞掉新故障类型
        current_err[0] = APIError('rate_limited', http_status=429, api_code='25004')
        world.now += 61.0
        world.engine.step_maker()
        cu_events = [e for e in world.store.events() if e['kind'] == 'CANCEL_UNKNOWN']
        self.assertEqual(len(cu_events), 3)
        self.assertEqual(json.loads(cu_events[-1]['value'])['api_code'], '25004')

        # 后续交易所一旦返回终态零成交，RECOVERY 立即收敛为 SETTLING -> DONE -> CLOSED
        def recovered_detail(order, deadline=None):
            return dict(oid='recovered-1', venue_state='cancelled', filled='0',
                        terminal=True, rejected=False, post_only_cancelled=True, average_price=None)

        venue.detail = recovered_detail
        world.now += 61.0
        world.engine.step_maker()
        self.assertEqual(world.store.get_pair(pair['id'])['maker_phase'], 'SETTLING')
        self.assertNotIn(pair['id'], world.engine._maker_recovery_backoff)
        world.engine.step_maker()
        closed = world.store.get_pair(pair['id'])
        self.assertEqual((closed['maker_phase'], closed['state']), ('DONE', 'CLOSED'))

    def test_recovery_clock_rollback_and_progress_reset_backoff(self):
        world, pair, cid = self._enter_unknown_recovery()
        venue = world.venues[0]
        calls = []

        def fake_cancel(order, deadline=None):
            raise APIError('not_found', http_status=400, api_code='25204')

        def fake_detail(order, deadline=None):
            calls.append(world.now)
            if len(calls) == 2:
                # 发现 oid 并推进到 ACK（有实质进展），必须重置退避
                return dict(oid='late-oid-1', venue_state='live', filled='0',
                            terminal=False, rejected=False, average_price=None)
            raise APIError('not_found', http_status=400, api_code='25204')

        venue.cancel = fake_cancel
        venue.detail = fake_detail

        world.engine.step_maker()
        self.assertEqual(len(calls), 1)
        # 退避期内（+0.5s）跳过
        world.now += 0.5
        world.engine.step_maker()
        self.assertEqual(len(calls), 1)
        # 时钟回拨 -> 立即放行（不永久卡死）并命中第 2 次查单（拿到 oid 进展 -> 清空退避）
        world.now -= 2.0
        world.engine.step_maker()
        self.assertEqual(len(calls), 2)
        self.assertNotIn(pair['id'], world.engine._maker_recovery_backoff)


class UnknownOrderAdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'exec.db'
        self.store = Store(self.db_path)
        self.addCleanup(self.store.close)
        self.now = [1797400000.0]

    def _seed_ghost_order(self, *, route='bitget', age_s=3600.0, filled='0', oid=None,
                          state='UNKNOWN', maker_taker=True, noise_cancel_events=0,
                          extra_filled_order=False, halted=False):
        inst_bg = instrument('bitget').dump()
        inst_cx = instrument('binance').dump()
        inst = inst_bg if route == 'bitget' else inst_cx
        pid = '35bee2b3e329466991dd7802028ad580'
        cid = 'ce-eabcb81cced14ceda6a3613c347a7'
        created = self.now[0] - age_s
        base_row = dict(
            cid=cid, pair_id=pid, leg=0 if route == 'bitget' else 1,
            instrument=inst, side='buy', position_side='long',
            quantity='1074', price='0.01387', reduce_only=False,
            role='maker_open' if maker_taker else 'open',
            time_in_force='POC' if maker_taker else 'IOC',
            created_at=created, estimate='0.01387',
            state='INTENT', filled='0', oid=None, accounting_pending=True,
        )
        self.store.save_order(base_row, 'INTENT')
        sent_row = dict(base_row, state='SENT', sent_persisted_ms=created * 1000.0, sent_ms=created * 1000.0 + 5.0)
        self.store.save_order(sent_row, 'SENT')
        final_row = dict(sent_row, state=state, oid=oid, filled=filled, reason='unknown')
        self.store.save_order(final_row, state if state in ('UNKNOWN', 'ACK', 'TERMINAL', 'REJECTED') else None)
        for _ in range(noise_cancel_events):
            self.store.event('CANCEL_UNKNOWN', {}, cid=cid)
        pair = dict(
            id=pid, trigger_id='trig-pnut', base='BTC',
            state='OPENING' if maker_taker else 'UNKNOWN',
            opened_at=created,
            instruments=[inst_bg, inst_cx] if route == 'bitget' else [inst_cx, inst_bg],
            fill={'buy': {'notional': '14.89', 'vwap': '0.01387'},
                  'sell': {'notional': '14.95', 'vwap': '0.01392'}, 'gross_bps': 36},
            funding=[{'next': created + 1800}, {'next': created + 1800}],
            remaining=['0', '0'], remote_remaining=['0', '0'],
            remote_pending=False, accounting_pending=True,
            entry_mode='maker_taker' if maker_taker else 'ioc',
        )
        if maker_taker:
            pair.update(maker_phase='RECOVERY', maker_cid=cid, M_seen='0', M_final='0', H_filled='0')
        if extra_filled_order:
            filled_row = dict(
                cid='ce-other-filled-leg', pair_id=pid, leg=1, instrument=inst_cx,
                side='sell', position_side='short', quantity='1', price='100',
                reduce_only=False, role='maker_open', time_in_force='POC',
                created_at=created - 10, state='TERMINAL', oid='cx-filled-1',
                filled='1', vwap='100', fee='0.02', fill_ms=(created - 9) * 1000.0,
                trade_ids=['t1'], accounting_pending=False, rejected=False,
            )
            self.store.save_order(filled_row, 'TERMINAL')
            pair['remaining'] = ['0', '1']
        self.store.pair(pair)
        self.store.set_meta('stop_locks', {
            'unknown_order': ['global'],
            'program_income_unverifiable': ['global'],
        })
        self.store.set_meta('stop_reason', 'unknown_order')
        if halted:
            self.store.set_meta('state', 'HALTED')
            self.store.set_meta('halt_reason', 'account_equity_drop')
            locks = self.store.meta('stop_locks')
            locks['account_equity_drop'] = ['global']
            self.store.set_meta('stop_locks', locks)
        return cid, pid

    def _make_accounts(self, *, route='bitget', order_info_err=None, order_info_return=None,
                       open_orders=None, history_orders=None, fills=None,
                       positions=None, captured_at=None, live_http=False):
        if order_info_err is None and order_info_return is None:
            order_info_err = APIError('not_found', http_status=400,
                                      api_code='25204' if route == 'bitget' else 'TRADE_ORDER_NOT_FOUND_ERROR')
        http = SimpleNamespace(live=live_http)
        if order_info_return is not None:
            http.request = Mock(return_value=order_info_return)
        else:
            http.request = Mock(side_effect=order_info_err)
        other_http = SimpleNamespace(live=False, request=Mock(side_effect=AssertionError('wrong_venue')))
        adapter = SimpleNamespace(
            http=http,
            open_orders=Mock(return_value=[] if open_orders is None else open_orders),
            history_orders=Mock(return_value=[] if history_orders is None else history_orders),
            symbol_fills=Mock(return_value=[] if fills is None else fills),
            history_trades=Mock(return_value=[] if fills is None else fills),
        )
        other = SimpleNamespace(http=other_http, open_orders=Mock(return_value=[]))
        snap_pos = {} if positions is None else dict(positions)
        cap = self.now[0] if captured_at is None else captured_at
        raw_bg = []
        raw_cx = []
        for k, v in snap_pos.items():
            r, sym, side = k.split('|')
            if r == 'bitget':
                raw_bg.append(dict(symbol=sym, posSide=side, total=str(v), available=str(v),
                                   marginMode='crossed', posMode='hedge_mode'))
            else:
                raw_cx.append(dict(symbol=sym, exchange_type='BINANCE', business_type='FUTURE',
                                   position_side=side.upper(), position_qty=str(v),
                                   margin_mode='CROSS'))
        accounts = SimpleNamespace(
            bitget=adapter if route == 'bitget' else other,
            cross=other if route == 'bitget' else adapter,
            position_snapshot=Mock(return_value=dict(
                positions=snap_pos,
                captured_at=cap,
                raw_positions=dict(crossex=raw_cx, bitget=raw_bg),
            )),
        )
        return accounts

    def test_tokyo_pnut_ghost_retire_happy_path_and_flatness_integration(self):
        cid, pid = self._seed_ghost_order(route='bitget', age_s=14400.0, noise_cancel_events=250)
        # 顺带种入一笔同合约已知 oid 的历史成交单，证明已知 oid 成交不误伤幽灵单收口
        known_row = dict(
            cid='ce-prior-known', pair_id='prior-pair', leg=0, instrument=instrument('bitget').dump(),
            side='buy', position_side='long', quantity='1', price='100', reduce_only=False,
            created_at=self.now[0] - 20000.0, state='TERMINAL', oid='bg-known-1',
            filled='1', vwap='100', fee='0.01', fill_ms=(self.now[0] - 19999.0) * 1000.0,
            trade_ids=['ex-1'], accounting_pending=False, rejected=False,
        )
        close_known = dict(
            cid='ce-prior-close', pair_id='prior-pair', leg=0, instrument=instrument('bitget').dump(),
            side='sell', position_side='long', quantity='1', price='100', reduce_only=True,
            created_at=self.now[0] - 19000.0, state='TERMINAL', oid='bg-known-2',
            filled='1', vwap='100', fee='0.01', fill_ms=(self.now[0] - 18999.0) * 1000.0,
            trade_ids=['ex-2'], accounting_pending=False, rejected=False,
        )
        self.store.save_order(known_row, 'TERMINAL')
        self.store.save_order(close_known, 'TERMINAL')

        # SQL 层排除 CANCEL_UNKNOWN 噪声后仅剩 3 条状态事件
        filtered = self.store.order_events(cid, exclude_kinds=('CANCEL_UNKNOWN',))
        self.assertEqual([e['kind'] for e in filtered], ['INTENT', 'SENT', 'UNKNOWN'])

        accounts = self._make_accounts(
            route='bitget',
            history_orders=[dict(orderId='bg-known-1', clientOid='ce-prior-known', symbol='BTCUSDT', cumExecQty='1')],
            fills=[dict(execId='ex-1', orderId='bg-known-1', symbol='BTCUSDT')],
        )
        admin = UnknownOrderAdmin(self.store, accounts, clock=lambda: self.now[0], scope='program')
        result = admin.retire(cid=cid, confirm=cid, reason='verified_tokyo_25204_absent')

        self.assertTrue(result['pair_closed'])
        self.assertTrue(result['unknown_order_lock_cleared'])
        self.assertEqual(result['proof']['order_info_api_code'], '25204')

        retired = self.store.order(cid)
        self.assertEqual(retired['state'], 'TERMINAL')
        self.assertIsNone(retired['oid'])
        self.assertEqual(retired['filled'], '0')
        self.assertEqual(retired['fee'], '0')
        self.assertFalse(retired['accounting_pending'])
        self.assertIs(retired['rejected'], False)
        self.assertEqual(retired['reason'], 'verified_absent')

        pair = self.store.get_pair(pid)
        self.assertEqual((pair['state'], pair['maker_phase'], pair['funding_known'], pair['net_usd']),
                         ('CLOSED', 'DONE', True, '0'))
        self.assertEqual(pair['exit_reason'], 'maker_unfilled')

        # stop_locks 中 unknown_order 已清，但 program_income_unverifiable 仍留待重启后新鲜对账解锁
        locks = self.store.meta('stop_locks')
        self.assertNotIn('unknown_order', locks)
        self.assertIn('program_income_unverifiable', locks)

        # 全栈不变式兼容：require_local_flat / journal_pnl / baseline / api_data 全过
        require_local_flat(self.store)
        daily, total = journal_pnl(self.store, self.now[0])
        self.assertEqual(total, dec('-0.02'))
        self.assertEqual(classify_opening_rejection_order(retired), 'confirmed_excluded')
        self.assertEqual(_maker_fill_status(pair, [retired]), 'unfilled_cancel')

        # 审计事件落库
        ev_kinds = [e['kind'] for e in self.store.order_events(cid, exclude_kinds=('CANCEL_UNKNOWN',))]
        self.assertIn('UNKNOWN_ORDER_RETIRED', ev_kinds)
        self.assertTrue(any(e['kind'] == 'UNKNOWN_ORDER_LOCK_RECOVERED' for e in self.store.events()))

    def test_retire_then_release_halt_unblocks_local_flat(self):
        cid, _ = self._seed_ghost_order(route='bitget', halted=True)
        # 收口前 release-halt 必被拦截
        eq_accounts = self._make_accounts(route='bitget')
        with self.assertRaisesRegex(ValueError, 'position_or_order_lock'):
            EquityAdmin(self.store, eq_accounts, clock=lambda: self.now[0], scope='dedicated_account').local_flat(
                recover_flatten=True)

        UnknownOrderAdmin(self.store, eq_accounts, clock=lambda: self.now[0], scope='dedicated_account').retire(
            cid=cid, confirm=cid, reason='clear_ghost_before_release')
        # HALTED 与 account_equity_drop 锁绝不被 retire 越权清除
        self.assertEqual(self.store.meta('state'), 'HALTED')
        self.assertIn('account_equity_drop', self.store.meta('stop_locks'))
        # 去掉干扰的 program_income_unverifiable（此处用 dedicated_account 演示）后 local_flat 放行
        locks = self.store.meta('stop_locks')
        locks.pop('program_income_unverifiable', None)
        self.store.set_meta('stop_locks', locks)
        EquityAdmin(self.store, eq_accounts, clock=lambda: self.now[0], scope='dedicated_account').local_flat(
            recover_flatten=True)

    def test_crossex_route_ghost_retire_happy_path(self):
        cid, pid = self._seed_ghost_order(route='crossex', maker_taker=False)
        accounts = self._make_accounts(route='crossex')
        result = UnknownOrderAdmin(self.store, accounts, clock=lambda: self.now[0], scope='program').retire(
            cid=cid, confirm=cid, reason='verified_crossex_absent')
        self.assertTrue(result['pair_closed'])
        self.assertEqual(self.store.get_pair(pid)['exit_reason'], 'unknown_order')
        require_local_flat(self.store)

    def test_partial_pair_with_filled_peer_retires_only_ghost_and_keeps_pair_active(self):
        cid, pid = self._seed_ghost_order(route='bitget', extra_filled_order=True)
        pair = self.store.get_pair(pid)
        pair.update(pending_hedge_cid=cid, pending_hedge_deadline=self.now[0] - 10)
        self.store.pair(pair)
        accounts = self._make_accounts(route='bitget', positions={'crossex|BINANCE_FUTURE_BTC_USDT|short': dec('1')})
        result = UnknownOrderAdmin(self.store, accounts, clock=lambda: self.now[0], scope='program').retire(
            cid=cid, confirm=cid, reason='ghost_hedge_absent')
        self.assertFalse(result['pair_closed'])
        self.assertEqual(self.store.order(cid)['state'], 'TERMINAL')
        after_pair = self.store.get_pair(pid)
        self.assertEqual(after_pair['state'], 'OPENING')
        self.assertNotIn('pending_hedge_cid', after_pair)

    def test_adversarial_refusal_matrix_leaves_db_untouched(self):
        cases = [
            ('wrong_confirm', {}, {}, 'cid_confirmation'),
            ('live_transport', {}, {'live_http': True}, 'retire_requires_readonly_transport'),
            ('not_unknown', {'state': 'SENT'}, {}, 'order_not_unknown'),
            ('has_oid', {'oid': 'bg-12345'}, {}, 'order_has_exchange_oid'),
            ('has_fill', {'filled': '0.01'}, {}, 'order_has_fill_evidence'),
            ('too_recent', {'age_s': MIN_RETIRE_AGE_SECONDS - 1}, {}, 'order_too_recent'),
            ('too_old', {'age_s': 90 * 86400}, {}, 'order_outside_history_window'),
            ('order_exists_info', {}, {'order_info_return': {'orderId': '1'}}, 'remote_order_exists'),
            ('order_info_500', {}, {'order_info_err': APIError('unknown', http_status=500)}, 'exchange_verification_unavailable'),
            ('open_order_same_sym', {}, {'open_orders': [{'symbol': 'BTCUSDT', 'clientOid': 'other'}]}, 'remote_open_orders'),
            ('hist_same_cid', {}, {'history_orders': [{'orderId': 'x1', 'clientOid': 'ce-eabcb81cced14ceda6a3613c347a7', 'symbol': 'BTCUSDT', 'cumExecQty': '0'}]}, 'remote_order_exists'),
            ('hist_missing_qty', {}, {'history_orders': [{'orderId': 'unknown-oid', 'clientOid': 'other', 'symbol': 'BTCUSDT'}]}, 'exchange_verification_unavailable'),
            ('hist_bool_qty', {}, {'history_orders': [{'orderId': 'unknown-oid', 'clientOid': 'other', 'symbol': 'BTCUSDT', 'cumExecQty': False}]}, 'exchange_verification_unavailable'),
            ('hist_unknown_fill', {}, {'history_orders': [{'orderId': 'unknown-oid', 'clientOid': 'other', 'symbol': 'BTCUSDT', 'cumExecQty': '0.5'}]}, 'remote_unmatched_order'),
            ('unknown_fill_row', {}, {'fills': [{'execId': 'e1', 'orderId': 'unknown-oid', 'symbol': 'BTCUSDT'}]}, 'remote_fill_found'),
            ('remote_pos_nonzero', {}, {'positions': {'bitget|BTCUSDT|long': dec('10')}}, 'remote_positions'),
            ('stale_snapshot', {}, {'captured_at': 1797400000.0 - 15.0}, 'account_snapshot_stale'),
        ]
        for name, seed_kw, acc_kw, expected_err in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as td:
                    st = Store(Path(td) / 'exec.db')
                    try:
                        self.store = st
                        cid, _ = self._seed_ghost_order(**seed_kw)
                        before = st.order(cid)
                        before_locks = st.meta('stop_locks')
                        accounts = self._make_accounts(**acc_kw)
                        admin = UnknownOrderAdmin(st, accounts, clock=lambda: self.now[0], scope='program')
                        confirm = 'wrong-cid' if name == 'wrong_confirm' else cid
                        with self.assertRaisesRegex(ValueError, f'^{expected_err}$'):
                            admin.retire(cid=cid, confirm=confirm, reason='audit_test')
                        self.assertEqual(st.order(cid), before)
                        self.assertEqual(st.meta('stop_locks'), before_locks)
                        self.assertFalse(any(e['kind'] == 'UNKNOWN_ORDER_RETIRED' for e in st.events()))
                    finally:
                        st.close()

    def test_historical_ack_event_and_second_unknown_order_and_mid_flight_mutation(self):
        # 1) 历史事件含 ACK -> 哪怕行上 oid=None 也必须拒绝
        cid, _ = self._seed_ghost_order()
        self.store.event('ACK', dict(self.store.order(cid), state='ACK', oid='old-oid'), cid=cid)
        accounts = self._make_accounts()
        with self.assertRaisesRegex(ValueError, '^order_has_fill_evidence$'):
            UnknownOrderAdmin(self.store, accounts, clock=lambda: self.now[0]).retire(
                cid=cid, confirm=cid, reason='should_refuse')

        # 2) 查单期间数据库订单被并发篡改 -> 拒绝提交
        with tempfile.TemporaryDirectory() as td:
            st = Store(Path(td) / 'exec.db')
            try:
                self.store = st
                cid2, _ = self._seed_ghost_order()
                acc2 = self._make_accounts()
                orig_snap = acc2.position_snapshot

                def mutate_mid_flight():
                    r = st.order(cid2)
                    r['oid'] = 'sudden-oid'
                    st.save_order(r)
                    return orig_snap()

                acc2.position_snapshot = mutate_mid_flight
                with self.assertRaisesRegex(ValueError, '^order_changed_during_verification$'):
                    UnknownOrderAdmin(st, acc2, clock=lambda: self.now[0]).retire(
                        cid=cid2, confirm=cid2, reason='race_test')
                self.assertEqual(st.order(cid2)['state'], 'UNKNOWN')
            finally:
                st.close()

        # 3) 存在第二笔未决 UNKNOWN 单时，仅收口第一笔，绝不提前解锁 unknown_order
        with tempfile.TemporaryDirectory() as td:
            st = Store(Path(td) / 'exec.db')
            try:
                self.store = st
                cid3, _ = self._seed_ghost_order()
                other_unknown = dict(self.store.order(cid3), cid='ce-second-unknown', pair_id='other-pair')
                st.save_order(other_unknown, 'UNKNOWN')
                res = UnknownOrderAdmin(st, self._make_accounts(), clock=lambda: self.now[0]).retire(
                    cid=cid3, confirm=cid3, reason='first_only')
                self.assertTrue(res['pair_closed'])
                self.assertFalse(res['unknown_order_lock_cleared'])
                self.assertIn('unknown_order', st.meta('stop_locks'))
            finally:
                st.close()

    def test_cli_refuses_while_service_lock_held(self):
        self._seed_ghost_order()
        # 非法 CROSSEX_RISK_SCOPE 必须 fail-closed 拒绝，绝不静默降级为 dedicated_account
        for bad_scope in ('', 'progrm', 'program ', None):
            with self.subTest(bad_scope=bad_scope), self.assertRaisesRegex(ValueError, '^invalid_risk_scope$'):
                UnknownOrderAdmin(self.store, self._make_accounts(), clock=lambda: self.now[0], scope=bad_scope)
        args = SimpleNamespace(
            command='retire-unknown-order',
            cid='ce-eabcb81cced14ceda6a3613c347a7',
            confirm='ce-eabcb81cced14ceda6a3613c347a7',
            reason='cli_test',
        )
        config = {'CROSSEX_DB': str(self.db_path)}
        from contextlib import contextmanager

        @contextmanager
        def busy_lock(_path):
            yield False

        with patch.object(cli, 'maintenance_lock', busy_lock):
            with self.assertRaisesRegex(ValueError, '^retire_requires_stopped_service$'):
                cli.run_maintenance(config, args)


if __name__ == '__main__':
    unittest.main()

"""Wave 6.10 回归测试：IOC 对冲重试因果刷新（纯标准库 unittest，兼容 Windows 与 WSL）。"""
import os
import threading
import time
import unittest
from dataclasses import replace
from decimal import Decimal as dec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from round15_simulator import ProgramWorld
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.transport import APIError
from tools.crossex_exec.ws_books import BookToken, WsBooks
from tools.fill_sim.core import Book


class _VenueTape:
    """无 pytest 依赖的最小挂单成交磁带（供 Windows 与 WSL 原生 unittest 共享）。"""

    def __init__(self, world):
        self.world = world
        self.order = None
        self.cancelled = False
        self.venue = world.venues[0]
        self.place_original = self.venue.place
        self.venue.place = self.place
        self.detail_original = self.venue.detail
        self.venue.detail = self.detail
        self.venue.cancel = self.cancel

    def place(self, order, before_send):
        if order.get('role') != 'maker_open':
            return self.place_original(order, before_send)
        before_send()
        before_send.on_send()
        self.order = order.copy()
        return order['cid']

    def match(self, quantity):
        row = dict(self.order, quantity=str(quantity))
        if row['cid'] not in self.venue.orders:
            self.place_original(row, lambda: None)
        else:
            data = self.venue.orders[row['cid']]
            self.venue.quantity += dec(quantity)
            data.update(filled=str(dec(data['filled']) + dec(quantity)), at=self.world.now)

    def detail(self, order, deadline=None):
        if order.get('role') != 'maker_open':
            return self.detail_original(order, deadline)
        filled = self.venue.orders.get(order['cid'], {}).get('filled', '0')
        return dict(
            oid=order['cid'], filled=filled, average_price='100', rejected=False,
            venue_state='CANCELLED' if self.cancelled else 'OPEN',
            terminal=self.cancelled, post_only_cancelled=False,
        )

    def cancel(self, order):
        self.cancelled = True


def _reserve(world):
    world.open()
    pairs = list(world.store.iter_pairs())
    assert pairs, list(world.store.db.execute('SELECT value FROM triggers'))
    return pairs[-1]


def _step(world, pair, delay=.26):
    world.now += delay
    world.engine.step_maker()
    return world.store.get_pair(pair['id'])


def _book(recv_at, exch_at, *, bid='100', ask='100', qty='50'):
    return Book([[str(bid), str(qty)]], [[str(ask), str(qty)]], float(recv_at), float(exch_at))


class _CausalWsStub:
    """可控 WS 桩：精确模拟 revision / received_at / exchange_at / epoch 切换与停滞。"""

    def __init__(self, hedge_inst, maker_inst, *, epoch, rev=10, book=None, maker_book=None):
        self.hedge_inst = hedge_inst
        self.maker_inst = maker_inst
        self.epoch = tuple(epoch)
        self.rev = int(rev)
        self.book = book
        self.maker_book = maker_book
        self.status = 'fresh'
        self.force_read_error = None
        self.read_calls = 0
        self.bus = SimpleNamespace(
            hedge_fault=lambda key: False,
            hedge_fault_flags=lambda key: (False, False),
            register_hedge=lambda *a, **kw: None,
            unregister_hedge_snapshot=lambda key: (False, False),
            invalidate=lambda keys: None,
            clear_fx_bounds=lambda *a, **kw: 0,
            set_fx_bounds=lambda *a, **kw: 1,
            hub=SimpleNamespace(notify=lambda *a, **kw: None),
        )

    def hedge_revision_snapshot(self, inst, expected_epoch=None):
        if inst.market.key != self.hedge_inst.market.key:
            return None, None, None, None
        if expected_epoch is not None and tuple(expected_epoch) != self.epoch:
            return None, None, None, None
        if self.book is None:
            return self.epoch, None, None, None
        return self.epoch, self.rev, self.book.received_at, self.book.exchange_at

    def hedge_stale_status(self, inst, now, max_age=1.0, expected_epoch=None):
        if expected_epoch is not None and tuple(expected_epoch) != self.epoch:
            return 'book_epoch', None, None, self.epoch
        if self.status == 'fresh':
            return 'fresh', 0.1, 0.1, self.epoch
        return self.status, 1.5, 1.5, self.epoch

    def read_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500):
        self.read_calls += 1
        if self.force_read_error is not None:
            return None, self.force_read_error
        books, epochs, recvs, revs = [], [], [], []
        for inst in instruments:
            if inst.market.key == self.hedge_inst.market.key:
                if self.status != 'fresh' or self.book is None:
                    return None, 'book_stale'
                books.append(self.book)
                epochs.append(self.epoch)
                recvs.append(self.book.received_at)
                revs.append(self.rev)
            elif inst.market.key == self.maker_inst.market.key:
                if self.maker_book is None:
                    return None, 'book_stale'
                books.append(self.maker_book)
                epochs.append((inst.market.key, 1, 1))
                recvs.append(self.maker_book.received_at)
                revs.append(1)
            else:
                return None, 'unknown_market'
        return books, BookToken(tuple(epochs), tuple(recvs), tuple(revs))

    def diagnose_book_stale(self, inst, now, max_age=1.0):
        return 'contract_quiet'


class Wave610CausalHedgeRetryTests(unittest.TestCase):
    def _make_phase3_retry_world(self, tmp):
        world = ProgramWorld(path=Path(tmp) / 'desk.db')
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
        tape = _VenueTape(world)
        pair = _reserve(world)
        tape.match(pair['fill']['quantity'])
        for _ in range(4):
            pair = _step(world, pair)
            if pair['maker_phase'] == 'HEDGE_PENDING':
                break
        self.assertEqual(pair['maker_phase'], 'HEDGE_PENDING')

        eng = world.engine
        res = pair['maker_reservation']
        h_leg = res['hedge_leg']
        m_leg = res['maker_leg']
        h_inst = world.instruments[h_leg]
        m_inst = world.instruments[m_leg]
        now = eng.clock()
        h_epoch = (h_inst.market.key, 1, 1)
        m_epoch = (m_inst.market.key, 1, 1)
        h_px = str(res['hedge_limit_price'])
        m_px = str(res['maker_price'])
        h_book = _book(now - 0.2, now - 0.2, bid=h_px, ask=h_px, qty='50')
        m_book = _book(now - 0.1, now - 0.1, bid=m_px, ask=m_px, qty='50')
        ws = _CausalWsStub(h_inst, m_inst, epoch=h_epoch, rev=10, book=h_book, maker_book=m_book)
        eng.phase3_mode = 2
        eng.ws_session = 'sess-w610'
        eng.phase3_version = 1
        eng.ws_books = ws
        eng.ws_markets = {h_inst.market.key: h_inst, m_inst.market.key: m_inst}
        eng.prewarmer = SimpleNamespace(
            funding=lambda insts, at: [pair['funding'][0] if i == world.instruments[0] else pair['funding'][1] for i in insts]
        )
        world.store.set_meta('phase3_runtime', {'mode': 2, 'version': 1, 'source': 'admin_api', 'updated_at': float(now)})
        pair['ws_session'] = 'sess-w610'
        pair['phase3_version'] = 1
        pair['hedge_ws_session'] = 'sess-w610'
        pair['hedge_ws_epoch'] = list(h_epoch)
        pair['ws_epochs'] = [list(m_epoch), list(h_epoch)] if m_leg == 0 else [list(h_epoch), list(m_epoch)]
        world.store.pair(pair)
        return world, eng, pair, h_inst, m_inst, ws, h_epoch

    def _simulate_ioc1_terminal_and_bind(self, world, eng, pair, h_inst, ws, *, ioc1_exch, filled='0', cid='ioc-1'):
        res = pair['maker_reservation']
        h_leg = res['hedge_leg']
        now0 = eng.clock()
        base_order = eng.new_intent(pair, h_leg, dec(pair['M_final']), str(res['hedge_limit_price']), False)
        base_order.update(
            cid=cid, role='hedge_open', time_in_force='IOC', filled=str(filled),
            state='TERMINAL', fee='0', vwap=str(res['hedge_limit_price']),
            average_price=str(res['hedge_limit_price']), accounting_pending=False,
        )
        world.store.save_order(base_order, 'TERMINAL')
        pair['pending_hedge_cid'] = cid
        pair['pending_hedge_deadline'] = now0 + 10.0
        pair['pending_hedge_book_exch_at'] = str(dec(ioc1_exch))
        world.store.pair(pair)
        row_saved = eng.executor.order(cid)
        with patch.object(eng.executor, 'poll_order_once', return_value=row_saved):
            eng._poll_maker_work(pair, [row_saved])
        return world.store.get_pair(pair['id'])

    def test_ws_books_hedge_revision_snapshot_returns_revision_even_when_stale(self):
        ws = WsBooks.__new__(WsBooks)
        ws._lock = threading.Lock()
        inst = SimpleNamespace(market=SimpleNamespace(key='gate|future|TRUTHUSDT', raw_symbol='TRUTH_USDT'))
        view = SimpleNamespace(shard_epoch=2, slot_epoch=3, received_at=100.0, exchange_at=99.6)
        state = SimpleNamespace(ack=True, view=view, revision=42)
        feed = SimpleNamespace(states={'TRUTH_USDT': state})
        shard = SimpleNamespace(epoch=2, active=feed)
        slot = SimpleNamespace(epoch=3, enabled=True, inst=inst)
        ws._index = {inst.market.key: (shard, slot)}

        ep, rev, rx, ex = ws.hedge_revision_snapshot(inst, expected_epoch=(inst.market.key, 2, 3))
        self.assertEqual((ep, rev, rx, ex), ((inst.market.key, 2, 3), 42, 100.0, 99.6))
        self.assertEqual(ws.hedge_revision_snapshot(inst, expected_epoch=(inst.market.key, 9, 3)), (None, None, None, None))

    def test_causal_watermark_ws_and_rest_predicates_strict_fail_closed(self):
        eng = object.__new__(Engine)
        eng.ws_session = 'sess-1'
        eng.phase3_version = 7
        eng.phase3_mode = 2
        eng._stale_prefetch_lock = threading.Lock()
        eng._hedge_retry_confirm_monos = {}
        h_inst = SimpleNamespace(market=SimpleNamespace(key='gate|future|TRUTHUSDT'))
        eng.ws_markets = {h_inst.market.key: h_inst}
        epoch = (h_inst.market.key, 1, 2)
        pair = {
            'id': 'p1', 'maker_phase': 'HEDGE_PENDING', 'hedge_attempts': 1,
            'ws_epochs': [list(epoch)], 'hedge_ws_epoch': list(epoch),
            'hedge_retry_watermark': {
                'cid': 'ioc-1', 'attempt': 1, 'ws_session': 'sess-1', 'phase3_version': 7,
                'epoch': list(epoch), 'ws_revision': 10, 'confirm_clock': '100.400',
                'ioc_book_exchange_at': '100.000', 'confirm_ws_exchange_at': '101.000',
            },
        }
        eng._set_hedge_retry_confirm_mono('p1', 'ioc-1', 500.0)

        # WS 判定
        self.assertFalse(eng._ws_token_satisfies_retry_watermark(pair, h_inst, _book(100.45, 101.1), BookToken((epoch,), (100.45,), (10,)), pair['hedge_retry_watermark']))
        self.assertFalse(eng._ws_token_satisfies_retry_watermark(pair, h_inst, _book(100.39, 101.1), BookToken((epoch,), (100.39,), (11,)), pair['hedge_retry_watermark']))
        self.assertTrue(eng._ws_token_satisfies_retry_watermark(pair, h_inst, _book(100.45, 101.1), BookToken((epoch,), (100.45,), (11,)), pair['hedge_retry_watermark']))

        # Codex R1 P1 #1/#2：REST 严守完整水位、进程内 confirm_mono、以及严格 > max(ioc_ex, confirm_ws_ex)！
        # ioc=100, confirm_ws=101, rest=101 -> 重复确认时 WS 时间戳必须拒绝！
        self.assertEqual(
            eng._rest_book_satisfies_retry_watermark(pair, h_inst, _book(100.45, 101.000), pair['hedge_retry_watermark'], req_start_mono=500.1),
            (False, 'rest_exchange_ts_not_advanced'),
        )
        # rest=101.001 > max(100, 101) -> 放行
        self.assertEqual(
            eng._rest_book_satisfies_retry_watermark(pair, h_inst, _book(100.45, 101.001), pair['hedge_retry_watermark'], req_start_mono=500.1),
            (True, 'ok'),
        )
        # 缺失水位或丢失进程内 confirm_mono（如跨重启）-> 必须 fail-closed 拒绝！
        self.assertEqual(
            eng._rest_book_satisfies_retry_watermark(pair, h_inst, _book(100.45, 102.0), None, req_start_mono=500.1),
            (False, 'missing_watermark'),
        )
        eng._hedge_retry_confirm_monos.clear()
        self.assertEqual(
            eng._rest_book_satisfies_retry_watermark(pair, h_inst, _book(100.45, 102.0), pair['hedge_retry_watermark'], req_start_mono=500.1),
            (False, 'pre_confirm_rest'),
        )
        # session 不匹配 -> 拒绝
        eng._set_hedge_retry_confirm_mono('p1', 'ioc-1', 500.0)
        bad_sess = dict(pair['hedge_retry_watermark'], ws_session='other-sess')
        self.assertEqual(
            eng._rest_book_satisfies_retry_watermark(pair, h_inst, _book(100.45, 102.0), bad_sess, req_start_mono=500.1),
            (False, 'session_or_version_mismatch'),
        )
        # Codex R2 P1 #1：REST 缺失 exchange_at 时绝不可回退 received_at 放行！
        no_exch_rest = Book([['100', '50']], [['100', '50']], 102.0, None)
        self.assertEqual(
            eng._rest_book_satisfies_retry_watermark(pair, h_inst, no_exch_rest, pair['hedge_retry_watermark'], req_start_mono=500.1),
            (False, 'missing_exchange_at'),
        )
        # Codex R2 P1 #5：WS 判定缺失 confirm_clock 必须拒绝，绝不可仅凭 revision 增长放行！
        no_clk_wm = dict(pair['hedge_retry_watermark'])
        no_clk_wm.pop('confirm_clock')
        self.assertFalse(
            eng._ws_token_satisfies_retry_watermark(pair, h_inst, _book(100.45, 101.1), BookToken((epoch,), (100.45,), (11,)), no_clk_wm)
        )

    def test_ioc_retry_rejects_unadvanced_ws_uses_fresh_rest_across_off_shadow_live_and_all_3_checkpoints(self):
        for mode in ('off', 'shadow', 'live'):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {'CROSSEX_OPTW_STALE_PREFETCH_MODE': mode}):
                    world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
                    try:
                        res = pair['maker_reservation']
                        now0 = eng.clock()
                        ioc1_exch = now0 - 0.4
                        ws.book = _book(now0 - 0.3, ioc1_exch, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                        pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=ioc1_exch, cid='ioc-1-miss')
                        self.assertEqual((pair['maker_phase'], pair['hedge_attempts']), ('HEDGE_PENDING', 1))
                        self.assertEqual(pair['hedge_retry_watermark']['ws_revision'], 10)

                        # 注入 IOC#1 前旧预取缓存：绝不可复用
                        gen = eng._ensure_stale_order_gen(pair, create=True)
                        pre_book = _book(now0 - 0.05, now0 - 0.05, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                        eng._stale_prefetch_cache[gen] = SimpleNamespace(
                            book=pre_book, adverse=False, gen=gen, pair_id=pair['id'],
                            maker_cid=str(pair.get('maker_cid') or ''), market_key=h_inst.market.key,
                            ws_session=eng.ws_session, phase3_version=eng.phase3_version,
                            expected_epoch=h_epoch, fetched_mono=time.monotonic() - 0.1, sync_token=None,
                        )

                        world.now = now0 + 0.05
                        t_retry = eng.clock()
                        ws.maker_book = _book(t_retry - 0.01, t_retry - 0.01, bid=str(res['maker_price']), ask=str(res['maker_price']), qty='50')
                        fresh_rest = _book(t_retry, t_retry - 0.01, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')

                        rest_calls = []
                        def fake_fetch(insts, **kw):
                            rest_calls.append(tuple(i.market.key for i in insts))
                            return [fresh_rest for _ in insts]

                        with patch.object(eng, 'fetch_opening_books', side_effect=fake_fetch):
                            work = eng._step_maker(pair)
                        self.assertEqual(rest_calls, [(h_inst.market.key,)])
                        self.assertIsNotNone(work)
                        self.assertGreaterEqual(eng._ws_stale_prefetch['causal_retry_ws_rejected'], 1)
                        self.assertEqual(eng._ws_stale_prefetch['causal_retry_rest_ok'], 1)
                        self.assertEqual(eng._ws_stale_prefetch.get('live_hedge_cache_rescued', 0), 0)
                    finally:
                        world.close()

    def test_partial_fill_ioc1_triggers_causal_refresh_and_hedges_remaining_gap(self):
        with TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'CROSSEX_OPTW_STALE_PREFETCH_MODE': 'off'}):
                world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
                try:
                    res = pair['maker_reservation']
                    h_leg = res['hedge_leg']
                    full_qty = dec(pair['M_final'])
                    half_qty = (full_qty / 2).quantize(dec('0.01'))
                    hedge_venue = world.venues[h_leg]
                    orig_place = hedge_venue.place
                    placed_count = [0]
                    def partial_first_place(order, before_send):
                        oid = orig_place(order, before_send)
                        if order.get('role') == 'hedge_open':
                            placed_count[0] += 1
                            if placed_count[0] == 1:
                                hedge_venue.orders[oid]['filled'] = str(half_qty)
                                hedge_venue.quantity = half_qty
                        return oid
                    with patch.object(hedge_venue, 'place', side_effect=partial_first_place):
                        work1 = eng._step_maker(pair)
                    self.assertIsNotNone(work1)
                    world.store.pair(pair)
                    eng._poll_maker_work(pair, work1)
                    pair = world.store.get_pair(pair['id'])
                    self.assertEqual(pair['maker_phase'], 'HEDGE_PENDING')
                    self.assertEqual(pair['hedge_attempts'], 1)
                    self.assertEqual(dec(pair['H_filled']), half_qty)

                    world.now = eng.clock() + 0.05
                    t_retry = eng.clock()
                    ws.maker_book = _book(t_retry, t_retry, bid=str(res['maker_price']), ask=str(res['maker_price']), qty='50')
                    fresh_rest = _book(t_retry, t_retry - 0.01, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                    rest_calls = []
                    def fetch_rest(insts, **kw):
                        rest_calls.append(len(insts))
                        return [fresh_rest for _ in insts]
                    with patch.object(eng, 'fetch_opening_books', side_effect=fetch_rest):
                        work2 = eng._step_maker(pair)
                    self.assertEqual(rest_calls, [1])
                    self.assertIsNotNone(work2)
                    self.assertEqual(dec(work2[0]['quantity']), full_qty - half_qty)
                finally:
                    world.close()

    def test_ioc_retry_uses_ws_directly_when_revision_advances_post_confirm(self):
        with TemporaryDirectory() as tmp:
            world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
            try:
                res = pair['maker_reservation']
                now0 = eng.clock()
                pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=now0 - 0.3, cid='ioc-1-adv')

                world.now = now0 + 0.05
                t1 = eng.clock()
                ws.rev = 11
                ws.book = _book(t1, t1 - 0.01, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                ws.maker_book = _book(t1, t1 - 0.01, bid=str(res['maker_price']), ask=str(res['maker_price']), qty='50')
                with patch.object(eng, 'fetch_opening_books', side_effect=AssertionError('must not fetch REST when WS advanced')):
                    work = eng._step_maker(pair)
                self.assertIsNotNone(work)
                self.assertGreaterEqual(eng._ws_stale_prefetch['causal_retry_ws_advanced'], 1)
            finally:
                world.close()

    def test_ioc_retry_rejects_regressed_or_duplicate_rest_and_clears_watermark_on_exit(self):
        # Codex R1 P2 #7：选价/盘口失败直接转 REDUCING 时必须一并清理持久化水位与单调锚！
        with TemporaryDirectory() as tmp:
            world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
            try:
                res = pair['maker_reservation']
                now0 = eng.clock()
                ioc1_exch = now0 - 0.3
                ws.book = _book(now0 - 0.2, ioc1_exch, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=ioc1_exch, cid='ioc-1-dup')
                self.assertIn('hedge_retry_watermark', pair)

                dup_rest = _book(eng.clock(), ioc1_exch, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                with patch.object(eng, 'fetch_opening_books', return_value=[dup_rest]):
                    eng._step_maker(pair)
                self.assertEqual(pair['maker_phase'], 'REDUCING')
                self.assertNotIn('hedge_retry_watermark', pair)
                self.assertIsNone(eng._get_hedge_retry_confirm_mono(pair['id'], 'ioc-1-dup'))
                self.assertEqual(eng._ws_stale_prefetch['causal_retry_rest_rejected'], 1)
            finally:
                world.close()

    def test_ioc_retry_post_db_switch_to_higher_sell_notional_ws_and_epoch_rotation_both_fail_closed(self):
        # Codex R1 P1 #3 & P1 #5：
        # 1) DB 后 REST 路径下若 WS 换代抛 book_epoch，绝不可吞异常回退旧 REST！
        # 2) DB 后 WS 路径下若 WS 在 recheck_reserved_release 期间换代，必须拦截拒发！
        # 3) DB 后切回更高卖价 WS 致 sell_exec_usd 上升，必须 fail-closed 拒发！
        with TemporaryDirectory() as tmp:
            world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
            try:
                res = pair['maker_reservation']
                self.assertEqual(res['hedge_leg'], 1)
                now0 = eng.clock()
                ioc1_exch = now0 - 0.3
                lim_px = dec(res['hedge_limit_price'])
                ws.book = _book(now0 - 0.2, ioc1_exch, bid=str(lim_px), ask=str(lim_px), qty='50')
                pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=ioc1_exch, cid='ioc-1-sell')

                world.now = now0 + 0.05
                t_retry = eng.clock()
                ws.maker_book = _book(t_retry, t_retry, bid=str(res['maker_price']), ask=str(res['maker_price']), qty='50')
                fresh_rest = _book(t_retry, t_retry - 0.01, bid=str(lim_px), ask=str(lim_px), qty='50')
                higher_sell_ws = _book(t_retry + 0.01, t_retry, bid=str(lim_px + dec('5')), ask=str(lim_px + dec('5')), qty='50')

                orig_recheck = eng.limits.recheck_reserved_release
                def flip_ws_after_db(*args, **kwargs):
                    out = orig_recheck(*args, **kwargs)
                    ws.rev = 11
                    ws.book = higher_sell_ws
                    return out

                with patch.object(eng, 'fetch_opening_books', return_value=[fresh_rest]), \
                     patch.object(eng.limits, 'recheck_reserved_release', side_effect=flip_ws_after_db):
                    eng._step_maker(pair)
                self.assertGreaterEqual(eng._ws_stale_prefetch['causal_retry_post_db_sell_reject'], 1)
                hedge_sent = [o for o in eng.executor.orders(pair_id=pair['id']) if o.get('role') == 'hedge_open' and o['cid'] != 'ioc-1-sell']
                self.assertTrue(all(o['state'] == 'UNSENT' for o in hedge_sent))
            finally:
                world.close()

        # Case 2 (Codex R1 P1 #5): WS 路径下，recheck_reserved_release 期间发生 WS epoch 换代 -> 必须拒发！
        with TemporaryDirectory() as tmp:
            world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
            try:
                res = pair['maker_reservation']
                now0 = eng.clock()
                pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=now0 - 0.3, cid='ioc-1-ep')
                world.now = now0 + 0.05
                t1 = eng.clock()
                ws.rev = 11
                ws.book = _book(t1, t1 - 0.01, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                ws.maker_book = _book(t1, t1 - 0.01, bid=str(res['maker_price']), ask=str(res['maker_price']), qty='50')

                orig_recheck = eng.limits.recheck_reserved_release
                def rotate_epoch_during_db(*args, **kwargs):
                    out = orig_recheck(*args, **kwargs)
                    ws.epoch = (h_inst.market.key, 9, 1)  # DB 复核期间发生 WS 换代
                    return out

                with patch.object(eng.limits, 'recheck_reserved_release', side_effect=rotate_epoch_during_db):
                    eng._step_maker(pair)
                self.assertEqual(pair['maker_phase'], 'REDUCING')
                self.assertEqual(pair['hedge_rejection']['reason'], 'book_epoch')
                hedge_sent = [o for o in eng.executor.orders(pair_id=pair['id']) if o.get('role') == 'hedge_open' and o['cid'] != 'ioc-1-ep']
                self.assertTrue(all(o['state'] == 'UNSENT' for o in hedge_sent))
            finally:
                world.close()

        # Case 3 (Codex R1 P1 #3 + R2 P1 #2): _try_causal_ws_upgrade 遇 book_epoch 与 inactive_book 必须向上传播，绝不吞掉回退 REST！
        with TemporaryDirectory() as tmp:
            world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
            try:
                ws.force_read_error = 'book_epoch'
                lim = eng.opening_limits.restricted(pair['config_at_open']['values'])
                with self.assertRaises(AdmissionError) as ctx:
                    eng._try_causal_ws_upgrade(pair, h_inst, lim, h_epoch, None, require_causal=False)
                self.assertEqual(ctx.exception.reason, 'book_epoch')
                ws.force_read_error = 'inactive_book'
                ws.status = 'inactive_book'
                with self.assertRaises(AdmissionError) as ctx2:
                    eng._try_causal_ws_upgrade(pair, h_inst, lim, h_epoch, None, require_causal=False)
                self.assertEqual(ctx2.exception.reason, 'book_epoch')
            finally:
                world.close()

        # Case 4 (Codex R2 P1 #4): DB 复核期间对冲腿退出 ws_markets，即使旧 WS 仍可读也必须拒发！
        with TemporaryDirectory() as tmp:
            world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
            try:
                res = pair['maker_reservation']
                now0 = eng.clock()
                pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=now0 - 0.3, cid='ioc-1-lateunsub')
                world.now = now0 + 0.05
                t1 = eng.clock()
                ws.rev = 11
                ws.book = _book(t1, t1 - 0.01, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                ws.maker_book = _book(t1, t1 - 0.01, bid=str(res['maker_price']), ask=str(res['maker_price']), qty='50')
                orig_recheck = eng.limits.recheck_reserved_release
                def unsub_during_db(*args, **kwargs):
                    out = orig_recheck(*args, **kwargs)
                    eng.ws_markets.pop(h_inst.market.key, None)
                    return out
                with patch.object(eng.limits, 'recheck_reserved_release', side_effect=unsub_during_db):
                    eng._step_maker(pair)
                self.assertEqual(pair['maker_phase'], 'REDUCING')
                self.assertEqual(pair['hedge_rejection']['reason'], 'book_epoch')
            finally:
                world.close()

    def test_unsubscribed_ws_hedge_leg_cannot_bypass_causal_retry_via_other_rest(self):
        # Codex R1 P1 #4 + R2 P1 #3：已绑定 WS 水位的对冲腿（即使仅剩水位 epoch 或降级 phase3_mode<2）退订后绝不可走普通 REST 绕过！
        with TemporaryDirectory() as tmp:
            world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
            try:
                now0 = eng.clock()
                pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=now0 - 0.3, cid='ioc-1-unsub')
                pair.pop('ws_epochs', None)
                pair.pop('hedge_ws_epoch', None)
                eng.ws_markets.pop(h_inst.market.key, None)
                with patch.object(eng, 'fetch_opening_books', side_effect=AssertionError('must not bypass causal retry via other REST')):
                    eng._step_maker(pair)
                self.assertEqual(pair['maker_phase'], 'REDUCING')
                self.assertEqual(eng._ws_stale_prefetch['causal_retry_ws_unsubscribed'], 1)
            finally:
                world.close()

        # Codex R3 P1 #2：纯 REST 对冲腿（无 ws_epochs/hedge_ws_epoch 且不在 ws_markets）在 mode 1/2 下绝不可被误写水位阻断 IOC#2！
        for rest_mode in (1, 2):
            with self.subTest(rest_mode=rest_mode), TemporaryDirectory() as tmp:
                world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
                try:
                    res = pair['maker_reservation']
                    pair.pop('ws_epochs', None)
                    pair.pop('hedge_ws_epoch', None)
                    eng.ws_markets.pop(h_inst.market.key, None)
                    eng.phase3_mode = rest_mode
                    now0 = eng.clock()
                    world.store.set_meta(
                        'phase3_runtime',
                        {'mode': rest_mode, 'version': 1, 'source': 'admin_api', 'updated_at': float(now0)},
                    )
                    pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=now0 - 0.3, cid=f'ioc-1-rest-{rest_mode}')
                    self.assertNotIn('hedge_retry_watermark', pair)
                    self.assertEqual(eng._active_hedge_retry_watermark(pair, h_inst), (False, None))
                    world.now = now0 + 0.05
                    t_r = eng.clock()
                    fresh_rest = _book(t_r, t_r - 0.01, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                    m_fresh = _book(t_r, t_r - 0.01, bid=str(res['maker_price']), ask=str(res['maker_price']), qty='50')
                    ws.maker_book = m_fresh
                    with patch.object(eng, 'fetch_opening_books', side_effect=lambda insts, **kw: [fresh_rest if i == h_inst else m_fresh for i in insts]):
                        work = eng._step_maker(pair)
                    self.assertIsNotNone(work)
                finally:
                    world.close()

    def test_try_causal_ws_upgrade_rereads_on_stale_to_fresh_race(self):
        # Codex R3 P1 #1：_try_causal_ws_upgrade 首次读 book_stale 但二次核验为 fresh 时必须重读并采纳新 WS，绝不竞态回退旧 REST！
        with TemporaryDirectory() as tmp:
            world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
            try:
                now0 = eng.clock()
                pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=now0 - 0.3, cid='ioc-1-race')
                lim = eng.opening_limits.restricted(pair['config_at_open']['values'])
                adv_ws = _book(now0 + 0.05, now0 + 0.04, bid='1', ask='2', qty='50')
                ws.rev = 11
                ws.book = adv_ws
                ws.status = 'fresh'
                calls = [0]
                orig_read = ws.read_books
                def stale_then_fresh(*args, **kwargs):
                    calls[0] += 1
                    if calls[0] == 1:
                        return None, 'book_stale'
                    return orig_read(*args, **kwargs)
                with patch.object(ws, 'read_books', side_effect=stale_then_fresh):
                    got = eng._try_causal_ws_upgrade(pair, h_inst, lim, h_epoch, pair['hedge_retry_watermark'], require_causal=True)
                self.assertIs(got, adv_ws)
                self.assertEqual(calls[0], 2)
            finally:
                world.close()

    def test_mode_off_does_not_expand_rest_bridge_to_ioc1(self):
        with TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'CROSSEX_OPTW_STALE_PREFETCH_MODE': 'off'}):
                world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
                try:
                    self.assertEqual(pair['hedge_attempts'], 0)
                    ws.status = 'contract_quiet'
                    with patch.object(eng, 'fetch_opening_books', side_effect=AssertionError('IOC#1 must not bridge REST when mode=off')):
                        eng._step_maker(pair)
                    self.assertEqual(pair['maker_phase'], 'REDUCING')
                finally:
                    world.close()

    def test_ioc_retry_unsent_reprice_respects_single_sync_fetch_budget_and_unknown_goes_recovery(self):
        with TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'CROSSEX_OPTW_STALE_PREFETCH_MODE': 'off'}):
                world, eng, pair, h_inst, m_inst, ws, h_epoch = self._make_phase3_retry_world(tmp)
                try:
                    res = pair['maker_reservation']
                    now0 = eng.clock()
                    ioc1_exch = now0 - 0.3
                    ws.book = _book(now0 - 0.2, ioc1_exch, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')
                    pair = self._simulate_ioc1_terminal_and_bind(world, eng, pair, h_inst, ws, ioc1_exch=ioc1_exch, cid='ioc-1-budget')

                    world.now = now0 + 0.05
                    t_retry = eng.clock()
                    ws.maker_book = _book(t_retry, t_retry, bid=str(res['maker_price']), ask=str(res['maker_price']), qty='50')
                    fresh_rest = _book(t_retry, t_retry - 0.01, bid=str(res['hedge_limit_price']), ask=str(res['hedge_limit_price']), qty='50')

                    orig_rel = eng._maker_release
                    rel_calls = [0]
                    def fail_once_release(*args, **kwargs):
                        rel_calls[0] += 1
                        if rel_calls[0] == 1:
                            raise ValueError('maker_adverse_book')
                        return orig_rel(*args, **kwargs)

                    rest_calls = []
                    def count_fetch(insts, **kw):
                        rest_calls.append(len(insts))
                        return [fresh_rest for _ in insts]

                    with patch.object(eng, 'fetch_opening_books', side_effect=count_fetch), \
                         patch.object(eng, '_maker_release', side_effect=fail_once_release):
                        work = eng._step_maker(pair)
                    self.assertEqual(rel_calls[0], 2)
                    self.assertEqual(len(rest_calls), 1)
                    self.assertIsNotNone(work)

                    world.store.pair(pair)
                    unk_cid = work[0]['cid']
                    unk_row = dict(eng.executor.order(unk_cid), state='UNKNOWN')
                    world.store.save_order(unk_row, 'UNKNOWN')
                    pair = world.store.get_pair(pair['id'])
                    with patch.object(eng.executor, 'poll_order_once', return_value=unk_row):
                        eng._poll_maker_work(pair, [unk_row])
                    pair_after = world.store.get_pair(pair['id'])
                    self.assertEqual(pair_after['maker_phase'], 'RECOVERY')
                    self.assertNotIn('hedge_retry_watermark', pair_after)
                finally:
                    world.close()


if __name__ == '__main__':
    unittest.main()

"""P0 残仓全量平仓、退避期 SQLite 写放大抑制与 Admin 手动平单接口回归测试。"""
from contextlib import closing
from dataclasses import replace
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

from round15_simulator import ProgramWorld
from tools.crossex_exec import api
from tools.crossex_exec.api_data import JournalView
from tools.crossex_exec.management import write_route
from tools.crossex_exec.transport import APIError
from tools.crossex_exec.trigger_bus import WakeHub
from tools.fill_sim.core import Book, dec


class _VenueTape:
    def __init__(self, world):
        self.world = world
        self.events = []
        self.order = None
        self.cancelled = self.bounce = self.reject = False
        self.venue = world.venues[0]
        self.place_original = self.venue.place
        self.venue.place = self.place
        self.detail_original = self.venue.detail
        self.venue.detail = self.detail
        self.venue.cancel = self.cancel

    def place(self, order, before_send=None):
        if order.get('role') != 'maker_open':
            return self.place_original(order, before_send)
        if before_send:
            before_send()
            before_send.on_send()
        self.order = order.copy()
        self.events.append(('place', order['cid']))
        if self.reject:
            error = APIError('rejected')
            error.post_only_cancelled = self.bounce
            raise error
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
        self.events.append(('detail', order['cid']))
        filled = self.venue.orders.get(order['cid'], {}).get('filled', '0')
        return dict(oid=order['cid'], filled=filled,
                    average_price='100' if dec(filled) > 0 else None, rejected=False,
                    venue_state='CANCELLED' if self.cancelled or self.bounce else 'OPEN',
                    terminal=self.cancelled or self.bounce, post_only_cancelled=self.bounce)

    def cancel(self, order):
        self.events.append(('cancel', order['cid']))
        self.cancelled = True


def _reserve(world):
    world.open()
    pairs = list(world.store.iter_pairs())
    assert pairs
    return pairs[-1]


def _step(world, pair, delay=.26):
    world.now += delay
    world.engine.step_maker()
    return world.store.get_pair(pair['id'])


API_TOKEN = 'test-read-token-abc123'
ADMIN_TOKEN = 'test-admin-token-xyz789'


def _make_world(directory, *, live=True, min_notional='5', qty_step='1', min_qty='1',
                max_qty=None, price='0.07057', multiplier=None):
    world = ProgramWorld(path=Path(directory) / 'exec.db')
    world.engine.live = live
    px = dec(price)
    world.prices = world.entry_prices = [px, px + dec('0.0005')]
    for idx, inst in enumerate(world.instruments):
        inst.spec = replace(
            inst.spec,
            min_notional=str(min_notional),
            qty_step=str(qty_step),
            min_qty=str(min_qty),
            max_qty=str(max_qty) if max_qty is not None else None,
        )
        inst.tick = '0.00001'
        if multiplier is not None and idx == 1:
            inst.quantity_multiplier = str(multiplier)
    world.market.books = lambda instruments: [
        Book([[str(world.prices[n]), '10000']], [[str(world.prices[n] + dec('0.0001')), '10000']],
             world.now, world.now)
        for inst in instruments
        for n in [int(inst.market.exchange == 'bitget')]
    ]
    return world


def _make_desk(directory):
    world = ProgramWorld(path=Path(directory) / 'desk.db')
    world.prices = world.entry_prices = [dec(100), dec('100.31')]
    world.instruments[1].spec = replace(world.instruments[1].spec, min_notional='3')
    world.market.books = lambda instruments: [
        Book([[str(world.prices[n]), '20']], [[str(world.prices[n] + dec('.08')), '20']],
             world.now, world.now)
        for inst in instruments
        for n in [int(inst.market.exchange == 'bitget')]
    ]
    world.engine.settings.update(dict(maker_enabled=1, convergence_fraction=.7), source='admin_api')
    world.advance()
    from types import SimpleNamespace
    world.accounts.maker_fee_snapshots = {
        world.instruments[0].market.key: SimpleNamespace(rate='0', captured_at=world.now)
    }
    world.engine.executor.confirm_timeout = 2
    return world, _VenueTape(world)


class DustFullCloseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _pair_with_remote(self, world, remote_remaining, *, pair_id='0123456789abcdef0123456789abcdef',
                          state='CLOSING', exit_reason='repair_failed', repair_stopped=True):
        insts = [i.dump() for i in world.instruments]
        book0 = Book([[str(world.prices[0]), '10000']], [[str(world.prices[0] + dec('0.0001')), '10000']],
                     world.now, world.now).to_dict()
        book1 = Book([[str(world.prices[1]), '10000']], [[str(world.prices[1] + dec('0.0001')), '10000']],
                     world.now, world.now).to_dict()
        pair = dict(
            id=pair_id, trigger_id='t-' + pair_id[:8], base='CC', state=state,
            opened_at=world.now - 30, instruments=insts,
            fill={'buy': {'notional': '0', 'vwap': str(world.prices[0])},
                  'sell': {'notional': '2.75223', 'vwap': str(world.prices[1])}, 'gross_bps': 0},
            funding=[{'next': world.now + 7200}, {'next': world.now + 7200}],
            remaining=list(remote_remaining), remote_remaining=list(remote_remaining),
            remote_captured_at=world.now, remote_pending=False,
            last_books=[book0, book1], last_good=[world.now, world.now],
            accounting_pending=False, funding_known=True, net_usd=None,
            exit_reason=exit_reason, repair_stopped=repair_stopped,
            single_failure=True, close_repair=True, next_close=0,
        )
        world.store.pair(pair)
        return pair

    def test_full_close_dust_below_min_notional_succeeds_while_partial_rejected(self):
        world = _make_world(self.tmp.name, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(world.close)
        pair = self._pair_with_remote(world, ['0', '39'])
        book = Book([['0.07057', '1000']], [['0.07067', '1000']], world.now, world.now)

        # 39 * 0.07067 ≈ $2.76 < $5 min_notional，但属于严格整腿清零 -> 允许生成 reduce_only 意图
        intent = world.engine.reduction_intent(pair, 1, 39, 13, book)
        self.assertTrue(intent['reduce_only'])
        self.assertEqual(intent['side'], 'buy')
        self.assertEqual(dec(intent['quantity']), dec('39'))

        # 部分减仓 38 < 39 -> 必须继续拒绝
        with self.assertRaisesRegex(ValueError, '^reduction_below_min_notional$'):
            world.engine.reduction_intent(pair, 1, 38, 13, book)

    def test_max_qty_truncation_and_non_step_remainder_refuse_full_close_exemption(self):
        # max_qty 截断：rem=39, max_qty=20 -> 不能清零，禁止豁免
        world1 = _make_world(self.tmp.name, min_notional='5', qty_step='1', min_qty='1', max_qty='20', price='0.07057')
        self.addCleanup(world1.close)
        pair1 = self._pair_with_remote(world1, ['0', '39'])
        book = Book([['0.07057', '1000']], [['0.07067', '1000']], world1.now, world1.now)
        with self.assertRaisesRegex(ValueError, '^reduction_below_min_notional$'):
            world1.engine.reduction_intent(pair1, 1, 39, 13, book)

        # 非整步长残仓：rem=39.5, step=1 -> 向下取整后剩 0.5 不可交易残量，禁止豁免
        d2 = Path(self.tmp.name) / 'w2'
        d2.mkdir()
        world2 = _make_world(d2, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(world2.close)
        pair2 = self._pair_with_remote(world2, ['0', '39.5'])
        with self.assertRaisesRegex(ValueError, '^reduction_below_min_notional$'):
            world2.engine.reduction_intent(pair2, 1, '39.5', 13, book)

    def test_multipliers_1000_and_0001_exact_native_full_close(self):
        # 两组均保证原生名义额 < min_notional(5)，真实验证跨倍率整腿全量豁免且部分减仓继续拒绝
        for tag, mult, rem_common, partial_common, step_native, px_native, expected_native in (
            ('m1000', '1000', '3000', '2000', '1', '0.5', '3'),       # 3 * 0.5 = $1.50 < $5
            ('m0001', '0.001', '0.039', '0.038', '1', '0.07057', '39'),  # 39 * 0.07057 = $2.75 < $5
        ):
            sub = Path(self.tmp.name) / tag
            sub.mkdir()
            world = _make_world(sub, min_notional='5', qty_step=step_native, min_qty=step_native,
                                price=px_native, multiplier=mult)
            self.addCleanup(world.close)
            pair = self._pair_with_remote(world, ['0', rem_common])
            common_px = dec(px_native) / dec(mult)
            book = Book([[str(common_px), '100000']], [[str(common_px * dec('1.001')), '100000']],
                        world.now, world.now)
            intent = world.engine.reduction_intent(pair, 1, rem_common, 10, book)
            self.assertEqual(dec(intent['quantity']), dec(expected_native))
            self.assertEqual(dec(intent['quantity']) * dec(mult), dec(rem_common))
            self.assertLess(dec(intent['quantity']) * dec(intent['price']), dec('5'))
            with self.assertRaisesRegex(ValueError, '^reduction_below_min_notional$'):
                world.engine.reduction_intent(pair, 1, partial_common, 10, book)

    def test_safe_single_leg_min_notional_repair_on_imbalanced_100_61_multilevel_and_convergence(self):
        # 1) 多档深度重算：前 39 @ 0.07057，后续 @ 0.06850，应迭代求解出 74（而非卡在 71/72）
        world = _make_world(self.tmp.name, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(world.close)
        pair = self._pair_with_remote(world, ['100', '61'])
        deep_bids = [['0.07057', '39'], ['0.06850', '200']]
        pair['last_books'][0] = Book(deep_bids, [['0.07067', '200']], world.now, world.now).to_dict()
        world.market.books = lambda instruments: [
            Book(deep_bids, [['0.07067', '200']], world.now, world.now)
            for _ in instruments
        ]
        intents = world.engine.repair_intents(pair, 13)
        self.assertEqual(len(intents), 1)
        qty = dec(intents[0]['quantity'])
        self.assertGreaterEqual(qty, dec('73'))
        self.assertLessEqual(qty, dec('76'))
        self.assertLess(abs(dec('39') - qty), dec('39'))
        self.assertGreaterEqual(qty * dec(intents[0]['price']), dec('5'))

        # 2) 端到端闭环：[100,61] -> [29,61] -> 全平 61 触发 [29,0] -> 全平 29 收尾 CLOSED
        d2 = Path(self.tmp.name) / 'conv'
        d2.mkdir()
        w2 = _make_world(d2, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(w2.close)
        p2 = self._pair_with_remote(w2, ['100', '61'])
        w2.venues[0].quantity = dec('100')
        w2.venues[1].quantity = dec('61')
        w2.store.save_order(dict(
            cid='c-open-0', pair_id=p2['id'], leg=0, instrument=p2['instruments'][0],
            side='buy', position_side='long', quantity='100', price='0.07057',
            reduce_only=False, state='TERMINAL', filled='100', vwap='0.07057', fee='0',
            accounting_pending=False,
        ), 'TERMINAL')
        w2.store.save_order(dict(
            cid='c-open-1', pair_id=p2['id'], leg=1, instrument=p2['instruments'][1],
            side='sell', position_side='short', quantity='61', price='0.07057',
            reduce_only=False, state='TERMINAL', filled='61', vwap='0.07057', fee='0',
            accounting_pending=False,
        ), 'TERMINAL')
        for _ in range(4):
            cur = w2.store.get_pair(p2['id'])
            if cur['state'] == 'CLOSED':
                break
            cur['next_close'] = 0
            w2.store.pair(cur)
            w2.engine.close_pair(cur, 'repair_failed')
        self.assertEqual(w2.store.get_pair(p2['id'])['state'], 'CLOSED')
        self.assertEqual([v.quantity for v in w2.venues], [0, 0])

        # 3) 买侧按最小净敞口优先（[61,100]，50 与 72 均合法时必须选 50 而非 72），
        #    以及 min_qty=40、[29,61] 时必须尝试 40/61 合法候选
        d3 = Path(self.tmp.name) / 'buymin'
        d3.mkdir()
        w3 = _make_world(d3, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(w3.close)
        p3 = self._pair_with_remote(w3, ['61', '100'])
        asks = [['0.07057', '39'], ['0.10500', '200']]
        p3['last_books'][1] = Book([['0.07047', '200']], asks, w3.now, w3.now).to_dict()
        w3.market.books = lambda instruments: [Book([['0.07047', '200']], asks, w3.now, w3.now) for _ in instruments]
        buy_intents = w3.engine.repair_intents(p3, 13)
        self.assertEqual(len(buy_intents), 1)
        self.assertLessEqual(dec(buy_intents[0]['quantity']), dec('50'))  # 绝不能选更大的 72

        d4 = Path(self.tmp.name) / 'minq'
        d4.mkdir()
        w4 = _make_world(d4, min_notional='5', qty_step='1', min_qty='40', price='0.07057')
        self.addCleanup(w4.close)
        p4 = self._pair_with_remote(w4, ['29', '61'])
        minq_intents = w4.engine.repair_intents(p4, 13)
        self.assertEqual(len(minq_intents), 1)
        self.assertEqual(dec(minq_intents[0]['quantity']), dec('61'))  # 全平 61 满足 |32-61|=29<32 且全量豁免

    def test_paired_close_reject_triggers_close_incomplete_and_zero_fill_still_escalates_bps(self):
        # 1) 双腿明确 REJECTED：提前 break 避免 3×6 笔重锤，且必须触发 close_incomplete 锁
        d1 = Path(self.tmp.name) / 'rej'
        d1.mkdir()
        w1 = _make_world(d1, min_notional='5', qty_step='1', min_qty='1', price='1')
        self.addCleanup(w1.close)
        p1 = self._pair_with_remote(w1, ['10', '10'], repair_stopped=False)
        p1['close_repair'] = False
        w1.store.pair(p1)
        w1.venues[0].quantity = w1.venues[1].quantity = dec('10')
        for leg, side, ps in ((0, 'buy', 'long'), (1, 'sell', 'short')):
            w1.store.save_order(dict(
                cid=f'p1-open-{leg}', pair_id=p1['id'], leg=leg, instrument=p1['instruments'][leg],
                side=side, position_side=ps, quantity='10', price='1',
                reduce_only=False, state='TERMINAL', filled='10', vwap='1', fee='0', accounting_pending=False,
            ), 'TERMINAL')
        sent_count = [0]
        def reject_both(order, before_send=None, lease=None):
            if before_send:
                before_send()
                before_send.on_send()
            sent_count[0] += 1
            raise APIError('rejected')
        w1.venues[0].place = w1.venues[1].place = reject_both
        w1.engine.close_pair(p1, 'manual_close')
        self.assertEqual(sent_count[0], 2)  # 仅发 1 轮（2 腿）即 break
        self.assertIn('close_incomplete', w1.engine.stops.reasons)
        self.assertFalse(w1.engine.can_open())

        # 2) 双腿 IOC 滑价零成交（非 REJECTED）：仍按 3 -> 13 -> 23 bps 递进 3 轮并告警 close_incomplete
        d2 = Path(self.tmp.name) / 'zf'
        d2.mkdir()
        w2 = _make_world(d2, min_notional='5', qty_step='1', min_qty='1', price='1')
        self.addCleanup(w2.close)
        p2 = self._pair_with_remote(w2, ['10', '10'], repair_stopped=False)
        p2['close_repair'] = False
        w2.store.pair(p2)
        w2.venues[0].quantity = w2.venues[1].quantity = dec('10')
        w2.fractions = [dec(0), dec(0)]
        for leg, side, ps in ((0, 'buy', 'long'), (1, 'sell', 'short')):
            w2.store.save_order(dict(
                cid=f'p2-open-{leg}', pair_id=p2['id'], leg=leg, instrument=p2['instruments'][leg],
                side=side, position_side=ps, quantity='10', price='1',
                reduce_only=False, state='TERMINAL', filled='10', vwap='1', fee='0', accounting_pending=False,
            ), 'TERMINAL')
        w2.engine.close_pair(p2, 'manual_close')
        red_prices = [dec(s['order']['price']) for s in w2.sends if s['order']['reduce_only'] and s['order']['leg'] == 0]
        self.assertEqual(len(red_prices), 3)
        self.assertGreater(red_prices[0], red_prices[1])
        self.assertGreater(red_prices[1], red_prices[2])
        self.assertIn('close_incomplete', w2.engine.stops.reasons)

    def test_close_pair_guards_nonterminal_and_exchange_reject_stays_locked(self):
        world = _make_world(self.tmp.name, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(world.close)
        pair = self._pair_with_remote(world, ['0', '39'])
        world.venues[1].quantity = dec('39')
        world.store.save_order(dict(
            cid='open-leg-1', pair_id=pair['id'], leg=1, instrument=pair['instruments'][1],
            side='sell', position_side='short', quantity='39', price='0.07057',
            reduce_only=False, state='TERMINAL', filled='39', vwap='0.07057', fee='0',
            accounting_pending=False,
        ), 'TERMINAL')

        # 场景 A：远端明确拒单 -> 保持 unhedged_position 锁与指数退避，绝不崩溃或放行开单
        orig_place = world.venues[1].place
        def reject_place(order, before_send=None, lease=None):
            if before_send:
                before_send()
                before_send.on_send()
            raise APIError('rejected')
        world.venues[1].place = reject_place
        world.engine.close_pair(pair, 'repair_failed')
        updated = world.store.get_pair(pair['id'])
        self.assertNotEqual(updated['state'], 'CLOSED')
        self.assertGreater(updated['next_close'], world.now)
        self.assertIn('unhedged_position', world.engine.stops.reasons)

        # 场景 B：若存在未确认 NONTERMINAL 减仓单，_close_pair 绝不生成新减仓 CID
        world.venues[1].place = orig_place
        world.store.save_order(dict(
            cid='pending-red-1', pair_id=pair['id'], leg=1, instrument=pair['instruments'][1],
            side='buy', position_side='short', quantity='39', price='0.071',
            reduce_only=True, state='UNKNOWN', filled='0', accounting_pending=True,
        ), 'UNKNOWN')
        before_sends = len(world.sends)
        updated['next_close'] = 0
        world.store.pair(updated)
        # 禁止 recover 把 pending-red-1 自动标终态，验证 _close_pair 内部防重守卫
        world.engine.executor.recover = lambda *a, **kw: None
        world.engine.close_pair(updated, 'repair_failed')
        self.assertEqual(len(world.sends), before_sends)
        self.assertIn('unknown_close', world.engine.stops.reasons)

    def test_maker_partial_fill_dust_reduces_and_closes_without_repair_stopped(self):
        world, tape = _make_desk(self.tmp.name)
        self.addCleanup(world.close)
        # 设置 min_notional=1.5，让部分成交 0.01 (< min_hedgeable_qty=.03, 名义 $1.00 < $1.50) 触发整腿清零豁免
        world.instruments[0].spec = replace(world.instruments[0].spec, min_notional='1.5')
        pair = _reserve(world)
        tape.match('.01')
        world.now += 1.1  # 触发 dust_timeout 撤单
        _step(world, pair)
        # CANCEL_PENDING -> TERMINAL -> REDUCING -> SETTLING -> DONE -> CLOSED
        for _ in range(10):
            cur = world.store.get_pair(pair['id'])
            if cur['state'] == 'CLOSED':
                break
            _step(world, cur, .3)
        final = world.store.get_pair(pair['id'])
        self.assertEqual(final['state'], 'CLOSED')
        self.assertFalse(final.get('repair_stopped'))
        self.assertEqual(final['exit_reason'], 'one_leg')
        self.assertEqual([v.quantity for v in world.venues], [0, 0])


class RecoveryBackoffWriteStormTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _setup_backoff_pair(self, world, *, next_close_offset=60):
        insts = [i.dump() for i in world.instruments]
        book0 = Book([[str(world.prices[0]), '10000']], [[str(world.prices[0] + dec('0.0001')), '10000']],
                     world.now, world.now).to_dict()
        book1 = Book([[str(world.prices[1]), '10000']], [[str(world.prices[1] + dec('0.0001')), '10000']],
                     world.now, world.now).to_dict()
        pid = 'abcdef0123456789abcdef0123456789'
        pair = dict(
            id=pid, trigger_id='t-storm', base='CC', state='CLOSING',
            opened_at=world.now - 30, instruments=insts,
            fill={'buy': {'notional': '0', 'vwap': str(world.prices[0])},
                  'sell': {'notional': '2.75', 'vwap': str(world.prices[1])}, 'gross_bps': 0},
            funding=[{'next': world.now + 7200}, {'next': world.now + 7200}],
            remaining=['0', '39'], remote_remaining=['0', '39'],
            remote_captured_at=world.now, remote_pending=False,
            last_books=[book0, book1], last_good=[world.now, world.now],
            accounting_pending=False, funding_known=True, net_usd=None,
            exit_reason='repair_failed', repair_stopped=True,
            single_failure=True, close_repair=True, next_close=world.now + next_close_offset,
            next_track=world.now + 9999,
        )
        world.store.save_order(dict(
            cid='storm-open-1', pair_id=pid, leg=1, instrument=insts[1],
            side='sell', position_side='short', quantity='39', price='0.07057',
            reduce_only=False, state='TERMINAL', filled='39', vwap='0.07057', fee='0',
            accounting_pending=False,
        ), 'TERMINAL')
        world.store.pair(pair)
        world.venues[1].quantity = dec('39')
        world.engine.last_reconcile = world.now
        world.engine.last_accounting_retry = world.now
        return pair

    def test_60s_backoff_100ms_ticks_eliminate_pair_upsert_and_throttle_events(self):
        world = _make_world(self.tmp.name)
        self.addCleanup(world.close)
        pair = self._setup_backoff_pair(world, next_close_offset=60)
        # 首次 tick 建立稳定快照（含一次 refresh_pair 可能的初始化）
        world.engine.tick()
        events_start = len([e for e in world.store.events() if e['kind'] == 'RECOVERY_ATTEMPT'])
        changes_start = world.store.db.total_changes

        # 推进 59 秒（590 次 100ms tick），都在 next_close 退避期内
        for _ in range(590):
            world.now += 0.1
            world.engine.tick()

        events_delta = len([e for e in world.store.events() if e['kind'] == 'RECOVERY_ATTEMPT']) - events_start
        changes_delta = world.store.db.total_changes - changes_start
        # 59s / 2.5s ≈ 23~24 次事件，而非 590 次；且 total_changes 应与事件数同量级（无 3×590=1770 次 pairs UPSERT）
        self.assertGreaterEqual(events_delta, 20)
        self.assertLessEqual(events_delta, 26)
        self.assertLessEqual(changes_delta, events_delta + 5)

        # 时钟回拨必须立刻重记，不永久抑制
        world.now -= 5.0
        before_rb = len([e for e in world.store.events() if e['kind'] == 'RECOVERY_ATTEMPT'])
        world.engine.tick()
        self.assertEqual(len([e for e in world.store.events() if e['kind'] == 'RECOVERY_ATTEMPT']), before_rb + 1)

        # next_close 变化必须立刻重记
        p_cur = world.store.get_pair(pair['id'])
        p_cur['next_close'] = world.now + 90
        world.store.pair(p_cur)
        before_nc = len([e for e in world.store.events() if e['kind'] == 'RECOVERY_ATTEMPT'])
        world.engine.tick()
        self.assertEqual(len([e for e in world.store.events() if e['kind'] == 'RECOVERY_ATTEMPT']), before_nc + 1)

    def test_restart_same_timestamp_tick_still_satisfies_i6(self):
        world = _make_world(self.tmp.name)
        self.addCleanup(world.close)
        pair = self._setup_backoff_pair(world, next_close_offset=60)
        # startup 调用 recover_pair(allow_backoff_throttle=False) 不占用 tick 节流窗口
        world.engine.recover_pair(pair)
        events_before = len(world.store.events())
        # 同时间戳立刻 tick() -> 必须发出 RECOVERY_ATTEMPT 满足 I6
        world.engine.tick()
        emitted = [e['kind'] for e in world.store.events()[events_before:]]
        self.assertIn('RECOVERY_ATTEMPT', emitted)

    def test_intent_or_pending_writes_never_throttled_and_halting_backoff_no_spam(self):
        world = _make_world(self.tmp.name)
        self.addCleanup(world.close)
        pair = self._setup_backoff_pair(world, next_close_offset=60)
        world.engine.tick()

        # 注入未落盘 INTENT -> 不得跳过恢复
        world.store.save_order(dict(
            cid='intent-1', pair_id=pair['id'], leg=1, instrument=pair['instruments'][1],
            side='buy', position_side='short', quantity='39', price='0.071',
            reduce_only=True, state='INTENT', filled='0', accounting_pending=True,
        ), 'INTENT')
        self.assertFalse(world.engine._is_backoff_idle(world.store.get_pair(pair['id']), world.now))

        # HALTING 退避期内 flatten_all('circuit_breaker') 不得重复重写 flatten_status，
        # 且 _tick() 连续 15 拍不得写入 15 条重复 RECOVERY_ATTEMPT
        world.store.set_meta('state', 'HALTING')
        world.engine.next_halt = world.now + 60
        first_status = dict(attempt_id='keep-me', verified=False, program_flat=False,
                            account_flat=False, external_positions={}, started_at=world.now - 1,
                            captured_at=None, reason='circuit_breaker')
        world.store.set_meta('flatten_status', first_status)
        changes_before = world.store.db.total_changes
        res = world.engine.flatten_all('circuit_breaker')
        self.assertEqual(res['attempt_id'], 'keep-me')
        self.assertEqual(world.store.db.total_changes, changes_before)

        # 去掉刚注入的 INTENT，让 HALTING 进入稳定退避验证 15 次 0.1s tick 节流
        world.store.save_order(dict(
            cid='intent-1', pair_id=pair['id'], leg=1, instrument=pair['instruments'][1],
            side='buy', position_side='short', quantity='39', price='0.071',
            reduce_only=True, state='UNSENT', filled='0', accounting_pending=False,
        ), 'UNSENT')
        halt_ev_before = len([e for e in world.store.events() if e['kind'] == 'RECOVERY_ATTEMPT'])
        for _ in range(15):
            world.now += 0.1
            world.engine.tick()
        halt_ev_after = len([e for e in world.store.events() if e['kind'] == 'RECOVERY_ATTEMPT'])
        self.assertEqual(halt_ev_after - halt_ev_before, 1)


class ManualCloseAdminAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _start_api(self, world, *, wake_hub=None, close_admin='default'):
        cfg = {
            'CROSSEX_EXEC_API_TOKEN': API_TOKEN,
            'CROSSEX_EXEC_ADMIN_TOKEN': ADMIN_TOKEN,
            'CROSSEX_EXEC_API_BIND': '127.0.0.1',
            'CROSSEX_STOP_FILE': str(Path(self.tmp.name) / 'STOP'),
        }
        cb = world.engine.manual_close_admin if close_admin == 'default' else close_admin
        service = api.APIService(cfg, world.path, None, wake_hub=wake_hub, close_admin=cb)
        server = api._Server(('127.0.0.1', 0), api._Handler)
        server.service = service
        port = server.server_address[1]
        thread = threading.Thread(target=service._serve, args=(server,), daemon=True)
        service.servers.append(server)
        service.threads.append(thread)
        thread.start()
        self.addCleanup(lambda: (service.close(), thread.join(timeout=2)))
        return port, cfg

    def _req(self, port, method, path, body=None, token=ADMIN_TOKEN):
        headers = {}
        if token is not None:
            headers['X-Api-Token'] = token
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
            headers['Content-Length'] = str(len(payload))
        with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=3)) as conn:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode('utf-8')
            return resp.status, json.loads(raw)

    def test_route_auth_validation_status_codes_and_idempotency(self):
        pid = '9e0322a9a6764c89afa08d8297a04918'
        self.assertEqual(write_route('POST', f'/api/v1/positions/{pid}/close'), ('positions', pid, 'close'))
        self.assertIsNone(write_route('POST', '/api/v1/positions/shortid/close'))
        self.assertIsNone(write_route('GET', f'/api/v1/positions/{pid}/close'))

        world = _make_world(self.tmp.name, live=True)
        self.addCleanup(world.close)
        hub = WakeHub()
        port, _ = self._start_api(world, wake_hub=hub)

        # 401 / 403 / 400 / 404
        st, _ = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'ok'}, token=None)
        self.assertEqual(st, 401)
        st, _ = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'ok'}, token=API_TOKEN)
        self.assertEqual(st, 403)
        st, _ = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': False, 'reason': 'ok'})
        self.assertEqual(st, 400)
        st, _ = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'bad\nline'})
        self.assertEqual(st, 400)
        st, _ = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'ok', 'allow_close_position_api': 'yes'})
        self.assertEqual(st, 400)
        st, body = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'missing'})
        self.assertEqual(st, 404)
        self.assertEqual(body['error'], 'pair_not_found')

        # 写入活跃仓位（处于 60s 退避期，且有既有 unhedged_position 锁）
        insts = [i.dump() for i in world.instruments]
        pair = dict(
            id=pid, trigger_id='t-1', base='CC', state='CLOSING',
            opened_at=world.now - 10, instruments=insts,
            fill={'buy': {'notional': '0', 'vwap': '0.07'}, 'sell': {'notional': '2.75', 'vwap': '0.07'}, 'gross_bps': 0},
            funding=[{'next': world.now + 7200}, {'next': world.now + 7200}],
            remaining=['0', '39'], remote_remaining=['0', '39'],
            last_books=[None, None], last_good=[world.now, world.now],
            accounting_pending=False, funding_known=True, net_usd=None,
            exit_reason='converged', repair_stopped=True, single_failure=True,
            close_attempts=3, next_close=world.now + 60,
        )
        world.store.pair(pair)
        world.engine.stops.add('unhedged_position', pid)

        seq0 = hub.wake_seq
        st1, b1 = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'operator close'})
        self.assertEqual(st1, 202)
        self.assertTrue(b1['accepted'])
        self.assertFalse(b1['idempotent'])
        self.assertEqual(b1['exit_reason'], 'manual_close')  # converged 升级为 manual_close
        self.assertGreater(hub.wake_seq, seq0)
        p1 = world.store.get_pair(pid)
        self.assertEqual(p1['next_close'], 0)
        self.assertEqual(p1['close_attempts'], 3)
        self.assertIn('unhedged_position', world.engine.stops.reasons)

        # 模拟一次失败重新进入退避，再次重复点击必须幂等且不得重置 next_close
        p1['next_close'] = world.now + 32
        world.store.pair(p1)
        st2, b2 = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'double click'})
        self.assertEqual(st2, 202)
        self.assertTrue(b2['idempotent'])
        self.assertEqual(b2['request_id'], b1['request_id'])
        self.assertEqual(world.store.get_pair(pid)['next_close'], world.now + 32)
        self.assertEqual(len([e for e in world.store.events() if e['kind'] == 'MANUAL_CLOSE_REQUESTED']), 1)

        # 锁被占用超时 -> 503
        holder_ready = threading.Event()
        release_holder = threading.Event()
        def hold_lock():
            with world.engine._coordinator_lock:
                holder_ready.set()
                release_holder.wait(timeout=2)
        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        holder_ready.wait(timeout=1)
        try:
            st_busy, _ = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'busy'})
            self.assertEqual(st_busy, 503)
        finally:
            release_holder.set()
            t.join(timeout=1)

        # CLOSED / HALTED / non-live -> 409
        p1 = world.store.get_pair(pid)
        p1['state'] = 'CLOSED'
        world.store.pair(p1)
        st_closed, b_closed = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'late'})
        self.assertEqual(st_closed, 409)
        self.assertEqual(b_closed['error'], 'pair_not_active')

    def test_manual_close_preserves_forced_exit_reason_and_refuses_shadow_or_halted(self):
        world = _make_world(self.tmp.name, live=False)
        self.addCleanup(world.close)
        pid = '11111111111111111111111111111111'
        with self.assertRaisesRegex(ValueError, '^live_required$'):
            world.engine.manual_close_admin(pid, confirm=True, reason='shadow test')

        world.engine.live = True
        world.store.set_meta('state', 'HALTED')
        with self.assertRaisesRegex(ValueError, '^engine_halted$'):
            world.engine.manual_close_admin(pid, confirm=True, reason='halted test')

        world.store.set_meta('state', 'RUNNING')
        insts = [i.dump() for i in world.instruments]
        world.store.pair(dict(
            id=pid, trigger_id='t-f', base='CC', state='CLOSING',
            opened_at=world.now - 10, instruments=insts,
            funding=[{'next': world.now + 7200}, {'next': world.now + 7200}],
            remaining=['0', '39'], remote_remaining=['0', '39'],
            last_books=[None, None], last_good=[world.now, world.now],
            exit_reason='loss_limit', next_close=world.now + 30,
        ))
        res = world.engine.manual_close_admin(pid, confirm=True, reason='force now')
        self.assertEqual(res['exit_reason'], 'loss_limit')
        self.assertEqual(world.store.get_pair(pid)['next_close'], 0)

    def test_manual_close_cancels_resting_maker_and_blocks_new_hedge(self):
        # 场景 1：RESTING 零成交 -> 立刻撤单，不发 hedge，收尾 exit_reason='manual_close'，API 投影为 unfilled_cancel
        d1 = Path(self.tmp.name) / 'm1'
        d1.mkdir()
        world1, tape1 = _make_desk(d1)
        self.addCleanup(world1.close)
        pair1 = _reserve(world1)
        world1.engine.manual_close_admin(pair1['id'], confirm=True, reason='cancel resting')
        for _ in range(6):
            cur = world1.store.get_pair(pair1['id'])
            if cur['state'] == 'CLOSED':
                break
            _step(world1, cur, .3)
        final1 = world1.store.get_pair(pair1['id'])
        self.assertEqual(final1['state'], 'CLOSED')
        self.assertEqual(final1['cancel_reason'], 'manual_close')
        self.assertEqual(final1['exit_reason'], 'manual_close')
        self.assertFalse(any(s['order'].get('role') == 'hedge_open' for s in world1.sends))
        view1 = JournalView(world1.path, {'CROSSEX_STOP_FILE': str(d1 / 'STOP')}, clock=lambda: world1.now)
        trades1 = view1.get('trades', {})
        self.assertEqual(trades1[0]['exit_reason'], 'manual')
        self.assertIs(trades1[0]['filled'], False)
        self.assertEqual(trades1[0]['cancel_reason'], 'manual_close')

        # 场景 2：Maker 部分成交后收到手动平单 -> 严禁发 Hedge 开仓单，直接转 REDUCING 平掉残仓，不误归类 unfilled_cancel
        d2 = Path(self.tmp.name) / 'm2'
        d2.mkdir()
        world2, tape2 = _make_desk(d2)
        self.addCleanup(world2.close)
        pair2 = _reserve(world2)
        tape2.match('.08')
        world2.engine.manual_close_admin(pair2['id'], confirm=True, reason='abort after fill')
        for _ in range(10):
            cur = world2.store.get_pair(pair2['id'])
            if cur['state'] == 'CLOSED':
                break
            _step(world2, cur, .3)
        final2 = world2.store.get_pair(pair2['id'])
        self.assertEqual(final2['state'], 'CLOSED')
        self.assertEqual(final2['exit_reason'], 'manual_close')
        self.assertFalse(any(s['order'].get('role') == 'hedge_open' for s in world2.sends))
        self.assertEqual([v.quantity for v in world2.venues], [0, 0])
        view2 = JournalView(world2.path, {'CROSSEX_STOP_FILE': str(d2 / 'STOP')}, clock=lambda: world2.now)
        trades2 = view2.get('trades', {})
        self.assertEqual(trades2[0]['exit_reason'], 'manual')
        self.assertIsNot(trades2[0]['filled'], False)

        # 场景 3：已进入 HEDGE_PENDING（无 pending_hedge_cid）收到手动平单 -> 严禁发新 Hedge，转 REDUCING 平仓
        d3 = Path(self.tmp.name) / 'm3'
        d3.mkdir()
        world3, tape3 = _make_desk(d3)
        self.addCleanup(world3.close)
        pair3 = _reserve(world3)
        tape3.match('.08')
        _step(world3, pair3)  # RESTING -> CANCEL_PENDING
        cur3 = _step(world3, world3.store.get_pair(pair3['id']), .3)  # CANCEL_PENDING -> HEDGE_PENDING
        self.assertEqual(cur3['maker_phase'], 'HEDGE_PENDING')
        world3.engine.manual_close_admin(pair3['id'], confirm=True, reason='stop before hedge')
        for _ in range(10):
            cur3 = world3.store.get_pair(pair3['id'])
            if cur3['state'] == 'CLOSED':
                break
            _step(world3, cur3, .3)
        final3 = world3.store.get_pair(pair3['id'])
        self.assertEqual(final3['state'], 'CLOSED')
        self.assertEqual(final3['exit_reason'], 'manual_close')
        self.assertFalse(any(s['order'].get('role') == 'hedge_open' for s in world3.sends))
        self.assertEqual([v.quantity for v in world3.venues], [0, 0])

    def test_manual_close_respects_program_scope_external_position_cap(self):
        world = _make_world(self.tmp.name, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(world.close)
        pid = '22222222222222222222222222222222'
        insts = [i.dump() for i in world.instruments]
        book0 = Book([[str(world.prices[0]), '10000']], [[str(world.prices[0] + dec('0.0001')), '10000']],
                     world.now, world.now).to_dict()
        book1 = Book([[str(world.prices[1]), '10000']], [[str(world.prices[1] + dec('0.0001')), '10000']],
                     world.now, world.now).to_dict()
        # 账户该腿远端总仓位 = 139（其中 100 为外部仓位，仅 39 为本 pair 开仓成交）
        world.venues[1].quantity = dec('139')
        world.store.save_order(dict(
            cid='prog-open-1', pair_id=pid, leg=1, instrument=insts[1],
            side='sell', position_side='short', quantity='39', price='0.07057',
            reduce_only=False, state='TERMINAL', filled='39', vwap='0.07057', fee='0',
            accounting_pending=False,
        ), 'TERMINAL')
        world.store.pair(dict(
            id=pid, trigger_id='t-ext', base='CC', state='CLOSING',
            opened_at=world.now - 10, instruments=insts,
            fill={'buy': {'notional': '0', 'vwap': '0.07057'}, 'sell': {'notional': '2.75', 'vwap': '0.07057'}, 'gross_bps': 0},
            funding=[{'next': world.now + 7200}, {'next': world.now + 7200}],
            remaining=['0', '39'], remote_remaining=['0', '39'],
            last_books=[book0, book1], last_good=[world.now, world.now],
            accounting_pending=False, funding_known=True, net_usd=None,
            exit_reason='repair_failed', repair_stopped=True, single_failure=True,
            close_repair=True, next_close=world.now + 60,
        ))
        world.engine.manual_close_admin(pid, confirm=True, reason='close owned 39 only')
        world.engine.tick()
        # 只能平掉程序归属的 39，外部 100 纹丝不动！
        self.assertEqual(world.venues[1].quantity, dec('100'))
        self.assertEqual(world.store.get_pair(pid)['state'], 'CLOSED')

    def test_register_resting_maker_stale_snapshot_cannot_wipe_manual_close_and_store_lock_bounded(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from tools.crossex_exec.__main__ import Phase3Coordinator

        # 1) 复现 Codex P0：开启 Phase 3 + ws_markets，让 _register_resting 真实修改快照并触发写回，
        #    验证 _register_resting_maker 绝不能用缓存的旧快照覆盖 manual_close_requested
        d1 = Path(self.tmp.name) / 'race'
        d1.mkdir()
        w1, _ = _make_desk(d1)
        self.addCleanup(w1.close)
        p1 = _reserve(w1)
        hedge_key = w1.instruments[p1['maker_reservation']['hedge_leg']].market.key
        w1.engine.phase3_mode = 2
        w1.engine.ws_markets = {hedge_key: w1.instruments[p1['maker_reservation']['hedge_leg']]}
        old_snapshot = w1.engine.active_maker_pair()
        w1.engine.ws_books = SimpleNamespace(
            bus=SimpleNamespace(register_hedge=lambda *a, **k: None, invalidate=lambda *a, **k: None)
        )
        w1.engine._ws_snapshot = lambda *a, **kw: ([None], SimpleNamespace(epochs=((hedge_key, 99, 99),)))
        coord = object.__new__(Phase3Coordinator)
        coord.engine = w1.engine
        coord.store = w1.store
        coord._safe_alert = lambda *a, **kw: None
        w1.engine.manual_close_admin(p1['id'], confirm=True, reason='concurrent cancel')
        self.assertTrue(w1.engine.active_maker_pair().get('manual_close_requested'))
        with patch('tools.crossex_exec.maker.require_reserved_book', return_value=None):
            coord._register_resting_maker(pair=old_snapshot, fetched=True)
        latest = w1.engine.active_maker_pair()
        self.assertEqual(latest.get('hedge_ws_epoch'), [hedge_key, 99, 99])  # 证明 _register_resting 确实写回了新字段
        self.assertTrue(latest.get('manual_close_requested'))
        self.assertEqual(latest.get('exit_reason'), 'manual_close')

        # 2) Store 锁被占用且存在待处理 floor 变更时，manual_close_admin 必须在截止时间内返回 TimeoutError，不被 _drain_floor_changes 阻塞
        import time
        d2 = Path(self.tmp.name) / 'slock'
        d2.mkdir()
        w2 = _make_world(d2, live=True)
        self.addCleanup(w2.close)
        pid = '33333333333333333333333333333333'
        w2.store._floor_state.pending[lambda keys: None] = {None}
        ready, release = threading.Event(), threading.Event()
        def hold_store():
            with w2.store.lock:
                ready.set()
                release.wait(timeout=0.4)
        th = threading.Thread(target=hold_store, daemon=True)
        th.start()
        ready.wait(timeout=1)
        t0 = time.monotonic()
        try:
            with self.assertRaisesRegex(TimeoutError, '^coordinator_busy$'):
                w2.engine.manual_close_admin(pid, confirm=True, reason='store busy', lock_timeout=0.05)
        finally:
            elapsed_busy = time.monotonic() - t0
            release.set()
            th.join(timeout=1)
        self.assertLess(elapsed_busy, 0.25)

        # 3) 路由内非 pair_not_found 的 KeyError 必须返回 503，绝不误报 404
        def buggy_close(*a, **kw):
            raise KeyError('corrupt_field')
        port, _ = self._start_api(w2, close_admin=buggy_close)
        st, body = self._req(port, 'POST', f'/api/v1/positions/{pid}/close', {'confirm': True, 'reason': 'x'})
        self.assertEqual(st, 503)
        self.assertEqual(body['error'], 'temporarily_unavailable')


class CrossExClosePositionAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_crossex_adapter_close_position_endpoint_detail_fallback_and_fail_closed(self):
        from tools.crossex_exec.adapters import CrossEx, checked_status

        calls = []
        class FakeHTTP:
            def __init__(self):
                self.mode = 'live'
                self.order_resp = {'order_id': '2243999000111222', 'text': ''}
                self.detail_not_found = False
                self.history_rows = [{
                    'order_id': '2243999000111222', 'text': '', 'symbol': 'ASTER_FUTURE_CC_USDT',
                    'state': 'FILLED', 'executed_qty': '39', 'executed_avg_price': '0.07105',
                }]
            def request(self, method, path, params=None, body=None, before_send=None, group='query', deadline=None, lease=None):
                calls.append((method, path, params, body))
                if before_send:
                    before_send()
                    if hasattr(before_send, 'on_send'):
                        before_send.on_send()
                if method == 'POST' and path == '/api/v4/crossex/position':
                    return self.order_resp
                if method == 'GET' and path.startswith('/api/v4/crossex/orders/'):
                    if self.detail_not_found:
                        raise APIError('not_found', http_status=422)
                    return self.history_rows[0]
                if method == 'GET' and path == '/api/v4/crossex/history_orders':
                    return self.history_rows
                if method == 'DELETE':
                    return {}
                raise AssertionError((method, path))

        http = FakeHTTP()
        http.trades_rows = [{
            'order_id': '2243999000111222', 'symbol': 'ASTER_FUTURE_CC_USDT',
            'transaction_id': 'tr-001', 'qty': '39', 'price': '0.07105',
            'fee': '0.00097', 'fee_coin': 'USDT', 'create_time': '1797149101000',
            'match_role': 'TAKER',
        }]
        orig_req = http.request
        def _req_with_trades(method, path, params=None, body=None, before_send=None, group='query', deadline=None, lease=None):
            if method == 'GET' and path == '/api/v4/crossex/history_trades':
                calls.append((method, path, params, body))
                return http.trades_rows
            return orig_req(method, path, params, body, before_send, group, deadline, lease)
        http.request = _req_with_trades

        adapter = CrossEx(http, mode='DUAL')
        intent = {
            'cid': 'ce-dust0001',
            'instrument': {'symbol': 'ASTER_FUTURE_CC_USDT', 'spec': {'quote': 'USDT'}},
            'side': 'buy', 'position_side': 'short', 'quantity': '39', 'price': '0.07106',
            'reduce_only': True, 'close_position_api': True, 'created_at': 1797149100.0,
        }
        # 1) place 走 POST /api/v4/crossex/position（不验 text == cid，支持空 text，返回 order_id）
        oid = adapter.place(intent)
        self.assertEqual(oid, '2243999000111222')
        self.assertEqual(calls[-1][0], 'POST')
        self.assertEqual(calls[-1][1], '/api/v4/crossex/position')
        self.assertEqual(calls[-1][3], {'symbol': 'ASTER_FUTURE_CC_USDT', 'position_side': 'SHORT'})

        # 2) SINGLE 模式下 position_side 为 NONE
        CrossEx(http, mode='SINGLE').place(intent)
        self.assertEqual(calls[-1][3], {'symbol': 'ASTER_FUTURE_CC_USDT', 'position_side': 'NONE'})

        # 3) reduce_only=False、非 bool、Bitget 合约或方向不一致均必须拒绝
        with self.assertRaisesRegex(ValueError, '^invalid_close_position_intent$'):
            adapter.place(dict(intent, reduce_only=False))
        with self.assertRaisesRegex(ValueError, '^invalid_close_position_intent$'):
            adapter.place(dict(intent, close_position_api='false'))
        with self.assertRaisesRegex(ValueError, '^invalid_close_position_intent$'):
            adapter.place(dict(intent, side='sell'))  # short 平仓必须为 buy
        bg_intent = dict(intent, instrument={'symbol': 'CCUSDT', 'market': {'exchange': 'bitget'}, 'spec': {'quote': 'USDT'}})
        with self.assertRaisesRegex(ValueError, '^invalid_close_position_intent$'):
            adapter.place(bg_intent)
        from tools.crossex_exec.adapters import Bitget
        with self.assertRaisesRegex(ValueError, '^invalid_close_position_intent$'):
            Bitget(http).place(bg_intent)

        # 4) cancel / fills 缺 oid 必须 fail-closed 抛 unknown
        with self.assertRaises(APIError) as ctx_c:
            adapter.cancel(intent)
        self.assertEqual(ctx_c.exception.kind, 'unknown')
        with self.assertRaises(APIError) as ctx_f:
            adapter.fills(intent)
        self.assertEqual(ctx_f.exception.kind, 'unknown')

        # 5) ACK 丢失（oid=None）：即使历史中存在同合约同方向非 ce-* 手工单也绝不启发式绑定，严格保持 UNKNOWN
        srv_row = {
            'order_id': '2243999000111222', 'text': '', 'symbol': 'ASTER_FUTURE_CC_USDT',
            'side': 'BUY', 'reduce_only': 'true', 'position_side': 'SHORT',
            'create_time': '1797149100500', 'state': 'FILLED', 'executed_qty': '39',
            'executed_avg_price': '0.07105',
        }
        http.history_rows = [srv_row]
        with self.assertRaises(APIError) as ctx_lost:
            adapter.detail(intent)
        self.assertEqual(ctx_lost.exception.kind, 'unknown')

        # 6) 有 oid 时 detail、history_orders 回退、以及真实 fills() 记账全闭环
        acked = dict(intent, oid=oid, filled='39')
        st = adapter.detail(acked)
        self.assertEqual(st['oid'], oid)
        http.detail_not_found = True
        st_hist = adapter.detail(acked)
        self.assertEqual(st_hist['filled'], '39')
        self.assertNotIn('text', calls[-1][2])
        self.assertEqual(calls[-1][2]['order_id'], oid)
        fill_summary = adapter.fills(acked)
        self.assertFalse(fill_summary['accounting_pending'])
        self.assertEqual(fill_summary['fee'], '0.00097')
        self.assertEqual(fill_summary['vwap'], '0.07105')

        # 7) checked_status 对 order_id 不匹配仍拒绝
        with self.assertRaises(APIError):
            checked_status(dict(srv_row, order_id='9999'), acked, gate=True)

    def test_engine_sole_ownership_gates_for_crossex_close_position_and_unknown_api_code(self):
        world = _make_world(self.tmp.name, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(world.close)
        world.engine.limits.scope = 'dedicated_account'
        # leg 0 是 binance (crossex)，leg 1 是 bitget
        insts = [i.dump() for i in world.instruments]
        book0 = Book([['0.07057', '10000']], [['0.07067', '10000']], world.now, world.now)
        book1 = Book([['0.07057', '10000']], [['0.07067', '10000']], world.now, world.now)
        pid = '44444444444444444444444444444444'
        world.venues[0].quantity = dec('39')
        pair = dict(
            id=pid, trigger_id='t-cp', base='CC', state='CLOSING',
            opened_at=world.now - 20, instruments=insts,
            funding=[{'next': world.now + 7200}, {'next': world.now + 7200}],
            remaining=['39', '0'], remote_remaining=['39', '0'], remote_raw_remaining=['39', '0'],
            remote_captured_at=world.now, remote_pending=False,
            last_books=[book0.to_dict(), book1.to_dict()], last_good=[world.now, world.now],
            exit_reason='repair_failed', repair_stopped=True,
        )
        world.store.pair(pair)

        # 1) 专属账户 CrossEx 独占残仓（raw == remote == local == 39）+ 新鲜快照 -> 标记 close_position_api=True
        i_ok = world.engine.reduction_intent(pair, 0, 39, 13, book0)
        self.assertTrue(i_ok.get('close_position_api'))

        # 1b) 低于 min_qty (minSize=50) 或低于 qty_step (rem=0.5 < step=1) 的独占残仓均允许用精确仓位走 POST /crossex/position
        p_minq = dict(pair)
        p_minq['instruments'] = [
            replace(world.instruments[0], spec=replace(world.instruments[0].spec, min_qty='50')).dump(),
            insts[1],
        ]
        i_minq = world.engine.reduction_intent(p_minq, 0, 39, 13, book0)
        self.assertTrue(i_minq.get('close_position_api'))

        p_substep = dict(pair, remaining=['0.5', '0'], remote_remaining=['0.5', '0'], remote_raw_remaining=['0.5', '0'])
        i_sub = world.engine.reduction_intent(p_substep, 0, dec('0.5'), 13, book0)
        self.assertTrue(i_sub.get('close_position_api'))
        self.assertEqual(i_sub['quantity'], '0.5')
        # 步长取整后低于 min_qty（rem=1.5, step=1, min_qty=1.1, min_notional=0.01）：reduction_intent 与 check_order 必须一致放行
        p_floor_minq = dict(
            pair,
            instruments=[
                replace(world.instruments[0], spec=replace(world.instruments[0].spec, qty_step='1', min_qty='1.1', min_notional='0.01')).dump(),
                insts[1],
            ],
            remaining=['1.5', '0'], remote_remaining=['1.5', '0'], remote_raw_remaining=['1.5', '0'],
        )
        world.store.pair(p_floor_minq)
        world.venues[0].quantity = dec('1.5')
        i_fmin = world.engine.reduction_intent(p_floor_minq, 0, dec('1.5'), 13, book0)
        self.assertTrue(i_fmin.get('close_position_api'))
        world.engine.check_order(i_fmin)
        world.store.pair(pair)
        world.venues[0].quantity = dec('39')

        # 1c) 共享账户（program_scope=True）默认禁用自动全平；仅经 Admin 手动平单显式传 allow_close_position_api=True 才放行该 pair
        world.engine.limits.scope = 'program'
        try:
            self.assertFalse(world.engine.reduction_intent(pair, 0, 39, 13, book0).get('close_position_api'))
            res1 = world.engine.manual_close_admin(pid, confirm=True, reason='normal manual close')
            self.assertFalse(res1['allow_close_position_api'])
            self.assertFalse(world.engine.reduction_intent(world.store.get_pair(pid), 0, 39, 13, book0).get('close_position_api'))
            res2 = world.engine.manual_close_admin(pid, confirm=True, reason='explicit dust close', allow_close_position_api=True)
            self.assertFalse(res2['idempotent'])
            self.assertTrue(res2['allow_close_position_api'])
            self.assertTrue(world.engine.reduction_intent(world.store.get_pair(pid), 0, 39, 13, book0).get('close_position_api'))
        finally:
            world.engine.limits.scope = 'dedicated_account'
            world.store.pair(pair)

        # 2) Bitget 腿绝不标记 close_position_api
        p_bg = dict(pair, remaining=['0', '39'], remote_remaining=['0', '39'], remote_raw_remaining=['0', '39'])
        i_bg = world.engine.reduction_intent(p_bg, 1, 39, 13, book1)
        self.assertFalse(i_bg.get('close_position_api'))

        # 3) 混合外部仓位（raw=139 != owned=39）与本地/远端不一致（local=39 != remote=30）均拒绝 close_position_api
        self.assertFalse(world.engine.reduction_intent(dict(pair, remote_raw_remaining=['139', '0']), 0, 39, 13, book0).get('close_position_api'))
        self.assertFalse(world.engine.reduction_intent(dict(pair, remaining=['39', '0'], remote_remaining=['30', '0'], remote_raw_remaining=['30', '0']), 0, 30, 13, book0).get('close_position_api'))

        # 4) 过期快照（>10s）与外部合约禁止（external.forbidden）绝不标记 close_position_api
        self.assertFalse(world.engine.reduction_intent(dict(pair, remote_captured_at=world.now - 15), 0, 39, 13, book0).get('close_position_api'))
        orig_forbidden = world.engine.external.forbidden
        world.engine.external.forbidden = lambda route, sym: sym == world.instruments[0].symbol
        try:
            self.assertFalse(world.engine.reduction_intent(pair, 0, 39, 13, book0).get('close_position_api'))
        finally:
            world.engine.external.forbidden = orig_forbidden

        # 5) 另一活跃 pair 共享同一 CrossEx (symbol, side) 或 SINGLE 模式同 symbol 对向仓 -> 绝不标记 close_position_api
        other = dict(pair, id='55555555555555555555555555555555', trigger_id='t-cp2', remaining=['10', '0'], remote_remaining=['10', '0'])
        world.store.pair(other)
        self.assertFalse(world.engine.reduction_intent(pair, 0, 39, 13, book0).get('close_position_api'))
        other['state'] = 'CLOSED'
        world.store.pair(other)

        world.accounts.cross.mode = 'SINGLE'
        try:
            p_same = dict(pair, instruments=[insts[0], insts[0]], remaining=['39', '10'],
                          remote_remaining=['39', '10'], remote_raw_remaining=['39', '10'])
            self.assertFalse(world.engine.reduction_intent(p_same, 0, 39, 13, book0).get('close_position_api'))
        finally:
            world.accounts.cross.mode = 'DUAL'

        # 6) 发单前复核：篡改 intent 目标合约/方向、远端仓位漂移/SINGLE 反手、出现远端挂单 -> check_order 阻断发单
        tampered_sym = dict(i_ok, instrument=dict(i_ok['instrument'], symbol='OTHER_FUTURE_BTC_USDT'))
        with self.assertRaisesRegex(ValueError, '^invalid_close_position_intent$'):
            world.engine.check_order(tampered_sym)
        tampered_dir = dict(i_ok, side='buy', position_side='short')
        with self.assertRaisesRegex(ValueError, '^invalid_close_position_intent$'):
            world.engine.check_order(tampered_dir)

        world.store.pair(dict(pair, remote_raw_remaining=['49', '0']))
        with self.assertRaisesRegex(ValueError, '^close_position_precondition_failed$'):
            world.engine.check_order(i_ok)
        world.store.pair(pair)

        # 模拟外部 IOC 成交导致远端实仓数量漂移（39 -> 49），即使 10s 内缓存仍为 39 也必须被实时重读拦下
        world.venues[0].quantity = dec('49')
        with self.assertRaisesRegex(ValueError, '^close_position_live_mismatch$'):
            world.engine.check_order(i_ok)
        # 模拟 SINGLE 模式下外部反手（多变空） -> 实时重读方向不符拦截
        world.accounts.cross.mode = 'SINGLE'
        world.accounts.cross.positions = lambda: [{'symbol': world.instruments[0].symbol, 'position_side': 'NONE', 'position_qty': '-39', 'margin_mode': 'CROSS'}]
        try:
            with self.assertRaisesRegex(ValueError, '^close_position_live_mismatch$'):
                world.engine.check_order(i_ok)
        finally:
            delattr(world.accounts.cross, 'positions')
            world.accounts.cross.mode = 'DUAL'
        world.venues[0].quantity = dec('39')

        world.accounts.cross.open_orders = lambda: [{'symbol': world.instruments[0].symbol, 'order_id': '999'}]
        with self.assertRaisesRegex(ValueError, '^close_position_open_orders_present$'):
            world.engine.check_order(i_ok)
        world.accounts.cross.open_orders = lambda: []

        # 7) 启动恢复：合并恢复后新确认的可信 OID 到 known_cross_oids，不被误报外单
        self.assertFalse(world.engine._unknown_cross_orders(
            [{'symbol': world.instruments[0].symbol, 'order_id': '888777', 'text': ''}],
            set(),
            {(world.instruments[0].symbol, '888777')},
        ))
        self.assertTrue(world.engine._unknown_cross_orders(
            [{'symbol': world.instruments[0].symbol, 'order_id': '999999', 'text': ''}],
            set(),
            {(world.instruments[0].symbol, '888777')},
        ))

        # 8) Executor UNKNOWN 落库保留白名单 api_code 且 execute_pair 批次预检先拦截 CID 冲突（绝不先发另一腿）
        def unknown_place(order, before_send=None, lease=None):
            if before_send:
                before_send()
                before_send.on_send()
            raise APIError('unknown', http_status=422, api_code='TRADE_INVALID_ORDER_NOTIONAL')
        orig_place = world.venues[0].place
        world.venues[0].place = unknown_place
        row = world.engine.executor.execute(i_ok, defer_confirm=True)
        self.assertEqual(row['state'], 'UNKNOWN')
        self.assertEqual(row['venue_reject_code'], 'TRADE_INVALID_ORDER_NOTIONAL')
        with self.assertRaisesRegex(ValueError, '^cid_intent_mismatch$'):
            world.engine.executor.prepare(dict(i_ok, close_position_api=False))
        # 双腿批次重放含冲突 CID：必须在持久化新腿与发单之前报错，对端绝不发出 POST
        peer_calls = []
        orig_bg_place = world.venues[1].place
        world.venues[1].place = lambda *a, **kw: peer_calls.append(a)
        try:
            fresh_peer = world.engine.new_intent(pair, 1, dec('10'), dec('0.07067'), True)
            with self.assertRaisesRegex(ValueError, '^cid_intent_mismatch$'):
                world.engine.executor.execute_pair([fresh_peer, dict(i_ok, close_position_api=False)])
            self.assertEqual(peer_calls, [])
            self.assertIsNone(world.engine.executor.order(fresh_peer['cid']))
        finally:
            world.venues[0].place = orig_place
            world.venues[1].place = orig_bg_place

    def test_two_leg_close_with_crossex_dust_does_not_self_block_and_transport_gate_rejects(self):
        # 1) 双腿平仓：CrossEx 腿为低于 min_notional 残仓（close_position_api=True），Bitget 腿为正常平仓单，
        #    同批另一腿 INTENT 不得误拦 CrossEx 全平，双腿完整平清！
        world = _make_world(self.tmp.name, min_notional='5', qty_step='1', min_qty='1', price='0.07057')
        self.addCleanup(world.close)
        world.engine.limits.scope = 'dedicated_account'
        insts = [i.dump() for i in world.instruments]
        book0 = Book([['0.07057', '10000']], [['0.07067', '10000']], world.now, world.now)
        book1 = Book([['0.07057', '10000']], [['0.07067', '10000']], world.now, world.now)
        pid = '66666666666666666666666666666666'
        world.venues[0].quantity = dec('39')   # $2.75 < $5 -> close_position_api=True
        world.venues[1].quantity = dec('100')  # $7.06 >= $5 -> normal IOC
        world.store.save_order(dict(
            cid='op-leg0', pair_id=pid, leg=0, instrument=insts[0],
            side='buy', position_side='long', quantity='39', price='0.07057',
            reduce_only=False, state='TERMINAL', filled='39', vwap='0.07057', fee='0', accounting_pending=False,
        ), 'TERMINAL')
        world.store.save_order(dict(
            cid='op-leg1', pair_id=pid, leg=1, instrument=insts[1],
            side='sell', position_side='short', quantity='100', price='0.07067',
            reduce_only=False, state='TERMINAL', filled='100', vwap='0.07067', fee='0', accounting_pending=False,
        ), 'TERMINAL')
        pair = dict(
            id=pid, trigger_id='t-2leg', base='CC', state='CLOSING',
            opened_at=world.now - 20, instruments=insts,
            funding=[{'next': world.now + 7200}, {'next': world.now + 7200}],
            remaining=['39', '100'], remote_remaining=['39', '100'], remote_raw_remaining=['39', '100'],
            remote_captured_at=world.now, remote_pending=False, close_repair=False,
            last_books=[book0.to_dict(), book1.to_dict()], last_good=[world.now, world.now],
            exit_reason='manual_close',
        )
        world.store.pair(pair)
        world.engine.close_pair(world.store.get_pair(pid), 'manual_close')
        final = world.store.get_pair(pid)
        self.assertEqual(final['state'], 'CLOSED')
        self.assertEqual([v.quantity for v in world.venues], [0, 0])
        close_orders = [o for o in world.engine.executor.orders(pair_id=pid) if o['reduce_only']]
        self.assertTrue(any(o['leg'] == 0 and o.get('close_position_api') is True and o['state'] == 'TERMINAL' for o in close_orders))
        self.assertFalse(any(o['state'] == 'UNSENT' for o in close_orders))

        # 2) Transport._result：按端点 + 4xx 精确映射 Gate CrossEx 未建单拒绝标签，并保留白名单 api_code；5xx 仍保 unknown
        from tools.crossex_exec.transport import Transport
        tr = object.__new__(Transport)
        tr.venue = 'gate'
        tr._pause = lambda group: None

        class FakeHeaders:
            def get_all(self, name, default=None):
                return default or []

        class FakeResp:
            def __init__(self, status, payload):
                self.status = status
                self.headers = FakeHeaders()
                self.length = None
                self.chunked = False
                self._buf = json.dumps(payload).encode('utf-8')
                self._done = False
            def read(self, n=-1):
                if self._done:
                    return b''
                self._done = True
                return self._buf

        for label, path in (
            ('OPEN_ORDERS_CAN_NOT_DELETE_POSITION', '/api/v4/crossex/position'),
            ('CAN_NOT_DELETE_LARGE_POSITION', '/api/v4/crossex/position'),
            ('CAN_NOT_DELETE_POSITION', '/api/v4/crossex/position'),
            ('TRADE_REBASE_TASK_STARTED', '/api/v4/crossex/position'),
            ('TRADE_ORDER_AMOUNT_MIN_ERROR', '/api/v4/crossex/orders'),
            ('TRADE_REBASE_TASK_STARTED', '/api/v4/crossex/orders'),
        ):
            with self.assertRaises(APIError) as ctx:
                tr._result(FakeResp(400, {'label': label, 'message': 'rejected'}), 'write', method='POST', path=path)
            self.assertEqual(ctx.exception.kind, 'rejected')
            self.assertEqual(ctx.exception.api_code, label)
            from tools.crossex_exec.adapters import _extract_venue_rejection
            self.assertEqual(_extract_venue_rejection({'code': ctx.exception.api_code})[0], label)

        with self.assertRaises(APIError) as ctx500:
            tr._result(FakeResp(500, {'label': 'OPEN_ORDERS_CAN_NOT_DELETE_POSITION'}), 'write', method='POST', path='/api/v4/crossex/position')
        self.assertEqual(ctx500.exception.kind, 'unknown')
        with self.assertRaises(APIError) as ctx_wrong_ep:
            tr._result(FakeResp(400, {'label': 'OPEN_ORDERS_CAN_NOT_DELETE_POSITION'}), 'write', method='POST', path='/api/v4/crossex/orders')
        self.assertEqual(ctx_wrong_ep.exception.kind, 'unknown')


if __name__ == '__main__':
    unittest.main()

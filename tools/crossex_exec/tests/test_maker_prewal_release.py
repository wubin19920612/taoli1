"""主线②a/②b（CROSSEX_MAKER_PREWAL_RELEASE）对抗单元测试。

覆盖：
- ②a adverse-book 拒单：switch=1 零 SENT 写盘且漏斗统计连续 + maker_release_prewal_rejected；switch=0 回退基线（1 次 SENT）
- ②a SENT 钩子内推进时钟越 expires_at / book_age / 10s snapshot TTL：双开关均拒单零报文
- ②a SENT 钩子内注入新 WS 帧（价格恶化 / 深度坍塌）：触发完整 _maker_release 重跑并拦截，零报文
- ②a WS 帧未变：O(1) BookToken 放行，_maker_release 仅执行 1 次并成功挂单
- ②a execute_reserved_hedge 在双开关下零回归
- ②b check_order 去重：未 hook (1 次) / spy hook (3 次) / account_cache.version 变化 (3 次)
- ②b 零拷贝 read_readonly() 及 snap_post 缺失 captured_at 时 sentinel 不误判 stale
"""
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from tools.crossex_exec import engine as engine_mod
from tools.crossex_exec import ws_books as ws_mod
from tools.crossex_exec._parse import FrozenDict, maker_prewal_release_enabled
from tools.crossex_exec.background import SnapshotCache
from tools.crossex_exec.storage import Store
from tools.crossex_exec.transport import APIError
from tools.crossex_exec.tests.test_ws_books import ack, deliver, feed_for, snapshot as ws_snapshot
from tools.fill_sim.core import Book, dec


class VenueTape:
    """无 pytest 依赖的挂单双通道测试记录器（兼容 unittest / pytest）。"""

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
        for venue in world.venues:
            original = venue.fills
            def fills(order, original=original):
                self.events.append(('fills', order['cid']))
                return original(order)
            venue.fills = fills

    def place(self, order, before_send):
        if order.get('role') != 'maker_open':
            return self.place_original(order, before_send)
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
        return dict(oid=order['cid'], filled=filled, average_price='100', rejected=False,
                    venue_state='CANCELLED' if self.cancelled or self.bounce else 'OPEN',
                    terminal=self.cancelled or self.bounce, post_only_cancelled=self.bounce)

    def cancel(self, order):
        self.events.append(('cancel', order['cid']))
        self.cancelled = True


def reserve(world):
    world.open()
    pairs = list(world.store.iter_pairs())
    assert pairs, list(world.store.db.execute('SELECT value FROM triggers'))
    return pairs[-1]


def step(world, pair, delay=.26):
    world.now += delay
    world.engine.step_maker()
    return world.store.get_pair(pair['id'])


def finish(world, pair):
    for _ in range(14):
        pair = step(world, pair)
        if pair['maker_phase'] == 'DONE':
            return pair
    raise AssertionError(str((pair['maker_phase'], world.engine.stops.reasons)))


@contextmanager
def _prewal_env(val):
    with patch.dict(os.environ, {'CROSSEX_MAKER_PREWAL_RELEASE': str(val)}):
        yield


def _build_desk(tmp_dir, *, with_ws=False):
    world = ProgramWorld(path=Path(tmp_dir) / 'desk.db')
    world.prices = world.entry_prices = [dec('100'), dec('100.31')]
    world.instruments[1].spec = replace(world.instruments[1].spec, min_notional='3')
    world.market.books = lambda instruments: [
        Book([[str(world.prices[n]), '20']],
             [[str(world.prices[n] + dec('.08')), '20']],
             world.now, world.now)
        for inst in instruments
        for n in [int(inst.market.exchange == 'bitget')]
    ]
    world.engine.settings.update(dict(maker_enabled=1, convergence_fraction=0.7), source='admin_api')
    world.advance()
    world.accounts.maker_fee_snapshots = {
        world.instruments[0].market.key: SimpleNamespace(rate='0', captured_at=world.now)
    }
    world.engine.executor.confirm_timeout = 2
    world.engine._ws_funnel = Counter()
    world.engine._ws_maker_unsent_reasons = Counter()
    tape = VenueTape(world)
    ws_ctx = None
    if with_ws:
        inst0, inst1 = world.instruments
        ws_engine = ws_mod.WsBooks([inst0, inst1])
        feeds = []
        for inst in (inst0, inst1):
            feed = feed_for(ws_engine, inst)
            deliver(feed, ack(feed, feed.wire.commands()[0]))
            feeds.append(feed)
        seq = [10]

        def push_ws(p0=None, p1=None, q1='20', now=None):
            t = world.now if now is None else now
            stamp = int(t * 1000)
            seq[0] += 1
            b0 = str(world.prices[0] if p0 is None else p0)
            a0 = str((world.prices[0] if p0 is None else p0) + dec('.08'))
            b1 = str(world.prices[1] if p1 is None else p1)
            a1 = str((world.prices[1] if p1 is None else p1) + dec('.08'))
            deliver(feeds[0], ws_snapshot(inst0, stamp, [[b0, '20']], [[a0, '20']], u=seq[0]), t)
            deliver(feeds[1], ws_snapshot(inst1, stamp, [[b1, q1]], [[a1, q1]], u=seq[0]), t)

        push_ws()
        world.engine.ws_books = ws_engine
        world.engine.ws_markets = {inst0.market.key: inst0, inst1.market.key: inst1}
        world.engine.ws_session = 'ws-test-1'
        world.engine.phase3_mode = 2
        world.engine.phase3_version = 1
        world.engine.prewarmer = SimpleNamespace(
            prioritize=lambda *a, **kw: None,
            interests=lambda insts, now: world.market.open_interest_payloads(insts),
        )
        world.store.set_meta('phase3_runtime', dict(mode=2, version=1, source='admin_api', updated_at=world.now))
        world.engine._phase3_funding = lambda insts, **kw: world.market.funding(insts)
        ws_ctx = SimpleNamespace(ws=ws_engine, feeds=feeds, push=push_ws)
    return world, tape, ws_ctx


class TestMakerPrewalRelease(unittest.TestCase):
    def test_adverse_book_reject_saves_zero_sent_wal_and_preserves_funnel(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _prewal_env(flag), TemporaryDirectory() as tmp:
                world, tape, ws_ctx = _build_desk(tmp, with_ws=True)
                try:
                    sent_writes = []
                    orig_save_order = world.store.save_order

                    def track_save_order(order, kind=None):
                        if kind == 'SENT':
                            sent_writes.append(order['cid'])
                        return orig_save_order(order, kind)

                    # 在 prepare(INTENT) 后、authorize() 前向 WS 注入恶化盘口（对冲腿买盘跌破保护价）
                    orig_prepare = world.engine.executor.prepare

                    def mutate_after_prepare(intent):
                        res = orig_prepare(intent)
                        if intent.get('role') == 'maker_open':
                            ws_ctx.push(p1=dec('99.50'))
                        return res

                    with patch.object(world.store, 'save_order', side_effect=track_save_order), \
                            patch.object(world.engine.executor, 'prepare', side_effect=mutate_after_prepare):
                        pair = reserve(world)

                    self.assertEqual(pair['state'], 'SKIPPED')
                    self.assertEqual(pair['maker_phase'], 'DONE')
                    self.assertIsNone(tape.order)
                    self.assertEqual(tape.events, [])
                    self.assertEqual(world.engine._ws_funnel['maker_release_rejected'], 1)
                    self.assertEqual(pair.get('release_rejection'), 'maker_adverse_book')
                    self.assertEqual(world.engine._ws_maker_unsent_reasons['release:maker_adverse_book'], 1)
                    order_row = world.store.order(pair['maker_cid'])
                    self.assertEqual(order_row['state'], 'UNSENT')
                    if flag == '1':
                        self.assertEqual(len(sent_writes), 0)
                        self.assertEqual(world.engine._ws_funnel['maker_release_prewal_rejected'], 1)
                    else:
                        self.assertEqual(len(sent_writes), 1)
                        self.assertEqual(world.engine._ws_funnel.get('maker_release_prewal_rejected', 0), 0)
                finally:
                    world.close()

    def test_post_sent_clock_advance_rejects_expires_book_age_and_snapshot_ttl(self):
        cases = (
            ('expires', 9.0, 'open_gate_changed'),
            ('book_age', 1.5, 'book_stale'),
            ('snapshot_ttl', 11.0, 'account_snapshot_stale'),
        )
        for case_name, delta_s, expected_reason in cases:
            for flag in ('1', '0'):
                with self.subTest(case=case_name, switch=flag), _prewal_env(flag), TemporaryDirectory() as tmp:
                    world, tape, ws_ctx = _build_desk(tmp, with_ws=True)
                    try:
                        if case_name == 'snapshot_ttl':
                            # 让 expires_at 足够长，单独触发 10s account snapshot TTL
                            world.engine.settings.update(dict(maker_ttl_seconds=20), source='admin_api')
                            world.advance()
                            ws_ctx.push()
                        orig_save_order = world.store.save_order

                        def advance_on_sent(order, kind=None):
                            res = orig_save_order(order, kind)
                            if kind == 'SENT' and order.get('role') == 'maker_open':
                                world.now += delta_s
                                if case_name == 'snapshot_ttl':
                                    # 同步保持 WS 盘口新鲜，确保先命中 snapshot TTL 而非 book_stale
                                    ws_ctx.push(now=world.now)
                            return res

                        with patch.object(world.store, 'save_order', side_effect=advance_on_sent):
                            pair = reserve(world)

                        self.assertEqual(pair['state'], 'SKIPPED')
                        self.assertIsNone(tape.order)
                        self.assertEqual(world.store.order(pair['maker_cid'])['state'], 'UNSENT')
                        if case_name == 'snapshot_ttl':
                            self.assertIn(
                                pair.get('release_rejection'),
                                ('account_snapshot_stale', 'external_income_unverifiable'),
                            )
                        else:
                            self.assertEqual(pair.get('release_rejection'), expected_reason)
                    finally:
                        world.close()

    def test_post_sent_new_ws_frame_triggers_full_rerun_and_blocks_adverse_or_thin_book(self):
        for scenario_name, push_kwargs, expect_reason in (
            ('adverse_price', dict(p1=dec('99.50')), 'maker_adverse_book'),
            ('collapsed_depth', dict(q1='0.01'), 'maker_adverse_book'),
        ):
            for flag in ('1', '0'):
                with self.subTest(scenario=scenario_name, switch=flag), _prewal_env(flag), TemporaryDirectory() as tmp:
                    world, tape, ws_ctx = _build_desk(tmp, with_ws=True)
                    try:
                        orig_save_order = world.store.save_order
                        release_edge_calls = [0]
                        orig_release_edge = engine_mod.maker.release_edge

                        def count_release_edge(*a, **kw):
                            release_edge_calls[0] += 1
                            return orig_release_edge(*a, **kw)

                        def inject_ws_on_sent(order, kind=None):
                            res = orig_save_order(order, kind)
                            if kind == 'SENT' and order.get('role') == 'maker_open':
                                ws_ctx.push(**push_kwargs)
                            return res

                        with patch.object(world.store, 'save_order', side_effect=inject_ws_on_sent), \
                                patch.object(engine_mod.maker, 'release_edge', side_effect=count_release_edge):
                            pair = reserve(world)

                        self.assertEqual(pair['state'], 'SKIPPED')
                        self.assertIsNone(tape.order)
                        self.assertEqual(world.store.order(pair['maker_cid'])['state'], 'UNSENT')
                        self.assertEqual(pair.get('release_rejection'), expect_reason)
                        if flag == '1':
                            # pre-WAL 通过 1 次，SENT 后因 WS 帧变化完整重跑 1 次并拦下
                            self.assertEqual(release_edge_calls[0], 2)
                        else:
                            self.assertEqual(release_edge_calls[0], 1)
                    finally:
                        world.close()

    def test_unchanged_ws_frame_skips_second_maker_release_and_posts_order(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _prewal_env(flag), TemporaryDirectory() as tmp:
                world, tape, ws_ctx = _build_desk(tmp, with_ws=True)
                try:
                    release_edge_calls = [0]
                    orig_release_edge = engine_mod.maker.release_edge
                    check_books_calls = [0]
                    orig_check_books = ws_ctx.ws.check_books

                    def count_release_edge(*a, **kw):
                        release_edge_calls[0] += 1
                        return orig_release_edge(*a, **kw)

                    def count_check_books(*a, **kw):
                        check_books_calls[0] += 1
                        return orig_check_books(*a, **kw)

                    with patch.object(engine_mod.maker, 'release_edge', side_effect=count_release_edge), \
                            patch.object(ws_ctx.ws, 'check_books', side_effect=count_check_books):
                        pair = reserve(world)

                    self.assertEqual(pair['maker_phase'], 'RESTING')
                    self.assertIsNotNone(tape.order)
                    self.assertEqual(release_edge_calls[0], 1)
                    if flag == '1':
                        # 1 次在 opening_review，1 次在 SENT 后 O(1) BookToken 核验
                        self.assertEqual(check_books_calls[0], 2)
                    else:
                        # switch=0 仅 opening_review 调 1 次，SENT 后走完整 _maker_release
                        self.assertEqual(check_books_calls[0], 1)
                finally:
                    world.close()

    def test_check_order_dedup_unhooked_vs_spy_vs_version_change(self):
        for mode in ('unhooked', 'spy_hook', 'version_bumped'):
            for flag in ('1', '0'):
                with self.subTest(mode=mode, switch=flag), _prewal_env(flag), TemporaryDirectory() as tmp:
                    world, tape, _ = _build_desk(tmp, with_ws=True)
                    try:
                        # 用内部 _check_equity 统计真实 HardLimits.check_order 执行次数，不污染 check_order 的 method_unhooked
                        in_maker_exec = [False]
                        eq_calls = [0]
                        orig_check_eq = world.engine.limits._check_equity

                        def count_eq(*a, **kw):
                            if in_maker_exec[0]:
                                eq_calls[0] += 1
                            return orig_check_eq(*a, **kw)

                        orig_exec_maker = world.engine.executor.execute_maker_open

                        def wrap_exec_maker(*a, **kw):
                            in_maker_exec[0] = True
                            try:
                                return orig_exec_maker(*a, **kw)
                            finally:
                                in_maker_exec[0] = False

                        orig_save_order = world.store.save_order

                        from tools.crossex_exec.program_risk import journal_fingerprint

                        def bump_version_on_sent(order, kind=None):
                            res = orig_save_order(order, kind)
                            if kind == 'SENT' and order.get('role') == 'maker_open':
                                prev_snap = world.engine.account_cache.read()
                                ext = dict(world.store.meta('external_income') or {})
                                world.engine.account_cache.publish(prev_snap, world.now)
                                ext['snapshot_version'] = world.engine.account_cache.version
                                ext['captured_at'] = world.now
                                ext['program_journal'] = journal_fingerprint(world.store)
                                world.store.set_meta('external_income', ext)
                            return res

                        patches = [
                            patch.object(world.engine.limits, '_check_equity', side_effect=count_eq),
                            patch.object(world.engine.executor, 'execute_maker_open', side_effect=wrap_exec_maker),
                        ]
                        if mode == 'spy_hook':
                            patches.append(patch.object(world.engine, 'check_order', wraps=world.engine.check_order))
                        elif mode == 'version_bumped':
                            patches.append(patch.object(world.store, 'save_order', side_effect=bump_version_on_sent))

                        from contextlib import ExitStack
                        with ExitStack() as stack:
                            for p in patches:
                                stack.enter_context(p)
                            pair = reserve(world)

                        self.assertEqual(pair['maker_phase'], 'RESTING')
                        if flag == '1' and mode == 'unhooked':
                            self.assertEqual(eq_calls[0], 1)
                        else:
                            self.assertEqual(eq_calls[0], 3)
                    finally:
                        world.close()

    def test_zero_copy_read_readonly_and_missing_captured_at_fallback(self):
        from tools.crossex_exec import background as background_mod
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _prewal_env(flag), TemporaryDirectory() as tmp:
                world, tape, _ = _build_desk(tmp, with_ws=True)
                try:
                    cache = world.engine.account_cache
                    self.assertIsInstance(cache, SnapshotCache)
                    after_sent = [False]
                    thaw_calls = [0]
                    orig_thaw = background_mod._thaw
                    orig_save_order = world.store.save_order

                    def count_thaw(v):
                        if after_sent[0]:
                            thaw_calls[0] += 1
                        return orig_thaw(v)

                    def wrap_save_order(order, kind=None):
                        res = orig_save_order(order, kind)
                        if kind == 'SENT' and order.get('role') == 'maker_open':
                            after_sent[0] = True
                        return res

                    with patch.object(background_mod, '_thaw', side_effect=count_thaw), \
                            patch.object(world.store, 'save_order', side_effect=wrap_save_order):
                        pair = reserve(world)

                    self.assertEqual(pair['maker_phase'], 'RESTING')
                    self.assertIsNotNone(tape.order)
                    if flag == '1':
                        # switch=1 走 read_readonly() 零拷贝，SENT 后 release() 全程 0 次 _thaw
                        self.assertEqual(thaw_calls[0], 0)
                    else:
                        # switch=0 走 L12099 account_cache.read() -> 触发深度 _thaw 拷贝
                        self.assertGreaterEqual(thaw_calls[0], 1)
                finally:
                    world.close()

        # 专项验证：read_readonly 返回缺失 'captured_at' 的已发布 FrozenDict 时，兜底 cache.at 不误判 stale
        with _prewal_env('1'), TemporaryDirectory() as tmp:
            world, tape, _ = _build_desk(tmp, with_ws=True)
            try:
                cache = world.engine.account_cache
                orig_is_pub = cache.is_published
                orig_save_order = world.store.save_order
                frozen_ref = [None]

                def strip_captured_at_on_sent(order, kind=None):
                    res = orig_save_order(order, kind)
                    if kind == 'SENT' and order.get('role') == 'maker_open':
                        with cache.lock:
                            raw_no_cap = {k: v for k, v in dict(cache.value).items() if k != 'captured_at'}
                            frozen_no_cap = FrozenDict(raw_no_cap)
                            cache.value = frozen_no_cap
                            cache._published_value = frozen_no_cap
                            frozen_ref[0] = frozen_no_cap
                    return res

                def force_pub(snap):
                    return (frozen_ref[0] is not None and snap is frozen_ref[0]) or orig_is_pub(snap)

                with patch.object(world.store, 'save_order', side_effect=strip_captured_at_on_sent), \
                        patch.object(cache, 'is_published', side_effect=force_pub):
                    pair = reserve(world)

                self.assertEqual(pair['maker_phase'], 'RESTING')
                self.assertIsNotNone(tape.order)
            finally:
                world.close()

    def test_post_sent_funding_mutation_with_unchanged_ws_token_rejects(self):
        """WS BookToken 不变但 SENT 后 funding 临近结算时，O(1) 路径必须复核 funding 并撤单。"""
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _prewal_env(flag), TemporaryDirectory() as tmp:
                world, tape, _ = _build_desk(tmp, with_ws=True)
                try:
                    funding_rows = [dict(r) for r in world.market.funding(world.instruments)]
                    world.engine._phase3_funding = lambda insts, **kw: [dict(r) for r in funding_rows]
                    orig_save_order = world.store.save_order

                    def mutate_funding_on_sent(order, kind=None):
                        res = orig_save_order(order, kind)
                        if kind == 'SENT' and order.get('role') == 'maker_open':
                            funding_rows[1]['next'] = world.now + 60  # 跌破 1800s 结算保护窗
                        return res

                    with patch.object(world.store, 'save_order', side_effect=mutate_funding_on_sent):
                        pair = reserve(world)

                    self.assertEqual(pair['state'], 'SKIPPED')
                    self.assertIsNone(tape.order)
                    self.assertEqual(len(world.sends), 0)
                finally:
                    world.close()

    def test_execute_reserved_hedge_unchanged_under_both_switches(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _prewal_env(flag), TemporaryDirectory() as tmp:
                world, tape, _ = _build_desk(tmp, with_ws=False)
                try:
                    pair = reserve(world)
                    self.assertEqual(pair['maker_phase'], 'RESTING')
                    tape.match(pair['fill']['quantity'])
                    pair = finish(world, pair)
                    self.assertEqual(pair['maker_phase'], 'DONE')
                    self.assertEqual(pair['state'], 'OPEN')
                    self.assertEqual(len(world.sends), 2)
                finally:
                    world.close()


if __name__ == '__main__':
    unittest.main()

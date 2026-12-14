"""Wave 7 WP-2A 离线验收。复用 WS 单测的录制协议与内存 feed。"""
from dataclasses import replace
import threading
import json
import time
from tools.crossex_exec.ws_wire import Frame
import unittest
from unittest.mock import patch

from tools.crossex_exec.emergency_lease import (
    BOUND, DRAINING, FAILED, FREE, PINNED, READY, WARMING, LeaseTable,
)
from tools.crossex_exec.tests.test_ws_books import ack, feed_for, instrument, snapshot
from tools.crossex_exec.ws_books import BookToken, WsBooks


def deliver(feed, msg, at=None):
    feed.handle(Frame(1, json.dumps(msg), time.time() if at is None else at, time.monotonic()))


def targets(*legs):
    return {i.market.key: i for i in legs}


def subscribed(books, inst, *, warming=False):
    feed = feed_for(books, inst, warming=warming)
    deliver(feed, ack(feed, feed.wire.commands()[0]))
    return feed


class PhysicalLeaseTests(unittest.TestCase):
    def test_pre_ack_receipt_floor_survives_discard_until_epoch_change(self):
        for ex in ('gate', 'bybit'):
            with self.subTest(ex=ex):
                inst = instrument(ex)
                books = WsBooks([inst])
                feed = feed_for(books, inst)
                raw = inst.market.raw_symbol
                state = feed.states[raw]
                now = time.time()
                # Hold the epoch fixed while checking each gap request.
                with patch.object(books, '_gap') as gap:
                    for seq, stamp in enumerate((100, 99.95, 99.96, float('inf'), float('nan'), 0, 100), 10):
                        msg = snapshot(inst, int(now * 1000), u=seq)
                        feed.handle(Frame(1, json.dumps(msg), now, stamp))
                        self.assertEqual(state.last_received_mono, 100)
                        self.assertIsNone(state.view)
                        self.assertEqual(state.staged is not None, stamp == 100)
                        if stamp != 100:
                            gap.assert_called_once_with(feed, raw, state, notify=False)
                            gap.reset_mock()
                deliver(feed, ack(feed, feed.wire.commands()[0]))
                self.assertEqual(state.view.received_mono, 100)

    def test_regular_read_and_rotation_keep_wall_clock_until_strict_or_leased(self):
        inst = instrument('binance')
        books = WsBooks([inst])
        subscribed(books, inst)
        feed = subscribed(books, inst, warming=True)
        now = time.time()
        msg = json.dumps(snapshot(inst, int(now * 1000)))
        feed.handle(Frame(1, msg, now, time.monotonic() - 2))
        books._rotate(feed.shard, now)
        self.assertIs(feed.shard.active, feed)
        self.assertTrue(books.read_books([inst], now)[0])
        self.assertTrue(books.check_books([inst], now, require_mono=False)[0])
        self.assertEqual(books.hedge_stale_status(inst, now)[0], 'fresh')
        self.assertIsNone(books.lease_ready(inst, now))
        for opts in ({'require_mono': True}, {}):
            if not opts:
                self.assertIsNotNone(books.try_lease([inst]))
            for read in (books.read_books, books.check_books):
                self.assertEqual(read([inst], now, **opts), (None, 'book_stale'))
            self.assertEqual(books.hedge_stale_status(inst, now, **opts)[0], 'feed_quiet_or_local_stall')

    def test_atomic_capacity_existing_shard_and_regular_visibility(self):
        old, new = instrument("binance"), instrument("binance", "ETH")
        other = instrument("bybit")
        books = WsBooks([old], capacity=1)
        shard, slot = books._index[old.market.key]
        epoch = slot.epoch
        self.assertIsNone(books.try_lease([new]))
        self.assertIsNone(books.try_lease([new, other], capacity_total=2))
        self.assertEqual(books.snapshot_markets(), targets(old))
        grant = books.try_lease([old, new], capacity_total=2)
        self.assertEqual(grant.keys, (old.market.key, new.market.key))
        self.assertEqual(grant.expires_at - grant.created_at, 60)
        self.assertIs(books._index[new.market.key][0], shard)
        self.assertEqual(books.occupancy()["enabled"], 2)
        self.assertEqual(books.active_markets(), targets(old))
        self.assertEqual(books.active_markets_with_version()[0], targets(old))
        self.assertTrue(books.release_lease(grant.generation))
        self.assertFalse(books.release_lease(grant.generation))
        self.assertEqual(slot.epoch, epoch)
        self.assertEqual(books.active_markets(), targets(old))

    def test_release_absorbs_new_regular_spec_after_last_generation(self):
        old = replace(instrument('binance'), tick='0.1')
        new = replace(old, tick='0.0001')
        books = WsBooks([])
        a, b = books.try_lease([old]), books.try_lease([old])
        key = old.market.key
        shard, slot = books._index[key]
        epoch = slot.epoch
        books.reconcile(targets(new))
        books.release_lease(a.generation)
        self.assertEqual(slot.inst, old)
        with patch.object(books.bus, 'invalidate', wraps=books.bus.invalidate) as invalidate:
            books.release_lease(b.generation)
            invalidate.assert_any_call([key])
        self.assertEqual(books.active_markets(), {})
        feed = subscribed(books, new)
        visible, version = books.active_markets_with_version()
        self.assertEqual(visible, {})
        deliver(feed, snapshot(new, int(time.time() * 1000)))
        self.assertEqual(books.active_markets_with_version(), (targets(new), version + 1))
        self.assertEqual(books.active_markets(), targets(new))
        self.assertGreater(slot.epoch, epoch)
        self.assertIn(shard, books._dirty)

    def test_spec_hidden_until_both_clocks_fresh_active_and_warming(self):
        for warming in (False, True):
            inst = instrument('binance')
            key = inst.market.key
            books = WsBooks([inst])
            books._spec_refresh_hidden.add(key)
            if warming:
                subscribed(books, inst)
            feed = subscribed(books, inst, warming=warming)
            now, mono = time.time(), time.monotonic()
            for seq, (wall, stamp) in enumerate(((now, mono-2), (now-2, mono), (now, mono)), 1):
                feed.handle(Frame(1, json.dumps(snapshot(inst, int(now*1000), u=seq)), wall, stamp))
                if warming:
                    books._rotate(feed.shard, now)
                self.assertEqual(key in books._spec_refresh_hidden, seq < 3)

    def test_invalid_leg_or_conflicting_spec_rejects_entire_request(self):
        old, new = instrument("okx"), instrument("gate")
        books = WsBooks([old])
        for bad in [None, object(), replace(old, tick="0"), replace(old, tick="0.2"),
                    *(instrument(ex) for ex in ("aster", "hyperliquid", "lighter", "unknown"))]:
            with self.subTest(bad=bad):
                self.assertIsNone(books.try_lease([new, bad]))
                self.assertEqual(books.snapshot_markets(), targets(old))
        self.assertIsNone(books.try_lease([]))
        self.assertIsNone(books.try_lease([new, new]))
        self.assertEqual(books._lease_gen, 0)

    def test_pending_reservation_not_double_counted(self):
        a, b, c = instrument("binance"), instrument("bybit"), instrument("gate")
        books = WsBooks([a, b], capacity=1)
        self.assertIsNone(books.try_lease([c], capacity_total=2))
        grant = books.try_lease([b], capacity_total=2)
        self.assertIsNotNone(grant)
        self.assertEqual(books.occupancy()["pending_adds"], 0)
        self.assertEqual(books.active_markets(), targets(a))
        books.release_lease(grant.generation)
        self.assertEqual(books.active_markets(), targets(a, b))

    def test_real_pinned_overflow_freezes_leasing(self):
        a, b, c = instrument("binance"), instrument("bybit"), instrument("bitget")
        books = WsBooks([], capacity=1)
        plan = targets(a, b)
        result = books.reconcile(plan, capacity=1, priority_keys=plan)
        self.assertEqual(result["occupied"], 2)
        self.assertEqual(books._priority_keys, set(plan))
        self.assertIsNone(books.try_lease([c]))
        self.assertIsNone(books.try_lease([c], capacity_total=3))
        self.assertIsNone(books.try_lease([a], capacity_total=1))
        self.assertEqual(books.active_markets(), plan)

    def test_explicit_unsubscribe_does_not_leave_a_stale_absorption_target(self):
        inst = instrument("okx")
        books = WsBooks([inst])
        books.unsubscribe(inst.market.key)
        grant = books.try_lease([inst])
        self.assertTrue(books.release_lease(grant.generation))
        self.assertFalse(books.active_markets())
        self.assertFalse(books.bus.has_market(inst.market.key))

    def test_refresh_pending_and_freeze_do_not_evict_or_absorb_lease(self):
        a, b, c = instrument("binance"), instrument("bybit"), instrument("bitget")
        books = WsBooks([a], capacity=2)
        feed = subscribed(books, a)
        grant = books.try_lease([b])
        key = b.market.key
        epoch = books._index[key][1].epoch
        for _ in range(2):
            result = books.reconcile(targets(c), capacity=2, priority_keys=[key, c.market.key])
            self.assertIn(key, result["kept"])
            self.assertEqual(books._priority_keys, {c.market.key})
            self.assertEqual(result["pending_adds"], 1)
            self.assertEqual(result["occupied"], 2)
        feed.sync()
        deliver(feed, ack(feed, feed.wire.commands()[-1]))
        self.assertEqual(books.occupancy()["pending_adds"], 0)
        self.assertEqual(books.active_markets(), targets(c))
        books.reconcile(books.snapshot_markets(), capacity=2, freeze_evictions=True)
        self.assertEqual(books._index[key][1].epoch, epoch)
        self.assertTrue(books.has_active_lease(key, generation=grant.generation))
        books.release_lease(grant.generation)
        self.assertEqual(books.active_markets(), targets(c))
        self.assertEqual(books.occupancy()["enabled"], 1)

    def test_hidden_until_last_generation_then_restore_planned_edge(self):
        a, b = instrument("binance"), instrument("bybit", quantity_multiplier="1000")
        books = WsBooks([a])
        key = b.market.key
        edge = (a.market.key, key)
        self.assertFalse(books.bus.has_market(key))
        g1 = books.try_lease([b])
        self.assertTrue(books.bus.has_market(key))
        self.assertFalse(books.bus.peer_keys(key))
        books.bus.register_hedge(key, "buy", limit_price=1, remaining_qty=1000)
        self.assertEqual(books.bus._hedge_limit, 1000)
        slot = books._index[key][1]
        epoch = slot.epoch
        result = books.reconcile(targets(a, b), allowed_edges=[edge], priority_keys=[key])
        self.assertIn(key, result["kept"])
        self.assertNotIn(key, books._priority_keys)
        self.assertEqual(books.bus.allowed_edges_snapshot()[0], frozenset())
        g2 = books.try_lease([b])
        self.assertTrue(books.release_lease(g1.generation))
        self.assertFalse(books.has_active_lease(key, generation=g1.generation))
        self.assertTrue(books.has_active_lease(key, generation=g2.generation))
        self.assertEqual(books.active_markets(), targets(a))
        active, version = books.active_markets_with_version()
        self.assertEqual(active, targets(a))
        self.assertTrue(books.release_lease(g2.generation))
        self.assertFalse(books.has_active_lease(key))
        self.assertEqual(slot.epoch, epoch)
        self.assertTrue(slot.enabled)
        self.assertEqual(books.active_markets(), targets(a, b))
        self.assertGreater(books.active_markets_with_version()[1], version)
        self.assertEqual(books.bus.allowed_edges_snapshot()[0], {edge})
        self.assertIn(key, books.bus.peer_keys(a.market.key))

    def test_unsubscribe_ack_blocks_group_and_counts_physical_slot(self):
        a, b = instrument("binance"), instrument("okx")
        books = WsBooks([], capacity=1)
        grant = books.try_lease([a])
        key = a.market.key
        feed = subscribed(books, a)
        epoch = books._index[key][1].epoch
        books.release_lease(grant.generation)
        self.assertFalse(books.bus.has_market(key))
        feed.sync()
        cmd = feed.wire.commands()[-1]
        self.assertEqual(cmd["method"], "UNSUBSCRIBE")
        self.assertEqual(books.occupancy()["unsub_pending"], 1)
        self.assertIsNone(books.try_lease([b]))
        self.assertIsNone(books.try_lease([b, a], capacity_total=5))
        self.assertFalse(books.has_active_lease(b.market.key))
        deliver(feed, ack(feed, cmd))
        self.assertIsNotNone(books.try_lease([a]))
        self.assertGreater(books._index[key][1].epoch, epoch)

    def test_concurrent_requests_cannot_both_take_last_slot(self):
        books = WsBooks([], capacity=1)
        barrier = threading.Barrier(2, timeout=3)
        results = []

        def request(inst):
            barrier.wait()
            results.append(books.try_lease([inst]))

        threads = [threading.Thread(target=request, args=(instrument(ex),), daemon=True)
                   for ex in ("binance", "gate")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 2)
        self.assertEqual(results.count(None), 1)
        self.assertEqual(books.occupancy()["occupied"], 1)


class LeaseTableTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_700_000_000.0
        self.books = WsBooks([])
        self.table = LeaseTable(self.books, max_emergency_slots=2, clock=lambda: self.now,
                                mono=lambda: self.now - 1_700_000_000)
        self.a, self.b = instrument("binance"), instrument("bybit")

    def test_quota_counts_distinct_slots_and_rejects_other_venues(self):
        for ex in ("aster", "hyperliquid", "lighter"):
            self.assertIsNone(self.table.request([self.a, instrument(ex)]))
        self.assertIsNotNone(self.table.request([self.a, self.b]))
        self.assertIsNotNone(self.table.request([self.a]))
        self.assertIsNone(self.table.request([instrument("gate")]))
        self.assertEqual(self.table.snapshot_metrics()["active_slots"], 2)
        self.assertEqual(self.table.release_unbound(), 2)
        self.assertEqual(self.books.occupancy()["enabled"], 0)

    def test_warming_timeout_fails_then_drains(self):
        lease = self.table.request([self.a])
        self.assertEqual(lease.state, WARMING)
        self.assertFalse(self.table.bind(lease.lease_id, "pair"))
        self.now += 8
        self.assertEqual(self.table.tick(self.now), [])
        self.now += 0.1
        events = self.table.tick(self.now)
        self.assertEqual([e.kind for e in events], [FAILED, DRAINING])
        self.assertEqual(events[0].reason, "warming_timeout")
        self.assertEqual(lease.state, FREE)
        self.assertFalse(self.books.has_active_lease(self.a.market.key))
        self.assertFalse(self.table.release(lease.lease_id))

    def test_monotonic_receipts_follow_book_order_across_reads(self):
        self.table.request([self.a, self.b])
        now = time.monotonic()
        for inst, mono in ((self.a, now-.25), (self.b, now-.1)):
            feed = subscribed(self.books, inst)
            feed.handle(Frame(1, json.dumps(snapshot(inst, int(self.now*1000))), self.now, mono))
            self.assertEqual(feed.states[inst.market.raw_symbol].view.received_mono, mono)
        _, token = self.books.read_books([self.b, self.a], self.now)
        self.assertEqual(token.received_at, (self.now, self.now))
        self.assertEqual(token.received_mono, (now-.1, now-.25))
        self.assertEqual(self.books.lease_ready(self.a, self.now).received_mono, (now-.25,))
        self.assertEqual(BookToken((), (), ()).received_mono, ())

    def test_receipt_regression_invalidates_book_and_pending_batch(self):
        self.table.request([self.a])
        mono = time.monotonic()
        for bad in (0, mono - .05):
            feed = subscribed(self.books, self.a)
            batch = {}
            with patch.object(self.books.bus, 'invalidate', wraps=self.books.bus.invalidate) as invalidate:
                for seq, stamp in enumerate((mono, bad), 10):
                    data = snapshot(self.a, int(self.now*1000), u=seq)
                    feed.handle(Frame(1, json.dumps(data), self.now, stamp), batch_updates=batch)
                invalidate.assert_called_once_with((self.a.market.key,))
            self.assertFalse(batch)
            self.assertIsNone(feed.states[self.a.market.raw_symbol].view)
            self.assertIsNone(self.books.lease_ready(self.a, self.now))
            self.assertNotEqual(self.books.hedge_stale_status(self.a, self.now)[0], 'fresh')

    def test_receipt_floor_persists_after_invalidations_including_warming(self):
        self.table.request([self.a])
        for warming in (False, True):
            feed = subscribed(self.books, self.a, warming=warming)
            state = feed.states[self.a.market.raw_symbol]
            for seq, stamp in enumerate((100, 99.95, 99.96, float('inf'), float('nan'), 0, 101), 1):
                data = snapshot(self.a, int(self.now*1000), u=seq)
                feed.handle(Frame(1, json.dumps(data), self.now, stamp))
                self.assertEqual(state.view is not None, seq in (1, 7))
                self.assertEqual(state.last_received_mono, 101 if seq == 7 else 100)

    def test_bind_rechecks_wall_and_mono_at_expiry(self):
        lease = self.table.request([self.a])
        deliver(subscribed(self.books, self.a), snapshot(self.a, int(self.now*1000)), self.now)
        self.table.tick(self.now)
        for wall, mono in ((lease.expires_at, 0), (self.now, lease.expires_mono)):
            self.assertFalse(self.table.bind(lease.lease_id, 'p', now=wall, mono=mono))
            self.assertEqual(lease.state, READY)

    def test_delayed_frame_wall_rollback_does_not_restore_freshness(self):
        self.table.request([self.a])
        feed = subscribed(self.books, self.a)
        mono = time.monotonic() - 1.3
        feed.handle(Frame(1, json.dumps(snapshot(self.a, int(self.now*1000))), self.now, mono, 1))
        self.assertEqual(feed.states[self.a.market.raw_symbol].view.received_mono, mono)
        self.assertEqual(self.books.read_books([self.a], self.now), (None, 'book_stale'))
        self.assertNotEqual(self.books.hedge_stale_status(self.a, self.now)[0], 'fresh')

    def test_poll_half_ready_and_warming_feed_rotation_without_publish(self):
        lease = self.table.request([self.a, self.b])
        first = subscribed(self.books, self.a)
        other = subscribed(self.books, self.b, warming=True)
        self.assertEqual(self.table.tick(self.now), [])
        self.assertFalse(lease.ready_keys)
        for inst, feed in ((self.a, first), (self.b, other)):
            deliver(feed, snapshot(inst, int(self.now * 1000)), self.now)
        self.assertEqual(self.table.tick(self.now), [])
        self.assertEqual(lease.ready_keys, {self.a.market.key})
        self.assertEqual(self.table.ready_leases(), [])
        with patch.object(self.books, "_publish", side_effect=AssertionError("unexpected replay")):
            self.books._rotate(other.shard, self.now)
            events = self.table.tick(self.now)
        self.assertEqual([e.kind for e in events], [READY])
        self.assertEqual(events[0].generation, lease.generation)
        self.assertEqual(self.table.ready_leases(), [lease])
        token = self.books.lease_ready(self.b, self.now)
        self.assertIsInstance(token, BookToken)
        self.assertEqual(token.revisions, (1,))
        self.assertEqual(self.books.active_markets(), {})
        self.assertEqual(self.table.tick(self.now + 2), [])
        self.assertEqual(self.table.ready_leases(), [])
        self.assertFalse(self.table.bind(lease.lease_id, "pair"))

    def test_unbound_ttl_and_explicit_release_of_bound_and_pinned(self):
        idle, bound, pinned = [self.table.request([self.a]) for _ in range(3)]
        feed = subscribed(self.books, self.a)
        deliver(feed, snapshot(self.a, int(self.now * 1000)), self.now)
        with patch.object(self.books, "lease_ready", wraps=self.books.lease_ready) as poll:
            self.table.tick(self.now)
            self.assertEqual(poll.call_count, 1)
        self.assertTrue(self.table.bind(bound.lease_id, "b"))
        self.assertTrue(self.table.bind(pinned.lease_id, "p"))
        self.assertFalse(self.table.pin(pinned.lease_id, "other"))
        self.assertTrue(self.table.pin(pinned.lease_id, "p"))
        self.now += 60
        events = self.table.tick(self.now)
        self.assertEqual([(e.lease_id, e.reason) for e in events], [(idle.lease_id, "ttl_expired")])
        self.assertEqual((bound.state, pinned.state), (BOUND, PINNED))
        self.assertEqual(self.table.find_by_pair("b"), [bound])
        self.table.request([self.b])
        self.assertEqual(self.table.release_unbound(), 1)
        self.assertEqual(self.table.find_by_pair("p"), [pinned])
        self.assertTrue(self.table.release(bound.lease_id))
        self.assertTrue(self.books.has_active_lease(self.a.market.key))
        self.assertTrue(self.table.release(pinned.lease_id))
        self.assertFalse(self.books.has_active_lease(self.a.market.key))
        self.assertEqual(self.table.snapshot_metrics()["active_leases"], 0)

    def test_owner_without_bind_expires_on_monotonic_clock_only(self):
        idle, bound, pinned = [self.table.request([self.a], owner_pair_id=f"pair-{i}")
                               for i in range(1, 4)]
        feed = subscribed(self.books, self.a)
        deliver(feed, snapshot(self.a, int(self.now * 1000)), self.now)
        self.table.tick(self.now)
        self.assertEqual(idle.state, READY)
        self.assertTrue(self.table.bind(bound.lease_id, "pair-2"))
        self.assertTrue(self.table.bind(pinned.lease_id, "pair-3"))
        self.assertTrue(self.table.pin(pinned.lease_id, "pair-3"))
        wall = self.now
        self.now += 59
        self.assertEqual(self.table.tick(wall), [])
        self.now += 1
        event, = self.table.tick(wall)
        self.assertEqual((event.owner_pair_id, event.reason), ("pair-1", "ttl_expired"))
        self.assertEqual((idle.state, bound.state, pinned.state), (FREE, BOUND, PINNED))

    def test_reserved_owner_and_short_ttl_during_warming(self):
        reserved = self.table.request([self.a], owner_pair_id="owner", ttl_s=1)
        idle = self.table.request([self.b], ttl_s=1)
        self.now += 2
        events = self.table.tick(self.now)
        self.assertEqual([e.lease_id for e in events], [reserved.lease_id, idle.lease_id])
        self.assertEqual(self.table.release_unbound(), 0)
        self.assertEqual(self.table.find_by_pair("owner"), [])


if __name__ == "__main__":
    unittest.main()

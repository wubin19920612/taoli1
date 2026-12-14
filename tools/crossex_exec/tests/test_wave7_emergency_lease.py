"""Wave 7 WP-2A 离线验收。复用 WS 单测的录制协议与内存 feed。"""
from dataclasses import replace
import threading
import unittest
from unittest.mock import patch

from tools.crossex_exec.emergency_lease import (
    BOUND, DRAINING, FAILED, FREE, PINNED, READY, WARMING, LeaseTable,
)
from tools.crossex_exec.tests.test_ws_books import ack, deliver, feed_for, instrument, snapshot
from tools.crossex_exec.ws_books import BookToken, WsBooks


def targets(*legs):
    return {i.market.key: i for i in legs}


def subscribed(books, inst, *, warming=False):
    feed = feed_for(books, inst, warming=warming)
    deliver(feed, ack(feed, feed.wire.commands()[0]))
    return feed


class PhysicalLeaseTests(unittest.TestCase):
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

    def test_reserved_owner_and_short_ttl_during_warming(self):
        reserved = self.table.request([self.a], owner_pair_id="owner", ttl_s=1)
        idle = self.table.request([self.b], ttl_s=1)
        self.now += 2
        events = self.table.tick(self.now)
        self.assertEqual([e.lease_id for e in events], [idle.lease_id])
        self.assertEqual(self.table.release_unbound(), 0)
        self.assertEqual(self.table.find_by_pair("owner"), [reserved])
        self.assertTrue(self.table.release(reserved.lease_id))


if __name__ == "__main__":
    unittest.main()

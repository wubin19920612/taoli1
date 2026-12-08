"""WP-4A regression tests for slot reclamation, snapshot parsing and maker pricing."""
from dataclasses import replace
from decimal import Decimal, Inexact, localcontext
import os
import time
import unittest
from unittest.mock import patch

from tools.crossex_exec import maker, ws_books as ws
from tools.crossex_exec.quote_pricing import trading_fx_band
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.tests.test_crossex_fx_pricing import _fx_rows, _inst
from tools.crossex_exec.tests.test_ws_books import ack, deliver, feed_for, instrument, snapshot
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.fill_sim.core import Book


def active_feed(engine, inst):
    feed = feed_for(engine, inst)
    deliver(feed, ack(feed, feed.wire.commands()[0]))
    return feed


def unsub_ack(feed):
    feed.sync()
    command = feed.wire.commands()[-1]
    assert command["method"] == "UNSUBSCRIBE"
    deliver(feed, ack(feed, command))


class SlotTests(unittest.TestCase):
    def test_reap_lifecycle_with_and_without_fast_path(self):
        for flag in ("0", "1"):
            with self.subTest(flag=flag), patch.dict(os.environ, CROSSEX_OPTW_WS_REAP_FLAG=flag):
                a, b, c = [instrument("binance", base) for base in ("BTC", "ETH", "SOL")]
                engine = ws.WsBooks([a, b, c], shard_size=1)
                feeds = [active_feed(engine, inst) for inst in (a, b, c)]
                with engine._lock:
                    self.assertFalse(engine._reap_disabled_locked())
                    with patch.object(engine, "_slot_occupied_locked", wraps=engine._slot_occupied_locked) as visit:
                        self.assertFalse(engine._reap_disabled_locked())
                        self.assertEqual(visit.call_count, 0 if flag == "1" else 3)
                engine.reconcile({c.market.key: c})
                self.assertTrue(engine._has_disabled)
                unsub_ack(feeds[0])
                self.assertNotIn(a.market.key, engine._index)
                self.assertEqual(engine.occupancy()["unsub_pending"], 1)
                self.assertTrue(engine._has_disabled)
                unsub_ack(feeds[1])
                self.assertFalse(engine._has_disabled)
                engine.unsubscribe(c.market.key)
                self.assertTrue(engine._has_disabled)
                unsub_ack(feeds[2])
                self.assertFalse(engine._has_disabled)
                self.assertFalse(engine._index)

    def test_status_tracks_pending_and_ack_admission(self):
        a, b = instrument("binance"), instrument("binance", "ETH")
        engine = ws.WsBooks([a], capacity=1)

        def status(pending):
            version = engine.topology_version()
            self.assertEqual(engine.occupancy()["pending_adds"], pending)
            with patch.object(engine, "_occupied_counts_locked", side_effect=AssertionError("scan")):
                self.assertEqual(engine.status_snapshot(), (version, pending))
            return version

        status(0)
        feed = active_feed(engine, a)
        engine.reconcile({b.market.key: b}, capacity=1)
        queued_version = status(1)
        unsub_ack(feed)
        self.assertGreater(status(0), queued_version)
        self.assertEqual(set(engine.active_markets()), {b.market.key})


class SnapshotTests(unittest.TestCase):
    def test_feed_reads_snapshot_switch_once(self):
        flag = "CROSSEX_OPTW_WS_SNAPSHOT_REUSE"
        inst = instrument("binance")
        stamp = int(time.time() * 1000)
        with patch.dict(os.environ, {flag: "1"}), patch.object(os.environ, "get", wraps=os.environ.get) as reads:
            engine = ws.WsBooks([inst])
            feed = active_feed(engine, inst)
            deliver(feed, snapshot(inst, stamp, u=10))
            os.environ[flag] = "0"
            with patch.object(ws, "_apply", wraps=ws._apply) as parse:
                deliver(feed, snapshot(inst, stamp+1, u=11))
                parse.assert_not_called()
            self.assertEqual(sum(call.args[0] == flag for call in reads.call_args_list), 1)

    def test_snapshot_reuse_defaults_off(self):
        with patch.dict(os.environ):
            os.environ.pop("CROSSEX_OPTW_WS_SNAPSHOT_REUSE", None)
            for ex in ("binance", "bitget"):
                with self.subTest(exchange=ex), patch.object(ws, "_snapshot_items") as cache_items, \
                        patch.object(ws, "_apply", wraps=ws._apply) as parse:
                    state = ws._State(0, instrument(ex))
                    bid, ask = ("b", "a") if ex == "binance" else ("bids", "asks")
                    for update, qty in enumerate(("1", "1", "2"), 1):
                        row = {bid: [["99", qty]], ask: [["101", qty]], "u": update}
                        state.view = ws._book(ex, state, row, {}, update, 1, update)
                        self.assertEqual(state.view.asks[0][1], Decimal(qty))
                        self.assertIsNone(state.slot.snapshot)
                    cache_items.assert_not_called()
                    self.assertEqual(parse.call_count, 6)

    def test_active_and_warming_feeds_share_one_previous_frame_per_slot(self):
        inst = instrument("binance")
        engine = ws.WsBooks([inst])
        active = active_feed(engine, inst)
        warming = feed_for(engine, inst, warming=True)
        deliver(warming, ack(warming, warming.wire.commands()[0]))
        stamp = int(time.time() * 1000)
        with patch.dict(os.environ, CROSSEX_OPTW_WS_SNAPSHOT_REUSE="1"), \
                patch.object(ws, "_apply", wraps=ws._apply) as parse:
            for u, (feed, parses) in enumerate(((active, 2), (warming, 2), (active, 2), (active, 0)), 10):
                parse.reset_mock()
                deliver(feed, snapshot(inst, stamp, u=u))
                self.assertEqual(parse.call_count, parses)

    def test_reuse_one_side_and_notify_on_depth_change(self):
        for flag in ("0", "1"):
            with self.subTest(flag=flag), patch.dict(os.environ, CROSSEX_OPTW_WS_SNAPSHOT_REUSE=flag):
                buy, sell = instrument("binance", tick="1"), instrument("bybit", tick="1")
                pair = buy.market.key, sell.market.key
                bus = CandidateBus(enter_bps=10, exit_bps=1,
                                   compatible=lambda a, b: (a.market.key, b.market.key) == pair)
                engine = ws.WsBooks([buy, sell], bus=bus)
                b, s = active_feed(engine, buy), active_feed(engine, sell)
                state = b.states[buy.market.raw_symbol]
                stamp = int(time.time() * 1000) - 50

                def update(step, price="99.6", qty="1", second="3"):
                    deliver(b, snapshot(buy, stamp + step, [[price, qty], ["90", second]],
                                        [["101.9", "1"]], u=10 + step), (stamp + step) / 1000)
                    return state.view

                old = update(0)
                deliver(s, snapshot(sell, stamp + 1, [["100", "1"]], [["102.1", "1"]]), (stamp + 1) / 1000)
                rev = state.revision
                with patch.object(bus, "check_top", wraps=bus.check_top) as check, \
                        patch.object(ws, "_apply", wraps=ws._apply) as parse:
                    same = update(2)
                    self.assertEqual(parse.call_count, 0 if flag == "1" else 2)
                    self.assertEqual(same.bids is old.bids, flag == "1")
                    wake = bus.hub.wake_seq
                    changed = update(3, second="7")
                    self.assertGreater(bus.hub.wake_seq, wake)
                    self.assertEqual(bus.pop().received_at, (stamp + 3) / 1000)
                    for step, fields in [(4, dict(second="7", qty="1.0001")),
                                         (5, dict(second="7", qty="1.0001", price="99.6001"))]:
                        newer = update(step, **fields)
                        self.assertIsNot(newer.bids, changed.bids)
                        self.assertEqual(newer.asks is changed.asks, flag == "1")
                        changed = newer
                    self.assertEqual(parse.call_count, 3 if flag == "1" else 8)
                    self.assertEqual(check.call_count, 4)
                    self.assertEqual(state.revision, rev + 4)

    def test_cache_key_epochs_spec_multiplier_context_and_raw_scale(self):
        state = ws._State(0, instrument("okx"))
        row = dict(bids=[["99", "123.45"]], asks=[["101", "1.00"]])
        stamp = 1000

        def book(feed_epoch=1):
            nonlocal stamp
            stamp += 1
            return ws._book("okx", state, row, {}, 1, feed_epoch, stamp)

        with patch.dict(os.environ, CROSSEX_OPTW_WS_SNAPSHOT_REUSE="1"), localcontext() as ctx:
            old = book()
            self.assertIs(book().bids, old.bids)
            state.epoch += 1
            new = book()
            self.assertIsNot(new.bids, old.bids)
            old, new = new, book(2)
            self.assertIsNot(new.bids, old.bids)
            state.inst.spec = replace(state.inst.spec, min_qty="2")
            old, new = new, book(2)
            self.assertIsNot(new.bids, old.bids)
            state.inst.quantity_multiplier = "1000"
            old, new = new, book(2)
            self.assertIsNot(new.asks, old.asks)
            row["asks"][0][1] = "1.000"
            old, new = new, book(2)
            self.assertIs(new.bids, old.bids)
            self.assertIsNot(new.asks, old.asks)
            self.assertEqual(str(new.asks[0][1]), "0.01000")
            ctx.prec = 2
            rounded = book(2)
            self.assertEqual(str(rounded.bids[0][1]), "1.2")
            ctx.clear_flags()
            self.assertIsNot(book(2).bids, rounded.bids)
            self.assertTrue(ctx.flags[Inexact])
            ctx.traps[Inexact] = True
            with self.assertRaises(Inexact):
                book(2)

    def test_full_tables_survive_hits_and_delta_invalidates_both_sides(self):
        state = ws._State(0, instrument("bybit"))
        bids = [[str(99 - i), "1"] for i in range(8)]
        asks = [["101", "2"]]

        def book(u, kind="snapshot", b=None, a=None):
            row = dict(b=bids if b is None else b, a=asks if a is None else a, u=u, seq=u)
            state.view = ws._book("bybit", state, row, {"type": kind}, 1, 1, u)
            return state.view

        with patch.dict(os.environ, CROSSEX_OPTW_WS_SNAPSHOT_REUSE="1"):
            old = book(10)
            self.assertIs(book(11).bids, old.bids)
            delta = book(12, "delta", [["99", "0"]], [])
            self.assertEqual(delta.bids[-1][0], Decimal("94"))
            new = book(13)
            self.assertIsNot(new.asks, old.asks)
            self.assertEqual(new.bids, old.bids)
            with self.assertRaisesRegex(ValueError, "empty_or_crossed_book"):
                book(14, a=[["99", "1"]])
            with self.assertRaisesRegex(ValueError, "bybit_regression"):
                book(12)

    def test_non_string_and_unusual_shapes_take_full_parser(self):
        state = ws._State(0, instrument("binance"))
        rows = dict(b=[["99", "1"]], a=[["101", "1"]])
        with patch.dict(os.environ, CROSSEX_OPTW_WS_SNAPSHOT_REUSE="1"), \
                patch.object(ws, "_apply", wraps=ws._apply) as parse:
            for u, ask in enumerate([["101", "1"], ["101", 1], ["101", "1", "extra"], ["101", "1"]]):
                rows["a"] = [ask]
                ws._book("binance", state, dict(rows, u=u), {}, 1, 1, 1000)
                self.assertEqual(parse.call_count, 2 * (u + 1))
            with self.assertRaisesRegex(ValueError, "invalid_level_shape"):
                ws._book("binance", state, dict(rows, u=4, a=[["101"]]), {}, 1, 1, 1000)

    def test_okx_duplicate_stale_and_extra_wire_fields(self):
        state = ws._State(0, instrument("okx"))
        row = dict(bids=[["99", "10", "0", "2"]], asks=[["101", "10", "0", "1"]])
        with patch.dict(os.environ, CROSSEX_OPTW_WS_SNAPSHOT_REUSE="1"):
            state.view = ws._book("okx", state, row, {}, 1, 1, 1000)
            with patch.object(ws, "_apply", wraps=ws._apply) as parse:
                self.assertIsNone(ws._book("okx", state, row, {}, 1, 1, 1000))
                row["bids"][0][3] = "3"
                view = ws._book("okx", state, row, {}, 2, 1, 1001)
                self.assertIsNot(view.bids, state.view.bids)
                self.assertIs(view.asks, state.view.asks)
                self.assertEqual(parse.call_count, 1)
                self.assertIsNone(ws._book("okx", state, row, {}, 3, 1, 999))
                with self.assertRaisesRegex(ValueError, "missing_exchange_time"):
                    ws._book("okx", state, row, {}, 3, 1, 0)
                self.assertEqual(parse.call_count, 1)


def quote_inputs(venues=("binance", "bitget")):
    now = 190800
    insts = [_inst(ex) for ex in venues]
    values = {k: v["default"] for k, v in SCHEMA.items()}
    values.update(usdc_live_enabled=1, usdc_maker_enabled=1)
    args = dict(instruments=insts, books=[Book([["100", "10"]], [["100.01", "10"]], now),
                                          Book([["101", "10"]], [["101.01", "10"]], now)],
                taker_fees=[".0002", ".0003"], maker_fees={i.market.key: "-.0002" for i in insts},
                funding=[dict(rate="0", history_ok=True, captured_at=now, interval=28800,
                              next=now + 3600, max_abs_24h="0") for _ in insts],
                turnovers=[2000000, 2000000], baseline_bps=0, values=values,
                available_usd=300, leg_cap_usd=150, open_interests=[
                    dict(usd=1000000, unit_verified=True, at=now, market_key=i.market.key) for i in insts],
                now=now)
    if "hyperliquid" in venues:
        args["fx_band"] = trading_fx_band("USDC", _fx_rows(now), now)
    return args


class MakerMemoTests(unittest.TestCase):
    def parity(self, args, error=None):
        outcomes, calls = [], []
        for flag in ("0", "1"):
            with patch.dict(os.environ, CROSSEX_OPTW_MAKER_MEMO=flag), \
                    patch.object(maker, "_reserved_edge", wraps=maker._reserved_edge) as edge:
                if error is None:
                    outcomes.append(maker.quote_maker(**args))
                else:
                    with self.assertRaisesRegex(ValueError, error) as raised:
                        maker.quote_maker(**args)
                    exc = raised.exception
                    outcomes.append((type(exc), exc.args, repr(vars(exc))))
                calls.append(edge.call_count)
        self.assertEqual(outcomes[0], outcomes[1])
        return outcomes[1], calls

    def test_quote_parity_for_both_legs_fx_and_rebates(self):
        for venues in (("binance", "bitget"), ("binance", "hyperliquid"), ("hyperliquid", "binance")):
            for leg in (0, 1):
                with self.subTest(venues=venues, leg=leg):
                    args = quote_inputs(venues)
                    args["maker_fees"].pop(args["instruments"][1 - leg].market.key)
                    quote, (off, on) = self.parity(args)
                    self.assertEqual(quote["maker_leg"], leg)
                    self.assertEqual(quote["reservation"]["maker_fee_rate"], "0")
                    self.assertLess(on, off)

    def test_multiplier_multilevel_step_down_and_rejection(self):
        args = quote_inputs()
        inst = args["instruments"][1]
        inst.quantity_multiplier, inst.tick = "1000", "10"
        inst.spec = replace(inst.spec, qty_step=".000001", min_qty=".000001", min_notional="5")
        args["instruments"][0].spec = replace(args["instruments"][0].spec, min_notional="5")
        args["maker_fees"].pop(inst.market.key)
        args["taker_fees"] = [0, 0]
        args["books"][1].bids = [["100.25", ".1"], ["100.23", "10"]]
        args["values"]["min_excess_bps"] = 20
        quote, (off, on) = self.parity(args)
        q = Decimal(quote["quantity"])
        self.assertLess(q, Decimal(quote["sizing"]["stepped_down_from"]))
        self.assertEqual(q, Decimal(quote["reservation"]["reserved_leg_native_qty"][1]) * 1000)
        self.assertLess(on, off)
        args["values"]["min_excess_bps"] = 22
        self.parity(args, "^review_rejected$")
        args["open_interests"] = [None, None]
        self.parity(args, "^oi_missing$")

    def test_distinct_decimal_scales_within_one_candidate(self):
        args = quote_inputs()
        args["maker_fees"].pop(args["instruments"][1].market.key)
        now = args["now"]
        args["books"] = [Book([[".90", "1000"]], [[".91", "1000"]], now),
                         Book([["1.0", "1000"]], [["1.1", "1000"]], now)]
        size_plan = maker.size_plan

        def size_with_repeated_scale(*a, edge_check, **kw):
            def check(q, fills, limits):
                self.assertEqual(fills[1]["deepest"], "1.0")
                fills = [fills[0], dict(fills[1], deepest=Decimal("1.00"))]
                self.assertTrue(edge_check(q, fills, limits))
                return edge_check(q, fills, limits)
            return size_plan(*a, edge_check=check, **kw)

        with patch.object(maker, "size_plan", size_with_repeated_scale):
            _, calls = self.parity(args)
        self.assertEqual(calls, [3, 2])

    def test_failed_pricing_is_retried_at_the_same_depth(self):
        args = quote_inputs()
        args["maker_fees"].pop(args["instruments"][1].market.key)
        size_plan, reserved_edge = maker.size_plan, maker._reserved_edge

        def retry_plan(*a, edge_check, **kw):
            def check(q, fills, limits):
                fills = [fills[0], dict(fills[1], deepest="100.99")]
                with patch.object(maker, "_reserved_edge", side_effect=ValueError("too_thin")):
                    self.assertFalse(edge_check(q, fills, limits))
                with patch.object(maker, "_reserved_edge", wraps=reserved_edge) as retry:
                    result = edge_check(q, fills, limits)
                    retry.assert_called_once()
                return result
            return size_plan(*a, edge_check=check, **kw)

        with patch.object(maker, "size_plan", retry_plan):
            self.parity(args)

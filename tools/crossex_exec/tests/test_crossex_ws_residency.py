"""WP1.2 验收：192 槽差量调度、安全腿固定、三态槽位不变量、滞回防抖与无重连热更新。"""
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.crossex_exec import ws_books as ws
from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.crossex_exec.prewarm import Prewarmer
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.crossex_exec.ws_residency import ResidencyPlanner
from tools.crossex_exec.tests.test_ws_books import ack, deliver, feed_for, instrument, snapshot


class ResidencyPlannerTests(unittest.TestCase):
    def _group(self, base, exchanges=("aster", "binance", "bybit", "okx", "gate", "bitget")):
        identity = (base, "USDT", "crypto", None, None)
        return identity, tuple(instrument(ex, base) for ex in exchanges)

    def test_pinned_legs_never_evicted_and_overflow_flagged(self):
        planner = ResidencyPlanner(capacity=2)
        g_btc = self._group("BTC", ("binance", "bybit"))
        g_eth = self._group("ETH", ("binance", "bybit"))
        g_pin = self._group("PIN", ("aster", "binance", "bybit"))
        quotes = {
            "binance|future|BTCUSDT": {"volume": "999999999", "mid": "50000"},
            "bybit|future|BTCUSDT": {"volume": "999999999", "mid": "50050"},
        }
        # 安全腿 2 个恰好占满容量 2：不得被高成交额 BTC 挤出。
        plan = planner.plan(
            [g_btc, g_eth, g_pin],
            quotes,
            pinned_keys=("aster|future|PINUSDT", "binance|future|PINUSDT"),
            now=1000.0,
        )
        self.assertFalse(plan.pinned_overflow)
        self.assertEqual(set(plan.markets), {"aster|future|PINUSDT", "binance|future|PINUSDT"})

        # 安全腿自身超出容量（3 > 2）：告警标记 pinned_overflow=True，绝不驱逐任何安全腿。
        plan_ov = planner.plan(
            [g_btc, g_pin],
            quotes,
            pinned_keys=("aster|future|PINUSDT", "binance|future|PINUSDT", "bybit|future|PINUSDT"),
            now=1000.0,
        )
        self.assertTrue(plan_ov.pinned_overflow)
        self.assertEqual(len(plan_ov.markets), 3)
        self.assertEqual(plan_ov.buckets["dex"], 0)
        self.assertEqual(plan_ov.buckets["cex"], 0)

    def test_dex_quota_3leg_packing_and_shared_cex_counting(self):
        # 总容量 20：35% DEX 池（7槽），50% CEX 池（10槽），15% 探索（3槽）。
        planner = ResidencyPlanner(capacity=20)
        groups = []
        quotes = {}
        # 5 个纯 CEX 大市值币（平价，超大成交额）。
        for n in range(5):
            base = f"BIG{n}"
            groups.append(self._group(base, ("binance", "bybit", "okx", "gate")))
            for ex in ("binance", "bybit", "okx", "gate"):
                quotes[f"{ex}|future|{base}USDT"] = {"volume": "500000000", "mid": "100"}
        # 3 个 Aster 中小币（带价差偏离，Aster 仅 15 万成交额）。
        for n in range(3):
            base = f"DEX{n}"
            groups.append(self._group(base, ("aster", "binance", "bybit", "okx", "gate", "bitget")))
            quotes[f"aster|future|{base}USDT"] = {"volume": "150000", "mid": "100.40"}
            for ex in ("binance", "bybit", "okx", "gate", "bitget"):
                quotes[f"{ex}|future|{base}USDT"] = {"volume": "20000000", "mid": "100.00"}

        plan = planner.plan(groups, quotes, now=1000.0)
        self.assertLessEqual(len(plan.markets), 20)
        # 至少入选 2 个 DEX 币组，且每个 DEX 币组只占 3 槽（aster + 2 个最优低费 CEX，而非 6 槽）。
        dex_bases = {i.base for i in plan.markets.values() if i.market.exchange == "aster"}
        self.assertGreaterEqual(len(dex_bases), 2)
        for base in dex_bases:
            legs = [i for i in plan.markets.values() if i.base == base]
            self.assertEqual(len(legs), 3)
            self.assertIn("aster", {i.market.exchange for i in legs})
            self.assertNotIn("bitget", {i.market.exchange for i in legs})
        # 验证 allowed_edges 仅包含实际入选且同类的不同交易所腿。
        for a, b in plan.allowed_edges:
            self.assertIn(a, plan.markets)
            self.assertIn(b, plan.markets)
            self.assertEqual(plan.markets[a].base, plan.markets[b].base)
            self.assertNotEqual(plan.markets[a].market.exchange, plan.markets[b].market.exchange)

    def test_hysteresis_min_residency_challenger_streak_and_rotation_cap(self):
        # 容量 6，仅放 DEX 组（每组 3 槽 => 最多 2 组）。
        planner = ResidencyPlanner(
            capacity=6,
            min_residency_seconds=900.0,
            challenger_streak=3,
            challenger_margin=1.20,
            rotation_window_seconds=300.0,
            max_rotations_per_window=1,
        )
        g1 = self._group("AA", ("aster", "binance", "bybit"))
        g2 = self._group("BB", ("aster", "binance", "bybit"))
        g3 = self._group("CC", ("aster", "binance", "bybit"))
        g4 = self._group("DD", ("aster", "binance", "bybit"))

        def make_quotes(scores):
            q = {}
            for base, spread in scores.items():
                q[f"aster|future|{base}USDT"] = {"volume": "500000", "mid": str(100.0 + spread)}
                q[f"binance|future|{base}USDT"] = {"volume": "5000000", "mid": "100.0"}
                q[f"bybit|future|{base}USDT"] = {"volume": "5000000", "mid": "100.0"}
            return q

        # 冷启动 t=0：AA/BB 进驻。
        p0 = planner.plan([g1, g2, g3, g4], make_quotes({"AA": 0.5, "BB": 0.4, "CC": 0.1, "DD": 0.1}), now=0.0)
        self.assertEqual({i.base for i in p0.markets.values()}, {"AA", "BB"})

        # t=300s（未满 900s 最小驻留）：即便 CC/DD 价差飙升，也不得提前驱逐 AA/BB。
        hot_q = make_quotes({"AA": 0.1, "BB": 0.1, "CC": 2.0, "DD": 2.0})
        for step in range(4):
            p = planner.plan([g1, g2, g3, g4], hot_q, now=300.0 + step * 30.0)
            self.assertEqual({i.base for i in p.markets.values()}, {"AA", "BB"})

        # t=1000s（已满 900s）：挑战者必须连续 3 轮胜出才替换，前 2 轮不换，第 3 轮仅换 1 组（受窗口上限=1 限制）。
        p1 = planner.plan([g1, g2, g3, g4], hot_q, now=1000.0)
        p2 = planner.plan([g1, g2, g3, g4], hot_q, now=1030.0)
        self.assertEqual({i.base for i in p1.markets.values()}, {"AA", "BB"})
        self.assertEqual({i.base for i in p2.markets.values()}, {"AA", "BB"})
        p3 = planner.plan([g1, g2, g3, g4], hot_q, now=1060.0)
        bases_p3 = {i.base for i in p3.markets.values()}
        self.assertEqual(len(bases_p3), 2)
        self.assertEqual(len(bases_p3 & {"CC", "DD"}), 1)
        self.assertEqual(len(bases_p3 & {"AA", "BB"}), 1)


class IncrementalWsAndPrewarmerTests(unittest.TestCase):
    def test_ws_reconcile_keeps_unchanged_live_and_enforces_three_state_capacity(self):
        keep_inst = instrument("binance", "BTC")
        drop_inst = instrument("binance", "ETH")
        add_inst = instrument("aster", "ALGO")
        bus = CandidateBus()
        engine = ws.WsBooks([keep_inst, drop_inst], bus=bus)
        feed = feed_for(engine, keep_inst)
        sub_cmd = feed.wire.commands()[0]
        deliver(feed, ack(feed, sub_cmd))
        now = time.time()
        stamp = int(now * 1000)
        deliver(feed, snapshot(keep_inst, stamp, u=10), now)
        deliver(feed, snapshot(drop_inst, stamp, u=10), now)
        self.assertIsNotNone(engine.read_books([keep_inst, drop_inst], now)[0])

        # 容量=2：要求移除 ETH、新增 Aster ALGO。此时 ETH 尚在等待 UNSUBSCRIBE ACK，ALGO 必须排队不得超额！
        res = engine.reconcile(
            {keep_inst.market.key: keep_inst, add_inst.market.key: add_inst},
            capacity=2,
        )
        self.assertEqual(res["kept"], [keep_inst.market.key])
        self.assertEqual(res["removed"], [drop_inst.market.key])
        self.assertEqual(res["added"], [])
        self.assertEqual(res["pending_adds"], 1)
        self.assertLessEqual(res["occupied"], 2)

        # 未变更市场 BTC 的连接、slot epoch 和新鲜盘口保持完全不受影响！
        books_keep, tok = engine.read_books([keep_inst], now)
        self.assertIsNotNone(books_keep)
        self.assertEqual(tok.epochs[0], (keep_inst.market.key, 1, 0))
        self.assertEqual(engine.read_books([drop_inst], now), (None, "inactive_book"))

        # feed.sync() 发出 ETH 的 UNSUBSCRIBE，未收到 ACK 前仍占槽，绝不提前接纳 ALGO。
        feed.sync()
        unsub_cmd = feed.wire.commands()[-1]
        self.assertEqual(unsub_cmd["method"], "UNSUBSCRIBE")
        self.assertEqual(unsub_cmd["params"], ["ethusdt@depth5@100ms"])
        occ_before = engine.occupancy()
        self.assertEqual(occ_before["enabled"], 1)
        self.assertEqual(occ_before["unsub_pending"], 1)
        self.assertEqual(occ_before["occupied"], 2)

        # 伪造错误/旧 request id 的 ACK 不得释放槽位。
        deliver(feed, {"result": None, "id": 99999}, now + 0.05)
        self.assertEqual(engine.occupancy()["occupied"], 2)

        # 收到正确 UNSUBSCRIBE ACK 后，自动回收 ETH 槽并接纳 ALGO（总占用仍 <= 2）。
        deliver(feed, ack(feed, unsub_cmd), now + 0.1)
        occ_after = engine.occupancy()
        self.assertEqual(occ_after["occupied"], 2)
        self.assertEqual(occ_after["unsub_pending"], 0)
        self.assertEqual(occ_after["pending_adds"], 0)
        self.assertEqual(set(engine.active_markets()), {keep_inst.market.key, add_inst.market.key})
        # BTC 依然在同一 live feed 上保持原 epoch 与盘口。
        self.assertIsNotNone(engine.read_books([keep_inst], now + 0.1)[0])

    def test_prewarmer_reconcile_preserves_kept_caches_and_prunes_removed(self):
        keep_inst = instrument("binance", "BTC")
        drop_inst = instrument("binance", "ETH")
        add_inst = instrument("aster", "ALGO")
        store = Store(":memory:")
        self.addCleanup(store.close)
        market = SimpleNamespace(clock=lambda: 1000.0, client=Mock())
        warmer = Prewarmer(market, Mock(), [keep_inst, drop_inst])
        warmer.current[keep_inst.market.key] = {"rate": "0.0001", "next": 5000.0, "interval": 28800.0, "captured_at": 1000.0}
        warmer.current[drop_inst.market.key] = {"rate": "0.0001", "next": 5000.0, "interval": 28800.0, "captured_at": 1000.0}
        warmer.history[keep_inst.market.key] = (1000.0, 2000.0, ())
        warmer.history[drop_inst.market.key] = (1000.0, 2000.0, ())
        warmer.oi[drop_inst.market.key] = [{"symbol": "ETHUSDT"}]

        warmer.reconcile([keep_inst, add_inst])
        self.assertIn(keep_inst.market.key, warmer.current)
        self.assertIn(keep_inst.market.key, warmer.history)
        self.assertNotIn(drop_inst.market.key, warmer.current)
        self.assertNotIn(drop_inst.market.key, warmer.history)
        self.assertNotIn(drop_inst.market.key, warmer.oi)
        self.assertIn("ALGOUSDT", warmer.groups["aster"])

    def test_coordinator_refresh_uses_incremental_reconcile_without_retire(self):
        from tools.crossex_exec.__main__ import Phase3Coordinator
        store = Store(":memory:")
        self.addCleanup(store.close)
        store.set_meta("phase3_runtime", {"version": 1, "mode": 3, "updated_at": 1000.0, "source": "admin_api"})
        btc_bn = instrument("binance", "BTC")
        btc_bb = instrument("bybit", "BTC")
        eth_bn = instrument("binance", "ETH")
        eth_bb = instrument("bybit", "ETH")
        engine = SimpleNamespace(
            market=SimpleNamespace(mapping={i.market.key: i for i in (btc_bn, btc_bb, eth_bn, eth_bb)}),
            accounts=Mock(),
            bases=None,
            universe=Mock(),
            alert_sink=None,
            ws_books=None,
            prewarmer=None,
            ws_markets={},
            ws_session=None,
            phase3_mode=0,
            phase3_version=-1,
            ws_counts={},
            ws_latency={},
            _ws_recent={},
            on_account_publish=None,
            active_maker_pair=lambda: None,
            clock=time.time,
        )
        coord = Phase3Coordinator(engine, store, {}, [])
        sel1 = ({btc_bn.market.key: btc_bn, btc_bb.market.key: btc_bb}, {btc_bn.market.key: "BTC", btc_bb.market.key: "BTC"})
        sel2 = (
            {btc_bn.market.key: btc_bn, btc_bb.market.key: btc_bb, eth_bn.market.key: eth_bn, eth_bb.market.key: eth_bb},
            {btc_bn.market.key: "BTC", btc_bb.market.key: "BTC", eth_bn.market.key: "ETH", eth_bb.market.key: "ETH"},
        )
        try:
            with patch.object(Prewarmer, "start"), patch.object(ws.WsBooks, "start"):
                with patch.object(coord, "_select", return_value=sel1):
                    coord.refresh()
                ws_obj = coord.ws
                warmer_obj = coord.warmer
                self.assertIsNotNone(ws_obj)
                self.assertEqual(coord._retire_count, 0)
                coord.next_catalog = 0
                with patch.object(coord, "_select", return_value=sel2):
                    coord.refresh()
                # 选集变更不得重建 WsBooks / Prewarmer，且 retires 保持为 0！
                self.assertIs(coord.ws, ws_obj)
                self.assertIs(coord.warmer, warmer_obj)
                self.assertEqual(coord._retire_count, 0)
                self.assertEqual(coord._reconcile_count, 1)
                self.assertEqual(set(engine.ws_markets), set(sel2[0]))
        finally:
            coord.stop()

    def test_readd_during_unsub_waits_for_ack_and_bumps_monotonic_epoch(self):
        keep_inst = instrument("binance", "BTC")
        flip_inst = instrument("binance", "ETH")
        engine = ws.WsBooks([keep_inst, flip_inst])
        feed = feed_for(engine, keep_inst)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        now = time.time()
        stamp = int(now * 1000)
        deliver(feed, snapshot(keep_inst, stamp, u=10), now)
        deliver(feed, snapshot(flip_inst, stamp, u=10), now)

        # 移除 ETH 后发送 UNSUBSCRIBE，未收到 ACK 前立刻重新加入 ETH：不得提前 enabled！
        engine.reconcile({keep_inst.market.key: keep_inst}, capacity=2)
        feed.sync()
        unsub_cmd = feed.wire.commands()[-1]
        self.assertEqual(unsub_cmd["method"], "UNSUBSCRIBE")
        engine.reconcile({keep_inst.market.key: keep_inst, flip_inst.market.key: flip_inst}, capacity=2)
        self.assertNotIn(flip_inst.market.key, engine.active_markets())
        self.assertEqual(engine.occupancy()["pending_adds"], 1)

        # UNSUBSCRIBE ACK 到齐后自动回收旧槽并接纳，且新槽 epoch 严格大于历史代号（>= 2）。
        deliver(feed, ack(feed, unsub_cmd), now + 0.1)
        self.assertIn(flip_inst.market.key, engine.active_markets())
        self.assertEqual(engine.occupancy()["pending_adds"], 0)
        with engine._lock:
            _, new_slot = engine._index[flip_inst.market.key]
            new_epoch = new_slot.epoch
        self.assertGreaterEqual(new_epoch, 2)

    def test_priority_pinned_add_jumps_ahead_of_queued_non_pinned_add(self):
        keep_inst = instrument("binance", "BTC")
        drop_inst = instrument("binance", "ETH")
        normal_add = instrument("aster", "ALGO")
        pinned_add = instrument("aster", "SOL")
        engine = ws.WsBooks([keep_inst, drop_inst])
        feed = feed_for(engine, keep_inst)
        deliver(feed, ack(feed, feed.wire.commands()[0]))

        # 第 1 次 reconcile：退 ETH、排普通新增 ALGO。
        engine.reconcile({keep_inst.market.key: keep_inst, normal_add.market.key: normal_add}, capacity=2)
        feed.sync()
        unsub_cmd = feed.wire.commands()[-1]
        # 第 2 次 reconcile：仅 1 条 Pinned 腿 SOL（未超出总容量 2），退订 ACK 前仍必须严守 occupied <= 2！
        engine.reconcile(
            {
                keep_inst.market.key: keep_inst,
                normal_add.market.key: normal_add,
                pinned_add.market.key: pinned_add,
            },
            capacity=2,
            priority_keys=(pinned_add.market.key,),
        )
        occ_before = engine.occupancy()
        self.assertEqual(occ_before["occupied"], 2)
        self.assertNotIn(pinned_add.market.key, engine.active_markets())
        self.assertNotIn(normal_add.market.key, engine.active_markets())
        # UNSUBSCRIBE ACK 释放空槽后，安全腿 SOL 抢先于普通腿 ALGO 获准接纳，且总占用保持 <= 2！
        deliver(feed, ack(feed, unsub_cmd))
        self.assertIn(pinned_add.market.key, engine.active_markets())
        self.assertNotIn(normal_add.market.key, engine.active_markets())
        self.assertEqual(engine.occupancy()["occupied"], 2)

        # 真实 Pinned 溢出（len(priority_keys) > capacity）：允许安全腿超额接纳。
        p3 = instrument("aster", "DOGE")
        engine.reconcile(
            {
                keep_inst.market.key: keep_inst,
                pinned_add.market.key: pinned_add,
                p3.market.key: p3,
            },
            capacity=2,
            priority_keys=(keep_inst.market.key, pinned_add.market.key, p3.market.key),
        )
        self.assertEqual(set(engine.active_markets()), {keep_inst.market.key, pinned_add.market.key, p3.market.key})

    def test_configure_respects_barrier_and_reaped_keys_and_bus_rejects_unversioned(self):
        a = instrument("binance", "BTC")
        b = instrument("binance", "ETH")
        engine = ws.WsBooks([a, b])
        feed = feed_for(engine, a)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        engine.reconcile({a.market.key: a}, capacity=1)
        feed.sync()
        unsub_cmd = feed.wire.commands()[-1]
        # 退订未 ACK 前用 replace_instrument 重加 b，不得绕过退订屏障与容量=1 上限。
        b2 = replace(b, tick="0.25")
        engine.replace_instrument(b2)
        self.assertNotIn(b.market.key, engine.active_markets())
        self.assertEqual(engine.occupancy()["occupied"], 2)  # a enabled + b unsub_pending
        deliver(feed, ack(feed, unsub_cmd))
        # ACK 后因 capacity=1 且 a 仍在位，b2 仍须停留在 pending_adds，不越界。
        self.assertNotIn(b.market.key, engine.active_markets())
        self.assertEqual(engine.occupancy()["occupied"], 1)
        # 已被回收的键再次 unsubscribe 不抛 KeyError。
        engine.unsubscribe("aster|future|NOPEUSDT")

        # CandidateBus 进入版本化模式后，拒绝旧版本及无版本 compile。
        c_peer = instrument("bybit", "BTC")
        bus = CandidateBus()
        bus.set_allowed_edges({(a.market.key, c_peer.market.key)})
        self.assertTrue(bus.compile([a, c_peer], topology_version=2) is not False)
        self.assertFalse(bus.compile([a], topology_version=1))
        self.assertFalse(bus.compile([a]))
        self.assertIn(a.market.key, bus._edges)

    def test_stale_compile_and_prewarmer_old_generation_and_spec_change_reset(self):
        a = instrument("binance", "BTC")
        b = instrument("bybit", "BTC")
        bus = CandidateBus()
        bus.set_allowed_edges({(a.market.key, b.market.key)})
        self.assertTrue(bus.compile([a, b], topology_version=2) is not False)
        self.assertFalse(bus.compile([a], topology_version=1))
        self.assertIn(a.market.key, bus._edges)

        # Prewarmer 移除后重加或规格变更均递增代号并清理缓存；旧代号在途回写必须被丢弃。
        market = SimpleNamespace(clock=lambda: 1000.0, client=Mock())
        warmer = Prewarmer(market, Mock(), [a])
        first_gen = warmer._active_gen[a.market.key]
        warmer.oi[a.market.key] = [{"symbol": "BTCUSDT"}]
        warmer.marks["BTCUSDT"] = {"symbol": "BTCUSDT", "markPrice": "100", "time": 1000000}
        a_v2 = replace(a, tick="0.5")
        warmer.reconcile([a_v2])
        self.assertGreater(warmer._active_gen[a.market.key], first_gen)
        self.assertNotIn(a.market.key, warmer.oi)
        self.assertNotIn("BTCUSDT", warmer.marks)

        def slow_fetch(ex, url):
            warmer.reconcile([])
            warmer.reconcile([a_v2])
            warmer.marks["BTCUSDT"] = {"symbol": "BTCUSDT", "markPrice": "100", "time": 1000000}
            return {"symbol": "BTCUSDT", "openInterest": "10", "time": 1000000}
        market.client.fetch.side_effect = slow_fetch
        warmer.marks["BTCUSDT"] = {"symbol": "BTCUSDT", "markPrice": "100", "time": 1000000}
        warmer._fetch(("binance", "oi", "BTCUSDT"))
        self.assertNotIn(a.market.key, warmer.oi)

        # Binance 批量 funding 响应缺失某同代 symbol 时，必须删除旧 marks。
        warmer.marks["BTCUSDT"] = {"symbol": "BTCUSDT", "markPrice": "100", "time": 1000000}
        market.client.fetch.side_effect = lambda ex, url: []
        market._cached_funding_info = lambda ex, at: {}
        warmer._fetch(("binance", "funding", ""))
        self.assertNotIn("BTCUSDT", warmer.marks)

    def test_planner_locks_resident_across_dex_arrival_and_resets_on_overflow(self):
        planner = ResidencyPlanner(capacity=3, min_residency_seconds=900.0, challenger_streak=3)
        g_cex = (("AA", "USDT", "crypto", None, None),
                 tuple(instrument(ex, "AA") for ex in ("binance", "bybit", "okx")))
        g_chal = (("BB", "USDT", "crypto", None, None),
                  tuple(instrument(ex, "BB") for ex in ("aster", "binance", "bybit")))
        q1 = {
            "binance|future|AAUSDT": {"volume": "9000000", "mid": "100.0"},
            "bybit|future|AAUSDT": {"volume": "8000000", "mid": "100.2"},
            "okx|future|AAUSDT": {"volume": "1000000", "mid": "100.0"},
        }
        p1 = planner.plan([g_cex], q1, now=0.0)
        locked = set(p1.markets)
        self.assertEqual(len(locked), 3)
        # 15 分钟内 AA 新增 Aster 腿且出现新 DEX 竞争组 BB：AA 原锁定的 CEX 腿不得提前失锁！
        g_cex_plus_dex = (("AA", "USDT", "crypto", None, None),
                          tuple(instrument(ex, "AA") for ex in ("aster", "binance", "bybit", "okx")))
        q2 = dict(q1, **{
            "aster|future|AAUSDT": {"volume": "99999999", "mid": "105.0"},
            "aster|future|BBUSDT": {"volume": "99999999", "mid": "105.0"},
            "binance|future|BBUSDT": {"volume": "9000000", "mid": "100.0"},
            "bybit|future|BBUSDT": {"volume": "8000000", "mid": "100.0"},
        })
        p2 = planner.plan([g_cex_plus_dex, g_chal], q2, now=300.0)
        self.assertEqual(set(p2.markets), locked)

        # 超过 900s 后 BB 连胜 2 轮、第 3 轮回落未胜出 => 计数必须清零，第 4 轮胜出不得立即替换。
        q_bb_win = dict(q1, **{
            "aster|future|BBUSDT": {"volume": "500000", "mid": "105.0"},
            "binance|future|BBUSDT": {"volume": "9000000", "mid": "100.0"},
            "bybit|future|BBUSDT": {"volume": "8000000", "mid": "100.0"},
        })
        q_bb_lose = dict(q_bb_win, **{"aster|future|BBUSDT": {"volume": "500000", "mid": "100.0"}})
        planner.plan([g_cex, g_chal], q_bb_win, now=1000.0)
        planner.plan([g_cex, g_chal], q_bb_win, now=1030.0)
        planner.plan([g_cex, g_chal], q_bb_lose, now=1060.0)
        p_after = planner.plan([g_cex, g_chal], q_bb_win, now=1090.0)
        self.assertEqual({i.base for i in p_after.markets.values()}, {"AA"})

        # Pinned 溢出时提前返回必须清空挑战计数与旧驻留组时间戳。
        p_extra = [instrument("aster", f"P{i}") for i in range(4)]
        p_ov = planner.plan(
            [g_cex, g_chal], q_bb_win,
            pinned_keys=[i.market.key for i in p_extra],
            pinned_instruments={i.market.key: i for i in p_extra},
            now=1120.0,
        )
        self.assertTrue(p_ov.pinned_overflow)
        self.assertEqual(planner._challenger_streaks, {})
        self.assertEqual(planner._resident_groups, {})

    def test_coordinator_edges_ignore_unclassified_and_drain_skips_replan(self):
        a = instrument("binance", "BTC")
        b = instrument("bybit", "BTC")
        # 缺失分类（None == None）不得被授权配对。
        self.assertEqual(Phase3Coordinator._edges_from_classes({a.market.key: a, b.market.key: b}, {}), frozenset())

        # 有缺失 instrument 的活跃订单必须判定 complete=False 并冻结驱逐，且排空 pending_adds 不触发重复规划。
        c = instrument("aster", "BTC")
        store = SimpleNamespace(
            meta=lambda k, d=None: ({"mode": 1, "version": 1, "updated_at": 1000.0, "source": "admin_api"} if k == "phase3_runtime"
                                    else ({} if k in ("symbol_mappings", "universe_decisions")
                                          else ({i.market.key: {"volume": "1000000", "mid": "100"} for i in (a, b, c)}
                                                if k == "market_tickers" else d))),
            pairs=lambda active=True: [],
            iter_orders=lambda **kw: [{"state": "SUBMITTED"}],  # 缺失 instrument！
            event=Mock(),
        )
        engine = SimpleNamespace(
            market=SimpleNamespace(mapping={i.market.key: i for i in (a, b, c)}, clock=lambda: 1000.0),
            accounts=Mock(),
            universe=SimpleNamespace(eligibility_details=lambda inst, **kw: {"category": "crypto", "underlying_market": None}),
            bases=None,
            active_maker_pair=lambda: None,
            alert_sink=None,
            _ws_recent={},
        )
        coord = Phase3Coordinator(engine, store, {}, [])
        pinned, complete = coord._pinned_instruments()
        self.assertFalse(complete)
        self.assertEqual(pinned, {})
        # 验证 pending drain 路径不重复调用 _select / planner.plan。
        coord.ws = SimpleNamespace(
            occupancy=lambda: {"pending_adds": 1},
            reconcile=Mock(),
            active_markets=lambda: {a.market.key: a},
        )
        coord.warmer = SimpleNamespace(reconcile=Mock())
        coord.version = 1
        coord.next_catalog = time.monotonic() + 100.0
        coord._next_pending_drain = 0.0
        coord._last_target_markets = {a.market.key: a}
        coord._last_target_classes = {a.market.key: ("BTC", "USDT", "crypto", None, None)}
        coord._select = Mock(side_effect=AssertionError("drain_must_not_replan"))
        coord.refresh()
        coord.ws.reconcile.assert_called_once()
        coord.warmer.reconcile.assert_called_once()

    def test_topology_sync_after_auto_ack_global_incumbency_and_stale_priority_guard(self):
        # 1) 不在目标中的旧 priority_key 不得触发真实 Pinned 溢出绕过容量上限。
        a = instrument("binance", "BTC")
        b = instrument("binance", "ETH")
        p = instrument("aster", "SOL")
        stale = instrument("aster", "OLD")
        engine = ws.WsBooks([a, b], capacity=2)
        feed = feed_for(engine, a)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        engine.reconcile({a.market.key: a, p.market.key: p}, capacity=1,
                         priority_keys=(p.market.key, stale.market.key))
        feed.sync()
        # 此时 a enabled + b unsub_pending = 2 > cap=1，有效目标中仅有 1 条 pinned (p)，不得在 ACK 前超额接纳。
        self.assertNotIn(p.market.key, engine.active_markets())

        # 2) 全局成熟驻留组不被低分跨桶 DEX 新组直接挤出（必须通过滞回/连胜）。
        planner = ResidencyPlanner(capacity=6, min_residency_seconds=900.0, challenger_streak=3)
        g_c1 = (("C1", "USDT", "crypto", None, None),
                tuple(instrument(ex, "C1") for ex in ("binance", "bybit", "okx")))
        g_c2 = (("C2", "USDT", "crypto", None, None),
                tuple(instrument(ex, "C2") for ex in ("binance", "bybit", "okx")))
        g_dex_low = (("DX", "USDT", "crypto", None, None),
                     tuple(instrument(ex, "DX") for ex in ("aster", "binance")))
        q = {
            "binance|future|C1USDT": {"volume": "9000000", "mid": "100.0"},
            "bybit|future|C1USDT": {"volume": "8000000", "mid": "100.4"},
            "okx|future|C1USDT": {"volume": "7000000", "mid": "100.0"},
            "binance|future|C2USDT": {"volume": "9000000", "mid": "100.0"},
            "bybit|future|C2USDT": {"volume": "8000000", "mid": "100.3"},
            "okx|future|C2USDT": {"volume": "7000000", "mid": "100.0"},
            "aster|future|DXUSDT": {"volume": "100000", "mid": "100.01"},
            "binance|future|DXUSDT": {"volume": "100000", "mid": "100.0"},
        }
        p0 = planner.plan([g_c1, g_c2], q, now=0.0)
        self.assertEqual({i.base for i in p0.markets.values()}, {"C1", "C2"})
        p1 = planner.plan([g_c1, g_c2, g_dex_low], q, now=1000.0)
        self.assertEqual({i.base for i in p1.markets.values()}, {"C1", "C2"})

        # 3) pending_adds==0 但 WS 拓扑版本因 ACK 自动推进时，refresh 立即同步 engine.ws_markets 与 warmer。
        store = SimpleNamespace(
            meta=lambda k, d=None: {"mode": 1, "version": 1, "updated_at": 1000.0, "source": "admin_api"}
            if k == "phase3_runtime" else d,
            pairs=lambda active=True: [],
            iter_orders=lambda **kw: [],
            event=Mock(),
        )
        eng = SimpleNamespace(
            market=SimpleNamespace(mapping={a.market.key: a, p.market.key: p}, clock=lambda: 1000.0),
            accounts=Mock(), universe=Mock(), bases=None, active_maker_pair=lambda: None,
            alert_sink=None, _ws_recent={}, ws_markets={},
        )
        coord = Phase3Coordinator(eng, store, {}, [])
        coord.ws = SimpleNamespace(
            occupancy=lambda: {"pending_adds": 0},
            topology_version=lambda: 5,
            active_markets=lambda: {a.market.key: a, p.market.key: p},
            reconcile=Mock(),
        )
        coord.warmer = SimpleNamespace(reconcile=Mock())
        coord.version = 1
        coord._synced_ws_topology_ver = 4
        coord.next_catalog = time.monotonic() + 100.0
        coord._last_target_classes = {a.market.key: ("BTC",), p.market.key: ("SOL",)}
        coord._select = Mock(side_effect=AssertionError("topo_sync_must_not_replan"))
        coord.refresh()
        self.assertEqual(set(eng.ws_markets), {a.market.key, p.market.key})
        coord.warmer.reconcile.assert_called_once()
        self.assertEqual(coord._synced_ws_topology_ver, 5)

        # 4) 活跃 pair 缺失 1 条腿或迭代器中途抛错时保留已采集腿并标记 complete=False。
        def partial_orders(**kw):
            yield {"instrument": a.dump()}
            raise RuntimeError("db_boom")
        store2 = SimpleNamespace(
            pairs=lambda active=True: [{"instruments": [p.dump()]}],  # 仅 1 腿
            iter_orders=partial_orders,
            event=Mock(),
        )
        coord2 = Phase3Coordinator(eng, store2, {}, [])
        got_pinned, ok = coord2._pinned_instruments()
        self.assertFalse(ok)
        self.assertEqual(set(got_pinned), {a.market.key, p.market.key})

    def test_prewarmer_private_loop_warms_fees_and_bitget_after_empty_start_reconcile(self):
        """回归测试：空集合启动的 Prewarmer 在 reconcile 注入标的与 Bitget 腿后，必须立即预热费率与 Bitget 设置，不得锁死 2700s 或永久跳过 Bitget。"""
        bn = instrument("binance", "BTC")
        aster = instrument("aster", "BTC")
        bg = instrument("bitget", "BTC")
        hl = instrument("hyperliquid", "ETH")
        fee_calls = []
        bg_calls = []
        lev_calls = []
        dummy_http = SimpleNamespace(warm_pool=lambda **kw: None, maintain_pool=lambda: None)

        def fake_fees(insts, **kw):
            keys = tuple(i.market.key for i in insts)
            fee_calls.append(keys)
            return {k: "0.00035" for k in keys}

        accounts = SimpleNamespace(
            cross=SimpleNamespace(http=dummy_http),
            bitget=SimpleNamespace(http=dummy_http),
            fees=fake_fees,
            refresh_cross_leverage=lambda **kw: lev_calls.append(kw),
            prewarm_bitget_settings=lambda sym: bg_calls.append(sym),
        )
        market = SimpleNamespace(clock=lambda: 1000.0)
        warmer = Prewarmer(market, accounts, ())
        t = threading.Thread(target=warmer._private_loop, daemon=True)
        t.start()
        try:
            # 1. 空集合启动阶段不应误把 fees 设为 2700s 冷却或跳过后续 Bitget
            deadline = time.monotonic() + 2.0
            while not lev_calls and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(fee_calls, [])
            self.assertEqual(bg_calls, [])

            # 2. reconcile 注入首批量合约（含 Aster 与 Bitget）后，2.5s 内必须触发全量费率与 Bitget 预热
            warmer.reconcile([bn, aster, bg])
            deadline = time.monotonic() + 3.5
            while (len(fee_calls) < 1 or len(bg_calls) < 1) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(len(fee_calls), 1)
            self.assertEqual(set(fee_calls[-1]), {bn.market.key, aster.market.key, bg.market.key})
            self.assertIn(bg.symbol, bg_calls)

            # 3. 再次 reconcile 轮换加入新腿（hl）时，必须立即触发新一轮费率预热（不等 2700s）
            before_n = len(fee_calls)
            warmer.reconcile([bn, aster, bg, hl])
            deadline = time.monotonic() + 3.5
            while len(fee_calls) <= before_n and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreater(len(fee_calls), before_n)
            self.assertEqual(set(fee_calls[-1]), {bn.market.key, aster.market.key, bg.market.key, hl.market.key})
        finally:
            warmer.request_stop()
            t.join(timeout=3.0)


class TradabilityFirstResidencyTests(unittest.TestCase):
    def _usdc_inst(self, ex, base):
        inst = instrument(ex, base)
        return replace(
            inst,
            market=replace(inst.market, raw_symbol=base),
            spec=replace(inst.spec, quote="USDC"),
            symbol=f"{ex.upper()}_FUTURE_{base}_USDC",
        )

    def _group(self, base, legs, quote_group="USD_STABLE"):
        return (base, quote_group, "crypto", None, None), tuple(legs)

    def test_volume_floor_hysteresis_invalid_values_and_pinned_immunity(self):
        from tools.crossex_exec.ws_residency import _leg_passes_volume
        planner = ResidencyPlanner(capacity=12, min_residency_seconds=900.0)
        az_ast = instrument("aster", "AZTEC")
        az_hl = self._usdc_inst("hyperliquid", "AZTEC")
        az_bn = instrument("binance", "AZTEC")
        az_ok = instrument("okx", "AZTEC")
        pin_ast = instrument("aster", "PINCOIN")
        pin_bn = instrument("binance", "PINCOIN")
        g_az = self._group("AZTEC", (az_ast, az_hl, az_bn, az_ok))
        g_pin = self._group("PINCOIN", (pin_ast, pin_bn))

        floors = {"aster": 100000.0, "default": 500000.0}
        # 边界与非法成交额值检查：inclusive >=，拒绝 NaN / inf / bool / 负值
        self.assertTrue(_leg_passes_volume(az_ast, {az_ast.market.key: {"volume": "100000"}}, floors))
        self.assertFalse(_leg_passes_volume(az_ast, {az_ast.market.key: {"volume": "99999.9"}}, floors))
        self.assertFalse(_leg_passes_volume(az_ast, {az_ast.market.key: {"volume": "nan"}}, floors))
        self.assertFalse(_leg_passes_volume(az_ast, {az_ast.market.key: {"volume": "inf"}}, floors))
        self.assertFalse(_leg_passes_volume(az_ast, {az_ast.market.key: {"volume": True}}, floors))
        self.assertFalse(_leg_passes_volume(az_ast, {az_ast.market.key: {"volume": "-10"}}, floors))

        quotes = {
            az_ast.market.key: {"volume": "47500", "mid": "1.12"},       # <100k 僵尸 Aster 腿
            az_hl.market.key: {"volume": "2480000", "mid": "1.00"},      # >=500k 健康 HL 腿
            az_bn.market.key: {"volume": "15600000", "mid": "1.0006"},
            az_ok.market.key: {"volume": "5900000", "mid": "1.0006"},
            pin_ast.market.key: {"volume": "0", "mid": "1.0"},           # 安全腿即使成交额 0 也不得被驱逐
        }
        plan = planner.plan(
            [g_az, g_pin],
            quotes,
            pinned_keys=(pin_ast.market.key, pin_bn.market.key),
            pinned_instruments={pin_ast.market.key: pin_ast, pin_bn.market.key: pin_bn},
            now=1000.0,
            volume_floors=floors,
            fx_rates={"USDC": 1.0006},
            dex_live_exchanges=frozenset(("aster", "hyperliquid")),
        )
        self.assertIn(pin_ast.market.key, plan.markets)
        self.assertIn(pin_bn.market.key, plan.markets)
        self.assertIn(az_hl.market.key, plan.markets)
        self.assertNotIn(az_ast.market.key, plan.markets)

        # 验证已驻留腿 15% 滞回保护（$86k 保留、$84k 退出），而新挑战腿 $99k 被拒。
        p_h = ResidencyPlanner(capacity=12, min_residency_seconds=900.0)
        a1 = instrument("aster", "KEEP")
        b1 = instrument("binance", "KEEP")
        a2 = instrument("aster", "NEWB")
        b2 = instrument("binance", "NEWB")
        g1 = self._group("KEEP", (a1, b1), "USDT")
        g2 = self._group("NEWB", (a2, b2), "USDT")
        q_init = {
            a1.market.key: {"volume": "105000", "mid": "10.0"},
            b1.market.key: {"volume": "1000000", "mid": "10.0"},
            a2.market.key: {"volume": "99000", "mid": "10.5"},
            b2.market.key: {"volume": "1000000", "mid": "10.0"},
        }
        p0 = p_h.plan([g1, g2], q_init, now=100.0, volume_floors=floors)
        self.assertIn(a1.market.key, p0.markets)
        self.assertNotIn(a2.market.key, p0.markets)
        # 已驻留腿小幅跌至 $86k（>= 85% * 100k）仍保留，避免边界抖动
        q_86 = dict(q_init, **{a1.market.key: {"volume": "86000", "mid": "10.0"}})
        p1 = p_h.plan([g1, g2], q_86, now=130.0, volume_floors=floors)
        self.assertIn(a1.market.key, p1.markets)
        # 跌破 $85k（$84k）触发退场释放槽位
        q_84 = dict(q_init, **{a1.market.key: {"volume": "84000", "mid": "10.0"}})
        p2 = p_h.plan([g1, g2], q_84, now=160.0, volume_floors=floors)
        self.assertNotIn(a1.market.key, p2.markets)

    def test_baseline_blocked_nonflat_directional_cooldown_fx_and_edge_first_packing(self):
        from tools.crossex_exec.baseline import pair_key, pair_key_v2
        from tools.crossex_exec.ws_residency import _evaluate_edge, _pack_score

        # 1) 阻断结构性价差(blocked=1)与非平坦基线(|base|>50 / mad>50)，POWER 自动选 gate(41.7bp)+binance($666M)
        planner = ResidencyPlanner(capacity=18, min_residency_seconds=900.0)
        qnt_ast, qnt_bn, qnt_ok = instrument("aster", "QNT"), instrument("binance", "QNT"), instrument("okx", "QNT")
        bul_ast, bul_bn, bul_gt = instrument("aster", "BULLA"), instrument("binance", "BULLA"), instrument("gate", "BULLA")
        pwr_ast = instrument("aster", "POWER")
        pwr_bn = instrument("binance", "POWER")
        pwr_by = instrument("bybit", "POWER")
        pwr_gt = instrument("gate", "POWER")
        pwr_bg = instrument("bitget", "POWER")

        groups = [
            self._group("QNT", (qnt_ast, qnt_bn, qnt_ok), "USDT"),
            self._group("BULLA", (bul_ast, bul_bn, bul_gt), "USDT"),
            self._group("POWER", (pwr_ast, pwr_bn, pwr_by, pwr_gt, pwr_bg), "USDT"),
        ]
        quotes = {
            qnt_ast.market.key: {"volume": "800000", "mid": "100.0"},
            qnt_bn.market.key: {"volume": "27000000", "mid": "100.0"},
            qnt_ok.market.key: {"volume": "750000", "mid": "44.0"},    # 异合约假 300bp 价差
            bul_ast.market.key: {"volume": "1360000", "mid": "1.000"},
            bul_bn.market.key: {"volume": "66000000", "mid": "1.0010"},
            bul_gt.market.key: {"volume": "4200000", "mid": "1.0066"},  # gate 基线 +57.4bp 非平坦
            pwr_ast.market.key: {"volume": "7390000", "mid": "1.0000"},
            pwr_bn.market.key: {"volume": "666000000", "mid": "1.00166"},  # +16.6bp raw, +2bp base => +14.6bp excess
            pwr_by.market.key: {"volume": "150000000", "mid": "1.00050"},  # +5bp excess
            pwr_gt.market.key: {"volume": "43270000", "mid": "1.00329"},   # +32.9bp raw, -8.9bp base => +41.8bp excess
            pwr_bg.market.key: {"volume": "20000000", "mid": "1.00100"},   # Bitget 高费
        }
        b_states = {
            pair_key("QNT", "aster", "binance"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("QNT", "aster", "okx"): {"ready": True, "blocked": True, "baseline_bps": "-5595", "mad_bps": "42"},
            pair_key("QNT", "binance", "okx"): {"ready": True, "blocked": True, "baseline_bps": "-5595", "mad_bps": "42"},
            pair_key("BULLA", "aster", "binance"): {"ready": True, "blocked": False, "baseline_bps": "7.9", "mad_bps": "3.0"},
            pair_key("BULLA", "aster", "gate"): {"ready": True, "blocked": False, "baseline_bps": "57.4", "mad_bps": "10.0"},
            pair_key("BULLA", "binance", "gate"): {"ready": True, "blocked": False, "baseline_bps": "52.0", "mad_bps": "8.0"},
            pair_key("POWER", "aster", "binance"): {"ready": True, "blocked": False, "baseline_bps": "2.0", "mad_bps": "3.0"},
            pair_key("POWER", "aster", "bybit"): {"ready": True, "blocked": False, "baseline_bps": "0.0", "mad_bps": "3.0"},
            pair_key("POWER", "aster", "gate"): {"ready": True, "blocked": False, "baseline_bps": "-8.9", "mad_bps": "3.0"},
            pair_key("POWER", "aster", "bitget"): {"ready": True, "blocked": False, "baseline_bps": "0.0", "mad_bps": "3.0"},
        }
        plan = planner.plan(
            groups, quotes, now=1000.0,
            volume_floors={"aster": 100000.0, "default": 500000.0},
            baseline_states=b_states,
        )
        # QNT 全边 blocked 不入选
        self.assertNotIn(qnt_ast.market.key, plan.markets)
        self.assertNotIn(qnt_ok.market.key, plan.markets)
        # BULLA 剔除非平坦 gate，仅保留 aster + binance
        self.assertIn(bul_ast.market.key, plan.markets)
        self.assertIn(bul_bn.market.key, plan.markets)
        self.assertNotIn(bul_gt.market.key, plan.markets)
        # POWER 选出 aster + gate(41.8bp excess) + binance($666M)，不选低偏离 bybit 或高费 bitget
        pwr_keys = {k for k in plan.markets if "POWER" in k}
        self.assertEqual(pwr_keys, {pwr_ast.market.key, pwr_gt.market.key, pwr_bn.market.key})

        # 2) 当已驻留包中某条腿突变为 non_flat 时，下一轮自动收缩剔除坏腿，不锁死 15 分钟
        b_states2 = dict(b_states)
        b_states2[pair_key("POWER", "aster", "gate")] = {"ready": True, "blocked": False, "baseline_bps": "65.0", "mad_bps": "5.0"}
        plan2 = planner.plan(
            groups, quotes, now=1060.0,
            volume_floors={"aster": 100000.0, "default": 500000.0},
            baseline_states=b_states2,
        )
        self.assertNotIn(pwr_gt.market.key, plan2.markets)
        self.assertIn(pwr_ast.market.key, plan2.markets)
        self.assertIn(pwr_bn.market.key, plan2.markets)

        # 3) V2 有向冷却隔离：bn->hl 处于冷却(+40bp)，反向 hl->bn 仍健康但净偏离为 0（绝不误拿 +40bp），且 allowed_edges 仅放行反向！
        bn_eth = instrument("binance", "ETH")
        hl_eth = self._usdc_inst("hyperliquid", "ETH")
        q_eth = {
            bn_eth.market.key: {"volume": "50000000", "mid": "3000.0"},
            hl_eth.market.key: {"volume": "40000000", "mid": "3012.0"},  # HL 更贵 +40bp (buy bn -> sell hl)
        }
        k_bn_hl = pair_key_v2("ETH", "binance", "hyperliquid", bn_eth.market.raw_symbol, hl_eth.market.raw_symbol, "USDT", "USDC")
        k_hl_bn = pair_key_v2("ETH", "hyperliquid", "binance", hl_eth.market.raw_symbol, bn_eth.market.raw_symbol, "USDC", "USDT")
        v2_states = {
            k_bn_hl: {"ready": True, "blocked": False, "baseline_bps": "0.0", "mad_bps": "2.0"},
            k_hl_bn: {"ready": True, "blocked": False, "baseline_bps": "0.0", "mad_bps": "2.0"},
        }
        ev_cd = _evaluate_edge(
            bn_eth, hl_eth, q_eth,
            baseline_states=v2_states,
            fx_rates={"USDC": 1.0000},
            cooldowns={k_bn_hl: 2000.0},
            now=1000.0,
        )
        self.assertFalse(ev_cd.ab_allowed)
        self.assertTrue(ev_cd.ba_allowed)
        self.assertTrue(ev_cd.ready)
        self.assertEqual(ev_cd.excess_bps, 0.0)

        p_dir = ResidencyPlanner(capacity=6)
        plan_dir = p_dir.plan(
            [self._group("ETH", (bn_eth, hl_eth))],
            q_eth, now=1000.0,
            baseline_states=v2_states,
            fx_rates={"USDC": 1.0000},
            cooldowns={k_bn_hl: 2000.0},
            dex_live_exchanges=frozenset(("aster", "hyperliquid")),
        )
        self.assertNotIn((bn_eth.market.key, hl_eth.market.key), plan_dir.allowed_edges)
        self.assertIn((hl_eth.market.key, bn_eth.market.key), plan_dir.allowed_edges)

        # 4) 跨币缺 FX（USDC 脱锚 0.5%）：严禁静默按 1.0 伪造 +50bp 偏离，必须归零 excess_bps
        q_depeg = {
            bn_eth.market.key: {"volume": "50000000", "mid": "3000.0"},
            hl_eth.market.key: {"volume": "40000000", "mid": "3015.0"},  # 0.5% depeg
        }
        ev_nofx = _evaluate_edge(bn_eth, hl_eth, q_depeg, baseline_states=v2_states, fx_rates={}, now=1000.0)
        self.assertEqual(ev_nofx.excess_bps, 0.0)
        ev_fx = _evaluate_edge(bn_eth, hl_eth, q_depeg, baseline_states=v2_states, fx_rates={"USDC": 0.995}, now=1000.0)
        self.assertLess(ev_fx.excess_bps, 1.0)

        # 5) 边优先选 DEX：同币 Aster 全边 blocked 时不压死健康 HL 腿
        m_ast, m_hl, m_bn = instrument("aster", "MIX"), self._usdc_inst("hyperliquid", "MIX"), instrument("binance", "MIX")
        q_mix = {
            m_ast.market.key: {"volume": "500000", "mid": "10.0"},
            m_hl.market.key: {"volume": "5000000", "mid": "10.0"},
            m_bn.market.key: {"volume": "50000000", "mid": "10.0"},
        }
        bs_mix = {
            pair_key("MIX", "aster", "binance"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
            pair_key_v2("MIX", "binance", "hyperliquid", m_bn.market.raw_symbol, m_hl.market.raw_symbol, "USDT", "USDC"):
                {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
            pair_key_v2("MIX", "hyperliquid", "binance", m_hl.market.raw_symbol, m_bn.market.raw_symbol, "USDC", "USDT"):
                {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
        }
        p_mix = ResidencyPlanner(capacity=6).plan(
            [self._group("MIX", (m_ast, m_hl, m_bn))],
            q_mix, now=1000.0, baseline_states=bs_mix, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertIn(m_hl.market.key, p_mix.markets)
        self.assertNotIn(m_ast.market.key, p_mix.markets)

        # 6) 数学验证：最大 warming 分 (<12.0) 严格低于最小 ready 分 / 1.20 (16.67)
        w_score, w_ready = _pack_score(
            (bn_eth, hl_eth),
            {bn_eth.market.key: {"volume": "99999999999", "mid": "100"}, hl_eth.market.key: {"volume": "99999999999", "mid": "102"}},
            lambda a, b: _evaluate_edge(a, b, {bn_eth.market.key: {"mid": "100"}, hl_eth.market.key: {"mid": "102"}}, baseline_states={}, fx_rates={"USDC": 1.0}),
            is_dex=True,
        )
        r_score, r_ready = _pack_score(
            (pwr_ast, pwr_bn),
            {pwr_ast.market.key: {"volume": "100000", "mid": "100"}, pwr_bn.market.key: {"volume": "500000", "mid": "100"}},
            lambda a, b: _evaluate_edge(a, b, {pwr_ast.market.key: {"mid": "100"}, pwr_bn.market.key: {"mid": "100"}},
                                        baseline_states={pair_key("POWER", "aster", "binance"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"}}),
            is_dex=True,
        )
        self.assertFalse(w_ready)
        self.assertTrue(r_ready)
        self.assertLess(w_score, r_score / 1.20)

    def test_stage_a_shadow_cap_and_stage_a_to_b_inplace_migration(self):
        from tools.crossex_exec.baseline import pair_key, pair_key_v2
        # 容量 24，Stage A shadow_dex_slot_cap=6（最多 2 个 3 腿 HL 影子包），确保不溢出到 explore/overflow
        planner = ResidencyPlanner(capacity=24, min_residency_seconds=900.0, challenger_streak=3, shadow_dex_slot_cap=6)
        groups = []
        quotes = {}
        b_states = {}
        # 5 个高流动性 HL 币（仅 HL + bn + by）
        for i in range(5):
            base = f"HL{i}"
            hl, bn, by = self._usdc_inst("hyperliquid", base), instrument("binance", base), instrument("bybit", base)
            groups.append(self._group(base, (hl, bn, by)))
            quotes[hl.market.key] = {"volume": str(50_000_000 - i * 1_000_000), "mid": "100.0"}
            quotes[bn.market.key] = {"volume": "100000000", "mid": "100.3"}
            quotes[by.market.key] = {"volume": "80000000", "mid": "100.3"}
            for u, v in ((hl, bn), (bn, hl), (hl, by), (by, hl)):
                k = pair_key_v2(base, u.market.exchange, v.market.exchange, u.market.raw_symbol, v.market.raw_symbol, u.spec.quote, v.spec.quote)
                b_states[k] = {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"}
            # 令 bn<->by 不可直接成 CEX 包，从而专门验证 3 腿纯 shadow HL 包的硬顶与 Stage A->B 迁移
            b_states[pair_key(base, "binance", "bybit")] = {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"}
        # 2 个活 Aster 币（仅 6 槽）+ 1 个活 CEX 币（2 槽）=> 即使总空位还有很多，shadow HL 也不得超过 6 槽！
        for i in range(2):
            base = f"AS{i}"
            ast, bn, by = instrument("aster", base), instrument("binance", base), instrument("bybit", base)
            groups.append(self._group(base, (ast, bn, by), "USDT"))
            quotes[ast.market.key] = {"volume": "500000", "mid": "100.0"}
            quotes[bn.market.key] = {"volume": "5000000", "mid": "100.0"}
            quotes[by.market.key] = {"volume": "5000000", "mid": "100.0"}
            b_states[pair_key(base, "aster", "binance")] = {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"}
            b_states[pair_key(base, "aster", "bybit")] = {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"}

        p_a = planner.plan(
            groups, quotes, now=1000.0,
            volume_floors={"aster": 100000.0, "default": 500000.0},
            baseline_states=b_states, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster",)),
        )
        hl_bases_a = {i.base for i in p_a.markets.values() if i.market.exchange == "hyperliquid"}
        as_bases_a = {i.base for i in p_a.markets.values() if i.market.exchange == "aster"}
        self.assertEqual(as_bases_a, {"AS0", "AS1"})
        self.assertEqual(len(hl_bases_a), 2)  # 严格 <= 6 槽（2 个 3 腿包），绝不溢出到 explore/overflow！
        self.assertEqual(len(planner._rotations), 0)

        # Stage A 满 900s 后，超高分 shadow HL 挑战者绝不可驱逐低分活 Aster 成熟驻留组
        p_chal = planner.plan(
            groups, quotes, now=2000.0,
            volume_floors={"aster": 100000.0, "default": 500000.0},
            baseline_states=b_states, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertEqual({i.base for i in p_chal.markets.values() if i.market.exchange == "aster"}, {"AS0", "AS1"})
        self.assertEqual(len({i.base for i in p_chal.markets.values() if i.market.exchange == "hyperliquid"}), 2)

        # Stage A -> B：打开 usdc_live_enabled 后，原有 2 个 HL 驻留原地转 live（零轮换），并释放空槽接纳其余 3 个 HL 包！
        p_b = planner.plan(
            groups, quotes, now=2030.0,
            volume_floors={"aster": 100000.0, "default": 500000.0},
            baseline_states=b_states, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster", "hyperliquid")),
        )
        hl_bases_b = {i.base for i in p_b.markets.values() if i.market.exchange == "hyperliquid"}
        self.assertEqual(len(hl_bases_b), 5)
        self.assertEqual(len(planner._rotations), 0)

        # Stage B -> A：关闭 usdc_live_enabled 后立即裁回 <= 6 槽影子上限（保留高分 2 组）
        p_back = planner.plan(
            groups, quotes, now=2060.0,
            volume_floors={"aster": 100000.0, "default": 500000.0},
            baseline_states=b_states, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster",)),
        )
        hl_bases_back = {i.base for i in p_back.markets.values() if i.market.exchange == "hyperliquid"}
        self.assertEqual(len(hl_bases_back), 2)

    def test_coordinator_plan_flags_baseline_error_fallback_and_select_latency(self):
        from tools.crossex_exec.baseline import pair_key
        store = Store(":memory:")
        self.addCleanup(store.close)
        store.set_meta("phase3_runtime", {"version": 1, "mode": 3, "updated_at": 1000.0, "source": "admin_api"})

        # 构造 120 组（600 条腿）真实规模目录 + SQLite tickers + baseline_state 验证端到端延迟与容错
        mapping = {}
        tickers = {}
        b_states = []
        for idx in range(120):
            base = f"COIN{idx}"
            exs = ("aster", "binance", "bybit", "okx", "gate") if idx < 40 else ("binance", "bybit", "okx", "gate", "bitget")
            for ex in exs:
                inst = instrument(ex, base)
                mapping[inst.market.key] = inst
                vol = "50000" if (idx % 3 == 0 and ex == "aster") else ("300000" if ex == "aster" else "5000000")
                tickers[inst.market.key] = {"mid": str(10.0 + (0.02 if ex == "gate" else 0.0)), "volume": vol, "at": 1000.0, "received_at": 1000.0, "volume_basis": "quote_volume"}
            for a_ex, b_ex in (("aster", "binance"), ("aster", "gate"), ("binance", "gate"), ("binance", "bybit")):
                if a_ex in exs and b_ex in exs:
                    b_states.append({
                        "key": pair_key(base, a_ex, b_ex),
                        "baseline_bps": "0", "mad_bps": "2", "count": 700,
                        "first_at": 0.0, "latest_at": 1000.0, "ready": True, "blocked": False,
                        "checked_at": None, "at": 1000.0,
                    })
        store.write_public("market_tickers", tickers)
        store.save_baseline_states(b_states)

        cfg = {
            "hl_data_enabled": 1, "lighter_data_enabled": 0, "usdc_live_enabled": 0, "lighter_live_enabled": 0,
            "min_quote_volume_usd": 500000, "aster_min_quote_volume_usd": 100000,
            "max_baseline_bps": 50, "max_baseline_mad_bps": 50,
        }
        engine = SimpleNamespace(
            market=SimpleNamespace(mapping=mapping, clock=lambda: 1000.0),
            accounts=Mock(),
            settings=SimpleNamespace(read=lambda: {"version": 1, "values": dict(cfg), "fallback": False}),
            universe=SimpleNamespace(eligibility_details=lambda inst, **kw: {"category": "crypto", "underlying_market": None}),
            bases=None,
            active_maker_pair=lambda: None,
            alert_sink=None,
            _ws_recent={},
            ws_markets={},
            ws_books=None,
            prewarmer=None,
            phase3_mode=0,
            phase3_version=-1,
            ws_counts={},
            ws_latency={},
            on_account_publish=None,
            account_cache=SimpleNamespace(value=None),
            snapshot=None,
            clock=lambda: 1000.0,
        )
        coord = Phase3Coordinator(engine, store, {}, [])
        # 预热一次目录缓存后测量端到端 _select() 延迟
        m0, _ = coord._select()
        self.assertLessEqual(len(m0), 192)
        self.assertGreater(len(m0), 100)
        # 僵尸 Aster (<100k, idx % 3 == 0) 绝不入选
        for idx in range(0, 40, 3):
            self.assertNotIn(f"aster|future|COIN{idx}USDT", m0)

        t0 = time.perf_counter()
        m1, _ = coord._select()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(set(m0), set(m1))
        self.assertLess(elapsed_ms, 500.0)

        # baseline_states 查库异常时必须沿用上次已确认基线裁决（保留已有健康驻留、绝不放行 blocked 边、暂停未知新边）
        with patch.object(store, "baseline_states", side_effect=RuntimeError("db_busy")):
            m_fb, _ = coord._select()
            self.assertEqual(set(m_fb), set(m0))
        # 冷启动尚无历史基线缓存且首次查库即异常时，未知边 fail-closed 暂停放行
        coord_cold = Phase3Coordinator(engine, store, {}, [])
        with patch.object(store, "baseline_states", side_effect=RuntimeError("db_busy")):
            m_cold, _ = coord_cold._select()
            self.assertEqual(m_cold, {})

        # refresh() 监测到 usdc_live_enabled 切换时无需等 30s 立即触发重规划
        try:
            with patch.object(Prewarmer, "start"), patch.object(ws.WsBooks, "start"):
                coord.refresh()
                coord.next_catalog = time.monotonic() + 300.0
                before_rec = coord._reconcile_count
                cfg["usdc_live_enabled"] = 1
                with patch.object(coord, "_select", wraps=coord._select) as spy_sel:
                    coord.refresh()
                    spy_sel.assert_called_once()
                self.assertGreaterEqual(coord._reconcile_count, before_rec)
        finally:
            coord.stop()

    def test_gate_review_hardening_all_nine_invariants(self):
        from tools.crossex_exec.baseline import pair_key, pair_key_v2
        from tools.crossex_exec.ws_residency import _evaluate_edge, collect_baseline_keys

        # 1) 查库失败保留 blocked 拦截并阻止未知新边
        a_blk, b_blk = instrument("binance", "BLK"), instrument("okx", "BLK")
        a_ok, b_ok = instrument("binance", "GOOD"), instrument("okx", "GOOD")
        a_new, b_new = instrument("binance", "NEWC"), instrument("okx", "NEWC")
        q_all = {
            i.market.key: {"volume": "5000000", "mid": "100.0" if i.market.exchange == "binance" else "100.5"}
            for i in (a_blk, b_blk, a_ok, b_ok, a_new, b_new)
        }
        last_bs = {
            pair_key("BLK", "binance", "okx"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("GOOD", "binance", "okx"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
        }
        p_fail = ResidencyPlanner(capacity=10).plan(
            [self._group("BLK", (a_blk, b_blk), "USDT"),
             self._group("GOOD", (a_ok, b_ok), "USDT"),
             self._group("NEWC", (a_new, b_new), "USDT")],
            q_all, now=1000.0, baseline_states=last_bs, unknown_baseline_ineligible=True,
        )
        self.assertEqual(set(p_fail.markets), {a_ok.market.key, b_ok.market.key})

        # 2) pinned 端点保订阅但仍按逐方向裁决 allowed_edges
        bn_e, hl_e = instrument("binance", "ETH"), self._usdc_inst("hyperliquid", "ETH")
        k_bn_hl = pair_key_v2("ETH", "binance", "hyperliquid", bn_e.market.raw_symbol, hl_e.market.raw_symbol, "USDT", "USDC")
        k_hl_bn = pair_key_v2("ETH", "hyperliquid", "binance", hl_e.market.raw_symbol, bn_e.market.raw_symbol, "USDC", "USDT")
        p_pin_dir = ResidencyPlanner(capacity=6).plan(
            [self._group("ETH", (bn_e, hl_e))],
            {bn_e.market.key: {"volume": "50000000", "mid": "3000"}, hl_e.market.key: {"volume": "40000000", "mid": "3010"}},
            pinned_keys=(bn_e.market.key,),
            pinned_instruments={bn_e.market.key: bn_e},
            now=1000.0,
            baseline_states={
                k_bn_hl: {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
                k_hl_bn: {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
            },
            fx_rates={"USDC": 1.0},
        )
        self.assertIn(bn_e.market.key, p_pin_dir.markets)
        self.assertIn(hl_e.market.key, p_pin_dir.markets)
        self.assertNotIn((bn_e.market.key, hl_e.market.key), p_pin_dir.allowed_edges)
        self.assertIn((hl_e.market.key, bn_e.market.key), p_pin_dir.allowed_edges)

        # 3) 解除 pin 后锁定影子包必须重新核算硬顶（cap=2 时 3 非固定影子槽不得绕过硬顶）
        sh_hl = self._usdc_inst("hyperliquid", "SHAD")
        sh_bn, sh_by = instrument("binance", "SHAD"), instrument("bybit", "SHAD")
        q_sh = {
            sh_hl.market.key: {"volume": "5000000", "mid": "10"},
            sh_bn.market.key: {"volume": "5000000", "mid": "10"},
            sh_by.market.key: {"volume": "5000000", "mid": "10"},
        }
        bs_sh = {
            pair_key("SHAD", "binance", "bybit"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
        }
        p_cap = ResidencyPlanner(capacity=10, min_residency_seconds=900.0, shadow_dex_slot_cap=2)
        r1 = p_cap.plan(
            [self._group("SHAD", (sh_hl, sh_bn, sh_by))],
            q_sh,
            pinned_keys=(sh_bn.market.key,),
            pinned_instruments={sh_bn.market.key: sh_bn},
            now=1000.0,
            baseline_states=bs_sh,
            dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertEqual(len(r1.markets), 3)  # 1 pinned + 2 non-pinned shadow <= cap 2
        r2 = p_cap.plan(
            [self._group("SHAD", (sh_hl, sh_bn, sh_by))],
            q_sh,
            pinned_keys=(),
            now=1030.0,
            baseline_states=bs_sh,
            dex_live_exchanges=frozenset(("aster",)),
        )
        # 解除 pin 后 3 非固定影子槽 > cap=2，必须被硬顶拦截
        self.assertEqual(r2.markets, {})

        # 4) 容量收紧时成熟 live 优先于锁定 shadow
        lv_a, lv_b = instrument("binance", "LIVE"), instrument("okx", "LIVE")
        sd_hl, sd_bn = self._usdc_inst("hyperliquid", "SHDW"), instrument("binance", "SHDW")
        pin_x = instrument("aster", "PINX")
        q_cap4 = {
            lv_a.market.key: {"volume": "5000000", "mid": "10"},
            lv_b.market.key: {"volume": "5000000", "mid": "10"},
            sd_hl.market.key: {"volume": "5000000", "mid": "10"},
            sd_bn.market.key: {"volume": "5000000", "mid": "10.2"},
            pin_x.market.key: {"volume": "500000", "mid": "10"},
        }
        p_pri = ResidencyPlanner(capacity=4, min_residency_seconds=900.0, shadow_dex_slot_cap=4)
        p_pri.plan([self._group("LIVE", (lv_a, lv_b), "USDT")], q_cap4, now=0.0, dex_live_exchanges=frozenset(("aster",)))
        p_pri.plan(
            [self._group("LIVE", (lv_a, lv_b), "USDT"), self._group("SHDW", (sd_hl, sd_bn))],
            q_cap4, now=1000.0, dex_live_exchanges=frozenset(("aster",)),
        )
        # t=1030：LIVE 已满 900s 为成熟 live，SHDW 为锁定 shadow；新增 1 条独立 pinned 令剩余容量=3 -> LIVE 必保，SHDW 让位！
        p_tight = p_pri.plan(
            [self._group("LIVE", (lv_a, lv_b), "USDT"), self._group("SHDW", (sd_hl, sd_bn))],
            q_cap4,
            pinned_keys=(pin_x.market.key,),
            pinned_instruments={pin_x.market.key: pin_x},
            now=1030.0,
            dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertEqual(set(p_tight.markets), {pin_x.market.key, lv_a.market.key, lv_b.market.key})

        # 5) 四腿 CEX 锁定驻留包仅一条腿跌破 85% 门槛时，原地收缩为健康三腿 CEX 子包，绝不趁机偷换成 DEX 包
        c_bn, c_by, c_ok, c_gt = (instrument(ex, "SHR") for ex in ("binance", "bybit", "okx", "gate"))
        c_ast = instrument("aster", "SHR")
        q_shr = {
            c_bn.market.key: {"volume": "5000000", "mid": "10"},
            c_by.market.key: {"volume": "5000000", "mid": "10"},
            c_ok.market.key: {"volume": "5000000", "mid": "10"},
            c_gt.market.key: {"volume": "5000000", "mid": "10"},
        }
        p_shr = ResidencyPlanner(capacity=10, min_residency_seconds=900.0)
        p_shr.plan([self._group("SHR", (c_bn, c_by, c_ok, c_gt), "USDT")], q_shr, now=1000.0,
                   volume_floors={"aster": 100000.0, "default": 500000.0})
        q_shr2 = dict(q_shr, **{
            c_gt.market.key: {"volume": "100000", "mid": "10"},  # 跌破 85% * 500k
            c_ast.market.key: {"volume": "5000000", "mid": "10.5"},
        })
        res_shr = p_shr.plan(
            [self._group("SHR", (c_ast, c_bn, c_by, c_ok, c_gt), "USDT")],
            q_shr2, now=1060.0, volume_floors={"aster": 100000.0, "default": 500000.0},
        )
        self.assertEqual(set(res_shr.markets), {c_bn.market.key, c_by.market.key, c_ok.market.key})
        self.assertNotIn(c_ast.market.key, res_shr.markets)

        # 6) 影子挑战者连胜 2 轮后晋升 live 当轮必须重置连胜，不得立刻替换 live 成熟组
        lv1, lv2 = instrument("aster", "LVX"), instrument("binance", "LVX")
        sh1, sh2 = self._usdc_inst("hyperliquid", "SHW"), instrument("binance", "SHW")
        ch1, ch2 = self._usdc_inst("hyperliquid", "CHL"), instrument("binance", "CHL")
        q_st = {
            lv1.market.key: {"volume": "500000", "mid": "10.0"},
            lv2.market.key: {"volume": "5000000", "mid": "10.0"},
            sh1.market.key: {"volume": "500000", "mid": "10.0"},
            sh2.market.key: {"volume": "5000000", "mid": "10.0"},
            ch1.market.key: {"volume": "50000000", "mid": "10.0"},
            ch2.market.key: {"volume": "50000000", "mid": "10.9"},
        }
        p_st = ResidencyPlanner(capacity=4, min_residency_seconds=900.0, challenger_streak=3, shadow_dex_slot_cap=2)
        g_list = [
            self._group("LVX", (lv1, lv2), "USDT"),
            self._group("SHW", (sh1, sh2)),
            self._group("CHL", (ch1, ch2)),
        ]
        p_st.plan(g_list[:2], q_st, now=0.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        # 第 1、2 轮 CHL 作为 shadow 挑战 SHW 累计 2 连胜
        p_st.plan(g_list, q_st, now=1000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        p_st.plan(g_list, q_st, now=1030.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        # 第 3 轮 CHL 晋升为 live：连胜必须按状态变化重置，不得直接把 LVX 或 SHW 替换出局！
        p_prom = p_st.plan(g_list, q_st, now=1060.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        self.assertIn(lv1.market.key, p_prom.markets)
        self.assertIn(sh1.market.key, p_prom.markets)
        self.assertNotIn(ch1.market.key, p_prom.markets)

        # 7 & 8) 脏阈值(NaN/inf)、负 MAD、脏 cooldown、非 dict 行情与相乘下溢零保护
        ev_neg_mad = _evaluate_edge(
            a_ok, b_ok, {a_ok.market.key: True, b_ok.market.key: {"mid": "100"}},
            baseline_states={pair_key("GOOD", "binance", "okx"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "-1"}},
            baseline_limits=(float("nan"), float("inf")),
            now=1000.0,
        )
        self.assertFalse(ev_neg_mad.any_allowed)
        ev_dirty_cd = _evaluate_edge(
            a_ok, b_ok, {a_ok.market.key: {"mid": "100"}, b_ok.market.key: {"mid": "101"}},
            baseline_states={pair_key("GOOD", "binance", "okx"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"}},
            cooldowns={pair_key("GOOD", "binance", "okx"): "corrupt_expiry"},
            now=1000.0,
        )
        self.assertFalse(ev_dirty_cd.any_allowed)
        ev_underflow = _evaluate_edge(
            bn_e, hl_e,
            {bn_e.market.key: {"mid": "1e-320"}, hl_e.market.key: {"mid": "1e-320"}},
            fx_rates={"USDC": 1e-20},
            now=1000.0,
        )
        self.assertEqual(ev_underflow.excess_bps, 0.0)

        # 9) collect_baseline_keys 跳过不参与选包的 DEX<->DEX 键
        dex_keys = collect_baseline_keys([self._group("ETH", (instrument("aster", "ETH"), hl_e, bn_e))])
        self.assertTrue(all(not ("aster" in k and "hyperliquid" in k) for k in dex_keys))

    def test_gate_r2_hardening_components_fail_closed_and_live_overflow_priority(self):
        from tools.crossex_exec.baseline import pair_key
        from tools.crossex_exec.ws_residency import _evaluate_edge, _prune_resident_pack

        # 1) 断裂双分量 (A<->B 与 C<->D) 原驻留包裁剪：必须只保留单一连通分量，绝不留断裂四腿
        a, b, c, d = (instrument(ex, "DISC") for ex in ("binance", "bybit", "okx", "gate"))
        q_disc = {i.market.key: {"volume": "5000000", "mid": "10.0"} for i in (a, b, c, d)}
        q_disc[b.market.key]["mid"] = "10.3"  # A<->B 分量有更高偏离
        bs_disc = {
            pair_key("DISC", "binance", "bybit"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("DISC", "okx", "gate"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("DISC", "binance", "okx"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("DISC", "binance", "gate"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("DISC", "bybit", "okx"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("DISC", "bybit", "gate"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
        }
        pruned = _prune_resident_pack(
            (a, b, c, d), q_disc,
            lambda x, y: _evaluate_edge(x, y, q_disc, baseline_states=bs_disc, now=1000.0),
            is_dex=False,
        )
        self.assertEqual({i.market.key for i in pruned}, {a.market.key, b.market.key})

        # 2) 显式非法 baseline_limits(nan)、ready=False 下的负 MAD、cooldown=None/-1 均 fail-closed
        ev_bad_lim = _evaluate_edge(
            a, b, q_disc,
            baseline_states={pair_key("DISC", "binance", "bybit"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"}},
            baseline_limits=(float("nan"), 50.0), now=1000.0,
        )
        self.assertFalse(ev_bad_lim.any_allowed)
        ev_warm_neg_mad = _evaluate_edge(
            a, b, q_disc,
            baseline_states={pair_key("DISC", "binance", "bybit"): {"ready": False, "blocked": False, "baseline_bps": "0", "mad_bps": "-0.5"}},
            now=1000.0,
        )
        self.assertFalse(ev_warm_neg_mad.any_allowed)
        for bad_cd in (None, -1.0, float("nan"), True):
            ev_cd = _evaluate_edge(
                a, b, q_disc,
                baseline_states={pair_key("DISC", "binance", "bybit"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"}},
                cooldowns={pair_key("DISC", "binance", "bybit"): bad_cd}, now=1000.0,
            )
            self.assertFalse(ev_cd.any_allowed)

        # 3) shadow 包绝不可先占 DEX 软配额挤掉本可溢出入场的 live CEX 包
        p_ov = ResidencyPlanner(capacity=6, shadow_dex_slot_cap=6)
        c1a, c1b = instrument("binance", "C1"), instrument("bybit", "C1")
        c2a, c2b = instrument("binance", "C2"), instrument("bybit", "C2")
        c3a, c3b = instrument("binance", "C3"), instrument("bybit", "C3")
        sh_hl, sh_bn = self._usdc_inst("hyperliquid", "SH"), instrument("binance", "SH")
        q_ov = {i.market.key: {"volume": "5000000", "mid": "10.0"} for i in (c1a, c1b, c2a, c2b, c3a, c3b, sh_hl, sh_bn)}
        q_ov[sh_bn.market.key]["mid"] = "10.5"
        res_ov = p_ov.plan(
            [self._group("C1", (c1a, c1b), "USDT"), self._group("C2", (c2a, c2b), "USDT"),
             self._group("C3", (c3a, c3b), "USDT"), self._group("SH", (sh_hl, sh_bn))],
            q_ov, now=1000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)),
        )
        # 6 槽全部由 3 组 live CEX（C1/C2/C3）溢出占满，shadow SH 绝不抢占 live CEX
        self.assertNotIn(sh_hl.market.key, res_ov.markets)
        self.assertEqual(len(res_ov.markets), 6)

        # 4) external_fx 非 dict 形状不抛错；空批次不清空 _last_baseline_states；pinned 低量腿封禁边不进 allowed_edges
        store = Store(":memory:")
        self.addCleanup(store.close)
        p_a, p_b = instrument("binance", "PINB"), instrument("okx", "PINB")
        store.save_baseline_states([{
            "key": pair_key("PINB", "binance", "okx"),
            "baseline_bps": "0", "mad_bps": "1", "count": 700,
            "first_at": 0.0, "latest_at": 1000.0, "ready": True, "blocked": True,
            "checked_at": None, "at": 1000.0,
        }])
        store.write_public("market_tickers", {
            p_a.market.key: {"mid": "10", "volume": "100", "at": 1000.0, "received_at": 1000.0, "volume_basis": "quote_volume"},
            p_b.market.key: {"mid": "10.5", "volume": "5000000", "at": 1000.0, "received_at": 1000.0, "volume_basis": "quote_volume"},
        })
        cfg = {
            "hl_data_enabled": 1, "lighter_data_enabled": 0, "usdc_live_enabled": 0, "lighter_live_enabled": 0,
            "min_quote_volume_usd": 500000, "aster_min_quote_volume_usd": 100000,
            "max_baseline_bps": 50, "max_baseline_mad_bps": 50,
        }
        eng = SimpleNamespace(
            market=SimpleNamespace(mapping={p_a.market.key: p_a, p_b.market.key: p_b}, clock=lambda: 1000.0),
            accounts=Mock(),
            settings=SimpleNamespace(read=lambda: {"version": 1, "values": dict(cfg), "fallback": False}),
            universe=SimpleNamespace(eligibility_details=lambda inst, **kw: {"category": "crypto", "underlying_market": None}),
            bases=None,
            active_maker_pair=lambda: {"instruments": [p_a.dump(), p_b.dump()]},
            alert_sink=None, _ws_recent={}, ws_markets={},
            account_cache=SimpleNamespace(value={"external_fx": ["not", "a", "dict"]}),
            snapshot=None, clock=lambda: 1000.0,
        )
        coord = Phase3Coordinator(eng, store, {}, [])
        self.assertEqual(coord._current_fx_rates(1000.0), {})
        m_pin, _ = coord._select()
        self.assertEqual(set(m_pin), {p_a.market.key, p_b.market.key})
        # pinned 腿保留订阅，但库中 blocked 的候选开仓边绝不进入 allowed_edges
        self.assertEqual(coord._last_plan.allowed_edges, frozenset())
        # 后续窄/空批次不得清空 _last_baseline_states
        cached_before = dict(coord._last_baseline_states)
        eng.active_maker_pair = lambda: None
        coord._select()
        self.assertTrue(all(k in coord._last_baseline_states for k in cached_before))

        # 5) 显式 baseline_limits=None 必须 fail-closed；损坏的非 dict 基线行(如 []) 必须 fail-closed 绝不降成 warming
        self.assertFalse(_evaluate_edge(a, b, q_disc, baseline_limits=None, now=1000.0).any_allowed)
        self.assertFalse(_evaluate_edge(a, b, q_disc, baseline_states={pair_key("DISC", "binance", "bybit"): []}, now=1000.0).any_allowed)
        # _select() 收到损坏非 dict 基线行时写入 blocked=True，且超过 12,000 键 LRU 仅淘汰最旧键、不清空历史
        bad_key = pair_key("PINB", "binance", "okx")
        eng.active_maker_pair = lambda: {"instruments": [p_a.dump(), p_b.dump()]}
        with patch.object(store, "baseline_states", return_value={bad_key: ["corrupt"]}):
            coord._select()
            self.assertTrue(coord._last_baseline_states[bad_key]["blocked"])
        for i in range(12002):
            coord._last_baseline_states[f"OLD{i}|binance|okx"] = None
        coord._select()
        self.assertEqual(len(coord._last_baseline_states), 12000)
        self.assertIn(bad_key, coord._last_baseline_states)

        # 6) 同组同时含 shadow HL 与健康 live CEX 时，即使 shadow_dex_slot_cap=0 或仅剩 2 槽(放不下 4 腿 ready CEX)也不被 shadow 劫持
        az_hl = self._usdc_inst("hyperliquid", "AZT")
        az_bn, az_ok = instrument("binance", "AZT"), instrument("okx", "AZT")
        q_az = {i.market.key: {"volume": "5000000", "mid": "10.0"} for i in (az_hl, az_bn, az_ok)}
        p_az = ResidencyPlanner(capacity=6, shadow_dex_slot_cap=0).plan(
            [self._group("AZT", (az_hl, az_bn, az_ok))],
            q_az, now=1000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertEqual(set(p_az.markets), {az_bn.market.key, az_ok.market.key})
        self.assertNotIn(az_hl.market.key, p_az.markets)

        # 仅剩 2 槽时，同组含 ready 4 腿 live CEX + shadow HL：shadow 绝不趁 4 腿放不下时偷占该组身份
        az_by, az_gt = instrument("bybit", "AZT"), instrument("gate", "AZT")
        occ_a, occ_b = instrument("binance", "OCC"), instrument("okx", "OCC")
        q_az4 = {i.market.key: {"volume": "5000000", "mid": "10.0"} for i in (az_hl, az_bn, az_ok, az_by, az_gt, occ_a, occ_b)}
        bs_az4 = {
            pair_key("OCC", "binance", "okx"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("AZT", "binance", "okx"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("AZT", "binance", "bybit"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
            pair_key("AZT", "binance", "gate"): {"ready": True, "blocked": False, "baseline_bps": "0", "mad_bps": "1"},
        }
        p_az4 = ResidencyPlanner(capacity=4, shadow_dex_slot_cap=4).plan(
            [self._group("OCC", (occ_a, occ_b), "USDT"), self._group("AZT", (az_hl, az_bn, az_ok, az_by, az_gt))],
            q_az4, now=1000.0, baseline_states=bs_az4, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertNotIn(az_hl.market.key, p_az4.markets)

        # 7) Step 3 shadow 2 换 3 释放第 2 个空槽后，立刻优先接纳之前因仅剩 1 槽被跳过的 2 腿 live CEX，而非让第二组 shadow 抢占
        sv_hl, sv_bn, sv_by = self._usdc_inst("hyperliquid", "SVIC"), instrument("binance", "SVIC"), instrument("bybit", "SVIC")
        sc1_hl, sc1_bn = self._usdc_inst("hyperliquid", "SCH1"), instrument("binance", "SCH1")
        sc2_hl, sc2_bn = self._usdc_inst("hyperliquid", "SCH2"), instrument("binance", "SCH2")
        lc_bn, lc_ok = instrument("binance", "LCEX"), instrument("okx", "LCEX")
        q_s3 = {
            sv_hl.market.key: {"volume": "500000", "mid": "10.0"},
            sv_bn.market.key: {"volume": "500000", "mid": "10.0"},
            sv_by.market.key: {"volume": "500000", "mid": "10.0"},
            sc1_hl.market.key: {"volume": "50000000", "mid": "10.0"},
            sc1_bn.market.key: {"volume": "50000000", "mid": "10.09"},
            sc2_hl.market.key: {"volume": "50000000", "mid": "10.0"},
            sc2_bn.market.key: {"volume": "50000000", "mid": "10.05"},
            lc_bn.market.key: {"volume": "500000", "mid": "10.0"},
            lc_ok.market.key: {"volume": "500000", "mid": "10.0"},
        }
        bs_s3 = {
            pair_key("SVIC", "binance", "bybit"): {"ready": True, "blocked": True, "baseline_bps": "0", "mad_bps": "1"},
        }
        # 容量=4：SVIC 占 3 槽，留 1 空槽；t=1000..1060 时 LCEX(2 腿) 与 SVIC 得分相近未达 1.2x，
        # 但 SCH1(2 腿 shadow) 3 连胜替换 SVIC(3 腿 shadow) 后净空出 2 槽 -> 必须优先给 LCEX 而非 SCH2！
        p_s3 = ResidencyPlanner(capacity=4, min_residency_seconds=900.0, challenger_streak=3, shadow_dex_slot_cap=4)
        g_sv = self._group("SVIC", (sv_hl, sv_bn, sv_by))
        g_sc1 = self._group("SCH1", (sc1_hl, sc1_bn))
        g_sc2 = self._group("SCH2", (sc2_hl, sc2_bn))
        g_lc = self._group("LCEX", (lc_bn, lc_ok), "USDT")
        p_s3.plan([g_sv], q_s3, now=0.0, baseline_states=bs_s3, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        for t in (1000.0, 1030.0):
            p_s3.plan([g_sv, g_lc, g_sc1, g_sc2], q_s3, now=t, baseline_states=bs_s3, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        res_s3 = p_s3.plan([g_sv, g_lc, g_sc1, g_sc2], q_s3, now=1060.0, baseline_states=bs_s3, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        self.assertIn(sc1_hl.market.key, res_s3.markets)
        self.assertIn(lc_bn.market.key, res_s3.markets)
        self.assertNotIn(sc2_hl.market.key, res_s3.markets)

        # 8) 原驻留 shadow 包遭遇影子上限收紧为 0 且新到 CEX 对腿时，同轮回退至合法 live CEX 包入场且重置 entered_at
        fb_hl = self._usdc_inst("hyperliquid", "FBRES")
        fb_bn, fb_ok = instrument("binance", "FBRES"), instrument("okx", "FBRES")
        q_fb = {i.market.key: {"volume": "5000000", "mid": "10.0"} for i in (fb_hl, fb_bn, fb_ok)}
        p_fb = ResidencyPlanner(capacity=6, min_residency_seconds=900.0, shadow_dex_slot_cap=6)
        r_fb0 = p_fb.plan(
            [self._group("FBRES", (fb_hl, fb_bn))],
            q_fb, now=1000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertEqual(set(r_fb0.markets), {fb_hl.market.key, fb_bn.market.key})
        r_fb1 = p_fb.plan(
            [self._group("FBRES", (fb_hl, fb_bn, fb_ok))],
            q_fb, now=2000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)), shadow_dex_slot_cap=0,
        )
        self.assertEqual(set(r_fb1.markets), {fb_bn.market.key, fb_ok.market.key})
        self.assertNotIn(fb_hl.market.key, r_fb1.markets)
        self.assertEqual(p_fb._resident_groups[("FBRES", "USD_STABLE", "crypto", None, None)]["entered_at"], 2000.0)

        # 9) 总槽位有余但影子硬顶已满时，更强 shadow 挑战者仍可通过 3 连胜合法替换更弱成熟 shadow 驻留包
        sh_old_h, sh_old_b = self._usdc_inst("hyperliquid", "SHOLD"), instrument("binance", "SHOLD")
        sh_new_h, sh_new_b = self._usdc_inst("hyperliquid", "SHNEW"), instrument("binance", "SHNEW")
        q_srep = {
            sh_old_h.market.key: {"volume": "500000", "mid": "10.0"},
            sh_old_b.market.key: {"volume": "5000000", "mid": "10.0"},
            sh_new_h.market.key: {"volume": "50000000", "mid": "10.0"},
            sh_new_b.market.key: {"volume": "50000000", "mid": "10.09"},
        }
        p_srep = ResidencyPlanner(capacity=10, min_residency_seconds=900.0, challenger_streak=3, shadow_dex_slot_cap=2)
        g_so = self._group("SHOLD", (sh_old_h, sh_old_b))
        g_sn = self._group("SHNEW", (sh_new_h, sh_new_b))
        p_srep.plan([g_so], q_srep, now=0.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        for t in (1000.0, 1030.0):
            p_srep.plan([g_so, g_sn], q_srep, now=t, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        r_srep = p_srep.plan([g_so, g_sn], q_srep, now=1060.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        self.assertEqual(set(r_srep.markets), {sh_new_h.market.key, sh_new_b.market.key})

        # 10) 空 dict {} 基线行 fail-closed；同组 live CEX 优先击败纯 shadow 包，余 1 槽且满足硬顶时旁路挂载单条影子腿且保持 live CEX 驻留
        self.assertFalse(_evaluate_edge(a, b, q_disc, baseline_states={pair_key("DISC", "binance", "bybit"): {}}, now=1000.0).any_allowed)
        s3_h, s3_b, s3_o = self._usdc_inst("hyperliquid", "CAP3"), instrument("binance", "CAP3"), instrument("okx", "CAP3")
        s2_h, s2_b = self._usdc_inst("hyperliquid", "CAP2"), instrument("binance", "CAP2")
        q_c3 = {i.market.key: {"volume": "5000000", "mid": "10.0"} for i in (s3_h, s3_b, s3_o, s2_h, s2_b)}
        q_c3[s2_b.market.key]["mid"] = "10.5"
        p_c3 = ResidencyPlanner(capacity=3, shadow_dex_slot_cap=1)
        r_c3 = p_c3.plan(
            [self._group("CAP3", (s3_h, s3_b, s3_o)), self._group("CAP2", (s2_h, s2_b))],
            q_c3, now=1000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertEqual(set(r_c3.markets), {s3_b.market.key, s3_o.market.key, s3_h.market.key})
        self.assertNotIn(s2_h.market.key, r_c3.markets)
        self.assertFalse(p_c3._resident_groups[("CAP3", "USD_STABLE", "crypto", None, None)]["is_shadow_dex"])
        # 下一轮驻留 CEX 仍保持旁路挂载不断订阅
        r_c3_next = p_c3.plan(
            [self._group("CAP3", (s3_h, s3_b, s3_o)), self._group("CAP2", (s2_h, s2_b))],
            q_c3, now=1030.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertEqual(set(r_c3_next.markets), {s3_b.market.key, s3_o.market.key, s3_h.market.key})
        r_lvp = ResidencyPlanner(capacity=6).plan(
            [self._group("LVP", (a, b), "USDT")],
            {a.market.key: {"volume": "100", "mid": "10"}, b.market.key: {"volume": "5000000", "mid": "10"}},
            pinned_keys=(a.market.key, b.market.key),
            pinned_instruments={a.market.key: a, b.market.key: b},
            now=1000.0,
            volume_floors={"default": 500000.0},
        )
        self.assertEqual(set(r_lvp.markets), {a.market.key, b.market.key})
        self.assertEqual(r_lvp.allowed_edges, frozenset())
        # quotes={} 且配置正数成交额门槛时，pinned 保留订阅但 allowed_edges 为空（绝不放行未确认成交额的开仓边）
        r_empty_q = ResidencyPlanner(capacity=6).plan(
            [self._group("LVP", (a, b), "USDT")],
            {},
            pinned_keys=(a.market.key, b.market.key),
            pinned_instruments={a.market.key: a, b.market.key: b},
            now=1000.0,
            volume_floors={"default": 500000.0},
        )
        self.assertEqual(set(r_empty_q.markets), {a.market.key, b.market.key})
        self.assertEqual(r_empty_q.allowed_edges, frozenset())

        # 11) 剩余 2 空槽时，4 腿 live CEX 挑战者可先换出 2 腿成熟组入场，不被另 1 个 2 腿 shadow 包提前填槽阻断
        m_a, m_b = instrument("binance", "MAT"), instrument("okx", "MAT")
        c4_a, c4_b, c4_c, c4_d = (instrument(ex, "BIG4") for ex in ("binance", "bybit", "okx", "gate"))
        sh2_h, sh2_b = self._usdc_inst("hyperliquid", "SH2S"), instrument("binance", "SH2S")
        q_s4 = {
            m_a.market.key: {"volume": "500000", "mid": "10.0"},
            m_b.market.key: {"volume": "500000", "mid": "10.0"},
            c4_a.market.key: {"volume": "50000000", "mid": "10.0"},
            c4_b.market.key: {"volume": "50000000", "mid": "10.09"},
            c4_c.market.key: {"volume": "50000000", "mid": "10.0"},
            c4_d.market.key: {"volume": "50000000", "mid": "10.0"},
            sh2_h.market.key: {"volume": "50000000", "mid": "10.0"},
            sh2_b.market.key: {"volume": "50000000", "mid": "10.09"},
        }
        p_s4 = ResidencyPlanner(capacity=4, min_residency_seconds=900.0, challenger_streak=3, shadow_dex_slot_cap=2)
        g_m = self._group("MAT", (m_a, m_b), "USDT")
        g_c4 = self._group("BIG4", (c4_a, c4_b, c4_c, c4_d), "USDT")
        g_sh2 = self._group("SH2S", (sh2_h, sh2_b))
        p_s4.plan([g_m], q_s4, now=0.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        for t in (1000.0, 1030.0):
            p_s4.plan([g_m, g_c4, g_sh2], q_s4, now=t, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        r_s4 = p_s4.plan([g_m, g_c4, g_sh2], q_s4, now=1060.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        self.assertEqual(set(r_s4.markets), {c4_a.market.key, c4_b.market.key, c4_c.market.key, c4_d.market.key})

        # 12) 非法/无穷成交额门槛 (inf / nan) 一律 fail-closed，绝不放行
        from tools.crossex_exec.ws_residency import _leg_passes_volume
        self.assertFalse(_leg_passes_volume(a, {a.market.key: {"volume": "999999999"}}, {"default": float("inf")}))
        self.assertFalse(_leg_passes_volume(a, {}, {"default": float("inf")}, allow_empty_quotes=True))
        self.assertFalse(_leg_passes_volume(a, {a.market.key: {"volume": "999999999"}}, {"default": float("nan")}))

    def test_stage_ab_bypass_live_dex_promotion_and_downgrade(self):
        # 1) Stage A 下常驻 live CEX 组旁路挂载了非 pinned 的 HL 腿；切 Stage B 开启 HL live 后，
        #    HL 必须无缝保持订阅、保留 HL<->CEX 候选边、归还影子额度，且不被同轮新增或驻留 shadow 挤占。
        eth_hl = self._usdc_inst("hyperliquid", "ETH")
        eth_bn, eth_ok = instrument("binance", "ETH"), instrument("okx", "ETH")
        sh_lt = self._usdc_inst("lighter", "SHLT")
        sh_bn = instrument("binance", "SHLT")
        q = {
            eth_hl.market.key: {"volume": "50000000", "mid": "2000.0"},
            eth_bn.market.key: {"volume": "100000000", "mid": "2005.0"},
            eth_ok.market.key: {"volume": "80000000", "mid": "2000.0"},
            sh_lt.market.key: {"volume": "5000000", "mid": "10.0"},
            sh_bn.market.key: {"volume": "5000000", "mid": "10.1"},
        }
        g_eth = self._group("ETH", (eth_hl, eth_bn, eth_ok))
        g_sh = self._group("SHLT", (sh_lt, sh_bn))

        planner = ResidencyPlanner(capacity=4, min_residency_seconds=900.0, shadow_dex_slot_cap=2)
        r_a = planner.plan(
            [g_eth], q, now=1000.0, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster",)),
        )
        self.assertEqual(set(r_a.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key})
        self.assertIn((eth_hl.market.key, eth_bn.market.key), r_a.allowed_edges)
        self.assertEqual(planner._shadow_extras.get(("ETH", "USD_STABLE", "crypto", None, None)), eth_hl.market.key)

        # Stage A -> B：开启 hyperliquid live，同时引入一个 2 腿 shadow 挑战者 SHLT（若不预留将填满 4 槽挤掉 eth_hl）
        r_b = planner.plan(
            [g_eth, g_sh], q, now=1030.0, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster", "hyperliquid")),
        )
        self.assertEqual(set(r_b.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key})
        self.assertIn((eth_hl.market.key, eth_bn.market.key), r_b.allowed_edges)
        self.assertIn((eth_bn.market.key, eth_hl.market.key), r_b.allowed_edges)
        self.assertNotIn(sh_lt.market.key, r_b.markets)
        self.assertEqual(planner._live_extras.get(("ETH", "USD_STABLE", "crypto", None, None)), eth_hl.market.key)
        self.assertEqual(planner._shadow_extras, {})

        # 2) Stage B -> A 降级：关闭 hyperliquid live，若 shadow_cap > 0 且有空槽则丝滑回退至 shadow 旁路；
        #    若 shadow_cap == 0 则立即卸载 HL 且原 live CEX 驻留包 0 波动。
        r_back_keep = planner.plan(
            [g_eth], q, now=1060.0, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster",)), shadow_dex_slot_cap=1,
        )
        self.assertEqual(set(r_back_keep.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key})
        self.assertEqual(planner._live_extras, {})
        self.assertEqual(planner._shadow_extras.get(("ETH", "USD_STABLE", "crypto", None, None)), eth_hl.market.key)

        # 再升回 live 后切 shadow_cap=0 降级：HL 卸载，原 ETH CEX 驻留时间不变
        planner.plan(
            [g_eth], q, now=1090.0, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster", "hyperliquid")),
        )
        r_back_drop = planner.plan(
            [g_eth], q, now=1120.0, fx_rates={"USDC": 1.0},
            dex_live_exchanges=frozenset(("aster",)), shadow_dex_slot_cap=0,
        )
        self.assertEqual(set(r_back_drop.markets), {eth_bn.market.key, eth_ok.market.key})
        self.assertNotIn(eth_hl.market.key, r_back_drop.markets)
        self.assertEqual(planner._resident_groups[("ETH", "USD_STABLE", "crypto", None, None)]["entered_at"], 1000.0)

    def test_live_extra_protects_against_shadow_resident_and_respects_pending_live(self):
        # 1) 容量收紧时，已升级为 live 的上轮旁路 DEX 腿优先于驻留 shadow 包保槽（绝不被 locked/mature shadow 挤掉）。
        eth_hl = self._usdc_inst("hyperliquid", "ETH")
        eth_bn, eth_ok = instrument("binance", "ETH"), instrument("okx", "ETH")
        sh_lt, sh_bn = self._usdc_inst("lighter", "SHRS"), instrument("binance", "SHRS")
        q = {
            eth_hl.market.key: {"volume": "50000000", "mid": "2000.0"},
            eth_bn.market.key: {"volume": "100000000", "mid": "2005.0"},
            eth_ok.market.key: {"volume": "80000000", "mid": "2000.0"},
            sh_lt.market.key: {"volume": "5000000", "mid": "10.0"},
            sh_bn.market.key: {"volume": "5000000", "mid": "10.1"},
        }
        g_eth = self._group("ETH", (eth_hl, eth_bn, eth_ok))
        g_sh = self._group("SHRS", (sh_lt, sh_bn))
        p = ResidencyPlanner(capacity=5, min_residency_seconds=900.0, shadow_dex_slot_cap=4)
        r0 = p.plan([g_eth, g_sh], q, now=1000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        self.assertEqual(set(r0.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key, sh_lt.market.key, sh_bn.market.key})
        # 容量收紧到 4 并开启 HL live：ETH(2) + eth_hl(1) 必须保住，SHRS(2) shadow 驻留被拒收
        p.capacity = 4
        r1 = p.plan([g_eth, g_sh], q, now=1030.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        self.assertIn(eth_hl.market.key, r1.markets)
        self.assertIn(eth_bn.market.key, r1.markets)
        self.assertIn(eth_ok.market.key, r1.markets)
        self.assertNotIn(sh_lt.market.key, r1.markets)

        # 2) 已晋升 live 旁路腿与所属常驻组原子共槽：Step 2 新 live 填槽不可抢占其槽位；
        #    高分 4 腿 live 挑战者在连胜期间不导致其提前抖动退订，第 3 轮连胜达成时连同成熟原组原子换出。
        mat_a, mat_b = instrument("binance", "MAT2"), instrument("okx", "MAT2")
        mat_hl = self._usdc_inst("hyperliquid", "MAT2")
        big_legs = tuple(instrument(ex, "BIGL") for ex in ("binance", "bybit", "okx", "gate"))
        new2_a, new2_b = instrument("binance", "NEW2"), instrument("okx", "NEW2")
        q2 = {
            mat_a.market.key: {"volume": "500000", "mid": "10.0"},
            mat_b.market.key: {"volume": "500000", "mid": "10.0"},
            mat_hl.market.key: {"volume": "500000", "mid": "10.0"},
            big_legs[0].market.key: {"volume": "50000000", "mid": "10.0"},
            big_legs[1].market.key: {"volume": "50000000", "mid": "10.09"},
            big_legs[2].market.key: {"volume": "50000000", "mid": "10.0"},
            big_legs[3].market.key: {"volume": "50000000", "mid": "10.0"},
            new2_a.market.key: {"volume": "5000000", "mid": "10.0"},
            new2_b.market.key: {"volume": "5000000", "mid": "10.0"},
        }
        g_mat = self._group("MAT2", (mat_a, mat_b, mat_hl))
        g_big = self._group("BIGL", big_legs, "USDT")
        g_new2 = self._group("NEW2", (new2_a, new2_b), "USDT")
        p2 = ResidencyPlanner(capacity=4, min_residency_seconds=900.0, challenger_streak=3, shadow_dex_slot_cap=1)
        r_a2 = p2.plan([g_mat], q2, now=0.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        self.assertIn(mat_hl.market.key, r_a2.markets)
        # 锁包期内 Stage A->B 切 live，同时新来 2 腿 live 挑战者 NEW2：Step 2 绝不可挤掉已晋升的 mat_hl
        r_step2 = p2.plan([g_mat, g_new2], q2, now=60.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        self.assertEqual(set(r_step2.markets), {mat_a.market.key, mat_b.market.key, mat_hl.market.key})
        # 成熟后高分 4 腿 live 挑战者 BIGL 连胜 1~2 轮期间 mat_hl 零抖动保活，第 3 轮原子换出 MAT2+mat_hl 并换入 BIGL
        r_w1 = p2.plan([g_mat, g_big], q2, now=1000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        self.assertIn(mat_hl.market.key, r_w1.markets)
        r_w2 = p2.plan([g_mat, g_big], q2, now=1030.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        self.assertIn(mat_hl.market.key, r_w2.markets)
        r_w3 = p2.plan([g_mat, g_big], q2, now=1060.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        self.assertEqual(set(r_w3.markets), {i.market.key for i in big_legs})

        # 3) Step 3b shadow 替换释放 1 槽触发 admit_free_live() 时，容量精确计入已晋升旁路腿，绝不挤掉它
        #    capacity=6：Stage A 有 ETH(2)+eth_hl(1)+SH3(3)=6；Stage B 后 SH2(2) 3连胜换掉 SH3(3) 腾出 1 槽，
        #    待入场 2 腿 live 包 LV2(低分不胜 SH3) 需要 2 槽 > 剩余 1 槽，admit_free_live 绝不接纳 LV2 挤掉 eth_hl。
        sh3_lt, sh3_bn, sh3_ok = self._usdc_inst("lighter", "SH3"), instrument("binance", "SH3"), instrument("okx", "SH3")
        sh2_lt, sh2_bn = self._usdc_inst("lighter", "SH2"), instrument("binance", "SH2")
        lv2_a, lv2_b = instrument("binance", "LV2"), instrument("okx", "LV2")
        q3 = {
            eth_hl.market.key: {"volume": "50000000", "mid": "2000.0"},
            eth_bn.market.key: {"volume": "100000000", "mid": "2005.0"},
            eth_ok.market.key: {"volume": "80000000", "mid": "2000.0"},
            sh3_lt.market.key: {"volume": "500000", "mid": "10.0"},
            sh3_bn.market.key: {"volume": "500000", "mid": "10.0"},
            sh3_ok.market.key: {"volume": "500000", "mid": "10.0"},
            sh2_lt.market.key: {"volume": "50000000", "mid": "10.0"},
            sh2_bn.market.key: {"volume": "50000000", "mid": "10.09"},
            lv2_a.market.key: {"volume": "500000", "mid": "10.0"},
            lv2_b.market.key: {"volume": "500000", "mid": "10.0"},
        }
        # 让 SH3 作为纯 shadow 3 腿驻留包（SH3 的 CEX<->CEX 边在冷却中，故走 shadow DEX 3 腿包）
        from tools.crossex_exec.baseline import pair_key
        cd_sh3 = {pair_key("SH3", "binance", "okx"): 99999.0}
        g_sh3 = self._group("SH3", (sh3_lt, sh3_bn, sh3_ok))
        g_sh2 = self._group("SH2", (sh2_lt, sh2_bn))
        g_lv2 = self._group("LV2", (lv2_a, lv2_b), "USDT")
        p3 = ResidencyPlanner(capacity=6, min_residency_seconds=900.0, challenger_streak=3, shadow_dex_slot_cap=4)
        r3_0 = p3.plan([g_eth, g_sh3], q3, now=0.0, fx_rates={"USDC": 1.0}, cooldowns=cd_sh3, dex_live_exchanges=frozenset(("aster",)))
        self.assertEqual(set(r3_0.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key, sh3_lt.market.key, sh3_bn.market.key, sh3_ok.market.key})
        for t in (1000.0, 1030.0):
            r3_mid = p3.plan([g_eth, g_sh3, g_sh2, g_lv2], q3, now=t, fx_rates={"USDC": 1.0}, cooldowns=cd_sh3, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
            self.assertIn(eth_hl.market.key, r3_mid.markets)
        r3_fin = p3.plan([g_eth, g_sh3, g_sh2, g_lv2], q3, now=1060.0, fx_rates={"USDC": 1.0}, cooldowns=cd_sh3, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        self.assertEqual(set(r3_fin.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key, sh2_lt.market.key, sh2_bn.market.key})
        self.assertNotIn(lv2_a.market.key, r3_fin.markets)

        # 4) Stage B->A 时正被 pin 的旁路腿（即使 quotes={} 且配置正成交额门槛）必须保留 _shadow_extras 记忆，
        #    下一轮行情恢复、切回 Stage B 并同时解 pin 时无缝晋升不掉线（空行情当轮 allowed_edges 仍严格为空）。
        p4 = ResidencyPlanner(capacity=4, min_residency_seconds=900.0, shadow_dex_slot_cap=1)
        vf4 = {"aster": 100000.0, "default": 500000.0}
        p4.plan([g_eth], q, now=0.0, volume_floors=vf4, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        p4.plan([g_eth], q, now=30.0, volume_floors=vf4, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        r4_empty = p4.plan(
            [g_eth], {}, pinned_keys=(eth_hl.market.key,), pinned_instruments={eth_hl.market.key: eth_hl},
            now=60.0, volume_floors=vf4, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)), shadow_dex_slot_cap=0,
        )
        self.assertEqual(r4_empty.allowed_edges, frozenset())
        r4_up = p4.plan([g_eth], q, now=90.0, volume_floors=vf4, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")))
        self.assertEqual(set(r4_up.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key})

        # 5) Step 1 两段式全局核心优先：容量=5，两组 locked_live（组1带旁路共3腿、组2核心2腿），
        #    新增 1 条独立 pinned 后，必须舍弃组1旁路腿以保住全部两组锁定核心（共 1+2+2=5 槽），绝不挤掉组2锁定核心；
        #    且核心组入槽排序只按核心自身得分（绝不让低分核心组凭未挂载旁路预估分挤掉高分同层核心组）。
        c2_bn, c2_ok = instrument("binance", "CORE2"), instrument("okx", "CORE2")
        pin_ext = instrument("binance", "PINX")
        q5 = dict(q, **{
            c2_bn.market.key: {"volume": "50000000", "mid": "10.0"},
            c2_ok.market.key: {"volume": "50000000", "mid": "10.0"},
            pin_ext.market.key: {"volume": "50000000", "mid": "10.0"},
        })
        g_c2 = self._group("CORE2", (c2_bn, c2_ok), "USDT")
        p5 = ResidencyPlanner(capacity=5, min_residency_seconds=900.0, shadow_dex_slot_cap=1)
        r5_0 = p5.plan([g_eth, g_c2], q5, now=0.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        self.assertEqual(set(r5_0.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key, c2_bn.market.key, c2_ok.market.key})
        r5_1 = p5.plan(
            [g_eth, g_c2], q5, pinned_keys=(pin_ext.market.key,), pinned_instruments={pin_ext.market.key: pin_ext},
            now=30.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")),
        )
        self.assertEqual(set(r5_1.markets), {pin_ext.market.key, eth_bn.market.key, eth_ok.market.key, c2_bn.market.key, c2_ok.market.key})
        self.assertNotIn(eth_hl.market.key, r5_1.markets)
        # 下一轮 pin_ext 解除释放槽位后，暂缓的合格旁路 live 腿 eth_hl 立即自动恢复挂载
        r5_2 = p5.plan(
            [g_eth, g_c2], q5, now=60.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")),
        )
        self.assertEqual(set(r5_2.markets), {eth_bn.market.key, eth_ok.market.key, eth_hl.market.key, c2_bn.market.key, c2_ok.market.key})

        # 同层成熟组容量压缩（capacity=3，含 1 条独立 pin 仅剩 2 槽）：高分纯核心组 COREHI 必须战胜带高价差旁路但自身低分的 LOWC
        lc_hl = self._usdc_inst("hyperliquid", "LOWC")
        lc_bn, lc_ok = instrument("binance", "LOWC"), instrument("okx", "LOWC")
        hi_bn, hi_ok = instrument("binance", "COREHI"), instrument("okx", "COREHI")
        q6 = {
            lc_hl.market.key: {"volume": "50000000", "mid": "10.0"},
            lc_bn.market.key: {"volume": "500000", "mid": "10.09"},
            lc_ok.market.key: {"volume": "500000", "mid": "10.09"},   # CEX 自身价差=0，低分
            hi_bn.market.key: {"volume": "50000000", "mid": "10.0"},
            hi_ok.market.key: {"volume": "50000000", "mid": "10.05"},  # CEX 自身价差=50bp，高分
            pin_ext.market.key: {"volume": "50000000", "mid": "10.0"},
        }
        g_lc = self._group("LOWC", (lc_hl, lc_bn, lc_ok))
        g_hi = self._group("COREHI", (hi_bn, hi_ok), "USDT")
        p6 = ResidencyPlanner(capacity=5, min_residency_seconds=900.0, shadow_dex_slot_cap=1)
        p6.plan([g_lc, g_hi], q6, now=0.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster",)))
        p6.capacity = 3
        r6 = p6.plan(
            [g_lc, g_hi], q6, pinned_keys=(pin_ext.market.key,), pinned_instruments={pin_ext.market.key: pin_ext},
            now=1000.0, fx_rates={"USDC": 1.0}, dex_live_exchanges=frozenset(("aster", "hyperliquid")),
        )
        self.assertEqual(set(r6.markets), {pin_ext.market.key, hi_bn.market.key, hi_ok.market.key})


if __name__ == "__main__":
    unittest.main()

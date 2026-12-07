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


if __name__ == "__main__":
    unittest.main()

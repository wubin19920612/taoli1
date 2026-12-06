"""WP1.1 验收：Aster WS 实时盘口、协议安全屏障与 Prewarmer 资费/OI 预热。"""
import time
import unittest
from unittest.mock import Mock

from tools.fill_sim.core import Market, Spec
from tools.crossex_exec import ws_books as ws
from tools.crossex_exec import ws_wire as wire
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.open_interest import OIStaleError
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.prewarm import FUNDING_URLS, INFO_URLS, Prewarmer
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.crossex_exec.tests.test_ws_books import ack, deliver, feed_for, instrument


def _aster_frame(raw, stamp, *, u=100, U=90, pu=80, bids=None, asks=None):
    bids = [["99.0", "2.0"], ["98.5", "3.0"]] if bids is None else bids
    asks = [["101.0", "2.0"], ["101.5", "3.0"]] if asks is None else asks
    return {
        "stream": raw.lower() + "@depth5@100ms",
        "data": {
            "e": "depthUpdate",
            "E": stamp + 10,
            "T": stamp,
            "s": raw,
            "U": U,
            "u": u,
            "pu": pu,
            "b": bids,
            "a": asks,
        },
    }


class AsterWsTests(unittest.TestCase):
    def test_aster_url_topic_independent_shard_and_three_state_barrier(self):
        self.assertEqual(ws.URLS["aster"], "wss://fstream.asterdex.com/stream")
        self.assertIn("aster", ws.ID_BARRIER_EXCHANGES)
        aster = instrument("aster", "BTC")
        binance = instrument("binance", "BTC")
        engine = ws.WsBooks([aster, binance])
        self.assertEqual(len(engine._shards), 2)
        self.assertEqual({s.exchange for s in engine._shards}, {"aster", "binance"})

        feed = feed_for(engine, aster)
        cmd, = feed.wire.commands()
        self.assertEqual(cmd["method"], "SUBSCRIBE")
        self.assertEqual(cmd["params"], ["btcusdt@depth5@100ms"])

        now = time.time()
        stamp = int(now * 1000)
        # 连接已建立但未 ACK 前的数据帧不可激活开仓盘口。
        deliver(feed, _aster_frame("BTCUSDT", stamp, u=100, U=95, pu=90), now)
        self.assertEqual(engine.read_books([aster], now), (None, "book_epoch"))

        # ACK 完成但尚未收到 ACK 后新鲜快照前，依然不可开仓。
        deliver(feed, ack(feed, cmd), now)
        self.assertEqual(engine.read_books([aster], now), (None, "book_epoch"))

        # ACK 后收到有效全量 5 档快照，盘口上线且 market key 保持 aster。
        deliver(feed, _aster_frame("BTCUSDT", stamp, u=101, U=100, pu=99), now)
        books, token = engine.read_books([aster], now)
        self.assertIsNotNone(books)
        self.assertEqual(token.epochs[0], ("aster|future|BTCUSDT", 1, 0))
        self.assertEqual(books[0].bids[0], ["99.0", "2.0"])

        # 相同 u 的重复帧不得刷新盘口接收时间。
        deliver(feed, _aster_frame("BTCUSDT", stamp + 500, u=101, U=100, pu=99), now + 0.6)
        self.assertEqual(engine.read_books([aster], now + 0.7)[0][0].received_at, now)
        self.assertEqual(engine.read_books([aster], now + 1.05), (None, "book_stale"))

    def test_aster_range_regression_crossed_and_symbol_mismatch_invalidate_hedge(self):
        cases = (
            ("U_gt_u", dict(u=200, U=201, pu=199)),
            ("pu_gt_u", dict(u=200, U=199, pu=201)),
            ("u_regression", dict(u=99, U=98, pu=97)),
            ("crossed_book", dict(u=200, U=199, pu=198, bids=[["102.0", "1"]], asks=[["101.0", "1"]])),
            ("empty_asks", dict(u=200, U=199, pu=198, bids=[["99.0", "1"]], asks=[])),
        )
        for name, kwargs in cases:
            with self.subTest(case=name):
                aster = instrument("aster", "ETH")
                bus = CandidateBus()
                engine = ws.WsBooks([aster], bus=bus)
                feed = feed_for(engine, aster)
                deliver(feed, ack(feed, feed.wire.commands()[0]))
                now = time.time()
                stamp = int(now * 1000)
                deliver(feed, _aster_frame("ETHUSDT", stamp, u=100, U=95, pu=90), now)
                bus.register_hedge(aster.market.key, "buy")
                deliver(feed, _aster_frame("ETHUSDT", stamp + 50, **kwargs), now + 0.05)
                self.assertIsNone(engine.read_books([aster], now + 0.05)[0])
                self.assertTrue(bus.take_maker_urgent())
                self.assertEqual(feed.wire.commands()[-1]["method"], "UNSUBSCRIBE")

        # 缺 U 或缺 pu 的 Aster 帧必须 fail-closed 并使既有盘口失效。
        for missing_field in ("U", "pu"):
            with self.subTest(missing=missing_field):
                aster = instrument("aster", "ETH")
                bus = CandidateBus()
                engine = ws.WsBooks([aster], bus=bus)
                feed = feed_for(engine, aster)
                deliver(feed, ack(feed, feed.wire.commands()[0]))
                now = time.time()
                stamp = int(now * 1000)
                deliver(feed, _aster_frame("ETHUSDT", stamp, u=100, U=95, pu=90), now)
                bus.register_hedge(aster.market.key, "buy")
                incomplete = _aster_frame("ETHUSDT", stamp + 50, u=101, U=100, pu=100)
                del incomplete["data"][missing_field]
                deliver(feed, incomplete, now + 0.05)
                self.assertIsNone(engine.read_books([aster], now + 0.05)[0])
                self.assertTrue(bus.take_maker_urgent())
                self.assertEqual(feed.wire.commands()[-1]["method"], "UNSUBSCRIBE")

        # stream 正确但内部 data.s 不匹配必须直接抛协议错误，不得串盘。
        aster = instrument("aster", "ETH")
        engine = ws.WsBooks([aster])
        feed = feed_for(engine, aster)
        deliver(feed, ack(feed, feed.wire.commands()[0]))
        bad = _aster_frame("ETHUSDT", int(time.time() * 1000), u=101, U=100, pu=99)
        bad["data"]["s"] = "BTCUSDT"
        with self.assertRaisesRegex(wire.ProtocolError, "topic_symbol_mismatch"):
            deliver(feed, bad)

    def test_aster_unsubscribe_barrier_and_late_ack_cannot_revive(self):
        aster = instrument("aster", "SOL")
        engine = ws.WsBooks([aster])
        feed = feed_for(engine, aster)
        sub_cmd = feed.wire.commands()[0]
        deliver(feed, ack(feed, sub_cmd))
        now = time.time()
        stamp = int(now * 1000)
        deliver(feed, _aster_frame("SOLUSDT", stamp, u=10, U=9, pu=8), now)
        self.assertIsNotNone(engine.read_books([aster], now)[0])

        engine.unsubscribe(aster.market.key)
        feed.sync()
        unsub_cmd = feed.wire.commands()[-1]
        self.assertEqual(unsub_cmd["method"], "UNSUBSCRIBE")
        # 退订屏障期间与残帧都不得复活旧盘口。
        deliver(feed, _aster_frame("SOLUSDT", stamp + 100, u=11, U=10, pu=10), now + 0.1)
        self.assertEqual(engine.read_books([aster], now + 0.1), (None, "inactive_book"))
        deliver(feed, ack(feed, unsub_cmd), now + 0.15)
        deliver(feed, ack(feed, sub_cmd), now + 0.2)
        # UNSUBSCRIBE ACK 后槽位自动回收，迟到 ACK 亦不得复活。
        self.assertEqual(engine.read_books([aster], now + 0.2), (None, "unknown_market"))


class AsterPrewarmerTests(unittest.TestCase):
    def _make_market(self, now_box, responses):
        store = Store(":memory:")
        self.addCleanup(store.close)
        client = Mock()
        client.limiter = Mock()
        client.limiter.snapshot.return_value = {}
        client.fetch.side_effect = lambda ex, url: responses[(ex, url)]
        market = MarketData(store, clock=lambda: now_box[0], client=client)
        self.addCleanup(market.close)
        return market

    def test_aster_prewarmer_requires_funding_info_and_never_guesses_8h(self):
        now = 1_700_000_000.0
        now_box = [now]
        aster = Instrument(
            Market("aster", "future", "ALGOUSDT"),
            Spec("ALGO", "USDT", "1", "0.1", "1", "5"),
            "ASTER_FUTURE_ALGO_USDT",
            "0.0001",
            category="crypto",
        )
        next_ms = int((now + 7200) * 1000)
        responses = {
            ("aster", INFO_URLS["aster"]): [
                {"symbol": "ALGOUSDT", "fundingIntervalHours": 4},
            ],
            ("aster", FUNDING_URLS["aster"]): [
                {
                    "symbol": "ALGOUSDT",
                    "lastFundingRate": "0.0002",
                    "nextFundingTime": next_ms,
                    "time": int(now * 1000),
                },
            ],
        }
        market = self._make_market(now_box, responses)
        warmer = Prewarmer(market, Mock(), [aster])

        # 确认 ('aster', 'info', '') 优先级高于 ('aster', 'funding', '')。
        jobs = dict(warmer._jobs(now))
        self.assertEqual(jobs[("aster", "info", "")], -2)
        self.assertEqual(jobs[("aster", "funding", "")], -1)
        self.assertNotIn(("aster", "oi", "ALGOUSDT"), jobs)

        # 未先拉取 aster fundingInfo 前，拉 funding 必须 fail-closed（不得默认 8h）。
        warmer._fetch(("aster", "funding", ""))
        self.assertNotIn(aster.market.key, warmer.current)

        # fundingInfo 接口成功但只返回其他合约时，目标合约仍不得回退 8h。
        responses[("aster", INFO_URLS["aster"])] = [{"symbol": "BTCUSDT", "fundingIntervalHours": 8}]
        warmer._fetch(("aster", "info", ""))
        warmer._fetch(("aster", "funding", ""))
        self.assertNotIn(aster.market.key, warmer.current)

        # 拉取包含目标合约的 aster fundingInfo 后再拉 funding，严格采用 4h 周期且不污染 binance 缓存。
        responses[("aster", INFO_URLS["aster"])] = [{"symbol": "ALGOUSDT", "fundingIntervalHours": 4}]
        warmer._fetch(("aster", "info", ""))
        self.assertIsNotNone(market._cached_funding_info("aster", now))
        self.assertIsNone(market._cached_funding_info("binance", now))

        warmer._fetch(("aster", "funding", ""))
        snap = warmer.current[aster.market.key]
        self.assertEqual(snap["interval"], 14400.0)
        self.assertEqual(snap["rate"], "0.0002")

        # 若 market 缺少通用 _store_funding_info，Aster 不可错误回落写入 Binance 缓存。
        legacy_market = Mock(spec=["client", "clock", "_store_binance_funding_info", "_cached_binance_funding_info"])
        legacy_market.clock.return_value = now
        legacy_market.client.fetch.return_value = [{"symbol": "ALGOUSDT", "fundingIntervalHours": 4}]
        legacy_warmer = Prewarmer(legacy_market, Mock(), [aster])
        with self.assertRaisesRegex(ValueError, "funding_info_cache_unavailable"):
            legacy_warmer._fetch(("aster", "info", ""))
        legacy_market._store_binance_funding_info.assert_not_called()

    def test_prewarmer_interests_allows_aster_unrouted_with_valid_peer_and_rejects_both_missing(self):
        now = 1_700_000_000.0
        now_box = [now]
        aster = instrument("aster", "BTC")
        binance = instrument("binance", "BTC")
        market = self._make_market(now_box, {})
        warmer = Prewarmer(market, Mock(), [aster, binance])

        # 合法对手腿 Binance 有新鲜 OI 时，Aster 无 OI 路由返回 None 并通过。
        bn_payload = [
            {"symbol": "BTCUSDT", "openInterest": "1000", "time": int(now * 1000)},
            {"symbol": "BTCUSDT", "markPrice": "50000", "time": int(now * 1000)},
        ]
        warmer.oi[binance.market.key] = bn_payload
        warmer.oi_at[binance.market.key] = now
        result = warmer.interests([aster, binance], now)
        self.assertEqual(result, [None, bn_payload])

        # 仅无路由腿（两腿都无 OI）必须 fail-closed 拒开。
        with self.assertRaisesRegex(ValueError, "oi_missing"):
            warmer.interests([aster, instrument("aster", "ETH")], now)

        # 对手腿 Binance OI 超过 300s TTL 过期时必须报错（不得放行陈旧 OI）。
        with self.assertRaises(OIStaleError):
            warmer.interests([aster, binance], now + 301)

        # 对手腿 Binance OI 缺失时也必须报错。
        del warmer.oi[binance.market.key]
        with self.assertRaisesRegex(ValueError, "oi_missing"):
            warmer.interests([aster, binance], now)


if __name__ == "__main__":
    unittest.main()

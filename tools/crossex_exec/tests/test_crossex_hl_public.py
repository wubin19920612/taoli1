"""WP2.1 验收：Hyperliquid 主所（HL-main）目录准入、HIP-3/外仓拦截、null 上限、动态 PriceGrid 与 HL WS 协议。"""
import time
import unittest
from dataclasses import replace
from decimal import Decimal

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.crossex_exec import ws_books as ws
from tools.crossex_exec.hl_public import (
    HL_FUNDING_INTERVAL,
    hl_catalog_instruments,
    hl_current_funding_snapshot,
    hl_funding_history_payload,
    hl_open_interest_record,
    hl_ticker_quotes,
    parse_hl_funding_history,
    parse_hl_l2_book,
    parse_hl_meta_and_ctxs,
)
from tools.crossex_exec.market import funding_window
from tools.crossex_exec.native_price_grid import FixedTickGrid, HyperliquidPriceGrid
from tools.crossex_exec.policy import Instrument, limit_price, mapped_instrument, reduction_limit_price, validate_spec
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.sizing import size_plan
from tools.crossex_exec.tests.test_ws_books import deliver, feed_for


def _hl_rule(coin, *, tag="", support_cross="true", state="live", max_limit_size=None,
             tick_size="0.01", lot_size="0.01", min_size="0.01", min_notional="10",
             include_max_limit=True):
    row = {
        "symbol": f"HYPERLIQUID_FUTURE_{coin}_USDC",
        "exchange_type": "HYPERLIQUID",
        "business_type": "FUTURE",
        "state": state,
        "delist_time": "0",
        "tag": tag,
        "support_cross": support_cross,
        "lot_size": lot_size,
        "min_size": min_size,
        "min_notional": min_notional,
        "tick_size": tick_size,
        "default_leverage": "20",
    }
    if include_max_limit:
        row["max_limit_size"] = max_limit_size
    return row


def _hl_meta_pair():
    meta = {
        "universe": [
            {"name": "ETH", "szDecimals": 4, "maxLeverage": 50},
            {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
            {"name": "PEPE", "szDecimals": 0, "maxLeverage": 10},
            {"name": "DELISTED", "szDecimals": 2, "maxLeverage": 5, "isDelisted": True},
            {"name": "ISOLATED", "szDecimals": 2, "maxLeverage": 5, "onlyIsolated": True},
            {"name": "xyz:NVDA", "szDecimals": 3, "maxLeverage": 10},
            {"name": "io:OAI", "szDecimals": 3, "maxLeverage": 5},
        ]
    }
    ctxs = [
        {"markPx": "2500.1", "midPx": "2500.2", "openInterest": "12000", "dayNtlVlm": "50000000", "funding": "0.0000125"},
        {"markPx": "100005", "midPx": "100006", "openInterest": "500", "dayNtlVlm": "200000000", "funding": "-0.00001"},
        {"markPx": "0.000123", "midPx": "0.000124", "openInterest": "100000000", "dayNtlVlm": "1500000", "funding": "0.00002"},
        {"markPx": "10", "midPx": "10", "openInterest": "100", "dayNtlVlm": "100000", "funding": "0"},
        {"markPx": "10", "midPx": "10", "openInterest": "100", "dayNtlVlm": "100000", "funding": "0"},
        {"markPx": "150", "midPx": "150", "openInterest": "100", "dayNtlVlm": "100000", "funding": "0"},
        {"markPx": "200", "midPx": "200", "openInterest": "100", "dayNtlVlm": "100000", "funding": "0"},
    ]
    return [meta, ctxs]


class NativePriceGridTests(unittest.TestCase):
    def test_hyperliquid_5_sig_figs_decimal_limit_integer_exception_and_tick_intersection(self):
        # ETH: szDecimals=4 -> max_decimals=2, CrossEx tick_size=0.01
        eth_grid = HyperliquidPriceGrid(4, "0.01")
        self.assertTrue(eth_grid.accept("2500.1"))     # 5 sig figs, 1 dec
        self.assertFalse(eth_grid.accept("2500.12"))   # 6 sig figs -> HL 非法！
        self.assertEqual(eth_grid.project("2500.12", "down"), Decimal("2500.1"))
        self.assertEqual(eth_grid.project("2500.12", "up"), Decimal("2500.2"))
        # 整数特例：>5 位整数依然合法（只要满足 CrossEx tick_size）。
        btc_grid = HyperliquidPriceGrid(5, "1")
        self.assertTrue(btc_grid.accept("100001"))
        self.assertFalse(btc_grid.accept("100001.5"))
        self.assertEqual(btc_grid.project("100001.4", "down"), Decimal("100001"))
        self.assertEqual(btc_grid.project("100001.4", "up"), Decimal("100002"))

        # 跨越十进制数量级边界（999.999 <-> 1000, 1000.01 -> down）+ 非 10 幂次 tick_size (0.25)。
        g = HyperliquidPriceGrid(2, "0.25")  # max_decimals=4, tick_size=0.25
        self.assertEqual(g.project("999.99", "up"), Decimal("1000"))
        self.assertEqual(g.project("1000.05", "down"), Decimal("1000"))
        # 1000..9999 区间 HL 步长 0.1，与 0.25 最小公倍数为 0.5！
        self.assertFalse(g.accept("1000.25"))   # 6 位有效数字，HL 拒绝
        self.assertTrue(g.accept("1000.5"))     # 5 位有效数字且是 0.25 整数倍
        self.assertEqual(g.project("1000.25", "down"), Decimal("1000"))
        self.assertEqual(g.project("1000.25", "up"), Decimal("1000.5"))

        # 低价币：szDecimals=0 -> max_decimals=6
        pepe_grid = HyperliquidPriceGrid(0, "0.000001")
        self.assertTrue(pepe_grid.accept("0.012345"))
        self.assertFalse(pepe_grid.accept("0.123456"))  # 6 sig figs
        self.assertEqual(pepe_grid.project("0.123456", "down"), Decimal("0.12345"))
        self.assertEqual(pepe_grid.project("0.123456", "up"), Decimal("0.12346"))

        # 经济限价越界必须拒单。
        with self.assertRaisesRegex(ValueError, "invalid_price"):
            g.project_bounded("1000.25", "up", max_price="1000.4")
        self.assertEqual(g.project_bounded("1000.25", "up", max_price="1000.5"), Decimal("1000.5"))

        # FixedTickGrid 兼容性校验。
        fg = FixedTickGrid("0.05")
        self.assertEqual(fg.project_aggressive("10.01", "buy"), Decimal("10.05"))
        self.assertEqual(fg.project_passive("10.04", "buy"), Decimal("10.00"))

        # 超 28 位整数精度不截断、极小正价 1e-40 向上投影到 1 不断档。
        huge = Decimal(10**28 + 1)
        self.assertEqual(btc_grid.project(huge, "down"), huge)
        self.assertEqual(btc_grid.format_price(huge), str(10**28 + 1))
        self.assertEqual(btc_grid.project("1e-40", "up"), Decimal("1"))
        with self.assertRaisesRegex(ValueError, "invalid_price"):
            btc_grid.project("0.5", "down")
        # 粗 tick 超出经济滑点边界（0.000001 -> 0.000002 = +10000bp）在 sizing / limit_price 必须拒单。
        tiny_grid = HyperliquidPriceGrid(0, "0.000001")
        with self.assertRaisesRegex(ValueError, "invalid_price"):
            limit_price("0.000001", "buy", "0.000001", bps=3, grid=tiny_grid, max_price="0.00000105")

    def test_security_edges_ambiguous_ctx_margin_mode_oi_identity_and_direct_hip3_block(self):
        now = 1796570000.0
        # 1) 同名条目即使其一 ctx 损坏仍须整体判重拦截；异常布尔/strictIsolated 必拦截。
        bad_meta = [
            {"universe": [
                {"name": "DUP", "szDecimals": 2},
                {"name": "DUP", "szDecimals": 2},
                {"name": "STRBOOL", "szDecimals": 2, "onlyIsolated": "true"},
                {"name": "STRICT", "szDecimals": 2, "marginMode": "strictIsolated"},
                {"name": "GOOD", "szDecimals": 2, "marginMode": "normal"},
            ]},
            [
                {"markPx": "10", "midPx": "10", "openInterest": "100", "dayNtlVlm": "1000", "funding": "0"},
                "corrupt_ctx",
                {"markPx": "10", "midPx": "10", "openInterest": "100", "dayNtlVlm": "1000", "funding": "0"},
                {"markPx": "10", "midPx": "10", "openInterest": "100", "dayNtlVlm": "1000", "funding": "0"},
                {"markPx": "10", "midPx": "10", "openInterest": "100", "dayNtlVlm": "1000", "funding": "0"},
            ],
        ]
        parsed = parse_hl_meta_and_ctxs(bad_meta, now)
        self.assertEqual(set(parsed), {"GOOD"})

        # 2) OI 构造校验合约身份：传入 ETH inst + BTC ctx 必拒。
        eth = Instrument(Market("hyperliquid", "future", "ETH"),
                         Spec("ETH", "USDC", "1", "0.0001", "0.001", "10", "1", None),
                         "HYPERLIQUID_FUTURE_ETH_USDC", "0.01", sz_decimals=4, price_grid_kind="hyperliquid")
        with self.assertRaisesRegex(ValueError, "hl_oi_identity_mismatch"):
            hl_open_interest_record(eth, {"coin": "BTC", "open_interest_usd": "1000000", "captured_at": now}, now)

        # 3) 直接向 mapped_instrument / WsBooks 传入冒号外仓 io:OAI 必拒。
        oai_market = Market("hyperliquid", "future", "io:OAI")
        oai_spec = Spec("io:OAI", "USDC", "1", "0.01", "0.01", "10", "1", None)
        with self.assertRaisesRegex(ValueError, "unsupported_market"):
            mapped_instrument(oai_market, oai_spec, "0.01", [_hl_rule("io:OAI", tag="")], sz_decimals=2)
        with self.assertRaisesRegex(ValueError, "unsupported_market"):
            ws.WsBooks([Instrument(oai_market, oai_spec, "HYPERLIQUID_FUTURE_io:OAI_USDC", "0.01")])


class HlMainCatalogAndSizingTests(unittest.TestCase):
    def test_catalog_blocks_hip3_external_delisted_isolated_and_missing_max_limit(self):
        now = 1796570000.0
        meta_data = _hl_meta_pair()
        rules = [
            _hl_rule("ETH", max_limit_size=None, tick_size="0.01", lot_size="0.0001", min_size="0.001"),
            _hl_rule("BTC", max_limit_size=None, tick_size="1", lot_size="0.00001", min_size="0.0001"),
            # PEPE 缺失 max_limit_size 字段（区别于合法 None）-> 必须 fail-closed 拒入！
            _hl_rule("PEPE", include_max_limit=False, tick_size="0.000001", lot_size="1", min_size="1"),
            # HIP-3 / 非空 tag / 外仓 io:OAI / 非全仓 -> 全部严禁进入！
            _hl_rule("xyz:NVDA", tag="xyz"),
            _hl_rule("io:OAI", tag="io"),
            _hl_rule("ETH", tag="xyz"),  # 不同名但验证 tag!="" 过滤：单独另测 tag="para"
            _hl_rule("DELISTED"),
            _hl_rule("ISOLATED"),
        ]
        # 单独去除重复 ETH symbol 后验证：
        rules = [r for r in rules if not (r["symbol"] == "HYPERLIQUID_FUTURE_ETH_USDC" and r["tag"] == "xyz")]
        rules.append(dict(_hl_rule("SOL", tag="para")))
        insts = hl_catalog_instruments(meta_data, rules, now)
        self.assertEqual(set(insts), {"hyperliquid|future|ETH", "hyperliquid|future|BTC"})
        eth = insts["hyperliquid|future|ETH"]
        self.assertIsNone(eth.spec.max_qty)
        self.assertEqual(eth.spec.quote, "USDC")
        self.assertEqual(eth.sz_decimals, 4)
        self.assertEqual(eth.price_grid_kind, "hyperliquid")
        # 往返序列化保留 sz_decimals / price_grid_kind / max_qty=None。
        reloaded = Instrument.load(eth.dump())
        self.assertEqual(reloaded, eth)
        self.assertEqual(limit_price("2500.05", "buy", eth.tick, bps=3, grid=eth.price_grid()), "2500.9")
        self.assertEqual(reduction_limit_price("2500.05", "sell", eth.tick, bps=3, grid=eth.price_grid()), "2499.2")

        # 验证普通 CEX 绝不允许 max_limit_size=None 或 USDC。
        bn_market = Market("binance", "future", "ETHUSDT")
        bn_spec = Spec("ETH", "USDT", "1", "0.001", "0.001", "5", "1", "1000")
        with self.assertRaisesRegex(ValueError, "invalid_crossex_rule"):
            mapped_instrument(bn_market, bn_spec, "0.01", [{
                "symbol": "BINANCE_FUTURE_ETH_USDT", "exchange_type": "BINANCE", "business_type": "FUTURE",
                "state": "live", "delist_time": "0", "tag": "", "support_cross": "true",
                "lot_size": "0.001", "min_size": "0.001", "min_notional": "5", "tick_size": "0.01",
                "max_limit_size": None,
            }])
        with self.assertRaisesRegex(ValueError, "unsupported_spec"):
            validate_spec(eth.spec, eth.market, allow_usdc=False, allow_unbounded_max_qty=True)

        # 验证 size_plan 对 max_qty=None 的双腿（不伪造 1E30）严格受限于有限程序风控预算。
        btc = insts["hyperliquid|future|BTC"]
        other_hl = replace(eth, market=Market("lighter", "future", "ETH"), symbol="LIGHTER_FUTURE_ETH_USDC", price_grid_kind=None)
        books = [
            Book([["2500.0", "10"]], [["2500.1", "10"]], now, now),
            Book([["2510.0", "10"]], [["2510.1", "10"]], now, now),
        ]
        ois = [
            hl_open_interest_record(eth, parse_hl_meta_and_ctxs(meta_data, now)["ETH"], now),
            {"unit_verified": True, "market_key": other_hl.market.key, "at": now, "usd": "5000000"},
        ]
        cfg = {k: r["default"] for k, r in SCHEMA.items()}
        cfg["order_usd_max"] = 50
        plan = size_plan([eth, other_hl], books, ois, cfg, remaining_total=300, now=now)
        self.assertNotIn("exchange_max", plan["constraints"])
        self.assertLessEqual(dec(plan["quantity"]) * dec(plan["limits"][0]), dec("50"))
        self.assertTrue(eth.price_grid().accept(plan["limits"][0]))
        self.assertGreater(dec(btc.tick), 0)

    def test_hl_public_rest_parsers_funding_history_48h_and_tickers(self):
        now = 1796570000.0
        meta_data = _hl_meta_pair()
        parsed = parse_hl_meta_and_ctxs(meta_data, now)
        self.assertEqual(set(parsed), {"ETH", "BTC", "PEPE"})
        snap = hl_current_funding_snapshot(parsed["ETH"], now)
        self.assertEqual(snap["interval"], HL_FUNDING_INTERVAL)
        self.assertGreater(snap["next"], now)
        self.assertLessEqual(snap["next"] - now, 3600.0)

        payload = hl_funding_history_payload("ETH", now)
        self.assertEqual(payload["type"], "fundingHistory")
        self.assertEqual(payload["coin"], "ETH")
        self.assertEqual(payload["startTime"], int((now - 48 * 3600) * 1000))
        with self.assertRaisesRegex(ValueError, "hl_history_window_too_short"):
            hl_funding_history_payload("ETH", now, lookback_seconds=24 * 3600)

        # 36 小时 1h 结算记录应完整通过 funding_window 24h 左锚校验。
        last_hour = int(now // 3600) * 3600
        rows = [{"coin": "ETH", "fundingRate": "0.00001", "time": (last_hour - h * 3600) * 1000} for h in range(36)]
        series = parse_hl_funding_history("ETH", rows, now)
        win = funding_window(series, snap, now, now)
        self.assertTrue(win["history_ok"])

        # REST l2Book 解析与非交叉校验。
        book = parse_hl_l2_book("ETH", {
            "coin": "ETH",
            "time": int(now * 1000),
            "levels": [
                [{"px": "2500.1", "sz": "2.5", "n": 3}, {"px": "2500.0", "sz": "5.0", "n": 4}],
                [{"px": "2500.2", "sz": "3.0", "n": 2}, {"px": "2500.3", "sz": "6.0", "n": 5}],
            ],
        }, now)
        self.assertEqual(book.bids[0], ["2500.1", "2.5"])
        self.assertEqual(book.asks[0], ["2500.2", "3.0"])
        with self.assertRaisesRegex(ValueError, "hl_book_crossed"):
            parse_hl_l2_book("ETH", {
                "coin": "ETH", "time": int(now * 1000),
                "levels": [[{"px": "2500.5", "sz": "1"}], [{"px": "2500.2", "sz": "1"}]],
            }, now)

        insts = hl_catalog_instruments(meta_data, [_hl_rule("ETH")], now)
        quotes = hl_ticker_quotes(insts.values(), meta_data, now)
        self.assertEqual(quotes["hyperliquid|future|ETH"]["quote"], "USDC")
        self.assertEqual(quotes["hyperliquid|future|ETH"]["volume"], "50000000")


class HlWsProtocolTests(unittest.TestCase):
    def _hl_inst(self, coin="ETH"):
        return Instrument(
            Market("hyperliquid", "future", coin),
            Spec(coin, "USDC", "1", "0.0001", "0.001", "10", "1", None),
            f"HYPERLIQUID_FUTURE_{coin}_USDC",
            "0.01",
            sz_decimals=4,
            price_grid_kind="hyperliquid",
        )

    def _l2_frame(self, coin, stamp_ms, bid="2500.1", ask="2500.2"):
        return {
            "channel": "l2Book",
            "data": {
                "coin": coin,
                "time": stamp_ms,
                "levels": [
                    [{"px": bid, "sz": "2.5", "n": 1}],
                    [{"px": ask, "sz": "3.0", "n": 1}],
                ],
            },
        }

    def test_hl_ws_ack_barrier_snapshot_heartbeat_and_unsubscribe(self):
        eth = self._hl_inst("ETH")
        engine = ws.WsBooks([eth])
        feed = feed_for(engine, eth)
        sub_cmd, = feed.wire.commands()
        self.assertEqual(sub_cmd, {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "ETH", "fast": True}})

        now = time.time()
        stamp = int(now * 1000)
        # ACK 前推送数据必须被拦截。
        deliver(feed, self._l2_frame("ETH", stamp), now)
        self.assertEqual(engine.read_books([eth], now), (None, "book_epoch"))

        # subscriptionResponse ACK 后仍须等待真实快照。
        deliver(feed, {"channel": "subscriptionResponse", "data": sub_cmd}, now)
        self.assertEqual(engine.read_books([eth], now), (None, "book_epoch"))

        # 收到合法 l2Book 快照上线。
        deliver(feed, self._l2_frame("ETH", stamp), now + 0.05)
        books, token = engine.read_books([eth], now + 0.05)
        self.assertEqual(books[0].bids[0], ["2500.1", "2.5"])
        self.assertEqual(token.epochs[0], ("hyperliquid|future|ETH", 1, 0))

        # 时间戳回退不续命、不覆写。
        deliver(feed, self._l2_frame("ETH", stamp - 5, bid="2499.0"), now + 0.2)
        self.assertEqual(engine.read_books([eth], now + 0.2)[0][0].bids[0], ["2500.1", "2.5"])

        # 心跳 ping/pong。
        feed.heartbeat(feed.last_rx + 25.0)
        self.assertEqual(feed.wire.commands()[-1], {"method": "ping"})
        deliver(feed, {"channel": "pong"}, now + 0.3)
        self.assertIsNone(feed.ping_due)

        # 退订屏障：发 unsubscribe 后未 ACK 前残帧不可复活，ACK 后自动回收槽位。
        engine.unsubscribe(eth.market.key)
        feed.sync()
        unsub_cmd = feed.wire.commands()[-1]
        self.assertEqual(unsub_cmd, {"method": "unsubscribe", "subscription": {"type": "l2Book", "coin": "ETH", "fast": True}})
        deliver(feed, self._l2_frame("ETH", stamp + 50), now + 0.4)
        self.assertEqual(engine.read_books([eth], now + 0.4), (None, "inactive_book"))
        deliver(feed, {"channel": "subscriptionResponse", "data": unsub_cmd}, now + 0.5)
        self.assertEqual(engine.read_books([eth], now + 0.5), (None, "unknown_market"))


if __name__ == "__main__":
    unittest.main()

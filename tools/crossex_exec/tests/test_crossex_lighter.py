"""WP2.4 验收：Lighter 独立目录/路由/OI、REST 盘口禁开、精确资费单位换算、begin_nonce WS 状态机与 WAF 退避隔离。"""
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest

from tools.fill_sim.core import Market, Spec, dec
from tools.crossex_exec.lighter_public import (
    LIGHTER_WS_URL,
    LighterWafCircuitBreaker,
    forbid_lighter_rest_book_for_open,
    lighter_catalog_instruments,
    lighter_open_interest_record,
    lighter_ticker_quotes,
    parse_lighter_current_funding,
    parse_lighter_funding_history,
    parse_lighter_order_book_details,
)
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec import ws_books


def _details_payload():
    return {
        "code": 200,
        "order_book_details": [
            {
                "symbol": "ETH",
                "market_id": 0,
                "market_type": "perp",
                "status": "active",
                "supported_size_decimals": 4,
                "supported_price_decimals": 2,
                "min_base_amount": "0.005",
                "min_quote_amount": "10",
                "last_trade_price": "2500.50",
                "daily_quote_token_volume": "12345678.90",
                "open_interest": "4000",
            },
            {
                "symbol": "BTC",
                "market_id": 1,
                "market_type": "perp",
                "status": "active",
                "supported_size_decimals": 5,
                "supported_price_decimals": 1,
                "min_base_amount": "0.0002",
                "min_quote_amount": "10",
                "last_trade_price": "80000.0",
                "daily_quote_token_volume": "50000000",
                "open_interest": "500",
            },
            # 重复 symbol：两行必须同时剔除！
            {
                "symbol": "DUP", "market_id": 10, "market_type": "perp", "status": "active",
                "supported_size_decimals": 2, "supported_price_decimals": 2,
                "min_base_amount": "1", "min_quote_amount": "10", "last_trade_price": "10",
                "daily_quote_token_volume": "100000", "open_interest": "100",
            },
            {
                "symbol": "DUP", "market_id": 11, "market_type": "perp", "status": "inactive",
                "supported_size_decimals": 2, "supported_price_decimals": 2,
                "min_base_amount": "1", "min_quote_amount": "10", "last_trade_price": "10",
                "daily_quote_token_volume": "100000", "open_interest": "100",
            },
            # 非 perp 现货行：必须剔除！
            {
                "symbol": "SOL", "market_id": 20, "market_type": "spot", "status": "active",
                "supported_size_decimals": 2, "supported_price_decimals": 2,
                "min_base_amount": "0.1", "min_quote_amount": "10", "last_trade_price": "150",
                "daily_quote_token_volume": "1000000", "open_interest": "0",
            },
        ],
    }


def _crossex_rules():
    return [
        {
            "symbol": "LIGHTER_FUTURE_ETH_USDC",
            "exchange_type": "LIGHTER",
            "business_type": "FUTURE",
            "state": "live",
            "delist_time": "0",
            "tag": "",
            "support_cross": "true",
            "lot_size": "0.0001",
            "min_size": "0.005",
            "min_notional": "10",
            "tick_size": "0.01",
            "max_limit_size": None,
        },
        {
            "symbol": "LIGHTER_FUTURE_BTC_USDC",
            "exchange_type": "LIGHTER",
            "business_type": "FUTURE",
            "state": "live",
            "delist_time": "0",
            "tag": "subdex",  # 非空 tag 必拒！
            "support_cross": "true",
            "lot_size": "0.00001",
            "min_size": "0.0002",
            "min_notional": "10",
            "tick_size": "0.1",
            "max_limit_size": None,
        },
    ]


class _FakeWire:
    def __init__(self):
        self.sent = []
        self.rx_seq = 0

    def queue(self, opcode, payload, *, priority=False, on_sent=None):
        self.sent.append((opcode, payload, priority))
        if on_sent is not None:
            on_sent()


class LighterPublicAndFundingTests(unittest.TestCase):
    def test_catalog_routing_isolation_oi_tickers_and_rest_book_forbidden(self):
        now = 1796570000.0
        cat = parse_lighter_order_book_details(_details_payload(), now)
        self.assertEqual(set(cat), {"ETH", "BTC"})
        self.assertNotIn("DUP", cat)
        self.assertNotIn("SOL", cat)

        insts, routing = lighter_catalog_instruments(_details_payload(), _crossex_rules(), now)
        # BTC 因 tag="subdex" 被严格阻断，仅 ETH 通过交集映射；且 market_id=0 严格在路由表而不在 raw_symbol/identity！
        self.assertEqual(list(insts.keys()), ["lighter|future|ETH"])
        eth = insts["lighter|future|ETH"]
        self.assertEqual(eth.symbol, "LIGHTER_FUTURE_ETH_USDC")
        self.assertEqual(eth.market.raw_symbol, "ETH")
        self.assertIsNone(eth.spec.max_qty)
        self.assertEqual(routing, {"by_symbol": {"ETH": 0}, "by_market_id": {0: "ETH"}})

        # OI 身份校验与名义额计算 (4000 * 2500.50 = 10,002,000)，显式标明 last_trade_price 估值基准。
        oi = lighter_open_interest_record(_details_payload(), eth, now)
        self.assertEqual(dec(oi["oi_usd"]), dec("10002000.00"))
        self.assertEqual(oi["valuation_basis"], "last_trade_price")
        self.assertEqual(oi["market_id"], 0)
        wrong_inst = Instrument(Market("hyperliquid", "future", "ETH"), eth.spec, "HYPERLIQUID_FUTURE_ETH_USDC", "0.01")
        with self.assertRaisesRegex(ValueError, "lighter_oi_identity_mismatch"):
            lighter_open_interest_record(_details_payload(), wrong_inst, now)

        # 缺失 market_type / min_quote_amount 或单行数值溢出隔离，不得中断有效合约。
        bad_rows = _details_payload()
        bad_rows["order_book_details"].extend([
            {"symbol": "NOMT", "market_id": 30, "status": "active",
             "supported_size_decimals": 2, "supported_price_decimals": 2,
             "min_base_amount": "1", "min_quote_amount": "10", "last_trade_price": "10",
             "daily_quote_token_volume": "100", "open_interest": "10"},
            {"symbol": "NOMQ", "market_id": 31, "market_type": "perp", "status": "active",
             "supported_size_decimals": 2, "supported_price_decimals": 2,
             "min_base_amount": "1", "last_trade_price": "10",
             "daily_quote_token_volume": "100", "open_interest": "10"},
            {"symbol": "OVF", "market_id": 32, "market_type": "perp", "status": "active",
             "supported_size_decimals": 2, "supported_price_decimals": 2,
             "min_base_amount": "1", "min_quote_amount": "10", "last_trade_price": "1e999999",
             "daily_quote_token_volume": "100", "open_interest": "1e999999"},
        ])
        cat2 = parse_lighter_order_book_details(bad_rows, now)
        self.assertEqual(set(cat2), {"ETH", "BTC"})

        # 24h 行情快照。
        tickers = lighter_ticker_quotes(_details_payload(), now)
        self.assertEqual(dec(tickers["lighter|future|ETH"]["volume"]), dec("12345678.90"))
        self.assertEqual(tickers["lighter|future|ETH"]["price_basis"], "last_trade_price")

        # REST orderBookOrders 缺少交易所时间戳，严禁用于开仓！
        with self.assertRaisesRegex(ValueError, "lighter_rest_book_forbidden_for_open"):
            forbid_lighter_rest_book_for_open()

    def test_funding_unit_conversions_8h_div_8_and_1h_pct_div_100_with_direction(self):
        now = 1796572800.0 + 123.0  # 整点后 123s (1796572800 % 3600 == 0)
        # /api/v1/funding-rates：混含 binance/bybit/lighter，仅取 exchange == "lighter" 且 ÷ 8！
        rates_payload = {
            "code": 200,
            "funding_rates": [
                {"market_id": 0, "exchange": "binance", "symbol": "ETH", "rate": "0.0008"},
                {"market_id": 0, "exchange": "lighter", "symbol": "ETH", "rate": "0.000096"},
                {"market_id": 0, "exchange": "bybit", "symbol": "ETH", "rate": "-0.0004"},
            ],
        }
        cur = parse_lighter_current_funding(rates_payload, "ETH", now, expected_market_id=0)
        self.assertEqual(dec(cur["rate"]), dec("0.000012"))  # 0.000096 / 8
        self.assertEqual(cur["interval"], 3600)
        self.assertEqual(cur["next"], 1796576400.0)
        with self.assertRaisesRegex(ValueError, "lighter_funding_market_id_mismatch"):
            parse_lighter_current_funding(rates_payload, "ETH", now, expected_market_id=9)

        # 重复 lighter 行必须 fail-closed！
        dup_payload = {
            "code": 200,
            "funding_rates": [
                {"market_id": 0, "exchange": "lighter", "symbol": "ETH", "rate": "0.000096"},
                {"market_id": 0, "exchange": "lighter", "symbol": "ETH", "rate": "0.000080"},
            ],
        }
        with self.assertRaisesRegex(ValueError, "lighter_funding_missing_or_ambiguous"):
            parse_lighter_current_funding(dup_payload, "ETH", now)

        # /api/v1/fundings?resolution=1h：无符号 1h 百分比 ÷ 100 + direction 赋符号！
        base_ts = int(now) // 3600 * 3600
        hist_rows = []
        for h in range(24):
            hist_rows.append({
                "timestamp": base_ts - h * 3600,
                "rate": "0.0020" if h == 0 else "0.0010",  # 0.0020% = 0.000020
                "direction": "short" if h % 2 else "long",
            })
        hist = parse_lighter_funding_history({"code": 200, "resolution": "1h", "fundings": hist_rows}, now)
        self.assertTrue(hist["history_ok"])
        self.assertEqual(dec(hist["max_abs_24h"]), dec("0.000020"))
        # 检查符号：h=0 -> long -> +0.000020；h=1 -> short -> -0.000010
        by_ts = dict(hist["samples"])
        self.assertEqual(dec(by_ts[base_ts]), dec("0.000020"))
        self.assertEqual(dec(by_ts[base_ts - 3600]), dec("-0.000010"))

        # 非法 direction 或负数 raw rate 必须拒绝！
        with self.assertRaisesRegex(ValueError, "lighter_funding_direction_invalid"):
            parse_lighter_funding_history(
                {"code": 200, "resolution": "1h", "fundings": [{"timestamp": base_ts, "rate": "0.01", "direction": "both"}]},
                now,
            )
        with self.assertRaisesRegex(ValueError, "lighter_funding_rate_sign_invalid"):
            parse_lighter_funding_history(
                {"code": 200, "resolution": "1h", "fundings": [{"timestamp": base_ts, "rate": "-0.01", "direction": "long"}]},
                now,
            )
        # 非整点时间戳（1 分钟内 24 个秒级点）、未来时间戳与 bool min_points 必须拒绝！
        with self.assertRaisesRegex(ValueError, "lighter_funding_ts_unaligned"):
            parse_lighter_funding_history(
                {"code": 200, "resolution": "1h", "fundings": [
                    {"timestamp": base_ts + 1 + i, "rate": "0.001", "direction": "long"} for i in range(24)
                ]},
                now,
            )
        with self.assertRaisesRegex(ValueError, "lighter_funding_future_ts"):
            parse_lighter_funding_history(
                {"code": 200, "resolution": "1h", "fundings": [{"timestamp": base_ts + 3600, "rate": "0.001", "direction": "long"}]},
                now,
            )
        with self.assertRaisesRegex(ValueError, "lighter_funding_min_points_invalid"):
            parse_lighter_funding_history({"code": 200, "resolution": "1h", "fundings": hist_rows}, now, min_points_24h=True)
        # 缺掉 24h 内 1 个整点 -> history_ok 必为 False！
        hist_missing_1h = parse_lighter_funding_history(
            {"code": 200, "resolution": "1h", "fundings": hist_rows[:-1]}, now,
        )
        self.assertFalse(hist_missing_1h["history_ok"])

    def test_waf_circuit_breaker_exponential_backoff_and_reset(self):
        cb = LighterWafCircuitBreaker(base_backoff_s=5.0, max_backoff_s=60.0)
        self.assertFalse(cb.is_open(100.0))
        self.assertTrue(cb.is_open(float("nan")))  # NaN 时钟 fail-closed
        u1 = cb.record_failure(100.0, status_code=403)
        self.assertEqual(u1, 105.0)
        self.assertTrue(cb.is_open(104.9))
        self.assertFalse(cb.is_open(105.0))
        # 坏 retry_after_s 不得抛错或跳过冷却，回退指数退避（第 2 次 10s）。
        u2 = cb.record_failure(105.0, status_code=429, retry_after_s="bad")
        self.assertEqual(u2, 115.0)
        # 合法大额服务端 Retry-After=900 绝不被本地 max_backoff_s=60 截短！
        u3 = cb.record_failure(115.0, status_code=429, retry_after_s=900.0)
        self.assertEqual(u3, 1015.0)
        self.assertEqual(cb.status(120.0)["last_status_code"], 429)
        cb.record_success()
        self.assertFalse(cb.is_open(120.0))
        self.assertEqual(cb.consecutive_failures, 0)


class LighterWsExactNonceStateMachineTests(unittest.TestCase):
    def _frame(self, payload, now=1796570000.0):
        return SimpleNamespace(
            opcode=1,
            data=json.dumps(payload),
            received_at=now,
            mono_at=now,
            rx_seq=1,
            start_rx_seq=1,
        )

    def test_lighter_ws_connected_snapshot_exact_begin_nonce_gap_and_ping_pong(self):
        self.assertEqual(ws_books.DEX_WS_URLS["lighter"], LIGHTER_WS_URL)
        self.assertNotIn("lighter", ws_books.URLS)  # 保持 legacy 6 所 URLS 绝对纯净！

        now = 1796570000.0
        insts, routing = lighter_catalog_instruments(_details_payload(), _crossex_rules(), now)
        eth = insts["lighter|future|ETH"]
        # 构造与热更新共用严格唯一性校验：重复 market_id 必拒！
        with self.assertRaisesRegex(ValueError, "invalid_lighter_market_ids"):
            ws_books.WsBooks([eth], lighter_market_ids={"ETH": 0, "BTC": 0})
        books = ws_books.WsBooks([eth], lighter_market_ids=routing["by_symbol"])
        shard = books._shards[0]
        wire = _FakeWire()
        feed = ws_books._Feed(books, shard, wire, epoch=1)
        shard.active = feed

        # 非规范 channel（如前导零或 Unicode 上标数字）必须忽略而不路由。
        self.assertIsNone(feed._lighter_raw_from_channel("order_book:00"))
        self.assertIsNone(feed._lighter_raw_from_channel("order_book:\u00b2"))

        # 1. 连接初建尚未收到 connected 前不发 subscribe！
        feed.sync()
        self.assertEqual(wire.sent, [])

        # 2. 收到 {"type": "connected"} 后立即订阅 order_book/0！
        feed.handle(self._frame({"type": "connected"}, now))
        self.assertEqual(len(wire.sent), 1)
        self.assertEqual(json.loads(wire.sent[0][1]), {"type": "subscribe", "channel": "order_book/0"})

        # 3a. 畸形首次快照（穿价）不得置 ack=True，必须保持未确认并触发 _gap！
        bad_snap = {
            "type": "subscribed/order_book", "channel": "order_book:0", "offset": 99,
            "order_book": {
                "code": 0, "offset": 99, "nonce": 499, "last_updated_at": int(now * 1_000_000),
                "bids": [{"price": "2505.00", "size": "1.0"}], "asks": [{"price": "2500.00", "size": "1.0"}],
            },
        }
        feed.handle(self._frame(bad_snap, now))
        self.assertFalse(feed.states["ETH"].ack)
        # 模拟 unsub 完成并重新进入等待订阅态。
        feed.handle(self._frame({"type": "unsubscribed/order_book", "channel": "order_book:0"}, now))
        self.assertFalse(feed.states["ETH"].ack)

        # 3b. 收到合法 subscribed/order_book 全量快照（含微秒 last_updated_at）：校验通过后一次性 ACK 并发布盘口！
        snap_msg = {
            "type": "subscribed/order_book",
            "channel": "order_book:0",
            "offset": 100,
            "order_book": {
                "code": 0,
                "offset": 100,
                "nonce": 500,
                "last_updated_at": int(now * 1_000_000),
                "bids": [{"price": "2500.00", "size": "2.5"}, {"price": "2499.50", "size": "5.0"}],
                "asks": [{"price": "2500.50", "size": "3.0"}, {"price": "2501.00", "size": "4.0"}],
            },
        }
        feed.handle(self._frame(snap_msg, now))
        state = feed.states["ETH"]
        self.assertTrue(state.ack)
        self.assertEqual(state.last_u, 500)
        self.assertEqual(state.last_seq, 100)
        self.assertEqual(state.view.bids[0], (dec("2500.00"), dec("2.5")))
        self.assertEqual(state.view.asks[0], (dec("2500.50"), dec("3.0")))
        self.assertAlmostEqual(state.view.exchange_at, now, places=2)

        # 4. 收到精确衔接的 update/order_book (begin_nonce == 500 -> nonce == 501)：
        # 绝对量替换 (2500.00 -> 0 删除) 并新增 2500.20！
        delta_ok = {
            "type": "update/order_book",
            "channel": "order_book:0",
            "offset": 101,
            "order_book": {
                "offset": 101,
                "begin_nonce": 500,
                "nonce": 501,
                "last_updated_at": int((now + 0.1) * 1_000_000),
                "bids": [{"price": "2500.00", "size": "0"}, {"price": "2500.20", "size": "1.5"}],
                "asks": [{"price": "2500.50", "size": "4.2"}],
            },
        }
        feed.handle(self._frame(delta_ok, now + 0.1))
        self.assertEqual(state.last_u, 501)
        self.assertEqual(state.view.bids[0], (dec("2500.20"), dec("1.5")))
        self.assertEqual(state.view.asks[0], (dec("2500.50"), dec("4.2")))

        # 5. 服务端 ping -> 立刻回复 {"type":"pong"}。
        before_n = len(wire.sent)
        feed.handle(self._frame({"type": "ping"}, now + 0.2))
        self.assertEqual(json.loads(wire.sent[before_n][1]), {"type": "pong"})

        # 6a. 同版本冲突重放（begin_nonce == nonce == 501, offset == 101 但 bids 非空）必须触发 _gap！
        delta_conflict = {
            "type": "update/order_book", "channel": "order_book:0", "offset": 101,
            "order_book": {
                "offset": 101, "begin_nonce": 501, "nonce": 501,
                "last_updated_at": int((now + 0.25) * 1_000_000),
                "bids": [{"price": "2500.30", "size": "1.0"}], "asks": [],
            },
        }
        feed.handle(self._frame(delta_conflict, now + 0.25))
        self.assertTrue(feed.states["ETH"].unsub_pending)
        self.assertIsNone(feed.states["ETH"].view)

        # 恢复后再测运行态重复 subscribed/order_book 与动态 market_id 换号隔离！
        feed.handle(self._frame({"type": "unsubscribed/order_book", "channel": "order_book:0"}, now + 0.3))
        feed.handle(self._frame(snap_msg, now + 0.35))
        self.assertTrue(feed.states["ETH"].ack)
        # 运行态重复快照必须触发 _gap，绝不静默覆盖！
        feed.handle(self._frame(snap_msg, now + 0.4))
        self.assertTrue(feed.states["ETH"].unsub_pending)
        self.assertIsNone(feed.states["ETH"].view)

        # 动态换号 ETH: 0 -> 9：立刻撤销旧盘口且 sync() 抛出 EOFError 强制重连彻底隔离旧流！
        feed.handle(self._frame({"type": "unsubscribed/order_book", "channel": "order_book:0"}, now + 0.45))
        feed.handle(self._frame(snap_msg, now + 0.5))
        self.assertIsNotNone(feed.states["ETH"].view)
        books.set_lighter_market_ids({"ETH": 9})
        self.assertIsNone(feed.states["ETH"].view)
        with self.assertRaisesRegex(EOFError, "lighter_routing_changed"):
            feed.sync()


if __name__ == "__main__":
    unittest.main()

"""WP2.5a 单元测试：Hyperliquid-main 与 Lighter 的 MarketData / PublicStore / Prewarmer 运行时接入。"""
from email.message import Message
import unittest
from urllib.error import HTTPError

from tools.fill_sim.core import Market, Spec, dec
from tools.fill_sim.network import Limiter, PublicClient
from tools.crossex_exec.market import MarketData, _parse_instrument_oi, lighter_funding_history_url
from tools.crossex_exec.open_interest import is_oi_routed
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.prewarm import Prewarmer
from tools.crossex_exec.public_store import quote_for_exchange
from tools.crossex_exec.storage import Store


def _rules():
    return [
        {
            "symbol": "BINANCE_FUTURE_BTC_USDT",
            "exchange_type": "BINANCE",
            "business_type": "FUTURE",
            "state": "live",
            "delist_time": "0",
            "tag": "",
            "support_cross": "true",
            "lot_size": "0.001",
            "min_size": "0.001",
            "min_notional": "5",
            "tick_size": "0.1",
            "max_limit_size": "100",
        },
        {
            "symbol": "HYPERLIQUID_FUTURE_BTC_USDC",
            "exchange_type": "HYPERLIQUID",
            "business_type": "FUTURE",
            "state": "live",
            "delist_time": "0",
            "tag": "",
            "support_cross": "true",
            "lot_size": "0.001",
            "min_size": "0.001",
            "min_notional": "10",
            "tick_size": "0.1",
            "max_limit_size": None,
        },
        {
            "symbol": "HYPERLIQUID_FUTURE_xyz:EWJ_USDC",
            "exchange_type": "HYPERLIQUID",
            "business_type": "FUTURE",
            "state": "live",
            "delist_time": "0",
            "tag": "xyz",
            "support_cross": "true",
            "lot_size": "0.01",
            "min_size": "0.01",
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
            "tag": "",
            "support_cross": "true",
            "lot_size": "0.001",
            "min_size": "0.001",
            "min_notional": "10",
            "tick_size": "0.1",
            "max_limit_size": None,
        },
    ]


def _hl_meta():
    return [
        {
            "universe": [
                {"name": "BTC", "szDecimals": 3, "maxLeverage": 50},
                {"name": "xyz:EWJ", "szDecimals": 2, "maxLeverage": 10},
                {"name": "ISO", "szDecimals": 2, "onlyIsolated": True},
            ]
        },
        [
            {"markPx": "100000", "midPx": "100005", "openInterest": "500", "dayNtlVlm": "50000000", "funding": "0.0001"},
            {"markPx": "50", "midPx": "50", "openInterest": "100", "dayNtlVlm": "1000000", "funding": "0.0001"},
            {"markPx": "10", "midPx": "10", "openInterest": "100", "dayNtlVlm": "1000000", "funding": "0.0001"},
        ],
    ]


def _lighter_details():
    return {
        "code": 200,
        "order_book_details": [
            {
                "symbol": "BTC",
                "market_id": 7,
                "market_type": "perp",
                "status": "active",
                "supported_size_decimals": 3,
                "supported_price_decimals": 1,
                "min_base_amount": "0.001",
                "min_quote_amount": "10",
                "last_trade_price": "100200",
                "daily_quote_token_volume": "25000000",
                "open_interest": "200",
            }
        ],
    }


def _lighter_funding_rates():
    return {
        "code": 200,
        "funding_rates": [
            {"exchange": "lighter", "symbol": "BTC", "market_id": 7, "rate": "0.0008"},
            {"exchange": "binance", "symbol": "BTC", "market_id": 7, "rate": "0.0001"},
        ],
    }


def _hl_funding_history(now):
    last_h = int(now) // 3600 * 3600
    return [{"coin": "BTC", "time": (last_h - h * 3600) * 1000, "fundingRate": "0.0001"} for h in range(40)]


def _lighter_funding_history(now, *, drop_gap=False):
    last_h = int(now) // 3600 * 3600
    rows = []
    for h in range(36):
        if drop_gap and h in (3, 4, 5):
            continue
        rows.append({
            "timestamp": last_h - h * 3600,
            "rate": "0.01",
            "direction": "long" if h % 2 == 0 else "short",
        })
    return {"code": 200, "resolution": "1h", "fundings": rows}


def _make_public_client(responses, clock):
    calls = []
    tick = [0.0]

    def limiter_clock():
        tick[0] += 2.0
        return tick[0]

    def transport(url, **kwargs):
        calls.append(url)
        for prefix, val in responses.items():
            if url.startswith(prefix):
                return val() if callable(val) else val
        raise ValueError(f"unexpected_url:{url}")

    client = PublicClient(Limiter(clock=limiter_clock), transport=transport)
    client.calls = calls
    return client


class TestWP25aDataAndPrewarm(unittest.TestCase):
    def setUp(self):
        self.now = 1_796_580_000.0
        self.store = Store(":memory:")
        self.hl_calls = []
        self.lighter_calls = []

    def tearDown(self):
        self.store.close()

    def _set_flags(self, *, hl=0, lighter=0):
        self.store.set_meta("runtime_config", {"version": 1, "values": {
            "hl_data_enabled": hl,
            "lighter_data_enabled": lighter,
        }})

    def _make_market(self, *, client_map=None, hl_fn=None, lighter_fn=None):
        default_map = {
            "https://api.gateio.ws/api/v4/crossex/rule/symbols": _rules(),
            "https://fapi.binance.com/fapi/v1/exchangeInfo": {
                "symbols": [{
                    "symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT",
                    "contractType": "PERPETUAL", "status": "TRADING",
                    "underlyingType": "COIN", "underlyingSubType": ["LAYER1"],
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "100"},
                        {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    ],
                }]
            },
            "https://fapi.binance.com/fapi/v1/ticker/24hr": [
                {"symbol": "BTCUSDT", "quoteVolume": "90000000", "closeTime": int(self.now * 1000)}
            ],
            "https://fapi.binance.com/fapi/v1/ticker/bookTicker": [
                {"symbol": "BTCUSDT", "bidPrice": "99999", "askPrice": "100001", "time": int(self.now * 1000)}
            ],
        }
        if client_map:
            default_map.update(client_map)
        client = _make_public_client(default_map, lambda: self.now)

        def dex_post(url, payload, timeout=10.0):
            self.hl_calls.append((url, payload))
            if hl_fn is not None:
                return hl_fn(payload)
            if payload.get("type") == "metaAndAssetCtxs":
                return _hl_meta()
            if payload.get("type") == "fundingHistory":
                return _hl_funding_history(self.now)
            if payload.get("type") == "l2Book":
                return {
                    "coin": payload["coin"],
                    "time": int(self.now * 1000),
                    "levels": [[{"px": "100000", "sz": "1"}], [{"px": "100010", "sz": "1"}]],
                }
            raise ValueError("unknown_hl_payload")

        def dex_get(url, timeout=10.0):
            self.lighter_calls.append(url)
            if lighter_fn is not None:
                return lighter_fn(url)
            if "orderBookDetails" in url:
                return _lighter_details()
            if "funding-rates" in url:
                return _lighter_funding_rates()
            if "/fundings?" in url:
                return _lighter_funding_history(self.now)
            raise ValueError("unknown_lighter_url")

        m = MarketData(self.store, clock=lambda: self.now, client=client, dex_post=dex_post, dex_get=dex_get)
        return m, client

    def test_default_switches_off_zero_dex_calls(self):
        market, _ = self._make_market()
        try:
            mapped = market.bootstrap()
            self.assertIn("binance|future|BTCUSDT", mapped)
            self.assertNotIn("hyperliquid|future|BTC", mapped)
            self.assertNotIn("lighter|future|BTC", mapped)
            self.assertEqual(self.hl_calls, [])
            self.assertEqual(self.lighter_calls, [])
            rows = market.refresh_tickers()
            self.assertIn("binance|future|BTCUSDT", rows)
            self.assertEqual(self.hl_calls, [])
            self.assertEqual(self.lighter_calls, [])
        finally:
            market.close()

    def test_hl_and_lighter_bootstrap_tickers_and_v1_isolation(self):
        self._set_flags(hl=1, lighter=1)
        market, _ = self._make_market()
        try:
            mapped = market.bootstrap()
            self.assertIn("hyperliquid|future|BTC", mapped)
            self.assertNotIn("hyperliquid|future|xyz:EWJ", mapped)
            self.assertNotIn("hyperliquid|future|ISO", mapped)
            self.assertIn("lighter|future|BTC", mapped)
            self.assertEqual(market.lighter_routing(), {"BTC": 7})
            self.assertEqual(mapped["lighter|future|BTC"].market.raw_symbol, "BTC")
            self.assertEqual(mapped["lighter|future|BTC"].symbol, "LIGHTER_FUTURE_BTC_USDC")

            rows = market.refresh_tickers()
            self.assertEqual(rows["hyperliquid|future|BTC"]["quote"], "USDC")
            self.assertEqual(rows["lighter|future|BTC"]["quote"], "USDC")
            self.assertEqual(rows["lighter|future|BTC"]["price_basis"], "last_trade_price")
            stored = self.store.market_tickers(["hyperliquid|future|BTC", "lighter|future|BTC", "binance|future|BTCUSDT"])
            self.assertEqual(stored["hyperliquid|future|BTC"]["quote"], "USDC")
            self.assertEqual(stored["lighter|future|BTC"]["quote"], "USDC")
            self.assertEqual(stored["binance|future|BTCUSDT"]["quote"], "USDT")
            self.assertEqual(quote_for_exchange("hyperliquid"), "USDC")

            mids, _ = market.sample_quotes(100000)
            self.assertNotIn("hyperliquid", mids)
            self.assertNotIn("lighter", mids)
            self.assertIn("binance", mids)

            # Lighter REST 盘口严禁用于开仓，HL REST l2Book 可正常解析
            books = market.opening_books([mapped["hyperliquid|future|BTC"], mapped["lighter|future|BTC"]])
            self.assertIsNotNone(books[0])
            self.assertIsNone(books[1])
        finally:
            market.close()

    def test_lighter_waf_429_isolates_from_hl_and_respects_retry_after(self):
        self._set_flags(hl=1, lighter=1)
        hdrs = Message()
        hdrs["Retry-After"] = "420"

        def fail_lighter(url):
            raise HTTPError(url, 429, "Too Many Requests", hdrs, None)

        market, _ = self._make_market(lighter_fn=fail_lighter)
        try:
            mapped = market.bootstrap()
            self.assertIn("hyperliquid|future|BTC", mapped)
            self.assertNotIn("lighter|future|BTC", mapped)
            self.assertEqual(market.catalog_errors.get("lighter"), "catalog_unavailable")
            self.assertTrue(market.lighter_breaker.is_open(self.now))
            self.assertGreaterEqual(market.lighter_breaker.blocked_until, self.now + 420.0)
            calls_before = len(self.lighter_calls)
            with self.assertRaisesRegex(ValueError, "lighter_waf_circuit_open"):
                market.fetch_lighter("https://mainnet.zklighter.elliot.ai/api/v1/funding-rates")
            self.assertEqual(len(self.lighter_calls), calls_before)
        finally:
            market.close()

    def test_hl_and_lighter_funding_and_oi_and_prewarmer(self):
        self._set_flags(hl=1, lighter=1)
        market, _ = self._make_market()
        try:
            mapped = market.bootstrap()
            hl_inst = mapped["hyperliquid|future|BTC"]
            lt_inst = mapped["lighter|future|BTC"]
            self.assertTrue(is_oi_routed(hl_inst.market))
            self.assertTrue(is_oi_routed(lt_inst.market))

            # MarketData.funding + phase3_funding + OI
            f_rows = market.funding([hl_inst, lt_inst])
            self.assertTrue(f_rows[0]["history_ok"])
            self.assertEqual(dec(f_rows[0]["rate"]), dec("0.0001"))
            self.assertEqual(f_rows[0]["interval"], 3600)
            self.assertTrue(f_rows[1]["history_ok"])
            self.assertEqual(dec(f_rows[1]["rate"]), dec("0.0001"))  # 0.0008 / 8
            self.assertEqual(f_rows[1]["interval"], 3600)

            p3_rows = market.phase3_funding([hl_inst, lt_inst], self.now, cache_only=True)
            self.assertEqual(len(p3_rows), 2)

            oi_payloads = market.open_interest_payloads([hl_inst, lt_inst])
            hl_oi = _parse_instrument_oi(hl_inst, oi_payloads[0], None, self.now)
            lt_oi = _parse_instrument_oi(lt_inst, oi_payloads[1], None, self.now)
            self.assertEqual(dec(hl_oi["usd"]), dec("50000000"))
            self.assertEqual(dec(lt_oi["usd"]), dec("20040000"))

            # Prewarmer: HL 单次 metaAndAssetCtxs 同时预热 funding + OI，Lighter 分别预热
            warmer = Prewarmer(market, None, [hl_inst, lt_inst])
            warmer._fetch(("hyperliquid", "funding", ""))
            warmer._fetch(("hyperliquid", "history", "BTC"))
            warmer._fetch(("lighter", "funding", ""))
            warmer._fetch(("lighter", "oi", ""))
            warmer._fetch(("lighter", "history", "BTC"))

            pf = warmer.funding([hl_inst, lt_inst], self.now)
            self.assertTrue(all(r["history_ok"] for r in pf))
            pi = warmer.interests([hl_inst, lt_inst], self.now)
            self.assertEqual(len(pi), 2)
            self.assertIsNotNone(pi[0])
            self.assertIsNotNone(pi[1])

            # Lighter WAF 开启后 _jobs 自动跳过 lighter，不影响 hyperliquid
            market.lighter_breaker.record_failure(self.now, status_code=429, retry_after_s=120)
            jobs = [j for j, _ in warmer._jobs(self.now)]
            self.assertFalse(any(ex == "lighter" for ex, _, _ in jobs))
            self.assertTrue(any(ex == "hyperliquid" for ex, _, _ in jobs))
        finally:
            market.close()

    def test_lighter_gapped_history_never_published_by_prewarmer(self):
        self._set_flags(hl=0, lighter=1)

        def gapped_lighter(url):
            if "orderBookDetails" in url:
                return _lighter_details()
            if "funding-rates" in url:
                return _lighter_funding_rates()
            if "/fundings?" in url:
                return _lighter_funding_history(self.now, drop_gap=True)
            raise ValueError("unexpected")

        market, _ = self._make_market(lighter_fn=gapped_lighter)
        try:
            mapped = market.bootstrap()
            lt_inst = mapped["lighter|future|BTC"]
            warmer = Prewarmer(market, None, [lt_inst])
            warmer._fetch(("lighter", "funding", ""))
            warmer._fetch(("lighter", "history", "BTC"))
            with self.assertRaisesRegex(ValueError, "funding_unavailable"):
                warmer.funding([lt_inst], self.now)
            self.assertIn("market_id=7", lighter_funding_history_url(7, self.now))
        finally:
            market.close()


if __name__ == "__main__":
    unittest.main()

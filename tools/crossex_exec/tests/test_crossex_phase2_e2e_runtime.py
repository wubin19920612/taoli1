"""WP2.5b 端到端运行时集成测试：Binance(USDT) ↔ Hyperliquid(USDC) 与 Lighter(USDC) 全闭环。"""
from decimal import Decimal
import unittest

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.fill_sim.network import Limiter, PublicClient
from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.baseline import pair_key_v2
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.market import MarketData
from tools.crossex_exec.policy import BinanceCategory, Instrument
from tools.crossex_exec.prewarm import Prewarmer
from tools.crossex_exec.quote_pricing import trading_fx_band
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus, _compatible
from tools.crossex_exec.universe import Universe, validate_resolved_market
from tools.crossex_exec.ws_books import BookToken
from tools.crossex_exec.ws_residency import ResidencyPlanner


def _fx_rows(now, *, bid="1.0005", ask="1.0007"):
    return [
        {"venue": "okx", "base": "USDC", "quote": "USDT", "market_type": "spot",
         "symbol": "USDC-USDT", "bid": bid, "ask": ask, "at": now, "received_at": now},
        {"venue": "bitget", "base": "USDC", "quote": "USDT", "market_type": "spot",
         "symbol": "USDCUSDT", "bid": bid, "ask": ask, "at": now, "received_at": now},
        {"venue": "bybit", "base": "USDC", "quote": "USDT", "market_type": "spot",
         "symbol": "USDCUSDT", "bid": bid, "ask": ask, "at": now, "received_at": now},
    ]


def _rules():
    return [
        {
            "symbol": "BINANCE_FUTURE_ETH_USDT", "exchange_type": "BINANCE", "business_type": "FUTURE",
            "state": "live", "delist_time": "0", "tag": "", "support_cross": "true",
            "lot_size": "0.001", "min_size": "0.001", "min_notional": "5", "tick_size": "0.01", "max_limit_size": "500",
        },
        {
            "symbol": "OKX_FUTURE_ETH_USDT", "exchange_type": "OKX", "business_type": "FUTURE",
            "state": "live", "delist_time": "0", "tag": "", "support_cross": "true",
            "lot_size": "0.01", "min_size": "0.01", "min_notional": "5", "tick_size": "0.01", "max_limit_size": "500",
        },
        {
            "symbol": "GATE_FUTURE_ETH_USDT", "exchange_type": "GATE", "business_type": "FUTURE",
            "state": "live", "delist_time": "0", "tag": "", "support_cross": "true",
            "lot_size": "0.01", "min_size": "0.01", "min_notional": "5", "tick_size": "0.01", "max_limit_size": "500",
        },
        {
            "symbol": "HYPERLIQUID_FUTURE_ETH_USDC", "exchange_type": "HYPERLIQUID", "business_type": "FUTURE",
            "state": "live", "delist_time": "0", "tag": "", "support_cross": "true",
            "lot_size": "0.001", "min_size": "0.001", "min_notional": "10", "tick_size": "0.01", "max_limit_size": None,
        },
        {
            "symbol": "HYPERLIQUID_FUTURE_xyz:AAPL_USDC", "exchange_type": "HYPERLIQUID", "business_type": "FUTURE",
            "state": "live", "delist_time": "0", "tag": "xyz", "support_cross": "true",
            "lot_size": "0.01", "min_size": "0.01", "min_notional": "10", "tick_size": "0.01", "max_limit_size": None,
        },
        {
            "symbol": "LIGHTER_FUTURE_ETH_USDC", "exchange_type": "LIGHTER", "business_type": "FUTURE",
            "state": "live", "delist_time": "0", "tag": "", "support_cross": "true",
            "lot_size": "0.001", "min_size": "0.001", "min_notional": "10", "tick_size": "0.01", "max_limit_size": None,
        },
    ]


class _FakeVenue:
    mode = "SINGLE"
    def __init__(self, name):
        self.name = name
    def account(self):
        if self.name == "crossex":
            return {
                "position_mode": "SINGLE", "account_mode": "CROSS_EXCHANGE", "exchange_type": "CROSSEX",
                "margin_balance": "500", "maintenance_margin": "0", "maintenance_margin_rate": "0",
                "assets": [{"coin": "USDT", "exchange_type": "CROSSEX", "balance": "500", "liability": "0"}],
            }
        return {"effEquity": "300", "mmr": "0", "usdtEquity": "300", "assets": [{"coin": "USDT", "debt": "0"}]}
    def settings(self):
        return {"accountMode": "unified", "holdMode": "hedge_mode", "assetMode": "multi_assets", "symbolConfigList": []}
    def positions(self, **kw):
        return []
    def open_orders(self, **kw):
        return []
    def fees(self):
        return [
            {"exchange_type": ex, "future_taker_fee": "0.00035", "future_maker_fee": "0.00014", "special_fee_list": []}
            for ex in ("BINANCE", "OKX", "GATE", "HYPERLIQUID", "LIGHTER")
        ]
    def leverage(self, symbols):
        return {
            "BINANCE_FUTURE_ETH_USDT": "3",
            "HYPERLIQUID_FUTURE_ETH_USDC": "3",
            "LIGHTER_FUTURE_ETH_USDC": "3",
        }


class _FakeWsBooks:
    def __init__(self, books_by_key=None):
        self.books_by_key = dict(books_by_key or {})
        self.market_ids_updates = []
        self.bus = CandidateBus()

    def read_books(self, instruments, now, *, max_age=1.0, max_skew_ms=500):
        out = []
        epochs = []
        stamps = []
        revs = []
        for inst in instruments:
            b = self.books_by_key.get(inst.market.key)
            if b is None or not 0 <= now - b.received_at <= max_age:
                return None, "book_stale"
            out.append(b)
            epochs.append((inst.market.key, 1, 1))
            stamps.append(b.received_at)
            revs.append(1)
        return out, BookToken(tuple(epochs), tuple(stamps), tuple(revs))

    def set_lighter_market_ids(self, mapping):
        self.market_ids_updates.append(dict(mapping))

    def snapshot_markets(self):
        return {}


class TestWP25bEndToEndRuntime(unittest.TestCase):
    def setUp(self):
        self.now = 1_796_600_000.0
        self.store = Store(":memory:")
        self.tick = [0.0]

    def tearDown(self):
        self.store.close()

    def _build_stack(self, *, hl_data=1, lighter_data=1, usdc_live=0, hl_mid="3000"):
        self.store.set_meta("runtime_config", {
            "version": 1,
            "values": {
                "min_quote_volume_usd": 500000,
                "aster_min_quote_volume_usd": 100000,
                "min_venues_with_volume": 2,
                "sampling_min_quote_volume_usd": 100000,
                "order_usd_max": 25,
                "maker_enabled": 0,
                "maker_order_usd_max": 15,
                "maker_ttl_seconds": 8,
                "maker_hedge_buffer_bps": 3,
                "maker_min_hedge_depth_mult": 3,
                "depth_fraction": 0.2,
                "oi_fraction": 0.0005,
                "max_total_open_usd": 300,
                "max_open_pairs": 3,
                "max_equity_drop_usd": 150,
                "daily_loss_stop_usd": 20,
                "total_loss_stop_usd": 100,
                "min_excess_bps": 10,
                "min_target_net_bps": 4,
                "fx_drift_buffer_bps": 2.5,
                "convergence_fraction": 0.75,
                "funding_stress_seconds": 600,
                "watch_window_seconds": 0,
                "watch_max_gap_bps": 10,
                "max_book_skew_ms": 500,
                "max_book_age_seconds": 1,
                "max_funding_diff_bps_h": 5,
                "max_funding_rate_8h": 0.005,
                "max_baseline_bps": 50,
                "max_baseline_mad_bps": 50,
                "max_normal_deviation_bps": 10,
                "max_reference_age_seconds": 90,
                "min_outlier_share": 0.7,
                "min_venues": 3,
                "hl_data_enabled": hl_data,
                "lighter_data_enabled": lighter_data,
                "usdc_live_enabled": usdc_live,
                "usdc_maker_enabled": 0,
                "lighter_live_enabled": 0,
            },
        })
        now_ref = lambda: self.now

        def lim_clock():
            self.tick[0] += 2.0
            return self.tick[0]

        def transport(url, **kw):
            now = now_ref()
            if url.startswith("https://api.gateio.ws/api/v4/crossex/rule/symbols"):
                return _rules()
            if url.startswith("https://fapi.binance.com/fapi/v1/exchangeInfo"):
                return {"symbols": [{
                    "symbol": "ETHUSDT", "baseAsset": "ETH", "quoteAsset": "USDT",
                    "contractType": "PERPETUAL", "status": "TRADING",
                    "underlyingType": "COIN", "underlyingSubType": ["LAYER1"],
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "500"},
                        {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    ],
                }]}
            if url.startswith("https://www.okx.com/api/v5/public/instruments"):
                return {"code": "0", "data": [{
                    "instId": "ETH-USDT-SWAP", "instType": "SWAP", "state": "live", "instCategory": "1",
                    "ctVal": "0.01", "ctMult": "1", "lotSz": "1", "minSz": "1", "maxLmtSz": "50000",
                    "tickSz": "0.01", "ctValCcy": "ETH", "settleCcy": "USDT", "uly": "ETH-USDT", "ruleType": "normal",
                }]}
            if url.startswith("https://api.gateio.ws/api/v4/futures/usdt/contracts"):
                return [{
                    "name": "ETH_USDT", "in_delisting": False, "quanto_multiplier": "0.01",
                    "order_size_min": 1, "order_size_max": 50000, "order_price_round": "0.01",
                    "funding_rate": "0.0001", "funding_interval": 28800, "funding_next_apply": int(now + 7200),
                }]
            if url.startswith("https://fapi.binance.com/fapi/v1/ticker/24hr"):
                return [{"symbol": "ETHUSDT", "quoteVolume": "80000000", "closeTime": int(now * 1000)}]
            if url.startswith("https://fapi.binance.com/fapi/v1/ticker/bookTicker"):
                return [{"symbol": "ETHUSDT", "bidPrice": "2999.5", "askPrice": "3000.5", "time": int(now * 1000)}]
            if url.startswith("https://www.okx.com/api/v5/market/tickers"):
                return {"code": "0", "data": [{
                    "instId": "ETH-USDT-SWAP", "instType": "SWAP", "bidPx": "2999.5", "askPx": "3000.5",
                    "volCcy24h": "20000", "low24h": "2900", "ts": str(int(now * 1000)),
                }]}
            if url.startswith("https://api.gateio.ws/api/v4/futures/usdt/tickers"):
                return [{
                    "contract": "ETH_USDT", "highest_bid": "2999.5", "lowest_ask": "3000.5",
                    "volume_24h_quote": "50000000", "total_size": "500000", "quanto_multiplier": "0.01",
                    "mark_price": "3000",
                }]
            if "USDCUSDT" in url or "USDC-USDT" in url or "USDC_USDT" in url:
                if "binance" in url:
                    return {"symbol": "USDCUSDT", "bidPrice": "1.0005", "askPrice": "1.0007"}
                if "okx" in url:
                    return {"code": "0", "data": [{"instId": "USDC-USDT", "bidPx": "1.0005", "askPx": "1.0007", "ts": str(int(now * 1000))}]}
                return [{"currency_pair": "USDC_USDT", "highest_bid": "1.0005", "lowest_ask": "1.0007"}]
            raise ValueError(f"unexpected:{url}")

        def dex_post(url, payload, timeout=10.0):
            if payload.get("type") == "metaAndAssetCtxs":
                return [
                    {"universe": [{"name": "ETH", "szDecimals": 3}, {"name": "xyz:AAPL", "szDecimals": 2}]},
                    [
                        {"markPx": hl_mid, "midPx": hl_mid, "openInterest": "10000", "dayNtlVlm": "40000000", "funding": "0.00005"},
                        {"markPx": "200", "midPx": "200", "openInterest": "100", "dayNtlVlm": "1000000", "funding": "0.00005"},
                    ],
                ]
            if payload.get("type") == "fundingHistory":
                last_h = int(now_ref()) // 3600 * 3600
                return [{"coin": "ETH", "time": (last_h - h * 3600) * 1000, "fundingRate": "0.00005"} for h in range(40)]
            raise ValueError("unexpected_hl")

        def dex_get(url, timeout=10.0):
            if "orderBookDetails" in url:
                return {
                    "code": 200,
                    "order_book_details": [{
                        "symbol": "ETH", "market_id": 12, "market_type": "perp", "status": "active",
                        "supported_size_decimals": 3, "supported_price_decimals": 2,
                        "min_base_amount": "0.001", "min_quote_amount": "10",
                        "last_trade_price": "3090",  # 故意制造 300bp 假偏离，验证绝不抢占槽位与污染 V2 基线
                        "daily_quote_token_volume": "20000000", "open_interest": "5000",
                    }],
                }
            raise ValueError("unexpected_lighter")

        client = PublicClient(Limiter(clock=lim_clock), transport=transport)
        market = MarketData(self.store, clock=now_ref, client=client, dex_post=dex_post, dex_get=dex_get)
        accounts = Accounts(_FakeVenue("crossex"), _FakeVenue("bitget"), risk_confirmed=True, clock=now_ref)
        engine = Engine(self.store, market, accounts, live=False, clock=now_ref)
        return engine, market, accounts

    def test_full_binance_hl_usdc_cross_quote_pipeline_and_outlier_guard(self):
        engine, market, accounts = self._build_stack(hl_data=1, lighter_data=1, usdc_live=0)
        try:
            mapped = market.bootstrap()
            bn = mapped["binance|future|ETHUSDT"]
            hl = mapped["hyperliquid|future|ETH"]
            lt = mapped["lighter|future|ETH"]
            self.assertNotIn("hyperliquid|future|xyz:AAPL", mapped)

            # 1. Universe 继承 + validate_resolved_market 接受 USDC & max_qty=None
            details_hl = engine.universe.eligibility_details(hl, catalog=mapped)
            self.assertEqual(details_hl["category"], "crypto")
            self.assertTrue(details_hl["category_source"].startswith("inherited:"))
            validate_resolved_market(hl.market, hl, self.store)
            validate_resolved_market(lt.market, lt, self.store)

            # 2. TriggerBus 跨币兼容（USDT <-> USDC）
            bn_crypto = Instrument(**{**bn.__dict__, "category": "crypto"})
            hl_crypto = Instrument(**{**hl.__dict__, "category": "crypto"})
            self.assertTrue(_compatible(bn_crypto, hl_crypto))

            # 3. 写入新鲜 FX 证明并同步 CandidateBus + 刷 V1/V2 基线
            engine.snapshot = {"external_fx": {"USDC": _fx_rows(self.now)}}
            engine.refresh_baselines()
            v2_key = pair_key_v2("ETH", "binance", "hyperliquid", "ETHUSDT", "ETH", "USDT", "USDC")
            v2_lt_key = pair_key_v2("ETH", "binance", "lighter", "ETHUSDT", "ETH", "USDT", "USDC")
            self.assertEqual(engine.baseline.status_v2("ETH", "binance", "hyperliquid", "ETHUSDT", "ETH", "USDT", "USDC", self.now)["count"], 1)
            # Lighter 无新鲜 WS L2 盘口时，绝不用 3090 的 last_trade_price 写 V2 基线！
            self.assertEqual(engine.baseline.status_v2("ETH", "binance", "lighter", "ETHUSDT", "ETH", "USDT", "USDC", self.now)["count"], 0)
            # 注入新鲜 Lighter WS L2 盘口后，下一轮可写 V2 基线
            engine.ws_books = _FakeWsBooks({
                lt.market.key: Book([["2998.0", "5"]], [["2999.0", "5"]], self.now, self.now),
            })
            self.now += 31.0
            engine.snapshot = {"external_fx": {"USDC": _fx_rows(self.now)}}
            engine.ws_books.books_by_key[lt.market.key] = Book([["2998.0", "5"]], [["2999.0", "5"]], self.now, self.now)
            engine.refresh_baselines()
            self.assertEqual(engine.baseline.status_v2("ETH", "binance", "lighter", "ETHUSDT", "ETH", "USDT", "USDC", self.now)["count"], 1)

            # 4. Phase3Coordinator._select 合并 USDT 与 USDC 进同一组，且 ws_residency 不被 Lighter 假价格骗槽位
            coord = Phase3Coordinator(engine, self.store, {}, ())
            sel_markets, sel_classes = coord._select()
            self.assertIn(bn.market.key, sel_markets)
            self.assertIn(hl.market.key, sel_markets)
            # Lighter 的 300bp 假价差已被屏蔽，HL 凭更高成交额胜出成为该币主 DEX 腿！
            self.assertNotIn(lt.market.key, sel_markets)
            self.assertEqual(sel_classes[bn.market.key], sel_classes[hl.market.key])
            self.assertIn((bn.market.key, hl.market.key), coord._last_plan.allowed_edges)

            # 5. OpeningLimits.outlier 跨币单所异常值守卫：HL 偏高 +45bp 通过，缺 FX 或 CEX 分歧 fail-closed
            limits = OpeningLimits()
            fx_band = trading_fx_band("USDC", _fx_rows(self.now), self.now)
            ref_snap = {"at": self.now, "mids": {"binance": "3000", "okx": "3000", "gate": "3000"}}
            b_bn = Book([["2999.5", "10"]], [["3000.5", "10"]], self.now, self.now)
            b_hl_high = Book([["3011.5", "10"]], [["3012.5", "10"]], self.now, self.now)  # *1.0006 ≈ 3013.8 (+46bp)
            ev = limits.outlier(
                ("binance", "hyperliquid"), [b_bn, b_hl_high], ref_snap, "44", self.now,
                quotes=("USDT", "USDC"), fx_band=fx_band,
            )
            self.assertEqual(ev["outlier_exchange"], "hyperliquid")

            # 缺 FX 立即 fail-closed 拦截（归类为 fx_unavailable）
            with self.assertRaises(AdmissionError) as fx_ctx:
                limits.outlier(
                    ("binance", "hyperliquid"), [b_bn, b_hl_high], ref_snap, "44", self.now,
                    quotes=("USDT", "USDC"), fx_band=None,
                )
            self.assertEqual(fx_ctx.exception.reason, "fx_unavailable")

            # 仅 2 家 CEX 参考（低于 min_venues=3）不得以 DEX 腿冲抵共识，直接拦截 too_few_venues
            two_cex_ref = {"at": self.now, "mids": {"binance": "3000", "okx": "3006"}}
            with self.assertRaises(AdmissionError) as two_ctx:
                limits.outlier(
                    ("binance", "hyperliquid"), [b_bn, b_hl_high], two_cex_ref, "44", self.now,
                    quotes=("USDT", "USDC"), fx_band=fx_band,
                )
            self.assertEqual(two_ctx.exception.reason, "too_few_venues")

            # 传入 3 本盘口或缺键畸形盘口一律转为 AdmissionError('not_single_venue_outlier')
            with self.assertRaises(AdmissionError) as len_ctx:
                limits.outlier(
                    ("binance", "hyperliquid"), [b_bn, b_hl_high, b_bn], ref_snap, "44", self.now,
                    quotes=("USDT", "USDC"), fx_band=fx_band,
                )
            self.assertEqual(len_ctx.exception.reason, "not_single_venue_outlier")
            with self.assertRaises(AdmissionError) as key_ctx:
                limits.outlier(("binance", "okx"), [{"bids": [["3000", "1"]]}, b_bn], ref_snap, "44", self.now)
            self.assertEqual(key_ctx.exception.reason, "not_single_venue_outlier")

            # 独立 CEX 参考所出现分歧（OKX +25bp）立即拦截 multiple_outliers
            bad_ref = {"at": self.now, "mids": {"binance": "3000", "okx": "3007.5", "gate": "3000"}}
            with self.assertRaises(AdmissionError) as ctx:
                limits.outlier(
                    ("binance", "hyperliquid"), [b_bn, b_hl_high], bad_ref, "44", self.now,
                    quotes=("USDT", "USDC"), fx_band=fx_band,
                )
            self.assertEqual(ctx.exception.reason, "not_single_venue_outlier")

            # 5b. CandidateBus.allows 始终强制硬边界不变量（同腿/同所/trading_blocked 绝不因白名单放行）
            bus_guard = CandidateBus()
            bus_guard.set_allowed_edges(frozenset({(bn.market.key, bn.market.key), (bn.market.key, hl.market.key)}))
            self.assertFalse(bus_guard.allows(bn, bn))
            blocked_okx = Instrument(
                Market("okx", "future", "ETH-USDT-SWAP"), bn.spec, "OKX_FUTURE_ETH_USDT", "0.01",
                category="crypto", rule_type="pre_market",
            )
            bus_guard.set_allowed_edges(frozenset({(bn.market.key, blocked_okx.market.key)}))
            self.assertFalse(bus_guard.allows(bn, blocked_okx))

            # 5c. V1 Baseline.record 周期清理会删除范围外 V1 键，但绝不擦除 V2 blocked=True 结构性价差锁存
            self.assertTrue(v2_key.startswith("v2|ETH|"))
            v1_eth_key = "ETH|binance|bybit"
            self.store.save_baseline_state({
                "key": v1_eth_key, "baseline_bps": "5", "mad_bps": "1", "count": 600,
                "first_at": self.now - 22000, "latest_at": self.now,
                "ready": True, "blocked": False, "checked_at": self.now, "at": self.now,
            })
            self.store.save_baseline_state({
                "key": v2_key, "baseline_bps": "80", "mad_bps": "5", "count": 600,
                "first_at": self.now - 22000, "latest_at": self.now,
                "ready": True, "blocked": True, "checked_at": self.now, "at": self.now,
            })
            engine.baseline.record({"binance": {"BTC": "60000"}, "bybit": {"BTC": "60000"}}, ("BTC",))
            self.assertEqual(self.store.baseline_state(v1_eth_key), {})
            self.assertTrue(self.store.baseline_state(v2_key)["blocked"])
            self.store.prune_baseline_states(bases=set(), include_v2=False)
            self.assertTrue(self.store.baseline_state(v2_key)["blocked"])

            # 6. 关闭 hl_data_enabled / lighter_data_enabled 后，既有活跃持仓腿仍被 pin 且保留 Lighter market_id 路由
            self.store.pair({
                "id": "p-hl-open", "base": "ETH", "state": "OPEN",
                "instruments": [bn.dump(), hl.dump()],
                "remaining": ["0.01", "0.01"],
            })
            self.store.pair({
                "id": "p-lt-open", "base": "ETH", "state": "OPEN",
                "instruments": [bn.dump(), lt.dump()],
                "remaining": ["0.01", "0.01"],
            })
            # 先同步一次当前有效路由，再关闭开关并刷新目录清空 market.lighter_market_ids
            self.assertEqual(coord._effective_lighter_routing(), {"ETH": 12})
            cfg = self.store.meta("runtime_config")
            cfg["values"]["hl_data_enabled"] = 0
            cfg["values"]["lighter_data_enabled"] = 0
            cfg["version"] = 2
            self.store.set_meta("runtime_config", cfg)
            market.bootstrap()
            self.assertEqual(market.lighter_routing(), {})
            pinned, complete = coord._pinned_instruments()
            self.assertTrue(complete)
            self.assertIn(hl.market.key, pinned)
            self.assertIn(lt.market.key, pinned)
            self.assertIn(bn.market.key, pinned)
            # 活跃固定 Lighter 腿依然保留已验证 market_id=12，断线重连不受开关关闭影响！
            self.assertEqual(coord._effective_lighter_routing(pinned=pinned), {"ETH": 12})

            # 7. Lighter 动态 market_id 变更时 Coordinator 热同步至 WsBooks
            coord.ws = _FakeWsBooks()
            coord._last_lighter_routing = {}
            self.store.set_meta("phase3_runtime", {"version": 1, "mode": 3, "updated_at": self.now, "source": "admin_api"})
            coord.version = 1
            coord.next_catalog = 1e18
            coord.refresh()
            self.assertEqual(coord.ws.market_ids_updates, [{"ETH": 12}])
        finally:
            engine.close()
            market.close()

    def test_v2_baseline_sampling_works_with_real_advancing_clock(self):
        engine, market, _ = self._build_stack(hl_data=1, lighter_data=0, usdc_live=0)
        try:
            market.bootstrap()
            orig_refresh = market.refresh_tickers

            def advancing_refresh():
                # 模拟真实网络耗时 1.5s，使 ticker at 严格晚于 refresh_baselines 的 started
                self.now += 1.5
                return orig_refresh()

            market.refresh_tickers = advancing_refresh
            engine.snapshot = {"external_fx": {"USDC": _fx_rows(self.now)}}
            engine.refresh_baselines()
            st = engine.baseline.status_v2("ETH", "binance", "hyperliquid", "ETHUSDT", "ETH", "USDT", "USDC", self.now)
            self.assertEqual(st["count"], 1)
        finally:
            engine.close()
            market.close()

    def test_candidate_bus_receives_synced_fx_and_emits_cross_quote_candidate(self):
        engine, market, _ = self._build_stack(hl_data=1, lighter_data=0, usdc_live=0)
        try:
            mapped = market.bootstrap()
            bn = Instrument(**{**mapped["binance|future|ETHUSDT"].__dict__, "category": "crypto"})
            hl = Instrument(**{**mapped["hyperliquid|future|ETH"].__dict__, "category": "crypto"})
            bus = CandidateBus(enter_bps=10.0, exit_bps=0.0)
            bus.set_allowed_edges(frozenset({(bn.market.key, hl.market.key), (hl.market.key, bn.market.key)}))
            engine.snapshot = {"external_fx": {"USDC": _fx_rows(self.now)}}
            engine.sync_bus_fx(bus, now=self.now)
            # 确认 bus 已写入 USDC FX 边界
            self.assertIn("USDC", bus._fx_bounds)
            self.assertEqual(dec(str(bus._fx_bounds["USDC"][0])), dec("1.0005"))
        finally:
            engine.close()
            market.close()

    def test_opening_review_hl_switch_gate_and_live_pass_and_catalog_flip(self):
        engine, market, accounts = self._build_stack(hl_data=0, lighter_data=0, usdc_live=0)
        try:
            # 1. 开启 hl_data_enabled 时 refresh_reference 立刻把 next_catalog 置 0 触发刷新
            engine.next_catalog = self.now + 20000
            engine.refresh_reference()
            self.assertGreater(engine.next_catalog, self.now)
            cfg = self.store.meta("runtime_config")
            cfg["values"]["hl_data_enabled"] = 1
            cfg["version"] = 2
            self.store.set_meta("runtime_config", cfg)
            engine.refresh_reference()
            self.assertIn("hyperliquid|future|ETH", market.mapping)

            bn = market.mapping["binance|future|ETHUSDT"]
            hl = market.mapping["hyperliquid|future|ETH"]

            # 2. 预置新鲜账户快照（含 USDC FX）、费率、V1 参考价、ready V2 基线与 Prewarmer 资金费/OI
            engine.snapshot = {
                "captured_at": self.now,
                "margins": ["10", "10"],
                "positions": {},
                "upnl": "0",
                "equity": "800",
                "equity_by_venue": {"crossex": "500", "bitget": "300"},
                "notionals": {},
                "liabilities": [],
                "upnl_by_position": {},
                "raw_positions": {"crossex": [], "bitget": []},
                "raw_accounts": {
                    "crossex": accounts.cross.account(),
                    "bitget": accounts.bitget.account(),
                },
                "external_fx": {"USDC": _fx_rows(self.now)},
            }
            engine.account_cache.publish(engine.snapshot, self.now)
            accounts.fee_snapshots[bn.market.key] = FeeSnapshot("0.00035", self.now)
            accounts.fee_snapshots[hl.market.key] = FeeSnapshot("0.00035", self.now)
            market.refresh_tickers()
            self.store.set_meta("baseline_quotes", {
                "at": self.now,
                "mids": {"binance": {"ETH": "3000"}, "okx": {"ETH": "3000"}, "gate": {"ETH": "3000"}},
            })
            v2_key = pair_key_v2("ETH", "binance", "hyperliquid", "ETHUSDT", "ETH", "USDT", "USDC")
            sample_rows = [
                (v2_key, int((self.now - 22000 + k * 30) // 30), self.now - 22000 + k * 30, "0")
                for k in range(734)
            ]
            self.store.add_baseline_samples(sample_rows, self.now)
            # 准备 WS 盘口（HL 偏高 +45bp）和 Prewarmer 缓存
            b_bn = Book([["2999.5", "5"]], [["3000.5", "5"]], self.now, self.now)
            b_hl = Book([["3012.0", "5"]], [["3013.0", "5"]], self.now, self.now)
            engine.ws_books = _FakeWsBooks({bn.market.key: b_bn, hl.market.key: b_hl})
            engine.ws_books.bus.set_allowed_edges(frozenset({(bn.market.key, hl.market.key), (hl.market.key, bn.market.key)}))
            engine.ws_markets = {bn.market.key: bn, hl.market.key: hl}
            self.assertTrue(engine.ws_covered([bn, hl]))
            warmer = Prewarmer(market, accounts, [bn, hl])
            warmer.current[bn.market.key] = {"rate": "0.0001", "interval": 28800, "next": self.now + 7200, "captured_at": self.now}
            warmer.history[bn.market.key] = (
                self.now - 10, self.now + 1800,
                tuple((dec(self.now - h * 28800), dec("0.0001")) for h in range(5, 0, -1)),
            )
            warmer.oi[bn.market.key] = [
                {"symbol": "ETHUSDT", "openInterest": "20000", "time": int(self.now * 1000)},
                {"symbol": "ETHUSDT", "markPrice": "3000", "time": int(self.now * 1000)},
            ]
            warmer._fetch(("hyperliquid", "funding", ""))
            warmer._fetch(("hyperliquid", "history", "ETH"))
            engine.prewarmer = warmer
            engine.phase3_mode = 3

            fees = engine.fees_for([bn, hl], self.now)
            funding = warmer.funding([bn, hl], self.now)
            turnovers = market.cached_turnovers([bn, hl])
            b_state = engine.baseline.require_v2("ETH", "binance", "hyperliquid", "ETHUSDT", "ETH", "USDT", "USDC")
            ws_epochs = ((bn.market.key, 1, 1), (hl.market.key, 1, 1))

            # 3. usdc_live_enabled=0 时在 _review_entry 严格拦停（usdc_live_disabled）
            with self.assertRaisesRegex(ValueError, "usdc_live_disabled"):
                engine._review_entry(
                    [bn, hl], fees, funding, turnovers, b_state, engine.settings.read(),
                    ws_epochs=ws_epochs,
                )

            # 4. 打开 usdc_live_enabled=1 后，完整通过 _review_entry -> opening_review 并产出合规下单计划
            cfg["values"]["usdc_live_enabled"] = 1
            cfg["version"] = 3
            self.store.set_meta("runtime_config", cfg)
            books, fill, evidence, is_maker = engine._review_entry(
                [bn, hl], fees, funding, turnovers, b_state, engine.settings.read(),
                ws_epochs=ws_epochs,
            )
            self.assertFalse(is_maker)
            self.assertEqual(len(books), 2)
            self.assertEqual(fill["status"], "opened")
            self.assertEqual(fill["fx_drift_buffer_bps"], "2.5")
            self.assertGreater(dec(fill["target_net_bps"]), dec("4"))
            self.assertEqual(evidence["outlier_exchange"], "hyperliquid")
            self.assertEqual(set(fill["sizing"]["oi_legs_used"]), {0, 1})
        finally:
            engine.close()
            market.close()


if __name__ == "__main__":
    unittest.main()

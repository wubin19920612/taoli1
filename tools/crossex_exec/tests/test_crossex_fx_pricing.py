"""WP2.2 验收：三层 USDC↔USDT 汇差定价、脱锚熔断、V2 有向基线、假收敛拦截与首单 FX 保活。"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.crossex_exec.baseline import (
    Baseline,
    compute_v2_observation_bps,
    cooldown_for,
    pair_key,
    pair_key_v2,
    validate_baseline_key,
)
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.policy import Instrument, close_net_bps, exit_reason, review, send_review
from tools.crossex_exec.quote_pricing import (
    DEFAULT_FX_DRIFT_BUFFER_BPS,
    converged_exit_allowed,
    entry_fx_buffer_bps,
    entry_gross_bps,
    quote_usdt_bounds,
    realized_exit_pnl_lower_bound_usdt,
    trading_fx_band,
)
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus


def _fx_rows(now, *, okx=("0.9998", "1.0000"), bitget=("0.9999", "1.0001"), bybit=("0.9999", "1.0000")):
    return [
        dict(venue="okx", base="USDC", quote="USDT", market_type="spot", symbol="USDC-USDT",
             bid=okx[0], ask=okx[1], at=now - 2, received_at=now - 1),
        dict(venue="bitget", base="USDC", quote="USDT", market_type="spot", symbol="USDCUSDT",
             bid=bitget[0], ask=bitget[1], at=now - 2, received_at=now - 1),
        dict(venue="bybit", base="USDC", quote="USDT", market_type="spot", symbol="USDCUSDT",
             bid=bybit[0], ask=bybit[1], at=now - 2, received_at=now - 1),
    ]


def _inst(exchange, base="ETH", quote=None, raw_symbol=None):
    q = quote or ("USDC" if exchange in ("hyperliquid", "lighter") else "USDT")
    raw = raw_symbol or (base if exchange in ("hyperliquid", "lighter") else f"{base}USDT")
    sym = f"{exchange.upper()}_FUTURE_{base}_{q}"
    max_q = None if exchange in ("hyperliquid", "lighter") else "10000"
    return Instrument(
        Market(exchange, "future", raw),
        Spec(base, q, "1", "0.001", "0.001", "10", "1", max_q),
        sym,
        "0.01",
        sz_decimals=4 if exchange == "hyperliquid" else None,
        price_grid_kind="hyperliquid" if exchange == "hyperliquid" else None,
    )


def _book(bid, ask, now):
    return Book([[str(bid), "100"]], [[str(ask), "100"]], now, now)


def _funding(now):
    return {"rate": "0.00001", "max_abs_24h": "0.0001", "captured_at": now, "next": now + 7200, "interval": 3600, "history_ok": True}


class ThreeTierFxPricingTests(unittest.TestCase):
    def test_trading_band_depeg_guard_strict_bounds_and_same_quote_cancellation(self):
        now = 10000.0
        band = trading_fx_band("USDC", _fx_rows(now), now)
        self.assertEqual(dec(band["bid_min"]), dec("0.9998"))
        self.assertEqual(dec(band["ask_max"]), dec("1.0001"))

        # #1：严禁绕过原始源校验——无 sources、缺 now、陈旧或篡改 bid_min/ask_max 一律 fail-closed！
        with self.assertRaisesRegex(ValueError, "fx_unavailable"):
            quote_usdt_bounds("USDC", {"bid_min": "0.9999", "ask_max": "1.0001"}, now=now)
        with self.assertRaisesRegex(ValueError, "fx_unavailable"):
            quote_usdt_bounds("USDC", band, now=None)
        with self.assertRaisesRegex(ValueError, "external_fx_stale"):
            quote_usdt_bounds("USDC", band, now=now + 65.0)
        with self.assertRaisesRegex(ValueError, "external_fx_evidence"):
            quote_usdt_bounds("USDC", dict(band, bid_min="1.0000"), now=now)

        # 绝对脱锚守卫：即使三所一致跌到 0.9700（零分歧），仍必须抛出 external_fx_depeg！
        depegged_rows = _fx_rows(now, okx=("0.9700", "0.9702"), bitget=("0.9700", "0.9702"), bybit=("0.9700", "0.9702"))
        with self.assertRaisesRegex(ValueError, "external_fx_depeg"):
            trading_fx_band("USDC", depegged_rows, now)

        # USDC↔USDC 同币对：共享汇率相消，不要求 FX 且缓冲为 0！
        self.assertEqual(entry_gross_bps("USDC", "USDC", "100", "100.5", fx_band=None), dec("50"))
        self.assertEqual(entry_fx_buffer_bps("USDC", "USDC", "2.5"), dec("0"))
        self.assertEqual(entry_fx_buffer_bps("USDT", "USDT", "2.5"), dec("0"))
        self.assertEqual(entry_fx_buffer_bps("USDT", "USDC", "2.5"), dec("2.5"))

        # 异币对（买 USDT 100, 卖 USDC 100.5，L=0.9998）：100.5 * 0.9998 / 100 - 1 = +47.99 bp。
        g_cross = entry_gross_bps("USDT", "USDC", "100", "100.5", fx_band=band, now=now)
        self.assertAlmostEqual(float(g_cross), 47.99, places=2)
        with self.assertRaisesRegex(ValueError, "fx_unavailable"):
            entry_gross_bps("USDT", "USDC", "100", "100.5", fx_band=None, now=now)

    def test_false_convergence_blocked_same_quote_usdc_cancellation_and_funding_conflict(self):
        now = 10000.0
        fx_drifted = trading_fx_band(
            "USDC",
            _fx_rows(now, okx=("1.0048", "1.0050"), bitget=("1.0049", "1.0050"), bybit=("1.0048", "1.0050")),
            now,
            max_depeg=dec("0.01"),
        )
        # 异币假收敛场景：买 USDT @ 100.00、卖 USDC @ 100.40，平仓价同涨至 110.00 且 USDC 升值到 1.0050。
        allowed, details = converged_exit_allowed(
            quantity="1",
            buy_quote="USDT",
            sell_quote="USDC",
            open_buy_price="100.00",
            open_sell_price="100.40",
            exit_bid_vwap="110.00",
            exit_ask_vwap="110.00",
            target_net_bps="25",
            buy_fee_native="0.035",
            sell_fee_native="0.03514",
            buy_exit_fee_rate="0.00035",
            sell_exit_fee_rate="0.00035",
            fx_band=fx_drifted,
            now=now,
            max_depeg=dec("0.01"),
        )
        self.assertFalse(allowed)
        self.assertLess(dec(details["net_bps_lower"]), dec("25"))

        # #8：纯 USDC↔USDC 同币对全部现金流为 USDC 时，net_bps_lower 严格消除 L/H 汇差虚扣，同时保留保守 pnl_lower_usdt。
        wide_fx = trading_fx_band(
            "USDC",
            _fx_rows(now, okx=("0.9985", "1.0015"), bitget=("0.9990", "1.0010"), bybit=("0.9990", "1.0010")),
            now,
        )
        same_usdc = realized_exit_pnl_lower_bound_usdt(
            quantity="1",
            buy_quote="USDC",
            sell_quote="USDC",
            open_buy_price="100.00",
            open_sell_price="100.40",
            exit_bid_vwap="100.20",
            exit_ask_vwap="100.20",
            fx_band=wide_fx,
            now=now,
        )
        self.assertEqual(dec(same_usdc["net_bps_lower"]), dec("40"))
        self.assertEqual(dec(same_usdc["pnl_lower_usdt"]), dec("0.40") * dec("0.9985"))

        # exit_reason：自愿 converged 被 converged_pnl_ok=False 拦截，但硬止损/超时/资费强退永不阻塞！
        self.assertIsNone(exit_reason(
            age=60, spread=0, entry_spread=40, pnl=0, notional=100,
            next_funding=3600, stale_age=0, converged_pnl_ok=False,
        ))
        self.assertEqual(exit_reason(
            age=60, spread=0, entry_spread=40, pnl=-2, notional=100,
            next_funding=3600, stale_age=0, converged_pnl_ok=False,
        ), "loss_limit")
        self.assertEqual(exit_reason(
            age=7200, spread=0, entry_spread=40, pnl=0, notional=100,
            next_funding=3600, stale_age=0, converged_pnl_ok=False,
        ), "max_age")
        self.assertEqual(exit_reason(
            age=60, spread=0, entry_spread=40, pnl=0, notional=100,
            next_funding=120, stale_age=0, converged_pnl_ok=False,
        ), "funding_exit")

        # policy.close_net_bps 同步支持跨币对原生 PnL 下界，且 #9 拒绝资金费双传冲突。
        bn, hl = _inst("binance", "ETH"), _inst("hyperliquid", "ETH")
        pair = {
            "instruments": [bn.dump(), hl.dump()],
            "fill": {"buy": {"vwap": "100.00", "fee_a": "0.00035"}, "sell": {"vwap": "100.40", "fee_b": "0.00035"}},
        }
        fx_normal = trading_fx_band("USDC", _fx_rows(now), now)
        bps = close_net_bps(pair, [_book("110.00", "110.05", now), _book("109.95", "110.00", now)],
                            ["0.00035", "0.00035"], "1", now=now, fx_band=fx_normal, funding_settled_ok=True)
        self.assertTrue(bps.is_finite())
        with self.assertRaisesRegex(ValueError, "close_funding_conflict"):
            close_net_bps(
                pair, [_book("110.00", "110.05", now), _book("109.95", "110.00", now)],
                ["0.00035", "0.00035"], "1", now=now, accrued_funding_usd=dec("-0.05"),
                accrued_funding_by_currency={"USDC": dec("-0.02")}, fx_band=fx_normal, funding_settled_ok=True,
            )

    def test_review_and_send_review_default_fx_buffer_and_explicit_zero(self):
        now = 10000.0
        band = trading_fx_band("USDC", _fx_rows(now), now)
        bn, hl, lt = _inst("binance", "ETH"), _inst("hyperliquid", "ETH"), _inst("lighter", "ETH")
        books = [_book("100.00", "100.00", now), _book("100.50", "100.52", now)]
        fees = ["0.00035", "0.00035"]
        funding = [_funding(now), _funding(now)]

        # #7：review 默认应用 DEFAULT_FX_DRIFT_BUFFER_BPS (2.5bp)，同时尊重显式 0。
        res_default = review(
            [bn, hl], books, fees, funding, ["1000000", "1000000"], now,
            baseline_bps="0", quantity="0.5", min_turnover=100000,
            min_excess_bps=15, min_target_net_bps=5, fx_band=band,
        )
        self.assertEqual(dec(res_default["fx_drift_buffer_bps"]), DEFAULT_FX_DRIFT_BUFFER_BPS)
        res_zero = review(
            [bn, hl], books, fees, funding, ["1000000", "1000000"], now,
            baseline_bps="0", quantity="0.5", min_turnover=100000,
            min_excess_bps=15, min_target_net_bps=5, fx_band=band, fx_drift_buffer_bps=0,
        )
        self.assertNotIn("fx_drift_buffer_bps", res_zero)
        self.assertAlmostEqual(res_zero["net_bps"] - res_default["net_bps"], 2.5, places=5)

        # USDC↔USDC 同币对即使走默认值也不扣 FX 缓冲。
        res_same = review(
            [hl, lt], books, fees, funding, ["1000000", "1000000"], now,
            baseline_bps="0", quantity="0.5", min_turnover=100000,
            min_excess_bps=15, min_target_net_bps=5, fx_band=band,
        )
        self.assertNotIn("fx_drift_buffer_bps", res_same)

        # 异币对缺 FX 在 review / send_review 均 fail-closed。
        with self.assertRaisesRegex(ValueError, "fx_unavailable"):
            review([bn, hl], books, fees, funding, ["1000000", "1000000"], now,
                   baseline_bps="0", quantity="0.5", min_turnover=100000, fx_band=None)

        pair_default = {
            "instruments": [bn.dump(), hl.dump()],
            "last_books": [books[0].to_dict(), books[1].to_dict()],
            "funding": funding,
            "baseline_at_open": "0",
            "config_at_open": {"values": {"min_excess_bps": 15, "min_target_net_bps": 5}},
            "fill": {"convergence_fraction": "0.5"},
        }
        orders = [{"quantity": "0.5", "price": "100.10"}, {"quantity": "0.5", "price": "100.30"}]
        sres_def = send_review(pair_default, orders, fees, now, fx_band=band)
        pair_zero = dict(pair_default, config_at_open={"values": {"min_excess_bps": 15, "min_target_net_bps": 5, "fx_drift_buffer_bps": 0}})
        sres_zero = send_review(pair_zero, orders, fees, now, fx_band=band)
        self.assertAlmostEqual(sres_zero["net_bps"] - sres_def["net_bps"], 2.5, places=5)
        with self.assertRaisesRegex(ValueError, "fx_unavailable"):
            send_review(pair_default, orders, fees, now, fx_band=None)


class BaselineV2AndBusAndEngineWiringTests(unittest.TestCase):
    def test_v2_directional_fx_baseline_isolates_raw_symbols_and_v1_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "b.db") as store:
            now = 20000.0
            bl = Baseline(store, clock=lambda: now)
            bl.record({"binance": {"ETH": "100"}, "bybit": {"ETH": "100.1"}}, ("ETH",))
            v1_key = pair_key("ETH", "binance", "bybit")
            self.assertEqual(store.baseline_state(v1_key)["count"], 1)

            # #5：同 base 不同 raw_symbol 严格隔离，且冒号/分隔符非法字符被拒绝。
            k_a = pair_key_v2("PEPE", "binance", "hyperliquid", "1000PEPEUSDT", "kPEPE", "USDT", "USDC")
            k_b = pair_key_v2("PEPE", "binance", "hyperliquid", "PEPEUSDT", "PEPE", "USDT", "USDC")
            self.assertNotEqual(k_a, k_b)
            self.assertEqual(validate_baseline_key(k_a), k_a)
            with self.assertRaisesRegex(ValueError, "baseline_identity_invalid"):
                pair_key_v2("ETH", "binance", "hyperliquid", "ETHUSDT", "xyz:ETH", "USDT", "USDC")

            obs_bps = compute_v2_observation_bps("100", "100.5", "USDT", "USDC", fx_median="0.9990")
            bl.record_v2([("ETH", "binance", "hyperliquid", "ETHUSDT", "ETH", "USDT", "USDC", "100", "100.5", "0.9990")], now=now)
            v2_key = pair_key_v2("ETH", "binance", "hyperliquid", "ETHUSDT", "ETH", "USDT", "USDC")
            self.assertNotEqual(v1_key, v2_key)
            v2_state = bl.status_v2("ETH", "binance", "hyperliquid", "ETHUSDT", "ETH", "USDT", "USDC", now=now)
            self.assertEqual(v2_state["count"], 1)
            self.assertAlmostEqual(float(v2_state["baseline_bps"]), float(obs_bps), places=6)
            self.assertEqual(store.baseline_state(v1_key)["count"], 1)

            # cooldown_for 对含 USDC/DEX 腿的亏损平仓生成 V2 键而非崩溃。
            bn, hl = _inst("binance", "ETH"), _inst("hyperliquid", "ETH")
            cd = cooldown_for({
                "state": "CLOSED", "exit_reason": "loss_limit", "accounting_pending": False,
                "funding_known": True, "net_usd": "-1.5", "closed_at": now,
                "base": "ETH", "instruments": [bn.dump(), hl.dump()],
            })
            self.assertEqual(cd[0], v2_key)

            store.prune_baseline_states({"ETH"})
            self.assertEqual(store.baseline_state(v2_key)["count"], 1)
            store.prune_baseline_states({"BTC"})
            self.assertEqual(store.baseline_state(v2_key), {})

    def test_candidate_bus_fx_version_revocation_purge_and_pop_expiry(self):
        now = 1000.0
        bn, hl, lt = _inst("binance", "ETH"), _inst("hyperliquid", "ETH"), _inst("lighter", "ETH")
        books_map = {
            bn.market.key: Book([[dec("100.00"), dec("10")]], [[dec("100.00"), dec("10")]], now, now),
            hl.market.key: Book([[dec("100.10"), dec("10")]], [[dec("100.12"), dec("10")]], now, now),
            lt.market.key: Book([[dec("100.20"), dec("10")]], [[dec("100.22"), dec("10")]], now, now),
        }

        def reader(legs, at, max_skew_ms=500):
            return [books_map[i.market.key] for i in legs], SimpleNamespace(epochs=((legs[0].market.key, 1, 0), (legs[1].market.key, 1, 0)))

        bus = CandidateBus(enter_bps=5.0)
        bus.set_allowed_edges({(bn.market.key, hl.market.key), (hl.market.key, lt.market.key)})
        bus.compile([bn, hl, lt], reader)

        # 未设置 FX 时：异币边 (bn -> hl) 静默拦截，同币 USDC↔USDC 边 (hl -> lt) 正常触发！
        bus.update(hl.market.key, now, reader, now)
        cand = bus.pop(now=now)
        self.assertIsNotNone(cand)
        self.assertEqual((cand.buy_key, cand.sell_key), (hl.market.key, lt.market.key))
        self.assertIsNone(bus.pop(now=now))

        # #6a：clear_fx_bounds 立即清空队列中的待审异币候选。
        bus.set_fx_bounds("USDC", 0.9999, 1.0001, now + 60.0)
        bus.update(bn.market.key, now, reader, now)
        bus.clear_fx_bounds("USDC")
        self.assertIsNone(bus.pop(now=now))

        # #6b：pop(now=...) 拦截在入队后已过期的异币候选。
        bus.set_fx_bounds("USDC", 0.9999, 1.0001, now + 10.0)
        bus.update(bn.market.key, now, reader, now)
        self.assertIsNone(bus.pop(now=now + 11.0))

        # #6c：并发竞态模拟——update() 读完盘口、准备加锁入队前遭遇 clear_fx_bounds，必须零泄漏拦截！
        bus.set_fx_bounds("USDC", 0.9999, 1.0001, now + 60.0)
        def racing_reader(legs, at, max_skew_ms=500):
            bus.clear_fx_bounds("USDC")
            return reader(legs, at, max_skew_ms=max_skew_ms)
        bus.update(bn.market.key, now, racing_reader, now)
        self.assertIsNone(bus.pop(now=now))

    def test_engine_end_to_end_fx_keepalive_bus_sync_v2_baseline_and_converged_guard(self):
        now = 20000.0
        bn, hl = _inst("binance", "ETH"), _inst("hyperliquid", "ETH")
        bybit = _inst("bybit", "ETH")
        bus = CandidateBus(enter_bps=5.0)
        bus.set_allowed_edges({(bn.market.key, hl.market.key)})
        bus.compile([bn, hl])

        fx_state = {"rows": _fx_rows(now)}
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "eng.db") as store:
            market = SimpleNamespace(
                mapping={bn.market.key: bn, hl.market.key: hl},
                clock=lambda: now,
                spot_fx=Mock(side_effect=lambda coins: {"USDC": fx_state["rows"]} if "USDC" in coins else {}),
            )
            accounts = SimpleNamespace(
                cross=Mock(),
                bitget=Mock(),
                snapshot=lambda: {
                    "captured_at": now,
                    "equity": "500",
                    "positions": {},
                    "notionals": {},
                    "liabilities": [],
                    "raw_accounts": {"crossex": {"assets": [{"exchange_type": "CROSSEX", "coin": "USDT", "balance": "500", "liability": "0"}]}, "bitget": {"assets": []}},
                    "raw_positions": {"crossex": [], "bitget": []},
                }
            )
            eng = Engine(store, market, accounts, clock=lambda: now, config={"CROSSEX_ACCOUNT_SCOPE": "account"})
            eng.ws_books = SimpleNamespace(bus=bus)

            # #2：0 持仓首单保活不仅拉取 USDC FX，还同步推送给 CandidateBus！
            snap = eng.read_account_snapshot()
            eng.snapshot = snap
            self.assertIn("USDC", snap["external_fx"])
            self.assertIn("USDC", bus._fx_bounds)
            self.assertEqual(eng._trading_fx_band([bn, bybit], now), None)
            band = eng._trading_fx_band([bn, hl], now)
            self.assertEqual(dec(band["bid_min"]), dec("0.9998"))

            # #4：含 USDC/DEX 腿必须走 V2 基线，即使 V1 已就绪也绝不回退 V1！
            v1_key = pair_key("ETH", "binance", "bybit")
            store.save_baseline_state({
                "key": v1_key, "baseline_bps": "0", "mad_bps": "1", "count": 400,
                "first_at": now - 15000, "latest_at": now - 10, "ready": True, "blocked": False,
                "checked_at": now - 10, "at": now - 10,
            })
            with self.assertRaisesRegex(ValueError, "baseline_warming"):
                eng._require_pair_baseline("ETH", [bn, hl])

            # #3：_converged_net_positive 接入 FX 校验：缺 FX 或脱锚时返回 False 拦截自愿平仓，
            # 正常低费盈利时返回 True，且脱锚会立即调用 bus.clear_fx_bounds('USDC')。
            pair = {
                "instruments": [bn.dump(), hl.dump()],
                "config_at_open": {"values": {"min_excess_bps": 15, "min_target_net_bps": 5}},
                "fill": {"buy": {"vwap": "100.00"}, "sell": {"vwap": "100.50"}, "fee_a": "0.00035", "fee_b": "0.00035"},
                "funding": [_funding(now), _funding(now)],
            }
            eng.fees_for = lambda insts, now=None: ["0.00035", "0.00035"]
            # 正常净盈利收敛：100.25/100.25 平仓，总赚 ~50bp 扣 ~14bp 费 -> True
            ok_books = [_book("100.25", "100.26", now), _book("100.24", "100.25", now)]
            self.assertTrue(eng._converged_net_positive(pair, None, [bn, hl], ok_books, dec("1"), now))

            # 三所一致脱锚到 0.97：read_account_snapshot 立即撤销 bus 中的 USDC 边界，且 _converged_net_positive 拦截自愿平仓！
            fx_state["rows"] = _fx_rows(now, okx=("0.9700", "0.9702"), bitget=("0.9700", "0.9702"), bybit=("0.9700", "0.9702"))
            snap_depeg = eng.read_account_snapshot()
            eng.snapshot = snap_depeg
            self.assertNotIn("USDC", bus._fx_bounds)
            self.assertFalse(eng._converged_net_positive(pair, None, [bn, hl], ok_books, dec("1"), now))


if __name__ == "__main__":
    unittest.main()

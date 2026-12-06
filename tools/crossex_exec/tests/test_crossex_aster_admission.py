"""WP1.3 验收：Aster 分腿成交额门槛（零外溢至 CEX）、cash_identity ASTER 现金域与成交额分桶统计。"""
import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.crossex_exec.cash_identity import USDT_CEX, cash_identity, program_contract_identity
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.external_accounting import program_activity
from tools.crossex_exec.maker import quote_maker
from tools.crossex_exec.policy import Instrument, review
from tools.crossex_exec.position_values import position_identity
from tools.crossex_exec.settings import SCHEMA, Settings, aster_volume_bucket, checked_volume_floor, volume_floor
from tools.crossex_exec.storage import Store
from tools.crossex_exec.universe import Universe
from test_exec import intent


def _inst(exchange, base="ALGO"):
    raw = f"{base}_USDT" if exchange == "gate" else (f"{base}-USDT-SWAP" if exchange == "okx" else f"{base}USDT")
    sym = f"{exchange.upper()}_FUTURE_{base}_USDT" if exchange != "bitget" else raw
    spec = Spec(
        base=base,
        quote="USDT",
        qty_step="1",
        min_qty="1",
        max_qty="100000",
        min_notional="5",
        contract_size="1",
    )
    return Instrument(Market(exchange, "future", raw), spec, sym, "0.001")


def _book(bid, ask, now=1000.0):
    return Book([[str(bid), "1000"]], [[str(ask), "1000"]], now, now)


def _funding(now=1000.0):
    return {"rate": "0.0001", "max_abs_24h": "0.0002", "captured_at": now, "next": now + 7200, "interval": 28800, "history_ok": True}


class AsterVolumeFloorTests(unittest.TestCase):
    def test_schema_volume_floor_and_aster_buckets(self):
        self.assertIn("aster_min_quote_volume_usd", SCHEMA)
        self.assertEqual(SCHEMA["aster_min_quote_volume_usd"]["default"], 1000000)
        self.assertEqual(SCHEMA["aster_min_quote_volume_usd"]["min"], 100000)

        values = {"min_quote_volume_usd": 500000, "aster_min_quote_volume_usd": 100000}
        self.assertEqual(volume_floor("aster", values), 100000)
        for cex in ("binance", "bybit", "okx", "gate", "bitget"):
            self.assertEqual(volume_floor(cex, values), 500000)
        # 缺省配置回退到全局 min_quote_volume_usd，兼容旧测试字典。
        self.assertEqual(volume_floor("aster", {"min_quote_volume_usd": 500000}), 500000)

        self.assertEqual(aster_volume_bucket("99999.99"), "<100k")
        self.assertEqual(aster_volume_bucket("100000"), "100k-150k")
        self.assertEqual(aster_volume_bucket("149999.99"), "100k-150k")
        self.assertEqual(aster_volume_bucket("150000"), "150k-500k")
        self.assertEqual(aster_volume_bucket("499999.99"), "150k-500k")
        self.assertEqual(aster_volume_bucket("500000"), ">=500k")
        # 异常输入不得抛出异常，统一返回 None 跳过指标计数。
        for bad_val in (None, True, False, "-1", "nan", "inf", "abc"):
            self.assertIsNone(aster_volume_bucket(bad_val))
        # 异常成交额门槛（负值/NaN/Inf/bool/非数字）必须在 volume_floor 统一 fail-closed。
        for bad_floor in (-1, "-0.01", True, False, None, float("nan"), float("inf"), "abc"):
            with self.assertRaisesRegex(ValueError, "volume_floor_invalid"):
                checked_volume_floor(bad_floor)
            with self.assertRaisesRegex(ValueError, "volume_floor_invalid"):
                volume_floor("aster", {"min_quote_volume_usd": 500000, "aster_min_quote_volume_usd": bad_floor})

    def test_validate_volumes_policy_maker_and_universe_never_spill_to_cex(self):
        aster = _inst("aster", "PORTAL")
        binance = _inst("binance", "PORTAL")
        bybit = _inst("bybit", "PORTAL")
        values = {k: r["default"] for k, r in SCHEMA.items()}
        values["min_quote_volume_usd"] = 500000
        values["aster_min_quote_volume_usd"] = 100000

        # 1) Engine.validate_volumes：Aster 120k + Binance 600k 通过；CEX 400k 或 Aster 90k 必须拒单。
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "t.db") as store:
            now = 1000.0
            universe = Universe(store, clock=lambda: now)
            eng = Engine(store, SimpleNamespace(mapping={}, clock=lambda: now), Mock(), clock=lambda: now)
            eng.universe = universe
            self.assertEqual(eng.validate_volumes([aster, binance], values, ["120000", "600000"]), ["120000", "600000"])
            with self.assertRaisesRegex(ValueError, "volume_too_low"):
                eng.validate_volumes([aster, binance], values, ["95000", "600000"])
            with self.assertRaisesRegex(ValueError, "volume_too_low"):
                eng.validate_volumes([aster, binance], values, ["600000", "450000"])
            with self.assertRaisesRegex(ValueError, "volume_too_low"):
                eng.validate_volumes([binance, bybit], values, ["450000", "600000"])
            # 负门槛/NaN 门槛必须 fail-closed（volume_unknown），绝不允许绕过成交额风控。
            for bad_floor in (-1, float("nan"), True, "bad"):
                bad_vals = dict(values, aster_min_quote_volume_usd=bad_floor)
                with self.assertRaisesRegex(ValueError, "volume_unknown"):
                    eng.validate_volumes([aster, binance], bad_vals, ["0", "600000"])
            self.assertEqual(eng.aster_volume_metrics(), {})

            # 2) Universe.volume_venues：Aster 120k 计入合格所，但 Bybit 400k 不得计入。
            store.set_meta("market_tickers", {
                aster.market.key: {"at": now, "mid": "1.0", "volume": "120000"},
                binance.market.key: {"at": now, "mid": "1.0", "volume": "600000"},
                bybit.market.key: {"at": now, "mid": "1.0", "volume": "400000"},
            })
            universe.compatible_markets = lambda legs: [aster, binance, bybit]
            self.assertEqual(universe.volume_venues([aster, binance], values), {"aster", "binance"})

        # 3) policy.review：支持标量与双腿元组门槛，错误长度 fail-closed。
        now = 1000.0
        books = [_book("1.000", "1.001", now), _book("1.010", "1.011", now)]
        fees = ["0.00035", "0.00035"]
        funding = [_funding(now), _funding(now)]
        res = review(
            [aster, binance], books, fees, funding, ["120000", "600000"], now,
            baseline_bps="0", quantity="20", min_turnover=(100000, 500000),
            min_excess_bps=15, min_target_net_bps=5,
        )
        self.assertIn("net_bps", res)
        with self.assertRaisesRegex(ValueError, "volume_too_low"):
            review(
                [aster, binance], books, fees, funding, ["600000", "450000"], now,
                baseline_bps="0", quantity="20", min_turnover=(100000, 500000),
            )
        with self.assertRaisesRegex(ValueError, "volume_too_low"):
            review(
                [aster, binance], books, fees, funding, ["600000", "600000"], now,
                baseline_bps="0", quantity="20", min_turnover=(100000,),
            )
        for bad_floor in (-1, (-1, 500000), (float("nan"), 500000), (True, 500000)):
            with self.assertRaisesRegex(ValueError, "volume_too_low"):
                review(
                    [aster, binance], books, fees, funding, ["0", "600000"], now,
                    baseline_bps="0", quantity="20", min_turnover=bad_floor,
                )

        # 4) maker.quote_maker：Aster 120k 可报价；Binance 450k 立即 volume_too_low。
        oi = [None, {"unit_verified": True, "market_key": binance.market.key, "at": now, "usd": "5000000"}]
        q = quote_maker(
            [aster, binance], books, fees, {aster.market.key: "0.00014"}, funding,
            ["120000", "600000"], "0", values, "500", "150", oi, now,
        )
        self.assertEqual(q["maker_leg"], 0)
        with self.assertRaisesRegex(ValueError, "volume_too_low"):
            quote_maker(
                [aster, binance], books, fees, {aster.market.key: "0.00014"}, funding,
                ["600000", "450000"], "0", values, "500", "150", oi, now,
            )
        with self.assertRaisesRegex(ValueError, "volume_too_low"):
            quote_maker(
                [aster, binance], books, fees, {aster.market.key: "0.00014"}, funding,
                ["0", "600000"], "0", dict(values, aster_min_quote_volume_usd=-1), "500", "150", oi, now,
            )


class AsterCashIdentityTests(unittest.TestCase):
    def test_aster_crossex_usdt_cash_domain_and_strict_negative_checks(self):
        self.assertIn("ASTER", USDT_CEX)
        expected = dict(route="crossex", exchange_type="ASTER", business="FUTURE",
                        symbol="ASTER_FUTURE_BTC_USDT", quote="USDT", dex="")
        row = dict(symbol="ASTER_FUTURE_BTC_USDT", exchange_type="CROSSEX", coin="USDT",
                   business_type="FUTURE", quote="USDT")
        self.assertEqual(cash_identity(row, expected=expected), expected)

        # 严格负例（含不传 expected 与传 expected 双路径）：错币种、错 quote、错业务类型、错交易所或 USDC DEX 均必须拒绝。
        for bad in (
            {"coin": "USDC"},
            {"quote": "USDC"},
            {"business_type": "SPOT"},
            {"exchange_type": "OKX"},
            {"symbol": "HYPERLIQUID_FUTURE_BTC_USDC", "coin": "USDC", "quote": "USDC"},
            {"symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "coin": "USDC", "quote": "USDC"},
        ):
            mut = dict(row, **bad)
            with self.assertRaises(ValueError):
                cash_identity(mut)
            with self.assertRaises(ValueError):
                cash_identity(mut, expected=expected)

        # position/trade 身份绝不接受 CROSSEX 别名（放宽仅限现金流水 account_book）。
        with self.assertRaises(ValueError):
            position_identity("crossex", "ASTER_FUTURE_BTC_USDT", {"exchange_type": "CROSSEX"})

        # program_activity 全链路核验 ASTER 的 CROSSEX/USDT 费用、实现盈亏与资金费。
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "journal.db") as store:
            order = dict(intent("ASTER"), leg=0, state="TERMINAL", filled="1", vwap="100",
                         pair_id="p-aster", fee=".1", fill_ms=1000, accounting_pending=False)
            order["instrument"]["market"]["exchange"] = "aster"
            order["instrument"]["symbol"] = "ASTER_FUTURE_BTC_USDT"
            self.assertEqual(program_contract_identity(order["instrument"])["exchange_type"], "ASTER")
            store.save_order(order)
            store.save_order(dict(order, cid="ASTER-close", reduce_only=True, vwap="102", fee=".2", fill_ms=1100))
            book = []
            for r in store.iter_orders():
                pnl = "2" if r["reduce_only"] else "0"
                for kind, amount in (("TRADING_FEE", str(-dec(r["fee"]))), ("TRANSACTION", pnl)):
                    book.append(dict(
                        id=r["cid"] + kind, symbol="ASTER_FUTURE_BTC_USDT",
                        exchange_type="CROSSEX", coin="USDT", statement_type=kind,
                        change=amount, create_time="1000",
                    ))
                if not r["reduce_only"]:
                    book.append(dict(book[-1], id=r["cid"] + "funding", statement_type="FUNDING_FEE", change="-.5"))
            activity = dict(complete=True, from_ms=0, to_ms=2000, crossex_book=book, bitget_book=[])
            self.assertEqual(program_activity(store, activity, 2), dec("-0.5"))

            # 本地交易所不匹配或现金流水币种错为 USDC 必须 fail-closed。
            bad_order = copy.deepcopy(order)
            bad_order["instrument"]["market"]["exchange"] = "binance"
            store.save_order(bad_order)
            with self.assertRaises(ValueError):
                program_activity(store, activity, 2)
            store.save_order(order)
            book[0]["coin"] = "USDC"
            with self.assertRaises(ValueError):
                program_activity(store, activity, 2)


if __name__ == "__main__":
    unittest.main()

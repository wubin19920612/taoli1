"""WP2.3 验收：1h 分级资金费截止、原生 USDC 成交与身份账务、无存 USDC 有界程序负债归属与分层开关。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from tools.fill_sim.core import Book, Market, Spec, dec
from tools.crossex_exec.adapters import CrossEx, summarize_fills
from tools.crossex_exec.cash_identity import cash_identity, program_contract_identity
from tools.crossex_exec.inventory import leg_inventory
from tools.crossex_exec.policy import Instrument, exit_reason, review, send_review
from tools.crossex_exec.program_risk import (
    USDC_LIABILITY_ZERO_KEY,
    debt_attribution,
    journal_pnl,
)
from tools.crossex_exec.quote_pricing import trading_fx_band
from tools.crossex_exec.settlement_policy import (
    earliest_exit_deadline,
    exit_buffer_seconds,
    is_funding_near_exit,
    is_funding_near_open,
    merge_refreshed_funding,
    open_buffer_seconds,
)
from tools.crossex_exec.settings import SCHEMA, check_dex_open_switches
from tools.crossex_exec.storage import Store
from tools.crossex_exec.transport import APIError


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


def _fx_rows(now):
    return [
        dict(venue="okx", base="USDC", quote="USDT", market_type="spot", symbol="USDC-USDT",
             bid="0.9999", ask="1.0001", at=now - 2, received_at=now - 1),
        dict(venue="bitget", base="USDC", quote="USDT", market_type="spot", symbol="USDCUSDT",
             bid="0.9999", ask="1.0001", at=now - 2, received_at=now - 1),
        dict(venue="bybit", base="USDC", quote="USDT", market_type="spot", symbol="USDCUSDT",
             bid="0.9999", ask="1.0001", at=now - 2, received_at=now - 1),
    ]


class TieredHourlyFundingPolicyTests(unittest.TestCase):
    def test_hourly_low_rate_vs_high_rate_vs_8h_buffers(self):
        low_1h = {"rate": "0.0010", "interval": 3600, "history_ok": True, "next": 10000}
        high_1h = {"rate": "0.00101", "interval": 3600, "history_ok": True, "next": 10000}
        bad_hist_1h = {"rate": "0.0001", "interval": 3600, "history_ok": False, "next": 10000}
        std_8h = {"rate": "0.0001", "interval": 28800, "history_ok": True, "next": 10000}
        std_4h = {"rate": "0.0001", "interval": 14400, "history_ok": True, "next": 10000}

        # 确认分档：1h |rate| <= 10bp 为 600s / 180s；高费率 1h 与 4h/8h 维持 1800s / 300s。
        self.assertEqual(open_buffer_seconds(low_1h), 600)
        self.assertEqual(exit_buffer_seconds(low_1h), 180)
        self.assertEqual(open_buffer_seconds(high_1h), 1800)
        self.assertEqual(exit_buffer_seconds(high_1h), 300)
        self.assertEqual(open_buffer_seconds(bad_hist_1h), 1800)
        self.assertEqual(open_buffer_seconds(std_8h), 1800)
        self.assertEqual(exit_buffer_seconds(std_8h), 300)
        self.assertEqual(open_buffer_seconds(std_4h), 1800)
        self.assertEqual(exit_buffer_seconds(std_4h), 300)
        # 跨结算豁免初期强制关闭。
        with self.assertRaisesRegex(ValueError, "cross_settlement_exempt_not_supported"):
            open_buffer_seconds(low_1h, cross_settlement_exempt=True)

    def test_per_leg_independent_deadlines_and_persisted_rollover_latch(self):
        now = 10000.0
        # 腿 0 为 8h（距离结算 250s -> 已进入 300s 强制退出）；腿 1 为低费率 1h（距离结算 200s -> 未到 180s）。
        leg_8h = {"rate": "0.0001", "interval": 28800, "next": now + 250, "history_ok": True}
        leg_1h = {"rate": "0.0002", "interval": 3600, "next": now + 200, "history_ok": True}
        self.assertTrue(is_funding_near_exit([leg_8h, leg_1h], now))

        # 腿 0 为 8h（距离结算 500s -> 未到 300s）；腿 1 为低费率 1h（距离结算 200s -> 未到 180s）。
        leg_8h_far = dict(leg_8h, next=now + 500)
        self.assertFalse(is_funding_near_exit([leg_8h_far, leg_1h], now))
        # 推进到距离 1h 结算 179s -> 立即触发退出！
        self.assertTrue(is_funding_near_exit([leg_8h_far, leg_1h], now + 21))

        # 持仓中刷新资金费：若 1h 费率突然飙升至 15bp（>10bp），截止时间立即收紧从 T-180 到 T-300；
        # 若时钟滚过整点且交易所推高 next 到 T+3600，持久化最早截止绝不被抹掉！
        leg_8h_distant = dict(leg_8h, next=now + 1000)
        old_funding = [dict(leg_8h_distant), dict(leg_1h, next=now + 400)]
        old_dl = float(earliest_exit_deadline(old_funding))  # now + 400 - 180 = now + 220
        self.assertEqual(old_dl, now + 220)
        spiked = [dict(leg_8h_distant), dict(leg_1h, next=now + 400, rate="0.0015")]
        merged, tight_dl = merge_refreshed_funding(old_funding, spiked, persisted_deadline=old_dl)
        self.assertEqual(tight_dl, now + 100)  # 收紧到 T - 300
        # 模拟越过整点交易所把 next 滚到 +4000：持久化 deadline 依然锁定在 now + 100！
        rolled = [dict(leg_8h_distant), dict(leg_1h, next=now + 4000, rate="0.0001")]
        _, latched_dl = merge_refreshed_funding(merged, rolled, persisted_deadline=tight_dl)
        self.assertEqual(latched_dl, now + 100)
        self.assertTrue(is_funding_near_exit(rolled, now + 101, persisted_deadline=latched_dl))

        # 刷新响应缺 rate/interval 时不得沿用旧低费率，必须立刻收紧到严格 300s 档！
        missing_rate = [dict(leg_8h_distant), {"next": now + 400}]
        _, tight_missing = merge_refreshed_funding(old_funding, missing_rate, persisted_deadline=old_dl)
        self.assertEqual(tight_missing, now + 100)

        # 无 persisted_deadline 的旧高费率仓位，刷新为低费率时绝不从 T-300 放宽到 T-180！
        old_high = [dict(leg_8h_distant), dict(leg_1h, next=now + 400, rate="0.0015")]
        new_low = [dict(leg_8h_distant), dict(leg_1h, next=now + 400, rate="0.0001")]
        _, never_relaxed = merge_refreshed_funding(old_high, new_low, persisted_deadline=None)
        self.assertEqual(never_relaxed, now + 100)

        # 非有限 / 坏数据必须 fail-closed 触发退出，绝不放行！
        with self.assertRaisesRegex(ValueError, "funding_unknown_or_near"):
            earliest_exit_deadline([{"next": "Infinity", "interval": 3600, "rate": "0.0001"}])
        self.assertTrue(is_funding_near_exit([{"next": "Infinity", "interval": 3600, "rate": "0.0001"}], now))
        self.assertTrue(is_funding_near_exit([{"next": "NaN", "interval": 3600, "rate": "0.0001"}], now))
        self.assertTrue(is_funding_near_exit([], now))
        # 边界精确点：恰好等于 T - W 不触发，超过 0.001s 立即触发。
        exact_1h = [dict(leg_8h_distant), dict(leg_1h, next=now + 180)]
        self.assertFalse(is_funding_near_exit(exact_1h, now))
        self.assertTrue(is_funding_near_exit(exact_1h, now + 0.001))

    def test_review_and_send_review_honor_600s_hourly_open_window(self):
        now = 20000.0
        bn, hl = _inst("binance", "ETH"), _inst("hyperliquid", "ETH")
        band = trading_fx_band("USDC", _fx_rows(now), now)
        books = [Book([["100.00", "100"]], [["100.00", "100"]], now, now),
                 Book([["100.60", "100"]], [["100.62", "100"]], now, now)]
        # CEX 8h 距离结算 5000s，HL 低费率 1h 距离结算 900s（>600s 允许开仓，<1800s 旧规则会被误杀）。
        f_bn = {"rate": "0.0001", "max_abs_24h": "0.0002", "captured_at": now, "next": now + 5000, "interval": 28800, "history_ok": True}
        f_hl_ok = {"rate": "0.0005", "max_abs_24h": "0.0005", "captured_at": now, "next": now + 900, "interval": 3600, "history_ok": True}
        res = review([bn, hl], books, ["0.00035", "0.00035"], [f_bn, f_hl_ok], ["1000000", "1000000"], now,
                     baseline_bps="0", quantity="0.5", min_turnover=100000, fx_band=band)
        self.assertEqual(res["status"], "opened")

        # 同样距离 900s，若 HL 1h 费率高于 10bp（如 15bp），则升级为 1800s 窗口 -> 必须拦截！
        f_hl_high = dict(f_hl_ok, rate="0.0015")
        with self.assertRaisesRegex(ValueError, "funding_unknown_or_near"):
            review([bn, hl], books, ["0.00035", "0.00035"], [f_bn, f_hl_high], ["1000000", "1000000"], now,
                   baseline_bps="0", quantity="0.5", min_turnover=100000, fx_band=band)
        # 低费率 1h 距离 599s (<600s) 也必须拦截！
        f_hl_near = dict(f_hl_ok, next=now + 599)
        with self.assertRaisesRegex(ValueError, "funding_unknown_or_near"):
            review([bn, hl], books, ["0.00035", "0.00035"], [f_bn, f_hl_near], ["1000000", "1000000"], now,
                   baseline_bps="0", quantity="0.5", min_turnover=100000, fx_band=band)

        # exit_reason 支持逐腿 funding_exit_due 覆盖，同时保持旧标量签名兼容。
        self.assertEqual(exit_reason(age=60, spread=10, entry_spread=30, pnl=0, notional=100,
                                     next_funding=500, stale_age=0, funding_exit_due=True), "funding_exit")
        self.assertIsNone(exit_reason(age=60, spread=20, entry_spread=30, pnl=0, notional=100,
                                      next_funding=200, stale_age=0, funding_exit_due=False))


class UsdcFillsIdentityAndBoundedProgramDebtTests(unittest.TestCase):
    def test_usdc_native_fills_rebate_and_unknown_fee_coin_fail_closed_without_dropping_fills(self):
        hl = _inst("hyperliquid", "ETH")
        order = {"oid": "hl-1", "filled": "2", "created_at": 1000, "instrument": hl.dump()}
        rows_ok = [
            {"order_id": "hl-1", "transaction_id": "t1", "symbol": hl.symbol,
             "qty": "1", "price": "2000", "fee_coin": "USDC", "fee": "0.20", "create_time": "1000001", "match_role": "taker"},
            {"order_id": "hl-1", "transaction_id": "t2", "symbol": hl.symbol,
             "qty": "1", "price": "2002", "fee_coin": "USDC", "fee": "0.20", "create_time": "1000002", "match_role": "taker"},
        ]
        summary = summarize_fills(rows_ok, order, gate=True)
        self.assertFalse(summary["accounting_pending"])
        self.assertEqual(dec(summary["fee"]), dec("0.40"))
        self.assertEqual(summary["fees_by_coin"], {"USDC": "0.40"})
        self.assertEqual(dec(summary["vwap"]), dec("2001"))

        # USDC 负手续费返佣校验：必须在 account_book 按 coin='USDC' 精确核对！
        rebate_rows = [dict(rows_ok[0], fee="-0.05", qty="2")]
        http = Mock()
        http.request.side_effect = [
            rebate_rows,
            [{"id": "b1", "business_id": "hl-1", "symbol": hl.symbol, "coin": "USDC",
              "statement_type": "TRADING_FEE", "change": "0.05"}],
        ]
        res_rebate = CrossEx(http).fills(order)
        self.assertEqual(dec(res_rebate["fee"]), dec("-0.05"))
        # 若返佣记在错误币种 USDT -> 拒绝！
        http2 = Mock()
        http2.request.side_effect = [
            rebate_rows,
            [{"id": "b1", "business_id": "hl-1", "symbol": hl.symbol, "coin": "USDT",
              "statement_type": "TRADING_FEE", "change": "0.05"}],
        ]
        with self.assertRaisesRegex(APIError, "invalid_response"):
            CrossEx(http2).fills(order)

        # 未知/异币/缺失手续费币种（例如 GT 或缺失 fee_coin）：绝不丢弃成交，fail-closed 置 accounting_pending=True！
        for bad_row in (dict(rows_ok[0], fee_coin="GT", fee="0.01"), dict(rows_ok[0], fee_coin="", fee="0.01")):
            pending = summarize_fills([bad_row, rows_ok[1]], order, gate=True)
            self.assertTrue(pending["accounting_pending"])
            self.assertIsNone(pending["fee"])
            self.assertEqual(len(pending["fills_detail"]), 2)
            self.assertEqual(dec(pending["vwap"]), dec("2001"))
            # leg_inventory 不因 fee=None+accounting_pending 崩溃（保障平仓/减仓安全），而 journal_pnl 严格阻断新开。
            order_pending = dict(order, leg=0, reduce_only=False, created_at=1000, state="TERMINAL", pair_id="p_unk",
                                 side="buy", position_side="long", **pending)
            inv = leg_inventory([order_pending], 0)
            self.assertEqual(inv["native_qty"], dec("2"))
        # 返佣核验失败时异常上附带 partial_fills，保留成交明细不丢单。
        http3 = Mock()
        http3.request.side_effect = [
            rebate_rows,
            [{"id": "b1", "business_id": "hl-1", "symbol": hl.symbol, "coin": "USDT",
              "statement_type": "TRADING_FEE", "change": "0.05"}],
        ]
        with self.assertRaises(APIError) as ctx:
            CrossEx(http3).fills(order)
        self.assertTrue(getattr(ctx.exception, "partial_fills", {}).get("accounting_pending"))
        self.assertEqual(len(ctx.exception.partial_fills["fills_detail"]), 1)

    def test_cash_identity_allows_hl_lighter_main_usdc_and_blocks_hip3_and_crossex_alias(self):
        hl = _inst("hyperliquid", "ETH")
        lt = _inst("lighter", "ETH")
        self.assertEqual(program_contract_identity(hl.dump())["quote"], "USDC")
        self.assertEqual(program_contract_identity(lt.dump())["quote"], "USDC")

        # 严格禁止 HIP-3 子 DEX（含冒号）与 CROSSEX/USDT 别名！
        hip3 = Instrument(
            Market("hyperliquid", "future", "xyz:ETH"),
            Spec("ETH", "USDC", "1", "0.001", "0.001", "10", "1", None),
            "HYPERLIQUID_FUTURE_xyz:ETH_USDC", "0.01",
        )
        with self.assertRaisesRegex(ValueError, "program_cash_identity"):
            program_contract_identity(hip3.dump())

        expected_hl = program_contract_identity(hl.dump())
        ok_row = {"symbol": hl.symbol, "exchange_type": "HYPERLIQUID", "coin": "USDC", "change": "-0.02"}
        self.assertEqual(cash_identity(ok_row, expected_hl), expected_hl)
        with self.assertRaisesRegex(ValueError, "cash_identity"):
            cash_identity({"symbol": hl.symbol, "exchange_type": "CROSSEX", "coin": "USDT", "change": "-0.02"}, expected_hl)
        with self.assertRaisesRegex(ValueError, "cash_identity"):
            cash_identity({"symbol": hl.symbol, "exchange_type": "CROSSEX", "coin": "USDC", "change": "-0.02"}, expected_hl)

    def test_bounded_program_usdc_liability_attribution_no_usdc_deposit_needed(self):
        now = 20000.0
        hl = _inst("hyperliquid", "ETH")
        lt = _inst("lighter", "ETH")
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "debt.db") as store:
            # 场景 A：无需存 USDC！账户共存外部 io:OAI (margin=200) + 程序 HL ETH 短腿 (margin=5)，
            # CrossEx 报 HYPERLIQUID/USDC 负债 205.50（含外仓保证金 200 + 程序保证金 5 + 0.01 费用 + <=0.50 精度缓冲）。
            prog_order = {
                "cid": "ce-hl-1", "pair_id": "p1", "leg": 1, "side": "sell", "position_side": "short",
                "quantity": "0.01", "price": "1500", "reduce_only": False, "created_at": now - 10,
                "state": "TERMINAL", "filled": "0.01", "vwap": "1500", "fee": "0.01",
                "fill_ms": int((now - 9) * 1000), "accounting_pending": False, "instrument": hl.dump(),
            }
            store.save_order(prog_order)
            snap_mixed = {
                "positions": {
                    "crossex|HYPERLIQUID_FUTURE_io:OAI_USDC|short": dec("1"),
                    f"crossex|{hl.symbol}|short": dec("0.01"),
                },
                "liabilities": [
                    {"route": "crossex", "exchange_type": "HYPERLIQUID", "coin": "USDC",
                     "liability": "205.50", "source_field": "liability"},
                ],
                "raw_positions": {
                    "crossex": [
                        {"symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "position_side": "SHORT",
                         "position_qty": "1", "initial_margin": "200.00"},
                        {"symbol": hl.symbol, "position_side": "SHORT",
                         "position_qty": "0.01", "initial_margin": "5.00"},
                    ],
                    "bitget": [],
                },
                "raw_accounts": {
                    "crossex": {
                        "assets": [
                            {"exchange_type": "CROSSEX", "coin": "USDT", "balance": "500", "liability": "0", "futures_initial_margin": "0"},
                            {"exchange_type": "HYPERLIQUID", "coin": "USDC", "balance": "0",
                             "liability": "205.50", "futures_initial_margin": "205.00"},
                        ],
                    },
                    "bitget": {"assets": []},
                },
            }
            res = debt_attribution(store, snap_mixed, now)
            self.assertEqual(res["blocking"], [])
            self.assertEqual(len(res["external"]), 1)
            self.assertEqual(dec(res["external"][0]["verified_initial_margin"]), dec("205.00"))

            # Codex 审查红线 1：无任何保证金与已实现赤字证据时，绝不放行常驻 5 USDC！
            snap_zero_evidence = {
                "positions": {},
                "liabilities": [{"route": "crossex", "exchange_type": "HYPERLIQUID", "coin": "USDC",
                                 "liability": "5.00", "source_field": "liability"}],
                "raw_positions": {"crossex": [], "bitget": []},
                "raw_accounts": {"crossex": {"assets": [
                    {"exchange_type": "HYPERLIQUID", "coin": "USDC", "balance": "0",
                     "liability": "5.00", "futures_initial_margin": "0"},
                ]}, "bitget": {"assets": []}},
            }
            self.assertEqual(len(debt_attribution(store, snap_zero_evidence, now)["blocking"]), 1)

            # Codex 审查红线 2：未确认本地 INTENT 绝不能为账户保证金/负债背书！
            store.save_order({
                "cid": "ce-hl-intent", "pair_id": "p_int", "leg": 0, "side": "buy", "position_side": "long",
                "quantity": "0.1", "price": "1500", "reduce_only": False, "created_at": now,
                "state": "INTENT", "filled": "0", "accounting_pending": True, "instrument": hl.dump(),
            })
            snap_intent_spoof = {
                "positions": {},
                "liabilities": [{"route": "crossex", "exchange_type": "HYPERLIQUID", "coin": "USDC",
                                 "liability": "150.00", "source_field": "liability"}],
                "raw_positions": {"crossex": [], "bitget": []},
                "raw_accounts": {"crossex": {"assets": [
                    {"exchange_type": "HYPERLIQUID", "coin": "USDC", "balance": "0",
                     "liability": "150.00", "futures_initial_margin": "150.00"},
                ]}, "bitget": {"assets": []}},
            }
            self.assertEqual(len(debt_attribution(store, snap_intent_spoof, now)["blocking"]), 1)

            # 场景 B：平仓后 Lighter 无持仓但遗留 0.12 USDC 真实已核对费用负债 -> 有界归属放行！
            store.save_order({
                "cid": "ce-lt-open", "pair_id": "p2", "leg": 0, "side": "buy", "position_side": "long",
                "quantity": "0.01", "price": "1500", "reduce_only": False, "created_at": now - 20,
                "state": "TERMINAL", "filled": "0.01", "vwap": "1500", "fee": "0.06",
                "fill_ms": int((now - 19) * 1000), "accounting_pending": False, "instrument": lt.dump(),
            })
            store.save_order({
                "cid": "ce-lt-close", "pair_id": "p2", "leg": 0, "side": "sell", "position_side": "long",
                "quantity": "0.01", "price": "1500", "reduce_only": True, "created_at": now - 5,
                "state": "TERMINAL", "filled": "0.01", "vwap": "1500", "fee": "0.06",
                "fill_ms": int((now - 4) * 1000), "accounting_pending": False, "instrument": lt.dump(),
            })
            snap_lt_flat = {
                "positions": {},
                "liabilities": [
                    {"route": "crossex", "exchange_type": "LIGHTER", "coin": "USDC",
                     "liability": "0.12", "source_field": "liability"},
                ],
                "raw_positions": {"crossex": [], "bitget": []},
                "raw_accounts": {
                    "crossex": {"assets": [
                        {"exchange_type": "LIGHTER", "coin": "USDC", "balance": "0",
                         "liability": "0.12", "futures_initial_margin": "0"},
                    ]},
                    "bitget": {"assets": []},
                },
            }
            res_lt = debt_attribution(store, snap_lt_flat, now)
            self.assertEqual(res_lt["blocking"], [])
            self.assertEqual(len(res_lt["external"]), 1)

            # Codex 审查红线 3：历史亏损一旦已观测到零负债锚点（已还清），后续同金额无关借款必须阻断！
            store.set_meta(USDC_LIABILITY_ZERO_KEY, {"LIGHTER|USDC": now})
            self.assertEqual(len(debt_attribution(store, snap_lt_flat, now + 1)["blocking"]), 1)

            # Bitget 负债绝不放行！
            snap_bg = dict(snap_lt_flat, liabilities=[
                {"route": "bitget", "exchange_type": "BITGET", "coin": "USDC", "liability": "0.12", "source_field": "debt"}
            ])
            self.assertEqual(len(debt_attribution(store, snap_bg, now)["blocking"]), 1)

    def test_layered_dex_feature_switches_default_off_and_preserve_usdt(self):
        defaults = {k: v["default"] for k, v in SCHEMA.items()}
        for name in ("hl_data_enabled", "lighter_data_enabled", "usdc_live_enabled", "usdc_maker_enabled", "lighter_live_enabled"):
            self.assertEqual(defaults[name], 0)

        bn, bybit = _inst("binance", "ETH"), _inst("bybit", "ETH")
        hl, lt = _inst("hyperliquid", "ETH"), _inst("lighter", "ETH")
        # 纯 USDT 永不受二期开关影响。
        check_dex_open_switches([bn, bybit], defaults, maker_open=False)
        check_dex_open_switches([bn, bybit], defaults, maker_open=True)

        # 默认关闭阻断 HL/Lighter 新开。
        with self.assertRaisesRegex(ValueError, "usdc_live_disabled"):
            check_dex_open_switches([bn, hl], defaults, maker_open=False)
        # 仅开 usdc_live_enabled 允许 HL Taker，仍阻断 HL Maker 与 Lighter！
        hl_taker = dict(defaults, usdc_live_enabled=1)
        check_dex_open_switches([bn, hl], hl_taker, maker_open=False)
        with self.assertRaisesRegex(ValueError, "usdc_maker_disabled"):
            check_dex_open_switches([bn, hl], hl_taker, maker_open=True)
        with self.assertRaisesRegex(ValueError, "lighter_live_disabled"):
            check_dex_open_switches([bn, lt], hl_taker, maker_open=False)
        # 分别打开对应开关后才放行。
        all_on = dict(hl_taker, usdc_maker_enabled=1, lighter_live_enabled=1)
        check_dex_open_switches([bn, hl], all_on, maker_open=True)
        check_dex_open_switches([bn, lt], all_on, maker_open=True)


if __name__ == "__main__":
    unittest.main()

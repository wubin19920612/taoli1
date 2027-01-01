"""#T080 Astro 实盘留档 Gate CrossEx 真账对账 + 共享腿分摊 + 估算态修复 + API 门禁回归测试。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from auth_helpers import TEST_TOTP_SECRET

from app.core.config import Settings
from app.core.totp import totp_at
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.main import create_app
from app.models.account_connection import AccountConnectionExchange, AccountConnectionSecretPayload
from app.models.mobile import MobileCard, MobileSummary
from app.runtime import cache_census
from app.services.astro_trade_journal import (
    AstroTradeJournalRepository,
    AstroTradeJournalService,
    estimate_round_from_events,
)
from app.services.astro_trade_reconciler import (
    AstroTradeReconcilerService,
    BitgetReconcilerAdapter,
    GateCrossExApiError,
    GateCrossExReconcilerAdapter,
    ReconcileBundle,
    ResolvedBitgetCreds,
    ResolvedCrossExCreds,
    _parse_bitget_uta_book_rows,
    _parse_bitget_uta_pos_history,
    _parse_bitget_uta_trades,
    _parse_book_rows,
    _parse_pos_history,
    _parse_trades,
    match_crossex_backfill_pairs,
    reconcile_rounds_from_bundle,
    resolve_bitget_credentials,
    resolve_gate_crossex_credentials,
)


def _round(
    round_id: str,
    *,
    card_id: str = "c1",
    card_name: str = "ACU-ACU",
    pair_type: str = "FF",
    buy_ex: str = "gc-okx",
    sell_ex: str = "gc-binance",
    symbol_a: str = "ACUUSDT",
    symbol_b: str = "ACUUSDT",
    status: str = "CLOSED",
    opened_at_ms: int = 1_767_100_000_000,
    closed_at_ms: int | None = 1_767_103_600_000,
    peak_notional_usdt: float = 1000.0,
    open_avg_a: float | None = 1.0,
    open_avg_b: float | None = 1.02,
    open_spread_pct: float | None = 2.0,
    close_spread_pct: float | None = 0.5,
    close_realized_profit: float | None = None,
    est_pnl_usdt: float | None = None,
    reconcile_status: str | None = None,
    open_snapshot: dict | None = None,
) -> dict:
    return {
        "round_id": round_id,
        "card_id": card_id,
        "card_name": card_name,
        "pair_type": pair_type,
        "buy_ex": buy_ex,
        "sell_ex": sell_ex,
        "symbol_a": symbol_a,
        "symbol_b": symbol_b,
        "status": status,
        "open_source": "LIVE_OPEN",
        "opened_at_ms": opened_at_ms,
        "closed_at_ms": closed_at_ms,
        "close_reason": "FLAT" if status == "CLOSED" else None,
        "fill_count": 2,
        "add_count": 0,
        "reduce_count": 0,
        "open_signal_id": None,
        "open_signal_strategy": None,
        "open_signal_trigger_mode": None,
        "open_avg_a": open_avg_a,
        "open_avg_b": open_avg_b,
        "peak_notional_usdt": peak_notional_usdt,
        "last_qty_a": 0.0 if status != "OPEN" else 1000.0,
        "last_qty_b": 0.0 if status != "OPEN" else 1000.0,
        "last_avg_open_a": open_avg_a,
        "last_avg_open_b": open_avg_b,
        "last_notional_usdt": 0.0 if status != "OPEN" else peak_notional_usdt,
        "last_unrealized_usdt": 1.0,
        "max_unrealized_usdt": 10.0,
        "min_unrealized_usdt": -1.0,
        "open_spread_pct": open_spread_pct,
        "close_spread_pct": close_spread_pct,
        "close_realized_profit": close_realized_profit,
        "est_pnl_usdt": est_pnl_usdt,
        "est_spread_capture_pct": None,
        "reconcile_status": reconcile_status,
        "open_snapshot_json": json.dumps(open_snapshot or {}, ensure_ascii=False),
        "close_snapshot_json": None,
        "updated_at_ms": closed_at_ms or opened_at_ms,
    }


def _seed_round_sql(db, row: dict):
    cols = [
        "round_id", "card_id", "card_name", "pair_type", "buy_ex", "sell_ex",
        "symbol_a", "symbol_b", "status", "open_source", "opened_at_ms",
        "closed_at_ms", "close_reason", "fill_count", "add_count", "reduce_count",
        "open_avg_a", "open_avg_b", "peak_notional_usdt", "last_qty_a", "last_qty_b",
        "last_avg_open_a", "last_avg_open_b", "last_notional_usdt", "last_unrealized_usdt",
        "open_spread_pct", "close_spread_pct", "close_realized_profit", "est_pnl_usdt",
        "open_snapshot_json", "updated_at_ms",
    ]
    ph = ",".join("?" for _ in cols)
    return db.execute(
        f"INSERT INTO astro_trade_rounds ({','.join(cols)}) VALUES ({ph})",
        [row[c] for c in cols],
    )


def test_reconcile_exact_invariant_and_fee_dedup():
    t0 = 1_767_100_000_000
    r = _round("r-acu", opened_at_ms=t0, closed_at_ms=t0 + 3_600_000)

    raw_trades = [
        # Leg A (gc-okx) LONG open @ 1.00, qty 1000, fee 0.50 (expense)
        {
            "transaction_id": "t1", "order_id": "o1", "symbol": "OKX_FUTURE_ACU_USDT",
            "exchange_type": "OKX", "side": "BUY", "position_side": "LONG",
            "qty": "1000", "price": "1.00", "fee": "0.50", "fee_coin": "USDT", "rpnl": "0",
            "create_time": str(t0 + 1000),
        },
        # Leg B (gc-binance) SHORT open @ 1.02, qty 1000, fee 0.40
        {
            "transaction_id": "t2", "order_id": "o2", "symbol": "BINANCE_FUTURE_ACU_USDT",
            "exchange_type": "BINANCE", "side": "SELL", "position_side": "SHORT",
            "qty": "1000", "price": "1.02", "fee": "0.40", "fee_coin": "USDT", "rpnl": "0",
            "create_time": str(t0 + 1500),
        },
        # Leg A close @ 1.01, rpnl +10, fee 0.25 (rebate test: -0.10 net fee on leg A close? use 0.20)
        {
            "transaction_id": "t3", "order_id": "o3", "symbol": "OKX_FUTURE_ACU_USDT",
            "exchange_type": "OKX", "side": "SELL", "position_side": "LONG",
            "qty": "1000", "price": "1.01", "fee": "0.20", "fee_coin": "USDT", "rpnl": "10.0",
            "create_time": str(t0 + 3_500_000),
        },
        # Leg B close @ 1.015, rpnl +5, rebate -0.05!
        {
            "transaction_id": "t4", "order_id": "o4", "symbol": "BINANCE_FUTURE_ACU_USDT",
            "exchange_type": "BINANCE", "side": "BUY", "position_side": "SHORT",
            "qty": "1000", "price": "1.015", "fee": "-0.05", "fee_coin": "USDT", "rpnl": "5.0",
            "create_time": str(t0 + 3_500_500),
        },
    ]
    raw_book = [
        # MUST BE IGNORED (fee already counted from history_trades!)
        {
            "id": "b1", "statement_type": "TRADING_FEE", "exchange_type": "CROSSEX",
            "coin": "USDT", "symbol": "OKX_FUTURE_ACU_USDT", "change": "-0.50",
            "create_time": str(t0 + 1000),
        },
        {
            "id": "b2", "statement_type": "TRANSACTION", "exchange_type": "CROSSEX",
            "coin": "USDT", "symbol": "OKX_FUTURE_ACU_USDT", "change": "10.0",
            "create_time": str(t0 + 3_500_000),
        },
        # MUST BE IGNORED (transfers)
        {
            "id": "b3", "statement_type": "TRANSFER_IN", "exchange_type": "CROSSEX",
            "coin": "USDT", "symbol": "OKX_FUTURE_ACU_USDT", "change": "5000.0",
            "create_time": str(t0 + 2000),
        },
        # Funding received (+2.50) on CROSSEX/USDT domain (real-world Gate CrossEx quirk!)
        {
            "id": "b4", "statement_type": "FUNDING_FEE", "exchange_type": "CROSSEX",
            "coin": "USDT", "symbol": "BINANCE_FUTURE_ACU_USDT", "change": "2.50",
            "create_time": str(t0 + 1_800_000),
        },
        # Funding paid (-0.80)
        {
            "id": "b5", "statement_type": "FUNDING_FEE", "exchange_type": "CROSSEX",
            "coin": "USDT", "symbol": "OKX_FUTURE_ACU_USDT", "change": "-0.80",
            "create_time": str(t0 + 1_800_100),
        },
        # Liquidation fee (-0.15) -> adds +0.15 to actual_fee_usdt
        {
            "id": "b6", "statement_type": "LIQUIDATION_FEE", "exchange_type": "CROSSEX",
            "coin": "USDT", "symbol": "OKX_FUTURE_ACU_USDT", "change": "-0.15",
            "create_time": str(t0 + 3_510_000),
        },
    ]
    raw_pos = [
        {
            "position_id": "p1", "symbol": "OKX_FUTURE_ACU_USDT", "closed_type": "COMPLETE_CLOSED",
            "closed_pnl": "8.5", "fee": "0.70", "funding_fee": "-0.80",
            "position_side": "LONG", "create_time": str(t0), "update_time": str(t0 + 3_500_000),
        }
    ]

    bundle = ReconcileBundle(
        trades=_parse_trades(raw_trades),
        book_rows=_parse_book_rows(raw_book),
        pos_history=_parse_pos_history(raw_pos),
    )
    [out] = reconcile_rounds_from_bundle(
        target_rounds=[r],
        all_overlap_rounds=[r],
        events_by_round={},
        bundle=bundle,
        now_ms=t0 + 4_000_000,
        account_label="GC主账户",
    )
    assert out.reconcile_status == "VERIFIED"
    assert out.actual_trade_pnl_usdt == pytest.approx(15.0)
    assert out.actual_funding_usdt == pytest.approx(1.70)
    # Fees: 0.50 + 0.40 + 0.20 + (-0.05) + 0.15(liq) = 1.20 (TRADING_FEE -0.50 NOT double-counted!)
    assert out.actual_fee_usdt == pytest.approx(1.20)
    # Strict invariant: trade + funding - fee = net
    assert out.actual_net_pnl_usdt == pytest.approx(15.0 + 1.70 - 1.20)
    assert out.actual_open_spread_pct == pytest.approx(2.0)
    assert out.actual_close_spread_pct == pytest.approx(0.495, abs=1e-3)
    assert out.actual_trade_count == 4
    assert out.actual_funding_count == 2
    assert out.reconcile_meta["pos_history_check"]["A"][0]["position_id"] == "p1"


def test_alias_openai_oai_hl_dex_and_1000x_okx_10x_alignment():
    t0 = 1_767_200_000_000
    # 1) OPENAI (OKX 10x alias: price 10.0 * 10 = 100.0) vs gc-hl:io:OAI (price 102.0)
    r_oai = _round(
        "r-oai",
        card_name="OPENAI-OAI",
        buy_ex="gc-okx",
        sell_ex="gc-hl",
        symbol_a="OPENAI-USDT-SWAP",
        symbol_b="io:OAI",
        opened_at_ms=t0,
        closed_at_ms=t0 + 1_000_000,
        open_snapshot={
            "alias_mult_a": 10.0,
            "alias_mult_b": 1.0,
            "leg_a": {"dex": ""},
            "leg_b": {"dex": "io", "raw_symbol": "io:OAI"},
        },
    )
    # 2) 1000PEPEUSDT (Binance, mult 1000 -> norm 1/1000) vs PEPEUSDT (Bybit, mult 1)
    r_pepe = _round(
        "r-pepe",
        card_name="PEPE",
        buy_ex="gc-binance",
        sell_ex="gc-bybit",
        symbol_a="1000PEPEUSDT",
        symbol_b="PEPEUSDT",
        opened_at_ms=t0,
        closed_at_ms=t0 + 1_000_000,
        open_snapshot={},
    )
    raw_trades = [
        {"transaction_id": "a1", "symbol": "OKX_FUTURE_OPENAI_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "10", "price": "10.0", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "a2", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "1", "price": "102.0", "fee": "0.1", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 + 1100)},
        {"transaction_id": "p1", "symbol": "BINANCE_FUTURE_1000PEPE_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "100", "price": "10.0", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 2000)},
        {"transaction_id": "p2", "symbol": "BYBIT_FUTURE_PEPE_USDT", "exchange_type": "BYBIT", "side": "SELL", "position_side": "SHORT", "qty": "100000", "price": "0.0103", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 2100)},
    ]
    bundle = ReconcileBundle(trades=_parse_trades(raw_trades), book_rows=[], pos_history=[])
    out_oai, out_pepe = reconcile_rounds_from_bundle(
        target_rounds=[r_oai, r_pepe],
        all_overlap_rounds=[r_oai, r_pepe],
        events_by_round={},
        bundle=bundle,
        now_ms=t0 + 2_000_000,
    )
    assert out_oai.reconcile_status == "VERIFIED"
    assert out_oai.actual_open_spread_pct == pytest.approx(2.0)
    assert out_pepe.reconcile_status == "VERIFIED"
    assert out_pepe.actual_open_spread_pct == pytest.approx(3.0)


def test_shared_leg_detection_and_proportional_allocation():
    t0 = 1_767_300_000_000
    # Card 1: gc-binance OPENAI -> gc-hl:io:OAI (active 0..60m, vol 3000 U)
    r1 = _round(
        "r-s1", card_id="c1", card_name="OPENAI-OAI-BN",
        buy_ex="gc-binance", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI",
        opened_at_ms=t0, closed_at_ms=t0 + 3_600_000, peak_notional_usdt=3000.0,
        open_avg_a=100.0, open_avg_b=101.0,
        open_snapshot={"leg_b": {"dex": "io"}},
    )
    # Card 2: gc-okx OPENAI -> gc-hl:io:OAI (active 20..60m, vol 1000 U)
    r2 = _round(
        "r-s2", card_id="c2", card_name="OPENAI-OAI-OKX",
        buy_ex="gc-okx", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI",
        opened_at_ms=t0 + 1_200_000, closed_at_ms=t0 + 3_600_000, peak_notional_usdt=1000.0,
        open_avg_a=100.0, open_avg_b=101.0,
        open_snapshot={"leg_b": {"dex": "io"}},
    )
    # Fill events for volume share in overlap window: r1=3000U (75%), r2=1000U (25%)
    events_by_round = {
        "r-s1": [
            {"observed_at_ms": t0 + 1_500_000, "delta_b": 30.0, "qty_b_after": 30.0, "avg_open_b": 101.0, "notional_after": 6000.0},
        ],
        "r-s2": [
            {"observed_at_ms": t0 + 1_500_000, "delta_b": 10.0, "qty_b_after": 10.0, "avg_open_b": 101.0, "notional_after": 2000.0},
        ],
    }
    raw_trades = [
        # Exclusive trade for r1 on non-shared leg gc-binance
        {"transaction_id": "bn1", "symbol": "BINANCE_FUTURE_OPENAI_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "30", "price": "100", "fee": "1.0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 10_000)},
        # Exclusive trade for r2 on non-shared leg gc-okx (double-leg complete -> SHARED_LEG)
        {"transaction_id": "okx2", "symbol": "OKX_FUTURE_OPENAI_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "10", "price": "10", "fee": "0.0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1_210_000)},
        # Exclusive HL fill BEFORE r2 opened -> 100% belongs to r1
        {"transaction_id": "hl_pre", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "10", "price": "101", "fee": "0.4", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 + 300_000)},
        # Shared HL open during overlap @ 101 -> 75% r1 (22.5) / 25% r2 (7.5)
        {"transaction_id": "hl_open_ov", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "30", "price": "101", "fee": "0.0", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 + 1_495_000)},
        # Shared HL close during overlap @ 100 -> 75% r1 (30) / 25% r2 (10); 刻意设置失真合仓 rpnl=999 验证已被禁用
        {"transaction_id": "hl_ov", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "BUY", "position_side": "SHORT", "qty": "40", "price": "100", "fee": "2.0", "fee_coin": "USDC", "rpnl": "999.0", "create_time": str(t0 + 2_000_000)},
    ]
    bundle = ReconcileBundle(trades=_parse_trades(raw_trades), book_rows=[], pos_history=[])
    out1, out2 = reconcile_rounds_from_bundle(
        target_rounds=[r1, r2],
        all_overlap_rounds=[r1, r2],
        events_by_round=events_by_round,
        bundle=bundle,
        now_ms=t0 + 4_000_000,
    )
    assert out1.reconcile_status == "SHARED_LEG"
    assert out2.reconcile_status == "SHARED_LEG"
    assert out1.reconcile_meta["shared_legs"] == ["B"]
    assert out1.reconcile_meta["shared_leg_peers"][0]["card_name"] == "OPENAI-OAI-OKX"
    # 移动均价子账本：均价 101 -> 平仓 100，r1=30*(101-100)=30.0，r2=10*(101-100)=10.0（完全不受失真 rpnl=999 污染）
    assert (out1.actual_trade_pnl_usdt or 0.0) + (out2.actual_trade_pnl_usdt or 0.0) == pytest.approx(40.0)
    assert (out1.actual_fee_usdt or 0.0) + (out2.actual_fee_usdt or 0.0) == pytest.approx(3.40)
    assert out1.actual_trade_pnl_usdt == pytest.approx(30.0)
    assert out2.actual_trade_pnl_usdt == pytest.approx(10.0)
    assert out1.actual_fee_usdt == pytest.approx(1.0 + 0.4 + 1.5)
    assert out2.actual_fee_usdt == pytest.approx(0.5)
    assert out1.reconcile_meta["leg_breakdown"]["B"]["trade_pnl"] == pytest.approx(30.0)
    assert out2.reconcile_meta["leg_breakdown"]["B"]["trade_pnl"] == pytest.approx(10.0)


def test_partial_leg_non_gc_and_preserve_verified_on_miss():
    t0 = 1_767_400_000_000
    r_partial = _round("r-part", buy_ex="gc-okx", sell_ex="bitget", opened_at_ms=t0, closed_at_ms=t0 + 1_000_000)
    r_verified = _round("r-ver", buy_ex="gc-okx", sell_ex="gc-bybit", opened_at_ms=t0, closed_at_ms=t0 + 1_000_000, reconcile_status="VERIFIED")
    raw_trades = [
        {"transaction_id": "x1", "symbol": "OKX_FUTURE_ACU_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "10", "price": "1.0", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
    ]
    bundle = ReconcileBundle(trades=_parse_trades(raw_trades), book_rows=[], pos_history=[])
    [out_p] = reconcile_rounds_from_bundle(
        target_rounds=[r_partial], all_overlap_rounds=[r_partial], events_by_round={}, bundle=bundle, now_ms=t0 + 2_000_000
    )
    assert out_p.reconcile_status == "PARTIAL"
    assert out_p.reconcile_meta["verified_legs"] == ["A"]
    assert out_p.reconcile_meta["estimated_legs"] == ["B"]

    # Empty bundle must NOT overwrite existing VERIFIED
    [out_v] = reconcile_rounds_from_bundle(
        target_rounds=[r_verified],
        all_overlap_rounds=[r_verified],
        events_by_round={},
        bundle=ReconcileBundle(trades=[], book_rows=[], pos_history=[]),
        now_ms=t0 + 2_000_000,
    )
    assert out_v.preserve_existing_actuals is True
    assert out_v.reconcile_status == "VERIFIED"
    assert out_v.retryable is True


def test_estimate_round_from_events_sums_all_reduces_and_fixes_spread():
    # Simulate ENJ-ENJ: 32 REDUCE slices + tiny final CLOSE (realized_profit=None)
    events = [
        {"event_type": "OPEN", "qty_a_before": 0.0, "qty_b_before": 0.0, "delta_a": 3300.0, "delta_b": 3300.0, "avg_open_a": 1.00, "avg_open_b": 1.02, "open_spread_pct": 0.34, "close_spread_pct": None, "notional_after": 6600.0},
    ]
    for _ in range(32):
        events.append({
            "event_type": "REDUCE", "qty_a_before": 1000.0, "qty_b_before": 1000.0,
            "delta_a": -100.0, "delta_b": -100.0, "avg_open_a": 1.00, "avg_open_b": 1.02,
            "open_spread_pct": 0.34, "close_spread_pct": 0.50, "notional_after": 1800.0,
            "unrealized_usdt": 1.12,
        })
    events.append({
        "event_type": "CLOSE", "qty_a_before": 100.0, "qty_b_before": 100.0,
        "delta_a": -100.0, "delta_b": -100.0, "avg_open_a": 1.00, "avg_open_b": 1.02,
        "open_spread_pct": 0.34, "close_spread_pct": 0.50, "notional_after": 0.0,
        "unrealized_usdt": 1.12,
    })
    res = estimate_round_from_events(events, open_avg_a=1.00, open_avg_b=1.02, open_spread_pct=0.34)
    assert res["est_pnl_source"] == "reduce_events_spread_sum"
    # Each slice ~101 U * (2.0% - 0.5%) = 1.515 U, 33 slices = 49.995 U (vs old residual $1.12!)
    assert res["est_pnl_usdt"] == pytest.approx(33 * 101.0 * 0.015, rel=1e-3)
    assert res["open_spread_pct"] == pytest.approx(2.0)
    assert res["est_spread_capture_pct"] == pytest.approx(1.5)


async def test_gate_adapter_uses_statement_type_and_1based_paging():
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        path = request.url.path
        page = request.url.params.get("page")
        if path.endswith("/history_trades"):
            if page == "1":
                return httpx.Response(200, json=[
                    {"transaction_id": "tx1", "symbol": "OKX_FUTURE_ACU_USDT", "exchange_type": "OKX", "side": "BUY", "qty": "1", "price": "1", "fee": "0.01", "fee_coin": "USDT", "create_time": "1767100001000"}
                ])
            return httpx.Response(200, json=[])
        if path.endswith("/account_book"):
            assert "statement_type" not in request.url.params or request.url.params["statement_type"]
            assert "type" not in request.url.params
            return httpx.Response(200, json=[
                {"id": "bk1", "statement_type": "FUNDING_FEE", "exchange_type": "CROSSEX", "coin": "USDT", "symbol": "OKX_FUTURE_ACU_USDT", "change": "0.25", "create_time": "1767100002000"}
            ])
        if path.endswith("/history_positions"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GateCrossExReconcilerAdapter(http_client=client)
        creds = ResolvedCrossExCreds(status="ok", message="ok", account_label="test", api_key="k", api_secret="s")
        bundle = await adapter.fetch_bundle(start_ms=1_767_100_000_000, end_ms=1_767_100_100_000, creds=creds)

    assert len(bundle.trades) == 1
    assert len(bundle.book_rows) == 1
    assert all(req.method == "GET" for req in seen_requests)
    assert all(req.url.params.get("page") == "1" for req in seen_requests)
    assert all("SIGN" in req.headers and "KEY" in req.headers for req in seen_requests)


async def test_schema_migration_idempotent_and_preserves_legacy_rows(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    db = await connect_database(db_path)
    try:
        # Simulate pre-T080 legacy table without reconcile columns
        await db.execute(
            """
            CREATE TABLE astro_trade_rounds (
              round_id TEXT PRIMARY KEY, card_id TEXT NOT NULL, card_name TEXT NOT NULL,
              pair_type TEXT NOT NULL, buy_ex TEXT NOT NULL, sell_ex TEXT NOT NULL,
              symbol_a TEXT, symbol_b TEXT, status TEXT NOT NULL, open_source TEXT NOT NULL,
              opened_at_ms INTEGER NOT NULL, closed_at_ms INTEGER, close_reason TEXT,
              fill_count INTEGER NOT NULL DEFAULT 1, add_count INTEGER NOT NULL DEFAULT 0,
              reduce_count INTEGER NOT NULL DEFAULT 0, open_signal_id TEXT,
              open_signal_strategy TEXT, open_signal_trigger_mode TEXT,
              open_avg_a REAL, open_avg_b REAL, peak_notional_usdt REAL NOT NULL DEFAULT 0,
              last_qty_a REAL NOT NULL DEFAULT 0, last_qty_b REAL NOT NULL DEFAULT 0,
              last_avg_open_a REAL, last_avg_open_b REAL, last_notional_usdt REAL NOT NULL DEFAULT 0,
              last_unrealized_usdt REAL, max_unrealized_usdt REAL, min_unrealized_usdt REAL,
              open_spread_pct REAL, close_spread_pct REAL, close_realized_profit REAL,
              est_pnl_usdt REAL, est_spread_capture_pct REAL,
              open_snapshot_json TEXT NOT NULL DEFAULT '{}', close_snapshot_json TEXT,
              updated_at_ms INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            "INSERT INTO astro_trade_rounds VALUES ('old-1','c1','INIT','FF','gc-okx','gc-bybit','INIT','INIT','CLOSED','LIVE_OPEN',1000,2000,'FLAT',2,0,0,NULL,NULL,NULL,1.0,1.02,500,0,0,1.0,1.02,0,1.0,2.0,0.0,2.0,0.5,NULL,1.0,1.5,'{}',NULL,2000)"
        )
        await db.commit()
        await initialize_schema(db)
        await initialize_schema(db)  # second run must be 100% idempotent
        repo = AstroTradeJournalRepository(db)
        res = await repo.query_journal()
        assert res["total"] == 1
        assert res["items"][0]["round_id"] == "old-1"
        assert res["items"][0]["reconcile_status"] == "ESTIMATED"
        assert res["summary"]["estimated_count"] == 1
    finally:
        await db.close()


async def test_reconcile_endpoint_auth_singleflight_cooldown_and_auto_retry(tmp_path):
    settings = Settings(
        environment="production",
        dashboard_password="fixture",
        dashboard_totp_secret=TEST_TOTP_SECRET,
        database_url=f"sqlite:///{tmp_path / 'radar.db'}",
    )
    app = create_app(settings=settings, start_background_workers=False)
    async with app.router.lifespan_context(app):
        assert "astro_trade_journal._reconcile_tasks" in cache_census.SERVICE_PATHS
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
            # 1) Unauthenticated -> 401
            r401 = await client.post(
                "/api/astro/cards/journal/reconcile",
                json={"mode": "unreconciled"},
                headers={"X-Taoli-Intent": "astro-card-write"},
            )
            assert r401.status_code == 401

            # Login full session
            step = int(time.time()) // 30
            login = await client.post(
                "/api/auth/login",
                json={"password": "fixture", "scope": "full", "code": totp_at(TEST_TOTP_SECRET, step)},
            )
            assert login.status_code == 200

            # 2) Missing X-Taoli-Intent -> 403
            r403 = await client.post("/api/astro/cards/journal/reconcile", json={"mode": "unreconciled"})
            assert r403.status_code == 403

            # 3) No Gate CrossEx key -> 200 with key_configured=False
            r_unconf = await client.post(
                "/api/astro/cards/journal/reconcile",
                json={"mode": "unreconciled"},
                headers={"X-Taoli-Intent": "astro-card-write"},
            )
            assert r_unconf.status_code == 200
            body = r_unconf.json()
            assert body["ok"] is False and body["key_configured"] is False and body["status"] == "unconfigured"

            # 4) Immediate repeat hits cooldown -> 429
            r429 = await client.post(
                "/api/astro/cards/journal/reconcile",
                json={"mode": "unreconciled"},
                headers={"X-Taoli-Intent": "astro-card-write"},
            )
            assert r429.status_code == 429

            # 5) Mock busy lock -> 409
            rec: AstroTradeReconcilerService = app.state.astro_trade_reconciler
            await rec._lock.acquire()
            try:
                r409 = await client.post(
                    "/api/astro/cards/journal/reconcile",
                    json={"mode": "unreconciled"},
                    headers={"X-Taoli-Intent": "astro-card-write"},
                )
                assert r409.status_code == 409
            finally:
                rec._lock.release()

        # 6) Auto-reconcile retry once on retryable=True
        fake_rec = SimpleNamespace(
            reconcile=AsyncMock(side_effect=[
                {"ok": True, "key_configured": True, "retryable": True},
                {"ok": True, "key_configured": True, "retryable": False},
            ])
        )
        journal: AstroTradeJournalService = app.state.astro_trade_journal
        journal.reconciler = fake_rec
        journal._auto_reconcile_delay_s = 0.01
        journal._auto_reconcile_retry_delay_s = 0.01
        journal._schedule_auto_reconcile("r-auto-1")
        await asyncio.sleep(0.1)
        assert fake_rec.reconcile.call_count == 2
        assert "r-auto-1" not in journal._reconcile_tasks


async def test_resolve_creds_rejects_multiple_gate_crossex_connections():
    conn1 = SimpleNamespace(id="1", enabled=True, exchange=AccountConnectionExchange.GATE_CROSSEX, account_label="GC-1")
    conn2 = SimpleNamespace(id="2", enabled=True, exchange=AccountConnectionExchange.GATE_CROSSEX, account_label="GC-2")
    creds = AccountConnectionSecretPayload(api_key="k", api_secret="s")
    svc = SimpleNamespace(storage_ready=True, list_enabled_connections_with_credentials=AsyncMock(return_value=[(conn1, creds), (conn2, creds)]))
    res = await resolve_gate_crossex_credentials(svc)
    assert res.status == "ambiguous_account"


def test_redteam_spot_rpnl_zero_ratio_fr_serial_adjacent_and_us_stock_book():
    t0 = 1_767_500_000_000
    # 1) P0: SF 现货腿平仓 rpnl="0" 不得短路 VWAP
    r_sf = _round(
        "r-sf", pair_type="SF", buy_ex="gc-binance", sell_ex="gc-bybit",
        symbol_a="ACUUSDT", symbol_b="ACUUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 600_000,
    )
    sf_trades = [
        {"transaction_id": "sf1", "symbol": "BINANCE_SPOT_ACU_USDT", "exchange_type": "BINANCE", "business_type": "SPOT", "side": "BUY", "qty": "100", "price": "1.00", "fee": "0.10", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "sf2", "symbol": "BINANCE_SPOT_ACU_USDT", "exchange_type": "BINANCE", "business_type": "SPOT", "side": "SELL", "qty": "100", "price": "1.05", "fee": "0.10", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 300_000)},
        {"transaction_id": "sf3", "symbol": "BYBIT_FUTURE_ACU_USDT", "exchange_type": "BYBIT", "side": "SELL", "position_side": "SHORT", "qty": "100", "price": "1.06", "fee": "0.05", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "sf4", "symbol": "BYBIT_FUTURE_ACU_USDT", "exchange_type": "BYBIT", "side": "BUY", "position_side": "SHORT", "qty": "100", "price": "1.055", "fee": "0.05", "fee_coin": "USDT", "rpnl": "0.50", "create_time": str(t0 + 300_000)},
    ]
    [out_sf] = reconcile_rounds_from_bundle(
        target_rounds=[r_sf], all_overlap_rounds=[r_sf], events_by_round={},
        bundle=ReconcileBundle(trades=_parse_trades(sf_trades), book_rows=[], pos_history=[]),
        now_ms=t0 + 700_000,
    )
    assert out_sf.reconcile_status == "VERIFIED"
    # 现货多头 VWAP (1.05-1.00)*100 = +5.00 + 合约空头 rpnl +0.50 = +5.50
    assert out_sf.actual_trade_pnl_usdt == pytest.approx(5.50)
    assert out_sf.actual_net_pnl_usdt == pytest.approx(5.50 - 0.30)

    # 2) P1: FR 跨币种比值卡不伪造价差；同标的 FR 卡保留价差
    r_cross_fr = _round(
        "r-cfr", pair_type="FR", card_name="BTC-ETH", symbol_a="BTCUSDT", symbol_b="ETHUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 600_000,
    )
    r_same_fr = _round(
        "r-sfr", pair_type="FR", card_name="ENJ-ENJ", symbol_a="ENJUSDT", symbol_b="ENJUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 600_000,
    )
    fr_trades = [
        {"transaction_id": "c1", "symbol": "OKX_FUTURE_BTC_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "1", "price": "100", "fee": "0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "c2", "symbol": "BINANCE_FUTURE_ETH_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "SHORT", "qty": "1", "price": "200", "fee": "0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "s1", "symbol": "OKX_FUTURE_ENJ_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "10", "price": "1.0", "fee": "0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "s2", "symbol": "BINANCE_FUTURE_ENJ_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "SHORT", "qty": "10", "price": "1.03", "fee": "0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
    ]
    out_cfr, out_sfr = reconcile_rounds_from_bundle(
        target_rounds=[r_cross_fr, r_same_fr], all_overlap_rounds=[r_cross_fr, r_same_fr], events_by_round={},
        bundle=ReconcileBundle(trades=_parse_trades(fr_trades), book_rows=[], pos_history=[]),
        now_ms=t0 + 700_000,
    )
    assert out_cfr.actual_open_spread_pct is None
    assert out_sfr.actual_open_spread_pct == pytest.approx(3.0)

    # 3) P1: 串行相邻轮次（闭开间隔 0ms，均在 [-60s,+120s] 扩窗内）严禁误标 SHARED_LEG 或跨轮串账
    r_prev = _round(
        "r-prev", buy_ex="gc-okx", sell_ex="gc-binance", symbol_a="ACUUSDT", symbol_b="ACUUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 300_000,
    )
    r_next = _round(
        "r-next", buy_ex="gc-okx", sell_ex="gc-binance", symbol_a="ACUUSDT", symbol_b="ACUUSDT",
        opened_at_ms=t0 + 300_000, closed_at_ms=t0 + 600_000,
    )
    ser_trades = [
        {"transaction_id": "sp1", "symbol": "OKX_FUTURE_ACU_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "10", "price": "1.0", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "sp2", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "SHORT", "qty": "10", "price": "1.02", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "sn1", "symbol": "OKX_FUTURE_ACU_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "20", "price": "1.1", "fee": "0.2", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 301_000)},
        {"transaction_id": "sn2", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "SHORT", "qty": "20", "price": "1.12", "fee": "0.2", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 301_000)},
    ]
    out_prev, out_next = reconcile_rounds_from_bundle(
        target_rounds=[r_prev, r_next], all_overlap_rounds=[r_prev, r_next], events_by_round={},
        bundle=ReconcileBundle(trades=_parse_trades(ser_trades), book_rows=[], pos_history=[]),
        now_ms=t0 + 700_000,
    )
    assert out_prev.reconcile_status == "VERIFIED"
    assert out_next.reconcile_status == "VERIFIED"
    assert out_prev.actual_fee_usdt == pytest.approx(0.2)
    assert out_next.actual_fee_usdt == pytest.approx(0.4)

    # 4) P1: CROSSEX USDC 资费放行、US_STOCK_AAPL_USDT 剥前缀防撞 "US"、raw_symbol 优先
    parsed_book = _parse_book_rows([
        {"id": "usdc1", "statement_type": "FUNDING_FEE", "exchange_type": "CROSSEX", "coin": "USDC", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "change": "1.25", "create_time": str(t0 + 5000)},
        {"id": "stk1", "statement_type": "SECURITY_DIVIDEND", "exchange_type": "CROSSEX", "coin": "USD", "symbol": "US_STOCK_AAPL_USDT", "change": "2.50", "create_time": str(t0 + 6000)},
    ])
    assert len(parsed_book) == 2
    assert parsed_book[0].canonical_base == "OPENAI" and parsed_book[0].coin == "USDC"
    assert parsed_book[1].canonical_base == "AAPL" and parsed_book[1].coin == "USD"

    r_raw_prio = _round(
        "r-raw", buy_ex="gc-binance", sell_ex="gc-bybit",
        symbol_a="PEPEUSDT", symbol_b="PEPEUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 600_000,
        open_snapshot={"leg_a": {"raw_symbol": "1000PEPEUSDT"}, "leg_b": {"raw_symbol": "PEPEUSDT"}},
    )
    raw_prio_trades = [
        {"transaction_id": "rp1", "symbol": "BINANCE_FUTURE_1000PEPE_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "100", "price": "10.0", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "rp2", "symbol": "BYBIT_FUTURE_PEPE_USDT", "exchange_type": "BYBIT", "side": "SELL", "position_side": "SHORT", "qty": "100000", "price": "0.0102", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
    ]
    [out_raw] = reconcile_rounds_from_bundle(
        target_rounds=[r_raw_prio], all_overlap_rounds=[r_raw_prio], events_by_round={},
        bundle=ReconcileBundle(trades=_parse_trades(raw_prio_trades), book_rows=[], pos_history=[]),
        now_ms=t0 + 700_000,
    )
    assert out_raw.actual_open_spread_pct == pytest.approx(2.0)


async def test_redteam_single_round_expands_peers_and_unreconciled_skips_clean_partial(tmp_path):
    db = await connect_database(str(tmp_path / "peer.db"))
    try:
        await initialize_schema(db)
        t0 = int((datetime.now(UTC) - timedelta(hours=2)).timestamp() * 1000)
        # Seed two overlapping rounds sharing gc-hl:io:OAI + one clean closed PARTIAL round
        await _seed_round_sql(db, _round("p-1", card_id="c1", card_name="OAI-1", buy_ex="gc-binance", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI", opened_at_ms=t0, closed_at_ms=t0 + 3_600_000, peak_notional_usdt=1000.0, open_avg_a=100.0, open_avg_b=102.0, open_snapshot={"leg_b": {"dex": "io"}}))
        await _seed_round_sql(db, _round("p-2", card_id="c2", card_name="OAI-2", buy_ex="gc-okx", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI", opened_at_ms=t0 + 600_000, closed_at_ms=t0 + 3_600_000, peak_notional_usdt=1000.0, open_avg_a=100.0, open_avg_b=102.0, open_snapshot={"leg_b": {"dex": "io"}}))
        await _seed_round_sql(db, _round("p-part", card_id="c3", card_name="PART", buy_ex="gc-okx", sell_ex="bitget", opened_at_ms=t0, closed_at_ms=t0 + 600_000))
        await db.execute("UPDATE astro_trade_rounds SET reconcile_status = 'PARTIAL', reconcile_error = NULL WHERE round_id = 'p-part'")
        await db.commit()

        repo = AstroTradeJournalRepository(db)
        unrec = await repo.list_rounds_for_reconcile(mode="unreconciled")
        assert {r["round_id"] for r in unrec} == {"p-1", "p-2"}

        fake_bundle = ReconcileBundle(
            trades=_parse_trades([
                {"transaction_id": "t_open_a1", "symbol": "BINANCE_FUTURE_OPENAI_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "5", "price": "100", "fee": "0.0", "fee_coin": "USDT", "rpnl": "0.0", "create_time": str(t0 + 10_000)},
                {"transaction_id": "t_open_a2", "symbol": "OKX_FUTURE_OPENAI_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "5", "price": "10", "fee": "0.0", "fee_coin": "USDT", "rpnl": "0.0", "create_time": str(t0 + 610_000)},
                {"transaction_id": "t_open", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "10", "price": "102", "fee": "0.0", "fee_coin": "USDC", "rpnl": "0.0", "create_time": str(t0 + 900_000)},
                {"transaction_id": "t_ov", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "BUY", "position_side": "SHORT", "qty": "10", "price": "100", "fee": "1.0", "fee_coin": "USDC", "rpnl": "20.0", "create_time": str(t0 + 1_200_000)},
            ]),
            book_rows=[],
            pos_history=[],
        )
        fake_adapter = SimpleNamespace(fetch_bundle=AsyncMock(return_value=fake_bundle))
        conn_svc = SimpleNamespace(
            storage_ready=True,
            list_enabled_connections_with_credentials=AsyncMock(
                return_value=[(SimpleNamespace(id="1", enabled=True, exchange=AccountConnectionExchange.GATE_CROSSEX, account_label="GC"), AccountConnectionSecretPayload(api_key="k", api_secret="s"))]
            ),
        )
        rec = AstroTradeReconcilerService(repo, account_connection_service=conn_svc, adapter=fake_adapter, min_single_interval_s=0.0)
        res = await rec.reconcile(round_id="p-1", force=True, respect_cooldown=False)
        assert res["ok"] is True
        assert set(res["updated_round_ids"]) >= {"p-1", "p-2"}
        q = await repo.query_journal()
        by_id = {it["round_id"]: it for it in q["items"]}
        assert by_id["p-1"]["reconcile_status"] == "SHARED_LEG"
        assert by_id["p-2"]["reconcile_status"] == "SHARED_LEG"
        assert by_id["p-1"]["actual_trade_pnl_usdt"] + by_id["p-2"]["actual_trade_pnl_usdt"] == pytest.approx(20.0)
    finally:
        await db.close()


# =====================================================================
# v2 新增回归测试：共享腿非对称因果窗 + 移动均价子账本 + 资金费精确分摊
#                + CrossEx 90天回溯 + Analytics 聚合与隔离
# =====================================================================


def test_v2_shared_leg_55860_4edd7039_a66269bc_and_moving_avg_no_cost_travel():
    """真实线上三卡并发场景：
    - 4edd7039（老仓 RECOVERED_ON_STARTUP，gc-gate -> gc-hl:io:OAI，底仓 20 @ 1586）
    - #55860（短线卡，gc-binance -> gc-hl:io:OAI，开仓 7 @ 1402 / 1503，平仓 @ 1385 / 1475）
    - a66269bc（在途并发卡，gc-binance -> gc-lighter，0 次减仓，仅开仓 2 @ 1395）
    验证：
    1) #55860 禁用合仓 rpnl（即使交易所返回虚高 rpnl=+555），按移动均价真实结算约 +77 U 而非 +435 U；
    2) a66269bc（0 次减仓）平仓权重为 0.0，绝不背负 #55860 的 A 腿平仓亏损；
    3) 4edd7039 底仓受 RECOVERED_ON_STARTUP 初始化且跳过 opened_at_ms 前 pad 窗防重计，老仓不被短线平仓错算。
    """
    t0 = 1_767_100_000_000
    r_old = {
        **_round(
            "4edd7039", card_id="c-old", card_name="OPENAI-OAI-OLD",
            buy_ex="gc-gate", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI",
            status="OPEN", opened_at_ms=t0, closed_at_ms=None, peak_notional_usdt=60000.0,
            open_avg_a=1490.0, open_avg_b=1586.0, open_snapshot={"leg_b": {"dex": "io"}},
        ),
        "open_source": "RECOVERED_ON_STARTUP",
    }
    r_55860 = _round(
        "acf3b84d", card_id="c-55860", card_name="OPENAI-OAI",
        buy_ex="gc-binance", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI",
        status="CLOSED", opened_at_ms=t0 + 3_600_000, closed_at_ms=t0 + 7_200_000,
        peak_notional_usdt=20000.0, open_avg_a=1402.0, open_avg_b=1503.0,
        open_snapshot={"leg_b": {"dex": "io"}},
    )
    r_open = _round(
        "a66269bc", card_id="c-open", card_name="OPENAI-OPENAI",
        buy_ex="gc-binance", sell_ex="gc-lighter", symbol_a="OPENAIUSDT", symbol_b="OPENAIUSDT",
        status="OPEN", opened_at_ms=t0 + 4_000_000, closed_at_ms=None,
        peak_notional_usdt=6000.0, open_avg_a=1395.0, open_avg_b=1564.0,
    )

    events_by_round = {
        "4edd7039": [
            {"event_type": "RECOVERED_OPEN", "observed_at_ms": t0, "qty_a_before": 0, "qty_a_after": 20.0, "qty_b_before": 0, "qty_b_after": 20.0, "avg_open_a": 1490.0, "avg_open_b": 1586.0, "notional_after": 60000.0},
        ],
        "acf3b84d": [
            {"event_type": "OPEN", "observed_at_ms": t0 + 3_605_000, "qty_a_before": 0, "qty_a_after": 7.0, "qty_b_before": 0, "qty_b_after": 7.0, "avg_open_a": 1402.0, "avg_open_b": 1503.0, "notional_after": 20335.0},
            {"event_type": "CLOSE", "observed_at_ms": t0 + 7_205_000, "qty_a_before": 7.0, "qty_a_after": 0.0, "qty_b_before": 7.0, "qty_b_after": 0.0, "avg_open_a": None, "avg_open_b": None, "notional_after": 0.0},
        ],
        "a66269bc": [
            {"event_type": "OPEN", "observed_at_ms": t0 + 4_005_000, "qty_a_before": 0, "qty_a_after": 2.0, "qty_b_before": 0, "qty_b_after": 2.0, "avg_open_a": 1395.0, "avg_open_b": 1564.0, "notional_after": 5918.0},
        ],
    }

    raw_trades = [
        # pad 窗早于 4edd7039 opened_at_ms 的开仓（应被 RECOVERED_ON_STARTUP 跳过防重计）
        {"transaction_id": "old_pad", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "20", "price": "1586", "fee": "0", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 - 10_000)},
        # #55860 开仓（t0+3600s）
        {"transaction_id": "s_oa", "symbol": "BINANCE_FUTURE_OPENAI_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "7", "price": "1402", "fee": "2.0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 3_600_000)},
        {"transaction_id": "s_ob", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "7", "price": "1503", "fee": "1.5", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 + 3_601_000)},
        # a66269bc 开仓（t0+4000s，与 #55860 相隔 400s > 90s，L1 窗 100% 隔离）
        {"transaction_id": "o_oa", "symbol": "BINANCE_FUTURE_OPENAI_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "2", "price": "1395", "fee": "1.0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 4_000_000)},
        # #55860 平仓（t0+7200s）：BN 合仓 rpnl 正常约 -119，HL 合仓 rpnl 被老仓 1586 污染虚高至 +555！
        {"transaction_id": "s_ca", "symbol": "BINANCE_FUTURE_OPENAI_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "LONG", "qty": "7", "price": "1385", "fee": "2.0", "fee_coin": "USDT", "rpnl": "-119.0", "create_time": str(t0 + 7_200_000)},
        {"transaction_id": "s_cb", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "BUY", "position_side": "SHORT", "qty": "7", "price": "1475", "fee": "1.5", "fee_coin": "USDC", "rpnl": "555.0", "create_time": str(t0 + 7_201_000)},
    ]

    bundle = ReconcileBundle(trades=_parse_trades(raw_trades), book_rows=[], pos_history=[])
    out_old, out_55860, out_open = reconcile_rounds_from_bundle(
        target_rounds=[r_old, r_55860, r_open],
        all_overlap_rounds=[r_old, r_55860, r_open],
        events_by_round=events_by_round,
        bundle=bundle,
        now_ms=t0 + 8_000_000,
    )

    # #55860：A 腿 7*(1385-1402)=-119，B 腿 7*(1503-1475)=+196 -> 真实价差 +77.0 U，扣手续费 7.0 U -> 净 +70.0 U（绝非 +436 U！）
    assert out_55860.reconcile_status == "SHARED_LEG"
    assert out_55860.actual_trade_pnl_usdt == pytest.approx(77.0)
    assert out_55860.actual_fee_usdt == pytest.approx(7.0)
    assert out_55860.actual_net_pnl_usdt == pytest.approx(70.0)
    assert out_55860.reconcile_meta["leg_breakdown"]["A"]["trade_pnl"] == pytest.approx(-119.0)
    assert out_55860.reconcile_meta["leg_breakdown"]["B"]["trade_pnl"] == pytest.approx(196.0)

    # a66269bc：0 次减仓，绝不背负 #55860 的平仓亏损（价差盈亏严格为 0.0，只含自身开仓手续费 1.0 U）
    assert out_open.actual_trade_pnl_usdt == pytest.approx(0.0)
    assert out_open.actual_fee_usdt == pytest.approx(1.0)
    assert out_open.actual_net_pnl_usdt == pytest.approx(-1.0)

    # 4edd7039：未平仓且未被 pad 窗重复加仓，价差盈亏为 0.0
    assert out_old.actual_trade_pnl_usdt == pytest.approx(0.0)


def test_v2_shared_leg_moving_avg_sequence_and_cost_ratio_gate():
    """验证移动加权平均子账本：加仓-部分减仓-再加仓不穿越历史减仓成本；量纲倍率异常拒绝强算。"""
    t0 = 1_767_200_000_000
    r1 = _round("m1", card_id="cm1", buy_ex="gc-binance", sell_ex="gc-okx", opened_at_ms=t0, closed_at_ms=t0 + 600_000, open_avg_a=100.0, open_avg_b=102.0)
    r2 = _round("m2", card_id="cm2", buy_ex="gc-binance", sell_ex="gc-bybit", opened_at_ms=t0, closed_at_ms=t0 + 600_000, open_avg_a=1.0, open_avg_b=1.02)
    events = {
        "m1": [
            {"event_type": "OPEN", "observed_at_ms": t0 + 10_000, "qty_a_before": 0, "qty_a_after": 10, "avg_open_a": 100.0},
            {"event_type": "REDUCE", "observed_at_ms": t0 + 100_000, "qty_a_before": 10, "qty_a_after": 5, "avg_open_a": 100.0},
            {"event_type": "ADD", "observed_at_ms": t0 + 200_000, "qty_a_before": 5, "qty_a_after": 10, "avg_open_a": 110.0},
            {"event_type": "CLOSE", "observed_at_ms": t0 + 300_000, "qty_a_before": 10, "qty_a_after": 0, "avg_open_a": None},
        ],
        "m2": [
            # m2 在 t0+400s 有一笔平仓，无开仓成交，且 row.open_avg_a=1.0 vs price=100.0 (ratio=100 > 5.0)
            {"event_type": "CLOSE", "observed_at_ms": t0 + 400_000, "qty_a_before": 5, "qty_a_after": 0, "avg_open_a": None},
        ],
    }
    raw_trades = [
        {"transaction_id": "a1", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "10", "price": "100", "fee": "0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 5_000)},
        {"transaction_id": "a2", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "LONG", "qty": "5", "price": "110", "fee": "0", "fee_coin": "USDT", "rpnl": "999", "create_time": str(t0 + 95_000)},
        {"transaction_id": "a3", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "5", "price": "120", "fee": "0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 195_000)},
        {"transaction_id": "a4", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "LONG", "qty": "10", "price": "115", "fee": "0", "fee_coin": "USDT", "rpnl": "999", "create_time": str(t0 + 295_000)},
        {"transaction_id": "b_gate", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "LONG", "qty": "5", "price": "100", "fee": "0", "fee_coin": "USDT", "rpnl": "999", "create_time": str(t0 + 395_000)},
    ]
    out1, out2 = reconcile_rounds_from_bundle(
        target_rounds=[r1, r2],
        all_overlap_rounds=[r1, r2],
        events_by_round=events,
        bundle=ReconcileBundle(trades=_parse_trades(raw_trades), book_rows=[], pos_history=[]),
        now_ms=t0 + 700_000,
    )
    # 第一笔减仓 5*(110-100)=+50；再加仓 5@120 -> avg=110；全平 10*(115-110)=+50 -> 合计 +100.0
    assert out1.actual_trade_pnl_usdt == pytest.approx(100.0)
    # m2 触发倍率门禁，拒绝强算且写入 reconcile_error，并降级为 PARTIAL 隔离（绝不穿透为 SHARED_LEG）
    assert out2.reconcile_status == "PARTIAL"
    assert out2.reconcile_meta["leg_breakdown"]["A"]["verified"] is False
    assert out2.actual_trade_pnl_usdt == pytest.approx(0.0)
    assert out2.reconcile_error and "量纲异常" in out2.reconcile_error


def test_v2_funding_zero_qty_never_resurrects_and_window_bounds():
    """验证资金费按时间戳在途窗精确分摊：已平归零轮次权重严格为 0.0 不触发 peak_notional 复活。"""
    t0 = 1_767_300_000_000
    r_closed_early = _round(
        "f-closed", card_id="cf1", buy_ex="gc-binance", sell_ex="gc-hl",
        symbol_a="OPENAIUSDT", symbol_b="io:OAI", status="CLOSED",
        opened_at_ms=t0, closed_at_ms=t0 + 1_800_000, peak_notional_usdt=20000.0,
        open_avg_b=1500.0, open_snapshot={"leg_b": {"dex": "io"}},
    )
    r_still_open = _round(
        "f-open", card_id="cf2", buy_ex="gc-gate", sell_ex="gc-hl",
        symbol_a="OPENAIUSDT", symbol_b="io:OAI", status="OPEN",
        opened_at_ms=t0, closed_at_ms=None, peak_notional_usdt=20000.0,
        open_avg_b=1500.0, open_snapshot={"leg_b": {"dex": "io"}},
    )
    events = {
        "f-closed": [
            {"event_type": "OPEN", "observed_at_ms": t0, "qty_b_after": 10.0, "avg_open_b": 1500.0, "notional_after": 30000.0},
            {"event_type": "CLOSE", "observed_at_ms": t0 + 1_700_000, "qty_b_after": 0.0, "avg_open_b": None, "notional_after": 0.0},
        ],
        "f-open": [
            {"event_type": "OPEN", "observed_at_ms": t0, "qty_b_after": 10.0, "avg_open_b": 1500.0, "notional_after": 30000.0},
        ],
    }
    raw_book = [
        # t0+1750s：f-closed 在 t0+1700s 已经 qty_b_after=0.0（虽在 raw_close+5s 前），必须权重 0.0 不复活！
        {"id": "bf1", "statement_type": "FUNDING_FEE", "exchange_type": "CROSSEX", "coin": "USDC", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "change": "12.0", "create_time": str(t0 + 1_750_000)},
        # t0+2000s：超过 f-closed raw_close+5s，仅 f-open 在途获得 100%
        {"id": "bf2", "statement_type": "FUNDING_FEE", "exchange_type": "CROSSEX", "coin": "USDC", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "change": "8.0", "create_time": str(t0 + 2_000_000)},
    ]
    out_c, out_o = reconcile_rounds_from_bundle(
        target_rounds=[r_closed_early, r_still_open],
        all_overlap_rounds=[r_closed_early, r_still_open],
        events_by_round=events,
        bundle=ReconcileBundle(trades=[], book_rows=_parse_book_rows(raw_book), pos_history=[]),
        now_ms=t0 + 3_000_000,
    )
    # f-closed 一分钱资金费都不应拿到
    assert out_c.actual_funding_usdt is None or out_c.actual_funding_usdt == pytest.approx(0.0)
    assert out_o.actual_funding_usdt == pytest.approx(20.0)


def test_v2_backfill_matching_ant_alias_maker_rebate_and_live_overlap_dedup():
    """验证 CrossEx 历史回溯：ANT->ANTHROPIC 别名、Maker 负返佣保留、单腿级实时重叠剔除、拒绝币本位与跨币盲配。"""
    t0 = 1_765_000_000_000
    raw_pos = [
        # Pair 1: BINANCE ANTHROPIC (LONG) + HL ANT (SHORT) + Maker 负返佣 (-0.30)
        {
            "position_id": "pos-anth-bn", "symbol": "BINANCE_FUTURE_ANTHROPIC_USDT",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "LONG",
            "open_avg_price": "600.0", "closed_avg_price": "612.0", "closed_qty": "10",
            "max_position_qty": "10", "closed_value": "6120.0",
            "closed_pnl": "120.0", "funding_fee": "4.5", "fee": "3.0", "liq_fee": "0",
            "create_time": str(t0), "update_time": str(t0 + 3_600_000),
        },
        {
            "position_id": "pos-anth-hl", "symbol": "HYPERLIQUID_FUTURE_ANT_USDC",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "SHORT",
            "open_avg_price": "618.0", "closed_avg_price": "614.0", "closed_qty": "10",
            "max_position_qty": "10", "closed_value": "6140.0",
            "closed_pnl": "40.0", "funding_fee": "-1.5", "fee": "-0.3", "liq_fee": "0",
            "create_time": str(t0 + 2_000), "update_time": str(t0 + 3_603_000),
        },
        # Pair 2: 与实时 PARTIAL 轮次共享 BINANCE BULLA LONG 腿 -> 该单腿必须被剔除，禁止配对双计
        {
            "position_id": "pos-bulla-live", "symbol": "BINANCE_FUTURE_BULLA_USDT",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "LONG",
            "open_avg_price": "0.10", "closed_avg_price": "0.11", "closed_qty": "10000",
            "closed_value": "1100.0", "closed_pnl": "100.0", "funding_fee": "0", "fee": "1.0", "liq_fee": "0",
            "create_time": str(t0 + 7_200_000), "update_time": str(t0 + 10_800_000),
        },
        {
            "position_id": "pos-bulla-gate", "symbol": "GATE_FUTURE_BULLA_USDT",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "SHORT",
            "open_avg_price": "0.11", "closed_avg_price": "0.11", "closed_qty": "10000",
            "closed_value": "1100.0", "closed_pnl": "0.0", "funding_fee": "0", "fee": "1.0", "liq_fee": "0",
            "create_time": str(t0 + 7_201_000), "update_time": str(t0 + 10_801_000),
        },
        # 拒绝币本位 _USD 反向合约与异币同时段盲配
        {
            "position_id": "pos-inv", "symbol": "BINANCE_FUTURE_BTC_USD",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "LONG",
            "open_avg_price": "90000", "closed_avg_price": "91000", "closed_qty": "1",
            "closed_value": "91000", "closed_pnl": "1000", "funding_fee": "0", "fee": "1", "liq_fee": "0",
            "create_time": str(t0 + 20_000_000), "update_time": str(t0 + 21_000_000),
        },
        {
            "position_id": "pos-diff-a", "symbol": "BINANCE_FUTURE_AAA_USDT",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "LONG",
            "open_avg_price": "1", "closed_avg_price": "1.1", "closed_qty": "100",
            "closed_value": "110", "closed_pnl": "10", "funding_fee": "0", "fee": "0.1", "liq_fee": "0",
            "create_time": str(t0 + 30_000_000), "update_time": str(t0 + 31_000_000),
        },
        {
            "position_id": "pos-diff-b", "symbol": "GATE_FUTURE_BBB_USDT",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "SHORT",
            "open_avg_price": "1", "closed_avg_price": "1.0", "closed_qty": "100",
            "closed_value": "100", "closed_pnl": "0", "funding_fee": "0", "fee": "0.1", "liq_fee": "0",
            "create_time": str(t0 + 30_001_000), "update_time": str(t0 + 31_001_000),
        },
    ]
    existing_live = [
        _round(
            "live-bulla", buy_ex="gc-binance", sell_ex="bitget",
            symbol_a="BULLAUSDT", symbol_b="BULLAUSDT",
            opened_at_ms=t0 + 7_190_000, closed_at_ms=t0 + 10_810_000,
            reconcile_status="PARTIAL",
        )
    ]

    res = match_crossex_backfill_pairs(
        pos_history=_parse_pos_history(raw_pos),
        existing_non_backfill_rounds=existing_live,
        now_ms=t0 + 40_000_000,
        account_label="GC只读",
    )
    assert res["excluded_live_overlap_count"] == 1
    assert res["matched_pairs_count"] == 1
    row = res["rows"][0]
    assert row["round_id"].startswith("bf_")
    assert row["close_reason"] == "CROSSEX_BACKFILL"
    assert row["buy_ex"] == "gc-binance" and row["sell_ex"] == "gc-hyperliquid"
    # 实盘恒等式（Maker 返佣 -0.3 保留符号：fee = 3.0 + (-0.3) = 2.7）
    assert row["actual_trade_pnl_usdt"] == pytest.approx(160.0)
    assert row["actual_funding_usdt"] == pytest.approx(3.0)
    assert row["actual_fee_usdt"] == pytest.approx(2.7)
    assert row["actual_net_pnl_usdt"] == pytest.approx(160.0 + 3.0 - 2.7)
    assert row["actual_open_spread_pct"] == pytest.approx(3.0)
    meta = json.loads(row["reconcile_meta_json"])
    assert meta["leg_breakdown"]["A"]["fee"] == pytest.approx(3.0)
    assert meta["leg_breakdown"]["B"]["fee"] == pytest.approx(-0.3)


async def test_v2_backfill_idempotent_isolation_and_analytics_endpoint(tmp_path):
    """验证回溯幂等入库、单端点只读、reconcile 隔离，以及 /analytics 隔离 PARTIAL/OPEN、无 inf 500、UTC+8 分日。"""
    settings = Settings(
        environment="production",
        dashboard_password="fixture",
        dashboard_totp_secret=TEST_TOTP_SECRET,
        database_url=f"sqlite:///{tmp_path / 'v2_journal.db'}",
    )
    app = create_app(settings=settings, start_background_workers=False)
    async with app.router.lifespan_context(app):
        repo: AstroTradeJournalRepository = app.state.astro_trade_journal.repo
        rec: AstroTradeReconcilerService = app.state.astro_trade_reconciler
        rec._min_batch_interval_s = 0.0
        rec._min_single_interval_s = 0.0

        now_dt = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
        rec._now_fn = lambda: now_dt
        t_bf = int((now_dt - timedelta(days=40)).timestamp() * 1000)

        # 构造一条仅 history_positions 单端点的假 Adapter
        pos_items = _parse_pos_history([
            {
                "position_id": "bf-p1-l", "symbol": "BINANCE_FUTURE_MAGIC_USDT",
                "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "LONG",
                "open_avg_price": "0.50", "closed_avg_price": "0.51", "closed_qty": "1000",
                "closed_value": "510.0", "closed_pnl": "10.0", "funding_fee": "1.0", "fee": "0.5", "liq_fee": "0",
                "create_time": str(t_bf), "update_time": str(t_bf + 3_600_000),
            },
            {
                "position_id": "bf-p1-s", "symbol": "GATE_FUTURE_MAGIC_USDT",
                "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "SHORT",
                "open_avg_price": "0.52", "closed_avg_price": "0.515", "closed_qty": "1000",
                "closed_value": "515.0", "closed_pnl": "5.0", "funding_fee": "0.5", "fee": "0.5", "liq_fee": "0",
                "create_time": str(t_bf + 1_000), "update_time": str(t_bf + 3_601_000),
            },
        ])
        fake_adapter = SimpleNamespace(
            fetch_bundle=AsyncMock(side_effect=AssertionError("backfill must NOT call fetch_bundle")),
            fetch_pos_history_only=AsyncMock(return_value=pos_items),
        )
        rec.adapter = fake_adapter
        rec.account_connection_service = SimpleNamespace(
            storage_ready=True,
            list_enabled_connections_with_credentials=AsyncMock(
                return_value=[(SimpleNamespace(id="1", enabled=True, exchange=AccountConnectionExchange.GATE_CROSSEX, account_label="GC主"), AccountConnectionSecretPayload(api_key="k", api_secret="s"))]
            ),
        )

        # 写入 1 轮已平全胜 VERIFIED、1 轮 PARTIAL 单边大亏（必须隔离）、1 轮 OPEN 在途（必须隔离）
        # 其中已平 VERIFIED 设在 2026-12-31 17:00 UTC -> 东八区 2027-01-01 01:00 (UTC+8)
        t_utc8_next = int(datetime(2026, 12, 31, 17, 0, tzinfo=UTC).timestamp() * 1000)
        await _seed_round_sql(repo.db, _round("live-win", card_id="cw", card_name="ACU-ACU", opened_at_ms=t_utc8_next - 1_800_000, closed_at_ms=t_utc8_next, peak_notional_usdt=2000.0))
        await repo.db.execute(
            "UPDATE astro_trade_rounds SET reconcile_status='VERIFIED', actual_trade_pnl_usdt=30.0, actual_funding_usdt=2.0, actual_fee_usdt=2.0, actual_net_pnl_usdt=30.0, actual_spread_capture_pct=1.5 WHERE round_id='live-win'"
        )
        await _seed_round_sql(repo.db, _round("live-part", card_id="cp", card_name="NVD-NVD", buy_ex="gc-okx", sell_ex="bitget", opened_at_ms=t_utc8_next - 3_600_000, closed_at_ms=t_utc8_next, peak_notional_usdt=1500.0))
        await repo.db.execute(
            "UPDATE astro_trade_rounds SET reconcile_status='PARTIAL', actual_trade_pnl_usdt=-200.0, actual_funding_usdt=0.0, actual_fee_usdt=1.0, actual_net_pnl_usdt=-201.0 WHERE round_id='live-part'"
        )
        await _seed_round_sql(repo.db, _round("live-open", card_id="co", card_name="OAI-OPEN", status="OPEN", opened_at_ms=t_utc8_next - 7_200_000, closed_at_ms=None, peak_notional_usdt=4000.0))
        await repo.db.execute(
            "UPDATE astro_trade_rounds SET reconcile_status='VERIFIED', actual_trade_pnl_usdt=0.0, actual_funding_usdt=50.0, actual_fee_usdt=5.0, actual_net_pnl_usdt=45.0 WHERE round_id='live-open'"
        )
        await repo.db.commit()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
            step = int(time.time()) // 30
            login = await client.post(
                "/api/auth/login",
                json={"password": "fixture", "scope": "full", "code": totp_at(TEST_TOTP_SECRET, step)},
            )
            assert login.status_code == 200

            # 1) 首次回溯 -> inserted=1, already_existed=0；超 retention_days 自动钳制
            r_bf1 = await client.post(
                "/api/astro/cards/journal/backfill-crossex",
                json={"days": 180},
                headers={"X-Taoli-Intent": "astro-card-write"},
            )
            assert r_bf1.status_code == 200
            bf1 = r_bf1.json()
            assert bf1["ok"] is True
            assert bf1["effective_days"] == repo.retention_days - 1
            assert bf1["inserted_count"] == 1
            assert bf1["already_existed_count"] == 0

            # 2) 二次回溯幂等 -> inserted=0, already_existed=1
            r_bf2 = await client.post(
                "/api/astro/cards/journal/backfill-crossex",
                json={"days": 90},
                headers={"X-Taoli-Intent": "astro-card-write"},
            )
            assert r_bf2.status_code == 200
            assert r_bf2.json()["inserted_count"] == 0
            assert r_bf2.json()["already_existed_count"] == 1

            # 3) 回溯轮次被 list_rounds_for_reconcile / list_all_rounds_for_overlap 隔离；单轮重算幂等返回
            all_rec = await repo.list_rounds_for_reconcile(mode="all", force=True)
            assert all(r["close_reason"] != "CROSSEX_BACKFILL" for r in all_rec)
            bf_list = (await client.get("/api/astro/cards/journal?source=BACKFILL")).json()
            assert bf_list["total"] == 1
            bf_rid = bf_list["items"][0]["round_id"]
            r_single = await client.post(
                "/api/astro/cards/journal/reconcile",
                json={"round_id": bf_rid, "force": True},
                headers={"X-Taoli-Intent": "astro-card-write"},
            )
            assert r_single.status_code == 200
            assert "无需重算" in r_single.json()["message"]

            # 4) GET /analytics：全胜无亏损（无 inf 500）、严格隔离 PARTIAL(-201) 与 OPEN(+45)、UTC+8 分日
            r_an = await client.get("/api/astro/cards/journal/analytics")
            assert r_an.status_code == 200
            an = r_an.json()
            assert an["timezone"] == "Asia/Shanghai"
            # 已平干净真账 = live-win (+30.0) + bf-p1 (+15.5) = +45.5（不含 PARTIAL -201，不含 OPEN +45）
            assert an["counts"]["closed_clean_count"] == 2
            assert an["counts"]["partial_count"] == 1
            assert an["counts"]["open_count"] == 1
            assert an["kpi"]["net_pnl_usdt"] == pytest.approx(45.5)
            assert an["kpi"]["open_settled_net_pnl_usdt"] == pytest.approx(45.0)
            assert an["kpi"]["partial_net_pnl_usdt"] == pytest.approx(-201.0)
            assert an["kpi"]["profit_factor"] is None
            assert an["kpi"]["profit_factor_infinite"] is True
            assert an["kpi"]["win_rate_pct"] == pytest.approx(100.0)
            # live-win 2026-12-31 17:00 UTC 在东八区应归入 2027-01-01
            days_in_series = [pt["day"] for pt in an["daily_series"]]
            assert "2027-01-01" in days_in_series

            # 5) days=7 过滤：保留在途老仓，排除 40 天前的回溯单
            r_7d = await client.get("/api/astro/cards/journal?days=7")
            assert r_7d.status_code == 200
            j7 = r_7d.json()
            rids_7d = {it["round_id"] for it in j7["items"]}
            assert "live-open" in rids_7d
            assert bf_rid not in rids_7d
            # summary 口径与 analytics 完全一致：不含 PARTIAL(-201) 和 OPEN(+45)
            assert j7["summary"]["verified_net_pnl_usdt"] == pytest.approx(30.0)
            assert j7["summary"]["open_settled_net_pnl_usdt"] == pytest.approx(45.0)


async def test_v2_redteam_partial_beats_shared_backfill_partial_closed_and_peer_closure(tmp_path):
    """红队 P1/P2 回归：
    1) 含非 CrossEx 腿的共享腿轮次优先标 PARTIAL（防单边穿透 analytics）；
    2) RECOVERED_ON_STARTUP 跳过 pad 窗重启前平仓且加仓保留底仓均价权重；
    3) CrossEx 回溯先过滤 COMPLETE_CLOSED 再去重，同一 position_id 先出现 PARTIAL_CLOSED 不吞后续 COMPLETE_CLOSED；
    4) 单轮重算并入长线老仓后闭环重查 all_overlap_rounds，不让老仓吞并早期独立短线轮次成交。
    """
    t0 = 1_767_400_000_000
    # 1) 共享腿 + 非 CrossEx 腿 -> 必须标 PARTIAL 而非 SHARED_LEG
    r_mix = _round(
        "mix-1", card_id="cmix1", buy_ex="gc-binance", sell_ex="bitget",
        symbol_a="OPENAIUSDT", symbol_b="OPENAIUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 600_000, open_avg_a=100.0,
    )
    r_peer = _round(
        "mix-2", card_id="cmix2", buy_ex="gc-binance", sell_ex="gc-okx",
        symbol_a="OPENAIUSDT", symbol_b="OPENAIUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 600_000, open_avg_a=100.0, open_avg_b=101.0,
    )
    mix_trades = [
        {"transaction_id": "m_oa", "symbol": "BINANCE_FUTURE_OPENAI_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "2", "price": "100", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 5_000)},
        {"transaction_id": "m_ca", "symbol": "BINANCE_FUTURE_OPENAI_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "LONG", "qty": "2", "price": "105", "fee": "0.1", "fee_coin": "USDT", "rpnl": "10", "create_time": str(t0 + 300_000)},
    ]
    out_mix, _out_peer = reconcile_rounds_from_bundle(
        target_rounds=[r_mix, r_peer],
        all_overlap_rounds=[r_mix, r_peer],
        events_by_round={},
        bundle=ReconcileBundle(trades=_parse_trades(mix_trades), book_rows=[], pos_history=[]),
        now_ms=t0 + 700_000,
    )
    assert out_mix.reconcile_status == "PARTIAL"
    assert "A" in out_mix.reconcile_meta["shared_legs"]
    assert "B" in out_mix.reconcile_meta["estimated_legs"]

    # 2) RECOVERED_ON_STARTUP：跳过 opened_at_ms 前 pad 窗平仓，且后续加仓保留底仓均价权重
    r_rec_old = {
        **_round(
            "rec-old", card_id="cro1", buy_ex="gc-binance", sell_ex="gc-okx",
            symbol_a="ACUUSDT", symbol_b="ACUUSDT", status="OPEN",
            opened_at_ms=t0, closed_at_ms=None, open_avg_a=100.0, open_avg_b=102.0,
        ),
        "open_source": "RECOVERED_ON_STARTUP",
    }
    r_rec_peer = _round(
        "rec-peer", card_id="cro2", buy_ex="gc-binance", sell_ex="gc-bybit",
        symbol_a="ACUUSDT", symbol_b="ACUUSDT", status="OPEN",
        opened_at_ms=t0 + 60_000, closed_at_ms=None, open_avg_a=120.0, open_avg_b=122.0,
    )
    rec_events = {
        "rec-old": [
            {"event_type": "RECOVERED_OPEN", "observed_at_ms": t0, "qty_a_before": 0, "qty_a_after": 10.0, "avg_open_a": 100.0},
            {"event_type": "ADD", "observed_at_ms": t0 + 120_000, "qty_a_before": 10.0, "qty_a_after": 20.0, "avg_open_a": 110.0},
        ],
        "rec-peer": [],
    }
    rec_trades = [
        # pad 窗重启前平仓 -> 必须跳过不计入本轮 PnL
        {"transaction_id": "pre_close", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "LONG", "qty": "5", "price": "150", "fee": "0", "fee_coin": "USDT", "rpnl": "250", "create_time": str(t0 - 10_000)},
        # 恢复后加仓 10 @ 120 -> 加权开仓均价应为 (10*100 + 10*120) / 20 = 110.0（而非只看加仓价 120.0）
        {"transaction_id": "post_add", "symbol": "BINANCE_FUTURE_ACU_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "10", "price": "120", "fee": "0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 115_000)},
    ]
    out_rec_old, _ = reconcile_rounds_from_bundle(
        target_rounds=[r_rec_old, r_rec_peer],
        all_overlap_rounds=[r_rec_old, r_rec_peer],
        events_by_round=rec_events,
        bundle=ReconcileBundle(trades=_parse_trades(rec_trades), book_rows=[], pos_history=[]),
        now_ms=t0 + 200_000,
    )
    assert out_rec_old.actual_trade_pnl_usdt == pytest.approx(0.0)
    assert out_rec_old.actual_open_avg_a == pytest.approx(110.0)

    # 3) Backfill：同 position_id 先出现 PARTIAL_CLOSED 再出现 COMPLETE_CLOSED，不得提前拉黑丢单
    bf_res = match_crossex_backfill_pairs(
        pos_history=_parse_pos_history([
            {"position_id": "same-id", "symbol": "BINANCE_FUTURE_PROVE_USDT", "business_type": "FUTURE", "closed_type": "PARTIAL_CLOSED", "position_side": "LONG", "open_avg_price": "1.0", "closed_avg_price": "1.01", "closed_qty": "50", "closed_value": "50.5", "closed_pnl": "0.5", "funding_fee": "0", "fee": "0.05", "liq_fee": "0", "create_time": str(t0), "update_time": str(t0 + 100_000)},
            {"position_id": "same-id", "symbol": "BINANCE_FUTURE_PROVE_USDT", "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "LONG", "open_avg_price": "1.0", "closed_avg_price": "1.02", "closed_qty": "100", "closed_value": "102.0", "closed_pnl": "2.0", "funding_fee": "0", "fee": "0.1", "liq_fee": "0", "create_time": str(t0), "update_time": str(t0 + 300_000)},
            {"position_id": "short-id", "symbol": "GATE_FUTURE_PROVE_USDT", "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "SHORT", "open_avg_price": "1.03", "closed_avg_price": "1.025", "closed_qty": "100", "closed_value": "102.5", "closed_pnl": "0.5", "funding_fee": "0", "fee": "0.1", "liq_fee": "0", "create_time": str(t0 + 1_000), "update_time": str(t0 + 301_000)},
        ]),
        existing_non_backfill_rounds=[],
        now_ms=t0 + 500_000,
    )
    assert bf_res["matched_pairs_count"] == 1
    assert bf_res["rows"][0]["actual_trade_pnl_usdt"] == pytest.approx(2.5)

    # 4) 单轮重算闭包：r_late 与长线 r_long 重叠，r_long 早期还与 r_early 重叠；
    #    对 r_late 触发单轮重算时必须把 r_early 也纳入 overlap 集合，绝不让 r_long 独占吞并 r_early 的成交！
    db = await connect_database(str(tmp_path / "closure.db"))
    try:
        await initialize_schema(db)
        await _seed_round_sql(db, _round("r-long", card_id="cl", buy_ex="gc-gate", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI", status="OPEN", opened_at_ms=t0, closed_at_ms=None, peak_notional_usdt=10000.0, open_avg_b=1500.0, open_snapshot={"leg_b": {"dex": "io"}}))
        await _seed_round_sql(db, _round("r-early", card_id="ce", buy_ex="gc-binance", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI", status="CLOSED", opened_at_ms=t0 + 300_000, closed_at_ms=t0 + 600_000, peak_notional_usdt=5000.0, open_avg_b=1500.0, open_snapshot={"leg_b": {"dex": "io"}}))
        await _seed_round_sql(db, _round("r-late", card_id="ct", buy_ex="gc-okx", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI", status="CLOSED", opened_at_ms=t0 + 7_200_000, closed_at_ms=t0 + 7_800_000, peak_notional_usdt=5000.0, open_avg_b=1480.0, open_snapshot={"leg_b": {"dex": "io"}}))
        # 给 r-early 写明确开/平事件，证明 t0+305s/t0+595s 成交 100% 属于 r-early
        await db.execute(
            "INSERT INTO astro_fill_events (event_id, round_id, card_id, event_type, observed_at_ms, qty_a_before, qty_b_before, qty_a_after, qty_b_after, delta_a, delta_b, avg_open_a, avg_open_b, notional_after) VALUES ('e1','r-early','ce','OPEN',?,0,0,5,5,5,5,1400,1500,14500)",
            (t0 + 305_000,),
        )
        await db.execute(
            "INSERT INTO astro_fill_events (event_id, round_id, card_id, event_type, observed_at_ms, qty_a_before, qty_b_before, qty_a_after, qty_b_after, delta_a, delta_b, avg_open_a, avg_open_b, notional_after) VALUES ('e2','r-early','ce','CLOSE',?,5,5,0,0,-5,-5,NULL,NULL,0)",
            (t0 + 595_000,),
        )
        await db.commit()

        repo = AstroTradeJournalRepository(db)
        fake_bundle = ReconcileBundle(
            trades=_parse_trades([
                {"transaction_id": "early_open", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "5", "price": "1500", "fee": "1.0", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 + 300_000)},
                {"transaction_id": "early_close", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "BUY", "position_side": "SHORT", "qty": "5", "price": "1480", "fee": "1.0", "fee_coin": "USDC", "rpnl": "100", "create_time": str(t0 + 590_000)},
                {"transaction_id": "late_open", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "2", "price": "1480", "fee": "0.5", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 + 7_205_000)},
            ]),
            book_rows=[],
            pos_history=[],
        )
        fake_adapter = SimpleNamespace(fetch_bundle=AsyncMock(return_value=fake_bundle))
        conn_svc = SimpleNamespace(
            storage_ready=True,
            list_enabled_connections_with_credentials=AsyncMock(
                return_value=[(SimpleNamespace(id="1", enabled=True, exchange=AccountConnectionExchange.GATE_CROSSEX, account_label="GC"), AccountConnectionSecretPayload(api_key="k", api_secret="s"))]
            ),
        )
        rec = AstroTradeReconcilerService(
            repo,
            account_connection_service=conn_svc,
            adapter=fake_adapter,
            now_fn=lambda: datetime.fromtimestamp((t0 + 8_000_000) / 1000.0, tz=UTC),
            min_single_interval_s=0.0,
        )
        res = await rec.reconcile(round_id="r-late", force=True, respect_cooldown=False)
        assert res["ok"] is True
        assert {"r-late", "r-long", "r-early"}.issubset(set(res["updated_round_ids"]))
        q = await repo.query_journal()
        by_id = {it["round_id"]: it for it in q["items"]}
        # r-early 独占自己的早期平仓 +100 U；r-long 绝不吞并 r-early 的 +100 U！
        assert by_id["r-early"]["actual_trade_pnl_usdt"] == pytest.approx(100.0)
        assert by_id["r-long"]["actual_trade_pnl_usdt"] is None or by_id["r-long"]["actual_trade_pnl_usdt"] == pytest.approx(0.0)
    finally:
        await db.close()


async def test_v2_direct_bitget_uta_reconcile_venue_isolation_and_cross_source_backfill(tmp_path):
    """验证直连 Bitget UTA v3 完整对账（gc-okx -> bitget）、gc-bitget 与直连 bitget 严格隔离、
    Bitget UTA 资金费零手续费双扣、单源容错以及 CrossEx + Bitget 跨源 90 天历史回溯。"""
    t0 = 1_798_109_580_000

    # 1) 测试 BitgetReconcilerAdapter 签名、cursor 分页、fills/bills/pos_history 解析与费用防双扣
    seen_bg_paths: list[str] = []

    def bg_handler(request: httpx.Request) -> httpx.Response:
        assert "ACCESS-KEY" in request.headers and "ACCESS-SIGN" in request.headers and "ACCESS-PASSPHRASE" in request.headers
        seen_bg_paths.append(request.url.path)
        path = request.url.path
        cat = request.url.params.get("category")
        if path == "/api/v3/trade/fills" and cat == "USDT-FUTURES":
            return httpx.Response(200, json={
                "code": "00000", "msg": "success",
                "data": {
                    "cursor": None,
                    "list": [
                        {
                            "execId": "bg-e1", "orderId": "o1", "category": "USDT-FUTURES",
                            "symbol": "NVDUSDT", "side": "sell", "tradeSide": "open_short", "posSide": "short",
                            "execPrice": "4.747", "execQty": "157.79",
                            "feeDetail": [{"feeCoin": "USDT", "fee": "0.4495"}],
                            "createdTime": str(t0 + 1000), "execPnl": "0",
                        },
                        {
                            "execId": "bg-e2", "orderId": "o2", "category": "USDT-FUTURES",
                            "symbol": "NVDUSDT", "side": "buy", "tradeSide": "close_short", "posSide": "short",
                            "execPrice": "4.579", "execQty": "157.79",
                            "feeDetail": [{"feeCoin": "USDT", "fee": "0.4336"}],
                            "createdTime": str(t0 + 1_000_000), "execPnl": "26.5100",
                        },
                    ],
                },
            })
        if path == "/api/v3/account/financial-records" and cat == "USDT-FUTURES":
            return httpx.Response(200, json={
                "code": "00000", "msg": "success",
                "data": {
                    "cursor": None,
                    "list": [
                        # 交易流水（必须忽略，防止重复计费）
                        {"id": "b-skip", "symbol": "NVDUSDT", "coin": "USDT", "type": "CLOSE_SHORT", "amount": "26.0", "fee": "-0.4336", "ts": str(t0 + 1_000_000)},
                        # 真实 UTA 资金费收入
                        {"id": "b-fund", "symbol": "NVDUSDT", "coin": "USDT", "type": "CONTRACT_MAIN_SETTLE_FEE_USER_IN", "amount": "1.25", "fee": "0", "ts": str(t0 + 500_000)},
                    ],
                },
            })
        if path == "/api/v3/position/history-position":
            if cat == "USDT-FUTURES":
                return httpx.Response(200, json={
                    "code": "00000", "msg": "success",
                    "data": {
                        "cursor": None,
                        "list": [
                            {
                                "positionId": "bg-pos-nvd", "category": "USDT-FUTURES", "symbol": "NVDUSDT",
                                "posSide": "short", "openPriceAvg": "4.747", "closePriceAvg": "4.579",
                                "openTotalPos": "157.79", "closeTotalPos": "157.79",
                                "cumRealisedPnl": "26.51", "netProfit": "26.8769", "totalFunding": "1.25",
                                "openFeeTotal": "-0.4495", "closeFeeTotal": "-0.4336",
                                "createdTime": str(t0 + 1000), "updatedTime": str(t0 + 1_000_000),
                            },
                            {
                                "positionId": "bg-pos-dia", "category": "USDT-FUTURES", "symbol": "DIAUSDT",
                                "posSide": "long", "openPriceAvg": "0.2028", "closePriceAvg": "0.1894",
                                "openTotalPos": "153212", "closeTotalPos": "153212",
                                "cumRealisedPnl": "-2047.57", "netProfit": "-1623.54", "totalFunding": "460.09",
                                "openFeeTotal": "-18.65", "closeFeeTotal": "-17.42",
                                "createdTime": str(t0 - 10_000_000), "updatedTime": str(t0 - 6_000_000),
                            },
                        ],
                    },
                })
            return httpx.Response(200, json={"code": "00000", "msg": "success", "data": {"cursor": None, "list": []}})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(bg_handler)) as client:
        bg_adapter = BitgetReconcilerAdapter(http_client=client)
        bg_creds = ResolvedBitgetCreds(status="ok", message="ok", account_label="BG主", api_key="k", api_secret="s", passphrase="p")
        bg_bundle = await bg_adapter.fetch_bundle(start_ms=t0 - 100_000, end_ms=t0 + 2_000_000, creds=bg_creds)
        bg_pos_only = await bg_adapter.fetch_pos_history_only(start_ms=t0 - 20_000_000, end_ms=t0 + 2_000_000, creds=bg_creds)

    assert len(bg_bundle.trades) == 2
    assert len(bg_bundle.book_rows) == 1 and bg_bundle.book_rows[0].statement_type == "FUNDING_FEE"
    assert bg_bundle.trades[0].venue_source == "direct_bitget"
    assert len(bg_pos_only) == 2
    # Bitget openFeeTotal + closeFeeTotal 负支出转正成本：-(-18.65 - 17.42) = +36.07
    dia_pos = next(p for p in bg_pos_only if p.canonical_base == "DIA")
    assert dia_pos.fee == pytest.approx(36.07)

    # 2) 混合对账：gc-okx -> bitget (NVD) 双腿均核验为 VERIFIED；同时另一轮 gc-okx -> gc-bitget 绝不串入直连 bitget 成交！
    r_nvd_mix = _round(
        "nvd-mix", card_id="c-nvd", card_name="NVD-NVD", pair_type="FR",
        buy_ex="gc-okx", sell_ex="bitget", symbol_a="NVDUSDT", symbol_b="NVDUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 1_010_000, peak_notional_usdt=1500.0,
    )
    r_nvd_gcbg = _round(
        "nvd-gcbg", card_id="c-gcbg", card_name="NVD-NVD", pair_type="FR",
        buy_ex="gc-okx", sell_ex="gc-bitget", symbol_a="NVDUSDT", symbol_b="NVDUSDT",
        opened_at_ms=t0, closed_at_ms=t0 + 1_010_000, peak_notional_usdt=1500.0,
    )
    gc_trades = _parse_trades([
        {"transaction_id": "okx-1", "symbol": "OKX_FUTURE_NVD_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "157.79", "price": "4.71", "fee": "0.35", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "okx-2", "symbol": "OKX_FUTURE_NVD_USDT", "exchange_type": "OKX", "side": "SELL", "position_side": "LONG", "qty": "157.79", "price": "4.5788", "fee": "0.36", "fee_coin": "USDT", "rpnl": "-20.70", "create_time": str(t0 + 1_000_000)},
    ])
    merged_bundle = ReconcileBundle(
        trades=sorted([*gc_trades, *bg_bundle.trades], key=lambda t: (t.create_time_ms, t.transaction_id)),
        book_rows=bg_bundle.book_rows,
        pos_history=bg_bundle.pos_history,
    )
    out_mix, out_gcbg = reconcile_rounds_from_bundle(
        target_rounds=[r_nvd_mix, r_nvd_gcbg],
        all_overlap_rounds=[r_nvd_mix, r_nvd_gcbg],
        events_by_round={},
        bundle=merged_bundle,
        now_ms=t0 + 2_000_000,
    )
    # r_nvd_mix 双腿均核验（A 腿与 r_nvd_gcbg 共享 gc-okx 故 SHARED_LEG，关键是 B 腿直连 Bitget 已被核验而非 PARTIAL！）
    assert out_mix.reconcile_status == "SHARED_LEG"
    assert out_mix.reconcile_meta["leg_breakdown"]["B"]["verified"] is True
    assert out_mix.reconcile_meta["leg_breakdown"]["B"]["trade_pnl"] == pytest.approx(26.51)
    assert out_mix.reconcile_meta["leg_breakdown"]["B"]["funding"] == pytest.approx(1.25)
    assert out_mix.reconcile_meta["leg_breakdown"]["B"]["fee"] == pytest.approx(0.8831)
    # r_nvd_gcbg 的 B 腿是 gc-bitget（venue_source="crossex"），绝不能串入直连 Bitget 成交 -> 必须仍为 PARTIAL！
    assert out_gcbg.reconcile_status == "PARTIAL"
    assert out_gcbg.reconcile_meta["leg_breakdown"]["B"]["verified"] is False

    # 3) 跨源 90 天历史回溯：CrossEx DIA SHORT + 直连 Bitget DIA LONG 自动配对；而实时已存在的 NVD 单腿被自动剔除不双计！
    gc_dia_pos = _parse_pos_history([
        {
            "position_id": "gc-pos-dia", "symbol": "BINANCE_FUTURE_DIA_USDT",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "SHORT",
            "open_avg_price": "0.2050", "closed_avg_price": "0.1890", "closed_qty": "153212",
            "closed_value": "28957.0", "closed_pnl": "2451.39", "funding_fee": "-120.00", "fee": "15.00", "liq_fee": "0",
            "create_time": str(t0 - 10_000_000 + 2_000), "update_time": str(t0 - 6_000_000 + 2_000),
        },
        {
            "position_id": "gc-pos-nvd", "symbol": "OKX_FUTURE_NVD_USDT",
            "business_type": "FUTURE", "closed_type": "COMPLETE_CLOSED", "position_side": "LONG",
            "open_avg_price": "4.71", "closed_avg_price": "4.58", "closed_qty": "157.79",
            "closed_value": "722.6", "closed_pnl": "-20.70", "funding_fee": "0", "fee": "0.71", "liq_fee": "0",
            "create_time": str(t0 + 1000), "update_time": str(t0 + 1_000_000),
        },
    ])
    bf_cross = match_crossex_backfill_pairs(
        pos_history=[*gc_dia_pos, *bg_pos_only],
        existing_non_backfill_rounds=[r_nvd_mix],
        now_ms=t0 + 2_000_000,
        account_label="CrossEx(main) + Bitget(main)",
    )
    # NVD 的两条单腿（gc-okx 与 direct bitget）均被实时轮次 r_nvd_mix 剔除
    assert bf_cross["excluded_live_overlap_count"] == 2
    assert bf_cross["matched_pairs_count"] == 1
    dia_row = bf_cross["rows"][0]
    assert dia_row["card_name"] == "DIA"
    assert dia_row["buy_ex"] == "bitget" and dia_row["sell_ex"] == "gc-binance"
    assert dia_row["actual_trade_pnl_usdt"] == pytest.approx(-2047.57 + 2451.39)
    assert dia_row["actual_funding_usdt"] == pytest.approx(460.09 - 120.00)
    assert dia_row["actual_fee_usdt"] == pytest.approx(36.07 + 15.00)
    assert dia_row["actual_net_pnl_usdt"] == pytest.approx(
        dia_row["actual_trade_pnl_usdt"] + dia_row["actual_funding_usdt"] - dia_row["actual_fee_usdt"]
    )

    # 4) 端到端 Service：单源故障隔离（Bitget 429 时不影响纯 CrossEx 轮次，且含 Bitget 腿轮次绝不覆写既有真账）
    db = await connect_database(str(tmp_path / "bg_iso.db"))
    try:
        await initialize_schema(db)
        await _seed_round_sql(db, _round("r-gc-only", card_id="cg", buy_ex="gc-okx", sell_ex="gc-binance", symbol_a="NVDUSDT", symbol_b="NVDUSDT", opened_at_ms=t0, closed_at_ms=t0 + 1_010_000))
        await _seed_round_sql(db, r_nvd_mix)
        await db.execute("UPDATE astro_trade_rounds SET reconcile_status='VERIFIED', actual_net_pnl_usdt=8.88 WHERE round_id='nvd-mix'")
        await db.commit()
        repo = AstroTradeJournalRepository(db)
        gc_conn = SimpleNamespace(id="1", enabled=True, exchange=AccountConnectionExchange.GATE_CROSSEX, account_label="GC主")
        bg_conn = SimpleNamespace(id="2", enabled=True, exchange=AccountConnectionExchange.BITGET, account_label="BG主")
        conn_svc = SimpleNamespace(
            storage_ready=True,
            list_enabled_connections_with_credentials=AsyncMock(return_value=[
                (gc_conn, AccountConnectionSecretPayload(api_key="k1", api_secret="s1")),
                (bg_conn, AccountConnectionSecretPayload(api_key="k2", api_secret="s2", passphrase="p2")),
            ]),
        )
        fake_gc_adapter = SimpleNamespace(
            fetch_bundle=AsyncMock(return_value=ReconcileBundle(
                trades=_parse_trades([
                    {"transaction_id": "g1", "symbol": "OKX_FUTURE_NVD_USDT", "exchange_type": "OKX", "side": "BUY", "position_side": "LONG", "qty": "10", "price": "4.7", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
                    {"transaction_id": "g2", "symbol": "BINANCE_FUTURE_NVD_USDT", "exchange_type": "BINANCE", "side": "SELL", "position_side": "SHORT", "qty": "10", "price": "4.8", "fee": "0.1", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 1000)},
                ]),
                book_rows=[],
                pos_history=[],
            )),
            fetch_pos_history_only=AsyncMock(return_value=gc_dia_pos),
        )
        fake_bg_fail_adapter = SimpleNamespace(
            fetch_bundle=AsyncMock(side_effect=GateCrossExApiError("Bitget 限频", error_kind="rate_limited", retryable=True)),
            fetch_pos_history_only=AsyncMock(return_value=bg_pos_only),
        )
        rec_svc = AstroTradeReconcilerService(
            repo,
            account_connection_service=conn_svc,
            adapter=fake_gc_adapter,
            bitget_adapter=fake_bg_fail_adapter,
            min_batch_interval_s=0.0,
        )
        assert await rec_svc.is_key_configured() is True
        res = await rec_svc.reconcile(mode="all", force=True, respect_cooldown=False)
        assert res["ok"] is True
        assert res["failed_count"] == 1
        q = await repo.query_journal()
        by_id = {it["round_id"]: it for it in q["items"]}
        # nvd-mix 依赖 Bitget，Bitget 失败时严格保留原 VERIFIED +8.88 绝不降级覆写
        assert by_id["nvd-mix"]["reconcile_status"] == "VERIFIED"
        assert by_id["nvd-mix"]["actual_net_pnl_usdt"] == pytest.approx(8.88)
        assert by_id["nvd-mix"]["reconcile_error"] and "Bitget" in by_id["nvd-mix"]["reconcile_error"]
        # 纯 CrossEx 轮次正常落库
        assert by_id["r-gc-only"]["reconcile_status"] == "SHARED_LEG"
    finally:
        await db.close()


async def test_v2_bitget_redteam_multicoin_fee_usdc_pagination_and_no_verified_downgrade(tmp_path):
    """红队 P1/P2 回归：
    1) Bitget 多币种 feeDetail（BGB + USDT）逐币折算，绝不按 1:1 冒充 USDT；tradeSide='open'/'close' 推导 LONG/SHORT；
    2) Bitget 分页超上限 fail-closed 抛异常防截断；Classic 模式(40085)归类 unsupported_account_mode 放行混合轮次落 PARTIAL；
    3) 既有 VERIFIED 混合轮次在 Bitget 凭据停用/超留存期重算降级为 PARTIAL 时强制 preserve_existing_actuals=True；
    4) Bitget USDC-FUTURES 腿在 fetch_bundle 中同步拉取。
    """
    t0 = 1_798_200_000_000

    # 1) 多币种 feeDetail + tradeSide='open'/'close' 推导 + 未定价币种 BGB 走 price_lookup 或记 unpriced
    parsed_bg = _parse_bitget_uta_trades(
        [
            {
                "execId": "e-open", "orderId": "o1", "symbol": "BTCUSDC", "side": "sell",
                "tradeSide": "open", "execPrice": "90000", "execQty": "0.1", "execTime": str(t0 + 1000),
                "feeDetail": [{"feeCoin": "BGB", "fee": "0.5"}, {"feeCoin": "USDT", "fee": "0.2"}],
                "execPnl": "0",
            },
            {
                "execId": "e-close", "orderId": "o2", "symbol": "BTCUSDC", "side": "buy",
                "tradeSide": "close", "execPrice": "89000", "execQty": "0.1", "execTime": str(t0 + 2000),
                "feeDetail": [{"feeCoin": "USDT", "fee": "0.3"}],
                "execPnl": "100.0",
            },
        ],
        market_type="future",
    )
    assert parsed_bg[0].position_side == "SHORT"
    assert parsed_bg[1].position_side == "SHORT"
    assert parsed_bg[0].fee_items == (("BGB", 0.5), ("USDT", 0.2))

    r_usdc = _round(
        "bg-usdc", card_id="cu", buy_ex="gc-binance", sell_ex="bitget",
        symbol_a="BTCUSDC", symbol_b="BTCUSDC", opened_at_ms=t0, closed_at_ms=t0 + 10_000,
    )
    gc_tr = _parse_trades([
        {"transaction_id": "g1", "symbol": "BINANCE_FUTURE_BTC_USDC", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "0.1", "price": "89900", "fee": "0.1", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 + 1000)},
        {"transaction_id": "g2", "symbol": "BINANCE_FUTURE_BTC_USDC", "exchange_type": "BINANCE", "side": "SELL", "position_side": "LONG", "qty": "0.1", "price": "89000", "fee": "0.1", "fee_coin": "USDC", "rpnl": "-90.0", "create_time": str(t0 + 2000)},
    ])
    [out_usdc] = reconcile_rounds_from_bundle(
        target_rounds=[r_usdc],
        all_overlap_rounds=[r_usdc],
        events_by_round={},
        bundle=ReconcileBundle(trades=[*gc_tr, *parsed_bg], book_rows=[], pos_history=[]),
        now_ms=t0 + 20_000,
        price_lookup=lambda c: 4.0 if c == "BGB" else None,
    )
    # 0.5 BGB * 4.0 = 2.0 U + 0.2 + 0.3 (BG) + 0.1 + 0.1 (GC) = 2.70 U
    assert out_usdc.reconcile_status == "VERIFIED"
    assert out_usdc.actual_fee_usdt == pytest.approx(2.70)

    # 2) 既有 VERIFIED 混合轮次单边命中（模拟 Bitget 超 90 天留存期）不得降级覆盖为 PARTIAL
    r_old_ver = _round(
        "old-ver", card_id="cov", buy_ex="gc-binance", sell_ex="bitget",
        symbol_a="BTCUSDC", symbol_b="BTCUSDC", opened_at_ms=t0, closed_at_ms=t0 + 10_000,
        reconcile_status="VERIFIED",
    )
    [out_pres] = reconcile_rounds_from_bundle(
        target_rounds=[r_old_ver],
        all_overlap_rounds=[r_old_ver],
        events_by_round={},
        bundle=ReconcileBundle(trades=gc_tr, book_rows=[], pos_history=[]),
        now_ms=t0 + 20_000,
    )
    assert out_pres.preserve_existing_actuals is True
    assert out_pres.reconcile_status == "VERIFIED"

    # 3) Bitget 分页超上限 fail-closed + USDC-FUTURES 拉取 + Classic 40085 归类
    seen_cats: list[str] = []

    def cap_handler(request: httpx.Request) -> httpx.Response:
        seen_cats.append(request.url.params.get("category") or "")
        if request.url.params.get("category") == "USDC-FUTURES":
            return httpx.Response(200, json={"code": "00000", "data": {"cursor": None, "list": []}})
        # 返回满页 100 条 + 新 cursor 触发 max_pages=1 熔断
        cur = request.url.params.get("cursor") or "0"
        return httpx.Response(
            200,
            json={
                "code": "00000",
                "data": {
                    "cursor": f"next-{cur}",
                    "list": [{"execId": f"id-{cur}-{i}", "symbol": "NVDUSDT", "side": "buy", "execPrice": "1", "execQty": "1", "createdTime": str(t0 + i)} for i in range(100)],
                },
            },
        )

    bg_creds = ResolvedBitgetCreds(status="ok", message="ok", account_label="BG", api_key="k", api_secret="s", passphrase="p")
    async with httpx.AsyncClient(transport=httpx.MockTransport(cap_handler)) as client:
        adp = BitgetReconcilerAdapter(http_client=client, max_pages=1)
        with pytest.raises(GateCrossExApiError, match="分页超过上限"):
            await adp.fetch_bundle(start_ms=t0, end_ms=t0 + 1000, creds=bg_creds, include_usdc_futures=True)
    assert "USDC-FUTURES" in seen_cats

    # 4) Classic 40085 归类 unsupported_account_mode，放行 ESTIMATED 混合轮次先落 PARTIAL 不死循环
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(400, json={"code": "40085", "msg": "Classic Account API"})
        )
    ) as client:
        adp_c = BitgetReconcilerAdapter(http_client=client)
        with pytest.raises(GateCrossExApiError) as ei:
            await adp_c.fetch_bundle(start_ms=t0, end_ms=t0 + 1000, creds=bg_creds)
        assert ei.value.error_kind == "unsupported_account_mode" and ei.value.retryable is False

    db = await connect_database(str(tmp_path / "classic_mix.db"))
    try:
        await initialize_schema(db)
        await _seed_round_sql(db, r_usdc)
        repo = AstroTradeJournalRepository(db)
        gc_conn = SimpleNamespace(id="1", enabled=True, exchange=AccountConnectionExchange.GATE_CROSSEX, account_label="GC主")
        bg_conn = SimpleNamespace(id="2", enabled=True, exchange=AccountConnectionExchange.BITGET, account_label="BG旧")
        conn_svc = SimpleNamespace(
            storage_ready=True,
            list_enabled_connections_with_credentials=AsyncMock(return_value=[
                (gc_conn, AccountConnectionSecretPayload(api_key="k1", api_secret="s1")),
                (bg_conn, AccountConnectionSecretPayload(api_key="k2", api_secret="s2", passphrase="p2")),
            ]),
        )
        rec_c = AstroTradeReconcilerService(
            repo,
            account_connection_service=conn_svc,
            adapter=SimpleNamespace(fetch_bundle=AsyncMock(return_value=ReconcileBundle(trades=gc_tr, book_rows=[], pos_history=[]))),
            bitget_adapter=SimpleNamespace(fetch_bundle=AsyncMock(side_effect=GateCrossExApiError("Classic", error_kind="unsupported_account_mode", retryable=False))),
            min_batch_interval_s=0.0,
        )
        res_c = await rec_c.reconcile(mode="unreconciled", respect_cooldown=False)
        assert res_c["ok"] is True and res_c["partial_count"] == 1
        q_c = await repo.query_journal()
        assert q_c["items"][0]["reconcile_status"] == "PARTIAL"
        assert q_c["items"][0]["reconcile_error"] is None
    finally:
        await db.close()

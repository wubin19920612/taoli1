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
    GateCrossExApiError,
    GateCrossExReconcilerAdapter,
    ReconcileBundle,
    ResolvedCrossExCreds,
    _parse_book_rows,
    _parse_pos_history,
    _parse_trades,
    reconcile_rounds_from_bundle,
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
        open_snapshot={"leg_b": {"dex": "io"}},
    )
    # Card 2: gc-okx OPENAI -> gc-hl:io:OAI (active 20..60m, vol 1000 U)
    r2 = _round(
        "r-s2", card_id="c2", card_name="OPENAI-OAI-OKX",
        buy_ex="gc-okx", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI",
        opened_at_ms=t0 + 1_200_000, closed_at_ms=t0 + 3_600_000, peak_notional_usdt=1000.0,
        open_snapshot={"leg_b": {"dex": "io"}},
    )
    # Fill events for volume share in overlap window: r1=3000U (75%), r2=1000U (25%)
    events_by_round = {
        "r-s1": [
            {"observed_at_ms": t0 + 1_500_000, "delta_b": 30.0, "qty_b_after": 30.0, "avg_open_b": 100.0, "notional_after": 6000.0},
        ],
        "r-s2": [
            {"observed_at_ms": t0 + 1_500_000, "delta_b": 10.0, "qty_b_after": 10.0, "avg_open_b": 100.0, "notional_after": 2000.0},
        ],
    }
    raw_trades = [
        # Exclusive trade for r1 on non-shared leg gc-binance
        {"transaction_id": "bn1", "symbol": "BINANCE_FUTURE_OPENAI_USDT", "exchange_type": "BINANCE", "side": "BUY", "position_side": "LONG", "qty": "30", "price": "100", "fee": "1.0", "fee_coin": "USDT", "rpnl": "0", "create_time": str(t0 + 10_000)},
        # Exclusive HL fill BEFORE r2 opened -> 100% belongs to r1
        {"transaction_id": "hl_pre", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "SELL", "position_side": "SHORT", "qty": "10", "price": "101", "fee": "0.4", "fee_coin": "USDC", "rpnl": "0", "create_time": str(t0 + 300_000)},
        # Shared HL fill during overlap -> 75% r1 / 25% r2
        {"transaction_id": "hl_ov", "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "exchange_type": "HYPERLIQUID", "side": "BUY", "position_side": "SHORT", "qty": "40", "price": "100", "fee": "2.0", "fee_coin": "USDC", "rpnl": "40.0", "create_time": str(t0 + 2_000_000)},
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
    # Conservation check: sum of trade_pnl = 40.0, sum of fees = 1.0 + 0.4 + 2.0 = 3.40
    assert (out1.actual_trade_pnl_usdt or 0.0) + (out2.actual_trade_pnl_usdt or 0.0) == pytest.approx(40.0)
    assert (out1.actual_fee_usdt or 0.0) + (out2.actual_fee_usdt or 0.0) == pytest.approx(3.40)
    assert out1.actual_trade_pnl_usdt == pytest.approx(30.0)
    assert out2.actual_trade_pnl_usdt == pytest.approx(10.0)
    assert out1.actual_fee_usdt == pytest.approx(1.0 + 0.4 + 1.5)
    assert out2.actual_fee_usdt == pytest.approx(0.5)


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
        await _seed_round_sql(db, _round("p-1", card_id="c1", card_name="OAI-1", buy_ex="gc-binance", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI", opened_at_ms=t0, closed_at_ms=t0 + 3_600_000, peak_notional_usdt=1000.0, open_snapshot={"leg_b": {"dex": "io"}}))
        await _seed_round_sql(db, _round("p-2", card_id="c2", card_name="OAI-2", buy_ex="gc-okx", sell_ex="gc-hl", symbol_a="OPENAIUSDT", symbol_b="io:OAI", opened_at_ms=t0 + 600_000, closed_at_ms=t0 + 3_600_000, peak_notional_usdt=1000.0, open_snapshot={"leg_b": {"dex": "io"}}))
        await _seed_round_sql(db, _round("p-part", card_id="c3", card_name="PART", buy_ex="gc-okx", sell_ex="bitget", opened_at_ms=t0, closed_at_ms=t0 + 600_000))
        await db.execute("UPDATE astro_trade_rounds SET reconcile_status = 'PARTIAL', reconcile_error = NULL WHERE round_id = 'p-part'")
        await db.commit()

        repo = AstroTradeJournalRepository(db)
        unrec = await repo.list_rounds_for_reconcile(mode="unreconciled")
        assert {r["round_id"] for r in unrec} == {"p-1", "p-2"}

        fake_bundle = ReconcileBundle(
            trades=_parse_trades([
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

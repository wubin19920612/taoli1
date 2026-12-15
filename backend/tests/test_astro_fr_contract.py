"""taoli1 侧 FR 权威公式黄金向量与 astro_pause_card 安全门禁单测。"""
from __future__ import annotations

import asyncio
import base64
from decimal import Decimal
import json
from pathlib import Path
import time

import pytest

from app.services.astro_fr import (
    FORMULA_VERSION,
    compute_fr_positions,
    fr_ratio_from_spread_pct,
    spread_pct_from_fr_ratio,
    verify_golden_file,
    verify_upstream_fr_cards,
)
from app.tools.astro_pause_card import (
    compute_draft_hash,
    is_in_reload_blackout,
    submit_with_timeout_recheck,
    validate_and_recompute_plan,
)

GOLDEN_PATH = Path(__file__).resolve().parent / "fixtures" / "fr_golden.json"


def _sample_plan(*, now_ms: int, open_s: str = "-5.8", close_s: str = "-15.0", intent: str = "REVERSE_FUNDING_CAPTURE") -> dict:
    op, cp, dc = compute_fr_positions(open_s, close_s, intent)  # type: ignore[arg-type]
    plan = {
        "plan_id": "draft:test01",
        "event_id": "corp:OKX:ARTY:2026-12-15",
        "revision": 2,
        "pair_type": "FR",
        "pair_name": "ARTY-ARTYSTOCK",
        "strategy_intent": intent,
        "buy_exchange": "gc-binance",
        "buy_raw_symbol": "ARTYUSDT",
        "sell_exchange": "gc-bybit",
        "sell_raw_symbol": "ARTYSTOCKUSDT",
        "open_spread_pct": open_s,
        "close_spread_pct": close_s,
        "open_position": op,
        "close_position": cp,
        "status": False,
        "disable_open": True,
        "disable_close": dc,
        "formula_version": FORMULA_VERSION,
        "max_trade_usdt": "10",
        "leverage": "1",
        "min_notional": "10",
        "max_notional": "10",
        "buy_hl_dex": None,
        "sell_hl_dex": None,
        "created_at_ms": now_ms,
        "expires_at_ms": now_ms + 600_000,
    }
    plan["draft_hash"] = compute_draft_hash(plan)
    return plan


def test_fr_golden_vectors_all_pass_within_1e6() -> None:
    res = verify_golden_file(GOLDEN_PATH, max_abs_error=Decimal("0.000001"))
    assert res.ok, f"Golden check errors: {res.errors}"
    assert res.checked >= 9


def test_fr_exact_known_samples_and_disable_close_derivation() -> None:
    op, cp, dc = compute_fr_positions("-5.8", "-15.0", "REVERSE_FUNDING_CAPTURE")
    assert op == "1.059732"
    assert cp == "1.162162"
    assert dc is True

    op2, cp2, dc2 = compute_fr_positions("3.0", "1.8", "SPREAD_REVERSION")
    assert op2 == "0.970443"
    assert cp2 == "0.982161"
    assert dc2 is False
    assert Decimal(op2) < Decimal(cp2)

    # 逆公式往返精度
    back = spread_pct_from_fr_ratio(fr_ratio_from_spread_pct("-5.8"))
    assert abs(back - Decimal("-5.8")) < Decimal("0.00001")


def test_validate_plan_rejects_tampered_active_or_expired_draft() -> None:
    now_ms = int(time.time() * 1000)
    plan = _sample_plan(now_ms=now_ms)
    ok = validate_and_recompute_plan(plan, now_ms=now_ms + 1000)
    assert ok.ok and ok.authoritative_pair is not None
    assert ok.authoritative_pair["status"] is False
    assert ok.authoritative_pair["disableOpen"] is True
    assert ok.authoritative_pair["disableClose"] is True

    # 1) 篡改数值被权威重算 + hash 拦截
    tampered = dict(plan, open_position="1.050000")
    res_tamp = validate_and_recompute_plan(tampered, now_ms=now_ms + 1000)
    assert not res_tamp.ok and len(res_tamp.errors) >= 2

    # 2) 试图启卡（status=True）拦截
    active = dict(plan, status=True)
    res_act = validate_and_recompute_plan(active, now_ms=now_ms + 1000)
    assert not res_act.ok and any("status" in e for e in res_act.errors)

    # 3) 过期草案拦截
    res_exp = validate_and_recompute_plan(plan, now_ms=now_ms + 700_000)
    assert not res_exp.ok and any("过期" in e for e in res_exp.errors)


def test_upstream_fr_contract_circuit_breaker() -> None:
    good_cards = [
        {"name": "A-A", "type": "FR", "regressionValue": "1", "rateMultiply": "1", "openPosition": "0.97", "closePosition": "1.00"},
        {"name": "B-B", "type": "FR", "regressionValue": "1", "rateMultiply": "1", "openPosition": "1.05", "closePosition": "1.16"},
        {"name": "C-C", "type": "FR", "regressionValue": "1", "rateMultiply": "1", "openPosition": "0.99", "closePosition": "1.00"},
    ]
    assert verify_upstream_fr_cards(good_cards)[0] is True

    drifted = [*good_cards, {"name": "BAD-BAD", "type": "FR", "regressionValue": "1", "rateMultiply": "1", "openPosition": "1.05", "closePosition": "0.99"}]
    ok, msg = verify_upstream_fr_cards(drifted)
    assert ok is False and "漂移" in msg


def test_submit_blocks_duplicate_blackout_and_rechecks_on_timeout() -> None:
    now_ms = 1_700_000_000_000
    plan = _sample_plan(now_ms=now_ms)
    pair = validate_and_recompute_plan(plan, now_ms=now_ms).authoritative_pair
    assert pair is not None

    base_cards = [
        {"name": "EWY-EWY", "type": "FR", "regressionValue": "1", "rateMultiply": "1", "openPosition": "0.99", "closePosition": "1.00", "buyEx": "gc-hl", "sellEx": "gc-bybit"},
        {"name": "EDEN-EDEN", "type": "FR", "regressionValue": "1", "rateMultiply": "1", "openPosition": "0.97", "closePosition": "0.98", "buyEx": "gc-aster", "sellEx": "gc-binance"},
        {"name": "EWZ-EWZ", "type": "FR", "regressionValue": "1", "rateMultiply": "1", "openPosition": "0.99", "closePosition": "1.00", "buyEx": "gc-bybit", "sellEx": "gc-okx"},
    ]

    class FakeClient:
        def __init__(self, cards: list[dict], *, timeout_but_persisted: bool = False):
            self.cards = list(cards)
            self.timeout_but_persisted = timeout_but_persisted
            self.add_calls = 0

        async def list_pairs(self):
            return list(self.cards)

        async def add_pair(self, p: dict):
            self.add_calls += 1
            if self.timeout_but_persisted:
                self.cards.append(p)
                raise TimeoutError("astro-core reload timed out")
            self.cards.append(p)
            return {"code": 0}

    # 1) 禁窗阻断（T-2m）
    assert is_in_reload_blackout(now_ms, now_ms + 120_000) is True
    c1 = FakeClient(base_cards)
    ok1, msg1, unc1 = asyncio.run(submit_with_timeout_recheck(c1, pair, deadline_ms=now_ms + 120_000, now_ms=now_ms))
    assert ok1 is False and unc1 is False and "禁窗" in msg1 and c1.add_calls == 0

    # 2) 查重阻断（缺少死线时拒绝；显式 no_deadline_confirmed 后进入查重）
    c2 = FakeClient([*base_cards, pair])
    ok_nodl, msg_nodl, _ = asyncio.run(submit_with_timeout_recheck(c2, pair, now_ms=now_ms))
    assert ok_nodl is False and "死线" in msg_nodl
    ok2, msg2, _ = asyncio.run(submit_with_timeout_recheck(c2, pair, no_deadline_confirmed=True, now_ms=now_ms))
    assert ok2 is False and "查重" in msg2 and c2.add_calls == 0

    # 3) add 超时但实际已按精确参数落库 -> list() 回查确认成功，阻止重复重试
    c3 = FakeClient(base_cards, timeout_but_persisted=True)
    ok3, msg3, unc3 = asyncio.run(submit_with_timeout_recheck(c3, pair, plan=plan, no_deadline_confirmed=True, now_ms=now_ms))
    assert ok3 is True and unc3 is False and "阻止重复重试" in msg3 and c3.add_calls == 1

    # 4) 篡改杠杆或极端价差 199.99999% 量化归零均拦截
    bad_lev = dict(plan, leverage="9")
    assert validate_and_recompute_plan(bad_lev, now_ms=now_ms).ok is False
    with pytest.raises(ValueError):
        compute_fr_positions("199.99999", "0.0")

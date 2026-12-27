# module: m07_pool_margin_lock_and_venue_quotas
# huice-module: m07
"""Huice v2.3 m07: 8 所精确配额 + 20%/25%E 净空悬崖 + UTA 零增量 + 38%E Tier-B 节流 + CrossEx HTTP 409 母池并发锁（纯标准库）。"""

from __future__ import annotations

from dataclasses import dataclass

V23_VENUE_QUOTA_WEIGHTS: dict[str, float] = {
    "binance": 0.25, "bybit": 0.22, "okx": 0.14, "hyperliquid": 0.14,
    "lighter": 0.10, "bitget": 0.08, "gate": 0.04, "aster": 0.03,
}
TAIL_NET_SHORT_VENUES = frozenset({"gate", "aster"})
HOT_BUFFER_PARITY_RATIO = 0.20
STANDARD_NET_SHORT_RATIO = 0.25
TIER_B_MARGIN_THROTTLE_RATIO = 0.38
STEP_OPEN_CONCURRENCY_FACTOR = 0.75
CROSSEX_POOL_ID = "gate_crossex"
CROSSEX_POOL_NET_SHORT_CAP_RATIO = 0.65

HARD_BLOCK_ADMISSION_CODES = frozenset({
    "GC_ACCOUNT_LEVERAGE_EXCEEDS_CAP",
    "LEVERAGE_EXCEEDS_CAP",
    "GC_SYMBOL_SUSPENDED",
    "POOL_MARGIN_OVERCOMMITTED",
    "VENUE_NET_SHORT_CLIFF_EXCEEDED",
    "CROSSEX_POOL_NET_SHORT_CAP_EXCEEDED",
    "TIER_B_MARGIN_THROTTLED",
})


@dataclass(frozen=True, slots=True)
class RiskLimitTier:
    tier: int
    min_notional_usdt: float
    max_notional_usdt: float
    leverage_max: int
    maintenance_rate: float


@dataclass(frozen=True, slots=True)
class LegGateInput:
    exchange: str
    is_spot: bool
    is_gc: bool
    gc_symbol: str | None
    card_leg_notional_usdt: float
    quote_ccy: str = "USDT"
    gc_position_notional_usdt: float = 0.0
    gc_account_leverage: int | None = None
    gc_suspended: bool = False
    native_max_leverage: int = 20
    gc_risk_tiers: tuple[RiskLimitTier, ...] = ()


@dataclass(frozen=True, slots=True)
class CardOpenGateEntry:
    card_id: str
    wants_auto_open: bool
    card_leverage: int
    max_trade_usdt: float
    leg_a: LegGateInput
    leg_b: LegGateInput
    is_tier_b: bool = False


@dataclass(frozen=True, slots=True)
class OpenAdmissionIssue:
    code: str
    severity: str       # "blocked" | "warning"
    detail: str
    pool_id: str | None = None


def resolve_margin_pool_id(exchange: str, is_gc: bool) -> str:
    if is_gc or exchange.strip().lower().startswith("gc-"):
        return CROSSEX_POOL_ID
    return f"native:{exchange.strip().lower()}"


def is_same_exchange_uta_legs(leg_a: LegGateInput, leg_b: LegGateInput) -> bool:
    if leg_a.is_spot or leg_b.is_spot:
        return False
    if leg_a.exchange.strip().lower() != leg_b.exchange.strip().lower():
        return False
    return {leg_a.quote_ccy.upper(), leg_b.quote_ccy.upper()} == {"USDT", "USDC"}


def lookup_tier_leverage_cap(tiers: tuple[RiskLimitTier, ...], aggregate_notional: float) -> tuple[int | None, float | None]:
    if not tiers:
        return None, None
    for t in sorted(tiers, key=lambda x: (x.max_notional_usdt, x.tier)):
        if aggregate_notional <= t.max_notional_usdt + 1e-6:
            return max(1, int(t.leverage_max)), float(t.maintenance_rate)
    last = max(tiers, key=lambda x: (x.max_notional_usdt, x.tier))
    return max(1, int(last.leverage_max)), float(last.maintenance_rate)


def check_open_admission(
    candidate: CardOpenGateEntry,
    existing_entries: list[CardOpenGateEntry],
    pool_balances: dict[str, tuple[float | None, float | None]],
    *,
    total_equity_u: float = 30_000.0,
    total_margin_used_u: float = 0.0,
) -> tuple[bool, list[OpenAdmissionIssue]]:
    """建卡/启卡/加仓控制面 O(1) 硬门禁：命中任一硬阻断返回 (False, issues) -> HTTP 409。"""
    issues: list[OpenAdmissionIssue] = []
    if not candidate.wants_auto_open:
        return True, issues

    is_uta = is_same_exchange_uta_legs(candidate.leg_a, candidate.leg_b)
    if candidate.is_tier_b and (not is_uta) and total_margin_used_u > total_equity_u * TIER_B_MARGIN_THROTTLE_RATIO + 1e-9:
        issues.append(OpenAdmissionIssue("TIER_B_MARGIN_THROTTLED", "blocked", "在途保证金超过 38% E 节流阀，暂停非 UTA Tier-B 新开"))

    all_entries = [e for e in existing_entries if e.card_id != candidate.card_id] + [candidate]

    # 1) 按 gc_symbol 聚合跨卡同币总名义
    base_pos: dict[str, float] = {}
    rem_open: dict[str, float] = {}
    for e in all_entries:
        for lg in (e.leg_a, e.leg_b):
            if lg.is_gc and lg.gc_symbol:
                base_pos[lg.gc_symbol] = max(base_pos.get(lg.gc_symbol, 0.0), lg.gc_position_notional_usdt, lg.card_leg_notional_usdt)
                if e.wants_auto_open:
                    rem_open[lg.gc_symbol] = rem_open.get(lg.gc_symbol, 0.0) + max(0.0, e.max_trade_usdt - lg.card_leg_notional_usdt)

    req_lev = max(1, int(candidate.card_leverage))
    for lg in (candidate.leg_a, candidate.leg_b):
        if lg.is_spot:
            continue
        pid = resolve_margin_pool_id(lg.exchange, lg.is_gc)
        if lg.is_gc and lg.gc_suspended:
            issues.append(OpenAdmissionIssue("GC_SYMBOL_SUSPENDED", "blocked", f"CrossEx {lg.gc_symbol} 已停牌", pid))
        agg_u = base_pos.get(lg.gc_symbol or "", 0.0) + rem_open.get(lg.gc_symbol or "", 0.0) if lg.gc_symbol else candidate.max_trade_usdt
        tier_cap, tier_mmr = lookup_tier_leverage_cap(lg.gc_risk_tiers, agg_u) if (lg.is_gc and lg.gc_risk_tiers) else (None, None)
        eff_cap = min(lg.native_max_leverage, tier_cap) if tier_cap is not None else lg.native_max_leverage
        if req_lev > eff_cap:
            issues.append(OpenAdmissionIssue("LEVERAGE_EXCEEDS_CAP", "blocked", f"{lg.exchange} 杠杆 {req_lev}x > 档位上限 {eff_cap}x", pid))
        if lg.is_gc and lg.gc_account_leverage is not None and lg.gc_account_leverage > eff_cap:
            issues.append(OpenAdmissionIssue("GC_ACCOUNT_LEVERAGE_EXCEEDS_CAP", "blocked", f"账户残留杠杆 {lg.gc_account_leverage}x > {eff_cap}x", pid))
        elif lg.is_gc and lg.gc_account_leverage is not None and lg.gc_account_leverage > req_lev:
            issues.append(OpenAdmissionIssue("GC_ACCOUNT_LEVERAGE_HIGHER_THAN_CARD", "warning", f"CrossEx 账户杠杆 {lg.gc_account_leverage}x > 卡片 {req_lev}x（严禁多卡静默抑制）", pid))
        if tier_mmr is not None and tier_mmr >= 0.10:
            issues.append(OpenAdmissionIssue("GC_MMR_SPIKE", "warning", f"CrossEx 目标档位 MMR={tier_mmr*100:.1f}%>=10%", pid))

    # 2) 跨卡母池可用保证金扣除 20% E 热备安全垫硬锁
    pending_im: dict[str, float] = {}
    card_cnt: dict[str, int] = {}
    for e in all_entries:
        if not e.wants_auto_open or e.max_trade_usdt <= 0.0:
            continue
        lev = max(1, int(e.card_leverage))
        for lg in (e.leg_a, e.leg_b):
            rem_u = max(0.0, e.max_trade_usdt - lg.card_leg_notional_usdt)
            if rem_u <= 1.0:
                continue
            pid = resolve_margin_pool_id(lg.exchange, lg.is_gc)
            pending_im[pid] = pending_im.get(pid, 0.0) + (rem_u if lg.is_spot else rem_u / float(lev))
            card_cnt[pid] = card_cnt.get(pid, 0) + 1

    for pid in {resolve_margin_pool_id(candidate.leg_a.exchange, candidate.leg_a.is_gc), resolve_margin_pool_id(candidate.leg_b.exchange, candidate.leg_b.is_gc)}:
        eq, avail = pool_balances.get(pid, (None, None))
        if avail is None:
            continue
        eff_im = pending_im.get(pid, 0.0) * (1.0 if card_cnt.get(pid, 0) <= 1 else STEP_OPEN_CONCURRENCY_FACTOR)
        usable = max(0.0, float(avail) - float(eq or 0.0) * HOT_BUFFER_PARITY_RATIO)
        if eff_im > usable + 1e-6:
            issues.append(OpenAdmissionIssue("POOL_MARGIN_OVERCOMMITTED", "blocked", f"池 {pid} 待开 IM ${eff_im:.0f} > 扣20%热备可用 ${usable:.0f}", pid))

    # 3) 单所净空头热备悬崖校验（$100k 档收紧 15%/22% E；非 UTA 跨所空腿；同所 UTA 增量=0）+ CrossEx 母池 65% 总净空硬顶
    if not is_uta:
        sell_ex = candidate.leg_b.exchange.strip().lower()
        frag_cap = 0.15 if total_equity_u >= 65_000.0 else HOT_BUFFER_PARITY_RATIO
        std_cap = 0.22 if total_equity_u >= 65_000.0 else STANDARD_NET_SHORT_RATIO
        cap_ratio = frag_cap if sell_ex in TAIL_NET_SHORT_VENUES else std_cap
        cap_u = total_equity_u * cap_ratio
        gross_s = sum(e.max_trade_usdt for e in all_entries if (not is_same_exchange_uta_legs(e.leg_a, e.leg_b)) and e.leg_b.exchange.strip().lower() == sell_ex)
        gross_l = sum(e.max_trade_usdt for e in all_entries if (not is_same_exchange_uta_legs(e.leg_a, e.leg_b)) and (not e.leg_a.is_spot) and e.leg_a.exchange.strip().lower() == sell_ex)
        if max(0.0, gross_s - gross_l) > cap_u + 1e-6:
            issues.append(OpenAdmissionIssue("VENUE_NET_SHORT_CLIFF_EXCEEDED", "blocked", f"{sell_ex} 净空敞口超过 {cap_ratio*100:.0f}% E 硬悬崖 (${cap_u:.0f})"))

    gc_eq, _ = pool_balances.get(CROSSEX_POOL_ID, (None, None))
    if gc_eq is not None and gc_eq > 0.0 and (candidate.leg_a.is_gc or candidate.leg_b.is_gc):
        gc_s = sum(e.max_trade_usdt for e in all_entries if (not is_same_exchange_uta_legs(e.leg_a, e.leg_b)) and e.leg_b.is_gc)
        gc_l = sum(e.max_trade_usdt for e in all_entries if (not is_same_exchange_uta_legs(e.leg_a, e.leg_b)) and (not e.leg_a.is_spot) and e.leg_a.is_gc)
        gc_net_short_cap = float(gc_eq) * CROSSEX_POOL_NET_SHORT_CAP_RATIO
        if max(0.0, gc_s - gc_l) > gc_net_short_cap + 1e-6:
            issues.append(OpenAdmissionIssue("CROSSEX_POOL_NET_SHORT_CAP_EXCEEDED", "blocked", f"CrossEx 母池总净空 ${gc_s - gc_l:.0f} > 65% 母池权益 (${gc_net_short_cap:.0f})", CROSSEX_POOL_ID))

    return (not any(i.code in HARD_BLOCK_ADMISSION_CODES for i in issues)), issues


def run_module_selftest() -> bool:
    assert abs(sum(V23_VENUE_QUOTA_WEIGHTS.values()) - 1.0) < 1e-9
    assert resolve_margin_pool_id("gc-binance", True) == "gate_crossex"
    assert resolve_margin_pool_id("binance", False) == "native:binance"
    c1 = CardOpenGateEntry(
        "c1", True, 2, 3000.0,
        LegGateInput("binance", False, False, None, 0.0),
        LegGateInput("gate", False, False, None, 0.0),
    )
    ok, issues = check_open_admission(c1, [], {"native:gate": (2000.0, 500.0)}, total_equity_u=10_000.0)
    assert not ok and any(i.code in ("POOL_MARGIN_OVERCOMMITTED", "VENUE_NET_SHORT_CLIFF_EXCEEDED") for i in issues)
    c_100k = CardOpenGateEntry(
        "c100k", True, 2, 18000.0,
        LegGateInput("binance", False, False, None, 0.0),
        LegGateInput("gate", False, False, None, 0.0),
    )
    ok_100k, iss_100k = check_open_admission(c_100k, [], {}, total_equity_u=100_000.0)
    assert not ok_100k and any(i.code == "VENUE_NET_SHORT_CLIFF_EXCEEDED" for i in iss_100k)
    c_gc = CardOpenGateEntry(
        "c_gc", True, 2, 7000.0,
        LegGateInput("binance", False, False, None, 0.0),
        LegGateInput(
            "gc-bybit", False, True, "WIF", 0.0, gc_account_leverage=3,
            gc_risk_tiers=(RiskLimitTier(1, 0.0, 20000.0, 5, 0.12),),
        ),
    )
    ok_gc, iss_gc = check_open_admission(c_gc, [], {CROSSEX_POOL_ID: (10_000.0, 8_000.0)}, total_equity_u=50_000.0)
    gc_codes = {i.code for i in iss_gc}
    assert (not ok_gc) and {"CROSSEX_POOL_NET_SHORT_CAP_EXCEEDED", "GC_ACCOUNT_LEVERAGE_HIGHER_THAN_CARD", "GC_MMR_SPIKE"}.issubset(gc_codes)
    c_uta = CardOpenGateEntry(
        "c_uta", True, 3, 5000.0,
        LegGateInput("bybit", False, False, None, 0.0, quote_ccy="USDT"),
        LegGateInput("bybit", False, False, None, 0.0, quote_ccy="USDC"),
        is_tier_b=True,
    )
    ok_uta, _ = check_open_admission(c_uta, [], {}, total_equity_u=10_000.0, total_margin_used_u=4500.0)
    assert ok_uta is True
    return True

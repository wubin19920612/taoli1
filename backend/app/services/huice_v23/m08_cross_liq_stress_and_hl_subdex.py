# module: m08_cross_liq_stress_and_hl_subdex
# huice-module: m08
"""Huice v2.3 m08: 全 7 路情景 A/B 解禁 + 4h 逆风扣息 + 跳档重估 + HL 同源零混币 Mark + 子 DEX 路由（纯标准库）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

DEFAULT_EST_MMR_PCT = 2.5
DEFAULT_TIER_JUMP_MMR_MULT = 1.5


@dataclass(frozen=True, slots=True)
class CrossPositionLeg:
    symbol: str
    side: str                       # "long" | "short"
    notional_usd: float
    maintenance_margin_usd: float
    is_isolated: bool = False
    hourly_funding_bleed_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class AccountMarginSnapshotV22:
    exchange: str
    equity_usd: float
    total_mm_usd: float
    isolated_reserve_usd: float = 0.0
    isolated_mm_usd: float = 0.0
    available_margin_usd: float | None = None


@dataclass(frozen=True, slots=True)
class CrossStressResultV22:
    exposure_direction: str
    e_cross_eff_usd: float
    mm_cross_usd: float
    funding_bleed_4h_usd: float
    scenario_a_up_pct: float | None
    scenario_a_down_pct: float | None
    scenario_b_spread_pct: float | None
    mmr_usage_pct: float


def resolve_hl_mark_price(
    *,
    position_value_usd: float | None,
    signed_size: float | None,
    raw_unfx_mark_price: float | None,
) -> float | None:
    """HL 标记价零混币解析：优先同瞬时同币种 abs(positionValue)/abs(szi)，严禁回退乘过 FX 的 row.bid。"""
    if position_value_usd is not None and signed_size is not None and abs(signed_size) > 1e-12:
        px = abs(float(position_value_usd)) / abs(float(signed_size))
        if px > 0.0:
            return px
    if raw_unfx_mark_price is not None and raw_unfx_mark_price > 0.0:
        return float(raw_unfx_mark_price)
    return None


def resolve_crossex_hl_dex(
    gc_symbol: str,
    payload_tag: str | None,
    gc_symbol_tag_lookup: Callable[[str], str | None] | None = None,
) -> str:
    """修复 Gate CrossEx 无冒号 HIP-3 符号误归 'main' 致 6 元组索引返回 None 的盲区。"""
    if payload_tag and payload_tag.strip():
        return payload_tag.strip().lower()
    if ":" in gc_symbol:
        parts = gc_symbol.split(":", 1)[0].split("_")
        if parts and parts[-1]:
            return parts[-1].lower()
    if gc_symbol_tag_lookup is not None:
        tag = gc_symbol_tag_lookup(gc_symbol)
        if tag and tag.strip():
            return tag.strip().lower()
    return "main"


def compute_cross_stress_v22(
    snap: AccountMarginSnapshotV22,
    positions: list[CrossPositionLeg],
    *,
    funding_lookahead_hours: float = 4.0,
    tier_jump_mmr_mult: float = DEFAULT_TIER_JUMP_MMR_MULT,
) -> CrossStressResultV22:
    cross_legs = [p for p in positions if not p.is_isolated and p.notional_usd > 0.0]
    if not cross_legs:
        return CrossStressResultV22("empty", max(0.0, snap.equity_usd), 0.0, 0.0, None, None, None, 0.0)

    long_n = sum(p.notional_usd for p in cross_legs if p.side.lower() == "long")
    short_n = sum(p.notional_usd for p in cross_legs if p.side.lower() == "short")
    gross_n = long_n + short_n
    net_n = long_n - short_n

    bleed_4h = sum(max(0.0, p.hourly_funding_bleed_usd) for p in cross_legs) * max(0.0, funding_lookahead_hours)
    e_cross_eff = max(0.0, max(0.0, snap.equity_usd - max(0.0, snap.isolated_reserve_usd)) - bleed_4h)
    sum_iso_mm = max(snap.isolated_mm_usd, sum(p.maintenance_margin_usd for p in positions if p.is_isolated))
    mm_cross = max(0.0, snap.total_mm_usd - sum_iso_mm) or sum(p.maintenance_margin_usd for p in cross_legs)
    mmr_usage = (mm_cross / e_cross_eff * 100.0) if e_cross_eff > 0.0 else 100.0
    buf = max(0.0, e_cross_eff - mm_cross)

    scen_b = round(buf / max(0.5 * gross_n, 1e-6) * 100.0, 2) if gross_n > 0.0 else None
    scen_a_up: float | None = None
    denom_up = mm_cross - net_n
    if denom_up > 1e-6:
        k_raw = (e_cross_eff - net_n) / denom_up
        if k_raw > 1.5 and (mm_cross * max(1.0, tier_jump_mmr_mult) - net_n) > 1e-6:
            k_eff = min(k_raw, (e_cross_eff - net_n) / (mm_cross * max(1.0, tier_jump_mmr_mult) - net_n))
        else:
            k_eff = k_raw
        scen_a_up = round(max(0.0, (k_eff - 1.0) * 100.0), 2)

    scen_a_down: float | None = None
    if net_n > mm_cross + 1e-6:
        k_dn = max(0.0, (net_n - e_cross_eff) / (net_n - mm_cross))
        scen_a_down = round(max(0.0, (1.0 - k_dn) * 100.0), 2)

    direction = "balanced" if abs(net_n) <= 0.05 * gross_n else ("net_short" if net_n < 0.0 else "net_long")
    return CrossStressResultV22(direction, round(e_cross_eff, 2), round(mm_cross, 2), round(bleed_4h, 2), scen_a_up, scen_a_down, scen_b, round(mmr_usage, 2))


def evaluate_account_stress_severity_all_venues(stress: CrossStressResultV22) -> tuple[str, list[str]]:
    """解禁全 7 路情景 A/B 告警（彻底移除 position_liq_monitor.py:L576 仅限 gate_crossex 锁）。"""
    if stress.exposure_direction == "empty":
        return "ok", []
    reasons: list[str] = []
    rank = 0
    if stress.mmr_usage_pct >= 85.0:
        rank = max(rank, 3); reasons.append(f"MMR_CRITICAL({stress.mmr_usage_pct:.1f}%)")
    elif stress.mmr_usage_pct >= 70.0:
        rank = max(rank, 2); reasons.append(f"MMR_P0({stress.mmr_usage_pct:.1f}%)")
    elif stress.mmr_usage_pct >= 45.0:
        rank = max(rank, 1); reasons.append(f"MMR_P1({stress.mmr_usage_pct:.1f}%)")
    mins = [v for v in (stress.scenario_a_up_pct, stress.scenario_a_down_pct) if v is not None]
    if mins:
        m = min(mins)
        if m < 15.0:
            rank = max(rank, 3); reasons.append(f"SCEN_A_CRITICAL({m:.1f}%)")
        elif m < 35.0:
            rank = max(rank, 2); reasons.append(f"SCEN_A_P0({m:.1f}%)")
        elif m < 80.0:
            rank = max(rank, 1); reasons.append(f"SCEN_A_P1({m:.1f}%)")
    if stress.scenario_b_spread_pct is not None:
        if stress.scenario_b_spread_pct < 8.0:
            rank = max(rank, 2); reasons.append(f"SCEN_B_P0({stress.scenario_b_spread_pct:.1f}%)")
        elif stress.scenario_b_spread_pct < 15.0:
            rank = max(rank, 1); reasons.append(f"SCEN_B_P1({stress.scenario_b_spread_pct:.1f}%)")
    return {0: "ok", 1: "p1", 2: "p0", 3: "critical"}[rank], reasons


def run_module_selftest() -> bool:
    assert abs((resolve_hl_mark_price(position_value_usd=1000.0, signed_size=-10.0, raw_unfx_mark_price=99.0) or 0.0) - 100.0) < 1e-9
    assert resolve_crossex_hl_dex("HYPERLIQUID_FUTURE_xyz:NVDA_USDC", None) == "xyz"
    st = compute_cross_stress_v22(
        AccountMarginSnapshotV22("binance", equity_usd=1000.0, total_mm_usd=200.0),
        [CrossPositionLeg("ALT", "short", 3000.0, 200.0, hourly_funding_bleed_usd=50.0)],
    )
    assert st.funding_bleed_4h_usd == 200.0 and st.e_cross_eff_usd == 800.0
    lvl, _ = evaluate_account_stress_severity_all_venues(st)
    assert lvl in ("p0", "critical")
    return True

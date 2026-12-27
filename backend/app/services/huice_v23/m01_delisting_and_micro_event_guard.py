# module: m01_delisting_and_micro_event_guard
# huice-module: m01
"""Huice v2.3 m01: 下架三分域硬拒/12h清仓 + 毒指数熔断 + 原生撕裂 + HIP-3 双向锁 + CEX 负基差规程（纯标准库）。"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median

GLOBAL_CONTAGION_DELIST_EXCHANGES = frozenset({
    "binance", "okx", "bybit", "upbit", "bithumb", "coinbase",
})
PRE_DELIST_FORCE_EXIT_HOURS = 12.0
CORRUPT_INDEX_MEDIAN_BASIS_MAX_BP = 1500.0
NATIVE_INDEX_DIVERGENCE_BLOCK_BP = 80.0
HIP3_COLLAR_THRESHOLD_PCT = -4.85


@dataclass(frozen=True, slots=True)
class MicroEventVerdict:
    allowed: bool
    severity: str       # "ok" | "warning" | "hard"
    code: str
    detail: str
    max_leverage_cap: int | None = None
    max_hold_minutes: int | None = None
    forbid_s_tier_upgrade: bool = False


def evaluate_delisting_route_policy(
    *,
    delist_kind: str,                   # "TRUE_PERP_DELIST" | "TRUE_SPOT_DELIST" | "NOISE"
    on_route_leg: bool,
    hit_exchanges: set[str],
    hours_to_delist: float | None,
    minutes_since_notice: float,
    idx_div_bp: float,
    abs_initial_spread_bp: float,
    has_holding: bool,
) -> MicroEventVerdict:
    """合并 v2.1 P0-1 与 v2.2 §3.3：永续本腿/6大所升 hard + 存量 <=12h 强制清仓；纯现货下架永续存活放行收敛。"""
    if delist_kind == "NOISE":
        return MicroEventVerdict(True, "ok", "DELIST_NOISE_IGNORED", "非真下架噪音放行")

    norm_ex = {str(e).strip().lower() for e in hit_exchanges}
    if delist_kind == "TRUE_PERP_DELIST":
        if on_route_leg:
            if has_holding and hours_to_delist is not None and hours_to_delist <= PRE_DELIST_FORCE_EXIT_HOURS:
                return MicroEventVerdict(
                    False, "hard", "FORCE_EXIT_PRE_DELIST_12H",
                    f"持仓永续腿距停盘 {hours_to_delist:.1f}h <= 12h，无条件清仓",
                )
            return MicroEventVerdict(False, "hard", "DELIST_ROUTE_PERP_HARD_BLOCK", "本路线含将下架永续腿，升 hard 硬禁")
        if norm_ex & GLOBAL_CONTAGION_DELIST_EXCHANGES:
            return MicroEventVerdict(False, "hard", "R6_GLOBAL_CONTAGION_DELIST", "高传染大所永续下架直通全局 R6 硬拦")
        if minutes_since_notice < 240.0 or idx_div_bp >= 35.0:
            return MicroEventVerdict(False, "warning", "DELIST_OTHER_VENUE_COOLDOWN", "外所下架 240m 冷静期或指数差>=35bp", forbid_s_tier_upgrade=True)
        return MicroEventVerdict(
            True, "warning", "DELIST_OTHER_VENUE_SURV_ALLOW",
            "双存活所已过冷静期且指数差<35bp（须在 collect_soft_defects() 追记 1 项 MAJOR 并禁止晋升 S 级）",
            forbid_s_tier_upgrade=True,
        )

    if idx_div_bp < 35.0 and abs_initial_spread_bp >= 30.0:
        return MicroEventVerdict(
            True, "ok", "TRUE_SPOT_DELIST_CONVERGENCE_ALLOW",
            "纯现货下架但永续存活，跨所指数锚定，放行收敛窗口",
        )
    return MicroEventVerdict(False, "warning", "TRUE_SPOT_DELIST_WAIT_EDGE", "纯现货下架但偏离不足 30bp 或指数差超 35bp")


def evaluate_index_and_collar_guard(
    *,
    abs_basis_24h_samples_bp: list[float],
    index_src_a: int,
    index_src_b: int,
    cross_idx_div_bp: float,
    is_hip3: bool = False,
    hip3_native_premium_pct: float | None = None,
    hip3_is_rth_or_crypto: bool = False,
    hip3_cross_spread_bp: float = 0.0,
    hip3_net_fr_bp: float = 0.0,
) -> MicroEventVerdict:
    """毒指数 24h 中位 >1500bp 熔断 + index_src==0 原生撕裂过滤 + HIP-3 <= -4.85% 双向封锁。"""
    if abs_basis_24h_samples_bp and median(abs_basis_24h_samples_bp) > CORRUPT_INDEX_MEDIAN_BASIS_MAX_BP:
        return MicroEventVerdict(False, "hard", "CORRUPT_INDEX_QUARANTINE", "24h 中位基差 > 1500bp 触发毒指数熔断")
    if index_src_a == 0 and index_src_b == 0 and cross_idx_div_bp >= NATIVE_INDEX_DIVERGENCE_BLOCK_BP:
        return MicroEventVerdict(False, "hard", "NATIVE_INDEX_DIVERGENCE_BLOCK", "双原生指数撕裂 >= 80bp 硬拦")
    if is_hip3 and hip3_native_premium_pct is not None and hip3_native_premium_pct <= HIP3_COLLAR_THRESHOLD_PCT:
        if hip3_is_rth_or_crypto and hip3_cross_spread_bp >= 200.0 and hip3_net_fr_bp > 0.0:
            return MicroEventVerdict(True, "warning", "HIP3_COLLAR_STRICT_EXCEPTION", "满足 RTH+真实跨所垫>=200bp+正息例外")
        return MicroEventVerdict(False, "hard", "HIP3_COLLAR_BIDIR_BLOCK", "HIP-3 <= -4.85% 双向封锁（禁空且禁盲反多）")
    return MicroEventVerdict(True, "ok", "INDEX_AND_COLLAR_OK", "指数纯净且无撞板风险")


def evaluate_cex_neg_basis_reversal(
    *,
    basis_bp: float,
    is_paired_cross_venue: bool,
    vol_1m_usdt: float,
    requested_leverage: int,
    is_tradfi_rwa: bool,
) -> MicroEventVerdict:
    """CEX 1m 极端负基差 (<= -300/-500bp) 跨所配对反转规程（禁裸多、杠杆硬顶 <= 2x）。"""
    if basis_bp > -300.0:
        return MicroEventVerdict(False, "ok", "NEG_BASIS_BELOW_TRIGGER", "未触发反转阈值")
    if not is_paired_cross_venue:
        return MicroEventVerdict(False, "hard", "BAN_NAKED_LONG_NEG_BASIS", "严禁单腿裸多，必须跨所配对")
    if vol_1m_usdt < 500.0:
        return MicroEventVerdict(False, "hard", "NEG_BASIS_ZOMBIE_VOL", "1m 成交额 < 500U 拦截僵尸贴水")
    if requested_leverage > 2:
        return MicroEventVerdict(False, "hard", "NEG_BASIS_LEVERAGE_EXCEEDED", "杠杆超过安全红线 <=2x", max_leverage_cap=2)
    return MicroEventVerdict(
        True, "ok", "CEX_NEG_BASIS_PAIR_ALLOW",
        "放行配对反转（<=2x）", max_leverage_cap=2, max_hold_minutes=(60 if is_tradfi_rwa else 240),
    )


def run_module_selftest() -> bool:
    v1 = evaluate_delisting_route_policy(
        delist_kind="TRUE_PERP_DELIST", on_route_leg=True, hit_exchanges={"binance"},
        hours_to_delist=8.0, minutes_since_notice=20.0, idx_div_bp=12.0, abs_initial_spread_bp=50.0, has_holding=True,
    )
    assert not v1.allowed and v1.severity == "hard" and v1.code == "FORCE_EXIT_PRE_DELIST_12H"
    v2 = evaluate_delisting_route_policy(
        delist_kind="TRUE_SPOT_DELIST", on_route_leg=True, hit_exchanges={"binance"},
        hours_to_delist=48.0, minutes_since_notice=20.0, idx_div_bp=15.0, abs_initial_spread_bp=40.0, has_holding=False,
    )
    assert v2.allowed and v2.code == "TRUE_SPOT_DELIST_CONVERGENCE_ALLOW"
    v3 = evaluate_index_and_collar_guard(
        abs_basis_24h_samples_bp=[10.0, 20.0], index_src_a=0, index_src_b=1, cross_idx_div_bp=200.0,
        is_hip3=True, hip3_native_premium_pct=-4.95, hip3_is_rth_or_crypto=False,
    )
    assert not v3.allowed and v3.code == "HIP3_COLLAR_BIDIR_BLOCK"
    v4 = evaluate_cex_neg_basis_reversal(
        basis_bp=-520.0, is_paired_cross_venue=True, vol_1m_usdt=2000.0, requested_leverage=3, is_tradfi_rwa=False,
    )
    assert not v4.allowed and v4.max_leverage_cap == 2
    v5 = evaluate_delisting_route_policy(
        delist_kind="TRUE_PERP_DELIST", on_route_leg=False, hit_exchanges={"gate"},
        hours_to_delist=48.0, minutes_since_notice=300.0, idx_div_bp=10.0, abs_initial_spread_bp=40.0, has_holding=False,
    )
    assert v5.allowed and v5.forbid_s_tier_upgrade and "MAJOR" in v5.detail
    return True

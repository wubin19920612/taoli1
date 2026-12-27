"""实盘持仓保证金快照结构与 GC / 全仓双情景动态爆仓测算引擎（纯函数，零 I/O，零 ccxt）。

核心数学模型（吸收蓝图 P0-1 / P0-2）：
1. 保守全仓净值与全仓维持保证金：
   - 先剔除逐仓锁死保证金与正浮盈（isolated_margin + max(0, upnl)），不退还逐仓浮亏；
   - 将可估值非稳定币抵押/负债净额折入全仓净多空名义：
     Net = sum(N_long) - sum(N_short) + AssetNet_non_stable
2. 情景 A（价差不变，同比例涨跌 k，无奇点严格分流）：
   - E_cross_0 <= MM_cross_0 -> 已临强平 (0%)
   - Net < MM_cross_0（含完全对冲 Net≈0 与净空头）：上涨吃干缓冲，
     k_up = (E_cross_0 - Net) / (MM_cross_0 - Net) > 1 -> 抗涨 = (k_up - 1) * 100%
   - Net > MM_cross_0（重净多头敞口，真实风险在下跌）：抗涨标「净多头(防跳档)」，
     k_down = (Net - E_cross_0) / (Net - MM_cross_0)；仅当 0 < k_down < 1 输出抗跌 -(1 - k_down) * 100%
   - Net == MM_cross_0 -> 临界态返回 None，严禁除零
3. 情景 B（币价不变，价差逆向扩大 Δs，计入空腿 MM 同步膨胀 + 整户/单卡分离）：
   - Δs_liq = max(0, E_cross_0 - MM_cross_0) / (N_denom * (1 + m_short)) * 100%
   - m_short 取全仓空腿加权实盘 MMR（缺失保守兜底 0.25）
   - 整户抗扩（驱动告警）以全仓有效单边总名义作分母；单卡独立抗扩仅作抽屉参考。
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
import re

STRESS_CAVEAT_NOTE = "线性下界，未含风险限额阶梯跳档，高波动山寨币实际更紧"
CARD_ISOLATED_SPREAD_NOTE = "单卡独立抗扩（假设同户其余仓位静止，未含阶梯跳档）"
DEFAULT_SHORT_MMR_FALLBACK = 0.25

_QUOTE_SUFFIXES = ("USDT", "USDC", "USDE", "USD", "BUSD", "FDUSD", "PERP")
_EXCHANGE_PREFIXES = (
    "BINANCE_FUTURE_",
    "BINANCE_SPOT_",
    "OKX_FUTURE_",
    "OKX_SPOT_",
    "BYBIT_FUTURE_",
    "BYBIT_SPOT_",
    "GATE_FUTURE_",
    "GATE_SPOT_",
    "BITGET_FUTURE_",
    "BITGET_SPOT_",
    "HYPERLIQUID_FUTURE_",
    "HYPERLIQUID_SPOT_",
    "HL_FUTURE_",
    "HL_SPOT_",
    "ASTER_FUTURE_",
    "ASTER_SPOT_",
    "LIGHTER_FUTURE_",
    "LIGHTER_SPOT_",
    "RH_LIGHTER_FUTURE_",
    "RH-LIGHTER_FUTURE_",
)
_NUMERIC_PREFIX_RE = re.compile(r"^(1000000|100000|10000|1000|100|10|1M)([A-Z][A-Z0-9]*)$")
_EXPLICIT_K_ALIAS_MAP: dict[str, tuple[str, float]] = {
    "KPEPE": ("PEPE", 1000.0),
    "KBONK": ("BONK", 1000.0),
    "KSHIB": ("SHIB", 1000.0),
    "KFLOKI": ("FLOKI", 1000.0),
    "KLUNC": ("LUNC", 1000.0),
    "KNEIRO": ("NEIRO", 1000.0),
    "KDOGS": ("DOGS", 1000.0),
    "KSHIB2": ("SHIB2", 1000.0),
}


@dataclass(frozen=True, slots=True)
class AccountSpotHolding:
    """只读余额快照中的非稳定币净现货持仓（上限 32 条，0 新增私有请求）。"""

    coin: str
    net_qty: float
    usd_value: float
    account_mode: str = ""


@dataclass(slots=True)
class AccountMarginSnapshot:
    connection_id: str
    exchange: str
    account_label: str
    dex: str | None = None
    account_mode: str = ""
    equity_usd: float | None = None
    cross_equity_usd: float | None = None
    maintenance_margin_usd: float | None = None
    cross_mm_usd: float | None = None
    mmr_usage_pct: float | None = None
    isolated_reserve_usd: float = 0.0
    available_margin_usd: float | None = None
    non_stable_net_usd: float = 0.0
    has_unpriced_non_stable: bool = False
    has_liabilities: bool = False
    status: str = "ok"
    error_message: str = ""
    fetched_at: float = 0.0
    fetched_mono: float = 0.0
    spot_holdings: tuple[AccountSpotHolding, ...] = ()


@dataclass(slots=True)
class VenuePositionRisk:
    connection_id: str
    exchange: str
    sub_exchange: str
    raw_symbol: str
    canonical_base: str
    multiplier: float
    dex: str | None
    side: str  # "long" | "short"
    margin_mode: str  # "cross" | "isolated"
    qty: float
    entry_price: float | None = None
    mark_price: float | None = None
    notional_usd: float | None = None
    unrealized_pnl_usd: float | None = None
    leverage: float | None = None
    liq_price: float | None = None
    liq_dist_pct: float | None = None
    position_mm_usd: float | None = None
    position_mmr_pct: float | None = None
    hourly_funding_bleed_usd: float = 0.0
    account_label: str = ""
    isolated_margin_usd: float | None = None
    inst_type: str = "SWAP"
    fetched_at: float = 0.0


@dataclass(slots=True)
class CrossStressResult:
    cross_equity_usd: float
    cross_mm_usd: float
    isolated_reserve_usd: float
    long_notional_usd: float
    short_notional_usd: float
    non_stable_net_usd: float
    net_exposure_usd: float
    exposure_direction: str  # "balanced_or_short" | "net_long" | "critical_boundary" | "breached" | "empty"
    scenario_a_up_pct: float | None
    scenario_a_up_label: str
    scenario_a_down_pct: float | None
    scenario_b_account_spread_pct: float | None
    weighted_short_mmr: float
    effective_one_side_notional_usd: float
    has_unpriced_non_stable: bool = False
    has_liabilities: bool = False
    caveat_note: str = STRESS_CAVEAT_NOTE


def extract_canonical_base_and_multiplier(raw_symbol: str) -> tuple[str, float]:
    """将各所原始合约名归一化为 (canonical_base, multiplier)。

    支持：
    - Gate CrossEx：`BINANCE_FUTURE_1000PEPE_USDT`、`HYPERLIQUID_FUTURE_xyz:NVDA_USDC`
    - OKX：`1000PEPE-USDT-SWAP`、`BTC-USDT-260626`
    - Bybit/Binance/Bitget：`1000PEPEUSDT`、`1000000MOGUSDT`、`kPEPE`
    - Gate 原生：`PEPE_USDT`、`1000PEPE_USDT`
    - Hyperliquid：`xyz:NVDA`、`kPEPE`
    """
    text = (raw_symbol or "").strip()
    if not text:
        return "", 1.0
    upper = text.upper()
    for prefix in _EXCHANGE_PREFIXES:
        if upper.startswith(prefix):
            upper = upper[len(prefix):]
            break

    # Hyperliquid HIP-3 builder DEX 前缀，如 xyz:NVDA 或 xyz:NVDA_USDC
    if ":" in upper:
        _, _, upper = upper.partition(":")

    # 切分常见分隔符（- / _）
    tokens = [tok for tok in re.split(r"[-_/]", upper) if tok]
    if not tokens:
        return "", 1.0

    # 对 OKX / Gate / CrossEx 样式（首段即 base，次段为 quote/SWAP/日期）
    if len(tokens) >= 2:
        base_candidate = tokens[0]
    else:
        base_candidate = tokens[0]
        # 剥离尾部 -SWAP / _UMCBL / quote 后缀
        for suffix in ("UMCBL", "CMCBL", "DMCBL", "SWAP", "PERP"):
            if base_candidate.endswith(suffix) and len(base_candidate) > len(suffix):
                base_candidate = base_candidate[: -len(suffix)]
        for quote in _QUOTE_SUFFIXES:
            if base_candidate.endswith(quote) and len(base_candidate) > len(quote):
                base_candidate = base_candidate[: -len(quote)]
                break

    # 识别 k-prefix 别名（Hyperliquid kPEPE / kBONK 等）
    if base_candidate in _EXPLICIT_K_ALIAS_MAP:
        return _EXPLICIT_K_ALIAS_MAP[base_candidate]

    # 识别数字倍率前缀（1000PEPE / 10000SATS / 1000000BABYDOGE / 1MPEPE）
    m = _NUMERIC_PREFIX_RE.match(base_candidate)
    if m:
        raw_mult, inner = m.group(1), m.group(2)
        mult = 1_000_000.0 if raw_mult == "1M" else float(int(raw_mult))
        return inner, mult

    return base_candidate, 1.0


def compute_liq_dist_pct(side: str, mark_price: float | None, liq_price: float | None) -> float | None:
    """计算实盘标记价距强平价百分比（>0 表示未穿透，<=0 表示已穿透）。"""
    if (
        mark_price is None
        or liq_price is None
        or not isfinite(mark_price)
        or not isfinite(liq_price)
        or mark_price <= 0.0
        or liq_price <= 0.0
    ):
        return None
    if side == "long":
        return round((mark_price - liq_price) / mark_price * 100.0, 2)
    if side == "short":
        return round((liq_price - mark_price) / mark_price * 100.0, 2)
    return None


def _safe_nonneg(value: float | None) -> float:
    if value is None or not isfinite(value):
        return 0.0
    return max(0.0, float(value))


def _weighted_short_mmr(
    cross_positions: list[VenuePositionRisk],
    *,
    default_short_mmr: float = DEFAULT_SHORT_MMR_FALLBACK,
) -> float:
    """计算全仓空腿加权实盘维持保证金率小数（缺失单腿按保守兜底 default_short_mmr 加权）。"""
    total_notional = 0.0
    weighted_mm = 0.0
    for pos in cross_positions:
        if pos.side != "short":
            continue
        notional = _safe_nonneg(pos.notional_usd)
        if notional <= 0.0:
            continue
        mmr_dec: float | None = None
        if (
            pos.position_mm_usd is not None
            and isfinite(pos.position_mm_usd)
            and pos.position_mm_usd > 0.0
        ):
            mmr_dec = pos.position_mm_usd / notional
        elif (
            pos.position_mmr_pct is not None
            and isfinite(pos.position_mmr_pct)
            and pos.position_mmr_pct > 0.0
        ):
            mmr_dec = pos.position_mmr_pct / 100.0
        if mmr_dec is None or not isfinite(mmr_dec) or mmr_dec <= 0.0:
            mmr_dec = default_short_mmr
        # 合理物理区间钳制 [0, 1]
        mmr_dec = min(1.0, max(0.0, mmr_dec))
        total_notional += notional
        weighted_mm += notional * mmr_dec
    if total_notional <= 0.0:
        return default_short_mmr
    return weighted_mm / total_notional


def compute_cross_stress(
    account: AccountMarginSnapshot,
    positions: list[VenuePositionRisk],
    *,
    default_short_mmr: float = DEFAULT_SHORT_MMR_FALLBACK,
    funding_lookahead_hours: float = 4.0,
    tier_jump_mmr_mult: float = 1.5,
) -> CrossStressResult:
    """计算全仓（含 7 路 CEX/HL/GC 跨所账户）情景 A（抗涨/抗跌）与情景 B（整户抗价差扩大），含 4h 逆风扣息与跳档重估。"""
    cross_positions = [p for p in positions if p.margin_mode == "cross"]
    iso_reserve = _safe_nonneg(account.isolated_reserve_usd)
    if iso_reserve == 0.0:
        # 若调用方未在快照上预聚合逐仓剥离额，按 isolated_margin + max(0, upnl) 保守现场累加
        for pos in positions:
            if pos.margin_mode != "isolated":
                continue
            iso_margin = _safe_nonneg(pos.isolated_margin_usd)
            pos_upnl = _safe_nonneg(pos.unrealized_pnl_usd)
            iso_reserve += iso_margin + pos_upnl

    # Huice v2.3 m08：扣除 4h 逆风资金费流血（若持仓提供 hourly_funding_bleed_usd）
    funding_bleed_4h = sum(
        max(0.0, float(getattr(pos, "hourly_funding_bleed_usd", 0.0) or 0.0))
        for pos in cross_positions
    ) * max(0.0, float(funding_lookahead_hours))

    if account.cross_equity_usd is not None and isfinite(account.cross_equity_usd):
        e_cross = max(0.0, float(account.cross_equity_usd) - funding_bleed_4h)
    else:
        raw_eq = account.equity_usd if (account.equity_usd is not None and isfinite(account.equity_usd)) else 0.0
        e_cross = max(0.0, max(0.0, float(raw_eq) - iso_reserve) - funding_bleed_4h)

    if account.cross_mm_usd is not None and isfinite(account.cross_mm_usd):
        mm_cross = max(0.0, float(account.cross_mm_usd))
    else:
        mm_cross = _safe_nonneg(account.maintenance_margin_usd)

    long_notional = 0.0
    short_notional = 0.0
    for pos in cross_positions:
        notional = _safe_nonneg(pos.notional_usd)
        if pos.side == "long":
            long_notional += notional
        elif pos.side == "short":
            short_notional += notional

    non_stable_net = (
        float(account.non_stable_net_usd)
        if isfinite(account.non_stable_net_usd)
        else 0.0
    )
    net_exposure = long_notional - short_notional + non_stable_net
    short_mmr = _weighted_short_mmr(cross_positions, default_short_mmr=default_short_mmr)

    if long_notional <= 0.0 and short_notional <= 0.0:
        return CrossStressResult(
            cross_equity_usd=round(e_cross, 2),
            cross_mm_usd=round(mm_cross, 2),
            isolated_reserve_usd=round(iso_reserve, 2),
            long_notional_usd=0.0,
            short_notional_usd=0.0,
            non_stable_net_usd=round(non_stable_net, 2),
            net_exposure_usd=round(net_exposure, 2),
            exposure_direction="empty",
            scenario_a_up_pct=None,
            scenario_a_up_label="—",
            scenario_a_down_pct=None,
            scenario_b_account_spread_pct=None,
            weighted_short_mmr=round(short_mmr, 6),
            effective_one_side_notional_usd=0.0,
            has_unpriced_non_stable=account.has_unpriced_non_stable,
            has_liabilities=account.has_liabilities,
            caveat_note=STRESS_CAVEAT_NOTE,
        )

    # 有效单边总名义：优先空腿总名义与双边半和的较大者，杜绝多卡共享分母虚小
    n_denom = max(short_notional, 0.5 * (long_notional + short_notional))
    buffer_usd = max(0.0, e_cross - mm_cross)

    # 情景 B：空腿相对拉升 Δs 同时产生浮亏 + 空腿 MM 膨胀 (1 + m_short)
    scenario_b_pct: float | None = None
    if n_denom > 0.0:
        scenario_b_pct = round(buffer_usd / (n_denom * (1.0 + short_mmr)) * 100.0, 2)

    # 情景 A：无奇点严格分流
    if e_cross <= mm_cross:
        return CrossStressResult(
            cross_equity_usd=round(e_cross, 2),
            cross_mm_usd=round(mm_cross, 2),
            isolated_reserve_usd=round(iso_reserve, 2),
            long_notional_usd=round(long_notional, 2),
            short_notional_usd=round(short_notional, 2),
            non_stable_net_usd=round(non_stable_net, 2),
            net_exposure_usd=round(net_exposure, 2),
            exposure_direction="breached",
            scenario_a_up_pct=0.0,
            scenario_a_up_label="0% (已临强平)",
            scenario_a_down_pct=0.0,
            scenario_b_account_spread_pct=0.0,
            weighted_short_mmr=round(short_mmr, 6),
            effective_one_side_notional_usd=round(n_denom, 2),
            has_unpriced_non_stable=account.has_unpriced_non_stable,
            has_liabilities=account.has_liabilities,
            caveat_note=STRESS_CAVEAT_NOTE,
        )

    eps = 1e-9 * max(1.0, abs(mm_cross), abs(net_exposure))
    if abs(net_exposure - mm_cross) <= eps:
        return CrossStressResult(
            cross_equity_usd=round(e_cross, 2),
            cross_mm_usd=round(mm_cross, 2),
            isolated_reserve_usd=round(iso_reserve, 2),
            long_notional_usd=round(long_notional, 2),
            short_notional_usd=round(short_notional, 2),
            non_stable_net_usd=round(non_stable_net, 2),
            net_exposure_usd=round(net_exposure, 2),
            exposure_direction="critical_boundary",
            scenario_a_up_pct=None,
            scenario_a_up_label="临界态",
            scenario_a_down_pct=None,
            scenario_b_account_spread_pct=scenario_b_pct,
            weighted_short_mmr=round(short_mmr, 6),
            effective_one_side_notional_usd=round(n_denom, 2),
            has_unpriced_non_stable=account.has_unpriced_non_stable,
            has_liabilities=account.has_liabilities,
            caveat_note=STRESS_CAVEAT_NOTE,
        )

    if net_exposure < mm_cross:
        k_up_raw = (e_cross - net_exposure) / (mm_cross - net_exposure)
        # Huice v2.3 m08：k_up > 1.5 时按跳档 MMR 倍数重估，消除 Net≈0 线性 +1,900% 假安全幻觉
        if k_up_raw > 1.5 and tier_jump_mmr_mult > 1.0 and (mm_cross * tier_jump_mmr_mult - net_exposure) > 1e-6:
            k_up = min(k_up_raw, (e_cross - net_exposure) / (mm_cross * tier_jump_mmr_mult - net_exposure))
        else:
            k_up = k_up_raw
        up_pct = round(max(0.0, (k_up - 1.0) * 100.0), 2)
        return CrossStressResult(
            cross_equity_usd=round(e_cross, 2),
            cross_mm_usd=round(mm_cross, 2),
            isolated_reserve_usd=round(iso_reserve, 2),
            long_notional_usd=round(long_notional, 2),
            short_notional_usd=round(short_notional, 2),
            non_stable_net_usd=round(non_stable_net, 2),
            net_exposure_usd=round(net_exposure, 2),
            exposure_direction="balanced_or_short",
            scenario_a_up_pct=up_pct,
            scenario_a_up_label=f"+{up_pct:.0f}%" if up_pct >= 100.0 else f"+{up_pct:.1f}%",
            scenario_a_down_pct=None,
            scenario_b_account_spread_pct=scenario_b_pct,
            weighted_short_mmr=round(short_mmr, 6),
            effective_one_side_notional_usd=round(n_denom, 2),
            has_unpriced_non_stable=account.has_unpriced_non_stable,
            has_liabilities=account.has_liabilities,
            caveat_note=STRESS_CAVEAT_NOTE,
        )

    # net_exposure > mm_cross: 重净多头敞口，真实风险在下跌
    k_down = (net_exposure - e_cross) / (net_exposure - mm_cross)
    down_pct: float | None = None
    if 0.0 < k_down < 1.0:
        down_pct = round(-(1.0 - k_down) * 100.0, 2)
    return CrossStressResult(
        cross_equity_usd=round(e_cross, 2),
        cross_mm_usd=round(mm_cross, 2),
        isolated_reserve_usd=round(iso_reserve, 2),
        long_notional_usd=round(long_notional, 2),
        short_notional_usd=round(short_notional, 2),
        non_stable_net_usd=round(non_stable_net, 2),
        net_exposure_usd=round(net_exposure, 2),
        exposure_direction="net_long",
        scenario_a_up_pct=None,
        scenario_a_up_label="净多头(防跳档)",
        scenario_a_down_pct=down_pct,
        scenario_b_account_spread_pct=scenario_b_pct,
        weighted_short_mmr=round(short_mmr, 6),
        effective_one_side_notional_usd=round(n_denom, 2),
        has_unpriced_non_stable=account.has_unpriced_non_stable,
        has_liabilities=account.has_liabilities,
        caveat_note=STRESS_CAVEAT_NOTE,
    )


def compute_card_isolated_spread_limit(
    stress: CrossStressResult | None,
    card_notional_usd: float | None,
    *,
    card_short_mmr: float | None = None,
) -> float | None:
    """单卡独立抗价差扩大参考值（显式假设同户其余仓位静止，仅供抽屉参考不驱动告警）。"""
    if stress is None or card_notional_usd is None or not isfinite(card_notional_usd) or card_notional_usd <= 0.0:
        return None
    buffer_usd = max(0.0, stress.cross_equity_usd - stress.cross_mm_usd)
    mmr = (
        min(1.0, max(0.0, float(card_short_mmr)))
        if (card_short_mmr is not None and isfinite(card_short_mmr) and float(card_short_mmr) > 0.0)
        else stress.weighted_short_mmr
    )
    return round(buffer_usd / (float(card_notional_usd) * (1.0 + mmr)) * 100.0, 2)

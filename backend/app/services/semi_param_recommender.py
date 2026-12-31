"""半自动研判台策略自适应 Astro 参数推荐引擎（防追低成本线下单、负基差强保 open > close、禁 both 双建）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import floor, isfinite
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.exchange_open_gate import RouteMaxLeverage
    from app.services.triage_equilibrium import EquilibriumAnalysis

from app.models.astro import AstroFuturesCardType
from app.models.market import MarketType
from app.models.market_identity import utc
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AstroCardSettings
from app.services.astro_planner import (
    _base_name,
    _fr_regression_value,
    _future_pair_bases,
    _hyperliquid_dex,
    _requires_fr,
    find_unsupported_astro_cex_non_usdt_perp_blockers,
)
from app.services.astro_thresholds import compact_decimal
from app.services.exchange_open_gate import check_cached_route_delist_block
from app.services.funding_edge import current_cycle_funding_edge_pct, next_cycle_funding_edge_pct
from app.services.instrument_spreads import classify_scale_factor, is_price_scale_anomaly
from app.services.huice_v23.m06_astro_card_tranche_and_sdk_guard import (
    build_sdk_safe_card_payload,
    resolve_effective_crossex_leverage,
)
from app.services.market_labels import astro_exchange_id, astro_pair_route_variants

MAX_RECOMMENDED_LEVERAGE: int = 2
MAX_STEP_OPEN_LEVELS: int = 3
DEFAULT_TRANCHE_T2_WEIGHTS: tuple[float, ...] = (0.35, 0.65)
from app.services.orderbook_validator import NotionalLadderResult
from app.services.pair_validation import format_manual_card_blockers
from app.services.semi_signal_engine import BaselineStats


@dataclass(frozen=True)
class RecommendedAstroParams:
    strategy_type: str
    strategy_intent: str  # SPREAD_REVERSION | REVERSE_FUNDING_CAPTURE
    pair_type: str  # FF | SF | FR
    pair_name: str
    card_variant: str  # non_gc | gc（严禁 both）
    available_variants: tuple[str, ...]
    open_spread_pct: float
    close_spread_pct: float
    disable_close: bool
    max_trade_usdt: float
    min_notional: float
    max_notional: float
    leverage: int
    rationale: tuple[str, ...]
    warnings: tuple[str, ...]
    regression_value: str = "1"
    can_create_paused: bool = True
    global_defaults: dict[str, Any] = field(default_factory=dict)
    equilibrium_open_pct: float | None = None
    equilibrium_close_pct: float | None = None
    trigger_mode: str | None = None
    step_close: tuple[dict[str, Any], ...] = ()
    tranche_weights: tuple[float, ...] = DEFAULT_TRANCHE_T2_WEIGHTS

    def to_dict(self) -> dict[str, Any]:
        lev_int = max(1, int(self.leverage))
        sdk_safe = build_sdk_safe_card_payload(
            leverage_int=lev_int,
            max_trade_usdt=max(1.0, float(self.max_trade_usdt)),
            open_position_pct=float(self.open_spread_pct),
            close_position_pct=float(self.close_spread_pct),
            step_open_gap_pct=0.50,
            tranche_weights=self.tranche_weights,
        )
        return {
            "strategy_type": self.strategy_type,
            "strategy_intent": self.strategy_intent,
            "trigger_mode": self.trigger_mode,
            "pair_type": self.pair_type,
            "pair_name": self.pair_name,
            "card_variant": self.card_variant,
            "available_variants": list(self.available_variants),
            "open_spread_pct": round(self.open_spread_pct, 4),
            "close_spread_pct": round(self.close_spread_pct, 4),
            "disable_close": self.disable_close,
            "max_trade_usdt": self.max_trade_usdt,
            "min_notional": self.min_notional,
            "max_notional": self.max_notional,
            "leverage": lev_int,
            "stepClose": [],
            "stepOpen": sdk_safe["stepOpen"],
            "tranche_weights": list(self.tranche_weights),
            "regression_value": self.regression_value,
            "can_create_paused": self.can_create_paused,
            "rationale": list(self.rationale),
            "warnings": list(self.warnings),
            "global_defaults": dict(self.global_defaults),
            "equilibrium_open_pct": round(self.equilibrium_open_pct, 4) if self.equilibrium_open_pct is not None else None,
            "equilibrium_close_pct": round(self.equilibrium_close_pct, 4) if self.equilibrium_close_pct is not None else None,
        }


def _select_single_variant(
    opportunity: Opportunity,
    *,
    preferred: str,
    hl_gc_supported: bool,
) -> tuple[str, tuple[str, ...]]:
    """根据当前交易所路线返回可用单一变体（绝不返回 both），100% 复用 astro_pair_route_variants。"""
    probe_pair = {
        "buyEx": astro_exchange_id(
            opportunity.buy_exchange, opportunity.buy_market_type, opportunity.buy_raw_symbol, opportunity.symbol
        ),
        "sellEx": astro_exchange_id(
            opportunity.sell_exchange, opportunity.sell_market_type, opportunity.sell_raw_symbol, opportunity.symbol
        ),
    }
    variants: list[str] = []
    for candidate in ("non_gc", "gc"):
        routes = astro_pair_route_variants(
            probe_pair, candidate, hl_gc_supported=hl_gc_supported  # type: ignore[arg-type]
        )
        if routes:
            variants.append(candidate)
    if not variants:
        return "non_gc", ()
    pref = preferred if preferred in ("non_gc", "gc") else "non_gc"
    chosen = pref if pref in variants else variants[0]
    return chosen, tuple(variants)


def _select_reference_vwap_open(
    ladder: NotionalLadderResult | None,
    *,
    live_spread: float,
    target_notional_usdt: float,
) -> tuple[float, float | None, str]:
    """从 depth20 阶梯中仅选用已填满（fully_filled）且匹配实际仓位档位的 VWAP；全部未填满时回退同快照顶档。"""
    if ladder is None or not ladder.ok or not ladder.tiers:
        return live_spread, None, "live_spread"
    filled_tiers = [
        t
        for t in ladder.tiers
        if t.fully_filled and t.executable_open_pct is not None and isfinite(t.executable_open_pct)
    ]
    if filled_tiers:
        desired = min(500.0, max(10.0, float(target_notional_usdt)))
        under_cap = [t for t in filled_tiers if t.notional_usdt <= 500.0 + 1e-6]
        pool = under_cap if under_cap else filled_tiers
        ref = min(pool, key=lambda t: (abs(t.notional_usdt - desired), t.notional_usdt))
        return float(ref.executable_open_pct), float(ref.notional_usdt), "filled_tier"
    if ladder.top_open_pct is not None and isfinite(ladder.top_open_pct):
        return float(ladder.top_open_pct), None, "top_of_book"
    return live_spread, None, "live_spread"


def _anchor_carry_close_spread(
    *,
    open_pct: float,
    equilibrium: EquilibriumAnalysis | None,
    baseline: BaselineStats | None,
    close_floor_pct: float,
) -> tuple[float, str]:
    """为禁清仓的吃息模式推导不误导的清仓线占位值：open<0 用最小步长，open>=0 优先锚定历史回归位。"""
    min_step = 0.05
    if open_pct < 0:
        return round(open_pct - min_step, 4), f"最小步长 {min_step:.2f}% 占位"

    eq_valid = equilibrium is not None and equilibrium.status in {"ok", "degraded"}
    candidates: list[tuple[float | None, str]] = [
        (
            equilibrium.expected_exit_pct if eq_valid and equilibrium is not None else None,
            "平衡点历史回归位",
        ),
        (
            equilibrium.reversion_anchor_open_pct if eq_valid and equilibrium is not None else None,
            "平衡点历史回归锚",
        ),
        (
            baseline.p50 if baseline is not None else None,
            "24h 中位数 P50",
        ),
        (
            max(0.0, float(close_floor_pct)) if isfinite(close_floor_pct) else 0.0,
            "归零回归参考位",
        ),
    ]
    for candidate, label in candidates:
        if candidate is None or not isfinite(candidate):
            continue
        rounded = round(float(candidate), 4)
        if rounded < open_pct - 1e-6:
            return rounded, label
    return round(open_pct - min_step, 4), f"最小步长 {min_step:.2f}% 占位"


def _anchor_confluence_close_spread(
    *,
    open_pct: float,
    exit_book_width_pct: float,
    unbiased_p10_pct: float | None,
    unbiased_p25_pct: float | None,
    history_unbiased: bool,
) -> tuple[float, str, bool]:
    """双正共振清仓占位：仅在无偏历史可用时锚定 P10~P25 + 平仓宽，左截断时绝不盲目回落 0.00% 误导归零预期。"""
    min_step = 0.05
    if open_pct < 0:
        return round(open_pct - min_step, 4), f"最小步长 {min_step:.2f}% 占位", False
    width = max(0.0, float(exit_book_width_pct)) if isfinite(exit_book_width_pct) else 0.0
    if history_unbiased:
        p10 = float(unbiased_p10_pct) if (unbiased_p10_pct is not None and isfinite(unbiased_p10_pct)) else None
        p25 = float(unbiased_p25_pct) if (unbiased_p25_pct is not None and isfinite(unbiased_p25_pct)) else None
        candidates: list[tuple[float, str]] = []
        if p10 is not None and p25 is not None:
            candidates.append(((p10 + p25) * 0.5 + width, "无偏历史 P10~P25 中值 + 平仓宽"))
            candidates.append((p10 + width, "无偏历史 P10 + 平仓宽"))
        elif p25 is not None:
            candidates.append((p25 + width, "无偏历史 P25 + 平仓宽"))
        elif p10 is not None:
            candidates.append((p10 + width, "无偏历史 P10 + 平仓宽"))
        for candidate, label in candidates:
            rounded = round(candidate, 4)
            if rounded < open_pct - 1e-6:
                return rounded, label, True
    return round(open_pct - min_step, 4), "仅吃息占位（不设归零预期，满足 open > close 契约）", False


def recommend_astro_params(
    opportunity: Opportunity,
    *,
    strategy_type: str = "SPREAD_REVERSION",
    card_settings: AstroCardSettings | None = None,
    baseline: BaselineStats | None = None,
    ladder: NotionalLadderResult | None = None,
    hl_gc_supported: bool = True,
    min_net_edge_pct: float = 0.15,
    max_leverage_limit: int = 10,
    equilibrium: EquilibriumAnalysis | None = None,
    trigger_mode: str | None = None,
    unbiased_p10_pct: float | None = None,
    unbiased_p25_pct: float | None = None,
    history_unbiased: bool = False,
    route_max_leverage: RouteMaxLeverage | None = None,
    validation_mode: str = "shadow",
    gc_tier1_leverage: int | None = None,
    gc_effective_leverage: int | None = None,
    open_gate_index: Any = None,
    astro_card_gate_monitor: Any = None,
    delist_block_reason: str | None = None,
    now: datetime | None = None,
) -> RecommendedAstroParams:
    """结合策略类型、实时多档深度、24h 基线与资费方向计算安全合理的 Astro 起步推荐参数。"""
    settings = card_settings or AstroCardSettings()
    rationale: list[str] = []
    warnings: list[str] = []

    # 1) 确定卡类型、卡名、倍率基准与建卡资格（FR 比率卡 / FF / SF；显式阻断反向 SF 与缺失倍率）
    can_create_paused = True
    regression_value = "1"
    if opportunity.type == OpportunityType.SF:
        pair_type = "SF"
        pair_name = _base_name(opportunity.symbol)
        if opportunity.buy_market_type == MarketType.FUTURE and opportunity.sell_market_type == MarketType.SPOT:
            can_create_paused = False
            warnings.append("反向 SF（买合约卖现货）暂不支持半自动建暂停卡，需具备现货底仓并在 Astro 原生确认 FS 方向")
    else:
        default_ft: AstroFuturesCardType = settings.futures_card_type
        ref_dec = _fr_regression_value(opportunity)
        if ref_dec is None:
            can_create_paused = False
            warnings.append("双腿合约价格倍率缺失或无效，已阻断半自动建卡防错价")
        else:
            regression_value = compact_decimal(ref_dec)
        use_fr = _requires_fr(opportunity) or default_ft == "FR"
        bases = _future_pair_bases(opportunity)
        if use_fr and bases is not None:
            pair_type = "FR"
            pair_name = f"{bases[0]}-{bases[1]}"
            if ref_dec is not None and ref_dec != 1:
                rationale.append(f"跨倍率合约对已自动锁定 FR regressionValue={regression_value}")
        else:
            pair_type = "FF"
            pair_name = _base_name(opportunity.symbol)

    if opportunity.identity_enforced and (
        opportunity.validation is None
        or not opportunity.validation.capabilities.manual_card
        or utc(opportunity.validation.expires_at) <= datetime.now(UTC)
    ):
        can_create_paused = False
        warnings.append(
            format_manual_card_blockers(
                opportunity.validation,
                mode=validation_mode,
            )
        )
    # #T055: 归一化价格比 >= 2.0× 量级/面值异常硬禁生成暂停卡推荐
    scale_bad, scale_ratio = is_price_scale_anomaly(
        opportunity.buy_bid,
        opportunity.buy_ask,
        opportunity.sell_bid,
        opportunity.sell_ask,
    )
    if scale_bad and scale_ratio is not None:
        can_create_paused = False
        b_mid = (opportunity.buy_bid + opportunity.buy_ask) * 0.5
        s_mid = (opportunity.sell_bid + opportunity.sell_ask) * 0.5
        _, diag = classify_scale_factor(scale_ratio, direction="low" if b_mid < s_mid else "high")
        warnings.append(f"双腿归一化价格差 {scale_ratio:.2f}×（{diag}），已阻断半自动建暂停卡防错仓")

    # #T071: 阻断 Astro 暂不支持的 CEX USDC / *PERP 死卡与 72h 合约退市保护窗
    cex_perp_blockers = find_unsupported_astro_cex_non_usdt_perp_blockers(
        buy_exchange=opportunity.buy_exchange,
        buy_market_type=opportunity.buy_market_type,
        buy_raw_symbol=opportunity.buy_raw_symbol,
        sell_exchange=opportunity.sell_exchange,
        sell_market_type=opportunity.sell_market_type,
        sell_raw_symbol=opportunity.sell_raw_symbol,
    )
    if cex_perp_blockers:
        can_create_paused = False
        warnings.extend(cex_perp_blockers)

    effective_delist_reason = delist_block_reason
    if not effective_delist_reason and (open_gate_index is not None or astro_card_gate_monitor is not None):
        delist_blocked, delist_reason = check_cached_route_delist_block(
            buy_exchange=opportunity.buy_exchange,
            buy_market_type=opportunity.buy_market_type,
            buy_raw_symbol=opportunity.buy_raw_symbol,
            sell_exchange=opportunity.sell_exchange,
            sell_market_type=opportunity.sell_market_type,
            sell_raw_symbol=opportunity.sell_raw_symbol,
            symbol=opportunity.symbol,
            buy_dex=opportunity.buy_dex or _hyperliquid_dex(opportunity.buy_raw_symbol),
            sell_dex=opportunity.sell_dex or _hyperliquid_dex(opportunity.sell_raw_symbol),
            open_gate_index=open_gate_index,
            astro_card_gate_monitor=astro_card_gate_monitor,
            now=now,
        )
        if delist_blocked and delist_reason:
            effective_delist_reason = delist_reason
    if effective_delist_reason:
        can_create_paused = False
        warnings.append(f"合约临近下架/交割，已阻断建卡：{effective_delist_reason}")

    # 2) 单一执行路线变体（禁止 both）
    pref_variant = settings.card_variant if settings.card_variant in ("non_gc", "gc") else "non_gc"
    chosen_variant, available_variants = _select_single_variant(
        opportunity,
        preferred=pref_variant,
        hl_gc_supported=hl_gc_supported,
    )
    if not available_variants:
        can_create_paused = False
        warnings.append("当前交易所组合在 Astro 中暂无可用映射路线")

    # 3) 先预估全局配置与盘口容量上限，再按实际仓位档位提取双边手续费、实时可执行价差与逆风资费补偿
    semi_max_trade_cap = 1000.0
    raw_g_mt = float(settings.max_trade_usdt) if isfinite(settings.max_trade_usdt) else 100.0
    raw_g_mx = float(settings.max_notional) if isfinite(settings.max_notional) else 20.0
    raw_g_mn = float(settings.min_notional) if isfinite(settings.min_notional) else 10.0
    # 归一化全局快照：避免历史旧标签填反或 min_notional=0 导致一键套用全局配置触发 422
    g_mt = max(10.0, raw_g_mt)
    g_mx = min(g_mt, max(10.0, raw_g_mx))
    g_mn = min(g_mx, max(5.0, raw_g_mn if raw_g_mn > 0 else 10.0))
    base_cap = min(g_mt, semi_max_trade_cap)

    if ladder is not None and ladder.ok:
        if strategy_type == "FUNDING_CARRY":
            est_anchor = max(float(ladder.max_positive_edge_usdt or 0.0), float(ladder.min_depth_usdt or 0.0) * 0.5)
            est_depth_cap = max(10.0, floor(est_anchor / 10.0) * 10.0) if est_anchor > 0 else min(base_cap, 100.0)
        else:
            est_pos = float(ladder.max_positive_edge_usdt or 0.0)
            est_depth_cap = max(10.0, floor(est_pos / 10.0) * 10.0) if est_pos > 0 else min(base_cap, 100.0)
        est_trade_usdt = max(10.0, min(base_cap, est_depth_cap))
    else:
        est_trade_usdt = max(10.0, min(base_cap, 200.0))

    fees_pct = max(0.0, opportunity.open_spread_pct - opportunity.fee_adjusted_open_pct)
    live_spread = opportunity.open_spread_pct if isfinite(opportunity.open_spread_pct) else 0.0
    vwap_open, ref_tier_notional, vwap_source = _select_reference_vwap_open(
        ladder,
        live_spread=live_spread,
        target_notional_usdt=est_trade_usdt,
    )
    if ladder is not None and ladder.ok and ladder.tiers:
        tier_500 = min(ladder.tiers, key=lambda t: abs(t.notional_usdt - 500.0))
        if vwap_source == "top_of_book":
            rationale.append(f"盘口未填满最小深度档，开仓参考已回退实时顶档价差（{vwap_open:+.2f}%）")
            warnings.append("当前盘口较浅（未填满最小深度档），请结合单笔拆单额留意实盘吃单滑点")
        elif vwap_source == "filled_tier" and ref_tier_notional is not None and not tier_500.fully_filled:
            rationale.append(
                f"500U 档深度未填满，已改按已填满 {ref_tier_notional:.0f}U 档 VWAP（{vwap_open:+.2f}%）推导开仓线"
            )

    funding_cycle = next_cycle_funding_edge_pct(opportunity)
    if funding_cycle is None:
        funding_cycle = current_cycle_funding_edge_pct(opportunity)
    unfavorable_funding = abs(funding_cycle) if (funding_cycle is not None and funding_cycle < 0) else 0.0

    # 4) 按策略推导开/清仓线与 disableClose
    strategy_intent = "SPREAD_REVERSION"
    eq_open_out: float | None = None
    eq_close_out: float | None = None
    if equilibrium is not None and equilibrium.status in {"ok", "degraded"}:
        if isfinite(equilibrium.recommended_open_pct):
            eq_open_out = round(equilibrium.recommended_open_pct, 4)
        if isfinite(equilibrium.expected_exit_pct):
            eq_close_out = round(equilibrium.expected_exit_pct, 4)
        if equilibrium.block_card_creation:
            can_create_paused = False
            warnings.append("平衡点引擎判定保本线或目标开仓价差超出合理上限（>30%），已阻断半自动建暂停卡")

    norm_trigger_mode = str(trigger_mode or "").strip().upper() or None
    is_confluence = norm_trigger_mode == "BASIS_FUNDING_CONFLUENCE"
    is_interval_accel = norm_trigger_mode == "INTERVAL_ACCEL_ARB"
    is_interval_revert = norm_trigger_mode == "INTERVAL_REVERT_ARB"

    if strategy_type == "FUNDING_CARRY" and not is_interval_revert:
        strategy_intent = "REVERSE_FUNDING_CAPTURE"
        # 顶档/适配档为正价差时，留 0.03% 吃单余量但不把正价差压成倒挂负值；仅真实倒挂负基差保留负开仓线
        open_pct = round(max(0.0, vwap_open - 0.03), 4) if vwap_open >= 0 else round(vwap_open - 0.03, 4)
        disable_close = True
        if is_interval_accel:
            # 周期加速（INTERVAL_ACCEL_ARB）：综合当前基差与 4h 切换净息，无条件 BE 托底 + 严防追高 + 2x 杠杆上限
            if (
                equilibrium is not None
                and equilibrium.status in {"ok", "degraded"}
                and isfinite(equilibrium.breakeven_open_pct)
            ):
                be_floor = round(equilibrium.breakeven_open_pct + max(0.05, min_net_edge_pct), 4)
                if open_pct < -0.20:
                    open_pct = round(max(-0.20, be_floor if be_floor <= 0.50 else -0.20), 4)
                    warnings.append("周期加速严禁深负基差追高（<-0.20%），已将开仓线抬升至防追高底线")
                elif open_pct < be_floor and live_spread < be_floor:
                    open_pct = max(open_pct, round(equilibrium.breakeven_open_pct, 4))
                    rationale.append(
                        f"周期加速开仓线已参考无条件保本底线（BE {equilibrium.breakeven_open_pct:+.2f}%）防追高吃瘪"
                    )
            elif open_pct < -0.20:
                open_pct = -0.20
                warnings.append("周期加速严禁在倒挂基差 <-0.20% 追高裸吃息，已限制开仓底线")
            close_pct, close_source = _anchor_carry_close_spread(
                open_pct=open_pct,
                equilibrium=equilibrium,
                baseline=baseline,
                close_floor_pct=settings.close_position_floor_pct,
            )
            if close_pct >= open_pct:
                close_pct = round(open_pct - 0.05, 4)
                close_source = "最小步长 0.05% 占位"
            rationale.append(
                f"周期加速模式（INTERVAL_ACCEL_ARB）：默认锁定禁止自动清仓（disableClose=True），清仓线 {close_pct:+.2f}% 为占位参考（{close_source}）；严防追高，建议结合 4h 切换后净息择机手动平仓"
            )
            warnings.append("周期加速行情波动剧烈：请严防追高并关注对手腿是否同步切入 1h，默认上限 2x 杠杆")
        elif is_confluence:
            eq_width = (
                float(equilibrium.exit_book_width_pct)
                if (
                    equilibrium is not None
                    and equilibrium.status in {"ok", "degraded"}
                    and isfinite(equilibrium.exit_book_width_pct)
                    and equilibrium.exit_book_width_pct >= 0
                )
                else max(0.0, float(opportunity.close_spread_pct) - float(opportunity.open_spread_pct))
            )
            close_pct, close_source, used_unbiased_band = _anchor_confluence_close_spread(
                open_pct=open_pct,
                exit_book_width_pct=eq_width,
                unbiased_p10_pct=unbiased_p10_pct,
                unbiased_p25_pct=unbiased_p25_pct,
                history_unbiased=history_unbiased,
            )
            if close_pct >= open_pct:
                close_pct = round(open_pct - 0.05, 4)
                close_source = "仅吃息占位（不设归零预期，满足 open > close 契约）"
                used_unbiased_band = False
            rationale.append(
                f"双正共振模式（正基差垫底 + 顺风吃息）：默认锁定禁止自动清仓（disableClose=True），不假设价差归零；清仓线 {close_pct:+.2f}% 仅作占位（{close_source}），可按「持续吃息」或「波段收敛至历史低位」双路径手动择机平仓"
            )
            if not used_unbiased_band:
                rationale.append("当前 24h 历史受左截断影响或未低于开仓位，已严禁回退 0.00% 诱导归零预期，仅按吃息占位保留 Astro open > close 契约")
        else:
            close_pct, close_source = _anchor_carry_close_spread(
                open_pct=open_pct,
                equilibrium=equilibrium,
                baseline=baseline,
                close_floor_pct=settings.close_position_floor_pct,
            )
            if close_pct >= open_pct:
                close_pct = round(open_pct - 0.05, 4)
                close_source = "最小步长 0.05% 占位"
            if open_pct < 0:
                rationale.append(
                    f"负基差吃息模式：已强锁禁止自动清仓（disableClose=True）；清仓线 {close_pct:+.2f}% 仅作占位值（{close_source}，满足 Astro open > close 契约，不触发自动平仓）"
                )
                warnings.append("开仓条件为负值：手动开启后价差倒挂也可能立即开仓，且已锁定禁止自动清仓")
            else:
                rationale.append(
                    f"资费套利模式：默认锁定禁止自动清仓（disableClose=True）；清仓线 {close_pct:+.2f}% 为占位参考（{close_source}，不触发自动平仓），待吃满目标资费周期后再手动设清仓线退出"
                )
            if equilibrium is not None and equilibrium.status in {"ok", "degraded"}:
                if (equilibrium.current_rr is None or equilibrium.current_rr < 1.0) or equilibrium.current_reward_pct <= 0:
                    warnings.append(
                        "平衡点引擎警示：当前资费套利预期盈亏比 < 1.0 或呈负期望，且本模式无自动退出机制，一旦资费翻转将持续流血"
                    )
    else:
        # SPREAD_REVERSION / EVENT_DRIVEN / INTERVAL_REVERT_ARB 价差回归（绝不落入单期吃息负开仓分支）
        if is_interval_revert:
            rationale.append("周期恢复模式（INTERVAL_REVERT_ARB）：已走价差回归清仓锚路径，默认 2x 杠杆上限防残余波动")
        use_eq_exit = (
            equilibrium is not None
            and equilibrium.status in {"ok", "degraded"}
            and isfinite(equilibrium.expected_exit_pct)
            and isfinite(equilibrium.breakeven_open_pct)
        )
        if use_eq_exit and equilibrium is not None:
            # P0-5 同源统一：推荐器清仓线严格等于平衡点引擎预期退出线 S_exit* = A + W_exit
            close_pct = round(equilibrium.expected_exit_pct, 4)
            rationale.append(
                f"清仓线与平衡点引擎同源统一为 {close_pct:.2f}%（回归锚 {equilibrium.reversion_anchor_open_pct:.2f}% + 历史平仓宽 {equilibrium.exit_book_width_pct:.2f}%）"
            )
        else:
            base_close = settings.close_position_floor_pct + unfavorable_funding * settings.unfavorable_funding_weight
            if baseline is not None and baseline.p50 is not None and isfinite(baseline.p50):
                base_close = max(base_close, baseline.p50 + 0.05)
                rationale.append(f"清仓线参考 24h 中位数 {baseline.p50:.2f}% + 0.05% 回归留余")
            else:
                rationale.append(f"清仓线按归零底线 + 逆风资费补偿设为 {base_close:.2f}%")
            close_pct = round(base_close, 4)

        # 防追低烂价差：开仓线不得低于「清仓线 + 双边手续费 + 最小净利门槛」
        profitable_floor = close_pct + fees_pct + max(0.05, min_net_edge_pct)
        if use_eq_exit and equilibrium is not None:
            # P1-1 无条件保本底线护栏（即使 UNATTRACTIVE 也绝不放出低于终值资费保本线的自杀开仓线）
            eq_floor = equilibrium.breakeven_open_pct + max(0.05, min_net_edge_pct)
            if eq_floor > profitable_floor:
                profitable_floor = eq_floor
                rationale.append(
                    f"开仓底线已计入预计持仓 {equilibrium.expected_hold_minutes:.0f}m 终值资费保本线（{equilibrium.breakeven_open_pct:.2f}%）"
                )
            if equilibrium.action_zone == "UNATTRACTIVE":
                warnings.append(
                    f"平衡点引擎判为不划算（UNATTRACTIVE，保本线 {equilibrium.breakeven_open_pct:.2f}%）；默认开仓线已强抬至保本底线之上防止逆风割肉"
                )

        candidate_open = vwap_open - 0.05
        if (
            use_eq_exit
            and equilibrium is not None
            and equilibrium.history_reliable
            and equilibrium.action_zone in {"ENTER_NOW", "WAIT_FOR_EQUILIBRIUM"}
            and isfinite(equilibrium.recommended_open_pct)
        ):
            target_open = max(profitable_floor, equilibrium.recommended_open_pct)
            open_pct = round(target_open, 4)
            rationale.append(
                f"开仓线按目标 R:R={equilibrium.target_rr:.1f}x 平衡点设为 {open_pct:.2f}%（实时价差 {live_spread:.2f}%）"
            )
            if open_pct > live_spread:
                warnings.append("推荐平衡开仓位高于当前实时价差，建卡并开启后将挂单等待价差走阔")
            else:
                warnings.append("按当前实时价差，后续一旦手动开启该卡将立即满足开仓条件")
        elif candidate_open < profitable_floor:
            open_pct = round(profitable_floor, 4)
            rationale.append(
                f"实时盘口已回落（{vwap_open:.2f}%），开仓线守住成本+净利底线 {open_pct:.2f}% 不追低"
            )
            if open_pct > live_spread:
                warnings.append("行情已回落至成本底线下方，建卡并开启后将挂单等待二次脉冲")
        else:
            open_pct = round(candidate_open, 4)
            vwap_label = (
                f"{ref_tier_notional:.0f}U 实时 VWAP"
                if ref_tier_notional is not None
                else ("实时顶档价差" if vwap_source == "top_of_book" else "实时价差")
            )
            rationale.append(f"开仓线按 {vwap_label}({vwap_open:.2f}%) 留 0.05% 吃单余量设为 {open_pct:.2f}%")
            if open_pct <= live_spread:
                warnings.append("按当前实时价差，后续一旦手动开启该卡将立即满足开仓条件")

        if close_pct >= open_pct:
            close_pct = round(open_pct - max(0.10, settings.close_position_buffer_pct), 4)
        disable_close = open_pct < 0
        if disable_close:
            strategy_intent = "REVERSE_FUNDING_CAPTURE"
            warnings.append("开仓条件为负值，已自动锁定 disableClose=True")

    # 5) Astro 真实语义金额与杠杆保守自适应（Huice v2.3 m06：双级正整数 int 杠杆钳位 + 上限 2x）
    # 严格自顶向下单调钳位，100% 保证 0 < min_notional <= max_notional <= max_trade_usdt
    semi_conservative_lev_cap = MAX_RECOMMENDED_LEVERAGE
    lev_ceiling = max(1, int(max_leverage_limit))
    ex_cap = route_max_leverage.effective_max_leverage if route_max_leverage is not None else None
    raw_global_leverage = max(1, min(int(settings.leverage), lev_ceiling))
    global_leverage = max(1, min(raw_global_leverage, ex_cap)) if ex_cap is not None else raw_global_leverage
    native_cap = min(lev_ceiling, ex_cap) if ex_cap is not None else lev_ceiling
    leverage, _ = resolve_effective_crossex_leverage(
        target_eff_leverage=float(min(global_leverage, semi_conservative_lev_cap)),
        max_trade_usdt=float(settings.max_trade_usdt),
        native_max_leverage=native_cap,
        gc_tier1_leverage=gc_tier1_leverage,
        gc_effective_leverage=gc_effective_leverage,
    )
    if ex_cap is not None and route_max_leverage is not None and raw_global_leverage > global_leverage:
        ex_clamp_msg = route_max_leverage.format_clamp_warning(raw_global_leverage, global_leverage)
        rationale.append(ex_clamp_msg)
        warnings.append(ex_clamp_msg)
    if global_leverage > leverage:
        cap_hint = f"，交易所上限 {ex_cap}x" if ex_cap is not None else ""
        rationale.append(f"半自动默认杠杆已从全局 {global_leverage}x 保守收紧至 {leverage}x（可按需手动调高{cap_hint}）")
    if is_confluence:
        rationale.append("中线跨所吃息持仓（4h~24h）默认上限 2x 杠杆，请重点关注双所隔离保证金水位防单边急拉强平/ADL")
    elif is_interval_accel or is_interval_revert:
        rationale.append("周期切换窗口默认收紧至 2x 杠杆上限，防范切频前后插针强平风险")

    is_carry_mode = (
        (strategy_type == "FUNDING_CARRY" and not is_interval_revert)
        or strategy_intent == "REVERSE_FUNDING_CAPTURE"
        or open_pct < 0
    )
    has_depth = False
    cap_anchor = 0.0
    if ladder is not None and ladder.ok:
        if is_carry_mode:
            # 负基差/吃息模式下 max_positive_edge_usdt 可为 0，改用双腿深度一半作容量锚，避免误判盘口未就绪
            min_depth = float(ladder.min_depth_usdt or 0.0)
            cap_anchor = max(float(ladder.max_positive_edge_usdt or 0.0), min_depth * 0.5)
            has_depth = cap_anchor > 0
            if has_depth:
                depth_cap = max(10.0, floor(cap_anchor / 10.0) * 10.0)
            else:
                depth_cap = min(base_cap, 100.0)
                warnings.append("当前盘口深度不足，已将总仓位上限收缩至保守观察额度")
        else:
            pos_cap = float(ladder.max_positive_edge_usdt or 0.0)
            if pos_cap > 0:
                cap_anchor = pos_cap
                has_depth = True
                depth_cap = max(10.0, floor(pos_cap / 10.0) * 10.0)
            else:
                depth_cap = min(base_cap, 100.0)
                warnings.append("当前盘口扣费后正边际容量为 0，已收缩至最小观察仓位")
    else:
        depth_cap = min(base_cap, 200.0)
        warnings.append("实时盘口深度未就绪，总仓位上限已保守收缩至 ≤ 200U")

    max_trade_usdt = max(10.0, min(base_cap, depth_cap))
    if has_depth:
        slice_cap = max(10.0, floor((cap_anchor * 0.30) / 5.0) * 5.0)
    else:
        slice_cap = max_trade_usdt
    max_notional = min(g_mx, max_trade_usdt, slice_cap)
    min_notional = min(g_mn, max_notional)

    if max_trade_usdt < g_mt:
        rationale.append(
            f"总仓位上限按盘口容量与半自动 1000U 软顶自适应收缩：{g_mt:.0f}U → {max_trade_usdt:.0f}U"
        )
    if has_depth and max_notional < g_mx:
        rationale.append(
            f"单笔最大拆单额受盘口容量 30%({slice_cap:.0f}U) 约束调整为 {max_notional:.0f}U"
        )

    global_defaults = {
        "max_trade_usdt": round(g_mt, 2),
        "min_notional": round(g_mn, 2),
        "max_notional": round(g_mx, 2),
        "leverage": global_leverage,
        "exchange_max_leverage": ex_cap,
        "card_variant": chosen_variant,
        "normalized": (
            raw_g_mt != g_mt
            or raw_g_mx != g_mx
            or raw_g_mn != g_mn
            or settings.card_variant not in ("non_gc", "gc")
        ),
    }

    return RecommendedAstroParams(
        strategy_type=strategy_type,
        strategy_intent=strategy_intent,
        pair_type=pair_type,
        pair_name=pair_name,
        card_variant=chosen_variant,
        available_variants=available_variants,
        open_spread_pct=open_pct,
        close_spread_pct=close_pct,
        disable_close=disable_close,
        max_trade_usdt=round(max_trade_usdt, 2),
        min_notional=round(min_notional, 2),
        max_notional=round(max_notional, 2),
        leverage=leverage,
        rationale=tuple(rationale),
        warnings=tuple(dict.fromkeys(warnings)),
        regression_value=regression_value,
        can_create_paused=can_create_paused,
        global_defaults=global_defaults,
        equilibrium_open_pct=eq_open_out,
        equilibrium_close_pct=eq_close_out,
        trigger_mode=norm_trigger_mode,
    )

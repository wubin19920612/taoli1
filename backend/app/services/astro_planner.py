from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.exchange_open_gate import RouteMaxLeverage

from app.models.astro import AstroFieldAssumption, AstroFuturesCardType, AstroPairPlan, AstroThresholdOverrides
from app.models.market import MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AstroCardSettings
from app.services.astro_thresholds import (
    ASTRO_POSITION_QUANTUM,
    compact_decimal,
    decimal_position,
    is_ratio_pair_type,
    parse_positive_decimal,
    parse_rate_multiply,
    position_to_pct as position_to_pct,
    ratio_position,
    strict_close_position,
)
from app.services.exchange_open_gate import check_cached_route_delist_block
from app.services.funding_edge import current_cycle_funding_edge_pct, next_cycle_funding_edge_pct
from app.services.instrument_spreads import classify_scale_factor, is_price_scale_anomaly
from app.services.market_labels import astro_exchange_id, astro_exchange_route_variants
from app.services.market_sessions import is_opportunity_tradable

SUPPORTED_ASTRO_TYPES = {OpportunityType.SF, OpportunityType.FF}
_ASTRO_NATIVE_USDC_DEX_EXCHANGES = frozenset({"hyperliquid", "hl", "gc-hl", "lighter", "gc-lighter", "rh-lighter"})


@dataclass(frozen=True)
class AstroPlannerConfig:
    default_max_trade_usdt: float = 10
    default_leverage: int = 1
    default_min_notional: float = 10
    default_max_notional: float = 10
    default_open_enabled: bool = False
    default_close_position_buffer_pct: float = 0.1
    default_unfavorable_funding_weight: float = 1
    default_close_position_floor_pct: float = 0
    default_futures_card_type: AstroFuturesCardType = "FR"

    @classmethod
    def from_card_settings(cls, settings: AstroCardSettings) -> "AstroPlannerConfig":
        return cls(
            default_max_trade_usdt=settings.max_trade_usdt,
            default_leverage=settings.leverage,
            default_min_notional=settings.min_notional,
            default_max_notional=settings.max_notional,
            default_open_enabled=settings.open_enabled,
            default_close_position_buffer_pct=settings.close_position_buffer_pct,
            default_unfavorable_funding_weight=settings.unfavorable_funding_weight,
            default_close_position_floor_pct=settings.close_position_floor_pct,
            default_futures_card_type=settings.futures_card_type,
        )


@dataclass(frozen=True)
class ClosePositionDecision:
    close_spread_pct: float
    source: str
    note: str
    adjusted_for_astro: bool = False


def _base_name(symbol: str) -> str:
    normalized = symbol.upper().strip()
    for suffix in ("USDT", "USDC", "USD"):
        if normalized.endswith(suffix) and len(normalized) > len(suffix):
            return normalized[: -len(suffix)]
    return normalized


_decimal_position = decimal_position


def _ratio_position(percent_value: float) -> str:
    return ratio_position(percent_value)[0]


def _raw_base_name(symbol: str | None) -> str | None:
    if not symbol:
        return None
    normalized = symbol.strip().upper().split(":", 1)[-1]
    for suffix in ("-SWAP", "_SWAP", "/SWAP", "-PERP", "_PERP", "/PERP", "_UMCBL"):
        if normalized.endswith(suffix):
            normalized = normalized[: -len(suffix)]
            break
    normalized = normalized.replace("-", "").replace("_", "").replace("/", "")
    # 剥离 Bybit 无分隔符 *PERP 后缀（如 RESOLVPERP -> RESOLV），同时保留原生代币 PERP / PERPUSDT
    if normalized.endswith("PERP") and len(normalized) > len("PERP"):
        normalized = normalized[: -len("PERP")]
    return _base_name(normalized) or None


def is_unsupported_astro_cex_non_usdt_perp(
    exchange: str | None,
    market_type: MarketType | str | None,
    raw_symbol: str | None,
    *,
    original_quote_currency: str | None = None,
) -> bool:
    """判定是否为 Astro 暂不支持的 CEX 非 USDT（USDC / *PERP）永续合约。

    Astro Pair Schema 仅包含 name/type/buyEx/sellEx/(a|b)HlDex，不含 CEX 结算币或原始合约名字段；
    CEX 腿在 Astro 内按 USDT 永续拼接，强行下发 Bybit *PERP 或 Binance/OKX/Gate *USDC 会建出断连死卡。
    原生 USDC DEX（Hyperliquid / Lighter）不受此限。
    """
    mt_val = market_type.value if isinstance(market_type, MarketType) else str(market_type or "future").strip().lower()
    if mt_val != MarketType.FUTURE.value:
        return False
    ex_low = str(exchange or "").strip().lower()
    if not ex_low:
        return False
    if ex_low in _ASTRO_NATIVE_USDC_DEX_EXCHANGES or ex_low.removeprefix("gc-") in _ASTRO_NATIVE_USDC_DEX_EXCHANGES:
        return False
    orig_q = str(original_quote_currency or "").strip().upper()
    if orig_q and orig_q != "USDT":
        return True
    raw_up = str(raw_symbol or "").strip().upper().split(":", 1)[-1]
    if not raw_up:
        return False
    cleaned = raw_up
    for suffix in ("-SWAP", "_SWAP", "/SWAP", "_UMCBL"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    if cleaned.endswith(("-USDC", "_USDC", "/USDC", "-USDC-PERP", "_USDC_PERP")):
        return True
    compact = cleaned.replace("-", "").replace("_", "").replace("/", "")
    if compact.endswith("USDC") and len(compact) > 4:
        return True
    if ex_low.removeprefix("gc-") == "bybit" and compact.endswith("PERP") and len(compact) > 4:
        return True
    return False


def find_unsupported_astro_cex_non_usdt_perp_blockers(
    *,
    buy_exchange: str | None,
    buy_market_type: MarketType | str | None,
    buy_raw_symbol: str | None,
    sell_exchange: str | None,
    sell_market_type: MarketType | str | None,
    sell_raw_symbol: str | None,
    buy_original_quote_currency: str | None = None,
    sell_original_quote_currency: str | None = None,
) -> list[str]:
    """返回阻断 CEX USDC / *PERP 永续自动建卡的明确中文 blocker 列表。"""
    blockers: list[str] = []
    for side_label, ex, mt, rsym, orig_q in (
        ("买腿", buy_exchange, buy_market_type, buy_raw_symbol, buy_original_quote_currency),
        ("卖腿", sell_exchange, sell_market_type, sell_raw_symbol, sell_original_quote_currency),
    ):
        if is_unsupported_astro_cex_non_usdt_perp(
            ex,
            mt,
            rsym,
            original_quote_currency=orig_q,
        ):
            sym_hint = (rsym or "").strip() or (orig_q or "USDC")
            blockers.append(
                f"Astro 暂不支持 CEX USDC 永续（{side_label} {ex} {sym_hint}）自动建卡，已阻断以防下发断连死卡。"
            )
    return blockers


def _distinct_fr_pair_bases(opportunity: Opportunity) -> tuple[str, str] | None:
    bases = _future_pair_bases(opportunity)
    if bases is None or bases[0] == bases[1]:
        return None
    return bases


_fr_pair_bases = _distinct_fr_pair_bases


def _future_pair_bases(opportunity: Opportunity) -> tuple[str, str] | None:
    if opportunity.type != OpportunityType.FF:
        return None
    fallback = _base_name(opportunity.symbol)
    return (
        _raw_base_name(opportunity.buy_raw_symbol) or fallback,
        _raw_base_name(opportunity.sell_raw_symbol) or fallback,
    )


def _fr_regression_value(opportunity: Opportunity) -> Decimal | None:
    buy = parse_positive_decimal(opportunity.buy_price_multiplier)
    sell = parse_positive_decimal(opportunity.sell_price_multiplier)
    if buy is None or sell is None:
        return None
    return sell / buy


def _requires_fr(opportunity: Opportunity) -> bool:
    if opportunity.type != OpportunityType.FF:
        return False
    ref = _fr_regression_value(opportunity)
    return _distinct_fr_pair_bases(opportunity) is not None or ref is None or ref != 1


def _hyperliquid_dex(raw_symbol: str | None) -> str | None:
    if not raw_symbol or ":" not in raw_symbol:
        return None
    dex, _ = raw_symbol.split(":", 1)
    return dex.strip().lower() or None


def _has_next_cycle_inputs(opportunity: Opportunity) -> bool:
    return any(
        value is not None
        for value in (
            opportunity.net_funding_next_pct,
            opportunity.funding_next_rate_buy_pct,
            opportunity.funding_next_rate_sell_pct,
            opportunity.mark_index_diff_buy_pct,
            opportunity.mark_index_diff_sell_pct,
        )
    )


def _funding_signal(opportunity: Opportunity) -> tuple[str, float | None, str]:
    next_cycle = next_cycle_funding_edge_pct(opportunity)
    if next_cycle is not None and _has_next_cycle_inputs(opportunity):
        return (
            "predicted",
            next_cycle,
            (
                f"predicted funding cycle={next_cycle:.6f}%, "
                f"buy interval={opportunity.buy_funding_interval_hours}h, "
                f"sell interval={opportunity.sell_funding_interval_hours}h"
            ),
        )

    current_cycle = current_cycle_funding_edge_pct(opportunity)
    if current_cycle is not None:
        return (
            "current",
            current_cycle,
            (
                f"current funding cycle={current_cycle:.6f}%, "
                f"buy interval={opportunity.buy_funding_interval_hours}h, "
                f"sell interval={opportunity.sell_funding_interval_hours}h"
            ),
        )

    return "unknown", None, "funding data is unavailable"


def _astro_close_decision(
    opportunity: Opportunity,
    config: AstroPlannerConfig,
    *,
    allow_negative: bool = False,
) -> ClosePositionDecision:
    close_spread_pct = config.default_close_position_floor_pct
    source, net_cycle_pct, funding_note = _funding_signal(opportunity)
    if net_cycle_pct is None:
        note = f"Uses spread-disappearance floor because {funding_note}."
    elif net_cycle_pct >= 0:
        note = (
            f"Uses spread-disappearance floor because {source} funding is favorable or neutral; "
            f"{funding_note}."
        )
    else:
        funding_cost_pct = abs(net_cycle_pct)
        close_spread_pct += funding_cost_pct * config.default_unfavorable_funding_weight
        note = (
            f"Raised above spread-disappearance floor because unfavorable {source} funding "
            f"cost is estimated at {funding_cost_pct:.6f}%; {funding_note}."
        )

    adjusted_for_astro = False
    if close_spread_pct >= opportunity.open_spread_pct:
        close_spread_pct = opportunity.open_spread_pct - config.default_close_position_buffer_pct
        if not allow_negative:
            close_spread_pct = max(close_spread_pct, 0)
        adjusted_for_astro = True
        note = f"{note} Applied the configured close spread buffer."

    return ClosePositionDecision(
        close_spread_pct=close_spread_pct,
        source=source,
        note=note,
        adjusted_for_astro=adjusted_for_astro,
    )


def _type_blockers(
    opportunity: Opportunity,
    now: datetime | None = None,
) -> list[str]:
    if not is_opportunity_tradable(opportunity, now or datetime.now(UTC)):
        return ["Bitget 股票现货当前处于休市时间，已阻止提交 Astro。"]
    if opportunity.type == OpportunityType.SS:
        return ["Astro SDK document does not list SS as a supported pair type."]
    if opportunity.type not in SUPPORTED_ASTRO_TYPES:
        return [f"Astro SDK support for {opportunity.type} is not documented."]
    if opportunity.type == OpportunityType.SF and (
        opportunity.buy_market_type != MarketType.SPOT
        or opportunity.sell_market_type != MarketType.FUTURE
    ):
        return ["SF must map to spot buy leg and future sell leg before submitting to Astro."]
    if opportunity.type == OpportunityType.FF and (
        opportunity.buy_market_type != MarketType.FUTURE
        or opportunity.sell_market_type != MarketType.FUTURE
    ):
        return ["FF must map to future buy leg and future sell leg before submitting to Astro."]
    return []


class AstroPairPlanner:
    def __init__(self, config: AstroPlannerConfig | None = None):
        self.config = config or AstroPlannerConfig()

    def _futures_card_options(self, opportunity: Opportunity) -> tuple[AstroFuturesCardType | None, bool]:
        if opportunity.type != OpportunityType.FF:
            return None, False
        if _requires_fr(opportunity):
            return "FR", False
        return self.config.default_futures_card_type, True

    def position_thresholds(
        self, opportunity: Opportunity, *, allow_negative: bool = False,
        thresholds: AstroThresholdOverrides | None = None,
        pair_type_override: str | None = None,
        regression_value: Any = None,
        rate_multiply: Any = None,
    ) -> tuple[str, str, ClosePositionDecision, bool, str]:
        close_decision = _astro_close_decision(
            opportunity,
            self.config,
            allow_negative=allow_negative,
        )
        open_pct = opportunity.open_spread_pct
        manual = thresholds is not None and thresholds.open_spread_pct is not None
        if manual:
            open_pct = thresholds.open_spread_pct
            close_decision = ClosePositionDecision(
                close_spread_pct=thresholds.close_spread_pct,
                source="manual_template", note="Uses manually selected template thresholds.",
            )
        pair_type = pair_type_override if pair_type_override is not None else self._futures_card_options(opportunity)[0]
        is_ratio = is_ratio_pair_type(pair_type)
        if is_ratio:
            ref = _fr_regression_value(opportunity) if regression_value is None else parse_positive_decimal(regression_value)
            mult = parse_rate_multiply(rate_multiply)
            if ref is None or mult is None:
                raise ValueError("regressionValue 和 rateMultiply 必须为正的有限数")
            open_position, quantum = ratio_position(open_pct, regression_value=ref, rate_multiply=mult)
            close_position, _ = ratio_position(close_decision.close_spread_pct, regression_value=ref, rate_multiply=mult)
        else:
            quantum = ASTRO_POSITION_QUANTUM
            open_position = decimal_position(open_pct)
            close_position = decimal_position(close_decision.close_spread_pct)

        if manual:
            opening, closing = Decimal(open_position), Decimal(close_position)
            if (is_ratio and opening >= closing) or (not is_ratio and closing >= opening):
                raise ValueError("开仓与平仓阈值换算后相等或顺序错误，请拉大间距")
            return open_position, close_position, close_decision, False, close_decision.note

        close_position, rounded_close_adjusted = strict_close_position(
            open_position, close_position, is_ratio=is_ratio, quantum=quantum,
        )
        close_position_note = close_decision.note
        if rounded_close_adjusted:
            adjustment = (
                "Raised by one Astro precision unit after rounding to preserve openPosition < closePosition."
                if is_ratio else
                "Lowered by one Astro precision unit after rounding to preserve openPosition > closePosition."
            )
            close_position_note = f"{close_position_note} {adjustment}"

        return open_position, close_position, close_decision, rounded_close_adjusted, close_position_note

    def plan(
        self,
        opportunity: Opportunity,
        now: datetime | None = None,
        *,
        allow_manual_override: bool = False,
        allow_negative_open: bool = False,
        thresholds: AstroThresholdOverrides | None = None,
        route_max_leverage: "RouteMaxLeverage | None" = None,
        requested_leverage: int | None = None,
        open_gate_index: Any = None,
        astro_card_gate_monitor: Any = None,
    ) -> AstroPairPlan:
        is_reverse_sf = (
            opportunity.type == OpportunityType.SF
            and opportunity.buy_market_type == MarketType.FUTURE
            and opportunity.sell_market_type == MarketType.SPOT
        )
        blockers = _type_blockers(opportunity, now=now)
        if opportunity.open_spread_pct <= 0 and not allow_negative_open:
            blockers.append("Open spread must be positive before building an Astro pair.")
        if opportunity.close_spread_pct < 0 and not allow_negative_open:
            blockers.append("Close spread is negative; closePosition mapping needs manual review.")

        manual_risk_warnings: list[str] = []
        if thresholds is not None and thresholds.open_spread_pct is not None and thresholds.open_spread_pct <= opportunity.open_spread_pct:
            manual_risk_warnings.append("当前价差已达到开仓线，建卡后可能立即开仓")
        if allow_manual_override and is_reverse_sf:
            blockers = [
                blocker
                for blocker in blockers
                if not blocker.startswith("SF must map to spot buy leg")
            ]
            manual_risk_warnings.append(
                "人工建卡风险提示：该路线将使用 Astro FS 类型（买入永续、卖出现货）；"
                "请确认现货侧有可卖余额或借币能力。"
            )
        if allow_manual_override and blockers:
            manual_risk_warnings.extend(
                f"人工建卡风险提示：{blocker} 本次为人工建卡，仅作风险提示，未拦截创建。"
                for blocker in blockers
            )
            blockers = []
        if any(
            exchange.lower() in {"hyperliquid", "hyper", "hl"} and not raw_symbol
            for exchange, raw_symbol in (
                (opportunity.buy_exchange, opportunity.buy_raw_symbol),
                (opportunity.sell_exchange, opportunity.sell_raw_symbol),
            )
        ):
            blockers.append("HL 市场未确认，缺少原始合约标识，不能按默认市场建卡。")
        if opportunity.identity_enforced:
            validation = opportunity.validation
            if validation is None:
                blockers.append("市场身份尚未完成核验，不能建卡。")
            elif not validation.capabilities.manual_card or validation.expires_at <= (now or datetime.now(UTC)):
                blockers.extend(dict.fromkeys(issue.message for issue in validation.blockers))
                if not validation.blockers:
                    blockers.append("市场核验已过期，请刷新报价。")

        if (
            parse_positive_decimal(opportunity.buy_price_multiplier) is None
            or parse_positive_decimal(opportunity.sell_price_multiplier) is None
        ):
            blockers.append("市场价格倍率无效，必须为正的有限数。")
        scale_bad, scale_ratio = is_price_scale_anomaly(
            opportunity.buy_bid,
            opportunity.buy_ask,
            opportunity.sell_bid,
            opportunity.sell_ask,
        )
        if scale_bad and scale_ratio is not None:
            b_mid = (opportunity.buy_bid + opportunity.buy_ask) * 0.5
            s_mid = (opportunity.sell_bid + opportunity.sell_ask) * 0.5
            _, diag = classify_scale_factor(scale_ratio, direction="low" if b_mid < s_mid else "high")
            blockers.append(f"双腿归一化价格差 {scale_ratio:.2f}×（{diag}），已阻断建卡防错仓。")
        futures_card_type, can_use_ff = self._futures_card_options(opportunity)
        pair_type = futures_card_type or ("FS" if allow_manual_override and is_reverse_sf else str(opportunity.type))
        fr_pair_bases = _future_pair_bases(opportunity) if pair_type == "FR" else None
        pair_name = "-".join(fr_pair_bases) if fr_pair_bases is not None else _base_name(opportunity.symbol)

        buy_astro_exchange = astro_exchange_id(
            opportunity.buy_exchange,
            opportunity.buy_market_type,
            opportunity.buy_raw_symbol,
            opportunity.symbol,
        )
        sell_astro_exchange = astro_exchange_id(
            opportunity.sell_exchange,
            opportunity.sell_market_type,
            opportunity.sell_raw_symbol,
            opportunity.symbol,
        )
        if {buy_astro_exchange, sell_astro_exchange} & {"lighter", "gc-lighter"} and not astro_exchange_route_variants(
            buy_astro_exchange, sell_astro_exchange
        ):
            blockers.append("Lighter 仅支持与已知 GC 交易所、Aster 或 Bitget 配对，未提交未知路由。")

        blockers.extend(
            find_unsupported_astro_cex_non_usdt_perp_blockers(
                buy_exchange=opportunity.buy_exchange,
                buy_market_type=opportunity.buy_market_type,
                buy_raw_symbol=opportunity.buy_raw_symbol,
                sell_exchange=opportunity.sell_exchange,
                sell_market_type=opportunity.sell_market_type,
                sell_raw_symbol=opportunity.sell_raw_symbol,
            )
        )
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
            blockers.append(f"合约临近下架/交割，已阻断建卡：{delist_reason}")

        from app.services.huice_v23.m06_astro_card_tranche_and_sdk_guard import (
            resolve_effective_crossex_leverage,
        )

        ex_max_lev = route_max_leverage.effective_max_leverage if route_max_leverage is not None else None
        req_lev = max(1, int(self.config.default_leverage if requested_leverage is None else requested_leverage))
        native_cap = ex_max_lev if ex_max_lev is not None else max(req_lev, 1)
        applied_lev, _ = resolve_effective_crossex_leverage(
            target_eff_leverage=float(req_lev),
            max_trade_usdt=float(self.config.default_max_trade_usdt),
            native_max_leverage=native_cap,
        )
        leverage_clamp_warning = (
            route_max_leverage.format_clamp_warning(req_lev, applied_lev)
            if (route_max_leverage is not None and applied_lev < req_lev)
            else None
        )

        plan = AstroPairPlan(
            opportunity_id=opportunity.id,
            symbol=opportunity.symbol,
            source_open_spread_pct=opportunity.open_spread_pct,
            quoted_at=opportunity.last_seen_at,
            futures_card_type=futures_card_type,
            can_use_ff=can_use_ff,
            can_submit=False,
            exchange_max_leverage=ex_max_lev,
            blockers=blockers,
            warnings=[
                "Dry-run only: this plan does not call Astro add/update/delete and cannot open positions.",
                "Astro SDK add action restarts astro-core; existing pairs are skipped instead of updated.",
                *manual_risk_warnings,
                *([leverage_clamp_warning] if leverage_clamp_warning else []),
            ],
        )
        ref = _fr_regression_value(opportunity) if pair_type == "FR" else None
        try:
            open_position, close_position, close_decision, rounded_close_adjusted, close_position_note = self.position_thresholds(
                opportunity, allow_negative=allow_manual_override or allow_negative_open,
                thresholds=thresholds, pair_type_override=pair_type, regression_value=ref,
            )
        except ValueError as exc:
            plan.blockers.append(str(exc))
            return plan

        plan.assumptions = [
            AstroFieldAssumption(
                field="name",
                source=f"symbol={opportunity.symbol}",
                assumed_value=pair_name,
                note=(
                    "FR cards use the raw buy/sell base symbols; regular cards use the "
                    "canonical base symbol."
                    if fr_pair_bases is not None
                    else "SDK examples use base asset names such as ETH. Whether names can "
                    "include exchange/type is unverified."
                ),
            ),
            AstroFieldAssumption(
                field="openPosition",
                source=f"open_spread_pct={opportunity.open_spread_pct}",
                assumed_value=open_position,
                note=(
                    "FR openPosition is the price ratio equivalent of the local executable spread."
                    if fr_pair_bases is not None
                    else "Local spread is percent points; SDK examples look like decimal "
                    "fractions. This uses percent / 100."
                ),
            ),
            AstroFieldAssumption(
                field="closePosition",
                source=f"close_spread_pct={opportunity.close_spread_pct}",
                assumed_value=close_position,
                note=close_position_note,
            ),
            AstroFieldAssumption(
                field="buyEx/sellEx",
                source=f"{opportunity.buy_exchange}->{opportunity.sell_exchange}",
                assumed_value=f"{buy_astro_exchange}->{sell_astro_exchange}",
                note=(
                    "Uses Astro exchange ids; Hyperliquid is mapped to hl and Bitget "
                    "RToken stock spot is mapped from bitget to bitgetr. "
                    "Supported Lighter pairs can use lighter or gc-lighter routes."
                ),
            ),
        ]

        if allow_negative_open and opportunity.open_spread_pct < 0:
            plan.warnings.append(
                "A negative open spread was explicitly enabled for a funding-only reverse-entry card."
            )
        if close_decision.adjusted_for_astro:
            plan.warnings.append(
                "closePosition was adjusted because the calculated close spread reached or exceeded the open spread."
            )
        if rounded_close_adjusted:
            plan.warnings.append(close_position_note)
        if close_decision.source == "unknown":
            plan.warnings.append(
                "Funding data was unavailable, so closePosition used the "
                "spread-disappearance floor."
            )

        if plan.blockers:
            return plan

        pair = {
            "name": pair_name,
            "status": self.config.default_open_enabled,
            "type": pair_type,
            "openPosition": open_position,
            "disableOpen": not self.config.default_open_enabled,
            "closePosition": close_position,
            "disableClose": False,
            "maxTradeUSDT": compact_decimal(self.config.default_max_trade_usdt),
            "leverage": compact_decimal(applied_lev),
            "buyEx": buy_astro_exchange,
            "sellEx": sell_astro_exchange,
            "startTime": "0",
            "minNotional": compact_decimal(self.config.default_min_notional),
            "maxNotional": compact_decimal(self.config.default_max_notional),
            "stepClose": [],
        }
        if ref is not None:
            pair.update({"regressionValue": compact_decimal(ref), "rateMultiply": "1"})
        buy_hl_dex = _hyperliquid_dex(opportunity.buy_raw_symbol)
        sell_hl_dex = _hyperliquid_dex(opportunity.sell_raw_symbol)
        if buy_astro_exchange == "hl" and buy_hl_dex is not None:
            pair["aHlDex"] = buy_hl_dex
        if sell_astro_exchange == "hl" and sell_hl_dex is not None:
            pair["bHlDex"] = sell_hl_dex
        plan.can_submit = True
        plan.pair = pair
        plan.sdk_payload = {"action": "add", "pair": pair}
        return plan

import asyncio
from collections import deque
import logging
import re
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from math import isfinite

from typing import Any, Awaitable, Callable, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.routes_arb_mvp import default_max_position, target_credentials
from app.core.security import client_ip, require_authentication
from app.db.repositories import SettingsRepository
from app.models.astro import (
    AstroAlertActionResult,
    AstroCardCreateRequest,
    AstroCardRouteVariant,
    AstroFuturesCardType,
    AstroInstrumentCardCreateRequest,
    AstroInstrumentRouteRequest,
    AstroInstrumentPreviewRequest,
    AstroInstrumentCardUpdateRequest,
    AstroThresholdOverrides,
    AstroPairPlan,
    AstroSdkStatus,
    CardTarget,
)
from app.models.astro_preadd import (
    PREADD_EXCHANGES,
    AstroPreaddPreview,
    AstroPreaddRunRequest,
    AstroPreaddRunResult,
    AstroPreaddSettings,
)
from app.models.instrument import INSTRUMENT_LOOKUP_EXCHANGES
from app.models.market import MarketSnapshot, MarketType
from app.models.market_identity import utc
from app.models.opportunity import Opportunity, OpportunityType
from app.models.orderbook import DepthValidationResult
from app.models.pair_spread import normalize_pair_spread_symbol
from app.models.settings import AstroCardSettings, FeeSettings, RiskSettings
from app.services.astro_card_core import (
    find_astro_update_mismatches,
    normalize_astro_update_payload,
)
from app.services.astro_card_attempts import route_key as attempt_route_key
from app.services.astro_client import AstroClientError, AstroSdkClient
from app.services.astro_drafts import (
    AstroDraftRecord,
    AstroDraftStore,
    MAX_DRAFT_PAYLOAD_BYTES,
    build_authoritative_paused_pair,
    build_equivalent_bases,
    card_full_state_fingerprint,
    classify_route_conflict,
    compute_pair_diff,
)
from app.services.astro_fr import verify_upstream_fr_cards
from app.services.exchange_open_gate import (
    _normalize_leverage_exchange,
    _normalize_okx_spot_inst_id,
    check_cached_route_delist_block,
)
from app.services.astro_planner import (
    AstroPairPlanner,
    AstroPlannerConfig,
    _base_name,
    _fr_regression_value,
    _future_pair_bases,
    _raw_base_name,
    _requires_fr,
    find_unsupported_astro_cex_non_usdt_perp_blockers,
)
from app.tools.astro_pause_card import (
    _card_matches_exact_params,
    decode_plan_b64,
    is_in_reload_blackout,
    validate_and_recompute_plan,
)
from app.services.astro_thresholds import (
    compact_decimal,
    is_ratio_pair_type,
    parse_positive_decimal,
    parse_rate_multiply,
    position_to_pct,
)
from app.services.instrument_spreads import classify_scale_factor, is_price_scale_anomaly
from app.services.astro_alerts import (
    _attempt_routes,
    _is_verified_paused_empty,
    _same_logical_exchange_route,
    _same_logical_route,
    _same_route,
    settings_with_create_overrides,
)
from app.services.arb_mvp_client import ArbMvpClient
from app.services.arb_mvp_planner import ArbMvpPlanner
from app.services.astro_preadd import AstroPreaddService
from app.services.data_filters import ignored_exchange_set, symbol_is_excluded
from app.services.instrument_spreads import instrument_market_age_seconds
from app.services.market_labels import astro_exchange_id, astro_pair_route_variants
from app.services.market_validation_review import ManualReview
from app.services.pair_validation import format_manual_card_blockers
from app.services.spread_engine import Mode, build_directional_opportunity

router = APIRouter(prefix="/astro")
logger = logging.getLogger(__name__)
card_update_logger = logging.getLogger("astro_card_update")


@router.get("/card-attempts")
async def card_attempts(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    state: str | None = Query(default=None, pattern="^(pending|created|failed|unknown|reconciled)?$"),
) -> list[dict]:
    service = getattr(request.app.state, "astro_alert_service", None)
    repository = getattr(service, "attempts", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="Astro card attempt repository is not ready")
    return await repository.list_attempts(limit, state)


def _astro_client(request: Request) -> AstroSdkClient:
    client = getattr(request.app.state, "astro_client", None)
    if client is None:
        raise HTTPException(status_code=503, detail="Astro client is not ready")
    return client


def _find_opportunity(request: Request, opportunity_id: str):
    store = getattr(request.app.state, "snapshot_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Snapshot store is not ready")

    opportunity = next(
        (item for item in store.get_opportunities() if item.id == opportunity_id),
        None,
    )
    if opportunity is None:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return opportunity


def _manual_override_warning(message: str) -> str:
    return f"{message}；本次为人工建卡，仅作风险提示，未拦截创建"


def _unique_warnings(warnings: list[str]) -> list[str]:
    return list(dict.fromkeys(warnings))


def _instrument_opportunity_type(route: AstroInstrumentRouteRequest) -> Mode:
    if route.buy_market_type == MarketType.FUTURE and route.sell_market_type == MarketType.FUTURE:
        return "FF"
    if route.buy_market_type == MarketType.SPOT and route.sell_market_type == MarketType.SPOT:
        return "SS"
    if route.buy_market_type == MarketType.SPOT and route.sell_market_type == MarketType.FUTURE:
        return "SF"
    return "SF"


def _latest_instrument_market(
    markets: list[MarketSnapshot],
    *,
    symbol: str,
    exchange: str,
    market_type: MarketType,
    raw_symbol: str | None = None,
    dex: str | None = None,
) -> MarketSnapshot | None:
    matching = [
        market
        for market in markets
        if (market.symbol.upper() == symbol or raw_symbol is not None)
        and market.exchange.lower() == exchange
        and market.market_type == market_type
        and (raw_symbol is None or market.raw_symbol == raw_symbol)
        and (dex is None or (market.dex or "main") == dex)
    ]
    identities = {(m.raw_symbol, m.dex) for m in matching}
    if len(identities) > 1:
        raise HTTPException(status_code=409, detail="存在多个原始市场，请指定原始代码和 DEX")
    return max(matching, key=lambda market: market.timestamp, default=None)


async def _find_instrument_opportunity(
    request: Request,
    route: AstroInstrumentRouteRequest,
) -> tuple[Opportunity, list[str]]:
    try:
        symbol = normalize_pair_spread_symbol(route.symbol)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="请输入有效标的，例如 BTC 或 BTCUSDT") from exc
    buy_exchange = route.buy_exchange.strip().lower()
    sell_exchange = route.sell_exchange.strip().lower()
    allowed_exchanges = set(INSTRUMENT_LOOKUP_EXCHANGES)
    if buy_exchange not in allowed_exchanges or sell_exchange not in allowed_exchanges:
        raise HTTPException(status_code=422, detail="交易所不在标的查询支持范围内")
    if buy_exchange == sell_exchange and route.buy_market_type == route.sell_market_type:
        raise HTTPException(status_code=422, detail="买入侧和卖出侧不能是同一个市场")

    risk_settings, warnings = await _manual_risk_settings(request)
    ignored_exchanges = ignored_exchange_set(risk_settings)
    selected_ignored = sorted({buy_exchange, sell_exchange} & ignored_exchanges)
    if selected_ignored:
        warnings.append(
            _manual_override_warning(
                f"{'、'.join(selected_ignored)} 已在全局忽略交易所列表"
            )
        )

    store = getattr(request.app.state, "snapshot_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Snapshot store is not ready")
    markets = store.get_all_markets()
    buy_market = _latest_instrument_market(
        markets,
        symbol=symbol,
        exchange=buy_exchange,
        market_type=route.buy_market_type,
        raw_symbol=route.buy_raw_symbol,
        dex=route.buy_dex,
    )
    sell_market = _latest_instrument_market(
        markets,
        symbol=symbol,
        exchange=sell_exchange,
        market_type=route.sell_market_type,
        raw_symbol=route.sell_raw_symbol,
        dex=route.sell_dex,
    )
    missing: list[str] = []
    if buy_market is None:
        missing.append(f"买入侧 {buy_exchange} {route.buy_market_type.value}")
    if sell_market is None:
        missing.append(f"卖出侧 {sell_exchange} {route.sell_market_type.value}")
    if missing:
        raise HTTPException(status_code=404, detail=f"实时行情不存在：{'，'.join(missing)}")

    stale: list[str] = []
    for side, exchange, market in (
        ("买入侧", buy_exchange, buy_market),
        ("卖出侧", sell_exchange, sell_market),
    ):
        age_seconds = instrument_market_age_seconds(market)
        if age_seconds > risk_settings.stale_after_seconds:
            stale.append(
                f"{side} {exchange} {market.market_type.value} 行情已过期 {age_seconds:.1f} 秒"
            )
    if stale:
        warnings.append(_manual_override_warning("；".join(stale)))

    mode = _instrument_opportunity_type(route)
    fees = FeeSettings()
    opportunity = build_directional_opportunity(
        buy_market,
        sell_market,
        mode=mode,
        buy_fee_pct=(
            fees.spot_fee_pct
            if buy_market.market_type == MarketType.SPOT
            else fees.future_fee_pct
        ),
        sell_fee_pct=(
            fees.spot_fee_pct
            if sell_market.market_type == MarketType.SPOT
            else fees.future_fee_pct
        ),
        safety_slippage_pct=fees.safety_slippage_pct,
    )
    opportunity.comparison_kind = route.comparison_kind
    return opportunity, warnings


def _settings_repo(request: Request) -> SettingsRepository:
    repo = getattr(request.app.state, "settings_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Settings repository is not ready")
    return repo


def _optional_settings_repo(request: Request) -> SettingsRepository | None:
    return getattr(request.app.state, "settings_repo", None)


async def _effective_astro_card_settings(request: Request) -> AstroCardSettings:
    repo = _optional_settings_repo(request)
    if repo is None:
        return request.app.state.settings.astro_card_settings
    find_settings = getattr(repo, "find_astro_card_settings", None)
    stored = await find_settings() if find_settings is not None else await repo.get_astro_card_settings()
    if stored is None:
        return request.app.state.settings.astro_card_settings
    return stored


async def _effective_risk_settings(request: Request) -> RiskSettings:
    repo = _optional_settings_repo(request)
    if repo is None:
        return RiskSettings()
    return await repo.get_risk_settings()


async def _manual_risk_settings(request: Request) -> tuple[RiskSettings, list[str]]:
    try:
        return await _effective_risk_settings(request), []
    except Exception:  # noqa: BLE001 - manual writes may continue with a visible warning.
        return RiskSettings(), [
            _manual_override_warning(
                "读取全局风险设置失败，无法完成黑名单、忽略交易所和行情时效校验"
            )
        ]


async def _manual_astro_card_settings(
    request: Request,
) -> tuple[AstroCardSettings, list[str]]:
    try:
        return await _effective_astro_card_settings(request), []
    except Exception:  # noqa: BLE001 - manual writes may continue with a visible warning.
        return request.app.state.settings.astro_card_settings, [
            _manual_override_warning(
                "读取 Astro 建卡设置失败，已使用应用默认建卡设置"
            )
        ]


def _resolve_validation_service(request: Request):
    if hasattr(request.app.state, "market_validation"):
        return request.app.state.market_validation
    astro_alert_service = getattr(request.app.state, "astro_alert_service", None)
    return getattr(astro_alert_service, "market_validation", None)


async def _review_manual_opportunity(
    request: Request,
    opportunity: Opportunity,
    risk_settings: RiskSettings,
    manual_review: ManualReview,
) -> tuple[Opportunity, str | None]:
    validation_service = _resolve_validation_service(request)
    if validation_service is None:
        return opportunity, None
    try:
        validation, buy, sell = await manual_review.qualify(validation_service, opportunity, risk_settings)
        reviewed = build_directional_opportunity(
            buy,
            sell,
            mode=opportunity.type,
            buy_fee_pct=opportunity.buy_fee_pct,
            sell_fee_pct=opportunity.sell_fee_pct,
            safety_slippage_pct=opportunity.safety_slippage_pct,
            validate_identity=False,
        )
        return reviewed.model_copy(update={
            "id": opportunity.id,
            "comparison_kind": opportunity.comparison_kind,
            "fees_are_estimated": opportunity.fees_are_estimated,
            "risk_labels": opportunity.risk_labels,
            "validation": validation,
            "identity_enforced": validation_service.should_enforce(validation),
        }), None
    except Exception as exc:  # noqa: BLE001 - a failed review must prevent manual writes.
        return opportunity, f"实时盘口复核失败：{exc}，请稍后重试"


async def _build_astro_preview(
    request: Request,
    opportunity: Opportunity,
    manual_warnings: list[str] | None = None,
    thresholds: AstroThresholdOverrides | None = None,
    futures_card_type: AstroFuturesCardType | None = None,
) -> AstroPairPlan:
    context = ManualReview()
    try:
        return await _build_astro_preview_reviewed(
            request, opportunity, manual_warnings, context, thresholds, futures_card_type,
        )
    finally:
        context.log("astro_manual_preview_timing", opportunity.symbol)


async def _build_astro_preview_reviewed(
    request: Request,
    opportunity: Opportunity,
    manual_warnings: list[str] | None,
    manual_review: ManualReview,
    thresholds: AstroThresholdOverrides | None = None,
    futures_card_type: AstroFuturesCardType | None = None,
) -> AstroPairPlan:
    risk_settings, risk_warnings = await _manual_risk_settings(request)
    opportunity, review_error = await _review_manual_opportunity(request, opportunity, risk_settings, manual_review)
    if review_error is not None:
        return AstroPairPlan(
            opportunity_id=opportunity.id,
            symbol=opportunity.symbol,
            can_submit=False,
            blockers=[review_error],
            warnings=_unique_warnings([*(manual_warnings or []), *risk_warnings]),
        )
    settings, settings_warnings = await _manual_astro_card_settings(request)
    if futures_card_type is not None:
        settings = settings.model_copy(update={"futures_card_type": futures_card_type})
    planner = AstroPairPlanner(AstroPlannerConfig.from_card_settings(settings))
    open_gate = getattr(request.app.state, "exchange_open_gate", None)
    gate_mon = getattr(request.app.state, "astro_card_gate_monitor", None)
    route_max_lev = (
        open_gate.resolve_opportunity_max_leverage(opportunity)
        if open_gate is not None
        else None
    )
    plan = planner.plan(
        opportunity,
        allow_manual_override=True,
        thresholds=thresholds,
        route_max_leverage=route_max_lev,
        open_gate_index=open_gate,
        astro_card_gate_monitor=gate_mon,
    )
    # Huice v2.3 m07：若预览卡片处于自动开仓态，前置核验母池 20%E 热备并发锁与 8 所净空悬崖
    if (
        plan.pair
        and bool(plan.pair.get("status"))
        and not bool(plan.pair.get("disableOpen"))
        and gate_mon is not None
        and callable(getattr(gate_mon, "check_card_open_admission", None))
    ):
        from app.services.astro_card_gate_monitor import infer_leg_quote_ccy

        admitted, adm_issues = gate_mon.check_card_open_admission(
            card_id=f"preview:{opportunity.id}",
            wants_auto_open=True,
            card_leverage=max(1, int(float(plan.pair.get("leverage") or 1))),
            max_trade_usdt=float(plan.pair.get("maxTradeUSDT") or 0.0),
            buy_exchange=str(plan.pair.get("buyEx") or opportunity.buy_exchange),
            sell_exchange=str(plan.pair.get("sellEx") or opportunity.sell_exchange),
            pair_type=str(plan.pair.get("type") or "FF"),
            buy_quote_ccy=infer_leg_quote_ccy(
                str(plan.pair.get("buyEx") or opportunity.buy_exchange),
                opportunity.buy_raw_symbol or str(plan.pair.get("aSymbol") or ""),
            ),
            sell_quote_ccy=infer_leg_quote_ccy(
                str(plan.pair.get("sellEx") or opportunity.sell_exchange),
                opportunity.sell_raw_symbol or str(plan.pair.get("bSymbol") or ""),
            ),
        )
        if not admitted:
            for iss in adm_issues:
                if iss.severity == "blocked":
                    plan.blockers.append(f"[{iss.code}] {iss.detail}")
            plan.can_submit = False
    if futures_card_type == "FF" and plan.futures_card_type == "FR" and not plan.can_use_ff:
        plan.warnings.append("当前双腿标的或价格倍率要求比值卡，已强制使用 FR。")
    hl_gc_supported = await request.app.state.astro_hl_gc_catalog.supports_opportunity(opportunity)
    route_variants = [
        AstroCardRouteVariant(
            card_variant="gc" if any(exchange.startswith("gc-") for exchange in (buy, sell)) else "non_gc",
            buy_exchange=buy,
            sell_exchange=sell,
        )
        for buy, sell in astro_pair_route_variants(plan.pair, hl_gc_supported=hl_gc_supported)
    ] if plan.pair else []
    native_hl = bool(plan.pair and not hl_gc_supported)
    preview_warning = (
        "系统当前处于 dry-run 模式；点击确认也不会写入 Astro。"
        if request.app.state.settings.astro_dry_run_only
        else "当前仅为预览；点击确认创建后会实际写入 Astro。"
    )
    plan = plan.model_copy(
        update={
            "card_variant": "non_gc" if native_hl else settings.card_variant,
            "route_variants": route_variants,
            "warnings": [
                preview_warning,
                *(["Gate 未确认支持此 HL 市场，使用原始 HL 路线并保留具体市场。"] if native_hl else []),
                *(manual_warnings or []),
                *settings_warnings,
                *(
                    warning
                    for warning in plan.warnings
                    if not warning.startswith("Dry-run only:")
                ),
            ]
        }
    )
    risk_settings, risk_warnings = await _manual_risk_settings(request)
    plan = plan.model_copy(
        update={"warnings": _unique_warnings([*plan.warnings, *risk_warnings])}
    )
    if not symbol_is_excluded(opportunity.symbol, risk_settings):
        return plan.model_copy(update={"warnings": _unique_warnings(plan.warnings)})
    return plan.model_copy(
        update={
            "warnings": _unique_warnings(
                [
                    _manual_override_warning(
                        f"{opportunity.symbol} 已在全局黑名单"
                    ),
                    *plan.warnings,
                ]
            ),
        }
    )


def _signed_pct(value: float) -> str:
    return f"{value:+.3f}%"


def _format_depth_validation_message(result: DepthValidationResult) -> str:
    details = "；".join(result.blockers) if result.blockers else "深度校验未通过"
    metrics: list[str] = [f"验证金额 {result.target_notional_usdt:.2f} USDT"]
    if result.price_band_pct is not None:
        metrics.append(f"价格带 {result.price_band_pct:.3f}%")
    if result.required_depth_usdt is not None:
        metrics.append(f"要求深度 {result.required_depth_usdt:.2f} USDT")
    if result.min_depth_usdt is not None:
        metrics.append(f"最小价格带深度 {result.min_depth_usdt:.2f} USDT")
    if result.executable_open_pct is not None:
        metrics.append(f"实际可成交开仓价差 {_signed_pct(result.executable_open_pct)}")
    if result.cost_pct is not None:
        metrics.append(f"成本修正 {_signed_pct(-result.cost_pct)}")
    if result.funding_edge_pct is not None:
        metrics.append(f"资金费边际 {_signed_pct(result.funding_edge_pct)}")
    if result.slippage_buffer_pct is not None:
        metrics.append(f"滑点缓冲 {_signed_pct(-result.slippage_buffer_pct)}")
    if result.effective_executable_edge_pct is not None:
        metrics.append(f"实际可成交有效收益 {_signed_pct(result.effective_executable_edge_pct)}")
    return f"订单簿校验未通过：{details}（{'，'.join(metrics)}）"


async def _validate_order_book_before_create(
    request: Request,
    opportunity: Opportunity,
    risk_settings: RiskSettings,
    card_settings: AstroCardSettings,
    manual_review: ManualReview | None = None,
) -> DepthValidationResult | None:
    validator = getattr(request.app.state, "orderbook_validator", None)
    if validator is None:
        return None
    if manual_review is not None:
        validator = manual_review.depth_validator(validator)
    result = await validator.validate(
        opportunity,
        risk_settings=risk_settings,
        card_settings=card_settings,
    )
    return None if result.passed else result


@router.get("/status", response_model=AstroSdkStatus)
async def get_astro_status(request: Request) -> AstroSdkStatus:
    client = _astro_client(request)
    return AstroSdkStatus.model_validate(client.status(request.app.state.settings.astro_dry_run_only))


def _preadd_service(request: Request) -> AstroPreaddService:
    service = getattr(request.app.state, "astro_preadd_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="预建卡片服务还没有准备好")
    return service


@router.get("/preadd/exchanges", response_model=list[str])
async def preadd_exchanges() -> list[str]:
    return list(PREADD_EXCHANGES)


@router.get("/preadd/settings", response_model=AstroPreaddSettings)
async def preadd_settings(request: Request) -> AstroPreaddSettings:
    return await _settings_repo(request).get_astro_preadd_settings()


@router.put("/preadd/settings", response_model=AstroPreaddSettings)
async def save_preadd_settings(
    settings: AstroPreaddSettings,
    request: Request,
) -> AstroPreaddSettings:
    return await _settings_repo(request).set_astro_preadd_settings(settings)


@router.get("/preadd/preview", response_model=AstroPreaddPreview)
async def preview_preadd(request: Request) -> AstroPreaddPreview:
    return await _preadd_service(request).preview()


@router.post("/preadd/run", response_model=AstroPreaddRunResult)
async def run_preadd(
    request: Request,
    payload: AstroPreaddRunRequest | None = None,
) -> AstroPreaddRunResult:
    return await _preadd_service(request).run(
        payload.candidate_ids if payload else None,
        payload.card_variant if payload else None,
    )


@router.get("/pairs")
async def list_astro_pairs(
    request: Request,
) -> list[dict]:
    client = _astro_client(request)
    try:
        return await client.list_pairs_cached()
    except AstroClientError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


async def _arb_plan_reviewed(request, opportunity, target, card_request, manual_warnings, context):
    risk, risk_warnings = await _manual_risk_settings(request)
    warnings = [*(manual_warnings or []), *risk_warnings]
    opportunity, error = await _review_manual_opportunity(request, opportunity, risk, context)
    if error:
        return opportunity, risk, None, AstroPairPlan(
            opportunity_id=opportunity.id, symbol=opportunity.symbol, can_submit=False,
            blockers=[error], warnings=warnings), "market_validation"
    saved, settings_warnings = await _manual_astro_card_settings(request)
    effective = settings_with_create_overrides(saved.model_copy(update={
        "max_trade_usdt": await default_max_position(request),
    }), card_request)
    plan = ArbMvpPlanner(effective).plan(opportunity, target)
    if symbol_is_excluded(opportunity.symbol, risk):
        warnings.append(_manual_override_warning(f"{opportunity.symbol} 已在全局黑名单"))
    plan.warnings = _unique_warnings([*warnings, *settings_warnings])
    return opportunity, risk, effective, plan, "arb_mvp_mapping"


async def _build_arb_preview(request, opportunity, target, manual_warnings=None):
    context = ManualReview()
    try:
        _, _, _, plan, _ = await _arb_plan_reviewed(
            request, opportunity, target, None, manual_warnings, context)
        if not all(target_credentials(request, target)):
            plan.blockers.append("该 arb-mvp 档位尚未配置")
            plan.can_submit = False
        return plan
    finally:
        context.log("arb_mvp_manual_preview_timing", opportunity.symbol)


async def _evaluate_card_spot_exit_gate(
    request: Request,
    *,
    symbol: str,
    buy_exchange: str,
    buy_market_type: MarketType | str,
    buy_raw_symbol: str | None,
    sell_exchange: str,
    sell_market_type: MarketType | str,
    sell_raw_symbol: str | None,
    buy_dex: str | None = None,
    sell_dex: str | None = None,
    buy_bid: float | None = None,
    buy_ask: float | None = None,
    sell_bid: float | None = None,
    sell_ask: float | None = None,
    buy_price_multiplier: float | None = None,
    sell_price_multiplier: float | None = None,
    buy_market: MarketSnapshot | None = None,
    sell_market: MarketSnapshot | None = None,
) -> tuple[bool, list[str], str]:
    """统一评估建卡路径（运行卡/暂停卡预览/确认）的现货平仓退路门禁。

    返回 `(spot_exit_blocked, warnings, block_detail)`；探针超时且无规则时 fail-open 附 warning。
    """
    b_mt = buy_market_type.value if isinstance(buy_market_type, MarketType) else str(buy_market_type).strip().lower()
    s_mt = sell_market_type.value if isinstance(sell_market_type, MarketType) else str(sell_market_type).strip().lower()
    if b_mt != MarketType.SPOT.value and s_mt != MarketType.SPOT.value:
        return False, [], ""

    open_gate = getattr(request.app.state, "exchange_open_gate", None)
    if open_gate is None:
        return False, [], ""

    b_ex = _normalize_leverage_exchange(buy_exchange)
    s_ex = _normalize_leverage_exchange(sell_exchange)
    b_raw_hint = buy_raw_symbol.strip() if isinstance(buy_raw_symbol, str) and buy_raw_symbol.strip() else None
    s_raw_hint = sell_raw_symbol.strip() if isinstance(sell_raw_symbol, str) and sell_raw_symbol.strip() else None
    if b_mt == MarketType.SPOT.value and b_ex == "okx" and b_raw_hint:
        b_raw_hint = _normalize_okx_spot_inst_id(b_raw_hint)
    if s_mt == MarketType.SPOT.value and s_ex == "okx" and s_raw_hint:
        s_raw_hint = _normalize_okx_spot_inst_id(s_raw_hint)

    snapshot_store = getattr(request.app.state, "snapshot_store", None)
    b_mkt = buy_market
    s_mkt = sell_market
    if snapshot_store is not None and (b_mkt is None or s_mkt is None):
        try:
            sym_up = normalize_pair_spread_symbol(symbol)
        except ValueError:
            sym_up = symbol.strip().upper()
        get_all_fn = getattr(snapshot_store, "get_all_markets", None)
        all_markets = get_all_fn() if callable(get_all_fn) else snapshot_store.get_markets()
        b_fallback: MarketSnapshot | None = None
        s_fallback: MarketSnapshot | None = None
        for m in all_markets:
            m_ex = m.exchange.lower()
            m_mt = m.market_type.value
            m_raw_up = m.raw_symbol.upper()
            if m_mt == MarketType.SPOT.value and m_ex == "okx":
                m_raw_up = _normalize_okx_spot_inst_id(m_raw_up)
            if b_mkt is None and m_ex == b_ex and m_mt == b_mt:
                if b_raw_hint and m_raw_up == b_raw_hint.upper():
                    b_mkt = m
                elif m.symbol.upper() == sym_up:
                    b_fallback = m
            if s_mkt is None and m_ex == s_ex and m_mt == s_mt:
                if s_raw_hint and m_raw_up == s_raw_hint.upper():
                    s_mkt = m
                elif m.symbol.upper() == sym_up:
                    s_fallback = m
            if b_mkt is not None and s_mkt is not None:
                break
        if b_mkt is None:
            b_mkt = b_fallback
        if s_mkt is None:
            s_mkt = s_fallback

    b_raw = b_raw_hint or (b_mkt.raw_symbol if b_mkt is not None else None)
    s_raw = s_raw_hint or (s_mkt.raw_symbol if s_mkt is not None else None)
    if b_mt == MarketType.SPOT.value and b_ex == "okx" and b_raw:
        b_raw = _normalize_okx_spot_inst_id(b_raw)
    if s_mt == MarketType.SPOT.value and s_ex == "okx" and s_raw:
        s_raw = _normalize_okx_spot_inst_id(s_raw)

    probe_degraded = False
    buy_probe = None
    sell_probe = None
    try:
        buy_probe, sell_probe = await open_gate.probe_route_live(
            buy_exchange=b_ex,
            buy_market_type=b_mt,
            buy_raw_symbol=b_raw,
            sell_exchange=s_ex,
            sell_market_type=s_mt,
            sell_raw_symbol=s_raw,
            buy_dex=buy_dex or (b_mkt.dex if b_mkt is not None else None),
            sell_dex=sell_dex or (s_mkt.dex if s_mkt is not None else None),
            timeout_seconds=1.2,
        )
    except Exception:  # noqa: BLE001 - 探针异常降级至缓存规则或 fail-open
        probe_degraded = True

    report = open_gate.evaluate_route(
        buy_exchange=b_ex,
        buy_market_type=b_mt,
        buy_raw_symbol=b_raw,
        buy_ask=buy_ask,
        sell_exchange=s_ex,
        sell_market_type=s_mt,
        sell_raw_symbol=s_raw,
        sell_bid=sell_bid,
        buy_bid=buy_bid,
        sell_ask=sell_ask,
        buy_price_multiplier=buy_price_multiplier,
        sell_price_multiplier=sell_price_multiplier,
        buy_market=b_mkt,
        sell_market=s_mkt,
        buy_dex=buy_dex or (b_mkt.dex if b_mkt is not None else None),
        sell_dex=sell_dex or (s_mkt.dex if s_mkt is not None else None),
        buy_probe=buy_probe,
        sell_probe=sell_probe,
        include_volatile_warning=False,
    )

    warnings: list[str] = []
    if report.spot_exit_blocked:
        spot_details: list[str] = []
        for exit_leg in (report.buy_exit_leg, report.sell_exit_leg):
            if exit_leg is not None and exit_leg.market_type == MarketType.SPOT.value and exit_leg.state == "blocked":
                spot_details.append(f"{exit_leg.exchange} {exit_leg.raw_symbol} {exit_leg.title}（{exit_leg.detail}）")
        detail = "；".join(spot_details) or report.block_summary()
        warnings.append(f"⛔ 现货平仓退路受限：{detail}")
        return True, warnings, detail

    for exit_leg in (report.buy_exit_leg, report.sell_exit_leg):
        if exit_leg is None or exit_leg.market_type != MarketType.SPOT.value:
            continue
        if exit_leg.state == "tight":
            warnings.append(f"⚠ 现货平仓退路贴近限价墙：{exit_leg.exchange} {exit_leg.raw_symbol} {exit_leg.detail}")
        elif exit_leg.limit_price is not None and exit_leg.reference_price is None:
            warnings.append(
                f"⚠ 现货平仓限价核验缺盘口参考价（{exit_leg.exchange} {exit_leg.raw_symbol} "
                f"限价 {exit_leg.limit_price:g}），暂无法确认与盘口距离，建卡前请人工复核"
            )

    # 探针超时且无静态规则时 fail-open 并附带提醒，绝不破坏离线单测
    need_probe_missing_warn = probe_degraded
    if not need_probe_missing_warn:
        if b_mt == MarketType.SPOT.value and b_ex in {"bybit", "okx"} and buy_probe is None and open_gate.get_rule(b_ex, MarketType.SPOT, b_raw) is None:
            need_probe_missing_warn = True
        if s_mt == MarketType.SPOT.value and s_ex in {"bybit", "okx"} and sell_probe is None and open_gate.get_rule(s_ex, MarketType.SPOT, s_raw) is None:
            need_probe_missing_warn = True
    if need_probe_missing_warn:
        warnings.append("现货限价实时探针暂不可用，已降级放行；请建卡前人工核对现货限价保护带")

    return False, warnings, ""


async def _create_arb_card(request, opportunity, card_request, manual_warnings=None):
    target = card_request.target
    started = time.monotonic()
    context = ManualReview()
    result = AstroAlertActionResult(enabled=True, status="failed",
                                   action=f"arb_mvp_{'paper' if target == 'arb_paper' else 'live'}_add",
                                   message="arb-mvp 建卡失败")
    pair_name = None
    try:
        url, key = target_credentials(request, target)
        if not url or not key:
            result = result.model_copy(update={"enabled": False, "status": "disabled", "message": "该 arb-mvp 档位尚未配置"})
            return result
        reviewed, risk, effective, plan, failure_action = await _arb_plan_reviewed(
            request, opportunity, target, card_request, manual_warnings, context)
        if not plan.can_submit:
            result = result.model_copy(update={"status": "skipped", "action": failure_action,
                                              "message": "；".join(plan.blockers), "warnings": plan.warnings})
            return result
        spot_blocked, spot_warnings, spot_detail = await _evaluate_card_spot_exit_gate(
            request,
            symbol=reviewed.symbol,
            buy_exchange=reviewed.buy_exchange,
            buy_market_type=reviewed.buy_market_type,
            buy_raw_symbol=reviewed.buy_raw_symbol,
            sell_exchange=reviewed.sell_exchange,
            sell_market_type=reviewed.sell_market_type,
            sell_raw_symbol=reviewed.sell_raw_symbol,
            buy_dex=reviewed.buy_dex,
            sell_dex=reviewed.sell_dex,
            buy_bid=reviewed.buy_bid,
            buy_ask=reviewed.buy_ask,
            sell_bid=reviewed.sell_bid,
            sell_ask=reviewed.sell_ask,
            buy_price_multiplier=reviewed.buy_price_multiplier,
            sell_price_multiplier=reviewed.sell_price_multiplier,
        )
        if spot_blocked:
            raise HTTPException(
                status_code=422,
                detail=f"现货平仓退路受限，禁止直接创建运行卡：{spot_detail}",
            )
        pair_name = plan.pair["name"]
        warnings = [*spot_warnings, *plan.warnings]
        try:
            depth_failure = await _validate_order_book_before_create(request, reviewed, risk, effective, context)
            if depth_failure is not None:
                warnings.append(_manual_override_warning(_format_depth_validation_message(depth_failure)))
        except Exception:
            warnings.append(_manual_override_warning("订单簿深度检查失败"))
        if card_request.save_as_default:
            try:
                await _settings_repo(request).set_arb_mvp_default_max_position_usd(effective.max_trade_usdt)
            except Exception:
                warnings.append("保存 arb-mvp 默认最大持仓失败，本次仍使用当前参数")
        added = await ArbMvpClient(url, key).add_pair(plan.pair)
        result = result.model_copy(update={"status": "created" if added.success else "failed",
                                          "message": added.message, "pair_name": pair_name, "pair_type": "FF",
                                          "warnings": _unique_warnings(warnings)})
        return result
    finally:
        logger.info("arb_mvp_create target=%s pair=%s result=%s elapsed_ms=%.1f",
                    target, pair_name, result.status, (time.monotonic() - started) * 1000)


@router.get("/preview/{opportunity_id}", response_model=AstroPairPlan)
async def preview_astro_pair(
    opportunity_id: str, request: Request, target: CardTarget = "astro",
    futures_card_type: AstroFuturesCardType | None = None,
) -> AstroPairPlan:
    opportunity = _find_opportunity(request, opportunity_id)
    if target != "astro":
        return await _build_arb_preview(request, opportunity, target)
    return await _build_astro_preview(request, opportunity, futures_card_type=futures_card_type)


@router.post("/instrument/preview", response_model=AstroPairPlan)
async def preview_astro_instrument_pair(
    route: AstroInstrumentPreviewRequest,
    request: Request,
    target: CardTarget = "astro",
) -> AstroPairPlan:
    opportunity, warnings = await _find_instrument_opportunity(request, route)
    if target != "astro":
        return await _build_arb_preview(request, opportunity, target, warnings)
    return await _build_astro_preview(request, opportunity, warnings, route, route.futures_card_type)


async def _create_astro_card(
    request: Request,
    opportunity: Opportunity,
    card_request: AstroCardCreateRequest | None,
    manual_warnings: list[str] | None = None,
) -> AstroAlertActionResult:
    if card_request is not None and card_request.target != "astro":
        return await _create_arb_card(request, opportunity, card_request, manual_warnings)
    context = ManualReview()
    try:
        return await _create_astro_card_reviewed(request, opportunity, card_request, manual_warnings, context)
    finally:
        context.log("astro_manual_create_timing", opportunity.symbol)


async def _create_astro_card_reviewed(
    request: Request,
    opportunity: Opportunity,
    card_request: AstroCardCreateRequest | None,
    manual_warnings: list[str] | None,
    manual_review: ManualReview,
) -> AstroAlertActionResult:
    risk_settings, risk_warnings = await _manual_risk_settings(request)
    warnings = [*(manual_warnings or []), *risk_warnings]
    opportunity, review_error = await _review_manual_opportunity(request, opportunity, risk_settings, manual_review)
    if review_error is not None:
        return AstroAlertActionResult(
            enabled=request.app.state.settings.astro_manual_card_create,
            status="failed",
            action="market_validation",
            message=review_error,
            warnings=_unique_warnings(warnings),
        )
    # #T071: 无论 identity_enforced 与否，先做 O(1) 只读死卡与 72h 退市阻断，避免先触发实时探针 REST 或 save_as_default 写库
    early_open_gate = getattr(request.app.state, "exchange_open_gate", None)
    early_gate_mon = getattr(request.app.state, "astro_card_gate_monitor", None)
    early_cex_blockers = find_unsupported_astro_cex_non_usdt_perp_blockers(
        buy_exchange=opportunity.buy_exchange,
        buy_market_type=opportunity.buy_market_type,
        buy_raw_symbol=opportunity.buy_raw_symbol,
        sell_exchange=opportunity.sell_exchange,
        sell_market_type=opportunity.sell_market_type,
        sell_raw_symbol=opportunity.sell_raw_symbol,
    )
    if early_cex_blockers:
        return AstroAlertActionResult(
            enabled=request.app.state.settings.astro_manual_card_create,
            status="skipped",
            action="blocked",
            message="；".join(early_cex_blockers),
            warnings=_unique_warnings(warnings),
        )
    early_delist_blocked, early_delist_reason = check_cached_route_delist_block(
        buy_exchange=opportunity.buy_exchange,
        buy_market_type=opportunity.buy_market_type,
        buy_raw_symbol=opportunity.buy_raw_symbol,
        sell_exchange=opportunity.sell_exchange,
        sell_market_type=opportunity.sell_market_type,
        sell_raw_symbol=opportunity.sell_raw_symbol,
        symbol=opportunity.symbol,
        buy_dex=opportunity.buy_dex,
        sell_dex=opportunity.sell_dex,
        open_gate_index=early_open_gate,
        astro_card_gate_monitor=early_gate_mon,
    )
    if early_delist_blocked and early_delist_reason:
        return AstroAlertActionResult(
            enabled=request.app.state.settings.astro_manual_card_create,
            status="skipped",
            action="blocked",
            message=f"合约临近下架/交割，已阻断建卡：{early_delist_reason}",
            warnings=_unique_warnings(warnings),
        )
    if opportunity.identity_enforced:
        validation_plan = AstroPairPlanner().plan(
            opportunity,
            allow_manual_override=True,
            open_gate_index=early_open_gate,
            astro_card_gate_monitor=early_gate_mon,
        )
        if not validation_plan.can_submit:
            return AstroAlertActionResult(
                enabled=request.app.state.settings.astro_manual_card_create,
                status="skipped",
                action="market_validation",
                message="；".join(validation_plan.blockers),
                warnings=_unique_warnings(warnings),
            )
    spot_blocked, spot_warnings, spot_detail = await _evaluate_card_spot_exit_gate(
        request,
        symbol=opportunity.symbol,
        buy_exchange=opportunity.buy_exchange,
        buy_market_type=opportunity.buy_market_type,
        buy_raw_symbol=opportunity.buy_raw_symbol,
        sell_exchange=opportunity.sell_exchange,
        sell_market_type=opportunity.sell_market_type,
        sell_raw_symbol=opportunity.sell_raw_symbol,
        buy_dex=opportunity.buy_dex,
        sell_dex=opportunity.sell_dex,
        buy_bid=opportunity.buy_bid,
        buy_ask=opportunity.buy_ask,
        sell_bid=opportunity.sell_bid,
        sell_ask=opportunity.sell_ask,
        buy_price_multiplier=opportunity.buy_price_multiplier,
        sell_price_multiplier=opportunity.sell_price_multiplier,
    )
    if spot_blocked:
        raise HTTPException(
            status_code=422,
            detail=f"现货平仓退路受限，禁止直接创建运行卡：{spot_detail}",
        )
    if spot_warnings:
        warnings = [*spot_warnings, *warnings]
    if symbol_is_excluded(opportunity.symbol, risk_settings):
        warnings.append(
            _manual_override_warning(f"{opportunity.symbol} 已在全局黑名单")
        )
    settings_repo = _optional_settings_repo(request)
    saved_settings, settings_warnings = await _manual_astro_card_settings(request)
    warnings.extend(settings_warnings)
    effective_settings = settings_with_create_overrides(saved_settings, card_request)
    settings_for_service = saved_settings if not settings_warnings else None
    if card_request is not None and card_request.save_as_default:
        requested_default_settings = effective_settings
        open_gate = getattr(request.app.state, "exchange_open_gate", None)
        ex_cap = (
            open_gate.resolve_opportunity_max_leverage(opportunity).effective_max_leverage
            if open_gate is not None
            else None
        )
        # 前端建卡弹窗会用预览返回的钳位后 leverage 回填表单；避免勾选「保存为默认」时把单币低上限覆写全局设置。
        if (
            ex_cap is not None
            and card_request.leverage is not None
            and saved_settings.leverage > ex_cap
            and card_request.leverage == ex_cap
        ):
            requested_default_settings = effective_settings.model_copy(
                update={"leverage": saved_settings.leverage}
            )
        if settings_repo is not None:
            try:
                await settings_repo.set_astro_card_settings(requested_default_settings)
                settings_for_service = requested_default_settings
            except Exception:  # noqa: BLE001 - the requested card can still be created.
                warnings.append(
                    _manual_override_warning(
                        "保存 Astro 默认建卡设置失败，本次卡片仍使用当前填写的参数"
                    )
                )
        else:
            settings_for_service = requested_default_settings
    service = getattr(request.app.state, "astro_alert_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Astro submit service is not ready")
    if hasattr(service, "card_settings") and settings_for_service is not None:
        service.card_settings = settings_for_service
    async def check_depth():
        depth_failure = await _validate_order_book_before_create(
            request, opportunity, risk_settings, effective_settings, manual_review,
        )
        if depth_failure is not None:
            warnings.append(
                _manual_override_warning(_format_depth_validation_message(depth_failure))
            )

    result = await service.handle_manual_create(
        opportunity,
        card_request,
        card_settings=effective_settings,
        manual_review=manual_review,
        depth_check=check_depth,
    )
    return result.model_copy(
        update={
            "warnings": _unique_warnings([
                *result.warnings,
                *warnings,
            ])
        }
    )


@router.post("/opportunities/{opportunity_id}/card", response_model=AstroAlertActionResult)
async def create_astro_card_from_opportunity(
    opportunity_id: str,
    request: Request,
    card_request: AstroCardCreateRequest | None = None,
) -> AstroAlertActionResult:
    opportunity = _find_opportunity(request, opportunity_id)
    return await _create_astro_card(request, opportunity, card_request)


@router.post("/instrument/card", response_model=AstroAlertActionResult)
async def create_astro_card_from_instrument(
    payload: AstroInstrumentCardCreateRequest,
    request: Request,
) -> AstroAlertActionResult:
    opportunity, warnings = await _find_instrument_opportunity(request, payload.route)
    allowed_drift_pct = max(0.02, abs(payload.expected_open_spread_pct) * 0.1)
    actual_drift_pct = abs(opportunity.open_spread_pct - payload.expected_open_spread_pct)
    if actual_drift_pct > allowed_drift_pct:
        warnings.append(
            _manual_override_warning(
                "预览后可成交价差变化过大："
                f"预览 {payload.expected_open_spread_pct:+.3f}%，"
                f"当前 {opportunity.open_spread_pct:+.3f}%"
            )
        )
    return await _create_astro_card(request, opportunity, payload.card, warnings)


async def _instrument_card_plan(request: Request, route: AstroInstrumentRouteRequest, *, for_update: bool = False):
    opportunity, _ = await _find_instrument_opportunity(request, route)
    if for_update:
        # Threshold changes can trigger immediate execution. Retain the live review
        # for writes and use the reviewed quote for the immediate-opening warning.
        risk, _ = await _manual_risk_settings(request)
        opportunity, error = await _review_manual_opportunity(request, opportunity, risk, ManualReview())
        if error:
            raise HTTPException(status_code=422, detail=error)
        if opportunity.identity_enforced:
            validation = opportunity.validation
            if (
                validation is None
                or not validation.capabilities.manual_card
                or utc(validation.expires_at) <= datetime.now(UTC)
            ):
                validation_service = _resolve_validation_service(request)
                validation_mode = getattr(
                    getattr(validation_service, "settings", None), "mode", "shadow"
                )
                raise HTTPException(
                    status_code=422,
                    detail=format_manual_card_blockers(validation, mode=validation_mode),
                )

    # Existing cards are identified by their two markets, independent of entry thresholds.
    bases = _future_pair_bases(opportunity)
    pair = {"type": "FR" if bases else str(opportunity.type),
            "name": "-".join(bases) if bases else _base_name(opportunity.symbol)}
    if opportunity.buy_market_type == MarketType.FUTURE and opportunity.sell_market_type == MarketType.SPOT:
        pair["type"] = "FS"
    for exchange_key, dex_key, exchange, market_type, raw, dex in (
        ("buyEx", "aHlDex", opportunity.buy_exchange, opportunity.buy_market_type, opportunity.buy_raw_symbol, opportunity.buy_dex),
        ("sellEx", "bHlDex", opportunity.sell_exchange, opportunity.sell_market_type, opportunity.sell_raw_symbol, opportunity.sell_dex),
    ):
        exchange_id = astro_exchange_id(exchange, market_type, raw, opportunity.symbol)
        pair[exchange_key] = exchange_id
        if exchange_id == "hl":
            if not raw:
                raise HTTPException(status_code=422, detail="HL 市场缺少原始合约标识")
            raw_dex, separator, _ = raw.partition(":")
            if separator and dex and raw_dex.lower() != dex.lower():
                raise HTTPException(status_code=422, detail="HL 原始合约与 DEX 不一致")
            pair[dex_key] = dex or (raw_dex if separator else "main")
    # Existing GC cards remain addressable after Gate stops listing a market.
    variants = [dict(pair, buyEx=buy, sellEx=sell)
                for buy, sell in astro_pair_route_variants(pair, hl_gc_supported=True)]
    if not variants:
        raise HTTPException(status_code=422, detail="无法规划卡片路线")
    return opportunity, pair, variants


async def _list_instrument_cards(request: Request) -> list[dict]:
    try:
        return await _astro_client(request).list_pairs()
    except AstroClientError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


async def _matching_instrument_cards(request: Request, variants: list[dict]) -> list[dict]:
    pairs = await _list_instrument_cards(request)
    return [pair for pair in pairs if any(_same_logical_route(pair, variant) for variant in variants)]


def _card_threshold_pct(card: dict, field: str) -> float | None:
    try:
        value = position_to_pct(card[field], card["type"], regression_value=card.get("regressionValue"),
                                rate_multiply=card.get("rateMultiply"))
        return value if isfinite(value) else None
    except (KeyError, ValueError, ArithmeticError):
        return None


def _card_details(card: dict) -> dict:
    return {
        "card_id": card.get("id"), "pair_name": card.get("name"), "pair_type": card.get("type"),
        "buy_ex": card.get("buyEx"), "sell_ex": card.get("sellEx"),
        "status": card.get("status"), "disable_open": card.get("disableOpen"),
        "open_position": str(card["openPosition"]) if card.get("openPosition") is not None else None,
        "close_position": str(card["closePosition"]) if card.get("closePosition") is not None else None,
        "open_spread_pct": _card_threshold_pct(card, "openPosition"),
        "close_spread_pct": _card_threshold_pct(card, "closePosition"),
        "regression_value": card.get("regressionValue"), "rate_multiply": card.get("rateMultiply"),
    }


@router.post("/instrument/card/lookup")
async def lookup_astro_instrument_card(route: AstroInstrumentRouteRequest, request: Request) -> dict:
    _, _, variants = await _instrument_card_plan(request, route)
    all_pairs = await _list_instrument_cards(request)
    pairs = [pair for pair in all_pairs if any(_same_logical_route(pair, variant) for variant in variants)]
    other_dex_cards = [
        {
            "pair_name": card.get("name"), "buy_ex": card.get("buyEx"), "sell_ex": card.get("sellEx"),
            "buy_dex": (card.get("aEffectiveHlDex") or card.get("aHlDex") or "main")
                       if card.get("buyEx") in {"hl", "gc-hl"} else None,
            "sell_dex": (card.get("bEffectiveHlDex") or card.get("bHlDex") or "main")
                        if card.get("sellEx") in {"hl", "gc-hl"} else None,
            "open_spread_pct": _card_threshold_pct(card, "openPosition"),
            "close_spread_pct": _card_threshold_pct(card, "closePosition"),
            "status": card.get("status"),
        }
        for card in all_pairs
        if any(_same_logical_exchange_route(card, variant) and not _same_logical_route(card, variant) for variant in variants)
    ]
    matches = [_card_details(card) for card in pairs]
    detail = matches[0] if len(matches) == 1 else _card_details({})
    return {
        **detail, "pair_id": detail["card_id"], "found": bool(matches), "count": len(matches),
        "matches": matches, "other_dex_cards": other_dex_cards,
    }


@router.post("/instrument/card/update", response_model=AstroAlertActionResult)
async def update_astro_instrument_card(payload: AstroInstrumentCardUpdateRequest, request: Request):
    settings = request.app.state.settings
    if not settings.astro_manual_card_create or settings.astro_dry_run_only:
        return AstroAlertActionResult(enabled=settings.astro_manual_card_create, status="disabled",
                                      action="update", message="人工建卡未启用或处于 dry-run，未修改 Astro")
    service = getattr(request.app.state, "astro_alert_service", None)
    if service is None or not hasattr(service, "pair_lock"):
        raise HTTPException(status_code=503, detail="Astro 建卡锁未就绪")
    opportunity, planned, variants = await _instrument_card_plan(request, payload.route, for_update=True)
    async with service.pair_lock(str(planned["name"])):
        pairs = await _matching_instrument_cards(request, variants)
        if payload.card_id is not None:
            pairs = [pair for pair in pairs if pair.get("id") == payload.card_id]
        if not pairs:
            raise HTTPException(status_code=404, detail="未找到对应卡片")
        if len(pairs) != 1:
            raise HTTPException(status_code=409, detail="找到多条对应卡片，请明确路线后重试")
        pair = pairs[0]
        for field, expected in (("openPosition", payload.expected_open_position),
                                ("closePosition", payload.expected_close_position)):
            if expected is not None:
                try:
                    matches = Decimal(str(pair.get(field))) == Decimal(expected)
                except InvalidOperation:
                    matches = False
                if not matches:
                    raise HTTPException(status_code=409, detail="卡片已被修改，请刷新")
        if is_ratio_pair_type(pair.get("type")):
            if parse_positive_decimal(pair.get("regressionValue")) is None:
                raise HTTPException(status_code=422, detail="比值卡缺少有效回归基准，请在 Astro 网页修改")
            if parse_rate_multiply(pair.get("rateMultiply")) is None:
                raise HTTPException(status_code=422, detail="比值卡倍率无效，请在 Astro 网页修改")
        try:
            opening, closing, *_ = AstroPairPlanner().position_thresholds(
                opportunity, thresholds=payload, pair_type_override=pair["type"],
                regression_value=pair.get("regressionValue"), rate_multiply=pair.get("rateMultiply"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        updated = dict(pair, openPosition=opening, closePosition=closing)
        before = f"{pair.get('openPosition')}/{pair.get('closePosition')}"
        after = f"{opening}/{closing}"
        client = _astro_client(request)
        try:
            await client.update_pair(normalize_astro_update_payload(updated))
        except AstroClientError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        try:
            recheck_pairs = await asyncio.wait_for(client.list_pairs(), timeout=8.0)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail=f"Astro 返回成功但写后回查失败（WRITE_OUTCOME_UNKNOWN: {type(exc).__name__}），请刷新核实真实状态，勿盲重试",
            ) from exc
        recheck_card = next((p for p in recheck_pairs if str(p.get("id") or "") == str(pair.get("id") or "")), None)
        if recheck_card is None:
            raise HTTPException(status_code=502, detail="Astro 返回成功但写后回查未找到目标卡片，请刷新核实真实状态")
        mismatches = find_astro_update_mismatches(updated, recheck_card, target_keys=("openPosition", "closePosition"))
        if mismatches:
            raise HTTPException(
                status_code=409,
                detail=f"Astro 接口返回成功但配置未生效或被上游改写：{'；'.join(mismatches)}，请前往 Astro 后台核查",
            )
        card_update_logger.info("astro_card_update pair=%s before=%s after=%s", pair["name"], before, after)
        warnings = (["当前价差已达到开仓线，修改后可能立即开仓"]
                    if payload.open_spread_pct <= opportunity.open_spread_pct else [])
        return AstroAlertActionResult(enabled=True, status="updated", action="update",
                                      pair_name=pair["name"], pair_type=pair["type"],
                                      message=f"开仓/平仓阈值 {before} → {after}", warnings=warnings)


class AstroDraftCreateRequest(BaseModel):
    plan: dict | None = None
    plan_b64: str | None = None


class AstroStepOpenTierInput(BaseModel):
    label: Literal["T1", "T2", "T3"] | None = None
    open_pct: float
    weight_pct: float = Field(..., gt=0, le=100)


class AstroDraftPreviewRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=40)
    pair_type: Literal["FF", "SF", "FR"] = "FR"
    pair_name: str = Field(..., min_length=1, max_length=60)
    buy_exchange: str = Field(..., min_length=1, max_length=32)
    sell_exchange: str = Field(..., min_length=1, max_length=32)
    card_variant: Literal["non_gc", "gc"] = "non_gc"
    open_spread_pct: float
    close_spread_pct: float
    max_trade_usdt: float
    min_notional: float
    max_notional: float
    leverage: int = Field(default=1, ge=1, le=50)
    disable_close: bool = False
    strategy_intent: Literal["SPREAD_REVERSION", "REVERSE_FUNDING_CAPTURE"] = "SPREAD_REVERSION"
    buy_raw_symbol: str | None = None
    sell_raw_symbol: str | None = None
    buy_market_type: Literal["spot", "future"] | None = None
    sell_market_type: Literal["spot", "future"] | None = None
    buy_hl_dex: str | None = None
    sell_hl_dex: str | None = None
    regression_value: str | None = None
    rate_multiply: str | None = None
    signal_id: str | None = None
    deadline_ms: int | None = None
    step_open_tiers: list[AstroStepOpenTierInput] | None = None


class AstroDraftConfirmRequest(BaseModel):
    confirm_pair_name: str
    expected_action: Literal["CREATE_PAUSED", "UPDATE_PAUSED_EMPTY"] | None = None
    deadline_ms: int | None = None
    no_deadline_confirmed: bool = False
    force_reload_ack: bool = False
    force_spot_exit_risk_ack: bool = False
    dry_run: bool = False


_MULTIPLIER_PREFIX_RE = re.compile(r"^(10+)(?=[A-Z])")
_DRAFT_RATE_LIMIT_MAX_BUCKETS = 512


def _admit_draft_rate(request: Request, bucket: str, limit: int = 30) -> None:
    """对写库与预览接口执行有界 60 秒滑动窗口限频，防止高频打爆 SQLite 与 Astro API。"""
    store: dict[str, deque[float]] | None = getattr(request.app.state, "_astro_draft_rate_buckets", None)
    if store is None:
        store = {}
        request.app.state._astro_draft_rate_buckets = store
    identity = getattr(request.state, "auth_session_hash", None) or client_ip(request) or "anon"
    key = f"{bucket}:{identity}"
    now = time.time()
    cutoff = now - 60.0
    for stale in [k for k, dq in store.items() if not dq or dq[-1] <= cutoff]:
        del store[stale]
    if key not in store and len(store) >= _DRAFT_RATE_LIMIT_MAX_BUCKETS:
        oldest_key = min(store, key=lambda k: store[k][-1])
        del store[oldest_key]
    dq = store.setdefault(key, deque())
    while dq and dq[0] <= cutoff:
        dq.popleft()
    if len(dq) >= limit:
        raise HTTPException(status_code=429, detail=f"草案接口请求过于频繁（每分钟上限 {limit} 次），请稍后再试")
    dq.append(now)


def _norm_exchange_for_lookup(raw_ex: str) -> str:
    return _normalize_leverage_exchange(raw_ex)


def _has_multiplier_prefix_mismatch(pair_name: str, buy_raw: str | None, sell_raw: str | None) -> bool:
    left_base = _raw_base_name(buy_raw)
    right_base = _raw_base_name(sell_raw)
    if (not left_base or not right_base) and "-" in pair_name:
        parts = [p.strip().upper() for p in pair_name.split("-", 1)]
        left_base = left_base or parts[0]
        right_base = right_base or parts[1]
    if not left_base or not right_base or left_base == right_base:
        return False
    m_left = _MULTIPLIER_PREFIX_RE.match(left_base)
    m_right = _MULTIPLIER_PREFIX_RE.match(right_base)
    return (m_left.group(1) if m_left else "") != (m_right.group(1) if m_right else "")


async def _shielded_persist(coro: Awaitable[Any], label: str) -> None:
    """在 CancelledError/二次取消下用 asyncio.shield 独立保护 unknown 落盘，防止双表残留 submitting/pending。"""
    task = asyncio.ensure_future(coro)

    def _on_done(done: asyncio.Future[Any]) -> None:
        if not done.cancelled():
            exc = done.exception()
            if exc is not None:
                logger.error("Shielded persist failed (%s): %s", label, exc)

    task.add_done_callback(_on_done)
    try:
        await asyncio.shield(task)
    except BaseException:
        logger.warning("Shielded persist interrupted (%s); keeping write task alive", label)


def _draft_store(request: Request) -> AstroDraftStore:
    store = getattr(request.app.state, "astro_draft_store", None)
    if store is None:
        store = AstroDraftStore(db=getattr(request.app.state, "db", None))
        request.app.state.astro_draft_store = store
    return store


async def preview_paused_draft(
    request: Request,
    body: AstroDraftPreviewRequest,
    *,
    source: Literal["web_session", "mobile_p256", "mobile_session_direct"],
) -> dict[str, Any]:
    """权威重算人工微调后的暂停态 Astro 草案，实时查重返回 CREATE_PAUSED / UPDATE_PAUSED_EMPTY 或 409 冲突阻断。"""
    settings = request.app.state.settings
    max_lev = int(getattr(settings, "mobile_max_leverage", 10))
    client = _astro_client(request)
    astro_alert_service = getattr(request.app.state, "astro_alert_service", None)

    # 0) 显式阻断反向 SF（买合约卖现货），禁止静默按 buy_mt=spot 颠倒双腿
    if body.pair_type == "SF" and (body.buy_market_type == "future" or body.sell_market_type == "spot"):
        raise HTTPException(
            status_code=422,
            detail="反向 SF（买合约卖现货）暂不支持半自动建暂停卡，请在 Astro 原生核实底仓后配置 FS",
        )

    # 0.5) 从实时快照与身份核验服务反查双腿 price_multiplier 与 _requires_fr / manual_card 门禁
    live_reg: Decimal | None = None
    snapshot_store = getattr(request.app.state, "snapshot_store", None)
    validation_service = _resolve_validation_service(request)
    validation_mode = getattr(
        getattr(validation_service, "settings", None), "mode", "shadow"
    )
    buy_ex_norm = _norm_exchange_for_lookup(body.buy_exchange)
    sell_ex_norm = _norm_exchange_for_lookup(body.sell_exchange)
    expected_buy_mt = MarketType.SPOT if body.pair_type == "SF" else MarketType.FUTURE
    expected_sell_mt = MarketType.FUTURE
    matched_opp: Opportunity | None = None
    buy_mkt = None
    sell_mkt = None
    if snapshot_store is None:
        if validation_service is not None:
            raise HTTPException(
                status_code=422,
                detail="实时行情快照服务未就绪，无法完成 manual_card 身份与盘口核验，已阻断半自动预览建卡",
            )
    else:
        try:
            sym_up = normalize_pair_spread_symbol(body.symbol)
        except ValueError:
            sym_up = body.symbol.strip().upper()
        req_buy_hl_dex = (
            (
                body.buy_hl_dex.strip().lower()
                if (body.buy_hl_dex and body.buy_hl_dex.strip())
                else (
                    body.buy_raw_symbol.split(":", 1)[0].strip().lower()
                    if (body.buy_raw_symbol and ":" in body.buy_raw_symbol)
                    else "main"
                )
            )
            if buy_ex_norm == "hyperliquid"
            else None
        )
        req_sell_hl_dex = (
            (
                body.sell_hl_dex.strip().lower()
                if (body.sell_hl_dex and body.sell_hl_dex.strip())
                else (
                    body.sell_raw_symbol.split(":", 1)[0].strip().lower()
                    if (body.sell_raw_symbol and ":" in body.sell_raw_symbol)
                    else "main"
                )
            )
            if sell_ex_norm == "hyperliquid"
            else None
        )
        for opp in snapshot_store.get_opportunities():
            if opp.symbol.upper() != sym_up:
                continue
            if opp.buy_exchange.lower() != buy_ex_norm or opp.sell_exchange.lower() != sell_ex_norm:
                continue
            if opp.buy_market_type != expected_buy_mt or opp.sell_market_type != expected_sell_mt:
                continue
            if body.buy_raw_symbol and opp.buy_raw_symbol and opp.buy_raw_symbol != body.buy_raw_symbol:
                continue
            if body.sell_raw_symbol and opp.sell_raw_symbol and opp.sell_raw_symbol != body.sell_raw_symbol:
                continue
            if req_buy_hl_dex is not None:
                opp_buy_dex = (
                    opp.buy_dex.strip().lower()
                    if (opp.buy_dex and opp.buy_dex.strip())
                    else (
                        opp.buy_raw_symbol.split(":", 1)[0].strip().lower()
                        if (opp.buy_raw_symbol and ":" in opp.buy_raw_symbol)
                        else "main"
                    )
                )
                if opp_buy_dex != req_buy_hl_dex:
                    continue
            if req_sell_hl_dex is not None:
                opp_sell_dex = (
                    opp.sell_dex.strip().lower()
                    if (opp.sell_dex and opp.sell_dex.strip())
                    else (
                        opp.sell_raw_symbol.split(":", 1)[0].strip().lower()
                        if (opp.sell_raw_symbol and ":" in opp.sell_raw_symbol)
                        else "main"
                    )
                )
                if opp_sell_dex != req_sell_hl_dex:
                    continue
            matched_opp = opp
            break

        if matched_opp is not None:
            if validation_service is not None:
                risk_settings, _ = await _manual_risk_settings(request)
                matched_opp, review_err = await _review_manual_opportunity(
                    request, matched_opp, risk_settings, ManualReview()
                )
                if review_err is not None:
                    raise HTTPException(status_code=422, detail=review_err)
            if matched_opp.identity_enforced and (
                matched_opp.validation is None
                or not matched_opp.validation.capabilities.manual_card
                or utc(matched_opp.validation.expires_at) <= datetime.now(UTC)
            ):
                raise HTTPException(
                    status_code=422,
                    detail=format_manual_card_blockers(
                        matched_opp.validation, mode=validation_mode
                    ),
                )
            if matched_opp.type == OpportunityType.FF:
                if _requires_fr(matched_opp) and body.pair_type == "FF":
                    raise HTTPException(
                        status_code=422,
                        detail="跨名或存在价格倍率的合约对必须使用 FR 比率卡，禁止选择 FF",
                    )
                live_reg = _fr_regression_value(matched_opp)
                if body.pair_type == "FR" and live_reg is None:
                    raise HTTPException(
                        status_code=422,
                        detail="双腿合约价格倍率缺失或无效，无法锁定 FR regressionValue",
                    )
            scale_bad, scale_ratio = is_price_scale_anomaly(
                matched_opp.buy_bid,
                matched_opp.buy_ask,
                matched_opp.sell_bid,
                matched_opp.sell_ask,
            )
            if scale_bad and scale_ratio is not None:
                b_mid = (matched_opp.buy_bid + matched_opp.buy_ask) * 0.5
                s_mid = (matched_opp.sell_bid + matched_opp.sell_ask) * 0.5
                _, diag = classify_scale_factor(scale_ratio, direction="low" if b_mid < s_mid else "high")
                raise HTTPException(
                    status_code=422,
                    detail=f"双腿归一化价格差 {scale_ratio:.2f}×（{diag}），已阻断半自动暂停卡预览防错仓",
                )
        else:
            all_markets = snapshot_store.get_all_markets()
            buy_mkt = next(
                (
                    m
                    for m in all_markets
                    if m.symbol.upper() == sym_up
                    and m.exchange.lower() == buy_ex_norm
                    and m.market_type == expected_buy_mt
                    and (not body.buy_raw_symbol or m.raw_symbol == body.buy_raw_symbol)
                    and (
                        req_buy_hl_dex is None
                        or (m.dex.strip().lower() if (m.dex and m.dex.strip()) else "main") == req_buy_hl_dex
                    )
                ),
                None,
            )
            sell_mkt = next(
                (
                    m
                    for m in all_markets
                    if m.symbol.upper() == sym_up
                    and m.exchange.lower() == sell_ex_norm
                    and m.market_type == expected_sell_mt
                    and (not body.sell_raw_symbol or m.raw_symbol == body.sell_raw_symbol)
                    and (
                        req_sell_hl_dex is None
                        or (m.dex.strip().lower() if (m.dex and m.dex.strip()) else "main") == req_sell_hl_dex
                    )
                ),
                None,
            )
            if buy_mkt is not None and sell_mkt is not None:
                scale_bad, scale_ratio = is_price_scale_anomaly(
                    buy_mkt.bid,
                    buy_mkt.ask,
                    sell_mkt.bid,
                    sell_mkt.ask,
                )
                if scale_bad and scale_ratio is not None:
                    b_mid = (buy_mkt.bid + buy_mkt.ask) * 0.5
                    s_mid = (sell_mkt.bid + sell_mkt.ask) * 0.5
                    _, diag = classify_scale_factor(scale_ratio, direction="low" if b_mid < s_mid else "high")
                    raise HTTPException(
                        status_code=422,
                        detail=f"双腿归一化价格差 {scale_ratio:.2f}×（{diag}），已阻断半自动暂停卡预览防错仓",
                    )
                if validation_service is not None:
                    candidate_opp = build_directional_opportunity(
                        buy_mkt,
                        sell_mkt,
                        mode="SF" if expected_buy_mt == MarketType.SPOT else "FF",
                        validate_identity=False,
                    )
                    risk_settings, _ = await _manual_risk_settings(request)
                    candidate_opp, review_err = await _review_manual_opportunity(
                        request, candidate_opp, risk_settings, ManualReview()
                    )
                    if review_err is not None:
                        raise HTTPException(status_code=422, detail=review_err)
                    if candidate_opp.identity_enforced and (
                        candidate_opp.validation is None
                        or not candidate_opp.validation.capabilities.manual_card
                        or utc(candidate_opp.validation.expires_at) <= datetime.now(UTC)
                    ):
                        raise HTTPException(
                            status_code=422,
                            detail=format_manual_card_blockers(
                                candidate_opp.validation, mode=validation_mode
                            ),
                        )
                    if candidate_opp.type == OpportunityType.FF:
                        if _requires_fr(candidate_opp) and body.pair_type == "FF":
                            raise HTTPException(
                                status_code=422,
                                detail="跨名或存在价格倍率的合约对必须使用 FR 比率卡，禁止选择 FF",
                            )
                        live_reg = _fr_regression_value(candidate_opp)
                        if body.pair_type == "FR" and live_reg is None:
                            raise HTTPException(
                                status_code=422,
                                detail="双腿合约价格倍率缺失或无效，无法锁定 FR regressionValue",
                            )
                elif expected_buy_mt == MarketType.FUTURE:
                    b_mul = parse_positive_decimal(buy_mkt.symbol_alias_price_multiplier)
                    s_mul = parse_positive_decimal(sell_mkt.symbol_alias_price_multiplier)
                    distinct_bases = _raw_base_name(buy_mkt.raw_symbol) != _raw_base_name(sell_mkt.raw_symbol)
                    if b_mul is not None and s_mul is not None:
                        live_reg = s_mul / b_mul
                    if body.pair_type == "FF" and (distinct_bases or live_reg is None or live_reg != Decimal("1")):
                        raise HTTPException(
                            status_code=422,
                            detail="跨名或存在价格倍率的合约对必须使用 FR 比率卡，禁止选择 FF",
                        )
            elif validation_service is not None:
                raise HTTPException(
                    status_code=422,
                    detail="实时行情快照缺少对应交易腿，无法完成 manual_card 身份与盘口核验，已阻断半自动预览建卡",
                )

    # 离线兜底：即便快照缺失，跨原始名或带连字符异名对也不得使用 FF
    if body.pair_type == "FF":
        rb_left = _raw_base_name(body.buy_raw_symbol)
        rb_right = _raw_base_name(body.sell_raw_symbol)
        if rb_left and rb_right and rb_left != rb_right:
            raise HTTPException(
                status_code=422,
                detail="跨名或存在价格倍率的合约对必须使用 FR 比率卡，禁止选择 FF",
            )
        if "-" in body.pair_name:
            p_left, p_right = (p.strip().upper() for p in body.pair_name.split("-", 1))
            if p_left and p_right and p_left != p_right:
                raise HTTPException(
                    status_code=422,
                    detail="跨名或存在价格倍率的合约对必须使用 FR 比率卡，禁止选择 FF",
                )

    initial_reg = body.regression_value
    if body.pair_type == "FR" and live_reg is not None:
        if initial_reg not in (None, ""):
            req_reg = parse_positive_decimal(initial_reg)
            if req_reg is None or req_reg != live_reg:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"提交的 regression_value({initial_reg}) 与实时合约价格倍率"
                        f"({compact_decimal(live_reg)}) 不一致，已阻断防错价"
                    ),
                )
        initial_reg = compact_decimal(live_reg)

    hl_gc_supported = True
    if body.card_variant == "gc" and any(
        ex.strip().lower() in {"hyperliquid", "hl", "gc-hl"}
        for ex in (body.buy_exchange, body.sell_exchange)
    ):
        hl_cat = getattr(astro_alert_service, "hl_gc_catalog", None)
        if hl_cat is not None:
            for side_ex, side_raw, side_dex in (
                (body.buy_exchange, body.buy_raw_symbol, body.buy_hl_dex),
                (body.sell_exchange, body.sell_raw_symbol, body.sell_hl_dex),
            ):
                if side_ex.strip().lower() in {"hyperliquid", "hl", "gc-hl"}:
                    if hasattr(hl_cat, "supports_dex"):
                        try:
                            hl_gc_supported = bool(await hl_cat.supports_dex(side_dex or "main"))
                        except Exception:  # noqa: BLE001
                            hl_gc_supported = True

    # 先校验全局硬顶 mobile_max_leverage（防止先按单币 ex_cap 钳位而绕过 10x 硬顶 422）
    if body.leverage > max_lev:
        raise HTTPException(
            status_code=422,
            detail={"errors": [f"杠杆必须是 1 至 {max_lev} 的整数"]},
        )

    open_gate = getattr(request.app.state, "exchange_open_gate", None)
    gate_mon = getattr(request.app.state, "astro_card_gate_monitor", None)
    eff_buy_raw = (
        body.buy_raw_symbol
        or (matched_opp.buy_raw_symbol if matched_opp is not None else None)
        or (buy_mkt.raw_symbol if buy_mkt is not None else None)
    )
    eff_sell_raw = (
        body.sell_raw_symbol
        or (matched_opp.sell_raw_symbol if matched_opp is not None else None)
        or (sell_mkt.raw_symbol if sell_mkt is not None else None)
    )
    eff_buy_dex = (
        body.buy_hl_dex
        or (matched_opp.buy_dex if matched_opp is not None else None)
        or (buy_mkt.dex if buy_mkt is not None else None)
        or (
            eff_buy_raw.split(":", 1)[0].strip().lower()
            if isinstance(eff_buy_raw, str) and ":" in eff_buy_raw
            else None
        )
    )
    eff_sell_dex = (
        body.sell_hl_dex
        or (matched_opp.sell_dex if matched_opp is not None else None)
        or (sell_mkt.dex if sell_mkt is not None else None)
        or (
            eff_sell_raw.split(":", 1)[0].strip().lower()
            if isinstance(eff_sell_raw, str) and ":" in eff_sell_raw
            else None
        )
    )

    # #T071: 前置拦截 Astro 暂不支持的 CEX USDC / *PERP 死卡与 72h 合约退市保护窗（零额外 REST）
    raw_pair_name_up = str(body.pair_name or "").strip().upper()
    pair_name_left, pair_name_right = (
        tuple(p.strip() for p in raw_pair_name_up.split("-", 1))
        if "-" in raw_pair_name_up
        else (raw_pair_name_up, raw_pair_name_up)
    )
    eff_buy_orig_q = buy_mkt.original_quote_currency if buy_mkt is not None else None
    eff_sell_orig_q = sell_mkt.original_quote_currency if sell_mkt is not None else None
    cex_perp_blockers = find_unsupported_astro_cex_non_usdt_perp_blockers(
        buy_exchange=body.buy_exchange,
        buy_market_type=expected_buy_mt,
        buy_raw_symbol=eff_buy_raw or pair_name_left or None,
        sell_exchange=body.sell_exchange,
        sell_market_type=expected_sell_mt,
        sell_raw_symbol=eff_sell_raw or pair_name_right or None,
        buy_original_quote_currency=eff_buy_orig_q,
        sell_original_quote_currency=eff_sell_orig_q,
    )
    if cex_perp_blockers:
        raise HTTPException(status_code=422, detail="；".join(cex_perp_blockers))

    delist_blocked, delist_reason = check_cached_route_delist_block(
        buy_exchange=buy_ex_norm,
        buy_market_type=expected_buy_mt,
        buy_raw_symbol=eff_buy_raw,
        sell_exchange=sell_ex_norm,
        sell_market_type=expected_sell_mt,
        sell_raw_symbol=eff_sell_raw,
        symbol=body.symbol,
        buy_original_quote_currency=eff_buy_orig_q,
        sell_original_quote_currency=eff_sell_orig_q,
        buy_dex=eff_buy_dex,
        sell_dex=eff_sell_dex,
        open_gate_index=open_gate,
        astro_card_gate_monitor=gate_mon,
    )
    if delist_blocked and delist_reason:
        raise HTTPException(status_code=422, detail=f"合约临近下架/交割，已阻断建卡：{delist_reason}")

    route_max_lev = None
    if open_gate is not None:
        route_max_lev = open_gate.resolve_route_max_leverage(
            buy_exchange=buy_ex_norm,
            buy_market_type=expected_buy_mt,
            buy_raw_symbol=eff_buy_raw,
            sell_exchange=sell_ex_norm,
            sell_market_type=expected_sell_mt,
            sell_raw_symbol=eff_sell_raw,
            buy_dex=eff_buy_dex,
            sell_dex=eff_sell_dex,
        )
    ex_cap = route_max_lev.effective_max_leverage if route_max_lev is not None else None
    applied_leverage = max(1, min(body.leverage, ex_cap)) if ex_cap is not None else body.leverage
    leverage_clamp_warning = (
        route_max_lev.format_clamp_warning(body.leverage, applied_leverage)
        if (route_max_lev is not None and applied_leverage < body.leverage)
        else None
    )

    step_open_payload = (
        [t.model_dump() for t in body.step_open_tiers]
        if body.step_open_tiers
        else None
    )
    pair, errors = build_authoritative_paused_pair(
        pair_type=body.pair_type,
        pair_name=body.pair_name,
        buy_exchange=body.buy_exchange,
        sell_exchange=body.sell_exchange,
        card_variant=body.card_variant,
        open_spread_pct=body.open_spread_pct,
        close_spread_pct=body.close_spread_pct,
        max_trade_usdt=body.max_trade_usdt,
        min_notional=body.min_notional,
        max_notional=body.max_notional,
        leverage=applied_leverage,
        disable_close=body.disable_close,
        strategy_intent=body.strategy_intent,
        buy_raw_symbol=eff_buy_raw,
        sell_raw_symbol=eff_sell_raw,
        buy_hl_dex=eff_buy_dex,
        sell_hl_dex=eff_sell_dex,
        regression_value=initial_reg or "1",
        rate_multiply=body.rate_multiply or "1",
        max_leverage=max_lev,
        hl_gc_supported=hl_gc_supported,
        step_open=step_open_payload,
    )
    if pair is None:
        raise HTTPException(status_code=422, detail={"errors": list(errors)})

    try:
        existing_pairs = await client.list_pairs()
    except AstroClientError as exc:
        raise HTTPException(status_code=exc.status_code, detail=f"查询 Astro 现存卡片失败: {exc.message}") from exc

    eq_bases = build_equivalent_bases(
        pair["name"],
        symbol=body.symbol,
        buy_raw_symbol=eff_buy_raw,
        sell_raw_symbol=eff_sell_raw,
    )
    conflict = classify_route_conflict(existing_pairs, pair, equivalent_bases=eq_bases)
    if conflict.action == "BLOCKED_ACTIVE_OR_HOLDING":
        raise HTTPException(
            status_code=409,
            detail={
                "action": conflict.action,
                "message": conflict.reason,
                "existing_card_id": conflict.expected_card_id,
                "existing_card_name": conflict.existing_card.get("name") if conflict.existing_card else None,
            },
        )

    diff: list[dict[str, Any]] = []
    warnings: list[str] = [leverage_clamp_warning] if leverage_clamp_warning else []
    effective_reg = initial_reg or "1"
    effective_mult = body.rate_multiply or "1"

    # CREATE_PAUSED 若缺少实时倍率且未显式提供 regression_value，但标的存在 1000x 等倍率前缀差，禁止回退 "1"
    if (
        conflict.action == "CREATE_PAUSED"
        and body.pair_type == "FR"
        and live_reg is None
        and body.regression_value in (None, "")
        and _has_multiplier_prefix_mismatch(pair["name"], eff_buy_raw, eff_sell_raw)
    ):
        raise HTTPException(
            status_code=422,
            detail="跨倍率合约对缺少实时倍率或显式 regression_value，已拒绝按默认值 1 新建卡片",
        )

    # 若命中同路线空仓暂停卡，原地更新必须继承原卡 regressionValue 与 rateMultiply 重算，防止破坏原卡倍率基准
    if conflict.action == "UPDATE_PAUSED_EMPTY" and conflict.existing_card is not None:
        if body.pair_type == "FR":
            effective_reg = str(conflict.existing_card.get("regressionValue") or "1")
            effective_mult = str(conflict.existing_card.get("rateMultiply") or "1")
            pair, errors = build_authoritative_paused_pair(
                pair_type=body.pair_type,
                pair_name=str(conflict.existing_card.get("name") or body.pair_name),
                buy_exchange=body.buy_exchange,
                sell_exchange=body.sell_exchange,
                card_variant=body.card_variant,
                open_spread_pct=body.open_spread_pct,
                close_spread_pct=body.close_spread_pct,
                max_trade_usdt=body.max_trade_usdt,
                min_notional=body.min_notional,
                max_notional=body.max_notional,
                leverage=applied_leverage,
                disable_close=body.disable_close,
                strategy_intent=body.strategy_intent,
                buy_raw_symbol=eff_buy_raw,
                sell_raw_symbol=eff_sell_raw,
                buy_hl_dex=eff_buy_dex,
                sell_hl_dex=eff_sell_dex,
                regression_value=effective_reg,
                rate_multiply=effective_mult,
                max_leverage=max_lev,
                hl_gc_supported=hl_gc_supported,
                step_open=step_open_payload,
            )
            if pair is None:
                raise HTTPException(status_code=422, detail={"errors": list(errors)})
        diff = compute_pair_diff(conflict.existing_card, pair)
        warnings.append(conflict.reason)

    now_ms = int(time.time() * 1000)
    in_blackout = (
        conflict.action == "CREATE_PAUSED"
        and body.deadline_ms is not None
        and body.deadline_ms > 0
        and is_in_reload_blackout(now_ms, body.deadline_ms)
    )
    if in_blackout:
        warnings.append("当前处于关键死线 T-5m~T+2m 重载禁窗，新建卡片将触发 astro-core 重载，需显式确认 force_reload_ack")
    if body.open_spread_pct < 0:
        warnings.append("开仓条件为负值且已自动锁定禁止清仓，开启后价差倒挂也可能开仓")

    # 暂停卡预览绝不抛 422：保留草案预览但在 warnings 置顶高亮并在响应标 spot_exit_blocked
    spot_exit_blocked, spot_exit_warnings, spot_exit_detail = await _evaluate_card_spot_exit_gate(
        request,
        symbol=body.symbol,
        buy_exchange=buy_ex_norm,
        buy_market_type=expected_buy_mt,
        buy_raw_symbol=body.buy_raw_symbol or (matched_opp.buy_raw_symbol if matched_opp is not None else None),
        sell_exchange=sell_ex_norm,
        sell_market_type=expected_sell_mt,
        sell_raw_symbol=body.sell_raw_symbol or (matched_opp.sell_raw_symbol if matched_opp is not None else None),
        buy_dex=body.buy_hl_dex or (matched_opp.buy_dex if matched_opp is not None else None),
        sell_dex=body.sell_hl_dex or (matched_opp.sell_dex if matched_opp is not None else None),
        buy_bid=matched_opp.buy_bid if matched_opp is not None else (buy_mkt.bid if buy_mkt is not None else None),
        buy_ask=matched_opp.buy_ask if matched_opp is not None else (buy_mkt.ask if buy_mkt is not None else None),
        sell_bid=matched_opp.sell_bid if matched_opp is not None else (sell_mkt.bid if sell_mkt is not None else None),
        sell_ask=matched_opp.sell_ask if matched_opp is not None else (sell_mkt.ask if sell_mkt is not None else None),
        buy_price_multiplier=matched_opp.buy_price_multiplier if matched_opp is not None else None,
        sell_price_multiplier=matched_opp.sell_price_multiplier if matched_opp is not None else None,
        buy_market=buy_mkt,
        sell_market=sell_mkt,
    )
    if spot_exit_warnings:
        warnings = [*spot_exit_warnings, *warnings]

    plan_record: dict[str, Any] = {
        "symbol": body.symbol.upper(),
        "signal_id": body.signal_id,
        "pair_type": body.pair_type,
        "pair_name": pair["name"],
        "strategy_intent": body.strategy_intent,
        "buy_exchange": body.buy_exchange.lower(),
        "buy_raw_symbol": body.buy_raw_symbol,
        "sell_exchange": body.sell_exchange.lower(),
        "sell_raw_symbol": body.sell_raw_symbol,
        "buy_hl_dex": body.buy_hl_dex,
        "sell_hl_dex": body.sell_hl_dex,
        "resolved_buy_raw_symbol": eff_buy_raw,
        "resolved_sell_raw_symbol": eff_sell_raw,
        "resolved_buy_hl_dex": eff_buy_dex,
        "resolved_sell_hl_dex": eff_sell_dex,
        "buy_original_quote_currency": eff_buy_orig_q,
        "sell_original_quote_currency": eff_sell_orig_q,
        "card_variant": body.card_variant,
        "open_spread_pct": str(body.open_spread_pct),
        "close_spread_pct": str(body.close_spread_pct),
        "open_position": pair["openPosition"],
        "close_position": pair["closePosition"],
        "status": False,
        "disable_open": True,
        "disable_close": pair["disableClose"],
        "max_trade_usdt": pair["maxTradeUSDT"],
        "min_notional": pair["minNotional"],
        "max_notional": pair["maxNotional"],
        "leverage": pair["leverage"],
        "regression_value": effective_reg,
        "rate_multiply": effective_mult,
        "deadline_ms": body.deadline_ms,
        "spot_exit_blocked": spot_exit_blocked,
        "spot_exit_block_detail": spot_exit_detail or None,
    }

    store = _draft_store(request)
    rec, store_errors = store.create_preview_draft(
        source=source,
        plan=plan_record,
        authoritative_pair=pair,
        expected_action=conflict.action,  # type: ignore[arg-type]
        expected_card_id=conflict.expected_card_id,
        expected_state_fingerprint=conflict.expected_state_fingerprint,
        diff=diff,
        warnings=warnings,
        now_ms=now_ms,
    )
    if rec is None:
        raise HTTPException(status_code=422, detail={"errors": list(store_errors)})
    await store.persist(rec, now_ms=now_ms)
    out = rec.to_public_dict(now_ms=now_ms)
    out["in_reload_blackout"] = in_blackout
    out["conflict_reason"] = conflict.reason
    out["spot_exit_blocked"] = spot_exit_blocked
    out["spot_exit_block_detail"] = spot_exit_detail or None
    return out


def _astro_section_hint(pair_type: str) -> str:
    pt = str(pair_type or "").strip().upper()
    label_map = {
        "FR": "FR（比率合约）",
        "FF": "FF（价差合约）",
        "SF": "SF（现货-合约）",
    }
    section = label_map.get(pt, pt or "FR")
    return f"位于 Astro 后台「{section}」分区 · 暂停态（status=false, disableOpen=true），请切至该分区并关闭“仅运行”筛选后核对开启"


def _extract_astro_card_id(resp: Any) -> str | None:
    if not isinstance(resp, dict):
        return None
    candidates = [
        resp.get("id"),
        resp.get("card_id"),
        resp.get("pairId"),
    ]
    for container_key in ("data", "pair", "result"):
        sub = resp.get(container_key)
        if isinstance(sub, dict):
            candidates.extend([sub.get("id"), sub.get("card_id"), sub.get("pairId")])
    for val in candidates:
        if val is None or isinstance(val, bool):
            continue
        text = str(val).strip()
        if text:
            return text
    return None


def _build_draft_confirm_payload(
    rec: AstroDraftRecord,
    *,
    already_confirmed: bool,
    now_ms: int,
    card_id: str | None = None,
) -> dict[str, Any]:
    pair = rec.authoritative_pair
    ptype = str(pair.get("type") or "").strip().upper()
    pname = str(pair.get("name") or "").strip()
    buy_ex = str(pair.get("buyEx") or "").strip()
    sell_ex = str(pair.get("sellEx") or "").strip()
    resolved_id = (str(card_id).strip() if card_id else "") or (str(rec.expected_card_id).strip() if rec.expected_card_id else "") or None
    return {
        "ok": True,
        "already_confirmed": already_confirmed,
        "action": rec.expected_action,
        "card_id": resolved_id,
        "pair_type": ptype,
        "pair_name": pname,
        "buy_ex": buy_ex,
        "sell_ex": sell_ex,
        "astro_section_hint": _astro_section_hint(ptype),
        "message": rec.result_message,
        "draft": rec.to_public_dict(now_ms=now_ms),
    }


def _schedule_new_paused_card_push(
    request: Request,
    rec: AstroDraftRecord,
    card_id: str | None,
) -> None:
    """仅 Web 端新建暂停卡成功落定后异步轻推手机 App（fire-and-forget，绝不阻塞建卡响应）。"""
    if rec.source != "web_session" or rec.expected_action != "CREATE_PAUSED":
        return
    mobile_push = getattr(request.app.state, "mobile_push", None)
    if mobile_push is None:
        return
    pair = rec.authoritative_pair
    pair_name = str(pair.get("name") or "").strip()
    buy_ex = str(pair.get("buyEx") or "").strip()
    sell_ex = str(pair.get("sellEx") or "").strip()
    route = f"{buy_ex}→{sell_ex}" if (buy_ex and sell_ex) else ""
    resolved_id = (str(card_id).strip() if card_id else "") or (
        str(rec.expected_card_id).strip() if rec.expected_card_id else ""
    )
    try:
        schedule = getattr(mobile_push, "schedule_new_paused_card", None)
        if callable(schedule):
            schedule(card_id=resolved_id, pair_name=pair_name, route=route)
    except Exception:  # noqa: BLE001 - 轻推送异常绝不影响建卡成功返回
        logger.warning("Schedule new_paused_card push failed pair=%s", pair_name)


async def execute_confirm_paused_draft(
    request: Request,
    draft_id: str,
    body: AstroDraftConfirmRequest,
    *,
    allowed_sources: frozenset[str],
    pre_write_lock_guard: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """统一执行暂停态草案二次确认提交：共用 astro_alert_service.pair_lock、astro_card_attempts 账本与空仓指纹核验。"""
    store = _draft_store(request)
    rec = await store.get_async(draft_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    if rec.source not in allowed_sources:
        raise HTTPException(status_code=403, detail=f"当前入口无权确认来源为 {rec.source} 的草案")

    astro_alert_service = getattr(request.app.state, "astro_alert_service", None)
    eq_bases = build_equivalent_bases(
        str(rec.authoritative_pair.get("name") or ""),
        symbol=rec.plan.get("symbol"),
        buy_raw_symbol=rec.plan.get("buy_raw_symbol"),
        sell_raw_symbol=rec.plan.get("sell_raw_symbol"),
    )

    rec.in_flight_refs += 1
    try:
        async with rec.lock, store.unified_pair_locks(
            astro_alert_service, rec.authoritative_pair, equivalent_bases=eq_bases
        ):
            now_ms = int(time.time() * 1000)
            if rec.status == "confirmed":
                return _build_draft_confirm_payload(rec, already_confirmed=True, now_ms=now_ms)
            if rec.status in ("submitting", "unknown"):
                raise HTTPException(
                    status_code=409,
                    detail=f"草案当前处于 {rec.status} 状态（{rec.result_message or '上笔提交结果未明'}），严禁盲重试，请先只读核查 Astro 卡片列表",
                )
            if rec.is_expired(now_ms):
                rec.status = "expired"
                await store.persist(rec, now_ms=now_ms)
                raise HTTPException(status_code=410, detail="草案已过期，禁止提交")

            expected_name = str(rec.authoritative_pair.get("name", ""))
            if body.confirm_pair_name.strip() != expected_name:
                raise HTTPException(
                    status_code=400,
                    detail=f"二次确认卡片名不匹配：期望 {expected_name}",
                )
            if body.expected_action is not None and body.expected_action != rec.expected_action:
                raise HTTPException(
                    status_code=400,
                    detail=f"确认动作不匹配：草案动作为 {rec.expected_action}，收到 {body.expected_action}",
                )

            hmac_secret = getattr(request.app.state.settings, "astro_draft_hmac_secret", "").strip()
            if rec.source == "event_intel_hmac":
                if not hmac_secret:
                    raise HTTPException(status_code=503, detail="未配置 ASTRO_DRAFT_HMAC_SECRET，已拒绝确认外部静态草案")
                recheck = validate_and_recompute_plan(rec.plan, now_ms=now_ms, hmac_secret=hmac_secret)
                if not recheck.ok or recheck.authoritative_pair is None:
                    raise HTTPException(status_code=422, detail={"errors": list(recheck.errors)})
                authoritative_pair = dict(recheck.authoritative_pair)
            else:
                authoritative_pair = dict(rec.authoritative_pair)
                authoritative_pair["status"] = False
                authoritative_pair["disableOpen"] = True

            # 暂停卡确认与 dry_run 前均执行 5s LRU 实时复检现货平仓退路，保证返回草稿状态与前端勾选框实时同步
            spot_blocked_now = False
            spot_detail_now = ""
            draft_ptype = str(authoritative_pair.get("type") or rec.plan.get("pair_type") or "").strip().upper()
            draft_buy_mt = MarketType.SPOT if draft_ptype in {"SF", "SS"} else MarketType.FUTURE
            draft_sell_mt = MarketType.SPOT if draft_ptype in {"FS", "SS"} else MarketType.FUTURE
            if draft_buy_mt == MarketType.SPOT or draft_sell_mt == MarketType.SPOT:
                spot_blocked_now, _spot_warns_now, spot_detail_now = await _evaluate_card_spot_exit_gate(
                    request,
                    symbol=str(rec.plan.get("symbol") or expected_name),
                    buy_exchange=str(rec.plan.get("buy_exchange") or authoritative_pair.get("buyEx") or ""),
                    buy_market_type=draft_buy_mt,
                    buy_raw_symbol=rec.plan.get("buy_raw_symbol"),
                    sell_exchange=str(rec.plan.get("sell_exchange") or authoritative_pair.get("sellEx") or ""),
                    sell_market_type=draft_sell_mt,
                    sell_raw_symbol=rec.plan.get("sell_raw_symbol"),
                    buy_dex=rec.plan.get("buy_hl_dex"),
                    sell_dex=rec.plan.get("sell_hl_dex"),
                )
                if rec.source != "event_intel_hmac":
                    rec.plan["spot_exit_blocked"] = spot_blocked_now
                    rec.plan["spot_exit_block_detail"] = spot_detail_now or None

            # #T055: 确认暂停卡前再次按实时快照拦截 >= 2.0× 量级/面值异常，杜绝旧草案绕过建卡
            snapshot_store_confirm = getattr(request.app.state, "snapshot_store", None)
            c_buy_mkt: MarketSnapshot | None = None
            c_sell_mkt: MarketSnapshot | None = None
            raw_plan_sym = str(rec.plan.get("symbol") or "").strip().upper()
            exp_name_up = str(expected_name or "").strip().upper()
            exp_name_left, exp_name_right = (
                tuple(p.strip() for p in exp_name_up.split("-", 1))
                if "-" in exp_name_up
                else (exp_name_up, exp_name_up)
            )
            fallback_base = _raw_base_name(exp_name_left) or _base_name(exp_name_left)
            confirm_sym = raw_plan_sym or (
                f"{fallback_base}USDT"
                if fallback_base and not fallback_base.endswith(("USDT", "USDC", "USD"))
                else fallback_base
            )
            if snapshot_store_confirm is not None:
                c_sym = confirm_sym
                c_buy_ex = str(rec.plan.get("buy_exchange") or authoritative_pair.get("buyEx") or "").strip().lower().removeprefix("gc-")
                c_sell_ex = str(rec.plan.get("sell_exchange") or authoritative_pair.get("sellEx") or "").strip().lower().removeprefix("gc-")
                c_buy_raw = rec.plan.get("buy_raw_symbol")
                c_sell_raw = rec.plan.get("sell_raw_symbol")
                c_buy_dex = (str(rec.plan.get("buy_hl_dex") or "").strip().lower() or None)
                c_sell_dex = (str(rec.plan.get("sell_hl_dex") or "").strip().lower() or None)
                c_ptype = str(authoritative_pair.get("type") or rec.plan.get("pair_type") or "FF").strip().upper()
                c_buy_mt = MarketType.SPOT if c_ptype in {"SF", "SS"} else MarketType.FUTURE
                c_sell_mt = MarketType.SPOT if c_ptype in {"FS", "SS"} else MarketType.FUTURE
                c_all_mkts = snapshot_store_confirm.get_all_markets()
                c_buy_mkt = next(
                    (
                        m for m in c_all_mkts
                        if m.symbol.upper() == c_sym
                        and m.exchange.lower() == c_buy_ex
                        and m.market_type == c_buy_mt
                        and (not c_buy_raw or m.raw_symbol == c_buy_raw)
                        and (c_buy_dex is None or (m.dex.strip().lower() if (m.dex and m.dex.strip()) else "main") == c_buy_dex)
                    ),
                    None,
                )
                c_sell_mkt = next(
                    (
                        m for m in c_all_mkts
                        if m.symbol.upper() == c_sym
                        and m.exchange.lower() == c_sell_ex
                        and m.market_type == c_sell_mt
                        and (not c_sell_raw or m.raw_symbol == c_sell_raw)
                        and (c_sell_dex is None or (m.dex.strip().lower() if (m.dex and m.dex.strip()) else "main") == c_sell_dex)
                    ),
                    None,
                )
                if c_buy_mkt is not None and c_sell_mkt is not None:
                    c_bad, c_ratio = is_price_scale_anomaly(c_buy_mkt.bid, c_buy_mkt.ask, c_sell_mkt.bid, c_sell_mkt.ask)
                    if c_bad and c_ratio is not None:
                        b_mid = (c_buy_mkt.bid + c_buy_mkt.ask) * 0.5
                        s_mid = (c_sell_mkt.bid + c_sell_mkt.ask) * 0.5
                        _, diag = classify_scale_factor(c_ratio, direction="low" if b_mid < s_mid else "high")
                        raise HTTPException(
                            status_code=422,
                            detail=f"实时双腿归一化价格差 {c_ratio:.2f}×（{diag}），已拦截提交暂停卡防错仓",
                        )

            # #T071: 确认暂停卡前再次按纯内存只读缓存拦截 CEX USDC / *PERP 死卡与 72h 合约退市保护窗
            confirm_buy_ex = str(rec.plan.get("buy_exchange") or authoritative_pair.get("buyEx") or "")
            confirm_sell_ex = str(rec.plan.get("sell_exchange") or authoritative_pair.get("sellEx") or "")
            confirm_buy_raw = (
                rec.plan.get("buy_raw_symbol")
                or rec.plan.get("resolved_buy_raw_symbol")
                or (c_buy_mkt.raw_symbol if c_buy_mkt is not None else None)
            )
            confirm_sell_raw = (
                rec.plan.get("sell_raw_symbol")
                or rec.plan.get("resolved_sell_raw_symbol")
                or (c_sell_mkt.raw_symbol if c_sell_mkt is not None else None)
            )
            confirm_buy_dex = (
                str(rec.plan.get("buy_hl_dex") or rec.plan.get("resolved_buy_hl_dex") or "").strip().lower()
                or (c_buy_mkt.dex.strip().lower() if (c_buy_mkt is not None and c_buy_mkt.dex) else "")
                or None
            )
            confirm_sell_dex = (
                str(rec.plan.get("sell_hl_dex") or rec.plan.get("resolved_sell_hl_dex") or "").strip().lower()
                or (c_sell_mkt.dex.strip().lower() if (c_sell_mkt is not None and c_sell_mkt.dex) else "")
                or None
            )
            confirm_buy_orig_q = rec.plan.get("buy_original_quote_currency") or (
                c_buy_mkt.original_quote_currency if c_buy_mkt is not None else None
            )
            confirm_sell_orig_q = rec.plan.get("sell_original_quote_currency") or (
                c_sell_mkt.original_quote_currency if c_sell_mkt is not None else None
            )
            confirm_cex_blockers = find_unsupported_astro_cex_non_usdt_perp_blockers(
                buy_exchange=confirm_buy_ex,
                buy_market_type=draft_buy_mt,
                buy_raw_symbol=confirm_buy_raw or exp_name_left or None,
                sell_exchange=confirm_sell_ex,
                sell_market_type=draft_sell_mt,
                sell_raw_symbol=confirm_sell_raw or exp_name_right or None,
                buy_original_quote_currency=confirm_buy_orig_q,
                sell_original_quote_currency=confirm_sell_orig_q,
            )
            if confirm_cex_blockers:
                raise HTTPException(status_code=422, detail="；".join(confirm_cex_blockers))
            confirm_delist_blocked, confirm_delist_reason = check_cached_route_delist_block(
                buy_exchange=confirm_buy_ex,
                buy_market_type=draft_buy_mt,
                buy_raw_symbol=confirm_buy_raw,
                sell_exchange=confirm_sell_ex,
                sell_market_type=draft_sell_mt,
                sell_raw_symbol=confirm_sell_raw,
                symbol=confirm_sym or None,
                buy_original_quote_currency=confirm_buy_orig_q,
                sell_original_quote_currency=confirm_sell_orig_q,
                buy_dex=confirm_buy_dex,
                sell_dex=confirm_sell_dex,
                open_gate_index=getattr(request.app.state, "exchange_open_gate", None),
                astro_card_gate_monitor=getattr(request.app.state, "astro_card_gate_monitor", None),
            )
            if confirm_delist_blocked and confirm_delist_reason:
                raise HTTPException(status_code=422, detail=f"合约临近下架/交割，已拦截提交暂停卡：{confirm_delist_reason}")

            if body.dry_run:
                draft_public = rec.to_public_dict(now_ms=now_ms)
                draft_public["spot_exit_blocked"] = spot_blocked_now
                draft_public["spot_exit_block_detail"] = spot_detail_now or None
                return {
                    "ok": True,
                    "dry_run": True,
                    "action": rec.expected_action,
                    "message": "dry-run 权威重算通过，未写入 Astro",
                    "authoritative_pair": authoritative_pair,
                    "draft": draft_public,
                }

            if spot_blocked_now and not body.force_spot_exit_risk_ack:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "spot_exit_blocked": True,
                        "message": (
                            f"现货平仓退路受限，已拦截提交暂停卡：{spot_detail_now}"
                            "（若确需提前埋伏建暂停卡，请勾选风险确认并传入 force_spot_exit_risk_ack=True）"
                        ),
                    },
                )

            settings = request.app.state.settings
            if getattr(settings, "astro_dry_run_only", True):
                raise HTTPException(
                    status_code=403,
                    detail="当前 taoli1 处于 ASTRO_DRY_RUN_ONLY=true 模式，已拒绝真实写入 Astro（可用 dry_run=true 预览）",
                )
            if not getattr(settings, "astro_manual_card_create", False):
                raise HTTPException(
                    status_code=403,
                    detail="当前 taoli1 未开启 ASTRO_MANUAL_CARD_CREATE=true，已拒绝人工建卡写入 Astro（可用 dry_run=true 预览）",
                )

            # 移动端在统一 pair_lock 内二次复核急停开关与 session_generation，杜绝并发穿透
            if pre_write_lock_guard is not None:
                await pre_write_lock_guard()

            client = _astro_client(request)
            try:
                existing_pairs = await client.list_pairs()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=502, detail=f"提交前只读 list() 失败，已终止写入: {exc}") from exc

            # list() 后二次复核草案有效期与上游 FR 契约
            now_after_list = int(time.time() * 1000)
            if rec.is_expired(now_after_list):
                rec.status = "expired"
                await store.persist(rec, now_ms=now_after_list)
                raise HTTPException(status_code=410, detail="草案在 list() 复核期间已过期，禁止提交")

            if str(authoritative_pair.get("type", "")).upper() == "FR":
                is_dynamic = rec.source != "event_intel_hmac"
                fr_ok, fr_msg = verify_upstream_fr_cards(
                    existing_pairs,
                    active_only=is_dynamic,
                    soft_if_few=is_dynamic,
                )
                if not fr_ok:
                    raise HTTPException(status_code=409, detail=f"上游 FR 契约熔断拦截: {fr_msg}")

            # 分支 A：原地更新已存在的空仓暂停卡（不触发 astro-core 全局重载）
            if rec.expected_action == "UPDATE_PAUSED_EMPTY":
                target = next(
                    (c for c in existing_pairs if str(c.get("id") or "") == str(rec.expected_card_id or "")),
                    None,
                )
                if target is None:
                    raise HTTPException(status_code=409, detail="目标暂停卡已不存在，请重新预览")
                if not _is_verified_paused_empty(target):
                    raise HTTPException(status_code=409, detail="目标卡片已开启或产生持仓，严禁覆盖，请刷新后人工处理")
                if card_full_state_fingerprint(target) != rec.expected_state_fingerprint:
                    raise HTTPException(status_code=409, detail="目标卡片状态已变化（可能被网页或手机修改），请重新预览")

                merged = dict(target)
                for field_key in (
                    "openPosition",
                    "closePosition",
                    "disableClose",
                    "maxTradeUSDT",
                    "minNotional",
                    "maxNotional",
                    "leverage",
                ):
                    merged[field_key] = authoritative_pair[field_key]
                if "stepOpen" in authoritative_pair:
                    merged["stepOpen"] = authoritative_pair["stepOpen"]
                    merged["stepClose"] = []
                else:
                    merged["stepOpen"] = []
                merged["status"] = False
                merged["disableOpen"] = True

                rec.status = "submitting"
                await store.persist(rec, now_ms=now_after_list)
                try:
                    await client.update_pair(normalize_astro_update_payload(merged))
                except BaseException as exc:
                    rec.status = "unknown"
                    rec.result_message = f"原地更新中断或异常（{type(exc).__name__}: {exc}），状态未明禁止盲重试"
                    await _shielded_persist(
                        store.persist(rec, now_ms=int(time.time() * 1000)),
                        "astro_drafts:update_unknown",
                    )
                    if isinstance(exc, Exception):
                        raise HTTPException(status_code=502, detail=rec.result_message) from exc
                    raise
                try:
                    recheck_pairs = await asyncio.wait_for(client.list_pairs(), timeout=8.0)
                except BaseException as exc:
                    rec.status = "unknown"
                    rec.result_message = f"Astro 返回成功但写后回查失败或取消（{type(exc).__name__}: {exc}），请刷新核实真实状态"
                    await _shielded_persist(
                        store.persist(rec, now_ms=int(time.time() * 1000)),
                        "astro_drafts:recheck_unknown",
                    )
                    if isinstance(exc, Exception):
                        raise HTTPException(status_code=502, detail=rec.result_message) from exc
                    raise
                recheck_card = next(
                    (p for p in recheck_pairs if str(p.get("id") or "") == str(rec.expected_card_id or "")),
                    None,
                )
                if recheck_card is None:
                    rec.status = "unknown"
                    rec.result_message = "Astro 返回成功但写后回查未找到目标卡片，请前往 Astro 后台核查"
                    await _shielded_persist(
                        store.persist(rec, now_ms=int(time.time() * 1000)),
                        "astro_drafts:recheck_missing",
                    )
                    raise HTTPException(status_code=502, detail=rec.result_message)
                mismatches = find_astro_update_mismatches(
                    merged,
                    recheck_card,
                    target_keys=(
                        "status",
                        "disableOpen",
                        "disableClose",
                        "openPosition",
                        "closePosition",
                        "maxTradeUSDT",
                        "minNotional",
                        "maxNotional",
                        "leverage",
                    ),
                )
                if mismatches:
                    mismatch_text = "；".join(mismatches)
                    rec.status = "failed"
                    rec.result_message = f"Astro 接口返回成功但原地更新未生效或被上游改写：{mismatch_text}，请前往 Astro 后台核查"
                    await _shielded_persist(
                        store.persist(rec, now_ms=int(time.time() * 1000)),
                        "astro_drafts:silent_revert",
                    )
                    raise HTTPException(status_code=409, detail=rec.result_message)

                rec.status = "confirmed"
                rec.confirmed_at_ms = int(time.time() * 1000)
                ptype_u = str(authoritative_pair.get("type") or "").upper()
                route_txt = f"{authoritative_pair.get('buyEx', '')} → {authoritative_pair.get('sellEx', '')}"
                rec.result_message = (
                    f"已原地更新空仓暂停卡 {expected_name}（分区 {ptype_u} · {route_txt} · "
                    f"ID: {rec.expected_card_id}，未触发重载）"
                )
                await store.persist(rec, now_ms=rec.confirmed_at_ms)
                web_svc = getattr(request.app.state, "web_astro_card_service", None)
                if web_svc is not None and hasattr(web_svc, "invalidate_time_meta_cache"):
                    web_svc.invalidate_time_meta_cache()
                return _build_draft_confirm_payload(
                    rec, already_confirmed=False, now_ms=rec.confirmed_at_ms, card_id=rec.expected_card_id
                )

            # 分支 B：新建暂停态 Astro 卡（严格校验死线禁窗、逻辑路线查重与统一 attempts SQLite 账本）
            effective_deadline = body.deadline_ms if body.deadline_ms is not None else rec.plan.get("deadline_ms")
            if rec.source == "event_intel_hmac":
                if effective_deadline is not None and effective_deadline <= 0:
                    raise HTTPException(status_code=409, detail=f"非法 deadline_ms={effective_deadline}（必须为正整数毫秒时间戳）")
                if effective_deadline is None and not body.no_deadline_confirmed:
                    raise HTTPException(status_code=409, detail="缺少事件死线 deadline_ms，请提供 --deadline-ms 或显式确认 no_deadline_confirmed=True")
            if effective_deadline is not None and effective_deadline > 0:
                if is_in_reload_blackout(now_after_list, int(effective_deadline)) and not body.force_reload_ack:
                    raise HTTPException(
                        status_code=409,
                        detail="当前处于关键死线 T-5m ~ T+2m 禁窗，禁止新建卡片触发 astro-core 重载（如确需强制建卡请传 force_reload_ack=True）",
                    )

            conflict_now = classify_route_conflict(existing_pairs, authoritative_pair, equivalent_bases=eq_bases)
            if conflict_now.action != "CREATE_PAUSED":
                rec.status = "failed"
                rec.result_message = f"查重命中已有卡片，拒绝重复 add：{conflict_now.reason}"
                await store.persist(rec, now_ms=now_after_list)
                raise HTTPException(status_code=409, detail=rec.result_message)

            attempts = getattr(astro_alert_service, "attempts", None)
            if attempts is None:
                raise HTTPException(
                    status_code=503,
                    detail="Astro 统一尝试账本（attempts）未就绪，按 Fail-Closed 策略拒绝真实写入 Astro",
                )
            canonical_base = _base_name(str(rec.plan.get("symbol") or expected_name.split("-", 1)[0]))
            raw_pair_bases = (
                tuple(expected_name.split("-", 1)) if "-" in expected_name else (canonical_base, canonical_base)
            )
            primary_attempt_key = attempt_route_key(authoritative_pair)
            for route_cand in _attempt_routes(authoritative_pair, canonical_base, raw_pair_bases):  # type: ignore[arg-type]
                rk = attempt_route_key(route_cand)
                existing_att = await attempts.get(rk)
                if not existing_att or existing_att["state"] not in {"pending", "unknown"}:
                    continue
                if any(_same_route(card, route_cand) for card in existing_pairs):
                    await attempts.mark(rk, "reconciled", "远端已看到该路线")
                    rec.status = "failed"
                    rec.result_message = f"查重命中远端已落地卡片（对账已核销 {rk}），拒绝重复建卡"
                    await store.persist(rec, now_ms=now_after_list)
                    raise HTTPException(status_code=409, detail=rec.result_message)
                rec.status = "failed"
                rec.result_message = f"统一尝试账本存在同路线 {existing_att['state']} 未明记录，严禁盲重试"
                await store.persist(rec, now_ms=now_after_list)
                raise HTTPException(status_code=409, detail=rec.result_message)

            rec.status = "submitting"
            await store.persist(rec, now_ms=now_after_list)
            await attempts.mark_pending(authoritative_pair, source="manual", open_enabled=False)

            add_resp: Any = None
            try:
                add_resp = await client.add_pair(authoritative_pair)
            except BaseException as add_exc:
                if not isinstance(add_exc, Exception):
                    rec.status = "unknown"
                    rec.result_message = f"add_pair 被取消或中断({type(add_exc).__name__})，状态未明禁止盲重试"
                    await _shielded_persist(
                        store.persist(rec, now_ms=int(time.time() * 1000)),
                        "astro_drafts:add_unknown",
                    )
                    await _shielded_persist(
                        attempts.mark(primary_attempt_key, "unknown", rec.result_message),
                        "astro_card_attempts:add_unknown",
                    )
                    raise
                # 显式 4xx 业务拒单可直接判 failed；其余超时/网络异常必须先只读 list() 回查防盲重
                if isinstance(add_exc, AstroClientError) and add_exc.explicitly_rejected:
                    rec.status = "failed"
                    rec.result_message = f"Astro 显式拒绝新建卡片: {add_exc.message}"
                    await store.persist(rec, now_ms=int(time.time() * 1000))
                    await attempts.mark(primary_attempt_key, "failed", rec.result_message)
                    raise HTTPException(status_code=add_exc.status_code, detail=rec.result_message) from add_exc

                try:
                    after_cards = await client.list_pairs()
                except Exception as list_exc:  # noqa: BLE001
                    rec.status = "unknown"
                    rec.result_message = (
                        f"add_pair 异常({add_exc})且二次 list() 回查失败({list_exc})，结果未明严禁盲重试"
                    )
                    await _shielded_persist(
                        store.persist(rec, now_ms=int(time.time() * 1000)),
                        "astro_drafts:recheck_failed_unknown",
                    )
                    await _shielded_persist(
                        attempts.mark(primary_attempt_key, "unknown", rec.result_message),
                        "astro_card_attempts:recheck_failed_unknown",
                    )
                    raise HTTPException(status_code=409, detail=rec.result_message) from add_exc

                # 超时回查强制使用同类型精确路线 _same_route + 严格倍率/阈值核对
                recheck_match = next(
                    (c for c in after_cards if _same_route(c, authoritative_pair)),
                    None,
                )
                if recheck_match is not None and _card_matches_exact_params(recheck_match, authoritative_pair):
                    matched_id = _extract_astro_card_id(recheck_match)
                    rec.status = "confirmed"
                    rec.confirmed_at_ms = int(time.time() * 1000)
                    if matched_id:
                        rec.expected_card_id = matched_id
                    ptype_u = str(authoritative_pair.get("type") or "").upper()
                    route_txt = f"{authoritative_pair.get('buyEx', '')} → {authoritative_pair.get('sellEx', '')}"
                    id_seg = f" · ID: {matched_id}" if matched_id else ""
                    rec.result_message = (
                        f"add_pair 超时({add_exc})但回查确认暂停卡 {expected_name}（分区 {ptype_u} · {route_txt}{id_seg}）"
                        f"已按精确参数落库（阻止重复重试）"
                    )
                    await _shielded_persist(
                        store.persist(rec, now_ms=rec.confirmed_at_ms),
                        "astro_drafts:recheck_confirmed",
                    )
                    web_svc = getattr(request.app.state, "web_astro_card_service", None)
                    if web_svc is not None:
                        if matched_id and hasattr(web_svc, "record_mobile_touch"):
                            web_svc.record_mobile_touch(matched_id, "created", rec.confirmed_at_ms)
                        elif hasattr(web_svc, "invalidate_time_meta_cache"):
                            web_svc.invalidate_time_meta_cache()
                    await _shielded_persist(
                        attempts.mark(primary_attempt_key, "created", rec.result_message),
                        "astro_card_attempts:recheck_confirmed",
                    )
                    _schedule_new_paused_card_push(request, rec, matched_id)
                    return _build_draft_confirm_payload(
                        rec, already_confirmed=False, now_ms=rec.confirmed_at_ms, card_id=matched_id
                    )

                rec.status = "unknown"
                rec.result_message = f"add_pair 异常({add_exc})且回查未见精确匹配卡，已标记 unknown 严禁自动重试"
                await _shielded_persist(
                    store.persist(rec, now_ms=int(time.time() * 1000)),
                    "astro_drafts:recheck_miss_unknown",
                )
                await _shielded_persist(
                    attempts.mark(primary_attempt_key, "unknown", rec.result_message),
                    "astro_card_attempts:recheck_miss_unknown",
                )
                raise HTTPException(status_code=409, detail=rec.result_message) from add_exc

            # add_pair 已成功落库远端：先置 confirmed 并通过 finally+_shielded_persist 保证绝不因后续回查中断残留 submitting
            rec.status = "confirmed"
            rec.confirmed_at_ms = int(time.time() * 1000)
            created_card_id = _extract_astro_card_id(add_resp)
            ptype_u = str(authoritative_pair.get("type") or "").upper()
            route_txt = f"{authoritative_pair.get('buyEx', '')} → {authoritative_pair.get('sellEx', '')}"
            try:
                if created_card_id is None:
                    try:
                        post_cards = await asyncio.wait_for(client.list_pairs(), timeout=2.0)
                        created_match = next(
                            (
                                c
                                for c in post_cards
                                if _same_route(c, authoritative_pair)
                                and _card_matches_exact_params(c, authoritative_pair)
                            ),
                            None,
                        )
                        if created_match is not None:
                            created_card_id = _extract_astro_card_id(created_match)
                    except Exception as post_list_exc:  # noqa: BLE001 - 卡片已建成功，回查 ID 失败不得报错
                        logger.warning("Post-create list_pairs for card_id lookup failed: %s", post_list_exc)
            finally:
                if created_card_id:
                    rec.expected_card_id = created_card_id
                id_seg = f" · ID: {created_card_id}" if created_card_id else ""
                rec.result_message = (
                    f"已安全创建暂停态 Astro 卡 {expected_name}（分区 {ptype_u} · {route_txt}{id_seg} · "
                    f"status=False, disableOpen=True）"
                )
                await _shielded_persist(
                    store.persist(rec, now_ms=rec.confirmed_at_ms),
                    "astro_drafts:create_confirmed",
                )
                web_svc = getattr(request.app.state, "web_astro_card_service", None)
                if web_svc is not None:
                    if created_card_id and hasattr(web_svc, "record_mobile_touch"):
                        web_svc.record_mobile_touch(created_card_id, "created", rec.confirmed_at_ms)
                    elif hasattr(web_svc, "invalidate_time_meta_cache"):
                        web_svc.invalidate_time_meta_cache()
                await _shielded_persist(
                    attempts.mark(primary_attempt_key, "created", rec.result_message),
                    "astro_card_attempts:create_confirmed",
                )
            _schedule_new_paused_card_push(request, rec, created_card_id)
            return _build_draft_confirm_payload(
                rec, already_confirmed=False, now_ms=rec.confirmed_at_ms, card_id=created_card_id
            )
    finally:
        rec.in_flight_refs = max(0, rec.in_flight_refs - 1)


@router.post("/drafts")
async def create_astro_draft(payload: AstroDraftCreateRequest, request: Request) -> dict:
    """接收情报端短 TTL 零凭据静态草案（强制 HMAC Fail-Closed，未配密钥返 503，零 Astro 写入权限）。"""
    _admit_draft_rate(request, "ingest_draft", limit=30)
    hmac_secret = getattr(request.app.state.settings, "astro_draft_hmac_secret", "").strip()
    if not hmac_secret:
        raise HTTPException(
            status_code=503,
            detail="未配置 ASTRO_DRAFT_HMAC_SECRET，已按 Fail-Closed 策略拒绝接收外部静态草案",
        )
    if payload.plan is not None:
        plan_obj = payload.plan
    elif payload.plan_b64:
        if len(payload.plan_b64.encode("utf-8")) > MAX_DRAFT_PAYLOAD_BYTES * 2:
            raise HTTPException(status_code=413, detail="草案 Base64 载荷过大")
        try:
            plan_obj = decode_plan_b64(payload.plan_b64)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"草案 Base64 解析失败: {exc}") from exc
    else:
        raise HTTPException(status_code=400, detail="必须提供 plan 或 plan_b64")

    store = _draft_store(request)
    rec, errors = store.create(plan_obj, hmac_secret=hmac_secret, source="event_intel_hmac")
    if rec is None:
        raise HTTPException(status_code=422, detail={"errors": list(errors)})
    open_gate = getattr(request.app.state, "exchange_open_gate", None)
    gate_mon = getattr(request.app.state, "astro_card_gate_monitor", None)
    ptype_u = str(rec.plan.get("pair_type") or rec.authoritative_pair.get("type") or "FR").upper()
    buy_mt = MarketType.SPOT if ptype_u == "SF" else MarketType.FUTURE

    def _opt_str(val: Any) -> str | None:
        return val.strip() if isinstance(val, str) and val.strip() else None

    draft_pname = str(rec.authoritative_pair.get("name") or rec.plan.get("pair_name") or "").strip().upper()
    draft_left = draft_pname.split("-", 1)[0].strip() if "-" in draft_pname else draft_pname
    draft_base = _raw_base_name(draft_left) or _base_name(draft_left)
    draft_sym = _opt_str(rec.plan.get("symbol")) or (
        f"{draft_base}USDT"
        if draft_base and not draft_base.endswith(("USDT", "USDC", "USD"))
        else draft_base
    )
    ingest_delist_blocked, ingest_delist_reason = check_cached_route_delist_block(
        buy_exchange=str(rec.plan.get("buy_exchange") or rec.authoritative_pair.get("buyEx") or ""),
        buy_market_type=buy_mt,
        buy_raw_symbol=_opt_str(rec.plan.get("buy_raw_symbol")),
        sell_exchange=str(rec.plan.get("sell_exchange") or rec.authoritative_pair.get("sellEx") or ""),
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol=_opt_str(rec.plan.get("sell_raw_symbol")),
        symbol=draft_sym or None,
        buy_dex=_opt_str(rec.plan.get("buy_hl_dex")),
        sell_dex=_opt_str(rec.plan.get("sell_hl_dex")),
        open_gate_index=open_gate,
        astro_card_gate_monitor=gate_mon,
    )
    if ingest_delist_blocked and ingest_delist_reason:
        store._items.pop(rec.draft_id, None)
        raise HTTPException(status_code=422, detail=f"合约临近下架/交割，已拒绝接收草案：{ingest_delist_reason}")
    if open_gate is not None:
        req_lev_raw = rec.authoritative_pair.get("leverage")
        try:
            req_lev = int(float(req_lev_raw)) if req_lev_raw is not None else 1
        except (TypeError, ValueError):
            req_lev = 1
        route_max_lev = open_gate.resolve_route_max_leverage(
            buy_exchange=str(rec.plan.get("buy_exchange") or rec.authoritative_pair.get("buyEx") or ""),
            buy_market_type=buy_mt,
            buy_raw_symbol=_opt_str(rec.plan.get("buy_raw_symbol")),
            sell_exchange=str(rec.plan.get("sell_exchange") or rec.authoritative_pair.get("sellEx") or ""),
            sell_market_type=MarketType.FUTURE,
            sell_raw_symbol=_opt_str(rec.plan.get("sell_raw_symbol")),
            buy_dex=_opt_str(rec.plan.get("buy_hl_dex")),
            sell_dex=_opt_str(rec.plan.get("sell_hl_dex")),
        )
        ex_cap = route_max_lev.effective_max_leverage
        if ex_cap is not None and req_lev > ex_cap:
            # 静态 HMAC 草案不可篡改签名载荷，仅附加只读警告提醒人工确认者。
            rec.warnings.append(
                f"静态草案杠杆 {req_lev}x 超过单标的上限（{'；'.join(route_max_lev.limiting_legs(req_lev))}），请人工核实后再提交"
            )
    await store.persist(rec)
    out = rec.to_public_dict()
    out["review_path"] = f"/api/astro/drafts/{rec.draft_id}"
    return out


@router.post("/drafts/preview")
async def preview_web_astro_draft(payload: AstroDraftPreviewRequest, request: Request) -> dict:
    """Web 端研判台人工微调预览：权威重算 FF/SF/FR 暂停态参数并执行同路线冲突检查。"""
    await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
    _admit_draft_rate(request, "web_preview", limit=30)
    return await preview_paused_draft(request, payload, source="web_session")


@router.get("/drafts")
async def list_astro_drafts(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
    return _draft_store(request).list_recent(limit=limit)


@router.post("/drafts/clear-finished")
async def clear_finished_astro_drafts(request: Request) -> dict:
    """安全清空已完结或已过期 Astro 草案（严格保留未过期 pending、submitting、unknown）。"""
    await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
    _admit_draft_rate(request, "web_clear_drafts", limit=15)
    result = await _draft_store(request).clear_finished()
    return {"ok": True, **result}


@router.get("/drafts/{draft_id}")
async def get_astro_draft(
    draft_id: str,
    request: Request,
    deadline_ms: int | None = Query(default=None),
) -> dict:
    await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
    rec = await _draft_store(request).get_async(draft_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    now_ms = int(time.time() * 1000)
    data = rec.to_public_dict(now_ms=now_ms)
    eff_dl = deadline_ms if (deadline_ms and deadline_ms > 0) else rec.plan.get("deadline_ms")
    data["in_reload_blackout"] = is_in_reload_blackout(now_ms, int(eff_dl)) if (eff_dl and int(eff_dl) > 0) else False
    return data


@router.post("/drafts/{draft_id}/confirm")
async def confirm_astro_draft(
    draft_id: str,
    body: AstroDraftConfirmRequest,
    request: Request,
) -> dict:
    """Web 端人工核对二次确认后提交 Astro 安全暂停卡（严格认证 + 统一 pair_lock + 统一 attempts 账本）。"""
    await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
    _admit_draft_rate(request, "web_confirm", limit=20)
    return await execute_confirm_paused_draft(
        request,
        draft_id,
        body,
        allowed_sources=frozenset({"event_intel_hmac", "web_session"}),
    )

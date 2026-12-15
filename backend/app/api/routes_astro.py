import logging
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from math import isfinite

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.routes_arb_mvp import default_max_position, target_credentials
from app.core.security import require_authentication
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
from app.models.opportunity import Opportunity
from app.models.orderbook import DepthValidationResult
from app.models.pair_spread import normalize_pair_spread_symbol
from app.models.settings import AstroCardSettings, FeeSettings, RiskSettings
from app.services.astro_client import AstroClientError, AstroSdkClient
from app.services.astro_drafts import AstroDraftStore, MAX_DRAFT_PAYLOAD_BYTES
from app.services.astro_planner import AstroPairPlanner, AstroPlannerConfig, _base_name, _future_pair_bases
from app.tools.astro_pause_card import (
    decode_plan_b64,
    is_in_reload_blackout,
    submit_with_timeout_recheck,
    validate_and_recompute_plan,
)
from app.services.astro_thresholds import is_ratio_pair_type, parse_positive_decimal, parse_rate_multiply, position_to_pct
from app.services.astro_alerts import _same_logical_exchange_route, _same_logical_route, settings_with_create_overrides
from app.services.arb_mvp_client import ArbMvpClient
from app.services.arb_mvp_planner import ArbMvpPlanner
from app.services.astro_preadd import AstroPreaddService
from app.services.data_filters import ignored_exchange_set, symbol_is_excluded
from app.services.instrument_spreads import instrument_market_age_seconds
from app.services.market_labels import astro_exchange_id, astro_pair_route_variants
from app.services.market_validation_review import ManualReview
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


async def _review_manual_opportunity(
    request: Request,
    opportunity: Opportunity,
    risk_settings: RiskSettings,
    manual_review: ManualReview,
) -> tuple[Opportunity, str | None]:
    validation_service = getattr(request.app.state, "market_validation", None)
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
    plan = planner.plan(opportunity, allow_manual_override=True, thresholds=thresholds)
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
        pair_name = plan.pair["name"]
        warnings = list(plan.warnings)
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
    if opportunity.identity_enforced:
        validation_plan = AstroPairPlanner().plan(opportunity, allow_manual_override=True)
        if not validation_plan.can_submit:
            return AstroAlertActionResult(
                enabled=request.app.state.settings.astro_manual_card_create,
                status="skipped",
                action="market_validation",
                message="；".join(validation_plan.blockers),
                warnings=_unique_warnings(warnings),
            )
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
            if validation is None or not validation.capabilities.manual_card or validation.expires_at <= datetime.now(UTC):
                blockers = [issue.message for issue in validation.blockers] if validation else []
                raise HTTPException(status_code=422, detail="；".join(blockers) or "市场身份未确认或已过期，请刷新报价")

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
        try:
            await _astro_client(request).update_pair(updated)
        except AstroClientError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        card_update_logger.info("astro_card_update pair=%s before=%s after=%s", pair["name"], before, after)
        warnings = (["当前价差已达到开仓线，修改后可能立即开仓"]
                    if payload.open_spread_pct <= opportunity.open_spread_pct else [])
        return AstroAlertActionResult(enabled=True, status="updated", action="update",
                                      pair_name=pair["name"], pair_type=pair["type"],
                                      message=f"开仓/平仓阈值 {before} → {after}", warnings=warnings)


class AstroDraftCreateRequest(BaseModel):
    plan: dict | None = None
    plan_b64: str | None = None


class AstroDraftConfirmRequest(BaseModel):
    confirm_pair_name: str
    deadline_ms: int | None = None
    no_deadline_confirmed: bool = False
    force_reload_ack: bool = False
    dry_run: bool = False


def _draft_store(request: Request) -> AstroDraftStore:
    store = getattr(request.app.state, "astro_draft_store", None)
    if store is None:
        store = AstroDraftStore()
        request.app.state.astro_draft_store = store
    return store


@router.post("/drafts")
async def create_astro_draft(payload: AstroDraftCreateRequest, request: Request) -> dict:
    """接收情报端短 TTL 零凭据草案，按权威 FR 公式独立重算校验并暂存（零 Astro 写入权限）。"""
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

    hmac_secret = getattr(request.app.state.settings, "astro_draft_hmac_secret", "")
    rec, errors = _draft_store(request).create(plan_obj, hmac_secret=hmac_secret)
    if rec is None:
        raise HTTPException(status_code=422, detail={"errors": list(errors)})
    out = rec.to_public_dict()
    out["review_path"] = f"/api/astro/drafts/{rec.draft_id}"
    return out


@router.get("/drafts")
async def list_astro_drafts(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
    return _draft_store(request).list_recent(limit=limit)


@router.get("/drafts/{draft_id}")
async def get_astro_draft(
    draft_id: str,
    request: Request,
    deadline_ms: int | None = Query(default=None),
) -> dict:
    await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
    rec = _draft_store(request).get(draft_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    now_ms = int(time.time() * 1000)
    data = rec.to_public_dict(now_ms=now_ms)
    data["in_reload_blackout"] = is_in_reload_blackout(now_ms, deadline_ms) if (deadline_ms and deadline_ms > 0) else False
    return data


@router.post("/drafts/{draft_id}/confirm")
async def confirm_astro_draft(
    draft_id: str,
    body: AstroDraftConfirmRequest,
    request: Request,
) -> dict:
    """人工核对二次确认后提交 Astro 安全暂停卡（严格认证 + 按路线共享锁 + unknown 防盲重试）。"""
    await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
    store = _draft_store(request)
    rec = store.get(draft_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Draft not found")

    rec.in_flight_refs += 1
    try:
        route_lock = store.route_lock(rec.authoritative_pair)
        async with rec.lock, route_lock:
            now_ms = int(time.time() * 1000)
            if rec.status == "confirmed":
                return {"ok": True, "already_confirmed": True, "message": rec.result_message, "draft": rec.to_public_dict(now_ms=now_ms)}
            if rec.status in ("submitting", "unknown"):
                raise HTTPException(
                    status_code=409,
                    detail=f"草案当前处于 {rec.status} 状态（{rec.result_message or '上笔提交结果未明'}），严禁盲重试，请先只读核查 Astro 卡片列表",
                )
            if rec.is_expired(now_ms):
                rec.status = "expired"
                raise HTTPException(status_code=410, detail="草案已过期，禁止提交")

            expected_name = str(rec.authoritative_pair.get("name", ""))
            if body.confirm_pair_name.strip() != expected_name:
                raise HTTPException(
                    status_code=400,
                    detail=f"二次确认卡片名不匹配：期望 {expected_name}",
                )

            hmac_secret = getattr(request.app.state.settings, "astro_draft_hmac_secret", "")
            recheck = validate_and_recompute_plan(rec.plan, now_ms=now_ms, hmac_secret=hmac_secret)
            if not recheck.ok or recheck.authoritative_pair is None:
                raise HTTPException(status_code=422, detail={"errors": list(recheck.errors)})

            if body.dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "message": "dry-run 权威重算通过，未写入 Astro",
                    "authoritative_pair": recheck.authoritative_pair,
                    "draft": rec.to_public_dict(now_ms=now_ms),
                }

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

            client = _astro_client(request)
            rec.status = "submitting"
            try:
                ok, msg, uncertain = await submit_with_timeout_recheck(
                    client,
                    recheck.authoritative_pair,
                    plan=rec.plan,
                    deadline_ms=body.deadline_ms,
                    no_deadline_confirmed=body.no_deadline_confirmed,
                    force_reload_ack=body.force_reload_ack,
                    hmac_secret=hmac_secret,
                )
            except BaseException as exc:
                rec.status = "unknown"
                rec.result_message = f"提交阶段中断或异常（{type(exc).__name__}: {exc}），状态未明禁止盲重试"
                if isinstance(exc, Exception):
                    raise HTTPException(status_code=502, detail=rec.result_message) from exc
                raise

            rec.result_message = msg
            if ok:
                rec.status = "confirmed"
                rec.confirmed_at_ms = int(time.time() * 1000)
            elif uncertain:
                rec.status = "unknown"
                raise HTTPException(status_code=409, detail=msg)
            else:
                rec.status = "failed"
                raise HTTPException(status_code=409, detail=msg)
            return {"ok": True, "already_confirmed": False, "message": msg, "draft": rec.to_public_dict()}
    finally:
        rec.in_flight_refs = max(0, rec.in_flight_refs - 1)

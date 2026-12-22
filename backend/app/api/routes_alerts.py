from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import ValidationError

from app.api.routes_settings import _settings_repo
from app.db.repositories import AlertEventRepository, AlertRuleRepository
from app.models.alert import AlertEvent, AlertRule
from app.models.settings import (
    AlertMessageTemplateSettings, BigSpreadMute, BigSpreadMuteCreate, BigSpreadMuteRoute,
)
from app.services.alert_metrics import observe_alert_metrics
from app.services.alert_messages import build_alert_message

router = APIRouter(prefix="/alerts")


@router.get("/big-spread-mutes", response_model=list[BigSpreadMute])
async def list_big_spread_mutes(request: Request) -> list[BigSpreadMute]:
    return (await _settings_repo(request).get_risk_settings()).big_spread_alert_mutes


@router.post("/big-spread-mutes", response_model=list[BigSpreadMute])
async def create_big_spread_mute(mute: BigSpreadMuteCreate, request: Request) -> list[BigSpreadMute]:
    stored = BigSpreadMute.model_validate(mute.model_dump(exclude={"duration_hours"}))
    try:
        saved = await _settings_repo(request).mutate_big_spread_mutes(stored, mute=stored)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="大价差屏蔽列表最多 500 条") from exc
    engine = getattr(request.app.state, "semi_signal_engine", None)
    if engine is not None:
        engine.sync_runtime_mutes(saved)
    sentinel_svc = getattr(request.app.state, "arb_sentinel_service", None)
    if sentinel_svc is not None:
        sentinel_svc.sync_runtime_mutes(saved)
    return saved


@router.delete("/big-spread-mutes", response_model=list[BigSpreadMute])
async def delete_big_spread_mute(route: BigSpreadMuteRoute, request: Request) -> list[BigSpreadMute]:
    saved = await _settings_repo(request).mutate_big_spread_mutes(route)
    engine = getattr(request.app.state, "semi_signal_engine", None)
    if engine is not None:
        engine.sync_runtime_mutes(saved)
    sentinel_svc = getattr(request.app.state, "arb_sentinel_service", None)
    if sentinel_svc is not None:
        sentinel_svc.sync_runtime_mutes(saved)
    return saved


def _rule_repo(request: Request) -> AlertRuleRepository:
    repo = getattr(request.app.state, "alert_rule_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Alert repository is not ready")
    return repo


def _event_repo(request: Request) -> AlertEventRepository:
    repo = getattr(request.app.state, "alert_event_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Alert event repository is not ready")
    return repo


def _history_repo(request: Request):
    repo = getattr(request.app.state, "history_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Opportunity history repository is not ready")
    return repo


async def _alert_message_template(request: Request) -> AlertMessageTemplateSettings:
    repo = getattr(request.app.state, "settings_repo", None)
    if repo is None:
        return AlertMessageTemplateSettings()
    return await repo.get_alert_message_template()


def _event_needs_message_rebuild(event: AlertEvent) -> bool:
    return not (
        event.rule_id == "big_spread"
        or event.message.startswith(("【强烈推荐】", "【推荐】", "【需评估】"))
    )


async def _resolve_event_message(
    request: Request,
    event: AlertEvent,
    *,
    rules_by_id: dict[str, AlertRule] | None = None,
    template: AlertMessageTemplateSettings | None = None,
) -> str:
    if not _event_needs_message_rebuild(event):
        return event.message
    rule = (
        rules_by_id.get(event.rule_id)
        if rules_by_id is not None
        else await _rule_repo(request).get(event.rule_id)
    )
    if rule is None:
        return event.message

    history_repo = _history_repo(request)
    rows = await history_repo.list_before(
        opportunity_id=event.opportunity_id,
        before=event.created_at,
        limit=max(rule.consecutive_hits, 1),
    )
    if not rows:
        return event.message

    observations = [observe_alert_metrics(row, row.observed_at) for row in reversed(rows)]
    resolved_template = template if template is not None else await _alert_message_template(request)
    return build_alert_message(
        rule,
        rows[0],
        observations=observations,
        template=resolved_template.model_copy(update={"format": "detailed"}),
        include_rating=False,
    )


@router.get("/rules", response_model=list[AlertRule])
async def list_rules(request: Request) -> list[AlertRule]:
    return await _rule_repo(request).list()


@router.post("/rules", response_model=AlertRule)
async def create_rule(
    rule: AlertRule,
    request: Request,
) -> AlertRule:
    return await _rule_repo(request).create(rule)


@router.put("/rules/{rule_id}", response_model=AlertRule)
async def update_rule(
    rule_id: str,
    rule: AlertRule,
    request: Request,
) -> AlertRule:
    updated = rule.model_copy(update={"id": rule_id})
    return await _rule_repo(request).upsert(updated)


@router.delete("/rules/{rule_id}")
async def delete_rule(
    rule_id: str,
    request: Request,
) -> dict[str, str]:
    await _rule_repo(request).delete(rule_id)
    return {"status": "deleted"}


@router.get("/events", response_model=list[AlertEvent])
async def list_events(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[AlertEvent]:
    events = await _event_repo(request).list(limit=limit)
    rules_by_id: dict[str, AlertRule] | None = None
    template: AlertMessageTemplateSettings | None = None
    resolved: list[AlertEvent] = []
    for event in events:
        if _event_needs_message_rebuild(event):
            if rules_by_id is None:
                rules_by_id = {rule.id: rule for rule in await _rule_repo(request).list()}
            if rules_by_id.get(event.rule_id) is not None and template is None:
                template = await _alert_message_template(request)
        resolved_message = await _resolve_event_message(
            request,
            event,
            rules_by_id=rules_by_id,
            template=template,
        )
        resolved.append(event.model_copy(update={"message": resolved_message}))
    return resolved


@router.post("/test", response_model=AlertEvent)
async def create_test_event(
    request: Request,
) -> AlertEvent:
    event = AlertEvent(
        rule_id="manual-test",
        opportunity_id="manual-test",
        symbol="TESTUSDT",
        status="sent",
        message="Manual alert test from dashboard",
        created_at=datetime.now(UTC),
    )
    return await _event_repo(request).create(event)

"""期权雷达二期 M3 监控告警与持仓管理路由（全鉴权、脱敏错误与防刷限流）。"""

import logging
import sqlite3
import time
from typing import Annotated, Self

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.db.options_monitor_repo import (
    OptionsMonitorConflictError,
    OptionsMonitorNotFoundError,
    OptionsMonitorQuotaError,
    OptionsMonitorRateLimitError,
    OptionsMonitorRepository,
)
from app.models.options_monitor import (
    MAX_ALERT_RULES,
    MAX_LIST_EVENTS_LIMIT,
    MAX_OPEN_POSITIONS,
    AlertSourceType,
    DeliveryStatus,
    OptionsAlertEventRecord,
    OptionsAlertRuleCreate,
    OptionsAlertRuleRecord,
    OptionsAlertRuleUpdate,
    OptionsMonitorSettings,
    OptionsMonitorStatusResponse,
    OptionsPositionCloseRequest,
    OptionsPositionCreate,
    OptionsPositionRecord,
    OptionsPositionUpdate,
    OptionsTestNotifyResponse,
    PositionStatus,
)
from app.services.options.monitor_service import OptionsRadarMonitor
from app.services.options.providers.base import OptionsUpstreamError

router = APIRouter(prefix="/options/radar/monitor")
logger = logging.getLogger(__name__)

ResourceIdPath = Annotated[
    str,
    Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
]


class OptionsMonitorSettingsPatch(BaseModel):
    """期权雷达监控全局配置局部更新入参（仅覆盖显式传入的字段）。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    enabled: bool | None = None
    poll_interval_seconds: int | None = Field(default=None, ge=30, le=600)
    default_cooldown_minutes: int | None = Field(default=None, ge=5, le=1440)
    quiet_hours_enabled: bool | None = None
    quiet_start_hour_utc8: int | None = Field(default=None, ge=0, le=23)
    quiet_end_hour_utc8: int | None = Field(default=None, ge=0, le=23)
    quiet_allow_critical: bool | None = None
    max_notifications_per_cycle: int | None = Field(default=None, ge=1, le=20)
    retention_days: int | None = Field(default=None, ge=7, le=90)
    record_mobile: bool | None = None

    @model_validator(mode="after")
    def reject_explicit_nulls(self) -> Self:
        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"字段 {field_name} 不允许设置为 null")
        return self


class DeleteMonitorResourceResponse(BaseModel):
    """删除期权监控规则或持仓响应。"""

    model_config = ConfigDict(allow_inf_nan=False)

    deleted: bool
    id: str


def _require_monitor_deps(
    request: Request,
) -> tuple[OptionsRadarMonitor, OptionsMonitorRepository]:
    """校验监控服务与持久化仓储均已就绪，降级或未初始化时统一返回脱敏 503。"""
    monitor = getattr(request.app.state, "options_radar_monitor", None)
    repo = getattr(request.app.state, "options_monitor_repo", None)
    if monitor is None or repo is None:
        raise HTTPException(status_code=503, detail="期权雷达监控服务暂未就绪")
    return monitor, repo


def _raise_if_sqlite_busy(exc: sqlite3.OperationalError) -> None:
    """将 SQLite 锁等待超时/忙锁统一映射为脱敏 HTTP 503，其余数据库异常继续上抛。"""
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        logger.warning("期权监控数据库写锁繁忙: error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="监控数据存储繁忙，请稍后重试") from exc
    raise exc


def _now_ms(monitor: OptionsRadarMonitor) -> int:
    wall = getattr(monitor, "wall", None)
    if callable(wall):
        return max(1, int(wall() * 1000))
    return max(1, int(time.time() * 1000))


def _sanitize_rule_conflict(exc: OptionsMonitorConflictError) -> str:
    if "已损坏" in str(exc):
        return "规则参数已损坏，请提交完整 params 字段覆盖修复"
    return "监控规则版本冲突，请刷新后重试"


def _sanitize_position_update_conflict(exc: OptionsMonitorConflictError) -> str:
    if "非活跃" in str(exc):
        return "非活跃持仓不允许编辑"
    return "持仓版本冲突，请刷新后重试"


def _sanitize_position_close_conflict(exc: OptionsMonitorConflictError) -> str:
    text = str(exc)
    if "已到期" in text:
        return "已到期持仓不可再执行手动平仓"
    if "已平仓" in text:
        return "持仓已平仓且平仓参数与既有记录冲突"
    return "持仓版本冲突，请刷新后重试"


def _sanitize_position_value_error(exc: ValueError, *, context: str) -> str:
    text = str(exc)
    if "opened_at_ms" in text:
        return "开仓时间不能晚于到期时间"
    if "closed_at_ms" in text:
        return "平仓时间不能早于开仓时间"
    if "close_price_currency" in text:
        return "平仓计价币种与交易所或标的不匹配"
    if "entry_fee_currency" in text or "entry_native_price" in text:
        return "持仓费用币种或原币价格与交易所或标的不匹配"
    if "take_profit_pct" in text:
        return "止盈比例超出该持仓方向允许范围"
    if "不允许设置为 null" in text:
        return "必填持仓字段不允许为空"
    if context == "close":
        return "平仓参数无效，请检查平仓价格、币种与时间"
    if context == "update":
        return "持仓更新参数无效，请检查计价币种与阈值配置"
    return "持仓参数无效，请检查合约规格与费用配置"


@router.get("/status", response_model=OptionsMonitorStatusResponse)
async def get_status(request: Request) -> OptionsMonitorStatusResponse:
    """获取期权雷达监控总览状态、有效运行模式与投递健康度。"""
    monitor, _ = _require_monitor_deps(request)
    try:
        return await monitor.get_status()
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.put("/settings", response_model=OptionsMonitorSettings)
async def update_settings(
    request: Request,
    payload: OptionsMonitorSettings,
) -> OptionsMonitorSettings:
    """全量保存期权雷达监控全局配置。"""
    _, repo = _require_monitor_deps(request)
    try:
        return await repo.save_settings(payload)
    except (ValidationError, ValueError) as exc:
        logger.warning("全量保存期权监控配置校验失败: error=%s", type(exc).__name__)
        raise HTTPException(status_code=422, detail="监控配置参数无效") from exc
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.patch("/settings", response_model=OptionsMonitorSettings)
async def patch_settings(
    request: Request,
    payload: OptionsMonitorSettingsPatch,
) -> OptionsMonitorSettings:
    """单事务局部更新期权雷达监控全局配置（保留未传字段并执行完整校验）。"""
    _, repo = _require_monitor_deps(request)
    updates = {
        field_name: getattr(payload, field_name)
        for field_name in payload.model_fields_set
    }
    try:
        return await repo.patch_settings(updates)
    except (ValidationError, ValueError) as exc:
        if "静默起止小时不能相同" in str(exc):
            raise HTTPException(status_code=422, detail="静默起止小时不能相同") from exc
        raise HTTPException(status_code=422, detail="监控配置参数无效") from exc
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.get("/rules", response_model=list[OptionsAlertRuleRecord])
async def list_rules(request: Request) -> list[OptionsAlertRuleRecord]:
    """列出全部有效监控规则。"""
    _, repo = _require_monitor_deps(request)
    try:
        return await repo.list_rules()
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.post("/rules", response_model=OptionsAlertRuleRecord, status_code=201)
async def create_rule(
    request: Request,
    payload: OptionsAlertRuleCreate,
) -> OptionsAlertRuleRecord:
    """新建期权监控规则（受 40 条硬上限保护）。"""
    monitor, repo = _require_monitor_deps(request)
    try:
        return await repo.create_rule(payload, now_ms=_now_ms(monitor))
    except OptionsMonitorQuotaError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"监控规则数量已达上限（最多 {MAX_ALERT_RULES} 条）",
        ) from exc
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="监控规则参数无效") from exc
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.put("/rules/{rule_id}", response_model=OptionsAlertRuleRecord)
async def update_rule(
    request: Request,
    rule_id: ResourceIdPath,
    payload: OptionsAlertRuleUpdate,
) -> OptionsAlertRuleRecord:
    """更新指定监控规则（支持乐观修订号校验）。"""
    monitor, repo = _require_monitor_deps(request)
    try:
        return await repo.update_rule(rule_id, payload, now_ms=_now_ms(monitor))
    except OptionsMonitorNotFoundError as exc:
        raise HTTPException(status_code=404, detail="监控规则不存在") from exc
    except OptionsMonitorConflictError as exc:
        raise HTTPException(status_code=409, detail=_sanitize_rule_conflict(exc)) from exc
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail="监控规则参数无效，请检查交易所范围与规则参数",
        ) from exc
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.delete("/rules/{rule_id}", response_model=DeleteMonitorResourceResponse)
async def delete_rule(
    request: Request,
    rule_id: ResourceIdPath,
) -> DeleteMonitorResourceResponse:
    """删除指定监控规则及其关联状态（不存在时返回 404）。"""
    _, repo = _require_monitor_deps(request)
    try:
        deleted = await repo.delete_rule(rule_id)
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover
    if not deleted:
        raise HTTPException(status_code=404, detail="监控规则不存在")
    return DeleteMonitorResourceResponse(deleted=True, id=rule_id)


@router.get("/positions", response_model=list[OptionsPositionRecord])
async def list_positions(
    request: Request,
    status: PositionStatus | None = None,
    with_valuation: bool = False,
) -> list[OptionsPositionRecord]:
    """列出持仓记录；仅在 with_valuation=True 时对活跃持仓复用缓存估值并隔离异常。"""
    monitor, repo = _require_monitor_deps(request)
    try:
        rows = await repo.list_positions(status=status)
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover
    if with_valuation:
        try:
            return await monitor.valuate_positions(rows)
        except Exception as exc:  # noqa: BLE001
            logger.warning("期权持仓批量估值降级: error=%s", type(exc).__name__)
            return rows
    return rows


@router.post("/positions", response_model=OptionsPositionRecord, status_code=201)
async def create_position(
    request: Request,
    payload: OptionsPositionCreate,
) -> OptionsPositionRecord:
    """新建手工登记期权持仓（优先核验实时公开链并固化合约规格）。"""
    monitor, repo = _require_monitor_deps(request)
    try:
        resolved_data, verified = await monitor.resolve_position_contract(payload)
        return await repo.create_position(
            resolved_data,
            contract_verified=verified,
            now_ms=_now_ms(monitor),
        )
    except OptionsMonitorQuotaError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"活跃持仓数量已达上限（最多 {MAX_OPEN_POSITIONS} 条）",
        ) from exc
    except OptionsUpstreamError as exc:
        logger.warning("新建持仓核验公开期权链失败: error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="公开期权链暂不可用，请稍后重试") from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_sanitize_position_value_error(exc, context="create"),
        ) from exc
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.put("/positions/{pos_id}", response_model=OptionsPositionRecord)
async def update_position(
    request: Request,
    pos_id: ResourceIdPath,
    payload: OptionsPositionUpdate,
) -> OptionsPositionRecord:
    """更新活跃持仓成本、备注与提醒阈值（支持乐观修订号校验）。"""
    monitor, repo = _require_monitor_deps(request)
    try:
        return await repo.update_position(pos_id, payload, now_ms=_now_ms(monitor))
    except OptionsMonitorNotFoundError as exc:
        raise HTTPException(status_code=404, detail="持仓记录不存在") from exc
    except OptionsMonitorConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=_sanitize_position_update_conflict(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_sanitize_position_value_error(exc, context="update"),
        ) from exc
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.post("/positions/{pos_id}/close", response_model=OptionsPositionRecord)
async def close_position(
    request: Request,
    pos_id: ResourceIdPath,
    payload: OptionsPositionCloseRequest,
) -> OptionsPositionRecord:
    """整笔手动平仓（同参数重试幂等返回已有记录，参数冲突返回 409）。"""
    monitor, repo = _require_monitor_deps(request)
    try:
        return await repo.close_position(pos_id, payload, now_ms=_now_ms(monitor))
    except OptionsMonitorNotFoundError as exc:
        raise HTTPException(status_code=404, detail="持仓记录不存在") from exc
    except OptionsMonitorConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=_sanitize_position_close_conflict(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_sanitize_position_value_error(exc, context="close"),
        ) from exc
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.delete("/positions/{pos_id}", response_model=DeleteMonitorResourceResponse)
async def delete_position(
    request: Request,
    pos_id: ResourceIdPath,
) -> DeleteMonitorResourceResponse:
    """删除持仓记录及其关联监控状态（不存在时返回 404）。"""
    _, repo = _require_monitor_deps(request)
    try:
        deleted = await repo.delete_position(pos_id)
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover
    if not deleted:
        raise HTTPException(status_code=404, detail="持仓记录不存在")
    return DeleteMonitorResourceResponse(deleted=True, id=pos_id)


@router.get("/events", response_model=list[OptionsAlertEventRecord])
async def list_events(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_EVENTS_LIMIT)] = 50,
    source_type: AlertSourceType | None = None,
    delivery_status: DeliveryStatus | None = None,
) -> list[OptionsAlertEventRecord]:
    """按时间倒序查询期权监控告警事件（上限 100 条）。"""
    _, repo = _require_monitor_deps(request)
    try:
        return await repo.list_events(
            limit=limit,
            source_type=source_type,
            delivery_status=delivery_status,
        )
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover


@router.post("/test-notify", response_model=OptionsTestNotifyResponse)
async def send_test_notify(request: Request) -> OptionsTestNotifyResponse:
    """触发飞书连通性测试通知（受 60 秒全局持久化冷却与实发硬门禁保护）。"""
    monitor, _ = _require_monitor_deps(request)
    try:
        return await monitor.send_test_notify()
    except OptionsMonitorRateLimitError as exc:
        remaining = getattr(exc, "retry_after_seconds", None)
        if remaining is None:
            remaining = getattr(exc, "remaining_seconds", 0)
        retry_after = max(1, int(remaining))
        raise HTTPException(
            status_code=429,
            detail=f"测试通知冷却中，请 {retry_after} 秒后再试",
            headers={"Retry-After": str(retry_after)},
        ) from exc
    except OptionsMonitorConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail="测试通知事件状态冲突，请稍后重试",
        ) from exc
    except sqlite3.OperationalError as exc:
        _raise_if_sqlite_busy(exc)
        raise  # pragma: no cover

"""已开持仓爆仓风险监控轻量 API（/api/liq-risk/overview 与 /api/liq-risk/config）。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.models.position_liq_risk import (
    LiqRiskConfigUpdateRequest,
    LiqRiskOverviewResponse,
)
from app.services.position_liq_monitor import LiquidationRiskMonitorService

router = APIRouter(prefix="/liq-risk", tags=["liq-risk"])


def _service(request: Request) -> LiquidationRiskMonitorService:
    svc = getattr(request.app.state, "position_liq_monitor", None)
    if svc is None:
        raise HTTPException(503, "爆仓风控监控服务未初始化")
    return svc


@router.get("/overview", response_model=LiqRiskOverviewResponse)
async def get_liq_risk_overview(
    request: Request,
    refresh: bool = Query(default=False),
) -> LiqRiskOverviewResponse:
    svc = _service(request)
    if not svc._config_loaded:
        await svc.load_config()
    if refresh:
        await svc.manual_refresh()
    return svc.build_overview()


@router.put("/config", response_model=LiqRiskOverviewResponse)
async def update_liq_risk_config(
    request: Request,
    body: LiqRiskConfigUpdateRequest,
) -> LiqRiskOverviewResponse:
    svc = _service(request)
    try:
        await svc.update_config(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return svc.build_overview()

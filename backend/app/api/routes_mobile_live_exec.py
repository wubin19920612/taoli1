import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from app.api import routes_live_exec
from app.api.mobile_query_utils import MobileQueryLimits
from app.core.security import require_session
from app.exchanges.base import utc_now

router = APIRouter(prefix="/live-exec", dependencies=[Depends(require_session)])
logger = logging.getLogger(__name__)


def _limits(request: Request, attribute: str, label: str) -> MobileQueryLimits:
    state = request.app.state
    limits = getattr(state, attribute, None)
    if limits is None:
        limits = MobileQueryLimits(
            set(), logger=logger, label=label, log_upstream=logger.warning,
            min_start_interval_seconds=1,
        )
        setattr(state, attribute, limits)
    return limits


def _overview_limits(request: Request) -> MobileQueryLimits:
    return _limits(request, "mobile_live_exec_overview_limits", "实盘概览")


def _trades_limits(request: Request) -> MobileQueryLimits:
    return _limits(request, "mobile_live_exec_trades_limits", "实盘成交")


@router.get("/overview")
async def get_overview(
    request: Request,
    response: Response,
    stats_days: Annotated[int, Query(ge=1, le=90)] = 7,
    trades_limit: Annotated[int, Query(ge=1, le=200)] = 30,
) -> dict:
    routes_live_exec.validate_query(request, {"stats_days", "trades_limit"})
    response.headers["Cache-Control"] = "no-store"
    with _overview_limits(request).query(request.state.auth_session_hash):
        summary, positions, trades, stats = await asyncio.gather(
            routes_live_exec.proxy(request, "summary"),
            routes_live_exec.proxy(request, "positions"),
            routes_live_exec.proxy(request, "trades", {"limit": trades_limit}),
            routes_live_exec.proxy(request, "stats", {"days": stats_days}),
        )
    observed_at = utc_now().isoformat().replace("+00:00", "Z")
    if not summary.get("available") or not isinstance(summary.get("data"), dict):
        error = summary.get("error") if not summary.get("available") else "invalid_json"
        return {
            "observed_at": observed_at, "available": False, "error": error or "unavailable",
            "summary": None, "positions": None, "trades": None, "stats": None, "section_errors": {},
        }

    sections = {}
    section_errors = {}
    for name, result, expected_type in (
        ("positions", positions, list), ("trades", trades, list), ("stats", stats, dict),
    ):
        if result.get("available") and isinstance(result.get("data"), expected_type):
            sections[name] = result["data"]
        else:
            sections[name] = None
            section_errors[name] = result.get("error") or "invalid_json"
    return {
        "observed_at": observed_at, "available": True, "error": None,
        "summary": summary["data"], **sections, "section_errors": section_errors,
    }


@router.get("/trades")
async def get_trades(
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with _trades_limits(request).query(request.state.auth_session_hash):
        result = await routes_live_exec.get_trades(request, limit=limit, before=before)
    if result.get("available") and isinstance(result.get("data"), list):
        return {"available": True, "data": result["data"], "error": None}
    error = result.get("error") if not result.get("available") else "invalid_json"
    return {"available": False, "data": None, "error": error or "unavailable"}

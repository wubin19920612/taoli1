import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.api import routes_live_exec
from app.api.mobile_query_utils import MobileQueryLimits, redact_upstream
from app.core.security import require_session
from app.exchanges.base import utc_now
from app.services.live_exec_display import build_display_catalog_response

router = APIRouter(prefix="/live-exec", dependencies=[Depends(require_session)])
logger = logging.getLogger(__name__)
UTC_CURSOR_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-]00:00)"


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


def _validate_depth(value: object, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("json_too_deep")
    if isinstance(value, dict):
        for item in value.values():
            _validate_depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_depth(item, depth + 1)


def _json_response(payload: dict) -> Response:
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return Response(content=body, media_type="application/json", headers={"Cache-Control": "no-store"})


async def _safe_proxy(request: Request, resource: str, params: dict | None = None) -> dict:
    try:
        result = await routes_live_exec.proxy(request, resource, params)
        if result.get("available"):
            _validate_depth(result["data"])
            json.dumps(result["data"], ensure_ascii=False, allow_nan=False).encode("utf-8")
        return result
    except asyncio.CancelledError:
        raise
    except Exception:
        return {"available": False, "error": "invalid_json"}


def _redact_error_value(value: object) -> str | None:
    if value is None:
        return None
    return redact_upstream(value) if isinstance(value, str) else "[已隐藏]"


def _redact_summary(summary: dict) -> dict:
    data = summary.copy()
    if "last_error" in data and data["last_error"] is not None:
        data["last_error"] = _redact_error_value(data["last_error"])
    if isinstance(data.get("accounts"), dict):
        accounts = data["accounts"].copy()
        for name, account in accounts.items():
            if isinstance(account, dict) and account.get("error") is not None:
                accounts[name] = {**account, "error": _redact_error_value(account["error"])}
        data["accounts"] = accounts
    return data


@router.get("/display-catalog", response_model=None)
async def get_display_catalog(request: Request) -> Response:
    routes_live_exec.validate_query(request, set())
    return build_display_catalog_response(request)


@router.get("/overview", response_model=None)
async def get_overview(
    request: Request,
    stats_days: Annotated[int, Query(ge=1, le=90)] = 7,
    trades_limit: Annotated[int, Query(ge=1, le=200)] = 30,
) -> Response:
    routes_live_exec.validate_query(request, {"stats_days", "trades_limit"})
    with _overview_limits(request).query(request.state.auth_session_hash):
        tasks = (
            asyncio.create_task(_safe_proxy(request, "summary")),
            asyncio.create_task(_safe_proxy(request, "positions")),
            asyncio.create_task(_safe_proxy(request, "trades", {"limit": trades_limit})),
            asyncio.create_task(_safe_proxy(request, "stats", {"days": stats_days})),
        )
        try:
            # Cancel children only in the handler below so their cleanup is not cancelled twice.
            summary, positions, trades, stats = await asyncio.gather(
                *(asyncio.shield(task) for task in tasks)
            )
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            waiter = asyncio.ensure_future(asyncio.gather(*tasks, return_exceptions=True))
            while not waiter.done():
                try:
                    await asyncio.shield(waiter)
                except asyncio.CancelledError:
                    pass
            raise
    observed_at = utc_now().isoformat().replace("+00:00", "Z")
    if not summary.get("available") or not isinstance(summary.get("data"), dict):
        error = summary.get("error") if not summary.get("available") else "invalid_json"
        return _json_response({
            "observed_at": observed_at, "available": False, "error": error or "unavailable",
            "summary": None, "positions": None, "trades": None, "stats": None, "section_errors": {},
        })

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
    return _json_response({
        "observed_at": observed_at, "available": True, "error": None,
        "summary": _redact_summary(summary["data"]), **sections, "section_errors": section_errors,
    })


@router.get("/trades", response_model=None)
async def get_trades(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: str | None = None,
) -> Response:
    routes_live_exec.validate_query(request, {"limit", "before"})
    params: dict[str, str | int] = {"limit": limit}
    if before is not None:
        if not re.fullmatch(UTC_CURSOR_PATTERN, before):
            raise HTTPException(status_code=422, detail="invalid_before")
        try:
            datetime.fromisoformat(before.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid_before") from None
        params["before"] = before
    with _trades_limits(request).query(request.state.auth_session_hash):
        result = await _safe_proxy(request, "trades", params)
    if result.get("available") and isinstance(result.get("data"), list):
        return _json_response({"available": True, "data": result["data"], "error": None})
    error = result.get("error") if not result.get("available") else "invalid_json"
    return _json_response({"available": False, "data": None, "error": error or "unavailable"})

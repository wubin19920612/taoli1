"""Session-bound proxy for the CrossEx manual opening workflow."""

import asyncio
import hashlib
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from decimal import Decimal
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.core.security import require_session

_LOGGER = logging.getLogger("taoli1.audit.live_exec")
_PREFIX = "/manual-open"
_NO_STORE = {"Cache-Control": "no-store"}
_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,12})?")
_PREFLIGHT_FIELDS = {
    "client_request_id", "pair_ref", "catalog_revision", "entry_mode", "size",
    "max_slippage_bps", "min_net_spread_bps", "reason",
}
_SUBMIT_FIELDS = {"client_request_id", "preflight_token", "quote_hash", "confirm"}
_ACKS = {"oi_missing", "volume_too_low"}
_WINDOWS = {"preflight": 1.0, "requests": 3.0}
_RATE_LIMITS: dict[str, OrderedDict[str, float]] = {name: OrderedDict() for name in _WINDOWS}
_RATE_LOCK = Lock()
_OK_STATUSES = {"candidates": {200}, "status": {200}, "preflight": {202}, "requests": {200, 202}}

_CONFLICTS = {
    "idempotency_conflict": "同一请求号已用于不同请求",
    "preflight_not_ready": "预检尚未就绪",
    "preflight_consumed": "该预检已被使用",
    "quote_expired": "报价已过期",
    "quote_hash_mismatch": "确认的报价与预检报价不一致",
    "ack_required": "请确认预检中的风险提示",
    "catalog_changed": "合约目录已更新",
    "config_version_changed": "实盘配置已更新",
    "opening_in_progress": "已有开仓请求正在处理",
    "manual_open_disabled": "手动开仓未启用",
    "live_required": "当前模式不允许实盘开仓",
    "opening_paused": "开仓已暂停",
    "engine_halted": "实盘引擎已停机",
    "engine_halting": "实盘引擎正在停机",
    "engine_shutting_down": "实盘服务正在关闭",
    "risk_stopped": "风控已暂停开仓",
    "stop_locked": "实盘开仓已被锁定",
    "flatten_pending": "平仓操作尚未完成",
    "position_mismatch": "持仓数据不一致",
    "base_occupied": "该标的已有持仓或开仓任务",
    "position_limit": "已达到持仓数量上限",
    "manual_position_limit": "已达到手动持仓数量上限",
    "leg_notional_limit": "单腿名义金额超过上限",
    "total_notional_limit": "总名义金额超过上限",
    "margin_insufficient": "可用保证金不足",
    "margin_unverified": "无法核实保证金",
    "market_unavailable": "合约市场不可用",
    "mapping_unconfirmed": "合约映射尚未确认",
    "mapping_ratio_mismatch": "合约映射倍率不一致",
    "category_forbidden": "该类别不允许开仓",
    "external_contract_forbidden": "该外部合约不允许开仓",
    "dex_disabled": "该 DEX 未启用",
    "instrument_cooldown": "合约处于冷却期",
    "oi_fraction_exceeded": "开仓规模超过持仓量占比上限",
    "book_stale": "盘口数据已过期",
    "book_skew": "两腿盘口时间差过大",
    "lighter_ws_unavailable": "Lighter 实时盘口不可用",
    "depth_insufficient": "盘口深度不足",
    "price_grid_invalid": "价格不符合合约格点",
    "spread_below_min": "净价差低于设定下限",
    "fees_unavailable": "手续费数据不可用",
    "fx_unavailable": "汇率数据不可用",
    "funding_unknown_or_near": "资金费数据缺失或临近结算",
    "funding_blacklist": "合约受资金费风控限制",
}
_ERRORS = {
    400: {
        "invalid_body": "请求体无效",
        "invalid_query": "查询参数无效",
        "invalid_idempotency_key": "请求号无效或与幂等键不一致",
        "invalid_size": "开仓数量或金额无效",
        "invalid_protection": "滑点或净价差保护参数无效",
        "unsupported_entry_mode": "实盘服务不支持该开仓模式",
    },
    401: {"upstream_auth_failed": "实盘服务认证失败"},
    403: {
        "admin_required": "实盘服务拒绝管理权限",
        "csrf_failed": "请求来源校验失败，请从本站实盘页面操作",
        "session_binding_invalid": "当前会话与预检会话不一致",
    },
    404: {"request_not_found": "未找到该手动开仓请求"},
    409: _CONFLICTS,
    413: {"body_too_large": "请求体超过 8192 字节限制"},
    429: {"rate_limited": "操作过于频繁，请稍后再试"},
    502: {
        "invalid_upstream_response": "实盘服务响应无效，请按原请求号查态核实",
        "upstream_unreachable": "实盘服务连接失败，请按原请求号查态核实",
    },
    503: {"busy": "实盘服务繁忙，请稍后查态"},
    504: {"upstream_timeout": "实盘服务查态超时，请稍后查询"},
}
_FALLBACKS = {
    "temporarily_unavailable": "实盘服务暂不可用，请稍后刷新核实",
    "recovery_required": "请按原请求号查态核实实盘服务结果",
}


def reset_rate_limits() -> None:
    with _RATE_LOCK:
        for sessions in _RATE_LIMITS.values():
            sessions.clear()


def _take_slot(operation: str, session_hash: str) -> bool:
    with _RATE_LOCK:
        now = monotonic()
        sessions = _RATE_LIMITS[operation]
        while sessions and next(iter(sessions.values())) <= now:
            sessions.popitem(last=False)
        if session_hash in sessions:
            return False
        sessions[session_hash] = now + _WINDOWS[operation]
        return True


def _error(
    status: int, code: str, *, write: bool = False, blocking_codes: list[str] | None = None,
) -> JSONResponse:
    detail = _FALLBACKS.get(code) or _ERRORS[status][code]
    payload = {"error": code, "detail": detail}
    if write and status == 504:
        payload["detail"] = "实盘服务受理超时，结果可能已生效，请按原请求号查态核实"
        payload["retry_policy"] = "query_only"
    if blocking_codes is not None:
        payload["blocking_codes"] = blocking_codes
    return JSONResponse(payload, status_code=status, headers=_NO_STORE)


def _matches(pattern: re.Pattern | str, value) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _visible(value, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and value.isprintable() and bool(value.strip())


def _query(request: Request, operation: str) -> dict[str, str]:
    allowed = {"q", "cursor", "limit"} if operation == "candidates" else set()
    query = request.query_params
    if any(key not in allowed or len(query.getlist(key)) != 1 for key in query):
        raise HTTPException(400, "invalid_query")
    q = query.get("q", "")
    cursor = query.get("cursor")
    limit = query.get("limit")
    if ((q and (len(q) > 64 or not q.isprintable()))
            or (cursor is not None and not _matches(r"[A-Za-z0-9._:-]{1,128}", cursor))):
        raise HTTPException(400, "invalid_query")
    if limit is not None:
        digits = limit.lstrip("0")
        if not _matches(r"[0-9]{1,3}", digits) or not 1 <= int(digits) <= 200:
            raise HTTPException(400, "invalid_query")
    return dict(query)


def _validate_preflight(body: dict) -> None:
    revision = body["catalog_revision"]
    if (not _matches(r"[A-Za-z0-9_.:|/-]{3,160}", body["pair_ref"])
            or not (_visible(revision, 128) or type(revision) is int and revision >= 0)
            or not _visible(body["reason"], 200)):
        raise HTTPException(400, "invalid_body")
    if body["entry_mode"] != "taker_taker":
        raise HTTPException(400, "unsupported_entry_mode")
    size = body["size"]
    if (not isinstance(size, dict) or size.keys() != {"kind", "value"}
            or size["kind"] not in ("notional_usdt", "common_base_qty")
            or not _matches(_DECIMAL, size["value"]) or Decimal(size["value"]) <= 0):
        raise HTTPException(400, "invalid_size")
    slippage = body["max_slippage_bps"]
    spread = body["min_net_spread_bps"]
    if (not _matches(_DECIMAL, slippage) or not 1 <= Decimal(slippage) <= 30
            or not _matches(_DECIMAL, spread) or not 0 <= Decimal(spread) <= 300):
        raise HTTPException(400, "invalid_protection")


def _validate_submit(body: dict) -> None:
    acks = body.get("acks", {})
    if (body["confirm"] is not True
            or not _matches(r"[A-Za-z0-9._-]{16,128}", body["preflight_token"])
            or not _matches(r"[0-9a-f]{16,128}", body["quote_hash"])
            or not isinstance(acks, dict) or not acks.keys() <= _ACKS
            or any(type(value) is not bool for value in acks.values())):
        raise HTTPException(400, "invalid_body")


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# The dashboard has one operator identity. The authenticated session hash binds
# a preflight to its actual session independently of this stable actor scope.
_ACTOR_HASH = _sha256("taoli1:dashboard")


def _reject_non_finite(value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _upstream_result(response: httpx.Response, operation: str, request_id: str) -> tuple[JSONResponse, str]:
    status = response.status_code
    write = operation in _WINDOWS
    if status == 401:
        return _error(401, "upstream_auth_failed"), "upstream_auth_failed"
    if operation == "status" and status == 404:
        return _error(404, "request_not_found"), "request_not_found"
    try:
        data = json.loads(response.content, parse_constant=_reject_non_finite)
    except (ValueError, RecursionError):
        data = None
    if status in _OK_STATUSES[operation]:
        if isinstance(data, dict):
            valid = not write or (
                data.get("client_request_id") == request_id
                and isinstance(data.get("state"), str) and data["state"].isprintable()
                and bool(data["state"].strip())
            )
            if operation == "preflight":
                token = data.get("preflight_token")
                valid = valid and data.get("state") == "PREFLIGHTING" and isinstance(token, str) and bool(token.strip())
            if valid:
                try:
                    return JSONResponse({"available": True, "data": data}, status_code=status, headers=_NO_STORE), "ok"
                except (ValueError, RecursionError):
                    pass
        return _error(502, "invalid_upstream_response"), "invalid_upstream_response"
    if status not in _ERRORS:
        return _error(502, "invalid_upstream_response"), "invalid_upstream_response"
    code = data.get("error") if isinstance(data, dict) else None
    if not isinstance(code, str) or code not in _ERRORS[status]:
        code = "recovery_required" if status == 409 else "temporarily_unavailable"
        return _error(status, code, write=write), code
    blocking = data.get("blocking_codes") if status == 409 else None
    if not isinstance(blocking, list) or not all(isinstance(item, str) and item in _CONFLICTS for item in blocking):
        blocking = None
    return _error(status, code, write=write, blocking_codes=blocking), code


async def _forward(
    request: Request, operation: str, request_id: str, query: dict[str, str], body: dict | None,
) -> tuple[JSONResponse, str]:
    settings = request.app.state.settings
    write = body is not None
    base_url = settings.crossex_exec_url
    read_token = settings.crossex_exec_api_key
    token = settings.crossex_exec_admin_token if write else read_token
    try:
        parsed = urlsplit(base_url)
        if (not token or (write and token == read_token)
                or parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise ValueError("invalid_configuration")
    except ValueError:
        return _error(503, "temporarily_unavailable"), "temporarily_unavailable"
    headers = {"X-Api-Token": token}
    if write:
        session_hash = request.state.auth_session_hash
        if not _take_slot(operation, session_hash):
            return _error(429, "rate_limited"), "rate_limited"
        headers.update({
            "Idempotency-Key": request_id,
            "X-Live-Exec-Actor-Hash": _ACTOR_HASH,
            "X-Live-Exec-Session-Hash": session_hash,
        })
    resource = f"requests/{request_id}" if operation == "status" else operation
    url = base_url.rstrip("/") + "/api/v1" + _PREFIX + "/" + resource
    try:
        async with asyncio.timeout(3.0):
            async with httpx.AsyncClient(timeout=3.0, trust_env=False, follow_redirects=False) as client:
                response = await client.request(request.method, url, headers=headers, params=query, json=body)
    except (httpx.TimeoutException, TimeoutError):
        return _error(504, "upstream_timeout", write=write), "upstream_timeout"
    except (httpx.RequestError, httpx.InvalidURL):
        return _error(502, "upstream_unreachable"), "upstream_unreachable"
    return _upstream_result(response, operation, request_id)


def create_router(
    require_admin_session: Callable[[Request], Awaitable[None]],
    read_body: Callable[[Request], Awaitable[dict]],
) -> APIRouter:
    router = APIRouter(prefix=_PREFIX)

    async def handle(request: Request, operation: str, request_id: str = "") -> JSONResponse:
        start = monotonic()
        target = operation
        result = None
        result_code = "temporarily_unavailable"
        body = None
        try:
            if operation in _WINDOWS:
                valid_source = request.headers.getlist("sec-fetch-site") == ["same-origin"]
                try:
                    await require_admin_session(request)
                except HTTPException as exc:
                    if exc.status_code != 403 or not hasattr(request.state, "auth_session_hash"):
                        raise
                    valid_source = False
                if not valid_source:
                    result_code = "csrf_failed"
                    result = _error(403, result_code)
                    return result
            try:
                query = _query(request, operation)
                if operation == "status":
                    if not _matches(_REQUEST_ID, request_id):
                        request_id = ""
                        raise HTTPException(400, "invalid_idempotency_key")
                    target = request_id
                if operation in _WINDOWS:
                    try:
                        body = await read_body(request)
                    except HTTPException as exc:
                        code = "body_too_large" if exc.status_code == 413 else "invalid_body"
                        raise HTTPException(exc.status_code, code) from None
                    client_id = body.get("client_request_id")
                    keys = request.headers.getlist("idempotency-key")
                    if not _matches(_REQUEST_ID, client_id) or keys != [client_id]:
                        raise HTTPException(400, "invalid_idempotency_key")
                    request_id = client_id
                    if operation == "preflight":
                        if body.keys() != _PREFLIGHT_FIELDS:
                            raise HTTPException(400, "invalid_body")
                        _validate_preflight(body)
                        target = body["pair_ref"]
                    else:
                        if not _SUBMIT_FIELDS <= body.keys() <= _SUBMIT_FIELDS | {"acks"}:
                            raise HTTPException(400, "invalid_body")
                        _validate_submit(body)
                        target = request_id
                result, result_code = await _forward(request, operation, request_id, query, body)
            except HTTPException as exc:
                result_code = exc.detail
                result = _error(exc.status_code, result_code)
            return result
        finally:
            if result is not None:
                interface = "requests/{id}" if operation == "status" else operation
                _LOGGER.info(
                    "actor=session:%s interface=%s target_sha256=%s request_sha256=%s "
                    "status=%d result_code=%s latency_ms=%d idempotent=%s",
                    request.state.auth_session_hash[:16], request.method + ":" + _PREFIX + "/" + interface,
                    _sha256(target)[:16], _sha256(request_id)[:16], result.status_code, result_code,
                    int((monotonic() - start) * 1000), operation == "requests" and result.status_code == 200,
                )

    @router.get("/candidates", dependencies=[Depends(require_session)])
    async def candidates(request: Request) -> JSONResponse:
        return await handle(request, "candidates")

    @router.post("/preflight")
    async def preflight(request: Request) -> JSONResponse:
        return await handle(request, "preflight")

    @router.post("/requests")
    async def submit(request: Request) -> JSONResponse:
        from app.api import routes_live_exec
        try:
            return await handle(request, "requests")
        finally:
            routes_live_exec.bump_read_epoch(request.app)

    @router.get("/requests/{request_id}", dependencies=[Depends(require_session)])
    async def status(request: Request, request_id: str) -> JSONResponse:
        return await handle(request, "status", request_id)

    return router

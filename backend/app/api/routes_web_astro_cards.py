"""Web / Desktop Astro 卡片观看、参数修改与控制 API（/api/astro/cards*）。

安全边界：
- 所有接口（含只读）强制 session_only=True 完整登录会话（拒绝静态 X-API-Token、dev bypass 与 mobile_readonly）。
- 所有写接口强制同源意图头（X-Taoli-Intent: astro-card-write）、application/json 及同源 Origin/Sec-Fetch-Site 校验。
"""
from __future__ import annotations

from typing import Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.core.security import client_ip, require_authentication
from app.models.position_guardian import WebAstroGuardianDossier
from app.models.web_astro_cards import (
    AstroTradeJournalAnalyticsResponse,
    AstroTradeJournalBackfillRequest,
    AstroTradeJournalBackfillResponse,
    AstroTradeJournalReconcileRequest,
    AstroTradeJournalReconcileResponse,
    AstroTradeJournalResponse,
    WebAstroCardCommitRequest,
    WebAstroCardCommitResponse,
    WebAstroCardDetailResponse,
    WebAstroCardOpsResponse,
    WebAstroCardPreviewRequest,
    WebAstroCardPreviewResponse,
    WebAstroCardReconcileResponse,
    WebAstroCardsListResponse,
    WebAstroGateHealthResponse,
    WebAstroPreferencesUpdateRequest,
    WebAstroSwitchStatus,
    WebAstroSwitchUpdateRequest,
)
from app.services.web_astro_cards import WebAstroCardService, WebAstroConflictError


async def require_web_full_session(request: Request) -> str:
    await require_authentication(
        request,
        session_only=True,
        allow_development_bypass=False,
        use_initial_session=True,
    )
    session_hash = getattr(request.state, "auth_session_hash", None)
    if not isinstance(session_hash, str) or not session_hash.strip():
        raise HTTPException(401, "需要有效完整登录会话")
    return session_hash


def _verify_same_origin_intent(request: Request) -> None:
    intent = (request.headers.get("x-taoli-intent") or "").strip()
    if intent != "astro-card-write":
        raise HTTPException(403, "缺少或无效的写操作意图头（X-Taoli-Intent）")

    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(403, "写操作仅接受 application/json 请求体")

    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site and fetch_site not in ("same-origin", "none"):
        raise HTTPException(403, "禁止跨站调用实盘卡片控制接口")

    origin = (request.headers.get("origin") or "").strip()
    if origin and origin.lower() != "null":
        parsed_origin = urlparse(origin)
        origin_host = (parsed_origin.netloc or "").strip().lower()
        allowed_hosts = {
            h.strip().lower()
            for h in (
                request.headers.get("host") or "",
                request.headers.get("x-forwarded-host") or "",
                request.url.netloc or "",
            )
            if h and h.strip()
        }
        if not origin_host or origin_host not in allowed_hosts:
            raise HTTPException(403, "Origin 与服务 Host 不一致，已拦截跨源写请求")
    elif origin.lower() == "null":
        raise HTTPException(403, "禁止来自 null Origin 的写请求")


def _browser_label(request: Request) -> str:
    ua = (request.headers.get("user-agent") or "").strip()
    if not ua:
        return "web"
    low = ua.lower()
    if "taoli1-desktop" in low or "tauri" in low or "electron" in low:
        return "taoli1-desktop"
    if "edg/" in low:
        return "Edge"
    if "chrome/" in low:
        return "Chrome"
    if "firefox/" in low:
        return "Firefox"
    if "safari/" in low:
        return "Safari"
    return ua[:40]


def _service(request: Request) -> WebAstroCardService:
    svc = getattr(request.app.state, "web_astro_card_service", None)
    if svc is None:
        raise HTTPException(503, "Web Astro 卡片控制服务未初始化")
    return svc


def _conflict_response(exc: WebAstroConflictError) -> JSONResponse:
    body: dict[str, object] = {
        "detail": exc.detail,
        "code": exc.code,
    }
    if exc.op_id is not None:
        body["op_id"] = exc.op_id
    if exc.card is not None:
        body["card"] = exc.card.model_dump(mode="json")
    return JSONResponse(status_code=exc.status_code, content=body)


router = APIRouter(
    prefix="/astro/cards",
    tags=["web-astro-cards"],
    dependencies=[Depends(require_web_full_session)],
)


@router.get("", response_model=WebAstroCardsListResponse)
async def list_web_astro_cards(
    request: Request,
    q: str | None = Query(default=None, max_length=120),
    exchange: str | None = Query(default=None, max_length=40),
    state: str | None = Query(default=None, max_length=32),
    pair_type: str | None = Query(default=None, alias="type", max_length=16),
    route: str | None = Query(default=None, max_length=16),
    fresh: bool = Query(default=False),
    session_hash: str = Depends(require_web_full_session),
):
    return await _service(request).list_cards_http_response(
        q=q,
        exchange=exchange,
        state=state,
        pair_type=pair_type,
        route=route,
        fresh=fresh,
        session_hash=session_hash,
        if_none_match=request.headers.get("if-none-match"),
    )


@router.get("/switch", response_model=WebAstroSwitchStatus)
async def get_web_astro_switch(request: Request):
    return await _service(request).switch_status()


@router.put(
    "/switch",
    response_model=WebAstroSwitchStatus,
    dependencies=[Depends(_verify_same_origin_intent)],
)
async def update_web_astro_switch(
    request: Request,
    body: WebAstroSwitchUpdateRequest,
    session_hash: str = Depends(require_web_full_session),
):
    return await _service(request).set_runtime_switch(
        body.enabled,
        source="web",
        session_hash=session_hash,
        client_ip=client_ip(request),
        browser_label=_browser_label(request),
        confirm=body.confirm,
    )


@router.put(
    "/preferences",
    response_model=WebAstroSwitchStatus,
    dependencies=[Depends(_verify_same_origin_intent)],
)
async def update_web_astro_preferences(
    request: Request,
    body: WebAstroPreferencesUpdateRequest,
    session_hash: str = Depends(require_web_full_session),
):
    return await _service(request).set_preferences(
        confirm_delete=body.confirm_delete,
        confirm_toggle=body.confirm_toggle,
        source="web",
        session_hash=session_hash,
        client_ip=client_ip(request),
        browser_label=_browser_label(request),
    )


@router.get("/ops", response_model=WebAstroCardOpsResponse)
async def list_web_astro_ops(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    card_id: str | None = Query(default=None, max_length=128),
    status: str | None = Query(default=None, max_length=32),
):
    return await _service(request).list_ops(limit=limit, card_id=card_id, status=status)


@router.post(
    "/ops/{op_id}/reconcile",
    response_model=WebAstroCardReconcileResponse,
    dependencies=[Depends(_verify_same_origin_intent)],
)
async def reconcile_web_astro_op(
    request: Request,
    op_id: str,
    session_hash: str = Depends(require_web_full_session),
):
    try:
        return await _service(request).reconcile_op(op_id, session_hash=session_hash)
    except WebAstroConflictError as exc:
        return _conflict_response(exc)


@router.get("/journal", response_model=AstroTradeJournalResponse)
async def list_astro_trade_journal(
    request: Request,
    status: Literal["ALL", "OPEN", "CLOSED", "CLOSED_DISAPPEARED"] = Query(default="ALL"),
    card_id: str | None = Query(default=None, max_length=128),
    round_id: str | None = Query(default=None, max_length=64),
    symbol: str | None = Query(default=None, max_length=40),
    strategy: str | None = Query(default=None, max_length=48),
    days: int | None = Query(default=None, ge=1, le=365),
    source: Literal["ALL", "LIVE", "BACKFILL"] = Query(default="ALL"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10_000),
    include_events: bool = Query(default=False),
):
    journal = getattr(request.app.state, "astro_trade_journal", None)
    repo = getattr(journal, "repo", None) or getattr(
        request.app.state, "astro_trade_journal_repo", None
    )
    if repo is None:
        raise HTTPException(503, "Astro 实盘留档服务未初始化")
    reconciler = getattr(request.app.state, "astro_trade_reconciler", None) or getattr(
        journal, "reconciler", None
    )
    key_configured = False
    if reconciler is not None:
        try:
            key_configured = bool(await reconciler.is_key_configured())
        except Exception:  # noqa: BLE001 - fail-open
            key_configured = False
    return await repo.query_journal(
        status=status,
        card_id=card_id,
        round_id=round_id,
        symbol=symbol,
        strategy=strategy,
        days=days,
        source=source,
        limit=limit,
        offset=offset,
        include_events=include_events,
        key_configured=key_configured,
    )


@router.get("/journal/analytics", response_model=AstroTradeJournalAnalyticsResponse)
async def get_astro_trade_journal_analytics(
    request: Request,
    days: int | None = Query(default=None, ge=1, le=365),
    source: Literal["ALL", "LIVE", "BACKFILL"] = Query(default="ALL"),
    symbol: str | None = Query(default=None, max_length=40),
    strategy: str | None = Query(default=None, max_length=48),
):
    """实盘账本全量数据分析聚合（严格隔离 PARTIAL 与 OPEN，东八区 UTC+8 分日）。"""
    journal = getattr(request.app.state, "astro_trade_journal", None)
    repo = getattr(journal, "repo", None) or getattr(
        request.app.state, "astro_trade_journal_repo", None
    )
    if repo is None:
        raise HTTPException(503, "Astro 实盘留档服务未初始化")
    return await repo.query_analytics(
        days=days,
        source=source,
        symbol=symbol,
        strategy=strategy,
    )


@router.post(
    "/journal/backfill-crossex",
    response_model=AstroTradeJournalBackfillResponse,
    dependencies=[Depends(_verify_same_origin_intent)],
)
async def backfill_astro_trade_journal_crossex(
    request: Request,
    body: AstroTradeJournalBackfillRequest,
):
    """单端点只读回溯 Gate CrossEx 历史多空对冲完整平仓单（复用单飞锁与冷却保护）。"""
    from app.services.astro_trade_reconciler import (
        ReconcilerBusyError,
        ReconcilerRateLimitError,
    )

    journal = getattr(request.app.state, "astro_trade_journal", None)
    reconciler = getattr(request.app.state, "astro_trade_reconciler", None) or getattr(
        journal, "reconciler", None
    )
    if reconciler is None:
        raise HTTPException(503, "Astro 实盘真账对账服务未初始化")
    try:
        result = await reconciler.backfill_crossex(
            days=body.days,
            respect_cooldown=True,
        )
    except ReconcilerBusyError as exc:
        raise HTTPException(409, str(exc)) from None
    except ReconcilerRateLimitError as exc:
        return JSONResponse(
            status_code=429,
            content={"detail": str(exc), "retry_after_s": round(exc.retry_after_s, 1)},
            headers={"Retry-After": str(max(1, int(round(exc.retry_after_s))))},
        )
    return AstroTradeJournalBackfillResponse(
        ok=bool(result.get("ok")),
        key_configured=bool(result.get("key_configured")),
        account_label=str(result.get("account_label") or ""),
        status=str(result.get("status") or "error"),
        message=str(result.get("message") or ""),
        effective_days=int(result.get("effective_days") or body.days),
        scanned_count=int(result.get("scanned_count") or 0),
        excluded_live_overlap_count=int(result.get("excluded_live_overlap_count") or 0),
        matched_pairs_count=int(result.get("matched_pairs_count") or 0),
        inserted_count=int(result.get("inserted_count") or 0),
        already_existed_count=int(result.get("already_existed_count") or 0),
        unmatched_count=int(result.get("unmatched_count") or 0),
    )


@router.post(
    "/journal/reconcile",
    response_model=AstroTradeJournalReconcileResponse,
    dependencies=[Depends(_verify_same_origin_intent)],
)
async def reconcile_astro_trade_journal(
    request: Request,
    body: AstroTradeJournalReconcileRequest,
):
    """手动触发单轮重算、在途已结费用同步或历史一键真账回填（纯只读交易所查询 + 单飞限频）。"""
    from app.services.astro_trade_reconciler import (
        ReconcilerBusyError,
        ReconcilerRateLimitError,
    )

    journal = getattr(request.app.state, "astro_trade_journal", None)
    reconciler = getattr(request.app.state, "astro_trade_reconciler", None) or getattr(
        journal, "reconciler", None
    )
    if reconciler is None:
        raise HTTPException(503, "Astro 实盘真账对账服务未初始化")
    try:
        result = await reconciler.reconcile(
            round_id=body.round_id.strip() if isinstance(body.round_id, str) and body.round_id.strip() else None,
            mode=body.mode,
            force=bool(body.force),
            respect_cooldown=True,
        )
    except ReconcilerBusyError as exc:
        raise HTTPException(409, str(exc)) from None
    except ReconcilerRateLimitError as exc:
        return JSONResponse(
            status_code=429,
            content={"detail": str(exc), "retry_after_s": round(exc.retry_after_s, 1)},
            headers={"Retry-After": str(max(1, int(round(exc.retry_after_s))))},
        )
    return AstroTradeJournalReconcileResponse(
        ok=bool(result.get("ok")),
        key_configured=bool(result.get("key_configured")),
        account_label=str(result.get("account_label") or ""),
        status=str(result.get("status") or "error"),
        message=str(result.get("message") or ""),
        checked_count=int(result.get("checked_count") or 0),
        verified_count=int(result.get("verified_count") or 0),
        shared_count=int(result.get("shared_count") or 0),
        partial_count=int(result.get("partial_count") or 0),
        estimated_count=int(result.get("estimated_count") or 0),
        failed_count=int(result.get("failed_count") or 0),
        updated_round_ids=[str(x) for x in (result.get("updated_round_ids") or [])],
        errors=list(result.get("errors") or []),
    )


@router.get("/gate-health", response_model=WebAstroGateHealthResponse)
async def get_web_astro_gate_health(request: Request):
    """纯只读无副作用实盘体检汇总接口（零模拟/Mock；强刷请走带 CSRF 校验的 POST /gate-refresh）。"""
    return await _service(request).get_gate_health()


@router.post(
    "/gate-refresh",
    response_model=WebAstroGateHealthResponse,
    dependencies=[Depends(_verify_same_origin_intent)],
)
async def refresh_web_astro_gate_health(request: Request):
    """触发一次单飞、5s 最小间隔节流的实盘只读复检（穿透 L1/L2 缓存）。"""
    return await _service(request).refresh_gate_health()


@router.get("/{card_id}/guardian", response_model=WebAstroGuardianDossier)
async def get_web_astro_card_guardian(
    request: Request,
    card_id: str,
):
    """纯内存只读端点：返回指定卡片的持仓保镖体检报告（零 I/O）。"""
    guardian = getattr(request.app.state, "position_guardian", None)
    if guardian is None:
        raise HTTPException(503, "持仓事件保镖服务未初始化")
    dossier = guardian.get_dossier(card_id)
    if dossier is not None:
        return dossier
    return WebAstroGuardianDossier(
        card_id=card_id,
        card_name="",
        holding=False,
        verdict="NEUTRAL_HOLD",
        severity="neutral",
        action_headline="当前无持仓或等待首拍体检",
        action_detail="持仓事件保镖每 15 秒自动体检所有持仓卡片；空仓卡片无需体检。",
        primary_rule="",
        primary_reason="暂无持仓体检记录",
    )


@router.get("/{card_id}", response_model=WebAstroCardDetailResponse)
async def get_web_astro_card(
    request: Request,
    card_id: str,
    fresh: bool = Query(default=False),
    session_hash: str = Depends(require_web_full_session),
):
    try:
        return await _service(request).get_card(card_id, fresh=fresh, session_hash=session_hash)
    except WebAstroConflictError as exc:
        return _conflict_response(exc)


@router.post("/{card_id}/preview", response_model=WebAstroCardPreviewResponse)
async def preview_web_astro_card(
    request: Request,
    card_id: str,
    body: WebAstroCardPreviewRequest,
    session_hash: str = Depends(require_web_full_session),
):
    try:
        return await _service(request).preview(card_id, body, session_hash=session_hash)
    except WebAstroConflictError as exc:
        return _conflict_response(exc)


@router.post(
    "/{card_id}/commit",
    response_model=WebAstroCardCommitResponse,
    dependencies=[Depends(_verify_same_origin_intent)],
)
async def commit_web_astro_card(
    request: Request,
    card_id: str,
    body: WebAstroCardCommitRequest,
    session_hash: str = Depends(require_web_full_session),
):
    try:
        return await _service(request).commit(
            card_id,
            body,
            session_hash=session_hash,
            client_ip=client_ip(request),
            browser_label=_browser_label(request),
        )
    except WebAstroConflictError as exc:
        return _conflict_response(exc)

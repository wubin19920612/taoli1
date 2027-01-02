import asyncio
import logging
import os
import re
import sqlite3
import stat
from collections import deque
from contextlib import ExitStack, asynccontextmanager, contextmanager
from datetime import datetime
from math import isfinite
from operator import attrgetter
from pathlib import Path as FilePath
from time import monotonic
from typing import Literal
from uuid import UUID

from anyio import open_file
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError

from app.api import (
    mobile_index_components,
    mobile_query_utils,
    routes_mobile_app,
    routes_mobile_funding,
    routes_mobile_instruments,
    routes_mobile_live_exec,
    routes_mobile_opportunities,
    routes_mobile_pair,
    routes_mobile_premium,
    routes_mobile_price_watch,
)
from app.api.routes_astro import (
    AstroDraftConfirmRequest,
    AstroDraftPreviewRequest,
    _admit_draft_rate,
    execute_confirm_paused_draft,
    list_astro_pairs,
    preview_paused_draft,
)
from app.api.routes_web_astro_cards import _conflict_response as _astro_conflict_response
from app.api.routes_triage import (
    TriageMuteRequest,
    TriagePinnedRouteRequest,
    TriageUnmuteRequest,
    _triage_service,
    attach_huice_v23_dossier_eval,
    build_triage_signals_http_response,
    get_huice_v23_shadow_comparison,
    get_triage_ambush,
    get_triage_price_performance,
    get_triage_snapshots,
    list_triage_mutes,
    list_triage_signals,
    mute_triage_route,
    remove_triage_mute,
    resolve_dossier_spec,
    toggle_triage_pinned_route,
)
from app.api.routes_instruments import _risk_settings
from app.api.routes_pair_spread import (
    _resolved_leg,
    _supports_include_open_interest,
)
from app.core.security import browser_label, client_ip, require_dashboard_password, require_session
from app.models.market import MarketType
from app.models.mobile import (
    CARD_PARAM_LABELS,
    EQN_NEWS_CHANNELS,
    CardControlUpdate,
    CardHistory,
    CardParamsResult,
    CardParamsUpdate,
    CardPinUpdate,
    DeviceBinding,
    DeviceProof,
    EqnNewsSettings,
    HistoryPoint,
    MobileAlert,
    MobileAstroCardDetailResponse,
    MobileAstroCardsListResponse,
    MobileRangeBacktestRequest,
    MobileRangeBacktestResult,
    MobileSummary,
    MobileTriageIndexComponentsResponse,
    OpsDevice,
    PushRegistration,
    PushToken,
    UnlockCode,
    UnlockSettings,
)
from app.models.mobile_inbox import MAX_IMAGES, InboxItem
from app.models.position_guardian import WebAstroGuardianDossier
from app.models.web_astro_cards import AstroTradeJournalResponse
from app.models.pair_range_backtest import PairRangeBacktestRequest
from app.models.pair_spread import PairSpreadLegQuery
from app.models.settings import FeeSettings
from app.services.astro_thresholds import effective_ratio_scale
from app.services.mobile_inbox import CHUNK_SIZE, INVALID_FORM, InboxError
from app.runtime.perf_flags import perf_mobile_astro_cards_serialized_enabled
from app.services.mobile_summary import (
    condition,
    get_mobile_summary_cache,
    infer_hyperliquid_card_dex_from_store,
    legs_for,
    number,
    positive,
    ratio_mode,
    spread_pct,
    summary,
    text_field,
)
from app.services.pair_spread_query import PairSpreadQueryError, PairSpreadQueryService
from app.services.symbol_aliases import SymbolAliasResolver
from app.services.web_astro_cards import WebAstroConflictError

router = APIRouter(prefix="/mobile")
router.include_router(routes_mobile_app.router)
router.include_router(routes_mobile_funding.router)
router.include_router(routes_mobile_instruments.router)
router.include_router(routes_mobile_live_exec.router)
router.include_router(routes_mobile_opportunities.router)
router.include_router(routes_mobile_pair.router)
router.include_router(routes_mobile_premium.router)
router.include_router(routes_mobile_price_watch.router)
RANGE_TIMEOUT_SECONDS = 60


class _MobileInputRoute(APIRoute):
    validation_message: str

    def invalid_input(self, request, exc):
        return HTTPException(422, self.validation_message)

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_request(request):
            try:
                return await handle(request)
            except RequestValidationError as exc:
                # FastAPI's default 422 includes the rejected input.
                raise self.invalid_input(request, exc) from None

        return handle_request


class _PushRoute(_MobileInputRoute):
    validation_message = "推送参数无效，请检查设备令牌、通知类型和阈值"


class _PinRoute(_MobileInputRoute):
    validation_message = "置顶参数无效，请检查卡片编号和置顶状态"


push = APIRouter(prefix="/push", dependencies=[Depends(require_session)], route_class=_PushRoute)


@push.post("/register")
async def register_push(payload: PushRegistration, request: Request):
    await request.app.state.mobile_push_repo.register(
        payload.token.get_secret_value(), request.state.auth_session_hash,
        payload.kinds.model_dump(), payload.threshold_pp,
    )
    return {"ok": True}


@push.delete("/register")
async def delete_push(payload: PushToken, request: Request):
    await request.app.state.mobile_push_repo.remove(payload.token.get_secret_value(), request.state.auth_session_hash)
    return {"ok": True}


@push.post("/test")
async def test_push(payload: PushToken, request: Request):
    result = await request.app.state.mobile_push.test(payload.token.get_secret_value(), request.state.auth_session_hash)
    return {"sent": result.sent, "reason": result.reason}


router.include_router(push)

pins = APIRouter(prefix="/pins", dependencies=[Depends(require_session)], route_class=_PinRoute)


@pins.get("")
async def list_pins(request: Request) -> dict[str, dict[str, float]]:
    return {"pins": await request.app.state.mobile_pins_repo.list()}


@pins.post("")
async def update_pin(payload: CardPinUpdate, request: Request) -> dict[str, dict[str, float]]:
    repo = request.app.state.mobile_pins_repo
    if payload.pinned:
        if not await repo.pin(payload.card_id):
            raise HTTPException(409, "置顶数量已达上限")
    else:
        await repo.unpin(payload.card_id)
    return {"pins": await repo.list()}


router.include_router(pins)


class _InboxRoute(_MobileInputRoute):
    validation_message = INVALID_FORM

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_request(request):
            try:
                return await handle(request)
            except InboxError as exc:
                raise HTTPException(exc.status, str(exc)) from None

        return handle_request


@asynccontextmanager
async def _inbox_lifespan(app: FastAPI):
    await app.state.mobile_inbox.cleanup_startup()
    yield


_ENTITY_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"')
_ENTITY_TAG_LIST = re.compile(
    rf'(?:[ \t]*(?:{_ENTITY_TAG.pattern}[ \t]*)?,)*[ \t]*(?:{_ENTITY_TAG.pattern}[ \t]*)?'
)


def _if_none_match_matches(if_none_match: str | None, etag: str) -> bool:
    if if_none_match is None:
        return False
    if if_none_match.strip(" \t") == "*":
        return True
    # Opaque tags can contain commas, so validate the list before extracting tags.
    if not _ENTITY_TAG_LIST.fullmatch(if_none_match):
        return False
    opaque_tag = etag.removeprefix("W/")
    return any(tag.removeprefix("W/") == opaque_tag for tag in _ENTITY_TAG.findall(if_none_match))


class _InboxImageResponse(Response):
    def __init__(
        self, path: FilePath, media_type: str, *, item_id: UUID, number: int,
        if_none_match: str | None,
    ):
        super().__init__(media_type=media_type)
        self.path = path
        self.item_id = item_id
        self.number = number
        self.if_none_match = if_none_match

    async def __call__(self, scope, receive, send) -> None:
        try:
            source = await open_file(self.path, "rb")
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            response = JSONResponse({"detail": "收件箱图片已清理"}, status_code=410)
            await response(scope, receive, send)
            return
        except OSError:
            response = JSONResponse({"detail": "收件箱图片暂不可读"}, status_code=503)
            await response(scope, receive, send)
            return

        async def chunks():
            while chunk := await source.read(CHUNK_SIZE):
                yield chunk

        try:
            try:
                st = os.fstat(source.wrapped.fileno())
            except OSError:
                response = JSONResponse({"detail": "收件箱图片暂不可读"}, status_code=503)
                await response(scope, receive, send)
                return
            if not stat.S_ISREG(st.st_mode):
                response = JSONResponse({"detail": "收件箱图片已清理"}, status_code=410)
                await response(scope, receive, send)
                return
            etag = f'W/"{self.item_id}-{self.number}-{st.st_size}-{st.st_mtime_ns}"'
            validation_headers = {
                "ETag": etag,
                "Cache-Control": "private, no-cache",
                "Vary": "Cookie",
                "X-Content-Type-Options": "nosniff",
            }
            if _if_none_match_matches(self.if_none_match, etag):
                response = Response(status_code=304, headers=validation_headers)
            else:
                response = StreamingResponse(
                    chunks(), media_type=self.media_type,
                    headers={**validation_headers, "Content-Length": str(st.st_size)},
                )
            await response(scope, receive, send)
        finally:
            try:
                await source.aclose()
            except OSError:
                logging.getLogger(__name__).warning("关闭收件箱图片文件失败", exc_info=True)


inbox = APIRouter(prefix="/inbox", dependencies=[Depends(require_session)], route_class=_InboxRoute,
                  lifespan=_inbox_lifespan)


@inbox.post("")
async def create_inbox_item(request: Request) -> InboxItem:
    return await request.app.state.mobile_inbox.receive(
        request.headers.get("content-type", ""), request.stream(), request.state.auth_session_hash,
    )


@inbox.get("")
async def list_inbox_items(request: Request, limit: int = Query(50, ge=1, le=200),
                           before: datetime | None = None) -> list[InboxItem]:
    return await request.app.state.mobile_inbox.list_items(limit, before)


@inbox.get("/{item_id}/images/{number}")
async def get_inbox_image(request: Request, item_id: UUID, number: int = Path(ge=1, le=MAX_IMAGES)):
    path, media_type = await request.app.state.mobile_inbox.image(item_id, number)
    if_none_match = ", ".join(request.headers.getlist("if-none-match")) or None
    return _InboxImageResponse(
        path, media_type, item_id=item_id, number=number,
        if_none_match=if_none_match,
    )


@inbox.delete("/{item_id}")
async def delete_inbox_item(request: Request, item_id: UUID) -> dict[str, bool]:
    await request.app.state.mobile_inbox.delete(item_id)
    return {"ok": True}


router.include_router(inbox)

eqn_news = APIRouter(prefix="/eqn-news", dependencies=[Depends(require_session)])


@eqn_news.get("/settings")
async def get_eqn_news_settings(request: Request):
    cursors = await request.app.state.settings_repo.get_eqn_news_cursors()
    return {
        "channels": list(cursors),
        "available": [{"key": key, "name_zh": name} for key, name in EQN_NEWS_CHANNELS.items()],
    }


@eqn_news.post("/settings")
async def set_eqn_news_settings(payload: EqnNewsSettings, request: Request):
    await request.app.state.settings_repo.set_eqn_news_settings(payload)
    return payload


router.include_router(eqn_news)


class _CardControlRoute(_MobileInputRoute):
    validation_message = "手机改卡参数无效，请检查输入"

    def invalid_input(self, request, exc):
        if request.url.path == "/api/mobile/cards/params":
            error = exc.errors()[0]
            if error["type"] == "missing_card_expected":
                return HTTPException(422, error["msg"])
            path = error["loc"][1:]
            if path and path[0] in ("changes", "expected"):
                group = "修改项" if path[0] == "changes" else "预期值"
                if len(path) > 1:
                    label = CARD_PARAM_LABELS.get(path[1])
                    if label:
                        return HTTPException(422, f"{label}的{group}必须是有限数字")
                    return HTTPException(422, f"{group}含有不支持的字段")
                return HTTPException(422, "请至少提供一个修改项" if group == "修改项" else "请提供预期值对象")
            if path == ("card_id",):
                return HTTPException(422, "卡片编号无效")
            if path == ("params_version",):
                return HTTPException(422, "参数版本格式无效")
            return HTTPException(422, "改卡请求字段或格式无效")
        if request.url.path == "/api/mobile/ops/unlock" and isinstance(exc.body, dict):
            challenge_id = exc.body.get("challenge_id")
            if isinstance(challenge_id, str) and hasattr(request.state, "auth_session_hash"):
                request.app.state.mobile_card_control.consume_challenge(challenge_id)
        return super().invalid_input(request, exc)

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_request(request):
            # Authenticate before accessing service state, including for malformed requests.
            await require_session(request)
            with ExitStack() as stack:
                if request.method == "POST":
                    service = getattr(request.app.state, "mobile_card_control", None)
                    if service is not None and (
                        request.url.path in ("/api/mobile/ops/challenge", "/api/mobile/ops/unlock")
                        or request.url.path.startswith("/api/mobile/astro/drafts")
                    ):
                        request.state.ops_session_gen = stack.enter_context(
                            service.session_operation(request.state.auth_session_hash)
                        )
                    if service is None or not await service.control_enabled():
                        raise HTTPException(503, "手机改卡未启用")
                try:
                    return await handle(request)
                except (sqlite3.Error, ValueError):
                    raise HTTPException(503, "手机改卡服务暂不可用") from None

        return handle_request


controls = APIRouter(route_class=_CardControlRoute)


@router.post("/ops/kill", dependencies=[Depends(require_session)])
async def kill_card_control(request: Request):
    return await request.app.state.mobile_card_control.kill(request.state.auth_session_hash, browser_label(request))


@router.post("/ops/lock", dependencies=[Depends(require_session)])
async def lock_card_control(request: Request):
    return await request.app.state.mobile_card_control.lock(request.state.auth_session_hash)


@controls.get("/ops/status")
async def card_control_status(request: Request):
    return await request.app.state.mobile_card_control.status(request.state.auth_session_hash)


@controls.post("/ops/devices")
async def bind_ops_device(payload: DeviceBinding, request: Request):
    return await request.app.state.mobile_card_control.bind(client_ip(request), payload)


@controls.post("/ops/devices/revoke")
async def revoke_ops_device(payload: OpsDevice, request: Request):
    await request.app.state.mobile_card_control.revoke(request.state.auth_session_hash, payload.device_id)
    return {"ok": True}


@controls.post("/ops/challenge")
async def issue_device_challenge(payload: OpsDevice, request: Request):
    return await request.app.state.mobile_card_control.challenge(
        request.state.auth_session_hash, payload.device_id,
        session_gen=getattr(request.state, "ops_session_gen", None),
    )


@controls.post("/ops/unlock")
async def unlock_card_control(payload: UnlockCode | DeviceProof, request: Request):
    return await request.app.state.mobile_card_control.unlock(
        request.state.auth_session_hash, client_ip(request), payload,
        session_gen=getattr(request.state, "ops_session_gen", None),
    )


@controls.get("/ops/settings", response_model=UnlockSettings)
async def get_ops_settings(request: Request):
    service = request.app.state.mobile_card_control
    return {
        "unlock_minutes": await service.repo.unlock_minutes(),
        "draft_create_require_unlock": await service.draft_create_require_unlock(),
    }


@controls.post("/ops/settings", response_model=UnlockSettings)
async def update_ops_settings(payload: UnlockSettings, request: Request):
    service = request.app.state.mobile_card_control
    if payload.unlock_minutes is None and payload.draft_create_require_unlock is None:
        raise HTTPException(422, "请至少提供一个设置项")
    current_minutes = await service.repo.unlock_minutes()
    current_require = await service.draft_create_require_unlock()
    relaxing = payload.draft_create_require_unlock is False and current_require is True
    # False→True 收紧直接生效；True→False 放宽或修改/传递 unlock_minutes（兼容旧版契约）须通过二次验证
    if payload.unlock_minutes is not None or relaxing:
        service.require_unlock(request.state.auth_session_hash)
    if payload.unlock_minutes is not None:
        await service.repo.set_unlock_minutes(payload.unlock_minutes)
        current_minutes = payload.unlock_minutes
    if payload.draft_create_require_unlock is not None:
        await service.repo.set_draft_create_require_unlock(payload.draft_create_require_unlock)
        current_require = payload.draft_create_require_unlock
    return {
        "unlock_minutes": current_minutes,
        "draft_create_require_unlock": current_require,
    }


@controls.post("/cards/control")
async def control_card(payload: CardControlUpdate, request: Request):
    return await request.app.state.mobile_card_control.control(
        request.state.auth_session_hash, payload, request=request,
    )


@controls.post("/cards/params", response_model=CardParamsResult)
async def update_card_params(payload: CardParamsUpdate, request: Request):
    return await request.app.state.mobile_card_control.update_params(request, request.state.auth_session_hash, payload)


@controls.post("/astro/drafts/preview")
async def mobile_preview_astro_draft(payload: AstroDraftPreviewRequest, request: Request):
    """手机端权威预览暂停态 Astro 草案：默认免二次验证仅跳过解锁窗，其余安全锁 100% 保留；开关开启时强制 P-256/TOTP。"""
    service = request.app.state.mobile_card_control
    if not getattr(request.app.state.settings, "mobile_card_create_enabled", False):
        raise HTTPException(503, "手机端建暂停卡未启用")
    if not await service.control_enabled():
        raise HTTPException(503, "手机改卡已停用或急停，已拦截本次建卡预览")
    session_hash = request.state.auth_session_hash
    service._admit_attempt(service._attempts, session_hash, 20)
    session_gen = getattr(request.state, "ops_session_gen", None)
    require_unlock = await service.draft_create_require_unlock()
    if require_unlock:
        service.require_unlock(session_hash)
        draft_source: Literal["mobile_p256", "mobile_session_direct"] = "mobile_p256"
    else:
        draft_source = "mobile_session_direct"
    if session_gen is not None:
        service._check_session_generation(session_hash, session_gen)
    return await preview_paused_draft(request, payload, source=draft_source)


@controls.post("/astro/drafts/{draft_id}/confirm")
async def mobile_confirm_astro_draft(
    draft_id: str,
    payload: AstroDraftConfirmRequest,
    request: Request,
):
    """手机端确认创建/原地更新暂停态 Astro 卡：锁内复读急停总闸、session_generation 与二次验证开关（Fail-Closed）。"""
    service = request.app.state.mobile_card_control
    if not getattr(request.app.state.settings, "mobile_card_create_enabled", False):
        raise HTTPException(503, "手机端建暂停卡未启用")
    session_hash = request.state.auth_session_hash
    service._admit_attempt(service._attempts, session_hash, 20)
    session_gen = getattr(request.state, "ops_session_gen", None)
    require_unlock = await service.draft_create_require_unlock()
    resolved_method = service.require_unlock(session_hash) if require_unlock else "免验证（已登录会话）"
    if session_gen is not None:
        service._check_session_generation(session_hash, session_gen)

    async def _lock_inside_guard() -> None:
        nonlocal resolved_method
        if not await service.control_enabled():
            raise HTTPException(503, "手机改卡已停用或急停，已拦截本次建卡")
        if not getattr(request.app.state.settings, "mobile_card_create_enabled", False):
            raise HTTPException(503, "手机端建暂停卡已停用")
        if await service.draft_create_require_unlock():
            resolved_method = service.require_unlock(session_hash)
        if session_gen is not None:
            service._check_session_generation(session_hash, session_gen)

    result = await execute_confirm_paused_draft(
        request,
        draft_id,
        payload,
        allowed_sources=frozenset({"mobile_p256", "mobile_session_direct"}),
        pre_write_lock_guard=_lock_inside_guard,
    )
    if result.get("ok") and not result.get("dry_run") and not result.get("already_confirmed"):
        pair_name = str(result.get("draft", {}).get("pair_name") or payload.confirm_pair_name)
        action_label = "原地更新暂停卡" if result.get("action") == "UPDATE_PAUSED_EMPTY" else "新建暂停卡"
        title = f"手机端{action_label}：{pair_name}"
        body_text = f"解锁方式：{resolved_method}；结果：{result.get('message', '')}"
        mobile_alert_repo = getattr(request.app.state, "mobile_alert_repo", None)
        if mobile_alert_repo is not None:
            try:
                await mobile_alert_repo.record(
                    kind="card_control", title=title, body=body_text, level="urgent", card_name=pair_name,
                )
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning("手机建暂停卡审计写入失败 pair=%s", pair_name)
        mobile_push = getattr(request.app.state, "mobile_push", None)
        if mobile_push is not None:
            try:
                await mobile_push.send_urgent(
                    kind="card_control",
                    title=title,
                    body=body_text,
                    card_id=str(result.get("card_id") or ""),
                    card_name=pair_name,
                )
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning("手机建暂停卡紧急推送失败 pair=%s", pair_name)
    return result


router.include_router(controls)


@router.get("/triage/signals", dependencies=[Depends(require_session)])
async def mobile_triage_signals(
    request: Request,
    active_only: bool = Query(default=True),
    include_watch: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    include_shadow: bool = Query(default=True),
) -> Response:
    return await build_triage_signals_http_response(
        request,
        active_only=active_only,
        include_watch=include_watch,
        limit=limit,
        include_shadow=include_shadow,
    )


@router.get("/triage/huice-v23-shadow", dependencies=[Depends(require_session)])
async def mobile_triage_huice_v23_shadow(request: Request):
    """手机端只读查询 Huice v2.3 双轨影子实时对照快照（① 旧推·新拦 / ② 新旧双命中 / ③ 旧漏·v2.3 新增）。"""
    return await get_huice_v23_shadow_comparison(request)


@router.get("/triage/snapshots", dependencies=[Depends(require_session)])
async def mobile_triage_snapshots(
    request: Request,
    hours: int = Query(default=24),
    limit: int = Query(default=120, ge=1, le=300),
):
    """手机端只读查询待判信号快照回溯与通知验真（与 Web /api/triage/snapshots 同源）。"""
    return await get_triage_snapshots(request, hours=hours, limit=limit)


@router.get("/triage/ambush", dependencies=[Depends(require_session)])
async def mobile_triage_ambush(
    request: Request,
    filter: str = Query(default="all"),
    limit: int = Query(default=60, ge=1, le=80),
):
    """手机端只读查询结构埋伏池（与 Web /api/triage/ambush 同源，纯内存零 SQL）。"""
    return await get_triage_ambush(request, filter=filter, limit=limit)


@router.post("/triage/pinned-routes", dependencies=[Depends(require_session)])
async def mobile_triage_pinned_routes(
    payload: TriagePinnedRouteRequest,
    request: Request,
):
    """手机端一键固定/取消固定机会队列交易对（纯 UI 云端偏好，require_session 鉴权，无需 P-256 指纹）。"""
    return await toggle_triage_pinned_route(payload, request)


@router.get("/triage/dossier", dependencies=[Depends(require_session)])
async def mobile_triage_dossier(
    request: Request,
    signal_id: str | None = Query(default=None),
    draft_id: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    pair_type: str = Query(default="FF"),
    buy_exchange: str | None = Query(default=None),
    buy_market_type: str = Query(default="future"),
    sell_exchange: str | None = Query(default=None),
    sell_market_type: str = Query(default="future"),
    buy_raw_symbol: str | None = Query(default=None),
    sell_raw_symbol: str | None = Query(default=None),
    buy_hl_dex: str | None = Query(default=None),
    sell_hl_dex: str | None = Query(default=None),
    strategy_type: str = Query(default="SPREAD_REVERSION"),
    trigger_mode: str | None = Query(default=None),
    hours: int = Query(default=24, ge=6, le=72),
    target_rr: float = Query(default=2.0, ge=1.0, le=5.0),
    force_refresh: bool = Query(default=False),
):
    """只读一屏研判单（丢机未解锁态仅可看只读证据与推荐参数，零写库、零写 Astro）。"""
    spec = await resolve_dossier_spec(
        request,
        signal_id=signal_id,
        draft_id=draft_id,
        symbol=symbol,
        pair_type=pair_type,
        buy_exchange=buy_exchange,
        buy_market_type=buy_market_type,
        sell_exchange=sell_exchange,
        sell_market_type=sell_market_type,
        buy_raw_symbol=buy_raw_symbol,
        sell_raw_symbol=sell_raw_symbol,
        buy_hl_dex=buy_hl_dex,
        sell_hl_dex=sell_hl_dex,
        strategy_type=strategy_type,
        trigger_mode=trigger_mode,
    )
    dossier = await _triage_service(request).build_dossier(
        request.app.state,
        spec,
        hours=hours,
        target_rr=target_rr,
        force_refresh=force_refresh,
    )
    return attach_huice_v23_dossier_eval(request, spec, dossier)


@router.get("/triage/price-performance", dependencies=[Depends(require_session)])
async def mobile_triage_price_performance(
    request: Request,
    signal_id: str | None = Query(default=None),
    draft_id: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    pair_type: str = Query(default="FF"),
    buy_exchange: str | None = Query(default=None),
    buy_market_type: str = Query(default="future"),
    sell_exchange: str | None = Query(default=None),
    sell_market_type: str = Query(default="future"),
    buy_raw_symbol: str | None = Query(default=None),
    sell_raw_symbol: str | None = Query(default=None),
    buy_hl_dex: str | None = Query(default=None),
    sell_hl_dex: str | None = Query(default=None),
    strategy_type: str = Query(default="SPREAD_REVERSION"),
    trigger_mode: str | None = Query(default=None),
    hours: int = Query(default=72, ge=1, le=72),
) -> dict:
    """只读轻量按需拉取双腿 1h/4h/24h 涨跌幅与 24h/72h 累计涨跌幅走势（复用 Web 同源逻辑）。"""
    return await get_triage_price_performance(
        request,
        signal_id=signal_id,
        draft_id=draft_id,
        symbol=symbol,
        pair_type=pair_type,
        buy_exchange=buy_exchange,
        buy_market_type=buy_market_type,
        sell_exchange=sell_exchange,
        sell_market_type=sell_market_type,
        buy_raw_symbol=buy_raw_symbol,
        sell_raw_symbol=sell_raw_symbol,
        buy_hl_dex=buy_hl_dex,
        sell_hl_dex=sell_hl_dex,
        strategy_type=strategy_type,
        trigger_mode=trigger_mode,
        hours=hours,
    )


@router.get(
    "/triage/index-components",
    response_model=MobileTriageIndexComponentsResponse,
    dependencies=[Depends(require_session)],
)
async def mobile_triage_index_components(
    request: Request,
    symbol: str = Query(..., min_length=1, max_length=40),
    buy_exchange: str | None = Query(default=None),
    sell_exchange: str | None = Query(default=None),
    refresh: bool = Query(default=False),
    live_prices: bool = Query(default=True),
) -> MobileTriageIndexComponentsResponse:
    """只读查询 5 所现货指数成分权重、单位影响拆解与近期变更（同源缓存，缺失/陈旧自动实抓）。"""
    cache = mobile_index_components.get_mobile_index_component_cache(request.app.state)
    return await cache.get(
        request.app.state,
        session_hash=request.state.auth_session_hash,
        symbol=symbol,
        buy_exchange=buy_exchange,
        sell_exchange=sell_exchange,
        refresh=refresh,
        live_prices=live_prices,
    )


@router.get("/triage/mutes", dependencies=[Depends(require_session)])
async def mobile_triage_mutes(request: Request):
    """查询半自动研判静音与永久黑名单列表。"""
    return await list_triage_mutes(request)


@router.post("/triage/mute", dependencies=[Depends(require_session)])
async def mobile_triage_mute(payload: TriageMuteRequest, request: Request):
    """手机端一键静音（1-8760h 自定义或 2h/24h）或永久拉黑，并同步撤旧活跃信号与 PingDeck 通知（无资金/改卡写权限）。"""
    return await mute_triage_route(payload, request)


@router.post("/triage/mutes/remove", dependencies=[Depends(require_session)])
async def mobile_triage_unmute(payload: TriageUnmuteRequest, request: Request):
    """手机端从黑名单或临时静音中移除指定条目。"""
    return await remove_triage_mute(payload, request)


def _mobile_draft_store(request: Request):
    store = getattr(request.app.state, "astro_draft_store", None)
    if store is None:
        raise HTTPException(503, "Astro 草案服务未初始化")
    return store


@router.get("/triage/drafts", dependencies=[Depends(require_session)])
async def mobile_list_triage_drafts(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    """只读查询近期 Astro 暂停卡草案列表（复用 AstroDraftStore）。"""
    return _mobile_draft_store(request).list_recent(limit=limit)


@router.post("/triage/drafts/clear-finished", dependencies=[Depends(require_session)])
async def mobile_clear_finished_triage_drafts(request: Request) -> dict:
    """手机端安全清空已完结或已过期 Astro 草案（锁内 100% 保护未过期 pending、submitting、unknown 与在途请求）。"""
    _admit_draft_rate(request, "mobile_clear_drafts", limit=15)
    result = await _mobile_draft_store(request).clear_finished()
    return {"ok": True, **result}


def _mobile_web_astro_service(request: Request):
    svc = getattr(request.app.state, "web_astro_card_service", None)
    if svc is None:
        raise HTTPException(503, "Astro 卡片只读服务未初始化")
    return svc


@router.get(
    "/astro-cards",
    response_model=MobileAstroCardsListResponse,
    dependencies=[Depends(require_session)],
)
async def mobile_list_astro_cards(
    request: Request,
    q: str | None = Query(default=None, max_length=120),
    exchange: str | None = Query(default=None, max_length=40),
    state: str | None = Query(default=None, max_length=32),
    pair_type: str | None = Query(default=None, alias="type", max_length=16),
    route: str | None = Query(default=None, max_length=16),
):
    """只读手机端全量 Astro 卡片列表（同源快照附带 params_versions，复用 WebAstroCardService）。"""
    svc = _mobile_web_astro_service(request)
    if perf_mobile_astro_cards_serialized_enabled() and callable(
        getattr(svc, "list_mobile_cards_http_response", None)
    ):
        return await svc.list_mobile_cards_http_response(
            q=q,
            exchange=exchange,
            state=state,
            pair_type=pair_type,
            route=route,
            session_hash=request.state.auth_session_hash,
            if_none_match=request.headers.get("if-none-match"),
        )
    resp, versions, exact_conditions = await svc.list_cards_with_versions(
        q=q,
        exchange=exchange,
        state=state,
        pair_type=pair_type,
        route=route,
    )
    return MobileAstroCardsListResponse(
        **resp.model_dump(),
        params_versions=versions,
        exact_conditions=exact_conditions,
    )


# 固定静态路径必须注册在 /astro-cards/{card_id} 之前，避免 "journal" 被当作 card_id 匹配。
@router.get(
    "/astro-cards/journal",
    response_model=AstroTradeJournalResponse,
    dependencies=[Depends(require_session)],
)
async def mobile_astro_trade_journal(
    request: Request,
    status: Literal["ALL", "OPEN", "CLOSED", "CLOSED_DISAPPEARED"] = Query(default="ALL"),
    card_id: str | None = Query(default=None, max_length=128),
    round_id: str | None = Query(default=None, max_length=64),
    symbol: str | None = Query(default=None, max_length=40),
    strategy: str | None = Query(default=None, max_length=48),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10_000),
    include_events: bool = Query(default=False),
):
    """只读实盘留档列表（双属性兜底获取 repo，零写操作）。"""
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
        except Exception:  # noqa: BLE001
            key_configured = False
    return await repo.query_journal(
        status=status,
        card_id=card_id,
        round_id=round_id,
        symbol=symbol,
        strategy=strategy,
        limit=limit,
        offset=offset,
        include_events=include_events,
        key_configured=key_configured,
    )


@router.get(
    "/astro-cards/{card_id}/guardian",
    response_model=WebAstroGuardianDossier,
    dependencies=[Depends(require_session)],
)
async def mobile_astro_card_guardian(card_id: str, request: Request):
    """纯内存只读端点：返回指定卡片的持仓事件保镖体检报告（按需懒加载，零 I/O）。"""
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


@router.get(
    "/astro-cards/{card_id}",
    response_model=MobileAstroCardDetailResponse,
    dependencies=[Depends(require_session)],
)
async def mobile_get_astro_card(
    card_id: str,
    request: Request,
    fresh: bool = Query(default=False),
):
    """只读单卡按 ID 精准拉取（同源快照附带 params_version，兼容 fresh=true）。"""
    try:
        resp, params_ver, exact_cond = await _mobile_web_astro_service(request).get_card_with_version(
            card_id,
            fresh=fresh,
            session_hash=request.state.auth_session_hash,
        )
    except WebAstroConflictError as exc:
        return _astro_conflict_response(exc)
    return MobileAstroCardDetailResponse(
        **resp.model_dump(),
        params_version=params_ver,
        exact_condition=exact_cond,
    )


@router.get("/session", status_code=204, dependencies=[Depends(require_session)])
async def mobile_session() -> Response:
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


async def list_astro_pairs_readonly(request: Request):
    """仅供只读汇总热路径使用的零深拷贝接口；保持 list_astro_pairs 原返回语义不动。"""
    client = getattr(request.app.state, "astro_client", None)
    readonly_fn = getattr(client, "list_pairs_cached_readonly", None)
    use_readonly = callable(readonly_fn) and not (
        getattr(client, "_pairs_readonly_cache", None) is None
        and getattr(client, "_pairs_cache", None) is not None
    )
    if use_readonly:
        from app.services.astro_client import AstroClientError

        try:
            return await readonly_fn()
        except AstroClientError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return await list_astro_pairs(request)


@router.get("/summary", response_model=MobileSummary, dependencies=[Depends(require_dashboard_password)])
async def mobile_summary(request: Request):
    pairs = await list_astro_pairs_readonly(request)
    cache = get_mobile_summary_cache(request.app.state)
    return await cache.get_http_response(
        request,
        pairs,
        if_none_match=request.headers.get("if-none-match"),
    )


@router.get("/cards/by-id/{card_id}/history", response_model=CardHistory)
async def card_history_by_id(card_id: str, request: Request, hours: int = Query(24, ge=1, le=72)):
    pair = await _pair_by_id(request, card_id)
    if pair is None:
        raise HTTPException(404, "找不到卡片")
    return await _history_for_pair(request, pair, hours)


async def _pair_by_id(request: Request, card_id: str) -> dict | None:
    for pair in await list_astro_pairs(request):
        if isinstance(pair, dict) and pair.get("id") == card_id:
            return pair
    return None


@router.get("/cards/{name}/history", response_model=CardHistory)
async def card_history(
    name: str, request: Request, hours: int = Query(24, ge=1, le=72),
    card_type: str | None = Query(None, alias="type"),
):
    pairs = [
        pair for pair in await list_astro_pairs(request)
        if isinstance(pair, dict) and pair.get("name") == name
        and (card_type is None or text_field(pair, "type", "FF") == card_type)
    ]
    if not pairs:
        raise HTTPException(404, "找不到卡片")
    if len(pairs) != 1:
        types = sorted({text_field(pair, "type", "FF") for pair in pairs})
        raise HTTPException(409, detail={"message": "卡片名称重复，无法确定两腿", "types": types})
    return await _history_for_pair(request, pairs[0], hours)


async def _resolved_card_legs(request: Request, pair: dict):
    route = legs_for(pair)
    if not route:
        raise HTTPException(422, "无法从卡片名称识别两腿标的")
    settings = await _risk_settings(request)
    resolver = SymbolAliasResolver(settings.symbol_aliases)
    resolved = []
    needs_upstream_dex = []
    try:
        for leg in route:
            dex: str | None = None
            authoritative = True
            if leg.exchange == "hyperliquid":
                if leg.dex or leg.market_type != MarketType.FUTURE:
                    dex = leg.dex or "main"
                else:
                    dex, authoritative = infer_hyperliquid_card_dex_from_store(
                        request, settings, resolver, leg
                    )
            resolved.append(
                _resolved_leg(
                    resolver,
                    exchange=leg.exchange,
                    symbol=leg.symbol,
                    market_type=leg.market_type,
                    dex=dex,
                )
            )
            needs_upstream_dex.append(not authoritative)
    except (ValidationError, ValueError) as exc:
        raise HTTPException(422, "不支持该卡片的历史行情") from exc
    return resolved, resolver, route, needs_upstream_dex


async def _refine_card_legs_with_service(resolved, resolver, route, needs_upstream_dex, service):
    if not any(needs_upstream_dex) or not hasattr(service, "resolve_default_hyperliquid_dex"):
        return resolved
    updated = list(resolved)
    for idx, (leg, need_lookup) in enumerate(zip(route, needs_upstream_dex)):
        if not need_lookup:
            continue
        inferred_dex = await service.resolve_default_hyperliquid_dex(resolved[idx][0].symbol)
        if inferred_dex != "main":
            updated[idx] = _resolved_leg(
                resolver,
                exchange=leg.exchange,
                symbol=leg.symbol,
                market_type=leg.market_type,
                dex=inferred_dex,
            )
    return updated


async def _history_for_pair(request: Request, pair: dict, hours: int) -> CardHistory:
    ratio_scale = effective_ratio_scale(pair)
    if ratio_scale is None:
        raise HTTPException(422, "比值卡倍率配置异常")
    resolved, resolver, route, needs_upstream_dex = await _resolved_card_legs(request, pair)
    factory = request.app.state.pair_spread_query_service_factory or PairSpreadQueryService
    service = factory()
    try:
        (a, alias_a), (b, alias_b) = await _refine_card_legs_with_service(
            resolved, resolver, route, needs_upstream_dex, service
        )
        extra_kwargs: dict[str, bool] = {}
        if _supports_include_open_interest(service.query):
            extra_kwargs["include_open_interest"] = False
        history = await service.query(
            a,
            b,
            hours=hours,
            interval_seconds=60,
            include_current=False,
            **extra_kwargs,
        )
    except PairSpreadQueryError as exc:
        raise HTTPException(502, str(exc)) from exc
    finally:
        await service.aclose()

    # Only aligned candle closes exist historically. Both sides use this
    # reference series; the live summary separately prices the executable sides.
    scale_a = alias_a.price_multiplier
    scale_b = float(ratio_scale) * scale_a if ratio_mode(pair) else alias_b.price_multiplier
    points: list[HistoryPoint] = []
    for point in history.points:
        spread = spread_pct(point.leg1_close * scale_a, point.leg2_close * scale_b)
        if not isfinite(spread):
            continue
        points.append(HistoryPoint(t=point.bucket_at, open_spread=spread, close_spread=spread))
    if len(points) > mobile_query_utils.MAX_POINTS:
        points = mobile_query_utils.downsample(
            points, timestamp=attrgetter("t"), value=attrgetter("open_spread"),
        )
    return CardHistory(
        points=points,
        open_condition=condition(pair, "openPosition"),
        close_condition=condition(pair, "closePosition"),
    )


class _RangeRoute(_MobileInputRoute):
    validation_message = "区间无效"


class _RangeLimits:
    def __init__(self):
        self.active: set[str] = set()
        self.starts: dict[str, deque[float]] = {}

    @contextmanager
    def reserve(self, session: str):
        if session in self.active:
            raise HTTPException(429, "上一次估算还在进行")
        now = monotonic()
        cutoff = now - 60
        self.starts = {key: times for key, times in self.starts.items() if times[-1] > cutoff}
        starts = self.starts.setdefault(session, deque())
        while starts and starts[0] <= cutoff:
            starts.popleft()
        if len(starts) >= 6:
            raise HTTPException(429, "每分钟最多估算六次，请稍后再试")
        starts.append(now)
        self.active.add(session)
        try:
            yield
        finally:
            self.active.remove(session)


def _position_notional(pair: dict) -> float:
    # Same gross entry notional as mobile summary, including partially priced positions.
    total = 0.0
    for quantity, price in (("aExPosition", "avgOpenAExPrice"), ("bExPosition", "avgOpenBExPrice")):
        total += abs(number(pair.get(quantity)) or 0) * (positive(pair.get(price)) or 0)
    return total or 1000.0


def _range_leg_label(venue: str, leg: PairSpreadLegQuery) -> str:
    symbol = leg.symbol.removesuffix("USDT")
    return f"{venue} {leg.dex}:{symbol}" if leg.dex else f"{venue} {symbol}"


backtests = APIRouter(dependencies=[Depends(require_session)], route_class=_RangeRoute)


@backtests.post("/range-backtest", response_model=MobileRangeBacktestResult)
async def mobile_range_backtest(payload: MobileRangeBacktestRequest, request: Request):
    state = request.app.state
    limits = getattr(state, "mobile_range_limits", None)
    if limits is None:
        state.mobile_range_limits = limits = _RangeLimits()
    with limits.reserve(request.state.auth_session_hash):
        pair = await _pair_by_id(request, payload.card_id)
        if pair is None:
            raise HTTPException(404, "未找到卡片")
        resolved, resolver, route, needs_upstream_dex = await _resolved_card_legs(request, pair)
        (leg1, _), (leg2, _) = resolved
        try:
            query = PairRangeBacktestRequest(
                leg1=leg1, leg2=leg2, direction="long1_short2", start_at=payload.start_at, end_at=payload.end_at,
                notional_usd=payload.notional_usd if payload.notional_usd is not None else _position_notional(pair),
            )
        except ValidationError:
            raise HTTPException(422, "区间无效") from None
        fees = getattr(getattr(state, "market_collector", None), "fee_settings", None) or FeeSettings()
        factory = state.pair_spread_query_service_factory or PairSpreadQueryService
        service = factory()
        try:
            async with asyncio.timeout(RANGE_TIMEOUT_SECONDS):
                if any(needs_upstream_dex):
                    (leg1, _), (leg2, _) = await _refine_card_legs_with_service(
                        resolved, resolver, route, needs_upstream_dex, service
                    )
                    query = query.model_copy(update={"leg1": leg1, "leg2": leg2})
                result = await service.query_range_backtest(query, fee_settings=fees)
        except TimeoutError:
            raise HTTPException(504, "区间估算超时") from None
        except PairSpreadQueryError as exc:
            raise HTTPException(502, str(exc)) from exc
        finally:
            await service.aclose()
        return MobileRangeBacktestResult(
            **result.model_dump(), notional_usd=query.notional_usd, direction=query.direction,
            leg1_label=_range_leg_label(pair["buyEx"], leg1), leg2_label=_range_leg_label(pair["sellEx"], leg2),
        )


router.include_router(backtests)


@router.get("/alerts", response_model=list[MobileAlert])
async def alerts(
    request: Request,
    since: float = Query(0, ge=0, allow_inf_nan=False),
    limit: int = Query(100, ge=1, le=200),
    group: Literal["alerts", "news", "all"] = "alerts",
):
    return await request.app.state.mobile_alert_repo.list(since, limit, group=group)

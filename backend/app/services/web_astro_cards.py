"""Web / Desktop Astro 卡片安全控制面核心服务。

核心不变量：
1. 仅调用 AstroSdkClient.update_pair 原地无重载更新，严禁触发重载创建路径。
2. 进程内锁与 AstroAlertService / AstroDraftStore 共享多键互斥锁，并强制校验单 worker。
3. preview_token 无状态 HMAC 绑定配置指纹、持仓态、单腿失衡态、风险标签与服务端冷却时间戳。
4. 写前 submitting 通过 asyncio.shield 持久化；超时/异常绝不自动重试，锁内 2s 只读回查未命中即落盘 unknown 并提供三态只读对账。
5. L0 刹车（单卡禁开 / 空仓停用 / 一键只读）走预留令牌与绿色通道，仍执行锁内最新重读 + 布尔 CAS。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import secrets
import time
from typing import Any
from uuid import uuid4

import aiosqlite
from fastapi import HTTPException
from fastapi.responses import Response

from app.runtime.cache_epochs import (
    astro_cards_write_guard,
    build_json_or_304_response,
    bump_astro_cards_epoch,
    compute_weak_etag,
    current_astro_cards_epoch,
    current_astro_drafts_epoch,
)
from app.runtime.perf_flags import perf_astro_cards_ttl_ms

from app.models.market import MarketSnapshot, MarketType
from app.models.settings import FeeSettings
from app.models.web_astro_cards import (
    WebAstroCard,
    WebAstroCardCommitRequest,
    WebAstroCardCommitResponse,
    WebAstroCardDetailResponse,
    WebAstroCardOpRecord,
    WebAstroCardOpsResponse,
    WebAstroCardPreviewRequest,
    WebAstroCardPreviewResponse,
    WebAstroCardReconcileResponse,
    WebAstroCardsListResponse,
    WebAstroDiffItem,
    WebAstroGateHealthResponse,
    WebAstroSafeClosePreviewMeta,
    WebAstroSwitchStatus,
)
from app.services.astro_alerts import _same_logical_route
from app.services.astro_card_attempts import route_key
from app.services.astro_card_core import (
    RISK_ORDER,
    WEB_TOGGLE_LABELS,
    RiskEvaluation,
    check_delete_eligibility,
    check_safe_close_eligibility,
    collect_delete_warnings,
    compute_diff_hash,
    config_fingerprint,
    evaluate_web_risk,
    find_astro_update_mismatches,
    is_l0_brake,
    is_live_openable,
    is_live_switches_open,
    normalize_astro_update_payload,
    pair_holding_and_imbalance,
    prepare_web_mutation,
    verify_strict_zero_position,
)
from app.services.guardian_rules import compute_recommended_slippage_buffer
from app.services.astro_thresholds import parse_finite_decimal
from app.services.mobile_summary import card_params_version, condition as mobile_condition, ratio_mode
from app.services.exchange_open_gate import (
    _effective_live_probe_multiplier,
    _normalize_leverage_exchange,
    _normalize_okx_spot_inst_id,
    _spot_mid_price_from_market,
)
from app.services.astro_card_live_bbo import extract_live_bbo_targets
from app.services.astro_card_projection import (
    build_market_lookup_from_state,
    compute_pairs_cache_age_ms,
    load_risk_settings_from_state,
    project_web_astro_card,
)
from app.services.astro_client import AstroClientError
from app.services.astro_drafts import _effective_dex, build_equivalent_bases, lock_keys_for_pair

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("app.web_astro_cards")

PREVIEW_TOKEN_TTL_SECONDS = 120.0
SAFE_CLOSE_PREVIEW_TOKEN_TTL_SECONDS = 45.0
SAFE_CLOSE_MAX_SPREAD_CAP_PCT = 49.5
SAFE_CLOSE_SNAPSHOT_MAX_AGE_SECONDS = 15.0
SAFE_CLOSE_QTY_DRIFT_RATIO = 0.05
SAFE_CLOSE_CARD_COOLDOWN_SECONDS = 30.0
SAFE_CLOSE_GLOBAL_PER_MIN_LIMIT = 3
SAFE_CLOSE_L0_BORROW_10S_TOKENS = 2
OP_RETENTION_DAYS = 90
OP_MAX_ROWS = 10_000
MAX_RATE_SESSIONS = 128
RECHECK_TIMEOUT_SECONDS = 2.0
READ_CACHE_TTL_SECONDS = 5.0
ASTRO_CARDS_LIST_MAX_AGE_SECONDS = 10.0
ASTRO_CARDS_LIST_SWR_SECONDS = 180.0
LIST_CACHE_MAX_BUCKETS = 16
LIST_CACHE_MAX_ITEM_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class _CachedCardsListBucket:
    created_mono: float
    response: WebAstroCardsListResponse
    versions: dict[str, str]
    exact_conditions: dict[str, dict[str, float | None]]
    bbo_cards_ref: tuple[WebAstroCard, ...]
    prune_holding_only: bool
    raw_json_bytes: bytes
    etag: str
    mobile_raw_json_bytes: bytes | None = None
    mobile_etag: str | None = None


def _serialize_mobile_cards_payload(
    resp: WebAstroCardsListResponse,
    versions: dict[str, str],
    exact_conditions: dict[str, dict[str, float | None]],
) -> tuple[bytes, str]:
    """用 pydantic-core model_construct 直出手机端列表 JSON bytes 与弱 ETag，消除全量 model_dump 二次校验。"""
    from app.models.mobile import MobileAstroCardsListResponse

    mobile_resp = MobileAstroCardsListResponse.model_construct(
        **{field_name: getattr(resp, field_name) for field_name in type(resp).model_fields},
        params_versions=versions,
        exact_conditions=exact_conditions,
    )
    raw_bytes = mobile_resp.model_dump_json().encode("utf-8")
    return raw_bytes, compute_weak_etag(raw_bytes)


def _accepts_kwarg(fn: object, name: str) -> bool:
    try:
        param = inspect.signature(fn).parameters.get(name)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


class WebAstroConflictError(Exception):
    """携带最新快照或未决操作 ID 的结构化 409/429/503 错误。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        *,
        card: WebAstroCard | None = None,
        op_id: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.card = card
        self.op_id = op_id


def check_single_worker_env() -> bool:
    """检查单 worker 约束（进程内 pair_lock 仅单 worker 有效）。"""
    for env_key in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw = os.getenv(env_key, "").strip()
        if not raw:
            continue
        try:
            val = int(raw)
        except ValueError:
            return False
        if val != 1:
            return False
    return True


class _SdkTokenBucket:
    """Web 写侧全局滑动窗口令牌桶（10 次/10s，其中 4 枚专供 L0 刹车预留）。"""

    def __init__(self, *, capacity: int = 10, window_seconds: float = 10.0, l0_reserve: int = 4) -> None:
        self.capacity = capacity
        self.window_seconds = window_seconds
        self.l0_reserve = l0_reserve
        self._timestamps: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def borrow_needed(self, cost: int, *, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        self._prune(ts)
        normal_limit = max(0, self.capacity - self.l0_reserve)
        return max(0, (len(self._timestamps) + cost) - normal_limit)

    def acquire(self, cost: int, *, is_l0: bool = False, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        self._prune(ts)
        limit = self.capacity if is_l0 else max(0, self.capacity - self.l0_reserve)
        if len(self._timestamps) + cost > limit:
            return False
        for _ in range(cost):
            self._timestamps.append(ts)
        return True


class _BoundedSessionRateLimiter:
    """有界 LRU 会话限频字典（硬上限 128 键），纳入 cache_census 盘点。"""

    def __init__(self, *, max_keys: int = MAX_RATE_SESSIONS) -> None:
        self.max_keys = max_keys
        self._windows: OrderedDict[str, deque[float]] = OrderedDict()

    def admit(self, bucket_key: str, *, limit: int, window_seconds: float = 60.0, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        dq = self._windows.get(bucket_key)
        if dq is None:
            dq = deque()
            self._windows[bucket_key] = dq
        else:
            self._windows.move_to_end(bucket_key)
        cutoff = ts - window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(ts)
        while len(self._windows) > self.max_keys:
            self._windows.popitem(last=False)
        return True

    def is_allowed(
        self,
        bucket_key: str,
        *,
        limit: int,
        window_seconds: float = 60.0,
        cost: int = 1,
        now: float | None = None,
    ) -> bool:
        """只读检查窗口余量，不消耗配额（供提交前预检避免校验失败误烧冷却）。"""
        ts = time.monotonic() if now is None else now
        dq = self._windows.get(bucket_key)
        if dq is None:
            return cost <= limit
        cutoff = ts - window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return len(dq) + cost <= limit

    def record(
        self,
        bucket_key: str,
        *,
        window_seconds: float = 60.0,
        cost: int = 1,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        dq = self._windows.get(bucket_key)
        if dq is None:
            dq = deque()
            self._windows[bucket_key] = dq
        else:
            self._windows.move_to_end(bucket_key)
        cutoff = ts - window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        for _ in range(max(1, cost)):
            dq.append(ts)
        while len(self._windows) > self.max_keys:
            self._windows.popitem(last=False)

    def __len__(self) -> int:
        return len(self._windows)


class WebAstroCardService:
    """Web / Desktop Astro 卡片读写与安全控制服务。"""

    def __init__(
        self,
        db: aiosqlite.Connection,
        app_state: Any,
        *,
        db_lock: asyncio.Lock | None = None,
    ) -> None:
        self.db = db
        self.state = app_state
        self._db_lock = db_lock or asyncio.Lock()
        self._switch_lock = asyncio.Lock()
        self._hmac_secret: bytes = secrets.token_bytes(32)
        self._write_generation: int = 0
        self._sdk_bucket = _SdkTokenBucket(capacity=10, window_seconds=10.0, l0_reserve=4)
        self._rate_limiter = _BoundedSessionRateLimiter(max_keys=MAX_RATE_SESSIONS)
        # 供 cache_census.py 显式路径 `web_astro_card_service._rate_windows` 盘点
        self._rate_windows = self._rate_limiter._windows
        self._ops_written_since_prune = 0
        # 仅限只读列表热路径 list_cards() 使用的 5s 短缓存（写路径/预览/门禁严禁读缓存）；
        # 配单调代次计数器防慢读覆盖急停写入的 Check-Then-Set 竞态。
        self._switch_cache_seq: int = 0
        self._switch_pref_cache: tuple[float, tuple[bool, float | None, str, bool, bool]] | None = None
        self._ops_cache_seq: int = 0
        self._unresolved_ops_cache: tuple[float, dict[str, str]] | None = None
        self._risk_cache_seq: int = 0
        self._risk_settings_cache: tuple[float, Any] | None = None
        # #T032 卡片时间感知：持久化冷基线哨兵 + 有界内存缓存（登记 cache_census.py）
        self._seen_times: OrderedDict[str, tuple[int, int]] = OrderedDict()
        self._bootstrap_done: bool = False
        self._seen_times_loaded: bool = False
        self._time_meta_seq: int = 0
        self._time_meta_cache: tuple[float, dict[str, int], dict[str, tuple[int, str]]] | None = None
        # 仅保留上一份只读 draft_created 快照供 mobile_summary 零 I/O 兜底（绝不用于 Web 写时缓存）
        self._last_draft_created_ro: dict[str, int] = {}
        self._mobile_touches: OrderedDict[str, tuple[Any, ...]] = OrderedDict()
        self._attempt_created_cache: OrderedDict[str, tuple[str, int | None]] = OrderedDict()
        # 有界分桶列表快照缓存（上限 16 桶、单项 <= 4 MiB，登记 cache_census.py；写路径严禁读取）
        self._list_cache: OrderedDict[tuple[Any, ...], _CachedCardsListBucket] = OrderedDict()

    def _ensure_list_cache(self) -> OrderedDict[tuple[Any, ...], _CachedCardsListBucket]:
        cache = getattr(self, "_list_cache", None)
        if cache is None:
            cache = OrderedDict()
            self._list_cache = cache
        return cache

    def _clear_list_cache(self) -> None:
        cache = getattr(self, "_list_cache", None)
        if cache is not None:
            cache.clear()
        bump_astro_cards_epoch()

    def _invalidate_switch_pref_cache(self) -> None:
        self._switch_cache_seq += 1
        self._switch_pref_cache = None
        self._clear_list_cache()

    def _invalidate_unresolved_ops_cache(self) -> None:
        self._ops_cache_seq += 1
        self._unresolved_ops_cache = None
        self._clear_list_cache()

    def invalidate_risk_settings_cache(self) -> None:
        self._risk_cache_seq += 1
        self._risk_settings_cache = None
        self._clear_list_cache()

    def invalidate_time_meta_cache(self) -> None:
        self._time_meta_seq += 1
        self._time_meta_cache = None
        self._clear_list_cache()

    def record_mobile_touch(self, card_id: str, kind: str, now_ms: int | None = None) -> None:
        cid = str(card_id or "").strip()
        if not cid or kind not in ("params", "control", "created"):
            return
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        prev = self._mobile_touches.get(cid)
        prev_created_ms: int | None = None
        if isinstance(prev, tuple):
            if len(prev) >= 3 and prev[2]:
                prev_created_ms = int(prev[2])
            elif len(prev) >= 2 and prev[1] == "created" and prev[0]:
                prev_created_ms = int(prev[0])
        created_ms = prev_created_ms
        if kind == "created":
            created_ms = ts if created_ms is None else min(created_ms, ts)
        self._mobile_touches[cid] = (ts, kind, created_ms)
        self._mobile_touches.move_to_end(cid)
        while len(self._mobile_touches) > 512:
            self._mobile_touches.popitem(last=False)
        self.invalidate_time_meta_cache()

    async def initialize(self) -> int:
        """启动恢复（Fail-Closed）：将遗留 submitting 标记为 unknown，并安全初始化 astro_card_seen_times。"""
        now_ms = int(time.time() * 1000)
        async with self._db_lock:
            await self.db.execute(
                "INSERT OR IGNORE INTO web_astro_control_switch(singleton, enabled, changed_at, changed_by) "
                "VALUES (1, 0, 0, 'init')"
            )
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS web_astro_control_preferences (
                  singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                  confirm_delete INTEGER NOT NULL DEFAULT 1 CHECK(confirm_delete IN (0, 1)),
                  confirm_toggle INTEGER NOT NULL DEFAULT 1 CHECK(confirm_toggle IN (0, 1)),
                  updated_at REAL NOT NULL DEFAULT 0,
                  updated_by TEXT NOT NULL DEFAULT ''
                )
                """
            )
            await self.db.execute(
                "INSERT OR IGNORE INTO web_astro_control_preferences("
                "singleton, confirm_delete, confirm_toggle, updated_at, updated_by"
                ") VALUES (1, 1, 1, 0, 'init')"
            )
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS astro_card_seen_times (
                  card_id TEXT PRIMARY KEY,
                  first_seen_at_ms INTEGER NOT NULL,
                  is_bootstrap INTEGER NOT NULL CHECK(is_bootstrap IN (0, 1))
                )
                """
            )
            cursor = await self.db.execute(
                """
                UPDATE astro_card_ops
                SET status='unknown',
                    error_code=CASE WHEN error_code='' THEN 'STARTUP_RECOVERY_UNKNOWN' ELSE error_code END,
                    message=CASE WHEN message='' THEN '进程重启前处于 submitting 状态，结果未明禁止盲重试' ELSE message END,
                    updated_at_ms=?
                WHERE status='submitting'
                """,
                (now_ms,),
            )
            recovered = int(cursor.rowcount or 0)
            await self.db.commit()
            self._invalidate_switch_pref_cache()
            self._invalidate_unresolved_ops_cache()
            self.invalidate_time_meta_cache()
        await self._load_seen_times_from_db()
        if not check_single_worker_env():
            logger.warning("WEB_CONCURRENCY / UVICORN_WORKERS 非单 worker，Web Astro 写控制已强制锁定只读")
        if recovered:
            audit_logger.warning("web_astro_startup_recovery recovered_unknown=%s", recovered)
        return recovered

    def _settings(self):
        return self.state.settings

    def _astro_client(self):
        client = getattr(self.state, "astro_client", None)
        if client is None or not client.config.configured:
            raise HTTPException(503, "Astro SDK 未配置或未就绪")
        return client

    def _alert_service(self):
        svc = getattr(self.state, "astro_alert_service", None)
        if svc is None or not hasattr(svc, "pair_lock"):
            raise HTTPException(503, "Astro 并发锁服务未就绪")
        return svc

    async def _read_runtime_switch(self) -> tuple[bool, float | None, str]:
        async with self._db_lock:
            async with self.db.execute(
                "SELECT enabled, changed_at, changed_by FROM web_astro_control_switch WHERE singleton=1"
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return False, None, ""
        changed_at = float(row["changed_at"]) if row["changed_at"] else None
        return bool(row["enabled"]), changed_at, str(row["changed_by"] or "")

    async def _read_preferences(self) -> tuple[bool, bool]:
        async with self._db_lock:
            async with self.db.execute(
                "SELECT confirm_delete, confirm_toggle FROM web_astro_control_preferences WHERE singleton=1"
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return True, True
        return bool(row["confirm_delete"]), bool(row["confirm_toggle"])

    async def _read_switch_and_preferences(
        self, *, use_cache: bool = False
    ) -> tuple[bool, float | None, str, bool, bool]:
        if use_cache:
            cached = self._switch_pref_cache
            if cached is not None and (time.monotonic() - cached[0]) < READ_CACHE_TTL_SECONDS:
                return cached[1]
        seq_before = self._switch_cache_seq
        async with self._db_lock:
            async with self.db.execute(
                "SELECT enabled, changed_at, changed_by FROM web_astro_control_switch WHERE singleton=1"
            ) as cursor:
                sw_row = await cursor.fetchone()
            async with self.db.execute(
                "SELECT confirm_delete, confirm_toggle FROM web_astro_control_preferences WHERE singleton=1"
            ) as cursor:
                pref_row = await cursor.fetchone()
            if sw_row is None:
                runtime_enabled, changed_at, changed_by = False, None, ""
            else:
                changed_at = float(sw_row["changed_at"]) if sw_row["changed_at"] else None
                runtime_enabled, changed_by = bool(sw_row["enabled"]), str(sw_row["changed_by"] or "")
            if pref_row is None:
                confirm_delete, confirm_toggle = True, True
            else:
                confirm_delete, confirm_toggle = bool(pref_row["confirm_delete"]), bool(pref_row["confirm_toggle"])
            result = (runtime_enabled, changed_at, changed_by, confirm_delete, confirm_toggle)
            if self._switch_cache_seq == seq_before:
                self._switch_pref_cache = (time.monotonic(), result)
        return result

    async def switch_status(self, *, use_cache: bool = False) -> WebAstroSwitchStatus:
        settings = self._settings()
        env_enabled = bool(getattr(settings, "web_astro_card_control_enabled", False))
        dry_run = bool(getattr(settings, "astro_dry_run_only", True))
        allow_live = bool(getattr(settings, "web_astro_allow_enable_live", False))
        allow_delete = bool(getattr(settings, "web_astro_allow_delete_card", False))
        allow_safe_close = bool(getattr(settings, "web_astro_allow_safe_close", True))
        safe_close_max_buf = float(getattr(settings, "safe_close_max_buffer_pct", 3.0))
        single_worker = check_single_worker_env()
        runtime_enabled, changed_at, changed_by, confirm_delete, confirm_toggle = (
            await self._read_switch_and_preferences(use_cache=use_cache)
        )
        effective = env_enabled and (not dry_run) and runtime_enabled and single_worker
        delete_effective = effective and allow_delete
        safe_close_effective = effective and allow_safe_close

        reason = ""
        if not single_worker:
            reason = "检测到多 worker 部署（WEB_CONCURRENCY/UVICORN_WORKERS > 1），进程内锁不可用，已强制锁定只读"
        elif dry_run:
            reason = "当前处于 ASTRO_DRY_RUN_ONLY 演练模式（支持看卡与差异预览，禁止提交实盘写入）"
        elif not env_enabled:
            reason = "服务端环境变量 WEB_ASTRO_CARD_CONTROL_ENABLED=false（全局只读模式）"
        elif not runtime_enabled:
            reason = "网页改卡运行时开关当前处于关闭态（只读保护）"

        return WebAstroSwitchStatus(
            effective=effective,
            env_enabled=env_enabled,
            runtime_enabled=runtime_enabled,
            dry_run_only=dry_run,
            single_worker_ok=single_worker,
            allow_enable_live=allow_live,
            allow_delete_card=allow_delete,
            delete_effective=delete_effective,
            allow_safe_close=allow_safe_close,
            safe_close_effective=safe_close_effective,
            safe_close_max_buffer_pct=safe_close_max_buf,
            confirm_delete=confirm_delete,
            confirm_toggle=confirm_toggle,
            max_leverage=int(settings.effective_web_astro_max_leverage),
            large_cap_usdt=float(settings.web_astro_large_cap_usdt),
            est_mmr_pct=float(settings.web_astro_est_mmr_pct),
            changed_at=changed_at,
            changed_by=changed_by,
            write_generation=self._write_generation,
            reason=reason,
        )

    async def set_preferences(
        self,
        *,
        confirm_delete: bool | None = None,
        confirm_toggle: bool | None = None,
        source: str,
        session_hash: str,
        client_ip: str,
        browser_label: str,
    ) -> WebAstroSwitchStatus:
        """更新网页/桌面端 Astro 卡片操作确认偏好（服务端持久化，跨端同步）。"""
        with astro_cards_write_guard():
            self._clear_list_cache()
            return await self._set_preferences_inner(
                confirm_delete=confirm_delete,
                confirm_toggle=confirm_toggle,
                source=source,
                session_hash=session_hash,
                client_ip=client_ip,
                browser_label=browser_label,
            )

    async def _set_preferences_inner(
        self,
        *,
        confirm_delete: bool | None = None,
        confirm_toggle: bool | None = None,
        source: str,
        session_hash: str,
        client_ip: str,
        browser_label: str,
    ) -> WebAstroSwitchStatus:
        now_s = time.time()
        actor = f"{source}:{browser_label or 'web'}"[:80]
        async with self._switch_lock:
            prev_del, prev_tog = await self._read_preferences()
            next_del = prev_del if confirm_delete is None else bool(confirm_delete)
            next_tog = prev_tog if confirm_toggle is None else bool(confirm_toggle)
            async with self._db_lock:
                await self.db.execute(
                    """
                    INSERT INTO web_astro_control_preferences(
                      singleton, confirm_delete, confirm_toggle, updated_at, updated_by
                    ) VALUES (1, ?, ?, ?, ?)
                    ON CONFLICT(singleton) DO UPDATE SET
                      confirm_delete=excluded.confirm_delete,
                      confirm_toggle=excluded.confirm_toggle,
                      updated_at=excluded.updated_at,
                      updated_by=excluded.updated_by
                    """,
                    (1 if next_del else 0, 1 if next_tog else 0, now_s, actor),
                )
                await self.db.commit()
                self._invalidate_switch_pref_cache()
            status = await self.switch_status()
        audit_logger.info(
            "web_astro_preferences_updated session=%s ip=%s actor=%s confirm_delete=%s->%s confirm_toggle=%s->%s",
            session_hash[:8],
            client_ip[:64],
            actor,
            prev_del,
            next_del,
            prev_tog,
            next_tog,
        )
        return status

    async def set_runtime_switch(
        self,
        enabled: bool,
        *,
        source: str,
        session_hash: str,
        client_ip: str,
        browser_label: str,
        confirm: bool = False,
    ) -> WebAstroSwitchStatus:
        """切换 Web 写运行时开关：关=L0 免确认并递增 write_generation 急停在途请求；开=需确认+审计+急推。"""
        with astro_cards_write_guard():
            self._clear_list_cache()
            return await self._set_runtime_switch_inner(
                enabled,
                source=source,
                session_hash=session_hash,
                client_ip=client_ip,
                browser_label=browser_label,
                confirm=confirm,
            )

    async def _set_runtime_switch_inner(
        self,
        enabled: bool,
        *,
        source: str,
        session_hash: str,
        client_ip: str,
        browser_label: str,
        confirm: bool = False,
    ) -> WebAstroSwitchStatus:
        if enabled and not confirm:
            raise HTTPException(400, "开启网页改卡开关必须明确确认")
        now_s = time.time()
        now_ms = int(now_s * 1000)
        actor = f"{source}:{browser_label or 'web'}"[:80]
        async with self._switch_lock:
            prev_enabled, _, _ = await self._read_runtime_switch()
            changed = prev_enabled != enabled
            async with self._db_lock:
                await self.db.execute(
                    """
                    INSERT INTO web_astro_control_switch(singleton, enabled, changed_at, changed_by)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(singleton) DO UPDATE SET
                      enabled=excluded.enabled,
                      changed_at=excluded.changed_at,
                      changed_by=excluded.changed_by
                    """,
                    (1 if enabled else 0, now_s, actor),
                )
                if changed or not enabled:
                    op_id = f"op_{uuid4().hex[:16]}"
                    diff_payload = [{"field": "runtime_enabled", "before": prev_enabled, "after": enabled}]
                    op_source = "mobile_kill" if source.startswith("mobile_kill") else ("web_l0" if not enabled else "web")
                    await self.db.execute(
                        """
                        INSERT INTO astro_card_ops(
                          id, idempotency_key, created_at_ms, updated_at_ms, source,
                          session_hash_prefix, client_ip, browser_label, card_id, card_name,
                          pair_type, kind, risk_level, risk_flag_codes, holding_at_write,
                          diff_json, before_fp, after_fp, status, error_code, message
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 'GLOBAL_WEB_SWITCH', '', 'switch', ?, '[]', 0, ?, '', '', 'confirmed', '', ?)
                        """,
                        (
                            op_id,
                            f"switch:{op_id}",
                            now_ms,
                            now_ms,
                            op_source,
                            session_hash[:8],
                            client_ip[:64],
                            browser_label[:80],
                            "L0" if not enabled else "L2",
                            json.dumps(diff_payload, ensure_ascii=False),
                            "已降级为只读模式" if not enabled else "已开启网页改卡运行时开关",
                        ),
                    )
                await self.db.commit()
                self._invalidate_switch_pref_cache()
            if not enabled:
                self._write_generation += 1
            status = await self.switch_status()

        if changed:
            title = "网页改卡开关已开启" if enabled else "网页改卡已紧急降级只读"
            body = (
                f"来源：{actor}，时间：{datetime.fromtimestamp(now_s, UTC).isoformat(timespec='seconds')}"
            )
            await self._emit_external_notice(
                title=title,
                body=body,
                card_id="",
                card_name="",
                send_push=True,
            )
        return status

    async def force_readonly(self, *, source: str = "mobile_kill") -> None:
        """D5-C 单向联动：手机端紧急停用时，将 Web 运行时开关一并拉为只读（永不抛异常影响手机端）。"""
        try:
            await self.set_runtime_switch(
                False,
                source=source,
                session_hash="mobile__",
                client_ip="",
                browser_label=source,
                confirm=False,
            )
        except Exception:
            logger.warning("手机紧急停用联动关闭 Web 改卡开关失败", exc_info=False)

    async def _unresolved_ops_by_card(self, *, use_cache: bool = False) -> dict[str, str]:
        if use_cache:
            cached = self._unresolved_ops_cache
            if cached is not None and (time.monotonic() - cached[0]) < READ_CACHE_TTL_SECONDS:
                return dict(cached[1])
        seq_before = self._ops_cache_seq
        async with self._db_lock:
            async with self.db.execute(
                """
                SELECT card_id, id
                FROM astro_card_ops
                WHERE card_id != '' AND status IN ('submitting', 'unknown')
                ORDER BY created_at_ms DESC
                """
            ) as cursor:
                rows = await cursor.fetchall()
            mapping: dict[str, str] = {}
            for row in rows:
                cid = str(row["card_id"])
                if cid and cid not in mapping:
                    mapping[cid] = str(row["id"])
            if self._ops_cache_seq == seq_before:
                self._unresolved_ops_cache = (time.monotonic(), dict(mapping))
        return mapping

    async def _load_risk_settings_for_list(self) -> Any:
        """只读列表热路径 5s 短缓存，规避每 1-2s 查 SQLite + model_copy(deep=True)。"""
        cached = self._risk_settings_cache
        if cached is not None and (time.monotonic() - cached[0]) < READ_CACHE_TTL_SECONDS:
            return cached[1]
        seq_before = self._risk_cache_seq
        risk_settings = await load_risk_settings_from_state(self.state)
        if self._risk_cache_seq == seq_before:
            self._risk_settings_cache = (time.monotonic(), risk_settings)
        return risk_settings

    async def _unresolved_op_for_card(self, card_id: str) -> str | None:
        async with self._db_lock:
            async with self.db.execute(
                """
                SELECT id FROM astro_card_ops
                WHERE card_id=? AND status IN ('submitting', 'unknown')
                ORDER BY created_at_ms DESC LIMIT 1
                """,
                (card_id,),
            ) as cursor:
                row = await cursor.fetchone()
        return str(row["id"]) if row is not None else None

    def _touch_live_bbo_sources(self, cards: list[WebAstroCard], *, replace: bool) -> None:
        """非阻塞通知 Gate/HL WS 白名单与 Layer 2 CEX BBO 服务，任何异常静默隔离。"""
        try:
            gate_pins, cex_targets = extract_live_bbo_targets(cards)
        except Exception:  # noqa: BLE001
            return
        gate_rt = getattr(self.state, "gate_bbo_runtime", None)
        pin_fn = getattr(gate_rt, "pin_subscriptions", None)
        if callable(pin_fn):
            try:
                pin_fn(gate_pins, replace=replace)
            except Exception:  # noqa: BLE001
                logger.debug("Gate BBO pin_subscriptions failed", exc_info=False)
        hl_stream = getattr(self.state, "hyperliquid_bbo_stream", None)
        hl_pin_fn = getattr(hl_stream, "pin_coins", None)
        if callable(hl_pin_fn):
            try:
                ordered = sorted(
                    enumerate(cards),
                    key=lambda item: (
                        not item[1].holding,
                        item[1].state != "running",
                        item[1].state == "paused",
                        item[1].upstream_order if item[1].upstream_order is not None else item[0],
                        item[0],
                    ),
                )
                hl_pins: list[str] = []
                hl_seen: set[str] = set()
                for _, card in ordered:
                    ctype = (card.type or "FF").strip().upper()
                    for ex, is_spot, raw_sym in (
                        (card.buy_ex, ctype[0:1] == "S", card.raw_symbol_a),
                        (card.sell_ex, ctype[1:2] == "S", card.raw_symbol_b),
                    ):
                        norm_ex = (ex or "").strip().lower().removeprefix("gc-")
                        if norm_ex not in ("hyperliquid", "hl", "hyper") or is_spot:
                            continue
                        cleaned = (raw_sym or "").strip()
                        if cleaned and not cleaned.startswith("@") and "/" not in cleaned and cleaned not in hl_seen:
                            hl_seen.add(cleaned)
                            hl_pins.append(cleaned)
                hl_pin_fn(hl_pins, replace=replace, source="astro")
            except Exception:  # noqa: BLE001
                logger.debug("Hyperliquid BBO pin_coins (astro) failed", exc_info=False)
        live_bbo = getattr(self.state, "astro_card_live_bbo", None)
        touch_fn = getattr(live_bbo, "touch", None)
        if callable(touch_fn):
            try:
                touch_fn(cex_targets, replace=replace)
            except Exception:  # noqa: BLE001
                logger.debug("AstroCardLiveBbo touch failed", exc_info=False)

    def _pin_interval_transition_targets(self, cards: list[WebAstroCard]) -> None:
        """非阻塞置顶活跃 Astro 卡片中的 1h/2h 永续腿（及待探测/8->4h OKX 腿），零 HTTP。

        排序策略：持仓/启用卡优先 -> 1h/2h 腿优先 -> 待探测或已确认 8->4h 的 OKX 4h 腿，
        显式排除已确认默认 4h 的稳态 OKX 腿、现货腿与非五所目标，防止挤占 32 席。
        """
        tracker = getattr(self.state, "interval_transition_tracker", None)
        pin_fn = getattr(tracker, "pin_priority_keys", None)
        if tracker is None or not getattr(tracker, "enabled", False) or not callable(pin_fn):
            return
        has_probe = getattr(tracker, "has_fresh_okx_4h_probe", None)
        get_okx_def = getattr(tracker, "get_cached_okx_4h_default", None)

        def _norm_ex(raw_ex: str | None) -> str:
            cleaned = (raw_ex or "").strip().lower().removeprefix("gc-")
            return {"hl": "hyperliquid", "bitgetr": "bitget"}.get(cleaned, cleaned)

        prioritized: list[tuple[int, int, str, str]] = []
        for idx, card in enumerate(cards):
            ctype = (card.type or "FF").strip().upper()
            buy_is_spot = len(ctype) >= 1 and ctype[0] == "S"
            sell_is_spot = len(ctype) >= 2 and ctype[1] == "S"
            card_active = 0 if (card.holding or card.status) else 1
            leg_specs = (
                (buy_is_spot, card.buy_ex, card.raw_symbol_a, card.funding_interval_h_a),
                (sell_is_spot, card.sell_ex, card.raw_symbol_b, card.funding_interval_h_b),
            )
            for is_spot, raw_ex, raw_sym, iv in leg_specs:
                if is_spot or not raw_sym or iv is None:
                    continue
                ex = _norm_ex(raw_ex)
                raw = raw_sym.strip().upper()
                if not raw:
                    continue
                if iv in (1, 2):
                    # 1h/2h 腿始终高优先级置顶（tier 0: 持仓/启用, tier 1: 暂停）
                    prioritized.append((card_active, idx, ex, raw))
                elif ex == "okx" and iv == 4:
                    # 已确认非 8->4h 的常规稳态 OKX 4h 腿不占用 32 席
                    if callable(has_probe) and has_probe(raw):
                        if not callable(get_okx_def) or get_okx_def(raw) != 8:
                            continue
                    prioritized.append((2 + card_active, idx, ex, raw))
        if not prioritized:
            return
        prioritized.sort(key=lambda item: (item[0], item[1]))
        try:
            pin_fn([(ex, raw) for _, _, ex, raw in prioritized])
        except Exception:  # noqa: BLE001
            logger.debug("FundingIntervalTransitionTracker pin_priority_keys failed", exc_info=False)

    def _projection_deps(self) -> tuple[Any, Any, FeeSettings, Any, Any, Any]:
        pf_mem = getattr(self.state, "premium_funding_memory", None)
        sched_cache = getattr(self.state, "binance_trading_schedule_cache", None)
        sched_getter = getattr(sched_cache, "get_cached", None) or getattr(sched_cache, "latest_snapshot", None)
        trading_schedule = sched_getter() if callable(sched_getter) else None
        fee_settings = getattr(getattr(self.state, "market_collector", None), "fee_settings", None) or FeeSettings()
        liq_risk_monitor = getattr(self.state, "position_liq_monitor", None)
        iv_tracker = getattr(self.state, "interval_transition_tracker", None)
        store = getattr(self.state, "snapshot_store", None)
        sym_idx_fn = getattr(store, "get_instrument_symbol_index", None)
        symbol_index = sym_idx_fn() if callable(sym_idx_fn) else None
        return pf_mem, trading_schedule, fee_settings, liq_risk_monitor, iv_tracker, symbol_index

    def _attach_open_gate(self, pair: dict[str, Any], card: WebAstroCard) -> WebAstroCard:
        monitor = getattr(self.state, "astro_card_gate_monitor", None)
        if monitor is not None:
            getter = getattr(monitor, "get_projected_open_gate", None)
            if callable(getter):
                card.open_gate = getter(pair, card)
        return card

    async def get_gate_health(self) -> WebAstroGateHealthResponse:
        monitor = getattr(self.state, "astro_card_gate_monitor", None)
        if monitor is None:
            raise HTTPException(503, "卡片门禁巡检服务尚未就绪")
        return monitor.build_health_response(refreshed=False)

    async def refresh_gate_health(self) -> WebAstroGateHealthResponse:
        monitor = getattr(self.state, "astro_card_gate_monitor", None)
        if monitor is None:
            raise HTTPException(503, "卡片门禁巡检服务尚未就绪")
        with astro_cards_write_guard():
            self._clear_list_cache()
            resp, limited = await monitor.refresh_now(enforce_min_interval=True)
            if limited:
                raise HTTPException(429, "实盘只读复检过于频繁，请 5 秒后再试")
            self._clear_list_cache()
            return resp

    async def _project_single(
        self,
        pair: dict[str, Any],
        *,
        cache_age_ms: int | None = None,
        unresolved_op_id: str | None = None,
    ) -> WebAstroCard:
        now = datetime.now(UTC)
        risk_settings = await load_risk_settings_from_state(self.state)
        stale_after = float(getattr(risk_settings, "stale_after_seconds", 120.0) or 120.0)
        lookup = build_market_lookup_from_state(
            self.state,
            risk_settings,
            now=now,
            stale_after=stale_after,
        )
        pf_mem, trading_schedule, fee_settings, liq_risk_monitor, iv_tracker, symbol_index = self._projection_deps()
        card = project_web_astro_card(
            pair,
            lookup,
            now=now,
            stale_after=stale_after,
            est_mmr_pct=float(self._settings().web_astro_est_mmr_pct),
            cache_age_ms=cache_age_ms,
            unresolved_op_id=unresolved_op_id,
            premium_funding_memory=pf_mem,
            trading_schedule=trading_schedule,
            fee_settings=fee_settings,
            liq_risk_monitor=liq_risk_monitor,
            interval_transition_tracker=iv_tracker,
            symbol_index=symbol_index,
        )
        guardian = getattr(self.state, "position_guardian", None)
        if guardian is not None and card.id:
            card.guardian = guardian.get_badge(card.id)
        return self._attach_open_gate(pair, card)

    async def project_holding_cards_for_guardian(
        self,
    ) -> tuple[list[WebAstroCard], dict[str, Any], dict[str, tuple[str, bool, bool]]]:
        """仅供 PositionGuardianService 调用：复用只读缓存，仅投影 holding 持仓卡（0 SDK 写配额）。"""
        client = getattr(self.state, "astro_client", None)
        if client is None or not getattr(getattr(client, "config", None), "configured", False):
            return [], {}, {}
        try:
            readonly_fn = getattr(client, "list_pairs_cached_readonly", None)
            pairs = await (readonly_fn() if callable(readonly_fn) else client.list_pairs_cached())
        except AstroClientError:
            return [], {}, {}

        all_status: dict[str, tuple[str, bool, bool]] = {}
        holding_pairs: list[tuple[int, Any]] = []
        for idx, pair in enumerate(pairs):
            if not hasattr(pair, "get"):
                continue
            cid = str(pair.get("id") or "").strip()
            cname = str(pair.get("name") or "").strip()
            is_enabled = bool(pair.get("status"))
            holding, _, _ = pair_holding_and_imbalance(pair)  # type: ignore[arg-type]
            if cid:
                all_status[cid] = (cname, is_enabled, holding)
            if holding:
                holding_pairs.append((idx, pair))

        if not holding_pairs:
            return [], {}, all_status

        cache_age_ms = compute_pairs_cache_age_ms(client)
        now = datetime.now(UTC)
        risk_settings = await self._load_risk_settings_for_list()
        stale_after = float(getattr(risk_settings, "stale_after_seconds", 120.0) or 120.0)
        lookup = build_market_lookup_from_state(
            self.state,
            risk_settings,
            now=now,
            stale_after=stale_after,
        )
        est_mmr = float(self._settings().web_astro_est_mmr_pct)
        unresolved = await self._unresolved_ops_by_card(use_cache=True)
        pf_mem, trading_schedule, fee_settings, liq_risk_monitor, iv_tracker, symbol_index = self._projection_deps()

        projected: list[WebAstroCard] = []
        raw_by_id: dict[str, Any] = {}
        for idx, pair in holding_pairs:
            cid = str(pair.get("id") or "")
            card = project_web_astro_card(
                pair,
                lookup,
                now=now,
                stale_after=stale_after,
                est_mmr_pct=est_mmr,
                cache_age_ms=cache_age_ms,
                unresolved_op_id=unresolved.get(cid),
                upstream_order=idx,
                premium_funding_memory=pf_mem,
                trading_schedule=trading_schedule,
                fee_settings=fee_settings,
                liq_risk_monitor=liq_risk_monitor,
                interval_transition_tracker=iv_tracker,
                symbol_index=symbol_index,
            )
            projected.append(card)
            if cid:
                raw_by_id[cid] = pair
        return projected, raw_by_id, all_status

    MAX_AMBUSH_GUARDIAN_CARDS = 64

    async def project_ambush_open_cards_for_guardian(
        self,
        raw_pairs: list[Any] | tuple[Any, ...] | None = None,
    ) -> tuple[list[WebAstroCard], dict[str, Any]]:
        """仅供 PositionGuardianService #T069 调用：复用只读缓存，仅投影空仓且实盘可开仓的运行卡（0 SDK 写配额）。"""
        client = getattr(self.state, "astro_client", None)
        if raw_pairs is None:
            if client is None or not getattr(getattr(client, "config", None), "configured", False):
                return [], {}
            try:
                readonly_fn = getattr(client, "list_pairs_cached_readonly", None)
                pairs = await (readonly_fn() if callable(readonly_fn) else client.list_pairs_cached())
            except AstroClientError:
                return [], {}
        else:
            pairs = raw_pairs

        ambush_pairs: list[tuple[int, Any]] = []
        for idx, pair in enumerate(pairs):
            if not hasattr(pair, "get"):
                continue
            holding, _, _ = pair_holding_and_imbalance(pair)  # type: ignore[arg-type]
            if holding:
                continue
            if not is_live_openable(pair):  # type: ignore[arg-type]
                continue
            ambush_pairs.append((idx, pair))
            if len(ambush_pairs) >= self.MAX_AMBUSH_GUARDIAN_CARDS:
                break

        if not ambush_pairs:
            return [], {}

        cache_age_ms = compute_pairs_cache_age_ms(client) if client is not None else None
        now = datetime.now(UTC)
        risk_settings = await self._load_risk_settings_for_list()
        stale_after = float(getattr(risk_settings, "stale_after_seconds", 120.0) or 120.0)
        lookup = build_market_lookup_from_state(
            self.state,
            risk_settings,
            now=now,
            stale_after=stale_after,
        )
        est_mmr = float(self._settings().web_astro_est_mmr_pct)
        unresolved = await self._unresolved_ops_by_card(use_cache=True)
        pf_mem, trading_schedule, fee_settings, liq_risk_monitor, iv_tracker, symbol_index = self._projection_deps()

        projected: list[WebAstroCard] = []
        raw_by_id: dict[str, Any] = {}
        for idx, pair in ambush_pairs:
            cid = str(pair.get("id") or "")
            card = project_web_astro_card(
                pair,
                lookup,
                now=now,
                stale_after=stale_after,
                est_mmr_pct=est_mmr,
                cache_age_ms=cache_age_ms,
                unresolved_op_id=unresolved.get(cid),
                upstream_order=idx,
                premium_funding_memory=pf_mem,
                trading_schedule=trading_schedule,
                fee_settings=fee_settings,
                liq_risk_monitor=liq_risk_monitor,
                interval_transition_tracker=iv_tracker,
                symbol_index=symbol_index,
            )
            projected.append(card)
            if cid:
                raw_by_id[cid] = pair
        return projected, raw_by_id

    _SEEN_BOOTSTRAP_SENTINEL = "__BOOTSTRAP_DONE__"
    _SEEN_CACHE_MAX = 2048
    _TIME_META_CACHE_TTL_S = 30.0
    _ATTEMPT_MATCH_WINDOW_MS = 600_000

    @staticmethod
    def _normalized_pair_route_key(pair: dict[str, Any]) -> str:
        b_dex = _effective_dex(pair, "buyEx", "aHlDex", "aEffectiveHlDex")
        s_dex = _effective_dex(pair, "sellEx", "bHlDex", "bEffectiveHlDex")
        patched = pair
        if b_dex or s_dex:
            patched = dict(pair)
            if b_dex:
                patched["aHlDex"] = b_dex
            if s_dex:
                patched["bHlDex"] = s_dex
        return route_key(patched)

    def _prune_seen_times_cache(self, live_ids: set[str]) -> None:
        if len(self._seen_times) <= self._SEEN_CACHE_MAX:
            return
        for old_id in list(self._seen_times.keys()):
            if len(self._seen_times) <= self._SEEN_CACHE_MAX:
                break
            if old_id not in live_ids:
                self._seen_times.pop(old_id, None)

    async def _load_seen_times_from_db(self) -> None:
        try:
            async with self._db_lock:
                await self.db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS astro_card_seen_times (
                      card_id TEXT PRIMARY KEY,
                      first_seen_at_ms INTEGER NOT NULL,
                      is_bootstrap INTEGER NOT NULL CHECK(is_bootstrap IN (0, 1))
                    )
                    """
                )
                async with self.db.execute(
                    "SELECT first_seen_at_ms, is_bootstrap FROM astro_card_seen_times WHERE card_id = ?",
                    (self._SEEN_BOOTSTRAP_SENTINEL,),
                ) as cursor:
                    sentinel_row = await cursor.fetchone()
                async with self.db.execute(
                    "SELECT card_id, first_seen_at_ms, is_bootstrap FROM astro_card_seen_times "
                    "WHERE card_id != ? ORDER BY first_seen_at_ms DESC LIMIT ?",
                    (self._SEEN_BOOTSTRAP_SENTINEL, self._SEEN_CACHE_MAX + 16),
                ) as cursor:
                    rows = await cursor.fetchall()
            loaded: OrderedDict[str, tuple[int, int]] = OrderedDict()
            for row in reversed(rows):
                cid = str(row["card_id"] or "")
                if cid:
                    loaded[cid] = (int(row["first_seen_at_ms"]), int(row["is_bootstrap"]))
            self._seen_times = loaded
            self._bootstrap_done = sentinel_row is not None
            self._seen_times_loaded = True
        except Exception as exc:  # noqa: BLE001 - 时间感知降级绝不阻断卡片列表主链路
            logger.warning("astro_card_seen_times load failed: %s", exc)
            self._seen_times_loaded = True

    async def _sync_seen_times(self, pairs: list[dict[str, Any]], now_ms: int) -> None:
        if not self._seen_times_loaded:
            await self._load_seen_times_from_db()
        live_ids: list[str] = []
        seen_live: set[str] = set()
        for pair in pairs:
            raw_id = pair.get("id")
            cid = str(raw_id).strip() if raw_id is not None else ""
            if cid and cid != self._SEEN_BOOTSTRAP_SENTINEL and cid not in seen_live:
                seen_live.add(cid)
                live_ids.append(cid)
        missing = [cid for cid in live_ids if cid not in self._seen_times]
        # 热路径 O(1) 命中：已完成冷基线且无新卡时零 SQL
        if self._bootstrap_done and not missing:
            return
        try:
            existing_in_db: dict[str, tuple[int, int]] = {}
            async with self._db_lock:
                # 先回查库内已有记录，避免 LRU 淘汰/重启截断后把长寿老卡误标为新发现
                for offset in range(0, len(missing), 500):
                    chunk = missing[offset : offset + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    async with self.db.execute(
                        f"SELECT card_id, first_seen_at_ms, is_bootstrap FROM astro_card_seen_times "
                        f"WHERE card_id IN ({placeholders})",
                        chunk,
                    ) as cursor:
                        for row in await cursor.fetchall():
                            existing_in_db[str(row["card_id"])] = (
                                int(row["first_seen_at_ms"]),
                                int(row["is_bootstrap"]),
                            )
                to_insert: list[tuple[str, int, int]] = []
                if not self._bootstrap_done:
                    # 首次成功 list_pairs 拍（即使 0 张卡）：当拍存量卡标 is_bootstrap=1，并原子写入哨兵
                    for cid in missing:
                        if cid not in existing_in_db:
                            to_insert.append((cid, now_ms, 1))
                    to_insert.append((self._SEEN_BOOTSTRAP_SENTINEL, now_ms, 1))
                else:
                    for cid in missing:
                        if cid not in existing_in_db:
                            to_insert.append((cid, now_ms, 0))
                if to_insert:
                    await self.db.executemany(
                        "INSERT OR IGNORE INTO astro_card_seen_times (card_id, first_seen_at_ms, is_bootstrap) "
                        "VALUES (?, ?, ?)",
                        to_insert,
                    )
                    await self.db.commit()
            for cid, (ts, is_boot) in existing_in_db.items():
                self._seen_times[cid] = (ts, is_boot)
                self._seen_times.move_to_end(cid)
            for cid, ts, is_boot in to_insert:
                if cid == self._SEEN_BOOTSTRAP_SENTINEL:
                    self._bootstrap_done = True
                elif cid not in self._seen_times:
                    self._seen_times[cid] = (ts, is_boot)
                    self._seen_times.move_to_end(cid)
            self._prune_seen_times_cache(seen_live)
        except Exception as exc:  # noqa: BLE001 - 时间持久化异常绝不阻断主查询
            logger.warning("astro_card_seen_times sync failed: %s", exc)

    async def _load_time_meta_cached(
        self,
    ) -> tuple[dict[str, int], dict[str, tuple[int, str]]]:
        """30s TTL + 写时失效的轻量聚合缓存：稳态每 3~6s 轮询 0 次 SQL。"""
        now_m = time.monotonic()
        cached = self._time_meta_cache
        if cached is not None and (now_m - cached[0]) < self._TIME_META_CACHE_TTL_S:
            return cached[1], cached[2]
        seq = self._time_meta_seq
        draft_created: dict[str, int] = {}
        latest_touch: dict[str, tuple[int, str]] = {}

        def _bump_touch(cid: str, ts_ms: int, kind: str) -> None:
            if not cid or ts_ms <= 0:
                return
            prev = latest_touch.get(cid)
            if prev is None or ts_ms > prev[0]:
                latest_touch[cid] = (ts_ms, kind)

        try:
            async with self._db_lock:
                # 1) astro_card_ops: 仅取 confirmed / confirmed_by_recheck 且有效写操作
                async with self.db.execute(
                    """
                    SELECT card_id, kind, updated_at_ms
                    FROM astro_card_ops
                    WHERE card_id != ''
                      AND status IN ('confirmed', 'confirmed_by_recheck')
                      AND kind IN ('params', 'control', 'safe_close')
                    ORDER BY updated_at_ms DESC
                    LIMIT 2000
                    """
                ) as cursor:
                    op_rows = await cursor.fetchall()
                for row in op_rows:
                    _bump_touch(str(row["card_id"] or ""), int(row["updated_at_ms"] or 0), str(row["kind"] or "params"))

                # 2) astro_drafts: 仅取 confirmed 草案（CREATE_PAUSED -> created, UPDATE_PAUSED_EMPTY -> draft_updated）
                try:
                    async with self.db.execute(
                        """
                        SELECT expected_card_id, expected_action,
                               COALESCE(confirmed_at_ms, updated_at_ms) AS ts_ms
                        FROM astro_drafts
                        WHERE expected_card_id IS NOT NULL
                          AND expected_card_id != ''
                          AND status = 'confirmed'
                        ORDER BY ts_ms DESC
                        LIMIT 2000
                        """
                    ) as cursor:
                        draft_rows = await cursor.fetchall()
                    for row in draft_rows:
                        cid = str(row["expected_card_id"] or "")
                        action = str(row["expected_action"] or "")
                        ts_ms = int(row["ts_ms"] or 0)
                        if not cid or ts_ms <= 0:
                            continue
                        if action == "CREATE_PAUSED":
                            prev_c = draft_created.get(cid)
                            if prev_c is None or ts_ms < prev_c:
                                draft_created[cid] = ts_ms
                            _bump_touch(cid, ts_ms, "created")
                        elif action == "UPDATE_PAUSED_EMPTY":
                            _bump_touch(cid, ts_ms, "draft_updated")
                except aiosqlite.OperationalError:
                    # 兼容轻量单测库未建 astro_drafts 表
                    pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("astro card time meta query failed: %s", exc)
            if cached is not None:
                return cached[1], cached[2]

        for cid, entry in self._mobile_touches.items():
            if not isinstance(entry, tuple) or len(entry) < 2:
                continue
            m_ts, m_kind = int(entry[0] or 0), str(entry[1] or "")
            _bump_touch(cid, m_ts, m_kind)
            if len(entry) >= 3 and entry[2]:
                c_ms = int(entry[2])
                prev_c = draft_created.get(cid)
                if prev_c is None or c_ms < prev_c:
                    draft_created[cid] = c_ms

        if seq == self._time_meta_seq:
            self._last_draft_created_ro = dict(draft_created)
            self._time_meta_cache = (time.monotonic(), draft_created, latest_touch)
        return draft_created, latest_touch

    async def _lookup_attempt_created_ms(
        self,
        card_id: str,
        rk: str,
        first_seen_at_ms: int,
    ) -> int | None:
        """严格门禁认领 astro_card_attempts 建卡时间：仅用于 is_bootstrap=0、同路由唯一且 10 分钟窗口内的新卡。"""
        cached = self._attempt_created_cache.get(card_id)
        if cached is not None and cached[0] == rk:
            return cached[1]
        alert_svc = getattr(self.state, "astro_alert_service", None)
        attempts_repo = getattr(alert_svc, "attempts", None) or getattr(self.state, "astro_card_attempt_repo", None)
        if attempts_repo is None or not hasattr(attempts_repo, "get"):
            return None
        found_ms: int | None = None
        should_cache = True
        try:
            rec = await attempts_repo.get(rk)
            if rec is not None:
                if isinstance(rec, dict):
                    rec_state = str(rec.get("state") or "")
                    raw_ts = rec.get("created_at")
                else:
                    rec_state = str(getattr(rec, "state", "") or "")
                    raw_ts = getattr(rec, "created_at", None)
                if rec_state == "pending":
                    # 尚在创建中暂不写负缓存，等落定后下一拍认领
                    should_cache = False
                elif rec_state in ("created", "reconciled"):
                    if isinstance(raw_ts, datetime):
                        ts_dt = raw_ts.replace(tzinfo=UTC) if raw_ts.tzinfo is None else raw_ts.astimezone(UTC)
                        attempt_ms = int(ts_dt.timestamp() * 1000)
                    elif isinstance(raw_ts, str) and raw_ts.strip():
                        ts_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                        ts_dt = ts_dt.replace(tzinfo=UTC) if ts_dt.tzinfo is None else ts_dt.astimezone(UTC)
                        attempt_ms = int(ts_dt.timestamp() * 1000)
                    else:
                        attempt_ms = 0
                    if attempt_ms > 0 and abs(first_seen_at_ms - attempt_ms) <= self._ATTEMPT_MATCH_WINDOW_MS:
                        found_ms = attempt_ms
        except Exception:  # noqa: BLE001
            found_ms = None
            should_cache = False
        if should_cache:
            self._attempt_created_cache[card_id] = (rk, found_ms)
            self._attempt_created_cache.move_to_end(card_id)
            while len(self._attempt_created_cache) > 512:
                self._attempt_created_cache.popitem(last=False)
        return found_ms

    async def _attach_card_timestamps(
        self,
        pairs: list[dict[str, Any]],
        cards: list[WebAstroCard],
        now_ms: int,
    ) -> None:
        """为全量卡片填充 created_at_ms / last_touched_at_ms / last_touch_kind 与仅基于创建时间的单调包络。"""
        await self._sync_seen_times(pairs, now_ms)
        draft_created, latest_touch = await self._load_time_meta_cached()

        # 统计当前远端同归一化路由卡片数，防止删旧建新串台
        rk_by_idx: list[str] = []
        rk_counts: dict[str, int] = {}
        for pair in pairs:
            try:
                rk = self._normalized_pair_route_key(pair)
            except Exception:  # noqa: BLE001
                rk = ""
            rk_by_idx.append(rk)
            if rk:
                rk_counts[rk] = rk_counts.get(rk, 0) + 1

        for card in cards:
            cid = (card.id or "").strip()
            if not cid:
                continue
            pair_idx = card.upstream_order if card.upstream_order is not None else -1
            seen_entry = self._seen_times.get(cid)
            first_seen_ms = seen_entry[0] if seen_entry is not None else None
            is_bootstrap = seen_entry[1] if seen_entry is not None else 1

            created_ms = draft_created.get(cid)
            claimed_created = created_ms is not None
            if created_ms is None and is_bootstrap == 0 and first_seen_ms is not None:
                rk = rk_by_idx[pair_idx] if 0 <= pair_idx < len(rk_by_idx) else ""
                if rk and rk_counts.get(rk, 0) == 1:
                    attempt_ms = await self._lookup_attempt_created_ms(cid, rk, first_seen_ms)
                    if attempt_ms is not None:
                        created_ms = attempt_ms
                        claimed_created = True
                if created_ms is None:
                    created_ms = first_seen_ms

            touch = latest_touch.get(cid)
            last_touched_ms: int | None = touch[0] if touch is not None else None
            last_touch_kind: str | None = touch[1] if touch is not None else None

            if created_ms is not None and (last_touched_ms is None or created_ms > last_touched_ms):
                last_touched_ms = created_ms
                last_touch_kind = "created" if claimed_created else "seen"

            if last_touched_ms is None and is_bootstrap == 0 and first_seen_ms is not None:
                last_touched_ms = first_seen_ms
                last_touch_kind = "seen"

            card.created_at_ms = created_ms
            card.last_touched_at_ms = last_touched_ms
            card.last_touch_kind = last_touch_kind  # type: ignore[assignment]

        # 单调后缀包络仅作用于 created_at_ms（严禁混入 last_touched_at_ms 防 idx=4 改参污染 idx=0..3 老卡）
        # 仅在全量顺序投影时计算，避免持仓剪枝子集误算包络。
        if len(cards) == len(pairs):
            env_created = 0
            for idx in range(len(cards) - 1, -1, -1):
                c_ms = cards[idx].created_at_ms or 0
                if c_ms > env_created:
                    env_created = c_ms
                cards[idx].sort_created_key_ms = env_created if env_created > 0 else None

    @staticmethod
    def _pairs_cache_token(client: Any, pairs: Any) -> tuple[Any, ...]:
        cached_at = float(getattr(client, "_pairs_cached_at", 0.0) or 0.0)
        if isinstance(pairs, tuple):
            return ("ro", id(pairs), cached_at, len(pairs))
        sig = tuple(
            (
                p.get("id"),
                p.get("name"),
                p.get("type"),
                p.get("status"),
                p.get("disableOpen"),
                p.get("disableClose"),
                p.get("openPosition"),
                p.get("closePosition"),
                p.get("maxTradeUSDT"),
                p.get("leverage"),
                p.get("aPosition"),
                p.get("bPosition"),
                p.get("aEntryPrice"),
                p.get("bEntryPrice"),
                p.get("rateMultiply"),
                p.get("regressionValue"),
            )
            for p in pairs
            if isinstance(p, dict)
        )
        return ("mut", cached_at, len(pairs), sig)

    def _build_list_cache_key(
        self,
        *,
        pairs_token: tuple[Any, ...],
        astro_epoch: int,
        draft_epoch: int,
        state_norm: str,
        q_norm: str,
        ex_norm: str,
        type_norm: str,
        route_norm: str,
    ) -> tuple[Any, ...]:
        store = getattr(self.state, "snapshot_store", None)
        store_gen = int(getattr(store, "generation", 0) or 0)
        store_mver = int(getattr(store, "markets_version", 0) or 0)
        settings_repo = getattr(self.state, "settings_repo", None)
        risk_ep = (
            int(getattr(settings_repo, "risk_epoch", 0) or 0),
            self._risk_cache_seq,
        )
        return (
            pairs_token,
            store_gen,
            store_mver,
            risk_ep,
            self._switch_cache_seq,
            self._ops_cache_seq,
            self._time_meta_seq,
            astro_epoch,
            draft_epoch,
            state_norm,
            q_norm,
            ex_norm,
            type_norm,
            route_norm,
        )

    async def list_cards(
        self,
        *,
        q: str | None = None,
        exchange: str | None = None,
        state: str | None = None,
        pair_type: str | None = None,
        route: str | None = None,
        fresh: bool = False,
        session_hash: str | None = None,
    ) -> WebAstroCardsListResponse:
        resp, _, _ = await self.list_cards_with_versions(
            q=q,
            exchange=exchange,
            state=state,
            pair_type=pair_type,
            route=route,
            fresh=fresh,
            session_hash=session_hash,
        )
        return resp

    async def list_cards_http_response(
        self,
        *,
        q: str | None = None,
        exchange: str | None = None,
        state: str | None = None,
        pair_type: str | None = None,
        route: str | None = None,
        fresh: bool = False,
        session_hash: str | None = None,
        if_none_match: str | None = None,
    ) -> Response:
        _, _, _, raw_bytes, etag = await self._list_cards_bundle(
            q=q,
            exchange=exchange,
            state=state,
            pair_type=pair_type,
            route=route,
            fresh=fresh,
            session_hash=session_hash,
            need_serialized=True,
        )
        return build_json_or_304_response(
            raw_bytes,
            etag=etag,
            if_none_match=if_none_match,
            allow_etag=not fresh,
        )

    async def list_mobile_cards_http_response(
        self,
        *,
        q: str | None = None,
        exchange: str | None = None,
        state: str | None = None,
        pair_type: str | None = None,
        route: str | None = None,
        fresh: bool = False,
        session_hash: str | None = None,
        if_none_match: str | None = None,
    ) -> Response:
        _, _, _, raw_bytes, etag = await self._list_cards_bundle(
            q=q,
            exchange=exchange,
            state=state,
            pair_type=pair_type,
            route=route,
            fresh=fresh,
            session_hash=session_hash,
            need_serialized=False,
            need_mobile_serialized=True,
        )
        return build_json_or_304_response(
            raw_bytes,
            etag=etag,
            if_none_match=if_none_match,
            allow_etag=not fresh,
        )

    async def list_cards_with_versions(
        self,
        *,
        q: str | None = None,
        exchange: str | None = None,
        state: str | None = None,
        pair_type: str | None = None,
        route: str | None = None,
        fresh: bool = False,
        session_hash: str | None = None,
    ) -> tuple[WebAstroCardsListResponse, dict[str, str], dict[str, dict[str, float | None]]]:
        resp, versions, exact_conds, _, _ = await self._list_cards_bundle(
            q=q,
            exchange=exchange,
            state=state,
            pair_type=pair_type,
            route=route,
            fresh=fresh,
            session_hash=session_hash,
            need_serialized=False,
        )
        return resp, versions, exact_conds

    async def _list_cards_bundle(
        self,
        *,
        q: str | None = None,
        exchange: str | None = None,
        state: str | None = None,
        pair_type: str | None = None,
        route: str | None = None,
        fresh: bool = False,
        session_hash: str | None = None,
        need_serialized: bool = False,
        need_mobile_serialized: bool = False,
    ) -> tuple[WebAstroCardsListResponse, dict[str, str], dict[str, dict[str, float | None]], bytes, str]:
        """同源快照投影卡片列表并支持分桶 1.5s 快照缓存 + BBO/切频同步保活 + 双 bump 防脏回填。"""
        client = self._astro_client()
        if fresh:
            # 列表强制刷新同样施加会话限频与非 L0 令牌桶门禁，保护 L0 刹车预留通道不被耗尽。
            if not self._rate_limiter.admit(
                f"fresh_list:{session_hash or 'anon'}", limit=6, window_seconds=60.0
            ):
                raise HTTPException(429, "卡片列表强制刷新过于频繁，请稍后再试（上限 6 次/分钟）")
            if not self._sdk_bucket.acquire(1, is_l0=False):
                raise HTTPException(429, "Astro 接口配额繁忙，请稍后再试")

        astro_epoch_snap = current_astro_cards_epoch()
        draft_epoch_snap = current_astro_drafts_epoch()
        switch_seq_snap = self._switch_cache_seq
        ops_seq_snap = self._ops_cache_seq
        time_meta_seq_snap = self._time_meta_seq

        try:
            readonly_fn = getattr(client, "list_pairs_cached_readonly", None)
            if callable(readonly_fn):
                ro_kwargs: dict[str, Any] = {}
                if fresh and _accepts_kwarg(readonly_fn, "max_age_seconds"):
                    ro_kwargs["max_age_seconds"] = 0.0
                if not fresh and _accepts_kwarg(readonly_fn, "stale_while_revalidate_seconds"):
                    ro_kwargs["stale_while_revalidate_seconds"] = ASTRO_CARDS_LIST_SWR_SECONDS
                pairs = await readonly_fn(**ro_kwargs)
            elif fresh and _accepts_kwarg(client.list_pairs_cached, "max_age_seconds"):
                pairs = await client.list_pairs_cached(max_age_seconds=0.0)
            else:
                pairs = await client.list_pairs_cached()
        except AstroClientError:
            raise HTTPException(502, "获取 Astro 卡片列表失败（上游不可用或超时）") from None

        state_norm = (state or "").strip().lower()
        q_norm = (q or "").strip().lower()
        ex_norm = (exchange or "").strip().lower()
        type_norm = (pair_type or "").strip().upper()
        route_norm = (route or "").strip().lower()
        prune_holding_only = state_norm == "holding"

        ttl_ms = perf_astro_cards_ttl_ms()
        pairs_token = self._pairs_cache_token(client, pairs)
        cache_key = self._build_list_cache_key(
            pairs_token=pairs_token,
            astro_epoch=astro_epoch_snap,
            draft_epoch=draft_epoch_snap,
            state_norm=state_norm,
            q_norm=q_norm,
            ex_norm=ex_norm,
            type_norm=type_norm,
            route_norm=route_norm,
        )
        list_cache = self._ensure_list_cache()
        if not fresh and ttl_ms > 0:
            now_mono = time.monotonic()
            hit = list_cache.get(cache_key)
            if hit is not None and (now_mono - hit.created_mono) * 1000.0 < float(ttl_ms):
                list_cache.move_to_end(cache_key)
                # 保活铁律：缓存命中路径必须同步续期 BBO 白名单与（非 holding 子集时）1h/2h 切频置顶目标
                bbo_cards = list(hit.bbo_cards_ref)
                self._touch_live_bbo_sources(bbo_cards, replace=not hit.prune_holding_only)
                if not hit.prune_holding_only:
                    self._pin_interval_transition_targets(bbo_cards)
                if need_mobile_serialized:
                    m_bytes = hit.mobile_raw_json_bytes
                    m_etag = hit.mobile_etag
                    if m_bytes is None or m_etag is None:
                        m_bytes, m_etag = _serialize_mobile_cards_payload(
                            hit.response, hit.versions, hit.exact_conditions
                        )
                        # 仅当桶仍在缓存且写世代未推进时原位回填，防 _clear_list_cache() 后复活旧桶。
                        if (
                            len(m_bytes) <= LIST_CACHE_MAX_ITEM_BYTES
                            and list_cache.get(cache_key) is hit
                            and current_astro_cards_epoch() == astro_epoch_snap
                            and current_astro_drafts_epoch() == draft_epoch_snap
                        ):
                            list_cache[cache_key] = replace(
                                hit,
                                mobile_raw_json_bytes=m_bytes,
                                mobile_etag=m_etag,
                            )
                            list_cache.move_to_end(cache_key)
                    return (
                        hit.response,
                        dict(hit.versions),
                        dict(hit.exact_conditions),
                        m_bytes,
                        m_etag,
                    )
                return (
                    hit.response,
                    dict(hit.versions),
                    dict(hit.exact_conditions),
                    hit.raw_json_bytes,
                    hit.etag,
                )

        cache_age_ms = compute_pairs_cache_age_ms(client)
        now = datetime.now(UTC)
        risk_settings = await self._load_risk_settings_for_list()
        stale_after = float(getattr(risk_settings, "stale_after_seconds", 120.0) or 120.0)
        lookup = build_market_lookup_from_state(
            self.state,
            risk_settings,
            now=now,
            stale_after=stale_after,
        )
        est_mmr = float(self._settings().web_astro_est_mmr_pct)
        unresolved = await self._unresolved_ops_by_card(use_cache=True)
        pf_mem, trading_schedule, fee_settings, liq_risk_monitor, iv_tracker, symbol_index = self._projection_deps()

        total_count = len(pairs)

        versions_all: dict[str, str] = {}
        exact_all: dict[str, dict[str, float | None]] = {}
        cards: list[WebAstroCard] = []
        for idx, pair in enumerate(pairs):
            if prune_holding_only and not pair_holding_and_imbalance(pair)[0]:
                continue
            raw_id = pair.get("id")
            card_id_str = str(raw_id) if raw_id is not None and str(raw_id).strip() else ""
            if card_id_str:
                versions_all[card_id_str] = card_params_version(pair)
                exact_all[card_id_str] = {
                    "open_condition_pct": mobile_condition(pair, "openPosition"),
                    "close_condition_pct": mobile_condition(pair, "closePosition"),
                }
            projected = project_web_astro_card(
                pair,
                lookup,
                now=now,
                stale_after=stale_after,
                est_mmr_pct=est_mmr,
                cache_age_ms=cache_age_ms,
                unresolved_op_id=unresolved.get(str(raw_id or "")),
                upstream_order=idx,
                premium_funding_memory=pf_mem,
                trading_schedule=trading_schedule,
                fee_settings=fee_settings,
                liq_risk_monitor=liq_risk_monitor,
                interval_transition_tracker=iv_tracker,
                symbol_index=symbol_index,
            )
            # 列表响应剥离 220 卡重复静态免责文案，由前端常量兜底；单卡详情接口保持原值。
            projected.risk.liq_note = ""
            projected.risk.adl_proxy_note = ""
            cards.append(self._attach_open_gate(pair, projected))
        # O(1) 纯内存挂保镖轻量胶囊（零 I/O）
        guardian = getattr(self.state, "position_guardian", None)
        if guardian is not None:
            get_badge = guardian.get_badge
            for card in cards:
                if card.id:
                    card.guardian = get_badge(card.id)
        await self._attach_card_timestamps(pairs, cards, int(now.timestamp() * 1000))
        # 持仓子集轮询绝不能驱逐其他活跃卡片的 BBO/HL pin 与 1h/2h 切频置顶席位。
        self._touch_live_bbo_sources(cards, replace=not prune_holding_only)
        if not prune_holding_only:
            self._pin_interval_transition_targets(cards)

        filtered: list[WebAstroCard] = []
        for card in cards:
            if q_norm:
                haystack = " ".join(
                    part
                    for part in (
                        card.name,
                        card.id or "",
                        card.symbol_a or "",
                        card.symbol_b or "",
                        card.raw_symbol_a or "",
                        card.raw_symbol_b or "",
                        card.buy_ex,
                        card.sell_ex,
                        card.venue_a,
                        card.venue_b,
                    )
                    if part
                ).lower()
                if q_norm not in haystack:
                    continue
            if ex_norm:
                ex_set = {
                    card.buy_ex.lower(),
                    card.sell_ex.lower(),
                    card.buy_ex.lower().removeprefix("gc-"),
                    card.sell_ex.lower().removeprefix("gc-"),
                    card.venue_a.lower(),
                    card.venue_b.lower(),
                }
                if ex_norm not in ex_set:
                    continue
            if state_norm and state_norm != "all":
                if state_norm == "holding" and not card.holding:
                    continue
                elif state_norm == "live_open" and not (card.status and not card.disable_open):
                    continue
                elif state_norm == "open_disabled" and not (card.status and card.disable_open):
                    continue
                elif state_norm == "risk_imbalance" and not (
                    card.leg_imbalance or card.risk.liq_level in ("danger", "breached")
                ):
                    continue
                elif state_norm == "unresolved" and not card.has_unresolved_op:
                    continue
                elif state_norm == "gate_issue" and not (
                    card.open_gate is not None
                    and card.open_gate.overall_state in ("blocked", "warning")
                ):
                    continue
                elif state_norm in ("running", "paused", "close_disabled") and card.state != state_norm:
                    continue
            if type_norm and type_norm != "ALL" and card.type.upper() != type_norm:
                continue
            if route_norm in ("gc", "native") and card.route_variant != route_norm:
                continue
            filtered.append(card)

        filtered_versions = {
            card.id: versions_all[card.id]
            for card in filtered
            if card.id and card.id in versions_all
        }
        filtered_exact = {
            card.id: exact_all[card.id]
            for card in filtered
            if card.id and card.id in exact_all
        }
        gate_monitor = getattr(self.state, "astro_card_gate_monitor", None)
        gate_monitor_status = (
            gate_monitor.get_monitor_status()
            if (gate_monitor is not None and callable(getattr(gate_monitor, "get_monitor_status", None)))
            else None
        )
        # 默认严格保留 Astro 上游原生顺位（最新新增在前），不再按卡名字母排序打乱新增顺序
        resp_model = WebAstroCardsListResponse(
            cards=filtered,
            total_count=total_count,
            filtered_count=len(filtered),
            fetched_at_ms=int(now.timestamp() * 1000),
            cache_age_ms=cache_age_ms,
            switch=await self.switch_status(use_cache=True),
            unknown_card_ids=sorted(unresolved.keys()),
            gate_monitor_status=gate_monitor_status,
        )

        can_cache = (
            ttl_ms > 0
            and current_astro_cards_epoch() == astro_epoch_snap
            and current_astro_drafts_epoch() == draft_epoch_snap
            and self._switch_cache_seq == switch_seq_snap
            and self._ops_cache_seq == ops_seq_snap
        )
        raw_bytes = b""
        etag = ""
        if need_serialized or can_cache:
            # Rust pydantic-core 直出 JSON bytes，严禁 model_dump() + orjson.dumps() 双重分配
            raw_bytes = resp_model.model_dump_json().encode("utf-8")
            etag = compute_weak_etag(raw_bytes)
        mobile_raw_bytes: bytes | None = None
        mobile_etag: str | None = None
        if need_mobile_serialized:
            mobile_raw_bytes, mobile_etag = _serialize_mobile_cards_payload(
                resp_model, filtered_versions, filtered_exact
            )
        if (
            can_cache
            and len(raw_bytes) <= LIST_CACHE_MAX_ITEM_BYTES
            and current_astro_cards_epoch() == astro_epoch_snap
            and current_astro_drafts_epoch() == draft_epoch_snap
        ):
            # 若 _attach_card_timestamps 首次引导更新了 _time_meta_seq，按最新代次计算存储键
            final_key = (
                cache_key
                if self._time_meta_seq == time_meta_seq_snap
                else self._build_list_cache_key(
                    pairs_token=pairs_token,
                    astro_epoch=astro_epoch_snap,
                    draft_epoch=draft_epoch_snap,
                    state_norm=state_norm,
                    q_norm=q_norm,
                    ex_norm=ex_norm,
                    type_norm=type_norm,
                    route_norm=route_norm,
                )
            )
            cache_mobile_bytes = (
                mobile_raw_bytes
                if mobile_raw_bytes is not None and len(mobile_raw_bytes) <= LIST_CACHE_MAX_ITEM_BYTES
                else None
            )
            cache_mobile_etag = mobile_etag if cache_mobile_bytes is not None else None
            list_cache[final_key] = _CachedCardsListBucket(
                created_mono=time.monotonic(),
                response=resp_model,
                versions=dict(filtered_versions),
                exact_conditions=dict(filtered_exact),
                bbo_cards_ref=tuple(cards),
                prune_holding_only=prune_holding_only,
                raw_json_bytes=raw_bytes,
                etag=etag,
                mobile_raw_json_bytes=cache_mobile_bytes,
                mobile_etag=cache_mobile_etag,
            )
            list_cache.move_to_end(final_key)
            while len(list_cache) > LIST_CACHE_MAX_BUCKETS:
                list_cache.popitem(last=False)

        if need_mobile_serialized:
            assert mobile_raw_bytes is not None and mobile_etag is not None
            return resp_model, filtered_versions, filtered_exact, mobile_raw_bytes, mobile_etag
        return resp_model, filtered_versions, filtered_exact, raw_bytes, etag

    async def get_card(
        self,
        card_id: str,
        *,
        fresh: bool = False,
        session_hash: str,
    ) -> WebAstroCardDetailResponse:
        resp, _, _ = await self.get_card_with_version(card_id, fresh=fresh, session_hash=session_hash)
        return resp

    async def get_card_with_version(
        self,
        card_id: str,
        *,
        fresh: bool = False,
        session_hash: str,
    ) -> tuple[WebAstroCardDetailResponse, str, dict[str, float | None]]:
        """同源快照投影单张卡片并计算 params_version 与未截断条件值，兼容 fresh=True（list_pairs 不回填缓存）。"""
        client = self._astro_client()
        if fresh:
            if not self._rate_limiter.admit(f"fresh:{session_hash}", limit=6, window_seconds=60.0):
                raise HTTPException(429, "单卡强制刷新过于频繁，请稍后再试（上限 6 次/分钟）")
            if not self._sdk_bucket.acquire(1, is_l0=False):
                raise HTTPException(429, "Astro 接口配额繁忙，请稍后再试")
            try:
                pairs = await client.list_pairs()
            except AstroClientError:
                raise HTTPException(502, "获取 Astro 最新卡片数据失败") from None
            cache_age_ms = 0
        else:
            try:
                pairs = await client.list_pairs_cached()
            except AstroClientError:
                raise HTTPException(502, "获取 Astro 卡片缓存失败") from None
            cache_age_ms = compute_pairs_cache_age_ms(client)

        pair = self._match_pair_strict(pairs, card_id)
        params_ver = card_params_version(pair)
        exact_cond = {
            "open_condition_pct": mobile_condition(pair, "openPosition"),
            "close_condition_pct": mobile_condition(pair, "closePosition"),
        }
        unresolved_id = await self._unresolved_op_for_card(card_id)
        card = await self._project_single(pair, cache_age_ms=cache_age_ms, unresolved_op_id=unresolved_id)
        self._touch_live_bbo_sources([card], replace=False)
        self._pin_interval_transition_targets([card])
        return (
            WebAstroCardDetailResponse(
                card=card,
                fetched_at_ms=int(time.time() * 1000),
                fresh=fresh,
                switch=await self.switch_status(),
            ),
            params_ver,
            exact_cond,
        )

    @staticmethod
    def _match_pair_strict(pairs: list[dict[str, Any]], card_id: str) -> dict[str, Any]:
        matches = [p for p in pairs if p.get("id") == card_id]
        if not matches:
            raise HTTPException(404, "未找到对应的 Astro 卡片")
        if len(matches) != 1:
            raise WebAstroConflictError(
                409,
                "DUPLICATE_CARD_ID",
                "Astro 返回重复卡片 ID，已中止以防误改",
            )
        name = matches[0].get("name")
        if not isinstance(name, str) or not name.strip():
            raise WebAstroConflictError(
                409,
                "INVALID_CARD_NAME",
                "卡片名称异常为空，已中止写入",
            )
        return matches[0]

    def _sign_preview_token(self, payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        sig = hmac.new(self._hmac_secret, raw, hashlib.sha256).hexdigest()
        return f"{raw.hex()}.{sig}"

    def _verify_preview_token(self, token: str | None) -> dict[str, Any]:
        if not token or "." not in token:
            raise HTTPException(400, "缺少或无效的预览凭证（preview_token），请先重新预览")
        body_hex, sig = token.rsplit(".", 1)
        try:
            raw = bytes.fromhex(body_hex)
        except ValueError:
            raise HTTPException(400, "预览凭证格式无效，请重新预览") from None
        expected = hmac.new(self._hmac_secret, raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise HTTPException(400, "预览凭证签名无效或服务已重启，请重新预览")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(400, "预览凭证损坏，请重新预览") from None
        if not isinstance(data, dict):
            raise HTTPException(400, "预览凭证结构异常，请重新预览")
        return data

    @staticmethod
    def _escalate_spot_exit_risk(eval_res: RiskEvaluation, reason: str) -> RiskEvaluation:
        flags = tuple(sorted({*eval_res.risk_flag_codes, "SPOT_EXIT_PRICE_LIMIT_BLOCKED"}))
        reasons = (reason, *(r for r in eval_res.risk_reasons if r != reason))
        bullet = f"⛔ {reason}"
        bullets = (bullet, *(b for b in eval_res.summary_bullets if b != bullet))
        return replace(
            eval_res,
            risk_level="L3",
            risk_flag_codes=flags,
            risk_reasons=reasons,
            summary_bullets=bullets,
            requires_ack=True,
            requires_card_name=True,
        )

    async def _check_spot_exit_gate_for_live_open(
        self,
        pair: dict[str, Any],
        updated: dict[str, Any],
        card: WebAstroCard,
    ) -> tuple[bool, str]:
        """事中最后防线：当 SF/FS/SS 卡片切向允许实盘开仓时，走 5s LRU open_gate 复核现货平仓退路。"""
        pair_type = str(updated.get("type") or pair.get("type") or card.type or "").strip().upper()
        if pair_type not in {"SF", "FS", "SS"}:
            return False, ""
        will_live_switches = bool(updated.get("status")) and not bool(updated.get("disableOpen"))
        if not will_live_switches:
            return False, ""
        entering_live = (
            ((not is_live_openable(pair)) and is_live_openable(updated))
            or ((not is_live_switches_open(pair)) and is_live_switches_open(updated))
        )
        if not entering_live:
            return False, ""

        open_gate = getattr(self.state, "exchange_open_gate", None)
        if open_gate is None:
            return False, ""

        snapshot_store = getattr(self.state, "snapshot_store", None)
        if snapshot_store is not None:
            get_all_fn = getattr(snapshot_store, "get_all_markets", None)
            all_markets = get_all_fn() if callable(get_all_fn) else snapshot_store.get_markets()
        else:
            all_markets = []

        def _match_spot_market(ex_norm: str, raw_sym: str | None, sym_hint: str | None) -> MarketSnapshot | None:
            raw_u = (raw_sym or "").strip().upper()
            if ex_norm == "okx" and raw_u:
                raw_u = _normalize_okx_spot_inst_id(raw_u)
            sym_u = (sym_hint or "").strip().upper()
            if sym_u and not sym_u.endswith("USDT"):
                sym_u = f"{sym_u}USDT"
            fallback: MarketSnapshot | None = None
            for m in all_markets:
                if m.market_type != MarketType.SPOT or m.exchange.lower() != ex_norm:
                    continue
                m_raw_u = m.raw_symbol.upper()
                if ex_norm == "okx":
                    m_raw_u = _normalize_okx_spot_inst_id(m_raw_u)
                if raw_u and m_raw_u == raw_u:
                    return m
                if sym_u and m.symbol.upper() == sym_u:
                    fallback = m
            return fallback

        legs_to_check: list[tuple[str, str | None, str | None, str]] = []
        if pair_type in {"SF", "SS"}:
            legs_to_check.append(
                (
                    _normalize_leverage_exchange(card.venue_a or card.buy_ex or str(pair.get("buyEx") or "")),
                    card.raw_symbol_a,
                    card.symbol_a or card.name,
                    "sell",
                )
            )
        if pair_type in {"FS", "SS"}:
            legs_to_check.append(
                (
                    _normalize_leverage_exchange(card.venue_b or card.sell_ex or str(pair.get("sellEx") or "")),
                    card.raw_symbol_b,
                    card.symbol_b or card.name,
                    "buy",
                )
            )

        blocked_reasons: list[str] = []
        for ex_norm, raw_hint, sym_hint, close_side in legs_to_check:
            if not ex_norm:
                continue
            mkt = _match_spot_market(ex_norm, raw_hint, sym_hint)
            raw_sym = (mkt.raw_symbol if mkt is not None else None) or raw_hint
            if not raw_sym and sym_hint:
                base = sym_hint.strip().upper().split("-", 1)[0].removesuffix("USDT")
                if base:
                    raw_sym = f"{base}-USDT" if ex_norm == "okx" else f"{base}USDT"
            if ex_norm == "okx" and raw_sym:
                raw_sym = _normalize_okx_spot_inst_id(raw_sym)
            if not raw_sym:
                continue
            probe = None
            try:
                probe = await open_gate.probe_leg_live(
                    ex_norm,
                    MarketType.SPOT,
                    raw_sym,
                    timeout_seconds=1.2,
                )
            except Exception:  # noqa: BLE001 - 探针失败降级至静态规则或 fail-open
                probe = None
            ref_px = (mkt.bid if close_side == "sell" else mkt.ask) if mkt is not None else None
            mult = _effective_live_probe_multiplier(
                mkt.symbol_alias_price_multiplier if mkt is not None else 1.0,
                mkt,
            )
            verdict = open_gate.evaluate_close_leg(
                exchange=ex_norm,
                market_type=MarketType.SPOT,
                raw_symbol=raw_sym,
                close_side=close_side,  # type: ignore[arg-type]
                reference_price=ref_px,
                index_price=mkt.index_price if mkt is not None else None,
                spot_mid_price=_spot_mid_price_from_market(mkt, ref_px),
                live_probe=probe,
                price_multiplier=mult,
            )
            if verdict.state == "blocked":
                blocked_reasons.append(
                    f"现货平仓退路受限（{verdict.exchange} {verdict.raw_symbol} {verdict.title}：{verdict.detail}）"
                )
            elif verdict.authoritative and verdict.limit_price is not None and ref_px is None:
                # 实盘启卡最后防线禁止无参考报价假绿灯：拿到权威限价但缺失本地现货盘口时必须升级 L3 强确认
                blocked_reasons.append(
                    f"现货平仓限价核验缺失盘口参考价（{verdict.exchange} {verdict.raw_symbol} "
                    f"限价 {verdict.limit_price:g}），无法确认未触发限价保护，请待行情就绪或人工核实后再开启"
                )

        if blocked_reasons:
            return True, "；".join(blocked_reasons)
        return False, ""

    async def _check_spot_exit_gate_for_safe_close(
        self,
        pair: dict[str, Any],
        card: WebAstroCard,
    ) -> tuple[bool, str]:
        """一键安全平仓专用 SF/FS/SS 现货退路限价墙核查（preview 与锁内 commit 双执行）。

        - 权威 blocked -> 直接抛 409 SPOT_EXIT_BLOCKED 硬拒绝（严禁制造单腿裸敞口）；
        - 探针超时/未知/缺参考价 -> 返回 (True, reason) 供上层升级 L3 强确认。
        """
        pair_type = str(pair.get("type") or card.type or "").strip().upper()
        if pair_type not in {"SF", "FS", "SS"}:
            return False, ""

        open_gate = getattr(self.state, "exchange_open_gate", None)
        if open_gate is None:
            return True, "现货退路限价墙服务未就绪，无法确认退路畅通，请人工核实"

        snapshot_store = getattr(self.state, "snapshot_store", None)
        if snapshot_store is not None:
            get_all_fn = getattr(snapshot_store, "get_all_markets", None)
            all_markets = get_all_fn() if callable(get_all_fn) else snapshot_store.get_markets()
        else:
            all_markets = []

        def _match_spot_market(ex_norm: str, raw_sym: str | None, sym_hint: str | None) -> MarketSnapshot | None:
            raw_u = (raw_sym or "").strip().upper()
            if ex_norm == "okx" and raw_u:
                raw_u = _normalize_okx_spot_inst_id(raw_u)
            sym_u = (sym_hint or "").strip().upper()
            if sym_u and not sym_u.endswith("USDT"):
                sym_u = f"{sym_u}USDT"
            fallback: MarketSnapshot | None = None
            for m in all_markets:
                if m.market_type != MarketType.SPOT or m.exchange.lower() != ex_norm:
                    continue
                m_raw_u = m.raw_symbol.upper()
                if ex_norm == "okx":
                    m_raw_u = _normalize_okx_spot_inst_id(m_raw_u)
                if raw_u and m_raw_u == raw_u:
                    return m
                if sym_u and m.symbol.upper() == sym_u:
                    fallback = m
            return fallback

        legs_to_check: list[tuple[str, str | None, str | None, str]] = []
        if pair_type in {"SF", "SS"}:
            legs_to_check.append(
                (
                    _normalize_leverage_exchange(card.venue_a or card.buy_ex or str(pair.get("buyEx") or "")),
                    card.raw_symbol_a,
                    card.symbol_a or card.name,
                    "sell",
                )
            )
        if pair_type in {"FS", "SS"}:
            legs_to_check.append(
                (
                    _normalize_leverage_exchange(card.venue_b or card.sell_ex or str(pair.get("sellEx") or "")),
                    card.raw_symbol_b,
                    card.symbol_b or card.name,
                    "buy",
                )
            )

        unknown_reasons: list[str] = []
        for ex_norm, raw_hint, sym_hint, close_side in legs_to_check:
            if not ex_norm:
                continue
            mkt = _match_spot_market(ex_norm, raw_hint, sym_hint)
            raw_sym = (mkt.raw_symbol if mkt is not None else None) or raw_hint
            if not raw_sym and sym_hint:
                base = sym_hint.strip().upper().split("-", 1)[0].removesuffix("USDT")
                if base:
                    raw_sym = f"{base}-USDT" if ex_norm == "okx" else f"{base}USDT"
            if ex_norm == "okx" and raw_sym:
                raw_sym = _normalize_okx_spot_inst_id(raw_sym)
            if not raw_sym:
                unknown_reasons.append(f"{ex_norm} 无法识别现货交易对，退路探针未知")
                continue

            probe = None
            probe_failed = False
            try:
                probe = await open_gate.probe_leg_live(
                    ex_norm,
                    MarketType.SPOT,
                    raw_sym,
                    timeout_seconds=1.2,
                )
            except Exception:  # noqa: BLE001
                probe = None
                probe_failed = True

            ref_px = (mkt.bid if close_side == "sell" else mkt.ask) if mkt is not None else None
            mult = _effective_live_probe_multiplier(
                mkt.symbol_alias_price_multiplier if mkt is not None else 1.0,
                mkt,
            )
            verdict = open_gate.evaluate_close_leg(
                exchange=ex_norm,
                market_type=MarketType.SPOT,
                raw_symbol=raw_sym,
                close_side=close_side,  # type: ignore[arg-type]
                reference_price=ref_px,
                index_price=mkt.index_price if mkt is not None else None,
                spot_mid_price=_spot_mid_price_from_market(mkt, ref_px),
                live_probe=probe,
                price_multiplier=mult,
            )
            if verdict.state == "blocked":
                raise WebAstroConflictError(
                    409,
                    "SPOT_EXIT_BLOCKED",
                    f"现货平仓退路受限（{verdict.exchange} {verdict.raw_symbol} {verdict.title}：{verdict.detail}），已硬拒绝一键安全平仓以防制造单腿裸敞口",
                    card=card,
                )
            if probe_failed or verdict.state == "unknown" or (
                ex_norm in {"bybit", "okx"} and probe is None and not verdict.authoritative
            ):
                unknown_reasons.append(
                    f"{ex_norm} {raw_sym} 现货退路限价探针超时或未知，需 L3 强确认后方可继续"
                )
            elif verdict.authoritative and verdict.limit_price is not None and ref_px is None:
                unknown_reasons.append(
                    f"{verdict.exchange} {verdict.raw_symbol} 缺失本地现货盘口参考价（限价 {verdict.limit_price:g}），需 L3 强确认"
                )

        if unknown_reasons:
            return True, "；".join(unknown_reasons)
        return False, ""

    async def preview(
        self,
        card_id: str,
        req: WebAstroCardPreviewRequest,
        *,
        session_hash: str,
    ) -> WebAstroCardPreviewResponse:
        """无副作用预览：仅走 list_pairs_cached（0 次无缓存 SDK 调用），签发带服务端冷却时间戳的 preview_token。"""
        if req.kind == "delete":
            return await self._preview_delete(card_id, session_hash=session_hash)
        if req.kind == "safe_close":
            return await self._preview_safe_close(card_id, req, session_hash=session_hash)
        client = self._astro_client()
        try:
            pairs = await client.list_pairs_cached()
        except AstroClientError:
            raise HTTPException(502, "获取 Astro 卡片缓存失败，无法生成预览") from None
        pair = self._match_pair_strict(pairs, card_id)
        cache_age_ms = compute_pairs_cache_age_ms(client)
        unresolved_id = await self._unresolved_op_for_card(card_id)
        card = await self._project_single(pair, cache_age_ms=cache_age_ms, unresolved_op_id=unresolved_id)
        settings = self._settings()

        updated, diff, warnings = prepare_web_mutation(
            pair,
            req.kind,
            toggle=req.toggle,
            changes=req.changes,
            max_leverage=int(settings.effective_web_astro_max_leverage),
        )
        eval_res = evaluate_web_risk(
            pair,
            updated,
            card,
            req.kind,
            diff,
            toggle=req.toggle,
            large_cap_usdt=float(settings.web_astro_large_cap_usdt),
            allow_enable_live=bool(settings.web_astro_allow_enable_live),
        )
        if diff:
            spot_blocked, spot_reason = await self._check_spot_exit_gate_for_live_open(pair, updated, card)
            if spot_blocked:
                eval_res = self._escalate_spot_exit_risk(eval_res, spot_reason)
                if spot_reason not in warnings:
                    warnings = [spot_reason, *warnings]

        token: str | None = None
        issued_ms: int | None = None
        expires_ms: int | None = None
        if diff:
            now_s = time.time()
            issued_ms = int(now_s * 1000)
            expires_ms = int((now_s + PREVIEW_TOKEN_TTL_SECONDS) * 1000)
            holding, leg_imbalance, _ = pair_holding_and_imbalance(pair)
            token_payload = {
                "card_id": card_id,
                "kind": req.kind,
                "fp": config_fingerprint(pair),
                "holding": holding,
                "leg_imbalance": leg_imbalance,
                "risk_level": eval_res.risk_level,
                "risk_flag_codes": list(eval_res.risk_flag_codes),
                "diff_hash": compute_diff_hash(req.kind, req.toggle, req.changes),
                "issued_at": round(now_s, 3),
                "cooldown": eval_res.cooldown_seconds,
                "session": hashlib.sha256(session_hash.encode("utf-8")).hexdigest()[:16],
            }
            token = self._sign_preview_token(token_payload)

        return WebAstroCardPreviewResponse(
            card_id=card_id,
            card_name=str(pair["name"]),
            kind=req.kind,
            changed=bool(diff),
            diff=diff,
            warnings=warnings,
            risk_level=eval_res.risk_level,
            risk_flag_codes=list(eval_res.risk_flag_codes),
            risk_reasons=list(eval_res.risk_reasons),
            summary_bullets=list(eval_res.summary_bullets),
            immediate_exec_warning=eval_res.immediate_exec_warning,
            cooldown_seconds=eval_res.cooldown_seconds,
            requires_ack=eval_res.requires_ack,
            requires_card_name=eval_res.requires_card_name,
            requires_immediate_exec_ack=eval_res.requires_immediate_exec_ack,
            allow_enable_live_blocked=eval_res.allow_enable_live_blocked,
            is_l0_brake=eval_res.is_l0_brake,
            preview_token=token,
            token_issued_at_ms=issued_ms,
            token_expires_at_ms=expires_ms,
            card=card,
        )

    def _pair_lock_keys(self, pair: dict[str, Any]) -> tuple[str, ...]:
        name = str(pair.get("name") or "")
        eq_bases = build_equivalent_bases(name)
        return lock_keys_for_pair(pair, equivalent_bases=eq_bases)

    def _has_inflight_draft(self, card_id: str, pair: dict[str, Any]) -> bool:
        store = getattr(self.state, "astro_draft_store", None)
        items = getattr(store, "_items", None)
        if not isinstance(items, dict):
            return False
        target_route = route_key(pair)
        for rec in items.values():
            if getattr(rec, "status", None) not in ("submitting", "unknown"):
                continue
            if getattr(rec, "expected_card_id", None) == card_id:
                return True
            auth_pair = getattr(rec, "authoritative_pair", None)
            rec_route = route_key(auth_pair) if isinstance(auth_pair, dict) else getattr(rec, "route_key", None)
            if rec_route and rec_route == target_route:
                return True
        return False

    def _check_draft_conflict_for_delete(
        self,
        card_id: str,
        pair: dict[str, Any],
        now_ms: int | None = None,
        *,
        action_label: str = "删卡",
    ) -> tuple[str, str] | None:
        """删卡/安全平仓共用草案账本冲突核查（拦截保护态/在途引用/跨型等价路由与未过期 pending）。"""
        store = getattr(self.state, "astro_draft_store", None)
        items = getattr(store, "_items", None)
        if store is None or not isinstance(items, dict):
            raise HTTPException(503, f"建卡草案账本不可用，已拒绝{action_label}")
        ts = int(time.time() * 1000) if now_ms is None else now_ms
        target_route = route_key(pair)
        eq_bases = build_equivalent_bases(str(pair.get("name") or ""))
        pending_conflict: tuple[str, str] | None = None

        for rec in list(items.values()):
            auth_pair = getattr(rec, "authoritative_pair", None)
            rec_card_id = getattr(rec, "expected_card_id", None)
            rec_route = route_key(auth_pair) if isinstance(auth_pair, dict) else getattr(rec, "route_key", None)
            rec_status = getattr(rec, "status", None)
            in_flight_refs = int(getattr(rec, "in_flight_refs", 0) or 0)
            is_protected = (
                bool(getattr(rec, "is_protected", False))
                or in_flight_refs > 0
                or rec_status in ("submitting", "unknown")
            )

            eq_all = eq_bases
            if isinstance(auth_pair, dict):
                eq_all = eq_bases | build_equivalent_bases(str(auth_pair.get("name") or ""))

            same_exact = (rec_card_id == card_id) or bool(rec_route and rec_route == target_route)
            same_logical = isinstance(auth_pair, dict) and _same_logical_route(pair, auth_pair, eq_all)

            if is_protected and (same_exact or same_logical):
                return (
                    "DRAFT_IN_FLIGHT",
                    "同路由存在提交中、在途引用或结果未明的建卡草案，禁止删卡",
                )

            if rec_status == "pending":
                is_expired_fn = getattr(rec, "is_expired", None)
                if callable(is_expired_fn):
                    expired = bool(is_expired_fn(ts))
                else:
                    exp_ms = getattr(rec, "expires_at_ms", None)
                    expired = exp_ms is not None and int(exp_ms) <= ts
                if not expired and same_exact:
                    pending_conflict = (
                        "DRAFT_PENDING_TARGET",
                        "同路由存在未过期的待确认建卡草案，请等待草案过期或完成后再删卡",
                    )

        return pending_conflict

    async def _has_unresolved_attempt(self, pair: dict[str, Any]) -> bool:
        """检查 astro_card_attempts 是否存在同路由/等价路由未决尝试（账本缺失或异常严格 Fail-Closed 503）。"""
        alert_svc = getattr(self.state, "astro_alert_service", None)
        attempts = getattr(alert_svc, "attempts", None)
        if alert_svc is None or attempts is None:
            raise HTTPException(503, "建卡尝试账本不可用，已拒绝删卡")

        target_rk = route_key(pair)
        eq_bases = build_equivalent_bases(str(pair.get("name") or ""))
        try:
            exact = await attempts.get(target_rk)
            if exact and exact.get("state") in ("pending", "unknown"):
                return True
            for st in ("pending", "unknown"):
                rows = await attempts.list_attempts(limit=50, state=st)
                for row in rows:
                    if row.get("route_key") == target_rk:
                        return True
                    raw_req = row.get("request_json")
                    if not isinstance(raw_req, str) or not raw_req.strip():
                        continue
                    try:
                        planned = json.loads(raw_req)
                    except ValueError:
                        continue
                    if isinstance(planned, dict):
                        eq_all = eq_bases | build_equivalent_bases(str(planned.get("name") or ""))
                        if _same_logical_route(pair, planned, eq_all):
                            return True
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "建卡尝试账本不可用，已拒绝删卡") from None
        return False

    @staticmethod
    def _build_delete_diff_item(pair: dict[str, Any], card_id: str) -> WebAstroDiffItem:
        pair_type = str(pair.get("type") or "FF")
        buy_ex = str(pair.get("buyEx") or "")
        sell_ex = str(pair.get("sellEx") or "")
        return WebAstroDiffItem(
            field="card_lifecycle",
            astro_key="id",
            label="卡片生命周期",
            before=f"已暂停 · 空仓（{pair_type} · {buy_ex}→{sell_ex}）",
            after="永久删除（不可逆）",
            raw_before=card_id,
            raw_after="__DELETED__",
            direction="delete",
        )

    async def _preview_delete(
        self,
        card_id: str,
        *,
        session_hash: str,
    ) -> WebAstroCardPreviewResponse:
        """L3 安全删卡无副作用预览：校验物理可删资格与三账本，按 5 行开关矩阵签发或阻断 token。"""
        client = self._astro_client()
        try:
            pairs = await client.list_pairs_cached()
        except AstroClientError:
            raise HTTPException(502, "获取 Astro 卡片缓存失败，无法生成删卡预览") from None
        pair = self._match_pair_strict(pairs, card_id)
        cache_age_ms = compute_pairs_cache_age_ms(client)
        unresolved_id = await self._unresolved_op_for_card(card_id)
        card = await self._project_single(pair, cache_age_ms=cache_age_ms, unresolved_op_id=unresolved_id)

        eligible, code, reason = check_delete_eligibility(pair)
        if not eligible:
            raise WebAstroConflictError(409, code, reason, card=card)

        if unresolved_id is not None:
            raise WebAstroConflictError(
                409,
                "WRITE_OUTCOME_UNKNOWN",
                "该卡片存在未决写操作（unknown），禁止删卡，请先点击「同步对账」核实",
                card=card,
                op_id=unresolved_id,
            )

        draft_conflict = self._check_draft_conflict_for_delete(card_id, pair)
        if draft_conflict is not None:
            raise WebAstroConflictError(409, draft_conflict[0], draft_conflict[1], card=card)

        if await self._has_unresolved_attempt(pair):
            raise WebAstroConflictError(
                409,
                "ATTEMPT_UNRESOLVED",
                "同路由存在未决建卡尝试（pending/unknown），请核实后再执行删卡",
                card=card,
            )

        sw = await self.switch_status()
        card_name = str(pair["name"]).strip()
        diff = [self._build_delete_diff_item(pair, card_id)]
        warnings = collect_delete_warnings(pair)
        risk_reasons: list[str] = ["永久删除 Astro 卡片属于 L3 不可逆操作，提交前将再次锁内无缓存复核空仓与暂停态"]
        summary_bullets = [
            f"永久删除卡片「{card_name}」（ID: {card_id}），删除后不可自动恢复",
            "若后续重建同名卡片，Astro 新建路径将触发 astro-core 重载",
            "提交前锁内将无缓存重查 Astro 核验空仓与暂停态",
        ]

        can_issue_token = sw.allow_delete_card and sw.single_worker_ok and (sw.effective or sw.dry_run_only)
        allow_delete_blocked = not can_issue_token
        if not sw.allow_delete_card:
            risk_reasons.append("服务端未开启 WEB_ASTRO_ALLOW_DELETE_CARD 开关，禁止网页删卡")
        elif not can_issue_token:
            risk_reasons.append(sw.reason or "当前处于只读模式，禁止执行删卡")
        elif sw.dry_run_only and not sw.effective:
            warnings.append("当前处于 ASTRO_DRY_RUN_ONLY 演练模式：支持完整预览确认，实际提交将被拦截")

        token: str | None = None
        issued_ms: int | None = None
        expires_ms: int | None = None
        if can_issue_token:
            now_s = time.time()
            issued_ms = int(now_s * 1000)
            expires_ms = int((now_s + PREVIEW_TOKEN_TTL_SECONDS) * 1000)
            token_payload = {
                "card_id": card_id,
                "card_name": card_name,
                "kind": "delete",
                "fp": config_fingerprint(pair),
                "holding": False,
                "risk_level": "L3",
                "risk_flag_codes": ["DELETE_PAUSED_EMPTY_CARD"],
                "diff_hash": compute_diff_hash("delete", None, None),
                "write_generation": self._write_generation,
                "issued_at": round(now_s, 3),
                "cooldown": 0,
                "session": hashlib.sha256(session_hash.encode("utf-8")).hexdigest()[:16],
            }
            token = self._sign_preview_token(token_payload)

        return WebAstroCardPreviewResponse(
            card_id=card_id,
            card_name=card_name,
            kind="delete",
            changed=True,
            diff=diff,
            warnings=warnings,
            risk_level="L3",
            risk_flag_codes=["DELETE_PAUSED_EMPTY_CARD"],
            risk_reasons=risk_reasons,
            summary_bullets=summary_bullets,
            immediate_exec_warning=None,
            cooldown_seconds=0,
            requires_ack=False,
            requires_card_name=False,
            requires_immediate_exec_ack=False,
            allow_enable_live_blocked=False,
            allow_delete_card_blocked=allow_delete_blocked,
            is_l0_brake=False,
            preview_token=token,
            token_issued_at_ms=issued_ms,
            token_expires_at_ms=expires_ms,
            card=card,
        )

    async def _preview_safe_close(
        self,
        card_id: str,
        req: WebAstroCardPreviewRequest,
        *,
        session_hash: str,
    ) -> WebAstroCardPreviewResponse:
        """一键安全平仓（Safe Close）无副作用预览：执行 7 道前置门禁并签发 45s TTL HMAC Token。"""
        client = self._astro_client()
        try:
            pairs = await client.list_pairs_cached()
        except AstroClientError:
            raise HTTPException(502, "获取 Astro 卡片缓存失败，无法生成安全平仓预览") from None
        pair = self._match_pair_strict(pairs, card_id)
        cache_age_ms = compute_pairs_cache_age_ms(client)
        unresolved_id = await self._unresolved_op_for_card(card_id)
        card = await self._project_single(pair, cache_age_ms=cache_age_ms, unresolved_op_id=unresolved_id)

        # 门禁③：严格物理持仓资格（Fail-Closed，单腿为 0 硬拒，双腿失衡按 D4 允许并升 L3）
        eligible, code, reason, sc_imbalance = check_safe_close_eligibility(
            pair,
            mark_price_a=card.mark_price_a,
            mark_price_b=card.mark_price_b,
        )
        if not eligible:
            raise WebAstroConflictError(409, code, reason, card=card)

        # 门禁④：行情新鲜度（close_spread_now is None / stale / snapshot_age_s > 15s）
        if (
            card.close_spread_now is None
            or card.stale
            or (card.snapshot_age_s is not None and card.snapshot_age_s > SAFE_CLOSE_SNAPSHOT_MAX_AGE_SECONDS)
        ):
            raise WebAstroConflictError(
                409,
                "MARKET_DATA_STALE_FOR_SAFE_CLOSE",
                "实时行情缺失或陈旧（超过 15 秒），禁止执行一键安全平仓，请等待行情刷新",
                card=card,
            )

        # 门禁⑤：三账本硬拦截（ops / drafts / attempts）
        if unresolved_id is not None:
            raise WebAstroConflictError(
                409,
                "WRITE_OUTCOME_UNKNOWN",
                "该卡片存在未决写操作（unknown），禁止安全平仓，请先点击「同步对账」核实",
                card=card,
                op_id=unresolved_id,
            )
        draft_conflict = self._check_draft_conflict_for_delete(card_id, pair, action_label="安全平仓")
        if draft_conflict is not None:
            raise WebAstroConflictError(409, draft_conflict[0], draft_conflict[1], card=card)
        if await self._has_unresolved_attempt(pair):
            raise WebAstroConflictError(
                409,
                "ATTEMPT_UNRESOLVED",
                "同路由存在未决建卡尝试（pending/unknown），禁止执行一键安全平仓",
                card=card,
            )

        # 门禁⑥：SF/FS/SS 现货退路限价墙（权威 blocked 直接 409 硬拒绝；探针未知升 L3）
        spot_probe_unknown, spot_probe_reason = await self._check_spot_exit_gate_for_safe_close(pair, card)

        settings = self._settings()
        max_buf = float(settings.safe_close_max_buffer_pct)
        book_width = card.rationality.book_width_pct if card.rationality is not None else None
        rec_buf, bw_missing = compute_recommended_slippage_buffer(book_width)
        if req.safe_close is not None and req.safe_close.slippage_buffer_pct is not None:
            buf = round(float(req.safe_close.slippage_buffer_pct), 4)
            if not (0.05 <= buf <= max_buf):
                raise HTTPException(422, f"滑点保护带必须在 0.05% 至 {max_buf:.2f}% 之间")
        else:
            buf = rec_buf

        live_close_spread = float(card.close_spread_now)
        target_close_pct = round(live_close_spread + buf, 4)
        if abs(target_close_pct) > SAFE_CLOSE_MAX_SPREAD_CAP_PCT:
            raise WebAstroConflictError(
                409,
                "SPREAD_BEYOND_SAFE_CLOSE_CAP",
                f"目标清仓价差 {target_close_pct:+.2f}% 超过安全平仓保护上限（±{SAFE_CLOSE_MAX_SPREAD_CAP_PCT:.1f}%），请前往交易所手工拆单处理",
                card=card,
            )

        updated, diff, warnings = prepare_web_mutation(
            pair,
            "safe_close",
            target_close_pct=target_close_pct,
            max_leverage=int(settings.effective_web_astro_max_leverage),
        )
        if bw_missing:
            warnings = ["实时盘口宽度缺失，已回退默认滑点保护带 0.50%", *warnings]

        eval_res = evaluate_web_risk(
            pair,
            updated,
            card,
            "safe_close",
            diff,
            large_cap_usdt=float(settings.web_astro_large_cap_usdt),
            allow_enable_live=bool(settings.web_astro_allow_enable_live),
            slippage_buffer_pct=buf,
            safe_close_leg_imbalance=sc_imbalance,
            spot_exit_probe_unknown=spot_probe_unknown,
            spot_exit_probe_reason=spot_probe_reason,
        )

        # 门禁①：全局开关 + 运行时开关 + WEB_ASTRO_ALLOW_SAFE_CLOSE + 单 worker
        sw = await self.switch_status()
        can_issue_token = sw.allow_safe_close and sw.single_worker_ok and (sw.effective or sw.dry_run_only)
        allow_sc_blocked = not can_issue_token
        risk_reasons = list(eval_res.risk_reasons)
        if not sw.allow_safe_close:
            risk_reasons.append("服务端未开启 WEB_ASTRO_ALLOW_SAFE_CLOSE 子开关，禁止一键安全平仓")
        elif not can_issue_token:
            risk_reasons.append(sw.reason or "当前处于只读模式，禁止执行一键安全平仓")
        elif sw.dry_run_only and not sw.effective:
            warnings = [*warnings, "当前处于 ASTRO_DRY_RUN_ONLY 演练模式：支持完整预览，实际提交将被拦截"]

        card_name = str(pair["name"]).strip()
        qty_a_dec = abs(parse_finite_decimal(pair.get("aExPosition")) or 0)
        qty_b_dec = abs(parse_finite_decimal(pair.get("bExPosition")) or 0)
        diff_hash = compute_diff_hash(
            "safe_close",
            None,
            None,
            target_close_pct=target_close_pct,
            slippage_buffer_pct=buf,
        )

        token: str | None = None
        issued_ms: int | None = None
        expires_ms: int | None = None
        if can_issue_token:
            now_s = time.time()
            issued_ms = int(now_s * 1000)
            expires_ms = int((now_s + SAFE_CLOSE_PREVIEW_TOKEN_TTL_SECONDS) * 1000)
            token_payload = {
                "card_id": card_id,
                "card_name": card_name,
                "kind": "safe_close",
                "fp": config_fingerprint(pair),
                "holding": True,
                "leg_imbalance": sc_imbalance,
                "qty_a": str(qty_a_dec),
                "qty_b": str(qty_b_dec),
                "target_close_pct": target_close_pct,
                "slippage_buffer_pct": buf,
                "preview_close_spread_pct": live_close_spread,
                "risk_level": eval_res.risk_level,
                "risk_flag_codes": list(eval_res.risk_flag_codes),
                "diff_hash": diff_hash,
                "write_generation": self._write_generation,
                "issued_at": round(now_s, 3),
                "cooldown": eval_res.cooldown_seconds,
                "session": hashlib.sha256(session_hash.encode("utf-8")).hexdigest()[:16],
            }
            token = self._sign_preview_token(token_payload)

        n_a = card.leg_a_mark_notional if card.leg_a_mark_notional is not None else (card.leg_a_notional or 0.0)
        n_b = card.leg_b_mark_notional if card.leg_b_mark_notional is not None else (card.leg_b_notional or 0.0)
        one_side_ntl = (n_a + n_b) / 2.0 if (n_a > 0 and n_b > 0) else max(n_a, n_b)
        worst_extra_slip = round(one_side_ntl * buf / 100.0, 2) if one_side_ntl > 0 else None
        bleed_24h = card.guardian.bleed_24h_usdt if card.guardian is not None else None
        if bleed_24h is None and card.net_funding_hourly_pct is not None and one_side_ntl > 0:
            bleed_24h = round(24.0 * card.net_funding_hourly_pct / 100.0 * one_side_ntl, 2)

        meta = WebAstroSafeClosePreviewMeta(
            close_spread_now=round(live_close_spread, 4),
            target_close_pct=target_close_pct,
            slippage_buffer_pct=buf,
            recommended_buffer_pct=rec_buf,
            max_buffer_pct=max_buf,
            book_width_pct=round(book_width, 4) if book_width is not None else None,
            worst_extra_slippage_usdt=worst_extra_slip,
            bleed_24h_usdt=bleed_24h,
            notional_usdt=round(max(float(card.notional_usdt or 0.0), n_a + n_b), 2),
            leg_imbalance=sc_imbalance,
            spot_exit_probe_unknown=spot_probe_unknown,
            ratio_mode=ratio_mode(pair),
            raw_close_target=str(updated.get("closePosition") or ""),
            ttl_seconds=int(SAFE_CLOSE_PREVIEW_TOKEN_TTL_SECONDS),
        )

        return WebAstroCardPreviewResponse(
            card_id=card_id,
            card_name=card_name,
            kind="safe_close",
            changed=True,
            diff=diff,
            warnings=warnings,
            risk_level=eval_res.risk_level,
            risk_flag_codes=list(eval_res.risk_flag_codes),
            risk_reasons=risk_reasons,
            summary_bullets=list(eval_res.summary_bullets),
            immediate_exec_warning=None,
            cooldown_seconds=eval_res.cooldown_seconds,
            requires_ack=eval_res.requires_ack,
            requires_card_name=eval_res.requires_card_name,
            requires_immediate_exec_ack=False,
            allow_enable_live_blocked=False,
            allow_delete_card_blocked=False,
            allow_safe_close_blocked=allow_sc_blocked,
            is_l0_brake=False,
            preview_token=token,
            token_issued_at_ms=issued_ms,
            token_expires_at_ms=expires_ms,
            safe_close_meta=meta,
            card=card,
        )

    async def _find_op_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        async with self._db_lock:
            async with self.db.execute(
                "SELECT * FROM astro_card_ops WHERE idempotency_key=?",
                (key,),
            ) as cursor:
                row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def _insert_submitting_op(
        self,
        *,
        op_id: str,
        idempotency_key: str,
        source: str,
        session_hash: str,
        client_ip: str,
        browser_label: str,
        card_id: str,
        card_name: str,
        pair_type: str,
        kind: str,
        risk_level: str,
        risk_flag_codes: tuple[str, ...],
        holding_at_write: bool,
        diff: list[dict[str, Any]],
        diff_hash: str,
        before_fp: str,
        after_fp: str,
    ) -> None:
        now_ms = int(time.time() * 1000)
        async with self._db_lock:
            cursor = await self.db.execute(
                """
                INSERT INTO astro_card_ops(
                  id, idempotency_key, created_at_ms, updated_at_ms, source,
                  session_hash_prefix, client_ip, browser_label, card_id, card_name,
                  pair_type, kind, risk_level, risk_flag_codes, holding_at_write,
                  diff_json, diff_hash, before_fp, after_fp, status, error_code, message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'submitting', '', '')
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    op_id,
                    idempotency_key,
                    now_ms,
                    now_ms,
                    source,
                    session_hash[:8],
                    client_ip[:64],
                    browser_label[:80],
                    card_id,
                    card_name,
                    pair_type,
                    kind,
                    risk_level,
                    json.dumps(list(risk_flag_codes), ensure_ascii=False),
                    1 if holding_at_write else 0,
                    json.dumps(diff, ensure_ascii=False),
                    diff_hash,
                    before_fp,
                    after_fp,
                ),
            )
            inserted = int(cursor.rowcount or 0)
            await self.db.commit()
            if inserted > 0:
                self._invalidate_unresolved_ops_cache()
        if inserted == 0:
            raise WebAstroConflictError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "检测到同幂等键并发提交，请刷新卡片状态后核实",
            )

    async def _update_op_status(
        self,
        op_id: str,
        status: str,
        *,
        error_code: str = "",
        message: str = "",
        expected_statuses: tuple[str, ...] | None = None,
    ) -> int:
        now_ms = int(time.time() * 1000)
        async with self._db_lock:
            if expected_statuses:
                placeholders = ",".join("?" for _ in expected_statuses)
                cursor = await self.db.execute(
                    f"""
                    UPDATE astro_card_ops
                    SET status=?, error_code=?, message=?, updated_at_ms=?
                    WHERE id=? AND status IN ({placeholders})
                    """,
                    (status, error_code[:64], message[:500], now_ms, op_id, *expected_statuses),
                )
            else:
                cursor = await self.db.execute(
                    """
                    UPDATE astro_card_ops
                    SET status=?, error_code=?, message=?, updated_at_ms=?
                    WHERE id=?
                    """,
                    (status, error_code[:64], message[:500], now_ms, op_id),
                )
            updated = int(cursor.rowcount or 0)
            await self.db.commit()
            if updated > 0:
                self._invalidate_unresolved_ops_cache()
                if status in ("confirmed", "confirmed_by_recheck"):
                    self.invalidate_time_meta_cache()
        if updated > 0:
            self._ops_written_since_prune += 1
            if self._ops_written_since_prune >= 50:
                self._ops_written_since_prune = 0
                await self._prune_old_ops()
        return updated

    async def _prune_old_ops(self) -> None:
        cutoff_ms = int((time.time() - OP_RETENTION_DAYS * 86400) * 1000)
        async with self._db_lock:
            # 未决记录（submitting / unknown）永不自动清理
            await self.db.execute(
                """
                DELETE FROM astro_card_ops
                WHERE status NOT IN ('submitting', 'unknown')
                  AND (
                    created_at_ms < ?
                    OR id NOT IN (
                      SELECT id FROM astro_card_ops
                      ORDER BY created_at_ms DESC
                      LIMIT ?
                    )
                  )
                """,
                (cutoff_ms, OP_MAX_ROWS),
            )
            await self.db.commit()

    async def _emit_external_notice(
        self,
        *,
        title: str,
        body: str,
        card_id: str,
        card_name: str,
        send_push: bool,
    ) -> None:
        repo = getattr(self.state, "mobile_alert_repo", None)
        if repo is not None:
            try:
                await repo.record(
                    kind="card_control",
                    title=title,
                    body=body,
                    level="urgent",
                    card_name=card_name or None,
                )
            except Exception:
                logger.warning("写入 mobile_alert_events 审计镜像失败", exc_info=False)
        if send_push:
            pusher = getattr(self.state, "mobile_push", None)
            if pusher is not None:
                try:
                    await pusher.send_urgent(
                        kind="card_control",
                        title=title,
                        body=body,
                        card_id=card_id,
                        card_name=card_name,
                    )
                except Exception:
                    logger.warning("发送手机端紧急变更推送失败", exc_info=False)

    async def commit(
        self,
        card_id: str,
        req: WebAstroCardCommitRequest,
        *,
        session_hash: str,
        client_ip: str,
        browser_label: str,
    ) -> WebAstroCardCommitResponse:
        """执行实盘卡片修改/开关/安全删卡提交（严格遵循锁、CAS、幂等、unknown 兜底与 L0 绿色通道）。"""
        with astro_cards_write_guard():
            self._clear_list_cache()
            return await self._commit_inner(
                card_id,
                req,
                session_hash=session_hash,
                client_ip=client_ip,
                browser_label=browser_label,
            )

    async def _commit_inner(
        self,
        card_id: str,
        req: WebAstroCardCommitRequest,
        *,
        session_hash: str,
        client_ip: str,
        browser_label: str,
    ) -> WebAstroCardCommitResponse:
        if req.kind == "delete":
            return await self._commit_delete(
                card_id,
                req,
                session_hash=session_hash,
                client_ip=client_ip,
                browser_label=browser_label,
            )
        if req.kind == "safe_close":
            return await self._commit_safe_close(
                card_id,
                req,
                session_hash=session_hash,
                client_ip=client_ip,
                browser_label=browser_label,
            )
        client = self._astro_client()
        alert_svc = self._alert_service()
        settings = self._settings()

        # 1. 写开关与会话级限频
        sw = await self.switch_status()
        if not sw.effective:
            raise HTTPException(503, sw.reason or "网页改卡当前处于只读模式")

        # 2. 幂等键检查（严格核对 card_id / 会话前缀 / kind / diff_hash 防止跨卡或跨载荷误回放）
        req_diff_hash = compute_diff_hash(req.kind, req.toggle, req.changes)
        existing_op = await self._find_op_by_idempotency_key(req.idempotency_key)
        if existing_op is not None:
            same_binding = (
                str(existing_op["card_id"]) == card_id
                and str(existing_op["session_hash_prefix"]) == session_hash[:8]
                and str(existing_op["kind"]) == req.kind
                and str(existing_op.get("diff_hash") or "") == req_diff_hash
            )
            if not same_binding:
                raise WebAstroConflictError(
                    409,
                    "IDEMPOTENCY_KEY_MISMATCH",
                    "该幂等键已绑定其他卡片、会话或修改载荷，严禁复用，请重新预览生成新键",
                    op_id=str(existing_op["id"]),
                )
            st = str(existing_op["status"])
            if st in ("confirmed", "confirmed_by_recheck"):
                return WebAstroCardCommitResponse(
                    ok=True,
                    replayed=True,
                    op_id=str(existing_op["id"]),
                    status=st,  # type: ignore[arg-type]
                    warning="命中幂等回放：该操作此前已成功提交，未重复写入",
                    card=None,
                )
            if st in ("submitting", "unknown"):
                raise WebAstroConflictError(
                    409,
                    "WRITE_OUTCOME_UNKNOWN",
                    "同幂等键操作结果未明，严禁盲重试，请先只读对账",
                    op_id=str(existing_op["id"]),
                )
            raise WebAstroConflictError(
                409,
                "IDEMPOTENCY_KEY_USED",
                f"该幂等键此前已终结（{st}），请重新预览并生成新请求",
                op_id=str(existing_op["id"]),
            )

        # 3. 锁前仅走 cached 列表推导锁键与初步判定 L0（减少无缓存 SDK 调用至 2 次）
        try:
            cached_pairs = await client.list_pairs_cached()
        except AstroClientError:
            raise HTTPException(502, "获取 Astro 卡片缓存失败，无法定位卡片") from None
        initial_pair = self._match_pair_strict(cached_pairs, card_id)
        provisional_l0 = is_l0_brake(initial_pair, req.kind, req.toggle)

        expected_session_digest = hashlib.sha256(session_hash.encode("utf-8")).hexdigest()[:16]

        if not provisional_l0:
            if not self._rate_limiter.admit(f"commit:{session_hash}", limit=20, window_seconds=60.0):
                raise HTTPException(429, "当前会话改卡过于频繁，请稍后再试（上限 20 次/分钟）")
            unresolved_id = await self._unresolved_op_for_card(card_id)
            if unresolved_id is not None:
                raise WebAstroConflictError(
                    409,
                    "WRITE_OUTCOME_UNKNOWN",
                    "该卡片存在未决写操作（unknown），常规修改已熔断；请先「同步对账」（仅 L0 禁开刹车可穿透）",
                    op_id=unresolved_id,
                )

        # 3.5 无状态预检 preview_token（签名/过期/会话/diff_hash/冷却/确认项）置于扣减 SDK 令牌桶之前，
        # 避免无效请求、误点或冷却未到消耗宝贵的全局 Astro 配额；锁内仍会基于无缓存重读做权威复核。
        if (not provisional_l0) or (req.preview_token is not None):
            pre_tok = self._verify_preview_token(req.preview_token)
            if pre_tok.get("card_id") != card_id:
                raise HTTPException(400, "预览凭证与目标卡片不匹配，请重新预览")
            if pre_tok.get("kind") != req.kind:
                raise HTTPException(400, "预览凭证操作类型不匹配，请重新预览")
            if pre_tok.get("session") != expected_session_digest:
                raise HTTPException(403, "预览凭证不属于当前登录会话，请重新预览")
            if pre_tok.get("diff_hash") != compute_diff_hash(req.kind, req.toggle, req.changes):
                raise HTTPException(400, "提交参数与预览内容不一致，已拒绝写入")
            pre_now = time.time()
            pre_issued = float(pre_tok.get("issued_at") or 0.0)
            if pre_now - pre_issued > PREVIEW_TOKEN_TTL_SECONDS:
                cached_card = await self._project_single(initial_pair, cache_age_ms=compute_pairs_cache_age_ms(client))
                raise WebAstroConflictError(
                    409,
                    "PREVIEW_EXPIRED",
                    "预览凭证已过期（超过 120 秒），请重新预览",
                    card=cached_card,
                )
            pre_flags = set(pre_tok.get("risk_flag_codes") or ())
            if "ENABLE_LIVE_BLOCKED" in pre_flags and not bool(settings.web_astro_allow_enable_live):
                raise HTTPException(
                    403,
                    "当前未开启 WEB_ASTRO_ALLOW_ENABLE_LIVE 子开关，禁止从网页将卡片切入可开仓实盘态",
                )
            pre_cd = int(pre_tok.get("cooldown") or 0)
            if pre_cd > 0 and (pre_now - pre_issued) < pre_cd - 0.05:
                remain = max(1, int(round(pre_cd - (pre_now - pre_issued))))
                raise HTTPException(400, f"服务端冷却尚未结束，请等待 {remain} 秒后再提交")
            pre_level = str(pre_tok.get("risk_level") or "L0")
            if "SPOT_EXIT_PRICE_LIMIT_BLOCKED" in pre_flags:
                if not req.confirm_ack:
                    raise HTTPException(400, "现货平仓退路受限，必须勾选确认风险提示后方可继续")
                if (req.confirm_card_name or "").strip() != str(initial_pair["name"]).strip():
                    raise HTTPException(400, f"现货平仓退路受限（L3 强确认），必须准确输入卡片名称「{initial_pair['name']}」")
            if req.kind == "params":
                if pre_level == "L2" and not req.confirm_ack:
                    raise HTTPException(400, "L2 运行态修改必须勾选「已知晓运行态风险」")
                if pre_level == "L3" and (req.confirm_card_name or "").strip() != str(initial_pair["name"]).strip():
                    raise HTTPException(400, f"L3 高危操作必须准确输入卡片名称「{initial_pair['name']}」")
                if "IMMEDIATE_EXEC" in pre_flags and not req.immediate_exec_ack:
                    raise HTTPException(400, "触发立即成交预警，必须勾选确认「已知晓可能立即实盘成交」")

        if not self._sdk_bucket.acquire(2, is_l0=provisional_l0):
            raise HTTPException(429, "Web 改卡配额繁忙，请稍后再试")

        locked_keys = self._pair_lock_keys(initial_pair)
        gen_before_lock = self._write_generation
        op_id = f"op_{uuid4().hex[:16]}"

        updated_pair: dict[str, Any]
        diff_dicts: list[dict[str, Any]]
        risk_level_for_notice = "L0"
        card_name = str(initial_pair["name"])
        post_warning: str | None = None
        final_status: Any = "confirmed"
        final_pair_for_projection: dict[str, Any]

        async with AsyncExitStack() as stack:
            for key in locked_keys:
                await stack.enter_async_context(alert_svc.pair_lock(key))

            # 4. 锁内复核开关与 write_generation（防锁等待期间一键只读急停）
            sw_in_lock = await self.switch_status()
            if not sw_in_lock.effective or self._write_generation != gen_before_lock:
                raise HTTPException(503, "写入已在锁内被「一键只读」或开关变更中断，未向 Astro 发送写请求")

            # 5. 锁内无缓存重读并核对身份与锁键集合
            try:
                live_pairs = await client.list_pairs()
            except AstroClientError:
                raise HTTPException(502, "锁内读取 Astro 最新卡片状态失败，已中止写入") from None
            pair = self._match_pair_strict(live_pairs, card_id)
            card_name = str(pair["name"])
            fresh_keys = self._pair_lock_keys(pair)
            if fresh_keys != locked_keys:
                fresh_card = await self._project_single(pair, cache_age_ms=0)
                raise WebAstroConflictError(
                    409,
                    "CARD_IDENTITY_CHANGED",
                    "卡片路由标识在排队期间已变化，请重新预览",
                    card=fresh_card,
                )

            # 6. 锁内依据最新实盘数据重新校验 L0 或 preview_token + CAS
            actual_l0 = is_l0_brake(pair, req.kind, req.toggle)
            fresh_card = await self._project_single(pair, cache_age_ms=0)
            holding_now, leg_imbalance_now, _ = pair_holding_and_imbalance(pair)

            if provisional_l0 and not actual_l0:
                raise WebAstroConflictError(
                    409,
                    "L0_PRECONDITION_LOST",
                    "卡片最新状态已不满足 L0 刹车前提（例如已产生持仓），已中止快捷提交，请重新预览",
                    card=fresh_card,
                )

            if actual_l0 and req.preview_token is None:
                # L0 绿色通道：必须提供布尔 expected_value 防连点翻转
                assert req.toggle is not None
                if req.expected_value is None:
                    raise HTTPException(400, "L0 快捷刹车必须提供当前开关期望值（expected_value）")
                actual_bool = bool(pair.get(req.toggle.field))
                if actual_bool is not req.expected_value:
                    raise WebAstroConflictError(
                        409,
                        "TOGGLE_STATE_CHANGED",
                        f"远端「{WEB_TOGGLE_LABELS[req.toggle.field]}」状态已变化，已取消重复提交",
                        card=fresh_card,
                    )
                updated_pair, diff, _ = prepare_web_mutation(
                    pair,
                    "control",
                    toggle=req.toggle,
                    max_leverage=int(settings.effective_web_astro_max_leverage),
                )
                if not diff:
                    return WebAstroCardCommitResponse(
                        ok=True,
                        replayed=False,
                        op_id=op_id,
                        status="confirmed",
                        warning="目标开关已处于期望状态，无需写入",
                        card=fresh_card,
                    )
                eval_res = evaluate_web_risk(
                    pair,
                    updated_pair,
                    fresh_card,
                    "control",
                    diff,
                    toggle=req.toggle,
                    large_cap_usdt=float(settings.web_astro_large_cap_usdt),
                    allow_enable_live=bool(settings.web_astro_allow_enable_live),
                )
                other_unknown = await self._unresolved_op_for_card(card_id)
                if other_unknown is not None:
                    post_warning = (
                        f"L0 刹车已提交，但本卡仍存在未决历史操作（{other_unknown}），"
                        "请立即点击「同步对账」确认禁开最终生效"
                    )
            else:
                # 非 L0（或携带 preview_token 的常规提交）：完整校验 HMAC token、冷却与防穿透 CAS
                tok = self._verify_preview_token(req.preview_token)
                if tok.get("card_id") != card_id:
                    raise HTTPException(400, "预览凭证与目标卡片不匹配，请重新预览")
                if tok.get("kind") != req.kind:
                    raise HTTPException(400, "预览凭证操作类型不匹配，请重新预览")
                if tok.get("session") != expected_session_digest:
                    raise HTTPException(403, "预览凭证不属于当前登录会话，请重新预览")
                issued_at = float(tok.get("issued_at") or 0.0)
                now_s = time.time()
                if now_s - issued_at > PREVIEW_TOKEN_TTL_SECONDS:
                    raise WebAstroConflictError(
                        409,
                        "PREVIEW_EXPIRED",
                        "预览凭证已过期（超过 120 秒），请重新预览",
                        card=fresh_card,
                    )
                if tok.get("diff_hash") != compute_diff_hash(req.kind, req.toggle, req.changes):
                    raise HTTPException(400, "提交参数与预览内容不一致，已拒绝写入")

                if self._has_inflight_draft(card_id, pair):
                    raise WebAstroConflictError(
                        409,
                        "DRAFT_IN_FLIGHT",
                        "同路由存在提交中/结果未明的建卡草案，请先核查草案结果后再修改卡片",
                        card=fresh_card,
                    )

                current_fp = config_fingerprint(pair)
                if tok.get("fp") != current_fp:
                    raise WebAstroConflictError(
                        409,
                        "CONFIG_CONFLICT",
                        "远端卡片参数或开关已发生变更，已拒绝覆盖；请查看最新快照后重新预览",
                        card=fresh_card,
                    )
                if bool(tok.get("holding")) != holding_now:
                    raise WebAstroConflictError(
                        409,
                        "HOLDING_STATE_CHANGED",
                        "卡片持仓状态在预览后发生变化（空仓↔持仓），已中止写入，请重新预览",
                        card=fresh_card,
                    )
                if bool(tok.get("leg_imbalance")) != leg_imbalance_now:
                    raise WebAstroConflictError(
                        409,
                        "LEG_IMBALANCE_CHANGED",
                        "卡片单腿失衡状态在预览后发生变化，已中止写入，请重新预览",
                        card=fresh_card,
                    )

                updated_pair, diff, _ = prepare_web_mutation(
                    pair,
                    req.kind,
                    toggle=req.toggle,
                    changes=req.changes,
                    max_leverage=int(settings.effective_web_astro_max_leverage),
                )
                if not diff:
                    return WebAstroCardCommitResponse(
                        ok=True,
                        replayed=False,
                        op_id=op_id,
                        status="confirmed",
                        warning="提交内容与远端配置一致，未触发写操作",
                        card=fresh_card,
                    )
                eval_res = evaluate_web_risk(
                    pair,
                    updated_pair,
                    fresh_card,
                    req.kind,
                    diff,
                    toggle=req.toggle,
                    large_cap_usdt=float(settings.web_astro_large_cap_usdt),
                    allow_enable_live=bool(settings.web_astro_allow_enable_live),
                )
                spot_blocked_in_lock, spot_reason_in_lock = await self._check_spot_exit_gate_for_live_open(
                    pair, updated_pair, fresh_card
                )
                if spot_blocked_in_lock:
                    eval_res = self._escalate_spot_exit_risk(eval_res, spot_reason_in_lock)
                if eval_res.allow_enable_live_blocked:
                    raise HTTPException(
                        403,
                        "当前未开启 WEB_ASTRO_ALLOW_ENABLE_LIVE 子开关，禁止从网页将卡片切入可开仓实盘态",
                    )

                # Huice v2.3 m07 控制面 HTTP 409 母池并发锁 + 8 所 20%/25% E 净空悬崖硬阻断
                gate_mon = getattr(self.state, "astro_card_gate_monitor", None)
                will_live_open = bool(updated_pair.get("status")) and not bool(updated_pair.get("disableOpen"))

                def _as_finite(val: Any, default: float = 0.0) -> float:
                    try:
                        n = float(val)
                        return n if math.isfinite(n) else default
                    except (TypeError, ValueError):
                        return default

                old_max_u = _as_finite(pair.get("maxTradeUSDT"), 0.0)
                new_max_u = _as_finite(updated_pair.get("maxTradeUSDT"), 0.0)
                old_lev = max(1, int(round(_as_finite(pair.get("leverage"), 1.0))))
                new_lev = max(1, int(round(_as_finite(updated_pair.get("leverage"), 1.0))))
                entering_or_expanding = (
                    (not is_live_switches_open(pair) and will_live_open)
                    or (will_live_open and (new_max_u > old_max_u + 1e-6 or new_lev > old_lev))
                )
                if gate_mon is not None and entering_or_expanding and callable(getattr(gate_mon, "check_card_open_admission", None)):
                    from app.services.astro_card_gate_monitor import infer_leg_quote_ccy

                    admitted, adm_issues = gate_mon.check_card_open_admission(
                        card_id=str(updated_pair.get("id") or card_id),
                        wants_auto_open=True,
                        card_leverage=max(1, new_lev),
                        max_trade_usdt=max(0.0, new_max_u),
                        buy_exchange=str(updated_pair.get("buyEx") or fresh_card.buy_ex),
                        sell_exchange=str(updated_pair.get("sellEx") or fresh_card.sell_ex),
                        pair_type=str(updated_pair.get("type") or fresh_card.type or "FF"),
                        buy_quote_ccy=infer_leg_quote_ccy(
                            str(updated_pair.get("buyEx") or fresh_card.buy_ex),
                            getattr(fresh_card, "raw_symbol_a", None) or getattr(fresh_card, "symbol_a", None),
                        ),
                        sell_quote_ccy=infer_leg_quote_ccy(
                            str(updated_pair.get("sellEx") or fresh_card.sell_ex),
                            getattr(fresh_card, "raw_symbol_b", None) or getattr(fresh_card, "symbol_b", None),
                        ),
                        buy_leg_notional_usdt=float(fresh_card.leg_a_notional or 0.0),
                        sell_leg_notional_usdt=float(fresh_card.leg_b_notional or 0.0),
                    )
                    if not admitted:
                        hard_iss = next((i for i in adm_issues if i.severity == "blocked"), adm_issues[0])
                        raise WebAstroConflictError(
                            409,
                            hard_iss.code,
                            f"Huice v2.3 母池/净空准入拦截（HTTP 409）：{hard_iss.detail}",
                            card=fresh_card,
                        )

                # 防同级穿透：新增任意风险标签或风险等级升高 → 409 重新预览
                tok_flags = set(tok.get("risk_flag_codes") or ())
                new_flags = set(eval_res.risk_flag_codes) - tok_flags
                tok_level = str(tok.get("risk_level") or "L0")
                if new_flags or RISK_ORDER[eval_res.risk_level] > RISK_ORDER.get(tok_level, 0):  # type: ignore[arg-type]
                    raise WebAstroConflictError(
                        409,
                        "RISK_ESCALATED",
                        "实时风险评估在预览后发生变化（出现新增风险项或升级），请重新预览确认",
                        card=fresh_card,
                    )

                # 服务端冷却计时校验
                required_cd = max(int(tok.get("cooldown") or 0), eval_res.cooldown_seconds)
                elapsed = now_s - issued_at
                if required_cd > 0 and elapsed < required_cd - 0.05:
                    remain = max(1, int(round(required_cd - elapsed)))
                    raise HTTPException(400, f"服务端冷却尚未结束，请等待 {remain} 秒后再提交")

                if eval_res.requires_ack and not req.confirm_ack:
                    raise HTTPException(400, "L2 运行态修改必须勾选「已知晓运行态风险」")
                if eval_res.requires_card_name:
                    if (req.confirm_card_name or "").strip() != card_name.strip():
                        raise HTTPException(400, f"L3 高危操作必须准确输入卡片名称「{card_name}」")
                if eval_res.requires_immediate_exec_ack and not req.immediate_exec_ack:
                    raise HTTPException(400, "触发立即成交预警，必须勾选确认「已知晓可能立即实盘成交」")

            # 7. 写前二次复核开关与 write_generation（防止锁内 list_pairs 耗时期间触发一键只读/手机急停）
            sw_pre_write = await self.switch_status()
            if not sw_pre_write.effective or self._write_generation != gen_before_lock:
                raise HTTPException(503, "写入已在发往 Astro 前被「一键只读」或开关变更中断，未发送写请求")

            # 持久化 submitting（shield 保护）
            before_fp = config_fingerprint(pair)
            after_fp = config_fingerprint(updated_pair)
            diff_dicts = [item.model_dump(mode="json") for item in diff]
            risk_level_for_notice = eval_res.risk_level
            op_source = "web_l0" if eval_res.is_l0_brake else "web"

            await asyncio.shield(
                self._insert_submitting_op(
                    op_id=op_id,
                    idempotency_key=req.idempotency_key,
                    source=op_source,
                    session_hash=session_hash,
                    client_ip=client_ip,
                    browser_label=browser_label,
                    card_id=card_id,
                    card_name=card_name,
                    pair_type=str(pair.get("type") or ""),
                    kind=req.kind,
                    risk_level=eval_res.risk_level,
                    risk_flag_codes=eval_res.risk_flag_codes,
                    holding_at_write=holding_now,
                    diff=diff_dicts,
                    diff_hash=req_diff_hash,
                    before_fp=before_fp,
                    after_fp=after_fp,
                )
            )

            # 7.5 紧贴 update_pair 发出前最终核验 write_generation 与写开关
            sw_final_gate = await self.switch_status()
            if not sw_final_gate.effective or self._write_generation != gen_before_lock:
                await asyncio.shield(
                    self._update_op_status(
                        op_id,
                        "not_applied",
                        error_code="ABORTED_BY_READONLY",
                        message="写前最终门禁检测到已降级只读，已中止且未向 Astro 发出写请求",
                    )
                )
                raise HTTPException(503, "写入已在发出前被「一键只读」中断，未向 Astro 发送写请求")

            # 8. 唯一允许的写接口：update_pair（原地无重载，按官方 SDK 规范化载荷，写后强制只读回查）
            outbound_pair = normalize_astro_update_payload(updated_pair)
            final_pair_for_projection = updated_pair
            update_succeeded = False
            try:
                await client.update_pair(outbound_pair)
                update_succeeded = True
            except AstroClientError as exc:
                if exc.explicitly_rejected:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "failed",
                            error_code=f"ASTRO_HTTP_{exc.status_code}",
                            message="Astro 上游拒绝更新（HTTP 4xx）",
                        )
                    )
                    raise HTTPException(502, "Astro 上游拒绝更新（HTTP 4xx），未发生变更") from None
                # 非明确 4xx：锁内 2s 只读回查（回查遇 CancelledError 同样 shield 落盘 unknown）
                try:
                    matched_pair = await self._recheck_after_ambiguous_error(client, card_id, after_fp)
                except asyncio.CancelledError:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="RECHECK_CANCELLED",
                            message="异常后回查被取消，结果未明，禁止盲重试",
                        )
                    )
                    raise
                if matched_pair is not None:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "confirmed_by_recheck",
                            message="写响应异常，锁内只读回查确认目标配置已生效",
                        )
                    )
                    final_status = "confirmed_by_recheck"
                    final_pair_for_projection = matched_pair
                else:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="WRITE_OUTCOME_UNKNOWN",
                            message="Astro 上游通信超时或响应异常，结果未明，禁止盲重试",
                        )
                    )
                    raise WebAstroConflictError(
                        409,
                        "WRITE_OUTCOME_UNKNOWN",
                        "Astro 上游通信异常或超时，写结果未明（禁止盲重试），请点击「同步对账」核实",
                        op_id=op_id,
                    ) from None
            except asyncio.CancelledError:
                await asyncio.shield(
                    self._update_op_status(
                        op_id,
                        "unknown",
                        error_code="REQUEST_CANCELLED",
                        message="写入请求被中途取消，结果未明，禁止盲重试",
                    )
                )
                raise
            except Exception:
                try:
                    matched_pair = await self._recheck_after_ambiguous_error(client, card_id, after_fp)
                except asyncio.CancelledError:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="RECHECK_CANCELLED",
                            message="异常后回查被取消，结果未明，禁止盲重试",
                        )
                    )
                    raise
                if matched_pair is not None:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "confirmed_by_recheck",
                            message="写过程遇网络异常，锁内只读回查确认目标配置已生效",
                        )
                    )
                    final_status = "confirmed_by_recheck"
                    final_pair_for_projection = matched_pair
                else:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="WRITE_OUTCOME_UNKNOWN",
                            message="写入发生未知异常，结果未明，禁止盲重试",
                        )
                    )
                    raise WebAstroConflictError(
                        409,
                        "WRITE_OUTCOME_UNKNOWN",
                        "Astro 上游通信超时或异常，写结果未明（禁止盲重试），请点击「同步对账」核实",
                        op_id=op_id,
                    ) from None

            pending_anomaly_exc: WebAstroConflictError | None = None
            pending_anomaly_notice: tuple[str, str] | None = None
            if update_succeeded:
                try:
                    remote_pair, recheck_err = await self._recheck_after_update_success(client, card_id)
                except asyncio.CancelledError:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="RECHECK_CANCELLED",
                            message="写后回查被取消，结果未明，禁止盲重试",
                        )
                    )
                    raise
                if remote_pair is None:
                    detail = (
                        f"Astro 返回成功但写后只读回查失败（{recheck_err}），结果未明（禁止盲重试），"
                        "请点击「同步对账」核实真实状态"
                    )
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="WRITE_OUTCOME_UNKNOWN",
                            message=detail,
                        )
                    )
                    pending_anomaly_notice = (
                        f"⚠️ 网页改卡结果未明：{card_name}",
                        f"写后回查失败（{recheck_err}），禁止盲重试，请对账核实（来源：{browser_label or 'web'}）",
                    )
                    pending_anomaly_exc = WebAstroConflictError(
                        409,
                        "WRITE_OUTCOME_UNKNOWN",
                        detail,
                        op_id=op_id,
                    )
                else:
                    target_keys = [str(d.get("astro_key") or "") for d in diff_dicts if d.get("astro_key")]
                    mismatches = find_astro_update_mismatches(updated_pair, remote_pair, target_keys=target_keys)
                    if mismatches:
                        mismatch_text = "；".join(mismatches)
                        detail = f"Astro 接口返回成功但配置未生效或被上游改写：{mismatch_text}，请前往 Astro 后台核查"
                        await asyncio.shield(
                            self._update_op_status(
                                op_id,
                                "failed",
                                error_code="ASTRO_SILENT_REVERT",
                                message=detail,
                            )
                        )
                        audit_logger.warning(
                            "web_astro_silent_revert op_id=%s card_id=%s detail=%s",
                            op_id,
                            card_id,
                            mismatch_text,
                        )
                        unresolved_after = await self._unresolved_op_for_card(card_id)
                        fresh_card = await self._project_single(
                            remote_pair,
                            cache_age_ms=0,
                            unresolved_op_id=unresolved_after,
                        )
                        pending_anomaly_notice = (
                            f"⚠️ 网页改卡未生效/被上游改写：{card_name}",
                            f"{mismatch_text}，请前往 Astro 后台核查（来源：{browser_label or 'web'}）",
                        )
                        pending_anomaly_exc = WebAstroConflictError(
                            409,
                            "ASTRO_SILENT_REVERT",
                            detail,
                            card=fresh_card,
                            op_id=op_id,
                        )
                    else:
                        final_pair_for_projection = remote_pair
                        await asyncio.shield(self._update_op_status(op_id, "confirmed", message="已原地更新并回查确认"))
                        final_status = "confirmed"

        if pending_anomaly_exc is not None:
            if pending_anomaly_notice is not None:
                await asyncio.shield(
                    self._emit_external_notice(
                        title=pending_anomaly_notice[0],
                        body=pending_anomaly_notice[1],
                        card_id=card_id,
                        card_name=card_name,
                        send_push=True,
                    )
                )
            raise pending_anomaly_exc

        # 9. 锁外写入手机端审计镜像与高危急推（绝不阻塞或回滚已生效修改）
        diff_summary = "；".join(f"{d['label']} {d['before']}→{d['after']}" for d in diff_dicts)
        audit_logger.info(
            "web_astro_commit op_id=%s card_id=%s level=%s status=%s",
            op_id,
            card_id,
            risk_level_for_notice,
            final_status,
        )
        await self._emit_external_notice(
            title=f"网页修改：{card_name}",
            body=f"[{risk_level_for_notice}] {diff_summary}（来源：{browser_label or 'web'}）",
            card_id=card_id,
            card_name=card_name,
            send_push=(risk_level_for_notice in ("L2", "L3") or req.kind == "control"),
        )

        unresolved_after = await self._unresolved_op_for_card(card_id)
        projected = await self._project_single(
            final_pair_for_projection,
            cache_age_ms=0,
            unresolved_op_id=unresolved_after,
        )
        return WebAstroCardCommitResponse(
            ok=True,
            replayed=False,
            op_id=op_id,
            status=final_status,
            warning=post_warning,
            card=projected,
        )

    async def _commit_delete(
        self,
        card_id: str,
        req: WebAstroCardCommitRequest,
        *,
        session_hash: str,
        client_ip: str,
        browser_label: str,
    ) -> WebAstroCardCommitResponse:
        """L3 安全删卡原子提交：仅允许空仓暂停卡，严禁自动重试，严格执行三账本与三道 write_generation 门禁。"""
        # 1. 锁外开关门禁（零扣桶、零落盘）
        sw = await self.switch_status()
        if not sw.allow_delete_card:
            raise WebAstroConflictError(
                403,
                "DELETE_DISABLED",
                "服务端未开启 WEB_ASTRO_ALLOW_DELETE_CARD 开关，禁止删除卡片",
            )
        if not sw.effective:
            raise HTTPException(503, sw.reason or "网页改卡当前处于只读模式")

        # 2. 幂等键查询优先于冷却 / TTL / 缓存（确保已删卡片的重复回放仍返回 200）
        req_diff_hash = compute_diff_hash("delete", None, None)
        existing_op = await self._find_op_by_idempotency_key(req.idempotency_key)
        if existing_op is not None:
            same_binding = (
                str(existing_op["card_id"]) == card_id
                and str(existing_op["session_hash_prefix"]) == session_hash[:8]
                and str(existing_op["kind"]) == "delete"
                and str(existing_op.get("diff_hash") or "") == req_diff_hash
            )
            if not same_binding:
                raise WebAstroConflictError(
                    409,
                    "IDEMPOTENCY_KEY_MISMATCH",
                    "该幂等键已绑定其他卡片、会话或操作类型，严禁复用，请重新预览生成新键",
                    op_id=str(existing_op["id"]),
                )
            st = str(existing_op["status"])
            if st in ("confirmed", "confirmed_by_recheck"):
                return WebAstroCardCommitResponse(
                    ok=True,
                    replayed=True,
                    op_id=str(existing_op["id"]),
                    status=st,  # type: ignore[arg-type]
                    warning="命中幂等回放：该删卡操作此前已成功执行，未重复删除",
                    card=None,
                    deleted=True,
                    deleted_card_id=card_id,
                )
            if st in ("submitting", "unknown"):
                raise WebAstroConflictError(
                    409,
                    "WRITE_OUTCOME_UNKNOWN",
                    "同幂等键删卡操作结果未明，严禁盲重试，请先只读对账",
                    op_id=str(existing_op["id"]),
                )
            raise WebAstroConflictError(
                409,
                "IDEMPOTENCY_KEY_USED",
                f"该幂等键此前已终结（{st}），请重新预览并生成新请求",
                op_id=str(existing_op["id"]),
            )

        client = self._astro_client()
        alert_svc = self._alert_service()

        # 3. 会话级限频
        if not self._rate_limiter.admit(f"commit:{session_hash}", limit=20, window_seconds=60.0):
            raise HTTPException(429, "当前会话操作过于频繁，请稍后再试（上限 20 次/分钟）")

        # 4. 锁前缓存定位与推导初始锁键
        try:
            cached_pairs = await client.list_pairs_cached()
        except AstroClientError:
            raise HTTPException(502, "获取 Astro 卡片缓存失败，无法定位待删卡片") from None
        initial_pair = self._match_pair_strict(cached_pairs, card_id)
        cache_age_ms = compute_pairs_cache_age_ms(client)

        # 5. preview_token 完整预检（置于 SDK 令牌桶扣减前）
        expected_session_digest = hashlib.sha256(session_hash.encode("utf-8")).hexdigest()[:16]
        tok = self._verify_preview_token(req.preview_token)
        if tok.get("card_id") != card_id:
            raise HTTPException(400, "预览凭证与目标卡片不匹配，请重新预览")
        if tok.get("session") != expected_session_digest:
            raise HTTPException(403, "预览凭证不属于当前登录会话，请重新预览")
        if tok.get("kind") != "delete":
            raise HTTPException(400, "预览凭证类型不是删卡凭证，请重新预览")
        if tok.get("diff_hash") != req_diff_hash:
            raise HTTPException(400, "提交载荷与预览内容不一致，已拒绝删除")

        now_s = time.time()
        issued_at = float(tok.get("issued_at") or 0.0)
        if now_s - issued_at > PREVIEW_TOKEN_TTL_SECONDS:
            cached_card = await self._project_single(initial_pair, cache_age_ms=cache_age_ms)
            raise WebAstroConflictError(
                409,
                "PREVIEW_EXPIRED",
                "删卡预览凭证已过期（超过 120 秒），请重新预览",
                card=cached_card,
            )

        tok_gen = tok.get("write_generation")
        if type(tok_gen) is not int or tok_gen != self._write_generation:
            cached_card = await self._project_single(initial_pair, cache_age_ms=cache_age_ms)
            raise WebAstroConflictError(
                409,
                "PREVIEW_STALE",
                "写控制代次已变更（曾触发只读急停），删卡预览凭证已失效，请重新预览",
                card=cached_card,
            )

        tok_card_name = str(tok.get("card_name") or "").strip()
        if not tok_card_name:
            raise HTTPException(400, "删卡预览凭证缺少卡片名称，请重新预览")
        has_provided_name = req.confirm_card_name is not None and req.confirm_card_name != ""
        provided_card_name = req.confirm_card_name.strip() if has_provided_name else ""
        if has_provided_name and provided_card_name != tok_card_name:
            raise WebAstroConflictError(
                422,
                "CARD_NAME_MISMATCH",
                f"输入的卡片名称与目标不一致，应为「{tok_card_name}」",
            )

        # 6. 未决操作预检（删卡严禁穿透 unknown 闸门）
        unresolved_id = await self._unresolved_op_for_card(card_id)
        if unresolved_id is not None:
            raise WebAstroConflictError(
                409,
                "WRITE_OUTCOME_UNKNOWN",
                "该卡片存在未决写操作（unknown），禁止删卡，请先点击「同步对账」核实",
                op_id=unresolved_id,
            )

        # 7. 常规 SDK 令牌桶扣减（绝不占用 L0 紧急刹车预留令牌）
        if not self._sdk_bucket.acquire(2, is_l0=False):
            raise HTTPException(429, "Web 改卡配额繁忙，请稍后再试")

        locked_keys = self._pair_lock_keys(initial_pair)
        gen_before_lock = int(tok_gen)
        op_id = f"op_{uuid4().hex[:16]}"
        card_name = tok_card_name
        final_status: Any = "confirmed"

        # 8. 锁内有序原子流程
        async with AsyncExitStack() as stack:
            for key in locked_keys:
                await stack.enter_async_context(alert_svc.pair_lock(key))

            # 门禁①：锁内复核 delete_effective 与 write_generation
            sw_in_lock = await self.switch_status()
            if not sw_in_lock.delete_effective or self._write_generation != gen_before_lock:
                raise HTTPException(503, "删卡已在锁内被「一键只读」或开关变更中断，未向 Astro 发送删除请求")

            # 无缓存重查 Astro 最新卡片列表
            try:
                live_pairs = await client.list_pairs()
            except AstroClientError:
                raise HTTPException(502, "锁内读取 Astro 最新卡片状态失败，已中止删卡") from None
            before_total_cards = len(live_pairs)
            pair = self._match_pair_strict(live_pairs, card_id)
            card_name = str(pair["name"]).strip()
            unresolved_in_lock = await self._unresolved_op_for_card(card_id)
            fresh_card = await self._project_single(pair, cache_age_ms=0, unresolved_op_id=unresolved_in_lock)

            fresh_keys = self._pair_lock_keys(pair)
            if fresh_keys != locked_keys:
                raise WebAstroConflictError(
                    409,
                    "CARD_IDENTITY_CHANGED",
                    "卡片路由标识在排队期间已变化，已中止删卡，请重新预览",
                    card=fresh_card,
                )

            # 锁内权威重跑物理资格 + 三账本 + 配置指纹 + 卡名（任一失败不落 op、不调 delete）
            eligible, code, reason = check_delete_eligibility(pair)
            if not eligible:
                raise WebAstroConflictError(409, code, reason, card=fresh_card)

            if unresolved_in_lock is not None:
                raise WebAstroConflictError(
                    409,
                    "WRITE_OUTCOME_UNKNOWN",
                    "该卡片存在未决写操作（unknown），禁止删卡，请先点击「同步对账」核实",
                    card=fresh_card,
                    op_id=unresolved_in_lock,
                )

            draft_conflict = self._check_draft_conflict_for_delete(card_id, pair)
            if draft_conflict is not None:
                raise WebAstroConflictError(409, draft_conflict[0], draft_conflict[1], card=fresh_card)

            if await self._has_unresolved_attempt(pair):
                raise WebAstroConflictError(
                    409,
                    "ATTEMPT_UNRESOLVED",
                    "同路由存在未决建卡尝试（pending/unknown），已中止删卡",
                    card=fresh_card,
                )

            current_fp = config_fingerprint(pair)
            if tok.get("fp") != current_fp:
                raise WebAstroConflictError(
                    409,
                    "CONFIG_CONFLICT",
                    "远端卡片配置或开关在预览后已变化，已拒绝删卡，请重新预览",
                    card=fresh_card,
                )

            if tok_card_name != card_name or (has_provided_name and provided_card_name != card_name):
                raise WebAstroConflictError(
                    422,
                    "CARD_NAME_MISMATCH",
                    f"远端卡片名称与输入不一致，应为「{card_name}」",
                    card=fresh_card,
                )

            # 门禁②：落盘前复核 delete_effective 与 write_generation
            sw_pre_write = await self.switch_status()
            if not sw_pre_write.delete_effective or self._write_generation != gen_before_lock:
                raise HTTPException(503, "删卡已在发往 Astro 前被「一键只读」或开关变更中断，未发送删除请求")

            diff_item = self._build_delete_diff_item(pair, card_id).model_dump(mode="json")
            diff_item["before_total_cards"] = before_total_cards
            diff_dicts = [diff_item]

            await asyncio.shield(
                self._insert_submitting_op(
                    op_id=op_id,
                    idempotency_key=req.idempotency_key,
                    source="web",
                    session_hash=session_hash,
                    client_ip=client_ip,
                    browser_label=browser_label,
                    card_id=card_id,
                    card_name=card_name,
                    pair_type=str(pair.get("type") or ""),
                    kind="delete",
                    risk_level="L3",
                    risk_flag_codes=("DELETE_PAUSED_EMPTY_CARD",),
                    holding_at_write=False,
                    diff=diff_dicts,
                    diff_hash=req_diff_hash,
                    before_fp=current_fp,
                    after_fp="__DELETED__",
                )
            )

            # 门禁③：紧贴 delete_pair 发出前最终核验
            sw_final_gate = await self.switch_status()
            if not sw_final_gate.delete_effective or self._write_generation != gen_before_lock:
                await asyncio.shield(
                    self._update_op_status(
                        op_id,
                        "not_applied",
                        error_code="ABORTED_BY_READONLY",
                        message="删卡最终门禁检测到已降级只读或关闭删卡开关，已中止且未向 Astro 发出删除请求",
                    )
                )
                raise HTTPException(503, "删卡已在发出前被「一键只读」或开关变更中断，未向 Astro 发送删除请求")

            # 单次调用 delete_pair（绝不自动重试；脱敏红线：绝不拼接 str(exc) 或上游原始 message）
            delete_succeeded = False
            try:
                await client.delete_pair(card_id)
                delete_succeeded = True
            except AstroClientError as exc:
                is_rejected = exc.explicitly_rejected or (
                    type(exc.astro_code) is int and exc.astro_code != 0
                )
                if is_rejected:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "failed",
                            error_code="ASTRO_REJECTED",
                            message="Astro 上游明确拒绝删除请求（未发生变更）",
                        )
                    )
                    raise HTTPException(502, "Astro 上游明确拒绝删除请求（未发生变更）") from None
                try:
                    confirmed_gone = await self._recheck_delete_after_ambiguous_error(
                        client, card_id, before_total_cards=before_total_cards
                    )
                except asyncio.CancelledError:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="RECHECK_CANCELLED",
                            message="删卡异常后回查被取消，结果未明，禁止盲重试",
                        )
                    )
                    raise
                if confirmed_gone:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "confirmed_by_recheck",
                            message="删卡响应异常，锁内只读回查确认目标卡片已从远端移除",
                        )
                    )
                    final_status = "confirmed_by_recheck"
                else:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="WRITE_OUTCOME_UNKNOWN",
                            message="Astro 上游删卡响应异常或超时，结果未明，禁止盲重试",
                        )
                    )
                    raise WebAstroConflictError(
                        409,
                        "WRITE_OUTCOME_UNKNOWN",
                        "Astro 上游通信异常或超时，删卡结果未明（禁止盲重试），请点击「同步对账」核实",
                        op_id=op_id,
                    ) from None
            except asyncio.CancelledError:
                await asyncio.shield(
                    self._update_op_status(
                        op_id,
                        "unknown",
                        error_code="REQUEST_CANCELLED",
                        message="删卡请求被中途取消，结果未明，禁止盲重试",
                    )
                )
                raise
            except Exception:
                try:
                    confirmed_gone = await self._recheck_delete_after_ambiguous_error(
                        client, card_id, before_total_cards=before_total_cards
                    )
                except asyncio.CancelledError:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="RECHECK_CANCELLED",
                            message="删卡异常后回查被取消，结果未明，禁止盲重试",
                        )
                    )
                    raise
                if confirmed_gone:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "confirmed_by_recheck",
                            message="删卡过程遇网络异常，锁内只读回查确认目标卡片已从远端移除",
                        )
                    )
                    final_status = "confirmed_by_recheck"
                else:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="WRITE_OUTCOME_UNKNOWN",
                            message="删卡发生未知异常，结果未明，禁止盲重试",
                        )
                    )
                    raise WebAstroConflictError(
                        409,
                        "WRITE_OUTCOME_UNKNOWN",
                        "Astro 上游通信异常或超时，删卡结果未明（禁止盲重试），请点击「同步对账」核实",
                        op_id=op_id,
                    ) from None

            if delete_succeeded:
                await asyncio.shield(self._update_op_status(op_id, "confirmed", message="已永久删除卡片"))
                final_status = "confirmed"

        # 9. 锁外 L3 急推与手机审计镜像（绝不泄露凭据或原始上游报错）
        audit_logger.info(
            "web_astro_delete op_id=%s card_id=%s status=%s",
            op_id,
            card_id,
            final_status,
        )
        await self._emit_external_notice(
            title=f"网页永久删卡：{card_name}",
            body=f"[L3 不可逆] 卡片 {card_name}（ID: {card_id}）已永久删除（来源：{browser_label or 'web'}）",
            card_id=card_id,
            card_name=card_name,
            send_push=True,
        )
        return WebAstroCardCommitResponse(
            ok=True,
            replayed=False,
            op_id=op_id,
            status=final_status,
            warning=None,
            card=None,
            deleted=True,
            deleted_card_id=card_id,
        )

    async def _commit_safe_close(
        self,
        card_id: str,
        req: WebAstroCardCommitRequest,
        *,
        session_hash: str,
        client_ip: str,
        browser_label: str,
    ) -> WebAstroCardCommitResponse:
        """L3 一键安全平仓单次原子提交：7 道硬门禁 + 45s Token + 锁内无缓存双向漂移/量变复核 + 三道 write_generation 急停。"""
        # 1. 门禁①：写开关与单 worker（绝不可穿透）
        sw = await self.switch_status()
        if not sw.allow_safe_close:
            raise WebAstroConflictError(
                403,
                "SAFE_CLOSE_DISABLED",
                "服务端未开启 WEB_ASTRO_ALLOW_SAFE_CLOSE 开关，禁止一键安全平仓",
            )
        if not sw.effective:
            raise HTTPException(503, sw.reason or "网页改卡当前处于只读模式")

        # 2. 幂等键优先检查（支持已确认操作在 45s 后或服务重启后安全回放）
        parsed_tok_for_idem: dict[str, Any] | None = None
        try:
            parsed_tok_for_idem = self._verify_preview_token(req.preview_token)
        except HTTPException:
            parsed_tok_for_idem = None

        existing_op = await self._find_op_by_idempotency_key(req.idempotency_key)
        if existing_op is not None:
            same_binding = (
                str(existing_op["card_id"]) == card_id
                and str(existing_op["session_hash_prefix"]) == session_hash[:8]
                and str(existing_op["kind"]) == "safe_close"
            )
            if same_binding and parsed_tok_for_idem is not None:
                tok_dh = str(parsed_tok_for_idem.get("diff_hash") or "")
                op_dh = str(existing_op.get("diff_hash") or "")
                if op_dh and tok_dh and op_dh != tok_dh:
                    same_binding = False
            if not same_binding:
                raise WebAstroConflictError(
                    409,
                    "IDEMPOTENCY_KEY_MISMATCH",
                    "该幂等键已绑定其他卡片、会话或平仓载荷，严禁复用，请重新预览生成新键",
                    op_id=str(existing_op["id"]),
                )
            st = str(existing_op["status"])
            if st in ("confirmed", "confirmed_by_recheck"):
                return WebAstroCardCommitResponse(
                    ok=True,
                    replayed=True,
                    op_id=str(existing_op["id"]),
                    status=st,  # type: ignore[arg-type]
                    warning="命中幂等回放：该一键安全平仓操作此前已成功提交，未重复写入",
                    card=None,
                )
            if st in ("submitting", "unknown"):
                raise WebAstroConflictError(
                    409,
                    "WRITE_OUTCOME_UNKNOWN",
                    "同幂等键安全平仓操作结果未明，严禁盲重试，请先只读对账",
                    op_id=str(existing_op["id"]),
                )
            raise WebAstroConflictError(
                409,
                "IDEMPOTENCY_KEY_USED",
                f"该幂等键此前已终结（{st}），请重新预览并生成新请求",
                op_id=str(existing_op["id"]),
            )

        client = self._astro_client()
        alert_svc = self._alert_service()
        settings = self._settings()

        # 3. 锁前缓存定位
        try:
            cached_pairs = await client.list_pairs_cached()
        except AstroClientError:
            raise HTTPException(502, "获取 Astro 卡片缓存失败，无法定位卡片") from None
        initial_pair = self._match_pair_strict(cached_pairs, card_id)
        cache_age_ms = compute_pairs_cache_age_ms(client)

        # 4. 完整预检 45s preview_token（置于限流与令牌桶扣减前）
        expected_session_digest = hashlib.sha256(session_hash.encode("utf-8")).hexdigest()[:16]
        tok = parsed_tok_for_idem if parsed_tok_for_idem is not None else self._verify_preview_token(req.preview_token)
        if tok.get("card_id") != card_id:
            raise HTTPException(400, "预览凭证与目标卡片不匹配，请重新预览")
        if tok.get("session") != expected_session_digest:
            raise HTTPException(403, "预览凭证不属于当前登录会话，请重新预览")
        if tok.get("kind") != "safe_close":
            raise HTTPException(400, "预览凭证类型不是一键安全平仓凭证，请重新预览")

        try:
            tok_target = float(tok["target_close_pct"])
            tok_buf = float(tok["slippage_buffer_pct"])
            tok_preview_spread = float(tok["preview_close_spread_pct"])
            tok_qty_a = float(tok["qty_a"])
            tok_qty_b = float(tok["qty_b"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "安全平仓预览凭证缺少关键绑定字段，请重新预览") from None

        if req.safe_close is not None and req.safe_close.slippage_buffer_pct is not None:
            if abs(float(req.safe_close.slippage_buffer_pct) - tok_buf) > 1e-6:
                raise HTTPException(400, "提交滑点保护带与预览凭证不一致，请重新预览")

        req_diff_hash = compute_diff_hash(
            "safe_close",
            None,
            None,
            target_close_pct=tok_target,
            slippage_buffer_pct=tok_buf,
        )
        if tok.get("diff_hash") != req_diff_hash:
            raise HTTPException(400, "安全平仓凭证摘要校验失败，请重新预览")

        now_s = time.time()
        issued_at = float(tok.get("issued_at") or 0.0)
        if now_s - issued_at > SAFE_CLOSE_PREVIEW_TOKEN_TTL_SECONDS:
            cached_card = await self._project_single(initial_pair, cache_age_ms=cache_age_ms)
            raise WebAstroConflictError(
                409,
                "PREVIEW_EXPIRED",
                "安全平仓预览凭证已过期（超过 45 秒），请重新预览",
                card=cached_card,
            )

        # 门禁②（第 1 道）：token 绑定 write_generation
        tok_gen = tok.get("write_generation")
        if type(tok_gen) is not int or tok_gen != self._write_generation:
            cached_card = await self._project_single(initial_pair, cache_age_ms=cache_age_ms)
            raise WebAstroConflictError(
                409,
                "PREVIEW_STALE",
                "写控制代次已变更（曾触发一键只读急停），预览凭证已失效，请重新预览",
                card=cached_card,
            )

        tok_cd = int(tok.get("cooldown") or 0)
        if tok_cd > 0 and (now_s - issued_at) < tok_cd - 0.05:
            remain = max(1, int(round(tok_cd - (now_s - issued_at))))
            raise HTTPException(400, f"服务端冷却尚未结束，请等待 {remain} 秒后再提交")

        if not req.confirm_ack:
            raise HTTPException(400, "一键安全平仓必须勾选确认滑点保护与仅清仓说明")

        tok_level = str(tok.get("risk_level") or "L2")
        tok_card_name = str(tok.get("card_name") or "").strip()
        if tok_level == "L3":
            if (req.confirm_card_name or "").strip() != tok_card_name:
                raise HTTPException(400, f"L3 安全平仓必须准确输入卡片名称「{tok_card_name}」")

        # 5. 门禁⑤预检（unknown 熔断绝不可穿透）
        unresolved_id = await self._unresolved_op_for_card(card_id)
        if unresolved_id is not None:
            raise WebAstroConflictError(
                409,
                "WRITE_OUTCOME_UNKNOWN",
                "该卡片存在未决写操作（unknown），禁止安全平仓，请先点击「同步对账」核实",
                op_id=unresolved_id,
            )

        # 6. 门禁⑦：单卡 30s 冷却 + 全局 3 次/分 + 借用 L0 预留（每 10s 最多 2 枚）
        card_cd_key = f"safe_close_card:{card_id}"
        global_min_key = "safe_close_global_min"
        sdk_10s_key = "safe_close_sdk_10s"
        if not self._rate_limiter.is_allowed(card_cd_key, limit=1, window_seconds=SAFE_CLOSE_CARD_COOLDOWN_SECONDS):
            raise WebAstroConflictError(
                429,
                "SAFE_CLOSE_CARD_COOLDOWN",
                "该卡片刚执行过安全平仓，30 秒冷却期内禁止重复提交",
            )
        if not self._rate_limiter.is_allowed(global_min_key, limit=SAFE_CLOSE_GLOBAL_PER_MIN_LIMIT, window_seconds=60.0):
            raise WebAstroConflictError(
                429,
                "SAFE_CLOSE_GLOBAL_RATE_LIMIT",
                "全局安全平仓频率达到上限（3 次/分钟），请稍后再试",
            )
        borrow_cost = self._sdk_bucket.borrow_needed(2)
        if borrow_cost > 0:
            if not self._rate_limiter.is_allowed(
                sdk_10s_key,
                limit=SAFE_CLOSE_L0_BORROW_10S_TOKENS,
                window_seconds=10.0,
                cost=borrow_cost,
            ):
                raise HTTPException(429, "安全平仓 10 秒借用 L0 预留令牌额度已满（上限 2 枚/10s），请稍后再试")
            if not self._sdk_bucket.acquire(2, is_l0=True):
                raise HTTPException(429, "Astro 接口配额繁忙，请稍后再试")
            self._rate_limiter.record(sdk_10s_key, window_seconds=10.0, cost=borrow_cost)
        else:
            if not self._sdk_bucket.acquire(2, is_l0=False):
                raise HTTPException(429, "Astro 接口配额繁忙，请稍后再试")

        locked_keys = self._pair_lock_keys(initial_pair)
        gen_before_lock = int(tok_gen)
        op_id = f"op_{uuid4().hex[:16]}"
        card_name = tok_card_name
        final_status: Any = "confirmed"
        final_pair_for_projection: dict[str, Any]
        diff_dicts: list[dict[str, Any]]
        risk_level_for_notice = tok_level
        pair_symbol_for_tracker = ""

        # 7. 锁内无缓存复核与单次原子写入
        async with AsyncExitStack() as stack:
            for key in locked_keys:
                await stack.enter_async_context(alert_svc.pair_lock(key))

            # 门禁②（第 2 道）：锁内 fetch 前复核
            sw_in_lock = await self.switch_status()
            if not sw_in_lock.safe_close_effective or self._write_generation != gen_before_lock:
                raise HTTPException(503, "安全平仓已在锁内被「一键只读」或开关变更中断，未向 Astro 发送写请求")

            try:
                live_pairs = await client.list_pairs()
            except AstroClientError:
                raise HTTPException(502, "锁内读取 Astro 最新卡片状态失败，已中止安全平仓") from None
            pair = self._match_pair_strict(live_pairs, card_id)
            card_name = str(pair["name"]).strip()
            unresolved_in_lock = await self._unresolved_op_for_card(card_id)
            fresh_card = await self._project_single(pair, cache_age_ms=0, unresolved_op_id=unresolved_in_lock)
            pair_symbol_for_tracker = fresh_card.symbol_a or fresh_card.symbol_b or card_name

            fresh_keys = self._pair_lock_keys(pair)
            if fresh_keys != locked_keys:
                raise WebAstroConflictError(
                    409,
                    "CARD_IDENTITY_CHANGED",
                    "卡片路由标识在排队期间已变化，已中止安全平仓，请重新预览",
                    card=fresh_card,
                )

            # TOCTOU ①：配置指纹
            current_fp = config_fingerprint(pair)
            if tok.get("fp") != current_fp:
                raise WebAstroConflictError(
                    409,
                    "CONFIG_CONFLICT",
                    "远端卡片参数或开关在预览后已发生变更，请查看最新快照后重新预览",
                    card=fresh_card,
                )

            # TOCTOU ②：严格物理持仓复核（已归零 → ALREADY_CLOSED_TO_ZERO 绝不重开卡；单腿 → 硬拒）
            eligible_now, code_now, reason_now, sc_imbalance_now = check_safe_close_eligibility(
                pair,
                mark_price_a=fresh_card.mark_price_a,
                mark_price_b=fresh_card.mark_price_b,
            )
            if not eligible_now:
                if code_now == "CARD_HAS_NO_POSITION":
                    raise WebAstroConflictError(
                        409,
                        "ALREADY_CLOSED_TO_ZERO",
                        "卡片双腿持仓已归零，已中止安全平仓且绝不重新开启卡片",
                        card=fresh_card,
                    )
                raise WebAstroConflictError(409, code_now, reason_now, card=fresh_card)

            # TOCTOU ③：任一腿持仓量变化 >5%
            live_qty_a = float(abs(parse_finite_decimal(pair.get("aExPosition")) or 0))
            live_qty_b = float(abs(parse_finite_decimal(pair.get("bExPosition")) or 0))
            if (
                tok_qty_a <= 0
                or tok_qty_b <= 0
                or abs(live_qty_a - tok_qty_a) / tok_qty_a > SAFE_CLOSE_QTY_DRIFT_RATIO
                or abs(live_qty_b - tok_qty_b) / tok_qty_b > SAFE_CLOSE_QTY_DRIFT_RATIO
            ):
                raise WebAstroConflictError(
                    409,
                    "POSITION_CHANGED",
                    "持仓数量在预览后发生超过 5% 变化，已中止安全平仓，请重新预览",
                    card=fresh_card,
                )

            # TOCTOU ④：行情新鲜度复核
            if (
                fresh_card.close_spread_now is None
                or fresh_card.stale
                or (
                    fresh_card.snapshot_age_s is not None
                    and fresh_card.snapshot_age_s > SAFE_CLOSE_SNAPSHOT_MAX_AGE_SECONDS
                )
            ):
                raise WebAstroConflictError(
                    409,
                    "MARKET_DATA_STALE_FOR_SAFE_CLOSE",
                    "实时行情缺失或陈旧（>15s），已中止安全平仓",
                    card=fresh_card,
                )

            # TOCTOU ⑤：双向价差漂移复核（逆向逼穿保护带 OR 有利回落超 max(1.0, 2Δ)）
            live_spread = float(fresh_card.close_spread_now)
            adverse_drifted = live_spread > (tok_target - 0.02)
            favorable_drifted = live_spread < (tok_preview_spread - max(1.0, 2.0 * tok_buf))
            if adverse_drifted or favorable_drifted:
                drift_msg = (
                    f"盘口平仓价差已漂移至 {live_spread:+.2f}%（预览 {tok_preview_spread:+.2f}%，保护带目标 {tok_target:+.2f}%），"
                    + ("已逼近或穿透保护带，请重新预览！" if adverse_drifted else "已大幅有利回落，请重新预览以省去无谓滑点！")
                )
                raise WebAstroConflictError(
                    409,
                    "SPREAD_DRIFTED_REPREVIEW",
                    drift_msg,
                    card=fresh_card,
                )

            # TOCTOU ⑥：锁内三账本复核
            if unresolved_in_lock is not None:
                raise WebAstroConflictError(
                    409,
                    "WRITE_OUTCOME_UNKNOWN",
                    "该卡片存在未决写操作（unknown），禁止安全平仓，请先点击「同步对账」核实",
                    card=fresh_card,
                    op_id=unresolved_in_lock,
                )
            draft_conflict = self._check_draft_conflict_for_delete(card_id, pair, action_label="安全平仓")
            if draft_conflict is not None:
                raise WebAstroConflictError(409, draft_conflict[0], draft_conflict[1], card=fresh_card)
            if await self._has_unresolved_attempt(pair):
                raise WebAstroConflictError(
                    409,
                    "ATTEMPT_UNRESOLVED",
                    "同路由存在未决建卡尝试（pending/unknown），已中止安全平仓",
                    card=fresh_card,
                )

            # TOCTOU ⑦：锁内 SF/FS/SS 现货退路限价墙复核
            spot_probe_unknown_now, spot_probe_reason_now = await self._check_spot_exit_gate_for_safe_close(
                pair, fresh_card
            )

            updated_pair, diff, _ = prepare_web_mutation(
                pair,
                "safe_close",
                target_close_pct=tok_target,
                max_leverage=int(settings.effective_web_astro_max_leverage),
            )
            eval_res = evaluate_web_risk(
                pair,
                updated_pair,
                fresh_card,
                "safe_close",
                diff,
                large_cap_usdt=float(settings.web_astro_large_cap_usdt),
                allow_enable_live=bool(settings.web_astro_allow_enable_live),
                slippage_buffer_pct=tok_buf,
                safe_close_leg_imbalance=sc_imbalance_now,
                spot_exit_probe_unknown=spot_probe_unknown_now,
                spot_exit_probe_reason=spot_probe_reason_now,
            )

            # 防风险升级穿透
            tok_flags = set(tok.get("risk_flag_codes") or ())
            new_flags = set(eval_res.risk_flag_codes) - tok_flags
            if new_flags or RISK_ORDER[eval_res.risk_level] > RISK_ORDER.get(tok_level, 0):  # type: ignore[arg-type]
                raise WebAstroConflictError(
                    409,
                    "RISK_ESCALATED",
                    "锁内实时风险评估在预览后升级，请重新预览确认",
                    card=fresh_card,
                )
            if eval_res.requires_card_name and (req.confirm_card_name or "").strip() != card_name:
                raise HTTPException(400, f"L3 安全平仓必须准确输入卡片名称「{card_name}」")

            # 复核单卡 30s 与全局 3/min 并记录（置于全部业务冲突检验之后）
            if not self._rate_limiter.is_allowed(card_cd_key, limit=1, window_seconds=SAFE_CLOSE_CARD_COOLDOWN_SECONDS):
                raise WebAstroConflictError(
                    429,
                    "SAFE_CLOSE_CARD_COOLDOWN",
                    "该卡片刚执行过安全平仓，30 秒冷却期内禁止重复提交",
                    card=fresh_card,
                )
            if not self._rate_limiter.is_allowed(global_min_key, limit=SAFE_CLOSE_GLOBAL_PER_MIN_LIMIT, window_seconds=60.0):
                raise WebAstroConflictError(
                    429,
                    "SAFE_CLOSE_GLOBAL_RATE_LIMIT",
                    "全局安全平仓频率达到上限（3 次/分钟），请稍后再试",
                    card=fresh_card,
                )

            before_fp = current_fp
            after_fp = config_fingerprint(updated_pair)
            diff_dicts = [item.model_dump(mode="json") for item in diff]
            risk_level_for_notice = eval_res.risk_level

            # 写前落盘 submitting（shield 保护）
            await asyncio.shield(
                self._insert_submitting_op(
                    op_id=op_id,
                    idempotency_key=req.idempotency_key,
                    source="web",
                    session_hash=session_hash,
                    client_ip=client_ip,
                    browser_label=browser_label,
                    card_id=card_id,
                    card_name=card_name,
                    pair_type=str(pair.get("type") or ""),
                    kind="safe_close",
                    risk_level=eval_res.risk_level,
                    risk_flag_codes=eval_res.risk_flag_codes,
                    holding_at_write=True,
                    diff=diff_dicts,
                    diff_hash=req_diff_hash,
                    before_fp=before_fp,
                    after_fp=after_fp,
                )
            )

            # 门禁②（第 3 道）：紧贴 update_pair 前一刻最终核验 write_generation 与开关
            sw_final_gate = await self.switch_status()
            if not sw_final_gate.safe_close_effective or self._write_generation != gen_before_lock:
                await asyncio.shield(
                    self._update_op_status(
                        op_id,
                        "not_applied",
                        error_code="ABORTED_BY_READONLY",
                        message="安全平仓最终门禁检测到已降级只读或关闭开关，已中止且未向 Astro 发出写请求",
                    )
                )
                raise HTTPException(503, "安全平仓已在发出前被「一键只读」中断，未向 Astro 发送写请求")

            self._rate_limiter.record(card_cd_key, window_seconds=SAFE_CLOSE_CARD_COOLDOWN_SECONDS)
            self._rate_limiter.record(global_min_key, window_seconds=60.0)

            # 单次原子调用 update_pair（按官方 SDK 规范化载荷，写后强制只读回查）
            outbound_pair = normalize_astro_update_payload(updated_pair)
            final_pair_for_projection = updated_pair
            update_succeeded = False
            try:
                await client.update_pair(outbound_pair)
                update_succeeded = True
            except AstroClientError as exc:
                is_rejected = exc.explicitly_rejected or (
                    type(exc.astro_code) is int and exc.astro_code != 0
                )
                if is_rejected:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "failed",
                            error_code=f"ASTRO_HTTP_{exc.status_code}",
                            message="Astro 上游拒绝安全平仓更新（未发生变更）",
                        )
                    )
                    raise HTTPException(502, "Astro 上游拒绝安全平仓更新（未发生变更）") from None
                try:
                    matched_pair = await self._recheck_after_ambiguous_error(client, card_id, after_fp)
                except asyncio.CancelledError:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="RECHECK_CANCELLED",
                            message="安全平仓异常后回查被取消，结果未明，禁止盲重试",
                        )
                    )
                    raise
                if matched_pair is not None:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "confirmed_by_recheck",
                            message="安全平仓响应异常，锁内只读回查确认 5 项原子配置已生效",
                        )
                    )
                    final_status = "confirmed_by_recheck"
                    final_pair_for_projection = matched_pair
                else:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="WRITE_OUTCOME_UNKNOWN",
                            message="Astro 上游通信超时或响应异常，安全平仓结果未明，禁止盲重试",
                        )
                    )
                    raise WebAstroConflictError(
                        409,
                        "WRITE_OUTCOME_UNKNOWN",
                        "Astro 上游通信异常或超时，安全平仓结果未明（禁止盲重试），请点击「同步对账」核实",
                        op_id=op_id,
                    ) from None
            except asyncio.CancelledError:
                await asyncio.shield(
                    self._update_op_status(
                        op_id,
                        "unknown",
                        error_code="REQUEST_CANCELLED",
                        message="安全平仓请求被中途取消，结果未明，禁止盲重试",
                    )
                )
                raise
            except Exception:
                try:
                    matched_pair = await self._recheck_after_ambiguous_error(client, card_id, after_fp)
                except asyncio.CancelledError:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="RECHECK_CANCELLED",
                            message="安全平仓异常后回查被取消，结果未明，禁止盲重试",
                        )
                    )
                    raise
                if matched_pair is not None:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "confirmed_by_recheck",
                            message="安全平仓遇网络异常，锁内只读回查确认 5 项原子配置已生效",
                        )
                    )
                    final_status = "confirmed_by_recheck"
                    final_pair_for_projection = matched_pair
                else:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="WRITE_OUTCOME_UNKNOWN",
                            message="安全平仓发生未知异常，结果未明，禁止盲重试",
                        )
                    )
                    raise WebAstroConflictError(
                        409,
                        "WRITE_OUTCOME_UNKNOWN",
                        "Astro 上游通信异常或超时，安全平仓结果未明（禁止盲重试），请点击「同步对账」核实",
                        op_id=op_id,
                    ) from None

            pending_sc_anomaly_exc: WebAstroConflictError | None = None
            pending_sc_anomaly_notice: tuple[str, str] | None = None
            if update_succeeded:
                try:
                    remote_pair, recheck_err = await self._recheck_after_update_success(client, card_id)
                except asyncio.CancelledError:
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="RECHECK_CANCELLED",
                            message="安全平仓写后回查被取消，结果未明，禁止盲重试",
                        )
                    )
                    raise
                if remote_pair is None:
                    detail = (
                        f"Astro 返回成功但安全平仓写后回查失败（{recheck_err}），结果未明（禁止盲重试），"
                        "请点击「同步对账」核实真实状态"
                    )
                    await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "unknown",
                            error_code="WRITE_OUTCOME_UNKNOWN",
                            message=detail,
                        )
                    )
                    pending_sc_anomaly_notice = (
                        f"⚠️ 安全平仓结果未明：{card_name}",
                        f"写后回查失败（{recheck_err}），禁止盲重试，请立即核实仓位与卡片状态",
                    )
                    pending_sc_anomaly_exc = WebAstroConflictError(
                        409,
                        "WRITE_OUTCOME_UNKNOWN",
                        detail,
                        op_id=op_id,
                    )
                else:
                    target_keys = [str(d.get("astro_key") or "") for d in diff_dicts if d.get("astro_key")]
                    mismatches = find_astro_update_mismatches(updated_pair, remote_pair, target_keys=target_keys)
                    if mismatches:
                        mismatch_text = "；".join(mismatches)
                        detail = f"Astro 接口返回成功但安全平仓配置未生效或被上游改写：{mismatch_text}，请前往 Astro 后台核查"
                        await asyncio.shield(
                            self._update_op_status(
                                op_id,
                                "failed",
                                error_code="ASTRO_SILENT_REVERT",
                                message=detail,
                            )
                        )
                        audit_logger.warning(
                            "web_astro_safe_close_silent_revert op_id=%s card_id=%s detail=%s",
                            op_id,
                            card_id,
                            mismatch_text,
                        )
                        unresolved_after = await self._unresolved_op_for_card(card_id)
                        fresh_card = await self._project_single(
                            remote_pair,
                            cache_age_ms=0,
                            unresolved_op_id=unresolved_after,
                        )
                        pending_sc_anomaly_notice = (
                            f"⚠️ 安全平仓未生效/被上游改写：{card_name}",
                            f"{mismatch_text}，请立即前往 Astro 后台核查持仓状态",
                        )
                        pending_sc_anomaly_exc = WebAstroConflictError(
                            409,
                            "ASTRO_SILENT_REVERT",
                            detail,
                            card=fresh_card,
                            op_id=op_id,
                        )
                    else:
                        final_pair_for_projection = remote_pair
                        await asyncio.shield(
                            self._update_op_status(op_id, "confirmed", message="已单次原子提交安全平仓并回查确认")
                        )
                        final_status = "confirmed"

        if pending_sc_anomaly_exc is not None:
            if pending_sc_anomaly_notice is not None:
                await asyncio.shield(
                    self._emit_external_notice(
                        title=pending_sc_anomaly_notice[0],
                        body=pending_sc_anomaly_notice[1],
                        card_id=card_id,
                        card_name=card_name,
                        send_push=True,
                    )
                )
            raise pending_sc_anomaly_exc

        # 8. 锁外注册平仓后追踪 + 审计与手机急推
        guardian = getattr(self.state, "position_guardian", None)
        reg_fn = getattr(guardian, "register_safe_close", None)
        if callable(reg_fn):
            try:
                reg_fn(
                    card_id=card_id,
                    card_name=card_name,
                    symbol=pair_symbol_for_tracker,
                    target_close_pct=tok_target,
                    op_id=op_id,
                )
            except Exception:  # noqa: BLE001
                logger.debug("register_safe_close hook failed", exc_info=False)

        audit_logger.info(
            "web_astro_safe_close op_id=%s card_id=%s level=%s target=%+.4f buf=%.2f status=%s",
            op_id,
            card_id,
            risk_level_for_notice,
            tok_target,
            tok_buf,
            final_status,
        )
        await self._emit_external_notice(
            title=f"一键安全平仓：{card_name}",
            body=f"[{risk_level_for_notice}] 仅清仓保护带 {tok_target:+.2f}%（+{tok_buf:.2f}%），已双重锁禁开（来源：{browser_label or 'web'}）",
            card_id=card_id,
            card_name=card_name,
            send_push=True,
        )

        unresolved_after = await self._unresolved_op_for_card(card_id)
        projected = await self._project_single(
            final_pair_for_projection,
            cache_age_ms=0,
            unresolved_op_id=unresolved_after,
        )
        return WebAstroCardCommitResponse(
            ok=True,
            replayed=False,
            op_id=op_id,
            status=final_status,
            warning=None,
            card=projected,
        )

    async def _recheck_delete_after_ambiguous_error(
        self,
        client: Any,
        card_id: str,
        *,
        before_total_cards: int,
    ) -> bool:
        """删卡响应异常后锁内单次 2s 只读回查；含瞬态空列表防护，绝不重发删卡请求。"""
        try:
            pairs = await asyncio.wait_for(client.list_pairs(), timeout=RECHECK_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        if before_total_cards >= 2 and len(pairs) == 0:
            return False
        return not any(p.get("id") == card_id for p in pairs)

    async def _recheck_after_update_success(
        self,
        client: Any,
        card_id: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """update_pair 返回 code=0 后强制锁内无缓存只读回查真实远端快照。"""
        try:
            pairs = await asyncio.wait_for(client.list_pairs(), timeout=RECHECK_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            return None, "回查请求失败或超时"
        matches = [p for p in pairs if p.get("id") == card_id]
        if len(matches) == 0:
            return None, "远端未找到目标卡片"
        if len(matches) > 1:
            return None, "远端出现重复卡片 ID"
        return matches[0], ""

    async def _recheck_after_ambiguous_error(
        self,
        client: Any,
        card_id: str,
        after_fp: str,
    ) -> dict[str, Any] | None:
        """锁内单次 2s 短超时只读回查，绝不重发写请求。"""
        try:
            pairs = await asyncio.wait_for(client.list_pairs(), timeout=RECHECK_TIMEOUT_SECONDS)
        except Exception:
            return None
        matches = [p for p in pairs if p.get("id") == card_id]
        if len(matches) != 1:
            return None
        if config_fingerprint(matches[0]) == after_fp:
            return matches[0]
        return None

    async def reconcile_op(self, op_id: str, *, session_hash: str) -> WebAstroCardReconcileResponse:
        """只读三态对账（confirmed / not_applied / diverged），仅允许未决状态，绝不向 Astro 发送写请求。"""
        with astro_cards_write_guard():
            self._clear_list_cache()
            return await self._reconcile_op_inner(op_id, session_hash=session_hash)

    async def _reconcile_op_inner(self, op_id: str, *, session_hash: str) -> WebAstroCardReconcileResponse:
        if not self._rate_limiter.admit(f"reconcile:{session_hash}", limit=10, window_seconds=60.0):
            raise HTTPException(429, "对账请求过于频繁，请稍后再试（上限 10 次/分钟）")

        async with self._db_lock:
            async with self.db.execute("SELECT * FROM astro_card_ops WHERE id=?", (op_id,)) as cursor:
                row = await cursor.fetchone()
        if row is None:
            raise HTTPException(404, "未找到对应的操作记录")
        op = dict(row)
        if op["status"] not in ("submitting", "unknown"):
            raise HTTPException(409, f"操作记录已终结（{op['status']}），禁止重复对账改写历史审计")
        card_id = str(op["card_id"] or "")
        if not card_id:
            raise HTTPException(400, "该操作记录不对应具体卡片，无需对账")

        client = self._astro_client()
        alert_svc = self._alert_service()
        # 对账使用常规配额，严禁占用 L0 紧急刹车预留令牌
        if not self._sdk_bucket.acquire(1, is_l0=False):
            raise HTTPException(429, "Astro 配额繁忙，请稍后再对账")

        lock_pair_stub = {"id": card_id, "name": op["card_name"], "type": op["pair_type"] or "FF"}
        keys = self._pair_lock_keys(lock_pair_stub)
        async with AsyncExitStack() as stack:
            for key in keys:
                await stack.enter_async_context(alert_svc.pair_lock(key))
            # 进锁后复核 op 状态：防止等锁期间原 commit 已终结为 confirmed/failed，避免改写历史审计
            async with self._db_lock:
                async with self.db.execute("SELECT status FROM astro_card_ops WHERE id=?", (op_id,)) as cursor:
                    fresh_row = await cursor.fetchone()
            if fresh_row is None or str(fresh_row["status"]) not in ("submitting", "unknown"):
                cur_st = str(fresh_row["status"]) if fresh_row is not None else "missing"
                raise HTTPException(409, f"操作记录在排队期间已终结（{cur_st}），无需重复对账")
            try:
                pairs = await client.list_pairs()
            except AstroClientError:
                raise HTTPException(502, "对账读取 Astro 最新状态失败，请稍后重试") from None
            if op["kind"] == "delete":
                del_status, del_msg, del_pair, del_flag = await self._reconcile_delete_in_lock(op, pairs)
            else:
                del_status = del_msg = del_pair = del_flag = None
                matches = [p for p in pairs if p.get("id") == card_id]
                if len(matches) != 1:
                    updated_rows = await asyncio.shield(
                        self._update_op_status(
                            op_id,
                            "diverged",
                            error_code="CARD_NOT_FOUND_ON_RECONCILE",
                            message="对账时远端未找到唯一匹配卡片，已标为 diverged 解除阻塞，请核查 Astro 后台",
                            expected_statuses=("submitting", "unknown"),
                        )
                    )
                    if updated_rows == 0:
                        raise HTTPException(409, "操作记录已终结，拒绝覆盖历史审计")
                    return WebAstroCardReconcileResponse(
                        op_id=op_id,
                        card_id=card_id,
                        status="diverged",
                        message="远端未找到唯一匹配卡片，已标记为状态分歧（diverged）",
                        card=None,
                    )
                pair = matches[0]
                current_fp = config_fingerprint(pair)
                before_fp = str(op["before_fp"] or "")
                after_fp = str(op["after_fp"] or "")
                if after_fp and current_fp == after_fp:
                    result_status: Any = "confirmed"
                    msg = "只读对账确认：远端配置与目标指纹完全一致（已生效）"
                elif before_fp and current_fp == before_fp:
                    result_status = "not_applied"
                    msg = "只读对账确认：远端仍保持修改前指纹（未生效），已解除阻塞闸门"
                else:
                    result_status = "diverged"
                    msg = "只读对账发现：远端指纹既非修改前也非目标值（可能已被其他端改动），已解除阻塞，请以最新快照为准重新预览"
                updated_rows = await asyncio.shield(
                    self._update_op_status(
                        op_id,
                        result_status,
                        message=msg,
                        expected_statuses=("submitting", "unknown"),
                    )
                )
                if updated_rows == 0:
                    raise HTTPException(409, "操作记录已终结，拒绝覆盖历史审计")

        if del_status is not None:
            projected_del: WebAstroCard | None = None
            if del_pair is not None:
                unresolved_after = await self._unresolved_op_for_card(card_id)
                projected_del = await self._project_single(
                    del_pair, cache_age_ms=0, unresolved_op_id=unresolved_after
                )
            return WebAstroCardReconcileResponse(
                op_id=op_id,
                card_id=card_id,
                status=del_status,
                message=del_msg,
                card=projected_del,
                deleted=bool(del_flag),
            )

        unresolved_after = await self._unresolved_op_for_card(card_id)
        projected = await self._project_single(pair, cache_age_ms=0, unresolved_op_id=unresolved_after)

        if op["kind"] == "safe_close":
            guardian = getattr(self.state, "position_guardian", None)
            if guardian is not None:
                if result_status == "diverged":
                    div_fn = getattr(guardian, "notify_safe_close_diverged", None)
                    if callable(div_fn):
                        try:
                            await div_fn(
                                card_id=card_id,
                                card_name=str(op.get("card_name") or projected.name),
                                op_id=op_id,
                                symbol=projected.symbol_a or projected.symbol_b or projected.name,
                            )
                        except Exception:  # noqa: BLE001
                            logger.debug("notify_safe_close_diverged failed", exc_info=False)
                elif result_status == "confirmed":
                    reg_fn = getattr(guardian, "register_safe_close", None)
                    if callable(reg_fn) and getattr(guardian, "get_active_safe_close", lambda _: None)(card_id) is None:
                        try:
                            reg_fn(
                                card_id=card_id,
                                card_name=str(op.get("card_name") or projected.name),
                                symbol=projected.symbol_a or projected.symbol_b or projected.name,
                                target_close_pct=float(projected.close_condition_pct or 0.0),
                                op_id=op_id,
                            )
                        except Exception:  # noqa: BLE001
                            logger.debug("reconcile register_safe_close failed", exc_info=False)

        return WebAstroCardReconcileResponse(
            op_id=op_id,
            card_id=card_id,
            status=result_status,
            message=msg,
            card=projected,
        )

    async def _reconcile_delete_in_lock(
        self,
        op: dict[str, Any],
        pairs: list[dict[str, Any]],
    ) -> tuple[Any, str, dict[str, Any] | None, bool]:
        """删卡反转三态只读对账（在锁内基于无缓存 pairs 判定并落盘；含瞬态空列表防护）。"""
        op_id = str(op["id"])
        card_id = str(op["card_id"] or "")
        # Fail-Closed：若 diff_json 缺失或损坏无法读取 before_total_cards，按 >=2 处理防空列表假阳性确认
        before_total_cards = 2
        try:
            parsed_diff = json.loads(op.get("diff_json") or "[]")
            if isinstance(parsed_diff, list) and parsed_diff and isinstance(parsed_diff[0], dict):
                btc = parsed_diff[0].get("before_total_cards")
                if type(btc) is int and btc >= 0:
                    before_total_cards = btc
        except ValueError:
            before_total_cards = 2

        if before_total_cards >= 2 and len(pairs) == 0:
            raise WebAstroConflictError(
                409,
                "RECONCILE_INCONCLUSIVE",
                "对账时远端返回异常空列表，无法安全确认删卡结果（op 保持未决），请稍后重试",
                op_id=op_id,
            )

        matches = [p for p in pairs if p.get("id") == card_id]
        if len(matches) == 0:
            msg = "只读对账确认：远端已不存在该卡片（永久删除已生效）"
            updated_rows = await asyncio.shield(
                self._update_op_status(
                    op_id,
                    "confirmed",
                    message=msg,
                    expected_statuses=("submitting", "unknown"),
                )
            )
            if updated_rows == 0:
                raise HTTPException(409, "操作记录已终结，拒绝覆盖历史审计")
            return "confirmed", msg, None, True

        if len(matches) > 1:
            msg = "对账发现远端存在重复卡片 ID，已标为状态分歧（diverged），请核查 Astro 后台"
            updated_rows = await asyncio.shield(
                self._update_op_status(
                    op_id,
                    "diverged",
                    error_code="DUPLICATE_CARD_ID_ON_RECONCILE",
                    message=msg,
                    expected_statuses=("submitting", "unknown"),
                )
            )
            if updated_rows == 0:
                raise HTTPException(409, "操作记录已终结，拒绝覆盖历史审计")
            return "diverged", msg, None, False

        pair = matches[0]
        current_fp = config_fingerprint(pair)
        before_fp = str(op.get("before_fp") or "")
        zero_pos = verify_strict_zero_position(pair)
        if before_fp and current_fp == before_fp and zero_pos:
            result_status: Any = "not_applied"
            msg = "只读对账确认：远端卡片仍在且配置指纹未变、持仓严格为零（删除未生效），已解除阻塞"
        else:
            result_status = "diverged"
            msg = "只读对账发现：远端卡片仍在但配置指纹已变或持仓非零/未核实，已标为状态分歧（diverged）"

        updated_rows = await asyncio.shield(
            self._update_op_status(
                op_id,
                result_status,
                message=msg,
                expected_statuses=("submitting", "unknown"),
            )
        )
        if updated_rows == 0:
            raise HTTPException(409, "操作记录已终结，拒绝覆盖历史审计")
        return result_status, msg, pair, False

    async def list_ops(
        self,
        *,
        limit: int = 50,
        card_id: str | None = None,
        status: str | None = None,
    ) -> WebAstroCardOpsResponse:
        bounded_limit = max(1, min(int(limit), 200))
        clauses: list[str] = []
        params: list[Any] = []
        if card_id:
            clauses.append("card_id=?")
            params.append(card_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM astro_card_ops {where_sql} ORDER BY created_at_ms DESC LIMIT ?"
        params.append(bounded_limit)
        async with self._db_lock:
            async with self.db.execute(sql, tuple(params)) as cursor:
                rows = [dict(r) for r in await cursor.fetchall()]

        ops: list[WebAstroCardOpRecord] = []
        for r in rows:
            try:
                flags = json.loads(r["risk_flag_codes"]) if r["risk_flag_codes"] else []
            except ValueError:
                flags = []
            try:
                diff = json.loads(r["diff_json"]) if r["diff_json"] else []
            except ValueError:
                diff = []
            ops.append(
                WebAstroCardOpRecord(
                    id=str(r["id"]),
                    idempotency_key=str(r["idempotency_key"]),
                    created_at_ms=int(r["created_at_ms"]),
                    updated_at_ms=int(r["updated_at_ms"]),
                    source=r["source"],
                    session_hash_prefix=str(r["session_hash_prefix"]),
                    client_ip=str(r["client_ip"]),
                    browser_label=str(r["browser_label"]),
                    card_id=str(r["card_id"]),
                    card_name=str(r["card_name"]),
                    pair_type=str(r["pair_type"]),
                    kind=r["kind"],
                    risk_level=str(r["risk_level"]),
                    risk_flag_codes=flags if isinstance(flags, list) else [],
                    holding_at_write=bool(r["holding_at_write"]),
                    diff=diff if isinstance(diff, list) else [],
                    before_fp=str(r["before_fp"]),
                    after_fp=str(r["after_fp"]),
                    status=r["status"],
                    error_code=str(r["error_code"]),
                    message=str(r["message"]),
                )
            )
        return WebAstroCardOpsResponse(ops=ops, total_returned=len(ops))

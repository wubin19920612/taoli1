"""期权雷达二期 M3 后台监控调度服务（两阶段解耦、受限并发、统一排序投递与乐观锁幂等）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import InvalidOperation
from math import isfinite
from typing import Any, Literal
from uuid import uuid4

import httpx
from pydantic import ValidationError

from app.db.options_monitor_repo import (
    OptionsMonitorRateLimitError,
    OptionsMonitorRepository,
)
from app.models.options_arb import PerpLegSummary
from app.models.options_monitor import (
    MAX_SQLITE_INT64,
    TEST_NOTIFY_COOLDOWN_SECONDS,
    AlertChannel,
    AlertSeverity,
    DeliveryStatus,
    OptionsAlertEventCreate,
    OptionsMonitorSettings,
    OptionsMonitorStateRecord,
    OptionsMonitorStatusResponse,
    OptionsPositionCreate,
    OptionsPositionRecord,
    OptionsPositionValuation,
    OptionsTestNotifyResponse,
    RegimeShiftRuleParams,
    is_in_quiet_hours_utc8,
    severity_rank,
)
from app.models.options_put import ChainSnapshot
from app.runtime.supervisor import beat
from app.services.feishu import FeishuNotifier
from app.services.options.cache import OptionsPutService
from app.services.options.monitor_engine import (
    DAY_MS,
    HOUR_MS,
    MAX_CHAIN_AGE_MS,
    MAX_FUNDING_AGE_MS,
    MAX_FUTURE_SKEW_MS,
    _check_chain_freshness,
    _format_utc8_time,
    advance_obs_watermark,
    encode_event_payload,
    evaluate_position_market_triggers,
    evaluate_rule,
    format_obs_watermarks,
    parse_obs_timestamps,
    plan_fetch_requirements,
    plan_position_expiry_action,
    position_requires_market_data,
    valuate_position,
    valuate_position_with_exact,
)
from app.services.options.providers.volatility import VolatilityBenchmarkSnapshot
from app.services.options.radar_service import OptionsRadarService

MONITOR_TASK_NAME = "options-radar-monitor"
PRUNE_INTERVAL_MS = DAY_MS
MAX_FETCH_CONCURRENCY = 2
MAX_OVERALL_FETCH_TIMEOUT_SECONDS = 25.0
_POSITION_MARKET_TRIGGER_KINDS: tuple[str, ...] = (
    "take_profit",
    "stop_loss",
    "itm_risk",
    "high_delta",
)
# 逐条评估异常隔离集合：仅捕获可预期的数据/算术异常，绝不捕获 CancelledError 或基础设施异常。
_ISOLATED_EVAL_ERRORS = (
    ValueError,
    ArithmeticError,
    InvalidOperation,
    KeyError,
    TypeError,
    LookupError,
)
# 仅对可明确证明未送达的 4xx 客户端拒收码（排除 429 限流）标记 failed；其余默认 delivery_unknown。
_DEFINITIVE_REJECT_HTTP_CODES: frozenset[int] = frozenset({400, 401, 403, 404, 422})
_HTTP_STATUS_RE = re.compile(r"\bhttp\s+(\d{3})\b", re.IGNORECASE)
_FEISHU_CODE_RE = re.compile(r"\bcode=([^\s,;]+)", re.IGNORECASE)
_REQUEST_FAILED_TYPE_RE = re.compile(r"request failed:\s*([A-Za-z0-9_]+)", re.IGNORECASE)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _ChannelTrackMeta:
    """持久化于 `:meta` 后代状态行的单调高水位与分通道指纹/摘要追踪。"""

    revision: int = 0
    watermarks: dict[str, int] = field(default_factory=dict)
    last_live_obs_key: str = ""
    last_shadow_obs_key: str = ""
    last_live_digest: str = ""
    last_shadow_digest: str = ""


@dataclass(slots=True)
class _PendingClaim:
    """全轮统一按严重度排队、领用前实时复核并按需渲染正文的轻量候选项。"""

    kind: Literal["pos_expired", "pos_dte", "rule", "pos_market"]
    severity: AlertSeverity
    is_expiry: bool
    last_sent_at_ms: int
    seq: int
    source_id: str
    expected_revision: int
    exchange: str
    underlying: str
    symbol: str
    trigger_kind: str
    title: str
    payload: dict[str, Any]
    render_message: Callable[[int], str]
    cooldown_minutes: int
    pos_expiry_ms: int | None = None
    milestone_hours: int | None = None
    state_key: str = ""
    existing_state: OptionsMonitorStateRecord | None = None
    expected_state_version: int = 0
    new_streak: int = 0
    obs_key: str = ""
    digest: str = ""
    next_watermarks: dict[str, int] = field(default_factory=dict)
    meta: _ChannelTrackMeta | None = None
    meta_state: OptionsMonitorStateRecord | None = None
    trigger_on_change_only: bool = False
    source_timestamps_ms: tuple[int, ...] = ()
    funding_as_of_ms: int | None = None
    allow_perp_future_skew: bool = False


def _is_definitive_non_delivery_error(exc: BaseException) -> bool:
    """保守分类飞书投递错误：默认归类 delivery_unknown，仅可明确证明未送达时返回 True。"""
    seen: set[int] = set()
    cur: BaseException | None = exc
    for _ in range(8):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))

        # 超时、网络与协议中断结果一律未知，绝不标记 failed 或触发盲重发。
        if isinstance(
            cur,
            (
                TimeoutError,
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
            ),
        ):
            return False

        # 本地参数/URL/协议明确不合法：请求尚未发出即可证明未送达。
        if isinstance(cur, (ValueError, httpx.InvalidURL, httpx.UnsupportedProtocol)):
            return True

        # HTTPStatusError：仅 400/401/403/404/422 明确拒收；429 与 5xx 一律保留 delivery_unknown。
        if isinstance(cur, httpx.HTTPStatusError):
            resp = getattr(cur, "response", None)
            status_code = getattr(resp, "status_code", None)
            return isinstance(status_code, int) and status_code in _DEFINITIVE_REJECT_HTTP_CODES

        # 其他未知 RequestError / OSError 保守视为未知。
        if isinstance(cur, (httpx.RequestError, OSError)):
            return False

        # FeishuNotifier 包装后的 RuntimeError：仅识别明确未配置、明确本地 URL/协议错误、
        # 明确 4xx 拒收码（非 429）或飞书非零业务拒收码。
        if isinstance(cur, RuntimeError):
            msg = str(cur)
            msg_lower = msg.lower()
            if "not configured" in msg_lower:
                return True
            req_match = _REQUEST_FAILED_TYPE_RE.search(msg)
            if req_match is not None:
                return req_match.group(1) in ("InvalidURL", "UnsupportedProtocol")
            http_match = _HTTP_STATUS_RE.search(msg)
            if http_match is not None:
                return int(http_match.group(1)) in _DEFINITIVE_REJECT_HTTP_CODES
            code_match = _FEISHU_CODE_RE.search(msg)
            if code_match is not None:
                raw_code = code_match.group(1).strip().strip("\"'")
                return bool(raw_code) and raw_code.lower() not in ("0", "none", "null")

        cur = cur.__cause__
    return False


def _is_in_cooldown(
    existing: OptionsMonitorStateRecord | None,
    *,
    channel: AlertChannel,
    severity: AlertSeverity,
    now_ms: int,
) -> bool:
    if existing is None:
        return False
    if channel == "live":
        is_upgrade = existing.last_level != "" and severity_rank(severity) > severity_rank(
            existing.last_level
        )
        return now_ms < existing.live_cooldown_until_ms and not is_upgrade
    return now_ms < existing.shadow_cooldown_until_ms


def _already_claimed_same_obs(
    meta: _ChannelTrackMeta,
    *,
    channel: AlertChannel,
    obs_key: str,
) -> bool:
    if not obs_key:
        return False
    if channel == "live":
        return meta.last_live_obs_key != "" and obs_key == meta.last_live_obs_key
    return meta.last_shadow_obs_key != "" and obs_key == meta.last_shadow_obs_key


def _load_track_meta(
    meta_state: OptionsMonitorStateRecord | None,
    main_state: OptionsMonitorStateRecord | None,
    *,
    current_revision: int,
) -> _ChannelTrackMeta:
    """从 `:meta` 状态行读取单调高水位与分通道指纹/摘要，兼容历史库平滑升级。"""
    if main_state is None and meta_state is None:
        return _ChannelTrackMeta(revision=current_revision)

    if meta_state is None:
        assert main_state is not None
        live_obs = (
            main_state.last_obs_key
            if main_state.last_live_at_ms > 0
            and main_state.last_live_at_ms >= main_state.last_shadow_at_ms
            else ""
        )
        shadow_obs = (
            main_state.last_obs_key
            if main_state.last_shadow_at_ms > 0
            and main_state.last_shadow_at_ms >= main_state.last_live_at_ms
            else ""
        )
        return _ChannelTrackMeta(
            revision=current_revision,
            watermarks=parse_obs_timestamps(main_state.last_obs_key),
            last_live_obs_key=live_obs,
            last_shadow_obs_key=shadow_obs,
            last_live_digest=main_state.last_digest,
            last_shadow_digest="",
        )

    watermarks = parse_obs_timestamps(meta_state.last_obs_key)
    payload: dict[str, Any] = {}
    if meta_state.last_digest:
        try:
            loaded = json.loads(meta_state.last_digest)
            if isinstance(loaded, dict):
                payload = loaded
        except (ValueError, TypeError):
            payload = {}

    stored_rev = payload.get("rev")
    if stored_rev != current_revision:
        return _ChannelTrackMeta(
            revision=current_revision,
            watermarks=watermarks,
            last_live_obs_key="",
            last_shadow_obs_key="",
            last_live_digest="",
            last_shadow_digest="",
        )

    return _ChannelTrackMeta(
        revision=current_revision,
        watermarks=watermarks,
        last_live_obs_key=str(payload.get("lo") or ""),
        last_shadow_obs_key=str(payload.get("so") or ""),
        last_live_digest=str(payload.get("ld") or ""),
        last_shadow_digest=str(payload.get("sd") or ""),
    )


def _build_meta_state_record(
    *,
    base_state_key: str,
    meta: _ChannelTrackMeta,
    existing_meta: OptionsMonitorStateRecord | None,
    now_ms: int,
) -> OptionsMonitorStateRecord:
    digest_json = json.dumps(
        {
            "rev": meta.revision,
            "lo": meta.last_live_obs_key,
            "so": meta.last_shadow_obs_key,
            "ld": meta.last_live_digest,
            "sd": meta.last_shadow_digest,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return OptionsMonitorStateRecord(
        state_key=f"{base_state_key}:meta",
        hit_streak=0,
        last_obs_key=format_obs_watermarks(meta.watermarks),
        last_level="",
        last_digest=digest_json,
        last_live_at_ms=0,
        live_cooldown_until_ms=0,
        last_shadow_at_ms=0,
        shadow_cooldown_until_ms=0,
        state_version=existing_meta.state_version if existing_meta is not None else 1,
        updated_at_ms=now_ms,
    )


def _shadow_dte_event_key(*, pos_id: str, milestone_hours: int, cooldown_minutes: int, now_ms: int) -> str:
    """按冷却窗口桶生成稳定 shadow 到期事件键，防逐轮刷屏且绝不消耗 live 永久档位。"""
    bucket_ms = max(60_000, cooldown_minutes * 60_000)
    bucket = now_ms // bucket_ms
    return f"pos:{pos_id}:shadow:dte_{milestone_hours}h:b{bucket}"


def _sources_still_fresh(
    *,
    source_timestamps_ms: tuple[int, ...],
    funding_as_of_ms: int | None,
    now_ms: int,
    allow_perp_future_skew: bool,
) -> bool:
    """领用前按当前时钟复核数据来源是否仍在 30s（及可选资金费 180s）新鲜度上限内。"""
    if not source_timestamps_ms:
        return False
    for idx, ts in enumerate(source_timestamps_ms):
        if ts <= 0:
            return False
        age_ms = now_ms - ts
        if age_ms > MAX_CHAIN_AGE_MS:
            return False
        future_limit = MAX_FUTURE_SKEW_MS if (allow_perp_future_skew and idx > 0) else 0
        if age_ms < -future_limit:
            return False
    if funding_as_of_ms is not None:
        if funding_as_of_ms <= 0:
            return False
        f_age = now_ms - funding_as_of_ms
        if f_age > MAX_FUNDING_AGE_MS or f_age < -MAX_FUTURE_SKEW_MS:
            return False
    return True


def _unavailable_valuation_on_error(pos: OptionsPositionRecord, *, now_ms: int) -> OptionsPositionValuation:
    raw_dte = (pos.expiry_ms - now_ms) / HOUR_MS
    dte_hours = max(0.0, raw_dte) if isfinite(raw_dte) else 0.0
    return OptionsPositionValuation(
        quote_available=False,
        valuation_basis="unavailable",
        pnl_basis_currency="unknown",
        dte_hours=dte_hours,
        itm_status="unknown",
        stale=True,
        warnings=["持仓估值计算异常，已安全降级为不可用"],
    )


class OptionsRadarMonitor:
    """期权雷达二期 M3 后台监控与持仓盯市服务。"""

    def __init__(
        self,
        repo: OptionsMonitorRepository,
        put_service: OptionsPutService,
        radar_service: OptionsRadarService,
        feishu_notifier: FeishuNotifier | None,
        *,
        env_monitor_enabled: bool = False,
        env_notify_enabled: bool = False,
        feishu_live_send_enabled: bool = False,
        feishu_webhook_configured: bool = False,
        feishu_journal_only: bool = False,
        wall: Callable[[], float] = time.time,
        fetch_timeout_seconds: float = 20.0,
        notify_timeout_seconds: float = 12.0,
        beat_fn: Callable[[str, bool], None] = beat,
    ) -> None:
        self.repo = repo
        self.put_service = put_service
        self.radar_service = radar_service
        self.feishu_notifier = feishu_notifier
        self.env_monitor_enabled = bool(env_monitor_enabled)
        self.env_notify_enabled = bool(env_notify_enabled)
        self.feishu_live_send_enabled = bool(feishu_live_send_enabled)
        self.feishu_webhook_configured = bool(feishu_webhook_configured)
        self.feishu_journal_only = bool(feishu_journal_only)
        self.wall = wall
        self.fetch_timeout_seconds = max(0.05, float(fetch_timeout_seconds))
        self.notify_timeout_seconds = max(0.05, float(notify_timeout_seconds))
        self.beat_fn = beat_fn

        self._poll_lock = asyncio.Lock()
        self._running = False
        self._last_cycle_started_at_ms: int | None = None
        self._last_cycle_finished_at_ms: int | None = None
        self._last_cycle_ok: bool | None = None
        self._last_cycle_error: str | None = None
        self._last_prune_at_ms: int | None = None
        # 记录已获飞书成功响应但回写 DB 失败的待核对事件（有界队列，绝不重发）。
        self._writeback_reconcile_events: deque[tuple[int, str, int]] = deque(maxlen=64)

    def _now_ms(self) -> int:
        return max(1, int(self.wall() * 1000))

    def _overall_fetch_timeout(self) -> float:
        return min(self.fetch_timeout_seconds * 1.5, MAX_OVERALL_FETCH_TIMEOUT_SECONDS)

    async def _run_bounded_fetches(
        self,
        jobs: list[tuple[str, Callable[[], Awaitable[None]]]],
    ) -> int:
        """以受限并发（Semaphore(2)）和整体截止时间执行上游拉取，返回失败/超时次数。"""
        if not jobs:
            return 0

        overall_timeout = self._overall_fetch_timeout()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + overall_timeout
        sem = asyncio.Semaphore(MAX_FETCH_CONCURRENCY)
        succeeded = [False] * len(jobs)

        async def _worker(idx: int, label: str, fn: Callable[[], Awaitable[None]]) -> None:
            async with sem:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    logger.warning("上游拉取超出整体截止时间，已跳过: target=%s", label)
                    return
                step_timeout = min(self.fetch_timeout_seconds, remaining)
                try:
                    await asyncio.wait_for(fn(), timeout=step_timeout)
                    succeeded[idx] = True
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "上游拉取失败: target=%s error=%s",
                        label,
                        type(exc).__name__,
                    )

        tasks: dict[asyncio.Task[None], str] = {
            asyncio.create_task(_worker(idx, label, fn)): label
            for idx, (label, fn) in enumerate(jobs)
        }
        try:
            _, pending = await asyncio.wait(tasks.keys(), timeout=overall_timeout)
            if pending:
                for task in pending:
                    task.cancel()
                    logger.warning(
                        "上游拉取达到总截止时间被中止: target=%s",
                        tasks.get(task, "unknown"),
                    )
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks.keys(), return_exceptions=True)
            raise
        return sum(1 for ok in succeeded if not ok)

    def effective_mode(
        self,
        settings: OptionsMonitorSettings,
        *,
        settings_corrupted: bool,
    ) -> Literal["disabled", "shadow", "live"]:
        """综合环境变量、配置健康度、总开关与飞书就绪态推导当前有效运行模式。"""
        if not self.env_monitor_enabled or settings_corrupted or not settings.enabled:
            return "disabled"
        delivery_ready = self.feishu_webhook_configured or (
            self.feishu_journal_only and bool(settings.record_mobile)
        )
        if (
            self.env_notify_enabled
            and self.feishu_live_send_enabled
            and delivery_ready
            and self.feishu_notifier is not None
        ):
            return "live"
        return "shadow"

    def _resolve_channel(
        self,
        *,
        mode: Literal["disabled", "shadow", "live"],
        settings: OptionsMonitorSettings,
        severity: AlertSeverity,
        now_ms: int,
    ) -> AlertChannel:
        if mode != "live":
            return "shadow"
        if is_in_quiet_hours_utc8(settings, now_ms) and not (
            settings.quiet_allow_critical and severity == "critical"
        ):
            return "shadow"
        return "live"

    async def resolve_position_contract(
        self, data: OptionsPositionCreate
    ) -> tuple[OptionsPositionCreate, bool]:
        """尝试按实时新鲜期权链核验并固化未到期合约规格；校验不通过时降级为未核验录入。"""
        try:
            snapshot, chain_stale = await asyncio.wait_for(
                self.put_service.get_chain(data.exchange, data.underlying, force=False),
                timeout=self.fetch_timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "建仓合约核验拉链失败，降级为未核验录入: exchange=%s underlying=%s error=%s",
                data.exchange,
                data.underlying,
                type(exc).__name__,
            )
            return data, False

        now_ms = self._now_ms()
        fresh_err = _check_chain_freshness(
            snapshot,
            chain_stale=chain_stale,
            expected_exchange=data.exchange,
            expected_underlying=data.underlying,
            now_ms=now_ms,
            max_future_skew_ms=MAX_FUTURE_SKEW_MS,
        )
        if fresh_err is not None:
            logger.warning(
                "建仓合约核验链不满足新鲜度或身份校验，降级为未核验录入: exchange=%s underlying=%s",
                data.exchange,
                data.underlying,
            )
            return data, False

        quote = next((q for q in snapshot.quotes if q.instrument.symbol == data.symbol), None)
        if quote is None:
            return data, False

        inst = quote.instrument
        expected_settlement = "linear" if data.exchange == "binance" else "inverse"
        if (
            inst.settlement_type != expected_settlement
            or inst.strike <= 0
            or inst.unit <= 0
            or inst.expiry_ms <= now_ms
        ):
            return data, False

        try:
            verified = OptionsPositionCreate.model_validate(
                data.model_dump()
                | {
                    "side": inst.side,
                    "strike": inst.strike,
                    "expiry_ms": inst.expiry_ms,
                    "unit": inst.unit,
                    "settlement_type": inst.settlement_type,
                }
            )
        except (ValidationError, ValueError) as exc:
            logger.warning(
                "链上合约规格与录入字段冲突，降级为未核验录入: symbol=%s error=%s",
                data.symbol,
                type(exc).__name__,
            )
            return data, False

        return verified, True

    async def valuate_positions(
        self, positions: list[OptionsPositionRecord]
    ) -> list[OptionsPositionRecord]:
        """按页内活跃持仓受限并发复用单飞链缓存计算盯市估值；已平仓/已到期持仓零拉链。"""
        if not positions:
            return []

        needed_pairs = sorted(
            {
                (pos.exchange.lower(), pos.underlying.upper())
                for pos in positions
                if pos.status == "open"
            }
        )
        chains: dict[tuple[str, str], tuple[ChainSnapshot, bool]] = {}
        try:
            if needed_pairs:
                jobs: list[tuple[str, Callable[[], Awaitable[None]]]] = []
                for ex, und in needed_pairs:

                    async def _fetch_pair(exchange: str = ex, underlying: str = und) -> None:
                        snap, stale = await self.put_service.get_chain(
                            exchange, underlying, force=False
                        )
                        chains[(exchange, underlying)] = (snap, stale)

                    jobs.append((f"chain:{ex}:{und}", _fetch_pair))
                await self._run_bounded_fetches(jobs)

            result: list[OptionsPositionRecord] = []
            for pos in positions:
                if pos.status != "open":
                    result.append(pos.model_copy(update={"valuation": None}))
                    continue
                # 拉链返回后实际估值时再读取最新时钟，杜绝将拉取期新快照误判为“未来”或放行过期链。
                eval_now_ms = self._now_ms()
                entry = chains.get((pos.exchange.lower(), pos.underlying.upper()))
                chain_snap, chain_stale = entry if entry is not None else (None, True)
                try:
                    val = valuate_position(
                        pos,
                        chain=chain_snap,
                        chain_stale=chain_stale,
                        now_ms=eval_now_ms,
                    )
                except _ISOLATED_EVAL_ERRORS as exc:
                    logger.warning(
                        "单笔持仓盯市估值异常已隔离: pos_id=%s error=%s",
                        pos.id,
                        type(exc).__name__,
                    )
                    val = _unavailable_valuation_on_error(pos, now_ms=eval_now_ms)
                result.append(pos.model_copy(update={"valuation": val}))
            return result
        finally:
            chains.clear()

    async def _deliver_feishu_event(
        self,
        *,
        event_id: int,
        text: str,
        record_mobile: bool,
        symbol: str | None,
        severity: AlertSeverity,
    ) -> DeliveryStatus:
        """在无 DB 锁状态下向飞书投递已落库 `delivery_unknown` 事件，超时/未知/回写错绝不盲重发。"""
        notifier = self.feishu_notifier
        delivery_ready = self.feishu_webhook_configured or (
            self.feishu_journal_only and bool(record_mobile)
        )
        if notifier is None or not self.feishu_live_send_enabled or not delivery_ready:
            try:
                await self.repo.mark_event_failed(event_id, error_name="NotifierNotReady")
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "回写飞书未就绪失败态异常: event_id=%s error=%s",
                    event_id,
                    type(exc).__name__,
                )
                return "delivery_unknown"
            return "failed"

        feishu_level = "urgent" if severity == "critical" else "normal"
        try:
            await asyncio.wait_for(
                notifier.send_text(
                    text,
                    record_mobile=record_mobile,
                    kind="options_radar",
                    symbol=symbol or None,
                    level=feishu_level,
                ),
                timeout=self.notify_timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not _is_definitive_non_delivery_error(exc):
                logger.warning(
                    "飞书投递超时、5xx/429 或状态未知，保留 delivery_unknown 绝不盲重发: "
                    "event_id=%s error=%s",
                    event_id,
                    type(exc).__name__,
                )
                return "delivery_unknown"
            logger.warning(
                "飞书投递明确拒收/未发出: event_id=%s error=%s",
                event_id,
                type(exc).__name__,
            )
            try:
                await self.repo.mark_event_failed(event_id, error_name=type(exc).__name__)
            except Exception as db_exc:  # noqa: BLE001
                logger.warning(
                    "回写飞书失败状态异常，保留 delivery_unknown: event_id=%s error=%s",
                    event_id,
                    type(db_exc).__name__,
                )
                return "delivery_unknown"
            return "failed"

        # 飞书已明确返回成功；若此处回写 DB 失败，保留 delivery_unknown 并记可核对日志，绝不重发。
        delivered_ms = self._now_ms()
        try:
            await self.repo.mark_event_delivered(event_id, delivered_at_ms=delivered_ms)
        except Exception as db_exc:  # noqa: BLE001
            err_name = type(db_exc).__name__
            self._writeback_reconcile_events.append((event_id, err_name, delivered_ms))
            logger.error(
                "飞书投递已获成功响应但回写 sent 失败（待人工核对补写，绝不重发）: "
                "event_id=%s reconcile_reason=delivered_writeback_failed error=%s",
                event_id,
                err_name,
            )
            return "delivery_unknown"
        return "sent"

    async def _plan_stage1_expiry(
        self,
        *,
        open_positions: list[OptionsPositionRecord],
        settings: OptionsMonitorSettings,
        mode: Literal["disabled", "shadow", "live"],
        now_ms: int,
        pending_claims: list[_PendingClaim],
        pending_expiry_fallback: dict[str, OptionsPositionRecord],
        seq_start: int,
    ) -> tuple[int, dict[str, int]]:
        """阶段 1（纯本地时钟，零网络、零飞书等待）：完成无事件/shadow 终态并入队 live 到期候选。"""
        stats = {
            "expired_transitioned": 0,
            "dte_events_claimed": 0,
            "events_claimed": 0,
            "shadow_recorded": 0,
        }
        planned: list[tuple[OptionsPositionRecord, Any]] = []
        for pos in open_positions:
            try:
                action = plan_position_expiry_action(pos, now_ms=now_ms, render_message=False)
            except _ISOLATED_EVAL_ERRORS as exc:
                logger.warning(
                    "阶段 1 持仓到期规划异常已隔离: pos_id=%s error=%s",
                    pos.id,
                    type(exc).__name__,
                )
                continue
            if action is not None:
                planned.append((pos, action))

        # critical（expired / 4h）优先，其次按到期时间升序。
        planned.sort(
            key=lambda item: (
                -severity_rank(item[1].severity),
                0 if item[1].kind == "expired" else 1,
                item[0].expiry_ms,
                item[0].id,
            )
        )

        seq = seq_start
        for pos, action in planned:
            if action.kind == "expired":
                if mode == "disabled" or not action.notify:
                    transitioned, _ = await self.repo.transition_position_expired_and_record_event(
                        pos_id=pos.id,
                        expected_revision=pos.revision,
                        now_ms=now_ms,
                        event=None,
                        require_monitor_enabled=False,
                    )
                    if transitioned:
                        stats["expired_transitioned"] += 1
                    continue

                channel = self._resolve_channel(
                    mode=mode,
                    settings=settings,
                    severity=action.severity,
                    now_ms=now_ms,
                )
                if channel == "shadow":
                    event = OptionsAlertEventCreate(
                        event_key=f"pos:{pos.id}:shadow:expired",
                        source_type="position",
                        source_id=pos.id,
                        trigger_kind="expired",
                        severity=action.severity,
                        exchange=pos.exchange,
                        underlying=pos.underlying,
                        symbol=pos.symbol[:80],
                        title=action.title,
                        message_text=action.render_message(now_ms),
                        payload_json=encode_event_payload(action.payload),
                        delivery_status="shadow",
                        created_at_ms=now_ms,
                    )
                    transitioned, event_id = (
                        await self.repo.transition_position_expired_and_record_event(
                            pos_id=pos.id,
                            expected_revision=pos.revision,
                            now_ms=now_ms,
                            event=event,
                            require_monitor_enabled=True,
                        )
                    )
                    if transitioned:
                        stats["expired_transitioned"] += 1
                        if event_id is not None:
                            stats["events_claimed"] += 1
                            stats["dte_events_claimed"] += 1
                            stats["shadow_recorded"] += 1
                    else:
                        # 即使期间监控策略变化导致 shadow 事件未写入，已到期持仓仍须推进终态。
                        fb_ok, _ = await self.repo.transition_position_expired_and_record_event(
                            pos_id=pos.id,
                            expected_revision=pos.revision,
                            now_ms=now_ms,
                            event=None,
                            require_monitor_enabled=False,
                        )
                        if fb_ok:
                            stats["expired_transitioned"] += 1
                    continue

                # live 通道到期事件交由全轮统一队列按严重度领用；同时登记终态兜底确保绝不停留 open。
                pending_expiry_fallback[pos.id] = pos
                pending_claims.append(
                    _PendingClaim(
                        kind="pos_expired",
                        severity=action.severity,
                        is_expiry=True,
                        last_sent_at_ms=0,
                        seq=seq,
                        source_id=pos.id,
                        expected_revision=pos.revision,
                        exchange=pos.exchange,
                        underlying=pos.underlying,
                        symbol=pos.symbol[:80],
                        trigger_kind="expired",
                        title=action.title,
                        payload=action.payload,
                        render_message=action.render_message,
                        cooldown_minutes=pos.cooldown_minutes,
                        pos_expiry_ms=pos.expiry_ms,
                    )
                )
                seq += 1
                continue

            # dte_milestone（未到期里程碑）
            if mode == "disabled" or action.milestone_hours is None:
                continue

            channel = self._resolve_channel(
                mode=mode,
                settings=settings,
                severity=action.severity,
                now_ms=now_ms,
            )
            if channel == "shadow":
                event_key = _shadow_dte_event_key(
                    pos_id=pos.id,
                    milestone_hours=action.milestone_hours,
                    cooldown_minutes=pos.cooldown_minutes,
                    now_ms=now_ms,
                )
                event = OptionsAlertEventCreate(
                    event_key=event_key,
                    source_type="position",
                    source_id=pos.id,
                    trigger_kind=action.trigger_kind,
                    severity=action.severity,
                    exchange=pos.exchange,
                    underlying=pos.underlying,
                    symbol=pos.symbol[:80],
                    title=action.title,
                    message_text=action.render_message(now_ms),
                    payload_json=encode_event_payload(action.payload),
                    delivery_status="shadow",
                    created_at_ms=now_ms,
                )
                claimed, event_id = await self.repo.record_position_dte_milestone_and_event(
                    pos_id=pos.id,
                    expected_revision=pos.revision,
                    milestone_hours=action.milestone_hours,
                    event=event,
                    now_ms=now_ms,
                    require_monitor_enabled=True,
                )
                if claimed and event_id is not None:
                    stats["events_claimed"] += 1
                    stats["dte_events_claimed"] += 1
                    stats["shadow_recorded"] += 1
                continue

            # live 通道 DTE 里程碑汇入统一队列：预算不足时绝不消耗永久 dte_notified_hours。
            pending_claims.append(
                _PendingClaim(
                    kind="pos_dte",
                    severity=action.severity,
                    is_expiry=True,
                    last_sent_at_ms=0,
                    seq=seq,
                    source_id=pos.id,
                    expected_revision=pos.revision,
                    exchange=pos.exchange,
                    underlying=pos.underlying,
                    symbol=pos.symbol[:80],
                    trigger_kind=action.trigger_kind,
                    title=action.title,
                    payload=action.payload,
                    render_message=action.render_message,
                    cooldown_minutes=pos.cooldown_minutes,
                    pos_expiry_ms=pos.expiry_ms,
                    milestone_hours=action.milestone_hours,
                )
            )
            seq += 1

        return seq, stats

    async def _persist_meta(
        self,
        *,
        base_state_key: str,
        meta: _ChannelTrackMeta,
        existing_meta: OptionsMonitorStateRecord | None,
        expected_revision: int,
        now_ms: int,
    ) -> None:
        meta_rec = _build_meta_state_record(
            base_state_key=base_state_key,
            meta=meta,
            existing_meta=existing_meta,
            now_ms=now_ms,
        )
        await self.repo.save_state_if_changed(meta_rec, expected_revision=expected_revision)

    async def _maybe_prune_events(self, settings: OptionsMonitorSettings, *, now_ms: int) -> None:
        if self._last_prune_at_ms is not None and now_ms - self._last_prune_at_ms < PRUNE_INTERVAL_MS:
            return
        cutoff_ms = max(1, now_ms - settings.retention_days * DAY_MS)
        try:
            await self.repo.prune_old_events(cutoff_ms=cutoff_ms)
            self._last_prune_at_ms = now_ms
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理过期期权监控事件失败: error=%s", type(exc).__name__)

    async def run_once(self) -> dict[str, Any]:
        """串行执行单轮两阶段期权雷达监控扫描与全轮统一排序受限投递。"""
        async with self._poll_lock:
            started_ms = self._now_ms()
            self._last_cycle_started_at_ms = started_ms

            chains: dict[tuple[str, str], tuple[ChainSnapshot, bool]] = {}
            benchmarks: dict[str, tuple[VolatilityBenchmarkSnapshot, bool]] = {}
            perps: dict[tuple[str, str], tuple[PerpLegSummary, bool, tuple[str, ...]]] = {}
            fetch_errors = 0
            upstream_calls = 0
            rules_evaluated = 0
            positions_evaluated = 0
            events_claimed = 0
            live_sent = 0
            live_unknown = 0
            live_failed = 0
            shadow_recorded = 0
            expired_transitioned = 0
            dte_events_claimed = 0
            claim_conflicts = 0
            cycle_error: str | None = None

            try:
                settings, corrupted = await self.repo.get_settings_with_health()
                mode = self.effective_mode(settings, settings_corrupted=corrupted)

                rules = await self.repo.list_rules(enabled_only=True)
                open_positions = await self.repo.list_positions(status="open")
                remaining_live_budget = settings.max_notifications_per_cycle

                pending_claims: list[_PendingClaim] = []
                pending_expiry_fallback: dict[str, OptionsPositionRecord] = {}

                # 阶段 1：纯本地时钟，零网络、零飞书等待；到期 live 候选进入全轮统一排队。
                seq, stage1 = await self._plan_stage1_expiry(
                    open_positions=open_positions,
                    settings=settings,
                    mode=mode,
                    now_ms=started_ms,
                    pending_claims=pending_claims,
                    pending_expiry_fallback=pending_expiry_fallback,
                    seq_start=0,
                )
                expired_transitioned = stage1["expired_transitioned"]
                dte_events_claimed = stage1["dte_events_claimed"]
                events_claimed += stage1["events_claimed"]
                shadow_recorded += stage1["shadow_recorded"]

                # 过滤掉本轮已过期的活跃持仓（不再参与阶段 2 盯市拉链）。
                active_market_positions = [
                    p
                    for p in open_positions
                    if p.expiry_ms > started_ms and position_requires_market_data(p)
                ]

                if mode != "disabled" and (rules or active_market_positions):
                    reqs = plan_fetch_requirements(rules, active_market_positions)

                    # 阶段 2：按去重依赖受限并发（Semaphore(2)）+ 总截止时间拉取，防止无关慢源拖老有效链。
                    fetch_jobs: list[tuple[str, Callable[[], Awaitable[None]]]] = []
                    for ex, und in sorted(reqs.chains):
                        upstream_calls += 1

                        async def _fetch_chain(exchange: str = ex, underlying: str = und) -> None:
                            snap, stale = await self.put_service.get_chain(
                                exchange, underlying, force=False
                            )
                            chains[(exchange, underlying)] = (snap, stale)

                        fetch_jobs.append((f"chain:{ex}:{und}", _fetch_chain))

                    for und in sorted(reqs.benchmarks):
                        upstream_calls += 1

                        async def _fetch_bench(underlying: str = und) -> None:
                            bench_snap, bench_stale = (
                                await self.radar_service.benchmark_provider.fetch_benchmark(
                                    underlying, force=False
                                )
                            )
                            benchmarks[underlying] = (bench_snap, bench_stale)

                        fetch_jobs.append((f"benchmark:{und}", _fetch_bench))

                    for ex, und in sorted(reqs.perps):
                        upstream_calls += 1

                        async def _fetch_perp(exchange: str = ex, underlying: str = und) -> None:
                            perp_summary, perp_stale, perp_warns = (
                                await self.radar_service.perp_provider.fetch_perp(
                                    exchange, underlying, force=False
                                )
                            )
                            perps[(exchange, underlying)] = (
                                perp_summary,
                                perp_stale,
                                perp_warns,
                            )

                        fetch_jobs.append((f"perp:{ex}:{und}", _fetch_perp))

                    fetch_errors += await self._run_bounded_fetches(fetch_jobs)

                    # 仅保留当前活跃规则/持仓对应的状态映射，释放无关旧状态引用。
                    active_rule_ids = {r.id for r in rules}
                    active_pos_ids = {p.id for p in active_market_positions}
                    raw_rule_states = (
                        await self.repo.get_states_by_prefix("rule:") if rules else {}
                    )
                    rule_states = {
                        k: v
                        for k, v in raw_rule_states.items()
                        if k[5:].split(":", 1)[0] in active_rule_ids
                    }
                    raw_rule_states.clear()

                    raw_pos_states = (
                        await self.repo.get_states_by_prefix("pos:")
                        if active_market_positions
                        else {}
                    )
                    pos_states = {
                        k: v
                        for k, v in raw_pos_states.items()
                        if k[4:].split(":", 1)[0] in active_pos_ids
                    }
                    raw_pos_states.clear()

                    # 2A. 逐条评估启用规则（单条可预期异常严格隔离）
                    for rule in rules:
                        rules_evaluated += 1
                        try:
                            eval_now_ms = self._now_ms()
                            state_key = f"rule:{rule.id}"
                            existing = rule_states.get(state_key)
                            existing_meta = rule_states.get(f"{state_key}:meta")
                            meta = _load_track_meta(
                                existing_meta,
                                existing,
                                current_revision=rule.revision,
                            )
                            # 传入 last_digest="" 让本层按 shadow / live 分别判定 trigger_on_change_only。
                            outcome = evaluate_rule(
                                rule,
                                chains=chains,
                                benchmarks=benchmarks,
                                perps=perps,
                                now_ms=eval_now_ms,
                                last_digest="",
                                render_message=False,
                            )

                            trigger_on_change_only = (
                                rule.rule_type == "regime_shift"
                                and isinstance(rule.params, RegimeShiftRuleParams)
                                and rule.params.trigger_on_change_only
                            )

                            if outcome.skip_reason is not None or not outcome.matched:
                                # 失鲜或不再命中时归零 hit_streak 与高水位；
                                # regime_shift 真实脱离目标态时同步更新两通道摘要，以便下次切换可重新触发。
                                next_live_digest = meta.last_live_digest
                                next_shadow_digest = meta.last_shadow_digest
                                if (
                                    outcome.skip_reason is None
                                    and rule.rule_type == "regime_shift"
                                    and outcome.digest
                                ):
                                    if next_live_digest and next_live_digest != outcome.digest:
                                        next_live_digest = outcome.digest
                                    if next_shadow_digest and next_shadow_digest != outcome.digest:
                                        next_shadow_digest = outcome.digest

                                if existing is not None and (
                                    existing.hit_streak != 0
                                    or existing.last_obs_key != ""
                                    or next_live_digest != existing.last_digest
                                ):
                                    reset_state = existing.model_copy(
                                        update={
                                            "hit_streak": 0,
                                            "last_obs_key": "",
                                            "last_digest": next_live_digest,
                                            "updated_at_ms": eval_now_ms,
                                        }
                                    )
                                    await self.repo.save_state_if_changed(
                                        reset_state, expected_revision=rule.revision
                                    )
                                if (
                                    meta.watermarks
                                    or next_live_digest != meta.last_live_digest
                                    or next_shadow_digest != meta.last_shadow_digest
                                ):
                                    meta.watermarks = {}
                                    meta.last_live_digest = next_live_digest
                                    meta.last_shadow_digest = next_shadow_digest
                                    await self._persist_meta(
                                        base_state_key=state_key,
                                        meta=meta,
                                        existing_meta=existing_meta,
                                        expected_revision=rule.revision,
                                        now_ms=eval_now_ms,
                                    )
                                continue

                            # 命中：多源观察指纹单调高水位校验（杜绝 A->B->A 缓存回退伪递增）。
                            prev_streak = existing.hit_streak if existing is not None else 0
                            advanced, next_watermarks = advance_obs_watermark(
                                meta.watermarks, outcome.obs_key
                            )
                            new_streak = prev_streak + 1 if advanced else max(1, prev_streak)

                            if new_streak < rule.confirm_hits:
                                # 未达确认门槛：仅写入观察计数与高水位。
                                if existing is None or (
                                    existing.hit_streak != new_streak
                                    or existing.last_obs_key != outcome.obs_key
                                ):
                                    next_state = OptionsMonitorStateRecord(
                                        state_key=state_key,
                                        hit_streak=new_streak,
                                        last_obs_key=outcome.obs_key,
                                        last_level=(
                                            existing.last_level if existing is not None else ""
                                        ),
                                        last_digest=(
                                            existing.last_digest if existing is not None else ""
                                        ),
                                        last_live_at_ms=(
                                            existing.last_live_at_ms if existing is not None else 0
                                        ),
                                        live_cooldown_until_ms=(
                                            existing.live_cooldown_until_ms
                                            if existing is not None
                                            else 0
                                        ),
                                        last_shadow_at_ms=(
                                            existing.last_shadow_at_ms
                                            if existing is not None
                                            else 0
                                        ),
                                        shadow_cooldown_until_ms=(
                                            existing.shadow_cooldown_until_ms
                                            if existing is not None
                                            else 0
                                        ),
                                        state_version=(
                                            existing.state_version if existing is not None else 1
                                        ),
                                        updated_at_ms=eval_now_ms,
                                    )
                                    await self.repo.save_state_if_changed(
                                        next_state, expected_revision=rule.revision
                                    )
                                if advanced or existing_meta is None:
                                    meta.watermarks = next_watermarks
                                    await self._persist_meta(
                                        base_state_key=state_key,
                                        meta=meta,
                                        existing_meta=existing_meta,
                                        expected_revision=rule.revision,
                                        now_ms=eval_now_ms,
                                    )
                                continue

                            # 已达确认门槛：绝不提前 save_state_if_changed 写主行，交由原子 claim 一步更新。
                            channel = self._resolve_channel(
                                mode=mode,
                                settings=settings,
                                severity=outcome.severity,
                                now_ms=eval_now_ms,
                            )
                            if trigger_on_change_only:
                                chan_digest = (
                                    meta.last_live_digest
                                    if channel == "live"
                                    else meta.last_shadow_digest
                                )
                                if chan_digest and outcome.digest == chan_digest:
                                    continue

                            if _is_in_cooldown(
                                existing,
                                channel=channel,
                                severity=outcome.severity,
                                now_ms=eval_now_ms,
                            ) or _already_claimed_same_obs(
                                meta,
                                channel=channel,
                                obs_key=outcome.obs_key,
                            ):
                                continue

                            expected_sv = existing.state_version if existing is not None else 0
                            if channel == "shadow":
                                cooldown_until = min(
                                    MAX_SQLITE_INT64,
                                    eval_now_ms + rule.cooldown_minutes * 60_000,
                                )
                                claim_state = OptionsMonitorStateRecord(
                                    state_key=state_key,
                                    hit_streak=new_streak,
                                    last_obs_key=outcome.obs_key,
                                    last_level=existing.last_level if existing is not None else "",
                                    last_digest=(
                                        existing.last_digest if existing is not None else ""
                                    ),
                                    last_live_at_ms=(
                                        existing.last_live_at_ms if existing is not None else 0
                                    ),
                                    live_cooldown_until_ms=(
                                        existing.live_cooldown_until_ms
                                        if existing is not None
                                        else 0
                                    ),
                                    last_shadow_at_ms=eval_now_ms,
                                    shadow_cooldown_until_ms=cooldown_until,
                                    state_version=max(1, expected_sv),
                                    updated_at_ms=eval_now_ms,
                                )
                                event = OptionsAlertEventCreate(
                                    event_key=(
                                        f"rule:{rule.id}:r{rule.revision}:shadow:"
                                        f"{outcome.trigger_kind}:{outcome.obs_key}"
                                    )[:256],
                                    source_type="rule",
                                    source_id=rule.id,
                                    trigger_kind=outcome.trigger_kind,
                                    severity=outcome.severity,
                                    exchange=rule.exchange,
                                    underlying=rule.underlying,
                                    symbol=outcome.symbol[:80],
                                    title=outcome.title,
                                    message_text=outcome.render_message(eval_now_ms),
                                    payload_json=encode_event_payload(outcome.payload),
                                    delivery_status="shadow",
                                    created_at_ms=eval_now_ms,
                                )
                                claimed, event_id = await self.repo.claim_rule_event_atomically(
                                    rule_id=rule.id,
                                    expected_revision=rule.revision,
                                    require_monitor_enabled=True,
                                    state=claim_state,
                                    event=event,
                                    now_ms=eval_now_ms,
                                    channel="shadow",
                                    expected_state_version=expected_sv,
                                )
                                if claimed and event_id is not None:
                                    events_claimed += 1
                                    shadow_recorded += 1
                                    meta.watermarks = next_watermarks
                                    meta.last_shadow_obs_key = outcome.obs_key
                                    if outcome.digest:
                                        meta.last_shadow_digest = outcome.digest
                                    await self._persist_meta(
                                        base_state_key=state_key,
                                        meta=meta,
                                        existing_meta=existing_meta,
                                        expected_revision=rule.revision,
                                        now_ms=eval_now_ms,
                                    )
                                else:
                                    claim_conflicts += 1
                            else:
                                pending_claims.append(
                                    _PendingClaim(
                                        kind="rule",
                                        severity=outcome.severity,
                                        is_expiry=False,
                                        last_sent_at_ms=(
                                            existing.last_live_at_ms if existing is not None else 0
                                        ),
                                        seq=seq,
                                        source_id=rule.id,
                                        expected_revision=rule.revision,
                                        exchange=rule.exchange,
                                        underlying=rule.underlying,
                                        symbol=outcome.symbol[:80],
                                        trigger_kind=outcome.trigger_kind,
                                        title=outcome.title,
                                        payload=outcome.payload,
                                        render_message=outcome.render_message,
                                        cooldown_minutes=rule.cooldown_minutes,
                                        state_key=state_key,
                                        existing_state=existing,
                                        expected_state_version=expected_sv,
                                        new_streak=new_streak,
                                        obs_key=outcome.obs_key,
                                        digest=outcome.digest,
                                        next_watermarks=next_watermarks,
                                        meta=meta,
                                        meta_state=existing_meta,
                                        trigger_on_change_only=trigger_on_change_only,
                                        source_timestamps_ms=outcome.source_timestamps_ms,
                                        funding_as_of_ms=outcome.funding_as_of_ms,
                                        allow_perp_future_skew=(rule.rule_type == "arb_parity"),
                                    )
                                )
                                seq += 1
                        except _ISOLATED_EVAL_ERRORS as exc:
                            logger.warning(
                                "单条监控规则评估异常已隔离: rule_id=%s error=%s",
                                rule.id,
                                type(exc).__name__,
                            )

                    # 2B. 逐笔评估活跃盯市持仓（单笔可预期异常严格隔离）
                    for pos in active_market_positions:
                        positions_evaluated += 1
                        try:
                            pos_eval_now_ms = self._now_ms()
                            if pos.expiry_ms <= pos_eval_now_ms:
                                continue
                            entry = chains.get((pos.exchange.lower(), pos.underlying.upper()))
                            chain_snap, chain_stale = (
                                entry if entry is not None else (None, True)
                            )
                            valuation, exact_pnl_pct = valuate_position_with_exact(
                                pos,
                                chain=chain_snap,
                                chain_stale=chain_stale,
                                now_ms=pos_eval_now_ms,
                            )
                            if valuation.stale or chain_snap is None:
                                for kind in _POSITION_MARKET_TRIGGER_KINDS:
                                    sk = f"pos:{pos.id}:{kind}"
                                    ex_state = pos_states.get(sk)
                                    ex_meta = pos_states.get(f"{sk}:meta")
                                    if ex_state is not None and (
                                        ex_state.hit_streak != 0 or ex_state.last_obs_key != ""
                                    ):
                                        await self.repo.save_state_if_changed(
                                            ex_state.model_copy(
                                                update={
                                                    "hit_streak": 0,
                                                    "last_obs_key": "",
                                                    "updated_at_ms": pos_eval_now_ms,
                                                }
                                            ),
                                            expected_revision=pos.revision,
                                        )
                                    if ex_meta is not None and ex_meta.last_obs_key != "":
                                        meta_obj = _load_track_meta(
                                            ex_meta,
                                            ex_state,
                                            current_revision=pos.revision,
                                        )
                                        meta_obj.watermarks = {}
                                        await self._persist_meta(
                                            base_state_key=sk,
                                            meta=meta_obj,
                                            existing_meta=ex_meta,
                                            expected_revision=pos.revision,
                                            now_ms=pos_eval_now_ms,
                                        )
                                continue

                            triggers = evaluate_position_market_triggers(
                                pos,
                                valuation,
                                chain_as_of_ms=chain_snap.as_of_ms,
                                exact_pnl_pct=exact_pnl_pct,
                                render_message=False,
                            )
                            triggered_by_kind = {t.trigger_kind: t for t in triggers}

                            for kind in _POSITION_MARKET_TRIGGER_KINDS:
                                state_key = f"pos:{pos.id}:{kind}"
                                existing = pos_states.get(state_key)
                                existing_meta = pos_states.get(f"{state_key}:meta")
                                meta = _load_track_meta(
                                    existing_meta,
                                    existing,
                                    current_revision=pos.revision,
                                )
                                outcome = triggered_by_kind.get(kind)
                                if outcome is None:
                                    # 实值风险回到 otm（风险解除）时重置 hit_streak=0 与 last_level=""，
                                    # 确保恢复观察后再次入实值可重新享受 warn -> critical 升级。
                                    clear_level = (
                                        kind == "itm_risk" and valuation.itm_status == "otm"
                                    )
                                    if existing is not None and (
                                        existing.hit_streak != 0
                                        or existing.last_obs_key != ""
                                        or (clear_level and existing.last_level != "")
                                    ):
                                        updates: dict[str, Any] = {
                                            "hit_streak": 0,
                                            "last_obs_key": "",
                                            "updated_at_ms": pos_eval_now_ms,
                                        }
                                        if clear_level:
                                            updates["last_level"] = ""
                                        await self.repo.save_state_if_changed(
                                            existing.model_copy(update=updates),
                                            expected_revision=pos.revision,
                                        )
                                    if meta.watermarks:
                                        meta.watermarks = {}
                                        await self._persist_meta(
                                            base_state_key=state_key,
                                            meta=meta,
                                            existing_meta=existing_meta,
                                            expected_revision=pos.revision,
                                            now_ms=pos_eval_now_ms,
                                        )
                                    continue

                                channel = self._resolve_channel(
                                    mode=mode,
                                    settings=settings,
                                    severity=outcome.severity,
                                    now_ms=pos_eval_now_ms,
                                )
                                if _is_in_cooldown(
                                    existing,
                                    channel=channel,
                                    severity=outcome.severity,
                                    now_ms=pos_eval_now_ms,
                                ) or _already_claimed_same_obs(
                                    meta,
                                    channel=channel,
                                    obs_key=outcome.obs_key,
                                ):
                                    continue

                                prev_streak = existing.hit_streak if existing is not None else 0
                                advanced, next_watermarks = advance_obs_watermark(
                                    meta.watermarks, outcome.obs_key
                                )
                                new_streak = (
                                    prev_streak + 1 if advanced else max(1, prev_streak)
                                )
                                expected_sv = (
                                    existing.state_version if existing is not None else 0
                                )

                                if channel == "shadow":
                                    cooldown_until = min(
                                        MAX_SQLITE_INT64,
                                        pos_eval_now_ms + pos.cooldown_minutes * 60_000,
                                    )
                                    claim_state = OptionsMonitorStateRecord(
                                        state_key=state_key,
                                        hit_streak=new_streak,
                                        last_obs_key=outcome.obs_key,
                                        last_level=(
                                            existing.last_level if existing is not None else ""
                                        ),
                                        last_digest=(
                                            existing.last_digest if existing is not None else ""
                                        ),
                                        last_live_at_ms=(
                                            existing.last_live_at_ms if existing is not None else 0
                                        ),
                                        live_cooldown_until_ms=(
                                            existing.live_cooldown_until_ms
                                            if existing is not None
                                            else 0
                                        ),
                                        last_shadow_at_ms=pos_eval_now_ms,
                                        shadow_cooldown_until_ms=cooldown_until,
                                        state_version=max(1, expected_sv),
                                        updated_at_ms=pos_eval_now_ms,
                                    )
                                    event = OptionsAlertEventCreate(
                                        event_key=(
                                            f"pos:{pos.id}:r{pos.revision}:shadow:"
                                            f"{outcome.trigger_kind}:{outcome.severity}:"
                                            f"{outcome.obs_key}"
                                        )[:256],
                                        source_type="position",
                                        source_id=pos.id,
                                        trigger_kind=outcome.trigger_kind,
                                        severity=outcome.severity,
                                        exchange=pos.exchange,
                                        underlying=pos.underlying,
                                        symbol=pos.symbol[:80],
                                        title=outcome.title,
                                        message_text=outcome.render_message(pos_eval_now_ms),
                                        payload_json=encode_event_payload(outcome.payload),
                                        delivery_status="shadow",
                                        created_at_ms=pos_eval_now_ms,
                                    )
                                    claimed, event_id = (
                                        await self.repo.claim_position_event_atomically(
                                            pos_id=pos.id,
                                            expected_revision=pos.revision,
                                            require_monitor_enabled=True,
                                            state=claim_state,
                                            event=event,
                                            now_ms=pos_eval_now_ms,
                                            channel="shadow",
                                            expected_state_version=expected_sv,
                                        )
                                    )
                                    if claimed and event_id is not None:
                                        events_claimed += 1
                                        shadow_recorded += 1
                                        meta.watermarks = next_watermarks
                                        meta.last_shadow_obs_key = outcome.obs_key
                                        await self._persist_meta(
                                            base_state_key=state_key,
                                            meta=meta,
                                            existing_meta=existing_meta,
                                            expected_revision=pos.revision,
                                            now_ms=pos_eval_now_ms,
                                        )
                                    else:
                                        claim_conflicts += 1
                                else:
                                    pending_claims.append(
                                        _PendingClaim(
                                            kind="pos_market",
                                            severity=outcome.severity,
                                            is_expiry=False,
                                            last_sent_at_ms=(
                                                existing.last_live_at_ms
                                                if existing is not None
                                                else 0
                                            ),
                                            seq=seq,
                                            source_id=pos.id,
                                            expected_revision=pos.revision,
                                            exchange=pos.exchange,
                                            underlying=pos.underlying,
                                            symbol=pos.symbol[:80],
                                            trigger_kind=outcome.trigger_kind,
                                            title=outcome.title,
                                            payload=outcome.payload,
                                            render_message=outcome.render_message,
                                            cooldown_minutes=pos.cooldown_minutes,
                                            pos_expiry_ms=pos.expiry_ms,
                                            state_key=state_key,
                                            existing_state=existing,
                                            expected_state_version=expected_sv,
                                            new_streak=new_streak,
                                            obs_key=outcome.obs_key,
                                            digest=outcome.digest,
                                            next_watermarks=next_watermarks,
                                            meta=meta,
                                            meta_state=existing_meta,
                                            source_timestamps_ms=(chain_snap.as_of_ms,),
                                        )
                                    )
                                    seq += 1
                        except _ISOLATED_EVAL_ERRORS as exc:
                            logger.warning(
                                "单笔持仓监控评估异常已隔离: pos_id=%s error=%s",
                                pos.id,
                                type(exc).__name__,
                            )

                # 在开始串行飞书网络投递前即刻释放全部大行情快照，压低 1.9G 宿主机峰值内存。
                chains.clear()
                benchmarks.clear()
                perps.clear()

                # 阶段 3：全轮统一按 (severity_rank DESC, is_expiry DESC, last_sent_at_ms ASC, seq ASC)
                # 排序，领用前实时读取时钟复核到期、30s 新鲜度与静默时段，再按预算原子领用与投递。
                pending_claims.sort(
                    key=lambda item: (
                        -severity_rank(item.severity),
                        0 if item.is_expiry else 1,
                        item.last_sent_at_ms,
                        item.seq,
                    )
                )

                for item in pending_claims:
                    claim_now_ms = self._now_ms()
                    channel = self._resolve_channel(
                        mode=mode,
                        settings=settings,
                        severity=item.severity,
                        now_ms=claim_now_ms,
                    )
                    if channel == "live" and remaining_live_budget <= 0:
                        continue

                    # 领用前实时复核到期与数据新鲜度，防止慢源或前序飞书阻塞导致陈旧/过期误发。
                    if (
                        item.kind in ("pos_market", "pos_dte")
                        and item.pos_expiry_ms is not None
                        and item.pos_expiry_ms <= claim_now_ms
                    ):
                        continue
                    if item.kind in ("rule", "pos_market") and not _sources_still_fresh(
                        source_timestamps_ms=item.source_timestamps_ms,
                        funding_as_of_ms=item.funding_as_of_ms,
                        now_ms=claim_now_ms,
                        allow_perp_future_skew=item.allow_perp_future_skew,
                    ):
                        continue
                    if item.kind == "rule" and item.trigger_on_change_only and item.meta is not None:
                        chan_digest = (
                            item.meta.last_live_digest
                            if channel == "live"
                            else item.meta.last_shadow_digest
                        )
                        if chan_digest and item.digest == chan_digest:
                            continue
                    if (
                        item.kind in ("rule", "pos_market")
                        and item.meta is not None
                        and (
                            _is_in_cooldown(
                                item.existing_state,
                                channel=channel,
                                severity=item.severity,
                                now_ms=claim_now_ms,
                            )
                            or _already_claimed_same_obs(
                                item.meta,
                                channel=channel,
                                obs_key=item.obs_key,
                            )
                        )
                    ):
                        continue

                    try:
                        message_text = item.render_message(claim_now_ms)
                        payload_json = encode_event_payload(item.payload)
                    except _ISOLATED_EVAL_ERRORS as exc:
                        logger.warning(
                            "告警正文渲染异常已隔离: source_id=%s kind=%s error=%s",
                            item.source_id,
                            item.kind,
                            type(exc).__name__,
                        )
                        continue

                    delivery_status: DeliveryStatus = (
                        "delivery_unknown" if channel == "live" else "shadow"
                    )

                    if item.kind == "pos_expired":
                        event = OptionsAlertEventCreate(
                            event_key=f"pos:{item.source_id}:{channel}:expired",
                            source_type="position",
                            source_id=item.source_id,
                            trigger_kind="expired",
                            severity=item.severity,
                            exchange=item.exchange,
                            underlying=item.underlying,
                            symbol=item.symbol[:80],
                            title=item.title,
                            message_text=message_text,
                            payload_json=payload_json,
                            delivery_status=delivery_status,
                            created_at_ms=claim_now_ms,
                        )
                        transitioned, event_id = (
                            await self.repo.transition_position_expired_and_record_event(
                                pos_id=item.source_id,
                                expected_revision=item.expected_revision,
                                now_ms=claim_now_ms,
                                event=event,
                                require_monitor_enabled=True,
                            )
                        )
                        if not transitioned:
                            claim_conflicts += 1
                            continue
                        pending_expiry_fallback.pop(item.source_id, None)
                        expired_transitioned += 1
                        if event_id is None:
                            continue
                        events_claimed += 1
                        dte_events_claimed += 1
                        if channel == "shadow":
                            shadow_recorded += 1
                            continue
                    elif item.kind == "pos_dte":
                        assert item.milestone_hours is not None
                        event_key = (
                            f"pos:{item.source_id}:live:dte_{item.milestone_hours}h"
                            if channel == "live"
                            else _shadow_dte_event_key(
                                pos_id=item.source_id,
                                milestone_hours=item.milestone_hours,
                                cooldown_minutes=item.cooldown_minutes,
                                now_ms=claim_now_ms,
                            )
                        )
                        event = OptionsAlertEventCreate(
                            event_key=event_key,
                            source_type="position",
                            source_id=item.source_id,
                            trigger_kind=item.trigger_kind,
                            severity=item.severity,
                            exchange=item.exchange,
                            underlying=item.underlying,
                            symbol=item.symbol[:80],
                            title=item.title,
                            message_text=message_text,
                            payload_json=payload_json,
                            delivery_status=delivery_status,
                            created_at_ms=claim_now_ms,
                        )
                        claimed, event_id = (
                            await self.repo.record_position_dte_milestone_and_event(
                                pos_id=item.source_id,
                                expected_revision=item.expected_revision,
                                milestone_hours=item.milestone_hours,
                                event=event,
                                now_ms=claim_now_ms,
                                require_monitor_enabled=True,
                            )
                        )
                        if not claimed or event_id is None:
                            claim_conflicts += 1
                            continue
                        events_claimed += 1
                        dte_events_claimed += 1
                        if channel == "shadow":
                            shadow_recorded += 1
                            continue
                    else:
                        existing = item.existing_state
                        cooldown_until = min(
                            MAX_SQLITE_INT64,
                            claim_now_ms + item.cooldown_minutes * 60_000,
                        )
                        claim_state = OptionsMonitorStateRecord(
                            state_key=item.state_key,
                            hit_streak=item.new_streak,
                            last_obs_key=item.obs_key,
                            last_level=(
                                item.severity
                                if channel == "live"
                                else (existing.last_level if existing is not None else "")
                            ),
                            last_digest=(
                                item.digest
                                if channel == "live"
                                else (existing.last_digest if existing is not None else "")
                            ),
                            last_live_at_ms=(
                                claim_now_ms
                                if channel == "live"
                                else (existing.last_live_at_ms if existing is not None else 0)
                            ),
                            live_cooldown_until_ms=(
                                cooldown_until
                                if channel == "live"
                                else (
                                    existing.live_cooldown_until_ms
                                    if existing is not None
                                    else 0
                                )
                            ),
                            last_shadow_at_ms=(
                                claim_now_ms
                                if channel == "shadow"
                                else (existing.last_shadow_at_ms if existing is not None else 0)
                            ),
                            shadow_cooldown_until_ms=(
                                cooldown_until
                                if channel == "shadow"
                                else (
                                    existing.shadow_cooldown_until_ms
                                    if existing is not None
                                    else 0
                                )
                            ),
                            state_version=max(1, item.expected_state_version),
                            updated_at_ms=claim_now_ms,
                        )
                        if item.kind == "rule":
                            event_key = (
                                f"rule:{item.source_id}:r{item.expected_revision}:{channel}:"
                                f"{item.trigger_kind}:{item.obs_key}"
                            )[:256]
                            event = OptionsAlertEventCreate(
                                event_key=event_key,
                                source_type="rule",
                                source_id=item.source_id,
                                trigger_kind=item.trigger_kind,
                                severity=item.severity,
                                exchange=item.exchange,
                                underlying=item.underlying,
                                symbol=item.symbol[:80],
                                title=item.title,
                                message_text=message_text,
                                payload_json=payload_json,
                                delivery_status=delivery_status,
                                created_at_ms=claim_now_ms,
                            )
                            claimed, event_id = await self.repo.claim_rule_event_atomically(
                                rule_id=item.source_id,
                                expected_revision=item.expected_revision,
                                require_monitor_enabled=True,
                                state=claim_state,
                                event=event,
                                now_ms=claim_now_ms,
                                channel=channel,
                                expected_state_version=item.expected_state_version,
                            )
                        else:
                            event_key = (
                                f"pos:{item.source_id}:r{item.expected_revision}:{channel}:"
                                f"{item.trigger_kind}:{item.severity}:{item.obs_key}"
                            )[:256]
                            event = OptionsAlertEventCreate(
                                event_key=event_key,
                                source_type="position",
                                source_id=item.source_id,
                                trigger_kind=item.trigger_kind,
                                severity=item.severity,
                                exchange=item.exchange,
                                underlying=item.underlying,
                                symbol=item.symbol[:80],
                                title=item.title,
                                message_text=message_text,
                                payload_json=payload_json,
                                delivery_status=delivery_status,
                                created_at_ms=claim_now_ms,
                            )
                            claimed, event_id = await self.repo.claim_position_event_atomically(
                                pos_id=item.source_id,
                                expected_revision=item.expected_revision,
                                require_monitor_enabled=True,
                                state=claim_state,
                                event=event,
                                now_ms=claim_now_ms,
                                channel=channel,
                                expected_state_version=item.expected_state_version,
                            )

                        if not claimed or event_id is None:
                            claim_conflicts += 1
                            continue

                        if item.meta is not None:
                            item.meta.watermarks = item.next_watermarks
                            if channel == "live":
                                item.meta.last_live_obs_key = item.obs_key
                                if item.digest:
                                    item.meta.last_live_digest = item.digest
                            else:
                                item.meta.last_shadow_obs_key = item.obs_key
                                if item.digest:
                                    item.meta.last_shadow_digest = item.digest
                            await self._persist_meta(
                                base_state_key=item.state_key,
                                meta=item.meta,
                                existing_meta=item.meta_state,
                                expected_revision=item.expected_revision,
                                now_ms=claim_now_ms,
                            )

                        events_claimed += 1
                        if channel == "shadow":
                            shadow_recorded += 1
                            continue

                    # 真正获配 live 预算并完成原子占位后，在无 DB 锁状态下发送飞书。
                    remaining_live_budget -= 1
                    res = await self._deliver_feishu_event(
                        event_id=event_id,
                        text=message_text,
                        record_mobile=settings.record_mobile,
                        symbol=item.symbol or item.underlying,
                        severity=item.severity,
                    )
                    if res == "sent":
                        live_sent += 1
                    elif res == "delivery_unknown":
                        live_unknown += 1
                    else:
                        live_failed += 1

                # 兜底：任何因发送预算耗尽或策略阻断而未完成终态推进的已到期持仓，
                # 必须在本轮内无条件完成 open -> expired，绝不停留在 open 状态。
                for pos in list(pending_expiry_fallback.values()):
                    fb_ok, _ = await self.repo.transition_position_expired_and_record_event(
                        pos_id=pos.id,
                        expected_revision=pos.revision,
                        now_ms=self._now_ms(),
                        event=None,
                        require_monitor_enabled=False,
                    )
                    if fb_ok:
                        expired_transitioned += 1

                if not corrupted:
                    await self._maybe_prune_events(settings, now_ms=self._now_ms())

                # 汇总配置、数据源与投递三维度健康度，确保全源故障或全投递失败上报监督器。
                sources_ok = not (upstream_calls > 0 and fetch_errors >= upstream_calls)
                live_attempted = live_sent + live_unknown + live_failed
                delivery_ok = not (live_attempted > 0 and live_sent == 0)
                if corrupted:
                    cycle_error = "settings_corrupted"
                elif not sources_ok and not delivery_ok:
                    cycle_error = "all_sources_and_deliveries_failed"
                elif not sources_ok:
                    cycle_error = "all_sources_failed"
                elif not delivery_ok:
                    cycle_error = "all_deliveries_failed"

                cycle_ok = (not corrupted) and sources_ok and delivery_ok
                self._last_cycle_ok = cycle_ok
                self._last_cycle_error = cycle_error
                self._last_cycle_finished_at_ms = self._now_ms()
                return {
                    "ok": cycle_ok,
                    "sources_ok": sources_ok,
                    "delivery_ok": delivery_ok,
                    "cycle_error": cycle_error,
                    "mode": mode,
                    "now_ms": started_ms,
                    "poll_interval_seconds": settings.poll_interval_seconds,
                    "expired_transitioned": expired_transitioned,
                    "dte_events_claimed": dte_events_claimed,
                    "rules_evaluated": rules_evaluated,
                    "positions_evaluated": positions_evaluated,
                    "events_claimed": events_claimed,
                    "claim_conflicts": claim_conflicts,
                    "live_sent": live_sent,
                    "live_unknown": live_unknown,
                    "live_failed": live_failed,
                    "shadow_recorded": shadow_recorded,
                    "fetch_errors": fetch_errors,
                    "upstream_calls": upstream_calls,
                }
            except Exception as exc:
                self._last_cycle_ok = False
                self._last_cycle_error = type(exc).__name__
                self._last_cycle_finished_at_ms = self._now_ms()
                raise
            finally:
                chains.clear()
                benchmarks.clear()
                perps.clear()

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        """后台常驻监控循环：按周期运行 run_once、上报心跳并优雅响应停机。"""
        self._running = True
        try:
            while not stop_event.is_set():
                poll_interval = 60
                try:
                    summary = await self.run_once()
                    poll_interval = int(summary.get("poll_interval_seconds", 60))
                    self.beat_fn(MONITOR_TASK_NAME, bool(summary.get("ok", True)))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("期权雷达监控本轮执行异常: error=%s", type(exc).__name__)
                    self.beat_fn(MONITOR_TASK_NAME, False)

                if stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=max(1, poll_interval))
                except TimeoutError:
                    continue
        finally:
            self._running = False

    async def send_test_notify(self) -> OptionsTestNotifyResponse:
        """受硬门禁与 60s 全局持久化冷却保护的飞书测试通知发送接口。"""
        if (
            not self.feishu_live_send_enabled
            or not self.feishu_webhook_configured
            or self.feishu_notifier is None
        ):
            return OptionsTestNotifyResponse(
                ok=False,
                delivery_status="failed",
                event_id=None,
                message="飞书实发未启用或 Webhook 未配置，已阻止发送测试通知",
                cooldown_remaining_seconds=0,
            )

        now_ms = self._now_ms()
        claimed, remaining = await self.repo.claim_test_notify_slot(now_ms=now_ms)
        if not claimed:
            raise OptionsMonitorRateLimitError(
                f"测试通知冷却中，请 {remaining} 秒后再试",
                retry_after_seconds=remaining,
            )

        event = OptionsAlertEventCreate(
            event_key=f"test:options_radar:{now_ms}:{uuid4().hex[:8]}",
            source_type="test",
            source_id="test_notify",
            trigger_kind="test_notify",
            severity="info",
            exchange="",
            underlying="",
            symbol="",
            title="期权雷达监控飞书测试通知",
            message_text=(
                f"【期权雷达·测试通知】\n"
                f"时间：{_format_utc8_time(now_ms)}\n"
                f"状态：飞书 Webhook 连通性测试。\n"
                f"说明：本消息仅用于验证期权雷达监控推送通道，不代表市场交易信号，"
                f"且不会写入手机端告警记录。"
            ),
            payload_json=encode_event_payload({"kind": "test_notify", "ts_ms": now_ms}),
            delivery_status="delivery_unknown",
            created_at_ms=now_ms,
        )
        event_id = await self.repo.record_test_notify_event(event)
        status = await self._deliver_feishu_event(
            event_id=event_id,
            text=event.message_text,
            record_mobile=False,
            symbol=None,
            severity="info",
        )
        if status == "sent":
            return OptionsTestNotifyResponse(
                ok=True,
                delivery_status="sent",
                event_id=event_id,
                message="飞书测试通知发送成功",
                cooldown_remaining_seconds=TEST_NOTIFY_COOLDOWN_SECONDS,
            )
        if status == "delivery_unknown":
            return OptionsTestNotifyResponse(
                ok=False,
                delivery_status="delivery_unknown",
                event_id=event_id,
                message="飞书测试通知投递状态未知（请求超时或状态回写异常），请稍后核实切勿盲目重发",
                cooldown_remaining_seconds=TEST_NOTIFY_COOLDOWN_SECONDS,
            )
        return OptionsTestNotifyResponse(
            ok=False,
            delivery_status="failed",
            event_id=event_id,
            message="飞书测试通知发送失败，请检查 Webhook 配置",
            cooldown_remaining_seconds=TEST_NOTIFY_COOLDOWN_SECONDS,
        )

    async def get_status(self) -> OptionsMonitorStatusResponse:
        """聚合监控开关、规则与持仓规模、投递健康态与测试推送冷却余量。"""
        now_ms = self._now_ms()
        settings, corrupted = await self.repo.get_settings_with_health()
        rules_total, rules_enabled = await self.repo.count_rules()
        positions_total, positions_open = await self.repo.count_positions()
        delivery_unknown_count = await self.repo.count_delivery_unknown()
        last_sent_at_ms = await self.repo.get_last_sent_at_ms()
        test_cd = await self.repo.get_test_notify_cooldown_remaining_seconds(now_ms=now_ms)
        mode = self.effective_mode(settings, settings_corrupted=corrupted)
        last_error = self._last_cycle_error
        if corrupted and last_error is None:
            last_error = "settings_corrupted"

        return OptionsMonitorStatusResponse(
            env_monitor_enabled=self.env_monitor_enabled,
            env_notify_enabled=self.env_notify_enabled,
            feishu_live_send_enabled=self.feishu_live_send_enabled,
            feishu_webhook_configured=self.feishu_webhook_configured,
            effective_mode=mode,
            running=self._running,
            in_quiet_hours=is_in_quiet_hours_utc8(settings, now_ms),
            settings=settings,
            rules_total=rules_total,
            rules_enabled=rules_enabled,
            positions_open=positions_open,
            positions_total=positions_total,
            delivery_unknown_count=delivery_unknown_count,
            last_sent_at_ms=last_sent_at_ms,
            last_cycle_started_at_ms=self._last_cycle_started_at_ms,
            last_cycle_finished_at_ms=self._last_cycle_finished_at_ms,
            last_cycle_ok=self._last_cycle_ok,
            last_cycle_error=last_error,
            test_notify_cooldown_remaining_seconds=test_cd,
        )

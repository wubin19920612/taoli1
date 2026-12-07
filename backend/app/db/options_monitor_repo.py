"""期权雷达二期 M3 监控规则、持仓与告警事件的原子 SQLite 仓储。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import uuid4
from weakref import WeakKeyDictionary

import aiosqlite
from pydantic import BaseModel, ValidationError

from app.db.database import connect_database, isolated_write_transaction
from app.models.options_monitor import (
    MAX_ALERT_RULES,
    MAX_LIST_EVENTS_LIMIT,
    MAX_OPEN_POSITIONS,
    MAX_SQLITE_INT64,
    OPTIONS_MONITOR_SETTINGS_KEY,
    TEST_NOTIFY_COOLDOWN_SECONDS,
    AlertChannel,
    DteMilestone,
    OptionsAlertEventCreate,
    OptionsAlertEventRecord,
    OptionsAlertRuleCreate,
    OptionsAlertRuleRecord,
    OptionsAlertRuleUpdate,
    OptionsMonitorSettings,
    OptionsMonitorStateRecord,
    OptionsPositionCloseRequest,
    OptionsPositionCreate,
    OptionsPositionRecord,
    OptionsPositionUpdate,
    PositionStatus,
    decimal_to_str,
    is_in_quiet_hours_utc8,
    parse_rule_params,
    sanitize_delivery_error,
    severity_rank,
    validate_position_currency,
    validate_position_pricing_and_currency,
    validate_rule_exchange,
    validate_take_profit_pct,
)
from app.models.options_put import D

logger = logging.getLogger(__name__)

OPTIONS_MONITOR_DB_CACHE_SIZE_KIB = 512
TEST_NOTIFY_STATE_KEY = "sys:test_notify"

_LOCKS: WeakKeyDictionary[aiosqlite.Connection, asyncio.Lock] = WeakKeyDictionary()

_RULE_COLUMNS = (
    "id",
    "name",
    "rule_type",
    "enabled",
    "exchange",
    "underlying",
    "params_json",
    "cooldown_minutes",
    "confirm_hits",
    "revision",
    "created_at_ms",
    "updated_at_ms",
)

_POSITION_COLUMNS = (
    "id",
    "status",
    "exchange",
    "underlying",
    "symbol",
    "side",
    "position_side",
    "strike",
    "expiry_ms",
    "unit",
    "settlement_type",
    "contract_verified",
    "quantity_contracts",
    "entry_price_usd",
    "entry_native_price",
    "entry_fee_amount",
    "entry_fee_currency",
    "opened_at_ms",
    "notes",
    "alerts_enabled",
    "cooldown_minutes",
    "remind_dte_hours_json",
    "dte_notified_hours_json",
    "take_profit_pct",
    "stop_loss_pct",
    "itm_alert_buffer_pct",
    "max_abs_delta_alert",
    "closed_at_ms",
    "close_price",
    "close_price_currency",
    "close_fee_amount",
    "close_fee_known",
    "revision",
    "created_at_ms",
    "updated_at_ms",
)

_STATE_COLUMNS = (
    "state_key",
    "hit_streak",
    "last_obs_key",
    "last_level",
    "last_digest",
    "last_live_at_ms",
    "live_cooldown_until_ms",
    "last_shadow_at_ms",
    "shadow_cooldown_until_ms",
    "state_version",
    "updated_at_ms",
)

_EVENT_INSERT_COLUMNS = (
    "event_key",
    "source_type",
    "source_id",
    "trigger_kind",
    "severity",
    "exchange",
    "underlying",
    "symbol",
    "title",
    "message_text",
    "payload_json",
    "delivery_status",
    "delivery_error",
    "created_at_ms",
    "delivered_at_ms",
)

_EVENT_SELECT_COLUMNS = ("id", *_EVENT_INSERT_COLUMNS)

_INSERT_EVENT_SQL = f"""
    INSERT INTO options_alert_events ({", ".join(_EVENT_INSERT_COLUMNS)})
    VALUES ({", ".join("?" for _ in _EVENT_INSERT_COLUMNS)})
    ON CONFLICT(event_key) DO NOTHING
"""

_POSITION_RESET_FIELDS: frozenset[str] = frozenset(
    {
        "quantity_contracts",
        "entry_price_usd",
        "entry_native_price",
        "entry_fee_amount",
        "entry_fee_currency",
        "alerts_enabled",
        "take_profit_pct",
        "stop_loss_pct",
        "itm_alert_buffer_pct",
        "max_abs_delta_alert",
    }
)


class OptionsMonitorRepoError(Exception):
    """期权监控仓储基础领域异常。"""


class OptionsMonitorQuotaError(OptionsMonitorRepoError):
    """规则或活跃持仓超过硬上限异常。"""


class OptionsMonitorNotFoundError(OptionsMonitorRepoError):
    """目标规则或持仓不存在异常。"""


class OptionsMonitorConflictError(OptionsMonitorRepoError):
    """状态冲突、终态保护、版本冲突或幂等平仓参数不一致异常。"""


class OptionsMonitorRateLimitError(OptionsMonitorRepoError):
    """冷却限流异常（如测试通知 60 秒全局冷却）。"""

    def __init__(self, message: str, *, retry_after_seconds: int = 0) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(0, int(retry_after_seconds))


async def connect_options_monitor_db(path: str, *, uri: bool = False) -> aiosqlite.Connection:
    """打开期权监控专用 SQLite 连接（固定 512 KiB 页缓存以保护小内存宿主机）。"""
    return await connect_database(
        path,
        uri=uri,
        cache_size_kib=OPTIONS_MONITOR_DB_CACHE_SIZE_KIB,
    )


def _decimal_to_str(val: Decimal) -> str:
    """校验有限性及位数边界后，无损格式化为无科学计数法的十进制字符串。"""
    return decimal_to_str(val)


def _opt_decimal_to_str(value: Decimal | None) -> str | None:
    return None if value is None else _decimal_to_str(value)


def _str_to_opt_decimal(value: str | None) -> Decimal | None:
    return None if value is None else D(value)


def _validate_timestamp_ms(
    value: int,
    *,
    name: str = "now_ms",
    allow_zero: bool = False,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数")  # noqa: TRY004
    lower = 0 if allow_zero else 1
    if not lower <= value <= MAX_SQLITE_INT64:
        raise ValueError(f"{name} 须在 {lower} 至 {MAX_SQLITE_INT64} 之间")
    return value


def _validate_revision(value: int, *, name: str = "expected_revision") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_SQLITE_INT64:
        raise ValueError(f"{name} 须为正整数且不超过 SQLite int64 上限")
    return value


def _revalidate_model[TModel: BaseModel](
    model_cls: type[TModel],
    value: TModel | dict[str, Any],
) -> TModel:
    """在仓储边界强制重验模型字段，防止外部篡改嵌套可变容器绕过校验。"""
    if isinstance(value, BaseModel):
        return model_cls.model_validate(value.model_dump())
    return model_cls.model_validate(value)


def _revalidate_patch[TModel: BaseModel](model_cls: type[TModel], patch: TModel) -> TModel:
    """仅对显式设置的补丁字段做边界重验，完整保留 `model_fields_set`（含显式 None）。"""
    raw: dict[str, Any] = {}
    for field_name in patch.model_fields_set:
        val = getattr(patch, field_name)
        if isinstance(val, BaseModel):
            raw[field_name] = val.model_dump()
        elif isinstance(val, list):
            raw[field_name] = list(val)
        elif isinstance(val, dict):
            raw[field_name] = dict(val)
        else:
            raw[field_name] = val
    return model_cls.model_validate(raw)


def _parse_json_strict(raw: str) -> Any:
    def _reject_constant(token: str) -> Any:
        raise ValueError(f"JSON 不允许包含非法常量: {token}")

    return json.loads(raw, parse_constant=_reject_constant)


def _encode_lossless_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _decimal_to_str(value)
    if isinstance(value, dict):
        return {k: _encode_lossless_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_encode_lossless_value(v) for v in value]
    return value


def _dump_rule_params_json(params: BaseModel) -> str:
    encoded = _encode_lossless_value(params.model_dump())
    return json.dumps(
        encoded,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _parse_remind_dte_hours_strict(raw: str) -> tuple[list[int], bool]:
    """严格解析 remind_dte_hours_json，返回 `(hours, corrupted)`；损坏时绝不静默伪造默认档位。"""
    try:
        parsed = _parse_json_strict(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return [], True
    if not isinstance(parsed, list):
        return [], True
    hours: set[int] = set()
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 720:
            return [], True
        hours.add(item)
    if len(hours) > 5:
        return [], True
    return sorted(hours, reverse=True), False


def _parse_dte_notified_strict(raw: str) -> tuple[list[DteMilestone], bool]:
    """严格解析 dte_notified_hours_json，返回 `(milestones, corrupted)`；损坏时保留标记禁止覆盖。"""
    try:
        parsed = _parse_json_strict(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return [], True
    if not isinstance(parsed, list):
        return [], True
    numeric: set[int] = set()
    has_expired = False
    for item in parsed:
        if item == "expired":
            has_expired = True
        elif isinstance(item, int) and not isinstance(item, bool) and 1 <= item <= 720:
            numeric.add(item)
        else:
            return [], True
    result: list[DteMilestone] = [*sorted(numeric, reverse=True)]
    if has_expired:
        result.append("expired")
    return result, False


def _dump_dte_notified(items: Iterable[DteMilestone]) -> str:
    numeric: set[int] = set()
    has_expired = False
    for item in items:
        if item == "expired":
            has_expired = True
        elif isinstance(item, int) and not isinstance(item, bool) and 1 <= item <= 720:
            numeric.add(item)
    ordered: list[DteMilestone] = [*sorted(numeric, reverse=True)]
    if has_expired:
        ordered.append("expired")
    return json.dumps(ordered, separators=(",", ":"))


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _prefix_filter(column: str, prefix: str) -> tuple[str, tuple[Any, ...]]:
    """构造索引友好且不受通配符 `_` / `%` 影响的前缀过滤条件。"""
    if not prefix:
        return "1 = 1", ()
    last_ord = ord(prefix[-1])
    if last_ord < 0x10FFFF:
        upper = f"{prefix[:-1]}{chr(last_ord + 1)}"
        return f"{column} >= ? AND {column} < ?", (prefix, upper)
    escaped = _escape_like(prefix)
    return f"{column} LIKE ? ESCAPE '\\'", (f"{escaped}%",)


def _root_or_descendant_filter(column: str, root_key: str) -> tuple[str, tuple[Any, ...]]:
    """统一匹配精确根键 `root_key` 或冒号后代键 `root_key:*`（防 `_`/`%` 误伤）。"""
    escaped_prefix = f"{_escape_like(root_key)}:%"
    return f"({column} = ? OR {column} LIKE ? ESCAPE '\\')", (root_key, escaped_prefix)


async def _delete_states_for_prefix(conn: aiosqlite.Connection, root_key: str) -> None:
    """删除精确根键及其所有 `root_key:*` 后代状态行。"""
    where_sql, params = _root_or_descendant_filter("state_key", root_key)
    await conn.execute(f"DELETE FROM options_monitor_state WHERE {where_sql}", params)


async def _reset_states_for_prefix(
    conn: aiosqlite.Connection,
    root_key: str,
    *,
    now_ms: int,
) -> None:
    """重置精确根键及其所有 `root_key:*` 后代状态行的防抖计数并推进 state_version（保留冷却）。"""
    where_sql, params = _root_or_descendant_filter("state_key", root_key)
    await conn.execute(
        f"""
        UPDATE options_monitor_state
        SET hit_streak = 0, last_obs_key = '',
            state_version = state_version + 1, updated_at_ms = ?
        WHERE {where_sql}
        """,
        (now_ms, *params),
    )


def _assert_claimable_event_status(event: OptionsAlertEventCreate) -> AlertChannel:
    """业务领用入口只接受 shadow 或 delivery_unknown 初态，返回推导通道。"""
    if event.delivery_status == "shadow":
        return "shadow"
    if event.delivery_status == "delivery_unknown":
        return "live"
    raise ValueError(
        f"业务告警领用仅允许 shadow 或 delivery_unknown 初态，实际为: {event.delivery_status}"
    )


def _resolve_claim_channel(
    event: OptionsAlertEventCreate,
    channel: AlertChannel | None,
) -> AlertChannel:
    inferred = _assert_claimable_event_status(event)
    if channel is not None:
        if channel not in ("live", "shadow"):
            raise ValueError(f"非法告警通道: {channel}")
        if channel != inferred:
            raise ValueError(
                f"channel={channel} 与 event.delivery_status={event.delivery_status} 不匹配"
            )
    return inferred


def _rule_from_row(row: aiosqlite.Row) -> OptionsAlertRuleRecord:
    raw_params = _parse_json_strict(row["params_json"])
    rule_type = row["rule_type"]
    params = parse_rule_params(rule_type, raw_params)
    return OptionsAlertRuleRecord(
        id=row["id"],
        name=row["name"],
        rule_type=rule_type,
        enabled=bool(row["enabled"]),
        exchange=row["exchange"],
        underlying=row["underlying"],
        params=params,
        cooldown_minutes=int(row["cooldown_minutes"]),
        confirm_hits=int(row["confirm_hits"]),
        revision=int(row["revision"]),
        created_at_ms=int(row["created_at_ms"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _position_from_row(row: aiosqlite.Row) -> OptionsPositionRecord:
    remind_hours, remind_corrupted = _parse_remind_dte_hours_strict(row["remind_dte_hours_json"])
    notified_hours, notified_corrupted = _parse_dte_notified_strict(row["dte_notified_hours_json"])
    corrupted = remind_corrupted or notified_corrupted
    if corrupted:
        logger.warning(
            "持仓提醒配置或已通知记录 JSON 损坏，已隔离提醒并保留原始值: pos_id=%s "
            "remind_corrupted=%s notified_corrupted=%s",
            row["id"],
            remind_corrupted,
            notified_corrupted,
        )
    return OptionsPositionRecord(
        id=row["id"],
        status=row["status"],
        exchange=row["exchange"],
        underlying=row["underlying"],
        symbol=row["symbol"],
        side=row["side"],
        position_side=row["position_side"],
        strike=D(row["strike"]),
        expiry_ms=int(row["expiry_ms"]),
        unit=D(row["unit"]),
        settlement_type=row["settlement_type"],
        contract_verified=bool(row["contract_verified"]),
        quantity_contracts=D(row["quantity_contracts"]),
        entry_price_usd=D(row["entry_price_usd"]),
        entry_native_price=_str_to_opt_decimal(row["entry_native_price"]),
        entry_fee_amount=D(row["entry_fee_amount"]),
        entry_fee_currency=row["entry_fee_currency"],
        opened_at_ms=int(row["opened_at_ms"]),
        notes=row["notes"],
        alerts_enabled=bool(row["alerts_enabled"]),
        alerts_config_corrupted=corrupted,
        cooldown_minutes=int(row["cooldown_minutes"]),
        remind_dte_hours=remind_hours,
        dte_notified_hours=notified_hours,
        take_profit_pct=_str_to_opt_decimal(row["take_profit_pct"]),
        stop_loss_pct=_str_to_opt_decimal(row["stop_loss_pct"]),
        itm_alert_buffer_pct=_str_to_opt_decimal(row["itm_alert_buffer_pct"]),
        max_abs_delta_alert=row["max_abs_delta_alert"],
        closed_at_ms=row["closed_at_ms"],
        close_price=_str_to_opt_decimal(row["close_price"]),
        close_price_currency=row["close_price_currency"],
        close_fee_amount=_str_to_opt_decimal(row["close_fee_amount"]),
        close_fee_known=bool(row["close_fee_known"]),
        revision=int(row["revision"]),
        created_at_ms=int(row["created_at_ms"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _state_from_row(row: aiosqlite.Row) -> OptionsMonitorStateRecord:
    return OptionsMonitorStateRecord(
        state_key=row["state_key"],
        hit_streak=int(row["hit_streak"]),
        last_obs_key=row["last_obs_key"],
        last_level=row["last_level"],
        last_digest=row["last_digest"],
        last_live_at_ms=int(row["last_live_at_ms"]),
        live_cooldown_until_ms=int(row["live_cooldown_until_ms"]),
        last_shadow_at_ms=int(row["last_shadow_at_ms"]),
        shadow_cooldown_until_ms=int(row["shadow_cooldown_until_ms"]),
        state_version=int(row["state_version"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _state_observation_fields(state: OptionsMonitorStateRecord) -> tuple[Any, ...]:
    return (
        state.hit_streak,
        state.last_obs_key,
        state.last_level,
        state.last_digest,
    )


def _event_from_row(row: aiosqlite.Row) -> OptionsAlertEventRecord:
    return OptionsAlertEventRecord(
        id=int(row["id"]),
        event_key=row["event_key"],
        source_type=row["source_type"],
        source_id=row["source_id"],
        trigger_kind=row["trigger_kind"],
        severity=row["severity"],
        exchange=row["exchange"],
        underlying=row["underlying"],
        symbol=row["symbol"],
        title=row["title"],
        message_text=row["message_text"],
        payload_json=row["payload_json"],
        delivery_status=row["delivery_status"],
        delivery_error=row["delivery_error"],
        created_at_ms=int(row["created_at_ms"]),
        delivered_at_ms=row["delivered_at_ms"],
    )


def _event_params(event: OptionsAlertEventCreate) -> tuple[Any, ...]:
    return (
        event.event_key,
        event.source_type,
        event.source_id,
        event.trigger_kind,
        event.severity,
        event.exchange,
        event.underlying,
        event.symbol,
        event.title,
        event.message_text,
        event.payload_json,
        event.delivery_status,
        event.delivery_error,
        event.created_at_ms,
        event.delivered_at_ms,
    )


class OptionsMonitorRepository:
    """期权雷达二期 M3 原子持久化仓储（须配合专用短事务连接，锁内严禁网络 I/O）。"""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn
        self._lock = _LOCKS.setdefault(conn, asyncio.Lock())

    @asynccontextmanager
    async def _write(self):
        async with self._lock:
            if self.conn.in_transaction:
                raise RuntimeError("期权监控数据库连接已存在未结束事务")
            async with isolated_write_transaction(self.conn), self.conn.execute("BEGIN IMMEDIATE"):
                yield

    async def _read_settings_with_health_unlocked(self) -> tuple[OptionsMonitorSettings, bool]:
        async with self.conn.execute(
            "SELECT payload FROM app_settings WHERE key = ?",
            (OPTIONS_MONITOR_SETTINGS_KEY,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return OptionsMonitorSettings(), False
        try:
            parsed = _parse_json_strict(row["payload"])
            return OptionsMonitorSettings.model_validate(parsed), False
        except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
            logger.warning(
                "期权监控全局设置损坏，已触发保护性停机（enabled=False）: key=%s error=%s",
                OPTIONS_MONITOR_SETTINGS_KEY,
                type(exc).__name__,
            )
            return OptionsMonitorSettings(enabled=False), True

    async def _check_monitor_policy_unlocked(
        self,
        *,
        require_monitor_enabled: bool,
        event: OptionsAlertEventCreate,
        now_ms: int,
    ) -> bool:
        """在写事务内复核全局总开关、配置健康度与 UTC+8 静默时段策略。"""
        if not require_monitor_enabled:
            return True
        settings, corrupted = await self._read_settings_with_health_unlocked()
        if corrupted or not settings.enabled:
            return False
        return not (
            event.delivery_status == "delivery_unknown"
            and is_in_quiet_hours_utc8(settings, now_ms)
            and not (settings.quiet_allow_critical and event.severity == "critical")
        )

    async def _get_rule_row_unlocked(self, rule_id: str) -> aiosqlite.Row | None:
        async with self.conn.execute(
            f"SELECT {', '.join(_RULE_COLUMNS)} FROM options_alert_rules WHERE id = ?",
            (rule_id,),
        ) as cur:
            return await cur.fetchone()

    async def _get_position_row_unlocked(self, pos_id: str) -> aiosqlite.Row | None:
        async with self.conn.execute(
            f"SELECT {', '.join(_POSITION_COLUMNS)} FROM options_positions WHERE id = ?",
            (pos_id,),
        ) as cur:
            return await cur.fetchone()

    async def _get_state_unlocked(self, state_key: str) -> OptionsMonitorStateRecord | None:
        async with self.conn.execute(
            f"SELECT {', '.join(_STATE_COLUMNS)} FROM options_monitor_state WHERE state_key = ?",
            (state_key,),
        ) as cur:
            row = await cur.fetchone()
        return _state_from_row(row) if row is not None else None

    async def _insert_event_unlocked(self, event: OptionsAlertEventCreate) -> int | None:
        async with self.conn.execute(_INSERT_EVENT_SQL, _event_params(event)) as cur:
            if cur.rowcount != 1:
                return None
            return int(cur.lastrowid)

    async def _claim_channel_state_and_event_unlocked(
        self,
        *,
        state: OptionsMonitorStateRecord,
        event: OptionsAlertEventCreate,
        channel: AlertChannel,
        now_ms: int,
        expected_state_version: int | None = None,
    ) -> tuple[bool, int | None]:
        """事务内重读状态、核验分通道冷却与同通道观测指纹、乐观写事件并分通道更新状态列。"""
        current = await self._get_state_unlocked(state.state_key)
        if current is not None:
            target_version = (
                state.state_version if expected_state_version is None else expected_state_version
            )
            if current.state_version != target_version:
                return False, None
            if channel == "live":
                is_upgrade = current.last_level != "" and severity_rank(
                    event.severity
                ) > severity_rank(current.last_level)
                if now_ms < current.live_cooldown_until_ms and not is_upgrade:
                    return False, None
                if (
                    state.last_obs_key != ""
                    and current.last_live_at_ms > 0
                    and current.last_live_at_ms >= current.last_shadow_at_ms
                    and state.last_obs_key == current.last_obs_key
                ):
                    return False, None
            else:
                if now_ms < current.shadow_cooldown_until_ms:
                    return False, None
                if (
                    state.last_obs_key != ""
                    and current.last_shadow_at_ms > 0
                    and current.last_shadow_at_ms >= current.last_live_at_ms
                    and state.last_obs_key == current.last_obs_key
                ):
                    return False, None
        elif expected_state_version not in (None, 0):
            return False, None

        event_id = await self._insert_event_unlocked(event)
        if event_id is None:
            return False, None

        updated_at_ms = state.updated_at_ms or now_ms
        if channel == "live":
            live_at_ms = state.last_live_at_ms or now_ms
            live_level = state.last_level or event.severity
            if current is None:
                await self.conn.execute(
                    """
                    INSERT INTO options_monitor_state (
                      state_key, hit_streak, last_obs_key, last_level, last_digest,
                      last_live_at_ms, live_cooldown_until_ms,
                      last_shadow_at_ms, shadow_cooldown_until_ms,
                      state_version, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 1, ?)
                    """,
                    (
                        state.state_key,
                        state.hit_streak,
                        state.last_obs_key,
                        live_level,
                        state.last_digest,
                        live_at_ms,
                        state.live_cooldown_until_ms,
                        updated_at_ms,
                    ),
                )
            else:
                async with self.conn.execute(
                    """
                    UPDATE options_monitor_state
                    SET hit_streak = ?, last_obs_key = ?, last_level = ?, last_digest = ?,
                        last_live_at_ms = ?, live_cooldown_until_ms = ?,
                        state_version = state_version + 1, updated_at_ms = ?
                    WHERE state_key = ? AND state_version = ?
                    """,
                    (
                        state.hit_streak,
                        state.last_obs_key,
                        live_level,
                        state.last_digest,
                        live_at_ms,
                        state.live_cooldown_until_ms,
                        updated_at_ms,
                        state.state_key,
                        current.state_version,
                    ),
                ) as cur:
                    if cur.rowcount != 1:
                        raise RuntimeError("并发更新监控状态版本失败")
        else:
            shadow_at_ms = state.last_shadow_at_ms or now_ms
            if current is None:
                await self.conn.execute(
                    """
                    INSERT INTO options_monitor_state (
                      state_key, hit_streak, last_obs_key, last_level, last_digest,
                      last_live_at_ms, live_cooldown_until_ms,
                      last_shadow_at_ms, shadow_cooldown_until_ms,
                      state_version, updated_at_ms
                    ) VALUES (?, ?, ?, '', '', 0, 0, ?, ?, 1, ?)
                    """,
                    (
                        state.state_key,
                        state.hit_streak,
                        state.last_obs_key,
                        shadow_at_ms,
                        state.shadow_cooldown_until_ms,
                        updated_at_ms,
                    ),
                )
            else:
                async with self.conn.execute(
                    """
                    UPDATE options_monitor_state
                    SET hit_streak = ?, last_obs_key = ?,
                        last_shadow_at_ms = ?, shadow_cooldown_until_ms = ?,
                        state_version = state_version + 1, updated_at_ms = ?
                    WHERE state_key = ? AND state_version = ?
                    """,
                    (
                        state.hit_streak,
                        state.last_obs_key,
                        shadow_at_ms,
                        state.shadow_cooldown_until_ms,
                        updated_at_ms,
                        state.state_key,
                        current.state_version,
                    ),
                ) as cur:
                    if cur.rowcount != 1:
                        raise RuntimeError("并发更新监控状态版本失败")

        return True, event_id

    # ------------------------------------------------------------------
    # 全局设置
    # ------------------------------------------------------------------

    async def get_settings_with_health(self) -> tuple[OptionsMonitorSettings, bool]:
        """读取全局监控设置及健康标记 `(settings, corrupted)`；损坏时强制保护性停机。"""
        async with self._lock:
            return await self._read_settings_with_health_unlocked()

    async def get_settings(self) -> OptionsMonitorSettings:
        """读取全局监控设置；首次无行返回默认值，配置损坏返回保护性停机 `enabled=False`。"""
        settings, _ = await self.get_settings_with_health()
        return settings

    async def save_settings(self, settings: OptionsMonitorSettings) -> OptionsMonitorSettings:
        """原子持久化全局监控设置至 app_settings['options_radar_monitor']。"""
        validated = _revalidate_model(OptionsMonitorSettings, settings)
        payload = json.dumps(
            validated.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        async with self._write():
            await self.conn.execute(
                """
                INSERT INTO app_settings (key, payload)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                """,
                (OPTIONS_MONITOR_SETTINGS_KEY, payload),
            )
        return validated

    async def patch_settings(self, updates: dict[str, Any]) -> OptionsMonitorSettings:
        """在单个 BEGIN IMMEDIATE 事务内读取最新设置、合并局部变更、校验并保存，防止跨连接丢更新。"""
        async with self._write():
            current, _corrupted = await self._read_settings_with_health_unlocked()
            merged_raw = current.model_dump() | dict(updates)
            validated = OptionsMonitorSettings.model_validate(merged_raw)
            payload = json.dumps(
                validated.model_dump(mode="json"),
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            await self.conn.execute(
                """
                INSERT INTO app_settings (key, payload)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET payload = excluded.payload
                """,
                (OPTIONS_MONITOR_SETTINGS_KEY, payload),
            )
        return validated

    # ------------------------------------------------------------------
    # 规则 CRUD
    # ------------------------------------------------------------------

    async def list_rules_with_diagnostics(
        self,
        *,
        enabled_only: bool = False,
    ) -> tuple[list[OptionsAlertRuleRecord], list[str]]:
        """按创建时间倒序列出有效规则，并隔离返回损坏规则 ID 列表（不拖垮整体列表）。"""
        sql = f"SELECT {', '.join(_RULE_COLUMNS)} FROM options_alert_rules"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY created_at_ms DESC, id ASC"
        async with self._lock, self.conn.execute(sql) as cur:
            rows = await cur.fetchall()
        valid: list[OptionsAlertRuleRecord] = []
        corrupted_ids: list[str] = []
        for row in rows:
            try:
                valid.append(_rule_from_row(row))
            except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
                corrupted_ids.append(str(row["id"]))
                logger.warning(
                    "跳过损坏的期权监控规则: rule_id=%s rule_type=%s error=%s",
                    row["id"],
                    row["rule_type"],
                    type(exc).__name__,
                )
        return valid, corrupted_ids

    async def list_rules(self, *, enabled_only: bool = False) -> list[OptionsAlertRuleRecord]:
        """按创建时间倒序列出有效监控规则（单条损坏自动脱敏告警并跳过）。"""
        valid, _ = await self.list_rules_with_diagnostics(enabled_only=enabled_only)
        return valid

    async def count_corrupted_rules(self) -> int:
        """统计当前参数损坏的规则条数。"""
        _, corrupted_ids = await self.list_rules_with_diagnostics(enabled_only=False)
        return len(corrupted_ids)

    async def get_rule(self, rule_id: str) -> OptionsAlertRuleRecord | None:
        """按 ID 查询单条监控规则。"""
        async with self._lock:
            row = await self._get_rule_row_unlocked(rule_id)
        return _rule_from_row(row) if row is not None else None

    async def count_rules(self) -> tuple[int, int]:
        """统计规则总数与已启用数量，返回 `(total, enabled)`。"""
        async with (
            self._lock,
            self.conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(enabled), 0) AS enabled "
                "FROM options_alert_rules"
            ) as cur,
        ):
            row = await cur.fetchone()
        if row is None:
            return 0, 0
        return int(row["total"]), int(row["enabled"])

    async def create_rule(
        self,
        data: OptionsAlertRuleCreate,
        *,
        now_ms: int,
    ) -> OptionsAlertRuleRecord:
        """同事务校验 40 条硬上限并创建新规则。"""
        _validate_timestamp_ms(now_ms, name="now_ms")
        validated = _revalidate_model(OptionsAlertRuleCreate, data)
        params_json = _dump_rule_params_json(validated.params)
        rule_id = uuid4().hex
        async with self._write():
            async with self.conn.execute("SELECT COUNT(*) AS cnt FROM options_alert_rules") as cur:
                row = await cur.fetchone()
            if row is not None and int(row["cnt"]) >= MAX_ALERT_RULES:
                raise OptionsMonitorQuotaError(f"监控规则数量已达上限（最多 {MAX_ALERT_RULES} 条）")
            await self.conn.execute(
                f"INSERT INTO options_alert_rules ({', '.join(_RULE_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _RULE_COLUMNS)})",
                (
                    rule_id,
                    validated.name,
                    validated.rule_type,
                    int(validated.enabled),
                    validated.exchange,
                    validated.underlying,
                    params_json,
                    validated.cooldown_minutes,
                    validated.confirm_hits,
                    1,
                    now_ms,
                    now_ms,
                ),
            )
        return OptionsAlertRuleRecord(
            id=rule_id,
            name=validated.name,
            rule_type=validated.rule_type,
            enabled=validated.enabled,
            exchange=validated.exchange,
            underlying=validated.underlying,
            params=validated.params,
            cooldown_minutes=validated.cooldown_minutes,
            confirm_hits=validated.confirm_hits,
            revision=1,
            created_at_ms=now_ms,
            updated_at_ms=now_ms,
        )

    async def update_rule(
        self,
        rule_id: str,
        patch: OptionsAlertRuleUpdate,
        *,
        now_ms: int,
    ) -> OptionsAlertRuleRecord:
        """局部更新规则并自增 revision；支持乐观版本校验与完整新 params 修复损坏规则。"""
        _validate_timestamp_ms(now_ms, name="now_ms")
        validated_patch = _revalidate_patch(OptionsAlertRuleUpdate, patch)
        fields_set = validated_patch.model_fields_set
        for field_name in (
            "name",
            "enabled",
            "exchange",
            "underlying",
            "params",
            "cooldown_minutes",
            "confirm_hits",
        ):
            if field_name in fields_set and getattr(validated_patch, field_name) is None:
                raise ValueError(f"字段 {field_name} 不允许设置为 null")

        async with self._write():
            row = await self._get_rule_row_unlocked(rule_id)
            if row is None:
                raise OptionsMonitorNotFoundError(f"监控规则不存在: {rule_id}")

            existing_revision = int(row["revision"])
            if (
                validated_patch.expected_revision is not None
                and existing_revision != validated_patch.expected_revision
            ):
                raise OptionsMonitorConflictError(
                    f"监控规则版本冲突: expected={validated_patch.expected_revision}, "
                    f"actual={existing_revision}"
                )

            rule_type = row["rule_type"]
            existing_name = str(row["name"])
            existing_enabled = bool(row["enabled"])
            existing_exchange = row["exchange"]
            existing_underlying = row["underlying"]
            existing_cooldown = int(row["cooldown_minutes"])
            existing_confirm_hits = int(row["confirm_hits"])
            existing_created_at_ms = int(row["created_at_ms"])
            raw_existing_params_json = str(row["params_json"])

            new_name = (
                validated_patch.name
                if "name" in fields_set and validated_patch.name is not None
                else existing_name
            )
            new_enabled = (
                validated_patch.enabled
                if "enabled" in fields_set and validated_patch.enabled is not None
                else existing_enabled
            )
            new_exchange = (
                validated_patch.exchange
                if "exchange" in fields_set and validated_patch.exchange is not None
                else existing_exchange
            )
            new_underlying = (
                validated_patch.underlying
                if "underlying" in fields_set and validated_patch.underlying is not None
                else existing_underlying
            )
            new_cooldown = (
                validated_patch.cooldown_minutes
                if "cooldown_minutes" in fields_set and validated_patch.cooldown_minutes is not None
                else existing_cooldown
            )
            new_confirm_hits = (
                validated_patch.confirm_hits
                if "confirm_hits" in fields_set and validated_patch.confirm_hits is not None
                else existing_confirm_hits
            )

            validate_rule_exchange(rule_type, new_exchange)

            if "params" in fields_set and validated_patch.params is not None:
                # 传入完整新 params 时不依赖解析旧 params_json，允许直接覆盖修复损坏规则
                new_params = parse_rule_params(rule_type, validated_patch.params)
                new_params_json = _dump_rule_params_json(new_params)
                params_changed = new_params_json != raw_existing_params_json
            else:
                try:
                    existing_params = parse_rule_params(
                        rule_type, _parse_json_strict(raw_existing_params_json)
                    )
                except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
                    raise OptionsMonitorConflictError(
                        "规则参数 JSON 已损坏，请传入完整 params 字段进行覆盖修复"
                    ) from exc
                new_params = existing_params
                new_params_json = _dump_rule_params_json(existing_params)
                params_changed = False

            new_revision = existing_revision + 1
            async with self.conn.execute(
                """
                UPDATE options_alert_rules
                SET name = ?, enabled = ?, exchange = ?, underlying = ?, params_json = ?,
                    cooldown_minutes = ?, confirm_hits = ?, revision = ?, updated_at_ms = ?
                WHERE id = ? AND revision = ?
                """,
                (
                    new_name,
                    int(new_enabled),
                    new_exchange,
                    new_underlying,
                    new_params_json,
                    new_cooldown,
                    new_confirm_hits,
                    new_revision,
                    now_ms,
                    rule_id,
                    existing_revision,
                ),
            ) as cur:
                if cur.rowcount != 1:
                    raise OptionsMonitorConflictError("监控规则并发修改冲突")

            should_reset_streak = (
                params_changed
                or new_exchange != existing_exchange
                or new_underlying != existing_underlying
                or new_confirm_hits != existing_confirm_hits
                or new_enabled != existing_enabled
            )
            if should_reset_streak:
                await _reset_states_for_prefix(self.conn, f"rule:{rule_id}", now_ms=now_ms)

        return OptionsAlertRuleRecord(
            id=rule_id,
            name=new_name,
            rule_type=rule_type,
            enabled=new_enabled,
            exchange=new_exchange,
            underlying=new_underlying,
            params=new_params,
            cooldown_minutes=new_cooldown,
            confirm_hits=new_confirm_hits,
            revision=new_revision,
            created_at_ms=existing_created_at_ms,
            updated_at_ms=now_ms,
        )

    async def delete_rule(self, rule_id: str) -> bool:
        """同事务删除规则及其精确根键和全部后代状态行。"""
        async with self._write():
            async with self.conn.execute(
                "DELETE FROM options_alert_rules WHERE id = ?",
                (rule_id,),
            ) as cur:
                deleted = cur.rowcount > 0
            await _delete_states_for_prefix(self.conn, f"rule:{rule_id}")
        return deleted

    # ------------------------------------------------------------------
    # 持仓 CRUD 与终态事务
    # ------------------------------------------------------------------

    async def list_positions(
        self,
        *,
        status: PositionStatus | None = None,
    ) -> list[OptionsPositionRecord]:
        """列出持仓记录；默认活跃持仓优先并按到期时间升序排列。"""
        sql = f"SELECT {', '.join(_POSITION_COLUMNS)} FROM options_positions"
        params: tuple[Any, ...] = ()
        if status is not None:
            sql += " WHERE status = ?"
            params = (status,)
        sql += (
            " ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'closed' THEN 1 ELSE 2 END, "
            "expiry_ms ASC, created_at_ms DESC, id ASC"
        )
        async with self._lock, self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [_position_from_row(row) for row in rows]

    async def get_position(self, pos_id: str) -> OptionsPositionRecord | None:
        """按 ID 查询单笔持仓。"""
        async with self._lock:
            row = await self._get_position_row_unlocked(pos_id)
        return _position_from_row(row) if row is not None else None

    async def count_positions(self) -> tuple[int, int]:
        """统计持仓总数与活跃 `open` 持仓数，返回 `(total, open_count)`。"""
        async with (
            self._lock,
            self.conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END), 0) AS open_cnt "
                "FROM options_positions"
            ) as cur,
        ):
            row = await cur.fetchone()
        if row is None:
            return 0, 0
        return int(row["total"]), int(row["open_cnt"])

    async def create_position(
        self,
        data: OptionsPositionCreate,
        *,
        contract_verified: bool,
        now_ms: int,
    ) -> OptionsPositionRecord:
        """同事务校验 100 条活跃持仓硬上限与开仓时间顺序并创建持仓。"""
        _validate_timestamp_ms(now_ms, name="now_ms")
        validated = _revalidate_model(OptionsPositionCreate, data)
        opened_at_ms = validated.opened_at_ms if validated.opened_at_ms is not None else now_ms
        if opened_at_ms > validated.expiry_ms:
            raise ValueError("opened_at_ms 不能晚于 expiry_ms")
        pos_id = uuid4().hex
        remind_json = json.dumps(validated.remind_dte_hours, separators=(",", ":"))
        async with self._write():
            async with self.conn.execute(
                "SELECT COUNT(*) AS cnt FROM options_positions WHERE status = 'open'"
            ) as cur:
                row = await cur.fetchone()
            if row is not None and int(row["cnt"]) >= MAX_OPEN_POSITIONS:
                raise OptionsMonitorQuotaError(
                    f"活跃持仓数量已达上限（最多 {MAX_OPEN_POSITIONS} 条）"
                )
            await self.conn.execute(
                f"INSERT INTO options_positions ({', '.join(_POSITION_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _POSITION_COLUMNS)})",
                (
                    pos_id,
                    "open",
                    validated.exchange,
                    validated.underlying,
                    validated.symbol,
                    validated.side,
                    validated.position_side,
                    _decimal_to_str(validated.strike),
                    validated.expiry_ms,
                    _decimal_to_str(validated.unit),
                    validated.settlement_type,
                    int(bool(contract_verified)),
                    _decimal_to_str(validated.quantity_contracts),
                    _decimal_to_str(validated.entry_price_usd),
                    _opt_decimal_to_str(validated.entry_native_price),
                    _decimal_to_str(validated.entry_fee_amount),
                    validated.entry_fee_currency,
                    opened_at_ms,
                    validated.notes,
                    int(validated.alerts_enabled),
                    validated.cooldown_minutes,
                    remind_json,
                    "[]",
                    _opt_decimal_to_str(validated.take_profit_pct),
                    _opt_decimal_to_str(validated.stop_loss_pct),
                    _opt_decimal_to_str(validated.itm_alert_buffer_pct),
                    validated.max_abs_delta_alert,
                    None,
                    None,
                    None,
                    None,
                    0,
                    1,
                    now_ms,
                    now_ms,
                ),
            )
        return OptionsPositionRecord(
            id=pos_id,
            status="open",
            exchange=validated.exchange,
            underlying=validated.underlying,
            symbol=validated.symbol,
            side=validated.side,
            position_side=validated.position_side,
            strike=validated.strike,
            expiry_ms=validated.expiry_ms,
            unit=validated.unit,
            settlement_type=validated.settlement_type,
            contract_verified=bool(contract_verified),
            quantity_contracts=validated.quantity_contracts,
            entry_price_usd=validated.entry_price_usd,
            entry_native_price=validated.entry_native_price,
            entry_fee_amount=validated.entry_fee_amount,
            entry_fee_currency=validated.entry_fee_currency,
            opened_at_ms=opened_at_ms,
            notes=validated.notes,
            alerts_enabled=validated.alerts_enabled,
            alerts_config_corrupted=False,
            cooldown_minutes=validated.cooldown_minutes,
            remind_dte_hours=list(validated.remind_dte_hours),
            dte_notified_hours=[],
            take_profit_pct=validated.take_profit_pct,
            stop_loss_pct=validated.stop_loss_pct,
            itm_alert_buffer_pct=validated.itm_alert_buffer_pct,
            max_abs_delta_alert=validated.max_abs_delta_alert,
            closed_at_ms=None,
            close_price=None,
            close_price_currency=None,
            close_fee_amount=None,
            close_fee_known=False,
            revision=1,
            created_at_ms=now_ms,
            updated_at_ms=now_ms,
        )

    async def update_position(
        self,
        pos_id: str,
        patch: OptionsPositionUpdate,
        *,
        now_ms: int,
    ) -> OptionsPositionRecord:
        """局部更新活跃持仓并自增 revision；支持乐观版本校验并保留未修改的原始提醒 JSON。"""
        _validate_timestamp_ms(now_ms, name="now_ms")
        validated_patch = _revalidate_patch(OptionsPositionUpdate, patch)
        fields_set = validated_patch.model_fields_set
        for non_null_field in (
            "quantity_contracts",
            "entry_price_usd",
            "entry_fee_amount",
            "entry_fee_currency",
            "notes",
            "alerts_enabled",
            "cooldown_minutes",
            "remind_dte_hours",
        ):
            if non_null_field in fields_set and getattr(validated_patch, non_null_field) is None:
                raise ValueError(f"字段 {non_null_field} 不允许设置为 null")

        async with self._write():
            row = await self._get_position_row_unlocked(pos_id)
            if row is None:
                raise OptionsMonitorNotFoundError(f"持仓不存在: {pos_id}")
            existing = _position_from_row(row)
            if existing.status != "open":
                raise OptionsMonitorConflictError(
                    f"非活跃持仓不允许编辑（当前状态: {existing.status}）"
                )
            if (
                validated_patch.expected_revision is not None
                and existing.revision != validated_patch.expected_revision
            ):
                raise OptionsMonitorConflictError(
                    f"持仓版本冲突: expected={validated_patch.expected_revision}, "
                    f"actual={existing.revision}"
                )

            new_qty = (
                validated_patch.quantity_contracts
                if "quantity_contracts" in fields_set
                and validated_patch.quantity_contracts is not None
                else existing.quantity_contracts
            )
            new_entry_usd = (
                validated_patch.entry_price_usd
                if "entry_price_usd" in fields_set and validated_patch.entry_price_usd is not None
                else existing.entry_price_usd
            )
            new_entry_native = (
                validated_patch.entry_native_price
                if "entry_native_price" in fields_set
                else existing.entry_native_price
            )
            new_fee_amount = (
                validated_patch.entry_fee_amount
                if "entry_fee_amount" in fields_set
                and validated_patch.entry_fee_amount is not None
                else existing.entry_fee_amount
            )
            new_fee_currency = (
                validated_patch.entry_fee_currency
                if "entry_fee_currency" in fields_set
                and validated_patch.entry_fee_currency is not None
                else existing.entry_fee_currency
            )
            new_notes = (
                validated_patch.notes
                if "notes" in fields_set and validated_patch.notes is not None
                else existing.notes
            )
            new_alerts_enabled = (
                validated_patch.alerts_enabled
                if "alerts_enabled" in fields_set and validated_patch.alerts_enabled is not None
                else existing.alerts_enabled
            )
            new_cooldown = (
                validated_patch.cooldown_minutes
                if "cooldown_minutes" in fields_set
                and validated_patch.cooldown_minutes is not None
                else existing.cooldown_minutes
            )
            if "remind_dte_hours" in fields_set and validated_patch.remind_dte_hours is not None:
                remind_json_to_store = json.dumps(
                    validated_patch.remind_dte_hours, separators=(",", ":")
                )
            else:
                # 未显式修改提醒档位时保留原始 JSON，避免覆盖损坏配置证据
                remind_json_to_store = str(row["remind_dte_hours_json"])
            new_tp = (
                validated_patch.take_profit_pct
                if "take_profit_pct" in fields_set
                else existing.take_profit_pct
            )
            new_sl = (
                validated_patch.stop_loss_pct
                if "stop_loss_pct" in fields_set
                else existing.stop_loss_pct
            )
            new_itm_buf = (
                validated_patch.itm_alert_buffer_pct
                if "itm_alert_buffer_pct" in fields_set
                else existing.itm_alert_buffer_pct
            )
            new_max_delta = (
                validated_patch.max_abs_delta_alert
                if "max_abs_delta_alert" in fields_set
                else existing.max_abs_delta_alert
            )

            validate_position_pricing_and_currency(
                existing.exchange,
                existing.settlement_type,
                existing.underlying,
                entry_native_price=new_entry_native,
                entry_fee_currency=new_fee_currency,
            )
            validate_take_profit_pct(existing.position_side, new_tp)

            new_revision = existing.revision + 1
            async with self.conn.execute(
                """
                UPDATE options_positions
                SET quantity_contracts = ?, entry_price_usd = ?, entry_native_price = ?,
                    entry_fee_amount = ?, entry_fee_currency = ?, notes = ?,
                    alerts_enabled = ?, cooldown_minutes = ?, remind_dte_hours_json = ?,
                    take_profit_pct = ?, stop_loss_pct = ?, itm_alert_buffer_pct = ?,
                    max_abs_delta_alert = ?, revision = ?, updated_at_ms = ?
                WHERE id = ? AND status = 'open' AND revision = ?
                """,
                (
                    _decimal_to_str(new_qty),
                    _decimal_to_str(new_entry_usd),
                    _opt_decimal_to_str(new_entry_native),
                    _decimal_to_str(new_fee_amount),
                    new_fee_currency,
                    new_notes,
                    int(new_alerts_enabled),
                    new_cooldown,
                    remind_json_to_store,
                    _opt_decimal_to_str(new_tp),
                    _opt_decimal_to_str(new_sl),
                    _opt_decimal_to_str(new_itm_buf),
                    new_max_delta,
                    new_revision,
                    now_ms,
                    pos_id,
                    existing.revision,
                ),
            ) as cur:
                if cur.rowcount != 1:
                    raise OptionsMonitorConflictError("持仓并发修改冲突")

            if fields_set.intersection(_POSITION_RESET_FIELDS):
                await _reset_states_for_prefix(self.conn, f"pos:{pos_id}", now_ms=now_ms)

            updated_row = await self._get_position_row_unlocked(pos_id)
            assert updated_row is not None
            return _position_from_row(updated_row)

    async def close_position(
        self,
        pos_id: str,
        req: OptionsPositionCloseRequest,
        *,
        now_ms: int,
    ) -> OptionsPositionRecord:
        """整笔手动平仓：先判到期终态，同参数重试幂等返回已有记录，支持乐观版本保护。"""
        _validate_timestamp_ms(now_ms, name="now_ms")
        validated = _revalidate_model(OptionsPositionCloseRequest, req)
        async with self._write():
            row = await self._get_position_row_unlocked(pos_id)
            if row is None:
                raise OptionsMonitorNotFoundError(f"持仓不存在: {pos_id}")
            existing = _position_from_row(row)

            # 先判到期终态，避免币种校验遮蔽终态冲突错误类型
            if existing.status == "expired":
                raise OptionsMonitorConflictError("已到期持仓不可再执行手动平仓")

            if existing.status == "closed":
                notes_match = validated.notes is None or existing.notes == validated.notes
                closed_at_match = (
                    validated.closed_at_ms is None
                    or existing.closed_at_ms == validated.closed_at_ms
                )
                if (
                    existing.close_price == validated.close_price
                    and existing.close_price_currency == validated.close_price_currency
                    and existing.close_fee_amount == validated.close_fee_amount
                    and existing.close_fee_known == validated.close_fee_known
                    and notes_match
                    and closed_at_match
                ):
                    return existing
                raise OptionsMonitorConflictError("持仓已平仓且平仓参数与既有记录冲突")

            if (
                validated.expected_revision is not None
                and existing.revision != validated.expected_revision
            ):
                raise OptionsMonitorConflictError(
                    f"持仓版本冲突: expected={validated.expected_revision}, "
                    f"actual={existing.revision}"
                )

            validate_position_currency(
                existing.exchange,
                existing.underlying,
                validated.close_price_currency,
                field_name="close_price_currency",
            )

            closed_at_ms = validated.closed_at_ms if validated.closed_at_ms is not None else now_ms
            if closed_at_ms < existing.opened_at_ms:
                raise ValueError("closed_at_ms 不能早于 opened_at_ms")
            notes = validated.notes if validated.notes is not None else existing.notes
            new_revision = existing.revision + 1
            async with self.conn.execute(
                """
                UPDATE options_positions
                SET status = 'closed', closed_at_ms = ?, close_price = ?,
                    close_price_currency = ?, close_fee_amount = ?, close_fee_known = ?,
                    notes = ?, revision = ?, updated_at_ms = ?
                WHERE id = ? AND status = 'open' AND revision = ?
                """,
                (
                    closed_at_ms,
                    _decimal_to_str(validated.close_price),
                    validated.close_price_currency,
                    _opt_decimal_to_str(validated.close_fee_amount),
                    int(validated.close_fee_known),
                    notes,
                    new_revision,
                    now_ms,
                    pos_id,
                    existing.revision,
                ),
            ) as cur:
                if cur.rowcount != 1:
                    raise OptionsMonitorConflictError("持仓并发平仓冲突")
            await _delete_states_for_prefix(self.conn, f"pos:{pos_id}")
            updated_row = await self._get_position_row_unlocked(pos_id)
            assert updated_row is not None
            return _position_from_row(updated_row)

    async def delete_position(self, pos_id: str) -> bool:
        """同事务删除持仓及其精确根键与全部 `pos:{id}:*` 监控状态行。"""
        async with self._write():
            async with self.conn.execute(
                "DELETE FROM options_positions WHERE id = ?",
                (pos_id,),
            ) as cur:
                deleted = cur.rowcount > 0
            await _delete_states_for_prefix(self.conn, f"pos:{pos_id}")
        return deleted

    async def transition_position_expired_and_record_event(
        self,
        *,
        pos_id: str,
        expected_revision: int,
        now_ms: int,
        event: OptionsAlertEventCreate | None = None,
        require_monitor_enabled: bool = False,
    ) -> tuple[bool, int | None]:
        """单事务乐观推进 `open -> expired` 并可选落库到期事件（零半提交，事务内验到期）。"""
        _validate_timestamp_ms(now_ms, name="now_ms")
        _validate_revision(expected_revision)

        validated_event: OptionsAlertEventCreate | None = None
        if event is not None:
            validated_event = _revalidate_model(OptionsAlertEventCreate, event)
            _assert_claimable_event_status(validated_event)
            if (
                validated_event.source_type != "position"
                or validated_event.source_id != pos_id
                or validated_event.trigger_kind != "expired"
            ):
                raise ValueError(
                    "到期事件必须严格绑定 source_type='position'、对应 pos_id 且 trigger_kind='expired'"
                )

        async with self._write():
            if validated_event is not None and not await self._check_monitor_policy_unlocked(
                require_monitor_enabled=require_monitor_enabled,
                event=validated_event,
                now_ms=now_ms,
            ):
                return False, None

            async with self.conn.execute(
                """
                SELECT status, revision, alerts_enabled, expiry_ms, dte_notified_hours_json
                FROM options_positions
                WHERE id = ?
                """,
                (pos_id,),
            ) as cur:
                row = await cur.fetchone()
            if (
                row is None
                or row["status"] != "open"
                or int(row["revision"]) != expected_revision
                or int(row["expiry_ms"]) > now_ms
            ):
                return False, None

            if validated_event is not None and not bool(row["alerts_enabled"]):
                return False, None

            notified, notified_corrupted = _parse_dte_notified_strict(
                row["dte_notified_hours_json"]
            )
            if validated_event is not None:
                if notified_corrupted or "expired" in notified:
                    return False, None
                # 必须在任何持仓/状态修改前先占位事件键，冲突直接早返回确保零半提交
                event_id = await self._insert_event_unlocked(validated_event)
                if event_id is None:
                    return False, None
            else:
                event_id = None

            updated_notified_json = (
                str(row["dte_notified_hours_json"])
                if notified_corrupted
                else _dump_dte_notified([*notified, "expired"])
            )

            async with self.conn.execute(
                """
                UPDATE options_positions
                SET status = 'expired', dte_notified_hours_json = ?,
                    revision = revision + 1, updated_at_ms = ?
                WHERE id = ? AND revision = ? AND status = 'open'
                """,
                (updated_notified_json, now_ms, pos_id, expected_revision),
            ) as cur:
                if cur.rowcount != 1:
                    raise RuntimeError("持仓到期状态推进并发冲突，已回滚事务")

            await _delete_states_for_prefix(self.conn, f"pos:{pos_id}")
            return True, event_id

    async def record_position_dte_milestone_and_event(
        self,
        *,
        pos_id: str,
        expected_revision: int,
        milestone_hours: int,
        event: OptionsAlertEventCreate,
        now_ms: int,
        require_monitor_enabled: bool = True,
        shadow_cooldown_ms: int | None = None,
    ) -> tuple[bool, int | None]:
        """单事务乐观记录持仓到期里程碑并写事件（shadow 走状态表冷却不消耗永久档位）。"""
        if (
            isinstance(milestone_hours, bool)
            or not isinstance(milestone_hours, int)
            or not 1 <= milestone_hours <= 720
        ):
            raise ValueError("milestone_hours 须为 1 至 720 之间的整数")
        _validate_timestamp_ms(now_ms, name="now_ms")
        _validate_revision(expected_revision)
        if shadow_cooldown_ms is not None and (
            isinstance(shadow_cooldown_ms, bool)
            or not isinstance(shadow_cooldown_ms, int)
            or shadow_cooldown_ms <= 0
        ):
            raise ValueError("shadow_cooldown_ms 须为正整数")

        validated_event = _revalidate_model(OptionsAlertEventCreate, event)
        channel = _assert_claimable_event_status(validated_event)
        expected_trigger = f"dte_{milestone_hours}h"
        if (
            validated_event.source_type != "position"
            or validated_event.source_id != pos_id
            or validated_event.trigger_kind != expected_trigger
        ):
            raise ValueError(
                f"里程碑事件必须绑定 source_type='position'、对应 pos_id 且 "
                f"trigger_kind='{expected_trigger}'"
            )

        async with self._write():
            if not await self._check_monitor_policy_unlocked(
                require_monitor_enabled=require_monitor_enabled,
                event=validated_event,
                now_ms=now_ms,
            ):
                return False, None

            async with self.conn.execute(
                """
                SELECT status, revision, alerts_enabled, expiry_ms, cooldown_minutes,
                       remind_dte_hours_json, dte_notified_hours_json
                FROM options_positions
                WHERE id = ?
                """,
                (pos_id,),
            ) as cur:
                row = await cur.fetchone()
            if (
                row is None
                or row["status"] != "open"
                or int(row["revision"]) != expected_revision
                or not bool(row["alerts_enabled"])
            ):
                return False, None

            configured_hours, remind_corrupted = _parse_remind_dte_hours_strict(
                row["remind_dte_hours_json"]
            )
            notified, notified_corrupted = _parse_dte_notified_strict(
                row["dte_notified_hours_json"]
            )
            if remind_corrupted or notified_corrupted:
                return False, None

            expiry_ms = int(row["expiry_ms"])
            if (
                milestone_hours not in configured_hours
                or expiry_ms <= now_ms
                or expiry_ms - now_ms > milestone_hours * 3_600_000
            ):
                return False, None

            if milestone_hours in notified or "expired" in notified:
                return False, None

            if channel == "shadow":
                state_key = f"pos:{pos_id}:dte_{milestone_hours}h"
                current = await self._get_state_unlocked(state_key)
                if current is not None and now_ms < current.shadow_cooldown_until_ms:
                    return False, None
                event_id = await self._insert_event_unlocked(validated_event)
                if event_id is None:
                    return False, None
                cd_ms = (
                    shadow_cooldown_ms
                    if shadow_cooldown_ms is not None
                    else int(row["cooldown_minutes"]) * 60_000
                )
                cooldown_until_ms = min(MAX_SQLITE_INT64, now_ms + cd_ms)
                if current is None:
                    await self.conn.execute(
                        """
                        INSERT INTO options_monitor_state (
                          state_key, hit_streak, last_obs_key, last_level, last_digest,
                          last_live_at_ms, live_cooldown_until_ms,
                          last_shadow_at_ms, shadow_cooldown_until_ms,
                          state_version, updated_at_ms
                        ) VALUES (?, 0, '', '', '', 0, 0, ?, ?, 1, ?)
                        """,
                        (state_key, now_ms, cooldown_until_ms, now_ms),
                    )
                else:
                    async with self.conn.execute(
                        """
                        UPDATE options_monitor_state
                        SET last_shadow_at_ms = ?, shadow_cooldown_until_ms = ?,
                            state_version = state_version + 1, updated_at_ms = ?
                        WHERE state_key = ? AND state_version = ?
                        """,
                        (now_ms, cooldown_until_ms, now_ms, state_key, current.state_version),
                    ) as cur:
                        if cur.rowcount != 1:
                            raise RuntimeError("并发更新 shadow DTE 状态版本失败")
                return True, event_id

            event_id = await self._insert_event_unlocked(validated_event)
            if event_id is None:
                return False, None

            updated_notified_json = _dump_dte_notified([*notified, milestone_hours])
            async with self.conn.execute(
                """
                UPDATE options_positions
                SET dte_notified_hours_json = ?, updated_at_ms = ?
                WHERE id = ? AND revision = ? AND status = 'open' AND alerts_enabled = 1
                """,
                (updated_notified_json, now_ms, pos_id, expected_revision),
            ) as cur:
                if cur.rowcount != 1:
                    raise RuntimeError("记录 DTE 里程碑并发冲突，已回滚事务")
            return True, event_id

    # ------------------------------------------------------------------
    # 状态与原子事件提交
    # ------------------------------------------------------------------

    async def get_state(self, state_key: str) -> OptionsMonitorStateRecord | None:
        """按 state_key 读取防抖与双冷却状态。"""
        async with self._lock:
            return await self._get_state_unlocked(state_key)

    async def get_states_by_prefix(self, prefix: str) -> dict[str, OptionsMonitorStateRecord]:
        """按前缀批量读取监控状态，返回 `{state_key: state}`。"""
        where_sql, params = _prefix_filter("state_key", prefix)
        sql = (
            f"SELECT {', '.join(_STATE_COLUMNS)} FROM options_monitor_state "
            f"WHERE {where_sql} ORDER BY state_key ASC"
        )
        async with self._lock, self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return {row["state_key"]: _state_from_row(row) for row in rows}

    async def save_state_if_changed(
        self,
        state: OptionsMonitorStateRecord,
        *,
        expected_revision: int | None = None,
    ) -> bool:
        """仅当观察字段变化且归属对象仍活跃时写库；禁止写 `sys:` 且绝不覆写冷却时间戳。"""
        validated = _revalidate_model(OptionsMonitorStateRecord, state)
        if expected_revision is not None:
            _validate_revision(expected_revision)

        key = validated.state_key
        if key.startswith("sys:"):
            raise ValueError("sys: 命名空间为系统保留，禁止通过 save_state_if_changed 写入")

        if key.startswith("rule:"):
            owner_kind = "rule"
            owner_id = key[5:].split(":", 1)[0]
        elif key.startswith("pos:"):
            owner_kind = "pos"
            owner_id = key[4:].split(":", 1)[0]
        else:
            raise ValueError("state_key 必须归属 rule:{id} 或 pos:{id} 命名空间")

        if not owner_id:
            raise ValueError("state_key 缺少归属对象 ID")

        async with self._write():
            if owner_kind == "rule":
                sql = "SELECT 1 FROM options_alert_rules WHERE id = ? AND enabled = 1"
                params: tuple[Any, ...] = (owner_id,)
                if expected_revision is not None:
                    sql += " AND revision = ?"
                    params = (owner_id, expected_revision)
            else:
                sql = "SELECT 1 FROM options_positions WHERE id = ? AND status = 'open'"
                params = (owner_id,)
                if expected_revision is not None:
                    sql += " AND revision = ?"
                    params = (owner_id, expected_revision)

            async with self.conn.execute(sql, params) as cur:
                if await cur.fetchone() is None:
                    return False

            existing = await self._get_state_unlocked(key)
            if existing is not None:
                if _state_observation_fields(existing) == _state_observation_fields(validated):
                    return False
                await self.conn.execute(
                    """
                    UPDATE options_monitor_state
                    SET hit_streak = ?, last_obs_key = ?, last_level = ?, last_digest = ?,
                        state_version = state_version + 1, updated_at_ms = ?
                    WHERE state_key = ?
                    """,
                    (
                        validated.hit_streak,
                        validated.last_obs_key,
                        validated.last_level,
                        validated.last_digest,
                        validated.updated_at_ms,
                        key,
                    ),
                )
                return True

            await self.conn.execute(
                """
                INSERT INTO options_monitor_state (
                  state_key, hit_streak, last_obs_key, last_level, last_digest,
                  last_live_at_ms, live_cooldown_until_ms,
                  last_shadow_at_ms, shadow_cooldown_until_ms,
                  state_version, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, 1, ?)
                """,
                (
                    key,
                    validated.hit_streak,
                    validated.last_obs_key,
                    validated.last_level,
                    validated.last_digest,
                    validated.updated_at_ms,
                ),
            )
            return True

    async def claim_rule_event_atomically(
        self,
        *,
        rule_id: str,
        expected_revision: int,
        require_monitor_enabled: bool,
        state: OptionsMonitorStateRecord,
        event: OptionsAlertEventCreate,
        now_ms: int | None = None,
        channel: AlertChannel | None = None,
        expected_state_version: int | None = None,
    ) -> tuple[bool, int | None]:
        """单事务复核总开关、静默时段、规则版本与分通道冷却后，幂等写事件并分通道更新状态。"""
        _validate_revision(expected_revision)
        validated_state = _revalidate_model(OptionsMonitorStateRecord, state)
        validated_event = _revalidate_model(OptionsAlertEventCreate, event)
        resolved_now_ms = (
            validated_event.created_at_ms
            if now_ms is None
            else _validate_timestamp_ms(now_ms, name="now_ms")
        )
        resolved_channel = _resolve_claim_channel(validated_event, channel)

        if validated_state.state_key != f"rule:{rule_id}" and not validated_state.state_key.startswith(
            f"rule:{rule_id}:"
        ):
            raise ValueError("state_key 与 rule_id 不匹配")
        if validated_event.source_type != "rule" or validated_event.source_id != rule_id:
            raise ValueError("规则事件必须严格绑定 source_type='rule' 与对应 rule_id")

        async with self._write():
            if not await self._check_monitor_policy_unlocked(
                require_monitor_enabled=require_monitor_enabled,
                event=validated_event,
                now_ms=resolved_now_ms,
            ):
                return False, None

            async with self.conn.execute(
                "SELECT 1 FROM options_alert_rules WHERE id = ? AND revision = ? AND enabled = 1",
                (rule_id, expected_revision),
            ) as cur:
                if await cur.fetchone() is None:
                    return False, None

            return await self._claim_channel_state_and_event_unlocked(
                state=validated_state,
                event=validated_event,
                channel=resolved_channel,
                now_ms=resolved_now_ms,
                expected_state_version=expected_state_version,
            )

    async def claim_position_event_atomically(
        self,
        *,
        pos_id: str,
        expected_revision: int,
        require_monitor_enabled: bool,
        state: OptionsMonitorStateRecord,
        event: OptionsAlertEventCreate,
        now_ms: int | None = None,
        channel: AlertChannel | None = None,
        expected_state_version: int | None = None,
    ) -> tuple[bool, int | None]:
        """单事务复核总开关、静默时段、持仓版本与分通道冷却后，幂等写事件并分通道更新状态。"""
        _validate_revision(expected_revision)
        validated_state = _revalidate_model(OptionsMonitorStateRecord, state)
        validated_event = _revalidate_model(OptionsAlertEventCreate, event)
        resolved_now_ms = (
            validated_event.created_at_ms
            if now_ms is None
            else _validate_timestamp_ms(now_ms, name="now_ms")
        )
        resolved_channel = _resolve_claim_channel(validated_event, channel)

        if validated_state.state_key != f"pos:{pos_id}" and not validated_state.state_key.startswith(
            f"pos:{pos_id}:"
        ):
            raise ValueError("state_key 与 pos_id 不匹配")
        if validated_event.source_type != "position" or validated_event.source_id != pos_id:
            raise ValueError("持仓事件必须严格绑定 source_type='position' 与对应 pos_id")

        async with self._write():
            if not await self._check_monitor_policy_unlocked(
                require_monitor_enabled=require_monitor_enabled,
                event=validated_event,
                now_ms=resolved_now_ms,
            ):
                return False, None

            async with self.conn.execute(
                """
                SELECT 1 FROM options_positions
                WHERE id = ? AND revision = ? AND status = 'open' AND alerts_enabled = 1
                """,
                (pos_id, expected_revision),
            ) as cur:
                if await cur.fetchone() is None:
                    return False, None

            return await self._claim_channel_state_and_event_unlocked(
                state=validated_state,
                event=validated_event,
                channel=resolved_channel,
                now_ms=resolved_now_ms,
                expected_state_version=expected_state_version,
            )

    async def mark_event_delivered(self, event_id: int, *, delivered_at_ms: int) -> None:
        """仅将处于 `delivery_unknown` 的事件推进为明确成功 `sent`。"""
        _validate_timestamp_ms(delivered_at_ms, name="delivered_at_ms")
        async with self._write():
            await self.conn.execute(
                """
                UPDATE options_alert_events
                SET delivery_status = 'sent', delivery_error = '', delivered_at_ms = ?
                WHERE id = ? AND delivery_status = 'delivery_unknown'
                """,
                (delivered_at_ms, event_id),
            )

    async def mark_event_failed(self, event_id: int, *, error_name: str) -> None:
        """仅将处于 `delivery_unknown` 的事件推进为明确失败 `failed`（写入受控错误码）。"""
        sanitized = sanitize_delivery_error(error_name) or "sanitized_error"
        async with self._write():
            await self.conn.execute(
                """
                UPDATE options_alert_events
                SET delivery_status = 'failed', delivery_error = ?
                WHERE id = ? AND delivery_status = 'delivery_unknown'
                """,
                (sanitized, event_id),
            )

    async def get_event(self, event_id: int) -> OptionsAlertEventRecord | None:
        """按自增 ID 查询单条告警事件。"""
        async with (
            self._lock,
            self.conn.execute(
                f"SELECT {', '.join(_EVENT_SELECT_COLUMNS)} FROM options_alert_events WHERE id = ?",
                (event_id,),
            ) as cur,
        ):
            row = await cur.fetchone()
        return _event_from_row(row) if row is not None else None

    async def list_events(
        self,
        *,
        limit: int = 50,
        source_type: str | None = None,
        delivery_status: str | None = None,
    ) -> list[OptionsAlertEventRecord]:
        """按时间倒序列出告警事件（单次上限 100 条），支持按来源与投递状态筛选。"""
        safe_limit = max(1, min(int(limit), MAX_LIST_EVENTS_LIMIT))
        clauses: list[str] = []
        params: list[Any] = []
        if source_type is not None:
            clauses.append("source_type = ?")
            params.append(source_type)
        if delivery_status is not None:
            clauses.append("delivery_status = ?")
            params.append(delivery_status)

        sql = f"SELECT {', '.join(_EVENT_SELECT_COLUMNS)} FROM options_alert_events"
        if clauses:
            sql += f" WHERE {' AND '.join(clauses)}"
        sql += " ORDER BY created_at_ms DESC, id DESC LIMIT ?"
        params.append(safe_limit)

        async with self._lock, self.conn.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [_event_from_row(row) for row in rows]

    async def count_delivery_unknown(self) -> int:
        """统计当前仍处于 `delivery_unknown` 状态的事件总数。"""
        async with (
            self._lock,
            self.conn.execute(
                "SELECT COUNT(*) AS cnt FROM options_alert_events "
                "WHERE delivery_status = 'delivery_unknown'"
            ) as cur,
        ):
            row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    async def get_last_sent_at_ms(self) -> int | None:
        """查询最近一次明确投递成功（`sent`）的时间戳（毫秒）。"""
        async with (
            self._lock,
            self.conn.execute(
                "SELECT MAX(COALESCE(delivered_at_ms, created_at_ms)) AS ts "
                "FROM options_alert_events WHERE delivery_status = 'sent'"
            ) as cur,
        ):
            row = await cur.fetchone()
        if row is None or row["ts"] is None:
            return None
        return int(row["ts"])

    async def prune_old_events(
        self,
        *,
        cutoff_ms: int,
        unknown_cutoff_ms: int | None = None,
        batch_size: int = 500,
        max_batches: int = 20,
    ) -> int:
        """分批删除过期历史事件；默认跳过 `delivery_unknown`，并固定 max_id 与单次批次预算。"""
        _validate_timestamp_ms(cutoff_ms, name="cutoff_ms")
        if unknown_cutoff_ms is not None:
            _validate_timestamp_ms(unknown_cutoff_ms, name="unknown_cutoff_ms")
        safe_batch = max(1, min(int(batch_size), 500))
        safe_max_batches = max(1, int(max_batches))

        async with (
            self._lock,
            self.conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id FROM options_alert_events"
            ) as cur,
        ):
            row = await cur.fetchone()
        max_id = int(row["max_id"]) if row is not None else 0
        if max_id <= 0:
            return 0

        total_deleted = 0
        for _ in range(safe_max_batches):
            if unknown_cutoff_ms is None:
                sql = """
                    DELETE FROM options_alert_events
                    WHERE id IN (
                      SELECT id FROM options_alert_events
                      WHERE id <= ?
                        AND delivery_status != 'delivery_unknown'
                        AND created_at_ms < ?
                      ORDER BY created_at_ms ASC, id ASC
                      LIMIT ?
                    )
                """
                params: tuple[Any, ...] = (max_id, cutoff_ms, safe_batch)
            else:
                sql = """
                    DELETE FROM options_alert_events
                    WHERE id IN (
                      SELECT id FROM options_alert_events
                      WHERE id <= ?
                        AND (
                          (delivery_status != 'delivery_unknown' AND created_at_ms < ?)
                          OR (delivery_status = 'delivery_unknown' AND created_at_ms < ?)
                        )
                      ORDER BY created_at_ms ASC, id ASC
                      LIMIT ?
                    )
                """
                params = (max_id, cutoff_ms, unknown_cutoff_ms, safe_batch)

            async with self._write(), self.conn.execute(sql, params) as cur:
                deleted = cur.rowcount
            total_deleted += deleted
            if deleted < safe_batch:
                break
        return total_deleted

    # ------------------------------------------------------------------
    # 测试通知全局 60s 原子占窗冷却
    # ------------------------------------------------------------------

    async def claim_test_notify_slot(
        self,
        *,
        now_ms: int,
        cooldown_ms: int = TEST_NOTIFY_COOLDOWN_SECONDS * 1000,
    ) -> tuple[bool, int]:
        """在单个 BEGIN IMMEDIATE 事务中原子占窗测试通知冷却，跨重启与并发安全。"""
        _validate_timestamp_ms(now_ms, name="now_ms")
        if isinstance(cooldown_ms, bool) or not isinstance(cooldown_ms, int) or cooldown_ms <= 0:
            raise ValueError("cooldown_ms 须大于 0")

        async with self._write():
            async with self.conn.execute(
                "SELECT live_cooldown_until_ms FROM options_monitor_state WHERE state_key = ?",
                (TEST_NOTIFY_STATE_KEY,),
            ) as cur:
                row = await cur.fetchone()
            if row is not None and now_ms < int(row["live_cooldown_until_ms"]):
                remaining_ms = int(row["live_cooldown_until_ms"]) - now_ms
                remaining_seconds = max(1, (remaining_ms + 999) // 1000)
                return False, remaining_seconds

            cooldown_until_ms = min(MAX_SQLITE_INT64, now_ms + cooldown_ms)
            await self.conn.execute(
                """
                INSERT INTO options_monitor_state (
                  state_key, hit_streak, last_obs_key, last_level, last_digest,
                  last_live_at_ms, live_cooldown_until_ms,
                  last_shadow_at_ms, shadow_cooldown_until_ms,
                  state_version, updated_at_ms
                ) VALUES (?, 0, '', '', '', ?, ?, 0, 0, 1, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                  last_live_at_ms = excluded.last_live_at_ms,
                  live_cooldown_until_ms = excluded.live_cooldown_until_ms,
                  state_version = options_monitor_state.state_version + 1,
                  updated_at_ms = excluded.updated_at_ms
                """,
                (TEST_NOTIFY_STATE_KEY, now_ms, cooldown_until_ms, now_ms),
            )
            return True, 0

    async def get_test_notify_cooldown_remaining_seconds(self, *, now_ms: int) -> int:
        """读取测试通知剩余冷却秒数（无冷却返回 0）。"""
        _validate_timestamp_ms(now_ms, name="now_ms")
        async with self._lock:
            state = await self._get_state_unlocked(TEST_NOTIFY_STATE_KEY)
        if state is None or now_ms >= state.live_cooldown_until_ms:
            return 0
        remaining_ms = state.live_cooldown_until_ms - now_ms
        return max(1, (remaining_ms + 999) // 1000)

    async def record_test_notify_event(self, event: OptionsAlertEventCreate) -> int:
        """记录测试通知事件；强制 `source_type='test'`，同键冲突仅在不可变身份一致时幂等返回。"""
        validated = _revalidate_model(OptionsAlertEventCreate, event)
        if validated.source_type != "test":
            raise ValueError("record_test_notify_event 仅允许写入 source_type='test' 的事件")

        async with self._write():
            event_id = await self._insert_event_unlocked(validated)
            if event_id is not None:
                return event_id
            async with self.conn.execute(
                """
                SELECT id, source_type, source_id, trigger_kind
                FROM options_alert_events
                WHERE event_key = ?
                """,
                (validated.event_key,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                raise RuntimeError("记录测试告警事件失败")
            if (
                row["source_type"] != "test"
                or row["source_id"] != validated.source_id
                or row["trigger_kind"] != validated.trigger_kind
            ):
                raise OptionsMonitorConflictError(
                    "event_key 已被其他来源或不同类型的事件占用，禁止复用"
                )
            return int(row["id"])

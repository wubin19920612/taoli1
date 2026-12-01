import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from weakref import WeakKeyDictionary

import aiosqlite

from app.db.database import isolated_write_transaction


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class AhCloseAnchorState:
    pair_id: str
    anchor_date: str | None = None
    anchor_target_at: datetime | None = None
    anchor_captured_at: datetime | None = None
    anchor_spread_pct: float | None = None
    anchor_leg_a_mid: float | None = None
    anchor_leg_b_mid: float | None = None
    anchor_source: str | None = None
    state: str = "IDLE"
    episode_id: str | None = None
    episode_anchor_date: str | None = None
    episode_anchor_spread_pct: float | None = None
    episode_anchor_source: str | None = None
    signal_dir: int | None = None
    entry_diff_pct: float | None = None
    entry_spread_pct: float | None = None
    entry_leg_a_mid: float | None = None
    entry_leg_b_mid: float | None = None
    entry_leg_a_vwap: float | None = None
    entry_leg_b_vwap: float | None = None
    entry_sim_qty_a: float | None = None
    entry_sim_qty_b: float | None = None
    entry_opened_at: datetime | None = None
    exit_deadline_at: datetime | None = None
    hard_deadline_at: datetime | None = None
    escalated: bool = False
    cooldown_until: datetime | None = None
    updated_at: datetime | None = field(default_factory=_utc_now)


@dataclass
class AhCloseAnchorEvent:
    event_key: str
    pair_id: str
    event_type: str
    episode_id: str | None = None
    direction: int | None = None
    diff_pct: float | None = None
    spread_pct: float | None = None
    anchor_spread_pct: float | None = None
    anchor_source: str | None = None
    payload_json: str = "{}"
    notify_required: bool = False
    delivery_status: str = "skipped"
    delivery_attempts: int = 0
    delivery_error: str | None = None
    created_at: datetime | None = field(default_factory=_utc_now)
    delivered_at: datetime | None = None
    id: int | None = None


_STATE_FIELDS = tuple(item.name for item in fields(AhCloseAnchorState))
_EVENT_FIELDS = tuple(item.name for item in fields(AhCloseAnchorEvent))
_EVENT_INSERT_FIELDS = tuple(name for name in _EVENT_FIELDS if name != "id")
_STATE_COLUMNS = ", ".join(_STATE_FIELDS)
_EVENT_COLUMNS = ", ".join(_EVENT_FIELDS)
_STATE_TIMESTAMPS = (
    "anchor_target_at", "anchor_captured_at", "entry_opened_at", "exit_deadline_at",
    "hard_deadline_at", "cooldown_until", "updated_at",
)
_EVENT_TIMESTAMPS = ("created_at", "delivered_at")

_UPSERT_STATE = f"""
    INSERT INTO ah_close_anchor_state ({_STATE_COLUMNS})
    VALUES ({", ".join("?" for _ in _STATE_FIELDS)})
    ON CONFLICT(pair_id) DO UPDATE SET
        {", ".join(f"{name} = excluded.{name}" for name in _STATE_FIELDS if name != "pair_id")}
"""
_INSERT_EVENT = f"""
    INSERT OR IGNORE INTO ah_close_anchor_events ({", ".join(_EVENT_INSERT_FIELDS)})
    VALUES ({", ".join("?" for _ in _EVENT_INSERT_FIELDS)})
"""

# Normalize UTC spellings and fractional precision for ordering and retention.
_EVENT_TIME_KEY = """
    (substr(created_at, 1, 19)
     || rtrim(rtrim(replace(substr(created_at, 20), '+00:00', ''), 'Z0'), '.'))
"""
_CONNECTION_LOCKS: WeakKeyDictionary[aiosqlite.Connection, asyncio.Lock] = WeakKeyDictionary()


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso_utc(value: datetime | None) -> str | None:
    return _as_utc(value).isoformat() if value is not None else None


def _write_values(record: AhCloseAnchorState | AhCloseAnchorEvent, names: tuple[str, ...]) -> tuple:
    values = []
    for name in names:
        value = getattr(record, name)
        values.append(_iso_utc(value) if isinstance(value, datetime) else value)
    return tuple(values)


def _read_values(row, names: tuple[str, ...], timestamps: tuple[str, ...]) -> dict:
    record = dict(zip(names, row, strict=True))
    for name in timestamps:
        if record[name] is not None:
            record[name] = _as_utc(datetime.fromisoformat(record[name]))
    return record


def _event_from_row(row) -> AhCloseAnchorEvent:
    values = _read_values(row, _EVENT_FIELDS, _EVENT_TIMESTAMPS)
    values["notify_required"] = bool(values["notify_required"])
    return AhCloseAnchorEvent(**values)


class AhCloseAnchorRepository:
    """Use a connection dedicated to this repository's transactions."""

    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn
        self._lock = _CONNECTION_LOCKS.setdefault(conn, asyncio.Lock())

    @asynccontextmanager
    async def _write_transaction(self):
        async with self._lock:
            if self.conn.in_transaction:
                raise RuntimeError("The close-anchor connection already has an open transaction")
            async with isolated_write_transaction(self.conn), self.conn.execute("BEGIN IMMEDIATE"):
                yield

    async def get_state(self, pair_id: str) -> AhCloseAnchorState | None:
        async with self._lock, self.conn.execute(
            f"SELECT {_STATE_COLUMNS} FROM ah_close_anchor_state WHERE pair_id = ?", (pair_id,)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        values = _read_values(row, _STATE_FIELDS, _STATE_TIMESTAMPS)
        values["escalated"] = bool(values["escalated"])
        return AhCloseAnchorState(**values)

    async def save_state_and_event(
        self, state: AhCloseAnchorState, event: AhCloseAnchorEvent | None = None
    ) -> bool:
        if state.updated_at is None:
            raise ValueError("updated_at is required")
        async with self._write_transaction():
            if event is not None:
                inserted = await self._insert_event(event)
                if not inserted:
                    # 事件键冲突时直接放弃状态覆盖，防止并发实例重复迁移或覆盖已锁锚
                    return False
            async with self.conn.execute(_UPSERT_STATE, _write_values(state, _STATE_FIELDS)):
                pass
            return True

    async def cancel_pending_episode_events(
        self,
        pair_id: str,
        episode_id: str,
        *,
        event_types: tuple[str, ...] = ("ENTRY_SIGNAL", "ESCALATION"),
        reason: str = "episode_closed",
    ) -> int:
        if not event_types:
            return 0
        placeholders = ", ".join("?" for _ in event_types)
        async with self._write_transaction(), self.conn.execute(
            f"""
            UPDATE ah_close_anchor_events
            SET delivery_status = 'skipped', delivery_error = ?
            WHERE pair_id = ? AND episode_id = ?
              AND event_type IN ({placeholders})
              AND delivery_status IN ('pending', 'failed')
            """,
            (reason, pair_id, episode_id, *event_types),
        ) as cursor:
            return cursor.rowcount

    async def claim_delivery_attempt(
        self,
        event_key: str,
        *,
        expected_attempts: int,
    ) -> bool:
        """发送前原子认领事件并标记 delivery_unknown，防止中断或并发导致重复推送。"""
        async with self._write_transaction(), self.conn.execute(
            """
            UPDATE ah_close_anchor_events
            SET delivery_status = 'delivery_unknown',
                delivery_attempts = ?,
                delivery_error = 'in_flight'
            WHERE event_key = ?
              AND notify_required = 1
              AND delivery_status IN ('pending', 'failed')
              AND delivery_attempts = ?
            """,
            (expected_attempts + 1, event_key, expected_attempts),
        ) as cursor:
            return cursor.rowcount == 1

    async def _insert_event(self, event: AhCloseAnchorEvent) -> bool:
        if event.created_at is None:
            raise ValueError("created_at is required")
        async with self.conn.execute(
            _INSERT_EVENT, _write_values(event, _EVENT_INSERT_FIELDS)
        ) as cursor:
            return cursor.rowcount == 1

    async def insert_event(self, event: AhCloseAnchorEvent) -> bool:
        async with self._write_transaction():
            return await self._insert_event(event)

    async def list_pending_deliveries(
        self, pair_id: str | None = None, limit: int = 20
    ) -> list[AhCloseAnchorEvent]:
        query = f"""
            SELECT {_EVENT_COLUMNS} FROM ah_close_anchor_events
            WHERE notify_required = 1 AND delivery_status IN ('pending', 'failed')
        """
        if pair_id is not None:
            query += " AND pair_id = ?"
        query += f" ORDER BY {_EVENT_TIME_KEY} ASC, id ASC LIMIT ?"
        params = (limit,) if pair_id is None else (pair_id, limit)
        async with self._lock, self.conn.execute(query, params) as cursor:
            return [_event_from_row(row) for row in await cursor.fetchall()]

    async def update_delivery_status(
        self,
        event_key: str,
        *,
        status: str,
        attempts: int,
        error: str | None = None,
        delivered_at: datetime | None = None,
    ) -> None:
        async with self._write_transaction(), self.conn.execute(
            """
            UPDATE ah_close_anchor_events
            SET delivery_status = ?, delivery_attempts = ?, delivery_error = ?, delivered_at = ?
            WHERE event_key = ?
            """,
            (status, attempts, error, _iso_utc(delivered_at), event_key),
        ):
            pass

    async def list_recent_events(self, pair_id: str, limit: int = 50) -> list[AhCloseAnchorEvent]:
        async with self._lock, self.conn.execute(
            f"""
            SELECT {_EVENT_COLUMNS} FROM ah_close_anchor_events WHERE pair_id = ?
            ORDER BY {_EVENT_TIME_KEY} DESC, id DESC LIMIT ?
            """,
            (pair_id, limit),
        ) as cursor:
            return [_event_from_row(row) for row in await cursor.fetchall()]

    async def prune_old_events(self, retention_days: int = 90, now: datetime | None = None) -> int:
        cutoff = _as_utc(now or _utc_now()) - timedelta(days=retention_days)
        cutoff_key = cutoff.isoformat(timespec="microseconds").removesuffix("+00:00")
        cutoff_key = cutoff_key.rstrip("0").removesuffix(".")
        async with self._write_transaction(), self.conn.execute(
            f"DELETE FROM ah_close_anchor_events WHERE {_EVENT_TIME_KEY} < ?", (cutoff_key,)
        ) as cursor:
            return cursor.rowcount

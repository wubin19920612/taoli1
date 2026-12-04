"""SQLite ledger for Binance off-hours funding. Use a dedicated writer connection."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from weakref import WeakKeyDictionary

import aiosqlite

from app.db.database import isolated_write_transaction


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


@dataclass
class BnOffhoursFundingState:
    pair_id: str
    armed: bool = True
    last_direction: str | None = None
    last_session_start_utc: datetime | None = None  # Reopen time of the last alert's window.
    last_bn_funding_next_time: datetime | None = None
    last_alert_gross_edge_8h_bps: float | None = None
    last_alert_net_edge_bps: float | None = None
    last_alert_at: datetime | None = None
    cooldown_until: datetime | None = None
    escalation_tier: int = 0
    updated_at: datetime = field(default_factory=_now)


@dataclass
class BnOffhoursFundingEvent:
    event_key: str
    pair_id: str
    symbol: str
    event_type: str
    direction: str | None = None
    gross_edge_8h_bps: float | None = None
    hold_funding_bps: float | None = None
    net_edge_maker_bps: float | None = None
    net_edge_taker_bps: float | None = None
    rt_slippage_3k_bps: float | None = None
    session_start_utc: datetime | None = None
    next_reopen_utc: datetime | None = None
    bn_funding_next_time: datetime | None = None
    payload_json: str = "{}"
    notify_required: bool = False
    delivery_status: str = "skipped"
    delivery_attempts: int = 0
    delivery_error: str | None = None
    created_at: datetime = field(default_factory=_now)
    delivered_at: datetime | None = None
    id: int | None = None


_STATE = tuple(f.name for f in fields(BnOffhoursFundingState))
_EVENT = tuple(f.name for f in fields(BnOffhoursFundingEvent) if f.name != "id")
_TIMES = {
    "last_session_start_utc",
    "last_bn_funding_next_time",
    "last_alert_at",
    "cooldown_until",
    "updated_at",
    "session_start_utc",
    "next_reopen_utc",
    "bn_funding_next_time",
    "created_at",
    "delivered_at",
}
_LOCKS: WeakKeyDictionary[aiosqlite.Connection, asyncio.Lock] = WeakKeyDictionary()
_ANY_STATE = object()


def _params(obj, columns):
    return tuple(
        _iso(v) if isinstance(v, datetime) else v for v in (getattr(obj, name) for name in columns)
    )


def _record(cls, columns, row):
    data = dict(zip(columns, row, strict=True))
    for name in _TIMES.intersection(data):
        if data[name] is not None:
            data[name] = datetime.fromisoformat(data[name])
    for name in ("armed", "notify_required"):
        if name in data:
            data[name] = bool(data[name])
    return cls(**data)


_UPSERT = f"""
    INSERT INTO bn_offhours_funding_state ({", ".join(_STATE)})
    VALUES ({", ".join("?" for _ in _STATE)})
    ON CONFLICT(pair_id) DO UPDATE SET
      {", ".join(f"{k}=excluded.{k}" for k in _STATE if k != "pair_id")}
"""
_INSERT = f"""
    INSERT INTO bn_offhours_funding_events ({", ".join(_EVENT)})
    VALUES ({", ".join("?" for _ in _EVENT)})
    ON CONFLICT(event_key) DO NOTHING
"""


class BnOffhoursFundingRepository:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn
        self._lock = _LOCKS.setdefault(conn, asyncio.Lock())

    @asynccontextmanager
    async def _write(self):
        async with self._lock:
            if self.conn.in_transaction:
                raise RuntimeError("Off-hours funding connection already has an open transaction")
            async with isolated_write_transaction(self.conn), self.conn.execute("BEGIN IMMEDIATE"):
                yield

    async def _state(self, pair_id: str) -> BnOffhoursFundingState | None:
        async with self.conn.execute(
            f"SELECT {', '.join(_STATE)} FROM bn_offhours_funding_state WHERE pair_id=?",
            (pair_id,),
        ) as cur:
            row = await cur.fetchone()
        return _record(BnOffhoursFundingState, _STATE, row) if row is not None else None

    async def get_state(self, pair_id: str) -> BnOffhoursFundingState | None:
        async with self._lock:
            return await self._state(pair_id)

    async def save_state(self, state: BnOffhoursFundingState) -> None:
        async with self._write(), self.conn.execute(_UPSERT, _params(state, _STATE)):
            pass

    async def rearm(
        self, previous: BnOffhoursFundingState, now: datetime, *, reset_escalation: bool = True
    ) -> bool:
        async with self._write():
            if await self._state(previous.pair_id) != previous:
                return False
            async with self.conn.execute(
                "UPDATE bn_offhours_funding_state SET armed=1, escalation_tier=?, updated_at=? "
                "WHERE pair_id=?",
                (0 if reset_escalation else previous.escalation_tier, _iso(now), previous.pair_id),
            ):
                return True

    async def _insert(self, event: BnOffhoursFundingEvent) -> bool:
        async with self.conn.execute(_INSERT, _params(event, _EVENT)) as cur:
            return cur.rowcount == 1

    async def insert_event(self, event: BnOffhoursFundingEvent) -> bool:
        async with self._write():
            return await self._insert(event)

    async def save_state_and_event(
        self,
        state: BnOffhoursFundingState,
        event: BnOffhoursFundingEvent,
        *,
        expected_state=_ANY_STATE,
    ) -> bool:
        if state.pair_id != event.pair_id:
            raise ValueError("State and event must describe the same pair")
        async with self._write():
            if (
                expected_state is not _ANY_STATE
                and await self._state(state.pair_id) != expected_state
            ):
                return False
            if not await self._insert(event):
                return False
            async with self.conn.execute(_UPSERT, _params(state, _STATE)):
                return True

    async def claim_delivery_attempt(self, event_key: str, *, expected_attempts: int = 0) -> bool:
        async with (
            self._write(),
            self.conn.execute(
                """UPDATE bn_offhours_funding_events SET delivery_status='delivery_unknown',
                      delivery_attempts=?, delivery_error='in_flight'
               WHERE event_key=? AND notify_required=1 AND delivery_status='pending'
                 AND delivery_attempts=?""",
                (expected_attempts + 1, event_key, expected_attempts),
            ) as cur,
        ):
            return cur.rowcount == 1

    async def mark_delivered(self, event_key: str, *, delivered_at: datetime) -> None:
        async with (
            self._write(),
            self.conn.execute(
                """UPDATE bn_offhours_funding_events SET delivery_status='sent',
                      delivered_at=?, delivery_error=NULL
               WHERE event_key=? AND delivery_status='delivery_unknown'""",
                (_iso(delivered_at), event_key),
            ),
        ):
            pass

    async def mark_delivery_unknown(self, event_key: str, *, error: str) -> None:
        async with (
            self._write(),
            self.conn.execute(
                """UPDATE bn_offhours_funding_events SET delivery_status='delivery_unknown',
                      delivery_error=? WHERE event_key=? AND delivery_status='delivery_unknown'""",
                (error, event_key),
            ),
        ):
            pass

    async def _usage(self, since_utc: datetime) -> tuple[dict[str, int], int]:
        async with self.conn.execute(
            """SELECT pair_id, count(*), sum(coalesce(json_extract(payload_json, '$.http_attempts'), 4))
               FROM bn_offhours_funding_events WHERE event_type='L2_CHECK' AND created_at>=?
               GROUP BY pair_id""",
            (_iso(since_utc),),
        ) as cur:
            rows = await cur.fetchall()
        return {p: n for p, n, _ in rows}, sum(attempts for _, _, attempts in rows)

    async def count_recent_l2_usage(self, since_utc: datetime) -> tuple[dict[str, int], int]:
        async with self._lock:
            return await self._usage(since_utc)

    async def reserve_l2_check(
        self,
        check: BnOffhoursFundingEvent,
        *,
        alert_key: str,
        expected_state: BnOffhoursFundingState | None,
        attempts: int,
        pair_limit: int,
        http_limit: int,
    ) -> bool:
        """Durably charge before dispatch. A crash can waste budget but never exceed it."""
        async with self._write():
            counts, total = await self._usage(check.created_at - timedelta(hours=1))
            if counts.get(check.pair_id, 0) >= pair_limit or total + attempts > http_limit:
                return False
            if await self._state(check.pair_id) != expected_state:
                return False
            async with self.conn.execute(
                "SELECT 1 FROM bn_offhours_funding_events WHERE event_key=?",
                (alert_key,),
            ) as cur:
                if await cur.fetchone() is not None:
                    return False
            return await self._insert(check)

    async def list_events(
        self, pair_id: str | None = None, *, limit: int = 100
    ) -> list[BnOffhoursFundingEvent]:
        columns = (*_EVENT, "id")
        query = f"SELECT {', '.join(columns)} FROM bn_offhours_funding_events"
        if pair_id is not None:
            query += " WHERE pair_id=?"
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        async with (
            self._lock,
            self.conn.execute(
                query,
                (limit,) if pair_id is None else (pair_id, limit),
            ) as cur,
        ):
            return [_record(BnOffhoursFundingEvent, columns, row) for row in await cur.fetchall()]

    async def prune_old_events(self, before_utc: datetime) -> int:
        async with (
            self._write(),
            self.conn.execute(
                "DELETE FROM bn_offhours_funding_events WHERE created_at<?",
                (_iso(before_utc),),
            ) as cur,
        ):
            return cur.rowcount

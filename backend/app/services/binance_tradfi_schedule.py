"""Binance TradFi sessions from the public futures tradingSchedule endpoint."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from app.exchanges.base import parse_datetime_ms, utc_now
from app.models.market import MarketSnapshot, MarketType

BINANCE_OFFHOURS_HALF_PREMIUM_EFFECTIVE_UTC = datetime(2026, 12, 3, 3, 30, tzinfo=UTC)
RegimeStatus = Literal["NOT_APPLICABLE", "OFFHOURS_HALF", "ACTIVE_SESSION", "UNKNOWN"]


@dataclass(frozen=True)
class TradfiSessionInterval:
    start_utc: datetime
    end_utc: datetime
    session_type: str


@dataclass(frozen=True)
class BinanceTradingScheduleSnapshot:
    fetched_at_utc: datetime
    update_time_utc: datetime | None
    schedules_by_market: dict[str, tuple[TradfiSessionInterval, ...]]


@dataclass(frozen=True)
class BinanceTradfiRegime:
    is_tradfi: bool
    underlying_type: str | None
    status: RegimeStatus
    is_offhours_half_premium: bool
    session_type: str | None
    session_start_utc: datetime | None
    session_end_utc: datetime | None
    next_reopen_utc: datetime | None
    reason: str


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return utc_now()
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, bool):
        return None
    try:
        return parse_datetime_ms(value)
    except (ValueError, OverflowError, OSError):
        return None


def parse_binance_trading_schedule(
    payload: dict[str, Any],
    *,
    fetched_at: datetime | None = None,
) -> BinanceTradingScheduleSnapshot:
    schedules: dict[str, tuple[TradfiSessionInterval, ...]] = {}
    payload = payload if isinstance(payload, dict) else {}
    markets = payload.get("marketSchedules")
    for market, details in markets.items() if isinstance(markets, dict) else ():
        if not isinstance(market, str) or not market.strip() or not isinstance(details, dict):
            continue
        sessions = details.get("sessions")
        if not isinstance(sessions, list):
            continue
        intervals = []
        for row in sessions:
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            if not isinstance(kind, str) or not kind.strip():
                continue
            start = _timestamp(row.get("startTime"))
            end = _timestamp(row.get("endTime"))
            if start is not None and end is not None and start < end:
                intervals.append(TradfiSessionInterval(start, end, kind.strip().upper()))
        if intervals:
            schedules[market.strip().upper()] = tuple(sorted(intervals, key=lambda s: s.start_utc))
    return BinanceTradingScheduleSnapshot(
        _utc(fetched_at), _timestamp(payload.get("updateTime")), schedules
    )


def resolve_binance_tradfi_regime(
    snapshot: MarketSnapshot,
    schedule: BinanceTradingScheduleSnapshot | None,
    at: datetime | None = None,
    *,
    max_schedule_age_seconds: float = 3600.0,
) -> BinanceTradfiRegime:
    underlying = snapshot.tradfi_underlying_type

    def result(
        status: RegimeStatus,
        reason: str,
        session: TradfiSessionInterval | None = None,
        reopen: datetime | None = None,
    ) -> BinanceTradfiRegime:
        return BinanceTradfiRegime(
            is_tradfi=status != "NOT_APPLICABLE",
            underlying_type=underlying,
            status=status,
            is_offhours_half_premium=status == "OFFHOURS_HALF",
            session_type=session.session_type if session else None,
            session_start_utc=session.start_utc if session else None,
            session_end_utc=session.end_utc if session else None,
            next_reopen_utc=reopen,
            reason=reason,
        )

    if (
        snapshot.exchange != "binance"
        or snapshot.market_type != MarketType.FUTURE
        or underlying is None
    ):
        return result("NOT_APPLICABLE", "not_binance_tradfi_future")
    at_utc = _utc(at)
    if schedule is None:
        return result("UNKNOWN", "schedule_missing")
    if (at_utc - schedule.fetched_at_utc).total_seconds() > max_schedule_age_seconds:
        return result("UNKNOWN", "schedule_stale")
    sessions = schedule.schedules_by_market.get(underlying)
    if sessions is None:
        return result("UNKNOWN", "market_missing")
    matching = [s for s in sessions if s.start_utc <= at_utc < s.end_utc]
    if not matching:
        return result("UNKNOWN", "outside_schedule")
    session = matching[0]
    if any(s != session for s in matching[1:]):
        return result("UNKNOWN", "conflicting_sessions")
    if session.session_type != "NO_TRADING":
        return result("ACTIVE_SESSION", "active_session", session)

    closed_until = session.end_utc
    for candidate in sessions:
        if candidate.start_utc > closed_until:
            break
        if candidate.session_type == "NO_TRADING":
            closed_until = max(closed_until, candidate.end_utc)

    reopen = None
    for candidate in sessions:
        if candidate.start_utc > closed_until:
            break
        if candidate.session_type == "NO_TRADING":
            continue
        if candidate.start_utc < closed_until and candidate.end_utc > session.start_utc:
            return result("UNKNOWN", "conflicting_sessions")
        if candidate.start_utc == closed_until and candidate.end_utc > closed_until:
            reopen = closed_until

    if at_utc < BINANCE_OFFHOURS_HALF_PREMIUM_EFFECTIVE_UTC:
        return result("ACTIVE_SESSION", "before_effective_time", session, reopen)
    return result("OFFHOURS_HALF", "no_trading", session, reopen)


class BinanceTradingScheduleCache:
    def __init__(
        self,
        refresh_interval_seconds: float = 1800.0,
        failure_backoff_seconds: float = 120.0,
        max_age_seconds: float = 3600.0,
    ):
        self.refresh_interval_seconds = refresh_interval_seconds
        self.failure_backoff_seconds = failure_backoff_seconds
        self.max_age_seconds = max_age_seconds
        self._snapshot: BinanceTradingScheduleSnapshot | None = None
        self._failed_at: datetime | None = None
        self._lock = asyncio.Lock()

    def _usable_at(self, now: datetime) -> BinanceTradingScheduleSnapshot | None:
        snapshot = self._snapshot
        if snapshot and (now - snapshot.fetched_at_utc).total_seconds() <= self.max_age_seconds:
            return snapshot
        return None

    def get_cached(self) -> BinanceTradingScheduleSnapshot | None:
        return self._usable_at(utc_now())

    async def ensure_fresh(
        self,
        fetcher: Callable[[], Awaitable[dict[str, Any]]],
        *,
        now: datetime | None = None,
    ) -> BinanceTradingScheduleSnapshot | None:
        async with self._lock:
            try:
                fixed_now = _utc(now) if now is not None else None
                current = fixed_now or utc_now()
            except (OverflowError, OSError, ValueError):
                return None
            cached = self._usable_at(current)
            if (
                cached
                and (current - cached.fetched_at_utc).total_seconds()
                < self.refresh_interval_seconds
            ):
                return cached
            if (
                self._failed_at
                and (current - self._failed_at).total_seconds() < self.failure_backoff_seconds
            ):
                return cached
            try:
                payload = await fetcher()
                snapshot = parse_binance_trading_schedule(payload, fetched_at=fixed_now or utc_now())
                if not snapshot.schedules_by_market:
                    raise ValueError("No usable market sessions in tradingSchedule")
            except Exception:  # noqa: BLE001 - a schedule outage must not interrupt collection.
                self._failed_at = fixed_now or utc_now()
                return self._usable_at(self._failed_at)
            self._snapshot = snapshot
            self._failed_at = None
            return snapshot

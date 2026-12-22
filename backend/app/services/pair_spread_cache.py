"""Bounded shared metadata and closed-kline caches for pair-spread queries."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from app.models.pair_spread import PairSpreadKlinePoint

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

DEFAULT_MAX_KLINE_SERIES = 48
DEFAULT_MAX_POINTS_PER_SERIES = 10_500
DEFAULT_KLINE_SERIES_TTL_SECONDS = 1_800.0
CLOSED_KLINE_SAFETY_INTERVALS = 2


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _floor_interval_utc(value: datetime, interval_seconds: int) -> datetime:
    utc_value = _as_utc(value)
    epoch_seconds = int(utc_value.timestamp())
    floored = epoch_seconds - (epoch_seconds % interval_seconds)
    return datetime.fromtimestamp(floored, tz=UTC)


def merge_coverage(
    ranges: list[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
) -> list[tuple[datetime, datetime]]:
    """Normalize and merge half-open [left, right) intervals clipped to [start, end)."""
    if start >= end:
        return []
    merged: list[tuple[datetime, datetime]] = []
    clipped = sorted((max(_as_utc(left), start), min(_as_utc(right), end)) for left, right in ranges)
    for left, right in clipped:
        if left >= right:
            continue
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        else:
            merged.append((left, right))
    return merged


def missing_coverage(
    coverage: list[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
) -> list[tuple[datetime, datetime]]:
    """Return half-open [left, right) gaps within [start, end) not covered by coverage."""
    if start >= end:
        return []
    known = merge_coverage(coverage, start, end)
    missing: list[tuple[datetime, datetime]] = []
    cursor = start
    for left, right in known:
        if cursor < left:
            missing.append((cursor, left))
        cursor = max(cursor, right)
    if cursor < end:
        missing.append((cursor, end))
    return missing


@dataclass
class _KlineSeriesEntry:
    touched_at: float
    points: dict[datetime, PairSpreadKlinePoint] = field(default_factory=dict)
    coverage: list[tuple[datetime, datetime]] = field(default_factory=list)


class PairSpreadSharedCache:
    """Process-scoped bounded cache shared across per-request query services."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_kline_series: int = DEFAULT_MAX_KLINE_SERIES,
        max_points_per_series: int = DEFAULT_MAX_POINTS_PER_SERIES,
        kline_ttl_seconds: float = DEFAULT_KLINE_SERIES_TTL_SECONDS,
    ) -> None:
        self._clock = clock
        self._max_kline_series = max(1, max_kline_series)
        self._max_points_per_series = max(64, max_points_per_series)
        self._kline_ttl_seconds = max(1.0, kline_ttl_seconds)
        self._metadata: dict[Hashable, tuple[float, Any]] = {}
        self._stale_since: dict[Hashable, float] = {}
        self._generation: dict[Hashable, int] = {}
        self._pending_metadata: dict[Hashable, asyncio.Task[Any]] = {}
        self._klines: OrderedDict[tuple[str, str, str, str, int], _KlineSeriesEntry] = OrderedDict()

    def _bump_generation(self, key: Hashable) -> int:
        next_gen = self._generation.get(key, 0) + 1
        self._generation[key] = next_gen
        return next_gen

    def clear(self) -> None:
        pending = list(self._pending_metadata.values())
        self._pending_metadata.clear()
        for task in pending:
            if not task.done():
                task.cancel()
        for key in list(self._metadata) + list(self._stale_since) + list(self._generation):
            self._bump_generation(key)
        self._metadata.clear()
        self._stale_since.clear()
        self._klines.clear()

    def invalidate(self, key: Hashable) -> None:
        self._bump_generation(key)
        self._metadata.pop(key, None)
        self._stale_since.pop(key, None)
        self._pending_metadata.pop(key, None)

    def put(self, key: Hashable, ttl_seconds: float, value: Any) -> None:
        self._bump_generation(key)
        self._metadata[key] = (self._clock() + ttl_seconds, value)
        self._stale_since.pop(key, None)

    def get_fresh(self, key: Hashable) -> tuple[bool, Any]:
        cached = self._metadata.get(key)
        if cached is not None and cached[0] > self._clock():
            return True, cached[1]
        return False, None

    async def get_or_load(
        self,
        key: Hashable,
        ttl_seconds: float,
        loader: Callable[[], Awaitable[_T]],
        *,
        max_stale_on_error_seconds: float = 0.0,
        stale_backoff_seconds: float = 30.0,
    ) -> _T:
        now = self._clock()
        cached = self._metadata.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]

        task = self._pending_metadata.get(key)
        if task is not None and task is asyncio.current_task():
            raise RuntimeError(f"Reentrant get_or_load detected for key={key!r}")
        if task is None:
            stale_entry = cached
            start_gen = self._generation.get(key, 0)

            async def _run() -> _T:
                try:
                    value = await loader()
                except Exception as exc:
                    if stale_entry is not None and max_stale_on_error_seconds > 0:
                        if self._generation.get(key, 0) != start_gen:
                            # 并发期间已有 invalidate/put 发生，绝不用过期 stale_entry 复活或覆盖新值
                            raise
                        fail_now = self._clock()
                        origin_expiry = self._stale_since.get(key, stale_entry[0])
                        stale_age = max(0.0, fail_now - origin_expiry)
                        if stale_age <= max_stale_on_error_seconds:
                            self._stale_since[key] = origin_expiry
                            remaining = max_stale_on_error_seconds - stale_age
                            retry_delay = min(max(0.0, stale_backoff_seconds), remaining)
                            if retry_delay > 0:
                                self._metadata[key] = (fail_now + retry_delay, stale_entry[1])
                            logger.warning(
                                "pair_spread_cache refresh failed key=%r (stale_age=%.1fs); serving stale cache: %s",
                                key,
                                stale_age,
                                exc,
                            )
                            return stale_entry[1]
                        self._metadata.pop(key, None)
                        self._stale_since.pop(key, None)
                    raise
                if self._generation.get(key, 0) == start_gen:
                    self._metadata[key] = (self._clock() + ttl_seconds, value)
                    self._stale_since.pop(key, None)
                return value

            task = asyncio.create_task(_run())
            self._pending_metadata[key] = task

            def _cleanup(done: asyncio.Task[Any]) -> None:
                if self._pending_metadata.get(key) is done:
                    self._pending_metadata.pop(key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)

        return await asyncio.shield(task)

    def _prune_expired_klines(self, now_mono: float) -> None:
        expired = [
            key
            for key, entry in self._klines.items()
            if now_mono - entry.touched_at > self._kline_ttl_seconds
        ]
        for key in expired:
            self._klines.pop(key, None)

    def _trim_entry(self, entry: _KlineSeriesEntry) -> None:
        if len(entry.points) <= self._max_points_per_series:
            return
        sorted_buckets = sorted(entry.points)
        keep_from = sorted_buckets[-self._max_points_per_series]
        entry.points = {
            bucket_at: point
            for bucket_at, point in entry.points.items()
            if bucket_at >= keep_from
        }
        if entry.coverage:
            latest_cov = max(right for _, right in entry.coverage)
            entry.coverage = merge_coverage(entry.coverage, keep_from, latest_cov)

    def _touch_and_store_entry(
        self,
        key: tuple[str, str, str, str, int],
        entry: _KlineSeriesEntry,
    ) -> None:
        entry.touched_at = self._clock()
        self._trim_entry(entry)
        self._klines[key] = entry
        self._klines.move_to_end(key)
        while len(self._klines) > self._max_kline_series:
            self._klines.popitem(last=False)

    async def fetch_klines_incremental(
        self,
        key: tuple[str, str, str, str, int],
        *,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        now_utc: datetime,
        fetcher: Callable[[datetime, datetime], Awaitable[list[PairSpreadKlinePoint]]],
    ) -> list[PairSpreadKlinePoint]:
        start_utc = _as_utc(start)
        end_utc = _as_utc(end)
        if start_utc > end_utc:
            return []
        interval_seconds = interval_minutes * 60
        interval_delta = timedelta(minutes=interval_minutes)
        closed_cutoff = _floor_interval_utc(now_utc, interval_seconds) - (
            CLOSED_KLINE_SAFETY_INTERVALS * interval_delta
        )

        # Entire requested range is within the live/unconfirmed tail.
        if start_utc >= closed_cutoff:
            return await fetcher(start_utc, end_utc)

        now_mono = self._clock()
        self._prune_expired_klines(now_mono)
        entry = self._klines.get(key)
        if entry is None:
            entry = _KlineSeriesEntry(touched_at=now_mono)

        req_end_exclusive = end_utc + timedelta(milliseconds=1)
        closed_end_exclusive = min(req_end_exclusive, closed_cutoff)
        fetch_ranges = missing_coverage(entry.coverage, start_utc, closed_end_exclusive)
        if req_end_exclusive > closed_cutoff:
            tail_left = max(start_utc, closed_cutoff)
            if fetch_ranges and fetch_ranges[-1][1] >= tail_left:
                fetch_ranges[-1] = (fetch_ranges[-1][0], req_end_exclusive)
            else:
                fetch_ranges.append((tail_left, req_end_exclusive))

        live_points: dict[datetime, PairSpreadKlinePoint] = {}
        if fetch_ranges:
            semaphore = asyncio.Semaphore(2)

            async def _fetch_span(
                left: datetime,
                right_exclusive: datetime,
            ) -> tuple[datetime, datetime, list[PairSpreadKlinePoint]]:
                span_end = right_exclusive - timedelta(milliseconds=1)
                async with semaphore:
                    try:
                        points = await fetcher(left, span_end)
                    except Exception as exc:
                        partial_pts = getattr(exc, "points", None)
                        cov_start = getattr(exc, "covered_start", None)
                        cov_end = getattr(exc, "covered_end", None)
                        if (
                            isinstance(partial_pts, list)
                            and isinstance(cov_start, datetime)
                            and isinstance(cov_end, datetime)
                            and partial_pts
                        ):
                            for point in partial_pts:
                                bucket_utc = _as_utc(point.bucket_at)
                                if math.isfinite(point.close) and point.close > 0 and bucket_utc < closed_cutoff:
                                    entry.points[bucket_utc] = (
                                        point if point.bucket_at.tzinfo is not None
                                        else point.model_copy(update={"bucket_at": bucket_utc})
                                    )
                            clipped_left = max(left, _as_utc(cov_start))
                            clipped_right = min(right_exclusive, _as_utc(cov_end), closed_cutoff)
                            if clipped_left < clipped_right:
                                merged = merge_coverage(
                                    [*entry.coverage, (clipped_left, clipped_right)],
                                    min([clipped_left, *(a for a, _ in entry.coverage)]),
                                    max([clipped_right, *(b for _, b in entry.coverage)]),
                                )
                                entry.coverage = merged
                            self._touch_and_store_entry(key, entry)
                        raise
                return left, right_exclusive, points

            results = await asyncio.gather(
                *(_fetch_span(left, right) for left, right in fetch_ranges)
            )
            has_any_data = bool(entry.points) or any(bool(pts) for _, _, pts in results)
            new_coverage = list(entry.coverage)
            for left, right_exclusive, pts in results:
                for point in pts:
                    if not (math.isfinite(point.close) and point.close > 0):
                        continue
                    bucket_utc = _as_utc(point.bucket_at)
                    normalized_point = (
                        point if point.bucket_at.tzinfo is not None
                        else point.model_copy(update={"bucket_at": bucket_utc})
                    )
                    if bucket_utc < closed_cutoff:
                        entry.points[bucket_utc] = normalized_point
                    elif start_utc <= bucket_utc <= end_utc:
                        live_points[bucket_utc] = normalized_point
                cov_right = min(right_exclusive, closed_cutoff)
                if has_any_data and left < cov_right:
                    new_coverage.append((left, cov_right))

            if has_any_data and new_coverage:
                min_left = min(left for left, _ in new_coverage)
                max_right = max(right for _, right in new_coverage)
                entry.coverage = merge_coverage(new_coverage, min_left, max_right)

        # Build return series BEFORE trimming entry so ultra-wide windows never drop early bars.
        combined: dict[datetime, PairSpreadKlinePoint] = {
            bucket_at: point
            for bucket_at, point in entry.points.items()
            if start_utc <= bucket_at <= end_utc
        }
        combined.update(live_points)

        if entry.points or entry.coverage:
            self._touch_and_store_entry(key, entry)

        return [combined[bucket_at] for bucket_at in sorted(combined)]

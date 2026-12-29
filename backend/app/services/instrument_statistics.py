import asyncio
import math
import sys
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from itertools import combinations

from app.models.instrument import (
    InstrumentLookupResult,
    InstrumentPriceChangeStats,
    InstrumentSpread24hStats,
    InstrumentStatisticsResult,
)
from app.models.market import MarketSnapshot
from app.models.pair_spread import PairSpreadKlinePoint
from app.services.instrument_spreads import instrument_market_id
from app.services.pair_spread_query import (
    PairSpreadQueryService,
    PartialKlineHistoryError,
    bind_partial_kline_sink,
)

# With positive prices in this range both numerator and denominator stay finite.
_SAFE_SPREAD_PRICE = sys.float_info.max / 4


def _history_cache_key(market: MarketSnapshot) -> str:
    key = instrument_market_id(market)
    if market.binding_revision or market.binding_fingerprint:
        key = f"{key}:{market.binding_revision}:{market.binding_fingerprint}"
    return key


def _close_spread(buy: float, sell: float) -> float:
    return 2 * (sell - buy) / (sell + buy) * 100


def _merge_coverage(
    ranges: list[tuple[datetime, datetime]], start: datetime, end: datetime,
) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for left, right in sorted((max(a, start), min(b, end)) for a, b in ranges):
        if left >= right:
            continue
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        else:
            merged.append((left, right))
    return merged


def _missing_ranges(
    coverage: list[tuple[datetime, datetime]], start: datetime, end: datetime,
) -> list[tuple[datetime, datetime]]:
    # Re-read the latest three completed minutes to tolerate delayed publication.
    known = _merge_coverage(coverage, start, end - timedelta(minutes=3))
    missing = []
    cursor = start
    for left, right in known:
        if cursor < left:
            missing.append((cursor, left))
        cursor = right
    if cursor < end:
        missing.append((cursor, end))
    return list(reversed(missing))  # Current prices before older backfill.


class InstrumentStatisticsService:
    def __init__(
        self,
        query_service: PairSpreadQueryService | None = None,
        *,
        global_concurrency: int = 12,
        per_exchange_concurrency: int = 2,
        okx_concurrency: int = 1,
        soft_deadline_seconds: float = 2.5,
        hard_timeout_seconds: float = 12.0,
        cache_ttl_seconds: float = 300.0,
        error_cache_ttl_seconds: float = 300.0,
        cache_max_entries: int = 256,
    ) -> None:
        self.query_service = query_service
        self._cache: OrderedDict[
            str, tuple[datetime, dict[datetime, float], str | None]
        ] = OrderedDict()
        self._pending: dict[str, asyncio.Task] = {}
        self._coverage: dict[str, list[tuple[datetime, datetime]]] = {}
        self._semaphore = asyncio.Semaphore(max(1, global_concurrency))
        self._per_exchange_concurrency = max(1, per_exchange_concurrency)
        self._okx_concurrency = max(1, okx_concurrency)
        self._exchange_semaphores: dict[str, asyncio.Semaphore] = {}
        self._soft_deadline_seconds = max(0.0, soft_deadline_seconds)
        self._hard_timeout_seconds = max(0.1, hard_timeout_seconds)
        self._cache_ttl = timedelta(seconds=max(0.0, cache_ttl_seconds))
        self._error_cache_ttl = timedelta(seconds=max(0.0, error_cache_ttl_seconds))
        self._cache_max_entries = max(1, cache_max_entries)

    def _exchange_semaphore(self, exchange: str) -> asyncio.Semaphore:
        key = exchange.strip().lower()
        sem = self._exchange_semaphores.get(key)
        if sem is None:
            limit = self._okx_concurrency if key == "okx" else self._per_exchange_concurrency
            sem = asyncio.Semaphore(limit)
            self._exchange_semaphores[key] = sem
        return sem

    def _cache_is_fresh(
        self,
        cached: tuple[datetime, dict[datetime, float], str | None] | None,
        end_at: datetime,
    ) -> bool:
        if cached is None:
            return False
        age = end_at - cached[0]
        if age < timedelta(0):
            return False
        # 错误/部分返回仅短缓存，避免瞬态失败或限流被长时间冻结；完整成功命中 5m 热缓存。
        ttl = self._error_cache_ttl if cached[2] is not None else self._cache_ttl
        return age < ttl

    async def aclose(self) -> None:
        tasks = list(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.query_service is not None:
            await self.query_service.aclose()

    async def _fetch(
        self, market: MarketSnapshot, end_at: datetime
    ) -> tuple[datetime, dict[datetime, float], str | None]:
        key = _history_cache_key(market)
        start_at = end_at - timedelta(hours=24, minutes=3)
        previous = self._cache.get(key)
        prices = {at: price for at, price in (previous[1] if previous else {}).items()
                  if start_at <= at < end_at}
        coverage = _merge_coverage(self._coverage.get(key, []), start_at, end_at) if prices else []

        def merge_prices(points: list[PairSpreadKlinePoint]) -> None:
            prices.update({
                point.bucket_at: point.close * market.symbol_alias_price_multiplier
                for point in points
                if start_at <= point.bucket_at < end_at
                and point.bucket_at.second == 0
                and point.bucket_at.microsecond == 0
                and math.isfinite(point.close * market.symbol_alias_price_multiplier)
                and point.close * market.symbol_alias_price_multiplier > 0
            })

        def record_partial(
            points: list[PairSpreadKlinePoint],
            covered_start: datetime,
            covered_end: datetime,
        ) -> None:
            merge_prices(points)
            coverage.append((covered_start, covered_end))

        error = None
        try:
            async with self._exchange_semaphore(market.exchange):
                async with self._semaphore:
                    async with asyncio.timeout(self._hard_timeout_seconds):
                        if self.query_service is None:
                            self.query_service = PairSpreadQueryService()
                        with bind_partial_kline_sink(record_partial):
                            for left, right in _missing_ranges(coverage, start_at, end_at):
                                try:
                                    points = await self.query_service.fetch_market_klines(
                                        market, start=left, end=right - timedelta(milliseconds=1),
                                    )
                                except PartialKlineHistoryError as exc:
                                    merge_prices(exc.points)
                                    coverage.append((exc.covered_start, exc.covered_end))
                                    raise
                                merge_prices(points)
                                coverage.append((left, right))
        except (TimeoutError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            error = "历史行情请求超时" if isinstance(exc, TimeoutError) else str(exc) or type(exc).__name__
        cached = (end_at, prices, error or (None if prices else "未返回可用分钟K线"))
        self._coverage[key] = _merge_coverage(coverage, start_at, end_at) if prices else []
        self._cache[key] = cached
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_max_entries:
            evicted, _ = self._cache.popitem(last=False)
            self._coverage.pop(evicted, None)
        return cached

    def _start_or_get_pending(self, market: MarketSnapshot, end_at: datetime) -> asyncio.Task:
        key = _history_cache_key(market)
        task = self._pending.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch(market, end_at))
            self._pending[key] = task

            def forget(completed: asyncio.Task) -> None:
                if self._pending.get(key) is completed:
                    self._pending.pop(key, None)
                if not completed.cancelled():
                    completed.exception()

            task.add_done_callback(forget)
        return task

    async def _history(
        self, market: MarketSnapshot, end_at: datetime
    ) -> tuple[datetime, dict[datetime, float], str | None]:
        key = _history_cache_key(market)
        cached = self._cache.get(key)
        if self._cache_is_fresh(cached, end_at):
            self._cache.move_to_end(key)
            return cached
        task = self._start_or_get_pending(market, end_at)
        return await asyncio.shield(task)

    async def lookup(
        self, instrument: InstrumentLookupResult, *, now: datetime | None = None
    ) -> InstrumentStatisticsResult:
        end_at = (now or datetime.now(UTC)).replace(second=0, microsecond=0)
        resolved: dict[int, tuple[datetime, dict[datetime, float], str | None]] = {}
        tasks_by_idx: dict[int, asyncio.Task] = {}
        for idx, market in enumerate(instrument.markets):
            key = _history_cache_key(market)
            cached = self._cache.get(key)
            if self._cache_is_fresh(cached, end_at):
                self._cache.move_to_end(key)
                resolved[idx] = cached
            else:
                tasks_by_idx[idx] = self._start_or_get_pending(market, end_at)

        pending_task_set: set[asyncio.Task] = set()
        if tasks_by_idx:
            # asyncio.wait 超时绝不取消 _pending 单飞任务，慢所继续后台跑完供后续轮询直命中缓存。
            done, pending_task_set = await asyncio.wait(
                set(tasks_by_idx.values()),
                timeout=self._soft_deadline_seconds if self._soft_deadline_seconds > 0 else None,
            )
            for idx, task in tasks_by_idx.items():
                if task in done:
                    resolved[idx] = task.result()

        result = InstrumentStatisticsResult(symbol=instrument.symbol, observed_at=end_at)
        prices_by_id: dict[str, dict[datetime, float]] = {}
        market_ids: list[str] = []
        pending_market_ids: list[str] = []
        pending_without_prices: set[str] = set()
        finite_spreads: dict[str, bool] = {}

        for idx, market in enumerate(instrument.markets):
            key = instrument_market_id(market)
            market_ids.append(key)
            entry = resolved.get(idx)
            if entry is None:
                pending_market_ids.append(key)
                # 刷新同标时优先保留旧缓存数据防闪白；冷查无缓存则暂留空由前端显示「加载中」。
                fallback = self._cache.get(_history_cache_key(market))
                if fallback is not None and fallback[1] and end_at - fallback[0] < timedelta(hours=24):
                    entry = fallback
                else:
                    pending_without_prices.add(key)
                    continue
            _, prices, error = entry
            prices_by_id[key] = prices
            stats = InstrumentPriceChangeStats(error=error)
            if prices:
                latest_at = max(prices)
                if end_at - latest_at <= timedelta(minutes=3):
                    stats.observed_at = latest_at + timedelta(minutes=1)
                    for hours in (1, 24):
                        target = latest_at - timedelta(hours=hours)
                        reference = prices.get(target)
                        if reference is not None:
                            setattr(stats, f"change_{hours}h_pct", (prices[latest_at] / reference - 1) * 100)
                else:
                    stats.error = "; ".join(filter(None, [error, "分钟K线已过期，未计算涨跌幅"]))
            result.markets[key] = stats

        eligible_ids = set()
        for spread in instrument.spreads:
            eligible_ids.add(spread.id)
            buy_id, sell_id = spread.id.split("->", 1)
            eligible_ids.add(f"{sell_id}->{buy_id}")
        start_at = end_at - timedelta(hours=24)
        for first_id, second_id in combinations(market_ids, 2):
            if f"{first_id}->{second_id}" not in eligible_ids:
                continue
            if first_id in pending_without_prices or second_id in pending_without_prices:
                continue
            common = [
                bucket for bucket in prices_by_id[first_id].keys() & prices_by_id[second_id].keys()
                if start_at <= bucket < end_at
            ]
            for key in (first_id, second_id):
                if key not in finite_spreads:
                    finite_spreads[key] = all(
                        0 < price <= _SAFE_SPREAD_PRICE for price in prices_by_id[key].values()
                    )
            if not (finite_spreads[first_id] and finite_spreads[second_id]):
                # Preserve the original comparison order for extreme/invalid
                # floats (NaN is not totally ordered). Ordinary finite maxima
                # use (spread, timestamp), so ties pick the latest minute in
                # any traversal order and need no full timestamp sort.
                common.sort()
            first_at = min(common) + timedelta(minutes=1) if common else None
            last_at = max(common) + timedelta(minutes=1) if common else None
            for buy_id, sell_id in ((first_id, second_id), (second_id, first_id)):
                comparison_id = f"{buy_id}->{sell_id}"
                if comparison_id not in eligible_ids:
                    continue
                stats = InstrumentSpread24hStats(point_count=len(common))
                errors = [result.markets[key].error for key in (buy_id, sell_id)]
                stats.error = "; ".join(dict.fromkeys(error for error in errors if error)) or None
                if common:
                    maximum, maximum_at = max(
                        (_close_spread(prices_by_id[buy_id][bucket], prices_by_id[sell_id][bucket]), bucket)
                        for bucket in common
                    )
                    minimum, minimum_at = min(
                        (_close_spread(prices_by_id[buy_id][bucket], prices_by_id[sell_id][bucket]), bucket)
                        for bucket in common
                    )
                    stats.max_spread_pct = maximum
                    stats.max_at = maximum_at + timedelta(minutes=1)
                    stats.min_spread_pct = minimum
                    stats.min_at = minimum_at + timedelta(minutes=1)
                    stats.first_seen_at = first_at
                    stats.last_seen_at = last_at
                    stats.complete = len(common) == 1440
                else:
                    stats.error = stats.error or "双方无同一分钟历史价格"
                result.spreads[comparison_id] = stats
        result.pending_count = len(pending_market_ids)
        result.pending_markets = pending_market_ids
        return result

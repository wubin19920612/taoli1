from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from math import ceil, isfinite
from time import monotonic
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from fastapi import HTTPException

from app.exchanges.arcus import (
    ARCUS_URL,
    arcus_bbo_prices,
    arcus_float,
    arcus_market_rows,
    arcus_market_symbol,
    arcus_timestamp,
)
from app.exchanges.base import (
    DEFAULT_HEADERS,
    DEFAULT_LIMITS,
    next_aligned_funding_time,
    normalize_usdt_symbol,
    parse_datetime_ms,
    parse_datetime_seconds,
    parse_float,
    utc_now,
)
from app.exchanges.lighter import (
    lighter_best_prices,
    lighter_endpoint_profile,
    lighter_funding_rate_to_hourly_pct,
    lighter_order_books,
    lighter_symbol,
    lighter_upstream_timestamp,
)
from app.exchanges.okx import okx_ticker_volume_24h_usdt
from app.models.market import MarketSnapshot, MarketType
from app.models.pair_range_backtest import PairRangeBacktestRequest, PairRangeBacktestResult
from app.models.pair_spread import (
    HYPERLIQUID_MAIN_DEX,
    PAIR_SPREAD_DAILY_INTERVAL_SECONDS,
    PAIR_SPREAD_DAILY_THRESHOLD_HOURS,
    PAIR_SPREAD_HOURLY_INTERVAL_SECONDS,
    PAIR_SPREAD_HOURLY_THRESHOLD_HOURS,
    SUPPORTED_SYMBOL_SPREAD_EXCHANGES,
    HyperliquidDexMarket,
    HyperliquidMarketAsset,
    PairSpreadCurrentLeg,
    PairSpreadCurrentSnapshot,
    PairSpreadFundingHistoryResult,
    PairSpreadFundingPoint,
    PairSpreadHourlyVolumePoint,
    PairSpreadKlinePoint,
    PairSpreadLegQuery,
    PairSpreadOpenInterestPoint,
    PairSpreadPoint,
    PairSpreadPriceField,
    PairSpreadQueryResult,
    PairSpreadRealtimeFundingPoint,
    PairSpreadValueStats,
    SymbolExchangePriceSnapshot,
    SymbolSpreadPoint,
    SymbolSpreadQueryResult,
    SymbolSpreadSeries,
    normalize_binance_alpha_symbol,
    normalize_hyperliquid_dex,
    normalize_pair_spread_symbol,
)
from app.models.settings import FeeSettings
from app.services.funding_history_pagination import (
    PartialFundingHistoryError,
    collect_funding_pages,
)
from app.services.okx_history import get_okx_history_json
from app.services.pair_range_backtest import RangeLegData, calculate_range_backtest
from app.services.pair_spread_cache import PairSpreadSharedCache
from app.services.quote_age import quote_age_fields
from app.services.realtime_series_cache import RealtimeSeriesBudget, RealtimeSeriesCache

MINUTE_MS = 60_000
KLINE_CHUNK_CONCURRENCY = 4
OKX_HISTORY_CANDLES_LIMIT = 300
_partial_kline_sink: ContextVar[
    Callable[[list[PairSpreadKlinePoint], datetime, datetime], None] | None
] = ContextVar("_partial_kline_sink", default=None)


@contextmanager
def bind_partial_kline_sink(
    sink: Callable[[list[PairSpreadKlinePoint], datetime, datetime], None],
):
    token = _partial_kline_sink.set(sink)
    try:
        yield
    finally:
        _partial_kline_sink.reset(token)


def _report_partial_klines(
    points: list[PairSpreadKlinePoint],
    covered_start: datetime,
    covered_end: datetime,
) -> None:
    if not points or covered_start >= covered_end:
        return
    sink = _partial_kline_sink.get()
    if sink is not None:
        sink(points, covered_start, covered_end)
BINANCE_CONTRACT_CACHE_TTL_SECONDS = 600.0
BINANCE_FUNDING_CACHE_TTL_SECONDS = 300.0
HYPERLIQUID_DEX_CACHE_TTL_SECONDS = 900.0
HYPERLIQUID_COINS_CACHE_TTL_SECONDS = 900.0
HYPERLIQUID_MARKETS_CACHE_TTL_SECONDS = 900.0
HYPERLIQUID_MARKETS_STALE_ON_ERROR_SECONDS = 3600.0
HYPERLIQUID_META_CONCURRENCY = 3
HYPERLIQUID_CANDLE_LIMIT = 5000
PAIR_SPREAD_REALTIME_MAX_POINTS = 4000
PAIR_SPREAD_HISTORICAL_INTERVAL_SECONDS = (60, 300, 900, 3_600, 14_400, 86_400)
PAIR_SPREAD_TIMEOUT = httpx.Timeout(18.0, connect=3.0, read=14.0, write=5.0, pool=5.0)
DISPLAY_TZ = timezone(timedelta(hours=8))
BINANCE_ALPHA_KLINES_URL = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/klines"
BINANCE_ALPHA_TICKER_URL = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/ticker"
OPEN_INTEREST_HISTORY_EXCHANGES = frozenset(("binance", "bybit", "gate"))
OPEN_INTEREST_HISTORY_MIN_INTERVAL_MINUTES = {"binance": 5, "bybit": 5, "gate": 1}
OPEN_INTEREST_SOURCE_HISTORY = "exchange_history"
OPEN_INTEREST_SOURCE_REALTIME = "realtime_snapshot"
OPEN_INTEREST_SOURCE_NOT_APPLICABLE = "not_applicable"
OPEN_INTEREST_SOURCE_UNAVAILABLE = "unavailable"
OPEN_INTEREST_SOURCE_MIXED = "mixed"
BINANCE_OPEN_INTEREST_LIMIT = 500
BYBIT_OPEN_INTEREST_LIMIT = 200
GATE_OPEN_INTEREST_LIMIT = 1000


def _hyperliquid_api_dex(dex: str | None) -> str:
    normalized = normalize_hyperliquid_dex(dex)
    return "" if normalized in {None, HYPERLIQUID_MAIN_DEX} else normalized


def _hyperliquid_public_dex(dex: str | None) -> str:
    return normalize_hyperliquid_dex(dex) or HYPERLIQUID_MAIN_DEX


def _binance_alpha_error(payload: Any) -> str:
    if not isinstance(payload, dict):
        return f"Binance Alpha 接口返回格式异常: {type(payload).__name__}"
    message = payload.get("message") or payload.get("messageDetail") or "unknown error"
    code = payload.get("code")
    return f"Binance Alpha 接口失败: {message} (code={code})"


def _is_start_after_end_error(exc: Exception) -> bool:
    return "Start time is greater than end time" in str(exc)


class PairSpreadQueryError(RuntimeError):
    pass


def _to_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _interval_ms(interval_minutes: int) -> int:
    return interval_minutes * MINUTE_MS


def _interval_minutes_from_seconds(interval_seconds: int) -> int:
    return max(1, interval_seconds // 60)


def _binance_interval(interval_minutes: int) -> str:
    return {
        60: "1h",
        240: "4h",
        1440: "1d",
    }.get(interval_minutes, f"{interval_minutes}m")


def _okx_interval(interval_minutes: int) -> str:
    return {
        60: "1H",
        240: "4H",
        1440: "1D",
    }.get(interval_minutes, f"{interval_minutes}m")


def _bybit_interval(interval_minutes: int) -> str:
    return "D" if interval_minutes == 1440 else str(interval_minutes)


def _bybit_open_interest_interval(interval_minutes: int) -> str:
    return {
        5: "5min",
        15: "15min",
        30: "30min",
        60: "1h",
        240: "4h",
        1440: "1d",
    }.get(interval_minutes, f"{interval_minutes}min")


def _gate_interval(interval_minutes: int) -> str:
    return {
        60: "1h",
        240: "4h",
        1440: "1d",
    }.get(interval_minutes, f"{interval_minutes}m")


def _bitget_future_interval(interval_minutes: int) -> str:
    return {
        60: "1H",
        240: "4H",
        1440: "1D",
    }.get(interval_minutes, f"{interval_minutes}m")


def _bitget_spot_interval(interval_minutes: int) -> str:
    return {
        60: "1h",
        240: "4h",
        1440: "1day",
    }.get(interval_minutes, f"{interval_minutes}min")


def _hyperliquid_interval(interval_minutes: int) -> str:
    return {
        60: "1h",
        240: "4h",
        1440: "1d",
    }.get(interval_minutes, f"{interval_minutes}m")


def _floor_minute(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(second=0, microsecond=0)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _floor_interval(value: datetime, interval_seconds: int) -> datetime:
    timestamp = int(value.astimezone(UTC).timestamp())
    bucket_timestamp = timestamp - (timestamp % interval_seconds)
    return datetime.fromtimestamp(bucket_timestamp, UTC)


def _bucket_datetime_ms(value: Any) -> datetime | None:
    parsed = parse_datetime_ms(value)
    return _floor_minute(parsed) if parsed is not None else None


def _bucket_datetime_seconds(value: Any) -> datetime | None:
    parsed = parse_datetime_seconds(value)
    return _floor_minute(parsed) if parsed is not None else None


def _compact_symbol(symbol: str) -> str:
    compact, _, _ = normalize_usdt_symbol(symbol)
    return compact


def _okx_inst_id(symbol: str) -> str:
    _, base, quote = normalize_usdt_symbol(symbol)
    return f"{base}-{quote}-SWAP"


def _okx_spot_inst_id(symbol: str) -> str:
    _, base, quote = normalize_usdt_symbol(symbol)
    return f"{base}-{quote}"


def _gate_contract(symbol: str) -> str:
    _, base, quote = normalize_usdt_symbol(symbol)
    return f"{base}_{quote}"


def _hyperliquid_coin(symbol: str) -> str:
    _, base, _ = normalize_usdt_symbol(symbol)
    return base


def _hyperliquid_base_from_raw(raw_coin: str) -> str:
    return raw_coin.split(":", 1)[1] if ":" in raw_coin else raw_coin


def _positive(value: float | None) -> float | None:
    if value is None or not isfinite(value) or value <= 0:
        return None
    return value


def _nonnegative(value: float | None) -> float | None:
    if value is None or not isfinite(value) or value < 0:
        return None
    return value


def _ratio_to_pct(value: float | None) -> float | None:
    if value is None or not isfinite(value):
        return None
    return value * 100


def _account_ratio_to_pct(value: float | None) -> float | None:
    parsed = _nonnegative(value)
    if parsed is None:
        return None
    return parsed * 100 if parsed <= 1 else parsed


def _long_short_ratio(long_value: float | None, short_value: float | None) -> float | None:
    long_value = _nonnegative(long_value)
    short_value = _positive(short_value)
    if long_value is None or short_value is None:
        return None
    return long_value / short_value


def _open_interest_usdt(size: float | None, price: float | None) -> float | None:
    size = _nonnegative(size)
    price = _positive(price)
    if size is None or price is None:
        return None
    return size * price


def _open_interest_source_for_market(market_type: MarketType) -> str:
    return (
        OPEN_INTEREST_SOURCE_NOT_APPLICABLE
        if market_type == MarketType.SPOT
        else OPEN_INTEREST_SOURCE_REALTIME
    )


def _open_interest_source_for_leg(leg: PairSpreadCurrentLeg) -> str:
    market_source = _open_interest_source_for_market(leg.market_type)
    if market_source == OPEN_INTEREST_SOURCE_NOT_APPLICABLE:
        return market_source
    return (
        OPEN_INTEREST_SOURCE_REALTIME
        if leg.open_interest_usdt is not None
        else OPEN_INTEREST_SOURCE_UNAVAILABLE
    )


def _combine_open_interest_sources(leg1_source: str, leg2_source: str) -> str:
    if leg1_source == leg2_source:
        return leg1_source
    return OPEN_INTEREST_SOURCE_MIXED


def build_pair_open_interest_points(
    leg1_values: dict[datetime, float],
    leg2_values: dict[datetime, float],
    *,
    leg1_source: str,
    leg2_source: str,
) -> list[PairSpreadOpenInterestPoint]:
    buckets = sorted(leg1_values.keys() | leg2_values.keys())
    points = [
        PairSpreadOpenInterestPoint(
            bucket_at=bucket_at,
            leg1_open_interest_usdt=leg1_values.get(bucket_at),
            leg2_open_interest_usdt=leg2_values.get(bucket_at),
            source=_combine_open_interest_sources(leg1_source, leg2_source),
            leg1_source=leg1_source,
            leg2_source=leg2_source,
        )
        for bucket_at in buckets
    ]
    _rebuild_open_interest_changes(points)
    return points


def _rate_pct_from_row(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        parsed = parse_float(row.get(key))
        if parsed is not None:
            return _ratio_to_pct(parsed)
    return None


def _symmetric_rate_limit_pct_from_row(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        parsed = parse_float(row.get(key))
        if parsed is not None:
            return abs(_ratio_to_pct(parsed))
    return None


def _funding_interval_hours_between(
    funding_time: datetime | None,
    next_funding_time: datetime | None,
) -> float | None:
    if funding_time is None or next_funding_time is None:
        return None
    seconds = (next_funding_time - funding_time).total_seconds()
    if seconds <= 0:
        return None
    return seconds / 3600


def _funding_interval_hours_from_row(row: dict[str, Any]) -> float | None:
    return _funding_interval_hours_between(
        parse_datetime_ms(row.get("fundingTime")),
        parse_datetime_ms(row.get("nextFundingTime")),
    )


def _next_aligned_funding_time_from_hours(now: datetime, interval_hours: float | None) -> datetime | None:
    interval = _positive(interval_hours)
    if interval is None:
        return None
    rounded = round(interval)
    if rounded <= 0 or abs(interval - rounded) > 1e-9:
        return None
    return next_aligned_funding_time(now, rounded)


def _mid_price(bid: float | None, ask: float | None) -> float | None:
    bid = _positive(bid)
    ask = _positive(ask)
    if bid is None or ask is None:
        return None
    return (bid + ask) / 2


def _spread_pct(spread_abs: float, leg1_price: float, leg2_price: float) -> float:
    midpoint = (leg1_price + leg2_price) / 2
    return spread_abs / midpoint * 100


def _spread_values(
    leg1_price: float | None,
    leg2_price: float | None,
) -> tuple[float | None, float | None]:
    left = _positive(leg1_price)
    right = _positive(leg2_price)
    if left is None or right is None:
        return None, None
    spread_abs = right - left
    return spread_abs, _spread_pct(spread_abs, left, right)


def _stats(values: list[float]) -> PairSpreadValueStats:
    finite_values = [value for value in values if isfinite(value)]
    if not finite_values:
        return PairSpreadValueStats()
    return PairSpreadValueStats(
        min=min(finite_values),
        max=max(finite_values),
        mean=sum(finite_values) / len(finite_values),
        current=finite_values[-1],
    )


def _dedupe_sorted(points: list[PairSpreadKlinePoint]) -> list[PairSpreadKlinePoint]:
    by_bucket: dict[datetime, PairSpreadKlinePoint] = {}
    for point in points:
        by_bucket[point.bucket_at] = point
    return [by_bucket[key] for key in sorted(by_bucket)]


def _display_hour_bucket(value: datetime) -> datetime:
    return value.astimezone(DISPLAY_TZ).replace(minute=0, second=0, microsecond=0).astimezone(UTC)


def _hourly_volume_totals(points: list[PairSpreadKlinePoint]) -> dict[datetime, float]:
    totals: dict[datetime, float] = {}
    for point in points:
        volume = _nonnegative(point.volume_usdt)
        if volume is None:
            continue
        bucket_at = _display_hour_bucket(point.bucket_at)
        totals[bucket_at] = totals.get(bucket_at, 0) + volume
    return totals


FUNDING_ANCHOR_LOOKBACK_HOURS = 12


def _leg_warning_label(side: str, leg: PairSpreadLegQuery) -> str:
    if leg.exchange == "hyperliquid":
        dex = leg.dex
        if not dex and ":" in leg.symbol:
            dex = leg.symbol.split(":", 1)[0].strip().lower() or None
        if dex:
            return f"{side} {leg.exchange}({dex})"
    return f"{side} {leg.exchange}"


def _extract_latest_funding_anchor(
    points: list[PairSpreadFundingPoint],
    *,
    funding_start: datetime,
    lookback: timedelta,
) -> PairSpreadFundingPoint | None:
    cutoff = funding_start - lookback
    candidates = [
        item
        for item in points
        if cutoff <= _as_utc(item.funding_time) < funding_start
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda item: _as_utc(item.funding_time))


def _duration_text(hours: int) -> str:
    if hours % 24 == 0:
        return f"{hours // 24}天"
    return f"{hours}小时"


def _display_time(value: datetime) -> str:
    return value.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M")


def _query_window_hours(hours: int) -> list[int]:
    candidates = [hours, 2160, 720, 168, 72, 24, 12, 6, 3, 1]
    return list(dict.fromkeys(candidate for candidate in candidates if 0 < candidate <= hours))


def _append_unique(items: list[str], item: str) -> None:
    if item not in items:
        items.append(item)


def _interval_text(interval_seconds: int) -> str:
    if interval_seconds % 86_400 == 0:
        return f"{interval_seconds // 86_400}天"
    if interval_seconds % 3_600 == 0:
        return f"{interval_seconds // 3_600}小时"
    if interval_seconds % 60 == 0:
        return f"{interval_seconds // 60}分钟"
    return f"{interval_seconds}秒"


def _resolve_historical_interval_seconds(hours: int, requested_interval_seconds: int) -> int:
    if hours > PAIR_SPREAD_DAILY_THRESHOLD_HOURS:
        return PAIR_SPREAD_DAILY_INTERVAL_SECONDS
    if hours <= PAIR_SPREAD_HOURLY_THRESHOLD_HOURS:
        return requested_interval_seconds
    if requested_interval_seconds <= PAIR_SPREAD_HOURLY_INTERVAL_SECONDS:
        return PAIR_SPREAD_HOURLY_INTERVAL_SECONDS
    return next(
        (
            candidate
            for candidate in PAIR_SPREAD_HISTORICAL_INTERVAL_SECONDS
            if candidate >= requested_interval_seconds
        ),
        PAIR_SPREAD_DAILY_INTERVAL_SECONDS,
    )


def _historical_interval_adjustment_warning(
    hours: int,
    requested_interval_seconds: int,
    resolved_interval_seconds: int,
) -> str | None:
    if requested_interval_seconds == resolved_interval_seconds:
        return None
    if hours > PAIR_SPREAD_DAILY_THRESHOLD_HOURS:
        return (
            f"查询窗口超过1年，历史周期已从{_interval_text(requested_interval_seconds)}"
            f"自动调整为{_interval_text(resolved_interval_seconds)}。"
        )
    return (
        f"查询窗口超过7天，历史周期已从{_interval_text(requested_interval_seconds)}"
        f"自动调整为至少{_interval_text(PAIR_SPREAD_HOURLY_INTERVAL_SECONDS)}"
        f"（实际使用{_interval_text(resolved_interval_seconds)}）。"
    )


def _market_type_text(market_type: MarketType) -> str:
    return "现货" if market_type == MarketType.SPOT else "合约"


def _extend_unique(items: list[str], new_items: list[str]) -> None:
    for item in new_items:
        _append_unique(items, item)


def _warnings_text(items: list[str]) -> str:
    unique_items = list(dict.fromkeys(items))
    return "; ".join(unique_items)


_REALTIME_SERIES_BUDGET = RealtimeSeriesBudget()
_REALTIME_PAIR_SPREAD_CACHE = RealtimeSeriesCache[list[PairSpreadPoint]](_REALTIME_SERIES_BUDGET)
# 实时资金费率由每次价差查询抓到的当前快照累积，和交易所整点结算历史分开保存。
_REALTIME_PAIR_FUNDING_CACHE = RealtimeSeriesCache[list[PairSpreadRealtimeFundingPoint]](
    _REALTIME_SERIES_BUDGET,
)
# 对未提供公开历史 OI 的交易所，保存当前快照并按查询周期形成变化量序列。
_REALTIME_PAIR_OPEN_INTEREST_CACHE = RealtimeSeriesCache[list[PairSpreadOpenInterestPoint]](
    _REALTIME_SERIES_BUDGET,
)
# 单标的跨交易所秒级价差没有统一历史源，使用每次查询抓到的当前价形成本地采样线。
_REALTIME_SYMBOL_SPREAD_CACHE = RealtimeSeriesCache[dict[str, list[SymbolSpreadPoint]]](
    _REALTIME_SERIES_BUDGET,
)

REALTIME_CACHE_RESTART_WARNING = (
    "实时序列缓存已过期或被淘汰，历史从现在重新累积。"
)
REALTIME_CACHE_MISS_WARNING = (
    "实时序列缓存未命中（首次查询或较早的过期/淘汰），历史从现在重新累积。"
)


def _cached_realtime_series(cache, key: str, default, warnings: list[str] | None):
    series = cache.get(key)
    if series is None:
        if warnings is not None and isinstance(cache, RealtimeSeriesCache):
            status = cache.restart_status(key)
            if status is not None:
                _append_unique(warnings, REALTIME_CACHE_RESTART_WARNING
                               if status == "evicted" else REALTIME_CACHE_MISS_WARNING)
        return default
    return series


def realtime_cache_census_view(attribute: str):
    cache = globals().get(attribute)
    return cache.diagnostic_view() if isinstance(cache, RealtimeSeriesCache) else cache


def realtime_cache_stats() -> dict[str, dict[str, int]]:
    """Read sizes only; do not expose user keys or mutate/evict cached series."""
    caches = {
        "_REALTIME_PAIR_SPREAD_CACHE": _REALTIME_PAIR_SPREAD_CACHE,
        "_REALTIME_PAIR_FUNDING_CACHE": _REALTIME_PAIR_FUNDING_CACHE,
        "_REALTIME_PAIR_OPEN_INTEREST_CACHE": _REALTIME_PAIR_OPEN_INTEREST_CACHE,
    }
    result = {
        name: {"keys": len(cache), "points": sum(len(points) for points in cache.values())}
        for name, cache in caches.items()
    }
    result["_REALTIME_SYMBOL_SPREAD_CACHE"] = {
        "keys": len(_REALTIME_SYMBOL_SPREAD_CACHE),
        "points": sum(
            len(points)
            for series in _REALTIME_SYMBOL_SPREAD_CACHE.values()
            for points in series.values()
        ),
    }
    return result


def _realtime_cache_key(
    leg1: PairSpreadLegQuery,
    leg2: PairSpreadLegQuery,
    *,
    leg2_multiplier: float,
    interval_seconds: int,
) -> str:
    return "|".join(
        (
            leg1.exchange,
            leg1.market_type,
            leg1.dex or "",
            leg1.symbol,
            leg2.exchange,
            leg2.market_type,
            leg2.dex or "",
            leg2.symbol,
            f"{leg2_multiplier:.12g}",
            str(interval_seconds),
        )
    )


def _append_realtime_point(
    points: list[PairSpreadPoint],
    point: PairSpreadPoint,
) -> list[PairSpreadPoint]:
    if points and points[-1].bucket_at == point.bucket_at:
        points[-1] = point
    else:
        points.append(point)
    if len(points) > PAIR_SPREAD_REALTIME_MAX_POINTS:
        del points[:-PAIR_SPREAD_REALTIME_MAX_POINTS]
    return points


def _realtime_window_completeness(
    points: list[PairSpreadPoint],
    *,
    observed_at: datetime,
    hours: int,
    interval_seconds: int,
) -> dict[str, int | float | bool]:
    """Measure the full requested window, including missing leading/trailing data."""
    end = _as_utc(observed_at)
    start = end - timedelta(hours=hours)
    expected = ceil(hours * 3600 / interval_seconds)
    timestamps = sorted(_as_utc(point.bucket_at) for point in points)
    edges = [start, *timestamps, end]
    max_gap_ms = max(
        (right - left).total_seconds() * 1000
        for left, right in pairwise(edges)
    )
    actual = len(points)
    return {
        "expected_samples": expected,
        "actual_samples": actual,
        "max_gap_ms": max_gap_ms,
        "complete": actual * 100 >= expected * 95 and max_gap_ms <= interval_seconds * 3000,
    }


def _realtime_funding_point(
    current: PairSpreadCurrentSnapshot,
    bucket_at: datetime,
) -> PairSpreadRealtimeFundingPoint | None:
    left_rate = current.leg1.funding_rate_pct
    right_rate = current.leg2.funding_rate_pct
    left_rate = left_rate if left_rate is not None and isfinite(left_rate) else None
    right_rate = right_rate if right_rate is not None and isfinite(right_rate) else None
    if left_rate is None and right_rate is None:
        return None
    normalized_left = left_rate or 0
    normalized_right = right_rate or 0
    return PairSpreadRealtimeFundingPoint(
        bucket_at=bucket_at,
        left_rate_pct=normalized_left,
        right_rate_pct=normalized_right,
        net_rate_pct=normalized_right - normalized_left,
    )


def _append_realtime_funding_point(
    points: list[PairSpreadRealtimeFundingPoint],
    point: PairSpreadRealtimeFundingPoint,
) -> list[PairSpreadRealtimeFundingPoint]:
    if points and points[-1].bucket_at == point.bucket_at:
        points[-1] = point
    else:
        points.append(point)
    if len(points) > PAIR_SPREAD_REALTIME_MAX_POINTS:
        del points[:-PAIR_SPREAD_REALTIME_MAX_POINTS]
    return points


def _with_open_interest_changes(
    point: PairSpreadOpenInterestPoint,
    previous: PairSpreadOpenInterestPoint | None,
) -> PairSpreadOpenInterestPoint:
    leg1_change = (
        point.leg1_open_interest_usdt - previous.leg1_open_interest_usdt
        if previous is not None
        and point.leg1_open_interest_usdt is not None
        and previous.leg1_open_interest_usdt is not None
        else None
    )
    leg2_change = (
        point.leg2_open_interest_usdt - previous.leg2_open_interest_usdt
        if previous is not None
        and point.leg2_open_interest_usdt is not None
        and previous.leg2_open_interest_usdt is not None
        else None
    )
    return point.model_copy(
        update={
            "leg1_change_usdt": leg1_change,
            "leg2_change_usdt": leg2_change,
            "net_change_usdt": (
                leg2_change - leg1_change
                if leg1_change is not None and leg2_change is not None
                else None
            ),
        }
    )


def _rebuild_open_interest_changes(points: list[PairSpreadOpenInterestPoint]) -> None:
    previous: PairSpreadOpenInterestPoint | None = None
    for index, point in enumerate(points):
        points[index] = _with_open_interest_changes(point, previous)
        previous = points[index]


def _append_realtime_open_interest_point(
    points: list[PairSpreadOpenInterestPoint],
    point: PairSpreadOpenInterestPoint,
) -> list[PairSpreadOpenInterestPoint]:
    if not points:
        is_monotonic_tail = True
        points.append(point)
    elif points[-1].bucket_at == point.bucket_at:
        is_monotonic_tail = len(points) < 2 or points[-2].bucket_at < point.bucket_at
        points[-1] = point
    elif points[-1].bucket_at < point.bucket_at:
        is_monotonic_tail = len(points) < 2 or points[-2].bucket_at < points[-1].bucket_at
        points.append(point)
    else:
        is_monotonic_tail = False
        points.append(point)

    trimmed_head = len(points) > PAIR_SPREAD_REALTIME_MAX_POINTS
    if trimmed_head:
        if PAIR_SPREAD_REALTIME_MAX_POINTS <= 0:
            del points[:]
        else:
            del points[:-PAIR_SPREAD_REALTIME_MAX_POINTS]

    if is_monotonic_tail:
        if points:
            if trimmed_head:
                points[0] = _with_open_interest_changes(points[0], None)
            if not trimmed_head or len(points) > 1:
                previous = points[-2] if len(points) >= 2 else None
                points[-1] = _with_open_interest_changes(points[-1], previous)
    else:
        _rebuild_open_interest_changes(points)
    return points


def _open_interest_point_from_current(
    current: PairSpreadCurrentSnapshot,
    bucket_at: datetime,
) -> PairSpreadOpenInterestPoint:
    leg1_source = _open_interest_source_for_leg(current.leg1)
    leg2_source = _open_interest_source_for_leg(current.leg2)
    return PairSpreadOpenInterestPoint(
        bucket_at=bucket_at,
        leg1_open_interest_usdt=current.leg1.open_interest_usdt,
        leg2_open_interest_usdt=current.leg2.open_interest_usdt,
        source=_combine_open_interest_sources(leg1_source, leg2_source),
        leg1_source=leg1_source,
        leg2_source=leg2_source,
    )


def _realtime_open_interest_points_from_current(
    cache_key: str,
    current: PairSpreadCurrentSnapshot | None,
    *,
    observed_at: datetime,
    interval_seconds: int,
    hours: int,
    warnings: list[str] | None = None,
) -> list[PairSpreadOpenInterestPoint]:
    if current is None:
        return []
    if current.leg1.open_interest_usdt is None and current.leg2.open_interest_usdt is None:
        return []
    observed_utc = _as_utc(observed_at)
    cached_open_interest = _cached_realtime_series(
        _REALTIME_PAIR_OPEN_INTEREST_CACHE, cache_key, [], warnings,
    )
    _append_realtime_open_interest_point(
        cached_open_interest,
        _open_interest_point_from_current(
            current,
            _floor_interval(observed_utc, interval_seconds),
        ),
    )
    _REALTIME_PAIR_OPEN_INTEREST_CACHE[cache_key] = cached_open_interest
    cutoff = observed_utc - timedelta(hours=hours)
    return [
        point
        for point in cached_open_interest
        if cutoff <= point.bucket_at <= observed_utc
    ]


def _realtime_funding_points_from_current(
    cache_key: str,
    current: PairSpreadCurrentSnapshot | None,
    *,
    observed_at: datetime,
    interval_seconds: int,
    hours: int,
    warnings: list[str] | None = None,
) -> list[PairSpreadRealtimeFundingPoint]:
    if current is None:
        return []
    observed_utc = _as_utc(observed_at)
    cached_funding = _cached_realtime_series(
        _REALTIME_PAIR_FUNDING_CACHE, cache_key, [], warnings,
    )
    current_funding_point = _realtime_funding_point(
        current,
        _floor_interval(observed_utc, interval_seconds),
    )
    if current_funding_point is not None:
        _append_realtime_funding_point(cached_funding, current_funding_point)
    _REALTIME_PAIR_FUNDING_CACHE[cache_key] = cached_funding
    cutoff = observed_utc - timedelta(hours=hours)
    return [
        point
        for point in cached_funding
        if cutoff <= point.bucket_at <= observed_utc
    ]


def _hyperliquid_history_limit_warning(
    exchanges: set[str],
    *,
    hours: int,
    interval_minutes: int,
) -> str | None:
    expected_points = ceil(hours * 60 / interval_minutes)
    if "hyperliquid" not in exchanges or expected_points <= HYPERLIQUID_CANDLE_LIMIT:
        return None
    max_days = HYPERLIQUID_CANDLE_LIMIT * interval_minutes / 60 / 24
    recommended = next(
        (
            candidate
            for candidate in (1, 5, 15, 60, 240, 1440)
            if ceil(hours * 60 / candidate) <= HYPERLIQUID_CANDLE_LIMIT
        ),
        None,
    )
    recommendation = (
        f"；切换到{recommended}分钟可覆盖{_duration_text(hours)}"
        if recommended is not None
        else ""
    )
    return (
        f"Hyperliquid 官方接口只提供最近{HYPERLIQUID_CANDLE_LIMIT}根K线："
        f"{_duration_text(hours)}的{interval_minutes}分钟周期需要约{expected_points}根，"
        f"当前最多约{max_days:.1f}天{recommendation}。"
    )


def build_pair_spread_points(
    leg1_klines: list[PairSpreadKlinePoint],
    leg2_klines: list[PairSpreadKlinePoint],
    *,
    leg2_multiplier: float = 1.0,
) -> list[PairSpreadPoint]:
    if leg2_multiplier <= 0:
        raise ValueError("leg2_multiplier must be positive")
    leg1_by_time = {point.bucket_at: point.close for point in leg1_klines}
    leg2_by_time = {point.bucket_at: point.close for point in leg2_klines}
    points: list[PairSpreadPoint] = []
    for bucket_at in sorted(leg1_by_time.keys() & leg2_by_time.keys()):
        leg1_close = leg1_by_time[bucket_at]
        leg2_close = leg2_by_time[bucket_at] / leg2_multiplier
        if leg1_close <= 0 or leg2_close <= 0:
            continue
        spread_abs = leg2_close - leg1_close
        points.append(
            PairSpreadPoint(
                bucket_at=bucket_at,
                leg1_close=leg1_close,
                leg2_close=leg2_close,
                spread_abs=spread_abs,
                spread_pct=_spread_pct(spread_abs, leg1_close, leg2_close),
            )
        )
    return points


def build_pair_hourly_volume_points(
    leg1_klines: list[PairSpreadKlinePoint],
    leg2_klines: list[PairSpreadKlinePoint],
) -> list[PairSpreadHourlyVolumePoint]:
    leg1_by_hour = _hourly_volume_totals(leg1_klines)
    leg2_by_hour = _hourly_volume_totals(leg2_klines)
    volume_hours = sorted(leg1_by_hour.keys() | leg2_by_hour.keys())
    if not volume_hours:
        return []

    points: list[PairSpreadHourlyVolumePoint] = []
    bucket_at = volume_hours[0]
    last_bucket_at = volume_hours[-1]
    while bucket_at <= last_bucket_at:
        leg1_volume = leg1_by_hour.get(bucket_at)
        leg2_volume = leg2_by_hour.get(bucket_at)
        total_volume = (
            (leg1_volume or 0) + (leg2_volume or 0)
            if leg1_volume is not None or leg2_volume is not None
            else None
        )
        volume_diff = (
            leg2_volume - leg1_volume
            if leg1_volume is not None and leg2_volume is not None
            else None
        )
        volume_ratio = (
            leg2_volume / leg1_volume
            if leg1_volume is not None
            and leg1_volume > 0
            and leg2_volume is not None
            else None
        )
        points.append(
            PairSpreadHourlyVolumePoint(
                bucket_at=bucket_at,
                leg1_volume_usdt=leg1_volume,
                leg2_volume_usdt=leg2_volume,
                total_volume_usdt=total_volume,
                volume_diff_usdt=volume_diff,
                volume_ratio=volume_ratio,
            )
        )
        bucket_at += timedelta(hours=1)
    return points


def build_symbol_spread_points(
    base_klines: list[PairSpreadKlinePoint],
    exchange_klines: list[PairSpreadKlinePoint],
    *,
    base_price_multiplier: float = 1.0,
    exchange_price_multiplier: float = 1.0,
) -> list[SymbolSpreadPoint]:
    if base_price_multiplier <= 0 or exchange_price_multiplier <= 0:
        raise ValueError("price multipliers must be positive")
    base_by_time = {point.bucket_at: point.close for point in base_klines}
    exchange_by_time = {point.bucket_at: point.close for point in exchange_klines}
    points: list[SymbolSpreadPoint] = []
    for bucket_at in sorted(base_by_time.keys() & exchange_by_time.keys()):
        base_close = base_by_time[bucket_at] * base_price_multiplier
        exchange_close = exchange_by_time[bucket_at] * exchange_price_multiplier
        if base_close <= 0 or exchange_close <= 0:
            continue
        spread_abs = exchange_close - base_close
        points.append(
            SymbolSpreadPoint(
                bucket_at=bucket_at,
                base_close=base_close,
                exchange_close=exchange_close,
                spread_abs=spread_abs,
                spread_pct=_spread_pct(spread_abs, base_close, exchange_close),
            )
        )
    return points


def _symbol_spread_stats(points: list[SymbolSpreadPoint], field: str) -> PairSpreadValueStats:
    return _stats([getattr(point, field) for point in points])


def _symbol_spread_series(
    *,
    exchange: str,
    symbol: str,
    market_type: MarketType,
    points: list[SymbolSpreadPoint],
    current: SymbolSpreadPoint | None = None,
) -> SymbolSpreadSeries:
    stats_points = [*points]
    if current is not None:
        if stats_points and stats_points[-1].bucket_at == current.bucket_at:
            stats_points[-1] = current
        elif not stats_points or stats_points[-1].bucket_at < current.bucket_at:
            stats_points.append(current)
    return SymbolSpreadSeries(
        exchange=exchange,
        symbol=symbol,
        market_type=market_type,
        point_count=len(points),
        first_seen_at=points[0].bucket_at if points else None,
        last_seen_at=points[-1].bucket_at if points else None,
        spread_abs=_symbol_spread_stats(stats_points, "spread_abs"),
        spread_pct=_symbol_spread_stats(stats_points, "spread_pct"),
        current=current,
        points=points,
    )


def _symbol_current_price_snapshot(leg: PairSpreadCurrentLeg) -> SymbolExchangePriceSnapshot:
    return SymbolExchangePriceSnapshot(
        exchange=leg.exchange,
        symbol=leg.symbol,
        market_type=leg.market_type,
        raw_symbol=leg.raw_symbol,
        price=leg.price,
        price_field=leg.price_field,
        funding_rate_pct=leg.funding_rate_pct,
        timestamp=leg.timestamp,
    )


def _symbol_current_spread_point(
    base_leg: PairSpreadCurrentLeg,
    exchange_leg: PairSpreadCurrentLeg,
    bucket_at: datetime,
) -> SymbolSpreadPoint:
    spread_abs = exchange_leg.price - base_leg.price
    return SymbolSpreadPoint(
        bucket_at=bucket_at,
        base_close=base_leg.price,
        exchange_close=exchange_leg.price,
        spread_abs=spread_abs,
        spread_pct=_spread_pct(spread_abs, base_leg.price, exchange_leg.price),
    )


def _append_symbol_spread_point(
    points: list[SymbolSpreadPoint],
    point: SymbolSpreadPoint,
) -> list[SymbolSpreadPoint]:
    if points and points[-1].bucket_at == point.bucket_at:
        points[-1] = point
    else:
        points.append(point)
    if len(points) > PAIR_SPREAD_REALTIME_MAX_POINTS:
        del points[:-PAIR_SPREAD_REALTIME_MAX_POINTS]
    return points


def _symbol_spread_cache_key(
    *,
    symbol: str,
    market_type: MarketType,
    base_exchange: str,
    exchanges: list[str],
    legs_by_exchange: dict[str, PairSpreadLegQuery] | None = None,
    price_multipliers_by_exchange: dict[str, float] | None = None,
    interval_seconds: int,
) -> str:
    legs_by_exchange = legs_by_exchange or {}
    price_multipliers_by_exchange = price_multipliers_by_exchange or {}
    return "|".join(
        (
            _compact_symbol(symbol),
            str(market_type),
            base_exchange,
            ",".join(exchanges),
            ",".join(
                (
                    f"{exchange}:"
                    f"{(legs_by_exchange[exchange].dex or '') if exchange == 'hyperliquid' else ''}:"
                    f"{legs_by_exchange[exchange].symbol}:"
                    f"{price_multipliers_by_exchange.get(exchange, 1.0):.12g}"
                )
                for exchange in exchanges
                if exchange in legs_by_exchange
            ),
            str(interval_seconds),
        )
    )


def _normalize_symbol_spread_exchanges(
    exchanges: list[str] | None,
    base_exchange: str,
) -> list[str]:
    allowed = set(SUPPORTED_SYMBOL_SPREAD_EXCHANGES)
    requested = exchanges or list(SUPPORTED_SYMBOL_SPREAD_EXCHANGES)
    normalized: list[str] = []
    for exchange in [base_exchange, *requested]:
        item = exchange.strip().lower()
        if item in allowed and item not in normalized:
            normalized.append(item)
    return normalized


class PartialKlineHistoryError(RuntimeError):
    """Failed pagination with verified prices and a half-open covered interval."""

    def __init__(
        self, message: str, points: list[PairSpreadKlinePoint],
        covered_start: datetime, covered_end: datetime,
    ) -> None:
        super().__init__(message)
        self.points = points
        self.covered_start = covered_start
        self.covered_end = covered_end


class PairSpreadQueryService:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        shared_cache: PairSpreadSharedCache | None = None,
    ) -> None:
        self.client = client or httpx.AsyncClient(
            timeout=PAIR_SPREAD_TIMEOUT,
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
            limits=DEFAULT_LIMITS,
            http2=False,
            trust_env=True,
        )
        self._owns_client = client is None
        self._shared_cache = shared_cache
        self._hyperliquid_dex_names: list[str] | None = None
        self._hyperliquid_dex_names_task: asyncio.Task[list[str]] | None = None
        self._hyperliquid_dex_details: dict[str, str] = {}
        self._hyperliquid_meta_contexts_by_dex: dict[str, tuple[dict[str, Any], list[Any]]] = {}
        self._hyperliquid_coins_fresh_at: dict[str, float] = {}
        self._hyperliquid_upstream_fetched_at: dict[str, float] = {}
        self._hyperliquid_meta_tasks_by_dex: dict[
            str, asyncio.Task[tuple[dict[str, Any], list[Any]]]
        ] = {}
        self._hyperliquid_coin_by_base: dict[tuple[str, str], tuple[str, str]] = {}
        self._lighter_markets: dict[
            str, tuple[datetime, dict[tuple[MarketType, str], dict[str, Any]]]
        ] = {}
        self._lighter_markets_lock = asyncio.Lock()
        self._arcus_markets: tuple[datetime, list[dict[str, Any]]] | None = None
        self._arcus_markets_lock = asyncio.Lock()

    def _has_default_http_methods(self) -> bool:
        cls = type(self)
        return (
            "_get_json" not in self.__dict__
            and "_post_json" not in self.__dict__
            and cls._get_json is PairSpreadQueryService._get_json
            and cls._post_json is PairSpreadQueryService._post_json
        )

    def _can_use_shared_http_cache(self) -> bool:
        return self._shared_cache is not None and self._has_default_http_methods()

    def _can_use_shared_kline_cache(self) -> bool:
        cls = type(self)
        return (
            self._can_use_shared_http_cache()
            and "_fetch_klines" not in self.__dict__
            and "_fetch_hyperliquid_klines" not in self.__dict__
            and cls._fetch_klines is PairSpreadQueryService._fetch_klines
            and cls._fetch_hyperliquid_klines is PairSpreadQueryService._fetch_hyperliquid_klines
        )

    def _has_default_funding_methods(self) -> bool:
        cls = type(self)
        return (
            "_fetch_funding_history" not in self.__dict__
            and "_fetch_hyperliquid_funding" not in self.__dict__
            and cls._fetch_funding_history is PairSpreadQueryService._fetch_funding_history
            and cls._fetch_hyperliquid_funding is PairSpreadQueryService._fetch_hyperliquid_funding
        )

    def _can_parallelize_current_with_klines(self) -> bool:
        cls = type(self)
        klines_mocked = (
            "_fetch_klines" in self.__dict__
            or "_fetch_klines_with_warning" in self.__dict__
            or cls._fetch_klines is not PairSpreadQueryService._fetch_klines
            or cls._fetch_klines_with_warning is not PairSpreadQueryService._fetch_klines_with_warning
        )
        if not klines_mocked or not self._owns_client:
            return True
        return (
            "_fetch_current_leg" in self.__dict__
            or "_fetch_current_with_warning" in self.__dict__
            or cls._fetch_current_leg is not PairSpreadQueryService._fetch_current_leg
            or cls._fetch_current_with_warning is not PairSpreadQueryService._fetch_current_with_warning
        )

    async def aclose(self) -> None:
        if self._owns_client and not self.client.is_closed:
            await self.client.aclose()

    async def fetch_market_klines(
        self,
        market: MarketSnapshot,
        *,
        start: datetime,
        end: datetime,
    ) -> list[PairSpreadKlinePoint]:
        if market.exchange == "hyperliquid":
            payload = await self._post_json(
                "https://api.hyperliquid.xyz/info",
                {
                    "type": "candleSnapshot",
                    "req": {
                        "coin": market.raw_symbol,
                        "interval": "1m",
                        "startTime": _to_ms(start),
                        "endTime": _to_ms(end),
                    },
                },
            )
            if not isinstance(payload, list):
                raise RuntimeError("Hyperliquid 分钟K线响应格式异常")
            return _dedupe_sorted([
                point
                for row in payload if isinstance(row, dict)
                if (point := _parse_dict_kline(row, ("t",), ("c",))) is not None
                and start <= point.bucket_at <= end
            ])
        symbol = market.raw_symbol
        if market.exchange in {"lighter", "rh-lighter"}:
            profile = lighter_endpoint_profile(market.exchange)
            resolved = lighter_symbol(symbol, market.market_type, spot_quote=profile.spot_quote)
            if resolved is None:
                raise RuntimeError("Lighter 原始市场无法解析，未替用规范标的行情")
            symbol = resolved[0]
        return await self._fetch_klines(
            market.exchange, symbol, start, end, 1, market.market_type
        )

    async def _resolved_result_leg(self, leg: PairSpreadLegQuery) -> PairSpreadLegQuery:
        if leg.exchange != "hyperliquid" or leg.market_type != MarketType.FUTURE or leg.dex is not None:
            return leg
        try:
            _, dex = await self._resolve_hyperliquid_coin(leg.symbol)
        except Exception as exc:  # keep query failures in the API's 502 path.
            raise PairSpreadQueryError(f"Hyperliquid DEX 解析失败: {exc}") from exc
        return leg.model_copy(update={"dex": _hyperliquid_public_dex(dex)})

    async def query_funding_history(
        self,
        leg1: PairSpreadLegQuery,
        leg2: PairSpreadLegQuery,
        *,
        start: datetime,
        end: datetime,
    ) -> PairSpreadFundingHistoryResult:
        start_at = _as_utc(start)
        end_at = _as_utc(end)
        if start_at > end_at:
            raise PairSpreadQueryError("开始时间不能晚于结束时间")

        warnings: list[str] = []
        funding1, funding2 = await asyncio.gather(
            self._fetch_funding_with_warning(leg1, start_at, end_at, warnings),
            self._fetch_funding_with_warning(leg2, start_at, end_at, warnings),
        )
        funding_history = sorted(
            (
                point
                for point in [*funding1, *funding2]
                if start_at <= _as_utc(point.funding_time) <= end_at
            ),
            key=lambda item: item.funding_time,
        )
        return PairSpreadFundingHistoryResult(
            leg1=leg1,
            leg2=leg2,
            start_at=start_at,
            end_at=end_at,
            funding_history=funding_history,
            warnings=warnings,
        )

    async def query_range_backtest(
        self, payload: PairRangeBacktestRequest, *, fee_settings: FeeSettings,
    ) -> PairRangeBacktestResult:
        hours = ceil((payload.end_at - payload.start_at).total_seconds() / 3600)
        granularity = _resolve_historical_interval_seconds(hours, 60)
        # Validate both endpoint windows in UTC before resolving markets or doing I/O.
        try:
            window = timedelta(seconds=5 * granularity)
            windows = {}
            for at in (payload.start_at, payload.end_at):
                center = _as_utc(at).replace(second=0, microsecond=0)
                windows[at] = (center - window, center + window)
        except OverflowError as exc:
            raise HTTPException(status_code=422, detail="端点 K 线窗口超出支持的日期范围") from exc
        # Resolve DEX once before any price/funding I/O, retaining exact identity.
        legs = await asyncio.gather(
            self._resolved_result_leg(payload.leg1), self._resolved_result_leg(payload.leg2),
        )
        payload = payload.model_copy(update={"leg1": legs[0], "leg2": legs[1]})

        async def load(leg: PairSpreadLegQuery) -> RangeLegData:
            warnings: list[str] = []

            async def endpoint(at: datetime) -> list[PairSpreadKlinePoint]:
                # Only a small candle window around each endpoint, regardless of span.
                return await self._fetch_klines_with_warning(
                    leg.exchange, leg.symbol, leg.market_type, leg.dex,
                    *windows[at], granularity // 60, warnings,
                )

            entry, exit_points, funding, current = await asyncio.gather(
                endpoint(payload.start_at), endpoint(payload.end_at),
                self._fetch_funding_with_warning(leg, payload.start_at, payload.end_at, warnings),
                self._fetch_current_with_warning(leg, warnings),
            )
            return RangeLegData(
                entry_points=tuple(entry), exit_points=tuple(exit_points),
                funding=tuple(funding), current=current, granularity_seconds=granularity,
                warnings=tuple(warnings),
            )

        # Identical legs share one data fetch, including funding history.
        if legs[0] == legs[1]:
            data1 = data2 = await load(legs[0])
        else:
            data1, data2 = await asyncio.gather(*(load(leg) for leg in legs))
        try:
            return calculate_range_backtest(
                payload, leg1_data=data1, leg2_data=data2, fee_settings=fee_settings,
            )
        except ValueError as exc:
            raise PairSpreadQueryError(str(exc)) from exc

    async def query(
        self,
        leg1: PairSpreadLegQuery,
        leg2: PairSpreadLegQuery,
        *,
        hours: int,
        interval_minutes: int = 1,
        interval_seconds: int | None = None,
        leg2_multiplier: float = 1.0,
        now: datetime | None = None,
        include_current: bool = True,
        include_series: bool = True,
        include_open_interest: bool = True,
        include_funding: bool = True,
        include_hourly_volume: bool = True,
    ) -> PairSpreadQueryResult:
        if leg2_multiplier <= 0:
            raise PairSpreadQueryError("leg2_multiplier must be positive")
        if hours < 1:
            raise PairSpreadQueryError("hours must be at least 1")
        requested_interval_seconds = interval_seconds or interval_minutes * 60
        resolved_interval_seconds = _resolve_historical_interval_seconds(
            hours,
            requested_interval_seconds,
        )
        interval_adjustment_warning = _historical_interval_adjustment_warning(
            hours,
            requested_interval_seconds,
            resolved_interval_seconds,
        )
        if resolved_interval_seconds not in PAIR_SPREAD_HISTORICAL_INTERVAL_SECONDS:
            if not include_current:
                raise PairSpreadQueryError(
                    "秒级周期只支持实时采样，历史对比请使用 1 分钟、5 分钟、15 分钟、1 小时、4 小时或 1 天周期"
                )
            return await self._query_realtime(
                leg1,
                leg2,
                hours=hours,
                interval_seconds=resolved_interval_seconds,
                leg2_multiplier=leg2_multiplier,
                now=now,
                include_series=include_series,
            )
        interval_minutes = _interval_minutes_from_seconds(resolved_interval_seconds)
        observed_at = now or utc_now()
        end = _floor_minute(observed_at)
        requested_start = end - timedelta(hours=hours)
        warnings: list[str] = [interval_adjustment_warning] if interval_adjustment_warning else []
        kline_keys = list(
            dict.fromkeys(
                (
                    (leg1.exchange, leg1.symbol, leg1.market_type, leg1.dex),
                    (leg2.exchange, leg2.symbol, leg2.market_type, leg2.dex),
                )
            )
        )

        points: list[PairSpreadPoint] = []
        leg1_klines: list[PairSpreadKlinePoint] = []
        leg2_klines: list[PairSpreadKlinePoint] = []
        used_start = requested_start
        failed_window_warnings: list[str] = []

        window_hours_list = _query_window_hours(hours)
        first_window_start = end - timedelta(hours=window_hours_list[0])
        first_window_warnings: list[str] = []
        cur1_warnings: list[str] = []
        cur2_warnings: list[str] = []
        fund1_warnings: list[str] = []
        fund2_warnings: list[str] = []
        current_leg1: PairSpreadCurrentLeg | None = None
        current_leg2: PairSpreadCurrentLeg | None = None
        funding1: list[PairSpreadFundingPoint] = []
        funding2: list[PairSpreadFundingPoint] = []
        anchor_lookback = timedelta(hours=FUNDING_ANCHOR_LOOKBACK_HOURS)
        funding_anchors: list[PairSpreadFundingPoint] = []

        first_kline_coros = [
            self._fetch_klines_with_warning(
                exchange,
                symbol,
                market_type,
                dex,
                first_window_start,
                end,
                interval_minutes,
                first_window_warnings,
            )
            for exchange, symbol, market_type, dex in kline_keys
        ]
        parallel_current = include_current and self._can_parallelize_current_with_klines()
        if parallel_current:
            if include_series and include_funding:
                # 历史费率起点前移 12h 仅用于提取窗口前置锚点，funding_history 仍严格限定在窗口内。
                gathered_first = await asyncio.gather(
                    *first_kline_coros,
                    self._fetch_current_with_warning(leg1, cur1_warnings),
                    self._fetch_current_with_warning(leg2, cur2_warnings),
                    self._fetch_funding_with_warning(
                        leg1, first_window_start - anchor_lookback, end, fund1_warnings
                    ),
                    self._fetch_funding_with_warning(
                        leg2, first_window_start - anchor_lookback, end, fund2_warnings
                    ),
                )
                kline_count = len(first_kline_coros)
                first_kline_results = list(gathered_first[:kline_count])
                current_leg1, current_leg2, funding1, funding2 = gathered_first[kline_count:]
            else:
                gathered_first = await asyncio.gather(
                    *first_kline_coros,
                    self._fetch_current_with_warning(leg1, cur1_warnings),
                    self._fetch_current_with_warning(leg2, cur2_warnings),
                )
                kline_count = len(first_kline_coros)
                first_kline_results = list(gathered_first[:kline_count])
                current_leg1, current_leg2 = gathered_first[kline_count:]
        else:
            first_kline_results = list(await asyncio.gather(*first_kline_coros))

        for idx, window_hours in enumerate(window_hours_list):
            if idx == 0:
                window_start = first_window_start
                window_warnings = first_window_warnings
                kline_results = first_kline_results
            else:
                window_start = end - timedelta(hours=window_hours)
                window_warnings = []
                kline_results = list(
                    await asyncio.gather(
                        *(
                            self._fetch_klines_with_warning(
                                exchange,
                                symbol,
                                market_type,
                                dex,
                                window_start,
                                end,
                                interval_minutes,
                                window_warnings,
                            )
                            for exchange, symbol, market_type, dex in kline_keys
                        )
                    )
                )
            klines_by_key = dict(zip(kline_keys, kline_results, strict=True))
            candidate_leg1_klines = klines_by_key[(leg1.exchange, leg1.symbol, leg1.market_type, leg1.dex)]
            candidate_leg2_klines = klines_by_key[(leg2.exchange, leg2.symbol, leg2.market_type, leg2.dex)]
            candidate_points = build_pair_spread_points(
                candidate_leg1_klines,
                candidate_leg2_klines,
                leg2_multiplier=leg2_multiplier,
            )
            if candidate_points:
                points = candidate_points
                leg1_klines = candidate_leg1_klines
                leg2_klines = candidate_leg2_klines
                used_start = window_start
                if window_hours != hours:
                    _append_unique(
                        warnings,
                        f"请求{_duration_text(hours)}没有拿到可对齐K线，已自动改查最近{_duration_text(window_hours)}。"
                    )
                _extend_unique(warnings, window_warnings)
                break
            _extend_unique(failed_window_warnings, window_warnings)

        if not points:
            suffix = f": {_warnings_text(failed_window_warnings)}" if failed_window_warnings else ""
            raise PairSpreadQueryError(f"没有拿到可对齐的历史K线{suffix}")

        earliest_expected = used_start + timedelta(minutes=interval_minutes)
        pending_shortfall_warning: str | None = None
        pending_shortfall_leg_side: str | None = None
        pending_shortfall_first_at: datetime | None = None
        if points[0].bucket_at > earliest_expected:
            history_limit_warning = _hyperliquid_history_limit_warning(
                {
                    leg.exchange
                    for leg in (leg1, leg2)
                    if leg.market_type == MarketType.FUTURE
                },
                hours=hours,
                interval_minutes=interval_minutes,
            )
            if history_limit_warning is not None:
                pending_shortfall_warning = history_limit_warning
            elif leg1_klines and leg2_klines:
                leg1_first = leg1_klines[0].bucket_at
                leg2_first = leg2_klines[0].bucket_at
                if leg1_first > leg2_first and leg1_first > earliest_expected:
                    pending_shortfall_leg_side = "左腿"
                    pending_shortfall_first_at = leg1_first
                elif leg2_first > leg1_first and leg2_first > earliest_expected:
                    pending_shortfall_leg_side = "右腿"
                    pending_shortfall_first_at = leg2_first
                else:
                    pending_shortfall_warning = (
                        f"请求{_duration_text(hours)}，最早可对齐K线为"
                        f"{_display_time(points[0].bucket_at)}，已按可获取数据展示。"
                    )
            else:
                pending_shortfall_warning = (
                    f"请求{_duration_text(hours)}，最早可对齐K线为"
                    f"{_display_time(points[0].bucket_at)}，已按可获取数据展示。"
                )

        current: PairSpreadCurrentSnapshot | None = None
        if include_current:
            if not parallel_current:
                funding_start = points[0].bucket_at
                funding_end = points[-1].bucket_at
                if include_series and include_funding:
                    current_leg1, current_leg2, funding1, funding2 = await asyncio.gather(
                        self._fetch_current_with_warning(leg1, cur1_warnings),
                        self._fetch_current_with_warning(leg2, cur2_warnings),
                        self._fetch_funding_with_warning(
                            leg1, funding_start - anchor_lookback, funding_end, fund1_warnings
                        ),
                        self._fetch_funding_with_warning(
                            leg2, funding_start - anchor_lookback, funding_end, fund2_warnings
                        ),
                    )
                else:
                    current_leg1, current_leg2 = await asyncio.gather(
                        self._fetch_current_with_warning(leg1, cur1_warnings),
                        self._fetch_current_with_warning(leg2, cur2_warnings),
                    )
            _extend_unique(warnings, cur1_warnings)
            _extend_unique(warnings, cur2_warnings)
            if include_series and include_funding:
                _extend_unique(warnings, fund1_warnings)
                _extend_unique(warnings, fund2_warnings)
                funding_start = points[0].bucket_at
                funding_end = points[-1].bucket_at
                anchor1 = _extract_latest_funding_anchor(
                    funding1, funding_start=funding_start, lookback=anchor_lookback
                )
                anchor2 = _extract_latest_funding_anchor(
                    funding2, funding_start=funding_start, lookback=anchor_lookback
                )
                deduped_anchors: list[PairSpreadFundingPoint] = []
                seen_anchor_keys: set[tuple[str, str, str | None, datetime]] = set()
                for anchor in (anchor1, anchor2):
                    if anchor is None:
                        continue
                    anchor_key = (
                        anchor.exchange,
                        anchor.symbol,
                        anchor.dex,
                        _as_utc(anchor.funding_time),
                    )
                    if anchor_key not in seen_anchor_keys:
                        seen_anchor_keys.add(anchor_key)
                        deduped_anchors.append(anchor)
                funding_anchors = sorted(deduped_anchors, key=lambda item: _as_utc(item.funding_time))
                if self._has_default_funding_methods():
                    funding1 = [
                        item
                        for item in funding1
                        if funding_start <= _as_utc(item.funding_time) <= funding_end
                    ]
                    funding2 = [
                        item
                        for item in funding2
                        if funding_start <= _as_utc(item.funding_time) <= funding_end
                    ]
                else:
                    # 防止单测覆盖费率方法时窗口前锚点混入 funding_history，同时兼容既有上界夹具。
                    funding1 = [
                        item for item in funding1 if _as_utc(item.funding_time) >= funding_start
                    ]
                    funding2 = [
                        item for item in funding2 if _as_utc(item.funding_time) >= funding_start
                    ]
            current = (
                self._build_current_snapshot(
                    current_leg1,
                    _scale_current_leg(current_leg2, leg2_multiplier),
                    observed_at,
                )
                if current_leg1 is not None and current_leg2 is not None
                else None
            )
        cache_key = _realtime_cache_key(
            leg1,
            leg2,
            leg2_multiplier=leg2_multiplier,
            interval_seconds=resolved_interval_seconds,
        )
        realtime_funding = (
            _realtime_funding_points_from_current(
                cache_key,
                current,
                observed_at=observed_at,
                interval_seconds=resolved_interval_seconds,
                hours=hours,
                warnings=warnings,
            )
            if include_series and include_funding
            else []
        )
        if include_open_interest:
            oi_warnings: list[str] = []
            (open_interest, open_interest_sources), resolved_leg1, resolved_leg2 = await asyncio.gather(
                self._query_open_interest(
                    leg1,
                    leg2,
                    start=points[0].bucket_at,
                    end=end,
                    interval_minutes=interval_minutes,
                    leg1_klines=leg1_klines,
                    leg2_klines=leg2_klines,
                    current=current,
                    cache_key=cache_key,
                    observed_at=observed_at,
                    hours=hours,
                    interval_seconds=resolved_interval_seconds,
                    warnings=oi_warnings,
                ),
                self._resolved_result_leg(leg1),
                self._resolved_result_leg(leg2),
            )
            _extend_unique(warnings, oi_warnings)
        else:
            leg1_oi_src = (
                OPEN_INTEREST_SOURCE_NOT_APPLICABLE
                if leg1.market_type == MarketType.SPOT
                else OPEN_INTEREST_SOURCE_UNAVAILABLE
            )
            leg2_oi_src = (
                OPEN_INTEREST_SOURCE_NOT_APPLICABLE
                if leg2.market_type == MarketType.SPOT
                else OPEN_INTEREST_SOURCE_UNAVAILABLE
            )
            open_interest = []
            open_interest_sources = (
                _combine_open_interest_sources(leg1_oi_src, leg2_oi_src),
                leg1_oi_src,
                leg2_oi_src,
            )
            resolved_leg1, resolved_leg2 = await asyncio.gather(
                self._resolved_result_leg(leg1),
                self._resolved_result_leg(leg2),
            )

        if pending_shortfall_warning is not None:
            warnings.insert(0, pending_shortfall_warning)
        elif pending_shortfall_leg_side is not None and pending_shortfall_first_at is not None:
            bottleneck_leg = resolved_leg1 if pending_shortfall_leg_side == "左腿" else resolved_leg2
            shortfall_detail = (
                f"（{_leg_warning_label(pending_shortfall_leg_side, bottleneck_leg)} "
                f"最早 {_display_time(pending_shortfall_first_at)}）"
            )
            warnings.insert(
                0,
                f"请求{_duration_text(hours)}，最早可对齐K线为"
                f"{_display_time(points[0].bucket_at)}{shortfall_detail}，已按可获取数据展示。",
            )

        return PairSpreadQueryResult(
            leg1=resolved_leg1,
            leg2=resolved_leg2,
            hours=hours,
            interval_minutes=interval_minutes,
            interval_seconds=resolved_interval_seconds,
            leg2_multiplier=leg2_multiplier,
            observed_at=observed_at,
            point_count=len(points),
            first_seen_at=points[0].bucket_at,
            last_seen_at=points[-1].bucket_at,
            spread_abs=_stats([point.spread_abs for point in points]),
            spread_pct=_stats([point.spread_pct for point in points]),
            current=current,
            points=points if include_series else [],
            hourly_volume=(
                build_pair_hourly_volume_points(leg1_klines, leg2_klines)
                if include_series and include_hourly_volume
                else []
            ),
            open_interest=open_interest if include_series else [],
            open_interest_source=open_interest_sources[0],
            open_interest_leg1_source=open_interest_sources[1],
            open_interest_leg2_source=open_interest_sources[2],
            funding_history=(
                sorted(funding1 + funding2, key=lambda item: item.funding_time)
                if include_series and include_funding
                else []
            ),
            funding_anchors=funding_anchors if include_series and include_funding else [],
            realtime_funding=realtime_funding if include_series and include_funding else [],
            warnings=warnings,
        )

    async def query_symbol_spreads(
        self,
        symbol: str,
        *,
        market_type: MarketType = MarketType.FUTURE,
        base_exchange: str = "binance",
        exchanges: list[str] | None = None,
        hours: int,
        interval_seconds: int = 60,
        now: datetime | None = None,
        include_current: bool = True,
        legs_by_exchange: dict[str, PairSpreadLegQuery] | None = None,
        price_multipliers_by_exchange: dict[str, float] | None = None,
        display_symbol: str | None = None,
    ) -> SymbolSpreadQueryResult:
        price_multipliers_by_exchange = price_multipliers_by_exchange or {}
        if hours < 1:
            raise PairSpreadQueryError("hours must be at least 1")
        requested_interval_seconds = interval_seconds
        resolved_interval_seconds = _resolve_historical_interval_seconds(
            hours,
            requested_interval_seconds,
        )
        interval_adjustment_warning = _historical_interval_adjustment_warning(
            hours,
            requested_interval_seconds,
            resolved_interval_seconds,
        )
        if resolved_interval_seconds not in PAIR_SPREAD_HISTORICAL_INTERVAL_SECONDS:
            if not include_current:
                raise PairSpreadQueryError(
                    "秒级周期只支持实时采样，历史对比请使用 1 分钟、5 分钟、15 分钟、1 小时、4 小时或 1 天周期"
                )
            return await self._query_symbol_spreads_realtime(
                symbol,
                market_type=market_type,
                base_exchange=base_exchange,
                exchanges=exchanges,
                hours=hours,
                interval_seconds=resolved_interval_seconds,
                now=now,
                legs_by_exchange=legs_by_exchange,
                price_multipliers_by_exchange=price_multipliers_by_exchange,
                display_symbol=display_symbol,
            )

        interval_seconds = resolved_interval_seconds
        interval_minutes = _interval_minutes_from_seconds(interval_seconds)
        observed_at = now or utc_now()
        end = _floor_minute(observed_at)
        requested_start = end - timedelta(hours=hours)
        normalized_exchanges = _normalize_symbol_spread_exchanges(exchanges, base_exchange)
        if len(normalized_exchanges) < 2:
            raise PairSpreadQueryError("至少需要两个支持的主流交易所才能画跨所价差")

        resolved_legs = {
            exchange: (legs_by_exchange or {}).get(
                exchange,
                PairSpreadLegQuery(exchange=exchange, symbol=symbol, market_type=market_type),
            )
            for exchange in normalized_exchanges
        }
        query_symbol = display_symbol or next(iter(resolved_legs.values())).symbol
        requested_base_exchange = base_exchange.strip().lower()
        warnings: list[str] = [interval_adjustment_warning] if interval_adjustment_warning else []
        failed_window_warnings: list[str] = []
        effective_base_exchange = requested_base_exchange
        raw_series_points: list[tuple[str, list[SymbolSpreadPoint]]] = []
        used_start = requested_start

        for window_hours in _query_window_hours(hours):
            window_start = end - timedelta(hours=window_hours)
            window_warnings: list[str] = []
            kline_results = await asyncio.gather(
                *(
                    self._fetch_klines_with_warning(
                        leg.exchange,
                        leg.symbol,
                        leg.market_type,
                        leg.dex,
                        window_start,
                        end,
                        interval_minutes,
                        window_warnings,
                    )
                    for leg in resolved_legs.values()
                )
            )
            klines_by_exchange = dict(zip(resolved_legs.keys(), kline_results, strict=True))
            candidate_base_exchange = (
                requested_base_exchange
                if klines_by_exchange.get(requested_base_exchange)
                else next((exchange for exchange in normalized_exchanges if klines_by_exchange.get(exchange)), None)
            )
            if candidate_base_exchange is None:
                _extend_unique(failed_window_warnings, window_warnings)
                continue

            base_klines = klines_by_exchange[candidate_base_exchange]
            candidate_series: list[tuple[str, list[SymbolSpreadPoint]]] = []
            for exchange in normalized_exchanges:
                if exchange == candidate_base_exchange:
                    continue
                exchange_klines = klines_by_exchange.get(exchange, [])
                if not exchange_klines:
                    continue
                points = build_symbol_spread_points(
                    base_klines,
                    exchange_klines,
                    base_price_multiplier=price_multipliers_by_exchange.get(candidate_base_exchange, 1.0),
                    exchange_price_multiplier=price_multipliers_by_exchange.get(exchange, 1.0),
                )
                if points:
                    candidate_series.append((exchange, points))
                else:
                    _append_unique(
                        window_warnings,
                        f"{exchange} 与基准 {candidate_base_exchange} 没有可对齐的K线。",
                    )

            if candidate_series:
                raw_series_points = candidate_series
                effective_base_exchange = candidate_base_exchange
                used_start = window_start
                if window_hours != hours:
                    _append_unique(
                        warnings,
                        f"请求{_duration_text(hours)}没有拿到可对齐K线，已自动改查最近{_duration_text(window_hours)}。",
                    )
                if effective_base_exchange != requested_base_exchange:
                    _append_unique(
                        warnings,
                        f"基准 {requested_base_exchange} 没有可用K线，已改用 {effective_base_exchange} 做基准。",
                    )
                _extend_unique(warnings, window_warnings)
                break
            _extend_unique(failed_window_warnings, window_warnings)

        if not raw_series_points:
            suffix = f": {_warnings_text(failed_window_warnings)}" if failed_window_warnings else ""
            raise PairSpreadQueryError(f"没有拿到可用于跨所对比的历史K线{suffix}")

        all_points = [point for _, points in raw_series_points for point in points]
        earliest_expected = used_start + timedelta(minutes=interval_minutes)
        if all_points and min(point.bucket_at for point in all_points) > earliest_expected:
            history_limit_warning = _hyperliquid_history_limit_warning(
                {
                    exchange
                    for exchange, leg in resolved_legs.items()
                    if leg.market_type == MarketType.FUTURE
                },
                hours=hours,
                interval_minutes=interval_minutes,
            )
            warnings.insert(
                0,
                history_limit_warning
                or (
                    f"请求{_duration_text(hours)}，最早可对齐K线为"
                    f"{_display_time(min(point.bucket_at for point in all_points))}，已按可获取数据展示。"
                ),
            )

        current_prices: list[SymbolExchangePriceSnapshot] = []
        current_by_exchange: dict[str, PairSpreadCurrentLeg] = {}
        if include_current:
            current_results = await asyncio.gather(
                *(
                    self._fetch_current_with_warning(leg, warnings)
                    for leg in resolved_legs.values()
                )
            )
            current_by_exchange = {
                exchange: leg
                for exchange, leg in zip(resolved_legs.keys(), current_results, strict=True)
                if leg is not None
            }
            current_by_exchange = {
                exchange: _scale_current_leg_by_factor(
                    leg,
                    price_multipliers_by_exchange.get(exchange, 1.0),
                ).model_copy(update={"symbol": query_symbol})
                for exchange, leg in current_by_exchange.items()
            }
            current_prices = [
                _symbol_current_price_snapshot(current_by_exchange[exchange])
                for exchange in normalized_exchanges
                if exchange in current_by_exchange
            ]

        current_base = current_by_exchange.get(effective_base_exchange)
        series = [
            _symbol_spread_series(
                exchange=exchange,
                symbol=query_symbol,
                market_type=market_type,
                points=points,
                current=(
                    _symbol_current_spread_point(current_base, current_by_exchange[exchange], observed_at)
                    if current_base is not None and exchange in current_by_exchange
                    else None
                ),
            )
            for exchange, points in raw_series_points
        ]

        result_exchanges = [effective_base_exchange, *[item.exchange for item in series]]
        result_points = [point for item in series for point in item.points]
        return SymbolSpreadQueryResult(
            symbol=query_symbol,
            market_type=market_type,
            base_exchange=effective_base_exchange,
            exchanges=result_exchanges,
            hours=hours,
            interval_minutes=interval_minutes,
            interval_seconds=interval_seconds,
            observed_at=observed_at,
            point_count=sum(item.point_count for item in series),
            first_seen_at=min((point.bucket_at for point in result_points), default=None),
            last_seen_at=max((point.bucket_at for point in result_points), default=None),
            current_prices=current_prices,
            series=series,
            warnings=list(dict.fromkeys(warnings)),
        )

    async def _query_symbol_spreads_realtime(
        self,
        symbol: str,
        *,
        market_type: MarketType,
        base_exchange: str,
        exchanges: list[str] | None,
        hours: int,
        interval_seconds: int,
        now: datetime | None = None,
        legs_by_exchange: dict[str, PairSpreadLegQuery] | None = None,
        price_multipliers_by_exchange: dict[str, float] | None = None,
        display_symbol: str | None = None,
    ) -> SymbolSpreadQueryResult:
        observed_at = now or utc_now()
        bucket_at = _floor_interval(observed_at, interval_seconds)
        normalized_exchanges = _normalize_symbol_spread_exchanges(exchanges, base_exchange)
        if len(normalized_exchanges) < 2:
            raise PairSpreadQueryError("至少需要两个支持的主流交易所才能画跨所价差")

        price_multipliers_by_exchange = price_multipliers_by_exchange or {}
        resolved_legs = {
            exchange: (legs_by_exchange or {}).get(
                exchange,
                PairSpreadLegQuery(exchange=exchange, symbol=symbol, market_type=market_type),
            )
            for exchange in normalized_exchanges
        }
        query_symbol = display_symbol or next(iter(resolved_legs.values())).symbol
        requested_base_exchange = base_exchange.strip().lower()
        warnings: list[str] = []
        current_results = await asyncio.gather(
            *(
                self._fetch_current_with_warning(leg, warnings)
                for leg in resolved_legs.values()
            )
        )
        current_by_exchange = {
            exchange: leg
            for exchange, leg in zip(resolved_legs.keys(), current_results, strict=True)
            if leg is not None
        }
        current_by_exchange = {
            exchange: _scale_current_leg_by_factor(
                leg,
                price_multipliers_by_exchange.get(exchange, 1.0),
            ).model_copy(update={"symbol": query_symbol})
            for exchange, leg in current_by_exchange.items()
        }
        if len(current_by_exchange) < 2:
            suffix = f": {_warnings_text(warnings)}" if warnings else ""
            raise PairSpreadQueryError(f"没有拿到足够的当前价格用于实时跨所采样{suffix}")

        effective_base_exchange = (
            requested_base_exchange
            if requested_base_exchange in current_by_exchange
            else next(exchange for exchange in normalized_exchanges if exchange in current_by_exchange)
        )
        if effective_base_exchange != requested_base_exchange:
            _append_unique(
                warnings,
                f"基准 {requested_base_exchange} 没有当前价格，已改用 {effective_base_exchange} 做基准。",
            )
        base_leg = current_by_exchange[effective_base_exchange]
        result_exchanges = [
            effective_base_exchange,
            *[
                exchange
                for exchange in normalized_exchanges
                if exchange != effective_base_exchange and exchange in current_by_exchange
            ],
        ]
        cache_key = _symbol_spread_cache_key(
            symbol=query_symbol,
            market_type=market_type,
            base_exchange=effective_base_exchange,
            exchanges=result_exchanges,
            legs_by_exchange=resolved_legs,
            price_multipliers_by_exchange=price_multipliers_by_exchange,
            interval_seconds=interval_seconds,
        )
        cached_by_exchange = _cached_realtime_series(
            _REALTIME_SYMBOL_SPREAD_CACHE, cache_key, {}, warnings,
        )
        observed_utc = _as_utc(observed_at)
        cutoff = observed_utc - timedelta(hours=hours)
        series: list[SymbolSpreadSeries] = []
        for exchange in result_exchanges:
            if exchange == effective_base_exchange:
                continue
            current_point = _symbol_current_spread_point(base_leg, current_by_exchange[exchange], bucket_at)
            cached_points = cached_by_exchange.setdefault(exchange, [])
            _append_symbol_spread_point(cached_points, current_point)
            points = [
                point
                for point in cached_points
                if cutoff <= point.bucket_at <= observed_utc
            ]
            series.append(
                _symbol_spread_series(
                    exchange=exchange,
                    symbol=query_symbol,
                    market_type=market_type,
                    points=points,
                    current=current_point,
                )
            )

        _REALTIME_SYMBOL_SPREAD_CACHE[cache_key] = cached_by_exchange
        if any(item.point_count <= 1 for item in series):
            _append_unique(
                warnings,
                f"{_interval_text(interval_seconds)}周期为实时采样，需要保持刷新一段时间后才会形成连续曲线。",
            )

        result_points = [point for item in series for point in item.points]
        return SymbolSpreadQueryResult(
            symbol=query_symbol,
            market_type=market_type,
            base_exchange=effective_base_exchange,
            exchanges=result_exchanges,
            hours=hours,
            interval_minutes=1,
            interval_seconds=interval_seconds,
            observed_at=observed_at,
            point_count=sum(item.point_count for item in series),
            first_seen_at=min((point.bucket_at for point in result_points), default=None),
            last_seen_at=max((point.bucket_at for point in result_points), default=None),
            current_prices=[
                _symbol_current_price_snapshot(current_by_exchange[exchange])
                for exchange in result_exchanges
            ],
            series=series,
            warnings=list(dict.fromkeys(warnings)),
        )

    async def _query_realtime(
        self,
        leg1: PairSpreadLegQuery,
        leg2: PairSpreadLegQuery,
        *,
        hours: int,
        interval_seconds: int,
        leg2_multiplier: float,
        now: datetime | None = None,
        include_series: bool = True,
    ) -> PairSpreadQueryResult:
        observed_at = now or utc_now()
        observed_utc = _as_utc(observed_at)
        warnings: list[str] = []
        current_leg1, current_leg2 = await asyncio.gather(
            self._fetch_current_with_warning(leg1, warnings),
            self._fetch_current_with_warning(leg2, warnings),
        )
        current = (
            self._build_current_snapshot(
                current_leg1,
                _scale_current_leg(current_leg2, leg2_multiplier),
                observed_at,
            )
            if current_leg1 is not None and current_leg2 is not None
            else None
        )
        if current is None:
            suffix = f": {_warnings_text(warnings)}" if warnings else ""
            raise PairSpreadQueryError(f"没有拿到可用于实时采样的当前价格{suffix}")

        bucket_at = _floor_interval(observed_utc, interval_seconds)
        cache_key = _realtime_cache_key(
            leg1,
            leg2,
            leg2_multiplier=leg2_multiplier,
            interval_seconds=interval_seconds,
        )
        # 秒级周期没有统一的跨交易所历史K线来源，使用实时盘口中间价形成本地采样序列。
        cached_points = _cached_realtime_series(
            _REALTIME_PAIR_SPREAD_CACHE, cache_key, [], warnings,
        )
        left_mid = _positive(current.leg1.mid_price)
        right_mid = _positive(current.leg2.mid_price)
        if left_mid is not None and right_mid is not None:
            midpoint_spread_abs = right_mid - left_mid
            _append_realtime_point(
                cached_points,
                PairSpreadPoint(
                    bucket_at=bucket_at,
                    leg1_close=left_mid,
                    leg2_close=right_mid,
                    spread_abs=midpoint_spread_abs,
                    spread_pct=_spread_pct(midpoint_spread_abs, left_mid, right_mid),
                ),
            )
        else:
            _append_unique(warnings, "盘口中间价不完整，本次快照未写入实时价差曲线。")
        _REALTIME_PAIR_SPREAD_CACHE[cache_key] = cached_points
        cutoff = observed_utc - timedelta(hours=hours)
        # Window bounds must not discard older or newer samples needed by other queries.
        points = [
            point
            for point in cached_points
            if cutoff <= point.bucket_at <= observed_utc
        ]

        realtime_funding = _realtime_funding_points_from_current(
            cache_key,
            current,
            observed_at=observed_at,
            interval_seconds=interval_seconds,
            hours=hours,
            warnings=warnings,
        )
        open_interest = _realtime_open_interest_points_from_current(
            cache_key,
            current,
            observed_at=observed_at,
            interval_seconds=interval_seconds,
            hours=hours,
            warnings=warnings,
        )
        open_interest_leg1_source = _open_interest_source_for_leg(current.leg1)
        open_interest_leg2_source = _open_interest_source_for_leg(current.leg2)

        if len(points) <= 1:
            _append_unique(
                warnings,
                f"{_interval_text(interval_seconds)}周期为实时采样，需要保持自动刷新一段时间后才会形成连续曲线。",
            )

        resolved_leg1, resolved_leg2 = await asyncio.gather(
            self._resolved_result_leg(leg1),
            self._resolved_result_leg(leg2),
        )
        return PairSpreadQueryResult(
            leg1=resolved_leg1,
            leg2=resolved_leg2,
            hours=hours,
            interval_minutes=1,
            interval_seconds=interval_seconds,
            leg2_multiplier=leg2_multiplier,
            observed_at=observed_at,
            point_count=len(points),
            **_realtime_window_completeness(
                points, observed_at=observed_at, hours=hours, interval_seconds=interval_seconds,
            ),
            first_seen_at=points[0].bucket_at if points else None,
            last_seen_at=points[-1].bucket_at if points else None,
            spread_abs=_stats([point.spread_abs for point in points]),
            spread_pct=_stats([point.spread_pct for point in points]),
            current=current,
            points=points if include_series else [],
            open_interest=open_interest if include_series else [],
            open_interest_source=_combine_open_interest_sources(
                open_interest_leg1_source,
                open_interest_leg2_source,
            ),
            open_interest_leg1_source=open_interest_leg1_source,
            open_interest_leg2_source=open_interest_leg2_source,
            funding_history=[],
            realtime_funding=realtime_funding if include_series else [],
            warnings=warnings,
        )

    async def _fetch_klines_with_warning(
        self,
        exchange: str,
        symbol: str,
        market_type: MarketType,
        dex: str | None,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        warnings: list[str],
    ) -> list[PairSpreadKlinePoint]:
        async def _raw_fetch(span_start: datetime, span_end: datetime) -> list[PairSpreadKlinePoint]:
            if exchange == "hyperliquid" and dex:
                return await self._fetch_hyperliquid_klines(
                    symbol,
                    span_start,
                    span_end,
                    interval_minutes,
                    dex=dex,
                )
            if market_type == MarketType.FUTURE:
                return await self._fetch_klines(exchange, symbol, span_start, span_end, interval_minutes)
            return await self._fetch_klines(
                exchange, symbol, span_start, span_end, interval_minutes, market_type
            )

        try:
            if self._can_use_shared_kline_cache():
                assert self._shared_cache is not None
                cache_key = (
                    exchange.strip().lower(),
                    market_type.value,
                    _hyperliquid_api_dex(dex) if exchange == "hyperliquid" else "",
                    symbol.strip().upper(),
                    interval_minutes,
                )
                return await self._shared_cache.fetch_klines_incremental(
                    cache_key,
                    start=start,
                    end=end,
                    interval_minutes=interval_minutes,
                    now_utc=utc_now(),
                    fetcher=_raw_fetch,
                )
            return await _raw_fetch(start, end)
        except Exception as exc:  # noqa: BLE001 - keep pair query error actionable.
            _append_unique(
                warnings,
                f"{exchange}:{dex + ':' if dex else ''}{_market_type_text(market_type)}:{symbol} 分钟K线失败: "
                f"{_market_data_error_text(exchange, exc)}",
            )
            return []

    async def _fetch_current_with_warning(
        self,
        leg: PairSpreadLegQuery,
        warnings: list[str],
    ) -> PairSpreadCurrentLeg | None:
        try:
            if leg.exchange == "hyperliquid" and leg.dex:
                return await self._fetch_hyperliquid_current(leg.symbol, dex=leg.dex)
            if leg.market_type == MarketType.FUTURE:
                return await self._fetch_current_leg(leg.exchange, leg.symbol)
            return await self._fetch_current_leg(leg.exchange, leg.symbol, leg.market_type)
        except Exception as exc:  # noqa: BLE001 - current snapshot should not block chart.
            _append_unique(
                warnings,
                f"{leg.exchange}:{leg.dex + ':' if leg.dex else ''}{_market_type_text(leg.market_type)}:{leg.symbol} 当前价格/资金失败: "
                f"{_exception_text(exc)}",
            )
            return None

    async def _fetch_funding_with_warning(
        self,
        leg: PairSpreadLegQuery,
        start: datetime,
        end: datetime,
        warnings: list[str],
    ) -> list[PairSpreadFundingPoint]:
        if leg.market_type == MarketType.SPOT:
            return []
        try:
            if leg.exchange == "hyperliquid" and leg.dex:
                return await self._fetch_hyperliquid_funding(leg.symbol, start, end, dex=leg.dex)
            return await self._fetch_funding_history(leg.exchange, leg.symbol, start, end)
        except Exception as exc:  # noqa: BLE001 - funding history is supplementary.
            _append_unique(
                warnings,
                f"{leg.exchange}:{leg.dex + ':' if leg.dex else ''}{leg.symbol} 历史资金费率失败: "
                f"{_exception_text(exc)}",
            )
            return exc.points if isinstance(exc, PartialFundingHistoryError) else []

    async def _query_open_interest(
        self,
        leg1: PairSpreadLegQuery,
        leg2: PairSpreadLegQuery,
        *,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        leg1_klines: list[PairSpreadKlinePoint],
        leg2_klines: list[PairSpreadKlinePoint],
        current: PairSpreadCurrentSnapshot | None,
        cache_key: str,
        observed_at: datetime,
        hours: int,
        interval_seconds: int,
        warnings: list[str],
    ) -> tuple[list[PairSpreadOpenInterestPoint], tuple[str, str, str]]:
        history_results = await asyncio.gather(
            self._fetch_open_interest_with_warning(
                leg1,
                start,
                end,
                interval_minutes,
                leg1_klines,
                warnings,
            ),
            self._fetch_open_interest_with_warning(
                leg2,
                start,
                end,
                interval_minutes,
                leg2_klines,
                warnings,
            ),
        )
        leg1_values, leg1_source = history_results[0]
        leg2_values, leg2_source = history_results[1]

        if leg1_source == OPEN_INTEREST_SOURCE_REALTIME and (
            current is None or current.leg1.open_interest_usdt is None
        ):
            leg1_source = OPEN_INTEREST_SOURCE_UNAVAILABLE
        if leg2_source == OPEN_INTEREST_SOURCE_REALTIME and (
            current is None or current.leg2.open_interest_usdt is None
        ):
            leg2_source = OPEN_INTEREST_SOURCE_UNAVAILABLE

        realtime_points: list[PairSpreadOpenInterestPoint] = []
        if OPEN_INTEREST_SOURCE_REALTIME in (leg1_source, leg2_source):
            realtime_points = _realtime_open_interest_points_from_current(
                cache_key,
                current,
                observed_at=observed_at,
                interval_seconds=interval_seconds,
                hours=hours,
                warnings=warnings,
            )

        if leg1_source == OPEN_INTEREST_SOURCE_REALTIME:
            leg1_values = {
                point.bucket_at: point.leg1_open_interest_usdt
                for point in realtime_points
                if point.leg1_open_interest_usdt is not None
            }
        if leg2_source == OPEN_INTEREST_SOURCE_REALTIME:
            leg2_values = {
                point.bucket_at: point.leg2_open_interest_usdt
                for point in realtime_points
                if point.leg2_open_interest_usdt is not None
            }

        points = build_pair_open_interest_points(
            leg1_values,
            leg2_values,
            leg1_source=leg1_source,
            leg2_source=leg2_source,
        )
        return points, (
            _combine_open_interest_sources(leg1_source, leg2_source),
            leg1_source,
            leg2_source,
        )

    async def _fetch_open_interest_with_warning(
        self,
        leg: PairSpreadLegQuery,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        price_klines: list[PairSpreadKlinePoint],
        warnings: list[str],
    ) -> tuple[dict[datetime, float], str]:
        if leg.market_type == MarketType.SPOT:
            return {}, OPEN_INTEREST_SOURCE_NOT_APPLICABLE
        if leg.exchange not in OPEN_INTEREST_HISTORY_EXCHANGES:
            return {}, OPEN_INTEREST_SOURCE_REALTIME
        if interval_minutes < OPEN_INTEREST_HISTORY_MIN_INTERVAL_MINUTES[leg.exchange]:
            return {}, OPEN_INTEREST_SOURCE_REALTIME
        try:
            values = await self._fetch_open_interest_history(
                leg.exchange,
                leg.symbol,
                start,
                end,
                interval_minutes,
                price_klines,
            )
        except Exception as exc:  # noqa: BLE001 - OI is supplementary to the price chart.
            _append_unique(
                warnings,
                f"{leg.exchange}:{leg.symbol} 历史OI失败，已降级为实时采样: {_exception_text(exc)}",
            )
            return {}, OPEN_INTEREST_SOURCE_REALTIME
        if not values:
            _append_unique(
                warnings,
                f"{leg.exchange}:{leg.symbol} 没有可用的历史OI，已降级为实时采样。",
            )
            return {}, OPEN_INTEREST_SOURCE_REALTIME
        return values, OPEN_INTEREST_SOURCE_HISTORY

    def _build_current_snapshot(
        self,
        leg1: PairSpreadCurrentLeg,
        leg2: PairSpreadCurrentLeg,
        observed_at: datetime,
    ) -> PairSpreadCurrentSnapshot:
        age_now = utc_now()
        leg1, leg2 = (
            leg.model_copy(update=quote_age_fields(
                leg.timestamp, leg.upstream_timestamp, now=age_now,
                time_source=leg.time_source,
            ))
            for leg in (leg1, leg2)
        )
        spread_abs = leg2.price - leg1.price
        open_spread_abs, open_spread_pct = _spread_values(
            leg1.ask_price,
            leg2.bid_price,
        )
        close_spread_abs, close_spread_pct = _spread_values(
            leg1.bid_price,
            leg2.ask_price,
        )
        mark_spread_abs, mark_spread_pct = _spread_values(leg1.mark_price, leg2.mark_price)
        return PairSpreadCurrentSnapshot(
            observed_at=observed_at,
            leg1=leg1,
            leg2=leg2,
            spread_abs=spread_abs,
            spread_pct=_spread_pct(spread_abs, leg1.price, leg2.price),
            open_spread_abs=open_spread_abs,
            open_spread_pct=open_spread_pct,
            close_spread_abs=close_spread_abs,
            close_spread_pct=close_spread_pct,
            mark_spread_abs=mark_spread_abs,
            mark_spread_pct=mark_spread_pct,
        )

    async def _fetch_klines(
        self,
        exchange: str,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        market_type: MarketType = MarketType.FUTURE,
    ) -> list[PairSpreadKlinePoint]:
        if market_type == MarketType.SPOT:
            spot_handlers: dict[str, Callable[[str, datetime, datetime, int], Awaitable[list[PairSpreadKlinePoint]]]] = {
                "binance": self._fetch_binance_spot_klines,
                "binance_alpha": self._fetch_binance_alpha_spot_klines,
                "okx": self._fetch_okx_spot_klines,
                "bybit": self._fetch_bybit_spot_klines,
                "gate": self._fetch_gate_spot_klines,
                "bitget": self._fetch_bitget_spot_klines,
                "lighter": lambda s, a, b, i: self._fetch_lighter_klines(
                    s, a, b, i, market_type=MarketType.SPOT, exchange="lighter"
                ),
                "rh-lighter": lambda s, a, b, i: self._fetch_lighter_klines(
                    s, a, b, i, market_type=MarketType.SPOT, exchange="rh-lighter"
                ),
            }
            handler = spot_handlers.get(exchange)
            if handler is None:
                raise RuntimeError(f"{exchange} 暂不支持现货价差查询")
            return await handler(symbol, start, end, interval_minutes)

        futures_handlers: dict[str, Callable[[str, datetime, datetime, int], Awaitable[list[PairSpreadKlinePoint]]]] = {
            "binance": lambda s, a, b, i: self._fetch_binance_like_klines(
                "https://fapi.binance.com",
                s,
                a,
                b,
                i,
            ),
            "aster": lambda s, a, b, i: self._fetch_binance_like_klines(
                "https://fapi.asterdex.com",
                s,
                a,
                b,
                i,
            ),
            "okx": self._fetch_okx_klines,
            "bybit": self._fetch_bybit_klines,
            "gate": self._fetch_gate_klines,
            "bitget": self._fetch_bitget_klines,
            "hyperliquid": self._fetch_hyperliquid_klines,
            "lighter": self._fetch_lighter_klines,
            "arcus": self._fetch_arcus_klines,
            "rh-lighter": lambda s, a, b, i: self._fetch_lighter_klines(
                s, a, b, i, exchange="rh-lighter"
            ),
        }
        return await futures_handlers[exchange](symbol, start, end, interval_minutes)

    async def _fetch_open_interest_history(
        self,
        exchange: str,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        price_klines: list[PairSpreadKlinePoint],
    ) -> dict[datetime, float]:
        if exchange == "binance":
            return await self._fetch_binance_open_interest_history(
                symbol,
                start,
                end,
                interval_minutes,
            )
        if exchange == "bybit":
            return await self._fetch_bybit_open_interest_history(
                symbol,
                start,
                end,
                interval_minutes,
                price_klines,
            )
        if exchange == "gate":
            return await self._fetch_gate_open_interest_history(
                symbol,
                start,
                end,
                interval_minutes,
            )
        raise RuntimeError(f"{exchange} 暂不支持历史OI回溯")

    async def _fetch_current_leg(
        self,
        exchange: str,
        symbol: str,
        market_type: MarketType = MarketType.FUTURE,
    ) -> PairSpreadCurrentLeg:
        if market_type == MarketType.SPOT:
            spot_handlers: dict[str, Callable[[str], Awaitable[PairSpreadCurrentLeg]]] = {
                "binance": self._fetch_binance_spot_current,
                "binance_alpha": self._fetch_binance_alpha_spot_current,
                "okx": self._fetch_okx_spot_current,
                "bybit": self._fetch_bybit_spot_current,
                "gate": self._fetch_gate_spot_current,
                "bitget": self._fetch_bitget_spot_current,
                "lighter": lambda s: self._fetch_lighter_current(
                    s, market_type=MarketType.SPOT, exchange="lighter"
                ),
                "rh-lighter": lambda s: self._fetch_lighter_current(
                    s, market_type=MarketType.SPOT, exchange="rh-lighter"
                ),
            }
            handler = spot_handlers.get(exchange)
            if handler is None:
                raise RuntimeError(f"{exchange} 暂不支持现货当前价格查询")
            return await handler(symbol)

        futures_handlers: dict[str, Callable[[str], Awaitable[PairSpreadCurrentLeg]]] = {
            "binance": lambda s: self._fetch_binance_like_current("https://fapi.binance.com", "binance", s),
            "aster": lambda s: self._fetch_binance_like_current("https://fapi.asterdex.com", "aster", s),
            "okx": self._fetch_okx_current,
            "bybit": self._fetch_bybit_current,
            "gate": self._fetch_gate_current,
            "bitget": self._fetch_bitget_current,
            "hyperliquid": self._fetch_hyperliquid_current,
            "lighter": self._fetch_lighter_current,
            "arcus": self._fetch_arcus_current,
            "rh-lighter": lambda s: self._fetch_lighter_current(
                s, exchange="rh-lighter"
            ),
        }
        return await futures_handlers[exchange](symbol)

    async def _fetch_funding_history(
        self,
        exchange: str,
        symbol: str,
        start: datetime,
        end: datetime,
    ) -> list[PairSpreadFundingPoint]:
        handlers: dict[str, Callable[[str, datetime, datetime], Awaitable[list[PairSpreadFundingPoint]]]] = {
            "binance": lambda s, a, b: self._fetch_binance_like_funding(
                "https://fapi.binance.com",
                "binance",
                s,
                a,
                b,
            ),
            "aster": lambda s, a, b: self._fetch_binance_like_funding(
                "https://fapi.asterdex.com",
                "aster",
                s,
                a,
                b,
            ),
            "okx": self._fetch_okx_funding,
            "bybit": self._fetch_bybit_funding,
            "gate": self._fetch_gate_funding,
            "bitget": self._fetch_bitget_funding,
            "hyperliquid": self._fetch_hyperliquid_funding,
            "lighter": self._fetch_lighter_funding,
            "arcus": self._fetch_arcus_funding,
            "rh-lighter": lambda s, a, b: self._fetch_lighter_funding(
                s, a, b, exchange="rh-lighter"
            ),
        }
        return await handlers[exchange](symbol, start, end)

    @staticmethod
    def _rate_limit_retry_delay(exc: BaseException) -> float | None:
        """HTTP 429 时仅在 Retry-After 明确且 <= 2s 时允许单次重试，否则返回 None 立即放弃。"""
        if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code != 429:
            return 0.15
        raw = exc.response.headers.get("Retry-After")
        if raw is None:
            return None
        try:
            delay = float(raw.strip())
        except ValueError:
            return None
        if 0.0 < delay <= 2.0:
            return delay
        return None

    @staticmethod
    def _is_rate_limit_exception(exc: BaseException) -> bool:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
            return True
        text = str(exc)
        return "HTTP 429" in text or "429 Too Many Requests" in text

    async def _get_json(self, url: str) -> Any:
        endpoint = urlsplit(url)
        if endpoint.hostname == "www.okx.com" and endpoint.path in {
            "/api/v5/market/history-candles",
            "/api/v5/market/candles",
        }:
            return await get_okx_history_json(self.client, url)
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = await self.client.get(url)
                response.raise_for_status()
                return response.json()
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                last_error = exc
                if attempt == 0:
                    delay = self._rate_limit_retry_delay(exc)
                    if delay is None:
                        break
                    await asyncio.sleep(delay)
        raise RuntimeError(f"GET {_endpoint_label(url)}失败: {_exception_text(last_error)}")

    async def _get_json_optional(self, url: str) -> Any:
        try:
            return await self._get_json(url)
        except Exception:  # noqa: BLE001 - supplemental volume must not block price data.
            return {}

    async def _post_json(self, url: str, body: dict[str, Any]) -> Any:
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = await self.client.post(url, json=body)
                response.raise_for_status()
                return response.json()
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                last_error = exc
                if attempt == 0:
                    delay = self._rate_limit_retry_delay(exc)
                    if delay is None:
                        break
                    await asyncio.sleep(delay)
        raise RuntimeError(f"POST {_endpoint_label(url)}失败: {_exception_text(last_error)}")

    async def _get_binance_alpha_payload(self, url: str) -> Any:
        payload = await self._get_json(url)
        if not isinstance(payload, dict) or payload.get("success") is False:
            raise RuntimeError(_binance_alpha_error(payload))
        return payload.get("data")

    async def _fetch_binance_open_interest_history(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> dict[datetime, float]:
        raw = _compact_symbol(symbol)
        start_ms = _to_ms(start)
        end_ms = _to_ms(end)
        interval_ms = _interval_ms(interval_minutes)
        cursor = start_ms
        values: dict[datetime, float] = {}
        while cursor <= end_ms:
            chunk_end = min(end_ms, cursor + (BINANCE_OPEN_INTEREST_LIMIT - 1) * interval_ms)
            payload = await self._get_json(
                "https://fapi.binance.com/futures/data/openInterestHist"
                f"?symbol={raw}&period={_binance_interval(interval_minutes)}"
                f"&startTime={cursor}&endTime={chunk_end}&limit={BINANCE_OPEN_INTEREST_LIMIT}"
            )
            rows = payload if isinstance(payload, list) else []
            parsed_rows: list[tuple[datetime, float]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                bucket_at = parse_datetime_ms(row.get("timestamp"))
                value = _nonnegative(parse_float(row.get("sumOpenInterestValue")))
                if bucket_at is None or value is None:
                    continue
                bucket_at = _floor_interval(bucket_at, interval_minutes * 60)
                if start <= bucket_at <= end:
                    values[bucket_at] = value
                parsed_rows.append((bucket_at, value))
            if not parsed_rows:
                break
            latest_bucket = max(bucket_at for bucket_at, _ in parsed_rows)
            if latest_bucket >= end or len(rows) < BINANCE_OPEN_INTEREST_LIMIT:
                break
            next_cursor = _to_ms(latest_bucket) + interval_ms
            if next_cursor <= cursor:
                break
            cursor = next_cursor
        return dict(sorted(values.items()))

    async def _fetch_bybit_open_interest_history(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        price_klines: list[PairSpreadKlinePoint],
    ) -> dict[datetime, float]:
        raw = _compact_symbol(symbol)
        start_ms = _to_ms(start)
        end_ms = _to_ms(end)
        price_by_bucket = {point.bucket_at: point.close for point in price_klines}
        values: dict[datetime, float] = {}
        api_cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            cursor_query = f"&cursor={api_cursor}" if api_cursor else ""
            payload = await self._get_json(
                "https://api.bybit.com/v5/market/open-interest"
                f"?category=linear&symbol={raw}"
                f"&intervalTime={_bybit_open_interest_interval(interval_minutes)}"
                f"&startTime={start_ms}&endTime={end_ms}&limit={BYBIT_OPEN_INTEREST_LIMIT}{cursor_query}"
            )
            rows = payload.get("result", {}).get("list", []) if isinstance(payload, dict) else []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                bucket_at = parse_datetime_ms(row.get("timestamp"))
                size = _nonnegative(parse_float(row.get("openInterest")))
                if bucket_at is None or size is None:
                    continue
                bucket_at = _floor_interval(bucket_at, interval_minutes * 60)
                close = _positive(price_by_bucket.get(bucket_at))
                if start <= bucket_at <= end and close is not None:
                    values[bucket_at] = size * close
            next_cursor = (
                payload.get("result", {}).get("nextPageCursor")
                if isinstance(payload, dict)
                else None
            )
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            api_cursor = next_cursor
        return dict(sorted(values.items()))

    async def _fetch_gate_open_interest_history(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> dict[datetime, float]:
        contract = _gate_contract(symbol)
        interval_seconds = interval_minutes * 60
        cursor = int(start.timestamp())
        end_seconds = int(end.timestamp())
        values: dict[datetime, float] = {}
        while cursor <= end_seconds:
            payload = await self._get_json(
                "https://api.gateio.ws/api/v4/futures/usdt/contract_stats"
                f"?contract={contract}&interval={_gate_interval(interval_minutes)}"
                f"&from={cursor}&limit={GATE_OPEN_INTEREST_LIMIT}"
            )
            rows = payload if isinstance(payload, list) else []
            parsed_times: list[datetime] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                bucket_at = parse_datetime_seconds(row.get("time"))
                value = _nonnegative(parse_float(row.get("open_interest_usd")))
                if bucket_at is None or value is None:
                    continue
                bucket_at = _floor_interval(bucket_at, interval_seconds)
                parsed_times.append(bucket_at)
                if start <= bucket_at <= end:
                    values[bucket_at] = value
            if not parsed_times:
                break
            latest_bucket = max(parsed_times)
            if latest_bucket >= end or len(rows) < GATE_OPEN_INTEREST_LIMIT:
                break
            next_cursor = int(latest_bucket.timestamp()) + interval_seconds
            if next_cursor <= cursor:
                break
            cursor = next_cursor
        return dict(sorted(values.items()))

    async def _gather_kline_chunks(
        self,
        chunks: list[tuple[int, int]],
        fetch_chunk: Callable[[int, int], Awaitable[list[PairSpreadKlinePoint]]],
        *,
        chunk_to_range: Callable[[int, int], tuple[datetime, datetime]] | None = None,
    ) -> list[PairSpreadKlinePoint]:
        if not chunks:
            return []
        if len(chunks) == 1:
            points = _dedupe_sorted(await fetch_chunk(*chunks[0]))
            if chunk_to_range is not None and points:
                c_start, c_end = chunk_to_range(*chunks[0])
                _report_partial_klines(points, c_start, c_end)
            return points
        semaphore = asyncio.Semaphore(KLINE_CHUNK_CONCURRENCY)

        async def _run(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            async with semaphore:
                points = await fetch_chunk(chunk_start, chunk_end)
                if chunk_to_range is not None and points:
                    c_start, c_end = chunk_to_range(chunk_start, chunk_end)
                    _report_partial_klines(points, c_start, c_end)
                return points

        nested = await asyncio.gather(
            *(_run(a, b) for a, b in chunks),
            return_exceptions=True,
        )
        first_error: BaseException | None = None
        collected: list[PairSpreadKlinePoint] = []
        succeeded_indices: list[int] = []
        for idx, item in enumerate(nested):
            if isinstance(item, BaseException):
                if isinstance(item, asyncio.CancelledError):
                    raise item
                if first_error is None:
                    first_error = item
            else:
                collected.extend(item)
                if item:
                    succeeded_indices.append(idx)
        if first_error is not None:
            merged = _dedupe_sorted(collected)
            if merged and chunk_to_range is not None and succeeded_indices:
                # 取最新一段连续成功的切片区间作为 covered_start..covered_end，避免谎报空洞已覆盖。
                succeeded_set = set(succeeded_indices)
                end_idx = succeeded_indices[-1]
                start_idx = end_idx
                while start_idx - 1 in succeeded_set:
                    start_idx -= 1
                covered_start, _ = chunk_to_range(*chunks[start_idx])
                _, covered_end = chunk_to_range(*chunks[end_idx])
                raise PartialKlineHistoryError(
                    str(first_error) or type(first_error).__name__,
                    merged,
                    covered_start,
                    covered_end,
                ) from first_error
            raise first_error
        return _dedupe_sorted(collected)

    @staticmethod
    def _build_ms_chunks(start_ms: int, end_ms: int, span_ms: int) -> list[tuple[int, int]]:
        if start_ms > end_ms:
            return []
        chunks: list[tuple[int, int]] = []
        cursor = start_ms
        while cursor <= end_ms:
            chunk_end = min(end_ms, cursor + span_ms - 1)
            chunks.append((cursor, chunk_end))
            cursor = chunk_end + 1
        return chunks

    async def _fetch_binance_like_klines(
        self,
        base_url: str,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        raw = _compact_symbol(symbol)
        start_ms = _to_ms(start)
        end_ms = _to_ms(end)
        interval_ms = _interval_ms(interval_minutes)
        interval_label = _binance_interval(interval_minutes)
        chunks = self._build_ms_chunks(start_ms, end_ms, 1500 * interval_ms)

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            sub_cursor = chunk_start
            chunk_points: list[PairSpreadKlinePoint] = []
            while sub_cursor <= chunk_end:
                url = (
                    f"{base_url}/fapi/v1/klines?symbol={raw}&interval={interval_label}"
                    f"&startTime={sub_cursor}&endTime={chunk_end}&limit=1500"
                )
                rows = await self._get_json(url)
                parsed = [_parse_array_kline(row, 0, 4, 7, 5) for row in rows if isinstance(row, list)]
                parsed = [point for point in parsed if point is not None]
                if not parsed:
                    break
                chunk_points.extend(point for point in parsed if start <= point.bucket_at <= end)
                if not isinstance(rows, list) or len(rows) < 1500:
                    break
                next_cursor = max(_to_ms(point.bucket_at) for point in parsed) + interval_ms
                if next_cursor <= sub_cursor:
                    break
                sub_cursor = next_cursor
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                datetime.fromtimestamp(a / 1000, UTC),
                datetime.fromtimestamp((b + 1) / 1000, UTC),
            ),
        )

    async def _fetch_binance_spot_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        raw = _compact_symbol(symbol)
        start_ms = _to_ms(start)
        end_ms = _to_ms(end)
        interval_ms = _interval_ms(interval_minutes)
        interval_label = _binance_interval(interval_minutes)
        chunks = self._build_ms_chunks(start_ms, end_ms, 1000 * interval_ms)

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            sub_cursor = chunk_start
            chunk_points: list[PairSpreadKlinePoint] = []
            while sub_cursor <= chunk_end:
                url = (
                    "https://api.binance.com/api/v3/klines"
                    f"?symbol={raw}&interval={interval_label}"
                    f"&startTime={sub_cursor}&endTime={chunk_end}&limit=1000"
                )
                rows = await self._get_json(url)
                parsed = [_parse_array_kline(row, 0, 4, 7, 5) for row in rows if isinstance(row, list)]
                parsed = [point for point in parsed if point is not None]
                if not parsed:
                    break
                chunk_points.extend(point for point in parsed if start <= point.bucket_at <= end)
                if not isinstance(rows, list) or len(rows) < 1000:
                    break
                next_cursor = max(_to_ms(point.bucket_at) for point in parsed) + interval_ms
                if next_cursor <= sub_cursor:
                    break
                sub_cursor = next_cursor
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                datetime.fromtimestamp(a / 1000, UTC),
                datetime.fromtimestamp((b + 1) / 1000, UTC),
            ),
        )

    async def _fetch_binance_alpha_spot_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        raw = normalize_binance_alpha_symbol(symbol)
        start_ms = _to_ms(start)
        end_ms = _to_ms(end)
        interval_ms = _interval_ms(interval_minutes)
        cursor = start_ms
        points: list[PairSpreadKlinePoint] = []
        while cursor < end_ms:
            chunk_end = min(end_ms, cursor + 1000 * interval_ms - 1)
            url = (
                f"{BINANCE_ALPHA_KLINES_URL}?symbol={raw}&interval={_binance_interval(interval_minutes)}"
                f"&startTime={cursor}&endTime={chunk_end}&limit=1000"
            )
            try:
                rows = await self._get_binance_alpha_payload(url)
            except RuntimeError as exc:
                if _is_start_after_end_error(exc):
                    break
                raise
            parsed = [_parse_array_kline(row, 0, 4, 7, 5) for row in rows if isinstance(row, list)]
            parsed = [point for point in parsed if point is not None]
            if not parsed:
                cursor = chunk_end + 1
                continue
            points.extend(point for point in parsed if start <= point.bucket_at <= end)
            next_cursor = max(_to_ms(point.bucket_at) for point in parsed) + interval_ms
            if next_cursor <= cursor:
                break
            cursor = next_cursor
        return _dedupe_sorted(points)

    async def _fetch_okx_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        inst_id = _okx_inst_id(symbol)
        points = await self._fetch_okx_klines_backward(inst_id, start, end, interval_minutes)
        if points:
            return points
        return await self._fetch_okx_klines_forward(inst_id, start, end, interval_minutes)

    async def _fetch_okx_spot_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        inst_id = _okx_spot_inst_id(symbol)
        points = await self._fetch_okx_klines_backward(inst_id, start, end, interval_minutes)
        if points:
            return points
        return await self._fetch_okx_klines_forward(inst_id, start, end, interval_minutes)

    async def _fetch_okx_klines_backward(
        self,
        inst_id: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        start_ms = _to_ms(start)
        end_ms = _to_ms(end)
        cursor = end_ms
        now_utc = utc_now()
        # 近 24h 的 1m K 线优先走限速更宽的 /api/v5/market/candles（单页 300 根）；
        # 超出保留边界或历史更远窗口自动回落至 /api/v5/market/history-candles。
        using_recent = (
            interval_minutes == 1
            and (now_utc - start) <= timedelta(hours=25)
            and end >= now_utc - timedelta(hours=24)
        )
        switched_to_history = False
        points: list[PairSpreadKlinePoint] = []
        while cursor > start_ms:
            prev_cursor = cursor
            endpoint_path = (
                "/api/v5/market/candles" if using_recent else "/api/v5/market/history-candles"
            )
            url = (
                f"https://www.okx.com{endpoint_path}"
                f"?instId={inst_id}&bar={_okx_interval(interval_minutes)}"
                f"&after={cursor}&limit={OKX_HISTORY_CANDLES_LIMIT}"
            )
            try:
                rows = (await self._get_json(url)).get("data", [])
            except RuntimeError as exc:
                if points:
                    raise PartialKlineHistoryError(
                        str(exc), _dedupe_sorted(points), min(p.bucket_at for p in points),
                        end + timedelta(milliseconds=1),
                    ) from exc
                raise
            parsed = [_parse_array_kline(row, 0, 4, 7, 6) for row in rows if isinstance(row, list)]
            parsed = [point for point in parsed if point is not None]
            if not parsed:
                if using_recent and not switched_to_history:
                    using_recent = False
                    switched_to_history = True
                    continue
                break
            page_points = [point for point in parsed if start <= point.bucket_at <= end]
            points.extend(page_points)
            oldest = min(_to_ms(point.bucket_at) for point in parsed)
            if page_points:
                page_upper = (
                    end + timedelta(milliseconds=1)
                    if prev_cursor == end_ms
                    else datetime.fromtimestamp(prev_cursor / 1000, UTC)
                )
                page_lower = max(start, min(p.bucket_at for p in page_points))
                _report_partial_klines(page_points, page_lower, page_upper)
            if oldest >= cursor:
                break
            cursor = oldest
            if using_recent and not switched_to_history and len(rows) < OKX_HISTORY_CANDLES_LIMIT and cursor > start_ms:
                using_recent = False
                switched_to_history = True
        return _dedupe_sorted(points)

    async def _fetch_okx_klines_forward(
        self,
        inst_id: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        end_ms = _to_ms(end)
        cursor = _to_ms(start)
        interval_ms = _interval_ms(interval_minutes)
        points: list[PairSpreadKlinePoint] = []
        while cursor < end_ms:
            url = (
                "https://www.okx.com/api/v5/market/history-candles"
                f"?instId={inst_id}&bar={_okx_interval(interval_minutes)}"
                f"&before={cursor}&limit={OKX_HISTORY_CANDLES_LIMIT}"
            )
            try:
                rows = (await self._get_json(url)).get("data", [])
            except RuntimeError as exc:
                if points:
                    raise PartialKlineHistoryError(
                        str(exc), _dedupe_sorted(points), start,
                        min(end + timedelta(milliseconds=1),
                            max(p.bucket_at for p in points) + timedelta(minutes=interval_minutes)),
                    ) from exc
                raise
            parsed = [_parse_array_kline(row, 0, 4, 7, 6) for row in rows if isinstance(row, list)]
            parsed = [point for point in parsed if point is not None]
            if not parsed:
                break
            points.extend(point for point in parsed if start <= point.bucket_at <= end)
            newest = max(_to_ms(point.bucket_at) for point in parsed)
            if newest <= cursor:
                break
            cursor = newest + interval_ms
        return _dedupe_sorted(points)

    async def _fetch_bybit_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        raw = _compact_symbol(symbol)
        end_ms = _to_ms(end)
        interval_ms = _interval_ms(interval_minutes)
        interval_label = _bybit_interval(interval_minutes)
        chunks = self._build_ms_chunks(_to_ms(start), end_ms, 1000 * interval_ms)

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            sub_cursor = chunk_start
            chunk_points: list[PairSpreadKlinePoint] = []
            while sub_cursor <= chunk_end:
                url = (
                    "https://api.bybit.com/v5/market/kline"
                    f"?category=linear&symbol={raw}&interval={interval_label}&start={sub_cursor}&end={chunk_end}&limit=1000"
                )
                rows = (await self._get_json(url)).get("result", {}).get("list", [])
                parsed = [_parse_array_kline(row, 0, 4, 6, 5) for row in rows if isinstance(row, list)]
                parsed = [point for point in parsed if point is not None]
                if not parsed:
                    break
                chunk_points.extend(point for point in parsed if start <= point.bucket_at <= end)
                if not isinstance(rows, list) or len(rows) < 1000:
                    break
                next_cursor = max(_to_ms(point.bucket_at) for point in parsed) + interval_ms
                if next_cursor <= sub_cursor:
                    break
                sub_cursor = next_cursor
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                datetime.fromtimestamp(a / 1000, UTC),
                datetime.fromtimestamp((b + 1) / 1000, UTC),
            ),
        )

    async def _fetch_bybit_spot_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        raw = _compact_symbol(symbol)
        end_ms = _to_ms(end)
        interval_ms = _interval_ms(interval_minutes)
        interval_label = _bybit_interval(interval_minutes)
        chunks = self._build_ms_chunks(_to_ms(start), end_ms, 1000 * interval_ms)

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            sub_cursor = chunk_start
            chunk_points: list[PairSpreadKlinePoint] = []
            while sub_cursor <= chunk_end:
                url = (
                    "https://api.bybit.com/v5/market/kline"
                    f"?category=spot&symbol={raw}&interval={interval_label}&start={sub_cursor}&end={chunk_end}&limit=1000"
                )
                rows = (await self._get_json(url)).get("result", {}).get("list", [])
                parsed = [_parse_array_kline(row, 0, 4, 6, 5) for row in rows if isinstance(row, list)]
                parsed = [point for point in parsed if point is not None]
                if not parsed:
                    break
                chunk_points.extend(point for point in parsed if start <= point.bucket_at <= end)
                if not isinstance(rows, list) or len(rows) < 1000:
                    break
                next_cursor = max(_to_ms(point.bucket_at) for point in parsed) + interval_ms
                if next_cursor <= sub_cursor:
                    break
                sub_cursor = next_cursor
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                datetime.fromtimestamp(a / 1000, UTC),
                datetime.fromtimestamp((b + 1) / 1000, UTC),
            ),
        )

    async def _fetch_gate_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        contract = _gate_contract(symbol)
        end_sec = int(end.timestamp())
        interval_seconds = interval_minutes * 60
        interval_label = _gate_interval(interval_minutes)
        chunks: list[tuple[int, int]] = []
        cursor = int(start.timestamp())
        while cursor <= end_sec:
            chunk_end = min(end_sec, cursor + 1800 * interval_seconds)
            chunks.append((cursor, chunk_end))
            cursor = chunk_end + interval_seconds

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            sub_cursor = chunk_start
            chunk_points: list[PairSpreadKlinePoint] = []
            while sub_cursor <= chunk_end:
                url = (
                    "https://api.gateio.ws/api/v4/futures/usdt/candlesticks"
                    f"?contract={contract}&interval={interval_label}&from={sub_cursor}&to={chunk_end}"
                )
                rows = await self._get_json(url)
                parsed = [_parse_gate_kline(row) for row in rows if isinstance(row, (dict, list))]
                parsed = [point for point in parsed if point is not None]
                if not parsed:
                    break
                chunk_points.extend(point for point in parsed if start <= point.bucket_at <= end)
                if not isinstance(rows, list) or len(rows) < 1800:
                    break
                next_cursor = max(int(point.bucket_at.timestamp()) for point in parsed) + interval_seconds
                if next_cursor <= sub_cursor:
                    break
                sub_cursor = next_cursor
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                max(start, datetime.fromtimestamp(a, UTC)),
                min(end + timedelta(milliseconds=1), datetime.fromtimestamp(b + interval_seconds, UTC)),
            ),
        )

    async def _fetch_gate_spot_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        pair = _gate_contract(symbol)
        end_sec = int(end.timestamp())
        interval_seconds = interval_minutes * 60
        interval_label = _gate_interval(interval_minutes)
        chunks: list[tuple[int, int]] = []
        cursor = int(start.timestamp())
        while cursor <= end_sec:
            chunk_end = min(end_sec, cursor + 999 * interval_seconds)
            chunks.append((cursor, chunk_end))
            cursor = chunk_end + interval_seconds

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            sub_cursor = chunk_start
            chunk_points: list[PairSpreadKlinePoint] = []
            while sub_cursor <= chunk_end:
                url = (
                    "https://api.gateio.ws/api/v4/spot/candlesticks"
                    f"?currency_pair={pair}&interval={interval_label}&from={sub_cursor}&to={chunk_end}"
                )
                rows = await self._get_json(url)
                parsed = [_parse_gate_spot_kline(row) for row in rows if isinstance(row, (dict, list))]
                parsed = [point for point in parsed if point is not None]
                if not parsed:
                    break
                chunk_points.extend(point for point in parsed if start <= point.bucket_at <= end)
                if not isinstance(rows, list) or len(rows) < 1000:
                    break
                next_cursor = max(int(point.bucket_at.timestamp()) for point in parsed) + interval_seconds
                if next_cursor <= sub_cursor:
                    break
                sub_cursor = next_cursor
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                max(start, datetime.fromtimestamp(a, UTC)),
                min(end + timedelta(milliseconds=1), datetime.fromtimestamp(b + interval_seconds, UTC)),
            ),
        )

    async def _fetch_bitget_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        raw = _compact_symbol(symbol)
        end_ms = _to_ms(end)
        interval_ms = _interval_ms(interval_minutes)
        granularity = _bitget_future_interval(interval_minutes)
        chunks = self._build_ms_chunks(_to_ms(start), end_ms, 1000 * interval_ms)

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            sub_cursor = chunk_start
            chunk_points: list[PairSpreadKlinePoint] = []
            while sub_cursor <= chunk_end:
                url = (
                    "https://api.bitget.com/api/v2/mix/market/candles"
                    f"?symbol={raw}&productType=USDT-FUTURES&granularity={granularity}"
                    f"&startTime={sub_cursor}&endTime={chunk_end}&limit=1000"
                )
                rows = (await self._get_json(url)).get("data", [])
                parsed = [_parse_array_kline(row, 0, 4, 6, 5) for row in rows if isinstance(row, list)]
                parsed = [point for point in parsed if point is not None]
                if not parsed:
                    break
                chunk_points.extend(point for point in parsed if start <= point.bucket_at <= end)
                if not isinstance(rows, list) or len(rows) < 1000:
                    break
                next_cursor = max(_to_ms(point.bucket_at) for point in parsed) + interval_ms
                if next_cursor <= sub_cursor:
                    break
                sub_cursor = next_cursor
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                datetime.fromtimestamp(a / 1000, UTC),
                datetime.fromtimestamp((b + 1) / 1000, UTC),
            ),
        )

    async def _fetch_bitget_spot_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        raw = _compact_symbol(symbol)
        end_ms = _to_ms(end)
        interval_ms = _interval_ms(interval_minutes)
        granularity = _bitget_spot_interval(interval_minutes)
        chunks = self._build_ms_chunks(_to_ms(start), end_ms, 1000 * interval_ms)

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            sub_cursor = chunk_start
            chunk_points: list[PairSpreadKlinePoint] = []
            while sub_cursor <= chunk_end:
                url = (
                    "https://api.bitget.com/api/v2/spot/market/candles"
                    f"?symbol={raw}&granularity={granularity}"
                    f"&startTime={sub_cursor}&endTime={chunk_end}&limit=1000"
                )
                rows = (await self._get_json(url)).get("data", [])
                parsed = [_parse_array_kline(row, 0, 4, 6, 5) for row in rows if isinstance(row, list)]
                parsed = [point for point in parsed if point is not None]
                if not parsed:
                    break
                chunk_points.extend(point for point in parsed if start <= point.bucket_at <= end)
                if not isinstance(rows, list) or len(rows) < 1000:
                    break
                next_cursor = max(_to_ms(point.bucket_at) for point in parsed) + interval_ms
                if next_cursor <= sub_cursor:
                    break
                sub_cursor = next_cursor
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                datetime.fromtimestamp(a / 1000, UTC),
                datetime.fromtimestamp((b + 1) / 1000, UTC),
            ),
        )

    async def _arcus_market(self, symbol: str) -> dict[str, Any]:
        async with self._arcus_markets_lock:
            now = utc_now()
            if not self._arcus_markets or now - self._arcus_markets[0] >= timedelta(seconds=15):
                rows = arcus_market_rows(await self._get_json(f"{ARCUS_URL}/markets"))
                self._arcus_markets = now, rows
            for row in self._arcus_markets[1]:
                canonical, _ = arcus_market_symbol(row)
                if symbol.upper() in {canonical, row["marketDisplayName"].upper()}:
                    return row
        raise RuntimeError(f"arcus perpetual symbol not found: {symbol}")

    async def _fetch_arcus_klines(
        self, symbol: str, start: datetime, end: datetime, interval_minutes: int,
    ) -> list[PairSpreadKlinePoint]:
        market = await self._arcus_market(symbol)
        resolution = {1: "1m", 5: "5m", 15: "15m", 60: "1h", 240: "4h", 1440: "1d"}.get(
            interval_minutes,
        )
        if resolution is None:
            raise RuntimeError(f"Arcus does not support {interval_minutes} minute candles")
        raw_symbol = market["marketDisplayName"]
        interval_us = interval_minutes * 60 * 1_000_000
        cursor = int(start.timestamp() * 1_000_000)
        end_us = int(end.timestamp() * 1_000_000) + 1
        points: list[PairSpreadKlinePoint] = []
        while cursor < end_us:
            chunk_end = min(end_us, cursor + 1500 * interval_us)
            payload = await self._get_json(
                f"{ARCUS_URL}/candles?market={quote(raw_symbol, safe='')}"
                f"&timeframe={resolution}&from={cursor}&to={chunk_end}"
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("candles"), list):
                raise RuntimeError("invalid Arcus candles response")
            for row in payload["candles"]:
                if not isinstance(row, dict) or row.get("marketDisplayName") != raw_symbol:
                    continue
                bucket_at = arcus_timestamp(row.get("openTime"))
                close = arcus_float(row.get("close"))
                volume = arcus_float(row.get("notionalVolume"))
                if bucket_at is not None and start <= bucket_at <= end and close is not None and close > 0:
                    points.append(PairSpreadKlinePoint(
                        bucket_at=bucket_at, close=close,
                        volume_usdt=volume if volume is not None and volume >= 0 else None,
                    ))
            cursor = chunk_end
        return _dedupe_sorted(points)

    async def _fetch_arcus_current(self, symbol: str) -> PairSpreadCurrentLeg:
        market = await self._arcus_market(symbol)
        raw_symbol = market["marketDisplayName"]
        book = await self._get_json(f"{ARCUS_URL}/bbo/{quote(raw_symbol, safe='')}")
        prices = arcus_bbo_prices(book)
        if prices is None:
            raise RuntimeError(f"no usable Arcus order book for {raw_symbol}")
        bid, ask, _, _ = prices
        canonical, _ = arcus_market_symbol(market)
        funding = arcus_float(market.get("fundingRate"))
        next_funding = arcus_float(market.get("nextFundingRate"))
        mark = arcus_float(market.get("markPrice"))
        open_interest = arcus_float(market.get("openInterest"))
        return _current_leg(
            exchange="arcus", symbol=canonical, raw_symbol=raw_symbol,
            bid_price=bid, ask_price=ask, mid_price=(bid + ask) / 2,
            mark_price=mark, index_price=arcus_float(market.get("oraclePrice")),
            last_price=arcus_float(market.get("lastTradePrice")),
            funding_rate_pct=funding * 100 if funding is not None else None,
            funding_next_rate_pct=next_funding * 100 if next_funding is not None else None,
            funding_next_time=arcus_timestamp(market.get("nextFundingAt"), microseconds=False),
            funding_interval_hours=1, contract_size_multiplier=1,
            volume_24h_usdt=arcus_float(market.get("volume24hNotional")),
            open_interest_contracts=open_interest,
            open_interest_usdt=open_interest * mark if open_interest is not None and mark else None,
            data_source="Arcus public markets + REST bbo (USD)",
            upstream_timestamp=arcus_timestamp(book.get("timestamp")),
        )

    async def _fetch_arcus_funding(
        self, symbol: str, start: datetime, end: datetime,
    ) -> list[PairSpreadFundingPoint]:
        market = await self._arcus_market(symbol)
        raw_symbol = market["marketDisplayName"]
        canonical, _ = arcus_market_symbol(market)
        start_us = int(start.timestamp() * 1_000_000)
        cursor = int(end.timestamp() * 1_000_000)
        points: dict[datetime, PairSpreadFundingPoint] = {}
        while cursor >= start_us:
            payload = await self._get_json(
                f"{ARCUS_URL}/fundingRates?market={quote(raw_symbol, safe='')}"
                f"&from={start_us}&to={cursor}&limit=1000"
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("fundingRates"), list):
                raise RuntimeError("invalid Arcus funding rates response")
            rows = payload["fundingRates"]
            page_times: list[int] = []
            for row in rows:
                if not isinstance(row, dict) or row.get("marketDisplayName") != raw_symbol:
                    continue
                funding_time = arcus_timestamp(row.get("time"))
                rate = arcus_float(row.get("fundingRate"))
                if funding_time is not None:
                    page_times.append(int(funding_time.timestamp() * 1_000_000))
                if funding_time is not None and start <= funding_time <= end and rate is not None:
                    points[funding_time] = PairSpreadFundingPoint(
                        exchange="arcus", symbol=canonical, funding_time=funding_time,
                        funding_rate_pct=rate * 100,
                    )
            if len(rows) < 1000 or not page_times:
                break
            next_cursor = min(page_times) - 1
            if next_cursor >= cursor:
                raise RuntimeError("Arcus funding pagination did not advance")
            cursor = next_cursor
        return [points[key] for key in sorted(points)]

    async def _lighter_market(
        self,
        symbol: str,
        market_type: MarketType,
        *,
        exchange: str = "lighter",
    ) -> dict[str, Any]:
        profile = lighter_endpoint_profile(exchange)
        cached = self._lighter_markets.get(profile.exchange)
        if cached is None or utc_now() - cached[0] > timedelta(minutes=1):
            async with self._lighter_markets_lock:
                cached = self._lighter_markets.get(profile.exchange)
                if cached is None or utc_now() - cached[0] > timedelta(minutes=1):
                    payload = await self._get_json(f"{profile.api_url}/orderBookDetails")
                    if not isinstance(payload, dict) or payload.get("code") != 200:
                        raise RuntimeError(f"invalid {profile.exchange} market details")
                    markets: dict[tuple[MarketType, str], dict[str, Any]] = {}
                    for kind, key in (
                        (MarketType.FUTURE, "order_book_details"),
                        (MarketType.SPOT, "spot_order_book_details"),
                    ):
                        for item in payload.get(key, []):
                            if not isinstance(item, dict) or item.get("status") != "active" or not isinstance(item.get("market_id"), int):
                                continue
                            resolved = lighter_symbol(
                                str(item.get("symbol", "")),
                                kind,
                                spot_quote=profile.spot_quote,
                            )
                            if resolved:
                                markets[(kind, resolved[0])] = item
                    cached = (utc_now(), markets)
                    self._lighter_markets[profile.exchange] = cached
        market = cached[1].get((market_type, _compact_symbol(symbol)))
        if market is None:
            raise RuntimeError(f"{profile.exchange} {market_type.value} symbol not found: {symbol}")
        return market

    async def _fetch_lighter_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        *,
        market_type: MarketType = MarketType.FUTURE,
        exchange: str = "lighter",
    ) -> list[PairSpreadKlinePoint]:
        profile = lighter_endpoint_profile(exchange)
        resolution = {1: "1m", 5: "5m", 15: "15m", 60: "1h", 240: "4h", 1440: "1d"}.get(interval_minutes)
        if resolution is None:
            raise RuntimeError(f"Lighter does not support {interval_minutes} minute candles")
        market_id = (await self._lighter_market(
            symbol, market_type, exchange=profile.exchange
        ))["market_id"]
        interval_seconds = interval_minutes * 60
        chunks: list[tuple[int, int]] = []
        cursor = int(start.timestamp())
        end_seconds = int(end.timestamp())
        while cursor <= end_seconds:
            chunk_end = min(end_seconds, cursor + 499 * interval_seconds)
            chunks.append((cursor, chunk_end))
            cursor = chunk_end + interval_seconds

        async def _fetch_chunk(chunk_start: int, chunk_end: int) -> list[PairSpreadKlinePoint]:
            payload = await self._get_json(
                f"{profile.api_url}/candles?market_id={market_id}&resolution={resolution}"
                f"&start_timestamp={chunk_start}&end_timestamp={chunk_end}&count_back=0"
            )
            if not isinstance(payload, dict) or payload.get("code") != 200:
                raise RuntimeError("invalid Lighter candles response")
            chunk_points: list[PairSpreadKlinePoint] = []
            for row in payload.get("c", []):
                if not isinstance(row, dict):
                    continue
                point = _parse_dict_kline(row, ("t",), ("c",), quote_volume_keys=("V",), base_volume_keys=("v",))
                if point is not None and start <= point.bucket_at <= end:
                    chunk_points.append(point)
            return chunk_points

        return await self._gather_kline_chunks(
            chunks,
            _fetch_chunk,
            chunk_to_range=lambda a, b: (
                max(start, datetime.fromtimestamp(a, UTC)),
                min(end + timedelta(milliseconds=1), datetime.fromtimestamp(b + interval_seconds, UTC)),
            ),
        )

    async def _fetch_lighter_current(
        self,
        symbol: str,
        *,
        market_type: MarketType = MarketType.FUTURE,
        exchange: str = "lighter",
    ) -> PairSpreadCurrentLeg:
        profile = lighter_endpoint_profile(exchange)
        market = await self._lighter_market(
            symbol, market_type, exchange=profile.exchange
        )
        market_id = market["market_id"]
        books, rates = await asyncio.gather(
            lighter_order_books([market_id], ws_url=profile.ws_url),
            self._get_json_optional(f"{profile.api_url}/funding-rates")
            if market_type == MarketType.FUTURE
            else asyncio.sleep(0, result=None),
        )
        book = books.get(market_id)
        prices = lighter_best_prices(book)
        if prices is None:
            raise RuntimeError(f"no usable Lighter order book for {symbol}")
        bid, ask, _, _ = prices
        funding: float | None = None
        if isinstance(rates, dict) and rates.get("code") == 200:
            funding = next(
                (
                    parsed
                    for row in rates.get("funding_rates", [])
                    if isinstance(row, dict) and row.get("exchange") == "lighter" and row.get("market_id") == market_id
                    if (parsed := parse_float(row.get("rate"))) is not None
                ),
                None,
            )
        mark = parse_float(market.get("mark_price"))
        open_interest = parse_float(market.get("open_interest"))
        return _current_leg(
            exchange=profile.exchange, symbol=symbol, market_type=market_type,
            raw_symbol=str(market["symbol"]), bid_price=bid, ask_price=ask,
            mid_price=(bid + ask) / 2, mark_price=mark,
            index_price=parse_float(market.get("index_price")),
            last_price=parse_float(market.get("last_trade_price")),
            funding_rate_pct=lighter_funding_rate_to_hourly_pct(funding),
            funding_next_rate_pct=None,
            funding_next_time=next_aligned_funding_time(utc_now(), 1) if market_type == MarketType.FUTURE else None,
            contract_size_multiplier=1.0,
            data_source=profile.data_source,
            upstream_timestamp=lighter_upstream_timestamp(book),
            estimated_fields=["funding_next_time"] if market_type == MarketType.FUTURE else [],
            funding_interval_hours=1 if market_type == MarketType.FUTURE else None,
            volume_24h_usdt=parse_float(market.get("daily_quote_token_volume")),
            open_interest_contracts=open_interest if market_type == MarketType.FUTURE else None,
            open_interest_usdt=open_interest * mark if open_interest is not None and mark is not None and market_type == MarketType.FUTURE else None,
        )

    async def _fetch_lighter_funding(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        *,
        exchange: str = "lighter",
    ) -> list[PairSpreadFundingPoint]:
        profile = lighter_endpoint_profile(exchange)
        market_id = (await self._lighter_market(
            symbol, MarketType.FUTURE, exchange=profile.exchange
        ))["market_id"]
        cursor = int(start.timestamp())
        end_seconds = int(end.timestamp())
        points: list[PairSpreadFundingPoint] = []
        while cursor <= end_seconds:
            chunk_end = min(end_seconds, cursor + 700 * 3600)
            payload = await self._get_json(
                f"{profile.api_url}/fundings?market_id={market_id}&resolution=1h"
                f"&start_timestamp={cursor}&end_timestamp={chunk_end}&count_back=0"
            )
            if not isinstance(payload, dict) or payload.get("code") != 200:
                raise RuntimeError("invalid Lighter fundings response")
            for row in payload.get("fundings", []):
                if not isinstance(row, dict):
                    continue
                timestamp = parse_datetime_seconds(row.get("timestamp"))
                rate_pct = parse_float(row.get("rate"))
                direction = row.get("direction")
                if timestamp is None or rate_pct is None or direction not in {"long", "short"}:
                    continue
                if start <= timestamp <= end:
                    # Historical rates are already percentages; "direction" identifies the paying side.
                    points.append(PairSpreadFundingPoint(
                        exchange=profile.exchange, symbol=_compact_symbol(symbol), funding_time=timestamp,
                        funding_rate_pct=rate_pct if direction == "long" else -rate_pct,
                    ))
            cursor = chunk_end + 1
        return sorted(points, key=lambda point: point.funding_time)

    async def _fetch_hyperliquid_klines(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        interval_minutes: int,
        *,
        dex: str | None = None,
    ) -> list[PairSpreadKlinePoint]:
        if dex:
            raw_coin, _ = await self._resolve_hyperliquid_coin(symbol, dex=dex)
        else:
            raw_coin, _ = await self._resolve_hyperliquid_coin(symbol)
        payload = await self._post_json(
            "https://api.hyperliquid.xyz/info",
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": raw_coin,
                    "interval": _hyperliquid_interval(interval_minutes),
                    "startTime": _to_ms(start),
                    "endTime": _to_ms(end),
                },
            },
        )
        rows = payload if isinstance(payload, list) else []
        return _dedupe_sorted(
            [
                point
                for row in rows
                if isinstance(row, dict)
                if (
                    (
                        (
                            point := _parse_dict_kline(
                                row,
                                ("t", "T", "time"),
                                ("c", "close"),
                                base_volume_keys=("v", "volume"),
                            )
                        )
                        is not None
                    )
                    and start <= point.bucket_at <= end
                )
            ]
        )

    async def _fetch_binance_like_current(
        self,
        base_url: str,
        exchange: str,
        symbol: str,
    ) -> PairSpreadCurrentLeg:
        raw = _compact_symbol(symbol)
        (
            premium,
            book,
            funding_info,
            ticker_payload,
            open_interest_payload,
            account_ratio_payload,
            contract_info,
        ) = await asyncio.gather(
            self._get_json(f"{base_url}/fapi/v1/premiumIndex?symbol={raw}"),
            self._get_json(f"{base_url}/fapi/v1/ticker/bookTicker?symbol={raw}"),
            self._fetch_binance_like_funding_info(base_url, raw),
            self._get_json_optional(f"{base_url}/fapi/v1/ticker/24hr?symbol={raw}"),
            self._get_json_optional(f"{base_url}/fapi/v1/openInterest?symbol={raw}"),
            self._get_json_optional(
                f"{base_url}/futures/data/globalLongShortAccountRatio?symbol={raw}&period=5m&limit=1"
            ),
            self._fetch_binance_like_contract_info(base_url, raw),
        )
        mark = _positive(parse_float(premium.get("markPrice"))) if isinstance(premium, dict) else None
        index = _positive(parse_float(premium.get("indexPrice"))) if isinstance(premium, dict) else None
        bid = parse_float(book.get("bidPrice")) if isinstance(book, dict) else None
        ask = parse_float(book.get("askPrice")) if isinstance(book, dict) else None
        ticker = ticker_payload if isinstance(ticker_payload, dict) else {}
        mid = _mid_price(bid, ask)
        account_row = (
            _first_row(account_ratio_payload)
            if isinstance(account_ratio_payload, list)
            else account_ratio_payload if isinstance(account_ratio_payload, dict) else {}
        )
        open_interest_contracts = (
            _nonnegative(parse_float(open_interest_payload.get("openInterest")))
            if isinstance(open_interest_payload, dict)
            else None
        )
        price_for_oi = mark or mid or index
        funding = parse_float(premium.get("lastFundingRate")) if isinstance(premium, dict) else None
        funding_interval_hours = _positive(parse_float(funding_info.get("fundingIntervalHours"))) or 8
        funding_next_time = (
            parse_datetime_ms(premium.get("nextFundingTime"))
            if isinstance(premium, dict)
            else None
        ) or _next_aligned_funding_time_from_hours(utc_now(), funding_interval_hours)
        return _current_leg(
            exchange=exchange,
            symbol=symbol,
            raw_symbol=raw,
            bid_price=bid,
            ask_price=ask,
            mark_price=mark,
            index_price=index,
            mid_price=mid,
            last_price=None,
            volume_24h_usdt=_nonnegative(parse_float(ticker.get("quoteVolume"))),
            open_interest_usdt=_open_interest_usdt(open_interest_contracts, price_for_oi),
            open_interest_contracts=open_interest_contracts,
            long_account_pct=parse_float(account_row.get("longAccount")),
            short_account_pct=parse_float(account_row.get("shortAccount")),
            long_short_ratio=parse_float(account_row.get("longShortRatio")),
            funding_rate_pct=funding * 100 if funding is not None else None,
            funding_next_rate_pct=None,
            funding_next_time=funding_next_time,
            contract_size_multiplier=1.0 if contract_info else None,
            data_source=f"{exchange} public premiumIndex + bookTicker + exchangeInfo",
            upstream_timestamp=parse_datetime_ms(
                book.get("time") or book.get("E") or premium.get("time")
            ),
            funding_interval_hours=funding_interval_hours,
            funding_rate_upper_pct=_rate_pct_from_row(
                funding_info,
                "adjustedFundingRateCap",
                "fundingRateCap",
                "upperFundingRate",
            ),
            funding_rate_lower_pct=_rate_pct_from_row(
                funding_info,
                "adjustedFundingRateFloor",
                "fundingRateFloor",
                "lowerFundingRate",
            ),
        )

    async def _fetch_binance_spot_current(self, symbol: str) -> PairSpreadCurrentLeg:
        raw = _compact_symbol(symbol)
        book, last_payload, ticker_payload = await asyncio.gather(
            self._get_json(f"https://api.binance.com/api/v3/ticker/bookTicker?symbol={raw}"),
            self._get_json(f"https://api.binance.com/api/v3/ticker/price?symbol={raw}"),
            self._get_json_optional(f"https://api.binance.com/api/v3/ticker/24hr?symbol={raw}"),
        )
        bid = parse_float(book.get("bidPrice")) if isinstance(book, dict) else None
        ask = parse_float(book.get("askPrice")) if isinstance(book, dict) else None
        last = parse_float(last_payload.get("price")) if isinstance(last_payload, dict) else None
        ticker = ticker_payload if isinstance(ticker_payload, dict) else {}
        return _current_leg(
            exchange="binance",
            symbol=symbol,
            market_type=MarketType.SPOT,
            raw_symbol=raw,
            bid_price=bid,
            ask_price=ask,
            mark_price=None,
            index_price=None,
            mid_price=_mid_price(bid, ask),
            last_price=_positive(last),
            volume_24h_usdt=_nonnegative(parse_float(ticker.get("quoteVolume"))),
            funding_rate_pct=None,
            funding_next_rate_pct=None,
            funding_next_time=None,
        )

    async def _fetch_binance_alpha_spot_current(self, symbol: str) -> PairSpreadCurrentLeg:
        raw = normalize_binance_alpha_symbol(symbol)
        payload = await self._get_binance_alpha_payload(f"{BINANCE_ALPHA_TICKER_URL}?symbol={raw}")
        ticker = payload if isinstance(payload, dict) else {}
        last = parse_float(ticker.get("lastPrice"))
        return _current_leg(
            exchange="binance_alpha",
            symbol=raw,
            market_type=MarketType.SPOT,
            raw_symbol=raw,
            bid_price=None,
            ask_price=None,
            mark_price=None,
            index_price=None,
            mid_price=None,
            last_price=_positive(last),
            volume_24h_usdt=_nonnegative(parse_float(ticker.get("quoteVolume"))),
            funding_rate_pct=None,
            funding_next_rate_pct=None,
            funding_next_time=None,
        )

    async def _fetch_binance_like_funding_info(self, base_url: str, raw_symbol: str) -> dict[str, Any]:
        async def _load_map() -> dict[str, dict[str, Any]]:
            rows = await self._get_json(f"{base_url}/fapi/v1/fundingInfo")
            result: dict[str, dict[str, Any]] = {}
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict):
                    sym = row.get("symbol")
                    if isinstance(sym, str) and sym:
                        result[sym] = row
            return result

        try:
            if self._can_use_shared_http_cache():
                assert self._shared_cache is not None
                funding_map = await self._shared_cache.get_or_load(
                    ("binance_funding_map", base_url),
                    BINANCE_FUNDING_CACHE_TTL_SECONDS,
                    _load_map,
                )
                return funding_map.get(raw_symbol, {})
            funding_map = await _load_map()
            return funding_map.get(raw_symbol, {})
        except Exception:  # noqa: BLE001 - interval/caps are useful but should not block current prices.
            return {}

    async def _fetch_binance_like_contract_info(
        self,
        base_url: str,
        raw_symbol: str,
    ) -> dict[str, Any]:
        async def _load_map() -> dict[str, dict[str, Any]]:
            payload = await self._get_json(f"{base_url}/fapi/v1/exchangeInfo")
            rows = payload.get("symbols", []) if isinstance(payload, dict) else []
            result: dict[str, dict[str, Any]] = {}
            for row in rows if isinstance(rows, list) else []:
                if (
                    isinstance(row, dict)
                    and isinstance(row.get("symbol"), str)
                    and row.get("contractType")
                    and row.get("status") == "TRADING"
                ):
                    sym = row["symbol"]
                    result[sym] = {
                        "symbol": sym,
                        "contractType": row["contractType"],
                        "status": "TRADING",
                    }
            return result

        try:
            if self._can_use_shared_http_cache():
                assert self._shared_cache is not None
                contract_map = await self._shared_cache.get_or_load(
                    ("binance_contract_map", base_url),
                    BINANCE_CONTRACT_CACHE_TTL_SECONDS,
                    _load_map,
                )
                return contract_map.get(raw_symbol, {})
            contract_map = await _load_map()
            return contract_map.get(raw_symbol, {})
        except Exception:  # noqa: BLE001 - metadata must not hide an otherwise usable book.
            return {}

    async def _fetch_okx_current(self, symbol: str) -> PairSpreadCurrentLeg:
        inst_id = _okx_inst_id(symbol)
        _, base, _ = normalize_usdt_symbol(symbol)
        end_ms = _to_ms(utc_now())
        begin_ms = end_ms - 10 * MINUTE_MS
        (
            ticker_payload,
            funding_payload,
            open_interest_payload,
            account_ratio_payload,
            instrument_payload,
        ) = await asyncio.gather(
            self._get_json(f"https://www.okx.com/api/v5/market/ticker?instId={inst_id}"),
            self._get_json(f"https://www.okx.com/api/v5/public/funding-rate?instId={inst_id}"),
            self._get_json_optional(
                f"https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId={inst_id}"
            ),
            self._get_json_optional(
                "https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio"
                f"?ccy={base}&period=5m&begin={begin_ms}&end={end_ms}"
            ),
            self._get_json_optional(
                f"https://www.okx.com/api/v5/public/instruments?instType=SWAP&instId={inst_id}"
            ),
        )
        ticker = _first_row(ticker_payload.get("data", [])) if isinstance(ticker_payload, dict) else {}
        funding_row = _first_row(funding_payload.get("data", [])) if isinstance(funding_payload, dict) else {}
        bid = parse_float(ticker.get("bidPx"))
        ask = parse_float(ticker.get("askPx"))
        mid = _mid_price(bid, ask)
        last = _positive(parse_float(ticker.get("last")))
        open_interest_row = (
            _first_row(open_interest_payload.get("data", []))
            if isinstance(open_interest_payload, dict)
            else {}
        )
        open_interest_contracts = _nonnegative(
            parse_float(open_interest_row.get("oiCcy") or open_interest_row.get("oi"))
        )
        open_interest_usdt = _nonnegative(parse_float(open_interest_row.get("oiUsd"))) or _open_interest_usdt(
            open_interest_contracts,
            mid or last,
        )
        funding = parse_float(funding_row.get("fundingRate"))
        next_funding = parse_float(funding_row.get("nextFundingRate"))
        funding_next_time = parse_datetime_ms(funding_row.get("nextFundingTime")) or parse_datetime_ms(
            funding_row.get("fundingTime")
        )
        account_ratio = _okx_rubik_latest_ratio(account_ratio_payload)
        account_long_pct = account_ratio / (1 + account_ratio) * 100 if account_ratio is not None else None
        account_short_pct = 100 / (1 + account_ratio) if account_ratio is not None else None
        instrument = (
            _first_row(instrument_payload.get("data", []))
            if isinstance(instrument_payload, dict)
            else {}
        )
        contract_value = _positive(parse_float(instrument.get("ctVal")))
        contract_multiple = _positive(parse_float(instrument.get("ctMult")))
        contract_size_multiplier = (
            contract_value * contract_multiple
            if contract_value is not None and contract_multiple is not None
            else contract_value
        )
        return _current_leg(
            exchange="okx",
            symbol=symbol,
            raw_symbol=inst_id,
            bid_price=bid,
            ask_price=ask,
            mark_price=None,
            index_price=None,
            mid_price=mid,
            last_price=last,
            volume_24h_usdt=okx_ticker_volume_24h_usdt(ticker, MarketType.FUTURE),
            open_interest_usdt=open_interest_usdt,
            open_interest_contracts=open_interest_contracts,
            long_account_pct=account_long_pct,
            short_account_pct=account_short_pct,
            long_short_ratio=account_ratio,
            funding_rate_pct=funding * 100 if funding is not None else None,
            funding_next_rate_pct=next_funding * 100 if next_funding is not None else None,
            funding_next_time=funding_next_time,
            contract_size_multiplier=contract_size_multiplier,
            data_source="OKX public ticker + funding-rate + instruments",
            upstream_timestamp=parse_datetime_ms(ticker.get("ts")),
            funding_interval_hours=_funding_interval_hours_from_row(funding_row),
            funding_rate_upper_pct=_rate_pct_from_row(
                funding_row,
                "maxFundingRate",
                "fundingRateCap",
                "upperFundingRate",
            ),
            funding_rate_lower_pct=_rate_pct_from_row(
                funding_row,
                "minFundingRate",
                "fundingRateFloor",
                "lowerFundingRate",
            ),
        )

    async def _fetch_okx_spot_current(self, symbol: str) -> PairSpreadCurrentLeg:
        inst_id = _okx_spot_inst_id(symbol)
        ticker_payload = await self._get_json(f"https://www.okx.com/api/v5/market/ticker?instId={inst_id}")
        ticker = _first_row(ticker_payload.get("data", [])) if isinstance(ticker_payload, dict) else {}
        bid = parse_float(ticker.get("bidPx"))
        ask = parse_float(ticker.get("askPx"))
        return _current_leg(
            exchange="okx",
            symbol=symbol,
            market_type=MarketType.SPOT,
            raw_symbol=inst_id,
            bid_price=bid,
            ask_price=ask,
            mark_price=None,
            index_price=None,
            mid_price=_mid_price(bid, ask),
            last_price=_positive(parse_float(ticker.get("last"))),
            volume_24h_usdt=okx_ticker_volume_24h_usdt(ticker, MarketType.SPOT),
            funding_rate_pct=None,
            funding_next_rate_pct=None,
            funding_next_time=None,
        )

    async def _fetch_bybit_current(self, symbol: str) -> PairSpreadCurrentLeg:
        raw = _compact_symbol(symbol)
        payload, instrument_payload, open_interest_payload, account_ratio_payload = await asyncio.gather(
            self._get_json(
                f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={raw}"
            ),
            self._get_json(
                f"https://api.bybit.com/v5/market/instruments-info?category=linear&symbol={raw}"
            ),
            self._get_json_optional(
                "https://api.bybit.com/v5/market/open-interest"
                f"?category=linear&symbol={raw}&intervalTime=5min&limit=1"
            ),
            self._get_json_optional(
                f"https://api.bybit.com/v5/market/account-ratio?category=linear&symbol={raw}&period=5min&limit=1"
            ),
        )
        row = _first_row(payload.get("result", {}).get("list", [])) if isinstance(payload, dict) else {}
        instrument_row = (
            _first_row(instrument_payload.get("result", {}).get("list", []))
            if isinstance(instrument_payload, dict)
            else {}
        )
        open_interest_row = (
            _first_row(open_interest_payload.get("result", {}).get("list", []))
            if isinstance(open_interest_payload, dict)
            else {}
        )
        account_row = (
            _first_row(account_ratio_payload.get("result", {}).get("list", []))
            if isinstance(account_ratio_payload, dict)
            else {}
        )
        mark = _positive(parse_float(row.get("markPrice")))
        index = _positive(parse_float(row.get("indexPrice")))
        bid = parse_float(row.get("bid1Price"))
        ask = parse_float(row.get("ask1Price"))
        mid = _mid_price(bid, ask)
        last = _positive(parse_float(row.get("lastPrice")))
        open_interest_contracts = _nonnegative(
            parse_float(open_interest_row.get("openInterest") or row.get("openInterest"))
        )
        open_interest_usdt = _nonnegative(
            parse_float(row.get("openInterestValue") or row.get("openInterestValue24h"))
        ) or _open_interest_usdt(open_interest_contracts, mark or mid or last or index)
        funding = parse_float(row.get("fundingRate"))
        funding_interval_minutes = _positive(parse_float(instrument_row.get("fundingInterval")))
        return _current_leg(
            exchange="bybit",
            symbol=symbol,
            raw_symbol=raw,
            bid_price=bid,
            ask_price=ask,
            mark_price=mark,
            index_price=index,
            mid_price=mid,
            last_price=last,
            volume_24h_usdt=_nonnegative(parse_float(row.get("turnover24h"))),
            open_interest_usdt=open_interest_usdt,
            open_interest_contracts=open_interest_contracts,
            long_account_pct=parse_float(account_row.get("buyRatio")),
            short_account_pct=parse_float(account_row.get("sellRatio")),
            long_short_ratio=_long_short_ratio(
                parse_float(account_row.get("buyRatio")),
                parse_float(account_row.get("sellRatio")),
            ),
            funding_rate_pct=funding * 100 if funding is not None else None,
            funding_next_rate_pct=None,
            funding_next_time=parse_datetime_ms(row.get("nextFundingTime")),
            funding_interval_hours=funding_interval_minutes / 60 if funding_interval_minutes is not None else None,
            funding_rate_upper_pct=_ratio_to_pct(parse_float(instrument_row.get("upperFundingRate"))),
            funding_rate_lower_pct=_ratio_to_pct(parse_float(instrument_row.get("lowerFundingRate"))),
        )

    async def _fetch_bybit_spot_current(self, symbol: str) -> PairSpreadCurrentLeg:
        raw = _compact_symbol(symbol)
        payload = await self._get_json(
            f"https://api.bybit.com/v5/market/tickers?category=spot&symbol={raw}"
        )
        row = _first_row(payload.get("result", {}).get("list", [])) if isinstance(payload, dict) else {}
        bid = parse_float(row.get("bid1Price"))
        ask = parse_float(row.get("ask1Price"))
        return _current_leg(
            exchange="bybit",
            symbol=symbol,
            market_type=MarketType.SPOT,
            raw_symbol=raw,
            bid_price=bid,
            ask_price=ask,
            mark_price=None,
            index_price=None,
            mid_price=_mid_price(bid, ask),
            last_price=_positive(parse_float(row.get("lastPrice"))),
            volume_24h_usdt=_nonnegative(parse_float(row.get("turnover24h"))),
            funding_rate_pct=None,
            funding_next_rate_pct=None,
            funding_next_time=None,
        )

    async def _fetch_gate_current(self, symbol: str) -> PairSpreadCurrentLeg:
        contract = _gate_contract(symbol)
        rows, contract_payload, stats_payload = await asyncio.gather(
            self._get_json(
                f"https://api.gateio.ws/api/v4/futures/usdt/tickers?contract={contract}"
            ),
            self._get_json_optional(
                f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{contract}"
            ),
            self._get_json_optional(
                f"https://api.gateio.ws/api/v4/futures/usdt/contract_stats?contract={contract}&interval=5m&limit=1"
            ),
        )
        contract_row = contract_payload if isinstance(contract_payload, dict) else {}
        row = _first_row(rows if isinstance(rows, list) else [])
        stats_row = (
            stats_payload
            if isinstance(stats_payload, dict)
            else _first_row(stats_payload if isinstance(stats_payload, list) else [])
        )
        mark = _positive(parse_float(row.get("mark_price") or stats_row.get("mark_price")))
        index = _positive(parse_float(row.get("index_price")))
        bid = parse_float(row.get("highest_bid"))
        ask = parse_float(row.get("lowest_ask"))
        mid = _mid_price(bid, ask)
        last = _positive(parse_float(row.get("last")))
        long_count = _nonnegative(parse_float(stats_row.get("long_users")))
        short_count = _nonnegative(parse_float(stats_row.get("short_users")))
        account_ratio = _nonnegative(parse_float(stats_row.get("lsr_account")))
        account_total = long_count + short_count if long_count is not None and short_count is not None else None
        long_pct = long_count / account_total * 100 if account_total and account_total > 0 else None
        short_pct = short_count / account_total * 100 if account_total and account_total > 0 else None
        if long_pct is None and account_ratio is not None:
            long_pct = account_ratio / (1 + account_ratio) * 100
            short_pct = 100 / (1 + account_ratio)
        open_interest_contracts = _nonnegative(parse_float(stats_row.get("open_interest")))
        open_interest_usdt = _nonnegative(parse_float(stats_row.get("open_interest_usd"))) or _open_interest_usdt(
            open_interest_contracts,
            mark or mid or last,
        )
        funding = parse_float(row.get("funding_rate"))
        next_funding = parse_float(row.get("funding_rate_indicative"))
        interval_seconds = parse_float(row.get("funding_interval")) or parse_float(contract_row.get("funding_interval"))
        funding_interval_hours = interval_seconds / 3600 if interval_seconds and interval_seconds > 0 else None
        funding_next_time = parse_datetime_seconds(row.get("funding_next_apply")) or parse_datetime_seconds(
            contract_row.get("funding_next_apply")
        )
        symmetric_limit = _symmetric_rate_limit_pct_from_row(
            contract_row,
            "funding_rate_limit",
            "fundingRateLimit",
            "funding_rate_cap",
            "fundingRateCap",
        )
        return _current_leg(
            exchange="gate",
            symbol=symbol,
            raw_symbol=contract,
            bid_price=bid,
            ask_price=ask,
            mark_price=mark,
            index_price=index,
            mid_price=mid,
            last_price=last,
            volume_24h_usdt=_nonnegative(parse_float(row.get("volume_24h_quote"))),
            open_interest_usdt=open_interest_usdt,
            open_interest_contracts=open_interest_contracts,
            long_account_pct=long_pct,
            short_account_pct=short_pct,
            long_account_count=long_count,
            short_account_count=short_count,
            long_short_ratio=account_ratio,
            funding_rate_pct=funding * 100 if funding is not None else None,
            funding_next_rate_pct=next_funding * 100 if next_funding is not None else None,
            funding_next_time=funding_next_time,
            contract_size_multiplier=_positive(
                parse_float(contract_row.get("quanto_multiplier"))
            ),
            data_source="Gate public futures ticker + contract metadata",
            upstream_timestamp=parse_datetime_seconds(
                row.get("time") or row.get("update_time")
            ),
            funding_interval_hours=funding_interval_hours,
            funding_rate_upper_pct=_rate_pct_from_row(
                contract_row,
                "funding_rate_upper_limit",
                "fundingRateUpperLimit",
                "max_funding_rate",
                "maxFundingRate",
                "funding_rate_max",
                "fundingRateMax",
            )
            or symmetric_limit,
            funding_rate_lower_pct=_rate_pct_from_row(
                contract_row,
                "funding_rate_lower_limit",
                "fundingRateLowerLimit",
                "min_funding_rate",
                "minFundingRate",
                "funding_rate_min",
                "fundingRateMin",
            )
            or (-symmetric_limit if symmetric_limit is not None else None),
        )

    async def _fetch_gate_spot_current(self, symbol: str) -> PairSpreadCurrentLeg:
        pair = _gate_contract(symbol)
        rows = await self._get_json(
            f"https://api.gateio.ws/api/v4/spot/tickers?currency_pair={pair}"
        )
        row = _first_row(rows if isinstance(rows, list) else [])
        bid = parse_float(row.get("highest_bid"))
        ask = parse_float(row.get("lowest_ask"))
        return _current_leg(
            exchange="gate",
            symbol=symbol,
            market_type=MarketType.SPOT,
            raw_symbol=pair,
            bid_price=bid,
            ask_price=ask,
            mark_price=None,
            index_price=None,
            mid_price=_mid_price(bid, ask),
            last_price=_positive(parse_float(row.get("last"))),
            volume_24h_usdt=_nonnegative(parse_float(row.get("quote_volume"))),
            funding_rate_pct=None,
            funding_next_rate_pct=None,
            funding_next_time=None,
        )

    async def _fetch_bitget_current(self, symbol: str) -> PairSpreadCurrentLeg:
        raw = _compact_symbol(symbol)
        ticker_payload, funding_payload, account_ratio_payload, contracts_payload = await asyncio.gather(
            self._get_json(
                "https://api.bitget.com/api/v2/mix/market/ticker"
                f"?symbol={raw}&productType=USDT-FUTURES"
            ),
            self._get_json(
                "https://api.bitget.com/api/v2/mix/market/current-fund-rate"
                f"?symbol={raw}&productType=USDT-FUTURES"
            ),
            self._get_json_optional(
                "https://api.bitget.com/api/v2/mix/market/account-long-short"
                f"?symbol={raw}&productType=USDT-FUTURES&period=5m"
            ),
            self._get_json_optional(
                "https://api.bitget.com/api/v2/mix/market/contracts"
                f"?symbol={raw}&productType=USDT-FUTURES"
            ),
        )
        ticker = _payload_data_row(ticker_payload)
        funding_row = _payload_data_row(funding_payload)
        account_row = _payload_data_latest_row(account_ratio_payload, "ts", "timestamp")
        contract_row = _payload_data_row(contracts_payload)
        mark = _positive(parse_float(ticker.get("markPrice")))
        index = _positive(parse_float(ticker.get("indexPrice")))
        bid = parse_float(ticker.get("bidPr") or ticker.get("bid"))
        ask = parse_float(ticker.get("askPr") or ticker.get("ask"))
        mid = _mid_price(bid, ask)
        last = _positive(parse_float(ticker.get("lastPr") or ticker.get("last")))
        open_interest_contracts = _nonnegative(parse_float(ticker.get("holdingAmount") or ticker.get("openInterest")))
        open_interest_usdt = _nonnegative(
            parse_float(ticker.get("openInterestUsd") or ticker.get("openInterestUSDT"))
        ) or _open_interest_usdt(open_interest_contracts, mark or mid or last or index)
        funding = parse_float(funding_row.get("fundingRate") or ticker.get("fundingRate"))
        funding_interval_hours = (
            _positive(parse_float(funding_row.get("fundingRateInterval")))
            or _positive(parse_float(ticker.get("fundingRateInterval")))
            or _positive(parse_float(contract_row.get("fundInterval")))
            or _positive(parse_float(contract_row.get("fundingRateInterval")))
        )

        def _positive_abs_rate(raw_value: Any) -> float | None:
            parsed = parse_float(raw_value)
            return _positive(abs(parsed)) if parsed is not None else None

        abs_upper = (
            _positive_abs_rate(funding_row.get("maxFundingRate"))
            or _positive_abs_rate(contract_row.get("maxFundingRate"))
        )
        abs_lower = (
            _positive_abs_rate(funding_row.get("minFundingRate"))
            or _positive_abs_rate(contract_row.get("minFundingRate"))
        )
        resolved_upper = abs_upper if abs_upper is not None else abs_lower
        resolved_lower = abs_lower if abs_lower is not None else abs_upper
        return _current_leg(
            exchange="bitget",
            symbol=symbol,
            raw_symbol=raw,
            bid_price=bid,
            ask_price=ask,
            mark_price=mark,
            index_price=index,
            mid_price=mid,
            last_price=last,
            volume_24h_usdt=_nonnegative(parse_float(ticker.get("quoteVolume") or ticker.get("usdtVolume"))),
            open_interest_usdt=open_interest_usdt,
            open_interest_contracts=open_interest_contracts,
            long_account_pct=parse_float(account_row.get("longAccountRatio")),
            short_account_pct=parse_float(account_row.get("shortAccountRatio")),
            long_short_ratio=parse_float(account_row.get("longShortAccountRatio")),
            funding_rate_pct=funding * 100 if funding is not None else None,
            funding_next_rate_pct=None,
            funding_next_time=parse_datetime_ms(funding_row.get("nextUpdate") or ticker.get("nextUpdate")),
            funding_interval_hours=funding_interval_hours,
            funding_rate_upper_pct=resolved_upper * 100 if resolved_upper is not None else None,
            funding_rate_lower_pct=-resolved_lower * 100 if resolved_lower is not None else None,
            contract_size_multiplier=_positive(
                parse_float(contract_row.get("sizeMultiplier"))
            ),
            data_source="Bitget public ticker + funding + contracts",
            upstream_timestamp=parse_datetime_ms(
                ticker.get("ts") or ticker.get("timestamp")
            ),
        )

    async def _fetch_bitget_spot_current(self, symbol: str) -> PairSpreadCurrentLeg:
        raw = _compact_symbol(symbol)
        ticker_payload = await self._get_json(
            f"https://api.bitget.com/api/v2/spot/market/tickers?symbol={raw}"
        )
        ticker = _payload_data_row(ticker_payload)
        bid = parse_float(ticker.get("bidPr") or ticker.get("bid"))
        ask = parse_float(ticker.get("askPr") or ticker.get("ask"))
        return _current_leg(
            exchange="bitget",
            symbol=symbol,
            market_type=MarketType.SPOT,
            raw_symbol=raw,
            bid_price=bid,
            ask_price=ask,
            mark_price=None,
            index_price=None,
            mid_price=_mid_price(bid, ask),
            last_price=_positive(parse_float(ticker.get("lastPr") or ticker.get("last"))),
            volume_24h_usdt=_nonnegative(parse_float(ticker.get("quoteVolume") or ticker.get("usdtVolume"))),
            funding_rate_pct=None,
            funding_next_rate_pct=None,
            funding_next_time=None,
        )

    async def _fetch_hyperliquid_current(
        self,
        symbol: str,
        *,
        dex: str | None = None,
    ) -> PairSpreadCurrentLeg:
        if dex:
            resolved_coin, resolved_dex = await self._resolve_hyperliquid_coin(symbol, dex=dex)
        else:
            resolved_coin, resolved_dex = await self._resolve_hyperliquid_coin(symbol)
        (meta, contexts), (bid, ask, book_timestamp) = await asyncio.gather(
            self._fetch_hyperliquid_meta_contexts(resolved_dex),
            self._fetch_hyperliquid_best_prices(resolved_coin),
        )
        universe = meta.get("universe", [])
        for asset, context in zip(universe, contexts):
            if not isinstance(asset, dict) or not isinstance(context, dict):
                continue
            raw_coin = str(asset.get("name", "")).strip()
            if raw_coin.upper() != resolved_coin.upper():
                continue
            funding = parse_float(context.get("funding"))
            now = utc_now()
            mark = _positive(parse_float(context.get("markPx")))
            index = _positive(parse_float(context.get("oraclePx")))
            mid = _mid_price(bid, ask) or _positive(parse_float(context.get("midPx")))
            has_executable_book = bid is not None and ask is not None
            open_interest_contracts = _nonnegative(parse_float(context.get("openInterest")))
            return _current_leg(
                exchange="hyperliquid",
                symbol=symbol,
                dex=_hyperliquid_public_dex(resolved_dex),
                raw_symbol=raw_coin,
                bid_price=bid,
                ask_price=ask,
                mark_price=mark,
                index_price=index,
                mid_price=mid,
                last_price=None,
                volume_24h_usdt=_nonnegative(parse_float(context.get("dayNtlVlm"))),
                open_interest_usdt=_open_interest_usdt(
                    open_interest_contracts,
                    mark or mid or index,
                ),
                open_interest_contracts=open_interest_contracts,
                funding_rate_pct=funding * 100 if funding is not None else None,
                funding_next_rate_pct=None,
                funding_next_time=next_aligned_funding_time(now, 1),
                contract_size_multiplier=1.0,
                data_source=(
                    "Hyperliquid public metaAndAssetCtxs + l2Book"
                    if has_executable_book
                    else "Hyperliquid public metaAndAssetCtxs; l2Book unavailable"
                ),
                upstream_timestamp=book_timestamp,
                is_estimated=not has_executable_book,
                estimated_fields=[] if has_executable_book else ["bid", "ask"],
                funding_interval_hours=1,
                funding_rate_upper_pct=4.0,
                funding_rate_lower_pct=-4.0,
            )
        raise RuntimeError(f"hyperliquid symbol not found: {symbol}")

    async def _fetch_hyperliquid_best_prices(
        self,
        raw_coin: str,
    ) -> tuple[float | None, float | None, datetime | None]:
        try:
            payload = await self._post_json(
                "https://api.hyperliquid.xyz/info",
                {"type": "l2Book", "coin": raw_coin},
            )
        except Exception:  # noqa: BLE001 - the context midpoint remains a usable fallback.
            return None, None, None
        if not isinstance(payload, dict):
            return None, None, None
        levels = payload.get("levels")
        if not isinstance(levels, list) or len(levels) < 2:
            return None, None, parse_datetime_ms(payload.get("time"))
        bid_row = _first_row(levels[0])
        ask_row = _first_row(levels[1])
        return (
            _positive(parse_float(bid_row.get("px"))),
            _positive(parse_float(ask_row.get("px"))),
            parse_datetime_ms(payload.get("time")),
        )

    async def _fetch_hyperliquid_dex_names(self) -> list[str]:
        if self._hyperliquid_dex_names is not None:
            return self._hyperliquid_dex_names

        async def _load_perp_dexs() -> tuple[list[str], dict[str, str]]:
            dex_names = [""]
            details: dict[str, str] = {"": "Hyperliquid 主站"}
            payload = await self._post_json("https://api.hyperliquid.xyz/info", {"type": "perpDexs"})
            if isinstance(payload, list):
                for dex in payload:
                    if not isinstance(dex, dict):
                        continue
                    name = str(dex.get("name", "")).strip().lower()
                    if name and name not in dex_names:
                        dex_names.append(name)
                    if name:
                        details[name] = str(
                            dex.get("fullName") or dex.get("full_name") or name
                        ).strip()
            return dex_names, details

        if self._can_use_shared_http_cache():
            assert self._shared_cache is not None
            dex_names, details = await self._shared_cache.get_or_load(
                ("hl_perp_dexs",),
                HYPERLIQUID_DEX_CACHE_TTL_SECONDS,
                _load_perp_dexs,
                max_stale_on_error_seconds=HYPERLIQUID_MARKETS_STALE_ON_ERROR_SECONDS,
            )
            self._hyperliquid_dex_details.update(details)
            self._hyperliquid_dex_names = list(dex_names)
            return self._hyperliquid_dex_names

        if self._hyperliquid_dex_names_task is None:
            async def _run_instance() -> list[str]:
                dex_names, details = await _load_perp_dexs()
                self._hyperliquid_dex_details.update(details)
                self._hyperliquid_dex_names = dex_names
                return dex_names

            task = asyncio.create_task(_run_instance())
            self._hyperliquid_dex_names_task = task

            def _cleanup(done: asyncio.Task[list[str]]) -> None:
                if self._hyperliquid_dex_names_task is done:
                    self._hyperliquid_dex_names_task = None
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)

        return await asyncio.shield(self._hyperliquid_dex_names_task)

    def _replace_hyperliquid_dex_coins_local(
        self,
        dex: str,
        coins: dict[str, tuple[str, str]],
        *,
        mark_fresh: bool = True,
    ) -> None:
        normalized_dex = _hyperliquid_api_dex(dex)
        normalized_key = normalized_dex.strip().lower()
        stale_keys = [k for k in self._hyperliquid_coin_by_base if k[0] == normalized_key]
        for k in stale_keys:
            self._hyperliquid_coin_by_base.pop(k, None)
        for coin_key, resolved in coins.items():
            self._hyperliquid_coin_by_base[(normalized_key, coin_key)] = resolved
        if mark_fresh:
            self._hyperliquid_coins_fresh_at[normalized_dex] = monotonic()

    def _is_hyperliquid_dex_coins_fresh_local(self, dex: str) -> bool:
        normalized_dex = _hyperliquid_api_dex(dex)
        if self._can_use_shared_http_cache():
            # 绑定共享缓存时（包括 main.py:1340 长驻单例）必须以 shared_cache TTL 为准，严禁实例态永久冻结
            assert self._shared_cache is not None
            is_fresh, _ = self._shared_cache.get_fresh(("hl_dex_coins", normalized_dex))
            return is_fresh
        if normalized_dex in self._hyperliquid_meta_contexts_by_dex:
            return True
        fresh_at = self._hyperliquid_coins_fresh_at.get(normalized_dex)
        return fresh_at is not None and (monotonic() - fresh_at) < HYPERLIQUID_COINS_CACHE_TTL_SECONDS

    def _fetched_upstream_recently(self, dex: str, window_seconds: float = 30.0) -> bool:
        ts = self._hyperliquid_upstream_fetched_at.get(_hyperliquid_api_dex(dex))
        return ts is not None and (monotonic() - ts) < window_seconds

    def _record_hyperliquid_dex_coins(
        self,
        dex: str,
        meta: dict[str, Any],
        *,
        from_upstream: bool = True,
    ) -> dict[str, tuple[str, str]]:
        normalized_dex = _hyperliquid_api_dex(dex)
        coins = self._extract_hyperliquid_dex_coins(normalized_dex, meta)
        self._replace_hyperliquid_dex_coins_local(normalized_dex, coins, mark_fresh=True)
        if from_upstream:
            self._hyperliquid_upstream_fetched_at[normalized_dex] = monotonic()
        if self._can_use_shared_http_cache():
            assert self._shared_cache is not None
            self._shared_cache.put(
                ("hl_dex_coins", normalized_dex),
                HYPERLIQUID_COINS_CACHE_TTL_SECONDS,
                coins,
            )
        return coins

    async def _try_fetch_hyperliquid_all_perp_metas(
        self,
        dex_names: list[str],
    ) -> dict[str, dict[str, Any]] | None:
        """优先用单次 allPerpMetas（20 weight）替代按 DEX 扇出 N 次 metaAndAssetCtxs。"""
        try:
            payload = await self._post_json(
                "https://api.hyperliquid.xyz/info",
                {"type": "allPerpMetas"},
            )
        except (RuntimeError, ValueError, TypeError, httpx.HTTPError) as exc:
            if self._is_rate_limit_exception(exc):
                # 已经 429 时绝不降级成 11 次逐 DEX metaAndAssetCtxs 加剧限频
                raise
            return None
        if not isinstance(payload, list) or len(payload) < len(dex_names):
            return None

        prefix_index: dict[str, tuple[int, dict[str, Any]]] = {}
        empty_indices: list[int] = []
        for idx, item in enumerate(payload):
            if not isinstance(item, dict) or not isinstance(item.get("universe"), list):
                return None
            detected_dex: str | None = None
            for asset in item["universe"]:
                if isinstance(asset, dict):
                    raw_name = str(asset.get("name", "")).strip()
                    if raw_name:
                        detected_dex = (
                            raw_name.split(":", 1)[0].strip().lower()
                            if ":" in raw_name
                            else ""
                        )
                        break
            if detected_dex is not None:
                if detected_dex not in prefix_index:
                    prefix_index[detected_dex] = (idx, item)
            else:
                empty_indices.append(idx)

        used_indices: set[int] = set()
        metas_by_dex: dict[str, dict[str, Any]] = {}
        unresolved: list[tuple[int, str]] = []
        for idx, dex in enumerate(dex_names):
            norm_dex = _hyperliquid_api_dex(dex)
            matched_pair = prefix_index.get(norm_dex)
            if matched_pair is not None:
                matched_idx, matched_item = matched_pair
                used_indices.add(matched_idx)
                metas_by_dex[norm_dex] = matched_item
            else:
                unresolved.append((idx, norm_dex))

        empty_set = set(empty_indices)
        remaining_empty = [i for i in empty_indices if i not in used_indices]
        for idx, norm_dex in unresolved:
            chosen_idx: int | None = None
            if idx in empty_set and idx not in used_indices:
                chosen_idx = idx
                remaining_empty.remove(idx)
            elif remaining_empty:
                chosen_idx = remaining_empty.pop(0)
            if chosen_idx is None:
                return None
            used_indices.add(chosen_idx)
            metas_by_dex[norm_dex] = payload[chosen_idx]
        return metas_by_dex

    async def _ensure_all_hyperliquid_dex_coins(
        self,
        dex_names: list[str],
        *,
        force_refresh: bool = False,
    ) -> None:
        normalized_dexes = [_hyperliquid_api_dex(d) for d in dex_names]
        if not force_refresh and self._can_use_shared_http_cache():
            assert self._shared_cache is not None
            missing: list[str] = []
            for norm_dex in normalized_dexes:
                is_fresh, cached_coins = self._shared_cache.get_fresh(("hl_dex_coins", norm_dex))
                if is_fresh:
                    self._replace_hyperliquid_dex_coins_local(norm_dex, cached_coins, mark_fresh=True)
                    continue
                missing.append(norm_dex)
        elif not force_refresh:
            missing = [
                norm_dex
                for norm_dex in normalized_dexes
                if not self._is_hyperliquid_dex_coins_fresh_local(norm_dex)
            ]
        else:
            missing = list(normalized_dexes)

        if not missing:
            return
        if len(missing) == 1:
            await self._ensure_hyperliquid_dex_coins(missing[0], force_refresh=force_refresh)
            return

        loaded_fresh = [False]

        async def _load_all_coins_map() -> dict[str, dict[str, tuple[str, str]]]:
            metas_by_dex = await self._try_fetch_hyperliquid_all_perp_metas(normalized_dexes)
            if metas_by_dex is not None:
                loaded_fresh[0] = True
                return {
                    norm_dex: self._extract_hyperliquid_dex_coins(norm_dex, meta)
                    for norm_dex, meta in metas_by_dex.items()
                }
            semaphore = asyncio.Semaphore(HYPERLIQUID_META_CONCURRENCY)

            async def _fetch_one(target_dex: str) -> tuple[str, dict[str, tuple[str, str]]]:
                async with semaphore:
                    meta, _ = await self._fetch_hyperliquid_meta_contexts(target_dex)
                    return target_dex, self._extract_hyperliquid_dex_coins(target_dex, meta)

            pairs = await asyncio.gather(*(_fetch_one(d) for d in normalized_dexes))
            loaded_fresh[0] = True
            return dict(pairs)

        if self._can_use_shared_http_cache():
            assert self._shared_cache is not None
            batch_key = ("hl_all_dex_coins", tuple(normalized_dexes))
            if force_refresh:
                for norm_dex in normalized_dexes:
                    self._hyperliquid_meta_contexts_by_dex.pop(norm_dex, None)
                    self._hyperliquid_coins_fresh_at.pop(norm_dex, None)
                # force_refresh 先尝试拉新，成功后再覆盖共享缓存，避免 429 时误毁有效旧缓存
                coins_by_dex = await _load_all_coins_map()
                self._shared_cache.put(batch_key, HYPERLIQUID_COINS_CACHE_TTL_SECONDS, coins_by_dex)
            else:
                coins_by_dex = await self._shared_cache.get_or_load(
                    batch_key,
                    HYPERLIQUID_COINS_CACHE_TTL_SECONDS,
                    _load_all_coins_map,
                    max_stale_on_error_seconds=HYPERLIQUID_MARKETS_STALE_ON_ERROR_SECONDS,
                )
            now_mono = monotonic()
            for norm_dex, coins in coins_by_dex.items():
                self._replace_hyperliquid_dex_coins_local(norm_dex, coins, mark_fresh=loaded_fresh[0])
                if loaded_fresh[0]:
                    self._hyperliquid_upstream_fetched_at[norm_dex] = now_mono
                    # 仅在本次确实从上游拉到新鲜数据时回填单 DEX 键，绝不把 stale 兜底洗成 900s 新鲜缓存
                    self._shared_cache.put(
                        ("hl_dex_coins", norm_dex),
                        HYPERLIQUID_COINS_CACHE_TTL_SECONDS,
                        coins,
                    )
            return

        coins_by_dex = await _load_all_coins_map()
        now_mono = monotonic()
        for norm_dex, coins in coins_by_dex.items():
            self._replace_hyperliquid_dex_coins_local(norm_dex, coins, mark_fresh=True)
            self._hyperliquid_upstream_fetched_at[norm_dex] = now_mono

    async def list_hyperliquid_markets(self) -> list[HyperliquidDexMarket]:
        async def _build_markets() -> list[HyperliquidDexMarket]:
            dex_names = await self._fetch_hyperliquid_dex_names()
            metas_by_dex = await self._try_fetch_hyperliquid_all_perp_metas(dex_names)
            if metas_by_dex is not None:
                meta_pairs = [
                    (dex, metas_by_dex[_hyperliquid_api_dex(dex)])
                    for dex in dex_names
                ]
                all_coins_by_dex: dict[str, dict[str, tuple[str, str]]] = {}
                for dex, meta in meta_pairs:
                    norm_dex = _hyperliquid_api_dex(dex)
                    all_coins_by_dex[norm_dex] = self._record_hyperliquid_dex_coins(dex, meta)
                if self._can_use_shared_http_cache():
                    assert self._shared_cache is not None
                    self._shared_cache.put(
                        ("hl_all_dex_coins", tuple(_hyperliquid_api_dex(d) for d in dex_names)),
                        HYPERLIQUID_COINS_CACHE_TTL_SECONDS,
                        all_coins_by_dex,
                    )
            else:
                semaphore = asyncio.Semaphore(HYPERLIQUID_META_CONCURRENCY)

                async def _fetch_limited(target_dex: str) -> tuple[dict[str, Any], list[Any]]:
                    async with semaphore:
                        return await self._fetch_hyperliquid_meta_contexts(target_dex)

                meta_results = await asyncio.gather(
                    *(_fetch_limited(dex) for dex in dex_names)
                )
                meta_pairs = [
                    (dex, meta) for dex, (meta, _) in zip(dex_names, meta_results, strict=True)
                ]
            markets: list[HyperliquidDexMarket] = []
            for dex, meta in meta_pairs:
                assets: list[HyperliquidMarketAsset] = []
                for asset in meta.get("universe", []):
                    if not isinstance(asset, dict):
                        continue
                    raw_symbol = str(asset.get("name", "")).strip()
                    if not raw_symbol:
                        continue
                    base = _hyperliquid_base_from_raw(raw_symbol).upper()
                    try:
                        symbol = normalize_pair_spread_symbol(base)
                    except ValueError:
                        continue
                    assets.append(
                        HyperliquidMarketAsset(
                            raw_symbol=raw_symbol,
                            symbol=symbol,
                            base=base,
                            delisted=bool(asset.get("isDelisted", False)),
                        )
                    )
                markets.append(
                    HyperliquidDexMarket(
                        dex=_hyperliquid_public_dex(dex),
                        full_name=self._hyperliquid_dex_details.get(
                            dex,
                            "Hyperliquid 主站" if not dex else dex,
                        ),
                        assets=assets,
                    )
                )
            return markets

        if self._can_use_shared_http_cache():
            assert self._shared_cache is not None
            cached_markets = await self._shared_cache.get_or_load(
                ("hl_markets_list",),
                HYPERLIQUID_MARKETS_CACHE_TTL_SECONDS,
                _build_markets,
                max_stale_on_error_seconds=HYPERLIQUID_MARKETS_STALE_ON_ERROR_SECONDS,
            )
            return [market.model_copy(deep=True) for market in cached_markets]

        return await _build_markets()

    @staticmethod
    def _extract_hyperliquid_dex_coins(
        dex: str,
        meta: dict[str, Any],
    ) -> dict[str, tuple[str, str]]:
        coins: dict[str, tuple[str, str]] = {}
        for asset in meta.get("universe", []):
            if not isinstance(asset, dict) or asset.get("isDelisted") is True:
                continue
            raw_coin = str(asset.get("name", "")).strip()
            if not raw_coin:
                continue
            resolved = (raw_coin, dex)
            coins[raw_coin.upper()] = resolved
            coins[_hyperliquid_base_from_raw(raw_coin).upper()] = resolved
        return coins

    async def _fetch_hyperliquid_meta_contexts(self, dex: str = "") -> tuple[dict[str, Any], list[Any]]:
        normalized_dex = _hyperliquid_api_dex(dex)
        if normalized_dex in self._hyperliquid_meta_contexts_by_dex:
            return self._hyperliquid_meta_contexts_by_dex[normalized_dex]

        task = self._hyperliquid_meta_tasks_by_dex.get(normalized_dex)
        if task is None:
            async def _run() -> tuple[dict[str, Any], list[Any]]:
                body: dict[str, Any] = {"type": "metaAndAssetCtxs"}
                if normalized_dex:
                    body["dex"] = normalized_dex
                payload = await self._post_json("https://api.hyperliquid.xyz/info", body)
                if not isinstance(payload, list) or len(payload) < 2:
                    raise RuntimeError("unexpected hyperliquid metaAndAssetCtxs payload")
                meta = payload[0] if isinstance(payload[0], dict) else {}
                contexts = payload[1] if isinstance(payload[1], list) else []
                self._hyperliquid_meta_contexts_by_dex[normalized_dex] = (meta, contexts)
                coins = self._extract_hyperliquid_dex_coins(normalized_dex, meta)
                self._replace_hyperliquid_dex_coins_local(normalized_dex, coins, mark_fresh=True)
                self._hyperliquid_upstream_fetched_at[normalized_dex] = monotonic()
                if self._can_use_shared_http_cache():
                    assert self._shared_cache is not None
                    self._shared_cache.put(
                        ("hl_dex_coins", normalized_dex),
                        HYPERLIQUID_COINS_CACHE_TTL_SECONDS,
                        coins,
                    )
                return meta, contexts

            task = asyncio.create_task(_run())
            self._hyperliquid_meta_tasks_by_dex[normalized_dex] = task

            def _cleanup(done: asyncio.Task[tuple[dict[str, Any], list[Any]]]) -> None:
                if self._hyperliquid_meta_tasks_by_dex.get(normalized_dex) is done:
                    self._hyperliquid_meta_tasks_by_dex.pop(normalized_dex, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)

        return await asyncio.shield(task)

    async def _ensure_hyperliquid_dex_coins(
        self,
        dex: str,
        *,
        force_refresh: bool = False,
    ) -> None:
        normalized_dex = _hyperliquid_api_dex(dex)
        if not force_refresh and not self._can_use_shared_http_cache() and self._is_hyperliquid_dex_coins_fresh_local(normalized_dex):
            return
        if self._can_use_shared_http_cache():
            assert self._shared_cache is not None
            cache_key = ("hl_dex_coins", normalized_dex)
            if force_refresh:
                self._shared_cache.invalidate(cache_key)
                self._hyperliquid_meta_contexts_by_dex.pop(normalized_dex, None)
                self._hyperliquid_coins_fresh_at.pop(normalized_dex, None)

            async def _load_coins() -> dict[str, tuple[str, str]]:
                meta, _ = await self._fetch_hyperliquid_meta_contexts(normalized_dex)
                return self._extract_hyperliquid_dex_coins(normalized_dex, meta)

            coins = await self._shared_cache.get_or_load(
                cache_key,
                HYPERLIQUID_COINS_CACHE_TTL_SECONDS,
                _load_coins,
                max_stale_on_error_seconds=HYPERLIQUID_MARKETS_STALE_ON_ERROR_SECONDS,
            )
            self._replace_hyperliquid_dex_coins_local(normalized_dex, coins, mark_fresh=True)
            return

        await self._fetch_hyperliquid_meta_contexts(normalized_dex)

    async def _resolve_hyperliquid_coin(
        self,
        symbol: str,
        *,
        dex: str | None = None,
    ) -> tuple[str, str]:
        requested = symbol.strip().upper()
        embedded_dex: str | None = None
        if ":" in requested:
            embedded_dex, requested = requested.split(":", 1)
            embedded_dex = normalize_hyperliquid_dex(embedded_dex)
            requested = requested.strip()
        selected_dex = normalize_hyperliquid_dex(dex)
        if embedded_dex and selected_dex is not None and embedded_dex != selected_dex:
            raise RuntimeError(
                f"hyperliquid symbol DEX {embedded_dex} conflicts with selected DEX {selected_dex}"
            )
        requested_dex_label = selected_dex if selected_dex is not None else embedded_dex
        requested_dex = (
            _hyperliquid_api_dex(requested_dex_label)
            if requested_dex_label is not None
            else None
        )
        requested_coin = _hyperliquid_coin(requested).upper()

        if requested_dex is not None:
            was_upstream_recent = self._fetched_upstream_recently(requested_dex)
            await self._ensure_hyperliquid_dex_coins(requested_dex)
            resolved = self._hyperliquid_coin_by_base.get((requested_dex, requested_coin))
            if (
                resolved is None
                and self._can_use_shared_http_cache()
                and not was_upstream_recent
                and not self._fetched_upstream_recently(requested_dex)
            ):
                await self._ensure_hyperliquid_dex_coins(requested_dex, force_refresh=True)
                resolved = self._hyperliquid_coin_by_base.get((requested_dex, requested_coin))
            if resolved is not None:
                return resolved
            raise RuntimeError(
                f"hyperliquid symbol not found on DEX {requested_dex_label}: {requested_coin}"
            )

        dex_names = await self._fetch_hyperliquid_dex_names()
        had_all_upstream_recent = all(
            self._fetched_upstream_recently(d)
            for d in dex_names
        )
        await self._ensure_all_hyperliquid_dex_coins(dex_names)
        matches: list[tuple[str, str]] = []
        for candidate_dex in dex_names:
            resolved = self._hyperliquid_coin_by_base.get((candidate_dex, requested_coin))
            if resolved is not None and resolved not in matches:
                matches.append(resolved)

        if (
            not matches
            and self._can_use_shared_http_cache()
            and not had_all_upstream_recent
            and any(not self._fetched_upstream_recently(d) for d in dex_names)
        ):
            assert self._shared_cache is not None
            self._shared_cache.invalidate(("hl_perp_dexs",))
            self._hyperliquid_dex_names = None
            dex_names = await self._fetch_hyperliquid_dex_names()
            await self._ensure_all_hyperliquid_dex_coins(dex_names, force_refresh=True)
            for candidate_dex in dex_names:
                resolved = self._hyperliquid_coin_by_base.get((candidate_dex, requested_coin))
                if resolved is not None and resolved not in matches:
                    matches.append(resolved)

        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            dex_labels = "、".join(dex_name or "主站" for _, dex_name in matches)
            raise RuntimeError(
                f"hyperliquid symbol {requested_coin} 同时存在于多个 perp DEX（{dex_labels}），请先选择 DEX"
            )
        raise RuntimeError(f"hyperliquid symbol not found: {symbol}")

    async def resolve_default_hyperliquid_dex(self, symbol: str) -> str:
        """解析卡片未显式指定 HlDex 时的默认 Hyperliquid DEX（main -> xyz -> 唯一非下架子 DEX）。"""
        try:
            requested = symbol.strip().upper()
            if ":" in requested:
                embedded_dex, requested = requested.split(":", 1)
                normalized_embedded = normalize_hyperliquid_dex(embedded_dex)
                if normalized_embedded is not None:
                    return normalized_embedded
            normalized_symbol = normalize_pair_spread_symbol(requested)
            requested_coin = _hyperliquid_coin(normalized_symbol).upper()

            await self._ensure_hyperliquid_dex_coins("")
            if ("", requested_coin) in self._hyperliquid_coin_by_base:
                return HYPERLIQUID_MAIN_DEX

            dex_names = await self._fetch_hyperliquid_dex_names()
            if "xyz" in dex_names:
                await self._ensure_hyperliquid_dex_coins("xyz")
                if ("xyz", requested_coin) in self._hyperliquid_coin_by_base:
                    return "xyz"

            had_all_upstream_recent = all(
                self._fetched_upstream_recently(d)
                for d in dex_names
            )
            await self._ensure_all_hyperliquid_dex_coins(dex_names)
            matched_dexes = [
                _hyperliquid_public_dex(candidate_dex)
                for candidate_dex in dex_names
                if (candidate_dex.strip().lower(), requested_coin) in self._hyperliquid_coin_by_base
            ]
            if (
                not matched_dexes
                and self._can_use_shared_http_cache()
                and not had_all_upstream_recent
                and any(not self._fetched_upstream_recently(d) for d in dex_names)
            ):
                assert self._shared_cache is not None
                self._shared_cache.invalidate(("hl_perp_dexs",))
                self._hyperliquid_dex_names = None
                dex_names = await self._fetch_hyperliquid_dex_names()
                await self._ensure_all_hyperliquid_dex_coins(dex_names, force_refresh=True)
                matched_dexes = [
                    _hyperliquid_public_dex(candidate_dex)
                    for candidate_dex in dex_names
                    if (candidate_dex.strip().lower(), requested_coin) in self._hyperliquid_coin_by_base
                ]
        except Exception as exc:  # keep query failures in the API's 502 path.
            raise PairSpreadQueryError(f"Hyperliquid DEX 解析失败: {exc}") from exc

        if not matched_dexes or HYPERLIQUID_MAIN_DEX in matched_dexes:
            return HYPERLIQUID_MAIN_DEX
        if "xyz" in matched_dexes:
            return "xyz"
        unique_dexes = set(matched_dexes)
        if len(unique_dexes) == 1:
            return next(iter(unique_dexes))
        return HYPERLIQUID_MAIN_DEX

    def _index_hyperliquid_meta_coins(self, dex: str, meta: dict[str, Any]) -> None:
        for asset in meta.get("universe", []):
            if not isinstance(asset, dict):
                continue
            if asset.get("isDelisted") is True:
                continue
            raw_coin = str(asset.get("name", "")).strip()
            if not raw_coin:
                continue
            resolved = (raw_coin, dex)
            normalized_dex = dex.strip().lower()
            self._hyperliquid_coin_by_base[(normalized_dex, raw_coin.upper())] = resolved
            self._hyperliquid_coin_by_base[
                (normalized_dex, _hyperliquid_base_from_raw(raw_coin).upper())
            ] = resolved

    async def _require_hyperliquid_coin(self, symbol: str, *, dex: str | None = None) -> str:
        if dex:
            raw_coin, _ = await self._resolve_hyperliquid_coin(symbol, dex=dex)
        else:
            raw_coin, _ = await self._resolve_hyperliquid_coin(symbol)
        if not raw_coin:
            raise RuntimeError(f"hyperliquid symbol not found: {symbol}")
        return raw_coin

    async def _fetch_binance_like_funding(
        self, base_url: str, exchange: str, symbol: str, start: datetime, end: datetime,
    ) -> list[PairSpreadFundingPoint]:
        async def page(cursor: int, number: int) -> list[dict[str, Any]]:
            return await self._get_json(
                f"{base_url}/fapi/v1/fundingRate?symbol={_compact_symbol(symbol)}"
                f"&startTime={cursor}&endTime={_to_ms(end)}&limit=1000"
            )

        return await collect_funding_pages(
            page, lambda row: parse_datetime_ms(row.get("fundingTime")),
            lambda row: _funding_point(exchange, symbol,
                parse_datetime_ms(row.get("fundingTime")), parse_float(row.get("fundingRate"))),
            start=start, end=end, limit=1000, direction="forward",
        )

    async def _fetch_okx_funding(
        self, symbol: str, start: datetime, end: datetime,
    ) -> list[PairSpreadFundingPoint]:
        async def page(cursor: int, number: int) -> list[dict[str, Any]]:
            payload = await self._get_json(
                "https://www.okx.com/api/v5/public/funding-rate-history"
                f"?instId={_okx_inst_id(symbol)}&after={cursor + 1}&limit=100"
            )
            if payload.get("code", "0") != "0":
                raise RuntimeError(f"OKX funding history: {payload.get('msg', 'API error')}")
            return payload["data"]

        return await collect_funding_pages(
            page, lambda row: parse_datetime_ms(row.get("fundingTime")),
            # fundingRate is predicted; only realizedRate represents settlement.
            lambda row: _funding_point("okx", symbol,
                parse_datetime_ms(row.get("fundingTime")), parse_float(row.get("realizedRate"))),
            start=start, end=end, limit=100,
        )

    async def _fetch_bybit_funding(
        self, symbol: str, start: datetime, end: datetime,
    ) -> list[PairSpreadFundingPoint]:
        async def page(cursor: int, number: int) -> list[dict[str, Any]]:
            payload = await self._get_json(
                "https://api.bybit.com/v5/market/funding/history"
                f"?category=linear&symbol={_compact_symbol(symbol)}"
                f"&startTime={_to_ms(start)}&endTime={cursor}&limit=200"
            )
            if payload.get("retCode", 0) != 0:
                raise RuntimeError(f"Bybit funding history: {payload.get('retMsg', 'API error')}")
            return payload["result"]["list"]

        return await collect_funding_pages(
            page, lambda row: parse_datetime_ms(row.get("fundingRateTimestamp")),
            lambda row: _funding_point("bybit", symbol,
                parse_datetime_ms(row.get("fundingRateTimestamp")), parse_float(row.get("fundingRate"))),
            start=start, end=end, limit=200,
        )

    async def _fetch_gate_funding(
        self, symbol: str, start: datetime, end: datetime,
    ) -> list[PairSpreadFundingPoint]:
        async def page(cursor: int, number: int) -> list[dict[str, Any]]:
            return await self._get_json(
                "https://api.gateio.ws/api/v4/futures/usdt/funding_rate"
                f"?contract={_gate_contract(symbol)}&from={int(start.timestamp())}"
                f"&to={cursor // 1000}&limit=1000"
            )

        def timestamp(row: dict[str, Any]) -> datetime | None:
            return (parse_datetime_seconds(row.get("t"))
                    or parse_datetime_seconds(row.get("time"))
                    or parse_datetime_ms(row.get("funding_time")))

        def parse(row: dict[str, Any]) -> PairSpreadFundingPoint | None:
            rate = next((row[key] for key in ("r", "rate", "funding_rate")
                         if row.get(key) is not None), None)
            return _funding_point("gate", symbol, timestamp(row), parse_float(rate))

        return await collect_funding_pages(page, timestamp, parse, start=start, end=end, limit=1000)

    async def _fetch_bitget_funding(
        self, symbol: str, start: datetime, end: datetime,
    ) -> list[PairSpreadFundingPoint]:
        async def page(cursor: int, number: int) -> list[dict[str, Any]]:
            payload = await self._get_json(
                "https://api.bitget.com/api/v2/mix/market/history-fund-rate"
                f"?symbol={_compact_symbol(symbol)}&productType=USDT-FUTURES"
                f"&pageSize=100&pageNo={number}"
            )
            if payload.get("code", "00000") != "00000":
                raise RuntimeError(f"Bitget funding history: {payload.get('msg', 'API error')}")
            return payload["data"]

        def timestamp(row: dict[str, Any]) -> datetime | None:
            return parse_datetime_ms(row.get("fundingTime") or row.get("settleTime"))

        return await collect_funding_pages(
            page, timestamp,
            lambda row: _funding_point("bitget", symbol, timestamp(row), parse_float(row.get("fundingRate"))),
            start=start, end=end, limit=100, page_numbered=True,
        )

    async def _fetch_hyperliquid_funding(
        self, symbol: str, start: datetime, end: datetime, *, dex: str | None = None,
    ) -> list[PairSpreadFundingPoint]:
        raw_coin, resolved_dex = await self._resolve_hyperliquid_coin(symbol, dex=dex)

        async def page(cursor: int, number: int) -> list[dict[str, Any]]:
            return await self._post_json(
                "https://api.hyperliquid.xyz/info",
                {"type": "fundingHistory", "coin": raw_coin,
                 "startTime": cursor, "endTime": _to_ms(end)},
            )

        return await collect_funding_pages(
            page, lambda row: parse_datetime_ms(row.get("time")),
            lambda row: _funding_point("hyperliquid", symbol,
                parse_datetime_ms(row.get("time")), parse_float(row.get("fundingRate")),
                dex=_hyperliquid_public_dex(resolved_dex)),
            start=start, end=end, limit=500, direction="forward",
        )


def _exception_text(exc: BaseException | None) -> str:
    if exc is None:
        return "unknown error"
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        reason = exc.response.reason_phrase or "HTTP error"
        return f"HTTP {status_code} {reason}"
    text = str(exc).strip()
    return f"{exc.__class__.__name__}: {text}" if text else exc.__class__.__name__


def _endpoint_label(url: str) -> str:
    parsed = urlsplit(url)
    if not parsed.netloc:
        return url
    return f"{parsed.netloc}{parsed.path}"


def _market_data_error_text(exchange: str, exc: BaseException) -> str:
    text = _exception_text(exc)
    if exchange == "hyperliquid" and "HTTP 500" in text:
        return "Hyperliquid 接口返回 HTTP 500，可能是该合约未上线、名称不匹配，或接口临时异常"
    return text


def _array_value(row: list[Any], index: int | None) -> Any:
    if index is None or len(row) <= index:
        return None
    return row[index]


def _dict_value(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row:
            return row.get(key)
    return None


def _volume_usdt_from_values(
    close: float,
    quote_volume_value: Any,
    base_volume_value: Any,
) -> float | None:
    quote_volume = _nonnegative(parse_float(quote_volume_value))
    if quote_volume is not None:
        return quote_volume
    base_volume = _nonnegative(parse_float(base_volume_value))
    if base_volume is None:
        return None
    return base_volume * close


def _parse_array_kline(
    row: list[Any],
    time_index: int,
    close_index: int,
    quote_volume_index: int | None = None,
    base_volume_index: int | None = None,
) -> PairSpreadKlinePoint | None:
    if len(row) <= max(time_index, close_index):
        return None
    bucket_at = _bucket_datetime_ms(row[time_index])
    close = _positive(parse_float(row[close_index]))
    if bucket_at is None or close is None:
        return None
    return PairSpreadKlinePoint(
        bucket_at=bucket_at,
        close=close,
        volume_usdt=_volume_usdt_from_values(
            close,
            _array_value(row, quote_volume_index),
            _array_value(row, base_volume_index),
        ),
    )


def _parse_dict_kline(
    row: dict[str, Any],
    time_keys: tuple[str, ...],
    close_keys: tuple[str, ...],
    quote_volume_keys: tuple[str, ...] = (),
    base_volume_keys: tuple[str, ...] = (),
) -> PairSpreadKlinePoint | None:
    bucket_at: datetime | None = None
    for key in time_keys:
        if key in row:
            bucket_at = _bucket_datetime_ms(row.get(key))
            if bucket_at is not None:
                break
    close: float | None = None
    for key in close_keys:
        if key in row:
            close = _positive(parse_float(row.get(key)))
            if close is not None:
                break
    if bucket_at is None or close is None:
        return None
    return PairSpreadKlinePoint(
        bucket_at=bucket_at,
        close=close,
        volume_usdt=_volume_usdt_from_values(
            close,
            _dict_value(row, quote_volume_keys),
            _dict_value(row, base_volume_keys),
        ),
    )


def _parse_gate_kline(row: dict[str, Any] | list[Any]) -> PairSpreadKlinePoint | None:
    if isinstance(row, list):
        if len(row) >= 5:
            return _parse_array_kline(row, 0, 4)
        return None
    bucket_at = (
        _bucket_datetime_seconds(row.get("t"))
        or _bucket_datetime_seconds(row.get("time"))
        or _bucket_datetime_ms(row.get("timestamp"))
    )
    close = _positive(parse_float(row.get("c") or row.get("close")))
    if bucket_at is None or close is None:
        return None
    return PairSpreadKlinePoint(
        bucket_at=bucket_at,
        close=close,
        volume_usdt=_volume_usdt_from_values(
            close,
            _dict_value(row, ("sum", "quote_volume", "quoteVolume", "amount", "turnover")),
            _dict_value(row, ("v", "volume", "base_volume", "baseVolume")),
        ),
    )


def _parse_gate_spot_kline(row: dict[str, Any] | list[Any]) -> PairSpreadKlinePoint | None:
    if isinstance(row, list):
        if len(row) >= 3:
            bucket_at = _bucket_datetime_seconds(row[0]) or _bucket_datetime_ms(row[0])
            close = _positive(parse_float(row[2]))
            if bucket_at is not None and close is not None:
                return PairSpreadKlinePoint(
                    bucket_at=bucket_at,
                    close=close,
                    volume_usdt=_volume_usdt_from_values(
                        close,
                        _array_value(row, 1),
                        _array_value(row, 6),
                    ),
                )
        return None
    bucket_at = (
        _bucket_datetime_seconds(row.get("t"))
        or _bucket_datetime_seconds(row.get("time"))
        or _bucket_datetime_ms(row.get("timestamp"))
    )
    close = _positive(parse_float(row.get("c") or row.get("close")))
    if bucket_at is None or close is None:
        return None
    return PairSpreadKlinePoint(
        bucket_at=bucket_at,
        close=close,
        volume_usdt=_volume_usdt_from_values(
            close,
            _dict_value(row, ("quote_volume", "quoteVolume", "amount", "sum", "turnover")),
            _dict_value(row, ("v", "volume", "base_volume", "baseVolume")),
        ),
    )


def _first_row(rows: Any) -> dict[str, Any]:
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        return rows[0]
    return {}


def _payload_data_row(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data", {})
    if isinstance(data, list):
        return _first_row(data)
    if isinstance(data, dict):
        return data
    return {}


def _payload_data_latest_row(payload: Any, *timestamp_keys: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data", {})
    if isinstance(data, dict):
        return data
    if not isinstance(data, list):
        return {}
    rows = [row for row in data if isinstance(row, dict)]
    if not rows:
        return {}
    if not timestamp_keys:
        return rows[-1]
    return max(rows, key=lambda row: max((parse_float(row.get(key)) or 0 for key in timestamp_keys), default=0))


def _okx_rubik_latest_ratio(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    rows = payload.get("data", [])
    if not isinstance(rows, list):
        return None
    latest_time: float | None = None
    latest_ratio: float | None = None
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        row_time = parse_float(row[0])
        row_ratio = _nonnegative(parse_float(row[1]))
        if row_ratio is None:
            continue
        if latest_time is None or (row_time is not None and row_time > latest_time):
            latest_time = row_time
            latest_ratio = row_ratio
    return latest_ratio


def _current_leg(
    *,
    exchange: str,
    symbol: str,
    market_type: MarketType = MarketType.FUTURE,
    dex: str | None = None,
    raw_symbol: str,
    bid_price: float | None,
    ask_price: float | None,
    mark_price: float | None,
    index_price: float | None,
    mid_price: float | None,
    last_price: float | None,
    funding_rate_pct: float | None,
    funding_next_rate_pct: float | None,
    funding_next_time: datetime | None,
    contract_size_multiplier: float | None = None,
    data_source: str | None = None,
    upstream_timestamp: datetime | None = None,
    is_estimated: bool = False,
    estimated_fields: list[str] | None = None,
    funding_interval_hours: float | None = None,
    funding_rate_upper_pct: float | None = None,
    funding_rate_lower_pct: float | None = None,
    volume_24h_usdt: float | None = None,
    open_interest_usdt: float | None = None,
    open_interest_contracts: float | None = None,
    long_account_pct: float | None = None,
    short_account_pct: float | None = None,
    long_account_count: float | None = None,
    short_account_count: float | None = None,
    long_short_ratio: float | None = None,
) -> PairSpreadCurrentLeg:
    candidates = (
        (mid_price, PairSpreadPriceField.MID_PRICE),
        (mark_price, PairSpreadPriceField.MARK_PRICE),
        (index_price, PairSpreadPriceField.INDEX_PRICE),
        (last_price, PairSpreadPriceField.LAST_PRICE),
    )
    for value, field in candidates:
        resolved = _positive(value)
        if resolved is not None:
            return PairSpreadCurrentLeg(
                exchange=exchange,
                symbol=(
                    normalize_binance_alpha_symbol(symbol)
                    if exchange == "binance_alpha"
                    else _compact_symbol(symbol)
                ),
                market_type=market_type,
                dex=dex,
                raw_symbol=raw_symbol,
                contract_size_multiplier=contract_size_multiplier,
                data_source=data_source,
                upstream_timestamp=upstream_timestamp,
                is_estimated=is_estimated,
                estimated_fields=estimated_fields or [],
                estimated_taker_fee_pct=0.1 if market_type == MarketType.SPOT else 0.05,
                fee_is_estimated=True,
                price=resolved,
                price_field=field,
                bid_price=_positive(bid_price),
                ask_price=_positive(ask_price),
                mark_price=mark_price,
                index_price=index_price,
                mid_price=mid_price,
                last_price=last_price,
                volume_24h_usdt=_nonnegative(volume_24h_usdt),
                open_interest_usdt=_nonnegative(open_interest_usdt),
                open_interest_contracts=_nonnegative(open_interest_contracts),
                long_account_pct=_account_ratio_to_pct(long_account_pct),
                short_account_pct=_account_ratio_to_pct(short_account_pct),
                long_account_count=_nonnegative(long_account_count),
                short_account_count=_nonnegative(short_account_count),
                long_short_ratio=_nonnegative(long_short_ratio)
                or _long_short_ratio(long_account_pct, short_account_pct)
                or _long_short_ratio(long_account_count, short_account_count),
                funding_rate_pct=funding_rate_pct,
                funding_next_rate_pct=funding_next_rate_pct,
                funding_next_time=funding_next_time,
                funding_interval_hours=funding_interval_hours,
                funding_rate_upper_pct=funding_rate_upper_pct,
                funding_rate_lower_pct=funding_rate_lower_pct,
                timestamp=utc_now(),
            )
    raise RuntimeError(f"no usable current price for {exchange}:{symbol}")


def _scale_current_leg(leg: PairSpreadCurrentLeg, divisor: float) -> PairSpreadCurrentLeg:
    if divisor == 1:
        return leg

    def scale(value: float | None) -> float | None:
        return value / divisor if value is not None else None

    return leg.model_copy(
        update={
            "price": leg.price / divisor,
            "bid_price": scale(leg.bid_price),
            "ask_price": scale(leg.ask_price),
            "mark_price": scale(leg.mark_price),
            "index_price": scale(leg.index_price),
            "mid_price": scale(leg.mid_price),
            "last_price": scale(leg.last_price),
        }
    )


def _scale_current_leg_by_factor(leg: PairSpreadCurrentLeg, factor: float) -> PairSpreadCurrentLeg:
    if factor <= 0:
        raise ValueError("price multiplier must be positive")
    if factor == 1:
        return leg

    def scale(value: float | None) -> float | None:
        return value * factor if value is not None else None

    return leg.model_copy(
        update={
            "price": leg.price * factor,
            "bid_price": scale(leg.bid_price),
            "ask_price": scale(leg.ask_price),
            "mark_price": scale(leg.mark_price),
            "index_price": scale(leg.index_price),
            "mid_price": scale(leg.mid_price),
            "last_price": scale(leg.last_price),
        }
    )


def _funding_point(
    exchange: str,
    symbol: str,
    funding_time: datetime | None,
    funding_rate: float | None,
    *,
    dex: str | None = None,
) -> PairSpreadFundingPoint | None:
    if funding_time is None or funding_rate is None or not isfinite(funding_rate):
        return None
    return PairSpreadFundingPoint(
        exchange=exchange,
        symbol=_compact_symbol(symbol),
        funding_time=funding_time,
        funding_rate_pct=funding_rate * 100,
        dex=dex,
    )

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo

from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity
from app.services.market_labels import is_bitget_rtoken_spot

US_STOCK_TIMEZONE = ZoneInfo("America/New_York")
US_STOCK_OPEN = time(9, 30)
US_STOCK_REGULAR_CLOSE = time(16, 0)
US_STOCK_EARLY_CLOSE = time(13, 0)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    actual = date(year, month, day)
    if actual.weekday() == 5:
        return actual - timedelta(days=1)
    if actual.weekday() == 6:
        return actual + timedelta(days=1)
    return actual


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    first = date(year, month, 1)
    days_until_weekday = (weekday - first.weekday()) % 7
    return first + timedelta(days=days_until_weekday + (occurrence - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)
    last = next_month - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter_sunday(year: int) -> date:
    # Gregorian computus for the Good Friday exchange holiday.
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _us_stock_holidays(year: int) -> set[date]:
    holidays = {
        _observed_fixed_holiday(year, 1, 1),
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Washington's Birthday
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed_fixed_holiday(year, 7, 4),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving Day
        _observed_fixed_holiday(year, 12, 25),
    }
    if year >= 2022:
        holidays.add(_observed_fixed_holiday(year, 6, 19))  # Juneteenth
    return holidays


def _holiday_dates_around(local_date: date) -> set[date]:
    dates: set[date] = set()
    for year in (local_date.year - 1, local_date.year, local_date.year + 1):
        dates.update(_us_stock_holidays(year))
    return dates


def _previous_trading_day(day: date, holidays: set[date]) -> date:
    candidate = day - timedelta(days=1)
    while candidate.weekday() >= 5 or candidate in holidays:
        candidate -= timedelta(days=1)
    return candidate


def _early_close_dates(local_date: date, holidays: set[date]) -> set[date]:
    """Huice v2.3 m02 修复：仅当 7/4 落在周二~周五时 7/3 为半日市（2026-07-02 恢复全日市），不回退到周四。"""
    from app.services.huice_v23.m02_tradfi_calendar_and_session_reset import nyse_early_close_dates

    _ = holidays
    return nyse_early_close_dates(local_date.year)


@lru_cache(maxsize=128)
def us_stock_session_close(local_date: date) -> time | None:
    # The calendar result is immutable and depends only on the date. Cache it,
    # not the time-sensitive open/closed decision made by callers below.
    holidays = _holiday_dates_around(local_date)
    if local_date.weekday() >= 5 or local_date in holidays:
        return None
    if local_date in _early_close_dates(local_date, holidays):
        return US_STOCK_EARLY_CLOSE
    return US_STOCK_REGULAR_CLOSE


def is_us_stock_market_open(at: datetime | None = None) -> bool:
    current = _as_utc(at or datetime.now(UTC)).astimezone(US_STOCK_TIMEZONE)
    session_close = us_stock_session_close(current.date())
    if session_close is None:
        return False
    current_time = current.time().replace(tzinfo=None)
    return US_STOCK_OPEN <= current_time < session_close


def is_bitget_rtoken_spot_open(
    exchange: str,
    market_type: MarketType | str,
    raw_symbol: str | None,
    canonical_symbol: str | None,
    at: datetime | None = None,
) -> bool:
    if not is_bitget_rtoken_spot(exchange, market_type, raw_symbol, canonical_symbol):
        return True
    return is_us_stock_market_open(at)


def _is_commodity_fx_session_open(dt_utc: datetime) -> bool:
    """CME/LBMA 24/5 贵金属与外汇时段：周日 22:00 UTC 开盘至周五 21:00 UTC 收盘，剔除每日 21:00-22:00 UTC 维护窗。"""
    wd = dt_utc.weekday()  # Mon=0 .. Sun=6
    hr = dt_utc.hour
    if wd == 5:  # Saturday closed
        return False
    if wd == 6:  # Sunday opens 22:00 UTC
        return hr >= 22
    if wd == 4 and hr >= 21:  # Friday closes 21:00 UTC
        return False
    return hr != 21  # Mon-Thu 21:00-22:00 UTC daily maintenance


def is_tradfi_symbol_session_open(
    symbol: str,
    at: datetime | None = None,
    *,
    close_buffer_min: int = 30,
    idx_range_60m_bp: float | None = None,
) -> tuple[bool, str | None]:
    """Huice v2.3 m02 全 8 所 TradFi / 大宗 24x5 / KRX / TSE / HKEX / A股 时段判定（非 TradFi 恒返 True, None）。"""
    from app.services.huice_v23.bundle_loader import get_operational_pools, strip_quote_base
    from app.services.huice_v23.m02_tradfi_calendar_and_session_reset import (
        is_krx_or_tse_open,
        is_tradfi_us_rth_open,
    )

    base = strip_quote_base(symbol)
    if not base:
        return True, None
    pools = get_operational_pools()
    dt_utc = _as_utc(at or datetime.now(UTC))
    if base in pools.commodity_fx_symbols:
        if not _is_commodity_fx_session_open(dt_utc):
            return False, "TRADFI_COMMODITY_FX_CLOSED"
        return True, None
    if base in pools.krx_symbols:
        if not is_krx_or_tse_open(dt_utc, "KRX", close_buffer_min=close_buffer_min, idx_range_60m_bp=idx_range_60m_bp):
            return False, "TRADFI_KRX_CLOSED"
        return True, None
    if base in pools.tse_symbols:
        if not is_krx_or_tse_open(dt_utc, "TSE", close_buffer_min=close_buffer_min, idx_range_60m_bp=idx_range_60m_bp):
            return False, "TRADFI_TSE_CLOSED"
        return True, None
    if base in pools.hkex_symbols:
        if not cn_hk_session_at(dt_utc).hkex_open:
            return False, "TRADFI_HKEX_CLOSED"
        return True, None
    if base in pools.cn_ashare_symbols:
        if not cn_hk_session_at(dt_utc).sse_open:
            return False, "TRADFI_CN_ASHARE_CLOSED"
        return True, None
    if base in pools.tradfi_us_symbols:
        dt_ny = dt_utc.astimezone(US_STOCK_TIMEZONE)
        if us_stock_session_close(dt_ny.date()) is None:
            return False, "TRADFI_US_HOLIDAY_OR_WEEKEND"
        if not is_tradfi_us_rth_open(dt_utc, close_buffer_min=close_buffer_min, idx_range_60m_bp=idx_range_60m_bp):
            return False, "TRADFI_US_RTH_CLOSED"
        return True, None
    return True, None


def is_market_snapshot_tradable(
    snapshot: MarketSnapshot,
    at: datetime | None = None,
) -> bool:
    return is_bitget_rtoken_spot_open(
        snapshot.exchange,
        snapshot.market_type,
        snapshot.raw_symbol,
        snapshot.symbol,
        at,
    )


def is_opportunity_tradable(
    opportunity: Opportunity,
    at: datetime | None = None,
) -> bool:
    return is_bitget_rtoken_spot_open(
        opportunity.buy_exchange,
        opportunity.buy_market_type,
        opportunity.buy_raw_symbol,
        opportunity.symbol,
        at,
    ) and is_bitget_rtoken_spot_open(
        opportunity.sell_exchange,
        opportunity.sell_market_type,
        opportunity.sell_raw_symbol,
        opportunity.symbol,
        at,
    )


CN_HK_TIMEZONE = ZoneInfo("Asia/Shanghai")

# SSE's 2026 calendar and the State Council's 2027 holiday notice.
_SSE_HOLIDAYS = frozenset({
    date(2026, 1, 1), date(2026, 1, 2),
    date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18),
    date(2026, 2, 19), date(2026, 2, 20), date(2026, 2, 23),
    date(2026, 4, 6),
    date(2026, 5, 1), date(2026, 5, 4), date(2026, 5, 5),
    date(2026, 6, 19), date(2026, 9, 25),
    date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5),
    date(2026, 10, 6), date(2026, 10, 7),
    date(2027, 1, 1),
    date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9),
    date(2027, 2, 10), date(2027, 2, 11), date(2027, 2, 12),
    date(2027, 4, 5),
    date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
    date(2027, 6, 9), date(2027, 9, 15),
    date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5),
    date(2027, 10, 6), date(2027, 10, 7),
})

# HKEX securities market circulars CT/075/25 and CT/077/26.
_HKEX_HOLIDAYS = frozenset({
    date(2026, 1, 1),
    date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19),
    date(2026, 4, 3), date(2026, 4, 6), date(2026, 4, 7),
    date(2026, 5, 1), date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 1),
    date(2026, 10, 1), date(2026, 10, 19), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 2, 8), date(2027, 2, 9),
    date(2027, 3, 26), date(2027, 3, 29), date(2027, 4, 5),
    date(2027, 5, 13), date(2027, 6, 9), date(2027, 7, 1),
    date(2027, 9, 16), date(2027, 10, 1), date(2027, 10, 8), date(2027, 12, 27),
})
_HKEX_HALF_DAYS = frozenset({
    date(2026, 2, 16), date(2026, 12, 24), date(2026, 12, 31),
    date(2027, 2, 5), date(2027, 12, 24), date(2027, 12, 31),
})

_SSE_CLOSE = time(15)
_HKEX_CLOSE = time(16, 10)
_HKEX_HALF_DAY_CLOSE = time(12, 10)
_CAPTURE_DURATION = timedelta(minutes=15)
_CnHkPhase = Literal[
    "MARKET_OPEN", "ANCHOR_CAPTURE", "OFF_HOURS_STRICT", "PRE_OPEN_SHADOW", "OPEN_EXIT"
]


@dataclass(frozen=True)
class CnHkSessionWindow:
    now_cst: datetime
    sse_trading_day: bool
    hkex_trading_day: bool
    sse_open: bool
    hkex_open: bool
    phase: _CnHkPhase
    anchor_date_str: str
    anchor_target_cst: datetime
    anchor_kline_close_utc: datetime
    next_reopen_exit_cst: datetime
    next_reopen_hard_deadline_cst: datetime


def parse_date_csv(raw: str) -> frozenset[date]:
    """Read comma-separated YYYY-MM-DD values, skipping malformed entries."""
    dates: set[date] = set()
    for token in raw.split(","):
        token = token.strip()
        try:
            parsed = date.fromisoformat(token)
        except ValueError:
            continue
        if token == parsed.isoformat():
            dates.add(parsed)
    return frozenset(dates)


def _adjacent_cn_hk_trading_day(day: date, common_holidays: frozenset[date], step: int) -> date:
    one_day = timedelta(days=step)
    candidate = day + one_day
    while candidate.weekday() >= 5 or candidate in common_holidays:
        candidate += one_day
    return candidate


def _cn_hk_anchor_target(
    day: date,
    sse_holidays: frozenset[date],
    hkex_holidays: frozenset[date],
    hkex_half_days: frozenset[date],
) -> datetime:
    if day in hkex_holidays:
        target = time(15, 15)
    elif day not in hkex_half_days:
        target = time(16, 15)
    elif day in sse_holidays:
        target = time(12, 15)
    else:
        target = time(15, 15)
    return datetime.combine(day, target, CN_HK_TIMEZONE)


def cn_hk_session_at(
    at: datetime | None = None,
    *,
    sse_extra_holidays: frozenset[date] = frozenset(),
    hkex_extra_holidays: frozenset[date] = frozenset(),
    hkex_extra_half_days: frozenset[date] = frozenset(),
) -> CnHkSessionWindow:
    """Return the close-anchor phase and cash-equity sessions. Naive inputs use UTC."""
    now_cst = _as_utc(at or datetime.now(UTC)).astimezone(CN_HK_TIMEZONE)
    today = now_cst.date()
    clock = now_cst.time()
    sse_holidays = _SSE_HOLIDAYS | sse_extra_holidays
    hkex_holidays = _HKEX_HOLIDAYS | hkex_extra_holidays
    hkex_half_days = _HKEX_HALF_DAYS | hkex_extra_half_days
    common_holidays = sse_holidays & hkex_holidays
    weekday = today.weekday() < 5
    sse_trading_day = weekday and today not in sse_holidays
    hkex_trading_day = weekday and today not in hkex_holidays
    trading_day = sse_trading_day or hkex_trading_day

    # Cash-equity trading sessions include the opening and closing auctions.
    sse_open = sse_trading_day and (
        time(9, 15) <= clock < time(9, 25)
        or time(9, 30) <= clock < time(11, 30)
        or time(13) <= clock < _SSE_CLOSE
    )
    hkex_half_day = today in hkex_half_days
    hkex_morning_close = _HKEX_HALF_DAY_CLOSE if hkex_half_day else time(12)
    hkex_open = hkex_trading_day and (
        time(9) <= clock < hkex_morning_close
        or (not hkex_half_day and time(13) <= clock < _HKEX_CLOSE)
    )

    today_target = (
        _cn_hk_anchor_target(today, sse_holidays, hkex_holidays, hkex_half_days)
        if trading_day else None
    )
    phase: _CnHkPhase
    if today_target is not None and now_cst >= today_target:
        anchor_date = today
        anchor_target = today_target
        reopen_date = _adjacent_cn_hk_trading_day(today, common_holidays, 1)
        phase = (
            "ANCHOR_CAPTURE" if now_cst < anchor_target + _CAPTURE_DURATION
            else "OFF_HOURS_STRICT"
        )
    else:
        anchor_date = _adjacent_cn_hk_trading_day(today, common_holidays, -1)
        anchor_target = _cn_hk_anchor_target(
            anchor_date, sse_holidays, hkex_holidays, hkex_half_days
        )
        reopen_date = today if trading_day else _adjacent_cn_hk_trading_day(
            today, common_holidays, 1
        )
        if not trading_day or clock < time(9):
            phase = "OFF_HOURS_STRICT"
        elif clock < time(9, 25):
            phase = "PRE_OPEN_SHADOW"
        elif time(9, 45) <= clock < time(10):
            phase = "OPEN_EXIT"
        else:
            phase = "MARKET_OPEN"

    return CnHkSessionWindow(
        now_cst=now_cst,
        sse_trading_day=sse_trading_day,
        hkex_trading_day=hkex_trading_day,
        sse_open=sse_open,
        hkex_open=hkex_open,
        phase=phase,
        anchor_date_str=anchor_date.isoformat(),
        anchor_target_cst=anchor_target,
        anchor_kline_close_utc=anchor_target.astimezone(UTC),
        next_reopen_exit_cst=datetime.combine(reopen_date, time(9, 45), CN_HK_TIMEZONE),
        next_reopen_hard_deadline_cst=datetime.combine(reopen_date, time(10), CN_HK_TIMEZONE),
    )

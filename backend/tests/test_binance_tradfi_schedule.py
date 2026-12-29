import asyncio
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from app.exchanges.binance import BinanceAdapter
from app.exchanges.bitget import BitgetAdapter
from app.exchanges.bybit import BybitAdapter
from app.exchanges.okx import OKXAdapter
from app.models.market import MarketSnapshot, MarketType
from app.services.binance_tradfi_schedule import (
    BinanceTradingScheduleCache,
    TradfiSessionInterval,
    parse_binance_trading_schedule,
    resolve_binance_tradfi_regime,
)

T = datetime(2026, 12, 3, 3, 30, tzinfo=UTC)


def at(seconds):
    return T + timedelta(seconds=seconds)


def ms(seconds):
    return int(at(seconds).timestamp() * 1000)


def session(start, end, kind):
    return {"startTime": ms(start), "endTime": ms(end), "type": kind}


def payload(*sessions):
    return {"updateTime": ms(-7200), "marketSchedules": {"KR_EQUITY": {"sessions": list(sessions)}}}


def market(**changes):
    return MarketSnapshot(
        **{
            "symbol": "TESTUSDT",
            "base": "TEST",
            "exchange": "binance",
            "market_type": MarketType.FUTURE,
            "raw_symbol": "TESTUSDT",
            "tradfi_underlying_type": "KR_EQUITY",
            "timestamp": T,
            "bid": 10,
            "ask": 11,
            **changes,
        }
    )


def test_parse_sorts_and_skips_malformed_sessions():
    data = payload(
        session(10, 20, "REGULAR"),
        None,
        session(0, 0, "REGULAR"),
        session(5, 1, "REGULAR"),
        session(0, 5, " "),
        {"startTime": ms(0), "endTime": ms(5)},
        {"startTime": "NaN", "endTime": ms(5), "type": "NO_TRADING"},
        {"startTime": ms(0), "endTime": 10**1000, "type": "REGULAR"},
        session(0, 10, "NO_TRADING"),
    )
    data["marketSchedules"].update({"HK_EQUITY": {"sessions": None}, "EQUITY": []})
    schedule = parse_binance_trading_schedule(data, fetched_at=T)
    assert schedule.fetched_at_utc == T
    assert schedule.update_time_utc == at(-7200)
    assert schedule.schedules_by_market == {
        "KR_EQUITY": (
            TradfiSessionInterval(T, at(10), "NO_TRADING"),
            TradfiSessionInterval(at(10), at(20), "REGULAR"),
        )
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"exchange": "okx"},
        {"market_type": MarketType.SPOT},
        {"tradfi_underlying_type": None},
    ],
)
def test_non_applicable_precedes_all_other_checks(changes):
    result = resolve_binance_tradfi_regime(market(**changes), None, at(-1))
    assert result.status == "NOT_APPLICABLE"
    assert not result.is_tradfi and not result.is_offhours_half_premium


@pytest.mark.parametrize(
    ("reason", "fetched_offset", "changes", "sessions"),
    [
        ("schedule_missing", None, {}, ()),
        ("schedule_stale", -3601, {}, (session(-10, 10, "NO_TRADING"),)),
        ("market_missing", -20, {"tradfi_underlying_type": "HK_EQUITY"}, (session(-10, 10, "REGULAR"),)),
        ("outside_schedule", -20, {}, (session(0, 10, "REGULAR"),)),
    ],
)
def test_before_effective_time_still_requires_schedule_coverage(
    reason, fetched_offset, changes, sessions
):
    schedule = (
        parse_binance_trading_schedule(payload(*sessions), fetched_at=at(fetched_offset))
        if fetched_offset is not None
        else None
    )
    result = resolve_binance_tradfi_regime(market(**changes), schedule, T - timedelta(microseconds=1))
    assert result.is_tradfi and not result.is_offhours_half_premium
    assert (result.status, result.reason, result.next_reopen_utc) == ("UNKNOWN", reason, None)


@pytest.mark.parametrize(
    ("kind", "reason", "reopen"),
    [("NO_TRADING", "before_effective_time", at(10)), ("REGULAR", "active_session", None)],
)
def test_before_effective_time_preserves_valid_session(kind, reason, reopen):
    schedule = parse_binance_trading_schedule(
        payload(session(-10, 10, kind), session(10, 20, "REGULAR")), fetched_at=at(-20)
    )
    result = resolve_binance_tradfi_regime(market(), schedule, T - timedelta(microseconds=1))
    assert result.is_tradfi and not result.is_offhours_half_premium
    assert (result.status, result.reason, result.session_type) == ("ACTIVE_SESSION", reason, kind)
    assert (result.session_start_utc, result.session_end_utc, result.next_reopen_utc) == (
        at(-10), at(10), reopen
    )


@pytest.mark.parametrize(
    "kind", ["REGULAR", "OVERNIGHT", "PRE_MARKET", "POST_MARKET", "NEW_SESSION"]
)
def test_session_boundaries_and_next_reopen(kind):
    data = payload(
        session(10, 20, "NO_TRADING"), session(20, 30, kind), session(0, 10, "NO_TRADING")
    )
    schedule = parse_binance_trading_schedule(data, fetched_at=T)
    for offset in (0, 10):
        closed = resolve_binance_tradfi_regime(market(), schedule, at(offset))
        assert closed.is_tradfi and closed.is_offhours_half_premium
        assert (closed.status, closed.session_type, closed.underlying_type) == (
            "OFFHOURS_HALF",
            "NO_TRADING",
            "KR_EQUITY",
        )
        assert (closed.session_start_utc, closed.session_end_utc, closed.next_reopen_utc) == (
            at(offset),
            at(offset + 10),
            at(20),
        )
    active = resolve_binance_tradfi_regime(market(), schedule, at(20))
    assert (
        active.status,
        active.session_type,
        active.session_start_utc,
        active.session_end_utc,
    ) == (
        "ACTIVE_SESSION",
        kind,
        at(20),
        at(30),
    )
    assert active.next_reopen_utc is None and not active.is_offhours_half_premium


def test_unknown_and_max_age_boundary():
    schedule = parse_binance_trading_schedule(
        payload(session(1, 2, "REGULAR"), session(4, 5000, "NO_TRADING")), fetched_at=T
    )
    last = resolve_binance_tradfi_regime(market(), schedule, at(3600))
    assert last.status == "OFFHOURS_HALF" and last.next_reopen_utc is None
    assert last.is_offhours_half_premium and last.session_end_utc == at(5000)
    for snapshot, data, when in (
        (market(), None, T),
        (market(tradfi_underlying_type="HK_EQUITY"), schedule, at(4)),
        (market(), schedule, at(2)),
        (market(), schedule, at(3600.001)),
    ):
        result = resolve_binance_tradfi_regime(snapshot, data, when)
        assert result.status == "UNKNOWN" and result.is_tradfi
        assert not result.is_offhours_half_premium and result.next_reopen_utc is None


@pytest.mark.parametrize("offset", [-1, 0])
@pytest.mark.parametrize(
    ("start", "end", "kind"),
    [(-5, 5, "REGULAR"), (-5, 5, "NO_TRADING"), (12, 15, "REGULAR"), (-15, -5, "REGULAR")],
)
def test_conflicting_sessions_prevent_regime_resolution(offset, start, end, kind):
    schedule = parse_binance_trading_schedule(
        payload(
            session(-10, 10, "NO_TRADING"),
            session(10, 20, "NO_TRADING"),
            session(start, end, kind),
            session(20, 30, "REGULAR"),
        ),
        fetched_at=at(-20),
    )
    result = resolve_binance_tradfi_regime(market(), schedule, at(offset))
    assert (result.status, result.reason) == ("UNKNOWN", "conflicting_sessions")
    assert result.is_tradfi and not result.is_offhours_half_premium
    assert result.next_reopen_utc is None


@pytest.mark.parametrize(
    ("following", "reopen"),
    [((), None), ((session(21, 30, "REGULAR"),), None), ((session(20, 30, "REGULAR"),), at(20))],
)
def test_reopen_requires_active_coverage_at_end_of_merged_closure(following, reopen):
    closed = session(0, 10, "NO_TRADING")
    schedule = parse_binance_trading_schedule(
        payload(closed, closed, session(8, 15, "NO_TRADING"), session(15, 20, "NO_TRADING"), *following),
        fetched_at=T,
    )
    result = resolve_binance_tradfi_regime(market(), schedule, T)
    assert (result.status, result.reason) == ("OFFHOURS_HALF", "no_trading")
    assert result.is_offhours_half_premium
    assert (result.session_start_utc, result.session_end_utc, result.next_reopen_utc) == (
        T, at(10), reopen
    )


async def test_cache_concurrent_refresh_and_expiry(monkeypatch):
    cache = BinanceTradingScheduleCache()
    clock = T
    monkeypatch.setattr("app.services.binance_tradfi_schedule.utc_now", lambda: clock)
    data = payload(session(0, 86400, "REGULAR"))

    async def delayed_fetch():
        await asyncio.sleep(0)
        return data

    fetch = AsyncMock(side_effect=delayed_fetch)
    assert cache.get_cached() is None
    snapshots = await asyncio.gather(*(cache.ensure_fresh(fetch) for _ in range(8)))
    first = cache.get_cached()
    assert first is not None and all(s is first for s in snapshots)
    assert await cache.ensure_fresh(fetch, now=at(1799)) is first
    fetch.assert_awaited_once()

    fetch = AsyncMock(side_effect=[OSError("offline"), {}, OSError("offline"), data])
    assert await cache.ensure_fresh(fetch, now=at(1800)) is first
    assert await cache.ensure_fresh(fetch, now=at(1919)) is first
    assert await cache.ensure_fresh(fetch, now=at(1920)) is first
    assert fetch.await_count == 2
    clock = at(3600)
    assert await cache.ensure_fresh(fetch) is cache.get_cached() is first
    clock = at(3601)
    assert cache.get_cached() is None
    assert await cache.ensure_fresh(fetch) is None
    assert fetch.await_count == 3
    clock = at(3720)
    recovered = await cache.ensure_fresh(fetch)
    assert recovered is cache.get_cached() and recovered.fetched_at_utc == clock
    assert fetch.await_count == 4


async def test_cache_ensure_fresh_rejects_out_of_range_timezone():
    cache = BinanceTradingScheduleCache()
    fetch = AsyncMock(return_value=payload(session(0, 10, "REGULAR")))
    invalid_now = datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))
    with pytest.raises(OverflowError):
        invalid_now.astimezone(UTC)
    assert await cache.ensure_fresh(fetch, now=invalid_now) is None
    fetch.assert_not_awaited()
    result = await cache.ensure_fresh(fetch, now=T)
    assert result is not None and result.fetched_at_utc == T
    fetch.assert_awaited_once()


@pytest.fixture
async def client():
    async with httpx.AsyncClient() as c:
        yield c


async def test_binance_metadata_single_request_and_legacy_hook(monkeypatch, client):
    adapter = BinanceAdapter(client)
    contracts = [
        ("KRUSDT", "TRADIFI_PERPETUAL", "TRADING", " kr_equity "),
        ("BTCUSDT", "PERPETUAL", "TRADING", "COIN"),
        ("OLDUSDT", "TRADIFI_PERPETUAL", "BREAK", "EQUITY"),
        ("CLOSEDUSDT", "TRADIFI_PERPETUAL", "CLOSE", "EQUITY"),
        ("PENDINGUSDT", "TRADIFI_PERPETUAL", "PENDING_TRADING", "EQUITY"),
        ("SETTLINGUSDT", "TRADIFI_PERPETUAL", "SETTLING", "EQUITY"),
        ("PAUSEDUSDT", "PERPETUAL", "BREAK", "COIN"),
        ("EMPTYUSDT", "TRADIFI_PERPETUAL", "TRADING", " "),
        ("BADUSDT", "TRADIFI_PERPETUAL", "TRADING", 123),
        ("NONEUSDT", "", "TRADING", "HK_EQUITY"),
    ]
    responses = {
        "ticker/bookTicker": [
            {"symbol": s, "bidPrice": "10", "askPrice": "11"} for s, *_ in contracts
        ],
        "premiumIndex": [],
        "fundingInfo": [],
        "ticker/24hr": [],
        "exchangeInfo": {
            "symbols": [
                {"symbol": s, "contractType": c, "status": t, "underlyingType": u}
                for s, c, t, u in contracts
            ]
        },
    }
    prefix = adapter.futures_base_url + "/fapi/v1/"
    get = AsyncMock(side_effect=lambda url: responses[url.removeprefix(prefix)])
    monkeypatch.setattr(adapter, "get_json", get)
    rows = await adapter.fetch_future_tickers()
    assert sorted(call.args[0] for call in get.await_args_list) == sorted(
        prefix + key for key in responses
    )
    assert [(r.raw_symbol, r.contract_size_multiplier, r.tradfi_underlying_type) for r in rows] == [
        ("KRUSDT", 1.0, "KR_EQUITY"),
        ("BTCUSDT", 1.0, None),
        ("PAUSEDUSDT", None, None),
        ("EMPTYUSDT", 1.0, None),
        ("BADUSDT", 1.0, None),
        ("NONEUSDT", None, None),
    ]

    def get_without_exchange_info(url):
        key = url.removeprefix(prefix)
        if key == "exchangeInfo":
            raise OSError("exchangeInfo unavailable")
        return responses[key]

    # 无旧缓存时，exchangeInfo 失败仍不得隐藏可用盘口
    cold_adapter = BinanceAdapter(client)
    cold_get = AsyncMock(side_effect=get_without_exchange_info)
    monkeypatch.setattr(cold_adapter, "get_json", cold_get)
    without_info = await cold_adapter.fetch_future_tickers()
    assert [(r.raw_symbol, r.contract_size_multiplier, r.tradfi_underlying_type) for r in without_info] == [
        (s, None, None) for s, *_ in contracts
    ]
    cold_get.assert_awaited_with(prefix + "exchangeInfo")

    # 覆盖 _fetch_contract_multipliers；因前面 fixture 的 fundingInfo 与 ticker/24hr 为空数组，冷启动不锁空缓存，故重拉 4 个接口
    monkeypatch.setattr(
        adapter, "_fetch_contract_multipliers", AsyncMock(return_value={"BTCUSDT": 2.0})
    )
    get.reset_mock()
    legacy = await adapter.fetch_future_tickers()
    assert legacy[1].contract_size_multiplier == 2.0 and all(
        r.tradfi_underlying_type is None for r in legacy
    )
    assert [r.raw_symbol for r in legacy] == [s for s, *_ in contracts]
    assert sorted(call.args[0] for call in get.await_args_list) == sorted(
        [
            prefix + "ticker/bookTicker",
            prefix + "premiumIndex",
            prefix + "fundingInfo",
            prefix + "ticker/24hr",
        ]
    )
    get.side_effect = None
    get.return_value = payload(session(0, 86400, "REGULAR"))
    assert await adapter.fetch_trading_schedule() is get.return_value
    get.assert_awaited_with(prefix + "tradingSchedule")


@pytest.mark.parametrize(
    ("cls", "response", "seconds"),
    [
        (BybitAdapter, {"result": {"cts": ms(1), "ts": ms(2)}, "time": ms(3)}, 1),
        (BybitAdapter, {"result": {"ts": ms(2)}, "time": ms(3)}, 2),
        (BybitAdapter, {"result": {"cts": "NaN", "ts": ms(2)}, "time": ms(3)}, 2),
        (BybitAdapter, {"result": {"cts": 10**1000, "ts": ms(2)}, "time": ms(3)}, 2),
        (BybitAdapter, {"result": {"cts": True, "ts": ms(2)}, "time": ms(3)}, 2),
        (BybitAdapter, {"result": {"cts": "NaN", "ts": 10**1000}, "time": ms(3)}, None),
        (BybitAdapter, {"result": {"ts": False}, "time": ms(3)}, None),
        (BybitAdapter, {"result": {}, "time": ms(3)}, None),
        (BybitAdapter, {"result": {}}, None),
        (BitgetAdapter, {"data": {"ts": str(ms(1))}, "requestTime": ms(2)}, 1),
        (BitgetAdapter, {"data": {"ts": "NaN"}, "requestTime": ms(2)}, None),
        (BitgetAdapter, {"data": {"ts": 10**1000}, "requestTime": ms(2)}, None),
        (BitgetAdapter, {"data": {"ts": True}, "requestTime": ms(2)}, None),
        (BitgetAdapter, {"data": {}, "requestTime": ms(2)}, None),
        (BitgetAdapter, {"data": {}}, None),
    ],
)
async def test_orderbook_timestamp_precedence(monkeypatch, client, cls, response, seconds):
    adapter = cls(client)
    data_key = "result" if cls is BybitAdapter else "data"
    bid_key, ask_key = ("b", "a") if cls is BybitAdapter else ("bids", "asks")
    response = {
        **response,
        data_key: {**response[data_key], bid_key: [["10", "2"]], ask_key: [["11", "3"]]},
    }
    monkeypatch.setattr("app.exchanges.base.utc_now", lambda: at(4))
    monkeypatch.setattr(adapter, "get_json", AsyncMock(return_value=response))
    book = await adapter.fetch_order_book("BTCUSDT", MarketType.FUTURE, "BTCUSDT")
    assert book is not None
    assert [(level.price, level.size) for level in book.bids] == [(10, 2)]
    assert [(level.price, level.size) for level in book.asks] == [(11, 3)]
    if seconds is None:
        assert (book.timestamp, book.timestamp_source) == (at(4), "received")
    else:
        assert (book.timestamp, book.timestamp_source) == (at(seconds), "upstream")


@pytest.mark.parametrize(
    ("funding", "rate", "current", "following", "expected", "interval"),
    [
        ("0.002", "", 0, 14400, T, 4),
        ("0.002", "0", 0, 14400, at(14400), 4),
        ("0.002", "0.001", 0, None, T, 8),
        ("0.002", "0.001", None, None, None, 8),
        ("0.002", None, None, 14400, None, 8),
        ("0.002", None, None, None, None, 8),
        (None, None, 0, 14400, T, 4),
        (None, None, None, 14400, at(14400), 8),
        (None, None, None, None, T.replace(hour=8, minute=0), 8),
    ],
)
async def test_okx_time_matches_available_rate(
    monkeypatch, client, funding, rate, current, following, expected, interval
):
    adapter = OKXAdapter(client)
    inst = "BTC-USDT-SWAP"
    monkeypatch.setattr("app.exchanges.okx.utc_now", lambda: T)
    monkeypatch.setattr(
        adapter,
        "get_json",
        AsyncMock(return_value={"data": [{"instId": inst, "bidPx": 10, "askPx": 11}]}),
    )
    monkeypatch.setattr(adapter, "_fetch_contract_multipliers", AsyncMock(return_value={}))
    fields = {
        "fundingRate": funding,
        "nextFundingRate": rate,
        "fundingTime": ms(current) if current is not None else None,
        "nextFundingTime": ms(following) if following is not None else None,
    }
    item = {key: value for key, value in fields.items() if value is not None}
    monkeypatch.setattr(
        adapter,
        "_fetch_funding_by_symbol",
        AsyncMock(return_value={inst: item} if item else {}),
    )
    (row,) = await adapter.fetch_future_tickers()
    assert (row.funding_next_time, row.funding_interval_hours) == (expected, interval)
    assert (row.funding_rate_pct, row.funding_next_rate_pct) == (
        0.2 if funding is not None else None,
        float(rate) * 100 if rate else None,
    )

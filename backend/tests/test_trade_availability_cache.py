"""Offline cache contracts and read-only reproductions for M2-1."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.models.hyperliquid_trade_status import (
    HyperliquidMarketTradeStatus,
    HyperliquidTradeActionStatus,
    HyperliquidTradeStatusResult,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.trade_availability import TradeAvailabilityWatch
from app.services import trade_availability as module
from app.services.snapshot_store import SnapshotStore
from app.services.trade_availability import TradeAvailabilityService


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 10, 25, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            assert tz == UTC
            return cls.current

        @classmethod
        def advance(cls, seconds):
            cls.current += timedelta(seconds=seconds)

    monkeypatch.setattr(module, "datetime", Clock)
    return Clock


@pytest.fixture
async def cache_factory(clock):
    clients = []

    def make(handler=None, **options):
        calls = []

        def transport(request):
            calls.append(str(request.url))
            if handler is not None:
                return handler(request)
            return httpx.Response(200, json={"request": len(calls)})

        client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        clients.append(client)
        service = TradeAvailabilityService(SnapshotStore(), [], None, client, **options)
        return service, calls

    yield make
    for client in clients:
        await client.aclose()


async def test_hit_returns_same_object_without_request(cache_factory, clock):
    service, calls = cache_factory()
    first = await service._get_json("https://cache.invalid/a")
    clock.advance(19.999)
    assert await service._get_json("https://cache.invalid/a") is first
    assert len(calls) == 1


async def test_ttl_boundary_refetches(cache_factory, clock):
    service, calls = cache_factory()
    first = await service._get_json("https://cache.invalid/a")
    clock.advance(20)
    assert await service._get_json("https://cache.invalid/a") is not first
    assert len(calls) == 2


async def test_next_write_prunes_all_expired_entries(cache_factory, clock):
    service, _ = cache_factory()
    for key in ("a", "b", "c"):
        await service._get_json(f"https://cache.invalid/{key}")
    clock.advance(119)
    await service._get_json("https://cache.invalid/live")
    # LRU order and expiration order differ after this hit.
    await service._get_json("https://cache.invalid/a", cache_seconds=120)
    assert service.cache_stats()["entries"] == 4
    clock.advance(1)
    await service._get_json("https://cache.invalid/new")
    assert service.cache_stats()["entries"] == 2
    assert set(service._cache) == {"https://cache.invalid/live", "https://cache.invalid/new"}


@pytest.mark.parametrize("reads", [
    [(0, 20), (30, 60), (0, 20), (19, 20), (1, 20)],
    [(0, 60), (20, 20), (30, 60), (30, 60)],
    [(0, 0), (0, 0), (0, -1), (0, 20)],
    [(0, 20), (121, 180)],  # Retention expiry alone is not a read TTL.
])
async def test_read_ttl_matches_original_implementation(cache_factory, clock, reads):
    service, calls = cache_factory()
    stored_at = None
    expected_requests = 0
    previous = None
    for advance, ttl in reads:
        clock.advance(advance)
        # Reference predicate copied from the original two-tuple cache.
        hit = stored_at is not None and clock.now(UTC) - stored_at < timedelta(seconds=ttl)
        if not hit:
            stored_at = clock.now(UTC)
            expected_requests += 1
        result = await service._get_json("https://cache.invalid/a", cache_seconds=ttl)
        assert len(calls) == expected_requests
        assert (result is previous) == hit
        previous = result


async def test_retention_floor_preserves_longer_reader_after_other_write(cache_factory, clock):
    service, _ = cache_factory()
    first = await service._get_json("https://cache.invalid/a", cache_seconds=20)
    clock.advance(30)
    await service._get_json("https://cache.invalid/b")
    assert await service._get_json("https://cache.invalid/a", cache_seconds=60) is first


async def test_retention_uses_larger_of_write_ttl_and_configured_floor(cache_factory, clock):
    service, _ = cache_factory(retention_seconds=10)
    short = await service._get_json("https://cache.invalid/short", cache_seconds=2)
    long = await service._get_json("https://cache.invalid/long", cache_seconds=30)
    clock.advance(9)
    await service._get_json("https://cache.invalid/other")
    assert await service._get_json("https://cache.invalid/short", cache_seconds=10) is short
    clock.advance(1)
    await service._get_json("https://cache.invalid/new")
    assert "https://cache.invalid/short" not in service._cache
    assert await service._get_json("https://cache.invalid/long", cache_seconds=30) is long
    clock.advance(20)
    await service._get_json("https://cache.invalid/final")
    assert set(service._cache) == {"https://cache.invalid/final"}


async def test_lru_hit_protects_recent_entry(cache_factory):
    service, calls = cache_factory(max_entries=2)
    first = await service._get_json("https://cache.invalid/a")
    second = await service._get_json("https://cache.invalid/b")
    assert await service._get_json("https://cache.invalid/a") is first
    await service._get_json("https://cache.invalid/c")
    assert service.cache_stats()["entries"] == 2
    assert await service._get_json("https://cache.invalid/a") is first
    assert await service._get_json("https://cache.invalid/b") is not second
    assert len(calls) == 4


async def test_refreshed_entry_is_most_recent(cache_factory, clock):
    service, _ = cache_factory(max_entries=2)
    await service._get_json("https://cache.invalid/a")
    clock.advance(10)
    await service._get_json("https://cache.invalid/b")
    clock.advance(10)
    await service._get_json("https://cache.invalid/a")
    await service._get_json("https://cache.invalid/c")
    assert set(service._cache) == {"https://cache.invalid/a", "https://cache.invalid/c"}


async def test_default_capacity_is_128(cache_factory):
    service, _ = cache_factory()
    for index in range(129):
        await service._get_json(f"https://cache.invalid/{index}")
    assert service.cache_stats()["entries"] == 128
    assert "https://cache.invalid/0" not in service._cache


async def test_zero_capacity_does_not_retain_payload(cache_factory):
    service, calls = cache_factory(max_entries=0)
    await service._get_json("https://cache.invalid/a")
    await service._get_json("https://cache.invalid/a")
    assert len(calls) == 2
    assert service.cache_stats()["entries"] == 0


async def test_stats_only_expose_allowlisted_prefix_counts_and_are_read_only(cache_factory, clock):
    service, _ = cache_factory()
    keys = [None, "binance:spot:BTCUSDT", "binance:future:ETHUSDT", "okx:BTC-USDT",
            "BTCUSDT:private", "opaque-secret", "https://private.invalid/token?coin=BTC"]
    for index, key in enumerate(keys):
        await service._get_json(f"https://cache.invalid/{index}?coin=BTCUSDT", cache_key=key)
    before = list(service._cache.items())
    clock.advance(120)
    stats = service.cache_stats()
    assert stats == {
        "entries": 7,
        "keys_sample": [
            {"prefix": "binance:", "count": 2},
            {"prefix": "okx:", "count": 1},
            {"prefix": "other", "count": 2},
            {"prefix": "url", "count": 2},
        ],
    }
    for secret in ("BTC", "ETH", "http", "invalid", "private", "secret"):
        assert secret not in json.dumps(stats)
    assert list(service._cache.items()) == before
    stats["keys_sample"].clear()
    assert service.cache_stats()["keys_sample"]


@pytest.mark.parametrize("failure", ["http", "transport", "json"])
async def test_retry_success_only_caches_success(cache_factory, monkeypatch, failure):
    attempts = 0
    sleeps = []

    async def sleep(delay):
        assert service.cache_stats()["entries"] == 0
        assert not service._cache_lock.locked()
        sleeps.append(delay)

    def handler(request):
        nonlocal attempts
        attempts += 1
        assert not service._cache_lock.locked()
        if attempts == 1:
            if failure == "transport":
                raise httpx.ConnectError("offline failure", request=request)
            if failure == "json":
                return httpx.Response(200, content=b"not json")
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    service, calls = cache_factory(handler)
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    result = await service._get_json("https://cache.invalid/a")
    assert await service._get_json("https://cache.invalid/a") is result
    assert len(calls) == 2
    assert sleeps == [0.2]
    assert service.cache_stats()["entries"] == 1


async def test_failed_refresh_does_not_replace_previous_payload(cache_factory, clock, monkeypatch):
    failing = False

    def handler(request):
        return httpx.Response(503) if failing else httpx.Response(200, json={"ok": True})

    async def sleep(delay):
        pass

    service, calls = cache_factory(handler)
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    first = await service._get_json("https://cache.invalid/a")
    clock.advance(20)
    failing = True
    with pytest.raises(RuntimeError, match="HTTPStatusError") as error:
        await service._get_json("https://cache.invalid/a")
    assert isinstance(error.value.__cause__, httpx.HTTPStatusError)
    assert len(calls) == 3
    assert await service._get_json("https://cache.invalid/a", cache_seconds=60) is first


async def test_slow_request_does_not_hold_cache_lock(clock):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(request):
        assert not service._cache_lock.locked()
        if request.url.path == "/slow":
            entered.set()
            await release.wait()
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = TradeAvailabilityService(SnapshotStore(), [], None, client)
        first = await service._get_json("https://cache.invalid/cached")
        slow = asyncio.create_task(service._get_json("https://cache.invalid/slow"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert await asyncio.wait_for(
                service._get_json("https://cache.invalid/cached"), timeout=2,
            ) is first
            clock.advance(30)
        finally:
            release.set()
            result = await asyncio.wait_for(slow, timeout=2)
        # TTL starts on successful response, not request start.
        assert await service._get_json("https://cache.invalid/slow") is result


@pytest.mark.parametrize("case,expected_markets,expected_error", [
    ("baseline", 1, False),
    ("missing_snapshot", 0, True),
    ("alias_changed", 0, True),
    ("alias_current", 1, False),
    ("raw_case", 1, False),
    ("raw_whitespace", 1, True),
    ("wrong_raw", 0, True),
    ("exchange_case", 1, True),
    ("wrong_exchange", 0, True),
    ("wrong_market_type", 0, True),
    ("empty_dex", 1, False),
    ("hl_main_none", 1, True),
    ("hl_main_empty", 1, True),
    ("hl_main_explicit", 1, False),
    ("hl_dex_case", 1, True),
    ("hl_dex_explicit", 1, False),
    ("hl_wrong_dex", 0, True),
    ("hl_upstream_missing", 0, True),
    ("hl_delisted_present", 1, False),
    ("public_metadata_missing", 1, False),
])
async def test_runtime_error_read_only_reproduction(
    cache_factory, clock, caplog, case, expected_markets, expected_error,
):
    """Exercise real matching, diagnosis and monitor; replace only upstream data/storage."""
    is_hl = case.startswith("hl_")
    is_builder = case in {"hl_dex_case", "hl_dex_explicit", "hl_wrong_dex"}
    raw = "xyz:BTC" if is_builder else "BTC" if is_hl else "BTCUSDT"
    snapshot = MarketSnapshot(
        symbol="BTCUSDT", base="BTC", exchange="hyperliquid" if is_hl else "aster",
        market_type=MarketType.FUTURE, raw_symbol=raw, bid=100, ask=101,
        timestamp=clock.now(UTC), dex="xyz" if is_builder else None,
    )
    watch = TradeAvailabilityWatch(
        symbol="BTCUSDT", exchange=snapshot.exchange, market_type=MarketType.FUTURE,
        raw_symbol=raw, dex="xyz" if is_builder else "main" if is_hl else None,
        created_at=clock.now(UTC), updated_at=clock.now(UTC),
    )
    if case in {"alias_changed", "alias_current"}:
        snapshot = snapshot.model_copy(update={
            "symbol": "XBTUSDT", "symbol_alias_original_symbol": "BTCUSDT",
            "symbol_alias_price_multiplier": 1000,
        })
        if case == "alias_current":
            watch = watch.model_copy(update={"symbol": "XBTUSDT"})
    updates = {
        "raw_case": {"raw_symbol": "btcusdt"},
        "raw_whitespace": {"raw_symbol": " BTCUSDT "},
        "wrong_raw": {"raw_symbol": "1000BTCUSDT"},
        "exchange_case": {"exchange": "ASTER"},
        "wrong_exchange": {"exchange": "binance"},
        "wrong_market_type": {"market_type": MarketType.SPOT},
        "empty_dex": {"dex": ""},
        "hl_main_none": {"dex": None},
        "hl_main_empty": {"dex": ""},
        "hl_dex_case": {"dex": "XYZ"},
        "hl_wrong_dex": {"dex": "other"},
    }
    watch = watch.model_copy(update=updates.get(case, {}))

    def metadata(request):
        symbols = [] if case == "public_metadata_missing" else [
            {"symbol": raw, "status": "TRADING"},
        ]
        return httpx.Response(200, json={"symbols": symbols})

    service, _ = cache_factory(metadata)
    service.store.set_all_markets([] if case == "missing_snapshot" else [snapshot])

    async def hyperliquid_status(symbol, **kwargs):
        action = HyperliquidTradeActionStatus(
            state="unknown", reason_code="FAKE", reason="offline fixture",
        )
        market = HyperliquidMarketTradeStatus(
            symbol="BTCUSDT", dex="xyz" if is_builder else "main", raw_symbol=raw,
            observed_at=clock.now(UTC), buy_open=action, sell_open=action,
            buy_reduce_only=action, sell_reduce_only=action,
            is_delisted=case == "hl_delisted_present",
        )
        return HyperliquidTradeStatusResult(
            query=symbol, observed_at=clock.now(UTC),
            markets=[] if case == "hl_upstream_missing" else [market],
        )

    service.hyperliquid_service = SimpleNamespace(fetch_status=hyperliquid_status)
    result = await service.fetch_status(
        watch.symbol, exchange=watch.exchange, market_type=watch.market_type,
        raw_symbol=watch.raw_symbol, dex=watch.dex,
    )
    assert len(result.markets) == expected_markets
    if case == "hl_upstream_missing":
        assert result.errors == {
            "hyperliquid:future:main:BTC":
                "RuntimeError: Hyperliquid 公开接口未返回指定 DEX 原始市场",
        }
    if case == "public_metadata_missing":
        assert result.markets[0].public_status_code == "NOT_FOUND"
    if case == "hl_delisted_present":
        assert result.markets[0].public_status_code == "DELISTED"

    saved = []

    async def list_watches():
        return [watch]

    async def save(updated):
        saved.append(updated)
        return updated

    repository = SimpleNamespace(list=list_watches, upsert=save)
    monitor = module.TradeAvailabilityMonitor(repository, service)
    assert await monitor.check_once() == []
    assert len(saved) == 1
    records = [record for record in caplog.records if record.name == module.__name__]
    # The monitor may append "；诊断：<result.errors>" after the generic reason.
    if expected_error:
        expected_error_text = "RuntimeError: 聚合行情中未找到指定原始市场"
        if result.errors:
            expected_error_text += f"；诊断：{result.errors[min(result.errors)][:200]}"
        assert saved[0].last_error == expected_error_text
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].exc_info is None
        assert records[0].exc_text is None
        assert records[0].getMessage() == (
            f"trade availability watch failed id={watch.id} error={expected_error_text}"
        )
        assert "Traceback" not in caplog.text
    else:
        assert saved[0].last_error is None
        assert records == []


async def test_fetch_status_parallelizes_diagnose_and_index_composition(cache_factory, clock):
    """使用同步栅栏证明 _diagnose_market 与 _index_composition_for_snapshot 真并发（串行必超时死锁）。"""
    diag_entered = asyncio.Event()
    idx_entered = asyncio.Event()
    snapshot = MarketSnapshot(
        symbol="BTCUSDT", base="BTC", exchange="binance", market_type=MarketType.FUTURE,
        raw_symbol="BTCUSDT", bid=100, ask=101, index_price=None, timestamp=clock.now(UTC),
    )
    service, _ = cache_factory()
    service.store.set_all_markets([snapshot])

    async def fake_diagnose(mkt):
        diag_entered.set()
        await asyncio.wait_for(idx_entered.wait(), timeout=1.0)
        return (
            module.MarketTradeAvailability(
                exchange="binance", market_type=MarketType.FUTURE, symbol="BTCUSDT",
                raw_symbol="BTCUSDT", coverage_tier="core", observed_at=clock.now(UTC),
                market_data_updated_at=mkt.timestamp, orderbook_updated_at=mkt.timestamp,
                orderbook_source="test", public_status_code="TRADING", public_status_source="test",
                index_price=100.8,
                buy_open=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                sell_open=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                buy_reduce_only=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                sell_reduce_only=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
            ),
            None,
        )

    async def fake_fetch_component(mkt):
        idx_entered.set()
        await asyncio.wait_for(diag_entered.wait(), timeout=1.0)
        return SimpleNamespace(
            index_price=None,
            observed_at=clock.now(UTC),
            components=[SimpleNamespace(source="binance", symbol="BTCUSDT", weight=1.0, price=100.8)],
        )

    service._diagnose_market = fake_diagnose
    service.index_component_providers = {
        "binance": SimpleNamespace(fetch_market_component=fake_fetch_component)
    }
    res = await service.fetch_status("BTCUSDT")
    assert len(res.markets) == 1
    assert len(res.index_compositions) == 1
    assert res.index_compositions[0].status == "available"
    assert res.index_compositions[0].index_price == pytest.approx(100.8)


async def test_fetch_status_short_timeouts_isolate_slow_market_and_index(cache_factory, clock):
    fast = MarketSnapshot(
        symbol="BTCUSDT", base="BTC", exchange="binance", market_type=MarketType.FUTURE,
        raw_symbol="BTCUSDT", bid=100, ask=101, timestamp=clock.now(UTC),
    )
    slow = MarketSnapshot(
        symbol="BTCUSDT", base="BTC", exchange="gate", market_type=MarketType.FUTURE,
        raw_symbol="BTC_USDT", bid=100, ask=101, timestamp=clock.now(UTC),
    )
    service, _ = cache_factory(per_market_timeout_seconds=0.05, per_index_timeout_seconds=0.05)
    service.store.set_all_markets([fast, slow])

    async def fake_diagnose(mkt):
        if mkt.exchange == "gate":
            await asyncio.sleep(0.5)
        return (
            module.MarketTradeAvailability(
                exchange=mkt.exchange, market_type=MarketType.FUTURE, symbol="BTCUSDT",
                raw_symbol=mkt.raw_symbol, coverage_tier="core", observed_at=clock.now(UTC),
                market_data_updated_at=mkt.timestamp, orderbook_updated_at=mkt.timestamp,
                orderbook_source="test", public_status_code="TRADING", public_status_source="test",
                buy_open=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                sell_open=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                buy_reduce_only=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                sell_reduce_only=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
            ),
            None,
        )

    async def slow_index(mkt):
        await asyncio.sleep(0.5)
        return None

    service._diagnose_market = fake_diagnose
    service.index_component_providers = {
        "binance": SimpleNamespace(fetch_market_component=slow_index)
    }
    res = await service.fetch_status("BTCUSDT")
    assert [m.exchange for m in res.markets] == ["binance"]
    assert "gate:future:BTC_USDT" in res.errors
    assert "TimeoutError" in res.errors["gate:future:BTC_USDT"]
    assert res.index_compositions[0].status == "error"
    assert "超时" in res.index_compositions[0].note


async def test_fetch_status_60s_cache_single_flight_and_error_skip(cache_factory, clock):
    calls = 0
    fail_once = False
    snapshot = MarketSnapshot(
        symbol="BTCUSDT", base="BTC", exchange="binance", market_type=MarketType.FUTURE,
        raw_symbol="BTCUSDT", bid=100, ask=101, timestamp=clock.now(UTC),
    )
    service, _ = cache_factory(status_cache_seconds=60.0)
    service.store.set_all_markets([snapshot])

    async def fake_diagnose(mkt):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        if fail_once:
            raise RuntimeError("transient upstream")
        return (
            module.MarketTradeAvailability(
                exchange="binance", market_type=MarketType.FUTURE, symbol="BTCUSDT",
                raw_symbol="BTCUSDT", coverage_tier="core", observed_at=clock.now(UTC),
                market_data_updated_at=mkt.timestamp, orderbook_updated_at=mkt.timestamp,
                orderbook_source="test", public_status_code="TRADING", public_status_source="test",
                buy_open=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                sell_open=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                buy_reduce_only=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
                sell_reduce_only=module.TradeActionStatus(state=module.TradeAvailabilityState.AVAILABLE, reason_code="OK", reason="ok", scope=module.TradeEvidenceScope.PUBLIC_MARKET),
            ),
            None,
        )

    service._diagnose_market = fake_diagnose
    # 并发单飞仅请求 1 次
    r1, r2 = await asyncio.gather(service.fetch_status("BTCUSDT"), service.fetch_status("BTCUSDT"))
    assert calls == 1
    assert r1 is r2
    # 59.9s 内命中缓存
    clock.advance(59.9)
    assert await service.fetch_status("BTCUSDT") is r1
    assert calls == 1
    # use_cache=False 绕过缓存
    await service.fetch_status("BTCUSDT", use_cache=False)
    assert calls == 2
    # 超过 60s 过期重拉；瞬态错误不写入缓存
    clock.advance(1.0)
    fail_once = True
    err_res = await service.fetch_status("BTCUSDT")
    assert err_res.errors
    assert calls == 3
    fail_once = False
    ok_res = await service.fetch_status("BTCUSDT")
    assert not ok_res.errors
    assert calls == 4
    # 跨调用方 query 大小写/简写归一化：缓存命中时必须返回调用方原始 query，防止前端严格匹配丢失诊断。
    btc_short = await service.fetch_status("btc")
    assert btc_short.query == "btc"
    assert calls == 4
    # 冷启动空 markets=[] 不得写入 60s 缓存。
    empty_svc, _ = cache_factory(status_cache_seconds=60.0)
    empty_res = await empty_svc.fetch_status("EMPTYUSDT")
    assert empty_res.markets == []
    assert len(empty_svc._status_cache) == 0

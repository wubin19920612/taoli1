import asyncio
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.models.pair_spread import (
    PairSpreadCurrentLeg,
    PairSpreadFundingPoint,
    PairSpreadKlinePoint,
    PairSpreadLegQuery,
)
from app.services import pair_spread_query as pair_spread_query_module
from app.services.pair_spread_cache import PairSpreadSharedCache
from app.services.pair_spread_query import PairSpreadQueryService, PartialKlineHistoryError


@pytest.mark.asyncio
async def test_shared_cache_singleflight_and_error_non_caching() -> None:
    now_mono = [100.0]
    cache = PairSpreadSharedCache(clock=lambda: now_mono[0])
    calls = 0

    async def flaky_loader() -> dict[str, int]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        if calls == 1:
            raise RuntimeError("transient error")
        return {"ok": calls}

    with pytest.raises(RuntimeError, match="transient error"):
        await cache.get_or_load("meta", 60.0, flaky_loader)

    # Error must not be cached; next concurrent callers coalesce into one load.
    results = await asyncio.gather(
        cache.get_or_load("meta", 60.0, flaky_loader),
        cache.get_or_load("meta", 60.0, flaky_loader),
        cache.get_or_load("meta", 60.0, flaky_loader),
    )
    assert results == [{"ok": 2}, {"ok": 2}, {"ok": 2}]
    assert calls == 2

    # Fresh TTL hit avoids calling loader.
    now_mono[0] += 30.0
    assert await cache.get_or_load("meta", 60.0, flaky_loader) == {"ok": 2}
    assert calls == 2

    # Expired TTL reloads.
    now_mono[0] += 31.0
    assert await cache.get_or_load("meta", 60.0, flaky_loader) == {"ok": 3}
    assert calls == 3


@pytest.mark.asyncio
async def test_closed_kline_incremental_cache_fetches_only_live_tail_and_widened_gaps() -> None:
    now_mono = [10.0]
    cache = PairSpreadSharedCache(
        clock=lambda: now_mono[0],
        max_kline_series=2,
        max_points_per_series=500,
    )
    base = datetime(2026, 7, 10, 6, 0, tzinfo=UTC)
    t_now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    requested_spans: list[tuple[datetime, datetime]] = []

    async def fetcher(span_start: datetime, span_end: datetime) -> list[PairSpreadKlinePoint]:
        requested_spans.append((span_start, span_end))
        points: list[PairSpreadKlinePoint] = []
        cursor = span_start.replace(second=0, microsecond=0)
        if cursor < span_start:
            cursor += timedelta(minutes=1)
        while cursor <= span_end:
            minute_offset = int((cursor - base).total_seconds() // 60)
            points.append(
                PairSpreadKlinePoint(
                    bucket_at=cursor,
                    close=100.0 + minute_offset * 0.1,
                    volume_usdt=1000.0,
                )
            )
            cursor += timedelta(minutes=1)
        return points

    key = ("okx", "future", "", "BTCUSDT", 1)
    # 1) Initial 6h query [06:00, 12:00]: fetches full 6h once.
    pts_6h = await cache.fetch_klines_incremental(
        key,
        start=base,
        end=t_now,
        interval_minutes=1,
        now_utc=t_now,
        fetcher=fetcher,
    )
    assert len(pts_6h) == 361
    assert len(requested_spans) == 1
    assert requested_spans[0] == (base, t_now)

    # 2) Refresh 1 minute later [06:01, 12:01]: only fetches tail >= 11:58 (4 bars instead of 361!).
    requested_spans.clear()
    t_next = t_now + timedelta(minutes=1)
    pts_refresh = await cache.fetch_klines_incremental(
        key,
        start=base + timedelta(minutes=1),
        end=t_next,
        interval_minutes=1,
        now_utc=t_next,
        fetcher=fetcher,
    )
    assert len(pts_refresh) == 361
    assert len(requested_spans) == 1
    tail_start, tail_end = requested_spans[0]
    assert tail_start == datetime(2026, 7, 10, 11, 58, tzinfo=UTC)
    assert tail_end == t_next

    # 3) Widen window backward [04:00, 12:01]: fetches only [04:00, 06:00) + tiny live tail.
    requested_spans.clear()
    earlier = base - timedelta(hours=2)
    pts_8h = await cache.fetch_klines_incremental(
        key,
        start=earlier,
        end=t_next,
        interval_minutes=1,
        now_utc=t_next,
        fetcher=fetcher,
    )
    assert len(pts_8h) == 482
    assert len(requested_spans) == 2
    assert requested_spans[0][0] == earlier
    assert requested_spans[0][1] < base
    assert requested_spans[1][0] == datetime(2026, 7, 10, 11, 59, tzinfo=UTC)


@pytest.mark.asyncio
async def test_closed_kline_cache_salvages_partial_history_error() -> None:
    cache = PairSpreadSharedCache()
    start = datetime(2026, 7, 10, 10, 0, tzinfo=UTC)
    end = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    key = ("okx", "future", "", "ETHUSDT", 1)
    calls = 0

    async def partial_then_ok(span_start: datetime, span_end: datetime) -> list[PairSpreadKlinePoint]:
        nonlocal calls
        calls += 1
        if calls == 1:
            # Simulate backward pagination failing after covering [11:00, 12:00].
            covered_pts = [
                PairSpreadKlinePoint(bucket_at=start + timedelta(minutes=m), close=200.0 + m)
                for m in range(60, 121)
            ]
            raise PartialKlineHistoryError(
                "rate limited",
                covered_pts,
                start + timedelta(hours=1),
                end + timedelta(milliseconds=1),
            )
        # Second attempt should only need the uncovered prefix [10:00, 11:00) plus 2m safety tail!
        assert span_start in (start, end - timedelta(minutes=2))
        return [
            PairSpreadKlinePoint(bucket_at=span_start + timedelta(minutes=m), close=150.0 + m)
            for m in range(int((span_end - span_start).total_seconds() // 60) + 1)
        ]

    with pytest.raises(PartialKlineHistoryError):
        await cache.fetch_klines_incremental(
            key, start=start, end=end, interval_minutes=1, now_utc=end, fetcher=partial_then_ok
        )

    recovered = await cache.fetch_klines_incremental(
        key, start=start, end=end, interval_minutes=1, now_utc=end, fetcher=partial_then_ok
    )
    assert len(recovered) == 121


@pytest.mark.asyncio
async def test_query_runs_klines_current_and_funding_concurrently_and_skips_oi_when_disabled() -> None:
    now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)

    class TimedService(PairSpreadQueryService):
        def __init__(self) -> None:
            super().__init__()
            self.oi_called = False

        async def _fetch_klines(self, exchange: str, symbol: str, start, end, interval_minutes: int):
            await asyncio.sleep(0.06)
            return [PairSpreadKlinePoint(bucket_at=end - timedelta(minutes=1), close=100 if exchange == "binance" else 101)]

        async def _fetch_current_leg(self, exchange: str, symbol: str):
            await asyncio.sleep(0.06)
            return PairSpreadCurrentLeg(
                exchange=exchange,
                symbol=symbol,
                raw_symbol=symbol,
                price=100 if exchange == "binance" else 101,
                price_field="mark_price",
                timestamp=now,
            )

        async def _fetch_funding_history(self, exchange: str, symbol: str, start, end):
            await asyncio.sleep(0.06)
            return [
                PairSpreadFundingPoint(
                    exchange=exchange,
                    symbol=symbol,
                    funding_time=end - timedelta(minutes=1),
                    funding_rate_pct=0.01,
                )
            ]

        async def _query_open_interest(self, *args, **kwargs):
            self.oi_called = True
            return [], ("unavailable", "unavailable", "unavailable")

    service = TimedService()
    try:
        t0 = time.perf_counter()
        result = await service.query(
            PairSpreadLegQuery(exchange="binance", symbol="btc"),
            PairSpreadLegQuery(exchange="okx", symbol="btc"),
            hours=1,
            interval_minutes=1,
            now=now,
            include_open_interest=False,
        )
        elapsed = time.perf_counter() - t0
    finally:
        await service.aclose()

    # Sequential K-lines (60ms) + Current/Funding (60ms) would be >= 120ms; parallel finishes ~65ms.
    assert elapsed < 0.115
    assert service.oi_called is False
    assert result.open_interest == []
    assert result.open_interest_source == "unavailable"
    assert len(result.funding_history) == 2


@pytest.mark.asyncio
async def test_shared_metadata_and_okx_limit_300_across_service_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(pair_spread_query_module, "utc_now", lambda: now)
    cache = PairSpreadSharedCache()
    counts: dict[str, int] = {}
    okx_limits: list[str] = []
    hl_mark_px = ["50.0"]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        counts[path] = counts.get(path, 0) + 1
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json={
                "symbols": [{"symbol": "BTCUSDT", "contractType": "PERPETUAL", "status": "TRADING"}]
            })
        if path == "/fapi/v1/fundingInfo":
            return httpx.Response(200, json=[{"symbol": "BTCUSDT", "fundingIntervalHours": 8}])
        if path == "/fapi/v1/premiumIndex":
            return httpx.Response(200, json={"markPrice": "100", "indexPrice": "100", "lastFundingRate": "0.0001"})
        if path == "/fapi/v1/ticker/bookTicker":
            return httpx.Response(200, json={"bidPrice": "99.9", "askPrice": "100.1", "time": int(now.timestamp() * 1000)})
        if path in ("/fapi/v1/ticker/24hr", "/fapi/v1/openInterest", "/futures/data/globalLongShortAccountRatio"):
            return httpx.Response(200, json={})
        if path in ("/api/v5/market/candles", "/api/v5/market/history-candles"):
            q = parse_qs(urlparse(str(request.url)).query)
            okx_limits.extend(q.get("limit", []))
            ts_ms = int((now - timedelta(minutes=1)).timestamp() * 1000)
            return httpx.Response(200, json={"code": "0", "data": [[str(ts_ms), "100", "100", "100", "100", "1", "1", "100", "1"]]})
        if path == "/info":
            import json as _json
            body = _json.loads(request.content.decode("utf-8"))
            t = body.get("type")
            counts[f"hl:{t}"] = counts.get(f"hl:{t}", 0) + 1
            if t == "perpDexs":
                return httpx.Response(200, json=[{"name": "xyz", "fullName": "XYZ"}])
            if t == "metaAndAssetCtxs":
                if body.get("dex") == "xyz":
                    return httpx.Response(200, json=[
                        {"universe": [{"name": "xyz:NVDA"}]},
                        [{"markPx": hl_mark_px[0], "oraclePx": "49.5", "midPx": hl_mark_px[0], "funding": "0.0001", "openInterest": "100"}],
                    ])
                return httpx.Response(200, json=[{"universe": [{"name": "BTC"}]}, [{"markPx": "100"}]])
            if t == "l2Book":
                return httpx.Response(200, json={"levels": [[{"px": hl_mark_px[0]}], [{"px": hl_mark_px[0]}]]})
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        s1 = PairSpreadQueryService(client=client, shared_cache=cache)
        s2 = PairSpreadQueryService(client=client, shared_cache=cache)

        leg_b1 = await s1._fetch_binance_like_current("https://fapi.binance.com", "binance", "BTCUSDT")
        leg_b2 = await s2._fetch_binance_like_current("https://fapi.binance.com", "binance", "BTCUSDT")
        assert leg_b1.contract_size_multiplier == 1.0
        assert leg_b2.contract_size_multiplier == 1.0
        # exchangeInfo and fundingInfo fetched only once across separate service instances!
        assert counts["/fapi/v1/exchangeInfo"] == 1
        assert counts["/fapi/v1/fundingInfo"] == 1

        # Hyperliquid perpDexs cached across instances, while live markPx refreshes per request!
        hl1 = await s1._fetch_hyperliquid_current("NVDAUSDT")
        hl_mark_px[0] = "52.5"
        hl2 = await s2._fetch_hyperliquid_current("NVDAUSDT")
        assert hl1.mark_price == pytest.approx(50.0)
        assert hl2.mark_price == pytest.approx(52.5)
        assert counts["hl:perpDexs"] == 1

        # OKX near-24h 1m uses /api/v5/market/candles with limit=300.
        klines = await s1._fetch_okx_klines("BTCUSDT", now - timedelta(minutes=2), now, 1)
        assert len(klines) == 1
        assert okx_limits and set(okx_limits) == {"300"}
        assert counts["/api/v5/market/candles"] >= 1


@pytest.mark.asyncio
async def test_seven_day_1m_window_keeps_all_10081_points_and_exact_chunk_boundaries() -> None:
    cache = PairSpreadSharedCache()
    end = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
    start = end - timedelta(hours=168)
    spans: list[tuple[datetime, datetime]] = []

    async def fetcher(span_start: datetime, span_end: datetime) -> list[PairSpreadKlinePoint]:
        spans.append((span_start, span_end))
        count = int((span_end - span_start).total_seconds() // 60) + 1
        return [
            PairSpreadKlinePoint(bucket_at=span_start + timedelta(minutes=m), close=100.0)
            for m in range(count)
        ]

    pts = await cache.fetch_klines_incremental(
        ("binance", "future", "", "BTCUSDT", 1),
        start=start,
        end=end,
        interval_minutes=1,
        now_utc=end,
        fetcher=fetcher,
    )
    assert len(pts) == 10_081
    assert pts[0].bucket_at == start
    assert pts[-1].bucket_at == end

    # Subsequent refresh 1m later only fetches the tail, not the 7-day history!
    spans.clear()
    pts_next = await cache.fetch_klines_incremental(
        ("binance", "future", "", "BTCUSDT", 1),
        start=start + timedelta(minutes=1),
        end=end + timedelta(minutes=1),
        interval_minutes=1,
        now_utc=end + timedelta(minutes=1),
        fetcher=fetcher,
    )
    assert len(pts_next) == 10_081
    assert len(spans) == 1
    assert spans[0][0] == end - timedelta(minutes=2)

    # Exact chunk boundary and single-point boundary include end_ms.
    assert PairSpreadQueryService._build_ms_chunks(1000, 1000, 60_000) == [(1000, 1000)]
    exact_boundary = PairSpreadQueryService._build_ms_chunks(0, 1500 * 60_000, 1500 * 60_000)
    assert exact_boundary[-1][1] == 1500 * 60_000


@pytest.mark.asyncio
async def test_mobile_summary_and_card_history_fallback_for_implicit_hyperliquid_dex() -> None:
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.api.routes_mobile import _history_for_pair
    from app.models.market import MarketSnapshot, MarketType
    from app.services.mobile_summary import summary as build_mobile_summary
    from app.services.snapshot_store import SnapshotStore

    now = datetime.now(UTC)

    def snap(exchange: str, base: str, bid: float, ask: float, *, dex: str | None = None) -> MarketSnapshot:
        return MarketSnapshot(
            symbol=f"{base}USDT",
            base=base,
            raw_symbol=f"{dex}:{base}" if dex else base,
            dex=dex,
            market_type=MarketType.FUTURE,
            exchange=exchange,
            bid=bid,
            ask=ask,
            timestamp=now,
        )

    xau_cl = {
        "id": "CkRKYyLBKh",
        "name": "XAU-CL",
        "type": "FR",
        "status": True,
        "buyEx": "gc-lighter",
        "sellEx": "hl",
        "regressionValue": 50,
    }
    unitree = {
        "id": "nZxnw8x1Wx",
        "name": "UNITREE",
        "type": "FF",
        "status": True,
        "buyEx": "hl",
        "sellEx": "hl",
        "aHlDex": "para",
        "aEffectiveHlDex": "para",
    }
    ambiguous_non_xyz = {
        "id": "ambig",
        "name": "DUAL",
        "type": "FF",
        "status": True,
        "buyEx": "binance",
        "sellEx": "hl",
    }

    store = SnapshotStore()
    store.set_all_markets(
        [
            snap("lighter", "XAU", 3000.0, 3001.0),
            snap("hyperliquid", "CL", 60.0, 60.1, dex="xyz"),
            snap("hyperliquid", "UNITREE", 10.0, 10.1, dex="para"),
            snap("hyperliquid", "UNITREE", 10.2, 10.3, dex="xyz"),
            snap("binance", "DUAL", 5.0, 5.1),
            snap("hyperliquid", "DUAL", 5.0, 5.1, dex="para"),
            snap("hyperliquid", "DUAL", 5.2, 5.3, dex="flx"),
        ]
    )

    point = SimpleNamespace(bucket_at=now, leg1_close=3000.0, leg2_close=60.0)
    warm_query = AsyncMock(return_value=SimpleNamespace(points=[point]))
    warm_service = SimpleNamespace(query=warm_query, aclose=AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                snapshot_store=store,
                astro_client=SimpleNamespace(_pairs_cached_at=0.0),
                pair_spread_query_service_factory=lambda: warm_service,
            )
        )
    )

    mobile = await build_mobile_summary(request, [xau_cl, unitree, ambiguous_non_xyz])
    by_id = {card.id: card for card in mobile.cards}
    assert by_id["CkRKYyLBKh"].dex_b == "xyz"
    assert by_id["CkRKYyLBKh"].raw_symbol_b == "xyz:CL"
    assert by_id["CkRKYyLBKh"].metric_error == ""
    assert (by_id["nZxnw8x1Wx"].dex_a, by_id["nZxnw8x1Wx"].dex_b) == ("para", "xyz")
    assert (by_id["nZxnw8x1Wx"].raw_symbol_a, by_id["nZxnw8x1Wx"].raw_symbol_b) == (
        "para:UNITREE",
        "xyz:UNITREE",
    )
    assert by_id["nZxnw8x1Wx"].metric_error == ""
    assert by_id["ambig"].dex_b == "main"
    assert by_id["ambig"].metric_error == "未找到 Hyperliquid 永续实时行情"

    # Warm snapshot_store path resolves implicit dex="xyz" with zero upstream DEX calls.
    await _history_for_pair(request, xau_cl, 24)
    leg_a, leg_b = warm_query.await_args.args
    assert (leg_a.exchange, leg_b.exchange, leg_b.symbol, leg_b.dex) == (
        "lighter",
        "hyperliquid",
        "CLUSDT",
        "xyz",
    )

    await _history_for_pair(request, unitree, 24)
    leg_a, leg_b = warm_query.await_args.args
    assert (leg_a.dex, leg_b.dex) == ("para", "xyz")

    # Cold snapshot_store path resolves via PairSpreadQueryService.resolve_default_hyperliquid_dex.
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        info_type = body.get("type")
        dex = body.get("dex", "")
        if info_type == "perpDexs":
            return httpx.Response(200, json=[None, {"name": "xyz"}, {"name": "para"}, {"name": "flx"}])
        if info_type == "metaAndAssetCtxs":
            universes = {
                "": [{"name": "BTC"}],
                "xyz": [{"name": "xyz:CL"}, {"name": "xyz:UNITREE"}],
                "para": [{"name": "para:UNITREE"}],
                "flx": [{"name": "flx:SOLO"}],
            }
            assets = universes.get(dex, [])
            ctxs = [{"markPx": "10", "funding": "0"} for _ in assets]
            return httpx.Response(200, json=[{"universe": assets}, ctxs])
        if info_type == "candleSnapshot":
            coin = body.get("req", {}).get("coin")
            assert coin in {"xyz:UNITREE", "para:UNITREE"}
            ms = int(now.timestamp() // 60 * 60 * 1000)
            px = "10.2" if coin == "xyz:UNITREE" else "10.0"
            return httpx.Response(200, json=[{"t": ms, "c": px}])
        raise AssertionError(f"unexpected request: {body}")

    cache = PairSpreadSharedCache()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        cold_store = SnapshotStore()
        cold_request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    snapshot_store=cold_store,
                    pair_spread_query_service_factory=lambda: PairSpreadQueryService(
                        client=client, shared_cache=cache
                    ),
                )
            )
        )
        history = await _history_for_pair(cold_request, unitree, 1)
        assert len(history.points) == 1
        assert history.points[0].open_spread == pytest.approx((10.2 - 10.0) / 10.1 * 100)

        probe = PairSpreadQueryService(client=client, shared_cache=cache)
        assert await probe.resolve_default_hyperliquid_dex("BTCUSDT") == "main"
        assert await probe.resolve_default_hyperliquid_dex("CL") == "xyz"
        assert await probe.resolve_default_hyperliquid_dex("CLUSDT") == "xyz"
        assert await probe.resolve_default_hyperliquid_dex("UNITREEUSDT") == "xyz"
        assert await probe.resolve_default_hyperliquid_dex("SOLOUSDT") == "flx"

        from fastapi import HTTPException

        with pytest.raises(HTTPException) as malformed_exc:
            await _history_for_pair(
                cold_request,
                {"id": "bad", "name": ":BTC", "type": "FF", "buyEx": "hl", "sellEx": "binance"},
                1,
            )
        assert malformed_exc.value.status_code == 422


@pytest.mark.asyncio
async def test_okx_recent_1m_uses_candles_with_history_fallback_and_old_window_uses_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import okx_history

    now = datetime(2026, 12, 29, 8, 0, tzinfo=UTC)
    monkeypatch.setattr(pair_spread_query_module, "utc_now", lambda: now)
    fast_limiter = okx_history.OkxHistoryLimiter(interval_seconds=0.0)
    monkeypatch.setattr(okx_history, "get_okx_candles_limiter", lambda: fast_limiter)
    monkeypatch.setattr(okx_history, "get_okx_history_limiter", lambda: fast_limiter)

    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        after_param = request.url.params.get("after")
        if after_param is None:
            return httpx.Response(200, json={"code": "0", "data": []})
        after_ms = int(after_param)
        if request.url.path == "/api/v5/market/candles":
            # 模拟 candles 仅覆盖最近 100 分钟，更早的回落 history-candles。
            cutoff_ms = int((now - timedelta(minutes=100)).timestamp() * 1000)
            if after_ms <= cutoff_ms:
                return httpx.Response(200, json={"code": "0", "data": []})
            rows = [
                [str(int((now - timedelta(minutes=m)).timestamp() * 1000)), "100", "100", "100", "100", "1", "1", "100", "1"]
                for m in range(1, 101)
                if int((now - timedelta(minutes=m)).timestamp() * 1000) < after_ms
            ]
            return httpx.Response(200, json={"code": "0", "data": rows})
        start_ms = int((now - timedelta(minutes=120)).timestamp() * 1000)
        rows = [
            [str(int((now - timedelta(minutes=m)).timestamp() * 1000)), "99", "99", "99", "99", "1", "1", "99", "1"]
            for m in range(101, 121)
            if start_ms <= int((now - timedelta(minutes=m)).timestamp() * 1000) < after_ms
        ]
        return httpx.Response(200, json={"code": "0", "data": rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = PairSpreadQueryService(client)
        pts = await svc._fetch_okx_klines("BTCUSDT", now - timedelta(minutes=120), now, 1)
        assert len(pts) == 120
        assert "/api/v5/market/candles" in paths
        assert "/api/v5/market/history-candles" in paths

        paths.clear()
        old_end = now - timedelta(days=3)
        await svc._fetch_okx_klines("BTCUSDT", old_end - timedelta(minutes=60), old_end, 1)
        assert paths and set(paths) == {"/api/v5/market/history-candles"}


@pytest.mark.asyncio
async def test_lighter_24h_1m_fetches_chunks_concurrently_and_preserves_partial_on_error() -> None:
    now = datetime(2026, 12, 29, 8, 0, tzinfo=UTC)
    start = now - timedelta(hours=24)
    active = 0
    max_active = 0
    fail_first = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        if request.url.path.endswith("/orderBookDetails"):
            return httpx.Response(200, json={
                "code": 200,
                "order_book_details": [{"symbol": "BTC", "status": "active", "market_id": 1}],
            })
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.03)
            s_ts = int(request.url.params["start_timestamp"])
            e_ts = int(request.url.params["end_timestamp"])
            if fail_first and s_ts == int(start.timestamp()):
                return httpx.Response(500, json={"error": "boom"})
            return httpx.Response(200, json={
                "code": 200,
                "c": [{"t": t * 1000, "c": 100.0, "V": 10.0} for t in range(s_ts, e_ts + 1, 60)],
            })
        finally:
            active -= 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = PairSpreadQueryService(client)
        pts = await svc._fetch_lighter_klines("BTCUSDT", start, now - timedelta(minutes=1), 1)
        assert len(pts) == 1440
        assert max_active == 3

        fail_first = True
        with pytest.raises(PartialKlineHistoryError) as caught:
            await svc._fetch_lighter_klines("BTCUSDT", start, now - timedelta(minutes=1), 1)
        assert len(caught.value.points) == 940
        assert caught.value.covered_end == now - timedelta(minutes=1) + timedelta(milliseconds=1)


def test_okx_candles_limiter_is_independent_and_faster_than_history() -> None:
    from app.services import okx_history

    async def _check():
        c_lim = okx_history.get_okx_candles_limiter()
        h_lim = okx_history.get_okx_history_limiter()
        assert c_lim is not h_lim
        assert c_lim.interval_seconds == pytest.approx(0.08)
        assert h_lim.interval_seconds == pytest.approx(0.25)

    asyncio.run(_check())

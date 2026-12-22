import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_mobile_api import mobile_app  # noqa: F401 - production session guard
from test_mobile_pins import login

from app.api.mobile_index_components import (
    CACHE_MAX_SYMBOLS,
    FULL_CACHE_TTL_SECONDS,
    NEGATIVE_CACHE_TTL_SECONDS,
    TRANSIENT_CACHE_TTL_SECONDS,
    MobileIndexComponentCache,
    _build_component_items,
    _compute_weights_pct,
)
from app.models.index_component import (
    IndexComponent,
    IndexComponentSnapshot,
)
from app.models.market import MarketSnapshot, MarketType
from app.runtime import cache_census as census
from app.services.snapshot_store import SnapshotStore

ENDPOINT = "/api/mobile/triage/index-components"
NOW = datetime(2026, 12, 23, 0, 0, tzinfo=UTC)


def _market(
    exchange: str,
    symbol: str,
    *,
    raw_symbol: str | None = None,
    quote: str = "USDT",
    index_price: float | None = 100.0,
    alias_original: str | None = None,
    alias_mult: float = 1.0,
    market_type: MarketType = MarketType.FUTURE,
    ts: datetime = NOW,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT").removesuffix("USDC"),
        quote=quote,
        exchange=exchange,
        market_type=market_type,
        bid=100.0,
        ask=100.1,
        index_price=index_price,
        mark_price=index_price,
        timestamp=ts,
        raw_symbol=raw_symbol or symbol,
        symbol_alias_original_symbol=alias_original,
        symbol_alias_price_multiplier=alias_mult,
    )


def _snap(
    exchange: str,
    symbol: str,
    components: list[IndexComponent],
    *,
    source: str = "test-source",
    observed_at: datetime = NOW,
    index_price: float | None = None,
) -> IndexComponentSnapshot:
    return IndexComponentSnapshot.from_components(
        exchange=exchange,
        symbol=symbol,
        components=components,
        source=source,
        observed_at=observed_at,
        index_price=index_price,
    )


class _FakeProvider:
    def __init__(self, exchange: str, handler):
        self.exchange = exchange
        self.handler = handler
        self.calls: list[MarketSnapshot] = []
        self.client = SimpleNamespace(aclose=AsyncMock())

    async def fetch_market_component(self, market: MarketSnapshot) -> IndexComponentSnapshot | None:
        self.calls.append(market)
        return await self.handler(market)


@pytest.fixture
async def phone(mobile_app):  # noqa: F811 - imported fixture
    app, client = mobile_app
    totp_window = int(time.time() // 30)
    await login(client, "mobile_readonly", totp_window - 1)
    clock = SimpleNamespace(now=1000.0)
    cache = MobileIndexComponentCache(clock=lambda: clock.now, now_fn=lambda: NOW, per_call_timeout=0.15)
    app.state.mobile_index_component_cache = cache
    store = SnapshotStore()
    app.state.snapshot_store = store
    yield app, client, store, cache, clock


def test_weight_normalization_and_sorting():
    # 0..1 比例权重 -> 0..100%，空值排最后
    items_frac = _build_component_items([
        IndexComponent(source="okx", symbol="ETHUSDT", weight=None, price=2000.0),
        IndexComponent(source="gate", symbol="ETHUSDT", weight=0.3, price=1999.0),
        IndexComponent(source="binance", symbol="ETHUSDT", weight=0.7, price=2001.0),
    ])
    assert [(i.source, i.weight_pct) for i in items_frac] == [
        ("binance", 70.0),
        ("gate", 30.0),
        ("okx", None),
    ]

    # 0..100 百分权重保持原值
    items_pct = _build_component_items([
        IndexComponent(source="bybit", symbol="ETHUSDT", weight=30.0, price=2000.0),
        IndexComponent(source="binance", symbol="ETHUSDT", weight=70.0, price=2001.0),
    ])
    assert [(i.source, i.weight_pct) for i in items_pct] == [
        ("binance", 70.0),
        ("bybit", 30.0),
    ]

    # 全 None 等权 100 / N
    weights_none = _compute_weights_pct([
        IndexComponent(source="a", symbol="X", weight=None),
        IndexComponent(source="b", symbol="X", weight=None),
        IndexComponent(source="c", symbol="X", weight=None),
    ])
    assert all(v == 33.33 for v in weights_none.values())


def test_cache_census_registers_mobile_index_component_cache():
    assert "mobile_index_component_cache._entries" in census.SERVICE_PATHS
    assert "mobile_index_component_cache._negative_until" in census.SERVICE_PATHS
    cache = MobileIndexComponentCache()
    targets = census.build_census_targets(SimpleNamespace(mobile_index_component_cache=cache))
    names = {t.name for t in targets}
    assert "mobile_index_component_cache._entries" in names
    assert "mobile_index_component_cache._negative_until" in names


async def test_unauthenticated_and_invalid_symbol_rejected(mobile_app):  # noqa: F811
    _, client = mobile_app
    unauth = await client.get(ENDPOINT, params={"symbol": "ETHUSDT"})
    assert unauth.status_code == 401

    totp_window = int(time.time() // 30)
    await login(client, "mobile_readonly", totp_window - 1)
    bad = await client.get(ENDPOINT, params={"symbol": "ETH USDT!"})
    assert bad.status_code == 422


async def test_exact_db_isolation_index_backfill_and_sanitized_changes(phone):
    app, client, store, _, _ = phone
    repo = app.state.index_component_repo

    store.set_markets([
        _market("binance", "ETHUSDT", index_price=3001.5),
        _market("okx", "ETHUSDT", index_price=3000.0),
        _market("hyperliquid", "ETHUSDT", index_price=3000.5),
        # 构造同所 USDC 与 USDT 并存，USDT 必须胜出
        _market("bybit", "ETHUSDT", raw_symbol="ETHUSDC", quote="USDC", index_price=2999.0),
        _market("bybit", "ETHUSDT", raw_symbol="ETHUSDT", quote="USDT", index_price=3002.0),
    ])

    old_eth = _snap(
        "binance", "ETHUSDT",
        [
            IndexComponent(source="binance", symbol="ETHUSDT", weight=0.6, price=3001.0),
            IndexComponent(source="okx", symbol="ETH-USDT", weight=0.4, price=3000.0),
        ],
        observed_at=NOW - timedelta(hours=1),
    )
    new_eth = _snap(
        "binance", "ETHUSDT",
        [
            IndexComponent(source="binance", symbol="ETHUSDT", weight=0.5, price=3002.0),
            IndexComponent(source="okx", symbol="ETH-USDT", weight=0.3, price=3000.0),
            IndexComponent(source="gate", symbol="ETH_USDT", weight=0.2, price=2999.0),
        ],
        observed_at=NOW - timedelta(minutes=5),
    )
    steth = _snap(
        "binance", "STETHUSDT",
        [IndexComponent(source="curve", symbol="STETHUSDT", weight=1.0, price=2990.0)],
        observed_at=NOW - timedelta(minutes=1),
    )
    steth_old = _snap(
        "binance", "STETHUSDT",
        [IndexComponent(source="curve", symbol="STETHUSDT", weight=0.8, price=2990.0)],
        observed_at=NOW - timedelta(minutes=10),
    )

    await repo.upsert_snapshot(new_eth)
    await repo.upsert_snapshot(steth)
    await repo.create_change(
        baseline=old_eth, current=new_eth,
        added_components=[new_eth.components[0]], removed_components=[], changed_components=[],
        alert_status="sent",
    )
    await repo.create_change(
        baseline=steth_old, current=steth,
        added_components=[], removed_components=[], changed_components=[],
        alert_status="sent",
    )
    # 超过 7 天的旧变更应被过滤
    ancient_old = _snap("okx", "ETHUSDT", [IndexComponent(source="okx", symbol="ETH-USDT", weight=1.0)], observed_at=NOW - timedelta(days=10))
    ancient_new = _snap("okx", "ETHUSDT", [IndexComponent(source="gate", symbol="ETH_USDT", weight=1.0)], observed_at=NOW - timedelta(days=9))
    await repo.create_change(
        baseline=ancient_old, current=ancient_new,
        added_components=[], removed_components=[], changed_components=[],
        alert_status="muted",
    )

    # OKX 实抓返回 None 模拟缺失；Bybit 实抓成功
    async def okx_none(_market):
        return None

    async def bybit_ok(m: MarketSnapshot):
        assert m.raw_symbol == "ETHUSDT"  # 确认选中 USDT 而非 USDC
        return _snap(
            "bybit", "ETHUSDT",
            [IndexComponent(source="binance", symbol="ETHUSDT", weight=1.0, price=3002.0)],
            source="bybit-live",
            observed_at=NOW,
            index_price=3002.5,
        )

    app.state.index_component_provider = SimpleNamespace(
        providers=[_FakeProvider("okx", okx_none), _FakeProvider("bybit", bybit_ok)]
    )

    resp = await client.get(
        ENDPOINT,
        params={"symbol": "ETH", "buy_exchange": "bybit", "sell_exchange": "binance"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "ETHUSDT"
    assert body["source_mode"] == "db_plus_live"
    assert body["supported_exchanges"] == ["binance", "okx", "bybit", "bitget", "gate"]
    # 买卖腿置顶：bybit 在前，binance 在后
    assert [s["exchange"] for s in body["snapshots"]] == ["bybit", "binance"]
    # DB 快照无 index_price 时回填为活跃市场 1x 指数价
    bn_snap = body["snapshots"][1]
    assert bn_snap["from_cache"] is True
    assert bn_snap["index_price"] == 3001.5
    # STETHUSDT 严格隔离，未串入 ETHUSDT
    assert all(c["source"] != "curve" for s in body["snapshots"] for c in s["components"])
    assert len(body["recent_changes"]) == 1
    change = body["recent_changes"][0]
    assert change["exchange"] == "binance"
    assert change["symbol"] == "ETHUSDT"
    assert change["added_sources"] == ["gate"]
    assert "old_hash" not in change
    assert "new_hash" not in change
    assert "alert_status" not in change
    # hyperliquid 是 DEX，绝不混入 missing_exchanges
    assert body["missing_exchanges"] == ["okx"]
    # 零写库：watchlist 未写入，bybit 实抓快照未落库
    assert await repo.get_snapshot("bybit", "ETHUSDT") is None
    assert await repo.list_watch_items() == []
    # 共享 ExchangeAdapter.aclose 严格 0 次调用
    for prov in app.state.index_component_provider.providers:
        assert prov.client.aclose.await_count == 0


async def test_1000x_alias_normalization_and_no_component_price_mutation(phone):
    app, client, store, _, _ = phone
    seen_symbol = None

    async def binance_pepe(m: MarketSnapshot):
        nonlocal seen_symbol
        seen_symbol = m.symbol
        return _snap(
            "binance",
            "1000PEPEUSDT",
            [IndexComponent(source="binance", symbol="PEPEUSDT", weight=1.0, price=0.0123)],
            source="binance-fapi-constituents",
            index_price=0.012,
        )

    store_market = _market(
        "binance",
        "PEPEUSDT",
        raw_symbol="1000PEPEUSDT",
        index_price=0.000012,
        alias_original="1000PEPEUSDT",
        alias_mult=0.001,
    )
    store.set_markets([store_market])
    prov = _FakeProvider("binance", binance_pepe)
    app.state.index_component_provider = SimpleNamespace(providers=[prov])

    resp = await client.get(ENDPOINT, params={"symbol": "PEPEUSDT"})
    assert resp.status_code == 200
    body = resp.json()
    assert seen_symbol == "1000PEPEUSDT"
    # 原快照不可变
    assert store_market.symbol == "PEPEUSDT"
    assert len(body["snapshots"]) == 1
    snap = body["snapshots"][0]
    assert snap["raw_symbol"] == "1000PEPEUSDT"
    assert snap["index_price"] == pytest.approx(0.000012)
    # 不篡改 components[].price，由 raw_symbol 透明透传给前端提示
    assert snap["components"][0]["price"] == pytest.approx(0.0123)
    assert prov.client.aclose.await_count == 0


async def test_tiered_ttl_negative_cache_rate_limit_and_adapter_never_closed(phone):
    app, client, store, cache, clock = phone
    store.set_markets([
        _market("binance", "SOLUSDT", index_price=180.0),
        _market("okx", "SOLUSDT", index_price=180.1),
    ])
    calls = {"binance": 0, "okx": 0}
    mode = {"okx": "timeout"}

    async def binance_ok(m: MarketSnapshot):
        calls["binance"] += 1
        return _snap("binance", "SOLUSDT", [IndexComponent(source="binance", symbol="SOLUSDT", weight=1.0)], index_price=180.0)

    async def okx_dynamic(m: MarketSnapshot):
        calls["okx"] += 1
        if mode["okx"] == "timeout":
            await asyncio.sleep(0.5)
        if mode["okx"] == "404":
            req = httpx.Request("GET", "https://www.okx.com/api/v5/market/index-components?index=SOL-USDT")
            res = httpx.Response(404, request=req)
            raise httpx.HTTPStatusError("not found", request=req, response=res)
        return _snap("okx", "SOLUSDT", [IndexComponent(source="okx", symbol="SOL-USDT", weight=1.0)], index_price=180.1)

    bn = _FakeProvider("binance", binance_ok)
    okx = _FakeProvider("okx", okx_dynamic)
    app.state.index_component_provider = SimpleNamespace(providers=[bn, okx])

    # 第 1 次：OKX 超时 -> transient_failure=True -> TTL 10s
    r1 = await client.get(ENDPOINT, params={"symbol": "SOLUSDT"})
    assert r1.status_code == 200
    assert r1.json()["missing_exchanges"] == ["okx"]
    assert (calls["binance"], calls["okx"]) == (1, 1)

    # 9s 内命中缓存（不再打上游）
    clock.now += 9.0
    r2 = await client.get(ENDPOINT, params={"symbol": "SOLUSDT", "buy_exchange": "okx"})
    assert r2.status_code == 200
    assert r2.json()["snapshots"][0]["from_cache"] is True
    assert (calls["binance"], calls["okx"]) == (1, 1)

    # 超过 10s 过期重抓，OKX 返回 404 -> 写入 600s 负缓存，不再视为瞬时失败 -> TTL 60s
    clock.now += TRANSIENT_CACHE_TTL_SECONDS
    mode["okx"] = "404"
    r3 = await client.get(ENDPOINT, params={"symbol": "SOLUSDT"})
    assert r3.status_code == 200
    assert (calls["binance"], calls["okx"]) == (2, 2)

    # 50s 内命中 60s 正向缓存
    clock.now += 50.0
    r4 = await client.get(ENDPOINT, params={"symbol": "SOLUSDT"})
    assert r4.status_code == 200
    assert (calls["binance"], calls["okx"]) == (2, 2)

    # 60s 过期重抓：OKX 仍处于 600s 负缓存，不会再打 OKX
    clock.now += FULL_CACHE_TTL_SECONDS
    r5 = await client.get(ENDPOINT, params={"symbol": "SOLUSDT"})
    assert r5.status_code == 200
    assert (calls["binance"], calls["okx"]) == (3, 2)

    # refresh=True 受 5s 会话限频保护
    r_ref1 = await client.get(ENDPOINT, params={"symbol": "SOLUSDT", "refresh": "true"})
    assert r_ref1.status_code == 200
    r_ref2 = await client.get(ENDPOINT, params={"symbol": "SOLUSDT", "refresh": "true"})
    assert r_ref2.status_code == 429

    # 负缓存到期后 OKX 恢复
    clock.now += NEGATIVE_CACHE_TTL_SECONDS + 10.0
    mode["okx"] = "ok"
    r6 = await client.get(ENDPOINT, params={"symbol": "SOLUSDT", "refresh": "true"})
    assert r6.status_code == 200
    assert sorted(s["exchange"] for s in r6.json()["snapshots"]) == ["binance", "okx"]
    assert r6.json()["missing_exchanges"] == []
    assert bn.client.aclose.await_count == 0
    assert okx.client.aclose.await_count == 0


async def test_single_flight_and_shield_survive_caller_cancel(phone):
    app, _, store, cache, _ = phone
    store.set_markets([_market("binance", "BTCUSDT", index_price=95000.0)])
    started = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    async def slow_bn(m: MarketSnapshot):
        nonlocal call_count
        call_count += 1
        started.set()
        await release.wait()
        return _snap("binance", "BTCUSDT", [IndexComponent(source="binance", symbol="BTCUSDT", weight=1.0)], index_price=95000.0)

    prov = _FakeProvider("binance", slow_bn)
    app.state.index_component_provider = SimpleNamespace(providers=[prov])

    t1 = asyncio.create_task(cache.get(app.state, session_hash="s1", symbol="BTCUSDT"))
    await started.wait()
    t2 = asyncio.create_task(cache.get(app.state, session_hash="s2", symbol="BTCUSDT"))
    await asyncio.sleep(0.02)
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    release.set()
    res = await t2
    assert res.symbol == "BTCUSDT"
    assert call_count == 1
    assert prov.client.aclose.await_count == 0
    assert len(cache._entries) <= CACHE_MAX_SYMBOLS


async def test_refresh_isolated_from_inflight_normal_and_prevents_stale_overwrite(phone):
    app, _, store, cache, _ = phone
    repo = app.state.index_component_repo
    store.set_markets([_market("binance", "ARBUSDT", index_price=1.0)])
    # 预置 DB 旧快照（正常请求只读 DB 不实抓）
    await repo.upsert_snapshot(
        _snap("binance", "ARBUSDT", [IndexComponent(source="okx", symbol="ARBUSDT", weight=1.0)], source="db-old")
    )

    normal_started = asyncio.Event()
    normal_release = asyncio.Event()
    orig_list = repo.list_snapshots_exact

    async def slow_list_snapshots(symbols):
        normal_started.set()
        await normal_release.wait()
        return await orig_list(symbols)

    live_calls = 0

    async def live_bn(m: MarketSnapshot):
        nonlocal live_calls
        live_calls += 1
        return _snap("binance", "ARBUSDT", [IndexComponent(source="binance", symbol="ARBUSDT", weight=1.0)], source="live-new", index_price=1.01)

    app.state.index_component_provider = SimpleNamespace(providers=[_FakeProvider("binance", live_bn)])
    # 让正常请求的 DB 查询卡住，并发到达 refresh=True 必须独立实抓而不搭车旧 DB 快照
    repo.list_snapshots_exact = slow_list_snapshots
    t_normal = asyncio.create_task(cache.get(app.state, session_hash="s1", symbol="ARBUSDT", refresh=False))
    await normal_started.wait()
    repo.list_snapshots_exact = orig_list

    refreshed = await cache.get(app.state, session_hash="s2", symbol="ARBUSDT", refresh=True)
    assert live_calls == 1
    assert refreshed.snapshots[0].source == "live-new"

    # 放行慢 normal，其旧 DB 结果绝不得覆盖新实抓缓存
    normal_release.set()
    await t_normal
    cached = await cache.get(app.state, session_hash="s3", symbol="ARBUSDT", refresh=False)
    assert cached.snapshots[0].source == "live-new"
    assert live_calls == 1


async def test_raw_1000x_symbol_query_canonicalizes_and_merges_all_venues(phone):
    app, client, store, cache, _ = phone
    store.set_markets([
        _market("binance", "PEPEUSDT", raw_symbol="1000PEPEUSDT", index_price=0.000012, alias_original="1000PEPEUSDT", alias_mult=0.001),
        _market("okx", "PEPEUSDT", raw_symbol="PEPE-USDT-SWAP", index_price=0.0000121),
    ])

    async def bn_pepe(m: MarketSnapshot):
        return _snap("binance", "1000PEPEUSDT", [IndexComponent(source="binance", symbol="PEPEUSDT", weight=1.0)], index_price=0.012)

    async def okx_pepe(m: MarketSnapshot):
        return _snap("okx", "PEPEUSDT", [IndexComponent(source="okx", symbol="PEPE-USDT", weight=1.0)], index_price=0.0000121)

    app.state.index_component_provider = SimpleNamespace(
        providers=[_FakeProvider("binance", bn_pepe), _FakeProvider("okx", okx_pepe)]
    )
    resp = await client.get(ENDPOINT, params={"symbol": "1000PEPEUSDT"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "PEPEUSDT"
    assert sorted(s["exchange"] for s in body["snapshots"]) == ["binance", "okx"]
    assert list(cache._entries.keys()) == ["PEPEUSDT"]

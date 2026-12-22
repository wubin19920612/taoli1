"""Hyperliquid 全链路限频与缓存退避专项回归测试。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from app.exchanges import hyperliquid as hl_module
from app.exchanges.base import ExchangeRequestError, is_rate_limit_error
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.exchanges.hyperliquid_bbo import HyperliquidBboStream
from app.models.market import MarketSnapshot, MarketType
from app.services.announcements import HyperliquidAnnouncementProvider
from app.services.collector import MarketCollector
from app.services.hyperliquid_trade_status import (
    HyperliquidTradeStatusError,
    HyperliquidTradeStatusService,
)
from app.services.pair_spread_cache import PairSpreadSharedCache
from app.services.pair_spread_query import PairSpreadQueryService
from app.services.snapshot_store import SnapshotStore


def _hl_meta_ctx(*assets: tuple[str, bool]) -> list[object]:
    universe = [{"name": name, "isDelisted": delisted} for name, delisted in assets]
    ctxs = [
        {"midPx": "100.0", "markPx": "100.2", "oraclePx": "99.9", "funding": "0.0001", "dayNtlVlm": "500000"}
        for _ in assets
    ]
    return [
        {"universe": universe},
        ctxs,
    ]


@pytest.mark.asyncio
async def test_exchange_adapter_does_not_retry_on_http_429() -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HyperliquidAdapter(client=client)
        with pytest.raises(ExchangeRequestError) as exc_info:
            await adapter.post_json("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})

    assert calls == 1
    assert is_rate_limit_error(exc_info.value) is True


@pytest.mark.asyncio
async def test_collector_enters_cooldown_on_partial_http_429() -> None:
    now = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)

    class _RateLimitedAdapter(HyperliquidAdapter):
        async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
            req = httpx.Request("POST", self.info_url)
            resp = httpx.Response(429, request=req)
            raise ExchangeRequestError("POST", self.info_url, httpx.HTTPStatusError("429 Too Many Requests", request=req, response=resp))

        async def fetch_future_tickers(self) -> list[MarketSnapshot]:
            return [
                MarketSnapshot(
                    symbol="BTCUSDT",
                    base="BTC",
                    quote="USDT",
                    exchange="hyperliquid",
                    market_type=MarketType.FUTURE,
                    bid=100.0,
                    ask=100.1,
                    timestamp=now,
                    raw_symbol="BTC",
                    dex="main",
                )
            ]

    adapter = _RateLimitedAdapter()
    collector = MarketCollector([adapter], SnapshotStore(), now_fn=lambda: now)
    result = await collector._poll_adapter(adapter)
    assert result.markets
    assert result.errors
    assert result.should_cool_down is True
    await adapter.client.aclose()


@pytest.mark.asyncio
async def test_hyperliquid_adapter_caches_metadata_skips_delisted_dexes_and_staggers_hip3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(hl_module, "monotonic", lambda: clock[0])
    posts: list[tuple[str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        req_type = body["type"]
        dex = body.get("dex")
        posts.append((req_type, dex))
        if req_type == "spotMetaAndAssetCtxs":
            return httpx.Response(200, json=[{"tokens": [{"index": 0, "name": "USDC"}, {"index": 1, "name": "HYPE"}], "universe": [{"name": "HYPE/USDC", "tokens": [1, 0]}]}, [{"coin": "HYPE/USDC", "midPx": "25.0", "markPx": "25.1", "dayNtlVlm": "1000000"}]])
        if req_type == "perpDexs":
            return httpx.Response(200, json=[
                None,
                {"name": "xyz"},
                {"name": "para"},
                {"name": "io"},
                {"name": "mkts"},
                {"name": "hyna"},
                {"name": "cash"},
            ])
        if req_type == "predictedFundings":
            return httpx.Response(200, json=[])
        if req_type == "perpsAtOpenInterestCap":
            return httpx.Response(200, json=["BTC"] if dex is None else [])
        if req_type == "metaAndAssetCtxs":
            if dex is None:
                return httpx.Response(200, json=_hl_meta_ctx(("BTC", False)))
            if dex in {"hyna", "cash"}:
                return httpx.Response(200, json=_hl_meta_ctx((f"{dex}:OLD", True)))
            return httpx.Response(200, json=_hl_meta_ctx((f"{dex}:A", False)))
        raise AssertionError(f"unexpected request {body}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HyperliquidAdapter(client=client)

        # 冷启动第 1 轮：完整发现并拉取，识别 hyna / cash 为全下架空 DEX
        spot1 = await adapter.fetch_spot_tickers()
        fut1 = await adapter.fetch_future_tickers()
        assert len(spot1) == 1
        assert {r.raw_symbol for r in fut1} == {"BTC", "xyz:A", "para:A", "io:A", "mkts:A"}
        # 全下架空 DEX 的下架标记仍保留在开放门禁规则中
        assert adapter._open_rules[("future", "HYNA:OLD")].trading is False
        assert adapter._open_rules[("future", "CASH:OLD")].trading is False
        assert adapter._open_rules[("future", "BTC")].at_oi_cap is True

        # 第 2 轮（+5s）：全部命中短缓存，0 REST 请求
        posts.clear()
        clock[0] += 5.0
        spot2 = await adapter.fetch_spot_tickers()
        fut2 = await adapter.fetch_future_tickers()
        assert posts == []
        assert len(spot2) == 1
        assert {r.raw_symbol for r in fut2} == {"BTC", "xyz:A", "para:A", "io:A", "mkts:A"}

        # 第 3 轮（+25s，总 +30s）：spot + main + 最多 3 个活跃 HIP-3 DEX，绝不轮询 hyna/cash
        posts.clear()
        clock[0] += 25.0
        await adapter.fetch_spot_tickers()
        fut3 = await adapter.fetch_future_tickers()
        assert {r.raw_symbol for r in fut3} == {"BTC", "xyz:A", "para:A", "io:A", "mkts:A"}
        assert ("perpDexs", None) not in posts
        assert ("predictedFundings", None) not in posts
        hip3_meta_calls = [dex for t, dex in posts if t == "metaAndAssetCtxs" and dex is not None]
        assert len(hip3_meta_calls) == hl_module.HL_HIP3_MAX_FETCH_PER_POLL
        assert "hyna" not in hip3_meta_calls and "cash" not in hip3_meta_calls

        # OI cap 125s 到期后只查活跃 DEX（main + 4 个活跃 HIP-3，绝不再查 hyna/cash）
        posts.clear()
        clock[0] += hl_module.HL_OI_CAP_REFRESH_SECONDS + 5.0
        await adapter.fetch_future_tickers()
        clock[0] += 1.0
        await adapter.fetch_future_tickers()
        oi_cap_dexes = {dex or "main" for t, dex in posts if t == "perpsAtOpenInterestCap"}
        assert oi_cap_dexes == {"main", "xyz", "para", "io", "mkts"}
        assert "hyna" not in oi_cap_dexes and "cash" not in oi_cap_dexes


@pytest.mark.asyncio
async def test_hyperliquid_adapter_isolated_oi_cap_backoff_and_429_stale_retention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [2000.0]
    monkeypatch.setattr(hl_module, "monotonic", lambda: clock[0])
    posts: list[tuple[str, str | None]] = []
    fail_xyz_429 = [False]
    fail_oi_xyz = [False]

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        req_type = body["type"]
        dex = body.get("dex")
        posts.append((req_type, dex))
        if req_type == "perpDexs":
            return httpx.Response(200, json=[None, {"name": "xyz"}, {"name": "io"}])
        if req_type == "predictedFundings":
            return httpx.Response(200, json=[])
        if req_type == "perpsAtOpenInterestCap":
            if fail_oi_xyz[0] and dex == "xyz":
                return httpx.Response(503, request=req)
            return httpx.Response(200, json=[])
        if req_type == "metaAndAssetCtxs":
            if fail_xyz_429[0] and dex == "xyz":
                return httpx.Response(429, request=req)
            if dex is None:
                return httpx.Response(200, json=_hl_meta_ctx(("BTC", False)))
            return httpx.Response(200, json=_hl_meta_ctx((f"{dex}:TOK", False)))
        raise AssertionError(f"unexpected {body}")

    stream = HyperliquidBboStream()
    stream._connected = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HyperliquidAdapter(client=client, bbo_stream=stream)
        rows1 = await adapter.fetch_future_tickers()
        xyz_ts1 = next(r.timestamp for r in rows1 if r.raw_symbol == "xyz:TOK")

        # 1) 单 DEX OI cap 失败不影响已成功 DEX：25s 后再次触发不会重拉 main/io，且 xyz 仍在 30s 退避内
        clock[0] += hl_module.HL_OI_CAP_REFRESH_SECONDS + 5.0
        fail_oi_xyz[0] = True
        posts.clear()
        await adapter.fetch_future_tickers()
        oi_first = [dex or "main" for t, dex in posts if t == "perpsAtOpenInterestCap"]
        assert set(oi_first) == {"main", "xyz", "io"}

        clock[0] += 25.0
        posts.clear()
        rows_before_429 = await adapter.fetch_future_tickers()
        xyz_ts_before_429 = next(r.timestamp for r in rows_before_429 if r.raw_symbol == "xyz:TOK")
        oi_second = [dex or "main" for t, dex in posts if t == "perpsAtOpenInterestCap"]
        assert oi_second == []  # main/io 未过期，xyz 仍在单 DEX 退避期内

        # 2) HIP-3 xyz 撞 429：保留原缓存行（保留真实旧 timestamp 不造假）+ 进入 30s 全局次要暂停与 60s 单 DEX 退避
        fail_oi_xyz[0] = False
        fail_xyz_429[0] = True
        clock[0] += hl_module.HL_HIP3_MIN_REFRESH_SECONDS + 5.0
        posts.clear()
        rows_429 = await adapter.fetch_future_tickers()
        xyz_row = next(r for r in rows_429 if r.raw_symbol == "xyz:TOK")
        assert xyz_row.timestamp == xyz_ts_before_429  # 严禁造假 timestamp
        assert adapter._rate_limited_until > clock[0]

        # 退避窗内（+15s）：不会再撞 xyz / OI cap / predictedFundings
        clock[0] += 15.0
        posts.clear()
        await adapter.fetch_future_tickers()
        assert all(dex != "xyz" for _, dex in posts)
        assert all(t != "perpsAtOpenInterestCap" for t, _ in posts)


@pytest.mark.asyncio
async def test_pair_spread_cache_stale_while_error_and_hard_ceiling() -> None:
    clock = [100.0]
    cache = PairSpreadSharedCache(clock=lambda: clock[0])
    attempts = 0

    async def ok_loader() -> str:
        nonlocal attempts
        attempts += 1
        return "v1"

    async def fail_loader() -> str:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("HTTP 429 Too Many Requests")

    assert await cache.get_or_load(("k",), 10.0, ok_loader, max_stale_on_error_seconds=60.0) == "v1"
    assert attempts == 1

    # 过期后刷新失败 -> 返回旧缓存并设立 30s 退避窗避免重复打上游
    clock[0] = 115.0
    assert await cache.get_or_load(
        ("k",), 10.0, fail_loader, max_stale_on_error_seconds=60.0, stale_backoff_seconds=30.0
    ) == "v1"
    assert attempts == 2

    # 退避窗内直接返回旧值，不重调 fail_loader
    clock[0] = 130.0
    assert await cache.get_or_load(
        ("k",), 10.0, fail_loader, max_stale_on_error_seconds=60.0, stale_backoff_seconds=30.0
    ) == "v1"
    assert attempts == 2

    # 超过 60s 硬上限（origin_expiry=110 -> >170）后不再返回超龄脏缓存
    clock[0] = 175.0
    with pytest.raises(RuntimeError, match="429"):
        await cache.get_or_load(
            ("k",), 10.0, fail_loader, max_stale_on_error_seconds=60.0, stale_backoff_seconds=30.0
        )
    assert attempts == 3


@pytest.mark.asyncio
async def test_pair_spread_list_hyperliquid_markets_uses_all_perp_metas_and_stale_fallback_on_429() -> None:
    clock = [500.0]
    cache = PairSpreadSharedCache(clock=lambda: clock[0])
    calls: list[dict[str, object]] = []
    rate_limit_mode = [False]

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(body)
        if rate_limit_mode[0]:
            return httpx.Response(429, request=req)
        if body["type"] == "perpDexs":
            return httpx.Response(200, json=[None, {"name": "xyz", "fullName": "XYZ"}, {"name": "io", "fullName": "IO"}])
        if body["type"] == "allPerpMetas":
            # 刻意乱序返回，验证按前缀精确对齐而非盲信下标
            return httpx.Response(200, json=[
                {"universe": [{"name": "io:OAI", "isDelisted": False}]},
                {"universe": [{"name": "BTC", "isDelisted": False}]},
                {"universe": [{"name": "xyz:TSLA", "isDelisted": True}]},
            ])
        raise AssertionError(f"should not fan out metaAndAssetCtxs: {body}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc1 = PairSpreadQueryService(client=client, shared_cache=cache)
        markets1 = await svc1.list_hyperliquid_markets()
        assert [m.dex for m in markets1] == ["main", "xyz", "io"]
        assert markets1[2].assets[0].raw_symbol == "io:OAI"
        assert markets1[1].assets[0].delisted is True
        assert [c["type"] for c in calls] == ["perpDexs", "allPerpMetas"]

        # 顺带预热了 hl_dex_coins，后续解析 io:OAI 0 次 REST 请求
        calls.clear()
        svc2 = PairSpreadQueryService(client=client, shared_cache=cache)
        resolved = await svc2._resolve_hyperliquid_coin("OAIUSDT", dex="io")
        assert resolved == ("io:OAI", "io")
        assert calls == []

        # 缓存过期后上游全返回 429：不触发 11 路 metaAndAssetCtxs，也不重试，直接用旧缓存兜底不报 502
        clock[0] += 950.0
        rate_limit_mode[0] = True
        calls.clear()
        svc3 = PairSpreadQueryService(client=client, shared_cache=cache)
        markets3 = await svc3.list_hyperliquid_markets()
        assert [m.dex for m in markets3] == ["main", "xyz", "io"]
        assert all(c["type"] != "metaAndAssetCtxs" for c in calls)
        # 429 无 Retry-After 不重试：仅 1 次 perpDexs（旧缓存兜底）+ 1 次 allPerpMetas（触发 stale fallback）
        assert len(calls) == 2


@pytest.mark.asyncio
async def test_pair_spread_list_hyperliquid_markets_fallback_bounds_concurrency() -> None:
    dex_names = [f"dex{i}" for i in range(8)]
    inflight = 0
    max_inflight = 0

    service = PairSpreadQueryService()

    async def fake_post_json(url: str, body: dict[str, object]):
        nonlocal inflight, max_inflight
        if body["type"] == "perpDexs":
            return [{"name": d} for d in dex_names]
        if body["type"] == "allPerpMetas":
            raise RuntimeError("allPerpMetas temporarily unavailable")
        if body["type"] == "metaAndAssetCtxs":
            inflight += 1
            max_inflight = max(max_inflight, inflight)
            await asyncio.sleep(0.02)
            inflight -= 1
            dex = body.get("dex")
            name = f"{dex}:TOK" if dex else "BTC"
            return [{"universe": [{"name": name}]}, [{}]]
        raise AssertionError(body)

    service._post_json = fake_post_json  # type: ignore[method-assign]
    try:
        markets = await service.list_hyperliquid_markets()
    finally:
        await service.aclose()

    assert len(markets) == 9
    assert max_inflight <= 3


@pytest.mark.asyncio
async def test_hyperliquid_trade_status_shares_dex_cache_and_stops_429_retries() -> None:
    counts: dict[str, int] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        t = body["type"]
        counts[t] = counts.get(t, 0) + 1
        if t == "metaAndAssetCtxs":
            return httpx.Response(200, json=[
                {"universe": [{"name": "ZETA"}, {"name": "SAGA"}, {"name": "W"}]},
                [
                    {"midPx": "0.1", "markPx": "0.1", "oraclePx": "0.1", "funding": "0.0001", "dayNtlVlm": "100000"},
                    {"midPx": "0.2", "markPx": "0.2", "oraclePx": "0.2", "funding": "0.0001", "dayNtlVlm": "100000"},
                    {"midPx": "0.3", "markPx": "0.3", "oraclePx": "0.3", "funding": "0.0001", "dayNtlVlm": "100000"},
                ],
            ])
        if t == "perpsAtOpenInterestCap":
            return httpx.Response(200, json=[])
        if t == "l2Book":
            return httpx.Response(200, json={"coin": body["coin"], "time": 1789966333633, "levels": [[{"px": "0.1", "sz": "100"}], [{"px": "0.11", "sz": "100"}]]})
        raise AssertionError(body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = HyperliquidTradeStatusService(client)
        # 模拟 3 条同 DEX（main）监控并发或顺序查询
        await asyncio.gather(
            service.fetch_status("ZETAUSDT", dex="main", raw_symbol="ZETA"),
            service.fetch_status("SAGAUSDT", dex="main", raw_symbol="SAGA"),
            service.fetch_status("WUSDT", dex="main", raw_symbol="W"),
        )
        assert counts["metaAndAssetCtxs"] == 1
        assert counts["perpsAtOpenInterestCap"] == 1
        assert counts["l2Book"] == 3

    # 429 快速失败（仅 1 次，不再 3 连撞）
    rl_calls = 0

    def rl_handler(req: httpx.Request) -> httpx.Response:
        nonlocal rl_calls
        rl_calls += 1
        return httpx.Response(429, request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(rl_handler)) as client:
        service = HyperliquidTradeStatusService(client)
        with pytest.raises(HyperliquidTradeStatusError):
            await service._post({"type": "metaAndAssetCtxs"})
    assert rl_calls == 1


@pytest.mark.asyncio
async def test_hyperliquid_announcement_provider_throttles_and_backs_off_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [3000.0]
    monkeypatch.setattr("app.services.announcements.time.monotonic", lambda: clock[0])
    calls = 0
    mode = ["ok"]

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if mode[0] == "429":
            return httpx.Response(429, request=req)
        return httpx.Response(200, json={"universe": [{"name": "BTC", "isDelisted": False}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HyperliquidAnnouncementProvider(client=client, min_poll_interval_seconds=300.0)
        first = await provider.fetch()
        assert len(first) == 1
        assert calls == 1

        # 300s 节流窗内再次轮询直接跳过
        clock[0] += 60.0
        assert await provider.fetch() == []
        assert calls == 1

        # 到期后撞 429 -> 抛错并设 180s 退避窗
        clock[0] += 250.0
        mode[0] = "429"
        with pytest.raises(httpx.HTTPStatusError):
            await provider.fetch()
        assert calls == 2

        # 180s 退避窗内跳过请求
        clock[0] += 60.0
        assert await provider.fetch() == []
        assert calls == 2


@pytest.mark.asyncio
async def test_collector_ignores_single_coin_l2book_429_and_keeps_healthy_markets() -> None:
    """P1-1: 单币 l2Book 429 不得丢弃整所健康快照或触发整所冷却。"""
    now = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)

    class _SingleCoin429Adapter(HyperliquidAdapter):
        async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
            return []

        async def fetch_future_tickers(self) -> list[MarketSnapshot]:
            self.market_errors = {
                "hyperliquid:future:io:ANTH": "Hyperliquid l2Book failed: POST https://api.hyperliquid.xyz/info failed: Client error '429 Too Many Requests'"
            }
            return [
                MarketSnapshot(
                    symbol="BTCUSDT",
                    base="BTC",
                    quote="USDT",
                    exchange="hyperliquid",
                    market_type=MarketType.FUTURE,
                    bid=100.0,
                    ask=100.1,
                    timestamp=now,
                    raw_symbol="BTC",
                    dex="main",
                )
            ]

    adapter = _SingleCoin429Adapter()
    collector = MarketCollector([adapter], SnapshotStore(), now_fn=lambda: now)
    result = await collector._poll_adapter(adapter)
    assert len(result.markets) == 1
    assert result.should_cool_down is False
    await adapter.client.aclose()


@pytest.mark.asyncio
async def test_hyperliquid_open_rules_keep_real_observed_ms_and_prune_bbo_coins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-4: 缓存 DEX 开放规则保留真实观测时间戳（绝不每拍洗白），下线 DEX 同步清理 BBO 订阅。"""
    clock = [5000.0]
    wall = [datetime(2026, 12, 22, 2, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(hl_module, "monotonic", lambda: clock[0])
    monkeypatch.setattr(hl_module, "utc_now", lambda: wall[0])
    dex_list = [None, {"name": "XYZ"}]

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        t = body["type"]
        if t == "perpDexs":
            return httpx.Response(200, json=dex_list)
        if t == "predictedFundings":
            return httpx.Response(200, json=[])
        if t == "perpsAtOpenInterestCap":
            return httpx.Response(200, json=[])
        if t == "metaAndAssetCtxs":
            if body.get("dex"):
                return httpx.Response(200, json=_hl_meta_ctx(("xyz:TSLA", False)))
            return httpx.Response(200, json=_hl_meta_ctx(("BTC", False)))
        raise AssertionError(body)

    stream = HyperliquidBboStream()
    stream._connected = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HyperliquidAdapter(client=client, bbo_stream=stream)
        await adapter.fetch_future_tickers()
        tsla_obs1 = adapter._open_rules[("future", "XYZ:TSLA")].observed_at_ms
        assert "xyz" in adapter._bbo_coins_by_dex and "XYZ" not in adapter._bbo_coins_by_dex

        # 推进墙钟 15s + 单调钟 15s：main 刷新而 xyz 命中缓存，xyz 规则的 observed_at_ms 绝不能被洗成最新时间
        clock[0] += 15.0
        wall[0] = datetime(2026, 12, 22, 2, 0, 15, tzinfo=UTC)
        await adapter.fetch_future_tickers()
        assert adapter._open_rules[("future", "BTC")].observed_at_ms > tsla_obs1
        assert adapter._open_rules[("future", "XYZ:TSLA")].observed_at_ms == tsla_obs1

        # perpDexs 移除 XYZ 后，_bbo_coins_by_dex 同步清理不再残留订阅
        dex_list = [None]
        clock[0] += hl_module.HL_PERP_DEXS_REFRESH_SECONDS + 5.0
        wall[0] = datetime(2026, 12, 22, 2, 11, 0, tzinfo=UTC)
        await adapter.fetch_future_tickers()
        assert "xyz" not in adapter._bbo_coins_by_dex
        assert "xyz:TSLA" not in stream._coins


@pytest.mark.asyncio
async def test_pair_spread_cache_generation_blocks_concurrent_stale_resurrection() -> None:
    """P2-1: 并发 invalidate/put 期间在途请求失败不得复活旧值或脏写覆盖新值。"""
    clock = [100.0]
    cache = PairSpreadSharedCache(clock=lambda: clock[0])
    cache.put(("k",), 10.0, "v1")
    clock[0] = 115.0  # 已过期

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_fail() -> str:
        started.set()
        await release.wait()
        raise RuntimeError("HTTP 429")

    task = asyncio.create_task(
        cache.get_or_load(("k",), 10.0, slow_fail, max_stale_on_error_seconds=60.0)
    )
    await started.wait()
    # 并发写入更新鲜的值 v2
    cache.put(("k",), 100.0, "v2")
    release.set()

    with pytest.raises(RuntimeError, match="429"):
        await task
    # 绝不能被失败的旧请求回写覆盖为 v1
    is_fresh, val = cache.get_fresh(("k",))
    assert is_fresh is True and val == "v2"


@pytest.mark.asyncio
async def test_pair_spread_resolve_coin_all_dex_uses_stale_cache_on_429_and_handles_reordered_empty_universe() -> None:
    """P1-3 + P2-2: 批量币种解析过期遇 429 走 3600s 兜底且乱序空 universe 不退化；刷新后清理已下架旧币。"""
    clock = [1000.0]
    cache = PairSpreadSharedCache(clock=lambda: clock[0])
    calls: list[dict[str, object]] = []
    mode = ["v1"]

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(body)
        if mode[0] == "429":
            return httpx.Response(429, request=req)
        if body["type"] == "perpDexs":
            return httpx.Response(200, json=[None, {"name": "empty_dex"}, {"name": "io"}])
        if body["type"] == "allPerpMetas":
            if mode[0] == "v1":
                # 乱序 + 空 universe：不按僵硬下标对齐也能零退化解析
                return httpx.Response(200, json=[
                    {"universe": [{"name": "io:OAI", "isDelisted": False}, {"name": "io:OLD", "isDelisted": False}]},
                    {"universe": []},
                    {"universe": [{"name": "BTC", "isDelisted": False}]},
                ])
            return httpx.Response(200, json=[
                {"universe": [{"name": "io:OAI", "isDelisted": False}, {"name": "io:OLD", "isDelisted": True}]},
                {"universe": []},
                {"universe": [{"name": "BTC", "isDelisted": False}]},
            ])
        raise AssertionError(f"unexpected fallback fanout: {body}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = PairSpreadQueryService(client=client, shared_cache=cache)
        assert await svc._resolve_hyperliquid_coin("OAIUSDT") == ("io:OAI", "io")
        assert [c["type"] for c in calls] == ["perpDexs", "allPerpMetas"]

        # 缓存过期后上游全 429：仍走 3600s 旧缓存兜底，不抛 502，且不把旧缓存洗成 900s 新鲜缓存
        clock[0] += 950.0
        mode[0] = "429"
        calls.clear()
        svc2 = PairSpreadQueryService(client=client, shared_cache=cache)
        assert await svc2._resolve_hyperliquid_coin("OAIUSDT") == ("io:OAI", "io")
        assert all(c["type"] != "metaAndAssetCtxs" for c in calls)
        assert cache.get_fresh(("hl_dex_coins", "io"))[0] is False

        # 退避期过后恢复为 v2（io:OLD 已下架）：长驻实例 svc 也必须清掉旧币 io:OLD
        clock[0] += 40.0
        mode[0] = "v2"
        assert await svc._resolve_hyperliquid_coin("OAIUSDT") == ("io:OAI", "io")
        assert ("io", "OLD") not in svc._hyperliquid_coin_by_base


@pytest.mark.asyncio
async def test_hyperliquid_trade_status_429_cooldown_stops_serial_hammering() -> None:
    """P2-3: 串行多条监控遇 429 后进入短退避窗，不再逐条连续撞 /info。"""
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = HyperliquidTradeStatusService(client)
        with pytest.raises(HyperliquidTradeStatusError):
            await service._post({"type": "metaAndAssetCtxs"})
        assert calls == 1
        # 紧接着第 2、3 条串行监控在 20s 冷却期内直接短路，0 次网络请求
        with pytest.raises(HyperliquidTradeStatusError, match="429 限频退避期内"):
            await service._post({"type": "perpsAtOpenInterestCap"})
        assert calls == 1
        await service.aclose()


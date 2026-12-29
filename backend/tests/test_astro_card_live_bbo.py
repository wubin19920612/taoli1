"""Astro 卡片价差刷新提速 - 阶段 B 完整单元测试。

覆盖：
1. SnapshotStore 按 generation/markets_version 缓存只读浅索引与跨代释放；
2. Layer 1 GateBboRuntime.pin_subscriptions（64 硬顶、绕开 5M 门槛、校验在架防重连风暴、集合防抖、TTL 过期）与内存叠加；
3. Layer 1 Hyperliquid WS 内存直读（严保 DEX/raw_symbol、USDC FX 保真与 fail-closed、零 HL REST）；
4. Layer 2 AstroCardLiveBboService（1.5s 周期、15s 休眠/立即唤醒、128 键 LRU 与 cache_census、5 所轻端点与 400 负缓存、单所 429/418/业务码独立退避）；
5. 价格/数量倍率保真（OKX 10x 别名、Binance Future book_timestamp 同源比较、估算快照升级、不篡改 snapshot_age_s）；
6. /api/astro/cards、/api/astro/cards/{id} 与 /api/health/detail 端到端集成。
"""
from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import time
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.exchanges.hyperliquid_bbo import HyperliquidBboStream
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import RiskSettings
from app.runtime import cache_census
from app.services import astro_card_live_bbo as live_bbo_module
from app.services import gate_bbo_runtime as gate_rt_module
from app.services.astro_card_live_bbo import (
    AstroCardLiveBboService,
    LiveBboQuote,
    extract_live_bbo_targets,
)
from app.services.astro_card_projection import (
    apply_live_bbo_overlay,
    build_market_lookup_from_state,
    project_web_astro_card,
)
from app.services.gate_bbo_runtime import GateBboRuntime, select_subscriptions
from app.services.mobile_summary import Leg, infer_hyperliquid_card_dex_from_store, market_lookup
from app.services.snapshot_store import SnapshotStore
from app.services.symbol_aliases import SymbolAliasResolver
from test_mobile_api import mobile_app as mobile_app  # noqa: PLC0414
from test_web_astro_cards import (
    CARDS_API,
    _login,
    _make_real_astro_client,
    _sample_pair,
    fake_clock as fake_clock,  # noqa: PLC0414
)


def _snap(
    *,
    exchange: str,
    symbol: str = "BTCUSDT",
    base: str = "BTC",
    raw_symbol: str = "BTCUSDT",
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 100.0,
    ask: float = 100.2,
    bid_size: float | None = 10.0,
    ask_size: float | None = 12.0,
    now: datetime | None = None,
    upstream_timestamp: datetime | None = None,
    book_timestamp: datetime | None = None,
    volume_24h_usdt: float | None = 10_000_000.0,
    contract_size_multiplier: float | None = 1.0,
    symbol_alias_price_multiplier: float = 1.0,
    original_quote_currency: str | None = None,
    quote_conversion_source: str | None = None,
    quote_conversion_bid: float = 1.0,
    quote_conversion_ask: float = 1.0,
    quote_kind: str = "book",
    quote_time_source: str = "upstream",
    is_estimated: bool = False,
    dex: str | None = None,
) -> MarketSnapshot:
    ts = now or datetime.now(UTC)
    return MarketSnapshot(
        exchange=exchange,
        symbol=symbol,
        base=base,
        raw_symbol=raw_symbol,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        timestamp=ts,
        upstream_timestamp=upstream_timestamp,
        book_timestamp=book_timestamp,
        volume_24h_usdt=volume_24h_usdt,
        contract_size_multiplier=contract_size_multiplier,
        symbol_alias_price_multiplier=symbol_alias_price_multiplier,
        original_quote_currency=original_quote_currency,
        quote_conversion_source=quote_conversion_source,
        quote_conversion_bid=quote_conversion_bid,
        quote_conversion_ask=quote_conversion_ask,
        quote_kind=quote_kind,
        quote_time_source=quote_time_source,
        is_estimated=is_estimated,
        estimated_fields=["bid", "ask"] if is_estimated else [],
        dex=dex,
    )


# ---------------------------------------------------------------------------
# 1. 静态底线：零 ccxt、零 add_pair、零 Hyperliquid REST
# ---------------------------------------------------------------------------

def test_live_bbo_static_guardrails():
    root = Path(__file__).resolve().parents[1] / "app"
    text = (root / "services/astro_card_live_bbo.py").read_text(encoding="utf-8")
    assert "add_pair" not in text
    assert "api.hyperliquid.xyz" not in text
    assert '"hyperliquid"' not in text or "SUPPORTED_EXCHANGES" in text
    assert "hyperliquid" not in live_bbo_module.SUPPORTED_EXCHANGES
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "ccxt" not in alias.name.lower()
        elif isinstance(node, ast.ImportFrom):
            assert "ccxt" not in (node.module or "").lower()


# ---------------------------------------------------------------------------
# 2. SnapshotStore generation + markets_version 只读浅索引缓存
# ---------------------------------------------------------------------------

def test_snapshot_store_instrument_symbol_index_caching_and_invalidation():
    store = SnapshotStore()
    now = datetime.now(UTC)
    m1 = _snap(exchange="binance", symbol="BTCUSDT", raw_symbol="BTCUSDT", now=now)
    m2 = _snap(exchange="bybit", symbol="BTCUSDT", raw_symbol="BTCUSDT", now=now)
    m_ignored = _snap(exchange="unknown_ex", symbol="BTCUSDT", raw_symbol="BTCUSDT", now=now)

    store.set_all_markets([m1, m2, m_ignored])
    store.mark_published(now)

    idx1 = store.get_instrument_symbol_index()
    idx2 = store.get_instrument_symbol_index()
    assert isinstance(idx1, MappingProxyType)
    assert idx1 is idx2  # 同代 O(1) 复用
    assert idx1["BTCUSDT"] == (m1, m2)
    assert isinstance(idx1["BTCUSDT"], tuple)

    # 新发布必须立即清空旧索引，防止跨代 pin 住旧快照对象
    m3 = _snap(exchange="okx", symbol="ETHUSDT", raw_symbol="ETH-USDT-SWAP", now=now)
    store.set_all_markets([m3])
    assert store._instrument_by_symbol == {}
    assert store._instrument_by_symbol_view is None

    idx3 = store.get_instrument_symbol_index()
    assert idx3 is not idx1
    assert "BTCUSDT" not in idx3
    assert idx3["ETHUSDT"] == (m3,)

    # 兼容直接赋值 store._markets 的旧单测场景
    store._all_markets = None
    store._markets = [m1]
    idx4 = store.get_instrument_symbol_index()
    assert idx4["BTCUSDT"] == (m1,)

    # market_lookup 与 infer_hyperliquid_card_dex_from_store 走浅索引，不再触发全表复制
    called = {"get_all": 0}
    orig_get_all = store.get_all_markets

    def _spy():
        called["get_all"] += 1
        return orig_get_all()

    store.get_all_markets = _spy
    fake_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(snapshot_store=store)))
    lookup = market_lookup(fake_req, RiskSettings())
    assert lookup(Leg("binance", MarketType.FUTURE, "BTCUSDT", "")) == [m1]
    infer_hyperliquid_card_dex_from_store(
        fake_req,
        RiskSettings(),
        SymbolAliasResolver([]),
        Leg("hyperliquid", MarketType.FUTURE, "BTCUSDT", ""),
    )
    assert called["get_all"] == 0


# ---------------------------------------------------------------------------
# 3. Layer 1：GateBboRuntime.pin_subscriptions 与 WS 内存直读叠加
# ---------------------------------------------------------------------------

def test_gate_select_subscriptions_pinned_bypasses_volume_checks_live_and_respects_caps():
    now = datetime.now(UTC)
    rows = [
        # 高成交额跨所币
        _snap(exchange="gate", market_type=MarketType.SPOT, symbol="HIGHUSDT", raw_symbol="HIGH_USDT", volume_24h_usdt=9_000_000, now=now),
        _snap(exchange="binance", market_type=MarketType.SPOT, symbol="HIGHUSDT", raw_symbol="HIGHUSDT", volume_24h_usdt=9_000_000, now=now),
        # 低成交额且无跨所对手盘的 Gate 卡片币（应由 pinned 绕开 5M 门槛）
        _snap(exchange="gate", market_type=MarketType.SPOT, symbol="LOWUSDT", raw_symbol="LOW_USDT", volume_24h_usdt=50_000, now=now),
        _snap(exchange="gate", market_type=MarketType.FUTURE, symbol="TINYUSDT", raw_symbol="TINY_USDT", volume_24h_usdt=10_000, now=now),
    ]
    settings = Settings(gate_bbo_max_spot=2, gate_bbo_max_futures=1, gate_bbo_min_volume_usd=5_000_000)
    # 传入一个已下架/不存在的 GHOST_USDT，必须被在架交集拦截，绝不触发子进程 Gate subscription error 重连风暴
    selected = select_subscriptions(
        rows,
        {"spot": [], "future": []},
        settings,
        pinned={"spot": ["LOW_USDT", "GHOST_USDT"], "future": ["TINY_USDT", "GHOST_USDT"]},
    )
    assert selected["spot"] == ["LOW_USDT", "HIGH_USDT"]
    assert selected["future"] == ["TINY_USDT"]

    # 硬顶约束：max_spot=1 时，pinned 最多占 1 席
    capped = select_subscriptions(
        rows,
        {"spot": [], "future": []},
        Settings(gate_bbo_max_spot=1, gate_bbo_max_futures=1, gate_bbo_min_volume_usd=5_000_000),
        pinned={"spot": ["LOW_USDT", "HIGH_USDT"], "future": []},
    )
    assert capped["spot"] == ["LOW_USDT"]


def test_gate_pin_subscriptions_bounded_64_no_ipc_churn_and_ttl_expiry(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(gate_rt_module, "monotonic", lambda: clock[0])
    now = datetime.now(UTC)

    store = SnapshotStore()
    rt = GateBboRuntime(Settings(gate_bbo_enabled=True, gate_bbo_max_spot=300, gate_bbo_max_futures=300), store)

    # 1. 空 store 时绝不跳过在架校验直接塞入 _subscriptions
    rt.pin_subscriptions({"spot": ["LOW_USDT"], "future": []})
    assert rt._subscriptions == {"spot": [], "future": []}
    assert rt._pinned == {"spot": ["LOW_USDT"], "future": []}

    # 2. 发布在架市场后 refresh_subscriptions 自动合并
    all_rows = [
        _snap(exchange="gate", market_type=MarketType.SPOT, symbol=f"C{i}USDT", raw_symbol=f"C{i}_USDT", volume_24h_usdt=1000, now=now)
        for i in range(80)
    ] + [
        _snap(exchange="gate", market_type=MarketType.SPOT, symbol="LOWUSDT", raw_symbol="LOW_USDT", volume_24h_usdt=1000, now=now),
    ]
    store.set_all_markets(all_rows)
    rt.refresh_subscriptions()
    assert rt._subscriptions["spot"] == ["LOW_USDT"]

    # 3. 64 键硬顶
    set_calls = 0
    orig_set = rt.set_subscriptions

    def _spy_set(sel):
        nonlocal set_calls
        set_calls += 1
        return orig_set(sel)

    monkeypatch.setattr(rt, "set_subscriptions", _spy_set)
    rt.pin_subscriptions({"spot": [f"C{i}_USDT" for i in range(80)], "future": []})
    assert len(rt._pinned["spot"]) == 64
    assert len(rt._subscriptions["spot"]) == 64
    assert set_calls == 1

    # 4. 顺序翻转或同集重复调用：不刷 set_subscriptions / IPC，且不重扫 store
    get_all_calls = 0
    orig_get_all = store.get_all_markets

    def _spy_get_all():
        nonlocal get_all_calls
        get_all_calls += 1
        return orig_get_all()

    store.get_all_markets = _spy_get_all
    rt.pin_subscriptions({"spot": list(reversed([f"C{i}_USDT" for i in range(64)])), "future": []}, replace=True)
    rt.pin_subscriptions({"spot": ["C5_USDT"], "future": []}, replace=False)
    assert set_calls == 1
    assert get_all_calls == 0

    # 5. 超 15 分钟 TTL 无人访问：下次 refresh_subscriptions 自动清空过期白名单
    clock[0] += rt.pin_ttl_seconds + 10.0
    rt._refresh_at = 0.0
    rt.refresh_subscriptions()
    assert rt._pinned == {"spot": [], "future": []}
    assert rt._subscriptions["spot"] == []


def test_layer1_gate_and_hyperliquid_overlay_fidelity_and_guards(monkeypatch):
    now = datetime(2026, 12, 21, 12, 0, 10, tzinfo=UTC)
    ts_old = now - timedelta(seconds=5)
    ts_new = now - timedelta(seconds=1)
    ts_ws_older_than_local = now - timedelta(seconds=6)

    # Gate runtime 夹具
    monkeypatch.setattr(gate_rt_module, "monotonic", lambda: 100.0)
    monkeypatch.setattr(gate_rt_module, "time", lambda: now.timestamp())
    gate_rt = GateBboRuntime(Settings(gate_bbo_enabled=True))
    gate_rt.set_subscriptions({"spot": ["PEPE_USDT"], "future": ["BTC_USDT"]})
    gate_rt._process = SimpleNamespace(is_alive=lambda: True, pid=99)
    gate_rt._connections = {
        "spot": {"connected": True, "last_message_at": 99.5, "generation": 1},
        "future": {"connected": True, "last_message_at": 99.5, "generation": 1},
    }
    gate_rt._quotes = {
        ("spot", "PEPE_USDT"): (10.0, 200.0, 10.2, 300.0, int(ts_ws_older_than_local.timestamp() * 1000), 1, 1),
        ("future", "BTC_USDT"): (105.0, 50.0, 105.5, 60.0, int(ts_new.timestamp() * 1000), 2, 1),
    }

    # Hyperliquid stream 夹具（含主站与 HIP-3 xyz DEX 同名隔离）
    hl = HyperliquidBboStream()
    hl._connected = True
    hl._coins = {"BTC", "xyz:TSLA"}
    hl._last_message_at = time.monotonic()
    hl._quotes = {
        "BTC": (101.0, 4.0, 101.2, 5.0, int(ts_new.timestamp() * 1000), time.monotonic()),
        "xyz:TSLA": (250.0, 2.0, 250.5, 3.0, int(ts_new.timestamp() * 1000), time.monotonic()),
    }
    state = SimpleNamespace(gate_bbo_runtime=gate_rt, hyperliquid_bbo_stream=hl)

    # 1. Gate batch 估算快照（is_estimated=True）即使 WS stamp 早于本地 row.timestamp 也应直接升级，并保真 10x alias 倍率
    gate_batch_row = _snap(
        exchange="gate",
        market_type=MarketType.SPOT,
        symbol="PEPEUSDT",
        raw_symbol="PEPE_USDT",
        bid=99.0,
        ask=101.0,
        now=ts_old,
        upstream_timestamp=None,
        symbol_alias_price_multiplier=10.0,
        quote_time_source="received_batch",
        is_estimated=True,
    )
    overlaid_gate_spot = apply_live_bbo_overlay(gate_batch_row, app_state=state, now=now, stale_after=120.0)
    assert overlaid_gate_spot.bid == pytest.approx(100.0)
    assert overlaid_gate_spot.ask == pytest.approx(102.0)
    assert overlaid_gate_spot.bid_size == pytest.approx(20.0)
    assert overlaid_gate_spot.ask_size == pytest.approx(30.0)
    assert overlaid_gate_spot.is_estimated is False
    assert overlaid_gate_spot.timestamp == ts_old  # 不篡改底层快照年龄

    # 2. Gate Future 乘 contract_size_multiplier，缺失 multiplier 时 fail-closed
    gate_fut_ok = _snap(
        exchange="gate",
        market_type=MarketType.FUTURE,
        symbol="BTCUSDT",
        raw_symbol="BTC_USDT",
        bid=100.0,
        ask=100.5,
        now=ts_old,
        upstream_timestamp=ts_old,
        contract_size_multiplier=0.01,
    )
    overlaid_fut = apply_live_bbo_overlay(gate_fut_ok, app_state=state, now=now, stale_after=120.0)
    assert (overlaid_fut.bid, overlaid_fut.ask) == (105.0, 105.5)
    assert (overlaid_fut.bid_size, overlaid_fut.ask_size) == (pytest.approx(0.5), pytest.approx(0.6))
    assert overlaid_fut.upstream_timestamp == ts_old  # 不篡改

    gate_fut_no_mult = gate_fut_ok.model_copy(update={"contract_size_multiplier": None})
    assert apply_live_bbo_overlay(gate_fut_no_mult, app_state=state, now=now, stale_after=120.0) is gate_fut_no_mult

    # 3. Hyperliquid USDC 永续叠加严格保真 quote_conversion_bid/ask；缺 FX 时 fail-closed
    hl_usdc_fx = _snap(
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        symbol="TSLAUSDT",
        base="TSLA",
        raw_symbol="xyz:TSLA",
        dex="xyz",
        bid=240.0,
        ask=240.0,
        now=ts_old,
        original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_bid=0.999,
        quote_conversion_ask=1.001,
        quote_kind="reference",
        is_estimated=True,
    )
    overlaid_hl = apply_live_bbo_overlay(hl_usdc_fx, app_state=state, now=now, stale_after=120.0)
    assert overlaid_hl.bid == pytest.approx(250.0 * 0.999)
    assert overlaid_hl.ask == pytest.approx(250.5 * 1.001)
    assert overlaid_hl.dex == "xyz"
    assert overlaid_hl.raw_symbol == "xyz:TSLA"

    hl_usdc_no_fx = hl_usdc_fx.model_copy(update={"quote_conversion_source": None})
    assert apply_live_bbo_overlay(hl_usdc_no_fx, app_state=state, now=now, stale_after=120.0) is hl_usdc_no_fx

    # 4. 不允许旧 WS 倒盖更新的 book 快照
    hl_newer_book = _snap(
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        symbol="BTCUSDT",
        raw_symbol="BTC",
        dex="main",
        bid=102.0,
        ask=102.2,
        now=now,
        book_timestamp=now,
        upstream_timestamp=now,
        original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_bid=1.0,
        quote_conversion_ask=1.0,
    )
    assert apply_live_bbo_overlay(hl_newer_book, app_state=state, now=now, stale_after=120.0) is hl_newer_book


# ---------------------------------------------------------------------------
# 4. Layer 2：AstroCardLiveBboService 端到端行为、退避、休眠、LRU 与保真
# ---------------------------------------------------------------------------

async def test_live_bbo_endpoints_single_vs_bulk_and_binance_spot_400_negative_cache():
    requests: list[tuple[str, str]] = []
    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.host + request.url.path, str(request.url.params)))
        url = str(request.url)
        if "fapi.binance.com/fapi/v1/ticker/bookTicker" in url:
            if "symbol=BTCUSDT" in url:
                return httpx.Response(200, json={
                    "symbol": "BTCUSDT", "bidPrice": "100.1", "bidQty": "2", "askPrice": "100.3", "askQty": "3", "time": now_ms,
                })
            return httpx.Response(200, json=[
                {"symbol": "BTCUSDT", "bidPrice": "100.2", "bidQty": "2", "askPrice": "100.4", "askQty": "3", "time": now_ms},
                {"symbol": "ETHUSDT", "bidPrice": "2000.1", "bidQty": "5", "askPrice": "2000.5", "askQty": "6", "time": now_ms},
            ])
        if "data-api.binance.vision/api/v3/ticker/bookTicker" in url:
            if "symbols=" in url:
                # 确认无空格紧凑 JSON
                assert "%20" not in url and "+" not in url
                if "DEADUSDT" in url:
                    return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
                return httpx.Response(200, json=[
                    {"symbol": "BTCUSDT", "bidPrice": "99.9", "bidQty": "1", "askPrice": "100.0", "askQty": "2"},
                    {"symbol": "ETHUSDT", "bidPrice": "1999.0", "bidQty": "1", "askPrice": "1999.5", "askQty": "2"},
                ])
            return httpx.Response(200, json=[
                {"symbol": "BTCUSDT", "bidPrice": "99.8", "bidQty": "1", "askPrice": "100.0", "askQty": "2"},
            ])
        if "api.bybit.com/v5/market/tickers" in url:
            return httpx.Response(200, json={
                "retCode": 0, "time": now_ms,
                "result": {"list": [
                    {"symbol": "BTCUSDT", "bid1Price": "101.0", "bid1Size": "4", "ask1Price": "101.2", "ask1Size": "5"},
                    {"symbol": "ETHUSDT", "bid1Price": "2001.0", "bid1Size": "4", "ask1Price": "2001.2", "ask1Size": "5"},
                    {"symbol": "SOLUSDT", "bid1Price": "150.0", "bid1Size": "4", "ask1Price": "150.2", "ask1Size": "5"},
                ]},
            })
        if "www.okx.com/api/v5/market/ticker" in url:
            return httpx.Response(200, json={
                "code": "0",
                "data": [{"instId": "ANTHROPIC-USDT-SWAP", "bidPx": "5.0", "bidSz": "100", "askPx": "5.1", "askSz": "120", "ts": str(now_ms)}],
            })
        if "api.bitget.com/api/v2/mix/market/ticker" in url:
            return httpx.Response(200, json={
                "code": "00000", "requestTime": now_ms,
                "data": [{"symbol": "BTCUSDT", "bidPr": "102.0", "askPr": "102.3", "bidSz": "7", "askSz": "8", "ts": str(now_ms)}],
            })
        if "fapi.asterdex.com/fapi/v1/ticker/bookTicker" in url:
            return httpx.Response(200, json={
                "symbol": "ASTERUSDT", "bidPrice": "1.1", "bidQty": "10", "askPrice": "1.2", "askQty": "20",
            })
        raise AssertionError(f"unexpected url: {url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = AstroCardLiveBboService(client=client)
        # 1) 单币与批量混合测试（Bybit 3 币切全量；OKX/Bitget/Binance future/Aster 1 币走单币；Binance spot 含 DEADUSDT 触发 400 负缓存）
        svc.touch([
            ("binance", "future", "BTCUSDT"),
            ("binance", "spot", "BTCUSDT"),
            ("binance", "spot", "DEADUSDT"),
            ("bybit", "future", "BTCUSDT"),
            ("bybit", "future", "ETHUSDT"),
            ("bybit", "future", "SOLUSDT"),
            ("okx", "future", "ANTHROPIC-USDT-SWAP"),
            ("bitget", "future", "BTCUSDT"),
            ("aster", "future", "ASTERUSDT"),
            ("hyperliquid", "future", "BTC"),  # 严禁进入 Layer 2
        ])
        updated = await svc.poll_once()
        assert updated == 8
        assert svc.get_fresh("binance", "future", "BTCUSDT").bid == 100.1
        assert svc.get_fresh("binance", "spot", "BTCUSDT").bid == 99.8
        assert ("binance", "spot", "DEADUSDT") in svc._invalid_targets
        assert svc.get_fresh("bybit", "future", "SOLUSDT").bid == 150.0
        assert svc.get_fresh("okx", "future", "ANTHROPIC-USDT-SWAP").bid == 5.0
        assert svc.get_fresh("bitget", "future", "BTCUSDT").bid == 102.0
        assert svc.get_fresh("aster", "future", "ASTERUSDT").bid == 1.1
        assert svc.get_fresh("hyperliquid", "future", "BTC") is None
        # Bybit 3 币应只发 1 次 category=linear 批量请求
        bybit_reqs = [r for r in requests if "api.bybit.com" in r[0]]
        assert len(bybit_reqs) == 1 and "symbol=" not in bybit_reqs[0][1]

        # 2) 第二轮轮询：DEADUSDT 已在 300s 负缓存中自动剔除，不再触发 Binance Spot 400！
        requests.clear()
        await svc.poll_once()
        spot_reqs = [r for r in requests if "data-api.binance.vision" in r[0]]
        assert len(spot_reqs) == 1 and "DEADUSDT" not in spot_reqs[0][1]
        await svc.aclose()


async def test_live_bbo_independent_429_backoff_and_128_lru_and_idle_sleep(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(live_bbo_module, "monotonic", lambda: clock[0])
    calls: dict[str, int] = {"okx": 0, "bybit": 0, "bitget": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if "okx.com" in host:
            calls["okx"] += 1
            return httpx.Response(429, headers={"Retry-After": "18"}, json={"code": "50011"})
        if "bitget.com" in host:
            calls["bitget"] += 1
            # spot 成功、future 报 40015 业务限频 -> 同轮不得被 spot 成功洗白退避
            if "/spot/" in request.url.path:
                return httpx.Response(200, json={"code": "00000", "data": [
                    {"symbol": "BTCUSDT", "bidPr": "100", "askPr": "101"},
                ]})
            return httpx.Response(200, json={"code": "40015", "msg": "Too many requests"})
        if "bybit.com" in host:
            calls["bybit"] += 1
            return httpx.Response(200, json={
                "retCode": 0,
                "result": {"list": [{"symbol": "BTCUSDT", "bid1Price": "100", "ask1Price": "101"}]},
            })
        raise AssertionError(host)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = AstroCardLiveBboService(client=client, max_cache_keys=128)
        svc.touch([
            ("okx", "future", "BTC-USDT-SWAP"),
            ("bitget", "spot", "BTCUSDT"),
            ("bitget", "future", "BTCUSDT"),
            ("bybit", "future", "BTCUSDT"),
        ])
        await svc.poll_once()
        assert calls == {"okx": 1, "bybit": 1, "bitget": 2}
        # OKX 尊重 Retry-After=18s；Bitget 因 future 40015 进入 15s 退避；Bybit 正常不退避
        assert svc._backoff_until["okx"] == pytest.approx(1018.0)
        assert svc._backoff_until["bitget"] == pytest.approx(1015.0)
        assert "bybit" not in svc._backoff_until

        # 5 秒后再次轮询：仅 Bybit 请求，OKX 与 Bitget 处于独立退避期零请求
        clock[0] += 5.0
        await svc.poll_once()
        assert calls == {"okx": 1, "bybit": 2, "bitget": 2}

        # 18.5 秒后 OKX 退避结束并再次 429 -> 升级 30s 退避
        clock[0] += 13.5
        await svc.poll_once()
        assert calls["okx"] == 2
        assert svc._backoff_until["okx"] == pytest.approx(clock[0] + 30.0)

        # 128 键 LRU 硬顶
        now_dt = datetime.now(UTC)
        for i in range(150):
            svc._put_quote(
                ("bybit", "future", f"SYM{i}USDT"),
                LiveBboQuote(10.0, 10.1, 1.0, 1.0, now_dt, now_dt, clock[0]),
            )
        assert len(svc._quotes) == 128
        assert ("bybit", "future", "SYM0USDT") not in svc._quotes
        assert ("bybit", "future", "SYM149USDT") in svc._quotes
        await svc.aclose()


async def test_live_bbo_idle_sleep_and_immediate_wakeup():
    hits = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(200, json={
            "symbol": "BTCUSDT", "bidPrice": "100.0", "bidQty": "1", "askPrice": "100.5", "askQty": "1",
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = AstroCardLiveBboService(
            client=client,
            poll_interval_seconds=0.2,
            idle_timeout_seconds=1.0,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(svc.run(stop))
        try:
            await asyncio.sleep(0.1)
            assert svc._sleeping is True
            assert hits == 0  # 未 touch 时严格 0 HTTP

            svc.touch([("binance", "future", "BTCUSDT")])
            await asyncio.sleep(0.15)
            assert hits >= 1
            assert svc._sleeping is False

            # 手动回拨 _last_touch_mono 模拟超过 15s 无访问 -> 自动休眠且不再发 HTTP
            svc._last_touch_mono = time.monotonic() - 10.0
            await asyncio.sleep(0.35)
            assert svc._sleeping is True
            hits_at_sleep = hits
            await asyncio.sleep(0.3)
            assert hits == hits_at_sleep
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2.0)
            await svc.aclose()


def test_layer2_overlay_binance_future_book_timestamp_and_okx_10x_alias():
    now = datetime(2026, 12, 21, 12, 0, 10, tzinfo=UTC)
    t_book_old = now - timedelta(seconds=6)
    t_prem_newer = now - timedelta(seconds=2)  # Binance premiumIndex.time 晚于 bookTicker.time
    t_book_live = now - timedelta(seconds=3)   # 新 bookTicker.time 介于两者之间！

    svc = AstroCardLiveBboService()
    mono_now = time.monotonic()
    svc._put_quote(
        ("binance", "future", "BTCUSDT"),
        LiveBboQuote(103.0, 103.2, 5.0, 6.0, t_book_live, now, mono_now),
    )
    svc._put_quote(
        ("okx", "future", "ANTHROPIC-USDT-SWAP"),
        LiveBboQuote(10.5, 10.6, 50.0, 60.0, now - timedelta(seconds=1), now, mono_now),
    )
    state = SimpleNamespace(astro_card_live_bbo=svc)

    # 1. Binance Future 必须优先比较 row.book_timestamp 而非 premiumIndex 的 row.upstream_timestamp
    bn_row = _snap(
        exchange="binance",
        market_type=MarketType.FUTURE,
        symbol="BTCUSDT",
        raw_symbol="BTCUSDT",
        bid=100.0,
        ask=100.2,
        now=t_prem_newer,
        book_timestamp=t_book_old,
        upstream_timestamp=t_prem_newer,
    )
    overlaid_bn = apply_live_bbo_overlay(bn_row, app_state=state, now=now, stale_after=120.0)
    assert (overlaid_bn.bid, overlaid_bn.ask) == (103.0, 103.2)
    assert overlaid_bn.upstream_timestamp == t_prem_newer  # 不篡改底层资费/标价年龄

    # 2. OKX 10x 别名倍率严格保真（价格 * 10，数量 / 10）
    okx_row = _snap(
        exchange="okx",
        market_type=MarketType.FUTURE,
        symbol="ANTHROPICUSDT",
        base="ANTHROPIC",
        raw_symbol="ANTHROPIC-USDT-SWAP",
        bid=100.0,
        ask=101.0,
        now=t_book_old,
        upstream_timestamp=t_book_old,
        symbol_alias_price_multiplier=10.0,
    )
    overlaid_okx = apply_live_bbo_overlay(okx_row, app_state=state, now=now, stale_after=120.0)
    assert overlaid_okx.bid == pytest.approx(105.0)
    assert overlaid_okx.ask == pytest.approx(106.0)
    assert overlaid_okx.bid_size == pytest.approx(5.0)
    assert overlaid_okx.ask_size == pytest.approx(6.0)

    # 3. 宽限窗内（150s <= max(120*4, 180)）允许叠加鲜活 BBO，但绝不篡改底层 timestamp/upstream_timestamp
    grace_row = bn_row.model_copy(
        update={
            "timestamp": now - timedelta(seconds=150),
            "upstream_timestamp": now - timedelta(seconds=150),
            "book_timestamp": now - timedelta(seconds=150),
        }
    )
    overlaid_grace = apply_live_bbo_overlay(grace_row, app_state=state, now=now, stale_after=120.0)
    assert (overlaid_grace.bid, overlaid_grace.ask) == (103.0, 103.2)
    assert overlaid_grace.upstream_timestamp == now - timedelta(seconds=150)
    assert overlaid_grace.timestamp == now - timedelta(seconds=150)

    # 4. 超出宽限窗（500s > max(120*4, 180)=480s）的快照绝不再叠加
    dead_row = bn_row.model_copy(
        update={
            "timestamp": now - timedelta(seconds=500),
            "upstream_timestamp": now - timedelta(seconds=500),
            "book_timestamp": now - timedelta(seconds=500),
        }
    )
    assert apply_live_bbo_overlay(dead_row, app_state=state, now=now, stale_after=120.0) is dead_row


def test_extract_live_bbo_targets_priority_and_dead_leg_exclusion():
    now = datetime.now(UTC)
    store = SnapshotStore()
    store.set_all_markets([
        _snap(exchange="binance", symbol="HOLDUSDT", raw_symbol="HOLDUSDT", now=now),
        _snap(exchange="gate", symbol="HOLDUSDT", raw_symbol="HOLD_USDT", now=now),
        _snap(exchange="bybit", symbol="RUNUSDT", raw_symbol="RUNUSDT", now=now),
        _snap(exchange="okx", symbol="RUNUSDT", raw_symbol="RUN-USDT-SWAP", now=now),
        _snap(exchange="bitget", symbol="PAUSEUSDT", raw_symbol="PAUSEUSDT", now=now),
    ])
    state = SimpleNamespace(snapshot_store=store)
    lookup = build_market_lookup_from_state(state, RiskSettings(), now=now, stale_after=120.0)

    c_paused = project_web_astro_card(
        _sample_pair(card_id="p1", name="PAUSE", buy_ex="bitget", sell_ex="binance", status=False),
        lookup, now=now, upstream_order=0,
    )
    c_running = project_web_astro_card(
        _sample_pair(card_id="r1", name="RUN", buy_ex="bybit", sell_ex="okx", status=True, disable_open=False),
        lookup, now=now, upstream_order=1,
    )
    c_holding = project_web_astro_card(
        _sample_pair(card_id="h1", name="HOLD", buy_ex="gc-gate", sell_ex="binance", status=True, qty_a="1", avg_a="100"),
        lookup, now=now, upstream_order=2,
    )
    gate_pins, cex_targets = extract_live_bbo_targets([c_paused, c_running, c_holding])
    assert gate_pins == {"spot": [], "future": ["HOLD_USDT"]}
    # 优先级：持仓(HOLD) > 运行(RUN) > 暂停(PAUSE)；PAUSE 的 binance 腿未匹配行情(raw_symbol_b=None)不得进入目标
    assert cex_targets == [
        ("binance", "future", "HOLDUSDT"),
        ("bybit", "future", "RUNUSDT"),
        ("okx", "future", "RUN-USDT-SWAP"),
        ("bitget", "future", "PAUSEUSDT"),
    ]


# ---------------------------------------------------------------------------
# 5. 端到端 API 与 cache_census 集成验证
# ---------------------------------------------------------------------------

async def test_web_astro_cards_api_overlays_live_bbo_touches_sources_and_census(mobile_app, fake_clock):
    app, client = mobile_app
    now = datetime.now(UTC)
    old_ts = now - timedelta(seconds=8)

    # 种子 SnapshotStore：Binance 买 ask=100.0，Bybit 卖 bid=101.0（旧价差 ~0.995%）
    m_bn = _snap(exchange="binance", symbol="BTCUSDT", raw_symbol="BTCUSDT", bid=99.9, ask=100.0, now=old_ts, book_timestamp=old_ts, upstream_timestamp=old_ts)
    m_by = _snap(exchange="bybit", symbol="BTCUSDT", raw_symbol="BTCUSDT", bid=101.0, ask=101.1, now=old_ts)
    m_gt = _snap(exchange="gate", symbol="ETHUSDT", base="ETH", raw_symbol="ETH_USDT", bid=2000.0, ask=2001.0, volume_24h_usdt=1000.0, now=old_ts)
    app.state.snapshot_store.set_all_markets([m_bn, m_by, m_gt])
    app.state.snapshot_store.set_markets([m_bn, m_by, m_gt])
    app.state.snapshot_store.mark_published(old_ts)

    # 注入 Layer 2 实时 BBO：Bybit 卖 bid 涨到 103.0（新价差应跳变至 ~2.9557%）
    app.state.astro_card_live_bbo._put_quote(
        ("bybit", "future", "BTCUSDT"),
        LiveBboQuote(103.0, 103.1, 10.0, 10.0, now, now, time.monotonic()),
    )

    pairs = [
        _sample_pair(card_id="c-btc", name="BTC", buy_ex="binance", sell_ex="bybit", status=True, disable_open=False),
        _sample_pair(card_id="c-eth", name="ETH", buy_ex="gate", sell_ex="binance", status=True, disable_open=False),
    ]
    app.state.astro_client = _make_real_astro_client(pairs)
    app.state.settings = replace(
        app.state.settings,
        dashboard_api_token="c" * 64,
        gate_bbo_enabled=True,
    )
    app.state.gate_bbo_runtime.settings = app.state.settings

    resp = await _login(client, fake_clock.code(-1), scope="full")
    assert resp.status_code == 200

    res = await client.get(CARDS_API)
    assert res.status_code == 200
    body = res.json()
    btc_card = next(c for c in body["cards"] if c["id"] == "c-btc")
    # (103.0 - 100.0) / 101.5 * 100 = 2.9557%
    assert btc_card["open_spread_now"] == pytest.approx(2.9557, abs=0.001)
    assert ("bybit", "future", "BTCUSDT") in app.state.astro_card_live_bbo._targets
    assert "ETH_USDT" in app.state.gate_bbo_runtime._pinned["future"]
    assert "ETH_USDT" in app.state.gate_bbo_runtime._subscriptions["future"]

    # 单卡详情 replace=False 不得清空列表已触活的其他目标
    detail_res = await client.get(f"{CARDS_API}/c-btc")
    assert detail_res.status_code == 200
    assert detail_res.json()["card"]["open_spread_now"] == pytest.approx(2.9557, abs=0.001)
    assert "ETH_USDT" in app.state.gate_bbo_runtime._pinned["future"]

    # /api/health/detail 可观测 astro_card_live_bbo 状态
    h_detail = await client.get("/api/health/detail")
    assert h_detail.status_code == 200
    assert h_detail.json()["astro_card_live_bbo"]["targets_count"] >= 2

    # cache_census 路径核查且归因顺序正确（_instrument_by_symbol 位于 _all_markets 之后）
    targets = cache_census.build_census_targets(app.state)
    names = [t.name for t in targets]
    assert names.index("snapshot_store._all_markets") < names.index("snapshot_store._instrument_by_symbol")
    for path in (
        "snapshot_store._instrument_by_symbol",
        "astro_card_live_bbo._quotes",
        "astro_card_live_bbo._targets",
        "astro_card_live_bbo._invalid_targets",
    ):
        assert path in names
    report = cache_census.run_census([t for t in targets if t.name in {
        "snapshot_store._all_markets",
        "snapshot_store._instrument_by_symbol",
        "astro_card_live_bbo._quotes",
        "astro_card_live_bbo._targets",
    }])
    assert not report.get("census_errors")
    by_name = {r["name"]: r for r in report["cache_census"]}
    assert not by_name["astro_card_live_bbo._quotes"].get("missing")
    assert by_name["astro_card_live_bbo._quotes"]["entries"] >= 1


# ---------------------------------------------------------------------------
# 6. 红队盲审 P1/P2 回归专项（满容双腿替换、按组错误隔离、非 USDT/过期 FX、关闭防泄漏）
# ---------------------------------------------------------------------------

async def test_redteam_p1_p2_regressions(monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr(live_bbo_module, "monotonic", lambda: clock[0])
    now = datetime(2026, 12, 21, 12, 0, 10, tzinfo=UTC)

    # P1-1: 满 64 键时 replace=False 传入同卡双腿，两腿必须全部保留不互相顶掉
    svc = AstroCardLiveBboService(max_targets=64)
    svc.touch([("binance", "future", f"S{i}USDT") for i in range(64)], replace=True)
    assert len(svc._targets) == 64
    svc.touch([("bybit", "future", "NEW_A_USDT"), ("okx", "future", "NEW-B-USDT-SWAP")], replace=False)
    assert len(svc._targets) == 64
    assert ("bybit", "future", "NEW_A_USDT") in svc._targets
    assert ("okx", "future", "NEW-B-USDT-SWAP") in svc._targets

    rt = GateBboRuntime(Settings(gate_bbo_enabled=False))
    rt.pin_subscriptions({"future": [f"G{i}_USDT" for i in range(64)]}, replace=True)
    rt.pin_subscriptions({"spot": ["DETAIL_A_USDT"], "future": ["DETAIL_B_USDT"]}, replace=False)
    assert len(rt._pinned["spot"]) + len(rt._pinned["future"]) == 64
    assert "DETAIL_A_USDT" in rt._pinned["spot"]
    assert "DETAIL_B_USDT" in rt._pinned["future"]

    # P1-2 & P2: 非限频 500 错按 (exchange, market_type) 隔离不连坐同所另一市场；单币 51001/10001/40034 进负缓存；Spot 停牌币(bid=0)在全量中存在不被误杀；aclose 后不新建 client
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "fapi.binance.com" in url:
            return httpx.Response(500, json={"msg": "internal error"})
        if "data-api.binance.vision" in url:
            if "symbols=" in url:
                return httpx.Response(400, json={"code": -1121})
            return httpx.Response(200, json=[
                {"symbol": "BTCUSDT", "bidPrice": "100.0", "bidQty": "1", "askPrice": "100.5", "askQty": "1"},
                {"symbol": "HALTUSDT", "bidPrice": "0", "bidQty": "0", "askPrice": "0", "askQty": "0"},
            ])
        if "okx.com" in url:
            return httpx.Response(200, json={"code": "51001", "msg": "Instrument ID does not exist", "data": []})
        if "bybit.com" in url:
            return httpx.Response(200, json={"retCode": 10001, "retMsg": "Not supported symbols"})
        if "bitget.com" in url:
            return httpx.Response(200, json={"code": "40034", "msg": "Parameter does not exist"})
        raise AssertionError(url)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc2 = AstroCardLiveBboService(client=client)
        svc2.touch([
            ("binance", "future", "BTCUSDT"),
            ("binance", "future", "ETHUSDT"),
            ("binance", "spot", "BTCUSDT"),
            ("binance", "spot", "HALTUSDT"),
            ("binance", "spot", "GONEUSDT"),
            ("okx", "future", "GONE-USDT-SWAP"),
            ("bybit", "future", "GONEUSDT"),
            ("bitget", "future", "GONEUSDT"),
        ])
        await svc2.poll_once()
        await svc2.poll_once()
        # binance:future 连续 2 次 500 独立退避，但 binance:spot 完全不受连坐
        assert ("binance", "future") in svc2._group_backoff_until
        assert ("binance", "spot") not in svc2._group_backoff_until
        assert "binance" not in svc2._backoff_until
        # GONEUSDT 不在全量列表进负缓存，但 HALTUSDT(bid=0 停牌)在全量列表中存在绝不被误拉黑
        assert ("binance", "spot", "GONEUSDT") in svc2._invalid_targets
        assert ("binance", "spot", "HALTUSDT") not in svc2._invalid_targets
        assert ("okx", "future", "GONE-USDT-SWAP") in svc2._invalid_targets
        assert ("bybit", "future", "GONEUSDT") in svc2._invalid_targets
        assert ("bitget", "future", "GONEUSDT") in svc2._invalid_targets
        await svc2.aclose()

    svc3 = AstroCardLiveBboService()
    await svc3.aclose()
    with pytest.raises(live_bbo_module._ExchangeFetchError):
        svc3._ensure_client()
    assert svc3._client is None

    # P1-3: 非 USDT 抵押计价（USDH / HL_TOKEN_3）缺 FX 转换源必须 fail-closed；过期 quote_conversion_valid_until 必须 fail-closed
    hl = HyperliquidBboStream()
    hl._connected = True
    hl._coins = {"xyz:GOLD", "BTC"}
    hl._last_message_at = time.monotonic()
    hl._quotes = {
        "xyz:GOLD": (2000.0, 1.0, 2001.0, 1.0, int(now.timestamp() * 1000), time.monotonic()),
        "BTC": (101.0, 1.0, 101.5, 1.0, int(now.timestamp() * 1000), time.monotonic()),
    }
    state = SimpleNamespace(hyperliquid_bbo_stream=hl)

    usdh_row = _snap(
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        symbol="GOLDUSDT",
        raw_symbol="xyz:GOLD",
        dex="xyz",
        bid=1999.0,
        ask=2000.0,
        now=now - timedelta(seconds=5),
        original_quote_currency="USDH",
        quote_conversion_source=None,
        quote_kind="reference",
        is_estimated=True,
    )
    assert apply_live_bbo_overlay(usdh_row, app_state=state, now=now, stale_after=120.0) is usdh_row

    expired_fx_row = _snap(
        exchange="hyperliquid",
        market_type=MarketType.FUTURE,
        symbol="BTCUSDT",
        raw_symbol="BTC",
        dex="main",
        bid=100.0,
        ask=100.5,
        now=now - timedelta(seconds=5),
        original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_bid=1.0,
        quote_conversion_ask=1.0,
        quote_kind="reference",
        is_estimated=True,
    ).model_copy(update={"quote_conversion_valid_until": now - timedelta(seconds=1)})
    assert apply_live_bbo_overlay(expired_fx_row, app_state=state, now=now, stale_after=120.0) is expired_fx_row


async def test_astro_card_funding_cap_projection_and_aster_funding_info():
    from app.exchanges.aster import AsterAdapter

    now = datetime.now(UTC)
    store = SnapshotStore()
    store.set_all_markets([
        _snap(exchange="binance", market_type=MarketType.FUTURE, symbol="INITUSDT", raw_symbol="INITUSDT", now=now).model_copy(
            update={"funding_cap_pct": 2.0, "funding_floor_pct": -2.0}
        ),
        _snap(exchange="bybit", market_type=MarketType.FUTURE, symbol="INITUSDT", raw_symbol="INITUSDT", now=now).model_copy(
            update={"funding_cap_pct": 0.75, "funding_floor_pct": -0.5}
        ),
        _snap(exchange="binance", market_type=MarketType.SPOT, symbol="ETHUSDT", raw_symbol="ETHUSDT", now=now),
        _snap(exchange="okx", market_type=MarketType.FUTURE, symbol="ETHUSDT", raw_symbol="ETH-USDT-SWAP", now=now).model_copy(
            update={"funding_cap_pct": 0.375, "funding_floor_pct": None}
        ),
    ])
    lookup = build_market_lookup_from_state(SimpleNamespace(snapshot_store=store), RiskSettings(), now=now)

    ff = project_web_astro_card(
        _sample_pair(card_id="cap-ff", name="INIT", pair_type="FF", buy_ex="binance", sell_ex="bybit"),
        lookup,
        now=now,
    )
    assert (ff.funding_cap_pct_a, ff.funding_floor_pct_a) == (2.0, -2.0)
    assert (ff.funding_cap_pct_b, ff.funding_floor_pct_b) == (0.75, -0.5)

    sf = project_web_astro_card(
        _sample_pair(card_id="cap-sf", name="ETH", pair_type="SF", buy_ex="binance", sell_ex="okx"),
        lookup,
        now=now,
    )
    assert (sf.funding_cap_pct_a, sf.funding_floor_pct_a) == (None, None)
    assert (sf.funding_cap_pct_b, sf.funding_floor_pct_b) == (0.375, -0.375)

    # 验证 AsterAdapter 从 /fapi/v1/fundingInfo 零额外请求解析 fundingFeeCap / fundingFeeFloor
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/ticker/bookTicker" in url:
            return httpx.Response(200, json=[{"symbol": "BTCUSDT", "bidPrice": "100", "bidQty": "1", "askPrice": "101", "askQty": "1"}])
        if "/fundingInfo" in url:
            return httpx.Response(200, json=[{"symbol": "BTCUSDT", "fundingIntervalHours": 4, "fundingFeeCap": 0.02, "fundingFeeFloor": -0.02}])
        if "/premiumIndex" in url:
            return httpx.Response(200, json=[{"symbol": "BTCUSDT", "lastFundingRate": "0.0001", "markPrice": "100.5", "indexPrice": "100.4"}])
        if "/ticker/24hr" in url:
            return httpx.Response(200, json=[{"symbol": "BTCUSDT", "quoteVolume": "5000000"}])
        if "/exchangeInfo" in url:
            return httpx.Response(200, json={"symbols": []})
        raise AssertionError(url)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await AsterAdapter(client=client).fetch_future_tickers()
        assert len(rows) == 1
        assert rows[0].funding_interval_hours == 4
        assert rows[0].funding_cap_pct == pytest.approx(2.0)
        assert rows[0].funding_floor_pct == pytest.approx(-2.0)


@pytest.mark.parametrize("raw_bs,raw_as", [(1.0, None), (None, 2.0), (None, None)])
def test_layer1_gate_future_fractional_zero_size_overlay_and_card_spread(monkeypatch, raw_bs, raw_as):
    now = datetime(2026, 12, 21, 12, 0, 10, tzinfo=UTC)
    ts_old = now - timedelta(seconds=5)
    ts_ws = now - timedelta(milliseconds=200)
    monkeypatch.setattr(gate_rt_module, "monotonic", lambda: 100.0)
    monkeypatch.setattr(gate_rt_module, "time", lambda: now.timestamp())

    gate_rt = GateBboRuntime(Settings(gate_bbo_enabled=True))
    gate_rt.set_subscriptions({"spot": ["BTW_USDT"], "future": ["BTW_USDT"]})
    gate_rt._process = SimpleNamespace(is_alive=lambda: True, pid=99)
    gate_rt._connections = {
        "spot": {"connected": True, "last_message_at": 99.8, "generation": 1},
        "future": {"connected": True, "last_message_at": 99.8, "generation": 1},
    }
    gate_rt._quotes = {
        ("future", "BTW_USDT"): (1.366423, raw_bs, 1.368179, raw_as, int(ts_ws.timestamp() * 1000), 100, 1),
        ("spot", "BTW_USDT"): (1.36, None, 1.37, 1.0, int(ts_ws.timestamp() * 1000), 101, 1),
    }

    stale_gate_rest = _snap(
        exchange="gate",
        market_type=MarketType.FUTURE,
        symbol="BTWUSDT",
        base="BTW",
        raw_symbol="BTW_USDT",
        bid=1.34,
        ask=1.345,
        bid_size=500.0,
        ask_size=600.0,
        now=ts_old,
        upstream_timestamp=ts_old,
        contract_size_multiplier=100.0,
        quote_time_source="received_batch",
        is_estimated=True,
    )
    bybit_live = _snap(
        exchange="bybit",
        market_type=MarketType.FUTURE,
        symbol="BTWUSDT",
        base="BTW",
        raw_symbol="BTWUSDT",
        bid=1.375,
        ask=1.377,
        now=ts_ws,
        upstream_timestamp=ts_ws,
    )
    store = SnapshotStore()
    store.set_all_markets([stale_gate_rest, bybit_live])
    state = SimpleNamespace(snapshot_store=store, gate_bbo_runtime=gate_rt)

    overlaid = apply_live_bbo_overlay(stale_gate_rest, app_state=state, now=now, stale_after=120.0)
    assert overlaid.bid == pytest.approx(1.366423)
    assert overlaid.ask == pytest.approx(1.368179)
    assert overlaid.bid_size == (None if raw_bs is None else pytest.approx(raw_bs * 100.0))
    assert overlaid.ask_size == (None if raw_as is None else pytest.approx(raw_as * 100.0))
    assert overlaid.quote_time_source == "ws"
    assert overlaid.is_estimated is False
    assert overlaid.estimated_fields == []
    assert overlaid.book_timestamp == ts_ws
    assert overlaid.timestamp == ts_old

    # FR BTW 卡片价差必须基于实时 Gate WS (ask=1.368179 / bid=1.366423) 而非滞后 REST (1.345 / 1.34)
    lookup = build_market_lookup_from_state(state, RiskSettings(), now=now, stale_after=120.0)
    card = project_web_astro_card(
        _sample_pair(card_id="fr-btw", name="BTW", pair_type="FF", buy_ex="gc-gate", sell_ex="gc-bybit"),
        lookup,
        now=now,
    )
    expected_open = round((1.375 - 1.368179) / ((1.375 + 1.368179) / 2.0) * 100.0, 4)
    expected_close = round((1.377 - 1.366423) / ((1.377 + 1.366423) / 2.0) * 100.0, 4)
    assert card.open_spread_now == pytest.approx(expected_open)
    assert card.close_spread_now == pytest.approx(expected_close)

    # 守卫：缺失乘数、现货 None size、绕过 get_fresh 的 0/bool size 均严格 fail-closed
    no_mult = stale_gate_rest.model_copy(update={"contract_size_multiplier": None})
    assert apply_live_bbo_overlay(no_mult, app_state=state, now=now, stale_after=120.0) is no_mult
    spot_row = stale_gate_rest.model_copy(update={"market_type": MarketType.SPOT, "contract_size_multiplier": None})
    assert apply_live_bbo_overlay(spot_row, app_state=state, now=now, stale_after=120.0) is spot_row
    for bad_size in (0, -1.0, True, float("nan")):
        bad_rt = SimpleNamespace(
            get_fresh=lambda *_args, s=bad_size: (1.366, s, 1.368, 1.0, int(ts_ws.timestamp() * 1000), 1, 1)
        )
        assert apply_live_bbo_overlay(
            stale_gate_rest, app_state=SimpleNamespace(gate_bbo_runtime=bad_rt), now=now, stale_after=120.0
        ) is stale_gate_rest




"""#T059 回归单测：增量 WS 120s 新鲜度对齐 + HL max_coins=800 与 pin_coins 置顶 + 活跃 HIP-3 DEX 优先刷新。"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.exchanges import hyperliquid as hl_module
from app.exchanges import hyperliquid_bbo as hl_bbo_module
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.exchanges.hyperliquid_bbo import HyperliquidBboStream
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import RiskSettings
from app.services.astro_card_projection import (
    apply_live_bbo_overlay,
    build_market_lookup_from_state,
    is_market_display_fresh,
    project_web_astro_card,
)
from app.services.snapshot_store import SnapshotStore
from app.services.web_astro_cards import SAFE_CLOSE_SNAPSHOT_MAX_AGE_SECONDS


def _snap(
    *,
    exchange: str,
    symbol: str = "OPENAIUSDT",
    base: str = "OPENAI",
    raw_symbol: str = "io:OAI",
    bid: float = 1500.0,
    ask: float = 1501.0,
    funding_rate_pct: float = 0.02,
    interval_h: int = 1,
    ts: datetime,
    upstream_ts: datetime | None = None,
    book_ts: datetime | None = None,
    dex: str | None = "io",
    quote_kind: str = "book",
    data_source: str = "Hyperliquid metaAndAssetCtxs + WS bbo",
    is_estimated: bool = False,
) -> MarketSnapshot:
    return MarketSnapshot(
        exchange=exchange,
        market_type=MarketType.FUTURE,
        symbol=symbol,
        base=base,
        raw_symbol=raw_symbol,
        bid=bid,
        ask=ask,
        bid_size=5.0,
        ask_size=5.0,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=interval_h,
        timestamp=ts,
        upstream_timestamp=upstream_ts if upstream_ts is not None else ts,
        book_timestamp=book_ts if book_ts is not None else (upstream_ts if upstream_ts is not None else ts),
        dex=dex,
        quote_kind=quote_kind,
        quote_time_source="upstream",
        data_source=data_source,
        is_estimated=is_estimated,
    )


def _pair() -> dict:
    return {
        "id": "card-openai-gt-hl",
        "name": "OPENAI",
        "type": "FF",
        "buyEx": "gc-gate",
        "sellEx": "gc-hl",
        "bHlDex": "io",
        "status": True,
        "disableOpen": False,
        "disableClose": False,
        "openPosition": "5.0",
        "closePosition": "2.0",
        "aExPosition": "1.0",
        "bExPosition": "1.0",
        "avgOpenAExPrice": "1400.0",
        "avgOpenBExPrice": "1500.0",
        "maxTrade": "2000",
    }


def test_hl_incremental_ws_45s_quiet_book_stays_fresh_and_disconnect_or_timeout_degrades():
    now = datetime(2026, 12, 29, 2, 0, 0, tzinfo=UTC)
    gt_fresh = _snap(
        exchange="gate",
        raw_symbol="OPENAI_USDT",
        bid=1400.0,
        ask=1401.0,
        funding_rate_pct=0.01,
        interval_h=8,
        ts=now - timedelta(seconds=2),
        dex=None,
        data_source="Gate WS",
    )

    # 1) 连接鲜活（received_age=2s）、盘口 45s 无跳价（upstream_age=45s <= 120s）：stale=False，但 snapshot_age_s=45.0 仍严拦 Safe Close
    hl_quiet_45 = _snap(
        exchange="hyperliquid",
        ts=now - timedelta(seconds=2),
        upstream_ts=now - timedelta(seconds=45),
    )
    live_stream = HyperliquidBboStream()
    live_stream._connected = True
    store_45 = SnapshotStore()
    store_45.set_all_markets([gt_fresh, hl_quiet_45])
    lookup_45 = build_market_lookup_from_state(
        SimpleNamespace(snapshot_store=store_45, hyperliquid_bbo_stream=live_stream),
        RiskSettings(stale_after_seconds=30),
        now=now,
        stale_after=30.0,
    )
    card_45 = project_web_astro_card(_pair(), lookup_45, now=now, stale_after=30.0)
    assert card_45.open_spread_now is not None
    assert card_45.close_spread_now is not None
    assert card_45.net_funding_hourly_pct is not None
    assert card_45.stale is False
    assert card_45.metric_error == ""
    assert card_45.snapshot_age_s == pytest.approx(45.0)
    assert card_45.snapshot_age_s > SAFE_CLOSE_SNAPSHOT_MAX_AGE_SECONDS
    assert is_market_display_fresh(hl_quiet_45, now, 30.0) == (True, 2.0)

    # 2) WS 断连（_connected=False）：立即降级 quote_kind -> reference，stale=True
    dead_stream = HyperliquidBboStream()
    dead_stream._connected = False
    lookup_disc = build_market_lookup_from_state(
        SimpleNamespace(snapshot_store=store_45, hyperliquid_bbo_stream=dead_stream),
        RiskSettings(stale_after_seconds=30),
        now=now,
        stale_after=30.0,
    )
    card_disc = project_web_astro_card(_pair(), lookup_disc, now=now, stale_after=30.0)
    assert card_disc.stale is True
    assert card_disc.snapshot_age_s == pytest.approx(45.0)

    # 3) received_age=35s > 30s：即使 quote_kind="book" 也必须降级 stale=True
    hl_recv_stale = _snap(
        exchange="hyperliquid",
        ts=now - timedelta(seconds=35),
        upstream_ts=now - timedelta(seconds=45),
    )
    assert is_market_display_fresh(hl_recv_stale, now, 30.0) == (False, 35.0)
    store_recv = SnapshotStore()
    store_recv.set_all_markets([gt_fresh, hl_recv_stale])
    lookup_recv = build_market_lookup_from_state(
        SimpleNamespace(snapshot_store=store_recv, hyperliquid_bbo_stream=live_stream),
        RiskSettings(stale_after_seconds=30),
        now=now,
        stale_after=30.0,
    )
    card_recv = project_web_astro_card(_pair(), lookup_recv, now=now, stale_after=30.0)
    assert card_recv.stale is True

    # 4) upstream_age=125s > 120s：必须降级 stale=True
    hl_up_stale = _snap(
        exchange="hyperliquid",
        ts=now - timedelta(seconds=2),
        upstream_ts=now - timedelta(seconds=125),
    )
    assert is_market_display_fresh(hl_up_stale, now, 30.0) == (False, 125.0)
    store_up = SnapshotStore()
    store_up.set_all_markets([gt_fresh, hl_up_stale])
    lookup_up = build_market_lookup_from_state(
        SimpleNamespace(snapshot_store=store_up, hyperliquid_bbo_stream=live_stream),
        RiskSettings(stale_after_seconds=30),
        now=now,
        stale_after=30.0,
    )
    card_up = project_web_astro_card(_pair(), lookup_up, now=now, stale_after=30.0)
    assert card_up.stale is True
    assert card_up.snapshot_age_s == pytest.approx(125.0)


def test_hl_ws_overlay_accepts_45s_quiet_book_from_live_stream(monkeypatch):
    clock = [500.0]
    monkeypatch.setattr(hl_bbo_module, "monotonic", lambda: clock[0])
    now = datetime(2026, 12, 29, 2, 0, 0, tzinfo=UTC)
    stream = HyperliquidBboStream()
    stream._connected = True
    stream.set_coins(["io:OAI"])
    ex_ts_ms = int((now - timedelta(seconds=45)).timestamp() * 1000)
    stream.handle_message(json.dumps({
        "channel": "bbo",
        "data": {
            "coin": "io:OAI",
            "time": ex_ts_ms,
            "bbo": [{"px": "1500", "sz": "2"}, {"px": "1502", "sz": "3"}],
        },
    }))
    # 模拟 2s 前刚收到另一条币种帧（连接鲜活），io:OAI 盘口自身 45s 无跳价
    clock[0] += 45.0
    stream._last_message_at = clock[0] - 2.0
    row = _snap(
        exchange="hyperliquid",
        ts=now - timedelta(seconds=2),
        upstream_ts=now - timedelta(seconds=50),
        book_ts=now - timedelta(seconds=50),
        quote_kind="reference",
        is_estimated=True,
    )
    overlaid = apply_live_bbo_overlay(
        row,
        app_state=SimpleNamespace(hyperliquid_bbo_stream=stream),
        now=now,
        stale_after=30.0,
    )
    assert overlaid.quote_kind == "book"
    assert overlaid.bid == 1500.0
    assert overlaid.ask == 1502.0


def test_hl_bbo_default_800_and_pin_coins_survives_850_universe():
    assert Settings().hl_bbo_max_coins == 800
    stream = HyperliquidBboStream()
    assert stream.max_coins == 800

    # 650 个币（含排在 ASCII 末尾的 xyz:OPENAI / xyz:SAMSUNG / io:OAI）全量进入订阅
    coins_650 = [f"A{i:03d}" for i in range(647)] + ["io:OAI", "xyz:OPENAI", "xyz:SAMSUNG"]
    stream.set_coins(coins_650)
    assert len(stream._coins) == 650
    assert {"io:OAI", "xyz:OPENAI", "xyz:SAMSUNG"}.issubset(stream._coins)

    # 超 800（850 币）时，pin_coins 中的持仓/固定卡标的 100% 优先保留，不被 ASCII 顺序踢出
    coins_850 = [f"A{i:03d}" for i in range(847)] + ["io:OAI", "xyz:OPENAI", "xyz:SAMSUNG"]
    stream.set_coins(coins_850)
    assert "xyz:OPENAI" not in stream._coins
    stream.pin_coins(["xyz:OPENAI", "xyz:SAMSUNG"], replace=True, source="astro")
    stream.pin_coins(["io:OAI"], replace=True, source="triage")
    assert len(stream._coins) == 800
    assert {"io:OAI", "xyz:OPENAI", "xyz:SAMSUNG"}.issubset(stream._coins)
    assert stream.pinned_dexes() == {"io", "xyz"}

    # 清空单源不影响另一源
    stream.pin_coins([], replace=True, source="triage")
    assert {"xyz:OPENAI", "xyz:SAMSUNG"}.issubset(stream._coins)
    assert stream.pinned_dexes() == {"xyz"}


@pytest.mark.asyncio
async def test_hyperliquid_adapter_prioritizes_pinned_hip3_dexes_without_extra_weight(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(hl_module, "monotonic", lambda: clock[0])
    posts: list[tuple[str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        req_type = body["type"]
        dex = body.get("dex")
        posts.append((req_type, dex))
        if req_type == "perpDexs":
            return httpx.Response(200, json=[
                {"name": "d1"}, {"name": "d2"}, {"name": "d3"}, {"name": "d4"},
                {"name": "d5"}, {"name": "d6"}, {"name": "io"}, {"name": "xyz"},
            ])
        if req_type == "predictedFundings":
            return httpx.Response(200, json=[])
        if req_type == "perpsAtOpenInterestCap":
            return httpx.Response(200, json=[])
        if req_type == "metaAndAssetCtxs":
            coin = f"{dex}:COIN" if dex else "BTC"
            return httpx.Response(200, json=[
                {"universe": [{"name": coin, "szDecimals": 2, "maxLeverage": 5}]},
                [{"midPx": "100", "markPx": "100", "oraclePx": "100", "funding": "0.0001", "dayNtlVlm": "5000000"}],
            ])
        raise AssertionError(f"unexpected request: {body}")

    stream = HyperliquidBboStream()
    stream.pin_coins(["io:COIN", "xyz:COIN"], replace=True, source="astro")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HyperliquidAdapter(client=client, bbo_stream=stream)
        # 冷启动全量拉取 8 个活跃 HIP-3 DEX
        await adapter.fetch_future_tickers()
        posts.clear()

        # +16s：达到 pinned TTL(15s) 但未达常规 active_ttl(24s)，仅优先刷新 io 与 xyz
        clock[0] += hl_module.HL_HIP3_PINNED_REFRESH_SECONDS + 1.0
        await adapter.fetch_future_tickers()
        hip3_at_16 = {dex for t, dex in posts if t == "metaAndAssetCtxs" and dex is not None}
        assert hip3_at_16 == {"io", "xyz"}

        # 再推进 +25s：所有 8 个 DEX 都已到期，单拍配额上限仍为 ceil(8/2)=4（零新增权重），且 io/xyz 必被置前选中
        posts.clear()
        clock[0] += 25.0
        await adapter.fetch_future_tickers()
        hip3_at_41 = [dex for t, dex in posts if t == "metaAndAssetCtxs" and dex is not None]
        assert len(hip3_at_41) == 4
        assert {"io", "xyz"}.issubset(hip3_at_41)

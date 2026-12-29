"""#T057 回归单测：Binance 元数据 TTL 减负 + Layer 2 BBO 续命 + raw_symbol 保活 + 180s 展示宽限窗。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.exchanges import binance as binance_mod
from app.exchanges.binance import BinanceAdapter
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import RiskSettings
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
from app.services.snapshot_store import SnapshotStore
from app.services.web_astro_cards import SAFE_CLOSE_SNAPSHOT_MAX_AGE_SECONDS


def _snap(
    *,
    exchange: str,
    symbol: str = "OPENAIUSDT",
    base: str = "OPENAI",
    raw_symbol: str = "OPENAIUSDT",
    bid: float = 1400.0,
    ask: float = 1401.0,
    funding_rate_pct: float = 0.01,
    interval_h: int = 8,
    ts: datetime,
    book_ts: datetime | None = None,
    upstream_ts: datetime | None = None,
    dex: str | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        exchange=exchange,
        market_type=MarketType.FUTURE,
        symbol=symbol,
        base=base,
        raw_symbol=raw_symbol,
        bid=bid,
        ask=ask,
        bid_size=10.0,
        ask_size=10.0,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=interval_h,
        timestamp=ts,
        book_timestamp=book_ts if book_ts is not None else ts,
        upstream_timestamp=upstream_ts if upstream_ts is not None else ts,
        dex=dex,
        quote_kind="book",
        quote_time_source="upstream",
        is_estimated=False,
    )


def _pair() -> dict:
    return {
        "id": "card-openai-bn-hl",
        "name": "OPENAI",
        "type": "FF",
        "buyEx": "gc-binance",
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
        "avgOpenBExPrice": "1490.0",
        "maxTrade": "2000",
    }


@pytest.mark.asyncio
async def test_binance_metadata_ttl_cache_concurrency_and_failure_preserve(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(binance_mod, "monotonic", lambda: clock[0])

    adapter = BinanceAdapter()
    prefix = adapter.futures_base_url + "/fapi/v1/"
    calls: dict[str, int] = {}
    fail_meta = False
    version = [1]

    async def fake_get_json(url: str):
        key = url.removeprefix(prefix)
        calls[key] = calls.get(key, 0) + 1
        if key in ("exchangeInfo", "fundingInfo", "ticker/24hr"):
            await asyncio.sleep(0.01)
            if fail_meta:
                raise RuntimeError(f"{key} temporary 429")
        if key == "ticker/bookTicker":
            return [{"symbol": "OPENAIUSDT", "bidPrice": "1400", "askPrice": "1401", "time": 1766900000000}]
        if key == "premiumIndex":
            return [{"symbol": "OPENAIUSDT", "lastFundingRate": "0.0001", "markPrice": "1400.5", "indexPrice": "1400", "time": 1766900000000}]
        if key == "fundingInfo":
            return [{"symbol": "OPENAIUSDT", "fundingIntervalHours": 4 if version[0] == 1 else 1, "adjustedFundingRateCap": "0.02", "adjustedFundingRateFloor": "-0.02"}]
        if key == "ticker/24hr":
            return [{"symbol": "OPENAIUSDT", "quoteVolume": str(8_000_000 * version[0])}]
        if key == "exchangeInfo":
            return {
                "symbols": [
                    {
                        "symbol": "OPENAIUSDT",
                        "contractType": "PERPETUAL",
                        "status": "TRADING",
                        "underlyingType": "COIN",
                    }
                ]
            }
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(adapter, "get_json", fake_get_json)

    # 第 1 拍并发调用两次：验证防并发惊群，3 类元数据各只发 1 次
    r1a, r1b = await asyncio.gather(adapter.fetch_future_tickers(), adapter.fetch_future_tickers())
    assert r1a[0].volume_24h_usdt == pytest.approx(8_000_000.0)
    assert r1b[0].funding_interval_hours == 4
    assert calls["exchangeInfo"] == 1
    assert calls["fundingInfo"] == 1
    assert calls["ticker/24hr"] == 1

    # 第 2/3 拍（+5s, +10s）：3 类元数据全部命中 TTL，仅重拉 bookTicker 与 premiumIndex
    clock[0] = 1005.0
    await adapter.fetch_future_tickers()
    clock[0] = 1010.0
    r3 = await adapter.fetch_future_tickers()
    assert r3[0].volume_24h_usdt == pytest.approx(8_000_000.0)
    assert calls["ticker/bookTicker"] == 4
    assert calls["premiumIndex"] == 4
    assert calls["exchangeInfo"] == 1
    assert calls["fundingInfo"] == 1
    assert calls["ticker/24hr"] == 1

    # +31s：仅 ticker/24hr 过期；若请求失败必须保留旧缓存
    fail_meta = True
    clock[0] = 1031.0
    r_fail = await adapter.fetch_future_tickers()
    assert calls["ticker/24hr"] == 2
    assert calls["fundingInfo"] == 1
    assert calls["exchangeInfo"] == 1
    assert r_fail[0].volume_24h_usdt == pytest.approx(8_000_000.0)

    # 恢复后 24hr 刷新；+61s fundingInfo 刷新；+301s exchangeInfo 刷新
    fail_meta = False
    version[0] = 2
    r_24h = await adapter.fetch_future_tickers()
    assert r_24h[0].volume_24h_usdt == pytest.approx(16_000_000.0)
    assert calls["ticker/24hr"] == 3
    assert calls["fundingInfo"] == 1

    clock[0] = 1061.0
    r_fi = await adapter.fetch_future_tickers()
    assert r_fi[0].funding_interval_hours == 1
    assert calls["fundingInfo"] == 2
    assert calls["exchangeInfo"] == 1

    clock[0] = 1301.0
    await adapter.fetch_future_tickers()
    assert calls["exchangeInfo"] == 2
    await adapter.client.aclose()


@pytest.mark.asyncio
async def test_binance_metadata_empty_or_dirty_payloads_never_poison_cache(monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr(binance_mod, "monotonic", lambda: clock[0])
    adapter = BinanceAdapter()
    prefix = adapter.futures_base_url + "/fapi/v1/"
    phase = ["empty"]

    async def fake_get_json(url: str):
        key = url.removeprefix(prefix)
        if key == "ticker/bookTicker":
            return [{"symbol": "BTCUSDT", "bidPrice": "100", "askPrice": "101", "time": 1766900000000}]
        if key == "premiumIndex":
            return [{"symbol": "BTCUSDT", "lastFundingRate": "0.0001", "markPrice": "100.5", "indexPrice": "100", "time": 1766900000000}]
        if phase[0] == "empty":
            return {"symbols": []} if key == "exchangeInfo" else []
        if phase[0] == "dirty":
            return {"symbols": [{"symbol": "BTCUSDT"}]} if key == "exchangeInfo" else [{"foo": "bar"}]
        if key == "fundingInfo":
            return [{"symbol": "BTCUSDT", "fundingIntervalHours": 1, "adjustedFundingRateCap": "0.02", "adjustedFundingRateFloor": "-0.02"}]
        if key == "ticker/24hr":
            return [{"symbol": "BTCUSDT", "quoteVolume": "9000000"}]
        if key == "exchangeInfo":
            return {
                "symbols": [
                    {"symbol": "BTCUSDT", "contractType": "PERPETUAL", "status": "TRADING"},
                    {"symbol": "DEADUSDT", "contractType": "TRADIFI_PERPETUAL", "status": "SETTLING"},
                ]
            }
        raise AssertionError(key)

    monkeypatch.setattr(adapter, "get_json", fake_get_json)

    # 冷启动空包绝不落缓存
    cold = await adapter.fetch_future_tickers()
    assert cold[0].volume_24h_usdt is None
    assert adapter._contract_multipliers_cache is None
    assert adapter._funding_info_cache is None
    assert adapter._volume_24h_cache is None

    # 下一拍立刻正常填充
    phase[0] = "good"
    good = await adapter.fetch_future_tickers()
    assert good[0].volume_24h_usdt == pytest.approx(9_000_000.0)
    assert good[0].funding_interval_hours == 1
    assert "DEADUSDT" in adapter._contract_multipliers_cache.inactive_tradfi_symbols  # type: ignore[union-attr]

    # TTL 过期后遇到非空脏数组，绝不清空既有热缓存
    phase[0] = "dirty"
    clock[0] = 2400.0
    after_dirty = await adapter.fetch_future_tickers()
    assert after_dirty[0].volume_24h_usdt == pytest.approx(9_000_000.0)
    assert after_dirty[0].funding_interval_hours == 1
    assert "DEADUSDT" in adapter._contract_multipliers_cache.inactive_tradfi_symbols  # type: ignore[union-attr]
    await adapter.client.aclose()


def test_layer2_bbo_overlay_keeps_45s_base_alive_while_preserving_stale_guard():
    now = datetime(2026, 12, 29, 1, 0, 0, tzinfo=UTC)
    bn_old = _snap(exchange="binance", bid=1400.0, ask=1401.0, funding_rate_pct=0.01, interval_h=8, ts=now - timedelta(seconds=45))
    hl_fresh = _snap(exchange="hyperliquid", symbol="OPENAIUSDT", base="OPENAI", raw_symbol="io:OAI", bid=1500.0, ask=1501.0, funding_rate_pct=0.02, interval_h=1, ts=now - timedelta(seconds=2), dex="io")

    svc = AstroCardLiveBboService()
    svc._quotes[("binance", "future", "OPENAIUSDT")] = LiveBboQuote(
        bid=1410.0,
        ask=1411.0,
        bid_size=8.0,
        ask_size=9.0,
        upstream_timestamp=now - timedelta(seconds=2),
        fetched_at=now - timedelta(seconds=2),
        received_mono=100.0,
    )
    svc.get_fresh = lambda ex, mt, sym: svc._quotes.get((ex, mt, sym))  # type: ignore[method-assign]

    store = SnapshotStore()
    store.set_all_markets([bn_old, hl_fresh])
    state = SimpleNamespace(snapshot_store=store, astro_card_live_bbo=svc)
    lookup = build_market_lookup_from_state(state, RiskSettings(stale_after_seconds=30), now=now, stale_after=30.0)

    card = project_web_astro_card(_pair(), lookup, now=now, stale_after=30.0)
    # 实时叠加报价 1411(ask) -> 1500(bid) 生效，不闪白（使用中点价差公式）
    expected_open = (1500.0 - 1411.0) / ((1500.0 + 1411.0) / 2.0) * 100.0
    assert card.open_spread_now == pytest.approx(expected_open, abs=0.01)
    assert card.close_spread_now is not None
    assert card.net_funding_hourly_pct is not None
    assert card.raw_symbol_a == "OPENAIUSDT"
    assert card.metric_error == ""
    # 严格风控：底表年龄 45s 保持不变，stale=True，Safe Close 必须硬拒
    assert card.snapshot_age_s == pytest.approx(45.0)
    assert card.stale is True
    assert card.snapshot_age_s > SAFE_CLOSE_SNAPSHOT_MAX_AGE_SECONDS

    # 若 Layer 2 返回超 stale_after 的陈旧报价，overlay 绝不覆盖
    svc._quotes[("binance", "future", "OPENAIUSDT")] = LiveBboQuote(
        bid=1420.0,
        ask=1421.0,
        bid_size=8.0,
        ask_size=9.0,
        upstream_timestamp=now - timedelta(seconds=40),
        fetched_at=now - timedelta(seconds=40),
        received_mono=50.0,
    )
    assert apply_live_bbo_overlay(bn_old, app_state=state, now=now, stale_after=30.0) is bn_old


def test_grace_window_30s_to_180s_keeps_display_and_raw_symbol_then_blanks_after_180s():
    now = datetime(2026, 12, 29, 1, 0, 0, tzinfo=UTC)
    hl_fresh = _snap(exchange="hyperliquid", symbol="OPENAIUSDT", base="OPENAI", raw_symbol="io:OAI", bid=1500.0, ask=1501.0, funding_rate_pct=0.02, interval_h=1, ts=now - timedelta(seconds=2), dex="io")

    # 1) 45s 无实时 BBO：展示宽限窗仍输出价差与资费，raw_symbol_a 保活不踢出盯盘，stale=True
    store_45 = SnapshotStore()
    store_45.set_all_markets([
        _snap(exchange="binance", bid=1400.0, ask=1401.0, funding_rate_pct=0.01, interval_h=8, ts=now - timedelta(seconds=45)),
        hl_fresh,
    ])
    lookup_45 = build_market_lookup_from_state(SimpleNamespace(snapshot_store=store_45), RiskSettings(stale_after_seconds=30), now=now, stale_after=30.0)
    card_45 = project_web_astro_card(_pair(), lookup_45, now=now, stale_after=30.0)
    assert card_45.open_spread_now is not None
    assert card_45.close_spread_now is not None
    assert card_45.net_funding_hourly_pct is not None
    assert card_45.raw_symbol_a == "OPENAIUSDT"
    assert card_45.stale is True
    assert card_45.snapshot_age_s == pytest.approx(45.0)
    _, cex_targets = extract_live_bbo_targets([card_45])
    assert ("binance", "future", "OPENAIUSDT") in cex_targets

    # 2) >180s（185s）：彻底退回 --，避免展示远古死价格，但 raw_symbol_a 仍回退 fb_a 维持盯盘恢复机会
    store_185 = SnapshotStore()
    store_185.set_all_markets([
        _snap(exchange="binance", bid=1400.0, ask=1401.0, funding_rate_pct=0.01, interval_h=8, ts=now - timedelta(seconds=185)),
        hl_fresh,
    ])
    lookup_185 = build_market_lookup_from_state(SimpleNamespace(snapshot_store=store_185), RiskSettings(stale_after_seconds=30), now=now, stale_after=30.0)
    card_185 = project_web_astro_card(_pair(), lookup_185, now=now, stale_after=30.0)
    assert card_185.open_spread_now is None
    assert card_185.close_spread_now is None
    assert card_185.net_funding_hourly_pct is None
    assert card_185.raw_symbol_a == "OPENAIUSDT"
    assert card_185.stale is True
    assert "未找到" in card_185.metric_error

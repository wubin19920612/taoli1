"""WP-B2 / WP-B3 专项测试：/api/mobile/astro-cards 内联分桶预序列化、/api/mobile/summary 短缓存、MappingProxyType 防呆、双 bump 与 BBO/切频保活。"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace as dc_replace
from datetime import UTC, datetime
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
import pytest
from auth_helpers import TEST_TOTP_SECRET
from test_mobile_api import mobile_app  # noqa: F401 - 复用生产鉴权 app fixture

from app.core.config import Settings
from app.core.totp import totp_at
from app.models.market import MarketSnapshot
from app.models.settings import RiskSettings
from app.runtime import cache_census, cache_epochs
from app.services import mobile_summary as mobile_summary_svc
from app.services.astro_client import AstroSdkClient, AstroSdkConfig, _freeze_pair_value
from app.services.snapshot_store import SnapshotStore
from app.services.web_astro_cards import WebAstroCardService


async def _login(client, scope: str = "mobile_readonly", counter: int | None = None):
    c = int(time.time() // 30) if counter is None else counter
    resp = await client.post(
        "/api/auth/login",
        json={"password": "fixture", "code": totp_at(TEST_TOTP_SECRET, c), "scope": scope},
    )
    assert resp.status_code == 200, resp.text


def _sample_pairs() -> list[dict]:
    return [
        {
            "id": "card-1",
            "name": "BTC",
            "type": "FF",
            "buyEx": "binance",
            "sellEx": "bybit",
            "status": True,
            "disableOpen": False,
            "disableClose": False,
            "openPosition": "0.002",
            "closePosition": "-0.001",
            "aExPosition": "0.1",
            "bExPosition": "0.1",
            "avgOpenAExPrice": "50000",
            "avgOpenBExPrice": "50100",
            "maxTradeUSDT": "1000",
            "leverage": 3,
            "stepOpen": [{"position": "0.002", "limit": 500}],
        },
        {
            "id": "card-bad",
            "name": 12345,  # 畸形字段，测试隔离
            "type": "FF",
            "buyEx": "binance",
            "sellEx": "bybit",
            "status": False,
            "disableOpen": True,
            "aExPosition": "0",
            "bExPosition": "0",
        },
    ]


def _sample_markets() -> list[MarketSnapshot]:
    now = datetime.now(UTC)
    return [
        MarketSnapshot(
            symbol="BTCUSDT",
            base="BTC",
            raw_symbol="BTCUSDT",
            market_type="future",
            exchange="binance",
            bid=50000.0,
            ask=50002.0,
            timestamp=now,
        ),
        MarketSnapshot(
            symbol="BTCUSDT",
            base="BTC",
            raw_symbol="BTCUSDT",
            market_type="future",
            exchange="bybit",
            bid=50080.0,
            ask=50082.0,
            timestamp=now,
        ),
    ]


async def _init_web_astro_service(app, raw_pairs: list[dict]) -> WebAstroCardService:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.executescript(
        """
        CREATE TABLE web_astro_control_switch (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            enabled INTEGER NOT NULL DEFAULT 0,
            changed_at REAL NOT NULL DEFAULT 0,
            changed_by TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE astro_card_ops (
            id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE NOT NULL,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL,
            source TEXT NOT NULL,
            session_hash_prefix TEXT NOT NULL,
            client_ip TEXT NOT NULL,
            browser_label TEXT NOT NULL,
            card_id TEXT NOT NULL,
            card_name TEXT NOT NULL,
            pair_type TEXT NOT NULL,
            kind TEXT NOT NULL,
            risk_level TEXT NOT NULL,
            risk_flag_codes TEXT NOT NULL,
            holding_at_write INTEGER NOT NULL,
            diff_json TEXT NOT NULL,
            diff_hash TEXT NOT NULL DEFAULT '',
            before_fp TEXT NOT NULL,
            after_fp TEXT NOT NULL,
            status TEXT NOT NULL,
            error_code TEXT NOT NULL,
            message TEXT NOT NULL
        );
        """
    )

    class _FakeSettingsRepo:
        risk_epoch = 1

        async def get_risk_settings(self) -> RiskSettings:
            return RiskSettings()

    client = AstroSdkClient(AstroSdkConfig("https://astro.example", "admin", "test-key"))
    client.list_pairs = AsyncMock(return_value=raw_pairs)
    store = SnapshotStore()
    store.set_all_markets(_sample_markets())
    app.state.snapshot_store = store
    app.state.astro_client = client
    app.state.settings_repo = _FakeSettingsRepo()
    app.state.settings = dc_replace(
        app.state.settings,
        web_astro_card_control_enabled=True,
        astro_dry_run_only=False,
    )
    svc = WebAstroCardService(db, app.state)
    await svc.initialize()
    app.state.web_astro_card_service = svc
    return svc


@pytest.mark.asyncio
async def test_mobile_astro_cards_inline_bucket_golden_etag_keepalive_and_auth(mobile_app, monkeypatch):
    app, client = mobile_app
    raw_pairs = [_sample_pairs()[0]]
    svc = await _init_web_astro_service(app, raw_pairs)
    try:
        bbo_calls = 0
        pin_calls = 0
        orig_bbo = svc._touch_live_bbo_sources
        orig_pin = svc._pin_interval_transition_targets

        def spy_bbo(*args, **kwargs):
            nonlocal bbo_calls
            bbo_calls += 1
            return orig_bbo(*args, **kwargs)

        def spy_pin(*args, **kwargs):
            nonlocal pin_calls
            pin_calls += 1
            return orig_pin(*args, **kwargs)

        monkeypatch.setattr(svc, "_touch_live_bbo_sources", spy_bbo)
        monkeypatch.setattr(svc, "_pin_interval_transition_targets", spy_pin)
        monkeypatch.setenv("TAOLI_PERF_ASTRO_CARDS_TTL_MS", "5000")
        monkeypatch.setenv("TAOLI_PERF_HTTP_ETAG", "1")

        # 未鉴权带 If-None-Match 必返 401
        unauth = await client.get("/api/mobile/astro-cards", headers={"If-None-Match": 'W/"deadbeef"'})
        assert unauth.status_code == 401

        await _login(client)

        # 开关 0（旧路径）金样基准
        monkeypatch.setenv("TAOLI_PERF_MOBILE_ASTRO_CARDS_SERIALIZED", "0")
        r_legacy = await client.get("/api/mobile/astro-cards")
        assert r_legacy.status_code == 200
        legacy_json = r_legacy.json()
        assert "etag" not in {k.lower() for k in r_legacy.headers}
        assert bbo_calls == 1 and pin_calls == 1

        # 开关 1（内联桶预序列化）命中 Web/with_versions 刚写入的同桶并原位补填 mobile_raw_json_bytes
        monkeypatch.setenv("TAOLI_PERF_MOBILE_ASTRO_CARDS_SERIALIZED", "1")
        r_fast = await client.get("/api/mobile/astro-cards")
        assert r_fast.status_code == 200
        assert r_fast.json() == legacy_json
        etag = r_fast.headers.get("etag")
        assert etag and etag.startswith('W/"')
        assert bbo_calls == 2 and pin_calls == 2  # 单次保活，零重复
        (bucket,) = svc._list_cache.values()
        assert bucket.mobile_raw_json_bytes is not None
        assert bucket.mobile_etag == etag

        # 同桶带 If-None-Match 返 304 且仍执行单次 BBO/切频保活
        r_304 = await client.get("/api/mobile/astro-cards", headers={"If-None-Match": etag})
        assert r_304.status_code == 304
        assert bbo_calls == 3 and pin_calls == 3

        # 未鉴权带有效 ETag 必返 401（鉴权永远早于 304）
        await client.post("/api/auth/logout")
        unauth_valid_etag = await client.get("/api/mobile/astro-cards", headers={"If-None-Match": etag})
        assert unauth_valid_etag.status_code == 401

        # _clear_list_cache() 并发竞态不得复活旧桶
        await _login(client, counter=int(time.time() // 30) + 1)
        svc._clear_list_cache()
        assert len(svc._list_cache) == 0
        await svc.list_cards()
        key, seeded_bucket = next(iter(svc._list_cache.items()))
        assert seeded_bucket.mobile_raw_json_bytes is None
        orig_serialize = __import__(
            "app.services.web_astro_cards", fromlist=["_serialize_mobile_cards_payload"]
        )._serialize_mobile_cards_payload

        def racing_serialize(*args, **kwargs):
            out = orig_serialize(*args, **kwargs)
            svc._clear_list_cache()
            return out

        monkeypatch.setattr("app.services.web_astro_cards._serialize_mobile_cards_payload", racing_serialize)
        r_race = await client.get("/api/mobile/astro-cards")
        assert r_race.status_code == 200
        assert key not in svc._list_cache
        assert len(svc._list_cache) == 0

        # 写后（switch 变动）立即 GET 零旧值
        monkeypatch.setattr("app.services.web_astro_cards._serialize_mobile_cards_payload", orig_serialize)
        r_before = await client.get("/api/mobile/astro-cards")
        assert r_before.json()["switch"]["runtime_enabled"] is False
        await svc.set_runtime_switch(
            True,
            source="web",
            session_hash="sess",
            client_ip="127.0.0.1",
            browser_label="Test",
            confirm=True,
        )
        r_after = await client.get("/api/mobile/astro-cards")
        assert r_after.status_code == 200
        assert r_after.json()["switch"]["runtime_enabled"] is True
    finally:
        await svc.db.close()


@pytest.mark.asyncio
async def test_mobile_summary_readonly_mapping_cache_pins_epoch_keepalive_and_history_compat(
    mobile_app, monkeypatch
):
    app, client = mobile_app
    raw_pairs = _sample_pairs()
    frozen_pairs = tuple(_freeze_pair_value(p) for p in raw_pairs)
    assert isinstance(frozen_pairs[0], MappingProxyType)

    store = SnapshotStore()
    store.set_all_markets(_sample_markets())
    app.state.snapshot_store = store

    astro_client = AstroSdkClient(AstroSdkConfig("https://astro.example", "admin", "test-key"))
    astro_client.list_pairs = AsyncMock(return_value=raw_pairs)
    app.state.astro_client = astro_client

    # 未鉴权带 If-None-Match 必返 401
    assert (await client.get("/api/mobile/summary", headers={"If-None-Match": 'W/"1234"'})).status_code == 401

    await _login(client)
    monkeypatch.setenv("TAOLI_PERF_MOBILE_SUMMARY_TTL_MS", "1000")
    monkeypatch.setenv("TAOLI_PERF_HTTP_ETAG", "1")

    touch_calls = 0
    orig_touch = mobile_summary_svc._touch_mobile_holding_bbo_sources

    def spy_touch(app_state, cards):
        nonlocal touch_calls
        touch_calls += 1
        return orig_touch(app_state, cards)

    monkeypatch.setattr(mobile_summary_svc, "_touch_mobile_holding_bbo_sources", spy_touch)

    # 1. TTL=0 金样基准 vs TTL=1000 缓存路径等价（含 MappingProxyType 与畸形卡隔离）
    monkeypatch.setenv("TAOLI_PERF_MOBILE_SUMMARY_TTL_MS", "0")
    r_uncached = await client.get("/api/mobile/summary")
    assert r_uncached.status_code == 200
    body_uncached = r_uncached.json()
    assert len(body_uncached["cards"]) == 2
    by_id = {c["id"]: c for c in body_uncached["cards"]}
    assert by_id["card-1"]["holding"] is True
    assert by_id["card-1"]["has_step_open"] is True
    assert by_id["card-bad"]["metric_error"] == "卡片数据格式异常"
    assert touch_calls == 1

    def _strip_volatile(cards: list[dict]) -> list[dict]:
        return [{k: v for k, v in c.items() if k != "quote_age_s"} for c in cards]

    monkeypatch.setenv("TAOLI_PERF_MOBILE_SUMMARY_TTL_MS", "1000")
    r1 = await client.get("/api/mobile/summary")
    assert r1.status_code == 200
    etag = r1.headers.get("etag")
    assert etag and etag.startswith('W/"')
    assert _strip_volatile(r1.json()["cards"]) == _strip_volatile(body_uncached["cards"])
    assert touch_calls == 2

    # 2. 缓存命中返回 200/304 均必调用 _touch_mobile_holding_bbo_sources 且不重算 summary()
    summary_spy = AsyncMock(wraps=mobile_summary_svc.summary)
    monkeypatch.setattr(mobile_summary_svc, "summary", summary_spy)

    r_hit = await client.get("/api/mobile/summary")
    assert r_hit.status_code == 200
    assert r_hit.headers.get("etag") == etag
    assert summary_spy.await_count == 0
    assert touch_calls == 3

    r_304 = await client.get("/api/mobile/summary", headers={"If-None-Match": etag})
    assert r_304.status_code == 304
    assert summary_spy.await_count == 0
    assert touch_calls == 4

    # 3. pin/unpin 触发 mobile_pins_epoch 双 bump，下次 GET 零脏读
    ep_before = cache_epochs.current_mobile_pins_epoch()
    r_pin = await client.post("/api/mobile/pins", json={"card_id": "card-1", "pinned": True})
    assert r_pin.status_code == 200
    assert cache_epochs.current_mobile_pins_epoch() == ep_before + 2
    r_after_pin = await client.get("/api/mobile/summary")
    assert r_after_pin.status_code == 200
    assert summary_spy.await_count == 1
    pinned_card = next(c for c in r_after_pin.json()["cards"] if c["id"] == "card-1")
    assert pinned_card["pinned_at"] is not None

    ep_before_unpin = cache_epochs.current_mobile_pins_epoch()
    r_unpin = await client.post("/api/mobile/pins", json={"card_id": "card-1", "pinned": False})
    assert r_unpin.status_code == 200
    assert cache_epochs.current_mobile_pins_epoch() == ep_before_unpin + 2
    r_after_unpin = await client.get("/api/mobile/summary")
    unpinned_card = next(c for c in r_after_unpin.json()["cards"] if c["id"] == "card-1")
    assert unpinned_card["pinned_at"] is None

    # 4. 历史曲线接口不受 list_astro_pairs_readonly 影响（list_astro_pairs 仍返回 dict，返 200）
    fake_history = SimpleNamespace(points=[])
    fake_query_svc = SimpleNamespace(
        query=AsyncMock(return_value=fake_history),
        aclose=AsyncMock(return_value=None),
    )
    app.state.pair_spread_query_service_factory = lambda: fake_query_svc
    assert (await client.get("/api/mobile/cards/by-id/card-1/history")).status_code == 200
    assert (await client.get("/api/mobile/cards/BTC/history")).status_code == 200

    # 5. cache_census 登记检查
    assert "mobile_summary_cache._cache" in cache_census.SERVICE_PATHS
    targets = {t.name for t in cache_census.build_census_targets(app.state)}
    assert "mobile_summary_cache._cache" in targets


def test_mobile_summary_mapping_proxy_mutation_guard():
    frozen = _freeze_pair_value(_sample_pairs()[0])
    assert isinstance(frozen, MappingProxyType)
    with pytest.raises(TypeError):
        frozen["name"] = "MUTATED"  # type: ignore[index]

"""P1 性能优化专项测试：nginx gzip 正则边界、只读缓存视图、list_cards DB 短缓存、LRU 设置缓存与大 JSON 线程卸载。"""
from __future__ import annotations

import asyncio
from pathlib import Path
import re
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest

from app.core.config import Settings
from app.models.settings import RiskSettings
from app.runtime import cache_census
from app.services.astro_card_core import check_delete_eligibility
from app.services.astro_card_live_bbo import (
    AstroCardLiveBboService,
    JSON_OFFLOAD_MIN_BYTES,
    _ExchangeFetchError,
)
from app.services.astro_card_projection import _funding_arb_settings_for_leverage
from app.services.astro_client import AstroSdkClient, AstroSdkConfig
from app.services.astro_thresholds import canonical_pair_lock_key
from app.services.web_astro_cards import WebAstroCardService

ROOT = Path(__file__).resolve().parents[2]


def test_nginx_gzip_whitelist_includes_only_astro_cards_list_endpoint():
    conf = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    match = re.search(r"location\s+~\s+(\^/api/\([^)]+\)\$|\^/api/.+?\$)\s*\{", conf)
    assert match is not None
    pattern = re.compile(match.group(1))

    # 正向：允许 /api/astro/cards、/api/astro/drafts、/api/mobile/{astro-cards,astro-cards/journal,summary,opportunities}、/api/triage/{signals,snapshots}、/api/mobile/triage/{signals,snapshots}、/api/trade-status/{symbol} 列表/只读端点与既有行情端点
    assert pattern.fullmatch("/api/astro/cards")
    assert pattern.fullmatch("/api/astro/drafts")
    assert pattern.fullmatch("/api/mobile/astro-cards")
    assert pattern.fullmatch("/api/mobile/astro-cards/journal")
    assert pattern.fullmatch("/api/mobile/summary")
    assert pattern.fullmatch("/api/mobile/opportunities")
    assert pattern.fullmatch("/api/triage/signals")
    assert pattern.fullmatch("/api/mobile/triage/signals")
    assert pattern.fullmatch("/api/mobile/triage/drafts")
    assert pattern.fullmatch("/api/triage/snapshots")
    assert pattern.fullmatch("/api/mobile/triage/snapshots")
    assert pattern.fullmatch("/api/triage/ambush")
    assert pattern.fullmatch("/api/mobile/triage/ambush")
    assert pattern.fullmatch("/api/trade-status/OPENAIUSDT")
    assert pattern.fullmatch("/api/trade-status/BTCUSDT")
    assert pattern.fullmatch("/api/opportunities")
    assert pattern.fullmatch("/api/markets")
    assert pattern.fullmatch("/api/health")

    # 负向：严禁匹配任何控制、子路径、写接口或单卡/单草案详情端点
    for forbidden in (
        "/api/astro/cards/",
        "/api/astro/cards/switch",
        "/api/astro/cards/preferences",
        "/api/astro/cards/ops",
        "/api/astro/cards/card-1",
        "/api/astro/cards/card-1/preview",
        "/api/astro/cards/card-1/commit",
        "/api/astro/cards/ops/op-1/reconcile",
        "/api/astro/drafts/",
        "/api/astro/drafts/draft-1",
        "/api/astro/drafts/clear-finished",
        "/api/mobile/login",
        "/api/mobile/session",
        "/api/mobile/ops/device",
        "/api/mobile/ops/unlock",
        "/api/mobile/ops/lock",
        "/api/mobile/cards/control",
        "/api/mobile/cards/params",
        "/api/mobile/cards/by-id/card-1/history",
        "/api/mobile/pins",
        "/api/mobile/pins/",
        "/api/mobile/astro/drafts",
        "/api/mobile/astro/drafts/preview",
        "/api/mobile/astro/drafts/draft-1/confirm",
        "/api/mobile/astro-cards/",
        "/api/mobile/astro-cards/card-1",
        "/api/mobile/astro-cards/card-1/guardian",
        "/api/mobile/astro-cards/journal/",
        "/api/mobile/summary/",
        "/api/mobile/opportunities/",
        "/api/triage/mute",
        "/api/triage/mutes",
        "/api/triage/mutes/remove",
        "/api/triage/signals/",
        "/api/triage/signals/sig-1",
        "/api/triage/snapshots/",
        "/api/triage/snapshots/123",
        "/api/triage/ambush/",
        "/api/triage/ambush/draft",
        "/api/triage/ambush/123",
        "/api/triage/pinned-routes",
        "/api/mobile/triage/mute",
        "/api/mobile/triage/signals/",
        "/api/mobile/triage/signals/sig-1",
        "/api/mobile/triage/drafts/",
        "/api/mobile/triage/drafts/draft-1",
        "/api/mobile/triage/drafts/preview",
        "/api/mobile/triage/drafts/draft-1/confirm",
        "/api/mobile/triage/snapshots/",
        "/api/mobile/triage/snapshots/123",
        "/api/mobile/triage/ambush/",
        "/api/mobile/triage/ambush/draft",
        "/api/mobile/triage/ambush/123",
        "/api/trade-status/",
        "/api/trade-status/watches",
        "/api/trade-status/watches/list",
        "/api/trade-status/watches/w-1",
    ):
        assert pattern.fullmatch(forbidden) is None, f"意外匹配控制路径: {forbidden}"

    # 仅 GET/HEAD 允许压缩；写方法（如 POST /api/astro/drafts）必须分流至 @api_no_gzip
    block_match = re.search(
        r"location\s+~\s+\^/api/.+?\$\s*\{(.*?)\n  \}",
        conf,
        re.DOTALL,
    )
    assert block_match is not None
    assert "if ($request_method !~ ^(GET|HEAD)$)" in block_match.group(1)
    assert "error_page 418 = @api_no_gzip;" in block_match.group(1)
    no_gzip_match = re.search(r"location\s+@api_no_gzip\s*\{(.*?)\n  \}", conf, re.DOTALL)
    assert no_gzip_match is not None
    assert "gzip off;" in no_gzip_match.group(1)
    assert "gzip on;" not in no_gzip_match.group(1)


@pytest.mark.asyncio
async def test_astro_client_readonly_cache_zero_copy_immutable_and_write_detach_safe(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.services.astro_client.monotonic", lambda: clock[0])

    client = AstroSdkClient(AstroSdkConfig("https://astro.example", "admin", "test-key"))
    pair_payload = {
        "id": "c-1",
        "name": "BTC",
        "type": "FF",
        "buyEx": "binance",
        "sellEx": "bybit",
        "status": False,
        "disableOpen": True,
        "aExPosition": "0",
        "bExPosition": "0",
        "openOrders": {},
        "nested": {"list": [1, 2]},
    }
    client.list_pairs = AsyncMock(return_value=[pair_payload])
    client._post = AsyncMock(return_value={"code": 0})

    # 1. 缓存命中返回 O(1) 同一不可变对象引用，且递归冻结防误改
    view1 = await client.list_pairs_cached_readonly()
    clock[0] += 5.0
    view2 = await client.list_pairs_cached_readonly()
    assert view1 is view2
    assert isinstance(view1, tuple)
    assert isinstance(view1[0], MappingProxyType)
    assert isinstance(view1[0]["openOrders"], MappingProxyType)
    assert isinstance(view1[0]["nested"]["list"], tuple)
    with pytest.raises(TypeError):
        view1[0]["name"] = "MUTATED"  # type: ignore[index]

    # 2. 冻结后的空字典 openOrders 不得误杀删卡资格，canonical_pair_lock_key 兼容 MappingProxyType
    eligible, code, _ = check_delete_eligibility(view1[0])  # type: ignore[arg-type]
    assert eligible is True, f"冻结空字典误杀删卡资格: {code}"
    assert canonical_pair_lock_key(view1[0]) == "BTC"

    # 3. 并发 _mutate_pair 分离慢读时，list_pairs_cached_readonly 绝不返回 None 且不回填脏缓存
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def slow_upstream():
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
            return [{"id": "old", "name": "OLD"}]
        return [{"id": "new", "name": "NEW"}]

    client._pairs_cache = None
    client._pairs_readonly_cache = None
    client.list_pairs = AsyncMock(side_effect=slow_upstream)

    old_reader = asyncio.create_task(client.list_pairs_cached_readonly())
    await asyncio.wait_for(entered.wait(), 1.0)
    await client.update_pair({"id": "new", "name": "NEW"})

    fresh_view = await asyncio.wait_for(client.list_pairs_cached_readonly(), 1.0)
    assert fresh_view is not None and fresh_view[0]["name"] == "NEW"

    release.set()
    old_view = await old_reader
    assert old_view is not None and old_view[0]["name"] == "OLD"
    # 旧读不得覆写新缓存
    after_view = await client.list_pairs_cached_readonly()
    assert after_view[0]["name"] == "NEW"


@pytest.mark.asyncio
async def test_web_astro_list_cards_short_cache_invalidation_and_race_guard():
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

    risk_calls = 0

    class FakeSettingsRepo:
        async def get_risk_settings(self) -> RiskSettings:
            nonlocal risk_calls
            risk_calls += 1
            return RiskSettings()

    client = AstroSdkClient(AstroSdkConfig("https://astro.example", "admin", "test-key"))
    client.list_pairs = AsyncMock(
        return_value=[
            {
                "id": "c-1",
                "name": "BTC",
                "type": "FF",
                "buyEx": "binance",
                "sellEx": "bybit",
                "status": False,
                "disableOpen": True,
                "aExPosition": "0",
                "bExPosition": "0",
            }
        ]
    )

    state = SimpleNamespace(
        settings=Settings(
            web_astro_card_control_enabled=True,
            astro_dry_run_only=False,
        ),
        astro_client=client,
        settings_repo=FakeSettingsRepo(),
        snapshot_store=None,
    )
    svc = WebAstroCardService(db, state)
    await svc.initialize()

    try:
        # 1. 连续 2 次 list_cards() 命中 5s 短缓存，risk_settings 只查 1 次
        res1 = await svc.list_cards()
        res2 = await svc.list_cards()
        assert res1.total_count == 1
        assert res2.total_count == 1
        assert risk_calls == 1

        # 2. invalidate_risk_settings_cache() 后立刻重查
        svc.invalidate_risk_settings_cache()
        await svc.list_cards()
        assert risk_calls == 2

        # 3. 写开关立即失效 _switch_pref_cache，list_cards 立刻看到新值
        await svc.set_runtime_switch(
            True,
            source="web",
            session_hash="sess1234",
            client_ip="127.0.0.1",
            browser_label="Chrome",
            confirm=True,
        )
        res_on = await svc.list_cards()
        assert res_on.switch.runtime_enabled is True

        # 4. 慢读与急停写入的代次竞态防护：模拟读库前 seq 落后，完成后不得回填脏缓存
        svc._switch_pref_cache = None
        orig_execute = db.execute

        def racing_execute(sql: str, *args, **kwargs):
            if "FROM web_astro_control_switch" in sql:
                # 模拟并发急停递增代次
                svc._switch_cache_seq += 1
            return orig_execute(sql, *args, **kwargs)

        svc.db = SimpleNamespace(execute=racing_execute, commit=db.commit)  # type: ignore[assignment]
        await svc._read_switch_and_preferences(use_cache=True)
        assert svc._switch_pref_cache is None, "并发写递增代次后慢读绝不可回填脏缓存"
        svc.db = db

        # 5. 默认 switch_status()（写路径门禁）绝不读缓存：直接改库立即反映
        await svc._read_switch_and_preferences(use_cache=True)
        assert svc._switch_pref_cache is not None
        await db.execute("UPDATE web_astro_control_switch SET enabled=0 WHERE singleton=1")
        await db.commit()
        direct_sw = await svc.switch_status()
        assert direct_sw.runtime_enabled is False
    finally:
        await db.close()


def test_funding_arb_settings_lru_cache_and_guard():
    _funding_arb_settings_for_leverage.cache_clear()
    s3_a = _funding_arb_settings_for_leverage(3)
    s3_b = _funding_arb_settings_for_leverage(3)
    assert s3_a is s3_b
    assert s3_a.leverage == 3

    # 非法杠杆与布尔值安全归一化为 1，不抛 ValidationError
    assert _funding_arb_settings_for_leverage(0).leverage == 1
    assert _funding_arb_settings_for_leverage(-5).leverage == 1
    assert _funding_arb_settings_for_leverage(True).leverage == 1  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_live_bbo_get_json_offloads_large_payload_and_breaks_error_cause(monkeypatch):
    large_body = ('[{"symbol":"BTCUSDT","bidPrice":"1","askPrice":"2"}' + ' ' * JSON_OFFLOAD_MIN_BYTES + ']').encode("utf-8")
    small_body = b'{"symbol":"BTCUSDT","bidPrice":"1","askPrice":"2"}'
    bad_large_body = (b"{" + b"x" * JSON_OFFLOAD_MIN_BYTES)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/large":
            return httpx.Response(200, content=large_body)
        if request.url.path == "/small":
            return httpx.Response(200, content=small_body)
        return httpx.Response(200, content=bad_large_body)

    to_thread_calls = 0
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        nonlocal to_thread_calls
        to_thread_calls += 1
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("app.services.astro_card_live_bbo.asyncio.to_thread", spy_to_thread)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = AstroCardLiveBboService(client=client)
        small = await svc._get_json("https://example.test/small")
        assert small["symbol"] == "BTCUSDT"
        assert to_thread_calls == 0

        large = await svc._get_json("https://example.test/large")
        assert isinstance(large, list) and large[0]["symbol"] == "BTCUSDT"
        assert to_thread_calls == 1

        with pytest.raises(_ExchangeFetchError) as exc_info:
            await svc._get_json("https://example.test/bad")
        assert exc_info.value.__cause__ is None


def test_cache_census_includes_new_astro_perf_caches():
    assert "astro_client._pairs_readonly_cache" in cache_census.SERVICE_PATHS
    targets = cache_census.build_census_targets(SimpleNamespace())
    names = {t.name for t in targets}
    assert "astro_client._pairs_readonly_cache" in names
    assert "astro_card_projection._funding_arb_settings_for_leverage" in names

"""#T067 (90d / 瘦身参数 / 云端对比组) + #T070 (SWR / 持仓剪枝 / 列表瘦身) 专项回归测试。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api.routes_pair_spread import router as pair_spread_router
from app.core.config import Settings
from app.models.market import MarketType
from app.models.pair_spread import (
    MAX_PAIR_SPREAD_COMPARE_GROUPS,
    PairSpreadCompareGroup,
    PairSpreadCompareItem,
    PairSpreadCurrentLeg,
    PairSpreadKlinePoint,
    PairSpreadLegQuery,
    PairSpreadPriceField,
)
from app.models.settings import RiskSettings
from app.services.astro_client import AstroSdkClient, AstroSdkConfig
from app.services.pair_spread_compare_groups import PairSpreadCompareGroupRepository
from app.services.pair_spread_query import PairSpreadQueryService, _query_window_hours
from app.services.web_astro_cards import WebAstroCardService

ROOT = Path(__file__).resolve().parents[2]


def _make_sample_group(gid: str, name: str, count: int = 2, minutes_offset: int = 0) -> PairSpreadCompareGroup:
    items = [
        PairSpreadCompareItem(
            id=f"item-{i}",
            leg1=PairSpreadLegQuery(exchange="gate", symbol="OPENAIUSDT", market_type=MarketType.FUTURE),
            leg2=PairSpreadLegQuery(
                exchange="hyperliquid",
                symbol="OAIUSDT",
                market_type=MarketType.FUTURE,
                dex="io" if i % 2 == 0 else "xyz",
            ),
        )
        for i in range(count)
    ]
    return PairSpreadCompareGroup(
        id=gid,
        name=name,
        items=items,
        hours=2160,
        intervalSeconds=14_400,
        layout="overlay",
        scale="abs",
        showDiffAB=True,
        savedAt=datetime(2026, 12, 29, 12, 0, tzinfo=UTC) + timedelta(minutes=minutes_offset),
    )


def test_query_window_hours_includes_90d_ladder():
    assert _query_window_hours(2160)[:3] == [2160, 720, 168]
    assert _query_window_hours(720)[:2] == [720, 168]


def test_nginx_gzip_whitelist_excludes_compare_groups():
    conf = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    match = re.search(r"location\s+~\s+(\^/api/\([^)]+\)\$|\^/api/.+?\$)\s*\{", conf)
    assert match is not None
    pattern = re.compile(match.group(1))
    assert pattern.fullmatch("/api/pair-spread/query")
    assert pattern.fullmatch("/api/pair-spread/compare-groups") is None
    assert pattern.fullmatch("/api/pair-spread/compare-groups/cmp-1") is None


@pytest.mark.asyncio
async def test_pair_spread_query_slim_flags_keep_current_funding_summary():
    svc = PairSpreadQueryService()
    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    k1 = [
        PairSpreadKlinePoint(bucket_at=now - timedelta(hours=2), close=100.0, volume_usdt=1000.0),
        PairSpreadKlinePoint(bucket_at=now - timedelta(hours=1), close=101.0, volume_usdt=1200.0),
    ]
    k2 = [
        PairSpreadKlinePoint(bucket_at=now - timedelta(hours=2), close=102.0, volume_usdt=2000.0),
        PairSpreadKlinePoint(bucket_at=now - timedelta(hours=1), close=104.0, volume_usdt=2200.0),
    ]
    cur1 = PairSpreadCurrentLeg(
        exchange="gate", symbol="OPENAIUSDT", raw_symbol="OPENAI_USDT",
        price=101.0, price_field=PairSpreadPriceField.MID_PRICE,
        funding_rate_pct=0.04, funding_interval_hours=4, timestamp=now,
    )
    cur2 = PairSpreadCurrentLeg(
        exchange="hyperliquid", symbol="OAIUSDT", dex="io", raw_symbol="io:OAI",
        price=104.0, price_field=PairSpreadPriceField.MID_PRICE,
        funding_rate_pct=0.02, funding_interval_hours=1, timestamp=now,
    )
    svc._fetch_klines_with_warning = AsyncMock(side_effect=[k1, k2])  # type: ignore[method-assign]
    svc._fetch_current_with_warning = AsyncMock(side_effect=[cur1, cur2])  # type: ignore[method-assign]
    funding_mock = AsyncMock(return_value=[])
    svc._fetch_funding_with_warning = funding_mock  # type: ignore[method-assign]

    leg1 = PairSpreadLegQuery(exchange="gate", symbol="OPENAIUSDT", market_type=MarketType.FUTURE)
    leg2 = PairSpreadLegQuery(exchange="hyperliquid", symbol="OAIUSDT", dex="io", market_type=MarketType.FUTURE)

    try:
        res = await svc.query(
            leg1, leg2, hours=2160, interval_seconds=14_400,
            include_open_interest=False, include_funding=False, include_hourly_volume=False,
            now=now,
        )
        assert funding_mock.await_count == 0
        assert res.funding_history == []
        assert res.funding_anchors == []
        assert res.realtime_funding == []
        assert res.hourly_volume == []
        assert res.open_interest == []
        assert len(res.points) == 2
        assert res.current is not None
        assert res.current.leg1.funding_rate_pct == 0.04
        assert res.current.leg2.funding_rate_pct == 0.02
    finally:
        await svc.aclose()


@pytest.mark.asyncio
async def test_compare_groups_repo_crud_prune_and_api_validation():
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    repo = PairSpreadCompareGroupRepository(db)
    app = FastAPI()
    app.state.pair_spread_compare_group_repo = repo
    app.include_router(pair_spread_router, prefix="/api")

    try:
        client = TestClient(app)
        # 损坏 JSON 安全兜底
        await db.execute("INSERT INTO app_settings (key, payload) VALUES (?, ?)", ("pair_spread_compare_groups_v1", "{bad"))
        await db.commit()
        assert client.get("/api/pair-spread/compare-groups").json() == []

        # 校验边界：1 条 / 7 条 / ID 不一致均 422
        bad_one = _make_sample_group("g1", "too few", count=2).model_dump(mode="json", by_alias=True)
        bad_one["items"] = bad_one["items"][:1]
        assert client.put("/api/pair-spread/compare-groups/g1", json=bad_one).status_code == 422
        bad_seven = _make_sample_group("g1", "too many", count=2).model_dump(mode="json", by_alias=True)
        bad_seven["items"] = bad_seven["items"] * 4
        assert client.put("/api/pair-spread/compare-groups/g1", json=bad_seven).status_code == 422
        mismatch = _make_sample_group("g-other", "mismatch", count=2).model_dump(mode="json", by_alias=True)
        assert client.put("/api/pair-spread/compare-groups/g-path", json=mismatch).status_code == 422

        # 超过 24 组自动裁剪保留最新 24 组
        for i in range(MAX_PAIR_SPREAD_COMPARE_GROUPS + 3):
            payload = _make_sample_group(f"g{i}", f"组{i}", count=2, minutes_offset=i).model_dump(mode="json", by_alias=True)
            assert client.put(f"/api/pair-spread/compare-groups/g{i}", json=payload).status_code == 200
        listed = client.get("/api/pair-spread/compare-groups").json()
        assert len(listed) == MAX_PAIR_SPREAD_COMPARE_GROUPS
        assert listed[0]["id"] == f"g{MAX_PAIR_SPREAD_COMPARE_GROUPS + 2}"

        # 删除生效
        assert client.delete("/api/pair-spread/compare-groups/g26").status_code == 200
        after_del = client.get("/api/pair-spread/compare-groups").json()
        assert all(g["id"] != "g26" for g in after_del)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_astro_client_swr_singleflight_error_swallow_and_write_invalidation(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.services.astro_client.monotonic", lambda: clock[0])

    client = AstroSdkClient(AstroSdkConfig("https://astro.example", "admin", "test-key"))
    gate = asyncio.Event()
    calls = 0

    async def upstream():
        nonlocal calls
        calls += 1
        if calls == 2:
            await gate.wait()
            return [{"id": "c2", "name": "V2"}]
        if calls == 3:
            raise RuntimeError("boom")
        return [{"id": f"c{calls}", "name": f"V{calls}"}]

    client.list_pairs = AsyncMock(side_effect=upstream)
    client._post = AsyncMock(return_value={"code": 0})

    # 1. 冷启动同步等待
    v1 = await client.list_pairs_cached_readonly(stale_while_revalidate_seconds=180.0)
    assert v1[0]["name"] == "V1" and calls == 1

    # 2. age < 10s 直接 O(1) 返回，零新请求
    clock[0] = 105.0
    v1_hit = await client.list_pairs_cached_readonly(stale_while_revalidate_seconds=180.0)
    assert v1_hit is v1 and calls == 1

    # 3. 10s <= age < 180s 立即返回旧快照，后台单飞触发 1 次刷新
    clock[0] = 125.0
    v_stale_1 = await client.list_pairs_cached_readonly(stale_while_revalidate_seconds=180.0)
    v_stale_2 = await client.list_pairs_cached_readonly(stale_while_revalidate_seconds=180.0)
    assert v_stale_1 is v1 and v_stale_2 is v1
    await asyncio.sleep(0)
    assert calls == 2

    # 后台完成后再读命中 V2
    gate.set()
    await asyncio.sleep(0.02)
    v2 = await client.list_pairs_cached_readonly(stale_while_revalidate_seconds=180.0)
    assert v2[0]["name"] == "V2"

    # 4. 后台刷新异常被吞并，不影响既有快照且无未检索异常
    clock[0] = 150.0
    v_err = await client.list_pairs_cached_readonly(stale_while_revalidate_seconds=180.0)
    assert v_err[0]["name"] == "V2"
    await asyncio.sleep(0.02)
    assert calls == 3

    # 5. age >= 180s 或 max_age_seconds=0.0 同步等待新快照
    clock[0] = 400.0
    v4 = await client.list_pairs_cached_readonly(stale_while_revalidate_seconds=180.0)
    assert v4[0]["name"] == "V4" and calls == 4
    v5 = await client.list_pairs_cached_readonly(max_age_seconds=0.0)
    assert v5[0]["name"] == "V5" and calls == 5

    # 6. _mutate_pair 后立即清缓存
    await client.update_pair({"id": "c5"})
    assert client._pairs_readonly_cache is None


@pytest.mark.asyncio
async def test_list_cards_holding_pruning_preserves_pins_and_strips_static_notes():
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
    pairs = []
    for i in range(220):
        holding = i in (3, 199)
        pairs.append({
            "id": f"c-{i}",
            "name": f"SYM{i}",
            "type": "FF",
            "buyEx": "binance",
            "sellEx": "bybit",
            "status": True,
            "disableOpen": False,
            "aExPosition": "10" if holding else "0",
            "bExPosition": "-10" if holding else "0",
        })

    client = AstroSdkClient(AstroSdkConfig("https://astro.example", "admin", "test-key"))
    client.list_pairs = AsyncMock(return_value=pairs)
    state = SimpleNamespace(
        settings=Settings(web_astro_card_control_enabled=True, astro_dry_run_only=False),
        astro_client=client,
        settings_repo=SimpleNamespace(get_risk_settings=AsyncMock(return_value=RiskSettings())),
        snapshot_store=None,
    )
    svc = WebAstroCardService(db, state)
    await svc.initialize()
    touch_calls: list[tuple[int, bool]] = []
    pin_calls: list[int] = []
    svc._touch_live_bbo_sources = lambda cards, *, replace: touch_calls.append((len(cards), replace))  # type: ignore[method-assign]
    svc._pin_interval_transition_targets = lambda cards: pin_calls.append(len(cards))  # type: ignore[method-assign]

    try:
        holding_resp = await svc.list_cards(state="holding")
        assert holding_resp.total_count == 220
        assert holding_resp.filtered_count == 2
        assert [c.id for c in holding_resp.cards] == ["c-3", "c-199"]
        assert holding_resp.cards[0].upstream_order == 3
        assert holding_resp.cards[1].upstream_order == 199
        assert touch_calls == [(2, False)]
        assert pin_calls == []
        # 列表响应剥离静态免责文案
        assert holding_resp.cards[0].risk.liq_note == ""
        assert holding_resp.cards[0].risk.adl_proxy_note == ""

        full_resp = await svc.list_cards()
        assert full_resp.total_count == 220
        assert full_resp.filtered_count == 220
        assert touch_calls[-1] == (220, True)
        assert pin_calls == [220]

        # fresh=True 列表强刷同样受会话限频与非 L0 令牌桶保护（不消耗 L0 预留令牌）
        from fastapi import HTTPException
        for _ in range(6):
            await svc.list_cards(fresh=True, session_hash="sess-a")
        with pytest.raises(HTTPException) as exc_info:
            await svc.list_cards(fresh=True, session_hash="sess-a")
        assert exc_info.value.status_code == 429
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_compare_group_and_preset_repos_share_lock_safely():
    from app.models.pair_spread import PairSpreadPreset
    from app.services.pair_spread_presets import PairSpreadPresetRepository

    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.executescript(
        """
        CREATE TABLE app_settings (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE pair_spread_presets (
            id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            saved_at TEXT NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    preset_repo = PairSpreadPresetRepository(db)
    group_repo = PairSpreadCompareGroupRepository(db, write_lock=preset_repo._write_lock)
    try:
        async def write_presets():
            for i in range(5):
                await preset_repo.upsert(
                    PairSpreadPreset(
                        id=f"p-{i}",
                        leg1_exchange="gate",
                        leg1_symbol="OPENAIUSDT",
                        leg2_exchange="bybit",
                        leg2_symbol="OPENAIUSDT",
                        savedAt=datetime(2026, 12, 29, 12, i, tzinfo=UTC),
                    )
                )

        async def write_groups():
            for i in range(5):
                await group_repo.upsert(_make_sample_group(f"cg-{i}", f"组{i}", count=2, minutes_offset=i))

        await asyncio.gather(write_presets(), write_groups())
        assert len(await preset_repo.list()) == 5
        assert len(await group_repo.list()) == 5
    finally:
        await db.close()

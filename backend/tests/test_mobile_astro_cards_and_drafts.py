"""手机端 Astro 卡片只读聚合与草案列表/安全清理端点专项测试（#T022 + #T023）。"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_mobile_api import mobile_app  # noqa: F401 - 复用生产级会话鉴权 fixture
from test_mobile_pins import login

from app.api.routes_triage import resolve_dossier_spec
from app.models.market import MarketType
from app.models.position_guardian import WebAstroGuardianDossier
from app.models.web_astro_cards import (
    AstroTradeJournalResponse,
    WebAstroCard,
    WebAstroCardDetailResponse,
    WebAstroCardsListResponse,
    WebAstroSwitchStatus,
)
from app.services.astro_drafts import AstroDraftRecord, AstroDraftStore
from app.services.mobile_summary import card_params_version, condition as mobile_condition
from app.services.web_astro_cards import WebAstroCardService, WebAstroConflictError


def _fake_pair(card_id: str, *, open_pos: str = "1.2", max_trade: str = "1000") -> dict:
    return {
        "id": card_id,
        "name": "BTC-BTC",
        "type": "FR",
        "buyEx": "gc-binance",
        "sellEx": "gc-gate",
        "status": False,
        "disableOpen": True,
        "disableClose": False,
        "openPosition": open_pos,
        "closePosition": "0.2",
        "maxTradeUSDT": max_trade,
        "minNotional": "20",
        "maxNotional": "100",
        "leverage": 3,
    }


def _fake_switch() -> WebAstroSwitchStatus:
    return WebAstroSwitchStatus(
        effective=True,
        env_enabled=True,
        runtime_enabled=True,
        dry_run_only=False,
        single_worker_ok=True,
        allow_enable_live=True,
        max_leverage=5,
        large_cap_usdt=10000.0,
        est_mmr_pct=1.0,
        changed_at=None,
        changed_by="test",
        write_generation=1,
        reason="",
    )


def _fake_card(card_id: str) -> WebAstroCard:
    return WebAstroCard(
        id=card_id,
        name="BTC-BTC",
        type="FR",
        buy_ex="gc-binance",
        sell_ex="gc-gate",
        venue_a="binance",
        venue_b="gate",
        route_variant="gc",
        symbol_a="BTCUSDT",
        symbol_b="BTCUSDT",
        raw_symbol_a="BTCUSDT",
        raw_symbol_b="BTCUSDT",
        dex_a=None,
        dex_b=None,
        status=False,
        disable_open=True,
        disable_close=False,
        state="paused",
        holding=False,
        leg_imbalance=False,
        open_condition_pct=1.2,
        close_condition_pct=0.2,
        open_auto=True,
        close_auto=True,
        raw_open_position="1.2",
        raw_close_position="0.2",
        ratio_mode=False,
        regression_value=None,
        rate_multiply=None,
        effective_ratio_scale=None,
        open_spread_now=0.8,
        close_spread_now=0.9,
        gap_to_open=0.4,
        gap_to_close=0.7,
        qty_a=0.0,
        qty_b=0.0,
        avg_open_a=None,
        avg_open_b=None,
        mark_price_a=None,
        mark_price_b=None,
        leg_a_notional=None,
        leg_b_notional=None,
        leg_a_mark_notional=None,
        leg_b_mark_notional=None,
        notional_usdt=0.0,
        utilization_pct=0.0,
        max_trade_usdt=1000.0,
        min_notional=20.0,
        max_notional=100.0,
        leverage=3,
        unrealized_usdt=None,
        astro_profit=None,
        realized_profit=None,
        premium_pct_a=0.1,
        premium_pct_b=-0.2,
        premium_source_a="native",
        premium_source_b="native",
        funding_rate_a=0.01,
        funding_rate_b=0.02,
        funding_diff_pct=0.01,
        funding_interval_h_a=8,
        funding_interval_h_b=8,
        net_funding_hourly_pct=0.00125,
        next_funding_at_a=None,
        next_funding_at_b=None,
        next_settlement_in_s=3600,
        config_fingerprint="a" * 32,
        has_unresolved_op=False,
        unresolved_op_id=None,
        snapshot_age_s=1.0,
        cache_age_ms=100,
        stale=False,
        metric_error="",
        missing_fields=[],
    )


def _seed_draft(
    store: AstroDraftStore,
    draft_id: str,
    *,
    status: str,
    expires_at_ms: int,
    pair_name: str = "BTC-BTC",
    pair_type: str = "FR",
    strategy_intent: str = "FUNDING_CARRY",
    in_flight: int = 0,
) -> AstroDraftRecord:
    now_ms = int(time.time() * 1000)
    rec = AstroDraftRecord(
        draft_id=draft_id,
        plan={
            "pair_type": pair_type,
            "buy_exchange": "binance",
            "sell_exchange": "gate",
            "strategy_intent": strategy_intent,
        },
        authoritative_pair={
            "name": pair_name,
            "type": pair_type,
            "buyEx": "gc-binance",
            "sellEx": "gate",
            "status": False,
            "disableOpen": True,
        },
        created_at_ms=now_ms,
        expires_at_ms=expires_at_ms,
        status=status,
        source="mobile_p256",
        expected_action="CREATE_PAUSED",
        in_flight_refs=in_flight,
    )
    store._items[draft_id] = rec
    return rec


@pytest.mark.asyncio
async def test_mobile_astro_cards_and_drafts_require_auth(mobile_app):
    _, client = mobile_app
    for path in (
        "/api/mobile/astro-cards",
        "/api/mobile/astro-cards/journal",
        "/api/mobile/astro-cards/card-1",
        "/api/mobile/astro-cards/card-1/guardian",
        "/api/mobile/triage/drafts",
    ):
        r = await client.get(path)
        assert r.status_code == 401, path
    r_post = await client.post("/api/mobile/triage/drafts/clear-finished")
    assert r_post.status_code == 401


@pytest.mark.asyncio
async def test_mobile_astro_cards_routes_and_503_guards(mobile_app):
    app, client = mobile_app
    await login(client, "mobile_readonly", int(time.time() // 30))

    # 服务未挂载时返回干净 503，绝不抛 AttributeError 500
    app.state.web_astro_card_service = None
    app.state.astro_trade_journal = None
    app.state.astro_trade_journal_repo = None
    app.state.position_guardian = None
    app.state.astro_draft_store = None
    assert (await client.get("/api/mobile/astro-cards")).status_code == 503
    assert (await client.get("/api/mobile/astro-cards/journal")).status_code == 503
    assert (await client.get("/api/mobile/astro-cards/c1")).status_code == 503
    assert (await client.get("/api/mobile/astro-cards/c1/guardian")).status_code == 503
    assert (await client.get("/api/mobile/triage/drafts")).status_code == 503
    assert (await client.post("/api/mobile/triage/drafts/clear-finished")).status_code == 503

    # 挂载伪造服务验证契约与路由优先级
    card = _fake_card("c1")
    list_resp = WebAstroCardsListResponse(
        cards=[card],
        total_count=1,
        filtered_count=1,
        fetched_at_ms=1000,
        cache_age_ms=10,
        switch=_fake_switch(),
        unknown_card_ids=[],
    )
    detail_resp = WebAstroCardDetailResponse(
        card=card,
        fetched_at_ms=1000,
        fresh=True,
        switch=_fake_switch(),
    )
    svc = SimpleNamespace(
        list_cards_with_versions=AsyncMock(
            return_value=(list_resp, {"c1": "a" * 32}, {"c1": {"open_condition_pct": 1.2345678, "close_condition_pct": 0.2}})
        ),
        get_card_with_version=AsyncMock(
            return_value=(detail_resp, "b" * 32, {"open_condition_pct": 2.3456789, "close_condition_pct": 0.3})
        ),
    )
    app.state.web_astro_card_service = svc

    r_list = await client.get("/api/mobile/astro-cards")
    assert r_list.status_code == 200
    body_list = r_list.json()
    assert body_list["cards"][0]["id"] == "c1"
    assert body_list["params_versions"] == {"c1": "a" * 32}
    assert body_list["exact_conditions"]["c1"]["open_condition_pct"] == 1.2345678

    # 固定路由 /journal 必须优先于 /{card_id} 且支持 astro_trade_journal_repo 回退属性
    journal_repo = SimpleNamespace(
        query_journal=AsyncMock(
            return_value=AstroTradeJournalResponse(
                total=0, open_count=0, closed_count=0, disappeared_count=0, items=[]
            )
        )
    )
    app.state.astro_trade_journal_repo = journal_repo
    r_journal = await client.get("/api/mobile/astro-cards/journal?status=OPEN&limit=50")
    assert r_journal.status_code == 200
    journal_repo.query_journal.assert_awaited_once()
    svc.get_card_with_version.assert_not_awaited()

    # 单卡详情 + fresh 透传
    r_detail = await client.get("/api/mobile/astro-cards/c1?fresh=true")
    assert r_detail.status_code == 200
    assert r_detail.json()["params_version"] == "b" * 32
    assert r_detail.json()["exact_condition"]["open_condition_pct"] == 2.3456789
    svc.get_card_with_version.assert_awaited_once()
    assert svc.get_card_with_version.await_args.kwargs["fresh"] is True

    # 冲突异常透传为结构化 JSON
    svc.get_card_with_version = AsyncMock(side_effect=WebAstroConflictError(404, "not_found", "未找到卡片"))
    assert (await client.get("/api/mobile/astro-cards/missing")).status_code == 404

    # 保镖体检：有数据 / 无持仓中性兜底
    dossier = WebAstroGuardianDossier(
        card_id="c1",
        card_name="BTC-BTC",
        holding=True,
        verdict="WATCH_REDUCE",
        severity="yellow",
        action_headline="关注溢价",
        action_detail="详情",
        primary_rule="RULE_X",
        primary_reason="原因",
    )
    app.state.position_guardian = SimpleNamespace(
        get_dossier=lambda cid: dossier if cid == "c1" else None
    )
    r_g1 = await client.get("/api/mobile/astro-cards/c1/guardian")
    assert r_g1.status_code == 200 and r_g1.json()["verdict"] == "WATCH_REDUCE"
    r_g2 = await client.get("/api/mobile/astro-cards/empty/guardian")
    assert r_g2.status_code == 200 and r_g2.json()["holding"] is False

    # 无锁删卡/写端点严禁存在
    assert (await client.delete("/api/mobile/astro-cards/c1")).status_code in (403, 404, 405)
    assert (await client.post("/api/mobile/astro-cards/c1/commit", json={})).status_code in (403, 404, 405)


@pytest.mark.asyncio
async def test_service_get_card_with_version_uses_fresh_pair_not_stale_cache():
    """验证 fresh=True 时 params_version 直接算自 list_pairs() 新鲜返回值，而非旧缓存。"""
    stale_pair = _fake_pair("c1", open_pos="1.0", max_trade="500")
    fresh_pair = _fake_pair("c1", open_pos="2.5", max_trade="1200")
    assert card_params_version(stale_pair) != card_params_version(fresh_pair)

    fake_client = SimpleNamespace(
        config=SimpleNamespace(configured=True),
        list_pairs=AsyncMock(return_value=[fresh_pair]),
        list_pairs_cached=AsyncMock(return_value=[stale_pair]),
        list_pairs_cached_readonly=AsyncMock(return_value=[stale_pair]),
    )
    settings = SimpleNamespace(web_astro_est_mmr_pct=1.0)
    state = SimpleNamespace(
        settings=settings,
        astro_client=fake_client,
        snapshot_store=None,
        position_guardian=None,
    )
    svc = WebAstroCardService(None, state)
    svc._unresolved_op_for_card = AsyncMock(return_value=None)
    svc._project_single = AsyncMock(return_value=_fake_card("c1"))
    svc._touch_live_bbo_sources = lambda *a, **kw: None
    svc._pin_interval_transition_targets = lambda *a, **kw: None
    svc.switch_status = AsyncMock(return_value=_fake_switch())

    resp, fresh_ver, exact_cond = await svc.get_card_with_version("c1", fresh=True, session_hash="s1")
    assert resp.card.id == "c1"
    assert fresh_ver == card_params_version(fresh_pair)
    expected_exact = mobile_condition(fresh_pair, "openPosition")
    assert exact_cond["open_condition_pct"] == expected_exact
    # 实证 FR 比值卡超过 4 位小数时，round(..., 4) 与原值偏差大于 1e-6 乐观锁容差
    assert abs(round(expected_exact, 4) - expected_exact) > 1e-6
    fake_client.list_pairs_cached.assert_not_awaited()
    fake_client.list_pairs_cached_readonly.assert_not_awaited()


@pytest.mark.asyncio
async def test_mobile_triage_drafts_clear_finished_protects_active_and_rate_limits(mobile_app):
    app, client = mobile_app
    store = AstroDraftStore()
    now_ms = int(time.time() * 1000)
    _seed_draft(store, "0000000000000001", status="pending", expires_at_ms=now_ms + 60_000)
    _seed_draft(store, "0000000000000002", status="submitting", expires_at_ms=now_ms - 10_000)
    _seed_draft(store, "0000000000000003", status="unknown", expires_at_ms=now_ms - 10_000)
    _seed_draft(store, "0000000000000004", status="confirmed", expires_at_ms=now_ms + 60_000)
    _seed_draft(store, "0000000000000005", status="pending", expires_at_ms=now_ms - 1_000)
    _seed_draft(store, "0000000000000006", status="failed", expires_at_ms=now_ms - 1_000, in_flight=1)
    app.state.astro_draft_store = store
    # 确保即使没有 mobile_card_control 也不崩
    app.state.mobile_card_control = None

    await login(client, "mobile_readonly", int(time.time() // 30))

    r_get = await client.get("/api/mobile/triage/drafts?limit=20")
    assert r_get.status_code == 200
    assert len(r_get.json()) == 6

    r_clear = await client.post("/api/mobile/triage/drafts/clear-finished")
    assert r_clear.status_code == 200
    assert r_clear.json()["ok"] is True
    assert r_clear.json()["deleted"] == 2

    remaining = {item["draft_id"] for item in (await client.get("/api/mobile/triage/drafts")).json()}
    assert remaining == {
        "0000000000000001",
        "0000000000000002",
        "0000000000000003",
        "0000000000000006",
    }

    # 限频：15 次/分钟，前面已消费 1 次，继续打满触发 429
    statuses = []
    for _ in range(16):
        statuses.append((await client.post("/api/mobile/triage/drafts/clear-finished")).status_code)
    assert 429 in statuses


@pytest.mark.asyncio
async def test_resolve_dossier_spec_preserves_draft_strategy_and_spot_sell_leg():
    store = AstroDraftStore()
    now_ms = int(time.time() * 1000)
    _seed_draft(
        store,
        "abcdef0123456789",
        status="pending",
        expires_at_ms=now_ms + 60_000,
        pair_name="ETH-ETH",
        pair_type="FS",
        strategy_intent="FUNDING_CARRY",
    )
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(astro_draft_store=store)))
    spec = await resolve_dossier_spec(req, draft_id="abcdef0123456789")
    assert spec.strategy_type == "FUNDING_CARRY"
    assert spec.buy_market_type == MarketType.FUTURE
    assert spec.sell_market_type == MarketType.SPOT
    assert spec.buy_exchange == "binance"
    assert spec.sell_exchange == "gate"

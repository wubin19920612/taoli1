"""Astro 建卡杠杆收紧与全所（8 所 9 路）单标的真实 max_leverage 钳位回归测试。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api import routes_astro
from app.core.config import Settings
from app.exchanges.aster import AsterAdapter
from app.exchanges.hyperliquid import HyperliquidAdapter
from app.models.astro import AstroCardCreateRequest
from app.models.market import MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AstroCardSettings
from app.runtime.cache_census import build_census_targets
from app.services.astro_alerts import AstroAlertService
from app.services.astro_drafts import AstroDraftStore
from app.services.astro_fr import FORMULA_VERSION, compute_fr_positions
from app.services.astro_planner import AstroPairPlanner, AstroPlannerConfig
from app.tools.astro_pause_card import compute_draft_hash, compute_draft_signature
from app.services.exchange_open_gate import (
    ASTER_BRACKETS_MAX_ENTRIES,
    ContractOpenRule,
    ExchangeOpenGateIndex,
    OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS,
    RouteMaxLeverage,
    _parse_max_leverage,
    parse_aster_brackets_max_leverage,
    parse_aster_open_rule,
    parse_binance_open_rule,
    parse_bitget_open_rule,
    parse_bybit_open_rule,
    parse_gate_open_rule,
    parse_hyperliquid_open_rule,
    parse_lighter_open_rule,
    parse_okx_open_rule,
)
from app.services.semi_param_recommender import recommend_astro_params
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


def _make_request(state: SimpleNamespace) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/test",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "app": SimpleNamespace(state=state),
    }
    return Request(scope)


def _make_opp(
    symbol: str = "AFEEUSDT",
    buy_ex: str = "bybit",
    sell_ex: str = "aster",
    buy_raw: str | None = "AFEEUSDT",
    sell_raw: str | None = "AFEEUSDT",
    buy_mt: MarketType = MarketType.FUTURE,
    sell_mt: MarketType = MarketType.FUTURE,
    buy_dex: str | None = None,
    sell_dex: str | None = None,
    open_spread_pct: float = 1.2,
    close_spread_pct: float = 0.2,
) -> Opportunity:
    opp_type = OpportunityType.SF if buy_mt == MarketType.SPOT else OpportunityType.FF
    return Opportunity(
        id=f"{opp_type.value}:{symbol}:{buy_ex}:{sell_ex}",
        type=opp_type,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=buy_mt,
        buy_raw_symbol=buy_raw,
        buy_dex=buy_dex,
        sell_exchange=sell_ex,
        sell_market_type=sell_mt,
        sell_raw_symbol=sell_raw,
        sell_dex=sell_dex,
        open_spread_pct=open_spread_pct,
        close_spread_pct=close_spread_pct,
        fee_adjusted_open_pct=open_spread_pct - 0.1,
        spread_width_pct=0.2,
        buy_bid=1.0,
        buy_ask=1.0,
        sell_bid=1.012,
        sell_ask=1.013,
        buy_volume_24h_usdt=1_000_000.0,
        sell_volume_24h_usdt=1_000_000.0,
        risk_labels=[],
        last_seen_at=datetime.now(UTC),
    )


def _make_attempts_stub() -> SimpleNamespace:
    return SimpleNamespace(
        get=AsyncMock(return_value=None),
        mark_pending=AsyncMock(return_value=None),
        mark=AsyncMock(return_value=None),
    )


def _make_hl_gc_stub() -> SimpleNamespace:
    return SimpleNamespace(supports_opportunity=AsyncMock(return_value=True))


# ---------------------------------------------------------------------------
# 1. 纯函数解析与 8 所（9 路）边界
# ---------------------------------------------------------------------------


def test_parse_max_leverage_boundaries() -> None:
    assert _parse_max_leverage(3) == 3
    assert _parse_max_leverage("12.50") == 12
    assert _parse_max_leverage("100") == 100
    assert _parse_max_leverage(1000) == 1000
    for bad in (None, True, False, "", "0", 0, -2, 0.5, "1001", float("nan"), float("inf")):
        assert _parse_max_leverage(bad) is None


def test_parse_aster_brackets_schema_and_defenses() -> None:
    payload = {
        "code": "000000",
        "success": True,
        "data": {
            "brackets": [
                {
                    "symbol": "afeeusdt",
                    "riskBrackets": [
                        {"bracketSeq": 1, "maxOpenPosLeverage": 2},
                        {"bracketSeq": 2, "maxOpenPosLeverage": 1},
                    ],
                },
                {
                    "symbol": "STRSEQUSDT",
                    "riskBrackets": [
                        {"bracketSeq": "1", "maxOpenPosLeverage": "3"},
                        {"bracketSeq": "2", "maxOpenPosLeverage": "5"},
                    ],
                },
                {
                    "symbol": "NOSEQUSDT",
                    "riskBrackets": [
                        {"maxOpenPosLeverage": 4},
                        {"maxOpenPosLeverage": 2},
                    ],
                },
                "invalid-row",
            ]
        },
    }
    parsed = parse_aster_brackets_max_leverage(payload)
    assert parsed == {"AFEEUSDT": 2, "STRSEQUSDT": 3, "NOSEQUSDT": 4}

    assert parse_aster_brackets_max_leverage({"code": "000000", "success": False, "data": {"brackets": []}}) == {}
    assert parse_aster_brackets_max_leverage({"code": "500000", "success": True, "data": {"brackets": []}}) == {}
    assert parse_aster_brackets_max_leverage({"code": "000000", "success": True, "data": []}) == {}

    huge = {
        "code": "000000",
        "success": True,
        "data": {
            "brackets": [
                {"symbol": f"S{i}USDT", "riskBrackets": [{"bracketSeq": 1, "maxOpenPosLeverage": 5}]}
                for i in range(ASTER_BRACKETS_MAX_ENTRIES + 250)
            ]
        },
    }
    assert len(parse_aster_brackets_max_leverage(huge)) == ASTER_BRACKETS_MAX_ENTRIES


def test_all_eight_exchanges_open_rule_max_leverage() -> None:
    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    # Bybit：小数向下取整 + 缺 leverageFilter 不抛 KeyError + 现货 None
    bybit_fut = parse_bybit_open_rule(
        {"symbol": "ABCUSDT", "status": "Trading", "contractType": "LinearPerpetual", "leverageFilter": {"maxLeverage": "12.50"}},
        market_type=MarketType.FUTURE,
        now_ms=now_ms,
    )
    assert bybit_fut is not None and bybit_fut.max_leverage == 12
    bybit_missing = parse_bybit_open_rule(
        {"symbol": "DEFUSDT", "status": "Trading", "contractType": "LinearPerpetual", "leverageFilter": None},
        market_type=MarketType.FUTURE,
        now_ms=now_ms,
    )
    assert bybit_missing is not None and bybit_missing.max_leverage is None
    bybit_spot = parse_bybit_open_rule(
        {"symbol": "BTCUSDT", "status": "Trading", "leverageFilter": {"maxLeverage": "5"}},
        market_type=MarketType.SPOT,
        now_ms=now_ms,
    )
    assert bybit_spot is not None and bybit_spot.max_leverage is None

    # OKX
    assert parse_okx_open_rule({"instId": "INIT-USDT-SWAP", "state": "live", "lever": "5"}, market_type=MarketType.FUTURE, now_ms=now_ms).max_leverage == 5
    assert parse_okx_open_rule({"instId": "BTC-USDT", "state": "live", "lever": "5"}, market_type=MarketType.SPOT, now_ms=now_ms).max_leverage is None

    # Gate
    assert parse_gate_open_rule({"name": "INIT_USDT", "status": "trading", "leverage_max": "3"}, market_type=MarketType.FUTURE, now_ms=now_ms).max_leverage == 3
    assert parse_gate_open_rule({"id": "BTC_USDT", "trade_status": "tradable", "leverage_max": "5"}, market_type=MarketType.SPOT, now_ms=now_ms).max_leverage is None

    # Bitget
    assert parse_bitget_open_rule({"symbol": "INITUSDT", "symbolStatus": "normal", "maxLever": "20"}, market_type=MarketType.FUTURE, now_ms=now_ms).max_leverage == 20
    assert parse_bitget_open_rule({"symbol": "BTCUSDT", "status": "online", "maxLever": "20"}, market_type=MarketType.SPOT, now_ms=now_ms).max_leverage is None

    # Lighter & RH-Lighter
    for ex in ("lighter", "rh-lighter"):
        assert parse_lighter_open_rule(
            {"symbol": "INIT", "status": "active", "min_initial_margin_fraction": 3333},
            exchange=ex, market_type=MarketType.FUTURE, now_ms=now_ms,
        ).max_leverage == 3
        assert parse_lighter_open_rule(
            {"symbol": "TIGHT", "status": "active", "min_initial_margin_fraction": 3334},
            exchange=ex, market_type=MarketType.FUTURE, now_ms=now_ms,
        ).max_leverage == 2
        assert parse_lighter_open_rule(
            {"symbol": "ZERO", "status": "active", "min_initial_margin_fraction": 0},
            exchange=ex, market_type=MarketType.FUTURE, now_ms=now_ms,
        ).max_leverage is None
        assert parse_lighter_open_rule(
            {"symbol": "HUGE", "status": "active", "min_initial_margin_fraction": 1},
            exchange=ex, market_type=MarketType.FUTURE, now_ms=now_ms,
        ).max_leverage is None
        assert parse_lighter_open_rule(
            {"symbol": "ETH", "status": "active", "min_initial_margin_fraction": 3333},
            exchange=ex, market_type=MarketType.SPOT, now_ms=now_ms,
        ).max_leverage is None

    # Hyperliquid
    hl_rule = parse_hyperliquid_open_rule(raw_symbol="xyz:INIT", dex="xyz", is_delisted=False, at_oi_cap=False, now_ms=now_ms, max_leverage=3)
    assert hl_rule.max_leverage == 3 and hl_rule.dex == "xyz"

    # Aster：绝不拿 requiredMarginPercent 冒充 Tier-1 max_leverage
    aster_no_brk = parse_aster_open_rule(
        {"symbol": "AFEEUSDT", "status": "TRADING", "requiredMarginPercent": "50.0000"},
        market_type=MarketType.FUTURE, now_ms=now_ms,
    )
    assert aster_no_brk.max_leverage is None
    aster_fut = parse_aster_open_rule(
        {"symbol": "AFEEUSDT", "status": "TRADING"},
        market_type=MarketType.FUTURE, now_ms=now_ms, max_leverage=2, max_leverage_observed_at_ms=now_ms,
    )
    assert aster_fut.max_leverage == 2 and aster_fut.max_leverage_observed_at_ms == now_ms
    aster_spot = parse_aster_open_rule(
        {"symbol": "AFEEUSDT", "status": "TRADING"},
        market_type=MarketType.SPOT, now_ms=now_ms, max_leverage=2, max_leverage_observed_at_ms=now_ms,
    )
    assert aster_spot.max_leverage is None and aster_spot.max_leverage_observed_at_ms is None

    # Binance：保留 None 防 requiredMarginPercent 误导
    bn_fut = parse_binance_open_rule(
        {"symbol": "BTCUSDT", "status": "TRADING", "requiredMarginPercent": "5.0000"},
        market_type=MarketType.FUTURE, now_ms=now_ms,
    )
    assert bn_fut.max_leverage is None


# ---------------------------------------------------------------------------
# 2. Aster 双缓存独立时序/并发 & Hyperliquid 2/3 元组兼容
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_aster_dual_cache_timestamps_and_concurrency() -> None:
    adapter = AsterAdapter(open_rules_refresh_seconds=0.0, brackets_refresh_seconds=0.0)
    both_entered = asyncio.Event()
    entered_count = 0

    async def fake_get_json(url: str):
        nonlocal entered_count
        if "exchangeInfo" in url:
            entered_count += 1
            if entered_count >= 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=1.0)
            return {"symbols": [{"symbol": "AFEEUSDT", "status": "TRADING"}]}
        return {}

    async def fake_post_json(url: str, body: dict):
        nonlocal entered_count
        assert body == {}
        entered_count += 1
        if entered_count >= 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=1.0)
        return {
            "code": "000000",
            "success": True,
            "data": {"brackets": [{"symbol": "AFEEUSDT", "riskBrackets": [{"bracketSeq": 1, "maxOpenPosLeverage": 2}]}]},
        }

    adapter.get_json = fake_get_json  # type: ignore[method-assign]
    adapter.post_json = fake_post_json  # type: ignore[method-assign]

    await adapter._refresh_open_rules_if_stale()
    rule = adapter._open_rules[("future", "AFEEUSDT")]
    assert rule.max_leverage == 2
    assert rule.max_leverage_observed_at_ms is not None

    # 模拟 brackets 连续故障 >1 小时：exchangeInfo 单独刷新时严禁洗白超龄 max_leverage
    stale_ms = rule.observed_at_ms - OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS - 10_000
    adapter._brackets_observed_at_ms = stale_ms
    adapter._brackets_refreshed_at = None
    adapter._brackets_retry_after = 0.0

    async def fail_post(url: str, body: dict):
        raise RuntimeError("brackets down")

    async def fresh_ei(url: str):
        return {"symbols": [{"symbol": "AFEEUSDT", "status": "TRADING"}]}

    adapter.post_json = fail_post  # type: ignore[method-assign]
    adapter.get_json = fresh_ei  # type: ignore[method-assign]
    await adapter._refresh_open_rules_if_stale()
    refreshed_rule = adapter._open_rules[("future", "AFEEUSDT")]
    assert refreshed_rule.max_leverage is None
    assert refreshed_rule.max_leverage_observed_at_ms is None

    # 模拟 exchangeInfo 陈旧 >10 分钟，仅 brackets 成功刷新：严禁推进 rule.observed_at_ms 洗白限价规则
    old_ei_ms = int(datetime.now(UTC).timestamp() * 1000) - 900_000
    adapter._open_rules[("future", "AFEEUSDT")] = ContractOpenRule(
        exchange="aster",
        market_type="future",
        raw_symbol="AFEEUSDT",
        status="TRADING",
        trading=True,
        buy_allowed=True,
        sell_allowed=True,
        source="Aster futures exchangeInfo",
        observed_at_ms=old_ei_ms,
    )
    adapter._brackets_refreshed_at = None
    adapter._brackets_retry_after = 0.0

    async def ok_post(url: str, body: dict):
        return {
            "code": "000000",
            "success": True,
            "data": {"brackets": [{"symbol": "AFEEUSDT", "riskBrackets": [{"bracketSeq": 1, "maxOpenPosLeverage": 2}]}]},
        }

    adapter.post_json = ok_post  # type: ignore[method-assign]
    await adapter._refresh_brackets_if_stale()
    updated = adapter._open_rules[("future", "AFEEUSDT")]
    assert updated.observed_at_ms == old_ei_ms
    assert updated.max_leverage == 2
    assert updated.max_leverage_observed_at_ms is not None and updated.max_leverage_observed_at_ms > old_ei_ms


def test_hyperliquid_three_tuple_and_two_tuple_compat() -> None:
    adapter = HyperliquidAdapter()
    rows = adapter._parse_perp_rows(
        universe=[{"name": "INIT", "maxLeverage": 3}, {"name": "xyz:TSLA", "maxLeverage": 5}],
        contexts=[{"midPx": "1.0"}, {"midPx": "200.0"}],
        dex_bucket="main",
    )
    assert len(rows) == 2
    adapter._rebuild_open_rules()
    assert adapter._open_rules[("future", "INIT")].max_leverage == 3
    assert adapter._open_rules[("future", "XYZ:TSLA")].max_leverage == 5

    # 兼容既有单测直接写入 2 元组（test_exchange_open_gate.py:1495）
    adapter._perp_universe_flags = {"BTC": ("main", False), "XYZ:NVDA": ("xyz", False)}
    adapter._rebuild_open_rules()
    assert adapter._open_rules[("future", "BTC")].max_leverage is None
    assert adapter._open_rules[("future", "XYZ:NVDA")].max_leverage is None


# ---------------------------------------------------------------------------
# 3. RouteMaxLeverage、Alias/DEX 隔离与超龄窗口
# ---------------------------------------------------------------------------


def test_route_max_leverage_alias_dex_spot_and_age_guard() -> None:
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    idx = ExchangeOpenGateIndex()
    idx.upsert_rules([
        parse_aster_open_rule(
            {"symbol": "AFEEUSDT", "status": "TRADING"},
            market_type=MarketType.FUTURE,
            now_ms=now_ms - 700_000,  # >600s 限价超龄，但 <3600s 杠杆仍有效
            max_leverage=2,
            max_leverage_observed_at_ms=now_ms - 700_000,
        ),
        parse_hyperliquid_open_rule(raw_symbol="INIT", dex="main", is_delisted=False, at_oi_cap=False, now_ms=now_ms, max_leverage=10),
        parse_hyperliquid_open_rule(raw_symbol="xyz:INIT", dex="xyz", is_delisted=False, at_oi_cap=False, now_ms=now_ms, max_leverage=3),
        parse_aster_open_rule(
            {"symbol": "STALEUSDT", "status": "TRADING"},
            market_type=MarketType.FUTURE,
            now_ms=now_ms,
            max_leverage=2,
            max_leverage_observed_at_ms=now_ms - OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS - 1_000,
        ),
    ])

    # gc-aster 与 gc-hl 别名归一 + HL DEX 隔离（buy_dex=None 从 raw_symbol 推导 xyz）
    opp = _make_opp(
        symbol="INITUSDT",
        buy_ex="gc-hl",
        sell_ex="gc-aster",
        buy_raw="xyz:INIT",
        sell_raw="AFEEUSDT",
        buy_dex=None,
    )
    route_lev = idx.resolve_opportunity_max_leverage(opp, now=now)
    assert route_lev.buy_max_leverage == 3
    assert route_lev.sell_max_leverage == 2
    assert route_lev.effective_max_leverage == 2
    warn = route_lev.format_clamp_warning(5, 2)
    assert "买腿 hyperliquid XYZ:INIT 上限 3x" in warn
    assert "卖腿 aster AFEEUSDT 上限 2x" in warn

    # SF 现货买腿忽略杠杆约束
    sf_opp = _make_opp(symbol="INITUSDT", buy_ex="gate", sell_ex="hl", buy_mt=MarketType.SPOT, buy_raw="INIT_USDT", sell_raw="xyz:INIT")
    sf_lev = idx.resolve_opportunity_max_leverage(sf_opp, now=now)
    assert sf_lev.buy_max_leverage is None and sf_lev.sell_max_leverage == 3

    # max_leverage 超 3600s 自动失效 Fail-Open
    stale_opp = _make_opp(symbol="STALEUSDT", buy_ex="bybit", sell_ex="aster", sell_raw="STALEUSDT")
    assert idx.resolve_opportunity_max_leverage(stale_opp, now=now).effective_max_leverage is None


# ---------------------------------------------------------------------------
# 4. AstroPairPlanner / AstroAlertService / routes_astro / semi_param_recommender
# ---------------------------------------------------------------------------


def test_astro_planner_clamps_without_blocking() -> None:
    opp = _make_opp(symbol="AFEEUSDT", buy_ex="bybit", sell_ex="aster")
    route_lev = RouteMaxLeverage(
        buy_exchange="bybit", buy_raw_symbol="AFEEUSDT", buy_max_leverage=10,
        sell_exchange="aster", sell_raw_symbol="AFEEUSDT", sell_max_leverage=2,
    )
    planner = AstroPairPlanner(AstroPlannerConfig(default_leverage=5, default_max_trade_usdt=100, default_min_notional=10, default_max_notional=20))
    plan = planner.plan(opp, route_max_leverage=route_lev)
    assert plan.can_submit is True
    assert not plan.blockers
    assert plan.exchange_max_leverage == 2
    assert plan.pair is not None and plan.pair["leverage"] == "2"
    assert any("5x 自动收紧至 2x" in w and "卖腿 aster AFEEUSDT 上限 2x" in w for w in plan.warnings)

    # 外部 requested_leverage 覆盖 planner.config.default_leverage
    low_planner = AstroPairPlanner(AstroPlannerConfig(default_leverage=1))
    plan2 = low_planner.plan(opp, route_max_leverage=route_lev, requested_leverage=4)
    assert plan2.pair is not None and plan2.pair["leverage"] == "2"


@pytest.mark.asyncio
async def test_astro_alert_service_all_paths_and_injected_planner() -> None:
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    idx = ExchangeOpenGateIndex()
    idx.upsert_rules([
        parse_aster_open_rule(
            {"symbol": "AFEEUSDT", "status": "TRADING"},
            market_type=MarketType.FUTURE,
            now_ms=now_ms,
            max_leverage=2,
            max_leverage_observed_at_ms=now_ms,
        )
    ])
    captured: list[dict] = []
    client = SimpleNamespace(
        list_pairs=AsyncMock(return_value=[]),
        add_pair=AsyncMock(side_effect=lambda p: captured.append(dict(p))),
    )
    settings = Settings(
        astro_dry_run_only=False,
        astro_manual_card_create=True,
        astro_alert_auto_create=True,
        astro_default_leverage=5,
        astro_default_max_trade_usdt=100,
        astro_default_min_notional=10,
        astro_default_max_notional=20,
    )
    # 故意注入 default_leverage=1 的外部 planner，验证不会被覆盖成 1x 漏发警告
    svc = AstroAlertService(
        client,
        settings,
        planner=AstroPairPlanner(AstroPlannerConfig(default_leverage=1)),
        add_restart_delay_seconds=0,
        hl_gc_catalog=_make_hl_gc_stub(),
        attempts=_make_attempts_stub(),
        open_gate_index=idx,
    )
    opp = _make_opp(symbol="AFEEUSDT", buy_ex="bybit", sell_ex="aster")

    for call in (
        lambda: svc.handle_manual_create(opp, card_settings=settings.astro_card_settings),
        lambda: svc.handle_alert(opp, card_settings_override=settings.astro_card_settings),
        lambda: svc.handle_preadd(opp, card_settings=settings.astro_card_settings),
    ):
        captured.clear()
        res = await call()
        assert res.status == "created"
        assert captured[0]["leverage"] == "2"
        assert any("卖腿 aster AFEEUSDT 上限 2x" in w for w in res.warnings)
        assert "卖腿 aster AFEEUSDT 上限 2x" in res.message


@pytest.mark.asyncio
async def test_routes_astro_save_as_default_not_contaminated_and_preview_draft_clamp() -> None:
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    idx = ExchangeOpenGateIndex()
    idx.upsert_rules([
        parse_aster_open_rule(
            {"symbol": "AFEEUSDT", "status": "TRADING"},
            market_type=MarketType.FUTURE,
            now_ms=now_ms,
            max_leverage=2,
            max_leverage_observed_at_ms=now_ms,
        )
    ])
    opp = _make_opp(symbol="AFEEUSDT", buy_ex="bybit", sell_ex="aster")
    saved_box: list[AstroCardSettings] = [
        AstroCardSettings(leverage=3, max_trade_usdt=100, min_notional=10, max_notional=20)
    ]

    async def find_card():
        return saved_box[0]

    async def set_card(s: AstroCardSettings):
        saved_box[0] = s

    created_pairs: list[dict] = []
    client = SimpleNamespace(
        list_pairs=AsyncMock(return_value=[]),
        add_pair=AsyncMock(side_effect=lambda p: created_pairs.append(dict(p))),
    )
    app_settings = Settings(
        astro_dry_run_only=False,
        astro_manual_card_create=True,
        mobile_max_leverage=10,
    )
    alert_svc = AstroAlertService(
        client, app_settings, add_restart_delay_seconds=0,
        hl_gc_catalog=_make_hl_gc_stub(), attempts=_make_attempts_stub(), open_gate_index=idx,
    )
    state = SimpleNamespace(
        settings=app_settings,
        settings_repo=SimpleNamespace(
            find_astro_card_settings=find_card,
            get_astro_card_settings=find_card,
            set_astro_card_settings=set_card,
            get_risk_settings=AsyncMock(return_value=SimpleNamespace(excluded_symbols=[], ignored_exchanges=[])),
        ),
        astro_client=client,
        astro_alert_service=alert_svc,
        astro_hl_gc_catalog=_make_hl_gc_stub(),
        exchange_open_gate=idx,
        snapshot_store=SimpleNamespace(get_opportunities=lambda: [opp], get_all_markets=lambda: []),
        astro_draft_store=AstroDraftStore(db=None),
    )
    req = _make_request(state)

    # 1) 普通预览返回钳位后 2x 与提醒
    plan = await routes_astro._build_astro_preview_reviewed(req, opp, None, routes_astro.ManualReview())
    assert plan.exchange_max_leverage == 2
    assert plan.pair is not None and plan.pair["leverage"] == "2"
    assert any("3x 自动收紧至 2x" in w for w in plan.warnings)

    # 2) 前端回填钳位值 2 并勾 save_as_default=True，全局默认须保住 3x 不被污染
    res = await routes_astro._create_astro_card_reviewed(
        req, opp, AstroCardCreateRequest(leverage=2, max_trade_usdt=200, save_as_default=True), None, routes_astro.ManualReview(),
    )
    assert res.status == "created"
    assert created_pairs[0]["leverage"] == "2"
    assert saved_box[0].leverage == 3
    assert saved_box[0].max_trade_usdt == 200

    # 3) preview_paused_draft：超 mobile_max_leverage=10 即使单币上限 2x 也必须 422
    over_body = routes_astro.AstroDraftPreviewRequest(
        symbol="AFEEUSDT", pair_type="FR", pair_name="AFEE-AFEE",
        buy_exchange="bybit", sell_exchange="gc-aster", card_variant="non_gc",
        open_spread_pct=1.2, close_spread_pct=0.2,
        max_trade_usdt=100, min_notional=10, max_notional=20, leverage=15,
    )
    with pytest.raises(HTTPException) as exc_info:
        await routes_astro.preview_paused_draft(req, over_body, source="web_session")
    assert exc_info.value.status_code == 422

    # 4) preview_paused_draft：缺 raw_symbol + gc-aster 别名 + UPDATE_PAUSED_EMPTY FR 卡分支均须钳位至 2x
    client.list_pairs = AsyncMock(return_value=[{
        "id": "existing-fr-1", "name": "AFEE-AFEE", "type": "FR",
        "buyEx": "bybit", "sellEx": "aster",
        "status": False, "disableOpen": True, "disableClose": False,
        "aExPosition": "0", "bExPosition": "0",
        "openPosition": "1.01", "closePosition": "1.002",
        "maxTradeUSDT": "100", "minNotional": "10", "maxNotional": "20",
        "leverage": "5", "regressionValue": "1", "rateMultiply": "1",
    }])
    update_body = routes_astro.AstroDraftPreviewRequest(
        symbol="AFEEUSDT", pair_type="FR", pair_name="AFEE-AFEE",
        buy_exchange="bybit", sell_exchange="aster", card_variant="non_gc",
        open_spread_pct=1.2, close_spread_pct=0.2,
        max_trade_usdt=100, min_notional=10, max_notional=20, leverage=5,
    )
    out = await routes_astro.preview_paused_draft(req, update_body, source="web_session")
    assert out["expected_action"] == "UPDATE_PAUSED_EMPTY"
    assert out["authoritative_pair"]["leverage"] == "2"
    assert any(d.get("field") == "leverage" and str(d.get("old")) == "5" and str(d.get("new")) == "2" for d in out["diff"])
    assert any("5x 自动收紧至 2x" in w and "卖腿 aster AFEEUSDT 上限 2x" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_create_astro_draft_hmac_warns_without_mutating_signature() -> None:
    secret = "unit-test-hmac-secret-0123456789"
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    idx = ExchangeOpenGateIndex()
    idx.upsert_rules([
        parse_aster_open_rule(
            {"symbol": "AFEEUSDT", "status": "TRADING"},
            market_type=MarketType.FUTURE,
            now_ms=now_ms,
            max_leverage=2,
            max_leverage_observed_at_ms=now_ms,
        )
    ])
    op, cp, dc = compute_fr_positions("1.2", "0.2", "SPREAD_REVERSION")
    plan_payload: dict[str, object] = {
        "event_id": "corp:ASTER:AFEE:2026-12-22",
        "revision": 1,
        "pair_type": "FR",
        "pair_name": "AFEE-AFEE",
        "strategy_intent": "SPREAD_REVERSION",
        "buy_exchange": "bybit",
        "buy_raw_symbol": "AFEEUSDT",
        "sell_exchange": "aster",
        "sell_raw_symbol": "AFEEUSDT",
        "open_spread_pct": "1.2",
        "close_spread_pct": "0.2",
        "open_position": op,
        "close_position": cp,
        "status": False,
        "disable_open": True,
        "disable_close": dc,
        "formula_version": FORMULA_VERSION,
        "max_trade_usdt": "100",
        "leverage": "5",
        "min_notional": "10",
        "max_notional": "20",
        "buy_hl_dex": None,
        "sell_hl_dex": None,
        "expires_at_ms": now_ms + 300_000,
    }
    plan_payload["draft_hash"] = compute_draft_hash(plan_payload)
    plan_payload["draft_sig"] = compute_draft_signature(str(plan_payload["draft_hash"]), secret)
    state = SimpleNamespace(
        settings=Settings(astro_draft_hmac_secret=secret),
        exchange_open_gate=idx,
        astro_draft_store=AstroDraftStore(db=None),
    )
    req = _make_request(state)
    out = await routes_astro.create_astro_draft(routes_astro.AstroDraftCreateRequest(plan=plan_payload), req)
    assert out["authoritative_pair"]["leverage"] == "5"
    assert any("静态草案杠杆 5x 超过单标的上限" in w and "AFEEUSDT 上限 2x" in w for w in out["warnings"])


def test_semi_param_recommender_clamps_both_conservative_and_global_defaults() -> None:
    settings = AstroCardSettings(leverage=5, max_trade_usdt=3000, min_notional=20, max_notional=30, card_variant="non_gc")
    opp_afee = _make_opp(symbol="AFEEUSDT", buy_ex="bybit", sell_ex="aster")
    route_afee = RouteMaxLeverage(
        buy_exchange="bybit", buy_raw_symbol="AFEEUSDT", buy_max_leverage=20,
        sell_exchange="aster", sell_raw_symbol="AFEEUSDT", sell_max_leverage=2,
    )
    rec = recommend_astro_params(opp_afee, card_settings=settings, route_max_leverage=route_afee)
    assert rec.leverage == 2
    assert rec.global_defaults["leverage"] == 2
    assert rec.global_defaults["exchange_max_leverage"] == 2
    assert any("5x 自动收紧至 2x" in w and "AFEEUSDT 上限 2x" in w for w in rec.warnings)

    # 双正共振 2x + HL 3x：推荐 2x，套用全局 3x，且提示写明交易所上限 3x
    opp_init = _make_opp(symbol="INITUSDT", buy_ex="bybit", sell_ex="hyperliquid", buy_raw="INITUSDT", sell_raw="xyz:INIT", sell_dex="xyz")
    route_init = RouteMaxLeverage(
        buy_exchange="bybit", buy_raw_symbol="INITUSDT", buy_max_leverage=10,
        sell_exchange="hyperliquid", sell_raw_symbol="XYZ:INIT", sell_max_leverage=3,
    )
    rec_conf = recommend_astro_params(
        opp_init, strategy_type="FUNDING_CARRY", trigger_mode="BASIS_FUNDING_CONFLUENCE",
        card_settings=settings, route_max_leverage=route_init,
    )
    assert rec_conf.leverage == 2
    assert rec_conf.global_defaults["leverage"] == 3
    assert rec_conf.global_defaults["exchange_max_leverage"] == 3
    assert any("交易所上限 3x" in r for r in rec_conf.rationale)


def test_cache_census_registers_aster_brackets_in_both_groups() -> None:
    app_services = SimpleNamespace(
        market_collector=SimpleNamespace(adapters=[SimpleNamespace()]),
        trade_availability_service=SimpleNamespace(adapters=[SimpleNamespace()]),
    )
    names = {t.name for t in build_census_targets(app_services)}
    assert "market_collector.adapters.0._max_leverage_by_symbol" in names
    assert "trade_availability_service.adapters.0._max_leverage_by_symbol" in names


@pytest.mark.asyncio
async def test_triage_dossier_app_state_open_gate_fallback_clamps_recommended() -> None:
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    idx = ExchangeOpenGateIndex()
    idx.upsert_rules([
        parse_aster_open_rule(
            {"symbol": "AFEEUSDT", "status": "TRADING"},
            market_type=MarketType.FUTURE,
            now_ms=now_ms,
            max_leverage=2,
            max_leverage_observed_at_ms=now_ms,
        )
    ])
    opp = _make_opp(symbol="AFEEUSDT", buy_ex="bybit", sell_ex="aster")
    card_settings = AstroCardSettings(leverage=5, max_trade_usdt=3000, min_notional=20, max_notional=30, card_variant="non_gc")
    from app.models.settings import RiskSettings
    from app.services.semi_signal_engine import RollingSpreadBaseline
    from app.services.event_intel_context import EventIntelContextReader

    idx.probe_route_live = AsyncMock(return_value=(None, None))  # type: ignore[method-assign]
    # open_gate_index=None，仅经 app_state.exchange_open_gate 注入
    svc = TriageDossierService(baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader(), open_gate_index=None)
    app_state = SimpleNamespace(
        settings=SimpleNamespace(mobile_max_leverage=10),
        settings_repo=SimpleNamespace(
            find_astro_card_settings=AsyncMock(return_value=card_settings),
            get_astro_card_settings=AsyncMock(return_value=card_settings),
            get_risk_settings=AsyncMock(return_value=RiskSettings(stale_after_seconds=120)),
        ),
        snapshot_store=SimpleNamespace(get_all_markets=lambda: [], get_opportunities=lambda: [opp]),
        exchange_open_gate=idx,
        astro_client=None,
    )
    spec = DossierRouteSpec(
        symbol="AFEEUSDT",
        buy_exchange="bybit",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="aster",
        sell_market_type=MarketType.FUTURE,
        pair_type="FR",
        strategy_type="SPREAD_REVERSION",
    )
    dossier = await svc.build_dossier(app_state, spec, now=now)
    rec = dossier["astro_context"]["recommended_params"]
    assert rec["leverage"] == 2
    assert rec["global_defaults"]["leverage"] == 2
    assert rec["global_defaults"]["exchange_max_leverage"] == 2
    assert any("AFEEUSDT 上限 2x" in w for w in rec["warnings"])


@pytest.mark.asyncio
async def test_preview_draft_bare_symbol_hyper_alias_and_hl_dex_isolation() -> None:
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    idx = ExchangeOpenGateIndex()
    idx.upsert_rules([
        parse_hyperliquid_open_rule(raw_symbol="INIT", dex="main", is_delisted=False, at_oi_cap=False, now_ms=now_ms, max_leverage=10),
        parse_hyperliquid_open_rule(raw_symbol="xyz:INIT", dex="xyz", is_delisted=False, at_oi_cap=False, now_ms=now_ms, max_leverage=3),
    ])
    # 故意把 HIP-3 xyz:INIT 放在列表前面，验证 buy_hl_dex=None 时不会跨 DEX 串台误命 xyz:INIT
    opp_xyz = _make_opp(symbol="INITUSDT", buy_ex="hyperliquid", sell_ex="bybit", buy_raw="xyz:INIT", sell_raw="INITUSDT", buy_dex="xyz")
    opp_main = _make_opp(symbol="INITUSDT", buy_ex="hyperliquid", sell_ex="bybit", buy_raw="INIT", sell_raw="INITUSDT", buy_dex="main")
    client = SimpleNamespace(list_pairs=AsyncMock(return_value=[]))
    state = SimpleNamespace(
        settings=Settings(astro_dry_run_only=True, mobile_max_leverage=10),
        exchange_open_gate=idx,
        astro_client=client,
        snapshot_store=SimpleNamespace(get_opportunities=lambda: [opp_xyz, opp_main], get_all_markets=lambda: []),
        astro_draft_store=AstroDraftStore(db=None),
    )
    req = _make_request(state)
    body = routes_astro.AstroDraftPreviewRequest(
        symbol="INIT", pair_type="FR", pair_name="INIT-INIT",
        buy_exchange="hyper", sell_exchange="bybit", card_variant="non_gc",
        open_spread_pct=1.2, close_spread_pct=0.2,
        max_trade_usdt=100, min_notional=10, max_notional=20, leverage=5,
    )
    out = await routes_astro.preview_paused_draft(req, body, source="web_session")
    # 匹配的是 main（10x），不得错配 xyz（3x）
    assert out["authoritative_pair"]["leverage"] == "5"
    assert not any("XYZ:INIT" in w for w in out["warnings"])
    assert out["buy_raw_symbol"] is None


@pytest.mark.asyncio
async def test_create_astro_draft_non_string_raw_fields_safe() -> None:
    secret = "unit-test-hmac-secret-non-str"
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    idx = ExchangeOpenGateIndex()
    op, cp, dc = compute_fr_positions("1.2", "0.2", "SPREAD_REVERSION")
    plan_payload: dict[str, object] = {
        "event_id": "corp:NONSTR:AFEE:2026-12-22",
        "revision": 1,
        "pair_type": "FR",
        "pair_name": "AFEE-AFEE",
        "strategy_intent": "SPREAD_REVERSION",
        "buy_exchange": "bybit",
        "buy_raw_symbol": "AFEEUSDT",
        "sell_exchange": "aster",
        "sell_raw_symbol": "AFEEUSDT",
        "open_spread_pct": "1.2",
        "close_spread_pct": "0.2",
        "open_position": op,
        "close_position": cp,
        "status": False,
        "disable_open": True,
        "disable_close": dc,
        "formula_version": FORMULA_VERSION,
        "max_trade_usdt": "100",
        "leverage": "5",
        "min_notional": "10",
        "max_notional": "20",
        "buy_hl_dex": 123,  # 非 str 脏字段
        "sell_hl_dex": None,
        "expires_at_ms": now_ms + 300_000,
    }
    plan_payload["draft_hash"] = compute_draft_hash(plan_payload)
    plan_payload["draft_sig"] = compute_draft_signature(str(plan_payload["draft_hash"]), secret)
    state = SimpleNamespace(
        settings=Settings(astro_draft_hmac_secret=secret),
        exchange_open_gate=idx,
        astro_draft_store=AstroDraftStore(db=None),
    )
    out = await routes_astro.create_astro_draft(routes_astro.AstroDraftCreateRequest(plan=plan_payload), _make_request(state))
    assert out["authoritative_pair"]["leverage"] == "5"

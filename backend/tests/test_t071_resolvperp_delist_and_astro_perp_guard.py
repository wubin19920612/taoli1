"""#T071 专项回归单测：清除 RESOLVPERP_ACE 硬编码后门、武器①-C/同区块流动性与 BBO 底线、
72h 合约级退市时间戳只读硬拦、以及 Astro CEX USDC / *PERP 死卡前置阻断与后缀对齐。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api import routes_astro
from app.core.config import Settings
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.services.astro_card_gate_monitor import (
    AstroCardGateMonitor,
    CrossExSymbolRule,
    _SymbolCacheEntry,
    resolve_crossex_symbol_candidates,
)
from app.services.astro_drafts import (
    build_authoritative_paused_pair,
    build_equivalent_bases,
    classify_route_conflict,
)
from app.services.astro_planner import (
    AstroPairPlanner,
    AstroPlannerConfig,
    _raw_base_name,
    is_unsupported_astro_cex_non_usdt_perp,
)
from app.services.exchange_open_gate import (
    CONTRACT_DELIST_HARD_BLOCK_WINDOW_MS,
    ContractOpenRule,
    ExchangeOpenGateIndex,
    check_cached_route_delist_block,
)
from app.services.huice_v23_shadow import (
    HuiceV23ShadowEvaluator,
    _estimate_pair_depth_u,
    _pick_core_preset_id,
)
from app.services.mobile_summary import Leg
from app.services.semi_param_recommender import recommend_astro_params
from app.services.spread_engine import build_directional_opportunity


def _mkt(
    exchange: str,
    symbol: str,
    bid: float,
    ask: float,
    *,
    raw_symbol: str | None = None,
    market_type: MarketType = MarketType.FUTURE,
    original_quote_currency: str | None = None,
    funding_rate_pct: float | None = 0.01,
    funding_interval_hours: int | None = 8,
    volume_24h_usdt: float | None = 5_000_000.0,
    bid_size: float | None = 50_000.0,
    ask_size: float | None = 50_000.0,
    mark_price: float | None = None,
    index_price: float | None = None,
    premium_index_pct: float | None = None,
    funding_next_time: datetime | None = None,
    dex: str | None = None,
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 30, 0, 18, tzinfo=UTC)
    base = symbol.removesuffix("USDT")
    is_cex_usdc = (
        (original_quote_currency or "").upper() == "USDC"
        and exchange.lower() not in {"hyperliquid", "hl", "lighter", "rh-lighter"}
    )
    return MarketSnapshot(
        symbol=symbol,
        base=base,
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=funding_next_time,
        mark_price=mark_price,
        index_price=index_price,
        premium_index_pct=premium_index_pct,
        timestamp=ts,
        raw_symbol=raw_symbol or symbol,
        original_quote_currency=original_quote_currency,
        quote_conversion_source="Binance public USDCUSDT bookTicker" if is_cex_usdc else None,
        quote_conversion_valid_until=(ts + timedelta(seconds=60)) if is_cex_usdc else None,
        dex=dex,
    )


def _opp(
    *,
    symbol: str = "BTCUSDT",
    buy_exchange: str = "binance",
    buy_raw_symbol: str | None = "BTCUSDT",
    sell_exchange: str = "bybit",
    sell_raw_symbol: str | None = "BTCUSDT",
    buy_market_type: MarketType = MarketType.FUTURE,
    sell_market_type: MarketType = MarketType.FUTURE,
    opp_type: OpportunityType = OpportunityType.FF,
    open_spread_pct: float = 0.85,
    close_spread_pct: float = 0.25,
    now: datetime | None = None,
) -> Opportunity:
    ts = now or datetime(2026, 12, 30, 0, 18, tzinfo=UTC)
    return Opportunity(
        id="opp-t071",
        type=opp_type,
        symbol=symbol,
        buy_exchange=buy_exchange,
        buy_market_type=buy_market_type,
        buy_raw_symbol=buy_raw_symbol,
        sell_exchange=sell_exchange,
        sell_market_type=sell_market_type,
        sell_raw_symbol=sell_raw_symbol,
        open_spread_pct=open_spread_pct,
        close_spread_pct=close_spread_pct,
        fee_adjusted_open_pct=open_spread_pct - 0.1,
        spread_width_pct=0.2,
        buy_bid=99.9,
        buy_ask=100.0,
        sell_bid=100.85,
        sell_ask=100.95,
        buy_volume_24h_usdt=5_000_000.0,
        sell_volume_24h_usdt=5_000_000.0,
        funding_rate_buy_pct=0.01,
        funding_rate_sell_pct=0.02,
        buy_funding_interval_hours=8,
        sell_funding_interval_hours=8,
        risk_labels=[],
        last_seen_at=ts,
    )


def _seed_gc_delist_cache(
    mon: AstroCardGateMonitor,
    *,
    gc_symbol: str,
    delist_time_ms: int,
    exchange_type: str = "BYBIT",
    tag: str = "main",
) -> None:
    rule = CrossExSymbolRule(
        symbol=gc_symbol,
        exchange_type=exchange_type,
        business_type="FUTURE",
        state="live",
        support_cross=True,
        default_leverage=5,
        delist_time_ms=delist_time_ms,
        tag=tag,
    )
    mon._gc_symbol_cache[gc_symbol] = _SymbolCacheEntry(
        fetched_mono=mon._clock(),
        rules_by_tag={tag: rule},
        ever_matched=True,
        consecutive_missing=0,
        last_batch_healthy=True,
    )


def test_t071_resolvperp_zombie_delist_repro_never_emits_s_or_j() -> None:
    """用例①：1:1 复现 2026-12-30 08:18 CST 实盘 RESOLVUSDT -> RESOLVPERP 临退市僵尸盘不再放出 S/J。"""
    now = datetime(2026, 12, 30, 0, 18, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    # 清除 _pick_core_preset_id 对 RESOLVPERP 的硬编码后门
    assert _pick_core_preset_id(
        pair_type="FF",
        sub_track="CROSS_USDC_ZERO_FX",
        open_spread_pct=3.11,
        carry_8h_bp=512.0,
        buy_ex="binance",
        sell_ex="bybit",
        buy_raw="RESOLVUSDT",
        sell_raw="RESOLVPERP",
    ) == "ASTRO_CROSS_VENUE_DUAL_USDC_ZERO_FX_V23"

    # 复现实盘盘口：Binance RESOLVUSDT (USDT) vs Bybit RESOLVPERP (USDC, 32.8k 量, BBO 412bp, 溢价 +5.57%, 买一 35U / 卖一 116U)
    bn_resolv = _mkt(
        "binance",
        "RESOLVUSDT",
        bid=0.00682,
        ask=0.00683,
        raw_symbol="RESOLVUSDT",
        original_quote_currency="USDT",
        funding_rate_pct=0.01,
        funding_interval_hours=4,
        premium_index_pct=0.0009,
        volume_24h_usdt=4_500_000.0,
        bid_size=300_000.0,
        ask_size=300_000.0,
        now=now,
    )
    by_resolv_perp = _mkt(
        "bybit",
        "RESOLVUSDT",
        bid=0.00704,
        ask=0.00733,  # BBO ≈ 403.6bp (> 45bp)
        raw_symbol="RESOLVPERP",
        original_quote_currency="USDC",
        funding_rate_pct=2.56,
        funding_interval_hours=4,
        premium_index_pct=5.5718,
        volume_24h_usdt=32_800.0,
        bid_size=5_000.0,   # 35.2 U
        ask_size=15_867.0,  # 116.3 U
        now=now,
    )
    assert _estimate_pair_depth_u(bn_resolv, by_resolv_perp) == pytest.approx(35.2, abs=0.5)

    open_gate = ExchangeOpenGateIndex()
    open_gate.upsert_rules([
        ContractOpenRule(
            exchange="bybit",
            market_type="future",
            raw_symbol="RESOLVPERP",
            status="Trading",
            trading=True,
            buy_allowed=True,
            sell_allowed=True,
            source="Bybit instruments-info",
            observed_at_ms=now_ms,
            delist_cutoff_ms=now_ms + 5 * 3_600 * 1000,  # 剩 5h
        )
    ])
    gate_mon = AstroCardGateMonitor(SimpleNamespace())
    _seed_gc_delist_cache(
        gate_mon,
        gc_symbol="BYBIT_FUTURE_RESOLV_USDC",
        delist_time_ms=now_ms + 2 * 3_600 * 1000,  # 剩 2h
    )

    ev = HuiceV23ShadowEvaluator(mode="active")
    opp = build_directional_opportunity(bn_resolv, by_resolv_perp, mode="FF", validate_identity=False)
    cmp_res = ev.evaluate_tick(
        opportunities=[opp],
        markets=[bn_resolv, by_resolv_perp],
        legacy_actionable=[],
        legacy_watch=[],
        open_gate_index=open_gate,
        astro_card_gate_monitor=gate_mon,
        now=now,
    )
    assert cmp_res["v23_only_added"] == []
    assert ev.get_active_queue_signals() == []

    # 即便不传入退市缓存、且把量和 BBO 调至极佳，Binance RESOLVUSDT (USDT) 也绝不允许被混入「跨所双USDC」
    bn_clean = _mkt("binance", "RESOLVUSDT", bid=1.0000, ask=1.0002, raw_symbol="RESOLVUSDT", original_quote_currency="USDT", funding_rate_pct=0.0, volume_24h_usdt=10_000_000.0, now=now)
    by_clean_perp = _mkt("bybit", "RESOLVUSDT", bid=1.0060, ask=1.0062, raw_symbol="RESOLVPERP", original_quote_currency="USDC", funding_rate_pct=0.50, volume_24h_usdt=10_000_000.0, now=now)
    weapon_hits = ev._scan_four_new_weapons(
        [bn_clean, by_clean_perp],
        now_utc=now,
        now_s=int(now.timestamp()),
        baseline=None,
        delisting_context=None,
        excluded_exchanges=frozenset(),
    )
    assert not any(h["sub_track"] == "CROSS_USDC_ZERO_FX" for h in weapon_hits)


def test_t071_cross_usdc_weapon_enforces_liq_and_bbo_gates_even_with_high_carry() -> None:
    """用例②：武器①-C 跨所双USDC 遇 BBO>45bp 或量<20万U/缺量时，即使 carry_8h>=25bp 亦被硬拦；顺检武器②/③。"""
    now = datetime(2026, 12, 30, 14, 20, tzinfo=UTC)
    ev = HuiceV23ShadowEvaluator(mode="shadow")
    evergreen_canon = sorted(ev.pools.cross_usdc_evergreen)[0]
    sym = f"{evergreen_canon}USDT"

    def _run_pair(bn_vol: float | None, by_vol: float | None, by_bid: float, by_ask: float, by_fr: float = 0.50):
        bn_c = _mkt(
            "binance", sym, bid=1.0000, ask=1.0002,
            raw_symbol=f"{evergreen_canon}USDC", original_quote_currency="USDC",
            funding_rate_pct=0.0, funding_interval_hours=8,
            volume_24h_usdt=bn_vol, now=now,
        )
        by_c = _mkt(
            "bybit", sym, bid=by_bid, ask=by_ask,
            raw_symbol=f"{evergreen_canon}PERP", original_quote_currency="USDC",
            funding_rate_pct=by_fr, funding_interval_hours=8,
            volume_24h_usdt=by_vol, now=now,
        )
        return ev._scan_four_new_weapons(
            [bn_c, by_c],
            now_utc=now,
            now_s=int(now.timestamp()),
            baseline=None,
            delisting_context=None,
            excluded_exchanges=frozenset(),
        )

    # 1) 健康双 USDC（量>=20万U, BBO<=45bp, carry_8h=+50bp）：正常放行 CROSS_USDC_ZERO_FX
    ok_hits = _run_pair(5_000_000.0, 500_000.0, 1.0040, 1.0044, by_fr=0.50)
    assert len(ok_hits) == 1
    assert ok_hits[0]["sub_track"] == "CROSS_USDC_ZERO_FX"
    assert ok_hits[0]["trigger_mode"] == "CROSS_USDC_ZERO_FX"

    # 2) 单腿 BBO = 50bp (> 45bp)，即使 carry_8h = +120bp 仍硬拦
    wide_bbo_hits = _run_pair(5_000_000.0, 500_000.0, 1.0040, 1.0091, by_fr=1.20)
    assert wide_bbo_hits == []

    # 3) 较薄腿 24h 量 = 180k (< 200k) 或 None，即使 carry_8h = +120bp 仍硬拦
    low_vol_hits = _run_pair(5_000_000.0, 180_000.0, 1.0040, 1.0042, by_fr=1.20)
    assert low_vol_hits == []
    none_vol_hits = _run_pair(5_000_000.0, None, 1.0040, 1.0042, by_fr=1.20)
    assert none_vol_hits == []

    # 4) 顺检武器③（拍前锁息）：单腿 BBO > 45bp 或缺量 None 一律硬拦
    lock_bn_ok = _mkt(
        "binance", "CELRUSDT", 0.02000, 0.02001,
        funding_interval_hours=1, funding_rate_pct=0.05,
        funding_next_time=now + timedelta(minutes=13),
        mark_price=0.02016, index_price=0.02000, premium_index_pct=0.80,
        volume_24h_usdt=12_000_000.0, now=now,
    )
    lock_by_wide = _mkt(
        "bybit", "CELRUSDT", 0.02010, 0.02022,  # BBO ≈ 59.5bp > 45bp
        funding_interval_hours=1, funding_rate_pct=0.95,
        funding_next_time=now + timedelta(minutes=13),
        mark_price=0.02022, index_price=0.02000, premium_index_pct=0.90,
        volume_24h_usdt=12_000_000.0, now=now,
    )
    assert ev._scan_four_new_weapons(
        [lock_bn_ok, lock_by_wide], now_utc=now, now_s=int(now.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    ) == []
    lock_by_none_vol = lock_by_wide.model_copy(update={"ask": 0.02011, "volume_24h_usdt": None})
    assert ev._scan_four_new_weapons(
        [lock_bn_ok, lock_by_none_vol], now_utc=now, now_s=int(now.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    ) == []

    # 5) 顺检武器②（Lighter 0-Fee DEX）：较薄腿量 < 200k 被拦
    lt_thin = _mkt(
        "lighter", "TRUMPUSDT", 10.000, 10.002,
        raw_symbol="TRUMP", original_quote_currency="USDC",
        volume_24h_usdt=150_000.0, bid_size=5000.0, ask_size=5000.0, now=now,
    )
    bn_deep = _mkt(
        "binance", "TRUMPUSDT", 10.042, 10.044,
        raw_symbol="TRUMPUSDT", volume_24h_usdt=30_000_000.0, bid_size=5000.0, ask_size=5000.0, now=now,
    )
    assert ev._scan_four_new_weapons(
        [lt_thin, bn_deep], now_utc=now, now_s=int(now.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    ) == []


def test_t071_contract_delist_72h_window_blocks_v23_and_astro_creation_zero_rest() -> None:
    """用例③：delist_cutoff_ms / delist_time_ms 72h 保护窗同时阻断 v2.3 入队、planner、recommender 与 draft preview（零 REST）。"""
    now = datetime(2026, 12, 30, 14, 20, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    # 先验证 resolve_crossex_symbol_candidates 对 Bybit *PERP 的精准映射
    st, cands, _ = resolve_crossex_symbol_candidates(
        Leg("bybit", MarketType.FUTURE, "RESOLVUSDT", ""),
        _mkt("bybit", "RESOLVUSDT", 0.007, 0.0071, raw_symbol="RESOLVPERP", original_quote_currency="USDC", now=now),
    )
    assert st == "ok" and cands == ["BYBIT_FUTURE_RESOLV_USDC"]

    # A) 仅由 exchange_open_gate 缓存命中（剩 12h <= 72h）
    open_gate_12h = ExchangeOpenGateIndex()
    open_gate_12h.upsert_rules([
        ContractOpenRule(
            exchange="bybit",
            market_type="future",
            raw_symbol="WIFUSDT",
            status="Trading",
            trading=True,
            buy_allowed=True,
            sell_allowed=True,
            source="Bybit instruments-info",
            observed_at_ms=now_ms,
            delist_cutoff_ms=now_ms + 12 * 3_600 * 1000,
        )
    ])

    ev = HuiceV23ShadowEvaluator(mode="shadow")
    wif_bn = _mkt("binance", "WIFUSDT", 1.0000, 1.0002, raw_symbol="WIFUSDT", now=now)
    wif_by = _mkt("bybit", "WIFUSDT", 1.0200, 1.0202, raw_symbol="WIFUSDT", now=now)
    std_blocked = ev._evaluate_standard_pair(
        wif_bn, wif_by,
        now_utc=now, now_s=int(now.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
        open_gate_index=open_gate_12h,
    )
    assert std_blocked["passed"] is False
    assert any(r["code"] == "V23_BLACKLIST_DELIST" for r in std_blocked["rejects"])

    wif_opp = _opp(symbol="WIFUSDT", buy_exchange="binance", buy_raw_symbol="WIFUSDT", sell_exchange="bybit", sell_raw_symbol="WIFUSDT", now=now)
    plan_blocked = AstroPairPlanner().plan(
        wif_opp, now=now, allow_manual_override=True, open_gate_index=open_gate_12h,
    )
    assert plan_blocked.can_submit is False
    assert any("下架/交割" in b for b in plan_blocked.blockers)

    rec_blocked = recommend_astro_params(wif_opp, open_gate_index=open_gate_12h, now=now)
    assert rec_blocked.can_create_paused is False
    assert any("下架/交割" in w for w in rec_blocked.warnings)

    # B) 仅由 astro_card_gate_monitor 缓存命中（剩 24h <= 72h）
    gate_mon_24h = AstroCardGateMonitor(SimpleNamespace())
    _seed_gc_delist_cache(
        gate_mon_24h,
        gc_symbol="BYBIT_FUTURE_WIF_USDT",
        delist_time_ms=now_ms + 24 * 3_600 * 1000,
    )
    std_gc_blocked = ev._evaluate_standard_pair(
        wif_bn, wif_by,
        now_utc=now, now_s=int(now.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
        astro_card_gate_monitor=gate_mon_24h,
    )
    assert std_gc_blocked["passed"] is False
    assert any(r["code"] == "V23_BLACKLIST_DELIST" and "CrossEx" in r["detail"] for r in std_gc_blocked["rejects"])

    plan_gc_blocked = AstroPairPlanner().plan(
        wif_opp, now=now, allow_manual_override=True, astro_card_gate_monitor=gate_mon_24h,
    )
    assert plan_gc_blocked.can_submit is False
    assert any("CrossEx" in b for b in plan_gc_blocked.blockers)

    # 也在武器①-A（同所 UTA）生效：Bybit 1000PEPEPERP 临近退市直接拦截
    pepe_u = _mkt("bybit", "1000PEPEUSDT", 0.010000, 0.010002, raw_symbol="1000PEPEUSDT", now=now)
    pepe_c = _mkt("bybit", "1000PEPEUSDT", 0.010060, 0.010062, raw_symbol="1000PEPEPERP", original_quote_currency="USDC", now=now)
    gate_mon_pepe = AstroCardGateMonitor(SimpleNamespace())
    _seed_gc_delist_cache(
        gate_mon_pepe,
        gc_symbol="BYBIT_FUTURE_1000PEPE_USDC",
        delist_time_ms=now_ms + 10 * 3_600 * 1000,
    )
    assert ev._scan_four_new_weapons(
        [pepe_u, pepe_c], now_utc=now, now_s=int(now.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
        astro_card_gate_monitor=gate_mon_pepe,
    ) == []

    # C) 超出 72h 保护窗（80h）：不误拦
    open_gate_80h = ExchangeOpenGateIndex()
    open_gate_80h.upsert_rules([
        ContractOpenRule(
            exchange="bybit",
            market_type="future",
            raw_symbol="WIFUSDT",
            status="Trading",
            trading=True,
            buy_allowed=True,
            sell_allowed=True,
            source="Bybit instruments-info",
            observed_at_ms=now_ms,
            delist_cutoff_ms=now_ms + CONTRACT_DELIST_HARD_BLOCK_WINDOW_MS + 8 * 3_600 * 1000,
        )
    ])
    blocked_80h, _ = check_cached_route_delist_block(
        buy_exchange="binance", buy_market_type=MarketType.FUTURE, buy_raw_symbol="WIFUSDT",
        sell_exchange="bybit", sell_market_type=MarketType.FUTURE, sell_raw_symbol="WIFUSDT",
        open_gate_index=open_gate_80h, now=now,
    )
    assert blocked_80h is False
    plan_ok = AstroPairPlanner().plan(wif_opp, now=now, open_gate_index=open_gate_80h)
    assert plan_ok.can_submit is True

    # D) preview_paused_draft 与 confirm_paused_draft HTTP 422 阻断临退市合约（零 Astro list_pairs 调用）
    import base64

    api_token = "a" * 64
    valid_totp = base64.b32encode(b"12345678901234567890").decode()
    live_now_ms = int(datetime.now(UTC).timestamp() * 1000)
    open_gate_live = ExchangeOpenGateIndex()
    open_gate_live.upsert_rules([
        ContractOpenRule(
            exchange="bybit",
            market_type="future",
            raw_symbol="WIFUSDT",
            status="Trading",
            trading=True,
            buy_allowed=True,
            sell_allowed=True,
            source="Bybit instruments-info",
            observed_at_ms=live_now_ms,
            delist_cutoff_ms=live_now_ms + 12 * 3_600 * 1000,
        )
    ])
    gate_mon_live = AstroCardGateMonitor(SimpleNamespace())
    _seed_gc_delist_cache(
        gate_mon_live,
        gc_symbol="BYBIT_FUTURE_WIF_USDT",
        delist_time_ms=live_now_ms + 24 * 3_600 * 1000,
    )
    app = FastAPI()
    app.state.settings = Settings(
        environment="test",
        dashboard_password="test-password",
        dashboard_totp_secret=valid_totp,
        dashboard_api_token=api_token,
        dashboard_auth_disabled=False,
    )

    class _FailIfCalledAstroClient:
        async def list_pairs(self) -> list[dict[str, Any]]:
            raise AssertionError("delist blocker should reject before calling Astro list_pairs")

    app.state.astro_client = _FailIfCalledAstroClient()
    app.state.exchange_open_gate = open_gate_live
    app.state.astro_card_gate_monitor = gate_mon_live
    app.include_router(routes_astro.router, prefix="/api")
    client = TestClient(app)
    resp = client.post(
        "/api/astro/drafts/preview",
        headers={"x-api-token": api_token},
        json={
            "symbol": "WIFUSDT",
            "pair_type": "FR",
            "pair_name": "WIF-WIF",
            "buy_exchange": "binance",
            "sell_exchange": "bybit",
            "buy_raw_symbol": "WIFUSDT",
            "sell_raw_symbol": "WIFUSDT",
            "card_variant": "gc",
            "open_spread_pct": 1.2,
            "close_spread_pct": 0.2,
            "max_trade_usdt": 100,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 2,
        },
    )
    assert resp.status_code == 422
    assert "下架/交割" in str(resp.json()["detail"])


def test_t071_astro_planner_and_drafts_block_cex_usdc_perp_dead_cards_and_normalize_suffix() -> None:
    """用例④：阻断 gc-bybit RESOLVPERP / ICNTPERP 与 Binance *USDC 死卡，不误伤 PERPUSDT 与 HL/Lighter，并补齐 PERP 后缀对齐。"""
    # 1) _raw_base_name 无分隔符 PERP 后缀规范化 & 不误伤原生 PERP 代币
    assert _raw_base_name("RESOLVPERP") == "RESOLV"
    assert _raw_base_name("ICNTPERP") == "ICNT"
    assert _raw_base_name("1000PEPEPERP") == "1000PEPE"
    assert _raw_base_name("PERP") == "PERP"
    assert _raw_base_name("PERPUSDT") == "PERP"
    assert _raw_base_name("PERP-USDT-SWAP") == "PERP"
    assert _raw_base_name("BTC-USD-PERP") == "BTC"

    # 2) build_equivalent_bases 对齐历史脏卡 RESOLV-RESOLVPERP / ICNTPERP-ICNT
    eq_resolv = build_equivalent_bases(
        "RESOLV-RESOLVPERP",
        symbol="RESOLVUSDT",
        buy_raw_symbol="RESOLVUSDT",
        sell_raw_symbol="RESOLVPERP",
    )
    assert ("RESOLV", "RESOLV") in eq_resolv
    eq_icnt = build_equivalent_bases(
        "ICNTPERP-ICNT",
        symbol="ICNTUSDT",
        buy_raw_symbol="ICNTPERP",
        sell_raw_symbol="ICNTUSDT",
    )
    assert ("ICNT", "ICNT") in eq_icnt
    conflict = classify_route_conflict(
        [
            {
                "id": "old-dead-1",
                "name": "RESOLV-RESOLVPERP",
                "type": "FR",
                "buyEx": "gc-binance",
                "sellEx": "gc-bybit",
                "status": True,
                "disableOpen": False,
                "aExPosition": "0",
                "bExPosition": "0",
            }
        ],
        {
            "name": "RESOLV-RESOLV",
            "type": "FR",
            "buyEx": "gc-binance",
            "sellEx": "gc-bybit",
        },
        equivalent_bases=eq_resolv,
    )
    assert conflict.action == "BLOCKED_ACTIVE_OR_HOLDING"

    # 3) AstroPairPlanner（含 allow_manual_override=True）全面阻断 CEX USDC / *PERP 死卡
    planner = AstroPairPlanner(AstroPlannerConfig())
    for sym, bex, braw, sex, sraw in (
        ("RESOLVUSDT", "binance", "RESOLVUSDT", "bybit", "RESOLVPERP"),
        ("ICNTUSDT", "bybit", "ICNTPERP", "binance", "ICNTUSDT"),
        ("RESOLVUSDT", "gc-binance", "RESOLVUSDT", "gc-bybit", "RESOLVPERP"),
        ("PEPEUSDT", "binance", "PEPEUSDC", "okx", "PEPE-USDT-SWAP"),
        ("BTCUSDT", "okx", "BTC-USDC-SWAP", "bybit", "BTCUSDT"),
    ):
        opp = _opp(symbol=sym, buy_exchange=bex, buy_raw_symbol=braw, sell_exchange=sex, sell_raw_symbol=sraw)
        plan = planner.plan(opp, allow_manual_override=True)
        assert plan.can_submit is False, f"{bex}:{braw} -> {sex}:{sraw} 应被阻断"
        assert plan.pair is None
        assert any("CEX USDC 永续" in b for b in plan.blockers)

        rec = recommend_astro_params(opp)
        assert rec.can_create_paused is False
        assert any("CEX USDC 永续" in w for w in rec.warnings)

        pair, errs = build_authoritative_paused_pair(
            pair_type="FR",
            pair_name=f"{_raw_base_name(braw)}-{_raw_base_name(sraw)}",
            buy_exchange=bex,
            sell_exchange=sex,
            card_variant="gc",
            open_spread_pct=1.0,
            close_spread_pct=0.2,
            max_trade_usdt=100,
            min_notional=10,
            max_notional=20,
            leverage=2,
            buy_raw_symbol=braw,
            sell_raw_symbol=sraw,
        )
        assert pair is None
        assert any("CEX USDC 永续" in e for e in errs)

    # 4) 正例防误杀：PERPUSDT（Perpetual Protocol）、HL、Lighter 均正常放行
    assert is_unsupported_astro_cex_non_usdt_perp("bybit", MarketType.FUTURE, "PERPUSDT") is False
    assert is_unsupported_astro_cex_non_usdt_perp("okx", MarketType.FUTURE, "PERP-USDT-SWAP") is False
    assert is_unsupported_astro_cex_non_usdt_perp("hyperliquid", MarketType.FUTURE, "BTC", original_quote_currency="USDC") is False
    assert is_unsupported_astro_cex_non_usdt_perp("lighter", MarketType.FUTURE, "TRUMP-USDC", original_quote_currency="USDC") is False

    perp_token_plan = planner.plan(
        _opp(symbol="PERPUSDT", buy_exchange="binance", buy_raw_symbol="PERPUSDT", sell_exchange="bybit", sell_raw_symbol="PERPUSDT")
    )
    assert perp_token_plan.can_submit is True
    assert perp_token_plan.pair is not None and perp_token_plan.pair["name"] == "PERP-PERP"

    hl_plan = planner.plan(
        _opp(symbol="BTCUSDT", buy_exchange="hyperliquid", buy_raw_symbol="BTC", sell_exchange="bybit", sell_raw_symbol="BTCUSDT")
    )
    assert hl_plan.can_submit is True

    lt_plan = planner.plan(
        _opp(symbol="TRUMPUSDT", buy_exchange="lighter", buy_raw_symbol="TRUMP", sell_exchange="binance", sell_raw_symbol="TRUMPUSDT")
    )
    assert lt_plan.can_submit is True

    # 5) preview_paused_draft HTTP 422 拦截 gc-bybit RESOLVPERP 死卡
    import base64

    api_token = "b" * 64
    valid_totp = base64.b32encode(b"12345678901234567890").decode()
    app = FastAPI()
    app.state.settings = Settings(
        environment="test",
        dashboard_password="test-password",
        dashboard_totp_secret=valid_totp,
        dashboard_api_token=api_token,
        dashboard_auth_disabled=False,
    )

    class _NoCallClient:
        async def list_pairs(self) -> list[dict[str, Any]]:
            raise AssertionError("unsupported CEX USDC perp should reject before list_pairs")

    app.state.astro_client = _NoCallClient()
    app.include_router(routes_astro.router, prefix="/api")
    client = TestClient(app)
    r_dead = client.post(
        "/api/astro/drafts/preview",
        headers={"x-api-token": api_token},
        json={
            "symbol": "RESOLVUSDT",
            "pair_type": "FR",
            "pair_name": "RESOLV-RESOLVPERP",
            "buy_exchange": "binance",
            "sell_exchange": "bybit",
            "buy_raw_symbol": "RESOLVUSDT",
            "sell_raw_symbol": "RESOLVPERP",
            "card_variant": "gc",
            "open_spread_pct": 3.11,
            "close_spread_pct": 0.5,
            "max_trade_usdt": 100,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 2,
        },
    )
    assert r_dead.status_code == 422
    assert "CEX USDC 永续" in str(r_dead.json()["detail"])


def test_t071_redteam_hardening_confirm_static_draft_stale_gc_preadd_and_missing_vol() -> None:
    """红队 P1/P2 清零回归：confirm 省略 raw_symbol 二次退市拦截、静态 HMAC 草案拦截、GC 退市超龄失效、主轨单腿缺量与 preadd 过滤。"""
    import base64
    import json
    import time

    from app.models.astro_preadd import AstroPreaddSettings
    from app.services.astro_fr import FORMULA_VERSION, compute_fr_positions
    from app.services.astro_preadd import find_preadd_candidates
    from app.tools.astro_pause_card import compute_draft_hash, compute_draft_signature

    now = datetime(2026, 12, 30, 14, 20, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    # 1) 主轨单腿缺 volume_24h_usdt=None 严禁绕过 20万U 底线或向 Core45 伪造 1_000_000 U
    ev = HuiceV23ShadowEvaluator(mode="shadow")
    bn_ok = _mkt("binance", "WIFUSDT", 1.0000, 1.0002, volume_24h_usdt=10_000_000.0, now=now)
    by_missing_vol = _mkt("bybit", "WIFUSDT", 1.0180, 1.0182, volume_24h_usdt=None, now=now)
    std_missing = ev._evaluate_standard_pair(
        bn_ok, by_missing_vol,
        now_utc=now, now_s=int(now.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert std_missing["passed"] is False
    assert any(r["code"] == "V23_LOW_LIQ" for r in std_missing["rejects"])

    # 2) AstroCardGateMonitor.get_cached_delist_time_ms 单调时钟 >3600s 自动超龄失效（防复牌永久误杀）
    clock_now = [1000.0]
    mon_ttl = AstroCardGateMonitor(SimpleNamespace(), clock=lambda: clock_now[0])
    _seed_gc_delist_cache(
        mon_ttl,
        gc_symbol="BYBIT_FUTURE_WIF_USDT",
        delist_time_ms=now_ms + 2 * 3_600 * 1000,
    )
    assert mon_ttl.get_cached_delist_time_ms("bybit", MarketType.FUTURE, "WIFUSDT")[0] is not None
    clock_now[0] += 3601.0
    assert mon_ttl.get_cached_delist_time_ms("bybit", MarketType.FUTURE, "WIFUSDT") == (None, None)

    # 3) find_preadd_candidates 自动过滤 CEX USDC/*PERP 死卡与 <=72h 临退市盘
    preadd_cfg = AstroPreaddSettings(
        enabled=True,
        exchanges=["binance", "bybit"],
        funding_threshold_pct=0.20,
        premium_threshold_pct=1.0,
        min_volume_24h_usdt=100_000.0,
    )
    bn_resolv = _mkt("binance", "RESOLVUSDT", 1.000, 1.001, raw_symbol="RESOLVUSDT", funding_rate_pct=0.01, now=now)
    by_resolv_perp = _mkt("bybit", "RESOLVUSDT", 1.020, 1.021, raw_symbol="RESOLVPERP", original_quote_currency="USDC", funding_rate_pct=0.80, now=now)
    bn_delist = _mkt("binance", "DOGEUSDT", 0.200, 0.2002, raw_symbol="DOGEUSDT", funding_rate_pct=0.01, now=now)
    by_delist = _mkt("bybit", "DOGEUSDT", 0.205, 0.2052, raw_symbol="DOGEUSDT", funding_rate_pct=0.80, now=now)
    og_preadd = ExchangeOpenGateIndex()
    og_preadd.upsert_rules([
        ContractOpenRule(
            exchange="bybit",
            market_type="future",
            raw_symbol="DOGEUSDT",
            status="Trading",
            trading=True,
            buy_allowed=True,
            sell_allowed=True,
            source="Bybit instruments-info",
            observed_at_ms=now_ms,
            delist_cutoff_ms=now_ms + 6 * 3_600 * 1000,
        )
    ])
    pre_res = find_preadd_candidates(
        [bn_resolv, by_resolv_perp, bn_delist, by_delist],
        preadd_cfg,
        now=now,
        open_gate_index=og_preadd,
    )
    assert pre_res.items == []

    # 4) confirm_paused_draft（省略 raw_symbol 经 snapshot_store 持久化 eff_raw，预览后进入 72h 退市窗）被 422 拦截，零 add_pair
    api_token = "c" * 64
    valid_totp = base64.b32encode(b"12345678901234567890").decode()
    hmac_secret = "t071-test-hmac"
    live_now = datetime.now(UTC)
    live_now_ms = int(live_now.timestamp() * 1000)

    class _FakeAstroClient:
        def __init__(self) -> None:
            self.added: list[dict[str, Any]] = []

        async def list_pairs(self) -> list[dict[str, Any]]:
            return []

        async def add_pair(self, pair: dict[str, Any]) -> dict[str, Any]:
            self.added.append(pair)
            return {"code": 0, "id": "should-not-create"}

    class _StubSnapshotStore:
        def __init__(self, mkts: list[MarketSnapshot]) -> None:
            self._mkts = mkts

        def get_opportunities(self) -> list[Opportunity]:
            return []

        def get_all_markets(self) -> list[MarketSnapshot]:
            return list(self._mkts)

    okx_wif = _mkt("okx", "WIFUSDT", 1.000, 1.001, raw_symbol="WIF-USDT-SWAP", now=live_now)
    by_wif = _mkt("bybit", "WIFUSDT", 1.015, 1.016, raw_symbol="WIFUSDT", now=live_now)
    open_gate_dyn = ExchangeOpenGateIndex()
    fake_cli = _FakeAstroClient()

    app = FastAPI()
    app.state.settings = Settings(
        environment="test",
        dashboard_password="test-password",
        dashboard_totp_secret=valid_totp,
        dashboard_api_token=api_token,
        dashboard_auth_disabled=False,
        astro_draft_ingest_token="draft-ingest-tok",
        astro_draft_hmac_secret=hmac_secret,
        astro_dry_run_only=False,
        astro_manual_card_create=True,
    )
    app.state.astro_client = fake_cli
    app.state.snapshot_store = _StubSnapshotStore([okx_wif, by_wif])
    app.state.exchange_open_gate = open_gate_dyn
    app.include_router(routes_astro.router, prefix="/api")
    client = TestClient(app)

    # 先预览（未显式传 buy_raw_symbol / sell_raw_symbol，且尚未注入退市时间）→ 成功创建草案并持久化真实 eff_*_raw_symbol
    r_prev = client.post(
        "/api/astro/drafts/preview",
        headers={"x-api-token": api_token},
        json={
            "symbol": "WIFUSDT",
            "pair_type": "FR",
            "pair_name": "WIF-WIF",
            "buy_exchange": "okx",
            "sell_exchange": "bybit",
            "card_variant": "gc",
            "open_spread_pct": 1.2,
            "close_spread_pct": 0.2,
            "max_trade_usdt": 100,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 2,
        },
    )
    assert r_prev.status_code == 200, r_prev.text
    draft_body = r_prev.json()
    # 公开 API 契约保持调用方原始省略值为 None，同时内部 plan 持久化 resolved_*_raw_symbol
    assert draft_body["buy_raw_symbol"] is None
    assert draft_body["sell_raw_symbol"] is None

    # 即使 confirm 时 snapshot_store 临时不可用，注入 OKX WIF-USDT-SWAP 距退市 10h 仍能凭内部 resolved_buy_raw_symbol 精准 422 拦下
    app.state.snapshot_store = None
    open_gate_dyn.upsert_rules([
        ContractOpenRule(
            exchange="okx",
            market_type="future",
            raw_symbol="WIF-USDT-SWAP",
            status="live",
            trading=True,
            buy_allowed=True,
            sell_allowed=True,
            source="OKX public instruments",
            observed_at_ms=live_now_ms,
            delist_cutoff_ms=live_now_ms + 10 * 3_600 * 1000,
        )
    ])
    r_conf = client.post(
        f"/api/astro/drafts/{draft_body['draft_id']}/confirm",
        headers={"x-api-token": api_token},
        json={
            "confirm_pair_name": "WIF-WIF",
            "expected_action": "CREATE_PAUSED",
            "no_deadline_confirmed": True,
        },
    )
    assert r_conf.status_code == 422
    assert "下架/交割" in str(r_conf.json()["detail"])
    assert fake_cli.added == []

    # 5) 离线缺快照但 pair_name=RESOLV-RESOLVPERP（省略 raw_symbol）亦被 preview 422 拦下
    app.state.snapshot_store = None
    r_name_only = client.post(
        "/api/astro/drafts/preview",
        headers={"x-api-token": api_token},
        json={
            "symbol": "RESOLVUSDT",
            "pair_type": "FR",
            "pair_name": "RESOLV-RESOLVPERP",
            "buy_exchange": "binance",
            "sell_exchange": "bybit",
            "card_variant": "gc",
            "open_spread_pct": 1.2,
            "close_spread_pct": 0.2,
            "max_trade_usdt": 100,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 2,
        },
    )
    assert r_name_only.status_code == 422
    assert "CEX USDC 永续" in str(r_name_only.json()["detail"])

    # 6) POST /api/astro/drafts 静态 HMAC 草案同时阻断 RESOLVPERP 死卡与 <=72h 退市合约
    def _signed_static_b64(*, pair_name: str, buy_ex: str, buy_raw: str, sell_ex: str, sell_raw: str) -> str:
        op, cp, dc = compute_fr_positions("-2.0", "-8.0", "REVERSE_FUNDING_CAPTURE")
        plan: dict[str, Any] = {
            "event_id": f"evt:{pair_name}",
            "revision": 1,
            "pair_type": "FR",
            "pair_name": pair_name,
            "strategy_intent": "REVERSE_FUNDING_CAPTURE",
            "buy_exchange": buy_ex,
            "buy_raw_symbol": buy_raw,
            "sell_exchange": sell_ex,
            "sell_raw_symbol": sell_raw,
            "open_spread_pct": "-2.0",
            "close_spread_pct": "-8.0",
            "open_position": op,
            "close_position": cp,
            "status": False,
            "disable_open": True,
            "disable_close": dc,
            "formula_version": FORMULA_VERSION,
            "max_trade_usdt": "10",
            "leverage": "1",
            "min_notional": "10",
            "max_notional": "10",
            "buy_hl_dex": None,
            "sell_hl_dex": None,
            "expires_at_ms": int(time.time() * 1000) + 300_000,
        }
        plan["draft_hash"] = compute_draft_hash(plan)
        plan["draft_sig"] = compute_draft_signature(plan["draft_hash"], hmac_secret)
        return base64.urlsafe_b64encode(json.dumps(plan).encode("utf-8")).decode("ascii")

    r_hmac_perp = client.post(
        "/api/astro/drafts",
        headers={"X-Draft-Token": "draft-ingest-tok"},
        json={
            "plan_b64": _signed_static_b64(
                pair_name="RESOLV-RESOLVPERP",
                buy_ex="binance",
                buy_raw="RESOLVUSDT",
                sell_ex="bybit",
                sell_raw="RESOLVPERP",
            )
        },
    )
    assert r_hmac_perp.status_code == 422
    assert "CEX USDC 永续" in str(r_hmac_perp.json()["detail"])

    r_hmac_delist = client.post(
        "/api/astro/drafts",
        headers={"X-Draft-Token": "draft-ingest-tok"},
        json={
            "plan_b64": _signed_static_b64(
                pair_name="WIF-WIF",
                buy_ex="okx",
                buy_raw="WIF-USDT-SWAP",
                sell_ex="bybit",
                sell_raw="WIFUSDT",
            )
        },
    )
    assert r_hmac_delist.status_code == 422
    assert "下架/交割" in str(r_hmac_delist.json()["detail"])

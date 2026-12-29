"""Huice v2.3.0 主干全量升级集成验收单测（覆盖 m01–m09、两层合入、三态开关与本地安全模式零外推）。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.exchanges.binance import BinanceAdapter
from app.exchanges.bybit import BybitAdapter
from app.models.market import MarketSnapshot, MarketType
from app.services.arb_regime_analyzer import RollingPremiumFundingMemory
from app.services.astro_card_gate_monitor import AstroCardGateMonitor
from app.services.guardian_rules import GuardianEvalInput, evaluate_position_guardian
from app.services.huice_v23 import bundle_loader, m01, m02, m03, m04, m05, m06, m07, m08, m09
from app.services.huice_v23_shadow import (
    HuiceV23ShadowEvaluator,
    LEGACY_ENGINE_VERSION,
    V23_ENGINE_VERSION,
)
from app.services.market_sessions import is_tradfi_symbol_session_open
from app.services.semi_signal_engine import SemiSignalDispatcher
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
    volume_24h_usdt: float = 12_000_000.0,
    bid_size: float = 50_000.0,
    ask_size: float = 50_000.0,
    mark_price: float | None = None,
    index_price: float | None = None,
    premium_index_pct: float | None = None,
    funding_next_time: datetime | None = None,
    dex: str | None = None,
    quote_conversion_source: str | None = None,
    quote_conversion_valid_until: datetime | None = None,
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 10, 1, 14, 20, tzinfo=UTC)  # 周四美股 RTH 内、非黑洞分钟
    base = symbol.removesuffix("USDT")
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
        quote_conversion_source=quote_conversion_source,
        quote_conversion_valid_until=quote_conversion_valid_until,
        dex=dex,
    )


def test_all_nine_canonical_modules_selftest_and_bundle_hashes() -> None:
    for mod in (m01, m02, m03, m04, m05, m06, m07, m08, m09):
        assert mod.run_module_selftest() is True
    assert bundle_loader.get_v23_params_hash().startswith("v23-")
    presets = bundle_loader.get_astro_presets()
    cards = presets.get("cards") or {}
    assert len(cards) == 14
    for cid, card in cards.items():
        assert type(card["astro_sdk_leverage_int"]) is int and card["astro_sdk_leverage_int"] >= 1, cid
        assert card["stepClose"] == [], cid


def test_bundle_loader_extract_syms_does_not_pollute_blacklist_with_venues() -> None:
    bundle_loader.get_operational_pools.cache_clear()
    pools = bundle_loader.get_operational_pools()
    for non_asset_venue in (
        "ASTER",
        "BINANCE",
        "BYBIT",
        "OKX",
        "GATE",
        "BITGET",
        "HYPERLIQUID",
    ):
        assert non_asset_venue not in pools.tier_d_blacklist, f"{non_asset_venue} 不应被误吸进 tier_d_blacklist"
    # 实核 asset_operational_lists_v23.json 的 d4.fully_delisted_assets 自身存在真实 asset='LIGHTER'
    # （hyperliquid 已下架的同名币，remaining_active_rows=0），故不在只读交付包中擅自删改
    assert "LIGHTER" in pools.tier_d_blacklist
    for real_blacklisted in ("ASTEROID", "PNUT", "IP", "BB", "STX"):
        assert real_blacklisted in pools.tier_d_blacklist, f"真黑名单标的 {real_blacklisted} 丢失"
    assert "ASTER" in pools.uta_carry_evergreen
    assert "ASTER" in pools.bybit_perp_unlocked_bases
    # 验证通用防御：命中币种主键不再向辅助列表递归，未命中主键的容器也排除 venue/exchange/source/tier/status
    assert bundle_loader._extract_syms(
        {
            "asset": "ASTEROID",
            "delisted_venues": ["aster"],
            "crypto_venues": ["binance", "bybit"],
            "tradfi_venues": ["okx", "lighter"],
            "custom_extra": ["should_ignore"],
        }
    ) == {"ASTEROID"}
    assert bundle_loader._extract_syms(
        {
            "items": [{"symbol": "FOO", "active_venues": ["gate"]}],
            "source_exchanges": ["okx"],
            "tier_list": ["should_ignore"],
            "status_notes": ["should_ignore"],
            "venue_map": {"a": ["lighter"]},
        }
    ) == {"FOO"}


def test_config_safe_defaults_and_mmr_v23() -> None:
    cfg = Settings()
    assert cfg.huice_v23_strategy_mode == "shadow"
    assert cfg.web_astro_est_mmr_pct == 2.5
    assert cfg.enable_s6_pre_hour_snipe is False
    assert cfg.astro_dry_run_only is True
    assert cfg.web_astro_card_control_enabled is False
    assert cfg.semi_auto_push_enabled is False
    assert cfg.feishu_live_send_enabled is False


def test_bybit_perp_and_binance_usdc_parsing_quarantines_hperp_pnut_ip() -> None:
    bybit = BybitAdapter()
    rows = bybit._parse(
        [
            {"symbol": "RESOLVPERP", "bid1Price": "0.200", "ask1Price": "0.201", "turnover24h": "2500000", "fundingRate": "0.0005", "fundingIntervalHour": "4"},
            {"symbol": "1000PEPEPERP", "bid1Price": "0.010", "ask1Price": "0.01001", "turnover24h": "8000000", "fundingRate": "0.0001", "fundingIntervalHour": "8"},
            {"symbol": "HPERP", "bid1Price": "0.1", "ask1Price": "0.101"},
            {"symbol": "PNUTPERP", "bid1Price": "0.2", "ask1Price": "0.201"},
            {"symbol": "IPPERP", "bid1Price": "3.0", "ask1Price": "3.01"},
        ],
        MarketType.FUTURE,
    )
    by_raw = {r.raw_symbol: r for r in rows}
    assert "RESOLVPERP" in by_raw
    assert by_raw["RESOLVPERP"].symbol == "RESOLVUSDT"
    assert by_raw["RESOLVPERP"].original_quote_currency == "USDC"
    assert "1000PEPEPERP" in by_raw
    assert by_raw["1000PEPEPERP"].symbol == "1000PEPEUSDT"
    assert "HPERP" not in by_raw
    assert "PNUTPERP" not in by_raw
    assert "IPPERP" not in by_raw

    bn = BinanceAdapter()
    bn_rows = bn._parse_book_tickers(
        [
            {"symbol": "PEPEUSDC", "bidPrice": "0.01", "askPrice": "0.01001", "bidQty": "1000", "askQty": "1000"},
            {"symbol": "USDTUSDC", "bidPrice": "1.0", "askPrice": "1.0001", "bidQty": "1000", "askQty": "1000"},
            {"symbol": "PNUTUSDC", "bidPrice": "0.2", "askPrice": "0.201", "bidQty": "1000", "askQty": "1000"},
        ],
        MarketType.FUTURE,
    )
    assert [r.raw_symbol for r in bn_rows] == ["PEPEUSDC"]
    assert bn_rows[0].symbol == "PEPEUSDT"
    assert bn_rows[0].original_quote_currency == "USDC"


def test_arb_regime_lighter_interval_decoupled_from_cap() -> None:
    mem = RollingPremiumFundingMemory()
    t0 = datetime(2026, 10, 1, 14, 0, 0, tzinfo=UTC)
    lt1 = _mkt("lighter", "BTCUSDT", 60000.0, 60005.0, funding_interval_hours=1, now=t0)
    lt2 = _mkt("lighter", "BTCUSDT", 60000.0, 60005.0, funding_interval_hours=1, now=t0 + timedelta(seconds=20))
    mem.observe_markets([lt1], now=t0)
    mem.observe_markets([lt2], now=t0 + timedelta(seconds=20))
    ring = next(iter(mem._rings.values()))
    assert ring.confirmed_iv == 1


def test_tradfi_all_8_venues_calendar_2026_07_02_and_krx_tse() -> None:
    # 2026-07-02 18:30 UTC (14:30 NY) 为全日市（修复旧半日市误判）
    ok_jul2, reason_jul2 = is_tradfi_symbol_session_open(
        "NVDAUSDT",
        datetime(2026, 7, 2, 18, 30, tzinfo=UTC),
    )
    assert ok_jul2 is True and reason_jul2 is None
    # 美股盘外强制拦
    ok_off, reason_off = is_tradfi_symbol_session_open(
        "NVDAUSDT",
        datetime(2026, 10, 1, 5, 0, tzinfo=UTC),
    )
    assert ok_off is False and reason_off == "TRADFI_US_RTH_CLOSED"
    # KRX 10:30 KST (01:30 UTC) 开市，TSE 12:00 JST (03:00 UTC) 午休
    assert is_tradfi_symbol_session_open("SKHYNIXUSDT", datetime(2026, 10, 1, 1, 30, tzinfo=UTC))[0] is True
    assert is_tradfi_symbol_session_open("SONYUSDT", datetime(2026, 10, 1, 3, 0, tzinfo=UTC))[0] is False


def test_m07_crossex_409_and_8venue_cliff_in_gate_monitor() -> None:
    # 1) 验证 m07 8 所 20%/25% E 净空悬崖与 CrossEx 409 母池锁
    mon = AstroCardGateMonitor(SimpleNamespace())
    allowed, issues = mon.check_card_open_admission(
        card_id="card-cliff-1",
        wants_auto_open=True,
        card_leverage=2,
        max_trade_usdt=8_500.0,  # 8500 / 30000 = 28.3% > 25% E 悬崖
        buy_exchange="binance",
        sell_exchange="gate",
        pair_type="FF",
        total_equity_u=30_000.0,
    )
    assert allowed is False
    assert any("CLIFF" in str(getattr(i, "code", i)) or "NET_SHORT" in str(getattr(i, "code", i)) or "POOL" in str(getattr(i, "code", i)) for i in issues)

    # 2) 同所 UTA 双稳定币零净空增量放行
    allowed_uta, _ = mon.check_card_open_admission(
        card_id="card-uta-1",
        wants_auto_open=True,
        card_leverage=3,
        max_trade_usdt=1_500.0,
        buy_exchange="bybit",
        sell_exchange="bybit",
        pair_type="FF",
        buy_quote_ccy="USDT",
        sell_quote_ccy="USDC",
        total_equity_u=30_000.0,
    )
    assert allowed_uta is True


def test_m09_guardian_r6_r7_r8_and_12h_delist_rules() -> None:
    now = datetime(2026, 10, 1, 14, 20, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    # 存量永续腿距下架 <= 12h 强制触发 R1-DELIST-12H + R7-MODE3-SLOWLEG + R8-S4-CAP
    out = evaluate_position_guardian(
        GuardianEvalInput(
            card_id="card-v23-1",
            card_name="WIF-FF",
            pair_type="FF",
            ratio_mode=False,
            buy_ex="binance",
            sell_ex="gate",
            symbol_a="WIFUSDT",
            symbol_b="WIFUSDT",
            raw_symbol_a="WIFUSDT",
            raw_symbol_b="WIF_USDT",
            dex_a=None,
            dex_b=None,
            status=True,
            disable_open=False,
            disable_close=False,
            holding=True,
            qty_a=100.0,
            qty_b=-100.0,
            avg_open_a=1.0,
            avg_open_b=1.02,
            leg_a_notional=100.0,
            leg_b_notional=102.0,
            close_spread_now=6.0,
            real_open_spread=2.0,
            open_condition_pct=1.0,
            close_condition_pct=0.1,
            book_width_pct=0.05,
            stale=False,
            snapshot_age_s=1.0,
            now=now,
            funding_interval_h_a=4,
            funding_interval_h_b=1,
            funding_rate_a=0.05,
            funding_rate_b=0.01,
            hours_to_route_perp_delist=6.5,
            opened_at_ms=now_ms - 50 * 3600 * 1000,
            open_signal_strategy="FUNDING_CARRY",
            open_signal_trigger_mode="MODE3_INTERMEDIATE_HARVEST",
            interval_transition_a_phase="ESCALATING",
            interval_transition_a_switch_at_ms=now_ms + 20 * 60 * 1000,
            peak_hourly_net_fr_pct=0.20,
        )
    )
    codes = {e.rule_code for e in out.evidences}
    assert "R1-DELIST-12H" in codes
    assert "R6-MODE2-FADE" in codes
    assert "R7-MODE3-SLOWLEG" in codes
    assert out.fast_pass_red is True

    # 2) 价差回归轨超过 48h 硬顶触发 R8-S4-CAP
    out_s4 = evaluate_position_guardian(
        GuardianEvalInput(
            card_id="card-v23-2",
            card_name="WIF-PULSE",
            pair_type="FF",
            ratio_mode=False,
            buy_ex="binance",
            sell_ex="gate",
            symbol_a="WIFUSDT",
            symbol_b="WIFUSDT",
            raw_symbol_a="WIFUSDT",
            raw_symbol_b="WIF_USDT",
            dex_a=None,
            dex_b=None,
            status=True,
            disable_open=False,
            disable_close=False,
            holding=True,
            qty_a=100.0,
            qty_b=-100.0,
            avg_open_a=1.0,
            avg_open_b=1.02,
            leg_a_notional=100.0,
            leg_b_notional=102.0,
            close_spread_now=6.0,
            real_open_spread=2.0,
            open_condition_pct=1.0,
            close_condition_pct=0.1,
            book_width_pct=0.05,
            stale=False,
            snapshot_age_s=1.0,
            now=now,
            opened_at_ms=now_ms - 50 * 3600 * 1000,
            open_signal_strategy="SPREAD_REVERSION",
            open_signal_trigger_mode="MODE1_PULSE",
        )
    )
    assert "R8-S4-CAP" in {e.rule_code for e in out_s4.evidences}
    assert out_s4.fast_pass_red is True


@pytest.mark.asyncio
async def test_dispatcher_blocks_all_external_pushes_when_push_disabled() -> None:
    fake_repo = AsyncMock()
    dispatcher = SemiSignalDispatcher(
        fake_repo,
        base_url="https://pingdeck.example.invalid",
        hook_token="dummy-token",
        push_enabled=False,
    )
    assert dispatcher.configured is False
    stats = await dispatcher.flush_pending(now_ms=1_793_000_000_000)
    assert stats == {"pushed": 0, "dismissed": 0, "failed": 0}
    fake_repo.list_pending_deliveries.assert_not_awaited()
    ok, retryable, msg = await dispatcher._post_hook({"hello": "world"})
    assert ok is False and retryable is False and "禁止外推" in msg


def test_dual_track_shadow_comparison_three_buckets_and_mode_switching() -> None:
    # 选中周四 14:20 UTC（美股开市内、非黑洞分钟）
    now_ok = datetime(2026, 10, 1, 14, 20, tzinfo=UTC)

    # 1) 旧推·新拦（黑名单 PNUT + 休市 KRX SKHYNIX）
    pnut_bn = _mkt("binance", "PNUTUSDT", 1.000, 1.001, now=now_ok)
    pnut_gt = _mkt("gate", "PNUTUSDT", 1.020, 1.021, now=now_ok)

    # 2) 新旧双命中（WIF 清洁大脉冲：开仓 +1.8%，双腿紧盘高流动性）
    wif_bn = _mkt("binance", "WIFUSDT", 1.0000, 1.0004, now=now_ok)
    wif_gt = _mkt("gate", "WIFUSDT", 1.0190, 1.0195, raw_symbol="WIF_USDT", now=now_ok)

    # 3) 旧漏·v2.3 新增：
    #   3A) Bybit 同所 UTA 双稳定币脉冲 (1000PEPEUSDT vs 1000PEPEPERP, +55bp，带有效实时 FX)
    pepe_u = _mkt("bybit", "1000PEPEUSDT", 0.010000, 0.010003, raw_symbol="1000PEPEUSDT", now=now_ok)
    pepe_c = _mkt(
        "bybit", "1000PEPEUSDT", 0.010058, 0.010061,
        raw_symbol="1000PEPEPERP", original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_valid_until=now_ok + timedelta(seconds=60),
        now=now_ok,
    )
    #   3B) Lighter 0-Fee × Binance 紧盘脉冲 (TRUMP, BBO 2bp, +40bp)
    trump_lt = _mkt(
        "lighter", "TRUMPUSDT", 10.000, 10.002,
        raw_symbol="TRUMP", original_quote_currency="USDC",
        volume_24h_usdt=15_000_000.0, bid_size=5000.0, ask_size=5000.0, now=now_ok,
    )
    trump_bn = _mkt(
        "binance", "TRUMPUSDT", 10.042, 10.044,
        raw_symbol="TRUMPUSDT", volume_24h_usdt=30_000_000.0, bid_size=5000.0, ask_size=5000.0, now=now_ok,
    )
    #   3C) [T-13m] 1h 拍前锁息 (UNPRICED_LOCKED_TWAP)
    lock_bn = _mkt(
        "binance", "CELRUSDT", 0.02000, 0.02001,
        funding_interval_hours=1, funding_rate_pct=0.05,
        funding_next_time=now_ok + timedelta(minutes=13),
        mark_price=0.02016, index_price=0.02000, premium_index_pct=0.80,
        now=now_ok,
    )
    lock_by = _mkt(
        "bybit", "CELRUSDT", 0.02006, 0.02007,
        funding_interval_hours=1, funding_rate_pct=0.95,
        funding_next_time=now_ok + timedelta(minutes=13),
        mark_price=0.02022, index_price=0.02000, premium_index_pct=0.90,
        now=now_ok,
    )

    markets = [pnut_bn, pnut_gt, wif_bn, wif_gt, pepe_u, pepe_c, trump_lt, trump_bn, lock_bn, lock_by]
    opps = [
        build_directional_opportunity(pnut_bn, pnut_gt, mode="FF", validate_identity=False),
        build_directional_opportunity(wif_bn, wif_gt, mode="FF", validate_identity=False),
        build_directional_opportunity(trump_lt, trump_bn, mode="FF", validate_identity=False),
    ]
    legacy_actionable = [
        {
            "signal_id": "leg-pnut",
            "symbol": "PNUTUSDT",
            "pair_type": "FF",
            "strategy_type": "SPREAD_REVERSION",
            "queue_tier": "J",
            "v_star": 0.90,
            "score": 80.0,
            "route": {
                "symbol": "PNUTUSDT", "pair_type": "FF",
                "buy_exchange": "binance", "buy_market_type": "future", "buy_raw_symbol": "PNUTUSDT",
                "sell_exchange": "gate", "sell_market_type": "future", "sell_raw_symbol": "PNUTUSDT",
            },
            "metrics": {"open_spread_pct": 1.88, "h_star": "1h"},
        },
        {
            "signal_id": "leg-wif",
            "symbol": "WIFUSDT",
            "pair_type": "FF",
            "strategy_type": "SPREAD_REVERSION",
            "queue_tier": "S",
            "v_star": 1.10,
            "score": 90.0,
            "route": {
                "symbol": "WIFUSDT", "pair_type": "FF",
                "buy_exchange": "binance", "buy_market_type": "future", "buy_raw_symbol": "WIFUSDT",
                "sell_exchange": "gate", "sell_market_type": "future", "sell_raw_symbol": "WIF_USDT",
            },
            "metrics": {"open_spread_pct": 1.84, "h_star": "1h"},
        },
    ]

    # 模式 1: "shadow" -> 产出完整三类对照
    ev_shadow = HuiceV23ShadowEvaluator(mode="shadow")
    res = ev_shadow.evaluate_tick(
        opportunities=opps,
        markets=markets,
        legacy_actionable=legacy_actionable,
        legacy_watch=[],
        now=now_ok,
    )
    assert res["enabled"] is True and res["mode"] == "shadow"
    assert res["summary"]["legacy_engine_version"] == LEGACY_ENGINE_VERSION
    assert res["summary"]["v23_engine_version"] == V23_ENGINE_VERSION
    assert res["summary"]["bybit_perp_count"] == 1
    assert res["summary"]["lighter_count"] == 1

    # ① 旧推·新拦：PNUT 被 Tier-D 黑名单硬拦
    blocked_syms = {r["symbol"]: r["reject_codes"] for r in res["legacy_only_blocked"]}
    assert "PNUTUSDT" in blocked_syms
    assert "V23_BLACKLIST_DELIST" in blocked_syms["PNUTUSDT"]

    # ② 新旧双命中：WIF 并排对比
    matched_syms = {r["symbol"]: r for r in res["both_matched"]}
    assert "WIFUSDT" in matched_syms
    assert matched_syms["WIFUSDT"]["v23"]["step_close"] == []
    assert type(matched_syms["WIFUSDT"]["v23"]["leverage_int"]) is int

    # ③ 旧漏·v2.3 新增：命中同所 UTA、0-Fee DEX 与拍前锁息
    added_tracks = {r["v23"]["sub_track"] for r in res["v23_only_added"]}
    assert "SAME_EXCHANGE_USDC_PULSE" in added_tracks
    assert "DEX_ZERO_FEE_PULSE" in added_tracks
    assert "UNPRICED_LOCKED_TWAP" in added_tracks
    for row in res["v23_only_added"]:
        assert row["shadow_badge"] == "[v2.3 影子新增]"
        assert row["v23"]["step_close"] == []

    # 模式 2: "active" -> 产出可直接接管主队列的 v2.3 信号
    ev_active = HuiceV23ShadowEvaluator(mode="active")
    ev_active.evaluate_tick(
        opportunities=opps,
        markets=markets,
        legacy_actionable=legacy_actionable,
        legacy_watch=[],
        now=now_ok,
    )
    active_sigs = ev_active.get_active_queue_signals()
    assert len(active_sigs) >= 3
    assert all(s["engine_version"] == V23_ENGINE_VERSION for s in active_sigs)

    # 模式 3: "off" -> 秒级回滚旁路
    ev_off = HuiceV23ShadowEvaluator(mode="off")
    res_off = ev_off.evaluate_tick(
        opportunities=opps,
        markets=markets,
        legacy_actionable=legacy_actionable,
        legacy_watch=[],
        now=now_ok,
    )
    assert res_off["enabled"] is False
    assert ev_off.get_active_queue_signals() == []


def test_redteam_regression_guards_fx_tradfi_offmode_velocity_and_journal_restore() -> None:
    """红队清零回归：6 项 P0/P1/P2 修复专项锁死。"""
    from app.services.astro_card_gate_monitor import infer_leg_quote_ccy
    from app.services.astro_trade_journal import AstroTradeJournalService
    from app.services.market_sessions import is_market_snapshot_tradable
    from app.services.orderbook_validator import OrderBookDepthValidator
    from app.services.semi_signal_engine import SemiSignalEngine

    # 1) infer_leg_quote_ccy 精准识别同所 UTA (USDT vs *PERP/*USDC) 与 HL/Lighter
    assert infer_leg_quote_ccy("bybit", "1000PEPEPERP") == "USDC"
    assert infer_leg_quote_ccy("binance", "BTCUSDC") == "USDC"
    assert infer_leg_quote_ccy("hyperliquid", "BTC") == "USDC"
    assert infer_leg_quote_ccy("bybit", "1000PEPEUSDT") == "USDT"

    # 2) 第一层直接生效：全 8 所 TradFi/KRX/TSE 休市门禁在美股盘外直接拦 NVDA 永续（不破坏底层行情可见性）
    off_hours = datetime(2026, 10, 1, 5, 0, tzinfo=UTC)
    ok_nvda, r_nvda = is_tradfi_symbol_session_open("NVDAUSDT", off_hours)
    assert ok_nvda is False and r_nvda == "TRADFI_US_RTH_CLOSED"

    # 3) mode="off" (include_usdc_perps=False) 完全屏蔽 *PERP / *USDC，且旧引擎隔离同所/非 USDT 永续
    bybit_off = BybitAdapter(include_usdc_perps=False)
    assert bybit_off._parse([{"symbol": "RESOLVPERP", "bid1Price": "0.2", "ask1Price": "0.21"}], MarketType.FUTURE) == []
    bn_off = BinanceAdapter(include_usdc_perps=False)
    assert bn_off._parse_book_tickers([{"symbol": "PEPEUSDC", "bidPrice": "0.01", "askPrice": "0.011", "bidQty": "10", "askQty": "10"}], MarketType.FUTURE) == []
    now_ok = datetime(2026, 10, 1, 14, 20, tzinfo=UTC)
    opp_uta = build_directional_opportunity(
        _mkt("bybit", "PEPEUSDT", 0.01, 0.0101, raw_symbol="PEPEUSDT", now=now_ok),
        _mkt("bybit", "PEPEUSDT", 0.0105, 0.0106, raw_symbol="PEPEPERP", original_quote_currency="USDC", now=now_ok),
        mode="FF", validate_identity=False,
    )
    assert SemiSignalEngine._is_v23_usdc_or_same_ex_opp(opp_uta) is True

    # 4) orderbook_validator 真 USDC 缺 FX 时 fail-closed，HL/Lighter 恒返 1.0
    val = OrderBookDepthValidator([], market_validation=None)
    assert val._resolve_leg_orderbook_fx("hyperliquid", "BTC", now_dt=now_ok) == ("USDC", 1.0, None)
    _, _, fx_err = val._resolve_leg_orderbook_fx("bybit", "RESOLVPERP", now_dt=now_ok)
    assert fx_err is not None and "fail-closed" in fx_err

    # 5) huice_v23_shadow 同拍速率幂等缓存不归零，且未验 FX 的真 USDC 腿被拒
    ev = HuiceV23ShadowEvaluator(mode="shadow")
    cache: dict[str, float] = {}
    t0 = int(now_ok.timestamp())
    assert ev._track_velocity_1m_bp("rk1", 0.20, t0, tick_vel_cache=cache) == 0.0
    cache2: dict[str, float] = {}
    v1 = ev._track_velocity_1m_bp("rk1", 0.45, t0 + 5, tick_vel_cache=cache2)
    v2 = ev._track_velocity_1m_bp("rk1", 0.45, t0 + 5, tick_vel_cache=cache2)
    assert v1 >= 25.0 and v2 == v1
    unverified_perp = _mkt("bybit", "PEPEUSDT", 0.01, 0.0101, raw_symbol="PEPEPERP", original_quote_currency="USDC", now=now_ok)
    assert ev._is_leg_fresh_and_fx_valid(unverified_perp, now_ok)[0] is False

    # 6) AstroTradeJournal._row_to_open_state 跨重启完整恢复 open_snapshot_id / strategy / locked_first_settle_ms
    fake_row = {
        "round_id": "r1", "card_id": "c1", "card_name": "WIF-FF", "pair_type": "FF",
        "buy_ex": "binance", "sell_ex": "gate", "symbol_a": "WIFUSDT", "symbol_b": "WIFUSDT",
        "opened_at_ms": 1700000000000, "open_spread_pct": 1.2, "open_avg_a": 1.0, "open_avg_b": 1.012,
        "last_qty_a": 100.0, "last_qty_b": -100.0, "last_avg_open_a": 1.0, "last_avg_open_b": 1.012,
        "last_notional_usdt": 100.0, "peak_notional_usdt": 100.0,
        "last_unrealized_usdt": 1.0, "max_unrealized_usdt": 2.0, "min_unrealized_usdt": -1.0,
        "open_snapshot_id": 42,
        "open_signal_strategy": "FUNDING_CARRY",
        "open_signal_trigger_mode": "LOCKED_TWAP_4H",
        "open_snapshot_json": '{"baseline_realized_profit": 0.5, "locked_first_settle_ms": 1700003600000}',
    }
    st = AstroTradeJournalService._row_to_open_state(fake_row, now_ms=1700001000000)
    assert st.open_snapshot_id == 42
    assert st.open_signal_strategy == "FUNDING_CARRY"
    assert st.open_signal_trigger_mode == "LOCKED_TWAP_4H"
    assert st.locked_first_settle_ms == 1700003600000


def test_runtime_live_probe_fixes_supervisor_beat_and_dossier_eval_lookup() -> None:
    """回归：1) AstroCardGateMonitor.run_loop 携带 ok 布尔值调用 TaskSupervisor.beat；2) Dossier 优先按已解析 raw_symbol 命中 v2.3 评估。"""
    import asyncio
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.routes_triage import router as triage_router
    from app.core.config import Settings
    from app.models.settings import canonical_triage_route_key
    from app.runtime.supervisor import TaskSupervisor
    from app.services.astro_card_gate_monitor import ASTRO_CARD_GATE_TASK_NAME, AstroCardGateMonitor

    # 1) TaskSupervisor.beat(name, ok) 在 run_loop 中不抛 TypeError
    async def _run_gate_loop_once() -> int:
        sup = TaskSupervisor()
        cfg = Settings(
            astro_card_gate_monitor_enabled=False,
            astro_sdk_base_url="",
            astro_api_key="",
            astro_dry_run_only=True,
        )
        state = SimpleNamespace(settings=cfg, task_supervisor=sup)
        mon = AstroCardGateMonitor(state, settings=cfg)
        stop = asyncio.Event()
        sup.start(ASTRO_CARD_GATE_TASK_NAME, lambda: mon.run_loop(stop), restart=False, critical=False)
        await asyncio.sleep(0.05)
        stop.set()
        await sup.stop()
        await mon.aclose()
        return sup.statuses[ASTRO_CARD_GATE_TASK_NAME].iterations

    iters = asyncio.run(_run_gate_loop_once())
    assert iters >= 1

    # 2) /api/triage/dossier 即使请求未传 buy_raw_symbol / sell_raw_symbol，也能用 dossier["route"] 已解析符号命中 huice_v23_eval
    ev = HuiceV23ShadowEvaluator(mode="shadow")
    full_rk = canonical_triage_route_key(
        symbol="NVDUSDT",
        buy_exchange="okx",
        buy_market_type="future",
        buy_raw_symbol="NVD-USDT-SWAP",
        buy_hl_dex=None,
        sell_exchange="bitget",
        sell_market_type="future",
        sell_raw_symbol="NVDUSDT",
        sell_hl_dex=None,
    )
    ev._put_eval_cache(full_rk, {"passed": False, "rejects": [{"code": "V23_TRADFI_CLOSED", "label": "TradFi/亚太休市"}]})

    class _StubDossierSvc:
        async def build_dossier(self, app_state, spec, **kwargs):
            return {
                "route": {
                    "symbol": "NVDUSDT",
                    "buy_exchange": "okx",
                    "buy_market_type": "future",
                    "buy_raw_symbol": "NVD-USDT-SWAP",
                    "buy_hl_dex": None,
                    "sell_exchange": "bitget",
                    "sell_market_type": "future",
                    "sell_raw_symbol": "NVDUSDT",
                    "sell_hl_dex": None,
                },
                "verdict": {"level": "RED_BLOCKED"},
            }

    app = FastAPI()
    app.include_router(triage_router, prefix="/api")
    app.state.huice_v23_shadow = ev
    app.state.triage_dossier_service = _StubDossierSvc()
    client = TestClient(app)
    resp = client.get(
        "/api/triage/dossier",
        params={
            "symbol": "NVDUSDT",
            "buy_exchange": "okx",
            "sell_exchange": "bitget",
            "buy_market_type": "future",
            "sell_market_type": "future",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["huice_v23_mode"] == "shadow"
    assert body["huice_v23_eval"] is not None
    assert body["huice_v23_eval"]["passed"] is False
    assert body["huice_v23_eval"]["rejects"][0]["code"] == "V23_TRADFI_CLOSED"

    # 3) 移动端 /api/mobile/triage/huice-v23-shadow 与 /api/mobile/triage/dossier 同步透传 v2.3 对照与评估
    from app.api.routes_mobile import router as mobile_router
    from app.core.security import require_session

    app.include_router(mobile_router, prefix="/api")
    app.dependency_overrides[require_session] = lambda: None
    mob_shadow = client.get("/api/mobile/triage/huice-v23-shadow")
    assert mob_shadow.status_code == 200
    assert mob_shadow.json()["mode"] == "shadow"
    mob_dossier = client.get(
        "/api/mobile/triage/dossier",
        params={
            "symbol": "NVDUSDT",
            "buy_exchange": "okx",
            "sell_exchange": "bitget",
            "buy_market_type": "future",
            "sell_market_type": "future",
        },
    )
    assert mob_dossier.status_code == 200
    mob_body = mob_dossier.json()
    assert mob_body["huice_v23_mode"] == "shadow"
    assert mob_body["huice_v23_eval"]["rejects"][0]["code"] == "V23_TRADFI_CLOSED"


def test_plan_a_tradfi_soft_warning_category_split_velocity_sf_neg_and_uta_carry() -> None:
    """方案 A 专项回归：大宗/亚太分类精准拆分、盘外改黄标不硬杀、5s 微抖不误爆毒单、禁负息 SF 召回、释放 O 观察与同所 UTA 动态吃息。"""
    # 周一 01:35 UTC = 10:35 KST (KRX 开盘 / CME 24x5 开盘 / 美东周日 20:35 美股休市)
    mon_asia = datetime(2026, 12, 28, 1, 35, tzinfo=UTC)
    sat_closed = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    # 1) 分类精准拆分：贵金属 24x5 / 韩股 SMSN,SKDD,SKHY / 误标加密 PUMP,ZEC 均不再被当成美股周末休市
    assert is_tradfi_symbol_session_open("XAUUSDT", mon_asia) == (True, None)
    assert is_tradfi_symbol_session_open("XAUUSDT", sat_closed)[0] is False
    assert is_tradfi_symbol_session_open("SMSNUSDT", mon_asia) == (True, None)
    assert is_tradfi_symbol_session_open("SKDDUSDT", mon_asia) == (True, None)
    assert is_tradfi_symbol_session_open("SKHYUSDT", mon_asia) == (True, None)
    assert is_tradfi_symbol_session_open("PUMPUSDT", sat_closed) == (True, None)
    assert is_tradfi_symbol_session_open("ZECUSDT", sat_closed) == (True, None)
    assert is_tradfi_symbol_session_open("NVDUSDT", mon_asia)[0] is False

    ev = HuiceV23ShadowEvaluator(mode="shadow")

    # 2) 5s 内 1.5bp 微小抖动不再按 ×12 放大为 18bp/m 误触发 V23_TOXIC_VEL；真实 25bp 跳变仍触发
    t0 = int(mon_asia.timestamp())
    assert ev._track_velocity_1m_bp("jitter-rk", 1.00, t0) == 0.0
    v_jitter = ev._track_velocity_1m_bp("jitter-rk", 1.015, t0 + 5)
    assert v_jitter < 5.0

    # 3) 美股盘外 NVDUSDT（强价差 + 高流动）改挂 [盘外休市] 软警告、不硬拦截
    nvd_bb = _mkt("bybit", "NVDUSDT", 10.000, 10.002, funding_rate_pct=-0.20, now=mon_asia)
    nvd_bg = _mkt("bitget", "NVDUSDT", 10.220, 10.222, funding_rate_pct=0.05, now=mon_asia)
    nvd_res = ev._evaluate_standard_pair(
        nvd_bb, nvd_bg, now_utc=mon_asia, now_s=t0, baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert nvd_res["passed"] is True
    assert nvd_res["tradfi_offhours"] is True
    assert any(w["code"] == "V23_TRADFI_OFFHOURS" and w["label"] == "盘外休市" for w in nvd_res["soft_warnings"])

    # 4) SF 现合负资费（RUNE 8h息 -20bp, open=1.25%）不再走 Core45 降阈召回
    rune_spot = _mkt("binance", "RUNEUSDT", 1.000, 1.001, market_type=MarketType.SPOT, now=mon_asia)
    rune_perp = _mkt("bybit", "RUNEUSDT", 1.0135, 1.0145, funding_rate_pct=-0.20, funding_interval_hours=8, now=mon_asia)
    rune_res = ev._evaluate_standard_pair(
        rune_spot, rune_perp, now_utc=mon_asia, now_s=t0, baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert rune_res["passed"] is False
    assert rune_res["recalled_by"] is None

    # 5) 正息 FF（V* 落在 0.55%~0.80%）作为 O 观察档呈现，不再误丢进新拦
    o_bn = _mkt("binance", "ARBUSDT", 1.0000, 1.0002, funding_rate_pct=-0.04, funding_interval_hours=8, now=mon_asia)
    o_by = _mkt("bybit", "ARBUSDT", 1.0092, 1.0094, funding_rate_pct=0.04, funding_interval_hours=8, now=mon_asia)
    o_res = ev._evaluate_standard_pair(
        o_bn, o_by, now_utc=mon_asia, now_s=t0, baseline=None, delisting_context=None, excluded_exchanges=frozenset(), allow_core45_recall=False,
    )
    assert o_res["passed"] is True and o_res["tier"] == "O"

    # 6) Bybit 同所 UTA 吃息（MM_UTA）：严控质量，封杀低息鸡肋单 (+4bp/8h)，放行真高息 (+30bp/8h, >=10万U, V*>=0.30%)
    uni_u = _mkt("bybit", "UNIUSDT", 10.0, 10.004, raw_symbol="UNIUSDT", funding_rate_pct=0.0, funding_interval_hours=8, volume_24h_usdt=3_000_000.0, now=mon_asia)
    uni_c = _mkt(
        "bybit", "UNIUSDT", 10.010, 10.014, raw_symbol="UNIPERP",
        original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_valid_until=mon_asia + timedelta(seconds=60),
        funding_rate_pct=0.04, funding_interval_hours=8, volume_24h_usdt=176_000.0, now=mon_asia,
    )
    xmr_u = _mkt("bybit", "XMRUSDT", 200.0, 200.05, raw_symbol="XMRUSDT", funding_rate_pct=0.0, funding_interval_hours=8, volume_24h_usdt=3_000_000.0, now=mon_asia)
    xmr_c = _mkt(
        "bybit", "XMRUSDT", 200.06, 200.11, raw_symbol="XMRPERP",
        original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_valid_until=mon_asia + timedelta(seconds=60),
        funding_rate_pct=0.30, funding_interval_hours=8, volume_24h_usdt=250_000.0, now=mon_asia,
    )
    hits = ev._scan_four_new_weapons(
        [uni_u, uni_c, xmr_u, xmr_c], now_utc=mon_asia, now_s=t0, baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert not any(h["symbol"] == "UNIUSDT" for h in hits)
    xmr_hit = next((h for h in hits if h["symbol"] == "XMRUSDT" and h["sub_track"] == "SAME_EXCHANGE_USDC_CARRY"), None)
    assert xmr_hit is not None and xmr_hit["v_star"] >= 0.30


def test_option2_live_funding_projection_carry_p50_reset_soft_warning_and_uta_purge() -> None:
    """选项 2 专项回归：整点软提醒不砸负 V*、接入实时溢价资费预测、不以 |P50| 误杀顺风 Carry、room>=0 保底与垃圾 UTA 封杀。"""
    t_top = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)   # 12:00 KST 整点防踩踏窗 (:00)
    t_norm = datetime(2026, 12, 28, 3, 10, tzinfo=UTC) # 12:10 KST 常态

    class _StubBaseline:
        def __init__(self, p50: float, samples: int = 50, span: float = 1440.0) -> None:
            self._p50 = p50
            self._samples = samples
            self._span = span

        def stats(self, key: str, current_spread_pct: float = 0.0, now_s: int = 0):
            class _S:
                pass
            s = _S()
            s.p50 = self._p50
            s.sample_count = self._samples
            s.span_minutes = self._span
            s.new_listing_no_baseline = False
            return s

    ev = HuiceV23ShadowEvaluator(mode="shadow")

    # 1) 整点 :00 仅挂「整点防踩踏」软提示，不硬拦截、不向常态 V* 注入临时负惩罚（且高息 NVD 不被 P50+0.18 双重折损砸死）
    nvd_bb_top = _mkt("bybit", "NVDUSDT", 99.80, 100.00, funding_rate_pct=-2.00, funding_interval_hours=8, volume_24h_usdt=1_013_000.0, now=t_top)
    nvd_bg_top = _mkt("bitget", "NVDUSDT", 103.28, 103.48, funding_rate_pct=0.02, funding_interval_hours=8, volume_24h_usdt=1_013_000.0, now=t_top)
    res_top = ev._evaluate_standard_pair(
        nvd_bb_top, nvd_bg_top, now_utc=t_top, now_s=int(t_top.timestamp()),
        baseline=_StubBaseline(2.69), delisting_context=None, excluded_exchanges=frozenset(),
    )
    nvd_bb_norm = _mkt("bybit", "NVDUSDT", 99.80, 100.00, funding_rate_pct=-2.00, funding_interval_hours=8, volume_24h_usdt=1_013_000.0, now=t_norm)
    nvd_bg_norm = _mkt("bitget", "NVDUSDT", 103.28, 103.48, funding_rate_pct=0.02, funding_interval_hours=8, volume_24h_usdt=1_013_000.0, now=t_norm)
    res_norm = ev._evaluate_standard_pair(
        nvd_bb_norm, nvd_bg_norm, now_utc=t_norm, now_s=int(t_norm.timestamp()),
        baseline=_StubBaseline(2.69), delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert res_top["passed"] is True and res_top["tier"] == "S"
    assert res_top["reset_blackout"] is True
    assert any(w["code"] == "V23_RESET_BLACKOUT" and w["label"] == "整点防踩踏" for w in res_top["soft_warnings"])
    assert res_top["tradfi_offhours"] is True
    assert abs(res_top["v_star"] - res_norm["v_star"]) < 0.05  # 整点不再砸负 V*

    # 2) 接入 project_leg_funding 实时溢价预测：当静态 funding_rate 偏小但实时 premium_index 大幅偏离时，carry_8h_bp 如实反映实时预测
    koru_hl = _mkt(
        "hyperliquid", "KORUUSDT", 100.00, 100.02, raw_symbol="xyz:KORU", dex="xyz",
        funding_rate_pct=-0.02, funding_interval_hours=1, premium_index_pct=-1.20,
        volume_24h_usdt=25_000_000.0, now=t_norm,
    )
    koru_bg = _mkt(
        "bitget", "KORUUSDT", 101.62, 101.64, raw_symbol="KORUUSDT",
        funding_rate_pct=0.01, funding_interval_hours=8, premium_index_pct=0.02,
        volume_24h_usdt=25_000_000.0, now=t_norm,
    )
    koru_res = ev._evaluate_standard_pair(
        koru_hl, koru_bg, now_utc=t_norm, now_s=int(t_norm.timestamp()),
        baseline=_StubBaseline(1.38), delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert koru_res["carry_8h_bp"] > 50.0  # 远大于静态 16bp
    assert koru_res["passed"] is True
    # 图 2 同款双腿实时展示字段完整透出（含 HL 4% 协议默认封顶与卖-买溢价/费率差）
    assert koru_res["buy_premium_pct"] == pytest.approx(-1.20, abs=1e-4)
    assert koru_res["sell_premium_pct"] == pytest.approx(0.02, abs=1e-4)
    assert koru_res["premium_diff_pct"] == pytest.approx(1.22, abs=1e-4)
    assert koru_res["buy_funding_rate_pct"] == pytest.approx(-0.02, abs=1e-4)
    assert koru_res["buy_funding_interval_hours"] == 1
    assert koru_res["buy_funding_cap_pct"] == 4.0
    assert koru_res["sell_funding_rate_pct"] == pytest.approx(0.01, abs=1e-4)
    assert koru_res["sell_funding_interval_hours"] == 8
    assert koru_res["funding_diff_pct"] == pytest.approx(0.03, abs=1e-4)

    # 边界保护：NaN/小数周期、非对称/脏 floor、funding_next_rate_pct 回落与缺行情 blocked 缓存回填
    from app.services.huice_v23_shadow import _leg_display_metrics, _leg_funding_bounds, _normalize_interval_hours

    assert _normalize_interval_hours(float("nan")) is None
    assert _normalize_interval_hours(True) is None
    assert _normalize_interval_hours(0.5) == 0.5
    assert _normalize_interval_hours(4.0) == 4
    asym_floor_leg = _mkt("bybit", "SUIUSDT", 2.0, 2.01, funding_rate_pct=None, now=t_norm).model_copy(
        update={"funding_next_rate_pct": -0.08, "funding_cap_pct": None, "funding_floor_pct": -1.5}
    )
    dirty_floor_leg = _mkt("binance", "SUIUSDT", 2.02, 2.03, funding_rate_pct=0.04, now=t_norm).model_copy(
        update={"funding_cap_pct": 0.75, "funding_floor_pct": 0.0}
    )
    assert _leg_funding_bounds(asym_floor_leg) == (1.5, -1.5)
    assert _leg_funding_bounds(dirty_floor_leg) == (0.75, -0.75)
    dm = _leg_display_metrics(asym_floor_leg, dirty_floor_leg)
    assert dm["buy_funding_rate_pct"] == pytest.approx(-0.08, abs=1e-4)
    assert dm["funding_diff_pct"] == pytest.approx(0.12, abs=1e-4)

    miss_cmp = ev.evaluate_tick(
        opportunities=[],
        markets=[],
        legacy_actionable=[{
            "signal_id": "leg-miss",
            "symbol": "OPUSDT",
            "pair_type": "FF",
            "strategy_type": "SPREAD_REVERSION",
            "queue_tier": "J",
            "v_star": 0.50,
            "route": {
                "symbol": "OPUSDT", "pair_type": "FF",
                "buy_exchange": "bybit", "buy_market_type": "future", "buy_raw_symbol": "OPUSDT",
                "sell_exchange": "binance", "sell_market_type": "future", "sell_raw_symbol": "OPUSDT",
            },
            "metrics": {
                "open_spread_pct": 0.65, "close_spread_pct": 0.70,
                "buy_premium_pct": -0.30, "sell_premium_pct": 0.25, "premium_diff_pct": 0.55,
                "buy_funding_rate_pct": -0.05, "sell_funding_rate_pct": 0.03, "funding_diff_pct": 0.08,
                "volume_24h_usdt": 1_200_000.0,
            },
        }],
        legacy_watch=[],
        now=t_norm,
    )
    miss_row = next(r for r in miss_cmp["legacy_only_blocked"] if r["symbol"] == "OPUSDT")
    assert miss_row["v23"]["close_spread_pct"] == pytest.approx(0.70, abs=1e-4)
    assert miss_row["v23"]["premium_diff_pct"] == pytest.approx(0.55, abs=1e-4)
    assert ev.lookup_route_eval(miss_row["route_key"]) is not None

    # 3) 顺风 Carry 不再被 |P50| > 0.45% 误杀，且正开仓 Carry 低于 P50 时 room>=0 不倒扣成负数
    magma_bb = _mkt("bybit", "MAGMAUSDT", 99.97, 100.00, funding_rate_pct=-0.064, funding_interval_hours=4, volume_24h_usdt=153_000_000.0, now=t_top)
    magma_bn = _mkt("binance", "MAGMAUSDT", 100.58, 100.61, funding_rate_pct=0.054, funding_interval_hours=4, volume_24h_usdt=153_000_000.0, now=t_top)
    magma_res = ev._evaluate_standard_pair(
        magma_bb, magma_bn, now_utc=t_top, now_s=int(t_top.timestamp()),
        baseline=_StubBaseline(0.542), delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert "V23_ANCHOR_DRIFT" not in [r["code"] for r in magma_res["rejects"]]
    assert "V23_RESET_BLACKOUT" not in [r["code"] for r in magma_res["rejects"]]
    assert magma_res["h_star"] in ("4h", "8h")  # 顺风 4h 吃息不被 D1 1h 锁死

    skdd_bb = _mkt("bybit", "SKDDUSDT", 99.92, 100.00, funding_rate_pct=-0.65, funding_interval_hours=8, volume_24h_usdt=220_000.0, now=t_norm)
    skdd_bg = _mkt("bitget", "SKDDUSDT", 100.24, 100.32, funding_rate_pct=0.11, funding_interval_hours=8, volume_24h_usdt=220_000.0, now=t_norm)
    skdd_res = ev._evaluate_standard_pair(
        skdd_bb, skdd_bg, now_utc=t_norm, now_s=int(t_norm.timestamp()),
        baseline=_StubBaseline(0.58), delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert skdd_res["v_star"] > 0.0  # room>=0 保底，不再因 open<p50 倒扣成负

    # 4) 逆风漂移单（RUNE SF 负资费 + |P50|=1.22%）仍被 V23_ANCHOR_DRIFT 严格拦截
    rune_s = _mkt("binance", "RUNEUSDT", 100.00, 100.05, market_type=MarketType.SPOT, volume_24h_usdt=10_000_000.0, now=t_norm)
    rune_f = _mkt("bybit", "RUNEUSDT", 101.25, 101.30, funding_rate_pct=-0.20, funding_interval_hours=8, volume_24h_usdt=10_000_000.0, now=t_norm)
    rune_res = ev._evaluate_standard_pair(
        rune_s, rune_f, now_utc=t_norm, now_s=int(t_norm.timestamp()),
        baseline=_StubBaseline(1.22), delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert rune_res["passed"] is False
    assert "V23_ANCHOR_DRIFT" in [r["code"] for r in rune_res["rejects"]]

    # 5) 垃圾 UTA（低息 +3.7bp/8h 或薄量 <10万U）与缺资费腿全部封杀
    aave_u = _mkt("bybit", "AAVEUSDT", 150.0, 150.05, raw_symbol="AAVEUSDT", funding_rate_pct=0.0, funding_interval_hours=8, volume_24h_usdt=5_000_000.0, now=t_norm)
    aave_c = _mkt(
        "bybit", "AAVEUSDT", 150.08, 150.13, raw_symbol="AAVEPERP",
        original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_valid_until=t_norm + timedelta(seconds=60),
        funding_rate_pct=0.037, funding_interval_hours=8, volume_24h_usdt=68_000.0, now=t_norm,
    )
    missing_fr_c = _mkt(
        "bybit", "LINKUSDT", 20.0, 20.01, raw_symbol="LINKPERP",
        original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_valid_until=t_norm + timedelta(seconds=60),
        funding_rate_pct=None, funding_interval_hours=8, volume_24h_usdt=500_000.0, now=t_norm,
    )
    link_u = _mkt("bybit", "LINKUSDT", 20.0, 20.01, raw_symbol="LINKUSDT", funding_rate_pct=-0.40, funding_interval_hours=8, volume_24h_usdt=5_000_000.0, now=t_norm)
    trash_hits = ev._scan_four_new_weapons(
        [aave_u, aave_c, link_u, missing_fr_c], now_utc=t_norm, now_s=int(t_norm.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert trash_hits == []

    # 6) 红队 P1/P2 清零回归：
    # 6A) 缺资费永续腿绝不伪造高息，且缺资费 SF 禁用 Core45 召回
    mf_buy = _mkt("bybit", "SOLUSDT", 100.0, 100.02, funding_rate_pct=-0.50, funding_interval_hours=8, now=t_norm)
    mf_sell = _mkt("binance", "SOLUSDT", 100.50, 100.52, funding_rate_pct=None, funding_interval_hours=8, now=t_norm)
    mf_res = ev._evaluate_standard_pair(
        mf_buy, mf_sell, now_utc=t_norm, now_s=int(t_norm.timestamp()),
        baseline=_StubBaseline(0.60), delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert mf_res["carry_8h_bp"] <= 0.0
    assert "V23_ANCHOR_DRIFT" in [r["code"] for r in mf_res["rejects"]]

    sf_spot = _mkt("binance", "APTUSDT", 10.0, 10.01, market_type=MarketType.SPOT, now=t_norm)
    sf_perp_missing = _mkt("bybit", "APTUSDT", 10.12, 10.13, funding_rate_pct=None, funding_interval_hours=8, now=t_norm)
    sf_mf = ev._evaluate_standard_pair(
        sf_spot, sf_perp_missing, now_utc=t_norm, now_s=int(t_norm.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert sf_mf["recalled_by"] is None

    # 6B) 深度负价差开仓 (-1.99%，紧盘) 严禁乘以 alpha=0.05 缩水成 -0.10% 误放行
    neg_b = _mkt("bybit", "DOGEUSDT", 1.0199, 1.0200, funding_rate_pct=-1.50, funding_interval_hours=8, funding_next_time=t_norm + timedelta(minutes=10), now=t_norm)
    neg_s = _mkt("binance", "DOGEUSDT", 0.9999, 1.0000, funding_rate_pct=0.0, funding_interval_hours=8, funding_next_time=t_norm + timedelta(minutes=10), now=t_norm)
    neg_res = ev._evaluate_standard_pair(
        neg_b, neg_s, now_utc=t_norm, now_s=int(t_norm.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert neg_res["passed"] is False and neg_res["v_star"] < 0.0 and neg_res["v_by_horizon"]["15m"] < -1.0

    # 6C) 整点滚期时钟微偏（一侧提前 20s 滚到 +8h20s）不伪造单边 +200bp，且 :00:05 4h/8h Binance 仍亮整点防踩踏
    t_roll = datetime(2026, 12, 28, 7, 59, 50, tzinfo=UTC)
    r_b = _mkt("bybit", "ETHUSDT", 3000.0, 3000.5, funding_rate_pct=-2.00, funding_interval_hours=8, funding_next_time=t_roll + timedelta(hours=8, seconds=20), now=t_roll)
    r_s = _mkt("binance", "ETHUSDT", 3001.0, 3001.5, funding_rate_pct=-2.00, funding_interval_hours=8, funding_next_time=t_roll + timedelta(seconds=10), now=t_roll)
    r_res = ev._evaluate_standard_pair(
        r_b, r_s, now_utc=t_roll, now_s=int(t_roll.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert abs(r_res["carry_8h_bp"]) < 1.0

    t_after = datetime(2026, 12, 28, 8, 0, 5, tzinfo=UTC)
    bn_a = _mkt("binance", "BTCUSDT", 90000.0, 90005.0, funding_rate_pct=-0.05, funding_interval_hours=8, funding_next_time=t_after + timedelta(hours=7, minutes=59, seconds=55), now=t_after)
    bn_b = _mkt("hyperliquid", "BTCUSDT", 91200.0, 91205.0, funding_rate_pct=0.05, funding_interval_hours=8, funding_next_time=t_after + timedelta(hours=7, minutes=59, seconds=55), now=t_after)
    after_res = ev._evaluate_standard_pair(
        bn_a, bn_b, now_utc=t_after, now_s=int(t_after.timestamp()),
        baseline=None, delisting_context=None, excluded_exchanges=frozenset(),
    )
    assert after_res["reset_blackout"] is True
    active_sig = ev._to_active_signal_dict(after_res, now_ms=int(t_after.timestamp() * 1000))
    assert active_sig["metrics"]["reset_blackout"] is True
    assert any(d["code"] == "V23_RESET_BLACKOUT" for d in active_sig["defects"])

    # 6D) UTA 单腿缺成交额 (volume_24h_usdt=None) 严禁绕过 10万U 门禁
    mv_u = _mkt("bybit", "ADAUSDT", 1.0, 1.0002, raw_symbol="ADAUSDT", funding_rate_pct=0.0, funding_interval_hours=8, volume_24h_usdt=5_000_000.0, now=t_norm)
    mv_c = _mkt(
        "bybit", "ADAUSDT", 1.0003, 1.0005, raw_symbol="ADAPERP",
        original_quote_currency="USDC",
        quote_conversion_source="Binance public USDCUSDT bookTicker",
        quote_conversion_valid_until=t_norm + timedelta(seconds=60),
        funding_rate_pct=0.35, funding_interval_hours=8, volume_24h_usdt=500_000.0, now=t_norm,
    ).model_copy(update={"volume_24h_usdt": None})
    assert ev._scan_four_new_weapons([mv_u, mv_c], now_utc=t_norm, now_s=int(t_norm.timestamp()), baseline=None, delisting_context=None, excluded_exchanges=frozenset()) == []

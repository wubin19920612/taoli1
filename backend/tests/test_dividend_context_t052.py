"""#T052 专项回归测试：TradFi 股票/ETF 派息防雷闭环 + 无公告疑似派息抢跑 + 双队列拦截 + Event-Intel 健康字段。"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.announcement import AnnouncementKind, ExchangeAnnouncement
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import FeeSettings, RiskSettings
from app.services.announcements import infer_symbols
from app.services.dividend_context import (
    DIVIDEND_FLAG_CODE,
    DIVIDEND_PREPRICE_FLAG_CODE,
    DividendContextIndex,
    extract_corp_action_symbols,
    is_dividend_or_corp_action_text,
)
from app.services.event_intel_context import EventIntelContextReader, _normalize_asset_base
from app.services.huice_v23_shadow import HuiceV23ShadowEvaluator
from app.services.semi_signal_engine import RollingSpreadBaseline, SemiSignalEngine
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


def _mk_ann(
    *,
    exchange: str,
    title: str,
    published_at: datetime,
    symbols: list[str] | None = None,
    event_time: datetime | None = None,
    summary: str | None = None,
    kind: AnnouncementKind = AnnouncementKind.OTHER,
    ann_id: str = "ann-1",
) -> ExchangeAnnouncement:
    return ExchangeAnnouncement(
        id=ann_id,
        exchange=exchange,
        announcement_id=ann_id,
        kind=kind,
        title=title,
        url=f"https://example.com/{ann_id}",
        source=exchange,
        symbols=symbols or [],
        event_time=event_time,
        summary=summary,
        published_at=published_at,
        fetched_at=published_at,
    )


def _mk_market(
    *,
    exchange: str,
    symbol: str,
    raw_symbol: str,
    bid: float,
    ask: float,
    premium_pct: float | None,
    funding_rate_pct: float | None,
    interval_hours: int = 8,
    vol_24h: float = 5_000_000.0,
    dex: str | None = None,
    mark_price: float | None = None,
    index_price: float | None = None,
    now: datetime,
    market_type: MarketType = MarketType.FUTURE,
) -> MarketSnapshot:
    mid = (bid + ask) * 0.5
    quote = "USDC" if exchange in {"hyperliquid", "lighter"} else "USDT"
    base = symbol.upper().removesuffix("USDT").removesuffix("USDC")
    return MarketSnapshot(
        exchange=exchange,
        market_type=market_type,
        symbol=symbol,
        raw_symbol=raw_symbol,
        base=base,
        quote=quote,
        dex=dex,
        bid=bid,
        ask=ask,
        bid_size=500.0,
        ask_size=500.0,
        last=mid,
        mark_price=mark_price if mark_price is not None else mid,
        index_price=index_price if index_price is not None else mid,
        premium_index_pct=premium_pct,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=interval_hours,
        volume_24h_usdt=vol_24h,
        next_funding_time=now + timedelta(hours=1),
        timestamp=now,
        received_at=now,
        original_quote_currency=quote,
    )


def _mk_opp(b_mkt: MarketSnapshot, s_mkt: MarketSnapshot, now: datetime) -> Opportunity:
    open_pct = (s_mkt.bid - b_mkt.ask) / b_mkt.ask * 100.0
    close_pct = (b_mkt.bid - s_mkt.ask) / s_mkt.ask * 100.0
    return Opportunity(
        id=f"{b_mkt.symbol}:{b_mkt.exchange}:{s_mkt.exchange}",
        symbol=b_mkt.symbol,
        type=OpportunityType.FF,
        buy_exchange=b_mkt.exchange,
        buy_market_type=b_mkt.market_type,
        buy_raw_symbol=b_mkt.raw_symbol,
        buy_dex=b_mkt.dex,
        buy_ask=b_mkt.ask,
        buy_bid=b_mkt.bid,
        sell_exchange=s_mkt.exchange,
        sell_market_type=s_mkt.market_type,
        sell_raw_symbol=s_mkt.raw_symbol,
        sell_dex=s_mkt.dex,
        sell_bid=s_mkt.bid,
        sell_ask=s_mkt.ask,
        open_spread_pct=open_pct,
        close_spread_pct=close_pct,
        fee_adjusted_open_pct=open_pct - 0.15,
        spread_width_pct=max(0.0, close_pct - open_pct),
        buy_volume_24h_usdt=b_mkt.volume_24h_usdt or 5_000_000.0,
        sell_volume_24h_usdt=s_mkt.volume_24h_usdt or 5_000_000.0,
        funding_rate_buy_pct=b_mkt.funding_rate_pct,
        funding_rate_sell_pct=s_mkt.funding_rate_pct,
        buy_funding_interval_hours=b_mkt.funding_interval_hours,
        sell_funding_interval_hours=s_mkt.funding_interval_hours,
        net_funding_hourly_pct=((s_mkt.funding_rate_pct or 0.0) / (s_mkt.funding_interval_hours or 8))
        - ((b_mkt.funding_rate_pct or 0.0) / (b_mkt.funding_interval_hours or 8)),
        risk_labels=[],
        last_seen_at=now,
    )


def _write_context(export_dir: Path, payload: dict) -> None:
    export_dir.mkdir(parents=True, exist_ok=True)
    (export_dir / "active_context.json").write_text(json.dumps(payload), encoding="utf-8")


# 1. Event-Intel health() 与 to_dict() 假失联修复
def test_event_intel_health_compat_fields(tmp_path: Path) -> None:
    now_ms = 1_798_454_790_000
    unconf = EventIntelContextReader("")
    h_unconf = unconf.health(now_ms=now_ms)
    assert h_unconf["configured"] is False
    assert h_unconf["available"] is False
    assert h_unconf["stale"] is False
    assert h_unconf["age_seconds"] is None

    _write_context(
        tmp_path,
        {
            "schema_version": 1,
            "generated_at_ms": now_ms - 4_200,
            "writer_healthy": True,
            "corp_actions": [],
            "closed_corridors": [],
            "depeg_freezes": [],
            "hip3_guardrails": [],
            "funding_param_events": [],
        },
    )
    reader = EventIntelContextReader(tmp_path, stale_seconds=30.0)
    h_ok = reader.health(now_ms=now_ms)
    assert h_ok["configured"] is True
    assert h_ok["available"] is True
    assert h_ok["stale"] is False
    assert h_ok["writer_healthy"] is True
    assert h_ok["age_seconds"] == pytest.approx(4.2)
    assert h_ok["stale_age_seconds"] == pytest.approx(4.2)
    assert h_ok["error"] == ""

    ctx = reader.get_symbol_context("KORU", now_ms=now_ms).to_dict()
    assert ctx["available"] is True
    assert ctx["age_seconds"] == pytest.approx(4.2)
    assert ctx["writer_healthy"] is True

    h_stale = reader.health(now_ms=now_ms + 60_000)
    assert h_stale["available"] is False
    assert h_stale["stale"] is True
    assert h_stale["age_seconds"] == pytest.approx(64.2)
    assert "64s" in h_stale["error"]


# 2. 公告提取严格词界防 NVD 误匹配 NVDA/NVDL + 公司名别名 + 跨所相关性规则
def test_corp_action_symbol_extraction_word_boundary_and_relevance() -> None:
    t_bg = "[Important] Bitget Announcement on Cash Dividend Settlement for NVDAUSDT、NVDLUSDT Stock Perps"
    syms_bg = extract_corp_action_symbols(t_bg)
    assert "NVDA" in syms_bg and "NVDL" in syms_bg
    assert "NVD" not in syms_bg

    t_okx = "Notice on the Handling of Samsung Electronics’ Year-End Cash Dividend Event"
    assert extract_corp_action_symbols(t_okx) == ["SAMSUNG"]
    assert infer_symbols(t_okx) == ["SAMSUNG"]

    t_bn = (
        "Binance Will Support the Cash Dividend Distribution of Invesco QQQ Trust (QQQ), "
        "Broadcom Inc. (AVGO) via bStocks"
    )
    syms_bn = infer_symbols(t_bn)
    assert "QQQ" in syms_bn and "AVGO" in syms_bn
    assert "ADGM" not in syms_bn and "CASH" not in syms_bn

    assert is_dividend_or_corp_action_text(t_bg) is True
    assert is_dividend_or_corp_action_text(t_okx) is True
    assert is_dividend_or_corp_action_text("Gate Announcement on the HONX and LLYX Stock Token Dividend") is True
    assert is_dividend_or_corp_action_text("Cash Dividend Airdrop Campaign Share 10000 USDT") is False


# 3. 跨所传染（SAMSUNG/SMSN 别名 + KORU）+ 窗口过期 + NVD 不被 NVDA/NVDL 误杀
def test_dividend_cross_venue_contagion_alias_and_word_boundary() -> None:
    now = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    idx = DividendContextIndex()
    idx.load_announcements(
        [
            _mk_ann(
                ann_id="bn-samsung",
                exchange="binance",
                title="Important Updates on Dividend Adjustment Process of SAMSUNG, SAMSUNGEM",
                symbols=["SAMSUNG", "SAMSUNGEM"],
                published_at=now - timedelta(days=1),
                event_time=now + timedelta(days=1),
            ),
            _mk_ann(
                ann_id="okx-koru",
                exchange="okx",
                title="OKX Dividend Settlement Notice for KORU (ex-date: 2026-12-29, $0.50 per share)",
                symbols=["KORU"],
                published_at=now - timedelta(hours=12),
            ),
            _mk_ann(
                ann_id="bg-nvda",
                exchange="bitget",
                title="[Important] Bitget Announcement on Cash Dividend Settlement for NVDAUSDT、NVDLUSDT Stock Perps",
                symbols=["NVDA", "NVDL"],
                published_at=now - timedelta(hours=6),
            ),
            _mk_ann(
                ann_id="bg-expired",
                exchange="bitget",
                title="[Important] Bitget Announcement on Cash Dividend Settlement for AAPLUSDT Stock Perps",
                symbols=["AAPL"],
                published_at=now - timedelta(days=8),
            ),
        ],
        now=now,
    )

    # HL:xyz SMSN -> BN SAMSUNG 跨所传染 + 别名等价
    res_smsn = idx.evaluate_route(
        "SMSNUSDT",
        buy_exchange="hyperliquid",
        buy_hl_dex="xyz",
        buy_raw_symbol="xyz:SMSN",
        sell_exchange="binance",
        sell_raw_symbol="SAMSUNGUSDT",
        open_spread_pct=2.75,
        ref_price=50.0,
        now=now,
    )
    assert res_smsn.triggered is True
    assert res_smsn.code == DIVIDEND_FLAG_CODE
    assert "不补息" in res_smsn.leg_comparison["buy_rule"]
    assert "补息" in res_smsn.leg_comparison["sell_rule"]

    # KORU 精确每股派息额测算派息率与扣息后净价差
    res_koru = idx.evaluate_route(
        "KORUUSDT",
        buy_exchange="hyperliquid",
        buy_hl_dex="xyz",
        buy_raw_symbol="xyz:KORU",
        sell_exchange="bitget",
        sell_raw_symbol="KORUUSDT",
        open_spread_pct=2.35,
        ref_price=25.0,
        now=now,
    )
    assert res_koru.triggered is True
    assert res_koru.code == DIVIDEND_FLAG_CODE
    assert res_koru.estimated_yield_pct == pytest.approx(2.0)
    assert res_koru.net_spread_after_dividend_pct == pytest.approx(0.35)

    # NVDA / NVDL 公告绝不误杀 NVD
    res_nvd = idx.evaluate_route(
        "NVDUSDT",
        buy_exchange="bybit",
        sell_exchange="bitget",
        buy_premium_pct=-0.2,
        sell_premium_pct=0.1,
        buy_funding_rate_pct=-0.01,
        sell_funding_rate_pct=0.01,
        now=now,
    )
    assert res_nvd.triggered is False

    # 无明确除息日 > 7 天自动过期
    assert idx.evaluate_route("AAPLUSDT", buy_exchange="bybit", sell_exchange="binance", now=now).triggered is False

    # 有明确除息日：+24h 内命中，+25h 过期
    assert idx.evaluate_route("SAMSUNGUSDT", buy_exchange="bybit", sell_exchange="binance", now=now + timedelta(hours=47)).triggered is True
    assert idx.evaluate_route("SAMSUNGUSDT", buy_exchange="bybit", sell_exchange="binance", now=now + timedelta(hours=49)).triggered is False


# 4. 无公告疑似派息抢跑复合检测（专治 NVD；加密币与大宗商品绝不误伤）
def test_dividend_preprice_suspect_rules_and_crypto_guard(tmp_path: Path) -> None:
    now = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    _write_context(
        tmp_path,
        {
            "schema_version": 1,
            "generated_at_ms": now_ms - 2_000,
            "writer_healthy": True,
            "corp_actions": [],
            "closed_corridors": [],
            "depeg_freezes": [],
            "hip3_guardrails": [],
            "funding_param_events": [
                {
                    "asset": "NVD",
                    "venue": "gate",
                    "field": "cap_rate",
                    "old_v": "0.01",
                    "new_v": "0.02",
                    "observed_ms": now_ms - 3_600_000,
                    "detail": "gate NVD_USDT cap_rate 0.01 -> 0.02",
                }
            ],
        },
    )
    reader = EventIntelContextReader(tmp_path, stale_seconds=30.0)
    idx = DividendContextIndex(event_intel=reader)

    # NVD（条件 ① + 资费打顶）
    r_rate = idx.evaluate_route(
        "NVDUSDT",
        buy_exchange="bybit",
        sell_exchange="bitget",
        buy_premium_pct=-3.97,
        sell_premium_pct=0.50,
        buy_funding_rate_pct=-2.0,
        buy_funding_interval_hours=8,
        sell_funding_rate_pct=0.01,
        sell_funding_interval_hours=8,
        now=now,
    )
    assert r_rate.triggered is True
    assert r_rate.code == DIVIDEND_PREPRICE_FLAG_CODE
    assert r_rate.label == "疑似派息抢跑"

    # NVD（无资费打顶，但命中 48h 调参异动）
    r_param = idx.evaluate_route(
        "NVDUSDT",
        buy_exchange="bybit",
        sell_exchange="bitget",
        buy_premium_pct=-2.10,
        sell_premium_pct=0.10,
        buy_funding_rate_pct=-0.05,
        buy_funding_interval_hours=8,
        sell_funding_rate_pct=0.01,
        sell_funding_interval_hours=8,
        now=now,
    )
    assert r_param.triggered is True
    assert r_param.code == DIVIDEND_PREPRICE_FLAG_CODE
    assert r_param.suspect_evidence is not None and r_param.suspect_evidence["param_event_count"] == 1

    # NVD 仅贴水劈叉，无资费打顶且无调参 -> 不触发
    r_no_confirm = idx.evaluate_route(
        "TSLAUSDT",
        buy_exchange="bybit",
        sell_exchange="bitget",
        buy_premium_pct=-2.10,
        sell_premium_pct=0.10,
        buy_funding_rate_pct=-0.05,
        buy_funding_interval_hours=8,
        sell_funding_rate_pct=0.01,
        sell_funding_interval_hours=8,
        now=now,
    )
    assert r_no_confirm.triggered is False

    # 常规加密币 BTC / DOGE 绝不误伤
    r_crypto = idx.evaluate_route(
        "BTCUSDT",
        buy_exchange="bybit",
        sell_exchange="bitget",
        buy_premium_pct=-3.50,
        sell_premium_pct=0.50,
        buy_funding_rate_pct=-2.0,
        buy_funding_interval_hours=8,
        sell_funding_rate_pct=0.01,
        sell_funding_interval_hours=8,
        now=now,
    )
    assert r_crypto.triggered is False

    # 大宗商品 XAU 绝不误伤
    r_comm = idx.evaluate_route(
        "XAUUSDT",
        buy_exchange="bybit",
        sell_exchange="bitget",
        buy_premium_pct=-3.50,
        sell_premium_pct=0.50,
        buy_funding_rate_pct=-2.0,
        buy_funding_interval_hours=8,
        sell_funding_rate_pct=0.01,
        sell_funding_interval_hours=8,
        now=now,
    )
    assert r_comm.triggered is False


# 5. 双队列联动：legacy 压入观察（移出待判、零强推）+ Huice v2.3 落入「新拦」
@pytest.mark.asyncio
async def test_legacy_watch_demotion_and_v23_block_for_samsung_koru_nvd(tmp_path: Path) -> None:
    now = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    _write_context(
        tmp_path,
        {
            "schema_version": 1,
            "generated_at_ms": now_ms - 1_000,
            "writer_healthy": True,
            "corp_actions": [
                {
                    "asset": "SAMSUNG",
                    "venue": "binance",
                    "ex_date_cst": "2026-12-29",
                    "is_large": True,
                    "title": "SAMSUNG Cash Dividend Settlement",
                    "detail": "累计金额=1.20 | 补偿=CASH",
                    "expires_at_ms": now_ms + 48 * 3_600_000,
                }
            ],
            "closed_corridors": [],
            "depeg_freezes": [],
            "hip3_guardrails": [],
            "funding_param_events": [],
        },
    )
    intel = EventIntelContextReader(tmp_path, stale_seconds=30.0)
    div_idx = DividendContextIndex(event_intel=intel)
    div_idx.load_announcements(
        [
            _mk_ann(
                ann_id="bn-koru",
                exchange="binance",
                title="Cash Dividend Distribution for KORU",
                symbols=["KORU"],
                published_at=now - timedelta(hours=3),
                event_time=now + timedelta(hours=20),
            )
        ],
        now=now,
    )

    repo = SimpleNamespace(
        upsert_unified_wave_signal=AsyncMock(return_value=True),
        close_unified_wave_signal=AsyncMock(return_value=True),
    )
    baseline = RollingSpreadBaseline()
    engine = SemiSignalEngine(
        baseline=baseline,
        event_intel=intel,
        repo=repo,
        dividend_index=div_idx,
    )

    # 构造 SAMSUNG (HL:xyz -> BN)、KORU (HL:xyz -> BG)、NVD (Bybit -> BG 无公告抢跑)
    sm_b = _mk_market(exchange="hyperliquid", dex="xyz", symbol="SAMSUNGUSDT", raw_symbol="xyz:SMSN", bid=99.9, ask=100.0, premium_pct=-2.76, funding_rate_pct=-0.16, interval_hours=1, now=now)
    sm_s = _mk_market(exchange="binance", symbol="SAMSUNGUSDT", raw_symbol="SAMSUNGUSDT", bid=102.75, ask=102.85, premium_pct=0.05, funding_rate_pct=0.01, interval_hours=8, now=now)
    ko_b = _mk_market(exchange="hyperliquid", dex="xyz", symbol="KORUUSDT", raw_symbol="xyz:KORU", bid=49.95, ask=50.0, premium_pct=-2.18, funding_rate_pct=-0.13, interval_hours=1, now=now)
    ko_s = _mk_market(exchange="bitget", symbol="KORUUSDT", raw_symbol="KORUUSDT", bid=51.18, ask=51.23, premium_pct=0.05, funding_rate_pct=0.01, interval_hours=8, now=now)
    nv_b = _mk_market(exchange="bybit", symbol="NVDUSDT", raw_symbol="NVDUSDT", bid=19.98, ask=20.0, premium_pct=-3.97, funding_rate_pct=-2.0, interval_hours=8, now=now)
    nv_s = _mk_market(exchange="bitget", symbol="NVDUSDT", raw_symbol="NVDUSDT", bid=20.96, ask=21.0, premium_pct=0.20, funding_rate_pct=0.01, interval_hours=8, now=now)

    markets = [sm_b, sm_s, ko_b, ko_s, nv_b, nv_s]
    opps = [_mk_opp(sm_b, sm_s, now), _mk_opp(ko_b, ko_s, now), _mk_opp(nv_b, nv_s, now)]

    out = await engine.evaluate_unified_queue(
        opps,
        markets,
        RiskSettings(),
        fee_settings=FeeSettings(),
        now=now,
    )
    assert out["S"] == []
    assert out["J"] == []
    repo.upsert_unified_wave_signal.assert_not_awaited()
    o_syms = {c.symbol for c in out["O"]}
    assert {"SAMSUNGUSDT", "KORUUSDT", "NVDUSDT"}.issubset(o_syms)
    flag_by_sym = {c.symbol: c.red_flags[0]["code"] for c in out["O"]}
    assert flag_by_sym["SAMSUNGUSDT"] == DIVIDEND_FLAG_CODE
    assert flag_by_sym["KORUUSDT"] == DIVIDEND_FLAG_CODE
    assert flag_by_sym["NVDUSDT"] == DIVIDEND_PREPRICE_FLAG_CODE

    # 模拟此前 KORU 已在 J 层待判，随后触发派息公告 -> 当拍立即关库撤出待判压入观察
    engine.thesis_fsm._groups["KORUUSDT"].tier = "J"
    engine.thesis_fsm._groups["KORUUSDT"].state = "ACTIVE"
    await engine.evaluate_unified_queue(
        opps,
        markets,
        RiskSettings(),
        fee_settings=FeeSettings(),
        now=now + timedelta(seconds=5),
    )
    repo.close_unified_wave_signal.assert_awaited()

    # Huice v2.3 拦截进 legacy_only_blocked
    shadow = HuiceV23ShadowEvaluator(mode="shadow")
    comp = shadow.evaluate_tick(
        opportunities=opps,
        markets=markets,
        legacy_actionable=[],
        legacy_watch=engine.watch_queue,
        baseline=baseline,
        dividend_context=div_idx,
        now=now,
    )
    blocked_by_sym = {row["symbol"]: row["reject_codes"] for row in comp["legacy_only_blocked"]}
    assert "V23_DIVIDEND_WINDOW" in blocked_by_sym["SAMSUNGUSDT"]
    assert "V23_DIVIDEND_WINDOW" in blocked_by_sym["KORUUSDT"]
    assert "V23_DIVIDEND_PREPRICE_SUSPECT" in blocked_by_sym["NVDUSDT"]
    assert comp["both_matched"] == []
    assert comp["v23_only_added"] == []


# 6. TriageDossierService 详情透传原公告、双腿补息规则与估算派息率
@pytest.mark.asyncio
async def test_dossier_exposes_dividend_guard_details(tmp_path: Path) -> None:
    now = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    _write_context(
        tmp_path,
        {
            "schema_version": 1,
            "generated_at_ms": now_ms - 1_500,
            "writer_healthy": True,
            "corp_actions": [
                {
                    "asset": "SAMSUNG",
                    "venue": "binance",
                    "ex_date_cst": "2026-12-29",
                    "is_large": True,
                    "title": "SAMSUNG Year-End Cash Dividend ($1.50 per share)",
                    "detail": "累计金额=1.50 | 交易态=NORMAL | 补偿=CASH",
                    "expires_at_ms": now_ms + 36 * 3_600_000,
                }
            ],
            "closed_corridors": [],
            "depeg_freezes": [],
            "hip3_guardrails": [],
            "funding_param_events": [],
        },
    )
    intel = EventIntelContextReader(tmp_path, stale_seconds=30.0)
    div_idx = DividendContextIndex(event_intel=intel)
    sm_b = _mk_market(exchange="hyperliquid", dex="xyz", symbol="SAMSUNGUSDT", raw_symbol="xyz:SMSN", bid=99.9, ask=100.0, premium_pct=-2.76, funding_rate_pct=-0.16, interval_hours=1, mark_price=100.0, index_price=100.0, now=now)
    sm_s = _mk_market(exchange="binance", symbol="SAMSUNGUSDT", raw_symbol="SAMSUNGUSDT", bid=102.75, ask=102.85, premium_pct=0.05, funding_rate_pct=0.01, interval_hours=8, mark_price=100.0, index_price=100.0, now=now)
    opp = _mk_opp(sm_b, sm_s, now)
    store = SimpleNamespace(
        get_all_markets=lambda: [sm_b, sm_s],
        get_opportunities=lambda: [opp],
        get_markets_by_symbol=lambda _s: [sm_b, sm_s],
    )
    app_state = SimpleNamespace(
        snapshot_store=store,
        settings_repo=None,
        announcement_repo=None,
        astro_client=None,
        dividend_context=div_idx,
    )
    svc = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=intel,
        dividend_index=div_idx,
    )
    dossier = await svc.build_dossier(
        app_state=app_state,
        spec=DossierRouteSpec(
            symbol="SAMSUNGUSDT",
            pair_type="FF",
            buy_exchange="hyperliquid",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="binance",
            sell_market_type=MarketType.FUTURE,
            buy_raw_symbol="xyz:SMSN",
            sell_raw_symbol="SAMSUNGUSDT",
            buy_hl_dex="xyz",
        ),
        now=now,
    )
    fe = dossier["funding_and_events"]
    assert fe["event_intel"]["available"] is True
    dg = fe["dividend_guard"]
    assert dg is not None and dg["triggered"] is True
    assert dg["code"] == DIVIDEND_FLAG_CODE
    assert dg["estimated_yield_pct"] == pytest.approx(1.5)
    assert dg["net_spread_after_dividend_pct"] == pytest.approx(opp.open_spread_pct - 1.5, abs=0.01)
    assert dg["leg_comparison"]["buy_rule"] == "不补息"
    assert dg["leg_comparison"]["sell_rule"] == "补息"
    assert any("SAMSUNG" in n["title"] for n in dg["notices"])
    sw_codes = [w["code"] for w in dossier["verdict"]["soft_warnings"]]
    assert DIVIDEND_FLAG_CODE in sw_codes
    assert "CORP_ACTION_DIVIDEND" not in sw_codes
    assert "CORP_ACTION_DIVIDEND" not in [h["code"] for h in dossier["verdict"]["hard_flags"]]


# 7. 红队 P1/P2 回归：纯日期 ex_date 不在美股盘中提前过期 + CCXT 后缀归一 + HL 加密子 DEX / 大宗防误伤 + 多币合发金额隔离 + 1000x ref_price
def test_redteam_regressions_date_only_exdate_norm_multi_symbol_and_hl_crypto() -> None:
    assert _normalize_asset_base("NVD/USDT:USDT") == "NVD"
    assert _normalize_asset_base("NVDAUSDT_UMCBL") == "NVDA"
    assert _normalize_asset_base("AAPL-USDC-PERP") == "AAPL"
    assert _normalize_asset_base("xyz:SMSN") == "SMSN"
    assert _normalize_asset_base("KORU-USD_UM_XPERP-310919") == "KORU"

    now = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    idx = DividendContextIndex()
    idx.load_announcements(
        [
            _mk_ann(
                ann_id="multi-qqq-avgo",
                exchange="binance",
                title="Binance Dividend Notice for QQQ, AVGO ($0.50 per share, ex-date: 2026-12-29, ex-date: 2026-12-30)",
                symbols=["QQQ", "AVGO"],
                published_at=now,
            ),
            _mk_ann(
                ann_id="single-date-only",
                exchange="okx",
                title="OKX Dividend Settlement Notice for KORU (ex-date: 2026-12-29, $0.50 per share)",
                symbols=["KORU"],
                published_at=now,
            ),
        ],
        now=now,
    )

    # 纯日期 ex-date: 2026-12-29 锚定日末 +24h，在 12-29 美股盘中 (18:00Z) 与 12-30 20:00Z 仍有效，12-31 02:00Z 失效
    assert idx.evaluate_route("KORUUSDT", buy_exchange="bybit", sell_exchange="binance", now=datetime(2026, 12, 29, 18, 0, tzinfo=UTC)).triggered is True
    assert idx.evaluate_route("KORUUSDT", buy_exchange="bybit", sell_exchange="binance", now=datetime(2026, 12, 30, 20, 0, tzinfo=UTC)).triggered is True
    assert idx.evaluate_route("KORUUSDT", buy_exchange="bybit", sell_exchange="binance", now=datetime(2026, 12, 31, 2, 0, tzinfo=UTC)).triggered is False

    # 多币合发公告不得把首个 $0.50 错配给 AVGO，且取最晚日期 2026-12-30
    res_avgo = idx.evaluate_route(
        "AVGOUSDT",
        buy_exchange="bybit",
        sell_exchange="binance",
        open_spread_pct=2.0,
        ref_price=200.0,
        now=datetime(2026, 12, 31, 12, 0, tzinfo=UTC),
    )
    assert res_avgo.triggered is True
    assert res_avgo.estimated_yield_pct is None
    assert idx.evaluate_route("AVGOUSDT", buy_exchange="bybit", sell_exchange="binance", now=datetime(2027, 1, 1, 2, 0, tzinfo=UTC)).triggered is False

    # 1000x 合约 ref_price_multiplier 归一单股派息率
    res_1000 = idx.evaluate_route(
        "KORUUSDT",
        buy_exchange="bybit",
        sell_exchange="binance",
        open_spread_pct=3.0,
        ref_price=25_000.0,
        ref_price_multiplier=1000.0,
        now=now,
    )
    assert res_1000.estimated_yield_pct == pytest.approx(2.0)

    # HL 加密子 DEX (hyna:BTC / hyna:HYPE) 与 OIL / XAUT / PAXG 均绝不误伤为疑似派息抢跑
    for sym, raw_s, dex in (
        ("BTCUSDT", "hyna:BTC", "hyna"),
        ("HYPEUSDT", "hyna:HYPE", "hyna"),
        ("OILUSDT", "xyz:OIL", "xyz"),
        ("XAUTUSDT", "xyz:XAUT", "xyz"),
        ("PAXGUSDT", "xyz:PAXG", "xyz"),
    ):
        r = idx.evaluate_route(
            sym,
            buy_exchange="hyperliquid",
            buy_hl_dex=dex,
            buy_raw_symbol=raw_s,
            sell_exchange="binance",
            buy_premium_pct=-3.5,
            sell_premium_pct=0.5,
            buy_funding_rate_pct=-0.25,
            buy_funding_interval_hours=1,
            sell_funding_rate_pct=0.01,
            sell_funding_interval_hours=8,
            now=now,
        )
        assert r.triggered is False, f"{sym} should not trigger dividend preprice suspect"


# 8. 红队 P1 回归：evaluate_unified_queue 粘性保留旧主推命中疑似抢跑仍强制降 O 且同步 primary_route_key
@pytest.mark.asyncio
async def test_sticky_incumbent_dividend_suspect_forces_demotion_to_watch() -> None:
    now = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    intel = EventIntelContextReader("")
    div_idx = DividendContextIndex(event_intel=intel)
    repo = SimpleNamespace(
        upsert_unified_wave_signal=AsyncMock(return_value=True),
        close_unified_wave_signal=AsyncMock(return_value=True),
    )
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=intel,
        repo=repo,
        dividend_index=div_idx,
    )

    # incumbent: Bybit (不补息深贴水 -3.97% + 资费打顶 -2%/8h) -> BG (命中疑似抢跑)
    nv_by = _mk_market(exchange="bybit", symbol="NVDUSDT", raw_symbol="NVDUSDT", bid=19.98, ask=20.0, premium_pct=-3.97, funding_rate_pct=-2.0, interval_hours=8, now=now)
    nv_bg = _mk_market(exchange="bitget", symbol="NVDUSDT", raw_symbol="NVDUSDT", bid=20.96, ask=21.0, premium_pct=0.20, funding_rate_pct=0.01, interval_hours=8, now=now)
    # challenger: BN -> BG (双补息腿、略高价差，不触发疑似抢跑)
    nv_bn = _mk_market(exchange="binance", symbol="NVDUSDT", raw_symbol="NVDUSDT", bid=19.94, ask=19.96, premium_pct=-0.10, funding_rate_pct=0.01, interval_hours=8, now=now)

    markets = [nv_by, nv_bg, nv_bn]
    opps = [_mk_opp(nv_by, nv_bg, now), _mk_opp(nv_bn, nv_bg, now)]
    # 先把 incumbent (Bybit->BG) 模拟为在途 J 波次
    inc_rk = "SPREAD_REVERSION:FF:NVDUSDT:bybit:future:main:bitget:future:main:1"
    w, _ = engine.thesis_fsm.open_or_revive_wave(
        symbol="NVDUSDT",
        tier="J",
        family="PULSE",
        h_star="1h",
        v_star=2.0,
        primary_route_key=inc_rk,
        initial_anchor_pct=0.1,
        open_spread_pct=4.8,
        frontier_keys={inc_rk},
        next_settle_ms=None,
        expected_settle_cf_pct=0.0,
        now_ms=int(now.timestamp() * 1000) - 60_000,
    )
    assert w.tier == "J"

    out = await engine.evaluate_unified_queue(
        opps,
        markets,
        RiskSettings(),
        fee_settings=FeeSettings(),
        now=now,
    )
    assert out["S"] == []
    assert out["J"] == []
    assert engine.thesis_fsm._groups["NVDUSDT"].tier == "O"
    assert engine.thesis_fsm._groups["NVDUSDT"].state == "COOL"
    repo.close_unified_wave_signal.assert_awaited()


# 9. #T073 回归：SQL WHERE + 复数 Dividend Distributions + TokenStocks 尾标归并 + Binance 14 ETF Excise Distribution + 空投防误伤 + 96h 索引加载
@pytest.mark.asyncio
async def test_t073_sql_regex_tokenstocks_excise_and_airdrop_guard() -> None:
    import aiosqlite
    from app.db.repositories import AnnouncementRepository

    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    t_gate_plural = "Gate Announcement on Dividend Distributions for DRAM, SSPC, SPCH, ANUU, ANDD, DAMD, RAM, BOTZ"
    t_gate_tok = "Gate Announcement on TokenStocks Dividends for SAMSUNGG, SOXSG, SOXLG, KORUG, DRAMG, CSCOX, CSCOON, TQQQX, TQQQG, MUG, GEG"
    t_bn_excise = (
        "Binance Will Support Potential Excise Distribution for "
        "EWY, EWZ, EWZS, EWT, EWJ, IWM, SOXX, IGV, ARTY, SMH, SQQQ, TQQQ, UVXY, SPY"
    )
    t_bn_long = (
        "Binance Will Support Potential Excise Distribution for "
        "AAAA, BBBB, CCCC, DDDD, EEEE, FFFF, GGGG, HHHH, IIII, JJJJ, "
        "KKKK, LLLL, MMMM, NNNN, OOOO, PPPP, QQQQ, RRRR, SSSS, TTTT, "
        "UUUU, VVVV, WWWW, XXXX, YYYY, ZZZZ, "
        "EWY, EWZ, EWZS, EWT, EWJ, IWM, SOXX, IGV, ARTY, SMH, SQQQ, TQQQ, UVXY, and SPY (2026-12-30)"
    )
    t_cash_dist = "Issuer Special Cash Distribution Notice for XYZETF"
    t_cap_gains = "Annual Capital Gains Distribution Update for QQQM"
    t_airdrop_gas = "Binance Will Support the GAS Airdrop Distribution to NEO Holders"
    t_airdrop_iost = "Binance Will Support the IOST Airdrop Distribution"

    # 正则判定
    assert is_dividend_or_corp_action_text(t_gate_plural) is True
    assert is_dividend_or_corp_action_text(t_gate_tok) is True
    assert is_dividend_or_corp_action_text(t_bn_excise) is True
    assert is_dividend_or_corp_action_text(t_cash_dist) is True
    assert is_dividend_or_corp_action_text(t_cap_gains) is True
    assert is_dividend_or_corp_action_text("分红派发通知") is True
    assert is_dividend_or_corp_action_text("股息公告") is True
    assert is_dividend_or_corp_action_text("红利分配方案") is True
    assert is_dividend_or_corp_action_text("收益分配公告") is True
    # 空投分布严格零误伤
    assert is_dividend_or_corp_action_text(t_airdrop_gas) is False
    assert is_dividend_or_corp_action_text(t_airdrop_iost) is False

    # 符号提取（含复数 8 币、TokenStocks 尾标归并、14 ETF 全量不截断、非 TokenStocks 不乱剥尾标）
    syms_plural = extract_corp_action_symbols(t_gate_plural)
    assert {"DRAM", "SSPC", "SPCH", "ANUU", "ANDD", "DAMD", "RAM", "BOTZ"}.issubset(syms_plural)

    syms_tok = extract_corp_action_symbols(t_gate_tok)
    assert {
        "SAMSUNGG", "SAMSUNG", "SOXSG", "SOXS", "SOXLG", "SOXL", "KORUG", "KORU",
        "DRAMG", "DRAM", "CSCOX", "CSCOON", "CSCO", "TQQQX", "TQQQG", "TQQQ",
        "MUG", "MU", "GEG", "GE",
    }.issubset(syms_tok)

    # 无 for/of 的 TokenStocks 列表同样能提取并归并
    syms_tok_colon = extract_corp_action_symbols("Gate TokenStocks Dividends: SAMSUNGG, SOXLG, DRAMG")
    assert {"SAMSUNGG", "SAMSUNG", "SOXLG", "SOXL", "DRAMG", "DRAM"}.issubset(syms_tok_colon)

    etfs_14 = {"EWY", "EWZ", "EWZS", "EWT", "EWJ", "IWM", "SOXX", "IGV", "ARTY", "SMH", "SQQQ", "TQQQ", "UVXY", "SPY"}
    syms_excise = extract_corp_action_symbols(t_bn_excise)
    assert etfs_14.issubset(syms_excise)
    assert "SOX" not in syms_excise  # 非 TokenStocks 严禁乱剥尾标 X

    syms_long = extract_corp_action_symbols(t_bn_long)
    assert etfs_14.issubset(syms_long) and "AAAA" in syms_long and "ZZZZ" in syms_long

    # 中文引导词提取（存量 symbols=[] 的中文派息公告）及纯数字年份防误提取
    assert extract_corp_action_symbols("OKX 关于 KORU 股息结算的公告") == ["KORU"]
    assert extract_corp_action_symbols("Gate 关于 DRAM, SSPC 分红派发的公告") == ["DRAM", "SSPC"]
    assert extract_corp_action_symbols("关于 2026 年股息调整的公告") == []

    # 真实 SQLite 仓库 list_recent_dividends() 端到端查询 + refresh_if_stale 96h 保留
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            """
            CREATE TABLE exchange_announcements (
              id TEXT PRIMARY KEY,
              exchange TEXT NOT NULL,
              announcement_id TEXT NOT NULL,
              kind TEXT NOT NULL,
              title TEXT NOT NULL,
              url TEXT NOT NULL,
              source TEXT NOT NULL,
              title_zh TEXT,
              url_zh TEXT,
              category TEXT,
              symbols_json TEXT NOT NULL DEFAULT '[]',
              market_type TEXT,
              event_time TEXT,
              event_schedule_json TEXT NOT NULL DEFAULT '[]',
              summary TEXT,
              asset_research_json TEXT NOT NULL DEFAULT '[]',
              published_at TEXT NOT NULL,
              fetched_at TEXT NOT NULL,
              alert_status TEXT NOT NULL,
              event_reminder_status TEXT NOT NULL DEFAULT 'not_applicable',
              event_reminder_sent_at TEXT
            )
            """
        )
        rows = [
            ("r-plural", "gate", "1", "other", t_gate_plural, "https://e/1", "gate", "Gate 分红派发通知", (now - timedelta(hours=36)).isoformat(), (now - timedelta(days=30)).isoformat(), (now - timedelta(days=30)).isoformat(), "sent"),
            ("r-tok", "gate", "2", "other", t_gate_tok, "https://e/2", "gate", None, (now + timedelta(hours=12)).isoformat(), (now - timedelta(days=2)).isoformat(), (now - timedelta(days=2)).isoformat(), "sent"),
            ("r-excise", "binance", "3", "other", t_bn_excise, "https://e/3", "binance", None, (now + timedelta(hours=12)).isoformat(), (now - timedelta(hours=12)).isoformat(), (now - timedelta(hours=12)).isoformat(), "sent"),
            ("r-cash", "gate", "4", "other", "Cash Distribution for FUNDX", "https://e/4", "gate", None, None, (now - timedelta(hours=10)).isoformat(), (now - timedelta(hours=10)).isoformat(), "sent"),
            ("r-special", "gate", "5", "other", "Special Distribution for FUNDY", "https://e/5", "gate", None, None, (now - timedelta(hours=10)).isoformat(), (now - timedelta(hours=10)).isoformat(), "sent"),
            ("r-zh-only", "okx", "6", "other", "Notice", "https://e/6", "okx", "某某红利分配", None, (now - timedelta(hours=10)).isoformat(), (now - timedelta(hours=10)).isoformat(), "sent"),
            ("r-cap-gains", "binance", "8", "other", t_cap_gains, "https://e/8", "binance", None, None, (now - timedelta(hours=8)).isoformat(), (now - timedelta(hours=8)).isoformat(), "sent"),
            ("r-tok-singular", "gate", "9", "other", "Gate TokenStock Notice for MUG", "https://e/9", "gate", None, None, (now - timedelta(hours=8)).isoformat(), (now - timedelta(hours=8)).isoformat(), "sent"),
            ("r-zh-in-title", "gate", "10", "other", "Gate 关于 VOO 分红派发的公告", "https://e/10", "gate", None, None, (now - timedelta(hours=6)).isoformat(), (now - timedelta(hours=6)).isoformat(), "sent"),
            ("r-zh-merge", "okx", "11", "other", "关于 XXX 份额合并的通知", "https://e/11", "okx", None, None, (now - timedelta(hours=6)).isoformat(), (now - timedelta(hours=6)).isoformat(), "sent"),
            ("r-airdrop", "binance", "7", "other", t_airdrop_gas, "https://e/7", "binance", None, None, (now - timedelta(hours=5)).isoformat(), (now - timedelta(hours=5)).isoformat(), "sent"),
        ]
        await db.executemany(
            """
            INSERT INTO exchange_announcements (
              id, exchange, announcement_id, kind, title, url, source, title_zh, event_time, published_at, fetched_at, alert_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        await db.commit()

        repo = AnnouncementRepository(db)
        loaded = await repo.list_recent_dividends(
            published_since=now - timedelta(days=21),
            event_since=now - timedelta(hours=96),
            limit=300,
        )
        loaded_ids = {r.id for r in loaded}
        assert {
            "r-plural", "r-tok", "r-excise", "r-cash", "r-special",
            "r-zh-only", "r-cap-gains", "r-tok-singular", "r-zh-in-title", "r-zh-merge",
        }.issubset(loaded_ids)
        assert "r-airdrop" not in loaded_ids

        # DividendContextIndex.refresh_if_stale 完整保留除息 36h 的 r-plural（published_at 30 天前仅靠 event_since=96h 命中）
        idx = DividendContextIndex()
        refreshed = await idx.refresh_if_stale(repo, now=now, force=True)
        assert refreshed is True
        # SSPC 仅在 r-plural（除息 36h）：常规 24h 已放行，埋伏池 72h 仍拦截
        assert idx.evaluate_route("SSPCUSDT", buy_exchange="gate", sell_exchange="binance", now=now).triggered is False
        assert idx.evaluate_route("SSPCUSDT", buy_exchange="gate", sell_exchange="binance", now=now, post_ex_grace_hours=72).triggered is True
        # DRAM 同时命中仍生效的 r-tok（DRAMG），因此常规窗口亦拦截
        assert idx.evaluate_route("DRAMUSDT", buy_exchange="gate", sell_exchange="binance", now=now).triggered is True
        assert idx.evaluate_route("EWYUSDT", buy_exchange="bybit", sell_exchange="binance", now=now).triggered is True
        assert idx.evaluate_route("QQQMUSDT", buy_exchange="bybit", sell_exchange="binance", now=now).triggered is True
        assert idx.evaluate_route("VOOUSDT", buy_exchange="gate", sell_exchange="binance", now=now).triggered is True
        assert idx.evaluate_route("SAMSUNGUSDT", buy_exchange="hyperliquid", buy_hl_dex="xyz", buy_raw_symbol="xyz:SMSN", sell_exchange="binance", now=now).triggered is True
        assert idx.evaluate_route("GASUSDT", buy_exchange="bybit", sell_exchange="binance", now=now).triggered is False

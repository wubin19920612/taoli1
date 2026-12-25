"""Phase 1 半自动套利后端核心对抗回归测试：
1. 盘口并发抓取 + 多档名义额 VWAP 与最大正边际容量；
2. 跨进程持久化目录 EventIntelContextReader（os.replace 换 inode + >30s 失联分级降级）；
3. 24h 基线启动回填、单边插针脉冲放行 vs 冻结腿/持续脱锚拦截、1h/8h 近端资费防错配、PingDeck v0.5 dismiss 重试；
4. 动态倍率 FR 公式（1000PEPE / rateMultiply='K'）与策略参数推荐防追低/负基差契约；
5. Draft v2 SQLite submitting->unknown 重启自保、统一 pair_lock & attempts 账本、空仓全状态指纹防并发覆盖、禁 both；
6. 一屏研判聚合单区块降级与一键静音撤旧；
7. 手机端未解锁零写库只读底线与锁内急停/锁定防穿透。
"""
from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import time
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from app.api import routes_astro, routes_mobile, routes_triage
from app.core.config import Settings
from app.core.security import require_dashboard_password, require_session as security_require_session
from app.db.database import connect_database
from app.db.repositories import (
    MobileAlertRepository,
    MobileOpsRepository,
    OpportunityHistoryRepository,
    SettingsRepository,
)
from app.db.schema import initialize_schema
from app.models.funding_arbitrage import FundingArbitrageCandidate
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.orderbook import OrderBookLevel, OrderBookSnapshot
from app.models.settings import AstroCardSettings, RiskSettings
from app.services.astro_alerts import AstroAlertService
from app.services.astro_card_attempts import AstroCardAttemptRepository, route_key as attempt_route_key
from app.services.astro_drafts import (
    AstroDraftStore,
    card_full_state_fingerprint,
    classify_route_conflict,
)
from app.services.astro_fr import compute_fr_positions_dynamic, verify_upstream_fr_cards
from app.services.event_intel_context import EventIntelContextReader
from app.services.mobile_card_control import MobileCardControl
from app.services.orderbook_validator import OrderBookDepthValidator
from app.services.semi_param_recommender import recommend_astro_params
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiSignalDispatcher,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    compute_immediate_settlement_check,
    render_semi_signal_pingdeck_payload,
)
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


def _mk_opp(
    *,
    symbol: str = "BTCUSDT",
    buy_ex: str = "binance",
    sell_ex: str = "bybit",
    opp_type: OpportunityType = OpportunityType.FF,
    buy_mt: MarketType = MarketType.FUTURE,
    sell_mt: MarketType = MarketType.FUTURE,
    open_pct: float = 1.2,
    close_pct: float = 0.2,
    fee_adj_pct: float = 1.0,
    buy_ask: float = 100.0,
    sell_bid: float = 101.2,
    vol: float = 5_000_000.0,
    fake_reasons: list[str] | None = None,
    buy_raw: str | None = None,
    sell_raw: str | None = None,
    buy_dex: str | None = None,
    sell_dex: str | None = None,
    now: datetime | None = None,
) -> Opportunity:
    ts = now or datetime.now(UTC)
    return Opportunity(
        id=f"{opp_type.value}:{symbol}:{buy_ex}:{sell_ex}",
        type=opp_type,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=buy_mt,
        buy_raw_symbol=buy_raw or symbol,
        buy_dex=buy_dex,
        sell_exchange=sell_ex,
        sell_market_type=sell_mt,
        sell_raw_symbol=sell_raw or symbol,
        sell_dex=sell_dex,
        open_spread_pct=open_pct,
        close_spread_pct=close_pct,
        fee_adjusted_open_pct=fee_adj_pct,
        spread_width_pct=0.2,
        buy_bid=buy_ask - 0.05,
        buy_ask=buy_ask,
        sell_bid=sell_bid,
        sell_ask=sell_bid + 0.05,
        buy_volume_24h_usdt=vol,
        sell_volume_24h_usdt=vol,
        funding_rate_buy_pct=0.01,
        funding_rate_sell_pct=0.01,
        net_funding_pct=0.0,
        risk_labels=[],
        last_seen_at=ts,
        fake_reasons=fake_reasons or [],
    )


def _mk_market(
    exchange: str,
    symbol: str,
    bid: float,
    ask: float,
    *,
    mt: MarketType = MarketType.FUTURE,
    raw: str | None = None,
    dex: str | None = None,
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime.now(UTC)
    return MarketSnapshot(
        exchange=exchange,
        market_type=mt,
        symbol=symbol,
        base=symbol.upper().removesuffix("USDT"),
        raw_symbol=raw or symbol,
        dex=dex,
        bid=bid,
        ask=ask,
        last=(bid + ask) / 2,
        volume_24h_usdt=5_000_000.0,
        timestamp=ts,
    )


class _SlowAdapter:
    def __init__(self, name: str, book: OrderBookSnapshot, delay_s: float = 0.0) -> None:
        self.name = name
        self.book = book
        self.delay_s = delay_s
        self.calls = 0

    async def fetch_order_book(self, symbol: str, market_type: MarketType, raw_symbol: str, limit: int = 20):
        self.calls += 1
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        return self.book


def _mk_book(exchange: str, bids: list[tuple[float, float]], asks: list[tuple[float, float]]) -> OrderBookSnapshot:
    return OrderBookSnapshot(
        exchange=exchange,
        market_type=MarketType.FUTURE,
        symbol="BTCUSDT",
        raw_symbol="BTCUSDT",
        bids=[OrderBookLevel(price=p, size=s) for p, s in bids],
        asks=[OrderBookLevel(price=p, size=s) for p, s in asks],
        timestamp=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_orderbook_concurrent_fetch_and_notional_ladder_capacity() -> None:
    buy_book = _mk_book("binance", [(99.9, 10)], [(100.0, 6), (100.8, 20)])  # 600U@100, 2016U@100.8
    sell_book = _mk_book("bybit", [(101.2, 6), (100.5, 20)], [(101.3, 10)])  # 607.2U@101.2, 2010U@100.5
    a1 = _SlowAdapter("binance", buy_book, delay_s=0.15)
    a2 = _SlowAdapter("bybit", sell_book, delay_s=0.15)
    validator = OrderBookDepthValidator([a1, a2], ladder_cache_ttl_seconds=3.0)
    opp = _mk_opp(open_pct=1.2, fee_adj_pct=1.0)  # cost = 0.2%
    risk = RiskSettings(orderbook_depth_band_pct=2.0, ticker_collision_symbols=[])

    t0 = time.perf_counter()
    ladder = await validator.evaluate_notional_ladder(opp, risk, notionals=(200, 500, 1000, 3000))
    elapsed = time.perf_counter() - t0
    # 并发拉取应在 ~0.15s 完成（显著低于串行 0.30s）
    assert elapsed < 0.27, f"expected concurrent fetch <0.27s, got {elapsed:.3f}s"
    assert ladder.ok is True
    assert len(ladder.tiers) == 4
    # 500U 在买一卖一内净边际约 1.2% - 0.2% = 1.0%；超过 600U 吃二档后价差快速收敛
    t500 = next(t for t in ladder.tiers if t.notional_usdt == 500)
    t3000 = next(t for t in ladder.tiers if t.notional_usdt == 3000)
    assert t500.fully_filled is True and t500.net_edge_pct is not None and t500.net_edge_pct > 0.9
    assert t3000.fully_filled is False
    assert 600.0 < ladder.max_positive_edge_usdt < 2000.0

    # 3s 缓存命中不重复请求适配器；force_refresh 绕过缓存
    await validator.evaluate_notional_ladder(opp, risk, notionals=(200, 500, 1000, 3000))
    assert a1.calls == 1 and a2.calls == 1
    await validator.evaluate_notional_ladder(opp, risk, notionals=(200, 500, 1000, 3000), force_refresh=True)
    assert a1.calls == 2 and a2.calls == 2


def test_event_intel_reader_atomic_replace_and_stale_downgrade(tmp_path: Path) -> None:
    export_dir = tmp_path / "evradar-export"
    export_dir.mkdir()
    target = export_dir / "active_context.json"
    reader = EventIntelContextReader(export_dir, stale_seconds=30.0)
    now_ms = 1_797_300_000_000

    # 1) 初始缺失文件 -> 派息敏感标的降级 WATCH（硬红灯），纯加密仅软提醒
    ctx_ewy_miss = reader.get_symbol_context("EWYUSDT", now_ms=now_ms)
    assert ctx_ewy_miss.stale is True and ctx_ewy_miss.downgrade_to_watch is True
    assert ctx_ewy_miss.red_flags[0].code == "EVENT_INTEL_STALE" and ctx_ewy_miss.red_flags[0].severity == "hard"

    ctx_btc_miss = reader.get_symbol_context("BTCUSDT", now_ms=now_ms)
    assert ctx_btc_miss.stale is True and ctx_btc_miss.downgrade_to_watch is False
    assert ctx_btc_miss.red_flags[0].severity == "warning"

    # 2) 模拟宿主机原子 os.replace 写入 v1 快照
    def _atomic_write(doc: dict[str, Any]) -> None:
        tmp = export_dir / f".active_context.{time.time_ns()}.tmp"
        tmp.write_text(json.dumps(doc), encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)

    _atomic_write({
        "schema_version": 1,
        "generated_at_ms": now_ms - 5_000,
        "writer_healthy": True,
        "corp_actions": [{"asset": "EWY", "is_large": True, "title": "EWY 大额派息 $16.08"}],
        "closed_corridors": [{"asset": "TON", "venue": "gate", "chain": "TON"}],
        "hip3_guardrails": [],
    })
    ctx_ewy = reader.get_symbol_context("EWYUSDT", exchanges=("binance", "bybit"), now_ms=now_ms)
    assert ctx_ewy.stale is False
    assert any(f.code == "CORP_ACTION_DIVIDEND" and f.severity == "hard" for f in ctx_ewy.red_flags)

    # 3) 二次原子 os.replace 换新 inode，验证读取器自动感知新内容（非旧 inode 冻结）
    _atomic_write({
        "schema_version": 1,
        "generated_at_ms": now_ms - 2_000,
        "writer_healthy": True,
        "corp_actions": [],
        "closed_corridors": [],
        "hip3_guardrails": [{"asset": "EWY", "state": "HIT", "detail": "-5% 护栏触顶"}],
    })
    ctx_ewy2 = reader.get_symbol_context("EWYUSDT", buy_hl_dex="xyz", now_ms=now_ms)
    assert not any(f.code == "CORP_ACTION_DIVIDEND" for f in ctx_ewy2.red_flags)
    assert any(f.code == "HIP3_GUARDRAIL_HIT" and f.severity == "hard" for f in ctx_ewy2.red_flags)

    # 4) 超过 30s 过期 -> 自动报 EVENT_INTEL_STALE
    ctx_stale = reader.get_symbol_context("EWYUSDT", now_ms=now_ms + 35_000)
    assert ctx_stale.stale is True and ctx_stale.downgrade_to_watch is True


@pytest.mark.asyncio
async def test_baseline_backfill_impulse_vs_frozen_and_funding_immediate_cashflow(tmp_path: Path) -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        now = datetime.now(UTC)
        hist_repo = OpportunityHistoryRepository(db)
        # 写入 24h 内 10 条常态 0.15% 样本供启动回填
        rows = [
            hist_repo.row_from_opportunity(
                _mk_opp(open_pct=0.15, close_pct=0.05, fee_adj_pct=0.05, now=now - timedelta(minutes=20 * (i + 1))),
                observed_at=now - timedelta(minutes=20 * (i + 1)),
            )
            for i in range(10)
        ]
        await hist_repo.insert_many(rows)

        baseline = RollingSpreadBaseline()
        loaded = await baseline.backfill_from_history(db, now=now)
        assert loaded == 10

        buy_book = _mk_book("binance", [(99.9, 50)], [(100.0, 50)])
        sell_book = _mk_book("bybit", [(101.8, 50)], [(101.9, 50)])
        validator = OrderBookDepthValidator([_SlowAdapter("binance", buy_book), _SlowAdapter("bybit", sell_book)])
        sig_repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=baseline,
            event_intel=EventIntelContextReader(""),
            orderbook_validator=validator,
            repo=sig_repo,
            thresholds=SemiSignalThresholds(min_spread_pct=0.60, min_delta_from_baseline_pct=0.30),
        )
        markets = [
            _mk_market("binance", "BTCUSDT", 99.95, 100.0, now=now),
            _mk_market("okx", "BTCUSDT", 99.98, 100.02, now=now),
            _mk_market("gate", "BTCUSDT", 99.97, 100.03, now=now),
            _mk_market("bybit", "BTCUSDT", 101.8, 101.85, now=now),  # 单所突发插针拉飞
        ]

        # 1) 真单边爆仓插针（虽带 median_outlier，但非 frozen_leg）必须放行成为 ACTIONABLE
        impulse = _mk_opp(open_pct=1.8, fee_adj_pct=1.6, fake_reasons=["median_outlier"], now=now)
        act = await engine.evaluate_spread_opportunities([impulse], markets, RiskSettings(ticker_collision_symbols=[]), now=now)
        assert len(act) == 1 and act[0].tier == "ACTIONABLE"
        assert act[0].metrics["is_fresh_impulse"] is True

        # 2) frozen_leg 静止盘口必须被硬拦截
        frozen = _mk_opp(symbol="ETHUSDT", open_pct=2.5, fee_adj_pct=2.3, fake_reasons=["frozen_leg"], now=now)
        act_f = await engine.evaluate_spread_opportunities([frozen], markets, RiskSettings(ticker_collision_symbols=[]), now=now)
        assert act_f == []

        # 3) 反向 SF（FS 卖现货）主动推送必须屏蔽
        rev_sf = _mk_opp(
            symbol="SOLUSDT", opp_type=OpportunityType.SF, buy_mt=MarketType.FUTURE, sell_mt=MarketType.SPOT,
            open_pct=2.5, fee_adj_pct=2.3, now=now,
        )
        act_rev = await engine.evaluate_spread_opportunities([rev_sf], markets, RiskSettings(ticker_collision_symbols=[]), now=now)
        assert act_rev == []

        # 4) 1h vs 8h 跨周期资费错配：付息腿 20m 后先交割，收息腿 7h 后交割 -> 近端净入账 < 0 硬拦截
        bad_fc = FundingArbitrageCandidate(
            id="fc-bad",
            symbol="XRPUSDT",
            type="FF",
            long_exchange="bybit",
            long_market_type="future",
            long_raw_symbol="XRPUSDT",
            short_exchange="binance",
            short_market_type="future",
            short_raw_symbol="XRPUSDT",
            funding_source="predicted",
            long_next_funding_pct=0.05,  # 做多正费率 -> 付息 -0.05%
            short_next_funding_pct=0.30,  # 做空正费率 -> 7h 后才收息
            next_funding_edge_pct=0.25,
            long_funding_interval_hours=1,
            short_funding_interval_hours=8,
            funding_comparison_interval_hours=8,
            long_next_settlement_time=now + timedelta(minutes=20),
            short_next_settlement_time=now + timedelta(hours=7),
            next_settlement_time=now + timedelta(minutes=20),
            minutes_to_settlement=20.0,
            entry_basis_pct=0.05,
            exit_basis_pct=-0.05,
            basis_width_pct=0.10,
            basis_risk_penalty_pct=0.02,
            estimated_open_cost_pct=0.02,
            estimated_close_cost_pct=0.02,
            slippage_buffer_pct=0.02,
            confidence_penalty_pct=0.0,
            adl_risk_penalty_pct=0.0,
            expected_cycle_pnl_pct=0.40,
            adverse_entry_basis_pct=0.0,
            adl_risk_score=10,
            adl_risk_level="LOW",
            decision="ENTER",
            decision_reasons=[],
            risk_labels=[],
            uses_hyperliquid=False,
        )
        chk = compute_immediate_settlement_check(bad_fc, now)
        assert chk.ok is False and chk.immediate_net_cashflow_pct == pytest.approx(-0.05)

        # 5) 行情回落后 reconcile 经连续 3 拍防抖确认自动标 pending_dismiss，且 PingDeck 429 后重试成功
        collapsed = _mk_opp(open_pct=0.10, fee_adj_pct=-0.10, now=now + timedelta(seconds=10))
        assert await engine.reconcile_active_signals([collapsed], now=now + timedelta(seconds=10)) == 0
        assert await engine.reconcile_active_signals([collapsed], now=now + timedelta(seconds=15)) == 0
        dismissed_n = await engine.reconcile_active_signals([collapsed], now=now + timedelta(seconds=20))
        assert dismissed_n == 1

        # 校验 PingDeck v0.5 载荷使用秒级 expires_at
        stored = await sig_repo.get(act[0].signal_id)
        assert stored is not None
        payload = render_semi_signal_pingdeck_payload(stored, is_dismiss=False, web_base_url="https://taoli.example")
        assert payload["expires_at"] == int(stored["expires_at_ms"] // 1000)
        assert "link" not in payload["card"]
        assert payload["card"]["actions"] == [
            {
                "id": "open_triage",
                "type": "open_url",
                "label": "一屏研判",
                "url": payload["card"]["actions"][0]["url"],
                "style": "primary",
            }
        ]
        assert payload["card"]["actions"][0]["url"].startswith("https://taoli.example/triage?signal_id=")

        # 模拟先 200 推送 -> 再标撤旧 -> 第一次 429 失败 -> 重试 200 成功
        await sig_repo.upsert_actionable(act[0], now_ms=int(now.timestamp() * 1000))
        calls: list[dict[str, Any]] = []
        responses = [(True, False, "200"), (False, True, "429"), (True, False, "200")]
        dispatcher = SemiSignalDispatcher(sig_repo, base_url="http://127.0.0.1:9999", hook_token="tok")

        async def _fake_post(p: dict[str, Any]):
            calls.append(p)
            return responses.pop(0)

        dispatcher._post_hook = _fake_post  # type: ignore[method-assign]
        t_now = int(now.timestamp() * 1000)
        res1 = await dispatcher.flush_pending(now_ms=t_now)
        assert res1["pushed"] == 1
        await sig_repo.mark_pending_dismiss(act[0].signal_id, status="INVALIDATED", reason="价差回归", now_ms=t_now + 5_000)
        res2 = await dispatcher.flush_pending(now_ms=t_now + 6_000)
        assert res2["failed"] == 1
        # 退避到期后重试撤旧成功
        res3 = await dispatcher.flush_pending(now_ms=t_now + 20_000)
        assert res3["dismissed"] == 1
        assert calls[-1]["dismiss"] is True
        assert calls[-1]["source_version"] > calls[0]["source_version"]
    finally:
        await db.close()


def test_dynamic_multiplier_fr_formula_and_param_recommender_guards() -> None:
    # 1) 1000PEPE-PEPE（regressionValue=0.001, rateMultiply=1）不得误用 1:1 公式差 1000 倍
    op_mul, cp_mul, dc_mul = compute_fr_positions_dynamic(
        "1.0", "0.2", "SPREAD_REVERSION", regression_value=Decimal("0.001"), rate_multiply=Decimal("1")
    )
    assert Decimal("0.00098") < Decimal(op_mul) < Decimal("0.00100")
    assert Decimal(op_mul) < Decimal(cp_mul)
    assert dc_mul is False

    # 2) active_only=True 忽略已暂停的脏历史测试卡，且样本 <3 软放行不死锁
    cards = [
        {"name": "OLD-OLD", "type": "FR", "status": False, "regressionValue": "1", "rateMultiply": "1", "openPosition": "1.2", "closePosition": "0.9"},
        {"name": "LIVE-LIVE", "type": "FR", "status": True, "regressionValue": "1", "rateMultiply": "1", "openPosition": "0.97", "closePosition": "0.99"},
    ]
    assert verify_upstream_fr_cards(cards, active_only=False)[0] is False
    ok_soft, _msg = verify_upstream_fr_cards(cards, active_only=True, soft_if_few=True)
    assert ok_soft is True

    # 3) 行情回落低于手续费成本线时，SPREAD_REVERSION 推荐开仓线守住盈利底线不追低
    collapsed_opp = _mk_opp(open_pct=0.08, close_pct=0.0, fee_adj_pct=-0.12)  # fees=0.20%
    rec = recommend_astro_params(collapsed_opp, strategy_type="SPREAD_REVERSION", min_net_edge_pct=0.15)
    assert rec.card_variant in ("non_gc", "gc")
    assert rec.open_spread_pct >= rec.close_spread_pct + 0.20 + 0.15 - 1e-6
    assert any("二次脉冲" in w for w in rec.warnings)

    # 4) 负基差吃息模式自动锁定 disable_close=True 且严格满足 open > close
    neg_opp = _mk_opp(open_pct=-0.40, close_pct=-0.60, fee_adj_pct=-0.60)
    rec_f = recommend_astro_params(neg_opp, strategy_type="FUNDING_CARRY")
    assert rec_f.disable_close is True
    assert rec_f.open_spread_pct > rec_f.close_spread_pct


@pytest.mark.asyncio
async def test_draft_v2_sqlite_recovery_update_paused_empty_fingerprint_and_unified_attempts() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        # 1) 验证进程重启恢复：遗留 submitting 自动转 unknown（Fail-Closed）
        store1 = AstroDraftStore(db=db)
        now_ms = int(time.time() * 1000)
        rec, errs = store1.create_preview_draft(
            source="web_session",
            plan={"symbol": "BTCUSDT", "pair_type": "FR", "open_spread_pct": "1.0", "close_spread_pct": "0.2"},
            authoritative_pair={
                "name": "BTC-BTC", "type": "FR", "buyEx": "binance", "sellEx": "bybit",
                "status": False, "disableOpen": True, "disableClose": False,
                "openPosition": "0.990050", "closePosition": "0.998002",
                "regressionValue": "1", "rateMultiply": "1",
                "maxTradeUSDT": "10", "minNotional": "10", "maxNotional": "10", "leverage": "1",
            },
            expected_action="CREATE_PAUSED",
            now_ms=now_ms,
        )
        assert rec is not None and not errs
        rec.status = "submitting"
        await store1.persist(rec, now_ms=now_ms)

        store2 = AstroDraftStore(db=db)
        loaded = await store2.initialize_from_db(now_ms=now_ms + 5_000)
        assert loaded == 1
        recovered = await store2.get_async(rec.draft_id)
        assert recovered is not None and recovered.status == "unknown"

        # 2) 验证全状态指纹覆盖开关与持仓（修复 card_params_version 盲区）
        paused_empty = {
            "id": "card-1", "name": "1000PEPE-PEPE", "type": "FR",
            "buyEx": "binance", "sellEx": "bybit",
            "status": False, "disableOpen": True, "disableClose": False,
            "openPosition": "0.000990", "closePosition": "0.000998",
            "regressionValue": "0.001", "rateMultiply": "1",
            "maxTradeUSDT": "10", "minNotional": "10", "maxNotional": "10", "leverage": "1",
            "aExPosition": "0", "bExPosition": "0",
        }
        fp1 = card_full_state_fingerprint(paused_empty)
        enabled_card = dict(paused_empty, status=True, disableOpen=False)
        filled_card = dict(paused_empty, aExPosition="50")
        assert card_full_state_fingerprint(enabled_card) != fp1
        assert card_full_state_fingerprint(filled_card) != fp1

        # 3) 跨型 FF vs FR 与 aEffectiveHlDex 查重
        hl_existing = {
            "id": "hl-1", "name": "BTC", "type": "FF", "buyEx": "hl", "sellEx": "bybit",
            "aEffectiveHlDex": "xyz", "status": False, "disableOpen": True, "aExPosition": "0", "bExPosition": "0",
        }
        hl_planned_fr = {
            "name": "BTC-BTC", "type": "FR", "buyEx": "hl", "sellEx": "bybit", "aHlDex": "xyz",
        }
        conf = classify_route_conflict([hl_existing], hl_planned_fr, equivalent_bases=frozenset({("BTC", "BTC")}))
        assert conf.action == "BLOCKED_ACTIVE_OR_HOLDING"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_web_preview_update_paused_empty_concurrent_enable_blocks_and_attempts_ledger() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        token = "b" * 64
        totp = base64.b32encode(b"12345678901234567890").decode()
        app = FastAPI()
        app.state.db = db
        app.state.settings = Settings(
            environment="test",
            dashboard_password="pw",
            dashboard_totp_secret=totp,
            dashboard_api_token=token,
            astro_draft_hmac_secret="hmac-k",
            astro_dry_run_only=False,
            astro_manual_card_create=True,
        )

        class _FakeClient:
            def __init__(self) -> None:
                self.cards: list[dict[str, Any]] = [
                    {
                        "id": "card-pepe",
                        "name": "1000PEPE-PEPE",
                        "type": "FR",
                        "buyEx": "binance",
                        "sellEx": "bybit",
                        "status": False,
                        "disableOpen": True,
                        "disableClose": False,
                        "openPosition": "0.000990",
                        "closePosition": "0.000998",
                        "regressionValue": "0.001",
                        "rateMultiply": "1",
                        "maxTradeUSDT": "10",
                        "minNotional": "10",
                        "maxNotional": "10",
                        "leverage": "1",
                        "aExPosition": "0",
                        "bExPosition": "0",
                    }
                ]
                self.updated: list[dict[str, Any]] = []
                self.added: list[dict[str, Any]] = []

            async def list_pairs(self):
                return [dict(c) for c in self.cards]

            async def update_pair(self, pair: dict[str, Any]):
                self.updated.append(dict(pair))
                cid = pair.get("id")
                for idx, cur in enumerate(self.cards):
                    if cur.get("id") == cid:
                        self.cards[idx] = {**cur, **pair}
                        break

            async def add_pair(self, pair: dict[str, Any]):
                self.added.append(dict(pair))
                self.cards.append(dict(pair))

        fake = _FakeClient()
        app.state.astro_client = fake
        app.state.astro_alert_service = AstroAlertService(fake, app.state.settings)  # type: ignore[arg-type]
        app.state.astro_alert_service.attempts = AstroCardAttemptRepository(db)
        app.state.astro_draft_store = AstroDraftStore(db=db)
        app.include_router(routes_astro.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])

        client = TestClient(app)
        hdr = {"x-api-token": token}

        # 1) 预览命中同路线空仓暂停卡 -> UPDATE_PAUSED_EMPTY 且继承原卡 regressionValue=0.001
        r_prev = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "PEPEUSDT",
                "pair_type": "FR",
                "pair_name": "1000PEPE-PEPE",
                "buy_exchange": "binance",
                "sell_exchange": "bybit",
                "card_variant": "non_gc",
                "open_spread_pct": 1.5,
                "close_spread_pct": 0.3,
                "max_trade_usdt": 200,
                "min_notional": 10,
                "max_notional": 50,
                "leverage": 2,
            },
        )
        assert r_prev.status_code == 200, r_prev.text
        d = r_prev.json()
        assert d["expected_action"] == "UPDATE_PAUSED_EMPTY"
        assert d["authoritative_pair"]["regressionValue"] == "0.001"
        assert Decimal(d["authoritative_pair"]["openPosition"]) < Decimal("0.001")

        # 2) 在预览后、确认前模拟卡片被手机端开启（或产生持仓）-> 必须 409 拦截零写入！
        fake.cards[0]["status"] = True
        fake.cards[0]["disableOpen"] = False
        r_blocked = client.post(
            f"/api/astro/drafts/{d['draft_id']}/confirm",
            headers=hdr,
            json={"confirm_pair_name": "1000PEPE-PEPE", "expected_action": "UPDATE_PAUSED_EMPTY"},
        )
        assert r_blocked.status_code == 409
        assert fake.updated == []

        # 恢复暂停空仓后重新确认 -> 原地 update_pair 成功且仍强制暂停态
        fake.cards[0]["status"] = False
        fake.cards[0]["disableOpen"] = True
        r_ok = client.post(
            f"/api/astro/drafts/{d['draft_id']}/confirm",
            headers=hdr,
            json={"confirm_pair_name": "1000PEPE-PEPE", "expected_action": "UPDATE_PAUSED_EMPTY"},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert len(fake.updated) == 1
        assert fake.updated[0]["status"] is False and fake.updated[0]["disableOpen"] is True
        assert fake.updated[0]["regressionValue"] == "0.001"

        # 3) 统一 attempts 账本存在 unknown 记录时，CREATE_PAUSED 必须拒绝盲重试
        r_prev_new = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "ETHUSDT",
                "pair_type": "FF",
                "pair_name": "ETH",
                "buy_exchange": "binance",
                "sell_exchange": "bybit",
                "card_variant": "non_gc",
                "open_spread_pct": 1.2,
                "close_spread_pct": 0.2,
                "max_trade_usdt": 100,
                "min_notional": 10,
                "max_notional": 20,
                "leverage": 1,
            },
        )
        assert r_prev_new.status_code == 200, r_prev_new.text
        new_draft = r_prev_new.json()
        planned_eth = new_draft["authoritative_pair"]
        await app.state.astro_alert_service.attempts.mark_pending(planned_eth, source="manual", open_enabled=False)
        await app.state.astro_alert_service.attempts.mark(attempt_route_key(planned_eth), "unknown", "模拟历史未明")
        r_att_blk = client.post(
            f"/api/astro/drafts/{new_draft['draft_id']}/confirm",
            headers=hdr,
            json={"confirm_pair_name": "ETH", "expected_action": "CREATE_PAUSED"},
        )
        assert r_att_blk.status_code == 409 and "尝试账本" in r_att_blk.json()["detail"]
        assert fake.added == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_triage_dossier_partial_degradation_and_mute_dismisses_signal() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        token = "c" * 64
        totp = base64.b32encode(b"12345678901234567890").decode()
        app = FastAPI()
        app.state.db = db
        app.state.settings = Settings(
            environment="test",
            dashboard_password="pw",
            dashboard_totp_secret=totp,
            dashboard_api_token=token,
        )
        app.state.settings_repo = SettingsRepository(db)
        app.state.history_repo = OpportunityHistoryRepository(db)
        app.state.semi_signal_repo = SemiSignalRepository(db)
        app.state.semi_spread_baseline = RollingSpreadBaseline()
        app.state.event_intel_context = EventIntelContextReader("")

        now = datetime.now(UTC)
        opp = _mk_opp(symbol="BTCUSDT", open_pct=1.4, fee_adj_pct=1.2, now=now)

        class _FakeStore:
            def get_all_markets(self):
                return [
                    _mk_market("binance", "BTCUSDT", 99.95, 100.0, now=now),
                    _mk_market("okx", "BTCUSDT", 100.0, 100.05, now=now),
                    _mk_market("bybit", "BTCUSDT", 101.4, 101.45, now=now),
                ]

            def get_opportunities(self):
                return [opp]

        class _BrokenAstro:
            async def list_pairs_cached(self, max_age_seconds: float = 10.0):
                raise RuntimeError("astro unreachable")

        app.state.snapshot_store = _FakeStore()
        app.state.astro_client = _BrokenAstro()
        app.state.orderbook_validator = OrderBookDepthValidator([
            _SlowAdapter("binance", _mk_book("binance", [(99.9, 50)], [(100.0, 50)])),
            _SlowAdapter("bybit", _mk_book("bybit", [(101.4, 50)], [(101.5, 50)])),
        ])
        app.state.triage_dossier_service = TriageDossierService(
            baseline=app.state.semi_spread_baseline, event_intel=app.state.event_intel_context
        )
        app.include_router(routes_triage.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])

        client = TestClient(app)
        hdr = {"x-api-token": token}
        # Astro 不可达时研判单绝不 500，astro_context 优雅降级为 degraded，其余区块正常 ok
        r_dos = client.get(
            "/api/triage/dossier",
            headers=hdr,
            params={"symbol": "BTCUSDT", "buy_exchange": "binance", "sell_exchange": "bybit"},
        )
        assert r_dos.status_code == 200, r_dos.text
        body = r_dos.json()
        assert body["depth_ladder"]["status"] == "ok"
        assert body["venue_anchor"]["status"] == "ok"
        assert body["astro_context"]["status"] == "degraded"

        # 一键静音 2h 同步将活跃信号标为 pending_dismiss / dismissed
        engine = SemiSignalEngine(
            baseline=app.state.semi_spread_baseline,
            event_intel=app.state.event_intel_context,
            orderbook_validator=app.state.orderbook_validator,
            repo=app.state.semi_signal_repo,
            thresholds=SemiSignalThresholds(min_spread_pct=0.5, new_listing_min_spread_pct=0.5),
        )
        act = await engine.evaluate_spread_opportunities([opp], _FakeStore().get_all_markets(), RiskSettings(ticker_collision_symbols=[]), now=now)
        assert len(act) == 1
        r_mute = client.post(
            "/api/triage/mute",
            headers=hdr,
            json={"symbol": "BTCUSDT", "buy_exchange": "binance", "sell_exchange": "bybit", "duration_hours": 2},
        )
        assert r_mute.status_code == 200 and r_mute.json()["dismissed_signals"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_mobile_draft_p256_zero_write_and_kill_switch_inside_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        app = FastAPI()
        app.state.db = db
        app.state.settings = Settings(
            environment="test",
            dashboard_password="pw",
            mobile_card_control_enabled=True,
            mobile_card_create_enabled=True,
            astro_dry_run_only=False,
            astro_manual_card_create=True,
        )

        class _FakePush:
            def __init__(self) -> None:
                self.urgent: list[dict[str, Any]] = []

            async def send_urgent(self, **kwargs):
                self.urgent.append(kwargs)

        class _FakeAstro:
            def __init__(self) -> None:
                self.cards: list[dict[str, Any]] = []
                self.list_calls = 0
                self.added: list[dict[str, Any]] = []

            async def list_pairs(self):
                self.list_calls += 1
                return list(self.cards)

            async def add_pair(self, pair: dict[str, Any]):
                self.added.append(dict(pair))
                self.cards.append(dict(pair))

        fake_astro = _FakeAstro()
        fake_push = _FakePush()
        app.state.astro_client = fake_astro
        app.state.astro_alert_service = AstroAlertService(fake_astro, app.state.settings)  # type: ignore[arg-type]
        app.state.astro_alert_service.attempts = AstroCardAttemptRepository(db)
        app.state.astro_draft_store = AstroDraftStore(db=db)
        app.state.mobile_alert_repo = MobileAlertRepository(db)
        app.state.mobile_push = fake_push
        app.state.mobile_card_control = MobileCardControl(MobileOpsRepository(db), app.state)

        async def _fake_require_session(request: Request):
            request.state.auth_session_hash = "sess-hash-1"

        monkeypatch.setattr(routes_mobile, "require_session", _fake_require_session)
        app.dependency_overrides[security_require_session] = _fake_require_session
        app.include_router(routes_mobile.router, prefix="/api")

        client = TestClient(app)
        preview_body = {
            "symbol": "ETHUSDT",
            "pair_type": "FF",
            "pair_name": "ETH",
            "buy_exchange": "binance",
            "sell_exchange": "bybit",
            "card_variant": "non_gc",
            "open_spread_pct": 1.2,
            "close_spread_pct": 0.2,
            "max_trade_usdt": 100,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 1,
        }

        # #T036 默认关闭建暂停卡二次验证；本用例显式开启以验证严格 P-256 门禁与锁内并发拦截
        await app.state.mobile_card_control.repo.set_draft_create_require_unlock(True)

        # 1) 未过 P-256 解锁窗：/preview 必须 403 且零写库、零调 Astro list_pairs
        r_unauth = client.post("/api/mobile/astro/drafts/preview", json=preview_body)
        assert r_unauth.status_code == 403
        assert fake_astro.list_calls == 0
        assert app.state.astro_draft_store.list_recent() == []

        # 2) 模拟合法 P-256 解锁窗口 -> /preview 落库成功，随后触发急停 /ops/kill -> /confirm 必须被拦截零写入！
        from app.services.mobile_card_control import UnlockWindow

        app.state.mobile_card_control._windows["sess-hash-1"] = UnlockWindow(time.time() + 300, "设备签名")
        r_prev = client.post("/api/mobile/astro/drafts/preview", json=preview_body)
        assert r_prev.status_code == 200, r_prev.text
        did = r_prev.json()["draft_id"]

        # 急停触发后，confirm 必须 503 且绝不写入 Astro
        r_kill = client.post("/api/mobile/ops/kill")
        assert r_kill.status_code == 200
        r_after_kill = client.post(
            f"/api/mobile/astro/drafts/{did}/confirm",
            json={"confirm_pair_name": "ETH", "expected_action": "CREATE_PAUSED"},
        )
        assert r_after_kill.status_code == 503
        assert fake_astro.added == []

        # 3) 锁内并发急停/锁定防穿透实测：confirm 等待 pair_lock 期间触发 /ops/lock，释放锁后必须 409/403 拦截零写入
        await app.state.mobile_card_control.set_runtime_switch(True, "web")
        app.state.mobile_card_control._windows["sess-hash-1"] = UnlockWindow(time.time() + 300, "设备签名")
        r_prev2 = client.post("/api/mobile/astro/drafts/preview", json=preview_body)
        assert r_prev2.status_code == 200
        did2 = r_prev2.json()["draft_id"]

        # 使用同一个 asyncio 事件循环直接并发测试：先占住统一 pair_lock("ETH")，再并发触发 confirm 与 lock
        from app.api.routes_astro import AstroDraftConfirmRequest

        eth_lock = app.state.astro_alert_service.pair_lock("ETH")
        async with eth_lock:
            # 构造与真实路由等价的 session_operation + 锁内复核调用
            req_scope = {"type": "http", "app": app, "headers": [], "method": "POST", "path": f"/api/mobile/astro/drafts/{did2}/confirm"}
            fake_req = Request(req_scope)
            fake_req.state.auth_session_hash = "sess-hash-1"
            with app.state.mobile_card_control.session_operation("sess-hash-1") as s_gen:
                fake_req.state.ops_session_gen = s_gen
                task_confirm = asyncio.create_task(
                    routes_mobile.mobile_confirm_astro_draft(
                        did2,
                        AstroDraftConfirmRequest(confirm_pair_name="ETH", expected_action="CREATE_PAUSED"),
                        fake_req,
                    )
                )
                await asyncio.sleep(0.05)  # 让 confirm 阻塞在 pair_lock("ETH") 处
                await app.state.mobile_card_control.lock("sess-hash-1")
                # 释放锁后，confirm 在锁内必须被 _lock_inside_guard 拦截（403 或 409），严禁写 Astro！
                eth_lock.release()
                try:
                    with pytest.raises(Exception) as exc_info:
                        await task_confirm
                    assert getattr(exc_info.value, "status_code", None) in (403, 409)
                finally:
                    await eth_lock.acquire()
        assert fake_astro.added == []

        # 4) 重新解锁 -> confirm 成功建暂停卡并发送紧急审计推送
        app.state.mobile_card_control._windows["sess-hash-1"] = UnlockWindow(time.time() + 300, "设备签名")
        r_ok = client.post(
            f"/api/mobile/astro/drafts/{did2}/confirm",
            json={"confirm_pair_name": "ETH", "expected_action": "CREATE_PAUSED"},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert len(fake_astro.added) == 1
        assert fake_astro.added[0]["status"] is False and fake_astro.added[0]["disableOpen"] is True
        assert any("手机端新建暂停卡" in item["title"] for item in fake_push.urgent)
    finally:
        await db.close()


# =====================================================================
# L2 红队审 Diff 专项对抗回归测试（覆盖全部 13 项修复）
# =====================================================================


@pytest.mark.asyncio
async def test_redteam_mobile_readonly_session_scope_middleware_real_cookie() -> None:
    """P0 #1: 真实 SessionScopeMiddleware + AuthStore mobile_readonly Cookie 放行 /preview 与 /{id}/confirm 且拦截非手机路由。"""
    from app.core.security import COOKIE_NAME, SessionScopeMiddleware
    from app.db.auth import AuthStore, session_hash
    from app.services.mobile_card_control import UnlockWindow

    db = await connect_database(":memory:")
    await initialize_schema(db)
    auth_store = await AuthStore.open(":memory:")
    try:
        totp = base64.b32encode(b"12345678901234567890").decode()
        app = FastAPI()
        app.add_middleware(SessionScopeMiddleware)
        app.state.db = db
        app.state.auth_store = auth_store
        app.state.settings = Settings(
            environment="test",
            dashboard_password="pw",
            dashboard_totp_secret=totp,
            mobile_card_control_enabled=True,
            mobile_card_create_enabled=True,
            astro_dry_run_only=False,
            astro_manual_card_create=True,
        )
        app.state.settings_repo = SettingsRepository(db)
        app.state.history_repo = OpportunityHistoryRepository(db)
        app.state.semi_signal_repo = SemiSignalRepository(db)
        app.state.semi_spread_baseline = RollingSpreadBaseline()
        app.state.event_intel_context = EventIntelContextReader("")

        now = datetime.now(UTC)
        opp = _mk_opp(symbol="ETHUSDT", open_pct=1.2, fee_adj_pct=1.0, now=now)

        class _Store:
            def get_all_markets(self):
                return [
                    _mk_market("binance", "ETHUSDT", 99.95, 100.0, now=now),
                    _mk_market("okx", "ETHUSDT", 100.0, 100.05, now=now),
                    _mk_market("bybit", "ETHUSDT", 101.2, 101.25, now=now),
                ]

            def get_opportunities(self):
                return [opp]

        class _FakeAstro:
            def __init__(self) -> None:
                self.cards: list[dict[str, Any]] = []
                self.added: list[dict[str, Any]] = []

            async def list_pairs(self):
                return list(self.cards)

            async def list_pairs_cached(self, max_age_seconds: float = 10.0):
                return list(self.cards)

            async def add_pair(self, pair: dict[str, Any]):
                self.added.append(dict(pair))
                self.cards.append(dict(pair))

        fake_astro = _FakeAstro()
        app.state.snapshot_store = _Store()
        app.state.astro_client = fake_astro
        app.state.astro_alert_service = AstroAlertService(fake_astro, app.state.settings)  # type: ignore[arg-type]
        app.state.astro_alert_service.attempts = AstroCardAttemptRepository(db)
        app.state.astro_draft_store = AstroDraftStore(db=db)
        app.state.mobile_alert_repo = MobileAlertRepository(db)
        app.state.mobile_card_control = MobileCardControl(MobileOpsRepository(db), app.state)
        app.state.triage_dossier_service = TriageDossierService(
            baseline=app.state.semi_spread_baseline, event_intel=app.state.event_intel_context
        )
        app.include_router(routes_mobile.router, prefix="/api")
        app.include_router(routes_astro.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])

        # 直接在 AuthStore 签发真实 mobile_readonly 会话 Cookie
        raw_token = "a1" * 32
        sess_h = session_hash(raw_token)
        now_s = time.time()
        await auth_store.db.execute(
            "INSERT INTO auth_sessions (id_hash, created_at, expires_at, last_seen_at, ip, user_agent, scope) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sess_h, now_s, now_s + 3600, now_s, "127.0.0.1", "astro-mobile", "mobile_readonly"),
        )
        await auth_store.db.commit()

        client = TestClient(app)
        cookies = {COOKIE_NAME: raw_token}

        # 1) mobile_readonly 仍被阻断访问管理端 /api/astro/drafts
        r_admin = client.get("/api/astro/drafts", cookies=cookies)
        assert r_admin.status_code == 403 and "手机只读" in r_admin.json()["detail"]

        # 2) GET /api/mobile/triage/dossier 放行 200
        r_dos = client.get(
            "/api/mobile/triage/dossier",
            cookies=cookies,
            params={"symbol": "ETHUSDT", "buy_exchange": "binance", "sell_exchange": "bybit"},
        )
        assert r_dos.status_code == 200, r_dos.text

        # 3) 开启建暂停卡二次验证（#T036）且未解锁时 POST /preview 抵达业务层（返回"请先解锁"，而非中间件"手机只读会话无权访问"）
        await app.state.mobile_card_control.repo.set_draft_create_require_unlock(True)
        preview_body = {
            "symbol": "ETHUSDT",
            "pair_type": "FF",
            "pair_name": "ETH",
            "buy_exchange": "binance",
            "sell_exchange": "bybit",
            "card_variant": "non_gc",
            "open_spread_pct": 1.1,
            "close_spread_pct": 0.1,
            "max_trade_usdt": 100,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 1,
        }
        r_locked = client.post("/api/mobile/astro/drafts/preview", cookies=cookies, json=preview_body)
        assert r_locked.status_code == 403 and "请先解锁" in r_locked.json()["detail"]

        # 4) P-256 解锁后 /preview 与 /confirm 经真实 SessionScopeMiddleware 全部成功 200
        app.state.mobile_card_control._windows[sess_h] = UnlockWindow(time.time() + 300, "设备签名")
        r_prev = client.post("/api/mobile/astro/drafts/preview", cookies=cookies, json=preview_body)
        assert r_prev.status_code == 200, r_prev.text
        did = r_prev.json()["draft_id"]

        r_conf = client.post(
            f"/api/mobile/astro/drafts/{did}/confirm",
            cookies=cookies,
            json={"confirm_pair_name": "ETH", "expected_action": "CREATE_PAUSED"},
        )
        assert r_conf.status_code == 200, r_conf.text
        assert len(fake_astro.added) == 1
    finally:
        await auth_store.close()
        await db.close()


@pytest.mark.asyncio
async def test_redteam_multiplier_fr_lock_reverse_sf_and_requires_fr_gates() -> None:
    """P0 #2: 1000PEPE-PEPE 自动锁 FR regressionValue、禁选 FF、反向 SF 422 拒建、身份门禁拦截。"""
    from app.models.market_identity import PairCapabilities, PairValidationResult

    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        token = "d" * 64
        totp = base64.b32encode(b"12345678901234567890").decode()
        now = datetime.now(UTC)
        pepe_opp = _mk_opp(
            symbol="PEPEUSDT",
            buy_ex="binance",
            sell_ex="bybit",
            buy_raw="1000PEPEUSDT",
            sell_raw="PEPEUSDT",
            open_pct=1.2,
            fee_adj_pct=1.0,
            now=now,
        ).model_copy(update={"buy_price_multiplier": 1000.0, "sell_price_multiplier": 1.0})

        rec_pepe = recommend_astro_params(pepe_opp, strategy_type="SPREAD_REVERSION")
        assert rec_pepe.pair_type == "FR"
        assert rec_pepe.pair_name == "1000PEPE-PEPE"
        assert rec_pepe.regression_value == "0.001"
        assert rec_pepe.can_create_paused is True

        # 反向 SF（买合约卖现货）：推荐端明确标记不可建暂停卡
        rev_sf = _mk_opp(
            opp_type=OpportunityType.SF,
            symbol="SOLUSDT",
            buy_mt=MarketType.FUTURE,
            sell_mt=MarketType.SPOT,
            open_pct=1.2,
            fee_adj_pct=1.0,
            now=now,
        )
        rec_rev = recommend_astro_params(rev_sf, strategy_type="SPREAD_REVERSION")
        assert rec_rev.can_create_paused is False

        # 未过 manual_card 身份门禁的标的
        blocked_opp = _mk_opp(symbol="COLLUSDT", open_pct=1.5, fee_adj_pct=1.2, now=now).model_copy(
            update={
                "identity_enforced": True,
                "validation": PairValidationResult(
                    identity_relation="different",
                    capabilities=PairCapabilities(
                        strategy_alert=False,
                        manual_card=False,
                        automatic_card=False,
                    ),
                    validated_at=now,
                    expires_at=now + timedelta(minutes=5),
                ),
            }
        )

        class _Store:
            def get_all_markets(self):
                return []

            def get_opportunities(self):
                return [pepe_opp, blocked_opp]

        class _FakeAstro:
            async def list_pairs(self):
                return []

        app = FastAPI()
        app.state.db = db
        app.state.settings = Settings(
            environment="test",
            dashboard_password="pw",
            dashboard_totp_secret=totp,
            dashboard_api_token=token,
            astro_dry_run_only=False,
            astro_manual_card_create=True,
        )
        app.state.snapshot_store = _Store()
        app.state.astro_client = _FakeAstro()
        app.state.astro_draft_store = AstroDraftStore(db=db)
        app.include_router(routes_astro.router, prefix="/api", dependencies=[Depends(require_dashboard_password)])

        client = TestClient(app)
        hdr = {"x-api-token": token}

        # 1) 1000PEPE-PEPE 强选 FF 必须 422 拒建
        r_ff = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "PEPEUSDT",
                "pair_type": "FF",
                "pair_name": "PEPE",
                "buy_exchange": "binance",
                "sell_exchange": "bybit",
                "buy_raw_symbol": "1000PEPEUSDT",
                "sell_raw_symbol": "PEPEUSDT",
                "card_variant": "non_gc",
                "open_spread_pct": 1.0,
                "close_spread_pct": 0.1,
                "max_trade_usdt": 50,
                "min_notional": 10,
                "max_notional": 20,
                "leverage": 1,
            },
        )
        assert r_ff.status_code == 422 and "FR" in str(r_ff.json()["detail"])

        # 2) 1000PEPE-PEPE 选 FR 且省略 regression_value -> 自动锁定实时倍率 0.001（绝不回退 "1"）
        r_fr_ok = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "PEPEUSDT",
                "pair_type": "FR",
                "pair_name": "1000PEPE-PEPE",
                "buy_exchange": "binance",
                "sell_exchange": "bybit",
                "buy_raw_symbol": "1000PEPEUSDT",
                "sell_raw_symbol": "PEPEUSDT",
                "card_variant": "non_gc",
                "open_spread_pct": 1.0,
                "close_spread_pct": 0.1,
                "max_trade_usdt": 50,
                "min_notional": 10,
                "max_notional": 20,
                "leverage": 1,
            },
        )
        assert r_fr_ok.status_code == 200, r_fr_ok.text
        pair_out = r_fr_ok.json()["authoritative_pair"]
        assert pair_out["regressionValue"] == "0.001"
        assert float(pair_out["openPosition"]) < 0.002

        # 3) 客户端误传 regression_value="1" 与实时倍率 0.001 冲突 -> 422 拦截防错 1000 倍
        r_fr_bad = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "PEPEUSDT",
                "pair_type": "FR",
                "pair_name": "1000PEPE-PEPE",
                "buy_exchange": "binance",
                "sell_exchange": "bybit",
                "buy_raw_symbol": "1000PEPEUSDT",
                "sell_raw_symbol": "PEPEUSDT",
                "card_variant": "non_gc",
                "open_spread_pct": 1.0,
                "close_spread_pct": 0.1,
                "max_trade_usdt": 50,
                "min_notional": 10,
                "max_notional": 20,
                "leverage": 1,
                "regression_value": "1",
            },
        )
        assert r_fr_bad.status_code == 422 and "倍率" in str(r_fr_bad.json()["detail"])

        # 4) 反向 SF（buy_market_type=future, sell_market_type=spot）-> 422 拒建
        r_rev = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "SOLUSDT",
                "pair_type": "SF",
                "pair_name": "SOL",
                "buy_exchange": "binance",
                "sell_exchange": "bybit",
                "buy_market_type": "future",
                "sell_market_type": "spot",
                "card_variant": "non_gc",
                "open_spread_pct": 1.0,
                "close_spread_pct": 0.1,
                "max_trade_usdt": 50,
                "min_notional": 10,
                "max_notional": 20,
                "leverage": 1,
            },
        )
        assert r_rev.status_code == 422 and "反向 SF" in str(r_rev.json()["detail"])

        # 5) 未过 manual_card 身份门禁 -> 422 拒建
        r_id = client.post(
            "/api/astro/drafts/preview",
            headers=hdr,
            json={
                "symbol": "COLLUSDT",
                "pair_type": "FF",
                "pair_name": "COLL",
                "buy_exchange": "binance",
                "sell_exchange": "bybit",
                "card_variant": "non_gc",
                "open_spread_pct": 1.0,
                "close_spread_pct": 0.1,
                "max_trade_usdt": 50,
                "min_notional": 10,
                "max_notional": 20,
                "leverage": 1,
            },
        )
        assert r_id.status_code == 422 and "manual_card" in str(r_id.json()["detail"])
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_redteam_no_5s_pingdeck_popup_storm_and_push_failed_state(caplog: pytest.LogCaptureFixture) -> None:
    """P0 #4 & P1 #10: 活跃信号 5s 刷新不重置 pending_push/source_version；永久失败标 push_failed 并记告警日志。"""
    import httpx
    from app.services.semi_signal_engine import SemiAutoSignalCandidate

    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        sent: list[dict[str, Any]] = []
        status_to_return = 200

        async def _handler(req: httpx.Request) -> httpx.Response:
            sent.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(status_to_return, json={"ok": status_to_return == 200})

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        dispatcher = SemiSignalDispatcher(repo, base_url="http://pingdeck.local", hook_token="tok-secret-xyz", client=http_client)

        t0 = 1_760_000_000_000
        cand1 = SemiAutoSignalCandidate(
            signal_id="sig001",
            signal_key="semi:spread_reversion:SOLUSDT:FF:binance:future:main:bybit:future:main",
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="SOLUSDT",
            pair_type="FF",
            route={"buy_exchange": "binance", "buy_market_type": "future", "sell_exchange": "bybit", "sell_market_type": "future"},
            metrics={"open_spread_pct": 1.1, "net_edge_pct": 0.50},
            red_flags=(),
            score=75.0,
            expires_at_ms=t0 + 120_000,
            created_at_ms=t0,
        )
        r1 = await repo.upsert_actionable(cand1, now_ms=t0)
        assert r1["delivery_state"] == "pending_push" and r1["source_version"] == 1
        assert (await dispatcher.flush_pending(now_ms=t0))["pushed"] == 1
        assert len(sent) == 1

        # 5 秒后同信号再次命中（边际微变 0.50 -> 0.55）：只静默刷新指标，绝不重推、不递增版本、不顺延过期时间！
        cand2 = SemiAutoSignalCandidate(
            signal_id="sig002",
            signal_key=cand1.signal_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="SOLUSDT",
            pair_type="FF",
            route=cand1.route,
            metrics={"open_spread_pct": 1.15, "net_edge_pct": 0.55},
            red_flags=(),
            score=78.0,
            expires_at_ms=t0 + 125_000,
            created_at_ms=t0 + 5_000,
        )
        r2 = await repo.upsert_actionable(cand2, now_ms=t0 + 5_000)
        assert r2["signal_id"] == "sig001"
        assert r2["delivery_state"] == "active_pushed"
        assert r2["source_version"] == 1
        assert r2["expires_at_ms"] == t0 + 120_000
        assert r2["metrics"]["net_edge_pct"] == 0.55
        assert "_last_pushed_net_edge_pct" not in r2["metrics"]
        assert (await dispatcher.flush_pending(now_ms=t0 + 5_000))["pushed"] == 0
        assert len(sent) == 1

        # 35 秒后边际显著扩大 +0.35%（0.50 -> 0.85）：允许升级重推并递增 source_version=2
        cand3 = SemiAutoSignalCandidate(
            signal_id="sig003",
            signal_key=cand1.signal_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="SOLUSDT",
            pair_type="FF",
            route=cand1.route,
            metrics={"open_spread_pct": 1.50, "net_edge_pct": 0.85},
            red_flags=(),
            score=90.0,
            expires_at_ms=t0 + 155_000,
            created_at_ms=t0 + 35_000,
        )
        r3 = await repo.upsert_actionable(cand3, now_ms=t0 + 35_000)
        assert r3["delivery_state"] == "pending_push" and r3["source_version"] == 2
        assert (await dispatcher.flush_pending(now_ms=t0 + 35_000))["pushed"] == 1
        assert len(sent) == 2

        # 永久失败（HTTP 401）必须标为 push_failed（而非 dismissed），且输出 WARNING 日志
        status_to_return = 401
        cand_fail = SemiAutoSignalCandidate(
            signal_id="sig_fail",
            signal_key="semi:spread_reversion:BTCUSDT:FF:binance:future:main:bybit:future:main",
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="BTCUSDT",
            pair_type="FF",
            route=cand1.route,
            metrics={"open_spread_pct": 1.2, "net_edge_pct": 0.60},
            red_flags=(),
            score=80.0,
            expires_at_ms=t0 + 120_000,
            created_at_ms=t0,
        )
        await repo.upsert_actionable(cand_fail, now_ms=t0)
        with caplog.at_level("WARNING"):
            res_fail = await dispatcher.flush_pending(now_ms=t0)
        assert res_fail["failed"] == 1
        row_fail = await repo.get("sig_fail")
        assert row_fail is not None and row_fail["delivery_state"] == "push_failed"
        assert any("PingDeck semi-opp push failed" in rec.message for rec in caplog.records)
        await http_client.aclose()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_redteam_cross_variant_hl_dex_conflict_shielded_cancel_and_mobile_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #6, #7, #9: 跨变体/异 HL DEX 冲突 409、CancelledError 双表落 unknown、超时回查严校倍率、手机端 20次/分 限频。"""
    from app.services.astro_drafts import classify_route_conflict
    from app.services.mobile_card_control import UnlockWindow
    from app.tools.astro_pause_card import _card_matches_exact_params

    # 1) 跨变体（gc-binance->gc-bybit 已存在时规划 binance->bybit）阻断防双倍敞口
    existing_gc = [
        {"id": "c-gc", "name": "ETH", "type": "FF", "buyEx": "gc-binance", "sellEx": "gc-bybit", "status": False, "disableOpen": True, "aExPosition": "0", "bExPosition": "0"}
    ]
    planned_non_gc = {"name": "ETH", "type": "FF", "buyEx": "binance", "sellEx": "bybit"}
    res_gc = classify_route_conflict(existing_gc, planned_non_gc)
    assert res_gc.action == "BLOCKED_ACTIVE_OR_HOLDING" and "跨变体" in res_gc.reason

    # 2) 同所异 HL 子 DEX（hl main vs hl xyz）阻断
    existing_hl = [
        {"id": "c-hl", "name": "EWY-EWY", "type": "FR", "buyEx": "hl", "sellEx": "bybit", "aHlDex": "main", "status": False, "disableOpen": True, "aExPosition": "0", "bExPosition": "0"}
    ]
    planned_hl_xyz = {"name": "EWY-EWY", "type": "FR", "buyEx": "hl", "sellEx": "bybit", "aHlDex": "xyz"}
    res_hl = classify_route_conflict(existing_hl, planned_hl_xyz)
    assert res_hl.action == "BLOCKED_ACTIVE_OR_HOLDING" and "子 DEX" in res_hl.reason

    # 3) _card_matches_exact_params 必须校验 type / regressionValue / rateMultiply
    exp_fr = {
        "type": "FR", "status": False, "disableOpen": True, "disableClose": False,
        "openPosition": "0.00099", "closePosition": "0.001", "leverage": "1",
        "maxTradeUSDT": "50", "minNotional": "10", "maxNotional": "20",
        "regressionValue": "0.001", "rateMultiply": "1",
    }
    assert _card_matches_exact_params(dict(exp_fr, regressionValue="1"), exp_fr) is False
    assert _card_matches_exact_params(dict(exp_fr, type="FF"), exp_fr) is False
    assert _card_matches_exact_params(dict(exp_fr), exp_fr) is True

    # 4) CancelledError 中断 add_pair 时，astro_drafts 与 astro_card_attempts 双表必须均安全落盘 unknown
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        app = FastAPI()
        app.state.db = db
        app.state.settings = Settings(
            environment="test",
            dashboard_password="pw",
            mobile_card_control_enabled=True,
            mobile_card_create_enabled=True,
            astro_dry_run_only=False,
            astro_manual_card_create=True,
        )

        class _CancelAstro:
            async def list_pairs(self):
                return []

            async def add_pair(self, pair: dict[str, Any]):
                raise asyncio.CancelledError("simulated cancel during add")

        fake_astro = _CancelAstro()
        app.state.astro_client = fake_astro
        app.state.astro_alert_service = AstroAlertService(fake_astro, app.state.settings)  # type: ignore[arg-type]
        app.state.astro_alert_service.attempts = AstroCardAttemptRepository(db)
        app.state.astro_draft_store = AstroDraftStore(db=db)
        app.state.mobile_alert_repo = MobileAlertRepository(db)
        app.state.mobile_card_control = MobileCardControl(MobileOpsRepository(db), app.state)

        async def _fake_session(request: Request):
            request.state.auth_session_hash = "sess-rl"

        monkeypatch.setattr(routes_mobile, "require_session", _fake_session)
        app.dependency_overrides[security_require_session] = _fake_session
        app.include_router(routes_mobile.router, prefix="/api")

        req_scope = {"type": "http", "app": app, "headers": [], "method": "POST", "path": "/api/mobile/astro/drafts/preview"}
        fake_req = Request(req_scope)
        fake_req.state.auth_session_hash = "sess-rl"
        app.state.mobile_card_control._windows["sess-rl"] = UnlockWindow(time.time() + 300, "设备签名")

        prev_res = await routes_mobile.mobile_preview_astro_draft(
            routes_astro.AstroDraftPreviewRequest(
                symbol="SOLUSDT",
                pair_type="FF",
                pair_name="SOL",
                buy_exchange="binance",
                sell_exchange="bybit",
                card_variant="non_gc",
                open_spread_pct=1.0,
                close_spread_pct=0.1,
                max_trade_usdt=50,
                min_notional=10,
                max_notional=20,
                leverage=1,
            ),
            fake_req,
        )
        did = prev_res["draft_id"]
        att_key = attempt_route_key(prev_res["authoritative_pair"])
        with pytest.raises(asyncio.CancelledError):
            await routes_mobile.mobile_confirm_astro_draft(
                did,
                routes_astro.AstroDraftConfirmRequest(confirm_pair_name="SOL", expected_action="CREATE_PAUSED"),
                fake_req,
            )

        # 验证 SQLite 双表均已原子落盘 unknown（不是 submitting/pending）
        async with db.execute("SELECT status FROM astro_drafts WHERE draft_id=?", (did,)) as cur:
            row_d = await cur.fetchone()
        assert row_d is not None and row_d["status"] == "unknown"
        att_row = await app.state.astro_alert_service.attempts.get(att_key)
        assert att_row is not None and att_row["state"] == "unknown"

        # 5) 手机端限频：同会话 60s 内超过 20 次预览/确认操作返回 429
        # 前面已消耗 2 次（preview + confirm），再打 18 次后第 21 次必返 429
        client = TestClient(app)
        preview_json = {
            "symbol": "SOLUSDT",
            "pair_type": "FF",
            "pair_name": "SOL",
            "buy_exchange": "binance",
            "sell_exchange": "bybit",
            "card_variant": "non_gc",
            "open_spread_pct": 1.0,
            "close_spread_pct": 0.1,
            "max_trade_usdt": 50,
            "min_notional": 10,
            "max_notional": 20,
            "leverage": 1,
        }
        for _ in range(18):
            r = client.post("/api/mobile/astro/drafts/preview", json=preview_json)
            assert r.status_code == 200
        r_21 = client.post("/api/mobile/astro/drafts/preview", json=preview_json)
        assert r_21.status_code == 429
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_redteam_hip3_non_hl_filter_chunked_backfill_and_clean_legacy_cutover(tmp_path: Path) -> None:
    """P1 #8, P2 #11, P2 #12: hip3_guardrails 不误杀非 HL 路线、分片回填全量加载、旧推送切流跳诊断+干净电话+正常冷却。"""
    from zoneinfo import ZoneInfo

    from app.db.repositories import AlertEventRepository
    from app.main import _process_alert_match
    from app.models.alert import AlertRule
    from app.models.settings import AlertMessageTemplateSettings
    from app.services.alert_delivery_store import AlertDeliveryStore
    from app.services.alert_engine import AlertEngine, AlertMatch
    from app.services.alert_metrics import observe_alert_metrics
    from app.services.big_spread_alert import BIG_SPREAD_RULE_ID, BigSpreadAlertEngine

    # 1) P2 #11: hip3_guardrails 命中 HIT/GUARD 时只拦 HL 路线，不拦 Bybit<->OKX 非 HL 路线
    now_ms = int(time.time() * 1000)
    (tmp_path / "active_context.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at_ms": now_ms,
                "hip3_guardrails": [
                    {"asset": "EWY", "coin": "xyz:EWY", "state": "HIT", "detail": "locked at floor"},
                    {"asset": "URNM", "coin": "xyz:URNM", "state": "GUARD", "detail": "near floor"},
                ],
            }
        ),
        encoding="utf-8",
    )
    reader = EventIntelContextReader(tmp_path, stale_seconds=30.0)
    ctx_non_hl = reader.get_symbol_context("EWYUSDT", exchanges=("bybit", "okx"), now_ms=now_ms)
    assert not any(f.code == "HIP3_GUARDRAIL_HIT" for f in ctx_non_hl.red_flags)
    ctx_hl = reader.get_symbol_context("EWYUSDT", exchanges=("hyperliquid", "bybit"), now_ms=now_ms)
    assert any(f.code == "HIP3_GUARDRAIL_HIT" and f.severity == "hard" for f in ctx_hl.red_flags)
    ctx_hl_guard = reader.get_symbol_context("URNMUSDT", exchanges=("hyperliquid", "bybit"), now_ms=now_ms)
    assert any(f.code == "HIP3_GUARDRAIL_HIT" and f.severity == "warning" for f in ctx_hl_guard.red_flags)

    # 2) P2 #12: 分片键集回填跨越多个 chunk_size 完整加载全部行
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        now = datetime.now(UTC)
        hist_repo = OpportunityHistoryRepository(db)
        rows = []
        for idx in range(250):
            obs = now - timedelta(minutes=260 - idx)
            opp_i = _mk_opp(symbol="ETHUSDT", open_pct=0.2 + (idx % 5) * 0.02, now=obs)
            rows.append(hist_repo.row_from_opportunity(opp_i, obs))
        await hist_repo.insert_many(rows)
        bl = RollingSpreadBaseline()
        loaded = await bl.backfill_from_history(db, now=now, chunk_size=200)
        assert loaded == 250

        # 3) P1 #8: semi_signal_supersede_legacy_spread_push=True 切流验证
        app = FastAPI()
        app.state.alert_engine = AlertEngine()
        app.state.big_spread_alert_engine = BigSpreadAlertEngine()
        diag_calls = 0
        feishu_alerts = 0
        phone_texts: list[str] = []

        class _DiagSpy:
            async def diagnose_opportunity(self, *args, **kwargs):
                nonlocal diag_calls
                diag_calls += 1
                raise AssertionError("切流开启后不应调用 20s 外部充提诊断")

        class _FeishuSpy:
            async def send_alert(self, *args, **kwargs):
                nonlocal feishu_alerts
                feishu_alerts += 1

            async def send_phone_urgent_text(self, text: str):
                phone_texts.append(text)

        opp_live = _mk_opp(symbol="SOLUSDT", open_pct=8.5, fee_adj_pct=8.2, now=now)

        class _SnapStore:
            def get_opportunities(self):
                return [opp_live]

        app.state.snapshot_store = _SnapStore()
        app.state.trade_availability_service = _DiagSpy()
        app.state.feishu_notifier = _FeishuSpy()
        app.state.feishu_live_send_enabled = True
        app.state.settings_repo = SettingsRepository(db)

        sh_hour = datetime.now(ZoneInfo("Asia/Shanghai")).hour
        risk = RiskSettings(
            big_spread_alert_enabled=True,
            big_spread_alert_pct=3.0,
            big_spread_alert_cooldown_seconds=600,
            big_spread_phone_enabled=True,
            big_spread_phone_min_spread_pct=5.0,
            big_spread_phone_start_hour=sh_hour,
            big_spread_phone_end_hour=(sh_hour + 1) % 24,
            big_spread_phone_max_per_night=5,
            big_spread_phone_new_symbol_days=0,
        )
        await app.state.settings_repo.set_risk_settings(risk)

        delivery_store = AlertDeliveryStore(db)
        event_repo = AlertEventRepository(db)
        write_lock = asyncio.Lock()
        app_settings = Settings(
            environment="test",
            semi_signal_supersede_legacy_spread_push=True,
        )

        # (a) 普通价差规则：跳过诊断、零发飞书、事件为 muted，但 alert_engine 记录正常冷却 _last_sent
        normal_rule = AlertRule(id="r-normal", name="常规价差", types=["FF"], min_open_spread_pct=0.5, cooldown_seconds=600)
        normal_match = AlertMatch(normal_rule, opp_live, [observe_alert_metrics(opp_live, now)])
        ok1 = await _process_alert_match(
            app, normal_match, risk, AlertMessageTemplateSettings(), delivery_store, event_repo, write_lock, app_settings
        )
        assert ok1 is True
        assert diag_calls == 0 and feishu_alerts == 0
        norm_state = app.state.alert_engine.export_state(f"r-normal:{opp_live.id}")
        assert norm_state.last_sent_at is not None and norm_state.retry_attempts == 0

        # (b) 大价差规则：跳过诊断、零发飞书、夜间电话末行保持干净无接管后缀，且进入正常冷却
        big_rule = AlertRule(id=BIG_SPREAD_RULE_ID, name="大价差提醒", types=["FF"], min_open_spread_pct=3.0, cooldown_seconds=600)
        big_match = AlertMatch(big_rule, opp_live, [observe_alert_metrics(opp_live, now)])
        ok2 = await _process_alert_match(
            app, big_match, risk, AlertMessageTemplateSettings(), delivery_store, event_repo, write_lock, app_settings
        )
        assert ok2 is True
        assert diag_calls == 0 and feishu_alerts == 0
        assert len(phone_texts) == 1
        assert "已由半自动 semi-opp 接管" not in phone_texts[0]
        big_state = app.state.big_spread_alert_engine.export_state(f"{BIG_SPREAD_RULE_ID}:{opp_live.id}")
        assert big_state.last_sent_at is not None and big_state.retry_attempts == 0
    finally:
        await db.close()

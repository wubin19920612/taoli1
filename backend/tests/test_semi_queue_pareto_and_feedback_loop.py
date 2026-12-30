"""P0-b 半自动机会队列重构全量验收与 24h 实盘重放门禁测试。

覆盖冻结蓝图 semi-queue-pareto-and-feedback-loop-v1.md 全部核心不变量与 5 项锁定默认值：
1. 多视界联合价值 V* = max_H V(r,H) 捞回 NVDUSDT (okx->bitget) 类好肉（进 J、不误推、⭐关注破例推）；
2. BTWUSDT 12 条路线 4 维 ε-支配剪枝（影子完整前沿 + 展示 <=2 条 + 验深状态不支配未验深好路线）；
3. 8 条硬垃圾清单（0分/<18分拦截、<500U 深度、>30% 坏 tick、<20万U/>0.60% BBO、blacklist vs disfavored 二级）；
4. S+J 共享 15 席容量（S 永不溢出，尾部 J 溢出到纯内存 O 层零 DB/零推）；
5. 封顶主推粘性 + ROUTE_SWITCH 原地覆盖（切路线撤卡 == 0、SILENT、signal_id 保持）；
6. SemiPushPolicyDecider 独立推送策略器（J=0 推、⭐关注 J 推、30m 冷却、10m<=4、日<=40、静默时段 V*>=1.5%）；
7. 论点存续状态机（无 180s 机械过期、>=5% 高位瞬断 GAP 冻结、PULSE 15m 锚点漂移、CARRY 跨 8h 结算延续 + SETTLE + 2 次实结不达标降层）；
8. 不可变三表（单语句原子 USER_ACTION+label 零外键断裂、MFE/MAE + 时间戳 + 重启恢复 approx=1、AstroTradeJournal open_snapshot_id、负样本日<=200、30d 归档清理）；
9. 研判台反馈/关注/二级偏好/静音弱负样本 API 路由；
10. 24h 模拟实盘重放门禁（真实 SQLite 文件增量 <= 3.0 MB/天，0分进S/J=0，切路线撤卡=0，NVDUSDT进J>=1，推送<=56/天，高位瞬断误撤=0）。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiosqlite
from fastapi import FastAPI
import httpx
import pytest

from app.api.routes_triage import router as triage_router
from app.db.repositories import SettingsRepository
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import FeeSettings, RiskSettings
from app.services.arb_regime_analyzer import RollingPremiumFundingMemory, analyze_arb_regime
from app.services.event_intel_context import EventIntelContextReader
from app.services.orderbook_validator import NotionalLadderResult, NotionalTierEvaluation
from app.services.semi_feedback_store import (
    MAX_DAILY_BOUNDARY_NEG,
    MAX_DAILY_EXPLORE_NEG,
    MAX_DAILY_NEG_SAMPLES,
    SemiFeedbackStore,
)
from app.services.semi_queue_valuator import (
    FrontierRouteEntry,
    PARAMS_HASH,
    SJ_SHARED_CAPACITY,
    apply_sj_capacity_cap,
    check_hard_garbage,
    classify_queue_tier,
    collect_soft_defects,
    epsilon_dominates,
    evaluate_route_multivalue,
    prune_epsilon_frontier,
    required_primary_switch_delta,
)
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiSignalEngine,
    SemiSignalRepository,
    baseline_route_key,
)
from app.services.semi_thesis_fsm import SemiPushPolicyDecider, SemiThesisStateMachine
from app.services.snapshot_store import SnapshotStore


def _mk_market(
    *,
    exchange: str,
    symbol: str,
    bid: float,
    ask: float,
    market_type: MarketType = MarketType.FUTURE,
    funding_rate_pct: float | None = 0.01,
    funding_interval_hours: int | None = 8,
    next_funding_time: datetime | None = None,
    premium_index_pct: float | None = 0.05,
    volume_24h_usdt: float = 2_500_000.0,
    funding_cap_pct: float | None = 2.0,
    funding_floor_pct: float | None = -2.0,
    index_price: float | None = None,
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    mid = 0.5 * (bid + ask)
    base = symbol.upper().removesuffix("USDT").removesuffix("USDC") or symbol.upper()
    return MarketSnapshot(
        exchange=exchange,
        market_type=market_type,
        symbol=symbol,
        raw_symbol=symbol,
        base=base,
        bid=bid,
        ask=ask,
        last=mid,
        mark_price=mid,
        index_price=index_price if index_price is not None else mid,
        volume_24h_usdt=volume_24h_usdt,
        funding_rate_pct=funding_rate_pct,
        funding_next_time=next_funding_time or (ts + timedelta(hours=2)),
        funding_interval_hours=funding_interval_hours,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        premium_index_pct=premium_index_pct,
        timestamp=ts,
    )


def _mk_engine(
    repo: SemiSignalRepository,
    fb: SemiFeedbackStore,
    *,
    orderbook_validator: Any = None,
) -> SemiSignalEngine:
    return SemiSignalEngine(
        repo=repo,
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(),
        feedback_store=fb,
        orderbook_validator=orderbook_validator,
    )


def _mk_opp(
    *,
    symbol: str,
    buy_ex: str,
    sell_ex: str,
    buy_ask: float,
    sell_bid: float,
    open_spread_pct: float | None = None,
    buy_vol: float = 2_500_000.0,
    sell_vol: float = 2_500_000.0,
    buy_fr: float | None = 0.01,
    sell_fr: float | None = 0.01,
    buy_iv: int | None = 8,
    sell_iv: int | None = 8,
    now: datetime | None = None,
) -> Opportunity:
    ts = now or datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    sp = (
        open_spread_pct
        if open_spread_pct is not None
        else ((sell_bid - buy_ask) / buy_ask * 100.0)
    )
    return Opportunity(
        id=f"FF:{symbol}:{buy_ex}->{sell_ex}",
        type=OpportunityType.FF,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol=symbol,
        sell_exchange=sell_ex,
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol=symbol,
        buy_ask=buy_ask,
        buy_bid=buy_ask * 0.9995,
        sell_bid=sell_bid,
        sell_ask=sell_bid * 1.0005,
        open_spread_pct=sp,
        close_spread_pct=sp - 0.10,
        fee_adjusted_open_pct=sp - 0.10,
        spread_width_pct=0.10,
        risk_labels=[],
        buy_volume_24h_usdt=buy_vol,
        sell_volume_24h_usdt=sell_vol,
        buy_funding_rate_pct=buy_fr,
        sell_funding_rate_pct=sell_fr,
        buy_funding_interval_hours=buy_iv,
        sell_funding_interval_hours=sell_iv,
        last_seen_at=ts,
    )


class _StubOrderbookValidator:
    """可控深度的桩验证器（按 (symbol, buy_ex, sell_ex) 返回自定义容量与可执行开仓价差）。"""

    def __init__(
        self,
        *,
        default_capacity_usdt: float = 3_000.0,
        overrides: dict[tuple[str, str, str], float] | None = None,
    ) -> None:
        self.default_capacity_usdt = default_capacity_usdt
        self.overrides = overrides or {}
        self.calls: list[tuple[str, str, str]] = []

    async def evaluate_notional_ladder(
        self,
        opp: Opportunity,
        risk_settings: RiskSettings,
        *,
        notionals: tuple[float, ...] = (500.0, 2000.0, 5000.0),
        leg_timeout_seconds: float = 2.0,
    ) -> NotionalLadderResult:
        _ = (risk_settings, leg_timeout_seconds)
        key = (opp.symbol.upper(), opp.buy_exchange.lower(), opp.sell_exchange.lower())
        self.calls.append(key)
        cap = self.overrides.get(key, self.default_capacity_usdt)
        tiers = []
        for n in notionals:
            filled = cap >= n
            tiers.append(
                NotionalTierEvaluation(
                    notional_usdt=n,
                    buy_filled_usdt=n if filled else cap,
                    sell_filled_usdt=n if filled else cap,
                    fully_filled=filled,
                    buy_vwap=opp.buy_ask,
                    sell_vwap=opp.sell_bid,
                    executable_open_pct=opp.open_spread_pct - 0.02,
                    slippage_loss_pct=0.02,
                    cost_pct=0.10,
                    funding_edge_pct=0.0,
                    net_edge_pct=opp.open_spread_pct - 0.12,
                )
            )
        return NotionalLadderResult(
            ok=cap >= 500.0,
            fetched_at_ms=int(datetime.now(UTC).timestamp() * 1000),
            price_band_pct=0.25,
            buy_depth_usdt=cap,
            sell_depth_usdt=cap,
            min_depth_usdt=cap,
            buy_book_age_ms=50,
            sell_book_age_ms=50,
            max_positive_edge_usdt=cap,
            tiers=tuple(tiers),
            blockers=() if cap >= 500.0 else ("depth_too_thin",),
        )


async def _open_mem_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    return db


# ---------------------------------------------------------------------------
# 1. 多视界联合价值 V*：捞回 NVDUSDT (okx -> bitget) 类好肉
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_01_nvdusdt_multivalue_rescued_into_j_and_watched_push() -> None:
    db = await _open_mem_db()
    try:
        repo = SemiSignalRepository(db)
        fb = SemiFeedbackStore(db)
        engine = _mk_engine(repo, fb)
        now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

        # NVDUSDT 复现：+0.63% 开仓价差 + 顺风 +0.060%/h 资费（4h 周期 +0.24%/4h）+ 45 万 U 成交额
        buy_m = _mk_market(
            exchange="okx",
            symbol="NVDUSDT",
            bid=100.00,
            ask=100.02,
            funding_rate_pct=-0.12,
            funding_interval_hours=4,
            next_funding_time=now + timedelta(hours=1),
            premium_index_pct=-0.20,
            volume_24h_usdt=450_000.0,
            now=now,
        )
        sell_m = _mk_market(
            exchange="bitget",
            symbol="NVDUSDT",
            bid=100.65,
            ask=100.67,
            funding_rate_pct=0.12,
            funding_interval_hours=4,
            next_funding_time=now + timedelta(hours=1),
            premium_index_pct=0.35,
            volume_24h_usdt=450_000.0,
            now=now,
        )
        opp = _mk_opp(
            symbol="NVDUSDT",
            buy_ex="okx",
            sell_ex="bitget",
            buy_ask=100.02,
            sell_bid=100.65,
            buy_vol=450_000.0,
            sell_vol=450_000.0,
            buy_fr=-0.12,
            sell_fr=0.12,
            buy_iv=4,
            sell_iv=4,
            now=now,
        )
        # 种子历史基线让 NVDUSDT 不是新币（p50=0.05%，有顺风收益）
        rk = baseline_route_key("FF", "NVDUSDT", "okx", "future", "bitget", "future")
        for k in range(30):
            engine.baseline.observe(rk, 0.05, int((now - timedelta(hours=4) + timedelta(minutes=k * 5)).timestamp()))

        risk = RiskSettings()
        res = await engine.evaluate_unified_queue(
            [opp], [buy_m, sell_m], risk, fee_settings=FeeSettings(), now=now
        )
        assert len(res["S"]) == 0
        assert len(res["J"]) == 1
        cand = res["J"][0]
        assert cand.symbol == "NVDUSDT"
        assert cand.metrics["queue_tier"] == "J"
        assert cand.metrics["v_star"] >= 0.45
        defect_codes = {d["code"] for d in cand.metrics["defects"]}
        assert "LOW_VOL" in defect_codes
        assert "DEPTH_UNVERIFIED" in defect_codes

        # 补充验证 THIN_BASIS 软瑕疵：基差 < 0.80% 且 60%+ 收益来自吃息时命中 THIN_BASIS
        thin_val = evaluate_route_multivalue(
            buy_exchange="okx",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="bitget",
            sell_market_type=MarketType.FUTURE,
            open_exec_pct=0.25,
            anchor_pct=0.05,
            buy_market=buy_m,
            sell_market=sell_m,
            regime=None,
            fee_settings=FeeSettings(),
            depth_verified=True,
            depth_slippage_pct=0.02,
            now=now,
        )
        thin_defects, _ = collect_soft_defects(
            buy_exchange="okx",
            sell_exchange="bitget",
            valuation=thin_val,
            volume_min_usdt=450_000.0,
            depth_verified=True,
            new_listing_no_baseline=False,
            funding_unstable=False,
            regime=None,
            buy_market=buy_m,
            sell_market=sell_m,
            below_p90=False,
            disfavored_exchanges=frozenset(),
        )
        assert any(d.code == "THIN_BASIS" for d in thin_defects)

        # 默认未关注：J 层绝对零推送（delivery_state == 'dismissed'）
        rows = await repo.list_recent(active_only=True, now_ms=int(now.timestamp() * 1000))
        assert len(rows) == 1
        assert rows[0]["queue_tier"] == "J"
        assert rows[0]["delivery_state"] == "dismissed"

        # 独立新波次加入 ⭐ 关注列表：J 层破例推送（delivery_state == 'pending_push'）
        engine2 = _mk_engine(SemiSignalRepository(db), fb)
        for k in range(30):
            engine2.baseline.observe(rk, 0.05, int((now - timedelta(hours=4) + timedelta(minutes=k * 5)).timestamp()))
        risk_watched = RiskSettings(triage_watched_symbols=["NVDUSDT"])
        res2 = await engine2.evaluate_unified_queue(
            [opp], [buy_m, sell_m], risk_watched, fee_settings=FeeSettings(), now=now
        )
        assert len(res2["J"]) == 1
        rows2 = await repo.list_recent(active_only=True, now_ms=int(now.timestamp() * 1000))
        nvd_rows = [r for r in rows2 if r["group_key"] == res2["J"][0].metrics["group_key"]]
        assert nvd_rows and nvd_rows[0]["delivery_state"] == "pending_push"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 2. BTWUSDT 12 条路线 4 维 ε-支配剪枝（影子完整前沿 + 展示 <=2 + 验深隔离）
# ---------------------------------------------------------------------------
def test_02_btwusdt_12_routes_epsilon_frontier_pruning_and_depth_invariance() -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

    def _mk_entry(
        idx: int,
        buy_ex: str,
        sell_ex: str,
        open_pct: float,
        carry_8h: float,
        v_star: float,
        *,
        vol: float = 2_000_000.0,
        prem_pen: float = 0.0,
        depth_verified: bool = False,
        disfavored: bool = False,
    ) -> FrontierRouteEntry:
        val = evaluate_route_multivalue(
            buy_exchange=buy_ex,
            buy_market_type=MarketType.FUTURE,
            sell_exchange=sell_ex,
            sell_market_type=MarketType.FUTURE,
            open_exec_pct=open_pct,
            anchor_pct=0.0,
            buy_market=None,
            sell_market=None,
            regime=None,
            depth_verified=depth_verified,
            now=now,
        )
        # 用可控估值构造精确 4 维权衡测试向量
        patched_val = val.__class__(
            **{
                **val.__dict__,
                "open_exec_pct": open_pct,
                "carry_8h_pct": carry_8h,
                "v_star": v_star,
                "v_by_horizon": {"1h": v_star, "4h": v_star, "8h": v_star},
            }
        )
        return FrontierRouteEntry(
            route_key=f"FF:BTWUSDT:{buy_ex}->{sell_ex}:{idx}",
            symbol="BTWUSDT",
            pair_type="FF",
            strategy_type="SPREAD_REVERSION",
            buy_exchange=buy_ex,
            buy_market_type="future",
            sell_exchange=sell_ex,
            sell_market_type="future",
            buy_raw_symbol="BTWUSDT",
            sell_raw_symbol="BTWUSDT",
            buy_hl_dex=None,
            sell_hl_dex=None,
            valuation=patched_val,
            score=50.0,
            defects=(),
            confidence=1.0,
            volume_min_usdt=vol,
            depth_verified=depth_verified,
            depth_age_s=1.0 if depth_verified else None,
            depth_usdt=3000.0 if depth_verified else None,
            prem_soft_penalty=prem_pen,
            disfavored=disfavored,
        )

    # 3 条真正风格互补的非支配前沿路线：
    # A: 高价差脉冲路线（未验深！绝不能被已验深的平庸路线支配）
    # B: 顺息持仓路线（高 carry_8h）
    # C: 深流动性主所稳健路线（高 vol、零尾险）
    r_high_open_unverified = _mk_entry(1, "gate", "bybit", 2.10, -0.10, 1.45, vol=800_000, prem_pen=0.15, depth_verified=False)
    r_high_carry = _mk_entry(2, "okx", "bitget", 0.90, 0.95, 1.40, vol=1_200_000, prem_pen=0.05, depth_verified=True)
    r_deep_safe = _mk_entry(3, "binance", "okx", 1.25, 0.25, 1.30, vol=50_000_000, prem_pen=0.0, depth_verified=True)

    # 9 条明显劣势路线（即使部分已验深，也被上述非支配前沿支配）
    dominated = [
        _mk_entry(4, "gate", "bitget", 1.10, 0.05, 0.85, vol=500_000, prem_pen=0.20, depth_verified=True),
        _mk_entry(5, "bybit", "bitget", 1.00, 0.10, 0.80, vol=600_000, prem_pen=0.10, depth_verified=True),
        _mk_entry(6, "mexc", "gate", 1.05, -0.20, 0.70, vol=300_000, prem_pen=0.25, depth_verified=False),
        _mk_entry(7, "htx", "bitget", 0.95, -0.05, 0.75, vol=400_000, prem_pen=0.15, depth_verified=False),
        _mk_entry(8, "bitget", "bybit", 0.85, 0.15, 0.78, vol=900_000, prem_pen=0.12, depth_verified=True),
        _mk_entry(9, "okx", "gate", 0.92, 0.18, 0.82, vol=1_000_000, prem_pen=0.08, depth_verified=False),
        _mk_entry(10, "binance", "bitget", 0.88, 0.08, 0.76, vol=2_000_000, prem_pen=0.05, depth_verified=True),
        _mk_entry(11, "gate", "okx", 0.80, 0.00, 0.65, vol=700_000, prem_pen=0.18, depth_verified=False),
        _mk_entry(12, "bybit", "okx", 1.08, 0.12, 0.90, vol=3_000_000, prem_pen=0.06, depth_verified=True),
    ]

    # 验深状态绝不导致已验深平庸路线支配未验深大价差路线
    assert not epsilon_dominates(dominated[0], r_high_open_unverified)
    assert not epsilon_dominates(r_deep_safe, r_high_open_unverified)

    all_12 = [r_high_open_unverified, r_high_carry, r_deep_safe, *dominated]
    full_shadow, display_pair = prune_epsilon_frontier(all_12, max_k=2)

    # 影子完整前沿保留 3 条非支配路线，9 条劣化路线全部剪除
    shadow_keys = {e.route_key for e in full_shadow}
    assert r_high_open_unverified.route_key in shadow_keys
    assert r_high_carry.route_key in shadow_keys
    assert r_deep_safe.route_key in shadow_keys
    assert len(full_shadow) <= 4
    # P0 展示层严格 <= 2 条（主推 + 1 条风格备选）
    assert len(display_pair) == 2


# ---------------------------------------------------------------------------
# 3. 8 条硬垃圾清单 + 交易所 blacklist / disfavored 两级偏好
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_03_hard_garbage_8_rules_and_two_tier_exchange_prefs() -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    good_m = _mk_market(exchange="binance", symbol="TESTUSDT", bid=100.0, ask=100.05, now=now)
    good_s = _mk_market(exchange="okx", symbol="TESTUSDT", bid=101.2, ask=101.25, now=now)
    val_good = evaluate_route_multivalue(
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
        open_exec_pct=1.15,
        anchor_pct=0.0,
        buy_market=good_m,
        sell_market=good_s,
        regime=None,
        depth_verified=True,
        depth_slippage_pct=0.02,
        now=now,
    )

    # 规则 ①：0 分 / <18 分拦死
    assert check_hard_garbage(
        symbol="TESTUSDT", buy_exchange="binance", sell_exchange="okx",
        valuation=val_good, score=0.0, is_incumbent=False, regime=None, red_flags=(),
        depth_verified=True, depth_usdt=2000.0, volume_min_usdt=2_000_000.0,
        buy_market=good_m, sell_market=good_s, new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset(), blacklisted_symbols=frozenset(), now=now,
    ) == "LOW_QUALITY_SCORE"

    # 规则 ③：已验深 < 500U 硬门
    assert check_hard_garbage(
        symbol="TESTUSDT", buy_exchange="binance", sell_exchange="okx",
        valuation=val_good, score=50.0, is_incumbent=False, regime=None, red_flags=(),
        depth_verified=True, depth_usdt=420.0, volume_min_usdt=2_000_000.0,
        buy_market=good_m, sell_market=good_s, new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset(), blacklisted_symbols=frozenset(), now=now,
    ) == "DEPTH_BELOW_500U"

    # 规则 ④：双腿任一成交额 < 20 万 U
    assert check_hard_garbage(
        symbol="TESTUSDT", buy_exchange="binance", sell_exchange="okx",
        valuation=val_good, score=50.0, is_incumbent=False, regime=None, red_flags=(),
        depth_verified=False, depth_usdt=None, volume_min_usdt=120_000.0,
        buy_market=good_m, sell_market=good_s, new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset(), blacklisted_symbols=frozenset(), now=now,
    ) == "THIN_VOL_OR_WIDE_BBO"

    # 规则 ④：单腿 BBO 盘口宽 > 0.60%
    wide_m = _mk_market(exchange="binance", symbol="TESTUSDT", bid=100.0, ask=100.80, now=now)
    assert check_hard_garbage(
        symbol="TESTUSDT", buy_exchange="binance", sell_exchange="okx",
        valuation=val_good, score=50.0, is_incumbent=False, regime=None, red_flags=(),
        depth_verified=False, depth_usdt=None, volume_min_usdt=2_000_000.0,
        buy_market=wide_m, sell_market=good_s, new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset(), blacklisted_symbols=frozenset(), now=now,
    ) == "THIN_VOL_OR_WIDE_BBO"

    # 规则 ⑤：坏 tick > 30%
    assert check_hard_garbage(
        symbol="TESTUSDT", buy_exchange="binance", sell_exchange="okx",
        valuation=val_good, score=50.0, is_incumbent=False, regime=None, red_flags=(),
        depth_verified=False, depth_usdt=None, volume_min_usdt=2_000_000.0,
        buy_market=good_m, sell_market=good_s, new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset(), blacklisted_symbols=frozenset(),
        bad_tick_detected=True, now=now,
    ) == "STALE_OR_BAD_TICK"

    # 规则 ⑥：硬红灯（下架/停服/断锚）
    assert check_hard_garbage(
        symbol="TESTUSDT", buy_exchange="binance", sell_exchange="okx",
        valuation=val_good, score=50.0, is_incumbent=False, regime=None,
        red_flags=({"code": "DELISTING_ANNOUNCED", "severity": "hard"},),
        depth_verified=False, depth_usdt=None, volume_min_usdt=2_000_000.0,
        buy_market=good_m, sell_market=good_s, new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset(), blacklisted_symbols=frozenset(), now=now,
    ) == "LEG_HARD_BLOCKED"

    # 规则 ⑧：blacklist 彻底剔除 vs disfavored 仅扣 1 项重大瑕疵禁止进 S 但可进 J
    assert check_hard_garbage(
        symbol="TESTUSDT", buy_exchange="mexc", sell_exchange="okx",
        valuation=val_good, score=60.0, is_incumbent=False, regime=None, red_flags=(),
        depth_verified=True, depth_usdt=2000.0, volume_min_usdt=2_000_000.0,
        buy_market=good_m, sell_market=good_s, new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset({"mexc"}), blacklisted_symbols=frozenset(), now=now,
    ) == "USER_BLACKLIST"

    defects, conf = collect_soft_defects(
        buy_exchange="gate", sell_exchange="okx", valuation=val_good,
        volume_min_usdt=2_000_000.0, depth_verified=True, new_listing_no_baseline=False,
        funding_unstable=False, regime=None, buy_market=good_m, sell_market=good_s,
        below_p90=False, disfavored_exchanges=frozenset({"gate"}),
    )
    assert any(d.code == "EXCH_DISFAVORED" for d in defects)
    assert conf <= 0.95
    fe = FrontierRouteEntry(
        route_key="r1", symbol="TESTUSDT", pair_type="FF", strategy_type="SPREAD_REVERSION",
        buy_exchange="gate", buy_market_type="future", sell_exchange="okx", sell_market_type="future",
        buy_raw_symbol="TESTUSDT", sell_raw_symbol="TESTUSDT", buy_hl_dex=None, sell_hl_dex=None,
        valuation=val_good, score=65.0, defects=defects, confidence=conf,
        volume_min_usdt=2_000_000.0, depth_verified=True, depth_age_s=1.0, depth_usdt=2000.0,
        prem_soft_penalty=0.0, disfavored=True,
    )
    # 即使 V* >= 0.80% 且已验深，因涉及 disfavored 交易所绝不进 S，只能在 J 层可见！
    assert classify_queue_tier(fe) == "J"


# ---------------------------------------------------------------------------
# 4. S+J 共享 15 席容量：S 永不溢出，尾部 J 溢出到纯内存 O 层
# ---------------------------------------------------------------------------
def test_04_sj_shared_15_capacity_s_never_overflows() -> None:
    items = []
    # 6 个 S + 14 个 J = 20 个候选 → S 全留 6 个，J 只留前 9 个（6+9=15），尾部 5 个 J 溢出到 O
    for i in range(6):
        items.append((f"S{i}:w1", "S", 10.0 - i * 0.1, {"id": f"S{i}"}))
    for i in range(14):
        items.append((f"J{i}:w1", "J", 5.0 - i * 0.1, {"id": f"J{i}"}))

    s_out, j_out, o_out = apply_sj_capacity_cap(items, sj_cap=SJ_SHARED_CAPACITY)
    assert len(s_out) == 6
    assert len(j_out) == 9
    assert len(s_out) + len(j_out) == 15
    assert len(o_out) == 5

    # 极端场景：18 个 S + 3 个 J → S 永不溢出（18 全留），J 全部溢出到 O
    items_s_heavy = [(f"SH{i}:w1", "S", 10.0 - i * 0.1, {"id": f"SH{i}"}) for i in range(18)]
    items_s_heavy += [(f"JH{i}:w1", "J", 3.0 - i * 0.1, {"id": f"JH{i}"}) for i in range(3)]
    s2, j2, o2 = apply_sj_capacity_cap(items_s_heavy, sj_cap=SJ_SHARED_CAPACITY)
    assert len(s2) == 18
    assert len(j2) == 0
    assert len(o2) == 3


# ---------------------------------------------------------------------------
# 5. 封顶主推粘性 + ROUTE_SWITCH 原地覆盖（切路线撤卡 == 0）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_05_capped_primary_stickiness_and_zero_dismiss_route_switch() -> None:
    # 封顶滞回公式验证：ΔV = max(0.15%, min(0.20*V, 0.40%))
    assert required_primary_switch_delta(0.50) == pytest.approx(0.15, abs=1e-6)
    assert required_primary_switch_delta(1.50) == pytest.approx(0.30, abs=1e-6)
    assert required_primary_switch_delta(4.00) == pytest.approx(0.40, abs=1e-6)

    db = await _open_mem_db()
    try:
        repo = SemiSignalRepository(db)
        fb = SemiFeedbackStore(db)
        validator = _StubOrderbookValidator(default_capacity_usdt=5_000.0)
        engine = _mk_engine(repo, fb, orderbook_validator=validator)
        t0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

        # 准备基线防新币瑕疵，使两路线都具备 S 层资格
        for ex_pair in (("binance", "okx"), ("gate", "bybit")):
            rk = baseline_route_key("FF", "SOLUSDT", ex_pair[0], "future", ex_pair[1], "future")
            for k in range(30):
                engine.baseline.observe(rk, 0.05, int((t0 - timedelta(hours=3) + timedelta(minutes=k * 5)).timestamp()))

        risk = RiskSettings()

        def _mk_tick(now: datetime, sp_a: float, sp_b: float):
            m_bn = _mk_market(exchange="binance", symbol="SOLUSDT", bid=100.0, ask=100.02, now=now)
            m_ok = _mk_market(exchange="okx", symbol="SOLUSDT", bid=100.02 * (1 + sp_a / 100.0), ask=100.02 * (1 + sp_a / 100.0) + 0.02, now=now)
            m_gt = _mk_market(exchange="gate", symbol="SOLUSDT", bid=100.0, ask=100.02, now=now)
            m_bb = _mk_market(exchange="bybit", symbol="SOLUSDT", bid=100.02 * (1 + sp_b / 100.0), ask=100.02 * (1 + sp_b / 100.0) + 0.02, now=now)
            opp_a = _mk_opp(symbol="SOLUSDT", buy_ex="binance", sell_ex="okx", buy_ask=m_bn.ask, sell_bid=m_ok.bid, now=now)
            opp_b = _mk_opp(symbol="SOLUSDT", buy_ex="gate", sell_ex="bybit", buy_ask=m_gt.ask, sell_bid=m_bb.bid, now=now)
            return [opp_a, opp_b], [m_bn, m_ok, m_gt, m_bb]

        # t=0: A 路线 (+1.60%) 作为主推进入 S 层
        opps0, mkts0 = _mk_tick(t0, 1.60, 1.20)
        res0 = await engine.evaluate_unified_queue(opps0, mkts0, risk, now=t0)
        assert len(res0["S"]) == 1
        sig_id_init = res0["S"][0].signal_id
        key_init = res0["S"][0].signal_key
        assert "binance" in key_init

        # 模拟 dispatcher 已推送成功（置 active_pushed）
        await db.execute("UPDATE semi_signals SET delivery_state='active_pushed' WHERE signal_id=?", (sig_id_init,))
        await db.commit()

        # t=+6m (满足 5m 驻留) 起，连续 3 拍 B 路线以压倒性优势 (+2.40% vs +1.60%) 挑战
        for step in range(3):
            t_cur = t0 + timedelta(minutes=6, seconds=step * 5)
            opps_c, mkts_c = _mk_tick(t_cur, 1.60, 2.40)
            await engine.evaluate_unified_queue(opps_c, mkts_c, risk, now=t_cur)

        # 验证：主推已切换至 gate->bybit，但原 signal_id 保持不变、无任何 pending_dismiss、且不重复推送（仍 active_pushed）！
        rows = await repo.list_recent(active_only=True, now_ms=int((t0 + timedelta(minutes=7)).timestamp() * 1000))
        assert len(rows) == 1
        assert rows[0]["signal_id"] == sig_id_init
        assert rows[0]["route"]["buy_exchange"] == "gate"
        assert rows[0]["route"]["sell_exchange"] == "bybit"
        assert rows[0]["delivery_state"] == "active_pushed"

        async with db.execute(
            "SELECT COUNT(*) AS cnt FROM semi_signals WHERE delivery_state='pending_dismiss'"
        ) as cur:
            assert int((await cur.fetchone())["cnt"]) == 0
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 6. 独立推送策略器：J 零推、30m 冷却、10m<=4、日<=40、静默时段 V*>=1.5%
# ---------------------------------------------------------------------------
def test_06_push_policy_decider_strict_budgets() -> None:
    decider = SemiPushPolicyDecider(quiet_start_hour_utc=16, quiet_end_hour_utc=22)
    # UTC 10:00（非静默时段）
    t_day = int(datetime(2026, 12, 24, 10, 0, tzinfo=UTC).timestamp() * 1000)

    # J 层默认零推送
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="NVDUSDT:w1", symbol="NVDUSDT",
        tier="J", v_star=0.65, card_id="c-nvd", now_ms=t_day,
    ).action == "SILENT"

    # 单币 ⭐ 关注后 J 层破例推送
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="NVDUSDT:w1", symbol="NVDUSDT",
        tier="J", v_star=0.65, card_id="c-nvd", watched_symbols=frozenset({"NVDUSDT"}), now_ms=t_day,
    ).action == "PUSH_NEW"

    # ROUTE_SWITCH 永不推送
    assert decider.decide(
        event_kind="ROUTE_SWITCH", group_key="BTCUSDT:w1", symbol="BTCUSDT",
        tier="S", v_star=1.80, card_id="c-btc", now_ms=t_day,
    ).action == "SILENT"

    # 10m 内复活波次不重推
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="ETHUSDT:w1", symbol="ETHUSDT",
        tier="S", v_star=1.20, card_id="c-eth", revived=True, now_ms=t_day,
    ).action == "SILENT"

    # S 层推送 + 同组 30m 冷却
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="SYM1:w1", symbol="SYM1",
        tier="S", v_star=1.10, card_id="c-s1", now_ms=t_day,
    ).action == "PUSH_NEW"
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="SYM1:w1", symbol="SYM1",
        tier="S", v_star=1.15, card_id="c-s1", now_ms=t_day + 60_000,
    ).action == "SILENT"

    # 10m 窗口最多 4 条（上面已用 NVDUSDT + SYM1 = 2 条，再推 2 条到顶，第 5 条拦截）
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="SYM2:w1", symbol="SYM2",
        tier="S", v_star=1.10, card_id="c-s2", now_ms=t_day + 5_000,
    ).action == "PUSH_NEW"
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="SYM3:w1", symbol="SYM3",
        tier="S", v_star=1.10, card_id="c-s3", now_ms=t_day + 10_000,
    ).action == "PUSH_NEW"
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="SYM4:w1", symbol="SYM4",
        tier="S", v_star=1.10, card_id="c-s4", now_ms=t_day + 15_000,
    ).action == "SILENT"

    # MATERIAL_IMPROVE 走 UPDATE_IN_PLACE（不占新推预算）
    assert decider.decide(
        event_kind="MATERIAL_IMPROVE", group_key="SYM1:w1", symbol="SYM1",
        tier="S", v_star=1.60, card_id="c-s1", now_ms=t_day + 20_000,
    ).action == "UPDATE_IN_PLACE"

    # 静默时段 UTC 18:00：V*<1.5% 静音，V*>=1.5% 穿透
    t_quiet = int(datetime(2026, 12, 24, 18, 0, tzinfo=UTC).timestamp() * 1000)
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="Q1:w1", symbol="Q1",
        tier="S", v_star=1.20, card_id="c-q1", now_ms=t_quiet,
    ).action == "SILENT"
    assert decider.decide(
        event_kind="NEW_STRONG", group_key="Q2:w1", symbol="Q2",
        tier="S", v_star=1.65, card_id="c-q2", now_ms=t_quiet,
    ).action == "PUSH_NEW"


# ---------------------------------------------------------------------------
# 7. 论点存续状态机：无 180s 机械过期、GAP 抗抖、PULSE 锚点漂移、CARRY 跨 8h 延续
# ---------------------------------------------------------------------------
def test_07_thesis_fsm_gap_anchor_drift_and_cross_settlement_carry() -> None:
    fsm = SemiThesisStateMachine()
    t0 = int(datetime(2026, 12, 24, 0, 0, tzinfo=UTC).timestamp() * 1000)

    # 7a) 高位 (>=5%) 瞬断进 GAP 冻结，不误撤
    w_hi, _ = fsm.open_or_revive_wave(
        symbol="HIGHUSDT", tier="S", family="PULSE", h_star="1h", v_star=5.2,
        primary_route_key="r_hi", initial_anchor_pct=0.0, open_spread_pct=5.5,
        frontier_keys={"r_hi"}, next_settle_ms=None, expected_settle_cf_pct=0.0, now_ms=t0,
    )
    # 超过 180s（300s 后）正常维持：绝不机械过期！
    tr_alive = fsm.advance_wave(
        w_hi, proposed_tier="S", v_star=5.1, v_by_horizon={"1h": 5.1},
        candidate_h_star="1h", family="PULSE", open_spread_pct=5.4,
        new_primary_route_key="r_hi", challenger_depth_verified=True,
        incumbent_still_valid=True, incumbent_v_star=5.1, frontier_keys={"r_hi"},
        hard_rejected_reason=None, gap_detected=False, both_legs_fresh=True,
        slot_seconds=5.0, now_ms=t0 + 300_000,
    )
    assert tr_alive.new_state == "ACTIVE"

    # 突发瞬断 30s（< T_gap=45+60=105s）：冻结在 GAP，不撤卡
    tr_gap = fsm.advance_wave(
        w_hi, proposed_tier="DROPPED", v_star=0.0, v_by_horizon={"1h": 0.0},
        candidate_h_star="1h", family="PULSE", open_spread_pct=0.0,
        new_primary_route_key="r_hi", challenger_depth_verified=False,
        incumbent_still_valid=True, incumbent_v_star=5.1, frontier_keys={"r_hi"},
        hard_rejected_reason=None, gap_detected=True, both_legs_fresh=False,
        slot_seconds=5.0, now_ms=t0 + 330_000,
    )
    assert tr_gap.new_state == "GAP"
    assert fsm.get_active("HIGHUSDT") is not None

    # 7b) PULSE 15m 后锚点 20m 半衰漂移（防高原永生）
    assert fsm.effective_drifted_anchor(w_hi, current_spread_pct=5.0, now_ms=t0 + 10 * 60_000) == pytest.approx(0.0, abs=1e-6)
    drifted_35m = fsm.effective_drifted_anchor(w_hi, current_spread_pct=5.0, now_ms=t0 + 35 * 60_000)
    # 15m + 20m（刚好 1 个半衰期）→ 锚点漂向当前价差的一半 (~2.5%)
    assert 2.3 <= drifted_35m <= 2.7

    # 7c) CARRY 跨 8h 结算：单 wave 延续 + SETTLE 事件 + 连续 2 期实结 < 50% 自动降层
    settle_1 = t0 + 8 * 3_600_000
    settle_2 = t0 + 16 * 3_600_000
    w_c, _ = fsm.open_or_revive_wave(
        symbol="CARRYUSDT", tier="S", family="CARRY", h_star="8h", v_star=1.10,
        primary_route_key="r_c", initial_anchor_pct=0.0, open_spread_pct=0.70,
        frontier_keys={"r_c"}, next_settle_ms=settle_1, expected_settle_cf_pct=0.40,
        now_ms=t0,
    )
    wave_id_before = w_c.wave_id
    tr_s1 = fsm.advance_wave(
        w_c, proposed_tier="S", v_star=1.05, v_by_horizon={"8h": 1.05},
        candidate_h_star="8h", family="CARRY", open_spread_pct=0.68,
        new_primary_route_key="r_c", challenger_depth_verified=True,
        incumbent_still_valid=True, incumbent_v_star=1.05, frontier_keys={"r_c"},
        hard_rejected_reason=None, gap_detected=False, both_legs_fresh=True,
        slot_seconds=5.0, realized_settle_cf_pct=0.10, next_settle_ms=settle_2,
        expected_settle_cf_pct=0.40, now_ms=settle_1 + 5_000,
    )
    assert "SETTLE" in tr_s1.events
    assert w_c.wave_id == wave_id_before  # 单 wave 延续
    assert w_c.settle_miss_streak == 1

    # 第 2 次结算继续实结 < 50% → 触发降层 S -> J（经 N_exit 确认）
    tr_s2 = None
    for step in range(5):
        tr_s2 = fsm.advance_wave(
            w_c, proposed_tier="S", v_star=1.05, v_by_horizon={"8h": 1.05},
            candidate_h_star="8h", family="CARRY", open_spread_pct=0.68,
            new_primary_route_key="r_c", challenger_depth_verified=True,
            incumbent_still_valid=True, incumbent_v_star=1.05, frontier_keys={"r_c"},
            hard_rejected_reason=None, gap_detected=False, both_legs_fresh=True,
            slot_seconds=5.0, realized_settle_cf_pct=0.05 if step == 0 else None,
            next_settle_ms=settle_2 + 8 * 3_600_000, expected_settle_cf_pct=0.40,
            now_ms=settle_2 + 5_000 + step * 5_000,
        )
    assert w_c.settle_miss_streak >= 2
    assert w_c.tier == "J"
    assert tr_s2 is not None


# ---------------------------------------------------------------------------
# 8. 不可变三表 + MFE/MAE + 重启恢复 + 负样本日配额 + 30d 归档清理
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_08_immutable_three_tables_mfe_mae_restart_and_archive(tmp_path: Path) -> None:
    db = await _open_mem_db()
    try:
        fb = SemiFeedbackStore(db)
        t0 = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)

        # 8a) 单语句原子 USER_ACTION + semi_labels（PREFER pairwise + REJECT 拒因）
        snap_id, label_id = await fb.record_user_label_atomic(
            group_key="BTWUSDT:w1",
            wave_id="w1",
            signal_id="sig-btw-1",
            symbol="BTWUSDT",
            tier="S",
            family="PULSE",
            h_star="1h",
            v_star=1.40,
            score=72.0,
            primary_route_key="rk_a",
            features={
                "open_exec_pct": 1.60,
                "cost_pct": 0.12,
                "route": {
                    "buy_exchange": "binance",
                    "buy_market_type": "future",
                    "sell_exchange": "okx",
                    "sell_market_type": "future",
                    "buy_raw_symbol": "BTWUSDT",
                    "sell_raw_symbol": "BTWUSDT",
                },
            },
            source="web",
            label="PREFER",
            preferred_route_key="rk_b",
            preferred_over=["rk_a", "rk_c"],
            ts_ms=t0_ms,
        )
        assert snap_id > 0 and label_id > 0

        # 验证外键关联与 MFE/MAE 跨 {15, 60, 240, 480}m 追踪
        assert fb.outcome_tracker.tracked_count == 1
        # 5m 冲高（MFE）：close_spread_pct 跌到 0.10% -> pnl = 1.60 - 0.10 - 0.12 = +1.38%
        await fb.outcome_tracker.on_markets_tick(
            [
                _mk_market(exchange="binance", symbol="BTWUSDT", bid=100.0, ask=100.02, now=t0 + timedelta(minutes=5)),
                _mk_market(exchange="okx", symbol="BTWUSDT", bid=100.08, ask=100.10, now=t0 + timedelta(minutes=5)),
            ],
            now_ms=t0_ms + 5 * 60_000,
        )
        # 10m 回撤（MAE）：close_spread_pct 飙到 2.50% -> pnl = 1.60 - 2.50 - 0.12 = -1.02%
        await fb.outcome_tracker.on_markets_tick(
            [
                _mk_market(exchange="binance", symbol="BTWUSDT", bid=100.0, ask=100.02, now=t0 + timedelta(minutes=10)),
                _mk_market(exchange="okx", symbol="BTWUSDT", bid=102.48, ask=102.50, now=t0 + timedelta(minutes=10)),
            ],
            now_ms=t0_ms + 10 * 60_000,
        )
        # 15m 结算节点落盘
        written_15 = await fb.outcome_tracker.on_markets_tick(
            [
                _mk_market(exchange="binance", symbol="BTWUSDT", bid=100.0, ask=100.02, now=t0 + timedelta(minutes=15)),
                _mk_market(exchange="okx", symbol="BTWUSDT", bid=100.58, ask=100.60, now=t0 + timedelta(minutes=15)),
            ],
            now_ms=t0_ms + 15 * 60_000,
        )
        assert written_15 == 1

        async with db.execute(
            "SELECT * FROM semi_outcomes WHERE snapshot_id=? AND horizon_m=15", (snap_id,)
        ) as cur:
            o15 = await cur.fetchone()
        assert o15 is not None
        assert float(o15["mfe_pct"]) > 1.2
        assert int(o15["mfe_ts"]) == t0_ms + 5 * 60_000
        assert float(o15["mae_pct"]) < -0.9
        assert int(o15["mae_ts"]) == t0_ms + 10 * 60_000
        assert int(o15["approx"]) == 0

        # 8b) 模拟进程重启：新建 SemiFeedbackStore 并恢复未完成 horizon（60/240/480m），标记 approx=1
        fb_restarted = SemiFeedbackStore(db)
        restored = await fb_restarted.outcome_tracker.restore_pending_from_db(now_ms=t0_ms + 30 * 60_000)
        assert restored == 1
        written_60 = await fb_restarted.outcome_tracker.on_markets_tick(
            [
                _mk_market(exchange="binance", symbol="BTWUSDT", bid=100.0, ask=100.02, now=t0 + timedelta(minutes=60)),
                _mk_market(exchange="okx", symbol="BTWUSDT", bid=100.48, ask=100.50, now=t0 + timedelta(minutes=60)),
            ],
            now_ms=t0_ms + 60 * 60_000,
        )
        assert written_60 == 1
        async with db.execute(
            "SELECT approx FROM semi_outcomes WHERE snapshot_id=? AND horizon_m=60", (snap_id,)
        ) as cur:
            assert int((await cur.fetchone())["approx"]) == 1

        # 8c) 负样本每日配额 <= 200（160 boundary + 40 explore）
        b_ok = sum(
            1
            for i in range(200)
            if fb.enqueue_buffered_snapshot(
                event="NEG_SAMPLE", group_key=f"B{i}:neg", wave_id="neg", signal_id=None,
                symbol=f"B{i}", tier="O", family="PULSE", h_star="1h", v_star=0.30, score=20.0,
                primary_route_key=f"rk_b{i}", features={}, neg_bucket="boundary", ts_ms=t0_ms,
            )
        )
        e_ok = sum(
            1
            for i in range(100)
            if fb.enqueue_buffered_snapshot(
                event="NEG_SAMPLE", group_key=f"E{i}:neg", wave_id="neg", signal_id=None,
                symbol=f"E{i}", tier="DROPPED", family="PULSE", h_star="1h", v_star=0.10, score=5.0,
                primary_route_key=f"rk_e{i}", features={}, neg_bucket="explore", ts_ms=t0_ms,
            )
        )
        assert b_ok == MAX_DAILY_BOUNDARY_NEG
        assert e_ok == MAX_DAILY_EXPLORE_NEG
        assert b_ok + e_ok == MAX_DAILY_NEG_SAMPLES

        # 8d) 30 天冷归档：S 层与带标签行永久保留，超 30 天无标签 O/J 行归档至 .jsonl.gz 后删除
        old_ms = t0_ms - 35 * 86_400_000
        old_s = await fb.write_snapshot_sync(
            event="ENTER", group_key="OLDS:w1", wave_id="w1", signal_id="s1", symbol="OLDS",
            tier="S", family="PULSE", h_star="1h", v_star=1.0, score=60.0, primary_route_key="rs",
            features={}, ts_ms=old_ms,
        )
        old_o = await fb.write_snapshot_sync(
            event="NEG_SAMPLE", group_key="OLDO:neg", wave_id="neg", signal_id=None, symbol="OLDO",
            tier="O", family="PULSE", h_star="1h", v_star=0.25, score=19.0, primary_route_key="ro",
            features={}, ts_ms=old_ms,
        )
        old_labeled, _ = await fb.record_user_label_atomic(
            group_key="OLDL:w1", wave_id="w1", signal_id="l1", symbol="OLDL",
            tier="J", family="PULSE", h_star="1h", v_star=0.55, score=35.0, primary_route_key="rl",
            features={}, source="web", label="REJECT", reason="THIN_EDGE", ts_ms=old_ms,
        )
        arch_dir = tmp_path / "archive"
        pruned = await fb.archive_and_prune_old_snapshots(archive_dir=arch_dir, retention_days=30, now_ms=t0_ms)
        assert pruned == 1
        gz_files = list(arch_dir.glob("*.jsonl.gz"))
        assert len(gz_files) == 1
        with gzip.open(gz_files[0], "rt", encoding="utf-8") as fh:
            archived_rows = [json.loads(line) for line in fh if line.strip()]
        assert len(archived_rows) == 1 and archived_rows[0]["id"] == old_o

        async with db.execute("SELECT id FROM semi_snapshots") as cur:
            remaining_ids = {int(r["id"]) for r in await cur.fetchall()}
        assert old_s in remaining_ids
        assert old_labeled in remaining_ids
        assert old_o not in remaining_ids
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 9. API 路由集成测试（反馈打标 / ⭐关注 / 二级交易所 / 静音弱负 / S置顶排序）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_09_triage_p0b_api_routes_and_s_over_j_sorting() -> None:
    db = await _open_mem_db()
    try:
        db_lock = asyncio.Lock()
        settings_repo = SettingsRepository(db)
        semi_repo = SemiSignalRepository(db, db_lock=db_lock)
        fb = SemiFeedbackStore(db, db_lock=db_lock)
        engine = _mk_engine(semi_repo, fb)
        now_ms = int(datetime.now(UTC).timestamp() * 1000)

        # 写入 1 条 J（高分）和 1 条 S（低分），验证 GET /triage/signals 严格把 S 绿卡置顶于 J 黄卡上方
        await db.execute(
            """
            INSERT INTO semi_signals (
              signal_id, signal_key, strategy_type, symbol, pair_type, route_json,
              metrics_json, red_flags_json, score, status, delivery_state, source_version,
              expires_at_ms, dismiss_reason, retry_after_ms, retry_count,
              created_at_ms, updated_at_ms, group_key, wave_id, tier, family, h_star, v_star
            ) VALUES
              ('sig-j', 'k-j', 'SPREAD_REVERSION', 'NVDUSDT', 'FF',
               '{"symbol":"NVDUSDT","pair_type":"FF","buy_exchange":"okx","buy_market_type":"future","sell_exchange":"bitget","sell_market_type":"future"}',
               '{"queue_tier":"J","v_star":0.62}', '[]', 85.0, 'ACTIVE', 'dismissed', 1, ?, '', 0, 0, ?, ?, 'NVDUSDT:w1', 'w1', 'J', 'CARRY', '8h', 0.62),
              ('sig-s', 'k-s', 'SPREAD_REVERSION', 'SOLUSDT', 'FF',
               '{"symbol":"SOLUSDT","pair_type":"FF","buy_exchange":"binance","buy_market_type":"future","sell_exchange":"okx","sell_market_type":"future"}',
               '{"queue_tier":"S","v_star":1.25}', '[]', 60.0, 'ACTIVE', 'active_pushed', 1, ?, '', 0, 0, ?, ?, 'SOLUSDT:w1', 'w1', 'S', 'PULSE', '1h', 1.25)
            """,
            (now_ms + 600_000, now_ms, now_ms, now_ms + 600_000, now_ms, now_ms),
        )
        await db.commit()

        app = FastAPI()
        app.include_router(triage_router, prefix="/api")
        app.state.settings_repo = settings_repo
        app.state.semi_signal_repo = semi_repo
        app.state.semi_signal_engine = engine
        app.state.semi_feedback_store = fb
        app.state.snapshot_store = SnapshotStore()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) 关注 NVDUSDT
            r_watch = await client.post("/api/triage/watchlist", json={"symbol": "nvdusdt", "watched": True})
            assert r_watch.status_code == 200
            assert r_watch.json()["watched"] is True
            assert "NVDUSDT" in r_watch.json()["watched_symbols"]

            # 2) 设置 disfavored 交易所
            r_dis = await client.post("/api/triage/disfavored-exchange", json={"exchange": "gate", "disfavored": True})
            assert r_dis.status_code == 200
            assert "gate" in r_dis.json()["disfavored_exchanges"]

            # 3) GET /api/triage/signals：S 置顶于 J，且透出 watched=True
            r_sig = await client.get("/api/triage/signals")
            assert r_sig.status_code == 200
            body = r_sig.json()
            assert [item["symbol"] for item in body["actionable"]] == ["SOLUSDT", "NVDUSDT"]
            assert body["actionable"][0]["queue_tier"] == "S"
            assert body["actionable"][1]["queue_tier"] == "J"
            assert body["actionable"][1]["watched"] is True

            # 4) 用户打标 ❌ 不做 + 拒因（含非法拒因 422 校验）
            r_bad = await client.post(
                "/api/triage/feedback/label",
                json={"signal_id": "sig-j", "symbol": "NVDUSDT", "label": "REJECT", "reason": "INVALID_CODE", "source": "web"},
            )
            assert r_bad.status_code == 422
            r_lbl = await client.post(
                "/api/triage/feedback/label",
                json={
                    "signal_id": "sig-j",
                    "symbol": "NVDUSDT",
                    "label": "REJECT",
                    "reason": "SLIPPAGE_DEPTH",
                    "source": "web",
                },
            )
            assert r_lbl.status_code == 200
            assert r_lbl.json()["snapshot_id"] > 0 and r_lbl.json()["label_id"] > 0

            # 5) 静音自动写弱负样本 (MUTE_WEAK_NEG, weight=0.6)
            r_mute = await client.post(
                "/api/triage/mute",
                json={"symbol": "NVDUSDT", "duration_hours": 2, "reason": "实盘太滑"},
            )
            assert r_mute.status_code == 200

        async with db.execute("SELECT label, weight, reason FROM semi_labels ORDER BY id ASC") as cur:
            labels = [dict(r) for r in await cur.fetchall()]
        assert len(labels) == 2
        assert labels[0]["label"] == "REJECT" and labels[0]["reason"] == "SLIPPAGE_DEPTH"
        assert labels[1]["label"] == "MUTE_WEAK_NEG" and labels[1]["weight"] == pytest.approx(0.6)
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 10. 24h 模拟实盘重放门禁（真实 SQLite 磁盘增量 <= 3MB/天 + 全量 KPI 断言）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_10_replay_24h_production_gates_and_sqlite_growth(tmp_path: Path) -> None:
    db_file = tmp_path / "replay_24h.sqlite3"
    db = await aiosqlite.connect(str(db_file))
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        fb = SemiFeedbackStore(db)
        validator = _StubOrderbookValidator(default_capacity_usdt=4_000.0)
        engine = _mk_engine(repo, fb, orderbook_validator=validator)
        risk = RiskSettings()
        fee = FeeSettings()

        t_start = datetime(2026, 12, 24, 0, 0, tzinfo=UTC)
        # 预填 24h 基线
        for sym, ex_a, ex_b in (
            ("NVDUSDT", "okx", "bitget"),
            ("BTWUSDT", "binance", "okx"),
            ("BTWUSDT", "gate", "bybit"),
            ("HIGHUSDT", "binance", "okx"),
            ("TRASHUSDT", "gate", "bitget"),
        ):
            rk = baseline_route_key("FF", sym, ex_a, "future", ex_b, "future")
            for k in range(30):
                engine.baseline.observe(rk, 0.05, int((t_start - timedelta(hours=3) + timedelta(minutes=k * 5)).timestamp()))

        zero_score_in_sj = 0
        nvd_j_hits = 0
        high_gap_false_dismiss = 0
        push_new_count = 0
        route_switch_dismisses = 0
        btw_switched_observed = False

        # 模拟 24h（按 1m 步长 = 1,440 拍完整覆盖 24h 跨 3 次 8h 结算 + 11 次高位瞬断 + 切路线 + 0 分垃圾）
        gap_minutes = {120, 180, 260, 340, 420, 510, 620, 740, 860, 1020, 1180}  # 11 次高位瞬断
        for m in range(0, 1440, 2):  # 720 拍覆盖整 24h（每 2m 一拍，兼顾单测速度与完整 24h 状态迁移）
            now = t_start + timedelta(minutes=m)
            now_ms = int(now.timestamp() * 1000)
            opps: list[Opportunity] = []
            mkts: list[MarketSnapshot] = []

            # A) NVDUSDT：00:00 ~ 10:00 持续 10h 跨 04:00 / 08:00 结算的顺风 carry（+0.63% 价差 + 0.060%/h，45万U）
            if m <= 600:
                next_s = t_start + timedelta(hours=((m // 240) + 1) * 4)
                mb = _mk_market(exchange="okx", symbol="NVDUSDT", bid=100.0, ask=100.02, funding_rate_pct=-0.12, funding_interval_hours=4, next_funding_time=next_s, premium_index_pct=-0.20, volume_24h_usdt=450_000, now=now)
                ms = _mk_market(exchange="bitget", symbol="NVDUSDT", bid=100.65, ask=100.67, funding_rate_pct=0.12, funding_interval_hours=4, next_funding_time=next_s, premium_index_pct=0.35, volume_24h_usdt=450_000, now=now)
                mkts.extend([mb, ms])
                opps.append(_mk_opp(symbol="NVDUSDT", buy_ex="okx", sell_ex="bitget", buy_ask=mb.ask, sell_bid=ms.bid, buy_vol=450_000, sell_vol=450_000, buy_fr=-0.12, sell_fr=0.12, buy_iv=4, sell_iv=4, now=now))

            # B) BTWUSDT：多路线 + 切路线测试（02:00 ~ 04:00 间由 binance->okx 切换至 gate->bybit）
            if 60 <= m <= 240:
                sp_bn_ok = 1.40
                sp_gt_bb = 1.15 if m < 150 else 2.25
                m1 = _mk_market(exchange="binance", symbol="BTWUSDT", bid=50.0, ask=50.01, now=now)
                m2 = _mk_market(exchange="okx", symbol="BTWUSDT", bid=50.01 * (1 + sp_bn_ok / 100.0), ask=50.01 * (1 + sp_bn_ok / 100.0) + 0.01, now=now)
                m3 = _mk_market(exchange="gate", symbol="BTWUSDT", bid=50.0, ask=50.01, now=now)
                m4 = _mk_market(exchange="bybit", symbol="BTWUSDT", bid=50.01 * (1 + sp_gt_bb / 100.0), ask=50.01 * (1 + sp_gt_bb / 100.0) + 0.01, now=now)
                mkts.extend([m1, m2, m3, m4])
                opps.append(_mk_opp(symbol="BTWUSDT", buy_ex="binance", sell_ex="okx", buy_ask=m1.ask, sell_bid=m2.bid, now=now))
                opps.append(_mk_opp(symbol="BTWUSDT", buy_ex="gate", sell_ex="bybit", buy_ask=m3.ask, sell_bid=m4.bid, now=now))

            # C) HIGHUSDT：高位 5.8% 机会，在 11 个指定分钟突发瞬断缺失（验证高位瞬断误撤 == 0）
            if 100 <= m <= 1220:
                if m not in gap_minutes:
                    mh1 = _mk_market(exchange="binance", symbol="HIGHUSDT", bid=20.0, ask=20.01, now=now)
                    mh2 = _mk_market(exchange="okx", symbol="HIGHUSDT", bid=20.01 * 1.058, ask=20.01 * 1.058 + 0.01, now=now)
                    mkts.extend([mh1, mh2])
                    opps.append(_mk_opp(symbol="HIGHUSDT", buy_ex="binance", sell_ex="okx", buy_ask=mh1.ask, sell_bid=mh2.bid, now=now))

            # D) TRASHUSDT：0 分高逆风深溢价垃圾（全程绝不得进入 S/J）
            mt1 = _mk_market(exchange="gate", symbol="TRASHUSDT", bid=10.0, ask=10.01, funding_rate_pct=1.8, funding_interval_hours=1, premium_index_pct=3.5, volume_24h_usdt=150_000, now=now)
            mt2 = _mk_market(exchange="bitget", symbol="TRASHUSDT", bid=10.10, ask=10.11, funding_rate_pct=-1.8, funding_interval_hours=1, premium_index_pct=-3.5, volume_24h_usdt=150_000, now=now)
            mkts.extend([mt1, mt2])
            opps.append(_mk_opp(symbol="TRASHUSDT", buy_ex="gate", sell_ex="bitget", buy_ask=mt1.ask, sell_bid=mt2.bid, buy_vol=150_000, sell_vol=150_000, buy_fr=1.8, sell_fr=-1.8, buy_iv=1, sell_iv=1, now=now))

            # E) 周期性轮换小波次（每 2 小时新来 1 个正常机会，测试 24h 推送量与磁盘增长）
            wave_idx = m // 120
            if (m % 120) < 30:
                sym_rot = f"ROT{wave_idx}USDT"
                mr1 = _mk_market(exchange="binance", symbol=sym_rot, bid=10.0, ask=10.002, now=now)
                mr2 = _mk_market(exchange="okx", symbol=sym_rot, bid=10.125, ask=10.128, now=now)
                mkts.extend([mr1, mr2])
                opps.append(_mk_opp(symbol=sym_rot, buy_ex="binance", sell_ex="okx", buy_ask=mr1.ask, sell_bid=mr2.bid, now=now))

            res = await engine.evaluate_unified_queue(opps, mkts, risk, fee_settings=fee, now=now, slot_seconds=5.0)
            await engine.reconcile_unified_waves(opps, markets=mkts, risk_settings=risk, now=now, slot_seconds=5.0)

            for c in (*res["S"], *res["J"]):
                if c.score < 18.0:
                    zero_score_in_sj += 1
            if any(c.symbol == "NVDUSDT" for c in res["J"]):
                nvd_j_hits += 1
            if m in gap_minutes and engine.thesis_fsm.get_active("HIGHUSDT") is None:
                high_gap_false_dismiss += 1
            # 在 BTWUSDT 活跃与切路线窗口（60 <= m <= 240）内严查切路线撤卡次数（不含 m>240 自然退场收口）
            if 60 <= m <= 240:
                async with db.execute(
                    "SELECT COUNT(*) AS cnt FROM semi_signals WHERE symbol='BTWUSDT' AND delivery_state='pending_dismiss'"
                ) as cur:
                    route_switch_dismisses += int((await cur.fetchone())["cnt"])
                w_btw = engine.thesis_fsm.get_active("BTWUSDT")
                if w_btw is not None and "gate" in w_btw.primary_route_key:
                    btw_switched_observed = True

            # 模拟 dispatcher 消费 pending_push（统计推送总量并转 active_pushed）
            async with db.execute("SELECT signal_id FROM semi_signals WHERE delivery_state='pending_push'") as cur:
                pending_rows = await cur.fetchall()
            if pending_rows:
                push_new_count += len(pending_rows)
                await db.execute("UPDATE semi_signals SET delivery_state='active_pushed' WHERE delivery_state='pending_push'")
                await db.commit()

        await fb.flush_buffer_if_due(force=True)
        # 检查 WAL checkpoint 以精确计量落盘总大小
        await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        await db.commit()

        db_size_mb = db_file.stat().st_size / (1024.0 * 1024.0)

        # ---- 24h 生产硬门禁断言 ----
        assert zero_score_in_sj == 0, f"0分/低分进入 S/J: {zero_score_in_sj}"
        assert btw_switched_observed, "BTWUSDT 未在重放中发生主推路线切换"
        assert route_switch_dismisses == 0, f"切路线误撤卡: {route_switch_dismisses}"
        assert nvd_j_hits >= 1, "NVDUSDT 未捞回进入 J 层"
        assert high_gap_false_dismiss == 0, f"高位瞬断误撤: {high_gap_false_dismiss}"
        assert push_new_count <= 56, f"24h 推送量超限: {push_new_count} > 56"
        assert db_size_mb <= 3.0, f"24h SQLite 体积超标: {db_size_mb:.3f} MB > 3.0 MB"
        assert PARAMS_HASH and len(PARAMS_HASH) == 12
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 11. 红队审计 P0 / P1 / P2 专项防回归门禁
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_11_redteam_p0_p1_p2_regression_guards() -> None:
    from app.services.semi_feedback_store import _safe_json
    from app.services.semi_signal_engine import _pingdeck_message_key

    db_lock = asyncio.Lock()
    db = await _open_mem_db()
    try:
        repo = SemiSignalRepository(db, db_lock=db_lock)
        fb = SemiFeedbackStore(db, db_lock=db_lock)
        validator = _StubOrderbookValidator(default_capacity_usdt=4_000.0)
        engine = _mk_engine(repo, fb, orderbook_validator=validator)
        t0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
        risk = RiskSettings()
        fee = FeeSettings()

        rk = baseline_route_key("FF", "CLIMBUSDT", "binance", "future", "okx", "future")
        for k in range(30):
            engine.baseline.observe(rk, 0.05, int((t0 - timedelta(hours=3) + timedelta(minutes=k * 5)).timestamp()))

        # [P0] 波次在 O 层出生（V* ~ 0.30%），随后爬坡连续 2 拍晋升 S 层：必须触发 pending_push + ENTER 快照 + outcome_tracker
        m_o1 = _mk_market(exchange="binance", symbol="CLIMBUSDT", bid=100.0, ask=100.02, now=t0)
        m_o2 = _mk_market(exchange="okx", symbol="CLIMBUSDT", bid=100.68, ask=100.70, now=t0)
        opp_o = _mk_opp(symbol="CLIMBUSDT", buy_ex="binance", sell_ex="okx", buy_ask=m_o1.ask, sell_bid=m_o2.bid, now=t0)
        res_o = await engine.evaluate_unified_queue([opp_o], [m_o1, m_o2], risk, fee_settings=fee, now=t0)
        assert len(res_o["O"]) == 1 and len(res_o["S"]) == 0
        assert engine.thesis_fsm.get_active("CLIMBUSDT").tier == "O"

        # 价差拉升至 +1.55%，连续 2 拍满足升层确认 O -> S
        res_s = None
        for step in (1, 2):
            ts_s = t0 + timedelta(seconds=step * 5)
            m_s1 = _mk_market(exchange="binance", symbol="CLIMBUSDT", bid=100.0, ask=100.02, now=ts_s)
            m_s2 = _mk_market(exchange="okx", symbol="CLIMBUSDT", bid=101.58, ask=101.60, now=ts_s)
            opp_s = _mk_opp(symbol="CLIMBUSDT", buy_ex="binance", sell_ex="okx", buy_ask=m_s1.ask, sell_bid=m_s2.bid, now=ts_s)
            res_s = await engine.evaluate_unified_queue([opp_s], [m_s1, m_s2], risk, fee_settings=fee, now=ts_s)
        assert res_s is not None and len(res_s["S"]) == 1
        rows = await repo.list_recent(active_only=True, now_ms=int((t0 + timedelta(seconds=10)).timestamp() * 1000))
        assert len(rows) == 1
        assert rows[0]["delivery_state"] == "pending_push"
        assert fb.outcome_tracker.tracked_count >= 1
        async with db.execute(
            "SELECT COUNT(*) AS cnt FROM semi_snapshots WHERE symbol='CLIMBUSDT' AND event='ENTER' AND tier='S'"
        ) as cur:
            assert int((await cur.fetchone())["cnt"]) >= 1

        # [P1-1] _pingdeck_message_key 锁定 group_key，切 signal_key 不漂移
        sig_a = {"signal_key": "k_old", "group_key": "CLIMBUSDT:w1", "metrics": {}}
        sig_b = {"signal_key": "k_new", "group_key": "CLIMBUSDT:w1", "metrics": {}}
        assert _pingdeck_message_key(sig_a, None) == "semi:CLIMBUSDT:w1"
        assert _pingdeck_message_key(sig_b, None) == "semi:CLIMBUSDT:w1"

        # [P1-2] S->J 降层 SILENT_DISMISS 置 pending_dismiss，后续静默更新绝不吞掉 pending_dismiss
        sig_id = rows[0]["signal_id"]
        await db.execute("UPDATE semi_signals SET delivery_state='active_pushed' WHERE signal_id=?", (sig_id,))
        await db.commit()
        cand_s = res_s["S"][0]
        r_downgrade = await repo.upsert_unified_wave_signal(
            cand_s,
            group_key=rows[0]["group_key"],
            wave_id=rows[0]["wave_id"],
            queue_tier="J",
            family="PULSE",
            h_star="1h",
            v_star=0.60,
            defects=[],
            frontier_shadow=[],
            primary_since_ts=int(t0.timestamp() * 1000),
            push_action="SILENT_DISMISS",
            should_increment_ver=True,
            now_ms=int((t0 + timedelta(seconds=15)).timestamp() * 1000),
        )
        assert r_downgrade["delivery_state"] == "pending_dismiss"
        r_silent = await repo.upsert_unified_wave_signal(
            cand_s,
            group_key=rows[0]["group_key"],
            wave_id=rows[0]["wave_id"],
            queue_tier="J",
            family="PULSE",
            h_star="1h",
            v_star=0.61,
            defects=[],
            frontier_shadow=[],
            primary_since_ts=int(t0.timestamp() * 1000),
            push_action="SILENT",
            should_increment_ver=False,
            now_ms=int((t0 + timedelta(seconds=20)).timestamp() * 1000),
        )
        assert r_silent["delivery_state"] == "pending_dismiss"

        # [P1-3] 同币次路线命中硬垃圾（成交额 < 20 万 U）绝不 1 拍误杀在途主波次
        t_alt = t0 + timedelta(seconds=25)
        m_junk1 = _mk_market(exchange="gate", symbol="CLIMBUSDT", bid=100.0, ask=100.05, volume_24h_usdt=50_000, now=t_alt)
        m_junk2 = _mk_market(exchange="bitget", symbol="CLIMBUSDT", bid=101.0, ask=101.05, volume_24h_usdt=50_000, now=t_alt)
        opp_junk = _mk_opp(
            symbol="CLIMBUSDT", buy_ex="gate", sell_ex="bitget",
            buy_ask=m_junk1.ask, sell_bid=m_junk2.bid, buy_vol=50_000, sell_vol=50_000, now=t_alt,
        )
        await engine.evaluate_unified_queue([opp_junk], [m_junk1, m_junk2], risk, fee_settings=fee, now=t_alt)
        # 在途波次必须仍存活（进入 WEAK 防抖而非 1 拍 CLOSED）
        w_after_junk = engine.thesis_fsm.get_active("CLIMBUSDT")
        assert w_after_junk is not None and w_after_junk.state == "WEAK"

        # [P1-4] NaN / Inf JSON 清洗不抛异常
        cleaned = json.loads(_safe_json({"v": float("nan"), "inf": float("inf"), "ok": 1.25}))
        assert cleaned == {"v": None, "inf": None, "ok": 1.25}

        # [P2-4] client_event_id 幂等去重
        s1, l1 = await fb.record_user_label_atomic(
            group_key="CLIMBUSDT:w1", wave_id="w1", signal_id=sig_id, symbol="CLIMBUSDT",
            tier="S", family="PULSE", h_star="1h", v_star=1.2, score=60.0,
            primary_route_key="rk1", features={}, source="web", label="APPROVE",
            client_event_id="idem-test-001", ts_ms=int(t0.timestamp() * 1000),
        )
        s2, l2 = await fb.record_user_label_atomic(
            group_key="CLIMBUSDT:w1", wave_id="w1", signal_id=sig_id, symbol="CLIMBUSDT",
            tier="S", family="PULSE", h_star="1h", v_star=1.2, score=60.0,
            primary_route_key="rk1", features={}, source="web", label="APPROVE",
            client_event_id="idem-test-001", ts_ms=int(t0.timestamp() * 1000) + 500,
        )
        assert (s1, l1) == (s2, l2)

        # [P2-2] OutcomeTracker 跨结算点使用结算前缓存费率而非跨期后的新一期预测费率
        settle_t = t0 + timedelta(minutes=10)
        snap_settle = await fb.write_snapshot_sync(
            event="ENTER", group_key="SETUSDT:w1", wave_id="w1", signal_id="sig-set",
            symbol="SETUSDT", tier="S", family="CARRY", h_star="8h", v_star=1.0, score=65.0,
            primary_route_key="rk-set",
            features={
                "open_exec_pct": 0.80,
                "cost_pct": 0.12,
                "route": {
                    "buy_exchange": "binance", "buy_market_type": "future", "buy_raw_symbol": "SETUSDT",
                    "sell_exchange": "okx", "sell_market_type": "future", "sell_raw_symbol": "SETUSDT",
                },
            },
            register_outcome=True,
            ts_ms=int(t0.timestamp() * 1000),
        )
        # 结算前 1 分钟：买腿 -0.10%、卖腿 +0.25%（应实结 +0.35%）
        await fb.outcome_tracker.on_markets_tick(
            [
                _mk_market(exchange="binance", symbol="SETUSDT", bid=100.0, ask=100.02, funding_rate_pct=-0.10, next_funding_time=settle_t, now=settle_t - timedelta(minutes=1)),
                _mk_market(exchange="okx", symbol="SETUSDT", bid=100.80, ask=100.82, funding_rate_pct=0.25, next_funding_time=settle_t, now=settle_t - timedelta(minutes=1)),
            ],
            now_ms=int((settle_t - timedelta(minutes=1)).timestamp() * 1000),
        )
        # 越过结算点后：新一期预测费率翻转为买 +0.05%、卖 -0.05%（绝不得误记 -0.10%）
        await fb.outcome_tracker.on_markets_tick(
            [
                _mk_market(exchange="binance", symbol="SETUSDT", bid=100.0, ask=100.02, funding_rate_pct=0.05, next_funding_time=settle_t + timedelta(hours=8), now=settle_t + timedelta(minutes=1)),
                _mk_market(exchange="okx", symbol="SETUSDT", bid=100.80, ask=100.82, funding_rate_pct=-0.05, next_funding_time=settle_t + timedelta(hours=8), now=settle_t + timedelta(minutes=1)),
            ],
            now_ms=int((settle_t + timedelta(minutes=1)).timestamp() * 1000),
        )
        tracked = fb.outcome_tracker._items[snap_settle]
        assert tracked.settled_n == 2
        assert tracked.funding_realized == pytest.approx(0.35, abs=1e-4)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_12_hotfix_db_path_and_nonblocking_3000_opp_perf():
    """首尔实盘热修回归锁：main.py 无未定义 semi_db_path，且 3000 路全市场评估零事件循环长阻塞且不误杀 NVDUSDT。"""
    import time

    main_src = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert "semi_db_path" not in main_src
    assert "from pathlib import Path" in main_src

    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    try:
        db_lock = asyncio.Lock()
        repo = SemiSignalRepository(db, db_lock=db_lock)
        fb = SemiFeedbackStore(db, db_lock=db_lock)
        engine = _mk_engine(repo, fb, orderbook_validator=None)
        t0 = datetime(2026, 12, 25, 2, 0, tzinfo=UTC)
        mkts: list[MarketSnapshot] = []
        opps: list[Opportunity] = []
        # 2000 条低于 20万U 垃圾 + 950 条平价差流动物种 + 50 条高价差含 NVDUSDT
        for i in range(2000):
            sym = f"THIN{i}USDT"
            m1 = _mk_market(exchange="gate", symbol=sym, bid=1.0, ask=1.001, volume_24h_usdt=40_000, now=t0)
            m2 = _mk_market(exchange="bitget", symbol=sym, bid=1.015, ask=1.016, volume_24h_usdt=40_000, now=t0)
            mkts.extend([m1, m2])
            opps.append(_mk_opp(symbol=sym, buy_ex="gate", sell_ex="bitget", buy_ask=m1.ask, sell_bid=m2.bid, buy_vol=40_000, sell_vol=40_000, now=t0))
        for i in range(950):
            sym = f"FLAT{i}USDT"
            m1 = _mk_market(exchange="binance", symbol=sym, bid=10.0, ask=10.001, funding_rate_pct=0.005, volume_24h_usdt=5_000_000, now=t0)
            m2 = _mk_market(exchange="okx", symbol=sym, bid=10.003, ask=10.004, funding_rate_pct=0.005, volume_24h_usdt=5_000_000, now=t0)
            mkts.extend([m1, m2])
            opps.append(_mk_opp(symbol=sym, buy_ex="binance", sell_ex="okx", buy_ask=m1.ask, sell_bid=m2.bid, buy_vol=5_000_000, sell_vol=5_000_000, buy_fr=0.005, sell_fr=0.005, now=t0))
        # 好肉 NVDUSDT 必须被捞回 J 层（120万U -> 仅 DEPTH_UNVERIFIED + NO_BASELINE 2 个 major，稳入 J）
        m_nb = _mk_market(exchange="okx", symbol="NVDUSDT", bid=100.0, ask=100.02, funding_rate_pct=-0.12, funding_interval_hours=4, next_funding_time=t0 + timedelta(hours=1), premium_index_pct=-0.20, volume_24h_usdt=1_200_000, now=t0)
        m_ns = _mk_market(exchange="bitget", symbol="NVDUSDT", bid=100.65, ask=100.67, funding_rate_pct=0.12, funding_interval_hours=4, next_funding_time=t0 + timedelta(hours=1), premium_index_pct=0.35, volume_24h_usdt=1_200_000, now=t0)
        mkts.extend([m_nb, m_ns])
        opps.append(_mk_opp(symbol="NVDUSDT", buy_ex="okx", sell_ex="bitget", buy_ask=m_nb.ask, sell_bid=m_ns.bid, buy_vol=1_200_000, sell_vol=1_200_000, buy_fr=-0.12, sell_fr=0.12, buy_iv=4, sell_iv=4, now=t0))

        # 并发心跳监测最大单次事件循环阻塞
        max_lag_ms = 0.0
        done_evt = asyncio.Event()

        async def _probe_lag() -> None:
            nonlocal max_lag_ms
            prev = time.perf_counter()
            while not done_evt.is_set():
                await asyncio.sleep(0.01)
                now_p = time.perf_counter()
                lag = (now_p - prev - 0.01) * 1000.0
                if lag > max_lag_ms:
                    max_lag_ms = lag
                prev = now_p

        probe_task = asyncio.create_task(_probe_lag())
        t_start = time.perf_counter()
        res = await engine.evaluate_unified_queue(opps, mkts, RiskSettings(), fee_settings=FeeSettings(), now=t0)
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        done_evt.set()
        await probe_task

        assert any(c.symbol == "NVDUSDT" for c in res["J"]), f"NVDUSDT missed: {res}"
        assert max_lag_ms < 250.0, f"event loop lag too high: {max_lag_ms:.1f}ms (total={elapsed_ms:.1f}ms)"
        assert elapsed_ms < 2500.0, f"3000-opp eval too slow: {elapsed_ms:.1f}ms"
    finally:
        await db.close()


async def test_t040_restart_orphan_sj_row_reconciled_after_first_scan_and_grace():
    """#T040: 重启后 DB 残留带 group_key 的 ACTIVE 孤儿 J 行，首扫前/宽限期内不误撤，首扫+过宽限后自动撤旧。"""
    from app.services.semi_signal_engine import SemiAutoSignalCandidate
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    try:
        db_lock = asyncio.Lock()
        repo = SemiSignalRepository(db, db_lock=db_lock)
        fb = SemiFeedbackStore(db, db_lock=db_lock)
        t0 = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
        now_ms = int(t0.timestamp() * 1000)

        # 模拟重启前进程写入并已推送的 JELLYJELLYUSDT J 层行（TTL 3600s）
        stale_cand = SemiAutoSignalCandidate(
            signal_id="orphan-jelly-1",
            signal_key="SPREAD_REVERSION:FF:JELLYJELLYUSDT:binance:future->okx:future",
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="JELLYJELLYUSDT",
            pair_type="FF",
            route={
                "symbol": "JELLYJELLYUSDT",
                "buy_exchange": "binance",
                "buy_market_type": "future",
                "sell_exchange": "okx",
                "sell_market_type": "future",
            },
            metrics={"queue_tier": "J", "group_key": "JELLYJELLYUSDT:oldwave", "v_star": 1.1},
            red_flags=[],
            score=52.0,
            expires_at_ms=now_ms + 3_600_000,
            created_at_ms=now_ms - 60_000,
        )
        await repo.upsert_unified_wave_signal(
            stale_cand,
            group_key="JELLYJELLYUSDT:oldwave",
            wave_id="oldwave",
            queue_tier="J",
            family="PULSE",
            h_star="4h",
            v_star=1.1,
            defects=[],
            frontier_shadow=[],
            primary_since_ts=now_ms - 60_000,
            push_action="PUSH_NEW",
            should_increment_ver=False,
            now_ms=now_ms - 60_000,
        )
        # 标记为已推送，核验孤儿撤旧时转 pending_dismiss
        await db.execute("UPDATE semi_signals SET delivery_state='active_pushed' WHERE signal_id='orphan-jelly-1'")
        await db.commit()

        # 模拟重启后的全新引擎（内存 _groups 为空）
        engine = _mk_engine(repo, fb, orderbook_validator=None)
        m1 = _mk_market(exchange="binance", symbol="JELLYJELLYUSDT", bid=1.002, ask=1.003, now=t0)
        m2 = _mk_market(exchange="okx", symbol="JELLYJELLYUSDT", bid=1.000, ask=1.001, now=t0)
        opps = [_mk_opp(symbol="JELLYJELLYUSDT", buy_ex="binance", sell_ex="okx", buy_ask=m1.ask, sell_bid=m2.bid, now=t0)]

        # 1) 空 markets 冷启动拍次与首轮扫描前（即使宽限为 0），均绝不能误撤仍在途的 DB 行
        await engine.evaluate_unified_queue([], [], RiskSettings(), fee_settings=FeeSettings(), now=t0)
        assert engine._unified_queue_scan_count == 0
        closed_before = await engine.reconcile_unified_waves(opps, markets=[m1, m2], now=t0, orphan_grace_seconds=0.0)
        assert closed_before == 0
        assert len(await repo.list_status_active()) == 1

        # 2) 完成首轮扫描（JELLYJELLY 现已负价差，未入 S/J），但仍在 30s 启动宽限内 -> 暂不撤
        await engine.evaluate_unified_queue(opps, [m1, m2], RiskSettings(), fee_settings=FeeSettings(), now=t0)
        closed_in_grace = await engine.reconcile_unified_waves(opps, markets=[m1, m2], now=t0, orphan_grace_seconds=60.0)
        assert closed_in_grace == 0
        assert len(await repo.list_status_active()) == 1

        # 3) 过宽限后 -> 孤儿行被自动 INVALIDATED 撤旧且原 active_pushed 转 pending_dismiss
        engine._started_at_monotonic -= 35.0
        closed_after = await engine.reconcile_unified_waves(opps, markets=[m1, m2], now=t0, orphan_grace_seconds=30.0)
        assert closed_after == 1
        assert len(await repo.list_status_active()) == 0
        async with db.execute("SELECT status, delivery_state, dismiss_reason FROM semi_signals WHERE signal_id='orphan-jelly-1'") as cur:
            row = await cur.fetchone()
        assert row["status"] == "INVALIDATED"
        assert row["delivery_state"] == "pending_dismiss"
        assert "孤儿" in row["dismiss_reason"]
    finally:
        await db.close()


async def test_t040_runtime_sj_to_o_downgrade_and_overflow_close_db_row():
    """#T040: 运行期正常 J->O 降层（wave.tier 已提前改为 O，prev_tier=J）以及超 O_MEMORY_CAPACITY 截断均必须关闭 DB 行。"""
    from unittest.mock import patch
    from app.services.semi_signal_engine import SemiAutoSignalCandidate
    from app.services.semi_thesis_fsm import ThesisTransition, WaveThesisState

    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await initialize_schema(db)
    try:
        db_lock = asyncio.Lock()
        repo = SemiSignalRepository(db, db_lock=db_lock)
        fb = SemiFeedbackStore(db, db_lock=db_lock)
        engine = _mk_engine(repo, fb, orderbook_validator=None)
        t0 = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
        now_ms = int(t0.timestamp() * 1000)

        # 预置 2 条 ACTIVE 的 J 层记录（正常降层 + 第 2 条被 O_MEMORY_CAPACITY 截断）
        syms = ["AAAUSDT", "BBBUSDT"]
        mkts: list[MarketSnapshot] = []
        opps: list[Opportunity] = []
        for idx, sym in enumerate(syms):
            gk = f"{sym}:w{idx}"
            cand = SemiAutoSignalCandidate(
                signal_id=f"sig-{sym}",
                signal_key=f"SPREAD_REVERSION:FF:{sym}:binance:future->okx:future",
                strategy_type="SPREAD_REVERSION",
                tier="ACTIONABLE",
                symbol=sym,
                pair_type="FF",
                route={"symbol": sym, "buy_exchange": "binance", "buy_market_type": "future", "sell_exchange": "okx", "sell_market_type": "future"},
                metrics={"queue_tier": "J", "group_key": gk},
                red_flags=[],
                score=45.0,
                expires_at_ms=now_ms + 900_000,
                created_at_ms=now_ms - 10_000,
            )
            await repo.upsert_unified_wave_signal(
                cand, group_key=gk, wave_id=f"w{idx}", queue_tier="J", family="PULSE",
                h_star="4h", v_star=0.8, defects=[], frontier_shadow=[],
                primary_since_ts=now_ms - 10_000, push_action="PUSH_NEW",
                should_increment_ver=False, now_ms=now_ms - 10_000,
            )
            # 模拟 advance_wave 已先将 wave.tier 改为 O，仅在 transition.prev_tier 保留 J
            m1 = _mk_market(exchange="binance", symbol=sym, bid=10.0, ask=10.01, volume_24h_usdt=2_000_000, now=t0)
            m2 = _mk_market(exchange="okx", symbol=sym, bid=10.06, ask=10.07, volume_24h_usdt=2_000_000, now=t0)
            mkts.extend([m1, m2])
            opps.append(_mk_opp(symbol=sym, buy_ex="binance", sell_ex="okx", buy_ask=m1.ask, sell_bid=m2.bid, buy_vol=2_000_000, sell_vol=2_000_000, now=t0))

            wave = WaveThesisState(
                group_key=gk,
                wave_id=f"w{idx}",
                signal_id=f"sig-{sym}",
                symbol=sym,
                tier="J",
                state="ACTIVE",
                family="PULSE",
                h_star="4h",
                v_star=0.8,
                primary_route_key=cand.signal_key,
                entered_at_ms=now_ms - 10_000,
                last_seen_ms=now_ms - 5_000,
                primary_since_ms=now_ms - 10_000,
                initial_anchor_pct=0.0,
                last_open_spread_pct=0.5,
            )
            engine.thesis_fsm._groups[sym] = wave

        def _fake_cap(evals, sj_cap=15):
            # 让两条都落入 o_bundles，且模拟 wave.tier 已提前变成 O（prev_tier="J"）
            out_o = []
            for _gk, _tier, _rk, bundle in evals:
                w = bundle["wave"]
                w.tier = "O"
                bundle["transition"] = ThesisTransition(
                    group_key=w.group_key,
                    wave_id=w.wave_id,
                    prev_state="ACTIVE",
                    new_state="COOL",
                    prev_tier="J",
                    new_tier="O",
                    events=("TIER_CHANGE",),
                    should_increment_ver=True,
                    reason="mock J->O downgrade",
                )
                out_o.append(bundle)
            return [], [], out_o

        with patch("app.services.semi_signal_engine.apply_sj_capacity_cap", side_effect=_fake_cap), \
             patch("app.services.semi_signal_engine.O_MEMORY_CAPACITY", 1):
            res = await engine.evaluate_unified_queue(opps, mkts, RiskSettings(), fee_settings=FeeSettings(), now=t0)
            assert len(res["O"]) == 1

        # 两条（包含被 O_MEMORY_CAPACITY=1 截断的第 2 条）都必须从 SQLite ACTIVE 撤旧
        assert await repo.list_status_active() == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_t074_unified_queue_evicts_recent_watch_on_promote_and_close() -> None:
    """#T074: O→S/J 晋升、波次关闭与 reconcile_unified_waves 孤儿/超时关闭均须立即清理 _recent_watch_by_id 与 _o_tier_queue。"""
    import time
    from unittest.mock import AsyncMock, patch

    db_lock = asyncio.Lock()
    db = await _open_mem_db()
    try:
        repo = SemiSignalRepository(db, db_lock=db_lock)
        fb = SemiFeedbackStore(db, db_lock=db_lock)
        validator = _StubOrderbookValidator(default_capacity_usdt=4_000.0)
        engine = _mk_engine(repo, fb, orderbook_validator=validator)
        t0 = datetime(2026, 12, 30, 11, 36, tzinfo=UTC)
        risk = RiskSettings()
        fee = FeeSettings()

        # 1) O 层出生后，人工确认 _recent_watch_by_id 已记录该 signal_id
        rk_old = baseline_route_key("FF", "SUPERUSDT", "bitget", "future", "bybit", "future")
        rk_new = baseline_route_key("FF", "SUPERUSDT", "hyperliquid", "future", "bybit", "future")
        for k in range(30):
            ts_b = int((t0 - timedelta(hours=3) + timedelta(minutes=k * 5)).timestamp())
            engine.baseline.observe(rk_old, 0.05, ts_b)
            engine.baseline.observe(rk_new, 0.05, ts_b)

        m_o1 = _mk_market(exchange="bitget", symbol="SUPERUSDT", bid=1.00, ask=1.0002, now=t0)
        m_o2 = _mk_market(exchange="bybit", symbol="SUPERUSDT", bid=1.0068, ask=1.0070, now=t0)
        opp_o = _mk_opp(symbol="SUPERUSDT", buy_ex="bitget", sell_ex="bybit", buy_ask=m_o1.ask, sell_bid=m_o2.bid, now=t0)
        res_o = await engine.evaluate_unified_queue([opp_o], [m_o1, m_o2], risk, fee_settings=fee, now=t0)
        assert len(res_o["O"]) == 1
        sid = res_o["O"][0].signal_id
        assert engine.get_watch_signal(sid) is not None
        assert sid in engine._recent_watch_by_id

        # 2) 切换路线并拉升至 J/S 晋升（连续 2 拍确认）：晋升后 _recent_watch_by_id 与 _o_tier_queue 不得再残留旧 O 层记录
        res_sj = None
        for step in (1, 2):
            ts_s = t0 + timedelta(seconds=step * 5)
            m_s1 = _mk_market(exchange="hyperliquid", symbol="SUPERUSDT", bid=1.00, ask=1.0002, now=ts_s)
            m_s2 = _mk_market(exchange="bybit", symbol="SUPERUSDT", bid=1.0160, ask=1.0162, now=ts_s)
            opp_s = _mk_opp(symbol="SUPERUSDT", buy_ex="hyperliquid", sell_ex="bybit", buy_ask=m_s1.ask, sell_bid=m_s2.bid, now=ts_s)
            res_sj = await engine.evaluate_unified_queue([opp_s], [m_s1, m_s2], risk, fee_settings=fee, now=ts_s)
        assert res_sj is not None and (len(res_sj["S"]) + len(res_sj["J"])) == 1
        assert sid not in engine._recent_watch_by_id
        assert all(item.signal_id != sid for item in engine._o_tier_queue)
        assert engine.get_watch_signal(sid) is None

        # 3) 模拟波次在 reconcile_unified_waves 中因 GAP 超时收口（第 1 拍入 GAP，超 T_gap 后第 2 拍 CLOSED）时清理残留缓存
        stale_cand = res_o["O"][0]
        engine._recent_watch_by_id[sid] = (time.monotonic(), stale_cand.to_dict())
        engine._o_tier_queue = [stale_cand]
        await engine.reconcile_unified_waves(
            [],
            markets=[],
            risk_settings=risk,
            now=t0 + timedelta(seconds=15),
            slot_seconds=5.0,
            orphan_grace_seconds=0.0,
        )
        closed = await engine.reconcile_unified_waves(
            [],
            markets=[],
            risk_settings=risk,
            now=t0 + timedelta(minutes=15),
            slot_seconds=5.0,
            orphan_grace_seconds=0.0,
        )
        assert closed >= 1
        assert sid not in engine._recent_watch_by_id
        assert all(item.signal_id != sid for item in engine._o_tier_queue)

        # 4) 红队回归：upsert_unified_wave_signal 失败时不得提前摘除旧观察缓存；孤儿对账不得误清活跃 O 层
        engine._recent_watch_by_id[sid] = (time.monotonic(), stale_cand.to_dict())
        engine._o_tier_queue = [stale_cand]
        with patch.object(repo, "list_status_active", AsyncMock(return_value=[{"group_key": stale_cand.metrics["group_key"], "signal_id": sid}])), \
             patch.object(repo, "close_unified_wave_signal", AsyncMock(return_value=True)):
            # 构造活跃 O 层波次（state="ACTIVE", tier="O"）模拟孤儿行对账
            from app.services.semi_thesis_fsm import WaveThesisState

            active_o_wave = WaveThesisState(
                group_key=stale_cand.metrics["group_key"],
                wave_id="w_o_live",
                signal_id=sid,
                symbol="SUPERUSDT",
                tier="O",
                state="ACTIVE",
                family="PULSE",
                h_star="1h",
                v_star=0.4,
                primary_route_key=stale_cand.signal_key,
                entered_at_ms=int(t0.timestamp() * 1000),
                last_seen_ms=int(t0.timestamp() * 1000),
                primary_since_ms=int(t0.timestamp() * 1000),
                initial_anchor_pct=0.0,
                last_open_spread_pct=0.5,
            )
            engine.thesis_fsm._groups["SUPERUSDT"] = active_o_wave
            await engine.reconcile_unified_waves([], markets=[], risk_settings=risk, now=t0 + timedelta(minutes=20), orphan_grace_seconds=0.0)
            assert sid in engine._recent_watch_by_id

        # 5) J→O 降级且未超出 O 容量时：清理旧 S/J 期间记录后重新写入新 O 层
        from app.services.semi_thesis_fsm import ThesisTransition

        t5 = t0 + timedelta(minutes=30)
        engine.thesis_fsm._groups.pop("SUPERUSDT", None)
        m_o5_1 = _mk_market(exchange="bitget", symbol="SUPERUSDT", bid=1.00, ask=1.0002, now=t5)
        m_o5_2 = _mk_market(exchange="bybit", symbol="SUPERUSDT", bid=1.0068, ask=1.0070, now=t5)
        opp_o5 = _mk_opp(symbol="SUPERUSDT", buy_ex="bitget", sell_ex="bybit", buy_ask=m_o5_1.ask, sell_bid=m_o5_2.bid, now=t5)
        res_o_re = await engine.evaluate_unified_queue([opp_o5], [m_o5_1, m_o5_2], risk, fee_settings=fee, now=t5)
        assert len(res_o_re["O"]) == 1
        sid_o_re = res_o_re["O"][0].signal_id
        assert sid_o_re in engine._recent_watch_by_id

        # 模拟原波次已落盘在 J 层后降级到 O 层（未溢出容量）：先清旧缓存再写入新 O 层候选
        w_j_down = engine.thesis_fsm._groups["SUPERUSDT"]
        w_j_down.tier = "J"

        def _fake_down_cap(evals, sj_cap=15):
            out_o = []
            for _gk, _tier, _rk, bundle in evals:
                w = bundle["wave"]
                w.tier = "O"
                bundle["transition"] = ThesisTransition(
                    group_key=w.group_key,
                    wave_id=w.wave_id,
                    prev_state="ACTIVE",
                    new_state="COOL",
                    prev_tier="J",
                    new_tier="O",
                    events=("TIER_CHANGE",),
                    should_increment_ver=True,
                    reason="mock J->O downgrade",
                )
                out_o.append(bundle)
            return [], [], out_o

        with patch("app.services.semi_signal_engine.apply_sj_capacity_cap", side_effect=_fake_down_cap), \
             patch.object(repo, "close_unified_wave_signal", AsyncMock(return_value=True)):
            res_down = await engine.evaluate_unified_queue([opp_o5], [m_o5_1, m_o5_2], risk, fee_settings=fee, now=t5 + timedelta(seconds=5))
        assert len(res_down["O"]) == 1
        assert sid_o_re in engine._recent_watch_by_id
        assert engine.get_watch_signal(sid_o_re) is not None

        # 6) upsert_unified_wave_signal 抛异常（db_ok=False）时不得提前摘除旧缓存
        engine._recent_watch_by_id[sid_o_re] = (time.monotonic(), res_o_re["O"][0].to_dict())
        with patch.object(repo, "upsert_unified_wave_signal", AsyncMock(side_effect=RuntimeError("db busy"))):
            for step in (1, 2):
                ts_f = t5 + timedelta(seconds=10 + step * 5)
                m_f1 = _mk_market(exchange="bitget", symbol="SUPERUSDT", bid=1.00, ask=1.0002, now=ts_f)
                m_f2 = _mk_market(exchange="bybit", symbol="SUPERUSDT", bid=1.0160, ask=1.0162, now=ts_f)
                opp_f = _mk_opp(symbol="SUPERUSDT", buy_ex="bitget", sell_ex="bybit", buy_ask=m_f1.ask, sell_bid=m_f2.bid, now=ts_f)
                await engine.evaluate_unified_queue([opp_f], [m_f1, m_f2], risk, fee_settings=fee, now=ts_f)
        assert sid_o_re in engine._recent_watch_by_id
    finally:
        await db.close()

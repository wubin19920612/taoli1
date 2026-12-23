"""半自动 semi-opp 撤旧防抖与同波段首报时间保留单测。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import BigSpreadMute, RiskSettings
from app.services.arb_regime_analyzer import RollingPremiumFundingMemory
from app.services.event_intel_context import EventIntelContextReader, EventIntelRedFlag, EventIntelSymbolContext
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    SemiSignalThresholds,
    render_semi_signal_pingdeck_payload,
    signal_key_for_route,
)


def _mk_opp(
    symbol: str = "CLOUSDT",
    buy_ex: str = "bybit",
    sell_ex: str = "binance",
    *,
    open_pct: float = 0.92,
    fee_adj_pct: float = 0.77,
    now: datetime,
) -> Opportunity:
    buy_px = 0.0579
    sell_px = buy_px * (1.0 + open_pct / 100.0)
    return Opportunity(
        id=f"FF:{symbol}:{buy_ex}:future:{sell_ex}:future",
        type=OpportunityType.FF,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=MarketType.FUTURE,
        buy_price=buy_px,
        buy_bid=buy_px * 0.9999,
        buy_ask=buy_px,
        sell_exchange=sell_ex,
        sell_market_type=MarketType.FUTURE,
        sell_price=sell_px,
        sell_bid=sell_px,
        sell_ask=sell_px * 1.0001,
        open_spread_pct=open_pct,
        close_spread_pct=-0.10,
        spread_width_pct=0.02,
        fee_adjusted_open_pct=fee_adj_pct,
        buy_volume_24h_usdt=8_000_000.0,
        sell_volume_24h_usdt=12_000_000.0,
        buy_raw_symbol=symbol,
        sell_raw_symbol=symbol,
        risk_labels=[],
        last_seen_at=now,
    )


def _mk_cand(
    *,
    sig_id: str = "clo-1",
    symbol: str = "CLOUSDT",
    open_pct: float = 0.92,
    net_pct: float = 0.77,
    now_ms: int,
    ttl_ms: int = 180_000,
    score: float = 78.0,
    extra_metrics: dict[str, Any] | None = None,
) -> SemiAutoSignalCandidate:
    metrics: dict[str, Any] = {
        "open_spread_pct": open_pct,
        "executable_open_pct": open_pct,
        "net_edge_pct": net_pct,
        "conservative_net_edge_pct": net_pct,
        "max_positive_edge_usdt": 1_751.0,
    }
    if extra_metrics:
        metrics.update(extra_metrics)
    return SemiAutoSignalCandidate(
        signal_id=sig_id,
        signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", symbol, "bybit", "future", "binance", "future"),
        strategy_type="SPREAD_REVERSION",
        tier="ACTIONABLE",
        symbol=symbol,
        pair_type="FF",
        route={
            "symbol": symbol,
            "pair_type": "FF",
            "buy_exchange": "bybit",
            "buy_market_type": "future",
            "buy_raw_symbol": symbol,
            "sell_exchange": "binance",
            "sell_market_type": "future",
            "sell_raw_symbol": symbol,
        },
        metrics=metrics,
        red_flags=(),
        score=score,
        expires_at_ms=now_ms + ttl_ms,
        created_at_ms=now_ms,
    )


def _field_by_label(payload: dict[str, Any], label: str) -> dict[str, Any] | None:
    return next((f for f in payload["card"]["fields"] if f.get("label") == label), None)


@pytest.mark.asyncio
async def test_reconcile_debounce_holds_transient_dips_and_resets_on_recovery() -> None:
    """单拍/双拍瞬时回踩或行情短暂消失不得闪撤；恢复后计数清零；连续 3 拍回落才撤旧并清理内存状态。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        t0 = datetime(2026, 12, 16, 12, 5, 54, tzinfo=UTC)  # 20:05:54 UTC+8
        t0_ms = int(t0.timestamp() * 1000)
        cand = _mk_cand(now_ms=t0_ms, open_pct=0.92, net_pct=0.77)
        await repo.upsert_actionable(cand, now_ms=t0_ms)
        await repo.record_delivery_outcome(cand.signal_id, expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms)

        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=3),
        )

        # 第 1 拍（+5s）瞬时回踩到 0.04%（复现 CLOUSDT 20:06:00）：必须兜住不撤
        dip_opp = _mk_opp(open_pct=0.04, fee_adj_pct=-0.11, now=t0 + timedelta(seconds=5))
        assert await engine.reconcile_active_signals([dip_opp], now=t0 + timedelta(seconds=5)) == 0
        assert engine._spread_drop_streaks[cand.signal_id] == (1, 1)

        # 第 2 拍（+10s）行情短暂消失：累计第 2 拍仍兜住不撤
        assert await engine.reconcile_active_signals([], now=t0 + timedelta(seconds=10)) == 0
        assert engine._spread_drop_streaks[cand.signal_id] == (1, 2)

        # 第 3 拍（+15s）价差拉回 0.80%（>= 失效线 0.55%）：必须清空回落连击
        recovered = _mk_opp(open_pct=0.80, fee_adj_pct=0.65, now=t0 + timedelta(seconds=15))
        assert await engine.reconcile_active_signals([recovered], now=t0 + timedelta(seconds=15)) == 0
        assert cand.signal_id not in engine._spread_drop_streaks

        # 随后再次连续 3 拍回落：前 2 拍不撤，第 3 拍正式撤旧并清空内存字典
        assert await engine.reconcile_active_signals([dip_opp], now=t0 + timedelta(seconds=20)) == 0
        assert await engine.reconcile_active_signals([dip_opp], now=t0 + timedelta(seconds=25)) == 0
        assert await engine.reconcile_active_signals([dip_opp], now=t0 + timedelta(seconds=30)) == 1
        assert cand.signal_id not in engine._spread_drop_streaks

        stored = await repo.get(cand.signal_id)
        assert stored is not None
        assert stored["status"] == "INVALIDATED"
        assert stored["delivery_state"] == "pending_dismiss"
        assert "连续 3 拍" in stored["dismiss_reason"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_reconcile_debounce_resets_after_source_version_escalation_and_supports_ticks_1() -> None:
    """同信号升级递增 source_version 后旧回落连击失效；confirm_ticks=1 时允许单拍即撤。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        t0 = datetime(2026, 12, 16, 12, 5, 0, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)
        cand = _mk_cand(now_ms=t0_ms, open_pct=0.80, net_pct=0.50)
        await repo.upsert_actionable(cand, now_ms=t0_ms)
        await repo.record_delivery_outcome(cand.signal_id, expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms)

        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=3),
        )
        dip = _mk_opp(open_pct=0.10, fee_adj_pct=-0.05, now=t0 + timedelta(seconds=5))
        assert await engine.reconcile_active_signals([dip], now=t0 + timedelta(seconds=5)) == 0
        assert await engine.reconcile_active_signals([dip], now=t0 + timedelta(seconds=10)) == 0
        assert engine._spread_drop_streaks[cand.signal_id] == (1, 2)

        # 35s 后净边际暴涨触发升级（source_version: 1 -> 2），旧连击计数不得延续到新版本
        esc_cand = _mk_cand(now_ms=t0_ms + 35_000, open_pct=1.30, net_pct=0.95)
        esc_row = await repo.upsert_actionable(esc_cand, now_ms=t0_ms + 35_000)
        assert esc_row["source_version"] == 2
        assert await engine.reconcile_active_signals([dip], now=t0 + timedelta(seconds=40)) == 0
        assert engine._spread_drop_streaks[cand.signal_id] == (2, 1)

        # 若显式配置 invalidation_confirm_ticks=1，则单拍立刻撤旧
        engine_fast = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=1),
        )
        assert await engine_fast.reconcile_active_signals([dip], now=t0 + timedelta(seconds=45)) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_hard_invalidations_bypass_debounce_on_first_tick() -> None:
    """硬失效（到期、静音、黑名单交易所、Event-Intel 硬红灯、高溢价错配僵局）绝不被撤旧防抖拖延。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)

        # 1) 到期立即撤旧
        c_exp = _mk_cand(sig_id="s-exp", symbol="EXPUSDT", now_ms=t0_ms, ttl_ms=10_000)
        await repo.upsert_actionable(c_exp, now_ms=t0_ms)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=3),
        )
        assert await engine.reconcile_active_signals([], now=t0 + timedelta(seconds=11)) == 1
        assert (await repo.get("s-exp"))["status"] == "EXPIRED"  # type: ignore[index]

        # 2) 用户静音立即撤旧
        c_mute = _mk_cand(sig_id="s-mute", symbol="MUTEUSDT", now_ms=t0_ms)
        await repo.upsert_actionable(c_mute, now_ms=t0_ms)
        mute_until = max(t0, datetime.now(UTC)) + timedelta(hours=2)
        risk_mute = RiskSettings(
            big_spread_alert_mutes=[
                BigSpreadMute(symbol="MUTEUSDT", buy_exchange="bybit", sell_exchange="binance", until=mute_until)
            ]
        )
        assert await engine.reconcile_active_signals([], risk_settings=risk_mute, now=t0 + timedelta(seconds=5)) == 1
        assert (await repo.get("s-mute"))["status"] == "DISMISSED"  # type: ignore[index]

        # 3) Event-Intel 硬红灯立即撤旧
        class _HardFlagIntel(EventIntelContextReader):
            def get_symbol_context(self, *args: Any, **kwargs: Any) -> EventIntelSymbolContext:
                return EventIntelSymbolContext(
                    configured=True,
                    stale=False,
                    stale_age_seconds=1.0,
                    stale_reason="",
                    dividend_sensitive=False,
                    downgrade_to_watch=False,
                    red_flags=(
                        EventIntelRedFlag(code="DEPEG_FREEZE", severity="hard", title="脱锚停充", detail="通道维护"),
                    ),
                )

        c_red = _mk_cand(sig_id="s-red", symbol="REDUSDT", now_ms=t0_ms)
        await repo.upsert_actionable(c_red, now_ms=t0_ms)
        engine_red = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=_HardFlagIntel(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=3),
        )
        assert await engine_red.reconcile_active_signals([], now=t0 + timedelta(seconds=5)) == 1
        assert (await repo.get("s-red"))["status"] == "INVALIDATED"  # type: ignore[index]

        # 4) 即使同拍价差也低于失效线，命中 PRICED_IN_FUNDING_TRAP 也必须在第 1 拍立刻撤旧
        mem = RollingPremiumFundingMemory()
        t_trap = datetime(2026, 12, 16, 9, 0, 36, tzinfo=UTC)
        trap_mkts = [
            MarketSnapshot(
                symbol="TRAPUSDT", base="TRAP", quote="USDT", exchange="bybit", market_type=MarketType.FUTURE,
                bid=0.07415, ask=0.07425, bid_size=10_000.0, ask_size=10_000.0,
                volume_24h_usdt=10_000_000.0, funding_rate_pct=-1.0, funding_interval_hours=4,
                funding_next_time=datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC),
                funding_cap_pct=1.0, funding_floor_pct=-1.0, premium_index_pct=-16.77,
                timestamp=t_trap, raw_symbol="TRAPUSDT",
            ),
            MarketSnapshot(
                symbol="TRAPUSDT", base="TRAP", quote="USDT", exchange="binance", market_type=MarketType.FUTURE,
                bid=0.07600, ask=0.07610, bid_size=10_000.0, ask_size=10_000.0,
                volume_24h_usdt=15_000_000.0, funding_rate_pct=-2.0, funding_interval_hours=1,
                funding_next_time=datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC),
                funding_cap_pct=2.0, funding_floor_pct=-2.0, mark_price=0.07600, index_price=0.08848,
                timestamp=t_trap, raw_symbol="TRAPUSDT",
            ),
        ]
        mem.observe_markets(trap_mkts, now=t_trap)
        # trigger open_pct=5.0 -> 失效线=3.0%，当前 open_pct=2.36% < 3.0%（同时满足软回落与硬僵局）
        c_trap = _mk_cand(sig_id="s-trap", symbol="TRAPUSDT", open_pct=5.0, net_pct=4.5, now_ms=int(t_trap.timestamp() * 1000))
        await repo.upsert_actionable(c_trap, now_ms=int(t_trap.timestamp() * 1000))
        opp_trap = _mk_opp("TRAPUSDT", "bybit", "binance", open_pct=2.36, fee_adj_pct=2.21, now=t_trap)
        engine_trap = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            premium_funding_memory=mem,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=3),
        )
        res = await engine_trap.reconcile_active_signals([opp_trap], markets=trap_mkts, risk_settings=RiskSettings(), now=t_trap)
        assert res == 1
        stored_trap = await repo.get("s-trap")
        assert stored_trap is not None
        assert stored_trap["status"] == "INVALIDATED"
        assert "僵局" in stored_trap["dismiss_reason"]
        assert "s-trap" not in engine_trap._spread_drop_streaks
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_wave_first_triggered_preserved_across_updates_and_resets_after_gap_or_mute() -> None:
    """同波段静默刷新/升级/30m 内重激活保留首报时间与计数；超 30m、手动静音或推送失败则开启新波段。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        # 2026-12-16 20:00:17 UTC+8 == 12:00:17 UTC
        t0 = datetime(2026, 12, 16, 12, 0, 17, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)

        # 1) 首次入库：first_triggered_at_ms == t0, wave_trigger_count == 1
        r1 = await repo.upsert_actionable(_mk_cand(now_ms=t0_ms, open_pct=0.70, net_pct=0.30), now_ms=t0_ms)
        assert r1["first_triggered_at_ms"] == t0_ms
        assert r1["metrics"]["first_triggered_at_ms"] == t0_ms
        assert r1["metrics"]["wave_trigger_count"] == 1

        # 未发出前的 pending_push 在线升级不得虚增 wave_trigger_count
        r_coalesced = await repo.upsert_actionable(
            _mk_cand(now_ms=t0_ms + 35_000, open_pct=1.10, net_pct=0.70), now_ms=t0_ms + 35_000
        )
        assert r_coalesced["metrics"]["first_triggered_at_ms"] == t0_ms
        assert r_coalesced["metrics"]["wave_trigger_count"] == 1

        # 送达 PingDeck 后静默刷新：保持首报时间与计数
        await repo.record_delivery_outcome(r1["signal_id"], expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 36_000)
        r_silent = await repo.upsert_actionable(
            _mk_cand(now_ms=t0_ms + 45_000, open_pct=1.12, net_pct=0.72), now_ms=t0_ms + 45_000
        )
        assert r_silent["metrics"]["first_triggered_at_ms"] == t0_ms
        assert r_silent["metrics"]["wave_trigger_count"] == 1

        # 2) 已送达状态下显著扩容升级（+0.40%）：保留首报时间 t0，wave_trigger_count -> 2
        r_esc = await repo.upsert_actionable(
            _mk_cand(now_ms=t0_ms + 80_000, open_pct=1.55, net_pct=1.15), now_ms=t0_ms + 80_000
        )
        assert r_esc["created_at_ms"] == t0_ms
        assert r_esc["metrics"]["first_triggered_at_ms"] == t0_ms
        assert r_esc["metrics"]["wave_trigger_count"] == 2
        await repo.record_delivery_outcome(r1["signal_id"], expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 81_000)

        # 3) 失效撤旧后 5 分钟内重激活（模拟 CLOUSDT 20:00:40 撤旧 -> 20:05:54 重激活）：
        #    created_at_ms 必须刷新以保证 TTL 准确，但 first_triggered_at_ms 保持 t0 且计数 -> 3
        await repo.mark_pending_dismiss(r1["signal_id"], status="INVALIDATED", reason="价差已回落", now_ms=t0_ms + 100_000)
        await repo.record_delivery_outcome(r1["signal_id"], expected_state="pending_dismiss", ok=True, retryable=False, now_ms=t0_ms + 101_000)

        t_re = t0_ms + 5 * 60_000 + 37_000  # 20:05:54 UTC+8
        r_re = await repo.upsert_actionable(
            _mk_cand(now_ms=t_re, open_pct=0.92, net_pct=0.77), now_ms=t_re
        )
        assert r_re["created_at_ms"] == t_re
        assert r_re["expires_at_ms"] - r_re["created_at_ms"] == 180_000
        assert r_re["first_triggered_at_ms"] == t0_ms
        assert r_re["metrics"]["first_triggered_at_ms"] == t0_ms
        assert r_re["metrics"]["wave_trigger_count"] == 3

        # 4) 撤旧后静默超 30 分钟再重激活（模拟 21:49 尾盘第二波）：开启新波段
        await repo.mark_pending_dismiss(r1["signal_id"], status="INVALIDATED", reason="价差已回落", now_ms=t_re + 60_000)
        t_wave2 = t_re + 60_000 + 45 * 60_000
        r_wave2 = await repo.upsert_actionable(
            _mk_cand(now_ms=t_wave2, open_pct=0.88, net_pct=0.65), now_ms=t_wave2
        )
        assert r_wave2["first_triggered_at_ms"] == t_wave2
        assert r_wave2["metrics"]["first_triggered_at_ms"] == t_wave2
        assert r_wave2["metrics"]["wave_trigger_count"] == 1

        # 5) 用户主动静音（status='DISMISSED'）后即使 5 分钟内解除重激活，也开启新波段
        await repo.mark_pending_dismiss(r1["signal_id"], status="DISMISSED", reason="用户一键静音", now_ms=t_wave2 + 30_000)
        t_after_mute = t_wave2 + 5 * 60_000
        r_after_mute = await repo.upsert_actionable(
            _mk_cand(now_ms=t_after_mute, open_pct=0.90, net_pct=0.70), now_ms=t_after_mute
        )
        assert r_after_mute["first_triggered_at_ms"] == t_after_mute
        assert r_after_mute["metrics"]["wave_trigger_count"] == 1

        # 6) 未曾送达的 push_failed 经 reconcile_active_signals 覆写为 dismissed 后重激活，仍必须开启新波段
        await repo.record_delivery_outcome(r1["signal_id"], expected_state="pending_push", ok=False, retryable=False, now_ms=t_after_mute + 5_000)
        engine_rec = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=1),
        )
        # 模拟实盘 5s 巡检把 push_failed 的 ACTIVE 行标为 INVALIDATED/dismissed
        assert await engine_rec.reconcile_active_signals(
            [], now=datetime.fromtimestamp((t_after_mute + 10_000) / 1000.0, tz=UTC)
        ) == 1
        row_after_rec = await repo.get(r1["signal_id"])
        assert row_after_rec is not None and row_after_rec["delivery_state"] == "dismissed"
        t_after_fail = t_after_mute + 60_000
        r_after_fail = await repo.upsert_actionable(
            _mk_cand(now_ms=t_after_fail, open_pct=0.95, net_pct=0.72), now_ms=t_after_fail
        )
        assert r_after_fail["first_triggered_at_ms"] == t_after_fail
        assert r_after_fail["metrics"]["wave_trigger_count"] == 1

        # 7) 撤旧后即使 dismiss 重试推高了 updated_at_ms，也不得虚延 last_active_ms 突破 30 分钟窗口
        await repo.record_delivery_outcome(r1["signal_id"], expected_state="pending_push", ok=True, retryable=False, now_ms=t_after_fail + 1_000)
        await repo.mark_pending_dismiss(r1["signal_id"], status="INVALIDATED", reason="价差回落", now_ms=t_after_fail + 20_000)
        # 模拟 dismiss 重试推迟到了 expires_at_ms（+180s）之后的 +20m 才完成
        await repo.record_delivery_outcome(
            r1["signal_id"], expected_state="pending_dismiss", ok=True, retryable=False, now_ms=t_after_fail + 20 * 60_000
        )
        # 距离 expires_at_ms(+3m) 已经过去 35 分钟（> 30m），虽距 updated_at_ms(+20m) 仅 18 分钟，仍必须开启新波段
        t_late_re = t_after_fail + 38 * 60_000
        r_late = await repo.upsert_actionable(
            _mk_cand(now_ms=t_late_re, open_pct=0.98, net_pct=0.75), now_ms=t_late_re
        )
        assert r_late["first_triggered_at_ms"] == t_late_re
        assert r_late["metrics"]["wave_trigger_count"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_redteam_delivery_tracking_active_on_pingdeck_and_clock_skew() -> None:
    """红队 P1/P2 回归：未送达过期不虚标第2报、升级未发出被撤旧不漏发远端 dismiss、中间失败不跳号、时钟微回拨不断波。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(invalidation_confirm_ticks=1),
        )
        t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)

        # Case 1 [P1-1]: pending_push 从未送达即因巡检到期变为 dismissed -> 2m 后重激活不得沿用未送达时间或虚标第2报
        c_never = _mk_cand(sig_id="s-never", symbol="NEVERUSDT", now_ms=t0_ms, ttl_ms=10_000)
        await repo.upsert_actionable(c_never, now_ms=t0_ms)
        assert await engine.reconcile_active_signals([], now=t0 + timedelta(seconds=15)) == 1
        row_never_exp = await repo.get("s-never")
        assert row_never_exp is not None and row_never_exp["delivery_state"] == "dismissed"
        t_real_first = t0_ms + 120_000
        r_real_first = await repo.upsert_actionable(
            _mk_cand(sig_id="ignored", symbol="NEVERUSDT", now_ms=t_real_first), now_ms=t_real_first
        )
        assert r_real_first["first_triggered_at_ms"] == t_real_first
        assert r_real_first["metrics"]["wave_trigger_count"] == 1

        # Case 2 [P1-2]: v1 已送达 PingDeck -> 原地升级 v2 处于 pending_push -> v2 发出前被撤旧 -> 仍必须发 pending_dismiss 撤下 v1，且报数回正为 1
        c_live = _mk_cand(sig_id="s-live", symbol="LIVEUSDT", open_pct=0.80, net_pct=0.40, now_ms=t0_ms)
        await repo.upsert_actionable(c_live, now_ms=t0_ms)
        await repo.record_delivery_outcome("s-live", expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 500)
        r_v2 = await repo.upsert_actionable(
            _mk_cand(sig_id="s-live-v2", symbol="LIVEUSDT", open_pct=1.40, net_pct=0.95, now_ms=t0_ms + 35_000),
            now_ms=t0_ms + 35_000,
        )
        assert r_v2["delivery_state"] == "pending_push"
        assert r_v2["metrics"]["wave_trigger_count"] == 2
        # v2 尚未发出即被撤旧/静音
        await repo.mark_pending_dismiss("s-live", status="INVALIDATED", reason="价差已回落", now_ms=t0_ms + 40_000)
        row_dis = await repo.get("s-live")
        assert row_dis is not None
        assert row_dis["delivery_state"] == "pending_dismiss"
        assert row_dis["metrics"]["wave_trigger_count"] == 1
        # 撤旧送达后 _active_on_pingdeck 复位为 False
        await repo.record_delivery_outcome("s-live", expected_state="pending_dismiss", ok=True, retryable=False, now_ms=t0_ms + 41_000)

        # Case 3 [P1-1]: v1 已送达 -> 撤旧 -> v2 重激活但推送永久失败 + 巡检覆写 dismissed -> v3 重激活仍保 t0 且报数为 2（不跳号、不丢首报）
        t_v2_fail = t0_ms + 3 * 60_000
        await repo.upsert_actionable(
            _mk_cand(sig_id="x", symbol="LIVEUSDT", open_pct=1.0, net_pct=0.6, now_ms=t_v2_fail),
            now_ms=t_v2_fail,
        )
        await repo.record_delivery_outcome("s-live", expected_state="pending_push", ok=False, retryable=False, now_ms=t_v2_fail + 2_000)
        assert await engine.reconcile_active_signals([], now=datetime.fromtimestamp((t_v2_fail + 5_000) / 1000.0, tz=UTC)) >= 1
        row_v2_after = await repo.get("s-live")
        assert row_v2_after is not None and row_v2_after["status"] == "INVALIDATED" and row_v2_after["delivery_state"] == "dismissed"
        t_v3 = t0_ms + 5 * 60_000
        r_v3 = await repo.upsert_actionable(
            _mk_cand(sig_id="y", symbol="LIVEUSDT", open_pct=1.1, net_pct=0.7, now_ms=t_v3),
            now_ms=t_v3,
        )
        assert r_v3["first_triggered_at_ms"] == t0_ms
        assert r_v3["metrics"]["wave_trigger_count"] == 2
        await repo.record_delivery_outcome("s-live", expected_state="pending_push", ok=True, retryable=False, now_ms=t_v3 + 1_000)

        # Case 4 [P2]: 时钟微回拨（-3s）不断波；脏历史 created_at_ms（秒级 1700）不污染 first_triggered_at_ms
        await repo.mark_pending_dismiss("s-live", status="INVALIDATED", reason="瞬时撤旧", now_ms=t_v3 + 10_000)
        await repo.record_delivery_outcome("s-live", expected_state="pending_dismiss", ok=True, retryable=False, now_ms=t_v3 + 11_000)
        r_skew = await repo.upsert_actionable(
            _mk_cand(sig_id="z", symbol="LIVEUSDT", open_pct=1.1, net_pct=0.7, now_ms=t_v3 + 8_000),
            now_ms=t_v3 + 8_000,  # 比 last_active_ms 略早 2s（NTP/快照微回拨）
        )
        assert r_skew["first_triggered_at_ms"] == t0_ms
        assert r_skew["metrics"]["wave_trigger_count"] == 3

        # 构造一条旧表脏行（created_at_ms 为非法的秒级小正整数，无 first_triggered_at_ms）
        dirty_key = signal_key_for_route("SPREAD_REVERSION", "FF", "DIRTYTSUSDT", "bybit", "future", "binance", "future")
        await db.execute(
            """
            INSERT INTO semi_signals (
              signal_id, signal_key, strategy_type, symbol, pair_type, route_json, metrics_json,
              red_flags_json, score, status, delivery_state, source_version, expires_at_ms,
              dismiss_reason, retry_after_ms, retry_count, created_at_ms, updated_at_ms
            ) VALUES (?, ?, 'SPREAD_REVERSION', 'DIRTYTSUSDT', 'FF', '{}', '{}', '[]', 50.0,
                      'ACTIVE', 'active_pushed', 1, ?, '', 0, 0, 1700, 1700)
            """,
            ("s-dirty-ts", dirty_key, t0_ms + 180_000),
        )
        await db.commit()
        r_dirty = await repo.upsert_actionable(
            _mk_cand(sig_id="s-dirty-ts", symbol="DIRTYTSUSDT", now_ms=t0_ms), now_ms=t0_ms
        )
        assert r_dirty["first_triggered_at_ms"] == t0_ms
        assert r_dirty["metrics"]["first_triggered_at_ms"] == t0_ms
    finally:
        await db.close()


def test_pingdeck_payload_renders_first_triggered_for_active_dismiss_cross_day_and_dirty_data() -> None:
    """PingDeck 活跃卡、撤旧卡、跨日与脏数据场景下均正确展示或降级「首报时间」。"""
    t0 = datetime(2026, 12, 16, 12, 0, 17, tzinfo=UTC)  # 20:00:17 UTC+8
    t0_ms = int(t0.timestamp() * 1000)
    t_esc_ms = int(datetime(2026, 12, 16, 12, 8, 7, tzinfo=UTC).timestamp() * 1000)  # 20:08:07 UTC+8 (+7m50s -> 8m)

    base_sig: dict[str, Any] = {
        "signal_id": "clo-render",
        "signal_key": "semi:spread_reversion:CLOUSDT:FF:bybit:future:main:binance:future:main",
        "strategy_type": "SPREAD_REVERSION",
        "symbol": "CLOUSDT",
        "pair_type": "FF",
        "route": {
            "buy_exchange": "bybit",
            "buy_market_type": "future",
            "sell_exchange": "binance",
            "sell_market_type": "future",
        },
        "metrics": {
            "executable_open_pct": 0.39,
            "conservative_net_edge_pct": 0.24,
            "max_positive_edge_usdt": 519.0,
            "first_triggered_at_ms": t0_ms,
            "wave_trigger_count": 1,
        },
        "red_flags": [],
        "score": 68.0,
        "source_version": 1,
        "expires_at_ms": t0_ms + 180_000,
        "created_at_ms": t0_ms,
    }

    # 1) 首次推送：简洁展示 HH:MM:SS
    p1 = render_semi_signal_pingdeck_payload(base_sig, is_dismiss=False, now_ms=t0_ms)
    assert "首报 20:00:17" in p1["body"]
    assert "(第" not in p1["body"]
    f1 = _field_by_label(p1, "首报时间")
    assert f1 is not None and f1["value"] == "20:00:17"
    assert p1["metadata"]["first_triggered_at_ms"] == t0_ms
    assert p1["metadata"]["wave_trigger_count"] == 1

    # 2) 同波段第 3 报（20:08:07）：body 带第3报，卡片字段带持续时长与报数
    sig_esc = {
        **base_sig,
        "source_version": 6,
        "created_at_ms": t_esc_ms,
        "expires_at_ms": t_esc_ms + 180_000,
        "metrics": {
            **base_sig["metrics"],
            "executable_open_pct": 0.83,
            "conservative_net_edge_pct": 0.68,
            "max_positive_edge_usdt": 1751.0,
            "first_triggered_at_ms": t0_ms,
            "wave_trigger_count": 3,
        },
    }
    p_esc = render_semi_signal_pingdeck_payload(sig_esc, is_dismiss=False, now_ms=t_esc_ms)
    assert "首报 20:00:17(第3报)" in p_esc["body"]
    f_esc = _field_by_label(p_esc, "首报时间")
    assert f_esc is not None and f_esc["value"] == "20:00:17（持续8m · 第3报）"
    assert p_esc["metadata"]["first_triggered_at_ms"] == t0_ms
    assert p_esc["metadata"]["wave_trigger_count"] == 3

    # 3) 撤旧卡片同样保留首报时间，防止事后回看丢失早期发现时间
    sig_dis = {**sig_esc, "dismiss_reason": "价差已回落（当前 0.12% < 失效线 0.50%，连续 3 拍）"}
    p_dis = render_semi_signal_pingdeck_payload(sig_dis, is_dismiss=True, now_ms=t_esc_ms + 120_000)
    assert p_dis["dismiss"] is True
    assert "首报 20:00:17" in p_dis["body"]
    f_dis = _field_by_label(p_dis, "首报时间")
    assert f_dis is not None and f_dis["value"] == "20:00:17（持续10m · 第3报）"
    assert p_dis["metadata"]["first_triggered_at_ms"] == t0_ms
    assert p_dis["metadata"]["wave_trigger_count"] == 3

    # 4) 跨北京时间零点：自动附带 MM-DD 日期前缀
    t_pre_mid = int(datetime(2026, 12, 16, 15, 55, 10, tzinfo=UTC).timestamp() * 1000)  # 12-16 23:55:10 UTC+8
    t_post_mid = int(datetime(2026, 12, 16, 16, 5, 10, tzinfo=UTC).timestamp() * 1000)  # 12-17 00:05:10 UTC+8
    sig_cross = {
        **base_sig,
        "created_at_ms": t_post_mid,
        "expires_at_ms": t_post_mid + 180_000,
        "metrics": {**base_sig["metrics"], "first_triggered_at_ms": t_pre_mid, "wave_trigger_count": 2},
    }
    p_cross = render_semi_signal_pingdeck_payload(sig_cross, is_dismiss=False, now_ms=t_post_mid)
    assert "首报 12-16 23:55:10(第2报)" in p_cross["body"]
    f_cross = _field_by_label(p_cross, "首报时间")
    assert f_cross is not None and f_cross["value"] == "12-16 23:55:10（持续10m · 第2报）"

    # 5) 历史旧行缺少 first_triggered_at_ms 时回退 created_at_ms；脏值绝不抛错
    sig_legacy = {
        **base_sig,
        "metrics": {"executable_open_pct": 0.80, "conservative_net_edge_pct": 0.60},
    }
    p_leg = render_semi_signal_pingdeck_payload(sig_legacy, is_dismiss=False, now_ms=t0_ms + 60_000)
    assert "首报 20:00:17" in p_leg["body"]

    sig_dirty = {
        **base_sig,
        "created_at_ms": -1,
        "metrics": {
            "executable_open_pct": 0.80,
            "first_triggered_at_ms": "not-a-timestamp",
            "wave_trigger_count": True,
        },
    }
    p_dirty = render_semi_signal_pingdeck_payload(sig_dirty, is_dismiss=False, now_ms=t0_ms)
    assert _field_by_label(p_dirty, "首报时间") is None
    assert "首报 " not in p_dirty["body"]


@pytest.mark.asyncio
async def test_route_switch_anti_pingpong_absent_confirm_and_min_hold() -> None:
    """复现 PNUTUSDT 6s 乒乓互切：原活跃路线单拍缺席或未满最短驻留期 60s 时绝不切走，连续缺席 3 拍且满 60s 后平稳切换。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(
                route_switch_score_margin=5.0,
                route_switch_min_hold_seconds=60.0,
                route_switch_absent_confirm_ticks=3,
            ),
        )
        t0 = datetime(2026, 12, 16, 14, 53, 27, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)

        def _mk_route_cand(sig_id: str, sell_ex: str, score: float, ts_ms: int) -> SemiAutoSignalCandidate:
            return SemiAutoSignalCandidate(
                signal_id=sig_id,
                signal_key=signal_key_for_route("SPREAD_REVERSION", "SF", "PNUTUSDT", "okx", "spot", sell_ex, "future"),
                strategy_type="SPREAD_REVERSION",
                tier="ACTIONABLE",
                symbol="PNUTUSDT",
                pair_type="SF",
                route={
                    "symbol": "PNUTUSDT",
                    "pair_type": "SF",
                    "buy_exchange": "okx",
                    "buy_market_type": "spot",
                    "sell_exchange": sell_ex,
                    "sell_market_type": "future",
                },
                metrics={"open_spread_pct": 5.5, "conservative_net_edge_pct": 4.8},
                red_flags=(),
                score=score,
                expires_at_ms=ts_ms + 180_000,
                created_at_ms=ts_ms,
            )

        # 初始路线 okx->hyperliquid (78 分) 胜出并送达
        hl_init = _mk_route_cand("hl-1", "hyperliquid", 78.0, t0_ms)
        await repo.upsert_actionable(hl_init, now_ms=t0_ms)
        await repo.record_delivery_outcome("hl-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms)

        async def _active_map(ts_ms: int) -> dict[tuple[str, str], list[dict[str, Any]]]:
            out: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for s in await repo.list_recent(active_only=True, limit=200, now_ms=ts_ms):
                out.setdefault((str(s["symbol"]).upper(), str(s["strategy_type"])), []).append(s)
            return out

        # 6s 后：okx->hl 单拍掉队，仅 okx->bybit (65 分) 候选 -> 必须按住不切！
        bybit_c = _mk_route_cand("bb-1", "bybit", 65.0, t0_ms + 6_000)
        w1 = await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [bybit_c], await _active_map(t0_ms + 6_000), now_ms=t0_ms + 6_000
        )
        assert w1 == []
        assert (await repo.get("hl-1"))["status"] == "ACTIVE"  # type: ignore[index]

        # 15s 后：两路都在，bybit 仅高出 10 分（88 vs 78，< 驻留期内压倒性门槛 15 分），仍保留原路线防抖
        hl_15 = _mk_route_cand("hl-15", "hyperliquid", 78.0, t0_ms + 15_000)
        bb_mid = _mk_route_cand("bb-mid", "bybit", 88.0, t0_ms + 15_000)
        w2 = await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [hl_15, bb_mid], await _active_map(t0_ms + 15_000), now_ms=t0_ms + 15_000
        )
        assert len(w2) == 1 and w2[0].route["sell_exchange"] == "hyperliquid"
        assert (await repo.get("hl-1"))["status"] == "ACTIVE"  # type: ignore[index]

        # 满 65s 后：okx->hl 连续缺席 1 拍、2 拍仍不切，第 3 拍缺席才平滑切换至 okx->bybit
        for idx, offset_s in enumerate((65, 70, 75), start=1):
            ts_i = t0_ms + offset_s * 1000
            bb_i = _mk_route_cand(f"bb-{offset_s}", "bybit", 72.0, ts_i)
            w_i = await engine._dedupe_and_persist_group_winners(
                "SPREAD_REVERSION", [bb_i], await _active_map(ts_i), now_ms=ts_i
            )
            if idx < 3:
                assert w_i == []
                assert (await repo.get("hl-1"))["status"] == "ACTIVE"  # type: ignore[index]
            else:
                assert len(w_i) == 1 and w_i[0].route["sell_exchange"] == "bybit"
                assert (await repo.get("hl-1"))["status"] == "INVALIDATED"  # type: ignore[index]
                assert ("PNUTUSDT", "SPREAD_REVERSION") not in engine._route_absent_streaks
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_group_repush_cooldown_delisting_longer_cooldown_and_breakout_override() -> None:
    """撤旧/到期后同币进入重推冷却（常规 5m / 下架币 30m），跨路线接力同样受控，显著扩容破冷却，手动解除静音与未送达不受冷却。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(
                repush_cooldown_seconds=300.0,
                delisting_repush_cooldown_seconds=1_800.0,
                repush_breakout_edge_delta_pct=0.50,
                delisting_repush_breakout_edge_delta_pct=2.00,
            ),
        )
        t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)

        # 1) 常规币 CLOUSDT：送达后失效，2m 后常规反弹进冷却被压入 suppressed(WATCH)；扩容 +0.55% 可破冷却；满 5m 后正常放行
        clo1 = _mk_cand(sig_id="clo-cd-1", symbol="CLOUSDT", open_pct=0.70, net_pct=0.30, now_ms=t0_ms)
        await repo.upsert_actionable(clo1, now_ms=t0_ms)
        await repo.record_delivery_outcome("clo-cd-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 500)
        await repo.mark_pending_dismiss("clo-cd-1", status="INVALIDATED", reason="价差已回落", now_ms=t0_ms + 30_000)
        await repo.record_delivery_outcome("clo-cd-1", expected_state="pending_dismiss", ok=True, retryable=False, now_ms=t0_ms + 31_000)

        suppressed: list[SemiAutoSignalCandidate] = []
        # 2m 后同币甚至换路线（gate->binance）常规反弹（net 0.45%，仅 +0.15% < +0.50%）：必须被同币冷却压入 WATCH
        clo_other_route = SemiAutoSignalCandidate(
            signal_id="clo-cd-2",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "CLOUSDT", "gate", "future", "binance", "future"),
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="CLOUSDT",
            pair_type="FF",
            route={"symbol": "CLOUSDT", "pair_type": "FF", "buy_exchange": "gate", "buy_market_type": "future", "sell_exchange": "binance", "sell_market_type": "future"},
            metrics={"open_spread_pct": 0.75, "conservative_net_edge_pct": 0.45},
            red_flags=(),
            score=75.0,
            expires_at_ms=t0_ms + 150_000 + 180_000,
            created_at_ms=t0_ms + 150_000,
        )
        w_cool = await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [clo_other_route], {}, now_ms=t0_ms + 150_000, suppressed_out=suppressed
        )
        assert w_cool == []
        assert len(suppressed) == 1 and suppressed[0].tier == "WATCH"

        # 2m30s 后净边际暴涨到 0.85%（+0.55% >= +0.50%）：允许破冷却重推
        clo_break = _mk_cand(sig_id="clo-cd-3", symbol="CLOUSDT", open_pct=1.10, net_pct=0.85, now_ms=t0_ms + 180_000)
        w_break = await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [clo_break], {}, now_ms=t0_ms + 180_000
        )
        assert len(w_break) == 1

        # 2) 下架币 PNUTUSDT：送达后到期，10m 后 +0.82% 抖动（5.33 -> 6.15）仍在 30m 冷却且未达 +2.0% 破冷却门槛 -> 压降 WATCH；31m 后放行
        delist_flag = {"code": "DELISTING_ANNOUNCED", "severity": "warning", "title": "下架币：Bybit"}
        pnut1 = SemiAutoSignalCandidate(
            **{
                **_mk_cand(sig_id="pnut-1", symbol="PNUTUSDT", open_pct=5.55, net_pct=5.33, now_ms=t0_ms).__dict__,
                "red_flags": (delist_flag,),
            }
        )
        await repo.upsert_actionable(pnut1, now_ms=t0_ms)
        await repo.record_delivery_outcome("pnut-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 500)
        await repo.mark_pending_dismiss("pnut-1", status="EXPIRED", reason="已超过有效时间窗口", now_ms=t0_ms + 180_000)

        t_10m = t0_ms + 180_000 + 600_000
        pnut_noise = SemiAutoSignalCandidate(
            **{
                **_mk_cand(sig_id="pnut-2", symbol="PNUTUSDT", open_pct=6.35, net_pct=6.15, now_ms=t_10m).__dict__,
                "red_flags": (delist_flag,),
            }
        )
        sup_delist: list[SemiAutoSignalCandidate] = []
        assert await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [pnut_noise], {}, now_ms=t_10m, suppressed_out=sup_delist
        ) == []
        assert len(sup_delist) == 1 and sup_delist[0].tier == "WATCH"

        # 满 31 分钟后正常放行
        t_31m = t0_ms + 180_000 + 31 * 60_000
        pnut_after = SemiAutoSignalCandidate(
            **{
                **_mk_cand(sig_id="pnut-3", symbol="PNUTUSDT", open_pct=6.10, net_pct=5.80, now_ms=t_31m).__dict__,
                "red_flags": (delist_flag,),
            }
        )
        w_pnut = await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [pnut_after], {}, now_ms=t_31m
        )
        assert len(w_pnut) == 1

        # 3) 用户主动静音（DISMISSED）后手动解除，或先前未送达（push_failed），均不施加冷却
        await repo.record_delivery_outcome("pnut-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t_31m + 500)
        await repo.mark_pending_dismiss("pnut-1", status="DISMISSED", reason="用户一键静音", now_ms=t_31m + 10_000)
        t_unmute = t_31m + 30_000
        pnut_unmute = SemiAutoSignalCandidate(
            **{
                **_mk_cand(sig_id="pnut-4", symbol="PNUTUSDT", open_pct=5.90, net_pct=5.60, now_ms=t_unmute).__dict__,
                "red_flags": (delist_flag,),
            }
        )
        w_unmute = await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [pnut_unmute], {}, now_ms=t_unmute
        )
        assert len(w_unmute) == 1
    finally:
        await db.close()


def test_track_breakout_grace_window_prevents_single_tick_reset_and_resets_after_quiet_gap() -> None:
    """60s 宽容窗口内单拍闪断/短踩 p90 不清零突破起点，使持续脱锚真实累计 >900s；静默超 60s 正常复位。"""
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(""),
        thresholds=SemiSignalThresholds(breakout_reset_grace_seconds=60.0),
    )
    rk = "SF:PNUTUSDT:okx:spot:bybit:future"
    t0 = 1_797_400_000

    assert engine._track_breakout(rk, True, t0) == 0.0
    for step in range(30, 330, 30):
        dur = engine._track_breakout(rk, True, t0 + step)
    assert dur == 300.0
    # 单拍闪断（距上次确认仅 10s <= 60s）：不得清零起点
    assert engine._track_breakout(rk, False, t0 + 310) == 0.0
    assert engine._track_breakout(rk, True, t0 + 320) == 320.0
    # 持续推进至 920s（超过 persistent_depeg_seconds=900s）
    for step in range(360, 960, 40):
        dur = engine._track_breakout(rk, True, t0 + step)
    assert dur == 920.0

    # 静默超过 60s（+65s 仍为 False，再恢复 True）：起点必须重置为 0.0
    assert engine._track_breakout(rk, False, t0 + 920 + 65) == 0.0
    assert rk not in engine._breakout_state
    assert engine._track_breakout(rk, True, t0 + 920 + 70) == 0.0



@pytest.mark.asyncio
async def test_redteam_round2_cycle_delivered_cooldown_isolation_and_dismiss_override() -> None:
    """二轮红队 P1-1 / P2-1 / P2-2 回归：波段内 push_failed 不误触冷却也不虚抬破冷却门槛；多路线未送达静音不被旧路线反向锁冷却；缺席抑制入 WATCH 与 LRU 刷新。"""
    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(""),
            repo=repo,
            thresholds=SemiSignalThresholds(
                invalidation_confirm_ticks=1,
                repush_cooldown_seconds=300.0,
                repush_breakout_edge_delta_pct=0.50,
                route_switch_min_hold_seconds=60.0,
                route_switch_absent_confirm_ticks=3,
            ),
        )
        t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
        t0_ms = int(t0.timestamp() * 1000)

        # 1) [P1-1] v1 (net=0.30) 送达并于 +30s 撤旧 -> 满 5m 后（仍在 30m 波段内）重激活 v2 (net=1.20) 但 push_failed + 巡检覆写 dismissed
        #    随后立即重试 v3 (net=0.40)：绝不能因 v2 未送达而误施加新 5m 冷却，也不能用 v2 的 1.20 虚抬破冷却门槛！
        c1 = _mk_cand(sig_id="iso-1", symbol="ISOUSDT", open_pct=0.70, net_pct=0.30, now_ms=t0_ms)
        await repo.upsert_actionable(c1, now_ms=t0_ms)
        await repo.record_delivery_outcome("iso-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 500)
        await repo.mark_pending_dismiss("iso-1", status="INVALIDATED", reason="价差已回落", now_ms=t0_ms + 30_000)
        # 模拟 dismiss 重试推迟 120s 才落完，不得把冷却起点从 +30s 后移到 +150s
        await repo.record_delivery_outcome("iso-1", expected_state="pending_dismiss", ok=True, retryable=False, now_ms=t0_ms + 150_000)

        # +340s（距真实撤旧 +30s 已 310s > 300s，但距重试完成 +150s 仅 190s）：必须已出冷却放行 v2
        t_v2 = t0_ms + 340_000
        c2 = _mk_cand(sig_id="iso-2", symbol="ISOUSDT", open_pct=1.60, net_pct=1.20, now_ms=t_v2)
        w2 = await engine._dedupe_and_persist_group_winners("SPREAD_REVERSION", [c2], {}, now_ms=t_v2)
        assert len(w2) == 1
        # v2 推送永久失败并被巡检覆写为 INVALIDATED/dismissed
        await repo.record_delivery_outcome("iso-1", expected_state="pending_push", ok=False, retryable=False, now_ms=t_v2 + 1_000)
        assert await engine.reconcile_active_signals([], now=datetime.fromtimestamp((t_v2 + 5_000) / 1000.0, tz=UTC)) == 1
        # 10s 后 v3（net=0.40）来袭：v2 从未送达，冷却锚点仍停留在 +30s（早已过 5m），必须直接放行
        t_v3 = t_v2 + 15_000
        c3 = _mk_cand(sig_id="iso-3", symbol="ISOUSDT", open_pct=0.80, net_pct=0.40, now_ms=t_v3)
        w3 = await engine._dedupe_and_persist_group_winners("SPREAD_REVERSION", [c3], {}, now_ms=t_v3)
        assert len(w3) == 1

        # 2) [P2-1] 路线 A 送达并 INVALIDATED -> 路线 B 尚在 pending_push 时用户静音（DISMISSED）后手动解除 -> 不得被路线 A 反向锁冷却
        a_cand = _mk_cand(sig_id="ra-1", symbol="MULTIUSDT", open_pct=0.90, net_pct=0.50, now_ms=t0_ms)
        await repo.upsert_actionable(a_cand, now_ms=t0_ms)
        await repo.record_delivery_outcome("ra-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 500)
        await repo.mark_pending_dismiss("ra-1", status="INVALIDATED", reason="价差已回落", now_ms=t0_ms + 20_000)
        await repo.record_delivery_outcome("ra-1", expected_state="pending_dismiss", ok=True, retryable=False, now_ms=t0_ms + 21_000)

        b_cand = SemiAutoSignalCandidate(
            signal_id="rb-1",
            signal_key=signal_key_for_route("SPREAD_REVERSION", "FF", "MULTIUSDT", "gate", "future", "binance", "future"),
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="MULTIUSDT",
            pair_type="FF",
            route={"symbol": "MULTIUSDT", "pair_type": "FF", "buy_exchange": "gate", "buy_market_type": "future", "sell_exchange": "binance", "sell_market_type": "future"},
            metrics={"open_spread_pct": 1.0, "conservative_net_edge_pct": 0.6},
            red_flags=(),
            score=80.0,
            expires_at_ms=t0_ms + 200_000,
            created_at_ms=t0_ms + 25_000,
        )
        await repo.upsert_actionable(b_cand, now_ms=t0_ms + 25_000)
        # 路线 B 未送达即被用户静音
        await repo.mark_pending_dismiss("rb-1", status="DISMISSED", reason="用户一键静音", now_ms=t0_ms + 26_000)
        # 30s 后解除静音再触发：必须放行
        w_multi = await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [b_cand], {}, now_ms=t0_ms + 56_000
        )
        assert len(w_multi) == 1

        # 3) [P2-2] 活跃路线缺席被防抖抑制时，挑战者进入 suppressed_out(WATCH) 保持可见；且 _track_breakout 重置键移到队尾
        sup_absent: list[SemiAutoSignalCandidate] = []
        active_multi = {("MULTIUSDT", "SPREAD_REVERSION"): [await repo.get("rb-1")]}  # type: ignore[list-item]
        w_hold = await engine._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION", [a_cand], active_multi, now_ms=t0_ms + 60_000, suppressed_out=sup_absent
        )
        assert w_hold == []
        assert len(sup_absent) == 1 and sup_absent[0].tier == "WATCH"

        # _track_breakout 重置已有路由键后必须位于 OrderedDict 队尾
        engine._track_breakout("R1", True, 1_000)
        engine._track_breakout("R2", True, 1_010)
        engine._track_breakout("R1", True, 1_200)  # 超 60s 静默重置 R1
        assert list(engine._breakout_state.keys())[-1] == "R1"
    finally:
        await db.close()


def test_pingdeck_wave_isolated_message_key_and_neutral_dismiss() -> None:
    """#T004 回归：同一波活跃/升级/撤旧共用 :w{first_ms}，跨波新触发换新 message_key，且撤旧帧不带 status=failed。"""
    t0_ms = int(datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC).timestamp() * 1000)
    t1_ms = t0_ms + 3_600_000
    base = {
        "signal_id": "sig-w1",
        "signal_key": "semi:spread_reversion:INITUSDT:FF:gate:future:main:bybit:future:main",
        "strategy_type": "SPREAD_REVERSION",
        "symbol": "INITUSDT",
        "pair_type": "FF",
        "route": {
            "symbol": "INITUSDT",
            "pair_type": "FF",
            "buy_exchange": "gate",
            "buy_market_type": "future",
            "sell_exchange": "bybit",
            "sell_market_type": "future",
        },
        "metrics": {
            "executable_open_pct": 1.2,
            "conservative_net_edge_pct": 0.8,
            "first_triggered_at_ms": t0_ms,
            "wave_trigger_count": 1,
        },
        "red_flags": [],
        "score": 70.0,
        "source_version": 1,
        "expires_at_ms": t0_ms + 180_000,
        "created_at_ms": t0_ms,
    }
    p_w1 = render_semi_signal_pingdeck_payload(base, is_dismiss=False, now_ms=t0_ms)
    p_w1_esc = render_semi_signal_pingdeck_payload(
        {**base, "source_version": 2, "metrics": {**base["metrics"], "wave_trigger_count": 2}},
        is_dismiss=False,
        now_ms=t0_ms + 60_000,
    )
    p_w1_dis = render_semi_signal_pingdeck_payload(
        {**base, "source_version": 3, "dismiss_reason": "价差已回落"},
        is_dismiss=True,
        now_ms=t0_ms + 120_000,
    )
    p_w2 = render_semi_signal_pingdeck_payload(
        {
            **base,
            "source_version": 4,
            "created_at_ms": t1_ms,
            "expires_at_ms": t1_ms + 180_000,
            "metrics": {**base["metrics"], "first_triggered_at_ms": t1_ms, "wave_trigger_count": 1},
        },
        is_dismiss=False,
        now_ms=t1_ms,
    )
    expected_w1 = f"{base['signal_key']}:w{t0_ms}"
    expected_w2 = f"{base['signal_key']}:w{t1_ms}"
    assert p_w1["message_key"] == expected_w1
    assert p_w1_esc["message_key"] == expected_w1
    assert p_w1_dis["message_key"] == expected_w1
    assert "status" not in p_w1_dis["card"]
    assert p_w2["message_key"] == expected_w2
    assert p_w2["message_key"] != p_w1["message_key"]


@pytest.mark.asyncio
async def test_orphan_wave_dismiss_emitted_when_new_wave_overwrites_active_signal() -> None:
    """#T004 红队回归：旧波次仍在 PingDeck 展出时被新波次覆写，必须先补发旧波次 :w{old} 的 dismiss 且新波次 _active_on_pingdeck=False。"""
    from app.services.semi_signal_engine import SemiSignalDispatcher

    db = await connect_database(":memory:")
    await initialize_schema(db)
    try:
        repo = SemiSignalRepository(db)
        t0_ms = int(datetime(2026, 12, 23, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)
        sig_key = "semi:spread_reversion:INITUSDT:FF:gate:future:main:bybit:future:main"
        c1 = SemiAutoSignalCandidate(
            signal_id="sig-1",
            signal_key=sig_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route={"symbol": "INITUSDT", "pair_type": "FF", "buy_exchange": "gate", "buy_market_type": "future", "sell_exchange": "bybit", "sell_market_type": "future"},
            metrics={"executable_open_pct": 1.2, "conservative_net_edge_pct": 0.8},
            red_flags=(),
            score=75.0,
            expires_at_ms=t0_ms + 180_000,
            created_at_ms=t0_ms,
        )
        await repo.upsert_actionable(c1, now_ms=t0_ms)
        await repo.record_delivery_outcome("sig-1", expected_state="pending_push", ok=True, retryable=False, now_ms=t0_ms + 1_000)
        # 模拟超过 30m 连续窗口且未经 mark_pending_dismiss 的新波次触发
        t1_ms = t0_ms + 3_600_000
        c2 = SemiAutoSignalCandidate(
            signal_id="sig-2",
            signal_key=sig_key,
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="INITUSDT",
            pair_type="FF",
            route=c1.route,
            metrics={"executable_open_pct": 1.5, "conservative_net_edge_pct": 1.0},
            red_flags=(),
            score=80.0,
            expires_at_ms=t1_ms + 180_000,
            created_at_ms=t1_ms,
        )
        await repo.upsert_actionable(c2, now_ms=t1_ms)
        sent: list[dict] = []

        dispatcher = SemiSignalDispatcher(repo, base_url="http://pd.local", hook_token="tok")

        async def fake_post(payload: dict):
            sent.append(payload)
            return True, False, "HTTP 200"

        dispatcher._post_hook = fake_post  # type: ignore[method-assign]
        stats = await dispatcher.flush_pending(now_ms=t1_ms + 1_000)
        assert stats["dismissed"] == 1 and stats["pushed"] == 1
        assert sent[0]["dismiss"] is True and sent[0]["message_key"] == f"{sig_key}:w{t0_ms}"
        assert "status" not in sent[0]["card"]
        assert sent[1].get("dismiss") is not True and sent[1]["message_key"] == f"{sig_key}:w{t1_ms}"
        assert await repo.list_pending_orphan_dismisses(now_ms=t1_ms + 2_000) == []
    finally:
        await db.close()

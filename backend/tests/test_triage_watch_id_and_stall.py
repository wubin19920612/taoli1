"""回归测试：WATCH 稳定 signal_id、内存优先/路线回退解析、研判并发槽取消与前后置 DB 超时护栏。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.api.routes_triage import resolve_dossier_spec
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity
from app.models.settings import RiskSettings
from app.services.event_intel_context import EventIntelContextReader
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiSignalEngine,
    SemiSignalThresholds,
    watch_signal_id,
)
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService


def _make_watch_opp_and_markets(now: datetime) -> tuple[Opportunity, list[MarketSnapshot]]:
    buy_m = MarketSnapshot(
        exchange="bybit",
        symbol="INITUSDT",
        base="INIT",
        quote="USDT",
        raw_symbol="INITUSDT",
        market_type=MarketType.SPOT,
        bid=0.999,
        ask=1.00,
        bid_size=50_000.0,
        ask_size=50_000.0,
        volume_24h_usdt=1_500_000.0,
        timestamp=now,
        asset_id="asset:INITUSDT",
        identity_status="verified",
        unit_status="verified",
        identity_checked=True,
        binding_valid_until=now + timedelta(hours=24),
    )
    sell_m = MarketSnapshot(
        exchange="okx",
        symbol="INITUSDT",
        base="INIT",
        quote="USDT",
        raw_symbol="INIT-USDT-SWAP",
        market_type=MarketType.FUTURE,
        bid=1.08,
        ask=1.081,
        bid_size=50_000.0,
        ask_size=50_000.0,
        volume_24h_usdt=1_600_000.0,
        timestamp=now,
        asset_id="asset:INITUSDT",
        identity_status="verified",
        unit_status="verified",
        identity_checked=True,
        binding_valid_until=now + timedelta(hours=24),
    )
    opp = build_directional_opportunity(
        buy_m,
        sell_m,
        mode="SF",
        buy_fee_pct=0.05,
        sell_fee_pct=0.05,
        safety_slippage_pct=0.05,
        validate_identity=False,
    )
    assert opp is not None
    return opp, [buy_m, sell_m]


@pytest.mark.asyncio
async def test_watch_signal_id_stable_across_scans_and_recent_cache_lookup() -> None:
    now = datetime.now(UTC)
    baseline = RollingSpreadBaseline()
    intel = EventIntelContextReader(None)
    # 模拟超过单轮深度检查配额（或薄盘口）落入内存 WATCH 队列
    thresholds = SemiSignalThresholds(max_depth_checks_per_round=0)
    engine = SemiSignalEngine(
        baseline=baseline,
        event_intel=intel,
        orderbook_validator=SimpleNamespace(),  # type: ignore[arg-type]
        thresholds=thresholds,
    )
    opp, markets = _make_watch_opp_and_markets(now)
    risk = RiskSettings()

    await engine.evaluate_spread_opportunities([opp], markets, risk, now=now)
    assert len(engine.watch_queue) == 1
    first_id = engine.watch_queue[0]["signal_id"]
    assert first_id.startswith("w_")
    assert first_id == watch_signal_id(
        engine.watch_queue[0]["signal_key"],
        buy_raw_symbol="INITUSDT",
        sell_raw_symbol="INIT-USDT-SWAP",
    )

    # 下一轮扫描后，相同 WATCH 路线的 signal_id 必须保持完全稳定，不再随机轮换
    await engine.evaluate_spread_opportunities([opp], markets, risk, now=now + timedelta(seconds=6))
    assert len(engine.watch_queue) == 1
    assert engine.watch_queue[0]["signal_id"] == first_id

    # 即使该观察项随后短时跌出当前队列，近期有界内存缓存仍可在 TTL 内解析该 signal_id
    await engine.evaluate_spread_opportunities([], markets, risk, now=now + timedelta(seconds=12))
    assert engine.watch_queue == []
    cached = engine.get_watch_signal(first_id)
    assert cached is not None
    assert cached["symbol"] == "INITUSDT"
    assert cached["route"]["buy_exchange"] == "bybit"
    assert cached["route"]["sell_exchange"] == "okx"


@pytest.mark.asyncio
async def test_resolve_dossier_spec_prefers_memory_watch_and_falls_back_to_route_params() -> None:
    now = datetime.now(UTC)
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
        orderbook_validator=SimpleNamespace(),  # type: ignore[arg-type]
        thresholds=SemiSignalThresholds(max_depth_checks_per_round=0),
    )
    opp, markets = _make_watch_opp_and_markets(now)
    await engine.evaluate_spread_opportunities([opp], markets, RiskSettings(), now=now)
    watch_id = engine.watch_queue[0]["signal_id"]

    # 1) WATCH 命中内存：绝不应触碰 repo.get（免受 SQLite 锁阻塞）
    repo_should_not_run = SimpleNamespace(get=AsyncMock(side_effect=AssertionError("repo.get should not be called")))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=repo_should_not_run)))
    spec = await resolve_dossier_spec(req, signal_id=watch_id)  # type: ignore[arg-type]
    assert spec.symbol == "INITUSDT"
    assert spec.buy_exchange == "bybit"
    assert spec.sell_exchange == "okx"
    assert spec.signal_id == watch_id
    assert repo_should_not_run.get.await_count == 0

    # 2) signal_id 不存在但请求透传了完整路线参数：平滑降级为纯路线研判（不误报 404）
    repo_miss = SimpleNamespace(get=AsyncMock(return_value=None))
    req_miss = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=repo_miss)))
    fallback_spec = await resolve_dossier_spec(
        req_miss,  # type: ignore[arg-type]
        signal_id="dead-random-id",
        symbol="INITUSDT",
        pair_type="SF",
        buy_exchange="bybit",
        buy_market_type="spot",
        sell_exchange="okx",
        sell_market_type="future",
        buy_raw_symbol="INITUSDT",
        sell_raw_symbol="INIT-USDT-SWAP",
        strategy_type="SPREAD_REVERSION",
    )
    assert fallback_spec.signal_id is None
    assert fallback_spec.symbol == "INITUSDT"
    assert fallback_spec.buy_exchange == "bybit"
    assert fallback_spec.buy_market_type == MarketType.SPOT
    assert fallback_spec.sell_exchange == "okx"

    # 3) signal_id 不存在且没有路线参数：保持原有 404 语义
    with pytest.raises(HTTPException) as exc_info:
        await resolve_dossier_spec(req_miss, signal_id="dead-random-id")  # type: ignore[arg-type]
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "未找到对应的半自动信号"

    # 4) repo.get 遭遇 SQLite 慢锁超时且带有路线参数：短超时降级不死等 5s
    async def _slow_get(_sid: str):
        await asyncio.sleep(5.0)
        return None

    req_slow = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=SimpleNamespace(get=_slow_get)))
    )
    t0 = asyncio.get_running_loop().time()
    slow_fallback = await resolve_dossier_spec(
        req_slow,  # type: ignore[arg-type]
        signal_id="slow-active-id",
        symbol="SOLUSDT",
        buy_exchange="binance",
        sell_exchange="okx",
    )
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 2.2
    assert slow_fallback.symbol == "SOLUSDT"
    assert slow_fallback.signal_id is None


@pytest.mark.asyncio
async def test_dossier_single_flight_cancels_on_last_waiter_and_preserves_shared_waiter() -> None:
    svc = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
        max_concurrency=1,
        cache_ttl_seconds=0.0,
    )
    entered_a = asyncio.Event()
    cancelled_a = asyncio.Event()
    release_shared = asyncio.Event()
    call_count = 0

    async def _fake_assemble(_app_state, spec: DossierRouteSpec, **_kwargs):
        nonlocal call_count
        call_count += 1
        if spec.symbol == "AAAUSDT":
            entered_a.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                cancelled_a.set()
                raise
        if spec.symbol == "SHARUSDT":
            entered_a.set()
            await release_shared.wait()
        return SimpleNamespace(symbol=spec.symbol)

    svc._assemble_evidence = _fake_assemble  # type: ignore[method-assign]
    svc._project_dossier = lambda ev, *, spec, target_rr: {"route": {"symbol": ev.symbol}}  # type: ignore[method-assign]
    app_state = SimpleNamespace()

    # Subcase A: 唯一调用方取消（切卡）应立即取消后端任务并释放 Semaphore(1)，后续切卡无需苦等
    spec_a = DossierRouteSpec(
        symbol="AAAUSDT", pair_type="FF", buy_exchange="binance", buy_market_type=MarketType.FUTURE,
        sell_exchange="okx", sell_market_type=MarketType.FUTURE,
    )
    spec_b = DossierRouteSpec(
        symbol="BBBUSDT", pair_type="FF", buy_exchange="binance", buy_market_type=MarketType.FUTURE,
        sell_exchange="okx", sell_market_type=MarketType.FUTURE,
    )
    task_a = asyncio.create_task(svc.build_dossier(app_state, spec_a))
    await asyncio.wait_for(entered_a.wait(), timeout=1.0)
    task_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_a
    await asyncio.wait_for(cancelled_a.wait(), timeout=1.0)

    res_b = await asyncio.wait_for(svc.build_dossier(app_state, spec_b), timeout=1.0)
    assert res_b["route"]["symbol"] == "BBBUSDT"

    # Subcase B: 两个并发调用方共享同一 cache_key 时，取消其一不得误杀另一调用方
    entered_a.clear()
    call_count = 0
    spec_s = DossierRouteSpec(
        symbol="SHARUSDT", pair_type="FF", buy_exchange="binance", buy_market_type=MarketType.FUTURE,
        sell_exchange="okx", sell_market_type=MarketType.FUTURE,
    )
    w1 = asyncio.create_task(svc.build_dossier(app_state, spec_s))
    await asyncio.wait_for(entered_a.wait(), timeout=1.0)
    w2 = asyncio.create_task(svc.build_dossier(app_state, spec_s))
    await asyncio.sleep(0)
    w1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await w1
    release_shared.set()
    res_s = await asyncio.wait_for(w2, timeout=1.0)
    assert res_s["route"]["symbol"] == "SHARUSDT"
    assert call_count == 1
    assert svc._in_flight == {}


@pytest.mark.asyncio
async def test_dossier_meta_db_timeout_preserves_cached_risk_and_caps_total_latency() -> None:
    svc = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
        total_budget_seconds=0.15,
    )
    now = datetime.now(UTC)
    opp, markets = _make_watch_opp_and_markets(now)

    # 命中测试路线 buy_exchange=bybit，确保超时回退真实复用缓存黑名单而非静默回退空 RiskSettings
    cached_risk = RiskSettings(triage_muted_exchanges=["bybit"])

    class _SlowSettingsRepo:
        _cached_risk_settings = cached_risk

        async def get_risk_settings(self):
            await asyncio.sleep(5.0)
            return RiskSettings()

        async def get_funding_arbitrage_settings(self):
            await asyncio.sleep(5.0)

        async def find_astro_card_settings(self):
            await asyncio.sleep(5.0)

    class _SlowWebSvc:
        async def switch_status(self):
            await asyncio.sleep(5.0)

        async def _unresolved_ops_by_card(self):
            await asyncio.sleep(5.0)
            return {}

    class _UncancellableHistoryRepo:
        async def list(self, **_kwargs):
            # 模拟底层 aiosqlite 查询被 cancel 后仍耗时滞留
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                await asyncio.sleep(2.0)
                raise
            return []

    app_state = SimpleNamespace(
        snapshot_store=SimpleNamespace(
            get_all_markets=lambda: markets,
            get_opportunities=lambda: [opp],
        ),
        settings_repo=_SlowSettingsRepo(),
        history_repo=_UncancellableHistoryRepo(),
        web_astro_card_service=_SlowWebSvc(),
    )
    spec = DossierRouteSpec(
        symbol="INITUSDT",
        pair_type="SF",
        buy_exchange="bybit",
        buy_market_type=MarketType.SPOT,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
    )

    t0 = asyncio.get_running_loop().time()
    dossier = await svc.build_dossier(app_state, spec, now=now)
    elapsed = asyncio.get_running_loop().time() - t0
    # 前置 3 个 settings 并发(0.8s) + 0.15s 预算 + 0.25s 取消宽限 + 后置 switch_status(0.8s) ≈ 2.0s，远低于串行死等
    assert elapsed < 2.8
    assert dossier["route"]["symbol"] == "INITUSDT"
    assert dossier["verdict"]["muted"] is True
    assert any(w.get("code") == "USER_MUTED_EXCHANGE" for w in dossier["verdict"]["soft_warnings"])
    assert dossier["astro_context"]["web_control_switch"] is None


@pytest.mark.asyncio
async def test_risk_settings_readonly_skips_write_and_save_rolls_back_on_cancel() -> None:
    import json
    from app.db.database import connect_database
    from app.db.repositories import SettingsRepository
    from app.db.schema import initialize_schema

    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        expired_payload = RiskSettings().model_dump(mode="json")
        expired_payload["big_spread_alert_mutes"] = [
            {
                "symbol": "SOLUSDT",
                "buy_exchange": "binance",
                "sell_exchange": "okx",
                "both_directions": True,
                "until": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
                "note": "expired",
                "created_at": (datetime.now(UTC) - timedelta(hours=3)).isoformat(),
            }
        ]
        await db.execute(
            "INSERT INTO app_settings (key, payload) VALUES (?, ?)",
            ("risk", json.dumps(expired_payload)),
        )
        await db.commit()

        # 1) persist_cleanup=False 必须纯只读：返回已过滤的生效配置、不写库且不残留事务
        ro_settings = await repo.get_risk_settings(persist_cleanup=False)
        assert ro_settings.big_spread_alert_mutes == []
        assert not db.in_transaction
        async with db.execute("SELECT payload FROM app_settings WHERE key = 'risk'") as cur:
            row = await cur.fetchone()
        assert row is not None and len(json.loads(row["payload"])["big_spread_alert_mutes"]) == 1

        # 2) _save_risk_settings_unlocked 在 commit 阶段被取消时必须自动 rollback，严禁残留写事务
        orig_commit = db.commit

        async def _cancel_on_commit():
            raise asyncio.CancelledError

        db.commit = _cancel_on_commit  # type: ignore[method-assign]
        try:
            with pytest.raises(asyncio.CancelledError):
                await repo._save_risk_settings_unlocked(RiskSettings(triage_muted_exchanges=["bybit"]))
            assert not db.in_transaction
        finally:
            db.commit = orig_commit  # type: ignore[method-assign]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_t074_super_stale_o_cache_penetrates_to_sqlite_j_and_normalizes_hl_dex() -> None:
    """1:1 复现 SUPER 事故：O 层 bitget→bybit 600s 僵尸缓存不得压制 SQLite J 层 hyperliquid(main)→bybit，且严守 HL dex 校验。"""
    from app.api.routes_triage import resolve_dossier_spec

    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
        orderbook_validator=SimpleNamespace(),  # type: ignore[arg-type]
        thresholds=SemiSignalThresholds(max_depth_checks_per_round=0),
    )
    sid = "32d5581df94f41eb"
    stale_o_sig = {
        "signal_id": sid,
        "signal_key": "semi:funding_carry:SUPERUSDT:FF:bitget:future:main:bybit:future:main",
        "symbol": "SUPERUSDT",
        "pair_type": "FF",
        "strategy_type": "FUNDING_CARRY",
        "tier": "WATCH",
        "route": {
            "symbol": "SUPERUSDT",
            "pair_type": "FF",
            "buy_exchange": "bitget",
            "buy_market_type": "future",
            "buy_raw_symbol": "SUPERUSDT",
            "buy_hl_dex": None,
            "sell_exchange": "bybit",
            "sell_market_type": "future",
            "sell_raw_symbol": "SUPERUSDT",
            "sell_hl_dex": None,
        },
        "metrics": {"queue_tier": "O", "trigger_mode": "REVERSE_FUNDING_CAPTURE"},
    }
    fresh_j_sig = {
        "signal_id": sid,
        "signal_key": "semi:spread_reversion:SUPERUSDT:FF:hyperliquid:future:main:bybit:future:main",
        "symbol": "SUPERUSDT",
        "pair_type": "FF",
        "strategy_type": "SPREAD_REVERSION",
        "tier": "ACTIONABLE",
        "route": {
            "symbol": "SUPERUSDT",
            "pair_type": "FF",
            "buy_exchange": "hyperliquid",
            "buy_market_type": "future",
            "buy_raw_symbol": "SUPER",
            "buy_hl_dex": "main",
            "sell_exchange": "bybit",
            "sell_market_type": "future",
            "sell_raw_symbol": "SUPERUSDT",
            "sell_hl_dex": None,
        },
        "metrics": {"queue_tier": "J", "trigger_mode": "SPREAD_PULSE"},
    }
    # 人工向 _recent_watch_by_id 注入未过期的旧 O 层僵尸缓存
    import time

    engine._recent_watch_by_id[sid] = (time.monotonic(), stale_o_sig)
    repo = SimpleNamespace(get=AsyncMock(return_value=fresh_j_sig))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=repo)))

    # 1) 显式请求 hyperliquid(main)→bybit：跳过过期 O 层缓存，穿透查到 SQLite J 层真身
    spec = await resolve_dossier_spec(
        req,  # type: ignore[arg-type]
        signal_id=sid,
        symbol="SUPERUSDT",
        pair_type="FF",
        buy_exchange="hyperliquid",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        buy_raw_symbol="SUPER",
        sell_raw_symbol="SUPERUSDT",
        buy_hl_dex="main",
        strategy_type="SPREAD_REVERSION",
    )
    assert repo.get.await_count == 1
    assert spec.signal_id == sid
    assert spec.buy_exchange == "hyperliquid"
    assert spec.buy_hl_dex == "main"
    assert spec.sell_exchange == "bybit"
    assert spec.strategy_type == "SPREAD_REVERSION"
    assert spec.trigger_mode == "SPREAD_PULSE"

    # 2) buy_hl_dex=None（HL 缺省归 main）应等价命中 SQLite 中的 main
    spec_none_dex = await resolve_dossier_spec(
        req,  # type: ignore[arg-type]
        signal_id=sid,
        symbol="SUPERUSDT",
        pair_type="FF",
        buy_exchange="hyperliquid",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        buy_raw_symbol="SUPER",
        sell_raw_symbol="SUPERUSDT",
        buy_hl_dex=None,
        strategy_type="SPREAD_REVERSION",
    )
    assert spec_none_dex.signal_id == sid
    assert spec_none_dex.buy_exchange == "hyperliquid"
    assert spec_none_dex.buy_hl_dex == "main"

    # 3) buy_hl_dex="xyz" 与 SQLite 中的 "main" 不一致：绝不静默偷换为 main，降级纯显式路线且 signal_id=None
    spec_xyz = await resolve_dossier_spec(
        req,  # type: ignore[arg-type]
        signal_id=sid,
        symbol="SUPERUSDT",
        pair_type="FF",
        buy_exchange="hyperliquid",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        buy_raw_symbol="xyz:SUPER",
        sell_raw_symbol="SUPERUSDT",
        buy_hl_dex="xyz",
        strategy_type="SPREAD_REVERSION",
    )
    assert spec_xyz.signal_id is None
    assert spec_xyz.buy_exchange == "hyperliquid"
    assert spec_xyz.buy_hl_dex == "xyz"
    assert spec_xyz.sell_exchange == "bybit"

    # 4) 红队回归：显式 buy_exchange="hl" + buy_raw_symbol="xyz:SUPER" 回退构造须规范化为 hyperliquid/xyz；
    #    双合约传 pair_type="FR" 与库内 "FF" 等价；显式 spot 不被默认 pair_type="FF" 误拒且自动归一为 SF
    spec_hl_fallback = await resolve_dossier_spec(
        req,  # type: ignore[arg-type]
        signal_id=None,
        symbol="SUPERUSDT",
        buy_exchange="hl",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        buy_raw_symbol="xyz:SUPER",
        sell_raw_symbol="SUPERUSDT",
        buy_hl_dex=None,
        strategy_type="SPREAD_REVERSION",
    )
    assert spec_hl_fallback.buy_exchange == "hyperliquid"
    assert spec_hl_fallback.buy_hl_dex == "xyz"

    spec_fr = await resolve_dossier_spec(
        req,  # type: ignore[arg-type]
        signal_id=sid,
        symbol="SUPERUSDT",
        pair_type="FR",
        buy_exchange="hl",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        buy_raw_symbol="SUPER",
        sell_raw_symbol="SUPERUSDT",
        buy_hl_dex="main",
        strategy_type="SPREAD_REVERSION",
    )
    assert spec_fr.signal_id == sid
    assert spec_fr.buy_exchange == "hyperliquid"

    sf_sig = {
        **fresh_j_sig,
        "signal_id": "sf-sig-1",
        "pair_type": "SF",
        "route": {
            **fresh_j_sig["route"],
            "pair_type": "SF",
            "buy_exchange": "bybit",
            "buy_market_type": "spot",
            "buy_hl_dex": None,
        },
    }
    repo_sf = SimpleNamespace(get=AsyncMock(return_value=sf_sig))
    req_sf = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=repo_sf)))
    spec_sf = await resolve_dossier_spec(
        req_sf,  # type: ignore[arg-type]
        signal_id="sf-sig-1",
        symbol="SUPERUSDT",
        buy_exchange="bybit",
        buy_market_type="spot",
        sell_exchange="bybit",
        sell_market_type="future",
    )
    assert spec_sf.signal_id == "sf-sig-1"
    assert spec_sf.pair_type == "SF"

    spec_sf_fallback = await resolve_dossier_spec(
        req_sf,  # type: ignore[arg-type]
        signal_id="dead-sf-id",
        symbol="SUPERUSDT",
        buy_exchange="bybit",
        buy_market_type="spot",
        sell_exchange="okx",
        sell_market_type="future",
    )
    assert spec_sf_fallback.signal_id is None
    assert spec_sf_fallback.pair_type == "SF"
    assert spec_sf_fallback.buy_market_type == MarketType.SPOT

    # 5) 向后兼容：仅传 signal_id 不传显式交易所时保持原内存优先行为
    repo_unused = SimpleNamespace(get=AsyncMock(side_effect=AssertionError("repo.get should not run")))
    req_mem_only = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=repo_unused)))
    spec_legacy = await resolve_dossier_spec(req_mem_only, signal_id=sid)  # type: ignore[arg-type]
    assert spec_legacy.signal_id == sid
    assert spec_legacy.buy_exchange == "bitget"
    assert repo_unused.get.await_count == 0


@pytest.mark.asyncio
async def test_t074_resolve_dossier_spec_blocks_primary_switch_hijack() -> None:
    """SQLite 已被 PRIMARY_SWITCH 原地切至 gate→bybit 时，显式点击 hyperliquid→bybit 绝不被偷换。"""
    sid = "32d5581df94f41eb"
    switched_db_sig = {
        "signal_id": sid,
        "signal_key": "SUPERUSDT:gate:future::->bybit:future::",
        "symbol": "SUPERUSDT",
        "pair_type": "FF",
        "strategy_type": "FUNDING_CARRY",
        "tier": "ACTIONABLE",
        "route": {
            "symbol": "SUPERUSDT",
            "pair_type": "FF",
            "buy_exchange": "gate",
            "buy_market_type": "future",
            "buy_raw_symbol": "SUPER_USDT",
            "buy_hl_dex": None,
            "sell_exchange": "bybit",
            "sell_market_type": "future",
            "sell_raw_symbol": "SUPERUSDT",
            "sell_hl_dex": None,
        },
        "metrics": {"queue_tier": "J", "trigger_mode": "BASIS_FUNDING_CONFLUENCE"},
    }
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
        orderbook_validator=SimpleNamespace(),  # type: ignore[arg-type]
        thresholds=SemiSignalThresholds(max_depth_checks_per_round=0),
    )
    repo = SimpleNamespace(get=AsyncMock(return_value=switched_db_sig))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semi_signal_engine=engine, semi_signal_repo=repo)))

    spec = await resolve_dossier_spec(
        req,  # type: ignore[arg-type]
        signal_id=sid,
        symbol="SUPERUSDT",
        pair_type="FF",
        buy_exchange="hyperliquid",
        buy_market_type="future",
        sell_exchange="bybit",
        sell_market_type="future",
        buy_raw_symbol="SUPER",
        sell_raw_symbol="SUPERUSDT",
        buy_hl_dex="main",
        strategy_type="SPREAD_REVERSION",
    )
    assert spec.signal_id is None
    assert spec.buy_exchange == "hyperliquid"
    assert spec.buy_hl_dex == "main"
    assert spec.sell_exchange == "bybit"
    assert spec.strategy_type == "SPREAD_REVERSION"
    assert spec.trigger_mode is None


@pytest.mark.asyncio
async def test_t074_feedback_label_skips_stale_o_tier_cache_and_rejects_mismatched_route() -> None:
    """反馈归因接口：S/J 反馈优先查 SQLite 真身；带路线反馈跳过过期 O 层缓存；仍不匹配时不污染标签。"""
    import time
    from app.api.routes_triage import TriageFeedbackLabelRequest, submit_triage_feedback_label

    sid = "32d5581df94f41eb"
    stale_o_sig = {
        "signal_id": sid,
        "signal_key": "semi:funding_carry:SUPERUSDT:FF:bitget:future:main:bybit:future:main",
        "symbol": "SUPERUSDT",
        "pair_type": "FF",
        "tier": "WATCH",
        "route": {"symbol": "SUPERUSDT", "buy_exchange": "bitget", "sell_exchange": "bybit"},
        "metrics": {"queue_tier": "O"},
    }
    fresh_j_sig = {
        "signal_id": sid,
        "signal_key": "semi:spread_reversion:SUPERUSDT:FF:hyperliquid:future:main:bybit:future:main",
        "symbol": "SUPERUSDT",
        "pair_type": "FF",
        "tier": "ACTIONABLE",
        "route": {"symbol": "SUPERUSDT", "buy_exchange": "hyperliquid", "buy_hl_dex": "main", "sell_exchange": "bybit"},
        "metrics": {"queue_tier": "J"},
    }
    engine = SemiSignalEngine(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
        orderbook_validator=SimpleNamespace(),  # type: ignore[arg-type]
        thresholds=SemiSignalThresholds(max_depth_checks_per_round=0),
    )
    engine._recent_watch_by_id[sid] = (time.monotonic(), stale_o_sig)

    recorded: list[dict] = []

    async def _fake_record(**kwargs):
        recorded.append(kwargs)
        return (len(recorded), len(recorded))

    fb_store = SimpleNamespace(record_user_label_atomic=_fake_record)
    repo = SimpleNamespace(get=AsyncMock(return_value=fresh_j_sig))
    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                semi_signal_engine=engine,
                semi_signal_repo=repo,
                semi_feedback_store=fb_store,
            )
        )
    )

    # 1) tier="J" 优先查 SQLite，跳过内存过期 O 层缓存
    await submit_triage_feedback_label(
        TriageFeedbackLabelRequest(signal_id=sid, symbol="SUPERUSDT", tier="J", label="APPROVE"),
        req,  # type: ignore[arg-type]
    )
    assert repo.get.await_count == 1
    assert recorded[-1]["features"]["route"]["buy_exchange"] == "hyperliquid"
    assert recorded[-1]["primary_route_key"] == fresh_j_sig["signal_key"]

    # 2) 未传 tier 但传了 primary_route_key：内存 O 层路线键不匹配，穿透查到 SQLite J 层真身
    await submit_triage_feedback_label(
        TriageFeedbackLabelRequest(
            signal_id=sid,
            symbol="SUPERUSDT",
            primary_route_key=fresh_j_sig["signal_key"],
            label="REJECT",
            reason="SLIPPAGE_DEPTH",
        ),
        req,  # type: ignore[arg-type]
    )
    assert repo.get.await_count == 2
    assert recorded[-1]["features"]["route"]["buy_exchange"] == "hyperliquid"

    # 3) 红队回归：带 :arch: 后缀、跨 family 前缀切换、canonical route_key 均可精确匹配同一七元路线；合成 ID 跳过 repo.get
    await submit_triage_feedback_label(
        TriageFeedbackLabelRequest(
            signal_id=sid,
            symbol="SUPERUSDT",
            tier="J",
            primary_route_key="semi:funding_carry:SUPERUSDT:FF:hl:future:main:bybit:future:main:arch:old999",
            label="APPROVE",
        ),
        req,  # type: ignore[arg-type]
    )
    assert recorded[-1]["features"]["route"]["buy_exchange"] == "hyperliquid"

    await submit_triage_feedback_label(
        TriageFeedbackLabelRequest(
            signal_id=sid,
            symbol="SUPERUSDT",
            tier="J",
            primary_route_key="SUPERUSDT:hyperliquid:future:main:SUPER->bybit:future::SUPERUSDT",
            label="APPROVE",
        ),
        req,  # type: ignore[arg-type]
    )
    assert recorded[-1]["features"]["route"]["buy_exchange"] == "hyperliquid"

    await_count_before_synth = repo.get.await_count
    await submit_triage_feedback_label(
        TriageFeedbackLabelRequest(
            signal_id="v23:super-hl-bybit",
            symbol="SUPERUSDT",
            tier="J",
            primary_route_key="SUPERUSDT:hyperliquid:future:main:SUPER->bybit:future::SUPERUSDT",
            label="APPROVE",
        ),
        req,  # type: ignore[arg-type]
    )
    assert repo.get.await_count == await_count_before_synth

    # 4) DB 仍被 PRIMARY_SWITCH 改成另一条路线：不把旧 O 层或错 DB 路线塞进 features["route"]
    other_rk = "semi:spread_reversion:SUPERUSDT:FF:aster:future:main:bybit:future:main"
    await submit_triage_feedback_label(
        TriageFeedbackLabelRequest(
            signal_id=sid,
            symbol="SUPERUSDT",
            tier="J",
            primary_route_key=other_rk,
            label="REJECT",
            reason="SLIPPAGE_DEPTH",
        ),
        req,  # type: ignore[arg-type]
    )
    assert recorded[-1]["features"]["route"] == {}
    assert recorded[-1]["primary_route_key"] == other_rk

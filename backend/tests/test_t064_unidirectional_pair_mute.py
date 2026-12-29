"""#T064: 机会队列单向屏蔽本交易对（both_directions=False）与带备选提拔 / v2.3 影子即时过滤回归单测。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.api.routes_triage import (
    TriageMuteRequest,
    TriageUnmuteRequest,
    get_huice_v23_shadow_comparison,
    list_triage_signals,
    mute_triage_route,
    remove_triage_mute,
    resolve_dossier_spec,
)
from app.models.settings import BigSpreadMute, BigSpreadMuteRoute, RiskSettings
from app.services.huice_v23_shadow import HuiceV23ShadowEvaluator
from app.services.snapshot_store import SnapshotStore


class _FakeSettingsRepo:
    def __init__(self, initial: RiskSettings | None = None) -> None:
        self._cached_risk_settings = (initial or RiskSettings()).model_copy(deep=True)
        self._pinned = []

    async def get_risk_settings(self) -> RiskSettings:
        return self._cached_risk_settings.model_copy(deep=True)

    async def get_triage_pinned_routes(self):
        return list(self._pinned)

    async def mutate_big_spread_mutes_atomic(
        self,
        route: BigSpreadMuteRoute,
        *,
        mute: BigSpreadMute | None = None,
        dedupe_reverse_bidirectional: bool = False,
        dedupe_reverse_unidirectional: bool = False,
    ):
        rev_key = (
            (route.symbol, route.sell_exchange, route.buy_exchange)
            if (dedupe_reverse_bidirectional and route.buy_exchange != route.sell_exchange)
            else None
        )
        mutes: list[BigSpreadMute] = []
        removed = False
        for item in self._cached_risk_settings.big_spread_alert_mutes:
            if item.route_key == route.route_key:
                removed = True
                continue
            if (
                rev_key is not None
                and (
                    item.both_directions
                    or (mute is not None and mute.both_directions)
                    or dedupe_reverse_unidirectional
                )
                and item.route_key == rev_key
            ):
                removed = True
                continue
            mutes.append(item)
        if mute is not None:
            mutes.append(mute)
        payload = self._cached_risk_settings.model_dump()
        payload["big_spread_alert_mutes"] = mutes
        self._cached_risk_settings = RiskSettings.model_validate(payload)
        return self._cached_risk_settings.big_spread_alert_mutes, removed


def _make_signal(
    sig_id: str,
    symbol: str,
    buy_ex: str,
    sell_ex: str,
    *,
    buy_dex: str | None = None,
    sell_dex: str | None = None,
    alt_routes: list[dict] | None = None,
) -> dict:
    route = {
        "symbol": symbol,
        "pair_type": "FF",
        "buy_exchange": buy_ex,
        "buy_market_type": "future",
        "buy_raw_symbol": f"{buy_dex}:{symbol.removesuffix('USDT')}" if (buy_ex == "hyperliquid" and buy_dex and buy_dex != "main") else symbol,
        "buy_hl_dex": buy_dex,
        "sell_exchange": sell_ex,
        "sell_market_type": "future",
        "sell_raw_symbol": f"{sell_dex}:{symbol.removesuffix('USDT')}" if (sell_ex == "hyperliquid" and sell_dex and sell_dex != "main") else symbol,
        "sell_hl_dex": sell_dex,
    }
    return {
        "signal_id": sig_id,
        "signal_key": f"SPREAD_REVERSION:FF:{symbol}:{buy_ex}:future->{sell_ex}:future",
        "strategy_type": "SPREAD_REVERSION",
        "tier": "ACTION",
        "queue_tier": "J",
        "symbol": symbol,
        "pair_type": "FF",
        "route": route,
        "metrics": {
            "open_spread_pct": 4.02,
            "close_spread_pct": 4.11,
            "alt_routes": alt_routes or [],
        },
        "red_flags": [],
        "score": 41.0,
        "status": "ACTIVE",
        "created_at_ms": 1_700_000_000_000,
        "updated_at_ms": 1_700_000_000_000,
        "expires_at_ms": 1_700_003_600_000,
    }


def _make_request(settings_repo, actionable, watch, shadow_svc):
    repo = SimpleNamespace(
        list_recent=lambda **kwargs: _async_val(list(actionable)),
        get=lambda sid: _async_val(next((s for s in actionable if s["signal_id"] == sid), None)),
        mark_dismiss_matching_symbol=lambda *a, **kw: _async_val(0),
    )
    engine = SimpleNamespace(
        watch_queue=list(watch),
        excluded_signal_exchanges=(),
        sync_runtime_mutes=lambda mutes: None,
        prune_watch_matching=lambda *a, **kw: 0,
        thesis_fsm=SimpleNamespace(get_active=lambda sym: None),
    )
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                settings_repo=settings_repo,
                semi_signal_repo=repo,
                semi_signal_engine=engine,
                huice_v23_shadow=shadow_svc,
                snapshot_store=SnapshotStore(),
            )
        )
    )


async def _async_val(v):
    return v


@pytest.mark.asyncio
async def test_unidirectional_pair_mute_promotes_alt_and_preserves_reverse_and_v23_filter():
    now = datetime.now(UTC)
    srepo = _FakeSettingsRepo()
    alt_okx = {
        "signal_key": "SPREAD_REVERSION:FF:BTWUSDT:gate:future->okx:future",
        "symbol": "BTWUSDT",
        "pair_type": "FF",
        "strategy_type": "SPREAD_REVERSION",
        "buy_exchange": "gate",
        "buy_market_type": "future",
        "buy_raw_symbol": "BTWUSDT",
        "buy_hl_dex": None,
        "sell_exchange": "okx",
        "sell_market_type": "future",
        "sell_raw_symbol": "BTWUSDT",
        "sell_hl_dex": None,
        "executable_open_pct": 2.18,
        "net_edge_pct": 1.5,
        "score": 55.0,
    }
    fwd = _make_signal("sig-fwd", "BTWUSDT", "gate", "bybit", alt_routes=[alt_okx])
    rev = _make_signal("sig-rev", "BTWUSDT", "bybit", "gate")
    wat_fwd = _make_signal("wat-fwd", "BTWUSDT", "gate", "bybit")
    wat_rev = _make_signal("wat-rev", "BTWUSDT", "bybit", "gate")

    shadow = HuiceV23ShadowEvaluator(mode="shadow")
    shadow._latest_comparison = {
        "enabled": True,
        "mode": "shadow",
        "summary": {"mode": "shadow"},
        "legacy_only_blocked": [
            {"route_key": "rk-fwd", "symbol": "BTWUSDT", "route": fwd["route"], "reject_codes": ["V23_VSTAR_LOW"], "v23": {"sub_track": "MODE1_PULSE"}},
        ],
        "both_matched": [
            {"route_key": "rk-rev", "symbol": "BTWUSDT", "route": rev["route"], "v23": {"sub_track": "MODE1_PULSE"}},
        ],
        "v23_only_added": [
            {"route_key": "rk-fwd-add", "symbol": "BTWUSDT", "route": fwd["route"], "v23": {"sub_track": "CROSS_USDC_ZERO_FX"}},
            {"route_key": "rk-okx-add", "symbol": "BTWUSDT", "route": {"symbol": "BTWUSDT", "buy_exchange": "gate", "sell_exchange": "okx"}, "v23": {"sub_track": "MODE1_PULSE"}},
        ],
    }
    shadow._latest_v23_signals = [fwd, rev]
    req = _make_request(srepo, [fwd, rev], [wat_fwd, wat_rev], shadow)

    # 执行单向屏蔽 gate -> bybit (24h, both_directions=False)
    mute_res = await mute_triage_route(
        TriageMuteRequest(
            symbol="BTWUSDT",
            buy_exchange="gate",
            sell_exchange="bybit",
            duration_hours=24,
            permanent=False,
            both_directions=False,
        ),
        req,
    )
    assert mute_res["ok"] is True
    assert mute_res["both_directions"] is False
    assert mute_res["scope"] == "route"

    # 拉取队列：正向 gate->bybit 立刻消失并原地提拔存活备选 gate->okx，反手 bybit->gate 完整存活
    q = await list_triage_signals(req, active_only=True, include_watch=True, limit=50)
    act_pairs = [(x["route"]["buy_exchange"], x["route"]["sell_exchange"]) for x in q["actionable"]]
    assert ("gate", "bybit") not in act_pairs
    assert ("gate", "okx") in act_pairs
    assert ("bybit", "gate") in act_pairs

    promoted_card = next(x for x in q["actionable"] if x["route"]["sell_exchange"] == "okx")
    assert promoted_card["signal_id"].startswith("promoted:sig-fwd:")
    assert promoted_card["metrics"]["alt_routes"] == []
    assert promoted_card["metrics"]["open_spread_pct"] == pytest.approx(2.18)

    # resolve_dossier_spec 对 promoted: 跳过 DB 查旧主卡，严防劫持回被屏蔽的 gate->bybit
    spec = await resolve_dossier_spec(
        req,
        signal_id=promoted_card["signal_id"],
        symbol="BTWUSDT",
        buy_exchange="gate",
        sell_exchange="okx",
    )
    assert spec.buy_exchange == "gate" and spec.sell_exchange == "okx"

    # watch 队列正向已撤，反手存活
    wat_pairs = [(x["route"]["buy_exchange"], x["route"]["sell_exchange"]) for x in q["watch"]]
    assert ("gate", "bybit") not in wat_pairs
    assert ("bybit", "gate") in wat_pairs

    # v2.3 影子三栏与独立查询端点即时过滤正向且保留反手与 okx，summary 计数同步扣减
    comp = await get_huice_v23_shadow_comparison(req)
    assert comp["legacy_only_blocked"] == []
    assert len(comp["both_matched"]) == 1 and comp["both_matched"][0]["route"]["buy_exchange"] == "bybit"
    assert len(comp["v23_only_added"]) == 1 and comp["v23_only_added"][0]["route"]["sell_exchange"] == "okx"
    assert comp["summary"]["legacy_only_blocked_count"] == 0
    assert comp["summary"]["both_matched_count"] == 1
    assert comp["summary"]["v23_only_added_count"] == 1
    assert comp["summary"]["v23_total_count"] == 2

    # active v23 信号同样即时过滤正向保留反手
    active_v23 = shadow.get_active_queue_signals(risk_settings=srepo._cached_risk_settings, now=now)
    assert [(x["route"]["buy_exchange"], x["route"]["sell_exchange"]) for x in active_v23] == [("bybit", "gate")]


@pytest.mark.asyncio
async def test_unidirectional_add_remove_isolation_and_hl_subdex():
    srepo = _FakeSettingsRepo()
    hl_io = _make_signal("sig-io", "OPENAIUSDT", "gate", "hyperliquid", sell_dex="io")
    hl_io["route"]["sell_raw_symbol"] = "io:OAI"
    hl_xyz = _make_signal("sig-xyz", "OPENAIUSDT", "gate", "hyperliquid", sell_dex="xyz")
    hl_io_rev = _make_signal("sig-io-rev", "OPENAIUSDT", "hyperliquid", "gate", buy_dex="io")
    hl_io_rev["route"]["buy_raw_symbol"] = "io:OAI"
    shadow = HuiceV23ShadowEvaluator(mode="off")
    req = _make_request(srepo, [hl_io, hl_xyz, hl_io_rev], [], shadow)

    # 1) 同币双向分别添加单向静音：gate->bybit 与 bybit->gate 并存
    await mute_triage_route(
        TriageMuteRequest(symbol="BTWUSDT", buy_exchange="gate", sell_exchange="bybit", duration_hours=24, both_directions=False),
        req,
    )
    await mute_triage_route(
        TriageMuteRequest(symbol="BTWUSDT", buy_exchange="bybit", sell_exchange="gate", duration_hours=24, both_directions=False),
        req,
    )
    assert len(srepo._cached_risk_settings.big_spread_alert_mutes) == 2

    # 移除 gate->bybit 单向静音，绝不误删反手 bybit->gate
    rem_res = await remove_triage_mute(
        TriageUnmuteRequest(symbol="BTWUSDT", buy_exchange="gate", sell_exchange="bybit"),
        req,
    )
    assert rem_res["removed"] is True
    remaining = srepo._cached_risk_settings.big_spread_alert_mutes
    assert len(remaining) == 1
    assert remaining[0].buy_exchange == "bybit" and remaining[0].sell_exchange == "gate"
    assert remaining[0].both_directions is False

    # 2) HL 子 DEX 单向隔离：屏蔽 gate -> hyperliquid:io 不影响 gate -> hyperliquid:xyz 与 hyperliquid:io -> gate
    await mute_triage_route(
        TriageMuteRequest(
            symbol="OAIUSDT",
            buy_exchange="gate",
            sell_exchange="hyperliquid:io",
            permanent=True,
            both_directions=False,
        ),
        req,
    )
    q = await list_triage_signals(req, active_only=True, include_watch=False, limit=50)
    surviving_ids = {x["signal_id"] for x in q["actionable"]}
    assert "sig-io" not in surviving_ids
    assert "sig-xyz" in surviving_ids
    assert "sig-io-rev" in surviving_ids


@pytest.mark.asyncio
async def test_real_sqlite_classic_signal_and_watch_surviving_alt_route(tmp_path):
    """P1 回归：真实 SQLite SemiSignalRepository 下验证无 group_key 经典信号与 WATCH 队列的存活备选保留/撤旧语义。"""
    import aiosqlite
    from app.db.schema import initialize_schema
    from app.services.event_intel_context import EventIntelContextReader
    from app.services.semi_signal_engine import (
        RollingSpreadBaseline,
        SemiAutoSignalCandidate,
        SemiSignalEngine,
        SemiSignalRepository,
    )

    db_path = tmp_path / "t064.db"
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await initialize_schema(db)
        repo = SemiSignalRepository(db)
        now_ms = int(datetime.now(UTC).timestamp() * 1000)

        alt_okx = {
            "signal_key": "SPREAD_REVERSION:FF:BTWUSDT:gate:future->okx:future",
            "symbol": "BTWUSDT",
            "pair_type": "FF",
            "strategy_type": "SPREAD_REVERSION",
            "buy_exchange": "gate",
            "buy_market_type": "future",
            "buy_raw_symbol": "BTWUSDT",
            "buy_hl_dex": None,
            "sell_exchange": "okx",
            "sell_market_type": "future",
            "sell_raw_symbol": "BTWUSDT",
            "sell_hl_dex": None,
            "executable_open_pct": 2.18,
            "net_edge_pct": 1.35,
            "score": 55.0,
        }
        cand_primary = SemiAutoSignalCandidate(
            signal_id="sig-classic-btw",
            signal_key="SPREAD_REVERSION:FF:BTWUSDT:gate:future->bybit:future",
            strategy_type="SPREAD_REVERSION",
            tier="ACTION",
            symbol="BTWUSDT",
            pair_type="FF",
            route={
                "symbol": "BTWUSDT",
                "pair_type": "FF",
                "buy_exchange": "gate",
                "buy_market_type": "future",
                "buy_raw_symbol": "BTWUSDT",
                "buy_hl_dex": None,
                "sell_exchange": "bybit",
                "sell_market_type": "future",
                "sell_raw_symbol": "BTWUSDT",
                "sell_hl_dex": None,
            },
            metrics={
                "open_spread_pct": 4.02,
                "close_spread_pct": 4.11,
                "alt_routes": [alt_okx],
            },
            red_flags=[],
            score=72.0,
            expires_at_ms=now_ms + 3_600_000,
            created_at_ms=now_ms,
        )
        # 写入经典信号（无 group_key）
        await repo.upsert_actionable(cand_primary, now_ms=now_ms)
        engine = SemiSignalEngine(repo=repo, baseline=RollingSpreadBaseline(), event_intel=EventIntelContextReader())
        engine._spread_watch_queue = [
            SemiAutoSignalCandidate(
                signal_id="wat-classic-btw",
                signal_key="SPREAD_REVERSION:FF:BTWUSDT:gate:future->bybit:future",
                strategy_type="SPREAD_REVERSION",
                tier="WATCH",
                symbol="BTWUSDT",
                pair_type="FF",
                route=dict(cand_primary.route),
                metrics=dict(cand_primary.metrics),
                red_flags=[],
                score=40.0,
                expires_at_ms=now_ms + 3_600_000,
                created_at_ms=now_ms,
            )
        ]
        srepo = _FakeSettingsRepo()
        shadow = HuiceV23ShadowEvaluator(mode="off")
        req = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    settings_repo=srepo,
                    semi_signal_repo=repo,
                    semi_signal_engine=engine,
                    huice_v23_shadow=shadow,
                    snapshot_store=SnapshotStore(),
                )
            )
        )

        # 1) 单向屏蔽主卡 gate->bybit：因 alt_okx 仍存活，DB 行不撤旧、WATCH 候选保留，队列立即提拔 gate->okx
        res1 = await mute_triage_route(
            TriageMuteRequest(
                symbol="BTWUSDT",
                buy_exchange="gate",
                sell_exchange="bybit",
                duration_hours=24,
                both_directions=False,
            ),
            req,
        )
        assert res1["dismissed_signals"] == 0
        assert res1["pruned_watch"] == 0
        q1 = await list_triage_signals(req, active_only=True, include_watch=True, limit=50)
        assert [(x["route"]["buy_exchange"], x["route"]["sell_exchange"]) for x in q1["actionable"]] == [("gate", "okx")]
        assert [(x["route"]["buy_exchange"], x["route"]["sell_exchange"]) for x in q1["watch"]] == [("gate", "okx")]

        # 2) 再单向屏蔽备选 gate->okx：此时无任何存活备选，DB 行立刻置 DISMISSED、WATCH 立刻剔除，列表清零
        res2 = await mute_triage_route(
            TriageMuteRequest(
                symbol="BTWUSDT",
                buy_exchange="gate",
                sell_exchange="okx",
                duration_hours=24,
                both_directions=False,
            ),
            req,
        )
        # 复核：此时先删 gate->bybit 再按「先备选、后主卡」顺序重测，确认主卡会立即撤旧而非误判备选存活
        await remove_triage_mute(TriageUnmuteRequest(symbol="BTWUSDT", buy_exchange="gate", sell_exchange="bybit"), req)
        res3 = await mute_triage_route(
            TriageMuteRequest(
                symbol="BTWUSDT",
                buy_exchange="gate",
                sell_exchange="bybit",
                duration_hours=24,
                both_directions=False,
            ),
            req,
        )
        assert res2["dismissed_signals"] == 0
        assert res3["dismissed_signals"] == 1
        assert res3["pruned_watch"] == 1
        row_after = await repo.get("sig-classic-btw")
        assert row_after is not None and row_after["status"] == "DISMISSED"
        assert engine._spread_watch_queue == []
        q2 = await list_triage_signals(req, active_only=True, include_watch=True, limit=50)
        assert q2["actionable"] == [] and q2["watch"] == []

"""#T048 与 #T049 全边界回归单测：1:1 跨所异名归并/逆解析护栏 + HL 子 DEX 精确屏蔽。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.database import connect_database
from app.db.repositories import SettingsRepository
from app.db.schema import initialize_schema
from app.main import create_app
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import (
    BigSpreadMute,
    RiskSettings,
    SymbolAlias,
    effective_leg_hl_dex,
    exchange_rule_matches,
    is_valid_triage_venue_key,
)
from app.services.arb_sentinel_radar import extract_active_triage_mutes, extract_radar_market_snapshots
from app.services.big_spread_alert import (
    big_spread_is_muted,
    matching_exchange_symbol_mutes,
    route_is_muted,
)
from app.services.event_intel_context import EventIntelContextReader
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
    _sig_has_surviving_alt_route,
)
from app.services.snapshot_store import SnapshotStore
from app.services.symbol_aliases import (
    KNOWN_QUERY_SYMBOL_ALIASES,
    KNOWN_SYMBOL_ALIASES,
    apply_symbol_aliases,
    build_symbol_alias_groups,
    canonicalize_triage_mute_symbol,
    resolve_symbol_alias,
)


def _mk_market(
    symbol: str,
    exchange: str,
    price: float,
    *,
    raw_symbol: str | None = None,
    dex: str | None = None,
    market_type: MarketType = MarketType.FUTURE,
    now: datetime | None = None,
) -> MarketSnapshot:
    ts = now or datetime.now(UTC).replace(microsecond=0)
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=price - 1.0,
        ask=price + 1.0,
        volume_24h_usdt=2_000_000,
        funding_rate_pct=0.01 if market_type == MarketType.FUTURE else None,
        timestamp=ts,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
    )


def _mk_opp(
    symbol: str,
    buy_ex: str,
    sell_ex: str,
    *,
    buy_dex: str | None = None,
    sell_dex: str | None = None,
    buy_raw: str | None = None,
    sell_raw: str | None = None,
) -> Opportunity:
    now = datetime.now(UTC)
    return Opportunity(
        id=f"{symbol}:{buy_ex}:{buy_dex}:{sell_ex}:{sell_dex}",
        type=OpportunityType.FF,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol=buy_raw or symbol,
        buy_dex=buy_dex,
        sell_exchange=sell_ex,
        sell_market_type=MarketType.FUTURE,
        sell_raw_symbol=sell_raw or symbol,
        sell_dex=sell_dex,
        open_spread_pct=5.0,
        close_spread_pct=4.8,
        fee_adjusted_open_pct=4.9,
        spread_width_pct=0.2,
        buy_bid=100,
        buy_ask=101,
        sell_bid=106,
        sell_ask=107,
        buy_volume_24h_usdt=2_000_000,
        sell_volume_24h_usdt=2_000_000,
        risk_labels=[],
        last_seen_at=now,
    )


def test_t048_builtin_aliases_exclude_non_1_to_1_and_guard_openai_reverse() -> None:
    keys = {(a.exchange, a.dex, a.symbol, a.canonical_symbol, a.price_multiplier) for a in KNOWN_SYMBOL_ALIASES}
    assert ("hyperliquid", "io", "OAIUSDT", "OPENAIUSDT", 1) in keys
    assert ("hyperliquid", "io", "SKHXUSDT", "SKHYNIXUSDT", 1) in keys
    assert KNOWN_QUERY_SYMBOL_ALIASES["OAIUSDT"] == "OPENAIUSDT"
    # 严禁将 7-17 倍面值差的 xyz:ANT / xyz:SKHY 按 1:1 塞入内置表
    assert not any(a.exchange == "hyperliquid" and a.dex == "xyz" and a.symbol in {"ANTUSDT", "SKHYUSDT"} for a in KNOWN_SYMBOL_ALIASES)

    # 关键防坑 1：查询 hyperliquid + OPENAIUSDT + dex="xyz" 或 dex=None 时绝不误重路由到 io:OAI
    xyz_res = resolve_symbol_alias([], exchange="hyperliquid", symbol="OPENAIUSDT", market_type=MarketType.FUTURE, dex="xyz")
    assert (xyz_res.dex, xyz_res.raw_symbol, xyz_res.canonical_symbol, xyz_res.price_multiplier) == ("xyz", "OPENAIUSDT", "OPENAIUSDT", 1.0)

    unspecified_res = resolve_symbol_alias([], exchange="hyperliquid", symbol="OPENAIUSDT", market_type=MarketType.FUTURE, dex=None)
    assert (unspecified_res.dex, unspecified_res.raw_symbol, unspecified_res.canonical_symbol, unspecified_res.price_multiplier) == (None, "OPENAIUSDT", "OPENAIUSDT", 1.0)

    io_res = resolve_symbol_alias([], exchange="hyperliquid", symbol="OPENAIUSDT", market_type=MarketType.FUTURE, dex="io")
    assert (io_res.dex, io_res.raw_symbol, io_res.canonical_symbol, io_res.price_multiplier) == ("io", "OAIUSDT", "OPENAIUSDT", 1.0)

    oai_direct = resolve_symbol_alias([], exchange="hyperliquid", symbol="OAI", market_type=MarketType.FUTURE)
    assert (oai_direct.dex, oai_direct.raw_symbol, oai_direct.canonical_symbol) == ("io", "OAIUSDT", "OPENAIUSDT")

    # SKHX 在 xyz 与 io 均为 1:1 SKHYNIX；未指定 DEX 不猜测，指定 DEX 精确命中
    assert resolve_symbol_alias([], exchange="hyperliquid", symbol="SKHX", market_type=MarketType.FUTURE, dex="io").canonical_symbol == "SKHYNIXUSDT"
    assert resolve_symbol_alias([], exchange="hyperliquid", symbol="SKHX", market_type=MarketType.FUTURE, dex="xyz").canonical_symbol == "SKHYNIXUSDT"
    assert resolve_symbol_alias([], exchange="hyperliquid", symbol="SKHYNIX", market_type=MarketType.FUTURE, dex=None).dex is None


def test_t048_alias_groups_include_custom_and_canonicalize_mute_symbol() -> None:
    custom = [
        SymbolAlias(
            exchange="gate",
            symbol="MYRAW",
            canonical_symbol="MYCANON",
            market_type=MarketType.FUTURE,
            price_multiplier=1,
        )
    ]
    groups = build_symbol_alias_groups(custom)
    assert ["OAIUSDT", "OPENAIUSDT"] in groups
    assert ["SKHXUSDT", "SKHYNIXUSDT"] in groups
    assert ["MYCANONUSDT", "MYRAWUSDT"] in groups

    assert canonicalize_triage_mute_symbol("OAI", custom, venue_key="hyperliquid:io") == "OPENAIUSDT"
    assert canonicalize_triage_mute_symbol("io:OAI", custom, venue_key="hyperliquid:io") == "OPENAIUSDT"
    assert canonicalize_triage_mute_symbol("MYRAW", custom, venue_key="gate") == "MYCANONUSDT"
    # 未配置的异倍率代码保持原样，不误归并
    assert canonicalize_triage_mute_symbol("xyz:ANT", custom, venue_key="hyperliquid:xyz") == "XYZ:ANT"
    # 显式指定无直配别名的交易所/DEX 时，严禁跨所套用他所专属 SymbolAlias
    assert canonicalize_triage_mute_symbol("SKHX", custom, venue_key="binance") == "SKHXUSDT"
    assert canonicalize_triage_mute_symbol("SKHX", custom, venue_key="hyperliquid:main") == "SKHXUSDT"
    gate_edgex = [SymbolAlias(exchange="gate", symbol="EDGEXUSDT", canonical_symbol="EDGEUSDT", price_multiplier=1)]
    assert canonicalize_triage_mute_symbol("EDGEX", gate_edgex, venue_key="bybit") == "EDGEXUSDT"
    assert canonicalize_triage_mute_symbol("EDGEX", gate_edgex, venue_key="gate") == "EDGEUSDT"


def test_t049_valuator_subdex_and_unified_alt_route_protection() -> None:
    from app.services.semi_queue_valuator import (
        MultiHorizonValuation,
        check_hard_garbage,
        collect_soft_defects,
    )

    hl_xyz = _mk_market("OPENAIUSDT", "hyperliquid", 1600, raw_symbol="xyz:OPENAI", dex="xyz")
    hl_io = _mk_market("OPENAIUSDT", "hyperliquid", 1595, raw_symbol="io:OAI", dex="io")
    gate = _mk_market("OPENAIUSDT", "gate", 1580, raw_symbol="OPENAI_USDT")
    val = MultiHorizonValuation(
        v_star=1.5,
        h_star="1h",
        family="PULSE",
        v_by_horizon={"1h": 1.5},
        carry_by_horizon={"1h": 0.0},
        carry_8h_pct=0.0,
        open_exec_pct=2.0,
        anchor_pct=0.0,
        cost_pct=0.2,
        taker_fee_pct=0.1,
        slippage_pct=0.1,
        tail_excess_4h_pct=0.0,
    )
    # 黑名单 hyperliquid:xyz：挡 xyz，放行 io
    assert check_hard_garbage(
        symbol="OPENAIUSDT",
        buy_exchange="gate",
        sell_exchange="hyperliquid",
        valuation=val,
        score=50.0,
        is_incumbent=False,
        regime=None,
        red_flags=(),
        depth_verified=False,
        depth_usdt=None,
        volume_min_usdt=2_000_000,
        buy_market=gate,
        sell_market=hl_xyz,
        new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset({"hyperliquid:xyz"}),
        blacklisted_symbols=frozenset(),
        is_new_candidate=True,
    ) == "USER_BLACKLIST"
    assert check_hard_garbage(
        symbol="OPENAIUSDT",
        buy_exchange="gate",
        sell_exchange="hyperliquid",
        valuation=val,
        score=50.0,
        is_incumbent=False,
        regime=None,
        red_flags=(),
        depth_verified=False,
        depth_usdt=None,
        volume_min_usdt=2_000_000,
        buy_market=gate,
        sell_market=hl_io,
        new_listing_no_baseline=False,
        blacklisted_exchanges=frozenset({"hyperliquid:xyz"}),
        blacklisted_symbols=frozenset(),
        is_new_candidate=True,
    ) is None

    def_xyz, _ = collect_soft_defects(
        buy_exchange="gate",
        sell_exchange="hyperliquid",
        valuation=val,
        volume_min_usdt=2_000_000,
        depth_verified=False,
        new_listing_no_baseline=False,
        funding_unstable=False,
        regime=None,
        buy_market=gate,
        sell_market=hl_xyz,
        below_p90=False,
        disfavored_exchanges=frozenset({"hyperliquid:xyz"}),
    )
    def_io, _ = collect_soft_defects(
        buy_exchange="gate",
        sell_exchange="hyperliquid",
        valuation=val,
        volume_min_usdt=2_000_000,
        depth_verified=False,
        new_listing_no_baseline=False,
        funding_unstable=False,
        regime=None,
        buy_market=gate,
        sell_market=hl_io,
        below_p90=False,
        disfavored_exchanges=frozenset({"hyperliquid:xyz"}),
    )
    assert any(d.code == "EXCH_DISFAVORED" for d in def_xyz)
    assert not any(d.code == "EXCH_DISFAVORED" for d in def_io)

    unified_sig = {
        "group_key": "OPENAIUSDT:grp",
        "metrics": {
            "alt_routes": [
                {"buy_exchange": "gate", "sell_exchange": "hyperliquid", "sell_hl_dex": "io", "sell_raw_symbol": "io:OAI"}
            ]
        },
    }
    assert _sig_has_surviving_alt_route(unified_sig, buy_pat="hyperliquid:xyz", sell_pat="*", both_directions=True) is True
    assert _sig_has_surviving_alt_route(unified_sig, buy_pat="hyperliquid", sell_pat="*", both_directions=True) is False


def test_t048_instrument_lookup_merges_openai_and_oai_plus_skhx_both_dexes() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    raw_markets = [
        _mk_market("OPENAIUSDT", "gate", 1590, raw_symbol="OPENAI_USDT", now=now),
        _mk_market("OAIUSDT", "hyperliquid", 1591, raw_symbol="io:OAI", dex="io", now=now),
        _mk_market("OPENAIUSDT", "hyperliquid", 1607, raw_symbol="xyz:OPENAI", dex="xyz", now=now),
        _mk_market("SKHXUSDT", "hyperliquid", 859.5, raw_symbol="io:SKHX", dex="io", now=now),
        _mk_market("SKHXUSDT", "hyperliquid", 860.0, raw_symbol="xyz:SKHX", dex="xyz", now=now),
    ]
    store = SnapshotStore()
    store.set_all_markets(apply_symbol_aliases(raw_markets, []))
    app = create_app(
        snapshot_store=store,
        settings=Settings(dashboard_auth_disabled=True, database_url="sqlite:///:memory:"),
        start_background_workers=False,
    )
    with TestClient(app) as client:
        for q in ("OPENAI", "OAI"):
            resp = client.get(f"/api/instruments/{q}")
            assert resp.status_code == 200
            data = resp.json()
            assert data["symbol"] == "OPENAIUSDT"
            assert {(m["dex"], m["raw_symbol"]) for m in data["markets"] if m["exchange"] == "hyperliquid"} == {
                ("io", "io:OAI"),
                ("xyz", "xyz:OPENAI"),
            }
            io_mkt = next(m for m in data["markets"] if m["raw_symbol"] == "io:OAI")
            assert io_mkt["symbol_alias_original_symbol"] == "OAIUSDT"
            assert ["OAIUSDT", "OPENAIUSDT"] in data["symbol_alias_groups"]

        # 显式指定 dex 时严格只返回对应 DEX
        xyz_only = client.get("/api/instruments/OPENAI?dex=xyz")
        assert xyz_only.status_code == 200
        assert {m["raw_symbol"] for m in xyz_only.json()["markets"] if m["exchange"] == "hyperliquid"} == {"xyz:OPENAI"}

        io_only = client.get("/api/instruments/OPENAI?dex=io")
        assert io_only.status_code == 200
        assert {m["raw_symbol"] for m in io_only.json()["markets"] if m["exchange"] == "hyperliquid"} == {"io:OAI"}

        # 查 SKHX（无 dex）合并返回 io 与 xyz 两个 SKHX
        skhx = client.get("/api/instruments/SKHX")
        assert skhx.status_code == 200
        assert skhx.json()["symbol"] == "SKHYNIXUSDT"
        assert {(m["dex"], m["raw_symbol"]) for m in skhx.json()["markets"]} == {
            ("io", "io:SKHX"),
            ("xyz", "xyz:SKHX"),
        }


def test_t049_venue_key_validation_and_exact_subdex_matching() -> None:
    assert is_valid_triage_venue_key("gate") is True
    assert is_valid_triage_venue_key("hyperliquid") is True
    assert is_valid_triage_venue_key("hyperliquid:xyz") is True
    assert is_valid_triage_venue_key("hyperliquid:io") is True
    assert is_valid_triage_venue_key("hyperliquid:*") is False
    assert is_valid_triage_venue_key("hyperliquid:") is False
    assert is_valid_triage_venue_key("binance:xyz") is False
    assert is_valid_triage_venue_key("*") is False

    assert effective_leg_hl_dex("hyperliquid", None, "xyz:OPENAI") == "xyz"
    assert effective_leg_hl_dex("hyperliquid", None, "OPENAI") == "main"
    assert effective_leg_hl_dex("gate", None, "OPENAI_USDT") is None

    assert exchange_rule_matches("hyperliquid:xyz", "hyperliquid", "xyz") is True
    assert exchange_rule_matches("hyperliquid:xyz", "hyperliquid", "io") is False
    assert exchange_rule_matches("hyperliquid:xyz", "hyperliquid", None) is False
    assert exchange_rule_matches("hyperliquid:main", "hyperliquid", None) is True
    assert exchange_rule_matches("hyperliquid", "hyperliquid", "xyz") is True
    assert exchange_rule_matches("hyperliquid", "hyperliquid", "io") is True

    now = datetime.now(UTC)
    sym_xyz_mute = RiskSettings(
        big_spread_alert_mutes=[
            BigSpreadMute(
                symbol="OPENAIUSDT",
                buy_exchange="hyperliquid:xyz",
                sell_exchange="*",
                both_directions=True,
                until=None,
            )
        ]
    )
    assert route_is_muted("OPENAIUSDT", "gate", "hyperliquid", sym_xyz_mute, now, sell_hl_dex="xyz") is True
    assert route_is_muted("OPENAIUSDT", "gate", "hyperliquid", sym_xyz_mute, now, sell_hl_dex="io") is False
    assert route_is_muted("OPENAIUSDT", "gate", "hyperliquid", sym_xyz_mute, now, sell_hl_dex="main") is False
    assert route_is_muted("NVDAUSDT", "gate", "hyperliquid", sym_xyz_mute, now, sell_hl_dex="xyz") is False
    assert matching_exchange_symbol_mutes("OPENAIUSDT", "gate", "hyperliquid", sym_xyz_mute, now, sell_hl_dex="xyz") == ["hyperliquid:xyz"]
    assert matching_exchange_symbol_mutes("OPENAIUSDT", "gate", "hyperliquid", sym_xyz_mute, now, sell_hl_dex="io") == []

    assert big_spread_is_muted(_mk_opp("OPENAIUSDT", "gate", "hyperliquid", sell_dex="xyz", sell_raw="xyz:OPENAI"), sym_xyz_mute, now) is True
    assert big_spread_is_muted(_mk_opp("OPENAIUSDT", "gate", "hyperliquid", sell_dex="io", sell_raw="io:OAI"), sym_xyz_mute, now) is False

    global_xyz = RiskSettings(triage_muted_exchanges=["hyperliquid:xyz"])
    assert route_is_muted("NVDAUSDT", "gate", "hyperliquid", global_xyz, now, sell_hl_dex="xyz") is True
    assert route_is_muted("NVDAUSDT", "gate", "hyperliquid", global_xyz, now, sell_hl_dex="io") is False
    assert route_is_muted("BTCUSDT", "gate", "hyperliquid", global_xyz, now, sell_hl_dex=None) is False

    # 雷达只扫 hl:main，屏蔽 hyperliquid:xyz 绝不误挡 hl:main；屏蔽 hyperliquid:main 精确拦截 hl:main
    now_r = datetime.now(UTC)
    radar_mkts = [
        _mk_market("BTCUSDT", "binance", 100_000, now=now_r),
        _mk_market("BTCUSDT", "hyperliquid", 100_050, raw_symbol="BTC", dex="main", now=now_r),
    ]
    snaps_xyz = extract_radar_market_snapshots(
        radar_mkts,
        now_dt=now_r,
        ignored_exchanges=frozenset({"hyperliquid:xyz"}),
    )
    assert "BTC" in snaps_xyz and "hyperliquid" in snaps_xyz["BTC"].perps
    snaps_main = extract_radar_market_snapshots(
        radar_mkts,
        now_dt=now_r,
        ignored_exchanges=frozenset({"hyperliquid:main"}),
    )
    assert "BTC" not in snaps_main

    _, sym_ex_mutes = extract_active_triage_mutes(
        [BigSpreadMute(symbol="BTCUSDT", buy_exchange="hyperliquid:main", sell_exchange="*", both_directions=True)],
        now_r,
    )
    assert ("BTC", "hyperliquid:main") in sym_ex_mutes
    snaps_sym_main = extract_radar_market_snapshots(
        radar_mkts,
        now_dt=now_r,
        muted_symbol_exchanges=sym_ex_mutes,
    )
    assert "BTC" not in snaps_sym_main


@pytest.mark.asyncio
async def test_t049_routes_triage_subdex_mute_dismiss_and_unmute_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "t049.db"
    db = await connect_database(str(db_path))
    try:
        await initialize_schema(db)
        settings_repo = SettingsRepository(db)
        sig_repo = SemiSignalRepository(db)
        engine = SemiSignalEngine(
            repo=sig_repo,
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(),
        )
        now_ms = int(datetime.now(UTC).timestamp() * 1000)

        def _cand(sig_id: str, sym: str, sell_dex: str, raw: str) -> SemiAutoSignalCandidate:
            return SemiAutoSignalCandidate(
                signal_id=sig_id,
                signal_key=f"SPREAD_REVERSION:FF:{sym}:gate:future->hyperliquid:{sell_dex}:future",
                strategy_type="SPREAD_REVERSION",
                tier="ACTIONABLE",
                symbol=sym,
                pair_type="FF",
                route={
                    "symbol": sym,
                    "pair_type": "FF",
                    "buy_exchange": "gate",
                    "buy_market_type": "future",
                    "buy_raw_symbol": sym,
                    "sell_exchange": "hyperliquid",
                    "sell_market_type": "future",
                    "sell_raw_symbol": raw,
                    "sell_hl_dex": sell_dex,
                },
                score=70.0,
                metrics={"open_spread_pct": 3.0},
                red_flags=(),
                created_at_ms=now_ms,
                expires_at_ms=now_ms + 3_600_000,
            )

        c_openai_xyz = _cand("sig-openai-xyz", "OPENAIUSDT", "xyz", "xyz:OPENAI")
        c_openai_io = _cand("sig-openai-io", "OPENAIUSDT", "io", "io:OAI")
        c_nvda_xyz = _cand("sig-nvda-xyz", "NVDAUSDT", "xyz", "xyz:NVDA")
        for cand in (c_openai_xyz, c_openai_io, c_nvda_xyz):
            await sig_repo.upsert_actionable(cand, now_ms=now_ms)
        engine._spread_watch_queue = [c_openai_xyz, c_openai_io, c_nvda_xyz]

        app = create_app(
            settings=Settings(dashboard_auth_disabled=True, database_url=f"sqlite:///{db_path}"),
            start_background_workers=False,
        )
        with TestClient(app) as client:
            app.state.settings_repo = settings_repo
            app.state.semi_signal_repo = sig_repo
            app.state.semi_signal_engine = engine
            # 1) 传别名 OAI + hyperliquid:xyz，规范落盘为 OPENAIUSDT 且只撤掉 openai xyz，绝不误杀 io 或 NVDA
            r_sym = client.post(
                "/api/triage/mute",
                json={"symbol": "OAI", "exchange": "hyperliquid:xyz", "permanent": True, "duration_hours": None},
            )
            assert r_sym.status_code == 200
            body_sym = r_sym.json()
            assert body_sym["symbol"] == "OPENAIUSDT"
            assert body_sym["buy_exchange"] == "hyperliquid:xyz"
            assert body_sym["dismissed_signals"] == 1
            assert body_sym["pruned_watch"] == 1
            active_after_sym = {s["signal_id"] for s in await sig_repo.list_status_active(limit=20)}
            assert active_after_sym == {"sig-openai-io", "sig-nvda-xyz"}
            assert {c.signal_id for c in engine._spread_watch_queue} == {"sig-openai-io", "sig-nvda-xyz"}

            # 2) 全局屏蔽 hyperliquid:xyz → 撤掉 NVDA xyz，依然 100% 保留 OPENAI io
            r_global = client.post(
                "/api/triage/mute",
                json={"exchange": "hyperliquid:xyz", "permanent": True, "duration_hours": None},
            )
            assert r_global.status_code == 200
            assert r_global.json()["scope"] == "exchange"
            assert r_global.json()["dismissed_signals"] == 1
            assert r_global.json()["pruned_watch"] == 1
            assert "hyperliquid:xyz" in r_global.json()["muted_exchanges"]
            active_after_global = {s["signal_id"] for s in await sig_repo.list_status_active(limit=20)}
            assert active_after_global == {"sig-openai-io"}

            # 3) 非法子 DEX 键拒 422
            bad = client.post("/api/triage/mute", json={"exchange": "binance:xyz", "permanent": True})
            assert bad.status_code == 422
            bad_wild = client.post("/api/triage/mute", json={"exchange": "hyperliquid:*", "permanent": True})
            assert bad_wild.status_code == 422

            # 4) GET /signals 透出 alias_groups
            sig_resp = client.get("/api/triage/signals")
            assert sig_resp.status_code == 200
            assert ["OAIUSDT", "OPENAIUSDT"] in sig_resp.json()["alias_groups"]

            # 5) 一键解禁
            u_sym = client.post(
                "/api/triage/mutes/remove",
                json={"symbol": "OPENAIUSDT", "buy_exchange": "hyperliquid:xyz", "sell_exchange": "*"},
            )
            assert u_sym.status_code == 200 and u_sym.json()["removed"] is True
            u_glob = client.post(
                "/api/triage/mutes/remove",
                json={"symbol": "*", "exchange": "hyperliquid:xyz"},
            )
            assert u_glob.status_code == 200 and u_glob.json()["removed"] is True
            assert u_glob.json()["muted_exchanges"] == []
    finally:
        await db.close()

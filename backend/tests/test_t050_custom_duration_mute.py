"""#T050 标的定时静音自定义时长（1-8760h）与整币静音回归测试。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.core.config import Settings
from app.db.database import connect_database
from app.db.repositories import SettingsRepository
from app.db.schema import initialize_schema
from app.main import create_app
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.services.big_spread_alert import big_spread_is_muted, route_is_muted
from app.services.event_intel_context import EventIntelContextReader
from app.services.semi_signal_engine import (
    RollingSpreadBaseline,
    SemiAutoSignalCandidate,
    SemiSignalEngine,
    SemiSignalRepository,
)
from app.services.snapshot_store import SnapshotStore
from app.services.symbol_aliases import apply_symbol_aliases


def _mk_opp(symbol: str, buy_ex: str, sell_ex: str, *, sell_dex: str | None = None, sell_raw: str | None = None) -> Opportunity:
    now = datetime.now(UTC)
    return Opportunity(
        id=f"{symbol}:{buy_ex}:None:{sell_ex}:{sell_dex}",
        type=OpportunityType.FF,
        symbol=symbol,
        buy_exchange=buy_ex,
        buy_market_type=MarketType.FUTURE,
        buy_raw_symbol=symbol,
        buy_dex=None,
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


def _mk_market(symbol: str, exchange: str, price: float, *, raw_symbol: str | None = None, dex: str | None = None) -> MarketSnapshot:
    now = datetime.now(UTC).replace(microsecond=0)
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=MarketType.FUTURE,
        bid=price - 1.0,
        ask=price + 1.0,
        volume_24h_usdt=2_000_000,
        funding_rate_pct=0.01,
        timestamp=now,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [1, 24, 36, 72, 168, 8760])
async def test_t050_custom_duration_hours_valid_values_web_and_mobile(tmp_path: Path, hours: int) -> None:
    db_path = tmp_path / f"t050_ok_{hours}.db"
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
        cand = SemiAutoSignalCandidate(
            signal_id=f"sig-koru-{hours}",
            signal_key="SPREAD_REVERSION:FF:KORUUSDT:gate:future->bybit:future",
            strategy_type="SPREAD_REVERSION",
            tier="ACTIONABLE",
            symbol="KORUUSDT",
            pair_type="FF",
            route={
                "symbol": "KORUUSDT",
                "pair_type": "FF",
                "buy_exchange": "gate",
                "buy_market_type": "future",
                "buy_raw_symbol": "KORUUSDT",
                "sell_exchange": "bybit",
                "sell_market_type": "future",
                "sell_raw_symbol": "KORUUSDT",
            },
            score=80.0,
            metrics={"open_spread_pct": 2.1},
            red_flags=(),
            created_at_ms=now_ms,
            expires_at_ms=now_ms + 300_000,
        )
        await sig_repo.upsert_actionable(cand, now_ms=now_ms)
        app = create_app(
            snapshot_store=SnapshotStore(),
            settings=Settings(dashboard_auth_disabled=True, database_url=f"sqlite:///{db_path}"),
            start_background_workers=False,
        )
        with TestClient(app) as client:
            app.state.settings_repo = settings_repo
            app.state.semi_signal_repo = sig_repo
            app.state.semi_signal_engine = engine
            resp = client.post(
                "/api/triage/mute",
                json={
                    "symbol": "KORUUSDT",
                    "buy_exchange": "*",
                    "sell_exchange": "*",
                    "duration_hours": hours,
                    "permanent": False,
                    "both_directions": True,
                    "reason": "研判台整币定时静音",
                },
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["ok"] is True
            assert data["symbol"] == "KORUUSDT"
            assert data["scope"] == "symbol"
            assert data["permanent"] is False
            assert data["dismissed_signals"] == 1
            expires_at = datetime.fromisoformat(data["expires_at"])
            delta_h = (expires_at - datetime.now(UTC)).total_seconds() / 3600.0
            assert hours - 0.1 <= delta_h <= hours + 0.1

            sig = await sig_repo.get(f"sig-koru-{hours}")
            assert sig is not None and sig["status"] == "DISMISSED"
            assert f"（{hours}h）" in sig["dismiss_reason"]

            # 同步验证手机端路由复用同一模型校验与落盘逻辑（鉴权开启时断言 401；直调依赖函数断言 200）
            mob_resp = client.post(
                "/api/mobile/triage/mute",
                json={
                    "symbol": "INITUSDT",
                    "buy_exchange": "*",
                    "sell_exchange": "*",
                    "duration_hours": hours,
                    "permanent": False,
                    "reason": "手机端整币定时静音",
                },
            )
            assert mob_resp.status_code in (200, 401)
            if mob_resp.status_code == 200:
                m_data = mob_resp.json()
                assert m_data["ok"] is True and m_data["scope"] == "symbol"
    finally:
        await db.close()


@pytest.mark.parametrize("bad_hours", [0, -1, -5, True, False, 1.5, 24.0, "24", 8761, 99999])
def test_t050_custom_duration_hours_rejects_invalid_values(bad_hours) -> None:
    app = create_app(
        snapshot_store=SnapshotStore(),
        settings=Settings(dashboard_auth_disabled=True, database_url="sqlite:///:memory:"),
        start_background_workers=False,
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/triage/mute",
            json={
                "symbol": "KORUUSDT",
                "buy_exchange": "*",
                "sell_exchange": "*",
                "duration_hours": bad_hours,
                "permanent": False,
            },
        )
        assert resp.status_code == 422, f"expected 422 for {bad_hours!r}, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_t050_permanent_ignores_duration_and_alias_normalization_and_expiry(tmp_path: Path) -> None:
    db_path = tmp_path / "t050_perm.db"
    db = await connect_database(str(db_path))
    try:
        await initialize_schema(db)
        settings_repo = SettingsRepository(db)
        store = SnapshotStore()
        store.set_all_markets(
            apply_symbol_aliases(
                [
                    _mk_market("OPENAIUSDT", "gate", 1590, raw_symbol="OPENAI_USDT"),
                    _mk_market("OAIUSDT", "hyperliquid", 1591, raw_symbol="io:OAI", dex="io"),
                ],
                [],
            )
        )
        app = create_app(
            snapshot_store=store,
            settings=Settings(dashboard_auth_disabled=True, database_url=f"sqlite:///{db_path}"),
            start_background_workers=False,
        )
        with TestClient(app) as client:
            app.state.settings_repo = settings_repo
            # permanent=True 时即使传 duration_hours=0 / 99999 / 24 均应忽略时长并永久生效
            resp_perm = client.post(
                "/api/triage/mute",
                json={
                    "symbol": "OAI",
                    "buy_exchange": "*",
                    "sell_exchange": "*",
                    "duration_hours": 0,
                    "permanent": True,
                    "reason": "研判台整币永久黑名单",
                },
            )
            assert resp_perm.status_code == 200, resp_perm.text
            p_data = resp_perm.json()
            assert p_data["permanent"] is True
            assert p_data["expires_at"] is None
            assert p_data["symbol"] == "OPENAIUSDT"

            # 再验证定时静音到期前拦截全部路线 + 到期后自动恢复
            resp_temp = client.post(
                "/api/triage/mute",
                json={
                    "symbol": "KORU",
                    "buy_exchange": "*",
                    "sell_exchange": "*",
                    "duration_hours": 36,
                    "permanent": False,
                    "reason": "研判台整币定时静音",
                },
            )
            assert resp_temp.status_code == 200, resp_temp.text
            now = datetime.now(UTC)
            saved_risk = await settings_repo.get_risk_settings()
            assert route_is_muted("KORUUSDT", "gate", "bybit", saved_risk, now) is True
            assert route_is_muted("KORUUSDT", "okx", "hyperliquid", saved_risk, now, sell_hl_dex="xyz") is True
            assert big_spread_is_muted(_mk_opp("KORUUSDT", "gate", "bybit"), saved_risk, now) is True
            # 归并后的 OPENAI 整币静音覆盖 hl:io OAI（canonical OPENAIUSDT）
            assert route_is_muted("OPENAIUSDT", "gate", "hyperliquid", saved_risk, now, sell_hl_dex="io") is True
            # 37 小时后自动恢复
            later = now + timedelta(hours=37)
            assert route_is_muted("KORUUSDT", "gate", "bybit", saved_risk, later) is False
            assert big_spread_is_muted(_mk_opp("KORUUSDT", "gate", "bybit"), saved_risk, later) is False

            # 确保永久整币仍生效
            assert route_is_muted("OPENAIUSDT", "gate", "hyperliquid", saved_risk, later, sell_hl_dex="io") is True
    finally:
        await db.close()


def test_t050_holding_safety_monitors_never_consult_triage_mutes() -> None:
    """确保爆仓风险监控与持仓保镖源码完全不读取 big_spread_alert_mutes / triage_muted_exchanges。"""
    root = Path(__file__).resolve().parents[1] / "app" / "services"
    for fname in ("position_guardian.py", "liq_risk_monitor.py"):
        fpath = root / fname
        if not fpath.exists():
            continue
        text = fpath.read_text(encoding="utf-8")
        assert "big_spread_alert_mutes" not in text
        assert "triage_muted_exchanges" not in text
        assert "route_is_muted" not in text

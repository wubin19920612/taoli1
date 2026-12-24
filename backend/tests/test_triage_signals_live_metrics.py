"""#T024 单测：semi_signal_engine 费率上限/费率差透传 与 routes_triage.list_triage_signals 零 I/O 实时快照覆盖。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes_triage import router as triage_router
from app.models.market import MarketSnapshot, MarketType
from app.services.semi_signal_engine import _populate_funding_bounds_and_diff
from app.services.snapshot_store import SnapshotStore


def _make_market(
    *,
    exchange: str,
    symbol: str = "INITUSDT",
    raw_symbol: str = "INITUSDT",
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 1.0,
    ask: float = 1.001,
    funding_rate_pct: float | None = 0.005,
    funding_interval_hours: int | None = 4,
    funding_cap_pct: float | None = 0.005,
    funding_floor_pct: float | None = -0.005,
    premium_index_pct: float | None = 0.0,
    dex: str | None = None,
    timestamp: datetime | None = None,
) -> MarketSnapshot:
    now = timestamp or datetime.now(UTC)
    return MarketSnapshot(
        exchange=exchange,
        market_type=market_type,
        symbol=symbol,
        raw_symbol=raw_symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        bid=bid,
        ask=ask,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        premium_index_pct=premium_index_pct,
        dex=dex,
        timestamp=now,
        book_timestamp=now,
        quote_kind="book",
    )


def _make_app(store: SnapshotStore | None, actionable: list[dict], watch: list[dict] | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(triage_router, prefix="/api")

    class _FakeRepo:
        async def list_recent(self, *, active_only: bool, limit: int, now_ms: int) -> list[dict]:
            return [dict(item) for item in actionable[:limit]]

    app.state.semi_signal_repo = _FakeRepo()
    app.state.semi_signal_engine = SimpleNamespace(watch_queue=[dict(item) for item in (watch or [])])
    app.state.snapshot_store = store
    return app


def test_populate_funding_bounds_and_diff_symmetric_asymmetric_and_spot() -> None:
    m_asym: dict = {}
    _populate_funding_bounds_and_diff(
        m_asym,
        buy_is_spot=False,
        sell_is_spot=False,
        buy_rate=0.005,
        sell_rate=-1.0,
        buy_cap=0.005,
        buy_floor=None,
        sell_cap=0.75,
        sell_floor=-0.5,
    )
    assert m_asym["buy_funding_cap_pct"] == 0.005
    assert m_asym["buy_funding_floor_pct"] == -0.005
    assert m_asym["sell_funding_cap_pct"] == 0.75
    assert m_asym["sell_funding_floor_pct"] == -0.5
    assert m_asym["funding_diff_pct"] == -1.005

    m_spot: dict = {}
    _populate_funding_bounds_and_diff(
        m_spot,
        buy_is_spot=True,
        sell_is_spot=False,
        buy_rate=0.05,
        sell_rate=-0.12,
        buy_cap=2.0,
        buy_floor=-2.0,
        sell_cap=None,
        sell_floor=-1.5,
    )
    assert m_spot["buy_funding_cap_pct"] is None
    assert m_spot["buy_funding_floor_pct"] is None
    assert m_spot["sell_funding_cap_pct"] == 1.5
    assert m_spot["sell_funding_floor_pct"] == -1.5
    assert m_spot["funding_diff_pct"] == -0.12


def test_list_triage_signals_live_snapshot_override_without_mutating_source() -> None:
    now = datetime.now(UTC)
    store = SnapshotStore()
    store.set_all_markets(
        [
            _make_market(
                exchange="binance",
                bid=0.999,
                ask=1.000,
                funding_rate_pct=0.005,
                funding_interval_hours=4,
                funding_cap_pct=0.005,
                funding_floor_pct=-0.005,
                premium_index_pct=0.0,
                timestamp=now,
            ),
            _make_market(
                exchange="okx",
                raw_symbol="INIT-USDT-SWAP",
                bid=1.280,
                ask=1.282,
                funding_rate_pct=-1.0,
                funding_interval_hours=1,
                funding_cap_pct=1.0,
                funding_floor_pct=-1.0,
                premium_index_pct=-11.6699,
                timestamp=now,
            ),
        ]
    )
    orig_sig = {
        "signal_id": "sig-1",
        "signal_key": "k-1",
        "strategy_type": "SPREAD_REVERSION",
        "tier": "ACTIONABLE",
        "symbol": "INITUSDT",
        "pair_type": "FF",
        "route": {
            "symbol": "INITUSDT",
            "pair_type": "FF",
            "buy_exchange": "binance",
            "buy_market_type": "future",
            "buy_raw_symbol": "INITUSDT",
            "sell_exchange": "okx",
            "sell_market_type": "future",
            "sell_raw_symbol": "INIT-USDT-SWAP",
        },
        "metrics": {
            "open_spread_pct": 12.0,
            "close_spread_pct": 12.5,
            "buy_funding_rate_pct": 0.01,
            "sell_funding_rate_pct": -0.2,
            "buy_funding_interval_hours": 8,
            "sell_funding_interval_hours": 8,
            "executable_open_pct": 11.8,
        },
        "red_flags": [],
        "score": 86.0,
        "expires_at_ms": int((now + timedelta(minutes=3)).timestamp() * 1000),
        "created_at_ms": int(now.timestamp() * 1000),
    }
    app = _make_app(store, actionable=[orig_sig])
    client = TestClient(app)
    resp = client.get("/api/triage/signals")
    assert resp.status_code == 200
    metrics = resp.json()["actionable"][0]["metrics"]

    # 实时买卖盘口价差：open = 2*(1.280 - 1.000)/(1.280+1.000)*100; close = 2*(1.282 - 0.999)/(1.282+0.999)*100
    assert abs(metrics["open_spread_pct"] - 24.5614) < 0.001
    assert abs(metrics["close_spread_pct"] - 24.8137) < 0.001
    assert metrics["executable_open_pct"] == 11.8  # 原字段保留不破坏
    assert metrics["buy_premium_pct"] == 0.0
    assert metrics["sell_premium_pct"] == -11.6699
    assert metrics["premium_diff_pct"] == -11.6699
    assert metrics["buy_funding_rate_pct"] == 0.005
    assert metrics["sell_funding_rate_pct"] == -1.0
    assert metrics["funding_diff_pct"] == -1.005
    assert metrics["buy_funding_interval_hours"] == 4
    assert metrics["sell_funding_interval_hours"] == 1
    assert metrics["buy_funding_cap_pct"] == 0.005
    assert metrics["buy_funding_floor_pct"] == -0.005
    assert metrics["sell_funding_cap_pct"] == 1.0
    assert metrics["sell_funding_floor_pct"] == -1.0
    # 确认原字典未被原地污染
    assert orig_sig["metrics"]["open_spread_pct"] == 12.0


def test_list_triage_signals_spot_asymmetric_hl_dex_and_fallback() -> None:
    now = datetime.now(UTC)
    store = SnapshotStore()
    store.set_all_markets(
        [
            _make_market(
                exchange="bybit",
                symbol="ETHUSDT",
                raw_symbol="ETHUSDT",
                market_type=MarketType.SPOT,
                bid=2000.0,
                ask=2000.2,
                funding_rate_pct=None,
                funding_interval_hours=None,
                funding_cap_pct=None,
                funding_floor_pct=None,
                premium_index_pct=None,
                timestamp=now,
            ),
            _make_market(
                exchange="bybit",
                symbol="ETHUSDT",
                raw_symbol="ETHUSDT",
                market_type=MarketType.FUTURE,
                bid=2020.0,
                ask=2020.4,
                funding_rate_pct=-0.47,
                funding_interval_hours=4,
                funding_cap_pct=0.75,
                funding_floor_pct=-0.5,
                premium_index_pct=0.25,
                timestamp=now,
            ),
            # Hyperliquid 仅存在 xyz DEX，绝不能被 main DEX 路线误配
            _make_market(
                exchange="hyperliquid",
                symbol="SOLUSDT",
                raw_symbol="xyz:SOL",
                market_type=MarketType.FUTURE,
                bid=150.0,
                ask=150.1,
                funding_rate_pct=0.9,
                funding_interval_hours=1,
                funding_cap_pct=4.0,
                funding_floor_pct=-4.0,
                premium_index_pct=2.5,
                dex="xyz",
                timestamp=now,
            ),
        ]
    )
    sf_sig = {
        "signal_id": "sig-sf",
        "signal_key": "k-sf",
        "strategy_type": "FUNDING_CARRY",
        "symbol": "ETHUSDT",
        "pair_type": "SF",
        "route": {
            "symbol": "ETHUSDT",
            "pair_type": "SF",
            "buy_exchange": "bybit",
            "buy_market_type": "spot",
            "buy_raw_symbol": "ETHUSDT",
            "sell_exchange": "bybit",
            "sell_market_type": "future",
            "sell_raw_symbol": "ETHUSDT",
        },
        "metrics": {
            "open_spread_pct": 0.5,
            "close_spread_pct": 0.55,
            "buy_funding_rate_pct": 0.01,
            "buy_premium_pct": 0.1,
        },
        "red_flags": [],
        "score": 70.0,
        "expires_at_ms": int((now + timedelta(minutes=2)).timestamp() * 1000),
        "created_at_ms": int(now.timestamp() * 1000),
    }
    hl_missing_sig = {
        "signal_id": "sig-hl",
        "signal_key": "k-hl",
        "strategy_type": "SPREAD_REVERSION",
        "symbol": "SOLUSDT",
        "pair_type": "FF",
        "route": {
            "symbol": "SOLUSDT",
            "pair_type": "FF",
            "buy_exchange": "hyperliquid",
            "buy_market_type": "future",
            "buy_raw_symbol": "SOL",
            "buy_hl_dex": "main",
            "sell_exchange": "binance",
            "sell_market_type": "future",
            "sell_raw_symbol": "SOLUSDT",
        },
        "metrics": {
            "open_spread_pct": 1.23,
            "close_spread_pct": 1.33,
            "buy_funding_rate_pct": 0.02,
            "sell_funding_rate_pct": 0.05,
            "buy_premium_pct": -0.1,
            "sell_premium_pct": 0.2,
        },
        "red_flags": [],
        "score": 60.0,
        "expires_at_ms": int((now + timedelta(minutes=2)).timestamp() * 1000),
        "created_at_ms": int(now.timestamp() * 1000),
    }
    # 过期快照也不得覆盖原 metrics
    stale_store = SnapshotStore()
    stale_ts = now - timedelta(seconds=300)
    stale_store.set_all_markets(
        [
            _make_market(exchange="binance", raw_symbol="STALEUSDT", symbol="STALEUSDT", funding_rate_pct=9.9, timestamp=stale_ts),
            _make_market(exchange="okx", raw_symbol="STALE-USDT-SWAP", symbol="STALEUSDT", funding_rate_pct=-9.9, timestamp=stale_ts),
        ]
    )
    stale_sig = {
        "signal_id": "sig-stale",
        "signal_key": "k-stale",
        "strategy_type": "SPREAD_REVERSION",
        "symbol": "STALEUSDT",
        "pair_type": "FF",
        "route": {
            "symbol": "STALEUSDT",
            "pair_type": "FF",
            "buy_exchange": "binance",
            "buy_market_type": "future",
            "buy_raw_symbol": "STALEUSDT",
            "sell_exchange": "okx",
            "sell_market_type": "future",
            "sell_raw_symbol": "STALE-USDT-SWAP",
        },
        "metrics": {
            "open_spread_pct": 2.0,
            "close_spread_pct": 2.1,
            "buy_funding_rate_pct": 0.01,
            "sell_funding_rate_pct": 0.03,
        },
        "red_flags": [],
        "score": 55.0,
        "expires_at_ms": int((now + timedelta(minutes=2)).timestamp() * 1000),
        "created_at_ms": int(now.timestamp() * 1000),
    }

    client = TestClient(_make_app(store, actionable=[sf_sig], watch=[hl_missing_sig]))
    data = client.get("/api/triage/signals").json()
    sf_m = data["actionable"][0]["metrics"]
    assert sf_m["buy_premium_pct"] is None
    assert sf_m["premium_diff_pct"] is None
    assert sf_m["buy_funding_rate_pct"] is None
    assert sf_m["buy_funding_cap_pct"] is None
    assert sf_m["sell_funding_rate_pct"] == -0.47
    assert sf_m["sell_funding_cap_pct"] == 0.75
    assert sf_m["sell_funding_floor_pct"] == -0.5
    assert sf_m["funding_diff_pct"] == -0.47  # (-0.47) - 0.0

    hl_m = data["watch"][0]["metrics"]
    assert hl_m["open_spread_pct"] == 1.23  # 未误配 xyz:SOL
    assert hl_m["buy_funding_rate_pct"] == 0.02
    assert hl_m["funding_diff_pct"] == 0.03
    assert hl_m["premium_diff_pct"] == 0.3

    stale_client = TestClient(_make_app(stale_store, actionable=[stale_sig]))
    st_m = stale_client.get("/api/triage/signals").json()["actionable"][0]["metrics"]
    assert st_m["open_spread_pct"] == 2.0
    assert st_m["buy_funding_rate_pct"] == 0.01
    assert st_m["funding_diff_pct"] == 0.02

    # 单腿新鲜 + 对手腿缺失：严禁把新腿费率/溢价与旧腿跨时刻相减
    half_store = SnapshotStore()
    half_store.set_all_markets(
        [
            _make_market(
                exchange="binance",
                raw_symbol="HALFUSDT",
                symbol="HALFUSDT",
                funding_rate_pct=0.88,
                premium_index_pct=3.3,
                timestamp=now,
            ),
        ]
    )
    half_sig = {
        "signal_id": "sig-half",
        "signal_key": "k-half",
        "strategy_type": "SPREAD_REVERSION",
        "symbol": "HALFUSDT",
        "pair_type": "FF",
        "route": {
            "symbol": "HALFUSDT",
            "pair_type": "FF",
            "buy_exchange": "binance",
            "buy_market_type": "future",
            "buy_raw_symbol": "HALFUSDT",
            "sell_exchange": "okx",
            "sell_market_type": "future",
            "sell_raw_symbol": "HALF-USDT-SWAP",
        },
        "metrics": {
            "open_spread_pct": 1.5,
            "close_spread_pct": 1.6,
            "buy_funding_rate_pct": 0.01,
            "sell_funding_rate_pct": 0.04,
            "buy_premium_pct": -0.2,
            "sell_premium_pct": 0.1,
        },
        "red_flags": [],
        "score": 50.0,
        "expires_at_ms": int((now + timedelta(minutes=2)).timestamp() * 1000),
        "created_at_ms": int(now.timestamp() * 1000),
    }
    half_m = TestClient(_make_app(half_store, actionable=[half_sig])).get("/api/triage/signals").json()["actionable"][0]["metrics"]
    assert half_m["buy_funding_rate_pct"] == 0.01
    assert half_m["buy_premium_pct"] == -0.2
    assert half_m["funding_diff_pct"] == 0.03
    assert half_m["premium_diff_pct"] == 0.3

    # 脏字段 route.buy_raw_symbol=123 与 route.buy_hl_dex={}：单条 fail-open 不得导致整接口 500
    dirty_sig = {
        "signal_id": "sig-dirty",
        "signal_key": "k-dirty",
        "strategy_type": "SPREAD_REVERSION",
        "symbol": "DIRTYUSDT",
        "pair_type": "FF",
        "route": {
            "symbol": "DIRTYUSDT",
            "pair_type": "FF",
            "buy_exchange": "hyperliquid",
            "buy_market_type": "future",
            "buy_raw_symbol": 123,
            "buy_hl_dex": {},
            "sell_exchange": "binance",
            "sell_market_type": "future",
            "sell_raw_symbol": "DIRTYUSDT",
        },
        "metrics": {"open_spread_pct": 1.1},
        "red_flags": [],
        "score": 40.0,
        "expires_at_ms": int((now + timedelta(minutes=2)).timestamp() * 1000),
        "created_at_ms": int(now.timestamp() * 1000),
    }
    dirty_resp = TestClient(_make_app(store, actionable=[dirty_sig, sf_sig])).get("/api/triage/signals")
    assert dirty_resp.status_code == 200
    assert dirty_resp.json()["actionable"][0]["metrics"]["open_spread_pct"] == 1.1
    assert dirty_resp.json()["actionable"][1]["metrics"]["funding_diff_pct"] == -0.47

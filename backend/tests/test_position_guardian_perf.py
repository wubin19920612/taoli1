"""G4：性能、零额外 I/O、HL 零额外权重与 cache_census 全 7 容器登记验收测试。"""
from __future__ import annotations

from datetime import UTC, datetime
import statistics
import time
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.main import create_app
from app.models.index_component import IndexComponent, IndexComponentSnapshot
from app.models.market import MarketSnapshot, MarketType
from app.models.position_guardian import WebAstroGuardianBadge
from app.runtime import cache_census
from app.services.arb_sentinel import ArbSentinelService
from app.services.index_components import MultiIndexComponentProvider
from app.services.position_guardian import PositionGuardianService, StoredGuardianReport
from app.services.shared_constituent_sampler import SharedConstituentSampler
from app.services.snapshot_store import SnapshotStore
from app.services.web_astro_cards import WebAstroCardService


class _CountingCompProvider:
    def __init__(self, exchange: str) -> None:
        self.exchange = exchange
        self.calls: list[str] = []

    async def fetch_market_component(self, market: MarketSnapshot) -> IndexComponentSnapshot:
        self.calls.append(market.raw_symbol)
        return IndexComponentSnapshot.from_components(
            exchange=self.exchange,
            symbol=market.symbol,
            components=[
                IndexComponent(source="binance", symbol=market.symbol, weight=0.5),
                IndexComponent(source="okx", symbol=market.symbol, weight=0.5),
            ],
            source=f"{self.exchange}-test",
            observed_at=datetime.now(UTC),
        )


@pytest.mark.asyncio
async def test_g4_cache_census_all_7_containers_registered_and_non_missing(tmp_path) -> None:
    """所有 7 个新增有界容器全部登记在 cache_census.SERVICE_PATHS 且 app 启动后零 missing。"""
    expected_paths = (
        "position_guardian._reports_by_card_id",
        "position_guardian._alert_states",
        "position_guardian._ann_by_base",
        "position_guardian._active_safe_closes",
        "position_guardian._prev_anchor_state",
        "shared_constituent_sampler._cache",
        "shared_constituent_sampler._neg_cache",
    )
    for path in expected_paths:
        assert path in cache_census.SERVICE_PATHS

    app = create_app(
        settings=Settings(
            dashboard_auth_disabled=True,
            database_url=f"sqlite:///{tmp_path / 'census.db'}",
        ),
        start_background_workers=False,
    )
    async with app.router.lifespan_context(app):
        targets = cache_census.build_census_targets(app.state)
        result = cache_census.run_census(targets)
        by_name = {row["name"]: row for row in result["cache_census"]}
        for path in expected_paths:
            assert path in by_name
            assert by_name[path].get("missing") is not True


@pytest.mark.asyncio
async def test_g4_hl_and_spot_zero_http_weight_and_arb_sentinel_reuse() -> None:
    """HL/HIP-3 腿与现货腿 0 次 HTTP；ArbSentinel <=60s 成分优先复用 0 次额外 HTTP；单拍上限 6 腿。"""
    bn_prov = _CountingCompProvider("binance")
    gate_prov = _CountingCompProvider("gate")
    hl_prov = _CountingCompProvider("hyperliquid")

    mono = [5000.0]
    sentinel = ArbSentinelService(
        store=SnapshotStore(),
        settings_repo=SimpleNamespace(),  # type: ignore[arg-type]
        mono_fn=lambda: mono[0],
    )
    from app.services.arb_sentinel import SymbolSentinelState

    st = SymbolSentinelState(symbol="INIT")
    st.latest_constituents["binance"] = {"binance_future": 100.0}
    st.latest_constituents_mono["binance"] = mono[0] - 10.0  # 10s 前，<=60s 应直接复用
    sentinel._states["INIT"] = st

    sampler = SharedConstituentSampler(
        index_component_provider=MultiIndexComponentProvider([bn_prov, gate_prov, hl_prov]),
        arb_sentinel_service=sentinel,
        mono_fn=lambda: mono[0],
    )

    now = datetime.now(UTC)

    def _m(ex: str, sym: str, mt: MarketType = MarketType.FUTURE, dex: str | None = None):
        return MarketSnapshot(
            exchange=ex,
            symbol=sym,
            base=sym.removesuffix("USDT"),
            quote="USDT",
            market_type=mt,
            bid=1.0,
            ask=1.01,
            timestamp=now,
            raw_symbol=sym,
            dex=dex,
        )

    reqs = [
        ("gc-binance", "INITUSDT", MarketType.FUTURE, None, "INITUSDT", _m("binance", "INITUSDT")),  # ArbSentinel 复用
        ("hyperliquid", "INITUSDT", MarketType.FUTURE, "main", "INITUSDT", _m("hyperliquid", "INITUSDT")),  # HL 豁免
        ("hyperliquid", "NVDA", MarketType.FUTURE, "xyz", "xyz:NVDA", _m("hyperliquid", "NVDA", dex="xyz")),  # HIP-3 豁免
        ("binance", "INITUSDT", MarketType.SPOT, None, "INITUSDT", _m("binance", "INITUSDT", MarketType.SPOT)),  # 现货豁免
        # 8 个新币腿测试单拍最多补拉 6 腿配额
        *[
            ("gate", f"COIN{i}USDT", MarketType.FUTURE, None, f"COIN{i}USDT", _m("gate", f"COIN{i}USDT"))
            for i in range(8)
        ],
    ]
    profiles = await sampler.resolve_legs_batch(reqs)
    assert profiles[0].status == "ok" and profiles[0].source_origin == "arb_sentinel"
    assert profiles[1].status == "exempt_hl"
    assert profiles[2].status == "exempt_hl"
    assert profiles[3].status == "exempt_spot"
    assert bn_prov.calls == []  # 100% 复用了 ArbSentinel，0 次补拉
    assert hl_prov.calls == []  # HL 严格 0 次请求
    assert len(gate_prov.calls) == 6  # 单拍最多补拉 6 腿


@pytest.mark.asyncio
async def test_g4_65_cards_hot_path_sub_1ms_and_guardian_tick_under_150ms() -> None:
    """65 卡热路径挂 guardian 胶囊 p95 < 1ms（0 I/O）；Guardian 单拍（20 持仓卡 / 65 总卡）CPU p95 < 150ms。"""
    db = await connect_database(":memory:", uri=False)
    try:
        await initialize_schema(db)
        now = datetime.now(UTC)
        pairs: list[dict] = []
        markets: list[MarketSnapshot] = []
        for i in range(65):
            sym = f"TOK{i}USDT"
            is_hold = i < 20
            pairs.append(
                {
                    "id": f"card-{i}",
                    "name": f"TOK{i}",
                    "type": "FF",
                    "buyEx": "gc-binance",
                    "sellEx": "gc-gate",
                    "status": True,
                    "disableOpen": False,
                    "disableClose": False,
                    "openPosition": "0.02",
                    "closePosition": "0.002",
                    "maxTradeUSDT": "5000",
                    "leverage": "3",
                    "aExPosition": "1000" if is_hold else "0",
                    "bExPosition": "1000" if is_hold else "0",
                    "avgOpenAExPrice": "1.0",
                    "avgOpenBExPrice": "1.01",
                }
            )
            markets.append(
                MarketSnapshot(
                    exchange="binance", symbol=sym, base=f"TOK{i}", quote="USDT",
                    market_type=MarketType.FUTURE, bid=1.0, ask=1.001, mark_price=1.0, index_price=1.0,
                    funding_rate_pct=0.01, funding_interval_hours=4, timestamp=now, raw_symbol=sym,
                )
            )
            markets.append(
                MarketSnapshot(
                    exchange="gate", symbol=sym, base=f"TOK{i}", quote="USDT",
                    market_type=MarketType.FUTURE, bid=1.02, ask=1.021, mark_price=1.02, index_price=1.02,
                    funding_rate_pct=-0.02, funding_interval_hours=4, timestamp=now, raw_symbol=sym,
                )
            )

        store = SnapshotStore()
        store.set_all_markets(markets)
        store.set_markets(markets)

        class _FastClient:
            config = SimpleNamespace(configured=True)
            _pairs_cache = pairs
            _pairs_readonly_cache = tuple(pairs)
            _pairs_cached_at = time.monotonic()

            async def list_pairs_cached_readonly(self):
                return self._pairs_readonly_cache

            async def list_pairs_cached(self):
                return self._pairs_cache

        state = SimpleNamespace(
            db=db,
            settings=Settings(dashboard_auth_disabled=True),
            snapshot_store=store,
            astro_client=_FastClient(),
            position_guardian=None,
            web_astro_card_service=None,
        )
        web_svc = WebAstroCardService(db, state)
        await web_svc.initialize()
        state.web_astro_card_service = web_svc

        sampler = SharedConstituentSampler(
            index_component_provider=MultiIndexComponentProvider(
                [_CountingCompProvider("binance"), _CountingCompProvider("gate")]
            )
        )
        guardian = PositionGuardianService(
            app_state=state,
            shared_constituent_sampler=sampler,
            enabled=True,
            push_enabled=False,
        )
        state.position_guardian = guardian

        # 预热 + 连续测 10 拍 Guardian CPU 耗时
        await guardian.run_once()
        tick_ms: list[float] = []
        for _ in range(10):
            t0 = time.perf_counter()
            await guardian.run_once()
            tick_ms.append((time.perf_counter() - t0) * 1000.0)
        tick_ms.sort()
        p95_tick = tick_ms[int(len(tick_ms) * 0.95) - 1]
        assert len(guardian._reports_by_card_id) == 20
        assert p95_tick < 150.0, f"Guardian tick p95={p95_tick:.2f}ms >= 150ms"

        # 65 卡热路径仅测 badge 挂载增量（O(1) 零 I/O，p95 < 1ms）
        card_ids = [f"card-{i}" for i in range(65)]
        attach_ms: list[float] = []
        for _ in range(30):
            t0 = time.perf_counter()
            badges = [guardian.get_badge(cid) for cid in card_ids]
            attach_ms.append((time.perf_counter() - t0) * 1000.0)
            assert sum(1 for b in badges if b is not None) == 20
        attach_ms.sort()
        p95_attach = attach_ms[int(len(attach_ms) * 0.95) - 1]
        assert p95_attach < 1.0, f"65-card guardian badge attach p95={p95_attach:.3f}ms >= 1ms"
    finally:
        await db.close()

"""#T031（5 所实时指数成分与单位影响拆解）+ #T032（Astro 卡片时间感知与单调包络）专项回归单测。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.mobile_index_components import MobileIndexComponentCache
from app.api.routes_triage import router as triage_router
from app.db.schema import initialize_schema
from app.models.index_component import IndexComponent, IndexComponentSnapshot
from app.models.market import MarketSnapshot, MarketType
from app.runtime.cache_census import SERVICE_PATHS
from app.services.web_astro_cards import WebAstroCardService


def _mkt(
    exchange: str,
    symbol: str,
    *,
    market_type: MarketType = MarketType.FUTURE,
    raw_symbol: str | None = None,
    bid: float = 0.90,
    ask: float = 0.90,
    index_price: float | None = 0.90,
    ts: datetime | None = None,
    alias_orig: str | None = None,
    alias_mult: float = 1.0,
) -> MarketSnapshot:
    now = ts or datetime.now(UTC)
    return MarketSnapshot(
        exchange=exchange,
        market_type=market_type,
        symbol=symbol,
        raw_symbol=raw_symbol or symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        bid=bid,
        ask=ask,
        mark_price=(bid + ask) / 2,
        index_price=index_price,
        timestamp=now,
        symbol_alias_original_symbol=alias_orig,
        symbol_alias_price_multiplier=alias_mult,
    )


class _FakeStore:
    def __init__(self, markets: list[MarketSnapshot]) -> None:
        self._markets = markets

    def get_instrument_symbol_index(self):
        idx: dict[str, tuple[MarketSnapshot, ...]] = {}
        for m in self._markets:
            idx.setdefault(m.symbol.upper(), ())
            idx[m.symbol.upper()] = (*idx[m.symbol.upper()], m)
        return idx

    def get_all_markets(self):
        return list(self._markets)


class _FakeProvider:
    def __init__(self, exchange: str, snapshot: IndexComponentSnapshot | None) -> None:
        self.exchange = exchange
        self._snapshot = snapshot
        self.calls = 0

    async def fetch_market_component(self, market: MarketSnapshot) -> IndexComponentSnapshot | None:
        self.calls += 1
        return self._snapshot


class _FakeMultiProvider:
    def __init__(self, providers: list[_FakeProvider]) -> None:
        self.providers = providers


class _FakeRepo:
    def __init__(self, snaps: list[IndexComponentSnapshot] | None = None) -> None:
        self._snaps = snaps or []

    async def list_snapshots_exact(self, symbols: list[str]) -> list[IndexComponentSnapshot]:
        return list(self._snaps)

    async def list_changes_exact(self, symbols: list[str], *, since_iso: str, limit: int):
        return []


def test_t031_live_impact_clamping_zero_div_and_dynamic_divergence():
    now = datetime.now(UTC)
    # 构造 BTWUSDT 实盘形态：BN 偏现货(70%/30%)，Gate 偏永续(20%/80%)且有压低/托高与 0% 剔除源
    markets = [
        _mkt("binance", "BTWUSDT", bid=0.8829, ask=0.8829, index_price=0.9215, ts=now),
        _mkt("gate", "BTWUSDT", bid=0.8384, ask=0.8384, index_price=0.8762, ts=now),
        _mkt("gate", "BTWUSDT", market_type=MarketType.SPOT, bid=0.9320, ask=0.9320, index_price=None, ts=now),
        _mkt("bybit", "BTWUSDT", bid=0.9323, ask=0.9323, index_price=0.9323, ts=now),
    ]
    bn_snap = IndexComponentSnapshot.from_components(
        exchange="binance",
        symbol="BTWUSDT",
        source="binance-fapi-constituents",
        observed_at=now,
        index_price=0.9215,
        components=[
            IndexComponent(source="binance_alpha", symbol="BTWUSDT", weight=0.30, price=0.9268),
            IndexComponent(source="binance_futures", symbol="BTWUSDT", weight=0.30, price=0.8829),
            IndexComponent(source="bitget", symbol="BTWUSDT", weight=0.20, price=0.9332),
            IndexComponent(source="gate", symbol="BTWUSDT", weight=0.20, price=0.9307),
        ],
    )
    gate_snap = IndexComponentSnapshot.from_components(
        exchange="gate",
        symbol="BTWUSDT",
        source="gate-index-constituents",
        observed_at=now,
        index_price=0.8762,
        components=[
            IndexComponent(source="gate_future", symbol="BTWUSDT_PERP", weight=0.35, price=0.8669),
            IndexComponent(source="okx_future", symbol="BTWUSDT_PERP", weight=0.35, price=0.8744),
            IndexComponent(source="binance_future", symbol="BTWUSDT_PERP", weight=0.10, price=0.8846),
            IndexComponent(source="gate", symbol="BTWUSDT", weight=0.10, price=0.9023),
            IndexComponent(source="mexc", symbol="BTWUSDT", weight=0.0, price=0.9400),
            # 缺价正权重成分：验证分母仅按有价正权重归一化
            IndexComponent(source="kucoin", symbol="BTWUSDT", weight=0.10, price=None),
        ],
    )
    # 单源 100% LPP：防除零
    bybit_lpp = IndexComponentSnapshot.from_components(
        exchange="bybit",
        symbol="BTWUSDT",
        source="bybit-index-price-components",
        observed_at=now,
        index_price=0.9323,
        components=[
            IndexComponent(source="bybit_future", symbol="BTWUSDT_PERP", weight=1.0, price=0.9323),
        ],
    )
    state = SimpleNamespace(
        snapshot_store=_FakeStore(markets),
        index_component_repo=_FakeRepo(),
        index_component_provider=_FakeMultiProvider(
            [_FakeProvider("binance", bn_snap), _FakeProvider("gate", gate_snap), _FakeProvider("bybit", bybit_lpp)]
        ),
    )
    cache = MobileIndexComponentCache()

    async def _run():
        res_a = await cache.get(
            state,
            session_hash="s1",
            symbol="BTWUSDT",
            buy_exchange="gate",
            sell_exchange="binance",
            refresh=False,
            live_prices=True,
        )
        # 切换路线复用同一币种缓存，验证 divergence_summary 不串台
        res_b = await cache.get(
            state,
            session_hash="s2",
            symbol="BTWUSDT",
            buy_exchange="binance",
            sell_exchange="bybit",
            refresh=False,
            live_prices=True,
        )
        return res_a, res_b

    res_a, res_b = asyncio.run(_run())
    assert res_a.source_mode == "live"
    assert res_a.divergence_summary is not None
    assert res_a.divergence_summary.buy_exchange == "gate"
    assert res_a.divergence_summary.sell_exchange == "binance"
    assert res_a.divergence_summary.diff_pct is not None and res_a.divergence_summary.diff_pct > 4.0
    assert "钳位" not in res_a.divergence_summary.note

    assert res_b.divergence_summary is not None
    assert res_b.divergence_summary.buy_exchange == "binance"
    assert res_b.divergence_summary.sell_exchange == "bybit"
    assert res_b.divergence_summary.diff_pct != res_a.divergence_summary.diff_pct

    by_ex = {s.exchange: s for s in res_a.snapshots}
    # BN: binance_futures 应被识别为 perp (30%)，其余 3 个现货 (70%)
    assert abs((by_ex["binance"].spot_weight_pct or 0) - 70.0) < 0.01
    assert abs((by_ex["binance"].perp_weight_pct or 0) - 30.0) < 0.01
    # BN contrib 之和应严格接近 0
    bn_contrib_sum = sum(c.contrib_pct or 0 for c in by_ex["binance"].components)
    assert abs(bn_contrib_sum) < 0.05

    # Gate: 压低与托高文案校验 + 0% 源恢复冲击 + 缺价正权重不影响有价子集 sum(contrib)=0
    gate_comps = {c.source: c for c in by_ex["gate"].components}
    assert gate_comps["gate"].clamped_label == "被压低"
    assert gate_comps["gate_future"].clamped_label == "被托高"
    assert gate_comps["mexc"].restore_impact_pct is not None and gate_comps["mexc"].restore_impact_pct > 0
    assert gate_comps["kucoin"].dev_pct is None
    assert gate_comps["kucoin"].contrib_pct is None
    gate_contrib_sum = sum(c.contrib_pct or 0 for c in by_ex["gate"].components if c.contrib_pct is not None)
    assert abs(gate_contrib_sum) < 0.05
    # 严禁出现「钳位」
    assert "钳位" not in res_a.model_dump_json()

    # Bybit 单源 100% 不除零
    bybit_c = by_ex["bybit"].components[0]
    assert bybit_c.drop_impact_pct is None
    assert bybit_c.kind == "perp"


def test_t031_1000x_alias_and_stale_db_no_false_clamp():
    now = datetime.now(UTC)
    stale_ts = now - timedelta(hours=2)
    markets = [
        _mkt(
            "binance",
            "PEPEUSDT",
            raw_symbol="1000PEPEUSDT",
            bid=0.0000100,
            ask=0.0000100,
            index_price=0.0000100,
            ts=now,
        ),
        _mkt(
            "binance",
            "PEPEUSDT",
            market_type=MarketType.SPOT,
            raw_symbol="PEPEUSDT",
            bid=0.0000100,
            ask=0.0000100,
            index_price=None,
            ts=now,
        ),
    ]
    # 1000PEPE 成分接口返回 1000x 价格 0.0100，归一 1x 后应为 0.0000100，不误报被托高
    bn_snap = IndexComponentSnapshot.from_components(
        exchange="binance",
        symbol="1000PEPEUSDT",
        source="binance-fapi-constituents",
        observed_at=now,
        index_price=0.0100,
        components=[IndexComponent(source="binance", symbol="PEPEUSDT", weight=1.0, price=0.0100)],
    )
    stale_db_snap = IndexComponentSnapshot.from_components(
        exchange="okx",
        symbol="PEPEUSDT",
        source="okx-index-components",
        observed_at=stale_ts,
        index_price=0.0000100,
        components=[IndexComponent(source="binance", symbol="PEPEUSDT", weight=1.0, price=0.0000500)],
    )
    state = SimpleNamespace(
        snapshot_store=_FakeStore(markets),
        index_component_repo=_FakeRepo([stale_db_snap]),
        index_component_provider=_FakeMultiProvider([_FakeProvider("binance", bn_snap)]),
    )
    cache = MobileIndexComponentCache()
    res = asyncio.run(
        cache.get(state, session_hash="s1", symbol="PEPEUSDT", live_prices=False)
    )
    by_ex = {s.exchange: s for s in res.snapshots}
    bn_comp = by_ex["binance"].components[0]
    assert bn_comp.price_1x is not None and abs(bn_comp.price_1x - 0.00001) < 1e-9
    assert bn_comp.clamped_label is None
    # 陈旧 DB 快照严禁做截断比对
    assert by_ex["okx"].components[0].clamped_label is None


def test_t031_web_route_works_without_auth_session_hash():
    now = datetime.now(UTC)
    app = FastAPI()
    app.include_router(triage_router, prefix="/api")
    app.state.snapshot_store = _FakeStore(
        [_mkt("binance", "BTWUSDT", bid=0.9, ask=0.9, index_price=0.9, ts=now)]
    )
    app.state.index_component_repo = _FakeRepo()
    app.state.index_component_provider = _FakeMultiProvider(
        [
            _FakeProvider(
                "binance",
                IndexComponentSnapshot.from_components(
                    exchange="binance",
                    symbol="BTWUSDT",
                    source="binance-fapi-constituents",
                    observed_at=now,
                    index_price=0.9,
                    components=[IndexComponent(source="binance", symbol="BTWUSDT", weight=1.0, price=0.9)],
                ),
            )
        ]
    )
    client = TestClient(app)
    resp = client.get("/api/triage/index-components?symbol=BTWUSDT&buy_exchange=binance&sell_exchange=gate")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "BTWUSDT"
    assert body["snapshots"][0]["spot_weight_pct"] == 100.0


def test_t032_cold_bootstrap_empty_account_envelope_and_ops_filtering():
    assert "web_astro_card_service._seen_times" in SERVICE_PATHS

    async def _run():
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await initialize_schema(db)
        now_ms = int(datetime.now(UTC).timestamp() * 1000)

        def _pair(cid: str, sym: str) -> dict:
            return {
                "id": cid,
                "name": f"{sym}-{sym}",
                "type": "FF",
                "buyEx": "okx",
                "sellEx": "bitget",
                "status": False,
                "disableOpen": True,
                "disableClose": False,
                "openPosition": "1.0",
                "closePosition": "0.1",
                "aExPosition": "0",
                "bExPosition": "0",
            }

        class _FakeClient:
            def __init__(self, pairs: list[dict]) -> None:
                self.config = SimpleNamespace(configured=True)
                self._pairs = pairs

            async def list_pairs_cached_readonly(self):
                return list(self._pairs)

            async def list_pairs_cached(self):
                return list(self._pairs)

        settings = SimpleNamespace(
            web_astro_est_mmr_pct=1.0,
            web_astro_card_control_enabled=False,
            astro_dry_run_only=False,
            web_astro_allow_enable_live=False,
            web_astro_allow_delete_card=False,
            web_astro_allow_safe_close=False,
            web_astro_safe_close_max_buffer_pct=3.0,
            effective_web_astro_max_leverage=10,
            web_astro_large_cap_usdt=1000.0,
        )
        app_state = SimpleNamespace(
            settings=settings,
            astro_client=_FakeClient([_pair(f"c{i}", f"TOK{i}") for i in range(6)]),
            snapshot_store=None,
            astro_card_attempt_repo=None,
        )
        svc = WebAstroCardService(db, app_state)
        await svc.initialize()

        # 1) 冷基线 6 张存量卡：均标 is_bootstrap=1，不伪造 created_at_ms / last_touched_at_ms
        resp1, _, _ = await svc.list_cards_with_versions()
        assert all(c.created_at_ms is None for c in resp1.cards)
        assert all(c.last_touched_at_ms is None for c in resp1.cards)
        assert all(c.sort_created_key_ms is None for c in resp1.cards)

        # 2) idx=4 老卡发生 confirmed 改参操作 + idx=1 老卡发生 failed 操作（应被过滤）
        edit_ts = now_ms + 5000
        await db.execute(
            """
            INSERT INTO astro_card_ops(
              id, idempotency_key, created_at_ms, updated_at_ms, source, card_id, card_name,
              pair_type, kind, status
            ) VALUES (?, ?, ?, ?, 'web', 'c4', 'TOK4-TOK4', 'FF', 'params', 'confirmed'),
                     (?, ?, ?, ?, 'web', 'c1', 'TOK1-TOK1', 'FF', 'params', 'failed')
            """,
            ("op1", "k1", edit_ts, edit_ts, "op2", "k2", edit_ts + 1000, edit_ts + 1000),
        )
        await db.commit()
        svc.invalidate_time_meta_cache()
        resp2, _, _ = await svc.list_cards_with_versions()
        by_id = {c.id: c for c in resp2.cards}
        assert by_id["c4"].last_touched_at_ms == edit_ts
        assert by_id["c4"].last_touch_kind == "params"
        assert by_id["c4"].created_at_ms is None
        # failed 操作不污染 c1
        assert by_id["c1"].last_touched_at_ms is None
        # 单调包络严禁混入 last_touched_at_ms：c0..c3 不被 c4 抬高
        for old_i in ("c0", "c1", "c2", "c3"):
            assert by_id[old_i].sort_created_key_ms is None

        # 3) 运行期 Astro 原生新加卡插入 idx=0 -> is_bootstrap=0，自动标 seen 且位于最前
        app_state.astro_client._pairs = [_pair("c_native", "NEWN"), *app_state.astro_client._pairs]
        resp3, _, _ = await svc.list_cards_with_versions()
        c_native = next(c for c in resp3.cards if c.id == "c_native")
        assert c_native.created_at_ms is not None
        assert c_native.last_touch_kind == "seen"

        # 4) 验证重启空窗包络：若 c_gap 排在 c_known(draft CREATE_PAUSED) 前面，则 c_gap.sort_created_key_ms >= c_known.created_at_ms
        draft_ts = now_ms + 20_000
        await db.execute(
            """
            INSERT INTO astro_drafts(
              draft_id, source, route_key, pair_name, pair_type, expected_action, expected_card_id,
              plan_json, authoritative_pair_json, status, created_at_ms, expires_at_ms, confirmed_at_ms, updated_at_ms
            ) VALUES ('d1', 'web_session', 'rk', 'TOK2-TOK2', 'FF', 'CREATE_PAUSED', 'c2',
                      '{}', '{}', 'confirmed', ?, ?, ?, ?)
            """,
            (draft_ts, draft_ts + 60_000, draft_ts, draft_ts),
        )
        await db.commit()
        svc.invalidate_time_meta_cache()
        resp4, _, _ = await svc.list_cards_with_versions()
        by_id4 = {c.id: c for c in resp4.cards}
        assert by_id4["c2"].created_at_ms == draft_ts
        assert by_id4["c0"].created_at_ms is None  # 不伪造展示时间
        assert by_id4["c0"].sort_created_key_ms == draft_ts  # 仅排序包络保序

        # 5) 空账号冷启动 -> 哨兵依然落盘，之后第 1 张新建卡必标 is_bootstrap=0
        db2 = await aiosqlite.connect(":memory:")
        db2.row_factory = aiosqlite.Row
        await initialize_schema(db2)
        state2 = SimpleNamespace(
            settings=settings,
            astro_client=_FakeClient([]),
            snapshot_store=None,
            astro_card_attempt_repo=None,
        )
        svc2 = WebAstroCardService(db2, state2)
        await svc2.initialize()
        await svc2.list_cards_with_versions()
        state2.astro_client._pairs = [_pair("first_real", "FIRST")]
        resp_empty_then_add, _, _ = await svc2.list_cards_with_versions()
        assert resp_empty_then_add.cards[0].last_touch_kind == "seen"
        assert resp_empty_then_add.cards[0].created_at_ms is not None

        await db.close()
        await db2.close()

    asyncio.run(_run())


def test_t031_db_snap_fresh_and_priced_handles_zero_weight_and_empty():
    from app.api.mobile_index_components import _db_snap_is_fresh_and_priced, _response_needs_live_upgrade
    from app.models.mobile import MobileTriageIndexComponentSnapshot, MobileTriageIndexComponentsResponse

    now = datetime.now(UTC)
    snap_with_zero_source = IndexComponentSnapshot.from_components(
        exchange="gate",
        symbol="BTWUSDT",
        source="gate-index-constituents",
        observed_at=now,
        index_price=0.9,
        components=[
            IndexComponent(source="gate", symbol="BTWUSDT", weight=1.0, price=0.9),
            IndexComponent(source="mexc", symbol="BTWUSDT", weight=0.0, price=None),
        ],
    )
    assert _db_snap_is_fresh_and_priced(snap_with_zero_source, now) is True

    empty_snap = IndexComponentSnapshot(
        exchange="gate",
        symbol="BTWUSDT",
        source="gate-index-constituents",
        observed_at=now,
        index_price=0.9,
        component_hash="empty",
        components=[],
    )
    assert _db_snap_is_fresh_and_priced(empty_snap, now) is False

    empty_resp = MobileTriageIndexComponentsResponse(
        symbol="BTWUSDT",
        fetched_at=now,
        source_mode="db",
        supported_exchanges=["gate"],
        recent_changes=[],
        missing_exchanges=[],
        snapshots=[
            MobileTriageIndexComponentSnapshot(
                exchange="gate",
                symbol="BTWUSDT",
                observed_at=now,
                source="gate-index-constituents",
                from_cache=True,
                components=[],
            )
        ],
    )
    assert _response_needs_live_upgrade(empty_resp, now) is True


def test_t032_sentinel_survives_over_2064_rows_and_attempt_repo_claims_created():
    from app.services.astro_card_attempts import AstroCardAttemptRepository

    async def _run():
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await initialize_schema(db)
        attempts_db = await aiosqlite.connect(":memory:")
        attempts_db.row_factory = aiosqlite.Row
        await initialize_schema(attempts_db)
        attempts = AstroCardAttemptRepository(attempts_db)

        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        # 1) 写入哨兵 + 2070 条历史老卡（其中 c_old 最早写入，会被 DESC LIMIT 2064 截断）
        await db.execute(
            "INSERT INTO astro_card_seen_times(card_id, first_seen_at_ms, is_bootstrap) VALUES (?, ?, 1)",
            ("__BOOTSTRAP_DONE__", now_ms - 5_000_000),
        )
        old_rows = [
            (f"old_{i}", now_ms - 4_000_000 + i, 1)
            for i in range(2070)
        ]
        await db.executemany(
            "INSERT INTO astro_card_seen_times(card_id, first_seen_at_ms, is_bootstrap) VALUES (?, ?, ?)",
            old_rows,
        )
        await db.commit()

        class _FakeClient:
            def __init__(self, pairs):
                self.config = SimpleNamespace(configured=True)
                self._pairs = pairs

            async def list_pairs_cached_readonly(self):
                return list(self._pairs)

            async def list_pairs_cached(self):
                return list(self._pairs)

        def _pair(cid, sym):
            return {
                "id": cid, "name": f"{sym}-{sym}", "type": "FF",
                "buyEx": "okx", "sellEx": "bitget", "status": False,
                "disableOpen": True, "disableClose": False,
                "openPosition": "1.0", "closePosition": "0.1",
                "aExPosition": "0", "bExPosition": "0",
            }

        settings = SimpleNamespace(
            web_astro_est_mmr_pct=1.0, web_astro_card_control_enabled=False,
            astro_dry_run_only=False, web_astro_allow_enable_live=False,
            web_astro_allow_delete_card=False, web_astro_allow_safe_close=False,
            web_astro_safe_close_max_buffer_pct=3.0, effective_web_astro_max_leverage=10,
            web_astro_large_cap_usdt=1000.0,
        )
        planned = {"name": "ATTEMPT-ATTEMPT", "type": "FF", "buyEx": "okx", "sellEx": "bitget"}
        await attempts.mark_pending(planned, "alert", False)
        state = SimpleNamespace(
            settings=settings,
            astro_client=_FakeClient([_pair("old_0", "OLD0"), _pair("c_att", "ATTEMPT")]),
            snapshot_store=None,
            astro_alert_service=SimpleNamespace(attempts=attempts),
        )
        svc = WebAstroCardService(db, state)
        await svc.initialize()

        # 首轮：old_0 被截断但必须从 DB 回查恢复 is_bootstrap=1（严禁误标 seen）
        # c_att 处于 pending 态时不得写入负缓存
        resp1, _, _ = await svc.list_cards_with_versions()
        by1 = {c.id: c for c in resp1.cards}
        assert by1["old_0"].created_at_ms is None
        assert by1["old_0"].last_touched_at_ms is None
        assert by1["c_att"].last_touch_kind == "seen"

        # 随后 attempt 落定为 created -> 下一拍必须认领成功并转为 "created"（不再被负缓存卡死）
        from app.services.astro_card_attempts import route_key as attempt_rk

        await attempts.mark(attempt_rk(planned), "created", "ok")
        resp2, _, _ = await svc.list_cards_with_versions()
        by2 = {c.id: c for c in resp2.cards}
        assert by2["c_att"].last_touch_kind == "created"
        assert by2["c_att"].created_at_ms is not None

        await db.close()
        await attempts_db.close()

    asyncio.run(_run())

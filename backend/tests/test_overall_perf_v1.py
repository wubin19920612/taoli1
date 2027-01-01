"""taoli1 全栈性能优化（WP1–WP12）专项验收单测：
覆盖金样等价、Copy-on-Publish、orjson 编解码与大载荷线程卸载、零脏读双 bump 写失效、
Single-Flight 合并、BBO/切频保活、弱 ETag/304 鉴权优先级及分批让步裁剪安全。
"""
from __future__ import annotations

import asyncio
import gzip
import json
import math
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from auth_helpers import TEST_TOTP_SECRET, seed_sessions, session_headers
from starlette.requests import Request

from app.api.routes_triage import list_triage_signals
from app.core.config import Settings
from app.db.auth import AuthStore
from app.db.database import connect_database
from app.db.repositories import (
    AlertEventRepository,
    PhonePriceAlertEventRepository,
    ShadowTradeRepository,
    maybe_incremental_vacuum,
)
from app.db.schema import initialize_schema, initialize_shadow_schema
from app.main import create_app
from app.models.announcement import AnnouncementKind, ExchangeAnnouncement
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity
from app.models.settings import RiskSettings, SymbolAlias
from app.runtime.cache_epochs import (
    astro_cards_write_guard,
    astro_drafts_write_guard,
    triage_signals_write_guard,
)
from app.runtime.cooperative import YieldBudget
from app.runtime.json_codec import (
    decode_json_bytes,
    decode_json_bytes_async,
    decode_response_text_async,
    encode_json_bytes,
)
from app.services.arb_regime_analyzer import (
    RollingPremiumFundingMemory,
    build_spot_median_map,
)
from app.services.astro_client import AstroSdkClient, AstroSdkConfig
from app.services.dividend_context import DividendContextIndex
from app.services.event_intel_context import EventIntelContextReader
from app.services.huice_v23_shadow import HuiceV23ShadowEvaluator
from app.services.semi_feedback_store import SemiFeedbackStore
from app.services.semi_signal_engine import RollingSpreadBaseline
from app.services.snapshot_store import SnapshotStore
from app.services.spread_engine import build_directional_opportunity
from app.services.triage_dossier import TriageDossierService
from app.services.web_astro_cards import WebAstroCardService


def _mk_market(
    *,
    exchange: str,
    symbol: str,
    raw_symbol: str,
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 100.0,
    ask: float = 100.05,
    funding_rate_pct: float | None = 0.01,
    funding_next_rate_pct: float | None = 0.01,
    funding_interval_hours: int | None = 8,
    funding_cap_pct: float | None = 2.0,
    funding_floor_pct: float | None = -2.0,
    premium_index_pct: float | None = 0.02,
    mark_price: float | None = 100.02,
    index_price: float | None = 100.0,
    volume_24h_usdt: float | None = 25_000_000.0,
    bid_size: float | None = 500.0,
    ask_size: float | None = 500.0,
    dex: str | None = None,
    quote: str = "USDT",
    now: datetime,
) -> MarketSnapshot:
    base = symbol.removesuffix("USDT").removesuffix("USDC").removesuffix("USD") or symbol
    return MarketSnapshot(
        exchange=exchange,
        market_type=market_type,
        symbol=symbol,
        raw_symbol=raw_symbol,
        base=base,
        quote=quote,
        bid=bid,
        ask=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        funding_rate_pct=funding_rate_pct,
        funding_next_rate_pct=funding_next_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        premium_index_pct=premium_index_pct,
        mark_price=mark_price,
        index_price=index_price,
        volume_24h_usdt=volume_24h_usdt,
        dex=dex,
        timestamp=now,
        book_timestamp=now,
        quote_kind="book",
    )


# ---------------------------------------------------------------------------
# WP1: Event-Intel stat 节流 + 派息冻结倒排索引 >=2,000 路线金样等价
# ---------------------------------------------------------------------------
def test_wp1_event_intel_stat_throttle_and_2160_routes_dividend_golden_equivalence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    intel_payload = {
        "schema_version": 1,
        "generated_at_ms": now_ms - 2_000,
        "corp_actions": [
            {
                "asset": "NVDA",
                "venue": "binance",
                "title": "NVDA Cash Dividend Adjustment $0.40 per share ex-date 2026-06-16",
                "detail": "Stock perp dividend settlement",
                "ex_date_cst": "2026-06-16",
                "amount_per_share": 0.40,
                "published_at_ms": now_ms - 3_600_000,
                "expires_at_ms": now_ms + 86_400_000,
                "url": "https://example.test/nvda-div",
            },
            {
                "asset": "EWY",
                "venue": "hyperliquid",
                "title": "EWY ETF Cash Distribution $1.25 per share",
                "detail": "除息日 2026年6月15日",
                "published_at_ms": now_ms - 7_200_000,
                "expires_at_ms": now_ms + 36_000_000,
            },
            {
                "asset": "SAMSUNG",
                "venue": "okx",
                "title": "SAMSUNG Stock Perp Dividend Notice $0.85 USD per share",
                "ex_date": "2026-06-14T12:00:00Z",
                "published_at_ms": now_ms - 86_400_000,
                "expires_at_ms": now_ms - 3_600_000,  # 普通窗口过期，但 72h 扩窗仍可命中 ex_date 宽限
            },
            {
                "asset": "PEPE",
                "venue": "bybit",
                "title": "PEPE Consolidation / Split Handling Notice",
                "published_at_ms": now_ms - 1_800_000,
                "expires_at_ms": now_ms + 14_400_000,
            },
            {
                "asset": "EXPIREDOLD",
                "venue": "gate",
                "title": "EXPIREDOLD Cash Dividend $0.10",
                "ex_date": "2026-05-01T00:00:00Z",
                "published_at_ms": now_ms - 40 * 86_400_000,
                "expires_at_ms": now_ms - 20 * 86_400_000,
            },
        ],
        "funding_param_events": [
            {
                "asset": "TSLA",
                "venue": "binance",
                "field": "interval_hours",
                "old_value": 8,
                "new_value": 1,
                "observed_ms": now_ms - 600_000,
                "expires_at_ms": now_ms + 7_200_000,
            },
            {
                "asset": "PEPE",
                "venue": "okx",
                "field": "cap_rate",
                "old_value": 1.5,
                "new_value": 4.0,
                "observed_ms": now_ms - 300_000,
                "expires_at_ms": now_ms + 7_200_000,
            },
            {
                "asset": "AAPL",
                "venue": "bitget",
                "field": "irrelevant_field",
                "observed_ms": now_ms - 100_000,
                "expires_at_ms": now_ms + 7_200_000,
            },
        ],
    }
    ctx_file = tmp_path / "active_context.json"
    ctx_file.write_text(json.dumps(intel_payload), encoding="utf-8")

    # 1) 验证 os.stat 节流（1.5s 窗口内不重复 syscall）与冻结 MappingProxyType 索引
    stat_calls = 0
    real_stat = os.stat

    def counting_stat(p, *args, **kwargs):
        nonlocal stat_calls
        if Path(p) == ctx_file:
            stat_calls += 1
        return real_stat(p, *args, **kwargs)

    monkeypatch.setattr("app.services.event_intel_context.os.stat", counting_stat)
    monkeypatch.setenv("TAOLI_PERF_EVENT_INTEL_INDEX", "1")
    reader = EventIntelContextReader(export_dir=tmp_path, stale_seconds=30.0)
    idx_pair = reader.get_cached_dividend_indexes()
    assert idx_pair is not None
    assert isinstance(idx_pair[0], MappingProxyType)
    assert isinstance(idx_pair[1], MappingProxyType)
    assert stat_calls == 1
    assert "TSLA" in idx_pair[1] and "PEPE" in idx_pair[1]
    for _ in range(25):
        again = reader.get_cached_dividend_indexes()
        assert again is not None
        assert again[0] is idx_pair[0] and again[1] is idx_pair[1]
    assert stat_calls == 1, "1.5s 节流窗内高频读取不得重复触发 os.stat"

    # 2) 验证 update_aliases 幂等版本号保护
    aliases = [SymbolAlias(exchange="bybit", symbol="NVDAX", canonical_symbol="NVDA")]
    div_idx = DividendContextIndex(event_intel=reader)
    v0 = div_idx.version
    div_idx.update_aliases(aliases)
    assert div_idx.version == v0 + 1
    div_idx.update_aliases(list(aliases))
    assert div_idx.version == v0 + 1, "相同别名列表重复同步不得虚增 version"

    div_idx.load_announcements(
        [
            ExchangeAnnouncement(
                id="ann-qqq-1",
                announcement_id="ann-qqq-1",
                exchange="bitget",
                source="bitget_help",
                kind=AnnouncementKind.OTHER,
                title="Bitget Cash Dividend Distribution for QQQ Stock Perps ($0.62 per share)",
                url="https://example.test/qqq",
                published_at=now - timedelta(hours=3),
                fetched_at=now,
                summary="Ex-dividend date: 2026-06-16",
            )
        ],
        now=now,
    )

    # 3) 构造 2,160 条覆盖多所、HL 子 DEX、美股/ETF、别名、1000 倍数币与普通加密币的测试路线
    base_specs = [
        ("NVDAUSDT", "NVDASTOCKUSDT", "xyz:NVDA", "binance", "hyperliquid", None, "xyz", 130.0, -0.45, -0.35),
        ("NVDAXUSDT", "NVDAXUSDT", "NVDA-USDT-SWAP", "bybit", "okx", None, None, 130.0, -0.10, 0.05),
        ("EWYUSDT", "xyz:EWY", "EWYUSDT", "hyperliquid", "bitget", "xyz", None, 65.0, 0.12, -1.80),
        ("SMSNUSDT", "SMSN-USD_UM_XPERP-310919", "xyz:SAMSUNG", "okx", "hyperliquid", None, "xyz", 42.0, -0.30, 0.10),
        ("1000PEPEUSDT", "1000PEPEUSDT", "PEPE-USDT-SWAP", "binance", "okx", None, None, 0.012, 0.05, -0.60),
        ("TSLAUSDT", "TSLASTOCKUSDT", "xyz:TSLA", "bitget", "hyperliquid", None, "xyz", 240.0, 0.08, -1.45),
        ("QQQUSDT", "QQQSTOCKUSDT", "xyz:QQQ", "bitget", "hyperliquid", None, "xyz", 480.0, -0.22, -0.05),
        ("EXPIREDOLDUSDT", "EXPIREDOLDUSDT", "EXPIREDOLDUSDT", "gate", "bybit", None, None, 10.0, 0.01, -0.02),
    ]
    for i in range(46):
        sym = f"COIN{i:03d}USDT"
        base_specs.append((sym, sym, f"{sym}-SWAP", "binance", "okx", None, None, 10.0 + i, 0.01, -0.01))
    assert len(base_specs) == 54

    routes: list[dict] = []
    for grace in (None, 72.0):
        for spread in (0.15, 0.85, 1.95, 3.40):
            for prem_shift in (-0.8, 0.0, 0.9, 2.2, -2.1):
                for (
                    sym,
                    b_raw,
                    s_raw,
                    b_ex,
                    s_ex,
                    b_dex,
                    s_dex,
                    px,
                    b_fr,
                    s_fr,
                ) in base_specs:
                    routes.append(
                        {
                            "symbol": sym,
                            "buy_exchange": b_ex,
                            "buy_market_type": "future",
                            "buy_raw_symbol": b_raw,
                            "buy_hl_dex": b_dex,
                            "sell_exchange": s_ex,
                            "sell_market_type": "future",
                            "sell_raw_symbol": s_raw,
                            "sell_hl_dex": s_dex,
                            "buy_premium_pct": -0.15 + prem_shift,
                            "sell_premium_pct": -0.25 - prem_shift,
                            "buy_funding_rate_pct": b_fr,
                            "sell_funding_rate_pct": s_fr,
                            "buy_funding_interval_hours": 4,
                            "sell_funding_interval_hours": 1,
                            "open_spread_pct": spread,
                            "ref_price": px,
                            "now": now,
                            "post_ex_grace_hours": grace,
                        }
                    )
    assert len(routes) == 2160

    monkeypatch.setenv("TAOLI_PERF_EVENT_INTEL_INDEX", "1")
    fast_results = [asdict(div_idx.evaluate_route(**kw)) for kw in routes]

    monkeypatch.setenv("TAOLI_PERF_EVENT_INTEL_INDEX", "0")
    slow_results = [asdict(div_idx.evaluate_route(**kw)) for kw in routes]

    assert fast_results == slow_results
    assert sum(1 for r in fast_results if r["triggered"]) > 200


# ---------------------------------------------------------------------------
# WP2: RollingPremiumFundingMemory HL 子 DEX 缓存安全、惰性淘汰与金样等价
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_wp2_regime_memory_hl_subdex_venue_cache_and_golden_equivalence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)

    # 覆盖 HL raw_symbol="xyz:NVDA" 但 dex=None / dex="xyz" / 主网 dex="main" 的场馆排除判定
    hl_spot_xyz_implicit = _mk_market(
        exchange="hyperliquid",
        symbol="NVDAUSDT",
        raw_symbol="xyz:NVDA",
        market_type=MarketType.SPOT,
        bid=120.0,
        ask=120.2,
        dex=None,
        quote="USDC",
        now=t0,
    )
    hl_spot_main = _mk_market(
        exchange="hyperliquid",
        symbol="NVDAUSDT",
        raw_symbol="NVDA",
        market_type=MarketType.SPOT,
        bid=130.0,
        ask=130.2,
        dex="main",
        quote="USDC",
        now=t0,
    )
    bn_spot = _mk_market(
        exchange="binance",
        symbol="NVDAUSDT",
        raw_symbol="NVDAUSDT",
        market_type=MarketType.SPOT,
        bid=130.0,
        ask=130.2,
        now=t0,
    )
    vcache: dict = {}
    # 仅排除 hyperliquid:xyz 时，dex=None + raw_symbol="xyz:NVDA" 必须被精准排除，而主网 HL 不被误伤
    med_excl_xyz = build_spot_median_map(
        [hl_spot_xyz_implicit, hl_spot_main, bn_spot],
        now=t0,
        excluded_exchanges=frozenset({"hyperliquid:xyz"}),
        venue_match_cache=vcache,
    )
    assert math.isclose(med_excl_xyz["NVDAUSDT"], 130.1, rel_tol=1e-9)

    # 仅排除 hyperliquid:main 时，xyz:NVDA 保留参与中位数
    med_excl_main = build_spot_median_map(
        [hl_spot_xyz_implicit, hl_spot_main, bn_spot],
        now=t0,
        excluded_exchanges=frozenset({"hyperliquid:main"}),
        venue_match_cache=vcache,
    )
    assert math.isclose(med_excl_main["NVDAUSDT"], (120.1 + 130.1) / 2.0, rel_tol=1e-9)

    # 构造先低于 0.9*128 触发 _lru_order_dirty，再涌入 180 个市场突破 max_markets=128 的淘汰与协作观察金样对账
    fast_mem = RollingPremiumFundingMemory(max_markets=128)
    slow_mem = RollingPremiumFundingMemory(max_markets=128)
    excl = frozenset({"hyperliquid:xyz", "gate"})

    tick_counts = (100, 50, 180, 180)
    for tick, count in enumerate(tick_counts):
        ts = t0 + timedelta(seconds=tick * 20)
        batch: list[MarketSnapshot] = []
        for idx in range(count):
            sym = f"SYM{idx:03d}USDT"
            is_hl_sub = idx % 12 == 0
            ex = "hyperliquid" if is_hl_sub else ("gate" if idx % 17 == 0 else "binance")
            raw = f"xyz:SYM{idx:03d}" if is_hl_sub else sym
            batch.append(
                _mk_market(
                    exchange=ex,
                    symbol=sym,
                    raw_symbol=raw,
                    market_type=MarketType.FUTURE,
                    bid=50.0 + idx + tick * 0.1,
                    ask=50.05 + idx + tick * 0.1,
                    funding_rate_pct=0.01 * ((idx % 5) - 2),
                    premium_index_pct=0.03 * ((idx % 7) - 3) + tick * 0.005,
                    dex=None,
                    now=ts,
                )
            )
        monkeypatch.setenv("TAOLI_PERF_REGIME_DEDUP", "1")
        cnt_fast = await fast_mem.observe_markets_cooperative(
            batch,
            excluded_exchanges=excl,
            now=ts,
            budget=YieldBudget(budget_ms=1.0),
        )
        monkeypatch.setenv("TAOLI_PERF_REGIME_DEDUP", "0")
        cnt_slow = slow_mem.observe_markets(
            batch,
            excluded_exchanges=excl,
            now=ts,
        )
        assert cnt_fast == cnt_slow

    assert len(fast_mem._rings) == 128
    assert set(fast_mem._rings.keys()) == set(slow_mem._rings.keys())
    end_s = int((t0 + timedelta(seconds=60)).timestamp())
    for k in fast_mem._rings:
        assert fast_mem.denoised_premium_pct(k, now_s=end_s) == slow_mem.denoised_premium_pct(k, now_s=end_s)
        assert fast_mem.premium_stats_60m(k, now_s=end_s) == slow_mem.premium_stats_60m(k, now_s=end_s)


# ---------------------------------------------------------------------------
# WP3: HuiceV23ShadowEvaluator 多拍指纹记忆化金样等价 + Copy-on-Publish 零中间态泄漏
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_wp3_huice_v23_shadow_memo_equivalence_and_copy_on_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 6, 15, 13, 10, tzinfo=UTC)
    store = SnapshotStore()

    def build_tick_data(tick: int, now_dt: datetime) -> tuple[list[MarketSnapshot], list[Opportunity], list[dict], list[dict]]:
        markets: list[MarketSnapshot] = []
        opps: list[Opportunity] = []
        legacy_act: list[dict] = []
        legacy_watch: list[dict] = []
        # 70 个标的触发四武器 64-symbol 分块让步，同时让半数交易对在 tick 1->2 保持盘口不变命中 _pair_memo_cache
        for i in range(70):
            sym = f"ARB{i:02d}USDT"
            changed = (tick == 0) or (i % 2 == 0 and tick == 2)
            delta = 0.25 if (changed and i % 3 == 0) else 0.0
            m_buy = _mk_market(
                exchange="binance",
                symbol=sym,
                raw_symbol=sym,
                bid=100.0,
                ask=100.04,
                funding_rate_pct=-0.02,
                funding_interval_hours=4,
                premium_index_pct=-0.10,
                now=now_dt,
            )
            m_sell = _mk_market(
                exchange="bybit",
                symbol=sym,
                raw_symbol=sym,
                bid=100.65 + delta + (i % 5) * 0.08,
                ask=100.70 + delta + (i % 5) * 0.08,
                funding_rate_pct=0.08,
                funding_interval_hours=4,
                premium_index_pct=0.35,
                now=now_dt,
            )
            markets.extend((m_buy, m_sell))
            opp = build_directional_opportunity(m_buy, m_sell, mode="FF")
            opps.append(opp)
            sig = {
                "signal_id": f"sig-{i}",
                "symbol": sym,
                "pair_type": "FF",
                "strategy_type": "FUNDING_CARRY" if i % 2 == 0 else "SPREAD_REVERSION",
                "tier": "ACTION" if i < 30 else "WATCH",
                "queue_tier": "S" if i < 10 else ("J" if i < 30 else "O"),
                "v_star": 1.2 + (i % 4) * 0.2,
                "score": 82.0,
                "route": {
                    "symbol": sym,
                    "pair_type": "FF",
                    "buy_exchange": "binance",
                    "buy_market_type": "future",
                    "buy_raw_symbol": sym,
                    "sell_exchange": "bybit",
                    "sell_market_type": "future",
                    "sell_raw_symbol": sym,
                },
                "metrics": {
                    "open_spread_pct": opp.open_spread_pct,
                    "trigger_mode": "FUNDING_CARRY" if i % 2 == 0 else "SPREAD_PULSE",
                    "h_star": "4h",
                    "v_star": 1.2 + (i % 4) * 0.2,
                },
            }
            if i < 30:
                legacy_act.append(sig)
            elif i < 55:
                legacy_watch.append(sig)
        return markets, opps, legacy_act, legacy_watch

    fast_ev = HuiceV23ShadowEvaluator(mode="shadow")
    base_ev = HuiceV23ShadowEvaluator(mode="shadow")
    risk = RiskSettings()

    class _InspectingBudget(YieldBudget):
        def __init__(
            self,
            *,
            budget_ms: float,
            tick_now: datetime,
            expected_comp: dict,
            expected_sigs: list[dict],
            obs: list[tuple[bool, bool, dict]],
        ) -> None:
            super().__init__(budget_ms=budget_ms)
            self._tick_now = tick_now
            self._expected_comp = expected_comp
            self._expected_sigs = expected_sigs
            self._obs = obs

        async def maybe_yield(self) -> bool:
            # Copy-on-Publish 核心断言：在让步切点期间，已发布读视图绝不发生半成品修改；重入调用直接返回上一拍完整结果
            reentrant = await fast_ev.evaluate_tick_cooperative(
                opportunities=(),
                markets=(),
                legacy_actionable=(),
                legacy_watch=(),
                now=self._tick_now,
            )
            self._obs.append(
                (
                    fast_ev._latest_comparison is self._expected_comp,
                    fast_ev._latest_v23_signals == self._expected_sigs,
                    reentrant,
                )
            )
            await asyncio.sleep(0)
            self._slice_start = 0.0
            return True

    for tick in range(3):
        now_dt = t0 + timedelta(seconds=tick * 5)
        markets, opps, legacy_act, legacy_watch = build_tick_data(tick, now_dt)
        store.set_all_markets(markets)
        _, lookup_bundle = store.get_all_markets_with_v23_lookup()

        prev_published_comp = fast_ev._latest_comparison
        prev_published_sigs = list(fast_ev._latest_v23_signals)
        yield_observations: list[tuple[bool, bool, dict]] = []

        monkeypatch.setenv("TAOLI_PERF_V23_MEMO", "1")
        comp_fast = await fast_ev.evaluate_tick_cooperative(
            opportunities=opps,
            markets=markets,
            legacy_actionable=legacy_act,
            legacy_watch=legacy_watch,
            budget=_InspectingBudget(
                budget_ms=0.01,
                tick_now=now_dt,
                expected_comp=prev_published_comp,
                expected_sigs=prev_published_sigs,
                obs=yield_observations,
            ),
            market_lookup=lookup_bundle,
            risk_settings=risk,
            now=now_dt,
        )

        assert len(yield_observations) >= 2, "应触发多次分段协作让步"
        for same_comp_ref, same_sigs, reentrant_ret in yield_observations:
            assert same_comp_ref is True, "让步期间不得原地篡改 _latest_comparison"
            assert same_sigs is True, "让步期间不得提前覆盖 _latest_v23_signals"
            assert reentrant_ret is prev_published_comp, "_ticking 重入护栏应直接返回上一拍已发布快照"

        monkeypatch.setenv("TAOLI_PERF_V23_MEMO", "0")
        comp_base = base_ev.evaluate_tick(
            opportunities=opps,
            markets=markets,
            legacy_actionable=legacy_act,
            legacy_watch=legacy_watch,
            risk_settings=risk,
            now=now_dt,
        )

        assert comp_fast == comp_base
        assert fast_ev._latest_v23_signals == base_ev._latest_v23_signals
        for rk in list(base_ev._eval_by_route_key.keys()):
            assert fast_ev.lookup_route_eval(rk) == base_ev.lookup_route_eval(rk)

    assert len(fast_ev._pair_memo_cache) > 0


# ---------------------------------------------------------------------------
# WP5: json_codec orjson 快路径 + NaN/Infinity 兼容回退 + >=128KiB 后台线程卸载
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_wp5_json_codec_orjson_nan_fallback_and_large_payload_thread_offload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) 标准 JSON 与 NaN/Infinity 非标 JSON 回退兼容
    assert decode_json_bytes(b'{"a":1,"b":[true,"ok"]}') == {"a": 1, "b": [True, "ok"]}
    nan_obj = decode_json_bytes(b'{"x": NaN, "y": Infinity, "z": -Infinity}')
    assert math.isnan(nan_obj["x"])
    assert math.isinf(nan_obj["y"]) and nan_obj["y"] > 0
    assert math.isinf(nan_obj["z"]) and nan_obj["z"] < 0
    with pytest.raises(ValueError):
        decode_json_bytes(b'{"broken": ')

    # 2) encode_json_bytes 支持非字符串 dict key、set、datetime 与 BaseModel
    encoded = encode_json_bytes(
        {
            101: {"tags": frozenset({"alpha"}), "ts": datetime(2026, 6, 15, 0, 0, tzinfo=UTC)},
            "alias": SymbolAlias(exchange="okx", symbol="X", canonical_symbol="Y"),
        }
    )
    decoded = decode_json_bytes(encoded)
    assert decoded["101"]["tags"] == ["alpha"]
    assert decoded["alias"]["symbol"] == "XUSDT"

    # 3) >=128 KiB 载荷自动卸载到 asyncio.to_thread，小载荷零线程切换
    thread_calls = 0
    real_to_thread = asyncio.to_thread

    async def counting_to_thread(fn, *args, **kwargs):
        nonlocal thread_calls
        thread_calls += 1
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr("app.runtime.json_codec.asyncio.to_thread", counting_to_thread)
    monkeypatch.setenv("TAOLI_PERF_JSON_OFFLOAD_BYTES", "131072")

    small_res = await decode_json_bytes_async(b'{"small":true}')
    assert small_res == {"small": True}
    assert thread_calls == 0

    large_json = (b'{"pad":"' + (b"a" * 135_000) + b'"}')
    large_res = await decode_json_bytes_async(large_json)
    assert len(large_res["pad"]) == 135_000
    assert thread_calls == 1

    large_html_resp = httpx.Response(200, content=(b"<html>" + b"x" * 135_000 + b"</html>"))
    html_text = await decode_response_text_async(large_html_resp)
    assert html_text.startswith("<html>") and len(html_text) > 135_000
    assert thread_calls == 2


# ---------------------------------------------------------------------------
# WP6 & WP8: /api/astro/cards 缓存命中保活、双 bump 零脏读与弱 ETag / 304 鉴权门禁
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_wp6_wp8_astro_cards_cache_keepalive_zero_stale_reads_and_etag_auth_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAOLI_PERF_ASTRO_CARDS_TTL_MS", "2000")
    monkeypatch.setenv("TAOLI_PERF_HTTP_ETAG", "1")

    db_path = str(tmp_path / "astro_perf.db")
    password = "perf-test-password"
    app = create_app(
        settings=Settings(
            dashboard_totp_secret=TEST_TOTP_SECRET,
            dashboard_password=password,
            database_url=f"sqlite:///{db_path}",
            web_astro_card_control_enabled=True,
            astro_dry_run_only=False,
        ),
        start_background_workers=False,
    )
    db = await connect_database(db_path)
    await initialize_schema(db)

    client_sdk = AstroSdkClient(AstroSdkConfig("https://astro.example", "admin", "test-key"))
    pairs_fixture = [
        {
            "id": "card-btc",
            "name": "BTC",
            "type": "FF",
            "buyEx": "binance",
            "sellEx": "hyperliquid",
            "status": True,
            "disableOpen": False,
            "aExPosition": "1.5",
            "bExPosition": "-1.5",
        },
        {
            "id": "card-eth",
            "name": "ETH",
            "type": "FF",
            "buyEx": "bybit",
            "sellEx": "okx",
            "status": False,
            "disableOpen": True,
            "aExPosition": "0",
            "bExPosition": "0",
        },
    ]
    client_sdk.list_pairs = AsyncMock(return_value=pairs_fixture)

    class _FakeSettingsRepo:
        async def get_risk_settings(self) -> RiskSettings:
            return RiskSettings()

    app.state.db = db
    app.state.astro_client = client_sdk
    app.state.settings_repo = _FakeSettingsRepo()
    app.state.snapshot_store = SnapshotStore()
    svc = WebAstroCardService(db, app.state)
    await svc.initialize()
    app.state.web_astro_card_service = svc
    app.state.auth_store = await AuthStore.open(":memory:")
    await seed_sessions(app.state.auth_store)

    bbo_calls: list[tuple[list[str], bool]] = []
    pin_calls: list[list[str]] = []
    orig_touch_bbo = svc._touch_live_bbo_sources
    orig_pin_iv = svc._pin_interval_transition_targets

    def spy_touch_bbo(cards, *, replace: bool = True) -> None:
        bbo_calls.append(([c.id for c in cards], replace))
        orig_touch_bbo(cards, replace=replace)

    def spy_pin_iv(cards) -> None:
        pin_calls.append([c.id for c in cards])
        orig_pin_iv(cards)

    monkeypatch.setattr(svc, "_touch_live_bbo_sources", spy_touch_bbo)
    monkeypatch.setattr(svc, "_pin_interval_transition_targets", spy_pin_iv)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as http_client:
            auth_hdr = session_headers("test-password")

            # 1) 带搜索过滤 ?q=ETH 的冷读 + 缓存热命中：两次都必须用过滤前全量 2 张卡续期 BBO 与切频置顶！
            r1 = await http_client.get("/api/astro/cards?q=ETH", headers=auth_hdr)
            assert r1.status_code == 200
            assert r1.json()["filtered_count"] == 1
            etag_eth = r1.headers.get("etag")
            assert etag_eth and etag_eth.startswith('W/"')
            assert r1.headers.get("cache-control") == "private, no-cache, must-revalidate"
            assert "Cookie" in (r1.headers.get("vary") or "")
            assert len(svc._list_cache) == 1
            assert bbo_calls[-1] == (["card-btc", "card-eth"], True)
            assert pin_calls[-1] == ["card-btc", "card-eth"]

            # 第二次热命中：带匹配 If-None-Match 返回 304，且同步触发全量 BBO + 切频保活
            r2 = await http_client.get(
                "/api/astro/cards?q=ETH",
                headers={**auth_hdr, "If-None-Match": etag_eth},
            )
            assert r2.status_code == 304
            assert r2.content == b""
            assert r2.headers.get("etag") == etag_eth
            assert len(bbo_calls) == 2 and bbo_calls[-1] == (["card-btc", "card-eth"], True)
            assert len(pin_calls) == 2 and pin_calls[-1] == ["card-btc", "card-eth"]

            # state=holding 子集查询：命中缓存时 replace=False 且不刷 _pin_interval_transition_targets
            r_hold_1 = await http_client.get("/api/astro/cards?state=holding", headers=auth_hdr)
            assert r_hold_1.status_code == 200
            assert r_hold_1.json()["filtered_count"] == 1
            pin_cnt_before = len(pin_calls)
            r_hold_2 = await http_client.get("/api/astro/cards?state=holding", headers=auth_hdr)
            assert r_hold_2.status_code == 200
            assert bbo_calls[-1] == (["card-btc"], False)
            assert len(pin_calls) == pin_cnt_before, "state=holding 缓存命中绝不可覆盖全表切频置顶目标"

            # 2) 安全铁律：未登录请求即使携带真实命中的 If-None-Match，也必须先被鉴权拦截返回 401（绝不返回 304）
            r_unauth = await http_client.get(
                "/api/astro/cards?q=ETH",
                headers={"If-None-Match": etag_eth},
            )
            assert r_unauth.status_code == 401

            # 3) 写后立即 GET 零脏读：切换运行时总开关后，立即 GET 必须立刻看到新状态且 ETag 变化
            r_all_before = await http_client.get("/api/astro/cards", headers=auth_hdr)
            assert r_all_before.json()["switch"]["runtime_enabled"] is False
            etag_before_write = r_all_before.headers["etag"]

            await svc.set_runtime_switch(
                True,
                source="web",
                session_hash="sess-perf",
                client_ip="127.0.0.1",
                browser_label="Chrome",
                confirm=True,
            )
            r_all_after = await http_client.get(
                "/api/astro/cards",
                headers={**auth_hdr, "If-None-Match": etag_before_write},
            )
            assert r_all_after.status_code == 200, "写操作后旧 ETag 绝不可误返 304"
            assert r_all_after.json()["switch"]["runtime_enabled"] is True
            assert r_all_after.headers["etag"] != etag_before_write

            # 4) 并发慢读跨越写操作（双 bump 竞态防护）：写前启动的慢读不得在写后把旧快照回填进 _list_cache
            svc._list_cache.clear()
            orig_load_risk = svc._load_risk_settings_for_list

            async def racing_load_risk():
                res = await orig_load_risk()
                with astro_cards_write_guard():
                    pass
                return res

            monkeypatch.setattr(svc, "_load_risk_settings_for_list", racing_load_risk)
            r_race = await http_client.get("/api/astro/cards", headers=auth_hdr)
            assert r_race.status_code == 200
            assert len(svc._list_cache) == 0, "读期间发生写双 bump 时绝不可把旧快照回填进 _list_cache"

            # 恢复后验证 astro_drafts_write_guard 同样立即失效卡片列表缓存
            monkeypatch.setattr(svc, "_load_risk_settings_for_list", orig_load_risk)
            r_warm = await http_client.get("/api/astro/cards", headers=auth_hdr)
            assert r_warm.status_code == 200
            assert len(svc._list_cache) == 1
            with astro_drafts_write_guard():
                pass
            r_post_draft = await http_client.get("/api/astro/cards", headers=auth_hdr)
            assert r_post_draft.status_code == 200
            assert len(svc._list_cache) == 2
    finally:
        await app.state.auth_store.close()
        await db.close()


# ---------------------------------------------------------------------------
# WP7 & WP8: /api/triage/signals Single-Flight、include_shadow、零脏读与 401>304
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_wp7_wp8_triage_signals_singleflight_include_shadow_zero_stale_and_etag_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAOLI_PERF_TRIAGE_TTL_MS", "2000")
    monkeypatch.setenv("TAOLI_PERF_HTTP_ETAG", "1")

    password = "triage-perf-password"
    app = create_app(
        settings=Settings(
            dashboard_totp_secret=TEST_TOTP_SECRET,
            dashboard_password=password,
            database_url="sqlite:///:memory:",
        ),
        start_background_workers=False,
    )
    app.state.auth_store = await AuthStore.open(":memory:")
    await seed_sessions(app.state.auth_store)

    now = datetime.now(UTC)
    store = SnapshotStore()
    store.set_all_markets(
        [
            _mk_market(exchange="binance", symbol="BTCUSDT", raw_symbol="BTCUSDT", bid=60000.0, ask=60001.0, now=now),
            _mk_market(exchange="bybit", symbol="BTCUSDT", raw_symbol="BTCUSDT", bid=60120.0, ask=60122.0, now=now),
        ]
    )
    app.state.snapshot_store = store
    app.state.triage_dossier_service = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(),
    )

    shadow_ev = HuiceV23ShadowEvaluator(mode="shadow")
    shadow_ev.evaluate_tick(
        opportunities=[],
        markets=store.get_all_markets(),
        legacy_actionable=[],
        legacy_watch=[],
        now=now,
    )
    app.state.huice_v23_shadow = shadow_ev

    entered = asyncio.Event()
    release = asyncio.Event()
    release.set()
    list_recent_calls = 0
    current_score = [88.5]

    class _GateRepo:
        write_version = 0

        async def list_recent(self, *, active_only: bool, limit: int, now_ms: int) -> list[dict]:
            nonlocal list_recent_calls
            list_recent_calls += 1
            entered.set()
            await release.wait()
            return [
                {
                    "signal_id": "sig-btc-1",
                    "signal_key": "BTCUSDT:binance:future:bybit:future",
                    "symbol": "BTCUSDT",
                    "pair_type": "FF",
                    "strategy_type": "SPREAD_REVERSION",
                    "tier": "ACTION",
                    "queue_tier": "S",
                    "score": current_score[0],
                    "v_star": 1.45,
                    "route": {
                        "symbol": "BTCUSDT",
                        "pair_type": "FF",
                        "buy_exchange": "binance",
                        "buy_market_type": "future",
                        "buy_raw_symbol": "BTCUSDT",
                        "sell_exchange": "bybit",
                        "sell_market_type": "future",
                        "sell_raw_symbol": "BTCUSDT",
                    },
                    "metrics": {"open_spread_pct": 0.20, "queue_tier": "S", "v_star": 1.45},
                }
            ]

    repo = _GateRepo()
    app.state.semi_signal_repo = repo
    app.state.semi_signal_engine = SimpleNamespace(watch_queue=[], state_version=1)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            auth_hdr = session_headers("test-password")

            # 1) Single-Flight 并发合并 + 单个等待者取消绝不连带取消其余 19 个请求
            release.clear()
            entered.clear()
            tasks = [
                asyncio.create_task(client.get("/api/triage/signals", headers=auth_hdr))
                for _ in range(20)
            ]
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            deadline = asyncio.get_running_loop().time() + 2.0
            while asyncio.get_running_loop().time() < deadline:
                inflight_vals = list(app.state.triage_dossier_service._signals_inflight.values())
                if inflight_vals and inflight_vals[0].waiters == 20:
                    break
                await asyncio.sleep(0.005)
            assert next(iter(app.state.triage_dossier_service._signals_inflight.values())).waiters == 20
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            release.set()
            responses = await asyncio.gather(*tasks[1:])
            assert all(r.status_code == 200 for r in responses)
            assert list_recent_calls == 1, "20 个并发冷读应通过 Single-Flight 合并为 1 次 DB 查询"
            etag_full = responses[0].headers["etag"]
            assert etag_full.startswith('W/"')
            assert responses[0].json()["huice_v23_shadow"] is not None

            # 2) include_shadow=false 分桶裁剪大体积影子对账字典，且不污染默认桶
            r_slim = await client.get("/api/triage/signals?include_shadow=false", headers=auth_hdr)
            assert r_slim.status_code == 200
            assert r_slim.json()["huice_v23_shadow"] is None
            assert r_slim.headers["etag"] != etag_full

            # 3) Python 直接调用 list_triage_signals 返回隔离的可变 dict，原地篡改不污染缓存
            dummy_req = Request({"type": "http", "method": "GET", "path": "/api/triage/signals", "app": app, "headers": []})
            py_dict_1 = await list_triage_signals(dummy_req)
            py_dict_1["actionable"][0]["symbol"] = "MUTATED_BY_CALLER"
            py_dict_2 = await list_triage_signals(dummy_req)
            assert py_dict_2["actionable"][0]["symbol"] == "BTCUSDT"

            # 4) 弱 ETag 304 命中 vs 未登录 401 绝对优先
            r_304 = await client.get(
                "/api/triage/signals",
                headers={**auth_hdr, "If-None-Match": etag_full},
            )
            assert r_304.status_code == 304
            assert r_304.content == b""

            r_401 = await client.get(
                "/api/triage/signals",
                headers={"If-None-Match": etag_full},
            )
            assert r_401.status_code == 401, "未鉴权请求携带匹配 ETag 必须先返回 401，严禁返回 304"

            # 5) 写操作双 bump 立即失效（零脏读）：mute/pin/feedback/draft/repo 变更后立即 GET 看到最新分数
            current_score[0] = 95.2
            with triage_signals_write_guard():
                pass
            r_fresh_1 = await client.get(
                "/api/triage/signals",
                headers={**auth_hdr, "If-None-Match": etag_full},
            )
            assert r_fresh_1.status_code == 200
            assert r_fresh_1.json()["actionable"][0]["score"] == 95.2

            current_score[0] = 97.4
            with astro_drafts_write_guard():
                pass
            r_fresh_2 = await client.get("/api/triage/signals", headers=auth_hdr)
            assert r_fresh_2.json()["actionable"][0]["score"] == 97.4

            # 6) 慢读横跨写操作时绝不回填脏缓存
            app.state.triage_dossier_service._signals_response_cache.clear()
            release.clear()
            entered.clear()
            slow_get = asyncio.create_task(client.get("/api/triage/signals", headers=auth_hdr))
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            with triage_signals_write_guard():
                current_score[0] = 99.9
            release.set()
            await slow_get
            assert len(app.state.triage_dossier_service._signals_response_cache) == 0, (
                "跨越写操作代次变化的慢 GET 完成后绝不可写入 _signals_response_cache"
            )
    finally:
        await app.state.auth_store.close()


# ---------------------------------------------------------------------------
# WP12: SQLite 历史表 LIMIT 1000 分批让步裁剪安全 + incremental_vacuum 门禁
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_wp12_sqlite_chunked_retention_protects_open_active_and_incremental_vacuum(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    db_path = str(tmp_path / "retention_perf.db")
    db = await connect_database(db_path)
    # WAL 初始化写入首帧页头后，需对空库执行一次 VACUUM 使 PRAGMA auto_vacuum = INCREMENTAL (2) 生效
    await db.execute("PRAGMA auto_vacuum = INCREMENTAL")
    await db.execute("VACUUM")
    await initialize_schema(db)
    await initialize_shadow_schema(db)

    try:
        shadow_repo = ShadowTradeRepository(db)
        shared_lock = asyncio.Lock()
        alert_repo = AlertEventRepository(db, db_lock=shared_lock)
        phone_alert_repo = PhonePriceAlertEventRepository(db, db_lock=shared_lock)

        # 1) shadow_trades: 2,350 条 >14d 已平仓 + 50 条近期已平仓 + 40 条 60 天前开仓但仍 OPEN (closed_at IS NULL)
        old_closed_iso = (now - timedelta(days=20)).isoformat()
        recent_closed_iso = (now - timedelta(days=5)).isoformat()
        ancient_open_iso = (now - timedelta(days=60)).isoformat()

        shadow_rows = []
        for i in range(2350):
            shadow_rows.append(
                (f"closed-old-{i}", f"opp-old-{i}", "baseline", "BTCUSDT", ancient_open_iso, old_closed_iso, 0, "{}")
            )
        for i in range(50):
            shadow_rows.append(
                (f"closed-recent-{i}", f"opp-rec-{i}", "baseline", "ETHUSDT", ancient_open_iso, recent_closed_iso, 0, "{}")
            )
        for i in range(40):
            shadow_rows.append(
                (f"open-ancient-{i}", f"opp-open-{i}", "baseline", "SOLUSDT", ancient_open_iso, None, 0, "{}")
            )
        await db.executemany(
            """
            INSERT INTO shadow_trades(id, opportunity_id, variant, symbol, opened_at, closed_at, fake_flag, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            shadow_rows,
        )
        await db.commit()

        # 总开关关闭时必须 0 删除
        monkeypatch.setenv("TAOLI_DB_RETENTION_ENABLED", "0")
        assert await shadow_repo.prune(now, sleep_seconds=0.0) == 0

        # 开启总开关，按默认 14d 分 3 批（1000+1000+350）裁剪
        monkeypatch.setenv("TAOLI_DB_RETENTION_ENABLED", "1")
        deleted_shadow = await shadow_repo.prune(now, batch_size=1000, sleep_seconds=0.001)
        assert deleted_shadow == 2350

        async with db.execute("SELECT COUNT(*) AS c FROM shadow_trades WHERE closed_at IS NULL") as cur:
            assert (await cur.fetchone())["c"] == 40, "所有 OPEN 影子交易（closed_at IS NULL）必须 100% 保留"
        async with db.execute("SELECT COUNT(*) AS c FROM shadow_trades WHERE closed_at IS NOT NULL") as cur:
            assert (await cur.fetchone())["c"] == 50

        # 2) alert_events & phone_price_alert_events: >1,100 条 30d 裁剪
        old_alert_iso = (now - timedelta(days=35)).isoformat()
        new_alert_iso = (now - timedelta(days=10)).isoformat()
        await db.executemany(
            "INSERT INTO alert_events(id, rule_id, opportunity_id, symbol, status, message, created_at) VALUES (?, 'r1', 'o1', 'BTCUSDT', 'sent', 'msg', ?)",
            [(f"ae-old-{i}", old_alert_iso) for i in range(1120)] + [(f"ae-new-{i}", new_alert_iso) for i in range(30)],
        )
        await db.executemany(
            """
            INSERT INTO phone_price_alert_events(
                id, rule_id, symbol, exchange, market_type, price_field, condition,
                target_price, observed_price, status, message, created_at
            ) VALUES (?, 'pr1', 'BTCUSDT', 'binance', 'future', 'last', 'gte', 60000, 60100, 'sent', 'msg', ?)
            """,
            [(f"pa-old-{i}", old_alert_iso) for i in range(1050)] + [(f"pa-new-{i}", new_alert_iso) for i in range(25)],
        )
        await db.commit()

        cutoff_30d = now - timedelta(days=30)
        assert await alert_repo.prune(cutoff_30d, batch_size=1000, sleep_seconds=0.001) == 1120
        assert await phone_alert_repo.prune(cutoff_30d, batch_size=1000, sleep_seconds=0.001) == 1050

        # 3) semi_snapshots 7d 冷归档 + NOT EXISTS 全方位引用保护
        fb_store = SemiFeedbackStore(db)
        expired_ts = now_ms - 10 * 86_400_000  # 10 天前（超过 7d 窗口）
        fresh_ts = now_ms - 2 * 86_400_000

        async def _insert_snap(
            *,
            ts_ms: int,
            group_key: str,
            signal_id: str | None,
            symbol: str,
            tier: str = "J",
            route_key: str = "RK_DEFAULT",
        ) -> int:
            cur = await db.execute(
                """
                INSERT INTO semi_snapshots(
                    ts_ms, event, group_key, wave_id, signal_id, symbol, tier,
                    family, h_star, v_star, score, primary_route_key, params_hash, features_json
                ) VALUES (?, 'ENTER', ?, 'w1', ?, ?, ?, 'HYBRID', '4h', 0.8, 70.0, ?, 'ph1', '{}')
                """,
                (ts_ms, group_key, signal_id, symbol, tier, route_key),
            )
            return int(cur.lastrowid)

        # 注入 1,150 条可安全归档删除的过期非 S 快照 + 10 条新鲜快照
        prunable_ids: list[int] = []
        for i in range(1150):
            prunable_ids.append(
                await _insert_snap(
                    ts_ms=expired_ts - i * 1000,
                    group_key=f"GRP_OLD_{i}",
                    signal_id=f"sig-old-{i}",
                    symbol=f"OLD{i % 97:02d}USDT",
                    tier="J" if i % 2 == 0 else "O",
                    route_key=f"RK_OLD_{i}",
                )
            )
        fresh_id = await _insert_snap(
            ts_ms=fresh_ts,
            group_key="GRP_FRESH",
            signal_id="sig-fresh",
            symbol="FRESHUSDT",
            tier="J",
            route_key="RK_FRESH",
        )

        # 受保护类别 A: S 级强信号
        prot_s_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_S",
            signal_id="sig-s",
            symbol="STIERUSDT",
            tier="S",
            route_key="RK_S",
        )
        # 受保护类别 B: 已打人工标签 semi_labels
        prot_label_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_LBL",
            signal_id="sig-lbl",
            symbol="LBLUSDT",
            route_key="RK_LBL",
        )
        await db.execute(
            """
            INSERT INTO semi_labels(snapshot_id, ts_ms, group_key, symbol, source, label, weight)
            VALUES (?, ?, 'GRP_LBL', 'LBLUSDT', 'web_2a', 'GOOD', 1.0)
            """,
            (prot_label_id, expired_ts),
        )
        # 受保护类别 C1/C2/C3: 未完结 semi_outcomes（pnl_end IS NULL / 仅 2 个视界未满 4 个 / 内存 tracker 跟踪中）
        prot_out_null_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_OUT_NULL",
            signal_id="sig-out-null",
            symbol="OUT1USDT",
            route_key="RK_OUT1",
        )
        await db.execute(
            "INSERT INTO semi_outcomes(snapshot_id, horizon_m, recorded_at_ms, pnl_end) VALUES (?, 15, ?, NULL)",
            (prot_out_null_id, now_ms),
        )
        prot_out_partial_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_OUT_PART",
            signal_id="sig-out-part",
            symbol="OUT2USDT",
            route_key="RK_OUT2",
        )
        for hz in (15, 60):
            await db.execute(
                "INSERT INTO semi_outcomes(snapshot_id, horizon_m, recorded_at_ms, pnl_end) VALUES (?, ?, ?, 0.15)",
                (prot_out_partial_id, hz, now_ms),
            )
        prot_inmem_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_INMEM",
            signal_id="sig-inmem",
            symbol="INMEMUSDT",
            route_key="RK_INMEM",
        )
        fb_store.outcome_tracker._items[prot_inmem_id] = SimpleNamespace(snapshot_id=prot_inmem_id)  # type: ignore[assignment]

        # 对照：已写满 4 个视界且 pnl_end 非空的完结快照应当允许正常归档裁剪
        settled_4hz_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_SETTLED_4",
            signal_id="sig-settled-4",
            symbol="SETTLEDUSDT",
            route_key="RK_SETTLED_4",
        )
        for hz in (15, 60, 240, 480):
            await db.execute(
                "INSERT INTO semi_outcomes(snapshot_id, horizon_m, recorded_at_ms, pnl_end) VALUES (?, ?, ?, 0.22)",
                (settled_4hz_id, hz, now_ms),
            )
        prunable_ids.append(settled_4hz_id)

        # 受保护类别 D: 关联 ACTIVE semi_signals
        prot_active_sig_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_ACT_SIG",
            signal_id="sig-live-active",
            symbol="ACTSIGUSDT",
            route_key="RK_ACT_SIG",
        )
        await db.execute(
            """
            INSERT INTO semi_signals(
                signal_id, signal_key, strategy_type, symbol, pair_type,
                route_json, metrics_json, status, delivery_state,
                expires_at_ms, created_at_ms, updated_at_ms, group_key
            ) VALUES (
                'sig-live-active', 'RK_ACT_SIG', 'SPREAD_REVERSION', 'ACTSIGUSDT', 'FF',
                '{}', '{}', 'ACTIVE', 'active_pushed', ?, ?, ?, 'GRP_ACT_SIG'
            )
            """,
            (now_ms + 3_600_000, expired_ts, now_ms),
        )

        # 受保护类别 E: 关联非终态 astro_drafts (pending / submitting / unknown)；而终态 confirmed 不阻挡裁剪
        prot_draft_ids: list[int] = []
        for idx_d, d_status in enumerate(("pending", "submitting", "unknown")):
            rk_d = f"RK_DRAFT_{d_status.upper()}"
            sid_d = f"sig-draft-{idx_d}"
            snap_d = await _insert_snap(
                ts_ms=expired_ts,
                group_key=f"GRP_DRAFT_{idx_d}",
                signal_id=sid_d,
                symbol=f"DRF{idx_d}USDT",
                route_key=rk_d,
            )
            prot_draft_ids.append(snap_d)
            await db.execute(
                """
                INSERT INTO astro_drafts(
                    draft_id, source, route_key, pair_name, pair_type, expected_action,
                    plan_json, authoritative_pair_json, status, created_at_ms, expires_at_ms, updated_at_ms
                ) VALUES (?, 'web_session', ?, ?, 'FF', 'CREATE_PAUSED', ?, '{}', ?, ?, ?, ?)
                """,
                (
                    f"draft-{d_status}",
                    rk_d,
                    f"DRF{idx_d}",
                    json.dumps({"signal_id": sid_d, "symbol": f"DRF{idx_d}USDT"}),
                    d_status,
                    expired_ts,
                    now_ms + 600_000,
                    now_ms,
                ),
            )
        confirmed_draft_snap_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_DRAFT_CONFIRMED",
            signal_id="sig-draft-confirmed",
            symbol="DRFDONEUSDT",
            route_key="RK_DRAFT_CONFIRMED",
        )
        await db.execute(
            """
            INSERT INTO astro_drafts(
                draft_id, source, route_key, pair_name, pair_type, expected_action,
                plan_json, authoritative_pair_json, status, created_at_ms, expires_at_ms, updated_at_ms
            ) VALUES ('draft-done', 'web_session', 'RK_DRAFT_CONFIRMED', 'DRFDONE', 'FF', 'CREATE_PAUSED', '{}', '{}', 'confirmed', ?, ?, ?)
            """,
            (expired_ts, now_ms, now_ms),
        )
        prunable_ids.append(confirmed_draft_snap_id)

        # 受保护类别 F: 关联 astro_trade_rounds.open_snapshot_id
        prot_round_id = await _insert_snap(
            ts_ms=expired_ts,
            group_key="GRP_ROUND",
            signal_id="sig-round",
            symbol="RNDUSDT",
            route_key="RK_ROUND",
        )
        await db.execute(
            """
            INSERT INTO astro_trade_rounds(
                round_id, card_id, card_name, pair_type, buy_ex, sell_ex,
                status, open_source, opened_at_ms, updated_at_ms, open_snapshot_id
            ) VALUES ('rnd-1', 'c-1', 'RND', 'FF', 'binance', 'bybit', 'OPEN', 'LIVE_OPEN', ?, ?, ?)
            """,
            (expired_ts, now_ms, prot_round_id),
        )
        await db.commit()

        archive_dir = tmp_path / "cold_archives"
        pruned_snaps = await fb_store.archive_and_prune_old_snapshots(
            archive_dir=archive_dir,
            batch_limit=2000,
            chunk_size=500,
            sleep_seconds=0.001,
            now_ms=now_ms,
        )
        assert pruned_snaps == len(prunable_ids)  # 1152 条分 3 批（500+500+152）精准清理

        # 验证冷归档 .jsonl.gz 已完整落盘
        gz_files = list(archive_dir.glob("semi_snapshots_*.jsonl.gz"))
        assert len(gz_files) >= 1
        archived_count = 0
        for gz in gz_files:
            with gzip.open(gz, "rt", encoding="utf-8") as fh:
                archived_count += sum(1 for ln in fh if ln.strip())
        assert archived_count == len(prunable_ids)

        # 验证所有受保护快照 100% 存活、所有可删快照 100% 移除
        protected_expected = {
            fresh_id,
            prot_s_id,
            prot_label_id,
            prot_out_null_id,
            prot_out_partial_id,
            prot_inmem_id,
            prot_active_sig_id,
            *prot_draft_ids,
            prot_round_id,
        }
        async with db.execute("SELECT id FROM semi_snapshots") as cur:
            surviving_ids = {int(r["id"]) for r in await cur.fetchall()}
        assert surviving_ids == protected_expected

        # 3.b) TOCTOU 并发回归锁：模拟在 asyncio.to_thread 写 gzip 冷归档期间，某候选快照突然新增人工打标，写锁内复核必须 100% 拦下误删
        toctou_ids = [
            await _insert_snap(
                ts_ms=expired_ts - 900_000 - k,
                group_key=f"GRP_TOCTOU_{k}",
                signal_id=f"sig-toctou-{k}",
                symbol="TOCTOUUSDT",
                route_key=f"RK_TOCTOU_{k}",
            )
            for k in range(210)
        ]
        await db.commit()
        saved_during_gzip_id = toctou_ids[0]
        real_sf_to_thread = asyncio.to_thread

        async def racing_gzip_to_thread(fn, *args, **kwargs):
            res = await real_sf_to_thread(fn, *args, **kwargs)
            await db.execute(
                """
                INSERT OR IGNORE INTO semi_labels(snapshot_id, ts_ms, group_key, symbol, source, label, weight)
                VALUES (?, ?, 'GRP_TOCTOU_0', 'TOCTOUUSDT', 'web_2a', 'GOOD', 1.0)
                """,
                (saved_during_gzip_id, now_ms),
            )
            await db.commit()
            return res

        monkeypatch.setattr("app.services.semi_feedback_store.asyncio.to_thread", racing_gzip_to_thread)
        pruned_toctou = await fb_store.archive_and_prune_old_snapshots(
            archive_dir=archive_dir,
            batch_limit=500,
            chunk_size=250,
            sleep_seconds=0.0,
            now_ms=now_ms,
        )
        monkeypatch.setattr("app.services.semi_feedback_store.asyncio.to_thread", real_sf_to_thread)
        assert pruned_toctou == 209, "gzip 归档窗口内新增打标的那 1 条快照必须在写锁复核中被保护免删"
        async with db.execute("SELECT id FROM semi_snapshots WHERE id = ?", (saved_during_gzip_id,)) as cur_tc:
            assert (await cur_tc.fetchone()) is not None

        # 4) 验证 maybe_incremental_vacuum 在 INCREMENTAL 模式下安全回收空闲页，且事务内安全跳过
        async with db.execute("PRAGMA auto_vacuum") as cur:
            assert int((await cur.fetchone())[0]) == 2
        ran_vac = await maybe_incremental_vacuum(db, max_pages=500, lock=shared_lock)
        assert ran_vac is True

        await db.execute("BEGIN")
        assert db.in_transaction is True
        assert await maybe_incremental_vacuum(db, max_pages=500, lock=shared_lock) is False
        await db.rollback()

        no_av_db = await connect_database(":memory:")
        try:
            assert await maybe_incremental_vacuum(no_av_db, max_pages=500) is False
        finally:
            await no_av_db.close()
    finally:
        await db.close()

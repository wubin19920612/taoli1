"""半自动 15 秒一屏研判聚合服务（Triage Dossier）。

核心护栏：
1. 全局并发信号量（上限 2 路重研判）+ 3s 按路线结果缓存 + force_refresh 1s 冷却；
2. 并发拉取 6 大区块证据，总硬超时 2.5s，单区块独立降级（ok | degraded | unavailable）绝不整页 500；
3. 历史曲线默认优先读本地 OpportunityHistoryRepository，不足时走轻量 5m/15m K 线（禁用 OI/资费分页，复用共享 httpx 客户端与缓存）。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from time import monotonic
from typing import Any

from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.pair_spread import PairSpreadLegQuery, SUPPORTED_PAIR_SPREAD_EXCHANGES
from app.models.settings import AstroCardSettings, FeeSettings, RiskSettings
from app.services.arb_regime_analyzer import (
    BELOW_P50_FLAG_CODE,
    BOTH_OUTLIER_FLAG_CODE,
    FUNDING_MISMATCH_FLAG_CODE,
    FUNDING_RESET_FLAG_CODE,
    FUNDING_RULE_CHANGE_FLAG_CODE,
    FundingRuleChangeIndex,
    HIGH_P50_FLAG_CODE,
    QUOTE_STALE_FLAG_CODE,
    RollingPremiumFundingMemory,
    TRAP_FLAG_CODE,
    analyze_arb_regime,
)
from app.services.astro_alerts import _same_logical_pair_identity
from app.services.astro_drafts import (
    build_authoritative_paused_pair,
    build_equivalent_bases,
    classify_route_conflict,
)
from app.services.big_spread_alert import (
    big_spread_is_muted,
    matching_exchange_symbol_mutes,
    route_is_muted,
)
from app.services.data_filters import ignored_exchange_set
from app.services.delisting_context import DelistingContextIndex
from app.services.event_intel_context import EventIntelContextReader
from app.services.fake_opportunity import FakeOpportunityScorer, opportunity_keys
from app.services.funding_arbitrage import build_funding_arbitrage_preview
from app.services.funding_edge import current_cycle_funding_edge_pct, next_cycle_funding_edge_pct
from app.services.gate_crossex_hyperliquid import GateCrossExHyperliquidCatalog
from app.services.market_sessions import is_opportunity_tradable
from app.services.orderbook_validator import (
    DEFAULT_LADDER_NOTIONALS,
    NotionalLadderResult,
    OrderBookDepthValidator,
)
from app.services.semi_param_recommender import recommend_astro_params
from app.services.semi_signal_engine import (
    DEFAULT_EXCLUDED_REF_EXCHANGES,
    DEFAULT_EXCLUDED_SIGNAL_EXCHANGES,
    RollingSpreadBaseline,
    baseline_route_key,
    build_venue_anchor,
    compute_immediate_settlement_check,
)
from app.services.spread_engine import build_directional_opportunity

_DOSSIER_CACHE_MAX_ENTRIES = 128
_DOSSIER_CACHE_TTL_SECONDS = 3.0
_FORCE_REFRESH_COOLDOWN_SECONDS = 1.0
_DOSSIER_TOTAL_BUDGET_SECONDS = 2.5
_MAX_SERIES_POINTS = 120


def _downsample_points(points: list[list[float]], max_points: int = _MAX_SERIES_POINTS) -> list[list[float]]:
    if len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    return [points[round(i * step)] for i in range(max_points)]


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * max(0.0, min(1.0, p))
    lo = int(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _history_interval_seconds(hours: int) -> int:
    if hours <= 6:
        return 300  # 5m -> <= 72 pts
    if hours <= 24:
        return 900  # 15m -> <= 96 pts
    return 3600  # 1h -> <= 72 pts


@dataclass(frozen=True)
class DossierRouteSpec:
    symbol: str
    pair_type: str  # FF | SF | FR
    buy_exchange: str
    buy_market_type: MarketType
    sell_exchange: str
    sell_market_type: MarketType
    buy_raw_symbol: str | None = None
    sell_raw_symbol: str | None = None
    buy_hl_dex: str | None = None
    sell_hl_dex: str | None = None
    strategy_type: str = "SPREAD_REVERSION"
    signal_id: str | None = None
    draft_id: str | None = None


class TriageDossierService:
    """并发聚合 6 大研判区块（带信号量、3s 缓存、1s 强刷冷却与 2.5s 总硬超时降级）。"""

    def __init__(
        self,
        *,
        baseline: RollingSpreadBaseline,
        event_intel: EventIntelContextReader,
        max_concurrency: int = 2,
        cache_ttl_seconds: float = _DOSSIER_CACHE_TTL_SECONDS,
        total_budget_seconds: float = _DOSSIER_TOTAL_BUDGET_SECONDS,
        excluded_signal_exchanges: frozenset[str] = DEFAULT_EXCLUDED_SIGNAL_EXCHANGES,
        delisting_index: DelistingContextIndex | None = None,
        premium_funding_memory: RollingPremiumFundingMemory | None = None,
        funding_rule_index: FundingRuleChangeIndex | None = None,
    ) -> None:
        self.baseline = baseline
        self.event_intel = event_intel
        self.delisting_index = delisting_index
        self.premium_funding_memory = premium_funding_memory
        self.funding_rule_index = funding_rule_index
        self.excluded_signal_exchanges = frozenset(
            ex.strip().lower() for ex in excluded_signal_exchanges if ex and ex.strip()
        )
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._cache_ttl = cache_ttl_seconds
        self._total_budget = total_budget_seconds
        self._cache: OrderedDict[tuple[object, ...], tuple[float, dict[str, Any]]] = OrderedDict()
        self._last_force_refresh: OrderedDict[tuple[object, ...], float] = OrderedDict()

    @staticmethod
    def _find_market(
        markets: list[MarketSnapshot],
        *,
        symbol: str,
        exchange: str,
        market_type: MarketType,
        raw_symbol: str | None,
        dex: str | None,
    ) -> MarketSnapshot | None:
        ex_low = exchange.lower()
        sym_up = symbol.upper()
        dex_low = (dex or "").strip().lower()
        candidates = [
            m
            for m in markets
            if m.exchange.lower() == ex_low
            and m.market_type == market_type
            and (m.symbol.upper() == sym_up or (raw_symbol is not None and m.raw_symbol == raw_symbol))
            and (not raw_symbol or m.raw_symbol == raw_symbol)
            and (not dex_low or (m.dex or "main").lower() == dex_low)
        ]
        if not candidates and raw_symbol:
            candidates = [
                m
                for m in markets
                if m.exchange.lower() == ex_low
                and m.market_type == market_type
                and m.symbol.upper() == sym_up
            ]
        return max(candidates, key=lambda m: m.timestamp, default=None)

    def _resolve_live_opportunity(
        self,
        spec: DossierRouteSpec,
        markets: list[MarketSnapshot],
        opportunities: list[Opportunity],
        fee_settings: FeeSettings,
    ) -> Opportunity | None:
        buy_ex = spec.buy_exchange.lower()
        sell_ex = spec.sell_exchange.lower()
        sym_up = spec.symbol.upper()
        for opp in opportunities:
            if (
                opp.symbol.upper() == sym_up
                and opp.buy_exchange.lower() == buy_ex
                and opp.buy_market_type == spec.buy_market_type
                and opp.sell_exchange.lower() == sell_ex
                and opp.sell_market_type == spec.sell_market_type
                and (not spec.buy_raw_symbol or opp.buy_raw_symbol == spec.buy_raw_symbol)
                and (not spec.sell_raw_symbol or opp.sell_raw_symbol == spec.sell_raw_symbol)
            ):
                return opp

        buy_m = self._find_market(
            markets,
            symbol=spec.symbol,
            exchange=buy_ex,
            market_type=spec.buy_market_type,
            raw_symbol=spec.buy_raw_symbol,
            dex=spec.buy_hl_dex,
        )
        sell_m = self._find_market(
            markets,
            symbol=spec.symbol,
            exchange=sell_ex,
            market_type=spec.sell_market_type,
            raw_symbol=spec.sell_raw_symbol,
            dex=spec.sell_hl_dex,
        )
        if buy_m is None or sell_m is None:
            return None
        mode = "FF" if (spec.buy_market_type == MarketType.FUTURE and spec.sell_market_type == MarketType.FUTURE) else "SF"
        return build_directional_opportunity(
            buy_m,
            sell_m,
            mode=mode,  # type: ignore[arg-type]
            buy_fee_pct=fee_settings.fee_for(buy_ex, spec.buy_market_type),
            sell_fee_pct=fee_settings.fee_for(sell_ex, spec.sell_market_type),
            safety_slippage_pct=fee_settings.safety_slippage_pct,
            validate_identity=False,
        )

    async def build_dossier(
        self,
        app_state: Any,
        spec: DossierRouteSpec,
        *,
        hours: int = 24,
        force_refresh: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = now or datetime.now(UTC)
        now_ms = int(current.timestamp() * 1000)
        now_s = int(current.timestamp())
        hours_clamped = 6 if hours <= 6 else (72 if hours >= 72 else 24)
        cache_key = (
            spec.symbol.upper(),
            spec.pair_type.upper(),
            spec.buy_exchange.lower(),
            spec.buy_market_type.value,
            spec.buy_raw_symbol or "",
            (spec.buy_hl_dex or "main").lower(),
            spec.sell_exchange.lower(),
            spec.sell_market_type.value,
            spec.sell_raw_symbol or "",
            (spec.sell_hl_dex or "main").lower(),
            hours_clamped,
            spec.strategy_type,
        )
        now_mono = monotonic()
        if force_refresh:
            last_force = self._last_force_refresh.get(cache_key)
            if last_force is not None and (now_mono - last_force) < _FORCE_REFRESH_COOLDOWN_SECONDS:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    return cached[1]
            self._last_force_refresh[cache_key] = now_mono
            self._last_force_refresh.move_to_end(cache_key)
            while len(self._last_force_refresh) > _DOSSIER_CACHE_MAX_ENTRIES:
                self._last_force_refresh.popitem(last=False)
        else:
            cached = self._cache.get(cache_key)
            if cached is not None and (now_mono - cached[0]) < self._cache_ttl:
                self._cache.move_to_end(cache_key)
                return cached[1]

        async with self._sem:
            dossier = await self._assemble(
                app_state,
                spec,
                hours=hours_clamped,
                force_refresh=force_refresh,
                now=current,
                now_ms=now_ms,
                now_s=now_s,
            )

        self._cache[cache_key] = (monotonic(), dossier)
        self._cache.move_to_end(cache_key)
        while len(self._cache) > _DOSSIER_CACHE_MAX_ENTRIES:
            self._cache.popitem(last=False)
        return dossier

    async def _assemble(
        self,
        app_state: Any,
        spec: DossierRouteSpec,
        *,
        hours: int,
        force_refresh: bool,
        now: datetime,
        now_ms: int,
        now_s: int,
    ) -> dict[str, Any]:
        store = getattr(app_state, "snapshot_store", None)
        markets: list[MarketSnapshot] = store.get_all_markets() if store is not None else []
        opportunities: list[Opportunity] = store.get_opportunities() if store is not None else []

        settings_repo = getattr(app_state, "settings_repo", None)
        risk_settings = await settings_repo.get_risk_settings() if settings_repo is not None else RiskSettings()
        fee_settings = getattr(getattr(app_state, "market_collector", None), "fee_settings", None) or FeeSettings()
        card_settings = None
        if settings_repo is not None:
            if hasattr(settings_repo, "find_astro_card_settings"):
                card_settings = await settings_repo.find_astro_card_settings()
            elif hasattr(settings_repo, "get_astro_card_settings"):
                card_settings = await settings_repo.get_astro_card_settings()
        if card_settings is None:
            app_settings = getattr(app_state, "settings", None)
            card_settings = getattr(app_settings, "astro_card_settings", None) or AstroCardSettings()

        opp = self._resolve_live_opportunity(spec, markets, opportunities, fee_settings)
        ignored = ignored_exchange_set(risk_settings)
        fake_scorer: FakeOpportunityScorer | None = getattr(app_state, "fake_opportunity_scorer", None)
        frozen_keys = frozenset(fake_scorer.frozen) if fake_scorer is not None else frozenset()
        anchor_max_age = max(30.0, float(risk_settings.stale_after_seconds))

        # 同步轻量区块：跨所锚定价带 + Event-Intel 红灯 + 24h 内存基线
        anchor = build_venue_anchor(
            markets,
            symbol=spec.symbol,
            buy_exchange=spec.buy_exchange,
            buy_market_type=spec.buy_market_type,
            sell_exchange=spec.sell_exchange,
            sell_market_type=spec.sell_market_type,
            now=now,
            ignored_exchanges=ignored,
            excluded_ref_exchanges=DEFAULT_EXCLUDED_REF_EXCHANGES | self.excluded_signal_exchanges,
            max_age_seconds=anchor_max_age,
            frozen_market_keys=frozen_keys,
        )
        intel_ctx = self.event_intel.get_symbol_context(
            spec.symbol,
            exchanges=(spec.buy_exchange, spec.sell_exchange),
            buy_raw_symbol=opp.buy_raw_symbol if opp else spec.buy_raw_symbol,
            sell_raw_symbol=opp.sell_raw_symbol if opp else spec.sell_raw_symbol,
            buy_hl_dex=opp.buy_dex if opp else spec.buy_hl_dex,
            sell_hl_dex=opp.sell_dex if opp else spec.sell_hl_dex,
            now_ms=now_ms,
        )
        rk = baseline_route_key(
            opp.type.value if opp else ("SF" if spec.pair_type.upper() == "SF" else "FF"),
            spec.symbol,
            spec.buy_exchange,
            spec.buy_market_type.value,
            spec.sell_exchange,
            spec.sell_market_type.value,
        )
        base_stats = self.baseline.stats(
            rk, current_spread_pct=opp.open_spread_pct if opp else None, now_s=now_s
        )
        pf_mem: RollingPremiumFundingMemory | None = (
            self.premium_funding_memory or getattr(app_state, "premium_funding_memory", None)
        )
        fr_idx: FundingRuleChangeIndex | None = (
            self.funding_rule_index or getattr(app_state, "funding_rule_index", None)
        )
        sym_markets = [m for m in markets if m.symbol.upper() == spec.symbol.upper()]
        regime = analyze_arb_regime(
            symbol=spec.symbol,
            buy_exchange=spec.buy_exchange,
            buy_market_type=spec.buy_market_type,
            sell_exchange=spec.sell_exchange,
            sell_market_type=spec.sell_market_type,
            markets=sym_markets,
            opp=opp,
            baseline_p50_pct=base_stats.p50,
            delta_from_p50_pct=base_stats.delta_from_p50_pct,
            strategy_type=spec.strategy_type,
            memory=pf_mem,
            funding_rule_index=fr_idx,
            excluded_exchanges=ignored | self.excluded_signal_exchanges,
            now=now,
        )

        # 4 路并发异步上游子任务（每路带独立超时，且整体受 2.5s 硬预算约束）
        async def _load_depth() -> tuple[str, NotionalLadderResult | None, str]:
            validator: OrderBookDepthValidator | None = getattr(app_state, "orderbook_validator", None)
            if validator is None or opp is None:
                return "unavailable", None, "实时机会或订单簿适配器未就绪"
            try:
                ladder_kwargs: dict[str, Any] = {
                    "notionals": DEFAULT_LADDER_NOTIONALS,
                    "leg_timeout_seconds": 1.8,
                    "force_refresh": force_refresh,
                }
                if regime.ladder_funding_override_pct is not None:
                    ladder_kwargs["funding_edge_override_pct"] = regime.ladder_funding_override_pct
                try:
                    res = await asyncio.wait_for(
                        validator.evaluate_notional_ladder(opp, risk_settings, **ladder_kwargs),
                        timeout=2.0,
                    )
                except TypeError:
                    ladder_kwargs.pop("funding_edge_override_pct", None)
                    res = await asyncio.wait_for(
                        validator.evaluate_notional_ladder(opp, risk_settings, **ladder_kwargs),
                        timeout=2.0,
                    )
                return ("ok" if res.ok else "degraded"), res, "；".join(res.blockers)
            except TimeoutError:
                return "degraded", None, "订单簿拉取超时(2.0s)"
            except Exception as exc:  # noqa: BLE001
                return "degraded", None, f"订单簿查询异常: {type(exc).__name__}"

        async def _load_history() -> tuple[str, dict[str, Any]]:
            points: list[list[float]] = []
            source_name = "local_opportunity_history"
            hist_repo = getattr(app_state, "history_repo", None)
            since_dt = now - timedelta(hours=hours)
            if hist_repo is not None:
                try:
                    rows = await asyncio.wait_for(
                        hist_repo.list(
                            symbol=spec.symbol.upper(),
                            since=since_dt,
                            limit=500,
                        ),
                        timeout=0.8,
                    )
                    for r in rows:
                        if (
                            r.buy_exchange.lower() == spec.buy_exchange.lower()
                            and r.sell_exchange.lower() == spec.sell_exchange.lower()
                            and r.buy_market_type == spec.buy_market_type.value
                            and r.sell_market_type == spec.sell_market_type.value
                        ):
                            ts_ms = int(r.observed_at.timestamp() * 1000)
                            points.append([ts_ms, round(float(r.open_spread_pct), 4)])
                    points.sort(key=lambda item: item[0])
                except Exception:  # noqa: BLE001
                    points = []

            # 本地记录少于 12 点时，使用轻量单页 5m/15m K 线补齐（禁用 OI 与实时大包）
            factory = getattr(app_state, "pair_spread_query_service_factory", None)
            if (
                len(points) < 12
                and factory is not None
                and spec.buy_exchange.lower() in SUPPORTED_PAIR_SPREAD_EXCHANGES
                and spec.sell_exchange.lower() in SUPPORTED_PAIR_SPREAD_EXCHANGES
            ):
                svc = factory()
                try:
                    leg1 = PairSpreadLegQuery(
                        exchange=spec.buy_exchange.lower(),
                        symbol=(opp.buy_raw_symbol if opp and opp.buy_raw_symbol else spec.buy_raw_symbol or spec.symbol),
                        market_type=spec.buy_market_type,
                        dex=spec.buy_hl_dex,
                    )
                    leg2 = PairSpreadLegQuery(
                        exchange=spec.sell_exchange.lower(),
                        symbol=(opp.sell_raw_symbol if opp and opp.sell_raw_symbol else spec.sell_raw_symbol or spec.symbol),
                        market_type=spec.sell_market_type,
                        dex=spec.sell_hl_dex,
                    )
                    qres = await asyncio.wait_for(
                        svc.query(
                            leg1,
                            leg2,
                            hours=hours,
                            interval_seconds=_history_interval_seconds(hours),
                            include_current=False,
                            include_series=True,
                            include_open_interest=False,
                        ),
                        timeout=1.8,
                    )
                    pts = [
                        [int(p.timestamp.timestamp() * 1000), round(float(p.open_spread_pct), 4)]
                        for p in (qres.points or ())
                        if p.open_spread_pct is not None and isfinite(p.open_spread_pct)
                    ]
                    if pts:
                        points = pts
                        source_name = "exchange_light_kline"
                except TimeoutError:
                    return "degraded", {
                        "source": source_name,
                        "hours": hours,
                        "points": _downsample_points(points),
                        "baseline": base_stats.to_dict(),
                        "error": "轻量历史 K 线查询超时(1.8s)",
                    }
                except Exception as exc:  # noqa: BLE001
                    return "degraded", {
                        "source": source_name,
                        "hours": hours,
                        "points": _downsample_points(points),
                        "baseline": base_stats.to_dict(),
                        "error": f"历史查询降级: {type(exc).__name__}",
                    }
                finally:
                    close = getattr(svc, "aclose", None)
                    if close is not None:
                        await close()

            vals = sorted(p[1] for p in points)
            cur_val = opp.open_spread_pct if opp else None
            summary_stats = {
                "sample_count": len(vals),
                "p10": round(_percentile(vals, 0.10), 4) if vals else base_stats.p10,
                "p50": round(_percentile(vals, 0.50), 4) if vals else base_stats.p50,
                "p90": round(_percentile(vals, 0.90), 4) if vals else base_stats.p90,
                "min": round(vals[0], 4) if vals else base_stats.min_val,
                "max": round(vals[-1], 4) if vals else base_stats.max_val,
                "current_percentile": (
                    round(sum(1 for v in vals if v <= cur_val) / len(vals) * 100.0, 1)
                    if (vals and cur_val is not None)
                    else base_stats.current_percentile
                ),
            }
            return ("ok" if points else "degraded"), {
                "source": source_name,
                "hours": hours,
                "points": _downsample_points(points),
                "stats": summary_stats,
                "baseline": base_stats.to_dict(),
                "error": "" if points else "暂无足够历史样本",
            }

        delisting_idx: DelistingContextIndex | None = (
            self.delisting_index or getattr(app_state, "delisting_context", None)
        )

        async def _load_news() -> tuple[str, list[dict[str, Any]], dict[str, Any] | None, str]:
            items: list[dict[str, Any]] = []
            seen_keys: set[tuple[str, str]] = set()
            delist_flag: dict[str, Any] | None = None
            sym_base = spec.symbol.upper().removesuffix("USDT")
            ann_repo = getattr(app_state, "announcement_repo", None)

            idx = delisting_idx
            if idx is None and ann_repo is not None:
                idx = DelistingContextIndex()
            if idx is not None:
                if ann_repo is not None:
                    try:
                        await asyncio.wait_for(idx.refresh_if_stale(ann_repo, now=now), timeout=0.6)
                    except Exception:  # noqa: BLE001 - 公告索引刷新降级不影响研判主流程
                        pass
                route_hits, other_hits = idx.match_route(
                    spec.symbol,
                    buy_exchange=spec.buy_exchange,
                    buy_market_type=spec.buy_market_type.value,
                    sell_exchange=spec.sell_exchange,
                    sell_market_type=spec.sell_market_type.value,
                    buy_raw_symbol=opp.buy_raw_symbol if opp else spec.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol if opp else spec.sell_raw_symbol,
                    now=now,
                )
                delist_flag = idx.build_red_flag(
                    spec.symbol,
                    buy_exchange=spec.buy_exchange,
                    buy_market_type=spec.buy_market_type.value,
                    sell_exchange=spec.sell_exchange,
                    sell_market_type=spec.sell_market_type.value,
                    buy_raw_symbol=opp.buy_raw_symbol if opp else spec.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol if opp else spec.sell_raw_symbol,
                    now=now,
                )
                for n in (*route_hits, *other_hits):
                    d = n.to_announcement_dict()
                    k = (str(d["exchange"]).lower(), str(d["title"]).strip().lower())
                    if k not in seen_keys:
                        seen_keys.add(k)
                        items.append(d)

            if ann_repo is not None and fr_idx is not None:
                try:
                    await asyncio.wait_for(fr_idx.refresh_if_stale(ann_repo, now=now), timeout=0.4)
                except Exception:  # noqa: BLE001
                    pass
            if ann_repo is not None and len(items) < 8:
                try:
                    anns = await asyncio.wait_for(ann_repo.list(limit=40), timeout=0.9)
                    cutoff = now - timedelta(hours=24)
                    for a in anns:
                        pub = getattr(a, "published_at", None) or getattr(a, "created_at", None)
                        if pub is not None and pub < cutoff:
                            continue
                        syms = [str(s).upper().removesuffix("USDT") for s in (getattr(a, "symbols", None) or ())]
                        title = str(getattr(a, "title_zh", None) or getattr(a, "title", ""))
                        if sym_base in syms or sym_base in title.upper():
                            ex_val = str(getattr(a, "exchange", ""))
                            k = (ex_val.lower(), title[:140].strip().lower())
                            if k in seen_keys:
                                continue
                            seen_keys.add(k)
                            kind_val = getattr(a, "kind", None)
                            items.append({
                                "source": "announcement",
                                "kind": kind_val.value if hasattr(kind_val, "value") else (str(kind_val) if kind_val else None),
                                "exchange": ex_val,
                                "title": title[:140],
                                "published_at": pub.isoformat() if pub else None,
                            })
                            if len(items) >= 8:
                                break
                except Exception as exc:  # noqa: BLE001
                    return "degraded", items, delist_flag, f"公告加载降级: {type(exc).__name__}"
            return "ok", items, delist_flag, ""

        async def _load_astro() -> tuple[str, list[dict[str, Any]], bool, str]:
            client = getattr(app_state, "astro_client", None)
            if client is None:
                return "unavailable", [], True, "Astro 客户端未配置"
            try:
                list_fn = getattr(client, "list_pairs_cached", None) or client.list_pairs
                pairs = await asyncio.wait_for(list_fn(), timeout=1.5)
                hl_cat = getattr(getattr(app_state, "astro_alert_service", None), "hl_gc_catalog", None)
                hl_gc_ok = True
                if hl_cat is not None and opp is not None:
                    try:
                        hl_gc_ok = await asyncio.wait_for(hl_cat.supports_opportunity(opp), timeout=0.5)
                    except Exception:  # noqa: BLE001
                        hl_gc_ok = True
                return "ok", list(pairs), hl_gc_ok, ""
            except TimeoutError:
                return "degraded", [], True, "Astro 卡片列表超时(1.5s)"
            except Exception as exc:  # noqa: BLE001
                return "degraded", [], True, f"Astro 卡片列表异常: {type(exc).__name__}"

        tasks = [
            asyncio.create_task(_load_depth()),
            asyncio.create_task(_load_history()),
            asyncio.create_task(_load_news()),
            asyncio.create_task(_load_astro()),
        ]
        done, pending = await asyncio.wait(tasks, timeout=self._total_budget)
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        def _unpack(task: asyncio.Task, fallback: Any) -> Any:
            if task in done and not task.cancelled():
                exc = task.exception()
                if exc is None:
                    return task.result()
            return fallback

        depth_status, ladder, depth_err = _unpack(tasks[0], ("degraded", None, "超过研判总预算(2.5s)"))
        hist_status, hist_data = _unpack(
            tasks[1],
            ("degraded", {"source": "none", "hours": hours, "points": [], "stats": {}, "baseline": base_stats.to_dict(), "error": "超过研判总预算"}),
        )
        news_status, news_items, delist_flag, news_err = _unpack(tasks[2], ("degraded", [], None, "超过研判总预算"))
        astro_status, astro_pairs, hl_gc_supported, astro_err = _unpack(tasks[3], ("degraded", [], True, "超过研判总预算"))

        # 若 _load_news 刚刷新了资费周期变更索引，或 base_stats.p50 缺失但历史库有 p50，用最新内存缓存重算一次 regime（<0.2ms）
        hist_stats_p50 = (hist_data.get("stats") or {}).get("p50")
        if fr_idx is not None or (base_stats.p50 is None and hist_stats_p50 is not None):
            effective_p50 = base_stats.p50 if base_stats.p50 is not None else hist_stats_p50
            effective_delta = base_stats.delta_from_p50_pct if base_stats.p50 is not None else None
            regime = analyze_arb_regime(
                symbol=spec.symbol,
                buy_exchange=spec.buy_exchange,
                buy_market_type=spec.buy_market_type,
                sell_exchange=spec.sell_exchange,
                sell_market_type=spec.sell_market_type,
                markets=sym_markets,
                opp=opp,
                baseline_p50_pct=effective_p50,
                delta_from_p50_pct=effective_delta,
                strategy_type=spec.strategy_type,
                memory=pf_mem,
                funding_rule_index=fr_idx,
                excluded_exchanges=ignored | self.excluded_signal_exchanges,
                now=now,
            )

        # 区块 5：资金费率 + 近端结算净入账 + Event-Intel 上下文
        funding_block: dict[str, Any] = {
            "status": "ok" if opp is not None else "unavailable",
            "fetched_at_ms": now_ms,
            "buy_funding_rate_pct": opp.funding_rate_buy_pct if opp else None,
            "sell_funding_rate_pct": opp.funding_rate_sell_pct if opp else None,
            "buy_next_funding_pct": opp.funding_next_rate_buy_pct if opp else None,
            "sell_next_funding_pct": opp.funding_next_rate_sell_pct if opp else None,
            "buy_interval_hours": opp.buy_funding_interval_hours if opp else None,
            "sell_interval_hours": opp.sell_funding_interval_hours if opp else None,
            "current_cycle_edge_pct": current_cycle_funding_edge_pct(opp) if opp else None,
            "next_cycle_edge_pct": next_cycle_funding_edge_pct(opp) if opp else None,
            "immediate_settlement": None,
            "event_intel": intel_ctx.to_dict(),
            "recent_announcements": news_items,
            "news_status": news_status,
            "news_error": news_err,
        }
        if opp is not None:
            schedule_cache = getattr(app_state, "binance_trading_schedule_cache", None)
            trading_schedule = schedule_cache.get_cached() if schedule_cache is not None else None
            # 若任一腿处于整点重置防抖态，用防抖有效费率构造只读副本代入近端结算预览，防止重置瞬时归零渲染绿色“近端结算通过”冲突框
            guarded_sym_markets = list(sym_markets)
            if regime.buy_leg.reset_suspected or regime.sell_leg.reset_suspected:
                guarded_sym_markets = []
                for m in sym_markets:
                    ex_l = m.exchange.lower()
                    if (
                        regime.buy_leg.reset_suspected
                        and ex_l == spec.buy_exchange.lower()
                        and m.market_type == spec.buy_market_type
                        and regime.buy_leg.effective_funding_rate_pct is not None
                    ):
                        guarded_sym_markets.append(
                            m.model_copy(
                                update={
                                    "funding_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                                    "funding_next_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                                }
                            )
                        )
                    elif (
                        regime.sell_leg.reset_suspected
                        and ex_l == spec.sell_exchange.lower()
                        and m.market_type == spec.sell_market_type
                        and regime.sell_leg.effective_funding_rate_pct is not None
                    ):
                        guarded_sym_markets.append(
                            m.model_copy(
                                update={
                                    "funding_rate_pct": regime.sell_leg.effective_funding_rate_pct,
                                    "funding_next_rate_pct": regime.sell_leg.effective_funding_rate_pct,
                                }
                            )
                        )
                    else:
                        guarded_sym_markets.append(m)
            f_preview = build_funding_arbitrage_preview(
                guarded_sym_markets,
                now=now,
                trading_schedule=trading_schedule,
            )
            matched_fc = next(
                (
                    c
                    for c in f_preview.candidates
                    if c.long_exchange.lower() == spec.buy_exchange.lower()
                    and c.short_exchange.lower() == spec.sell_exchange.lower()
                    and c.long_market_type == spec.buy_market_type.value
                    and c.short_market_type == spec.sell_market_type.value
                ),
                None,
            )
            if matched_fc is not None:
                settle_dict = compute_immediate_settlement_check(matched_fc, now).to_dict()
                if regime.code == "PRICED_IN_FUNDING_TRAP" and settle_dict.get("ok"):
                    settle_dict["ok"] = False
                    settle_dict["reason"] = "高溢价资费错配僵局（防抖/4h净息逆风），近端结算校验不放行"
                funding_block["immediate_settlement"] = settle_dict

        # 区块 6：Astro 现存卡片态势 + 推荐建卡参数 + 同路线冲突预览
        recommended = None
        conflict_preview: dict[str, Any] | None = None
        same_symbol_cards: list[dict[str, Any]] = []
        max_lev = getattr(getattr(app_state, "settings", None), "mobile_max_leverage", 10)
        if opp is not None:
            recommended = recommend_astro_params(
                opp,
                strategy_type=spec.strategy_type,
                card_settings=card_settings,
                baseline=base_stats,
                ladder=ladder,
                hl_gc_supported=hl_gc_supported,
                max_leverage_limit=max_lev,
            )
            eq_bases = build_equivalent_bases(
                recommended.pair_name,
                symbol=spec.symbol,
                buy_raw_symbol=opp.buy_raw_symbol,
                sell_raw_symbol=opp.sell_raw_symbol,
            )
            probe_pair: dict[str, Any] | None = None
            is_reverse_sf = (
                opp.type == OpportunityType.SF
                and opp.buy_market_type == MarketType.FUTURE
                and opp.sell_market_type == MarketType.SPOT
            )
            if not is_reverse_sf:
                probe_pair, _probe_errs = build_authoritative_paused_pair(
                    pair_type=recommended.pair_type,
                    pair_name=recommended.pair_name,
                    buy_exchange=opp.buy_exchange,
                    sell_exchange=opp.sell_exchange,
                    card_variant=recommended.card_variant,
                    open_spread_pct=recommended.open_spread_pct,
                    close_spread_pct=recommended.close_spread_pct,
                    max_trade_usdt=recommended.max_trade_usdt,
                    min_notional=recommended.min_notional,
                    max_notional=recommended.max_notional,
                    leverage=recommended.leverage,
                    disable_close=recommended.disable_close,
                    strategy_intent=recommended.strategy_intent,
                    buy_raw_symbol=opp.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    buy_hl_dex=opp.buy_dex,
                    sell_hl_dex=opp.sell_dex,
                    regression_value=recommended.regression_value,
                    max_leverage=max_lev,
                    hl_gc_supported=hl_gc_supported,
                )
            if astro_pairs and probe_pair is not None:
                res_conf = classify_route_conflict(astro_pairs, probe_pair, equivalent_bases=eq_bases)
                conflict_preview = {
                    "action": res_conf.action,
                    "existing_card_id": res_conf.expected_card_id,
                    "existing_card_name": res_conf.existing_card.get("name") if res_conf.existing_card else None,
                    "reason": res_conf.reason,
                }
                for card in astro_pairs:
                    if _same_logical_pair_identity(card, probe_pair, eq_bases):
                        same_symbol_cards.append({
                            "id": card.get("id"),
                            "name": card.get("name"),
                            "type": card.get("type"),
                            "buyEx": card.get("buyEx"),
                            "sellEx": card.get("sellEx"),
                            "status": card.get("status"),
                            "disableOpen": card.get("disableOpen"),
                            "disableClose": card.get("disableClose"),
                            "openPosition": card.get("openPosition"),
                            "closePosition": card.get("closePosition"),
                            "aExPosition": card.get("aExPosition"),
                            "bExPosition": card.get("bExPosition"),
                        })

        # 区块 1：结论与红绿灯（汇总所有硬红灯、套利结构判别与软提醒）
        hard_flags: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags if f.severity == "hard"]
        soft_warnings: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags if f.severity != "hard"]
        if delist_flag is not None:
            soft_warnings.insert(0, delist_flag)
        if regime.code == "PRICED_IN_FUNDING_TRAP":
            hard_flags.insert(
                0,
                {
                    "code": TRAP_FLAG_CODE,
                    "severity": "hard",
                    "title": "高溢价错配僵局 · 正反皆不宜",
                    "detail": regime.headline,
                },
            )
        else:
            if (
                (regime.hourly_net_funding_pct is not None and regime.hourly_net_funding_pct <= -0.15)
                or (regime.expected_4h_net_funding_pct is not None and regime.expected_4h_net_funding_pct <= -0.50)
            ):
                soft_warnings.append({
                    "code": FUNDING_MISMATCH_FLAG_CODE,
                    "severity": "warning",
                    "title": (
                        f"资费逆风/周期错配 ({regime.interval_mismatch})"
                        if regime.interval_mismatch
                        else "资费显著逆风"
                    ),
                    "detail": (
                        f"周期对齐每小时净资费 {regime.hourly_net_funding_pct or 0.0:+.2f}%/h，"
                        f"未来 4h 预计净资费 {regime.expected_4h_net_funding_pct or 0.0:+.2f}%"
                    ),
                })
            if regime.buy_leg.reset_suspected or regime.sell_leg.reset_suspected:
                soft_warnings.append({
                    "code": FUNDING_RESET_FLAG_CODE,
                    "severity": "warning",
                    "title": "刚过结算整点（费率重置防抖中）",
                    "detail": "刚结算后瞬时归零不计作顺风，已按近期有效费率与溢价保守折算",
                })
        if regime.rule_change_active:
            soft_warnings.append({
                "code": FUNDING_RULE_CHANGE_FLAG_CODE,
                "severity": "warning",
                "title": "资费周期/费率上限切换窗口",
                "detail": (
                    regime.funding_rule_changes[0]["title"][:120]
                    if regime.funding_rule_changes
                    else "近 60 分钟监测到合约结算周期跳变，注意均衡价差阶跃重定价"
                ),
            })
        # PREMIUM_COLLAPSE_LAG 状态下旧 24h 基线尚未换血，豁免高 P50 / 跌破 P50 告警避免左右互搏
        if regime.code != "PREMIUM_COLLAPSE_LAG":
            if regime.structural_high_p50 and regime.code != "PRICED_IN_FUNDING_TRAP":
                soft_warnings.append({
                    "code": HIGH_P50_FLAG_CODE,
                    "severity": "warning",
                    "title": f"高 P50 结构性贴水（24h 中位 {(base_stats.p50 if base_stats.p50 is not None else (hist_data.get('stats') or {}).get('p50') or 0.0):+.2f}%）",
                    "detail": "价差常态停留在高位而非 0% 附近，大概率由资金费率或流动性溢价驱动，难以回归归零",
                })
            if regime.below_baseline_p50:
                soft_warnings.append({
                    "code": BELOW_P50_FLAG_CODE,
                    "severity": "warning",
                    "title": "当前价差已跌破 24h 中位数 P50",
                    "detail": "当前开仓价差低于 24h 常态中位，不再处于脉冲高位，请谨慎追入",
                })
        if anchor.outlier_leg == "both":
            soft_warnings.append({
                "code": BOTH_OUTLIER_FLAG_CODE,
                "severity": "warning",
                "title": "双腿均相对全市场偏离（非单所插针）",
                "detail": "买卖两腿均明显偏离跨所锚定价带中位，需结合溢价与资费结构复核",
            })
        hit_excluded = sorted({spec.buy_exchange.lower(), spec.sell_exchange.lower()} & self.excluded_signal_exchanges)
        if hit_excluded:
            soft_warnings.append({
                "code": "EXCLUDED_SIGNAL_EXCHANGE",
                "severity": "warning",
                "title": f"含默认排除所 ({', '.join(hit_excluded)})",
                "detail": "该交易所已被半自动主动信号流默认排除，请额外核实滑点、深度与脱锚风险",
            })
        user_muted_ex = {ex.strip().lower() for ex in risk_settings.triage_muted_exchanges if ex and ex.strip()}
        hit_user_muted_ex = sorted({spec.buy_exchange.lower(), spec.sell_exchange.lower()} & user_muted_ex)
        if hit_user_muted_ex:
            soft_warnings.append({
                "code": "USER_MUTED_EXCHANGE",
                "severity": "warning",
                "title": f"含已拉黑交易所 ({', '.join(hit_user_muted_ex)})",
                "detail": "该交易所已被您加入研判黑名单（已屏蔽主动提醒，可在「黑名单」中随时移除）",
            })
        hit_user_muted_ex_sym = [
            ex
            for ex in matching_exchange_symbol_mutes(
                spec.symbol,
                spec.buy_exchange,
                spec.sell_exchange,
                risk_settings,
                now,
            )
            if ex not in user_muted_ex
        ]
        if hit_user_muted_ex_sym:
            soft_warnings.append({
                "code": "USER_MUTED_EXCHANGE_SYMBOL",
                "severity": "warning",
                "title": f"含已屏蔽所+标的 ({spec.symbol.upper()} @ {', '.join(hit_user_muted_ex_sym)})",
                "detail": "该交易所上的此标的已被您加入研判黑名单（仅屏蔽该所该币，不影响其他所或其他币，可在「黑名单」中随时移除）",
            })
        if opp is not None:
            if not is_opportunity_tradable(opp, now):
                hard_flags.append({"code": "MARKET_CLOSED", "severity": "hard", "title": "标的当前休市", "detail": "不可开仓"})
            is_frozen = "frozen_leg" in (opp.fake_reasons or ())
            if not is_frozen and fake_scorer is not None:
                b_key, s_key = opportunity_keys(opp)
                is_frozen = b_key in fake_scorer.frozen or s_key in fake_scorer.frozen
            if is_frozen:
                hard_flags.append({"code": "FROZEN_LEG", "severity": "hard", "title": "单腿盘口静止冻结", "detail": "疑似死盘口假价差"})
            if opp.buy_market_type == MarketType.FUTURE and opp.sell_market_type == MarketType.SPOT:
                soft_warnings.append({"code": "REVERSE_SF_INVENTORY", "severity": "warning", "title": "反向 SF（卖现货）", "detail": "需确认具备现货底仓或借币额度"})
        if conflict_preview and conflict_preview["action"] == "BLOCKED_ACTIVE_OR_HOLDING":
            hard_flags.append({"code": "ASTRO_CONFLICT_CARD", "severity": "hard", "title": "Astro 存在同路线运行/持仓卡", "detail": conflict_preview["reason"]})

        quote_age_ms = max(0, int((now - opp.last_seen_at).total_seconds() * 1000)) if opp else None
        if quote_age_ms is not None and quote_age_ms > 30_000:
            soft_warnings.append({
                "code": QUOTE_STALE_FLAG_CODE,
                "severity": "warning",
                "title": f"报价已陈旧（{int(quote_age_ms // 1000)}s 前）",
                "detail": "快照报价距今超过 30 秒，请以实时盘口阶梯为准或点刷新重检",
            })
        if regime.code == "MANUAL_REVIEW" and not hard_flags and not soft_warnings:
            soft_warnings.append({
                "code": "REGIME_MANUAL_REVIEW",
                "severity": "warning",
                "title": "盘面结构混合，需人工复核",
                "detail": regime.headline,
            })

        is_muted = (
            bool(hit_user_muted_ex)
            or route_is_muted(spec.symbol, spec.buy_exchange, spec.sell_exchange, risk_settings, now)
            or (opp is not None and big_spread_is_muted(opp, risk_settings, now))
        )
        if hard_flags:
            verdict_level = "RED_BLOCKED"
            verdict_label = (
                "高溢价资费错配僵局 · 正反皆不宜"
                if any(f.get("code") == TRAP_FLAG_CODE for f in hard_flags)
                else "存在硬红灯，严禁盲开"
            )
        elif soft_warnings or depth_status != "ok":
            verdict_level = "AMBER_CAUTION"
            verdict_label = "需人工复核提醒项"
        else:
            verdict_level = "GREEN_FOCUS"
            verdict_label = "核心门禁通过，可重点评估"

        depth_block: dict[str, Any] = {
            "status": depth_status,
            "fetched_at_ms": ladder.fetched_at_ms if ladder else now_ms,
            "error": depth_err,
            "top_open_pct": ladder.top_open_pct if ladder else None,
            "funding_label": regime.ladder_funding_label,
            "buy_depth_usdt": ladder.buy_depth_usdt if ladder else None,
            "sell_depth_usdt": ladder.sell_depth_usdt if ladder else None,
            "min_depth_usdt": ladder.min_depth_usdt if ladder else None,
            "buy_book_age_ms": ladder.buy_book_age_ms if ladder else None,
            "sell_book_age_ms": ladder.sell_book_age_ms if ladder else None,
            "max_positive_edge_usdt": ladder.max_positive_edge_usdt if ladder else 0.0,
            "tiers": [
                {
                    "notional_usdt": t.notional_usdt,
                    "buy_filled_usdt": round(t.buy_filled_usdt, 2),
                    "sell_filled_usdt": round(t.sell_filled_usdt, 2),
                    "fully_filled": t.fully_filled,
                    "buy_vwap": t.buy_vwap,
                    "sell_vwap": t.sell_vwap,
                    "executable_open_pct": round(t.executable_open_pct, 4) if t.executable_open_pct is not None else None,
                    "slippage_loss_pct": round(t.slippage_loss_pct, 4) if t.slippage_loss_pct is not None else None,
                    "cost_pct": round(t.cost_pct, 4),
                    "funding_edge_pct": round(t.funding_edge_pct, 4),
                    "spread_net_edge_pct": (
                        round(t.spread_net_edge_pct, 4)
                        if t.spread_net_edge_pct is not None
                        else (round(t.executable_open_pct - t.cost_pct, 4) if t.executable_open_pct is not None else None)
                    ),
                    "net_edge_pct": round(t.net_edge_pct, 4) if t.net_edge_pct is not None else None,
                }
                for t in (ladder.tiers if ladder else ())
            ],
        }

        return {
            "generated_at_ms": now_ms,
            "quote_age_ms": quote_age_ms,
            "signal_id": spec.signal_id,
            "draft_id": spec.draft_id,
            "route": {
                "symbol": spec.symbol.upper(),
                "pair_type": recommended.pair_type if recommended else spec.pair_type.upper(),
                "buy_exchange": spec.buy_exchange.lower(),
                "buy_market_type": spec.buy_market_type.value,
                "buy_raw_symbol": opp.buy_raw_symbol if opp else spec.buy_raw_symbol,
                "buy_hl_dex": opp.buy_dex if opp else spec.buy_hl_dex,
                "sell_exchange": spec.sell_exchange.lower(),
                "sell_market_type": spec.sell_market_type.value,
                "sell_raw_symbol": opp.sell_raw_symbol if opp else spec.sell_raw_symbol,
                "sell_hl_dex": opp.sell_dex if opp else spec.sell_hl_dex,
                "open_spread_pct": round(opp.open_spread_pct, 4) if opp else None,
                "close_spread_pct": round(opp.close_spread_pct, 4) if opp else None,
                "fee_adjusted_open_pct": round(opp.fee_adjusted_open_pct, 4) if opp else None,
                "buy_ask": opp.buy_ask if opp else None,
                "sell_bid": opp.sell_bid if opp else None,
            },
            "verdict": {
                "status": "ok" if opp is not None else "unavailable",
                "fetched_at_ms": now_ms,
                "strategy_type": spec.strategy_type,
                "level": verdict_level,
                "label": verdict_label,
                "muted": is_muted,
                "hard_flags": hard_flags,
                "soft_warnings": soft_warnings,
            },
            "regime_analysis": regime.to_dict(),
            "depth_ladder": depth_block,
            "venue_anchor": {
                "status": "ok" if anchor.ladder else "unavailable",
                "fetched_at_ms": now_ms,
                **anchor.to_dict(),
            },
            "spread_history": {
                "status": hist_status,
                "fetched_at_ms": now_ms,
                **hist_data,
            },
            "funding_and_events": funding_block,
            "astro_context": {
                "status": astro_status,
                "fetched_at_ms": now_ms,
                "error": astro_err,
                "same_symbol_cards": same_symbol_cards,
                "conflict_preview": conflict_preview,
                "recommended_params": recommended.to_dict() if recommended else None,
            },
        }

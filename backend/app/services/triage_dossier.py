"""半自动 15 秒一屏研判聚合服务（Triage Dossier）。

核心护栏：
1. 全局并发信号量（上限 2 路重研判）+ 3s 按路线结果缓存 + force_refresh 1s 冷却；
2. 并发拉取 6 大区块证据，总硬超时 2.5s，单区块独立降级（ok | degraded | unavailable）绝不整页 500；
3. 历史曲线默认优先读本地 OpportunityHistoryRepository，不足时走轻量 5m/15m K 线（禁用 OI/资费分页，复用共享 httpx 客户端与缓存）。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import inspect
from math import isfinite
from time import monotonic
from typing import Any

from app.models.funding_arbitrage import FundingArbitrageSettings
from app.models.market import MarketSnapshot, MarketType
from app.models.market_identity import utc
from app.models.opportunity import Opportunity, OpportunityType
from app.models.pair_spread import PairSpreadLegQuery, SUPPORTED_PAIR_SPREAD_EXCHANGES
from app.models.settings import (
    AstroCardSettings,
    FeeSettings,
    RiskSettings,
    effective_leg_hl_dex,
    exchange_rule_matches,
)
from app.services.arb_regime_analyzer import (
    BELOW_P50_FLAG_CODE,
    BOTH_OUTLIER_FLAG_CODE,
    CAP_MISMATCH_FLAG_CODE,
    FUNDING_MISMATCH_FLAG_CODE,
    FUNDING_RESET_FLAG_CODE,
    FUNDING_RULE_CHANGE_FLAG_CODE,
    FundingRuleChangeIndex,
    HIGH_P50_FLAG_CODE,
    QUOTE_STALE_FLAG_CODE,
    RollingPremiumFundingMemory,
    TRAP_FLAG_CODE,
    _market_pf_key,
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
from app.services.dividend_context import DividendContextIndex
from app.services.event_intel_context import EventIntelContextReader
from app.services.exchange_open_gate import (
    CODE_SPOT_EXIT_LIQUIDITY_BLOCKED,
    CODE_SPOT_EXIT_PRICE_LIMIT_BLOCKED,
    ExchangeOpenGateIndex,
    LivePriceLimitSnapshot,
    RouteMaxLeverage,
    RouteOpenGateReport,
    check_cached_route_delist_block,
)
from app.services.fake_opportunity import FakeOpportunityScorer, opportunity_keys
from app.services.funding_arbitrage import (
    build_funding_arbitrage_preview,
    evaluate_funding_arbitrage_pair,
)
from app.services.funding_interval_transition import (
    BEIJING_TZ,
    FundingIntervalTransitionTracker,
    LegIntervalTransitionState,
)
from app.services.funding_edge import current_cycle_funding_edge_pct, next_cycle_funding_edge_pct
from app.services.gate_crossex_hyperliquid import GateCrossExHyperliquidCatalog
from app.services.market_sessions import is_opportunity_tradable, is_tradfi_symbol_session_open
from app.services.orderbook_validator import (
    DEFAULT_LADDER_NOTIONALS,
    NotionalLadderResult,
    OrderBookDepthValidator,
    _apply_funding_override,
)
from app.services.pair_validation import validate_pair
from app.services.semi_param_recommender import recommend_astro_params
from app.services.triage_equilibrium import (
    DEFAULT_TARGET_RR,
    RawSpreadSample,
    analyze_route_equilibrium,
    normalize_target_rr,
)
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
_DOSSIER_META_DB_TIMEOUT_SECONDS = 0.8
_DOSSIER_CANCEL_GRACE_SECONDS = 0.25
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


_PRICE_PERF_MAX_POINTS = 96


def _resolve_pair_query_legs(
    spec: DossierRouteSpec,
    opp: Opportunity | None,
    buy_leg: MarketSnapshot | None,
    sell_leg: MarketSnapshot | None,
) -> tuple[PairSpreadLegQuery, PairSpreadLegQuery, float]:
    """统一解析买卖腿 PairSpreadLegQuery 与跨倍率 leg2_multiplier（与 spread_history 同源）。"""
    buy_mult = float(
        opp.buy_price_multiplier
        if opp is not None
        else (buy_leg.symbol_alias_price_multiplier if buy_leg is not None else 1.0)
    )
    sell_mult = float(
        opp.sell_price_multiplier
        if opp is not None
        else (sell_leg.symbol_alias_price_multiplier if sell_leg is not None else 1.0)
    )
    # pair_spread_query 内部按 leg2_close = raw / leg2_multiplier 计算，
    # 与 canonical = raw * price_multiplier 对齐得 leg2_multiplier = buy_mult / sell_mult
    leg2_mult = (
        buy_mult / sell_mult
        if (isfinite(buy_mult) and isfinite(sell_mult) and buy_mult > 0 and sell_mult > 0)
        else 1.0
    )

    def _norm_leg_dex(val: str | None) -> str | None:
        cleaned = (val or "").strip()
        return cleaned if (cleaned and cleaned.lower() != "main") else None

    leg1_sym = (
        (opp.buy_raw_symbol if opp and opp.buy_raw_symbol else None)
        or (buy_leg.raw_symbol if buy_leg and buy_leg.raw_symbol else None)
        or spec.buy_raw_symbol
        or spec.symbol
    )
    leg2_sym = (
        (opp.sell_raw_symbol if opp and opp.sell_raw_symbol else None)
        or (sell_leg.raw_symbol if sell_leg and sell_leg.raw_symbol else None)
        or spec.sell_raw_symbol
        or spec.symbol
    )
    leg1 = PairSpreadLegQuery(
        exchange=spec.buy_exchange.lower(),
        symbol=leg1_sym,
        market_type=spec.buy_market_type,
        dex=_norm_leg_dex((opp.buy_dex if opp else None) or (buy_leg.dex if buy_leg else None) or spec.buy_hl_dex),
    )
    leg2 = PairSpreadLegQuery(
        exchange=spec.sell_exchange.lower(),
        symbol=leg2_sym,
        market_type=spec.sell_market_type,
        dex=_norm_leg_dex((opp.sell_dex if opp else None) or (sell_leg.dex if sell_leg else None) or spec.sell_hl_dex),
    )
    return leg1, leg2, leg2_mult


def _extract_aligned_live_prices(
    opp: Opportunity | None,
    buy_leg: MarketSnapshot | None,
    sell_leg: MarketSnapshot | None,
    leg2_mult: float,
    *,
    now: datetime,
) -> tuple[float | None, float | None]:
    """提取与 PairSpreadPoint.leg1_close/leg2_close 同单位的实时买卖腿价格（过旧快照不拼接）。"""
    if opp is not None:
        age_s = (now - opp.last_seen_at).total_seconds()
        if age_s <= 120.0:
            buy_p = float(opp.buy_ask) if (opp.buy_ask is not None and isfinite(opp.buy_ask) and opp.buy_ask > 0) else None
            sell_raw = float(opp.sell_bid) if (opp.sell_bid is not None and isfinite(opp.sell_bid) and opp.sell_bid > 0) else None
            sell_p = sell_raw / leg2_mult if (sell_raw is not None and leg2_mult > 0 and isfinite(leg2_mult)) else None
            if buy_p is not None and sell_p is not None and isfinite(buy_p) and isfinite(sell_p):
                return buy_p, sell_p

    if buy_leg is not None and sell_leg is not None:
        b_age = (now - buy_leg.observed_at).total_seconds()
        s_age = (now - sell_leg.observed_at).total_seconds()
        if b_age <= 120.0 and s_age <= 120.0:
            b_mid = float(buy_leg.ask) if (buy_leg.ask and buy_leg.ask > 0) else None
            s_raw = float(sell_leg.bid) if (sell_leg.bid and sell_leg.bid > 0) else None
            if b_mid is not None and s_raw is not None and leg2_mult > 0 and isfinite(b_mid) and isfinite(s_raw):
                return b_mid, s_raw / leg2_mult
    return None, None


def _build_price_performance_unavailable(
    *,
    now_ms: int,
    hours: int,
    buy_exchange: str,
    sell_exchange: str,
    status: str = "unavailable",
    error: str = "",
) -> dict[str, Any]:
    return {
        "status": status,
        "fetched_at_ms": now_ms,
        "hours": hours,
        "source": "none",
        "error": error,
        "buy_exchange": buy_exchange.lower(),
        "sell_exchange": sell_exchange.lower(),
        "changes": {
            "buy": {"h1": None, "h4": None, "h24": None},
            "sell": {"h1": None, "h4": None, "h24": None},
        },
        "series": [],
        "amplitude_pct": None,
        "diff_pct": None,
        "buy_total_pct": None,
        "sell_total_pct": None,
        "series_span_hours": 0.0,
        "is_new_listing": False,
    }


def _build_price_performance_block(
    raw_points: Sequence[Any],
    *,
    now_ms: int,
    hours: int,
    interval_seconds: int,
    buy_live_price: float | None,
    sell_live_price: float | None,
    buy_exchange: str,
    sell_exchange: str,
    source: str = "exchange_light_kline",
) -> dict[str, Any]:
    """基于对齐后的 PairSpreadPoint 序列计算 1h/4h/24h 涨跌幅与归 0% 累计涨跌幅曲线（<=96 点）。"""
    by_ts: dict[int, tuple[float, float]] = {}
    for p in raw_points:
        ts_dt = getattr(p, "bucket_at", None)
        b_raw = getattr(p, "leg1_close", None)
        s_raw = getattr(p, "leg2_close", None)
        if ts_dt is None or b_raw is None or s_raw is None:
            continue
        b_val = float(b_raw)
        s_val = float(s_raw)
        if not (isfinite(b_val) and isfinite(s_val) and b_val > 0 and s_val > 0):
            continue
        ts_ms = int(ts_dt.timestamp() * 1000)
        by_ts[ts_ms] = (b_val, s_val)

    merged: list[tuple[int, float, float]] = [
        (ts, vals[0], vals[1]) for ts, vals in sorted(by_ts.items(), key=lambda kv: kv[0])
    ]
    if not merged:
        return _build_price_performance_unavailable(
            now_ms=now_ms,
            hours=hours,
            buy_exchange=buy_exchange,
            sell_exchange=sell_exchange,
            status="degraded",
            error="暂无足够历史 K 线样本",
        )

    if (
        buy_live_price is not None
        and sell_live_price is not None
        and isfinite(buy_live_price)
        and isfinite(sell_live_price)
        and buy_live_price > 0
        and sell_live_price > 0
        and now_ms > merged[-1][0]
    ):
        merged.append((now_ms, buy_live_price, sell_live_price))

    first_ts, buy_0, sell_0 = merged[0]
    ref_ts, cur_buy, cur_sell = merged[-1]
    span_hours = max(0.0, (ref_ts - first_ts) / 3_600_000.0)
    bar_tol = int(max(interval_seconds, 60) * 1_250)

    def _window_change(col_idx: int, duration_ms: int, min_tol_ms: int) -> float | None:
        # 新币时长保护固定使用 min_tol_ms（不随 72h 的 1h bar_tol 放大，防上线几分钟新币误返假 h1/h4）
        if first_ts > (ref_ts - duration_ms) + min_tol_ms:
            return None
        # 匹配容差按窗口长度 1/3 封顶，避免 1h K 线在 :31~:59 把当前整点误当作 1h 起点
        tol_ms = min(max(min_tol_ms, bar_tol), duration_ms // 3)
        target_ts = ref_ts - duration_ms
        best_pt: tuple[int, float, float] | None = None
        best_diff = tol_ms + 1
        for pt in merged:
            if pt[0] >= ref_ts:
                continue
            d = abs(pt[0] - target_ts)
            if d < best_diff:
                best_diff = d
                best_pt = pt
        if best_pt is None or best_diff > tol_ms:
            return None
        base_val = best_pt[col_idx]
        cur_val = cur_buy if col_idx == 1 else cur_sell
        if base_val <= 0 or not isfinite(base_val):
            return None
        return round((cur_val - base_val) / base_val * 100.0, 4)

    changes = {
        "buy": {
            "h1": _window_change(1, 3_600_000, 18 * 60_000),
            "h4": _window_change(1, 4 * 3_600_000, 20 * 60_000),
            "h24": _window_change(1, 24 * 3_600_000, 30 * 60_000),
        },
        "sell": {
            "h1": _window_change(2, 3_600_000, 18 * 60_000),
            "h4": _window_change(2, 4 * 3_600_000, 20 * 60_000),
            "h24": _window_change(2, 24 * 3_600_000, 30 * 60_000),
        },
    }

    series_raw: list[list[float]] = []
    for ts, bp, sp in merged:
        b_pct = round((bp - buy_0) / buy_0 * 100.0, 4)
        s_pct = round((sp - sell_0) / sell_0 * 100.0, 4)
        series_raw.append([ts, b_pct, s_pct, bp, sp])
    series = _downsample_points(series_raw, max_points=_PRICE_PERF_MAX_POINTS)

    if len(series) >= 2:
        all_pcts = [0.0]
        for pt in series:
            all_pcts.append(pt[1])
            all_pcts.append(pt[2])
        amplitude_pct: float | None = round(max(all_pcts) - min(all_pcts), 4)
        buy_total_pct: float | None = series[-1][1]
        sell_total_pct: float | None = series[-1][2]
        diff_pct: float | None = round(sell_total_pct - buy_total_pct, 4)
    else:
        amplitude_pct = None
        buy_total_pct = series[-1][1] if series else None
        sell_total_pct = series[-1][2] if series else None
        diff_pct = round(sell_total_pct - buy_total_pct, 4) if (buy_total_pct is not None and sell_total_pct is not None) else None

    return {
        "status": "ok" if len(series) >= 2 else "degraded",
        "fetched_at_ms": now_ms,
        "hours": hours,
        "source": source,
        "error": "" if len(series) >= 2 else "有效 K 线点数不足",
        "buy_exchange": buy_exchange.lower(),
        "sell_exchange": sell_exchange.lower(),
        "changes": changes,
        "series": series,
        "amplitude_pct": amplitude_pct,
        "diff_pct": diff_pct,
        "buy_total_pct": buy_total_pct,
        "sell_total_pct": sell_total_pct,
        "series_span_hours": round(span_hours, 2),
        "is_new_listing": hours >= 24 and span_hours < 23.0,
    }


def _build_premium_series_60m(
    *,
    pf_mem: RollingPremiumFundingMemory | None,
    spec: DossierRouteSpec,
    buy_leg: MarketSnapshot | None,
    sell_leg: MarketSnapshot | None,
    opp: Opportunity | None,
    raw_history: Sequence[RawSpreadSample],
    regime_buy_prem: float | None,
    regime_sell_prem: float | None,
    regime_buy_peak: float | None,
    regime_sell_peak: float | None,
    regime_buy_delta_15m: float | None,
    regime_sell_delta_15m: float | None,
    regime_buy_delta_span: int | None,
    regime_sell_delta_span: int | None,
    current_index_diff_pct: float | None,
    now_s: int,
) -> dict[str, Any]:
    """聚合最近 60 分钟 1m 桶的双腿溢价、两所指数差与合约价差，供 Web 同轴联动图直接渲染。"""
    bucket_ms = 60_000
    cur_bucket_ms = (now_s // 60) * bucket_ms
    min_bucket_ms = cur_bucket_ms - 60 * bucket_ms

    buy_map: dict[int, tuple[float | None, float | None]] = {}
    sell_map: dict[int, tuple[float | None, float | None]] = {}
    if pf_mem is not None:
        if spec.buy_market_type == MarketType.FUTURE:
            bk = _market_pf_key(
                spec.buy_exchange,
                spec.buy_market_type,
                spec.symbol,
                buy_leg.raw_symbol if buy_leg else spec.buy_raw_symbol,
                buy_leg.dex if buy_leg else spec.buy_hl_dex,
            )
            for ts_ms, prem, idx_px in pf_mem.series_60m(bk, now_s=now_s):
                buy_map[ts_ms] = (prem, idx_px)
        if spec.sell_market_type == MarketType.FUTURE:
            sk = _market_pf_key(
                spec.sell_exchange,
                spec.sell_market_type,
                spec.symbol,
                sell_leg.raw_symbol if sell_leg else spec.sell_raw_symbol,
                sell_leg.dex if sell_leg else spec.sell_hl_dex,
            )
            for ts_ms, prem, idx_px in pf_mem.series_60m(sk, now_s=now_s):
                sell_map[ts_ms] = (prem, idx_px)

    spread_buckets: dict[int, list[float]] = {}
    for sample in raw_history:
        if sample.ts_ms < min_bucket_ms or sample.ts_ms > cur_bucket_ms + bucket_ms:
            continue
        if not isfinite(sample.open_spread_pct):
            continue
        b_ms = (sample.ts_ms // bucket_ms) * bucket_ms
        if min_bucket_ms <= b_ms <= cur_bucket_ms:
            spread_buckets.setdefault(b_ms, []).append(float(sample.open_spread_pct))
    spread_map: dict[int, float] = {
        b_ms: (sum(vals) / len(vals)) for b_ms, vals in spread_buckets.items() if vals
    }

    # 注入当前实时快照桶（保证最新 1 点与顶部实时指标对齐）
    cur_buy_idx = (
        float(buy_leg.index_price)
        if (buy_leg is not None and buy_leg.index_price is not None and isfinite(buy_leg.index_price) and buy_leg.index_price > 0)
        else None
    )
    cur_sell_idx = (
        float(sell_leg.index_price)
        if (sell_leg is not None and sell_leg.index_price is not None and isfinite(sell_leg.index_price) and sell_leg.index_price > 0)
        else None
    )
    if regime_buy_prem is not None or cur_buy_idx is not None:
        prev_bp, prev_bi = buy_map.get(cur_bucket_ms, (None, None))
        buy_map[cur_bucket_ms] = (
            regime_buy_prem if regime_buy_prem is not None else prev_bp,
            cur_buy_idx if cur_buy_idx is not None else prev_bi,
        )
    if regime_sell_prem is not None or cur_sell_idx is not None:
        prev_sp, prev_si = sell_map.get(cur_bucket_ms, (None, None))
        sell_map[cur_bucket_ms] = (
            regime_sell_prem if regime_sell_prem is not None else prev_sp,
            cur_sell_idx if cur_sell_idx is not None else prev_si,
        )
    if opp is not None and isfinite(opp.open_spread_pct):
        spread_map[cur_bucket_ms] = float(opp.open_spread_pct)

    all_ts = sorted(set(buy_map.keys()) | set(sell_map.keys()) | set(spread_map.keys()))
    if len(all_ts) > 65:
        all_ts = all_ts[-65:]

    points: list[dict[str, Any]] = []
    max_abs_idx_diff: float | None = None
    for ts_ms in all_ts:
        bp, b_idx = buy_map.get(ts_ms, (0.0 if spec.buy_market_type == MarketType.SPOT else None, None))
        sp, s_idx = sell_map.get(ts_ms, (0.0 if spec.sell_market_type == MarketType.SPOT else None, None))
        idx_diff: float | None = None
        if b_idx is not None and s_idx is not None and (b_idx + s_idx) > 0:
            idx_diff = 2.0 * (s_idx - b_idx) / (s_idx + b_idx) * 100.0
        elif ts_ms == cur_bucket_ms and current_index_diff_pct is not None and isfinite(current_index_diff_pct):
            idx_diff = float(current_index_diff_pct)
        if idx_diff is not None and isfinite(idx_diff):
            if max_abs_idx_diff is None or abs(idx_diff) > max_abs_idx_diff:
                max_abs_idx_diff = abs(idx_diff)
        op_sp = spread_map.get(ts_ms)
        points.append({
            "ts_ms": ts_ms,
            "buy_premium_pct": round(bp, 4) if (bp is not None and isfinite(bp)) else None,
            "sell_premium_pct": round(sp, 4) if (sp is not None and isfinite(sp)) else None,
            "index_diff_pct": round(idx_diff, 4) if (idx_diff is not None and isfinite(idx_diff)) else None,
            "open_spread_pct": round(op_sp, 4) if (op_sp is not None and isfinite(op_sp)) else None,
        })

    return {
        "points": points,
        "buy_peak_60m_pct": round(regime_buy_peak, 4) if (regime_buy_peak is not None and isfinite(regime_buy_peak)) else None,
        "sell_peak_60m_pct": round(regime_sell_peak, 4) if (regime_sell_peak is not None and isfinite(regime_sell_peak)) else None,
        "buy_delta_15m_pct": round(regime_buy_delta_15m, 4) if (regime_buy_delta_15m is not None and isfinite(regime_buy_delta_15m)) else None,
        "sell_delta_15m_pct": round(regime_sell_delta_15m, 4) if (regime_sell_delta_15m is not None and isfinite(regime_sell_delta_15m)) else None,
        "buy_delta_span_min": regime_buy_delta_span,
        "sell_delta_span_min": regime_sell_delta_span,
        "max_abs_index_diff_60m_pct": round(max_abs_idx_diff, 4) if max_abs_idx_diff is not None else None,
    }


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
    trigger_mode: str | None = None


@dataclass(frozen=True)
class _DossierBaseEvidence:
    """不可变轻量证据快照（单槽仅保留同币过滤后行情与已算冲突摘要，零全量快照驻留、零共享可变 dict）。"""

    spec: DossierRouteSpec
    now: datetime
    now_ms: int
    now_s: int
    hours: int
    opp: Opportunity | None
    buy_leg: MarketSnapshot | None
    sell_leg: MarketSnapshot | None
    peer_markets: tuple[MarketSnapshot, ...]
    fee_settings: FeeSettings
    card_settings: AstroCardSettings
    risk_settings: RiskSettings
    max_leverage_limit: int
    hl_gc_supported: bool
    frozen_keys: frozenset[tuple[str, str, str]]
    trading_schedule: Any
    anchor_dict: dict[str, Any]
    anchor_has_ladder: bool
    base_stats_fwd: Any
    base_stats_rev: Any
    raw_history: tuple[RawSpreadSample, ...]
    history_source: str
    censored_below_pct: float | None
    hist_status: str
    hist_data: dict[str, Any]
    depth_status: str
    ladder: NotionalLadderResult | None
    depth_err: str
    funding_block: dict[str, Any]
    astro_status: str
    astro_err: str
    conflict_preview: dict[str, Any] | None
    same_symbol_cards: tuple[dict[str, Any], ...]
    hard_flags: tuple[dict[str, Any], ...]
    soft_warnings: tuple[dict[str, Any], ...]
    has_delisting_flag: bool
    is_muted: bool
    verdict_level: str
    verdict_label: str
    regime_code: str
    regime_dict: dict[str, Any]
    ladder_funding_label: str
    open_gate_dict: dict[str, Any] | None = None
    reverse_open_gate_block_reason: str = ""
    premium_series_60m: dict[str, Any] | None = None
    spot_transfers_dict: dict[str, Any] | None = None
    transitions_items: tuple[tuple[tuple[str, str], LegIntervalTransitionState], ...] = ()
    premium_funding_memory: Any = None
    route_max_leverage: RouteMaxLeverage | None = None
    price_performance: dict[str, Any] | None = None
    validation_mode: str = "shadow"
    contract_delist_block_reason: str | None = None


@dataclass
class _InFlightDossier:
    task: asyncio.Task[_DossierBaseEvidence]
    waiters: int = 0


class TriageDossierService:
    """并发聚合 6 大研判区块与高盈亏比平衡点（不可变缓存 + 同 key 并发合并 + 2.5s 总硬超时降级）。"""

    def __init__(
        self,
        *,
        baseline: RollingSpreadBaseline,
        event_intel: EventIntelContextReader,
        max_concurrency: int = 4,
        cache_ttl_seconds: float = _DOSSIER_CACHE_TTL_SECONDS,
        total_budget_seconds: float = _DOSSIER_TOTAL_BUDGET_SECONDS,
        excluded_signal_exchanges: frozenset[str] = DEFAULT_EXCLUDED_SIGNAL_EXCHANGES,
        delisting_index: DelistingContextIndex | None = None,
        dividend_index: DividendContextIndex | None = None,
        premium_funding_memory: RollingPremiumFundingMemory | None = None,
        funding_rule_index: FundingRuleChangeIndex | None = None,
        open_gate_index: ExchangeOpenGateIndex | None = None,
        interval_transition_tracker: FundingIntervalTransitionTracker | None = None,
    ) -> None:
        self.baseline = baseline
        self.event_intel = event_intel
        self.delisting_index = delisting_index
        self.dividend_index = dividend_index
        self.premium_funding_memory = premium_funding_memory
        self.funding_rule_index = funding_rule_index
        self.open_gate_index = open_gate_index
        self.interval_transition_tracker = interval_transition_tracker
        self.excluded_signal_exchanges = frozenset(
            ex.strip().lower() for ex in excluded_signal_exchanges if ex and ex.strip()
        )
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._cache_ttl = cache_ttl_seconds
        self._total_budget = total_budget_seconds
        self._cache: OrderedDict[tuple[object, ...], tuple[float, _DossierBaseEvidence]] = OrderedDict()
        self._in_flight: dict[tuple[object, ...], _InFlightDossier] = {}
        self._last_force_refresh: OrderedDict[tuple[object, ...], float] = OrderedDict()
        # /api/triage/signals 有界响应快照缓存与 Single-Flight 合流表（均上限 32，已登记 cache_census.py）
        self._signals_response_cache: OrderedDict[tuple[object, ...], object] = OrderedDict()
        self._signals_inflight: dict[tuple[object, ...], asyncio.Task[object]] = {}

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
        buy_fee = (
            float(fee_settings.fee_for(buy_ex, spec.buy_market_type))
            if callable(getattr(fee_settings, "fee_for", None))
            else float(fee_settings.spot_fee_pct if spec.buy_market_type == MarketType.SPOT else fee_settings.future_fee_pct)
        )
        sell_fee = (
            float(fee_settings.fee_for(sell_ex, spec.sell_market_type))
            if callable(getattr(fee_settings, "fee_for", None))
            else float(fee_settings.spot_fee_pct if spec.sell_market_type == MarketType.SPOT else fee_settings.future_fee_pct)
        )
        return build_directional_opportunity(
            buy_m,
            sell_m,
            mode=mode,  # type: ignore[arg-type]
            buy_fee_pct=buy_fee,
            sell_fee_pct=sell_fee,
            safety_slippage_pct=fee_settings.safety_slippage_pct,
            validate_identity=False,
        )

    async def fetch_price_performance(
        self,
        app_state: Any,
        spec: DossierRouteSpec,
        *,
        hours: int = 72,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """独立轻量查询双腿 1h/4h/24h 涨跌幅与 24h/72h 累计涨跌幅走势（供前端切 72h 按需调用，零重算研判主链路）。"""
        current = now or datetime.now(UTC)
        now_ms = int(current.timestamp() * 1000)
        perf_hours = 72 if hours >= 72 else 24
        interval_sec = _history_interval_seconds(perf_hours)
        factory = getattr(app_state, "pair_spread_query_service_factory", None)
        if (
            factory is None
            or spec.buy_exchange.lower() not in SUPPORTED_PAIR_SPREAD_EXCHANGES
            or spec.sell_exchange.lower() not in SUPPORTED_PAIR_SPREAD_EXCHANGES
        ):
            return _build_price_performance_unavailable(
                now_ms=now_ms,
                hours=perf_hours,
                buy_exchange=spec.buy_exchange,
                sell_exchange=spec.sell_exchange,
                error="当前交易所组合暂不支持轻量 K 线走势",
            )

        store = getattr(app_state, "snapshot_store", None)
        markets: list[MarketSnapshot] = store.get_all_markets() if store is not None else []
        opportunities: list[Opportunity] = store.get_opportunities() if store is not None else []
        fee_settings = getattr(getattr(app_state, "market_collector", None), "fee_settings", None) or FeeSettings()
        opp = self._resolve_live_opportunity(spec, markets, opportunities, fee_settings)
        buy_leg = self._find_market(
            markets,
            symbol=spec.symbol,
            exchange=spec.buy_exchange.lower(),
            market_type=spec.buy_market_type,
            raw_symbol=(opp.buy_raw_symbol if opp else spec.buy_raw_symbol),
            dex=(opp.buy_dex if opp else spec.buy_hl_dex),
        )
        sell_leg = self._find_market(
            markets,
            symbol=spec.symbol,
            exchange=spec.sell_exchange.lower(),
            market_type=spec.sell_market_type,
            raw_symbol=(opp.sell_raw_symbol if opp else spec.sell_raw_symbol),
            dex=(opp.sell_dex if opp else spec.sell_hl_dex),
        )
        leg1, leg2, leg2_mult = _resolve_pair_query_legs(spec, opp, buy_leg, sell_leg)
        buy_live, sell_live = _extract_aligned_live_prices(opp, buy_leg, sell_leg, leg2_mult, now=current)

        svc = factory()
        try:
            qres = await asyncio.wait_for(
                svc.query(
                    leg1,
                    leg2,
                    hours=perf_hours,
                    interval_seconds=interval_sec,
                    leg2_multiplier=leg2_mult,
                    include_current=False,
                    include_series=True,
                    include_open_interest=False,
                ),
                timeout=2.5,
            )
            return _build_price_performance_block(
                qres.points or (),
                now_ms=now_ms,
                hours=perf_hours,
                interval_seconds=interval_sec,
                buy_live_price=buy_live,
                sell_live_price=sell_live,
                buy_exchange=spec.buy_exchange,
                sell_exchange=spec.sell_exchange,
            )
        except TimeoutError:
            return _build_price_performance_unavailable(
                now_ms=now_ms,
                hours=perf_hours,
                buy_exchange=spec.buy_exchange,
                sell_exchange=spec.sell_exchange,
                status="degraded",
                error="轻量 K 线涨跌幅查询超时(2.5s)",
            )
        except Exception as exc:  # noqa: BLE001
            return _build_price_performance_unavailable(
                now_ms=now_ms,
                hours=perf_hours,
                buy_exchange=spec.buy_exchange,
                sell_exchange=spec.sell_exchange,
                status="degraded",
                error=f"涨跌幅走势降级: {type(exc).__name__}",
            )
        finally:
            close = getattr(svc, "aclose", None)
            if close is not None:
                await close()

    async def build_dossier(
        self,
        app_state: Any,
        spec: DossierRouteSpec,
        *,
        hours: int = 24,
        target_rr: float = DEFAULT_TARGET_RR,
        force_refresh: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = now or datetime.now(UTC)
        now_ms = int(current.timestamp() * 1000)
        now_s = int(current.timestamp())
        hours_clamped = 6 if hours <= 6 else (72 if hours >= 72 else 24)
        rr_norm = normalize_target_rr(target_rr)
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
            (spec.trigger_mode or "").strip().upper(),
        )
        now_mono = monotonic()
        if force_refresh:
            last_force = self._last_force_refresh.get(cache_key)
            if last_force is not None and (now_mono - last_force) < _FORCE_REFRESH_COOLDOWN_SECONDS:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    dossier = self._project_dossier(cached[1], spec=spec, target_rr=rr_norm)
                    return await self._attach_web_card_live_state(dossier, app_state)
            self._last_force_refresh[cache_key] = now_mono
            self._last_force_refresh.move_to_end(cache_key)
            while len(self._last_force_refresh) > _DOSSIER_CACHE_MAX_ENTRIES:
                self._last_force_refresh.popitem(last=False)
        else:
            cached = self._cache.get(cache_key)
            if cached is not None and (now_mono - cached[0]) < self._cache_ttl:
                self._cache.move_to_end(cache_key)
                dossier = self._project_dossier(cached[1], spec=spec, target_rr=rr_norm)
                return await self._attach_web_card_live_state(dossier, app_state)

        async def _run_assemble() -> _DossierBaseEvidence:
            async with self._sem:
                ev = await self._assemble_evidence(
                    app_state,
                    spec,
                    hours=hours_clamped,
                    force_refresh=force_refresh,
                    now=current,
                    now_ms=now_ms,
                    now_s=now_s,
                )
            self._cache[cache_key] = (monotonic(), ev)
            self._cache.move_to_end(cache_key)
            while len(self._cache) > _DOSSIER_CACHE_MAX_ENTRIES:
                self._cache.popitem(last=False)
            return ev

        if force_refresh:
            evidence = await _run_assemble()
            dossier = self._project_dossier(evidence, spec=spec, target_rr=rr_norm)
            return await self._attach_web_card_live_state(dossier, app_state)

        # 引用计数 single-flight：多端同查共享结果；全部调用方断开（如前端快速切卡）时立刻取消任务释放并发槽
        entry = self._in_flight.get(cache_key)
        if entry is None or entry.task.done():
            task = asyncio.create_task(_run_assemble())
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            entry = _InFlightDossier(task=task, waiters=0)
            self._in_flight[cache_key] = entry
        entry.waiters += 1
        try:
            evidence = await asyncio.shield(entry.task)
        finally:
            entry.waiters -= 1
            if entry.waiters <= 0 and not entry.task.done():
                entry.task.cancel()
            if (entry.task.done() or entry.waiters <= 0) and self._in_flight.get(cache_key) is entry:
                self._in_flight.pop(cache_key, None)
        dossier = self._project_dossier(evidence, spec=spec, target_rr=rr_norm)
        return await self._attach_web_card_live_state(dossier, app_state)

    async def _attach_web_card_live_state(self, dossier: dict[str, Any], app_state: Any) -> dict[str, Any]:
        """在 dossier 返回前注入实时 Web 写开关状态与未决操作标记（避免缓存陈旧）。"""
        astro_ctx = dossier.get("astro_context")
        if not isinstance(astro_ctx, dict):
            return dossier
        web_svc = getattr(app_state, "web_astro_card_service", None)
        if web_svc is None:
            astro_ctx.setdefault("web_control_switch", None)
            return dossier
        try:
            cards = astro_ctx.get("same_symbol_cards")
            has_cards = isinstance(cards, list) and bool(cards)
            sw_coro = asyncio.wait_for(web_svc.switch_status(), timeout=_DOSSIER_META_DB_TIMEOUT_SECONDS)
            if has_cards:
                ops_coro = asyncio.wait_for(
                    web_svc._unresolved_ops_by_card(),
                    timeout=_DOSSIER_META_DB_TIMEOUT_SECONDS,
                )
                sw_res, ops_res = await asyncio.gather(sw_coro, ops_coro, return_exceptions=True)
            else:
                sw_res = (await asyncio.gather(sw_coro, return_exceptions=True))[0]
                ops_res = None
            if not isinstance(sw_res, BaseException):
                astro_ctx["web_control_switch"] = sw_res.model_dump(mode="json")
            else:
                astro_ctx.setdefault("web_control_switch", None)
            if has_cards and isinstance(ops_res, dict):
                for item in cards:
                    if not isinstance(item, dict):
                        continue
                    wc = item.get("web_card")
                    cid = str(item.get("id") or "")
                    if isinstance(wc, dict) and cid:
                        uop = ops_res.get(cid)
                        wc["has_unresolved_op"] = bool(uop)
                        wc["unresolved_op_id"] = uop
        except Exception:  # noqa: BLE001
            astro_ctx.setdefault("web_control_switch", None)
        return dossier

    async def _assemble_evidence(
        self,
        app_state: Any,
        spec: DossierRouteSpec,
        *,
        hours: int,
        force_refresh: bool,
        now: datetime,
        now_ms: int,
        now_s: int,
    ) -> _DossierBaseEvidence:
        store = getattr(app_state, "snapshot_store", None)
        markets: list[MarketSnapshot] = store.get_all_markets() if store is not None else []
        opportunities: list[Opportunity] = store.get_opportunities() if store is not None else []

        settings_repo = getattr(app_state, "settings_repo", None)
        risk_settings = RiskSettings()
        funding_settings = FundingArbitrageSettings()
        card_settings = None
        if settings_repo is not None:
            async def _read_risk() -> RiskSettings:
                try:
                    risk_fn = settings_repo.get_risk_settings
                    if "persist_cleanup" in inspect.signature(risk_fn).parameters:
                        coro = risk_fn(persist_cleanup=False)
                    else:
                        coro = risk_fn()
                    return await asyncio.wait_for(
                        coro,
                        timeout=_DOSSIER_META_DB_TIMEOUT_SECONDS,
                    )
                except Exception:  # noqa: BLE001 - SQLite 锁竞争时短超时优先复用缓存风控设置，避免丢静音/黑名单
                    cached_risk = getattr(settings_repo, "_cached_risk_settings", None)
                    return (
                        cached_risk.model_copy(deep=True)
                        if isinstance(cached_risk, RiskSettings)
                        else RiskSettings()
                    )

            async def _read_funding() -> FundingArbitrageSettings:
                getter = getattr(settings_repo, "get_funding_arbitrage_settings", None)
                if not callable(getter):
                    return FundingArbitrageSettings()
                try:
                    loaded = await asyncio.wait_for(getter(), timeout=_DOSSIER_META_DB_TIMEOUT_SECONDS)
                    return loaded if isinstance(loaded, FundingArbitrageSettings) else FundingArbitrageSettings()
                except Exception:  # noqa: BLE001
                    return FundingArbitrageSettings()

            async def _read_card() -> Any:
                getter = getattr(settings_repo, "find_astro_card_settings", None) or getattr(
                    settings_repo, "get_astro_card_settings", None
                )
                if not callable(getter):
                    return None
                try:
                    return await asyncio.wait_for(getter(), timeout=_DOSSIER_META_DB_TIMEOUT_SECONDS)
                except Exception:  # noqa: BLE001
                    return None

            risk_settings, funding_settings, card_settings = await asyncio.gather(
                _read_risk(), _read_funding(), _read_card()
            )
        fee_settings = getattr(getattr(app_state, "market_collector", None), "fee_settings", None) or FeeSettings()
        if card_settings is None:
            app_settings = getattr(app_state, "settings", None)
            card_settings = getattr(app_settings, "astro_card_settings", None) or AstroCardSettings()

        opp = self._resolve_live_opportunity(spec, markets, opportunities, fee_settings)
        buy_leg = self._find_market(
            markets,
            symbol=spec.symbol,
            exchange=spec.buy_exchange.lower(),
            market_type=spec.buy_market_type,
            raw_symbol=(opp.buy_raw_symbol if opp else spec.buy_raw_symbol),
            dex=(opp.buy_dex if opp else spec.buy_hl_dex),
        )
        sell_leg = self._find_market(
            markets,
            symbol=spec.symbol,
            exchange=spec.sell_exchange.lower(),
            market_type=spec.sell_market_type,
            raw_symbol=(opp.sell_raw_symbol if opp else spec.sell_raw_symbol),
            dex=(opp.sell_dex if opp else spec.sell_hl_dex),
        )
        mv = getattr(app_state, "market_validation", None) or getattr(
            getattr(app_state, "astro_alert_service", None), "market_validation", None
        )
        validation_mode = getattr(getattr(mv, "settings", None), "mode", "shadow")
        needs_validation_refresh = (
            opp is not None
            and (
                opp.validation is None
                or utc(opp.validation.expires_at) <= utc(now)
                or opp.validation.registry_revision
                != getattr(mv, "_mutation_epoch", opp.validation.registry_revision)
            )
        )
        if (
            needs_validation_refresh
            and buy_leg is not None
            and sell_leg is not None
            and mv is not None
        ):
            try:
                val = mv.validate(buy_leg, sell_leg, risk_settings)
            except ValueError:
                val = validate_pair(
                    mv.annotate(buy_leg),
                    mv.annotate(sell_leg),
                    huge_spread_pct=risk_settings.huge_spread_pct,
                    stale_after_seconds=risk_settings.stale_after_seconds,
                    max_leg_time_skew_seconds=getattr(
                        getattr(mv, "settings", None), "max_leg_time_skew_seconds", 10
                    ),
                )
            opp = opp.model_copy(
                update={
                    "validation": val,
                    "identity_enforced": mv.should_enforce(val),
                }
            )
        peer_markets = tuple(m for m in markets if m.symbol.upper() == spec.symbol.upper())
        ignored = ignored_exchange_set(risk_settings)
        fake_scorer: FakeOpportunityScorer | None = getattr(app_state, "fake_opportunity_scorer", None)
        frozen_keys = frozenset(fake_scorer.frozen) if fake_scorer is not None else frozenset()
        anchor_max_age = max(30.0, float(risk_settings.stale_after_seconds))

        # 同步轻量区块：跨所锚定价带 + Event-Intel 红灯 + 24h 内存基线（正反向）
        anchor = build_venue_anchor(
            list(peer_markets),
            symbol=spec.symbol,
            buy_exchange=spec.buy_exchange,
            buy_market_type=spec.buy_market_type,
            sell_exchange=spec.sell_exchange,
            sell_market_type=spec.sell_market_type,
            buy_raw_symbol=buy_leg.raw_symbol if buy_leg else spec.buy_raw_symbol,
            sell_raw_symbol=sell_leg.raw_symbol if sell_leg else spec.sell_raw_symbol,
            buy_hl_dex=buy_leg.dex if buy_leg else spec.buy_hl_dex,
            sell_hl_dex=sell_leg.dex if sell_leg else spec.sell_hl_dex,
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
        pair_kind_val = opp.type.value if opp else ("SF" if spec.pair_type.upper() == "SF" else "FF")
        rk = baseline_route_key(
            pair_kind_val,
            spec.symbol,
            spec.buy_exchange,
            spec.buy_market_type.value,
            spec.sell_exchange,
            spec.sell_market_type.value,
        )
        rk_rev = baseline_route_key(
            pair_kind_val,
            spec.symbol,
            spec.sell_exchange,
            spec.sell_market_type.value,
            spec.buy_exchange,
            spec.buy_market_type.value,
        )
        base_stats = self.baseline.stats(
            rk, current_spread_pct=opp.open_spread_pct if opp else None, now_s=now_s
        )
        base_stats_rev = self.baseline.stats(
            rk_rev, current_spread_pct=(-opp.close_spread_pct if opp else None), now_s=now_s
        )
        pf_mem: RollingPremiumFundingMemory | None = (
            self.premium_funding_memory or getattr(app_state, "premium_funding_memory", None)
        )
        fr_idx: FundingRuleChangeIndex | None = (
            self.funding_rule_index or getattr(app_state, "funding_rule_index", None)
        )
        schedule_cache = getattr(app_state, "binance_trading_schedule_cache", None)
        trading_schedule = schedule_cache.get_cached() if schedule_cache is not None else None
        regime = analyze_arb_regime(
            symbol=spec.symbol,
            buy_exchange=spec.buy_exchange,
            buy_market_type=spec.buy_market_type,
            sell_exchange=spec.sell_exchange,
            sell_market_type=spec.sell_market_type,
            markets=list(peer_markets),
            opp=opp,
            buy_market=buy_leg,
            sell_market=sell_leg,
            baseline_p50_pct=base_stats.p50,
            delta_from_p50_pct=base_stats.delta_from_p50_pct,
            strategy_type=spec.strategy_type,
            memory=pf_mem,
            funding_rule_index=fr_idx,
            excluded_exchanges=ignored | self.excluded_signal_exchanges,
            now=now,
            denoise_instant_premium=True,
            trading_schedule=trading_schedule,
        )

        initial_ladder_funding_override = regime.ladder_funding_override_pct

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

        pair_query_factory = getattr(app_state, "pair_spread_query_service_factory", None)
        can_pair_query = (
            pair_query_factory is not None
            and spec.buy_exchange.lower() in SUPPORTED_PAIR_SPREAD_EXCHANGES
            and spec.sell_exchange.lower() in SUPPORTED_PAIR_SPREAD_EXCHANGES
        )
        shared_kline_tasks: dict[int, asyncio.Task[list[Any]]] = {}

        async def _query_shared_kline_points(req_hours: int, timeout_s: float) -> list[Any]:
            task = shared_kline_tasks.get(req_hours)
            if task is None:
                leg1, leg2, leg2_mult = _resolve_pair_query_legs(spec, opp, buy_leg, sell_leg)

                async def _runner() -> list[Any]:
                    svc = pair_query_factory()
                    try:
                        qres = await svc.query(
                            leg1,
                            leg2,
                            hours=req_hours,
                            interval_seconds=_history_interval_seconds(req_hours),
                            leg2_multiplier=leg2_mult,
                            include_current=False,
                            include_series=True,
                            include_open_interest=False,
                        )
                        return list(qres.points or ())
                    finally:
                        close = getattr(svc, "aclose", None)
                        if close is not None:
                            await close()

                task = asyncio.create_task(_runner())
                shared_kline_tasks[req_hours] = task
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)

        async def _load_history() -> tuple[str, dict[str, Any], tuple[RawSpreadSample, ...], str, float | None]:
            points: list[list[float]] = []
            raw_samples: list[RawSpreadSample] = []
            local_width_samples: list[RawSpreadSample] = []
            source_name = "local_opportunity_history"
            censored_below: float | None = 0.5
            hist_repo = getattr(app_state, "history_repo", None)
            since_dt = now - timedelta(hours=hours)
            route_limit = max(500, int(hours * 3600 / 120) + 50)
            if hist_repo is not None:
                try:
                    list_sig = inspect.signature(hist_repo.list)
                    supports_route_sql = "buy_exchange" in list_sig.parameters
                    if supports_route_sql:
                        rows = await asyncio.wait_for(
                            hist_repo.list(
                                symbol=spec.symbol.upper(),
                                buy_exchange=spec.buy_exchange.lower(),
                                sell_exchange=spec.sell_exchange.lower(),
                                buy_market_type=spec.buy_market_type.value,
                                sell_market_type=spec.sell_market_type.value,
                                since=since_dt,
                                limit=route_limit,
                            ),
                            timeout=0.8,
                        )
                    else:
                        rows = await asyncio.wait_for(
                            hist_repo.list(
                                symbol=spec.symbol.upper(),
                                since=since_dt,
                                limit=route_limit,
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
                            op_val = float(r.open_spread_pct)
                            cl_raw = getattr(r, "close_spread_pct", None)
                            cl_val = float(cl_raw) if (cl_raw is not None and isfinite(float(cl_raw))) else None
                            points.append([ts_ms, round(op_val, 4)])
                            sample = RawSpreadSample(ts_ms=ts_ms, open_spread_pct=op_val, close_spread_pct=cl_val)
                            raw_samples.append(sample)
                            if cl_val is not None:
                                local_width_samples.append(sample)
                    points.sort(key=lambda item: item[0])
                    raw_samples.sort(key=lambda s: s.ts_ms)
                except Exception:  # noqa: BLE001
                    points = []
                    raw_samples = []

            # P0-1：若本地记录不足 24 点、时间跨度不足 6h、或疑似 0.5% 左截断，自动走无截断轻量 5m/15m K 线补齐
            local_span_min = (
                (raw_samples[-1].ts_ms - raw_samples[0].ts_ms) / 60_000.0
                if len(raw_samples) >= 2
                else 0.0
            )
            local_min = min((s.open_spread_pct for s in raw_samples), default=None)
            looks_censored = local_min is not None and local_min >= 0.48
            needs_unbiased_kline = len(raw_samples) < 24 or local_span_min < 360.0 or looks_censored

            def _build_summary_stats(series: list[list[float]]) -> dict[str, Any]:
                vals = sorted(p[1] for p in series)
                cur_val = opp.open_spread_pct if opp else None
                return {
                    "sample_count": len(vals),
                    "p10": round(_percentile(vals, 0.10), 4) if vals else base_stats.p10,
                    "p25": round(_percentile(vals, 0.25), 4) if vals else None,
                    "p50": round(_percentile(vals, 0.50), 4) if vals else base_stats.p50,
                    "p75": round(_percentile(vals, 0.75), 4) if vals else None,
                    "p90": round(_percentile(vals, 0.90), 4) if vals else base_stats.p90,
                    "p95": round(_percentile(vals, 0.95), 4) if vals else None,
                    "min": round(vals[0], 4) if vals else base_stats.min_val,
                    "max": round(vals[-1], 4) if vals else base_stats.max_val,
                    "current_percentile": (
                        round(sum(1 for v in vals if v <= cur_val) / len(vals) * 100.0, 1)
                        if (vals and cur_val is not None)
                        else base_stats.current_percentile
                    ),
                }

            if needs_unbiased_kline and can_pair_query:
                try:
                    kline_raw_points = await _query_shared_kline_points(hours, 1.8)
                    kline_pts: list[list[float]] = []
                    kline_raw: list[RawSpreadSample] = []
                    # 若本地样本记录过真实盘口宽，估算一个代表宽挂到 K 线点仅用于平仓宽统计参考（不改变 open_spread）
                    hist_widths = sorted(
                        max(0.0, s.close_spread_pct - s.open_spread_pct)
                        for s in local_width_samples
                        if s.close_spread_pct is not None
                    )
                    med_width = _percentile(hist_widths, 0.60) if len(hist_widths) >= 8 else None
                    for p in kline_raw_points:
                        sp_raw = getattr(p, "spread_pct", None)
                        ts_dt = getattr(p, "bucket_at", None)
                        if sp_raw is not None and ts_dt is not None and isfinite(float(sp_raw)):
                            ts_ms = int(ts_dt.timestamp() * 1000)
                            op_val = float(sp_raw)
                            cl_raw = getattr(p, "close_spread_pct", None)
                            if cl_raw is not None and isfinite(float(cl_raw)):
                                cl_val: float | None = float(cl_raw)
                            elif med_width is not None:
                                cl_val = op_val + med_width
                            else:
                                cl_val = None
                            kline_pts.append([ts_ms, round(op_val, 4)])
                            kline_raw.append(RawSpreadSample(ts_ms=ts_ms, open_spread_pct=op_val, close_spread_pct=cl_val))
                    if kline_pts:
                        kline_pts.sort(key=lambda item: item[0])
                        kline_raw.sort(key=lambda s: s.ts_ms)
                        points = kline_pts
                        raw_samples = kline_raw
                        source_name = "exchange_light_kline"
                        censored_below = None
                except TimeoutError:
                    return (
                        "degraded",
                        {
                            "source": source_name,
                            "hours": hours,
                            "points": _downsample_points(points),
                            "stats": _build_summary_stats(points),
                            "baseline": base_stats.to_dict(),
                            "error": "轻量历史 K 线查询超时(1.8s)",
                        },
                        tuple(raw_samples),
                        source_name,
                        censored_below,
                    )
                except Exception as exc:  # noqa: BLE001
                    return (
                        "degraded",
                        {
                            "source": source_name,
                            "hours": hours,
                            "points": _downsample_points(points),
                            "stats": _build_summary_stats(points),
                            "baseline": base_stats.to_dict(),
                            "error": f"历史查询降级: {type(exc).__name__}",
                        },
                        tuple(raw_samples),
                        source_name,
                        censored_below,
                    )

            summary_stats = _build_summary_stats(points)
            return (
                ("ok" if points else "degraded"),
                {
                    "source": source_name,
                    "hours": hours,
                    "points": _downsample_points(points),
                    "stats": summary_stats,
                    "baseline": base_stats.to_dict(),
                    "error": "" if points else "暂无足够历史样本",
                },
                tuple(raw_samples),
                source_name,
                censored_below,
            )

        async def _load_price_performance() -> dict[str, Any]:
            perf_hours = 72 if hours >= 72 else 24
            if not can_pair_query:
                return _build_price_performance_unavailable(
                    now_ms=now_ms,
                    hours=perf_hours,
                    buy_exchange=spec.buy_exchange,
                    sell_exchange=spec.sell_exchange,
                    error="当前交易所组合暂不支持轻量 K 线走势",
                )
            _, _, leg2_mult = _resolve_pair_query_legs(spec, opp, buy_leg, sell_leg)
            buy_live, sell_live = _extract_aligned_live_prices(opp, buy_leg, sell_leg, leg2_mult, now=now)
            try:
                kline_raw_points = await _query_shared_kline_points(perf_hours, 1.8)
                return _build_price_performance_block(
                    kline_raw_points,
                    now_ms=now_ms,
                    hours=perf_hours,
                    interval_seconds=_history_interval_seconds(perf_hours),
                    buy_live_price=buy_live,
                    sell_live_price=sell_live,
                    buy_exchange=spec.buy_exchange,
                    sell_exchange=spec.sell_exchange,
                )
            except TimeoutError:
                return _build_price_performance_unavailable(
                    now_ms=now_ms,
                    hours=perf_hours,
                    buy_exchange=spec.buy_exchange,
                    sell_exchange=spec.sell_exchange,
                    status="degraded",
                    error="轻量 K 线涨跌幅查询超时(1.8s)",
                )
            except Exception as exc:  # noqa: BLE001
                return _build_price_performance_unavailable(
                    now_ms=now_ms,
                    hours=perf_hours,
                    buy_exchange=spec.buy_exchange,
                    sell_exchange=spec.sell_exchange,
                    status="degraded",
                    error=f"涨跌幅走势降级: {type(exc).__name__}",
                )

        delisting_idx: DelistingContextIndex | None = (
            self.delisting_index or getattr(app_state, "delisting_context", None)
        )
        dividend_idx: DividendContextIndex | None = (
            self.dividend_index or getattr(app_state, "dividend_context", None)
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
            if dividend_idx is not None:
                if ann_repo is not None:
                    try:
                        await asyncio.wait_for(dividend_idx.refresh_if_stale(ann_repo, now=now), timeout=0.5)
                    except Exception:  # noqa: BLE001
                        pass
                div_notices = dividend_idx.match_symbol(
                    spec.symbol,
                    buy_raw_symbol=opp.buy_raw_symbol if opp else spec.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol if opp else spec.sell_raw_symbol,
                    now=now,
                )
                for dn in div_notices:
                    dd = dn.to_announcement_dict()
                    dk = (str(dd["exchange"]).lower(), str(dd["title"]).strip().lower())
                    if dk not in seen_keys:
                        seen_keys.add(dk)
                        items.append(dd)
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

        open_gate_idx: ExchangeOpenGateIndex | None = (
            self.open_gate_index or getattr(app_state, "exchange_open_gate", None)
        )

        async def _load_open_gate() -> tuple[str, LivePriceLimitSnapshot | None, LivePriceLimitSnapshot | None, str]:
            if open_gate_idx is None:
                return "unavailable", None, None, "开仓门禁索引未初始化"
            try:
                b_probe, s_probe = await asyncio.wait_for(
                    open_gate_idx.probe_route_live(
                        buy_exchange=spec.buy_exchange,
                        buy_market_type=spec.buy_market_type,
                        buy_raw_symbol=(opp.buy_raw_symbol if opp else spec.buy_raw_symbol) or (buy_leg.raw_symbol if buy_leg else None),
                        sell_exchange=spec.sell_exchange,
                        sell_market_type=spec.sell_market_type,
                        sell_raw_symbol=(opp.sell_raw_symbol if opp else spec.sell_raw_symbol) or (sell_leg.raw_symbol if sell_leg else None),
                        buy_dex=(opp.buy_dex if opp else spec.buy_hl_dex) or (buy_leg.dex if buy_leg else None),
                        sell_dex=(opp.sell_dex if opp else spec.sell_hl_dex) or (sell_leg.dex if sell_leg else None),
                        force_refresh=force_refresh,
                        timeout_seconds=1.2,
                        now=now,
                    ),
                    timeout=1.4,
                )
                return "ok", b_probe, s_probe, ""
            except TimeoutError:
                return "degraded", None, None, "实时限价探针超时(1.4s)，已回退本地规则评估"
            except Exception as exc:  # noqa: BLE001
                return "degraded", None, None, f"实时限价探针降级: {type(exc).__name__}"

        async def _load_bybit_premium() -> dict[str, float]:
            raw_targets: list[str] = []
            for leg in (buy_leg, sell_leg, *peer_markets):
                if (
                    leg is not None
                    and leg.exchange.lower() == "bybit"
                    and leg.market_type == MarketType.FUTURE
                    and leg.raw_symbol
                ):
                    sym_up = leg.raw_symbol.strip().upper()
                    if sym_up and sym_up not in raw_targets:
                        raw_targets.append(sym_up)
                        if len(raw_targets) >= 4:
                            break
            if not raw_targets:
                return {}
            bybit_adapter = None
            ta_svc = getattr(app_state, "trade_availability_service", None)
            ta_adapters = getattr(ta_svc, "adapters", None)
            if isinstance(ta_adapters, dict):
                bybit_adapter = ta_adapters.get("bybit")
            if bybit_adapter is None:
                collector_adapters = getattr(getattr(app_state, "market_collector", None), "adapters", None)
                if isinstance(collector_adapters, (list, tuple)):
                    bybit_adapter = next(
                        (a for a in collector_adapters if str(getattr(a, "name", "")).lower() == "bybit"),
                        None,
                    )
            fetch_fn = getattr(bybit_adapter, "fetch_live_premium_index_pct", None)
            if not callable(fetch_fn):
                return {}
            try:
                vals = await asyncio.wait_for(
                    asyncio.gather(
                        *(fetch_fn(sym, force_refresh=force_refresh, timeout_seconds=0.9) for sym in raw_targets),
                        return_exceptions=True,
                    ),
                    timeout=1.1,
                )
            except TimeoutError:
                return {}
            except Exception:  # noqa: BLE001 - 单币 Bybit 原生溢价探针降级不影响主研判
                return {}
            out: dict[str, float] = {}
            for sym, val in zip(raw_targets, vals, strict=True):
                if isinstance(val, (int, float)) and isfinite(float(val)):
                    out[sym] = float(val)
            return out

        async def _load_spot_transfers() -> dict[str, Any] | None:
            ta_svc = getattr(app_state, "trade_availability_service", None)
            fetch_summary = getattr(ta_svc, "fetch_spot_transfers_summary", None)
            if not callable(fetch_summary):
                return None
            ref_market = buy_leg or sell_leg
            try:
                return await asyncio.wait_for(
                    fetch_summary(
                        spec.symbol,
                        reference_market=ref_market,
                        per_exchange_timeout=1.1,
                    ),
                    timeout=1.3,
                )
            except TimeoutError:
                return {
                    "status": "degraded",
                    "asset": spec.symbol.upper().removesuffix("USDT"),
                    "fetched_at_ms": now_ms,
                    "error": "各所现货充提查询超时(1.3s)",
                    "any_suspended": False,
                    "suspended_exchanges": [],
                    "venues": [],
                }
            except Exception as exc:  # noqa: BLE001 - 充提聚合降级绝不拖垮主研判
                return {
                    "status": "degraded",
                    "asset": spec.symbol.upper().removesuffix("USDT"),
                    "fetched_at_ms": now_ms,
                    "error": f"各所现货充提查询降级: {type(exc).__name__}",
                    "any_suspended": False,
                    "suspended_exchanges": [],
                    "venues": [],
                }

        iv_tracker: FundingIntervalTransitionTracker | None = (
            self.interval_transition_tracker or getattr(app_state, "interval_transition_tracker", None)
        )

        async def _load_okx_4h_probe() -> None:
            if iv_tracker is None or not iv_tracker.enabled:
                return
            okx_4h_raws = [
                m.raw_symbol
                for m in peer_markets
                if m.exchange.lower() == "okx"
                and m.market_type == MarketType.FUTURE
                and int(m.funding_interval_hours or 8) == 4
            ]
            if not okx_4h_raws:
                return
            await asyncio.gather(
                *(
                    iv_tracker.ensure_okx_4h_default_probed(raw_s, now=now, timeout_seconds=0.9)
                    for raw_s in dict.fromkeys(okx_4h_raws)
                ),
                return_exceptions=True,
            )

        tasks = [
            asyncio.create_task(_load_depth()),
            asyncio.create_task(_load_history()),
            asyncio.create_task(_load_news()),
            asyncio.create_task(_load_astro()),
            asyncio.create_task(_load_open_gate()),
            asyncio.create_task(_load_bybit_premium()),
            asyncio.create_task(_load_spot_transfers()),
            asyncio.create_task(_load_okx_4h_probe()),
            asyncio.create_task(_load_price_performance()),
        ]
        try:
            done, pending = await asyncio.wait(tasks, timeout=self._total_budget)
        except asyncio.CancelledError:
            for t in tasks:
                if t.done():
                    if not t.cancelled():
                        t.exception()
                else:
                    t.cancel()
                    t.add_done_callback(lambda fut: None if fut.cancelled() else fut.exception())
            for st in shared_kline_tasks.values():
                if not st.done():
                    st.cancel()
                    st.add_done_callback(lambda fut: None if fut.cancelled() else fut.exception())
                elif not st.cancelled():
                    st.exception()
            raise
        for p in pending:
            p.cancel()
        if pending:
            # 仅给被取消子任务极短收尾窗口（0.25s），防止不可中断 aiosqlite 查询拖破 2.5s 总预算
            await asyncio.wait(pending, timeout=_DOSSIER_CANCEL_GRACE_SECONDS)
            for p in pending:
                if p.done():
                    if not p.cancelled():
                        p.exception()
                else:
                    p.add_done_callback(lambda fut: None if fut.cancelled() else fut.exception())
        pending_shared = [st for st in shared_kline_tasks.values() if not st.done()]
        for st in shared_kline_tasks.values():
            if st.done() and not st.cancelled():
                st.exception()
        if pending_shared:
            for st in pending_shared:
                st.cancel()
            await asyncio.wait(pending_shared, timeout=_DOSSIER_CANCEL_GRACE_SECONDS)
            for st in pending_shared:
                if st.done():
                    if not st.cancelled():
                        st.exception()
                else:
                    st.add_done_callback(lambda fut: None if fut.cancelled() else fut.exception())

        def _unpack(task: asyncio.Task, fallback: Any) -> Any:
            if task in done and not task.cancelled():
                exc = task.exception()
                if exc is None:
                    return task.result()
            return fallback

        depth_status, ladder, depth_err = _unpack(tasks[0], ("degraded", None, "超过研判总预算(2.5s)"))
        hist_status, hist_data, raw_history, history_source, censored_below_pct = _unpack(
            tasks[1],
            (
                "degraded",
                {"source": "none", "hours": hours, "points": [], "stats": {}, "baseline": base_stats.to_dict(), "error": "超过研判总预算"},
                (),
                "none",
                None,
            ),
        )
        news_status, news_items, delist_flag, news_err = _unpack(tasks[2], ("degraded", [], None, "超过研判总预算"))
        astro_status, astro_pairs, hl_gc_supported, astro_err = _unpack(tasks[3], ("degraded", [], True, "超过研判总预算"))
        open_gate_probe_status, og_buy_probe, og_sell_probe, og_probe_err = _unpack(
            tasks[4], ("degraded", None, None, "超过研判总预算，已回退本地规则评估")
        )
        bybit_live_prems: dict[str, float] = _unpack(tasks[5], {})
        spot_transfers_dict: dict[str, Any] | None = _unpack(tasks[6], None)
        price_performance_dict: dict[str, Any] = _unpack(
            tasks[8],
            _build_price_performance_unavailable(
                now_ms=now_ms,
                hours=72 if hours >= 72 else 24,
                buy_exchange=spec.buy_exchange,
                sell_exchange=spec.sell_exchange,
                status="degraded",
                error="超过研判总预算(2.5s)",
            ),
        )

        # P0-2：将 Bybit 实时原生溢价同步注入局部腿与 peer_markets 副本，并重算纯内存 venue_anchor（<0.1ms），保证四处同源一致
        bybit_prem_updated = False
        if bybit_live_prems:
            if (
                buy_leg is not None
                and buy_leg.exchange.lower() == "bybit"
                and buy_leg.market_type == MarketType.FUTURE
                and buy_leg.raw_symbol.upper() in bybit_live_prems
            ):
                buy_leg = buy_leg.model_copy(
                    update={"premium_index_pct": bybit_live_prems[buy_leg.raw_symbol.upper()]}
                )
                bybit_prem_updated = True
            if (
                sell_leg is not None
                and sell_leg.exchange.lower() == "bybit"
                and sell_leg.market_type == MarketType.FUTURE
                and sell_leg.raw_symbol.upper() in bybit_live_prems
            ):
                sell_leg = sell_leg.model_copy(
                    update={"premium_index_pct": bybit_live_prems[sell_leg.raw_symbol.upper()]}
                )
                bybit_prem_updated = True
            peer_updated = False
            next_peers: list[MarketSnapshot] = []
            for m in peer_markets:
                if (
                    m.exchange.lower() == "bybit"
                    and m.market_type == MarketType.FUTURE
                    and m.raw_symbol.upper() in bybit_live_prems
                ):
                    next_peers.append(
                        m.model_copy(update={"premium_index_pct": bybit_live_prems[m.raw_symbol.upper()]})
                    )
                    peer_updated = True
                else:
                    next_peers.append(m)
            if bybit_prem_updated or peer_updated:
                peer_markets = tuple(next_peers)
                bybit_prem_updated = True
                anchor = build_venue_anchor(
                    list(peer_markets),
                    symbol=spec.symbol,
                    buy_exchange=spec.buy_exchange,
                    buy_market_type=spec.buy_market_type,
                    sell_exchange=spec.sell_exchange,
                    sell_market_type=spec.sell_market_type,
                    buy_raw_symbol=buy_leg.raw_symbol if buy_leg else spec.buy_raw_symbol,
                    sell_raw_symbol=sell_leg.raw_symbol if sell_leg else spec.sell_raw_symbol,
                    buy_hl_dex=buy_leg.dex if buy_leg else spec.buy_hl_dex,
                    sell_hl_dex=sell_leg.dex if sell_leg else spec.sell_hl_dex,
                    now=now,
                    ignored_exchanges=ignored,
                    excluded_ref_exchanges=DEFAULT_EXCLUDED_REF_EXCHANGES | self.excluded_signal_exchanges,
                    max_age_seconds=anchor_max_age,
                    frozen_market_keys=frozen_keys,
                )

        schedule_cache = getattr(app_state, "binance_trading_schedule_cache", None)
        trading_schedule = schedule_cache.get_cached() if schedule_cache is not None else None

        # 构建同币全所周期切换映射（主路线、反手评估与 Top-6 PK 三视图 100% 同源）
        transitions_by_leg_key: dict[tuple[str, str], LegIntervalTransitionState] = {}
        if iv_tracker is not None and iv_tracker.enabled:
            all_tr_mkts: list[MarketSnapshot] = list(peer_markets)
            for leg_m in (buy_leg, sell_leg):
                if leg_m is not None and leg_m not in all_tr_mkts:
                    all_tr_mkts.append(leg_m)
            transitions_by_leg_key = iv_tracker.build_transitions_map(
                all_tr_mkts,
                trading_schedule=trading_schedule,
                now=now,
            )
        buy_transition = (
            transitions_by_leg_key.get((buy_leg.exchange.strip().lower(), buy_leg.raw_symbol.strip().upper()))
            if (buy_leg is not None and buy_leg.market_type == MarketType.FUTURE)
            else None
        )
        sell_transition = (
            transitions_by_leg_key.get((sell_leg.exchange.strip().lower(), sell_leg.raw_symbol.strip().upper()))
            if (sell_leg is not None and sell_leg.market_type == MarketType.FUTURE)
            else None
        )

        # 优先采用无截断轻 K 线历史 P50（或冷启动/基线缺失时回退历史库 P50），消除左截断内存基线与历史图/平衡点卡口径冲突
        hist_stats = hist_data.get("stats") or {}
        hist_stats_p50 = hist_stats.get("p50")
        hist_sample_count = int(hist_stats.get("sample_count") or 0)
        prefer_hist_p50 = (
            hist_stats_p50 is not None
            and isfinite(float(hist_stats_p50))
            and (
                base_stats.p50 is None
                or base_stats.new_listing_no_baseline
                or (history_source == "exchange_light_kline" and hist_sample_count >= 12)
            )
        )
        effective_p50: float | None = float(hist_stats_p50) if prefer_hist_p50 else base_stats.p50
        effective_delta: float | None = (
            (opp.open_spread_pct - effective_p50)
            if (prefer_hist_p50 and opp is not None and effective_p50 is not None)
            else base_stats.delta_from_p50_pct
        )
        if bybit_prem_updated or fr_idx is not None or prefer_hist_p50 or buy_transition is not None or sell_transition is not None:
            regime = analyze_arb_regime(
                symbol=spec.symbol,
                buy_exchange=spec.buy_exchange,
                buy_market_type=spec.buy_market_type,
                sell_exchange=spec.sell_exchange,
                sell_market_type=spec.sell_market_type,
                markets=list(peer_markets),
                opp=opp,
                buy_market=buy_leg,
                sell_market=sell_leg,
                baseline_p50_pct=effective_p50,
                delta_from_p50_pct=effective_delta,
                strategy_type=spec.strategy_type,
                memory=pf_mem,
                funding_rule_index=fr_idx,
                excluded_exchanges=ignored | self.excluded_signal_exchanges,
                buy_transition=buy_transition,
                sell_transition=sell_transition,
                now=now,
                denoise_instant_premium=True,
                trading_schedule=trading_schedule,
            )
            if ladder is not None:
                if regime.ladder_funding_override_pct is not None:
                    ladder = _apply_funding_override(ladder, regime.ladder_funding_override_pct)
                elif initial_ladder_funding_override is not None and opp is not None:
                    base_funding = current_cycle_funding_edge_pct(opp)
                    ladder = _apply_funding_override(
                        ladder,
                        float(base_funding) if (base_funding is not None and isfinite(base_funding)) else 0.0,
                    )

        # #T052: 跨所派息窗口与疑似派息抢跑评估（透传详情页原公告、双腿补息规则对照与扣息净价差）
        dividend_res = None
        if dividend_idx is not None:
            def _leg_prem_dossier(mkt: MarketSnapshot | None) -> float | None:
                if mkt is None or mkt.market_type == MarketType.SPOT:
                    return None
                if mkt.premium_index_pct is not None and isfinite(float(mkt.premium_index_pct)):
                    return float(mkt.premium_index_pct)
                if mkt.mark_price and mkt.index_price and mkt.index_price > 0:
                    return (float(mkt.mark_price) - float(mkt.index_price)) / float(mkt.index_price) * 100.0
                return None

            ref_px_d = None
            for _cand_px in (
                sell_leg.index_price if sell_leg is not None else None,
                buy_leg.index_price if buy_leg is not None else None,
                sell_leg.mark_price if sell_leg is not None else None,
                buy_leg.mark_price if buy_leg is not None else None,
            ):
                if _cand_px is not None and isfinite(float(_cand_px)) and float(_cand_px) > 0:
                    ref_px_d = float(_cand_px)
                    break

            dividend_res = dividend_idx.evaluate_route(
                spec.symbol,
                buy_exchange=spec.buy_exchange,
                buy_market_type=spec.buy_market_type.value,
                buy_raw_symbol=(opp.buy_raw_symbol if opp else spec.buy_raw_symbol),
                buy_hl_dex=(opp.buy_dex if opp else spec.buy_hl_dex),
                sell_exchange=spec.sell_exchange,
                sell_market_type=spec.sell_market_type.value,
                sell_raw_symbol=(opp.sell_raw_symbol if opp else spec.sell_raw_symbol),
                sell_hl_dex=(opp.sell_dex if opp else spec.sell_hl_dex),
                buy_premium_pct=_leg_prem_dossier(buy_leg),
                sell_premium_pct=_leg_prem_dossier(sell_leg),
                buy_funding_rate_pct=(
                    float(buy_leg.funding_rate_pct)
                    if (buy_leg is not None and buy_leg.funding_rate_pct is not None and isfinite(float(buy_leg.funding_rate_pct)))
                    else (opp.funding_rate_buy_pct if opp else None)
                ),
                sell_funding_rate_pct=(
                    float(sell_leg.funding_rate_pct)
                    if (sell_leg is not None and sell_leg.funding_rate_pct is not None and isfinite(float(sell_leg.funding_rate_pct)))
                    else (opp.funding_rate_sell_pct if opp else None)
                ),
                buy_funding_interval_hours=(
                    buy_leg.funding_interval_hours if buy_leg is not None else (opp.buy_funding_interval_hours if opp else None)
                ),
                sell_funding_interval_hours=(
                    sell_leg.funding_interval_hours if sell_leg is not None else (opp.sell_funding_interval_hours if opp else None)
                ),
                open_spread_pct=(opp.open_spread_pct if opp else None),
                ref_price=ref_px_d,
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
            "dividend_guard": (dividend_res.to_payload() if (dividend_res is not None and dividend_res.triggered) else None),
            "recent_announcements": news_items,
            "news_status": news_status,
            "news_error": news_err,
        }
        if opp is not None:
            matched_fc = None
            if buy_leg is not None and sell_leg is not None:
                is_valid_fc_pair = (
                    (buy_leg.market_type == MarketType.SPOT and sell_leg.market_type == MarketType.FUTURE)
                    or (buy_leg.market_type == MarketType.FUTURE and sell_leg.market_type == MarketType.FUTURE)
                )
                has_valid_prices = (
                    isfinite(buy_leg.bid)
                    and isfinite(buy_leg.ask)
                    and isfinite(sell_leg.bid)
                    and isfinite(sell_leg.ask)
                    and buy_leg.bid > 0
                    and buy_leg.ask > 0
                    and sell_leg.bid > 0
                    and sell_leg.ask > 0
                    and buy_leg.bid <= buy_leg.ask
                    and sell_leg.bid <= sell_leg.ask
                )
                if is_valid_fc_pair and has_valid_prices:
                    guarded_buy = buy_leg
                    guarded_sell = sell_leg
                    if (regime.buy_leg.reset_suspected or regime.buy_leg.twap_ramping_suspected) and regime.buy_leg.effective_funding_rate_pct is not None:
                        guarded_buy = buy_leg.model_copy(
                            update={
                                "funding_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                                "funding_next_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                            }
                        )
                    if (regime.sell_leg.reset_suspected or regime.sell_leg.twap_ramping_suspected) and regime.sell_leg.effective_funding_rate_pct is not None:
                        guarded_sell = sell_leg.model_copy(
                            update={
                                "funding_rate_pct": regime.sell_leg.effective_funding_rate_pct,
                                "funding_next_rate_pct": regime.sell_leg.effective_funding_rate_pct,
                            }
                        )
                    fc_kind = "SF" if buy_leg.market_type == MarketType.SPOT else "FF"
                    matched_fc = evaluate_funding_arbitrage_pair(
                        fc_kind,
                        spec.symbol,
                        guarded_buy,
                        guarded_sell,
                        settings=funding_settings,
                        now=now,
                        trading_schedule=trading_schedule,
                        fee_settings=fee_settings,
                    )
            else:
                # 兜底路径：仅当双腿快照未能直接定位时退回整币预览匹配
                guarded_peer_markets = list(peer_markets)
                buy_needs_guard = regime.buy_leg.reset_suspected or regime.buy_leg.twap_ramping_suspected
                sell_needs_guard = regime.sell_leg.reset_suspected or regime.sell_leg.twap_ramping_suspected
                if buy_needs_guard or sell_needs_guard:
                    guarded_peer_markets = []
                    for m in peer_markets:
                        ex_l = m.exchange.lower()
                        if (
                            buy_needs_guard
                            and ex_l == spec.buy_exchange.lower()
                            and m.market_type == spec.buy_market_type
                            and regime.buy_leg.effective_funding_rate_pct is not None
                        ):
                            guarded_peer_markets.append(
                                m.model_copy(
                                    update={
                                        "funding_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                                        "funding_next_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                                    }
                                )
                            )
                        elif (
                            sell_needs_guard
                            and ex_l == spec.sell_exchange.lower()
                            and m.market_type == spec.sell_market_type
                            and regime.sell_leg.effective_funding_rate_pct is not None
                        ):
                            guarded_peer_markets.append(
                                m.model_copy(
                                    update={
                                        "funding_rate_pct": regime.sell_leg.effective_funding_rate_pct,
                                        "funding_next_rate_pct": regime.sell_leg.effective_funding_rate_pct,
                                    }
                                )
                            )
                        else:
                            guarded_peer_markets.append(m)
                f_preview = build_funding_arbitrage_preview(
                    guarded_peer_markets,
                    settings=funding_settings,
                    now=now,
                    trading_schedule=trading_schedule,
                    fee_settings=fee_settings,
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

        # P1-1 时序修正：提前至 recommend_astro_params 之前，用同次 depth20 顶档/退路买盘完成正向与反手方向性开仓及平仓退路门禁核算
        open_gate_report: RouteOpenGateReport | None = None
        reverse_open_gate_block_reason = ""
        if open_gate_idx is not None:
            ref_buy_ask = (
                ladder.top_buy_ask
                if (ladder is not None and ladder.top_buy_ask is not None)
                else (opp.buy_ask if opp is not None else (buy_leg.ask if buy_leg is not None else None))
            )
            ref_sell_bid = (
                ladder.top_sell_bid
                if (ladder is not None and ladder.top_sell_bid is not None)
                else (opp.sell_bid if opp is not None else (sell_leg.bid if sell_leg is not None else None))
            )
            ref_buy_bid = (
                ladder.reverse_top_sell_bid
                if (ladder is not None and ladder.reverse_top_sell_bid is not None)
                else (opp.buy_bid if opp is not None else (buy_leg.bid if buy_leg is not None else None))
            )
            ref_sell_ask = (
                ladder.reverse_top_buy_ask
                if (ladder is not None and ladder.reverse_top_buy_ask is not None)
                else (opp.sell_ask if opp is not None else (sell_leg.ask if sell_leg is not None else None))
            )
            open_gate_report = open_gate_idx.evaluate_route(
                buy_exchange=spec.buy_exchange,
                buy_market_type=spec.buy_market_type,
                buy_raw_symbol=(opp.buy_raw_symbol if opp else spec.buy_raw_symbol) or (buy_leg.raw_symbol if buy_leg else None),
                buy_ask=ref_buy_ask,
                sell_exchange=spec.sell_exchange,
                sell_market_type=spec.sell_market_type,
                sell_raw_symbol=(opp.sell_raw_symbol if opp else spec.sell_raw_symbol) or (sell_leg.raw_symbol if sell_leg else None),
                sell_bid=ref_sell_bid,
                buy_bid=ref_buy_bid,
                sell_ask=ref_sell_ask,
                buy_price_multiplier=opp.buy_price_multiplier if opp is not None else None,
                sell_price_multiplier=opp.sell_price_multiplier if opp is not None else None,
                buy_exit_levels=ladder.buy_bids_top if ladder is not None else None,
                sell_exit_levels=ladder.sell_asks_top if ladder is not None else None,
                buy_market=buy_leg,
                sell_market=sell_leg,
                buy_dex=(opp.buy_dex if opp else spec.buy_hl_dex) or (buy_leg.dex if buy_leg else None),
                sell_dex=(opp.sell_dex if opp else spec.sell_hl_dex) or (sell_leg.dex if sell_leg else None),
                buy_probe=og_buy_probe,
                sell_probe=og_sell_probe,
                buy_premium_pct=regime.buy_leg.premium_pct,
                buy_premium_peak_60m_pct=regime.buy_leg.premium_peak_60m_pct,
                sell_premium_pct=regime.sell_leg.premium_pct,
                sell_premium_peak_60m_pct=regime.sell_leg.premium_peak_60m_pct,
                now=now,
            )
            if open_gate_probe_status != "ok" and og_probe_err:
                open_gate_report = replace(
                    open_gate_report,
                    status="degraded",
                    error=og_probe_err,
                )
            # 零额外网络开销复核反手方向（原卖腿改开多用 sell_probe，原买腿改开空用 buy_probe）
            rev_buy_ask = ref_sell_ask
            rev_sell_bid = ref_buy_bid
            rev_gate = open_gate_idx.evaluate_route(
                buy_exchange=spec.sell_exchange,
                buy_market_type=spec.sell_market_type,
                buy_raw_symbol=(opp.sell_raw_symbol if opp else spec.sell_raw_symbol) or (sell_leg.raw_symbol if sell_leg else None),
                buy_ask=rev_buy_ask,
                sell_exchange=spec.buy_exchange,
                sell_market_type=spec.buy_market_type,
                sell_raw_symbol=(opp.buy_raw_symbol if opp else spec.buy_raw_symbol) or (buy_leg.raw_symbol if buy_leg else None),
                sell_bid=rev_sell_bid,
                buy_bid=ref_sell_bid,
                sell_ask=ref_buy_ask,
                buy_price_multiplier=opp.sell_price_multiplier if opp is not None else None,
                sell_price_multiplier=opp.buy_price_multiplier if opp is not None else None,
                buy_market=sell_leg,
                sell_market=buy_leg,
                buy_dex=(opp.sell_dex if opp else spec.sell_hl_dex) or (sell_leg.dex if sell_leg else None),
                sell_dex=(opp.buy_dex if opp else spec.buy_hl_dex) or (buy_leg.dex if buy_leg else None),
                buy_probe=og_sell_probe,
                sell_probe=og_buy_probe,
                now=now,
                include_volatile_warning=False,
            )
            if rev_gate.is_blocked:
                reverse_open_gate_block_reason = f"反手方向命中交易所开仓门禁：{rev_gate.block_summary()}"

        # 区块 6 基础身份冲突判定（仅依赖路由身份，与 target_rr 无关；缓存中不驻留全量 astro_pairs）
        conflict_preview: dict[str, Any] | None = None
        same_symbol_cards: list[dict[str, Any]] = []
        max_lev = getattr(getattr(app_state, "settings", None), "mobile_max_leverage", 10)
        route_max_lev = (
            open_gate_idx.resolve_opportunity_max_leverage(opp, now=now)
            if (open_gate_idx is not None and opp is not None)
            else None
        )
        gate_monitor = getattr(app_state, "astro_card_gate_monitor", None)
        contract_delist_block_reason: str | None = None
        if opp is not None and (open_gate_idx is not None or gate_monitor is not None):
            c_delist_blocked, c_delist_reason = check_cached_route_delist_block(
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                buy_raw_symbol=opp.buy_raw_symbol or (buy_leg.raw_symbol if buy_leg is not None else None),
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
                sell_raw_symbol=opp.sell_raw_symbol or (sell_leg.raw_symbol if sell_leg is not None else None),
                symbol=opp.symbol,
                buy_original_quote_currency=buy_leg.original_quote_currency if buy_leg is not None else None,
                sell_original_quote_currency=sell_leg.original_quote_currency if sell_leg is not None else None,
                buy_dex=opp.buy_dex or (buy_leg.dex if buy_leg is not None else None),
                sell_dex=opp.sell_dex or (sell_leg.dex if sell_leg is not None else None),
                open_gate_index=open_gate_idx,
                astro_card_gate_monitor=gate_monitor,
                now=now,
            )
            if c_delist_blocked and c_delist_reason:
                contract_delist_block_reason = c_delist_reason
        if opp is not None:
            base_rec = recommend_astro_params(
                opp,
                strategy_type=spec.strategy_type,
                card_settings=card_settings,
                baseline=base_stats,
                ladder=ladder,
                hl_gc_supported=hl_gc_supported,
                max_leverage_limit=max_lev,
                trigger_mode=spec.trigger_mode,
                route_max_leverage=route_max_lev,
                validation_mode=validation_mode,
                delist_block_reason=contract_delist_block_reason,
                now=now,
            )
            eq_bases = build_equivalent_bases(
                base_rec.pair_name,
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
                    pair_type=base_rec.pair_type,
                    pair_name=base_rec.pair_name,
                    buy_exchange=opp.buy_exchange,
                    sell_exchange=opp.sell_exchange,
                    card_variant=base_rec.card_variant,
                    open_spread_pct=base_rec.open_spread_pct,
                    close_spread_pct=base_rec.close_spread_pct,
                    max_trade_usdt=base_rec.max_trade_usdt,
                    min_notional=base_rec.min_notional,
                    max_notional=base_rec.max_notional,
                    leverage=base_rec.leverage,
                    disable_close=base_rec.disable_close,
                    strategy_intent=base_rec.strategy_intent,
                    buy_raw_symbol=opp.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    buy_hl_dex=opp.buy_dex,
                    sell_hl_dex=opp.sell_dex,
                    regression_value=base_rec.regression_value,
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
                from app.services.astro_card_projection import (
                    build_market_lookup_from_state,
                    compute_pairs_cache_age_ms,
                    project_web_astro_card,
                )

                web_lookup = None
                sym_idx_fn = getattr(store, "get_instrument_symbol_index", None)
                web_symbol_index = sym_idx_fn() if callable(sym_idx_fn) else None
                est_mmr_pct = float(getattr(getattr(app_state, "settings", None), "web_astro_est_mmr_pct", 1.0) or 1.0)
                stale_after_s = float(getattr(risk_settings, "stale_after_seconds", 120.0) or 120.0)
                cache_age_ms = compute_pairs_cache_age_ms(getattr(app_state, "astro_client", None))
                for card in astro_pairs:
                    if _same_logical_pair_identity(card, probe_pair, eq_bases):
                        if web_lookup is None:
                            web_lookup = build_market_lookup_from_state(app_state, risk_settings)
                        web_card_dict = project_web_astro_card(
                            card,
                            web_lookup,
                            now=now,
                            stale_after=stale_after_s,
                            est_mmr_pct=est_mmr_pct,
                            cache_age_ms=cache_age_ms,
                            premium_funding_memory=pf_mem,
                            trading_schedule=trading_schedule,
                            fee_settings=fee_settings,
                            interval_transition_tracker=iv_tracker,
                            symbol_index=web_symbol_index,
                        ).model_dump(mode="json")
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
                            "web_card": web_card_dict,
                        })

        # 区块 1：结论与红绿灯（汇总所有硬红灯、开仓门禁、套利结构判别与软提醒）
        hard_flags: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags if f.severity == "hard"]
        soft_warnings: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags if f.severity != "hard"]
        if dividend_res is not None and dividend_res.triggered:
            div_flag_d = dividend_res.to_red_flag()
            if div_flag_d is not None:
                hard_flags = [f for f in hard_flags if f.get("code") != "CORP_ACTION_DIVIDEND"]
                soft_warnings = [f for f in soft_warnings if f.get("code") != "CORP_ACTION_DIVIDEND"]
                soft_warnings.insert(0, div_flag_d)
        if delist_flag is not None:
            soft_warnings.insert(0, delist_flag)
        if open_gate_report is not None:
            for og_hard in reversed(open_gate_report.hard_flags()):
                hard_flags.insert(0, og_hard)
            insert_pos = 1 if (soft_warnings and soft_warnings[0].get("code") == "DELISTING_ANNOUNCED") else 0
            for og_warn in reversed(open_gate_report.soft_warnings()):
                soft_warnings.insert(insert_pos, og_warn)
        if regime.code == "PRICED_IN_FUNDING_TRAP":
            trap_detail = regime.headline
            if regime.cap_mismatch_detail and regime.cap_mismatch_detail not in trap_detail:
                trap_detail = f"{trap_detail}（{regime.cap_mismatch_detail}）"
            hard_flags.insert(
                0,
                {
                    "code": TRAP_FLAG_CODE,
                    "severity": "hard",
                    "title": "高溢价错配僵局 · 正反皆不宜",
                    "detail": trap_detail,
                },
            )
        else:
            if regime.cap_mismatch_risk:
                soft_warnings.append({
                    "code": CAP_MISMATCH_FLAG_CODE,
                    "severity": "warning",
                    "title": "封顶不对称尾险（收息封顶窄、付息封顶宽）",
                    "detail": (
                        regime.cap_mismatch_detail
                        or f"共模溢价扩大压力下 4h 纯封顶不对称增量 {regime.cap_asymmetry_excess_4h_pct:+.2f}%"
                    ),
                })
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
        # 现货退路阻断独立置顶 hard_flags[0]（不破坏上方 PRICED_IN_FUNDING_TRAP 的 if/else 互斥分支）
        spot_exit_codes = {CODE_SPOT_EXIT_PRICE_LIMIT_BLOCKED, CODE_SPOT_EXIT_LIQUIDITY_BLOCKED}
        spot_exit_flags = [f for f in hard_flags if f.get("code") in spot_exit_codes]
        if spot_exit_flags:
            hard_flags = [*spot_exit_flags, *[f for f in hard_flags if f.get("code") not in spot_exit_codes]]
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
        # P2-3 Android 零发版兼容：周期切换预警一律用固定整点 CST 时刻与整数进度，禁止每分钟变化导致指纹抖动
        for _leg_role, _tr in (("买腿", buy_transition), ("卖腿", sell_transition)):
            if _tr is None or _tr.phase == "STABLE":
                continue
            _ex_label = _tr.exchange.upper()
            _clock_hm = (
                _tr.earliest_switch_at.astimezone(BEIJING_TZ).strftime("%H:%M")
                if _tr.earliest_switch_at is not None
                else ""
            )
            if _tr.phase == "ESCALATING" and _tr.urgency in {"locked_imminent", "imminent"}:
                _tgt = _tr.target_interval_hours or 1
                _title = (
                    f"{_ex_label} {_clock_hm} 结算 100% 锁死切 {_tgt}h"
                    if _tr.urgency == "locked_imminent" and _clock_hm
                    else (
                        f"{_ex_label} {_clock_hm} 结算面临切 {_tgt}h 风险"
                        if _clock_hm
                        else f"{_ex_label} 面临切 {_tgt}h 风险"
                    )
                )
                soft_warnings.append({
                    "code": f"INTERVAL_ESCALATING_{_ex_label}",
                    "severity": "warning",
                    "title": _title,
                    "detail": _tr.detail_text or f"{_leg_role} {_ex_label} 预计升频至 {_tgt}h，注意资费频率与均衡价差阶跃",
                })
            elif (
                _tr.phase == "REVERTING"
                and _tr.urgency == "imminent"
                and _tr.confidence == "high"
                and not _tr.switch_overdue
            ):
                _tgt = _tr.target_interval_hours or 4
                if _tr.exchange == "okx":
                    _prog = f"{int(round(_tr.window_qualified_hours or 0.0))}/12h"
                else:
                    _prog = f"{int(_tr.settled_streak or 0)}/16h"
                _title = (
                    f"{_ex_label} 预计 {_clock_hm} 达标切回 {_tgt}h（{_prog}）"
                    if _clock_hm
                    else f"{_ex_label} 预计达标切回 {_tgt}h（{_prog}）"
                )
                soft_warnings.append({
                    "code": f"INTERVAL_REVERTING_{_ex_label}",
                    "severity": "warning",
                    "title": _title,
                    "detail": _tr.detail_text or f"{_leg_role} {_ex_label} 接近恢复 {_tgt}h 周期，请提前评估切回后收益",
                })
            elif _tr.phase == "REVERTING" and _tr.urgency == "pending_follow":
                _tgt = _tr.target_interval_hours or 4
                soft_warnings.append({
                    "code": f"INTERVAL_FOLLOW_BN_{_ex_label}",
                    "severity": "warning",
                    "title": f"{_ex_label} 待跟 BN 补切 {_tgt}h（BN 已回）",
                    "detail": _tr.detail_text or "Binance 已恢复常规周期，Bitget 历史多在 0~13h / 亚盘整点补切",
                })
            elif _tr.phase == "STUCK_1H_LAG_BN":
                soft_warnings.append({
                    "code": f"INTERVAL_STUCK_1H_{_ex_label}",
                    "severity": "warning",
                    "title": f"{_ex_label} 滞留 1h（BN 已回 4h）",
                    "detail": _tr.detail_text or "Aster 无自动 16h 恢复规则，等不定期批次人工拉齐，切勿套用 16h 倒计时",
                })
        # PREMIUM_COLLAPSE_LAG 状态下旧 24h 基线尚未换血，豁免高 P50 / 跌破 P50 告警避免左右互搏
        if regime.code != "PREMIUM_COLLAPSE_LAG":
            if regime.structural_high_p50 and regime.code != "PRICED_IN_FUNDING_TRAP":
                soft_warnings.append({
                    "code": HIGH_P50_FLAG_CODE,
                    "severity": "warning",
                    "title": f"高 P50 结构性贴水（24h 中位 {(effective_p50 if effective_p50 is not None else 0.0):+.2f}%）",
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
        buy_dex = effective_leg_hl_dex(spec.buy_exchange, spec.buy_hl_dex, spec.buy_raw_symbol)
        sell_dex = effective_leg_hl_dex(spec.sell_exchange, spec.sell_hl_dex, spec.sell_raw_symbol)
        hit_user_muted_ex = sorted(
            {
                rule
                for rule in user_muted_ex
                if exchange_rule_matches(rule, spec.buy_exchange, buy_dex)
                or exchange_rule_matches(rule, spec.sell_exchange, sell_dex)
            }
        )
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
                buy_hl_dex=buy_dex,
                sell_hl_dex=sell_dex,
                buy_raw_symbol=spec.buy_raw_symbol,
                sell_raw_symbol=spec.sell_raw_symbol,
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
                hard_flags.append({
                    "code": "MARKET_CLOSED",
                    "severity": "hard",
                    "title": "标的当前休市",
                    "detail": "不可开仓",
                })
            else:
                tradfi_open, tradfi_reason = is_tradfi_symbol_session_open(opp.symbol, now)
                if not tradfi_open:
                    soft_warnings.append({
                        "code": "TRADFI_OFFHOURS",
                        "severity": "warning",
                        "title": "盘外休市·慎扛隔夜",
                        "detail": f"标的当前处于盘外/休市窗（{tradfi_reason}），请自行核实双所盘外指数同源性、未撞板及开盘跳空风险",
                    })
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

        # 5 大主所现货全链停充/停提软提醒（严格要求 query_status=="ok" 且 has_spot_market=True，绝不进 hard_flags 阻断建暂停卡）
        if isinstance(spot_transfers_dict, dict):
            route_ex_set = {spec.buy_exchange.lower(), spec.sell_exchange.lower()}
            route_susp_labels: list[str] = []
            market_susp_labels: list[str] = []
            for v in spot_transfers_dict.get("venues") or ():
                if not isinstance(v, dict):
                    continue
                if v.get("query_status") != "ok" or v.get("has_spot_market") is not True:
                    continue
                dep_off = v.get("deposit_state") == "disabled"
                wd_off = v.get("withdraw_state") == "disabled"
                if not (dep_off or wd_off):
                    continue
                ex_name = str(v.get("exchange") or "").lower()
                action_txt = "停充提" if (dep_off and wd_off) else ("停充" if dep_off else "停提")
                label = f"{ex_name.upper()}({action_txt})"
                if ex_name in route_ex_set:
                    route_susp_labels.append(label)
                else:
                    market_susp_labels.append(label)
            if route_susp_labels:
                soft_warnings.append({
                    "code": "SPOT_TRANSFER_SUSPENDED_ROUTE",
                    "severity": "warning",
                    "title": f"套利所现货全链暂停充提：{'、'.join(route_susp_labels)}",
                    "detail": "当前套利参与所的该币种现货存在全链停充或停提，跨所搬砖受阻时易出现持续价差/假溢价，请人工复核风险（不阻断建暂停卡）",
                })
            if market_susp_labels:
                soft_warnings.append({
                    "code": "SPOT_TRANSFER_SUSPENDED_MARKET",
                    "severity": "warning",
                    "title": f"其他主所现货暂停充提：{'、'.join(market_susp_labels)}",
                    "detail": "主流 CEX 存在该币种全链停充或停提，需留意现货流动性受阻引发的跨所溢价与指数分化",
                })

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
            or route_is_muted(
                spec.symbol,
                spec.buy_exchange,
                spec.sell_exchange,
                risk_settings,
                now,
                buy_hl_dex=buy_dex,
                sell_hl_dex=sell_dex,
                buy_raw_symbol=spec.buy_raw_symbol,
                sell_raw_symbol=spec.sell_raw_symbol,
            )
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

        premium_series_60m = _build_premium_series_60m(
            pf_mem=pf_mem,
            spec=spec,
            buy_leg=buy_leg,
            sell_leg=sell_leg,
            opp=opp,
            raw_history=raw_history,
            regime_buy_prem=regime.buy_leg.premium_pct,
            regime_sell_prem=regime.sell_leg.premium_pct,
            regime_buy_peak=regime.buy_leg.premium_peak_60m_pct,
            regime_sell_peak=regime.sell_leg.premium_peak_60m_pct,
            regime_buy_delta_15m=regime.buy_leg.premium_delta_15m_pct,
            regime_sell_delta_15m=regime.sell_leg.premium_delta_15m_pct,
            regime_buy_delta_span=regime.buy_leg.premium_delta_span_min,
            regime_sell_delta_span=regime.sell_leg.premium_delta_span_min,
            current_index_diff_pct=anchor.buy_sell_index_diff_pct,
            now_s=now_s,
        )

        return _DossierBaseEvidence(
            spec=spec,
            now=now,
            now_ms=now_ms,
            now_s=now_s,
            hours=hours,
            opp=opp,
            buy_leg=buy_leg,
            sell_leg=sell_leg,
            peer_markets=peer_markets,
            fee_settings=fee_settings,
            card_settings=card_settings,
            risk_settings=risk_settings,
            max_leverage_limit=max_lev,
            hl_gc_supported=hl_gc_supported,
            frozen_keys=frozen_keys,
            trading_schedule=trading_schedule,
            anchor_dict=anchor.to_dict(),
            anchor_has_ladder=bool(anchor.ladder),
            base_stats_fwd=base_stats,
            base_stats_rev=base_stats_rev,
            raw_history=raw_history,
            history_source=history_source,
            censored_below_pct=censored_below_pct,
            hist_status=hist_status,
            hist_data=hist_data,
            depth_status=depth_status,
            ladder=ladder,
            depth_err=depth_err,
            funding_block=funding_block,
            astro_status=astro_status,
            astro_err=astro_err,
            conflict_preview=conflict_preview,
            same_symbol_cards=tuple(same_symbol_cards),
            hard_flags=tuple(hard_flags),
            soft_warnings=tuple(soft_warnings),
            has_delisting_flag=(delist_flag is not None),
            is_muted=is_muted,
            verdict_level=verdict_level,
            verdict_label=verdict_label,
            regime_code=regime.code,
            regime_dict=regime.to_dict(),
            ladder_funding_label=regime.ladder_funding_label,
            open_gate_dict=open_gate_report.to_dict() if open_gate_report is not None else None,
            reverse_open_gate_block_reason=reverse_open_gate_block_reason,
            premium_series_60m=premium_series_60m,
            spot_transfers_dict=spot_transfers_dict,
            transitions_items=tuple(transitions_by_leg_key.items()),
            premium_funding_memory=pf_mem,
            route_max_leverage=route_max_lev,
            price_performance=price_performance_dict,
            validation_mode=validation_mode,
            contract_delist_block_reason=contract_delist_block_reason,
        )

    def _project_dossier(
        self,
        ev: _DossierBaseEvidence,
        *,
        spec: DossierRouteSpec,
        target_rr: float,
    ) -> dict[str, Any]:
        """无副作用纯投影：按 target_rr 现算平衡点与推荐参数，组装全新响应 dict（零共享可变引用）。"""
        opp = ev.opp
        ladder = ev.ladder
        now_ms = ev.now_ms

        non_convergent_reasons: list[str] = []
        if ev.hard_flags:
            titles = "；".join(str(f.get("title") or f.get("code") or "") for f in ev.hard_flags[:2])
            non_convergent_reasons.append(f"命中硬红灯（{titles}）")
        if ev.has_delisting_flag:
            non_convergent_reasons.append("标的命中退市/下架官方公告")
        hard_blocked = bool(non_convergent_reasons)
        non_convergent_reason = "；".join(non_convergent_reasons)

        eq_analysis = None
        eq_dict: dict[str, Any]
        if opp is not None and ev.buy_leg is not None and ev.sell_leg is not None:
            try:
                eq_analysis = analyze_route_equilibrium(
                    opp=opp,
                    buy_leg=ev.buy_leg,
                    sell_leg=ev.sell_leg,
                    peer_markets=ev.peer_markets,
                    raw_history=ev.raw_history,
                    history_source=ev.history_source,
                    censored_below_pct=ev.censored_below_pct,
                    baseline=self.baseline,
                    baseline_fwd=ev.base_stats_fwd,
                    baseline_rev=ev.base_stats_rev,
                    ladder=ladder,
                    fee_settings=ev.fee_settings,
                    card_settings=ev.card_settings,
                    risk_settings=ev.risk_settings,
                    excluded_exchanges=DEFAULT_EXCLUDED_REF_EXCHANGES | self.excluded_signal_exchanges,
                    frozen_keys=ev.frozen_keys,
                    now=ev.now,
                    target_rr=target_rr,
                    hard_blocked=hard_blocked,
                    non_convergent_reason=non_convergent_reason,
                    trading_schedule=ev.trading_schedule,
                    strategy_type=ev.spec.strategy_type,
                    transitions_by_leg_key=dict(ev.transitions_items) if ev.transitions_items else None,
                    premium_funding_memory=ev.premium_funding_memory or self.premium_funding_memory,
                )
                eq_dict = eq_analysis.to_dict()
                # 双向互补联动：将 60m 动态溢价轨迹与 72h 规则变更公告同步注入平衡点解释层，不篡改 L3 数学内核
                eq_warnings: list[str] = list(eq_dict.get("warnings") or [])
                eq_rationale: list[str] = list(eq_dict.get("rationale") or [])
                if ev.regime_code == "PREMIUM_COLLAPSE_LAG":
                    eq_rationale.insert(
                        0,
                        "60m 溢价动态联动：溢价指数已从高位骤降收敛，若历史回归锚仍受旧高基差影响，当前保本与 R:R 属保守下限",
                    )
                elif ev.regime_code == "PREMIUM_SURGE_LAG":
                    eq_warnings.insert(
                        0,
                        "60m 溢价动态联动：溢价与高频资费正在初起放大，正向回归面临逆风风险，优先留意下方反手评估或顺息埋伏",
                    )
                if ev.regime_dict.get("rule_change_active"):
                    eq_warnings.append(
                        "72h 规则变更联动：近期存在资费周期/费率上限切换，历史 24h 基差分布可能失效，请以当前新周期终值资费为准"
                    )
                norm_tm = (ev.spec.trigger_mode or "").strip().upper()
                if norm_tm == "BASIS_FUNDING_CONFLUENCE":
                    eq_rationale.insert(
                        0,
                        "双正共振模式说明：本机会以正基差垫底 + 持续顺风吃息为核心，不以短线回归 P50 为唯一退出前提；下方短线回归 R:R 仅供参考",
                    )
                elif norm_tm == "INTERVAL_ACCEL_ARB":
                    eq_rationale.insert(
                        0,
                        "周期加速模式说明：顺风腿刚切入高频/上限放宽或 OKX 锁死升频，核心赚取未来 4h 高频资费；严禁倒挂追高，盯紧对手腿切频风险",
                    )
                elif norm_tm == "INTERVAL_REVERT_ARB":
                    eq_rationale.insert(
                        0,
                        "周期恢复模式说明：快周期刚切回常规周期，核心催化贴水/升水向历史中枢回归，请参考回归锚分批止盈并控制 2x 杠杆",
                    )
                eq_dict["warnings"] = list(dict.fromkeys(eq_warnings))
                eq_dict["rationale"] = list(dict.fromkeys(eq_rationale))
                if ev.reverse_open_gate_block_reason and isinstance(eq_dict.get("reverse_evaluation"), dict):
                    eq_dict["reverse_evaluation"]["can_recommend"] = False
                    if eq_dict.get("direction_verdict") == "REVERSE_BETTER":
                        eq_dict["direction_verdict"] = (
                            "CURRENT_BETTER"
                            if eq_dict.get("action_zone") == "ENTER_NOW"
                            else "NEITHER_ATTRACTIVE"
                        )
                    elif eq_dict.get("direction_verdict") == "BOTH_VIABLE":
                        eq_dict["direction_verdict"] = "CURRENT_BETTER"
                    rev_note = str(eq_dict["reverse_evaluation"].get("reason") or "")
                    if ev.reverse_open_gate_block_reason not in rev_note:
                        eq_dict["reverse_evaluation"]["reason"] = (
                            f"{ev.reverse_open_gate_block_reason}；{rev_note}"
                            if rev_note
                            else ev.reverse_open_gate_block_reason
                        )
                    eq_dict["warnings"] = list(dict.fromkeys([*eq_dict["warnings"], ev.reverse_open_gate_block_reason]))
            except Exception as exc:  # noqa: BLE001 - 平衡点降级绝不拖垮 6 区块主研判
                eq_analysis = None
                eq_dict = {
                    "status": "degraded",
                    "target_rr": target_rr,
                    "error": f"平衡点计算降级: {type(exc).__name__}",
                }
        else:
            eq_dict = {
                "status": "unavailable",
                "target_rr": target_rr,
                "error": "缺少实时双腿行情快照，暂无法计算平衡点",
            }

        # 反向联动：平衡点终值资费检测到周期初 TWAP 爬升失真时，同步反哺顶栏软提醒，杜绝“顶栏绿灯 + 平衡点红警”冲突
        verdict_level = ev.verdict_level
        verdict_label = ev.verdict_label
        soft_warnings_out = deepcopy(list(ev.soft_warnings))
        if (
            eq_analysis is not None
            and (eq_analysis.buy_leg_funding.twap_ramping_warning or eq_analysis.sell_leg_funding.twap_ramping_warning)
            and not any(f.get("code") == "TWAP_RAMPING_WARNING" for f in soft_warnings_out)
        ):
            soft_warnings_out.append({
                "code": "TWAP_RAMPING_WARNING",
                "severity": "warning",
                "title": "周期初表面费率爬升预警",
                "detail": "当前距结算周期起步较近且溢价偏深，本周期终值资费预计显著高于表面实时费率，请以平衡点终值推算为准",
            })
            if verdict_level == "GREEN_FOCUS":
                verdict_level = "AMBER_CAUTION"
                verdict_label = "需人工复核提醒项"

        recommended = None
        if opp is not None:
            hist_stats = ev.hist_data.get("stats") if isinstance(ev.hist_data, dict) else None
            hist_sample_cnt = int((hist_stats or {}).get("sample_count") or 0)
            history_unbiased = (
                ev.history_source == "exchange_light_kline"
                and ev.censored_below_pct is None
                and hist_sample_cnt >= 12
            )
            unbiased_p10 = (hist_stats or {}).get("p10") if history_unbiased else None
            unbiased_p25 = (hist_stats or {}).get("p25") if history_unbiased else None
            recommended = recommend_astro_params(
                opp,
                strategy_type=ev.spec.strategy_type,
                card_settings=ev.card_settings,
                baseline=ev.base_stats_fwd,
                ladder=ladder,
                hl_gc_supported=ev.hl_gc_supported,
                max_leverage_limit=ev.max_leverage_limit,
                equilibrium=eq_analysis,
                trigger_mode=ev.spec.trigger_mode,
                unbiased_p10_pct=unbiased_p10,
                unbiased_p25_pct=unbiased_p25,
                history_unbiased=history_unbiased,
                route_max_leverage=ev.route_max_leverage,
                validation_mode=ev.validation_mode,
                delist_block_reason=ev.contract_delist_block_reason,
                now=ev.now,
            )

        quote_age_ms = max(0, int((ev.now - opp.last_seen_at).total_seconds() * 1000)) if opp else None
        depth_block: dict[str, Any] = {
            "status": ev.depth_status,
            "fetched_at_ms": ladder.fetched_at_ms if ladder else now_ms,
            "error": ev.depth_err,
            "top_open_pct": ladder.top_open_pct if ladder else None,
            "funding_label": ev.ladder_funding_label,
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
                "symbol": ev.spec.symbol.upper(),
                "pair_type": recommended.pair_type if recommended else ev.spec.pair_type.upper(),
                "buy_exchange": ev.spec.buy_exchange.lower(),
                "buy_market_type": ev.spec.buy_market_type.value,
                "buy_raw_symbol": opp.buy_raw_symbol if opp else ev.spec.buy_raw_symbol,
                "buy_hl_dex": opp.buy_dex if opp else ev.spec.buy_hl_dex,
                "sell_exchange": ev.spec.sell_exchange.lower(),
                "sell_market_type": ev.spec.sell_market_type.value,
                "sell_raw_symbol": opp.sell_raw_symbol if opp else ev.spec.sell_raw_symbol,
                "sell_hl_dex": opp.sell_dex if opp else ev.spec.sell_hl_dex,
                "open_spread_pct": round(opp.open_spread_pct, 4) if opp else None,
                "close_spread_pct": round(opp.close_spread_pct, 4) if opp else None,
                "fee_adjusted_open_pct": round(opp.fee_adjusted_open_pct, 4) if opp else None,
                "buy_ask": opp.buy_ask if opp else None,
                "sell_bid": opp.sell_bid if opp else None,
            },
            "verdict": {
                "status": "ok" if opp is not None else "unavailable",
                "fetched_at_ms": now_ms,
                "strategy_type": ev.spec.strategy_type,
                "trigger_mode": ev.spec.trigger_mode,
                "level": verdict_level,
                "label": verdict_label,
                "muted": ev.is_muted,
                "hard_flags": deepcopy(list(ev.hard_flags)),
                "soft_warnings": soft_warnings_out,
            },
            "equilibrium_analysis": eq_dict,
            "regime_analysis": deepcopy(ev.regime_dict),
            "premium_series_60m": deepcopy(ev.premium_series_60m),
            "open_gate": deepcopy(ev.open_gate_dict),
            "spot_transfers": deepcopy(ev.spot_transfers_dict),
            "depth_ladder": depth_block,
            "venue_anchor": {
                "status": "ok" if ev.anchor_has_ladder else "unavailable",
                "fetched_at_ms": now_ms,
                **deepcopy(ev.anchor_dict),
            },
            "spread_history": {
                "status": ev.hist_status,
                "fetched_at_ms": now_ms,
                **deepcopy(ev.hist_data),
            },
            "price_performance": deepcopy(ev.price_performance)
            if ev.price_performance is not None
            else _build_price_performance_unavailable(
                now_ms=now_ms,
                hours=72 if ev.hours >= 72 else 24,
                buy_exchange=ev.spec.buy_exchange,
                sell_exchange=ev.spec.sell_exchange,
            ),
            "funding_and_events": deepcopy(ev.funding_block),
            "astro_context": {
                "status": ev.astro_status,
                "fetched_at_ms": now_ms,
                "error": ev.astro_err,
                "same_symbol_cards": deepcopy(list(ev.same_symbol_cards)),
                "conflict_preview": deepcopy(ev.conflict_preview),
                "recommended_params": recommended.to_dict() if recommended else None,
            },
        }

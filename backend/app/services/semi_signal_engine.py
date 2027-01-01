"""半自动套利高信噪比信号发现、24h 滚动基线、防错配资费流与 PingDeck v0.5 自动撤旧引擎。

核心设计约束：
1. 仅将达到推送门禁的 ACTIONABLE 信号持久化至 SQLite semi_signals（上限 1000 条），WATCH 留内存、REJECTED 走既有内存日志；
2. 严禁把 FakeOpportunityScorer 的 median_outlier 一刀切当作硬假拦截（仅 frozen_leg 静止盘口作无条件硬假），区分「3m 内真脉冲」与「>15m 持续结构性脱锚」；
3. 启动时从 opportunity_history 回填 24h 基线消除冷启动真空；<30m 真新币标 NEW_LISTING_NO_BASELINE 走更严深度门禁；
4. FUNDING_CARRY 强制校验最近一次结算净入账 > 0（防 1h vs 8h 错配挨打），默认拦截休市腿与反向 SF（FS 卖现货）；
5. PingDeck v0.5 推流带 message_key + source_version + expires_at(秒) + dismiss 重试状态机。
"""
from __future__ import annotations

from array import array
import asyncio
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import json
import logging
from math import isfinite, log10, log1p
import re
import time
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import aiosqlite
import httpx

from app.models.funding_arbitrage import FundingArbitrageCandidate, FundingArbitrageSettings
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import (
    BigSpreadMute,
    FeeSettings,
    RiskSettings,
    effective_leg_hl_dex,
    exchange_rule_matches,
    normalize_mute_symbol,
    venues_match_any,
)
from app.services.arb_regime_analyzer import (
    ArbitrageRegimeReport,
    CAP_MISMATCH_FLAG_CODE,
    FUNDING_MISMATCH_FLAG_CODE,
    FUNDING_RESET_FLAG_CODE,
    FUNDING_RULE_CHANGE_FLAG_CODE,
    FundingRuleChangeIndex,
    LegFundingPremiumState,
    RollingPremiumFundingMemory,
    TRAP_FLAG_CODE,
    _market_pf_key,
    analyze_arb_regime,
)
from app.services.big_spread_alert import big_spread_is_muted, route_is_muted
from app.services.instrument_spreads import is_price_scale_anomaly
from app.services.binance_tradfi_schedule import resolve_binance_tradfi_regime
from app.services.data_filters import ignored_exchange_set, symbol_is_excluded
from app.services.delisting_context import DELISTING_FLAG_CODE, DelistingContextIndex
from app.services.dividend_context import (
    DIVIDEND_FLAG_CODE,
    DIVIDEND_PREPRICE_FLAG_CODE,
    DividendContextIndex,
)
from app.services.event_intel_context import EventIntelContextReader, EventIntelRedFlag
from app.services.exchange_open_gate import (
    CODE_DELISTING_OPEN_CUTOFF,
    CODE_DELISTING_UPCOMING,
    CODE_DIRECTIONAL_REDUCE_ONLY,
    CODE_FORCE_REDUCE_ONLY,
    CODE_OI_CAP_BLOCKED,
    CODE_OI_CAP_TIGHT,
    CODE_PRICE_LIMIT_BLOCKED,
    CODE_PRICE_LIMIT_TIGHT,
    CODE_PUBLIC_RESTRICTED,
    CODE_VOLATILE_DYNAMIC_RISK,
    ExchangeOpenGateIndex,
    LivePriceLimitSnapshot,
    OPEN_GATE_ACTIVE_DISMISS_HEADROOM_PCT,
    OPEN_GATE_BLOCK_HEADROOM_PCT,
    RouteOpenGateReport,
)
from app.services.fake_opportunity import FakeOpportunityScorer, market_key, opportunity_keys
from app.services.funding_arbitrage import (
    OFFHOURS_HALF_PREMIUM_TAG,
    POOR_REWARD_RISK_LABEL,
    _leg_fee_pct,
    build_funding_arbitrage_preview,
    evaluate_funding_arbitrage_pair,
)
from app.services.funding_interval_transition import (
    FundingIntervalTransitionTracker,
    LegIntervalTransitionState,
    is_tradfi_market,
)
from app.services.market_sessions import is_opportunity_tradable
from app.services.orderbook_validator import (
    DEFAULT_LADDER_NOTIONALS,
    NotionalLadderResult,
    OrderBookDepthValidator,
)
from app.services.risk_labels import known_volume_24h_usdt
from app.services.semi_feedback_store import SemiFeedbackStore
from app.services.semi_queue_valuator import (
    FrontierRouteEntry,
    HARD_MAX_BBO_GAP_PCT,
    HARD_REJECT_STALE_OR_BAD_TICK,
    HARD_REJECT_THIN_VOL_OR_BBO,
    HARD_REJECT_V_NONPOS,
    J_ENTER_V_STAR_PCT,
    MIN_HARD_VOL_24H_USDT,
    NEW_CAND_MAX_QUOTE_AGE_S,
    O_ENTER_V_STAR_PCT,
    O_MEMORY_CAPACITY,
    PARAMS_HASH,
    SJ_SHARED_CAPACITY,
    UNVERIFIED_MIN_SLIPPAGE_PCT,
    _as_utc as _sv_as_utc,
    _max_single_leg_bbo_gap_pct,
    apply_sj_capacity_cap,
    check_hard_garbage,
    classify_queue_tier,
    collect_soft_defects,
    compute_group_rank_key,
    evaluate_route_multivalue,
    prune_epsilon_frontier,
)
from app.services.semi_thesis_fsm import (
    PushDecision,
    SemiPushPolicyDecider,
    SemiThesisStateMachine,
    ThesisTransition,
    WaveThesisState,
)
from app.services.spread_engine import _has_executable_book, _market_observed_at, build_directional_opportunity

logger = logging.getLogger(__name__)

PERCENT_SCALE = 10_000.0
MAX_BASELINE_ROUTES = 8_000
BASELINE_BUCKETS = 96  # 24h / 15m = 96 槽位，保留精确桶号防跨周末同余幽灵样本，8000 路由满载约 ~11 MiB
BASELINE_BUCKET_SECONDS = 900
BASELINE_MIN_VOLUME_USDT = 50_000.0
MAX_STORED_SEMI_SIGNALS = 1_000
MAX_WATCH_IN_MEMORY = 120
RECENT_WATCH_TTL_SECONDS = 600.0
RECENT_WATCH_MAX_ENTRIES = 512
DEFAULT_EXCLUDED_REF_EXCHANGES = frozenset({"aster"})
DEFAULT_EXCLUDED_SIGNAL_EXCHANGES = frozenset({"aster"})
SEMI_OPP_CHANNEL_SLUG = "semi-opp"
BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_INVALIDATION_CONFIRM_TICKS = 3
DEFAULT_WAVE_CONTINUITY_WINDOW_SECONDS = 1_800
_MIN_VALID_EPOCH_MS = 1_000_000_000_000  # 2001-09-09 UTC，过滤秒级时间戳与 0/负值
_MAX_VALID_EPOCH_MS = 4_102_444_800_000  # 2100-01-01 UTC，防 datetime 溢出
_FUNDING_NEUTRAL_HOURLY_PCT = 0.002
_FUNDING_NEUTRAL_WINDOW_PCT = 0.01
_FUNDING_DANGER_HOURLY_PCT = 0.08
_FUNDING_DANGER_WINDOW_PCT = 0.25
CONFLUENCE_TRIGGER_MODE = "BASIS_FUNDING_CONFLUENCE"
SINGLE_CARRY_TRIGGER_MODE = "SINGLE_SETTLEMENT_CARRY"
INTERVAL_ACCEL_TRIGGER_MODE = "INTERVAL_ACCEL_ARB"
INTERVAL_REVERT_TRIGGER_MODE = "INTERVAL_REVERT_ARB"
CONFLUENCE_EPOCH_TAG = "conf"
INTERVAL_ACCEL_EPOCH_TAG = "ivacc"
INTERVAL_REVERT_EPOCH_TAG = "ivrev"
LOW_QUALITY_SCORE_FLAG_CODE = "LOW_QUALITY_SCORE"
MAX_SAFE_PEER_ESCORT_DEPTH_CHECKS_PER_ROUND = 2
INTERVAL_REVERT_WINDOW_CLOSING_FLAG_CODE = "INTERVAL_REVERT_WINDOW_CLOSING"
NEW_LISTING_FLAT_PLATEAU_FLAG_CODE = "NEW_LISTING_FLAT_PLATEAU"
FUNDING_EXCEEDS_REVERSION_ROOM_FLAG_CODE = "FUNDING_EXCEEDS_REVERSION_ROOM"
EVAL_TRACK_STANDARD = "track_1_standard"
EVAL_TRACK_TRIAL = "track_2_trial"
CONFLUENCE_SYMMETRIC_DEEP_FLAG_CODE = "CONFLUENCE_SYMMETRIC_DEEP_FUNDING"
CONFLUENCE_TWAP_LAG_FLAG_CODE = "CONFLUENCE_FIRST_SETTLE_TWAP_LAG"
SHORT_WINDOW_SCALP_FLAG_CODE = "SHORT_WINDOW_SCALP_BEFORE_SETTLE"
HIGH_P50_ZERO_FUNDING_FLAG_CODE = "HIGH_P50_ZERO_FUNDING_WAVE"
RECENT_4H_BUCKETS = 16  # 4h / 15m = 16 个已闭合历史桶
RECENT_4H_MIN_BUCKETS = 6
VALID_CONFLUENCE_MODES = frozenset({"off", "watch_only", "active"})
VALID_INTERVAL_TRANSITION_MODES = frozenset({"off", "watch_only", "active"})
_FUNDING_TRIGGER_MODES = frozenset(
    {
        SINGLE_CARRY_TRIGGER_MODE,
        INTERVAL_ACCEL_TRIGGER_MODE,
        INTERVAL_REVERT_TRIGGER_MODE,
        CONFLUENCE_TRIGGER_MODE,
    }
)
_FUNDING_MODE_PRIORITY: dict[str, int] = {
    SINGLE_CARRY_TRIGGER_MODE: 4,
    INTERVAL_ACCEL_TRIGGER_MODE: 3,
    INTERVAL_REVERT_TRIGGER_MODE: 2,
    CONFLUENCE_TRIGGER_MODE: 1,
}


def _normalize_trigger_mode(strategy_type: str, raw_trigger_mode: Any) -> str:
    mode = str(raw_trigger_mode or "").strip().upper()
    if mode in _FUNDING_TRIGGER_MODES:
        return mode
    if str(strategy_type or "").strip().upper() == "FUNDING_CARRY":
        return SINGLE_CARRY_TRIGGER_MODE
    return mode


def _is_confluence_metrics(metrics: Any) -> bool:
    if not isinstance(metrics, dict):
        return False
    return str(metrics.get("trigger_mode") or "").strip().upper() == CONFLUENCE_TRIGGER_MODE


def _is_interval_accel_metrics(metrics: Any) -> bool:
    if not isinstance(metrics, dict):
        return False
    return str(metrics.get("trigger_mode") or "").strip().upper() == INTERVAL_ACCEL_TRIGGER_MODE


def _is_interval_revert_metrics(metrics: Any) -> bool:
    if not isinstance(metrics, dict):
        return False
    return str(metrics.get("trigger_mode") or "").strip().upper() == INTERVAL_REVERT_TRIGGER_MODE


def _is_interval_transition_metrics(metrics: Any) -> bool:
    return _is_interval_accel_metrics(metrics) or _is_interval_revert_metrics(metrics)


def _is_fixed_ttl_trigger_mode(metrics: Any) -> bool:
    """固定周期/事件型套利模式（共振/周期加速/周期恢复）：锁死触发开仓基差，禁用 30s 边际噪声升级与无限顺延 TTL。"""
    return _is_confluence_metrics(metrics) or _is_interval_transition_metrics(metrics)


def _effective_spread_comparison_edge(metrics: Any) -> float | None:
    """空窗短平快路线按 scalp_zero_funding_net_pct 同量纲比对升级/冷却，其余保持 conservative_net_edge_pct 原契约。"""
    if not isinstance(metrics, dict):
        return None
    if metrics.get("short_window_scalp"):
        scalp_edge = _finite_float(metrics.get("scalp_zero_funding_net_pct"))
        if scalp_edge is not None:
            return scalp_edge
    return _finite_float(metrics.get("conservative_net_edge_pct", metrics.get("net_edge_pct")))


def _is_short_window_cap_mismatch(regime: ArbitrageRegimeReport | None) -> bool:
    """空窗通道封顶错配硬闸：拦截收息腿触/逼近封顶（>=85%）且付息腿封顶更宽（> +0.05%）的杀猪盘。"""
    if regime is None:
        return False
    if regime.cap_mismatch_risk:
        return True
    b_leg, s_leg = regime.buy_leg, regime.sell_leg
    if b_leg.market_type != "future" or s_leg.market_type != "future":
        return False
    b_rate = _finite_float(b_leg.effective_funding_rate_pct)
    if b_rate is None:
        b_rate = _finite_float(b_leg.raw_funding_rate_pct)
    s_rate = _finite_float(s_leg.effective_funding_rate_pct)
    if s_rate is None:
        s_rate = _finite_float(s_leg.raw_funding_rate_pct)
    if b_rate is None or s_rate is None:
        return False
    b_cf = -b_rate
    s_cf = s_rate
    if b_cf > 0.0 and s_cf < 0.0:
        recv_leg, recv_rate, pay_leg, pay_rate = b_leg, b_rate, s_leg, s_rate
    elif s_cf > 0.0 and b_cf < 0.0:
        recv_leg, recv_rate, pay_leg, pay_rate = s_leg, s_rate, b_leg, b_rate
    else:
        return False

    def _bound_for_rate(leg: LegFundingPremiumState, rate: float) -> float | None:
        if rate < 0.0:
            val = _finite_float(leg.floor_pct)
            return abs(val) if (val is not None and val < 0.0) else None
        if rate > 0.0:
            val = _finite_float(leg.cap_pct)
            return abs(val) if (val is not None and val > 0.0) else None
        return None

    recv_bound = _bound_for_rate(recv_leg, recv_rate)
    pay_bound = _bound_for_rate(pay_leg, pay_rate)
    if recv_bound is None or pay_bound is None or recv_bound <= 0.0:
        return False
    recv_near_cap = bool(recv_leg.is_capped or abs(recv_rate) >= 0.85 * recv_bound)
    return recv_near_cap and (pay_bound > recv_bound + 0.05)


def _compute_short_window_tail_60m(
    buy_mkt: MarketSnapshot | None,
    sell_mkt: MarketSnapshot | None,
    sym_markets: list[MarketSnapshot],
    buy_tr: Any,
    sell_tr: Any,
    *,
    trading_schedule: Any = None,
    now: datetime,
) -> float | None:
    """计算未来 60m 内所有逆风结算事件累计净现金流（含错相事件，严防单刀核爆）。"""
    if buy_mkt is None or sell_mkt is None:
        return None
    from app.services.triage_equilibrium import (
        _notional_weights,
        _peer_index_median,
        project_leg_funding,
        simulate_transition_aware_timeline,
    )

    w_b, w_s = _notional_weights(buy_mkt, sell_mkt)
    pm_b = _peer_index_median(sym_markets, target_leg=buy_mkt)
    pm_s = _peer_index_median(sym_markets, target_leg=sell_mkt)
    b_proj = project_leg_funding(
        buy_mkt,
        side="long",
        now=now,
        notional_weight=w_b,
        peer_index_median=pm_b,
        trading_schedule=trading_schedule,
    )
    s_proj = project_leg_funding(
        sell_mkt,
        side="short",
        now=now,
        notional_weight=w_s,
        peer_index_median=pm_s,
        trading_schedule=trading_schedule,
    )
    if buy_mkt.market_type == MarketType.FUTURE and b_proj.next_settlement_at is None:
        return None
    if sell_mkt.market_type == MarketType.FUTURE and s_proj.next_settlement_at is None:
        return None
    tl_60m = simulate_transition_aware_timeline(
        b_proj,
        s_proj,
        buy_mkt,
        sell_mkt,
        now=now,
        buy_transition=buy_tr,
        sell_transition=sell_tr,
        horizon_hours=1,
    )
    return sum(min(0.0, float(ev.net_cf_pct)) for ev in tl_60m if ev.offset_minutes <= 60.0 + 1e-6)


def _eval_track_label(eval_track: str) -> str:
    return "口径2·试跑" if eval_track == EVAL_TRACK_TRIAL else "口径1·标准"


def _score_interval_accel(
    *,
    exec_open_500_pct: float,
    dyn_4h_net_after_friction_pct: float,
    min_depth_usdt: float,
    volume_24h_usdt: float,
    is_locked_okx: bool = False,
) -> float:
    """周期加速套利打分（0–100）：综合 4h 扣摩擦动态净息、开仓基差垫与深度/成交额。"""
    edge_base = max(float(dyn_4h_net_after_friction_pct), float(exec_open_500_pct) * 0.8 + float(dyn_4h_net_after_friction_pct) * 0.5)
    net_score = max(0.0, min(55.0, 22.0 + edge_base * 35.0))
    open_score = max(0.0, min(15.0, (float(exec_open_500_pct) + 0.20) * 15.0))
    lock_bonus = 6.0 if is_locked_okx else 0.0
    if min_depth_usdt >= 500.0:
        depth_score = max(4.0, min(14.0, 4.0 + 10.0 * log10(min_depth_usdt / 500.0)))
    elif min_depth_usdt > 0.0:
        depth_score = max(0.0, 4.0 * (min_depth_usdt / 500.0))
    else:
        depth_score = 0.0
    if volume_24h_usdt >= 1_000_000.0:
        vol_score = max(3.0, min(10.0, 3.0 + 7.0 * log10(volume_24h_usdt / 1_000_000.0)))
    elif volume_24h_usdt > 0.0:
        vol_score = max(0.0, 3.0 * (volume_24h_usdt / 1_000_000.0))
    else:
        vol_score = 0.0
    return round(min(100.0, max(0.0, net_score + open_score + lock_bonus + depth_score + vol_score)), 2)


def _score_interval_revert(
    *,
    reversion_net_room_pct: float,
    dyn_8h_net_cf_pct: float,
    min_depth_usdt: float,
    volume_24h_usdt: float,
) -> float:
    """周期恢复回归套利打分（0–100）：综合回归净空间、切后 8h 净息与深度/成交额。"""
    room_score = max(0.0, min(50.0, 18.0 + float(reversion_net_room_pct) * 32.0))
    cf_score = max(0.0, min(20.0, 8.0 + float(dyn_8h_net_cf_pct) * 30.0))
    if min_depth_usdt >= 500.0:
        depth_score = max(4.0, min(15.0, 4.0 + 11.0 * log10(min_depth_usdt / 500.0)))
    elif min_depth_usdt > 0.0:
        depth_score = max(0.0, 4.0 * (min_depth_usdt / 500.0))
    else:
        depth_score = 0.0
    if volume_24h_usdt >= 1_000_000.0:
        vol_score = max(3.0, min(15.0, 3.0 + 10.0 * log10(volume_24h_usdt / 1_000_000.0)))
    elif volume_24h_usdt > 0.0:
        vol_score = max(0.0, 3.0 * (volume_24h_usdt / 1_000_000.0))
    else:
        vol_score = 0.0
    return round(min(100.0, max(0.0, room_score + cf_score + depth_score + vol_score)), 2)


def _effective_settlement_quote(market: MarketSnapshot) -> str:
    raw_q = (market.original_quote_currency or "").strip().upper()
    if raw_q:
        return raw_q
    if market.exchange.strip().lower() in {"hyperliquid", "lighter"}:
        return "USDC"
    q = (market.quote or "USDT").strip().upper()
    return q or "USDT"


def _score_confluence(
    *,
    expected_8h_net_after_friction_pct: float,
    min_depth_usdt: float,
    volume_24h_usdt: float,
) -> float:
    """双正共振极简打分（0–100）：8h 扣往返盘口摩擦后预期净收益 + 深度/成交额 log10。"""
    net_score = max(0.0, min(60.0, 25.0 + float(expected_8h_net_after_friction_pct) * 80.0))
    if min_depth_usdt >= 500.0:
        depth_score = max(4.0, min(20.0, 4.0 + 16.0 * log10(min_depth_usdt / 500.0)))
    elif min_depth_usdt > 0.0:
        depth_score = max(0.0, 4.0 * (min_depth_usdt / 500.0))
    else:
        depth_score = 0.0
    if volume_24h_usdt >= 1_000_000.0:
        vol_score = max(4.0, min(20.0, 4.0 + 12.0 * log10(volume_24h_usdt / 1_000_000.0)))
    elif volume_24h_usdt > 0.0:
        vol_score = max(0.0, 4.0 * (volume_24h_usdt / 1_000_000.0))
    else:
        vol_score = 0.0
    return round(min(100.0, max(0.0, net_score + depth_score + vol_score)), 2)

_SECRET_PATTERNS = (
    re.compile(r"(https://open\.feishu\.cn/open-apis/bot/v2/hook/)[A-Za-z0-9_-]+"),
    re.compile(r"(?i)(x-hook-token|authorization|secret|api[_-]?key|token)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(r"(?i)\b(bearer)\s+[^\s,;\"']+"),
)


def _redact_text(text: str) -> str:
    out = text
    out = _SECRET_PATTERNS[0].sub(r"\1***REDACTED***", out)
    out = _SECRET_PATTERNS[1].sub(r"\1=***REDACTED***", out)
    out = _SECRET_PATTERNS[2].sub(r"\1 ***REDACTED***", out)
    return re.sub(r"(?i)(https?://)[^@\s/]+@", r"\1***REDACTED***@", out)


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, list):
        return [_redact_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _redact_obj(v) for k, v in obj.items()}
    return obj


def baseline_route_key(
    pair_type: str,
    symbol: str,
    buy_exchange: str,
    buy_market_type: str,
    sell_exchange: str,
    sell_market_type: str,
) -> str:
    return (
        f"{str(pair_type).upper()}:{str(symbol).upper()}:"
        f"{str(buy_exchange).lower()}:{str(buy_market_type).lower()}:"
        f"{str(sell_exchange).lower()}:{str(sell_market_type).lower()}"
    )


def signal_key_for_route(
    strategy_type: str,
    pair_type: str,
    symbol: str,
    buy_exchange: str,
    buy_market_type: str,
    sell_exchange: str,
    sell_market_type: str,
    *,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    epoch_tag: str = "",
) -> str:
    base = (
        f"semi:{strategy_type.lower()}:{symbol.upper()}:{pair_type.upper()}:"
        f"{buy_exchange.lower()}:{buy_market_type.lower()}:{(buy_hl_dex or 'main').lower()}:"
        f"{sell_exchange.lower()}:{sell_market_type.lower()}:{(sell_hl_dex or 'main').lower()}"
    )
    return f"{base}:{epoch_tag}" if epoch_tag else base


def watch_signal_id(
    signal_key: str,
    *,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
) -> str:
    """为内存 WATCH 队列生成跨扫描轮次稳定的确定性 ID（w_ 前缀与 SQLite 随机主键隔离）。"""
    material = f"{signal_key}|{buy_raw_symbol or ''}|{sell_raw_symbol or ''}"
    return "w_" + hashlib.sha1(material.encode("utf-8")).hexdigest()[:14]


def _percentile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    idx = (len(sorted_values) - 1) * max(0.0, min(1.0, p))
    lo = int(idx)
    hi = min(len(sorted_values) - 1, lo + 1)
    frac = idx - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


@dataclass(frozen=True)
class BaselineStats:
    sample_count: int
    span_minutes: float
    p10: float | None
    p50: float | None
    p90: float | None
    min_val: float | None
    max_val: float | None
    current_percentile: float | None
    delta_from_p50_pct: float | None
    new_listing_no_baseline: bool
    recent_4h_count: int = 0
    recent_4h_p50: float | None = None
    recent_4h_p90: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "span_minutes": round(self.span_minutes, 1),
            "p10": round(self.p10, 4) if self.p10 is not None else None,
            "p50": round(self.p50, 4) if self.p50 is not None else None,
            "p90": round(self.p90, 4) if self.p90 is not None else None,
            "min": round(self.min_val, 4) if self.min_val is not None else None,
            "max": round(self.max_val, 4) if self.max_val is not None else None,
            "current_percentile": round(self.current_percentile, 1) if self.current_percentile is not None else None,
            "delta_from_p50_pct": round(self.delta_from_p50_pct, 4) if self.delta_from_p50_pct is not None else None,
            "new_listing_no_baseline": self.new_listing_no_baseline,
            "recent_4h_count": self.recent_4h_count,
            "recent_4h_p50": round(self.recent_4h_p50, 4) if self.recent_4h_p50 is not None else None,
            "recent_4h_p90": round(self.recent_4h_p90, 4) if self.recent_4h_p90 is not None else None,
        }


class _RouteRing:
    """紧凑固定槽位 24h 基线环（15 分钟分桶，array('f') 极省内存）。"""

    __slots__ = ("buckets", "values", "count", "first_ts", "last_ts")

    def __init__(self) -> None:
        self.buckets = array("q")
        self.values = array("f")
        self.count = 0
        self.first_ts = 0
        self.last_ts = 0

    def observe(self, spread_pct: float, now_s: int) -> None:
        if not isfinite(spread_pct):
            return
        bucket = now_s // BASELINE_BUCKET_SECONDS
        if self.count == 0:
            self.first_ts = now_s
        self.last_ts = max(self.last_ts, now_s)
        if self.count > 0 and self.buckets[-1] == bucket:
            # 同 15m 桶采用保守指数平滑，保留常态基线不被单点毛刺污染
            self.values[-1] = float(self.values[-1] * 0.7 + spread_pct * 0.3)
            return
        if self.count > 0 and bucket < self.buckets[-1]:
            return
        self.buckets.append(bucket)
        self.values.append(float(spread_pct))
        self.count += 1
        if self.count > BASELINE_BUCKETS:
            del self.buckets[0]
            del self.values[0]
            self.count -= 1

    def active_entries(self, now_s: int) -> tuple[list[float], int | None]:
        cur_bucket = now_s // BASELINE_BUCKET_SECONDS
        min_bucket = cur_bucket - BASELINE_BUCKETS
        vals: list[float] = []
        earliest_b: int | None = None
        for b, v in zip(self.buckets, self.values):
            if b >= min_bucket:
                vals.append(float(v))
                if earliest_b is None or b < earliest_b:
                    earliest_b = int(b)
        return vals, earliest_b

    def recent_4h_closed_values(self, now_s: int) -> list[float]:
        """仅返回已闭合近 4h 历史桶（严格排除当前写入桶 cur_bucket，防 EMA 自噬抬高 P90）。"""
        cur_bucket = now_s // BASELINE_BUCKET_SECONDS
        min_4h_bucket = cur_bucket - RECENT_4H_BUCKETS
        return [float(v) for b, v in zip(self.buckets, self.values) if min_4h_bucket <= b < cur_bucket]

    def active_values(self, now_s: int) -> list[float]:
        vals, _ = self.active_entries(now_s)
        return vals


class RollingSpreadBaseline:
    """有界 24h 滚动价差基线（支持从 opportunity_history 启动回填消除冷启动真空）。"""

    def __init__(self, *, max_routes: int = MAX_BASELINE_ROUTES) -> None:
        self._max_routes = max(64, max_routes)
        self._rings: OrderedDict[str, _RouteRing] = OrderedDict()

    def observe(self, key: str, spread_pct: float, now_s: int) -> None:
        if not isfinite(spread_pct):
            return
        ring = self._rings.get(key)
        if ring is None:
            while len(self._rings) >= self._max_routes:
                self._rings.popitem(last=False)
            ring = _RouteRing()
            self._rings[key] = ring
        else:
            self._rings.move_to_end(key)
        ring.observe(spread_pct, now_s)

    async def backfill_from_history(
        self,
        db: aiosqlite.Connection,
        *,
        now: datetime | None = None,
        lookback_hours: int = 24,
        max_rows: int = 120_000,
        chunk_size: int = 5_000,
        min_volume_24h_usdt: float = BASELINE_MIN_VOLUME_USDT,
        excluded_exchanges: frozenset[str] = DEFAULT_EXCLUDED_SIGNAL_EXCHANGES,
    ) -> int:
        """启动时按键集分片流式回填最近 24h opportunity_history，SQL 层过滤低量/禁所并控扫描上限。"""
        current = now or datetime.now(UTC)
        cutoff = (current - timedelta(hours=lookback_hours)).isoformat()
        loaded = 0
        scanned = 0
        last_obs = ""
        last_id = 0
        batch_limit = max(200, min(int(chunk_size), max_rows))
        min_vol = max(0.0, float(min_volume_24h_usdt))
        excluded = frozenset(ex.strip().lower() for ex in excluded_exchanges if ex and ex.strip())
        excluded_sorted = sorted(excluded)
        excl_sql = ""
        excl_params: list[Any] = []
        if excluded_sorted:
            placeholders = ",".join("?" for _ in excluded_sorted)
            excl_sql = (
                f"AND LOWER(COALESCE(h.buy_exchange, '')) NOT IN ({placeholders})\n"
                f"                      AND LOWER(COALESCE(h.sell_exchange, '')) NOT IN ({placeholders})"
            )
            excl_params = [*excluded_sorted, *excluded_sorted]
        sql = f"""
                    SELECT h.id, h.observed_at, h.type, h.symbol,
                           h.buy_exchange, h.buy_market_type,
                           h.sell_exchange, h.sell_market_type,
                           h.open_spread_scaled
                    FROM opportunity_history h
                    WHERE h.observed_at >= ?
                      AND (h.observed_at > ? OR (h.observed_at = ? AND h.id > ?))
                      AND h.open_spread_scaled IS NOT NULL
                      AND COALESCE(h.buy_volume_24h_usdt, h.sell_volume_24h_usdt) IS NOT NULL
                      AND (h.buy_volume_24h_usdt IS NULL OR h.buy_volume_24h_usdt >= ?)
                      AND (h.sell_volume_24h_usdt IS NULL OR h.sell_volume_24h_usdt >= ?)
                      {excl_sql}
                      AND NOT EXISTS (
                        SELECT 1 FROM market_invalid_opportunities inv
                        WHERE inv.opportunity_id = h.opportunity_id
                          AND h.observed_at <= inv.observed_at
                      )
                    ORDER BY h.observed_at ASC, h.id ASC
                    LIMIT ?
                    """
        while scanned < max_rows:
            remaining = min(batch_limit, max_rows - scanned)
            try:
                async with db.execute(
                    sql,
                    (cutoff, last_obs, last_obs, last_id, min_vol, min_vol, *excl_params, remaining),
                ) as cursor:
                    rows = await cursor.fetchall()
            except Exception as exc:  # noqa: BLE001 - 历史表缺失/只读异常不得阻断启动
                logger.warning("RollingSpreadBaseline backfill skipped: %s", exc)
                return loaded

            if not rows:
                break
            scanned += len(rows)
            for row in rows:
                last_obs = str(row["observed_at"])
                last_id = int(row["id"])
                try:
                    obs_dt = datetime.fromisoformat(last_obs)
                    if obs_dt.tzinfo is None:
                        obs_dt = obs_dt.replace(tzinfo=UTC)
                    ts_s = int(obs_dt.timestamp())
                    spread_pct = float(row["open_spread_scaled"]) / PERCENT_SCALE
                    key = baseline_route_key(
                        row["type"],
                        row["symbol"],
                        row["buy_exchange"],
                        row["buy_market_type"],
                        row["sell_exchange"],
                        row["sell_market_type"],
                    )
                    self.observe(key, spread_pct, ts_s)
                    loaded += 1
                except Exception:  # noqa: BLE001 - 单行坏数据跳过
                    continue
            if len(rows) < remaining:
                break
        return loaded

    def stats(
        self,
        key: str,
        *,
        current_spread_pct: float | None = None,
        now_s: int | None = None,
    ) -> BaselineStats:
        ts = now_s if now_s is not None else int(time.time())
        ring = self._rings.get(key)
        if ring is None:
            return BaselineStats(
                sample_count=0,
                span_minutes=0.0,
                p10=None,
                p50=None,
                p90=None,
                min_val=None,
                max_val=None,
                current_percentile=None,
                delta_from_p50_pct=None,
                new_listing_no_baseline=True,
            )
        vals, earliest_b = ring.active_entries(ts)
        if not vals:
            return BaselineStats(
                sample_count=0,
                span_minutes=0.0,
                p10=None,
                p50=None,
                p90=None,
                min_val=None,
                max_val=None,
                current_percentile=None,
                delta_from_p50_pct=None,
                new_listing_no_baseline=True,
            )
        vals.sort()
        # 断流 >24h 恢复首拍时，用存活窗口内最早桶锚定 effective_first_ts，避免陈旧 first_ts 虚抬 span_minutes
        effective_first_ts = (
            max(ring.first_ts, earliest_b * BASELINE_BUCKET_SECONDS)
            if earliest_b is not None
            else ring.first_ts
        )
        span_min = max(0.0, (min(ts, ring.last_ts) - effective_first_ts) / 60.0)
        p10 = _percentile(vals, 0.10)
        p50 = _percentile(vals, 0.50)
        p90 = _percentile(vals, 0.90)
        cur_pct: float | None = None
        delta_p50: float | None = None
        if current_spread_pct is not None and isfinite(current_spread_pct):
            below = sum(1 for v in vals if v <= current_spread_pct)
            cur_pct = below / len(vals) * 100.0
            delta_p50 = current_spread_pct - p50
        recent_vals = ring.recent_4h_closed_values(ts)
        recent_4h_count = len(recent_vals)
        recent_4h_p50: float | None = None
        recent_4h_p90: float | None = None
        if recent_4h_count >= RECENT_4H_MIN_BUCKETS:
            recent_vals.sort()
            recent_4h_p50 = _percentile(recent_vals, 0.50)
            recent_4h_p90 = _percentile(recent_vals, 0.90)
        return BaselineStats(
            sample_count=len(vals),
            span_minutes=span_min,
            p10=p10,
            p50=p50,
            p90=p90,
            min_val=vals[0],
            max_val=vals[-1],
            current_percentile=cur_pct,
            delta_from_p50_pct=delta_p50,
            new_listing_no_baseline=(span_min < 30.0 or len(vals) < 3),
            recent_4h_count=recent_4h_count,
            recent_4h_p50=recent_4h_p50,
            recent_4h_p90=recent_4h_p90,
        )


@dataclass(frozen=True)
class VenueAnchorReport:
    healthy_venue_count: int
    reference_median_price: float | None
    outlier_leg: str  # buy | sell | both | none | unknown
    buy_dev_bps: float | None
    sell_dev_bps: float | None
    ladder: tuple[dict[str, Any], ...]
    index_median_price: float | None = None
    index_max_gap_pct: float | None = None
    buy_index_price: float | None = None
    sell_index_price: float | None = None
    buy_sell_index_diff_pct: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "healthy_venue_count": self.healthy_venue_count,
            "reference_median_price": self.reference_median_price,
            "outlier_leg": self.outlier_leg,
            "buy_dev_bps": round(self.buy_dev_bps, 2) if self.buy_dev_bps is not None else None,
            "sell_dev_bps": round(self.sell_dev_bps, 2) if self.sell_dev_bps is not None else None,
            "index_median_price": self.index_median_price,
            "index_max_gap_pct": round(self.index_max_gap_pct, 4) if self.index_max_gap_pct is not None else None,
            "buy_index_price": self.buy_index_price,
            "sell_index_price": self.sell_index_price,
            "buy_sell_index_diff_pct": (
                round(self.buy_sell_index_diff_pct, 4) if self.buy_sell_index_diff_pct is not None else None
            ),
            "ladder": list(self.ladder),
        }


def build_venue_anchor(
    markets: list[MarketSnapshot],
    *,
    symbol: str,
    buy_exchange: str,
    buy_market_type: MarketType,
    sell_exchange: str,
    sell_market_type: MarketType,
    now: datetime,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    ignored_exchanges: set[str] = frozenset(),
    excluded_ref_exchanges: frozenset[str] = DEFAULT_EXCLUDED_REF_EXCHANGES,
    max_age_seconds: float = 30.0,
    frozen_market_keys: frozenset[Any] = frozenset(),
) -> VenueAnchorReport:
    """构建同标的跨所实时锚定价带，剔除长期脱锚/冻结源后识别单边偏离腿。"""
    sym_upper = symbol.upper()
    ts = now.timestamp()
    buy_ex = buy_exchange.lower()
    sell_ex = sell_exchange.lower()
    buy_raw_u = (buy_raw_symbol or "").strip().upper() or None
    sell_raw_u = (sell_raw_symbol or "").strip().upper() or None

    def _norm_anchor_dex(ex_name: str, dex_val: str | None) -> str:
        d = (dex_val or "").strip().lower()
        return (d or "main") if ex_name == "hyperliquid" else d

    buy_dex_norm = _norm_anchor_dex(buy_ex, buy_hl_dex) if (buy_hl_dex is not None or buy_ex == "hyperliquid") else None
    sell_dex_norm = _norm_anchor_dex(sell_ex, sell_hl_dex) if (sell_hl_dex is not None or sell_ex == "hyperliquid") else None
    local_limit_s = max(15.0, float(max_age_seconds))
    source_limit_s = max(90.0, local_limit_s * 3.0)

    entries: list[dict[str, Any]] = []
    ref_mids: list[float] = []
    ref_indices: list[float] = []
    buy_mid: float | None = None
    sell_mid: float | None = None
    buy_index_price: float | None = None
    sell_index_price: float | None = None

    for m in markets:
        if m.symbol.upper() != sym_upper:
            continue
        if m.identity_collision and not m.asset_id:
            continue
        if not _has_executable_book(m):
            continue
        if frozen_market_keys and market_key(m) in frozen_market_keys:
            continue
        local_dt = m.timestamp if m.timestamp.tzinfo is not None else m.timestamp.replace(tzinfo=UTC)
        local_age_s = max(0.0, ts - local_dt.timestamp())
        source_age_s = max(0.0, ts - _market_observed_at(m).timestamp())
        if local_age_s > local_limit_s or source_age_s > source_limit_s:
            continue
        age_s = local_age_s
        ex = m.exchange.lower()
        if ex in ignored_exchanges:
            continue
        mid = (m.bid + m.ask) / 2.0
        if not isfinite(mid) or mid <= 0:
            continue
        is_buy = (
            ex == buy_ex
            and m.market_type == buy_market_type
            and (buy_raw_u is None or (m.raw_symbol or "").strip().upper() == buy_raw_u)
            and (buy_dex_norm is None or _norm_anchor_dex(ex, m.dex) == buy_dex_norm)
        )
        is_sell = (
            ex == sell_ex
            and m.market_type == sell_market_type
            and (sell_raw_u is None or (m.raw_symbol or "").strip().upper() == sell_raw_u)
            and (sell_dex_norm is None or _norm_anchor_dex(ex, m.dex) == sell_dex_norm)
        )
        leg_idx: float | None = None
        if m.market_type == MarketType.SPOT:
            leg_idx = mid
        elif m.index_price is not None and isfinite(m.index_price) and m.index_price > 0:
            leg_idx = float(m.index_price)

        leg_prem: float | None = None
        if m.market_type == MarketType.SPOT:
            leg_prem = 0.0
        elif m.premium_index_pct is not None and isfinite(m.premium_index_pct):
            leg_prem = float(m.premium_index_pct)
        elif (
            m.mark_price is not None
            and isfinite(m.mark_price)
            and leg_idx is not None
            and leg_idx > 0
        ):
            leg_prem = (float(m.mark_price) - leg_idx) / leg_idx * 100.0
        elif leg_idx is not None and leg_idx > 0:
            leg_prem = (mid - leg_idx) / leg_idx * 100.0

        if is_buy:
            buy_mid = mid
            if leg_idx is not None:
                buy_index_price = leg_idx
        if is_sell:
            sell_mid = mid
            if leg_idx is not None:
                sell_index_price = leg_idx
        in_ref_pool = (ex not in excluded_ref_exchanges) or is_buy or is_sell
        if in_ref_pool:
            ref_mids.append(mid)
            if m.market_type == MarketType.FUTURE and leg_idx is not None:
                ref_indices.append(leg_idx)
        entries.append(
            {
                "exchange": ex,
                "market_type": m.market_type.value,
                "raw_symbol": m.raw_symbol,
                "dex": m.dex,
                "bid": m.bid,
                "ask": m.ask,
                "mid": mid,
                "index_price": leg_idx,
                "premium_pct": round(leg_prem, 4) if (leg_prem is not None and isfinite(leg_prem)) else None,
                "age_ms": int(age_s * 1000),
                "is_buy_leg": is_buy,
                "is_sell_leg": is_sell,
                "excluded_from_anchor": not in_ref_pool,
            }
        )

    entries.sort(key=lambda item: item["mid"])
    unique_ref_venues = len({e["exchange"] for e in entries if not e["excluded_from_anchor"]})
    median_price: float | None = None
    if len(ref_mids) >= 3:
        sorted_mids = sorted(ref_mids)
        mid_idx = len(sorted_mids) // 2
        median_price = (
            sorted_mids[mid_idx]
            if len(sorted_mids) % 2 == 1
            else (sorted_mids[mid_idx - 1] + sorted_mids[mid_idx]) / 2.0
        )

    index_median_price: float | None = None
    index_max_gap_pct: float | None = None
    if len(ref_indices) >= 2:
        sorted_idx = sorted(ref_indices)
        i_mid = len(sorted_idx) // 2
        index_median_price = (
            sorted_idx[i_mid]
            if len(sorted_idx) % 2 == 1
            else (sorted_idx[i_mid - 1] + sorted_idx[i_mid]) / 2.0
        )
        if index_median_price > 0:
            index_max_gap_pct = (sorted_idx[-1] - sorted_idx[0]) / index_median_price * 100.0
            for e in entries:
                ep = e.get("index_price")
                if isinstance(ep, (int, float)) and isfinite(ep) and ep > 0:
                    e["index_dev_from_median_pct"] = round((ep - index_median_price) / index_median_price * 100.0, 4)

    buy_sell_index_diff_pct: float | None = None
    if buy_index_price is not None and sell_index_price is not None and (buy_index_price + sell_index_price) > 0:
        buy_sell_index_diff_pct = 2.0 * (sell_index_price - buy_index_price) / (sell_index_price + buy_index_price) * 100.0

    buy_dev_bps: float | None = None
    sell_dev_bps: float | None = None
    outlier_leg = "unknown"
    if median_price and median_price > 0:
        if buy_mid is not None:
            buy_dev_bps = (buy_mid - median_price) / median_price * 10_000.0
        if sell_mid is not None:
            sell_dev_bps = (sell_mid - median_price) / median_price * 10_000.0
        for e in entries:
            dev_bps = (e["mid"] - median_price) / median_price * 10_000.0
            e["dev_from_median_bps"] = round(dev_bps, 2)
            e["dev_from_median_pct"] = round(dev_bps / 100.0, 4)
        buy_out = buy_dev_bps is not None and abs(buy_dev_bps) >= 15.0
        sell_out = sell_dev_bps is not None and abs(sell_dev_bps) >= 15.0
        if buy_out and sell_out:
            outlier_leg = "both"
        elif buy_out:
            outlier_leg = "buy"
        elif sell_out:
            outlier_leg = "sell"
        else:
            outlier_leg = "none"

    return VenueAnchorReport(
        healthy_venue_count=unique_ref_venues,
        reference_median_price=median_price,
        outlier_leg=outlier_leg,
        buy_dev_bps=buy_dev_bps,
        sell_dev_bps=sell_dev_bps,
        ladder=tuple(entries),
        index_median_price=index_median_price,
        index_max_gap_pct=index_max_gap_pct,
        buy_index_price=buy_index_price,
        sell_index_price=sell_index_price,
        buy_sell_index_diff_pct=buy_sell_index_diff_pct,
    )


@dataclass(frozen=True)
class ImmediateSettlementCheck:
    ok: bool
    next_settlement_time: datetime | None
    minutes_to_settlement: float | None
    immediate_net_cashflow_pct: float | None
    long_settles_next: bool
    short_settles_next: bool
    conservative_expected_pnl_pct: float | None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "next_settlement_time": self.next_settlement_time.isoformat() if self.next_settlement_time else None,
            "minutes_to_settlement": round(self.minutes_to_settlement, 1) if self.minutes_to_settlement is not None else None,
            "immediate_net_cashflow_pct": (
                round(self.immediate_net_cashflow_pct, 5)
                if self.immediate_net_cashflow_pct is not None
                else None
            ),
            "long_settles_next": self.long_settles_next,
            "short_settles_next": self.short_settles_next,
            "conservative_expected_pnl_pct": (
                round(self.conservative_expected_pnl_pct, 5)
                if self.conservative_expected_pnl_pct is not None
                else None
            ),
            "reason": self.reason,
        }


def compute_immediate_settlement_check(
    candidate: FundingArbitrageCandidate,
    now: datetime,
    *,
    alignment_tolerance_seconds: float = 60.0,
) -> ImmediateSettlementCheck:
    """防 1h vs 8h 跨周期资费错配：校验最近一次实际结算时刻的净入账必须 > 0，并按保守周期折算预期收益。"""
    long_is_future = candidate.long_market_type == "future"
    short_is_future = candidate.short_market_type == "future"

    times: list[datetime] = []
    if long_is_future and candidate.long_next_settlement_time is not None:
        times.append(candidate.long_next_settlement_time)
    if short_is_future and candidate.short_next_settlement_time is not None:
        times.append(candidate.short_next_settlement_time)

    if not times:
        return ImmediateSettlementCheck(
            ok=False,
            next_settlement_time=None,
            minutes_to_settlement=None,
            immediate_net_cashflow_pct=None,
            long_settles_next=False,
            short_settles_next=False,
            conservative_expected_pnl_pct=None,
            reason="缺少未来结算时间戳",
        )
    if (long_is_future and candidate.long_next_settlement_time is None) or (
        short_is_future and candidate.short_next_settlement_time is None
    ):
        return ImmediateSettlementCheck(
            ok=False,
            next_settlement_time=min(times),
            minutes_to_settlement=(min(times) - now).total_seconds() / 60.0,
            immediate_net_cashflow_pct=None,
            long_settles_next=False,
            short_settles_next=False,
            conservative_expected_pnl_pct=None,
            reason="合约腿缺失下一次结算时间，禁止放行跨周期推流",
        )

    t_next = min(times)
    mins = (t_next - now).total_seconds() / 60.0
    long_settles = (
        long_is_future
        and candidate.long_next_settlement_time is not None
        and abs((candidate.long_next_settlement_time - t_next).total_seconds()) <= alignment_tolerance_seconds
    )
    short_settles = (
        short_is_future
        and candidate.short_next_settlement_time is not None
        and abs((candidate.short_next_settlement_time - t_next).total_seconds()) <= alignment_tolerance_seconds
    )

    long_rate = candidate.long_next_funding_pct if candidate.long_next_funding_pct is not None else 0.0
    short_rate = candidate.short_next_funding_pct if candidate.short_next_funding_pct is not None else 0.0
    # 做空正费率收息(+short_rate)，做多正费率付息(-long_rate)
    immediate_net = (short_rate if short_settles else 0.0) - (long_rate if long_settles else 0.0)

    # 跨周期保守折算：1h vs 8h 最多按 min(2, lcm/min_interval) 倍计入，绝不按 8 倍满额线性外推
    conservative_pnl = candidate.expected_cycle_pnl_pct
    intervals = [
        iv
        for iv in (candidate.long_funding_interval_hours, candidate.short_funding_interval_hours)
        if iv is not None and iv > 0
    ]
    if (
        len(intervals) == 2
        and intervals[0] != intervals[1]
        and candidate.funding_comparison_interval_hours
        and candidate.next_funding_edge_pct is not None
    ):
        min_iv = min(intervals)
        raw_mult = candidate.funding_comparison_interval_hours / min_iv
        capped_mult = min(2.0, raw_mult)
        if raw_mult > capped_mult:
            scaled_funding_edge = candidate.next_funding_edge_pct * (capped_mult / raw_mult)
            funding_diff = candidate.next_funding_edge_pct - scaled_funding_edge
            conservative_pnl = candidate.expected_cycle_pnl_pct - funding_diff

    if immediate_net <= 0.0:
        return ImmediateSettlementCheck(
            ok=False,
            next_settlement_time=t_next,
            minutes_to_settlement=mins,
            immediate_net_cashflow_pct=immediate_net,
            long_settles_next=long_settles,
            short_settles_next=short_settles,
            conservative_expected_pnl_pct=conservative_pnl,
            reason=f"最近一次结算净入账 {immediate_net:+.4f}% <= 0（跨周期错配风险）",
        )
    return ImmediateSettlementCheck(
        ok=True,
        next_settlement_time=t_next,
        minutes_to_settlement=mins,
        immediate_net_cashflow_pct=immediate_net,
        long_settles_next=long_settles,
        short_settles_next=short_settles,
        conservative_expected_pnl_pct=conservative_pnl,
        reason="",
    )


@dataclass(frozen=True)
class SemiAutoSignalCandidate:
    signal_id: str
    signal_key: str
    strategy_type: str  # SPREAD_REVERSION | FUNDING_CARRY | EVENT_DRIVEN
    tier: str  # ACTIONABLE | WATCH
    symbol: str
    pair_type: str
    route: dict[str, Any]
    metrics: dict[str, Any]
    red_flags: tuple[dict[str, Any], ...]
    score: float
    expires_at_ms: int
    created_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "signal_key": self.signal_key,
            "strategy_type": self.strategy_type,
            "tier": self.tier,
            "symbol": self.symbol,
            "pair_type": self.pair_type,
            "route": dict(self.route),
            "metrics": dict(self.metrics),
            "red_flags": list(self.red_flags),
            "score": round(self.score, 2),
            "expires_at_ms": self.expires_at_ms,
            "created_at_ms": self.created_at_ms,
        }


def _sig_has_surviving_alt_route(
    sig: dict[str, Any],
    *,
    buy_pat: str,
    sell_pat: str,
    both_directions: bool,
    risk_settings: Any | None = None,
    now: datetime | None = None,
) -> bool:
    """检查经典折叠或统一波次信号的 alt_routes 中是否仍有未被当前规则及全量生效静音拦截的存活备选。"""
    metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
    raw_alts = metrics.get("alt_routes")
    if not isinstance(raw_alts, list) or not raw_alts:
        return False
    sym = str(sig.get("symbol") or (sig.get("route") or {}).get("symbol") or "").strip().upper()
    now_dt = now or datetime.now(UTC)
    for alt in raw_alts:
        if not isinstance(alt, dict):
            continue
        ab = str(alt.get("buy_exchange") or "").lower()
        as_ = str(alt.get("sell_exchange") or "").lower()
        if not ab or not as_:
            continue
        ab_raw = alt.get("buy_raw_symbol") if isinstance(alt.get("buy_raw_symbol"), str) else None
        as_raw = alt.get("sell_raw_symbol") if isinstance(alt.get("sell_raw_symbol"), str) else None
        ab_dex = effective_leg_hl_dex(ab, alt.get("buy_hl_dex"), ab_raw)
        as_dex = effective_leg_hl_dex(as_, alt.get("sell_hl_dex"), as_raw)
        direct = exchange_rule_matches(buy_pat, ab, ab_dex) and exchange_rule_matches(sell_pat, as_, as_dex)
        reverse = (
            both_directions
            and exchange_rule_matches(buy_pat, as_, as_dex)
            and exchange_rule_matches(sell_pat, ab, ab_dex)
        )
        if direct or reverse:
            continue
        if risk_settings is not None:
            alt_sym = str(alt.get("symbol") or sym).strip().upper()
            if alt_sym and route_is_muted(
                alt_sym,
                ab,
                as_,
                risk_settings,
                now_dt,
                buy_hl_dex=alt.get("buy_hl_dex") if isinstance(alt.get("buy_hl_dex"), str) else None,
                sell_hl_dex=alt.get("sell_hl_dex") if isinstance(alt.get("sell_hl_dex"), str) else None,
                buy_raw_symbol=ab_raw,
                sell_raw_symbol=as_raw,
            ):
                continue
        return True
    return False


class SemiSignalRepository:
    """仅持久化 ACTIONABLE 信号至 SQLite semi_signals（上限 1000 条），驱动深链回查与 dismiss 重试。"""

    def __init__(
        self,
        db: aiosqlite.Connection,
        *,
        max_rows: int = MAX_STORED_SEMI_SIGNALS,
        db_lock: asyncio.Lock | None = None,
    ) -> None:
        self.db = db
        self.max_rows = max(64, max_rows)
        self._lock = db_lock if db_lock is not None else asyncio.Lock()

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        raw_metrics = json.loads(row["metrics_json"])
        public_metrics = (
            {k: v for k, v in raw_metrics.items() if not str(k).startswith("_")}
            if isinstance(raw_metrics, dict)
            else raw_metrics
        )
        created_ms = int(row["created_at_ms"])
        first_ms = (
            _valid_epoch_ms(raw_metrics.get("first_triggered_at_ms"))
            if isinstance(raw_metrics, dict)
            else None
        )
        trigger_open_spread = (
            _finite_float(raw_metrics.get("_trigger_open_spread_pct"))
            if isinstance(raw_metrics, dict)
            else None
        )
        row_keys = set(row.keys()) if hasattr(row, "keys") else set()
        defects_val = None
        if "defects_json" in row_keys and row["defects_json"]:
            try:
                defects_val = json.loads(row["defects_json"])
            except Exception:  # noqa: BLE001
                defects_val = None
        frontier_val = None
        if "frontier_json" in row_keys and row["frontier_json"]:
            try:
                frontier_val = json.loads(row["frontier_json"])
            except Exception:  # noqa: BLE001
                frontier_val = None
        out: dict[str, Any] = {
            "signal_id": row["signal_id"],
            "signal_key": row["signal_key"],
            "strategy_type": row["strategy_type"],
            "symbol": row["symbol"],
            "pair_type": row["pair_type"],
            "route": json.loads(row["route_json"]),
            "metrics": public_metrics,
            "red_flags": json.loads(row["red_flags_json"]),
            "score": float(row["score"]),
            "status": row["status"],
            "delivery_state": row["delivery_state"],
            "source_version": int(row["source_version"]),
            "expires_at_ms": int(row["expires_at_ms"]),
            "dismiss_reason": row["dismiss_reason"],
            "retry_after_ms": int(row["retry_after_ms"]),
            "retry_count": int(row["retry_count"]),
            "created_at_ms": created_ms,
            "first_triggered_at_ms": first_ms if first_ms is not None else created_ms,
            "trigger_open_spread_pct": trigger_open_spread,
            "updated_at_ms": int(row["updated_at_ms"]),
        }
        if "group_key" in row_keys and row["group_key"] is not None:
            out["group_key"] = row["group_key"]
        if "wave_id" in row_keys and row["wave_id"] is not None:
            out["wave_id"] = row["wave_id"]
        if "tier" in row_keys and row["tier"] is not None:
            out["queue_tier"] = row["tier"]
        if "family" in row_keys and row["family"] is not None:
            out["family"] = row["family"]
        if "h_star" in row_keys and row["h_star"] is not None:
            out["h_star"] = row["h_star"]
        if "v_star" in row_keys and row["v_star"] is not None:
            out["v_star"] = float(row["v_star"])
        if defects_val is not None:
            out["defects"] = defects_val
        if frontier_val is not None:
            out["frontier"] = frontier_val
        if "primary_since_ts" in row_keys and row["primary_since_ts"] is not None:
            out["primary_since_ts"] = int(row["primary_since_ts"])
        return out

    async def upsert_unified_wave_signal(
        self,
        candidate: SemiAutoSignalCandidate,
        *,
        group_key: str,
        wave_id: str,
        queue_tier: str,
        family: str,
        h_star: str,
        v_star: float,
        defects: Sequence[dict[str, Any]],
        frontier_shadow: Sequence[dict[str, Any]],
        primary_since_ts: int,
        push_action: str,  # PUSH_NEW | UPDATE_IN_PLACE | SILENT
        should_increment_ver: bool,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """P0-b 统一波次原地写入：按 group_key 唯一维护活跃记录，切路线原地覆盖不撤旧卡、不弹推，仅实质变更才升 ver。"""
        from app.runtime.cache_epochs import triage_signals_write_guard

        with triage_signals_write_guard():
            return await self._upsert_unified_wave_signal_inner(
                candidate,
                group_key=group_key,
                wave_id=wave_id,
                queue_tier=queue_tier,
                family=family,
                h_star=h_star,
                v_star=v_star,
                defects=defects,
                frontier_shadow=frontier_shadow,
                primary_since_ts=primary_since_ts,
                push_action=push_action,
                should_increment_ver=should_increment_ver,
                now_ms=now_ms,
            )

    async def _upsert_unified_wave_signal_inner(
        self,
        candidate: SemiAutoSignalCandidate,
        *,
        group_key: str,
        wave_id: str,
        queue_tier: str,
        family: str,
        h_star: str,
        v_star: float,
        defects: Sequence[dict[str, Any]],
        frontier_shadow: Sequence[dict[str, Any]],
        primary_since_ts: int,
        push_action: str,
        should_increment_ver: bool,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        defects_str = json.dumps(list(defects), ensure_ascii=False)
        frontier_str = json.dumps(list(frontier_shadow), ensure_ascii=False)
        route_str = json.dumps(candidate.route, ensure_ascii=False)
        flags_str = json.dumps(list(candidate.red_flags), ensure_ascii=False)

        async with self._lock:
            async with self.db.execute(
                "SELECT * FROM semi_signals WHERE group_key = ? ORDER BY updated_at_ms DESC LIMIT 1",
                (group_key,),
            ) as cur:
                existing = await cur.fetchone()

            if existing is not None:
                sig_id = str(existing["signal_id"])
                old_ver = int(existing["source_version"])
                old_delivery = str(existing["delivery_state"])
                old_sig_key = str(existing["signal_key"])
                raw_metrics = dict(candidate.metrics)
                try:
                    prev_m = json.loads(existing["metrics_json"]) if existing["metrics_json"] else {}
                    if isinstance(prev_m, dict):
                        for k, v in prev_m.items():
                            if str(k).startswith("_") and k not in raw_metrics:
                                raw_metrics[k] = v
                except Exception:  # noqa: BLE001
                    pass
                # 若切到新 signal_key，安全挪开同 signal_key 的冲突行防 UNIQUE 冲突（旧 ACTIVE 行先置撤旧再改名防孤卡）
                if candidate.signal_key != old_sig_key:
                    await self.db.execute(
                        """
                        UPDATE semi_signals
                        SET status = 'INVALIDATED',
                            delivery_state = CASE
                                WHEN delivery_state = 'active_pushed' THEN 'pending_dismiss'
                                ELSE 'dismissed'
                            END,
                            source_version = source_version + 1,
                            dismiss_reason = COALESCE(NULLIF(dismiss_reason, ''), '新波次接管归档'),
                            signal_key = signal_key || ':arch:' || signal_id,
                            updated_at_ms = ?
                        WHERE signal_key = ? AND signal_id != ? AND status = 'ACTIVE'
                        """,
                        (ts, candidate.signal_key, sig_id),
                    )
                    await self.db.execute(
                        """
                        UPDATE semi_signals
                        SET signal_key = signal_key || ':arch:' || signal_id
                        WHERE signal_key = ? AND signal_id != ? AND status != 'ACTIVE'
                        """,
                        (candidate.signal_key, sig_id),
                    )
                next_ver = (
                    (old_ver + 1)
                    if (should_increment_ver or push_action in {"PUSH_NEW", "UPDATE_IN_PLACE", "SILENT_DISMISS"})
                    else old_ver
                )
                if push_action in {"PUSH_NEW", "UPDATE_IN_PLACE"}:
                    next_delivery = "pending_push"
                elif push_action == "SILENT_DISMISS":
                    # S→J 降层静默灰显：仅对曾推过卡的行发 pending_dismiss（或保留在途 pending_dismiss），Web 队列保持 ACTIVE 可见
                    next_delivery = (
                        "pending_dismiss"
                        if old_delivery in {"active_pushed", "pending_dismiss"}
                        else "dismissed"
                    )
                elif old_delivery == "pending_dismiss":
                    # 严禁静默更新吞掉在途撤卡指令，待 dispatcher 消费后再流转
                    next_delivery = "pending_dismiss"
                else:
                    # 静默更新/切路线：严禁转为 pending_dismiss，同时保留尚未被 dispatcher 消费的 pending_push
                    next_delivery = (
                        old_delivery
                        if old_delivery in {"active_pushed", "pending_push", "dismissed"}
                        else "dismissed"
                    )
                await self.db.execute(
                    """
                    UPDATE semi_signals
                    SET signal_key=?, strategy_type=?, symbol=?, pair_type=?, route_json=?,
                        metrics_json=?, red_flags_json=?, score=?, status='ACTIVE',
                        delivery_state=?, source_version=?, expires_at_ms=?, dismiss_reason='',
                        updated_at_ms=?, group_key=?, wave_id=?, tier=?, family=?, h_star=?,
                        v_star=?, defects_json=?, frontier_json=?, primary_since_ts=?
                    WHERE signal_id=?
                    """,
                    (
                        candidate.signal_key,
                        candidate.strategy_type,
                        candidate.symbol.upper(),
                        candidate.pair_type,
                        route_str,
                        json.dumps(raw_metrics, ensure_ascii=False),
                        flags_str,
                        float(candidate.score),
                        next_delivery,
                        next_ver,
                        int(candidate.expires_at_ms),
                        ts,
                        group_key,
                        wave_id,
                        queue_tier,
                        family,
                        h_star,
                        round(float(v_star), 4),
                        defects_str,
                        frontier_str,
                        int(primary_since_ts),
                        sig_id,
                    ),
                )
                await self.db.commit()
                async with self.db.execute(
                    "SELECT * FROM semi_signals WHERE signal_id = ?", (sig_id,)
                ) as cur:
                    row = await cur.fetchone()
                return self._row_to_dict(row) if row is not None else candidate.to_dict()

            # 新波次入库：对同 signal_key 的旧 ACTIVE 行先置撤旧再改名（凭其恒定 group_key 撤旧无孤卡），非 ACTIVE 行直接归档
            await self.db.execute(
                """
                UPDATE semi_signals
                SET status = 'INVALIDATED',
                    delivery_state = CASE
                        WHEN delivery_state = 'active_pushed' THEN 'pending_dismiss'
                        ELSE 'dismissed'
                    END,
                    source_version = source_version + 1,
                    dismiss_reason = COALESCE(NULLIF(dismiss_reason, ''), '新波次接管归档'),
                    signal_key = signal_key || ':arch:' || signal_id,
                    updated_at_ms = ?
                WHERE signal_key = ? AND status = 'ACTIVE'
                """,
                (ts, candidate.signal_key),
            )
            await self.db.execute(
                """
                UPDATE semi_signals
                SET signal_key = signal_key || ':arch:' || signal_id
                WHERE signal_key = ? AND status != 'ACTIVE'
                """,
                (candidate.signal_key,),
            )
            init_delivery = "pending_push" if push_action in {"PUSH_NEW", "UPDATE_IN_PLACE"} else "dismissed"
            init_metrics = dict(candidate.metrics)
            init_metrics.setdefault("first_triggered_at_ms", ts)
            init_metrics.setdefault("wave_trigger_count", 1)
            await self.db.execute(
                """
                INSERT INTO semi_signals (
                  signal_id, signal_key, strategy_type, symbol, pair_type, route_json,
                  metrics_json, red_flags_json, score, status, delivery_state, source_version,
                  expires_at_ms, dismiss_reason, retry_after_ms, retry_count,
                  created_at_ms, updated_at_ms, group_key, wave_id, tier, family, h_star,
                  v_star, defects_json, frontier_json, primary_since_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, 1, ?, '', 0, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate.signal_id,
                    candidate.signal_key,
                    candidate.strategy_type,
                    candidate.symbol.upper(),
                    candidate.pair_type,
                    route_str,
                    json.dumps(init_metrics, ensure_ascii=False),
                    flags_str,
                    float(candidate.score),
                    init_delivery,
                    int(candidate.expires_at_ms),
                    ts,
                    ts,
                    group_key,
                    wave_id,
                    queue_tier,
                    family,
                    h_star,
                    round(float(v_star), 4),
                    defects_str,
                    frontier_str,
                    int(primary_since_ts),
                ),
            )
            await self._prune_locked()
            await self.db.commit()
            async with self.db.execute(
                "SELECT * FROM semi_signals WHERE signal_id = ?", (candidate.signal_id,)
            ) as cur:
                row = await cur.fetchone()
            return self._row_to_dict(row) if row is not None else candidate.to_dict()

    async def close_unified_wave_signal(
        self,
        group_key: str,
        *,
        status: str = "INVALIDATED",
        reason: str = "",
        push_action: str = "SILENT",
        now_ms: int | None = None,
    ) -> bool:
        """关闭统一波次记录：仅对曾推过卡且策略要求 SILENT_DISMISS 的记录发 pending_dismiss，其余直接静默归档。"""
        from app.runtime.cache_epochs import triage_signals_write_guard

        with triage_signals_write_guard():
            return await self._close_unified_wave_signal_inner(
                group_key,
                status=status,
                reason=reason,
                push_action=push_action,
                now_ms=now_ms,
            )

    async def _close_unified_wave_signal_inner(
        self,
        group_key: str,
        *,
        status: str = "INVALIDATED",
        reason: str = "",
        push_action: str = "SILENT",
        now_ms: int | None = None,
    ) -> bool:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        next_status = status if status in ("EXPIRED", "INVALIDATED", "DISMISSED") else "INVALIDATED"
        async with self._lock:
            async with self.db.execute(
                "SELECT signal_id, delivery_state, source_version FROM semi_signals WHERE group_key = ? AND status = 'ACTIVE'",
                (group_key,),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                return False
            for r in rows:
                old_del = str(r["delivery_state"])
                next_del = (
                    "pending_dismiss"
                    if (push_action == "SILENT_DISMISS" and old_del == "active_pushed")
                    else "dismissed"
                )
                await self.db.execute(
                    """
                    UPDATE semi_signals
                    SET status=?, delivery_state=?, source_version=?, dismiss_reason=?, updated_at_ms=?
                    WHERE signal_id=?
                    """,
                    (next_status, next_del, int(r["source_version"]) + 1, reason[:200], ts, str(r["signal_id"])),
                )
            await self.db.commit()
            return True

    async def upsert_actionable(
        self,
        candidate: SemiAutoSignalCandidate,
        *,
        now_ms: int | None = None,
        escalation_edge_delta_pct: float = 0.30,
        escalation_cooldown_ms: int = 30_000,
        wave_continuity_window_ms: int = DEFAULT_WAVE_CONTINUITY_WINDOW_SECONDS * 1000,
    ) -> dict[str, Any]:
        from app.runtime.cache_epochs import triage_signals_write_guard

        with triage_signals_write_guard():
            return await self._upsert_actionable_inner(
                candidate,
                now_ms=now_ms,
                escalation_edge_delta_pct=escalation_edge_delta_pct,
                escalation_cooldown_ms=escalation_cooldown_ms,
                wave_continuity_window_ms=wave_continuity_window_ms,
            )

    async def _upsert_actionable_inner(
        self,
        candidate: SemiAutoSignalCandidate,
        *,
        now_ms: int | None = None,
        escalation_edge_delta_pct: float = 0.30,
        escalation_cooldown_ms: int = 30_000,
        wave_continuity_window_ms: int = DEFAULT_WAVE_CONTINUITY_WINDOW_SECONDS * 1000,
    ) -> dict[str, Any]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        wave_window_ms = max(0, int(wave_continuity_window_ms))
        is_fixed_ttl = _is_fixed_ttl_trigger_mode(candidate.metrics)
        cand_trigger_open = _finite_float(candidate.metrics.get("executable_open_pct"))
        if cand_trigger_open is None:
            cand_trigger_open = _finite_float(candidate.metrics.get("open_spread_pct"))
        async with self._lock:
            async with self.db.execute(
                "SELECT * FROM semi_signals WHERE signal_key = ?", (candidate.signal_key,)
            ) as cur:
                existing = await cur.fetchone()
            if existing is not None:
                sig_id = existing["signal_id"]
                is_live_active = (
                    existing["status"] == "ACTIVE"
                    and existing["delivery_state"] in ("active_pushed", "pending_push")
                    and int(existing["expires_at_ms"]) > ts
                )
                old_raw_metrics = json.loads(existing["metrics_json"]) if existing["metrics_json"] else {}
                if not isinstance(old_raw_metrics, dict):
                    old_raw_metrics = {}
                old_created_ms = int(existing["created_at_ms"])
                valid_old_created = _valid_epoch_ms(old_created_ms)
                old_first_ms = _valid_epoch_ms(old_raw_metrics.get("first_triggered_at_ms"))
                if old_first_ms is None or old_first_ms > ts + 5_000:
                    old_first_ms = (
                        valid_old_created
                        if (valid_old_created is not None and valid_old_created <= ts + 5_000)
                        else ts
                    )
                old_wave_count = _valid_positive_int(old_raw_metrics.get("wave_trigger_count")) or 1
                has_delivery_tracking = "_wave_pushed_count" in old_raw_metrics
                if has_delivery_tracking:
                    old_pushed_count = _valid_nonneg_int(old_raw_metrics.get("_wave_pushed_count")) or 0
                    old_first_pushed_ms = _valid_epoch_ms(old_raw_metrics.get("_wave_first_pushed_at_ms"))
                    if old_first_pushed_ms is not None and old_first_pushed_ms > ts + 5_000:
                        old_first_pushed_ms = None
                    old_active_on_pd = bool(old_raw_metrics.get("_active_on_pingdeck")) or (
                        existing["delivery_state"] == "active_pushed"
                    )
                else:
                    # 兼容升级前旧数据行（不含私有送达追踪键）
                    old_active_on_pd = existing["delivery_state"] == "active_pushed"
                    inferred_delivered = (
                        existing["delivery_state"] != "push_failed"
                        and str(existing["dismiss_reason"] or "") != "发送前已过期"
                    )
                    old_pushed_count = old_wave_count if inferred_delivered else 0
                    old_first_pushed_ms = old_first_ms if old_pushed_count > 0 else None
                old_cycle_delivered = bool(old_raw_metrics.get("_cycle_delivered"))
                old_delivered_net = _finite_float(old_raw_metrics.get("_last_delivered_net_edge_pct"))
                old_delivered_trigger_mode = str(old_raw_metrics.get("_last_delivered_trigger_mode") or "")
                old_delivered_open = _finite_float(old_raw_metrics.get("_last_delivered_open_pct"))
                old_delivered_hr = _finite_float(old_raw_metrics.get("_last_delivered_hourly_funding_pct"))
                old_trigger_open = _finite_float(old_raw_metrics.get("_trigger_open_spread_pct"))
                if old_trigger_open is None and is_live_active and is_fixed_ttl:
                    old_trigger_open = _finite_float(old_raw_metrics.get("executable_open_pct"))
                    if old_trigger_open is None:
                        old_trigger_open = _finite_float(old_raw_metrics.get("open_spread_pct"))
                old_delivered_ended_ms = _valid_epoch_ms(old_raw_metrics.get("_last_delivered_ended_at_ms"))
                old_delivered_end_status = str(old_raw_metrics.get("_last_delivered_end_status") or "")
                old_delivered_has_delist = bool(old_raw_metrics.get("_last_delivered_has_delisting"))
                old_delivered_blocked_legs = old_raw_metrics.get("_last_delivered_blocked_legs")
                old_pushed_net = old_raw_metrics.get("_last_pushed_net_edge_pct")
                if old_pushed_net is None:
                    old_pushed_net = _effective_spread_comparison_edge(old_raw_metrics)
                last_escalated_ms = int(
                    old_raw_metrics.get("_last_escalated_at_ms") or old_created_ms
                )
                new_net = _effective_spread_comparison_edge(candidate.metrics)

                old_red_flags = json.loads(existing["red_flags_json"]) if existing["red_flags_json"] else []
                had_delist_flag = any(
                    isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE for f in old_red_flags
                )
                has_delist_flag = any(
                    isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE for f in candidate.red_flags
                )
                newly_delisting = (
                    is_live_active
                    and existing["delivery_state"] == "active_pushed"
                    and has_delist_flag
                    and not had_delist_flag
                )

                if is_fixed_ttl:
                    # 双正共振/周期切换活跃期内严禁 30s 边际波动自动升级弹窗或无限顺延固定 TTL，仅新触发下架红灯紧急升级
                    should_escalate = newly_delisting
                else:
                    should_escalate = newly_delisting or (
                        is_live_active
                        and old_pushed_net is not None
                        and new_net is not None
                        and float(new_net) >= float(old_pushed_net) + escalation_edge_delta_pct
                        and (ts - last_escalated_ms) >= escalation_cooldown_ms
                    )
                old_orphans_raw = old_raw_metrics.get("_pending_orphan_dismisses")
                old_orphans = (
                    [x for x in old_orphans_raw if isinstance(x, dict)][-5:]
                    if isinstance(old_orphans_raw, list)
                    else []
                )
                old_active_on_pd_flag = old_active_on_pd
                if is_live_active and not should_escalate:
                    # 活跃未过期且无显著边际扩张：仅静默刷新指标与备选路线，绝不重置 pending_push、不递增 source_version、不无限顺延 TTL
                    silent_metrics = dict(candidate.metrics)
                    if is_fixed_ttl:
                        locked_open = old_trigger_open if old_trigger_open is not None else cand_trigger_open
                        if locked_open is not None:
                            silent_metrics["_trigger_open_spread_pct"] = locked_open
                            silent_metrics["trigger_open_spread_pct"] = locked_open
                    if old_pushed_net is not None:
                        silent_metrics["_last_pushed_net_edge_pct"] = old_pushed_net
                    silent_metrics["_last_escalated_at_ms"] = last_escalated_ms
                    silent_metrics["first_triggered_at_ms"] = old_first_ms
                    silent_metrics["wave_trigger_count"] = old_wave_count
                    silent_metrics["_wave_pushed_count"] = old_pushed_count
                    silent_metrics["_wave_first_pushed_at_ms"] = old_first_pushed_ms
                    silent_metrics["_active_on_pingdeck"] = old_active_on_pd
                    if old_orphans:
                        silent_metrics["_pending_orphan_dismisses"] = old_orphans
                    silent_metrics["_cycle_delivered"] = old_cycle_delivered
                    if old_delivered_net is not None:
                        silent_metrics["_last_delivered_net_edge_pct"] = old_delivered_net
                    if old_delivered_trigger_mode:
                        silent_metrics["_last_delivered_trigger_mode"] = old_delivered_trigger_mode
                    if old_delivered_open is not None:
                        silent_metrics["_last_delivered_open_pct"] = old_delivered_open
                    if old_delivered_hr is not None:
                        silent_metrics["_last_delivered_hourly_funding_pct"] = old_delivered_hr
                    if old_delivered_ended_ms is not None:
                        silent_metrics["_last_delivered_ended_at_ms"] = old_delivered_ended_ms
                        silent_metrics["_last_delivered_end_status"] = old_delivered_end_status
                        silent_metrics["_last_delivered_has_delisting"] = old_delivered_has_delist
                        if isinstance(old_delivered_blocked_legs, list) and old_delivered_blocked_legs:
                            silent_metrics["_last_delivered_blocked_legs"] = old_delivered_blocked_legs
                    silent_metrics["_wave_last_seen_at_ms"] = ts
                    await self.db.execute(
                        """
                        UPDATE semi_signals
                        SET metrics_json=?, red_flags_json=?, score=?, updated_at_ms=?
                        WHERE signal_key=?
                        """,
                        (
                            json.dumps(silent_metrics, ensure_ascii=False),
                            json.dumps(list(candidate.red_flags), ensure_ascii=False),
                            candidate.score,
                            ts,
                            candidate.signal_key,
                        ),
                    )
                else:
                    pushed_metrics = dict(candidate.metrics)
                    if is_fixed_ttl:
                        locked_open = (
                            (old_trigger_open if old_trigger_open is not None else cand_trigger_open)
                            if is_live_active
                            else cand_trigger_open
                        )
                        if locked_open is not None:
                            pushed_metrics["_trigger_open_spread_pct"] = locked_open
                            pushed_metrics["trigger_open_spread_pct"] = locked_open
                    pushed_metrics["_last_pushed_net_edge_pct"] = new_net
                    pushed_metrics["_last_escalated_at_ms"] = ts
                    if is_live_active:
                        # 同脉冲在线升级：仅依据真实已送达计数递增报数，防止未发出合并更新导致跳号
                        if old_pushed_count > 0:
                            wave_first_ms = old_first_pushed_ms or old_first_ms
                            wave_count = old_pushed_count + 1
                            next_pushed_count = old_pushed_count
                            next_first_pushed_ms = old_first_pushed_ms or wave_first_ms
                        else:
                            wave_first_ms = old_first_ms
                            wave_count = 1
                            next_pushed_count = 0
                            next_first_pushed_ms = None
                    else:
                        # 过期/失效路线重激活：仅当本波曾真实送达且未手动静音、在连续窗口内（含 -5s 时钟微回拨容差）才延续首报
                        stored_last_seen = _valid_epoch_ms(old_raw_metrics.get("_wave_last_seen_at_ms"))
                        if existing["status"] == "EXPIRED" or (
                            existing["status"] == "ACTIVE" and int(existing["expires_at_ms"]) <= ts
                        ):
                            last_active_ms = max(stored_last_seen or 0, int(existing["expires_at_ms"]))
                        else:
                            last_active_ms = max(
                                stored_last_seen or 0,
                                min(int(existing["expires_at_ms"]), int(existing["updated_at_ms"])),
                            )
                        can_continue_wave = (
                            wave_window_ms > 0
                            and existing["status"] != "DISMISSED"
                            and old_pushed_count > 0
                            and -5_000 <= (ts - last_active_ms) <= wave_window_ms
                        )
                        if can_continue_wave:
                            wave_first_ms = old_first_pushed_ms or old_first_ms
                            wave_count = old_pushed_count + 1
                            next_pushed_count = old_pushed_count
                            next_first_pushed_ms = old_first_pushed_ms or wave_first_ms
                        else:
                            wave_first_ms = ts
                            wave_count = 1
                            next_pushed_count = 0
                            next_first_pushed_ms = None
                    pushed_metrics["first_triggered_at_ms"] = wave_first_ms
                    pushed_metrics["wave_trigger_count"] = wave_count
                    pushed_metrics["_wave_pushed_count"] = next_pushed_count
                    pushed_metrics["_wave_first_pushed_at_ms"] = next_first_pushed_ms
                    if is_live_active:
                        next_active_on_pd = old_active_on_pd_flag
                        next_orphans = list(old_orphans)
                    elif can_continue_wave:
                        next_active_on_pd = old_active_on_pd_flag
                        next_orphans = list(old_orphans)
                    else:
                        next_active_on_pd = False
                        next_orphans = list(old_orphans)
                        old_wave_ms = old_first_pushed_ms or old_first_ms
                        if old_active_on_pd_flag and old_wave_ms != wave_first_ms:
                            orphan_metrics: dict[str, Any] = {
                                "first_triggered_at_ms": old_wave_ms,
                                "wave_trigger_count": old_pushed_count or old_wave_count,
                            }
                            if old_raw_metrics.get("trigger_mode"):
                                orphan_metrics["trigger_mode"] = old_raw_metrics.get("trigger_mode")
                            orphan_sig = {
                                "signal_id": sig_id,
                                "signal_key": candidate.signal_key,
                                "strategy_type": str(existing["strategy_type"]),
                                "symbol": str(existing["symbol"]),
                                "pair_type": str(existing["pair_type"]),
                                "route": json.loads(existing["route_json"]) if existing["route_json"] else {},
                                "metrics": orphan_metrics,
                                "red_flags": old_red_flags if isinstance(old_red_flags, list) else [],
                                "source_version": int(existing["source_version"]) + 1,
                                "expires_at_ms": ts,
                                "dismiss_reason": str(existing["dismiss_reason"] or "上一波机会已结束"),
                                "retries": 0,
                                "retry_after_ms": 0,
                            }
                            next_orphans = [
                                x for x in next_orphans
                                if (x.get("metrics") or {}).get("first_triggered_at_ms") != old_wave_ms
                            ][-4:] + [orphan_sig]
                    pushed_metrics["_active_on_pingdeck"] = next_active_on_pd
                    if next_orphans:
                        pushed_metrics["_pending_orphan_dismisses"] = next_orphans
                    # 仅在线升级延续当次激活送达位；非活跃重激活开启新周期，必须等待实际送达成功才置 True
                    pushed_metrics["_cycle_delivered"] = old_cycle_delivered if is_live_active else False
                    if old_delivered_net is not None:
                        pushed_metrics["_last_delivered_net_edge_pct"] = old_delivered_net
                    if old_delivered_trigger_mode:
                        pushed_metrics["_last_delivered_trigger_mode"] = old_delivered_trigger_mode
                    if old_delivered_open is not None:
                        pushed_metrics["_last_delivered_open_pct"] = old_delivered_open
                    if old_delivered_hr is not None:
                        pushed_metrics["_last_delivered_hourly_funding_pct"] = old_delivered_hr
                    # 若旧活跃周期曾真实送达且自然过期未经过 mark_pending_dismiss，在被重激活覆写前先固化其终态
                    if (
                        (not is_live_active)
                        and existing["status"] == "ACTIVE"
                        and int(existing["expires_at_ms"]) <= ts
                        and old_cycle_delivered
                    ):
                        prev_delist = any(
                            isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE for f in old_red_flags
                        )
                        pushed_metrics["_last_delivered_ended_at_ms"] = int(existing["expires_at_ms"])
                        pushed_metrics["_last_delivered_end_status"] = "EXPIRED"
                        pushed_metrics["_last_delivered_has_delisting"] = prev_delist
                        pushed_metrics["_last_delivered_trigger_mode"] = (
                            old_delivered_trigger_mode
                            or _normalize_trigger_mode(str(existing["strategy_type"]), old_raw_metrics.get("trigger_mode"))
                        )
                        if old_delivered_open is None:
                            fb_open = _finite_float(old_raw_metrics.get("executable_open_pct"))
                            if fb_open is None:
                                fb_open = _finite_float(old_raw_metrics.get("open_spread_pct"))
                            if fb_open is not None:
                                pushed_metrics["_last_delivered_open_pct"] = fb_open
                        if old_delivered_hr is None:
                            fb_hr = _finite_float(old_raw_metrics.get("steady_hourly_net_funding_pct"))
                            if fb_hr is None:
                                fb_hr = _finite_float(old_raw_metrics.get("hourly_net_funding_pct"))
                            if fb_hr is not None:
                                pushed_metrics["_last_delivered_hourly_funding_pct"] = fb_hr
                    elif old_delivered_ended_ms is not None:
                        pushed_metrics["_last_delivered_ended_at_ms"] = old_delivered_ended_ms
                        pushed_metrics["_last_delivered_end_status"] = old_delivered_end_status
                        pushed_metrics["_last_delivered_has_delisting"] = old_delivered_has_delist
                        if isinstance(old_delivered_blocked_legs, list) and old_delivered_blocked_legs:
                            pushed_metrics["_last_delivered_blocked_legs"] = old_delivered_blocked_legs
                    pushed_metrics["_wave_last_seen_at_ms"] = ts
                    next_ver = int(existing["source_version"]) + 1
                    # 过期/失效路线重新激活时重置 created_at_ms，避免历史 created_at_ms 造成 TTL 显示失真；同脉冲升级则保留原 created_at_ms
                    next_created_at_ms = old_created_ms if is_live_active else ts
                    next_expires_at_ms = (
                        int(existing["expires_at_ms"])
                        if (is_live_active and is_fixed_ttl)
                        else candidate.expires_at_ms
                    )
                    await self.db.execute(
                        """
                        UPDATE semi_signals
                        SET strategy_type=?, symbol=?, pair_type=?, route_json=?, metrics_json=?,
                            red_flags_json=?, score=?, status='ACTIVE', delivery_state='pending_push',
                            source_version=?, expires_at_ms=?, dismiss_reason='', retry_after_ms=0,
                            retry_count=0, created_at_ms=?, updated_at_ms=?
                        WHERE signal_key=?
                        """,
                        (
                            candidate.strategy_type,
                            candidate.symbol,
                            candidate.pair_type,
                            json.dumps(candidate.route, ensure_ascii=False),
                            json.dumps(pushed_metrics, ensure_ascii=False),
                            json.dumps(list(candidate.red_flags), ensure_ascii=False),
                            candidate.score,
                            next_ver,
                            next_expires_at_ms,
                            next_created_at_ms,
                            ts,
                            candidate.signal_key,
                        ),
                    )
            else:
                sig_id = candidate.signal_id
                init_metrics = dict(candidate.metrics)
                if is_fixed_ttl and cand_trigger_open is not None:
                    init_metrics["_trigger_open_spread_pct"] = cand_trigger_open
                    init_metrics["trigger_open_spread_pct"] = cand_trigger_open
                init_metrics["_last_pushed_net_edge_pct"] = _effective_spread_comparison_edge(
                    candidate.metrics
                )
                init_metrics["_last_escalated_at_ms"] = ts
                init_metrics["first_triggered_at_ms"] = ts
                init_metrics["wave_trigger_count"] = 1
                init_metrics["_wave_pushed_count"] = 0
                init_metrics["_wave_first_pushed_at_ms"] = None
                init_metrics["_active_on_pingdeck"] = False
                init_metrics["_cycle_delivered"] = False
                init_metrics["_wave_last_seen_at_ms"] = ts
                await self.db.execute(
                    """
                    INSERT INTO semi_signals (
                      signal_id, signal_key, strategy_type, symbol, pair_type,
                      route_json, metrics_json, red_flags_json, score,
                      status, delivery_state, source_version, expires_at_ms,
                      dismiss_reason, retry_after_ms, retry_count, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 'pending_push', 1, ?, '', 0, 0, ?, ?)
                    """,
                    (
                        sig_id,
                        candidate.signal_key,
                        candidate.strategy_type,
                        candidate.symbol,
                        candidate.pair_type,
                        json.dumps(candidate.route, ensure_ascii=False),
                        json.dumps(init_metrics, ensure_ascii=False),
                        json.dumps(list(candidate.red_flags), ensure_ascii=False),
                        candidate.score,
                        candidate.expires_at_ms,
                        ts,
                        ts,
                    ),
                )
            await self._prune_locked()
            await self.db.commit()
            async with self.db.execute(
                "SELECT * FROM semi_signals WHERE signal_id = ?", (sig_id,)
            ) as cur:
                row = await cur.fetchone()
            return self._row_to_dict(row)

    async def _prune_locked(self) -> None:
        async with self.db.execute("SELECT COUNT(*) AS cnt FROM semi_signals") as cur:
            cnt_row = await cur.fetchone()
            total = int(cnt_row["cnt"]) if cnt_row else 0
        if total <= self.max_rows:
            return
        overflow = total - self.max_rows
        await self.db.execute(
            """
            DELETE FROM semi_signals
            WHERE signal_id IN (
              SELECT signal_id FROM semi_signals
              WHERE delivery_state NOT IN ('pending_push', 'pending_dismiss')
              ORDER BY updated_at_ms ASC
              LIMIT ?
            )
            """,
            (overflow,),
        )

    async def get(self, signal_id: str) -> dict[str, Any] | None:
        async with self._lock, self.db.execute(
            "SELECT * FROM semi_signals WHERE signal_id = ?", (signal_id,)
        ) as cur:
            row = await cur.fetchone()
        return self._row_to_dict(row) if row else None

    async def list_recent(
        self,
        *,
        active_only: bool = False,
        limit: int = 50,
        now_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("status = 'ACTIVE' AND expires_at_ms > ?")
            params.append(ts)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        async with self._lock, self.db.execute(
            f"SELECT * FROM semi_signals {where} ORDER BY score DESC, updated_at_ms DESC LIMIT ?",
            params,
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def list_active_nonblocking(
        self,
        *,
        limit: int = 100,
        lock_timeout_s: float = 0.2,
        now_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """短等待抢锁只读活跃信号：仅对抢锁设超时，拿锁后完整跑完 SQL 严禁中途取消 aiosqlite 游标。"""
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=max(0.01, float(lock_timeout_s)))
        except TimeoutError:
            return []
        try:
            ts = now_ms if now_ms is not None else int(time.time() * 1000)
            safe_limit = max(1, min(int(limit), 200))
            async with self.db.execute(
                """
                SELECT * FROM semi_signals
                WHERE status = 'ACTIVE' AND expires_at_ms > ?
                ORDER BY score DESC, updated_at_ms DESC
                LIMIT ?
                """,
                (ts, safe_limit),
            ) as cur:
                rows = await cur.fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            self._lock.release()

    async def list_status_active(self, *, limit: int = 500) -> list[dict[str, Any]]:
        """专供巡检器使用：严格按 status='ACTIVE' 查询，绝不被历史高分过期记录挤出 LIMIT。"""
        capped = max(1, min(int(limit), MAX_STORED_SEMI_SIGNALS))
        async with self._lock, self.db.execute(
            """
            SELECT * FROM semi_signals
            WHERE status = 'ACTIVE'
            ORDER BY updated_at_ms ASC
            LIMIT ?
            """,
            (capped,),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def list_latest_delivered_by_group(
        self,
        strategy_type: str,
        symbols: list[str],
        *,
        now_ms: int,
        trigger_mode: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """批量查询指定策略与币种最近一条已实际送达 PingDeck 且已结束的历史记录（按 trigger_mode 隔离追踪），驱动同币重推冷却。"""
        norm_syms = sorted({str(s).upper() for s in symbols if s})
        if not norm_syms:
            return {}
        filter_mode = _normalize_trigger_mode(strategy_type, trigger_mode) if trigger_mode else None
        placeholders = ",".join("?" for _ in norm_syms)
        async with self._lock, self.db.execute(
            f"""
            SELECT symbol, status, delivery_state, dismiss_reason,
                   expires_at_ms, updated_at_ms, metrics_json, red_flags_json
            FROM semi_signals
            WHERE strategy_type = ?
              AND UPPER(symbol) IN ({placeholders})
            """,
            (strategy_type, *norm_syms),
        ) as cur:
            rows = await cur.fetchall()

        latest: dict[str, dict[str, Any]] = {}
        latest_by_mode: dict[str, dict[str, dict[str, Any]]] = {}
        latest_dismissed_ms: dict[str, int] = {}
        for row in rows:
            status = str(row["status"] or "")
            exp_ms = int(row["expires_at_ms"])
            upd_ms = int(row["updated_at_ms"])
            sym_u = str(row["symbol"]).upper()
            raw_metrics = json.loads(row["metrics_json"]) if row["metrics_json"] else {}
            if not isinstance(raw_metrics, dict):
                raw_metrics = {}
            raw_flags = json.loads(row["red_flags_json"]) if row["red_flags_json"] else []
            row_has_delisting = any(
                isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE
                for f in (raw_flags if isinstance(raw_flags, list) else [])
            )

            # 独立追踪同币最近一次手动静音/DISMISSED 时刻（不受是否送达过滤），避免旧路线 INVALIDATED 反向锁死刚解除静音的币
            if status == "DISMISSED":
                dis_ts = _valid_epoch_ms(raw_metrics.get("_last_delivered_ended_at_ms"))
                if dis_ts is None or str(raw_metrics.get("_last_delivered_end_status") or "") != "DISMISSED":
                    dis_ts = min(exp_ms, upd_ms)
                prev_dis = latest_dismissed_ms.get(sym_u)
                if prev_dis is None or dis_ts > prev_dis:
                    latest_dismissed_ms[sym_u] = dis_ts

            # 跳过仍在有效期内的活跃信号（已在 active_by_group 处理）
            if status == "ACTIVE" and exp_ms > now_ms:
                continue

            row_mode = _normalize_trigger_mode(
                strategy_type,
                raw_metrics.get("_last_delivered_trigger_mode") or raw_metrics.get("trigger_mode"),
            )
            if filter_mode is not None and row_mode != filter_mode:
                continue

            has_cycle_tracking = "_cycle_delivered" in raw_metrics
            cand_ended_ms: int | None = None
            cand_status = status
            cand_net: float | None = None
            cand_open: float | None = None
            cand_hr: float | None = None
            cand_delist = row_has_delisting
            cand_blocked_legs: list[list[str]] | None = None

            if has_cycle_tracking:
                cycle_delivered = bool(raw_metrics.get("_cycle_delivered"))
                if status == "ACTIVE" and exp_ms <= now_ms and cycle_delivered:
                    # 当次已送达信号自然过期尚未经 mark_pending_dismiss
                    cand_ended_ms = exp_ms
                    cand_status = "EXPIRED"
                    cand_net = _finite_float(raw_metrics.get("_last_delivered_net_edge_pct"))
                    if cand_net is None:
                        cand_net = _effective_spread_comparison_edge(raw_metrics)
                    cand_open = _finite_float(
                        raw_metrics.get(
                            "_last_delivered_open_pct",
                            raw_metrics.get("executable_open_pct", raw_metrics.get("open_spread_pct")),
                        )
                    )
                    cand_hr = _finite_float(
                        raw_metrics.get(
                            "_last_delivered_hourly_funding_pct",
                            raw_metrics.get("steady_hourly_net_funding_pct", raw_metrics.get("hourly_net_funding_pct")),
                        )
                    )
                    cand_delist = row_has_delisting
                else:
                    # 统一读取固化后的最近真实送达终态，杜绝未送达/push_failed 或 dismiss 重试污染冷却起点与破冷却门槛
                    cand_ended_ms = _valid_epoch_ms(raw_metrics.get("_last_delivered_ended_at_ms"))
                    cand_status = str(raw_metrics.get("_last_delivered_end_status") or status)
                    cand_net = _finite_float(raw_metrics.get("_last_delivered_net_edge_pct"))
                    cand_open = _finite_float(raw_metrics.get("_last_delivered_open_pct"))
                    if cand_open is None:
                        cand_open = _finite_float(
                            raw_metrics.get("executable_open_pct", raw_metrics.get("open_spread_pct"))
                        )
                    cand_hr = _finite_float(raw_metrics.get("_last_delivered_hourly_funding_pct"))
                    if cand_hr is None:
                        cand_hr = _finite_float(
                            raw_metrics.get("steady_hourly_net_funding_pct", raw_metrics.get("hourly_net_funding_pct"))
                        )
                    cand_delist = bool(raw_metrics.get("_last_delivered_has_delisting"))
                    raw_bl = raw_metrics.get("_last_delivered_blocked_legs")
                    if isinstance(raw_bl, list) and raw_bl:
                        cand_blocked_legs = raw_bl
            else:
                # 兼容升级前旧数据行（无 _cycle_delivered 追踪位）
                if "_wave_pushed_count" in raw_metrics:
                    delivered = (_valid_nonneg_int(raw_metrics.get("_wave_pushed_count")) or 0) > 0
                else:
                    delivered = (
                        str(row["delivery_state"] or "") != "push_failed"
                        and str(row["dismiss_reason"] or "") != "发送前已过期"
                    )
                if delivered:
                    cand_ended_ms = (
                        exp_ms
                        if (status == "EXPIRED" or (status == "ACTIVE" and exp_ms <= now_ms))
                        else min(exp_ms, upd_ms)
                    )
                    cand_net = _finite_float(raw_metrics.get("_last_pushed_net_edge_pct"))
                    if cand_net is None:
                        cand_net = _effective_spread_comparison_edge(raw_metrics)
                    cand_open = _finite_float(
                        raw_metrics.get("executable_open_pct", raw_metrics.get("open_spread_pct"))
                    )
                    cand_hr = _finite_float(
                        raw_metrics.get("steady_hourly_net_funding_pct", raw_metrics.get("hourly_net_funding_pct"))
                    )

            if cand_ended_ms is None:
                continue
            entry = {
                "status": cand_status,
                "ended_at_ms": cand_ended_ms,
                "last_pushed_net_edge_pct": cand_net,
                "last_delivered_open_pct": cand_open,
                "last_delivered_hourly_funding_pct": cand_hr,
                "trigger_mode": row_mode,
                "has_delisting": cand_delist,
                "blocked_legs": cand_blocked_legs,
            }
            sym_modes = latest_by_mode.setdefault(sym_u, {})
            prev_mode_entry = sym_modes.get(row_mode)
            if prev_mode_entry is None or cand_ended_ms > int(prev_mode_entry["ended_at_ms"]):
                sym_modes[row_mode] = dict(entry)

            prev = latest.get(sym_u)
            if prev is None or cand_ended_ms > int(prev["ended_at_ms"]):
                latest[sym_u] = dict(entry)

        for sym_u, info in latest.items():
            dis_ts = latest_dismissed_ms.get(sym_u)
            if dis_ts is not None and dis_ts >= int(info["ended_at_ms"]):
                info["status"] = "DISMISSED"
            mode_map = latest_by_mode.get(sym_u, {})
            if dis_ts is not None:
                for m_info in mode_map.values():
                    if dis_ts >= int(m_info["ended_at_ms"]):
                        m_info["status"] = "DISMISSED"
            info["by_trigger_mode"] = mode_map
        return latest

    async def list_pending_deliveries(self, *, now_ms: int, limit: int = 20) -> list[dict[str, Any]]:
        async with self._lock, self.db.execute(
            """
            SELECT * FROM semi_signals
            WHERE delivery_state IN ('pending_push', 'pending_dismiss')
              AND retry_after_ms <= ?
            ORDER BY CASE WHEN delivery_state = 'pending_dismiss' THEN 0 ELSE 1 END, updated_at_ms ASC
            LIMIT ?
            """,
            (now_ms, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def list_pending_orphan_dismisses(self, *, now_ms: int, limit: int = 20) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        async with self._lock, self.db.execute(
            """
            SELECT signal_id, metrics_json FROM semi_signals
            WHERE metrics_json LIKE '%"_pending_orphan_dismisses"%'
            LIMIT ?
            """,
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        for row in rows:
            try:
                raw_metrics = json.loads(row["metrics_json"]) if row["metrics_json"] else {}
            except Exception:  # noqa: BLE001
                continue
            items = raw_metrics.get("_pending_orphan_dismisses") if isinstance(raw_metrics, dict) else None
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if int(item.get("retry_after_ms") or 0) <= now_ms:
                    out.append(item)
                    if len(out) >= limit:
                        return out
        return out

    async def resolve_orphan_dismiss(
        self,
        signal_id: str,
        wave_ms: int | None,
        *,
        ok: bool,
        retryable: bool,
        now_ms: int,
    ) -> None:
        from app.runtime.cache_epochs import triage_signals_write_guard

        with triage_signals_write_guard():
            await self._resolve_orphan_dismiss_inner(
                signal_id, wave_ms, ok=ok, retryable=retryable, now_ms=now_ms,
            )

    async def _resolve_orphan_dismiss_inner(
        self,
        signal_id: str,
        wave_ms: int | None,
        *,
        ok: bool,
        retryable: bool,
        now_ms: int,
    ) -> None:
        async with self._lock:
            async with self.db.execute(
                "SELECT metrics_json FROM semi_signals WHERE signal_id = ?",
                (signal_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return
            try:
                raw_metrics = json.loads(row["metrics_json"]) if row["metrics_json"] else {}
            except Exception:  # noqa: BLE001
                return
            if not isinstance(raw_metrics, dict):
                return
            items = raw_metrics.get("_pending_orphan_dismisses")
            if not isinstance(items, list):
                return
            updated: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_wave = (item.get("metrics") or {}).get("first_triggered_at_ms")
                if item_wave != wave_ms:
                    updated.append(item)
                    continue
                if ok or (not retryable):
                    continue
                retries = int(item.get("retries") or 0) + 1
                if retries >= 6:
                    continue
                backoff_ms = min(60_000, 5_000 * (2 ** min(retries - 1, 4)))
                updated.append({**item, "retries": retries, "retry_after_ms": now_ms + backoff_ms})
            if updated:
                raw_metrics["_pending_orphan_dismisses"] = updated
            else:
                raw_metrics.pop("_pending_orphan_dismisses", None)
            await self.db.execute(
                "UPDATE semi_signals SET metrics_json=?, updated_at_ms=? WHERE signal_id=?",
                (json.dumps(raw_metrics, ensure_ascii=False), now_ms, signal_id),
            )
            await self.db.commit()

    async def mark_pending_dismiss(
        self,
        signal_id: str,
        *,
        status: str = "INVALIDATED",
        reason: str = "",
        now_ms: int | None = None,
        blocked_legs: list[list[str]] | None = None,
    ) -> bool:
        from app.runtime.cache_epochs import triage_signals_write_guard

        with triage_signals_write_guard():
            return await self._mark_pending_dismiss_inner(
                signal_id,
                status=status,
                reason=reason,
                now_ms=now_ms,
                blocked_legs=blocked_legs,
            )

    async def _mark_pending_dismiss_inner(
        self,
        signal_id: str,
        *,
        status: str = "INVALIDATED",
        reason: str = "",
        now_ms: int | None = None,
        blocked_legs: list[list[str]] | None = None,
    ) -> bool:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        next_status = status if status in ("EXPIRED", "INVALIDATED", "DISMISSED") else "INVALIDATED"
        async with self._lock:
            async with self.db.execute(
                "SELECT strategy_type, delivery_state, source_version, metrics_json, red_flags_json FROM semi_signals WHERE signal_id = ?",
                (signal_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return False
            raw_metrics = json.loads(row["metrics_json"]) if row["metrics_json"] else {}
            if not isinstance(raw_metrics, dict):
                raw_metrics = {}
            active_on_pd = (row["delivery_state"] == "active_pushed") or bool(
                raw_metrics.get("_active_on_pingdeck")
            )
            # 仅当卡片从未在 PingDeck 展出过时直接标 dismissed；若旧版仍在展（即便新版升级处于 pending_push），必须发远端 dismiss 防残留
            new_delivery = "pending_dismiss" if active_on_pd else "dismissed"
            next_ver = int(row["source_version"]) + 1
            metrics_updated = False
            # 仅当本激活周期确实已送达时，才固化最近已送达终态（避免未送达/push_failed 覆写冷却起点，且免疫后续 dismiss 重试推高 updated_at_ms）
            cycle_was_delivered = (
                bool(raw_metrics.get("_cycle_delivered"))
                if "_cycle_delivered" in raw_metrics
                else active_on_pd
            )
            if cycle_was_delivered:
                raw_flags = json.loads(row["red_flags_json"]) if row["red_flags_json"] else []
                has_delist = any(
                    isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE
                    for f in (raw_flags if isinstance(raw_flags, list) else [])
                )
                raw_metrics["_last_delivered_ended_at_ms"] = ts
                raw_metrics["_last_delivered_end_status"] = next_status
                raw_metrics["_last_delivered_has_delisting"] = has_delist
                raw_metrics["_last_delivered_trigger_mode"] = (
                    str(raw_metrics.get("_last_delivered_trigger_mode") or "")
                    or _normalize_trigger_mode(str(row["strategy_type"]), raw_metrics.get("trigger_mode"))
                )
                if _finite_float(raw_metrics.get("_last_delivered_open_pct")) is None:
                    fb_open = _finite_float(raw_metrics.get("executable_open_pct"))
                    if fb_open is None:
                        fb_open = _finite_float(raw_metrics.get("open_spread_pct"))
                    if fb_open is not None:
                        raw_metrics["_last_delivered_open_pct"] = fb_open
                if _finite_float(raw_metrics.get("_last_delivered_hourly_funding_pct")) is None:
                    fb_hr = _finite_float(raw_metrics.get("steady_hourly_net_funding_pct"))
                    if fb_hr is None:
                        fb_hr = _finite_float(raw_metrics.get("hourly_net_funding_pct"))
                    if fb_hr is not None:
                        raw_metrics["_last_delivered_hourly_funding_pct"] = fb_hr
                if blocked_legs:
                    raw_metrics["_last_delivered_blocked_legs"] = blocked_legs
                else:
                    raw_metrics.pop("_last_delivered_blocked_legs", None)
                raw_metrics["_cycle_delivered"] = False
                metrics_updated = True
            # 若升级版尚未送达就被撤旧，将展示报数回正为真实已送达次数，避免撤旧卡虚标未发出的报数
            if active_on_pd and row["delivery_state"] != "active_pushed" and "_wave_pushed_count" in raw_metrics:
                delivered_cnt = _valid_positive_int(raw_metrics.get("_wave_pushed_count"))
                if delivered_cnt is not None and raw_metrics.get("wave_trigger_count") != delivered_cnt:
                    raw_metrics["wave_trigger_count"] = delivered_cnt
                    metrics_updated = True
            if metrics_updated:
                await self.db.execute(
                    """
                    UPDATE semi_signals
                    SET status=?, delivery_state=?, source_version=?, dismiss_reason=?,
                        metrics_json=?, retry_after_ms=0, retry_count=0, updated_at_ms=?
                    WHERE signal_id=?
                    """,
                    (
                        next_status,
                        new_delivery,
                        next_ver,
                        reason[:200],
                        json.dumps(raw_metrics, ensure_ascii=False),
                        ts,
                        signal_id,
                    ),
                )
            else:
                await self.db.execute(
                    """
                    UPDATE semi_signals
                    SET status=?, delivery_state=?, source_version=?, dismiss_reason=?,
                        retry_after_ms=0, retry_count=0, updated_at_ms=?
                    WHERE signal_id=?
                    """,
                    (next_status, new_delivery, next_ver, reason[:200], ts, signal_id),
                )
            await self.db.commit()
            return True

    async def refresh_active_metrics(
        self,
        signal_id: str,
        *,
        metrics_patch: dict[str, Any],
        score: float | None = None,
        unset_keys: tuple[str, ...] = (),
        red_flags: list[dict[str, Any]] | None = None,
        now_ms: int | None = None,
    ) -> bool:
        """静默刷新 ACTIVE 信号的实时展示指标、评分与可选告警标：保留全部内部状态字段，不递增 source_version、不改 delivery_state 与 TTL。"""
        from app.runtime.cache_epochs import triage_signals_write_guard

        with triage_signals_write_guard():
            return await self._refresh_active_metrics_inner(
                signal_id,
                metrics_patch=metrics_patch,
                score=score,
                unset_keys=unset_keys,
                red_flags=red_flags,
                now_ms=now_ms,
            )

    async def _refresh_active_metrics_inner(
        self,
        signal_id: str,
        *,
        metrics_patch: dict[str, Any],
        score: float | None = None,
        unset_keys: tuple[str, ...] = (),
        red_flags: list[dict[str, Any]] | None = None,
        now_ms: int | None = None,
    ) -> bool:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        async with self._lock:
            async with self.db.execute(
                "SELECT status, metrics_json, score FROM semi_signals WHERE signal_id = ?",
                (signal_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None or str(row["status"]) != "ACTIVE":
                return False
            raw_metrics = json.loads(row["metrics_json"]) if row["metrics_json"] else {}
            if not isinstance(raw_metrics, dict):
                raw_metrics = {}
            raw_metrics.update(metrics_patch)
            for key in unset_keys:
                raw_metrics.pop(key, None)
            next_score = float(score) if score is not None else float(row["score"])
            if red_flags is not None:
                await self.db.execute(
                    """
                    UPDATE semi_signals
                    SET metrics_json=?, red_flags_json=?, score=?, updated_at_ms=?
                    WHERE signal_id=? AND status='ACTIVE'
                    """,
                    (
                        json.dumps(raw_metrics, ensure_ascii=False),
                        json.dumps(list(red_flags), ensure_ascii=False),
                        next_score,
                        ts,
                        signal_id,
                    ),
                )
            else:
                await self.db.execute(
                    """
                    UPDATE semi_signals
                    SET metrics_json=?, score=?, updated_at_ms=?
                    WHERE signal_id=? AND status='ACTIVE'
                    """,
                    (
                        json.dumps(raw_metrics, ensure_ascii=False),
                        next_score,
                        ts,
                        signal_id,
                    ),
                )
            await self.db.commit()
            return True

    async def mark_dismiss_matching_symbol(
        self,
        symbol: str,
        *,
        buy_exchange: str = "*",
        sell_exchange: str = "*",
        both_directions: bool = True,
        reason: str = "用户一键静音",
        now_ms: int | None = None,
        risk_settings: Any | None = None,
        now: datetime | None = None,
    ) -> int:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        sym_norm = normalize_mute_symbol(symbol)
        buy_pat = buy_exchange.strip().lower() or "*"
        sell_pat = sell_exchange.strip().lower() or "*"
        active = await self.list_status_active(limit=500)
        count = 0
        for sig in active:
            if normalize_mute_symbol(str(sig["symbol"])) != sym_norm:
                continue
            route = sig["route"]
            b = str(route.get("buy_exchange", "")).lower()
            s = str(route.get("sell_exchange", "")).lower()
            b_dex = effective_leg_hl_dex(b, route.get("buy_hl_dex"), route.get("buy_raw_symbol"))
            s_dex = effective_leg_hl_dex(s, route.get("sell_hl_dex"), route.get("sell_raw_symbol"))
            direct = exchange_rule_matches(buy_pat, b, b_dex) and exchange_rule_matches(sell_pat, s, s_dex)
            reverse = (
                both_directions
                and exchange_rule_matches(buy_pat, s, s_dex)
                and exchange_rule_matches(sell_pat, b, b_dex)
            )
            if direct or reverse:
                if _sig_has_surviving_alt_route(
                    sig,
                    buy_pat=buy_pat,
                    sell_pat=sell_pat,
                    both_directions=both_directions,
                    risk_settings=risk_settings,
                    now=now,
                ):
                    continue
                if await self.mark_pending_dismiss(
                    sig["signal_id"], status="DISMISSED", reason=reason, now_ms=ts
                ):
                    count += 1
        return count

    async def mark_dismiss_matching_exchange(
        self,
        exchange: str,
        *,
        reason: str = "交易所已加入黑名单",
        now_ms: int | None = None,
        risk_settings: Any | None = None,
        now: datetime | None = None,
    ) -> int:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        ex = exchange.strip().lower()
        if not ex:
            return 0
        active = await self.list_status_active(limit=500)
        count = 0
        for sig in active:
            route = sig["route"]
            b = str(route.get("buy_exchange", "")).lower()
            s = str(route.get("sell_exchange", "")).lower()
            b_dex = effective_leg_hl_dex(b, route.get("buy_hl_dex"), route.get("buy_raw_symbol"))
            s_dex = effective_leg_hl_dex(s, route.get("sell_hl_dex"), route.get("sell_raw_symbol"))
            if exchange_rule_matches(ex, b, b_dex) or exchange_rule_matches(ex, s, s_dex):
                if _sig_has_surviving_alt_route(
                    sig,
                    buy_pat=ex,
                    sell_pat="*",
                    both_directions=True,
                    risk_settings=risk_settings,
                    now=now,
                ):
                    continue
                if await self.mark_pending_dismiss(
                    sig["signal_id"], status="DISMISSED", reason=reason, now_ms=ts
                ):
                    count += 1
        return count

    async def record_delivery_outcome(
        self,
        signal_id: str,
        *,
        expected_state: str,
        ok: bool,
        retryable: bool,
        now_ms: int,
    ) -> None:
        from app.runtime.cache_epochs import triage_signals_write_guard

        with triage_signals_write_guard():
            await self._record_delivery_outcome_inner(
                signal_id, expected_state=expected_state, ok=ok, retryable=retryable, now_ms=now_ms,
            )

    async def _record_delivery_outcome_inner(
        self,
        signal_id: str,
        *,
        expected_state: str,
        ok: bool,
        retryable: bool,
        now_ms: int,
    ) -> None:
        async with self._lock:
            async with self.db.execute(
                "SELECT strategy_type, delivery_state, retry_count, expires_at_ms, created_at_ms, metrics_json FROM semi_signals WHERE signal_id = ?",
                (signal_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None or row["delivery_state"] != expected_state:
                return
            raw_metrics = json.loads(row["metrics_json"]) if row["metrics_json"] else {}
            if not isinstance(raw_metrics, dict):
                raw_metrics = {}
            if ok:
                new_state = "active_pushed" if expected_state == "pending_push" else "dismissed"
                if expected_state == "pending_push":
                    prev_pushed = _valid_nonneg_int(raw_metrics.get("_wave_pushed_count")) or 0
                    next_pushed = prev_pushed + 1
                    first_pushed = _valid_epoch_ms(raw_metrics.get("_wave_first_pushed_at_ms"))
                    if prev_pushed == 0 or first_pushed is None:
                        first_pushed = (
                            _valid_epoch_ms(raw_metrics.get("first_triggered_at_ms"))
                            or _valid_epoch_ms(row["created_at_ms"])
                            or _valid_epoch_ms(now_ms)
                            or int(now_ms)
                        )
                    raw_metrics["_wave_pushed_count"] = next_pushed
                    raw_metrics["_wave_first_pushed_at_ms"] = first_pushed
                    raw_metrics["_active_on_pingdeck"] = True
                    raw_metrics["_cycle_delivered"] = True
                    raw_metrics["_last_delivered_trigger_mode"] = _normalize_trigger_mode(
                        str(row["strategy_type"]), raw_metrics.get("trigger_mode")
                    )
                    delivered_net = _effective_spread_comparison_edge(raw_metrics)
                    if delivered_net is not None:
                        raw_metrics["_last_delivered_net_edge_pct"] = delivered_net
                    delivered_open = _finite_float(raw_metrics.get("executable_open_pct"))
                    if delivered_open is None:
                        delivered_open = _finite_float(raw_metrics.get("open_spread_pct"))
                    if delivered_open is not None:
                        raw_metrics["_last_delivered_open_pct"] = delivered_open
                    delivered_hr = _finite_float(raw_metrics.get("steady_hourly_net_funding_pct"))
                    if delivered_hr is None:
                        delivered_hr = _finite_float(raw_metrics.get("hourly_net_funding_pct"))
                    if delivered_hr is not None:
                        raw_metrics["_last_delivered_hourly_funding_pct"] = delivered_hr
                    raw_metrics["first_triggered_at_ms"] = first_pushed
                    raw_metrics["wave_trigger_count"] = next_pushed
                else:
                    raw_metrics["_active_on_pingdeck"] = False
                await self.db.execute(
                    "UPDATE semi_signals SET delivery_state=?, metrics_json=?, retry_count=0, retry_after_ms=0, updated_at_ms=? WHERE signal_id=?",
                    (new_state, json.dumps(raw_metrics, ensure_ascii=False), now_ms, signal_id),
                )
            else:
                retries = int(row["retry_count"]) + 1
                exp_ms = int(row["expires_at_ms"])
                # 区分撤旧终止与推送永久失败，避免把 401/404/422 推送故障混记成正常 dismissed
                if (not retryable) or retries >= 6 or (expected_state == "pending_dismiss" and now_ms > exp_ms + 300_000):
                    final_state = "dismissed" if expected_state == "pending_dismiss" else "push_failed"
                    if expected_state == "pending_dismiss":
                        raw_metrics["_active_on_pingdeck"] = False
                        await self.db.execute(
                            "UPDATE semi_signals SET delivery_state=?, metrics_json=?, retry_count=?, updated_at_ms=? WHERE signal_id=?",
                            (final_state, json.dumps(raw_metrics, ensure_ascii=False), retries, now_ms, signal_id),
                        )
                    else:
                        await self.db.execute(
                            "UPDATE semi_signals SET delivery_state=?, retry_count=?, updated_at_ms=? WHERE signal_id=?",
                            (final_state, retries, now_ms, signal_id),
                        )
                else:
                    backoff_ms = min(60_000, 5_000 * (2 ** min(retries - 1, 4)))
                    await self.db.execute(
                        "UPDATE semi_signals SET retry_count=?, retry_after_ms=?, updated_at_ms=? WHERE signal_id=?",
                        (retries, now_ms + backoff_ms, now_ms, signal_id),
                    )
            await self.db.commit()


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if isfinite(num) else None


def _valid_epoch_ms(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, float):
            if not isfinite(value):
                return None
            num = int(value)
        else:
            num = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (_MIN_VALID_EPOCH_MS <= num <= _MAX_VALID_EPOCH_MS):
        return None
    return num


def _valid_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, float):
            if not isfinite(value):
                return None
            num = int(value)
        else:
            num = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if num >= 1 else None


def _valid_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, float):
            if not isfinite(value):
                return None
            num = int(value)
        else:
            num = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if num >= 0 else None


def _build_first_triggered_info(
    sig: dict[str, Any],
    metrics: dict[str, Any],
    *,
    now_ms: int,
) -> dict[str, Any] | None:
    """解析本波首报时间与波段推送次数，生成 PingDeck 卡片字段与浮窗短文案。"""
    first_ms = (
        _valid_epoch_ms(metrics.get("first_triggered_at_ms"))
        or _valid_epoch_ms(sig.get("first_triggered_at_ms"))
        or _valid_epoch_ms(sig.get("created_at_ms"))
    )
    if first_ms is None or first_ms > now_ms + 86_400_000:
        return None
    wave_count = _valid_positive_int(metrics.get("wave_trigger_count")) or 1
    try:
        first_bj = datetime.fromtimestamp(first_ms / 1000.0, tz=UTC).astimezone(BEIJING_TZ)
        now_bj = datetime.fromtimestamp(now_ms / 1000.0, tz=UTC).astimezone(BEIJING_TZ)
    except (OverflowError, OSError, ValueError):
        return None

    clock = first_bj.strftime("%H:%M:%S") if first_bj.date() == now_bj.date() else first_bj.strftime("%m-%d %H:%M:%S")
    elapsed_s = max(0.0, (now_ms - first_ms) / 1000.0)
    dur_txt = _format_countdown_minutes(elapsed_s / 60.0) if elapsed_s >= 60.0 else ""
    suffix_parts: list[str] = []
    if dur_txt:
        suffix_parts.append(f"持续{dur_txt}")
    if wave_count > 1:
        suffix_parts.append(f"第{wave_count}报")
    field_value = f"{clock}（{' · '.join(suffix_parts)}）" if suffix_parts else clock
    body_segment = f"首报 {clock}(第{wave_count}报)" if wave_count > 1 else f"首报 {clock}"
    return {
        "first_triggered_at_ms": first_ms,
        "wave_trigger_count": wave_count,
        "clock": clock,
        "field_value": field_value,
        "body_segment": body_segment,
    }


def _positive_hours(value: Any) -> float | None:
    num = _finite_float(value)
    if num is None or num < 0.05 or num > 720.0:
        return None
    return num


def _parse_utc_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        if isinstance(value, datetime):
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return None


def _advance_future_settlement(
    next_time: datetime | None,
    interval_hours: float | None,
    now: datetime,
) -> datetime | None:
    """将略微过期的结算时间按周期推进至严格晚于 now 的下一次结算点，避免推送延迟显示负倒计时。"""
    if next_time is None:
        return None
    try:
        t = next_time.replace(tzinfo=UTC) if next_time.tzinfo is None else next_time.astimezone(UTC)
        if t <= now and interval_hours is not None and 0.05 <= interval_hours <= 720.0:
            step_s = float(interval_hours) * 3600.0
            missed = int((now - t).total_seconds() // step_s) + 1
            t = t + timedelta(seconds=step_s * missed)
        return t
    except (OverflowError, ValueError, ZeroDivisionError):
        return None


def _count_settlements_in_horizon(
    next_time: datetime | None,
    interval_hours: float | None,
    now: datetime,
    horizon_hours: int = 4,
) -> int:
    if next_time is None or interval_hours is None or not (0.05 <= interval_hours <= 720.0):
        return 0
    t = _advance_future_settlement(next_time, interval_hours, now)
    if t is None or t <= now:
        return 0
    try:
        step = timedelta(seconds=float(interval_hours) * 3600.0)
        end = now + timedelta(hours=horizon_hours)
    except (OverflowError, ValueError):
        return 0
    cnt = 0
    while t <= end and cnt < 120:
        cnt += 1
        try:
            t = t + step
        except OverflowError:
            break
    return cnt


def _compute_immediate_settlement_snapshot(
    *,
    buy_is_spot: bool,
    sell_is_spot: bool,
    buy_rate_pct: float | None,
    sell_rate_pct: float | None,
    buy_next_time: datetime | None,
    sell_next_time: datetime | None,
    buy_interval_hours: float | None,
    sell_interval_hours: float | None,
    now: datetime,
    alignment_tolerance_seconds: float = 60.0,
) -> tuple[datetime | None, float | None, float | None, bool, bool]:
    """计算双腿最近一次结算时间、剩余分钟与近端净现金流（买正费率付息，卖正费率收息）。"""
    b_t = None if buy_is_spot else _advance_future_settlement(buy_next_time, buy_interval_hours, now)
    s_t = None if sell_is_spot else _advance_future_settlement(sell_next_time, sell_interval_hours, now)

    future_times = [t for t in (b_t, s_t) if t is not None]
    if not future_times:
        return None, None, None, False, False

    t_next = min(future_times)
    mins = max(0.0, (t_next - now).total_seconds() / 60.0)
    # 若存在合约腿缺失结算时间，无法确认另一腿是否同步结算，保守不估算近端净现金流
    if (not buy_is_spot and b_t is None) or (not sell_is_spot and s_t is None):
        return t_next, mins, None, False, False

    buy_settles = (
        not buy_is_spot
        and b_t is not None
        and abs((b_t - t_next).total_seconds()) <= alignment_tolerance_seconds
    )
    sell_settles = (
        not sell_is_spot
        and s_t is not None
        and abs((s_t - t_next).total_seconds()) <= alignment_tolerance_seconds
    )
    if (buy_settles and buy_rate_pct is None) or (sell_settles and sell_rate_pct is None):
        return t_next, mins, None, buy_settles, sell_settles

    imm_net = (float(sell_rate_pct) if sell_settles and sell_rate_pct is not None else 0.0) - (
        float(buy_rate_pct) if buy_settles and buy_rate_pct is not None else 0.0
    )
    return t_next, mins, imm_net, buy_settles, sell_settles


def _format_funding_rate_pct(value: float) -> str:
    if abs(value) < 0.0005:
        return "0.00%"
    if abs(value) < 0.01:
        return f"{value:+.3f}%"
    return f"{value:+.2f}%"


def _format_hourly_funding_pct(value: float) -> str:
    if abs(value) < 0.0005:
        return "0.000%/h"
    return f"{value:+.3f}%/h"


def _format_interval_hours(hours: float | None) -> str:
    if hours is None or not isfinite(hours) or hours <= 0:
        return ""
    if abs(hours - round(hours)) < 1e-6:
        return f"{int(round(hours))}h"
    return f"{hours:g}h"


def _format_countdown_minutes(minutes: float | None) -> str:
    if minutes is None or not isfinite(minutes):
        return ""
    if minutes < 1.0:
        return "<1m"
    total_m = int(round(minutes))
    if total_m < 60:
        return f"{total_m}m"
    hrs, rem_m = divmod(total_m, 60)
    return f"{hrs}h{rem_m:02d}m" if rem_m > 0 else f"{hrs}h"


def _format_settlement_clock(dt: datetime | None, minutes: float | None) -> str:
    cd = _format_countdown_minutes(minutes)
    if dt is not None:
        try:
            hhmm = dt.astimezone(BEIJING_TZ).strftime("%H:%M")
        except (OverflowError, ValueError):
            return f"剩{cd}" if cd else ""
        return f"{hhmm} 剩{cd}" if cd else hhmm
    return f"剩{cd}" if cd else ""


def _build_pingdeck_funding_summary(
    sig: dict[str, Any],
    *,
    now: datetime,
) -> dict[str, Any] | None:
    """从 sig['metrics'] 与 sig['route'] 抽取双腿资费与方向净资费，生成 PingDeck 浮窗与卡片字段。"""
    raw_route = sig.get("route")
    raw_metrics = sig.get("metrics")
    if not isinstance(raw_metrics, dict):
        return None
    route = raw_route if isinstance(raw_route, dict) else {}
    metrics = raw_metrics
    strategy = str(sig.get("strategy_type") or "")

    buy_ex = str(route.get("buy_exchange") or "买腿")
    sell_ex = str(route.get("sell_exchange") or "卖腿")
    buy_mt = str(route.get("buy_market_type") or "future").lower()
    sell_mt = str(route.get("sell_market_type") or "future").lower()
    buy_is_spot = buy_mt == "spot"
    sell_is_spot = sell_mt == "spot"
    if buy_is_spot and sell_is_spot:
        return None
    both_future = (not buy_is_spot) and (not sell_is_spot)

    def _pick_float(*keys: str) -> float | None:
        for key in keys:
            val = _finite_float(metrics.get(key))
            if val is not None:
                return val
        return None

    def _pick_hours(*keys: str) -> float | None:
        for key in keys:
            val = _positive_hours(metrics.get(key))
            if val is not None:
                return val
        return None

    def _pick_dt(*keys: str) -> datetime | None:
        for key in keys:
            dt = _parse_utc_datetime(metrics.get(key))
            if dt is not None:
                return dt
        return None

    buy_rate = (
        0.0
        if buy_is_spot
        else _pick_float(
            "buy_funding_rate_pct",
            "long_next_funding_pct",
            "long_current_funding_pct",
            "funding_next_rate_buy_pct",
            "funding_rate_buy_pct",
        )
    )
    sell_rate = (
        0.0
        if sell_is_spot
        else _pick_float(
            "sell_funding_rate_pct",
            "short_next_funding_pct",
            "short_current_funding_pct",
            "funding_next_rate_sell_pct",
            "funding_rate_sell_pct",
        )
    )
    buy_iv = None if buy_is_spot else _pick_hours("buy_funding_interval_hours", "long_funding_interval_hours")
    sell_iv = None if sell_is_spot else _pick_hours("sell_funding_interval_hours", "short_funding_interval_hours")
    buy_reset = bool(metrics.get("buy_funding_reset_suspected"))
    sell_reset = bool(metrics.get("sell_funding_reset_suspected"))

    raw_buy_t = None if buy_is_spot else _pick_dt("buy_next_settlement_time", "long_next_settlement_time", "funding_next_time_buy")
    raw_sell_t = None if sell_is_spot else _pick_dt("sell_next_settlement_time", "short_next_settlement_time", "funding_next_time_sell")
    buy_next_t = None if buy_is_spot else _advance_future_settlement(raw_buy_t, buy_iv, now)
    sell_next_t = None if sell_is_spot else _advance_future_settlement(raw_sell_t, sell_iv, now)
    raw_nearest_t = _pick_dt("next_settlement_time")

    any_leg_advanced = (
        (raw_buy_t is not None and raw_buy_t <= now)
        or (raw_sell_t is not None and raw_sell_t <= now)
    )
    nearest_expired = raw_nearest_t is not None and raw_nearest_t <= now

    buy_mins = (
        max(0.0, (buy_next_t - now).total_seconds() / 60.0)
        if buy_next_t is not None
        else (None if buy_is_spot else _pick_float("buy_minutes_to_settlement"))
    )
    sell_mins = (
        max(0.0, (sell_next_t - now).total_seconds() / 60.0)
        if sell_next_t is not None
        else (None if sell_is_spot else _pick_float("sell_minutes_to_settlement"))
    )

    mismatch_text = str(metrics.get("funding_interval_mismatch") or "").strip() or None
    if (
        mismatch_text is None
        and both_future
        and buy_iv is not None
        and sell_iv is not None
        and abs(buy_iv - sell_iv) > 1e-6
    ):
        mismatch_text = f"{_format_interval_hours(buy_iv)} vs {_format_interval_hours(sell_iv)}"

    same_interval_confirmed = (
        (not both_future)
        or (
            mismatch_text is None
            and buy_iv is not None
            and sell_iv is not None
            and abs(buy_iv - sell_iv) <= 1e-6
        )
    )

    hourly_net = _pick_float("hourly_net_funding_pct", "net_funding_next_hourly_pct", "net_funding_hourly_pct")
    if hourly_net is None:
        buy_hr = 0.0 if buy_is_spot else ((buy_rate / buy_iv) if (buy_rate is not None and buy_iv) else None)
        sell_hr = 0.0 if sell_is_spot else ((sell_rate / sell_iv) if (sell_rate is not None and sell_iv) else None)
        if buy_hr is not None and sell_hr is not None:
            hourly_net = sell_hr - buy_hr

    exp_4h = _pick_float("expected_4h_net_funding_pct")
    if any_leg_advanced or nearest_expired:
        # 推送延迟跨过旧结算点时，优先基于当前 now 重算 [now, now+4h] 净资费；缺参数则废弃旧窗口值
        can_recompute_4h = (
            (buy_is_spot or (buy_rate is not None and buy_iv is not None and buy_next_t is not None))
            and (sell_is_spot or (sell_rate is not None and sell_iv is not None and sell_next_t is not None))
        )
        if can_recompute_4h:
            b_cnt = 0 if buy_is_spot else _count_settlements_in_horizon(buy_next_t, buy_iv, now, 4)
            s_cnt = 0 if sell_is_spot else _count_settlements_in_horizon(sell_next_t, sell_iv, now, 4)
            b_cf = 0.0 if buy_is_spot else (-float(buy_rate or 0.0) * b_cnt)
            s_cf = 0.0 if sell_is_spot else (float(sell_rate or 0.0) * s_cnt)
            exp_4h = b_cf + s_cf
        else:
            exp_4h = None

    stored_imm_net = _pick_float("immediate_settlement_net_cashflow_pct")
    calc_next_t, calc_next_mins, calc_imm_net, buy_settles_next, sell_settles_next = (
        _compute_immediate_settlement_snapshot(
            buy_is_spot=buy_is_spot,
            sell_is_spot=sell_is_spot,
            buy_rate_pct=buy_rate,
            sell_rate_pct=sell_rate,
            buy_next_time=buy_next_t,
            sell_next_time=sell_next_t,
            buy_interval_hours=buy_iv,
            sell_interval_hours=sell_iv,
            now=now,
        )
    )
    if calc_imm_net is not None:
        imm_net: float | None = calc_imm_net
    elif any_leg_advanced or nearest_expired:
        imm_net = None
    else:
        imm_net = stored_imm_net

    nearest_t = calc_next_t
    nearest_mins = calc_next_mins
    if nearest_t is None and raw_nearest_t is not None:
        min_iv = min((x for x in (buy_iv, sell_iv) if x is not None), default=None)
        nearest_t = _advance_future_settlement(raw_nearest_t, min_iv, now)
        if nearest_t is not None:
            nearest_mins = max(0.0, (nearest_t - now).total_seconds() / 60.0)
    if nearest_mins is None:
        leg_mins = [m for m in (buy_mins, sell_mins) if m is not None and m >= 0.0]
        if leg_mins:
            nearest_mins = min(leg_mins)
        elif not any_leg_advanced and not nearest_expired:
            fallback_mins = _pick_float("minutes_to_settlement")
            if fallback_mins is not None and fallback_mins >= 0.0:
                nearest_mins = fallback_mins

    single_diff: float | None = None
    if same_interval_confirmed:
        single_diff = _pick_float("next_funding_edge_pct", "net_funding_next_pct", "net_funding_pct")
        if single_diff is None and buy_rate is not None and sell_rate is not None:
            single_diff = sell_rate - buy_rate
    fallback_edge = _pick_float("funding_edge_pct")

    # 仅在至少一条合约腿存在非空费率时才展示双腿明细，避免旧 FUNDING_CARRY（仅有周期无费率）生造「缺失/4h」
    has_any_future_rate = (
        (not buy_is_spot and buy_rate is not None)
        or (not sell_is_spot and sell_rate is not None)
    )
    missing_future_rate = (
        (not buy_is_spot and buy_rate is None)
        or (not sell_is_spot and sell_rate is None)
    )
    partial_future_rate_missing = has_any_future_rate and missing_future_rate
    # 严禁在存在单腿缺费率或仅有默认 0.0 占位时放行 funding_edge_pct 兜底（防止单腿缺费率被误标资费中性）
    effective_fallback_edge = (
        fallback_edge
        if (
            fallback_edge is not None
            and not has_any_future_rate
            and abs(fallback_edge) >= _FUNDING_NEUTRAL_WINDOW_PCT
        )
        else None
    )
    if partial_future_rate_missing:
        # 单腿缺费率时不信任外部聚合单次差，保留有效近端/已明确窗口（若缺失则进入资费待补）
        single_diff = None
    has_net_metric = any(v is not None for v in (hourly_net, exp_4h, imm_net, single_diff, effective_fallback_edge))
    if not has_any_future_rate and not has_net_metric:
        return None

    # 判定资费方向（严格防假顺风：任何核心窗口显著为负都不得标成顺吃）
    hourly_neg = hourly_net is not None and hourly_net <= -_FUNDING_NEUTRAL_HOURLY_PCT
    exp4h_neg = exp_4h is not None and exp_4h <= -_FUNDING_NEUTRAL_WINDOW_PCT
    imm_neg = imm_net is not None and imm_net <= -_FUNDING_NEUTRAL_WINDOW_PCT
    edge_ref = single_diff if single_diff is not None else effective_fallback_edge
    edge_only_neg = (
        hourly_net is None
        and exp_4h is None
        and imm_net is None
        and edge_ref is not None
        and edge_ref <= -_FUNDING_NEUTRAL_WINDOW_PCT
    )

    hourly_pos = hourly_net is not None and hourly_net >= _FUNDING_NEUTRAL_HOURLY_PCT
    exp4h_pos = exp_4h is not None and exp_4h >= _FUNDING_NEUTRAL_WINDOW_PCT
    imm_pos = imm_net is not None and imm_net >= _FUNDING_NEUTRAL_WINDOW_PCT
    edge_only_pos = (
        hourly_net is None
        and exp_4h is None
        and imm_net is None
        and edge_ref is not None
        and edge_ref >= _FUNDING_NEUTRAL_WINDOW_PCT
    )

    if not has_net_metric:
        status = "UNKNOWN"
        label = "资费待补"
        tone = "muted"
        tag = None
    elif imm_neg and not hourly_neg and not exp4h_neg and (hourly_pos or exp4h_pos):
        status = "NEAR_ADVERSE"
        label = "近端贴费"
        tone = "warning"
        tag = {"text": "近端贴费", "color": "orange"}
    elif hourly_neg or exp4h_neg or imm_neg or edge_only_neg:
        status = "ADVERSE"
        label = "反手贴费"
        severe = (
            (hourly_net is not None and hourly_net <= -_FUNDING_DANGER_HOURLY_PCT)
            or (exp_4h is not None and exp_4h <= -_FUNDING_DANGER_WINDOW_PCT)
            or (imm_net is not None and imm_net <= -_FUNDING_DANGER_WINDOW_PCT)
            or (
                hourly_net is None
                and exp_4h is None
                and imm_net is None
                and edge_ref is not None
                and edge_ref <= -_FUNDING_DANGER_WINDOW_PCT
            )
        )
        tone = "danger" if severe else "warning"
        tag = {"text": "反手贴费", "color": "red" if severe else "orange"}
    elif (not partial_future_rate_missing) and (hourly_pos or exp4h_pos or imm_pos or edge_only_pos):
        status = "FAVORABLE"
        label = "顺吃资费"
        tone = "success"
        tag = {"text": "顺吃资费", "color": "green"}
    elif partial_future_rate_missing:
        status = "UNKNOWN"
        label = "资费待补"
        tone = "muted"
        tag = None
    else:
        status = "NEUTRAL"
        label = "资费中性"
        tone = "muted"
        tag = None

    same_settle_time = (
        both_future
        and buy_next_t is not None
        and sell_next_t is not None
        and abs((buy_next_t - sell_next_t).total_seconds()) <= 60.0
    )

    # 1) 组装「资费方向」field 文案
    dir_parts: list[str] = [f"{label} ({mismatch_text})" if mismatch_text else label]
    if same_interval_confirmed and single_diff is not None:
        dir_parts.append(f"单次 {_format_funding_rate_pct(single_diff)}")
    if hourly_net is not None:
        dir_parts.append(_format_hourly_funding_pct(hourly_net))
    if exp_4h is not None:
        dir_parts.append(f"4h {_format_funding_rate_pct(exp_4h)}")
    if imm_net is not None and (
        mismatch_text is not None
        or single_diff is None
        or abs(imm_net - single_diff) >= 0.005
        or strategy == "FUNDING_CARRY"
    ):
        dir_parts.append(f"近端 {_format_funding_rate_pct(imm_net)}")
    elif hourly_net is None and exp_4h is None and single_diff is None and effective_fallback_edge is not None:
        dir_parts.append(f"资费边际 {_format_funding_rate_pct(effective_fallback_edge)}")
    if nearest_t is not None or nearest_mins is not None:
        clock = _format_settlement_clock(nearest_t, nearest_mins)
        if clock:
            if both_future and not same_settle_time and (buy_settles_next ^ sell_settles_next):
                who = "买腿先结" if buy_settles_next else "卖腿先结"
                dir_parts.append(f"{who} {clock}")
            else:
                dir_parts.append(f"下次 {clock}")

    direction_field: dict[str, Any] = {
        "label": "资费方向",
        "value": " · ".join(dir_parts)[:160],
        "short": False,
        "tone": tone,
    }

    # 2) 组装「双腿资费」field 文案
    def _fmt_leg_field(
        *,
        side: str,
        exchange: str,
        is_spot: bool,
        rate: float | None,
        iv: float | None,
        reset: bool,
        next_t: datetime | None,
        mins: float | None,
        include_time: bool,
    ) -> str:
        prefix = "买" if side == "buy" else "卖"
        if is_spot:
            return f"{prefix} {exchange} 现货(免息)"
        iv_txt = _format_interval_hours(iv)
        rate_part = _format_funding_rate_pct(rate) if rate is not None else "缺失"
        if iv_txt:
            rate_part = f"{rate_part}/{iv_txt}"
        notes: list[str] = []
        if rate is not None and abs(rate) >= 0.001:
            # 买(多)正费率付、负费率收；卖(空)正费率收、负费率付
            is_receive = (rate < 0.0) if side == "buy" else (rate > 0.0)
            notes.append("收" if is_receive else "付")
        if reset:
            notes.append("防抖")
        tag_str = "·".join(notes)
        time_str = _format_settlement_clock(next_t, mins) if include_time else ""
        if tag_str and time_str:
            return f"{prefix} {exchange} {rate_part}({tag_str}, {time_str})"
        if tag_str:
            return f"{prefix} {exchange} {rate_part}({tag_str})"
        if time_str:
            return f"{prefix} {exchange} {rate_part}({time_str})"
        return f"{prefix} {exchange} {rate_part}"

    legs_field: dict[str, Any] | None = None
    if has_any_future_rate:
        buy_leg_txt = _fmt_leg_field(
            side="buy",
            exchange=buy_ex,
            is_spot=buy_is_spot,
            rate=buy_rate,
            iv=buy_iv,
            reset=buy_reset,
            next_t=buy_next_t,
            mins=buy_mins,
            include_time=not same_settle_time,
        )
        sell_leg_txt = _fmt_leg_field(
            side="sell",
            exchange=sell_ex,
            is_spot=sell_is_spot,
            rate=sell_rate,
            iv=sell_iv,
            reset=sell_reset,
            next_t=sell_next_t,
            mins=sell_mins,
            include_time=not same_settle_time,
        )
        leg_parts = [buy_leg_txt, sell_leg_txt]
        if same_settle_time:
            shared_clock = _format_settlement_clock(buy_next_t, buy_mins)
            if shared_clock:
                leg_parts.append(f"同结 {shared_clock}")
        elif buy_next_t is None and sell_next_t is None and nearest_mins is not None:
            cd_txt = _format_countdown_minutes(nearest_mins)
            if cd_txt:
                leg_parts.append(f"距结算 {cd_txt}")
        legs_field = {
            "label": "双腿资费",
            "value": " · ".join(leg_parts)[:180],
            "short": False,
        }

    # 3) 组装浮窗 body 一行精简摘要
    body_head = label
    if status == "NEAR_ADVERSE" and imm_net is not None:
        sub: list[str] = []
        if exp_4h is not None:
            sub.append(f"4h{_format_funding_rate_pct(exp_4h)}")
        if hourly_net is not None:
            sub.append(_format_hourly_funding_pct(hourly_net))
        body_head = f"{label} 近端{_format_funding_rate_pct(imm_net)}" + (f"({' · '.join(sub)})" if sub else "")
    elif mismatch_text is not None:
        if exp_4h is not None and hourly_net is not None:
            body_head = f"{label} {_format_funding_rate_pct(exp_4h)}/4h({_format_hourly_funding_pct(hourly_net)})"
        elif hourly_net is not None:
            body_head = f"{label} {_format_hourly_funding_pct(hourly_net)}"
        elif exp_4h is not None:
            body_head = f"{label} {_format_funding_rate_pct(exp_4h)}/4h"
        elif imm_net is not None:
            body_head = f"{label} 近端{_format_funding_rate_pct(imm_net)}"
    elif strategy == "FUNDING_CARRY" and imm_net is not None:
        body_head = f"{label} 近端{_format_funding_rate_pct(imm_net)}" + (
            f"({_format_hourly_funding_pct(hourly_net)})" if hourly_net is not None else ""
        )
    else:
        primary_single = single_diff if single_diff is not None else imm_net
        if primary_single is not None and hourly_net is not None:
            body_head = f"{label} {_format_funding_rate_pct(primary_single)}({_format_hourly_funding_pct(hourly_net)})"
        elif exp_4h is not None and hourly_net is not None:
            body_head = f"{label} {_format_funding_rate_pct(exp_4h)}/4h({_format_hourly_funding_pct(hourly_net)})"
        elif hourly_net is not None:
            body_head = f"{label} {_format_hourly_funding_pct(hourly_net)}"
        elif primary_single is not None:
            body_head = f"{label} {_format_funding_rate_pct(primary_single)}"
        elif exp_4h is not None:
            body_head = f"{label} {_format_funding_rate_pct(exp_4h)}/4h"
        elif effective_fallback_edge is not None:
            body_head = f"{label} {_format_funding_rate_pct(effective_fallback_edge)}"

    def _fmt_leg_compact(side: str, is_spot: bool, rate: float | None, iv: float | None) -> str:
        prefix = "买" if side == "buy" else "卖"
        if is_spot:
            return f"{prefix}现货"
        iv_txt = _format_interval_hours(iv)
        r_txt = _format_funding_rate_pct(rate) if rate is not None else "-"
        return f"{prefix}{r_txt}/{iv_txt}" if iv_txt else f"{prefix}{r_txt}"

    bracket_parts: list[str] = []
    if has_any_future_rate:
        bracket_parts.append(
            f"{_fmt_leg_compact('buy', buy_is_spot, buy_rate, buy_iv)} "
            f"{_fmt_leg_compact('sell', sell_is_spot, sell_rate, sell_iv)}"
        )
    cd = _format_countdown_minutes(nearest_mins)
    if cd:
        if both_future and not same_settle_time and (buy_settles_next ^ sell_settles_next):
            who_short = "买" if buy_settles_next else "卖"
            bracket_parts.append(f"{who_short}{cd}后结")
        else:
            bracket_parts.append(f"{cd}后结")
    body_segment = f"{body_head} [{' · '.join(bracket_parts)}]" if bracket_parts else body_head

    return {
        "status": status,
        "label": label,
        "tone": tone,
        "tag": tag,
        "body_segment": body_segment,
        "direction_field": direction_field,
        "legs_field": legs_field,
        "buy_rate": buy_rate,
        "sell_rate": sell_rate,
        "buy_iv": buy_iv,
        "sell_iv": sell_iv,
        "buy_next_t": buy_next_t,
        "sell_next_t": sell_next_t,
        "buy_mins": buy_mins,
        "sell_mins": sell_mins,
        "buy_reset": buy_reset,
        "sell_reset": sell_reset,
        "single_diff": single_diff,
        "hourly_net": hourly_net,
        "imm_net": imm_net,
        "same_interval_confirmed": same_interval_confirmed,
        "mismatch_text": mismatch_text,
        "has_any_future_rate": has_any_future_rate,
        "effective_fallback_edge": effective_fallback_edge,
    }


_DISPLAY_EXCHANGE_NAMES: dict[str, str] = {
    "binance": "Binance",
    "okx": "OKX",
    "bybit": "Bybit",
    "bitget": "Bitget",
    "gate": "Gate",
    "hyperliquid": "Hyperliquid",
    "aster": "Aster",
    "lighter": "Lighter",
    "htx": "HTX",
    "mexc": "MEXC",
}


def _display_exchange_name(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return "—"
    return _DISPLAY_EXCHANGE_NAMES.get(text.lower(), text)


def _format_volume_compact_zh(value: float | None) -> str:
    if value is None or not isfinite(value) or value < 0.0:
        return "—"
    if value >= 100_000_000.0:
        return f"{value / 100_000_000.0:.1f}亿"
    if value >= 100_000.0:
        return f"{value / 10_000.0:.0f}万"
    if value >= 10_000.0:
        return f"{value / 10_000.0:.1f}万"
    return f"{value:,.0f}"


def _book_width_from_spreads(open_pct: Any, close_pct: Any) -> float | None:
    op = _finite_float(open_pct)
    cl = _finite_float(close_pct)
    if op is None or cl is None:
        return None
    return round(max(0.0, cl - op), 4)


def _normalize_funding_bounds_pair(
    cap_raw: Any,
    floor_raw: Any,
    *,
    is_spot: bool,
) -> tuple[float | None, float | None]:
    """规范化单腿费率上下限（与 astro_card_projection._funding_bounds 100% 同口径）。"""
    if is_spot:
        return None, None
    cap_val = _finite_float(cap_raw)
    floor_val = _finite_float(floor_raw)
    cap = round(cap_val, 4) if (cap_val is not None and cap_val > 0) else None
    floor = round(floor_val, 4) if (floor_val is not None and floor_val < 0) else None
    if cap is not None and floor is None:
        floor = -cap
    elif floor is not None and cap is None:
        cap = abs(floor)
    return cap, floor


def _populate_funding_bounds_and_diff(
    metrics: dict[str, Any],
    *,
    buy_is_spot: bool,
    sell_is_spot: bool,
    buy_rate: Any,
    sell_rate: Any,
    buy_cap: Any,
    buy_floor: Any,
    sell_cap: Any,
    sell_floor: Any,
) -> None:
    """补透传双腿费率上下限与实时费率差（卖 - 买，现货腿按 0.0 计）。"""
    b_cap, b_floor = _normalize_funding_bounds_pair(buy_cap, buy_floor, is_spot=buy_is_spot)
    s_cap, s_floor = _normalize_funding_bounds_pair(sell_cap, sell_floor, is_spot=sell_is_spot)
    metrics["buy_funding_cap_pct"] = b_cap
    metrics["buy_funding_floor_pct"] = b_floor
    metrics["sell_funding_cap_pct"] = s_cap
    metrics["sell_funding_floor_pct"] = s_floor
    cost_a = 0.0 if buy_is_spot else _finite_float(buy_rate)
    income_b = 0.0 if sell_is_spot else _finite_float(sell_rate)
    metrics["funding_diff_pct"] = (
        round(income_b - cost_a, 5)
        if (cost_a is not None and income_b is not None)
        else None
    )


def _extract_route_leg_premium_pct(
    *,
    is_spot: bool,
    regime_leg: Any = None,
    anchor: VenueAnchorReport | None = None,
    side: str,
    opp_fallback: Any = None,
) -> float | None:
    if is_spot:
        return None
    if regime_leg is not None:
        val = _finite_float(getattr(regime_leg, "premium_pct", None))
        if val is not None:
            return round(val, 4)
    if anchor is not None:
        flag_key = "is_buy_leg" if side == "buy" else "is_sell_leg"
        for entry in anchor.ladder:
            if entry.get(flag_key) and str(entry.get("market_type") or "").lower() != "spot":
                val = _finite_float(entry.get("premium_pct"))
                if val is not None:
                    return round(val, 4)
    fb = _finite_float(opp_fallback)
    return round(fb, 4) if fb is not None else None


def _format_settle_table_cell(
    iv: float | None,
    next_t: datetime | None,
    mins: float | None,
    *,
    is_spot: bool,
) -> str:
    if is_spot:
        return "—"
    iv_txt = _format_interval_hours(iv)
    hhmm = ""
    if next_t is not None:
        try:
            hhmm = next_t.astimezone(BEIJING_TZ).strftime("%H:%M")
        except (OverflowError, ValueError):
            hhmm = ""
    cd = _format_countdown_minutes(mins)
    time_part = f"{hhmm} ({cd})" if (hhmm and cd) else (hhmm or cd)
    parts = [p for p in (iv_txt, time_part) if p]
    return " · ".join(parts) if parts else "—"


def _format_rate_table_cell(
    *,
    side: str,
    is_spot: bool,
    rate: float | None,
    reset: bool,
) -> str:
    if is_spot:
        return "免息"
    if rate is None:
        return "—"
    rate_txt = _format_funding_rate_pct(rate)
    notes: list[str] = []
    if abs(rate) >= 0.0005:
        is_receive = (rate < 0.0) if side == "buy" else (rate > 0.0)
        notes.append("收" if is_receive else "付")
    if reset:
        notes.append("防抖")
    if notes:
        return f"{rate_txt} ({'·'.join(notes)})"
    return rate_txt


def _format_premium_table_cell(value: float | None, *, is_spot: bool) -> str:
    if is_spot:
        return "现货"
    if value is None:
        return "—"
    if abs(value) < 0.005:
        return "0.00%"
    return f"{value:+.2f}%"


def _compact_risk_summary(other_flags: list[dict[str, Any]]) -> str:
    if not other_flags:
        return ""
    notes: list[str] = []
    deep_prem_buy = False
    deep_prem_sell = False
    for flag in other_flags[:3]:
        raw_title = str(flag.get("title") or flag.get("code") or "").strip()
        if not raw_title:
            continue
        cleaned = re.sub(r"[（(]\s*[+\-−]?\d+(?:\.\d+)?%\s*[)）]", "", raw_title).strip()
        cleaned = re.sub(r"深溢价易触发动态风控", "深溢价风控", cleaned)
        if "深溢价" in cleaned:
            if cleaned.startswith("买腿"):
                deep_prem_buy = True
                continue
            if cleaned.startswith("卖腿"):
                deep_prem_sell = True
                continue
        if cleaned and cleaned not in notes:
            notes.append(cleaned)
    if deep_prem_buy and deep_prem_sell:
        notes.insert(0, "双腿深溢价风控")
    elif deep_prem_buy:
        notes.insert(0, "买腿深溢价风控")
    elif deep_prem_sell:
        notes.insert(0, "卖腿深溢价风控")
    return " · ".join(notes)[:140]


def _build_semi_card_v3(
    *,
    route: dict[str, Any],
    metrics: dict[str, Any],
    funding_summary: dict[str, Any] | None,
    first_info: dict[str, Any] | None,
    delist_flag: dict[str, Any] | None,
    other_flags: list[dict[str, Any]],
    is_confluence: bool,
    is_interval_accel: bool,
    is_interval_revert: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    buy_mt = str(route.get("buy_market_type") or "future").lower()
    sell_mt = str(route.get("sell_market_type") or "future").lower()
    buy_is_spot = buy_mt == "spot"
    sell_is_spot = sell_mt == "spot"
    buy_name = _display_exchange_name(route.get("buy_exchange"))
    sell_name = _display_exchange_name(route.get("sell_exchange"))
    buy_ex_cell = f"{buy_name} {'现货' if buy_is_spot else '合约'}" if buy_name != "—" else "买腿"
    sell_ex_cell = f"{sell_name} {'现货' if sell_is_spot else '合约'}" if sell_name != "—" else "卖腿"

    open_pct = _finite_float(metrics.get("executable_open_pct"))
    if open_pct is None:
        open_pct = _finite_float(metrics.get("open_spread_pct"))
    close_pct = _finite_float(metrics.get("executable_close_pct"))
    if close_pct is None:
        close_pct = _finite_float(metrics.get("close_spread_pct"))

    book_width_pct = _finite_float(metrics.get("book_width_500_pct"))
    if book_width_pct is None:
        book_width_pct = _finite_float(metrics.get("book_width_pct"))
    if book_width_pct is None:
        book_width_pct = _book_width_from_spreads(
            metrics.get("open_spread_pct"),
            metrics.get("close_spread_pct"),
        )

    depth_usdt = _finite_float(metrics.get("max_positive_edge_usdt"))
    if depth_usdt is None:
        depth_usdt = _finite_float(metrics.get("min_depth_usdt"))
    if depth_usdt is None:
        depth_usdt = _finite_float(metrics.get("depth_usdt"))
    p50_pct = _finite_float(metrics.get("baseline_p50_pct"))

    buy_vol = _finite_float(metrics.get("buy_volume_24h_usdt"))
    sell_vol = _finite_float(metrics.get("sell_volume_24h_usdt"))
    legacy_vol = _finite_float(metrics.get("volume_24h_usdt"))

    # 1) 顶部 4 格全实盘硬指标 KPI
    open_kpi: dict[str, Any] = {
        "label": "开仓价差",
        "value": f"{open_pct:+.2f}%" if open_pct is not None else "—",
        "delta": f"买 {buy_name} → 卖 {sell_name}",
    }
    if open_pct is not None:
        if open_pct > 0:
            open_kpi["trend"] = "up"
            open_kpi["tone"] = "success"
        elif open_pct < 0:
            open_kpi["trend"] = "down"
            open_kpi["tone"] = "danger"
    else:
        open_kpi["tone"] = "muted"

    close_kpi: dict[str, Any] = {
        "label": "平仓价差",
        "value": f"{close_pct:+.2f}%" if close_pct is not None else "—",
        "delta": f"盘口宽 {book_width_pct:.2f}%" if book_width_pct is not None else "盘口宽 —",
    }
    if close_pct is None:
        close_kpi["tone"] = "muted"

    depth_kpi: dict[str, Any] = {
        "label": "可吃深度",
        "value": f"{depth_usdt:,.0f} U" if depth_usdt is not None else "—",
        "delta": f"24h 中位 {p50_pct:+.2f}%" if p50_pct is not None else "24h 中位 —",
    }
    if depth_usdt is None:
        depth_kpi["tone"] = "muted"

    if buy_vol is not None or sell_vol is not None:
        vol_value = f"{_format_volume_compact_zh(buy_vol)} / {_format_volume_compact_zh(sell_vol)}"
        vol_kpi: dict[str, Any] = {
            "label": "24h 成交额 (买 / 卖)",
            "value": vol_value,
            "unit": "U",
            "delta": f"买 {buy_name} / 卖 {sell_name}",
        }
    elif legacy_vol is not None:
        vol_kpi = {
            "label": "24h 成交额 (买 / 卖)",
            "value": _format_volume_compact_zh(legacy_vol),
            "unit": "U",
            "delta": "最小侧成交额",
        }
    else:
        vol_kpi = {
            "label": "24h 成交额 (买 / 卖)",
            "value": "—",
            "delta": f"买 {buy_name} / 卖 {sell_name}",
            "tone": "muted",
        }

    card_metrics = [open_kpi, close_kpi, depth_kpi, vol_kpi]

    # 2) 中段精简锚点区（下架提醒置顶，其余严格 short: True 对齐）
    fields: list[dict[str, Any]] = []
    if delist_flag:
        delist_val = str(delist_flag.get("detail") or delist_flag.get("title") or "该标的近期存在交易所下架公告")
        fields.append({"label": "⚠️ 下架提醒", "value": delist_val[:160], "short": False, "tone": "danger"})

    if funding_summary is not None:
        fs_status = str(funding_summary["status"])
        fs_suffix = {
            "FAVORABLE": "顺风收息",
            "ADVERSE": "反手贴费",
            "NEAR_ADVERSE": "近端贴费",
            "NEUTRAL": "中性",
            "UNKNOWN": "资费待补",
        }.get(fs_status, "资费待补")
        fs_tone = str(funding_summary.get("tone") or "muted")
        single_diff = funding_summary["single_diff"]
        hourly_net = funding_summary["hourly_net"]
        imm_net = funding_summary["imm_net"]
        fallback_edge = funding_summary["effective_fallback_edge"]
        mismatch_text = funding_summary["mismatch_text"]
        single_nonneg = (
            (not funding_summary["same_interval_confirmed"])
            or single_diff is None
            or single_diff >= 0.0
        )
        hourly_nonneg = hourly_net is None or hourly_net >= 0.0
        prefer_imm_adverse = (
            imm_net is not None
            and (
                fs_status == "NEAR_ADVERSE"
                or (fs_status == "ADVERSE" and imm_net < 0.0 and single_nonneg and hourly_nonneg)
            )
        )
        if fs_status == "UNKNOWN":
            net_val = "资费待补"
        elif prefer_imm_adverse:
            tag_tail = f"{fs_suffix}·{mismatch_text}" if mismatch_text else fs_suffix
            net_val = f"近端{_format_funding_rate_pct(imm_net)}（{tag_tail}）"
        elif funding_summary["same_interval_confirmed"] and single_diff is not None:
            net_val = f"{_format_funding_rate_pct(single_diff)}（{fs_suffix}）"
        elif hourly_net is not None:
            tag_tail = f"{fs_suffix}·{mismatch_text}" if mismatch_text else fs_suffix
            net_val = f"{_format_hourly_funding_pct(hourly_net)}（{tag_tail}）"
        elif imm_net is not None:
            net_val = f"近端{_format_funding_rate_pct(imm_net)}（{fs_suffix}）"
        elif fallback_edge is not None:
            net_val = f"{_format_funding_rate_pct(fallback_edge)}（{fs_suffix}）"
        else:
            net_val = fs_suffix
        fields.append({"label": "单次净资费", "value": net_val, "short": True, "tone": fs_tone})
    elif buy_is_spot and sell_is_spot:
        fields.append({"label": "单次净资费", "value": "免息（双现货）", "short": True, "tone": "muted"})
    else:
        fields.append({"label": "单次净资费", "value": "—", "short": True, "tone": "muted"})

    idx_diff = _finite_float(metrics.get("buy_sell_index_diff_pct"))
    if idx_diff is not None:
        abs_idx = abs(idx_diff)
        if abs_idx >= 0.50:
            idx_val, idx_tone = f"{idx_diff:+.2f}%（偏离警报）", "danger"
        elif abs_idx >= 0.15:
            idx_val, idx_tone = f"{idx_diff:+.2f}%（略有偏差）", "warning"
        else:
            idx_val, idx_tone = f"{idx_diff:+.2f}%（一致）", "success"
    else:
        idx_val, idx_tone = "—", "muted"
    fields.append({"label": "两所指数差", "value": idx_val, "short": True, "tone": idx_tone})

    if first_info is not None:
        fields.append({"label": "首报时间", "value": first_info["field_value"], "short": True})

    # 3) 下方纯 2 行 5 列双腿对照表（复用 PingDeck 原生 MarkdownView）+ 简洁引用风控条（零复读底部正文）
    buy_rate = funding_summary["buy_rate"] if funding_summary is not None else _finite_float(metrics.get("buy_funding_rate_pct"))
    sell_rate = funding_summary["sell_rate"] if funding_summary is not None else _finite_float(metrics.get("sell_funding_rate_pct"))
    buy_iv = funding_summary["buy_iv"] if funding_summary is not None else _positive_hours(metrics.get("buy_funding_interval_hours"))
    sell_iv = funding_summary["sell_iv"] if funding_summary is not None else _positive_hours(metrics.get("sell_funding_interval_hours"))
    buy_next_t = funding_summary["buy_next_t"] if funding_summary is not None else None
    sell_next_t = funding_summary["sell_next_t"] if funding_summary is not None else None
    buy_mins = funding_summary["buy_mins"] if funding_summary is not None else _finite_float(metrics.get("buy_minutes_to_settlement"))
    sell_mins = funding_summary["sell_mins"] if funding_summary is not None else _finite_float(metrics.get("sell_minutes_to_settlement"))
    buy_reset = bool(funding_summary["buy_reset"]) if funding_summary is not None else bool(metrics.get("buy_funding_reset_suspected"))
    sell_reset = bool(funding_summary["sell_reset"]) if funding_summary is not None else bool(metrics.get("sell_funding_reset_suspected"))
    buy_prem = None if buy_is_spot else _finite_float(metrics.get("buy_premium_pct"))
    sell_prem = None if sell_is_spot else _finite_float(metrics.get("sell_premium_pct"))

    md_lines = [
        "| 方向 | 交易所 | 当前资费 | 周期 · 下次结算 | 溢价指数 |",
        "| :--- | :--- | ---: | ---: | ---: |",
        (
            f"| 买 (多) | {buy_ex_cell} "
            f"| {_format_rate_table_cell(side='buy', is_spot=buy_is_spot, rate=buy_rate, reset=buy_reset)} "
            f"| {_format_settle_table_cell(buy_iv, buy_next_t, buy_mins, is_spot=buy_is_spot)} "
            f"| {_format_premium_table_cell(buy_prem, is_spot=buy_is_spot)} |"
        ),
        (
            f"| 卖 (空) | {sell_ex_cell} "
            f"| {_format_rate_table_cell(side='sell', is_spot=sell_is_spot, rate=sell_rate, reset=sell_reset)} "
            f"| {_format_settle_table_cell(sell_iv, sell_next_t, sell_mins, is_spot=sell_is_spot)} "
            f"| {_format_premium_table_cell(sell_prem, is_spot=sell_is_spot)} |"
        ),
    ]

    risk_note = _compact_risk_summary(other_flags)
    quote_parts: list[str] = []
    if is_confluence:
        quote_parts.append("✓ 双腿顺风 · 建议 2x 杠杆（不假设价差归零）")
    elif is_interval_accel:
        ev_label = str(metrics.get("transition_event_label") or "资费周期加速").strip()
        quote_parts.append(f"⚡ {ev_label} · 建议 2x 杠杆，禁倒挂追高")
        peer_warn = str(metrics.get("opposing_leg_transition_note") or "").strip()
        if peer_warn:
            quote_parts.append(peer_warn[:80])
    elif is_interval_revert:
        ev_label = str(metrics.get("transition_event_label") or "资费周期刚恢复").strip()
        quote_parts.append(f"✓ {ev_label} · 按回归锚分批清仓，建议 2x 杠杆")
    if risk_note:
        quote_parts.append(f"⚠ 风控：{risk_note}")
    elif not quote_parts:
        regime_code = str(metrics.get("regime_code") or "")
        regime_label = str(metrics.get("regime_label") or "").strip()
        if regime_code in {"PREMIUM_COLLAPSE_LAG", "PREMIUM_SURGE_LAG", "FUNDING_INTERVAL_CHANGE"} and regime_label:
            quote_parts.append(regime_label[:80])
    if quote_parts:
        md_lines.extend(["", f"> {' · '.join(quote_parts)}"])

    return card_metrics, fields, "\n".join(md_lines)


def _pingdeck_message_key(sig: dict[str, Any], first_info: dict[str, Any] | None) -> str:
    """按波次隔离 PingDeck message_key：P0-b 统一波次锁定恒定 group_key，切路线原地覆盖与撤旧绝不漂移或留孤卡。"""
    metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
    group_key = str(sig.get("group_key") or metrics.get("group_key") or "").strip()
    if group_key:
        return f"semi:{group_key}"
    base_key = str(sig["signal_key"])
    if first_info is not None:
        wave_ms = _valid_epoch_ms(first_info.get("first_triggered_at_ms"))
        if wave_ms is not None:
            return f"{base_key}:w{wave_ms}"
    return base_key


def render_semi_signal_pingdeck_payload(
    sig: dict[str, Any],
    *,
    is_dismiss: bool,
    web_base_url: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """构建 PingDeck v0.5 原生 Hook 载荷（含秒级 expires_at、dismiss 与 Web/App 直达元数据）。"""
    ts = now_ms if now_ms is not None else int(time.time() * 1000)
    now_dt = datetime.fromtimestamp(ts / 1000.0, tz=UTC)
    raw_route = sig.get("route")
    route = raw_route if isinstance(raw_route, dict) else {}
    raw_metrics = sig.get("metrics")
    metrics = raw_metrics if isinstance(raw_metrics, dict) else {}
    sig_id = sig["signal_id"]
    ver = int(sig["source_version"])
    exp_s = int(int(sig["expires_at_ms"]) // 1000)
    strategy = sig["strategy_type"]
    is_confluence = _is_confluence_metrics(metrics)
    is_interval_accel = _is_interval_accel_metrics(metrics)
    is_interval_revert = _is_interval_revert_metrics(metrics)
    norm_trigger_mode = _normalize_trigger_mode(strategy, metrics.get("trigger_mode"))
    if is_interval_accel:
        strategy_zh = "周期加速"
    elif is_interval_revert:
        strategy_zh = "周期恢复"
    elif is_confluence:
        strategy_zh = "双正共振"
    else:
        strategy_zh = {
            "SPREAD_REVERSION": "价差脉冲",
            "FUNDING_CARRY": "资费套利",
            "EVENT_DRIVEN": "事件驱动",
        }.get(strategy, strategy)
    first_info = _build_first_triggered_info(sig, metrics, now_ms=ts)
    pd_message_key = _pingdeck_message_key(sig, first_info)
    raw_flags = sig.get("red_flags") if isinstance(sig.get("red_flags"), (list, tuple)) else []
    delist_flag = next(
        (f for f in raw_flags if isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE),
        None,
    )
    delist_prefix = "⚠️【下架币】" if delist_flag else ""

    if is_dismiss:
        reason = str(sig.get("dismiss_reason") or "价差回落或窗口已关闭")
        title = f"[已撤旧] {delist_prefix}{sig['symbol']} {strategy_zh}"
        dismiss_fields: list[dict[str, Any]] = []
        dismiss_tags: list[dict[str, str]] = []
        if delist_flag:
            delist_val = str(delist_flag.get("detail") or delist_flag.get("title") or "该标的近期存在交易所下架公告")
            dismiss_fields.append({"label": "⚠️ 下架提醒", "value": delist_val[:160], "short": False, "tone": "danger"})
            dismiss_tags.append({"text": "下架币", "color": "red"})
        dismiss_fields.append({"label": "撤旧原因", "value": reason[:140], "short": False})
        dismiss_tags.append({"text": "已撤旧", "color": "gray"})
        dismiss_meta: dict[str, Any] = {
            "signal_id": sig_id,
            "strategy_type": strategy,
            "symbol": sig["symbol"],
            "pair_type": sig["pair_type"],
        }
        if is_confluence or is_interval_accel or is_interval_revert:
            dismiss_meta["trigger_mode"] = norm_trigger_mode
        if first_info is not None:
            body = f"该半自动机会已失效（{reason}），首报 {first_info['clock']}，通知已自动撤旧。"
            dismiss_fields.append({"label": "首报时间", "value": first_info["field_value"], "short": True})
            dismiss_meta["first_triggered_at_ms"] = first_info["first_triggered_at_ms"]
            dismiss_meta["wave_trigger_count"] = first_info["wave_trigger_count"]
        else:
            body = f"该半自动机会已失效（{reason}），通知已自动撤旧。"
        if delist_flag:
            delist_summary = str(delist_flag.get("title") or "存在下架公告")
            body = f"⚠️ {delist_summary}｜{body}"
        payload: dict[str, Any] = {
            "schema_version": "1.1",
            "title": title,
            "body": body,
            "kind": "card",
            "priority": "info",
            "requires_ack": False,
            "reopen": False,
            "dismiss": True,
            "message_key": pd_message_key,
            "source_version": ver,
            "group_key": sig["symbol"],
            "expires_at": exp_s,
            "metadata": dismiss_meta,
            "card": {
                "theme": "gray",
                "tags": dismiss_tags,
                "metrics": [],
                "fields": dismiss_fields,
                "markdown": body,
            },
        }
        return _redact_obj(payload)

    open_pct = _finite_float(metrics.get("executable_open_pct"))
    if open_pct is None:
        open_pct = _finite_float(metrics.get("open_spread_pct"))
    net_pct = _finite_float(metrics.get("conservative_net_edge_pct"))
    if net_pct is None:
        net_pct = _finite_float(metrics.get("net_edge_pct"))
    cap_usdt = _finite_float(metrics.get("max_positive_edge_usdt"))
    alt_routes = metrics.get("alt_routes")
    alt_count = len(alt_routes) if isinstance(alt_routes, list) else 0
    buy_label = f"{route.get('buy_exchange')} {route.get('buy_market_type')}"
    sell_label = f"{route.get('sell_exchange')} {route.get('sell_market_type')}"
    try:
        funding_summary = _build_pingdeck_funding_summary(sig, now=now_dt)
    except Exception as exc:  # noqa: BLE001 - 资费摘要降级绝不阻断 PingDeck 推送主链路
        logger.warning("PingDeck funding summary skipped: signal_id=%s err=%s", sig_id, type(exc).__name__)
        funding_summary = None

    title = f"{delist_prefix}[{strategy_zh}] {sig['symbol']} {buy_label} → {sell_label}"
    body_parts = []
    if delist_flag:
        body_parts.append(f"⚠️ {str(delist_flag.get('title') or '存在下架公告')}")
    eval_track = str(metrics.get("eval_track") or EVAL_TRACK_STANDARD)
    eval_track_reason = str(metrics.get("eval_track_reason") or "standard")
    eval_track_label = _eval_track_label(eval_track)
    is_short_window_scalp = bool(metrics.get("short_window_scalp")) and (not is_confluence) and (not is_interval_accel) and (not is_interval_revert)
    scalp_net_pct = _finite_float(metrics.get("scalp_zero_funding_net_pct")) if is_short_window_scalp else None
    scalp_exp_4h = _finite_float(metrics.get("expected_4h_net_funding_pct")) if is_short_window_scalp else None
    scalp_window_mins = (
        _finite_float(metrics.get("scalp_window_minutes"))
        if _finite_float(metrics.get("scalp_window_minutes")) is not None
        else _finite_float(metrics.get("minutes_to_settlement"))
    ) if is_short_window_scalp else None
    other_flags = [f for f in raw_flags if isinstance(f, dict) and f.get("code") != DELISTING_FLAG_CODE]
    card_metrics, fields, card_markdown = _build_semi_card_v3(
        route=route,
        metrics=metrics,
        funding_summary=funding_summary,
        first_info=first_info,
        delist_flag=delist_flag,
        other_flags=other_flags,
        is_confluence=is_confluence,
        is_interval_accel=is_interval_accel,
        is_interval_revert=is_interval_revert,
    )

    if is_confluence:
        rt_friction = _finite_float(metrics.get("round_trip_friction_pct"))
        steady_hr = _finite_float(metrics.get("steady_hourly_net_funding_pct"))
        if steady_hr is None:
            steady_hr = _finite_float(metrics.get("hourly_net_funding_pct"))
        exp_8h = _finite_float(metrics.get("expected_8h_net_funding_pct"))
        be_hours = _finite_float(metrics.get("breakeven_hours"))
        if open_pct is not None:
            body_parts.append(f"500U可执行基差 {float(open_pct):+.2f}%")
        if rt_friction is not None:
            body_parts.append(f"往返摩擦 {float(rt_friction):.2f}%")
        if steady_hr is not None:
            seg = f"稳态净息 {_format_hourly_funding_pct(steady_hr)}"
            if exp_8h is not None:
                seg += f" (8h {exp_8h:+.2f}%)"
            body_parts.append(seg)
        if be_hours is not None:
            body_parts.append(f"原位回本 {be_hours:.1f}h")
        body_parts.append("不假设归零·2x建议")
        if alt_count > 0:
            body_parts.append(f"+{alt_count}条备选路线")
        if first_info is not None:
            body_parts.append(first_info["body_segment"])
        body = " | ".join(body_parts) or "发现双正共振（正基差+顺风息）半自动机会"
    elif is_interval_accel:
        trigger_event_label = str(metrics.get("transition_event_label") or "资费周期加速")
        dyn_4h = _finite_float(metrics.get("expected_4h_net_funding_pct"))
        body_parts.append(trigger_event_label)
        if open_pct is not None:
            body_parts.append(f"500U基差 {float(open_pct):+.2f}%")
        if dyn_4h is not None:
            body_parts.append(f"4h动态净息 {dyn_4h:+.2f}%")
        if net_pct is not None:
            body_parts.append(f"4h扣摩擦 {float(net_pct):+.2f}%")
        body_parts.append("2x建议·禁追高")
        if alt_count > 0:
            body_parts.append(f"+{alt_count}条备选路线")
        if first_info is not None:
            body_parts.append(first_info["body_segment"])
        body = " | ".join(body_parts) or "发现跨所资费周期加速套利机会"
    elif is_interval_revert:
        trigger_event_label = str(metrics.get("transition_event_label") or "资费周期刚恢复")
        rev_room = _finite_float(metrics.get("reversion_net_room_pct"))
        dyn_8h = _finite_float(metrics.get("expected_8h_net_funding_pct"))
        body_parts.append(trigger_event_label)
        if open_pct is not None:
            body_parts.append(f"500U基差 {float(open_pct):+.2f}%")
        if rev_room is not None:
            body_parts.append(f"回归净空间 {rev_room:+.2f}%")
        if dyn_8h is not None:
            body_parts.append(f"切后8h净息 {dyn_8h:+.2f}%")
        body_parts.append("2x建议·价差回归")
        if alt_count > 0:
            body_parts.append(f"+{alt_count}条备选路线")
        if first_info is not None:
            body_parts.append(first_info["body_segment"])
        body = " | ".join(body_parts) or "发现跨所资费周期恢复回归机会"
    else:
        if open_pct is not None:
            body_parts.append(f"可执行开仓 {float(open_pct):+.2f}%")
        if is_short_window_scalp and scalp_net_pct is not None:
            scalp_seg = f"空窗净空间 {float(scalp_net_pct):+.2f}%"
            if scalp_exp_4h is not None:
                scalp_seg += f" (4h含息 {float(scalp_exp_4h):+.2f}%)"
            body_parts.append(scalp_seg)
        elif net_pct is not None:
            body_parts.append(f"保守净边际 {float(net_pct):+.2f}%")
        if cap_usdt is not None:
            body_parts.append(f"可吃容量 {float(cap_usdt):.0f}U")
        if funding_summary is not None:
            body_parts.append(funding_summary["body_segment"])
        if alt_count > 0:
            body_parts.append(f"+{alt_count}条备选路线")
        if first_info is not None:
            body_parts.append(first_info["body_segment"])
        body = " | ".join(body_parts) or "发现高信噪比半自动套利机会"

    if is_short_window_scalp:
        win_txt = f"剩 {scalp_window_mins:.0f}m · <10m 自动撤旧" if scalp_window_mins is not None else "待结算空窗 · <10m 自动撤旧"
        fields.append({"label": "结算空窗", "value": win_txt, "short": True, "tone": "warning"})
    eval_field: dict[str, Any] = {
        "label": "评估口径",
        "value": f"{eval_track_label}（{eval_track_reason}）"[:120],
        "short": True,
    }
    if eval_track == EVAL_TRACK_TRIAL:
        eval_field["tone"] = "warning"
    fields.append(eval_field)
    if strategy == "SPREAD_REVERSION" and isinstance(alt_routes, list) and alt_routes:
        alt0 = alt_routes[0] if isinstance(alt_routes[0], dict) else {}
        if alt0:
            is_pareto_alt = bool(metrics.get("has_pareto_companion")) or bool(alt0.get("pareto_uncertain"))
            alt_pair = f"{alt0.get('buy_exchange') or '?'}→{alt0.get('sell_exchange') or '?'}"
            alt_open = _finite_float(alt0.get("executable_open_pct"))
            alt_open_txt = f"开 {alt_open:+.2f}%" if alt_open is not None else "开 —"
            if is_pareto_alt:
                alt_style = str(alt0.get("style_tag") or "风格权衡").strip()
                alt_f4 = _finite_float(alt0.get("expected_4h_net_funding_pct"))
                alt_tail_txt = f"4h资费 {alt_f4:+.2f}%" if alt_f4 is not None else "常规"
                alt_cap = str(alt0.get("cap_summary") or "").strip()
                cap_seg = f" · {alt_cap}" if alt_cap else ""
                fields.append({
                    "label": "同币权衡备选",
                    "value": f"[{alt_style}] {alt_pair} · {alt_open_txt} · {alt_tail_txt}{cap_seg}"[:160],
                    "short": False,
                })
            else:
                alt_track_str = "[2·试跑]" if str(alt0.get("eval_track") or "") == EVAL_TRACK_TRIAL else "[1·标准]"
                if alt0.get("short_window_scalp"):
                    alt_win = _finite_float(alt0.get("scalp_window_minutes"))
                    alt_tail_txt = f"空窗 {alt_win:.0f}m" if alt_win is not None else "短空窗"
                else:
                    alt_f4 = _finite_float(alt0.get("expected_4h_net_funding_pct"))
                    alt_tail_txt = f"4h资费 {alt_f4:+.2f}%" if alt_f4 is not None else "常规"
                fields.append({
                    "label": "同币权衡备选",
                    "value": f"{alt_track_str} {alt_pair} · {alt_open_txt} · {alt_tail_txt}"[:160],
                    "short": False,
                })
    actions: list[dict[str, Any]] = []
    triage_url = ""
    if web_base_url.strip():
        triage_url = f"{web_base_url.rstrip('/')}/triage?signal_id={quote(sig_id, safe='')}"
        actions.append({
            "id": "open_triage",
            "type": "open_url",
            "label": "一屏研判",
            "url": triage_url,
            "style": "primary",
        })

    tags: list[dict[str, str]] = []
    if delist_flag:
        tags.append({"text": "下架币", "color": "red"})
    if is_interval_accel:
        tags.extend([
            {"text": "周期加速", "color": "orange"},
            {"text": str(metrics.get("transition_trigger_tag") or "切频加速"), "color": "blue"},
            {"text": sig["pair_type"], "color": "gray"},
        ])
    elif is_interval_revert:
        tags.extend([
            {"text": "周期恢复", "color": "green"},
            {"text": "切频回归", "color": "blue"},
            {"text": sig["pair_type"], "color": "gray"},
        ])
    elif is_confluence:
        tags.extend([
            {"text": "双正共振", "color": "green"},
            {"text": "正基差+顺风息", "color": "green"},
            {"text": sig["pair_type"], "color": "gray"},
        ])
    else:
        tags.extend([
            {"text": strategy_zh, "color": "orange" if strategy == "SPREAD_REVERSION" else "blue"},
            {"text": sig["pair_type"], "color": "gray"},
            {"text": eval_track_label, "color": "orange" if eval_track == EVAL_TRACK_TRIAL else "blue"},
        ])
        if funding_summary is not None and funding_summary["tag"] is not None:
            tags.append(funding_summary["tag"])
    if is_confluence or is_interval_accel or is_interval_revert:
        tags.append({"text": eval_track_label, "color": "orange" if eval_track == EVAL_TRACK_TRIAL else "blue"})
    card_theme = "red" if delist_flag else (
        "orange"
        if is_interval_accel
        else (
            "green"
            if (is_confluence or is_interval_revert)
            else ("orange" if strategy == "SPREAD_REVERSION" else "blue")
        )
    )
    card: dict[str, Any] = {
        "theme": card_theme,
        "tags": tags,
        "metrics": card_metrics,
        "fields": fields,
        "actions": actions,
        "markdown": card_markdown,
    }

    active_metadata: dict[str, Any] = {
        "signal_id": sig_id,
        "strategy_type": strategy,
        "symbol": sig["symbol"],
        "pair_type": sig["pair_type"],
        "route": route,
        "eval_track": eval_track,
        "eval_track_reason": eval_track_reason,
    }
    if is_confluence or is_interval_accel or is_interval_revert:
        active_metadata["trigger_mode"] = norm_trigger_mode
    if first_info is not None:
        active_metadata["first_triggered_at_ms"] = first_info["first_triggered_at_ms"]
        active_metadata["wave_trigger_count"] = first_info["wave_trigger_count"]
    payload_out: dict[str, Any] = {
        "schema_version": "1.1",
        "title": title,
        "body": body,
        "kind": "card",
        "priority": "high",
        "requires_ack": False,
        "reopen": True,
        "message_key": pd_message_key,
        "source_version": ver,
        "group_key": sig["symbol"],
        "expires_at": exp_s,
        "metadata": active_metadata,
        "card": card,
    }
    return _redact_obj(payload_out)


class SemiSignalDispatcher:
    """PingDeck v0.5 专属 semi-opp 通道异步推送与 dismiss 重试器。"""

    def __init__(
        self,
        repo: SemiSignalRepository,
        *,
        base_url: str,
        hook_token: str,
        web_base_url: str = "",
        channel_slug: str = SEMI_OPP_CHANNEL_SLUG,
        client: httpx.AsyncClient | None = None,
        push_enabled: bool = True,
    ) -> None:
        self.repo = repo
        self.base_url = base_url.rstrip("/")
        self.hook_token = hook_token.strip()
        self.web_base_url = web_base_url.strip()
        self.channel_slug = channel_slug
        self._client = client
        self._owns_client = client is None
        self.push_enabled = bool(push_enabled)

    @property
    def configured(self) -> bool:
        return bool(self.push_enabled and self.base_url and self.hook_token)

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client and not self._client.is_closed:
            await self._client.aclose()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0))
        return self._client

    async def _post_hook(self, payload: dict[str, Any]) -> tuple[bool, bool, str]:
        if not self.push_enabled:
            return False, False, "SEMI_AUTO_PUSH_ENABLED=false 本地安全模式禁止外推"
        if not self.configured:
            return False, False, "PingDeck semi-opp 未配置"
        url = f"{self.base_url}/api/v1/hooks/{self.channel_slug}"
        headers = {"x-hook-token": self.hook_token, "Content-Type": "application/json"}
        try:
            resp = await self._http().post(url, json=payload, headers=headers)
        except Exception as exc:  # noqa: BLE001
            return False, True, f"{type(exc).__name__}: {exc}"
        if 200 <= resp.status_code < 300:
            return True, False, f"HTTP {resp.status_code}"
        if resp.status_code == 429 or resp.status_code >= 500:
            return False, True, f"HTTP {resp.status_code}"
        return False, False, f"HTTP {resp.status_code}"

    async def flush_pending(self, *, now_ms: int | None = None, limit: int = 20) -> dict[str, int]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        stats = {"pushed": 0, "dismissed": 0, "failed": 0}
        if not self.configured:
            return stats
        list_orphans = getattr(self.repo, "list_pending_orphan_dismisses", None)
        resolve_orphan = getattr(self.repo, "resolve_orphan_dismiss", None)
        if list_orphans is not None and resolve_orphan is not None:
            orphans = await list_orphans(now_ms=ts, limit=limit)
            for orphan in orphans:
                orphan_wave = (orphan.get("metrics") or {}).get("first_triggered_at_ms")
                payload = render_semi_signal_pingdeck_payload(
                    orphan, is_dismiss=True, web_base_url=self.web_base_url, now_ms=ts
                )
                ok, retryable, detail = await self._post_hook(payload)
                await resolve_orphan(
                    str(orphan.get("signal_id") or ""),
                    orphan_wave,
                    ok=ok,
                    retryable=retryable,
                    now_ms=ts,
                )
                if ok:
                    stats["dismissed"] += 1
                else:
                    logger.warning(
                        "PingDeck semi-opp orphan dismiss failed: signal_id=%s key=%s retryable=%s detail=%s",
                        orphan.get("signal_id"),
                        orphan.get("signal_key"),
                        retryable,
                        _redact_text(detail),
                    )
                    stats["failed"] += 1
        pending = await self.repo.list_pending_deliveries(now_ms=ts, limit=limit)
        for sig in pending:
            state = sig["delivery_state"]
            is_dismiss = state == "pending_dismiss"
            # 待推送信号若在发送前已过期，直接转为 dismissed 避免发送僵尸提醒
            if (not is_dismiss) and int(sig["expires_at_ms"]) <= ts:
                await self.repo.mark_pending_dismiss(
                    sig["signal_id"], status="EXPIRED", reason="发送前已过期", now_ms=ts
                )
                stats["dismissed"] += 1
                continue
            payload = render_semi_signal_pingdeck_payload(
                sig, is_dismiss=is_dismiss, web_base_url=self.web_base_url, now_ms=ts
            )
            ok, retryable, detail = await self._post_hook(payload)
            await self.repo.record_delivery_outcome(
                sig["signal_id"], expected_state=state, ok=ok, retryable=retryable, now_ms=ts
            )
            if ok:
                stats["dismissed" if is_dismiss else "pushed"] += 1
            else:
                logger.warning(
                    "PingDeck semi-opp %s failed: signal_id=%s key=%s retryable=%s detail=%s",
                    "dismiss" if is_dismiss else "push",
                    sig["signal_id"],
                    sig["signal_key"],
                    retryable,
                    _redact_text(detail),
                )
                stats["failed"] += 1
        return stats


@dataclass
class SemiSignalThresholds:
    min_spread_pct: float = 0.60
    min_delta_from_baseline_pct: float = 0.30
    new_listing_min_spread_pct: float = 1.00
    min_volume_24h_usdt: float = 500_000.0
    new_listing_min_volume_24h_usdt: float = 1_000_000.0
    baseline_min_volume_24h_usdt: float = BASELINE_MIN_VOLUME_USDT
    reference_notional_usdt: float = 500.0
    min_net_edge_pct: float = 0.20
    min_actionable_score: float = 18.0
    min_active_retention_score: float = 14.0
    min_positive_edge_capacity_usdt: float = 500.0
    new_listing_min_positive_edge_capacity_usdt: float = 1_000.0
    impulse_max_duration_seconds: float = 180.0
    persistent_depeg_seconds: float = 900.0
    spread_signal_ttl_seconds: int = 180
    funding_min_conservative_pnl_pct: float = 0.15
    max_depth_checks_per_round: int = 5
    max_depth_checks_per_symbol: int = 2
    route_switch_score_margin: float = 5.0
    route_switch_urgent_score_margin: float = 15.0
    route_switch_min_hold_seconds: float = 60.0
    route_switch_absent_confirm_ticks: int = 3
    repush_cooldown_seconds: float = 300.0
    delisting_repush_cooldown_seconds: float = 1_800.0
    repush_breakout_edge_delta_pct: float = 0.50
    delisting_repush_breakout_edge_delta_pct: float = 2.00
    breakout_reset_grace_seconds: float = 60.0
    invalidation_spread_ratio: float = 0.60
    invalidation_confirm_ticks: int = DEFAULT_INVALIDATION_CONFIRM_TICKS
    wave_continuity_window_seconds: int = DEFAULT_WAVE_CONTINUITY_WINDOW_SECONDS
    # 双正共振（BASIS_FUNDING_CONFLUENCE）均衡档冻结门禁参数
    confluence_min_open_spread_pct: float = 0.80
    confluence_cross_stablecoin_extra_open_pct: float = 0.15
    confluence_min_volume_24h_usdt: float = 1_000_000.0
    confluence_max_book_width_500_pct: float = 0.45
    confluence_max_breakeven_hours: float = 16.0
    confluence_max_index_diff_pct: float = 0.40
    confluence_min_premium_gap_pct: float = 0.40
    confluence_min_steady_hourly_net_pct: float = 0.020
    confluence_near_settlement_minutes: float = 45.0
    confluence_min_ex_dividend_open_pct: float = 0.60
    confluence_min_expected_8h_net_pct: float = 0.24
    confluence_min_expected_8h_friction_ratio: float = 0.75
    confluence_min_timeline_trough_pct: float = -0.05
    confluence_min_sell_hourly_rate_pct: float = -0.05
    confluence_max_abs_leg_hourly_rate_pct: float = 0.30
    confluence_max_index_amplitude_60m_pct: float = 12.0
    confluence_persistence_lookback_minutes: int = 30
    confluence_persistence_min_buckets: int = 15
    confluence_persistence_min_ratio: float = 0.80
    confluence_structural_min_samples: int = 64
    confluence_structural_min_coverage: float = 0.70
    confluence_structural_max_rev_samples: int = 8
    confluence_structural_p50_tolerance_pct: float = 0.10
    confluence_structural_max_widen_breakeven_hours: float = 24.0
    confluence_max_depth_checks_per_round: int = 3
    confluence_depth_total_timeout_seconds: float = 2.0
    confluence_signal_ttl_seconds: int = 7_200
    confluence_repush_cooldown_seconds: float = 7_200.0
    confluence_repush_breakout_open_delta_pct: float = 0.50
    confluence_repush_breakout_hourly_delta_pct: float = 0.05
    confluence_dismiss_min_open_pct: float = 0.40
    confluence_dismiss_open_ratio: float = 0.50
    confluence_dismiss_min_steady_hourly_net_pct: float = 0.012
    confluence_dismiss_min_expected_8h_net_pct: float = 0.10
    confluence_dismiss_min_sell_hourly_rate_pct: float = -0.08
    # 跨所资费周期变化（INTERVAL_ACCEL_ARB / INTERVAL_REVERT_ARB）冻结门禁参数
    interval_min_volume_24h_usdt: float = 1_000_000.0
    interval_accel_max_index_diff_pct: float = 0.50
    interval_accel_min_open_spread_pct: float = 0.35
    interval_accel_hard_min_open_spread_pct: float = -0.20
    interval_accel_alt_min_4h_net_after_friction_pct: float = 0.50
    interval_accel_co_escalate_min_4h_net_pct: float = 0.80
    interval_accel_okx_locked_min_floor_pct: float = 0.10
    interval_accel_signal_ttl_seconds: int = 3_600
    interval_accel_repush_cooldown_seconds: float = 3_600.0
    interval_accel_dismiss_min_open_pct: float = -0.20
    interval_accel_dismiss_co_escalate_4h_net_pct: float = 0.10
    interval_accel_dismiss_late_minutes: float = 45.0
    interval_accel_dismiss_late_open_pct: float = 0.30
    interval_accel_dismiss_late_next_cf_pct: float = 0.15
    interval_accel_dismiss_confirm_ticks: int = 2
    interval_revert_min_open_spread_pct: float = 0.80
    interval_revert_cross_stablecoin_extra_open_pct: float = 0.15
    interval_revert_max_book_width_500_pct: float = 0.45
    interval_revert_max_index_diff_pct: float = 0.40
    interval_revert_min_8h_net_cf_when_mismatched_pct: float = 0.10
    interval_revert_min_reversion_net_room_pct: float = 0.40
    interval_revert_signal_ttl_seconds: int = 7_200
    interval_revert_repush_cooldown_seconds: float = 7_200.0
    interval_revert_dismiss_min_open_pct: float = 0.35
    interval_revert_dismiss_open_ratio: float = 0.50
    interval_revert_dismiss_min_8h_net_cf_pct: float = -0.15
    interval_max_depth_checks_per_round: int = 3
    interval_depth_total_timeout_seconds: float = 2.0


def _structural_p50_weight(stats: BaselineStats) -> float:
    """左截断感知连续结构中位权重（双线性乘积恒落 [0, 1]，彻底消除 7->8 桶悬崖与未钳位溢出）。"""
    if stats.new_listing_no_baseline or stats.p50 is None or not isfinite(stats.p50) or stats.p50 <= 0.0:
        return 0.0
    expected_buckets = max(1.0, stats.span_minutes / 15.0 + 1.0)
    coverage = min(1.0, stats.sample_count / expected_buckets)
    w_count = min(1.0, max(0.0, (stats.sample_count - 6.0) / 10.0))  # 6桶(0.0) -> 16桶(1.0)
    w_cov = min(1.0, max(0.0, (coverage - 0.25) / 0.20))            # 25%(0.0) -> 45%(1.0)
    return w_count * w_cov


def _effective_structural_p50(stats: BaselineStats, *, regime_code: str = "") -> float:
    """计算结构回归底线 P50（PREMIUM_COLLAPSE_LAG 溢价骤降窗口豁免归 0，防误杀正开黄金窗）。"""
    if regime_code == "PREMIUM_COLLAPSE_LAG":
        return 0.0
    w = _structural_p50_weight(stats)
    return float(stats.p50) * w if (stats.p50 is not None and isfinite(stats.p50) and w > 0.0) else 0.0


def _score_reversion_edge_pts(net_edge_pct: float, *, max_pts: float) -> float:
    """非线性分段边际分：0~1.5% 占 58% 线性，1.5%~6.0% log1p 平滑递增至满分，彻底打破 1.6%/2.75% 饱和打平。"""
    x = max(0.0, float(net_edge_pct))
    lin_cap = max_pts * 0.58
    if x <= 1.5:
        return lin_cap * (x / 1.5)
    return min(max_pts, lin_cap + (max_pts - lin_cap) * log1p(x - 1.5) / log1p(4.5))


def _compute_structural_risk_penalty(
    *,
    funding_drag_pct: float = 0.0,
    max_abs_prem_pct: float | None = None,
    abs_index_diff_pct: float | None = None,
    cap_asymmetry_excess_4h_pct: float = 0.0,
    symmetric_cap_neutralized: bool = False,
) -> float:
    """连续无悬崖风险扣分（0 ~ 38 分）：4h 逆风资费 + 对称减罚深溢价 + 跨所指数劈叉 + 封顶不对称尾险。"""
    drag_pen = min(18.0, abs(min(0.0, float(funding_drag_pct))) * 8.0)
    raw_prem_pen = (
        max(0.0, min(8.0, (float(max_abs_prem_pct) - 1.5) * 1.6))
        if (max_abs_prem_pct is not None and isfinite(max_abs_prem_pct))
        else 0.0
    )
    prem_pen = raw_prem_pen * 0.35 if symmetric_cap_neutralized else raw_prem_pen
    idx_pen = (
        max(0.0, min(12.0, (float(abs_index_diff_pct) - 0.8) * 1.2))
        if (abs_index_diff_pct is not None and isfinite(abs_index_diff_pct))
        else 0.0
    )
    cap_pen = min(12.0, abs(min(0.0, float(cap_asymmetry_excess_4h_pct))) * 4.0)
    return min(38.0, drag_pen + prem_pen + idx_pen + cap_pen)


def _regime_max_abs_premium_pct(regime: ArbitrageRegimeReport | None) -> float | None:
    if regime is None:
        return None
    vals = [
        abs(float(p))
        for p in (regime.buy_leg.premium_pct, regime.sell_leg.premium_pct)
        if p is not None and isfinite(p)
    ]
    return max(vals) if vals else None


def _funding_headwind_blocked_legs(regime: ArbitrageRegimeReport, route: dict[str, Any]) -> list[list[str]]:
    """提取 4h 资费逆风真实付息主责腿（单腿 4h 贡献 < -0.10%），避免撤旧后 300s 冷却反锁死同币健康路线。"""
    blocked: list[list[str]] = []
    seen: set[tuple[str, str]] = set()
    for leg_st, side, ex_key, mt_key in (
        (regime.buy_leg, "long", "buy_exchange", "buy_market_type"),
        (regime.sell_leg, "short", "sell_exchange", "sell_market_type"),
    ):
        if leg_st.market_type == "spot":
            continue
        ex_name = str(route.get(ex_key) or leg_st.exchange or "").strip().lower()
        mt_name = str(route.get(mt_key) or leg_st.market_type or "future").strip().lower()
        if not ex_name or mt_name == "spot":
            continue
        is_bleeding = False
        # 优先采用 analyze_arb_regime 同源 4h 时间轴单腿真实累计现金流（天然覆盖 OKX 当期锁低后放血与临切 1h 放血）
        if leg_st.projected_4h_cf_pct is not None and isfinite(leg_st.projected_4h_cf_pct):
            is_bleeding = float(leg_st.projected_4h_cf_pct) < -0.10
        else:
            rate = (
                leg_st.effective_funding_rate_pct
                if (leg_st.effective_funding_rate_pct is not None and isfinite(leg_st.effective_funding_rate_pct))
                else (
                    leg_st.raw_funding_rate_pct
                    if (leg_st.raw_funding_rate_pct is not None and isfinite(leg_st.raw_funding_rate_pct))
                    else None
                )
            )
            iv = int(leg_st.interval_hours) if (leg_st.interval_hours and leg_st.interval_hours > 0) else 8
            if rate is not None:
                cf_per_settle = -float(rate) if side == "long" else float(rate)
                est_settles = 4.0 / float(iv)
                rem_m = leg_st.minutes_to_settlement
                if rem_m is not None and isfinite(rem_m) and 0.0 <= rem_m <= 240.0:
                    est_settles = max(est_settles, 1.0 + int((240.0 - rem_m) // (iv * 60.0)))
                if cf_per_settle * est_settles < -0.10:
                    is_bleeding = True
            if not is_bleeding and leg_st.premium_pct is not None and isfinite(leg_st.premium_pct):
                prem_cf = -float(leg_st.premium_pct) if side == "long" else float(leg_st.premium_pct)
                if prem_cf < -1.0:
                    is_bleeding = True
        if is_bleeding and (ex_name, mt_name) not in seen:
            seen.add((ex_name, mt_name))
            blocked.append([ex_name, mt_name])
    # 封顶不对称错配兜底：仅封付息毒腿，严禁连坐收息腿
    if not blocked and regime.cap_mismatch_risk:
        b_prem = _finite_float(regime.buy_leg.premium_pct)
        s_prem = _finite_float(regime.sell_leg.premium_pct)
        dom_p = None
        if b_prem is not None and s_prem is not None:
            dom_p = b_prem if abs(b_prem) >= abs(s_prem) else s_prem
        elif b_prem is not None:
            dom_p = b_prem
        elif s_prem is not None:
            dom_p = s_prem
        if dom_p is not None and dom_p != 0.0:
            pay_leg_st, ex_key, mt_key = (
                (regime.sell_leg, "sell_exchange", "sell_market_type")
                if dom_p < 0.0
                else (regime.buy_leg, "buy_exchange", "buy_market_type")
            )
            ex_name = str(route.get(ex_key) or pay_leg_st.exchange or "").strip().lower()
            mt_name = str(route.get(mt_key) or pay_leg_st.market_type or "future").strip().lower()
            if ex_name and mt_name != "spot":
                blocked.append([ex_name, mt_name])
    return blocked


def _format_cap_summary(regime: ArbitrageRegimeReport | None) -> str:
    """格式化双腿周期与封顶摘要（例：1h±2%/1h±2% 或 1h±2%/1h±5%）。"""
    if regime is None:
        return ""

    def _fmt_leg(leg: LegFundingPremiumState) -> str:
        if leg.market_type == "spot":
            return "现货"
        iv = f"{int(leg.interval_hours)}h" if (leg.interval_hours and leg.interval_hours > 0) else "?h"
        cap_v = _finite_float(leg.cap_pct)
        flr_v = _finite_float(leg.floor_pct)
        bound = None
        if cap_v is not None and cap_v > 0:
            bound = cap_v
        elif flr_v is not None and flr_v < 0:
            bound = abs(flr_v)
        if bound is None:
            return iv
        b_txt = f"{bound:.0f}%" if abs(bound - round(bound)) < 1e-6 else f"{bound:.2f}".rstrip("0").rstrip(".") + "%"
        return f"{iv}±{b_txt}"

    return f"{_fmt_leg(regime.buy_leg)}/{_fmt_leg(regime.sell_leg)}"


def _select_pareto_companion(
    primary: SemiAutoSignalCandidate,
    rest: list[SemiAutoSignalCandidate],
) -> tuple[SemiAutoSignalCandidate, str, str] | None:
    """对称非支配帕累托伴侣择优（仅 SPREAD_REVERSION）：高价差 vs 稳健低息风格难分高下时返回至多 1 条。"""
    if primary.strategy_type != "SPREAD_REVERSION" or primary.score < 28.0:
        return None
    if any(isinstance(f, dict) and f.get("severity") == "hard" for f in primary.red_flags):
        return None
    if bool(primary.metrics.get("cap_mismatch_risk")):
        return None
    p_open = _finite_float(primary.metrics.get("executable_open_pct"))
    if p_open is None:
        p_open = _finite_float(primary.metrics.get("open_spread_pct"))
    if p_open is None:
        return None
    p_risk = _finite_float(primary.metrics.get("risk_penalty")) or 0.0
    p_drag = min(0.0, _finite_float(primary.metrics.get("expected_4h_net_funding_pct")) or 0.0)

    for cand in rest:
        if cand.score < 25.0:
            continue
        score_diff = primary.score - cand.score
        if score_diff < 0.0 or score_diff > 10.0:
            continue
        if any(isinstance(f, dict) and f.get("severity") == "hard" for f in cand.red_flags):
            continue
        if bool(cand.metrics.get("cap_mismatch_risk")):
            continue
        c_open = _finite_float(cand.metrics.get("executable_open_pct"))
        if c_open is None:
            c_open = _finite_float(cand.metrics.get("open_spread_pct"))
        if c_open is None:
            continue
        d_open = p_open - c_open
        if abs(d_open) < 0.50:
            continue
        c_risk = _finite_float(cand.metrics.get("risk_penalty")) or 0.0
        c_drag = min(0.0, _finite_float(cand.metrics.get("expected_4h_net_funding_pct")) or 0.0)
        if d_open > 0.0:
            # 主推价差更高，伴侣需明显更稳健低息
            cand_safer = (c_risk <= p_risk - 5.0) or (c_drag >= p_drag + 0.30)
            cand_not_worse = (c_risk <= p_risk + 0.5) and (c_drag >= p_drag - 0.05)
            if cand_safer and cand_not_worse:
                return cand, "高价差", "稳健低息"
        else:
            # 伴侣价差更高，主推需明显更稳健低息
            primary_safer = (p_risk <= c_risk - 5.0) or (p_drag >= c_drag + 0.30)
            primary_not_worse = (p_risk <= c_risk + 0.5) and (p_drag >= c_drag - 0.05)
            if primary_safer and primary_not_worse:
                return cand, "稳健低息", "高价差"
    return None


def _alt_route_summary(
    cand: SemiAutoSignalCandidate,
    *,
    pareto_uncertain: bool = False,
    style_tag: str | None = None,
) -> dict[str, Any]:
    """生成同币被折叠备选路线摘要（完整保留 raw_symbol 与 hl_dex，供双端一键切换研判）。"""
    r = cand.route
    m = cand.metrics
    out: dict[str, Any] = {
        "signal_key": cand.signal_key,
        "symbol": cand.symbol,
        "pair_type": cand.pair_type,
        "strategy_type": cand.strategy_type,
        "trigger_mode": _normalize_trigger_mode(cand.strategy_type, m.get("trigger_mode")) or None,
        "buy_exchange": r.get("buy_exchange"),
        "buy_market_type": r.get("buy_market_type"),
        "buy_raw_symbol": r.get("buy_raw_symbol"),
        "buy_hl_dex": r.get("buy_hl_dex"),
        "sell_exchange": r.get("sell_exchange"),
        "sell_market_type": r.get("sell_market_type"),
        "sell_raw_symbol": r.get("sell_raw_symbol"),
        "sell_hl_dex": r.get("sell_hl_dex"),
        "executable_open_pct": m.get("executable_open_pct", m.get("open_spread_pct")),
        "net_edge_pct": m.get("conservative_net_edge_pct", m.get("net_edge_pct")),
        "expected_4h_net_funding_pct": m.get("expected_4h_net_funding_pct"),
        "reversion_net_edge_pct": m.get("reversion_net_edge_pct"),
        "max_positive_edge_usdt": m.get("max_positive_edge_usdt"),
        "score": round(cand.score, 2),
        "eval_track": m.get("eval_track") or EVAL_TRACK_STANDARD,
        "eval_track_reason": m.get("eval_track_reason") or "standard",
        "short_window_scalp": bool(m.get("short_window_scalp")),
        "scalp_window_minutes": (
            m.get("scalp_window_minutes")
            if m.get("scalp_window_minutes") is not None
            else m.get("minutes_to_settlement")
        ),
        "scalp_zero_funding_net_pct": m.get("scalp_zero_funding_net_pct"),
    }
    if pareto_uncertain:
        out["pareto_uncertain"] = True
        if style_tag:
            out["style_tag"] = style_tag
        cap_sum = str(m.get("cap_summary") or "").strip()
        if cap_sum:
            out["cap_summary"] = cap_sum
    return out


def _with_alt_routes(
    cand: SemiAutoSignalCandidate,
    alts: list[SemiAutoSignalCandidate],
    *,
    max_alts: int = 1,
    pareto_primary_tag: str | None = None,
    pareto_alt_tag: str | None = None,
) -> SemiAutoSignalCandidate:
    if not alts:
        return cand
    merged_metrics = dict(cand.metrics)
    is_pareto = bool(pareto_primary_tag or pareto_alt_tag)
    if is_pareto:
        merged_metrics["has_pareto_companion"] = True
        if pareto_primary_tag:
            merged_metrics["pareto_style_tag"] = pareto_primary_tag
        merged_metrics["alt_routes"] = [
            _alt_route_summary(alts[0], pareto_uncertain=True, style_tag=pareto_alt_tag)
        ]
    else:
        merged_metrics["alt_routes"] = [_alt_route_summary(a) for a in alts[:max_alts]]
    return SemiAutoSignalCandidate(
        signal_id=cand.signal_id,
        signal_key=cand.signal_key,
        strategy_type=cand.strategy_type,
        tier=cand.tier,
        symbol=cand.symbol,
        pair_type=cand.pair_type,
        route=cand.route,
        metrics=merged_metrics,
        red_flags=cand.red_flags,
        score=cand.score,
        expires_at_ms=cand.expires_at_ms,
        created_at_ms=cand.created_at_ms,
    )


def _score_spread_post_depth(
    *,
    conservative_net_edge_pct: float,
    max_positive_edge_usdt: float,
    volume_24h_usdt: float,
    is_fresh_impulse: bool,
    delta_from_p50_pct: float | None,
    reversion_net_edge_pct: float | None = None,
    funding_drag_pct: float = 0.0,
    max_abs_prem_pct: float | None = None,
    abs_index_diff_pct: float | None = None,
    cap_asymmetry_excess_4h_pct: float = 0.0,
    symmetric_cap_neutralized: bool = False,
    is_short_window_scalp: bool = False,
) -> float:
    """基于实测 depth20 可回归净边际、正边际容量、流动性与连续结构风险扣分重算最终排序分（0–100）。"""
    eff_edge = reversion_net_edge_pct if (reversion_net_edge_pct is not None and isfinite(reversion_net_edge_pct)) else conservative_net_edge_pct
    edge_score = _score_reversion_edge_pts(eff_edge, max_pts=53.0)
    if max_positive_edge_usdt >= 500.0:
        # 500U→4.0, 1500U→9.25, 5000U+→15.0（防浅盘反超深盘，同时不让大深度压死低息健康路线）
        cap_score = max(4.0, min(15.0, 4.0 + 11.0 * log10(max_positive_edge_usdt / 500.0)))
    elif max_positive_edge_usdt > 0:
        cap_score = max(0.0, 4.0 * (max_positive_edge_usdt / 500.0))
    else:
        cap_score = 0.0
    if volume_24h_usdt >= 500_000.0:
        vol_score = max(2.4, min(12.0, 2.4 + 7.38 * log10(volume_24h_usdt / 500_000.0)))
    else:
        vol_score = max(0.0, 2.4 * (max(0.0, volume_24h_usdt) / 500_000.0))
    impulse_score = 15.0 if is_fresh_impulse else 4.0
    breakout_score = 5.0 if (delta_from_p50_pct is not None and delta_from_p50_pct >= 0.5) else (
        2.5 if (delta_from_p50_pct is not None and delta_from_p50_pct >= 0.3) else 0.0
    )
    if is_short_window_scalp:
        drag_pen = min(18.0, abs(min(0.0, float(funding_drag_pct))) * 8.0)
        raw_prem_pen = (
            max(0.0, min(8.0, (float(max_abs_prem_pct) - 1.5) * 1.6))
            if (max_abs_prem_pct is not None and isfinite(max_abs_prem_pct))
            else 0.0
        )
        prem_pen = raw_prem_pen * 0.35 if symmetric_cap_neutralized else raw_prem_pen
        idx_pen = (
            max(0.0, min(12.0, (float(abs_index_diff_pct) - 0.8) * 1.2))
            if (abs_index_diff_pct is not None and isfinite(abs_index_diff_pct))
            else 0.0
        )
        cap_pen = min(12.0, abs(min(0.0, float(cap_asymmetry_excess_4h_pct))) * 4.0)
        risk_penalty = min(38.0, 12.0 + 0.5 * drag_pen + prem_pen + idx_pen + cap_pen)
    else:
        risk_penalty = _compute_structural_risk_penalty(
            funding_drag_pct=funding_drag_pct,
            max_abs_prem_pct=max_abs_prem_pct,
            abs_index_diff_pct=abs_index_diff_pct,
            cap_asymmetry_excess_4h_pct=cap_asymmetry_excess_4h_pct,
            symmetric_cap_neutralized=symmetric_cap_neutralized,
        )
    total = edge_score + cap_score + vol_score + impulse_score + breakout_score - risk_penalty
    return round(min(100.0, max(0.0, total)), 2)


_OPEN_GATE_FLAG_CODES: frozenset[str] = frozenset(
    {
        CODE_PUBLIC_RESTRICTED,
        CODE_DIRECTIONAL_REDUCE_ONLY,
        CODE_FORCE_REDUCE_ONLY,
        CODE_DELISTING_OPEN_CUTOFF,
        CODE_DELISTING_UPCOMING,
        CODE_OI_CAP_BLOCKED,
        CODE_OI_CAP_TIGHT,
        CODE_PRICE_LIMIT_BLOCKED,
        CODE_PRICE_LIMIT_TIGHT,
        CODE_VOLATILE_DYNAMIC_RISK,
    }
)


def _insert_open_gate_flags(flags: list[dict[str, Any]], new_flags: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """去除旧门禁标后，紧跟下架提醒之后、常规资费/新币提醒之前插入，确保 PingDeck other_flags[:3] 优先露出。"""
    cleaned = [
        f for f in flags if not (isinstance(f, dict) and str(f.get("code") or "") in _OPEN_GATE_FLAG_CODES)
    ]
    if not new_flags:
        return cleaned
    insert_pos = 1 if (cleaned and isinstance(cleaned[0], dict) and cleaned[0].get("code") == DELISTING_FLAG_CODE) else 0
    for item in reversed(new_flags):
        cleaned.insert(insert_pos, item)
    return cleaned


class SemiSignalEngine:
    """三策略高信噪比筛选引擎：价差脉冲 + 防错配资费流 + Event-Intel 红灯互锁 + 同币去重折叠 + 活跃信号自动撤旧。"""

    def __init__(
        self,
        *,
        baseline: RollingSpreadBaseline,
        event_intel: EventIntelContextReader,
        orderbook_validator: OrderBookDepthValidator | None = None,
        repo: SemiSignalRepository | None = None,
        thresholds: SemiSignalThresholds | None = None,
        excluded_ref_exchanges: frozenset[str] = DEFAULT_EXCLUDED_REF_EXCHANGES,
        excluded_signal_exchanges: frozenset[str] = DEFAULT_EXCLUDED_SIGNAL_EXCHANGES,
        delisting_index: DelistingContextIndex | None = None,
        dividend_index: DividendContextIndex | None = None,
        premium_funding_memory: RollingPremiumFundingMemory | None = None,
        funding_rule_index: FundingRuleChangeIndex | None = None,
        open_gate_index: ExchangeOpenGateIndex | None = None,
        semi_confluence_mode: str = "watch_only",
        interval_transition_tracker: FundingIntervalTransitionTracker | None = None,
        semi_interval_transition_mode: str = "watch_only",
        semi_relaxed_trial_enabled: bool = True,
        feedback_store: SemiFeedbackStore | None = None,
    ) -> None:
        self.baseline = baseline
        self.event_intel = event_intel
        self.orderbook_validator = orderbook_validator
        self.repo = repo
        self.thresholds = thresholds or SemiSignalThresholds()
        self.delisting_index = delisting_index
        self.dividend_index = dividend_index
        self.premium_funding_memory = premium_funding_memory or RollingPremiumFundingMemory()
        self.funding_rule_index = funding_rule_index
        self.open_gate_index = open_gate_index
        self.interval_transition_tracker = interval_transition_tracker
        mode_norm = str(semi_confluence_mode or "watch_only").strip().lower()
        if mode_norm not in VALID_CONFLUENCE_MODES:
            raise ValueError(f"Invalid semi_confluence_mode: {semi_confluence_mode!r}")
        self.semi_confluence_mode = mode_norm
        iv_mode_norm = str(semi_interval_transition_mode or "watch_only").strip().lower()
        if iv_mode_norm not in VALID_INTERVAL_TRANSITION_MODES:
            raise ValueError(f"Invalid semi_interval_transition_mode: {semi_interval_transition_mode!r}")
        self.semi_interval_transition_mode = iv_mode_norm
        self.semi_relaxed_trial_enabled = bool(semi_relaxed_trial_enabled)
        self.feedback_store = feedback_store
        self.thesis_fsm = SemiThesisStateMachine()
        self.push_policy = SemiPushPolicyDecider()
        self._o_tier_queue: list[SemiAutoSignalCandidate] = []
        # #T040: 追踪统一队列是否已完成首轮完整扫描及进程启动时间，防重启宽限期内误撤在途 S/J 波次
        self._unified_queue_scan_count: int = 0
        self._started_at_monotonic: float = time.monotonic()
        self.excluded_ref_exchanges = frozenset(ex.strip().lower() for ex in excluded_ref_exchanges if ex and ex.strip())
        self.excluded_signal_exchanges = frozenset(
            ex.strip().lower() for ex in excluded_signal_exchanges if ex and ex.strip()
        )
        # 有界追踪突发偏离首次出现时间与最近确认时间（区分 3m 脉冲与 >15m 持续结构性脱锚，抗单拍闪断清零）
        self._breakout_state: OrderedDict[str, tuple[int, int]] = OrderedDict()
        # 三 WATCH 队列拆分：5s 价差槽、30s 资费/共振槽、30s 周期切换槽严格隔离，防止任意槽位覆写清空其他槽观察信号
        self._spread_watch_queue: list[SemiAutoSignalCandidate] = []
        self._funding_watch_queue: list[SemiAutoSignalCandidate] = []
        self._interval_watch_queue: list[SemiAutoSignalCandidate] = []
        # 近期 WATCH 信号有界兜底索引（避免观察项短时抖动出队或轮换瞬间触发研判单 404）
        self._recent_watch_by_id: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        # 实时运行时静音/黑名单快照（防 evaluate 在途挂起恢复后用旧 risk_settings 复活刚屏蔽信号）
        self._runtime_mutes: dict[tuple[str, str, str], BigSpreadMute] = {}
        self._runtime_muted_exchanges: frozenset[str] = frozenset()
        # 价差回落撤旧防抖计数：signal_id -> (source_version, 连续回落拍数)，巡检末尾按活跃集合裁剪保持有界
        self._spread_drop_streaks: dict[str, tuple[int, int]] = {}
        # 资费净收益回落/失效撤旧防抖计数：signal_id -> (source_version, 连续失效拍数)，巡检末尾按活跃集合裁剪保持有界
        self._funding_drop_streaks: dict[str, tuple[int, int]] = {}
        # 周期切换信号软撤旧防抖计数：signal_id -> (source_version, 连续失效拍数)，巡检末尾按活跃集合裁剪保持有界
        self._interval_drop_streaks: dict[str, tuple[int, int]] = {}
        # 连续限价带临界撤旧防抖（0% < headroom <= 0.25% 需 2 拍确认，实质越界 <=0% 与离散禁开 1 拍即撤）
        self._price_limit_block_streaks: dict[str, tuple[int, int]] = {}
        # 活跃路线缺席计数：(symbol, strategy_type) -> (incumbent_signal_key, 连续缺席拍数)，防单拍掉队触发 5s 乒乓切换
        self._route_absent_streaks: dict[tuple[str, str], tuple[str, int]] = {}
        # 活跃路线低质量分保活计数：signal_id -> (source_version, 连续跌破 14.0 拍数)，无新赢家接棒时 3 拍清僵尸
        self._low_score_streaks: dict[str, tuple[int, int]] = {}

    def sync_runtime_mutes(self, mutes: list[BigSpreadMute]) -> None:
        """由 /triage/mute 与 /triage/mutes/remove 原子同步最新屏蔽快照，阻断在途评估复活。"""
        now = datetime.now(UTC)
        self._runtime_mutes = {m.route_key: m for m in mutes if m.is_active(now)}

    def sync_runtime_muted_exchanges(self, exchanges: list[str]) -> None:
        """原子同步最新交易所黑名单，阻断在途评估复活刚拉黑的交易所信号。"""
        self._runtime_muted_exchanges = frozenset(ex.strip().lower() for ex in exchanges if ex and ex.strip())

    def _effective_excluded_exchanges(self, risk_settings: RiskSettings | None) -> frozenset[str]:
        base = self.excluded_signal_exchanges | self._runtime_muted_exchanges
        if risk_settings is None:
            return base
        user_muted = frozenset(ex.strip().lower() for ex in risk_settings.triage_muted_exchanges if ex and ex.strip())
        return base | ignored_exchange_set(risk_settings) | user_muted

    def _matches_runtime_mutes(self, cand: SemiAutoSignalCandidate, now: datetime) -> bool:
        b = str(cand.route.get("buy_exchange", "")).lower()
        s = str(cand.route.get("sell_exchange", "")).lower()
        b_dex = effective_leg_hl_dex(b, cand.route.get("buy_hl_dex"), cand.route.get("buy_raw_symbol"))
        s_dex = effective_leg_hl_dex(s, cand.route.get("sell_hl_dex"), cand.route.get("sell_raw_symbol"))
        if self._runtime_muted_exchanges and (
            venues_match_any(self._runtime_muted_exchanges, b, b_dex)
            or venues_match_any(self._runtime_muted_exchanges, s, s_dex)
        ):
            return True
        if not self._runtime_mutes:
            return False
        sym_norm = normalize_mute_symbol(cand.symbol)
        for m in self._runtime_mutes.values():
            if not m.is_active(now) or normalize_mute_symbol(m.symbol) != sym_norm:
                continue
            direct = exchange_rule_matches(m.buy_exchange, b, b_dex) and exchange_rule_matches(
                m.sell_exchange, s, s_dex
            )
            reverse = (
                m.both_directions
                and exchange_rule_matches(m.buy_exchange, s, s_dex)
                and exchange_rule_matches(m.sell_exchange, b, b_dex)
            )
            if direct or reverse:
                return True
        return False

    def _merged_watch_candidates(self) -> list[SemiAutoSignalCandidate]:
        combined = [
            *self._o_tier_queue,
            *self._spread_watch_queue,
            *self._funding_watch_queue,
            *self._interval_watch_queue,
        ]
        if not combined:
            return []
        combined.sort(key=lambda item: item.score, reverse=True)
        dedup: list[SemiAutoSignalCandidate] = []
        seen: set[str] = set()
        for item in combined:
            if item.signal_id in seen:
                continue
            seen.add(item.signal_id)
            dedup.append(item)
            if len(dedup) >= MAX_WATCH_IN_MEMORY:
                break
        return dedup

    @property
    def _watch_queue(self) -> list[SemiAutoSignalCandidate]:
        return self._merged_watch_candidates()

    @_watch_queue.setter
    def _watch_queue(self, items: list[SemiAutoSignalCandidate]) -> None:
        from app.runtime.cache_epochs import bump_triage_signals_epoch

        self._spread_watch_queue = list(items)
        self._funding_watch_queue = []
        self._interval_watch_queue = []
        bump_triage_signals_epoch()

    @property
    def watch_queue(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self._merged_watch_candidates()]

    def _record_recent_watch(self, items: list[SemiAutoSignalCandidate]) -> None:
        from app.runtime.cache_epochs import bump_triage_signals_epoch

        now_mono = time.monotonic()
        for item in items:
            self._recent_watch_by_id[item.signal_id] = (now_mono, item.to_dict())
            self._recent_watch_by_id.move_to_end(item.signal_id)
        cutoff = now_mono - RECENT_WATCH_TTL_SECONDS
        while self._recent_watch_by_id:
            oldest_key, (stored_mono, _) = next(iter(self._recent_watch_by_id.items()))
            if stored_mono < cutoff or len(self._recent_watch_by_id) > RECENT_WATCH_MAX_ENTRIES:
                self._recent_watch_by_id.pop(oldest_key, None)
            else:
                break
        bump_triage_signals_epoch()

    def evict_recent_watch(self, signal_id: str | None) -> bool:
        """从近期 O/WATCH 内存缓存与当前 O 层队列显式摘除指定 signal_id，防止晋升 S/J 或关闭后旧路线压制 SQLite 真身。"""
        from app.runtime.cache_epochs import bump_triage_signals_epoch

        sid = str(signal_id or "").strip()
        if not sid:
            return False
        evicted = self._recent_watch_by_id.pop(sid, None) is not None
        if self._o_tier_queue and any(item.signal_id == sid for item in self._o_tier_queue):
            self._o_tier_queue = [item for item in self._o_tier_queue if item.signal_id != sid]
            evicted = True
        if evicted:
            bump_triage_signals_epoch()
        return evicted

    def get_watch_signal(self, signal_id: str) -> dict[str, Any] | None:
        """零锁内存查找 WATCH / O 层信号（先查当前队列，再查近期有界缓存），避免阻塞于 SQLite。"""
        for item in (*self._o_tier_queue, *self._spread_watch_queue, *self._funding_watch_queue, *self._interval_watch_queue):
            if item.signal_id == signal_id:
                return item.to_dict()
        cached = self._recent_watch_by_id.get(signal_id)
        if cached is None:
            return None
        stored_mono, payload = cached
        if (time.monotonic() - stored_mono) > RECENT_WATCH_TTL_SECONDS:
            self._recent_watch_by_id.pop(signal_id, None)
            return None
        self._recent_watch_by_id.move_to_end(signal_id)
        return dict(payload)

    def prune_watch_matching(
        self,
        symbol: str,
        *,
        buy_exchange: str = "*",
        sell_exchange: str = "*",
        both_directions: bool = True,
        risk_settings: Any | None = None,
        now: datetime | None = None,
    ) -> int:
        """静音或加入黑名单后立即从内存 WATCH 队列剔除无存活备选的匹配项，带存活备选时保留交由列表提拔。"""
        sym_norm = normalize_mute_symbol(symbol)
        buy_pat = buy_exchange.strip().lower() or "*"
        sell_pat = sell_exchange.strip().lower() or "*"

        def _prune_list(queue: list[SemiAutoSignalCandidate]) -> tuple[list[SemiAutoSignalCandidate], int]:
            kept: list[SemiAutoSignalCandidate] = []
            removed_cnt = 0
            for item in queue:
                if normalize_mute_symbol(item.symbol) == sym_norm:
                    b = str(item.route.get("buy_exchange", "")).lower()
                    s = str(item.route.get("sell_exchange", "")).lower()
                    b_dex = effective_leg_hl_dex(b, item.route.get("buy_hl_dex"), item.route.get("buy_raw_symbol"))
                    s_dex = effective_leg_hl_dex(s, item.route.get("sell_hl_dex"), item.route.get("sell_raw_symbol"))
                    direct = exchange_rule_matches(buy_pat, b, b_dex) and exchange_rule_matches(sell_pat, s, s_dex)
                    reverse = (
                        both_directions
                        and exchange_rule_matches(buy_pat, s, s_dex)
                        and exchange_rule_matches(sell_pat, b, b_dex)
                    )
                    if direct or reverse:
                        if _sig_has_surviving_alt_route(
                            {"symbol": item.symbol, "route": item.route, "metrics": item.metrics},
                            buy_pat=buy_pat,
                            sell_pat=sell_pat,
                            both_directions=both_directions,
                            risk_settings=risk_settings,
                            now=now,
                        ):
                            kept.append(item)
                            continue
                        removed_cnt += 1
                        continue
                kept.append(item)
            return kept, removed_cnt

        kept_o, rem_o = _prune_list(self._o_tier_queue)
        kept_spread, rem_spread = _prune_list(self._spread_watch_queue)
        kept_funding, rem_funding = _prune_list(self._funding_watch_queue)
        kept_interval, rem_interval = _prune_list(self._interval_watch_queue)
        if rem_o:
            self._o_tier_queue = kept_o
        if rem_spread:
            self._spread_watch_queue = kept_spread
        if rem_funding:
            self._funding_watch_queue = kept_funding
        if rem_interval:
            self._interval_watch_queue = kept_interval
        total_rem = rem_o + rem_spread + rem_funding + rem_interval
        if total_rem:
            from app.runtime.cache_epochs import bump_triage_signals_epoch

            bump_triage_signals_epoch()
        return total_rem

    def prune_watch_matching_exchange(
        self,
        exchange: str,
        *,
        risk_settings: Any | None = None,
        now: datetime | None = None,
    ) -> int:
        """交易所加入黑名单后立即从内存 WATCH / O 层队列剔除无存活备选的涉及该交易所条目。"""
        ex = exchange.strip().lower()
        if not ex:
            return 0

        def _prune_ex(queue: list[SemiAutoSignalCandidate]) -> tuple[list[SemiAutoSignalCandidate], int]:
            kept: list[SemiAutoSignalCandidate] = []
            removed_cnt = 0
            for item in queue:
                b = str(item.route.get("buy_exchange", "")).lower()
                s = str(item.route.get("sell_exchange", "")).lower()
                b_dex = effective_leg_hl_dex(b, item.route.get("buy_hl_dex"), item.route.get("buy_raw_symbol"))
                s_dex = effective_leg_hl_dex(s, item.route.get("sell_hl_dex"), item.route.get("sell_raw_symbol"))
                if exchange_rule_matches(ex, b, b_dex) or exchange_rule_matches(ex, s, s_dex):
                    if _sig_has_surviving_alt_route(
                        {"symbol": item.symbol, "route": item.route, "metrics": item.metrics},
                        buy_pat=ex,
                        sell_pat="*",
                        both_directions=True,
                        risk_settings=risk_settings,
                        now=now,
                    ):
                        kept.append(item)
                        continue
                    removed_cnt += 1
                    continue
                kept.append(item)
            return kept, removed_cnt

        kept_o, rem_o = _prune_ex(self._o_tier_queue)
        kept_spread, rem_spread = _prune_ex(self._spread_watch_queue)
        kept_funding, rem_funding = _prune_ex(self._funding_watch_queue)
        kept_interval, rem_interval = _prune_ex(self._interval_watch_queue)
        if rem_o:
            self._o_tier_queue = kept_o
        if rem_spread:
            self._spread_watch_queue = kept_spread
        if rem_funding:
            self._funding_watch_queue = kept_funding
        if rem_interval:
            self._interval_watch_queue = kept_interval
        total_rem = rem_o + rem_spread + rem_funding + rem_interval
        if total_rem:
            from app.runtime.cache_epochs import bump_triage_signals_epoch

            bump_triage_signals_epoch()
        return total_rem

    def _track_breakout(self, route_k: str, is_breaking_out: bool, now_s: int) -> float:
        grace_s = max(0.0, float(self.thresholds.breakout_reset_grace_seconds))
        state = self._breakout_state.get(route_k)
        if not is_breaking_out:
            # 宽容窗口内单拍闪断/短踩 p90 不清零起点，避免长期脱锚（如下架币）永远攒不到 15m 压降线
            if state is not None and (now_s - state[1]) > grace_s:
                self._breakout_state.pop(route_k, None)
            return 0.0
        if state is None or (now_s - state[1]) > grace_s or now_s < state[0]:
            if state is not None:
                # 先弹出旧槽位再重新插入队尾，避免重置键滞留在 LRU 队首被立刻淘汰
                self._breakout_state.pop(route_k, None)
            while len(self._breakout_state) >= MAX_BASELINE_ROUTES:
                self._breakout_state.popitem(last=False)
            self._breakout_state[route_k] = (now_s, now_s)
            return 0.0
        started_s = state[0]
        self._breakout_state[route_k] = (started_s, max(state[1], now_s))
        self._breakout_state.move_to_end(route_k)
        return max(0.0, float(now_s - started_s))

    @staticmethod
    def _is_reverse_sf(opp: Opportunity) -> bool:
        return opp.buy_market_type == MarketType.FUTURE and opp.sell_market_type == MarketType.SPOT

    def observe_markets(
        self,
        markets: list[MarketSnapshot],
        risk_settings: RiskSettings | None = None,
        *,
        now: datetime | None = None,
    ) -> int:
        """统一每 5s 记录全所永续溢价/资费/周期轻记忆（无论是否开启推送均执行，确保研判详情不断档）。"""
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        return self.premium_funding_memory.observe_markets(
            markets,
            excluded_exchanges=effective_excluded,
            now=now,
        )

    async def observe_markets_cooperative(
        self,
        markets: list[MarketSnapshot],
        risk_settings: RiskSettings | None = None,
        *,
        now: datetime | None = None,
        budget: Any = None,
    ) -> int:
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        return await self.premium_funding_memory.observe_markets_cooperative(
            markets,
            excluded_exchanges=effective_excluded,
            now=now,
            budget=budget,
        )

    @staticmethod
    def _is_v23_usdc_or_same_ex_opp(opp: Opportunity) -> bool:
        """隔离 Huice v2.3 专属同所双稳定币与 CEX 非 USDT 永续 (*USDC/*PERP)，防污染旧引擎无 raw_symbol 的基线与路由键。"""
        b_ex = opp.buy_exchange.strip().lower()
        s_ex = opp.sell_exchange.strip().lower()
        if opp.type == OpportunityType.FF and b_ex == s_ex:
            return True
        b_raw = (opp.buy_raw_symbol or "").strip().upper()
        s_raw = (opp.sell_raw_symbol or "").strip().upper()
        if b_ex in {"binance", "bybit"} and opp.buy_market_type == MarketType.FUTURE and b_raw.endswith(("USDC", "PERP")):
            return True
        if s_ex in {"binance", "bybit"} and opp.sell_market_type == MarketType.FUTURE and s_raw.endswith(("USDC", "PERP")):
            return True
        return False

    def observe_baseline(
        self,
        opportunities: list[Opportunity],
        risk_settings: RiskSettings,
        *,
        now: datetime | None = None,
    ) -> None:
        """在仅观察/未开启推送时持续用有效快照刷新 24h 基线（前置禁所与成交额过滤防 LRU 抖动）。"""
        current = now or datetime.now(UTC)
        now_s = int(current.timestamp())
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        baseline_min_vol = min(self.thresholds.min_volume_24h_usdt, self.thresholds.baseline_min_volume_24h_usdt)
        for opp in opportunities:
            if opp.type == OpportunityType.SS or self._is_reverse_sf(opp) or self._is_v23_usdc_or_same_ex_opp(opp):
                continue
            if symbol_is_excluded(opp.symbol, risk_settings):
                continue
            if is_price_scale_anomaly(opp.buy_bid, opp.buy_ask, opp.sell_bid, opp.sell_ask)[0]:
                continue
            if venues_match_any(effective_excluded, opp.buy_exchange, opp.buy_dex, opp.buy_raw_symbol) or venues_match_any(
                effective_excluded, opp.sell_exchange, opp.sell_dex, opp.sell_raw_symbol
            ):
                continue
            if not is_opportunity_tradable(opp, current):
                continue
            vol = known_volume_24h_usdt(opp)
            if vol is None or not isfinite(vol) or vol < baseline_min_vol:
                continue
            route_k = baseline_route_key(
                opp.type.value,
                opp.symbol,
                opp.buy_exchange,
                opp.buy_market_type.value,
                opp.sell_exchange,
                opp.sell_market_type.value,
            )
            self.baseline.observe(route_k, opp.open_spread_pct, now_s)

    def _is_frozen_leg(self, opp: Opportunity, fake_scorer: FakeOpportunityScorer | None) -> bool:
        if "frozen_leg" in (opp.fake_reasons or ()):
            return True
        if fake_scorer is None:
            return False
        buy_key, sell_key = opportunity_keys(opp)
        return buy_key in fake_scorer.frozen or sell_key in fake_scorer.frozen

    @staticmethod
    def _match_leg_market(
        sym_markets: list[MarketSnapshot],
        *,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None = None,
        dex: str | None = None,
    ) -> MarketSnapshot | None:
        ex_low = exchange.strip().lower()
        mt_val = market_type.value if isinstance(market_type, MarketType) else str(market_type).lower()
        raw_up = (raw_symbol or "").strip().upper()
        dex_low = (dex or "").strip().lower()
        candidates = [
            m
            for m in sym_markets
            if m.exchange.lower() == ex_low
            and m.market_type.value == mt_val
            and (not raw_up or m.raw_symbol.upper() == raw_up)
            and (not dex_low or (m.dex or "main").lower() == dex_low)
        ]
        if not candidates and raw_up:
            candidates = [
                m for m in sym_markets if m.exchange.lower() == ex_low and m.market_type.value == mt_val
            ]
        return max(candidates, key=lambda m: m.timestamp, default=None)

    def _evaluate_route_open_gate(
        self,
        *,
        sym_markets: list[MarketSnapshot],
        buy_exchange: str,
        buy_market_type: MarketType | str,
        buy_raw_symbol: str | None,
        buy_ask: float | None,
        sell_exchange: str,
        sell_market_type: MarketType | str,
        sell_raw_symbol: str | None,
        sell_bid: float | None,
        buy_bid: float | None = None,
        sell_ask: float | None = None,
        buy_price_multiplier: float | None = None,
        sell_price_multiplier: float | None = None,
        buy_exit_levels: Sequence[tuple[float, float]] | None = None,
        sell_exit_levels: Sequence[tuple[float, float]] | None = None,
        buy_dex: str | None = None,
        sell_dex: str | None = None,
        buy_market: MarketSnapshot | None = None,
        sell_market: MarketSnapshot | None = None,
        regime: ArbitrageRegimeReport | None = None,
        buy_probe: LivePriceLimitSnapshot | None = None,
        sell_probe: LivePriceLimitSnapshot | None = None,
        now: datetime | None = None,
        block_headroom_pct: float = OPEN_GATE_BLOCK_HEADROOM_PCT,
        include_volatile_warning: bool = True,
    ) -> RouteOpenGateReport | None:
        if self.open_gate_index is None:
            return None
        b_mkt = buy_market or self._match_leg_market(
            sym_markets,
            exchange=buy_exchange,
            market_type=buy_market_type,
            raw_symbol=buy_raw_symbol,
            dex=buy_dex,
        )
        s_mkt = sell_market or self._match_leg_market(
            sym_markets,
            exchange=sell_exchange,
            market_type=sell_market_type,
            raw_symbol=sell_raw_symbol,
            dex=sell_dex,
        )
        return self.open_gate_index.evaluate_route(
            buy_exchange=buy_exchange,
            buy_market_type=buy_market_type,
            buy_raw_symbol=buy_raw_symbol or (b_mkt.raw_symbol if b_mkt is not None else None),
            buy_ask=buy_ask,
            sell_exchange=sell_exchange,
            sell_market_type=sell_market_type,
            sell_raw_symbol=sell_raw_symbol or (s_mkt.raw_symbol if s_mkt is not None else None),
            sell_bid=sell_bid,
            buy_bid=buy_bid,
            sell_ask=sell_ask,
            buy_price_multiplier=buy_price_multiplier,
            sell_price_multiplier=sell_price_multiplier,
            buy_exit_levels=buy_exit_levels,
            sell_exit_levels=sell_exit_levels,
            buy_market=b_mkt,
            sell_market=s_mkt,
            buy_dex=buy_dex or (b_mkt.dex if b_mkt is not None else None),
            sell_dex=sell_dex or (s_mkt.dex if s_mkt is not None else None),
            buy_probe=buy_probe,
            sell_probe=sell_probe,
            buy_premium_pct=regime.buy_leg.premium_pct if regime is not None else None,
            buy_premium_peak_60m_pct=regime.buy_leg.premium_peak_60m_pct if regime is not None else None,
            sell_premium_pct=regime.sell_leg.premium_pct if regime is not None else None,
            sell_premium_peak_60m_pct=regime.sell_leg.premium_peak_60m_pct if regime is not None else None,
            now=now,
            block_headroom_pct=block_headroom_pct,
            include_volatile_warning=include_volatile_warning,
        )

    async def _collect_blocked_incumbents(
        self,
        strategy_type: str,
        active_by_group: dict[tuple[str, str], list[dict[str, Any]]],
        markets_by_sym: dict[str, list[MarketSnapshot]],
        *,
        now: datetime,
    ) -> tuple[set[str], dict[str, list[list[str]]], dict[str, str]]:
        """识别本拍已被开仓门禁阻断的现存活跃主推路线（含 5s 缓存实时权威限价探针），供同币健康替代路线当拍原子接棒。"""
        blocked_keys: set[str] = set()
        blocked_legs_map: dict[str, list[list[str]]] = {}
        block_reasons: dict[str, str] = {}
        if self.open_gate_index is None:
            return blocked_keys, blocked_legs_map, block_reasons
        for (sym_u, st), sigs in active_by_group.items():
            if st != strategy_type or not sigs:
                continue
            primary = sigs[0]
            route = primary.get("route") or {}
            sig_key = str(primary.get("signal_key") or "")
            if not sig_key:
                continue
            b_ex = str(route.get("buy_exchange") or "")
            b_mt = str(route.get("buy_market_type") or "future")
            b_raw = route.get("buy_raw_symbol")
            s_ex = str(route.get("sell_exchange") or "")
            s_mt = str(route.get("sell_market_type") or "future")
            s_raw = route.get("sell_raw_symbol")
            b_dex = route.get("buy_hl_dex")
            s_dex = route.get("sell_hl_dex")
            inc_b_probe, inc_s_probe = await self.open_gate_index.probe_route_live(
                buy_exchange=b_ex,
                buy_market_type=b_mt,
                buy_raw_symbol=b_raw,
                sell_exchange=s_ex,
                sell_market_type=s_mt,
                sell_raw_symbol=s_raw,
                buy_dex=b_dex,
                sell_dex=s_dex,
                now=now,
            )
            gate = self._evaluate_route_open_gate(
                sym_markets=markets_by_sym.get(sym_u, []),
                buy_exchange=b_ex,
                buy_market_type=b_mt,
                buy_raw_symbol=b_raw,
                buy_ask=None,
                sell_exchange=s_ex,
                sell_market_type=s_mt,
                sell_raw_symbol=s_raw,
                sell_bid=None,
                buy_dex=b_dex,
                sell_dex=s_dex,
                buy_probe=inc_b_probe,
                sell_probe=inc_s_probe,
                now=now,
                block_headroom_pct=OPEN_GATE_ACTIVE_DISMISS_HEADROOM_PCT,
                include_volatile_warning=False,
            )
            if gate is not None and (gate.is_discrete_blocked or gate.is_hard_price_breach):
                blocked_keys.add(sig_key)
                blocked_legs_map[sig_key] = [[ex, mt] for ex, mt in gate.blocked_legs]
                block_reasons[sig_key] = gate.block_summary()
        return blocked_keys, blocked_legs_map, block_reasons

    async def _dedupe_and_persist_group_winners(
        self,
        strategy_type: str,
        candidates: list[SemiAutoSignalCandidate],
        active_by_group: dict[tuple[str, str], list[dict[str, Any]]],
        *,
        now_ms: int,
        suppressed_out: list[SemiAutoSignalCandidate] | None = None,
        incumbent_blocked_keys: set[str] | None = None,
        incumbent_blocked_legs_map: dict[str, list[list[str]]] | None = None,
        incumbent_block_reasons: dict[str, str] | None = None,
    ) -> list[SemiAutoSignalCandidate]:
        """同币同策略最优去重折叠：每组仅保留 1 条主推路线，其余折入 alt_routes，并带乒乓切换防抖与同币重推冷却。"""
        by_symbol: dict[str, list[SemiAutoSignalCandidate]] = {}
        for cand in candidates:
            by_symbol.setdefault(cand.symbol.upper(), []).append(cand)

        # 清理本策略下已不再活跃的缺席防抖计数，保证内存严格有界
        if self._route_absent_streaks:
            for k in [key for key in self._route_absent_streaks if key[1] == strategy_type and key not in active_by_group]:
                self._route_absent_streaks.pop(k, None)

        winners: list[SemiAutoSignalCandidate] = []
        switch_margin = max(0.0, float(self.thresholds.route_switch_score_margin))
        urgent_switch_margin = max(switch_margin, float(self.thresholds.route_switch_urgent_score_margin))
        min_hold_s = max(0.0, float(self.thresholds.route_switch_min_hold_seconds))
        absent_confirm = max(1, int(self.thresholds.route_switch_absent_confirm_ticks))
        base_cooldown_s = max(0.0, float(self.thresholds.repush_cooldown_seconds))
        delist_cooldown_s = max(base_cooldown_s, float(self.thresholds.delisting_repush_cooldown_seconds))
        confluence_cooldown_s = max(base_cooldown_s, float(self.thresholds.confluence_repush_cooldown_seconds))
        interval_accel_cooldown_s = max(base_cooldown_s, float(self.thresholds.interval_accel_repush_cooldown_seconds))
        interval_revert_cooldown_s = max(base_cooldown_s, float(self.thresholds.interval_revert_repush_cooldown_seconds))
        breakout_delta_pct = max(0.0, float(self.thresholds.repush_breakout_edge_delta_pct))
        delist_breakout_delta_pct = max(
            breakout_delta_pct, float(self.thresholds.delisting_repush_breakout_edge_delta_pct)
        )
        confluence_open_delta_pct = max(0.0, float(self.thresholds.confluence_repush_breakout_open_delta_pct))
        confluence_hr_delta_pct = max(0.0, float(self.thresholds.confluence_repush_breakout_hourly_delta_pct))

        # 仅对当前无活跃信号的新触发/重激活币种批量查一次近期已送达记录，避免 N+1 查询
        cooldown_lookup_syms = [
            sym for sym in by_symbol if not active_by_group.get((sym, strategy_type))
        ]
        recent_delivered: dict[str, dict[str, Any]] = {}
        if self.repo is not None and cooldown_lookup_syms and (
            base_cooldown_s > 0
            or delist_cooldown_s > 0
            or confluence_cooldown_s > 0
            or interval_accel_cooldown_s > 0
            or interval_revert_cooldown_s > 0
        ):
            recent_delivered = await self.repo.list_latest_delivered_by_group(
                strategy_type, cooldown_lookup_syms, now_ms=now_ms
            )

        def _watch_downgrade(item: SemiAutoSignalCandidate) -> SemiAutoSignalCandidate:
            return SemiAutoSignalCandidate(
                signal_id=watch_signal_id(
                    item.signal_key,
                    buy_raw_symbol=item.route.get("buy_raw_symbol"),
                    sell_raw_symbol=item.route.get("sell_raw_symbol"),
                ),
                signal_key=item.signal_key,
                strategy_type=item.strategy_type,
                tier="WATCH",
                symbol=item.symbol,
                pair_type=item.pair_type,
                route=item.route,
                metrics=item.metrics,
                red_flags=item.red_flags,
                score=item.score,
                expires_at_ms=item.expires_at_ms,
                created_at_ms=item.created_at_ms,
            )

        for sym, group in by_symbol.items():
            # 按同路线去重（保留最高分）后降序排列；FUNDING_CARRY 显式优先单期高息（SINGLE_SETTLEMENT_CARRY）高于双正共振
            best_by_key: dict[str, SemiAutoSignalCandidate] = {}
            for item in group:
                prev = best_by_key.get(item.signal_key)
                if prev is None or item.score > prev.score:
                    best_by_key[item.signal_key] = item
            if strategy_type == "FUNDING_CARRY":
                ranked = sorted(
                    best_by_key.values(),
                    key=lambda c: (
                        _FUNDING_MODE_PRIORITY.get(
                            _normalize_trigger_mode(strategy_type, c.metrics.get("trigger_mode")), 1
                        ),
                        c.score,
                    ),
                    reverse=True,
                )
            else:
                has_healthy_track1 = (
                    strategy_type == "SPREAD_REVERSION"
                    and any(
                        str(c.metrics.get("eval_track") or EVAL_TRACK_STANDARD) != EVAL_TRACK_TRIAL
                        and c.score >= 30.0
                        for c in best_by_key.values()
                    )
                )
                if has_healthy_track1:
                    ranked = sorted(
                        best_by_key.values(),
                        key=lambda c: (
                            1
                            if (
                                str(c.metrics.get("eval_track") or EVAL_TRACK_STANDARD) != EVAL_TRACK_TRIAL
                                and c.score >= 30.0
                            )
                            else 0,
                            c.score,
                        ),
                        reverse=True,
                    )
                else:
                    ranked = sorted(best_by_key.values(), key=lambda c: c.score, reverse=True)
            if not ranked:
                continue

            existing_actives = [
                x for x in active_by_group.get((sym, strategy_type), []) if not x.get("group_key")
            ]
            # 若该标的已由 P0-b 统一队列波次接管，旧补充流（如周期跳变）仅下沉观察队列，绝不覆写或撤旧统一波次
            if self.thesis_fsm.get_active(sym) is not None:
                if suppressed_out is not None and ranked:
                    suppressed_out.append(_watch_downgrade(ranked[0]))
                continue
            existing_primary = existing_actives[0] if existing_actives else None
            best = ranked[0]
            chosen = best
            chosen_mode = _normalize_trigger_mode(strategy_type, chosen.metrics.get("trigger_mode"))
            preempted_by_higher_mode = False
            preempted_reason_label = ""

            if existing_primary is not None:
                incumbent_key = str(existing_primary["signal_key"])
                incumbent_mode = _normalize_trigger_mode(
                    strategy_type, (existing_primary.get("metrics") or {}).get("trigger_mode")
                )
                if strategy_type == "FUNDING_CARRY" and incumbent_mode != chosen_mode:
                    # 跨模式统一按四档优先级仲裁（SINGLE_CARRY > INTERVAL_ACCEL > INTERVAL_REVERT > CONFLUENCE），
                    # 低优/同优流绝不走 incumbent is None 缺席踢除分支，彻底杜绝跨流互踢！
                    inc_prio = _FUNDING_MODE_PRIORITY.get(incumbent_mode, 1)
                    chosen_prio = _FUNDING_MODE_PRIORITY.get(chosen_mode, 1)
                    if chosen_prio > inc_prio:
                        self._route_absent_streaks.pop((sym, strategy_type), None)
                        preempted_by_higher_mode = True
                        preempted_reason_label = {
                            SINGLE_CARRY_TRIGGER_MODE: "单期高息",
                            INTERVAL_ACCEL_TRIGGER_MODE: "周期加速",
                            INTERVAL_REVERT_TRIGGER_MODE: "周期恢复",
                        }.get(chosen_mode, chosen_mode)
                    else:
                        if suppressed_out is not None:
                            suppressed_out.append(_watch_downgrade(chosen))
                        continue
                else:
                    incumbent = next((c for c in ranked if c.signal_key == incumbent_key), None)
                    incumbent_age_s = max(0.0, (now_ms - int(existing_primary["created_at_ms"])) / 1000.0)
                    if incumbent is not None:
                        self._route_absent_streaks.pop((sym, strategy_type), None)
                        if best.signal_key != incumbent.signal_key:
                            inc_is_trial = (
                                strategy_type == "SPREAD_REVERSION"
                                and str(incumbent.metrics.get("eval_track") or EVAL_TRACK_STANDARD) == EVAL_TRACK_TRIAL
                            )
                            best_is_healthy_t1 = (
                                strategy_type == "SPREAD_REVERSION"
                                and str(best.metrics.get("eval_track") or EVAL_TRACK_STANDARD) != EVAL_TRACK_TRIAL
                                and best.score >= 30.0
                            )
                            req_margin = urgent_switch_margin if incumbent_age_s < min_hold_s else switch_margin
                            if (not (inc_is_trial and best_is_healthy_t1)) and (best.score - incumbent.score) < req_margin:
                                # 新挑战路线分差未过防抖阈值（60s 驻留期内需 >=15 分压倒性优势）：保留原活跃路线并将挑战路线刷入 alt_routes
                                chosen = incumbent
                                chosen_mode = _normalize_trigger_mode(strategy_type, chosen.metrics.get("trigger_mode"))
                    else:
                        # 若原活跃路线本拍已命中交易所开仓门禁阻断，立即豁免缺席防抖与 60s 驻留保护，让同币健康路线原子接棒
                        incumbent_gate_blocked = bool(incumbent_blocked_keys and incumbent_key in incumbent_blocked_keys)
                        if incumbent_gate_blocked:
                            self._route_absent_streaks.pop((sym, strategy_type), None)
                        else:
                            # 原活跃路线本拍缺席（常见于单拍行情闪烁或 depth20 卡 500U 边界）：
                            # 必须连续缺席 >= absent_confirm 拍且已满最短驻留期才允许切换，杜绝 5s 乒乓互撤刷屏
                            prev_k, prev_cnt = self._route_absent_streaks.get((sym, strategy_type), ("", 0))
                            absent_cnt = (prev_cnt + 1) if prev_k == incumbent_key else 1
                            if absent_cnt < absent_confirm or incumbent_age_s < min_hold_s:
                                self._route_absent_streaks[(sym, strategy_type)] = (incumbent_key, absent_cnt)
                                if suppressed_out is not None:
                                    suppressed_out.append(_watch_downgrade(chosen))
                                continue
                            self._route_absent_streaks.pop((sym, strategy_type), None)
            else:
                # 同币当前无活跃信号：按 trigger_mode 隔离校验撤旧/到期后的同币重推冷却（用户手动解除静音的 DISMISSED 不触发冷却）
                prev_info = recent_delivered.get(sym)
                if prev_info is not None:
                    cand_leg_set = {
                        (
                            str(chosen.route.get("buy_exchange", "")).lower(),
                            str(chosen.route.get("buy_market_type", "future")).lower(),
                        ),
                        (
                            str(chosen.route.get("sell_exchange", "")).lower(),
                            str(chosen.route.get("sell_market_type", "future")).lower(),
                        ),
                    }
                    cand_has_delist = any(
                        isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE
                        for f in chosen.red_flags
                    )

                    def _is_healthy_replacement(info_entry: dict[str, Any]) -> bool:
                        raw_bl = info_entry.get("blocked_legs")
                        prev_bl = {
                            (str(pair[0]).lower(), str(pair[1]).lower())
                            for pair in (raw_bl if isinstance(raw_bl, list) else ())
                            if isinstance(pair, (list, tuple)) and len(pair) == 2
                        }
                        return bool(prev_bl and not (cand_leg_set & prev_bl))

                    blocked_by_cooldown = False
                    if strategy_type == "FUNDING_CARRY":
                        by_mode = prev_info.get("by_trigger_mode")
                        mode_map = by_mode if isinstance(by_mode, dict) else {}
                        if chosen_mode in {INTERVAL_ACCEL_TRIGGER_MODE, INTERVAL_REVERT_TRIGGER_MODE}:
                            # 周期加速（60m）/ 周期恢复（2h）严格与其余模式隔离冷却，互不继承
                            prev_iv = mode_map.get(chosen_mode)
                            if prev_iv is not None and prev_iv.get("status") != "DISMISSED":
                                is_delist_iv = cand_has_delist or bool(prev_iv.get("has_delisting"))
                                base_iv_cd = (
                                    interval_accel_cooldown_s
                                    if chosen_mode == INTERVAL_ACCEL_TRIGGER_MODE
                                    else interval_revert_cooldown_s
                                )
                                cd_iv = max(delist_cooldown_s, base_iv_cd) if is_delist_iv else base_iv_cd
                                elapsed_iv = (now_ms - int(prev_iv["ended_at_ms"])) / 1000.0
                                if (not _is_healthy_replacement(prev_iv)) and cd_iv > 0 and -5.0 <= elapsed_iv < cd_iv:
                                    new_open = _finite_float(chosen.metrics.get("executable_open_pct"))
                                    if new_open is None:
                                        new_open = _finite_float(chosen.metrics.get("open_spread_pct"))
                                    prev_open = _finite_float(prev_iv.get("last_delivered_open_pct"))
                                    req_open_delta = delist_breakout_delta_pct if is_delist_iv else breakout_delta_pct
                                    open_breaks = (
                                        new_open is not None
                                        and prev_open is not None
                                        and new_open >= prev_open + req_open_delta
                                    )
                                    if not open_breaks:
                                        blocked_by_cooldown = True
                        elif chosen_mode == CONFLUENCE_TRIGGER_MODE:
                            prev_conf = mode_map.get(CONFLUENCE_TRIGGER_MODE)
                            if prev_conf is not None and prev_conf.get("status") != "DISMISSED":
                                is_delist_c = cand_has_delist or bool(prev_conf.get("has_delisting"))
                                cd_c = max(delist_cooldown_s, confluence_cooldown_s) if is_delist_c else confluence_cooldown_s
                                elapsed_c = (now_ms - int(prev_conf["ended_at_ms"])) / 1000.0
                                if (not _is_healthy_replacement(prev_conf)) and cd_c > 0 and -5.0 <= elapsed_c < cd_c:
                                    new_open = _finite_float(chosen.metrics.get("executable_open_pct"))
                                    if new_open is None:
                                        new_open = _finite_float(chosen.metrics.get("open_spread_pct"))
                                    prev_open = _finite_float(prev_conf.get("last_delivered_open_pct"))
                                    new_hr = _finite_float(chosen.metrics.get("steady_hourly_net_funding_pct"))
                                    if new_hr is None:
                                        new_hr = _finite_float(chosen.metrics.get("hourly_net_funding_pct"))
                                    prev_hr = _finite_float(prev_conf.get("last_delivered_hourly_funding_pct"))
                                    req_open_delta = delist_breakout_delta_pct if is_delist_c else confluence_open_delta_pct
                                    open_breaks = (
                                        new_open is not None
                                        and prev_open is not None
                                        and new_open >= prev_open + req_open_delta
                                    )
                                    hr_breaks = (
                                        (not is_delist_c)
                                        and new_hr is not None
                                        and prev_hr is not None
                                        and new_hr >= prev_hr + confluence_hr_delta_pct
                                    )
                                    if not (open_breaks or hr_breaks):
                                        blocked_by_cooldown = True
                            if not blocked_by_cooldown:
                                prev_single = mode_map.get(SINGLE_CARRY_TRIGGER_MODE)
                                if prev_single is not None and prev_single.get("status") != "DISMISSED":
                                    elapsed_s = (now_ms - int(prev_single["ended_at_ms"])) / 1000.0
                                    if (not _is_healthy_replacement(prev_single)) and base_cooldown_s > 0 and -5.0 <= elapsed_s < base_cooldown_s:
                                        blocked_by_cooldown = True
                        else:
                            # SINGLE_SETTLEMENT_CARRY：同模式走 300s + 同量纲单期净利破冷却；对前序 CONFLUENCE 绝不继承 2h 冷却，仅保 300s 防抖
                            prev_single = mode_map.get(SINGLE_CARRY_TRIGGER_MODE)
                            if prev_single is not None and prev_single.get("status") != "DISMISSED":
                                is_delist_s = cand_has_delist or bool(prev_single.get("has_delisting"))
                                cd_s = delist_cooldown_s if is_delist_s else base_cooldown_s
                                elapsed_s = (now_ms - int(prev_single["ended_at_ms"])) / 1000.0
                                if (not _is_healthy_replacement(prev_single)) and cd_s > 0 and -5.0 <= elapsed_s < cd_s:
                                    new_net = _finite_float(
                                        chosen.metrics.get(
                                            "conservative_net_edge_pct", chosen.metrics.get("net_edge_pct")
                                        )
                                    )
                                    prev_net = _finite_float(prev_single.get("last_pushed_net_edge_pct"))
                                    req_breakout = delist_breakout_delta_pct if is_delist_s else breakout_delta_pct
                                    breaks_single = (
                                        new_net is not None
                                        and prev_net is not None
                                        and new_net >= prev_net + req_breakout
                                    )
                                    if not breaks_single:
                                        blocked_by_cooldown = True
                            if not blocked_by_cooldown:
                                prev_conf = mode_map.get(CONFLUENCE_TRIGGER_MODE)
                                if prev_conf is not None and prev_conf.get("status") != "DISMISSED":
                                    elapsed_c = (now_ms - int(prev_conf["ended_at_ms"])) / 1000.0
                                    if (not _is_healthy_replacement(prev_conf)) and base_cooldown_s > 0 and -5.0 <= elapsed_c < base_cooldown_s:
                                        blocked_by_cooldown = True
                    elif prev_info["status"] != "DISMISSED":
                        is_delisting = cand_has_delist or bool(prev_info.get("has_delisting"))
                        cd_s = delist_cooldown_s if is_delisting else base_cooldown_s
                        elapsed_s = (now_ms - int(prev_info["ended_at_ms"])) / 1000.0
                        if (not _is_healthy_replacement(prev_info)) and cd_s > 0 and -5.0 <= elapsed_s < cd_s:
                            new_net = _effective_spread_comparison_edge(chosen.metrics)
                            prev_net = _finite_float(prev_info.get("last_pushed_net_edge_pct"))
                            req_breakout = delist_breakout_delta_pct if is_delisting else breakout_delta_pct
                            breaks_cooldown = (
                                new_net is not None
                                and prev_net is not None
                                and new_net >= prev_net + req_breakout
                            )
                            if not breaks_cooldown:
                                blocked_by_cooldown = True

                    if blocked_by_cooldown:
                        if suppressed_out is not None:
                            suppressed_out.append(_watch_downgrade(chosen))
                        continue

            alts = [
                c
                for c in ranked
                if c.signal_key != chosen.signal_key
                and _normalize_trigger_mode(strategy_type, c.metrics.get("trigger_mode")) == chosen_mode
            ]
            pareto_match = (
                _select_pareto_companion(chosen, alts)
                if strategy_type == "SPREAD_REVERSION"
                else None
            )
            if pareto_match is not None:
                pareto_cand, primary_tag, alt_tag = pareto_match
                winner = _with_alt_routes(
                    chosen,
                    [pareto_cand],
                    max_alts=1,
                    pareto_primary_tag=primary_tag,
                    pareto_alt_tag=alt_tag,
                )
            else:
                winner = _with_alt_routes(chosen, alts, max_alts=1)
            winners.append(winner)

            if self.repo is not None:
                # 先撤旧除胜出路线外的同币旧活跃信号，保证 PingDeck 队列先撤旧再推新
                for old_sig in existing_actives:
                    old_key = str(old_sig["signal_key"])
                    if old_key != winner.signal_key:
                        old_block_reason = (incumbent_block_reasons or {}).get(old_key)
                        old_blocked_legs = (incumbent_blocked_legs_map or {}).get(old_key)
                        if old_block_reason:
                            if old_block_reason.startswith("资费") or old_block_reason.startswith("转入高溢价"):
                                dismiss_reason = (
                                    f"原路线{old_block_reason}，已切至健康路线（{winner.route.get('buy_exchange')}→"
                                    f"{winner.route.get('sell_exchange')}，{winner.score:.0f}分）"
                                )
                            else:
                                dismiss_reason = (
                                    f"原路线触发开仓门禁({old_block_reason})，已切至健康路线（{winner.route.get('buy_exchange')}→"
                                    f"{winner.route.get('sell_exchange')}，{winner.score:.0f}分）"
                                )
                        elif preempted_by_higher_mode:
                            dismiss_reason = (
                                f"同币触发高优先{preempted_reason_label}机会，已切换主推（{winner.route.get('buy_exchange')}→"
                                f"{winner.route.get('sell_exchange')}，{winner.score:.0f}分）"
                            )
                        else:
                            dismiss_reason = (
                                f"已切换至更优同币路线（{winner.route.get('buy_exchange')}→"
                                f"{winner.route.get('sell_exchange')}，{winner.score:.0f}分）"
                            )
                        await self.repo.mark_pending_dismiss(
                            str(old_sig["signal_id"]),
                            status="INVALIDATED",
                            reason=dismiss_reason,
                            now_ms=now_ms,
                            blocked_legs=old_blocked_legs,
                        )
                await self.repo.upsert_actionable(
                    winner,
                    now_ms=now_ms,
                    wave_continuity_window_ms=max(0, int(self.thresholds.wave_continuity_window_seconds * 1000)),
                )

        winners.sort(key=lambda item: item.score, reverse=True)
        return winners

    async def evaluate_spread_opportunities(
        self,
        opportunities: list[Opportunity],
        markets: list[MarketSnapshot],
        risk_settings: RiskSettings,
        *,
        fake_scorer: FakeOpportunityScorer | None = None,
        trading_schedule: Any = None,
        now: datetime | None = None,
    ) -> list[SemiAutoSignalCandidate]:
        current = now or datetime.now(UTC)
        now_s = int(current.timestamp())
        now_ms = int(current.timestamp() * 1000)
        ignored = ignored_exchange_set(risk_settings)
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        anchor_max_age = max(30.0, float(risk_settings.stale_after_seconds))
        frozen_keys = frozenset(fake_scorer.frozen) if fake_scorer is not None else frozenset()
        th = self.thresholds
        baseline_min_vol = min(th.min_volume_24h_usdt, th.baseline_min_volume_24h_usdt)

        active_by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
        active_keys_by_symbol: dict[str, set[str]] = {}
        active_scalp_keys: set[str] = set()
        stressed_symbols: set[str] = set()
        if self.repo is not None:
            for sig in await self.repo.list_recent(active_only=True, limit=200, now_ms=now_ms):
                sym_u = str(sig["symbol"]).upper()
                st = str(sig["strategy_type"])
                active_by_group.setdefault((sym_u, st), []).append(sig)
                if st == "SPREAD_REVERSION":
                    sk = str(sig["signal_key"])
                    active_keys_by_symbol.setdefault(sym_u, set()).add(sk)
                    sig_m = sig.get("metrics") or {}
                    if sig_m.get("short_window_scalp"):
                        active_scalp_keys.add(sk)
                    inc_f4 = _finite_float(sig_m.get("expected_4h_net_funding_pct"))
                    if bool(sig_m.get("cap_mismatch_risk")) or (inc_f4 is not None and inc_f4 < -0.30):
                        stressed_symbols.add(sym_u)

        # 第一步：同步刷新 60m 溢价/资费轻记忆，前置禁所与低成交额过滤后再写 24h 基线，并粗筛候选
        self.premium_funding_memory.observe_markets(
            markets, excluded_exchanges=effective_excluded, now=current
        )
        markets_by_sym: dict[str, list[MarketSnapshot]] = {}
        for m in markets:
            markets_by_sym.setdefault(m.symbol.upper(), []).append(m)

        pre_candidates: list[
            tuple[float, str, Opportunity, BaselineStats, VenueAnchorReport, list[dict[str, Any]], float, bool, float, ArbitrageRegimeReport, dict[str, Any]]
        ] = []
        deferred_safe_peers: list[tuple[Opportunity, BaselineStats, float, float]] = []
        watch_items: list[SemiAutoSignalCandidate] = []
        coarse_blocked_keys: set[str] = set()
        coarse_blocked_legs: dict[str, list[list[str]]] = {}
        coarse_block_reasons: dict[str, str] = {}
        low_score_incumbent_scores: dict[str, float] = {}

        for opp in opportunities:
            if opp.type == OpportunityType.SS:
                continue
            if self._is_reverse_sf(opp):
                # 主动推送默认硬屏蔽反向 SF（FS 卖现货），防止无现货底仓裸奔
                continue
            if symbol_is_excluded(opp.symbol, risk_settings):
                continue
            if big_spread_is_muted(opp, risk_settings, current):
                continue
            # #T055: 归一化价格比 >= 2.0× 的未核验量级/面值异常绝不进入半自动机会队列
            if is_price_scale_anomaly(opp.buy_bid, opp.buy_ask, opp.sell_bid, opp.sell_ask)[0]:
                continue
            if venues_match_any(effective_excluded, opp.buy_exchange, opp.buy_dex, opp.buy_raw_symbol) or venues_match_any(
                effective_excluded, opp.sell_exchange, opp.sell_dex, opp.sell_raw_symbol
            ):
                continue
            if not is_opportunity_tradable(opp, current):
                continue
            if opp.identity_enforced and (
                opp.validation is None
                or not opp.validation.capabilities.strategy_alert
                or opp.validation.expires_at <= current
            ):
                continue

            vol = known_volume_24h_usdt(opp)
            route_k = baseline_route_key(
                opp.type.value,
                opp.symbol,
                opp.buy_exchange,
                opp.buy_market_type.value,
                opp.sell_exchange,
                opp.sell_market_type.value,
            )
            if vol is None or not isfinite(vol) or vol < baseline_min_vol:
                self._track_breakout(route_k, False, now_s)
                continue

            stats_before = self.baseline.stats(route_k, current_spread_pct=opp.open_spread_pct, now_s=now_s)
            self.baseline.observe(route_k, opp.open_spread_pct, now_s)

            req_vol = th.new_listing_min_volume_24h_usdt if stats_before.new_listing_no_baseline else th.min_volume_24h_usdt
            if vol < req_vol:
                self._track_breakout(route_k, False, now_s)
                continue

            min_spread = th.new_listing_min_spread_pct if stats_before.new_listing_no_baseline else th.min_spread_pct
            if not isfinite(opp.open_spread_pct) or opp.open_spread_pct < min_spread:
                self._track_breakout(route_k, False, now_s)
                continue

            # 仅 frozen_leg（静止盘口）作为无条件硬假拦截，严禁一刀切拦截 median_outlier 爆仓插针
            if self._is_frozen_leg(opp, fake_scorer):
                continue

            # 区分脉冲初发 vs 持续结构性脱锚（含口径 2C：高 P50 零资费近 4h 已闭合波峰）
            delta_p50 = stats_before.delta_from_p50_pct
            breaks_baseline = (
                stats_before.new_listing_no_baseline
                or (
                    stats_before.p90 is not None
                    and opp.open_spread_pct >= stats_before.p90
                    and delta_p50 is not None
                    and delta_p50 >= th.min_delta_from_baseline_pct
                )
            )
            opp_hourly_coarse = _finite_float(opp.net_funding_next_hourly_pct)
            if opp_hourly_coarse is None:
                opp_hourly_coarse = _finite_float(opp.net_funding_hourly_pct)
            local_wave_candidate = bool(
                self.semi_relaxed_trial_enabled
                and not breaks_baseline
                and not stats_before.new_listing_no_baseline
                and stats_before.p50 is not None
                and stats_before.p50 >= 1.0
                and opp.open_spread_pct >= 2.0
                and stats_before.recent_4h_count >= RECENT_4H_MIN_BUCKETS
                and stats_before.recent_4h_p90 is not None
                and stats_before.recent_4h_p50 is not None
                and opp.open_spread_pct >= stats_before.recent_4h_p90
                and (opp.open_spread_pct - stats_before.recent_4h_p50) >= 0.40
                and (opp_hourly_coarse is None or opp_hourly_coarse >= -0.05)
            )
            is_breakout = breaks_baseline or local_wave_candidate
            duration_s = self._track_breakout(route_k, is_breakout, now_s)
            if not is_breakout:
                # P1-5 受控安全同伴保送预留池：仅收集非新币、具真实 P50 且 delta_p50 >= 0.20% 的常规路线
                if (
                    not stats_before.new_listing_no_baseline
                    and stats_before.p50 is not None
                    and isfinite(stats_before.p50)
                    and float(opp.open_spread_pct) >= 1.0
                    and delta_p50 is not None
                    and isfinite(delta_p50)
                    and delta_p50 >= 0.20
                ):
                    deferred_safe_peers.append((opp, stats_before, vol, duration_s))
                continue

            sym_markets = markets_by_sym.get(opp.symbol.upper(), [])
            anchor = build_venue_anchor(
                sym_markets,
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
                buy_raw_symbol=opp.buy_raw_symbol,
                sell_raw_symbol=opp.sell_raw_symbol,
                buy_hl_dex=opp.buy_dex,
                sell_hl_dex=opp.sell_dex,
                now=current,
                ignored_exchanges=ignored,
                excluded_ref_exchanges=self.excluded_ref_exchanges | self.excluded_signal_exchanges,
                max_age_seconds=anchor_max_age,
                frozen_market_keys=frozen_keys,
            )
            intel_ctx = self.event_intel.get_symbol_context(
                opp.symbol,
                exchanges=(opp.buy_exchange, opp.sell_exchange),
                buy_raw_symbol=opp.buy_raw_symbol,
                sell_raw_symbol=opp.sell_raw_symbol,
                buy_hl_dex=opp.buy_dex,
                sell_hl_dex=opp.sell_dex,
                now_ms=now_ms,
            )

            flags: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags]
            if self.delisting_index is not None:
                delist_flag = self.delisting_index.build_red_flag(
                    opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=opp.buy_market_type.value,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=opp.sell_market_type.value,
                    buy_raw_symbol=opp.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    now=current,
                )
                if delist_flag is not None:
                    flags.insert(0, delist_flag)
            new_listing_flat_plateau = False
            abs_idx_diff = (
                abs(float(anchor.buy_sell_index_diff_pct))
                if (anchor.buy_sell_index_diff_pct is not None and isfinite(anchor.buy_sell_index_diff_pct))
                else None
            )
            if stats_before.new_listing_no_baseline:
                flags.append(
                    EventIntelRedFlag(
                        code="NEW_LISTING_NO_BASELINE",
                        severity="warning",
                        title="新币/缺基线",
                        detail="24h 历史样本不足 30m，已启用更严流动性与深度门槛",
                    ).to_dict()
                )
                # 新币/短基线指数孤岛（第 1 拍）与死鱼平坦高原（第 2+ 拍）冷启门禁（P1-3，防 AIUSDT 误推）
                if (
                    abs_idx_diff is not None
                    and abs_idx_diff >= 3.0
                    and opp.open_spread_pct >= 2.0
                    and abs_idx_diff >= 0.70 * opp.open_spread_pct
                ):
                    new_listing_flat_plateau = True
                    flags.append(
                        EventIntelRedFlag(
                            code=NEW_LISTING_FLAT_PLATEAU_FLAG_CODE,
                            severity="warning",
                            title="新币跨所指数孤岛",
                            detail=(
                                f"跨所指数差 {abs_idx_diff:.2f}% 占开仓价差 {opp.open_spread_pct:.2f}% 的 "
                                f"{abs_idx_diff / max(0.01, opp.open_spread_pct) * 100:.0f}%，暂压入观察"
                            ),
                        ).to_dict()
                    )
                elif (
                    stats_before.p50 is not None
                    and isfinite(stats_before.p50)
                    and stats_before.p50 >= 2.0
                    and stats_before.span_minutes >= 2.0
                    and abs(opp.open_spread_pct - stats_before.p50) < th.min_delta_from_baseline_pct
                ):
                    new_listing_flat_plateau = True
                    flags.append(
                        EventIntelRedFlag(
                            code=NEW_LISTING_FLAT_PLATEAU_FLAG_CODE,
                            severity="warning",
                            title="新币高位平坦高原",
                            detail=(
                                f"短基线 P50={stats_before.p50:.2f}%（跨度 {stats_before.span_minutes:.1f}m），"
                                f"当前价差 {opp.open_spread_pct:.2f}% 缺乏有效偏离，暂压入观察"
                            ),
                        ).to_dict()
                    )

            p50_is_structural = _structural_p50_weight(stats_before) >= 0.50
            regime_p50_anchor = (
                min(float(stats_before.p50), float(stats_before.recent_4h_p50))
                if (
                    local_wave_candidate
                    and stats_before.p50 is not None
                    and stats_before.recent_4h_p50 is not None
                )
                else stats_before.p50
            )
            regime_delta_p50 = (
                float(opp.open_spread_pct) - float(regime_p50_anchor)
                if (local_wave_candidate and regime_p50_anchor is not None)
                else stats_before.delta_from_p50_pct
            )
            regime = analyze_arb_regime(
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
                markets=sym_markets,
                opp=opp,
                baseline_p50_pct=regime_p50_anchor,
                delta_from_p50_pct=regime_delta_p50,
                strategy_type="SPREAD_REVERSION",
                memory=self.premium_funding_memory,
                funding_rule_index=self.funding_rule_index,
                excluded_exchanges=effective_excluded,
                now=current,
                denoise_instant_premium=True,
                p50_is_structural=p50_is_structural,
                trading_schedule=trading_schedule,
            )
            local_wave_ok = False
            if local_wave_candidate:
                lw_drag = min(0.0, float(regime.conservative_funding_drag_pct or 0.0))
                lw_hr = _finite_float(regime.hourly_net_funding_pct)
                lw_prem = _regime_max_abs_premium_pct(regime)
                if (
                    lw_drag >= -0.05
                    and (lw_hr is None or lw_hr >= -0.02)
                    and (lw_prem is None or lw_prem < 1.5)
                    and regime.code != "PRICED_IN_FUNDING_TRAP"
                ):
                    local_wave_ok = True
                    flags.append(
                        EventIntelRedFlag(
                            code=HIGH_P50_ZERO_FUNDING_FLAG_CODE,
                            severity="warning",
                            title="高 P50 零资费局部波峰（口径2·试跑）",
                            detail=(
                                f"24h P50={stats_before.p50:.2f}%，近4h闭合中位={stats_before.recent_4h_p50:.2f}% "
                                f"/ P90={stats_before.recent_4h_p90:.2f}%（{stats_before.recent_4h_count}桶），"
                                f"零资费逆风试跑放行"
                            ),
                        ).to_dict()
                    )
                else:
                    continue
            if regime.code == "PRICED_IN_FUNDING_TRAP":
                flags.insert(
                    0,
                    EventIntelRedFlag(
                        code=TRAP_FLAG_CODE,
                        severity="hard",
                        title="高溢价错配僵局（正反皆不宜）",
                        detail=regime.headline,
                    ).to_dict(),
                )
            else:
                if regime.cap_mismatch_risk:
                    flags.append(
                        EventIntelRedFlag(
                            code=CAP_MISMATCH_FLAG_CODE,
                            severity="warning",
                            title="封顶不对称尾险",
                            detail=(
                                regime.cap_mismatch_detail
                                or f"压力 4h 纯封顶不对称增量 {regime.cap_asymmetry_excess_4h_pct:+.2f}%"
                            ),
                        ).to_dict()
                    )
                if (
                    (regime.hourly_net_funding_pct is not None and regime.hourly_net_funding_pct <= -0.15)
                    or (regime.expected_4h_net_funding_pct is not None and regime.expected_4h_net_funding_pct <= -0.50)
                ):
                    flags.append(
                        EventIntelRedFlag(
                            code=FUNDING_MISMATCH_FLAG_CODE,
                            severity="warning",
                            title=(
                                f"资费逆风/错配 ({regime.interval_mismatch})"
                                if regime.interval_mismatch
                                else "资费逆风提醒"
                            ),
                            detail=f"折算每小时 {regime.hourly_net_funding_pct or 0.0:+.2f}%/h，未来4h预计 {regime.expected_4h_net_funding_pct or 0.0:+.2f}%",
                        ).to_dict()
                    )
                if regime.buy_leg.reset_suspected or regime.sell_leg.reset_suspected:
                    flags.append(
                        EventIntelRedFlag(
                            code=FUNDING_RESET_FLAG_CODE,
                            severity="warning",
                            title="刚过结算整点（费率重置防抖）",
                            detail="结算后瞬时归零不计顺风，已按近期有效费率/溢价保守折算",
                        ).to_dict()
                    )
            if regime.rule_change_active:
                flags.append(
                    EventIntelRedFlag(
                        code=FUNDING_RULE_CHANGE_FLAG_CODE,
                        severity="warning",
                        title="资费周期/上限切换窗口",
                        detail=(
                            regime.funding_rule_changes[0]["title"][:90]
                            if regime.funding_rule_changes
                            else "监测到结算周期跳变，注意均衡价差重定价"
                        ),
                    ).to_dict()
                )

            gate_pre = self._evaluate_route_open_gate(
                sym_markets=sym_markets,
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                buy_raw_symbol=opp.buy_raw_symbol,
                buy_ask=opp.buy_ask,
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
                sell_raw_symbol=opp.sell_raw_symbol,
                sell_bid=opp.sell_bid,
                buy_bid=opp.buy_bid,
                sell_ask=opp.sell_ask,
                buy_price_multiplier=opp.buy_price_multiplier,
                sell_price_multiplier=opp.sell_price_multiplier,
                buy_dex=opp.buy_dex,
                sell_dex=opp.sell_dex,
                regime=regime,
                now=current,
            )
            if gate_pre is not None:
                gate_flags = [*gate_pre.hard_flags(), *gate_pre.soft_warnings()]
                if gate_flags:
                    flags = _insert_open_gate_flags(flags, gate_flags)

            hard_blocked = any(f["severity"] == "hard" for f in flags)
            is_persistent_depeg = (
                duration_s > th.persistent_depeg_seconds
                or (
                    anchor.healthy_venue_count <= 2
                    and any(f["code"] in {"CORRIDOR_SUSPENDED", "DEPEG_FREEZE"} for f in flags)
                )
            )
            if is_persistent_depeg:
                flags.append(
                    EventIntelRedFlag(
                        code="PERSISTENT_STRUCTURAL_DEPEG",
                        severity="hard",
                        title="持续结构性脱锚",
                        detail=f"偏离持续 {int(duration_s)}s 未收敛，已压降避免误报",
                    ).to_dict()
                )
                hard_blocked = True

            is_fresh_impulse = (
                duration_s <= th.impulse_max_duration_seconds
                and anchor.outlier_leg in {"buy", "sell"}
                and not hard_blocked
            )
            sig_key = signal_key_for_route(
                "SPREAD_REVERSION",
                opp.type.value,
                opp.symbol,
                opp.buy_exchange,
                opp.buy_market_type.value,
                opp.sell_exchange,
                opp.sell_market_type.value,
                buy_hl_dex=opp.buy_dex,
                sell_hl_dex=opp.sell_dex,
            )
            effective_p50 = _effective_structural_p50(stats_before, regime_code=regime.code)
            effective_p50_override: float | None = None
            if local_wave_ok and stats_before.recent_4h_p50 is not None:
                effective_p50 = min(effective_p50, float(stats_before.recent_4h_p50))
                effective_p50_override = effective_p50
            est_fee = max(0.0, float(opp.open_spread_pct) - float(opp.fee_adjusted_open_pct))
            est_drag = min(0.0, float(regime.conservative_funding_drag_pct or 0.0))
            est_net_room = max(0.0, float(opp.open_spread_pct) - effective_p50) - est_fee + est_drag
            max_abs_prem = _regime_max_abs_premium_pct(regime)
            regime_bonus = 6.0 if regime.code == "PURE_SPREAD_IMPULSE" else (5.0 if regime.code == "PREMIUM_COLLAPSE_LAG" else 0.0)
            risk_penalty = _compute_structural_risk_penalty(
                funding_drag_pct=est_drag,
                max_abs_prem_pct=max_abs_prem,
                abs_index_diff_pct=abs_idx_diff,
                cap_asymmetry_excess_4h_pct=regime.cap_asymmetry_excess_4h_pct,
                symmetric_cap_neutralized=regime.symmetric_cap_neutralized,
            )
            coarse_score = round(
                min(
                    100.0,
                    max(
                        0.0,
                        _score_reversion_edge_pts(est_net_room, max_pts=55.0)
                        + (18.0 if is_fresh_impulse else 5.0)
                        + (15.0 if vol >= 2_000_000 else (8.0 if vol >= 1_000_000 else 3.0))
                        + regime_bonus
                        - risk_penalty,
                    ),
                ),
                2,
            )
            funding_exceeds_room = (
                est_net_room <= 0.0
                and not (regime.code == "PREMIUM_COLLAPSE_LAG" and stats_before.new_listing_no_baseline)
            )
            if breaks_baseline and (
                regime.code == "PRICED_IN_FUNDING_TRAP"
                or funding_exceeds_room
                or regime.cap_mismatch_risk
            ):
                stressed_symbols.add(opp.symbol.upper())
            if funding_exceeds_room:
                flags.append(
                    EventIntelRedFlag(
                        code=FUNDING_EXCEEDS_REVERSION_ROOM_FLAG_CODE,
                        severity="warning",
                        title="4h 资费击穿可回归空间",
                        detail=(
                            f"扣除结构中位({effective_p50:.2f}%)与费率({est_fee:.2f}%)后，"
                            f"4h 逆风资费({est_drag:+.2f}%)致预计净空间 {est_net_room:+.2f}% <= 0"
                        ),
                    ).to_dict()
                )

            cand_meta: dict[str, Any] = {
                "eval_track": EVAL_TRACK_TRIAL if local_wave_ok else EVAL_TRACK_STANDARD,
                "eval_track_reason": "trial_high_p50_zero_funding" if local_wave_ok else "standard",
                "short_window_scalp": False,
                "tail_60m_net_cf_pct": None,
                "scalp_window_minutes": None,
                "effective_p50_override": effective_p50_override,
                "recent_4h_p50_pct": stats_before.recent_4h_p50 if local_wave_ok else None,
                "recent_4h_p90_pct": stats_before.recent_4h_p90 if local_wave_ok else None,
                "is_safe_peer_escort": False,
                "coarse_risk_penalty": risk_penalty,
            }

            base_blocked = bool(
                hard_blocked
                or intel_ctx.downgrade_to_watch
                or new_listing_flat_plateau
                or funding_exceeds_room
            )
            funding_blocks_scalp = (
                est_drag < 0.0
                and (
                    est_net_room < th.min_net_edge_pct
                    or (float(opp.open_spread_pct) - est_fee + est_drag) < th.min_net_edge_pct
                )
            )
            if base_blocked or (self.semi_relaxed_trial_enabled and funding_blocks_scalp):
                # 口径 2B：仅因 4h TRAP / 4h 逆风资费击穿门槛（无其他硬阻断）时评估结算空窗短平快通道
                other_hard_blocked = any(
                    f["severity"] == "hard" and f["code"] != TRAP_FLAG_CODE for f in flags
                )
                only_funding_blocked = (
                    (not other_hard_blocked)
                    and (not intel_ctx.downgrade_to_watch)
                    and (not new_listing_flat_plateau)
                    and (regime.code == "PRICED_IN_FUNDING_TRAP" or funding_exceeds_room or funding_blocks_scalp)
                )
                scalp_ok = False
                scalp_natural_close = False
                if self.semi_relaxed_trial_enabled and only_funding_blocked and not stats_before.new_listing_no_baseline:
                    sp_b_mkt = self._find_route_market(
                        sym_markets,
                        exchange=opp.buy_exchange,
                        market_type=opp.buy_market_type,
                        raw_symbol=opp.buy_raw_symbol,
                        hl_dex=opp.buy_dex,
                    )
                    sp_s_mkt = self._find_route_market(
                        sym_markets,
                        exchange=opp.sell_exchange,
                        market_type=opp.sell_market_type,
                        raw_symbol=opp.sell_raw_symbol,
                        hl_dex=opp.sell_dex,
                    )
                    buy_is_spot = opp.buy_market_type == MarketType.SPOT
                    sell_is_spot = opp.sell_market_type == MarketType.SPOT
                    b_iv_sc = None if buy_is_spot else (_positive_hours(opp.buy_funding_interval_hours) or _positive_hours(regime.buy_leg.interval_hours))
                    s_iv_sc = None if sell_is_spot else (_positive_hours(opp.sell_funding_interval_hours) or _positive_hours(regime.sell_leg.interval_hours))
                    b_next_sc = None if buy_is_spot else _advance_future_settlement(
                        regime.buy_leg.next_settlement_time or _parse_utc_datetime(opp.funding_next_time_buy),
                        b_iv_sc,
                        current,
                    )
                    s_next_sc = None if sell_is_spot else _advance_future_settlement(
                        regime.sell_leg.next_settlement_time or _parse_utc_datetime(opp.funding_next_time_sell),
                        s_iv_sc,
                        current,
                    )
                    future_times_ok = (buy_is_spot or b_next_sc is not None) and (sell_is_spot or s_next_sc is not None)
                    _nt_sc, next_settle_mins_sc, _im_sc, _bs_sc, _ss_sc = _compute_immediate_settlement_snapshot(
                        buy_is_spot=buy_is_spot,
                        sell_is_spot=sell_is_spot,
                        buy_rate_pct=None,
                        sell_rate_pct=None,
                        buy_next_time=b_next_sc,
                        sell_next_time=s_next_sc,
                        buy_interval_hours=b_iv_sc,
                        sell_interval_hours=s_iv_sc,
                        now=current,
                    )
                    min_win_req = 10.0 if sig_key in active_scalp_keys else 20.0
                    if sig_key in active_scalp_keys and next_settle_mins_sc is not None and next_settle_mins_sc < 10.0:
                        scalp_natural_close = True
                    scalp_net_room_coarse = max(0.0, float(opp.open_spread_pct) - effective_p50) - est_fee
                    if (
                        future_times_ok
                        and next_settle_mins_sc is not None
                        and next_settle_mins_sc >= min_win_req
                        and float(opp.open_spread_pct) >= 2.0
                        and float(opp.open_spread_pct) > effective_p50
                        and scalp_net_room_coarse >= 0.80
                        and regime.interval_transition_signal != "INTERVAL_ACCEL_HEADWIND"
                        and not _is_short_window_cap_mismatch(regime)
                        and sp_b_mkt is not None
                        and sp_s_mkt is not None
                    ):
                        sp_tr_map = self._get_symbol_transitions(
                            sym_markets, trading_schedule=trading_schedule, now=current
                        )
                        sp_b_tr = self._lookup_leg_transition(sp_tr_map, sp_b_mkt)
                        sp_s_tr = self._lookup_leg_transition(sp_tr_map, sp_s_mkt)
                        g_b_sc, g_s_sc = self._apply_funding_reset_guard_to_pair(sp_b_mkt, sp_s_mkt, regime)
                        tail_60m_cf = _compute_short_window_tail_60m(
                            g_b_sc,
                            g_s_sc,
                            sym_markets,
                            sp_b_tr,
                            sp_s_tr,
                            trading_schedule=trading_schedule,
                            now=current,
                        )
                        if (
                            tail_60m_cf is not None
                            and tail_60m_cf >= -1.00
                            and (float(opp.open_spread_pct) - est_fee + tail_60m_cf) >= 0.50
                        ):
                            scalp_ok = True
                            flags = [
                                f for f in flags if not (isinstance(f, dict) and f.get("code") == TRAP_FLAG_CODE)
                            ]
                            flags.insert(
                                0,
                                EventIntelRedFlag(
                                    code=SHORT_WINDOW_SCALP_FLAG_CODE,
                                    severity="warning",
                                    title="结算空窗短平快（口径2·试跑）",
                                    detail=(
                                        f"距下次结算 {next_settle_mins_sc:.0f}m，零息净空间 {scalp_net_room_coarse:+.2f}%，"
                                        f"60m尾险 {tail_60m_cf:+.2f}%（剩<10m 自动撤旧）"
                                    ),
                                ).to_dict(),
                            )
                            scalp_drag_pen = min(18.0, abs(min(0.0, float(est_drag))) * 8.0)
                            scalp_prem_pen = (
                                max(0.0, min(8.0, (float(max_abs_prem) - 1.5) * 1.6))
                                if (max_abs_prem is not None and isfinite(max_abs_prem))
                                else 0.0
                            )
                            scalp_idx_pen = (
                                max(0.0, min(12.0, (float(abs_idx_diff) - 0.8) * 1.2))
                                if (abs_idx_diff is not None and isfinite(abs_idx_diff))
                                else 0.0
                            )
                            scalp_pen = min(38.0, 12.0 + 0.5 * scalp_drag_pen + scalp_prem_pen + scalp_idx_pen)
                            coarse_score = round(
                                min(
                                    100.0,
                                    max(
                                        0.0,
                                        _score_reversion_edge_pts(scalp_net_room_coarse, max_pts=55.0)
                                        + (18.0 if is_fresh_impulse else 5.0)
                                        + (15.0 if vol >= 2_000_000 else (8.0 if vol >= 1_000_000 else 3.0))
                                        - scalp_pen,
                                    ),
                                ),
                                2,
                            )
                            cand_meta = {
                                **cand_meta,
                                "eval_track": EVAL_TRACK_TRIAL,
                                "eval_track_reason": "trial_short_window_scalp",
                                "short_window_scalp": True,
                                "tail_60m_net_cf_pct": tail_60m_cf,
                                "scalp_window_minutes": next_settle_mins_sc,
                            }

                if not scalp_ok and base_blocked:
                    if sig_key in active_keys_by_symbol.get(opp.symbol.upper(), set()) and (
                        regime.code == "PRICED_IN_FUNDING_TRAP" or funding_exceeds_room
                    ):
                        if scalp_natural_close:
                            coarse_blocked_keys.add(sig_key)
                            coarse_block_reasons[sig_key] = "结算空窗剩余不足 10m，自然关窗撤旧"
                        else:
                            hw_legs = _funding_headwind_blocked_legs(
                                regime,
                                {
                                    "buy_exchange": opp.buy_exchange,
                                    "buy_market_type": opp.buy_market_type.value,
                                    "sell_exchange": opp.sell_exchange,
                                    "sell_market_type": opp.sell_market_type.value,
                                },
                            )
                            coarse_blocked_keys.add(sig_key)
                            if hw_legs:
                                coarse_blocked_legs[sig_key] = hw_legs
                            coarse_block_reasons[sig_key] = (
                                "转入高溢价资费错配僵局"
                                if regime.code == "PRICED_IN_FUNDING_TRAP"
                                else f"资费拖累({est_drag:+.2f}%)击穿可回归空间"
                            )
                    watch_items.append(
                        self._build_spread_candidate(
                            opp,
                            tier="WATCH",
                            stats=stats_before,
                            anchor=anchor,
                            ladder=None,
                            red_flags=flags,
                            score=max(10.0, coarse_score - 40.0) if hard_blocked else coarse_score,
                            breakout_duration_s=duration_s,
                            is_fresh_impulse=is_fresh_impulse,
                            now_ms=now_ms,
                            regime=regime,
                            eval_track=cand_meta["eval_track"],
                            eval_track_reason=cand_meta["eval_track_reason"],
                            short_window_scalp=bool(cand_meta["short_window_scalp"]),
                            tail_60m_net_cf_pct=cand_meta["tail_60m_net_cf_pct"],
                            scalp_window_minutes=cand_meta["scalp_window_minutes"],
                            effective_p50_override=cand_meta["effective_p50_override"],
                            recent_4h_p50_pct=cand_meta["recent_4h_p50_pct"],
                            recent_4h_p90_pct=cand_meta["recent_4h_p90_pct"],
                        )
                    )
                    continue
            pre_candidates.append(
                (coarse_score, sig_key, opp, stats_before, anchor, flags, duration_s, is_fresh_impulse, vol, regime, cand_meta)
            )

        # 第一点五步（P1-5）：仅对 stressed_symbols 内未破 P90 的健康安全同伴执行受控保送（严禁豁免 new_listing_no_baseline）
        if stressed_symbols and deferred_safe_peers:
            existing_pre_keys = {item[1] for item in pre_candidates}
            for opp, stats_before, vol, duration_s in deferred_safe_peers:
                if opp.symbol.upper() not in stressed_symbols:
                    continue
                if stats_before.new_listing_no_baseline:
                    continue
                sig_key = signal_key_for_route(
                    "SPREAD_REVERSION",
                    opp.type.value,
                    opp.symbol,
                    opp.buy_exchange,
                    opp.buy_market_type.value,
                    opp.sell_exchange,
                    opp.sell_market_type.value,
                    buy_hl_dex=opp.buy_dex,
                    sell_hl_dex=opp.sell_dex,
                )
                if sig_key in existing_pre_keys:
                    continue
                sym_markets = markets_by_sym.get(opp.symbol.upper(), [])
                anchor = build_venue_anchor(
                    sym_markets,
                    symbol=opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=opp.buy_market_type,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=opp.sell_market_type,
                    buy_raw_symbol=opp.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    buy_hl_dex=opp.buy_dex,
                    sell_hl_dex=opp.sell_dex,
                    now=current,
                    ignored_exchanges=ignored,
                    excluded_ref_exchanges=self.excluded_ref_exchanges | self.excluded_signal_exchanges,
                    max_age_seconds=anchor_max_age,
                    frozen_market_keys=frozen_keys,
                )
                intel_ctx = self.event_intel.get_symbol_context(
                    opp.symbol,
                    exchanges=(opp.buy_exchange, opp.sell_exchange),
                    buy_raw_symbol=opp.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    buy_hl_dex=opp.buy_dex,
                    sell_hl_dex=opp.sell_dex,
                    now_ms=now_ms,
                )
                flags_sp: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags]
                if self.delisting_index is not None:
                    delist_flag = self.delisting_index.build_red_flag(
                        opp.symbol,
                        buy_exchange=opp.buy_exchange,
                        buy_market_type=opp.buy_market_type.value,
                        sell_exchange=opp.sell_exchange,
                        sell_market_type=opp.sell_market_type.value,
                        buy_raw_symbol=opp.buy_raw_symbol,
                        sell_raw_symbol=opp.sell_raw_symbol,
                        now=current,
                    )
                    if delist_flag is not None:
                        flags_sp.insert(0, delist_flag)
                regime_sp = analyze_arb_regime(
                    symbol=opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=opp.buy_market_type,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=opp.sell_market_type,
                    markets=sym_markets,
                    opp=opp,
                    baseline_p50_pct=stats_before.p50,
                    delta_from_p50_pct=stats_before.delta_from_p50_pct,
                    strategy_type="SPREAD_REVERSION",
                    memory=self.premium_funding_memory,
                    funding_rule_index=self.funding_rule_index,
                    excluded_exchanges=effective_excluded,
                    now=current,
                    denoise_instant_premium=True,
                    p50_is_structural=(_structural_p50_weight(stats_before) >= 0.50),
                    trading_schedule=trading_schedule,
                )
                if regime_sp.code == "PRICED_IN_FUNDING_TRAP" or regime_sp.cap_mismatch_risk:
                    continue
                gate_sp = self._evaluate_route_open_gate(
                    sym_markets=sym_markets,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=opp.buy_market_type,
                    buy_raw_symbol=opp.buy_raw_symbol,
                    buy_ask=opp.buy_ask,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=opp.sell_market_type,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    sell_bid=opp.sell_bid,
                    buy_bid=opp.buy_bid,
                    sell_ask=opp.sell_ask,
                    buy_price_multiplier=opp.buy_price_multiplier,
                    sell_price_multiplier=opp.sell_price_multiplier,
                    buy_dex=opp.buy_dex,
                    sell_dex=opp.sell_dex,
                    regime=regime_sp,
                    now=current,
                )
                if gate_sp is not None:
                    gate_flags_sp = [*gate_sp.hard_flags(), *gate_sp.soft_warnings()]
                    if gate_flags_sp:
                        flags_sp = _insert_open_gate_flags(flags_sp, gate_flags_sp)
                if any(f.get("severity") == "hard" for f in flags_sp) or intel_ctx.downgrade_to_watch:
                    continue
                eff_p50_sp = _effective_structural_p50(stats_before, regime_code=regime_sp.code)
                est_fee_sp = max(0.0, float(opp.open_spread_pct) - float(opp.fee_adjusted_open_pct))
                est_drag_sp = min(0.0, float(regime_sp.conservative_funding_drag_pct or 0.0))
                if abs(est_drag_sp) > 0.25:
                    continue
                if float(opp.open_spread_pct) <= eff_p50_sp + est_fee_sp + 0.25:
                    continue
                est_net_room_sp = max(0.0, float(opp.open_spread_pct) - eff_p50_sp) - est_fee_sp + est_drag_sp
                if est_net_room_sp <= 0.0:
                    continue
                abs_idx_sp = (
                    abs(float(anchor.buy_sell_index_diff_pct))
                    if (anchor.buy_sell_index_diff_pct is not None and isfinite(anchor.buy_sell_index_diff_pct))
                    else None
                )
                max_prem_sp = _regime_max_abs_premium_pct(regime_sp)
                risk_pen_sp = _compute_structural_risk_penalty(
                    funding_drag_pct=est_drag_sp,
                    max_abs_prem_pct=max_prem_sp,
                    abs_index_diff_pct=abs_idx_sp,
                    cap_asymmetry_excess_4h_pct=regime_sp.cap_asymmetry_excess_4h_pct,
                    symmetric_cap_neutralized=regime_sp.symmetric_cap_neutralized,
                )
                regime_bonus_sp = (
                    6.0 if regime_sp.code == "PURE_SPREAD_IMPULSE" else (5.0 if regime_sp.code == "PREMIUM_COLLAPSE_LAG" else 0.0)
                )
                is_fresh_sp = anchor.outlier_leg in {"buy", "sell"}
                coarse_sp = round(
                    min(
                        100.0,
                        max(
                            0.0,
                            _score_reversion_edge_pts(est_net_room_sp, max_pts=55.0)
                            + (18.0 if is_fresh_sp else 5.0)
                            + (15.0 if vol >= 2_000_000 else (8.0 if vol >= 1_000_000 else 3.0))
                            + regime_bonus_sp
                            - risk_pen_sp,
                        ),
                    ),
                    2,
                )
                cand_meta_sp: dict[str, Any] = {
                    "eval_track": EVAL_TRACK_STANDARD,
                    "eval_track_reason": "safe_peer_escort",
                    "short_window_scalp": False,
                    "tail_60m_net_cf_pct": None,
                    "scalp_window_minutes": None,
                    "effective_p50_override": None,
                    "recent_4h_p50_pct": None,
                    "recent_4h_p90_pct": None,
                    "is_safe_peer_escort": True,
                    "coarse_risk_penalty": risk_pen_sp,
                }
                existing_pre_keys.add(sig_key)
                pre_candidates.append(
                    (coarse_sp, sig_key, opp, stats_before, anchor, flags_sp, duration_s, is_fresh_sp, vol, regime_sp, cand_meta_sp)
                )

        # 第二步：同币双轨预选槽（严格维持 max_depth_checks_per_symbol=2，修复第 2 席低逆风/无封顶错配/口径 1 风格互补）
        by_sym_pre: dict[str, list[Any]] = {}
        for item in pre_candidates:
            by_sym_pre.setdefault(item[2].symbol.upper(), []).append(item)

        depth_candidates: list[Any] = []
        overflow_pre: list[Any] = []
        per_sym_cap = max(1, int(th.max_depth_checks_per_symbol))
        sym_max_coarse: dict[str, float] = {}
        for sym, items in by_sym_pre.items():
            items.sort(key=lambda x: x[0], reverse=True)
            sym_max_coarse[sym] = float(items[0][0])
            active_keys = active_keys_by_symbol.get(sym, set())
            selected: list[Any] = []
            selected_keys: set[str] = set()
            incumbent_item = next((x for x in items if x[1] in active_keys), None)
            if incumbent_item is not None:
                selected.append(incumbent_item)
                selected_keys.add(incumbent_item[1])
            elif items:
                selected.append(items[0])
                selected_keys.add(items[0][1])

            if len(selected) < per_sym_cap:
                lead = selected[0] if selected else None
                lead_needs_complement = lead is not None and (
                    abs(min(0.0, float(lead[9].conservative_funding_drag_pct or 0.0))) > 0.30
                    or bool(lead[9].cap_mismatch_risk)
                    or lead[10].get("eval_track") == EVAL_TRACK_TRIAL
                )
                if lead_needs_complement:
                    low_drag_cand = next(
                        (
                            x
                            for x in items
                            if x[1] not in selected_keys
                            and x[10].get("eval_track") != EVAL_TRACK_TRIAL
                            and not bool(x[9].cap_mismatch_risk)
                            and abs(min(0.0, float(x[9].conservative_funding_drag_pct or 0.0))) <= 0.30
                        ),
                        None,
                    )
                    if low_drag_cand is None:
                        low_drag_cand = next(
                            (
                                x
                                for x in items
                                if x[1] not in selected_keys
                                and not bool(x[9].cap_mismatch_risk)
                                and abs(min(0.0, float(x[9].conservative_funding_drag_pct or 0.0))) <= 0.30
                            ),
                            None,
                        )
                    if low_drag_cand is not None:
                        selected.append(low_drag_cand)
                        selected_keys.add(low_drag_cand[1])
            for x in items:
                if len(selected) >= per_sym_cap:
                    break
                if x[1] in selected_keys:
                    continue
                selected.append(x)
                selected_keys.add(x[1])
            depth_candidates.extend(selected)
            overflow_pre.extend(x for x in items if x[1] not in selected_keys)

        # 按 (同币最高粗排分, 是否现存 ACTIVE 路线, 单路线粗排分) 降序排列：
        # 确保同币现存活跃路线必先于挑战路线拿到 depth20 配额，防止旧路线落出跨币 Top-K 而绕过防抖被误撤。
        depth_candidates.sort(
            key=lambda item: (
                sym_max_coarse.get(item[2].symbol.upper(), float(item[0])),
                1 if item[1] in active_keys_by_symbol.get(item[2].symbol.upper(), set()) else 0,
                float(item[0]),
            ),
            reverse=True,
        )
        raw_actionable: list[SemiAutoSignalCandidate] = []
        depth_checks = 0
        escort_depth_checks = 0
        for coarse_score, _sig_key, opp, stats_before, anchor, flags, duration_s, is_fresh_impulse, vol, regime, cand_meta in depth_candidates:
            is_scalp_cand = bool(cand_meta.get("short_window_scalp"))
            is_escort_cand = bool(cand_meta.get("is_safe_peer_escort"))
            scalp_zero_funding_net: float | None = None
            scalp_exec_net_room: float | None = None
            ladder: NotionalLadderResult | None = None
            tier = "ACTIONABLE"
            final_score = coarse_score
            final_risk_penalty = _finite_float(cand_meta.get("coarse_risk_penalty")) or 0.0
            escort_quota_exhausted = is_escort_cand and escort_depth_checks >= MAX_SAFE_PEER_ESCORT_DEPTH_CHECKS_PER_ROUND
            if self.orderbook_validator is not None and (not escort_quota_exhausted) and depth_checks < th.max_depth_checks_per_round:
                depth_checks += 1
                if is_escort_cand:
                    escort_depth_checks += 1
                ladder_kwargs: dict[str, Any] = {
                    "notionals": DEFAULT_LADDER_NOTIONALS,
                    "leg_timeout_seconds": 2.0,
                }
                if is_scalp_cand:
                    ladder_kwargs["funding_edge_override_pct"] = 0.0
                elif regime.ladder_funding_override_pct is not None:
                    ladder_kwargs["funding_edge_override_pct"] = regime.ladder_funding_override_pct
                try:
                    ladder = await self.orderbook_validator.evaluate_notional_ladder(
                        opp, risk_settings, **ladder_kwargs
                    )
                except TypeError:
                    ladder_kwargs.pop("funding_edge_override_pct", None)
                    ladder = await self.orderbook_validator.evaluate_notional_ladder(
                        opp, risk_settings, **ladder_kwargs
                    )
                ref_tier = self._pick_reference_tier(ladder, th.reference_notional_usdt)
                req_cap = (
                    th.new_listing_min_positive_edge_capacity_usdt
                    if stats_before.new_listing_no_baseline
                    else th.min_positive_edge_capacity_usdt
                )
                effective_p50 = _effective_structural_p50(stats_before, regime_code=regime.code)
                if cand_meta.get("effective_p50_override") is not None:
                    effective_p50 = min(effective_p50, float(cand_meta["effective_p50_override"]))
                spread_net = None
                conservative_net = None
                reversion_net = None
                funding_drag = 0.0
                if ref_tier is not None and ref_tier.executable_open_pct is not None:
                    spread_net = (
                        ref_tier.spread_net_edge_pct
                        if ref_tier.spread_net_edge_pct is not None
                        else (ref_tier.executable_open_pct - ref_tier.cost_pct)
                    )
                    # 价差回归保守净边际：严格保持原归零扣终值资费契约不变（P0-6），另增 reversion_net 考核可回归空间
                    funding_drag = min(0.0, float(ref_tier.funding_edge_pct))
                    if regime.conservative_funding_drag_pct is not None:
                        funding_drag = min(funding_drag, float(regime.conservative_funding_drag_pct))
                    conservative_net = spread_net + funding_drag
                    reversion_net = (
                        max(0.0, float(ref_tier.executable_open_pct) - effective_p50)
                        - float(ref_tier.cost_pct)
                        + funding_drag
                    )
                    if is_scalp_cand:
                        scalp_zero_funding_net = spread_net
                        scalp_exec_net_room = (
                            max(0.0, float(ref_tier.executable_open_pct) - effective_p50)
                            - float(ref_tier.cost_pct)
                        )

                p50_floor_cmp = (
                    effective_p50
                    if cand_meta.get("effective_p50_override") is not None
                    else stats_before.p50
                )
                exec_below_or_at_p50 = (
                    not stats_before.new_listing_no_baseline
                    and regime.code != "PREMIUM_COLLAPSE_LAG"
                    and p50_floor_cmp is not None
                    and ref_tier is not None
                    and ref_tier.executable_open_pct is not None
                    and ref_tier.executable_open_pct <= p50_floor_cmp
                )

                if is_scalp_cand:
                    tail_60m_post = cand_meta.get("tail_60m_net_cf_pct")
                    scalp_post_ok = (
                        ladder.ok
                        and ref_tier is not None
                        and ref_tier.fully_filled
                        and ref_tier.executable_open_pct is not None
                        and float(ref_tier.executable_open_pct) >= 2.0
                        and float(ref_tier.executable_open_pct) > effective_p50
                        and scalp_exec_net_room is not None
                        and scalp_exec_net_room >= 0.80
                        and tail_60m_post is not None
                        and float(tail_60m_post) >= -1.00
                        and (float(ref_tier.executable_open_pct) - float(ref_tier.cost_pct) + float(tail_60m_post)) >= 0.50
                        and ladder.max_positive_edge_usdt >= req_cap
                    )
                    if not scalp_post_ok:
                        tier = "WATCH"
                    else:
                        abs_idx_diff_post = (
                            abs(float(anchor.buy_sell_index_diff_pct))
                            if (anchor.buy_sell_index_diff_pct is not None and isfinite(anchor.buy_sell_index_diff_pct))
                            else None
                        )
                        final_score = _score_spread_post_depth(
                            conservative_net_edge_pct=scalp_zero_funding_net if scalp_zero_funding_net is not None else 0.0,
                            max_positive_edge_usdt=ladder.max_positive_edge_usdt,
                            volume_24h_usdt=vol,
                            is_fresh_impulse=is_fresh_impulse,
                            delta_from_p50_pct=(float(ref_tier.executable_open_pct) - effective_p50),
                            reversion_net_edge_pct=scalp_exec_net_room,
                            funding_drag_pct=funding_drag,
                            max_abs_prem_pct=_regime_max_abs_premium_pct(regime),
                            abs_index_diff_pct=abs_idx_diff_post,
                            cap_asymmetry_excess_4h_pct=regime.cap_asymmetry_excess_4h_pct,
                            symmetric_cap_neutralized=regime.symmetric_cap_neutralized,
                            is_short_window_scalp=True,
                        )
                        final_risk_penalty = _compute_structural_risk_penalty(
                            funding_drag_pct=funding_drag,
                            max_abs_prem_pct=_regime_max_abs_premium_pct(regime),
                            abs_index_diff_pct=abs_idx_diff_post,
                            cap_asymmetry_excess_4h_pct=regime.cap_asymmetry_excess_4h_pct,
                            symmetric_cap_neutralized=regime.symmetric_cap_neutralized,
                        )
                elif (
                    not ladder.ok
                    or ref_tier is None
                    or not ref_tier.fully_filled
                    or conservative_net is None
                    or conservative_net < th.min_net_edge_pct
                    or reversion_net is None
                    or reversion_net < th.min_net_edge_pct
                    or ladder.max_positive_edge_usdt < req_cap
                    or exec_below_or_at_p50
                ):
                    tier = "WATCH"
                    if (
                        reversion_net is not None
                        and funding_drag < 0.0
                        and reversion_net <= 0.0
                    ):
                        if not any(
                            isinstance(f, dict) and f.get("code") == FUNDING_EXCEEDS_REVERSION_ROOM_FLAG_CODE
                            for f in flags
                        ):
                            flags = [
                                *flags,
                                EventIntelRedFlag(
                                    code=FUNDING_EXCEEDS_REVERSION_ROOM_FLAG_CODE,
                                    severity="warning",
                                    title="4h 资费击穿实测可回归空间",
                                    detail=(
                                        f"实测盘口扣除结构中位({effective_p50:.2f}%)与费率后，"
                                        f"4h 逆风资费({funding_drag:+.2f}%)致可回归净空间 {reversion_net:+.2f}% <= 0"
                                    ),
                                ).to_dict(),
                            ]
                        if _sig_key in active_keys_by_symbol.get(opp.symbol.upper(), set()):
                            hw_legs = _funding_headwind_blocked_legs(
                                regime,
                                {
                                    "buy_exchange": opp.buy_exchange,
                                    "buy_market_type": opp.buy_market_type.value,
                                    "sell_exchange": opp.sell_exchange,
                                    "sell_market_type": opp.sell_market_type.value,
                                },
                            )
                            coarse_blocked_keys.add(_sig_key)
                            if hw_legs:
                                coarse_blocked_legs[_sig_key] = hw_legs
                            coarse_block_reasons[_sig_key] = f"资费拖累({funding_drag:+.2f}%)击穿实测可回归空间"
                else:
                    abs_idx_diff_post = (
                        abs(float(anchor.buy_sell_index_diff_pct))
                        if (anchor.buy_sell_index_diff_pct is not None and isfinite(anchor.buy_sell_index_diff_pct))
                        else None
                    )
                    delta_post = (
                        (float(ref_tier.executable_open_pct) - effective_p50)
                        if (cand_meta.get("effective_p50_override") is not None and ref_tier is not None and ref_tier.executable_open_pct is not None)
                        else stats_before.delta_from_p50_pct
                    )
                    final_score = _score_spread_post_depth(
                        conservative_net_edge_pct=conservative_net,
                        max_positive_edge_usdt=ladder.max_positive_edge_usdt,
                        volume_24h_usdt=vol,
                        is_fresh_impulse=is_fresh_impulse,
                        delta_from_p50_pct=delta_post,
                        reversion_net_edge_pct=reversion_net,
                        funding_drag_pct=funding_drag,
                        max_abs_prem_pct=_regime_max_abs_premium_pct(regime),
                        abs_index_diff_pct=abs_idx_diff_post,
                        cap_asymmetry_excess_4h_pct=regime.cap_asymmetry_excess_4h_pct,
                        symmetric_cap_neutralized=regime.symmetric_cap_neutralized,
                    )
                    final_risk_penalty = _compute_structural_risk_penalty(
                        funding_drag_pct=funding_drag,
                        max_abs_prem_pct=_regime_max_abs_premium_pct(regime),
                        abs_index_diff_pct=abs_idx_diff_post,
                        cap_asymmetry_excess_4h_pct=regime.cap_asymmetry_excess_4h_pct,
                        symmetric_cap_neutralized=regime.symmetric_cap_neutralized,
                    )

                # Top-K 盘口复核后：用同次 depth20 顶档价 + Bybit/OKX/HL 5s LRU 权威探针二次复核开仓门禁
                if self.open_gate_index is not None and tier == "ACTIONABLE":
                    b_probe, s_probe = await self.open_gate_index.probe_route_live(
                        buy_exchange=opp.buy_exchange,
                        buy_market_type=opp.buy_market_type,
                        buy_raw_symbol=opp.buy_raw_symbol,
                        sell_exchange=opp.sell_exchange,
                        sell_market_type=opp.sell_market_type,
                        sell_raw_symbol=opp.sell_raw_symbol,
                        buy_dex=opp.buy_dex,
                        sell_dex=opp.sell_dex,
                        timeout_seconds=1.2,
                        now=current,
                    )
                    gate_post = self._evaluate_route_open_gate(
                        sym_markets=markets_by_sym.get(opp.symbol.upper(), []),
                        buy_exchange=opp.buy_exchange,
                        buy_market_type=opp.buy_market_type,
                        buy_raw_symbol=opp.buy_raw_symbol,
                        buy_ask=ladder.top_buy_ask if ladder.top_buy_ask is not None else opp.buy_ask,
                        sell_exchange=opp.sell_exchange,
                        sell_market_type=opp.sell_market_type,
                        sell_raw_symbol=opp.sell_raw_symbol,
                        sell_bid=ladder.top_sell_bid if ladder.top_sell_bid is not None else opp.sell_bid,
                        buy_bid=ladder.reverse_top_sell_bid if ladder.reverse_top_sell_bid is not None else opp.buy_bid,
                        sell_ask=ladder.reverse_top_buy_ask if ladder.reverse_top_buy_ask is not None else opp.sell_ask,
                        buy_price_multiplier=opp.buy_price_multiplier,
                        sell_price_multiplier=opp.sell_price_multiplier,
                        buy_exit_levels=ladder.buy_bids_top,
                        sell_exit_levels=ladder.sell_asks_top,
                        buy_dex=opp.buy_dex,
                        sell_dex=opp.sell_dex,
                        regime=regime,
                        buy_probe=b_probe,
                        sell_probe=s_probe,
                        now=current,
                    )
                    if gate_post is not None:
                        flags = _insert_open_gate_flags(
                            flags, [*gate_post.hard_flags(), *gate_post.soft_warnings()]
                        )
                        if gate_post.is_blocked:
                            tier = "WATCH"
            elif self.orderbook_validator is not None:
                # 超过本轮 Top-K 盘口检查配额或保送配额（<=2 席）的候选暂放 WATCH，不盲推，也绝不误撤活跃旧卡
                tier = "WATCH"

            # P0-3 / P0-4：单调平滑质量分底线（入队 >= 18.0 / 在途保活滞回 >= 14.0）；
            # LOW_QUALITY_SCORE 仅写路线级 coarse_blocked_keys，严禁写 coarse_blocked_legs 连坐健康腿！
            if tier == "ACTIONABLE":
                is_incumbent = _sig_key in active_keys_by_symbol.get(opp.symbol.upper(), set())
                req_min_score = (
                    float(th.min_active_retention_score)
                    if is_incumbent
                    else float(th.min_actionable_score)
                )
                if final_score < req_min_score:
                    tier = "WATCH"
                    flags = [
                        *flags,
                        EventIntelRedFlag(
                            code=LOW_QUALITY_SCORE_FLAG_CODE,
                            severity="warning",
                            title="综合质量分偏低",
                            detail=f"综合质量分 {final_score:.1f} < 底线 {req_min_score:.1f}，压入观察",
                        ).to_dict(),
                    ]
                    if is_incumbent:
                        coarse_blocked_keys.add(_sig_key)
                        coarse_block_reasons[_sig_key] = (
                            f"综合质量分跌破保活底线({final_score:.1f}分 < {req_min_score:.1f}分)"
                        )
                        low_score_incumbent_scores[_sig_key] = final_score

            cand = self._build_spread_candidate(
                opp,
                tier=tier,
                stats=stats_before,
                anchor=anchor,
                ladder=ladder,
                red_flags=flags,
                score=final_score,
                breakout_duration_s=duration_s,
                is_fresh_impulse=is_fresh_impulse,
                now_ms=now_ms,
                regime=regime,
                eval_track=cand_meta["eval_track"],
                eval_track_reason=cand_meta["eval_track_reason"],
                short_window_scalp=is_scalp_cand,
                scalp_zero_funding_net_pct=scalp_zero_funding_net,
                scalp_exec_net_room_pct=scalp_exec_net_room,
                tail_60m_net_cf_pct=cand_meta["tail_60m_net_cf_pct"],
                scalp_window_minutes=cand_meta["scalp_window_minutes"],
                effective_p50_override=cand_meta["effective_p50_override"],
                recent_4h_p50_pct=cand_meta["recent_4h_p50_pct"],
                recent_4h_p90_pct=cand_meta["recent_4h_p90_pct"],
                risk_penalty=final_risk_penalty,
            )
            if tier == "ACTIONABLE":
                raw_actionable.append(cand)
            else:
                watch_items.append(cand)

        for coarse_score, _sig_key, opp, stats_before, anchor, flags, duration_s, is_fresh_impulse, _vol, regime, cand_meta in overflow_pre:
            watch_items.append(
                self._build_spread_candidate(
                    opp,
                    tier="WATCH",
                    stats=stats_before,
                    anchor=anchor,
                    ladder=None,
                    red_flags=flags,
                    score=coarse_score,
                    breakout_duration_s=duration_s,
                    is_fresh_impulse=is_fresh_impulse,
                    now_ms=now_ms,
                    regime=regime,
                    eval_track=cand_meta["eval_track"],
                    eval_track_reason=cand_meta["eval_track_reason"],
                    short_window_scalp=bool(cand_meta["short_window_scalp"]),
                    tail_60m_net_cf_pct=cand_meta["tail_60m_net_cf_pct"],
                    scalp_window_minutes=cand_meta["scalp_window_minutes"],
                    effective_p50_override=cand_meta["effective_p50_override"],
                    recent_4h_p50_pct=cand_meta["recent_4h_p50_pct"],
                    recent_4h_p90_pct=cand_meta["recent_4h_p90_pct"],
                )
            )

        # 落库与覆盖 WATCH 前按最新运行时黑名单二次过滤，防止 await 期间用户刚屏蔽的信号被复活
        if self._runtime_mutes or self._runtime_muted_exchanges:
            filter_now = datetime.now(UTC)
            raw_actionable = [c for c in raw_actionable if not self._matches_runtime_mutes(c, filter_now)]
            watch_items = [c for c in watch_items if not self._matches_runtime_mutes(c, filter_now)]

        cooldown_suppressed: list[SemiAutoSignalCandidate] = []
        inc_blocked_keys, inc_blocked_legs, inc_block_reasons = await self._collect_blocked_incumbents(
            "SPREAD_REVERSION", active_by_group, markets_by_sym, now=current
        )
        if coarse_blocked_keys:
            inc_blocked_keys = inc_blocked_keys | coarse_blocked_keys
            for bk, blegs in coarse_blocked_legs.items():
                inc_blocked_legs.setdefault(bk, blegs)
            for bk, breason in coarse_block_reasons.items():
                inc_block_reasons.setdefault(bk, breason)
        actionable = await self._dedupe_and_persist_group_winners(
            "SPREAD_REVERSION",
            raw_actionable,
            active_by_group,
            now_ms=now_ms,
            suppressed_out=cooldown_suppressed,
            incumbent_blocked_keys=inc_blocked_keys,
            incumbent_blocked_legs_map=inc_blocked_legs,
            incumbent_block_reasons=inc_block_reasons,
        )
        # P0-3 在途僵尸清理：现存 ACTIVE 老卡跌破 14.0 且无新赢家接棒时，连续 confirm_ticks(3) 拍自动撤旧（blocked_legs=None）
        if self.repo is not None:
            winner_key_by_sym = {w.symbol.upper(): w.signal_key for w in actionable}
            confirm_ticks = max(1, int(th.invalidation_confirm_ticks))
            active_spread_ids: set[str] = set()
            for (sym_u, st), sigs in active_by_group.items():
                if st != "SPREAD_REVERSION":
                    continue
                for old_sig in sigs:
                    sid = str(old_sig["signal_id"])
                    skey = str(old_sig["signal_key"])
                    active_spread_ids.add(sid)
                    win_key = winner_key_by_sym.get(sym_u)
                    if win_key is not None:
                        # 自己留存或已被新赢家替换，均清零低分计数
                        self._low_score_streaks.pop(sid, None)
                        continue
                    low_val = low_score_incumbent_scores.get(skey)
                    if low_val is not None:
                        sig_ver = int(old_sig.get("source_version") or 0)
                        prev_ver, prev_cnt = self._low_score_streaks.get(sid, (-1, 0))
                        streak = (prev_cnt + 1) if prev_ver == sig_ver else 1
                        if streak >= confirm_ticks:
                            self._low_score_streaks.pop(sid, None)
                            await self.repo.mark_pending_dismiss(
                                sid,
                                status="INVALIDATED",
                                reason=(
                                    f"综合质量分恶化跌破底线（{low_val:.1f}分 < "
                                    f"{th.min_active_retention_score:.1f}分，连续 {streak} 拍）"
                                ),
                                now_ms=now_ms,
                                blocked_legs=None,
                            )
                        else:
                            self._low_score_streaks[sid] = (sig_ver, streak)
                    else:
                        self._low_score_streaks.pop(sid, None)
            if self._low_score_streaks:
                for stale_id in [sid for sid in self._low_score_streaks if sid not in active_spread_ids]:
                    self._low_score_streaks.pop(stale_id, None)
        if cooldown_suppressed:
            watch_items.extend(cooldown_suppressed)

        watch_items.sort(key=lambda item: item.score, reverse=True)
        dedup_watch: list[SemiAutoSignalCandidate] = []
        seen_watch_ids: set[str] = set()
        for item in watch_items:
            if item.signal_id in seen_watch_ids:
                continue
            seen_watch_ids.add(item.signal_id)
            dedup_watch.append(item)
            if len(dedup_watch) >= MAX_WATCH_IN_MEMORY:
                break
        self._spread_watch_queue = dedup_watch
        self._record_recent_watch(dedup_watch)
        return actionable

    @staticmethod
    def _find_route_market(
        sym_markets: list[MarketSnapshot],
        *,
        exchange: str,
        market_type: MarketType,
        raw_symbol: str | None = None,
        hl_dex: str | None = None,
    ) -> MarketSnapshot | None:
        ex_l = exchange.strip().lower()
        dex_norm = (hl_dex or "").strip().lower() or ("main" if ex_l == "hyperliquid" else None)
        raw_norm = (raw_symbol or "").strip().lower() or None
        matches: list[MarketSnapshot] = []
        for m in sym_markets:
            if m.exchange.lower() != ex_l or m.market_type != market_type:
                continue
            if dex_norm is not None:
                m_dex = (m.dex or "").strip().lower() or ("main" if ex_l == "hyperliquid" else None)
                if m_dex != dex_norm:
                    continue
            if raw_norm is not None and m.raw_symbol.strip().lower() != raw_norm:
                continue
            matches.append(m)
        return max(matches, key=_market_observed_at, default=None)

    @staticmethod
    def _apply_funding_reset_guard_to_pair(
        long_mkt: MarketSnapshot,
        short_mkt: MarketSnapshot,
        regime: ArbitrageRegimeReport,
    ) -> tuple[MarketSnapshot, MarketSnapshot]:
        guarded_long = long_mkt
        guarded_short = short_mkt
        if (regime.buy_leg.reset_suspected or regime.buy_leg.twap_ramping_suspected) and regime.buy_leg.effective_funding_rate_pct is not None:
            guarded_long = long_mkt.model_copy(
                update={
                    "funding_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                    "funding_next_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                }
            )
        if (regime.sell_leg.reset_suspected or regime.sell_leg.twap_ramping_suspected) and regime.sell_leg.effective_funding_rate_pct is not None:
            guarded_short = short_mkt.model_copy(
                update={
                    "funding_rate_pct": regime.sell_leg.effective_funding_rate_pct,
                    "funding_next_rate_pct": regime.sell_leg.effective_funding_rate_pct,
                }
            )
        return guarded_long, guarded_short

    @staticmethod
    def _build_funding_carry_live_metrics(
        cand: FundingArbitrageCandidate,
        settle_chk: ImmediateSettlementCheck,
        fc_regime: ArbitrageRegimeReport,
        current: datetime,
        *,
        buy_market: MarketSnapshot | None = None,
        sell_market: MarketSnapshot | None = None,
    ) -> tuple[dict[str, Any], float, tuple[str, ...]]:
        cons_pnl = (
            float(settle_chk.conservative_expected_pnl_pct)
            if settle_chk.conservative_expected_pnl_pct is not None
            else float(cand.expected_cycle_pnl_pct)
        )
        vol_bonus = 5.0 if (cand.volume_24h_usdt is not None and cand.volume_24h_usdt >= 2_000_000) else 0.0
        score = round(min(100.0, max(0.0, 45.0 + cons_pnl * 80.0 + vol_bonus)), 2)
        fc_buy_is_spot = cand.long_market_type == "spot"
        fc_sell_is_spot = cand.short_market_type == "spot"
        fc_buy_rate = (
            0.0
            if fc_buy_is_spot
            else (
                cand.long_next_funding_pct
                if cand.long_next_funding_pct is not None
                else (
                    cand.long_current_funding_pct
                    if cand.long_current_funding_pct is not None
                    else fc_regime.buy_leg.effective_funding_rate_pct
                )
            )
        )
        fc_sell_rate = (
            0.0
            if fc_sell_is_spot
            else (
                cand.short_next_funding_pct
                if cand.short_next_funding_pct is not None
                else (
                    cand.short_current_funding_pct
                    if cand.short_current_funding_pct is not None
                    else fc_regime.sell_leg.effective_funding_rate_pct
                )
            )
        )
        fc_buy_iv = None if fc_buy_is_spot else (
            _positive_hours(cand.long_funding_interval_hours)
            or _positive_hours(fc_regime.buy_leg.interval_hours if fc_regime.buy_leg.raw_funding_rate_pct is not None else None)
        )
        fc_sell_iv = None if fc_sell_is_spot else (
            _positive_hours(cand.short_funding_interval_hours)
            or _positive_hours(fc_regime.sell_leg.interval_hours if fc_regime.sell_leg.raw_funding_rate_pct is not None else None)
        )
        fc_buy_next_t = None if fc_buy_is_spot else _advance_future_settlement(
            fc_regime.buy_leg.next_settlement_time or _parse_utc_datetime(cand.long_next_settlement_time),
            fc_buy_iv,
            current,
        )
        fc_sell_next_t = None if fc_sell_is_spot else _advance_future_settlement(
            fc_regime.sell_leg.next_settlement_time or _parse_utc_datetime(cand.short_next_settlement_time),
            fc_sell_iv,
            current,
        )
        fc_hourly = fc_regime.hourly_net_funding_pct
        if fc_hourly is None:
            b_hr = 0.0 if fc_buy_is_spot else ((fc_buy_rate / fc_buy_iv) if (fc_buy_rate is not None and fc_buy_iv) else None)
            s_hr = 0.0 if fc_sell_is_spot else ((fc_sell_rate / fc_sell_iv) if (fc_sell_rate is not None and fc_sell_iv) else None)
            if b_hr is not None and s_hr is not None:
                fc_hourly = s_hr - b_hr
        fc_next_t = _parse_utc_datetime(settle_chk.next_settlement_time)
        fc_buy_prem = _extract_route_leg_premium_pct(
            is_spot=fc_buy_is_spot,
            regime_leg=fc_regime.buy_leg,
            opp_fallback=buy_market.premium_index_pct if buy_market is not None else None,
            side="buy",
        )
        fc_sell_prem = _extract_route_leg_premium_pct(
            is_spot=fc_sell_is_spot,
            regime_leg=fc_regime.sell_leg,
            opp_fallback=sell_market.premium_index_pct if sell_market is not None else None,
            side="sell",
        )
        fc_buy_idx: float | None = None
        if buy_market is not None:
            if fc_buy_is_spot and isfinite(buy_market.bid) and isfinite(buy_market.ask) and (buy_market.bid + buy_market.ask) > 0:
                fc_buy_idx = (buy_market.bid + buy_market.ask) / 2.0
            elif buy_market.index_price is not None and isfinite(buy_market.index_price) and buy_market.index_price > 0:
                fc_buy_idx = float(buy_market.index_price)
        fc_sell_idx: float | None = None
        if sell_market is not None:
            if fc_sell_is_spot and isfinite(sell_market.bid) and isfinite(sell_market.ask) and (sell_market.bid + sell_market.ask) > 0:
                fc_sell_idx = (sell_market.bid + sell_market.ask) / 2.0
            elif sell_market.index_price is not None and isfinite(sell_market.index_price) and sell_market.index_price > 0:
                fc_sell_idx = float(sell_market.index_price)
        fc_idx_diff = (
            round(2.0 * (fc_sell_idx - fc_buy_idx) / (fc_sell_idx + fc_buy_idx) * 100.0, 4)
            if (fc_buy_idx is not None and fc_sell_idx is not None and (fc_buy_idx + fc_sell_idx) > 0)
            else None
        )
        fc_metrics: dict[str, Any] = {
            "trigger_mode": SINGLE_CARRY_TRIGGER_MODE,
            "open_spread_pct": round(cand.entry_basis_pct, 4),
            "close_spread_pct": round(cand.exit_basis_pct, 4),
            "book_width_pct": _book_width_from_spreads(cand.entry_basis_pct, cand.exit_basis_pct),
            "buy_volume_24h_usdt": (
                round(float(buy_market.volume_24h_usdt), 2)
                if (buy_market is not None and _finite_float(buy_market.volume_24h_usdt) is not None)
                else None
            ),
            "sell_volume_24h_usdt": (
                round(float(sell_market.volume_24h_usdt), 2)
                if (sell_market is not None and _finite_float(sell_market.volume_24h_usdt) is not None)
                else None
            ),
            "buy_premium_pct": fc_buy_prem,
            "sell_premium_pct": fc_sell_prem,
            "buy_sell_index_diff_pct": fc_idx_diff,
            "net_edge_pct": round(cons_pnl, 4),
            "conservative_net_edge_pct": round(cons_pnl, 4),
            "immediate_settlement_net_cashflow_pct": settle_chk.immediate_net_cashflow_pct,
            "minutes_to_settlement": settle_chk.minutes_to_settlement,
            "next_settlement_time": fc_next_t.isoformat() if fc_next_t is not None else None,
            "next_funding_edge_pct": cand.next_funding_edge_pct,
            "long_funding_interval_hours": cand.long_funding_interval_hours,
            "short_funding_interval_hours": cand.short_funding_interval_hours,
            "buy_funding_rate_pct": round(float(fc_buy_rate), 4) if _finite_float(fc_buy_rate) is not None else None,
            "sell_funding_rate_pct": round(float(fc_sell_rate), 4) if _finite_float(fc_sell_rate) is not None else None,
            "buy_funding_interval_hours": (
                (int(round(fc_buy_iv)) if abs(fc_buy_iv - round(fc_buy_iv)) < 1e-6 else fc_buy_iv)
                if fc_buy_iv is not None
                else None
            ),
            "sell_funding_interval_hours": (
                (int(round(fc_sell_iv)) if abs(fc_sell_iv - round(fc_sell_iv)) < 1e-6 else fc_sell_iv)
                if fc_sell_iv is not None
                else None
            ),
            "buy_next_settlement_time": fc_buy_next_t.isoformat() if fc_buy_next_t is not None else None,
            "sell_next_settlement_time": fc_sell_next_t.isoformat() if fc_sell_next_t is not None else None,
            "buy_minutes_to_settlement": (
                round(max(0.0, (fc_buy_next_t - current).total_seconds() / 60.0), 1)
                if fc_buy_next_t is not None
                else None
            ),
            "sell_minutes_to_settlement": (
                round(max(0.0, (fc_sell_next_t - current).total_seconds() / 60.0), 1)
                if fc_sell_next_t is not None
                else None
            ),
            "funding_interval_mismatch": fc_regime.interval_mismatch,
            "volume_24h_usdt": cand.volume_24h_usdt,
            "depth_usdt": cand.depth_usdt,
            "regime_code": fc_regime.code,
            "regime_label": fc_regime.label,
            "direction_advice": fc_regime.direction_advice,
            "rule_change_active": fc_regime.rule_change_active,
        }
        _populate_funding_bounds_and_diff(
            fc_metrics,
            buy_is_spot=fc_buy_is_spot,
            sell_is_spot=fc_sell_is_spot,
            buy_rate=fc_buy_rate,
            sell_rate=fc_sell_rate,
            buy_cap=(
                buy_market.funding_cap_pct
                if (buy_market is not None and _finite_float(buy_market.funding_cap_pct) is not None)
                else fc_regime.buy_leg.cap_pct
            ),
            buy_floor=(
                buy_market.funding_floor_pct
                if (buy_market is not None and _finite_float(buy_market.funding_floor_pct) is not None)
                else fc_regime.buy_leg.floor_pct
            ),
            sell_cap=(
                sell_market.funding_cap_pct
                if (sell_market is not None and _finite_float(sell_market.funding_cap_pct) is not None)
                else fc_regime.sell_leg.cap_pct
            ),
            sell_floor=(
                sell_market.funding_floor_pct
                if (sell_market is not None and _finite_float(sell_market.funding_floor_pct) is not None)
                else fc_regime.sell_leg.floor_pct
            ),
        )
        unset_keys: list[str] = []
        if fc_hourly is not None and isfinite(fc_hourly):
            fc_metrics["hourly_net_funding_pct"] = round(float(fc_hourly), 4)
        else:
            unset_keys.append("hourly_net_funding_pct")
        if fc_regime.expected_4h_net_funding_pct is not None and isfinite(fc_regime.expected_4h_net_funding_pct):
            fc_metrics["expected_4h_net_funding_pct"] = round(float(fc_regime.expected_4h_net_funding_pct), 4)
        else:
            unset_keys.append("expected_4h_net_funding_pct")
        if fc_regime.buy_leg.reset_suspected:
            fc_metrics["buy_funding_reset_suspected"] = True
        else:
            unset_keys.append("buy_funding_reset_suspected")
        if fc_regime.sell_leg.reset_suspected:
            fc_metrics["sell_funding_reset_suspected"] = True
        else:
            unset_keys.append("sell_funding_reset_suspected")
        return fc_metrics, score, tuple(unset_keys)

    @staticmethod
    def _funding_metrics_need_refresh(
        existing_metrics: dict[str, Any],
        existing_score: float,
        existing_updated_at_ms: int,
        live_metrics: dict[str, Any],
        live_score: float,
        unset_keys: tuple[str, ...],
        now_ms: int,
    ) -> bool:
        """节流判定活跃 FUNDING_CARRY 指标是否值得写盘（防每 5s 写放大，同时保证关键变动即时刷新）。"""
        if now_ms - existing_updated_at_ms >= 60_000:
            return True
        if abs(float(live_score) - float(existing_score)) >= 0.5:
            return True
        numeric_deltas = (
            ("net_edge_pct", 0.01),
            ("conservative_net_edge_pct", 0.01),
            ("open_spread_pct", 0.02),
            ("buy_funding_rate_pct", 0.005),
            ("sell_funding_rate_pct", 0.005),
            ("immediate_settlement_net_cashflow_pct", 0.01),
        )
        for key, eps in numeric_deltas:
            old_v = _finite_float(existing_metrics.get(key))
            new_v = _finite_float(live_metrics.get(key))
            if (old_v is None) != (new_v is None):
                return True
            if old_v is not None and new_v is not None and abs(new_v - old_v) >= eps:
                return True
        for key in ("regime_code", "buy_funding_reset_suspected", "sell_funding_reset_suspected"):
            if existing_metrics.get(key) != live_metrics.get(key):
                return True
        for key in unset_keys:
            if key in existing_metrics:
                return True
        return False

    async def evaluate_funding_opportunities(
        self,
        markets: list[MarketSnapshot],
        risk_settings: RiskSettings,
        *,
        funding_settings: FundingArbitrageSettings | None = None,
        fee_settings: FeeSettings | None = None,
        trading_schedule: Any = None,
        now: datetime | None = None,
    ) -> list[SemiAutoSignalCandidate]:
        """复用既有 funding_arbitrage 引擎生成主动高信噪比资费机会流（主线程无损预筛 + 线程化卸载防卡循环 + 同币最优去重）。"""
        current = now or datetime.now(UTC)
        now_ms = int(current.timestamp() * 1000)
        ignored = ignored_exchange_set(risk_settings)
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        resolved_f_settings = funding_settings or FundingArbitrageSettings()
        resolved_fee_settings = fee_settings or FeeSettings()
        min_f_vol = max(0.0, float(getattr(resolved_f_settings, "min_volume_24h_usdt", 0.0) or 0.0))

        # 主线程无损预筛（禁所/黑名单/成交额不足/无合约或单所标的），大幅削减 O(N^2) 配对输入
        by_sym: dict[str, list[MarketSnapshot]] = {}
        for m in markets:
            if venues_match_any(effective_excluded, m.exchange, m.dex, m.raw_symbol):
                continue
            if symbol_is_excluded(m.symbol, risk_settings):
                continue
            if min_f_vol > 0 and (
                m.volume_24h_usdt is None or not isfinite(m.volume_24h_usdt) or m.volume_24h_usdt < min_f_vol
            ):
                continue
            by_sym.setdefault(m.symbol.upper(), []).append(m)

        filtered_markets: list[MarketSnapshot] = []
        for sym_mkts in by_sym.values():
            if len(sym_mkts) >= 2 and any(m.market_type == MarketType.FUTURE for m in sym_mkts):
                filtered_markets.extend(sym_mkts)

        if not filtered_markets:
            return []

        preview = await asyncio.to_thread(
            build_funding_arbitrage_preview,
            filtered_markets,
            settings=resolved_f_settings,
            now=current,
            trading_schedule=trading_schedule,
            fee_settings=resolved_fee_settings,
        )
        market_by_key = {
            (m.exchange.lower(), m.market_type.value, m.raw_symbol): m for m in filtered_markets
        }
        active_by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
        if self.repo is not None:
            for sig in await self.repo.list_recent(active_only=True, limit=200, now_ms=now_ms):
                active_by_group.setdefault((str(sig["symbol"]).upper(), str(sig["strategy_type"])), []).append(sig)

        raw_actionable: list[SemiAutoSignalCandidate] = []

        for cand in preview.candidates:
            if cand.decision != "ENTER":
                continue
            if POOR_REWARD_RISK_LABEL in cand.risk_labels:
                continue
            if symbol_is_excluded(cand.symbol, risk_settings):
                continue
            cand_buy_ex = cand.long_exchange.lower()
            cand_sell_ex = cand.short_exchange.lower()
            cand_buy_dex = effective_leg_hl_dex(cand_buy_ex, getattr(cand, "long_dex", None), getattr(cand, "long_raw_symbol", None))
            cand_sell_dex = effective_leg_hl_dex(cand_sell_ex, getattr(cand, "short_dex", None), getattr(cand, "short_raw_symbol", None))
            if venues_match_any(effective_excluded, cand_buy_ex, cand_buy_dex) or venues_match_any(
                effective_excluded, cand_sell_ex, cand_sell_dex
            ):
                continue
            # 无条件检查静音/永久黑名单，避免缺失 MarketSnapshot 时绕过屏蔽
            if route_is_muted(
                cand.symbol,
                cand_buy_ex,
                cand_sell_ex,
                risk_settings,
                current,
                buy_hl_dex=cand_buy_dex,
                sell_hl_dex=cand_sell_dex,
            ):
                continue
            # 默认拦截反向 SF（FS 卖现货）
            if cand.long_market_type == "future" and cand.short_market_type == "spot":
                continue

            long_mkt = market_by_key.get((cand.long_exchange.lower(), cand.long_market_type, cand.long_raw_symbol))
            short_mkt = market_by_key.get((cand.short_exchange.lower(), cand.short_market_type, cand.short_raw_symbol))
            probe_opp: Opportunity | None = None
            if long_mkt is not None and short_mkt is not None:
                mode = "SF" if cand.type == "SF" else "FF"
                probe_opp = build_directional_opportunity(
                    long_mkt,
                    short_mkt,
                    mode=mode,  # type: ignore[arg-type]
                    buy_fee_pct=0.0,
                    sell_fee_pct=0.0,
                    safety_slippage_pct=0.0,
                    validate_identity=False,
                )
                if not is_opportunity_tradable(probe_opp, current):
                    continue
                if is_price_scale_anomaly(probe_opp.buy_bid, probe_opp.buy_ask, probe_opp.sell_bid, probe_opp.sell_ask)[0]:
                    continue
                if big_spread_is_muted(probe_opp, risk_settings, current):
                    continue

            sym_mkts = by_sym.get(cand.symbol.upper(), [])
            fc_regime = analyze_arb_regime(
                symbol=cand.symbol,
                buy_exchange=cand.long_exchange,
                buy_market_type=MarketType(cand.long_market_type),
                sell_exchange=cand.short_exchange,
                sell_market_type=MarketType(cand.short_market_type),
                markets=sym_mkts,
                opp=probe_opp,
                buy_market=long_mkt,
                sell_market=short_mkt,
                strategy_type="FUNDING_CARRY",
                memory=self.premium_funding_memory,
                funding_rule_index=self.funding_rule_index,
                excluded_exchanges=effective_excluded,
                denoise_instant_premium=True,
                trading_schedule=trading_schedule,
                now=current,
            )
            if fc_regime.code == "PRICED_IN_FUNDING_TRAP":
                continue
            # 若任一腿命中整点重置防抖或周期内 TWAP 爬升保守折算，用同源评估函数按防抖有效费率重算（保证跨周期与巡检严格对齐）
            buy_guarded = fc_regime.buy_leg.reset_suspected or fc_regime.buy_leg.twap_ramping_suspected
            sell_guarded = fc_regime.sell_leg.reset_suspected or fc_regime.sell_leg.twap_ramping_suspected
            if buy_guarded or sell_guarded:
                if long_mkt is not None and short_mkt is not None:
                    guarded_long, guarded_short = self._apply_funding_reset_guard_to_pair(
                        long_mkt, short_mkt, fc_regime
                    )
                    cand = evaluate_funding_arbitrage_pair(
                        cand.type,
                        cand.symbol,
                        guarded_long,
                        guarded_short,
                        settings=resolved_f_settings,
                        now=current,
                        trading_schedule=trading_schedule,
                        fee_settings=resolved_fee_settings,
                    )
                else:
                    updates: dict[str, Any] = {}
                    new_long_next = cand.long_next_funding_pct
                    new_short_next = cand.short_next_funding_pct
                    if buy_guarded and fc_regime.buy_leg.effective_funding_rate_pct is not None:
                        new_long_next = fc_regime.buy_leg.effective_funding_rate_pct
                        updates["long_current_funding_pct"] = new_long_next
                        updates["long_next_funding_pct"] = new_long_next
                    if sell_guarded and fc_regime.sell_leg.effective_funding_rate_pct is not None:
                        new_short_next = fc_regime.sell_leg.effective_funding_rate_pct
                        updates["short_current_funding_pct"] = new_short_next
                        updates["short_next_funding_pct"] = new_short_next
                    if updates:
                        old_edge = cand.next_funding_edge_pct
                        if new_long_next is not None or new_short_next is not None:
                            new_edge = (new_short_next or 0.0) - (new_long_next or 0.0)
                            updates["next_funding_edge_pct"] = new_edge
                            if old_edge is not None and new_edge < old_edge:
                                updates["expected_cycle_pnl_pct"] = cand.expected_cycle_pnl_pct - (old_edge - new_edge)
                        cand = cand.model_copy(update=updates)
                # 防抖重算后必须复验风控门禁，阻断新触发的 BLOCKED / POOR_REWARD_RISK / ADL_RISK_BLOCKED 绕行放行
                if cand.decision != "ENTER" or POOR_REWARD_RISK_LABEL in cand.risk_labels:
                    continue

            settle_chk = compute_immediate_settlement_check(cand, current)
            if not settle_chk.ok:
                continue
            if (
                settle_chk.conservative_expected_pnl_pct is None
                or settle_chk.conservative_expected_pnl_pct < self.thresholds.funding_min_conservative_pnl_pct
            ):
                continue
            if settle_chk.minutes_to_settlement is None or not (10.0 <= settle_chk.minutes_to_settlement <= 90.0):
                continue

            buy_dex = long_mkt.dex if long_mkt else None
            sell_dex = short_mkt.dex if short_mkt else None
            intel_ctx = self.event_intel.get_symbol_context(
                cand.symbol,
                exchanges=(cand.long_exchange, cand.short_exchange),
                buy_raw_symbol=cand.long_raw_symbol,
                sell_raw_symbol=cand.short_raw_symbol,
                buy_hl_dex=buy_dex,
                sell_hl_dex=sell_dex,
                now_ms=now_ms,
            )
            flags: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags]
            if self.delisting_index is not None:
                delist_flag = self.delisting_index.build_red_flag(
                    cand.symbol,
                    buy_exchange=cand.long_exchange,
                    buy_market_type=cand.long_market_type,
                    sell_exchange=cand.short_exchange,
                    sell_market_type=cand.short_market_type,
                    buy_raw_symbol=cand.long_raw_symbol,
                    sell_raw_symbol=cand.short_raw_symbol,
                    now=current,
                )
                if delist_flag is not None:
                    flags.insert(0, delist_flag)
            if OFFHOURS_HALF_PREMIUM_TAG in cand.signal_tags:
                flags.append(
                    EventIntelRedFlag(
                        code="TRADFI_OFFHOURS_DRIFT",
                        severity="warning",
                        title="美股/TradFi 休市时段",
                        detail="当前处于 TradFi 休市半价溢价时段，注意复盘跳空与费率变化",
                    ).to_dict()
                )
            fc_buy_probe = None
            fc_sell_probe = None
            if self.open_gate_index is not None:
                fc_buy_probe, fc_sell_probe = await self.open_gate_index.probe_route_live(
                    buy_exchange=cand.long_exchange,
                    buy_market_type=cand.long_market_type,
                    buy_raw_symbol=cand.long_raw_symbol,
                    sell_exchange=cand.short_exchange,
                    sell_market_type=cand.short_market_type,
                    sell_raw_symbol=cand.short_raw_symbol,
                    buy_dex=buy_dex,
                    sell_dex=sell_dex,
                    now=current,
                )
            gate_fc = self._evaluate_route_open_gate(
                sym_markets=sym_mkts,
                buy_exchange=cand.long_exchange,
                buy_market_type=cand.long_market_type,
                buy_raw_symbol=cand.long_raw_symbol,
                buy_ask=long_mkt.ask if long_mkt is not None else None,
                sell_exchange=cand.short_exchange,
                sell_market_type=cand.short_market_type,
                sell_raw_symbol=cand.short_raw_symbol,
                sell_bid=short_mkt.bid if short_mkt is not None else None,
                buy_bid=long_mkt.bid if long_mkt is not None else None,
                sell_ask=short_mkt.ask if short_mkt is not None else None,
                buy_dex=buy_dex,
                sell_dex=sell_dex,
                buy_market=long_mkt,
                sell_market=short_mkt,
                buy_probe=fc_buy_probe,
                sell_probe=fc_sell_probe,
                regime=fc_regime,
                now=current,
            )
            if gate_fc is not None:
                gate_fc_flags = [*gate_fc.hard_flags(), *gate_fc.soft_warnings()]
                if gate_fc_flags:
                    flags = _insert_open_gate_flags(flags, gate_fc_flags)
            if any(f["severity"] == "hard" for f in flags) or intel_ctx.downgrade_to_watch:
                continue

            settle_epoch = str(int(settle_chk.next_settlement_time.timestamp()) // 3600) if settle_chk.next_settlement_time else "0"
            sig_key = signal_key_for_route(
                "FUNDING_CARRY",
                cand.type,
                cand.symbol,
                cand.long_exchange,
                cand.long_market_type,
                cand.short_exchange,
                cand.short_market_type,
                buy_hl_dex=buy_dex,
                sell_hl_dex=sell_dex,
                epoch_tag=settle_epoch,
            )
            # 资费机会在结算前 5 分钟自动过期
            expires_ms = (
                int(settle_chk.next_settlement_time.timestamp() * 1000) - 300_000
                if settle_chk.next_settlement_time
                else now_ms + 900_000
            )
            if expires_ms <= now_ms:
                continue

            fc_metrics, score, _ = self._build_funding_carry_live_metrics(
                cand,
                settle_chk,
                fc_regime,
                current,
                buy_market=long_mkt,
                sell_market=short_mkt,
            )
            signal_cand = SemiAutoSignalCandidate(
                signal_id=uuid4().hex[:16],
                signal_key=sig_key,
                strategy_type="FUNDING_CARRY",
                tier="ACTIONABLE",
                symbol=cand.symbol,
                pair_type=cand.type,
                route={
                    "symbol": cand.symbol,
                    "pair_type": cand.type,
                    "buy_exchange": cand.long_exchange,
                    "buy_market_type": cand.long_market_type,
                    "buy_raw_symbol": cand.long_raw_symbol,
                    "buy_hl_dex": buy_dex,
                    "sell_exchange": cand.short_exchange,
                    "sell_market_type": cand.short_market_type,
                    "sell_raw_symbol": cand.short_raw_symbol,
                    "sell_hl_dex": sell_dex,
                },
                metrics=fc_metrics,
                red_flags=tuple(flags),
                score=score,
                expires_at_ms=expires_ms,
                created_at_ms=now_ms,
            )
            raw_actionable.append(signal_cand)

        if self._runtime_mutes or self._runtime_muted_exchanges:
            filter_now = datetime.now(UTC)
            raw_actionable = [c for c in raw_actionable if not self._matches_runtime_mutes(c, filter_now)]

        fc_blocked_keys, fc_blocked_legs, fc_block_reasons = await self._collect_blocked_incumbents(
            "FUNDING_CARRY", active_by_group, by_sym, now=current
        )
        return await self._dedupe_and_persist_group_winners(
            "FUNDING_CARRY",
            raw_actionable,
            active_by_group,
            now_ms=now_ms,
            incumbent_blocked_keys=fc_blocked_keys,
            incumbent_blocked_legs_map=fc_blocked_legs,
            incumbent_block_reasons=fc_block_reasons,
        )

    async def evaluate_confluence_opportunities(
        self,
        opportunities: list[Opportunity],
        markets: list[MarketSnapshot],
        risk_settings: RiskSettings,
        *,
        fee_settings: FeeSettings | None = None,
        trading_schedule: Any = None,
        fake_scorer: FakeOpportunityScorer | None = None,
        now: datetime | None = None,
    ) -> list[SemiAutoSignalCandidate]:
        """双正共振（正基差垫底 + 持续顺风资费，BASIS_FUNDING_CONFLUENCE）独立 30s 评估流。

        设计约束：
        - 直接遍历内存 opportunities（禁走 build_funding_arbitrage_preview 被 >90m 截断）；
        - 仅做 FF，全量落实 6 大量化防坑 + 并发 Top-3 depth20（<= 2.0s）+ ExchangeOpenGateIndex 实时探针；
        - 写入独立 self._funding_watch_queue（不被 5s 价差槽覆写）；
        - 受单一环境变量 SEMI_CONFLUENCE_MODE（off | watch_only | active）控制。
        """
        if self.semi_confluence_mode == "off":
            self._funding_watch_queue = []
            return []

        from app.services.triage_equilibrium import (
            _notional_weights,
            _peer_index_median,
            _timeline_cumulative_cf,
            check_same_sign_cap_symmetry,
            project_leg_funding,
            simulate_funding_timeline,
        )

        current = now or datetime.now(UTC)
        now_s = int(current.timestamp())
        now_ms = int(current.timestamp() * 1000)
        th = self.thresholds
        ignored = ignored_exchange_set(risk_settings)
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        frozen_keys = frozenset(fake_scorer.frozen) if fake_scorer is not None else frozenset()
        resolved_fee_settings = fee_settings or FeeSettings()
        anchor_max_age = max(30.0, float(risk_settings.stale_after_seconds))

        markets_by_sym: dict[str, list[MarketSnapshot]] = {}
        for m in markets:
            markets_by_sym.setdefault(m.symbol.upper(), []).append(m)

        active_by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
        active_spread_syms: set[str] = set()
        active_single_carry_syms: set[str] = set()
        active_confluence_syms: set[str] = set()
        active_confluence_keys: set[str] = set()
        if self.repo is not None:
            for sig in await self.repo.list_recent(active_only=True, limit=200, now_ms=now_ms):
                sym_u = str(sig["symbol"]).upper()
                st = str(sig["strategy_type"])
                active_by_group.setdefault((sym_u, st), []).append(sig)
                if st == "SPREAD_REVERSION":
                    active_spread_syms.add(sym_u)
                elif st == "FUNDING_CARRY":
                    sig_tm = _normalize_trigger_mode(st, (sig.get("metrics") or {}).get("trigger_mode"))
                    if sig_tm == CONFLUENCE_TRIGGER_MODE:
                        active_confluence_syms.add(sym_u)
                        active_confluence_keys.add(str(sig["signal_key"]))
                    else:
                        # SINGLE_SETTLEMENT_CARRY / INTERVAL_ACCEL_ARB / INTERVAL_REVERT_ARB 优先级均高于双正共振
                        active_single_carry_syms.add(sym_u)

        def _build_confluence_cand(
            *,
            opp: Opportunity,
            tier: str,
            buy_mkt: MarketSnapshot,
            sell_mkt: MarketSnapshot,
            buy_proj: Any,
            sell_proj: Any,
            regime: ArbitrageRegimeReport,
            anchor: VenueAnchorReport,
            fwd_stats: BaselineStats,
            is_structural_high: bool,
            is_cross_stablecoin: bool,
            steady_hourly_net_pct: float,
            expected_4h_net_pct: float,
            expected_8h_net_pct: float,
            immediate_net_cashflow_pct: float,
            minutes_to_settlement: float | None,
            next_settlement_time: datetime | None,
            premium_gap_pct: float | None,
            idx_diff_pct: float | None,
            idx_amp_60m_pct: float | None,
            persist_buckets: int,
            persist_ratio: float,
            vol: float,
            ladder: NotionalLadderResult | None,
            exec_open_500_pct: float | None,
            exec_close_500_pct: float | None,
            book_width_500_pct: float,
            round_trip_taker_fee_pct: float,
            round_trip_friction_pct: float,
            breakeven_hours: float | None,
            expected_8h_net_after_friction_pct: float,
            widen_breakeven_hours: float | None,
            red_flags: list[dict[str, Any]],
            score: float,
            would_be_actionable: bool = False,
            eval_track: str = EVAL_TRACK_STANDARD,
            eval_track_reason: str = "standard",
        ) -> SemiAutoSignalCandidate:
            sig_key = signal_key_for_route(
                "FUNDING_CARRY",
                "FF",
                opp.symbol,
                opp.buy_exchange,
                opp.buy_market_type.value,
                opp.sell_exchange,
                opp.sell_market_type.value,
                buy_hl_dex=opp.buy_dex,
                sell_hl_dex=opp.sell_dex,
                epoch_tag=CONFLUENCE_EPOCH_TAG,
            )
            buy_iv = _positive_hours(buy_proj.interval_hours)
            sell_iv = _positive_hours(sell_proj.interval_hours)
            buy_rate = (
                regime.buy_leg.effective_funding_rate_pct
                if _finite_float(regime.buy_leg.effective_funding_rate_pct) is not None
                else buy_proj.projected_current_rate_pct
            )
            sell_rate = (
                regime.sell_leg.effective_funding_rate_pct
                if _finite_float(regime.sell_leg.effective_funding_rate_pct) is not None
                else sell_proj.projected_current_rate_pct
            )
            buy_next_t = _advance_future_settlement(buy_proj.next_settlement_at, buy_iv, current)
            sell_next_t = _advance_future_settlement(sell_proj.next_settlement_at, sell_iv, current)
            metrics: dict[str, Any] = {
                "trigger_mode": CONFLUENCE_TRIGGER_MODE,
                "open_spread_pct": round(opp.open_spread_pct, 4),
                "close_spread_pct": round(opp.close_spread_pct, 4),
                "executable_open_pct": round(exec_open_500_pct, 4) if exec_open_500_pct is not None else None,
                "executable_close_pct": round(exec_close_500_pct, 4) if exec_close_500_pct is not None else None,
                "book_width_500_pct": round(book_width_500_pct, 4),
                "book_width_pct": round(book_width_500_pct, 4),
                "buy_volume_24h_usdt": (
                    round(float(opp.buy_volume_24h_usdt), 2)
                    if _finite_float(opp.buy_volume_24h_usdt) is not None
                    else None
                ),
                "sell_volume_24h_usdt": (
                    round(float(opp.sell_volume_24h_usdt), 2)
                    if _finite_float(opp.sell_volume_24h_usdt) is not None
                    else None
                ),
                "round_trip_taker_fee_pct": round(round_trip_taker_fee_pct, 4),
                "round_trip_friction_pct": round(round_trip_friction_pct, 4),
                "breakeven_hours": round(breakeven_hours, 2) if (breakeven_hours is not None and isfinite(breakeven_hours)) else None,
                "conservative_net_edge_pct": round(expected_8h_net_after_friction_pct, 4),
                "net_edge_pct": round(expected_8h_net_after_friction_pct, 4),
                "expected_8h_net_after_friction_pct": round(expected_8h_net_after_friction_pct, 4),
                "steady_hourly_net_funding_pct": round(steady_hourly_net_pct, 4),
                "hourly_net_funding_pct": round(steady_hourly_net_pct, 4),
                "expected_4h_net_funding_pct": round(expected_4h_net_pct, 4),
                "expected_8h_net_funding_pct": round(expected_8h_net_pct, 4),
                "immediate_settlement_net_cashflow_pct": round(immediate_net_cashflow_pct, 5),
                "minutes_to_settlement": round(minutes_to_settlement, 1) if minutes_to_settlement is not None else None,
                "next_settlement_time": next_settlement_time.isoformat() if next_settlement_time is not None else None,
                "buy_funding_rate_pct": round(float(buy_rate), 4) if _finite_float(buy_rate) is not None else None,
                "sell_funding_rate_pct": round(float(sell_rate), 4) if _finite_float(sell_rate) is not None else None,
                "buy_funding_interval_hours": int(round(buy_iv)) if buy_iv is not None else None,
                "sell_funding_interval_hours": int(round(sell_iv)) if sell_iv is not None else None,
                "buy_next_settlement_time": buy_next_t.isoformat() if buy_next_t is not None else None,
                "sell_next_settlement_time": sell_next_t.isoformat() if sell_next_t is not None else None,
                "buy_minutes_to_settlement": (
                    round(max(0.0, (buy_next_t - current).total_seconds() / 60.0), 1)
                    if buy_next_t is not None
                    else None
                ),
                "sell_minutes_to_settlement": (
                    round(max(0.0, (sell_next_t - current).total_seconds() / 60.0), 1)
                    if sell_next_t is not None
                    else None
                ),
                "funding_interval_mismatch": regime.interval_mismatch,
                "buy_premium_pct": round(regime.buy_leg.premium_pct, 4) if _finite_float(regime.buy_leg.premium_pct) is not None else None,
                "sell_premium_pct": round(regime.sell_leg.premium_pct, 4) if _finite_float(regime.sell_leg.premium_pct) is not None else None,
                "premium_gap_pct": round(premium_gap_pct, 4) if _finite_float(premium_gap_pct) is not None else None,
                "buy_sell_index_diff_pct": round(idx_diff_pct, 4) if _finite_float(idx_diff_pct) is not None else None,
                "index_amplitude_60m_pct": round(idx_amp_60m_pct, 2) if _finite_float(idx_amp_60m_pct) is not None else None,
                "persistence_buckets": persist_buckets,
                "persistence_pass_ratio": round(persist_ratio, 3),
                "baseline_p10_pct": round(fwd_stats.p10, 4) if fwd_stats.p10 is not None else None,
                "baseline_p50_pct": round(fwd_stats.p50, 4) if fwd_stats.p50 is not None else None,
                "baseline_p90_pct": round(fwd_stats.p90, 4) if fwd_stats.p90 is not None else None,
                "baseline_structural_high_coverage": is_structural_high,
                "widen_breakeven_hours": round(widen_breakeven_hours, 2) if (widen_breakeven_hours is not None and isfinite(widen_breakeven_hours)) else None,
                "cross_stablecoin": is_cross_stablecoin,
                "max_positive_edge_usdt": ladder.max_positive_edge_usdt if ladder is not None else None,
                "min_depth_usdt": ladder.min_depth_usdt if ladder is not None else opp.min_open_depth_usdt,
                "volume_24h_usdt": vol,
                "regime_code": regime.code,
                "regime_label": regime.label,
                "direction_advice": regime.direction_advice,
                "rule_change_active": regime.rule_change_active,
                "recommended_leverage": 2,
                "opportunity_id": opp.id,
                "eval_track": eval_track,
                "eval_track_reason": eval_track_reason,
            }
            _populate_funding_bounds_and_diff(
                metrics,
                buy_is_spot=opp.buy_market_type == MarketType.SPOT,
                sell_is_spot=opp.sell_market_type == MarketType.SPOT,
                buy_rate=buy_rate,
                sell_rate=sell_rate,
                buy_cap=regime.buy_leg.cap_pct,
                buy_floor=regime.buy_leg.floor_pct,
                sell_cap=regime.sell_leg.cap_pct,
                sell_floor=regime.sell_leg.floor_pct,
            )
            if would_be_actionable:
                metrics["confluence_would_be_actionable"] = True
            sig_id = (
                watch_signal_id(
                    sig_key,
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                )
                if tier == "WATCH"
                else uuid4().hex[:16]
            )
            return SemiAutoSignalCandidate(
                signal_id=sig_id,
                signal_key=sig_key,
                strategy_type="FUNDING_CARRY",
                tier=tier,
                symbol=opp.symbol,
                pair_type="FF",
                route={
                    "symbol": opp.symbol,
                    "pair_type": "FF",
                    "buy_exchange": opp.buy_exchange,
                    "buy_market_type": opp.buy_market_type.value,
                    "buy_raw_symbol": opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    "buy_hl_dex": opp.buy_dex or buy_mkt.dex,
                    "sell_exchange": opp.sell_exchange,
                    "sell_market_type": opp.sell_market_type.value,
                    "sell_raw_symbol": opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    "sell_hl_dex": opp.sell_dex or sell_mkt.dex,
                },
                metrics=metrics,
                red_flags=tuple(red_flags),
                score=min(100.0, max(0.0, score)),
                expires_at_ms=now_ms + th.confluence_signal_ttl_seconds * 1000,
                created_at_ms=now_ms,
            )

        pre_candidates: list[dict[str, Any]] = []
        watch_items: list[SemiAutoSignalCandidate] = []

        for opp in opportunities:
            # 1) 硬前置过滤：仅 FF，且跳过禁所/黑名单/静音/非交易时段/未过身份/静止盘口
            if opp.type != OpportunityType.FF:
                continue
            if opp.buy_market_type != MarketType.FUTURE or opp.sell_market_type != MarketType.FUTURE:
                continue
            if symbol_is_excluded(opp.symbol, risk_settings):
                continue
            if big_spread_is_muted(opp, risk_settings, current):
                continue
            # #T055: 归一化价格比 >= 2.0× 的未核验量级/面值异常绝不进入半自动机会队列
            if is_price_scale_anomaly(opp.buy_bid, opp.buy_ask, opp.sell_bid, opp.sell_ask)[0]:
                continue
            if venues_match_any(effective_excluded, opp.buy_exchange, opp.buy_dex, opp.buy_raw_symbol) or venues_match_any(
                effective_excluded, opp.sell_exchange, opp.sell_dex, opp.sell_raw_symbol
            ):
                continue
            if not is_opportunity_tradable(opp, current):
                continue
            if opp.identity_enforced and (
                opp.validation is None
                or not opp.validation.capabilities.strategy_alert
                or opp.validation.expires_at <= current
            ):
                continue
            if self._is_frozen_leg(opp, fake_scorer):
                continue

            vol = known_volume_24h_usdt(opp)
            if vol is None or not isfinite(vol) or vol < th.confluence_min_volume_24h_usdt:
                continue

            sym_u = opp.symbol.upper()
            sym_markets = markets_by_sym.get(sym_u, [])
            buy_mkt = self._find_route_market(
                sym_markets,
                exchange=opp.buy_exchange,
                market_type=MarketType.FUTURE,
                raw_symbol=opp.buy_raw_symbol,
                hl_dex=opp.buy_dex,
            )
            sell_mkt = self._find_route_market(
                sym_markets,
                exchange=opp.sell_exchange,
                market_type=MarketType.FUTURE,
                raw_symbol=opp.sell_raw_symbol,
                hl_dex=opp.sell_dex,
            )
            if buy_mkt is None or sell_mkt is None:
                continue

            # 跨稳定币计价路由（如 Hyperliquid/Lighter USDC vs CEX USDT）基差垫上调 +0.15% 至 0.95%
            is_cross_stablecoin = _effective_settlement_quote(buy_mkt) != _effective_settlement_quote(sell_mkt)
            min_open_req = th.confluence_min_open_spread_pct + (
                th.confluence_cross_stablecoin_extra_open_pct if is_cross_stablecoin else 0.0
            )
            if not isfinite(opp.open_spread_pct) or opp.open_spread_pct < min_open_req:
                continue

            # 2) 纯内存稳态资费与 8h 衰减时间轴（零网络）
            w_buy, w_sell = _notional_weights(buy_mkt, sell_mkt)
            peer_med_buy = _peer_index_median(sym_markets, target_leg=buy_mkt)
            peer_med_sell = _peer_index_median(sym_markets, target_leg=sell_mkt)
            buy_proj = project_leg_funding(
                buy_mkt,
                side="long",
                now=current,
                notional_weight=w_buy,
                peer_index_median=peer_med_buy,
                trading_schedule=trading_schedule,
            )
            sell_proj = project_leg_funding(
                sell_mkt,
                side="short",
                now=current,
                notional_weight=w_sell,
                peer_index_median=peer_med_sell,
                trading_schedule=trading_schedule,
            )
            buy_iv = float(buy_proj.interval_hours or 8)
            sell_iv = float(sell_proj.interval_hours or 8)
            steady_hourly_net_pct = (-buy_proj.steady_rate_pct / buy_iv) + (sell_proj.steady_rate_pct / sell_iv)
            if not isfinite(steady_hourly_net_pct) or steady_hourly_net_pct < th.confluence_min_steady_hourly_net_pct:
                continue

            sym_tr_map = self._get_symbol_transitions(
                sym_markets, trading_schedule=trading_schedule, now=current
            )
            buy_tr = self._lookup_leg_transition(sym_tr_map, buy_mkt)
            sell_tr = self._lookup_leg_transition(sym_tr_map, sell_mkt)
            sym_cap_ok = check_same_sign_cap_symmetry(
                buy_proj,
                sell_proj,
                buy_transition=buy_tr,
                sell_transition=sell_tr,
                max_bound_pct=2.5,
            )

            timeline_8h = simulate_funding_timeline(
                buy_proj,
                sell_proj,
                buy_mkt,
                sell_mkt,
                now=current,
                horizon_hours=8,
                symmetric_common_mode_decay=sym_cap_ok,
            )
            if not timeline_8h:
                continue
            first_ev = timeline_8h[0]
            immediate_net_cashflow_pct = float(first_ev.net_cf_pct)
            minutes_to_settlement = float(first_ev.offset_minutes)
            next_settlement_time = datetime.fromtimestamp(first_ev.at_ms / 1000.0, tz=UTC)
            expected_8h_net_pct = float(timeline_8h[-1].cumulative_net_cf_pct)
            expected_4h_net_pct = float(_timeline_cumulative_cf(timeline_8h, 240.0))
            min_timeline_cum_pct = min(float(ev.cumulative_net_cf_pct) for ev in timeline_8h)

            twap_lag_pre_ok = bool(
                first_ev.buy_leg_settled
                and first_ev.sell_leg_settled
                and immediate_net_cashflow_pct >= -0.25
                and steady_hourly_net_pct >= 0.050
                and len(timeline_8h) >= 2
                and float(timeline_8h[1].net_cf_pct) > 0.0
                and min_timeline_cum_pct >= immediate_net_cashflow_pct - 0.02
                and (float(opp.open_spread_pct) + immediate_net_cashflow_pct) >= min_open_req
            )
            if immediate_net_cashflow_pct <= 0.0:
                if not (self.semi_relaxed_trial_enabled and twap_lag_pre_ok):
                    continue
            if expected_8h_net_pct < th.confluence_min_expected_8h_net_pct:
                continue
            if immediate_net_cashflow_pct > 0.0 and min_timeline_cum_pct < th.confluence_min_timeline_trough_pct:
                continue

            # 3) 24h 基线左截断感知统计与结构判别
            fwd_rk = baseline_route_key("FF", opp.symbol, opp.buy_exchange, "future", opp.sell_exchange, "future")
            rev_rk = baseline_route_key("FF", opp.symbol, opp.sell_exchange, "future", opp.buy_exchange, "future")
            fwd_stats = self.baseline.stats(fwd_rk, current_spread_pct=opp.open_spread_pct, now_s=now_s)
            rev_stats = self.baseline.stats(rev_rk, now_s=now_s)
            fwd_coverage = fwd_stats.sample_count / max(1.0, fwd_stats.span_minutes / 15.0)
            is_structural_high = (
                fwd_stats.sample_count >= th.confluence_structural_min_samples
                and fwd_coverage >= th.confluence_structural_min_coverage
                and rev_stats.sample_count <= th.confluence_structural_max_rev_samples
            )

            regime = analyze_arb_regime(
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=MarketType.FUTURE,
                sell_exchange=opp.sell_exchange,
                sell_market_type=MarketType.FUTURE,
                markets=sym_markets,
                opp=opp,
                buy_market=buy_mkt,
                sell_market=sell_mkt,
                baseline_p50_pct=fwd_stats.p50,
                delta_from_p50_pct=fwd_stats.delta_from_p50_pct,
                strategy_type="FUNDING_CARRY",
                memory=self.premium_funding_memory,
                funding_rule_index=self.funding_rule_index,
                excluded_exchanges=effective_excluded,
                buy_transition=buy_tr,
                sell_transition=sell_tr,
                denoise_instant_premium=True,
                trading_schedule=trading_schedule,
                now=current,
            )

            buy_prem = regime.buy_leg.premium_pct
            sell_prem = regime.sell_leg.premium_pct
            premium_gap_pct = (
                (float(sell_prem) - float(buy_prem))
                if (_finite_float(buy_prem) is not None and _finite_float(sell_prem) is not None)
                else None
            )
            sym_deep_safe = bool(
                sym_cap_ok
                and _finite_float(buy_prem) is not None
                and _finite_float(sell_prem) is not None
                and (float(buy_prem) * float(sell_prem) > 0.0)
                and (float(sell_prem) - float(buy_prem)) >= 0.40
            )

            # 硬底线：拒绝触顶/触底、卖腿极端付息逼空、极端绝对小时费率（sym_deep_safe 对称深负豁免）；
            # 60m 溢价较峰值回落过半（collapsing / PREMIUM_COLLAPSE_LAG）不再硬跳过，改为附风控红标照常进待判供实盘收集样本
            is_premium_collapsing = bool(
                regime.code == "PREMIUM_COLLAPSE_LAG" or regime.premium_trend == "collapsing"
            )
            if (not sym_deep_safe) and (regime.buy_leg.is_capped or regime.sell_leg.is_capped):
                continue

            buy_eff_rate = (
                regime.buy_leg.effective_funding_rate_pct
                if _finite_float(regime.buy_leg.effective_funding_rate_pct) is not None
                else buy_proj.projected_current_rate_pct
            )
            sell_eff_rate = (
                regime.sell_leg.effective_funding_rate_pct
                if _finite_float(regime.sell_leg.effective_funding_rate_pct) is not None
                else sell_proj.projected_current_rate_pct
            )
            buy_eff_hr = float(buy_eff_rate) / buy_iv
            sell_eff_hr = float(sell_eff_rate) / sell_iv
            buy_steady_hr = float(buy_proj.steady_rate_pct) / buy_iv
            sell_steady_hr = float(sell_proj.steady_rate_pct) / sell_iv
            if (not sym_deep_safe) and min(sell_eff_hr, sell_steady_hr) <= th.confluence_min_sell_hourly_rate_pct:
                continue
            if (not sym_deep_safe) and max(abs(buy_eff_hr), abs(sell_eff_hr), abs(buy_steady_hr), abs(sell_steady_hr)) > th.confluence_max_abs_leg_hourly_rate_pct:
                continue

            _rt, _rm, raw_imm_net, _rb, _rs = _compute_immediate_settlement_snapshot(
                buy_is_spot=False,
                sell_is_spot=False,
                buy_rate_pct=float(buy_eff_rate),
                sell_rate_pct=float(sell_eff_rate),
                buy_next_time=buy_proj.next_settlement_at,
                sell_next_time=sell_proj.next_settlement_at,
                buy_interval_hours=buy_iv,
                sell_interval_hours=sell_iv,
                now=current,
            )
            worst_imm = (
                min(immediate_net_cashflow_pct, float(raw_imm_net))
                if raw_imm_net is not None
                else immediate_net_cashflow_pct
            )
            is_twap_lag_trial = False
            if worst_imm <= 0.0:
                if not (
                    self.semi_relaxed_trial_enabled
                    and twap_lag_pre_ok
                    and premium_gap_pct is not None
                    and premium_gap_pct >= 0.50
                    and worst_imm >= -0.25
                    and (float(opp.open_spread_pct) + worst_imm) >= min_open_req
                ):
                    continue
                is_twap_lag_trial = True

            if is_twap_lag_trial:
                conf_eval_track = EVAL_TRACK_TRIAL
                conf_eval_reason = "trial_twap_lag_first_settle"
            elif sym_deep_safe:
                conf_eval_track = EVAL_TRACK_STANDARD
                conf_eval_reason = "sym_deep_carry"
            else:
                conf_eval_track = EVAL_TRACK_STANDARD
                conf_eval_reason = "standard"

            # 4) 跨所指数锚定、下架币、TradFi 休市半溢价、60m 振幅、无状态持续性、周期跳变、防雷与门禁
            anchor = build_venue_anchor(
                sym_markets,
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=MarketType.FUTURE,
                sell_exchange=opp.sell_exchange,
                sell_market_type=MarketType.FUTURE,
                buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                now=current,
                ignored_exchanges=ignored,
                excluded_ref_exchanges=self.excluded_ref_exchanges | self.excluded_signal_exchanges,
                max_age_seconds=anchor_max_age,
                frozen_market_keys=frozen_keys,
            )
            idx_diff_pct = anchor.buy_sell_index_diff_pct
            if (
                idx_diff_pct is None
                and _finite_float(buy_mkt.index_price) is not None
                and _finite_float(sell_mkt.index_price) is not None
                and float(buy_mkt.index_price) > 0
                and float(sell_mkt.index_price) > 0
            ):
                b_ip = float(buy_mkt.index_price)
                s_ip = float(sell_mkt.index_price)
                idx_diff_pct = 2.0 * (s_ip - b_ip) / (s_ip + b_ip) * 100.0

            intel_ctx = self.event_intel.get_symbol_context(
                opp.symbol,
                exchanges=(opp.buy_exchange, opp.sell_exchange),
                buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                now_ms=now_ms,
            )
            flags: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags]
            if sym_deep_safe:
                flags.append(
                    EventIntelRedFlag(
                        code=CONFLUENCE_SYMMETRIC_DEEP_FLAG_CODE,
                        severity="warning",
                        title="同号对称封顶深资费豁免",
                        detail=(
                            f"双腿同周期同相且实源封顶对称（<=2.5%），去噪溢价差 {premium_gap_pct:+.2f}%，"
                            f"已启用共模衰减模拟"
                        ),
                    ).to_dict()
                )
            if is_twap_lag_trial:
                flags.append(
                    EventIntelRedFlag(
                        code=CONFLUENCE_TWAP_LAG_FLAG_CODE,
                        severity="warning",
                        title="首期 TWAP 滞后暂负（口径2·试跑）",
                        detail=(
                            f"首期双腿同结预计 {worst_imm:+.3f}%，次期翻正 "
                            f"{float(timeline_8h[1].net_cf_pct):+.3f}%，8h 衰减 {expected_8h_net_pct:+.2f}%"
                        ),
                    ).to_dict()
                )
            downgrade_to_watch = bool(intel_ctx.downgrade_to_watch or any(f["severity"] == "hard" for f in flags))

            # 下架币拦截
            if self.delisting_index is not None:
                delist_flag = self.delisting_index.build_red_flag(
                    opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type="future",
                    sell_exchange=opp.sell_exchange,
                    sell_market_type="future",
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    now=current,
                )
                if delist_flag is not None:
                    flags.insert(0, delist_flag)
                    downgrade_to_watch = True

            if self.dividend_index is not None:
                def _leg_prem_iv(mkt: MarketSnapshot) -> float | None:
                    if mkt.premium_index_pct is not None and isfinite(float(mkt.premium_index_pct)):
                        return float(mkt.premium_index_pct)
                    if mkt.mark_price and mkt.index_price and mkt.index_price > 0:
                        return (float(mkt.mark_price) - float(mkt.index_price)) / float(mkt.index_price) * 100.0
                    return None

                iv_div = self.dividend_index.evaluate_route(
                    opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type="future",
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type="future",
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                    buy_premium_pct=_leg_prem_iv(buy_mkt),
                    sell_premium_pct=_leg_prem_iv(sell_mkt),
                    buy_funding_rate_pct=(float(buy_mkt.funding_rate_pct) if (buy_mkt.funding_rate_pct is not None and isfinite(float(buy_mkt.funding_rate_pct))) else None),
                    sell_funding_rate_pct=(float(sell_mkt.funding_rate_pct) if (sell_mkt.funding_rate_pct is not None and isfinite(float(sell_mkt.funding_rate_pct))) else None),
                    buy_funding_interval_hours=buy_mkt.funding_interval_hours or opp.buy_funding_interval_hours,
                    sell_funding_interval_hours=sell_mkt.funding_interval_hours or opp.sell_funding_interval_hours,
                    open_spread_pct=float(opp.open_spread_pct),
                    ref_price=sell_mkt.index_price or buy_mkt.index_price or sell_mkt.mark_price or buy_mkt.mark_price,
                    now=current,
                )
                if iv_div.triggered:
                    iv_div_flag = iv_div.to_red_flag()
                    if iv_div_flag is not None:
                        flags = [
                            iv_div_flag,
                            *[f for f in flags if not (isinstance(f, dict) and f.get("code") == "CORP_ACTION_DIVIDEND")],
                        ]
                        downgrade_to_watch = True

            # TradFi 休市半价溢价腿拦截（OFFHOURS_HALF_PREMIUM_TAG）
            is_tradfi_offhours = bool(
                buy_proj.offhours_half_premium
                or sell_proj.offhours_half_premium
                or (
                    trading_schedule is not None
                    and any(
                        resolve_binance_tradfi_regime(leg, trading_schedule, current).is_offhours_half_premium
                        for leg in (buy_mkt, sell_mkt)
                    )
                )
            )
            if is_tradfi_offhours:
                flags.append(
                    EventIntelRedFlag(
                        code=OFFHOURS_HALF_PREMIUM_TAG,
                        severity="warning",
                        title="TradFi 休市半价溢价腿",
                        detail="休市半价溢价时段不推送中线双正共振，已降级观察",
                    ).to_dict()
                )
                downgrade_to_watch = True

            # 60m 溢价较峰值回落过半：仅挂风控红标提醒，不拦截进待判与通知
            if is_premium_collapsing:
                flags.append(
                    EventIntelRedFlag(
                        code="CONFLUENCE_PREMIUM_COLLAPSING",
                        severity="warning",
                        title="60m 溢价较峰值回落过半",
                        detail="近 60m 单腿溢价较峰值回落过半（collapsing），请结合盘口与资费持续性手工研判",
                    ).to_dict()
                )

            # [P0-Q2] 跨所指数锚定分裂与真实合约溢价差：仅挂风控红标提醒，不拦截进待判与通知
            index_diverged = (
                (idx_diff_pct is not None and abs(idx_diff_pct) >= th.confluence_max_index_diff_pct)
                or premium_gap_pct is None
                or premium_gap_pct < th.confluence_min_premium_gap_pct
            )
            if index_diverged:
                idx_txt = f"{idx_diff_pct:+.2f}%" if idx_diff_pct is not None else "未知"
                prem_txt = f"{premium_gap_pct:+.2f}%" if premium_gap_pct is not None else "缺失"
                flags.append(
                    EventIntelRedFlag(
                        code="INDEX_ANCHOR_DIVERGENCE",
                        severity="warning",
                        title="跨所指数分裂/真实溢价差不足",
                        detail=f"双所指数差 {idx_txt}（参考上限 <{th.confluence_max_index_diff_pct:.2f}%），真实合约溢价差 {prem_txt}（参考 >={th.confluence_min_premium_gap_pct:.2f}%），请留意指数成分变动",
                    ).to_dict()
                )

            # [P1-Y2] 近 60m 实时结算周期跳变：仅挂风控红标提醒，不拦截进待判与通知（切后同频 INTERVAL_REVERTED_ALIGNED 豁免）
            if (
                (regime.buy_leg.interval_changed_from is not None or regime.sell_leg.interval_changed_from is not None)
                and regime.interval_transition_signal != "INTERVAL_REVERTED_ALIGNED"
            ):
                flags.append(
                    EventIntelRedFlag(
                        code=FUNDING_RULE_CHANGE_FLAG_CODE,
                        severity="warning",
                        title="近 60m 结算周期实时跳变",
                        detail="检测到合约结算周期实时切换，已附风险提醒，请结合重定价节奏手工研判",
                    ).to_dict()
                )

            # [P1-Q6] 60m 标的指数振幅 >= 12%：仅挂风控红标提醒，不拦截进待判与通知
            b_pf_key = _market_pf_key(buy_mkt.exchange, buy_mkt.market_type, opp.symbol, buy_mkt.raw_symbol, buy_mkt.dex)
            s_pf_key = _market_pf_key(sell_mkt.exchange, sell_mkt.market_type, opp.symbol, sell_mkt.raw_symbol, sell_mkt.dex)
            b_amp, _ = self.premium_funding_memory.index_amplitude_60m(
                b_pf_key, now_s=now_s, current_index_price=buy_mkt.index_price
            )
            s_amp, _ = self.premium_funding_memory.index_amplitude_60m(
                s_pf_key, now_s=now_s, current_index_price=sell_mkt.index_price
            )
            idx_amp_60m = max((a for a in (b_amp, s_amp) if a is not None), default=None)
            if idx_amp_60m is not None and idx_amp_60m >= th.confluence_max_index_amplitude_60m_pct:
                flags.append(
                    EventIntelRedFlag(
                        code="UNDERLYING_VOLATILITY_SPIKE",
                        severity="warning",
                        title="标的 60m 剧烈单边波动",
                        detail=f"近 60m 标的指数振幅 {idx_amp_60m:.1f}% >= {th.confluence_max_index_amplitude_60m_pct:.0f}%，请留意跨所独立保证金逼空与强平风险",
                    ).to_dict()
                )

            # [P1-Y1] 无状态 20~30m 桶级持续占比：仅挂风控红标提醒，不拦截进待判与通知
            persist = self.premium_funding_memory.confluence_persistence_stats(
                b_pf_key,
                s_pf_key,
                now_s=now_s,
                buy_exchange=buy_mkt.exchange,
                sell_exchange=sell_mkt.exchange,
                buy_formula_type=buy_mkt.funding_formula_type,
                sell_formula_type=sell_mkt.funding_formula_type,
                buy_cap_pct=buy_proj.cap_pct,
                buy_floor_pct=buy_proj.floor_pct,
                sell_cap_pct=sell_proj.cap_pct,
                sell_floor_pct=sell_proj.floor_pct,
                buy_interval_hours=buy_proj.interval_hours,
                sell_interval_hours=sell_proj.interval_hours,
                lookback_minutes=th.confluence_persistence_lookback_minutes,
                min_buckets=th.confluence_persistence_min_buckets,
                min_premium_gap_pct=th.confluence_min_premium_gap_pct,
                min_steady_hourly_net_pct=th.confluence_min_steady_hourly_net_pct,
                min_pass_ratio=th.confluence_persistence_min_ratio,
            )
            if not persist.ok:
                flags.append(
                    EventIntelRedFlag(
                        code="CONFLUENCE_PERSISTENCE_INSUFFICIENT",
                        severity="warning",
                        title="双正共振持续性未达标",
                        detail=persist.reason or "近 30m 有效桶数或持续达标占比不足",
                    ).to_dict()
                )

            # [P1-Q5] 结构性高覆盖下低于 24h P50：仅挂风控红标提醒，不拦截进待判与通知
            if (
                is_structural_high
                and fwd_stats.p50 is not None
                and opp.open_spread_pct < fwd_stats.p50 - th.confluence_structural_p50_tolerance_pct
            ):
                flags.append(
                    EventIntelRedFlag(
                        code="CONFLUENCE_BELOW_STRUCTURAL_P50",
                        severity="warning",
                        title="低于结构性基差中枢",
                        detail=f"当前价差 {opp.open_spread_pct:+.2f}% 低于结构性 24h P50 ({fwd_stats.p50:+.2f}%) - 0.10%",
                    ).to_dict()
                )

            # 开仓门禁预筛
            gate_pre = self._evaluate_route_open_gate(
                sym_markets=sym_markets,
                buy_exchange=opp.buy_exchange,
                buy_market_type=MarketType.FUTURE,
                buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                buy_ask=opp.buy_ask,
                sell_exchange=opp.sell_exchange,
                sell_market_type=MarketType.FUTURE,
                sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                sell_bid=opp.sell_bid,
                buy_bid=opp.buy_bid,
                sell_ask=opp.sell_ask,
                buy_price_multiplier=opp.buy_price_multiplier,
                sell_price_multiplier=opp.sell_price_multiplier,
                buy_dex=opp.buy_dex or buy_mkt.dex,
                sell_dex=opp.sell_dex or sell_mkt.dex,
                buy_market=buy_mkt,
                sell_market=sell_mkt,
                regime=regime,
                now=current,
            )
            if gate_pre is not None:
                gate_flags = [*gate_pre.hard_flags(), *gate_pre.soft_warnings()]
                if gate_flags:
                    flags = _insert_open_gate_flags(flags, gate_flags)
                if gate_pre.is_blocked:
                    downgrade_to_watch = True

            # 同币并发提示：价差脉冲与双正共振分属独立策略组，允许并行待判+通知（仅挂提醒）；
            # 同属 FUNDING_CARRY 组的高优先单期高息/周期切换仍保留优先级降级
            if sym_u in active_spread_syms:
                flags.append(
                    EventIntelRedFlag(
                        code="ACTIVE_SPREAD_REVERSION_EXISTS",
                        severity="warning",
                        title="同币已有活跃价差脉冲",
                        detail="同币已有活跃 SPREAD_REVERSION 待判信号，双正共振已并行放行供对照研判",
                    ).to_dict()
                )
            if sym_u in active_single_carry_syms:
                flags.append(
                    EventIntelRedFlag(
                        code="ACTIVE_SINGLE_CARRY_EXISTS",
                        severity="warning",
                        title="同币已有高优先单期高息",
                        detail="同币已有活跃临近结算单期高息信号，双正共振本拍降级观察",
                    ).to_dict()
                )
                downgrade_to_watch = True

            # 往返手续费与粗算盘口宽
            rt_taker_fee_pct = 2.0 * (
                _leg_fee_pct(resolved_fee_settings, buy_mkt.exchange, MarketType.FUTURE)
                + _leg_fee_pct(resolved_fee_settings, sell_mkt.exchange, MarketType.FUTURE)
            )
            coarse_book_width = max(0.0, float(opp.close_spread_pct) - float(opp.open_spread_pct))
            coarse_friction = coarse_book_width + rt_taker_fee_pct
            coarse_be_h = coarse_friction / steady_hourly_net_pct
            coarse_8h_after = expected_8h_net_pct - coarse_friction
            coarse_score = _score_confluence(
                expected_8h_net_after_friction_pct=coarse_8h_after,
                min_depth_usdt=float(opp.min_open_depth_usdt or 500.0),
                volume_24h_usdt=vol,
            )

            if downgrade_to_watch:
                watch_items.append(
                    _build_confluence_cand(
                        opp=opp,
                        tier="WATCH",
                        buy_mkt=buy_mkt,
                        sell_mkt=sell_mkt,
                        buy_proj=buy_proj,
                        sell_proj=sell_proj,
                        regime=regime,
                        anchor=anchor,
                        fwd_stats=fwd_stats,
                        is_structural_high=is_structural_high,
                        is_cross_stablecoin=is_cross_stablecoin,
                        steady_hourly_net_pct=steady_hourly_net_pct,
                        expected_4h_net_pct=expected_4h_net_pct,
                        expected_8h_net_pct=expected_8h_net_pct,
                        immediate_net_cashflow_pct=immediate_net_cashflow_pct,
                        minutes_to_settlement=minutes_to_settlement,
                        next_settlement_time=next_settlement_time,
                        premium_gap_pct=premium_gap_pct,
                        idx_diff_pct=idx_diff_pct,
                        idx_amp_60m_pct=idx_amp_60m,
                        persist_buckets=persist.valid_buckets,
                        persist_ratio=persist.pass_ratio,
                        vol=vol,
                        ladder=None,
                        exec_open_500_pct=None,
                        exec_close_500_pct=None,
                        book_width_500_pct=coarse_book_width,
                        round_trip_taker_fee_pct=rt_taker_fee_pct,
                        round_trip_friction_pct=coarse_friction,
                        breakeven_hours=coarse_be_h,
                        expected_8h_net_after_friction_pct=coarse_8h_after,
                        widen_breakeven_hours=None,
                        red_flags=flags,
                        score=max(5.0, coarse_score - 25.0),
                        eval_track=conf_eval_track,
                        eval_track_reason=conf_eval_reason,
                    )
                )
                continue

            sig_key_pre = signal_key_for_route(
                "FUNDING_CARRY",
                "FF",
                opp.symbol,
                opp.buy_exchange,
                "future",
                opp.sell_exchange,
                "future",
                buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                epoch_tag=CONFLUENCE_EPOCH_TAG,
            )
            pre_candidates.append({
                "coarse_score": coarse_score,
                "is_incumbent": sig_key_pre in active_confluence_keys,
                "opp": opp,
                "buy_mkt": buy_mkt,
                "sell_mkt": sell_mkt,
                "buy_proj": buy_proj,
                "sell_proj": sell_proj,
                "w_buy": w_buy,
                "w_sell": w_sell,
                "first_ev": first_ev,
                "raw_imm_net": raw_imm_net,
                "regime": regime,
                "anchor": anchor,
                "fwd_stats": fwd_stats,
                "is_structural_high": is_structural_high,
                "is_cross_stablecoin": is_cross_stablecoin,
                "min_open_req": min_open_req,
                "steady_hourly_net_pct": steady_hourly_net_pct,
                "expected_4h_net_pct": expected_4h_net_pct,
                "expected_8h_net_pct": expected_8h_net_pct,
                "immediate_net_cashflow_pct": immediate_net_cashflow_pct,
                "minutes_to_settlement": minutes_to_settlement,
                "next_settlement_time": next_settlement_time,
                "premium_gap_pct": premium_gap_pct,
                "idx_diff_pct": idx_diff_pct,
                "idx_amp_60m_pct": idx_amp_60m,
                "persist_buckets": persist.valid_buckets,
                "persist_ratio": persist.pass_ratio,
                "vol": vol,
                "rt_taker_fee_pct": rt_taker_fee_pct,
                "coarse_book_width": coarse_book_width,
                "coarse_friction": coarse_friction,
                "coarse_be_h": coarse_be_h,
                "coarse_8h_after": coarse_8h_after,
                "flags": flags,
                "worst_imm": worst_imm,
                "is_twap_lag_trial": is_twap_lag_trial,
                "eval_track": conf_eval_track,
                "eval_track_reason": conf_eval_reason,
            })

        # 5) 跨币公平选取 Top-3 候选并发执行 depth20 复核（总墙钟封顶 <= 2.0s，[P2-A6]）：
        # 先按 symbol 分组，每币限 1 路主代表，跨币优先保障尚无活跃共振的新币种（防单币多路或 3 个 2h 在途信号饿死新币）
        by_sym_conf: dict[str, list[dict[str, Any]]] = {}
        for item in pre_candidates:
            by_sym_conf.setdefault(item["opp"].symbol.upper(), []).append(item)

        new_sym_reps: list[dict[str, Any]] = []
        inc_sym_reps: list[dict[str, Any]] = []
        extra_routes: list[dict[str, Any]] = []
        for sym_u, sym_items in by_sym_conf.items():
            sym_items.sort(key=lambda x: float(x["coarse_score"]), reverse=True)
            if sym_u in active_confluence_syms:
                inc_item = next((x for x in sym_items if x["is_incumbent"]), None)
                primary = inc_item if inc_item is not None else sym_items[0]
                inc_sym_reps.append(primary)
                extra_routes.extend(x for x in sym_items if x is not primary)
            else:
                new_sym_reps.append(sym_items[0])
                extra_routes.extend(sym_items[1:])

        new_sym_reps.sort(key=lambda x: float(x["coarse_score"]), reverse=True)
        inc_sym_reps.sort(key=lambda x: float(x["coarse_score"]), reverse=True)
        extra_routes.sort(key=lambda x: float(x["coarse_score"]), reverse=True)
        ordered_candidates = [*new_sym_reps, *inc_sym_reps, *extra_routes]
        max_depth_checks = max(0, int(th.confluence_max_depth_checks_per_round))
        top_items = ordered_candidates[:max_depth_checks]
        overflow_items = ordered_candidates[max_depth_checks:]

        for item in overflow_items:
            watch_items.append(
                _build_confluence_cand(
                    opp=item["opp"],
                    tier="WATCH",
                    buy_mkt=item["buy_mkt"],
                    sell_mkt=item["sell_mkt"],
                    buy_proj=item["buy_proj"],
                    sell_proj=item["sell_proj"],
                    regime=item["regime"],
                    anchor=item["anchor"],
                    fwd_stats=item["fwd_stats"],
                    is_structural_high=item["is_structural_high"],
                    is_cross_stablecoin=item["is_cross_stablecoin"],
                    steady_hourly_net_pct=item["steady_hourly_net_pct"],
                    expected_4h_net_pct=item["expected_4h_net_pct"],
                    expected_8h_net_pct=item["expected_8h_net_pct"],
                    immediate_net_cashflow_pct=item["immediate_net_cashflow_pct"],
                    minutes_to_settlement=item["minutes_to_settlement"],
                    next_settlement_time=item["next_settlement_time"],
                    premium_gap_pct=item["premium_gap_pct"],
                    idx_diff_pct=item["idx_diff_pct"],
                    idx_amp_60m_pct=item["idx_amp_60m_pct"],
                    persist_buckets=item["persist_buckets"],
                    persist_ratio=item["persist_ratio"],
                    vol=item["vol"],
                    ladder=None,
                    exec_open_500_pct=None,
                    exec_close_500_pct=None,
                    book_width_500_pct=item["coarse_book_width"],
                    round_trip_taker_fee_pct=item["rt_taker_fee_pct"],
                    round_trip_friction_pct=item["coarse_friction"],
                    breakeven_hours=item["coarse_be_h"],
                    expected_8h_net_after_friction_pct=item["coarse_8h_after"],
                    widen_breakeven_hours=None,
                    red_flags=item["flags"],
                    score=item["coarse_score"],
                    eval_track=item["eval_track"],
                    eval_track_reason=item["eval_track_reason"],
                )
            )

        ladders: list[NotionalLadderResult | None] = [None] * len(top_items)
        if self.orderbook_validator is not None and top_items:
            depth_budget_s = max(0.2, float(th.confluence_depth_total_timeout_seconds))

            async def _fetch_depth_one(target_opp: Opportunity) -> NotionalLadderResult | None:
                try:
                    return await asyncio.wait_for(
                        self.orderbook_validator.evaluate_notional_ladder(  # type: ignore[union-attr]
                            target_opp,
                            risk_settings,
                            notionals=DEFAULT_LADDER_NOTIONALS,
                            leg_timeout_seconds=min(1.8, depth_budget_s),
                        ),
                        timeout=depth_budget_s,
                    )
                except Exception:  # noqa: BLE001 - 单路超时/异常降级 WATCH，绝不拖垮 30s 槽
                    return None

            gathered = await asyncio.gather(
                *(_fetch_depth_one(item["opp"]) for item in top_items),
                return_exceptions=True,
            )
            for idx, res in enumerate(gathered):
                if isinstance(res, NotionalLadderResult):
                    ladders[idx] = res

        # 6) 盘口后物理门禁复核（反向 500U 盘口宽/回本、除权垫、8h 摩擦覆盖、扩口回本与 OpenGate 实时探针）
        raw_actionable: list[SemiAutoSignalCandidate] = []
        for item, ladder in zip(top_items, ladders, strict=True):
            opp = item["opp"]
            buy_mkt = item["buy_mkt"]
            sell_mkt = item["sell_mkt"]
            buy_proj = item["buy_proj"]
            sell_proj = item["sell_proj"]
            regime = item["regime"]
            fwd_stats = item["fwd_stats"]
            flags = list(item["flags"])
            steady_hr = float(item["steady_hourly_net_pct"])
            expected_8h_net = float(item["expected_8h_net_pct"])
            imm_net = float(item["immediate_net_cashflow_pct"])
            mins_to_settle = float(item["minutes_to_settlement"])
            rt_fee = float(item["rt_taker_fee_pct"])

            passed_post_depth = True
            exec_open_500: float | None = None
            exec_close_500: float | None = None
            book_width_500 = float(item["coarse_book_width"])
            rt_friction = float(item["coarse_friction"])
            be_hours = float(item["coarse_be_h"])
            widen_be_h: float | None = None

            if self.orderbook_validator is None or ladder is None or not ladder.ok:
                passed_post_depth = False
                flags.append(
                    EventIntelRedFlag(
                        code="CONFLUENCE_DEPTH_UNAVAILABLE",
                        severity="warning",
                        title="depth20 盘口复核未就绪",
                        detail="未能完成 500U 双向深度复核，已降级观察防滑点盲推",
                    ).to_dict()
                )
            else:
                ref_tier = self._pick_reference_tier(ladder, th.reference_notional_usdt)
                if (
                    ref_tier is None
                    or not ref_tier.fully_filled
                    or ref_tier.executable_open_pct is None
                    or not isfinite(ref_tier.executable_open_pct)
                ):
                    passed_post_depth = False
                elif (
                    not ladder.reverse_fully_filled
                    or ladder.reverse_buy_vwap is None
                    or ladder.reverse_sell_vwap is None
                    or not isfinite(ladder.reverse_buy_vwap)
                    or not isfinite(ladder.reverse_sell_vwap)
                    or (ladder.reverse_buy_vwap + ladder.reverse_sell_vwap) <= 0
                ):
                    passed_post_depth = False
                    flags.append(
                        EventIntelRedFlag(
                            code="CONFLUENCE_REVERSE_DEPTH_THIN",
                            severity="warning",
                            title="反向 500U 平仓深度不足",
                            detail="反向平仓 500U 档未吃满，原位平仓滑点不可控，已降级观察",
                        ).to_dict()
                    )
                else:
                    if (
                        ref_tier.buy_vwap is not None
                        and ref_tier.sell_vwap is not None
                        and isfinite(ref_tier.buy_vwap)
                        and isfinite(ref_tier.sell_vwap)
                        and (ref_tier.buy_vwap + ref_tier.sell_vwap) > 0
                    ):
                        exec_open_500 = (
                            2.0 * (ref_tier.sell_vwap - ref_tier.buy_vwap)
                            / (ref_tier.buy_vwap + ref_tier.sell_vwap)
                            * 100.0
                        )
                    else:
                        exec_open_500 = float(ref_tier.executable_open_pct)
                    exec_close_500 = (
                        2.0 * (ladder.reverse_buy_vwap - ladder.reverse_sell_vwap)
                        / (ladder.reverse_buy_vwap + ladder.reverse_sell_vwap)
                        * 100.0
                    )
                    book_width_500 = max(0.0, exec_close_500 - exec_open_500)
                    rt_friction = book_width_500 + rt_fee
                    be_hours = rt_friction / steady_hr

                    # [P0-Q1] 500U 可执行基差、反向盘口宽与原位吃息回本时长（口径 2A 叠加扣首期基差垫校验）
                    if exec_open_500 < float(item["min_open_req"]) or (
                        item["is_twap_lag_trial"] and (exec_open_500 + float(item["worst_imm"])) < float(item["min_open_req"])
                    ):
                        passed_post_depth = False
                    elif book_width_500 > th.confluence_max_book_width_500_pct:
                        passed_post_depth = False
                        flags.append(
                            EventIntelRedFlag(
                                code="CONFLUENCE_BOOK_WIDTH_WIDE",
                                severity="warning",
                                title="500U 平仓盘口宽超限",
                                detail=f"500U 往返盘口宽 {book_width_500:.2f}% > {th.confluence_max_book_width_500_pct:.2f}%",
                            ).to_dict()
                        )
                    elif be_hours > th.confluence_max_breakeven_hours:
                        passed_post_depth = False
                        flags.append(
                            EventIntelRedFlag(
                                code="CONFLUENCE_BREAKEVEN_TOO_LONG",
                                severity="warning",
                                title="原位吃息回本时长超限",
                                detail=f"总往返摩擦 {rt_friction:.2f}% / 稳态净息 {steady_hr:+.3f}%/h = {be_hours:.1f}h > {th.confluence_max_breakeven_hours:.0f}h",
                            ).to_dict()
                        )

                    # [P1-Y2] 8h 衰减净息须 >= max(0.24%, friction_500 * 0.75)
                    req_8h_net = max(
                        th.confluence_min_expected_8h_net_pct,
                        rt_friction * th.confluence_min_expected_8h_friction_ratio,
                    )
                    if passed_post_depth and expected_8h_net < req_8h_net:
                        passed_post_depth = False
                        flags.append(
                            EventIntelRedFlag(
                                code="CONFLUENCE_8H_NET_BELOW_FRICTION",
                                severity="warning",
                                title="8h 衰减净息覆盖摩擦不足",
                                detail=f"8h 衰减净息 {expected_8h_net:+.2f}% < 门槛 {req_8h_net:.2f}%",
                            ).to_dict()
                        )

                    # [P1-Q4] <45m 临近结算除权跳水净基差垫：仅挂风控红标提醒，不拦截进待判与通知
                    if passed_post_depth and mins_to_settle < th.confluence_near_settlement_minutes:
                        fev = item["first_ev"]
                        steady_single = (
                            (float(sell_proj.steady_rate_pct) * float(item["w_sell"]) if fev.sell_leg_settled else 0.0)
                            + (-float(buy_proj.steady_rate_pct) * float(item["w_buy"]) if fev.buy_leg_settled else 0.0)
                        )
                        eff_imm_ex = max(imm_net, float(item["raw_imm_net"])) if item["raw_imm_net"] is not None else imm_net
                        ex_div_cushion = exec_open_500 - max(0.0, eff_imm_ex - steady_single)
                        if ex_div_cushion < th.confluence_min_ex_dividend_open_pct:
                            flags.append(
                                EventIntelRedFlag(
                                    code="EX_SETTLEMENT_PARITY_DROP",
                                    severity="warning",
                                    title="临近结算除权后基差垫不足",
                                    detail=f"距结算 {mins_to_settle:.0f}m，剔除一次性脉冲折现后净基差垫 {ex_div_cushion:+.2f}% < {th.confluence_min_ex_dividend_open_pct:.2f}%",
                                ).to_dict()
                            )

                    # [P1-Q5] 结构性高覆盖下扩口至 P90 吃息回本：仅挂风控红标提醒，不拦截进待判与通知
                    if item["is_structural_high"] and fwd_stats.p90 is not None:
                        widen_be_h = max(0.0, float(fwd_stats.p90) - exec_open_500) / steady_hr
                        if passed_post_depth and widen_be_h > th.confluence_structural_max_widen_breakeven_hours:
                            flags.append(
                                EventIntelRedFlag(
                                    code="CONFLUENCE_WIDEN_BREAKEVEN_LONG",
                                    severity="warning",
                                    title="扩口至 P90 吃息回本过长",
                                    detail=f"若扩口至 24h P90 ({fwd_stats.p90:+.2f}%)，吃息回本需 {widen_be_h:.1f}h > {th.confluence_structural_max_widen_breakeven_hours:.0f}h",
                                ).to_dict()
                            )

            # 实时开仓门禁二次复核
            if passed_post_depth and self.open_gate_index is not None:
                b_probe, s_probe = await self.open_gate_index.probe_route_live(
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=MarketType.FUTURE,
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=MarketType.FUTURE,
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    buy_dex=opp.buy_dex or buy_mkt.dex,
                    sell_dex=opp.sell_dex or sell_mkt.dex,
                    timeout_seconds=1.2,
                    now=current,
                )
                gate_post = self._evaluate_route_open_gate(
                    sym_markets=markets_by_sym.get(opp.symbol.upper(), []),
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=MarketType.FUTURE,
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    buy_ask=(ladder.top_buy_ask if (ladder and ladder.top_buy_ask is not None) else opp.buy_ask),
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=MarketType.FUTURE,
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    sell_bid=(ladder.top_sell_bid if (ladder and ladder.top_sell_bid is not None) else opp.sell_bid),
                    buy_bid=(ladder.reverse_top_sell_bid if (ladder and ladder.reverse_top_sell_bid is not None) else opp.buy_bid),
                    sell_ask=(ladder.reverse_top_buy_ask if (ladder and ladder.reverse_top_buy_ask is not None) else opp.sell_ask),
                    buy_price_multiplier=opp.buy_price_multiplier,
                    sell_price_multiplier=opp.sell_price_multiplier,
                    buy_exit_levels=ladder.buy_bids_top if ladder is not None else None,
                    sell_exit_levels=ladder.sell_asks_top if ladder is not None else None,
                    buy_dex=opp.buy_dex or buy_mkt.dex,
                    sell_dex=opp.sell_dex or sell_mkt.dex,
                    buy_market=buy_mkt,
                    sell_market=sell_mkt,
                    regime=regime,
                    buy_probe=b_probe,
                    sell_probe=s_probe,
                    now=current,
                )
                if gate_post is not None:
                    flags = _insert_open_gate_flags(
                        flags, [*gate_post.hard_flags(), *gate_post.soft_warnings()]
                    )
                    if gate_post.is_blocked:
                        passed_post_depth = False

            exp_8h_after_friction = expected_8h_net - rt_friction
            min_depth = float(
                (ladder.min_depth_usdt if (ladder is not None and ladder.min_depth_usdt is not None) else None)
                or opp.min_open_depth_usdt
                or 500.0
            )
            final_score = _score_confluence(
                expected_8h_net_after_friction_pct=exp_8h_after_friction,
                min_depth_usdt=min_depth,
                volume_24h_usdt=float(item["vol"]),
            )

            if passed_post_depth and self.semi_confluence_mode == "active":
                raw_actionable.append(
                    _build_confluence_cand(
                        opp=opp,
                        tier="ACTIONABLE",
                        buy_mkt=buy_mkt,
                        sell_mkt=sell_mkt,
                        buy_proj=buy_proj,
                        sell_proj=sell_proj,
                        regime=regime,
                        anchor=item["anchor"],
                        fwd_stats=fwd_stats,
                        is_structural_high=item["is_structural_high"],
                        is_cross_stablecoin=item["is_cross_stablecoin"],
                        steady_hourly_net_pct=steady_hr,
                        expected_4h_net_pct=item["expected_4h_net_pct"],
                        expected_8h_net_pct=expected_8h_net,
                        immediate_net_cashflow_pct=imm_net,
                        minutes_to_settlement=mins_to_settle,
                        next_settlement_time=item["next_settlement_time"],
                        premium_gap_pct=item["premium_gap_pct"],
                        idx_diff_pct=item["idx_diff_pct"],
                        idx_amp_60m_pct=item["idx_amp_60m_pct"],
                        persist_buckets=item["persist_buckets"],
                        persist_ratio=item["persist_ratio"],
                        vol=float(item["vol"]),
                        ladder=ladder,
                        exec_open_500_pct=exec_open_500,
                        exec_close_500_pct=exec_close_500,
                        book_width_500_pct=book_width_500,
                        round_trip_taker_fee_pct=rt_fee,
                        round_trip_friction_pct=rt_friction,
                        breakeven_hours=be_hours,
                        expected_8h_net_after_friction_pct=exp_8h_after_friction,
                        widen_breakeven_hours=widen_be_h,
                        red_flags=flags,
                        score=final_score,
                        eval_track=item["eval_track"],
                        eval_track_reason=item["eval_track_reason"],
                    )
                )
            else:
                watch_items.append(
                    _build_confluence_cand(
                        opp=opp,
                        tier="WATCH",
                        buy_mkt=buy_mkt,
                        sell_mkt=sell_mkt,
                        buy_proj=buy_proj,
                        sell_proj=sell_proj,
                        regime=regime,
                        anchor=item["anchor"],
                        fwd_stats=fwd_stats,
                        is_structural_high=item["is_structural_high"],
                        is_cross_stablecoin=item["is_cross_stablecoin"],
                        steady_hourly_net_pct=steady_hr,
                        expected_4h_net_pct=item["expected_4h_net_pct"],
                        expected_8h_net_pct=expected_8h_net,
                        immediate_net_cashflow_pct=imm_net,
                        minutes_to_settlement=mins_to_settle,
                        next_settlement_time=item["next_settlement_time"],
                        premium_gap_pct=item["premium_gap_pct"],
                        idx_diff_pct=item["idx_diff_pct"],
                        idx_amp_60m_pct=item["idx_amp_60m_pct"],
                        persist_buckets=item["persist_buckets"],
                        persist_ratio=item["persist_ratio"],
                        vol=float(item["vol"]),
                        ladder=ladder,
                        exec_open_500_pct=exec_open_500,
                        exec_close_500_pct=exec_close_500,
                        book_width_500_pct=book_width_500,
                        round_trip_taker_fee_pct=rt_fee,
                        round_trip_friction_pct=rt_friction,
                        breakeven_hours=be_hours,
                        expected_8h_net_after_friction_pct=exp_8h_after_friction,
                        widen_breakeven_hours=widen_be_h,
                        red_flags=flags,
                        score=final_score if passed_post_depth else max(5.0, final_score - 15.0),
                        would_be_actionable=passed_post_depth,
                        eval_track=item["eval_track"],
                        eval_track_reason=item["eval_track_reason"],
                    )
                )

        if self._runtime_mutes or self._runtime_muted_exchanges:
            filter_now = datetime.now(UTC)
            raw_actionable = [c for c in raw_actionable if not self._matches_runtime_mutes(c, filter_now)]
            watch_items = [c for c in watch_items if not self._matches_runtime_mutes(c, filter_now)]

        actionable: list[SemiAutoSignalCandidate] = []
        cooldown_suppressed: list[SemiAutoSignalCandidate] = []
        if raw_actionable:
            conf_blocked_keys, conf_blocked_legs, conf_block_reasons = await self._collect_blocked_incumbents(
                "FUNDING_CARRY", active_by_group, markets_by_sym, now=current
            )
            actionable = await self._dedupe_and_persist_group_winners(
                "FUNDING_CARRY",
                raw_actionable,
                active_by_group,
                now_ms=now_ms,
                suppressed_out=cooldown_suppressed,
                incumbent_blocked_keys=conf_blocked_keys,
                incumbent_blocked_legs_map=conf_blocked_legs,
                incumbent_block_reasons=conf_block_reasons,
            )
        if cooldown_suppressed:
            watch_items.extend(cooldown_suppressed)

        watch_items.sort(key=lambda item: item.score, reverse=True)
        dedup_funding_watch: list[SemiAutoSignalCandidate] = []
        seen_ids: set[str] = set()
        for item in watch_items:
            if item.signal_id in seen_ids:
                continue
            seen_ids.add(item.signal_id)
            dedup_funding_watch.append(item)
            if len(dedup_funding_watch) >= MAX_WATCH_IN_MEMORY:
                break
        self._funding_watch_queue = dedup_funding_watch
        self._record_recent_watch(dedup_funding_watch)
        return actionable

    def _get_symbol_transitions(
        self,
        sym_markets: list[MarketSnapshot],
        *,
        trading_schedule: Any = None,
        now: datetime,
    ) -> dict[tuple[str, str], LegIntervalTransitionState]:
        if (
            self.semi_interval_transition_mode == "off"
            or self.interval_transition_tracker is None
            or not self.interval_transition_tracker.enabled
        ):
            return {}
        return self.interval_transition_tracker.build_transitions_map(
            sym_markets, trading_schedule=trading_schedule, now=now
        )

    @staticmethod
    def _lookup_leg_transition(
        tr_map: dict[tuple[str, str], LegIntervalTransitionState],
        mkt: MarketSnapshot | None,
    ) -> LegIntervalTransitionState | None:
        if mkt is None or mkt.market_type != MarketType.FUTURE:
            return None
        return tr_map.get((mkt.exchange.strip().lower(), mkt.raw_symbol.strip().upper()))

    @staticmethod
    def _is_headwind_accel_transition(
        tr: LegIntervalTransitionState | None,
        *,
        side: str,
        leg_rate_pct: float | None,
    ) -> bool:
        """判断某腿是否处于临切/刚加速且属于逆风付息腿（买腿正费付息，卖腿负费付息）。"""
        if tr is None or leg_rate_pct is None or not isfinite(leg_rate_pct):
            return False
        is_accel_urgent = (
            (tr.phase == "ESCALATING" and tr.urgency in {"imminent", "locked_imminent"})
            or tr.phase == "JUST_ESCALATED"
        )
        if not is_accel_urgent:
            return False
        if side == "long":
            return float(leg_rate_pct) > 1e-6
        return float(leg_rate_pct) < -1e-6

    @staticmethod
    def _detect_1h_revert_window_closing(
        buy_mkt: MarketSnapshot | None,
        sell_mkt: MarketSnapshot | None,
        buy_tr: LegIntervalTransitionState | None,
        sell_tr: LegIntervalTransitionState | None,
        *,
        buy_rate_pct: float | None,
        sell_rate_pct: float | None,
        now: datetime,
    ) -> tuple[str, dict[str, Any]] | None:
        """检测活跃 1h 核心收息腿是否进入高置信即将切回阶段（P2-3 固定整点+整数进度文案，无每分钟抖动）。"""
        candidates = (
            ("long", buy_mkt, buy_tr, buy_rate_pct),
            ("short", sell_mkt, sell_tr, sell_rate_pct),
        )
        for side, mkt, tr, rate in candidates:
            if mkt is None or tr is None or rate is None or not isfinite(rate):
                continue
            if tr.current_interval_hours != 1 or tr.phase != "REVERTING":
                continue
            if tr.confidence != "high" or tr.switch_overdue or tr.current_bar_qualifies is not True:
                continue
            is_receiving = (side == "long" and float(rate) < -1e-6) or (side == "short" and float(rate) > 1e-6)
            if not is_receiving:
                continue
            ex_low = mkt.exchange.strip().lower()
            is_closing = False
            if ex_low == "okx":
                if tr.earliest_switch_at is not None and (tr.earliest_switch_at - now).total_seconds() <= 7200.0 + 60.0:
                    is_closing = True
            elif tr.settled_streak is not None and tr.settled_streak >= 14:
                is_closing = True
            if not is_closing:
                continue
            target_iv = tr.target_interval_hours or 4
            clock_str = (
                tr.earliest_switch_at.astimezone(BEIJING_TZ).strftime("%H:%M")
                if tr.earliest_switch_at is not None
                else ""
            )
            if ex_low == "okx":
                q_int = int(round(tr.window_qualified_hours or 0.0))
                hint = (
                    f"OKX 1h 收息腿预计 {clock_str} CST 切回 {target_iv}h（{q_int}/12h）"
                    if clock_str
                    else f"OKX 1h 收息腿即将切回 {target_iv}h（{q_int}/12h）"
                )
            else:
                streak_i = int(tr.settled_streak or 0)
                hint = (
                    f"{ex_low.upper()} 1h 收息腿预计 {clock_str} CST 切回 {target_iv}h（{streak_i}/16h）"
                    if clock_str
                    else f"{ex_low.upper()} 1h 收息腿即将切回 {target_iv}h（{streak_i}/16h）"
                )
            flag = EventIntelRedFlag(
                code=INTERVAL_REVERT_WINDOW_CLOSING_FLAG_CODE,
                severity="warning",
                title="1h 吃息窗口即将关闭",
                detail=f"{hint}，请提前规划收口或评估切回后收益",
            ).to_dict()
            return hint, flag
        return None

    async def evaluate_interval_transition_opportunities(
        self,
        opportunities: list[Opportunity],
        markets: list[MarketSnapshot],
        risk_settings: RiskSettings,
        *,
        fee_settings: FeeSettings | None = None,
        trading_schedule: Any = None,
        fake_scorer: FakeOpportunityScorer | None = None,
        now: datetime | None = None,
    ) -> list[SemiAutoSignalCandidate]:
        """跨所资费周期变化套利评估（INTERVAL_ACCEL_ARB / INTERVAL_REVERT_ARB，D1 预判仅 WATCH / 实锤才 Push）。"""
        if self.semi_interval_transition_mode == "off" or self.interval_transition_tracker is None or not self.interval_transition_tracker.enabled:
            self._interval_watch_queue = []
            return []

        from app.services.triage_equilibrium import (
            _notional_weights,
            _peer_index_median,
            _timeline_cumulative_cf,
            project_leg_funding,
            simulate_funding_timeline,
            simulate_transition_aware_timeline,
        )

        current = now or datetime.now(UTC)
        now_s = int(current.timestamp())
        now_ms = int(current.timestamp() * 1000)
        resolved_fee_settings = fee_settings or FeeSettings()
        ignored = ignored_exchange_set(risk_settings)
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        anchor_max_age = max(30.0, float(risk_settings.stale_after_seconds))
        frozen_keys = frozenset(fake_scorer.frozen) if fake_scorer is not None else frozenset()
        th = self.thresholds

        self.premium_funding_memory.observe_markets(
            markets, excluded_exchanges=effective_excluded, now=current
        )
        markets_by_sym: dict[str, list[MarketSnapshot]] = {}
        for m in markets:
            markets_by_sym.setdefault(m.symbol.upper(), []).append(m)

        # 仅对含至少 1 条非 STABLE 周期切换状态的币种做深扫，保持 30s 槽极低 CPU 开销
        transitions_by_sym: dict[str, dict[tuple[str, str], LegIntervalTransitionState]] = {}
        active_transition_syms: set[str] = set()
        for sym_u, sym_mkts in markets_by_sym.items():
            if len(sym_mkts) < 2:
                continue
            tr_map = self.interval_transition_tracker.build_transitions_map(
                sym_mkts, trading_schedule=trading_schedule, now=current
            )
            if any(st.phase != "STABLE" for st in tr_map.values()):
                transitions_by_sym[sym_u] = tr_map
                active_transition_syms.add(sym_u)

        if not active_transition_syms:
            self._interval_watch_queue = []
            return []

        active_by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
        active_single_carry_syms: set[str] = set()
        active_accel_syms: set[str] = set()
        active_interval_keys: set[str] = set()
        if self.repo is not None:
            for sig in await self.repo.list_recent(active_only=True, limit=200, now_ms=now_ms):
                sym_u = str(sig["symbol"]).upper()
                st = str(sig["strategy_type"])
                active_by_group.setdefault((sym_u, st), []).append(sig)
                if st == "FUNDING_CARRY":
                    tm = _normalize_trigger_mode(st, (sig.get("metrics") or {}).get("trigger_mode"))
                    if tm == SINGLE_CARRY_TRIGGER_MODE:
                        active_single_carry_syms.add(sym_u)
                    elif tm == INTERVAL_ACCEL_TRIGGER_MODE:
                        active_accel_syms.add(sym_u)
                        active_interval_keys.add(str(sig["signal_key"]))
                    elif tm == INTERVAL_REVERT_TRIGGER_MODE:
                        active_interval_keys.add(str(sig["signal_key"]))

        def _force_escalate_worst(
            tr: LegIntervalTransitionState,
            *,
            fallback_switch_at: datetime | None = None,
        ) -> LegIntervalTransitionState:
            """M-03 对手腿处于 ESCALATING(likely) 或缺少切换时刻时强制补全为 imminent 副本用于最差动态 4h 推演。"""
            if tr.phase == "ESCALATING" and (
                tr.urgency == "likely"
                or (tr.urgency in {"imminent", "locked_imminent"} and tr.earliest_switch_at is None)
            ):
                eff_switch_at = tr.earliest_switch_at or fallback_switch_at
                return LegIntervalTransitionState(
                    exchange=tr.exchange,
                    symbol=tr.symbol,
                    raw_symbol=tr.raw_symbol,
                    current_interval_hours=tr.current_interval_hours,
                    phase="ESCALATING",
                    urgency="imminent" if tr.urgency == "likely" else tr.urgency,
                    confidence="high" if tr.urgency == "likely" else tr.confidence,
                    rule_family=tr.rule_family,
                    default_interval_hours=tr.default_interval_hours,
                    default_interval_assumed=tr.default_interval_assumed,
                    target_interval_hours=tr.target_interval_hours or 1,
                    previous_interval_hours=tr.previous_interval_hours,
                    previous_cap_pct=tr.previous_cap_pct,
                    current_cap_pct=tr.current_cap_pct,
                    earliest_switch_at=eff_switch_at,
                    dominant_fast_polarity=tr.dominant_fast_polarity,
                    badge_text=tr.badge_text,
                    badge_tone=tr.badge_tone,
                    detail_text=tr.detail_text,
                )
            return tr

        def _build_interval_cand(
            *,
            trigger_mode: str,
            tier: str,
            opp: Opportunity,
            buy_mkt: MarketSnapshot,
            sell_mkt: MarketSnapshot,
            buy_proj: Any,
            sell_proj: Any,
            buy_tr: LegIntervalTransitionState | None,
            sell_tr: LegIntervalTransitionState | None,
            catalyst_leg: str,
            catalyst_tr: LegIntervalTransitionState,
            event_label: str,
            trigger_tag: str,
            is_confirmed_source: bool,
            is_locked_okx: bool,
            peer_co_escalating: bool,
            opposing_note: str,
            regime: ArbitrageRegimeReport,
            fwd_stats: BaselineStats,
            is_cross_stablecoin: bool,
            dyn_4h_net_pct: float,
            dyn_8h_net_pct: float,
            static_next_cf: float | None,
            imm_net_cf: float | None,
            minutes_to_settlement: float | None,
            next_settlement_time: datetime | None,
            idx_diff_pct: float | None,
            vol: float,
            ladder: NotionalLadderResult | None,
            exec_open_500_pct: float | None,
            exec_close_500_pct: float | None,
            book_width_500_pct: float,
            rt_fee_pct: float,
            rt_friction_pct: float,
            reversion_anchor_pct: float | None,
            reversion_net_room_pct: float | None,
            net_edge_pct: float,
            red_flags: list[dict[str, Any]],
            score: float,
            would_be_actionable: bool = False,
        ) -> SemiAutoSignalCandidate:
            epoch_tag = INTERVAL_ACCEL_EPOCH_TAG if trigger_mode == INTERVAL_ACCEL_TRIGGER_MODE else INTERVAL_REVERT_EPOCH_TAG
            ttl_s = (
                th.interval_accel_signal_ttl_seconds
                if trigger_mode == INTERVAL_ACCEL_TRIGGER_MODE
                else th.interval_revert_signal_ttl_seconds
            )
            sig_key = signal_key_for_route(
                "FUNDING_CARRY",
                "FF",
                opp.symbol,
                opp.buy_exchange,
                opp.buy_market_type.value,
                opp.sell_exchange,
                opp.sell_market_type.value,
                buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                epoch_tag=epoch_tag,
            )
            buy_iv = _positive_hours(buy_proj.interval_hours)
            sell_iv = _positive_hours(sell_proj.interval_hours)
            buy_rate = (
                regime.buy_leg.effective_funding_rate_pct
                if _finite_float(regime.buy_leg.effective_funding_rate_pct) is not None
                else buy_proj.projected_current_rate_pct
            )
            sell_rate = (
                regime.sell_leg.effective_funding_rate_pct
                if _finite_float(regime.sell_leg.effective_funding_rate_pct) is not None
                else sell_proj.projected_current_rate_pct
            )
            buy_next_t = _advance_future_settlement(buy_proj.next_settlement_at, buy_iv, current)
            sell_next_t = _advance_future_settlement(sell_proj.next_settlement_at, sell_iv, current)
            steady_hr = (-buy_proj.steady_rate_pct / float(buy_iv or 8)) + (sell_proj.steady_rate_pct / float(sell_iv or 8))
            metrics: dict[str, Any] = {
                "trigger_mode": trigger_mode,
                "transition_catalyst_leg": catalyst_leg,
                "transition_catalyst_exchange": catalyst_tr.exchange,
                "transition_catalyst_phase": catalyst_tr.phase,
                "transition_catalyst_urgency": catalyst_tr.urgency,
                "transition_catalyst_confidence": catalyst_tr.confidence,
                "transition_catalyst_rule_family": catalyst_tr.rule_family,
                "transition_event_label": event_label,
                "transition_trigger_tag": trigger_tag,
                "transition_confirmed_source": is_confirmed_source,
                "transition_okx_locked": is_locked_okx,
                "transition_peer_co_escalating": peer_co_escalating,
                "opposing_leg_transition_note": opposing_note,
                "buy_interval_transition": buy_tr.to_dict() if buy_tr is not None else None,
                "sell_interval_transition": sell_tr.to_dict() if sell_tr is not None else None,
                "open_spread_pct": round(opp.open_spread_pct, 4),
                "close_spread_pct": round(opp.close_spread_pct, 4),
                "executable_open_pct": round(exec_open_500_pct, 4) if exec_open_500_pct is not None else None,
                "executable_close_pct": round(exec_close_500_pct, 4) if exec_close_500_pct is not None else None,
                "book_width_500_pct": round(book_width_500_pct, 4),
                "book_width_pct": round(book_width_500_pct, 4),
                "buy_volume_24h_usdt": (
                    round(float(opp.buy_volume_24h_usdt), 2)
                    if _finite_float(opp.buy_volume_24h_usdt) is not None
                    else None
                ),
                "sell_volume_24h_usdt": (
                    round(float(opp.sell_volume_24h_usdt), 2)
                    if _finite_float(opp.sell_volume_24h_usdt) is not None
                    else None
                ),
                "buy_premium_pct": _extract_route_leg_premium_pct(
                    is_spot=opp.buy_market_type == MarketType.SPOT,
                    regime_leg=regime.buy_leg,
                    side="buy",
                    opp_fallback=buy_mkt.premium_index_pct if buy_mkt is not None else opp.mark_index_diff_buy_pct,
                ),
                "sell_premium_pct": _extract_route_leg_premium_pct(
                    is_spot=opp.sell_market_type == MarketType.SPOT,
                    regime_leg=regime.sell_leg,
                    side="sell",
                    opp_fallback=sell_mkt.premium_index_pct if sell_mkt is not None else opp.mark_index_diff_sell_pct,
                ),
                "round_trip_taker_fee_pct": round(rt_fee_pct, 4),
                "round_trip_friction_pct": round(rt_friction_pct, 4),
                "conservative_net_edge_pct": round(net_edge_pct, 4),
                "net_edge_pct": round(net_edge_pct, 4),
                "expected_4h_net_funding_pct": round(dyn_4h_net_pct, 4),
                "expected_8h_net_funding_pct": round(dyn_8h_net_pct, 4),
                "steady_hourly_net_funding_pct": round(steady_hr, 4),
                "hourly_net_funding_pct": round(steady_hr, 4),
                "immediate_settlement_net_cashflow_pct": round(imm_net_cf, 5) if imm_net_cf is not None else None,
                "static_next_settlement_cf_pct": round(static_next_cf, 5) if static_next_cf is not None else None,
                "minutes_to_settlement": round(minutes_to_settlement, 1) if minutes_to_settlement is not None else None,
                "next_settlement_time": next_settlement_time.isoformat() if next_settlement_time is not None else None,
                "buy_funding_rate_pct": round(float(buy_rate), 4) if _finite_float(buy_rate) is not None else None,
                "sell_funding_rate_pct": round(float(sell_rate), 4) if _finite_float(sell_rate) is not None else None,
                "buy_funding_interval_hours": int(round(buy_iv)) if buy_iv is not None else None,
                "sell_funding_interval_hours": int(round(sell_iv)) if sell_iv is not None else None,
                "buy_next_settlement_time": buy_next_t.isoformat() if buy_next_t is not None else None,
                "sell_next_settlement_time": sell_next_t.isoformat() if sell_next_t is not None else None,
                "funding_interval_mismatch": regime.interval_mismatch,
                "buy_sell_index_diff_pct": round(idx_diff_pct, 4) if _finite_float(idx_diff_pct) is not None else None,
                "baseline_p50_pct": round(fwd_stats.p50, 4) if fwd_stats.p50 is not None else None,
                "baseline_p90_pct": round(fwd_stats.p90, 4) if fwd_stats.p90 is not None else None,
                "reversion_anchor_pct": round(reversion_anchor_pct, 4) if reversion_anchor_pct is not None else None,
                "reversion_net_room_pct": round(reversion_net_room_pct, 4) if reversion_net_room_pct is not None else None,
                "cross_stablecoin": is_cross_stablecoin,
                "max_positive_edge_usdt": ladder.max_positive_edge_usdt if ladder is not None else None,
                "min_depth_usdt": ladder.min_depth_usdt if ladder is not None else opp.min_open_depth_usdt,
                "volume_24h_usdt": vol,
                "regime_code": regime.code,
                "regime_label": regime.label,
                "direction_advice": regime.direction_advice,
                "interval_transition_signal": regime.interval_transition_signal,
                "recommended_leverage": 2,
                "opportunity_id": opp.id,
            }
            _populate_funding_bounds_and_diff(
                metrics,
                buy_is_spot=opp.buy_market_type == MarketType.SPOT,
                sell_is_spot=opp.sell_market_type == MarketType.SPOT,
                buy_rate=buy_rate,
                sell_rate=sell_rate,
                buy_cap=(
                    buy_mkt.funding_cap_pct
                    if _finite_float(buy_mkt.funding_cap_pct) is not None
                    else regime.buy_leg.cap_pct
                ),
                buy_floor=(
                    buy_mkt.funding_floor_pct
                    if _finite_float(buy_mkt.funding_floor_pct) is not None
                    else regime.buy_leg.floor_pct
                ),
                sell_cap=(
                    sell_mkt.funding_cap_pct
                    if _finite_float(sell_mkt.funding_cap_pct) is not None
                    else regime.sell_leg.cap_pct
                ),
                sell_floor=(
                    sell_mkt.funding_floor_pct
                    if _finite_float(sell_mkt.funding_floor_pct) is not None
                    else regime.sell_leg.floor_pct
                ),
            )
            if would_be_actionable:
                metrics["interval_would_be_actionable"] = True
            sig_id = (
                watch_signal_id(
                    sig_key,
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                )
                if tier == "WATCH"
                else uuid4().hex[:16]
            )
            return SemiAutoSignalCandidate(
                signal_id=sig_id,
                signal_key=sig_key,
                strategy_type="FUNDING_CARRY",
                tier=tier,
                symbol=opp.symbol,
                pair_type="FF",
                route={
                    "symbol": opp.symbol,
                    "pair_type": "FF",
                    "buy_exchange": opp.buy_exchange,
                    "buy_market_type": opp.buy_market_type.value,
                    "buy_raw_symbol": opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    "buy_hl_dex": opp.buy_dex or buy_mkt.dex,
                    "sell_exchange": opp.sell_exchange,
                    "sell_market_type": opp.sell_market_type.value,
                    "sell_raw_symbol": opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    "sell_hl_dex": opp.sell_dex or sell_mkt.dex,
                },
                metrics=metrics,
                red_flags=tuple(red_flags),
                score=min(100.0, max(0.0, score)),
                expires_at_ms=now_ms + ttl_s * 1000,
                created_at_ms=now_ms,
            )

        pre_candidates: list[dict[str, Any]] = []
        watch_items: list[SemiAutoSignalCandidate] = []

        for opp in opportunities:
            if opp.type != OpportunityType.FF or self._is_v23_usdc_or_same_ex_opp(opp):
                continue
            if opp.buy_market_type != MarketType.FUTURE or opp.sell_market_type != MarketType.FUTURE:
                continue
            sym_u = opp.symbol.upper()
            if sym_u not in active_transition_syms:
                continue
            if symbol_is_excluded(opp.symbol, risk_settings):
                continue
            if big_spread_is_muted(opp, risk_settings, current):
                continue
            # #T055: 归一化价格比 >= 2.0× 的未核验量级/面值异常绝不进入半自动机会队列
            if is_price_scale_anomaly(opp.buy_bid, opp.buy_ask, opp.sell_bid, opp.sell_ask)[0]:
                continue
            if venues_match_any(effective_excluded, opp.buy_exchange, opp.buy_dex, opp.buy_raw_symbol) or venues_match_any(
                effective_excluded, opp.sell_exchange, opp.sell_dex, opp.sell_raw_symbol
            ):
                continue
            if not is_opportunity_tradable(opp, current):
                continue
            if opp.identity_enforced and (
                opp.validation is None
                or not opp.validation.capabilities.strategy_alert
                or opp.validation.expires_at <= current
            ):
                continue
            if self._is_frozen_leg(opp, fake_scorer):
                continue

            vol = known_volume_24h_usdt(opp)
            if vol is None or not isfinite(vol) or vol < th.interval_min_volume_24h_usdt:
                continue

            sym_markets = markets_by_sym.get(sym_u, [])
            buy_mkt = self._find_route_market(
                sym_markets,
                exchange=opp.buy_exchange,
                market_type=MarketType.FUTURE,
                raw_symbol=opp.buy_raw_symbol,
                hl_dex=opp.buy_dex,
            )
            sell_mkt = self._find_route_market(
                sym_markets,
                exchange=opp.sell_exchange,
                market_type=MarketType.FUTURE,
                raw_symbol=opp.sell_raw_symbol,
                hl_dex=opp.sell_dex,
            )
            if buy_mkt is None or sell_mkt is None:
                continue
            if is_tradfi_market(buy_mkt, peer_markets=sym_markets, trading_schedule=trading_schedule, now=current):
                continue
            if is_tradfi_market(sell_mkt, peer_markets=sym_markets, trading_schedule=trading_schedule, now=current):
                continue

            tr_map = transitions_by_sym[sym_u]
            buy_tr = self._lookup_leg_transition(tr_map, buy_mkt)
            sell_tr = self._lookup_leg_transition(tr_map, sell_mkt)
            if (buy_tr is None or buy_tr.phase == "STABLE") and (sell_tr is None or sell_tr.phase == "STABLE"):
                continue

            w_buy, w_sell = _notional_weights(buy_mkt, sell_mkt)
            peer_med_buy = _peer_index_median(sym_markets, target_leg=buy_mkt)
            peer_med_sell = _peer_index_median(sym_markets, target_leg=sell_mkt)
            buy_proj = project_leg_funding(
                buy_mkt,
                side="long",
                now=current,
                notional_weight=w_buy,
                peer_index_median=peer_med_buy,
                trading_schedule=trading_schedule,
            )
            sell_proj = project_leg_funding(
                sell_mkt,
                side="short",
                now=current,
                notional_weight=w_sell,
                peer_index_median=peer_med_sell,
                trading_schedule=trading_schedule,
            )
            if buy_proj.offhours_half_premium or sell_proj.offhours_half_premium:
                continue

            route_k = baseline_route_key("FF", opp.symbol, opp.buy_exchange, "future", opp.sell_exchange, "future")
            fwd_stats = self.baseline.stats(route_k, current_spread_pct=opp.open_spread_pct, now_s=now_s)
            regime = analyze_arb_regime(
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=MarketType.FUTURE,
                sell_exchange=opp.sell_exchange,
                sell_market_type=MarketType.FUTURE,
                markets=sym_markets,
                opp=opp,
                buy_market=buy_mkt,
                sell_market=sell_mkt,
                baseline_p50_pct=fwd_stats.p50,
                delta_from_p50_pct=fwd_stats.delta_from_p50_pct,
                strategy_type="FUNDING_CARRY",
                memory=self.premium_funding_memory,
                funding_rule_index=self.funding_rule_index,
                excluded_exchanges=effective_excluded,
                buy_transition=buy_tr,
                sell_transition=sell_tr,
                denoise_instant_premium=True,
                trading_schedule=trading_schedule,
                now=current,
            )
            buy_eff_rate = (
                float(regime.buy_leg.effective_funding_rate_pct)
                if _finite_float(regime.buy_leg.effective_funding_rate_pct) is not None
                else float(buy_proj.projected_current_rate_pct)
            )
            sell_eff_rate = (
                float(regime.sell_leg.effective_funding_rate_pct)
                if _finite_float(regime.sell_leg.effective_funding_rate_pct) is not None
                else float(sell_proj.projected_current_rate_pct)
            )

            # 判定本路线匹配的周期切换催化（优先实锤加速 > 实锤恢复 > 非锁死预判 WATCH）
            chosen_mode: str | None = None
            catalyst_leg = ""
            catalyst_tr: LegIntervalTransitionState | None = None
            opposing_tr: LegIntervalTransitionState | None = None
            is_confirmed_source = False
            is_locked_okx = False
            event_label = ""
            trigger_tag = ""

            # 1) 检查加速催化（方向锁死：负费买加速腿，正费卖加速腿）
            accel_matches: list[tuple[int, str, LegIntervalTransitionState, LegIntervalTransitionState | None, bool, bool, str, str]] = []
            for leg_name, leg_tr, opp_tr, leg_rate in (
                ("buy", buy_tr, sell_tr, buy_eff_rate),
                ("sell", sell_tr, buy_tr, sell_eff_rate),
            ):
                if leg_tr is None:
                    continue
                direction_ok = (leg_name == "buy" and leg_rate < -1e-6) or (leg_name == "sell" and leg_rate > 1e-6)
                if not direction_ok:
                    continue
                ex_up = leg_tr.exchange.upper()
                if leg_tr.phase == "JUST_ESCALATED" and (leg_tr.age_minutes is None or leg_tr.age_minutes <= 15.0):
                    prev_iv = leg_tr.previous_interval_hours or 4
                    accel_matches.append((
                        3, leg_name, leg_tr, opp_tr, True, False,
                        f"{ex_up} 刚切 {prev_iv}h→{leg_tr.current_interval_hours}h 顺风收息",
                        f"刚切{prev_iv}→{leg_tr.current_interval_hours}h",
                    ))
                elif leg_tr.phase == "CAP_EXPANDED" and (leg_tr.age_minutes is None or leg_tr.age_minutes <= 30.0):
                    ratio_txt = (
                        f"{abs(leg_tr.current_cap_pct) / abs(leg_tr.previous_cap_pct):.1f}×"
                        if (leg_tr.current_cap_pct and leg_tr.previous_cap_pct and abs(leg_tr.previous_cap_pct) > 1e-9)
                        else "扩容"
                    )
                    accel_matches.append((
                        3, leg_name, leg_tr, opp_tr, True, False,
                        f"{ex_up} 费率上限放宽 {ratio_txt} 顺风收息",
                        "上限扩容",
                    ))
                elif leg_tr.phase == "ESCALATING" and leg_tr.urgency == "locked_imminent":
                    tgt_iv = leg_tr.target_interval_hours or max(1, leg_tr.current_interval_hours // 2)
                    accel_matches.append((
                        3, leg_name, leg_tr, opp_tr, True, True,
                        f"OKX 当期锁死触顶·100% 切 {leg_tr.current_interval_hours}h→{tgt_iv}h",
                        "OKX锁死升频",
                    ))
                elif leg_tr.phase == "ESCALATING" and leg_tr.urgency in {"imminent", "likely"}:
                    tgt_iv = leg_tr.target_interval_hours or 1
                    accel_matches.append((
                        1, leg_name, leg_tr, opp_tr, False, False,
                        f"{ex_up} 临切 {tgt_iv}h 预判观察（{leg_tr.badge_text or leg_tr.urgency}）",
                        "临切预判",
                    ))

            if accel_matches:
                accel_matches.sort(key=lambda x: x[0], reverse=True)
                _, catalyst_leg, catalyst_tr, opposing_tr, is_confirmed_source, is_locked_okx, event_label, trigger_tag = accel_matches[0]
                chosen_mode = INTERVAL_ACCEL_TRIGGER_MODE

            # 2) 若无加速实锤，检查恢复回归催化（M-02 因果极性锁死）
            if chosen_mode is None or not is_confirmed_source:
                revert_matches: list[tuple[int, str, LegIntervalTransitionState, LegIntervalTransitionState | None, bool, str, str]] = []
                for leg_name, leg_tr, opp_tr, leg_mkt, leg_rate in (
                    ("buy", buy_tr, sell_tr, buy_mkt, buy_eff_rate),
                    ("sell", sell_tr, buy_tr, sell_mkt, sell_eff_rate),
                ):
                    if leg_tr is None:
                        continue
                    # M-02 因果极性：优先读 tracker 记录的 dominant_fast_polarity，缺失时回退 60m 内存极性
                    dom_pol = int(leg_tr.dominant_fast_polarity or 0)
                    if dom_pol == 0:
                        pf_k = _market_pf_key(leg_mkt.exchange, MarketType.FUTURE, opp.symbol, leg_mkt.raw_symbol, leg_mkt.dex)
                        dom_pol = self.premium_funding_memory.dominant_polarity_60m(pf_k, now_s=now_s)
                    if dom_pol == 0 and abs(leg_rate) > 1e-4:
                        dom_pol = -1 if leg_rate < 0 else 1
                    polarity_ok = (leg_name == "buy" and dom_pol < 0) or (leg_name == "sell" and dom_pol > 0)
                    if not polarity_ok:
                        continue
                    ex_up = leg_tr.exchange.upper()
                    if leg_tr.phase == "JUST_REVERTED" and (leg_tr.age_minutes is None or leg_tr.age_minutes <= 30.0):
                        prev_iv = leg_tr.previous_interval_hours or 1
                        revert_matches.append((
                            2, leg_name, leg_tr, opp_tr, True,
                            f"{ex_up} 刚由 {prev_iv}h 恢复 {leg_tr.current_interval_hours}h 催化回归",
                            f"刚回{leg_tr.current_interval_hours}h",
                        ))
                    elif leg_tr.phase == "REVERTING" and (
                        leg_tr.urgency in {"imminent", "pending_follow"}
                        or (leg_tr.settled_streak is not None and leg_tr.settled_streak >= 14 and leg_tr.current_bar_qualifies)
                    ):
                        tgt_iv = leg_tr.target_interval_hours or 4
                        revert_matches.append((
                            1, leg_name, leg_tr, opp_tr, False,
                            f"{ex_up} 接近切回 {tgt_iv}h 回归观察（{leg_tr.badge_text or leg_tr.urgency}）",
                            "临回预判",
                        ))
                if revert_matches:
                    revert_matches.sort(key=lambda x: x[0], reverse=True)
                    best_rev = revert_matches[0]
                    if chosen_mode is None or best_rev[4]:
                        _, catalyst_leg, catalyst_tr, opposing_tr, is_confirmed_source, event_label, trigger_tag = best_rev
                        is_locked_okx = False
                        chosen_mode = INTERVAL_REVERT_TRIGGER_MODE

            if chosen_mode is None or catalyst_tr is None:
                continue

            # 计算静态与动态时间轴（含 M-03 对手腿同切/已处高速逆风/上限扩容最差动态推演）
            opp_mkt_obj = sell_mkt if catalyst_leg == "buy" else buy_mkt
            opp_iv = int(opp_mkt_obj.funding_interval_hours or 8)
            opp_eff_rate = sell_eff_rate if catalyst_leg == "buy" else buy_eff_rate
            opp_is_adverse = (catalyst_leg == "buy" and opp_eff_rate < -1e-6) or (
                catalyst_leg == "sell" and opp_eff_rate > 1e-6
            )
            opp_already_fast_adverse = opp_iv <= 2 and opp_is_adverse
            opp_tr_escalating = bool(
                opposing_tr is not None
                and (
                    (opposing_tr.phase == "ESCALATING" and opposing_tr.urgency in {"likely", "imminent", "locked_imminent"})
                    or opposing_tr.phase in {"JUST_ESCALATED", "CAP_EXPANDED"}
                )
            )
            peer_co_escalating = bool(
                chosen_mode == INTERVAL_ACCEL_TRIGGER_MODE
                and (opp_tr_escalating or opp_already_fast_adverse)
            )
            opposing_note = ""
            eff_buy_tr = buy_tr
            eff_sell_tr = sell_tr
            if peer_co_escalating:
                if opp_tr_escalating and opposing_tr is not None:
                    opposing_note = f"对手腿 {opposing_tr.exchange.upper()} 同步存在切频/扩容风险（{opposing_tr.badge_text or opposing_tr.phase}）"
                    opp_next_t = opp_mkt_obj.funding_next_time
                    opp_fallback_switch = (
                        opp_next_t
                        if (opp_next_t is not None and opp_next_t > current and (opp_next_t - current) <= timedelta(hours=2))
                        else (current + timedelta(minutes=15))
                    )
                    if catalyst_leg == "buy" and sell_tr is not None:
                        eff_sell_tr = _force_escalate_worst(sell_tr, fallback_switch_at=opp_fallback_switch)
                    elif catalyst_leg == "sell" and buy_tr is not None:
                        eff_buy_tr = _force_escalate_worst(buy_tr, fallback_switch_at=opp_fallback_switch)
                else:
                    opposing_note = f"对手腿 {opp_mkt_obj.exchange.upper()} 已处 {opp_iv}h 逆风周期（{opp_eff_rate:+.3f}%）"

            static_tl = simulate_funding_timeline(
                buy_proj, sell_proj, buy_mkt, sell_mkt, now=current, horizon_hours=8
            )
            dyn_tl = simulate_transition_aware_timeline(
                buy_proj,
                sell_proj,
                buy_mkt,
                sell_mkt,
                now=current,
                buy_transition=eff_buy_tr,
                sell_transition=eff_sell_tr,
                horizon_hours=8,
            )
            static_next_cf = float(static_tl[0].net_cf_pct) if static_tl else None
            imm_net_cf = float(dyn_tl[0].net_cf_pct) if dyn_tl else static_next_cf
            minutes_to_settlement = float(dyn_tl[0].offset_minutes) if dyn_tl else None
            next_settlement_time = (
                datetime.fromtimestamp(dyn_tl[0].at_ms / 1000.0, tz=UTC) if dyn_tl else None
            )
            dyn_4h_net_pct = float(_timeline_cumulative_cf(dyn_tl, 240.0)) if dyn_tl else 0.0
            dyn_8h_net_pct = float(dyn_tl[-1].cumulative_net_cf_pct) if dyn_tl else 0.0

            is_cross_stablecoin = _effective_settlement_quote(buy_mkt) != _effective_settlement_quote(sell_mkt)
            rt_fee_pct = 2.0 * (
                _leg_fee_pct(resolved_fee_settings, buy_mkt.exchange, MarketType.FUTURE)
                + _leg_fee_pct(resolved_fee_settings, sell_mkt.exchange, MarketType.FUTURE)
            )
            coarse_book_width = max(0.0, float(opp.close_spread_pct) - float(opp.open_spread_pct))
            coarse_friction = coarse_book_width + rt_fee_pct

            anchor = build_venue_anchor(
                sym_markets,
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=MarketType.FUTURE,
                sell_exchange=opp.sell_exchange,
                sell_market_type=MarketType.FUTURE,
                buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                now=current,
                ignored_exchanges=ignored,
                excluded_ref_exchanges=self.excluded_ref_exchanges | self.excluded_signal_exchanges,
                max_age_seconds=anchor_max_age,
                frozen_market_keys=frozen_keys,
            )
            idx_diff_pct = anchor.buy_sell_index_diff_pct
            if (
                idx_diff_pct is None
                and _finite_float(buy_mkt.index_price) is not None
                and _finite_float(sell_mkt.index_price) is not None
                and float(buy_mkt.index_price) > 0
                and float(sell_mkt.index_price) > 0
            ):
                b_ip = float(buy_mkt.index_price)
                s_ip = float(sell_mkt.index_price)
                idx_diff_pct = 2.0 * (s_ip - b_ip) / (s_ip + b_ip) * 100.0

            intel_ctx = self.event_intel.get_symbol_context(
                opp.symbol,
                exchanges=(opp.buy_exchange, opp.sell_exchange),
                buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                now_ms=now_ms,
            )
            flags: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags]
            downgrade_to_watch = any(f.severity == "hard" for f in intel_ctx.red_flags)

            if self.delisting_index is not None:
                delist_flag = self.delisting_index.build_red_flag(
                    opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type="future",
                    sell_exchange=opp.sell_exchange,
                    sell_market_type="future",
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    now=current,
                )
                if delist_flag is not None:
                    flags.insert(0, delist_flag)
                    downgrade_to_watch = True

            if self.dividend_index is not None:
                def _leg_prem_iv(mkt: MarketSnapshot) -> float | None:
                    if mkt.premium_index_pct is not None and isfinite(float(mkt.premium_index_pct)):
                        return float(mkt.premium_index_pct)
                    if mkt.mark_price and mkt.index_price and mkt.index_price > 0:
                        return (float(mkt.mark_price) - float(mkt.index_price)) / float(mkt.index_price) * 100.0
                    return None

                iv_div = self.dividend_index.evaluate_route(
                    opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type="future",
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type="future",
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                    buy_premium_pct=_leg_prem_iv(buy_mkt),
                    sell_premium_pct=_leg_prem_iv(sell_mkt),
                    buy_funding_rate_pct=(float(buy_mkt.funding_rate_pct) if (buy_mkt.funding_rate_pct is not None and isfinite(float(buy_mkt.funding_rate_pct))) else None),
                    sell_funding_rate_pct=(float(sell_mkt.funding_rate_pct) if (sell_mkt.funding_rate_pct is not None and isfinite(float(sell_mkt.funding_rate_pct))) else None),
                    buy_funding_interval_hours=buy_mkt.funding_interval_hours or opp.buy_funding_interval_hours,
                    sell_funding_interval_hours=sell_mkt.funding_interval_hours or opp.sell_funding_interval_hours,
                    open_spread_pct=float(opp.open_spread_pct),
                    ref_price=sell_mkt.index_price or buy_mkt.index_price or sell_mkt.mark_price or buy_mkt.mark_price,
                    now=current,
                )
                if iv_div.triggered:
                    iv_div_flag = iv_div.to_red_flag()
                    if iv_div_flag is not None:
                        flags = [
                            iv_div_flag,
                            *[f for f in flags if not (isinstance(f, dict) and f.get("code") == "CORP_ACTION_DIVIDEND")],
                        ]
                        downgrade_to_watch = True

            gate_pre = self._evaluate_route_open_gate(
                sym_markets=sym_markets,
                buy_exchange=opp.buy_exchange,
                buy_market_type=MarketType.FUTURE,
                buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                buy_ask=opp.buy_ask,
                sell_exchange=opp.sell_exchange,
                sell_market_type=MarketType.FUTURE,
                sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                sell_bid=opp.sell_bid,
                buy_bid=opp.buy_bid,
                sell_ask=opp.sell_ask,
                buy_price_multiplier=opp.buy_price_multiplier,
                sell_price_multiplier=opp.sell_price_multiplier,
                buy_dex=opp.buy_dex or buy_mkt.dex,
                sell_dex=opp.sell_dex or sell_mkt.dex,
                buy_market=buy_mkt,
                sell_market=sell_mkt,
                regime=regime,
                now=current,
            )
            if gate_pre is not None:
                gate_flags = [*gate_pre.hard_flags(), *gate_pre.soft_warnings()]
                if gate_flags:
                    flags = _insert_open_gate_flags(flags, gate_flags)
                if gate_pre.is_blocked:
                    downgrade_to_watch = True

            reversion_anchor = fwd_stats.p50 if fwd_stats.p50 is not None else 0.0
            coarse_exit_w = coarse_book_width * 0.5
            coarse_rev_room: float | None = None

            if chosen_mode == INTERVAL_ACCEL_TRIGGER_MODE:
                # D1 硬纪律：非锁死预判一律仅落 WATCH，不进 depth20 / 不发 Push
                if not is_confirmed_source:
                    downgrade_to_watch = True
                if not isfinite(opp.open_spread_pct) or opp.open_spread_pct < th.interval_accel_hard_min_open_spread_pct:
                    continue
                if regime.code == "PRICED_IN_FUNDING_TRAP" or regime.interval_transition_signal == "INTERVAL_ACCEL_HEADWIND":
                    flags.append(
                        EventIntelRedFlag(
                            code="INTERVAL_ACCEL_REGIME_BLOCKED",
                            severity="warning",
                            title="体制判定为高溢价僵局或逆风切频",
                            detail=f"regime={regime.code}, transition_signal={regime.interval_transition_signal or 'none'}，已降级观察",
                        ).to_dict()
                    )
                    downgrade_to_watch = True
                if dyn_4h_net_pct <= 0.0 or (imm_net_cf is not None and imm_net_cf <= 0.0):
                    flags.append(
                        EventIntelRedFlag(
                            code="INTERVAL_ACCEL_ADVERSE_FUNDING",
                            severity="warning",
                            title="周期加速净资费非正",
                            detail=f"动态 4h 净息 {dyn_4h_net_pct:+.2f}% / 下期净息 {(imm_net_cf if imm_net_cf is not None else 0.0):+.2f}% <= 0，已降级观察",
                        ).to_dict()
                    )
                    downgrade_to_watch = True
                elif (opp.open_spread_pct + dyn_4h_net_pct - coarse_friction) <= 0.0:
                    flags.append(
                        EventIntelRedFlag(
                            code="INTERVAL_ACCEL_NET_EDGE_NEGATIVE",
                            severity="warning",
                            title="周期加速综合净边际非正",
                            detail=f"基差 {opp.open_spread_pct:+.2f}% + 4h 净息 {dyn_4h_net_pct:+.2f}% - 摩擦 {coarse_friction:.2f}% <= 0，已降级观察",
                        ).to_dict()
                    )
                    downgrade_to_watch = True
                if idx_diff_pct is not None and abs(idx_diff_pct) >= th.interval_accel_max_index_diff_pct:
                    flags.append(
                        EventIntelRedFlag(
                            code="INDEX_ANCHOR_DIVERGENCE",
                            severity="warning",
                            title="跨所指数差超限",
                            detail=f"双所指数差 {idx_diff_pct:+.2f}% >= {th.interval_accel_max_index_diff_pct:.2f}%，已降级观察",
                        ).to_dict()
                    )
                    downgrade_to_watch = True
                if peer_co_escalating and dyn_4h_net_pct < th.interval_accel_co_escalate_min_4h_net_pct:
                    flags.append(
                        EventIntelRedFlag(
                            code="OPPOSING_LEG_CO_ESCALATING",
                            severity="warning",
                            title="对手腿同步临切/已加速",
                            detail=f"{opposing_note}，最差 4h 动态净息 {dyn_4h_net_pct:+.2f}% < +{th.interval_accel_co_escalate_min_4h_net_pct:.2f}%",
                        ).to_dict()
                    )
                    downgrade_to_watch = True
                if sym_u in active_single_carry_syms:
                    downgrade_to_watch = True
                coarse_net = dyn_4h_net_pct - coarse_friction
                coarse_score = _score_interval_accel(
                    exec_open_500_pct=opp.open_spread_pct,
                    dyn_4h_net_after_friction_pct=coarse_net,
                    min_depth_usdt=float(opp.min_open_depth_usdt or 500.0),
                    volume_24h_usdt=vol,
                    is_locked_okx=is_locked_okx,
                )
            else:
                # INTERVAL_REVERT_ARB
                if not is_confirmed_source:
                    downgrade_to_watch = True
                min_rev_open = th.interval_revert_min_open_spread_pct + (
                    th.interval_revert_cross_stablecoin_extra_open_pct if is_cross_stablecoin else 0.0
                )
                if not isfinite(opp.open_spread_pct) or opp.open_spread_pct < min_rev_open:
                    if not is_confirmed_source and opp.open_spread_pct >= 0.45:
                        downgrade_to_watch = True
                    else:
                        continue
                # 同频 / 顺风锁死（严禁放行 1h vs 1h -> 4h vs 1h 逆风新错配）
                b_iv_int = int(buy_proj.interval_hours or 8)
                s_iv_int = int(sell_proj.interval_hours or 8)
                if b_iv_int != s_iv_int and dyn_8h_net_pct < th.interval_revert_min_8h_net_cf_when_mismatched_pct:
                    if not is_confirmed_source:
                        continue
                    flags.append(
                        EventIntelRedFlag(
                            code="INTERVAL_REVERT_ADVERSE_MISMATCH",
                            severity="warning",
                            title="切后仍存在逆风周期错配",
                            detail=f"切后双腿周期 {b_iv_int}h vs {s_iv_int}h 且 8h 净息 {dyn_8h_net_pct:+.2f}% < +{th.interval_revert_min_8h_net_cf_when_mismatched_pct:.2f}%",
                        ).to_dict()
                    )
                    downgrade_to_watch = True
                if idx_diff_pct is not None and abs(idx_diff_pct) >= th.interval_revert_max_index_diff_pct:
                    flags.append(
                        EventIntelRedFlag(
                            code="INDEX_ANCHOR_DIVERGENCE",
                            severity="warning",
                            title="跨所指数差超限",
                            detail=f"双所指数差 {idx_diff_pct:+.2f}% >= {th.interval_revert_max_index_diff_pct:.2f}%",
                        ).to_dict()
                    )
                    downgrade_to_watch = True
                if fwd_stats.new_listing_no_baseline or fwd_stats.p50 is None or fwd_stats.sample_count < 12:
                    flags.append(
                        EventIntelRedFlag(
                            code="NEW_LISTING_NO_BASELINE",
                            severity="warning",
                            title="24h 历史回归基线覆盖不足",
                            detail="缺少可靠 24h 基线锚点，周期恢复降级观察",
                        ).to_dict()
                    )
                    downgrade_to_watch = True
                if sym_u in active_single_carry_syms or sym_u in active_accel_syms:
                    downgrade_to_watch = True
                coarse_rev_room = (
                    opp.open_spread_pct
                    - max(0.0, reversion_anchor + coarse_exit_w)
                    - rt_fee_pct
                    + min(0.0, dyn_4h_net_pct)
                )
                coarse_net = coarse_rev_room
                coarse_score = _score_interval_revert(
                    reversion_net_room_pct=coarse_rev_room,
                    dyn_8h_net_cf_pct=dyn_8h_net_pct,
                    min_depth_usdt=float(opp.min_open_depth_usdt or 500.0),
                    volume_24h_usdt=vol,
                )

            if downgrade_to_watch:
                watch_items.append(
                    _build_interval_cand(
                        trigger_mode=chosen_mode,
                        tier="WATCH",
                        opp=opp,
                        buy_mkt=buy_mkt,
                        sell_mkt=sell_mkt,
                        buy_proj=buy_proj,
                        sell_proj=sell_proj,
                        buy_tr=buy_tr,
                        sell_tr=sell_tr,
                        catalyst_leg=catalyst_leg,
                        catalyst_tr=catalyst_tr,
                        event_label=event_label,
                        trigger_tag=trigger_tag,
                        is_confirmed_source=is_confirmed_source,
                        is_locked_okx=is_locked_okx,
                        peer_co_escalating=peer_co_escalating,
                        opposing_note=opposing_note,
                        regime=regime,
                        fwd_stats=fwd_stats,
                        is_cross_stablecoin=is_cross_stablecoin,
                        dyn_4h_net_pct=dyn_4h_net_pct,
                        dyn_8h_net_pct=dyn_8h_net_pct,
                        static_next_cf=static_next_cf,
                        imm_net_cf=imm_net_cf,
                        minutes_to_settlement=minutes_to_settlement,
                        next_settlement_time=next_settlement_time,
                        idx_diff_pct=idx_diff_pct,
                        vol=vol,
                        ladder=None,
                        exec_open_500_pct=None,
                        exec_close_500_pct=None,
                        book_width_500_pct=coarse_book_width,
                        rt_fee_pct=rt_fee_pct,
                        rt_friction_pct=coarse_friction,
                        reversion_anchor_pct=reversion_anchor,
                        reversion_net_room_pct=coarse_rev_room,
                        net_edge_pct=coarse_net,
                        red_flags=flags,
                        score=max(5.0, coarse_score - (10.0 if not is_confirmed_source else 20.0)),
                    )
                )
                continue

            epoch_tag_pre = (
                INTERVAL_ACCEL_EPOCH_TAG if chosen_mode == INTERVAL_ACCEL_TRIGGER_MODE else INTERVAL_REVERT_EPOCH_TAG
            )
            sig_key_pre = signal_key_for_route(
                "FUNDING_CARRY",
                "FF",
                opp.symbol,
                opp.buy_exchange,
                "future",
                opp.sell_exchange,
                "future",
                buy_hl_dex=opp.buy_dex or buy_mkt.dex,
                sell_hl_dex=opp.sell_dex or sell_mkt.dex,
                epoch_tag=epoch_tag_pre,
            )
            pre_candidates.append({
                "coarse_score": coarse_score,
                "is_incumbent": sig_key_pre in active_interval_keys,
                "trigger_mode": chosen_mode,
                "opp": opp,
                "buy_mkt": buy_mkt,
                "sell_mkt": sell_mkt,
                "buy_proj": buy_proj,
                "sell_proj": sell_proj,
                "buy_tr": buy_tr,
                "sell_tr": sell_tr,
                "catalyst_leg": catalyst_leg,
                "catalyst_tr": catalyst_tr,
                "event_label": event_label,
                "trigger_tag": trigger_tag,
                "is_confirmed_source": is_confirmed_source,
                "is_locked_okx": is_locked_okx,
                "peer_co_escalating": peer_co_escalating,
                "opposing_note": opposing_note,
                "regime": regime,
                "fwd_stats": fwd_stats,
                "is_cross_stablecoin": is_cross_stablecoin,
                "dyn_4h_net_pct": dyn_4h_net_pct,
                "dyn_8h_net_pct": dyn_8h_net_pct,
                "static_next_cf": static_next_cf,
                "imm_net_cf": imm_net_cf,
                "minutes_to_settlement": minutes_to_settlement,
                "next_settlement_time": next_settlement_time,
                "idx_diff_pct": idx_diff_pct,
                "vol": vol,
                "rt_fee_pct": rt_fee_pct,
                "coarse_book_width": coarse_book_width,
                "coarse_friction": coarse_friction,
                "reversion_anchor": reversion_anchor,
                "coarse_rev_room": coarse_rev_room,
                "coarse_net": coarse_net,
                "flags": flags,
            })

        # 每轮最多 Top-3 候选并发执行 500U depth20 复核（总预算 <= 2.0s）
        pre_candidates.sort(
            key=lambda x: (1 if not x["is_incumbent"] else 0, float(x["coarse_score"])),
            reverse=True,
        )
        max_depth_checks = max(0, int(th.interval_max_depth_checks_per_round))
        top_items = pre_candidates[:max_depth_checks]
        overflow_items = pre_candidates[max_depth_checks:]

        for item in overflow_items:
            watch_items.append(
                _build_interval_cand(
                    trigger_mode=item["trigger_mode"],
                    tier="WATCH",
                    opp=item["opp"],
                    buy_mkt=item["buy_mkt"],
                    sell_mkt=item["sell_mkt"],
                    buy_proj=item["buy_proj"],
                    sell_proj=item["sell_proj"],
                    buy_tr=item["buy_tr"],
                    sell_tr=item["sell_tr"],
                    catalyst_leg=item["catalyst_leg"],
                    catalyst_tr=item["catalyst_tr"],
                    event_label=item["event_label"],
                    trigger_tag=item["trigger_tag"],
                    is_confirmed_source=item["is_confirmed_source"],
                    is_locked_okx=item["is_locked_okx"],
                    peer_co_escalating=item["peer_co_escalating"],
                    opposing_note=item["opposing_note"],
                    regime=item["regime"],
                    fwd_stats=item["fwd_stats"],
                    is_cross_stablecoin=item["is_cross_stablecoin"],
                    dyn_4h_net_pct=item["dyn_4h_net_pct"],
                    dyn_8h_net_pct=item["dyn_8h_net_pct"],
                    static_next_cf=item["static_next_cf"],
                    imm_net_cf=item["imm_net_cf"],
                    minutes_to_settlement=item["minutes_to_settlement"],
                    next_settlement_time=item["next_settlement_time"],
                    idx_diff_pct=item["idx_diff_pct"],
                    vol=item["vol"],
                    ladder=None,
                    exec_open_500_pct=None,
                    exec_close_500_pct=None,
                    book_width_500_pct=item["coarse_book_width"],
                    rt_fee_pct=item["rt_fee_pct"],
                    rt_friction_pct=item["coarse_friction"],
                    reversion_anchor_pct=item["reversion_anchor"],
                    reversion_net_room_pct=item["coarse_rev_room"],
                    net_edge_pct=item["coarse_net"],
                    red_flags=item["flags"],
                    score=item["coarse_score"],
                )
            )

        ladders: list[NotionalLadderResult | None] = [None] * len(top_items)
        if self.orderbook_validator is not None and top_items:
            depth_budget_s = max(0.2, float(th.interval_depth_total_timeout_seconds))

            async def _fetch_iv_depth(target_opp: Opportunity) -> NotionalLadderResult | None:
                try:
                    return await asyncio.wait_for(
                        self.orderbook_validator.evaluate_notional_ladder(  # type: ignore[union-attr]
                            target_opp,
                            risk_settings,
                            notionals=DEFAULT_LADDER_NOTIONALS,
                            leg_timeout_seconds=min(1.8, depth_budget_s),
                        ),
                        timeout=depth_budget_s,
                    )
                except Exception:  # noqa: BLE001
                    return None

            gathered = await asyncio.gather(
                *(_fetch_iv_depth(item["opp"]) for item in top_items),
                return_exceptions=True,
            )
            for idx, res in enumerate(gathered):
                if isinstance(res, NotionalLadderResult):
                    ladders[idx] = res

        raw_actionable: list[SemiAutoSignalCandidate] = []
        for item, ladder in zip(top_items, ladders, strict=True):
            opp = item["opp"]
            trigger_mode = item["trigger_mode"]
            buy_mkt = item["buy_mkt"]
            sell_mkt = item["sell_mkt"]
            flags = list(item["flags"])
            rt_fee = float(item["rt_fee_pct"])
            dyn_4h = float(item["dyn_4h_net_pct"])
            dyn_8h = float(item["dyn_8h_net_pct"])
            static_next_cf = item["static_next_cf"]
            reversion_anchor = float(item["reversion_anchor"])
            passed = True
            exec_open_500: float | None = None
            exec_close_500: float | None = None
            book_width_500 = float(item["coarse_book_width"])
            rt_friction = float(item["coarse_friction"])
            rev_room: float | None = item["coarse_rev_room"]

            if self.orderbook_validator is None or ladder is None or not ladder.ok:
                passed = False
                flags.append(
                    EventIntelRedFlag(
                        code="INTERVAL_DEPTH_UNAVAILABLE",
                        severity="warning",
                        title="500U 深度复核不可用",
                        detail="未获取有效双簿 depth20 阶梯，周期切换信号已降级观察",
                    ).to_dict()
                )
            else:
                tier_500 = self._pick_reference_tier(ladder, 500.0)
                if (
                    tier_500 is None
                    or not tier_500.fully_filled
                    or tier_500.executable_open_pct is None
                    or not isfinite(tier_500.executable_open_pct)
                ):
                    passed = False
                    flags.append(
                        EventIntelRedFlag(
                            code="INTERVAL_DEPTH_INSUFFICIENT",
                            severity="warning",
                            title="500U 双簿深度不足",
                            detail="500U 档位未完整成交，周期切换信号已降级观察",
                        ).to_dict()
                    )
                elif (
                    not ladder.reverse_fully_filled
                    or ladder.reverse_buy_vwap is None
                    or ladder.reverse_sell_vwap is None
                    or not isfinite(ladder.reverse_buy_vwap)
                    or not isfinite(ladder.reverse_sell_vwap)
                    or (ladder.reverse_buy_vwap + ladder.reverse_sell_vwap) <= 0
                ):
                    passed = False
                    flags.append(
                        EventIntelRedFlag(
                            code="INTERVAL_REVERSE_DEPTH_THIN",
                            severity="warning",
                            title="反向 500U 平仓深度不足",
                            detail="反向平仓 500U 档未吃满，平仓滑点不可控，已降级观察",
                        ).to_dict()
                    )
                else:
                    if (
                        tier_500.buy_vwap is not None
                        and tier_500.sell_vwap is not None
                        and isfinite(tier_500.buy_vwap)
                        and isfinite(tier_500.sell_vwap)
                        and (tier_500.buy_vwap + tier_500.sell_vwap) > 0
                    ):
                        exec_open_500 = (
                            2.0 * (tier_500.sell_vwap - tier_500.buy_vwap)
                            / (tier_500.buy_vwap + tier_500.sell_vwap)
                            * 100.0
                        )
                    else:
                        exec_open_500 = float(tier_500.executable_open_pct)
                    exec_close_500 = (
                        2.0 * (ladder.reverse_buy_vwap - ladder.reverse_sell_vwap)
                        / (ladder.reverse_buy_vwap + ladder.reverse_sell_vwap)
                        * 100.0
                    )
                    book_width_500 = max(0.0, exec_close_500 - exec_open_500)
                    rt_friction = book_width_500 + rt_fee
                    exit_width = book_width_500 * 0.5

                    if trigger_mode == INTERVAL_ACCEL_TRIGGER_MODE:
                        imm_cf_val = item["imm_net_cf"]
                        if exec_open_500 < th.interval_accel_hard_min_open_spread_pct:
                            passed = False
                            flags.append(
                                EventIntelRedFlag(
                                    code="INTERVAL_ACCEL_CHASE_BLOCKED",
                                    severity="warning",
                                    title="开仓盘口倒挂禁追高",
                                    detail=f"500U 可执行基差 {exec_open_500:+.2f}% < {th.interval_accel_hard_min_open_spread_pct:+.2f}%",
                                ).to_dict()
                            )
                        elif dyn_4h <= 0.0 or (imm_cf_val is not None and float(imm_cf_val) <= 0.0):
                            passed = False
                            flags.append(
                                EventIntelRedFlag(
                                    code="INTERVAL_ACCEL_ADVERSE_FUNDING",
                                    severity="warning",
                                    title="周期加速净资费非正",
                                    detail=(
                                        f"动态 4h 净息 {dyn_4h:+.2f}% / 下期净息 "
                                        f"{(float(imm_cf_val) if imm_cf_val is not None else 0.0):+.2f}% <= 0"
                                    ),
                                ).to_dict()
                            )
                        elif (exec_open_500 + dyn_4h - rt_friction) <= 0.0:
                            passed = False
                            flags.append(
                                EventIntelRedFlag(
                                    code="INTERVAL_ACCEL_NET_EDGE_NEGATIVE",
                                    severity="warning",
                                    title="周期加速综合净边际非正",
                                    detail=(
                                        f"500U 基差 {exec_open_500:+.2f}% + 4h 净息 {dyn_4h:+.2f}% - 摩擦 {rt_friction:.2f}% <= 0"
                                    ),
                                ).to_dict()
                            )
                        elif (
                            exec_open_500 < th.interval_accel_min_open_spread_pct
                            and (dyn_4h - rt_fee - book_width_500) < th.interval_accel_alt_min_4h_net_after_friction_pct
                        ):
                            passed = False
                            flags.append(
                                EventIntelRedFlag(
                                    code="INTERVAL_ACCEL_EDGE_INSUFFICIENT",
                                    severity="warning",
                                    title="周期加速净边际不足",
                                    detail=(
                                        f"500U 基差 {exec_open_500:+.2f}% < +{th.interval_accel_min_open_spread_pct:.2f}% 且 "
                                        f"4h 扣摩擦净息 {dyn_4h - rt_friction:+.2f}% < +{th.interval_accel_alt_min_4h_net_after_friction_pct:.2f}%"
                                    ),
                                ).to_dict()
                            )
                        if passed and item["is_locked_okx"]:
                            okx_floor = (
                                exec_open_500
                                - max(0.0, reversion_anchor + exit_width)
                                + float(static_next_cf if static_next_cf is not None else 0.0)
                                - rt_fee
                            )
                            if okx_floor < th.interval_accel_okx_locked_min_floor_pct:
                                passed = False
                                flags.append(
                                    EventIntelRedFlag(
                                        code="OKX_LOCKED_FLOOR_INSUFFICIENT",
                                        severity="warning",
                                        title="OKX 锁死单期保底不足",
                                        detail=f"保底净值 {okx_floor:+.2f}% < +{th.interval_accel_okx_locked_min_floor_pct:.2f}%",
                                    ).to_dict()
                                )
                    else:
                        min_rev_open = th.interval_revert_min_open_spread_pct + (
                            th.interval_revert_cross_stablecoin_extra_open_pct if item["is_cross_stablecoin"] else 0.0
                        )
                        rev_room = (
                            exec_open_500
                            - max(0.0, reversion_anchor + exit_width)
                            - rt_fee
                            + min(0.0, dyn_4h)
                        )
                        if exec_open_500 < min_rev_open:
                            passed = False
                            flags.append(
                                EventIntelRedFlag(
                                    code="INTERVAL_REVERT_OPEN_INSUFFICIENT",
                                    severity="warning",
                                    title="500U 回归开仓基差不足",
                                    detail=f"500U 基差 {exec_open_500:+.2f}% < +{min_rev_open:.2f}%",
                                ).to_dict()
                            )
                        elif book_width_500 > th.interval_revert_max_book_width_500_pct:
                            passed = False
                            flags.append(
                                EventIntelRedFlag(
                                    code="INTERVAL_REVERT_BOOK_TOO_WIDE",
                                    severity="warning",
                                    title="500U 盘口宽度超限",
                                    detail=f"500U 盘口宽 {book_width_500:.2f}% > {th.interval_revert_max_book_width_500_pct:.2f}%",
                                ).to_dict()
                            )
                        elif rev_room < th.interval_revert_min_reversion_net_room_pct:
                            passed = False
                            flags.append(
                                EventIntelRedFlag(
                                    code="INTERVAL_REVERT_ROOM_INSUFFICIENT",
                                    severity="warning",
                                    title="扣除回归锚后净空间不足",
                                    detail=f"回归净空间 {rev_room:+.2f}% < +{th.interval_revert_min_reversion_net_room_pct:.2f}%",
                                ).to_dict()
                            )

            if passed and self.open_gate_index is not None:
                b_probe, s_probe = await self.open_gate_index.probe_route_live(
                    buy_exchange=opp.buy_exchange,
                    buy_market_type="future",
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type="future",
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    buy_dex=opp.buy_dex or buy_mkt.dex,
                    sell_dex=opp.sell_dex or sell_mkt.dex,
                    now=current,
                )
                gate_post = self._evaluate_route_open_gate(
                    sym_markets=markets_by_sym.get(opp.symbol.upper(), []),
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=MarketType.FUTURE,
                    buy_raw_symbol=opp.buy_raw_symbol or buy_mkt.raw_symbol,
                    buy_ask=opp.buy_ask,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=MarketType.FUTURE,
                    sell_raw_symbol=opp.sell_raw_symbol or sell_mkt.raw_symbol,
                    sell_bid=opp.sell_bid,
                    buy_bid=opp.buy_bid,
                    sell_ask=opp.sell_ask,
                    buy_price_multiplier=opp.buy_price_multiplier,
                    sell_price_multiplier=opp.sell_price_multiplier,
                    buy_dex=opp.buy_dex or buy_mkt.dex,
                    sell_dex=opp.sell_dex or sell_mkt.dex,
                    buy_market=buy_mkt,
                    sell_market=sell_mkt,
                    regime=item["regime"],
                    buy_probe=b_probe,
                    sell_probe=s_probe,
                    now=current,
                )
                if gate_post is not None:
                    g_flags = [*gate_post.hard_flags(), *gate_post.soft_warnings()]
                    if g_flags:
                        flags = _insert_open_gate_flags(flags, g_flags)
                    if gate_post.is_blocked:
                        passed = False

            eff_open = exec_open_500 if exec_open_500 is not None else float(opp.open_spread_pct)
            min_depth_val = float(ladder.min_depth_usdt) if (ladder is not None and ladder.min_depth_usdt is not None) else float(opp.min_open_depth_usdt or 500.0)
            if trigger_mode == INTERVAL_ACCEL_TRIGGER_MODE:
                final_net = dyn_4h - rt_friction
                final_score = _score_interval_accel(
                    exec_open_500_pct=eff_open,
                    dyn_4h_net_after_friction_pct=final_net,
                    min_depth_usdt=min_depth_val,
                    volume_24h_usdt=float(item["vol"]),
                    is_locked_okx=bool(item["is_locked_okx"]),
                )
            else:
                final_net = float(rev_room if rev_room is not None else item["coarse_net"])
                final_score = _score_interval_revert(
                    reversion_net_room_pct=final_net,
                    dyn_8h_net_cf_pct=dyn_8h,
                    min_depth_usdt=min_depth_val,
                    volume_24h_usdt=float(item["vol"]),
                )

            if passed and self.semi_interval_transition_mode == "active":
                raw_actionable.append(
                    _build_interval_cand(
                        trigger_mode=trigger_mode,
                        tier="ACTIONABLE",
                        opp=opp,
                        buy_mkt=buy_mkt,
                        sell_mkt=sell_mkt,
                        buy_proj=item["buy_proj"],
                        sell_proj=item["sell_proj"],
                        buy_tr=item["buy_tr"],
                        sell_tr=item["sell_tr"],
                        catalyst_leg=item["catalyst_leg"],
                        catalyst_tr=item["catalyst_tr"],
                        event_label=item["event_label"],
                        trigger_tag=item["trigger_tag"],
                        is_confirmed_source=True,
                        is_locked_okx=bool(item["is_locked_okx"]),
                        peer_co_escalating=bool(item["peer_co_escalating"]),
                        opposing_note=item["opposing_note"],
                        regime=item["regime"],
                        fwd_stats=item["fwd_stats"],
                        is_cross_stablecoin=item["is_cross_stablecoin"],
                        dyn_4h_net_pct=dyn_4h,
                        dyn_8h_net_pct=dyn_8h,
                        static_next_cf=static_next_cf,
                        imm_net_cf=item["imm_net_cf"],
                        minutes_to_settlement=item["minutes_to_settlement"],
                        next_settlement_time=item["next_settlement_time"],
                        idx_diff_pct=item["idx_diff_pct"],
                        vol=float(item["vol"]),
                        ladder=ladder,
                        exec_open_500_pct=exec_open_500,
                        exec_close_500_pct=exec_close_500,
                        book_width_500_pct=book_width_500,
                        rt_fee_pct=rt_fee,
                        rt_friction_pct=rt_friction,
                        reversion_anchor_pct=reversion_anchor,
                        reversion_net_room_pct=rev_room,
                        net_edge_pct=final_net,
                        red_flags=flags,
                        score=final_score,
                        would_be_actionable=True,
                    )
                )
            else:
                watch_items.append(
                    _build_interval_cand(
                        trigger_mode=trigger_mode,
                        tier="WATCH",
                        opp=opp,
                        buy_mkt=buy_mkt,
                        sell_mkt=sell_mkt,
                        buy_proj=item["buy_proj"],
                        sell_proj=item["sell_proj"],
                        buy_tr=item["buy_tr"],
                        sell_tr=item["sell_tr"],
                        catalyst_leg=item["catalyst_leg"],
                        catalyst_tr=item["catalyst_tr"],
                        event_label=item["event_label"],
                        trigger_tag=item["trigger_tag"],
                        is_confirmed_source=bool(item["is_confirmed_source"]),
                        is_locked_okx=bool(item["is_locked_okx"]),
                        peer_co_escalating=bool(item["peer_co_escalating"]),
                        opposing_note=item["opposing_note"],
                        regime=item["regime"],
                        fwd_stats=item["fwd_stats"],
                        is_cross_stablecoin=item["is_cross_stablecoin"],
                        dyn_4h_net_pct=dyn_4h,
                        dyn_8h_net_pct=dyn_8h,
                        static_next_cf=static_next_cf,
                        imm_net_cf=item["imm_net_cf"],
                        minutes_to_settlement=item["minutes_to_settlement"],
                        next_settlement_time=item["next_settlement_time"],
                        idx_diff_pct=item["idx_diff_pct"],
                        vol=float(item["vol"]),
                        ladder=ladder,
                        exec_open_500_pct=exec_open_500,
                        exec_close_500_pct=exec_close_500,
                        book_width_500_pct=book_width_500,
                        rt_fee_pct=rt_fee,
                        rt_friction_pct=rt_friction,
                        reversion_anchor_pct=reversion_anchor,
                        reversion_net_room_pct=rev_room,
                        net_edge_pct=final_net,
                        red_flags=flags,
                        score=final_score if passed else max(5.0, final_score - 15.0),
                        would_be_actionable=passed,
                    )
                )

        if self._runtime_mutes or self._runtime_muted_exchanges:
            filter_now = datetime.now(UTC)
            raw_actionable = [c for c in raw_actionable if not self._matches_runtime_mutes(c, filter_now)]
            watch_items = [c for c in watch_items if not self._matches_runtime_mutes(c, filter_now)]

        actionable: list[SemiAutoSignalCandidate] = []
        cooldown_suppressed: list[SemiAutoSignalCandidate] = []
        if raw_actionable:
            iv_blocked_keys, iv_blocked_legs, iv_block_reasons = await self._collect_blocked_incumbents(
                "FUNDING_CARRY", active_by_group, markets_by_sym, now=current
            )
            actionable = await self._dedupe_and_persist_group_winners(
                "FUNDING_CARRY",
                raw_actionable,
                active_by_group,
                now_ms=now_ms,
                suppressed_out=cooldown_suppressed,
                incumbent_blocked_keys=iv_blocked_keys,
                incumbent_blocked_legs_map=iv_blocked_legs,
                incumbent_block_reasons=iv_block_reasons,
            )
        if cooldown_suppressed:
            watch_items.extend(cooldown_suppressed)

        watch_items.sort(key=lambda item: item.score, reverse=True)
        dedup_interval_watch: list[SemiAutoSignalCandidate] = []
        seen_ids: set[str] = set()
        for item in watch_items:
            if item.signal_id in seen_ids:
                continue
            seen_ids.add(item.signal_id)
            dedup_interval_watch.append(item)
            if len(dedup_interval_watch) >= MAX_WATCH_IN_MEMORY:
                break
        self._interval_watch_queue = dedup_interval_watch
        self._record_recent_watch(dedup_interval_watch)
        return actionable

    async def reconcile_active_signals(
        self,
        opportunities: list[Opportunity],
        *,
        markets: list[MarketSnapshot] | None = None,
        risk_settings: RiskSettings | None = None,
        funding_settings: FundingArbitrageSettings | None = None,
        fee_settings: FeeSettings | None = None,
        trading_schedule: Any = None,
        now: datetime | None = None,
        budget: Any = None,
    ) -> int:
        """每 5s 巡检全部 ACTIVE 信号（按 status='ACTIVE' 索引查询防漏检）：到期、禁所/静音、价差/资费回落、硬红灯或转入错配僵局立即标 pending_dismiss。"""
        if self.repo is None:
            return 0
        current = now or datetime.now(UTC)
        now_ms = int(current.timestamp() * 1000)
        now_s = int(current.timestamp())
        resolved_f_settings = funding_settings or FundingArbitrageSettings()
        resolved_fee_settings = fee_settings or FeeSettings()
        active = await self.repo.list_status_active(limit=500)
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        markets_by_sym: dict[str, list[MarketSnapshot]] = {}
        if markets:
            for m in markets:
                markets_by_sym.setdefault(m.symbol.upper(), []).append(m)
        opp_by_route: dict[str, Opportunity] = {}
        for opp in opportunities:
            rk = baseline_route_key(
                opp.type.value,
                opp.symbol,
                opp.buy_exchange,
                opp.buy_market_type.value,
                opp.sell_exchange,
                opp.sell_market_type.value,
            )
            opp_by_route[rk] = opp

        dismissed = 0
        seen_active_ids: set[str] = set()
        confirm_ticks = max(1, int(self.thresholds.invalidation_confirm_ticks))
        sym_transitions_cache: dict[str, dict[tuple[str, str], LegIntervalTransitionState]] = {}

        def _sym_tr_map(sym_key: str) -> dict[tuple[str, str], LegIntervalTransitionState]:
            su = sym_key.upper()
            if su not in sym_transitions_cache:
                sym_transitions_cache[su] = self._get_symbol_transitions(
                    markets_by_sym.get(su, []),
                    trading_schedule=trading_schedule,
                    now=current,
                )
            return sym_transitions_cache[su]

        def _merge_closing_flag(
            existing_flags: Any,
            closing_flag: dict[str, Any] | None,
        ) -> tuple[list[dict[str, Any]], bool]:
            base = [dict(f) for f in existing_flags if isinstance(f, dict)] if isinstance(existing_flags, (list, tuple)) else []
            had = any(f.get("code") == INTERVAL_REVERT_WINDOW_CLOSING_FLAG_CODE for f in base)
            cleaned = [f for f in base if f.get("code") != INTERVAL_REVERT_WINDOW_CLOSING_FLAG_CODE]
            if closing_flag is not None:
                cleaned.append(closing_flag)
                changed = (not had) or any(
                    f.get("code") == INTERVAL_REVERT_WINDOW_CLOSING_FLAG_CODE and f.get("detail") != closing_flag.get("detail")
                    for f in base
                )
                return cleaned, changed
            return cleaned, had

        # P1-3: 循环前收集活跃信号去重路线，以 Semaphore(4) 并发预热权威限价探针（依赖 Single-Flight 合并，消除循环内串行阻塞）
        prewarmed_route_probes: dict[
            tuple[str, str, str | None, str | None, str, str, str | None, str | None],
            tuple[LivePriceLimitSnapshot | None, LivePriceLimitSnapshot | None],
        ] = {}
        if self.open_gate_index is not None and markets is not None and active:
            unique_probe_routes: list[
                tuple[str, str, str | None, str | None, str, str, str | None, str | None]
            ] = []
            seen_probe_routes: set[
                tuple[str, str, str | None, str | None, str, str, str | None, str | None]
            ] = set()
            for sig in active:
                if sig.get("status") != "ACTIVE" or int(sig.get("expires_at_ms") or 0) <= now_ms:
                    continue
                r = sig.get("route") or {}
                b_ex_p = str(r.get("buy_exchange", "")).lower()
                s_ex_p = str(r.get("sell_exchange", "")).lower()
                if venues_match_any(
                    effective_excluded, b_ex_p, r.get("buy_hl_dex"), r.get("buy_raw_symbol")
                ) or venues_match_any(
                    effective_excluded, s_ex_p, r.get("sell_hl_dex"), r.get("sell_raw_symbol")
                ):
                    continue
                route_key_p = (
                    b_ex_p,
                    str(r.get("buy_market_type") or "future").lower(),
                    r.get("buy_raw_symbol"),
                    r.get("buy_hl_dex"),
                    s_ex_p,
                    str(r.get("sell_market_type") or "future").lower(),
                    r.get("sell_raw_symbol"),
                    r.get("sell_hl_dex"),
                )
                if route_key_p not in seen_probe_routes:
                    seen_probe_routes.add(route_key_p)
                    unique_probe_routes.append(route_key_p)
            if unique_probe_routes:
                probe_sem = asyncio.Semaphore(4)

                async def _prewarm_route(
                    rk_item: tuple[str, str, str | None, str | None, str, str, str | None, str | None],
                ) -> tuple[
                    tuple[str, str, str | None, str | None, str, str, str | None, str | None],
                    tuple[LivePriceLimitSnapshot | None, LivePriceLimitSnapshot | None],
                ]:
                    async with probe_sem:
                        try:
                            res = await self.open_gate_index.probe_route_live(  # type: ignore[union-attr]
                                buy_exchange=rk_item[0],
                                buy_market_type=rk_item[1],
                                buy_raw_symbol=rk_item[2],
                                sell_exchange=rk_item[4],
                                sell_market_type=rk_item[5],
                                sell_raw_symbol=rk_item[6],
                                buy_dex=rk_item[3],
                                sell_dex=rk_item[7],
                                now=current,
                            )
                            return rk_item, res
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001 - 单路线预热降级绝不阻断活跃信号巡检
                            return rk_item, (None, None)

                warm_results = await asyncio.gather(*(_prewarm_route(item) for item in unique_probe_routes))
                for rk_item, res_pair in warm_results:
                    prewarmed_route_probes[rk_item] = res_pair

        from app.runtime.cooperative import YieldBudget
        from app.runtime.perf_flags import perf_yield_ms

        eff_budget = budget if budget is not None else YieldBudget(budget_ms=perf_yield_ms())
        for sig_idx, sig in enumerate(active):
            if sig_idx > 0 and sig_idx % 8 == 0:
                await eff_budget.maybe_yield()
            if sig["status"] != "ACTIVE":
                continue
            sig_id = str(sig["signal_id"])
            if int(sig["expires_at_ms"]) <= now_ms:
                self._spread_drop_streaks.pop(sig_id, None)
                self._funding_drop_streaks.pop(sig_id, None)
                self._interval_drop_streaks.pop(sig_id, None)
                await self.repo.mark_pending_dismiss(
                    sig_id, status="EXPIRED", reason="已超过有效时间窗口", now_ms=now_ms
                )
                dismissed += 1
                continue

            route = sig["route"]
            buy_ex = str(route.get("buy_exchange", "")).lower()
            sell_ex = str(route.get("sell_exchange", "")).lower()
            if venues_match_any(
                effective_excluded, buy_ex, route.get("buy_hl_dex"), route.get("buy_raw_symbol")
            ) or venues_match_any(
                effective_excluded, sell_ex, route.get("sell_hl_dex"), route.get("sell_raw_symbol")
            ):
                self._spread_drop_streaks.pop(sig_id, None)
                self._funding_drop_streaks.pop(sig_id, None)
                self._interval_drop_streaks.pop(sig_id, None)
                await self.repo.mark_pending_dismiss(
                    sig_id, status="INVALIDATED", reason="交易所已被排除/忽略", now_ms=now_ms
                )
                dismissed += 1
                continue
            if risk_settings is not None:
                if symbol_is_excluded(sig["symbol"], risk_settings):
                    self._spread_drop_streaks.pop(sig_id, None)
                    self._funding_drop_streaks.pop(sig_id, None)
                    await self.repo.mark_pending_dismiss(
                        sig_id, status="INVALIDATED", reason="标的已加入排除黑名单", now_ms=now_ms
                    )
                    dismissed += 1
                    continue
                if route_is_muted(
                    str(sig["symbol"]),
                    buy_ex,
                    sell_ex,
                    risk_settings,
                    current,
                    buy_hl_dex=route.get("buy_hl_dex"),
                    sell_hl_dex=route.get("sell_hl_dex"),
                    buy_raw_symbol=route.get("buy_raw_symbol"),
                    sell_raw_symbol=route.get("sell_raw_symbol"),
                ):
                    self._spread_drop_streaks.pop(sig_id, None)
                    self._funding_drop_streaks.pop(sig_id, None)
                    await self.repo.mark_pending_dismiss(
                        sig_id, status="DISMISSED", reason="路线已处于静音名单", now_ms=now_ms
                    )
                    dismissed += 1
                    continue

            intel_ctx = self.event_intel.get_symbol_context(
                sig["symbol"],
                exchanges=(buy_ex, sell_ex),
                buy_raw_symbol=route.get("buy_raw_symbol"),
                sell_raw_symbol=route.get("sell_raw_symbol"),
                buy_hl_dex=route.get("buy_hl_dex"),
                sell_hl_dex=route.get("sell_hl_dex"),
                now_ms=now_ms,
            )
            if any(f.severity == "hard" for f in intel_ctx.red_flags):
                titles = "、".join(f.title for f in intel_ctx.red_flags if f.severity == "hard")
                self._spread_drop_streaks.pop(sig_id, None)
                self._funding_drop_streaks.pop(sig_id, None)
                self._price_limit_block_streaks.pop(sig_id, None)
                await self.repo.mark_pending_dismiss(
                    sig_id, status="INVALIDATED", reason=f"触发防雷硬红灯：{titles}", now_ms=now_ms
                )
                if sig.get("group_key"):
                    self.thesis_fsm._groups.pop(str(sig["symbol"]).upper(), None)
                dismissed += 1
                continue

            if self.dividend_index is not None:
                rec_metrics = sig.get("metrics") if isinstance(sig.get("metrics"), dict) else {}
                rec_div = self.dividend_index.evaluate_route(
                    sig["symbol"],
                    buy_exchange=buy_ex,
                    buy_market_type=str(route.get("buy_market_type") or "future"),
                    buy_raw_symbol=route.get("buy_raw_symbol"),
                    buy_hl_dex=route.get("buy_hl_dex"),
                    sell_exchange=sell_ex,
                    sell_market_type=str(route.get("sell_market_type") or "future"),
                    sell_raw_symbol=route.get("sell_raw_symbol"),
                    sell_hl_dex=route.get("sell_hl_dex"),
                    buy_premium_pct=rec_metrics.get("buy_premium_pct"),
                    sell_premium_pct=rec_metrics.get("sell_premium_pct"),
                    buy_funding_rate_pct=rec_metrics.get("buy_funding_rate_pct"),
                    sell_funding_rate_pct=rec_metrics.get("sell_funding_rate_pct"),
                    buy_funding_interval_hours=rec_metrics.get("buy_funding_interval_hours"),
                    sell_funding_interval_hours=rec_metrics.get("sell_funding_interval_hours"),
                    open_spread_pct=rec_metrics.get("open_spread_pct"),
                    now=current,
                )
                if rec_div.triggered:
                    self._spread_drop_streaks.pop(sig_id, None)
                    self._funding_drop_streaks.pop(sig_id, None)
                    self._price_limit_block_streaks.pop(sig_id, None)
                    await self.repo.mark_pending_dismiss(
                        sig_id,
                        status="INVALIDATED",
                        reason=f"{rec_div.label}：{rec_div.summary[:120]}",
                        now_ms=now_ms,
                    )
                    if sig.get("group_key"):
                        self.thesis_fsm._groups.pop(str(sig["symbol"]).upper(), None)
                    dismissed += 1
                    continue

            if self.open_gate_index is not None and markets is not None:
                rec_buy_mt = str(route.get("buy_market_type") or "future").lower()
                rec_sell_mt = str(route.get("sell_market_type") or "future").lower()
                rec_buy_raw = route.get("buy_raw_symbol")
                rec_sell_raw = route.get("sell_raw_symbol")
                rec_buy_dex = route.get("buy_hl_dex")
                rec_sell_dex = route.get("sell_hl_dex")
                rec_probe_key = (
                    buy_ex,
                    rec_buy_mt,
                    rec_buy_raw,
                    rec_buy_dex,
                    sell_ex,
                    rec_sell_mt,
                    rec_sell_raw,
                    rec_sell_dex,
                )
                if rec_probe_key in prewarmed_route_probes:
                    rec_b_probe, rec_s_probe = prewarmed_route_probes[rec_probe_key]
                else:
                    rec_b_probe, rec_s_probe = await self.open_gate_index.probe_route_live(
                        buy_exchange=buy_ex,
                        buy_market_type=rec_buy_mt,
                        buy_raw_symbol=rec_buy_raw,
                        sell_exchange=sell_ex,
                        sell_market_type=rec_sell_mt,
                        sell_raw_symbol=rec_sell_raw,
                        buy_dex=rec_buy_dex,
                        sell_dex=rec_sell_dex,
                        now=current,
                    )
                rec_rk = baseline_route_key(
                    sig["pair_type"],
                    sig["symbol"],
                    buy_ex,
                    rec_buy_mt,
                    sell_ex,
                    rec_sell_mt,
                )
                rec_opp = opp_by_route.get(rec_rk)
                gate_live = self._evaluate_route_open_gate(
                    sym_markets=markets_by_sym.get(str(sig["symbol"]).upper(), []),
                    buy_exchange=buy_ex,
                    buy_market_type=rec_buy_mt,
                    buy_raw_symbol=rec_buy_raw,
                    buy_ask=rec_opp.buy_ask if rec_opp is not None else None,
                    sell_exchange=sell_ex,
                    sell_market_type=rec_sell_mt,
                    sell_raw_symbol=rec_sell_raw,
                    sell_bid=rec_opp.sell_bid if rec_opp is not None else None,
                    buy_bid=rec_opp.buy_bid if rec_opp is not None else None,
                    sell_ask=rec_opp.sell_ask if rec_opp is not None else None,
                    buy_price_multiplier=rec_opp.buy_price_multiplier if rec_opp is not None else None,
                    sell_price_multiplier=rec_opp.sell_price_multiplier if rec_opp is not None else None,
                    buy_dex=rec_buy_dex,
                    sell_dex=rec_sell_dex,
                    buy_probe=rec_b_probe,
                    sell_probe=rec_s_probe,
                    now=current,
                    block_headroom_pct=OPEN_GATE_ACTIVE_DISMISS_HEADROOM_PCT,
                    include_volatile_warning=False,
                )
                if gate_live is not None and (gate_live.is_discrete_blocked or gate_live.is_hard_price_breach):
                    self._spread_drop_streaks.pop(sig_id, None)
                    self._funding_drop_streaks.pop(sig_id, None)
                    self._price_limit_block_streaks.pop(sig_id, None)
                    await self.repo.mark_pending_dismiss(
                        sig_id,
                        status="INVALIDATED",
                        reason=f"开仓门禁阻断：{gate_live.block_summary()}",
                        now_ms=now_ms,
                        blocked_legs=[[ex, mt] for ex, mt in gate_live.blocked_legs],
                    )
                    if sig.get("group_key"):
                        self.thesis_fsm._groups.pop(str(sig["symbol"]).upper(), None)
                    dismissed += 1
                    continue
                if gate_live is not None and gate_live.is_price_limit_blocked:
                    sig_ver = int(sig.get("source_version") or 0)
                    prev_ver, prev_cnt = self._price_limit_block_streaks.get(sig_id, (-1, 0))
                    streak = (prev_cnt + 1) if prev_ver == sig_ver else 1
                    if streak >= 2:
                        self._spread_drop_streaks.pop(sig_id, None)
                        self._funding_drop_streaks.pop(sig_id, None)
                        self._price_limit_block_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason=f"限价保护带阻断(连续2拍)：{gate_live.block_summary()}",
                            now_ms=now_ms,
                            blocked_legs=[[ex, mt] for ex, mt in gate_live.blocked_legs],
                        )
                        dismissed += 1
                        continue
                    self._price_limit_block_streaks[sig_id] = (sig_ver, streak)
                    seen_active_ids.add(sig_id)
                else:
                    self._price_limit_block_streaks.pop(sig_id, None)

            if sig.get("group_key"):
                # P0-b 统一波次已通过上方静音/黑名单/Event-Intel 硬红灯/开仓门禁校验，
                # 其余存续/GAP 冻结/跨结算延续交由 reconcile_unified_waves + SemiThesisStateMachine 接管，严禁触发旧 180s 机械过期
                seen_active_ids.add(sig_id)
                continue

            if sig["strategy_type"] == "SPREAD_REVERSION":
                sig_metrics = sig.get("metrics") or {}
                is_scalp_sig = bool(sig_metrics.get("short_window_scalp"))
                is_local_wave_sig = bool(
                    sig_metrics.get("high_p50_zero_funding_wave")
                    or str(sig_metrics.get("eval_track_reason") or "") == "trial_high_p50_zero_funding"
                )
                if is_scalp_sig and not self.semi_relaxed_trial_enabled:
                    self._spread_drop_streaks.pop(sig_id, None)
                    await self.repo.mark_pending_dismiss(
                        sig_id,
                        status="INVALIDATED",
                        reason="口径2试跑总开关已关闭，空窗路线自动撤旧",
                        now_ms=now_ms,
                        blocked_legs=None,
                    )
                    dismissed += 1
                    continue
                rk = baseline_route_key(
                    sig["pair_type"],
                    sig["symbol"],
                    buy_ex,
                    route.get("buy_market_type", "future"),
                    sell_ex,
                    route.get("sell_market_type", "future"),
                )
                latest = opp_by_route.get(rk)
                live_regime: ArbitrageRegimeReport | None = None
                effective_p50 = 0.0
                hw_legs: list[list[str]] = []
                # 硬陷阱判定（PRICED_IN_FUNDING_TRAP）与逆风切 1h 防守不走防抖，优先于软回落立刻撤旧，并附 blocked_legs 解锁同币健康接力
                if markets is not None:
                    sp_sym_mkts = markets_by_sym.get(str(sig["symbol"]).upper(), [])
                    sp_b_mkt = self._find_route_market(
                        sp_sym_mkts,
                        exchange=buy_ex,
                        market_type=MarketType(str(route.get("buy_market_type") or "future")),
                        raw_symbol=route.get("buy_raw_symbol"),
                        hl_dex=route.get("buy_hl_dex"),
                    )
                    sp_s_mkt = self._find_route_market(
                        sp_sym_mkts,
                        exchange=sell_ex,
                        market_type=MarketType(str(route.get("sell_market_type") or "future")),
                        raw_symbol=route.get("sell_raw_symbol"),
                        hl_dex=route.get("sell_hl_dex"),
                    )
                    if is_scalp_sig:
                        b_is_spot_sc = str(route.get("buy_market_type") or "future") == "spot"
                        s_is_spot_sc = str(route.get("sell_market_type") or "future") == "spot"
                        b_iv_sc = None if b_is_spot_sc else (
                            _positive_hours(sp_b_mkt.funding_interval_hours if sp_b_mkt is not None else None)
                            or _positive_hours(sig_metrics.get("buy_funding_interval_hours"))
                        )
                        s_iv_sc = None if s_is_spot_sc else (
                            _positive_hours(sp_s_mkt.funding_interval_hours if sp_s_mkt is not None else None)
                            or _positive_hours(sig_metrics.get("sell_funding_interval_hours"))
                        )
                        b_nt_sc = None if b_is_spot_sc else _advance_future_settlement(
                            (sp_b_mkt.funding_next_time if sp_b_mkt is not None else None)
                            or _parse_utc_datetime(sig_metrics.get("buy_next_settlement_time")),
                            b_iv_sc,
                            current,
                        )
                        s_nt_sc = None if s_is_spot_sc else _advance_future_settlement(
                            (sp_s_mkt.funding_next_time if sp_s_mkt is not None else None)
                            or _parse_utc_datetime(sig_metrics.get("sell_next_settlement_time")),
                            s_iv_sc,
                            current,
                        )
                        _nt_rec, scalp_rem_mins, _im_rec, _bs_rec, _ss_rec = _compute_immediate_settlement_snapshot(
                            buy_is_spot=b_is_spot_sc,
                            sell_is_spot=s_is_spot_sc,
                            buy_rate_pct=None,
                            sell_rate_pct=None,
                            buy_next_time=b_nt_sc,
                            sell_next_time=s_nt_sc,
                            buy_interval_hours=b_iv_sc,
                            sell_interval_hours=s_iv_sc,
                            now=current,
                        )
                        if scalp_rem_mins is not None and scalp_rem_mins < 10.0:
                            self._spread_drop_streaks.pop(sig_id, None)
                            await self.repo.mark_pending_dismiss(
                                sig_id,
                                status="INVALIDATED",
                                reason=f"结算空窗剩余 {scalp_rem_mins:.0f}m (<10m)，自然关窗1拍硬撤",
                                now_ms=now_ms,
                                blocked_legs=None,
                            )
                            dismissed += 1
                            continue
                if markets is not None and latest is not None:
                    base_st = self.baseline.stats(rk, current_spread_pct=latest.open_spread_pct, now_s=now_s)
                    sp_sym_mkts = markets_by_sym.get(latest.symbol.upper(), [])
                    sp_tr_map = _sym_tr_map(latest.symbol)
                    sp_b_mkt = self._find_route_market(
                        sp_sym_mkts,
                        exchange=buy_ex,
                        market_type=MarketType(str(route.get("buy_market_type") or "future")),
                        raw_symbol=route.get("buy_raw_symbol"),
                        hl_dex=route.get("buy_hl_dex"),
                    )
                    sp_s_mkt = self._find_route_market(
                        sp_sym_mkts,
                        exchange=sell_ex,
                        market_type=MarketType(str(route.get("sell_market_type") or "future")),
                        raw_symbol=route.get("sell_raw_symbol"),
                        hl_dex=route.get("sell_hl_dex"),
                    )
                    sp_b_tr = self._lookup_leg_transition(sp_tr_map, sp_b_mkt)
                    sp_s_tr = self._lookup_leg_transition(sp_tr_map, sp_s_mkt)
                    live_regime = analyze_arb_regime(
                        symbol=latest.symbol,
                        buy_exchange=latest.buy_exchange,
                        buy_market_type=latest.buy_market_type,
                        sell_exchange=latest.sell_exchange,
                        sell_market_type=latest.sell_market_type,
                        markets=sp_sym_mkts,
                        opp=latest,
                        buy_market=sp_b_mkt,
                        sell_market=sp_s_mkt,
                        baseline_p50_pct=base_st.p50,
                        delta_from_p50_pct=base_st.delta_from_p50_pct,
                        strategy_type="SPREAD_REVERSION",
                        memory=self.premium_funding_memory,
                        funding_rule_index=self.funding_rule_index,
                        excluded_exchanges=effective_excluded,
                        buy_transition=sp_b_tr,
                        sell_transition=sp_s_tr,
                        denoise_instant_premium=True,
                        p50_is_structural=(_structural_p50_weight(base_st) >= 0.50),
                        trading_schedule=trading_schedule,
                        now=current,
                    )
                    effective_p50 = _effective_structural_p50(base_st, regime_code=live_regime.code)
                    if is_local_wave_sig:
                        rec_4h_p50 = (
                            base_st.recent_4h_p50
                            if base_st.recent_4h_p50 is not None
                            else _finite_float(sig_metrics.get("recent_4h_p50_pct"))
                        )
                        if rec_4h_p50 is not None:
                            effective_p50 = min(effective_p50, float(rec_4h_p50))
                    hw_legs = _funding_headwind_blocked_legs(live_regime, route)
                    # 始终启用的双向防守：逆风腿进入 ESCALATING(imminent/locked_imminent) 或 JUST_ESCALATED 且动态 4h 净边际击穿 0% 立即撤旧（优先给出更精准的切频原因）
                    b_accel_hw = self._is_headwind_accel_transition(
                        sp_b_tr, side="long", leg_rate_pct=live_regime.buy_leg.effective_funding_rate_pct
                    )
                    s_accel_hw = self._is_headwind_accel_transition(
                        sp_s_tr, side="short", leg_rate_pct=live_regime.sell_leg.effective_funding_rate_pct
                    )
                    if sp_b_mkt is not None and sp_s_mkt is not None and (b_accel_hw or s_accel_hw):
                        dyn_4h_sp = (
                            float(live_regime.projected_4h_net_funding_pct)
                            if (
                                live_regime.projected_4h_net_funding_pct is not None
                                and isfinite(live_regime.projected_4h_net_funding_pct)
                            )
                            else float(live_regime.conservative_funding_drag_pct or 0.0)
                        )
                        rt_fee_sp = 2.0 * (
                            _leg_fee_pct(resolved_fee_settings, sp_b_mkt.exchange, sp_b_mkt.market_type)
                            + _leg_fee_pct(resolved_fee_settings, sp_s_mkt.exchange, sp_s_mkt.market_type)
                        )
                        if (latest.open_spread_pct + min(0.0, dyn_4h_sp) - rt_fee_sp) <= 0.0:
                            hw_leg = sp_b_tr if b_accel_hw else sp_s_tr
                            hw_ex = hw_leg.exchange.upper() if hw_leg is not None else "逆风腿"
                            accel_blocked: list[list[str]] = []
                            if b_accel_hw:
                                accel_blocked.append([sp_b_mkt.exchange.lower(), sp_b_mkt.market_type.value])
                            if s_accel_hw:
                                accel_blocked.append([sp_s_mkt.exchange.lower(), sp_s_mkt.market_type.value])
                            self._spread_drop_streaks.pop(sig_id, None)
                            await self.repo.mark_pending_dismiss(
                                sig_id,
                                status="INVALIDATED",
                                reason=f"逆风腿 {hw_ex} 临切/刚加速切 1h，动态 4h 资费拖累({dyn_4h_sp:+.2f}%)击穿净边际提前撤旧",
                                now_ms=now_ms,
                                blocked_legs=accel_blocked or hw_legs or None,
                            )
                            dismissed += 1
                            continue
                    if is_scalp_sig:
                        def _scalp_pay_leg_only() -> list[list[str]] | None:
                            legs: list[list[str]] = []
                            b_er = _finite_float(live_regime.buy_leg.effective_funding_rate_pct)
                            s_er = _finite_float(live_regime.sell_leg.effective_funding_rate_pct)
                            if b_er is not None and b_er > 0.0 and live_regime.buy_leg.market_type == "future":
                                legs.append([str(route.get("buy_exchange") or "").lower(), "future"])
                            if s_er is not None and s_er < 0.0 and live_regime.sell_leg.market_type == "future":
                                legs.append([str(route.get("sell_exchange") or "").lower(), "future"])
                            return legs or hw_legs or None

                        if _is_short_window_cap_mismatch(live_regime):
                            self._spread_drop_streaks.pop(sig_id, None)
                            await self.repo.mark_pending_dismiss(
                                sig_id,
                                status="INVALIDATED",
                                reason="空窗路线封顶错配恶化（收息腿逼近封顶且付息腿封顶更宽），1拍硬撤",
                                now_ms=now_ms,
                                blocked_legs=_scalp_pay_leg_only(),
                            )
                            dismissed += 1
                            continue
                        if sp_b_mkt is not None and sp_s_mkt is not None:
                            g_b_sc, g_s_sc = self._apply_funding_reset_guard_to_pair(sp_b_mkt, sp_s_mkt, live_regime)
                            tail_live = _compute_short_window_tail_60m(
                                g_b_sc,
                                g_s_sc,
                                sp_sym_mkts,
                                sp_b_tr,
                                sp_s_tr,
                                trading_schedule=trading_schedule,
                                now=current,
                            )
                            live_fee_pre = max(0.0, float(latest.open_spread_pct) - float(latest.fee_adjusted_open_pct))
                            if tail_live is not None and (
                                tail_live < -1.00
                                or (float(latest.open_spread_pct) - live_fee_pre + tail_live) < 0.50
                            ):
                                self._spread_drop_streaks.pop(sig_id, None)
                                await self.repo.mark_pending_dismiss(
                                    sig_id,
                                    status="INVALIDATED",
                                    reason=f"空窗路线 60m 聚合尾险击穿（{tail_live:+.2f}%），1拍硬撤",
                                    now_ms=now_ms,
                                    blocked_legs=_scalp_pay_leg_only(),
                                )
                                dismissed += 1
                                continue
                    elif live_regime.code == "PRICED_IN_FUNDING_TRAP":
                        self._spread_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason="转入高溢价资费错配僵局（正反皆不宜）",
                            now_ms=now_ms,
                            blocked_legs=hw_legs or None,
                        )
                        dismissed += 1
                        continue
                elif is_local_wave_sig:
                    rec_4h_p50 = _finite_float(sig_metrics.get("recent_4h_p50_pct"))
                    if rec_4h_p50 is not None:
                        effective_p50 = float(rec_4h_p50)

                trigger_spread = _finite_float(sig["metrics"].get("open_spread_pct")) or 0.0
                invalidation_floor = max(
                    self.thresholds.min_spread_pct * self.thresholds.invalidation_spread_ratio,
                    trigger_spread * self.thresholds.invalidation_spread_ratio,
                )
                live_est_fee = (
                    max(0.0, float(latest.open_spread_pct) - float(latest.fee_adjusted_open_pct))
                    if latest is not None
                    else 0.0
                )
                if effective_p50 > 0.0:
                    invalidation_floor = max(invalidation_floor, effective_p50 + live_est_fee)
                spread_dropped = (
                    latest is None
                    or latest.open_spread_pct < invalidation_floor
                    or latest.fee_adjusted_open_pct <= 0
                )
                live_funding_drag = (
                    min(0.0, float(live_regime.conservative_funding_drag_pct or 0.0))
                    if live_regime is not None
                    else 0.0
                )
                live_reversion_net = (
                    (float(latest.open_spread_pct) - effective_p50) - live_est_fee + live_funding_drag
                    if latest is not None
                    else None
                )
                funding_breached = (
                    False
                    if is_scalp_sig
                    else bool(
                        latest is not None
                        and live_regime is not None
                        and live_funding_drag < 0.0
                        and live_reversion_net is not None
                        and live_reversion_net <= 0.0
                    )
                )
                if spread_dropped or funding_breached:
                    sig_ver = int(sig.get("source_version") or 0)
                    prev_ver, prev_cnt = self._spread_drop_streaks.get(sig_id, (-1, 0))
                    streak = (prev_cnt + 1) if prev_ver == sig_ver else 1
                    if streak < confirm_ticks:
                        self._spread_drop_streaks[sig_id] = (sig_ver, streak)
                        seen_active_ids.add(sig_id)
                        continue
                    self._spread_drop_streaks.pop(sig_id, None)
                    streak_note = f"，连续 {streak} 拍" if confirm_ticks > 1 else ""
                    if funding_breached and not spread_dropped:
                        dismiss_reason = (
                            f"4h 终值资费拖累({live_funding_drag:+.2f}%)已击穿可回归空间"
                            f"（实时净空间 {live_reversion_net:+.2f}%{streak_note}）"
                        )
                        dismiss_blocked_legs = hw_legs or None
                    elif funding_breached and spread_dropped:
                        cur_val = f"{latest.open_spread_pct:.2f}%" if latest else "行情消失"
                        dismiss_reason = (
                            f"价差回落({cur_val} < {invalidation_floor:.2f}%)且 4h 资费({live_funding_drag:+.2f}%)击穿可回归空间{streak_note}"
                        )
                        dismiss_blocked_legs = hw_legs or None
                    else:
                        cur_val = f"{latest.open_spread_pct:.2f}%" if latest else "行情消失"
                        dismiss_reason = f"价差已回落（当前 {cur_val} < 失效线 {invalidation_floor:.2f}%{streak_note}）"
                        dismiss_blocked_legs = None
                    await self.repo.mark_pending_dismiss(
                        sig_id,
                        status="INVALIDATED",
                        reason=dismiss_reason,
                        now_ms=now_ms,
                        blocked_legs=dismiss_blocked_legs,
                    )
                    dismissed += 1
                    continue
                self._spread_drop_streaks.pop(sig_id, None)
                # 存活期静默刷新 4h 终值资费（空窗路线跳过以免负值污染或每分钟写盘倒计时；不增 source_version、不重推 PingDeck）
                if (
                    (not is_scalp_sig)
                    and live_regime is not None
                    and live_regime.expected_4h_net_funding_pct is not None
                    and isfinite(live_regime.expected_4h_net_funding_pct)
                ):
                    old_metrics = sig.get("metrics") or {}
                    old_exp_4h = _finite_float(old_metrics.get("expected_4h_net_funding_pct"))
                    new_exp_4h = round(float(live_regime.expected_4h_net_funding_pct), 4)
                    last_updated_ms = int(sig.get("updated_at_ms") or sig.get("created_at_ms") or 0)
                    exp_diff = abs(new_exp_4h - old_exp_4h) if old_exp_4h is not None else abs(new_exp_4h)
                    if exp_diff >= 0.25 and (now_ms - last_updated_ms) >= 15_000:
                        sp_patch: dict[str, Any] = {
                            "expected_4h_net_funding_pct": new_exp_4h,
                            "effective_p50_pct": round(effective_p50, 4),
                        }
                        if (
                            live_regime.projected_4h_net_funding_pct is not None
                            and isfinite(live_regime.projected_4h_net_funding_pct)
                        ):
                            sp_patch["projected_4h_net_funding_pct"] = round(
                                float(live_regime.projected_4h_net_funding_pct), 4
                            )
                        if live_reversion_net is not None and isfinite(live_reversion_net):
                            sp_patch["reversion_net_edge_pct"] = round(float(live_reversion_net), 4)
                        if (
                            live_regime.hourly_net_funding_pct is not None
                            and isfinite(live_regime.hourly_net_funding_pct)
                        ):
                            sp_patch["hourly_net_funding_pct"] = round(
                                float(live_regime.hourly_net_funding_pct), 4
                            )
                        await self.repo.refresh_active_metrics(sig_id, metrics_patch=sp_patch, now_ms=now_ms)
                seen_active_ids.add(sig_id)
            elif sig["strategy_type"] == "FUNDING_CARRY":
                if markets is None:
                    seen_active_ids.add(sig_id)
                    continue
                b_mt = MarketType(str(route.get("buy_market_type") or "future"))
                s_mt = MarketType(str(route.get("sell_market_type") or "future"))
                fc_kind = "SF" if sig["pair_type"] == "SF" else "FF"
                rk_fc = baseline_route_key(
                    fc_kind,
                    sig["symbol"],
                    buy_ex,
                    b_mt.value,
                    sell_ex,
                    s_mt.value,
                )
                latest_fc = opp_by_route.get(rk_fc)
                sym_mkts = markets_by_sym.get(str(sig["symbol"]).upper(), [])
                long_mkt = self._find_route_market(
                    sym_mkts,
                    exchange=buy_ex,
                    market_type=b_mt,
                    raw_symbol=route.get("buy_raw_symbol"),
                    hl_dex=route.get("buy_hl_dex"),
                )
                short_mkt = self._find_route_market(
                    sym_mkts,
                    exchange=sell_ex,
                    market_type=s_mt,
                    raw_symbol=route.get("sell_raw_symbol"),
                    hl_dex=route.get("sell_hl_dex"),
                )
                fc_tr_map = _sym_tr_map(str(sig["symbol"]))
                fc_buy_tr = self._lookup_leg_transition(fc_tr_map, long_mkt)
                fc_sell_tr = self._lookup_leg_transition(fc_tr_map, short_mkt)
                fc_trigger_mode = _normalize_trigger_mode("FUNDING_CARRY", (sig.get("metrics") or {}).get("trigger_mode"))

                if fc_trigger_mode == INTERVAL_ACCEL_TRIGGER_MODE:
                    # 周期加速专属撤旧：1 拍硬撤（下架 / 倒挂 <-0.20% / 对手腿也切 1h 致动态 4h < +0.10%）；2 拍软撤（>45m 且基差 <0.30% 且下期净息 <+0.15%）
                    if self.delisting_index is not None:
                        live_delist = self.delisting_index.build_red_flag(
                            str(sig["symbol"]),
                            buy_exchange=buy_ex,
                            buy_market_type=b_mt.value,
                            sell_exchange=sell_ex,
                            sell_market_type=s_mt.value,
                            buy_raw_symbol=route.get("buy_raw_symbol"),
                            sell_raw_symbol=route.get("sell_raw_symbol"),
                            now=current,
                        )
                        if live_delist is not None:
                            self._interval_drop_streaks.pop(sig_id, None)
                            await self.repo.mark_pending_dismiss(
                                sig_id,
                                status="INVALIDATED",
                                reason=f"标的突发下架公告：{str(live_delist.get('title') or '存在交易所下架公告')}",
                                now_ms=now_ms,
                            )
                            dismissed += 1
                            continue
                    valid_iv_books = (
                        long_mkt is not None
                        and short_mkt is not None
                        and isfinite(long_mkt.bid)
                        and isfinite(long_mkt.ask)
                        and isfinite(short_mkt.bid)
                        and isfinite(short_mkt.ask)
                        and long_mkt.bid > 0
                        and long_mkt.ask > 0
                        and short_mkt.bid > 0
                        and short_mkt.ask > 0
                        and long_mkt.bid <= long_mkt.ask
                        and short_mkt.bid <= short_mkt.ask
                    )
                    if not valid_iv_books:
                        self._interval_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id, status="INVALIDATED", reason="周期加速行情缺失或盘口失效", now_ms=now_ms
                        )
                        dismissed += 1
                        continue
                    assert long_mkt is not None and short_mkt is not None
                    from app.services.triage_equilibrium import (
                        _notional_weights,
                        _peer_index_median,
                        _timeline_cumulative_cf,
                        project_leg_funding,
                        simulate_transition_aware_timeline,
                    )

                    live_open_sp = 2.0 * (short_mkt.bid - long_mkt.ask) / (short_mkt.bid + long_mkt.ask) * 100.0
                    live_close_sp = 2.0 * (short_mkt.ask - long_mkt.bid) / (short_mkt.ask + long_mkt.bid) * 100.0
                    if live_open_sp < self.thresholds.interval_accel_dismiss_min_open_pct:
                        self._interval_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason=f"周期加速盘口倒挂（{live_open_sp:+.2f}% < {self.thresholds.interval_accel_dismiss_min_open_pct:+.2f}%），1拍硬撤",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue
                    w_b_iv, w_s_iv = _notional_weights(long_mkt, short_mkt)
                    b_proj_iv = project_leg_funding(
                        long_mkt,
                        side="long",
                        now=current,
                        notional_weight=w_b_iv,
                        peer_index_median=_peer_index_median(sym_mkts, target_leg=long_mkt),
                        trading_schedule=trading_schedule,
                    )
                    s_proj_iv = project_leg_funding(
                        short_mkt,
                        side="short",
                        now=current,
                        notional_weight=w_s_iv,
                        peer_index_median=_peer_index_median(sym_mkts, target_leg=short_mkt),
                        trading_schedule=trading_schedule,
                    )
                    dyn_tl_iv = simulate_transition_aware_timeline(
                        b_proj_iv,
                        s_proj_iv,
                        long_mkt,
                        short_mkt,
                        now=current,
                        buy_transition=fc_buy_tr,
                        sell_transition=fc_sell_tr,
                        horizon_hours=8,
                    )
                    dyn_4h_iv = float(_timeline_cumulative_cf(dyn_tl_iv, 240.0)) if dyn_tl_iv else 0.0
                    dyn_8h_iv = float(dyn_tl_iv[-1].cumulative_net_cf_pct) if dyn_tl_iv else 0.0
                    imm_cf_iv = float(dyn_tl_iv[0].net_cf_pct) if dyn_tl_iv else 0.0
                    cat_leg = str((sig.get("metrics") or {}).get("transition_catalyst_leg") or "")
                    opp_mkt = short_mkt if cat_leg == "buy" else (long_mkt if cat_leg == "sell" else None)
                    opp_tr_live = fc_sell_tr if cat_leg == "buy" else (fc_buy_tr if cat_leg == "sell" else None)
                    opp_switched_1h = bool(
                        (opp_mkt is not None and int(opp_mkt.funding_interval_hours or 8) == 1)
                        or (opp_tr_live is not None and opp_tr_live.phase in {"JUST_ESCALATED", "CAP_EXPANDED"})
                    )
                    if opp_switched_1h and dyn_4h_iv < self.thresholds.interval_accel_dismiss_co_escalate_4h_net_pct:
                        self._interval_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason=f"对手腿同步切频/扩容致动态 4h 净息跌至 {dyn_4h_iv:+.2f}% (<+{self.thresholds.interval_accel_dismiss_co_escalate_4h_net_pct:.2f}%)，1拍硬撤",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue
                    if dyn_4h_iv <= 0.0 and imm_cf_iv <= 0.0:
                        self._interval_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason=f"周期加速动态 4h 净息({dyn_4h_iv:+.2f}%)与下期净息({imm_cf_iv:+.2f}%)同时非正，1拍硬撤",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue

                    first_ms = _valid_epoch_ms((sig.get("metrics") or {}).get("first_triggered_at_ms")) or int(sig.get("created_at_ms") or now_ms)
                    age_min = max(0.0, (now_ms - first_ms) / 60_000.0)
                    soft_drop = (
                        age_min > self.thresholds.interval_accel_dismiss_late_minutes
                        and live_open_sp < self.thresholds.interval_accel_dismiss_late_open_pct
                        and imm_cf_iv < self.thresholds.interval_accel_dismiss_late_next_cf_pct
                    )
                    if soft_drop:
                        sig_ver = int(sig.get("source_version") or 0)
                        prev_ver, prev_cnt = self._interval_drop_streaks.get(sig_id, (-1, 0))
                        streak = (prev_cnt + 1) if prev_ver == sig_ver else 1
                        if streak < max(1, int(self.thresholds.interval_accel_dismiss_confirm_ticks)):
                            self._interval_drop_streaks[sig_id] = (sig_ver, streak)
                            seen_active_ids.add(sig_id)
                            continue
                        self._interval_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason=f"周期加速触发超 {int(self.thresholds.interval_accel_dismiss_late_minutes)}m 且基差({live_open_sp:+.2f}%)/下期净息({imm_cf_iv:+.2f}%)回落（连续{streak}拍）",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue
                    self._interval_drop_streaks.pop(sig_id, None)
                    seen_active_ids.add(sig_id)
                    rt_f = _finite_float((sig.get("metrics") or {}).get("round_trip_friction_pct")) or (
                        max(0.0, live_close_sp - live_open_sp)
                        + 2.0 * (
                            _leg_fee_pct(resolved_fee_settings, long_mkt.exchange, b_mt)
                            + _leg_fee_pct(resolved_fee_settings, short_mkt.exchange, s_mt)
                        )
                    )
                    accel_patch = {
                        "open_spread_pct": round(live_open_sp, 4),
                        "close_spread_pct": round(live_close_sp, 4),
                        "expected_4h_net_funding_pct": round(dyn_4h_iv, 4),
                        "expected_8h_net_funding_pct": round(dyn_8h_iv, 4),
                        "immediate_settlement_net_cashflow_pct": round(imm_cf_iv, 5),
                        "conservative_net_edge_pct": round(dyn_4h_iv - rt_f, 4),
                        "net_edge_pct": round(dyn_4h_iv - rt_f, 4),
                    }
                    if self._funding_metrics_need_refresh(
                        sig["metrics"],
                        float(sig.get("score") or 0.0),
                        int(sig.get("updated_at_ms") or 0),
                        accel_patch,
                        float(sig.get("score") or 0.0),
                        (),
                        now_ms,
                    ):
                        await self.repo.refresh_active_metrics(sig_id, metrics_patch=accel_patch, now_ms=now_ms)
                    continue

                if fc_trigger_mode == INTERVAL_REVERT_TRIGGER_MODE:
                    # 周期恢复专属撤旧：1 拍硬撤（下架 / 恢复腿再次跳回 1h）；3 拍软撤（基差 < max(0.35%, trigger*0.50) 或动态 8h 净息 < -0.15%）
                    if self.delisting_index is not None:
                        live_delist = self.delisting_index.build_red_flag(
                            str(sig["symbol"]),
                            buy_exchange=buy_ex,
                            buy_market_type=b_mt.value,
                            sell_exchange=sell_ex,
                            sell_market_type=s_mt.value,
                            buy_raw_symbol=route.get("buy_raw_symbol"),
                            sell_raw_symbol=route.get("sell_raw_symbol"),
                            now=current,
                        )
                        if live_delist is not None:
                            self._interval_drop_streaks.pop(sig_id, None)
                            await self.repo.mark_pending_dismiss(
                                sig_id,
                                status="INVALIDATED",
                                reason=f"标的突发下架公告：{str(live_delist.get('title') or '存在交易所下架公告')}",
                                now_ms=now_ms,
                            )
                            dismissed += 1
                            continue
                    cat_leg = str((sig.get("metrics") or {}).get("transition_catalyst_leg") or "")
                    cat_mkt = long_mkt if cat_leg == "buy" else (short_mkt if cat_leg == "sell" else None)
                    cat_tr_live = fc_buy_tr if cat_leg == "buy" else (fc_sell_tr if cat_leg == "sell" else None)
                    jumped_back_1h = bool(
                        (cat_mkt is not None and int(cat_mkt.funding_interval_hours or 8) == 1)
                        or (cat_tr_live is not None and cat_tr_live.phase == "JUST_ESCALATED")
                    )
                    if jumped_back_1h:
                        self._interval_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason="原恢复腿再次跳回 1h 周期，1拍硬撤",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue
                    valid_rv_books = (
                        long_mkt is not None
                        and short_mkt is not None
                        and isfinite(long_mkt.bid)
                        and isfinite(long_mkt.ask)
                        and isfinite(short_mkt.bid)
                        and isfinite(short_mkt.ask)
                        and long_mkt.bid > 0
                        and long_mkt.ask > 0
                        and short_mkt.bid > 0
                        and short_mkt.ask > 0
                        and long_mkt.bid <= long_mkt.ask
                        and short_mkt.bid <= short_mkt.ask
                    )
                    rv_drop_reason = ""
                    rv_patch: dict[str, Any] | None = None
                    if not valid_rv_books:
                        rv_drop_reason = "周期恢复行情缺失或盘口失效"
                    else:
                        assert long_mkt is not None and short_mkt is not None
                        from app.services.triage_equilibrium import (
                            _notional_weights,
                            _peer_index_median,
                            _timeline_cumulative_cf,
                            project_leg_funding,
                            simulate_transition_aware_timeline,
                        )

                        live_open_rv = 2.0 * (short_mkt.bid - long_mkt.ask) / (short_mkt.bid + long_mkt.ask) * 100.0
                        live_close_rv = 2.0 * (short_mkt.ask - long_mkt.bid) / (short_mkt.ask + long_mkt.bid) * 100.0
                        w_b_rv, w_s_rv = _notional_weights(long_mkt, short_mkt)
                        b_proj_rv = project_leg_funding(
                            long_mkt,
                            side="long",
                            now=current,
                            notional_weight=w_b_rv,
                            peer_index_median=_peer_index_median(sym_mkts, target_leg=long_mkt),
                            trading_schedule=trading_schedule,
                        )
                        s_proj_rv = project_leg_funding(
                            short_mkt,
                            side="short",
                            now=current,
                            notional_weight=w_s_rv,
                            peer_index_median=_peer_index_median(sym_mkts, target_leg=short_mkt),
                            trading_schedule=trading_schedule,
                        )
                        dyn_tl_rv = simulate_transition_aware_timeline(
                            b_proj_rv,
                            s_proj_rv,
                            long_mkt,
                            short_mkt,
                            now=current,
                            buy_transition=fc_buy_tr,
                            sell_transition=fc_sell_tr,
                            horizon_hours=8,
                        )
                        dyn_4h_rv = float(_timeline_cumulative_cf(dyn_tl_rv, 240.0)) if dyn_tl_rv else 0.0
                        dyn_8h_rv = float(dyn_tl_rv[-1].cumulative_net_cf_pct) if dyn_tl_rv else 0.0
                        locked_trigger_rv = (
                            _finite_float(sig.get("trigger_open_spread_pct"))
                            or _finite_float((sig.get("metrics") or {}).get("trigger_open_spread_pct"))
                            or _finite_float((sig.get("metrics") or {}).get("executable_open_pct"))
                            or _finite_float((sig.get("metrics") or {}).get("open_spread_pct"))
                            or 0.0
                        )
                        open_floor_rv = max(
                            self.thresholds.interval_revert_dismiss_min_open_pct,
                            locked_trigger_rv * self.thresholds.interval_revert_dismiss_open_ratio,
                        )
                        rv_patch = {
                            "open_spread_pct": round(live_open_rv, 4),
                            "close_spread_pct": round(live_close_rv, 4),
                            "expected_4h_net_funding_pct": round(dyn_4h_rv, 4),
                            "expected_8h_net_funding_pct": round(dyn_8h_rv, 4),
                        }
                        if live_open_rv < open_floor_rv:
                            rv_drop_reason = f"周期恢复基差已收敛回落（当前 {live_open_rv:+.2f}% < 撤旧线 {open_floor_rv:.2f}%）"
                        elif dyn_8h_rv < self.thresholds.interval_revert_dismiss_min_8h_net_cf_pct:
                            rv_drop_reason = f"周期恢复动态 8h 净息恶化（{dyn_8h_rv:+.2f}% < {self.thresholds.interval_revert_dismiss_min_8h_net_cf_pct:+.2f}%）"
                    if rv_drop_reason:
                        sig_ver = int(sig.get("source_version") or 0)
                        prev_ver, prev_cnt = self._interval_drop_streaks.get(sig_id, (-1, 0))
                        streak = (prev_cnt + 1) if prev_ver == sig_ver else 1
                        if streak < confirm_ticks:
                            self._interval_drop_streaks[sig_id] = (sig_ver, streak)
                            seen_active_ids.add(sig_id)
                            continue
                        self._interval_drop_streaks.pop(sig_id, None)
                        streak_note = f"（连续 {streak} 拍）" if confirm_ticks > 1 else ""
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason=f"{rv_drop_reason}{streak_note}",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue
                    self._interval_drop_streaks.pop(sig_id, None)
                    seen_active_ids.add(sig_id)
                    if rv_patch is not None and self._funding_metrics_need_refresh(
                        sig["metrics"],
                        float(sig.get("score") or 0.0),
                        int(sig.get("updated_at_ms") or 0),
                        rv_patch,
                        float(sig.get("score") or 0.0),
                        (),
                        now_ms,
                    ):
                        await self.repo.refresh_active_metrics(sig_id, metrics_patch=rv_patch, now_ms=now_ms)
                    continue

                if fc_trigger_mode == CONFLUENCE_TRIGGER_MODE:
                    # 双正共振专属撤旧巡检：先检 1 拍硬撤旧（突发下架公告 / 跨入 TradFi 休市半价溢价），
                    # 再跳过单期 cons_pnl < +0.15% 校验，按锁死 _trigger_open_spread_pct + 稳态净息/8h 衰减 3 拍软撤旧
                    if self.delisting_index is not None:
                        live_delist = self.delisting_index.build_red_flag(
                            str(sig["symbol"]),
                            buy_exchange=buy_ex,
                            buy_market_type=b_mt.value,
                            sell_exchange=sell_ex,
                            sell_market_type=s_mt.value,
                            buy_raw_symbol=route.get("buy_raw_symbol"),
                            sell_raw_symbol=route.get("sell_raw_symbol"),
                            now=current,
                        )
                        if live_delist is not None:
                            self._funding_drop_streaks.pop(sig_id, None)
                            self._price_limit_block_streaks.pop(sig_id, None)
                            delist_title = str(live_delist.get("title") or "存在交易所下架公告")
                            await self.repo.mark_pending_dismiss(
                                sig_id,
                                status="INVALIDATED",
                                reason=f"标的突发下架公告：{delist_title}",
                                now_ms=now_ms,
                            )
                            dismissed += 1
                            continue
                    if trading_schedule is not None and any(
                        resolve_binance_tradfi_regime(leg, trading_schedule, current).is_offhours_half_premium
                        for leg in (long_mkt, short_mkt)
                        if leg is not None
                    ):
                        self._funding_drop_streaks.pop(sig_id, None)
                        self._price_limit_block_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason="进入 TradFi 休市半价溢价时段，已撤旧双正共振",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue

                    from app.services.triage_equilibrium import (
                        _notional_weights,
                        _peer_index_median,
                        _timeline_cumulative_cf,
                        check_same_sign_cap_symmetry,
                        project_leg_funding,
                        simulate_funding_timeline,
                        simulate_transition_aware_timeline,
                    )

                    th = self.thresholds
                    stale_limit_s = (
                        float(risk_settings.stale_after_seconds)
                        if (
                            risk_settings is not None
                            and getattr(risk_settings, "stale_after_seconds", None) is not None
                            and float(risk_settings.stale_after_seconds) > 0
                        )
                        else None
                    )
                    is_stale_quote = False
                    conf_drop_reason = ""
                    conf_live_metrics: dict[str, Any] | None = None
                    conf_live_score: float | None = None
                    conf_merged_flags: list[dict[str, Any]] = []
                    conf_flags_changed = False
                    valid_books = (
                        long_mkt is not None
                        and short_mkt is not None
                        and isfinite(long_mkt.bid)
                        and isfinite(long_mkt.ask)
                        and isfinite(short_mkt.bid)
                        and isfinite(short_mkt.ask)
                        and long_mkt.bid > 0
                        and long_mkt.ask > 0
                        and short_mkt.bid > 0
                        and short_mkt.ask > 0
                        and long_mkt.bid <= long_mkt.ask
                        and short_mkt.bid <= short_mkt.ask
                    )
                    if not valid_books:
                        conf_drop_reason = "双正共振行情缺失或盘口失效"
                    elif stale_limit_s is not None and (
                        (current - _market_observed_at(long_mkt)).total_seconds() > stale_limit_s
                        or (current - _market_observed_at(short_mkt)).total_seconds() > stale_limit_s
                    ):
                        is_stale_quote = True
                        conf_drop_reason = f"双正共振行情陈旧或断流（超过 {int(stale_limit_s)}s）"
                    else:
                        assert long_mkt is not None and short_mkt is not None
                        live_open_spread = (
                            2.0 * (short_mkt.bid - long_mkt.ask) / (short_mkt.bid + long_mkt.ask) * 100.0
                        )
                        live_close_spread = (
                            2.0 * (short_mkt.ask - long_mkt.bid) / (short_mkt.ask + long_mkt.bid) * 100.0
                        )
                        live_fc_regime = analyze_arb_regime(
                            symbol=str(sig["symbol"]),
                            buy_exchange=buy_ex,
                            buy_market_type=b_mt,
                            sell_exchange=sell_ex,
                            sell_market_type=s_mt,
                            markets=sym_mkts,
                            opp=latest_fc,
                            buy_market=long_mkt,
                            sell_market=short_mkt,
                            strategy_type="FUNDING_CARRY",
                            memory=self.premium_funding_memory,
                            funding_rule_index=self.funding_rule_index,
                            excluded_exchanges=effective_excluded,
                            buy_transition=fc_buy_tr,
                            sell_transition=fc_sell_tr,
                            denoise_instant_premium=True,
                            trading_schedule=trading_schedule,
                            now=current,
                        )
                        w_b, w_s = _notional_weights(long_mkt, short_mkt)
                        pm_b = _peer_index_median(sym_mkts, target_leg=long_mkt)
                        pm_s = _peer_index_median(sym_mkts, target_leg=short_mkt)
                        b_proj = project_leg_funding(
                            long_mkt,
                            side="long",
                            now=current,
                            notional_weight=w_b,
                            peer_index_median=pm_b,
                            trading_schedule=trading_schedule,
                        )
                        s_proj = project_leg_funding(
                            short_mkt,
                            side="short",
                            now=current,
                            notional_weight=w_s,
                            peer_index_median=pm_s,
                            trading_schedule=trading_schedule,
                        )
                        b_iv = float(b_proj.interval_hours or 8)
                        s_iv = float(s_proj.interval_hours or 8)
                        steady_hr = (-b_proj.steady_rate_pct / b_iv) + (s_proj.steady_rate_pct / s_iv)
                        sym_cap_ok = check_same_sign_cap_symmetry(
                            b_proj,
                            s_proj,
                            buy_transition=fc_buy_tr,
                            sell_transition=fc_sell_tr,
                            max_bound_pct=2.5,
                        )
                        tl_8h = simulate_funding_timeline(
                            b_proj,
                            s_proj,
                            long_mkt,
                            short_mkt,
                            now=current,
                            horizon_hours=8,
                            symmetric_common_mode_decay=sym_cap_ok,
                        )
                        imm_net = float(tl_8h[0].net_cf_pct) if tl_8h else None
                        exp_8h = float(tl_8h[-1].cumulative_net_cf_pct) if tl_8h else 0.0
                        exp_4h = float(_timeline_cumulative_cf(tl_8h, 240.0)) if tl_8h else 0.0
                        b_prem_rec = live_fc_regime.buy_leg.premium_pct
                        s_prem_rec = live_fc_regime.sell_leg.premium_pct
                        sym_deep_safe = bool(
                            sym_cap_ok
                            and _finite_float(b_prem_rec) is not None
                            and _finite_float(s_prem_rec) is not None
                            and (float(b_prem_rec) * float(s_prem_rec) > 0.0)
                            and (float(s_prem_rec) - float(b_prem_rec)) >= 0.40
                        )
                        twap_lag_hold_ok = bool(
                            self.semi_relaxed_trial_enabled
                            and tl_8h
                            and tl_8h[0].buy_leg_settled
                            and tl_8h[0].sell_leg_settled
                            and imm_net is not None
                            and imm_net >= -0.30
                            and steady_hr >= 0.030
                            and len(tl_8h) >= 2
                            and float(tl_8h[1].net_cf_pct) > 0.0
                            and exp_8h >= th.confluence_dismiss_min_expected_8h_net_pct
                        )
                        sell_eff_r = (
                            live_fc_regime.sell_leg.effective_funding_rate_pct
                            if _finite_float(live_fc_regime.sell_leg.effective_funding_rate_pct) is not None
                            else s_proj.projected_current_rate_pct
                        )
                        buy_eff_r = (
                            live_fc_regime.buy_leg.effective_funding_rate_pct
                            if _finite_float(live_fc_regime.buy_leg.effective_funding_rate_pct) is not None
                            else b_proj.projected_current_rate_pct
                        )
                        sell_min_hr = min(float(sell_eff_r) / s_iv, float(s_proj.steady_rate_pct) / s_iv)
                        any_capped = bool(live_fc_regime.buy_leg.is_capped or live_fc_regime.sell_leg.is_capped)

                        # 始终启用的双向防守：逆风腿临切/刚切 1h 且动态时间轴击穿共振撤旧线时立即 1 拍撤旧
                        if self._is_headwind_accel_transition(
                            fc_buy_tr, side="long", leg_rate_pct=buy_eff_r
                        ) or self._is_headwind_accel_transition(
                            fc_sell_tr, side="short", leg_rate_pct=sell_eff_r
                        ):
                            dyn_tl_cf = simulate_transition_aware_timeline(
                                b_proj,
                                s_proj,
                                long_mkt,
                                short_mkt,
                                now=current,
                                buy_transition=fc_buy_tr,
                                sell_transition=fc_sell_tr,
                                horizon_hours=8,
                            )
                            dyn_imm_cf = float(dyn_tl_cf[0].net_cf_pct) if dyn_tl_cf else 0.0
                            dyn_8h_cf = float(dyn_tl_cf[-1].cumulative_net_cf_pct) if dyn_tl_cf else 0.0
                            if dyn_imm_cf <= 0.0 or dyn_8h_cf < th.confluence_dismiss_min_expected_8h_net_pct:
                                hw_leg = fc_buy_tr if self._is_headwind_accel_transition(
                                    fc_buy_tr, side="long", leg_rate_pct=buy_eff_r
                                ) else fc_sell_tr
                                hw_ex = hw_leg.exchange.upper() if hw_leg is not None else "逆风腿"
                                self._funding_drop_streaks.pop(sig_id, None)
                                await self.repo.mark_pending_dismiss(
                                    sig_id,
                                    status="INVALIDATED",
                                    reason=f"逆风腿 {hw_ex} 临切/刚加速切 1h，双正共振动态 8h 净息({dyn_8h_cf:+.2f}%)击穿底线提前撤旧",
                                    now_ms=now_ms,
                                )
                                dismissed += 1
                                continue

                        # 1h 核心收息腿高置信即将切回橙标提示（静默刷新，不改 source_version）
                        conf_closing_info = self._detect_1h_revert_window_closing(
                            long_mkt,
                            short_mkt,
                            fc_buy_tr,
                            fc_sell_tr,
                            buy_rate_pct=buy_eff_r,
                            sell_rate_pct=sell_eff_r,
                            now=current,
                        )
                        conf_merged_flags, conf_flags_changed = _merge_closing_flag(
                            sig.get("red_flags"),
                            conf_closing_info[1] if conf_closing_info is not None else None,
                        )

                        locked_trigger_open = _finite_float(sig.get("trigger_open_spread_pct"))
                        if locked_trigger_open is None:
                            locked_trigger_open = _finite_float(sig["metrics"].get("trigger_open_spread_pct"))
                        if locked_trigger_open is None:
                            locked_trigger_open = _finite_float(sig["metrics"].get("executable_open_pct"))
                        if locked_trigger_open is None:
                            locked_trigger_open = _finite_float(sig["metrics"].get("open_spread_pct")) or 0.0
                        open_floor = max(
                            th.confluence_dismiss_min_open_pct,
                            locked_trigger_open * th.confluence_dismiss_open_ratio,
                        )

                        rt_friction_stored = _finite_float(sig["metrics"].get("round_trip_friction_pct"))
                        if rt_friction_stored is None:
                            rt_fee_cur = 2.0 * (
                                _leg_fee_pct(resolved_fee_settings, long_mkt.exchange, b_mt)
                                + _leg_fee_pct(resolved_fee_settings, short_mkt.exchange, s_mt)
                            )
                            rt_friction_stored = max(0.0, live_close_spread - live_open_spread) + rt_fee_cur
                        exp_8h_after = exp_8h - rt_friction_stored
                        conf_live_metrics = {
                            "open_spread_pct": round(live_open_spread, 4),
                            "close_spread_pct": round(live_close_spread, 4),
                            "steady_hourly_net_funding_pct": round(steady_hr, 4),
                            "hourly_net_funding_pct": round(steady_hr, 4),
                            "expected_4h_net_funding_pct": round(exp_4h, 4),
                            "expected_8h_net_funding_pct": round(exp_8h, 4),
                            "expected_8h_net_after_friction_pct": round(exp_8h_after, 4),
                            "conservative_net_edge_pct": round(exp_8h_after, 4),
                            "net_edge_pct": round(exp_8h_after, 4),
                            "immediate_settlement_net_cashflow_pct": round(imm_net, 5) if imm_net is not None else None,
                            "buy_funding_rate_pct": round(float(buy_eff_r), 4),
                            "sell_funding_rate_pct": round(float(sell_eff_r), 4),
                            "regime_code": live_fc_regime.code,
                            "regime_label": live_fc_regime.label,
                            "interval_revert_window_closing": conf_closing_info is not None,
                            "interval_revert_hint": conf_closing_info[0] if conf_closing_info is not None else "",
                        }
                        if steady_hr > 0:
                            conf_live_metrics["breakeven_hours"] = round(rt_friction_stored / steady_hr, 2)
                        conf_live_score = _score_confluence(
                            expected_8h_net_after_friction_pct=exp_8h_after,
                            min_depth_usdt=float(_finite_float(sig["metrics"].get("min_depth_usdt")) or 500.0),
                            volume_24h_usdt=float(_finite_float(sig["metrics"].get("volume_24h_usdt")) or 1_000_000.0),
                        )

                        if live_open_spread < open_floor:
                            conf_drop_reason = f"双正共振基差回落（当前 {live_open_spread:+.2f}% < 撤旧线 {open_floor:.2f}%）"
                        elif steady_hr < th.confluence_dismiss_min_steady_hourly_net_pct:
                            conf_drop_reason = f"双正共振稳态净息衰减（当前 {steady_hr:+.3f}%/h < +{th.confluence_dismiss_min_steady_hourly_net_pct:.3f}%/h）"
                        elif imm_net is None or (imm_net <= 0.0 and not twap_lag_hold_ok):
                            conf_drop_reason = f"双正共振近端结算净息转负（{imm_net if imm_net is not None else 0.0:+.3f}% <= 0）"
                        elif exp_8h < th.confluence_dismiss_min_expected_8h_net_pct:
                            conf_drop_reason = f"双正共振 8h 衰减净息不足（当前 {exp_8h:+.2f}% < +{th.confluence_dismiss_min_expected_8h_net_pct:.2f}%）"
                        elif (not sym_deep_safe) and sell_min_hr <= th.confluence_dismiss_min_sell_hourly_rate_pct:
                            conf_drop_reason = f"双正共振卖腿费率恶化（{sell_min_hr:+.3f}%/h <= {th.confluence_dismiss_min_sell_hourly_rate_pct:+.2f}%/h）"
                        elif (not sym_deep_safe) and any_capped:
                            conf_drop_reason = "双正共振触发单腿费率封顶/触底（is_capped）"

                    if conf_drop_reason:
                        sig_ver = int(sig.get("source_version") or 0)
                        prev_ver, prev_cnt = self._funding_drop_streaks.get(sig_id, (-1, 0))
                        streak = (prev_cnt + 1) if prev_ver == sig_ver else 1
                        if streak < confirm_ticks:
                            self._funding_drop_streaks[sig_id] = (sig_ver, streak)
                            seen_active_ids.add(sig_id)
                            if (
                                sig.get("delivery_state") == "active_pushed"
                                and conf_live_metrics is not None
                                and conf_live_score is not None
                                and (
                                    conf_flags_changed
                                    or self._funding_metrics_need_refresh(
                                        sig["metrics"],
                                        float(sig.get("score") or 0.0),
                                        int(sig.get("updated_at_ms") or 0),
                                        conf_live_metrics,
                                        conf_live_score,
                                        (),
                                        now_ms,
                                    )
                                )
                            ):
                                await self.repo.refresh_active_metrics(
                                    sig_id,
                                    metrics_patch=conf_live_metrics,
                                    score=conf_live_score,
                                    red_flags=conf_merged_flags if conf_flags_changed else None,
                                    now_ms=now_ms,
                                )
                            continue
                        self._funding_drop_streaks.pop(sig_id, None)
                        streak_note = f"（连续 {streak} 拍）" if confirm_ticks > 1 else ""
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason=f"{conf_drop_reason}{streak_note}",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue

                    self._funding_drop_streaks.pop(sig_id, None)
                    seen_active_ids.add(sig_id)
                    if (
                        conf_live_metrics is not None
                        and conf_live_score is not None
                        and (
                            conf_flags_changed
                            or self._funding_metrics_need_refresh(
                                sig["metrics"],
                                float(sig.get("score") or 0.0),
                                int(sig.get("updated_at_ms") or 0),
                                conf_live_metrics,
                                conf_live_score,
                                (),
                                now_ms,
                            )
                        )
                    ):
                        await self.repo.refresh_active_metrics(
                            sig_id,
                            metrics_patch=conf_live_metrics,
                            score=conf_live_score,
                            red_flags=conf_merged_flags if conf_flags_changed else None,
                            now_ms=now_ms,
                        )
                    continue

                live_fc_regime = analyze_arb_regime(
                    symbol=str(sig["symbol"]),
                    buy_exchange=buy_ex,
                    buy_market_type=b_mt,
                    sell_exchange=sell_ex,
                    sell_market_type=s_mt,
                    markets=sym_mkts,
                    opp=latest_fc,
                    buy_market=long_mkt,
                    sell_market=short_mkt,
                    strategy_type="FUNDING_CARRY",
                    memory=self.premium_funding_memory,
                    funding_rule_index=self.funding_rule_index,
                    excluded_exchanges=effective_excluded,
                    buy_transition=fc_buy_tr,
                    sell_transition=fc_sell_tr,
                    denoise_instant_premium=True,
                    trading_schedule=trading_schedule,
                    now=current,
                )
                if live_fc_regime.code == "PRICED_IN_FUNDING_TRAP":
                    self._funding_drop_streaks.pop(sig_id, None)
                    await self.repo.mark_pending_dismiss(
                        sig_id,
                        status="INVALIDATED",
                        reason="资费机会已转入高溢价错配僵局（正反皆不宜）",
                        now_ms=now_ms,
                    )
                    dismissed += 1
                    continue

                # 始终启用的双向防守（单期资费）：逆风腿临切/刚加速切 1h 时用动态时间轴复核，击穿底线 1 拍撤旧
                if long_mkt is not None and short_mkt is not None and (
                    self._is_headwind_accel_transition(
                        fc_buy_tr, side="long", leg_rate_pct=live_fc_regime.buy_leg.effective_funding_rate_pct
                    )
                    or self._is_headwind_accel_transition(
                        fc_sell_tr, side="short", leg_rate_pct=live_fc_regime.sell_leg.effective_funding_rate_pct
                    )
                ):
                    from app.services.triage_equilibrium import (
                        _notional_weights,
                        _peer_index_median,
                        _timeline_cumulative_cf,
                        project_leg_funding,
                        simulate_transition_aware_timeline,
                    )

                    w_b_sc, w_s_sc = _notional_weights(long_mkt, short_mkt)
                    b_proj_sc = project_leg_funding(
                        long_mkt,
                        side="long",
                        now=current,
                        notional_weight=w_b_sc,
                        peer_index_median=_peer_index_median(sym_mkts, target_leg=long_mkt),
                        trading_schedule=trading_schedule,
                    )
                    s_proj_sc = project_leg_funding(
                        short_mkt,
                        side="short",
                        now=current,
                        notional_weight=w_s_sc,
                        peer_index_median=_peer_index_median(sym_mkts, target_leg=short_mkt),
                        trading_schedule=trading_schedule,
                    )
                    dyn_tl_sc = simulate_transition_aware_timeline(
                        b_proj_sc,
                        s_proj_sc,
                        long_mkt,
                        short_mkt,
                        now=current,
                        buy_transition=fc_buy_tr,
                        sell_transition=fc_sell_tr,
                        horizon_hours=8,
                    )
                    dyn_imm_sc = float(dyn_tl_sc[0].net_cf_pct) if dyn_tl_sc else 0.0
                    dyn_4h_sc = float(_timeline_cumulative_cf(dyn_tl_sc, 240.0)) if dyn_tl_sc else 0.0
                    if dyn_imm_sc <= 0.0 or dyn_4h_sc < 0.0:
                        hw_leg = fc_buy_tr if self._is_headwind_accel_transition(
                            fc_buy_tr, side="long", leg_rate_pct=live_fc_regime.buy_leg.effective_funding_rate_pct
                        ) else fc_sell_tr
                        hw_ex = hw_leg.exchange.upper() if hw_leg is not None else "逆风腿"
                        self._funding_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason=f"逆风腿 {hw_ex} 临切/刚加速切 1h，动态 4h 净息({dyn_4h_sc:+.2f}%)转负提前防守撤旧",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue

                sc_closing_info = self._detect_1h_revert_window_closing(
                    long_mkt,
                    short_mkt,
                    fc_buy_tr,
                    fc_sell_tr,
                    buy_rate_pct=live_fc_regime.buy_leg.effective_funding_rate_pct,
                    sell_rate_pct=live_fc_regime.sell_leg.effective_funding_rate_pct,
                    now=current,
                )
                sc_merged_flags, sc_flags_changed = _merge_closing_flag(
                    sig.get("red_flags"),
                    sc_closing_info[1] if sc_closing_info is not None else None,
                )

                live_cand: FundingArbitrageCandidate | None = None
                live_settle: ImmediateSettlementCheck | None = None
                live_metrics: dict[str, Any] | None = None
                live_score: float | None = None
                unset_keys: tuple[str, ...] = ()
                stale_limit_s = (
                    float(risk_settings.stale_after_seconds)
                    if (
                        risk_settings is not None
                        and getattr(risk_settings, "stale_after_seconds", None) is not None
                        and float(risk_settings.stale_after_seconds) > 0
                    )
                    else None
                )
                is_stale_quote = False
                if (
                    long_mkt is not None
                    and short_mkt is not None
                    and isfinite(long_mkt.bid)
                    and isfinite(long_mkt.ask)
                    and isfinite(short_mkt.bid)
                    and isfinite(short_mkt.ask)
                    and long_mkt.bid > 0
                    and long_mkt.ask > 0
                    and short_mkt.bid > 0
                    and short_mkt.ask > 0
                    and long_mkt.bid <= long_mkt.ask
                    and short_mkt.bid <= short_mkt.ask
                ):
                    if stale_limit_s is not None and (
                        (current - _market_observed_at(long_mkt)).total_seconds() > stale_limit_s
                        or (current - _market_observed_at(short_mkt)).total_seconds() > stale_limit_s
                    ):
                        is_stale_quote = True
                    else:
                        guarded_long, guarded_short = self._apply_funding_reset_guard_to_pair(
                            long_mkt, short_mkt, live_fc_regime
                        )
                        live_cand = evaluate_funding_arbitrage_pair(
                            fc_kind,
                            str(sig["symbol"]),
                            guarded_long,
                            guarded_short,
                            settings=resolved_f_settings,
                            now=current,
                            fee_settings=resolved_fee_settings,
                        )
                        live_settle = compute_immediate_settlement_check(live_cand, current)
                        live_metrics, live_score, unset_keys = self._build_funding_carry_live_metrics(
                            live_cand,
                            live_settle,
                            live_fc_regime,
                            current,
                            buy_market=long_mkt,
                            sell_market=short_mkt,
                        )

                min_pnl = float(self.thresholds.funding_min_conservative_pnl_pct)
                cons_pnl = (
                    live_settle.conservative_expected_pnl_pct
                    if live_settle is not None
                    else None
                )
                funding_dropped = (
                    is_stale_quote
                    or live_cand is None
                    or live_settle is None
                    or not live_settle.ok
                    or cons_pnl is None
                    or not isfinite(cons_pnl)
                    or cons_pnl < min_pnl
                )
                if funding_dropped:
                    sig_ver = int(sig.get("source_version") or 0)
                    prev_ver, prev_cnt = self._funding_drop_streaks.get(sig_id, (-1, 0))
                    streak = (prev_cnt + 1) if prev_ver == sig_ver else 1
                    if streak < confirm_ticks:
                        self._funding_drop_streaks[sig_id] = (sig_ver, streak)
                        seen_active_ids.add(sig_id)
                        # 仅对已送达 active_pushed 行静默刷新展示指标，严禁污染 pending_push 待发载荷与已送达基准值
                        if (
                            sig.get("delivery_state") == "active_pushed"
                            and live_metrics is not None
                            and live_score is not None
                            and (
                                sc_flags_changed
                                or self._funding_metrics_need_refresh(
                                    sig["metrics"],
                                    float(sig.get("score") or 0.0),
                                    int(sig.get("updated_at_ms") or 0),
                                    live_metrics,
                                    live_score,
                                    unset_keys,
                                    now_ms,
                                )
                            )
                        ):
                            live_metrics["interval_revert_window_closing"] = sc_closing_info is not None
                            live_metrics["interval_revert_hint"] = sc_closing_info[0] if sc_closing_info is not None else ""
                            await self.repo.refresh_active_metrics(
                                sig_id,
                                metrics_patch=live_metrics,
                                score=live_score,
                                unset_keys=unset_keys,
                                red_flags=sc_merged_flags if sc_flags_changed else None,
                                now_ms=now_ms,
                            )
                        continue
                    self._funding_drop_streaks.pop(sig_id, None)
                    streak_note = f"，连续 {streak} 拍" if confirm_ticks > 1 else ""
                    if is_stale_quote:
                        stale_note = f"超过 {int(stale_limit_s)}s" if stale_limit_s is not None else "超龄"
                        drop_reason = f"资费行情陈旧或断流（{stale_note}{streak_note}）"
                    elif live_cand is None or live_settle is None:
                        drop_reason = f"资费行情缺失或盘口失效（{streak} 拍确认）" if confirm_ticks > 1 else "资费行情缺失或盘口失效"
                    elif not live_settle.ok:
                        drop_reason = f"资费机会失效（{live_settle.reason}{streak_note}）"
                    else:
                        cur_str = f"{cons_pnl:+.2f}%" if cons_pnl is not None and isfinite(cons_pnl) else "缺失"
                        drop_reason = f"资费净收益回落（当前 {cur_str} < 门槛 {min_pnl:+.2f}%{streak_note}）"
                    await self.repo.mark_pending_dismiss(
                        sig_id,
                        status="INVALIDATED",
                        reason=drop_reason,
                        now_ms=now_ms,
                    )
                    dismissed += 1
                    continue

                self._funding_drop_streaks.pop(sig_id, None)
                seen_active_ids.add(sig_id)
                if live_metrics is not None:
                    live_metrics["interval_revert_window_closing"] = sc_closing_info is not None
                    live_metrics["interval_revert_hint"] = sc_closing_info[0] if sc_closing_info is not None else ""
                if (
                    live_metrics is not None
                    and live_score is not None
                    and (
                        sc_flags_changed
                        or self._funding_metrics_need_refresh(
                            sig["metrics"],
                            float(sig.get("score") or 0.0),
                            int(sig.get("updated_at_ms") or 0),
                            live_metrics,
                            live_score,
                            unset_keys,
                            now_ms,
                        )
                    )
                ):
                    await self.repo.refresh_active_metrics(
                        sig_id,
                        metrics_patch=live_metrics,
                        score=live_score,
                        unset_keys=unset_keys,
                        red_flags=sc_merged_flags if sc_flags_changed else None,
                        now_ms=now_ms,
                    )
        if self._spread_drop_streaks:
            for stale_id in [sid for sid in self._spread_drop_streaks if sid not in seen_active_ids]:
                self._spread_drop_streaks.pop(stale_id, None)
        if self._funding_drop_streaks:
            for stale_id in [sid for sid in self._funding_drop_streaks if sid not in seen_active_ids]:
                self._funding_drop_streaks.pop(stale_id, None)
        if self._interval_drop_streaks:
            for stale_id in [sid for sid in self._interval_drop_streaks if sid not in seen_active_ids]:
                self._interval_drop_streaks.pop(stale_id, None)
        if self._price_limit_block_streaks:
            for stale_id in [sid for sid in self._price_limit_block_streaks if sid not in seen_active_ids]:
                self._price_limit_block_streaks.pop(stale_id, None)
        if self._low_score_streaks:
            for stale_id in [sid for sid in self._low_score_streaks if sid not in seen_active_ids]:
                self._low_score_streaks.pop(stale_id, None)
        return dismissed

    @staticmethod
    def _pick_reference_tier(ladder: NotionalLadderResult, target_notional: float):
        if not ladder.tiers:
            return None
        return min(ladder.tiers, key=lambda t: abs(t.notional_usdt - target_notional))

    def _build_spread_candidate(
        self,
        opp: Opportunity,
        *,
        tier: str,
        stats: BaselineStats,
        anchor: VenueAnchorReport,
        ladder: NotionalLadderResult | None,
        red_flags: list[dict[str, Any]],
        score: float,
        breakout_duration_s: float,
        is_fresh_impulse: bool,
        now_ms: int,
        regime: ArbitrageRegimeReport | None = None,
        eval_track: str = EVAL_TRACK_STANDARD,
        eval_track_reason: str = "standard",
        short_window_scalp: bool = False,
        scalp_zero_funding_net_pct: float | None = None,
        scalp_exec_net_room_pct: float | None = None,
        tail_60m_net_cf_pct: float | None = None,
        scalp_window_minutes: float | None = None,
        effective_p50_override: float | None = None,
        recent_4h_p50_pct: float | None = None,
        recent_4h_p90_pct: float | None = None,
        risk_penalty: float | None = None,
    ) -> SemiAutoSignalCandidate:
        sig_key = signal_key_for_route(
            "SPREAD_REVERSION",
            opp.type.value,
            opp.symbol,
            opp.buy_exchange,
            opp.buy_market_type.value,
            opp.sell_exchange,
            opp.sell_market_type.value,
            buy_hl_dex=opp.buy_dex,
            sell_hl_dex=opp.sell_dex,
        )
        ref_tier = self._pick_reference_tier(ladder, self.thresholds.reference_notional_usdt) if ladder else None
        effective_p50 = _effective_structural_p50(stats, regime_code=(regime.code if regime is not None else ""))
        if effective_p50_override is not None and isfinite(effective_p50_override):
            effective_p50 = min(effective_p50, float(effective_p50_override))
        spread_net: float | None = None
        conservative_net: float | None = None
        reversion_net: float | None = None
        if ref_tier is not None and ref_tier.executable_open_pct is not None:
            spread_net = (
                ref_tier.spread_net_edge_pct
                if ref_tier.spread_net_edge_pct is not None
                else (ref_tier.executable_open_pct - ref_tier.cost_pct)
            )
            funding_drag = min(0.0, float(ref_tier.funding_edge_pct))
            if regime is not None and regime.conservative_funding_drag_pct is not None:
                funding_drag = min(funding_drag, float(regime.conservative_funding_drag_pct))
            conservative_net = spread_net + funding_drag
            reversion_net = (
                max(0.0, float(ref_tier.executable_open_pct) - effective_p50)
                - float(ref_tier.cost_pct)
                + funding_drag
            )
        else:
            est_fee = max(0.0, float(opp.open_spread_pct) - float(opp.fee_adjusted_open_pct))
            est_drag = (
                min(0.0, float(regime.conservative_funding_drag_pct or 0.0))
                if regime is not None
                else 0.0
            )
            reversion_net = max(0.0, float(opp.open_spread_pct) - effective_p50) - est_fee + est_drag
        now_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=UTC)
        buy_is_spot = opp.buy_market_type == MarketType.SPOT
        sell_is_spot = opp.sell_market_type == MarketType.SPOT
        buy_rate_val = (
            0.0
            if buy_is_spot
            else (
                regime.buy_leg.effective_funding_rate_pct
                if (regime is not None and _finite_float(regime.buy_leg.effective_funding_rate_pct) is not None)
                else (
                    opp.funding_next_rate_buy_pct
                    if _finite_float(opp.funding_next_rate_buy_pct) is not None
                    else opp.funding_rate_buy_pct
                )
            )
        )
        sell_rate_val = (
            0.0
            if sell_is_spot
            else (
                regime.sell_leg.effective_funding_rate_pct
                if (regime is not None and _finite_float(regime.sell_leg.effective_funding_rate_pct) is not None)
                else (
                    opp.funding_next_rate_sell_pct
                    if _finite_float(opp.funding_next_rate_sell_pct) is not None
                    else opp.funding_rate_sell_pct
                )
            )
        )
        buy_rate = _finite_float(buy_rate_val)
        sell_rate = _finite_float(sell_rate_val)
        buy_iv = None if buy_is_spot else (
            _positive_hours(opp.buy_funding_interval_hours)
            or (
                _positive_hours(regime.buy_leg.interval_hours)
                if (
                    regime is not None
                    and (
                        _finite_float(regime.buy_leg.raw_funding_rate_pct) is not None
                        or regime.buy_leg.next_settlement_time is not None
                    )
                )
                else None
            )
        )
        sell_iv = None if sell_is_spot else (
            _positive_hours(opp.sell_funding_interval_hours)
            or (
                _positive_hours(regime.sell_leg.interval_hours)
                if (
                    regime is not None
                    and (
                        _finite_float(regime.sell_leg.raw_funding_rate_pct) is not None
                        or regime.sell_leg.next_settlement_time is not None
                    )
                )
                else None
            )
        )
        buy_next_t = None if buy_is_spot else _advance_future_settlement(
            (regime.buy_leg.next_settlement_time if regime is not None else None)
            or _parse_utc_datetime(opp.funding_next_time_buy),
            buy_iv,
            now_dt,
        )
        sell_next_t = None if sell_is_spot else _advance_future_settlement(
            (regime.sell_leg.next_settlement_time if regime is not None else None)
            or _parse_utc_datetime(opp.funding_next_time_sell),
            sell_iv,
            now_dt,
        )
        next_t, next_mins, imm_net, _b_settles, _s_settles = _compute_immediate_settlement_snapshot(
            buy_is_spot=buy_is_spot,
            sell_is_spot=sell_is_spot,
            buy_rate_pct=buy_rate,
            sell_rate_pct=sell_rate,
            buy_next_time=buy_next_t,
            sell_next_time=sell_next_t,
            buy_interval_hours=buy_iv,
            sell_interval_hours=sell_iv,
            now=now_dt,
        )
        interval_mismatch: str | None = None
        if regime is not None and regime.interval_mismatch and buy_iv is not None and sell_iv is not None:
            interval_mismatch = regime.interval_mismatch
        elif (
            not buy_is_spot
            and not sell_is_spot
            and buy_iv is not None
            and sell_iv is not None
            and abs(buy_iv - sell_iv) > 1e-6
        ):
            interval_mismatch = f"{_format_interval_hours(buy_iv)} vs {_format_interval_hours(sell_iv)}"

        hourly_net: float | None = (
            regime.hourly_net_funding_pct
            if (regime is not None and _finite_float(regime.hourly_net_funding_pct) is not None)
            else (
                _finite_float(opp.net_funding_next_hourly_pct)
                if _finite_float(opp.net_funding_next_hourly_pct) is not None
                else _finite_float(opp.net_funding_hourly_pct)
            )
        )
        if hourly_net is None:
            b_hr = 0.0 if buy_is_spot else ((buy_rate / buy_iv) if (buy_rate is not None and buy_iv) else None)
            s_hr = 0.0 if sell_is_spot else ((sell_rate / sell_iv) if (sell_rate is not None and sell_iv) else None)
            if b_hr is not None and s_hr is not None:
                hourly_net = s_hr - b_hr

        same_interval_confirmed = (
            buy_is_spot
            or sell_is_spot
            or (
                interval_mismatch is None
                and buy_iv is not None
                and sell_iv is not None
                and abs(buy_iv - sell_iv) <= 1e-6
            )
        )
        same_interval_single_diff: float | None = None
        if same_interval_confirmed and buy_rate is not None and sell_rate is not None:
            same_interval_single_diff = sell_rate - buy_rate

        sp_buy_prem = _extract_route_leg_premium_pct(
            is_spot=buy_is_spot,
            regime_leg=regime.buy_leg if regime is not None else None,
            anchor=anchor,
            side="buy",
            opp_fallback=opp.mark_index_diff_buy_pct,
        )
        sp_sell_prem = _extract_route_leg_premium_pct(
            is_spot=sell_is_spot,
            regime_leg=regime.sell_leg if regime is not None else None,
            anchor=anchor,
            side="sell",
            opp_fallback=opp.mark_index_diff_sell_pct,
        )
        metrics: dict[str, Any] = {
            "open_spread_pct": round(opp.open_spread_pct, 4),
            "close_spread_pct": round(opp.close_spread_pct, 4),
            "book_width_pct": _book_width_from_spreads(opp.open_spread_pct, opp.close_spread_pct),
            "buy_volume_24h_usdt": (
                round(float(opp.buy_volume_24h_usdt), 2)
                if _finite_float(opp.buy_volume_24h_usdt) is not None
                else None
            ),
            "sell_volume_24h_usdt": (
                round(float(opp.sell_volume_24h_usdt), 2)
                if _finite_float(opp.sell_volume_24h_usdt) is not None
                else None
            ),
            "buy_premium_pct": sp_buy_prem,
            "sell_premium_pct": sp_sell_prem,
            "fee_adjusted_open_pct": round(opp.fee_adjusted_open_pct, 4),
            "executable_open_pct": round(ref_tier.executable_open_pct, 4) if (ref_tier and ref_tier.executable_open_pct is not None) else None,
            "spread_net_edge_pct": round(spread_net, 4) if spread_net is not None else None,
            "funding_edge_pct": round(ref_tier.funding_edge_pct, 4) if ref_tier is not None else None,
            "conservative_net_edge_pct": round(conservative_net, 4) if conservative_net is not None else None,
            "reversion_net_edge_pct": round(reversion_net, 4) if (reversion_net is not None and isfinite(reversion_net)) else None,
            "effective_p50_pct": round(effective_p50, 4),
            "net_edge_pct": round(ref_tier.net_edge_pct, 4) if (ref_tier and ref_tier.net_edge_pct is not None) else None,
            "max_positive_edge_usdt": ladder.max_positive_edge_usdt if ladder else None,
            "baseline_p50_pct": stats.p50,
            "baseline_p90_pct": stats.p90,
            "delta_from_p50_pct": stats.delta_from_p50_pct,
            "outlier_leg": anchor.outlier_leg,
            "healthy_venue_count": anchor.healthy_venue_count,
            "breakout_duration_s": round(breakout_duration_s, 1),
            "is_fresh_impulse": is_fresh_impulse,
            "volume_24h_usdt": known_volume_24h_usdt(opp),
            "opportunity_id": opp.id,
            "eval_track": eval_track,
            "eval_track_reason": eval_track_reason,
        }
        if short_window_scalp:
            metrics["short_window_scalp"] = True
            if scalp_zero_funding_net_pct is not None and isfinite(scalp_zero_funding_net_pct):
                metrics["scalp_zero_funding_net_pct"] = round(float(scalp_zero_funding_net_pct), 4)
            if scalp_exec_net_room_pct is not None and isfinite(scalp_exec_net_room_pct):
                metrics["scalp_exec_net_room_pct"] = round(float(scalp_exec_net_room_pct), 4)
            if tail_60m_net_cf_pct is not None and isfinite(tail_60m_net_cf_pct):
                metrics["tail_60m_net_cf_pct"] = round(float(tail_60m_net_cf_pct), 4)
            if scalp_window_minutes is not None and isfinite(scalp_window_minutes):
                metrics["scalp_window_minutes"] = round(float(scalp_window_minutes), 1)
        if eval_track_reason == "trial_high_p50_zero_funding":
            metrics["high_p50_zero_funding_wave"] = True
            if recent_4h_p50_pct is not None and isfinite(recent_4h_p50_pct):
                metrics["recent_4h_p50_pct"] = round(float(recent_4h_p50_pct), 4)
            if recent_4h_p90_pct is not None and isfinite(recent_4h_p90_pct):
                metrics["recent_4h_p90_pct"] = round(float(recent_4h_p90_pct), 4)
        if buy_rate is not None:
            metrics["buy_funding_rate_pct"] = round(buy_rate, 4)
        if sell_rate is not None:
            metrics["sell_funding_rate_pct"] = round(sell_rate, 4)
        if buy_iv is not None:
            metrics["buy_funding_interval_hours"] = int(round(buy_iv)) if abs(buy_iv - round(buy_iv)) < 1e-6 else buy_iv
        if sell_iv is not None:
            metrics["sell_funding_interval_hours"] = int(round(sell_iv)) if abs(sell_iv - round(sell_iv)) < 1e-6 else sell_iv
        if buy_next_t is not None:
            metrics["buy_next_settlement_time"] = buy_next_t.isoformat()
            metrics["buy_minutes_to_settlement"] = round(max(0.0, (buy_next_t - now_dt).total_seconds() / 60.0), 1)
        if sell_next_t is not None:
            metrics["sell_next_settlement_time"] = sell_next_t.isoformat()
            metrics["sell_minutes_to_settlement"] = round(max(0.0, (sell_next_t - now_dt).total_seconds() / 60.0), 1)
        if next_t is not None:
            metrics["next_settlement_time"] = next_t.isoformat()
        if next_mins is not None:
            metrics["minutes_to_settlement"] = round(next_mins, 1)
        if imm_net is not None:
            metrics["immediate_settlement_net_cashflow_pct"] = round(imm_net, 5)
        if same_interval_single_diff is not None:
            metrics["next_funding_edge_pct"] = round(same_interval_single_diff, 4)
        if interval_mismatch is not None:
            metrics["funding_interval_mismatch"] = interval_mismatch
        if hourly_net is not None:
            metrics["hourly_net_funding_pct"] = round(hourly_net, 4)
        if anchor.buy_sell_index_diff_pct is not None and isfinite(anchor.buy_sell_index_diff_pct):
            metrics["buy_sell_index_diff_pct"] = round(anchor.buy_sell_index_diff_pct, 4)
        if regime is not None:
            metrics["regime_code"] = regime.code
            metrics["regime_label"] = regime.label
            metrics["direction_advice"] = regime.direction_advice
            metrics["rule_change_active"] = regime.rule_change_active
            metrics["cap_mismatch_risk"] = bool(regime.cap_mismatch_risk)
            metrics["cap_asymmetry_excess_4h_pct"] = round(float(regime.cap_asymmetry_excess_4h_pct), 4)
            metrics["symmetric_cap_neutralized"] = bool(regime.symmetric_cap_neutralized)
            cap_summary_str = _format_cap_summary(regime)
            if cap_summary_str:
                metrics["cap_summary"] = cap_summary_str
            if regime.expected_4h_net_funding_pct is not None and isfinite(regime.expected_4h_net_funding_pct):
                metrics["expected_4h_net_funding_pct"] = round(regime.expected_4h_net_funding_pct, 4)
            if regime.projected_4h_net_funding_pct is not None and isfinite(regime.projected_4h_net_funding_pct):
                metrics["projected_4h_net_funding_pct"] = round(regime.projected_4h_net_funding_pct, 4)
            if regime.buy_leg.reset_suspected:
                metrics["buy_funding_reset_suspected"] = True
            if regime.sell_leg.reset_suspected:
                metrics["sell_funding_reset_suspected"] = True
        if risk_penalty is not None and isfinite(risk_penalty):
            metrics["risk_penalty"] = round(float(risk_penalty), 2)
        _populate_funding_bounds_and_diff(
            metrics,
            buy_is_spot=buy_is_spot,
            sell_is_spot=sell_is_spot,
            buy_rate=buy_rate,
            sell_rate=sell_rate,
            buy_cap=regime.buy_leg.cap_pct if regime is not None else None,
            buy_floor=regime.buy_leg.floor_pct if regime is not None else None,
            sell_cap=regime.sell_leg.cap_pct if regime is not None else None,
            sell_floor=regime.sell_leg.floor_pct if regime is not None else None,
        )
        sig_id = (
            watch_signal_id(
                sig_key,
                buy_raw_symbol=opp.buy_raw_symbol or opp.symbol,
                sell_raw_symbol=opp.sell_raw_symbol or opp.symbol,
            )
            if tier == "WATCH"
            else uuid4().hex[:16]
        )
        return SemiAutoSignalCandidate(
            signal_id=sig_id,
            signal_key=sig_key,
            strategy_type="SPREAD_REVERSION",
            tier=tier,
            symbol=opp.symbol,
            pair_type=opp.type.value,
            route={
                "symbol": opp.symbol,
                "pair_type": opp.type.value,
                "buy_exchange": opp.buy_exchange,
                "buy_market_type": opp.buy_market_type.value,
                "buy_raw_symbol": opp.buy_raw_symbol or opp.symbol,
                "buy_hl_dex": opp.buy_dex,
                "sell_exchange": opp.sell_exchange,
                "sell_market_type": opp.sell_market_type.value,
                "sell_raw_symbol": opp.sell_raw_symbol or opp.symbol,
                "sell_hl_dex": opp.sell_dex,
            },
            metrics=metrics,
            red_flags=tuple(red_flags),
            score=min(100.0, max(0.0, score)),
            expires_at_ms=now_ms + self.thresholds.spread_signal_ttl_seconds * 1000,
            created_at_ms=now_ms,
        )

    async def evaluate_unified_queue(
        self,
        opportunities: list[Opportunity],
        markets: list[MarketSnapshot],
        risk_settings: RiskSettings,
        *,
        fee_settings: FeeSettings | None = None,
        fake_scorer: FakeOpportunityScorer | None = None,
        trading_schedule: Any = None,
        now: datetime | None = None,
        slot_seconds: float = 5.0,
        budget: Any = None,
        _markets_already_observed: bool = False,
    ) -> dict[str, list[SemiAutoSignalCandidate]]:
        """P0-b 统一机会队列引擎：多视界 V* 准入 + 8 条硬垃圾 + 软瑕疵 + 4 维 ε-前沿 + S/J/O 15 席 + 论点状态机 + 独立推送策略器。"""
        from app.runtime.cooperative import YieldBudget
        from app.runtime.perf_flags import perf_yield_ms

        eff_budget = budget if budget is not None else YieldBudget(budget_ms=perf_yield_ms())
        current = now or datetime.now(UTC)
        now_s = int(current.timestamp())
        now_ms = int(current.timestamp() * 1000)
        f_settings = fee_settings or FeeSettings()
        ignored = ignored_exchange_set(risk_settings)
        effective_excluded = self._effective_excluded_exchanges(risk_settings)
        disfavored_exchanges = frozenset(
            ex.strip().lower() for ex in getattr(risk_settings, "triage_disfavored_exchanges", ()) if ex and ex.strip()
        )
        watched_symbols = frozenset(
            sym.strip().upper() for sym in getattr(risk_settings, "triage_watched_symbols", ()) if sym and sym.strip()
        )
        blacklisted_symbols = frozenset(
            sym.strip().upper() for sym in getattr(risk_settings, "excluded_symbols", ()) if sym and sym.strip()
        )
        anchor_max_age = max(30.0, float(risk_settings.stale_after_seconds))
        frozen_keys = frozenset(fake_scorer.frozen) if fake_scorer is not None else frozenset()
        th = self.thresholds

        if not _markets_already_observed:
            await self.premium_funding_memory.observe_markets_cooperative(
                markets, excluded_exchanges=effective_excluded, now=current, budget=eff_budget,
            )
        markets_by_sym: dict[str, list[MarketSnapshot]] = {}
        market_exact_idx: dict[tuple[str, str, MarketType, str | None, str], MarketSnapshot] = {}
        for m_idx, m in enumerate(markets):
            if m_idx > 0 and m_idx % 128 == 0:
                await eff_budget.maybe_yield()
            sym_k = m.symbol.upper()
            markets_by_sym.setdefault(sym_k, []).append(m)
            ex_l = m.exchange.strip().lower()
            dex_k = (m.dex or "").strip().lower() or ("main" if ex_l == "hyperliquid" else None)
            raw_k = (m.raw_symbol or "").strip().lower()
            if raw_k:
                mk_key = (sym_k, ex_l, m.market_type, dex_k, raw_k)
                prev_m = market_exact_idx.get(mk_key)
                if prev_m is None or _market_observed_at(m) > _market_observed_at(prev_m):
                    market_exact_idx[mk_key] = m

        # 第一阶段：前置黑名单剔除 + 无损硬垃圾/上界剪枝 + 粗算多视界 V*、软瑕疵（零 continue 误杀 NVDUSDT 类好肉）
        pre_entries: list[tuple[FrontierRouteEntry, Opportunity, BaselineStats, VenueAnchorReport, list[dict[str, Any]], ArbitrageRegimeReport, MarketSnapshot | None, MarketSnapshot | None]] = []
        seen_symbols_this_tick: set[str] = set()
        symbol_wide_hard_reject: dict[str, str] = {}
        hard_rejected_by_route: dict[str, str] = {}
        bad_tick_by_route: set[str] = set()
        intel_ctx_cache: dict[tuple[str, str, str, str, str, str, str], Any] = {}
        heavy_eval_count = 0

        def _lookup_leg_market(
            sym_k: str,
            sym_mkts: list[MarketSnapshot],
            *,
            exchange: str,
            market_type: MarketType,
            raw_symbol: str | None,
            hl_dex: str | None,
        ) -> MarketSnapshot | None:
            ex_l = exchange.strip().lower()
            raw_k = (raw_symbol or "").strip().lower()
            if raw_k:
                dex_k = (hl_dex or "").strip().lower() or ("main" if ex_l == "hyperliquid" else None)
                hit = market_exact_idx.get((sym_k, ex_l, market_type, dex_k, raw_k))
                if hit is not None:
                    return hit
            return self._find_route_market(
                sym_mkts,
                exchange=exchange,
                market_type=market_type,
                raw_symbol=raw_symbol,
                hl_dex=hl_dex,
            )

        def _leg_funding_8h_ub(mkt: MarketSnapshot) -> float:
            if mkt.market_type != MarketType.FUTURE:
                return 0.0
            r_mag = 0.0
            for rv in (mkt.funding_rate_pct, mkt.funding_next_rate_pct, mkt.premium_index_pct):
                if rv is not None and isfinite(rv):
                    a = abs(float(rv))
                    if a > r_mag:
                        r_mag = a
            if mkt.index_price is not None and isfinite(mkt.index_price) and mkt.index_price > 0:
                if mkt.mark_price is not None and isfinite(mkt.mark_price) and mkt.mark_price > 0:
                    a = abs((mkt.mark_price - mkt.index_price) / mkt.index_price * 100.0)
                    if a > r_mag:
                        r_mag = a
                if isfinite(mkt.bid) and isfinite(mkt.ask) and mkt.bid > 0 and mkt.ask > 0:
                    mid = 0.5 * (mkt.bid + mkt.ask)
                    a = abs((mid - mkt.index_price) / mkt.index_price * 100.0)
                    if a > r_mag:
                        r_mag = a
            iv_h = max(1.0, float(mkt.funding_interval_hours or 1))
            return (r_mag + 0.03) * (8.0 / iv_h + 1.0)

        def _is_leg_funding_unstable(mkt: MarketSnapshot | None) -> bool:
            if mkt is None or mkt.market_type == MarketType.SPOT:
                return False
            pf_k = (
                mkt.exchange.strip().lower(),
                mkt.market_type.value,
                mkt.symbol.strip().upper(),
                (mkt.raw_symbol or "").strip().upper(),
                (mkt.dex or ("main" if mkt.exchange.strip().lower() == "hyperliquid" else "")).strip().lower(),
            )
            return self.premium_funding_memory.funding_rate_unstable(pf_k, now_s=now_s)

        for opp_idx, opp in enumerate(opportunities):
            if opp_idx > 0 and opp_idx % 64 == 0:
                await eff_budget.maybe_yield()
            if opp.type == OpportunityType.SS or self._is_reverse_sf(opp):
                continue
            sym_u = opp.symbol.strip().upper()
            b_ex = opp.buy_exchange.strip().lower()
            s_ex = opp.sell_exchange.strip().lower()
            seen_symbols_this_tick.add(sym_u)
            opp_route_keys = (
                signal_key_for_route(
                    "SPREAD_REVERSION",
                    opp.type.value,
                    opp.symbol,
                    opp.buy_exchange,
                    opp.buy_market_type.value,
                    opp.sell_exchange,
                    opp.sell_market_type.value,
                    buy_hl_dex=opp.buy_dex,
                    sell_hl_dex=opp.sell_dex,
                ),
                signal_key_for_route(
                    "FUNDING_CARRY",
                    opp.type.value,
                    opp.symbol,
                    opp.buy_exchange,
                    opp.buy_market_type.value,
                    opp.sell_exchange,
                    opp.sell_market_type.value,
                    buy_hl_dex=opp.buy_dex,
                    sell_hl_dex=opp.sell_dex,
                ),
            )
            # 硬垃圾 ⑧ 前置剔除省 depth20 配额（整币拉黑按 sym 记；所级/路线级屏蔽按 route_key 精确记，绝不误杀同币健康波次）
            if sym_u in blacklisted_symbols or symbol_is_excluded(opp.symbol, risk_settings):
                symbol_wide_hard_reject.setdefault(sym_u, "USER_BLACKLIST")
                if self.feedback_store is not None:
                    self.feedback_store.record_reject_reason("USER_BLACKLIST")
                continue
            if venues_match_any(effective_excluded, b_ex, opp.buy_dex, opp.buy_raw_symbol) or venues_match_any(
                effective_excluded, s_ex, opp.sell_dex, opp.sell_raw_symbol
            ):
                for rk_i in opp_route_keys:
                    hard_rejected_by_route.setdefault(rk_i, "USER_BLACKLIST")
                if self.feedback_store is not None:
                    self.feedback_store.record_reject_reason("USER_BLACKLIST")
                continue
            if big_spread_is_muted(opp, risk_settings, current):
                for rk_i in opp_route_keys:
                    hard_rejected_by_route.setdefault(rk_i, "USER_MUTED")
                continue
            # #T055: 现网主队列入口拦截 >= 2.0× 量级/面值异常，收口在途波次且绝不污染 p50 基线
            if is_price_scale_anomaly(opp.buy_bid, opp.buy_ask, opp.sell_bid, opp.sell_ask)[0]:
                for rk_i in opp_route_keys:
                    hard_rejected_by_route.setdefault(rk_i, "PRICE_SCALE_ANOMALY")
                continue
            if self._is_v23_usdc_or_same_ex_opp(opp):
                continue
            if not is_opportunity_tradable(opp, current):
                continue
            if opp.identity_enforced and (
                opp.validation is None
                or not opp.validation.capabilities.strategy_alert
                or opp.validation.expires_at <= current
            ):
                continue
            if self._is_frozen_leg(opp, fake_scorer):
                for rk_i in opp_route_keys:
                    hard_rejected_by_route.setdefault(rk_i, "LEG_HARD_BLOCKED")
                if self.feedback_store is not None:
                    self.feedback_store.record_reject_reason("LEG_HARD_BLOCKED")
                continue
            sym_markets = markets_by_sym.get(sym_u, [])
            b_mkt = _lookup_leg_market(
                sym_u,
                sym_markets,
                exchange=opp.buy_exchange,
                market_type=opp.buy_market_type,
                raw_symbol=opp.buy_raw_symbol,
                hl_dex=opp.buy_dex,
            )
            s_mkt = _lookup_leg_market(
                sym_u,
                sym_markets,
                exchange=opp.sell_exchange,
                market_type=opp.sell_market_type,
                raw_symbol=opp.sell_raw_symbol,
                hl_dex=opp.sell_dex,
            )

            # 坏 tick 检测（单拍 >30% 且对侧未同向）
            b_mid = (0.5 * (b_mkt.bid + b_mkt.ask)) if (b_mkt is not None and isfinite(b_mkt.bid) and isfinite(b_mkt.ask)) else None
            s_mid = (0.5 * (s_mkt.bid + s_mkt.ask)) if (s_mkt is not None and isfinite(s_mkt.bid) and isfinite(s_mkt.ask)) else None
            bad_tick = self.thesis_fsm.check_and_record_bad_tick(
                buy_key=(b_ex, opp.buy_market_type.value, opp.buy_raw_symbol or sym_u),
                buy_mid=b_mid,
                sell_key=(s_ex, opp.sell_market_type.value, opp.sell_raw_symbol or sym_u),
                sell_mid=s_mid,
                now_ms=now_ms,
            )

            vol = known_volume_24h_usdt(opp)
            vol_num = float(vol) if (vol is not None and isfinite(vol)) else 0.0
            route_k = baseline_route_key(
                opp.type.value,
                opp.symbol,
                opp.buy_exchange,
                opp.buy_market_type.value,
                opp.sell_exchange,
                opp.sell_market_type.value,
            )
            stats_before = self.baseline.stats(route_k, current_spread_pct=opp.open_spread_pct, now_s=now_s)
            if vol_num >= min(th.min_volume_24h_usdt, th.baseline_min_volume_24h_usdt):
                self.baseline.observe(route_k, opp.open_spread_pct, now_s)

            existing_wave = self.thesis_fsm.get_active(sym_u)

            # 无损前置硬垃圾 ⑤（坏 tick / 无效或超 15s 陈旧新报价）：避免对明显废报价执行全套重算阻塞事件循环
            if bad_tick:
                for rk_i in opp_route_keys:
                    bad_tick_by_route.add(rk_i)
                if self.feedback_store is not None:
                    self.feedback_store.record_reject_reason(HARD_REJECT_STALE_OR_BAD_TICK)
                continue
            quote_invalid = False
            for m_leg in (b_mkt, s_mkt):
                if m_leg is None:
                    continue
                if not (isfinite(m_leg.bid) and isfinite(m_leg.ask) and m_leg.bid > 0 and m_leg.ask > 0 and m_leg.ask >= m_leg.bid):
                    quote_invalid = True
                    break
                if existing_wave is None and m_leg.timestamp is not None:
                    if (current - _sv_as_utc(m_leg.timestamp)).total_seconds() > NEW_CAND_MAX_QUOTE_AGE_S:
                        quote_invalid = True
                        break
            if quote_invalid:
                for rk_i in opp_route_keys:
                    hard_rejected_by_route.setdefault(rk_i, HARD_REJECT_STALE_OR_BAD_TICK)
                if self.feedback_store is not None:
                    self.feedback_store.record_reject_reason(HARD_REJECT_STALE_OR_BAD_TICK)
                continue

            # 无损前置硬垃圾 ⑥（24h 成交额 < 20 万 U 或单腿 BBO 断层 > 0.60%）
            if vol_num < MIN_HARD_VOL_24H_USDT or _max_single_leg_bbo_gap_pct(b_mkt, s_mkt) > HARD_MAX_BBO_GAP_PCT:
                for rk_i in opp_route_keys:
                    hard_rejected_by_route.setdefault(rk_i, HARD_REJECT_THIN_VOL_OR_BBO)
                if self.feedback_store is not None:
                    self.feedback_store.record_reject_reason(HARD_REJECT_THIN_VOL_OR_BBO)
                continue

            # 数学严格无损 O(1) 上界剪枝：非在途、非关注、非 HL 路线若 V* 理论上界 <= 0（必不达 S/J/O/NEG_SAMPLE），直接跳过重计算
            if (
                existing_wave is None
                and sym_u not in watched_symbols
                and b_mkt is not None
                and s_mkt is not None
                and b_ex != "hyperliquid"
                and s_ex != "hyperliquid"
                and isfinite(opp.open_spread_pct)
            ):
                p50_lb = min(0.0, float(stats_before.p50)) if (stats_before.p50 is not None and isfinite(stats_before.p50)) else 0.0
                basis_ub = 0.85 * max(0.0, float(opp.open_spread_pct) - p50_lb)
                cf_ub = _leg_funding_8h_ub(b_mkt) + _leg_funding_8h_ub(s_mkt)
                cost_lb = (
                    2.0
                    * (
                        _leg_fee_pct(f_settings, opp.buy_exchange, opp.buy_market_type)
                        + _leg_fee_pct(f_settings, opp.sell_exchange, opp.sell_market_type)
                    )
                    + UNVERIFIED_MIN_SLIPPAGE_PCT
                )
                if basis_ub + cf_ub <= cost_lb:
                    if self.feedback_store is not None:
                        self.feedback_store.record_reject_reason(HARD_REJECT_V_NONPOS)
                    continue

            heavy_eval_count += 1
            await eff_budget.maybe_yield()

            anchor = build_venue_anchor(
                sym_markets,
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
                buy_raw_symbol=opp.buy_raw_symbol,
                sell_raw_symbol=opp.sell_raw_symbol,
                buy_hl_dex=opp.buy_dex,
                sell_hl_dex=opp.sell_dex,
                now=current,
                ignored_exchanges=ignored,
                excluded_ref_exchanges=self.excluded_ref_exchanges | self.excluded_signal_exchanges,
                max_age_seconds=anchor_max_age,
                frozen_market_keys=frozen_keys,
            )
            intel_cache_key = (
                sym_u,
                b_ex,
                s_ex,
                opp.buy_raw_symbol or "",
                opp.sell_raw_symbol or "",
                opp.buy_dex or "",
                opp.sell_dex or "",
            )
            intel_ctx = intel_ctx_cache.get(intel_cache_key)
            if intel_ctx is None:
                intel_ctx = self.event_intel.get_symbol_context(
                    opp.symbol,
                    exchanges=(opp.buy_exchange, opp.sell_exchange),
                    buy_raw_symbol=opp.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    buy_hl_dex=opp.buy_dex,
                    sell_hl_dex=opp.sell_dex,
                    now_ms=now_ms,
                )
                intel_ctx_cache[intel_cache_key] = intel_ctx
            flags: list[dict[str, Any]] = [f.to_dict() for f in intel_ctx.red_flags]
            if self.delisting_index is not None:
                dl = self.delisting_index.build_red_flag(
                    opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=opp.buy_market_type.value,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=opp.sell_market_type.value,
                    buy_raw_symbol=opp.buy_raw_symbol,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    now=current,
                )
                if dl is not None:
                    flags.insert(0, dl)

            # #T052: 跨所派息窗口与无公告疑似派息抢跑复合检测（压入观察层，不丢进垃圾桶也不发强推）
            if self.dividend_index is not None:
                def _leg_prem_for_div(mkt: MarketSnapshot | None) -> float | None:
                    if mkt is None or mkt.market_type == MarketType.SPOT:
                        return None
                    if mkt.premium_index_pct is not None and isfinite(float(mkt.premium_index_pct)):
                        return float(mkt.premium_index_pct)
                    if mkt.mark_price and mkt.index_price and mkt.index_price > 0:
                        return (float(mkt.mark_price) - float(mkt.index_price)) / float(mkt.index_price) * 100.0
                    return None

                ref_px_div = None
                for _cand_px in (
                    s_mkt.index_price if s_mkt is not None else None,
                    b_mkt.index_price if b_mkt is not None else None,
                    s_mkt.mark_price if s_mkt is not None else None,
                    b_mkt.mark_price if b_mkt is not None else None,
                ):
                    if _cand_px is not None and isfinite(float(_cand_px)) and float(_cand_px) > 0:
                        ref_px_div = float(_cand_px)
                        break

                div_res = self.dividend_index.evaluate_route(
                    opp.symbol,
                    buy_exchange=opp.buy_exchange,
                    buy_market_type=opp.buy_market_type.value,
                    buy_raw_symbol=opp.buy_raw_symbol,
                    buy_hl_dex=opp.buy_dex,
                    sell_exchange=opp.sell_exchange,
                    sell_market_type=opp.sell_market_type.value,
                    sell_raw_symbol=opp.sell_raw_symbol,
                    sell_hl_dex=opp.sell_dex,
                    buy_premium_pct=_leg_prem_for_div(b_mkt),
                    sell_premium_pct=_leg_prem_for_div(s_mkt),
                    buy_funding_rate_pct=(float(b_mkt.funding_rate_pct) if (b_mkt is not None and b_mkt.funding_rate_pct is not None and isfinite(float(b_mkt.funding_rate_pct))) else None),
                    sell_funding_rate_pct=(float(s_mkt.funding_rate_pct) if (s_mkt is not None and s_mkt.funding_rate_pct is not None and isfinite(float(s_mkt.funding_rate_pct))) else None),
                    buy_funding_interval_hours=(b_mkt.funding_interval_hours if b_mkt is not None else opp.buy_funding_interval_hours),
                    sell_funding_interval_hours=(s_mkt.funding_interval_hours if s_mkt is not None else opp.sell_funding_interval_hours),
                    open_spread_pct=float(opp.open_spread_pct),
                    ref_price=ref_px_div,
                    now=current,
                )
                if div_res.triggered:
                    div_flag = div_res.to_red_flag()
                    if div_flag is not None:
                        # 替换同源 CORP_ACTION_DIVIDEND 硬拒，避免直接被 check_hard_garbage 吞进 DROPPED 而不出现在观察层
                        flags = [
                            div_flag,
                            *[f for f in flags if not (isinstance(f, dict) and f.get("code") == "CORP_ACTION_DIVIDEND")],
                        ]

            regime = analyze_arb_regime(
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
                markets=sym_markets,
                opp=opp,
                buy_market=b_mkt,
                sell_market=s_mkt,
                baseline_p50_pct=stats_before.p50,
                delta_from_p50_pct=stats_before.delta_from_p50_pct,
                strategy_type="SPREAD_REVERSION",
                memory=self.premium_funding_memory,
                funding_rule_index=self.funding_rule_index,
                excluded_exchanges=effective_excluded,
                now=current,
                denoise_instant_premium=True,
                p50_is_structural=(_structural_p50_weight(stats_before) >= 0.50),
                trading_schedule=trading_schedule,
            )
            if regime.code == TRAP_FLAG_CODE:
                flags.insert(
                    0,
                    EventIntelRedFlag(
                        code=TRAP_FLAG_CODE,
                        severity="hard",
                        title="高溢价错配僵局（正反皆不宜）",
                        detail=regime.headline,
                    ).to_dict(),
                )
            elif regime.cap_mismatch_risk:
                flags.append(
                    EventIntelRedFlag(
                        code=CAP_MISMATCH_FLAG_CODE,
                        severity="warning",
                        title="封顶不对称尾险",
                        detail=regime.cap_mismatch_detail,
                    ).to_dict()
                )
            gate_pre = self._evaluate_route_open_gate(
                sym_markets=sym_markets,
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                buy_raw_symbol=opp.buy_raw_symbol,
                buy_ask=opp.buy_ask,
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
                sell_raw_symbol=opp.sell_raw_symbol,
                sell_bid=opp.sell_bid,
                buy_bid=opp.buy_bid,
                sell_ask=opp.sell_ask,
                buy_price_multiplier=opp.buy_price_multiplier,
                sell_price_multiplier=opp.sell_price_multiplier,
                buy_dex=opp.buy_dex,
                sell_dex=opp.sell_dex,
                regime=regime,
                now=current,
            )
            if gate_pre is not None:
                gate_flags = [*gate_pre.hard_flags(), *gate_pre.soft_warnings()]
                if gate_flags:
                    flags = _insert_open_gate_flags(flags, gate_flags)

            base_anchor = _effective_structural_p50(stats_before, regime_code=regime.code)
            eff_anchor = (
                self.thesis_fsm.effective_drifted_anchor(
                    existing_wave,
                    current_spread_pct=float(opp.open_spread_pct),
                    now_ms=now_ms,
                )
                if existing_wave is not None
                else base_anchor
            )
            valuation = evaluate_route_multivalue(
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
                open_exec_pct=float(opp.open_spread_pct),
                anchor_pct=eff_anchor,
                buy_market=b_mkt,
                sell_market=s_mkt,
                regime=regime,
                fee_settings=f_settings,
                depth_verified=False,
                prev_h_star=existing_wave.h_star if existing_wave is not None else None,
                now=current,
                trading_schedule=trading_schedule,
            )

            abs_idx_diff = (
                abs(float(anchor.buy_sell_index_diff_pct))
                if (anchor.buy_sell_index_diff_pct is not None and isfinite(anchor.buy_sell_index_diff_pct))
                else None
            )
            max_abs_prem = _regime_max_abs_premium_pct(regime)
            est_drag = min(0.0, float(regime.conservative_funding_drag_pct or 0.0))
            risk_pen = _compute_structural_risk_penalty(
                funding_drag_pct=est_drag,
                max_abs_prem_pct=max_abs_prem,
                abs_index_diff_pct=abs_idx_diff,
                cap_asymmetry_excess_4h_pct=regime.cap_asymmetry_excess_4h_pct,
                symmetric_cap_neutralized=regime.symmetric_cap_neutralized,
            )
            # 统一质量分：融合多视界 V* 与流动度/风险扣分，确保好肉 (NVDUSDT) >= 18 分、高危垃圾 < 18 分
            vol_pts = 15.0 if vol_num >= 2_000_000 else (9.0 if vol_num >= 1_000_000 else (5.0 if vol_num >= 200_000 else 0.0))
            impulse_pts = 12.0 if (anchor.outlier_leg in {"buy", "sell"}) else 5.0
            coarse_score = round(
                min(100.0, max(0.0, _score_reversion_edge_pts(max(0.0, valuation.v_star), max_pts=58.0) + vol_pts + impulse_pts - risk_pen)),
                2,
            )
            sig_key = signal_key_for_route(
                "FUNDING_CARRY" if valuation.family == "CARRY" else "SPREAD_REVERSION",
                opp.type.value,
                opp.symbol,
                opp.buy_exchange,
                opp.buy_market_type.value,
                opp.sell_exchange,
                opp.sell_market_type.value,
                buy_hl_dex=opp.buy_dex,
                sell_hl_dex=opp.sell_dex,
            )
            is_incumbent = existing_wave is not None and existing_wave.primary_route_key == sig_key

            hard_rej = check_hard_garbage(
                symbol=sym_u,
                buy_exchange=b_ex,
                sell_exchange=s_ex,
                valuation=valuation,
                score=coarse_score,
                is_incumbent=is_incumbent,
                regime=regime,
                red_flags=flags,
                depth_verified=False,
                depth_usdt=None,
                volume_min_usdt=vol_num,
                buy_market=b_mkt,
                sell_market=s_mkt,
                new_listing_no_baseline=stats_before.new_listing_no_baseline,
                blacklisted_exchanges=effective_excluded,
                blacklisted_symbols=blacklisted_symbols,
                is_new_candidate=(existing_wave is None),
                bad_tick_detected=bad_tick,
                now=current,
            )
            if hard_rej is not None:
                if bad_tick and hard_rej == "STALE_OR_BAD_TICK":
                    for rk_i in opp_route_keys:
                        bad_tick_by_route.add(rk_i)
                else:
                    for rk_i in opp_route_keys:
                        hard_rejected_by_route.setdefault(rk_i, hard_rej)
                if self.feedback_store is not None:
                    self.feedback_store.record_reject_reason(hard_rej)
                    # 20% 探索负样本抽样（日 <= 40 条）
                    if valuation.v_star >= 0.05:
                        self.feedback_store.enqueue_buffered_snapshot(
                            event="NEG_SAMPLE",
                            group_key=f"{sym_u}:neg",
                            wave_id="neg",
                            signal_id=None,
                            symbol=sym_u,
                            tier="DROPPED",
                            family=valuation.family,
                            h_star=valuation.h_star,
                            v_star=valuation.v_star,
                            score=coarse_score,
                            primary_route_key=sig_key,
                            features={
                                "reject_reason": hard_rej,
                                "open_exec_pct": valuation.open_exec_pct,
                                "cost_pct": valuation.cost_pct,
                                "route": {
                                    "buy_exchange": b_ex,
                                    "buy_market_type": opp.buy_market_type.value,
                                    "sell_exchange": s_ex,
                                    "sell_market_type": opp.sell_market_type.value,
                                },
                            },
                            neg_bucket="explore",
                            ts_ms=now_ms,
                        )
                continue

            below_p90 = bool(
                (not stats_before.new_listing_no_baseline)
                and stats_before.p90 is not None
                and float(opp.open_spread_pct) < float(stats_before.p90)
            )
            funding_unstable_pair = _is_leg_funding_unstable(b_mkt) or _is_leg_funding_unstable(s_mkt)
            defects, conf = collect_soft_defects(
                buy_exchange=b_ex,
                sell_exchange=s_ex,
                valuation=valuation,
                volume_min_usdt=vol_num,
                depth_verified=False,
                new_listing_no_baseline=stats_before.new_listing_no_baseline,
                funding_unstable=funding_unstable_pair,
                regime=regime,
                buy_market=b_mkt,
                sell_market=s_mkt,
                below_p90=below_p90,
                disfavored_exchanges=disfavored_exchanges,
            )
            prem_soft_pen = (
                max(0.0, (max_abs_prem - 1.5) * 0.05)
                if (max_abs_prem is not None and not regime.symmetric_cap_neutralized)
                else 0.0
            )
            entry = FrontierRouteEntry(
                route_key=sig_key,
                symbol=sym_u,
                pair_type=opp.type.value,
                strategy_type=("FUNDING_CARRY" if valuation.family == "CARRY" else "SPREAD_REVERSION"),
                buy_exchange=b_ex,
                buy_market_type=opp.buy_market_type.value,
                sell_exchange=s_ex,
                sell_market_type=opp.sell_market_type.value,
                buy_raw_symbol=opp.buy_raw_symbol or sym_u,
                sell_raw_symbol=opp.sell_raw_symbol or sym_u,
                buy_hl_dex=opp.buy_dex,
                sell_hl_dex=opp.sell_dex,
                valuation=valuation,
                score=coarse_score,
                defects=defects,
                confidence=conf,
                volume_min_usdt=vol_num,
                depth_verified=False,
                depth_age_s=None,
                depth_usdt=None,
                prem_soft_penalty=prem_soft_pen,
                disfavored=bool(
                    venues_match_any(disfavored_exchanges, b_ex, opp.buy_dex, opp.buy_raw_symbol)
                    or venues_match_any(disfavored_exchanges, s_ex, opp.sell_dex, opp.sell_raw_symbol)
                ),
                trigger_mode=(CONFLUENCE_TRIGGER_MODE if valuation.family == "CARRY" else None),
            )
            pre_entries.append((entry, opp, stats_before, anchor, flags, regime, b_mkt, s_mkt))

        # 第二阶段：同币 4 维 ε-支配剪枝（先剪枝、再对各币主推/待升 S 路线执行每轮 <=5 次 depth20 验深）
        by_sym_raw: dict[str, list[tuple[Any, ...]]] = {}
        for row in pre_entries:
            by_sym_raw.setdefault(row[0].symbol, []).append(row)

        depth_budget = max(0, int(th.max_depth_checks_per_round))
        depth_used = 0
        # 按同币最高 V* 降序分配 depth20 预算
        sym_order = sorted(
            by_sym_raw.keys(),
            key=lambda s: max(r[0].valuation.v_star * r[0].confidence for r in by_sym_raw[s]),
            reverse=True,
        )
        sym_group_evals: list[tuple[str, str, float, dict[str, Any]]] = []
        o_candidates_mem: list[SemiAutoSignalCandidate] = []

        for sym_idx, sym_u in enumerate(sym_order):
            if sym_idx > 0 and sym_idx % 10 == 0:
                await asyncio.sleep(0)
            rows_for_sym = by_sym_raw[sym_u]
            existing_wave = self.thesis_fsm.get_active(sym_u)
            prev_frontier = frozenset(existing_wave.frontier_keys) if existing_wave is not None else frozenset()
            dom_streaks = self.thesis_fsm.active_frontier_dom_streaks(sym_u)

            entry_map: dict[str, tuple[Any, ...]] = {r[0].route_key: r for r in rows_for_sym}
            full_shadow, _ = prune_epsilon_frontier(
                [r[0] for r in rows_for_sym],
                max_k=None,
                prev_frontier_keys=prev_frontier,
                dom_streaks=dom_streaks,
            )

            # 对前沿 Top-2（单币 <= 2）执行实测 depth20 校验（若配置了 orderbook_validator 且未超每轮 5 次预算）
            verified_entries: list[FrontierRouteEntry] = []
            sym_depth_used = 0
            for idx_f, fe in enumerate(full_shadow):
                row_tuple = entry_map.get(fe.route_key)
                if row_tuple is None:
                    continue
                _orig_e, opp, stats_before, anchor, flags, regime, b_mkt, s_mkt = row_tuple
                updated_fe = fe
                ladder: NotionalLadderResult | None = None
                if (
                    self.orderbook_validator is not None
                    and idx_f < 2
                    and sym_depth_used < 2
                    and depth_used < depth_budget
                    and fe.valuation.v_star >= J_ENTER_V_STAR_PCT
                ):
                    depth_used += 1
                    sym_depth_used += 1
                    try:
                        ladder = await self.orderbook_validator.evaluate_notional_ladder(
                            opp, risk_settings, notionals=DEFAULT_LADDER_NOTIONALS, leg_timeout_seconds=2.0
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("unified_queue depth check skipped symbol=%s err=%s", sym_u, exc)
                        ladder = None
                    if ladder is not None:
                        ref_tier = self._pick_reference_tier(ladder, th.reference_notional_usdt)
                        depth_ok = bool(
                            ladder.ok
                            and ref_tier is not None
                            and ref_tier.fully_filled
                            and ladder.max_positive_edge_usdt >= th.min_positive_edge_capacity_usdt
                        )
                        if not depth_ok:
                            # 硬垃圾 ③：已验深且 < 500U 直接踢除！
                            hard_rejected_by_route.setdefault(fe.route_key, "DEPTH_BELOW_500U")
                            if self.feedback_store is not None:
                                self.feedback_store.record_reject_reason("DEPTH_BELOW_500U")
                            continue
                        exec_open = float(ref_tier.executable_open_pct or opp.open_spread_pct)
                        # Huice v2.3 P0-A3：exec_open 已按实测 VWAP 扣除入场滑点，depth_slippage_pct 传 0.0 消除 1.85x 双扣
                        val_post = evaluate_route_multivalue(
                            buy_exchange=opp.buy_exchange,
                            buy_market_type=opp.buy_market_type,
                            sell_exchange=opp.sell_exchange,
                            sell_market_type=opp.sell_market_type,
                            open_exec_pct=exec_open,
                            anchor_pct=fe.valuation.anchor_pct,
                            buy_market=b_mkt,
                            sell_market=s_mkt,
                            regime=regime,
                            fee_settings=f_settings,
                            depth_slippage_pct=0.0,
                            depth_verified=True,
                            prev_h_star=existing_wave.h_star if existing_wave is not None else None,
                            now=current,
                            trading_schedule=trading_schedule,
                        )
                        below_p90 = bool(
                            (not stats_before.new_listing_no_baseline)
                            and stats_before.p90 is not None
                            and exec_open < float(stats_before.p90)
                        )
                        defects_post, conf_post = collect_soft_defects(
                            buy_exchange=fe.buy_exchange,
                            sell_exchange=fe.sell_exchange,
                            valuation=val_post,
                            volume_min_usdt=fe.volume_min_usdt,
                            depth_verified=True,
                            new_listing_no_baseline=stats_before.new_listing_no_baseline,
                            funding_unstable=(_is_leg_funding_unstable(b_mkt) or _is_leg_funding_unstable(s_mkt)),
                            regime=regime,
                            buy_market=b_mkt,
                            sell_market=s_mkt,
                            below_p90=below_p90,
                            disfavored_exchanges=disfavored_exchanges,
                        )
                        abs_idx_p = (
                            abs(float(anchor.buy_sell_index_diff_pct))
                            if (anchor.buy_sell_index_diff_pct is not None and isfinite(anchor.buy_sell_index_diff_pct))
                            else None
                        )
                        post_score = _score_spread_post_depth(
                            conservative_net_edge_pct=max(0.0, val_post.v_star),
                            max_positive_edge_usdt=ladder.max_positive_edge_usdt,
                            volume_24h_usdt=fe.volume_min_usdt,
                            is_fresh_impulse=(anchor.outlier_leg in {"buy", "sell"}),
                            delta_from_p50_pct=stats_before.delta_from_p50_pct,
                            reversion_net_edge_pct=max(0.0, val_post.v_star),
                            funding_drag_pct=min(0.0, float(regime.conservative_funding_drag_pct or 0.0)),
                            max_abs_prem_pct=_regime_max_abs_premium_pct(regime),
                            abs_index_diff_pct=abs_idx_p,
                            cap_asymmetry_excess_4h_pct=regime.cap_asymmetry_excess_4h_pct,
                            symmetric_cap_neutralized=regime.symmetric_cap_neutralized,
                        )
                        # 硬垃圾 ①：复核后 V* <= 0 或低分拦死
                        post_rej = check_hard_garbage(
                            symbol=sym_u,
                            buy_exchange=fe.buy_exchange,
                            sell_exchange=fe.sell_exchange,
                            valuation=val_post,
                            score=post_score,
                            is_incumbent=(existing_wave is not None and existing_wave.primary_route_key == fe.route_key),
                            regime=regime,
                            red_flags=flags,
                            depth_verified=True,
                            depth_usdt=ladder.max_positive_edge_usdt,
                            volume_min_usdt=fe.volume_min_usdt,
                            buy_market=b_mkt,
                            sell_market=s_mkt,
                            new_listing_no_baseline=stats_before.new_listing_no_baseline,
                            blacklisted_exchanges=effective_excluded,
                            blacklisted_symbols=blacklisted_symbols,
                            is_new_candidate=(existing_wave is None),
                            now=current,
                        )
                        if post_rej is not None:
                            hard_rejected_by_route.setdefault(fe.route_key, post_rej)
                            if self.feedback_store is not None:
                                self.feedback_store.record_reject_reason(post_rej)
                            continue
                        updated_fe = FrontierRouteEntry(
                            **{
                                **fe.__dict__,
                                "valuation": val_post,
                                "score": post_score,
                                "defects": defects_post,
                                "confidence": conf_post,
                                "depth_verified": True,
                                "depth_age_s": 0.0,
                                "depth_usdt": ladder.max_positive_edge_usdt,
                                "raw_candidate": ladder,
                            }
                        )
                verified_entries.append(updated_fe)

            if not verified_entries:
                continue

            # 影子保留完整前沿；P0 展示层最多展示 2 条（主推 + 1 条备选）
            full_shadow_post, display_pair = prune_epsilon_frontier(
                verified_entries,
                max_k=2,
                prev_frontier_keys=prev_frontier,
                dom_streaks=dom_streaks,
            )
            challenger_primary = display_pair[0]
            frontier_keys_set = {e.route_key for e in full_shadow_post}

            # 推进论点存续状态机
            incumbent_entry = (
                next((e for e in full_shadow_post if e.route_key == existing_wave.primary_route_key), None)
                if existing_wave is not None
                else None
            )
            # 判定主推（带粘性防乒乓）
            active_primary = challenger_primary
            if existing_wave is not None and incumbent_entry is not None and incumbent_entry.route_key != challenger_primary.route_key:
                # 暂由 advance_wave 决定是否切换，先按原主推算当前 tier
                pass

            def _entry_is_dividend_guarded(entry_obj: FrontierRouteEntry | None) -> bool:
                if entry_obj is None:
                    return False
                row_t = entry_map.get(entry_obj.route_key)
                row_flags = row_t[4] if row_t is not None else ()
                return any(
                    isinstance(f, dict) and f.get("code") in {DIVIDEND_FLAG_CODE, DIVIDEND_PREPRICE_FLAG_CODE}
                    for f in row_flags
                )

            proposed_tier = classify_queue_tier(
                challenger_primary,
                prev_tier=(existing_wave.tier if existing_wave is not None else None),
                is_cool=(existing_wave is not None and existing_wave.state == "COOL"),
            )
            challenger_div_guarded = _entry_is_dividend_guarded(challenger_primary)
            incumbent_div_guarded = _entry_is_dividend_guarded(incumbent_entry)
            is_dividend_guarded = challenger_div_guarded or incumbent_div_guarded
            if is_dividend_guarded:
                # 派息窗口 / 疑似派息抢跑：立即压入「观察」层（O），移出待判、零强推通知
                proposed_tier = "O"
                if incumbent_div_guarded and not challenger_div_guarded and incumbent_entry is not None:
                    active_primary = incumbent_entry
            if existing_wave is None:
                if proposed_tier == "DROPPED":
                    continue
                next_settle_ms = (
                    now_ms + int(active_primary.valuation.next_settle_hours * 3_600_000)
                    if active_primary.valuation.next_settle_hours is not None
                    else None
                )
                wave, tr = self.thesis_fsm.open_or_revive_wave(
                    symbol=sym_u,
                    tier=proposed_tier,
                    family=active_primary.valuation.family,
                    h_star=active_primary.valuation.h_star,
                    v_star=active_primary.valuation.v_star,
                    primary_route_key=active_primary.route_key,
                    initial_anchor_pct=active_primary.valuation.anchor_pct,
                    open_spread_pct=active_primary.valuation.open_exec_pct,
                    frontier_keys=frontier_keys_set,
                    next_settle_ms=next_settle_ms,
                    expected_settle_cf_pct=max(0.0, active_primary.valuation.carry_by_horizon.get("8h", 0.0)),
                    now_ms=now_ms,
                )
            else:
                b_row = entry_map.get(active_primary.route_key)
                b_m_cur = b_row[6] if b_row else None
                s_m_cur = b_row[7] if b_row else None
                b_age = (current - _market_observed_at(b_m_cur)).total_seconds() if b_m_cur is not None else None
                s_age = (current - _market_observed_at(s_m_cur)).total_seconds() if s_m_cur is not None else None
                gap_hit = self.thesis_fsm.detect_gap_condition(
                    existing_wave,
                    buy_age_s=b_age,
                    sell_age_s=s_age,
                    slot_seconds=slot_seconds,
                    live_open_spread_pct=active_primary.valuation.open_exec_pct,
                    bad_tick=False,
                )
                both_fresh = (
                    (b_age is None or b_age <= max(15.0, 2.0 * slot_seconds))
                    and (s_age is None or s_age <= max(15.0, 2.0 * slot_seconds))
                )
                next_settle_ms = (
                    now_ms + int(active_primary.valuation.next_settle_hours * 3_600_000)
                    if active_primary.valuation.next_settle_hours is not None
                    else None
                )
                if is_dividend_guarded and existing_wave.tier in {"S", "J"}:
                    # 绕过普通 WEAK 驻留滞回：一旦主推或备选主推命中派息防雷，当拍立刻降到 O 并同步 primary_route_key 与 frontier_keys
                    prev_w_tier = existing_wave.tier
                    prev_w_state = existing_wave.state
                    existing_wave.tier = "O"
                    existing_wave.state = "COOL"
                    existing_wave.cool_since_ms = now_ms
                    existing_wave.weak_since_ms = None
                    existing_wave.exit_streak = 0
                    existing_wave.last_seen_ms = now_ms
                    existing_wave.primary_route_key = active_primary.route_key
                    existing_wave.frontier_keys = set(frontier_keys_set)
                    existing_wave.v_star = active_primary.valuation.v_star
                    tr = ThesisTransition(
                        group_key=existing_wave.group_key,
                        wave_id=existing_wave.wave_id,
                        prev_state=prev_w_state,
                        new_state="COOL",
                        prev_tier=prev_w_tier,
                        new_tier="O",
                        events=("TIER_CHANGE",),
                        should_increment_ver=False,
                        reason="命中派息窗口/疑似派息抢跑，立即压入观察层",
                    )
                    wave = existing_wave
                else:
                    tr = self.thesis_fsm.advance_wave(
                        existing_wave,
                        proposed_tier=proposed_tier,
                        v_star=challenger_primary.valuation.v_star,
                        v_by_horizon=challenger_primary.valuation.v_by_horizon,
                        candidate_h_star=challenger_primary.valuation.h_star,
                        family=challenger_primary.valuation.family,
                        open_spread_pct=challenger_primary.valuation.open_exec_pct,
                        new_primary_route_key=challenger_primary.route_key,
                        challenger_depth_verified=challenger_primary.depth_verified,
                        incumbent_still_valid=(incumbent_entry is not None),
                        incumbent_v_star=(incumbent_entry.valuation.v_star if incumbent_entry is not None else None),
                        frontier_keys=frontier_keys_set,
                        hard_rejected_reason=None,
                        gap_detected=gap_hit,
                        both_legs_fresh=both_fresh,
                        slot_seconds=slot_seconds,
                        next_settle_ms=next_settle_ms,
                        expected_settle_cf_pct=max(0.0, challenger_primary.valuation.carry_by_horizon.get("8h", 0.0)),
                        now_ms=now_ms,
                    )
                    wave = existing_wave
                    # 若粘性保留了旧主推，则展示主推仍用 incumbent_entry
                    if (not tr.primary_switched) and incumbent_entry is not None:
                        active_primary = incumbent_entry

            if tr.new_state == "CLOSED":
                self.evict_recent_watch(wave.signal_id)
                push_dec = self.push_policy.decide(
                    event_kind="CLOSE",
                    group_key=wave.group_key,
                    symbol=sym_u,
                    tier="DROPPED",
                    v_star=wave.v_star,
                    card_id=wave.signal_id,
                    watched_symbols=watched_symbols,
                    now_ms=now_ms,
                )
                if self.repo is not None:
                    await self.repo.close_unified_wave_signal(
                        wave.group_key,
                        status="INVALIDATED",
                        reason=tr.reason or "论点自然收口",
                        push_action=push_dec.action,
                        now_ms=now_ms,
                    )
                if self.feedback_store is not None:
                    await self.feedback_store.write_snapshot_sync(
                        event="CLOSE",
                        group_key=wave.group_key,
                        wave_id=wave.wave_id,
                        signal_id=wave.signal_id,
                        symbol=sym_u,
                        tier="DROPPED",
                        family=wave.family,
                        h_star=wave.h_star,
                        v_star=wave.v_star,
                        score=active_primary.score,
                        primary_route_key=wave.primary_route_key,
                        features={"close_reason": tr.reason, "frontier": [e.to_frontier_dict() for e in full_shadow_post]},
                        ts_ms=now_ms,
                    )
                continue

            age_s = max(0.0, (now_ms - wave.entered_at_ms) / 1000.0)
            rank_key = compute_group_rank_key(active_primary, age_seconds=age_s)
            alt_entries = [e for e in display_pair if e.route_key != active_primary.route_key][:1]
            sym_group_evals.append(
                (
                    wave.group_key,
                    wave.tier,
                    rank_key,
                    {
                        "wave": wave,
                        "transition": tr,
                        "primary": active_primary,
                        "alts": alt_entries,
                        "full_shadow": full_shadow_post,
                        "entry_map": entry_map,
                    },
                )
            )

        # 处理本拍未产出存活路线的已有活跃波次：
        # 仅当整币级黑名单/静音或 incumbent primary_route_key 本身命中硬拒才 1 拍 CLOSED；同币其他次路线被拒绝不误杀在途主波次！
        survived_syms = {b["wave"].symbol for _, _, _, b in sym_group_evals}
        for sym_u, existing_w in list(self.thesis_fsm._groups.items()):
            if sym_u in survived_syms or sym_u not in seen_symbols_this_tick:
                continue
            inc_rk = existing_w.primary_route_key
            is_bad = inc_rk in bad_tick_by_route
            hard_reason = (
                None
                if is_bad
                else (symbol_wide_hard_reject.get(sym_u) or hard_rejected_by_route.get(inc_rk))
            )
            tr_drop = self.thesis_fsm.advance_wave(
                existing_w,
                proposed_tier="DROPPED",
                v_star=existing_w.v_star,
                v_by_horizon={existing_w.h_star: existing_w.v_star},
                candidate_h_star=existing_w.h_star,
                family=existing_w.family,
                open_spread_pct=None,
                new_primary_route_key=inc_rk,
                challenger_depth_verified=False,
                incumbent_still_valid=False,
                incumbent_v_star=None,
                frontier_keys=set(existing_w.frontier_keys),
                hard_rejected_reason=hard_reason,
                gap_detected=is_bad,
                both_legs_fresh=not is_bad,
                slot_seconds=slot_seconds,
                now_ms=now_ms,
            )
            if tr_drop.new_state == "CLOSED":
                self.evict_recent_watch(existing_w.signal_id)
                push_dec_d = self.push_policy.decide(
                    event_kind="CLOSE",
                    group_key=existing_w.group_key,
                    symbol=sym_u,
                    tier="DROPPED",
                    v_star=existing_w.v_star,
                    card_id=existing_w.signal_id,
                    watched_symbols=watched_symbols,
                    now_ms=now_ms,
                )
                try:
                    if self.repo is not None:
                        await self.repo.close_unified_wave_signal(
                            existing_w.group_key,
                            status="INVALIDATED",
                            reason=tr_drop.reason or "硬垃圾/失格收口",
                            push_action=push_dec_d.action,
                            now_ms=now_ms,
                        )
                except Exception:  # noqa: BLE001 - 单组落库异常不打断整拍其余标的
                    logger.warning("unified_queue close_unified_wave_signal failed sym=%s", sym_u, exc_info=True)
                if self.feedback_store is not None:
                    try:
                        await self.feedback_store.write_snapshot_sync(
                            event="CLOSE",
                            group_key=existing_w.group_key,
                            wave_id=existing_w.wave_id,
                            signal_id=existing_w.signal_id,
                            symbol=sym_u,
                            tier="DROPPED",
                            family=existing_w.family,
                            h_star=existing_w.h_star,
                            v_star=existing_w.v_star,
                            score=0.0,
                            primary_route_key=inc_rk,
                            features={"close_reason": tr_drop.reason},
                            ts_ms=now_ms,
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning("unified_queue close snapshot failed sym=%s", sym_u, exc_info=True)

        # 第三阶段：S + J 共享固定 15 席容量（S 永不溢出，尾部 J 溢出到纯内存 O 层）
        s_bundles, j_bundles, o_bundles = apply_sj_capacity_cap(sym_group_evals, sj_cap=SJ_SHARED_CAPACITY)
        out: dict[str, list[SemiAutoSignalCandidate]] = {"S": [], "J": [], "O": []}

        def _build_unified_candidate(bundle: dict[str, Any], effective_tier: str) -> SemiAutoSignalCandidate:
            wave: WaveThesisState = bundle["wave"]
            primary: FrontierRouteEntry = bundle["primary"]
            alts: list[FrontierRouteEntry] = bundle["alts"]
            full_shadow: list[FrontierRouteEntry] = bundle["full_shadow"]
            row_tuple = bundle["entry_map"][primary.route_key]
            _e, opp, stats_before, anchor, flags, regime, _bm, _sm = row_tuple
            ladder = primary.raw_candidate if isinstance(primary.raw_candidate, NotionalLadderResult) else None
            base_cand = self._build_spread_candidate(
                opp,
                tier=("ACTIONABLE" if effective_tier in {"S", "J"} else "WATCH"),
                stats=stats_before,
                anchor=anchor,
                ladder=ladder,
                red_flags=flags,
                score=primary.score,
                breakout_duration_s=max(0.0, (now_ms - wave.entered_at_ms) / 1000.0),
                is_fresh_impulse=(anchor.outlier_leg in {"buy", "sell"}),
                now_ms=now_ms,
                regime=regime,
            )
            # 替换 180s 机械过期：以论点存续状态机驱动，TTL 水位按家族给远期有效窗
            horizon_ttl_ms = 3_600_000 if wave.family in {"CARRY", "HYBRID"} else 900_000
            alt_dicts = []
            for a in alts[:1]:
                alt_dicts.append(
                    {
                        "signal_key": a.route_key,
                        "symbol": a.symbol,
                        "pair_type": a.pair_type,
                        "strategy_type": a.strategy_type,
                        "trigger_mode": a.trigger_mode,
                        "buy_exchange": a.buy_exchange,
                        "buy_market_type": a.buy_market_type,
                        "buy_raw_symbol": a.buy_raw_symbol,
                        "buy_hl_dex": a.buy_hl_dex,
                        "sell_exchange": a.sell_exchange,
                        "sell_market_type": a.sell_market_type,
                        "sell_raw_symbol": a.sell_raw_symbol,
                        "sell_hl_dex": a.sell_hl_dex,
                        "executable_open_pct": round(a.valuation.open_exec_pct, 4),
                        "net_edge_pct": round(a.valuation.v_star, 4),
                        "expected_4h_net_funding_pct": round(a.valuation.carry_by_horizon.get("4h", 0.0), 4),
                        "v_star": round(a.valuation.v_star, 4),
                        "score": round(a.score, 2),
                        "pareto_uncertain": True,
                        "style_tag": a.style_tag or "风格备选",
                        "cap_summary": "",
                    }
                )
            merged_metrics = {
                **base_cand.metrics,
                "queue_tier": effective_tier,
                "group_key": wave.group_key,
                "wave_id": wave.wave_id,
                "family": wave.family,
                "h_star": wave.h_star,
                "v_star": round(primary.valuation.v_star, 4),
                "carry_8h_pct": round(primary.valuation.carry_8h_pct, 4),
                "confidence": round(primary.confidence, 4),
                "defects": [d.to_dict() for d in primary.defects],
                "frontier_count": len(full_shadow),
                "params_hash": PARAMS_HASH,
                "watched": primary.symbol in watched_symbols,
            }
            if alt_dicts:
                merged_metrics["alt_routes"] = alt_dicts
                merged_metrics["has_pareto_companion"] = True
                merged_metrics["pareto_style_tag"] = primary.style_tag or "主推"
            return SemiAutoSignalCandidate(
                signal_id=wave.signal_id,
                signal_key=primary.route_key,
                strategy_type=primary.strategy_type,
                tier=("ACTIONABLE" if effective_tier in {"S", "J"} else "WATCH"),
                symbol=primary.symbol,
                pair_type=primary.pair_type,
                route=base_cand.route,
                metrics=merged_metrics,
                red_flags=base_cand.red_flags,
                score=primary.score,
                expires_at_ms=now_ms + horizon_ttl_ms,
                created_at_ms=wave.entered_at_ms,
            )

        _tier_rank = {"DROPPED": 0, "NEW": 0, "CLOSED": 0, "O": 1, "J": 2, "S": 3}
        for eff_tier, bundles in (("S", s_bundles), ("J", j_bundles)):
            for b in bundles:
                wave = b["wave"]
                tr = b["transition"]
                primary = b["primary"]
                full_shadow = b["full_shadow"]
                cand = _build_unified_candidate(b, eff_tier)
                out[eff_tier].append(cand)

                # 独立推送策略器决策：
                # - 首次进 S/J（含 O 层爬坡升至 S/J）走 NEW_STRONG，彻底避免 O→S 被误判为 DOWNGRADE 导致静默不推
                # - 其余 TIER_CHANGE 严格按层级序判定 UPGRADE / DOWNGRADE
                # - 先 commit=False 预演，待 repo 落库成功后再 commit_decision 扣配额和冷却
                first_enter_sj = (tr.prev_tier in {"NEW", "CLOSED", "O"}) and (eff_tier in {"S", "J"})
                ev_kind: str | None = None
                if tr.primary_switched:
                    ev_kind = "ROUTE_SWITCH"
                elif "ENTER" in tr.events or first_enter_sj:
                    ev_kind = "NEW_STRONG"
                elif "TIER_CHANGE" in tr.events:
                    ev_kind = (
                        "UPGRADE"
                        if _tier_rank.get(eff_tier, 0) > _tier_rank.get(tr.prev_tier, 0)
                        else "DOWNGRADE"
                    )
                elif "MATERIAL" in tr.events:
                    ev_kind = "MATERIAL_IMPROVE"

                if ev_kind is None:
                    push_dec = PushDecision(action="SILENT", reason="无推送事件，静默刷新", group_key=wave.group_key, card_id=wave.signal_id)
                else:
                    push_dec = self.push_policy.decide(
                        event_kind=ev_kind,
                        group_key=wave.group_key,
                        symbol=primary.symbol,
                        tier=eff_tier,
                        v_star=primary.valuation.v_star,
                        card_id=wave.signal_id,
                        watched_symbols=watched_symbols,
                        revived=tr.revived,
                        commit=False,
                        now_ms=now_ms,
                    )

                db_ok = True
                if self.repo is not None:
                    try:
                        await self.repo.upsert_unified_wave_signal(
                            cand,
                            group_key=wave.group_key,
                            wave_id=wave.wave_id,
                            queue_tier=eff_tier,
                            family=wave.family,
                            h_star=wave.h_star,
                            v_star=primary.valuation.v_star,
                            defects=[d.to_dict() for d in primary.defects],
                            frontier_shadow=[e.to_frontier_dict() for e in full_shadow],
                            primary_since_ts=wave.primary_since_ms,
                            push_action=push_dec.action,
                            should_increment_ver=tr.should_increment_ver,
                            now_ms=now_ms,
                        )
                    except Exception:  # noqa: BLE001 - 单组落库异常绝不拖垮整拍其余币种，且不消费推送冷却配额
                        db_ok = False
                        logger.warning("unified_queue upsert_unified_wave_signal failed sym=%s", primary.symbol, exc_info=True)
                if db_ok:
                    # 仅在 SQLite 落库成功后摘除旧 O 层缓存，避免落库前双池同瞬消失或落库失败导致深链 404
                    self.evict_recent_watch(wave.signal_id)
                if db_ok and ev_kind is not None:
                    self.push_policy.commit_decision(
                        push_dec,
                        v_star=primary.valuation.v_star,
                        now_ms=now_ms,
                    )

                # 不可变快照与 MFE/MAE 后验注册：O→S/J 首次晋升同样补发 ENTER 快照并注册 outcome_tracker
                events_to_log: list[str] = list(tr.events)
                if first_enter_sj and "ENTER" not in events_to_log:
                    events_to_log.insert(0, "ENTER")

                if self.feedback_store is not None and events_to_log:
                    snap_features = {
                        "open_exec_pct": primary.valuation.open_exec_pct,
                        "anchor_pct": primary.valuation.anchor_pct,
                        "cost_pct": primary.valuation.cost_pct,
                        "carry_8h_pct": primary.valuation.carry_8h_pct,
                        "v_by_horizon": primary.valuation.v_by_horizon,
                        "defects": [d.to_dict() for d in primary.defects],
                        "route": cand.route,
                        "frontier": [e.to_frontier_dict() for e in full_shadow],
                        "push_action": push_dec.action,
                    }
                    try:
                        for ev_name in events_to_log:
                            if ev_name in {"ENTER", "TIER_CHANGE", "PRIMARY_SWITCH"}:
                                await self.feedback_store.write_snapshot_sync(
                                    event=ev_name,
                                    group_key=wave.group_key,
                                    wave_id=wave.wave_id,
                                    signal_id=wave.signal_id,
                                    symbol=primary.symbol,
                                    tier=eff_tier,
                                    family=wave.family,
                                    h_star=wave.h_star,
                                    v_star=primary.valuation.v_star,
                                    score=primary.score,
                                    primary_route_key=primary.route_key,
                                    features=snap_features,
                                    register_outcome=(ev_name == "ENTER"),
                                    ts_ms=now_ms,
                                )
                            elif ev_name == "SETTLE":
                                await self.feedback_store.write_snapshot_sync(
                                    event="SETTLE",
                                    group_key=wave.group_key,
                                    wave_id=wave.wave_id,
                                    signal_id=wave.signal_id,
                                    symbol=primary.symbol,
                                    tier=eff_tier,
                                    family=wave.family,
                                    h_star=wave.h_star,
                                    v_star=primary.valuation.v_star,
                                    score=primary.score,
                                    primary_route_key=primary.route_key,
                                    features=snap_features,
                                    register_outcome=True,
                                    ts_ms=now_ms,
                                )
                            elif ev_name == "MATERIAL":
                                self.feedback_store.enqueue_buffered_snapshot(
                                    event="MATERIAL",
                                    group_key=wave.group_key,
                                    wave_id=wave.wave_id,
                                    signal_id=wave.signal_id,
                                    symbol=primary.symbol,
                                    tier=eff_tier,
                                    family=wave.family,
                                    h_star=wave.h_star,
                                    v_star=primary.valuation.v_star,
                                    score=primary.score,
                                    primary_route_key=primary.route_key,
                                    features=snap_features,
                                    ts_ms=now_ms,
                                )
                    except Exception:  # noqa: BLE001 - 单组快照异常绝不阻断其余标的
                        logger.warning("unified_queue feedback snapshot failed sym=%s", primary.symbol, exc_info=True)

        # O 层纯内存（含 15 席溢出 J），先遍历全集处理 S/J 降层或溢出截断的 DB 关库，再按 O_MEMORY_CAPACITY 截断展示
        for idx, b in enumerate(o_bundles):
            wave = b["wave"]
            tr = b.get("transition")
            primary = b["primary"]
            prev_tier = tr.prev_tier if tr is not None else None
            was_persisted_sj = wave.tier in {"S", "J"} or prev_tier in {"S", "J"}
            # 若原波次曾落盘在 S/J 层且因正常降层（advance_wave 已先把 wave.tier 改为 O）或溢出/截断退入 O，静默灰显原库记录
            if was_persisted_sj:
                wave.tier = "O"
                self.evict_recent_watch(wave.signal_id)
                if self.repo is not None:
                    push_dec = self.push_policy.decide(
                        event_kind="DOWNGRADE",
                        group_key=wave.group_key,
                        symbol=primary.symbol,
                        tier="O",
                        v_star=primary.valuation.v_star,
                        card_id=wave.signal_id,
                        watched_symbols=watched_symbols,
                        now_ms=now_ms,
                    )
                    try:
                        await self.repo.close_unified_wave_signal(
                            wave.group_key,
                            status="INVALIDATED",
                            reason="降层/溢出至 O 观察层",
                            push_action=push_dec.action,
                            now_ms=now_ms,
                        )
                    except Exception:  # noqa: BLE001 - 单组落库异常不阻断其余标的截断与观察队列更新
                        logger.warning("unified_queue downgrade close failed sym=%s", primary.symbol, exc_info=True)
            if idx >= O_MEMORY_CAPACITY:
                continue
            cand = _build_unified_candidate(b, "O")
            out["O"].append(cand)
            o_candidates_mem.append(cand)
            if self.feedback_store is not None and O_ENTER_V_STAR_PCT <= primary.valuation.v_star < J_ENTER_V_STAR_PCT:
                self.feedback_store.enqueue_buffered_snapshot(
                    event="NEG_SAMPLE",
                    group_key=wave.group_key,
                    wave_id=wave.wave_id,
                    signal_id=None,
                    symbol=primary.symbol,
                    tier="O",
                    family=primary.valuation.family,
                    h_star=primary.valuation.h_star,
                    v_star=primary.valuation.v_star,
                    score=primary.score,
                    primary_route_key=primary.route_key,
                    features={
                        "open_exec_pct": primary.valuation.open_exec_pct,
                        "cost_pct": primary.valuation.cost_pct,
                        "defects": [d.to_dict() for d in primary.defects],
                        "route": cand.route,
                    },
                    neg_bucket="boundary",
                    ts_ms=now_ms,
                )

        self._o_tier_queue = o_candidates_mem[:O_MEMORY_CAPACITY]
        self._record_recent_watch(self._o_tier_queue)
        if markets:
            self._unified_queue_scan_count += 1
        if self.feedback_store is not None:
            await self.feedback_store.flush_buffer_if_due()
        return out

    async def reconcile_unified_waves(
        self,
        opportunities: list[Opportunity],
        *,
        markets: list[MarketSnapshot] | None = None,
        risk_settings: RiskSettings | None = None,
        fee_settings: FeeSettings | None = None,
        trading_schedule: Any = None,
        now: datetime | None = None,
        slot_seconds: float = 5.0,
        orphan_grace_seconds: float = 30.0,
        budget: Any = None,
    ) -> int:
        """巡检统一波次的缺失瞬断（GAP 冻结 vs 超时收口）与 SQLite 孤儿 S/J 对账，并驱动 MFE/MAE 后验追踪器。"""
        from app.runtime.cooperative import YieldBudget
        from app.runtime.perf_flags import perf_yield_ms

        eff_budget = budget if budget is not None else YieldBudget(budget_ms=perf_yield_ms())
        current = now or datetime.now(UTC)
        now_ms = int(current.timestamp() * 1000)
        _ = (fee_settings, trading_schedule)
        closed_cnt = 0

        if self.feedback_store is not None and markets is not None:
            await self.feedback_store.outcome_tracker.on_markets_tick(markets, now_ms=now_ms)
            await eff_budget.maybe_yield()

        present_syms = {opp.symbol.strip().upper() for opp in opportunities}
        watched_symbols = frozenset(
            s.strip().upper()
            for s in (getattr(risk_settings, "triage_watched_symbols", ()) if risk_settings is not None else ())
            if s and s.strip()
        )
        for sym_u, wave in list(self.thesis_fsm._groups.items()):
            if sym_u in present_syms:
                continue
            # 本拍行情瞬断缺失：按 GAP 状态机冻结保护，不直接误撤；仅超 T_gap 才收口
            tr = self.thesis_fsm.advance_wave(
                wave,
                proposed_tier="DROPPED",
                v_star=wave.v_star,
                v_by_horizon={wave.h_star: wave.v_star},
                candidate_h_star=wave.h_star,
                family=wave.family,
                open_spread_pct=None,
                new_primary_route_key=wave.primary_route_key,
                challenger_depth_verified=False,
                incumbent_still_valid=True,
                incumbent_v_star=wave.v_star,
                frontier_keys=set(wave.frontier_keys),
                hard_rejected_reason=None,
                gap_detected=True,
                both_legs_fresh=False,
                slot_seconds=slot_seconds,
                now_ms=now_ms,
            )
            if tr.new_state == "CLOSED":
                self.evict_recent_watch(wave.signal_id)
                closed_cnt += 1
                push_dec = self.push_policy.decide(
                    event_kind="CLOSE",
                    group_key=wave.group_key,
                    symbol=sym_u,
                    tier="DROPPED",
                    v_star=wave.v_star,
                    card_id=wave.signal_id,
                    watched_symbols=watched_symbols,
                    now_ms=now_ms,
                )
                if self.repo is not None:
                    await self.repo.close_unified_wave_signal(
                        wave.group_key,
                        status="INVALIDATED",
                        reason=tr.reason or "行情瞬断超时收口",
                        push_action=push_dec.action,
                        now_ms=now_ms,
                    )
                if self.feedback_store is not None:
                    await self.feedback_store.write_snapshot_sync(
                        event="CLOSE",
                        group_key=wave.group_key,
                        wave_id=wave.wave_id,
                        signal_id=wave.signal_id,
                        symbol=sym_u,
                        tier="DROPPED",
                        family=wave.family,
                        h_star=wave.h_star,
                        v_star=wave.v_star,
                        score=0.0,
                        primary_route_key=wave.primary_route_key,
                        features={"close_reason": tr.reason},
                        ts_ms=now_ms,
                    )

        # #T040: 首轮完整扫描完成且过启动宽限后，对账 SQLite 中带 group_key 的 ACTIVE 孤儿行（防容器重启死挂 3600s）
        if (
            self.repo is not None
            and self._unified_queue_scan_count >= 1
            and (time.monotonic() - self._started_at_monotonic) >= max(0.0, float(orphan_grace_seconds))
        ):
            try:
                active_rows = await self.repo.list_status_active(limit=500)
            except Exception:  # noqa: BLE001 - SQLite 瞬时读失败不阻断主巡检
                logger.warning("unified_queue orphan reconcile list_status_active failed", exc_info=True)
                active_rows = []
            live_by_group = {
                w.group_key: w
                for w in self.thesis_fsm._groups.values()
                if w.group_key
            }
            closed_orphan_groups: set[str] = set()
            for row in active_rows:
                gk = str(row.get("group_key") or "").strip()
                if not gk or gk in closed_orphan_groups:
                    continue
                wave = live_by_group.get(gk)
                if wave is not None and wave.state != "CLOSED" and wave.tier in {"S", "J"}:
                    continue
                closed_orphan_groups.add(gk)
                if wave is None or wave.state == "CLOSED":
                    self.evict_recent_watch(row.get("signal_id"))
                orphan_reason = (
                    "重启孤儿/失联波次自动撤旧"
                    if wave is None
                    else "波次已退出 S/J 活跃层对账撤旧"
                )
                try:
                    # 进程重启后内存 push_policy 已清空，传 SILENT_DISMISS 仅对 DB 仍为 active_pushed 的旧卡触发静默灰显
                    did_close = await self.repo.close_unified_wave_signal(
                        gk,
                        status="INVALIDATED",
                        reason=orphan_reason,
                        push_action="SILENT_DISMISS",
                        now_ms=now_ms,
                    )
                    if did_close:
                        closed_cnt += 1
                except Exception:  # noqa: BLE001 - 单行撤旧异常不阻断其余孤儿行清理
                    logger.warning("unified_queue orphan close failed group_key=%s", gk, exc_info=True)
        return closed_cnt

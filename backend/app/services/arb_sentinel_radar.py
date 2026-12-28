"""Arb Sentinel v2：全市场指数改表自动捕手（纯内存雷达 + 孤岛前兆自动热池 + 起爆/终结方向判别）。

硬边界（严格落实 L2 红队 4 P0 + 5 P1 + 3 P2 + 4 YAGNI）：
- 零额外 Hyperliquid /info 权重：HL 仅参与同行中位与对冲腿，不发 HTTP、不做无成分盲猜；
- 零持有 MarketSnapshot 引用：全市场单遍扫描仅存纯标量，仅对 <=5 个待查币按需 O(1) find_market；
- 零 DB 迁移 / 零回写 index_component_monitor：热池 30s 成分基线 100% 纯内存维护；
- 严格有界容器（5 个 slots 容器均登记于 cache_census.py:SERVICE_PATHS）。
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import logging
from math import isfinite
import re
import statistics
from typing import Any

from app.models.arb_sentinel import (
    CONSTITUENT_SOURCE_ALIASES,
    DEFAULT_RADAR_P0_MODE,
    RadarP0Mode,
    extract_multiplier_base,
    normalize_constituent_source_key,
    normalize_sentinel_symbol,
    strip_quote_suffix,
)
from app.models.index_component import IndexComponent
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import effective_leg_hl_dex, venues_match_any
from app.services.pair_validation import same_asset_eligible

logger = logging.getLogger(__name__)

# 与 v1 共用的交易所常量与展示名
RADAR_EXCHANGES: tuple[str, ...] = ("binance", "bybit", "okx", "gate", "bitget", "hyperliquid")
RADAR_CEX_EXCHANGES: tuple[str, ...] = ("binance", "bybit", "okx", "gate", "bitget")
_RADAR_EXCHANGE_SET = frozenset(RADAR_EXCHANGES)
_RADAR_CEX_SET = frozenset(RADAR_CEX_EXCHANGES)
_EXCHANGE_PRIORITY = {ex: idx for idx, ex in enumerate(RADAR_EXCHANGES)}

_EXCHANGE_DISPLAY: dict[str, str] = {
    "binance": "Binance",
    "bybit": "Bybit",
    "okx": "OKX",
    "gate": "Gate",
    "bitget": "Bitget",
    "hyperliquid": "HL",
}
_EXCHANGE_SHORT: dict[str, str] = {
    "binance": "BN",
    "bybit": "Bybit",
    "okx": "OKX",
    "gate": "Gate",
    "bitget": "Bitget",
    "hyperliquid": "HL",
}

_DERIV_SYMBOL_SUFFIX_RE = re.compile(
    r"[-_/](?:SWAP|PERP|PERPETUAL|FUTURE|FUTURES|UMCBL)$",
    re.IGNORECASE,
)

# === 雷达与热池核心阈值（D2 锁定） ===
RADAR_POLL_INTERVAL_SECONDS = 5.0
RADAR_SNAPSHOT_MAX_AGE_SECONDS = 20.0
RADAR_UPSTREAM_MAX_AGE_SECONDS = 45.0
RADAR_SPOT_MAX_SPREAD_PCT = 3.0
RADAR_SPOT_MIN_VOLUME_24H_USDT = 50_000.0

RADAR_STEP_JUMP_PCT = 2.5
RADAR_STEP_OKX_FAST_JUMP_PCT = 3.5
RADAR_STEP_CONFIRM_TICKS = 2
RADAR_STEP_OKX_CONFIRM_TICKS = 3
RADAR_OKX_3VENUE_PEER_TOL_PCT = 0.8
RADAR_BASE_MIN_AGE_SECONDS = 15.0
RADAR_BASE_MAX_AGE_SECONDS = 65.0
RADAR_BASE_MIN_SAMPLES = 2
RADAR_LIVE_VERIFY_MIN_RATIO = 0.6  # 2.5% * 0.6 = 1.5%
RADAR_IMPLICIT_P0_JUMP_PCT = 5.0
RADAR_SINGLE_SOURCE_ANOMALY_PCT = 80.0
RADAR_PEER_L1_ANOMALY_PCT = 50.0
RADAR_WEIGHT_DIFF_THRESHOLD_PCT = 5.0
RADAR_HOTLIST_DISLOCATION_P0_PCT = 2.0
RADAR_MAX_CROSS_VENUE_PRICE_RATIO = 3.0
RADAR_MAX_SPOT_PERP_PRICE_RATIO = 8.0
RADAR_MAX_SANE_DEV_PCT = 150.0
RADAR_TERM_P0_MIN_SPREAD_PCT = 0.8
RADAR_IGNITION_ACCEL_DELTA_MIN_PCT = 4.0
RADAR_IGNITION_ACCEL_POST_MIN_PCT = 6.0

RADAR_STORM_WINDOW_SECONDS = 15.0
RADAR_STORM_MIN_SYMBOLS = 4
RADAR_STORM_PAUSE_SECONDS = 60.0

RADAR_MAX_SINGLEFLIGHT_PER_TICK = 3
RADAR_SINGLEFLIGHT_TIMEOUT_SECONDS = 2.5
RADAR_VERIFY_REJECT_COOLDOWN_SECONDS = 120.0
RADAR_ALERT_COOLDOWN_SECONDS = 300.0
RADAR_COMP_ALERT_COOLDOWN_SECONDS = 45.0
RADAR_P1_COMP_COOLDOWN_SECONDS = 300.0
RADAR_P0_IGNITION_PROTECT_SECONDS = 1800.0
RADAR_REVERSAL_ANTI_BOUNCE_SECONDS = 30.0
RADAR_MANUAL_S1_MUTEX_SECONDS = 120.0

RADAR_MAX_TRACKED_SERIES = 4096
RADAR_TRACK_STALE_SECONDS = 120.0
RADAR_SAMPLES_MAXLEN = 16
RADAR_RECENT_ALERTS_MAXLEN = 20

MAX_AUTO_HOTLIST_SYMBOLS = 10
HOTLIST_ENTRY_SPOT_DEV_PCT = 10.0
HOTLIST_ENTRY_INDEX_GAP_PCT = 1.5
HOTLIST_ENTRY_PREM_PCT = 5.0
HOTLIST_ENTRY_STREAK_REQUIRED = 2
HOTLIST_EXIT_SPOT_DEV_PCT = 6.0
HOTLIST_EXIT_INDEX_GAP_PCT = 0.8
HOTLIST_EXIT_PREM_PCT = 3.0
HOTLIST_EXIT_HOLD_SECONDS = 600.0
HOTLIST_MIN_RESIDENCY_SECONDS = 300.0
HOTLIST_PREEMPT_SCORE_RATIO = 1.25
HOTLIST_PROMOTE_PROTECT_SECONDS = 1800.0
HOTLIST_COMP_POLL_INTERVAL_SECONDS = 30.0
HOTLIST_COMP_CONFIRM_POLLS = 2
HOTLIST_COMP_RECHECK_SECONDS = 10.0
HOTLIST_COMP_PENDING_TTL_SECONDS = 90.0
HOTLIST_MAX_POLLS_PER_TICK = 2
HOTLIST_ENTRY_STREAK_MAX_ENTRIES = 1024

# P0-4：起爆型三道硬门禁参数
IGNITION_PRE_MAX_DEV_PCT = 2.0
IGNITION_POST_MIN_DEV_PCT = 2.5
IGNITION_DELTA_MIN_PCT = 2.0
IGNITION_MIN_ABS_PREM_PCT = 1.0
IGNITION_MAX_TAKER_COST_CAP_PCT = 1.2
IGNITION_MAX_TAKER_COST_RATIO = 0.45
IGNITION_MAX_COUNTER_FR_PER_H_PCT = 0.25
CLEAN_PEER_MAX_INDEX_DEV_PCT = 2.0


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _ex_label(ex: str) -> str:
    return _EXCHANGE_DISPLAY.get(ex.lower(), ex)


def _ex_short(ex: str) -> str:
    return _EXCHANGE_SHORT.get(ex.lower(), ex)


def _fmt_px(v: float | None) -> str:
    if v is None or not isfinite(v):
        return "--"
    av = abs(v)
    if av >= 1000:
        return f"{v:.2f}"
    if av >= 1:
        return f"{v:.4f}"
    if av >= 0.01:
        return f"{v:.5f}"
    return f"{v:.6g}"


def _fmt_pct(v: float | None, digits: int = 2) -> str:
    if v is None or not isfinite(v):
        return "--"
    return f"{v:+.{digits}f}%"


def _is_derivative_component(item: IndexComponent) -> bool:
    sym = (item.symbol or "").strip()
    if sym and _DERIV_SYMBOL_SUFFIX_RE.search(sym):
        return True
    extra = item.extra if isinstance(item.extra, dict) else None
    if extra:
        for k in ("contractType", "contract_type", "marketType", "market_type", "type"):
            val = extra.get(k)
            if isinstance(val, str):
                low = val.strip().lower()
                if any(tok in low for tok in ("future", "perp", "swap")):
                    return True
    return False


def normalize_constituent_source(source: str, *, item: IndexComponent | None = None) -> str:
    """标准化指数成分来源名；结合来源名衍生品后缀与交易对/扩展字段归类为 <src>_future。"""
    norm = normalize_constituent_source_key(source)
    if not norm:
        return ""
    if item is not None and not norm.endswith("_future") and _is_derivative_component(item):
        norm = f"{norm}_future"
    return norm


def normalize_constituent_weights(components: list[IndexComponent]) -> dict[str, float]:
    """将单所指数成分权重归一化至 0~100 百分点并按标准化来源名累加。

    严格区分 weight == 0.0（显式剔除，保留 0.0）与 weight is None（未知，不伪造 0.0）。
    """
    items: list[tuple[str, float | None]] = []
    for item in components:
        src = normalize_constituent_source(item.source or "", item=item)
        if not src:
            continue
        w = item.weight
        if w is not None and (not isfinite(w) or w < 0):
            w = None
        items.append((src, w))
    if not items:
        return {}

    non_null_weights = [w for _, w in items if w is not None]
    out: dict[str, float] = {}
    if not non_null_weights:
        equal_w = 100.0 / len(items)
        for src, _ in items:
            out[src] = out.get(src, 0.0) + equal_w
    else:
        total_raw = sum(non_null_weights)
        scale = 100.0 if (0.0 < total_raw <= 1.5) else 1.0
        for src, w in items:
            if w is None:
                continue
            out[src] = out.get(src, 0.0) + (w * scale)
    return {k: round(v, 2) for k, v in out.items()}


def extract_constituent_pair_signature(components: list[IndexComponent]) -> frozenset[tuple[str, str]]:
    """P1-2：提取 (标准化来源, 大写成分交易对) 集合，用于感知同源 USDT->USDC 换对或衍生品自引。"""
    out: set[tuple[str, str]] = set()
    for item in components:
        src = normalize_constituent_source(item.source or "", item=item)
        sym = (item.symbol or "").strip().upper()
        if src and sym:
            out.add((src, sym))
    return frozenset(out)


def prepare_component_query_market(market: MarketSnapshot) -> MarketSnapshot:
    """P0-2：为经 Alias 改写 symbol 的快照构造非原地只读查询副本，严守不可变快照契约。"""
    orig_sym = (market.symbol_alias_original_symbol or "").strip()
    if orig_sym and orig_sym != market.symbol:
        return market.model_copy(update={"symbol": orig_sym})
    return market


def normalize_rest_index_price(
    raw_rest_index: float | None,
    *,
    raw_symbol: str,
    symbol: str,
    symbol_alias_original_symbol: str | None = None,
    symbol_alias_price_multiplier: float = 1.0,
    fx_rate: float = 1.0,
) -> float | None:
    """P0-2 / P1：将 5 所 REST 成分接口返回的原始 index_price 统一归算至 1x 单币 USDT 口径（兼容 <1 与 >1 倍率）。"""
    if raw_rest_index is None or not isfinite(raw_rest_index) or raw_rest_index <= 0:
        return None
    if not isfinite(fx_rate) or fx_rate <= 0:
        return None
    _, sym_prefix_factor = extract_multiplier_base(strip_quote_suffix(symbol or ""))
    alias_mult = float(symbol_alias_price_multiplier)
    is_legacy_equal_factor = (
        sym_prefix_factor > 1.0
        and isfinite(alias_mult)
        and abs(alias_mult - sym_prefix_factor) / sym_prefix_factor < 1e-6
    )
    if (
        isfinite(alias_mult)
        and alias_mult > 0
        and abs(alias_mult - 1.0) > 1e-12
        and not is_legacy_equal_factor
    ):
        # 已由 symbol_aliases.py / market_identity 预缩放（如 0.001 或 10.0）：REST 原价需乘回 alias_mult
        scaled = raw_rest_index * alias_mult
    else:
        orig_sym = (symbol_alias_original_symbol or raw_symbol or symbol or "").strip().upper()
        raw_base = strip_quote_suffix(orig_sym)
        _, raw_factor = extract_multiplier_base(raw_base)
        scaled = raw_rest_index / raw_factor if raw_factor > 0 else raw_rest_index
    out = scaled * fx_rate
    return out if (isfinite(out) and out > 0) else None


def _canonical_base_for_market(m: MarketSnapshot) -> tuple[str, float]:
    raw_base = (m.base or "").strip().upper()
    if not raw_base:
        raw_base = strip_quote_suffix(m.symbol or "")
    return extract_multiplier_base(raw_base)


def _price_divisor_for_market(m: MarketSnapshot, prefix_factor: float) -> float:
    alias_mult = m.symbol_alias_price_multiplier
    if not isfinite(alias_mult) or alias_mult <= 0:
        return prefix_factor
    if abs(alias_mult - 1.0) < 1e-12:
        return prefix_factor
    if prefix_factor > 1.0 and abs(alias_mult - prefix_factor) / prefix_factor < 1e-6:
        return prefix_factor
    return 1.0


def _venue_has_exchange_error(
    exchange_errors: dict[str, str],
    ex: str,
    market_type: MarketType,
    raw_symbol: str,
) -> bool:
    """P0-1：按 collector.py 真实错误键粒度精确匹配（ex / ex:future / ex:future:raw_symbol）。"""
    if not exchange_errors:
        return False
    mt = market_type.value
    return (
        ex in exchange_errors
        or f"{ex}:{mt}" in exchange_errors
        or f"{ex}:{mt}:{raw_symbol}" in exchange_errors
    )


def extract_active_triage_mutes(
    big_spread_mutes: list[Any],
    now_dt: datetime,
    *,
    excluded_symbols: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
) -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
    """P1-3 / YAGNI-3：统一提取生效中的整币静音（含全局 excluded_symbols）与单所单币静音 (sym, ex)。"""
    now_u = _as_utc(now_dt)
    muted_syms: set[str] = set()
    muted_sym_ex: set[tuple[str, str]] = set()
    for raw_excl in excluded_symbols or ():
        try:
            if raw_excl and str(raw_excl).strip() != "*":
                muted_syms.add(normalize_sentinel_symbol(str(raw_excl)))
        except (ValueError, TypeError):
            continue
    for item in big_spread_mutes or ():
        try:
            is_active_fn = getattr(item, "is_active", None)
            if callable(is_active_fn) and not is_active_fn(now_u):
                continue
            sym_raw = getattr(item, "symbol", "")
            if not sym_raw or sym_raw == "*":
                continue
            norm_sym = normalize_sentinel_symbol(str(sym_raw))
            buy_ex = str(getattr(item, "buy_exchange", "*") or "*").strip().lower()
            sell_ex = str(getattr(item, "sell_exchange", "*") or "*").strip().lower()
            if buy_ex == "*" and sell_ex == "*":
                muted_syms.add(norm_sym)
            elif (buy_ex == "*") != (sell_ex == "*"):
                single_ex = sell_ex if buy_ex == "*" else buy_ex
                if single_ex:
                    muted_sym_ex.add((norm_sym, single_ex))
        except (ValueError, TypeError):
            continue
    return frozenset(muted_syms), frozenset(muted_sym_ex)


def extract_active_triage_symbol_mutes(
    big_spread_mutes: list[Any],
    now_dt: datetime,
) -> frozenset[str]:
    """向后兼容封装：仅返回生效中的整币静音规范名集合。"""
    muted_syms, _ = extract_active_triage_mutes(big_spread_mutes, now_dt)
    return muted_syms


@dataclass(slots=True)
class RadarPerpQuote:
    """纯标量永续视图（零持有 MarketSnapshot）。"""

    exchange: str
    raw_symbol: str
    symbol: str
    orig_quote: str
    bid: float
    ask: float
    mark: float | None = None
    index: float | None = None
    prem_pct: float | None = None
    fr_pct: float | None = None
    interval_h: float | None = None
    fx_rate: float = 1.0
    alias_original_symbol: str | None = None
    alias_price_multiplier: float = 1.0

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def fr_per_hour_pct(self) -> float | None:
        if self.fr_pct is not None and self.interval_h and self.interval_h > 0:
            return self.fr_pct / self.interval_h
        return None


@dataclass(slots=True)
class RadarSymbolSnapshot:
    symbol: str
    ts: float
    perps: dict[str, RadarPerpQuote] = field(default_factory=dict)
    spots: dict[str, float] = field(default_factory=dict)  # exchange -> valid USDT spot mid

    def perp_median_price(self) -> float | None:
        prices = [q.mid for q in self.perps.values() if isfinite(q.mid) and q.mid > 0]
        return statistics.median(prices) if prices else None


@dataclass(slots=True)
class RadarVenueTrack:
    """YAGNI-2：按 (symbol, exchange) 收敛单槽位跟踪结构（解耦隐式阶跃、P0/P1 显式改表冷却与起爆止损保护）。"""

    samples: deque[tuple[float, float, float, float]] = field(
        default_factory=lambda: deque(maxlen=RADAR_SAMPLES_MAXLEN)
    )  # (ts, idx_dev_pct, perp_dev_pct, index_price)
    step_streak: int = 0
    verify_cooldown_until: float = 0.0
    alert_cooldown_until: float = 0.0
    comp_alert_cooldown_until: float = 0.0
    p1_comp_cooldown_until: float = 0.0
    last_p0_ignition_mono: float = 0.0
    last_p0_ignition_sign: int = 0
    last_alert_mono: float = 0.0
    last_alert_delta_sign: int = 0
    last_seen_mono: float = 0.0


@dataclass(slots=True)
class ExchangeStormState:
    """P2-3 / YAGNI-2：单交易所 15s 风暴熔断状态。"""

    recent_hits: deque[tuple[float, str]] = field(default_factory=lambda: deque(maxlen=64))
    paused_until: float = 0.0


@dataclass(slots=True)
class AutoHotlistEntry:
    """第二层孤岛前兆自动热池条目（100% 纯内存，硬上限 10 币）。"""

    symbol: str
    entered_mono: float
    entered_at_iso: str
    reasons: list[str] = field(default_factory=list)
    score: float = 0.0
    perp_count: int = 0
    max_index_gap_pct: float = 0.0
    max_abs_prem_pct: float = 0.0
    max_spot_dev_pct: float = 0.0
    isolated_spot_exchanges: set[str] = field(default_factory=set)
    promoted_until_mono: float = 0.0
    clear_since_mono: float | None = None
    next_comp_poll_mono: float = 0.0
    comp_ref: dict[str, dict[str, float]] = field(default_factory=dict)
    # ex -> (debounce_sig, streak, first_seen_m, frozen_pre_idx_dev, frozen_pre_perp_dev)
    comp_pending_diff: dict[str, tuple[frozenset[str], int, float, float, float]] = field(default_factory=dict)
    pair_sig_ref: dict[str, frozenset[tuple[str, str]]] = field(default_factory=dict)
    latest_constituents: dict[str, dict[str, float]] = field(default_factory=dict)
    latest_constituents_mono: dict[str, float] = field(default_factory=dict)
    last_idx_dev_by_ex: dict[str, float] = field(default_factory=dict)
    last_perp_dev_by_ex: dict[str, float] = field(default_factory=dict)
    last_event_summary: dict[str, Any] | None = None


@dataclass(slots=True)
class StepJumpCandidate:
    symbol: str
    exchange: str
    base_idx_dev: float
    post_idx_dev: float
    delta_idx: float
    base_perp_dev: float
    post_perp_dev: float
    self_ret_pct: float
    streak: int


@dataclass(slots=True)
class FetchedComponentInfo:
    weights: dict[str, float]
    pair_sig: frozenset[tuple[str, str]]
    raw_index_price: float | None = None


@dataclass(slots=True)
class RadarDirectionVerdict:
    regime: str  # IGNITION_UP | IGNITION_UP_LATE | IGNITION_DOWN | IGNITION_DOWN_LATE | TERMINATION_HIGH | TERMINATION_LOW | STRUCTURAL_SHIFT
    badge: str
    route_kv: str
    action: str
    actionable: bool = False


@dataclass(slots=True)
class RadarAlertPlan:
    symbol: str
    exchange: str
    code: str
    title: str
    priority: str  # "critical" | "high"
    detail: str
    action: str
    kind: str  # "arb_sentinel" | "price_watch"
    level: str  # "urgent" | "normal"
    custom_kvs: tuple[tuple[str, str], ...]
    regime: str
    commit: Callable[[], None]


@dataclass(slots=True)
class RadarAlertRecord:
    symbol: str
    exchange: str
    regime: str
    code: str
    level: str
    title: str
    sent_at: str
    delivered: bool


def is_radar_eligible_crypto_market(m: MarketSnapshot) -> bool:
    """过滤非加密资产（TradFi/股票/商品/指数/估值合约）、反向合约及身份冲突行，防美股 CAT 与加密 1000CAT 撞名。"""
    if m.tradfi_underlying_type is not None:
        return False
    asset_kind = (m.asset_kind or "").strip().lower()
    if asset_kind not in {"", "crypto"}:
        return False
    contract_kind = (m.contract_kind or "").strip().lower()
    if contract_kind in {"inverse", "valuation"}:
        return False
    if m.identity_status == "conflict" or (m.identity_collision and not m.asset_id):
        return False
    return True


def is_price_ratio_sane(
    px: float | None,
    ref_px: float | None,
    *,
    max_ratio: float = RADAR_MAX_CROSS_VENUE_PRICE_RATIO,
) -> bool:
    """校验两价是否处于同一量级带 [1/max_ratio, max_ratio]，阻断跨资产或倍率错配。"""
    if px is None or ref_px is None or not (isfinite(px) and isfinite(ref_px)) or px <= 0 or ref_px <= 0:
        return False
    ratio = px / ref_px
    return (1.0 / max_ratio) <= ratio <= max_ratio


def is_spot_price_sane(
    spot_px: float,
    perp_med: float | None,
    *,
    max_ratio: float = RADAR_MAX_SPOT_PERP_PRICE_RATIO,
) -> bool:
    """现货异资产防线：放宽至 [1/8, 8] 保留真实孤岛现货拉盘/崩盘，同时拦住 >=10x 倍率与美股碰撞。"""
    if not isfinite(spot_px) or spot_px <= 0:
        return False
    if perp_med is None or not isfinite(perp_med) or perp_med <= 0:
        return True
    return is_price_ratio_sane(spot_px, perp_med, max_ratio=max_ratio)


def is_rest_index_sane(
    live_idx_norm: float | None,
    snap_ref: float | None,
    *,
    max_ratio: float = RADAR_MAX_CROSS_VENUE_PRICE_RATIO,
) -> bool:
    """校验 REST 归算指数相对同腿快照参考价是否合理，防接口倍率失真造出幽灵跳变。"""
    if live_idx_norm is None or not isfinite(live_idx_norm) or live_idx_norm <= 0:
        return False
    if snap_ref is None or not isfinite(snap_ref) or snap_ref <= 0:
        return True
    return is_price_ratio_sane(live_idx_norm, snap_ref, max_ratio=max_ratio)


def select_price_consistent_futures(
    fut_cands: list[tuple[MarketSnapshot, float, float]],
    sym: str,
    *,
    min_exchanges: int = 2,
    max_ratio: float = RADAR_MAX_CROSS_VENUE_PRICE_RATIO,
) -> tuple[MarketSnapshot | None, dict[str, tuple[MarketSnapshot, float, float]]]:
    """按 1x 归一化盘口中价双指针滑窗 [lo, lo * max_ratio] 选出最大一致价格簇。

    严格保证簇内任意两所价格比 <= max_ratio（消除单锚点 9x 跨度），并杜绝同所并存
    美股 CATUSDT ($380) 与加密 1000CATUSDT ($0.008) 时误挑美股作锚或进入比对。
    """
    sym_usdt = f"{sym}USDT"
    priced: list[tuple[float, MarketSnapshot, float, float]] = []
    for m, pf, fx_rate in fut_cands:
        price_div = _price_divisor_for_market(m, pf)
        if not isfinite(price_div) or price_div <= 0:
            continue
        # m.bid / m.ask 已在采集层折算为 USDT 口径，严禁重复乘 fx_rate
        mid_1x = ((m.bid + m.ask) / 2.0) / price_div
        if isfinite(mid_1x) and mid_1x > 0:
            priced.append((mid_1x, m, pf, fx_rate))
    if not priced:
        return None, {}

    priced.sort(key=lambda it: it[0])
    n = len(priced)
    best_score: tuple[int, int, float, int] | None = None
    best_ref: MarketSnapshot | None = None
    best_selected: dict[str, tuple[MarketSnapshot, float, float]] = {}

    right = 0
    for left in range(n):
        lo_px = priced[left][0]
        limit_px = lo_px * max_ratio
        while right < n and priced[right][0] <= limit_px:
            right += 1
        window = priced[left:right]
        if not window:
            continue
        win_ref = max(
            window,
            key=lambda it: (
                it[1].identity_status == "verified",
                (it[1].quote or "").strip().upper() == "USDT",
                (it[1].symbol or "").strip().upper() == sym_usdt,
                float(it[1].volume_24h_usdt or 0.0),
                -_EXCHANGE_PRIORITY.get((it[1].exchange or "").strip().lower(), 99),
            ),
        )[1]

        win_by_ex: dict[str, tuple[tuple[bool, bool, float], MarketSnapshot, float, float]] = {}
        for _, m, pf, fx_rate in window:
            if not same_asset_eligible(win_ref, m):
                continue
            ex = m.exchange.strip().lower()
            rank = (
                (m.quote or "").strip().upper() == "USDT",
                (m.symbol or "").strip().upper() == sym_usdt,
                float(m.volume_24h_usdt or 0.0),
            )
            prev = win_by_ex.get(ex)
            if prev is None or rank > prev[0]:
                win_by_ex[ex] = (rank, m, pf, fx_rate)

        ex_count = len(win_by_ex)
        if ex_count < min_exchanges:
            continue
        verified_count = sum(1 for _, m, _, _ in win_by_ex.values() if m.identity_status == "verified")
        total_vol = sum(float(m.volume_24h_usdt or 0.0) for _, m, _, _ in win_by_ex.values())
        best_ex_prio = min((_EXCHANGE_PRIORITY.get(ex, 99) for ex in win_by_ex), default=99)
        score = (ex_count, verified_count, total_vol, -best_ex_prio)
        if best_score is None or score > best_score:
            best_score = score
            best_ref = win_ref
            best_selected = {ex: (m, pf, fx_rate) for ex, (_, m, pf, fx_rate) in win_by_ex.items()}

    if best_ref is None or len(best_selected) < min_exchanges:
        return None, {}
    return best_ref, best_selected


def extract_radar_market_snapshots(
    all_markets: list[MarketSnapshot],
    *,
    now_dt: datetime,
    ignored_exchanges: frozenset[str] = frozenset(),
    muted_symbols: frozenset[str] = frozenset(),
    muted_symbol_exchanges: frozenset[tuple[str, str]] = frozenset(),
    exchange_errors: dict[str, str] | None = None,
) -> dict[str, RadarSymbolSnapshot]:
    """全市场单遍纯标量提取：严格应用 P0-1 断联/新鲜度/USDC FX/现货流动性/同资产与跨所价格量级一致性护栏，零返回 MarketSnapshot。"""
    now_u = _as_utc(now_dt)
    now_ts = now_u.timestamp()
    errors_map = exchange_errors or {}

    by_sym_futures: dict[str, list[tuple[MarketSnapshot, float, float]]] = {}
    by_sym_spots: dict[str, list[tuple[MarketSnapshot, float]]] = {}

    for m in all_markets:
        ex = (m.exchange or "").strip().lower()
        eff_dex = effective_leg_hl_dex(ex, m.dex, m.raw_symbol)
        if ex not in _RADAR_EXCHANGE_SET or venues_match_any(ignored_exchanges, ex, eff_dex):
            continue
        if not is_radar_eligible_crypto_market(m):
            continue
        if ex == "hyperliquid" and eff_dex != "main":
            continue
        if not (isfinite(m.bid) and isfinite(m.ask) and m.bid > 0 and m.ask > 0):
            continue
        if _venue_has_exchange_error(errors_map, ex, m.market_type, m.raw_symbol):
            continue

        snap_age = (now_u - _as_utc(m.timestamp)).total_seconds()
        if snap_age > RADAR_SNAPSHOT_MAX_AGE_SECONDS:
            continue
        if m.upstream_timestamp is not None:
            up_age = (now_u - _as_utc(m.upstream_timestamp)).total_seconds()
            if up_age > RADAR_UPSTREAM_MAX_AGE_SECONDS:
                continue
        if m.book_timestamp is not None:
            bk_age = (now_u - _as_utc(m.book_timestamp)).total_seconds()
            if bk_age > RADAR_UPSTREAM_MAX_AGE_SECONDS:
                continue

        canon_base, prefix_factor = _canonical_base_for_market(m)
        if (
            not canon_base
            or canon_base in muted_symbols
            or (canon_base, ex) in muted_symbol_exchanges
            or (eff_dex is not None and (canon_base, f"{ex}:{eff_dex}") in muted_symbol_exchanges)
        ):
            continue

        quote_up = (m.quote or "").strip().upper()
        orig_quote_up = (m.original_quote_currency or quote_up).strip().upper()
        if m.market_type == MarketType.SPOT:
            if ex not in _RADAR_CEX_SET or quote_up != "USDT" or orig_quote_up != "USDT":
                continue
            # P2-2：现货须明确具备 >=50k 24h 成交额且点差 <=3%，防无流动性坏盘占满热池
            if (
                m.volume_24h_usdt is None
                or not isfinite(m.volume_24h_usdt)
                or m.volume_24h_usdt < RADAR_SPOT_MIN_VOLUME_24H_USDT
            ):
                continue
            if (m.ask - m.bid) / m.bid * 100.0 > RADAR_SPOT_MAX_SPREAD_PCT:
                continue
            by_sym_spots.setdefault(canon_base, []).append((m, prefix_factor))
        elif m.market_type == MarketType.FUTURE:
            if quote_up not in {"USDT", "USDC"}:
                continue
            # 严苛 USDC FX 护栏：未校验转换源、汇率为异常值或转换已过期一律剔除
            if orig_quote_up == "USDC":
                if (
                    not bool(m.quote_conversion_source)
                    or not isfinite(m.quote_conversion_rate)
                    or not (0.5 < m.quote_conversion_rate < 1.5)
                ):
                    continue
                if m.quote_conversion_valid_until is not None and _as_utc(m.quote_conversion_valid_until) < now_u:
                    continue
                fx_rate = float(m.quote_conversion_rate)
            else:
                fx_rate = 1.0
            by_sym_futures.setdefault(canon_base, []).append((m, prefix_factor, fx_rate))

    snapshots: dict[str, RadarSymbolSnapshot] = {}
    for sym, fut_cands in by_sym_futures.items():
        if len(fut_cands) < 2:
            continue
        sym_usdt = f"{sym}USDT"
        ref_market, best_fut_by_ex = select_price_consistent_futures(
            fut_cands,
            sym,
            min_exchanges=2,
            max_ratio=RADAR_MAX_CROSS_VENUE_PRICE_RATIO,
        )
        if ref_market is None or len(best_fut_by_ex) < 2:
            continue

        perps: dict[str, RadarPerpQuote] = {}
        for ex, (m, pf, fx_rate) in best_fut_by_ex.items():
            price_div = _price_divisor_for_market(m, pf)
            bid = m.bid / price_div
            ask = m.ask / price_div
            mid_1x = (bid + ask) / 2.0
            raw_mark = (
                float(m.mark_price)
                if (m.mark_price is not None and isfinite(m.mark_price) and m.mark_price > 0)
                else None
            )
            raw_index = (
                float(m.index_price)
                if (m.index_price is not None and isfinite(m.index_price) and m.index_price > 0)
                else None
            )
            prem_pct: float | None = None
            if m.premium_index_pct is not None and isfinite(m.premium_index_pct):
                prem_pct = float(m.premium_index_pct)
            elif raw_mark is not None and raw_index is not None and raw_index > 0:
                prem_pct = (raw_mark - raw_index) / raw_index * 100.0

            mark = (raw_mark * fx_rate) / price_div if raw_mark is not None else None
            index = (raw_index * fx_rate) / price_div if raw_index is not None else None
            # 单腿 index/mid 量级校验：阻断交易所 ticker 返回 1000x 错位 index_price 污染雷达
            if index is not None and not is_price_ratio_sane(index, mid_1x, max_ratio=RADAR_MAX_CROSS_VENUE_PRICE_RATIO):
                index = None
                prem_pct = None
            fr_pct = (
                float(m.funding_rate_pct)
                if (m.funding_rate_pct is not None and isfinite(m.funding_rate_pct))
                else None
            )
            iv_h = (
                float(m.funding_interval_hours)
                if (m.funding_interval_hours is not None and m.funding_interval_hours > 0)
                else (1.0 if ex == "hyperliquid" else None)
            )
            orig_quote = (m.original_quote_currency or m.quote or "USDT").strip().upper()
            perps[ex] = RadarPerpQuote(
                exchange=ex,
                raw_symbol=m.raw_symbol,
                symbol=m.symbol,
                orig_quote=orig_quote,
                bid=bid,
                ask=ask,
                mark=mark,
                index=index,
                prem_pct=prem_pct,
                fr_pct=fr_pct,
                interval_h=iv_h,
                fx_rate=fx_rate,
                alias_original_symbol=m.symbol_alias_original_symbol,
                alias_price_multiplier=float(m.symbol_alias_price_multiplier),
            )

        perp_med = statistics.median([q.mid for q in perps.values() if isfinite(q.mid) and q.mid > 0])
        best_spot_by_ex: dict[str, tuple[tuple[bool, bool, float], MarketSnapshot, float]] = {}
        for m, pf in by_sym_spots.get(sym, ()):
            if not same_asset_eligible(ref_market, m):
                continue
            spot_div = _price_divisor_for_market(m, pf)
            if not isfinite(spot_div) or spot_div <= 0:
                continue
            spot_px = ((m.bid + m.ask) / 2.0) / spot_div
            if not is_spot_price_sane(spot_px, perp_med, max_ratio=RADAR_MAX_SPOT_PERP_PRICE_RATIO):
                continue
            ex = m.exchange.strip().lower()
            rank = (
                (m.quote or "").strip().upper() == "USDT",
                (m.symbol or "").strip().upper() == sym_usdt,
                float(m.volume_24h_usdt or 0.0),
            )
            prev = best_spot_by_ex.get(ex)
            if prev is None or rank > prev[0]:
                best_spot_by_ex[ex] = (rank, m, pf)

        spots: dict[str, float] = {}
        for ex, (_, m, pf) in best_spot_by_ex.items():
            price_div = _price_divisor_for_market(m, pf)
            spots[ex] = ((m.bid + m.ask) / 2.0) / price_div

        snapshots[sym] = RadarSymbolSnapshot(symbol=sym, ts=now_ts, perps=perps, spots=spots)

    return snapshots


def diff_constituent_maps(
    prev_map: dict[str, float],
    curr_map: dict[str, float],
    *,
    weight_threshold_pct: float = RADAR_WEIGHT_DIFF_THRESHOLD_PCT,
) -> tuple[list[str], set[str]]:
    """返回 (人类可读变更描述列表, 发生增删或超阈变化的成分源名集合)。"""
    prev_keys = set(prev_map)
    curr_keys = set(curr_map)
    diffs: list[str] = []
    touched: set[str] = set()
    for k in sorted(curr_keys - prev_keys):
        diffs.append(f"+{k}({curr_map[k]:.1f}%)")
        touched.add(k)
    for k in sorted(prev_keys - curr_keys):
        diffs.append(f"-{k}({prev_map[k]:.1f}%)")
        touched.add(k)
    for k in sorted(prev_keys & curr_keys):
        old_w = prev_map[k]
        new_w = curr_map[k]
        if abs(new_w - old_w) >= weight_threshold_pct:
            diffs.append(f"{k}:{old_w:.0f}%→{new_w:.0f}%")
            touched.add(k)
    return diffs, touched


def extract_comp_debounce_signature(
    prev_map: dict[str, float],
    curr_map: dict[str, float],
    *,
    weight_drop_pct: float = RADAR_WEIGHT_DIFF_THRESHOLD_PCT,
    pair_sig_changed: bool = False,
) -> frozenset[str]:
    """提取成分变更防抖核心签名，剔除单源增删（含 0% 显式占位键）导致的归一化被动漂移并区分权重增减方向。"""
    prev_keys = set(prev_map)
    curr_keys = set(curr_map)
    prev_active = {k for k, v in prev_map.items() if v > 0.0}
    curr_active = {k for k, v in curr_map.items() if v > 0.0}
    sig: set[str] = set()
    for k in curr_keys - prev_keys:
        sig.add(f"+:{k}")
    for k in prev_keys - curr_keys:
        sig.add(f"-:{k}")

    # 显式 0% -> >0% 与 >0% -> 0% 视为主动启用/剔除，不受被动缩放影响
    for k in (prev_keys & curr_keys):
        old_w = prev_map[k]
        new_w = curr_map[k]
        if old_w <= 0.0 and new_w > 0.0:
            sig.add(f"w+:{k}")
        elif old_w > 0.0 and new_w <= 0.0:
            sig.add(f"w-:{k}")

    common_active = prev_active & curr_active
    if common_active:
        if prev_active != curr_active:
            prev_common_sum = sum(prev_map[k] for k in common_active)
            curr_common_sum = sum(curr_map[k] for k in common_active)
            if prev_common_sum > 0 and curr_common_sum > 0:
                for k in common_active:
                    old_rel = prev_map[k] / prev_common_sum * 100.0
                    new_rel = curr_map[k] / curr_common_sum * 100.0
                    if abs(new_rel - old_rel) >= weight_drop_pct:
                        sig.add(f"w+:{k}" if new_rel > old_rel else f"w-:{k}")
        else:
            for k in common_active:
                old_w = prev_map[k]
                new_w = curr_map[k]
                if abs(new_w - old_w) >= weight_drop_pct:
                    sig.add(f"w+:{k}" if new_w > old_w else f"w-:{k}")

    if pair_sig_changed:
        sig.add("__pair_sig__")
    return frozenset(sig)


def has_cold_constituent_anomaly(
    jump_weights: dict[str, float],
    peer_weights_list: list[dict[str, float]],
) -> tuple[bool, str]:
    """判断冷币首次拉取的成分是否存在显著结构异常（*_future / 单源>=80% / 同行L1差>=50%）。"""
    if not jump_weights:
        return False, ""
    deriv_sources = sorted(k for k in jump_weights if k.endswith("_future"))
    if deriv_sources:
        return True, f"含合约成分({','.join(deriv_sources)})"
    top_src, top_w = max(jump_weights.items(), key=lambda kv: kv[1])
    if top_w >= RADAR_SINGLE_SOURCE_ANOMALY_PCT:
        return True, f"单源高度集中({top_src}:{top_w:.0f}%)"
    if peer_weights_list:
        all_keys: set[str] = set(jump_weights)
        for pw in peer_weights_list:
            all_keys.update(pw)
        avg_peer: dict[str, float] = {
            k: sum(pw.get(k, 0.0) for pw in peer_weights_list) / len(peer_weights_list)
            for k in all_keys
        }
        l1_diff = 0.5 * sum(abs(jump_weights.get(k, 0.0) - avg_peer.get(k, 0.0)) for k in all_keys)
        if l1_diff >= RADAR_PEER_L1_ANOMALY_PCT:
            return True, f"与外所成分结构偏离 {l1_diff:.0f}%"
    return False, ""


def _fmt_top_weights(weights: dict[str, float], limit: int = 3) -> str:
    if not weights:
        return "--"
    top = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return "/".join(f"{k}:{v:.0f}%" for k, v in top)


def _select_clean_peers(
    snap: RadarSymbolSnapshot,
    jump_ex: str,
    idx_devs: dict[str, float],
) -> list[RadarPerpQuote]:
    """筛选干净同行候选（优先 |idx_dev| <= 2.0%，不足时按 |idx_dev| 从小到大兜底）。"""
    peers = [q for ex, q in snap.perps.items() if ex != jump_ex and q.bid > 0 and q.ask > 0]
    clean = [q for q in peers if abs(idx_devs.get(q.exchange, 0.0)) <= CLEAN_PEER_MAX_INDEX_DEV_PCT]
    if clean:
        return clean
    return sorted(peers, key=lambda q: abs(idx_devs.get(q.exchange, 0.0)))[:2]


def classify_index_change_direction(
    *,
    jump_ex: str,
    snap: RadarSymbolSnapshot,
    idx_devs: dict[str, float],
    pre_idx_dev: float,
    post_idx_dev: float,
    delta_idx: float,
    pre_perp_dev: float,
    post_perp_dev: float,
    dropped_isolated_spot: bool = False,
    override_prem_pct: float | None = None,
) -> RadarDirectionVerdict:
    """第三层：起爆型（前半场抢跑）vs 终结型（后半场回归）方向判别（严格落实 P0-4 + b75984a 护栏）。"""
    e_q = snap.perps.get(jump_ex)
    e_name = _ex_label(jump_ex)
    e_short = _ex_short(jump_ex)
    clean_peers = _select_clean_peers(snap, jump_ex, idx_devs)

    if e_q is None or not clean_peers:
        return RadarDirectionVerdict(
            regime="STRUCTURAL_SHIFT",
            badge="⚙️ 成分异动",
            route_kv=f"核对{e_short}盘面",
            action=f"立即切盘面核对 {e_name} 指数成分与各所深度。",
        )

    eff_prem_pct = override_prem_pct if (override_prem_pct is not None and isfinite(override_prem_pct)) else e_q.prem_pct
    if eff_prem_pct is None and e_q.index is not None and e_q.index > 0:
        ref_px = e_q.mark if (e_q.mark is not None and e_q.mark > 0) else e_q.mid
        eff_prem_pct = (ref_px - e_q.index) / e_q.index * 100.0

    # === 1. 起爆型 · 向上拉偏（前半场，含首次起爆与同向二次加速拉偏，严格过 P0-4 三道门禁） ===
    is_ign_up = (
        (
            abs(pre_idx_dev) < IGNITION_PRE_MAX_DEV_PCT
            and post_idx_dev >= IGNITION_POST_MIN_DEV_PCT
            and delta_idx >= IGNITION_DELTA_MIN_PCT
            and abs(post_idx_dev) > abs(pre_idx_dev)
        )
        or (
            pre_idx_dev >= 0.0
            and delta_idx >= RADAR_IGNITION_ACCEL_DELTA_MIN_PCT
            and post_idx_dev >= RADAR_IGNITION_ACCEL_POST_MIN_PCT
        )
    )
    if is_ign_up:
        # 拟多 E（买 E.ask）/ 空干净外所 P（卖 P.bid），真实 Taker 吃单成本越低越好，且严防空高负费率外所
        best_p: RadarPerpQuote | None = None
        best_cost = float("inf")
        best_ok_p: RadarPerpQuote | None = None
        best_ok_cost = float("inf")
        max_cost = min(IGNITION_MAX_TAKER_COST_CAP_PCT, IGNITION_MAX_TAKER_COST_RATIO * post_idx_dev)

        for p in clean_peers:
            open_cost = (e_q.ask - p.bid) / p.bid * 100.0
            fr_ok = p.fr_per_hour_pct is None or p.fr_per_hour_pct >= -IGNITION_MAX_COUNTER_FR_PER_H_PCT
            if open_cost < best_cost:
                best_cost = open_cost
                best_p = p
            if fr_ok and open_cost < best_ok_cost:
                best_ok_cost = open_cost
                best_ok_p = p

        # 若有实时溢价，需确认 E 确实处于负溢价蓄息状态（<= -1.0%）
        prem_ok = eff_prem_pct is not None and eff_prem_pct <= -IGNITION_MIN_ABS_PREM_PCT
        if best_ok_p is not None and prem_ok and best_ok_cost <= max_cost:
            p_name = _ex_label(best_ok_p.exchange)
            p_short = _ex_short(best_ok_p.exchange)
            fr_note = (
                f"{p_short} 费率 {best_ok_p.fr_per_hour_pct:+.2f}%/h"
                if best_ok_p.fr_per_hour_pct is not None
                else f"{p_short} 指数干净"
            )
            return RadarDirectionVerdict(
                regime="IGNITION_UP",
                badge="🚀 起爆型·前半场",
                route_kv=f"多{e_short}/空{p_short} 损{best_ok_cost:+.2f}%",
                action=(
                    f"前半场起爆！优先考虑【多 {e_name} / 空 {p_name}】（真实吃单成本 {best_ok_cost:+.2f}%，"
                    f"{e_name} 实时溢价 {_fmt_pct(eff_prem_pct)}，{fr_note}），两头吃负费率收息 + 价差扩张；"
                    f"若 {e_name} 突发撤回改表须立即止损。"
                ),
                actionable=True,
            )

        # 未通过 P0-4 三道门禁：降级为谨慎提示，严禁反指
        reasons: list[str] = []
        if not prem_ok:
            reasons.append(f"{e_name} 溢价 {_fmt_pct(eff_prem_pct)} 未达深度负溢价")
        if best_ok_p is None:
            reasons.append("干净外所空腿负费率过重(<-0.25%/h)")
        elif best_ok_cost > max_cost:
            reasons.append(f"盘口吃单成本 {best_ok_cost:+.2f}% > 安全上限 {max_cost:.2f}%")
        ref_p = best_ok_p or best_p
        ref_txt = (
            f"多 {e_name} / 空 {_ex_label(ref_p.exchange)} 吃单成本 {(e_q.ask - ref_p.bid) / ref_p.bid * 100.0:+.2f}%"
            if ref_p is not None
            else f"{e_name} 偏离同行 {post_perp_dev:+.2f}%"
        )
        return RadarDirectionVerdict(
            regime="IGNITION_UP_LATE",
            badge="⚠️ 起爆·盘口受限",
            route_kv=f"观望(勿追多{e_short})",
            action=(
                f"起爆型向上拉偏但门禁受限（{'；'.join(reasons)}；{ref_txt}）。"
                f"严禁市价盲目追多或提前摸顶空 {e_name}，等盘口回踩核对净息或转固定哨兵盯后续回归。"
            ),
            actionable=False,
        )

    # === 2. 起爆型 · 向下拉偏（对称前半场：含首次起爆与同向二次加速下偏） ===
    is_ign_down = (
        (
            abs(pre_idx_dev) < IGNITION_PRE_MAX_DEV_PCT
            and post_idx_dev <= -IGNITION_POST_MIN_DEV_PCT
            and delta_idx <= -IGNITION_DELTA_MIN_PCT
            and abs(post_idx_dev) > abs(pre_idx_dev)
        )
        or (
            pre_idx_dev <= 0.0
            and delta_idx <= -RADAR_IGNITION_ACCEL_DELTA_MIN_PCT
            and post_idx_dev <= -RADAR_IGNITION_ACCEL_POST_MIN_PCT
        )
    )
    if is_ign_down:
        best_p = None
        best_cost = float("inf")
        best_ok_p = None
        best_ok_cost = float("inf")
        max_cost = min(IGNITION_MAX_TAKER_COST_CAP_PCT, IGNITION_MAX_TAKER_COST_RATIO * abs(post_idx_dev))

        for p in clean_peers:
            open_cost = (p.ask - e_q.bid) / e_q.bid * 100.0
            fr_ok = p.fr_per_hour_pct is None or p.fr_per_hour_pct <= IGNITION_MAX_COUNTER_FR_PER_H_PCT
            if open_cost < best_cost:
                best_cost = open_cost
                best_p = p
            if fr_ok and open_cost < best_ok_cost:
                best_ok_cost = open_cost
                best_ok_p = p

        prem_ok = eff_prem_pct is not None and eff_prem_pct >= IGNITION_MIN_ABS_PREM_PCT
        if best_ok_p is not None and prem_ok and best_ok_cost <= max_cost:
            p_name = _ex_label(best_ok_p.exchange)
            p_short = _ex_short(best_ok_p.exchange)
            return RadarDirectionVerdict(
                regime="IGNITION_DOWN",
                badge="🚀 起爆型·前半场",
                route_kv=f"多{p_short}/空{e_short} 损{best_ok_cost:+.2f}%",
                action=(
                    f"前半场向下起爆！优先考虑【多 {p_name} / 空 {e_name}】（真实吃单成本 {best_ok_cost:+.2f}%，"
                    f"{e_name} 实时溢价 {_fmt_pct(eff_prem_pct)}），两头吃正费率收息 + 补跌价差扩张；"
                    f"若 {e_name} 撤回改表须立即止损。"
                ),
                actionable=True,
            )

        reasons = []
        if not prem_ok:
            reasons.append(f"{e_name} 溢价 {_fmt_pct(eff_prem_pct)} 未达深度正溢价")
        if best_ok_p is None:
            reasons.append("干净外所多腿正费率过重(>+0.25%/h)")
        elif best_ok_cost > max_cost:
            reasons.append(f"盘口吃单成本 {best_ok_cost:+.2f}% > 安全上限 {max_cost:.2f}%")
        return RadarDirectionVerdict(
            regime="IGNITION_DOWN_LATE",
            badge="⚠️ 起爆·盘口受限",
            route_kv=f"观望(勿追空{e_short})",
            action=(
                f"起爆型向下拉偏但门禁受限（{'；'.join(reasons)}）。"
                f"严禁市价盲目追空 {e_name}，核对盘口与净息后再决策。"
            ),
            actionable=False,
        )

    # === 3. 终结型 · 虚高回归（后半场：改表前已显著高偏/盘口虚高 -> 指数向真实价回落） ===
    is_term_high = (
        (pre_idx_dev >= IGNITION_PRE_MAX_DEV_PCT or pre_perp_dev >= IGNITION_PRE_MAX_DEV_PCT or dropped_isolated_spot)
        and (
            (delta_idx <= -1.5 and abs(post_idx_dev) < abs(pre_idx_dev))
            or (dropped_isolated_spot and post_idx_dev <= pre_idx_dev)
        )
    )
    if is_term_high:
        # 严格复用 b75984a 护栏：用 Taker 真实裸价差 (E.bid - P.ask) / P.ask * 100
        best_pair: tuple[RadarPerpQuote, float] | None = None
        for p in clean_peers:
            sp = (e_q.bid - p.ask) / p.ask * 100.0
            if best_pair is None or sp > best_pair[1]:
                best_pair = (p, sp)
        assert best_pair is not None
        p_best, best_sp = best_pair
        p_name = _ex_label(p_best.exchange)
        p_short = _ex_short(p_best.exchange)
        if best_sp <= 0:
            return RadarDirectionVerdict(
                regime="TERMINATION_HIGH",
                badge="🎯 终结型·已砸平",
                route_kv=f"观望(裸差{best_sp:+.2f}%)",
                action=(
                    f"终结型回归但【多 {p_name} / 空 {e_name}】现裸价差 {best_sp:+.2f}% 未转正，"
                    f"暂观望/核对盘面与深度；若未联动其他所，暂勿顺手空其他未改表交易所。"
                ),
                actionable=False,
            )
        okx_note = "（若多腿为 OKX，清仓留 1.0%~1.5% 封顶贴水）" if p_best.exchange == "okx" else "（清仓可设 0.3%~0.5%）"
        return RadarDirectionVerdict(
            regime="TERMINATION_HIGH",
            badge="🎯 终结型·吃回归",
            route_kv=f"多{p_short}/空{e_short} {best_sp:+.2f}%",
            action=(
                f"后半场回归确认！立刻点启【多 {p_name} / 空 {e_name}】（现裸价差 {best_sp:+.2f}%）{okx_note}！"
                f"若未联动其他所，暂勿顺手空其他未改表交易所。"
            ),
            actionable=best_sp >= RADAR_TERM_P0_MIN_SPREAD_PCT,
        )

    # === 4. 终结型 · 折价回归（对称后半场：改表前显著负偏/折价 -> 指数向真实价回升） ===
    is_term_low = (
        (pre_idx_dev <= -IGNITION_PRE_MAX_DEV_PCT or pre_perp_dev <= -IGNITION_PRE_MAX_DEV_PCT)
        and delta_idx >= 1.5
        and abs(post_idx_dev) < abs(pre_idx_dev)
    )
    if is_term_low:
        best_pair = None
        for p in clean_peers:
            sp = (p.bid - e_q.ask) / e_q.ask * 100.0
            if best_pair is None or sp > best_pair[1]:
                best_pair = (p, sp)
        assert best_pair is not None
        p_best, best_sp = best_pair
        p_name = _ex_label(p_best.exchange)
        p_short = _ex_short(p_best.exchange)
        if best_sp <= 0:
            return RadarDirectionVerdict(
                regime="TERMINATION_LOW",
                badge="🎯 终结型·已修复",
                route_kv=f"观望(裸差{best_sp:+.2f}%)",
                action=(
                    f"折价回归但【多 {e_name} / 空 {p_name}】现裸价差 {best_sp:+.2f}% 未转正，"
                    f"暂观望/核对盘面深度，严禁追高。"
                ),
                actionable=False,
            )
        return RadarDirectionVerdict(
            regime="TERMINATION_LOW",
            badge="🎯 终结型·吃回归",
            route_kv=f"多{e_short}/空{p_short} {best_sp:+.2f}%",
            action=f"折价回归确认！立刻点启【多 {e_name} / 空 {p_name}】（现裸价差 {best_sp:+.2f}%）吃向上收敛！",
            actionable=best_sp >= RADAR_TERM_P0_MIN_SPREAD_PCT,
        )

    # === 5. 其余情形：常规成分调整或方向未明 ===
    return RadarDirectionVerdict(
        regime="STRUCTURAL_SHIFT",
        badge="⚙️ 成分调整",
        route_kv=f"观察{e_short}(偏{post_idx_dev:+.1f}%)",
        action=(
            f"{e_name} 指数成分/偏离异动（当前相对同行 {post_idx_dev:+.2f}%，盘口差 {post_perp_dev:+.2f}%），"
            f"暂未形成明确起爆/回归单边，切盘面观察费率与指数走向后再动手。"
        ),
    )


class ArbSentinelRadarEngine:
    """全市场 5s 指数阶跃雷达 + 孤岛前兆自动热池（10 币上限）纯内存状态机。"""

    def __init__(self) -> None:
        # 以下 5 个容器均严格有界并登记于 cache_census.py:SERVICE_PATHS
        self._tracks: dict[tuple[str, str], RadarVenueTrack] = {}
        self._hotlist: dict[str, AutoHotlistEntry] = {}
        self._hotlist_entry_streak: dict[str, int] = {}
        self._exchange_storm: dict[str, ExchangeStormState] = {}
        self._recent_alerts: deque[RadarAlertRecord] = deque(maxlen=RADAR_RECENT_ALERTS_MAXLEN)

        self.enabled: bool = True
        self.p0_mode: RadarP0Mode = DEFAULT_RADAR_P0_MODE
        self._radar_revision: int = 0
        self._tracked_symbol_count: int = 0
        self._last_scan_at: datetime | None = None
        self._last_prune_mono: float = 0.0

    @property
    def revision(self) -> int:
        return self._radar_revision

    def has_due_hotlist(self, now_m: float) -> bool:
        return any(now_m >= entry.next_comp_poll_mono for entry in self._hotlist.values())

    def reschedule_hotlist_retry(self, symbol: str, now_m: float, delay_seconds: float = 8.0) -> None:
        entry = self._hotlist.get(symbol)
        if entry is not None:
            entry.next_comp_poll_mono = min(entry.next_comp_poll_mono, now_m + delay_seconds)

    def set_enabled(self, enabled: bool) -> None:
        flag = bool(enabled)
        if self.enabled != flag:
            self.enabled = flag
            self._radar_revision += 1
        if not flag:
            self.clear_runtime_state()

    def set_p0_mode(self, mode: RadarP0Mode) -> None:
        """热更新雷达 P0 推送档位（严禁清空热池基线或递增 _radar_revision 丢弃在途告警）。"""
        if mode in ("actionable_only", "p1_only", "all"):
            self.p0_mode = mode

    def _is_active_p0_ignition_reversal(
        self,
        tr: RadarVenueTrack,
        now_m: float,
        *,
        delta_idx: float,
        verdict_regime: str,
    ) -> bool:
        """P0-2 止损保护：最近 30m 内刚发过 P0 起爆的 (sym, ex) 突发反号跳变或终结撤表时，豁免降级强保 P0。"""
        if tr.last_p0_ignition_mono <= 0.0 or tr.last_p0_ignition_sign == 0:
            return False
        if (now_m - tr.last_p0_ignition_mono) > RADAR_P0_IGNITION_PROTECT_SECONDS:
            return False
        if tr.last_p0_ignition_sign > 0 and (delta_idx <= -1.5 or verdict_regime == "TERMINATION_HIGH"):
            return True
        if tr.last_p0_ignition_sign < 0 and (delta_idx >= 1.5 or verdict_regime == "TERMINATION_LOW"):
            return True
        return False

    def _resolve_final_p0(
        self,
        base_is_p0: bool,
        *,
        verdict: RadarDirectionVerdict,
        stop_loss_reversal: bool,
    ) -> bool:
        if self.p0_mode == "p1_only":
            return False
        if self.p0_mode == "all":
            return base_is_p0
        # actionable_only（默认）：仅真可操作强信号，或处于 P0 起爆保护窗内的突发撤表止损发 P0
        return base_is_p0 and (verdict.actionable or stop_loss_reversal)

    def clear_runtime_state(self) -> None:
        """总开关关闭时立即释放热池与全市场瞬态跟踪，守住 1.9G 内存底线。"""
        self._tracks.clear()
        self._hotlist.clear()
        self._hotlist_entry_streak.clear()
        self._exchange_storm.clear()
        self._tracked_symbol_count = 0

    def evict_symbols(self, symbols: set[str] | frozenset[str], *, bump_revision: bool = True) -> None:
        """当用户静音币种或拉黑交易所时实时移出热池并清瞬态连拍。"""
        if not symbols:
            return
        changed = False
        for sym in symbols:
            if self._hotlist.pop(sym, None) is not None:
                changed = True
            if self._hotlist_entry_streak.pop(sym, None) is not None:
                changed = True
            for key in [k for k in self._tracks if k[0] == sym]:
                del self._tracks[key]
                changed = True
        if changed and bump_revision:
            self._radar_revision += 1

    def evict_exchanges(self, exchanges: set[str] | frozenset[str], *, bump_revision: bool = True) -> None:
        if not exchanges:
            return
        changed = False
        for key in [k for k in self._tracks if k[1] in exchanges]:
            del self._tracks[key]
            changed = True
        for ex in exchanges:
            if self._exchange_storm.pop(ex, None) is not None:
                changed = True
        if changed and bump_revision:
            self._radar_revision += 1

    def evict_symbol_exchanges(
        self,
        pairs: set[tuple[str, str]] | frozenset[tuple[str, str]],
        *,
        bump_revision: bool = True,
    ) -> None:
        """单所单币拉黑后实时清理该 (symbol, exchange) 瞬态跟踪与热池成分槽位。"""
        if not pairs:
            return
        changed = False
        for sym, ex in pairs:
            if self._tracks.pop((sym, ex), None) is not None:
                changed = True
            entry = self._hotlist.get(sym)
            if entry is not None:
                entry.comp_ref.pop(ex, None)
                entry.comp_pending_diff.pop(ex, None)
                entry.pair_sig_ref.pop(ex, None)
                entry.latest_constituents.pop(ex, None)
                changed = True
        if changed and bump_revision:
            self._radar_revision += 1

    def pop_hotlist_constituents(self, symbol: str) -> dict[str, dict[str, float]]:
        """[转固定] 时无缝继承热池已留底的 5 所旧成分基线并移出热池（零盲窗）。"""
        sym = normalize_sentinel_symbol(symbol)
        self._hotlist_entry_streak.pop(sym, None)
        entry = self._hotlist.pop(sym, None)
        if entry is None:
            return {}
        out: dict[str, dict[str, float]] = {}
        for ex, cmap in entry.comp_ref.items():
            if cmap:
                out[ex] = dict(cmap)
        for ex, cmap in entry.latest_constituents.items():
            if ex not in out and cmap:
                out[ex] = dict(cmap)
        return out

    def _prune_stale_tracks(self, now_m: float) -> None:
        if now_m - self._last_prune_mono < 30.0 and len(self._tracks) <= RADAR_MAX_TRACKED_SERIES:
            return
        self._last_prune_mono = now_m
        expired = [
            k
            for k, tr in self._tracks.items()
            if (now_m - tr.last_seen_mono) > RADAR_TRACK_STALE_SECONDS
            and now_m >= tr.alert_cooldown_until
            and now_m >= tr.comp_alert_cooldown_until
            and now_m >= tr.p1_comp_cooldown_until
            and now_m >= tr.verify_cooldown_until
            and (
                tr.last_p0_ignition_mono <= 0.0
                or (now_m - tr.last_p0_ignition_mono) > RADAR_P0_IGNITION_PROTECT_SECONDS
            )
        ]
        for k in expired:
            del self._tracks[k]
        if len(self._tracks) > RADAR_MAX_TRACKED_SERIES:
            ordered = sorted(self._tracks.items(), key=lambda kv: kv[1].last_seen_mono)
            for k, _ in ordered[: len(ordered) - RADAR_MAX_TRACKED_SERIES]:
                self._tracks.pop(k, None)

    def _get_or_create_track(self, sym: str, ex: str, now_m: float) -> RadarVenueTrack:
        key = (sym, ex)
        tr = self._tracks.get(key)
        if tr is None:
            if len(self._tracks) >= RADAR_MAX_TRACKED_SERIES:
                self._prune_stale_tracks(now_m)
                if len(self._tracks) >= RADAR_MAX_TRACKED_SERIES:
                    oldest_key = min(self._tracks.items(), key=lambda kv: kv[1].last_seen_mono)[0]
                    self._tracks.pop(oldest_key, None)
            tr = RadarVenueTrack(last_seen_mono=now_m)
            self._tracks[key] = tr
        else:
            tr.last_seen_mono = now_m
        return tr

    def scan_and_select(
        self,
        snapshots: dict[str, RadarSymbolSnapshot],
        *,
        now_dt: datetime,
        now_m: float,
        manual_active_symbols: frozenset[str],
        muted_symbols: frozenset[str],
        manual_s1_recent_fn: Callable[[str, str, float], bool] | None = None,
    ) -> tuple[
        list[StepJumpCandidate],
        list[str],
        dict[str, dict[str, float]],
    ]:
        """纯内存单拍扫描：完成阶跃检测 + 风暴熔断 + 热池准入/退池，返回 (单飞候选, 热池待查币, 全市场idx_devs)。"""
        self._last_scan_at = now_dt
        self._tracked_symbol_count = len(snapshots)
        self._prune_stale_tracks(now_m)
        now_ts = _as_utc(now_dt).timestamp()

        # 若某币已被静音或晋升手动哨兵，立即从热池清除
        for sym in list(self._hotlist):
            if sym in muted_symbols or sym in manual_active_symbols:
                self._hotlist.pop(sym, None)
                self._hotlist_entry_streak.pop(sym, None)

        all_idx_devs: dict[str, dict[str, float]] = {}
        all_perp_devs: dict[str, dict[str, float]] = {}
        raw_step_hits: list[StepJumpCandidate] = []

        # === 第一阶段：全市场计算留一同行中位与单所阶跃 ===
        for sym, snap in snapshots.items():
            if sym in muted_symbols:
                continue
            valid_idx = [(ex, q) for ex, q in snap.perps.items() if q.index is not None and q.index > 0]
            if len(valid_idx) < 2:
                continue

            idx_devs: dict[str, float] = {}
            perp_devs: dict[str, float] = {}
            base_idx_devs: dict[str, float] = {}
            base_perp_devs: dict[str, float] = {}
            self_rets: dict[str, float] = {}

            for ex, q in valid_idx:
                peer_indices = [pq.index for pex, pq in valid_idx if pex != ex and pq.index is not None]
                peer_mids = [pq.mid for pex, pq in snap.perps.items() if pex != ex and pq.mid > 0]
                if not peer_indices or not peer_mids:
                    continue
                peer_idx_med = statistics.median(peer_indices)
                peer_perp_med = statistics.median(peer_mids)
                if peer_idx_med <= 0 or peer_perp_med <= 0:
                    continue
                idx_dev = (q.index - peer_idx_med) / peer_idx_med * 100.0
                perp_dev = (q.mid - peer_perp_med) / peer_perp_med * 100.0
                idx_devs[ex] = idx_dev
                perp_devs[ex] = perp_dev

                tr = self._get_or_create_track(sym, ex, now_m)
                tr.samples.append((now_ts, idx_dev, perp_dev, float(q.index)))

                base_samples = [
                    s
                    for s in tr.samples
                    if RADAR_BASE_MIN_AGE_SECONDS <= (now_ts - s[0]) <= RADAR_BASE_MAX_AGE_SECONDS
                ]
                if len(base_samples) < RADAR_BASE_MIN_SAMPLES:
                    tr.step_streak = 0
                    continue
                base_idx_dev = statistics.median(s[1] for s in base_samples)
                base_perp_dev = statistics.median(s[2] for s in base_samples)
                base_idx_val = statistics.median(s[3] for s in base_samples)
                base_idx_devs[ex] = base_idx_dev
                base_perp_devs[ex] = base_perp_dev
                if base_idx_val > 0:
                    self_rets[ex] = (float(q.index) - base_idx_val) / base_idx_val * 100.0

            all_idx_devs[sym] = idx_devs
            all_perp_devs[sym] = perp_devs

            # 仅 5 家 USDT CEX 作为改表触发源（YAGNI-1：HL 不作触发源；P0-2：非 USDT 不触发成分单飞）
            n_venues = len(valid_idx)
            has_okx = "okx" in idx_devs
            for ex, q in valid_idx:
                if ex not in _RADAR_CEX_SET or q.orig_quote != "USDT":
                    continue
                tr = self._tracks.get((sym, ex))
                if tr is None or ex not in base_idx_devs:
                    continue
                storm = self._exchange_storm.get(ex)
                if storm is not None and now_m < storm.paused_until:
                    tr.step_streak = 0
                    continue

                # P1-1：3 所含 OKX 时，仅当另一非 OKX 同行与本所一致且 OKX 确实为离群方时，才豁免本所防 OKX 10s 缓存连累；
                # 绝不拦截三所重新对齐时的撤表回归（此时 okx 与本所同样一致，并非 OKX 离群）
                if n_venues == 3 and has_okx and ex != "okx":
                    other_q = next((pq for pex, pq in valid_idx if pex not in {ex, "okx"}), None)
                    okx_q = snap.perps.get("okx")
                    if (
                        other_q is not None
                        and okx_q is not None
                        and other_q.index
                        and other_q.index > 0
                        and okx_q.index
                        and okx_q.index > 0
                        and abs(float(q.index) - float(other_q.index)) / float(other_q.index) * 100.0
                        <= RADAR_OKX_3VENUE_PEER_TOL_PCT
                        and abs(float(okx_q.index) - float(q.index)) / float(q.index) * 100.0
                        > RADAR_OKX_3VENUE_PEER_TOL_PCT
                    ):
                        tr.step_streak = 0
                        continue

                # P1-1：主动跳变方判据（2 所场景取位移更大方防镜像双响；>=3 所防冻结快照在全市场急动时误触）
                my_ret = abs(self_rets.get(ex, 0.0))
                peer_rets = [abs(r) for pex, r in self_rets.items() if pex != ex]
                if n_venues == 2 and peer_rets:
                    if my_ret + 1e-6 < peer_rets[0]:
                        tr.step_streak = 0
                        continue
                elif n_venues >= 3 and peer_rets:
                    if my_ret < 0.3 and statistics.median(peer_rets) >= 2.0:
                        tr.step_streak = 0
                        continue

                delta_idx = idx_devs[ex] - base_idx_devs[ex]
                abs_delta = abs(delta_idx)
                if abs_delta >= RADAR_STEP_JUMP_PCT:
                    tr.step_streak += 1
                else:
                    tr.step_streak = 0
                    continue

                req_ticks = (
                    (RADAR_STEP_CONFIRM_TICKS if abs_delta >= RADAR_STEP_OKX_FAST_JUMP_PCT else RADAR_STEP_OKX_CONFIRM_TICKS)
                    if ex == "okx"
                    else RADAR_STEP_CONFIRM_TICKS
                )
                if tr.step_streak >= req_ticks:
                    raw_step_hits.append(
                        StepJumpCandidate(
                            symbol=sym,
                            exchange=ex,
                            base_idx_dev=base_idx_devs[ex],
                            post_idx_dev=idx_devs[ex],
                            delta_idx=delta_idx,
                            base_perp_dev=base_perp_devs.get(ex, 0.0),
                            post_perp_dev=perp_devs.get(ex, 0.0),
                            self_ret_pct=self_rets.get(ex, 0.0),
                            streak=tr.step_streak,
                        )
                    )

        # === 第二阶段：两阶段交易所风暴熔断（P2-3） ===
        hits_by_ex: dict[str, set[str]] = {}
        for hit in raw_step_hits:
            hits_by_ex.setdefault(hit.exchange, set()).add(hit.symbol)
        for ex, hit_syms in hits_by_ex.items():
            storm = self._exchange_storm.setdefault(ex, ExchangeStormState())
            while storm.recent_hits and (now_m - storm.recent_hits[0][0]) > RADAR_STORM_WINDOW_SECONDS:
                storm.recent_hits.popleft()
            for s in hit_syms:
                storm.recent_hits.append((now_m, s))
            distinct_syms = {s for _, s in storm.recent_hits}
            if len(distinct_syms) >= RADAR_STORM_MIN_SYMBOLS:
                storm.paused_until = now_m + RADAR_STORM_PAUSE_SECONDS
                storm.recent_hits.clear()
                # 清空该所全部 step_streak，防解冻瞬间二次误触
                for (t_sym, t_ex), tr in self._tracks.items():
                    if t_ex == ex:
                        tr.step_streak = 0
                logger.warning(
                    "arb_sentinel_radar storm breaker triggered for %s (%d symbols in %.0fs); pausing Tier-1 for %.0fs",
                    ex,
                    len(distinct_syms),
                    RADAR_STORM_WINDOW_SECONDS,
                    RADAR_STORM_PAUSE_SECONDS,
                )

        # 过滤熔断所 / 冷却中 / 手动哨兵 S1 互斥，再按 symbol 归并取 Top-3（P1-1 + P1-5）
        best_hit_by_sym: dict[str, StepJumpCandidate] = {}
        for hit in raw_step_hits:
            storm = self._exchange_storm.get(hit.exchange)
            if storm is not None and now_m < storm.paused_until:
                continue
            tr = self._tracks.get((hit.symbol, hit.exchange))
            if tr is None:
                continue
            if now_m < tr.verify_cooldown_until:
                continue
            # P0 止损保护：反向跳变（如起爆后突发撤回改表）经 30s 防抖即绕过 300s 同向冷却；
            # 同步兜底处于 30m P0 起爆保护窗内的反号跳变，绝不被热池期间的 P1 微调噪声干扰
            delta_sign = 1 if hit.delta_idx > 0 else (-1 if hit.delta_idx < 0 else 0)
            is_reversal = (
                delta_sign != 0
                and tr.last_alert_delta_sign != 0
                and delta_sign == -tr.last_alert_delta_sign
                and (now_m - tr.last_alert_mono) >= RADAR_REVERSAL_ANTI_BOUNCE_SECONDS
            )
            is_ignition_reversal = (
                delta_sign != 0
                and tr.last_p0_ignition_mono > 0.0
                and tr.last_p0_ignition_sign != 0
                and delta_sign == -tr.last_p0_ignition_sign
                and RADAR_REVERSAL_ANTI_BOUNCE_SECONDS
                <= (now_m - tr.last_p0_ignition_mono)
                <= RADAR_P0_IGNITION_PROTECT_SECONDS
            )
            if now_m < tr.alert_cooldown_until:
                if not (is_reversal or is_ignition_reversal):
                    continue
            if (
                hit.symbol in manual_active_symbols
                and manual_s1_recent_fn is not None
                and manual_s1_recent_fn(hit.symbol, hit.exchange, now_ts)
            ):
                continue
            prev_hit = best_hit_by_sym.get(hit.symbol)
            if prev_hit is None or abs(hit.delta_idx) > abs(prev_hit.delta_idx):
                best_hit_by_sym[hit.symbol] = hit

        singleflight_candidates = sorted(
            best_hit_by_sym.values(),
            key=lambda c: (-abs(c.delta_idx), c.symbol),
        )[:RADAR_MAX_SINGLEFLIGHT_PER_TICK]

        # === 第三阶段：Auto-Hotlist 准入 / 评分 / 迟滞退池（Layer 2） ===
        self._update_hotlist(
            snapshots,
            all_idx_devs=all_idx_devs,
            all_perp_devs=all_perp_devs,
            now_dt=now_dt,
            now_m=now_m,
            manual_active_symbols=manual_active_symbols,
            muted_symbols=muted_symbols,
        )

        # P2-2：热池 30s 轮询动态礼让单飞（保单飞 1s 极速实锤）
        sf_syms = {c.symbol for c in singleflight_candidates}
        hotlist_quota = max(0, HOTLIST_MAX_POLLS_PER_TICK - len(sf_syms))
        due_hotlist_syms: list[str] = []
        if hotlist_quota > 0 and self._hotlist:
            due_entries = [
                entry
                for sym, entry in self._hotlist.items()
                if sym not in sf_syms and sym in snapshots and now_m >= entry.next_comp_poll_mono
            ]
            due_entries.sort(key=lambda e: (e.next_comp_poll_mono, -e.score, e.symbol))
            due_hotlist_syms = [e.symbol for e in due_entries[:hotlist_quota]]

        return singleflight_candidates, due_hotlist_syms, all_idx_devs

    def _compute_hotlist_metrics(
        self,
        snap: RadarSymbolSnapshot,
    ) -> tuple[float, float, float, list[str], set[str]]:
        """计算单币 3 条热池前兆指标并返回 (max_spot_dev, max_idx_gap, max_abs_prem, reasons, iso_spot_exs)。"""
        med = snap.perp_median_price()
        max_spot_dev = 0.0
        max_spot_signed = 0.0
        max_spot_ex = ""
        iso_spot_exs: set[str] = set()
        if med is not None and med > 0:
            for ex, px in snap.spots.items():
                dev = (px - med) / med * 100.0
                adev = abs(dev)
                if adev >= HOTLIST_ENTRY_SPOT_DEV_PCT:
                    iso_spot_exs.add(ex)
                if adev > max_spot_dev:
                    max_spot_dev = adev
                    max_spot_signed = dev
                    max_spot_ex = ex

        idx_vals = [q.index for q in snap.perps.values() if q.index is not None and q.index > 0]
        max_idx_gap = 0.0
        if len(idx_vals) >= 2:
            lo_idx = min(idx_vals)
            hi_idx = max(idx_vals)
            if lo_idx > 0:
                max_idx_gap = (hi_idx - lo_idx) / lo_idx * 100.0

        max_abs_prem = 0.0
        max_prem_signed = 0.0
        max_prem_ex = ""
        for ex, q in snap.perps.items():
            if q.prem_pct is not None and isfinite(q.prem_pct):
                ap = abs(q.prem_pct)
                if ap > max_abs_prem:
                    max_abs_prem = ap
                    max_prem_signed = q.prem_pct
                    max_prem_ex = ex

        reasons: list[str] = []
        if max_spot_dev >= HOTLIST_ENTRY_SPOT_DEV_PCT and max_spot_ex:
            reasons.append(f"现货{max_spot_signed:+.1f}%({_ex_short(max_spot_ex)})")
        if max_idx_gap >= HOTLIST_ENTRY_INDEX_GAP_PCT:
            reasons.append(f"指数差{max_idx_gap:.1f}%")
        if max_abs_prem >= HOTLIST_ENTRY_PREM_PCT and max_prem_ex:
            reasons.append(f"溢价{max_prem_signed:+.1f}%({_ex_short(max_prem_ex)})")
        return max_spot_dev, max_idx_gap, max_abs_prem, reasons, iso_spot_exs

    @staticmethod
    def _hotlist_score(
        max_spot_dev: float,
        max_idx_gap: float,
        max_abs_prem: float,
        *,
        promoted_active: bool,
    ) -> float:
        base = max(max_idx_gap * 4.0, max_abs_prem * 1.0, max_spot_dev * 0.6)
        return round((100.0 if promoted_active else 0.0) + base, 2)

    def _update_hotlist(
        self,
        snapshots: dict[str, RadarSymbolSnapshot],
        *,
        all_idx_devs: dict[str, dict[str, float]],
        all_perp_devs: dict[str, dict[str, float]],
        now_dt: datetime,
        now_m: float,
        manual_active_symbols: frozenset[str],
        muted_symbols: frozenset[str],
    ) -> None:
        now_iso = _as_utc(now_dt).isoformat()
        seen_qualifying: set[str] = set()
        admit_candidates: list[tuple[float, str, list[str], float, float, float, set[str], int]] = []

        # 1) 先更新已在热池的币种（退池迟滞 + 指标刷新）
        for sym in list(self._hotlist):
            entry = self._hotlist[sym]
            snap = snapshots.get(sym)
            if snap is None:
                if now_m >= entry.promoted_until_mono:
                    if entry.clear_since_mono is None:
                        entry.clear_since_mono = now_m
                    elif (now_m - entry.clear_since_mono) >= HOTLIST_EXIT_HOLD_SECONDS:
                        del self._hotlist[sym]
                continue

            max_spot_dev, max_idx_gap, max_abs_prem, reasons, iso_exs = self._compute_hotlist_metrics(snap)
            promoted_active = now_m < entry.promoted_until_mono
            if promoted_active and "雷达实锤晋升" not in reasons:
                reasons = ["雷达实锤晋升", *reasons]
            entry.reasons = reasons
            entry.perp_count = len(snap.perps)
            entry.max_spot_dev_pct = round(max_spot_dev, 2)
            entry.max_index_gap_pct = round(max_idx_gap, 2)
            entry.max_abs_prem_pct = round(max_abs_prem, 2)
            entry.isolated_spot_exchanges = iso_exs
            entry.score = self._hotlist_score(
                max_spot_dev, max_idx_gap, max_abs_prem, promoted_active=promoted_active
            )
            if sym in all_idx_devs:
                entry.last_idx_dev_by_ex = dict(all_idx_devs[sym])
            if sym in all_perp_devs:
                entry.last_perp_dev_by_ex = dict(all_perp_devs[sym])

            is_clear = (
                max_spot_dev < HOTLIST_EXIT_SPOT_DEV_PCT
                and max_idx_gap < HOTLIST_EXIT_INDEX_GAP_PCT
                and max_abs_prem < HOTLIST_EXIT_PREM_PCT
            )
            if is_clear and not promoted_active:
                if entry.clear_since_mono is None:
                    entry.clear_since_mono = now_m
                elif (now_m - entry.clear_since_mono) >= HOTLIST_EXIT_HOLD_SECONDS:
                    del self._hotlist[sym]
            else:
                entry.clear_since_mono = None

        # 2) 扫描池外候选
        for sym, snap in snapshots.items():
            if sym in self._hotlist or sym in manual_active_symbols or sym in muted_symbols:
                continue
            max_spot_dev, max_idx_gap, max_abs_prem, reasons, iso_exs = self._compute_hotlist_metrics(snap)
            if not reasons:
                self._hotlist_entry_streak.pop(sym, None)
                continue
            seen_qualifying.add(sym)
            streak = self._hotlist_entry_streak.get(sym, 0) + 1
            self._hotlist_entry_streak[sym] = streak
            if streak >= HOTLIST_ENTRY_STREAK_REQUIRED:
                score = self._hotlist_score(
                    max_spot_dev, max_idx_gap, max_abs_prem, promoted_active=False
                )
                admit_candidates.append(
                    (score, sym, reasons, max_spot_dev, max_idx_gap, max_abs_prem, iso_exs, len(snap.perps))
                )

        # 清理本拍未命中的 streak 并强制上限
        for sym in list(self._hotlist_entry_streak):
            if sym not in seen_qualifying:
                del self._hotlist_entry_streak[sym]
        if len(self._hotlist_entry_streak) > HOTLIST_ENTRY_STREAK_MAX_ENTRIES:
            for sym in list(self._hotlist_entry_streak)[HOTLIST_ENTRY_STREAK_MAX_ENTRIES:]:
                self._hotlist_entry_streak.pop(sym, None)

        # 3) 按评分降序纳管，满池采用 1.25x + 5m 最小驻留防抖替换
        admit_candidates.sort(key=lambda item: (-item[0], item[1]))
        for score, sym, reasons, max_spot_dev, max_idx_gap, max_abs_prem, iso_exs, perp_cnt in admit_candidates:
            if sym in self._hotlist:
                continue
            if len(self._hotlist) >= MAX_AUTO_HOTLIST_SYMBOLS:
                preemptable = [
                    e
                    for e in self._hotlist.values()
                    if now_m >= e.promoted_until_mono
                    and (now_m - e.entered_mono) >= HOTLIST_MIN_RESIDENCY_SECONDS
                ]
                if not preemptable:
                    break
                weakest = min(preemptable, key=lambda e: (e.score, e.entered_mono))
                if score < weakest.score * HOTLIST_PREEMPT_SCORE_RATIO:
                    continue
                del self._hotlist[weakest.symbol]

            self._hotlist[sym] = AutoHotlistEntry(
                symbol=sym,
                entered_mono=now_m,
                entered_at_iso=now_iso,
                reasons=reasons,
                score=score,
                perp_count=perp_cnt,
                max_index_gap_pct=round(max_idx_gap, 2),
                max_abs_prem_pct=round(max_abs_prem, 2),
                max_spot_dev_pct=round(max_spot_dev, 2),
                isolated_spot_exchanges=iso_exs,
                next_comp_poll_mono=0.0,  # 新入池首拍尽快完成 5 所成分留底
                last_idx_dev_by_ex=dict(all_idx_devs.get(sym, {})),
                last_perp_dev_by_ex=dict(all_perp_devs.get(sym, {})),
            )
            self._hotlist_entry_streak.pop(sym, None)

    def promote_to_hotlist(
        self,
        sym: str,
        snap: RadarSymbolSnapshot,
        *,
        fetched: dict[str, FetchedComponentInfo],
        now_dt: datetime,
        now_m: float,
        all_idx_devs: dict[str, dict[str, float]],
        last_event: dict[str, Any] | None = None,
        commit_exchanges: frozenset[str] | set[str] = frozenset(),
    ) -> None:
        """雷达确认实锤后立刻晋升/刷新至自动热池并种子化 5 所成分基线（保护期 30m）。"""
        now_iso = _as_utc(now_dt).isoformat()
        max_spot_dev, max_idx_gap, max_abs_prem, reasons, iso_exs = self._compute_hotlist_metrics(snap)
        if "雷达实锤晋升" not in reasons:
            reasons = ["雷达实锤晋升", *reasons]
        score = self._hotlist_score(max_spot_dev, max_idx_gap, max_abs_prem, promoted_active=True)

        entry = self._hotlist.get(sym)
        if entry is None:
            if len(self._hotlist) >= MAX_AUTO_HOTLIST_SYMBOLS:
                victims = [e for e in self._hotlist.values() if now_m >= e.promoted_until_mono] or list(
                    self._hotlist.values()
                )
                weakest = min(victims, key=lambda e: (e.score, e.entered_mono))
                del self._hotlist[weakest.symbol]
            entry = AutoHotlistEntry(
                symbol=sym,
                entered_mono=now_m,
                entered_at_iso=now_iso,
            )
            self._hotlist[sym] = entry

        entry.reasons = reasons
        entry.score = score
        entry.perp_count = len(snap.perps)
        entry.max_index_gap_pct = round(max_idx_gap, 2)
        entry.max_abs_prem_pct = round(max_abs_prem, 2)
        entry.max_spot_dev_pct = round(max_spot_dev, 2)
        entry.isolated_spot_exchanges = iso_exs
        entry.promoted_until_mono = max(entry.promoted_until_mono, now_m + HOTLIST_PROMOTE_PROTECT_SECONDS)
        entry.clear_since_mono = None
        if sym in all_idx_devs:
            entry.last_idx_dev_by_ex = dict(all_idx_devs[sym])
        if last_event is not None:
            entry.last_event_summary = last_event
        for ex, info in fetched.items():
            if info.weights:
                entry.latest_constituents[ex] = dict(info.weights)
                entry.latest_constituents_mono[ex] = now_m
                # 仅对首次留底或本次单飞显式提交的触发所更新 comp_ref 并清待确认；兄弟所与隐式跳变严禁静默覆写基线吞改表
                if ex not in entry.comp_ref or ex in commit_exchanges:
                    entry.comp_ref[ex] = dict(info.weights)
                    entry.comp_pending_diff.pop(ex, None)
                    if info.pair_sig:
                        entry.pair_sig_ref[ex] = info.pair_sig
            elif info.pair_sig and (ex not in entry.pair_sig_ref or ex in commit_exchanges):
                entry.pair_sig_ref[ex] = info.pair_sig
        if entry.comp_pending_diff:
            target_poll = now_m + HOTLIST_COMP_RECHECK_SECONDS
            entry.next_comp_poll_mono = (
                min(entry.next_comp_poll_mono, target_poll)
                if entry.next_comp_poll_mono > now_m
                else target_poll
            )
        else:
            entry.next_comp_poll_mono = now_m + HOTLIST_COMP_POLL_INTERVAL_SECONDS
        self._hotlist_entry_streak.pop(sym, None)

    def evaluate_singleflight_result(
        self,
        cand: StepJumpCandidate,
        snap: RadarSymbolSnapshot,
        fetched: dict[str, FetchedComponentInfo],
        *,
        idx_devs: dict[str, float],
        now_dt: datetime,
        now_m: float,
        manual_comp_ref: dict[str, dict[str, float]] | None = None,
        is_manual_active: bool = False,
        on_manual_commit: Callable[[str, str, dict[str, float]], None] | None = None,
    ) -> RadarAlertPlan | None:
        """评估单飞实锤结果：REST 实时 index_price 杀滞后 -> 成分对比分级 -> 方向判别 -> 生成告警计划。"""
        sym = cand.symbol
        ex = cand.exchange
        tr = self._get_or_create_track(sym, ex, now_m)
        e_q = snap.perps.get(ex)
        if e_q is None:
            return None

        jump_info = fetched.get(ex)
        live_idx_norm: float | None = None
        if jump_info is not None and jump_info.raw_index_price is not None:
            cand_live = normalize_rest_index_price(
                jump_info.raw_index_price,
                raw_symbol=e_q.raw_symbol,
                symbol=e_q.symbol,
                symbol_alias_original_symbol=e_q.alias_original_symbol,
                symbol_alias_price_multiplier=e_q.alias_price_multiplier,
                fx_rate=e_q.fx_rate,
            )
            snap_ref = e_q.index if (e_q.index is not None and e_q.index > 0) else e_q.mid
            if is_rest_index_sane(cand_live, snap_ref):
                live_idx_norm = cand_live
            else:
                logger.warning(
                    "arb_sentinel_radar ignored out-of-scale REST index on %s %s (live=%s, snap_ref=%s)",
                    sym,
                    ex,
                    cand_live,
                    snap_ref,
                )

        # 用实时 REST index_price 与同行最新指数（优先同行 REST，其次快照）复核 live_idx_dev
        peer_live_vals: list[float] = []
        for pex, pq in snap.perps.items():
            if pex == ex:
                continue
            p_info = fetched.get(pex)
            p_live = (
                normalize_rest_index_price(
                    p_info.raw_index_price,
                    raw_symbol=pq.raw_symbol,
                    symbol=pq.symbol,
                    symbol_alias_original_symbol=pq.alias_original_symbol,
                    symbol_alias_price_multiplier=pq.alias_price_multiplier,
                    fx_rate=pq.fx_rate,
                )
                if (p_info is not None and p_info.raw_index_price is not None)
                else None
            )
            p_ref = pq.index if (pq.index is not None and pq.index > 0) else pq.mid
            if p_live is not None and is_rest_index_sane(p_live, p_ref):
                peer_live_vals.append(p_live)
            elif pq.index is not None and pq.index > 0:
                peer_live_vals.append(pq.index)

        effective_post_idx_dev = cand.post_idx_dev
        effective_delta_idx = cand.delta_idx
        rest_confirmed_idx = False
        if live_idx_norm is not None and peer_live_vals:
            live_peer_med = statistics.median(peer_live_vals)
            if live_peer_med > 0:
                effective_post_idx_dev = (live_idx_norm - live_peer_med) / live_peer_med * 100.0
                effective_delta_idx = effective_post_idx_dev - cand.base_idx_dev
                rest_confirmed_idx = True

        # 门禁 3：物理上限熔断，彻底拦住跨资产撞名/倍率异常（如 +4769368% / -1246%）反复破冷却刷屏
        if (
            not isfinite(effective_delta_idx)
            or not isfinite(effective_post_idx_dev)
            or abs(effective_delta_idx) > RADAR_MAX_SANE_DEV_PCT
            or abs(effective_post_idx_dev) > RADAR_MAX_SANE_DEV_PCT
        ):
            tr.verify_cooldown_until = now_m + RADAR_VERIFY_REJECT_COOLDOWN_SECONDS
            tr.step_streak = 0
            logger.warning(
                "arb_sentinel_radar blocked abnormal index jump on %s %s (delta=%+.2f%%, post=%+.2f%%)",
                sym,
                ex,
                effective_delta_idx,
                effective_post_idx_dev,
            )
            return None

        # 查找内存历史成分基线（优先手动哨兵，其次自动热池）
        hot_entry = self._hotlist.get(sym)
        prev_weights: dict[str, float] | None = None
        prev_pair_sig: frozenset[tuple[str, str]] | None = None
        if manual_comp_ref is not None and ex in manual_comp_ref:
            prev_weights = manual_comp_ref[ex]
        elif hot_entry is not None and ex in hot_entry.comp_ref:
            prev_weights = hot_entry.comp_ref[ex]
            prev_pair_sig = hot_entry.pair_sig_ref.get(ex)

        curr_weights = jump_info.weights if jump_info is not None else {}
        curr_pair_sig = jump_info.pair_sig if jump_info is not None else frozenset()
        diffs: list[str] = []
        touched_sources: set[str] = set()
        pair_sig_changed = False
        if prev_weights is not None and curr_weights:
            diffs, touched_sources = diff_constituent_maps(prev_weights, curr_weights)
        if prev_pair_sig is not None and curr_pair_sig and prev_pair_sig != curr_pair_sig:
            pair_sig_changed = True

        # P0-2 / OKX 缓存滞后终极杀手：REST 实时指数已归位且无成分变更 -> 否决为滞后毛刺
        min_live_delta = RADAR_STEP_JUMP_PCT * RADAR_LIVE_VERIFY_MIN_RATIO
        if rest_confirmed_idx and abs(effective_delta_idx) < min_live_delta and not diffs and not pair_sig_changed:
            tr.verify_cooldown_until = now_m + RADAR_VERIFY_REJECT_COOLDOWN_SECONDS
            tr.step_streak = 0
            logger.debug(
                "arb_sentinel_radar rejected stale lag on %s %s (snap_delta=%+.2f%%, rest_delta=%+.2f%%)",
                sym,
                ex,
                cand.delta_idx,
                effective_delta_idx,
            )
            return None

        # 确定实锤分级与描述（先算结构实锤 base_is_p0，再结合方向 verdict 与 p0_mode 统一决策最终级别）
        peer_weights_list = [
            info.weights for pex, info in fetched.items() if pex != ex and info.weights
        ]
        ex_name = _ex_label(ex)
        ex_short = _ex_short(ex)
        comp_kv = ""
        comp_detail = ""
        base_is_p0 = True
        code = f"RADAR_STEP_{ex.upper()}"

        if prev_weights is not None and (diffs or pair_sig_changed):
            # 1) 精确改表实锤
            diff_str = ", ".join(diffs[:4]) if diffs else "成分交易对变更"
            comp_kv = f"改表({diff_str})"
            comp_detail = (
                f"成分实锤变更：旧[{_fmt_top_weights(prev_weights)}] → 新[{_fmt_top_weights(curr_weights)}]"
                f"（{diff_str}）。"
            )
        else:
            cold_anom, anom_reason = has_cold_constituent_anomaly(curr_weights, peer_weights_list)
            if prev_weights is None and cold_anom:
                # 2) 冷币结构异常实锤
                peer_ref_str = " | ".join(
                    f"{_ex_short(pex)}({_fmt_top_weights(info.weights, 2)})"
                    for pex, info in sorted(fetched.items())
                    if pex != ex and info.weights
                )
                comp_kv = f"异常:{_fmt_top_weights(curr_weights, 2)}"
                comp_detail = (
                    f"冷币实锤结构异常（{anom_reason}）：{ex_short}[{_fmt_top_weights(curr_weights)}]"
                    + (f" vs 外所参考 {peer_ref_str}" if peer_ref_str else "")
                    + "。"
                )
            else:
                # 3) 疑似隐式剔除/单源异动（>=5% 具备 P0 资格，2.5%~5% 仅 P1）
                if abs(effective_delta_idx) < RADAR_IMPLICIT_P0_JUMP_PCT:
                    base_is_p0 = False
                comp_kv = f"疑似隐式({_fmt_top_weights(curr_weights, 2)})" if curr_weights else "待核成分(REST无返回)"
                comp_detail = (
                    f"指数实时跳变确认，静态成分暂未见显式变更（疑似隐式剔除/单源异动），"
                    f"现成分 {ex_short}[{_fmt_top_weights(curr_weights)}]。"
                )

        dropped_iso = bool(
            hot_entry is not None
            and any(s in hot_entry.isolated_spot_exchanges for s in touched_sources)
            and prev_weights is not None
            and any(curr_weights.get(s, 0.0) < prev_weights.get(s, 0.0) for s in hot_entry.isolated_spot_exchanges)
        )
        effective_idx_devs = dict(idx_devs)
        effective_idx_devs[ex] = effective_post_idx_dev
        override_prem: float | None = None
        if live_idx_norm is not None and live_idx_norm > 0 and e_q.index is not None and e_q.index > 0:
            if abs(live_idx_norm - e_q.index) / e_q.index * 100.0 >= 0.5:
                ref_px = e_q.mark if (e_q.mark is not None and e_q.mark > 0) else e_q.mid
                override_prem = (ref_px - live_idx_norm) / live_idx_norm * 100.0
        eff_prem_disp = override_prem if override_prem is not None else e_q.prem_pct
        verdict = classify_index_change_direction(
            jump_ex=ex,
            snap=snap,
            idx_devs=effective_idx_devs,
            pre_idx_dev=cand.base_idx_dev,
            post_idx_dev=effective_post_idx_dev,
            delta_idx=effective_delta_idx,
            pre_perp_dev=cand.base_perp_dev,
            post_perp_dev=cand.post_perp_dev,
            dropped_isolated_spot=dropped_iso,
            override_prem_pct=override_prem,
        )

        stop_loss_reversal = self._is_active_p0_ignition_reversal(
            tr,
            now_m,
            delta_idx=effective_delta_idx,
            verdict_regime=verdict.regime,
        )
        # 起爆后 30m 内的突发撤表止损即使属于隐式跳变 (<5%) 也保留 P0 强提醒止损资格
        final_is_p0 = self._resolve_final_p0(
            base_is_p0 or stop_loss_reversal,
            verdict=verdict,
            stop_loss_reversal=stop_loss_reversal,
        )
        priority = "critical" if final_is_p0 else "high"
        kind = "arb_sentinel" if final_is_p0 else "price_watch"
        level = "urgent" if final_is_p0 else "normal"
        p_tag = "P0 改表雷达" if final_is_p0 else "P1 指数跳变"
        title = (
            f"{verdict.badge}【{p_tag}】[{sym}] {ex_name} 指数骤变 {effective_delta_idx:+.1f}%"
            f"（偏离 {effective_post_idx_dev:+.1f}%）"
        )
        idx_px_disp = live_idx_norm if live_idx_norm is not None else e_q.index
        detail = (
            f"{ex_name} 指数相对外所中位由 {cand.base_idx_dev:+.2f}% 骤变至 {effective_post_idx_dev:+.2f}%"
            f"（Δ={effective_delta_idx:+.2f}%，现指数 {_fmt_px(idx_px_disp)}，实时溢价 {_fmt_pct(eff_prem_disp)}）。"
            f"{comp_detail}"
        )
        custom_kvs = (
            ("跳变指数", f"{ex_short} Δ{effective_delta_idx:+.1f}% → 偏{effective_post_idx_dev:+.1f}%"),
            ("实时溢价", f"{ex_short} {_fmt_pct(eff_prem_disp)} / 盘差 {cand.post_perp_dev:+.2f}%"),
            ("成分异动", comp_kv),
            ("建议路线", verdict.route_kv),
        )
        all_idx_devs_map = {sym: effective_idx_devs}
        event_summary = {
            "regime": verdict.regime,
            "badge": verdict.badge,
            "exchange": ex,
            "delta_idx_pct": round(effective_delta_idx, 2),
            "title": title,
            "sent_at": _as_utc(now_dt).isoformat(),
        }

        has_explicit_comp_diff = bool(prev_weights is not None and (diffs or pair_sig_changed))

        def _commit() -> None:
            tr.alert_cooldown_until = now_m + RADAR_ALERT_COOLDOWN_SECONDS
            tr.last_alert_mono = now_m
            tr.last_alert_delta_sign = (
                1 if effective_delta_idx > 0 else (-1 if effective_delta_idx < 0 else 0)
            )
            tr.step_streak = 0
            if final_is_p0 and verdict.regime in ("IGNITION_UP", "IGNITION_DOWN"):
                tr.last_p0_ignition_mono = now_m
                tr.last_p0_ignition_sign = 1 if verdict.regime == "IGNITION_UP" else -1
            elif final_is_p0 and stop_loss_reversal:
                tr.last_p0_ignition_mono = 0.0
                tr.last_p0_ignition_sign = 0
            # P0 解耦：仅发生显式成分变更且雷达实际发出 P0 时才写入 45s 成分冷却与同步手动哨兵 S1，
            # 绝不让隐式跳变或降级 P1 压制后续真改表或吞掉手动 S1 P0
            if has_explicit_comp_diff and final_is_p0:
                tr.comp_alert_cooldown_until = now_m + RADAR_COMP_ALERT_COOLDOWN_SECONDS
            if is_manual_active:
                if has_explicit_comp_diff and final_is_p0 and on_manual_commit is not None and curr_weights:
                    on_manual_commit(sym, ex, dict(curr_weights))
            else:
                self.promote_to_hotlist(
                    sym,
                    snap,
                    fetched=fetched,
                    now_dt=now_dt,
                    now_m=now_m,
                    all_idx_devs=all_idx_devs_map,
                    last_event=event_summary,
                    commit_exchanges=frozenset({ex}) if has_explicit_comp_diff else frozenset(),
                )
            self._recent_alerts.append(
                RadarAlertRecord(
                    symbol=sym,
                    exchange=ex,
                    regime=verdict.regime,
                    code=code,
                    level=level,
                    title=title,
                    sent_at=_as_utc(now_dt).isoformat(),
                    delivered=True,
                )
            )

        return RadarAlertPlan(
            symbol=sym,
            exchange=ex,
            code=code,
            title=title,
            priority=priority,
            detail=detail,
            action=verdict.action,
            kind=kind,
            level=level,
            custom_kvs=custom_kvs,
            regime=verdict.regime,
            commit=_commit,
        )

    def evaluate_hotlist_poll_result(
        self,
        sym: str,
        snap: RadarSymbolSnapshot,
        fetched: dict[str, FetchedComponentInfo],
        *,
        idx_devs: dict[str, float],
        now_dt: datetime,
        now_m: float,
    ) -> list[RadarAlertPlan]:
        """评估自动热池 30s 错峰成分轮询结果：首次纯内存留底，后续检出改表直接输出旧→新成分与方向指引。"""
        entry = self._hotlist.get(sym)
        if entry is None:
            return []
        entry.next_comp_poll_mono = now_m + HOTLIST_COMP_POLL_INTERVAL_SECONDS
        for stale_ex in [
            k for k, tup in entry.comp_pending_diff.items()
            if (now_m - tup[2]) > HOTLIST_COMP_PENDING_TTL_SECONDS
        ]:
            entry.comp_pending_diff.pop(stale_ex, None)
        if not fetched:
            if entry.comp_pending_diff:
                entry.next_comp_poll_mono = min(entry.next_comp_poll_mono, now_m + HOTLIST_COMP_RECHECK_SECONDS)
            return []

        plans: list[RadarAlertPlan] = []
        planned_exchanges: set[str] = set()
        cooldown_blocked_until: list[float] = []
        now_ts_u = _as_utc(now_dt).timestamp()
        for ex, info in fetched.items():
            if not info.weights:
                continue
            entry.latest_constituents[ex] = dict(info.weights)
            entry.latest_constituents_mono[ex] = now_m
            prev_weights = entry.comp_ref.get(ex)
            prev_pair_sig = entry.pair_sig_ref.get(ex)
            if prev_weights is None:
                entry.comp_ref[ex] = dict(info.weights)
                entry.comp_pending_diff.pop(ex, None)
                entry.pair_sig_ref[ex] = info.pair_sig
                continue

            diffs, touched_sources = diff_constituent_maps(prev_weights, info.weights)
            pair_sig_changed = bool(prev_pair_sig and info.pair_sig and prev_pair_sig != info.pair_sig)
            if not diffs and not pair_sig_changed:
                entry.comp_pending_diff.pop(ex, None)
                continue

            tr = self._get_or_create_track(sym, ex, now_m)
            debounce_sig = extract_comp_debounce_signature(
                prev_weights,
                info.weights,
                weight_drop_pct=RADAR_WEIGHT_DIFF_THRESHOLD_PCT,
                pair_sig_changed=pair_sig_changed,
            )
            pending = entry.comp_pending_diff.get(ex)
            if (
                pending is not None
                and (now_m - pending[2]) <= HOTLIST_COMP_PENDING_TTL_SECONDS
                and bool(pending[0] & debounce_sig)
            ):
                streak = pending[1] + 1
                first_seen_m = pending[2]
                frozen_pre_idx_dev = pending[3]
                frozen_pre_perp_dev = pending[4]
            else:
                streak = 1
                first_seen_m = now_m
                # P1-3：首拍冻结改表前基线，防止第 2 轮确认时 15~65s 滑窗被跳变后指数覆写导致 delta_idx 归零
                frozen_pre_idx_dev = entry.last_idx_dev_by_ex.get(ex, 0.0)
                frozen_pre_perp_dev = entry.last_perp_dev_by_ex.get(ex, 0.0)
                if tr.samples:
                    base_samples = [
                        s
                        for s in tr.samples
                        if RADAR_BASE_MIN_AGE_SECONDS <= (now_ts_u - s[0]) <= RADAR_BASE_MAX_AGE_SECONDS
                    ]
                    if base_samples:
                        frozen_pre_idx_dev = statistics.median(s[1] for s in base_samples)
                        frozen_pre_perp_dev = statistics.median(s[2] for s in base_samples)
            entry.comp_pending_diff[ex] = (
                debounce_sig,
                streak,
                first_seen_m,
                frozen_pre_idx_dev,
                frozen_pre_perp_dev,
            )
            if streak < HOTLIST_COMP_CONFIRM_POLLS:
                continue

            # P0 修复：显式改表使用独立 45s comp_alert_cooldown_until（不被 300s 隐式跳变冷却压制），且冷却拦截时严禁覆写 comp_ref 吞告警
            if now_m < tr.comp_alert_cooldown_until:
                cooldown_blocked_until.append(tr.comp_alert_cooldown_until + 0.5)
                continue

            e_q = snap.perps.get(ex)
            pre_idx_dev = frozen_pre_idx_dev
            pre_perp_dev = frozen_pre_perp_dev

            post_idx_dev = idx_devs.get(ex, pre_idx_dev)
            if e_q is not None and info.raw_index_price is not None:
                live_norm = normalize_rest_index_price(
                    info.raw_index_price,
                    raw_symbol=e_q.raw_symbol,
                    symbol=e_q.symbol,
                    symbol_alias_original_symbol=e_q.alias_original_symbol,
                    symbol_alias_price_multiplier=e_q.alias_price_multiplier,
                    fx_rate=e_q.fx_rate,
                )
                snap_ref = e_q.index if (e_q.index is not None and e_q.index > 0) else e_q.mid
                if live_norm is not None and not is_rest_index_sane(live_norm, snap_ref):
                    logger.warning(
                        "arb_sentinel_radar hotlist ignored out-of-scale REST index on %s %s (live=%s, snap_ref=%s)",
                        sym,
                        ex,
                        live_norm,
                        snap_ref,
                    )
                    live_norm = None
                peer_indices = [
                    pq.index for pex, pq in snap.perps.items() if pex != ex and pq.index is not None and pq.index > 0
                ]
                if live_norm is not None and peer_indices:
                    p_med = statistics.median(peer_indices)
                    if p_med > 0:
                        post_idx_dev = (live_norm - p_med) / p_med * 100.0
            delta_idx = post_idx_dev - pre_idx_dev
            if (
                not isfinite(delta_idx)
                or not isfinite(post_idx_dev)
                or abs(delta_idx) > RADAR_MAX_SANE_DEV_PCT
                or abs(post_idx_dev) > RADAR_MAX_SANE_DEV_PCT
            ):
                entry.comp_pending_diff.pop(ex, None)
                tr.verify_cooldown_until = now_m + RADAR_VERIFY_REJECT_COOLDOWN_SECONDS
                logger.warning(
                    "arb_sentinel_radar hotlist blocked abnormal jump on %s %s (delta=%+.2f%%, post=%+.2f%%)",
                    sym,
                    ex,
                    delta_idx,
                    post_idx_dev,
                )
                continue

            peer_mids = [pq.mid for pex, pq in snap.perps.items() if pex != ex and pq.mid > 0]
            post_perp_dev = (
                ((e_q.mid - statistics.median(peer_mids)) / statistics.median(peer_mids) * 100.0)
                if (e_q is not None and peer_mids)
                else pre_perp_dev
            )

            involves_deriv = any(s.endswith("_future") for s in touched_sources) or any(
                s.endswith("_future") for s in info.weights
            )
            involves_iso = bool(touched_sources & entry.isolated_spot_exchanges)
            has_dislocation = (
                abs(delta_idx) >= RADAR_HOTLIST_DISLOCATION_P0_PCT
                or abs(post_idx_dev) >= RADAR_HOTLIST_DISLOCATION_P0_PCT
                or abs(post_perp_dev) >= RADAR_HOTLIST_DISLOCATION_P0_PCT
            )
            # 剔除裸 single_dom（如 binancealpha 占 80%+ 权重微调）无偏离单独升 P0 的刷屏漏洞
            is_material_p0 = has_dislocation or involves_deriv or involves_iso
            dropped_iso = bool(
                any(
                    info.weights.get(s, 0.0) < prev_weights.get(s, 0.0)
                    for s in entry.isolated_spot_exchanges
                )
            )
            eff_idx_devs = dict(idx_devs)
            eff_idx_devs[ex] = post_idx_dev
            verdict = classify_index_change_direction(
                jump_ex=ex,
                snap=snap,
                idx_devs=eff_idx_devs,
                pre_idx_dev=pre_idx_dev,
                post_idx_dev=post_idx_dev,
                delta_idx=delta_idx,
                pre_perp_dev=pre_perp_dev,
                post_perp_dev=post_perp_dev,
                dropped_isolated_spot=dropped_iso,
            )

            stop_loss_reversal = self._is_active_p0_ignition_reversal(
                tr,
                now_m,
                delta_idx=delta_idx,
                verdict_regime=verdict.regime,
            )
            final_is_p0 = self._resolve_final_p0(
                is_material_p0 or stop_loss_reversal,
                verdict=verdict,
                stop_loss_reversal=stop_loss_reversal,
            )
            # P1-3：P1 成分微调走独立 300s 冷却（不阻塞 45s 后的真 P0 改表），冷却期不覆写 comp_ref
            if not final_is_p0 and now_m < tr.p1_comp_cooldown_until:
                cooldown_blocked_until.append(tr.p1_comp_cooldown_until + 0.5)
                continue

            ex_name = _ex_label(ex)
            ex_short = _ex_short(ex)
            diff_str = ", ".join(diffs[:4]) if diffs else "成分交易对切换"
            priority = "critical" if final_is_p0 else "high"
            kind = "arb_sentinel" if final_is_p0 else "price_watch"
            level = "urgent" if final_is_p0 else "normal"
            code = f"HOTLIST_COMP_{ex.upper()}"
            p_tag = "P0 热池改表" if final_is_p0 else "P1 成分微调"
            title = f"{verdict.badge}【{p_tag}】[{sym}] {ex_name} 指数改表：{diff_str}"
            detail = (
                f"自动热池留底实锤：{ex_name} 旧成分[{_fmt_top_weights(prev_weights)}] → "
                f"新成分[{_fmt_top_weights(info.weights)}]（{diff_str}）；"
                f"指数跳变 Δ={delta_idx:+.2f}%（现偏离同行 {post_idx_dev:+.2f}%，溢价 {_fmt_pct(e_q.prem_pct if e_q else None)}）。"
            )
            custom_kvs = (
                ("跳变指数", f"{ex_short} Δ{delta_idx:+.1f}% → 偏{post_idx_dev:+.1f}%"),
                ("实时溢价", f"{ex_short} {_fmt_pct(e_q.prem_pct if e_q else None)} / 盘差 {post_perp_dev:+.2f}%"),
                ("成分异动", diff_str),
                ("建议路线", verdict.route_kv),
            )
            event_summary = {
                "regime": verdict.regime,
                "badge": verdict.badge,
                "exchange": ex,
                "delta_idx_pct": round(delta_idx, 2),
                "title": title,
                "sent_at": _as_utc(now_dt).isoformat(),
            }

            def _commit_hotlist(
                _entry: AutoHotlistEntry = entry,
                _ex: str = ex,
                _w: dict[str, float] = dict(info.weights),
                _ps: frozenset[tuple[str, str]] = info.pair_sig,
                _tr: RadarVenueTrack = tr,
                _t_m: float = now_m,
                _ev_sum: dict[str, Any] = event_summary,
                _code: str = code,
                _lvl: str = level,
                _title: str = title,
                _reg: str = verdict.regime,
                _sent_iso: str = _as_utc(now_dt).isoformat(),
                _is_p0: bool = final_is_p0,
                _is_sl: bool = stop_loss_reversal,
                _d_idx: float = delta_idx,
            ) -> None:
                _entry.comp_ref[_ex] = _w
                _entry.comp_pending_diff.pop(_ex, None)
                _entry.pair_sig_ref[_ex] = _ps
                _entry.promoted_until_mono = max(_entry.promoted_until_mono, _t_m + HOTLIST_PROMOTE_PROTECT_SECONDS)
                _entry.clear_since_mono = None
                _entry.last_event_summary = _ev_sum
                if _is_p0:
                    _tr.comp_alert_cooldown_until = _t_m + RADAR_COMP_ALERT_COOLDOWN_SECONDS
                    _tr.last_alert_mono = _t_m
                    if _d_idx != 0:
                        _tr.last_alert_delta_sign = 1 if _d_idx > 0 else -1
                    if _reg in ("IGNITION_UP", "IGNITION_DOWN"):
                        _tr.last_p0_ignition_mono = _t_m
                        _tr.last_p0_ignition_sign = 1 if _reg == "IGNITION_UP" else -1
                    elif _is_sl:
                        _tr.last_p0_ignition_mono = 0.0
                        _tr.last_p0_ignition_sign = 0
                else:
                    # 仅写热池 P1 独立 300s 冷却，绝不覆写 last_alert_mono/last_alert_delta_sign 干扰起爆撤表破冷却
                    _tr.p1_comp_cooldown_until = _t_m + RADAR_P1_COMP_COOLDOWN_SECONDS
                self._recent_alerts.append(
                    RadarAlertRecord(
                        symbol=_entry.symbol,
                        exchange=_ex,
                        regime=_reg,
                        code=_code,
                        level=_lvl,
                        title=_title,
                        sent_at=_sent_iso,
                        delivered=True,
                    )
                )

            planned_exchanges.add(ex)
            plans.append(
                RadarAlertPlan(
                    symbol=sym,
                    exchange=ex,
                    code=code,
                    title=title,
                    priority=priority,
                    detail=detail,
                    action=verdict.action,
                    kind=kind,
                    level=level,
                    custom_kvs=custom_kvs,
                    regime=verdict.regime,
                    commit=_commit_hotlist,
                )
            )

        # 统一尾部重调度：未达 2 轮确认或本拍超时缺席的待复核交易所保持 10s 快速复核；冷却拦截按到期点复核
        has_fast_recheck = any(
            pend_ex not in planned_exchanges
            and (tup[1] < HOTLIST_COMP_CONFIRM_POLLS or pend_ex not in fetched)
            for pend_ex, tup in entry.comp_pending_diff.items()
        )
        if has_fast_recheck:
            entry.next_comp_poll_mono = min(
                entry.next_comp_poll_mono, now_m + HOTLIST_COMP_RECHECK_SECONDS
            )
        elif cooldown_blocked_until:
            entry.next_comp_poll_mono = min(
                entry.next_comp_poll_mono,
                max(now_m + HOTLIST_COMP_RECHECK_SECONDS, min(cooldown_blocked_until)),
            )

        return plans

    def serialize_status(self, *, now_m: float) -> dict[str, Any]:
        """供 GET /api/triage/sentinels 附带只读 radar 运行态。"""
        storm_paused = sorted(
            ex for ex, st in self._exchange_storm.items() if now_m < st.paused_until
        )
        hotlist_sorted = sorted(
            self._hotlist.values(),
            key=lambda e: (-e.score, e.entered_mono, e.symbol),
        )
        return {
            "enabled": self.enabled,
            "p0_mode": self.p0_mode,
            "tracked_symbol_count": self._tracked_symbol_count,
            "hotlist_max": MAX_AUTO_HOTLIST_SYMBOLS,
            "last_scan_at": self._last_scan_at.isoformat() if self._last_scan_at else None,
            "storm_paused_exchanges": storm_paused,
            "hotlist": [
                {
                    "symbol": e.symbol,
                    "reasons": list(e.reasons),
                    "score": e.score,
                    "entered_at": e.entered_at_iso,
                    "promoted_by_radar": now_m < e.promoted_until_mono,
                    "perp_count": e.perp_count,
                    "max_index_gap_pct": e.max_index_gap_pct,
                    "max_abs_prem_pct": e.max_abs_prem_pct,
                    "max_spot_dev_pct": e.max_spot_dev_pct,
                    "constituents_ready_count": len(e.comp_ref),
                    "constituents": {ex: dict(w) for ex, w in e.latest_constituents.items()},
                    "last_event": dict(e.last_event_summary) if e.last_event_summary else None,
                }
                for e in hotlist_sorted
            ],
            "recent_alerts": [
                {
                    "symbol": r.symbol,
                    "exchange": r.exchange,
                    "regime": r.regime,
                    "code": r.code,
                    "level": r.level,
                    "title": r.title,
                    "sent_at": r.sent_at,
                    "delivered": r.delivered,
                }
                for r in reversed(self._recent_alerts)
            ],
        }

"""taoli1 原生「跨所变盘哨兵（Arb Sentinel）」常驻服务与 6 路状态机。

硬边界：
- 零额外 Hyperliquid /info 权重：永续/现货行情、费率、周期 100% 复用 SnapshotStore；
- 零新增 httpx.AsyncClient / 零 SQLite Schema 迁移 / 零改动 pingdeck-taoli1-bridge；
- 0 启用哨兵时后台循环 0 拷贝纯睡眠；单拍网络 await 与 sleep 前显式释放 all_markets；
- 25s 高频 5 所指数成分纯内存态维护，绝不回写 index_component_monitor / radar.db。
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
import logging
from math import isfinite
import statistics
import time
from typing import Any

import httpx

from app.db.repositories import SettingsRepository
from app.models.arb_sentinel import (
    ArbSentinelConfig,
    ArbSentinelWatchItem,
    ArbSentinelWatchStore,
    MAX_ARB_SENTINEL_SYMBOLS,
    RadarP0Mode,
    extract_multiplier_base,
    normalize_constituent_source_key,
    normalize_sentinel_symbol,
)
from app.models.index_component import IndexComponent
from app.models.market import MarketSnapshot, MarketType
from app.runtime.supervisor import beat
from app.services.arb_sentinel_radar import (
    ArbSentinelRadarEngine,
    CONSTITUENT_SOURCE_ALIASES as _CONSTITUENT_SOURCE_ALIASES,
    FetchedComponentInfo,
    RADAR_CEX_EXCHANGES,
    RADAR_MANUAL_S1_MUTEX_SECONDS,
    RADAR_MAX_CROSS_VENUE_PRICE_RATIO,
    RADAR_MAX_SPOT_PERP_PRICE_RATIO,
    RADAR_POLL_INTERVAL_SECONDS,
    RADAR_SINGLEFLIGHT_TIMEOUT_SECONDS,
    RadarAlertPlan,
    RadarSymbolSnapshot,
    extract_active_triage_mutes,
    extract_active_triage_symbol_mutes,
    extract_comp_debounce_signature,
    extract_constituent_pair_signature,
    extract_radar_market_snapshots,
    is_price_ratio_sane,
    is_radar_eligible_crypto_market,
    is_spot_price_sane,
    normalize_constituent_source,
    normalize_constituent_weights,
    prepare_component_query_market,
    select_price_consistent_futures,
)
from app.services.pair_validation import same_asset_eligible
from app.services.snapshot_store import SnapshotStore
from app.services.trade_availability import TRIAGE_TRANSFER_EXCHANGES

logger = logging.getLogger(__name__)

SENTINEL_TASK_NAME = "arb-sentinel-loop"
SENTINEL_EXCHANGES: tuple[str, ...] = ("binance", "bybit", "okx", "gate", "bitget", "hyperliquid")
SENTINEL_SPOT_EXCHANGES: tuple[str, ...] = ("binance", "bybit", "okx", "gate", "bitget")
_SENTINEL_EXCHANGE_SET = frozenset(SENTINEL_EXCHANGES)
_SENTINEL_SPOT_SET = frozenset(SENTINEL_SPOT_EXCHANGES)
_EXCHANGE_PRIORITY = {ex: idx for idx, ex in enumerate(SENTINEL_EXCHANGES)}

EXCHANGE_DISPLAY: dict[str, str] = {
    "binance": "Binance",
    "bybit": "Bybit",
    "okx": "OKX",
    "gate": "Gate",
    "bitget": "Bitget",
    "hyperliquid": "HL",
}
EXCHANGE_SHORT: dict[str, str] = {
    "binance": "BN",
    "bybit": "Bybit",
    "okx": "OKX",
    "gate": "Gate",
    "bitget": "Bitget",
    "hyperliquid": "HL",
}

DEFAULT_POLL_INTERVAL_SECONDS = 8.0
IDLE_SLEEP_SECONDS = 15.0
SNAPSHOT_MAX_AGE_SECONDS = 30.0
COMP_POLL_INTERVAL_SECONDS = 25.0
S1_COMP_CONFIRM_POLLS = 2
S1_COMP_RECHECK_INTERVAL_SECONDS = 8.0
S1_COMP_PENDING_TTL_SECONDS = 90.0
COMP_PER_CALL_TIMEOUT_SECONDS = 3.0
COMP_CONCURRENCY = 5
COMP_NEGATIVE_CACHE_SECONDS = 1800.0
COMP_NEGATIVE_CACHE_MAX_ENTRIES = 512
DW_POLL_INTERVAL_SECONDS = 40.0
DW_CACHE_SECONDS = 35.0
DW_PER_EXCHANGE_TIMEOUT_SECONDS = 4.5
DW_CONCURRENCY = 2
MAX_DW_POLLS_PER_TICK = 3
S2_REARM_WINDOW_SECONDS = 900.0
S2_REARM_STREAK_REQUIRED = 6
S4_ISOLATED_ENTRY_PCT = 15.0
S4_ISOLATED_ENTRY_STREAK = 2
S4_ISOLATED_DISSOLVE_PCT = 4.0
S4_ISOLATED_DISSOLVE_STREAK = 10
S4_PERSISTED_SPOT_MISS_LIMIT = 15
S5_INTERVAL_CONFIRM_SECONDS = 8.0
MAX_ALERT_BODY_CHARS = 1800
MAX_ALERT_TITLE_CHARS = 160
MAX_KV_KEY_CHARS = 18
MAX_KV_VALUE_CHARS = 36
MAX_COMP_CHIPS = 12


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _ex_label(ex: str) -> str:
    return EXCHANGE_DISPLAY.get(ex.lower(), ex)


def _ex_short(ex: str) -> str:
    return EXCHANGE_SHORT.get(ex.lower(), ex)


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


def _dw_char(state: str | None) -> str:
    if state == "enabled":
        return "开"
    if state == "partial":
        return "部"
    if state == "disabled":
        return "停"
    return "?"


def _extract_http_status(exc: BaseException) -> int | None:
    """兼容直抛 httpx.HTTPStatusError 与 ExchangeRequestError 包装链的 HTTP 状态码提取。"""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, httpx.HTTPStatusError) and cur.response is not None:
            return cur.response.status_code
        code = getattr(cur, "status_code", None)
        if isinstance(code, int):
            return code
        nxt = getattr(cur, "error", None) or getattr(cur, "cause", None) or cur.__cause__ or cur.__context__
        cur = nxt if isinstance(nxt, BaseException) else None
    return None


@dataclass(slots=True)
class SentinelPerpQuote:
    exchange: str
    raw_symbol: str
    bid: float
    ask: float
    mark: float | None = None
    index: float | None = None
    prem_pct: float | None = None
    fr_pct: float | None = None
    interval_h: float | None = None
    constituents: dict[str, float] = field(default_factory=dict)

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def fr_per_hour_pct(self) -> float | None:
        if self.fr_pct is not None and self.interval_h and self.interval_h > 0:
            return self.fr_pct / self.interval_h
        return None


@dataclass(slots=True)
class SentinelDwVenue:
    exchange: str
    query_status: str  # "ok" | "no_spot" | "needs_key" | "auth_error" | "error"
    deposit_state: str  # "enabled" | "partial" | "disabled" | "unknown"
    withdraw_state: str  # "enabled" | "partial" | "disabled" | "unknown"
    has_spot_market: bool = False
    enabled_deposit_chains: int = 0
    enabled_withdraw_chains: int = 0
    total_chains: int = 0


@dataclass(slots=True)
class SentinelMarketView:
    symbol: str
    ts: float
    perps: dict[str, SentinelPerpQuote] = field(default_factory=dict)
    spots: dict[str, float] = field(default_factory=dict)  # exchange -> spot_mid (USDT only)
    dw_venues: dict[str, SentinelDwVenue] = field(default_factory=dict)  # exchange -> latest DW

    def perp_median_price(self) -> float | None:
        prices = [q.mid for q in self.perps.values() if isfinite(q.mid) and q.mid > 0]
        return statistics.median(prices) if prices else None

    def top_regression_pairs(self, limit: int = 3) -> list[tuple[str, str, float, float | None]]:
        """返回 (long_ex, short_ex, open_spread_pct, net_fr_per_h_pct) 按裸开价差降序。"""
        out: list[tuple[str, str, float, float | None]] = []
        exs = list(self.perps.values())
        for hi in exs:
            if hi.bid <= 0:
                continue
            for lo in exs:
                if hi.exchange == lo.exchange or lo.ask <= 0:
                    continue
                sp = (hi.bid - lo.ask) / lo.ask * 100.0
                if sp <= 0:
                    continue
                net_h: float | None = None
                if hi.fr_per_hour_pct is not None and lo.fr_per_hour_pct is not None:
                    net_h = hi.fr_per_hour_pct - lo.fr_per_hour_pct
                out.append((lo.exchange, hi.exchange, sp, net_h))
        out.sort(key=lambda x: x[2], reverse=True)
        return out[:limit]

    def best_pair_for_short(self, short_ex: str) -> tuple[str, str, float] | None:
        hi = self.perps.get(short_ex)
        if not hi or hi.bid <= 0:
            return None
        best: tuple[str, str, float] | None = None
        for lo in self.perps.values():
            if lo.exchange == short_ex or lo.ask <= 0:
                continue
            sp = (hi.bid - lo.ask) / lo.ask * 100.0
            if best is None or sp > best[2]:
                best = (lo.exchange, short_ex, sp)
        return best

    def best_funding_snipe_pair(self) -> tuple[str, str, float, float] | None:
        """寻找最优整点反开吃息对：(long_ex, short_ex, rev_open_cost_pct, net_receive_per_h_pct)。"""
        best: tuple[str, str, float, float] | None = None
        exs = list(self.perps.values())
        for long_q in exs:
            if (
                long_q.ask <= 0
                or long_q.fr_pct is None
                or long_q.interval_h != 1.0
                or long_q.fr_pct > -1.5
            ):
                continue
            for short_q in exs:
                if short_q.exchange == long_q.exchange or short_q.bid <= 0:
                    continue
                if short_q.fr_per_hour_pct is None:
                    continue
                # Fail-Closed：空腿缺失有效标记价或 mark > bid + 2% 一律剔除
                if (
                    short_q.mark is None
                    or short_q.mark <= 0
                    or (short_q.mark - short_q.bid) / short_q.bid * 100.0 > 2.0
                ):
                    continue
                # 要求两腿指数均有效且指数差 <= 15%
                if (
                    long_q.index is None
                    or short_q.index is None
                    or long_q.index <= 0
                    or short_q.index <= 0
                ):
                    continue
                idx_diff = abs(long_q.index - short_q.index) / short_q.index * 100.0
                if idx_diff > 15.0:
                    continue
                rev_cost = (long_q.ask - short_q.bid) / short_q.bid * 100.0
                net_recv_h = (-long_q.fr_per_hour_pct) + short_q.fr_per_hour_pct
                if net_recv_h < 0.8:
                    continue
                if best is None or (net_recv_h / max(rev_cost, 0.5)) > (best[3] / max(best[2], 0.5)):
                    best = (long_q.exchange, short_q.exchange, rev_cost, net_recv_h)
        return best


@dataclass(slots=True)
class SentinelAlertEvent:
    code: str
    title: str
    priority: str  # "critical" (P0) | "high" (P1)
    detail: str
    action: str
    kind: str  # "arb_sentinel" (P0) | "price_watch" (P1)
    level: str  # "urgent" (P0) | "normal" (P1)
    commit: Callable[[], None] | None = None
    custom_kvs: tuple[tuple[str, str], ...] = ()
    trigger_exchange: str | None = None


@dataclass(slots=True)
class SentinelAlertRecord:
    code: str
    level: str
    title: str
    sent_at: str
    delivered: bool


@dataclass
class SymbolSentinelState:
    symbol: str
    initialized: bool = False
    pending_startup_alert: bool = False
    dw_polled_once: bool = False
    next_comp_poll_at: float = 0.0
    next_dw_poll_at: float = 0.0
    last_tick_at: datetime | None = None

    # 6 路状态机内存基线
    comp_ref: dict[str, dict[str, float]] = field(default_factory=dict)
    comp_ref_index: dict[str, float] = field(default_factory=dict)
    comp_ref_index_gap: dict[str, float] = field(default_factory=dict)
    comp_pending_diff: dict[str, tuple[frozenset[str], int, float]] = field(default_factory=dict)  # ex -> (debounce_sig, streak, first_seen_ts)
    latest_constituents: dict[str, dict[str, float]] = field(default_factory=dict)
    latest_constituents_mono: dict[str, float] = field(default_factory=dict)
    deep_prem_venues: set[str] = field(default_factory=set)
    prem_hist: dict[str, deque[tuple[float, float]]] = field(default_factory=dict)
    s2_rearm_until: dict[str, float] = field(default_factory=dict)
    s2_rearm_streak: dict[str, int] = field(default_factory=dict)

    dw_prev: dict[tuple[str, str], str] = field(default_factory=dict)  # (ex, "deposit"|"withdraw") -> "enabled"|"partial"|"disabled"
    latest_dw_venues: dict[str, SentinelDwVenue] = field(default_factory=dict)

    interval_ref: dict[str, float] = field(default_factory=dict)
    interval_pending: dict[str, tuple[float, float]] = field(default_factory=dict)  # ex -> (candidate_h, first_seen_ts)
    extreme_1h_venues: set[str] = field(default_factory=set)

    isolated_spots: dict[str, float] = field(default_factory=dict)
    pending_persisted_spots: dict[str, tuple[float, int]] = field(default_factory=dict)  # ex -> (base_px, miss_ticks)
    spot_iso_entry_streak: dict[str, int] = field(default_factory=dict)
    spot_dissolve_streak: dict[str, int] = field(default_factory=dict)
    spot_hist: dict[str, deque[tuple[float, float]]] = field(default_factory=dict)
    spot_warn_streak: dict[str, int] = field(default_factory=dict)
    spot_crash_streak: dict[str, int] = field(default_factory=dict)
    spot_squeeze_streak: dict[str, int] = field(default_factory=dict)

    top_spread_hist: deque[tuple[float, str, str, float]] = field(default_factory=lambda: deque(maxlen=60))
    last_fired: dict[str, float] = field(default_factory=dict)
    last_hour_snipe_bucket: str = ""

    # 供控制台 Drawer 只读渲染的轻量快照（不持有任何 MarketSnapshot）
    last_perps: list[dict[str, Any]] = field(default_factory=list)
    last_spots: dict[str, float] = field(default_factory=dict)
    last_perp_median: float | None = None
    last_top_pairs: list[dict[str, Any]] = field(default_factory=list)
    last_snipe_pair: dict[str, Any] | None = None
    recent_alerts: deque[SentinelAlertRecord] = field(default_factory=lambda: deque(maxlen=15))


def _canonical_base_for_market(m: MarketSnapshot) -> tuple[str, float]:
    raw_base = (m.base or "").strip().upper()
    if not raw_base:
        sym = (m.symbol or "").strip().upper()
        for q in ("USDT", "USDC"):
            if sym.endswith(q) and len(sym) > len(q):
                raw_base = sym[: -len(q)]
                break
        else:
            raw_base = sym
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


def extract_symbol_views_batch(
    all_markets: list[MarketSnapshot],
    target_symbols: set[str],
    *,
    now_dt: datetime,
    ignored_exchanges: set[str] | frozenset[str] = frozenset(),
) -> tuple[
    dict[str, SentinelMarketView],
    dict[str, MarketSnapshot | None],
    dict[str, dict[str, MarketSnapshot]],
]:
    """单遍扫描快照列表提取多币种跨所视图（严格防过期/串台/非USDT现货/USDC FX/倍率错配）。"""
    now_u = _as_utc(now_dt)
    now_ts = now_u.timestamp()
    by_sym_futures: dict[str, list[tuple[MarketSnapshot, float]]] = {s: [] for s in target_symbols}
    by_sym_spots: dict[str, list[tuple[MarketSnapshot, float]]] = {s: [] for s in target_symbols}

    for m in all_markets:
        ex = (m.exchange or "").strip().lower()
        if ex not in _SENTINEL_EXCHANGE_SET or ex in ignored_exchanges:
            continue
        if not is_radar_eligible_crypto_market(m):
            continue
        if ex == "hyperliquid" and (m.dex or "main").strip().lower() != "main":
            continue
        if not (isfinite(m.bid) and isfinite(m.ask) and m.bid > 0 and m.ask > 0):
            continue
        age_sec = (now_u - _as_utc(m.timestamp)).total_seconds()
        if age_sec > SNAPSHOT_MAX_AGE_SECONDS:
            continue

        canon_base, prefix_factor = _canonical_base_for_market(m)
        if canon_base not in target_symbols:
            continue

        quote_up = (m.quote or "").strip().upper()
        orig_quote_up = (m.original_quote_currency or quote_up).strip().upper()
        if m.market_type == MarketType.SPOT:
            if ex not in _SENTINEL_SPOT_SET or quote_up != "USDT" or orig_quote_up != "USDT":
                continue
            by_sym_spots[canon_base].append((m, prefix_factor))
        elif m.market_type == MarketType.FUTURE:
            if quote_up not in {"USDT", "USDC"}:
                continue
            by_sym_futures[canon_base].append((m, prefix_factor))

    views: dict[str, SentinelMarketView] = {}
    ref_markets: dict[str, MarketSnapshot | None] = {}
    comp_markets: dict[str, dict[str, MarketSnapshot]] = {}

    for sym in target_symbols:
        fut_cands = by_sym_futures[sym]
        spot_cands = by_sym_spots[sym]
        sym_usdt = f"{sym}USDT"

        # 复用跨所 1x 价格一致簇筛选（P1-1：防未核验美股 CATUSDT 与加密 1000CATUSDT 撞名污染 S2/S4/S6）
        ref_market, consistent_futs = select_price_consistent_futures(
            [(m, pf, 1.0) for m, pf in fut_cands],
            sym,
            min_exchanges=1,
            max_ratio=RADAR_MAX_CROSS_VENUE_PRICE_RATIO,
        )
        ref_markets[sym] = ref_market

        perps: dict[str, SentinelPerpQuote] = {}
        sym_comp_markets: dict[str, MarketSnapshot] = {}
        for ex, (m, pf, _) in consistent_futs.items():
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
            # 本所自身 prem_pct 保持同口径：优先原生 premium_index_pct，否则按原始币种 (mark - index) / index
            prem_pct: float | None = None
            if m.premium_index_pct is not None and isfinite(m.premium_index_pct):
                prem_pct = float(m.premium_index_pct)
            elif raw_mark is not None and raw_index is not None and raw_index > 0:
                prem_pct = (raw_mark - raw_index) / raw_index * 100.0

            orig_q = (m.original_quote_currency or m.quote or "").strip().upper()
            fx_rate = (
                float(m.quote_conversion_rate)
                if (
                    orig_q == "USDC"
                    and bool(m.quote_conversion_source)
                    and isfinite(m.quote_conversion_rate)
                    and 0.5 < m.quote_conversion_rate < 1.5
                )
                else 1.0
            )
            mark = (raw_mark * fx_rate) / price_div if raw_mark is not None else None
            index = (raw_index * fx_rate) / price_div if raw_index is not None else None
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
            perps[ex] = SentinelPerpQuote(
                exchange=ex,
                raw_symbol=m.raw_symbol,
                bid=bid,
                ask=ask,
                mark=mark,
                index=index,
                prem_pct=prem_pct,
                fr_pct=fr_pct,
                interval_h=iv_h,
            )
            if ex in _SENTINEL_SPOT_SET and orig_q != "USDC":
                sym_comp_markets[ex] = m

        perp_mids = [q.mid for q in perps.values() if isfinite(q.mid) and q.mid > 0]
        perp_med = statistics.median(perp_mids) if perp_mids else None
        best_spot_by_ex: dict[str, tuple[tuple[bool, bool, float], MarketSnapshot, float]] = {}
        for m, pf in spot_cands:
            if ref_market is not None and not same_asset_eligible(ref_market, m):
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

        views[sym] = SentinelMarketView(symbol=sym, ts=now_ts, perps=perps, spots=spots)
        comp_markets[sym] = sym_comp_markets

    return views, ref_markets, comp_markets


def _sanitize_kv(key: str, val: str) -> str:
    clean_k = "".join(key.split())[:MAX_KV_KEY_CHARS] or "指标"
    clean_v = (
        val.replace("https://", "")
        .replace("http://", "")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )
    if len(clean_v) > MAX_KV_VALUE_CHARS:
        clean_v = clean_v[: MAX_KV_VALUE_CHARS - 1] + "…"
    return f"{clean_k}：{clean_v}"


def format_sentinel_alert_text(
    ev: SentinelAlertEvent,
    view: SentinelMarketView,
    state: SymbolSentinelState | None,
    *,
    item_cfg: ArbSentinelConfig | None = None,
) -> str:
    """按 PingDeck taoli1_bridge.py 卡片排版契约生成纯文本：1行标题 + <=4行KV网格 + 详情与行动指引(<=1800字)。"""
    title_line = " ".join(ev.title.splitlines()).strip()[:MAX_ALERT_TITLE_CHARS]

    kv_lines: list[str] = []
    if ev.custom_kvs:
        for k, v in ev.custom_kvs[:4]:
            kv_lines.append(_sanitize_kv(k, v))
    else:
        # KV 1: 孤岛现货或合约中位价（若定向配置关闭了 S4 或排除该所，则展示合约中位价）
        iso_ex: str | None = None
        if state is not None and state.isolated_spots:
            s4_enabled = item_cfg is None or "S4" in item_cfg.effective_signals()
            if s4_enabled:
                eff_ex = item_cfg.effective_exchanges() if item_cfg is not None else None
                for cand_ex in state.isolated_spots:
                    if eff_ex is None or cand_ex in eff_ex:
                        iso_ex = cand_ex
                        break
        if iso_ex is not None and state is not None:
            base_px = state.isolated_spots[iso_ex]
            iso_px = view.spots.get(iso_ex)
            if iso_px is not None and base_px > 0:
                delta_pct = (iso_px - base_px) / base_px * 100.0
                kv_lines.append(_sanitize_kv(f"{_ex_short(iso_ex)}孤岛现货", f"{_fmt_px(iso_px)} ({delta_pct:+.1f}%)"))
            else:
                kv_lines.append(_sanitize_kv(f"{_ex_short(iso_ex)}孤岛基线", _fmt_px(base_px)))
        else:
            kv_lines.append(_sanitize_kv("合约中位价", f"{_fmt_px(view.perp_median_price())} ({len(view.perps)}所)"))

        # KV 2 & 3: Top-2 回归价差对（始终保留全市场内存视图价差上下文）
        top2 = view.top_regression_pairs(2)
        for idx, (lo, hi, sp, _) in enumerate(top2, start=1):
            kv_lines.append(_sanitize_kv(f"回归Top{idx}", f"多{_ex_short(lo)}/空{_ex_short(hi)} {sp:+.2f}%"))

        # KV 4: 若不足 4 行，优先填最优吃息对或充提概览
        if len(kv_lines) < 4:
            snipe = view.best_funding_snipe_pair()
            if snipe is not None:
                kv_lines.append(
                    _sanitize_kv("整点吃息对", f"多{_ex_short(snipe[0])}/空{_ex_short(snipe[1])} {snipe[2]:.2f}%")
                )
        if len(kv_lines) < 4:
            dw_short_parts = [
                f"{_ex_short(ex)}{_dw_char(v.deposit_state)}/{_dw_char(v.withdraw_state)}"
                for ex in TRIAGE_TRANSFER_EXCHANGES
                if (v := view.dw_venues.get(ex)) is not None and v.query_status == "ok"
            ]
            if dw_short_parts:
                kv_lines.append(_sanitize_kv("充提概览", " ".join(dw_short_parts)))
        kv_lines = kv_lines[:4]

    # 第 6 行起：触发详情 + 成分/充提/费率速览 + 行动指引
    body_lines: list[str] = [f"触发详情：{ev.detail}"]
    triggered_exchanges: set[str] = set()
    if ev.trigger_exchange:
        triggered_exchanges.add(ev.trigger_exchange.strip().lower())
    else:
        code_lower = (ev.code or "").strip().lower()
        for cand_ex in TRIAGE_TRANSFER_EXCHANGES:
            if code_lower.endswith(f"_{cand_ex}"):
                triggered_exchanges.add(cand_ex)
                break
    watched_zero_exchanges = (
        item_cfg.effective_exchanges()
        if (item_cfg is not None and (item_cfg.watch_exchanges or item_cfg.watch_constituents))
        else frozenset()
    )
    comp_parts: list[str] = []
    for ex in TRIAGE_TRANSFER_EXCHANGES:
        q = view.perps.get(ex)
        cmap = (
            q.constituents
            if (q and q.constituents)
            else (state.latest_constituents.get(ex) if state is not None else None)
        )
        if not cmap:
            continue
        keep_zero = (ex in triggered_exchanges) or (ex in watched_zero_exchanges)
        pos_items = sorted(
            ((k, float(v)) for k, v in cmap.items() if isfinite(v) and v > 0.0),
            key=lambda x: (-x[1], x[0]),
        )
        if keep_zero:
            zero_items = sorted(
                ((k, 0.0) for k, v in cmap.items() if isfinite(v) and v == 0.0),
                key=lambda x: x[0],
            )
            ordered_c = [*pos_items, *zero_items]
        else:
            ordered_c = pos_items
        if not ordered_c:
            continue
        if len(ordered_c) > MAX_COMP_CHIPS:
            head = ordered_c[: MAX_COMP_CHIPS - 1]
            rest = sum(v for _, v in ordered_c[MAX_COMP_CHIPS - 1 :])
            ordered_c = [*head, ("其他", rest)]
        comp_parts.append(f"{_ex_short(ex)}(" + "/".join(f"{k}:{v:.0f}%" for k, v in ordered_c) + ")")
    if comp_parts:
        body_lines.append("指数成分：" + " | ".join(comp_parts))

    dw_parts = [
        f"{_ex_short(ex)}(充{_dw_char(v.deposit_state)}/提{_dw_char(v.withdraw_state)})"
        for ex in TRIAGE_TRANSFER_EXCHANGES
        if (v := view.dw_venues.get(ex)) is not None and v.query_status == "ok"
    ]
    if dw_parts:
        body_lines.append("5所充提：" + " | ".join(dw_parts))

    fr_parts = [
        f"{_ex_short(ex)} {_fmt_pct(q.fr_pct)}/{q.interval_h:g}h"
        for ex in SENTINEL_EXCHANGES
        if (q := view.perps.get(ex)) is not None and q.fr_pct is not None and q.interval_h
    ]
    if fr_parts:
        body_lines.append("实时费率：" + " | ".join(fr_parts))

    action_line = f"**行动指引**：{ev.action}"
    header = "\n".join([title_line, *kv_lines])
    full = "\n".join([header, *body_lines, action_line])
    if len(full) <= MAX_ALERT_BODY_CHARS:
        return full
    # 优先保住标题、4行KV与行动指引，截断中间补充行
    budget = MAX_ALERT_BODY_CHARS - len(header) - len(action_line) - 4
    mid = "\n".join(body_lines)
    if budget > 20:
        mid = mid[: budget - 1] + "…"
        return f"{header}\n{mid}\n{action_line}"
    return full[: MAX_ALERT_BODY_CHARS - 1] + "…"


class ArbSentinelService:
    """taoli1 原生跨所变盘哨兵服务：复用内存快照 + 错峰探测 5 所指数与充提 + 直通 PingDeck。"""

    def __init__(
        self,
        *,
        store: SnapshotStore,
        settings_repo: SettingsRepository,
        index_component_provider: Any | None = None,
        trade_availability_service: Any | None = None,
        feishu_notifier: Any | None = None,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        now_fn: Callable[[], datetime] | None = None,
        mono_fn: Callable[[], float] | None = None,
    ) -> None:
        self.store = store
        self.settings_repo = settings_repo
        self.index_component_provider = index_component_provider
        self.trade_availability_service = trade_availability_service
        self.feishu_notifier = feishu_notifier
        self.poll_interval_seconds = max(1.0, float(poll_interval_seconds))
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._mono_fn = mono_fn or time.monotonic

        # 以下 3 个主容器 + radar 内 5 个容器均已登记于 cache_census.py:SERVICE_PATHS
        self._states: dict[str, SymbolSentinelState] = {}
        self._watch_cache: dict[str, ArbSentinelWatchItem] = {}
        self._unsupported_comp_until: dict[tuple[str, str], float] = {}
        self.radar = ArbSentinelRadarEngine()

        self._watch_revisions: dict[str, int] = {}
        self._wakeup_event = asyncio.Event()
        self._comp_sem = asyncio.Semaphore(COMP_CONCURRENCY)
        self._dw_sem = asyncio.Semaphore(DW_CONCURRENCY)
        self._cache_loaded = False
        self._last_radar_markets_version: int = -1
        self._next_manual_due_mono: float = 0.0
        self._manual_needs_retry: bool = False
        self._radar_needs_retry: bool = False
        # P1：缓存上次成功读取的风控静音集合，供 get_risk_settings() 瞬时异常时 Fail-Closed 回退
        self._cached_ignored_exchanges: frozenset[str] = frozenset()
        self._cached_triage_muted_exchanges: frozenset[str] = frozenset()
        self._cached_excluded_symbols: frozenset[str] = frozenset()
        self._cached_muted_symbols: frozenset[str] = frozenset()
        self._cached_muted_symbol_exchanges: frozenset[tuple[str, str]] = frozenset()

    def notify_wakeup(self) -> None:
        self._wakeup_event.set()

    def get_constituent_snapshot(
        self,
        symbol: str,
        exchange: str,
    ) -> tuple[dict[str, float], float] | None:
        """纯只读访问器：优先返回 ArbSentinel 手动盯盘或自动热池内的最新指数成分 (weights, age_s)。"""
        try:
            sym = normalize_sentinel_symbol(symbol)
        except (ValueError, TypeError):
            return None
        ex_raw = (exchange or "").strip().lower().removeprefix("gc-")
        ex = _CONSTITUENT_SOURCE_ALIASES.get(ex_raw, {"bitgetr": "bitget", "hl": "hyperliquid"}.get(ex_raw, ex_raw))
        if not ex:
            return None
        now_m = self._mono_fn()
        now_dt = _as_utc(self._now_fn())
        candidates: list[tuple[float, dict[str, float]]] = []

        st = self._states.get(sym)
        if st is not None:
            weights = st.latest_constituents.get(ex)
            if weights:
                ts_m = st.latest_constituents_mono.get(ex)
                if ts_m is not None and ts_m > 0.0:
                    candidates.append((max(0.0, now_m - ts_m), dict(weights)))
                elif st.last_tick_at is not None:
                    age = max(0.0, (now_dt - _as_utc(st.last_tick_at)).total_seconds())
                    candidates.append((age, dict(weights)))

        hot_entry = self.radar._hotlist.get(sym)
        if hot_entry is not None:
            weights = hot_entry.latest_constituents.get(ex)
            if weights:
                ts_m = hot_entry.latest_constituents_mono.get(ex)
                if ts_m is not None and ts_m > 0.0:
                    candidates.append((max(0.0, now_m - ts_m), dict(weights)))

        if not candidates:
            return None
        best_age, best_weights = min(candidates, key=lambda item: item[0])
        return best_weights, round(best_age, 1)

    def _next_revision(self, symbol: str) -> int:
        rev = self._watch_revisions.get(symbol, 0) + 1
        self._watch_revisions[symbol] = rev
        return rev

    def _is_active_revision(self, symbol: str, rev: int) -> bool:
        item = self._watch_cache.get(symbol)
        return item is not None and item.enabled and self._watch_revisions.get(symbol, 0) == rev

    async def load_watch_cache(self) -> ArbSentinelWatchStore:
        store = await self.settings_repo.get_arb_sentinel_store()
        now_m = self._mono_fn()
        active_syms = [sym for sym, item in store.items.items() if item.enabled]
        n = max(1, len(active_syms))
        self._watch_cache = {sym: item.model_copy(deep=True) for sym, item in store.items.items()}
        self.radar.set_enabled(store.radar_enabled)
        self.radar.set_p0_mode(store.radar_p0_mode)
        for sym in list(self._states):
            if sym not in self._watch_cache:
                del self._states[sym]
        for idx, sym in enumerate(active_syms):
            if sym not in self._states:
                st = SymbolSentinelState(symbol=sym)
                # 进程重启恢复：按符号错峰安排 5 所指数与充提首次探测，避免启动突发
                st.next_comp_poll_at = now_m + (idx * (COMP_POLL_INTERVAL_SECONDS / n)) if idx > 0 else 0.0
                st.next_dw_poll_at = now_m + (idx * (DW_POLL_INTERVAL_SECONDS / n)) if idx > 0 else 0.0
                self._states[sym] = st
        self._cache_loaded = True
        return store

    def on_watch_upserted(
        self,
        saved_item: ArbSentinelWatchItem,
        *,
        prev_item: ArbSentinelWatchItem | None = None,
        reset_baseline: bool = False,
    ) -> None:
        """由 POST /api/triage/sentinels 秒返调用：递增修订号、重置状态并唤醒后台首拍。"""
        sym = saved_item.symbol
        self._next_revision(sym)
        self._watch_cache[sym] = saved_item.model_copy(deep=True)
        self._cache_loaded = True

        re_enabled = prev_item is not None and (not prev_item.enabled) and saved_item.enabled
        is_new = prev_item is None
        if not saved_item.enabled:
            st = self._states.get(sym)
            if st is not None:
                st.pending_startup_alert = False
            return

        if is_new or re_enabled or reset_baseline or sym not in self._states:
            prev_alerts = self._states[sym].recent_alerts if sym in self._states else deque(maxlen=15)
            # P1-5：[转固定] 时从自动热池无缝继承已留底的 5 所旧成分基线（零盲窗接力）
            seeded_comps = self.radar.pop_hotlist_constituents(sym)
            st = SymbolSentinelState(
                symbol=sym,
                initialized=False,
                pending_startup_alert=True,
                next_comp_poll_at=0.0,
                next_dw_poll_at=0.0,
                comp_ref={ex: dict(w) for ex, w in seeded_comps.items()} if (not reset_baseline) else {},
                latest_constituents={ex: dict(w) for ex, w in seeded_comps.items()},
                recent_alerts=prev_alerts,
            )
            self._states[sym] = st
        else:
            self.radar.pop_hotlist_constituents(sym)
            if prev_item is not None and not reset_baseline:
                st = self._states[sym]
                prev_cfg = prev_item.config
                next_cfg = saved_item.config
                scope_changed = (
                    prev_cfg.watch_exchanges != next_cfg.watch_exchanges
                    or prev_cfg.watch_signals != next_cfg.watch_signals
                    or prev_cfg.watch_constituents != next_cfg.watch_constituents
                )
                if scope_changed:
                    st.comp_pending_diff.clear()
                    prev_c = prev_cfg.effective_constituents()
                    next_c = next_cfg.effective_constituents()
                    prev_ex = prev_cfg.effective_exchanges()
                    next_ex = next_cfg.effective_exchanges()
                    added_ex = next_ex - prev_ex
                    ex_added = bool(added_ex)
                    prev_sigs = prev_cfg.effective_signals()
                    next_sigs = next_cfg.effective_signals()
                    s1_turned_on = "S1" in next_sigs and "S1" not in prev_sigs
                    s2_turned_on = "S2" in next_sigs and "S2" not in prev_sigs
                    s3_turned_on = "S3" in next_sigs and "S3" not in prev_sigs
                    s4_turned_on = "S4" in next_sigs and "S4" not in prev_sigs
                    s5_turned_on = "S5" in next_sigs and "S5" not in prev_sigs

                    # S1：由关转开清空陈旧成分基线；已开时仅清新增所陈旧基线，若放宽 watch_constituents 则对已覆盖所同步 latest -> comp_ref 防爆旧账
                    if s1_turned_on:
                        st.comp_ref.clear()
                        st.comp_ref_index.clear()
                        st.comp_ref_index_gap.clear()
                        st.latest_constituents.clear()
                    else:
                        for ex in added_ex:
                            st.comp_ref.pop(ex, None)
                            st.comp_ref_index.pop(ex, None)
                            st.comp_ref_index_gap.pop(ex, None)
                            st.latest_constituents.pop(ex, None)
                        constituents_widened = prev_c is not None and (
                            next_c is None or not next_c.issubset(prev_c)
                        )
                        if constituents_widened:
                            for ex, latest_w in st.latest_constituents.items():
                                st.comp_ref[ex] = dict(latest_w)
                                st.comp_ref_index.pop(ex, None)
                                st.comp_ref_index_gap.pop(ex, None)

                    # S2 / S3 / S5：对由关转开或新纳入监控的交易所清陈旧基线，避免首拍对比历史旧账误爆 P0
                    for ex in (next_ex if s2_turned_on else added_ex):
                        st.prem_hist.pop(ex, None)
                        st.deep_prem_venues.discard(ex)
                        st.s2_rearm_until.pop(ex, None)
                        st.s2_rearm_streak.pop(ex, None)
                    if s3_turned_on or added_ex:
                        for dw_k in list(st.dw_prev):
                            if s3_turned_on or dw_k[0] in added_ex:
                                st.dw_prev.pop(dw_k, None)
                    for ex in (next_ex if s5_turned_on else added_ex):
                        st.interval_ref.pop(ex, None)
                        st.interval_pending.pop(ex, None)
                        st.extreme_1h_venues.discard(ex)

                    # S4：热更新重新开启 S4 或重加交易所时，将落库保留的持久化孤岛基线载入待核验队列
                    if "S4" in next_sigs and (s4_turned_on or added_ex):
                        for ex, base_px in saved_item.persisted_isolated_spots.items():
                            if (
                                ex in next_ex
                                and (s4_turned_on or ex in added_ex)
                                and ex not in st.isolated_spots
                                and ex not in st.pending_persisted_spots
                            ):
                                st.pending_persisted_spots[ex] = (base_px, 0)

                    if next_cfg.needs_comp_poll() and (
                        (not prev_cfg.needs_comp_poll()) or ex_added or s1_turned_on
                    ):
                        st.next_comp_poll_at = 0.0
                    if next_cfg.needs_dw_poll() and (
                        (not prev_cfg.needs_dw_poll())
                        or s3_turned_on
                        or ("S6" in next_sigs and "S6" not in prev_sigs)
                        or ex_added
                    ):
                        st.next_dw_poll_at = 0.0
        self.notify_wakeup()

    def on_watch_deleted(self, symbol: str) -> None:
        sym = normalize_sentinel_symbol(symbol)
        self._next_revision(sym)
        self._watch_cache.pop(sym, None)
        self._states.pop(sym, None)

    def on_radar_settings_changed(
        self,
        *,
        enabled: bool | None = None,
        p0_mode: RadarP0Mode | None = None,
    ) -> None:
        """由 POST /api/triage/sentinels/radar/settings 写库后立即同步内存态（切 p0_mode 不清热池，不盲置 _cache_loaded）。"""
        if p0_mode is not None:
            self.radar.set_p0_mode(p0_mode)
        if enabled is not None:
            self.radar.set_enabled(enabled)
        if enabled:
            self._last_radar_markets_version = -1
            self.notify_wakeup()

    def on_radar_enabled_changed(self, enabled: bool) -> None:
        """向后兼容封装：仅同步雷达总开关。"""
        self.on_radar_settings_changed(enabled=enabled)

    def sync_runtime_mutes(
        self,
        big_spread_mutes: list[Any],
        *,
        muted_exchanges: list[str] | None = None,
        excluded_symbols: list[str] | None = None,
    ) -> None:
        """P1-3 / YAGNI-3：研判台静音/全局黑名单变更后即时同步移出雷达热池与瞬态追踪。"""
        if excluded_symbols is not None:
            excl_syms, _ = extract_active_triage_mutes(
                [],
                self._now_fn(),
                excluded_symbols=excluded_symbols,
            )
            self._cached_excluded_symbols = excl_syms
        muted_syms, muted_sym_ex = extract_active_triage_mutes(
            big_spread_mutes,
            self._now_fn(),
        )
        effective_muted_syms = muted_syms | self._cached_excluded_symbols
        self._cached_muted_symbols = effective_muted_syms
        self._cached_muted_symbol_exchanges = muted_sym_ex
        if effective_muted_syms:
            self.radar.evict_symbols(effective_muted_syms)
        if muted_sym_ex:
            self.radar.evict_symbol_exchanges(muted_sym_ex)
        if muted_exchanges is not None:
            muted_ex_set = frozenset(ex.strip().lower() for ex in muted_exchanges if ex and ex.strip())
            self._cached_triage_muted_exchanges = muted_ex_set
            if muted_ex_set:
                self.radar.evict_exchanges(muted_ex_set)

    def serialize_item(self, item: ArbSentinelWatchItem) -> dict[str, Any]:
        st = self._states.get(item.symbol)
        runtime: dict[str, Any] = {
            "initialized": bool(st.initialized) if st else False,
            "pending_startup_alert": bool(st.pending_startup_alert) if st else False,
            "last_tick_at": st.last_tick_at.isoformat() if (st and st.last_tick_at) else None,
            "perp_count": len(st.last_perps) if st else 0,
            "perp_median_price": st.last_perp_median if st else None,
            "perps": list(st.last_perps) if st else [],
            "isolated_spots": [],
            "top_regression_pairs": list(st.last_top_pairs) if st else [],
            "snipe_pair": dict(st.last_snipe_pair) if (st and st.last_snipe_pair) else None,
            "constituents": (
                {ex: dict(weights) for ex, weights in st.latest_constituents.items()}
                if st
                else {}
            ),
            "dw_status": (
                {
                    ex: {
                        "query_status": v.query_status,
                        "deposit_state": v.deposit_state,
                        "withdraw_state": v.withdraw_state,
                        "has_spot_market": v.has_spot_market,
                        "enabled_deposit_chains": v.enabled_deposit_chains,
                        "enabled_withdraw_chains": v.enabled_withdraw_chains,
                        "total_chains": v.total_chains,
                    }
                    for ex, v in st.latest_dw_venues.items()
                }
                if st
                else {}
            ),
            "recent_alerts": (
                [
                    {
                        "code": r.code,
                        "level": r.level,
                        "title": r.title,
                        "sent_at": r.sent_at,
                        "delivered": r.delivered,
                    }
                    for r in reversed(st.recent_alerts)
                ]
                if st
                else []
            ),
        }
        if st is not None and "S4" in item.config.effective_signals():
            eff_ex = item.config.effective_exchanges()
            med = st.last_perp_median
            for ex, base_px in st.isolated_spots.items():
                if ex not in eff_ex:
                    continue
                cur_px = st.last_spots.get(ex)
                from_base = ((cur_px - base_px) / base_px * 100.0) if (cur_px and base_px > 0) else None
                dev_perp = ((cur_px - med) / med * 100.0) if (cur_px and med and med > 0) else None
                runtime["isolated_spots"].append(
                    {
                        "exchange": ex,
                        "price": cur_px,
                        "baseline": base_px,
                        "from_base_pct": round(from_base, 2) if from_base is not None else None,
                        "dev_from_perp_pct": round(dev_perp, 2) if dev_perp is not None else None,
                    }
                )
        return {
            "symbol": item.symbol,
            "enabled": item.enabled,
            "config": item.config.model_dump(),
            "persisted_isolated_spots": dict(item.persisted_isolated_spots),
            "baseline_epoch": item.baseline_epoch,
            "created_at": item.created_at.isoformat(),
            "updated_at": item.updated_at.isoformat(),
            "runtime": runtime,
        }

    async def list_serialized(self) -> dict[str, Any]:
        store = await self.settings_repo.get_arb_sentinel_store()
        if not self._cache_loaded:
            self.radar.set_enabled(store.radar_enabled)
            self.radar.set_p0_mode(store.radar_p0_mode)
        # 与内存状态合并，不强行重置运行态，仅同步新落库项
        items_sorted = sorted(
            store.items.values(),
            key=lambda it: (not it.enabled, -it.updated_at.timestamp(), it.symbol),
        )
        notifier_ready = bool(
            self.feishu_notifier is not None and getattr(self.feishu_notifier, "can_send_text", False)
        )
        return {
            "max_symbols": MAX_ARB_SENTINEL_SYMBOLS,
            "active_count": sum(1 for it in items_sorted if it.enabled),
            "notifier_ready": notifier_ready,
            "items": [self.serialize_item(it) for it in items_sorted],
            "radar": self.radar.serialize_status(now_m=self._mono_fn()),
        }

    def _extract_comp_providers(self) -> dict[str, Any]:
        ic = self.index_component_provider
        if ic is None:
            return {}
        return {
            str(p.exchange).strip().lower(): p
            for p in getattr(ic, "providers", ())
            if hasattr(p, "exchange") and hasattr(p, "fetch_market_component")
        }

    def _prune_negative_cache(self, now_m: float) -> None:
        expired = [k for k, until in self._unsupported_comp_until.items() if until <= now_m]
        for k in expired:
            del self._unsupported_comp_until[k]
        if len(self._unsupported_comp_until) > COMP_NEGATIVE_CACHE_MAX_ENTRIES:
            ordered = sorted(self._unsupported_comp_until.items(), key=lambda kv: kv[1])
            for k, _ in ordered[: len(ordered) - COMP_NEGATIVE_CACHE_MAX_ENTRIES]:
                self._unsupported_comp_until.pop(k, None)

    async def _poll_components_detailed(
        self,
        due_symbols: list[str],
        comp_markets_by_sym: dict[str, dict[str, MarketSnapshot]],
        *,
        ignored_exchanges: frozenset[str],
        per_call_timeout: float = COMP_PER_CALL_TIMEOUT_SECONDS,
        allowed_exchanges_by_sym: dict[str, frozenset[str]] | None = None,
    ) -> dict[str, dict[str, FetchedComponentInfo]]:
        providers = self._extract_comp_providers()
        if not providers or not due_symbols:
            return {}
        now_m = self._mono_fn()
        self._prune_negative_cache(now_m)

        tasks: list[tuple[str, str, MarketSnapshot, Any]] = []
        for sym in due_symbols:
            sym_mkts = comp_markets_by_sym.get(sym) or {}
            sym_allowed = (
                allowed_exchanges_by_sym.get(sym) if allowed_exchanges_by_sym is not None else None
            )
            for ex, market in sym_mkts.items():
                if ex in ignored_exchanges:
                    continue
                if sym_allowed is not None and ex not in sym_allowed:
                    continue
                provider = providers.get(ex)
                if provider is None:
                    continue
                neg_key = (ex, market.raw_symbol)
                if now_m < self._unsupported_comp_until.get(neg_key, 0.0):
                    continue
                tasks.append((sym, ex, market, provider))

        if not tasks:
            return {}

        results: dict[str, dict[str, FetchedComponentInfo]] = {}

        async def _fetch_one(sym: str, ex: str, market: MarketSnapshot, provider: Any) -> None:
            query_market = prepare_component_query_market(market)
            async with self._comp_sem:
                try:
                    snap = await asyncio.wait_for(
                        provider.fetch_market_component(query_market),
                        timeout=per_call_timeout,
                    )
                except TimeoutError:
                    logger.debug("arb_sentinel comp timeout: %s %s", sym, ex)
                    return
                except ValueError as exc:
                    # P0-2：非 USDT 合约在 OKX/Gate 抛 ValueError 时同样写入 30m 负缓存，防无限重试
                    self._unsupported_comp_until[(ex, market.raw_symbol)] = (
                        self._mono_fn() + COMP_NEGATIVE_CACHE_SECONDS
                    )
                    logger.debug(
                        "arb_sentinel comp value-error negative-cached for %s %s: %s",
                        ex,
                        market.raw_symbol,
                        exc,
                    )
                    return
                except Exception as exc:  # noqa: BLE001
                    status = _extract_http_status(exc)
                    if status in (400, 404):
                        self._unsupported_comp_until[(ex, market.raw_symbol)] = (
                            self._mono_fn() + COMP_NEGATIVE_CACHE_SECONDS
                        )
                        logger.debug(
                            "arb_sentinel comp negative-cached (%s) for %s %s",
                            status,
                            ex,
                            market.raw_symbol,
                        )
                    else:
                        logger.debug("arb_sentinel comp fetch error %s %s: %s", sym, ex, exc)
                    return
                if snap is None or not getattr(snap, "components", None):
                    return
                weights = normalize_constituent_weights(snap.components)
                pair_sig = extract_constituent_pair_signature(snap.components)
                raw_idx = getattr(snap, "index_price", None)
                raw_idx_val = float(raw_idx) if (isinstance(raw_idx, (int, float)) and isfinite(raw_idx) and raw_idx > 0) else None
                if weights:
                    results.setdefault(sym, {})[ex] = FetchedComponentInfo(
                        weights=weights,
                        pair_sig=pair_sig,
                        raw_index_price=raw_idx_val,
                    )

        await asyncio.gather(*(_fetch_one(sym, ex, m, prov) for sym, ex, m, prov in tasks))
        return results

    async def _poll_components_for_symbols(
        self,
        due_symbols: list[str],
        comp_markets_by_sym: dict[str, dict[str, MarketSnapshot]],
        *,
        ignored_exchanges: frozenset[str],
        allowed_exchanges_by_sym: dict[str, frozenset[str]] | None = None,
    ) -> dict[str, dict[str, dict[str, float]]]:
        detailed = await self._poll_components_detailed(
            due_symbols,
            comp_markets_by_sym,
            ignored_exchanges=ignored_exchanges,
            allowed_exchanges_by_sym=allowed_exchanges_by_sym,
        )
        return {
            sym: {ex: info.weights for ex, info in ex_map.items()}
            for sym, ex_map in detailed.items()
        }

    async def _poll_dw_for_symbols(
        self,
        due_symbols: list[str],
        ref_markets_by_sym: dict[str, MarketSnapshot | None],
        *,
        ignored_exchanges: frozenset[str],
        allowed_exchanges_by_sym: dict[str, frozenset[str]] | None = None,
    ) -> dict[str, dict[str, SentinelDwVenue]]:
        ta = self.trade_availability_service
        if ta is None or not due_symbols:
            return {}
        allowed_exchanges = tuple(ex for ex in TRIAGE_TRANSFER_EXCHANGES if ex not in ignored_exchanges)
        if not allowed_exchanges:
            return {}

        # 单 8s 拍最多调度 3 个到期币种 + Semaphore(2) 护私有 Key 限频
        batch = due_symbols[:MAX_DW_POLLS_PER_TICK]
        results: dict[str, dict[str, SentinelDwVenue]] = {}

        async def _fetch_one(sym: str) -> None:
            sym_allowed = (
                allowed_exchanges_by_sym.get(sym) if allowed_exchanges_by_sym is not None else None
            )
            sym_exchanges = (
                tuple(ex for ex in allowed_exchanges if ex in sym_allowed)
                if sym_allowed is not None
                else allowed_exchanges
            )
            if not sym_exchanges:
                return
            async with self._dw_sem:
                try:
                    summary = await ta.fetch_spot_transfers_summary(
                        f"{sym}USDT",
                        exchanges=sym_exchanges,
                        reference_market=ref_markets_by_sym.get(sym),
                        per_exchange_timeout=DW_PER_EXCHANGE_TIMEOUT_SECONDS,
                        cache_seconds=DW_CACHE_SECONDS,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("arb_sentinel dw fetch error %s: %s", sym, exc)
                    return
                venues_raw = summary.get("venues") if isinstance(summary, dict) else None
                if not isinstance(venues_raw, list):
                    return
                parsed: dict[str, SentinelDwVenue] = {}
                for row in venues_raw:
                    if not isinstance(row, dict):
                        continue
                    ex = str(row.get("exchange") or "").strip().lower()
                    if not ex:
                        continue
                    parsed[ex] = SentinelDwVenue(
                        exchange=ex,
                        query_status=str(row.get("query_status") or "error"),
                        deposit_state=str(row.get("deposit_state") or "unknown"),
                        withdraw_state=str(row.get("withdraw_state") or "unknown"),
                        has_spot_market=bool(row.get("has_spot_market")),
                        enabled_deposit_chains=int(row.get("enabled_deposit_chains") or 0),
                        enabled_withdraw_chains=int(row.get("enabled_withdraw_chains") or 0),
                        total_chains=int(row.get("total_chains") or 0),
                    )
                if parsed:
                    results[sym] = parsed

        await asyncio.gather(*(_fetch_one(sym) for sym in batch))
        return results

    def _can_fire(self, state: SymbolSentinelState, key: str, now: float, cooldown_sec: float) -> bool:
        prev = state.last_fired.get(key)
        return prev is None or (now - prev) >= cooldown_sec

    @staticmethod
    def _short_leg_toxicity(q: SentinelPerpQuote | None) -> tuple[bool, list[str], bool]:
        """判定空腿是否仍处于深负溢价（<=-1.5%）或小时化高负费（<=-0.15%/h，缺失周期按 Fail-Closed）。

        返回 (is_toxic, reasons, has_deep_neg_prem)。
        """
        if q is None:
            return False, [], False
        reasons: list[str] = []
        has_deep_prem = False
        eff_prem: float | None = None
        prem_est = False
        if q.prem_pct is not None and isfinite(q.prem_pct):
            eff_prem = q.prem_pct
        elif q.index is not None and isfinite(q.index) and q.index > 0 and isfinite(q.mid) and q.mid > 0:
            eff_prem = (q.mid - q.index) / q.index * 100.0
            prem_est = True
        if eff_prem is not None and eff_prem <= -1.5:
            has_deep_prem = True
            tag = "估" if prem_est else "实"
            reasons.append(f"深负溢价（{_fmt_pct(eff_prem)}，{tag}）")

        fr_h = q.fr_per_hour_pct
        if fr_h is not None and isfinite(fr_h):
            if fr_h <= -0.15:
                iv_txt = f"{q.interval_h:g}h" if q.interval_h else "周期未知"
                reasons.append(f"高负费（{q.fr_pct:+.2f}%/{iv_txt}，折 {fr_h:+.3f}%/h）")
        elif q.fr_pct is not None and isfinite(q.fr_pct) and q.fr_pct <= -0.15:
            # 周期尚未同步就绪时对高负费 Fail-Closed 熔断，严禁盲喊立刻点启
            reasons.append(f"高负费（{q.fr_pct:+.2f}%/周期未知）")
        return bool(reasons), reasons, has_deep_prem

    @staticmethod
    def _constituent_source_to_exchange(raw_key: str) -> str:
        norm = normalize_constituent_source_key(raw_key)
        return norm[:-7] if norm.endswith("_future") else norm

    @staticmethod
    def _calc_index_gap_vs_low_peer(view: SentinelMarketView, ex: str) -> tuple[float | None, float | None]:
        """计算目标所指数相对最低有效同行指数的溢价百分比，返回 (gap_pct, min_peer_index)。"""
        q = view.perps.get(ex)
        if q is None or q.index is None or not isfinite(q.index) or q.index <= 0:
            return None, None
        peer_indices: list[float] = []
        for peer in view.perps.values():
            if peer.exchange == ex or peer.index is None or not isfinite(peer.index) or peer.index <= 0:
                continue
            ratio = max(q.index, peer.index) / min(q.index, peer.index)
            if ratio >= 3.0:
                continue
            peer_indices.append(peer.index)
        if not peer_indices:
            return None, None
        min_peer = min(peer_indices)
        return (q.index - min_peer) / min_peer * 100.0, min_peer

    def _recommend_action_for_short(self, view: SentinelMarketView, short_ex: str) -> str:
        s_name = _ex_label(short_ex)
        short_q = view.perps.get(short_ex)
        is_toxic, toxic_reasons, has_deep_prem = self._short_leg_toxicity(short_q)
        if is_toxic:
            if has_deep_prem:
                return (
                    f"⚠️ 空腿 {s_name} 仍处{' / '.join(toxic_reasons)}，"
                    f"指数尚未实质回归，暂勿点启空 {s_name}（观望等低价基准恢复权重或溢价收敛）！"
                )
            return (
                f"⚠️ 空腿 {s_name} 仍处{' / '.join(toxic_reasons)}"
                f"（若指数刚回归可能属 TWAP 滞后，否则注意持续付息成本），暂勿盲目点启空 {s_name}（核对溢价与盘口）！"
            )
        best = view.best_pair_for_short(short_ex)
        if not best:
            return f"立即切盘面核对 {s_name} 回归方向与深度！"
        l_name = _ex_label(best[0])
        if best[2] <= 0:
            return (
                f"【多 {l_name} / 空 {s_name}】现裸价差 {best[2]:+.2f}% 未转正，"
                f"暂观望/核对盘面与深度；若未联动其他所，暂勿顺手空其他未改表交易所。"
            )
        note = "（若多腿为 OKX，清仓留 1.0%~1.5% 封顶贴水）" if best[0] == "okx" else "（清仓可设 0.3%~0.5%）"
        return f"立刻点启【多 {l_name} / 空 {s_name}】（现裸价差 {best[2]:+.2f}%）{note}！若未联动其他所，暂勿顺手空其他未改表交易所。"

    def _recommend_top_pairs_text(self, view: SentinelMarketView) -> str:
        pairs = view.top_regression_pairs(2)
        if not pairs:
            return "立即检查各所盘口，按价差从大到小启卡！"
        items = [f"【多 {_ex_label(lo)} / 空 {_ex_label(hi)}】（{sp:+.2f}%）" for lo, hi, sp, _ in pairs]
        return "按顺序第一时间点启：" + " → ".join(items) + "！"

    @staticmethod
    def _format_scope_summary(cfg: ArbSentinelConfig) -> str:
        parts: list[str] = []
        if cfg.watch_exchanges:
            parts.append("/".join(_ex_label(ex) for ex in cfg.watch_exchanges))
        else:
            parts.append("全所")
        if cfg.watch_signals:
            if len(cfg.watch_signals) == 1:
                parts.append(f"仅 {cfg.watch_signals[0]}")
            else:
                parts.append("+".join(cfg.watch_signals))
        else:
            parts.append("全6路")
        if cfg.watch_constituents:
            preview = "/".join(cfg.watch_constituents[:4])
            if len(cfg.watch_constituents) > 4:
                preview += f"等{len(cfg.watch_constituents)}源"
            parts.append(f"关注 {preview}")
        return " · ".join(parts)

    def _build_startup_event(
        self,
        view: SentinelMarketView,
        state: SymbolSentinelState,
        cfg: ArbSentinelConfig,
    ) -> SentinelAlertEvent:
        sym = view.symbol
        venues = "/".join(_ex_label(ex) for ex in SENTINEL_EXCHANGES if ex in view.perps) or "暂无活跃永续"
        eff_ex = cfg.effective_exchanges()
        eff_sigs = cfg.effective_signals()
        if "S4" in eff_sigs and state.isolated_spots:
            scoped_isos = [(ex, px) for ex, px in state.isolated_spots.items() if ex in eff_ex]
            iso_desc = (
                ", ".join(
                    f"{_ex_label(ex)} {_fmt_px(px)}(预警<{_fmt_px(px * (1.0 - cfg.spot_warn_drop_pct / 100.0))}/崩盘<{_fmt_px(px * (1.0 - cfg.spot_crash_drop_pct / 100.0))})"
                    for ex, px in scoped_isos
                )
                if scoped_isos
                else "暂无明显孤岛现货"
            )
        elif "S4" in eff_sigs:
            med = view.perp_median_price()
            pending_iso = [
                f"{_ex_label(ex)} {_fmt_px(px)}({(px - med) / med * 100.0:+.1f}%待2拍确认)"
                for ex, px in view.spots.items()
                if ex in eff_ex and med and med > 0 and (px - med) / med * 100.0 >= S4_ISOLATED_ENTRY_PCT
            ]
            iso_desc = ", ".join(pending_iso) if pending_iso else "暂无明显孤岛现货"
        else:
            iso_desc = ""

        def _commit() -> None:
            state.pending_startup_alert = False

        if cfg.is_scoped():
            scope_summary = self._format_scope_summary(cfg)
            detail_parts = [f"定向范围：{scope_summary}", f"全市场参考：{venues}"]
            if iso_desc:
                detail_parts.append(f"孤岛现货基线：{iso_desc}")
            return SentinelAlertEvent(
                code="STARTUP",
                title=f"✅ [{sym}] 定向变盘哨兵已上线（{scope_summary}）",
                priority="high",
                detail=" | ".join(detail_parts) + "。",
                action=(
                    f"当前 Top 回归候选：{self._recommend_top_pairs_text(view)} "
                    f"一旦命中定向监控范围将立即发 P0 强响铃！"
                ),
                kind="price_watch",
                level="normal",
                commit=_commit,
            )

        return SentinelAlertEvent(
            code="STARTUP",
            title=f"✅ [{sym}] 跨所变盘哨兵已上线（{len(view.perps)} 所实时盯盘）",
            priority="high",
            detail=f"覆盖合约：{venues} | 孤岛现货基线：{iso_desc} | 6 路变盘信号全自动布控中。",
            action=(
                f"当前 Top 回归候选：{self._recommend_top_pairs_text(view)} "
                f"一旦触发指数改表 / 充提恢复 / 孤岛现货崩盘 / 费率周期突变将发 P0 强响铃！"
            ),
            kind="price_watch",
            level="normal",
            commit=_commit,
        )

    def _seed_baseline(
        self,
        state: SymbolSentinelState,
        view: SentinelMarketView,
        item: ArbSentinelWatchItem,
    ) -> tuple[dict[str, float], list[str]]:
        """首拍建线：保留重启后仍处孤岛的持久化基线、清理已消解陈旧基线，避免重启 16s 假崩盘。"""
        now = view.ts
        eff_ex = item.config.effective_exchanges()
        eff_sigs = item.config.effective_signals()
        for ex, q in view.perps.items():
            # P1-5：保留 [转固定] 从自动热池继承的旧成分基线，绝不用首拍新拉结果覆写；
            # 仅当新拉成分与旧基线无差异时才回填缺失的指数/同行差基线，严防把已变盘当拍的新指数错绑给旧成分！
            if q.constituents and ex not in state.comp_ref:
                state.comp_ref[ex] = dict(q.constituents)
                if q.index is not None and isfinite(q.index) and q.index > 0:
                    state.comp_ref_index[ex] = q.index
                gap, _ = self._calc_index_gap_vs_low_peer(view, ex)
                if gap is not None:
                    state.comp_ref_index_gap[ex] = gap
            elif ex in state.comp_ref and q.constituents and q.constituents == state.comp_ref[ex]:
                if ex not in state.comp_ref_index and q.index is not None and isfinite(q.index) and q.index > 0:
                    state.comp_ref_index[ex] = q.index
                if ex not in state.comp_ref_index_gap:
                    gap, _ = self._calc_index_gap_vs_low_peer(view, ex)
                    if gap is not None:
                        state.comp_ref_index_gap[ex] = gap
            if q.prem_pct is not None:
                state.prem_hist.setdefault(ex, deque(maxlen=45)).append((now, q.prem_pct))
                if abs(q.prem_pct) >= 15.0:
                    state.deep_prem_venues.add(ex)
            if q.interval_h is not None:
                state.interval_ref[ex] = q.interval_h
            if q.interval_h == 1.0 and q.fr_pct is not None and q.fr_pct <= -1.3:
                state.extreme_1h_venues.add(ex)

        for ex, dv in view.dw_venues.items():
            if dv.query_status != "ok":
                continue
            if dv.deposit_state in ("enabled", "partial", "disabled"):
                state.dw_prev[(ex, "deposit")] = dv.deposit_state
            if dv.withdraw_state in ("enabled", "partial", "disabled"):
                state.dw_prev[(ex, "withdraw")] = dv.withdraw_state

        med = view.perp_median_price()
        removed_stale: list[str] = []
        # P1-3：仅当启用 S4 且交易所属于 eff_ex 时处理孤岛现货持久化基线，严禁误删未监控所基线
        if "S4" in eff_sigs:
            # 重启恢复持久化孤岛基线：
            # - 仅当同拍同时观测到有效 cur_px 与 med 时才判定保留 (>=+15%) 或消解删库 (<+15%)；
            # - 若重启分批采集中单所现货暂缺 (cur_px is None)，暂存 pending_persisted_spots 待后续拍核验，严禁误删峰值基线！
            for ex, base_px in item.persisted_isolated_spots.items():
                if ex not in eff_ex:
                    continue
                cur_px = view.spots.get(ex)
                if cur_px is None or med is None or med <= 0:
                    state.pending_persisted_spots[ex] = (base_px, 1)
                elif (cur_px - med) / med * 100.0 >= S4_ISOLATED_ENTRY_PCT:
                    state.isolated_spots[ex] = base_px
                else:
                    removed_stale.append(ex)

            for ex, px in view.spots.items():
                if ex not in eff_ex:
                    continue
                state.spot_hist[ex] = deque([(now, px)], maxlen=80)
                if ex not in state.isolated_spots and ex not in state.pending_persisted_spots and med and med > 0:
                    if (px - med) / med * 100.0 >= S4_ISOLATED_ENTRY_PCT:
                        state.spot_iso_entry_streak[ex] = 1

        top_pairs = view.top_regression_pairs(1)
        if top_pairs:
            lo_ex, hi_ex, sp, _ = top_pairs[0]
            state.top_spread_hist.append((now, lo_ex, hi_ex, sp))

        state.initialized = True
        return {}, removed_stale

    @staticmethod
    def _compute_s1_comp_diffs(
        prev_map: dict[str, float],
        curr_map: dict[str, float],
        weight_drop_pct: float,
    ) -> tuple[list[str], frozenset[str]]:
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
            if abs(new_w - old_w) >= weight_drop_pct:
                diffs.append(f"{k}: {old_w:.1f}%→{new_w:.1f}%")
                touched.add(k)
        return diffs, frozenset(touched)

    @staticmethod
    def _eval_watched_constituent_diffs(
        prev_map: dict[str, float],
        curr_map: dict[str, float],
        weight_drop_pct: float,
        watch_constituents: frozenset[str],
    ) -> tuple[list[str], frozenset[str]]:
        """P0-3：watch_constituents 模式统一产出 (diffs, debounce_sig)，保证 bool(diffs) == bool(debounce_sig)。"""
        prev_active = {k for k, v in prev_map.items() if v > 0.0}
        curr_active = {k for k, v in curr_map.items() if v > 0.0}
        common_active = prev_active & curr_active
        active_set_changed = prev_active != curr_active
        sum_prev_common = sum(prev_map[k] for k in common_active)
        sum_curr_common = sum(curr_map[k] for k in common_active)

        diffs: list[str] = []
        sig: set[str] = set()
        for k in sorted(watch_constituents):
            old_w = prev_map.get(k, 0.0)
            new_w = curr_map.get(k, 0.0)
            if old_w <= 0.0 and new_w <= 0.0:
                continue
            if old_w <= 0.0 and new_w > 0.0:
                diffs.append(f"{k}: 0.0%→{new_w:.1f}%")
                sig.add(f"w+:{k}")
                continue
            if old_w > 0.0 and new_w <= 0.0:
                diffs.append(f"{k}: {old_w:.1f}%→0.0%")
                sig.add(f"w-:{k}")
                continue
            if (
                active_set_changed
                and len(common_active) >= 2
                and min(sum_prev_common, sum_curr_common) >= 50.0
            ):
                old_rel = old_w / sum_prev_common * 100.0
                new_rel = new_w / sum_curr_common * 100.0
                if abs(new_rel - old_rel) >= weight_drop_pct:
                    diffs.append(f"{k}: {old_w:.1f}%→{new_w:.1f}%")
                    sig.add(f"w+:{k}" if new_rel > old_rel else f"w-:{k}")
            else:
                if abs(new_w - old_w) >= weight_drop_pct:
                    diffs.append(f"{k}: {old_w:.1f}%→{new_w:.1f}%")
                    sig.add(f"w+:{k}" if new_w > old_w else f"w-:{k}")
        return diffs, frozenset(sig)

    def _eval_s1_for_exchange(
        self,
        state: SymbolSentinelState,
        view: SentinelMarketView,
        cfg: ArbSentinelConfig,
        ex: str,
        curr_map: dict[str, float],
        now: float,
        *,
        is_fresh: bool = True,
    ) -> SentinelAlertEvent | None:
        """S1 成分异动连续 2 轮确认防抖：过滤单拍 REST 丢源/被动归一化漂移毛刺，仅连续 2 轮独立相关偏离才告警。"""
        prev_map = state.comp_ref.get(ex)
        if prev_map is None:
            if not is_fresh:
                return None
            state.comp_ref[ex] = dict(curr_map)
            q_init = view.perps.get(ex)
            if q_init is not None and q_init.index is not None and isfinite(q_init.index) and q_init.index > 0:
                state.comp_ref_index[ex] = q_init.index
            else:
                state.comp_ref_index.pop(ex, None)
            gap_init, _ = self._calc_index_gap_vs_low_peer(view, ex)
            if gap_init is not None:
                state.comp_ref_index_gap[ex] = gap_init
            else:
                state.comp_ref_index_gap.pop(ex, None)
            state.comp_pending_diff.pop(ex, None)
            return None

        eff_constituents = cfg.effective_constituents()
        if eff_constituents is not None:
            diffs, watched_sig = self._eval_watched_constituent_diffs(
                prev_map, curr_map, cfg.weight_drop_pct, eff_constituents
            )
        else:
            diffs, _ = self._compute_s1_comp_diffs(prev_map, curr_map, cfg.weight_drop_pct)
            watched_sig = None

        if not diffs:
            if is_fresh:
                state.comp_pending_diff.pop(ex, None)
                if ex not in state.comp_ref_index or ex not in state.comp_ref_index_gap:
                    q_ok = view.perps.get(ex)
                    if ex not in state.comp_ref_index and q_ok is not None and q_ok.index is not None and isfinite(q_ok.index) and q_ok.index > 0:
                        state.comp_ref_index[ex] = q_ok.index
                    if ex not in state.comp_ref_index_gap:
                        gap_ok, _ = self._calc_index_gap_vs_low_peer(view, ex)
                        if gap_ok is not None:
                            state.comp_ref_index_gap[ex] = gap_ok
            return None

        pending = state.comp_pending_diff.get(ex)
        if not is_fresh:
            # 非新鲜成分拍：仅允许已达 streak>=2 且未超 TTL 的待提交项复用 latest_constituents 重试投递（不递增 streak、不刷新时间戳）
            if (
                pending is None
                or pending[1] < S1_COMP_CONFIRM_POLLS
                or (now - pending[2]) > S1_COMP_PENDING_TTL_SECONDS
            ):
                return None
        else:
            debounce_sig = (
                watched_sig
                if watched_sig is not None
                else extract_comp_debounce_signature(
                    prev_map,
                    curr_map,
                    weight_drop_pct=cfg.weight_drop_pct,
                )
            )
            if (
                pending is not None
                and (now - pending[2]) <= S1_COMP_PENDING_TTL_SECONDS
                and bool(pending[0] & debounce_sig)
            ):
                streak = pending[1] + 1
                first_seen_ts = pending[2]
            else:
                streak = 1
                first_seen_ts = now

            state.comp_pending_diff[ex] = (debounce_sig, streak, first_seen_ts)
            if streak < S1_COMP_CONFIRM_POLLS:
                return None

        sym = view.symbol
        ex_name = _ex_label(ex)
        q = view.perps[ex]
        curr_gap, min_peer_idx = self._calc_index_gap_vs_low_peer(view, ex)
        prev_gap = state.comp_ref_index_gap.get(ex)
        prev_idx = state.comp_ref_index.get(ex)
        gap_narrowed = (prev_gap - curr_gap) if (prev_gap is not None and curr_gap is not None) else None
        ref_idx = prev_idx if (prev_idx is not None and isfinite(prev_idx) and prev_idx > 0) else q.index

        low_source_restored = False
        low_source_removed = False
        high_source_removed = False
        deriv_source_added = False
        all_src_keys = set(prev_map) | set(curr_map)
        for src_k in all_src_keys:
            old_w = float(prev_map.get(src_k, 0.0))
            new_w = float(curr_map.get(src_k, 0.0))
            norm_src = normalize_constituent_source_key(src_k)
            if old_w <= 0.0 and new_w > 0.0 and norm_src.endswith("_future"):
                deriv_source_added = True
            src_ex = norm_src[:-7] if norm_src.endswith("_future") else norm_src
            if src_ex == ex:
                continue
            src_q = view.perps.get(src_ex)
            src_idx = (
                src_q.index
                if (src_q is not None and src_q.index is not None and isfinite(src_q.index) and src_q.index > 0)
                else None
            )
            if src_idx is None:
                continue
            if ref_idx is not None and ref_idx > 0 and max(src_idx, ref_idx) / min(src_idx, ref_idx) >= 3.0:
                continue
            is_low_source = bool(ref_idx is not None and ref_idx > 0 and src_idx <= ref_idx * 0.99)
            is_high_source = bool(min_peer_idx is not None and min_peer_idx > 0 and src_idx >= min_peer_idx * 1.015)
            if old_w <= 0.0 and new_w > 0.0 and is_low_source:
                low_source_restored = True
            elif old_w > 0.0 and new_w <= 0.0:
                if is_low_source:
                    low_source_removed = True
                elif is_high_source:
                    high_source_removed = True

        short_toxic, _, _ = self._short_leg_toxicity(q)

        # 三档方向与实效分类（仅在具备同行指数差时降噪/判反向；单所孤立样本保持原 P0 兼容）：
        # ③ 反向断锚恶化：低价基准被踢出且指数差扩大 / 无基线时新混入合约源且指数差 >=1.5% / 无低价源恢复且指数差扩大 >=1.0%
        is_adverse = curr_gap is not None and (
            (
                low_source_removed
                and (
                    (gap_narrowed is not None and gap_narrowed <= -0.3)
                    or (prev_gap is None and curr_gap >= 1.5)
                )
            )
            or (prev_gap is None and deriv_source_added and curr_gap >= 1.5)
            or ((not low_source_restored) and gap_narrowed is not None and gap_narrowed <= -1.0)
        )
        # ① 真回归拐点：解耦 short_toxic（TWAP 费率在回归后头几分钟必滞后为高负费，绝不能把真回归降 P1 吞进 300s 冷却），
        # 仅由 _recommend_action_for_short 对毒费率/深负溢价硬熔断「立刻点启」；
        # 凡同行指数差实质收窄 >=1.0% 且非反向（含剔除自源/外部现货源或非零大幅调权）一律维持 P0！
        idx_dropped_from_ref = bool(
            prev_idx is not None and isfinite(prev_idx) and prev_idx > 0
            and q.index is not None and isfinite(q.index) and q.index > 0
            and q.index <= prev_idx * 0.99
        )
        is_true_regression = (
            curr_gap is None
            or (
                not is_adverse
                and (
                    (gap_narrowed is not None and gap_narrowed >= 1.0)
                    or (
                        prev_gap is None
                        and (low_source_restored or high_source_removed or idx_dropped_from_ref or curr_gap < 1.0)
                    )
                    or ((low_source_restored or high_source_removed) and curr_gap < 1.0)
                )
            )
        )

        if is_adverse:
            cooldown_key = f"S1_comp_{ex}"
            cooldown_sec = 45.0
            code = f"S1_COMP_ADVERSE_{ex.upper()}"
            title = f"⚠️【成分反向偏离】[{sym}] {ex_name} 指数成分异动（利空空头/断锚加剧）：{'; '.join(diffs[:3])}"
            priority = "high"
            kind = "arb_sentinel"
            level = "urgent"
            gap_note = (
                f"相对低价同行指数差 {prev_gap:+.2f}%→{curr_gap:+.2f}%（扩大 {abs(gap_narrowed):.2f}%）"
                if (prev_gap is not None and curr_gap is not None and gap_narrowed is not None)
                else (f"相对低价同行指数差 {curr_gap:+.2f}%" if curr_gap is not None else "指数差扩大")
            )
            action = (
                f"⚠️ 成分反向偏离（利空空头/断锚加剧）：{ex_name} {gap_note}，"
                f"严禁按回归思路追空 {ex_name}（持空单者注意核查风控与溢价）！"
            )
        elif is_true_regression:
            cooldown_key = f"S1_comp_{ex}"
            cooldown_sec = 45.0
            code = f"S1_COMP_{ex.upper()}"
            title = f"🚨【P0 变盘】[{sym}] {ex_name} 指数成分异动：{'; '.join(diffs[:3])}"
            priority = "critical"
            kind = "arb_sentinel"
            level = "urgent"
            action = self._recommend_action_for_short(view, ex)
        else:
            # ② 高价池边缘抖动 / 无实质回归：使用独立 P1 冷却键（300s），避免吞掉随后真回归 P0
            cooldown_key = f"S1_comp_p1_{ex}"
            cooldown_sec = 300.0
            code = f"S1_COMP_JITTER_{ex.upper()}"
            title = f"ℹ️【P1 成分抖动】[{sym}] {ex_name} 指数成分变动：{'; '.join(diffs[:3])}"
            priority = "high"
            kind = "price_watch"
            level = "normal"
            if short_toxic:
                action = self._recommend_action_for_short(view, ex)
            else:
                narrow_txt = (
                    f"指数差仅收窄 {gap_narrowed:+.2f}%（当前 {curr_gap:+.2f}%）"
                    if (gap_narrowed is not None and curr_gap is not None)
                    else (f"当前相对低价同行指数差 {curr_gap:+.2f}%" if curr_gap is not None else "未见实质收窄")
                )
                action = f"未确认低价基准实质回归（{narrow_txt}），已降级 P1 抖动记录，暂勿追空 {ex_name}。"

        if not self._can_fire(state, cooldown_key, now, cooldown_sec):
            if code.startswith("S1_COMP_JITTER_"):
                # P1 冷却抑制时静默推进基线并清 pending，杜绝借壳破防抖、90s 循环快轮询及过期陈旧补发
                state.comp_ref[ex] = dict(curr_map)
                if q.index is not None and isfinite(q.index) and q.index > 0:
                    state.comp_ref_index[ex] = q.index
                else:
                    state.comp_ref_index.pop(ex, None)
                if curr_gap is not None and isfinite(curr_gap):
                    state.comp_ref_index_gap[ex] = curr_gap
                else:
                    state.comp_ref_index_gap.pop(ex, None)
                state.comp_pending_diff.pop(ex, None)
            # P0 / 反向偏离冷却期内严禁静默覆写 comp_ref 吞告警，保留待确认态待冷却后复核
            return None

        gap_detail = ""
        if prev_gap is not None and curr_gap is not None:
            gap_detail = f"，同行指数差 {prev_gap:+.2f}%→{curr_gap:+.2f}%"
        elif curr_gap is not None:
            gap_detail = f"，同行指数差 {curr_gap:+.2f}%"

        def _commit_s1(
            _ex: str = ex,
            _cm: dict[str, float] = dict(curr_map),
            _ck: str = cooldown_key,
            _t: float = now,
            _idx: float | None = q.index,
            _gap: float | None = curr_gap,
        ) -> None:
            state.comp_ref[_ex] = dict(_cm)
            if _idx is not None and isfinite(_idx) and _idx > 0:
                state.comp_ref_index[_ex] = _idx
            else:
                state.comp_ref_index.pop(_ex, None)
            if _gap is not None and isfinite(_gap):
                state.comp_ref_index_gap[_ex] = _gap
            else:
                state.comp_ref_index_gap.pop(_ex, None)
            state.last_fired[_ck] = _t
            state.comp_pending_diff.pop(_ex, None)

        return SentinelAlertEvent(
            code=code,
            title=title,
            priority=priority,
            detail=(
                f"{ex_name} 指数成分变化：{', '.join(diffs)}"
                f"（现指数 {_fmt_px(q.index)}，溢价 {_fmt_pct(q.prem_pct)}{gap_detail}）。"
            ),
            action=action,
            kind=kind,
            level=level,
            commit=_commit_s1,
        )

    def evaluate_symbol(
        self,
        state: SymbolSentinelState,
        view: SentinelMarketView,
        item: ArbSentinelWatchItem,
        *,
        awaiting_first_dw: bool = False,
        fresh_comp_exchanges: set[str] | frozenset[str] | None = None,
    ) -> tuple[list[SentinelAlertEvent], dict[str, float], list[str]]:
        """纯内存 6 路状态机评估：返回 (待投递告警列表, 新增孤岛现货, 消解孤岛现货)。

        所有告警的冷却时间与一次性状态跃迁全部封装在 ev.commit 中，仅当投递确认成功时提交。
        fresh_comp_exchanges 为 None 时默认本视图所有非空 constituents 均为新拉样本（供单测）；
        运行态由 run_once 精确传入本拍新拉取的交易所集合，防止缓存旧成分被误计为第 2 轮确认。
        """
        cfg = item.config
        eff_exchanges = cfg.effective_exchanges()
        eff_signals = cfg.effective_signals()
        now = view.ts
        sym = view.symbol

        # 清理超期未确认的待复核项（以首次观测时间计算 90s TTL，防无通知器/通道故障永久锁 8s 死循环）
        for stale_ex in [
            k for k, (_, _, first_ts) in state.comp_pending_diff.items()
            if (now - first_ts) > S1_COMP_PENDING_TTL_SECONDS
        ]:
            state.comp_pending_diff.pop(stale_ex, None)

        if not state.initialized:
            # 该币永续行情尚未采集到时暂缓建线，防推送「0 所实时盯盘」残缺上线卡或误删持久化基线
            if not view.perps:
                return [], {}, []
            preseeded_comp_exchanges = set(state.comp_ref.keys())
            added, removed = self._seed_baseline(state, view, item)
            events: list[SentinelAlertEvent] = []
            if state.pending_startup_alert and not awaiting_first_dw:
                events.append(self._build_startup_event(view, state, cfg))
            # P1-5：[转固定] 若继承了热池旧成分基线，首拍建线后走 S1 防抖状态机接力（第 1 轮挂待确认并 8s 复核）
            if preseeded_comp_exchanges and "S1" in eff_signals:
                for ex in sorted(preseeded_comp_exchanges):
                    if ex not in eff_exchanges:
                        continue
                    q = view.perps.get(ex)
                    if q is None or not q.constituents:
                        continue
                    is_fresh = fresh_comp_exchanges is None or ex in fresh_comp_exchanges
                    ev_s1 = self._eval_s1_for_exchange(
                        state, view, cfg, ex, dict(q.constituents), now, is_fresh=is_fresh,
                    )
                    if ev_s1 is not None:
                        events.append(ev_s1)
            return events, added, removed

        events = []
        added_isolated: dict[str, float] = {}
        removed_isolated: list[str] = []

        if state.pending_startup_alert and not awaiting_first_dw:
            events.append(self._build_startup_event(view, state, cfg))

        # === S1 (P0): 5 所指数成分集合增删（无条件）或权重变动 >= weight_drop_pct，连续 2 轮独立样本确认后告警 ===
        if "S1" in eff_signals:
            for ex, q in view.perps.items():
                if ex not in eff_exchanges or not q.constituents:
                    continue
                is_fresh = fresh_comp_exchanges is None or ex in fresh_comp_exchanges
                ev_s1 = self._eval_s1_for_exchange(
                    state, view, cfg, ex, dict(q.constituents), now, is_fresh=is_fresh,
                )
                if ev_s1 is not None:
                    events.append(ev_s1)

        # === S2 (P0): 深度溢价骤缩（|prem|>=15% -> <=9%）或 3m 急缩（>=11% 缩 >=8% 至 <=5%）；触发后 15m 重装观察期（|prem|>=18% 连 6 拍重装） ===
        if "S2" in eff_signals:
            for ex, q in view.perps.items():
                if ex not in eff_exchanges:
                    continue
                prem = q.prem_pct
                if prem is None or not isfinite(prem):
                    continue
                hist = state.prem_hist.setdefault(ex, deque(maxlen=45))
                hist.append((now, prem))
                abs_prem = abs(prem)

                rearm_until = state.s2_rearm_until.get(ex)
                if rearm_until is not None:
                    if now < rearm_until:
                        if abs_prem >= 18.0:
                            streak = state.s2_rearm_streak.get(ex, 0) + 1
                            state.s2_rearm_streak[ex] = streak
                            if streak >= S2_REARM_STREAK_REQUIRED:
                                state.deep_prem_venues.add(ex)
                                state.s2_rearm_until.pop(ex, None)
                                state.s2_rearm_streak[ex] = 0
                        else:
                            state.s2_rearm_streak[ex] = 0
                        # 观察期内未重装前禁止重复触发 S2
                        continue
                    else:
                        state.s2_rearm_until.pop(ex, None)
                        state.s2_rearm_streak[ex] = 0

                if abs_prem >= 15.0:
                    state.deep_prem_venues.add(ex)

                snap_from_deep = ex in state.deep_prem_venues and abs_prem <= 9.0
                win_3m = [abs(p) for t, p in hist if now - t <= 180.0]
                max_abs_3m = max(win_3m) if win_3m else abs_prem
                rapid_drop_3m = (
                    max_abs_3m >= 11.0
                    and (max_abs_3m - abs_prem) >= 8.0
                    and abs_prem <= 5.0
                )
                if (snap_from_deep or rapid_drop_3m) and self._can_fire(state, f"S2_prem_{ex}", now, 300.0):
                    ex_name = _ex_label(ex)
                    reason_txt = (
                        f"从极端区间（|溢价|≥15%）骤回至 {prem:+.2f}%"
                        if snap_from_deep
                        else f"3m 内从 {max_abs_3m:.2f}% 急缩 {max_abs_3m - abs_prem:.2f}% 至 {prem:+.2f}%"
                    )

                    def _commit_s2(_ex: str = ex, _t: float = now) -> None:
                        state.deep_prem_venues.discard(_ex)
                        state.s2_rearm_until[_ex] = _t + S2_REARM_WINDOW_SECONDS
                        state.s2_rearm_streak[_ex] = 0
                        state.last_fired[f"S2_prem_{_ex}"] = _t

                    events.append(
                        SentinelAlertEvent(
                            code=f"S2_PREM_SNAP_{ex.upper()}",
                            title=f"🚨【P0 变盘】[{sym}] {ex_name} 溢价骤缩至 {prem:+.2f}%（疑似隐式剔除/脱困）",
                            priority="critical",
                            detail=f"{ex_name} 溢价{reason_txt}（mark {_fmt_px(q.mark)} / index {_fmt_px(q.index)}）。",
                            action=self._recommend_action_for_short(view, ex),
                            kind="arb_sentinel",
                            level="urgent",
                            commit=_commit_s2,
                        )
                    )

        # === S3 (P0): 5 所充提开关恢复（严格仅 prev == "disabled" -> curr in ("enabled", "partial")） ===
        if "S3" in eff_signals:
            reopened_items: list[tuple[str, str, str, str]] = []  # (ex, side, side_label, curr_state)
            for ex, dv in view.dw_venues.items():
                if ex not in eff_exchanges or dv.query_status != "ok":
                    continue
                for side, side_label, curr_state in (
                    ("deposit", "充币", dv.deposit_state),
                    ("withdraw", "提币", dv.withdraw_state),
                ):
                    if curr_state not in ("enabled", "partial", "disabled"):
                        continue
                    k = (ex, side)
                    prev_state = state.dw_prev.get(k)
                    if prev_state is None:
                        state.dw_prev[k] = curr_state
                    elif prev_state == "disabled" and curr_state in ("enabled", "partial"):
                        if self._can_fire(state, f"S3_dw_{ex}_{side}", now, 60.0):
                            reopened_items.append((ex, side, side_label, curr_state))
                        else:
                            state.dw_prev[k] = curr_state
                    else:
                        state.dw_prev[k] = curr_state

            if reopened_items:
                labels = [
                    f"{_ex_label(ex)} {sl}" + ("(部分链)" if cs == "partial" else "")
                    for ex, _, sl, cs in reopened_items
                ]

                def _commit_s3(_items: list[tuple[str, str, str, str]] = list(reopened_items), _t: float = now) -> None:
                    for _ex, _side, _, _cs in _items:
                        state.dw_prev[(_ex, _side)] = _cs
                        state.last_fired[f"S3_dw_{_ex}_{_side}"] = _t

                events.append(
                    SentinelAlertEvent(
                        code="S3_DW_REOPEN",
                        title=f"🚨【P0 终极核爆】[{sym}] 充提已恢复：{', '.join(labels)}",
                        priority="critical",
                        detail=f"检测到 {', '.join(labels)} 由暂停(disabled)转为开放！跨所现货搬砖链路恢复，孤岛溢价将快速砸平。",
                        action=f"全局回归确认！{self._recommend_top_pairs_text(view)}",
                        kind="arb_sentinel",
                        level="urgent",
                        commit=_commit_s3,
                    )
                )

        # === S4 (P1 -> P0): 孤岛现货（>=+15% 连2拍入孤岛 / <+4% 连10拍自动消解 / 预警-崩盘-逼空） ===
        if "S4" in eff_signals:
            med = view.perp_median_price()
            # 延迟核验重启首拍时现货暂缺的持久化基线：仅观测到真实报价与中位价才决定恢复或淘汰
            for p_ex, (p_base, p_miss) in list(state.pending_persisted_spots.items()):
                if p_ex not in eff_exchanges:
                    continue
                p_px = view.spots.get(p_ex)
                if p_px is not None and med is not None and med > 0:
                    state.pending_persisted_spots.pop(p_ex, None)
                    if (p_px - med) / med * 100.0 >= S4_ISOLATED_ENTRY_PCT:
                        state.isolated_spots[p_ex] = p_base
                    else:
                        removed_isolated.append(p_ex)
                else:
                    next_miss = p_miss + 1
                    if next_miss >= S4_PERSISTED_SPOT_MISS_LIMIT:
                        state.pending_persisted_spots.pop(p_ex, None)
                        removed_isolated.append(p_ex)
                    else:
                        state.pending_persisted_spots[p_ex] = (p_base, next_miss)

            for ex, px in view.spots.items():
                if ex not in eff_exchanges:
                    continue
                hist = state.spot_hist.setdefault(ex, deque(maxlen=80))
                hist.append((now, px))
                dev_pct = ((px - med) / med * 100.0) if (med and med > 0) else None

                if ex not in state.isolated_spots:
                    if dev_pct is not None and dev_pct >= S4_ISOLATED_ENTRY_PCT:
                        streak = state.spot_iso_entry_streak.get(ex, 0) + 1
                        state.spot_iso_entry_streak[ex] = streak
                        if streak >= S4_ISOLATED_ENTRY_STREAK:
                            state.isolated_spots[ex] = px
                            state.spot_iso_entry_streak[ex] = 0
                            state.spot_dissolve_streak[ex] = 0
                            added_isolated[ex] = px
                    else:
                        state.spot_iso_entry_streak[ex] = 0
                    continue

                # 已在孤岛集合内：检测回落 < +4% 连 10 拍自动消解
                if dev_pct is not None and dev_pct < S4_ISOLATED_DISSOLVE_PCT:
                    d_streak = state.spot_dissolve_streak.get(ex, 0) + 1
                    state.spot_dissolve_streak[ex] = d_streak
                    if d_streak >= S4_ISOLATED_DISSOLVE_STREAK:
                        state.isolated_spots.pop(ex, None)
                        state.spot_dissolve_streak.pop(ex, None)
                        state.spot_warn_streak.pop(ex, None)
                        state.spot_crash_streak.pop(ex, None)
                        state.spot_squeeze_streak.pop(ex, None)
                        removed_isolated.append(ex)
                        continue
                else:
                    state.spot_dissolve_streak[ex] = 0

                base_px = state.isolated_spots[ex]
                from_base_pct = (px - base_px) / base_px * 100.0 if base_px > 0 else 0.0
                win_5m = [v for t, v in hist if now - t <= 300.0]
                hi_5m = max(win_5m) if win_5m else px
                drop_5m_pct = (px - hi_5m) / hi_5m * 100.0 if hi_5m > 0 else 0.0

                state.spot_crash_streak[ex] = (
                    state.spot_crash_streak.get(ex, 0) + 1
                    if from_base_pct <= -cfg.spot_crash_drop_pct
                    else 0
                )
                state.spot_warn_streak[ex] = (
                    state.spot_warn_streak.get(ex, 0) + 1
                    if from_base_pct <= -cfg.spot_warn_drop_pct
                    else 0
                )
                state.spot_squeeze_streak[ex] = (
                    state.spot_squeeze_streak.get(ex, 0) + 1
                    if from_base_pct >= cfg.spot_squeeze_pct
                    else 0
                )

                ex_name = _ex_label(ex)
                is_crash = state.spot_crash_streak[ex] >= 2 or drop_5m_pct <= -cfg.spot_5m_crash_pct
                if is_crash:
                    ck = f"S4_crash_{ex}"
                    if self._can_fire(state, ck, now, 300.0):
                        def _commit_s4_crash(_ck: str = ck, _t: float = now) -> None:
                            state.last_fired[_ck] = _t

                        events.append(
                            SentinelAlertEvent(
                                code=f"S4_SPOT_CRASH_{ex.upper()}",
                                title=f"🚨【P0 抢跑】[{sym}] {ex_name} 孤岛现货暴跌至 {_fmt_px(px)}（较基线 {from_base_pct:+.1f}% / 5m {drop_5m_pct:+.1f}%）",
                                priority="critical",
                                detail=(
                                    f"{ex_name} 孤岛现货从基线 {_fmt_px(base_px)} 急跌至 {_fmt_px(px)}"
                                    f"（5m 最高 {_fmt_px(hi_5m)}），通常领先充提开关与公告 1~3 分钟！"
                                ),
                                action=f"立即核对现货卖盘，抢跑入场！{self._recommend_top_pairs_text(view)}",
                                kind="arb_sentinel",
                                level="urgent",
                                commit=_commit_s4_crash,
                            )
                        )
                elif state.spot_warn_streak[ex] >= 2:
                    ck = f"S4_warn_{ex}"
                    if self._can_fire(state, ck, now, 600.0):
                        def _commit_s4_warn(_ck: str = ck, _t: float = now) -> None:
                            state.last_fired[_ck] = _t

                        events.append(
                            SentinelAlertEvent(
                                code=f"S4_SPOT_WARN_{ex.upper()}",
                                title=f"⚠️【P1 预警】[{sym}] {ex_name} 孤岛现货回落 {from_base_pct:+.1f}% → {_fmt_px(px)}",
                                priority="high",
                                detail=f"{ex_name} 孤岛现货连续 2 拍较基线（{_fmt_px(base_px)}）跌超 {cfg.spot_warn_drop_pct:.0f}%，疑似筹码松动。",
                                action=f"打开 Astro 就位，盯紧 {self._recommend_top_pairs_text(view)}",
                                kind="price_watch",
                                level="normal",
                                commit=_commit_s4_warn,
                            )
                        )
                elif state.spot_squeeze_streak[ex] >= 2:
                    ck = f"S4_sqz_{ex}"
                    if self._can_fire(state, ck, now, 600.0):
                        def _commit_s4_sqz(_ck: str = ck, _t: float = now) -> None:
                            state.last_fired[_ck] = _t

                        events.append(
                            SentinelAlertEvent(
                                code=f"S4_SPOT_SQUEEZE_{ex.upper()}",
                                title=f"⚠️【P1 风险】[{sym}] {ex_name} 孤岛现货逼空拉涨 {from_base_pct:+.1f}% → {_fmt_px(px)}",
                                priority="high",
                                detail=f"{ex_name} 孤岛现货大幅拉涨，将抬高锚定该现货的合约指数与标记价，放大空单假浮亏。",
                                action=f"切勿提前偷跑空锚定 {ex_name} 现货的合约腿，注意保证金余量。",
                                kind="price_watch",
                                level="normal",
                                commit=_commit_s4_sqz,
                            )
                        )

        dt_utc = datetime.fromtimestamp(now, UTC)
        top_pair = view.top_regression_pairs(1)

        # === S5 (P0 / P1): 周期切换（避开整点 :00:00~:00:25 + 连 2 拍且间隔 >= 8s） & 1h 极端负费率失速 ===
        if "S5" in eff_signals:
            in_hourly_blackout = dt_utc.minute == 0 and dt_utc.second <= 25
            cheapest_ex = top_pair[0][0] if top_pair else None

            for ex, q in view.perps.items():
                if ex not in eff_exchanges:
                    continue
                ex_name = _ex_label(ex)
                if not in_hourly_blackout and q.interval_h is not None:
                    prev_i = state.interval_ref.get(ex)
                    if prev_i is None:
                        state.interval_ref[ex] = q.interval_h
                        state.interval_pending.pop(ex, None)
                    elif abs(q.interval_h - prev_i) <= 0.4:
                        state.interval_pending.pop(ex, None)
                    else:
                        pending = state.interval_pending.get(ex)
                        if pending is None or abs(pending[0] - q.interval_h) > 0.4:
                            state.interval_pending[ex] = (q.interval_h, now)
                        elif (now - pending[1]) >= S5_INTERVAL_CONFIRM_SECONDS:
                            is_shorten = q.interval_h < prev_i - 0.4
                            ck = f"S5_short_{ex}" if is_shorten else f"S5_long_{ex}"
                            if self._can_fire(state, ck, now, 120.0):
                                new_iv = q.interval_h

                                def _commit_s5_iv(_ex: str = ex, _iv: float = new_iv, _ck: str = ck, _t: float = now) -> None:
                                    state.interval_ref[_ex] = _iv
                                    state.interval_pending.pop(_ex, None)
                                    state.last_fired[_ck] = _t

                                if is_shorten:
                                    is_low_leg = ex == cheapest_ex
                                    events.append(
                                        SentinelAlertEvent(
                                            code=f"S5_INT_SHORT_{ex.upper()}",
                                            title=(
                                                f"⚡【P1 利好】[{sym}] 低价多腿 {ex_name} 缩频：{prev_i:g}h → {q.interval_h:g}h"
                                                if is_low_leg
                                                else f"🚨【P0 规则突变】[{sym}] {ex_name} 费率周期缩频：{prev_i:g}h → {q.interval_h:g}h！"
                                            ),
                                            priority="high" if is_low_leg else "critical",
                                            detail=f"{ex_name} 结算周期缩短至 {q.interval_h:g}h（当前费率 {_fmt_pct(q.fr_pct)}）。",
                                            action=(
                                                f"利好【多 {ex_name}】收息翻倍、推高盘面加速收敛！"
                                                if is_low_leg
                                                else f"警惕！{ex_name} 改走高频费率逼收敛路线，严禁盲目空 {ex_name} 防高频付息反杀！"
                                            ),
                                            kind="price_watch" if is_low_leg else "arb_sentinel",
                                            level="normal" if is_low_leg else "urgent",
                                            commit=_commit_s5_iv,
                                        )
                                    )
                                else:
                                    events.append(
                                        SentinelAlertEvent(
                                            code=f"S5_INT_LONG_{ex.upper()}",
                                            title=f"🚨【P0 变盘】[{sym}] {ex_name} 周期恢复拉长：{prev_i:g}h → {q.interval_h:g}h！",
                                            priority="critical",
                                            detail=f"{ex_name} 脱离高频结算恢复至 {q.interval_h:g}h，抢息溢价支柱消失！",
                                            action=f"立即平掉吃息多 {ex_name} 仓位；{self._recommend_action_for_short(view, ex)}",
                                            kind="arb_sentinel",
                                            level="urgent",
                                            commit=_commit_s5_iv,
                                        )
                                    )
                            else:
                                state.interval_ref[ex] = q.interval_h
                                state.interval_pending.pop(ex, None)

                if q.interval_h == 1.0 and q.fr_pct is not None:
                    if q.fr_pct <= -1.3:
                        state.extreme_1h_venues.add(ex)
                    elif ex in state.extreme_1h_venues and q.fr_pct >= -0.8:
                        ck = f"S5_fade_{ex}"
                        if self._can_fire(state, ck, now, 300.0):
                            def _commit_s5_fade(_ex: str = ex, _ck: str = ck, _t: float = now) -> None:
                                state.extreme_1h_venues.discard(_ex)
                                state.last_fired[_ck] = _t

                            events.append(
                                SentinelAlertEvent(
                                    code=f"S5_FR_FADE_{ex.upper()}",
                                    title=f"🚨【P0 变盘】[{sym}] {ex_name} 1h 费率骤降至 {q.fr_pct:+.2f}%",
                                    priority="critical",
                                    detail=f"{ex_name} 1h 费率从 ≤-1.3% 骤回至 {q.fr_pct:+.2f}%（当前溢价 {_fmt_pct(q.prem_pct)}），高负费率支撑明显松动。",
                                    action=f"若有吃息多 {ex_name} 单立即平仓止损；同时关注 {self._recommend_action_for_short(view, ex)}",
                                    kind="arb_sentinel",
                                    level="urgent",
                                    commit=_commit_s5_fade,
                                )
                            )
                        else:
                            state.extreme_1h_venues.discard(ex)

        # === S6a (P1): 整点吃息卡点（Huice v2.3 m02 C-03 解耦：默认关闭 S6；1h 白名单 :46~:48，:55~:59 硬静默） ===
        if "S6" in eff_signals:
            from app.services.huice_v23.m02_tradfi_calendar_and_session_reset import (
                evaluate_sentinel_s6_window,
            )

            dt_utc8 = dt_utc.astimezone(UTC) + timedelta(hours=8)
            hour_bucket = dt_utc8.strftime("%Y%m%d%H")
            s6_enabled = bool(getattr(getattr(self, "settings", None), "enable_s6_pre_hour_snipe", False))
            snipe = view.best_funding_snipe_pair()
            s6_action = evaluate_sentinel_s6_window(
                dt_utc8.minute,
                dom_interval_hours=1,
                whitelist_passed=bool(snipe is not None and s6_enabled),
                s6_feature_enabled=s6_enabled,
            )
            if (
                s6_action in ("S6_PRE_HOUR_SNIPE_ALLOW", "MODE2_LOCKED_TWAP_4H_ALLOW")
                and state.last_hour_snipe_bucket != hour_bucket
            ):
                if (
                    snipe is not None
                    and snipe[2] <= cfg.snipe_max_spread_pct
                    and (not cfg.watch_exchanges or snipe[0] in eff_exchanges or snipe[1] in eff_exchanges)
                ):
                    confirmed_dw = [
                        dv for dv in view.dw_venues.values() if dv.query_status == "ok"
                    ]
                    any_open_or_partial = any(
                        dv.deposit_state in ("enabled", "partial")
                        or dv.withdraw_state in ("enabled", "partial")
                        for dv in confirmed_dw
                    )
                    explicitly_disabled = {
                        dv.exchange
                        for dv in confirmed_dw
                        if dv.deposit_state == "disabled" and dv.withdraw_state == "disabled"
                    }
                    iso_keys = set(state.isolated_spots.keys())
                    dw_fail_closed_ok = (
                        not any_open_or_partial
                        and len(explicitly_disabled) >= 2
                        and iso_keys.issubset(explicitly_disabled)
                    )
                    spot_intact = all(
                        (ex in view.spots)
                        and base_px > 0
                        and ((view.spots[ex] - base_px) / base_px * 100.0 > -cfg.spot_warn_drop_pct)
                        for ex, base_px in state.isolated_spots.items()
                    )
                    if dw_fail_closed_ok and spot_intact:
                        mins_left = 60 - dt_utc8.minute
                        l_name, s_name = _ex_label(snipe[0]), _ex_label(snipe[1])

                        def _commit_s6a(_hb: str = hour_bucket) -> None:
                            state.last_hour_snipe_bucket = _hb

                        events.append(
                            SentinelAlertEvent(
                                code="S6_PRE_HOUR_SNIPE",
                                title=f"🎯【P1 整点卡点】[{sym}] 剩 {mins_left}m：多{l_name}/空{s_name} 价差 {snipe[2]:.2f}%（净息 +{snipe[3]:.2f}%/h）",
                                priority="high",
                                detail=(
                                    f"距整点结算仅剩 {mins_left} 分钟，同源指数反开对【多 {l_name} / 空 {s_name}】成本回落至 {snipe[2]:.2f}%"
                                    f"（≤{cfg.snipe_max_spread_pct:.1f}%），每小时净收息约 +{snipe[3]:.2f}%，孤岛现货与 {len(explicitly_disabled)} 所停充提核验一致。"
                                ),
                                action=f"若想短博吃息：可小仓位（500~1000U / 2x）卡点反开【多 {l_name} / 空 {s_name}】，秒吃整点息把回本压到 ~1.5~2h！",
                                kind="price_watch",
                                level="normal",
                                commit=_commit_s6a,
                            )
                        )

            # === S6b (P1): 主回归对 3m 急缩 >= spread_rush_3m_pct（历史高点仅从双腿均在线的记录提取，防单所掉线跨对假告警） ===
            if top_pair:
                lo_ex, hi_ex, sp, _ = top_pair[0]
                state.top_spread_hist.append((now, lo_ex, hi_ex, sp))
                if not cfg.watch_exchanges or lo_ex in eff_exchanges or hi_ex in eff_exchanges:
                    win_3m = [
                        v
                        for t, h_lo, h_hi, v in state.top_spread_hist
                        if (now - t <= 180.0) and (h_lo in view.perps) and (h_hi in view.perps)
                    ]
                    hi_3m = max(win_3m) if win_3m else sp
                    drop_3m = sp - hi_3m
                    ck = "S6_spread_rush"
                    if drop_3m <= -cfg.spread_rush_3m_pct and self._can_fire(state, ck, now, 600.0):
                        def _commit_s6b(_ck: str = ck, _t: float = now) -> None:
                            state.last_fired[_ck] = _t

                        events.append(
                            SentinelAlertEvent(
                                code="S6_SPREAD_RUSH",
                                title=f"⚡【P1 盘面抢跑】[{sym}] 多{_ex_label(lo_ex)}/空{_ex_label(hi_ex)} 价差 3m 急缩 {drop_3m:+.2f}% → {sp:.2f}%",
                                priority="high",
                                detail=f"主回归对价差从 3 分钟高点 {hi_3m:.2f}% 急缩至 {sp:.2f}%，可能有先行资金在公告前抢跑收敛。",
                                action="立即看盘口与孤岛现货，确认是否抢跑入场或收紧埋伏阈值！",
                                kind="price_watch",
                                level="normal",
                                commit=_commit_s6b,
                            )
                        )

        return events, added_isolated, removed_isolated

    def _update_runtime_display(self, state: SymbolSentinelState, view: SentinelMarketView, now_dt: datetime) -> None:
        state.last_tick_at = now_dt
        state.last_spots = dict(view.spots)
        state.last_perp_median = view.perp_median_price()
        state.last_perps = [
            {
                "exchange": q.exchange,
                "bid": q.bid,
                "ask": q.ask,
                "mark": q.mark,
                "index": q.index,
                "prem_pct": round(q.prem_pct, 2) if q.prem_pct is not None else None,
                "fr_pct": round(q.fr_pct, 4) if q.fr_pct is not None else None,
                "interval_h": q.interval_h,
            }
            for q in sorted(view.perps.values(), key=lambda x: x.bid, reverse=True)
        ]
        state.last_top_pairs = [
            {
                "long_exchange": lo,
                "short_exchange": hi,
                "open_spread_pct": round(sp, 2),
                "net_fr_per_h_pct": round(nf, 4) if nf is not None else None,
            }
            for lo, hi, sp, nf in view.top_regression_pairs(3)
        ]
        snipe = view.best_funding_snipe_pair()
        state.last_snipe_pair = (
            {
                "long_exchange": snipe[0],
                "short_exchange": snipe[1],
                "rev_open_cost_pct": round(snipe[2], 2),
                "net_receive_per_h_pct": round(snipe[3], 2),
            }
            if snipe is not None
            else None
        )

    async def _deliver_event(
        self,
        ev: SentinelAlertEvent,
        view: SentinelMarketView,
        state: SymbolSentinelState,
        *,
        rev: int,
        now_dt: datetime,
        item_cfg: ArbSentinelConfig | None = None,
    ) -> bool:
        notifier = self.feishu_notifier
        if notifier is None or not getattr(notifier, "can_send_text", False):
            return False
        text = format_sentinel_alert_text(ev, view, state, item_cfg=item_cfg)
        delivered = await notifier.send_text_confirmed(
            text,
            kind=ev.kind,
            symbol=f"{view.symbol}USDT",
            level=ev.level,
            record_timeout=3.0,
        )
        if not self._is_active_revision(view.symbol, rev):
            return False
        if delivered:
            if ev.commit is not None:
                ev.commit()
            state.recent_alerts.append(
                SentinelAlertRecord(
                    code=ev.code,
                    level=ev.level,
                    title=ev.title,
                    sent_at=now_dt.isoformat(),
                    delivered=True,
                )
            )
        else:
            logger.warning(
                "arb_sentinel alert delivery unconfirmed for %s [%s]; will retry next tick",
                view.symbol,
                ev.code,
            )
        return bool(delivered)

    def _view_from_radar_snapshot(
        self,
        snap: RadarSymbolSnapshot,
        fetched: dict[str, FetchedComponentInfo],
        *,
        manual_state: SymbolSentinelState | None = None,
    ) -> SentinelMarketView:
        perps: dict[str, SentinelPerpQuote] = {}
        for ex, rq in snap.perps.items():
            f_info = fetched.get(ex)
            c_map = dict(f_info.weights) if (f_info is not None and f_info.weights) else {}
            if not c_map and manual_state is not None and ex in manual_state.latest_constituents:
                c_map = dict(manual_state.latest_constituents[ex])
            perps[ex] = SentinelPerpQuote(
                exchange=rq.exchange,
                raw_symbol=rq.raw_symbol,
                bid=rq.bid,
                ask=rq.ask,
                mark=rq.mark,
                index=rq.index,
                prem_pct=rq.prem_pct,
                fr_pct=rq.fr_pct,
                interval_h=rq.interval_h,
                constituents=c_map,
            )
        dw = dict(manual_state.latest_dw_venues) if manual_state is not None else {}
        return SentinelMarketView(
            symbol=snap.symbol,
            ts=snap.ts,
            perps=perps,
            spots=dict(snap.spots),
            dw_venues=dw,
        )

    async def _deliver_radar_plan(
        self,
        plan: RadarAlertPlan,
        snap: RadarSymbolSnapshot,
        fetched: dict[str, FetchedComponentInfo],
        *,
        radar_rev: int,
        manual_state: SymbolSentinelState | None = None,
    ) -> bool:
        notifier = self.feishu_notifier
        if notifier is None or not getattr(notifier, "can_send_text", False):
            return False
        if not self.radar.enabled or self.radar.revision != radar_rev:
            return False
        view = self._view_from_radar_snapshot(snap, fetched, manual_state=manual_state)
        ev = SentinelAlertEvent(
            code=plan.code,
            title=plan.title,
            priority=plan.priority,
            detail=plan.detail,
            action=plan.action,
            kind=plan.kind,
            level=plan.level,
            commit=plan.commit,
            custom_kvs=plan.custom_kvs,
            trigger_exchange=plan.exchange,
        )
        text = format_sentinel_alert_text(ev, view, manual_state)
        delivered = await notifier.send_text_confirmed(
            text,
            kind=ev.kind,
            symbol=f"{plan.symbol}USDT",
            level=ev.level,
            record_timeout=3.0,
        )
        if not self.radar.enabled or self.radar.revision != radar_rev:
            return False
        if delivered:
            plan.commit()
            if manual_state is not None:
                manual_state.recent_alerts.append(
                    SentinelAlertRecord(
                        code=plan.code,
                        level=plan.level,
                        title=plan.title,
                        sent_at=self._now_fn().isoformat(),
                        delivered=True,
                    )
                )
        else:
            logger.warning(
                "arb_sentinel_radar alert delivery unconfirmed for %s [%s]; will retry",
                plan.symbol,
                plan.code,
            )
        return bool(delivered)

    def _lookup_radar_comp_markets(
        self,
        target_symbols: list[str],
        radar_snapshots: dict[str, RadarSymbolSnapshot],
    ) -> dict[str, dict[str, MarketSnapshot]]:
        """P1-4 / P0-2：仅对本拍确定查 REST 的 <=5 个币种按需 O(1) 定位 USDT CEX MarketSnapshot。"""
        out: dict[str, dict[str, MarketSnapshot]] = {}
        for sym in target_symbols:
            snap = radar_snapshots.get(sym)
            if snap is None:
                continue
            sym_mkts: dict[str, MarketSnapshot] = {}
            for ex in RADAR_CEX_EXCHANGES:
                rq = snap.perps.get(ex)
                if rq is None or rq.orig_quote != "USDT":
                    continue
                mkt = self.store.find_market(ex, MarketType.FUTURE, rq.raw_symbol)
                if mkt is not None:
                    sym_mkts[ex] = mkt
            if sym_mkts:
                out[sym] = sym_mkts
        return out

    async def run_once(self, *, run_manual: bool = True, run_radar: bool = True) -> bool:
        """执行单拍监控（供后台循环与单测直接驱动）。

        P0-3：默认无参直驱 100% 兼容 v1 全部既有单测（不设 markets_version 或 8s 阻塞）；
        当无活跃手动哨兵且雷达关闭（或空库无市场）时严格 0 次调用 store.get_all_markets()。
        """
        if not self._cache_loaded:
            await self.load_watch_cache()

        active_items = (
            {sym: item for sym, item in self._watch_cache.items() if item.enabled}
            if run_manual
            else {}
        )
        do_radar = bool(run_radar and self.radar.enabled)
        if not active_items and (not do_radar or self.store.sizes()["all_markets"] == 0):
            return True

        revisions = {sym: self._watch_revisions.get(sym, 0) for sym in active_items}
        radar_rev = self.radar.revision
        now_dt = self._now_fn()
        now_m = self._mono_fn()

        try:
            risk = await self.settings_repo.get_risk_settings()
            ignored_exchanges = frozenset(ex.strip().lower() for ex in risk.ignored_exchanges if ex)
            triage_muted_exchanges = frozenset(
                ex.strip().lower() for ex in getattr(risk, "triage_muted_exchanges", ()) if ex
            )
            excl_syms, _ = extract_active_triage_mutes(
                [],
                now_dt,
                excluded_symbols=getattr(risk, "excluded_symbols", ()),
            )
            muted_only_syms, muted_symbol_exchanges = extract_active_triage_mutes(
                getattr(risk, "big_spread_alert_mutes", ()),
                now_dt,
            )
            muted_symbols = muted_only_syms | excl_syms
            self._cached_ignored_exchanges = ignored_exchanges
            self._cached_triage_muted_exchanges = triage_muted_exchanges
            self._cached_excluded_symbols = excl_syms
            self._cached_muted_symbols = muted_symbols
            self._cached_muted_symbol_exchanges = muted_symbol_exchanges
        except Exception:  # noqa: BLE001 - P1 Fail-Closed：异常时保留上次已确认静音/忽略集合，严禁放开黑名单
            ignored_exchanges = self._cached_ignored_exchanges
            triage_muted_exchanges = self._cached_triage_muted_exchanges
            muted_symbols = self._cached_muted_symbols
            muted_symbol_exchanges = self._cached_muted_symbol_exchanges

        radar_ignored_exchanges = ignored_exchanges | triage_muted_exchanges
        exchange_errors = self.store.get_exchange_errors() if do_radar else {}

        # 单拍最多 1 次读取 SnapshotStore，提取轻量视图/纯标量快照后立刻 del all_markets
        all_markets = self.store.get_all_markets()
        store_has_markets = bool(all_markets)
        views: dict[str, SentinelMarketView] = {}
        ref_markets_by_sym: dict[str, MarketSnapshot | None] = {}
        comp_markets_by_sym: dict[str, dict[str, MarketSnapshot]] = {}
        radar_snapshots: dict[str, RadarSymbolSnapshot] = {}

        if store_has_markets:
            if active_items:
                views, ref_markets_by_sym, comp_markets_by_sym = extract_symbol_views_batch(
                    all_markets,
                    set(active_items.keys()),
                    now_dt=now_dt,
                    ignored_exchanges=ignored_exchanges,
                )
            if do_radar:
                radar_snapshots = extract_radar_market_snapshots(
                    all_markets,
                    now_dt=now_dt,
                    ignored_exchanges=radar_ignored_exchanges,
                    muted_symbols=muted_symbols,
                    muted_symbol_exchanges=muted_symbol_exchanges,
                    exchange_errors=exchange_errors,
                )
        del all_markets

        if not store_has_markets:
            del ref_markets_by_sym, comp_markets_by_sym
            return True

        # 手动哨兵到期调度（按 watch_exchanges / watch_signals 精准瘦身 REST 轮询）
        due_comp_syms: list[str] = []
        due_comp_exchanges: dict[str, frozenset[str]] = {}
        due_dw_syms: list[str] = []
        due_dw_exchanges: dict[str, frozenset[str]] = {}
        dw_venue_set = frozenset(TRIAGE_TRANSFER_EXCHANGES)
        for sym, item in active_items.items():
            st = self._states.setdefault(sym, SymbolSentinelState(symbol=sym))
            if item.config.needs_comp_poll() and now_m >= st.next_comp_poll_at:
                due_comp_syms.append(sym)
                due_comp_exchanges[sym] = item.config.effective_exchanges()
            if item.config.needs_dw_poll() and now_m >= st.next_dw_poll_at:
                due_dw_syms.append(sym)
                eff_sigs = item.config.effective_signals()
                if "S6" not in eff_sigs and item.config.watch_exchanges:
                    due_dw_exchanges[sym] = item.config.effective_exchanges() & dw_venue_set

        due_dw_syms.sort(
            key=lambda s: (
                not self._states[s].pending_startup_alert,
                self._states[s].next_dw_poll_at,
                s,
            )
        )
        dispatched_dw_syms = due_dw_syms[:MAX_DW_POLLS_PER_TICK]

        # 全市场雷达 + 自动热池纯内存扫描与选币
        all_manual_active_syms = frozenset(
            sym for sym, item in self._watch_cache.items() if item.enabled
        )
        sf_candidates = []
        due_hotlist_syms: list[str] = []
        all_idx_devs: dict[str, dict[str, float]] = {}
        if do_radar and radar_snapshots:
            def _manual_s1_recent(sym: str, ex: str, ts_now: float) -> bool:
                st = self._states.get(sym)
                if st is None:
                    return False
                prev_ts = st.last_fired.get(f"S1_comp_{ex}")
                return prev_ts is not None and (ts_now - prev_ts) < RADAR_MANUAL_S1_MUTEX_SECONDS

            sf_candidates, due_hotlist_syms, all_idx_devs = self.radar.scan_and_select(
                radar_snapshots,
                now_dt=now_dt,
                now_m=now_m,
                manual_active_symbols=all_manual_active_syms,
                muted_symbols=muted_symbols,
                manual_s1_recent_fn=_manual_s1_recent,
            )

        sf_syms = [c.symbol for c in sf_candidates]
        radar_comp_targets = list(dict.fromkeys([*sf_syms, *due_hotlist_syms]))
        radar_comp_markets = (
            self._lookup_radar_comp_markets(radar_comp_targets, radar_snapshots)
            if radar_comp_targets
            else {}
        )
        # 若雷达单飞命中某活跃手动哨兵币且同拍手动也到期，仅当单飞覆盖手动所需全部交易所时才复用单飞结果，避免重复拉或漏拉
        sf_sym_set = set(sf_syms)
        sf_covered_exchanges = {
            s: frozenset(radar_comp_markets.get(s, ())) - radar_ignored_exchanges
            for s in sf_sym_set
        }
        manual_only_comp_syms = [
            s
            for s in due_comp_syms
            if (s not in sf_sym_set)
            or not (
                (
                    (due_comp_exchanges.get(s, frozenset()) & frozenset(comp_markets_by_sym.get(s, ())))
                    - ignored_exchanges
                )
                <= sf_covered_exchanges.get(s, frozenset())
            )
        ]

        manual_comp_coro = self._poll_components_for_symbols(
            manual_only_comp_syms,
            comp_markets_by_sym,
            ignored_exchanges=ignored_exchanges,
            allowed_exchanges_by_sym=due_comp_exchanges,
        )
        manual_dw_coro = self._poll_dw_for_symbols(
            dispatched_dw_syms,
            ref_markets_by_sym,
            ignored_exchanges=ignored_exchanges,
            allowed_exchanges_by_sym=due_dw_exchanges or None,
        )
        radar_sf_coro = self._poll_components_detailed(
            sf_syms,
            radar_comp_markets,
            ignored_exchanges=radar_ignored_exchanges,
            per_call_timeout=RADAR_SINGLEFLIGHT_TIMEOUT_SECONDS,
        )
        radar_hot_coro = self._poll_components_detailed(
            due_hotlist_syms,
            radar_comp_markets,
            ignored_exchanges=radar_ignored_exchanges,
        )

        comp_results, dw_results, sf_comp_results, hot_comp_results = await asyncio.gather(
            manual_comp_coro,
            manual_dw_coro,
            radar_sf_coro,
            radar_hot_coro,
        )
        del ref_markets_by_sym, comp_markets_by_sym, radar_comp_markets

        # 将雷达单飞顺带拉回的成分也合入手动到期币视图（零重复 HTTP，且严格限定在该币监控交易所内）
        for sym in due_comp_syms:
            if sym in sf_comp_results and sym not in comp_results:
                sym_allowed = due_comp_exchanges.get(sym)
                merged_sf = {
                    ex: info.weights
                    for ex, info in sf_comp_results[sym].items()
                    if sym_allowed is None or ex in sym_allowed
                }
                if merged_sf:
                    comp_results[sym] = merged_sf

        post_m = self._mono_fn()
        any_manual_delivery_failed = False

        # === 1. 推进手动哨兵状态机 ===
        for sym, item in active_items.items():
            rev = revisions[sym]
            if not self._is_active_revision(sym, rev):
                continue
            st = self._states.get(sym)
            if st is None:
                continue
            view = views[sym]

            fresh_comp_exchanges: set[str] = set()
            if sym in due_comp_syms:
                st.next_comp_poll_at = post_m + COMP_POLL_INTERVAL_SECONDS
                fetched_c = comp_results.get(sym)
                if fetched_c:
                    for ex, wmap in fetched_c.items():
                        st.latest_constituents[ex] = dict(wmap)
                        st.latest_constituents_mono[ex] = post_m
                        fresh_comp_exchanges.add(ex)
            for ex, q in view.perps.items():
                if ex in st.latest_constituents:
                    q.constituents = dict(st.latest_constituents[ex])

            if sym in dispatched_dw_syms:
                st.dw_polled_once = True
                st.next_dw_poll_at = post_m + DW_POLL_INTERVAL_SECONDS
                fetched_dw = dw_results.get(sym)
                if fetched_dw:
                    for ex, dv in fetched_dw.items():
                        st.latest_dw_venues[ex] = dv
            view = replace(view, dw_venues=dict(st.latest_dw_venues))

            sym_dw_targets = due_dw_exchanges.get(sym)
            if sym_dw_targets is None:
                sym_dw_targets = (
                    (item.config.effective_exchanges() & dw_venue_set)
                    if ("S6" not in item.config.effective_signals() and item.config.watch_exchanges)
                    else dw_venue_set
                )
            has_sym_dw = bool(
                self.trade_availability_service is not None
                and any(ex not in ignored_exchanges for ex in sym_dw_targets)
            )
            awaiting_first_dw = bool(
                has_sym_dw and item.config.needs_dw_poll() and not st.dw_polled_once
            )
            events, added_iso, removed_iso = self.evaluate_symbol(
                st,
                view,
                item,
                awaiting_first_dw=awaiting_first_dw,
                fresh_comp_exchanges=fresh_comp_exchanges,
            )
            self._update_runtime_display(st, view, now_dt)

            if added_iso or removed_iso:
                if self._is_active_revision(sym, rev):
                    patched = await self.settings_repo.patch_sentinel_isolated_spots_if_active(
                        sym,
                        added_iso,
                        removed_spots=removed_iso,
                        expected_baseline_epoch=item.baseline_epoch,
                    )
                    if patched and self._is_active_revision(sym, rev):
                        cached = self._watch_cache.get(sym)
                        if cached is not None:
                            next_spots = dict(cached.persisted_isolated_spots)
                            for ex in removed_iso:
                                next_spots.pop(ex, None)
                            for ex, px in added_iso.items():
                                next_spots.setdefault(ex, px)
                            self._watch_cache[sym] = cached.model_copy(
                                update={"persisted_isolated_spots": next_spots}
                            )

            for ev in events:
                if not self._is_active_revision(sym, rev):
                    break
                delivered = await self._deliver_event(
                    ev, view, st, rev=rev, now_dt=now_dt, item_cfg=item.config
                )
                if not delivered:
                    any_manual_delivery_failed = True

            # 在投递提交之后重调度：仅未达确认轮数（streak<2）压至 8s 快速复核；冷却拦截项按冷却结束点复核，防成功投递多刷一拍与冷却期死循环
            if self._is_active_revision(sym, rev) and st.comp_pending_diff:
                has_unconfirmed = any(
                    st_cnt < S1_COMP_CONFIRM_POLLS for _, st_cnt, _ in st.comp_pending_diff.values()
                )
                if has_unconfirmed:
                    st.next_comp_poll_at = min(st.next_comp_poll_at, post_m + S1_COMP_RECHECK_INTERVAL_SECONDS)
                else:
                    now_ts_sym = view.ts
                    cd_delays: list[float] = []
                    for pend_ex in st.comp_pending_diff:
                        last_f = st.last_fired.get(f"S1_comp_{pend_ex}")
                        if last_f is not None:
                            remain = 45.0 - (now_ts_sym - last_f)
                            if remain > 0:
                                cd_delays.append(remain + 0.5)
                    if cd_delays:
                        st.next_comp_poll_at = min(
                            st.next_comp_poll_at,
                            post_m + max(S1_COMP_RECHECK_INTERVAL_SECONDS, min(cd_delays)),
                        )

        if run_manual:
            self._manual_needs_retry = any_manual_delivery_failed

        # === 2. 推进全市场雷达单飞实锤与自动热池 30s 改表比对 ===
        any_radar_delivery_failed = False
        if do_radar and self.radar.enabled and self.radar.revision == radar_rev:
            now_ts = _as_utc(now_dt).timestamp()
            for cand in sf_candidates:
                if not self.radar.enabled or self.radar.revision != radar_rev:
                    break
                sym = cand.symbol
                snap = radar_snapshots.get(sym)
                if snap is None:
                    continue
                manual_item = self._watch_cache.get(sym)
                is_manual_now = bool(manual_item is not None and manual_item.enabled)
                manual_st = self._states.get(sym) if is_manual_now else None
                # 若同拍手动哨兵刚发过 S1 告警，二次复核互斥避免连发两条 P0（P1-5）
                if manual_st is not None:
                    prev_s1 = manual_st.last_fired.get(f"S1_comp_{cand.exchange}")
                    if prev_s1 is not None and (now_ts - prev_s1) < RADAR_MANUAL_S1_MUTEX_SECONDS:
                        continue

                # P1-2：若手动哨兵配了 watch_constituents、或 cand.exchange 不在监控所内、或关闭了 S1，
                # 严禁雷达通过 _on_manual_commit 覆写手动 comp_ref 与 last_fired，防止静默吞掉精准手动 P0
                allow_radar_manual_commit = bool(
                    is_manual_now
                    and manual_item is not None
                    and not manual_item.config.watch_constituents
                    and "S1" in manual_item.config.effective_signals()
                    and cand.exchange in manual_item.config.effective_exchanges()
                )

                def _on_manual_commit(
                    _sym: str,
                    _ex: str,
                    _weights: dict[str, float],
                    _ts: float = now_ts,
                    _snap: Any = snap,
                ) -> None:
                    st_ref = self._states.get(_sym)
                    if st_ref is not None:
                        st_ref.comp_ref[_ex] = dict(_weights)
                        st_ref.latest_constituents[_ex] = dict(_weights)
                        sq = _snap.perps.get(_ex) if _snap is not None else None
                        if sq is not None and sq.index is not None and isfinite(sq.index) and sq.index > 0:
                            st_ref.comp_ref_index[_ex] = sq.index
                            peers = [
                                p.index for p in _snap.perps.values()
                                if p.exchange != _ex and p.index is not None and isfinite(p.index) and p.index > 0
                                and max(sq.index, p.index) / min(sq.index, p.index) < 3.0
                            ]
                            if peers:
                                mp = min(peers)
                                st_ref.comp_ref_index_gap[_ex] = (sq.index - mp) / mp * 100.0
                            else:
                                st_ref.comp_ref_index_gap.pop(_ex, None)
                        else:
                            st_ref.comp_ref_index.pop(_ex, None)
                            st_ref.comp_ref_index_gap.pop(_ex, None)
                        st_ref.last_fired[f"S1_comp_{_ex}"] = _ts
                        st_ref.comp_pending_diff.pop(_ex, None)

                fetched = sf_comp_results.get(sym, {})
                plan = self.radar.evaluate_singleflight_result(
                    cand,
                    snap,
                    fetched,
                    idx_devs=all_idx_devs.get(sym, {}),
                    now_dt=now_dt,
                    now_m=post_m,
                    manual_comp_ref=manual_st.comp_ref if manual_st is not None else None,
                    is_manual_active=is_manual_now,
                    on_manual_commit=_on_manual_commit if allow_radar_manual_commit else None,
                )
                if plan is not None:
                    ok_sf = await self._deliver_radar_plan(
                        plan,
                        snap,
                        fetched,
                        radar_rev=radar_rev,
                        manual_state=manual_st,
                    )
                    if not ok_sf:
                        any_radar_delivery_failed = True

            for sym in due_hotlist_syms:
                if not self.radar.enabled or self.radar.revision != radar_rev:
                    break
                if sym in self._watch_cache and self._watch_cache[sym].enabled:
                    continue
                snap = radar_snapshots.get(sym)
                if snap is None:
                    continue
                fetched = hot_comp_results.get(sym, {})
                plans = self.radar.evaluate_hotlist_poll_result(
                    sym,
                    snap,
                    fetched,
                    idx_devs=all_idx_devs.get(sym, {}),
                    now_dt=now_dt,
                    now_m=post_m,
                )
                for plan in plans:
                    if not self.radar.enabled or self.radar.revision != radar_rev:
                        break
                    ok_sent = await self._deliver_radar_plan(
                        plan,
                        snap,
                        fetched,
                        radar_rev=radar_rev,
                    )
                    if not ok_sent:
                        any_radar_delivery_failed = True
                        self.radar.reschedule_hotlist_retry(sym, post_m, delay_seconds=8.0)

        if do_radar:
            self._radar_needs_retry = any_radar_delivery_failed

        return True

    async def _sleep_or_wakeup(self, stop_event: asyncio.Event, timeout: float) -> bool:
        if stop_event.is_set():
            return False
        if self._wakeup_event.is_set():
            self._wakeup_event.clear()
            return True
        stop_task = asyncio.create_task(stop_event.wait())
        wake_task = asyncio.create_task(self._wakeup_event.wait())
        try:
            done, pending = await asyncio.wait(
                (stop_task, wake_task),
                timeout=max(0.1, timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if wake_task in done:
                self._wakeup_event.clear()
                return True
            return False
        except asyncio.CancelledError:
            stop_task.cancel()
            wake_task.cancel()
            await asyncio.gather(stop_task, wake_task, return_exceptions=True)
            raise

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        woke_by_event = False
        while not stop_event.is_set():
            t0 = self._mono_fn()
            ok = True
            try:
                if not self._cache_loaded:
                    await self.load_watch_cache()
                has_manual = any(item.enabled for item in self._watch_cache.values())
                has_radar = self.radar.enabled
                if has_manual or has_radar:
                    has_pending_startup = any(
                        st.pending_startup_alert for st in self._states.values()
                    )
                    run_manual = bool(
                        has_manual
                        and (
                            woke_by_event
                            or self._manual_needs_retry
                            or has_pending_startup
                            or t0 >= self._next_manual_due_mono
                        )
                    )
                    cur_ver = self.store.markets_version
                    run_radar = bool(
                        has_radar
                        and (
                            cur_ver != self._last_radar_markets_version
                            or self._radar_needs_retry
                            or self.radar.has_due_hotlist(t0)
                        )
                    )
                    if run_manual or run_radar:
                        ok = await self.run_once(run_manual=run_manual, run_radar=run_radar)
                        post_m = self._mono_fn()
                        if run_manual:
                            self._next_manual_due_mono = post_m + self.poll_interval_seconds
                        if run_radar:
                            self._last_radar_markets_version = cur_ver
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 后台循环异常必须隔离且打心跳
                ok = False
                logger.exception("arb_sentinel loop iteration failed")
            beat(SENTINEL_TASK_NAME, ok)

            has_manual = any(item.enabled for item in self._watch_cache.values())
            has_radar = self.radar.enabled
            if not has_manual and not has_radar:
                woke_by_event = await self._sleep_or_wakeup(stop_event, IDLE_SLEEP_SECONDS)
            else:
                cycle_interval = (
                    min(RADAR_POLL_INTERVAL_SECONDS, self.poll_interval_seconds)
                    if has_radar
                    else self.poll_interval_seconds
                )
                elapsed = self._mono_fn() - t0
                remaining = max(0.5, cycle_interval - elapsed)
                woke_by_event = await self._sleep_or_wakeup(stop_event, remaining)

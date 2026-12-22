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
    extract_multiplier_base,
    normalize_sentinel_symbol,
)
from app.models.index_component import IndexComponent
from app.models.market import MarketSnapshot, MarketType
from app.runtime.supervisor import beat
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
_CONSTITUENT_SOURCE_ALIASES: dict[str, str] = {
    "gate.io": "gate",
    "gateio": "gate",
    "gate_io": "gate",
    "huobi": "htx",
    "huobipro": "htx",
    "huobi_pro": "htx",
    "huobi.pro": "htx",
}

DEFAULT_POLL_INTERVAL_SECONDS = 8.0
IDLE_SLEEP_SECONDS = 15.0
SNAPSHOT_MAX_AGE_SECONDS = 30.0
COMP_POLL_INTERVAL_SECONDS = 25.0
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


def normalize_constituent_source(source: str) -> str:
    raw = source.strip().lower()
    return _CONSTITUENT_SOURCE_ALIASES.get(raw, raw)


def normalize_constituent_weights(components: list[IndexComponent]) -> dict[str, float]:
    """将单所指数成分权重归一化至 0~100 百分点并按标准化来源名累加。"""
    items: list[tuple[str, float | None]] = []
    for item in components:
        src = normalize_constituent_source(item.source or "")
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
            out[src] = out.get(src, 0.0) + ((w * scale) if w is not None else 0.0)
    return {k: round(v, 2) for k, v in out.items()}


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
    latest_constituents: dict[str, dict[str, float]] = field(default_factory=dict)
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
        if m.tradfi_underlying_type is not None:
            continue
        if m.identity_status == "conflict" or (m.identity_collision and not m.asset_id):
            continue
        if ex == "hyperliquid" and (m.dex or "main").strip().lower() != "main":
            continue
        if m.contract_kind == "inverse":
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

        # 选定锚定参考永续 ref_market
        ref_market: MarketSnapshot | None = None
        if fut_cands:
            ref_market = max(
                fut_cands,
                key=lambda pair: (
                    pair[0].identity_status == "verified",
                    (pair[0].quote or "").strip().upper() == "USDT",
                    (pair[0].symbol or "").strip().upper() == sym_usdt,
                    float(pair[0].volume_24h_usdt or 0.0),
                    -_EXCHANGE_PRIORITY.get((pair[0].exchange or "").strip().lower(), 99),
                ),
            )[0]
        ref_markets[sym] = ref_market

        # 按同资产资格校验与每所确定性择优挑选主永续
        best_fut_by_ex: dict[str, tuple[tuple[bool, bool, float], MarketSnapshot, float]] = {}
        for m, pf in fut_cands:
            if ref_market is not None and not same_asset_eligible(ref_market, m):
                continue
            ex = m.exchange.strip().lower()
            rank = (
                (m.quote or "").strip().upper() == "USDT",
                (m.symbol or "").strip().upper() == sym_usdt,
                float(m.volume_24h_usdt or 0.0),
            )
            prev = best_fut_by_ex.get(ex)
            if prev is None or rank > prev[0]:
                best_fut_by_ex[ex] = (rank, m, pf)

        best_spot_by_ex: dict[str, tuple[tuple[bool, bool, float], MarketSnapshot, float]] = {}
        for m, pf in spot_cands:
            if ref_market is not None and not same_asset_eligible(ref_market, m):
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

        perps: dict[str, SentinelPerpQuote] = {}
        sym_comp_markets: dict[str, MarketSnapshot] = {}
        for ex, (_, m, pf) in best_fut_by_ex.items():
            price_div = _price_divisor_for_market(m, pf)
            bid = m.bid / price_div
            ask = m.ask / price_div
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

            orig_q = (m.original_quote_currency or "").strip().upper()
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
            if ex in _SENTINEL_SPOT_SET:
                sym_comp_markets[ex] = m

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
    state: SymbolSentinelState,
) -> str:
    """按 PingDeck taoli1_bridge.py 卡片排版契约生成纯文本：1行标题 + <=4行KV网格 + 详情与行动指引(<=1800字)。"""
    title_line = " ".join(ev.title.splitlines()).strip()[:MAX_ALERT_TITLE_CHARS]

    kv_lines: list[str] = []
    # KV 1: 孤岛现货或合约中位价
    if state.isolated_spots:
        iso_ex = next(iter(state.isolated_spots))
        base_px = state.isolated_spots[iso_ex]
        iso_px = view.spots.get(iso_ex)
        if iso_px is not None and base_px > 0:
            delta_pct = (iso_px - base_px) / base_px * 100.0
            kv_lines.append(_sanitize_kv(f"{_ex_short(iso_ex)}孤岛现货", f"{_fmt_px(iso_px)} ({delta_pct:+.1f}%)"))
        else:
            kv_lines.append(_sanitize_kv(f"{_ex_short(iso_ex)}孤岛基线", _fmt_px(base_px)))
    else:
        kv_lines.append(_sanitize_kv("合约中位价", f"{_fmt_px(view.perp_median_price())} ({len(view.perps)}所)"))

    # KV 2 & 3: Top-2 回归价差对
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
    comp_parts: list[str] = []
    for ex in TRIAGE_TRANSFER_EXCHANGES:
        q = view.perps.get(ex)
        cmap = (q.constituents if q and q.constituents else state.latest_constituents.get(ex))
        if cmap:
            top_c = sorted(cmap.items(), key=lambda x: x[1], reverse=True)[:3]
            comp_parts.append(f"{_ex_short(ex)}(" + "/".join(f"{k}:{v:.0f}%" for k, v in top_c) + ")")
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

        # 以下 3 个容器均已登记于 cache_census.py:SERVICE_PATHS
        self._states: dict[str, SymbolSentinelState] = {}
        self._watch_cache: dict[str, ArbSentinelWatchItem] = {}
        self._unsupported_comp_until: dict[tuple[str, str], float] = {}

        self._watch_revisions: dict[str, int] = {}
        self._wakeup_event = asyncio.Event()
        self._comp_sem = asyncio.Semaphore(COMP_CONCURRENCY)
        self._dw_sem = asyncio.Semaphore(DW_CONCURRENCY)
        self._cache_loaded = False

    def notify_wakeup(self) -> None:
        self._wakeup_event.set()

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
            st = SymbolSentinelState(
                symbol=sym,
                initialized=False,
                pending_startup_alert=True,
                next_comp_poll_at=0.0,
                next_dw_poll_at=0.0,
                recent_alerts=prev_alerts,
            )
            self._states[sym] = st
        self.notify_wakeup()

    def on_watch_deleted(self, symbol: str) -> None:
        sym = normalize_sentinel_symbol(symbol)
        self._next_revision(sym)
        self._watch_cache.pop(sym, None)
        self._states.pop(sym, None)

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
        if st is not None:
            med = st.last_perp_median
            for ex, base_px in st.isolated_spots.items():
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

    async def _poll_components_for_symbols(
        self,
        due_symbols: list[str],
        comp_markets_by_sym: dict[str, dict[str, MarketSnapshot]],
        *,
        ignored_exchanges: frozenset[str],
    ) -> dict[str, dict[str, dict[str, float]]]:
        providers = self._extract_comp_providers()
        if not providers or not due_symbols:
            return {}
        now_m = self._mono_fn()
        self._prune_negative_cache(now_m)

        tasks: list[tuple[str, str, MarketSnapshot, Any]] = []
        for sym in due_symbols:
            sym_mkts = comp_markets_by_sym.get(sym) or {}
            for ex, market in sym_mkts.items():
                if ex in ignored_exchanges:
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

        results: dict[str, dict[str, dict[str, float]]] = {}

        async def _fetch_one(sym: str, ex: str, market: MarketSnapshot, provider: Any) -> None:
            async with self._comp_sem:
                try:
                    snap = await asyncio.wait_for(
                        provider.fetch_market_component(market),
                        timeout=COMP_PER_CALL_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    logger.debug("arb_sentinel comp timeout: %s %s", sym, ex)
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
                if weights:
                    results.setdefault(sym, {})[ex] = weights

        await asyncio.gather(*(_fetch_one(sym, ex, m, prov) for sym, ex, m, prov in tasks))
        return results

    async def _poll_dw_for_symbols(
        self,
        due_symbols: list[str],
        ref_markets_by_sym: dict[str, MarketSnapshot | None],
        *,
        ignored_exchanges: frozenset[str],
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
            async with self._dw_sem:
                try:
                    summary = await ta.fetch_spot_transfers_summary(
                        f"{sym}USDT",
                        exchanges=allowed_exchanges,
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

    def _recommend_action_for_short(self, view: SentinelMarketView, short_ex: str) -> str:
        best = view.best_pair_for_short(short_ex)
        s_name = _ex_label(short_ex)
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

    def _build_startup_event(
        self,
        view: SentinelMarketView,
        state: SymbolSentinelState,
        cfg: ArbSentinelConfig,
    ) -> SentinelAlertEvent:
        sym = view.symbol
        venues = "/".join(_ex_label(ex) for ex in SENTINEL_EXCHANGES if ex in view.perps) or "暂无活跃永续"
        if state.isolated_spots:
            iso_desc = ", ".join(
                f"{_ex_label(ex)} {_fmt_px(px)}(预警<{_fmt_px(px * (1.0 - cfg.spot_warn_drop_pct / 100.0))}/崩盘<{_fmt_px(px * (1.0 - cfg.spot_crash_drop_pct / 100.0))})"
                for ex, px in state.isolated_spots.items()
            )
        else:
            med = view.perp_median_price()
            pending_iso = [
                f"{_ex_label(ex)} {_fmt_px(px)}({(px - med) / med * 100.0:+.1f}%待2拍确认)"
                for ex, px in view.spots.items()
                if med and med > 0 and (px - med) / med * 100.0 >= S4_ISOLATED_ENTRY_PCT
            ]
            iso_desc = ", ".join(pending_iso) if pending_iso else "暂无明显孤岛现货"

        def _commit() -> None:
            state.pending_startup_alert = False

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
        for ex, q in view.perps.items():
            if q.constituents:
                state.comp_ref[ex] = dict(q.constituents)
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
        # 重启恢复持久化孤岛基线：
        # - 仅当同拍同时观测到有效 cur_px 与 med 时才判定保留 (>=+15%) 或消解删库 (<+15%)；
        # - 若重启分批采集中单所现货暂缺 (cur_px is None)，暂存 pending_persisted_spots 待后续拍核验，严禁误删峰值基线！
        for ex, base_px in item.persisted_isolated_spots.items():
            cur_px = view.spots.get(ex)
            if cur_px is None or med is None or med <= 0:
                state.pending_persisted_spots[ex] = (base_px, 1)
            elif (cur_px - med) / med * 100.0 >= S4_ISOLATED_ENTRY_PCT:
                state.isolated_spots[ex] = base_px
            else:
                removed_stale.append(ex)

        for ex, px in view.spots.items():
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

    def evaluate_symbol(
        self,
        state: SymbolSentinelState,
        view: SentinelMarketView,
        item: ArbSentinelWatchItem,
        *,
        awaiting_first_dw: bool = False,
    ) -> tuple[list[SentinelAlertEvent], dict[str, float], list[str]]:
        """纯内存 6 路状态机评估：返回 (待投递告警列表, 新增孤岛现货, 消解孤岛现货)。

        所有告警的冷却时间与一次性状态跃迁全部封装在 ev.commit 中，仅当投递确认成功时提交。
        """
        cfg = item.config
        now = view.ts
        sym = view.symbol

        if not state.initialized:
            # 该币永续行情尚未采集到时暂缓建线，防推送「0 所实时盯盘」残缺上线卡或误删持久化基线
            if not view.perps:
                return [], {}, []
            added, removed = self._seed_baseline(state, view, item)
            events: list[SentinelAlertEvent] = []
            if state.pending_startup_alert and not awaiting_first_dw:
                events.append(self._build_startup_event(view, state, cfg))
            return events, added, removed

        events = []
        added_isolated: dict[str, float] = {}
        removed_isolated: list[str] = []

        if state.pending_startup_alert and not awaiting_first_dw:
            events.append(self._build_startup_event(view, state, cfg))

        # === S1 (P0): 5 所指数成分集合增删（无条件触发）或任一权重变动 >= weight_drop_pct ===
        for ex, q in view.perps.items():
            if not q.constituents:
                continue
            prev_map = state.comp_ref.get(ex)
            if prev_map is None:
                state.comp_ref[ex] = dict(q.constituents)
                continue
            curr_map = dict(q.constituents)
            prev_keys = set(prev_map)
            curr_keys = set(curr_map)
            added_keys = sorted(curr_keys - prev_keys)
            removed_keys = sorted(prev_keys - curr_keys)
            diffs: list[str] = []
            for k in added_keys:
                diffs.append(f"+{k}({curr_map[k]:.1f}%)")
            for k in removed_keys:
                diffs.append(f"-{k}({prev_map[k]:.1f}%)")
            for k in sorted(prev_keys & curr_keys):
                old_w = prev_map[k]
                new_w = curr_map[k]
                if abs(new_w - old_w) >= cfg.weight_drop_pct:
                    diffs.append(f"{k}: {old_w:.1f}%→{new_w:.1f}%")
            if diffs:
                cooldown_key = f"S1_comp_{ex}"
                if self._can_fire(state, cooldown_key, now, 45.0):
                    ex_name = _ex_label(ex)

                    def _commit_s1(_ex: str = ex, _cm: dict[str, float] = curr_map, _ck: str = cooldown_key, _t: float = now) -> None:
                        state.comp_ref[_ex] = dict(_cm)
                        state.last_fired[_ck] = _t

                    events.append(
                        SentinelAlertEvent(
                            code=f"S1_COMP_{ex.upper()}",
                            title=f"🚨【P0 变盘】[{sym}] {ex_name} 指数成分异动：{'; '.join(diffs[:3])}",
                            priority="critical",
                            detail=(
                                f"{ex_name} 指数成分变化：{', '.join(diffs)}"
                                f"（现指数 {_fmt_px(q.index)}，溢价 {_fmt_pct(q.prem_pct)}）。"
                            ),
                            action=self._recommend_action_for_short(view, ex),
                            kind="arb_sentinel",
                            level="urgent",
                            commit=_commit_s1,
                        )
                    )
                else:
                    state.comp_ref[ex] = curr_map

        # === S2 (P0): 深度溢价骤缩（|prem|>=15% -> <=9%）或 3m 急缩（>=11% 缩 >=8% 至 <=5%）；触发后 15m 重装观察期（|prem|>=18% 连 6 拍重装） ===
        for ex, q in view.perps.items():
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
        reopened_items: list[tuple[str, str, str, str]] = []  # (ex, side, side_label, curr_state)
        for ex, dv in view.dw_venues.items():
            if dv.query_status != "ok":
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
        med = view.perp_median_price()
        # 延迟核验重启首拍时现货暂缺的持久化基线：仅观测到真实报价与中位价才决定恢复或淘汰
        for p_ex, (p_base, p_miss) in list(state.pending_persisted_spots.items()):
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

        # === S5 (P0 / P1): 周期切换（避开整点 :00:00~:00:25 + 连 2 拍且间隔 >= 8s） & 1h 极端负费率失速 ===
        dt_utc = datetime.fromtimestamp(now, UTC)
        in_hourly_blackout = dt_utc.minute == 0 and dt_utc.second <= 25
        top_pair = view.top_regression_pairs(1)
        cheapest_ex = top_pair[0][0] if top_pair else None

        for ex, q in view.perps.items():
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

        # === S6a (P1): 整点吃息卡点（:49~:57，严格 Fail-Closed） ===
        dt_utc8 = dt_utc.astimezone(UTC) + timedelta(hours=8)
        hour_bucket = dt_utc8.strftime("%Y%m%d%H")
        if 49 <= dt_utc8.minute <= 57 and state.last_hour_snipe_bucket != hour_bucket:
            snipe = view.best_funding_snipe_pair()
            if snipe is not None and snipe[2] <= cfg.snipe_max_spread_pct:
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
    ) -> bool:
        notifier = self.feishu_notifier
        if notifier is None or not getattr(notifier, "can_send_text", False):
            return False
        text = format_sentinel_alert_text(ev, view, state)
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

    async def run_once(self) -> bool:
        """执行单拍监控（供后台循环与单测直接驱动）。0 启用哨兵时严格 0 拷贝。"""
        if not self._cache_loaded:
            await self.load_watch_cache()

        active_items = {
            sym: item
            for sym, item in self._watch_cache.items()
            if item.enabled
        }
        if not active_items:
            return True

        revisions = {sym: self._watch_revisions.get(sym, 0) for sym in active_items}
        now_dt = self._now_fn()
        now_m = self._mono_fn()

        try:
            risk = await self.settings_repo.get_risk_settings()
            ignored_exchanges = frozenset(ex.strip().lower() for ex in risk.ignored_exchanges if ex)
        except Exception:  # noqa: BLE001
            ignored_exchanges = frozenset()

        # 从 SnapshotStore 一次性提取轻量视图，随后立即 del all_markets 防止协程帧钉死 12,000 快照
        all_markets = self.store.get_all_markets()
        store_has_markets = bool(all_markets)
        views, ref_markets_by_sym, comp_markets_by_sym = extract_symbol_views_batch(
            all_markets,
            set(active_items.keys()),
            now_dt=now_dt,
            ignored_exchanges=ignored_exchanges,
        )
        del all_markets

        if not store_has_markets:
            del ref_markets_by_sym, comp_markets_by_sym
            return True

        due_comp_syms: list[str] = []
        due_dw_syms: list[str] = []
        for sym in active_items:
            st = self._states.setdefault(sym, SymbolSentinelState(symbol=sym))
            if now_m >= st.next_comp_poll_at:
                due_comp_syms.append(sym)
            if now_m >= st.next_dw_poll_at:
                due_dw_syms.append(sym)

        # 新开启等待上线确认卡的币种优先排入本拍充提窗口
        due_dw_syms.sort(
            key=lambda s: (
                not self._states[s].pending_startup_alert,
                self._states[s].next_dw_poll_at,
                s,
            )
        )
        dispatched_dw_syms = due_dw_syms[:MAX_DW_POLLS_PER_TICK]

        comp_results, dw_results = await asyncio.gather(
            self._poll_components_for_symbols(
                due_comp_syms,
                comp_markets_by_sym,
                ignored_exchanges=ignored_exchanges,
            ),
            self._poll_dw_for_symbols(
                dispatched_dw_syms,
                ref_markets_by_sym,
                ignored_exchanges=ignored_exchanges,
            ),
        )
        del ref_markets_by_sym, comp_markets_by_sym

        has_dw_service = (
            self.trade_availability_service is not None
            and any(ex not in ignored_exchanges for ex in TRIAGE_TRANSFER_EXCHANGES)
        )
        post_m = self._mono_fn()
        for sym, item in active_items.items():
            rev = revisions[sym]
            # 网络 await 返回后核对修订号与在盯状态，防僵尸复活或覆写用户新配置
            if not self._is_active_revision(sym, rev):
                continue
            st = self._states.get(sym)
            if st is None:
                continue
            view = views[sym]

            if sym in due_comp_syms:
                st.next_comp_poll_at = post_m + COMP_POLL_INTERVAL_SECONDS
                fetched_c = comp_results.get(sym)
                if fetched_c:
                    for ex, wmap in fetched_c.items():
                        st.latest_constituents[ex] = dict(wmap)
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

            awaiting_first_dw = bool(has_dw_service and not st.dw_polled_once)
            events, added_iso, removed_iso = self.evaluate_symbol(
                st, view, item, awaiting_first_dw=awaiting_first_dw,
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
                await self._deliver_event(ev, view, st, rev=rev, now_dt=now_dt)

        return True

    async def _sleep_or_wakeup(self, stop_event: asyncio.Event, timeout: float) -> None:
        if stop_event.is_set():
            return
        if self._wakeup_event.is_set():
            self._wakeup_event.clear()
            return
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
        except asyncio.CancelledError:
            stop_task.cancel()
            wake_task.cancel()
            await asyncio.gather(stop_task, wake_task, return_exceptions=True)
            raise

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            t0 = self._mono_fn()
            ok = True
            try:
                ok = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 后台循环异常必须隔离且打心跳
                ok = False
                logger.exception("arb_sentinel loop iteration failed")
            beat(SENTINEL_TASK_NAME, ok)

            has_active = any(item.enabled for item in self._watch_cache.values())
            if not has_active:
                await self._sleep_or_wakeup(stop_event, IDLE_SLEEP_SECONDS)
            else:
                elapsed = self._mono_fn() - t0
                remaining = max(0.5, self.poll_interval_seconds - elapsed)
                await self._sleep_or_wakeup(stop_event, remaining)

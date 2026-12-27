"""跨所资费周期切换（1/2/4/8h）统一状态机与极小 A 池单页轻量历史同步器。

覆盖实盘校验矩阵（2026-12-22）：
- Binance: 8/4/2 -> 1h 直跳；16x |FR| <= 0.025% -> 固定 4h (+15m)
- Bybit:   8/4/2 -> 1h 直跳；16x |FR| <= 0.025% -> 直回原默认 4h/8h (+4m)
- Gate:    8/4/2 -> 1h 直跳；16x |FR| <  0.025% -> 固定 4h (+5m)
- OKX:     8 -> 4 -> 2 -> 1h 逐级升频；默认网格左开右闭 (grid-12h, grid] 全 |FR| <= 0.20% -> 直回默认 4h/8h (0m)；
           method=next_period 锁死当期可 100% 提前 1 期预判
- Bitget:  8/4/2 -> 1h 独立触发；恢复强锚定 Binance（已上 BN 且 BN 仍 1h 展示锚定 BN X/16h；BN 已回 4h 标
           bitget_follow_bn_pending；未上 BN 或 BN 未曾切 1h 回退自身 16x 启发式参考）
- Aster:   升频镜像 BN 预警（aster_mirror_bn）；无自动 16h 恢复（不进 A 池拉历史），BN 已回 4h 而 Aster 仍 1h
           直标 STUCK_1H_LAG_BN
- HL / Lighter / TradFi: 关闭自动切频倒计时，仅保留双拍实锤实时跳变与上限放宽监测
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
import logging
from math import isfinite
import random
from time import monotonic
from typing import Any, Iterable, Sequence
from urllib.parse import quote

import httpx

from app.exchanges.base import parse_datetime_ms, parse_datetime_seconds, parse_float
from app.models.market import MarketSnapshot, MarketType
from app.services.arb_regime_analyzer import (
    FundingRuleChangeIndex,
    RollingPremiumFundingMemory,
    _market_pf_key,
)
from app.services.binance_tradfi_schedule import (
    BinanceTradingScheduleSnapshot,
    resolve_binance_tradfi_regime,
)
from app.services.market_labels import is_bitget_rtoken_spot
from app.services.market_sessions import is_market_snapshot_tradable
from app.services.huice_v23.m05_locked_twap_and_new_tracks import LPP_TAKEOVER_WINDOW_HOURS

logger = logging.getLogger(__name__)

BEIJING_TZ = timezone(timedelta(hours=8))

# 五所自动切频 A 池（显式排除 Aster，避免 ~80 个 Aster 1h 合约浪费历史拉取额度）
AUTO_SYNC_EXCHANGES = frozenset({"binance", "bybit", "gate", "okx", "bitget"})
CONSTANT_INTERVAL_EXCHANGES = frozenset({"hyperliquid", "lighter", "rh-lighter", "arcus", "htx"})
TRADFI_ASSET_KINDS = frozenset(
    {"equity", "stock", "etf", "commodity", "fx", "forex", "index", "metal", "tradfi", "rwa"}
)

MAX_FAST_POOL = 80
MAX_CACHE_ENTRIES = 256
MAX_PINNED_KEYS = 32
PINNED_KEY_TTL_SECONDS = 1800.0
SYNC_CONCURRENCY = 6
HTTP_TIMEOUT_SECONDS = 4.0
OKX_4H_PROBE_TTL_SECONDS = 6 * 3600.0
OKX_4H_PROBE_ERROR_TTL_SECONDS = 600.0

EFFECTIVE_DELAY_MINUTES: dict[str, int] = {
    "binance": 15,
    "bybit": 4,
    "gate": 5,
    "okx": 0,
    "bitget": 15,
    "aster": 15,
}
OVERDUE_GRACE_MINUTES = 20

REVERT_THRESHOLD_16H_PCT = 0.025
REVERT_EPS = 1e-9
OKX_REVERT_THRESHOLD_PCT = 0.20
OKX_WINDOW_HOURS = 12

JUST_ESCALATED_PUSH_WINDOW_MINUTES = 15.0
CAP_EXPANDED_PUSH_WINDOW_MINUTES = 30.0
JUST_REVERTED_PUSH_WINDOW_MINUTES = 30.0
LIVE_JUMP_DISPLAY_WINDOW_MINUTES = 60.0


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _fmt_cst_hm(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return _as_utc(dt).astimezone(BEIJING_TZ).strftime("%H:%M")


def _floor_hour(dt: datetime) -> datetime:
    u = _as_utc(dt)
    return u.replace(minute=0, second=0, microsecond=0)


def _next_aligned_grid(now: datetime, step_hours: int) -> datetime:
    u = _as_utc(now)
    step = max(1, int(step_hours))
    base = u.replace(minute=0, second=0, microsecond=0)
    next_hour = ((base.hour // step) + 1) * step
    day_offset, hour = divmod(next_hour, 24)
    return base.replace(hour=hour) + timedelta(days=day_offset)


@dataclass(frozen=True)
class FundingHistoryPoint:
    ts_ms: int
    rate_pct: float  # 百分比口径（例：0.025 表示 0.025% = 0.00025 小数）


@dataclass
class _SymbolFundingHistory:
    exchange: str
    raw_symbol: str
    points: tuple[FundingHistoryPoint, ...]  # 按 ts_ms 升序，仅保留最近 48 条以控内存
    default_interval_hours: int | None
    default_interval_assumed: bool
    bn_was_1h_recently: bool | None
    last_synced_at: datetime
    pending_0330_hour_ms: int | None = None


@dataclass(frozen=True)
class LegIntervalTransitionState:
    exchange: str
    symbol: str
    raw_symbol: str
    current_interval_hours: int
    phase: str  # STABLE | ESCALATING | JUST_ESCALATED | CAP_EXPANDED | REVERTING | JUST_REVERTED | STUCK_1H_LAG_BN
    urgency: str = "none"  # locked_imminent | imminent | likely | progress | blocked | pending_follow | overdue | confirmed | none
    confidence: str = "low"  # locked | high | medium_high | medium_heuristic | low
    rule_family: str = ""
    default_interval_hours: int | None = None
    default_interval_assumed: bool = False
    target_interval_hours: int | None = None
    previous_interval_hours: int | None = None
    previous_cap_pct: float | None = None
    current_cap_pct: float | None = None
    settled_streak: int | None = None
    required_streak: int | None = None
    current_bar_qualifies: bool | None = None
    window_qualified_hours: float | None = None
    window_required_hours: float | None = None
    earliest_switch_at: datetime | None = None
    switch_overdue: bool = False
    confirmed_at: datetime | None = None
    age_minutes: float | None = None
    dominant_fast_polarity: int = 0  # -1=负费贴水, +1=正费升水, 0=未知
    anchor_exchange: str | None = None
    anchor_interval_hours: int | None = None
    anchor_streak: int | None = None
    is_tradfi: bool = False
    history_ready: bool = False
    badge_text: str = ""
    badge_tone: str = "default"
    detail_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchange": self.exchange,
            "symbol": self.symbol,
            "raw_symbol": self.raw_symbol,
            "current_interval_hours": self.current_interval_hours,
            "phase": self.phase,
            "urgency": self.urgency,
            "confidence": self.confidence,
            "rule_family": self.rule_family,
            "default_interval_hours": self.default_interval_hours,
            "default_interval_assumed": self.default_interval_assumed,
            "target_interval_hours": self.target_interval_hours,
            "previous_interval_hours": self.previous_interval_hours,
            "previous_cap_pct": round(self.previous_cap_pct, 4) if (self.previous_cap_pct is not None and isfinite(self.previous_cap_pct)) else None,
            "current_cap_pct": round(self.current_cap_pct, 4) if (self.current_cap_pct is not None and isfinite(self.current_cap_pct)) else None,
            "settled_streak": self.settled_streak,
            "required_streak": self.required_streak,
            "current_bar_qualifies": self.current_bar_qualifies,
            "window_qualified_hours": round(self.window_qualified_hours, 1) if self.window_qualified_hours is not None else None,
            "window_required_hours": self.window_required_hours,
            "earliest_switch_at_ms": int(self.earliest_switch_at.timestamp() * 1000) if self.earliest_switch_at is not None else None,
            "earliest_switch_cst": _fmt_cst_hm(self.earliest_switch_at) or None,
            "switch_overdue": self.switch_overdue,
            "confirmed_at_ms": int(self.confirmed_at.timestamp() * 1000) if self.confirmed_at is not None else None,
            "age_minutes": round(self.age_minutes, 1) if self.age_minutes is not None else None,
            "dominant_fast_polarity": self.dominant_fast_polarity,
            "anchor_exchange": self.anchor_exchange,
            "anchor_interval_hours": self.anchor_interval_hours,
            "anchor_streak": self.anchor_streak,
            "is_tradfi": self.is_tradfi,
            "history_ready": self.history_ready,
            "badge_text": self.badge_text,
            "badge_tone": self.badge_tone,
            "detail_text": self.detail_text,
        }


def is_tradfi_market(
    market: MarketSnapshot,
    *,
    peer_markets: Sequence[MarketSnapshot] = (),
    trading_schedule: BinanceTradingScheduleSnapshot | None = None,
    now: datetime | None = None,
) -> bool:
    """联合校验 asset_kind、tradfi_underlying_type、market_sessions 与同币跨所 TradFi 标注（P1-4）。"""
    current = _as_utc(now)
    if market.tradfi_underlying_type and str(market.tradfi_underlying_type).strip():
        return True
    kind = (market.asset_kind or "").strip().lower()
    if kind in TRADFI_ASSET_KINDS:
        return True
    if is_bitget_rtoken_spot(market.exchange, market.market_type, market.raw_symbol, market.symbol):
        return True
    if not is_market_snapshot_tradable(market, current):
        return True
    if trading_schedule is not None:
        regime = resolve_binance_tradfi_regime(market, trading_schedule, current)
        if regime.is_tradfi:
            return True
        sym_u = market.symbol.strip().upper()
        base_u = market.base.strip().upper()
        for attr in ("symbols", "tradfi_symbols", "sessions_by_symbol"):
            coll = getattr(trading_schedule, attr, None)
            if isinstance(coll, (dict, set, frozenset, list, tuple)):
                if sym_u in coll or base_u in coll or market.raw_symbol.upper() in coll:
                    return True
    sym_u = market.symbol.strip().upper()
    for peer in peer_markets:
        if peer.symbol.strip().upper() != sym_u:
            continue
        if peer.tradfi_underlying_type and str(peer.tradfi_underlying_type).strip():
            return True
        p_kind = (peer.asset_kind or "").strip().lower()
        if p_kind in TRADFI_ASSET_KINDS:
            return True
    return False


def infer_default_interval_from_history(
    points: Sequence[FundingHistoryPoint],
    current_interval_hours: int,
) -> tuple[int | None, bool]:
    """从历史实结时间间隔反推切入快周期前的原始默认周期（4h 或 8h）；无法追溯时标 assumed=True。"""
    if len(points) < 2:
        if current_interval_hours in {1, 2}:
            return 4, True
        return current_interval_hours, False
    ordered = sorted(points, key=lambda p: p.ts_ms)
    for idx in range(len(ordered) - 1, 0, -1):
        diff_h = (ordered[idx].ts_ms - ordered[idx - 1].ts_ms) / 3_600_000.0
        if diff_h >= 6.5:
            return 8, False
        if 3.2 <= diff_h < 6.5:
            if current_interval_hours < 4:
                return 4, False
    if current_interval_hours == 4:
        return 4, False
    if current_interval_hours in {1, 2}:
        return 4, True
    return current_interval_hours, False


def history_has_recent_1h_bars(
    points: Sequence[FundingHistoryPoint],
    *,
    now: datetime,
    lookback_hours: int = 48,
) -> bool:
    if len(points) < 2:
        return False
    cutoff_ms = int((_as_utc(now) - timedelta(hours=lookback_hours)).timestamp() * 1000)
    ordered = sorted((p for p in points if p.ts_ms >= cutoff_ms), key=lambda p: p.ts_ms)
    for idx in range(1, len(ordered)):
        diff_h = (ordered[idx].ts_ms - ordered[idx - 1].ts_ms) / 3_600_000.0
        if 0.6 <= diff_h <= 1.4:
            return True
    return False


def compute_dominant_polarity(
    points: Sequence[FundingHistoryPoint],
    *,
    fallback_memory_polarity: int = 0,
    current_rate_pct: float | None = None,
    current_premium_pct: float | None = None,
) -> int:
    """提取快周期内主导资费极性（-1=负费贴水，+1=正费升水，0=中性/未知），供 M-02 因果极性锁死。"""
    if points:
        ordered = sorted(points, key=lambda p: p.ts_ms)
        recent = ordered[-12:]
        vals = sorted(p.rate_pct for p in recent if isfinite(p.rate_pct))
        if vals:
            med = vals[len(vals) // 2]
            avg = sum(vals) / len(vals)
            ref = med if abs(med) >= abs(avg) * 0.5 else avg
            if ref <= -0.02:
                return -1
            if ref >= 0.02:
                return 1
    if fallback_memory_polarity in (-1, 1):
        return fallback_memory_polarity
    if current_rate_pct is not None and isfinite(current_rate_pct):
        if current_rate_pct <= -0.02:
            return -1
        if current_rate_pct >= 0.02:
            return 1
    if current_premium_pct is not None and isfinite(current_premium_pct):
        if current_premium_pct <= -0.15:
            return -1
        if current_premium_pct >= 0.15:
            return 1
    return 0


def _qualifies_16h_rate(exchange: str, rate_pct: float) -> bool:
    if not isfinite(rate_pct):
        return False
    if exchange == "gate":
        return abs(rate_pct) < (REVERT_THRESHOLD_16H_PCT - REVERT_EPS)
    return abs(rate_pct) <= (REVERT_THRESHOLD_16H_PCT + REVERT_EPS)


def count_consecutive_1h_streak(
    exchange: str,
    points: Sequence[FundingHistoryPoint],
    *,
    now: datetime,
) -> tuple[int, datetime | None]:
    """统计截至最近一次 1h 实结的连续达标次数（遇非 1h 间隔或超阈值即断链）。"""
    if not points:
        return 0, None
    now_ms = int(_as_utc(now).timestamp() * 1000)
    ordered = sorted((p for p in points if p.ts_ms <= now_ms + 60_000), key=lambda p: p.ts_ms)
    if not ordered:
        return 0, None
    last_pt = ordered[-1]
    last_dt = datetime.fromtimestamp(last_pt.ts_ms / 1000.0, tz=UTC)
    streak = 0
    prev_ts_ms: int | None = None
    for pt in reversed(ordered):
        if prev_ts_ms is not None:
            gap_h = (prev_ts_ms - pt.ts_ms) / 3_600_000.0
            if gap_h > 1.5 or gap_h < 0.5:
                break
        if not _qualifies_16h_rate(exchange, pt.rate_pct):
            break
        streak += 1
        prev_ts_ms = pt.ts_ms
    return streak, last_dt


def evaluate_okx_12h_window(
    points: Sequence[FundingHistoryPoint],
    *,
    now: datetime,
    current_interval_hours: int,
    target_interval_hours: int,
    next_settlement: datetime,
    projected_period0_rate_pct: float,
    projected_period1_rate_pct: float | None,
    steady_rate_pct: float,
) -> tuple[bool, float, datetime | None, bool]:
    """OKX 默认网格严格左开右闭 (grid - 12h, grid] 恢复判定。

    返回 `(current_bar_qualifies, qualified_hours, earliest_switch_grid, switch_overdue)`。
    """
    now_u = _as_utc(now)
    thresh = OKX_REVERT_THRESHOLD_PCT + REVERT_EPS
    cur_ok = isfinite(projected_period0_rate_pct) and abs(projected_period0_rate_pct) <= thresh

    ordered = sorted((p for p in points if p.ts_ms <= int(now_u.timestamp() * 1000) + 60_000), key=lambda p: p.ts_ms)
    if not ordered:
        return cur_ok, 0.0, None, False

    earliest_hist_ms = ordered[0].ts_ms
    # 计算自最近一次超标实结以来已持续达标的小时数（最多 12h）
    last_violation_ms: int | None = None
    for pt in reversed(ordered):
        if not isfinite(pt.rate_pct) or abs(pt.rate_pct) > thresh:
            last_violation_ms = pt.ts_ms
            break
    if last_violation_ms is not None:
        qual_h = max(0.0, min(float(OKX_WINDOW_HOURS), (now_u.timestamp() * 1000.0 - last_violation_ms) / 3_600_000.0))
    else:
        span_h = max(0.0, (now_u.timestamp() * 1000.0 - earliest_hist_ms) / 3_600_000.0)
        qual_h = min(float(OKX_WINDOW_HOURS), span_h)

    if not cur_ok:
        return False, qual_h, None, False

    # 检查是否已错过前一个本应切回的默认整点且超出 20m（overdue）
    step_s = max(1, target_interval_hours) * 3600
    prev_grid_s = (int(now_u.timestamp()) // step_s) * step_s
    prev_grid = datetime.fromtimestamp(prev_grid_s, tz=UTC)
    overdue = False
    if (now_u - prev_grid) > timedelta(minutes=OVERDUE_GRACE_MINUTES):
        win_start_prev_ms = int((prev_grid - timedelta(hours=OKX_WINDOW_HOURS) + timedelta(minutes=5)).timestamp() * 1000)
        prev_grid_ms = int(prev_grid.timestamp() * 1000)
        if earliest_hist_ms <= win_start_prev_ms:
            in_prev = [p for p in ordered if win_start_prev_ms <= p.ts_ms <= prev_grid_ms + 60_000]
            if in_prev and all(isfinite(p.rate_pct) and abs(p.rate_pct) <= thresh for p in in_prev):
                # 历史已满 12h 达标且距离上一个默认整点已过 >20m 仍未切
                if ordered[-1].ts_ms >= prev_grid_ms - 60_000:
                    overdue = True

    # 扫描未来 24h 内满足严格左开右闭 (grid - 12h, grid] 的首个默认整点网格
    grid = _next_aligned_grid(now_u, target_interval_hours)
    end_search = now_u + timedelta(hours=24)
    earliest_grid: datetime | None = None
    while grid <= end_search:
        # 严格左开右闭 (grid - 12h, grid]：实操 funding_time > grid - 12h + 5m
        win_start_ms = int((grid - timedelta(hours=OKX_WINDOW_HOURS) + timedelta(minutes=5)).timestamp() * 1000)
        grid_ms = int(grid.timestamp() * 1000)
        hist_covers_start = earliest_hist_ms <= win_start_ms
        if hist_covers_start:
            settled_in_win = [p for p in ordered if win_start_ms <= p.ts_ms <= grid_ms + 60_000]
            settled_ok = all(isfinite(p.rate_pct) and abs(p.rate_pct) <= thresh for p in settled_in_win)
            if settled_ok:
                # 校验 (now, grid] 期间所有待结算期预估费率（第 0 期取锁死/终值，第 1 期联合校验 next_rate）
                rem_ok = True
                t_cur = _as_utc(next_settlement)
                idx = 0
                while t_cur <= grid + timedelta(seconds=60):
                    if idx == 0:
                        est = projected_period0_rate_pct
                    elif idx == 1 and projected_period1_rate_pct is not None and isfinite(projected_period1_rate_pct):
                        est = projected_period1_rate_pct
                    else:
                        est = steady_rate_pct
                    if not isfinite(est) or abs(est) > thresh:
                        rem_ok = False
                        break
                    t_cur = t_cur + timedelta(hours=max(1, current_interval_hours))
                    idx += 1
                if rem_ok:
                    earliest_grid = grid
                    break
        grid = grid + timedelta(hours=max(1, target_interval_hours))

    return cur_ok, qual_h, earliest_grid, overdue


def _parse_binance_funding_rows(payload: Any) -> list[FundingHistoryPoint]:
    out: list[FundingHistoryPoint] = []
    for row in payload if isinstance(payload, list) else ():
        if not isinstance(row, dict):
            continue
        dt = parse_datetime_ms(row.get("fundingTime"))
        r = parse_float(row.get("fundingRate"))
        if dt is not None and r is not None and isfinite(r):
            out.append(FundingHistoryPoint(ts_ms=int(dt.timestamp() * 1000), rate_pct=r * 100.0))
    return out


def _parse_bybit_funding_rows(payload: Any) -> list[FundingHistoryPoint]:
    if not isinstance(payload, dict) or payload.get("retCode") not in (0, "0", None):
        return []
    rows = (payload.get("result") or {}).get("list") if isinstance(payload.get("result"), dict) else None
    out: list[FundingHistoryPoint] = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        dt = parse_datetime_ms(row.get("fundingRateTimestamp"))
        r = parse_float(row.get("fundingRate"))
        if dt is not None and r is not None and isfinite(r):
            out.append(FundingHistoryPoint(ts_ms=int(dt.timestamp() * 1000), rate_pct=r * 100.0))
    return out


def _parse_gate_funding_rows(payload: Any) -> list[FundingHistoryPoint]:
    out: list[FundingHistoryPoint] = []
    for row in payload if isinstance(payload, list) else ():
        if not isinstance(row, dict):
            continue
        dt = (
            parse_datetime_seconds(row.get("t"))
            or parse_datetime_seconds(row.get("time"))
            or parse_datetime_ms(row.get("funding_time"))
        )
        raw_r = next((row[k] for k in ("r", "rate", "funding_rate") if row.get(k) is not None), None)
        r = parse_float(raw_r)
        if dt is not None and r is not None and isfinite(r):
            out.append(FundingHistoryPoint(ts_ms=int(dt.timestamp() * 1000), rate_pct=r * 100.0))
    return out


def _parse_okx_funding_rows(payload: Any) -> list[FundingHistoryPoint]:
    """单页解析 OKX funding-rate-history：显式忽略空 realizedRate 未结行，严禁抛 PartialFundingHistoryError。"""
    if not isinstance(payload, dict) or str(payload.get("code", "0")) != "0":
        return []
    rows = payload.get("data")
    out: list[FundingHistoryPoint] = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        raw_realized = row.get("realizedRate")
        if raw_realized is None or str(raw_realized).strip() == "":
            continue
        dt = parse_datetime_ms(row.get("fundingTime"))
        r = parse_float(raw_realized)
        if dt is not None and r is not None and isfinite(r):
            out.append(FundingHistoryPoint(ts_ms=int(dt.timestamp() * 1000), rate_pct=r * 100.0))
    return out


def _parse_bitget_funding_rows(payload: Any) -> list[FundingHistoryPoint]:
    if not isinstance(payload, dict) or str(payload.get("code", "00000")) != "00000":
        return []
    rows = payload.get("data")
    out: list[FundingHistoryPoint] = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        dt = parse_datetime_ms(row.get("fundingTime") or row.get("settleTime"))
        r = parse_float(row.get("fundingRate"))
        if dt is not None and r is not None and isfinite(r):
            out.append(FundingHistoryPoint(ts_ms=int(dt.timestamp() * 1000), rate_pct=r * 100.0))
    return out


def _dedupe_sort_points(
    existing: Sequence[FundingHistoryPoint],
    incoming: Sequence[FundingHistoryPoint],
    *,
    max_keep: int = 48,
) -> tuple[FundingHistoryPoint, ...]:
    by_ts: dict[int, FundingHistoryPoint] = {p.ts_ms: p for p in existing}
    for p in incoming:
        by_ts[p.ts_ms] = p
    ordered = sorted(by_ts.values(), key=lambda p: p.ts_ms)
    if len(ordered) > max_keep:
        ordered = ordered[-max_keep:]
    return tuple(ordered)


class FundingIntervalTransitionTracker:
    """六所 1/2/4/8h 资费周期切换统一状态机 + 极小 A 池单页轻量历史同步器（内存 < 1 MiB）。"""

    def __init__(
        self,
        *,
        store: Any = None,
        premium_funding_memory: RollingPremiumFundingMemory | None = None,
        funding_rule_index: FundingRuleChangeIndex | None = None,
        http_client: httpx.AsyncClient | None = None,
        enabled: bool = True,
        max_cache_entries: int = MAX_CACHE_ENTRIES,
        max_fast_pool: int = MAX_FAST_POOL,
        startup_delay_seconds: float = 15.0,
    ) -> None:
        self.store = store
        self.premium_funding_memory = premium_funding_memory
        self.funding_rule_index = funding_rule_index
        self.enabled = bool(enabled)
        self._max_cache_entries = max(32, int(max_cache_entries))
        self._max_fast_pool = max(10, int(max_fast_pool))
        self._startup_delay_seconds = max(0.0, float(startup_delay_seconds))
        self._owns_client = http_client is None
        self._client = http_client
        self._sem = asyncio.Semaphore(SYNC_CONCURRENCY)
        self._history_cache: OrderedDict[tuple[str, str], _SymbolFundingHistory] = OrderedDict()
        self._okx_4h_probe_cache: OrderedDict[str, tuple[float, int | None]] = OrderedDict()
        self._pinned_keys: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._inflight_sync: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._inflight_okx_4h: dict[str, asyncio.Task[int | None]] = {}
        self._last_hourly_sync_hour: int | None = None
        self._last_0330_retry_hour: int | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True)
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        for task in (*self._inflight_sync.values(), *self._inflight_okx_4h.values()):
            if not task.done():
                task.cancel()
        self._inflight_sync.clear()
        self._inflight_okx_4h.clear()
        if self._owns_client and self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def seed_history(
        self,
        exchange: str,
        raw_symbol: str,
        points: Sequence[FundingHistoryPoint],
        *,
        default_interval_hours: int | None = None,
        default_interval_assumed: bool = False,
        bn_was_1h_recently: bool | None = None,
        now: datetime | None = None,
    ) -> None:
        """供测试或冷启动直接注入单币轻量历史记录。"""
        ex = exchange.strip().lower()
        raw = raw_symbol.strip().upper()
        key = (ex, raw)
        current = _as_utc(now)
        ordered = _dedupe_sort_points((), points, max_keep=48)
        if default_interval_hours is None:
            inferred, assumed = infer_default_interval_from_history(ordered, 1)
            default_interval_hours = inferred
            default_interval_assumed = assumed
        if bn_was_1h_recently is None and ex == "binance":
            bn_was_1h_recently = history_has_recent_1h_bars(ordered, now=current)
        self._put_history(
            key,
            _SymbolFundingHistory(
                exchange=ex,
                raw_symbol=raw,
                points=ordered,
                default_interval_hours=default_interval_hours,
                default_interval_assumed=default_interval_assumed,
                bn_was_1h_recently=bn_was_1h_recently,
                last_synced_at=current,
            ),
        )

    def _put_history(self, key: tuple[str, str], entry: _SymbolFundingHistory) -> None:
        self._history_cache[key] = entry
        self._history_cache.move_to_end(key)
        while len(self._history_cache) > self._max_cache_entries:
            self._history_cache.popitem(last=False)

    def _put_okx_4h_probe(
        self,
        raw_symbol: str,
        default_iv: int | None,
        *,
        ttl_seconds: float | None = None,
    ) -> None:
        key = raw_symbol.strip().upper()
        ts_mono = monotonic()
        if ttl_seconds is not None:
            ts_mono -= max(0.0, OKX_4H_PROBE_TTL_SECONDS - max(0.0, float(ttl_seconds)))
        self._okx_4h_probe_cache[key] = (ts_mono, default_iv)
        self._okx_4h_probe_cache.move_to_end(key)
        while len(self._okx_4h_probe_cache) > self._max_cache_entries:
            self._okx_4h_probe_cache.popitem(last=False)

    def _is_confirmed_okx_8h_history(self, raw_symbol: str) -> bool:
        key = (raw_symbol or "").strip().upper()
        if not key:
            return False
        hist = self._history_cache.get(("okx", key))
        return bool(hist is not None and hist.default_interval_hours == 8 and not hist.default_interval_assumed)

    def has_fresh_okx_4h_probe(self, raw_symbol: str, *, now_mono: float | None = None) -> bool:
        """区分未探测/已过期与已探测（含已确认 8h 历史、返回 None 或 10m 失败负缓存），防止后台循环重复饿死/风暴。"""
        key = (raw_symbol or "").strip().upper()
        if not key:
            return False
        if self._is_confirmed_okx_8h_history(key):
            return True
        hit = self._okx_4h_probe_cache.get(key)
        if hit is None:
            return False
        cur_mono = monotonic() if now_mono is None else float(now_mono)
        ts_mono, _val = hit
        if (cur_mono - ts_mono) > OKX_4H_PROBE_TTL_SECONDS:
            self._okx_4h_probe_cache.pop(key, None)
            return False
        return True

    def get_cached_okx_4h_default(self, raw_symbol: str) -> int | None:
        key = raw_symbol.strip().upper()
        if self._is_confirmed_okx_8h_history(key):
            return 8
        hit = self._okx_4h_probe_cache.get(key)
        if hit is None:
            return None
        ts_mono, val = hit
        if (monotonic() - ts_mono) > OKX_4H_PROBE_TTL_SECONDS:
            self._okx_4h_probe_cache.pop(key, None)
            return None
        self._okx_4h_probe_cache.move_to_end(key)
        return val

    def _prune_expired_pinned_keys(self, cur_mono: float) -> None:
        for key in list(self._pinned_keys.keys()):
            if (cur_mono - self._pinned_keys[key]) > PINNED_KEY_TTL_SECONDS:
                self._pinned_keys.pop(key, None)

    def pin_priority_keys(
        self,
        keys: Iterable[tuple[str, str]],
        *,
        now_mono: float | None = None,
    ) -> None:
        """纯内存有界置顶队列（上限 32 条 / TTL 30m）：保证活跃 Astro 卡片中的冷门 1h/2h 币优先进入 80 席 A 池。

        调用方按优先级从高到低传入；本函数按逆序写入并 move_to_end，使最高优先级项停留在 MRU 端不易被 LRU 淘汰。
        """
        if not self.enabled:
            return
        cur_mono = monotonic() if now_mono is None else float(now_mono)
        self._prune_expired_pinned_keys(cur_mono)
        deduped: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for raw_ex, raw_sym in keys:
            ex = (raw_ex or "").strip().lower()
            raw = (raw_sym or "").strip().upper()
            if ex not in AUTO_SYNC_EXCHANGES or not raw:
                continue
            item = (ex, raw)
            if item in seen:
                continue
            seen.add(item)
            deduped.append(item)
            if len(deduped) >= MAX_PINNED_KEYS:
                break
        for item in reversed(deduped):
            self._pinned_keys[item] = cur_mono
            self._pinned_keys.move_to_end(item)
        while len(self._pinned_keys) > MAX_PINNED_KEYS:
            self._pinned_keys.popitem(last=False)

    async def _fetch_json(self, url: str) -> Any:
        client = self._get_client()
        resp = await client.get(url, timeout=HTTP_TIMEOUT_SECONDS)
        resp.raise_for_status()
        return resp.json()

    async def _fetch_single_page_history(
        self,
        exchange: str,
        raw_symbol: str,
        *,
        now: datetime,
        trace_default: bool = False,
        okx_4h_probe: bool = False,
    ) -> list[FundingHistoryPoint]:
        """各所单页轻量拉取（严禁 limit=1000 全量分页）。"""
        ex = exchange.strip().lower()
        raw = raw_symbol.strip().upper()
        now_u = _as_utc(now)
        now_ms = int(now_u.timestamp() * 1000)

        if ex == "binance":
            # Binance 升序接口必须传精确 startTime = now - 26h 防截断旧头
            start_ms = now_ms - 26 * 3600 * 1000
            url = (
                f"https://fapi.binance.com/fapi/v1/fundingRate"
                f"?symbol={quote(raw, safe='')}&startTime={start_ms}&limit=28"
            )
            return _parse_binance_funding_rows(await self._fetch_json(url))

        if ex == "gate":
            url = (
                f"https://api.gateio.ws/api/v4/futures/usdt/funding_rate"
                f"?contract={quote(raw, safe='')}&limit=24"
            )
            return _parse_gate_funding_rows(await self._fetch_json(url))

        if ex == "bitget":
            url = (
                f"https://api.bitget.com/api/v2/mix/market/history-fund-rate"
                f"?symbol={quote(raw, safe='')}&productType=USDT-FUTURES&pageSize=24&pageNo=1"
            )
            return _parse_bitget_funding_rows(await self._fetch_json(url))

        if ex == "bybit":
            limit = 200 if trace_default else 24
            url = (
                f"https://api.bybit.com/v5/market/funding/history"
                f"?category=linear&symbol={quote(raw, safe='')}&limit={limit}"
            )
            pts = _parse_bybit_funding_rows(await self._fetch_json(url))
            if trace_default and len(pts) >= 180:
                inferred, assumed = infer_default_interval_from_history(pts, 1)
                if assumed:
                    oldest_ms = min(p.ts_ms for p in pts)
                    url2 = (
                        f"https://api.bybit.com/v5/market/funding/history"
                        f"?category=linear&symbol={quote(raw, safe='')}&endTime={oldest_ms - 1}&limit=200"
                    )
                    pts.extend(_parse_bybit_funding_rows(await self._fetch_json(url2)))
            return pts

        if ex == "okx":
            if okx_4h_probe:
                url = (
                    f"https://www.okx.com/api/v5/public/funding-rate-history"
                    f"?instId={quote(raw, safe='')}&limit=40"
                )
                return _parse_okx_funding_rows(await self._fetch_json(url))
            limit = 100 if trace_default else 24
            url = (
                f"https://www.okx.com/api/v5/public/funding-rate-history"
                f"?instId={quote(raw, safe='')}&limit={limit}"
            )
            pts = _parse_okx_funding_rows(await self._fetch_json(url))
            if trace_default and len(pts) >= 80:
                for _ in range(3):
                    inferred, assumed = infer_default_interval_from_history(pts, 1)
                    if not assumed:
                        break
                    oldest_ms = min(p.ts_ms for p in pts)
                    url_next = (
                        f"https://www.okx.com/api/v5/public/funding-rate-history"
                        f"?instId={quote(raw, safe='')}&after={oldest_ms}&limit=100"
                    )
                    more = _parse_okx_funding_rows(await self._fetch_json(url_next))
                    if not more:
                        break
                    pts.extend(more)
            return pts

        return []

    async def sync_symbol(
        self,
        exchange: str,
        raw_symbol: str,
        *,
        current_interval_hours: int = 1,
        now: datetime | None = None,
        trace_default: bool = False,
        check_delay_retry: bool = False,
    ) -> None:
        """单飞拉取单合约轻量历史，含 HH:03:30 延迟入库标记。"""
        ex = exchange.strip().lower()
        raw = raw_symbol.strip().upper()
        if ex not in AUTO_SYNC_EXCHANGES or not raw:
            return
        key = (ex, raw)
        existing_task = self._inflight_sync.get(key)
        if existing_task is not None and not existing_task.done():
            await existing_task
            return

        async def _run() -> None:
            current = _as_utc(now)
            try:
                async with self._sem:
                    pts = await self._fetch_single_page_history(
                        ex,
                        raw,
                        now=current,
                        trace_default=trace_default,
                    )
                if not pts:
                    return
                prev = self._history_cache.get(key)
                if trace_default or prev is None or prev.default_interval_hours is None:
                    if ex in {"binance", "gate", "bitget"}:
                        def_iv, def_assumed = 4, False
                    else:
                        def_iv, def_assumed = infer_default_interval_from_history(pts, current_interval_hours)
                else:
                    def_iv = prev.default_interval_hours
                    def_assumed = prev.default_interval_assumed
                merged_pts = _dedupe_sort_points(prev.points if prev is not None else (), pts, max_keep=48)
                bn_1h = history_has_recent_1h_bars(merged_pts, now=current) if ex == "binance" else None
                pending_retry_ms: int | None = None
                if check_delay_retry and current_interval_hours == 1 and merged_pts:
                    hour_floor_ms = int(_floor_hour(current).timestamp() * 1000)
                    max_pt_ms = merged_pts[-1].ts_ms
                    if max_pt_ms < (hour_floor_ms - 60_000):
                        pending_retry_ms = hour_floor_ms
                self._put_history(
                    key,
                    _SymbolFundingHistory(
                        exchange=ex,
                        raw_symbol=raw,
                        points=merged_pts,
                        default_interval_hours=def_iv,
                        default_interval_assumed=def_assumed,
                        bn_was_1h_recently=bn_1h,
                        last_synced_at=current,
                        pending_0330_hour_ms=pending_retry_ms,
                    ),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单币历史同步失败绝不拖垮主循环
                logger.debug("interval transition sync failed %s %s: %s", ex, raw, type(exc).__name__)
            finally:
                if self._inflight_sync.get(key) is asyncio.current_task():
                    self._inflight_sync.pop(key, None)

        task = asyncio.create_task(_run())
        self._inflight_sync[key] = task
        await task

    async def ensure_okx_4h_default_probed(
        self,
        raw_symbol: str,
        *,
        now: datetime | None = None,
        timeout_seconds: float = 1.0,
    ) -> int | None:
        """P2-2 OKX 4h -> 8h 低成本按需单飞补盲（单页 limit=40，结果缓存 6h）。"""
        if not self.enabled:
            return None
        raw = (raw_symbol or "").strip().upper()
        if not raw:
            return None
        if self._is_confirmed_okx_8h_history(raw):
            return 8
        if self.has_fresh_okx_4h_probe(raw):
            return self.get_cached_okx_4h_default(raw)
        task = self._inflight_okx_4h.get(raw)
        if task is None or task.done():
            async def _probe() -> int | None:
                current = _as_utc(now)
                try:
                    async with self._sem:
                        pts = await self._fetch_single_page_history(
                            "okx",
                            raw,
                            now=current,
                            okx_4h_probe=True,
                        )
                    if not pts:
                        self._put_okx_4h_probe(raw, None, ttl_seconds=OKX_4H_PROBE_ERROR_TTL_SECONDS)
                        return None
                    def_iv, assumed = infer_default_interval_from_history(pts, 4)
                    resolved = 8 if (def_iv == 8 and not assumed) else 4
                    self._put_okx_4h_probe(raw, resolved)
                    if resolved == 8:
                        key = ("okx", raw)
                        prev = self._history_cache.get(key)
                        merged = _dedupe_sort_points(prev.points if prev else (), pts, max_keep=48)
                        self._put_history(
                            key,
                            _SymbolFundingHistory(
                                exchange="okx",
                                raw_symbol=raw,
                                points=merged,
                                default_interval_hours=8,
                                default_interval_assumed=False,
                                bn_was_1h_recently=None,
                                last_synced_at=current,
                            ),
                        )
                    return resolved
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._put_okx_4h_probe(raw, None, ttl_seconds=OKX_4H_PROBE_ERROR_TTL_SECONDS)
                    logger.debug("OKX 4h default probe skipped %s: %s", raw, type(exc).__name__)
                    return None
                finally:
                    if self._inflight_okx_4h.get(raw) is asyncio.current_task():
                        self._inflight_okx_4h.pop(raw, None)

            task = asyncio.create_task(_probe())
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self._inflight_okx_4h[raw] = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=max(0.2, timeout_seconds))
        except TimeoutError:
            return None

    def select_fast_pool(
        self,
        markets: Sequence[MarketSnapshot],
        *,
        trading_schedule: BinanceTradingScheduleSnapshot | None = None,
        now: datetime | None = None,
        now_mono: float | None = None,
    ) -> list[tuple[str, str, int]]:
        """筛选 A 池：五所（不含 Aster）非 TradFi 的 1h/2h 合约 + 已知 8->4 OKX + Bitget 1h 对应的 BN 锚定腿。"""
        current = _as_utc(now)
        cur_mono = monotonic() if now_mono is None else float(now_mono)
        self._prune_expired_pinned_keys(cur_mono)
        pinned_set = set(self._pinned_keys.keys())

        by_sym: dict[str, list[MarketSnapshot]] = {}
        for m in markets:
            if m.market_type == MarketType.FUTURE:
                by_sym.setdefault(m.symbol.strip().upper(), []).append(m)

        # (prio, vol, iv): prio=1 代表命中活跃 Astro 卡片置顶队列（含 Bitget 1h 继承到 BN 锚定腿）
        candidates: dict[tuple[str, str], tuple[int, float, int]] = {}
        bitget_1h_syms: set[str] = set()
        pinned_bitget_1h_syms: set[str] = set()
        for m in markets:
            if m.market_type != MarketType.FUTURE:
                continue
            ex = m.exchange.strip().lower()
            if ex not in AUTO_SYNC_EXCHANGES:
                continue
            iv = int(m.funding_interval_hours) if (m.funding_interval_hours and m.funding_interval_hours > 0) else 8
            sym_u = m.symbol.strip().upper()
            if is_tradfi_market(m, peer_markets=by_sym.get(sym_u, ()), trading_schedule=trading_schedule, now=current):
                continue
            raw = m.raw_symbol.strip().upper()
            in_pool = iv in {1, 2}
            if not in_pool and ex == "okx" and iv == 4:
                hist_entry = self._history_cache.get(("okx", raw))
                if self.get_cached_okx_4h_default(raw) == 8 or (
                    hist_entry is not None and hist_entry.default_interval_hours == 8
                ):
                    in_pool = True
            if in_pool:
                vol = float(m.volume_24h_usdt) if (m.volume_24h_usdt is not None and isfinite(m.volume_24h_usdt)) else 0.0
                key = (ex, raw)
                prio = 1 if key in pinned_set else 0
                prev_cand = candidates.get(key)
                if prev_cand is None or (prio, vol) > (prev_cand[0], prev_cand[1]):
                    candidates[key] = (prio, vol, iv)
                if ex == "bitget" and iv == 1:
                    bitget_1h_syms.add(sym_u)
                    if prio > 0:
                        pinned_bitget_1h_syms.add(sym_u)

        # 为 Bitget 1h 合约补拉同标的 BN 最近 24 条历史，精准区分「BN 已回 4h（跟 BN 补切）」与「BN 从未切 1h（INIT 启发式）」
        # 若 Bitget 1h 命中置顶，同标的 BN 腿无论是否已在候选池中均继承 prio=1 防止锚定腿被截出 80 席
        for sym_u in bitget_1h_syms:
            bg_pinned = sym_u in pinned_bitget_1h_syms
            for peer in by_sym.get(sym_u, ()):
                if peer.exchange.strip().lower() == "binance":
                    bn_raw = peer.raw_symbol.strip().upper()
                    bn_iv = int(peer.funding_interval_hours or 8)
                    key = ("binance", bn_raw)
                    vol = (
                        float(peer.volume_24h_usdt)
                        if (peer.volume_24h_usdt is not None and isfinite(peer.volume_24h_usdt))
                        else 0.0
                    )
                    inherited_prio = 1 if (bg_pinned or key in pinned_set) else 0
                    if key not in candidates:
                        candidates[key] = (inherited_prio, vol, bn_iv)
                    elif inherited_prio > candidates[key][0]:
                        _, old_vol, old_iv = candidates[key]
                        candidates[key] = (inherited_prio, old_vol, old_iv)

        ranked = sorted(candidates.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)[: self._max_fast_pool]
        return [(ex, raw, iv) for (ex, raw), (_, _, iv) in ranked]

    async def probe_pinned_okx_4h(
        self,
        markets: Sequence[MarketSnapshot],
        *,
        trading_schedule: BinanceTradingScheduleSnapshot | None = None,
        now: datetime | None = None,
        now_mono: float | None = None,
        max_probes: int = 2,
    ) -> int:
        """对置顶队列中尚未探测的 OKX 4h 非 TradFi 合约按拍单飞补盲（每拍最多 2 个，零饿死、10m 异常负缓存）。"""
        if not self.enabled or max_probes <= 0:
            return 0
        current = _as_utc(now)
        cur_mono = monotonic() if now_mono is None else float(now_mono)
        self._prune_expired_pinned_keys(cur_mono)
        pinned_okx = [raw for (ex, raw) in reversed(self._pinned_keys.keys()) if ex == "okx"]
        if not pinned_okx:
            return 0
        okx_set = set(pinned_okx)
        by_sym: dict[str, list[MarketSnapshot]] = {}
        okx_4h_markets: dict[str, MarketSnapshot] = {}
        for m in markets:
            if m.market_type != MarketType.FUTURE:
                continue
            sym_u = m.symbol.strip().upper()
            by_sym.setdefault(sym_u, []).append(m)
            if m.exchange.strip().lower() == "okx":
                raw = m.raw_symbol.strip().upper()
                iv = int(m.funding_interval_hours) if (m.funding_interval_hours and m.funding_interval_hours > 0) else 8
                if raw in okx_set and iv == 4:
                    okx_4h_markets[raw] = m
        targets: list[str] = []
        for raw in pinned_okx:
            m = okx_4h_markets.get(raw)
            if m is None or self.has_fresh_okx_4h_probe(raw, now_mono=cur_mono):
                continue
            if is_tradfi_market(m, peer_markets=by_sym.get(m.symbol.strip().upper(), ()), trading_schedule=trading_schedule, now=current):
                continue
            targets.append(raw)
            if len(targets) >= max_probes:
                break
        if not targets:
            return 0
        await asyncio.gather(
            *(self.ensure_okx_4h_default_probed(raw, now=current, timeout_seconds=1.5) for raw in targets),
            return_exceptions=True,
        )
        return len(targets)

    def prune_stale_cache(self, active_keys: set[tuple[str, str]], *, now: datetime, max_idle_hours: int = 12) -> int:
        cutoff = _as_utc(now) - timedelta(hours=max_idle_hours)
        removed = 0
        for key in list(self._history_cache.keys()):
            if key in active_keys:
                continue
            entry = self._history_cache[key]
            if entry.last_synced_at < cutoff:
                self._history_cache.pop(key, None)
                removed += 1
        return removed

    async def sync_pool(
        self,
        markets: Sequence[MarketSnapshot],
        *,
        trading_schedule: BinanceTradingScheduleSnapshot | None = None,
        now: datetime | None = None,
        initial: bool = False,
        check_delay_retry: bool = False,
        only_missing: bool = False,
    ) -> int:
        if not self.enabled:
            return 0
        current = _as_utc(now)
        pool = self.select_fast_pool(markets, trading_schedule=trading_schedule, now=current)
        active_keys = {(ex, raw) for ex, raw, _ in pool}
        self.prune_stale_cache(active_keys, now=current)

        targets: list[tuple[str, str, int, bool]] = []
        for ex, raw, iv in pool:
            prev = self._history_cache.get((ex, raw))
            if only_missing and prev is not None:
                continue
            trace = (initial or prev is None) and ex in {"bybit", "okx"}
            targets.append((ex, raw, iv, trace))

        if not targets:
            return 0
        await asyncio.gather(
            *(
                self.sync_symbol(
                    ex,
                    raw,
                    current_interval_hours=iv,
                    now=current,
                    trace_default=trace,
                    check_delay_retry=check_delay_retry,
                )
                for ex, raw, iv, trace in targets
            ),
            return_exceptions=True,
        )
        return len(targets)

    async def retry_delayed_symbols(self, *, now: datetime | None = None) -> int:
        """HH:03:30 补拉上一轮整点延迟写入的单币（M-07 / P1-3）。"""
        if not self.enabled:
            return 0
        current = _as_utc(now)
        cur_hour_ms = int(_floor_hour(current).timestamp() * 1000)
        targets: list[tuple[str, str]] = []
        for (ex, raw), entry in list(self._history_cache.items()):
            if entry.pending_0330_hour_ms == cur_hour_ms:
                entry.pending_0330_hour_ms = None
                targets.append((ex, raw))
        if not targets:
            return 0
        await asyncio.gather(
            *(
                self.sync_symbol(ex, raw, current_interval_hours=1, now=current, trace_default=False, check_delay_retry=False)
                for ex, raw in targets
            ),
            return_exceptions=True,
        )
        return len(targets)

    async def run(self, stop_event: asyncio.Event) -> None:
        """低开销后台同步协程：冷启动 +15s 首次水合、每小时 HH:01:30+jitter 拉 24 条、HH:03:30 延迟补拉。"""
        if not self.enabled:
            return
        if self._startup_delay_seconds > 0:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self._startup_delay_seconds)
                return
            except TimeoutError:
                pass

        hydrated = False
        while not stop_event.is_set():
            try:
                now = datetime.now(UTC)
                markets = self.store.get_all_markets() if self.store is not None else []
                if markets:
                    if not hydrated:
                        await self.sync_pool(markets, now=now, initial=True, check_delay_retry=False)
                        hydrated = True
                    else:
                        hour_key = int(_floor_hour(now).timestamp()) // 3600
                        sec_in_hour = now.minute * 60 + now.second
                        if sec_in_hour >= 90 and self._last_hourly_sync_hour != hour_key:
                            jitter = random.uniform(0.0, 15.0)
                            try:
                                await asyncio.wait_for(stop_event.wait(), timeout=jitter)
                                return
                            except TimeoutError:
                                pass
                            self._last_hourly_sync_hour = hour_key
                            await self.sync_pool(
                                self.store.get_all_markets() if self.store is not None else markets,
                                now=datetime.now(UTC),
                                initial=False,
                                check_delay_retry=True,
                            )
                        elif sec_in_hour >= 210 and self._last_0330_retry_hour != hour_key:
                            self._last_0330_retry_hour = hour_key
                            await self.retry_delayed_symbols(now=now)
                        else:
                            # 先对置顶队列中的未探测 OKX 4h 卡片按拍轻探（最多 2 个），再对新入 A 池单飞补拉
                            await self.probe_pinned_okx_4h(markets, now=now, max_probes=2)
                            await self.sync_pool(markets, now=now, initial=False, only_missing=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("interval-transition-sync tick failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=20.0)
            except TimeoutError:
                pass

    def _is_corroborated_interval_jump(
        self,
        *,
        market: MarketSnapshot,
        old_iv: int,
        new_iv: int,
        confirmed_ts_s: int,
        next_settlement: datetime | None,
        history_entry: _SymbolFundingHistory | None,
        now: datetime,
    ) -> bool:
        """M-01 佐证校验：合理整点结算窗口 / nextFundingTime 节奏 / 历史实结 / 72h 公告任一佐证即确认。"""
        sec_in_hour = confirmed_ts_s % 3600
        if sec_in_hour <= 25 * 60 or sec_in_hour >= 58 * 60:
            return True
        if next_settlement is not None:
            rem_s = (_as_utc(next_settlement) - _as_utc(now)).total_seconds()
            if new_iv < old_iv and 0 < rem_s <= (new_iv * 3600.0 + 120.0):
                # 升频时 nextFundingTime 已压缩进新短周期（例如 4h->1h 后剩 <= 1h）
                old_next_grid = _next_aligned_grid(now, old_iv)
                if (old_next_grid - _as_utc(now)).total_seconds() > (new_iv * 3600.0 + 120.0):
                    return True
            if new_iv > old_iv and rem_s > (old_iv * 3600.0 + 120.0):
                return True
        if history_entry is not None and len(history_entry.points) >= 2:
            last_gap_h = (history_entry.points[-1].ts_ms - history_entry.points[-2].ts_ms) / 3_600_000.0
            if abs(last_gap_h - new_iv) <= 0.4:
                return True
        if self.funding_rule_index is not None:
            notices = self.funding_rule_index.match_symbol(
                market.symbol,
                buy_exchange=market.exchange,
                sell_exchange=market.exchange,
                buy_raw_symbol=market.raw_symbol,
                sell_raw_symbol=market.raw_symbol,
                now=now,
            )
            if any(n.get("on_route_leg") for n in notices):
                return True
        return False

    def get_leg_state(
        self,
        market: MarketSnapshot,
        *,
        peer_markets: Sequence[MarketSnapshot] = (),
        trading_schedule: BinanceTradingScheduleSnapshot | None = None,
        now: datetime | None = None,
        _allow_anchor_recursion: bool = True,
    ) -> LegIntervalTransitionState:
        """纯内存 O(1) 计算单腿资费周期切换完整状态（无网络/DB I/O）。"""
        from app.services.triage_equilibrium import _resolve_next_settlement, project_leg_funding

        current = _as_utc(now)
        now_s = int(current.timestamp())
        ex = market.exchange.strip().lower()
        sym_u = market.symbol.strip().upper()
        raw_u = market.raw_symbol.strip().upper()

        if market.market_type != MarketType.FUTURE:
            return LegIntervalTransitionState(
                exchange=ex,
                symbol=sym_u,
                raw_symbol=raw_u,
                current_interval_hours=0,
                phase="STABLE",
                rule_family="spot",
            )

        cur_iv = int(market.funding_interval_hours) if (market.funding_interval_hours and market.funding_interval_hours > 0) else 8
        tradfi = is_tradfi_market(market, peer_markets=peer_markets, trading_schedule=trading_schedule, now=current)
        has_real_cap = market.funding_cap_pct is not None and isfinite(market.funding_cap_pct) and float(market.funding_cap_pct) > 0.0
        cap_pct = float(market.funding_cap_pct) if has_real_cap else None
        floor_pct = (
            float(market.funding_floor_pct)
            if (market.funding_floor_pct is not None and isfinite(market.funding_floor_pct) and float(market.funding_floor_pct) < 0.0)
            else (-cap_pct if cap_pct is not None else None)
        )

        pf_key = _market_pf_key(ex, MarketType.FUTURE, sym_u, market.raw_symbol, market.dex)
        hist_entry = self._history_cache.get((ex, raw_u))
        hist_points = hist_entry.points if hist_entry is not None else ()
        mem_pol = self.premium_funding_memory.dominant_polarity_60m(pf_key, now_s=now_s) if self.premium_funding_memory is not None else 0

        # 终值投影（用于当前柱判定与加速逼近上限判定）
        ref_rate_hint = market.funding_rate_pct if (market.funding_rate_pct is not None and isfinite(market.funding_rate_pct)) else 0.0
        proj_side = "long" if ref_rate_hint < 0 else "short"
        proj = project_leg_funding(
            market,
            side=proj_side,
            now=current,
            trading_schedule=trading_schedule,
        )
        next_settlement, current_locked = _resolve_next_settlement(market, now=current, interval_hours=cur_iv)
        mins_to_settle = max(0.0, (next_settlement - current).total_seconds() / 60.0)
        dom_pol = compute_dominant_polarity(
            hist_points,
            fallback_memory_polarity=mem_pol,
            current_rate_pct=proj.projected_current_rate_pct,
            current_premium_pct=proj.premium_index_pct,
        )

        # 1) 优先检查经双拍防抖确认的实时跳变（所有交易所含 HL/Lighter/TradFi 均保留实时监测）
        if self.premium_funding_memory is not None and has_real_cap:
            iv_jump = self.premium_funding_memory.confirmed_interval_jump(
                pf_key, now_s=now_s, max_age_seconds=int(LIVE_JUMP_DISPLAY_WINDOW_MINUTES * 60)
            )
            if iv_jump is not None:
                old_iv, new_iv, conf_ts = iv_jump
                if new_iv == cur_iv and self._is_corroborated_interval_jump(
                    market=market,
                    old_iv=old_iv,
                    new_iv=new_iv,
                    confirmed_ts_s=conf_ts,
                    next_settlement=next_settlement,
                    history_entry=hist_entry,
                    now=current,
                ):
                    age_m = max(0.0, (now_s - conf_ts) / 60.0)
                    conf_dt = datetime.fromtimestamp(conf_ts, tz=UTC)
                    if new_iv < old_iv:
                        return LegIntervalTransitionState(
                            exchange=ex,
                            symbol=sym_u,
                            raw_symbol=raw_u,
                            current_interval_hours=cur_iv,
                            phase="JUST_ESCALATED",
                            urgency="confirmed",
                            confidence="high",
                            rule_family="live_interval_jump",
                            previous_interval_hours=old_iv,
                            target_interval_hours=cur_iv,
                            current_cap_pct=cap_pct,
                            confirmed_at=conf_dt,
                            age_minutes=age_m,
                            dominant_fast_polarity=dom_pol,
                            is_tradfi=tradfi,
                            history_ready=hist_entry is not None,
                            badge_text=f"刚切{old_iv}h→{cur_iv}h",
                            badge_tone="red",
                            detail_text=f"{ex.upper()} 实锤由 {old_iv}h 切至 {cur_iv}h（{_fmt_cst_hm(conf_dt)} CST 确认）",
                        )
                    if new_iv > old_iv:
                        return LegIntervalTransitionState(
                            exchange=ex,
                            symbol=sym_u,
                            raw_symbol=raw_u,
                            current_interval_hours=cur_iv,
                            phase="JUST_REVERTED",
                            urgency="confirmed",
                            confidence="high",
                            rule_family="live_interval_jump",
                            previous_interval_hours=old_iv,
                            target_interval_hours=cur_iv,
                            current_cap_pct=cap_pct,
                            confirmed_at=conf_dt,
                            age_minutes=age_m,
                            dominant_fast_polarity=dom_pol,
                            is_tradfi=tradfi,
                            history_ready=hist_entry is not None,
                            badge_text=f"刚回{old_iv}h→{cur_iv}h",
                            badge_tone="green",
                            detail_text=f"{ex.upper()} 实锤由 {old_iv}h 恢复至 {cur_iv}h（{_fmt_cst_hm(conf_dt)} CST 确认）",
                        )

            cap_jump = self.premium_funding_memory.confirmed_cap_expansion(
                pf_key, now_s=now_s, max_age_seconds=int(LIVE_JUMP_DISPLAY_WINDOW_MINUTES * 60)
            )
            if cap_jump is not None and cap_pct is not None:
                old_cap, new_cap, conf_ts = cap_jump
                if abs(new_cap - cap_pct) <= 0.05:
                    age_m = max(0.0, (now_s - conf_ts) / 60.0)
                    conf_dt = datetime.fromtimestamp(conf_ts, tz=UTC)
                    return LegIntervalTransitionState(
                        exchange=ex,
                        symbol=sym_u,
                        raw_symbol=raw_u,
                        current_interval_hours=cur_iv,
                        phase="CAP_EXPANDED",
                        urgency="confirmed",
                        confidence="high",
                        rule_family="live_cap_expansion",
                        previous_cap_pct=old_cap,
                        current_cap_pct=new_cap,
                        confirmed_at=conf_dt,
                        age_minutes=age_m,
                        dominant_fast_polarity=dom_pol,
                        is_tradfi=tradfi,
                        history_ready=hist_entry is not None,
                        badge_text=f"上限扩至±{new_cap:.2f}%",
                        badge_tone="purple",
                        detail_text=f"{ex.upper()} 资费上限由 ±{old_cap:.2f}% 放宽至 ±{new_cap:.2f}%（{_fmt_cst_hm(conf_dt)} CST 确认）",
                    )

        # 2) TradFi 与恒定周期所关闭自动切频倒计时
        if tradfi:
            return LegIntervalTransitionState(
                exchange=ex,
                symbol=sym_u,
                raw_symbol=raw_u,
                current_interval_hours=cur_iv,
                phase="STABLE",
                rule_family="tradfi_exempt",
                current_cap_pct=cap_pct,
                dominant_fast_polarity=dom_pol,
                is_tradfi=True,
                history_ready=False,
            )
        if ex in CONSTANT_INTERVAL_EXCHANGES:
            return LegIntervalTransitionState(
                exchange=ex,
                symbol=sym_u,
                raw_symbol=raw_u,
                current_interval_hours=cur_iv,
                phase="STABLE",
                rule_family="constant_interval",
                current_cap_pct=cap_pct,
                dominant_fast_polarity=dom_pol,
                is_tradfi=False,
                history_ready=False,
            )

        # 寻找同标的 Binance 锚定腿（供 Bitget 恢复锚定与 Aster 镜像升频/滞留识别）
        bn_peer: MarketSnapshot | None = None
        if ex in {"bitget", "aster"} and peer_markets:
            bn_peer = next(
                (
                    p
                    for p in peer_markets
                    if p.market_type == MarketType.FUTURE
                    and p.exchange.strip().lower() == "binance"
                    and p.symbol.strip().upper() == sym_u
                ),
                None,
            )

        # 3) 加速判定（ESCALATING）：cur >= 2 且具备实源 cap_pct（以及 Aster 镜像 BN）
        if cur_iv >= 2:
            target_accel = {8: 4, 4: 2, 2: 1}.get(cur_iv, 1) if ex == "okx" else 1
            delay_m = EFFECTIVE_DELAY_MINUTES.get(ex, 15)

            if has_real_cap and cap_pct is not None and floor_pct is not None:
                # OKX next_period 100% 锁死触 cap
                if (
                    ex == "okx"
                    and current_locked
                    and proj.reported_rate_pct is not None
                    and isfinite(proj.reported_rate_pct)
                ):
                    rep = float(proj.reported_rate_pct)
                    bound_mag = cap_pct if rep >= 0 else abs(floor_pct)
                    if bound_mag > 0:
                        ratio = abs(rep) / bound_mag
                        if ratio >= 0.99:
                            settle_hm = _fmt_cst_hm(next_settlement)
                            return LegIntervalTransitionState(
                                exchange=ex,
                                symbol=sym_u,
                                raw_symbol=raw_u,
                                current_interval_hours=cur_iv,
                                phase="ESCALATING",
                                urgency="locked_imminent",
                                confidence="locked",
                                rule_family="okx_next_period_locked",
                                target_interval_hours=target_accel,
                                current_cap_pct=cap_pct,
                                earliest_switch_at=next_settlement,
                                dominant_fast_polarity=dom_pol,
                                history_ready=hist_entry is not None,
                                badge_text=f"锁死切{target_accel}h · {round(ratio * 100):.0f}%上限",
                                badge_tone="red",
                                detail_text=f"OKX next_period 当期费率 {rep:+.3f}% 已触及上下限，{settle_hm} CST 整点确定切至 {target_accel}h",
                            )

                # 通用 CEX 加速逼近上限
                proj_r = float(proj.projected_current_rate_pct)
                bound_mag = cap_pct if proj_r >= 0 else abs(floor_pct)
                prem = proj.premium_index_pct
                same_dir_prem = prem is not None and isfinite(prem) and (prem * proj_r > 0)
                if bound_mag > 0:
                    ratio = abs(proj_r) / bound_mag
                    switch_at = next_settlement + timedelta(minutes=delay_m)
                    settle_hm = _fmt_cst_hm(next_settlement)
                    if mins_to_settle <= 35.0 and ratio >= 0.96 and same_dir_prem:
                        return LegIntervalTransitionState(
                            exchange=ex,
                            symbol=sym_u,
                            raw_symbol=raw_u,
                            current_interval_hours=cur_iv,
                            phase="ESCALATING",
                            urgency="imminent",
                            confidence="high",
                            rule_family="cex_cap_escalation",
                            target_interval_hours=target_accel,
                            current_cap_pct=cap_pct,
                            earliest_switch_at=switch_at,
                            dominant_fast_polarity=dom_pol,
                            history_ready=hist_entry is not None,
                            badge_text=f"临切{target_accel}h · {round(ratio * 100):.0f}%上限",
                            badge_tone="red",
                            detail_text=f"{ex.upper()} {settle_hm} CST 结算终值预计达上限 {round(ratio * 100):.0f}%，结算后高概率切至 {target_accel}h",
                        )
                    if mins_to_settle <= 75.0 and ratio >= 0.88 and (prem is None or same_dir_prem):
                        return LegIntervalTransitionState(
                            exchange=ex,
                            symbol=sym_u,
                            raw_symbol=raw_u,
                            current_interval_hours=cur_iv,
                            phase="ESCALATING",
                            urgency="likely",
                            confidence="medium_high",
                            rule_family="cex_cap_escalation",
                            target_interval_hours=target_accel,
                            current_cap_pct=cap_pct,
                            earliest_switch_at=switch_at,
                            dominant_fast_polarity=dom_pol,
                            history_ready=hist_entry is not None,
                            badge_text=f"将触上限 · 或切{target_accel}h",
                            badge_tone="orange",
                            detail_text=f"{ex.upper()} {settle_hm} CST 结算终值已达上限 {round(ratio * 100):.0f}%，关注切入 {target_accel}h 风险",
                        )

            # Aster 慢周期镜像 BN 升频预警
            if ex == "aster" and bn_peer is not None and _allow_anchor_recursion:
                bn_st = self.get_leg_state(
                    bn_peer,
                    peer_markets=peer_markets,
                    trading_schedule=trading_schedule,
                    now=current,
                    _allow_anchor_recursion=False,
                )
                if bn_st.phase == "JUST_ESCALATED" or (
                    bn_st.phase == "ESCALATING" and bn_st.urgency in {"imminent", "locked_imminent"}
                ):
                    mirror_switch_at = bn_st.earliest_switch_at
                    if mirror_switch_at is None:
                        if bn_st.phase == "JUST_ESCALATED":
                            mirror_switch_at = current + timedelta(minutes=delay_m)
                        else:
                            mirror_switch_at = next_settlement + timedelta(minutes=delay_m)
                    return LegIntervalTransitionState(
                        exchange=ex,
                        symbol=sym_u,
                        raw_symbol=raw_u,
                        current_interval_hours=cur_iv,
                        phase="ESCALATING",
                        urgency="likely",
                        confidence="medium_high",
                        rule_family="aster_mirror_bn",
                        target_interval_hours=1,
                        current_cap_pct=cap_pct,
                        earliest_switch_at=mirror_switch_at,
                        dominant_fast_polarity=dom_pol,
                        anchor_exchange="binance",
                        anchor_interval_hours=bn_st.current_interval_hours,
                        badge_text="镜像BN预警 · 或切1h",
                        badge_tone="orange",
                        detail_text="Binance 同标的已切/临切 1h，Aster 历史 98% 同步镜像切 1h，请提前防守",
                    )

            # OKX 4h -> 8h 恢复判定（仅当已知原始默认周期为 8h）
            if ex == "okx" and cur_iv == 4:
                cached_def = self.get_cached_okx_4h_default(raw_u)
                hist_def = hist_entry.default_interval_hours if hist_entry is not None else None
                okx_default_iv = 8 if (cached_def == 8 or hist_def == 8) else 4
                if okx_default_iv == 8 and hist_points:
                    return self._build_okx_revert_state(
                        market=market,
                        cur_iv=4,
                        target_iv=8,
                        assumed=False,
                        hist_points=hist_points,
                        proj=proj,
                        next_settlement=next_settlement,
                        current_locked=current_locked,
                        cap_pct=cap_pct,
                        dom_pol=dom_pol,
                        now=current,
                    )

            return LegIntervalTransitionState(
                exchange=ex,
                symbol=sym_u,
                raw_symbol=raw_u,
                current_interval_hours=cur_iv,
                phase="STABLE",
                rule_family="steady_slow",
                current_cap_pct=cap_pct,
                dominant_fast_polarity=dom_pol,
                history_ready=hist_entry is not None,
            )

        # 4) 快周期恢复与跨所锚定分支（cur_iv in {1, 2}）
        # 4a) Aster 1h：严禁套用 16h 倒计时；BN 已回 4/8h 时标 STUCK_1H_LAG_BN
        if ex == "aster":
            if bn_peer is not None:
                bn_iv = int(bn_peer.funding_interval_hours or 8)
                if bn_iv >= 4:
                    return LegIntervalTransitionState(
                        exchange=ex,
                        symbol=sym_u,
                        raw_symbol=raw_u,
                        current_interval_hours=cur_iv,
                        phase="STUCK_1H_LAG_BN",
                        urgency="pending_follow",
                        confidence="medium_high",
                        rule_family="aster_manual_batch_lag_bn",
                        target_interval_hours=bn_iv,
                        current_cap_pct=cap_pct,
                        dominant_fast_polarity=dom_pol,
                        anchor_exchange="binance",
                        anchor_interval_hours=bn_iv,
                        history_ready=True,
                        badge_text="滞留1h · 等Aster批次拉齐",
                        badge_tone="purple",
                        detail_text=f"滞留 1h · BN 已回 {bn_iv}h · Aster 无自动 16h 恢复，等不定期批次拉齐",
                    )
            return LegIntervalTransitionState(
                exchange=ex,
                symbol=sym_u,
                raw_symbol=raw_u,
                current_interval_hours=cur_iv,
                phase="STABLE",
                rule_family="aster_no_auto_revert",
                current_cap_pct=cap_pct,
                dominant_fast_polarity=dom_pol,
                history_ready=True,
            )

        # 4b) Bitget 1h：强锚定跟随 Binance（21/21 从未早于 BN 恢复）
        if ex == "bitget" and cur_iv == 1 and bn_peer is not None and _allow_anchor_recursion:
            bn_iv = int(bn_peer.funding_interval_hours or 8)
            bn_st = self.get_leg_state(
                bn_peer,
                peer_markets=peer_markets,
                trading_schedule=trading_schedule,
                now=current,
                _allow_anchor_recursion=False,
            )
            if bn_iv == 1:
                bn_streak = bn_st.settled_streak if bn_st.settled_streak is not None else 0
                urg = "blocked" if bn_st.current_bar_qualifies is False else "progress"
                return LegIntervalTransitionState(
                    exchange=ex,
                    symbol=sym_u,
                    raw_symbol=raw_u,
                    current_interval_hours=1,
                    phase="REVERTING",
                    urgency=urg,
                    confidence="medium_high",
                    rule_family="bitget_follow_bn_waiting",
                    default_interval_hours=4,
                    target_interval_hours=4,
                    current_cap_pct=cap_pct,
                    settled_streak=bn_streak,
                    required_streak=16,
                    current_bar_qualifies=bn_st.current_bar_qualifies,
                    earliest_switch_at=None,  # BG 跟随 BN 存在 0~13h 滞后，不提前改写保守时间轴
                    dominant_fast_polarity=dom_pol,
                    anchor_exchange="binance",
                    anchor_interval_hours=1,
                    anchor_streak=bn_streak,
                    history_ready=bn_st.history_ready,
                    badge_text=f"跟BN待回4h · BN {bn_streak}/16h",
                    badge_tone="blue",
                    detail_text=f"Bitget 恢复强锚定 Binance（从未早于 BN 切回），当前 BN 达标 {bn_streak}/16h",
                )
            if bn_iv >= 4:
                bn_hist = self._history_cache.get(("binance", bn_peer.raw_symbol.strip().upper()))
                bn_never_1h = (
                    bn_st.phase != "JUST_REVERTED"
                    and bn_hist is not None
                    and bn_hist.bn_was_1h_recently is False
                )
                if not bn_never_1h:
                    return LegIntervalTransitionState(
                        exchange=ex,
                        symbol=sym_u,
                        raw_symbol=raw_u,
                        current_interval_hours=1,
                        phase="REVERTING",
                        urgency="pending_follow",
                        confidence="medium_high",
                        rule_family="bitget_follow_bn_pending",
                        default_interval_hours=4,
                        target_interval_hours=4,
                        current_cap_pct=cap_pct,
                        current_bar_qualifies=True,
                        earliest_switch_at=None,  # 不改写主保守 BE，入 WATCH + 研判台高亮
                        dominant_fast_polarity=dom_pol,
                        anchor_exchange="binance",
                        anchor_interval_hours=bn_iv,
                        history_ready=(bn_hist is not None or bn_st.phase == "JUST_REVERTED"),
                        badge_text="待跟BN补切4h（BN已回）",
                        badge_tone="orange",
                        detail_text=f"Binance 已回 {bn_iv}h，Bitget 历史多在 0~13h / 亚盘 10:00·13:00 CST 补切 4h（不改写主保守保本线）",
                    )

        # 4c) OKX 1h/2h 12h 滑窗恢复
        if ex == "okx" and cur_iv in {1, 2}:
            target_iv = hist_entry.default_interval_hours if (hist_entry and hist_entry.default_interval_hours in {4, 8}) else 4
            assumed = hist_entry.default_interval_assumed if hist_entry is not None else True
            return self._build_okx_revert_state(
                market=market,
                cur_iv=cur_iv,
                target_iv=target_iv,
                assumed=assumed,
                hist_points=hist_points,
                proj=proj,
                next_settlement=next_settlement,
                current_locked=current_locked,
                cap_pct=cap_pct,
                dom_pol=dom_pol,
                now=current,
            )

        # 4d) Binance / Bybit / Gate / Bitget(未上BN或BN未曾1h启发式) 16 次 1h 恢复模型
        if ex in {"binance", "bybit", "gate", "bitget"} and cur_iv == 1:
            is_bg_heuristic = ex == "bitget"
            rule_family = (
                "bitget_heuristic_16h"
                if is_bg_heuristic
                else f"{ex}_16h_025"
            )
            base_conf = "medium_heuristic" if is_bg_heuristic else "high"
            if ex == "bybit":
                target_iv = hist_entry.default_interval_hours if (hist_entry and hist_entry.default_interval_hours in {4, 8}) else 4
                assumed = hist_entry.default_interval_assumed if hist_entry is not None else True
            else:
                target_iv = 4
                assumed = False

            cur_qualifies = _qualifies_16h_rate(ex, float(proj.projected_current_rate_pct))
            if not hist_points:
                return LegIntervalTransitionState(
                    exchange=ex,
                    symbol=sym_u,
                    raw_symbol=raw_u,
                    current_interval_hours=1,
                    phase="REVERTING",
                    urgency="blocked" if not cur_qualifies else "progress",
                    confidence="low",
                    rule_family=rule_family,
                    default_interval_hours=target_iv,
                    default_interval_assumed=assumed,
                    target_interval_hours=target_iv,
                    current_cap_pct=cap_pct,
                    settled_streak=None,
                    required_streak=16,
                    current_bar_qualifies=cur_qualifies,
                    dominant_fast_polarity=dom_pol,
                    history_ready=False,
                    badge_text=(
                        f"待回{target_iv}h · 历史同步中"
                        if cur_qualifies
                        else f"待回{target_iv}h · 本期超0.025%"
                    ),
                    badge_tone="default",
                    detail_text=f"{ex.upper()} 1h 历史尚未水合完成，暂不预测切回 {target_iv}h 时刻",
                )

            streak, last_settled_dt = count_consecutive_1h_streak(ex, hist_points, now=current)
            delay_m = EFFECTIVE_DELAY_MINUTES.get(ex, 15)
            overdue = False
            earliest_at: datetime | None = None
            if streak >= 16 and last_settled_dt is not None:
                raw_target = last_settled_dt + timedelta(minutes=delay_m)
                if current > raw_target + timedelta(minutes=OVERDUE_GRACE_MINUTES):
                    overdue = True
                    urgency = "overdue"
                    conf = "low"
                    earliest_at = None
                else:
                    # 16 次空窗期防护（M-06/M-07）：绝不产生负倒计时
                    earliest_at = max(current + timedelta(seconds=60), raw_target)
                    urgency = "imminent"
                    conf = base_conf
            elif cur_qualifies:
                rem_needed = max(1, 16 - streak)
                earliest_at = next_settlement + timedelta(hours=rem_needed - 1) + timedelta(minutes=delay_m)
                urgency = "imminent" if streak >= 14 else "progress"
                conf = base_conf
            else:
                earliest_at = None
                urgency = "blocked"
                conf = "low"

            cst_hm = _fmt_cst_hm(earliest_at)
            if overdue:
                badge = f"待回{target_iv}h · {streak}/16h（延后未切）"
                tone = "default"
                detail = f"{ex.upper()} 已连续 {streak}/16h 达标但超生效缓冲仍维持 1h，已降级置信度"
            elif not cur_qualifies and streak < 16:
                badge = f"待回{target_iv}h · {streak}/16h（本期超0.025%）"
                tone = "default"
                detail = f"{ex.upper()} 当前 1h 已连续达标 {streak}/16h，但本期终值预计超 ±0.025%，进度暂阻断"
            elif urgency == "imminent" and cst_hm:
                badge = f"将回{target_iv}h · {streak}/16h（最快{cst_hm}）"
                tone = "orange" if not is_bg_heuristic else "blue"
                detail = f"{ex.upper()} 预计 {cst_hm} CST 达标切回 {target_iv}h（{streak}/16h）"
            else:
                badge = f"待回{target_iv}h · {streak}/16h"
                tone = "blue"
                detail = (
                    f"{ex.upper()} 1h 恢复进度 {streak}/16h，预计最快 {cst_hm} CST 切回 {target_iv}h"
                    if cst_hm
                    else f"{ex.upper()} 1h 恢复进度 {streak}/16h"
                )

            return LegIntervalTransitionState(
                exchange=ex,
                symbol=sym_u,
                raw_symbol=raw_u,
                current_interval_hours=1,
                phase="REVERTING",
                urgency=urgency,
                confidence=conf,
                rule_family=rule_family,
                default_interval_hours=target_iv,
                default_interval_assumed=assumed,
                target_interval_hours=target_iv,
                current_cap_pct=cap_pct,
                settled_streak=streak,
                required_streak=16,
                current_bar_qualifies=cur_qualifies,
                earliest_switch_at=earliest_at,
                switch_overdue=overdue,
                dominant_fast_polarity=dom_pol,
                history_ready=True,
                badge_text=badge,
                badge_tone=tone,
                detail_text=detail,
            )

        return LegIntervalTransitionState(
            exchange=ex,
            symbol=sym_u,
            raw_symbol=raw_u,
            current_interval_hours=cur_iv,
            phase="STABLE",
            rule_family="default_stable",
            current_cap_pct=cap_pct,
            dominant_fast_polarity=dom_pol,
            history_ready=hist_entry is not None,
        )

    def _build_okx_revert_state(
        self,
        *,
        market: MarketSnapshot,
        cur_iv: int,
        target_iv: int,
        assumed: bool,
        hist_points: Sequence[FundingHistoryPoint],
        proj: Any,
        next_settlement: datetime,
        current_locked: bool,
        cap_pct: float | None,
        dom_pol: int,
        now: datetime,
    ) -> LegIntervalTransitionState:
        sym_u = market.symbol.strip().upper()
        raw_u = market.raw_symbol.strip().upper()
        period1 = (
            float(market.funding_next_rate_pct)
            if (current_locked and market.funding_next_rate_pct is not None and isfinite(market.funding_next_rate_pct))
            else None
        )
        cur_ok, qual_h, earliest_grid, overdue = evaluate_okx_12h_window(
            hist_points,
            now=now,
            current_interval_hours=cur_iv,
            target_interval_hours=target_iv,
            next_settlement=next_settlement,
            projected_period0_rate_pct=float(proj.projected_current_rate_pct),
            projected_period1_rate_pct=period1,
            steady_rate_pct=float(proj.steady_rate_pct),
        )
        qual_int = int(round(qual_h))
        if not hist_points:
            return LegIntervalTransitionState(
                exchange="okx",
                symbol=sym_u,
                raw_symbol=raw_u,
                current_interval_hours=cur_iv,
                phase="REVERTING",
                urgency="blocked" if not cur_ok else "progress",
                confidence="low",
                rule_family="okx_12h_020_window",
                default_interval_hours=target_iv,
                default_interval_assumed=assumed,
                target_interval_hours=target_iv,
                current_cap_pct=cap_pct,
                current_bar_qualifies=cur_ok,
                window_qualified_hours=0.0,
                window_required_hours=float(OKX_WINDOW_HOURS),
                dominant_fast_polarity=dom_pol,
                history_ready=False,
                badge_text=f"待回{target_iv}h · 历史同步中" if cur_ok else f"待回{target_iv}h · 本期超0.20%",
                badge_tone="default",
                detail_text="OKX 历史实结尚未水合完成，暂不预测切回网格",
            )

        cst_hm = _fmt_cst_hm(earliest_grid)
        hrs_to_grid = ((earliest_grid - now).total_seconds() / 3600.0) if earliest_grid is not None else None
        if overdue:
            urgency = "overdue"
            conf = "low"
            earliest_grid = None
            badge = f"待回{target_iv}h · {qual_int}/12h（延后未切）"
            tone = "default"
            detail = f"OKX 满足 12h ≤±0.20% 但过默认整点仍未切回 {target_iv}h，已降级置信度"
        elif not cur_ok:
            urgency = "blocked"
            conf = "low"
            badge = f"待回{target_iv}h · {qual_int}/12h（本期超0.20%）"
            tone = "default"
            detail = f"OKX 当前窗口达标 {qual_int}/12h，但本期预计超 ±0.20% 暂无法切回 {target_iv}h"
        elif earliest_grid is not None and hrs_to_grid is not None and hrs_to_grid <= 2.05:
            urgency = "imminent"
            conf = "high" if not assumed else "medium_heuristic"
            badge = f"将回{target_iv}h · {qual_int}/12h（最快{cst_hm}）"
            tone = "orange"
            detail = f"OKX 预计 {cst_hm} CST 默认整点达标切回 {target_iv}h（{qual_int}/12h）"
        else:
            urgency = "progress"
            conf = "high" if (earliest_grid is not None and not assumed) else "medium_heuristic"
            badge = f"待回{target_iv}h · {qual_int}/12h"
            tone = "blue"
            detail = (
                f"OKX (grid-12h, grid] 达标 {qual_int}/12h，预计最快 {cst_hm} CST 切回 {target_iv}h"
                if cst_hm
                else f"OKX 12h 恢复窗达标 {qual_int}/12h"
            )

        return LegIntervalTransitionState(
            exchange="okx",
            symbol=sym_u,
            raw_symbol=raw_u,
            current_interval_hours=cur_iv,
            phase="REVERTING",
            urgency=urgency,
            confidence=conf,
            rule_family="okx_12h_020_window",
            default_interval_hours=target_iv,
            default_interval_assumed=assumed,
            target_interval_hours=target_iv,
            current_cap_pct=cap_pct,
            current_bar_qualifies=cur_ok,
            window_qualified_hours=qual_h,
            window_required_hours=float(OKX_WINDOW_HOURS),
            earliest_switch_at=earliest_grid,
            switch_overdue=overdue,
            dominant_fast_polarity=dom_pol,
            history_ready=True,
            badge_text=badge,
            badge_tone=tone,
            detail_text=detail,
        )

    def build_transitions_map(
        self,
        markets: Sequence[MarketSnapshot],
        *,
        trading_schedule: BinanceTradingScheduleSnapshot | None = None,
        now: datetime | None = None,
    ) -> dict[tuple[str, str], LegIntervalTransitionState]:
        """为一组同币合约构建 `(exchange.lower(), raw_symbol.upper()) -> LegIntervalTransitionState` 映射。"""
        current = _as_utc(now)
        out: dict[tuple[str, str], LegIntervalTransitionState] = {}
        for m in markets:
            if m.market_type != MarketType.FUTURE:
                continue
            key = (m.exchange.strip().lower(), m.raw_symbol.strip().upper())
            if key in out:
                continue
            out[key] = self.get_leg_state(
                m,
                peer_markets=markets,
                trading_schedule=trading_schedule,
                now=current,
            )
        return out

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
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import json
import logging
from math import isfinite, log10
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
from app.models.settings import BigSpreadMute, FeeSettings, RiskSettings, normalize_mute_symbol
from app.services.arb_regime_analyzer import (
    ArbitrageRegimeReport,
    FUNDING_MISMATCH_FLAG_CODE,
    FUNDING_RESET_FLAG_CODE,
    FUNDING_RULE_CHANGE_FLAG_CODE,
    FundingRuleChangeIndex,
    RollingPremiumFundingMemory,
    TRAP_FLAG_CODE,
    analyze_arb_regime,
)
from app.services.big_spread_alert import big_spread_is_muted
from app.services.data_filters import ignored_exchange_set, symbol_is_excluded
from app.services.delisting_context import DELISTING_FLAG_CODE, DelistingContextIndex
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
    build_funding_arbitrage_preview,
    evaluate_funding_arbitrage_pair,
)
from app.services.market_sessions import is_opportunity_tradable
from app.services.orderbook_validator import (
    DEFAULT_LADDER_NOTIONALS,
    NotionalLadderResult,
    OrderBookDepthValidator,
)
from app.services.risk_labels import known_volume_24h_usdt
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
        min_bucket = (now_s // BASELINE_BUCKET_SECONDS) - BASELINE_BUCKETS
        vals: list[float] = []
        earliest_b: int | None = None
        for b, v in zip(self.buckets, self.values):
            if b >= min_bucket:
                vals.append(float(v))
                if earliest_b is None or b < earliest_b:
                    earliest_b = int(b)
        return vals, earliest_b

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


class SemiSignalRepository:
    """仅持久化 ACTIONABLE 信号至 SQLite semi_signals（上限 1000 条），驱动深链回查与 dismiss 重试。"""

    def __init__(self, db: aiosqlite.Connection, *, max_rows: int = MAX_STORED_SEMI_SIGNALS) -> None:
        self.db = db
        self.max_rows = max(64, max_rows)
        self._lock = asyncio.Lock()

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
        return {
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
            "updated_at_ms": int(row["updated_at_ms"]),
        }

    async def upsert_actionable(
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
                old_delivered_ended_ms = _valid_epoch_ms(old_raw_metrics.get("_last_delivered_ended_at_ms"))
                old_delivered_end_status = str(old_raw_metrics.get("_last_delivered_end_status") or "")
                old_delivered_has_delist = bool(old_raw_metrics.get("_last_delivered_has_delisting"))
                old_delivered_blocked_legs = old_raw_metrics.get("_last_delivered_blocked_legs")
                old_pushed_net = old_raw_metrics.get(
                    "_last_pushed_net_edge_pct",
                    old_raw_metrics.get("conservative_net_edge_pct", old_raw_metrics.get("net_edge_pct")),
                )
                last_escalated_ms = int(
                    old_raw_metrics.get("_last_escalated_at_ms") or old_created_ms
                )
                new_net = candidate.metrics.get(
                    "conservative_net_edge_pct", candidate.metrics.get("net_edge_pct")
                )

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

                should_escalate = newly_delisting or (
                    is_live_active
                    and old_pushed_net is not None
                    and new_net is not None
                    and float(new_net) >= float(old_pushed_net) + escalation_edge_delta_pct
                    and (ts - last_escalated_ms) >= escalation_cooldown_ms
                )
                if is_live_active and not should_escalate:
                    # 活跃未过期且无显著边际扩张：仅静默刷新指标与备选路线，绝不重置 pending_push、不递增 source_version、不无限顺延 TTL
                    silent_metrics = dict(candidate.metrics)
                    if old_pushed_net is not None:
                        silent_metrics["_last_pushed_net_edge_pct"] = old_pushed_net
                    silent_metrics["_last_escalated_at_ms"] = last_escalated_ms
                    silent_metrics["first_triggered_at_ms"] = old_first_ms
                    silent_metrics["wave_trigger_count"] = old_wave_count
                    silent_metrics["_wave_pushed_count"] = old_pushed_count
                    silent_metrics["_wave_first_pushed_at_ms"] = old_first_pushed_ms
                    silent_metrics["_active_on_pingdeck"] = old_active_on_pd
                    silent_metrics["_cycle_delivered"] = old_cycle_delivered
                    if old_delivered_net is not None:
                        silent_metrics["_last_delivered_net_edge_pct"] = old_delivered_net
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
                    pushed_metrics["_active_on_pingdeck"] = old_active_on_pd
                    # 仅在线升级延续当次激活送达位；非活跃重激活开启新周期，必须等待实际送达成功才置 True
                    pushed_metrics["_cycle_delivered"] = old_cycle_delivered if is_live_active else False
                    if old_delivered_net is not None:
                        pushed_metrics["_last_delivered_net_edge_pct"] = old_delivered_net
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
                            candidate.expires_at_ms,
                            next_created_at_ms,
                            ts,
                            candidate.signal_key,
                        ),
                    )
            else:
                sig_id = candidate.signal_id
                init_metrics = dict(candidate.metrics)
                init_metrics["_last_pushed_net_edge_pct"] = candidate.metrics.get(
                    "conservative_net_edge_pct", candidate.metrics.get("net_edge_pct")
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
    ) -> dict[str, dict[str, Any]]:
        """批量查询指定策略与币种最近一条已实际送达 PingDeck 且已结束的历史记录，驱动同币重推冷却。"""
        norm_syms = sorted({str(s).upper() for s in symbols if s})
        if not norm_syms:
            return {}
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

            has_cycle_tracking = "_cycle_delivered" in raw_metrics
            cand_ended_ms: int | None = None
            cand_status = status
            cand_net: float | None = None
            cand_delist = row_has_delisting
            cand_blocked_legs: list[list[str]] | None = None

            if has_cycle_tracking:
                cycle_delivered = bool(raw_metrics.get("_cycle_delivered"))
                if status == "ACTIVE" and exp_ms <= now_ms and cycle_delivered:
                    # 当次已送达信号自然过期尚未经 mark_pending_dismiss
                    cand_ended_ms = exp_ms
                    cand_status = "EXPIRED"
                    cand_net = _finite_float(
                        raw_metrics.get(
                            "_last_delivered_net_edge_pct",
                            raw_metrics.get("conservative_net_edge_pct", raw_metrics.get("net_edge_pct")),
                        )
                    )
                    cand_delist = row_has_delisting
                else:
                    # 统一读取固化后的最近真实送达终态，杜绝未送达/push_failed 或 dismiss 重试污染冷却起点与破冷却门槛
                    cand_ended_ms = _valid_epoch_ms(raw_metrics.get("_last_delivered_ended_at_ms"))
                    cand_status = str(raw_metrics.get("_last_delivered_end_status") or status)
                    cand_net = _finite_float(raw_metrics.get("_last_delivered_net_edge_pct"))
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
                    cand_net = _finite_float(
                        raw_metrics.get(
                            "_last_pushed_net_edge_pct",
                            raw_metrics.get("conservative_net_edge_pct", raw_metrics.get("net_edge_pct")),
                        )
                    )

            if cand_ended_ms is None:
                continue
            prev = latest.get(sym_u)
            if prev is not None and cand_ended_ms <= int(prev["ended_at_ms"]):
                continue
            latest[sym_u] = {
                "status": cand_status,
                "ended_at_ms": cand_ended_ms,
                "last_pushed_net_edge_pct": cand_net,
                "has_delisting": cand_delist,
                "blocked_legs": cand_blocked_legs,
            }

        for sym_u, info in latest.items():
            dis_ts = latest_dismissed_ms.get(sym_u)
            if dis_ts is not None and dis_ts >= int(info["ended_at_ms"]):
                info["status"] = "DISMISSED"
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

    async def mark_pending_dismiss(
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
                "SELECT delivery_state, source_version, metrics_json, red_flags_json FROM semi_signals WHERE signal_id = ?",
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
        now_ms: int | None = None,
    ) -> bool:
        """静默刷新 ACTIVE 信号的实时展示指标与评分：保留全部内部状态字段，不递增 source_version、不改 delivery_state 与 TTL。"""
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
            direct = (buy_pat in {"*", b}) and (sell_pat in {"*", s})
            reverse = both_directions and (buy_pat in {"*", s}) and (sell_pat in {"*", b})
            if direct or reverse:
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
            if b == ex or s == ex:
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
        async with self._lock:
            async with self.db.execute(
                "SELECT delivery_state, retry_count, expires_at_ms, created_at_ms, metrics_json FROM semi_signals WHERE signal_id = ?",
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
                    delivered_net = _finite_float(
                        raw_metrics.get("conservative_net_edge_pct", raw_metrics.get("net_edge_pct"))
                    )
                    if delivered_net is not None:
                        raw_metrics["_last_delivered_net_edge_pct"] = delivered_net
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
    }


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
    strategy_zh = {
        "SPREAD_REVERSION": "价差脉冲",
        "FUNDING_CARRY": "资费套利",
        "EVENT_DRIVEN": "事件驱动",
    }.get(strategy, strategy)
    first_info = _build_first_triggered_info(sig, metrics, now_ms=ts)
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
            "message_key": sig["signal_key"],
            "source_version": ver,
            "group_key": sig["symbol"],
            "expires_at": exp_s,
            "metadata": dismiss_meta,
            "card": {
                "theme": "gray",
                "status": "failed",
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
    if open_pct is not None:
        body_parts.append(f"可执行开仓 {float(open_pct):+.2f}%")
    if net_pct is not None:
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

    card_metrics: list[dict[str, Any]] = []
    if open_pct is not None:
        card_metrics.append({"label": "可执行开仓", "value": f"{float(open_pct):+.2f}%", "trend": "up"})
    if net_pct is not None:
        card_metrics.append({
            "label": "参考档净边际",
            "value": f"{float(net_pct):+.2f}%",
            "tone": "success" if float(net_pct) > 0.2 else "warning",
        })
    if cap_usdt is not None:
        card_metrics.append({"label": "正边际容量", "value": f"{float(cap_usdt):,.0f}U", "tone": "muted"})

    fields: list[dict[str, Any]] = []
    if delist_flag:
        delist_val = str(delist_flag.get("detail") or delist_flag.get("title") or "该标的近期存在交易所下架公告")
        fields.append({"label": "⚠️ 下架提醒", "value": delist_val[:160], "short": False, "tone": "danger"})
    fields.append({"label": "路线", "value": f"买 {buy_label} → 卖 {sell_label}", "short": False})
    if funding_summary is not None:
        fields.append(funding_summary["direction_field"])
        if funding_summary["legs_field"] is not None:
            fields.append(funding_summary["legs_field"])
    score_val = _finite_float(sig.get("score"))
    fields.extend([
        {"label": "综合评分", "value": f"{(score_val if score_val is not None else 0.0):.0f}/100", "short": True},
        {"label": "策略类型", "value": strategy_zh, "short": True},
    ])
    if first_info is not None:
        fields.append({"label": "首报时间", "value": first_info["field_value"], "short": True})
    other_flags = [f for f in raw_flags if isinstance(f, dict) and f.get("code") != DELISTING_FLAG_CODE]
    regime_code = str(metrics.get("regime_code") or "")
    regime_label = str(metrics.get("regime_label") or "")
    if regime_code in {"PREMIUM_COLLAPSE_LAG", "PREMIUM_SURGE_LAG", "FUNDING_INTERVAL_CHANGE"} and regime_label:
        fields.append({
            "label": "结构判定",
            "value": regime_label[:80],
            "short": True,
            "tone": "success" if regime_code == "PREMIUM_COLLAPSE_LAG" else "warning",
        })
    if other_flags:
        warn_titles = "、".join(str(f.get("title") or f.get("code")) for f in other_flags[:3])
        fields.append({"label": "风险提醒", "value": warn_titles[:120], "short": False, "tone": "warning"})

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
    tags.extend([
        {"text": strategy_zh, "color": "orange" if strategy == "SPREAD_REVERSION" else "blue"},
        {"text": sig["pair_type"], "color": "gray"},
    ])
    if funding_summary is not None and funding_summary["tag"] is not None:
        tags.append(funding_summary["tag"])
    card: dict[str, Any] = {
        "theme": "red" if delist_flag else ("orange" if strategy == "SPREAD_REVERSION" else "blue"),
        "tags": tags,
        "metrics": card_metrics,
        "fields": fields,
        "actions": actions,
        "markdown": body,
    }
    if triage_url:
        card["link"] = {"url": triage_url, "label": "打开一屏研判台"}

    active_metadata: dict[str, Any] = {
        "signal_id": sig_id,
        "strategy_type": strategy,
        "symbol": sig["symbol"],
        "pair_type": sig["pair_type"],
        "route": route,
    }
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
        "message_key": sig["signal_key"],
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
    ) -> None:
        self.repo = repo
        self.base_url = base_url.rstrip("/")
        self.hook_token = hook_token.strip()
        self.web_base_url = web_base_url.strip()
        self.channel_slug = channel_slug
        self._client = client
        self._owns_client = client is None

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.hook_token)

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client and not self._client.is_closed:
            await self._client.aclose()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0))
        return self._client

    async def _post_hook(self, payload: dict[str, Any]) -> tuple[bool, bool, str]:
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


def _alt_route_summary(cand: SemiAutoSignalCandidate) -> dict[str, Any]:
    """生成同币被折叠备选路线摘要（完整保留 raw_symbol 与 hl_dex，供双端一键切换研判）。"""
    r = cand.route
    m = cand.metrics
    return {
        "signal_key": cand.signal_key,
        "symbol": cand.symbol,
        "pair_type": cand.pair_type,
        "strategy_type": cand.strategy_type,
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
        "max_positive_edge_usdt": m.get("max_positive_edge_usdt"),
        "score": round(cand.score, 2),
    }


def _with_alt_routes(
    cand: SemiAutoSignalCandidate,
    alts: list[SemiAutoSignalCandidate],
    *,
    max_alts: int = 3,
) -> SemiAutoSignalCandidate:
    if not alts:
        return cand
    merged_metrics = dict(cand.metrics)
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
) -> float:
    """基于实测 depth20 净边际、正边际容量与流动性重算最终排序分（0–100），杜绝浅盘反超深盘。"""
    edge_score = max(0.0, min(40.0, conservative_net_edge_pct * 25.0))
    if max_positive_edge_usdt >= 500.0:
        # 500U→~5, 1500U→~14, 5000U+→25
        cap_score = max(5.0, min(25.0, 5.0 + 20.0 * log10(max_positive_edge_usdt / 500.0)))
    elif max_positive_edge_usdt > 0:
        cap_score = max(0.0, 5.0 * (max_positive_edge_usdt / 500.0))
    else:
        cap_score = 0.0
    if volume_24h_usdt >= 500_000.0:
        vol_score = max(3.0, min(15.0, 3.0 + 9.2 * log10(volume_24h_usdt / 500_000.0)))
    else:
        vol_score = max(0.0, 3.0 * (max(0.0, volume_24h_usdt) / 500_000.0))
    impulse_score = 15.0 if is_fresh_impulse else 4.0
    breakout_score = 5.0 if (delta_from_p50_pct is not None and delta_from_p50_pct >= 0.5) else (
        2.5 if (delta_from_p50_pct is not None and delta_from_p50_pct >= 0.3) else 0.0
    )
    return round(min(100.0, max(0.0, edge_score + cap_score + vol_score + impulse_score + breakout_score)), 2)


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
        premium_funding_memory: RollingPremiumFundingMemory | None = None,
        funding_rule_index: FundingRuleChangeIndex | None = None,
        open_gate_index: ExchangeOpenGateIndex | None = None,
    ) -> None:
        self.baseline = baseline
        self.event_intel = event_intel
        self.orderbook_validator = orderbook_validator
        self.repo = repo
        self.thresholds = thresholds or SemiSignalThresholds()
        self.delisting_index = delisting_index
        self.premium_funding_memory = premium_funding_memory or RollingPremiumFundingMemory()
        self.funding_rule_index = funding_rule_index
        self.open_gate_index = open_gate_index
        self.excluded_ref_exchanges = frozenset(ex.strip().lower() for ex in excluded_ref_exchanges if ex and ex.strip())
        self.excluded_signal_exchanges = frozenset(
            ex.strip().lower() for ex in excluded_signal_exchanges if ex and ex.strip()
        )
        # 有界追踪突发偏离首次出现时间与最近确认时间（区分 3m 脉冲与 >15m 持续结构性脱锚，抗单拍闪断清零）
        self._breakout_state: OrderedDict[str, tuple[int, int]] = OrderedDict()
        self._watch_queue: list[SemiAutoSignalCandidate] = []
        # 近期 WATCH 信号有界兜底索引（避免观察项短时抖动出队或轮换瞬间触发研判单 404）
        self._recent_watch_by_id: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        # 实时运行时静音/黑名单快照（防 evaluate 在途挂起恢复后用旧 risk_settings 复活刚屏蔽信号）
        self._runtime_mutes: dict[tuple[str, str, str], BigSpreadMute] = {}
        self._runtime_muted_exchanges: frozenset[str] = frozenset()
        # 价差回落撤旧防抖计数：signal_id -> (source_version, 连续回落拍数)，巡检末尾按活跃集合裁剪保持有界
        self._spread_drop_streaks: dict[str, tuple[int, int]] = {}
        # 资费净收益回落/失效撤旧防抖计数：signal_id -> (source_version, 连续失效拍数)，巡检末尾按活跃集合裁剪保持有界
        self._funding_drop_streaks: dict[str, tuple[int, int]] = {}
        # 连续限价带临界撤旧防抖（0% < headroom <= 0.25% 需 2 拍确认，实质越界 <=0% 与离散禁开 1 拍即撤）
        self._price_limit_block_streaks: dict[str, tuple[int, int]] = {}
        # 活跃路线缺席计数：(symbol, strategy_type) -> (incumbent_signal_key, 连续缺席拍数)，防单拍掉队触发 5s 乒乓切换
        self._route_absent_streaks: dict[tuple[str, str], tuple[str, int]] = {}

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
        if self._runtime_muted_exchanges and (b in self._runtime_muted_exchanges or s in self._runtime_muted_exchanges):
            return True
        if not self._runtime_mutes:
            return False
        sym_norm = normalize_mute_symbol(cand.symbol)
        for m in self._runtime_mutes.values():
            if not m.is_active(now) or normalize_mute_symbol(m.symbol) != sym_norm:
                continue
            direct = (m.buy_exchange in {"*", b}) and (m.sell_exchange in {"*", s})
            reverse = m.both_directions and (m.buy_exchange in {"*", s}) and (m.sell_exchange in {"*", b})
            if direct or reverse:
                return True
        return False

    @property
    def watch_queue(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self._watch_queue]

    def _record_recent_watch(self, items: list[SemiAutoSignalCandidate]) -> None:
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

    def get_watch_signal(self, signal_id: str) -> dict[str, Any] | None:
        """零锁内存查找 WATCH 信号（先查当前队列，再查近期有界缓存），避免阻塞于 SQLite。"""
        for item in self._watch_queue:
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
    ) -> int:
        """静音或加入黑名单后立即从内存 WATCH 队列剔除匹配项，避免等待下一轮 5s 刷新。"""
        sym_norm = normalize_mute_symbol(symbol)
        buy_pat = buy_exchange.strip().lower() or "*"
        sell_pat = sell_exchange.strip().lower() or "*"
        kept: list[SemiAutoSignalCandidate] = []
        removed = 0
        for item in self._watch_queue:
            if normalize_mute_symbol(item.symbol) == sym_norm:
                b = str(item.route.get("buy_exchange", "")).lower()
                s = str(item.route.get("sell_exchange", "")).lower()
                direct = (buy_pat in {"*", b}) and (sell_pat in {"*", s})
                reverse = both_directions and (buy_pat in {"*", s}) and (sell_pat in {"*", b})
                if direct or reverse:
                    removed += 1
                    continue
            kept.append(item)
        if removed:
            self._watch_queue = kept
        return removed

    def prune_watch_matching_exchange(self, exchange: str) -> int:
        """交易所加入黑名单后立即从内存 WATCH 队列剔除涉及该交易所的全部条目。"""
        ex = exchange.strip().lower()
        if not ex:
            return 0
        kept: list[SemiAutoSignalCandidate] = []
        removed = 0
        for item in self._watch_queue:
            b = str(item.route.get("buy_exchange", "")).lower()
            s = str(item.route.get("sell_exchange", "")).lower()
            if b == ex or s == ex:
                removed += 1
                continue
            kept.append(item)
        if removed:
            self._watch_queue = kept
        return removed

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
            if opp.type == OpportunityType.SS or self._is_reverse_sf(opp):
                continue
            if symbol_is_excluded(opp.symbol, risk_settings):
                continue
            if {opp.buy_exchange.lower(), opp.sell_exchange.lower()} & effective_excluded:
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
        breakout_delta_pct = max(0.0, float(self.thresholds.repush_breakout_edge_delta_pct))
        delist_breakout_delta_pct = max(
            breakout_delta_pct, float(self.thresholds.delisting_repush_breakout_edge_delta_pct)
        )

        # 仅对当前无活跃信号的新触发/重激活币种批量查一次近期已送达记录，避免 N+1 查询
        cooldown_lookup_syms = [
            sym for sym in by_symbol if not active_by_group.get((sym, strategy_type))
        ]
        recent_delivered: dict[str, dict[str, Any]] = {}
        if self.repo is not None and cooldown_lookup_syms and (base_cooldown_s > 0 or delist_cooldown_s > 0):
            recent_delivered = await self.repo.list_latest_delivered_by_group(
                strategy_type, cooldown_lookup_syms, now_ms=now_ms
            )

        for sym, group in by_symbol.items():
            # 按同路线去重（保留最高分）后降序排列
            best_by_key: dict[str, SemiAutoSignalCandidate] = {}
            for item in group:
                prev = best_by_key.get(item.signal_key)
                if prev is None or item.score > prev.score:
                    best_by_key[item.signal_key] = item
            ranked = sorted(best_by_key.values(), key=lambda c: c.score, reverse=True)
            if not ranked:
                continue

            existing_actives = active_by_group.get((sym, strategy_type), [])
            existing_primary = existing_actives[0] if existing_actives else None
            best = ranked[0]
            chosen = best

            if existing_primary is not None:
                incumbent_key = str(existing_primary["signal_key"])
                incumbent = next((c for c in ranked if c.signal_key == incumbent_key), None)
                incumbent_age_s = max(0.0, (now_ms - int(existing_primary["created_at_ms"])) / 1000.0)
                if incumbent is not None:
                    self._route_absent_streaks.pop((sym, strategy_type), None)
                    if best.signal_key != incumbent.signal_key:
                        req_margin = urgent_switch_margin if incumbent_age_s < min_hold_s else switch_margin
                        if (best.score - incumbent.score) < req_margin:
                            # 新挑战路线分差未过防抖阈值（60s 驻留期内需 >=15 分压倒性优势）：保留原活跃路线并将挑战路线刷入 alt_routes
                            chosen = incumbent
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
                                suppressed_out.append(
                                    SemiAutoSignalCandidate(
                                        signal_id=watch_signal_id(
                                            chosen.signal_key,
                                            buy_raw_symbol=chosen.route.get("buy_raw_symbol"),
                                            sell_raw_symbol=chosen.route.get("sell_raw_symbol"),
                                        ),
                                        signal_key=chosen.signal_key,
                                        strategy_type=chosen.strategy_type,
                                        tier="WATCH",
                                        symbol=chosen.symbol,
                                        pair_type=chosen.pair_type,
                                        route=chosen.route,
                                        metrics=chosen.metrics,
                                        red_flags=chosen.red_flags,
                                        score=chosen.score,
                                        expires_at_ms=chosen.expires_at_ms,
                                        created_at_ms=chosen.created_at_ms,
                                    )
                                )
                            continue
                        self._route_absent_streaks.pop((sym, strategy_type), None)
            else:
                # 同币当前无活跃信号：校验撤旧/到期后的同币重推冷却（用户手动解除静音的 DISMISSED 不触发冷却）
                prev_info = recent_delivered.get(sym)
                if prev_info is not None and prev_info["status"] != "DISMISSED":
                    # 若上次撤旧因单所开仓门禁阻断，且新候选双腿均不涉及该受限 (exchange, market_type)，豁免同币冷却立即放行健康路线
                    prev_blocked_raw = prev_info.get("blocked_legs")
                    prev_blocked_set = {
                        (str(pair[0]).lower(), str(pair[1]).lower())
                        for pair in (prev_blocked_raw if isinstance(prev_blocked_raw, list) else ())
                        if isinstance(pair, (list, tuple)) and len(pair) == 2
                    }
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
                    exempt_by_healthy_replacement = bool(prev_blocked_set and not (cand_leg_set & prev_blocked_set))
                    cand_has_delist = any(
                        isinstance(f, dict) and f.get("code") == DELISTING_FLAG_CODE
                        for f in chosen.red_flags
                    )
                    is_delisting = cand_has_delist or bool(prev_info.get("has_delisting"))
                    cd_s = delist_cooldown_s if is_delisting else base_cooldown_s
                    elapsed_s = (now_ms - int(prev_info["ended_at_ms"])) / 1000.0
                    if (not exempt_by_healthy_replacement) and cd_s > 0 and -5.0 <= elapsed_s < cd_s:
                        new_net = _finite_float(
                            chosen.metrics.get(
                                "conservative_net_edge_pct", chosen.metrics.get("net_edge_pct")
                            )
                        )
                        prev_net = _finite_float(prev_info.get("last_pushed_net_edge_pct"))
                        req_breakout = delist_breakout_delta_pct if is_delisting else breakout_delta_pct
                        breaks_cooldown = (
                            new_net is not None
                            and prev_net is not None
                            and new_net >= prev_net + req_breakout
                        )
                        if not breaks_cooldown:
                            if suppressed_out is not None:
                                suppressed_out.append(
                                    SemiAutoSignalCandidate(
                                        signal_id=watch_signal_id(
                                            chosen.signal_key,
                                            buy_raw_symbol=chosen.route.get("buy_raw_symbol"),
                                            sell_raw_symbol=chosen.route.get("sell_raw_symbol"),
                                        ),
                                        signal_key=chosen.signal_key,
                                        strategy_type=chosen.strategy_type,
                                        tier="WATCH",
                                        symbol=chosen.symbol,
                                        pair_type=chosen.pair_type,
                                        route=chosen.route,
                                        metrics=chosen.metrics,
                                        red_flags=chosen.red_flags,
                                        score=chosen.score,
                                        expires_at_ms=chosen.expires_at_ms,
                                        created_at_ms=chosen.created_at_ms,
                                    )
                                )
                            continue

            alts = [c for c in ranked if c.signal_key != chosen.signal_key]
            winner = _with_alt_routes(chosen, alts)
            winners.append(winner)

            if self.repo is not None:
                # 先撤旧除胜出路线外的同币旧活跃信号，保证 PingDeck 队列先撤旧再推新
                for old_sig in existing_actives:
                    old_key = str(old_sig["signal_key"])
                    if old_key != winner.signal_key:
                        old_block_reason = (incumbent_block_reasons or {}).get(old_key)
                        old_blocked_legs = (incumbent_blocked_legs_map or {}).get(old_key)
                        dismiss_reason = (
                            f"原路线触发开仓门禁({old_block_reason})，已切至健康路线（{winner.route.get('buy_exchange')}→"
                            f"{winner.route.get('sell_exchange')}，{winner.score:.0f}分）"
                            if old_block_reason
                            else (
                                f"已切换至更优同币路线（{winner.route.get('buy_exchange')}→"
                                f"{winner.route.get('sell_exchange')}，{winner.score:.0f}分）"
                            )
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
        if self.repo is not None:
            for sig in await self.repo.list_recent(active_only=True, limit=200, now_ms=now_ms):
                sym_u = str(sig["symbol"]).upper()
                st = str(sig["strategy_type"])
                active_by_group.setdefault((sym_u, st), []).append(sig)
                if st == "SPREAD_REVERSION":
                    active_keys_by_symbol.setdefault(sym_u, set()).add(str(sig["signal_key"]))

        # 第一步：同步刷新 60m 溢价/资费轻记忆，前置禁所与低成交额过滤后再写 24h 基线，并粗筛候选
        self.premium_funding_memory.observe_markets(
            markets, excluded_exchanges=effective_excluded, now=current
        )
        markets_by_sym: dict[str, list[MarketSnapshot]] = {}
        for m in markets:
            markets_by_sym.setdefault(m.symbol.upper(), []).append(m)

        pre_candidates: list[
            tuple[float, str, Opportunity, BaselineStats, VenueAnchorReport, list[dict[str, Any]], float, bool, float, ArbitrageRegimeReport]
        ] = []
        watch_items: list[SemiAutoSignalCandidate] = []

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
            if {opp.buy_exchange.lower(), opp.sell_exchange.lower()} & effective_excluded:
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

            # 区分脉冲初发 vs 持续结构性脱锚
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
            duration_s = self._track_breakout(route_k, breaks_baseline, now_s)
            if not breaks_baseline:
                continue

            anchor = build_venue_anchor(
                markets,
                symbol=opp.symbol,
                buy_exchange=opp.buy_exchange,
                buy_market_type=opp.buy_market_type,
                sell_exchange=opp.sell_exchange,
                sell_market_type=opp.sell_market_type,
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
            if stats_before.new_listing_no_baseline:
                flags.append(
                    EventIntelRedFlag(
                        code="NEW_LISTING_NO_BASELINE",
                        severity="warning",
                        title="新币/缺基线",
                        detail="24h 历史样本不足 30m，已启用更严流动性与深度门槛",
                    ).to_dict()
                )

            sym_markets = markets_by_sym.get(opp.symbol.upper(), [])
            regime = analyze_arb_regime(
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
            )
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
            coarse_score = (
                min(55.0, opp.open_spread_pct * 20.0)
                + (20.0 if is_fresh_impulse else 5.0)
                + (10.0 if (delta_p50 or 0.0) >= 0.5 else 0.0)
                + (15.0 if vol >= 2_000_000 else (8.0 if vol >= 1_000_000 else 3.0))
            )
            if hard_blocked or intel_ctx.downgrade_to_watch:
                watch_items.append(
                    self._build_spread_candidate(
                        opp,
                        tier="WATCH",
                        stats=stats_before,
                        anchor=anchor,
                        ladder=None,
                        red_flags=flags,
                        score=max(10.0, coarse_score - 40.0),
                        breakout_duration_s=duration_s,
                        is_fresh_impulse=is_fresh_impulse,
                        now_ms=now_ms,
                        regime=regime,
                    )
                )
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
            pre_candidates.append(
                (coarse_score, sig_key, opp, stats_before, anchor, flags, duration_s, is_fresh_impulse, vol, regime)
            )

        # 第二步：按同币筛选最多 max_depth_checks_per_symbol 路（强制保送现存 ACTIVE 路线防配额饥饿误杀），再跨币取 Top-K 做 depth20 预检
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
            incumbent_item = next((x for x in items if x[1] in active_keys), None)
            if incumbent_item is not None:
                selected.append(incumbent_item)
            for x in items:
                if len(selected) >= per_sym_cap:
                    break
                if incumbent_item is not None and x[1] == incumbent_item[1]:
                    continue
                selected.append(x)
            selected_keys = {x[1] for x in selected}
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
        for coarse_score, _sig_key, opp, stats_before, anchor, flags, duration_s, is_fresh_impulse, vol, regime in depth_candidates:
            ladder: NotionalLadderResult | None = None
            tier = "ACTIONABLE"
            final_score = coarse_score
            if self.orderbook_validator is not None and depth_checks < th.max_depth_checks_per_round:
                depth_checks += 1
                ladder_kwargs: dict[str, Any] = {
                    "notionals": DEFAULT_LADDER_NOTIONALS,
                    "leg_timeout_seconds": 2.0,
                }
                if regime.ladder_funding_override_pct is not None:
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
                spread_net = None
                conservative_net = None
                if ref_tier is not None and ref_tier.executable_open_pct is not None:
                    spread_net = (
                        ref_tier.spread_net_edge_pct
                        if ref_tier.spread_net_edge_pct is not None
                        else (ref_tier.executable_open_pct - ref_tier.cost_pct)
                    )
                    # 价差回归保守净边际：逆风资费必扣（含周期错配/整点重置/高频 <4h 单腿 4h 窗口保守净资费），顺风资费绝不虚增门槛
                    funding_drag = min(0.0, float(ref_tier.funding_edge_pct))
                    if regime.conservative_funding_drag_pct is not None:
                        funding_drag = min(funding_drag, float(regime.conservative_funding_drag_pct))
                    conservative_net = spread_net + funding_drag

                exec_below_or_at_p50 = (
                    not stats_before.new_listing_no_baseline
                    and regime.code != "PREMIUM_COLLAPSE_LAG"
                    and stats_before.p50 is not None
                    and ref_tier is not None
                    and ref_tier.executable_open_pct is not None
                    and ref_tier.executable_open_pct <= stats_before.p50
                )

                if (
                    not ladder.ok
                    or ref_tier is None
                    or not ref_tier.fully_filled
                    or conservative_net is None
                    or conservative_net < th.min_net_edge_pct
                    or ladder.max_positive_edge_usdt < req_cap
                    or exec_below_or_at_p50
                ):
                    tier = "WATCH"
                else:
                    final_score = _score_spread_post_depth(
                        conservative_net_edge_pct=conservative_net,
                        max_positive_edge_usdt=ladder.max_positive_edge_usdt,
                        volume_24h_usdt=vol,
                        is_fresh_impulse=is_fresh_impulse,
                        delta_from_p50_pct=stats_before.delta_from_p50_pct,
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
                # 超过本轮 Top-K 盘口检查配额的候选暂放 WATCH，不盲推，也绝不误撤活跃旧卡
                tier = "WATCH"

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
            )
            if tier == "ACTIONABLE":
                raw_actionable.append(cand)
            else:
                watch_items.append(cand)

        for coarse_score, _sig_key, opp, stats_before, anchor, flags, duration_s, is_fresh_impulse, _vol, regime in overflow_pre:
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
        self._watch_queue = dedup_watch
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
        if regime.buy_leg.reset_suspected and regime.buy_leg.effective_funding_rate_pct is not None:
            guarded_long = long_mkt.model_copy(
                update={
                    "funding_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                    "funding_next_rate_pct": regime.buy_leg.effective_funding_rate_pct,
                }
            )
        if regime.sell_leg.reset_suspected and regime.sell_leg.effective_funding_rate_pct is not None:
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
        fc_metrics: dict[str, Any] = {
            "open_spread_pct": round(cand.entry_basis_pct, 4),
            "close_spread_pct": round(cand.exit_basis_pct, 4),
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
            if m.exchange.lower() in effective_excluded:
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
            if {cand.long_exchange.lower(), cand.short_exchange.lower()} & effective_excluded:
                continue
            # 无条件检查静音/永久黑名单，避免缺失 MarketSnapshot 时绕过屏蔽
            cand_norm_sym = normalize_mute_symbol(cand.symbol)
            cand_buy_ex = cand.long_exchange.lower()
            cand_sell_ex = cand.short_exchange.lower()
            if any(
                m.is_active(current)
                and normalize_mute_symbol(m.symbol) == cand_norm_sym
                and (
                    (m.buy_exchange in {"*", cand_buy_ex} and m.sell_exchange in {"*", cand_sell_ex})
                    or (m.both_directions and m.buy_exchange in {"*", cand_sell_ex} and m.sell_exchange in {"*", cand_buy_ex})
                )
                for m in risk_settings.big_spread_alert_mutes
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
                now=current,
            )
            if fc_regime.code == "PRICED_IN_FUNDING_TRAP":
                continue
            # 若任一腿命中整点重置防抖或周期初 TWAP 爬升保守折算，用同源评估函数按防抖有效费率重算（保证跨周期与巡检严格对齐）
            if fc_regime.buy_leg.reset_suspected or fc_regime.sell_leg.reset_suspected:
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
                    if fc_regime.buy_leg.reset_suspected and fc_regime.buy_leg.effective_funding_rate_pct is not None:
                        new_long_next = fc_regime.buy_leg.effective_funding_rate_pct
                        updates["long_current_funding_pct"] = new_long_next
                        updates["long_next_funding_pct"] = new_long_next
                    if fc_regime.sell_leg.reset_suspected and fc_regime.sell_leg.effective_funding_rate_pct is not None:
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

            fc_metrics, score, _ = self._build_funding_carry_live_metrics(cand, settle_chk, fc_regime, current)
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

    async def reconcile_active_signals(
        self,
        opportunities: list[Opportunity],
        *,
        markets: list[MarketSnapshot] | None = None,
        risk_settings: RiskSettings | None = None,
        funding_settings: FundingArbitrageSettings | None = None,
        fee_settings: FeeSettings | None = None,
        now: datetime | None = None,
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
        for sig in active:
            if sig["status"] != "ACTIVE":
                continue
            sig_id = str(sig["signal_id"])
            if int(sig["expires_at_ms"]) <= now_ms:
                self._spread_drop_streaks.pop(sig_id, None)
                self._funding_drop_streaks.pop(sig_id, None)
                await self.repo.mark_pending_dismiss(
                    sig_id, status="EXPIRED", reason="已超过有效时间窗口", now_ms=now_ms
                )
                dismissed += 1
                continue

            route = sig["route"]
            buy_ex = str(route.get("buy_exchange", "")).lower()
            sell_ex = str(route.get("sell_exchange", "")).lower()
            if {buy_ex, sell_ex} & effective_excluded:
                self._spread_drop_streaks.pop(sig_id, None)
                self._funding_drop_streaks.pop(sig_id, None)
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
                sig_norm_sym = normalize_mute_symbol(str(sig["symbol"]))
                if any(
                    m.is_active(current)
                    and normalize_mute_symbol(m.symbol) == sig_norm_sym
                    and (
                        (m.buy_exchange in {"*", buy_ex} and m.sell_exchange in {"*", sell_ex})
                        or (m.both_directions and m.buy_exchange in {"*", sell_ex} and m.sell_exchange in {"*", buy_ex})
                    )
                    for m in risk_settings.big_spread_alert_mutes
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
                dismissed += 1
                continue

            if self.open_gate_index is not None and markets is not None:
                rec_buy_mt = str(route.get("buy_market_type") or "future")
                rec_sell_mt = str(route.get("sell_market_type") or "future")
                rec_buy_raw = route.get("buy_raw_symbol")
                rec_sell_raw = route.get("sell_raw_symbol")
                rec_buy_dex = route.get("buy_hl_dex")
                rec_sell_dex = route.get("sell_hl_dex")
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
                gate_live = self._evaluate_route_open_gate(
                    sym_markets=markets_by_sym.get(str(sig["symbol"]).upper(), []),
                    buy_exchange=buy_ex,
                    buy_market_type=rec_buy_mt,
                    buy_raw_symbol=rec_buy_raw,
                    buy_ask=None,
                    sell_exchange=sell_ex,
                    sell_market_type=rec_sell_mt,
                    sell_raw_symbol=rec_sell_raw,
                    sell_bid=None,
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

            if sig["strategy_type"] == "SPREAD_REVERSION":
                rk = baseline_route_key(
                    sig["pair_type"],
                    sig["symbol"],
                    buy_ex,
                    route.get("buy_market_type", "future"),
                    sell_ex,
                    route.get("sell_market_type", "future"),
                )
                latest = opp_by_route.get(rk)
                # 硬陷阱判定（PRICED_IN_FUNDING_TRAP）不走防抖，优先于软价差回落立刻撤旧
                if markets is not None and latest is not None:
                    base_st = self.baseline.stats(rk, current_spread_pct=latest.open_spread_pct, now_s=now_s)
                    live_regime = analyze_arb_regime(
                        symbol=latest.symbol,
                        buy_exchange=latest.buy_exchange,
                        buy_market_type=latest.buy_market_type,
                        sell_exchange=latest.sell_exchange,
                        sell_market_type=latest.sell_market_type,
                        markets=markets_by_sym.get(latest.symbol.upper(), []),
                        opp=latest,
                        baseline_p50_pct=base_st.p50,
                        delta_from_p50_pct=base_st.delta_from_p50_pct,
                        strategy_type="SPREAD_REVERSION",
                        memory=self.premium_funding_memory,
                        funding_rule_index=self.funding_rule_index,
                        excluded_exchanges=effective_excluded,
                        now=current,
                    )
                    if live_regime.code == "PRICED_IN_FUNDING_TRAP":
                        self._spread_drop_streaks.pop(sig_id, None)
                        await self.repo.mark_pending_dismiss(
                            sig_id,
                            status="INVALIDATED",
                            reason="转入高溢价资费错配僵局（正反皆不宜）",
                            now_ms=now_ms,
                        )
                        dismissed += 1
                        continue

                trigger_spread = _finite_float(sig["metrics"].get("open_spread_pct")) or 0.0
                invalidation_floor = max(
                    self.thresholds.min_spread_pct * self.thresholds.invalidation_spread_ratio,
                    trigger_spread * self.thresholds.invalidation_spread_ratio,
                )
                spread_dropped = (
                    latest is None
                    or latest.open_spread_pct < invalidation_floor
                    or latest.fee_adjusted_open_pct <= 0
                )
                if spread_dropped:
                    sig_ver = int(sig.get("source_version") or 0)
                    prev_ver, prev_cnt = self._spread_drop_streaks.get(sig_id, (-1, 0))
                    streak = (prev_cnt + 1) if prev_ver == sig_ver else 1
                    if streak < confirm_ticks:
                        self._spread_drop_streaks[sig_id] = (sig_ver, streak)
                        seen_active_ids.add(sig_id)
                        continue
                    self._spread_drop_streaks.pop(sig_id, None)
                    cur_val = f"{latest.open_spread_pct:.2f}%" if latest else "行情消失"
                    streak_note = f"，连续 {streak} 拍" if confirm_ticks > 1 else ""
                    await self.repo.mark_pending_dismiss(
                        sig_id,
                        status="INVALIDATED",
                        reason=f"价差已回落（当前 {cur_val} < 失效线 {invalidation_floor:.2f}%{streak_note}）",
                        now_ms=now_ms,
                    )
                    dismissed += 1
                    continue
                self._spread_drop_streaks.pop(sig_id, None)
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
                            live_cand, live_settle, live_fc_regime, current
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
                            and self._funding_metrics_need_refresh(
                                sig["metrics"],
                                float(sig.get("score") or 0.0),
                                int(sig.get("updated_at_ms") or 0),
                                live_metrics,
                                live_score,
                                unset_keys,
                                now_ms,
                            )
                        ):
                            await self.repo.refresh_active_metrics(
                                sig_id,
                                metrics_patch=live_metrics,
                                score=live_score,
                                unset_keys=unset_keys,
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
                if (
                    live_metrics is not None
                    and live_score is not None
                    and self._funding_metrics_need_refresh(
                        sig["metrics"],
                        float(sig.get("score") or 0.0),
                        int(sig.get("updated_at_ms") or 0),
                        live_metrics,
                        live_score,
                        unset_keys,
                        now_ms,
                    )
                ):
                    await self.repo.refresh_active_metrics(
                        sig_id,
                        metrics_patch=live_metrics,
                        score=live_score,
                        unset_keys=unset_keys,
                        now_ms=now_ms,
                    )
        if self._spread_drop_streaks:
            for stale_id in [sid for sid in self._spread_drop_streaks if sid not in seen_active_ids]:
                self._spread_drop_streaks.pop(stale_id, None)
        if self._funding_drop_streaks:
            for stale_id in [sid for sid in self._funding_drop_streaks if sid not in seen_active_ids]:
                self._funding_drop_streaks.pop(stale_id, None)
        if self._price_limit_block_streaks:
            for stale_id in [sid for sid in self._price_limit_block_streaks if sid not in seen_active_ids]:
                self._price_limit_block_streaks.pop(stale_id, None)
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
        spread_net: float | None = None
        conservative_net: float | None = None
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

        metrics: dict[str, Any] = {
            "open_spread_pct": round(opp.open_spread_pct, 4),
            "close_spread_pct": round(opp.close_spread_pct, 4),
            "fee_adjusted_open_pct": round(opp.fee_adjusted_open_pct, 4),
            "executable_open_pct": round(ref_tier.executable_open_pct, 4) if (ref_tier and ref_tier.executable_open_pct is not None) else None,
            "spread_net_edge_pct": round(spread_net, 4) if spread_net is not None else None,
            "funding_edge_pct": round(ref_tier.funding_edge_pct, 4) if ref_tier is not None else None,
            "conservative_net_edge_pct": round(conservative_net, 4) if conservative_net is not None else None,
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
        }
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
        if regime is not None:
            metrics["regime_code"] = regime.code
            metrics["regime_label"] = regime.label
            metrics["direction_advice"] = regime.direction_advice
            metrics["rule_change_active"] = regime.rule_change_active
            if regime.expected_4h_net_funding_pct is not None and isfinite(regime.expected_4h_net_funding_pct):
                metrics["expected_4h_net_funding_pct"] = round(regime.expected_4h_net_funding_pct, 4)
            if regime.buy_leg.reset_suspected:
                metrics["buy_funding_reset_suspected"] = True
            if regime.sell_leg.reset_suspected:
                metrics["sell_funding_reset_suspected"] = True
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

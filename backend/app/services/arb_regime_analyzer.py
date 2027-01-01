"""跨所永续/期现套利结构判别引擎（溢价指数 + 资费周期/上限 + 整点重置防抖 + 6 态 DAG）。

核心设计原则：
1. 高价差本身不是套利机会，价差 vs 溢价指数 vs 资费周期/上限的动态错位才是机会；
2. 高负/正溢价 + 1h vs 4h 结算周期错配 + 费率触顶且价差已充分折现时，正开挨资费血亏、反开挨价差回归砸盘，
   直接判定 PRICED_IN_FUNDING_TRAP（正反皆不宜），禁止主动推送且研判台亮红警；
3. 精准捕捉三类高价值择时窗口：
   - PREMIUM_COLLAPSE_LAG（溢价骤降但价差滞后 → 优先正开）
   - PREMIUM_SURGE_LAG（溢价/高频资费刚起势但价差未拉 → 按方向提示反开或顺息正开埋伏）
   - FUNDING_INTERVAL_CHANGE（资费周期/上限公告或实时周期跳变窗口，正交叠加绝不遮盖主风险态）
4. 系统无法高置信度归类时一律进入 MANUAL_REVIEW，并将全部核心决策因子完整输出交人工判断。
"""
from __future__ import annotations

from array import array
import asyncio
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import logging
from math import copysign, isfinite, isnan
import time
from typing import Any

from app.exchanges.base import next_aligned_funding_time
from app.models.announcement import AnnouncementKind, ExchangeAnnouncement
from app.models.market import MarketSnapshot, MarketType
from app.models.settings import venues_match_any
from app.models.opportunity import Opportunity
from app.services.delisting_context import _expand_base_keys, _extract_delisting_base

logger = logging.getLogger(__name__)

TRAP_FLAG_CODE = "PRICED_IN_FUNDING_TRAP"
CAP_MISMATCH_FLAG_CODE = "FUNDING_CAP_MISMATCH"
FUNDING_MISMATCH_FLAG_CODE = "FUNDING_HEADWIND_MISMATCH"
FUNDING_RESET_FLAG_CODE = "FUNDING_RESET_WINDOW"
FUNDING_RULE_CHANGE_FLAG_CODE = "FUNDING_RULE_CHANGE_NOTICE"
HIGH_P50_FLAG_CODE = "HIGH_STRUCTURAL_BASIS_P50"
BELOW_P50_FLAG_CODE = "BELOW_BASELINE_P50"
QUOTE_STALE_FLAG_CODE = "QUOTE_STALE"
BOTH_OUTLIER_FLAG_CODE = "BOTH_LEGS_OUTLIER"

# PURE_SPREAD_IMPULSE（纯价差脉冲）防脏单收紧红线（基于 10.7 天跨所 1m K 线与溢价历史回测校准）：
# - 单腿单次资费绝对值 <= 0.50% 且单腿小时费率 <= 0.10%/h（拦截双腿 -2% 抵消为 0 及 1h 高频单腿）
# - 净资费逆风 > -0.05%/h、对称净资费差绝对值 <= 0.10%/h、4h 预计净资费 > -0.25%，且无周期错配、无触顶/触底
# - 双腿当前及近 60m 溢价指数峰值均 <= 1.00%（实测 > 1.0% 后尾部回撤与胜率出现明显拐点）
# - SPREAD_REVERSION 常态基线 |p50| <= 0.50%（不改动 structural_high_p50 >= 1.0% 契约）
PURE_IMPULSE_MAX_ABS_FUNDING_RATE_PCT = 0.50
PURE_IMPULSE_MAX_ABS_LEG_HOURLY_FR_PCT = 0.10
PURE_IMPULSE_MIN_HOURLY_NET_FUNDING_PCT = -0.05
PURE_IMPULSE_MAX_ABS_HOURLY_NET_FUNDING_PCT = 0.10
PURE_IMPULSE_MIN_EXPECTED_4H_FUNDING_PCT = -0.25
PURE_IMPULSE_MAX_ABS_PREMIUM_PCT = 1.00
PURE_IMPULSE_MAX_ABS_P50_PCT = 0.45

_PF_BUCKET_SECONDS = 60
_PF_WINDOW_BUCKETS = 65  # 保留约 65 分钟 1m 桶
_PF_MAX_MARKETS = 8_000
_NAN = float("nan")

# 仅对原生上报瞬时盘口冲击价溢价的交易所启用短窗中位数降噪（主流 CEX 维持零额外滞后）
INSTANT_IMPACT_PREMIUM_EXCHANGES = frozenset({"hyperliquid"})
_PF_DENOISE_WINDOW_SECONDS = 120
_PF_DENOISE_RETAIN_SECONDS = 180
_PF_DENOISE_MAX_SAMPLES = 40
_PF_DENOISE_MIN_SAMPLES = 3
_PF_DENOISE_RECENT_FRESH_SECONDS = 45
_PF_DENOISE_RECENT_FRESH_MIN = 2
_PF_DENOISE_BREAKOUT_TICKS = 6
_PF_DENOISE_BREAKOUT_MIN_SPAN_S = 25
_PF_DENOISE_BREAKOUT_DELTA_PCT = 0.80


def _median_float(vals: list[float]) -> float:
    ordered = sorted(vals)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])

_FUNDING_RULE_INCLUDE_KEYWORDS = (
    "funding rate interval",
    "funding rate settlement frequency",
    "funding fee execution frequency",
    "funding interval",
    "funding rate limit",
    "funding rate cap",
    "capped funding rate",
    "funding fee interval",
    "funding rate frequency",
    "资金费率时间周期",
    "资金费率结算周期",
    "资金费率周期",
    "资金费率间隔",
    "资金费率执行频率",
    "资金费率结算频率",
    "资金费率限额",
    "资金费率上限",
    "资金费率上下限",
    "资金费率频率",
    "资金费率区间",
)
_FUNDING_RULE_EXCLUDE_KEYWORDS = (
    "dividend",
    "分红",
    "股息",
    "派息",
    "delist",
    "下架",
    "下线",
)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _is_finite_num(val: float | None) -> bool:
    return val is not None and isfinite(val)


def _normalize_pf_dex(exchange: str, dex: str | None) -> str:
    dex_norm = (dex or "").strip().lower()
    if exchange == "hyperliquid":
        return dex_norm or "main"
    return dex_norm


def _market_pf_key(
    exchange: str,
    market_type: str | MarketType,
    symbol: str,
    raw_symbol: str | None = None,
    dex: str | None = None,
) -> tuple[str, str, str, str, str]:
    ex_norm = exchange.strip().lower()
    mt = market_type.value if isinstance(market_type, MarketType) else str(market_type).lower()
    sym_norm = symbol.strip().upper()
    raw_norm = (raw_symbol or "").strip().upper()
    dex_norm = _normalize_pf_dex(ex_norm, dex)
    return (ex_norm, mt, sym_norm, raw_norm, dex_norm)


def _is_venue_excluded_cached(
    excluded_exchanges: frozenset[str],
    market: MarketSnapshot,
    cache: dict[tuple[frozenset[str], str, str | None], bool] | None,
) -> bool:
    if not excluded_exchanges:
        return False
    if cache is None:
        return venues_match_any(excluded_exchanges, market.exchange, market.dex, market.raw_symbol)
    from app.models.settings import effective_leg_hl_dex

    ex_low = (market.exchange or "").strip().lower()
    eff_dex = effective_leg_hl_dex(ex_low, market.dex, market.raw_symbol)
    vkey = (excluded_exchanges, ex_low, eff_dex)
    hit = cache.get(vkey)
    if hit is not None:
        return hit
    if len(cache) >= 128:
        cache.clear()
    matched = venues_match_any(excluded_exchanges, market.exchange, market.dex, market.raw_symbol)
    cache[vkey] = matched
    return matched


def build_spot_median_map(
    markets: list[MarketSnapshot],
    *,
    now: datetime,
    excluded_exchanges: frozenset[str] = frozenset(),
    max_age_seconds: float = 60.0,
    venue_match_cache: dict[tuple[frozenset[str], str, str | None], bool] | None = None,
) -> dict[str, float]:
    """仅用同标的同刻健康【现货】中位价构建兜底参考（严禁混入永续合约，防止集体贴水掩盖真实溢价）。"""
    ts = now.timestamp()
    excl_fs = excluded_exchanges if isinstance(excluded_exchanges, frozenset) else frozenset(excluded_exchanges)
    by_sym: dict[str, list[float]] = {}
    for m in markets:
        if m.market_type != MarketType.SPOT:
            continue
        if _is_venue_excluded_cached(excl_fs, m, venue_match_cache):
            continue
        if m.bid <= 0 or m.ask <= 0 or m.bid > m.ask:
            continue
        local_dt = _as_utc(m.timestamp)
        if local_dt is not None and (ts - local_dt.timestamp()) > max_age_seconds:
            continue
        mid = (m.bid + m.ask) / 2.0
        if isfinite(mid) and mid > 0:
            by_sym.setdefault(m.symbol.upper(), []).append(mid)
    medians: dict[str, float] = {}
    for sym, vals in by_sym.items():
        vals.sort()
        n = len(vals)
        medians[sym] = vals[n // 2] if n % 2 == 1 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0
    return medians


def resolve_leg_premium_pct(
    market: MarketSnapshot | None,
    *,
    opp_mark_index_diff_pct: float | None = None,
    spot_median_price: float | None = None,
) -> tuple[float | None, str]:
    """统一解析单腿溢价指数百分比：交易所原生 premium > mark/index > 同标的现货中位价兜底。"""
    if market is not None:
        if market.market_type == MarketType.SPOT:
            return 0.0, "spot"
        if _is_finite_num(market.premium_index_pct):
            return float(market.premium_index_pct), "exchange_premium"
        if (
            _is_finite_num(market.mark_price)
            and _is_finite_num(market.index_price)
            and float(market.index_price) > 0
        ):
            return (float(market.mark_price) - float(market.index_price)) / float(market.index_price) * 100.0, "mark_index"
    if _is_finite_num(opp_mark_index_diff_pct):
        return float(opp_mark_index_diff_pct), "mark_index"
    if market is not None and _is_finite_num(spot_median_price) and float(spot_median_price) > 0:
        mid = (market.bid + market.ask) / 2.0
        if isfinite(mid) and mid > 0:
            return (mid - float(spot_median_price)) / float(spot_median_price) * 100.0, "spot_median"
    return None, "unavailable"


@dataclass(frozen=True)
class ResolvedLegPremium:
    """统一单腿有效溢价解析结果（同时保留瞬时原值与降噪元信息）。"""

    effective_pct: float | None
    raw_pct: float | None
    source: str
    is_denoised: bool
    denoise_samples: int


def resolve_effective_leg_premium(
    market: MarketSnapshot | None,
    *,
    memory: RollingPremiumFundingMemory | None = None,
    now: datetime | None = None,
    opp_mark_index_diff_pct: float | None = None,
    spot_median_price: float | None = None,
    denoise_instant: bool = True,
) -> ResolvedLegPremium:
    """统一只读解析有效溢价：仅对 HL 等瞬时冲击溢价且 source=='exchange_premium' 按严格 MarketSnapshot 键查短窗中位去噪。"""
    raw_pct, src = resolve_leg_premium_pct(
        market,
        opp_mark_index_diff_pct=opp_mark_index_diff_pct,
        spot_median_price=spot_median_price,
    )
    if (
        denoise_instant
        and memory is not None
        and market is not None
        and src == "exchange_premium"
        and market.exchange.strip().lower() in INSTANT_IMPACT_PREMIUM_EXCHANGES
        and _is_finite_num(raw_pct)
    ):
        # 键匹配铁律（P1-5）：严格只从匹配到的 MarketSnapshot 自身字段构造 key
        pf_key = _market_pf_key(
            market.exchange,
            market.market_type,
            market.symbol,
            market.raw_symbol,
            market.dex,
        )
        now_s = int((_as_utc(now) or datetime.now(UTC)).timestamp())
        eff, is_denoised, cnt = memory.denoised_premium_pct(
            pf_key,
            now_s=now_s,
            current_premium_pct=raw_pct,
        )
        if is_denoised and _is_finite_num(eff):
            return ResolvedLegPremium(
                effective_pct=float(eff),
                raw_pct=float(raw_pct),
                source=src,
                is_denoised=True,
                denoise_samples=cnt,
            )
        return ResolvedLegPremium(
            effective_pct=float(raw_pct),
            raw_pct=float(raw_pct),
            source=src,
            is_denoised=False,
            denoise_samples=cnt,
        )
    return ResolvedLegPremium(
        effective_pct=raw_pct,
        raw_pct=raw_pct,
        source=src,
        is_denoised=False,
        denoise_samples=0,
    )


def compute_spot_spread_pct(
    markets: list[MarketSnapshot],
    *,
    symbol: str,
    buy_exchange: str,
    sell_exchange: str,
    now: datetime,
    max_age_seconds: float = 60.0,
) -> float | None:
    """计算同刻买卖双所现货对照价差（用于拆解合约价差中多少是纯现货差、多少是纯合约资费贴水）。"""
    sym_u = symbol.upper()
    b_ex = buy_exchange.lower()
    s_ex = sell_exchange.lower()
    ts = now.timestamp()
    b_spot: MarketSnapshot | None = None
    s_spot: MarketSnapshot | None = None
    for m in markets:
        if m.market_type != MarketType.SPOT or m.symbol.upper() != sym_u:
            continue
        if m.bid <= 0 or m.ask <= 0:
            continue
        dt = _as_utc(m.timestamp)
        if dt is not None and (ts - dt.timestamp()) > max_age_seconds:
            continue
        ex = m.exchange.lower()
        if ex == b_ex and (b_spot is None or m.timestamp > b_spot.timestamp):
            b_spot = m
        elif ex == s_ex and (s_spot is None or m.timestamp > s_spot.timestamp):
            s_spot = m
    if b_spot is None or s_spot is None:
        return None
    denom = b_spot.ask + s_spot.bid
    if denom <= 0:
        return None
    return 2.0 * (s_spot.bid - b_spot.ask) / denom * 100.0


class _MarketPFRing:
    """紧凑有界单市场 60m 溢价/资费/周期/上限/指数价环形缓冲（含周期与上限双拍防抖槽）。"""

    __slots__ = (
        "buckets",
        "premiums",
        "fundings",
        "intervals",
        "caps",
        "index_prices",
        "recent_prem_ts",
        "recent_prem_vals",
        "confirmed_iv",
        "confirmed_cap",
        "pending_iv",
        "pending_iv_first_ts",
        "pending_iv_last_ts",
        "pending_iv_hits",
        "pending_cap",
        "pending_cap_first_ts",
        "pending_cap_last_ts",
        "pending_cap_hits",
        "last_iv_jump",
        "last_cap_jump",
        "last_seen_s",
    )

    def __init__(self) -> None:
        self.buckets = array("I")
        self.premiums = array("f")
        self.fundings = array("f")
        self.intervals = array("b")
        self.caps = array("f")
        self.index_prices = array("f")
        # 惰性短窗高频缓冲：非 HL 市场保持 None（零额外内存）
        self.recent_prem_ts: array | None = None
        self.recent_prem_vals: array | None = None
        self.confirmed_iv: int = 0
        self.confirmed_cap: float = _NAN
        self.pending_iv: int = 0
        self.pending_iv_first_ts: int = 0
        self.pending_iv_last_ts: int = 0
        self.pending_iv_hits: int = 0
        self.pending_cap: float = _NAN
        self.pending_cap_first_ts: int = 0
        self.pending_cap_last_ts: int = 0
        self.pending_cap_hits: int = 0
        self.last_iv_jump: tuple[int, int, int] | None = None
        self.last_cap_jump: tuple[float, float, int] | None = None
        self.last_seen_s: int = 0

    def observe(
        self,
        bucket: int,
        prem: float | None,
        fr: float | None,
        iv: int | None,
        index_price: float | None = None,
        cap_pct: float | None = None,
        now_s: int | None = None,
        enable_recent_denoise: bool = False,
        allow_no_cap_interval: bool = False,
    ) -> None:
        p_val = float(prem) if _is_finite_num(prem) else _NAN
        f_val = float(fr) if _is_finite_num(fr) else _NAN
        i_val = max(0, min(127, int(iv))) if (iv is not None and iv > 0) else 0
        has_real_cap = _is_finite_num(cap_pct) and float(cap_pct) > 0.0
        c_val = float(cap_pct) if has_real_cap else _NAN
        idx_val = float(index_price) if (_is_finite_num(index_price) and float(index_price) > 0) else _NAN

        # M-01 / Y-2 双拍消抖：仅在具备实源 cap_pct（非 None/assumed）时推进周期与上限跳变确认；
        # 必须满足连续 >= 2 个独立采集周期且跨度 >= 15s 稳定在新值才固化跳变，严防瞬时缺元数据假报警。
        ts_s = int(now_s) if now_s is not None else int(bucket * _PF_BUCKET_SECONDS)

        # 短窗高频溢价缓冲与 1m 桶安全净化（仅 HL 原生瞬时冲击溢价激活）
        bucket_p_val = p_val
        if enable_recent_denoise and not isnan(p_val) and ts_s >= 0:
            if self.recent_prem_ts is None or self.recent_prem_vals is None:
                self.recent_prem_ts = array("I")
                self.recent_prem_vals = array("f")
            out_of_order = False
            if self.recent_prem_ts:
                last_ts = self.recent_prem_ts[-1]
                if ts_s == last_ts:
                    self.recent_prem_vals[-1] = p_val
                elif ts_s < last_ts:
                    out_of_order = True
                else:
                    self.recent_prem_ts.append(ts_s)
                    self.recent_prem_vals.append(p_val)
            else:
                self.recent_prem_ts.append(ts_s)
                self.recent_prem_vals.append(p_val)

            if not out_of_order:
                cutoff_ts = max(0, ts_s - _PF_DENOISE_RETAIN_SECONDS)
                drop_r = 0
                nr = len(self.recent_prem_ts)
                while drop_r < nr and (
                    self.recent_prem_ts[drop_r] < cutoff_ts
                    or (nr - drop_r) > _PF_DENOISE_MAX_SAMPLES
                ):
                    drop_r += 1
                if drop_r > 0:
                    del self.recent_prem_ts[:drop_r]
                    del self.recent_prem_vals[:drop_r]

            # 1m 桶安全净化：仅当本分钟内已有 >= 2 拍高频样本时，以本分钟中位数写入 1m 桶
            same_bucket_vals: list[float] = []
            for k in range(len(self.recent_prem_ts) - 1, -1, -1):
                sample_b = self.recent_prem_ts[k] // _PF_BUCKET_SECONDS
                if sample_b < bucket:
                    break
                if sample_b == bucket:
                    sv = self.recent_prem_vals[k]
                    if not isnan(sv):
                        same_bucket_vals.append(float(sv))
            if len(same_bucket_vals) >= 2:
                bucket_p_val = _median_float(same_bucket_vals)
            elif out_of_order:
                bucket_p_val = _NAN
        # Huice v2.3: 解耦无 cap 上报的 DEX (Lighter/HL) 周期追踪，CEX 仍保持实源 cap_pct 防抖门禁
        if i_val > 0 and (has_real_cap or allow_no_cap_interval):
            if self.confirmed_iv <= 0:
                self.confirmed_iv = i_val
                self.pending_iv = 0
                self.pending_iv_hits = 0
            elif i_val == self.confirmed_iv:
                self.pending_iv = 0
                self.pending_iv_hits = 0
                self.pending_iv_first_ts = 0
                self.pending_iv_last_ts = 0
            else:
                if self.pending_iv != i_val:
                    self.pending_iv = i_val
                    self.pending_iv_first_ts = ts_s
                    self.pending_iv_last_ts = ts_s
                    self.pending_iv_hits = 1
                elif ts_s > self.pending_iv_last_ts:
                    self.pending_iv_hits += 1
                    self.pending_iv_last_ts = ts_s
                    if self.pending_iv_hits >= 2 and (ts_s - self.pending_iv_first_ts) >= 15:
                        old_iv = self.confirmed_iv
                        self.confirmed_iv = i_val
                        self.last_iv_jump = (old_iv, i_val, ts_s)
                        self.pending_iv = 0
                        self.pending_iv_hits = 0
                        self.pending_iv_first_ts = 0
                        self.pending_iv_last_ts = 0

        if has_real_cap and i_val > 0:
            if isnan(self.confirmed_cap) or self.confirmed_cap <= 0.0:
                self.confirmed_cap = c_val
                self.pending_cap = _NAN
                self.pending_cap_hits = 0
            elif abs(c_val - self.confirmed_cap) <= 1e-6:
                self.pending_cap = _NAN
                self.pending_cap_hits = 0
                self.pending_cap_first_ts = 0
                self.pending_cap_last_ts = 0
            else:
                if isnan(self.pending_cap) or abs(self.pending_cap - c_val) > 1e-6:
                    self.pending_cap = c_val
                    self.pending_cap_first_ts = ts_s
                    self.pending_cap_last_ts = ts_s
                    self.pending_cap_hits = 1
                elif ts_s > self.pending_cap_last_ts:
                    self.pending_cap_hits += 1
                    self.pending_cap_last_ts = ts_s
                    if self.pending_cap_hits >= 2 and (ts_s - self.pending_cap_first_ts) >= 15:
                        old_cap = float(self.confirmed_cap)
                        self.confirmed_cap = c_val
                        if old_cap > 0.0 and (abs(c_val) / abs(old_cap)) >= 1.5:
                            self.last_cap_jump = (old_cap, float(c_val), ts_s)
                        self.pending_cap = _NAN
                        self.pending_cap_hits = 0
                        self.pending_cap_first_ts = 0
                        self.pending_cap_last_ts = 0

        if self.buckets and self.buckets[-1] == bucket:
            if not isnan(bucket_p_val):
                self.premiums[-1] = bucket_p_val
            if not isnan(f_val):
                self.fundings[-1] = f_val
            if i_val > 0:
                self.intervals[-1] = i_val
            if not isnan(c_val):
                self.caps[-1] = c_val
            if not isnan(idx_val):
                self.index_prices[-1] = idx_val
            return
        if self.buckets and bucket < self.buckets[-1]:
            return
        self.buckets.append(bucket)
        self.premiums.append(bucket_p_val)
        self.fundings.append(f_val)
        self.intervals.append(i_val)
        self.caps.append(c_val)
        self.index_prices.append(idx_val)
        cutoff = max(0, bucket - _PF_WINDOW_BUCKETS)
        drop = 0
        n = len(self.buckets)
        while drop < n and (self.buckets[drop] < cutoff or (n - drop) > _PF_WINDOW_BUCKETS):
            drop += 1
        if drop > 0:
            del self.buckets[:drop]
            del self.premiums[:drop]
            del self.fundings[:drop]
            del self.intervals[:drop]
            del self.caps[:drop]
            del self.index_prices[:drop]


class RollingPremiumFundingMemory:
    """跨所永续 60m 溢价/资费/周期轻记忆（上限 8,000 市场，内存约 4~8 MiB）。"""

    def __init__(self, *, max_markets: int = _PF_MAX_MARKETS) -> None:
        self.max_markets = max(128, int(max_markets))
        self._rings: OrderedDict[tuple[str, str, str, str, str], _MarketPFRing] = OrderedDict()
        self._venue_match_cache: dict[tuple[frozenset[str], str, str | None], bool] = {}
        self._lru_order_dirty: bool = False

    def _lookup_ring(self, key: tuple[str, str, str, str, str]) -> _MarketPFRing | None:
        ring = self._rings.get(key)
        if ring is not None:
            return ring
        ex, mt, sym, raw_norm, dex_norm = key
        if not raw_norm:
            matched: _MarketPFRing | None = None
            for k, r in self._rings.items():
                if k[0] == ex and k[1] == mt and k[2] == sym and k[4] == dex_norm:
                    if matched is not None:
                        return None
                    matched = r
            return matched
        return None

    def _observe_one_market(
        self,
        m: MarketSnapshot,
        *,
        bucket: int,
        now_s: int,
        excl_fs: frozenset[str],
        spot_medians: dict[str, float],
        use_dedup: bool,
    ) -> bool:
        if m.market_type != MarketType.FUTURE:
            return False
        v_cache = self._venue_match_cache if use_dedup else None
        if _is_venue_excluded_cached(excl_fs, m, v_cache):
            return False
        prem, src = resolve_leg_premium_pct(m, spot_median_price=spot_medians.get(m.symbol.upper()))
        if prem is None and m.funding_rate_pct is None and m.funding_interval_hours is None:
            return False
        ex_low = m.exchange.strip().lower()
        key = _market_pf_key(ex_low, m.market_type, m.symbol, m.raw_symbol, m.dex)
        ring = self._rings.get(key)
        if ring is None:
            if len(self._rings) >= self.max_markets and self._lru_order_dirty:
                self._rings = OrderedDict(
                    sorted(self._rings.items(), key=lambda kv: kv[1].last_seen_s)
                )
                self._lru_order_dirty = False
            while len(self._rings) >= self.max_markets:
                self._rings.popitem(last=False)
            ring = _MarketPFRing()
            ring.last_seen_s = now_s
            self._rings[key] = ring
        else:
            ring.last_seen_s = now_s
            if not use_dedup or len(self._rings) >= int(0.9 * self.max_markets):
                self._rings.move_to_end(key)
            else:
                self._lru_order_dirty = True
        enable_denoise = (
            ex_low in INSTANT_IMPACT_PREMIUM_EXCHANGES
            and src == "exchange_premium"
        )
        allow_no_cap_iv = ex_low in {"lighter", "rh-lighter", "hyperliquid"}
        ring.observe(
            bucket,
            prem,
            m.funding_rate_pct,
            m.funding_interval_hours,
            index_price=m.index_price,
            cap_pct=m.funding_cap_pct,
            now_s=now_s,
            enable_recent_denoise=enable_denoise,
            allow_no_cap_interval=allow_no_cap_iv,
        )
        return True

    def observe_markets(
        self,
        markets: list[MarketSnapshot],
        *,
        excluded_exchanges: frozenset[str] = frozenset(),
        now: datetime | None = None,
    ) -> int:
        from app.runtime.perf_flags import perf_regime_dedup_enabled

        current = _as_utc(now) or datetime.now(UTC)
        now_s = int(current.timestamp())
        bucket = now_s // _PF_BUCKET_SECONDS
        excl_fs = excluded_exchanges if isinstance(excluded_exchanges, frozenset) else frozenset(excluded_exchanges)
        use_dedup = perf_regime_dedup_enabled()
        spot_medians = build_spot_median_map(
            markets,
            now=current,
            excluded_exchanges=excl_fs,
            venue_match_cache=self._venue_match_cache if use_dedup else None,
        )
        observed = 0
        for m in markets:
            if self._observe_one_market(
                m,
                bucket=bucket,
                now_s=now_s,
                excl_fs=excl_fs,
                spot_medians=spot_medians,
                use_dedup=use_dedup,
            ):
                observed += 1
        return observed

    async def observe_markets_cooperative(
        self,
        markets: list[MarketSnapshot],
        *,
        excluded_exchanges: frozenset[str] = frozenset(),
        now: datetime | None = None,
        budget: Any = None,
    ) -> int:
        from app.runtime.cooperative import YieldBudget
        from app.runtime.perf_flags import perf_regime_dedup_enabled, perf_yield_ms

        eff_budget = budget if budget is not None else YieldBudget(budget_ms=perf_yield_ms())
        current = _as_utc(now) or datetime.now(UTC)
        now_s = int(current.timestamp())
        bucket = now_s // _PF_BUCKET_SECONDS
        excl_fs = excluded_exchanges if isinstance(excluded_exchanges, frozenset) else frozenset(excluded_exchanges)
        use_dedup = perf_regime_dedup_enabled()
        spot_medians = build_spot_median_map(
            markets,
            now=current,
            excluded_exchanges=excl_fs,
            venue_match_cache=self._venue_match_cache if use_dedup else None,
        )
        await eff_budget.maybe_yield()
        observed = 0
        for idx, m in enumerate(markets):
            if idx > 0 and idx % 64 == 0:
                await eff_budget.maybe_yield()
            if self._observe_one_market(
                m,
                bucket=bucket,
                now_s=now_s,
                excl_fs=excl_fs,
                spot_medians=spot_medians,
                use_dedup=use_dedup,
            ):
                observed += 1
        return observed

    def denoised_premium_pct(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
        current_premium_pct: float | None = None,
        window_seconds: int = _PF_DENOISE_WINDOW_SECONDS,
    ) -> tuple[float | None, bool, int]:
        """纯高频 120s 短窗中位数去噪（严禁回退扫描 1m 桶，含 6 拍真暴走逃生与断流新鲜度门禁）。"""
        fallback_val = float(current_premium_pct) if _is_finite_num(current_premium_pct) else None
        ring = self._lookup_ring(key)
        win_s = max(1, int(window_seconds))
        min_ts = now_s - win_s
        samples: list[tuple[int, float]] = []
        if ring is not None and ring.recent_prem_ts is not None and ring.recent_prem_vals is not None:
            ts_arr = ring.recent_prem_ts
            val_arr = ring.recent_prem_vals
            for idx in range(len(ts_arr)):
                ts = int(ts_arr[idx])
                if ts < min_ts or ts > now_s:
                    continue
                v = val_arr[idx]
                if not isnan(v):
                    samples.append((ts, float(v)))

        if fallback_val is not None:
            if not samples or (now_s - samples[-1][0]) >= 1:
                samples.append((now_s, fallback_val))

        n = len(samples)
        fresh_cutoff = now_s - _PF_DENOISE_RECENT_FRESH_SECONDS
        fresh_cnt = sum(1 for ts, _ in samples if ts >= fresh_cutoff)
        if n < _PF_DENOISE_MIN_SAMPLES or fresh_cnt < _PF_DENOISE_RECENT_FRESH_MIN:
            return fallback_val, False, n

        med_long = _median_float([v for _, v in samples])

        # 真趋势突破逃生（P1-5）：末尾连续 6 拍且跨度 >= 25s 全部同向偏离长窗中位 >= 0.80%，切短窗快速跟随
        if n >= _PF_DENOISE_BREAKOUT_TICKS:
            tail = samples[-_PF_DENOISE_BREAKOUT_TICKS:]
            if (tail[-1][0] - tail[0][0]) >= _PF_DENOISE_BREAKOUT_MIN_SPAN_S:
                all_up = all((v - med_long) >= _PF_DENOISE_BREAKOUT_DELTA_PCT for _, v in tail)
                all_down = all((v - med_long) <= -_PF_DENOISE_BREAKOUT_DELTA_PCT for _, v in tail)
                if all_up or all_down:
                    return _median_float([v for _, v in tail]), True, n

        return med_long, True, n

    def recent_effective_funding(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
        min_age_s: int = 180,
        max_age_s: int = 1800,
    ) -> float | None:
        """取 3~30 分钟前最近一次显著有效费率（供整点刚结算重置防抖回代）。"""
        ring = self._lookup_ring(key)
        if ring is None or not ring.buckets:
            return None
        cur_b = now_s // _PF_BUCKET_SECONDS
        min_b = cur_b - max(1, max_age_s // _PF_BUCKET_SECONDS)
        max_b = cur_b - max(1, min_age_s // _PF_BUCKET_SECONDS)
        for idx in range(len(ring.buckets) - 1, -1, -1):
            b = ring.buckets[idx]
            if b > max_b:
                continue
            if b < min_b:
                break
            val = ring.fundings[idx]
            if not isnan(val) and abs(val) >= 0.15:
                return float(val)
        return None

    def premium_stats_60m(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
    ) -> tuple[float | None, float | None, int]:
        """返回 `(60m内绝对值最大溢价带符号, 12~60m前早期基准溢价带符号, 有效样本数)`。"""
        ring = self._lookup_ring(key)
        if ring is None or not ring.buckets:
            return None, None, 0
        cur_b = now_s // _PF_BUCKET_SECONDS
        min_b = cur_b - 60
        earlier_max_b = cur_b - 12
        peak: float | None = None
        earlier_vals: list[float] = []
        count = 0
        for idx in range(len(ring.buckets)):
            b = ring.buckets[idx]
            if b < min_b or b > cur_b:
                continue
            val = ring.premiums[idx]
            if isnan(val):
                continue
            fval = float(val)
            count += 1
            if peak is None or abs(fval) > abs(peak):
                peak = fval
            if b <= earlier_max_b:
                earlier_vals.append(fval)
        earlier: float | None = None
        if earlier_vals:
            earlier_vals.sort()
            earlier = earlier_vals[len(earlier_vals) // 2]
        return peak, earlier, count

    def confirmed_interval_jump(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
        max_age_seconds: int = 3600,
    ) -> tuple[int, int, int] | None:
        """返回经实源 cap + 双拍防抖确认的最近周期跳变 `(old_iv, new_iv, confirmed_ts_s)`。"""
        ring = self._lookup_ring(key)
        if ring is None or ring.last_iv_jump is None:
            return None
        old_iv, new_iv, ts_s = ring.last_iv_jump
        if old_iv <= 0 or new_iv <= 0 or old_iv == new_iv:
            return None
        age_s = now_s - ts_s
        if age_s < -5 or age_s > max(60, int(max_age_seconds)):
            return None
        return old_iv, new_iv, ts_s

    def confirmed_cap_expansion(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
        max_age_seconds: int = 3600,
    ) -> tuple[float, float, int] | None:
        """返回经双拍防抖确认的费率上限大幅放宽（>=1.5x）事件 `(old_cap, new_cap, confirmed_ts_s)`。"""
        ring = self._lookup_ring(key)
        if ring is None or ring.last_cap_jump is None:
            return None
        old_cap, new_cap, ts_s = ring.last_cap_jump
        if old_cap <= 0 or new_cap <= 0 or (abs(new_cap) / abs(old_cap)) < 1.5:
            return None
        age_s = now_s - ts_s
        if age_s < -5 or age_s > max(60, int(max_age_seconds)):
            return None
        return old_cap, new_cap, ts_s

    def dominant_polarity_60m(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
    ) -> int:
        """基于近 60m 桶内有效费率/溢价判断主导极性（-1=负费贴水，+1=正费升水，0=中性/不足）。"""
        ring = self._lookup_ring(key)
        if ring is None or not ring.buckets:
            return 0
        cur_b = now_s // _PF_BUCKET_SECONDS
        min_b = cur_b - 60
        fr_vals: list[float] = []
        prem_vals: list[float] = []
        for idx in range(len(ring.buckets)):
            b = ring.buckets[idx]
            if b < min_b or b > cur_b:
                continue
            f = ring.fundings[idx]
            p = ring.premiums[idx]
            if not isnan(f):
                fr_vals.append(float(f))
            if not isnan(p):
                prem_vals.append(float(p))
        if fr_vals:
            fr_vals.sort()
            med_f = fr_vals[len(fr_vals) // 2]
            if med_f <= -0.02:
                return -1
            if med_f >= 0.02:
                return 1
        if prem_vals:
            prem_vals.sort()
            med_p = prem_vals[len(prem_vals) // 2]
            if med_p <= -0.15:
                return -1
            if med_p >= 0.15:
                return 1
        return 0

    def interval_change_60m(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
    ) -> tuple[int, int] | None:
        """若 60m 内某合约结算周期发生跳变（如 4h→1h），优先返回双拍确认结果，无实时 cap 时兼容旧桶轨迹。"""
        confirmed = self.confirmed_interval_jump(key, now_s=now_s, max_age_seconds=3600)
        if confirmed is not None:
            return confirmed[0], confirmed[1]
        ring = self._lookup_ring(key)
        if ring is None or len(ring.buckets) < 2:
            return None
        # 若该市场存在实源 cap 记录但未通过双拍防抖确认，则屏蔽单拍假跳变
        if ring.confirmed_iv > 0:
            return None
        cur_b = now_s // _PF_BUCKET_SECONDS
        min_b = cur_b - 60
        first_iv: int | None = None
        last_iv: int | None = None
        for idx in range(len(ring.buckets)):
            b = ring.buckets[idx]
            if b < min_b or b > cur_b:
                continue
            iv = int(ring.intervals[idx])
            if iv <= 0:
                continue
            if first_iv is None:
                first_iv = iv
            last_iv = iv
        if first_iv is not None and last_iv is not None and first_iv != last_iv:
            return first_iv, last_iv
        return None

    def premium_delta_minutes(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
        current_premium_pct: float | None = None,
        lookback_minutes: int = 15,
    ) -> tuple[float | None, int | None]:
        """计算最近 lookback_minutes 分钟的溢价变化量 (当前 - 约 lookback 分钟前, 实际跨度分钟数)。"""
        ring = self._lookup_ring(key)
        if ring is None or not ring.buckets:
            return None, None
        cur_b = now_s // _PF_BUCKET_SECONDS
        cur_val = float(current_premium_pct) if _is_finite_num(current_premium_pct) else None
        if cur_val is None:
            for idx in range(len(ring.buckets) - 1, -1, -1):
                if cur_b - ring.buckets[idx] <= 2 and not isnan(ring.premiums[idx]):
                    cur_val = float(ring.premiums[idx])
                    break
        if cur_val is None:
            return None, None
        target_b = cur_b - max(2, int(lookback_minutes))
        max_b = cur_b - 2
        min_b = cur_b - max(int(lookback_minutes) + 5, 20)
        best_val: float | None = None
        best_b: int | None = None
        best_dist: int | None = None
        for idx in range(len(ring.buckets)):
            b = ring.buckets[idx]
            if b < min_b or b > max_b:
                continue
            val = ring.premiums[idx]
            if isnan(val):
                continue
            dist = abs(b - target_b)
            if best_dist is None or dist < best_dist:
                best_dist = dist
                best_val = float(val)
                best_b = int(b)
        if best_val is None or best_b is None:
            return None, None
        span_min = max(1, cur_b - best_b)
        return cur_val - best_val, span_min

    def series_60m(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
    ) -> list[tuple[int, float | None, float | None]]:
        """返回近 60 分钟 1m 桶轨迹：[(ts_ms, premium_pct, index_price), ...]。"""
        ring = self._lookup_ring(key)
        if ring is None or not ring.buckets:
            return []
        cur_b = now_s // _PF_BUCKET_SECONDS
        min_b = cur_b - 60
        out: list[tuple[int, float | None, float | None]] = []
        for idx in range(len(ring.buckets)):
            b = ring.buckets[idx]
            if b < min_b or b > cur_b:
                continue
            p_raw = ring.premiums[idx]
            i_raw = ring.index_prices[idx]
            p_val = float(p_raw) if not isnan(p_raw) else None
            i_val = float(i_raw) if (not isnan(i_raw) and i_raw > 0) else None
            if p_val is None and i_val is None:
                continue
            out.append((int(b) * _PF_BUCKET_SECONDS * 1000, p_val, i_val))
        return out

    def funding_rate_unstable(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
    ) -> bool:
        """检测近 60m 内资金费率是否剧烈震荡/翻号（std/|mean| > 1.0 或首尾显著异号），供 FUNDING_UNSTABLE 软瑕疵使用。"""
        ring = self._lookup_ring(key)
        if ring is None or not ring.buckets:
            return False
        cur_b = now_s // _PF_BUCKET_SECONDS
        min_b = cur_b - 60
        vals: list[float] = []
        for idx in range(len(ring.buckets)):
            b = ring.buckets[idx]
            if b < min_b or b > cur_b:
                continue
            f_raw = ring.fundings[idx]
            if not isnan(f_raw) and isfinite(f_raw):
                vals.append(float(f_raw))
        if len(vals) < 3:
            return False
        # 若采样首尾显著异号直接判不稳定
        if abs(vals[0]) >= 0.01 and abs(vals[-1]) >= 0.01 and (vals[0] * vals[-1] < 0.0):
            return True
        mean_v = sum(vals) / len(vals)
        var_v = sum((x - mean_v) ** 2 for x in vals) / len(vals)
        std_v = var_v ** 0.5
        if std_v < 0.005:
            return False
        return (std_v / max(abs(mean_v), 0.005)) > 1.0

    def index_amplitude_60m(
        self,
        key: tuple[str, str, str, str, str],
        *,
        now_s: int,
        lookback_minutes: int = 60,
        current_index_price: float | None = None,
    ) -> tuple[float | None, int]:
        """计算近 lookback_minutes 分钟标的指数振幅 (max - min) / min * 100%，供双正共振拦截单边暴拉/瀑布币。"""
        ring = self._lookup_ring(key)
        cur_b = now_s // _PF_BUCKET_SECONDS
        min_b = cur_b - max(5, int(lookback_minutes))
        min_idx: float | None = None
        max_idx: float | None = None
        count = 0
        if ring is not None and ring.buckets:
            for idx in range(len(ring.buckets)):
                b = ring.buckets[idx]
                if b < min_b or b > cur_b:
                    continue
                val = ring.index_prices[idx]
                if isnan(val) or val <= 0:
                    continue
                fval = float(val)
                count += 1
                if min_idx is None or fval < min_idx:
                    min_idx = fval
                if max_idx is None or fval > max_idx:
                    max_idx = fval
        if _is_finite_num(current_index_price) and float(current_index_price) > 0:
            cval = float(current_index_price)
            count += 1
            if min_idx is None or cval < min_idx:
                min_idx = cval
            if max_idx is None or cval > max_idx:
                max_idx = cval
        if count < 2 or min_idx is None or max_idx is None or min_idx <= 0:
            return None, count
        return (max_idx - min_idx) / min_idx * 100.0, count

    def confluence_persistence_stats(
        self,
        buy_key: tuple[str, str, str, str, str],
        sell_key: tuple[str, str, str, str, str],
        *,
        now_s: int,
        buy_exchange: str,
        sell_exchange: str,
        buy_formula_type: str | None = None,
        sell_formula_type: str | None = None,
        buy_cap_pct: float | None = None,
        buy_floor_pct: float | None = None,
        sell_cap_pct: float | None = None,
        sell_floor_pct: float | None = None,
        buy_interval_hours: int | None = None,
        sell_interval_hours: int | None = None,
        lookback_minutes: int = 30,
        min_buckets: int = 15,
        min_premium_gap_pct: float = 0.40,
        min_steady_hourly_net_pct: float = 0.020,
        min_pass_ratio: float = 0.80,
    ) -> "ConfluencePersistenceReport":
        """无状态纯只读校验近 20~30m 桶级实时溢价差与隐含稳态净息持续达标占比及收敛斜率（零新增易失状态字典）。"""
        from app.services.triage_equilibrium import _formula_steady_rate_pct

        b_ring = self._lookup_ring(buy_key)
        s_ring = self._lookup_ring(sell_key)
        if b_ring is None or s_ring is None or not b_ring.buckets or not s_ring.buckets:
            return ConfluencePersistenceReport(
                ok=False,
                valid_buckets=0,
                passed_buckets=0,
                pass_ratio=0.0,
                early_gap_pct=None,
                late_gap_pct=None,
                rapidly_collapsing=False,
                reason="近 30m 双腿溢价记忆不足（0 桶）",
            )

        cur_b = now_s // _PF_BUCKET_SECONDS
        min_b = cur_b - max(10, int(lookback_minutes))
        b_map: dict[int, tuple[float, int]] = {}
        for idx in range(len(b_ring.buckets)):
            b = int(b_ring.buckets[idx])
            if b < min_b or b > cur_b:
                continue
            p = b_ring.premiums[idx]
            if isnan(p):
                continue
            b_map[b] = (float(p), int(b_ring.intervals[idx]))

        s_map: dict[int, tuple[float, int]] = {}
        for idx in range(len(s_ring.buckets)):
            b = int(s_ring.buckets[idx])
            if b < min_b or b > cur_b:
                continue
            p = s_ring.premiums[idx]
            if isnan(p):
                continue
            s_map[b] = (float(p), int(s_ring.intervals[idx]))

        common_buckets = sorted(set(b_map.keys()) & set(s_map.keys()))
        if not common_buckets:
            return ConfluencePersistenceReport(
                ok=False,
                valid_buckets=0,
                passed_buckets=0,
                pass_ratio=0.0,
                early_gap_pct=None,
                late_gap_pct=None,
                rapidly_collapsing=False,
                reason="近 30m 双腿无重叠溢价观测桶",
            )

        b_ex = buy_exchange.strip().lower()
        s_ex = sell_exchange.strip().lower()
        b_cap = float(buy_cap_pct) if (_is_finite_num(buy_cap_pct) and float(buy_cap_pct) > 0) else (4.0 if b_ex == "hyperliquid" else 2.0)
        b_floor = float(buy_floor_pct) if (_is_finite_num(buy_floor_pct) and float(buy_floor_pct) < 0) else -b_cap
        s_cap = float(sell_cap_pct) if (_is_finite_num(sell_cap_pct) and float(sell_cap_pct) > 0) else (4.0 if s_ex == "hyperliquid" else 2.0)
        s_floor = float(sell_floor_pct) if (_is_finite_num(sell_floor_pct) and float(sell_floor_pct) < 0) else -s_cap
        b_iv_fb = int(buy_interval_hours) if (buy_interval_hours and buy_interval_hours > 0) else 8
        s_iv_fb = int(sell_interval_hours) if (sell_interval_hours and sell_interval_hours > 0) else 8

        passed = 0
        gaps: list[float] = []
        for b in common_buckets:
            b_prem, b_iv_raw = b_map[b]
            s_prem, s_iv_raw = s_map[b]
            gap = s_prem - b_prem
            gaps.append(gap)
            b_iv = b_iv_raw if b_iv_raw > 0 else b_iv_fb
            s_iv = s_iv_raw if s_iv_raw > 0 else s_iv_fb
            b_steady = _formula_steady_rate_pct(
                b_ex,
                premium_pct=b_prem,
                interval_hours=b_iv,
                floor_pct=b_floor,
                cap_pct=b_cap,
                formula_type=buy_formula_type,
            )
            s_steady = _formula_steady_rate_pct(
                s_ex,
                premium_pct=s_prem,
                interval_hours=s_iv,
                floor_pct=s_floor,
                cap_pct=s_cap,
                formula_type=sell_formula_type,
            )
            steady_hr_net = (-b_steady / float(b_iv)) + (s_steady / float(s_iv))
            if gap >= min_premium_gap_pct and steady_hr_net >= min_steady_hourly_net_pct:
                passed += 1

        valid_cnt = len(common_buckets)
        ratio = passed / valid_cnt if valid_cnt > 0 else 0.0
        early_gap: float | None = None
        late_gap: float | None = None
        rapidly_collapsing = False
        if valid_cnt >= 6:
            seg = max(3, valid_cnt // 3)
            early_gap = sum(gaps[:seg]) / seg
            late_gap = sum(gaps[-seg:]) / seg
            if early_gap >= 0.80 and late_gap <= early_gap * 0.50 and (early_gap - late_gap) >= 0.50:
                rapidly_collapsing = True

        if valid_cnt < min_buckets:
            reason = f"近 {lookback_minutes}m 有效溢价桶不足（{valid_cnt}/{min_buckets}）"
            ok = False
        elif ratio < min_pass_ratio:
            reason = f"近 {lookback_minutes}m 持续达标占比偏低（{ratio * 100:.0f}% < {min_pass_ratio * 100:.0f}%）"
            ok = False
        elif rapidly_collapsing:
            reason = f"近 {lookback_minutes}m 双腿溢价差快速收敛（{early_gap:+.2f}% → {late_gap:+.2f}%）"
            ok = False
        else:
            reason = ""
            ok = True

        return ConfluencePersistenceReport(
            ok=ok,
            valid_buckets=valid_cnt,
            passed_buckets=passed,
            pass_ratio=ratio,
            early_gap_pct=early_gap,
            late_gap_pct=late_gap,
            rapidly_collapsing=rapidly_collapsing,
            reason=reason,
        )


@dataclass(frozen=True)
class ConfluencePersistenceReport:
    ok: bool
    valid_buckets: int
    passed_buckets: int
    pass_ratio: float
    early_gap_pct: float | None
    late_gap_pct: float | None
    rapidly_collapsing: bool
    reason: str = ""


@dataclass(frozen=True)
class FundingRuleChangeNotice:
    exchange: str
    base_symbol: str
    title: str
    published_at: datetime
    url: str = ""

    def to_dict(self, *, on_route_leg: bool = False) -> dict[str, Any]:
        return {
            "exchange": self.exchange,
            "symbol": self.base_symbol,
            "title": self.title[:140],
            "published_at": self.published_at.isoformat(),
            "url": self.url,
            "on_route_leg": on_route_leg,
        }


def build_funding_rule_change_map(
    announcements: list[ExchangeAnnouncement],
    *,
    now: datetime,
    max_age_hours: int = 72,
) -> dict[str, list[FundingRuleChangeNotice]]:
    """从公告列表构建 72h 资费周期/费率上限变更轻索引（严格排除分红/股息与下架公告）。"""
    now_utc = _as_utc(now) or datetime.now(UTC)
    cutoff = now_utc - timedelta(hours=max_age_hours)
    seen: dict[tuple[str, str, str], FundingRuleChangeNotice] = {}
    for ann in announcements:
        if ann.kind == AnnouncementKind.DELISTING:
            continue
        pub = _as_utc(ann.published_at) or now_utc
        if pub < cutoff:
            continue
        title_combined = f"{ann.title or ''} {ann.title_zh or ''}".lower()
        if any(kw in title_combined for kw in _FUNDING_RULE_EXCLUDE_KEYWORDS):
            continue
        if not any(kw in title_combined for kw in _FUNDING_RULE_INCLUDE_KEYWORDS):
            continue
        ex = (ann.exchange or "").strip().lower()
        if not ex:
            continue
        display_title = (ann.title_zh or ann.title or "").strip() or f"{ex} 资费周期/上限变更公告"
        title_key = display_title[:48].lower()
        for raw_sym in ann.symbols or ():
            base = _extract_delisting_base(raw_sym, skip_leveraged_tokens=True)
            if not base:
                continue
            for sym_k in _expand_base_keys(base):
                k = (sym_k, ex, title_key)
                prev = seen.get(k)
                cand = FundingRuleChangeNotice(
                    exchange=ex,
                    base_symbol=sym_k,
                    title=display_title,
                    published_at=pub,
                    url=ann.url_zh or ann.url or "",
                )
                if prev is None or (cand.published_at > prev.published_at) or (bool(ann.title_zh) and not any("\u4e00" <= c <= "\u9fff" for c in prev.title)):
                    seen[k] = cand
    by_sym: dict[str, list[FundingRuleChangeNotice]] = {}
    for notice in seen.values():
        by_sym.setdefault(notice.base_symbol, []).append(notice)
    for items in by_sym.values():
        items.sort(key=lambda n: n.published_at.timestamp(), reverse=True)
    return by_sym


class FundingRuleChangeIndex:
    """30s TTL 只读资费周期/限额变更公告轻缓存索引（禁止热路径直查 SQLite）。"""

    def __init__(self, *, refresh_ttl_seconds: float = 30.0) -> None:
        self._ttl_seconds = max(5.0, float(refresh_ttl_seconds))
        self._lock = asyncio.Lock()
        self._last_refresh_mono: float | None = None
        self._by_symbol: dict[str, list[FundingRuleChangeNotice]] = {}

    def load_announcements(self, announcements: list[ExchangeAnnouncement], *, now: datetime | None = None) -> int:
        current = _as_utc(now) or datetime.now(UTC)
        self._by_symbol = build_funding_rule_change_map(announcements, now=current)
        self._last_refresh_mono = time.monotonic()
        return len(self._by_symbol)

    async def refresh_if_stale(
        self,
        announcement_repo: Any | None,
        *,
        now: datetime | None = None,
        force: bool = False,
    ) -> bool:
        if announcement_repo is None:
            return False
        now_mono = time.monotonic()
        if not force and self._last_refresh_mono is not None and (now_mono - self._last_refresh_mono) < self._ttl_seconds:
            return False
        async with self._lock:
            now_mono = time.monotonic()
            if not force and self._last_refresh_mono is not None and (now_mono - self._last_refresh_mono) < self._ttl_seconds:
                return False
            current = _as_utc(now) or datetime.now(UTC)
            try:
                if hasattr(announcement_repo, "list_recent_funding_rule_changes"):
                    rows = await announcement_repo.list_recent_funding_rule_changes(
                        published_since=current - timedelta(hours=72),
                        limit=150,
                    )
                else:
                    rows = await announcement_repo.list(limit=120)
                self._by_symbol = build_funding_rule_change_map(rows, now=current)
                self._last_refresh_mono = time.monotonic()
                return True
            except Exception as exc:  # noqa: BLE001 - 公告降级绝不阻断主流程
                logger.warning("FundingRuleChangeIndex refresh failed: %s", type(exc).__name__)
                return False

    def match_symbol(
        self,
        symbol: str,
        *,
        buy_exchange: str = "",
        sell_exchange: str = "",
        buy_raw_symbol: str | None = None,
        sell_raw_symbol: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if not self._by_symbol:
            return []
        current = _as_utc(now) or datetime.now(UTC)
        cutoff = current - timedelta(hours=72)
        keys: set[str] = set()
        for raw in (symbol, buy_raw_symbol, sell_raw_symbol):
            if not raw:
                continue
            b = _extract_delisting_base(raw, skip_leveraged_tokens=False)
            if b:
                keys.update(_expand_base_keys(b))
        route_exs = {ex.strip().lower() for ex in (buy_exchange, sell_exchange) if ex and ex.strip()}
        seen: set[tuple[str, str]] = set()
        ranked: list[tuple[int, float, dict[str, Any]]] = []
        for k in keys:
            for n in self._by_symbol.get(k, ()):
                if n.published_at < cutoff:
                    continue
                dk = (n.exchange, n.title[:48].lower())
                if dk in seen:
                    continue
                seen.add(dk)
                on_leg = n.exchange in route_exs
                ranked.append((0 if on_leg else 1, -n.published_at.timestamp(), n.to_dict(on_route_leg=on_leg)))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in ranked[:5]]


@dataclass(frozen=True)
class LegFundingPremiumState:
    exchange: str
    market_type: str
    premium_pct: float | None
    premium_source: str
    premium_peak_60m_pct: float | None
    premium_earlier_pct: float | None
    raw_funding_rate_pct: float | None
    effective_funding_rate_pct: float | None
    interval_hours: int | None
    minutes_to_settlement: float | None
    next_settlement_time: datetime | None
    cap_pct: float | None
    floor_pct: float | None
    is_capped: bool
    cap_source: str  # exchange | heuristic | none
    reset_suspected: bool
    reset_fallback_rate_pct: float | None
    interval_changed_from: int | None = None
    premium_delta_15m_pct: float | None = None
    premium_delta_span_min: int | None = None
    index_price: float | None = None
    interval_transition: dict[str, Any] | None = None
    raw_premium_pct: float | None = None
    twap_ramping_suspected: bool = False
    projected_4h_cf_pct: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchange": self.exchange,
            "market_type": self.market_type,
            "premium_pct": round(self.premium_pct, 4) if _is_finite_num(self.premium_pct) else None,
            "raw_premium_pct": round(self.raw_premium_pct, 4) if _is_finite_num(self.raw_premium_pct) else None,
            "premium_source": self.premium_source,
            "premium_peak_60m_pct": round(self.premium_peak_60m_pct, 4) if _is_finite_num(self.premium_peak_60m_pct) else None,
            "premium_delta_15m_pct": round(self.premium_delta_15m_pct, 4) if _is_finite_num(self.premium_delta_15m_pct) else None,
            "premium_delta_span_min": self.premium_delta_span_min,
            "index_price": self.index_price if (_is_finite_num(self.index_price) and float(self.index_price) > 0) else None,
            "raw_funding_rate_pct": round(self.raw_funding_rate_pct, 4) if _is_finite_num(self.raw_funding_rate_pct) else None,
            "effective_funding_rate_pct": round(self.effective_funding_rate_pct, 4) if _is_finite_num(self.effective_funding_rate_pct) else None,
            "interval_hours": self.interval_hours,
            "minutes_to_settlement": round(self.minutes_to_settlement, 1) if _is_finite_num(self.minutes_to_settlement) else None,
            "cap_pct": round(self.cap_pct, 4) if _is_finite_num(self.cap_pct) else None,
            "floor_pct": round(self.floor_pct, 4) if _is_finite_num(self.floor_pct) else None,
            "is_capped": self.is_capped,
            "cap_source": self.cap_source,
            "reset_suspected": self.reset_suspected,
            "twap_ramping_suspected": self.twap_ramping_suspected,
            "projected_4h_cf_pct": round(self.projected_4h_cf_pct, 4) if _is_finite_num(self.projected_4h_cf_pct) else None,
            "interval_changed_from": self.interval_changed_from,
            "interval_transition": self.interval_transition,
        }


def _fold_next_settlement_time(
    next_time: datetime | None,
    interval_hours: int | None,
    now: datetime,
) -> datetime | None:
    """将 OKX next_period 等超出 1 个完整周期的下下期结算时刻折叠回当期 (0, interval] 窗口。"""
    t = _as_utc(next_time)
    if t is None or interval_hours is None or interval_hours <= 0:
        return t
    step_s = float(interval_hours) * 3600.0
    step = timedelta(hours=interval_hours)
    diff_s = (t - now).total_seconds()
    if diff_s > step_s + 60.0:
        while diff_s > step_s + 60.0:
            t = t - step
            diff_s = (t - now).total_seconds()
        if diff_s <= 0.0:
            t = t + step
    return t


def _make_spot_projection(exchange: str, side: str, *, notional_weight: float = 1.0) -> Any:
    """为现货腿（含 SF/FS 缺现货 MarketSnapshot 场景）静态构造全 0.0 LegFundingProjection。"""
    from app.services.triage_equilibrium import LegFundingProjection

    return LegFundingProjection(
        exchange=exchange.strip().lower(),
        market_type=MarketType.SPOT.value,
        side=side,
        interval_hours=None,
        next_settlement_at=None,
        minutes_to_settlement=None,
        progress_ratio=0.0,
        reported_rate_pct=0.0,
        projected_current_rate_pct=0.0,
        steady_rate_pct=0.0,
        premium_index_pct=0.0,
        premium_source="spot",
        cap_pct=0.0,
        floor_pct=0.0,
        cap_source="spot",
        formula_family="spot",
        current_locked=True,
        twap_ramping_warning=False,
        offhours_half_premium=False,
        near_cap_squeeze=False,
        interval_rebound_warning=False,
        notional_weight=notional_weight,
    )


def _simulate_unattenuated_4h_net_cf(
    buy_proj: Any,
    sell_proj: Any,
    buy_leg: MarketSnapshot | None,
    sell_leg: MarketSnapshot | None,
    *,
    now: datetime,
    buy_transition: Any = None,
    sell_transition: Any = None,
    horizon_hours: int = 4,
) -> float:
    """计算 [now, now + horizon_hours] 无单边 gamma 衰减的真实离散净现金流（专供硬 PRICED_IN_FUNDING_TRAP 防对称贴水冤杀）。"""
    from app.services.triage_equilibrium import (
        EVENT_MERGE_TOLERANCE_SECONDS,
        _cashflow_for_side,
        _extract_transition_switch_spec,
        _post_switch_steady_rate_pct,
    )

    now_u = _as_utc(now) or datetime.now(UTC)
    end_u = now_u + timedelta(hours=horizon_hours)
    b_spec = (
        _extract_transition_switch_spec(
            buy_transition, now_u=now_u, end_u=end_u, current_interval_hours=buy_proj.interval_hours or 8
        )
        if buy_proj.market_type != MarketType.SPOT.value
        else None
    )
    s_spec = (
        _extract_transition_switch_spec(
            sell_transition, now_u=now_u, end_u=end_u, current_interval_hours=sell_proj.interval_hours or 8
        )
        if sell_proj.market_type != MarketType.SPOT.value
        else None
    )

    def _unattenuated_pre_switch_rate(proj_item: Any, leg_snap: MarketSnapshot | None, idx_num: int) -> float:
        if idx_num == 0:
            return float(proj_item.projected_current_rate_pct)
        base_steady = float(proj_item.steady_rate_pct)
        if (
            idx_num == 1
            and proj_item.current_locked
            and leg_snap is not None
            and _is_finite_num(leg_snap.funding_next_rate_pct)
        ):
            next_rep = float(leg_snap.funding_next_rate_pct)
            if _cashflow_for_side(next_rep, proj_item.side) < _cashflow_for_side(base_steady, proj_item.side):
                base_steady = next_rep
        return base_steady

    raw_events: list[tuple[datetime, float]] = []
    for proj, leg, spec in (
        (buy_proj, buy_leg, b_spec),
        (sell_proj, sell_leg, s_spec),
    ):
        if proj.market_type == MarketType.SPOT.value or proj.next_settlement_at is None or not proj.interval_hours:
            continue
        old_iv = int(proj.interval_hours)
        if spec is None:
            t = proj.next_settlement_at
            idx = 0
            while t <= end_u + timedelta(seconds=1):
                rate = _unattenuated_pre_switch_rate(proj, leg, idx)
                cf = _cashflow_for_side(rate, proj.side) * proj.notional_weight
                raw_events.append((t, cf))
                t = t + timedelta(hours=old_iv)
                idx += 1
        else:
            switch_at, target_iv, _phase = spec
            t = proj.next_settlement_at
            idx = 0
            last_t: datetime | None = None
            while t <= switch_at + timedelta(seconds=1) and t <= end_u + timedelta(seconds=1):
                rate = _unattenuated_pre_switch_rate(proj, leg, idx)
                cf = _cashflow_for_side(rate, proj.side) * proj.notional_weight
                raw_events.append((t, cf))
                last_t = t
                t = t + timedelta(hours=old_iv)
                idx += 1
            t_post = next_aligned_funding_time(switch_at, target_iv)
            while last_t is not None and (t_post - last_t).total_seconds() <= EVENT_MERGE_TOLERANCE_SECONDS:
                t_post = t_post + timedelta(hours=target_iv)
            post_rate = _post_switch_steady_rate_pct(proj, leg, target_interval_hours=target_iv)
            while t_post <= end_u + timedelta(seconds=1):
                cf = _cashflow_for_side(post_rate, proj.side) * proj.notional_weight
                raw_events.append((t_post, cf))
                t_post = t_post + timedelta(hours=target_iv)

    if not raw_events:
        return 0.0

    raw_events.sort(key=lambda item: item[0])
    cum = 0.0
    min_cum: float | None = None
    i = 0
    while i < len(raw_events):
        anchor_t = raw_events[i][0]
        step_cf = 0.0
        j = i
        while j < len(raw_events) and (raw_events[j][0] - anchor_t).total_seconds() <= EVENT_MERGE_TOLERANCE_SECONDS:
            step_cf += raw_events[j][1]
            j += 1
        cum += step_cf
        if min_cum is None or cum < min_cum:
            min_cum = cum
        i = j
    return min(cum, min_cum) if min_cum is not None else cum


def _evaluate_leg_state(
    *,
    exchange: str,
    market_type: MarketType,
    side: str,
    symbol: str,
    market: MarketSnapshot | None,
    opp_fr: float | None,
    opp_next_fr: float | None,
    opp_iv: int | None,
    opp_next_time: datetime | None,
    opp_mark_diff: float | None,
    spot_median_price: float | None,
    memory: RollingPremiumFundingMemory | None,
    now: datetime,
    denoise_instant_premium: bool = False,
    trading_schedule: Any | None = None,
) -> tuple[LegFundingPremiumState, Any | None, MarketSnapshot | None]:
    ex_low = exchange.strip().lower()
    if market_type == MarketType.SPOT:
        spot_state = LegFundingPremiumState(
            exchange=ex_low,
            market_type="spot",
            premium_pct=0.0,
            premium_source="spot",
            premium_peak_60m_pct=None,
            premium_earlier_pct=None,
            raw_funding_rate_pct=0.0,
            effective_funding_rate_pct=0.0,
            interval_hours=None,
            minutes_to_settlement=None,
            next_settlement_time=None,
            cap_pct=None,
            floor_pct=None,
            is_capped=False,
            cap_source="none",
            reset_suspected=False,
            reset_fallback_rate_pct=None,
            twap_ramping_suspected=False,
        )
        return spot_state, _make_spot_projection(ex_low, side), market

    now_s = int(now.timestamp())
    resolved_prem = resolve_effective_leg_premium(
        market,
        memory=memory,
        now=now,
        opp_mark_index_diff_pct=opp_mark_diff,
        spot_median_price=spot_median_price,
        denoise_instant=denoise_instant_premium,
    )
    prem = resolved_prem.effective_pct
    prem_src = resolved_prem.source
    raw_prem_out = resolved_prem.raw_pct if resolved_prem.is_denoised else None
    raw_fr = (
        market.funding_rate_pct
        if (market is not None and _is_finite_num(market.funding_rate_pct))
        else (opp_fr if _is_finite_num(opp_fr) else opp_next_fr)
    )
    iv = (
        market.funding_interval_hours
        if (market is not None and market.funding_interval_hours and market.funding_interval_hours > 0)
        else (opp_iv if (opp_iv and opp_iv > 0) else 8)
    )
    is_okx_next_period = (
        ex_low == "okx"
        and market is not None
        and (market.funding_method or "").strip().lower() == "next_period"
        and _is_finite_num(market.funding_rate_pct)
    )
    next_t = _fold_next_settlement_time(
        market.funding_next_time
        if (market is not None and market.funding_next_time is not None)
        else opp_next_time,
        iv,
        now,
    )
    cap_pct = market.funding_cap_pct if (market is not None and _is_finite_num(market.funding_cap_pct)) else None
    floor_pct = market.funding_floor_pct if (market is not None and _is_finite_num(market.funding_floor_pct)) else None

    pf_key = _market_pf_key(ex_low, market_type, symbol, market.raw_symbol if market else None, market.dex if market else None)
    peak_60m: float | None = None
    earlier_prem: float | None = None
    delta_15m: float | None = None
    delta_span_min: int | None = None
    prev_fr: float | None = None
    iv_changed_from: int | None = None
    if memory is not None:
        peak_60m, earlier_prem, _cnt = memory.premium_stats_60m(pf_key, now_s=now_s)
        delta_15m, delta_span_min = memory.premium_delta_minutes(
            pf_key, now_s=now_s, current_premium_pct=prem, lookback_minutes=15
        )
        prev_fr = memory.recent_effective_funding(pf_key, now_s=now_s)
        iv_chg = memory.interval_change_60m(pf_key, now_s=now_s)
        if iv_chg is not None:
            iv_changed_from = iv_chg[0]
    leg_index_price = (
        float(market.index_price)
        if (market is not None and _is_finite_num(market.index_price) and float(market.index_price) > 0)
        else None
    )

    rem_s: float | None = None
    if next_t is not None:
        rem_s = (next_t - now).total_seconds()
    mins_to_settle = (rem_s / 60.0) if rem_s is not None else None

    # 整点刚结算重置防抖（覆盖全部周期 1h/2h/4h/8h，同时覆盖时钟延迟 -60s..0s；OKX next_period 当期已锁死则跳过）
    iv_s = float(iv) * 3600.0
    in_reset_window = False
    if not is_okx_next_period:
        if rem_s is not None:
            elapsed_s = iv_s - rem_s
            in_reset_window = (0.0 <= elapsed_s <= 300.0) or (-60.0 <= rem_s <= 0.0)
        else:
            # 无精确 next_time 时按整点对齐边界后 5 分钟判断
            in_reset_window = (now_s % int(iv_s)) <= 300

    eff_fr = float(raw_fr) if _is_finite_num(raw_fr) else None
    reset_suspected = False
    reset_fallback: float | None = None
    if (
        in_reset_window
        and eff_fr is not None
        and abs(eff_fr) < 0.08
        and prem is not None
        and abs(prem) >= 0.45
    ):
        reset_suspected = True
        if prev_fr is not None and (prev_fr * prem > 0):
            reset_fallback = prev_fr
            eff_fr = prev_fr
        elif abs(prem) >= 0.80:
            from app.services.triage_equilibrium import _formula_steady_rate_pct

            bound_floor = (
                float(floor_pct)
                if (_is_finite_num(floor_pct) and float(floor_pct) < 0)
                else (-abs(float(cap_pct)) if (_is_finite_num(cap_pct) and float(cap_pct) > 0) else -1.0)
            )
            bound_cap = (
                float(cap_pct)
                if (_is_finite_num(cap_pct) and float(cap_pct) > 0)
                else (abs(bound_floor) if bound_floor < 0 else 1.0)
            )
            reset_fallback = _formula_steady_rate_pct(
                ex_low,
                premium_pct=prem,
                interval_hours=iv,
                floor_pct=bound_floor,
                cap_pct=bound_cap,
                formula_type=market.funding_formula_type if market is not None else None,
            )
            eff_fr = reset_fallback

    # 单次同源终值推算（供全周期 TWAP 爬升对齐与 4h 双轨时间轴复算共享，零重复调用 project_leg_funding）：
    # - 命中整点重置窗时前置注入受保护快照 guarded_mkt，确保整点重置与另一腿爬升各自准确推演；
    # - 移除 progress_ratio <= 0.40 限制（根治 #T001），且将 TWAP 爬升拆分至 twap_ramping_suspected，不再误报 reset_suspected。
    guarded_mkt: MarketSnapshot | None = market
    proj: Any | None = None
    twap_ramping_suspected = False
    if market is not None:
        if reset_suspected and eff_fr is not None:
            guarded_mkt = market.model_copy(
                update={
                    "funding_rate_pct": eff_fr,
                    "funding_next_rate_pct": eff_fr,
                }
            )
        from app.services.triage_equilibrium import project_leg_funding

        proj = project_leg_funding(
            guarded_mkt,
            side=side,
            now=now,
            peer_index_median=(spot_median_price if prem is not None else None),
            override_premium_pct=prem,
            trading_schedule=trading_schedule,
        )
        if (
            not is_okx_next_period
            and not reset_suspected
            and prem is not None
            and abs(prem) >= 0.50
            and proj.twap_ramping_warning
        ):
            blended = proj.projected_current_rate_pct
            cur_cf = (-eff_fr if side == "long" else eff_fr) if eff_fr is not None else 0.0
            blend_cf = -blended if side == "long" else blended
            if eff_fr is None or blend_cf < cur_cf:
                eff_fr = blended
                twap_ramping_suspected = True
                reset_fallback = blended

    is_capped = False
    cap_source = "none"
    if eff_fr is not None:
        if cap_pct is not None and cap_pct > 0 and eff_fr >= cap_pct * 0.92:
            is_capped = True
            cap_source = "exchange"
        elif floor_pct is not None and floor_pct < 0 and eff_fr <= floor_pct * 0.92:
            is_capped = True
            cap_source = "exchange"
        elif cap_pct is None and floor_pct is None and abs(eff_fr) >= 0.95 and prem is not None and abs(prem) >= 2.0:
            is_capped = True
            cap_source = "heuristic"

    state = LegFundingPremiumState(
        exchange=ex_low,
        market_type="future",
        premium_pct=prem,
        premium_source=prem_src,
        premium_peak_60m_pct=peak_60m,
        premium_earlier_pct=earlier_prem,
        raw_funding_rate_pct=float(raw_fr) if _is_finite_num(raw_fr) else None,
        effective_funding_rate_pct=eff_fr,
        interval_hours=iv,
        minutes_to_settlement=mins_to_settle,
        next_settlement_time=next_t,
        cap_pct=cap_pct,
        floor_pct=floor_pct,
        is_capped=is_capped,
        cap_source=cap_source,
        reset_suspected=reset_suspected,
        reset_fallback_rate_pct=reset_fallback,
        interval_changed_from=iv_changed_from,
        premium_delta_15m_pct=delta_15m,
        premium_delta_span_min=delta_span_min,
        index_price=leg_index_price,
        raw_premium_pct=raw_prem_out,
        twap_ramping_suspected=twap_ramping_suspected,
    )
    return state, proj, guarded_mkt


def _count_settlements_in_window(
    next_time: datetime | None,
    interval_hours: int | None,
    now: datetime,
    horizon_hours: int,
) -> int:
    if interval_hours is None or interval_hours <= 0:
        return 0
    step = timedelta(hours=interval_hours)
    t = _fold_next_settlement_time(next_time, interval_hours, now)
    if t is None:
        t = next_aligned_funding_time(now, interval_hours)
    # 推进至严格大于 now 的首个结算点（防止过期 5~60s 的 next_time 多算一次已结现金流）
    while t <= now:
        t = t + step
    end = now + timedelta(hours=horizon_hours)
    cnt = 0
    while t <= end:
        cnt += 1
        t = t + step
    return cnt


def simulate_funding_windows(
    buy: LegFundingPremiumState,
    sell: LegFundingPremiumState,
    now: datetime,
) -> tuple[float | None, float | None, float | None, float | None]:
    """返回 `(hourly_net_pct, expected_1h_net, expected_4h_net, expected_8h_net)`。"""
    buy_hr: float | None = 0.0 if buy.market_type == "spot" else (
        (buy.effective_funding_rate_pct / float(buy.interval_hours))
        if (buy.effective_funding_rate_pct is not None and buy.interval_hours)
        else None
    )
    sell_hr: float | None = 0.0 if sell.market_type == "spot" else (
        (sell.effective_funding_rate_pct / float(sell.interval_hours))
        if (sell.effective_funding_rate_pct is not None and sell.interval_hours)
        else None
    )
    hourly_net = (sell_hr - buy_hr) if (buy_hr is not None and sell_hr is not None) else None

    def _window_net(h: int) -> float | None:
        if buy.market_type == "future" and buy.effective_funding_rate_pct is None:
            return None
        if sell.market_type == "future" and sell.effective_funding_rate_pct is None:
            return None
        b_cnt = 0 if buy.market_type == "spot" else _count_settlements_in_window(buy.next_settlement_time, buy.interval_hours, now, h)
        s_cnt = 0 if sell.market_type == "spot" else _count_settlements_in_window(sell.next_settlement_time, sell.interval_hours, now, h)
        b_cf = 0.0 if buy.market_type == "spot" else (-float(buy.effective_funding_rate_pct or 0.0) * b_cnt)
        s_cf = 0.0 if sell.market_type == "spot" else (float(sell.effective_funding_rate_pct or 0.0) * s_cnt)
        return b_cf + s_cf

    return hourly_net, _window_net(1), _window_net(4), _window_net(8)


def _classify_premium_trend(buy: LegFundingPremiumState, sell: LegFundingPremiumState) -> str:
    cur_vals = [abs(x) for x in (buy.premium_pct, sell.premium_pct) if _is_finite_num(x)]
    if not cur_vals:
        return "unknown"
    max_cur = max(cur_vals)

    peak_vals = [abs(x) for x in (buy.premium_peak_60m_pct, sell.premium_peak_60m_pct) if _is_finite_num(x)]
    earlier_vals = [abs(x) for x in (buy.premium_earlier_pct, sell.premium_earlier_pct) if _is_finite_num(x)]
    max_peak = max(peak_vals) if peak_vals else None
    max_earlier = max(earlier_vals) if earlier_vals else None

    if max_peak is not None and max_peak >= 2.0 and max_cur <= 1.2 and max_cur <= max_peak * 0.5:
        return "collapsing"
    if max_cur >= 1.5 and max_earlier is not None and (max_cur - max_earlier) >= 0.8:
        return "surging"
    if max_cur >= 2.0 and max_earlier is not None and max_earlier >= 1.2:
        return "sustained_extreme"
    if max_cur < 1.5:
        return "normal"
    return "unknown"


@dataclass(frozen=True)
class ArbitrageRegimeReport:
    code: str  # PRICED_IN_FUNDING_TRAP | PREMIUM_COLLAPSE_LAG | PREMIUM_SURGE_LAG | FUNDING_INTERVAL_CHANGE | PURE_SPREAD_IMPULSE | MANUAL_REVIEW
    label: str
    direction_advice: str  # AVOID_BOTH | OPEN_FORWARD | WATCH_REVERSE | WATCH_FORWARD_CARRY | WATCH_RULE_CHANGE | MANUAL_REVIEW
    confidence: str  # high | medium | low
    headline: str
    reasons: tuple[str, ...]
    rule_change_active: bool
    funding_rule_changes: tuple[dict[str, Any], ...]
    buy_leg: LegFundingPremiumState
    sell_leg: LegFundingPremiumState
    premium_gap_pct: float | None
    premium_trend: str
    spot_spread_pct: float | None
    futures_minus_spot_basis_pct: float | None
    interval_mismatch: str | None
    hourly_net_funding_pct: float | None
    expected_1h_net_funding_pct: float | None
    expected_4h_net_funding_pct: float | None
    expected_8h_net_funding_pct: float | None
    ladder_funding_override_pct: float | None
    ladder_funding_label: str
    conservative_funding_drag_pct: float | None
    below_baseline_p50: bool
    structural_high_p50: bool
    interval_transition_signal: str | None = None
    projected_4h_net_funding_pct: float | None = None
    cap_mismatch_risk: bool = False
    cap_mismatch_stress_4h_pct: float | None = None
    cap_asymmetry_excess_4h_pct: float = 0.0
    cap_mismatch_detail: str = ""
    symmetric_cap_neutralized: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "direction_advice": self.direction_advice,
            "confidence": self.confidence,
            "headline": self.headline,
            "reasons": list(self.reasons),
            "rule_change_active": self.rule_change_active,
            "funding_rule_changes": list(self.funding_rule_changes),
            "buy_leg": self.buy_leg.to_dict(),
            "sell_leg": self.sell_leg.to_dict(),
            "premium_gap_pct": round(self.premium_gap_pct, 4) if _is_finite_num(self.premium_gap_pct) else None,
            "premium_trend": self.premium_trend,
            "spot_spread_pct": round(self.spot_spread_pct, 4) if _is_finite_num(self.spot_spread_pct) else None,
            "futures_minus_spot_basis_pct": round(self.futures_minus_spot_basis_pct, 4) if _is_finite_num(self.futures_minus_spot_basis_pct) else None,
            "interval_mismatch": self.interval_mismatch,
            "hourly_net_funding_pct": round(self.hourly_net_funding_pct, 4) if _is_finite_num(self.hourly_net_funding_pct) else None,
            "expected_1h_net_funding_pct": round(self.expected_1h_net_funding_pct, 4) if _is_finite_num(self.expected_1h_net_funding_pct) else None,
            "expected_4h_net_funding_pct": round(self.expected_4h_net_funding_pct, 4) if _is_finite_num(self.expected_4h_net_funding_pct) else None,
            "expected_8h_net_funding_pct": round(self.expected_8h_net_funding_pct, 4) if _is_finite_num(self.expected_8h_net_funding_pct) else None,
            "projected_4h_net_funding_pct": round(self.projected_4h_net_funding_pct, 4) if _is_finite_num(self.projected_4h_net_funding_pct) else None,
            "ladder_funding_override_pct": round(self.ladder_funding_override_pct, 4) if _is_finite_num(self.ladder_funding_override_pct) else None,
            "ladder_funding_label": self.ladder_funding_label,
            "conservative_funding_drag_pct": round(self.conservative_funding_drag_pct, 4) if _is_finite_num(self.conservative_funding_drag_pct) else None,
            "below_baseline_p50": self.below_baseline_p50,
            "structural_high_p50": self.structural_high_p50,
            "interval_transition_signal": self.interval_transition_signal,
            "cap_mismatch_risk": self.cap_mismatch_risk,
            "cap_mismatch_stress_4h_pct": (
                round(self.cap_mismatch_stress_4h_pct, 4)
                if _is_finite_num(self.cap_mismatch_stress_4h_pct)
                else None
            ),
            "cap_asymmetry_excess_4h_pct": round(self.cap_asymmetry_excess_4h_pct, 4),
            "cap_mismatch_detail": self.cap_mismatch_detail,
            "symmetric_cap_neutralized": self.symmetric_cap_neutralized,
        }


def _infer_premium_from_reported_rate(
    leg_state: LegFundingPremiumState,
    leg_market: MarketSnapshot | None,
    reported_rate_pct: float | None,
) -> float | None:
    """P1-2 保守反推兜底：仅用于收息腿触顶且付息腿已实锤穿顶却缺失溢价指数的极端冷启场景。"""
    if not _is_finite_num(reported_rate_pct):
        return None
    rep = float(reported_rate_pct)
    formula_type = (leg_market.funding_formula_type or "").strip().lower() if leg_market is not None else ""
    if leg_state.exchange == "okx" and formula_type == "norate":
        return rep
    iv = int(leg_state.interval_hours) if (leg_state.interval_hours and leg_state.interval_hours > 0) else 8
    return rep * (8.0 / float(iv))


def _evaluate_cap_symmetry_and_stress(
    *,
    buy_state: LegFundingPremiumState,
    sell_state: LegFundingPremiumState,
    buy_proj_w: Any | None,
    sell_proj_w: Any | None,
    guarded_buy: MarketSnapshot | None,
    guarded_sell: MarketSnapshot | None,
    unattenuated_4h: float | None,
    spot_med: float | None,
    now: datetime,
    buy_transition: Any = None,
    sell_transition: Any = None,
    trading_schedule: Any | None = None,
) -> tuple[bool, float | None, float, str, bool, bool]:
    """同源共模基差加法压力模拟：识别对称封顶减罚与封顶不对称尾部放血风险。

    返回 `(cap_mismatch_risk, cap_mismatch_stress_4h_pct, cap_asymmetry_excess_4h_pct,
          cap_mismatch_detail, symmetric_cap_neutralized, cap_trap_severe)`。
    """
    default_ret = (False, None, 0.0, "", False, False)
    if (
        buy_state.market_type != "future"
        or sell_state.market_type != "future"
        or buy_proj_w is None
        or sell_proj_w is None
        or guarded_buy is None
        or guarded_sell is None
    ):
        return default_ret
    real_cap_sources = {"exchange", "protocol_default"}
    if buy_proj_w.cap_source not in real_cap_sources or sell_proj_w.cap_source not in real_cap_sources:
        return default_ret

    b_prem = float(buy_state.premium_pct) if _is_finite_num(buy_state.premium_pct) else None
    s_prem = float(sell_state.premium_pct) if _is_finite_num(sell_state.premium_pct) else None

    # P1-2：严格优先使用去噪溢价；仅当收息腿 is_capped=True 且付息腿 |reported| > recv_bound 却缺溢价时保守反推
    if b_prem is None or s_prem is None:
        b_rep = (
            float(buy_proj_w.reported_rate_pct)
            if _is_finite_num(buy_proj_w.reported_rate_pct)
            else (
                float(buy_state.effective_funding_rate_pct)
                if _is_finite_num(buy_state.effective_funding_rate_pct)
                else None
            )
        )
        s_rep = (
            float(sell_proj_w.reported_rate_pct)
            if _is_finite_num(sell_proj_w.reported_rate_pct)
            else (
                float(sell_state.effective_funding_rate_pct)
                if _is_finite_num(sell_state.effective_funding_rate_pct)
                else None
            )
        )
        b_floor_abs = (
            abs(float(buy_proj_w.floor_pct))
            if (_is_finite_num(buy_proj_w.floor_pct) and float(buy_proj_w.floor_pct) < 0.0)
            else None
        )
        s_cap_abs = (
            abs(float(sell_proj_w.cap_pct))
            if (_is_finite_num(sell_proj_w.cap_pct) and float(sell_proj_w.cap_pct) > 0.0)
            else None
        )
        # 负费极性：买腿收息触底，卖腿付息已实锤穿顶
        neg_breach = (
            buy_state.is_capped
            and b_floor_abs is not None
            and s_rep is not None
            and s_rep < 0.0
            and abs(s_rep) > b_floor_abs
            and (b_rep is None or b_rep < 0.0)
            and (b_prem is None or b_prem < 0.0)
        )
        # 正费极性：卖腿收息触顶，买腿付息已实锤穿顶
        pos_breach = (
            sell_state.is_capped
            and s_cap_abs is not None
            and b_rep is not None
            and b_rep > 0.0
            and abs(b_rep) > s_cap_abs
            and (s_rep is None or s_rep > 0.0)
            and (s_prem is None or s_prem > 0.0)
        )
        if neg_breach or pos_breach:
            if b_prem is None:
                b_prem = _infer_premium_from_reported_rate(buy_state, guarded_buy, b_rep)
            if s_prem is None:
                s_prem = _infer_premium_from_reported_rate(sell_state, guarded_sell, s_rep)

    if b_prem is None or s_prem is None:
        return default_ret
    dom_prem = b_prem if abs(b_prem) >= abs(s_prem) else s_prem
    if abs(dom_prem) < 2.0:
        return default_ret

    buy_iv = int(buy_proj_w.interval_hours or buy_state.interval_hours or 0)
    sell_iv = int(sell_proj_w.interval_hours or sell_state.interval_hours or 0)
    if buy_iv <= 0 or sell_iv <= 0:
        return default_ret

    if dom_prem < 0.0:
        b_bound = abs(float(buy_proj_w.floor_pct)) if (_is_finite_num(buy_proj_w.floor_pct) and float(buy_proj_w.floor_pct) < 0.0) else None
        s_bound = abs(float(sell_proj_w.floor_pct)) if (_is_finite_num(sell_proj_w.floor_pct) and float(sell_proj_w.floor_pct) < 0.0) else None
        recv_state, pay_state = buy_state, sell_state
        recv_bound, pay_bound = b_bound, s_bound
        pay_side = "short"
    else:
        b_bound = abs(float(buy_proj_w.cap_pct)) if (_is_finite_num(buy_proj_w.cap_pct) and float(buy_proj_w.cap_pct) > 0.0) else None
        s_bound = abs(float(sell_proj_w.cap_pct)) if (_is_finite_num(sell_proj_w.cap_pct) and float(sell_proj_w.cap_pct) > 0.0) else None
        recv_state, pay_state = sell_state, buy_state
        recv_bound, pay_bound = s_bound, b_bound
        pay_side = "long"

    if recv_bound is None or pay_bound is None or recv_bound <= 0.0 or pay_bound <= 0.0 or b_bound is None or s_bound is None:
        return default_ret

    from app.services.triage_equilibrium import (
        _formula_unclamped_steady_rate_pct,
        project_leg_funding,
    )

    b_raw_steady = _formula_unclamped_steady_rate_pct(
        buy_state.exchange,
        premium_pct=b_prem,
        interval_hours=buy_iv,
        formula_type=guarded_buy.funding_formula_type,
    )
    s_raw_steady = _formula_unclamped_steady_rate_pct(
        sell_state.exchange,
        premium_pct=s_prem,
        interval_hours=sell_iv,
        formula_type=guarded_sell.funding_formula_type,
    )
    recv_raw_steady = b_raw_steady if dom_prem < 0.0 else s_raw_steady

    # P0-1：对称封顶减罚严格 6 条件（同频 + 下次结算时差 <= 5m + 4h 内双腿同次且 >0 结算 + pay_bound <= recv_bound + 0.05 + 同向双腿逼近/触顶 + 单期稳态对冲差 <= 0.15%）
    b_next = buy_proj_w.next_settlement_at
    s_next = sell_proj_w.next_settlement_at
    b_cnt_4h = _count_settlements_in_window(b_next, buy_iv, now, 4) if b_next is not None else 0
    s_cnt_4h = _count_settlements_in_window(s_next, sell_iv, now, 4) if s_next is not None else 0
    buy_steady_cf = -float(buy_proj_w.steady_rate_pct) * float(buy_proj_w.notional_weight)
    sell_steady_cf = float(sell_proj_w.steady_rate_pct) * float(sell_proj_w.notional_weight)
    b_near_or_capped = bool(buy_state.is_capped or abs(b_raw_steady) >= 0.85 * b_bound)
    s_near_or_capped = bool(sell_state.is_capped or abs(s_raw_steady) >= 0.85 * s_bound)
    symmetric_cap_neutralized = bool(
        buy_iv == sell_iv
        and b_next is not None
        and s_next is not None
        and abs((b_next - s_next).total_seconds()) <= 300.0
        and b_cnt_4h > 0
        and b_cnt_4h == s_cnt_4h
        and pay_bound <= recv_bound + 0.05
        and (b_prem * s_prem > 0.0)
        and b_near_or_capped
        and s_near_or_capped
        and abs(buy_steady_cf + sell_steady_cf) <= 0.15
        and (unattenuated_4h is None or unattenuated_4h >= -0.25)
    )
    if symmetric_cap_neutralized:
        return (False, None, 0.0, "", True, False)

    recv_near_or_capped = bool(recv_state.is_capped or abs(recv_raw_steady) >= 0.85 * recv_bound)
    if unattenuated_4h is None or not (
        recv_near_or_capped or buy_iv != sell_iv or pay_bound > recv_bound + 0.05
    ):
        return default_ret

    # P0-2 & P1-1：同源共模基差加法冲击（去掉 b*s>0 限制，直接喂给 project_leg_funding + _simulate_unattenuated_4h_net_cf）
    delta_prem = copysign(max(1.0, 0.35 * abs(dom_prem)), dom_prem)
    b_prem_stress = b_prem + delta_prem
    s_prem_stress = s_prem + delta_prem
    b_proj_stress = project_leg_funding(
        guarded_buy,
        side="long",
        now=now,
        notional_weight=float(buy_proj_w.notional_weight),
        peer_index_median=spot_med,
        override_premium_pct=b_prem_stress,
        trading_schedule=trading_schedule,
    )
    s_proj_stress = project_leg_funding(
        guarded_sell,
        side="short",
        now=now,
        notional_weight=float(sell_proj_w.notional_weight),
        peer_index_median=spot_med,
        override_premium_pct=s_prem_stress,
        trading_schedule=trading_schedule,
    )
    stress_4h_actual = _simulate_unattenuated_4h_net_cf(
        b_proj_stress,
        s_proj_stress,
        guarded_buy,
        guarded_sell,
        now=now,
        buy_transition=buy_transition,
        sell_transition=sell_transition,
        horizon_hours=4,
    )
    delta_vs_base = min(0.0, stress_4h_actual - float(unattenuated_4h))

    if buy_iv == sell_iv:
        sym_bound = min(pay_bound, recv_bound)

        def _clamp_sym(val: float) -> float:
            return max(-sym_bound, min(sym_bound, float(val)))

        if pay_side == "short":
            s_proj_sym = replace(
                s_proj_stress,
                cap_pct=sym_bound,
                floor_pct=-sym_bound,
                steady_rate_pct=_clamp_sym(s_proj_stress.steady_rate_pct),
                projected_current_rate_pct=_clamp_sym(s_proj_stress.projected_current_rate_pct),
            )
            s_mkt_sym = (
                guarded_sell.model_copy(
                    update={"funding_next_rate_pct": _clamp_sym(guarded_sell.funding_next_rate_pct)}
                )
                if _is_finite_num(guarded_sell.funding_next_rate_pct)
                else guarded_sell
            )
            stress_4h_sym = _simulate_unattenuated_4h_net_cf(
                b_proj_stress,
                s_proj_sym,
                guarded_buy,
                s_mkt_sym,
                now=now,
                buy_transition=buy_transition,
                sell_transition=sell_transition,
                horizon_hours=4,
            )
        else:
            b_proj_sym = replace(
                b_proj_stress,
                cap_pct=sym_bound,
                floor_pct=-sym_bound,
                steady_rate_pct=_clamp_sym(b_proj_stress.steady_rate_pct),
                projected_current_rate_pct=_clamp_sym(b_proj_stress.projected_current_rate_pct),
            )
            b_mkt_sym = (
                guarded_buy.model_copy(
                    update={"funding_next_rate_pct": _clamp_sym(guarded_buy.funding_next_rate_pct)}
                )
                if _is_finite_num(guarded_buy.funding_next_rate_pct)
                else guarded_buy
            )
            stress_4h_sym = _simulate_unattenuated_4h_net_cf(
                b_proj_sym,
                s_proj_stress,
                b_mkt_sym,
                guarded_sell,
                now=now,
                buy_transition=buy_transition,
                sell_transition=sell_transition,
                horizon_hours=4,
            )
        delta_vs_sym = min(0.0, stress_4h_actual - stress_4h_sym)
        cap_asymmetry_excess_4h = max(delta_vs_base, delta_vs_sym)
    else:
        cap_asymmetry_excess_4h = delta_vs_base

    cap_mismatch_risk = cap_asymmetry_excess_4h <= -0.40
    cap_mismatch_detail = ""
    if cap_mismatch_risk:
        cap_mismatch_detail = (
            f"封顶不对称尾险：收息腿 {recv_state.exchange}({recv_state.interval_hours}h ±{recv_bound:.2f}%) "
            f"vs 付息腿 {pay_state.exchange}({pay_state.interval_hours}h ±{pay_bound:.2f}%)，"
            f"共模溢价扩大压力 4h 净资费 {stress_4h_actual:+.2f}%（纯不对称增量 {cap_asymmetry_excess_4h:+.2f}%）"
        )
    cap_trap_severe = bool(
        cap_mismatch_risk
        and cap_asymmetry_excess_4h <= -0.60
        and stress_4h_actual <= -1.50
        and recv_near_or_capped
    )
    return (
        cap_mismatch_risk,
        stress_4h_actual,
        cap_asymmetry_excess_4h,
        cap_mismatch_detail,
        False,
        cap_trap_severe,
    )


def analyze_arb_regime(
    *,
    symbol: str,
    buy_exchange: str,
    buy_market_type: MarketType,
    sell_exchange: str,
    sell_market_type: MarketType,
    markets: list[MarketSnapshot],
    opp: Opportunity | None,
    buy_market: MarketSnapshot | None = None,
    sell_market: MarketSnapshot | None = None,
    baseline_p50_pct: float | None = None,
    delta_from_p50_pct: float | None = None,
    strategy_type: str = "SPREAD_REVERSION",
    memory: RollingPremiumFundingMemory | None = None,
    funding_rule_index: FundingRuleChangeIndex | None = None,
    excluded_exchanges: frozenset[str] = frozenset(),
    now: datetime | None = None,
    buy_transition: Any = None,
    sell_transition: Any = None,
    denoise_instant_premium: bool = False,
    p50_is_structural: bool = True,
    trading_schedule: Any | None = None,
) -> ArbitrageRegimeReport:
    """对单条套利路线执行完整结构判别与全因子透明输出（严格互斥 DAG + 正交规则变更标）。"""
    current = _as_utc(now) or datetime.now(UTC)
    sym_u = symbol.strip().upper()
    b_ex = buy_exchange.strip().lower()
    s_ex = sell_exchange.strip().lower()

    if buy_market is None:
        buy_opp_dex = _normalize_pf_dex(b_ex, opp.buy_dex) if (opp and opp.buy_dex) else None
        buy_market = next(
            (
                m
                for m in markets
                if m.exchange.lower() == b_ex
                and m.market_type == buy_market_type
                and m.symbol.upper() == sym_u
                and (not opp or not opp.buy_raw_symbol or m.raw_symbol == opp.buy_raw_symbol)
                and (buy_opp_dex is None or _normalize_pf_dex(b_ex, m.dex) == buy_opp_dex)
            ),
            None,
        )
    if sell_market is None:
        sell_opp_dex = _normalize_pf_dex(s_ex, opp.sell_dex) if (opp and opp.sell_dex) else None
        sell_market = next(
            (
                m
                for m in markets
                if m.exchange.lower() == s_ex
                and m.market_type == sell_market_type
                and m.symbol.upper() == sym_u
                and (not opp or not opp.sell_raw_symbol or m.raw_symbol == opp.sell_raw_symbol)
                and (sell_opp_dex is None or _normalize_pf_dex(s_ex, m.dex) == sell_opp_dex)
            ),
            None,
        )

    spot_medians = build_spot_median_map(markets, now=current, excluded_exchanges=excluded_exchanges)
    spot_med = spot_medians.get(sym_u)
    spot_spread = compute_spot_spread_pct(
        markets,
        symbol=sym_u,
        buy_exchange=b_ex,
        sell_exchange=s_ex,
        now=current,
    )

    buy_state, buy_proj, guarded_buy = _evaluate_leg_state(
        exchange=b_ex,
        market_type=buy_market_type,
        side="long",
        symbol=sym_u,
        market=buy_market,
        opp_fr=opp.funding_rate_buy_pct if opp else None,
        opp_next_fr=opp.funding_next_rate_buy_pct if opp else None,
        opp_iv=opp.buy_funding_interval_hours if opp else None,
        opp_next_time=opp.funding_next_time_buy if opp else None,
        opp_mark_diff=opp.mark_index_diff_buy_pct if opp else None,
        spot_median_price=spot_med,
        memory=memory,
        now=current,
        denoise_instant_premium=denoise_instant_premium,
        trading_schedule=trading_schedule,
    )
    sell_state, sell_proj, guarded_sell = _evaluate_leg_state(
        exchange=s_ex,
        market_type=sell_market_type,
        side="short",
        symbol=sym_u,
        market=sell_market,
        opp_fr=opp.funding_rate_sell_pct if opp else None,
        opp_next_fr=opp.funding_next_rate_sell_pct if opp else None,
        opp_iv=opp.sell_funding_interval_hours if opp else None,
        opp_next_time=opp.funding_next_time_sell if opp else None,
        opp_mark_diff=opp.mark_index_diff_sell_pct if opp else None,
        spot_median_price=spot_med,
        memory=memory,
        now=current,
        denoise_instant_premium=denoise_instant_premium,
        trading_schedule=trading_schedule,
    )

    if buy_transition is not None:
        bt_dict = buy_transition.to_dict() if hasattr(buy_transition, "to_dict") else (dict(buy_transition) if isinstance(buy_transition, dict) else None)
        if bt_dict is not None:
            buy_state = LegFundingPremiumState(
                **{
                    **buy_state.__dict__,
                    "interval_transition": bt_dict,
                    "interval_changed_from": (
                        buy_state.interval_changed_from
                        if buy_state.interval_changed_from is not None
                        else bt_dict.get("previous_interval_hours")
                    ),
                }
            )
    if sell_transition is not None:
        st_dict = sell_transition.to_dict() if hasattr(sell_transition, "to_dict") else (dict(sell_transition) if isinstance(sell_transition, dict) else None)
        if st_dict is not None:
            sell_state = LegFundingPremiumState(
                **{
                    **sell_state.__dict__,
                    "interval_transition": st_dict,
                    "interval_changed_from": (
                        sell_state.interval_changed_from
                        if sell_state.interval_changed_from is not None
                        else st_dict.get("previous_interval_hours")
                    ),
                }
            )

    hourly_net, exp_1h, raw_exp_4h, exp_8h = simulate_funding_windows(buy_state, sell_state, current)

    # 同源 4h 双轨时间轴推演（区分含 gamma 安全垫的保守 projected_4h 与无衰减真实净逆风 unattenuated_4h）：
    # - 覆盖 FF、SF/FS（即使缺现货 MarketSnapshot 亦通过静态全 0.0 现货投影照常模拟永续腿）；
    # - 返回空元组表示 4h 窗口内确实 0 结算点，明确记 0.0。
    projected_4h: float | None = None
    unattenuated_4h: float | None = None
    buy_proj_w: Any | None = None
    sell_proj_w: Any | None = None
    has_future_leg = (buy_market_type == MarketType.FUTURE) or (sell_market_type == MarketType.FUTURE)
    if has_future_leg and buy_proj is not None and sell_proj is not None:
        from app.services.triage_equilibrium import (
            _notional_weights,
            check_same_sign_cap_symmetry,
            simulate_transition_aware_timeline,
        )

        if guarded_buy is not None and guarded_sell is not None:
            w_b, w_s = _notional_weights(guarded_buy, guarded_sell)
        else:
            w_b, w_s = 1.0, 1.0
        buy_proj_w = replace(buy_proj, notional_weight=w_b)
        sell_proj_w = replace(sell_proj, notional_weight=w_s)
        sym_common_mode = (
            check_same_sign_cap_symmetry(
                buy_proj_w,
                sell_proj_w,
                buy_transition=buy_transition,
                sell_transition=sell_transition,
                max_bound_pct=2.5,
            )
            and (-buy_proj_w.steady_rate_pct + sell_proj_w.steady_rate_pct) > 0.0
        )
        events_4h = simulate_transition_aware_timeline(
            buy_proj_w,
            sell_proj_w,
            guarded_buy,  # type: ignore[arg-type]
            guarded_sell,  # type: ignore[arg-type]
            now=current,
            buy_transition=buy_transition,
            sell_transition=sell_transition,
            horizon_hours=4,
            symmetric_common_mode_decay=sym_common_mode,
        )
        if not events_4h:
            projected_4h = 0.0
            buy_4h_cf = 0.0
            sell_4h_cf = 0.0
        else:
            projected_4h = min(
                events_4h[-1].cumulative_net_cf_pct,
                min(e.cumulative_net_cf_pct for e in events_4h),
            )
            buy_4h_cf = sum(float(e.buy_leg_cf_pct) for e in events_4h)
            sell_4h_cf = sum(float(e.sell_leg_cf_pct) for e in events_4h)
        buy_state = replace(buy_state, projected_4h_cf_pct=buy_4h_cf)
        sell_state = replace(sell_state, projected_4h_cf_pct=sell_4h_cf)
        unattenuated_4h = _simulate_unattenuated_4h_net_cf(
            buy_proj_w,
            sell_proj_w,
            guarded_buy,
            guarded_sell,
            now=current,
            buy_transition=buy_transition,
            sell_transition=sell_transition,
            horizon_hours=4,
        )

    (
        cap_mismatch_risk,
        cap_mismatch_stress_4h,
        cap_asymmetry_excess_4h,
        cap_mismatch_detail,
        symmetric_cap_neutralized,
        cap_trap_severe,
    ) = _evaluate_cap_symmetry_and_stress(
        buy_state=buy_state,
        sell_state=sell_state,
        buy_proj_w=buy_proj_w,
        sell_proj_w=sell_proj_w,
        guarded_buy=guarded_buy,
        guarded_sell=guarded_sell,
        unattenuated_4h=unattenuated_4h,
        spot_med=spot_med,
        now=current,
        buy_transition=buy_transition,
        sell_transition=sell_transition,
        trading_schedule=trading_schedule,
    )

    # 对称封顶对冲确认（双腿同频同相双双打满对称封顶）：单边 gamma 衰减为伪影，4h 预估回归真实无衰减净息
    if symmetric_cap_neutralized and unattenuated_4h is not None:
        projected_4h = unattenuated_4h

    premium_gap = (
        (sell_state.premium_pct - buy_state.premium_pct)
        if (_is_finite_num(buy_state.premium_pct) and _is_finite_num(sell_state.premium_pct))
        else None
    )
    premium_trend = _classify_premium_trend(buy_state, sell_state)

    open_spread = float(opp.open_spread_pct) if (opp and _is_finite_num(opp.open_spread_pct)) else None
    fee_adj_open = float(opp.fee_adjusted_open_pct) if (opp and _is_finite_num(opp.fee_adjusted_open_pct)) else open_spread
    futures_minus_spot = (
        (open_spread - spot_spread)
        if (open_spread is not None and spot_spread is not None and (buy_market_type == MarketType.FUTURE or sell_market_type == MarketType.FUTURE))
        else None
    )

    interval_mismatch: str | None = None
    if (
        buy_state.market_type == "future"
        and sell_state.market_type == "future"
        and buy_state.interval_hours
        and sell_state.interval_hours
        and buy_state.interval_hours != sell_state.interval_hours
    ):
        interval_mismatch = f"{buy_state.interval_hours}h vs {sell_state.interval_hours}h"

    any_reset = buy_state.reset_suspected or sell_state.reset_suspected
    any_ramping = buy_state.twap_ramping_suspected or sell_state.twap_ramping_suspected
    has_sub4h_leg = any(
        leg.market_type == "future" and leg.interval_hours is not None and leg.interval_hours < 4
        for leg in (buy_state, sell_state)
    )
    need_4h_guard = bool(interval_mismatch is not None or any_reset or any_ramping or has_sub4h_leg)
    eff_single_diff: float | None = None
    if buy_state.effective_funding_rate_pct is not None and sell_state.effective_funding_rate_pct is not None:
        eff_single_diff = sell_state.effective_funding_rate_pct - buy_state.effective_funding_rate_pct

    # 统一写回保守 4h 净资费（P0-4：消除全栈 8 处消费者账面算术打架并阻断脏脉冲白拿 PURE_SPREAD_IMPULSE）；
    # 常规双 8h/4h 低溢价健康对（need_4h_guard=False）100% 维持 raw_exp_4h 原样不变。
    effective_exp_4h = raw_exp_4h
    if need_4h_guard and projected_4h is not None:
        effective_exp_4h = min(raw_exp_4h, projected_4h) if raw_exp_4h is not None else projected_4h

    # 计算注入 depth20 阶梯表的保守资费覆盖值与信号引擎统一逆风扣减（覆盖周期错配、整点重置、TWAP 爬升及任意 <4h 高频单腿）
    ladder_override: float | None = None
    ladder_label = "单次资费"
    if need_4h_guard:
        if effective_exp_4h is not None and effective_exp_4h < 0:
            cands = [effective_exp_4h]
            if eff_single_diff is not None:
                cands.append(eff_single_diff)
            ladder_override = min(cands)
            if interval_mismatch:
                ladder_label = "4h错配保守"
            elif any_reset:
                ladder_label = "防抖4h保守"
            elif any_ramping:
                ladder_label = "终值爬升保守"
            else:
                ladder_label = "高频4h保守"
        elif (any_reset or any_ramping) and eff_single_diff is not None:
            ladder_override = eff_single_diff
            ladder_label = "整点防抖折算" if any_reset else "终值爬升保守"
        elif interval_mismatch and hourly_net is not None:
            min_iv = min(buy_state.interval_hours or 1, sell_state.interval_hours or 1)
            cands = [hourly_net * min_iv]
            if eff_single_diff is not None:
                cands.append(eff_single_diff)
            ladder_override = min(cands)
            ladder_label = f"{min_iv}h短周期折算"

    drag_cands = [0.0]
    if eff_single_diff is not None:
        drag_cands.append(eff_single_diff)
    if need_4h_guard and effective_exp_4h is not None:
        drag_cands.append(effective_exp_4h)
    conservative_drag = min(drag_cands)

    rule_changes = (
        funding_rule_index.match_symbol(
            sym_u,
            buy_exchange=b_ex,
            sell_exchange=s_ex,
            buy_raw_symbol=opp.buy_raw_symbol if opp else (buy_market.raw_symbol if buy_market else None),
            sell_raw_symbol=opp.sell_raw_symbol if opp else (sell_market.raw_symbol if sell_market else None),
            now=current,
        )
        if funding_rule_index is not None
        else []
    )
    live_iv_jump = (buy_state.interval_changed_from is not None) or (sell_state.interval_changed_from is not None)

    # 周期切换利好 / 利空消歧（模块 2.4）：
    # - JUST_REVERTED 且切后双腿同频：标 INTERVAL_REVERTED_ALIGNED（不再机械当作异常规则风险降级）
    # - JUST_ESCALATED / CAP_EXPANDED 站顺风侧：标 INTERVAL_ACCEL_TAILWIND
    # - JUST_ESCALATED / CAP_EXPANDED / ESCALATING(imminent/locked_imminent) 站逆风侧：标 INTERVAL_ACCEL_HEADWIND
    def _leg_dir_cashflow_sign(leg_st: LegFundingPremiumState, side_str: str) -> float:
        rate = (
            leg_st.effective_funding_rate_pct
            if _is_finite_num(leg_st.effective_funding_rate_pct)
            else (leg_st.premium_pct if _is_finite_num(leg_st.premium_pct) else 0.0)
        )
        return -float(rate) if side_str == "long" else float(rate)

    interval_transition_signal: str | None = None
    reverted_aligned = False
    accel_headwind = False
    accel_tailwind = False
    for leg_st, side_str in ((buy_state, "long"), (sell_state, "short")):
        tr = leg_st.interval_transition
        if not isinstance(tr, dict):
            continue
        ph = str(tr.get("phase") or "")
        urg = str(tr.get("urgency") or "")
        cf_sign = _leg_dir_cashflow_sign(leg_st, side_str)
        if ph == "JUST_REVERTED":
            if (
                buy_state.market_type == "future"
                and sell_state.market_type == "future"
                and buy_state.interval_hours is not None
                and sell_state.interval_hours is not None
                and buy_state.interval_hours == sell_state.interval_hours
            ):
                reverted_aligned = True
        elif ph in {"JUST_ESCALATED", "CAP_EXPANDED"}:
            if cf_sign < -0.005:
                accel_headwind = True
            elif cf_sign > 0.005:
                accel_tailwind = True
        elif ph == "ESCALATING" and urg in {"imminent", "locked_imminent"}:
            if cf_sign < -0.005:
                accel_headwind = True

    if accel_headwind:
        interval_transition_signal = "INTERVAL_ACCEL_HEADWIND"
    elif accel_tailwind:
        interval_transition_signal = "INTERVAL_ACCEL_TAILWIND"
    elif reverted_aligned:
        interval_transition_signal = "INTERVAL_REVERTED_ALIGNED"

    # 若仅因刚刚恢复同频（INTERVAL_REVERTED_ALIGNED）触发 live_iv_jump，不再机械置 rule_change_active 降级正常回归/共振
    non_aligned_jump = live_iv_jump and not reverted_aligned
    rule_change_active = bool(non_aligned_jump or any(item.get("on_route_leg") for item in rule_changes) or rule_changes)

    p50 = float(baseline_p50_pct) if _is_finite_num(baseline_p50_pct) else None
    delta_p50 = (
        float(delta_from_p50_pct)
        if _is_finite_num(delta_from_p50_pct)
        else ((open_spread - p50) if (open_spread is not None and p50 is not None) else None)
    )
    below_p50 = bool(strategy_type == "SPREAD_REVERSION" and open_spread is not None and p50 is not None and open_spread < p50)
    structural_high_p50 = bool(
        strategy_type == "SPREAD_REVERSION"
        and p50 is not None
        and p50 >= 1.0
        and p50_is_structural
    )

    abs_prems = [abs(x) for x in (buy_state.premium_pct, sell_state.premium_pct) if _is_finite_num(x)]
    max_abs_prem = max(abs_prems) if abs_prems else None
    abs_prems_60m = [
        abs(x)
        for x in (
            buy_state.premium_pct,
            sell_state.premium_pct,
            buy_state.premium_peak_60m_pct,
            sell_state.premium_peak_60m_pct,
        )
        if _is_finite_num(x)
    ]
    max_abs_prem_60m = max(abs_prems_60m) if abs_prems_60m else None
    abs_frs = [abs(x) for x in (buy_state.effective_funding_rate_pct, sell_state.effective_funding_rate_pct) if _is_finite_num(x)]
    max_abs_fr = max(abs_frs) if abs_frs else None
    abs_frs_strict = [
        abs(x)
        for x in (
            buy_state.effective_funding_rate_pct,
            sell_state.effective_funding_rate_pct,
            buy_state.raw_funding_rate_pct,
            sell_state.raw_funding_rate_pct,
        )
        if _is_finite_num(x)
    ]
    max_abs_fr_strict = max(abs_frs_strict) if abs_frs_strict else None
    abs_leg_hourly_frs = [
        abs(float(fr)) / float(leg.interval_hours)
        for leg in (buy_state, sell_state)
        if leg.market_type == "future" and leg.interval_hours and leg.interval_hours > 0
        for fr in (leg.effective_funding_rate_pct, leg.raw_funding_rate_pct)
        if _is_finite_num(fr)
    ]
    max_abs_leg_hourly_fr = max(abs_leg_hourly_frs) if abs_leg_hourly_frs else None
    any_capped = bool(buy_state.is_capped or sell_state.is_capped)

    reasons: list[str] = []
    if buy_state.premium_pct is not None or sell_state.premium_pct is not None:
        bp = f"{buy_state.premium_pct:+.2f}%" if buy_state.premium_pct is not None else "—"
        sp = f"{sell_state.premium_pct:+.2f}%" if sell_state.premium_pct is not None else "—"
        reasons.append(f"溢价指数：买腿 {bp} / 卖腿 {sp}")
    if interval_mismatch is not None:
        reasons.append(f"结算周期错配：{interval_mismatch}")
    if hourly_net is not None or effective_exp_4h is not None:
        h_txt = f"{hourly_net:+.2f}%/h" if hourly_net is not None else "—"
        f4_txt = f"{effective_exp_4h:+.2f}%/4h" if effective_exp_4h is not None else "—"
        reasons.append(f"周期对齐净资费：{h_txt}（未来4h预计 {f4_txt}）")
    if buy_state.is_capped or sell_state.is_capped:
        capped_legs = [x for x in (f"买腿({buy_state.exchange})" if buy_state.is_capped else "", f"卖腿({sell_state.exchange})" if sell_state.is_capped else "") if x]
        reasons.append(f"费率逼近/触及上限：{'、'.join(capped_legs)}")
    if cap_mismatch_risk and cap_mismatch_detail:
        reasons.append(cap_mismatch_detail)
    elif symmetric_cap_neutralized:
        reasons.append("双腿同频同相且对称封顶对冲，极端溢价对冲损耗已受封顶约束")
    if any_reset:
        reasons.append("检测到刚过整点结算重置窗，已按近期有效费率/溢价保守折算防假顺风")
    if any_ramping:
        reasons.append("检测到周期内溢价显著偏离导致表面费率滞后，已按终值爬升口径保守折算")
    if spot_spread is not None and futures_minus_spot is not None:
        reasons.append(f"同刻现货价差 {spot_spread:+.2f}%，纯合约贴水/基差 {futures_minus_spot:+.2f}%")
    if interval_transition_signal == "INTERVAL_REVERTED_ALIGNED":
        reasons.append("双腿结算周期刚恢复同频（INTERVAL_REVERTED_ALIGNED），周期错配风险已解除")
    elif interval_transition_signal == "INTERVAL_ACCEL_TAILWIND":
        reasons.append("顺风收息腿刚加速或放宽费率上限（INTERVAL_ACCEL_TAILWIND），收息频率提升")
    elif interval_transition_signal == "INTERVAL_ACCEL_HEADWIND":
        reasons.append("逆风付息腿刚加速或临近切入高频（INTERVAL_ACCEL_HEADWIND），谨防流血倍增")
    elif live_iv_jump:
        reasons.append("近60m实时监测到结算周期跳变")
    elif rule_changes:
        reasons.append(f"72h内有资费周期/限额公告：{rule_changes[0]['title'][:42]}")

    # ========== 6 态严格互斥主状态 DAG（TRAP > COLLAPSE_LAG > SURGE_LAG > RULE_CHANGE > PURE_IMPULSE > MANUAL_REVIEW） ==========
    extreme_distortion = (
        (max_abs_prem is not None and max_abs_prem >= 1.5)
        or (max_abs_fr is not None and max_abs_fr >= 0.50)
    )
    # 硬 TRAP 严禁使用含单边 gamma 衰减的 projected_4h，只用无衰减真实净逆风（防双所对称贴水冤杀）
    trap_4h_cands = [x for x in (raw_exp_4h, unattenuated_4h) if _is_finite_num(x)]
    trap_4h = min(trap_4h_cands) if trap_4h_cands else None
    severe_headwind = (
        (hourly_net is not None and hourly_net <= -0.25)
        or (trap_4h is not None and trap_4h <= -1.0)
    )
    est_fee_pct = (
        max(0.0, float(open_spread - fee_adj_open))
        if (open_spread is not None and fee_adj_open is not None)
        else 0.15
    )
    net_after_4h = (fee_adj_open + trap_4h) if (fee_adj_open is not None and trap_4h is not None) else None
    reversion_after_4h = (
        (delta_p50 - est_fee_pct + trap_4h)
        if (structural_high_p50 and delta_p50 is not None and trap_4h is not None)
        else None
    )
    effective_after_4h = reversion_after_4h if reversion_after_4h is not None else net_after_4h
    not_beating_funding = (
        (effective_after_4h is not None and effective_after_4h < 0.20)
        or (
            delta_p50 is not None
            and trap_4h is not None
            and delta_p50 < max(1.2, 0.6 * abs(trap_4h))
            and (effective_after_4h is None or effective_after_4h < 1.5)
        )
    )
    trap_structural_or_cold = (
        structural_high_p50
        or premium_trend == "sustained_extreme"
        or (max_abs_prem is not None and max_abs_prem >= 2.0 and effective_after_4h is not None and effective_after_4h <= 0.0)
    )
    trap_open_ok = (
        open_spread is not None
        and (
            open_spread >= 1.5
            or ((structural_high_p50 or (effective_after_4h is not None and effective_after_4h <= 0.0)) and open_spread >= 1.0)
        )
    )

    pure_blockers: list[str] = []
    if strategy_type == "SPREAD_REVERSION" and p50 is not None and abs(p50) > PURE_IMPULSE_MAX_ABS_P50_PCT:
        pure_blockers.append(f"常态基线P50({p50:+.2f}%)超±{PURE_IMPULSE_MAX_ABS_P50_PCT:.2f}%")
    if interval_mismatch is not None:
        pure_blockers.append(f"结算周期错配({interval_mismatch})")
    if any_capped:
        pure_blockers.append("单腿费率逼近/触及上限")
    if max_abs_fr_strict is not None and max_abs_fr_strict > PURE_IMPULSE_MAX_ABS_FUNDING_RATE_PCT:
        pure_blockers.append(
            f"单腿资费偏高({max_abs_fr_strict:.2f}%>{PURE_IMPULSE_MAX_ABS_FUNDING_RATE_PCT:.2f}%)"
        )
    elif max_abs_leg_hourly_fr is not None and max_abs_leg_hourly_fr > PURE_IMPULSE_MAX_ABS_LEG_HOURLY_FR_PCT:
        pure_blockers.append(
            f"单腿小时资费偏高({max_abs_leg_hourly_fr:.2f}%/h>{PURE_IMPULSE_MAX_ABS_LEG_HOURLY_FR_PCT:.2f}%/h)"
        )
    if hourly_net is not None and hourly_net <= PURE_IMPULSE_MIN_HOURLY_NET_FUNDING_PCT:
        pure_blockers.append(f"净资费逆风({hourly_net:+.2f}%/h)")
    elif hourly_net is not None and abs(hourly_net) > PURE_IMPULSE_MAX_ABS_HOURLY_NET_FUNDING_PCT:
        pure_blockers.append(
            f"净资费差偏大({hourly_net:+.2f}%/h超±{PURE_IMPULSE_MAX_ABS_HOURLY_NET_FUNDING_PCT:.2f}%/h)"
        )
    if effective_exp_4h is not None and effective_exp_4h <= PURE_IMPULSE_MIN_EXPECTED_4H_FUNDING_PCT:
        pure_blockers.append(f"未来4h净资费逆风({effective_exp_4h:+.2f}%)")
    if max_abs_prem_60m is not None and max_abs_prem_60m > PURE_IMPULSE_MAX_ABS_PREMIUM_PCT:
        pure_blockers.append(
            f"当前/近60m溢价偏高({max_abs_prem_60m:.2f}%>{PURE_IMPULSE_MAX_ABS_PREMIUM_PCT:.2f}%)"
        )

    elif_funding_complete = (
        (buy_state.market_type == "spot" or buy_state.effective_funding_rate_pct is not None)
        and (sell_state.market_type == "spot" or sell_state.effective_funding_rate_pct is not None)
    )

    room_base = (
        (delta_p50 - est_fee_pct)
        if (structural_high_p50 and delta_p50 is not None)
        else fee_adj_open
    )
    stress_after_4h = (
        (room_base + cap_mismatch_stress_4h)
        if (room_base is not None and cap_mismatch_stress_4h is not None)
        else None
    )
    cap_trap_triggered = bool(
        cap_trap_severe
        and premium_trend != "collapsing"
        and trap_open_ok
        and stress_after_4h is not None
        and stress_after_4h < 0.50
    )

    if (
        (
            extreme_distortion
            and severe_headwind
            and trap_open_ok
            and premium_trend != "collapsing"
            and trap_structural_or_cold
            and not_beating_funding
        )
        or cap_trap_triggered
    ):
        code = "PRICED_IN_FUNDING_TRAP"
        label = "高溢价错配僵局"
        direction_advice = "AVOID_BOTH"
        confidence = "high"
        if cap_trap_triggered and cap_mismatch_detail:
            headline = f"正反皆不宜：{cap_mismatch_detail}"
        else:
            headline = "正反皆不宜：高溢价与资费错配已被价差充分折现，正开扛资费血亏、反开吃逆向价差风险极高"
    elif (
        premium_trend == "collapsing"
        and open_spread is not None
        and open_spread >= 1.0
        and (hourly_net is None or hourly_net > -0.25)
        and (effective_exp_4h is None or effective_exp_4h > -1.0)
    ):
        code = "PREMIUM_COLLAPSE_LAG"
        label = "溢价骤降·价差滞后"
        direction_advice = "OPEN_FORWARD"
        confidence = "high"
        headline = "优先正开窗口：极端溢价已大幅收敛但盘口价差尚未回落，可重点评估正开吃回归"
    elif (
        open_spread is not None
        and abs(open_spread) <= 0.8
        and premium_trend not in {"collapsing", "sustained_extreme"}
        and not structural_high_p50
        and hourly_net is not None
        and (
            (premium_trend == "surging" and abs(hourly_net) >= 0.10)
            or abs(hourly_net) >= 0.25
        )
        and (hourly_net < 0 or open_spread >= -0.3)
    ):
        code = "PREMIUM_SURGE_LAG"
        if hourly_net < 0:
            label = "溢价初起·反开窗口"
            direction_advice = "WATCH_REVERSE"
            buy_paying_pos = (buy_state.effective_funding_rate_pct or 0.0) > abs(sell_state.effective_funding_rate_pct or 0.0)
            driver_txt = "买腿高正费初起" if buy_paying_pos else "卖腿高频负费初起"
            headline = f"关注反开/吃资费窗口：{driver_txt}而跨所价差尚未拉开，反方向布局兼具资费顺风与价差扩张空间"
        else:
            label = "溢价初起·顺息正开"
            direction_advice = "WATCH_FORWARD_CARRY"
            headline = "关注顺息正开窗口：本方向资费顺风初起而盘口价差尚低，可关注提前正开埋伏"
        confidence = "medium"
    elif rule_change_active:
        code = "FUNDING_INTERVAL_CHANGE"
        label = "资费周期/上限切换"
        direction_advice = "WATCH_RULE_CHANGE"
        confidence = "medium"
        headline = "资费规则切换窗口：近期有结算周期或费率上限变化，均衡价差易阶跃重定价，请人工重点盯盘"
    elif (
        open_spread is not None
        and not structural_high_p50
        and not below_p50
        and not any_reset
        and not any_ramping
        and not pure_blockers
    ):
        code = "PURE_SPREAD_IMPULSE"
        label = "纯价差脉冲"
        direction_advice = "OPEN_FORWARD"
        confidence = "high" if (max_abs_prem is not None and elif_funding_complete) else "medium"
        headline = "纯价差脉冲结构：低溢价、低单腿资费、无周期错配且基线平稳，可按实时深度复核正开"
    else:
        code = "MANUAL_REVIEW"
        label = "指标复杂·人工研判"
        direction_advice = "MANUAL_REVIEW"
        confidence = "low"
        if pure_blockers:
            reasons.append("未达纯价差脉冲红线：" + "、".join(pure_blockers))
        headline = "当前盘面指标混合或超出纯脉冲安全边界，已列出全部溢价、资费周期与基线因子交由人工拍板"

    return ArbitrageRegimeReport(
        code=code,
        label=label,
        direction_advice=direction_advice,
        confidence=confidence,
        headline=headline,
        reasons=tuple(reasons),
        rule_change_active=rule_change_active,
        funding_rule_changes=tuple(rule_changes),
        buy_leg=buy_state,
        sell_leg=sell_state,
        premium_gap_pct=premium_gap,
        premium_trend=premium_trend,
        spot_spread_pct=spot_spread,
        futures_minus_spot_basis_pct=futures_minus_spot,
        interval_mismatch=interval_mismatch,
        hourly_net_funding_pct=hourly_net,
        expected_1h_net_funding_pct=exp_1h,
        expected_4h_net_funding_pct=effective_exp_4h,
        expected_8h_net_funding_pct=exp_8h,
        ladder_funding_override_pct=ladder_override,
        ladder_funding_label=ladder_label,
        conservative_funding_drag_pct=conservative_drag,
        below_baseline_p50=below_p50,
        structural_high_p50=structural_high_p50,
        interval_transition_signal=interval_transition_signal,
        projected_4h_net_funding_pct=projected_4h,
        cap_mismatch_risk=cap_mismatch_risk,
        cap_mismatch_stress_4h_pct=cap_mismatch_stress_4h,
        cap_asymmetry_excess_4h_pct=cap_asymmetry_excess_4h,
        cap_mismatch_detail=cap_mismatch_detail,
        symmetric_cap_neutralized=symmetric_cap_neutralized,
    )

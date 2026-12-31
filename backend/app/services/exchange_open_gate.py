"""全所方向性开仓可行性与限价保护带前置监测引擎（单一事实源）。

覆盖 8 家交易所（9 路：binance / bybit / okx / bitget / gate / hyperliquid / lighter / rh-lighter / aster，不含 HTX），
全程仅依赖公开免密钥接口，统一供以下 4 条链路复用：
1. 各交易所适配器批量规则同步（零 MarketSnapshot / CompactMarkets 内存膨胀）；
2. SemiSignalEngine（开仓方向拦推、贴墙标黄、离散 1 拍硬撤旧 / 连续限价防抖撤旧与健康备选接棒）；
3. TradeAvailabilityService / TradeAvailabilityMonitor（区分单边禁开与 reduce_only 平仓、限价展示与恢复迟滞防刷屏）；
4. TriageDossierService（并发权威限价核验、顶档二次核算、hard_flags/soft_warnings 与反手撞墙拦截）。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import logging
from math import floor, isfinite
from time import monotonic
from typing import Any, Literal
from urllib.parse import quote

import httpx

from app.exchanges.base import DEFAULT_HEADERS, DEFAULT_LIMITS, parse_float
from app.models.market import MarketSnapshot, MarketType
from app.services.orderbook_validator import evaluate_compliant_liquidity

logger = logging.getLogger(__name__)

# 覆盖 8 家交易所（9 路，显式排除 HTX）
SUPPORTED_OPEN_GATE_EXCHANGES: frozenset[str] = frozenset(
    {
        "binance",
        "bybit",
        "okx",
        "bitget",
        "gate",
        "hyperliquid",
        "lighter",
        "rh-lighter",
        "aster",
    }
)

# 统一门禁阈值（用户已拍板：<= 0.5% 硬拦 / < 2.0% 预警）
OPEN_GATE_BLOCK_HEADROOM_PCT: float = 0.5
OPEN_GATE_TIGHT_HEADROOM_PCT: float = 2.0
OPEN_GATE_ACTIVE_DISMISS_HEADROOM_PCT: float = 0.25
OPEN_GATE_HARD_BREACH_HEADROOM_PCT: float = 0.0
OPEN_GATE_APPROX_BLOCK_HEADROOM_PCT: float = 0.0

# TradeAvailabilityMonitor 恢复迟滞带与冷却防刷屏
OPEN_GATE_MONITOR_RECOVERY_HEADROOM_PCT: float = 1.2
OPEN_GATE_MONITOR_RECOVERY_OI_RATIO_PCT: float = 95.0
OPEN_GATE_MONITOR_RECOVERY_COOLDOWN_SECONDS: float = 600.0

# 平台 OI 上限阈值与哨兵
OPEN_GATE_OI_BLOCK_RATIO_PCT: float = 98.0
OPEN_GATE_OI_TIGHT_RATIO_PCT: float = 85.0
LIGHTER_UNLIMITED_OI_SENTINEL: float = 1e15

# 下架/停开仓窗口
OPEN_GATE_DELIST_BLOCK_WINDOW_MS: int = 60 * 60 * 1000  # 60 分钟
OPEN_GATE_DELIST_WARN_WINDOW_MS: int = 24 * 60 * 60 * 1000  # 24 小时
CONTRACT_DELIST_HARD_BLOCK_WINDOW_MS: int = 72 * 60 * 60 * 1000  # 72 小时（v2.3 入队与建卡退市保护窗）

# 缓存上限与过期守卫（适配首尔 1.9 GiB 内存）
OPEN_GATE_RULE_MAX_AGE_MS: int = 600_000  # 10 分钟单向超龄降级
OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS: int = 3_600_000  # max_leverage 变化极低频，允许 1 小时缓存防短暂抖动放行高杠杆
ASTER_BRACKETS_MAX_ENTRIES: int = 2_000
OPEN_GATE_MAX_RULES: int = 8_000
OPEN_GATE_PROBE_TTL_SECONDS: float = 5.0
OPEN_GATE_PROBE_MAX_ENTRIES: int = 256
OPEN_GATE_PROBE_TIMEOUT_SECONDS: float = 1.2
SPOT_EXIT_NEAR_LIQUIDITY_BAND_PCT: float = 2.0
SPOT_EXIT_NEAR_LIQUIDITY_MIN_USDT: float = 200.0

# 暴走币动态隐性风控软预警阈值（绝不作硬拦截）
VOLATILE_PREMIUM_WARN_PCT: float = 5.0
VOLATILE_PEAK_60M_WARN_PCT: float = 6.0

# 统一原因码
CODE_PUBLIC_AVAILABLE = "PUBLIC_MARKET_AVAILABLE"
CODE_PUBLIC_RESTRICTED = "PUBLIC_MARKET_RESTRICTED"
CODE_DIRECTIONAL_REDUCE_ONLY = "DIRECTIONAL_REDUCE_ONLY"
CODE_FORCE_REDUCE_ONLY = "FORCE_REDUCE_ONLY"
CODE_DELISTING_OPEN_CUTOFF = "DELISTING_OPEN_CUTOFF"
CODE_DELISTING_UPCOMING = "DELISTING_UPCOMING"
CODE_OI_CAP_BLOCKED = "OI_CAP_BLOCKED"
CODE_OI_CAP_TIGHT = "OI_CAP_TIGHT"
CODE_PRICE_LIMIT_BLOCKED = "PRICE_LIMIT_BLOCKED"
CODE_PRICE_LIMIT_TIGHT = "PRICE_LIMIT_TIGHT"
CODE_SPOT_EXIT_PRICE_LIMIT_BLOCKED = "SPOT_EXIT_PRICE_LIMIT_BLOCKED"
CODE_SPOT_EXIT_PRICE_LIMIT_TIGHT = "SPOT_EXIT_PRICE_LIMIT_TIGHT"
CODE_SPOT_EXIT_LIQUIDITY_BLOCKED = "SPOT_EXIT_LIQUIDITY_BLOCKED"
CODE_CONTRACT_EXIT_PRICE_LIMIT_WARN = "CONTRACT_EXIT_PRICE_LIMIT_WARN"
CODE_VOLATILE_DYNAMIC_RISK = "VOLATILE_DYNAMIC_RISK_CONTROL"

PRICE_LIMIT_BLOCK_CODES: frozenset[str] = frozenset(
    {
        CODE_PRICE_LIMIT_BLOCKED,
        CODE_SPOT_EXIT_PRICE_LIMIT_BLOCKED,
        CODE_SPOT_EXIT_LIQUIDITY_BLOCKED,
    }
)

DISCRETE_BLOCK_CODES: frozenset[str] = frozenset(
    {
        CODE_PUBLIC_RESTRICTED,
        CODE_DIRECTIONAL_REDUCE_ONLY,
        CODE_FORCE_REDUCE_ONLY,
        CODE_DELISTING_OPEN_CUTOFF,
        CODE_OI_CAP_BLOCKED,
    }
)
HIGH_PRIORITY_WARNING_CODES: frozenset[str] = frozenset(
    {
        CODE_PRICE_LIMIT_TIGHT,
        CODE_SPOT_EXIT_PRICE_LIMIT_TIGHT,
        CODE_CONTRACT_EXIT_PRICE_LIMIT_WARN,
        CODE_OI_CAP_TIGHT,
        CODE_DELISTING_UPCOMING,
        CODE_VOLATILE_DYNAMIC_RISK,
    }
)


def _now_ms(now: datetime | None = None) -> int:
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return int(current.timestamp() * 1000)


def _parse_valid_future_epoch_ms(value: Any) -> int | None:
    """统一解析各所毫秒/秒/微秒时间戳，过滤 0、-1、空串与永续占位哨兵（如 4133404800000）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or cleaned in {"0", "-1"}:
            return None
        num = parse_float(cleaned)
    else:
        num = parse_float(value)
    if num is None or not isfinite(num) or num <= 0:
        return None
    if 1_000_000_000.0 <= num < 100_000_000_000.0:
        # Unix 秒级（如 Lighter end_timestamp）
        ms = int(round(num * 1000.0))
    elif 100_000_000_000.0 <= num < 4_000_000_000_000.0:
        # Unix 毫秒级（排除 Binance 永续占位 4133404800000）
        ms = int(round(num))
    elif 100_000_000_000_000.0 <= num < 4_000_000_000_000_000.0:
        # Unix 微秒级
        ms = int(round(num / 1000.0))
    else:
        return None
    return ms if 1_000_000_000_000 <= ms < 4_000_000_000_000 else None


def _safe_price_multiplier(value: float | None) -> float:
    if value is None or not isfinite(value) or value <= 0:
        return 1.0
    return float(value)


def _effective_live_probe_multiplier(
    price_multiplier: float | None,
    market: MarketSnapshot | None = None,
) -> float:
    """将交易所原始报价空间的 live_probe 限价同步缩放至当前评估价格空间（倍率 × 非 USDT FX 折算率）。"""
    mult = _safe_price_multiplier(price_multiplier)
    if market is not None:
        orig_quote = str(getattr(market, "original_quote_currency", None) or "").strip().upper()
        fx_rate = getattr(market, "quote_conversion_rate", None)
        if (
            orig_quote
            and orig_quote != "USDT"
            and fx_rate is not None
            and isfinite(fx_rate)
            and fx_rate > 0
        ):
            mult *= float(fx_rate)
    return mult


def _normalize_okx_spot_inst_id(raw_symbol: str) -> str:
    """OKX 现货 price-limit 强制要求带连字符（如 INIT-USDT），防止无连字符报 51001。"""
    cleaned = str(raw_symbol or "").strip().upper()
    if "-" in cleaned or not cleaned:
        return cleaned
    for quote_ccy in ("USDT", "USDC"):
        if cleaned.endswith(quote_ccy) and len(cleaned) > len(quote_ccy):
            return f"{cleaned[:-len(quote_ccy)]}-{quote_ccy}"
    return cleaned


def _spot_mid_price_from_market(
    market: MarketSnapshot | None,
    fallback_price: float | None = None,
) -> float | None:
    if market is not None:
        b = market.bid
        a = market.ask
        if b is not None and a is not None and isfinite(b) and isfinite(a) and b > 0 and a > 0:
            return (b + a) * 0.5
        if b is not None and isfinite(b) and b > 0:
            return float(b)
        if a is not None and isfinite(a) and a > 0:
            return float(a)
    if fallback_price is not None and isfinite(fallback_price) and fallback_price > 0:
        return float(fallback_price)
    return None


def _canonical_rule_raw(exchange: str, raw_symbol: str, dex: str | None = None) -> str:
    """统一规范规则与探针缓存的 raw_symbol 键；Hyperliquid 严格按规范化 DEX 隔离，绝不跨 DEX 串台。"""
    ex_low = str(exchange or "").strip().lower()
    raw_up = str(raw_symbol or "").strip().upper()
    if ex_low != "hyperliquid" or not raw_up:
        return raw_up
    dex_str = dex.strip().lower() if isinstance(dex, str) and dex.strip() else None
    if ":" in raw_up:
        prefix, bare = raw_up.split(":", 1)
        norm_dex = dex_str or prefix.strip().lower() or "main"
    else:
        bare = raw_up
        norm_dex = dex_str or "main"
    return f"{norm_dex.upper()}:{bare}" if norm_dex != "main" else bare


def _rule_key(
    exchange: str,
    market_type: MarketType | str,
    raw_symbol: str,
    *,
    dex: str | None = None,
) -> tuple[str, str, str]:
    mt = market_type.value if isinstance(market_type, MarketType) else str(market_type).lower()
    ex_low = exchange.strip().lower()
    norm_raw = _normalize_okx_spot_inst_id(raw_symbol) if (ex_low == "okx" and mt == MarketType.SPOT.value) else raw_symbol
    return (ex_low, mt, _canonical_rule_raw(ex_low, norm_raw, dex))


def _is_truthy_enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


def _normalize_leverage_exchange(exchange: str) -> str:
    """将 Astro 路线别名（如 gc-aster / gc-hl / hl / hyper）归一为开放门禁标准交易所名。"""
    val = str(exchange or "").strip().lower()
    if val.startswith("gc-"):
        val = val[3:]
    if val in {"hl", "hyper"}:
        return "hyperliquid"
    return val


def _parse_max_leverage(value: Any) -> int | None:
    """解析单标的真实最大杠杆（向下取整防超限，拒绝 bool/非有限数/<=0/>1000）。"""
    if value is None or isinstance(value, bool):
        return None
    num = parse_float(value)
    if num is None or not isfinite(num) or num < 1.0 or num > 1000.0:
        return None
    lev = int(floor(num))
    return lev if 1 <= lev <= 1000 else None


def parse_aster_brackets_max_leverage(payload: Any) -> dict[str, int]:
    """解析 Aster 免密 common/brackets 返回的 Tier-1 maxOpenPosLeverage（有界防异常包撑爆内存）。"""
    if not isinstance(payload, dict) or payload.get("success") is False:
        return {}
    code = payload.get("code")
    if code is not None and str(code).strip() not in {"000000", "0"}:
        return {}
    data = payload.get("data")
    brackets = data.get("brackets") if isinstance(data, dict) else None
    if not isinstance(brackets, list):
        return {}
    result: dict[str, int] = {}
    for row in brackets:
        if len(result) >= ASTER_BRACKETS_MAX_ENTRIES:
            break
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol", "")).strip().upper()
        if not sym:
            continue
        tiers = row.get("riskBrackets")
        if not isinstance(tiers, list):
            continue
        tier1_lev: int | None = None
        max_lev: int | None = None
        for tier in tiers:
            if not isinstance(tier, dict):
                continue
            lev = _parse_max_leverage(tier.get("maxOpenPosLeverage"))
            if lev is None:
                continue
            if str(tier.get("bracketSeq", "")).strip() == "1":
                tier1_lev = lev if tier1_lev is None else max(tier1_lev, lev)
            max_lev = lev if max_lev is None else max(max_lev, lev)
        resolved = tier1_lev if tier1_lev is not None else max_lev
        if resolved is not None:
            result[sym] = resolved
    return result


@dataclass(frozen=True, slots=True)
class RouteMaxLeverage:
    """双腿路由单标的交易所最大杠杆汇总（仅约束合约腿，现货腿恒为 None）。"""

    buy_exchange: str = ""
    buy_raw_symbol: str = ""
    buy_max_leverage: int | None = None
    sell_exchange: str = ""
    sell_raw_symbol: str = ""
    sell_max_leverage: int | None = None

    @property
    def effective_max_leverage(self) -> int | None:
        caps = [v for v in (self.buy_max_leverage, self.sell_max_leverage) if v is not None and v >= 1]
        return min(caps) if caps else None

    def limiting_legs(self, requested_leverage: int) -> tuple[str, ...]:
        req = int(requested_leverage)
        out: list[str] = []
        for prefix, ex, raw, cap in (
            ("买腿", self.buy_exchange, self.buy_raw_symbol, self.buy_max_leverage),
            ("卖腿", self.sell_exchange, self.sell_raw_symbol, self.sell_max_leverage),
        ):
            if cap is not None and cap >= 1 and cap < req:
                sym_label = f" {raw}" if raw else ""
                out.append(f"{prefix} {ex}{sym_label} 上限 {cap}x")
        return tuple(out)

    def format_clamp_warning(self, requested_leverage: int, applied_leverage: int) -> str:
        legs = self.limiting_legs(requested_leverage)
        detail = "；".join(legs) if legs else f"交易所上限 {int(applied_leverage)}x"
        return f"杠杆已从 {int(requested_leverage)}x 自动收紧至 {int(applied_leverage)}x（{detail}）"


@dataclass(frozen=True, slots=True)
class ContractOpenRule:
    """紧凑合约开仓规则槽（消除冗余字段，单槽极省内存）。"""

    exchange: str
    market_type: str
    raw_symbol: str
    status: str
    trading: bool
    buy_allowed: bool
    sell_allowed: bool
    source: str
    observed_at_ms: int
    dex: str | None = None
    buy_open_blocked: bool = False
    sell_open_blocked: bool = False
    force_reduce_only: bool = False
    open_block_reason_code: str = ""
    open_block_reason: str = ""
    open_cutoff_ms: int | None = None  # 精确停开仓时间（如 Bitget limitOpenTime）
    delist_cutoff_ms: int | None = None  # 合约下架/交割时间（提前 60m 阻开）
    is_premarket: bool = False
    price_limit_mode: str = ""  # "" | "bybit_xy" | "bybit_spot_xy" | "mark_multiplier" | "okx_approx"
    limit_x: float | None = None
    limit_y: float | None = None
    buy_mult: float | None = None
    sell_mult: float | None = None
    at_oi_cap: bool = False
    oi_ratio_pct: float | None = None  # 已按同量纲归一的平台 OI 占比（%）
    max_platform_oi_usd: float | None = None  # 供 OKX 单币探针补算 oiUsd / maxPlatOILmt
    max_leverage: int | None = None  # 合约单标的真实 Tier-1 最大杠杆（现货恒为 None）
    max_leverage_observed_at_ms: int | None = None  # 仅双缓存源（如 Aster brackets）独立记录真实观测时间
    restrictions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LivePriceLimitSnapshot:
    """单币实时权威限价/OI 探针缓存快照（原始交易所报价空间）。"""

    buy_limit: float | None
    sell_limit: float | None
    oi_ratio_pct: float | None
    at_oi_cap: bool | None
    source: str
    observed_at_ms: int
    authoritative: bool = True


@dataclass(frozen=True, slots=True)
class LegOpenGateVerdict:
    """单腿方向性开仓可行性判定结果。"""

    exchange: str
    market_type: str
    raw_symbol: str
    side: Literal["buy", "sell"]
    state: Literal["available", "tight", "blocked", "unknown"]
    reason_code: str
    title: str
    detail: str
    reference_price: float | None = None
    limit_price: float | None = None
    headroom_pct: float | None = None
    oi_ratio_pct: float | None = None
    is_reduce_only_only: bool = False
    authoritative: bool = False
    source: str = ""
    compliant_depth_usdt: float | None = None
    compliant_base_qty: float | None = None
    near_raw_depth_usdt: float | None = None
    near_compliant_depth_usdt: float | None = None
    blocked_levels_count: int | None = None
    total_levels_count: int | None = None
    levels_preview: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "exchange": self.exchange,
            "market_type": self.market_type,
            "raw_symbol": self.raw_symbol,
            "side": self.side,
            "state": self.state,
            "reason_code": self.reason_code,
            "title": self.title,
            "detail": self.detail,
            "reference_price": self.reference_price,
            "limit_price": self.limit_price,
            "headroom_pct": round(self.headroom_pct, 3) if self.headroom_pct is not None else None,
            "oi_ratio_pct": round(self.oi_ratio_pct, 1) if self.oi_ratio_pct is not None else None,
            "is_reduce_only_only": self.is_reduce_only_only,
            "authoritative": self.authoritative,
            "source": self.source,
        }
        if self.compliant_depth_usdt is not None or self.levels_preview:
            out["compliant_depth_usdt"] = (
                round(self.compliant_depth_usdt, 2) if self.compliant_depth_usdt is not None else None
            )
            out["compliant_base_qty"] = (
                round(self.compliant_base_qty, 6) if self.compliant_base_qty is not None else None
            )
            out["near_raw_depth_usdt"] = (
                round(self.near_raw_depth_usdt, 2) if self.near_raw_depth_usdt is not None else None
            )
            out["near_compliant_depth_usdt"] = (
                round(self.near_compliant_depth_usdt, 2) if self.near_compliant_depth_usdt is not None else None
            )
            out["blocked_levels_count"] = self.blocked_levels_count
            out["total_levels_count"] = self.total_levels_count
            out["levels_preview"] = list(self.levels_preview)
        return out

    def to_red_flag(self, *, leg_prefix: str) -> dict[str, Any] | None:
        """转换为兼容 Web / Android / PingDeck 的红黄灯结构（severity 严格为 hard 或 warning）。"""
        if self.state == "blocked":
            return {
                "code": self.reason_code,
                "severity": "hard",
                "title": f"{leg_prefix} {self.exchange} {self.title}",
                "detail": self.detail,
                "venue": self.exchange,
            }
        if self.state == "tight":
            return {
                "code": self.reason_code,
                "severity": "warning",
                "title": f"{leg_prefix} {self.exchange} {self.title}",
                "detail": self.detail,
                "venue": self.exchange,
            }
        return None


@dataclass(frozen=True, slots=True)
class RouteOpenGateReport:
    """双腿路由方向性开仓与平仓退路可行性报告。"""

    status: Literal["ok", "degraded", "unavailable"]
    buy_leg: LegOpenGateVerdict
    sell_leg: LegOpenGateVerdict
    fetched_at_ms: int
    error: str = ""
    buy_exit_leg: LegOpenGateVerdict | None = None
    sell_exit_leg: LegOpenGateVerdict | None = None

    def _effective_exit_verdicts(self) -> tuple[tuple[str, LegOpenGateVerdict], ...]:
        out: list[tuple[str, LegOpenGateVerdict]] = []
        if self.buy_exit_leg is not None:
            out.append(("买腿平仓", self.buy_exit_leg))
        if self.sell_exit_leg is not None:
            out.append(("卖腿平仓", self.sell_exit_leg))
        return tuple(out)

    def _all_verdicts(self) -> tuple[LegOpenGateVerdict, ...]:
        return (self.buy_leg, self.sell_leg, *(v for _, v in self._effective_exit_verdicts()))

    @property
    def spot_exit_blocked(self) -> bool:
        return any(
            v.market_type == MarketType.SPOT.value and v.state == "blocked"
            for _, v in self._effective_exit_verdicts()
        )

    @property
    def is_blocked(self) -> bool:
        return any(v.state == "blocked" for v in self._all_verdicts())

    @property
    def is_discrete_blocked(self) -> bool:
        return any(
            v.state == "blocked" and v.reason_code in DISCRETE_BLOCK_CODES
            for v in self._all_verdicts()
        )

    @property
    def is_price_limit_blocked(self) -> bool:
        return any(
            v.state == "blocked" and v.reason_code in PRICE_LIMIT_BLOCK_CODES
            for v in self._all_verdicts()
        )

    @property
    def is_hard_price_breach(self) -> bool:
        return any(
            v.state == "blocked"
            and v.reason_code in PRICE_LIMIT_BLOCK_CODES
            and (
                (v.headroom_pct is not None and v.headroom_pct <= OPEN_GATE_HARD_BREACH_HEADROOM_PCT)
                or (
                    v.reason_code == CODE_SPOT_EXIT_LIQUIDITY_BLOCKED
                    and v.compliant_depth_usdt is not None
                    and v.compliant_depth_usdt <= 0.0
                )
            )
            for v in self._all_verdicts()
        )

    @property
    def blocked_legs(self) -> tuple[tuple[str, str], ...]:
        legs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for v in self._all_verdicts():
            if v.state == "blocked":
                item = (v.exchange.lower(), v.market_type.lower())
                if item not in seen:
                    seen.add(item)
                    legs.append(item)
        return tuple(legs)

    def hard_flags(self) -> list[dict[str, Any]]:
        spot_exit_out: list[dict[str, Any]] = []
        other_out: list[dict[str, Any]] = []
        for prefix, v in (*self._effective_exit_verdicts(), ("买腿", self.buy_leg), ("卖腿", self.sell_leg)):
            if v.state != "blocked":
                continue
            flag = v.to_red_flag(leg_prefix=prefix)
            if flag is None:
                continue
            if prefix in {"买腿平仓", "卖腿平仓"} and v.market_type == MarketType.SPOT.value:
                spot_exit_out.append(flag)
            else:
                other_out.append(flag)
        return [*spot_exit_out, *other_out]

    def soft_warnings(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for prefix, v in (*self._effective_exit_verdicts(), ("买腿", self.buy_leg), ("卖腿", self.sell_leg)):
            if v.state == "tight":
                flag = v.to_red_flag(leg_prefix=prefix)
                if flag is not None:
                    out.append(flag)
        return out

    def block_summary(self) -> str:
        parts: list[str] = []
        for prefix, v in (*self._effective_exit_verdicts(), ("买腿", self.buy_leg), ("卖腿", self.sell_leg)):
            if v.state == "blocked":
                parts.append(f"{prefix} {v.exchange} {v.title}")
        return "；".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "fetched_at_ms": self.fetched_at_ms,
            "error": self.error,
            "blocked": self.is_blocked,
            "spot_exit_blocked": self.spot_exit_blocked,
            "buy_leg": self.buy_leg.to_dict(),
            "sell_leg": self.sell_leg.to_dict(),
            "buy_exit_leg": self.buy_exit_leg.to_dict() if self.buy_exit_leg is not None else None,
            "sell_exit_leg": self.sell_exit_leg.to_dict() if self.sell_exit_leg is not None else None,
        }


# ---------------------------------------------------------------------------
# 单一事实源：8 家交易所纯函数解析器（供各适配器与 TradeAvailabilityService 共享）
# ---------------------------------------------------------------------------


def parse_binance_open_rule(
    row: dict[str, Any],
    *,
    market_type: MarketType,
    now_ms: int,
) -> ContractOpenRule:
    raw_symbol = str(row.get("symbol", "")).strip().upper()
    status = str(row.get("status", "UNKNOWN"))
    if market_type == MarketType.SPOT:
        spot_allowed = row.get("isSpotTradingAllowed") is not False
        trading = status == "TRADING" and spot_allowed
        restrictions = () if trading else (f"公开状态为 {status}",)
        return ContractOpenRule(
            exchange="binance",
            market_type=market_type.value,
            raw_symbol=raw_symbol,
            status=status,
            trading=trading,
            buy_allowed=trading,
            sell_allowed=trading,
            source="Binance spot exchangeInfo",
            observed_at_ms=now_ms,
            restrictions=restrictions,
        )

    trading = status == "TRADING"
    restrictions_list: list[str] = [] if trading else [f"公开状态为 {status}"]
    buy_open_blocked = False
    sell_open_blocked = False
    force_reduce_only = False
    open_block_code = ""
    open_block_reason = ""
    price_limit_mode = ""
    buy_mult: float | None = None
    sell_mult: float | None = None

    filters = row.get("filters")
    for flt in filters if isinstance(filters, list) else ():
        if not isinstance(flt, dict):
            continue
        ftype = str(flt.get("filterType", "")).upper()
        if ftype == "POSITION_RISK_CONTROL":
            side = str(flt.get("positionControlSide", "NONE")).strip().upper()
            if side in {"LONG", "BUY"}:
                buy_open_blocked = True
                open_block_code = CODE_DIRECTIONAL_REDUCE_ONLY
                open_block_reason = "Binance POSITION_RISK_CONTROL(LONG)：禁止开多/加多，仅允许减仓平空"
                restrictions_list.append(open_block_reason)
            elif side in {"SHORT", "SELL"}:
                sell_open_blocked = True
                open_block_code = CODE_DIRECTIONAL_REDUCE_ONLY
                open_block_reason = "Binance POSITION_RISK_CONTROL(SHORT)：禁止开空/加空，仅允许减仓平多"
                restrictions_list.append(open_block_reason)
            elif side == "BOTH":
                buy_open_blocked = True
                sell_open_blocked = True
                force_reduce_only = True
                open_block_code = CODE_FORCE_REDUCE_ONLY
                open_block_reason = "Binance POSITION_RISK_CONTROL(BOTH)：双向禁止开新仓，仅允许减仓"
                restrictions_list.append(open_block_reason)
        elif ftype == "PERCENT_PRICE":
            up = parse_float(flt.get("multiplierUp"))
            down = parse_float(flt.get("multiplierDown"))
            if up is not None and isfinite(up) and up > 1.0:
                buy_mult = up
            if down is not None and isfinite(down) and 0.0 < down < 1.0:
                sell_mult = down
            if buy_mult is not None or sell_mult is not None:
                price_limit_mode = "mark_multiplier"

    delist_cutoff_ms = _parse_valid_future_epoch_ms(row.get("deliveryDate"))
    return ContractOpenRule(
        exchange="binance",
        market_type=market_type.value,
        raw_symbol=raw_symbol,
        status=status,
        trading=trading,
        buy_allowed=trading,
        sell_allowed=trading,
        source="Binance futures exchangeInfo",
        observed_at_ms=now_ms,
        buy_open_blocked=buy_open_blocked,
        sell_open_blocked=sell_open_blocked,
        force_reduce_only=force_reduce_only,
        open_block_reason_code=open_block_code,
        open_block_reason=open_block_reason,
        delist_cutoff_ms=delist_cutoff_ms,
        price_limit_mode=price_limit_mode,
        buy_mult=buy_mult,
        sell_mult=sell_mult,
        restrictions=tuple(restrictions_list),
    )


def parse_bybit_open_rule(
    row: dict[str, Any],
    *,
    market_type: MarketType,
    now_ms: int,
    allow_non_perpetual: bool = False,
) -> ContractOpenRule | None:
    raw_symbol = str(row.get("symbol", "")).strip().upper()
    if market_type == MarketType.FUTURE and not allow_non_perpetual:
        contract_type = str(row.get("contractType", "")).strip()
        if contract_type and contract_type != "LinearPerpetual":
            return None
    status = str(row.get("status", "UNKNOWN"))
    trading = status == "Trading"
    restrictions_list: list[str] = [] if trading else [f"公开状态为 {status}"]
    is_premarket = row.get("isPreListing") is True
    if is_premarket:
        restrictions_list.append("公开元数据标记为 Pre-Market")
    if market_type == MarketType.SPOT and str(row.get("stTag", "")).strip() == "1":
        restrictions_list.append("Bybit stTag=1（ST 风险提示标的）")

    delist_cutoff_ms: int | None = None
    price_limit_mode = ""
    limit_x: float | None = None
    limit_y: float | None = None
    max_leverage: int | None = None
    if market_type == MarketType.FUTURE:
        contract_type = str(row.get("contractType", "")).strip()
        if not contract_type or contract_type == "LinearPerpetual":
            delist_cutoff_ms = _parse_valid_future_epoch_ms(row.get("deliveryTime"))
        lev_filter = row.get("leverageFilter")
        if isinstance(lev_filter, dict):
            max_leverage = _parse_max_leverage(lev_filter.get("maxLeverage"))
    risk_params = row.get("riskParameters")
    if isinstance(risk_params, dict):
        x = parse_float(risk_params.get("priceLimitRatioX"))
        y = parse_float(risk_params.get("priceLimitRatioY"))
        if (
            x is not None
            and y is not None
            and isfinite(x)
            and isfinite(y)
            and 0.0 < x <= y < 5.0
        ):
            price_limit_mode = "bybit_spot_xy" if market_type == MarketType.SPOT else "bybit_xy"
            limit_x = x
            limit_y = y

    return ContractOpenRule(
        exchange="bybit",
        market_type=market_type.value,
        raw_symbol=raw_symbol,
        status=status,
        trading=trading,
        buy_allowed=trading,
        sell_allowed=trading,
        source="Bybit instruments-info",
        observed_at_ms=now_ms,
        delist_cutoff_ms=delist_cutoff_ms,
        is_premarket=is_premarket,
        price_limit_mode=price_limit_mode,
        limit_x=limit_x,
        limit_y=limit_y,
        max_leverage=max_leverage,
        restrictions=tuple(restrictions_list),
    )


def parse_okx_open_rule(
    row: dict[str, Any],
    *,
    market_type: MarketType,
    now_ms: int,
    oi_usd: float | None = None,
) -> ContractOpenRule:
    raw_symbol = str(row.get("instId", "")).strip().upper()
    status = str(row.get("state", "UNKNOWN"))
    trading = status == "live"
    restrictions_list: list[str] = [] if trading else [f"公开状态为 {status}"]
    is_premarket = str(row.get("ruleType", "")).strip().lower() == "pre_market"
    if is_premarket:
        restrictions_list.append(
            "OKX ruleType=pre_market（盘前交易）"
            if market_type == MarketType.SPOT
            else "OKX ruleType=pre_market（盘前合约）"
        )

    delist_cutoff_ms = (
        _parse_valid_future_epoch_ms(row.get("expTime"))
        if market_type == MarketType.FUTURE
        else None
    )
    max_oi_usd: float | None = None
    oi_ratio_pct: float | None = None
    price_limit_mode = ""
    buy_mult: float | None = None
    sell_mult: float | None = None
    max_leverage: int | None = None
    if market_type == MarketType.FUTURE:
        max_leverage = _parse_max_leverage(row.get("lever"))
        raw_max_oi = parse_float(row.get("maxPlatOILmt"))
        if raw_max_oi is not None and isfinite(raw_max_oi) and raw_max_oi > 0:
            max_oi_usd = raw_max_oi
            if oi_usd is not None and isfinite(oi_usd) and oi_usd >= 0:
                oi_ratio_pct = (oi_usd / max_oi_usd) * 100.0
        init_pct = parse_float(row.get("initPxLmtPct"))
        if init_pct is not None and isfinite(init_pct) and 0.0 < init_pct < 1.0:
            price_limit_mode = "okx_approx"
            buy_mult = 1.0 + init_pct
            sell_mult = 1.0 - init_pct

    return ContractOpenRule(
        exchange="okx",
        market_type=market_type.value,
        raw_symbol=raw_symbol,
        status=status,
        trading=trading,
        buy_allowed=trading,
        sell_allowed=trading,
        source="OKX public instruments",
        observed_at_ms=now_ms,
        delist_cutoff_ms=delist_cutoff_ms,
        is_premarket=is_premarket,
        price_limit_mode=price_limit_mode,
        buy_mult=buy_mult,
        sell_mult=sell_mult,
        oi_ratio_pct=oi_ratio_pct,
        max_platform_oi_usd=max_oi_usd,
        max_leverage=max_leverage,
        restrictions=tuple(restrictions_list),
    )


def parse_bitget_open_rule(
    row: dict[str, Any],
    *,
    market_type: MarketType,
    now_ms: int,
) -> ContractOpenRule:
    raw_symbol = str(row.get("symbol", "")).strip().upper()
    if market_type == MarketType.SPOT:
        status = str(row.get("status", "unknown"))
        trading = status == "online"
        restrictions = () if trading else (f"公开状态为 {status}",)
        return ContractOpenRule(
            exchange="bitget",
            market_type=market_type.value,
            raw_symbol=raw_symbol,
            status=status,
            trading=trading,
            buy_allowed=trading,
            sell_allowed=trading,
            source="Bitget spot symbols",
            observed_at_ms=now_ms,
            restrictions=restrictions,
        )

    status = str(row.get("symbolStatus", "unknown"))
    trading = status in {"normal", "limit_open"}
    buy_open_blocked = False
    sell_open_blocked = False
    force_reduce_only = False
    open_block_code = ""
    open_block_reason = ""
    restrictions_list: list[str] = []

    if status == "limit_open":
        buy_open_blocked = True
        sell_open_blocked = True
        force_reduce_only = True
        open_block_code = CODE_FORCE_REDUCE_ONLY
        open_block_reason = "Bitget symbolStatus=limit_open：禁止开新仓，仅允许平仓"
        restrictions_list.append(open_block_reason)
    elif status != "normal":
        restrictions_list.append(f"公开状态为 {status}")

    open_cutoff_ms = _parse_valid_future_epoch_ms(row.get("limitOpenTime"))
    delist_cutoff_ms = _parse_valid_future_epoch_ms(row.get("offTime"))

    buy_r = parse_float(row.get("buyLimitPriceRatio"))
    sell_r = parse_float(row.get("sellLimitPriceRatio"))
    price_limit_mode = ""
    buy_mult: float | None = None
    sell_mult: float | None = None
    if buy_r is not None and isfinite(buy_r) and 0.0 < buy_r < 5.0:
        buy_mult = 1.0 + buy_r
    if sell_r is not None and isfinite(sell_r) and 0.0 < sell_r < 1.0:
        sell_mult = 1.0 - sell_r
    if buy_mult is not None or sell_mult is not None:
        price_limit_mode = "mark_multiplier"

    return ContractOpenRule(
        exchange="bitget",
        market_type=market_type.value,
        raw_symbol=raw_symbol,
        status=status,
        trading=trading,
        buy_allowed=trading,
        sell_allowed=trading,
        source="Bitget futures contracts",
        observed_at_ms=now_ms,
        buy_open_blocked=buy_open_blocked,
        sell_open_blocked=sell_open_blocked,
        force_reduce_only=force_reduce_only,
        open_block_reason_code=open_block_code,
        open_block_reason=open_block_reason,
        open_cutoff_ms=open_cutoff_ms,
        delist_cutoff_ms=delist_cutoff_ms,
        price_limit_mode=price_limit_mode,
        buy_mult=buy_mult,
        sell_mult=sell_mult,
        max_leverage=_parse_max_leverage(row.get("maxLever")),
        restrictions=tuple(restrictions_list),
    )


def parse_gate_open_rule(
    row: dict[str, Any],
    *,
    market_type: MarketType,
    now_ms: int,
) -> ContractOpenRule:
    if market_type == MarketType.SPOT:
        raw_symbol = str(row.get("id", "")).strip().upper()
        status = str(row.get("trade_status", "unknown"))
        buy_allowed = status in {"tradable", "buyable"}
        sell_allowed = status in {"tradable", "sellable"}
        restrictions_list: list[str] = []
        if not buy_allowed:
            restrictions_list.append(f"{status} 不允许普通买入")
        if not sell_allowed:
            restrictions_list.append(f"{status} 不允许普通卖出")
        return ContractOpenRule(
            exchange="gate",
            market_type=market_type.value,
            raw_symbol=raw_symbol,
            status=status,
            trading=buy_allowed or sell_allowed,
            buy_allowed=buy_allowed,
            sell_allowed=sell_allowed,
            source="Gate spot currency_pairs",
            observed_at_ms=now_ms,
            restrictions=tuple(restrictions_list),
        )

    raw_symbol = str(row.get("name", "")).strip().upper()
    status = str(row.get("status", "unknown"))
    in_delisting = row.get("in_delisting") is True
    # 严禁将静态风控特性配置位 enable_circuit_breaker 误判为停盘/熔断中
    trading = status == "trading"
    buy_open_blocked = False
    sell_open_blocked = False
    force_reduce_only = False
    open_block_code = ""
    open_block_reason = ""
    restrictions_list = []

    if not trading:
        restrictions_list.append(f"公开状态为 {status}，delisting={in_delisting}")
    elif in_delisting:
        # 下架过渡期：禁止开新仓，但保留 reduce_only 平仓可用
        buy_open_blocked = True
        sell_open_blocked = True
        force_reduce_only = True
        open_block_code = CODE_DELISTING_OPEN_CUTOFF
        open_block_reason = "Gate in_delisting=true：合约进入下架过渡期，禁止开新仓，仅允许减仓平仓"
        restrictions_list.append(open_block_reason)

    is_premarket = row.get("is_pre_market") is True
    if is_premarket:
        restrictions_list.append("Gate is_pre_market=true（盘前合约）")

    dev = parse_float(row.get("order_price_deviate"))
    price_limit_mode = ""
    buy_mult: float | None = None
    sell_mult: float | None = None
    if dev is not None and isfinite(dev) and 0.0 < dev < 1.0:
        price_limit_mode = "mark_multiplier"
        buy_mult = 1.0 + dev
        sell_mult = 1.0 - dev

    return ContractOpenRule(
        exchange="gate",
        market_type=market_type.value,
        raw_symbol=raw_symbol,
        status=status,
        trading=trading,
        buy_allowed=trading,
        sell_allowed=trading,
        source="Gate futures contract",
        observed_at_ms=now_ms,
        buy_open_blocked=buy_open_blocked,
        sell_open_blocked=sell_open_blocked,
        force_reduce_only=force_reduce_only,
        open_block_reason_code=open_block_code,
        open_block_reason=open_block_reason,
        is_premarket=is_premarket,
        price_limit_mode=price_limit_mode,
        buy_mult=buy_mult,
        sell_mult=sell_mult,
        max_leverage=_parse_max_leverage(row.get("leverage_max")),
        restrictions=tuple(restrictions_list),
    )


def parse_lighter_open_rule(
    row: dict[str, Any],
    *,
    exchange: str,
    market_type: MarketType,
    now_ms: int,
) -> ContractOpenRule:
    raw_symbol = str(row.get("symbol", "")).strip().upper()
    status = str(row.get("status", "unknown"))
    frozen = row.get("is_frozen") is True
    config = row.get("market_config") if isinstance(row.get("market_config"), dict) else {}
    force_reduce_only = config.get("force_reduce_only") is True
    trading = status == "active" and not frozen
    restrictions_list: list[str] = []
    if not trading:
        restrictions_list.append(f"公开状态为 {status}，frozen={frozen}")
    open_block_code = ""
    open_block_reason = ""
    if force_reduce_only:
        open_block_code = CODE_FORCE_REDUCE_ONLY
        open_block_reason = "Lighter force_reduce_only=true：仅允许减仓，禁止开新仓"
        restrictions_list.append(open_block_reason)

    delist_cutoff_ms = (
        _parse_valid_future_epoch_ms(row.get("end_timestamp"))
        if market_type == MarketType.FUTURE
        else None
    )
    oi_ratio_pct: float | None = None
    max_leverage: int | None = None
    if market_type == MarketType.FUTURE:
        # Lighter open_interest 与 open_interest_limit 同为 Base Coin 量纲，且无上限返回 2^56 (>=1e15) 哨兵
        oi_base = parse_float(row.get("open_interest"))
        oi_limit_base = parse_float(row.get("open_interest_limit"))
        if (
            oi_base is not None
            and oi_limit_base is not None
            and isfinite(oi_base)
            and isfinite(oi_limit_base)
            and oi_base >= 0.0
            and 0.0 < oi_limit_base < LIGHTER_UNLIMITED_OI_SENTINEL
        ):
            oi_ratio_pct = (oi_base / oi_limit_base) * 100.0
        min_imf = parse_float(row.get("min_initial_margin_fraction"))
        if min_imf is not None and isfinite(min_imf) and min_imf > 0.0:
            max_leverage = _parse_max_leverage(floor((10000.0 + 1e-9) / min_imf))

    ex_low = exchange.strip().lower()
    source = (
        "Robinhood Lighter orderBookDetails"
        if ex_low == "rh-lighter"
        else "Lighter orderBookDetails"
    )
    return ContractOpenRule(
        exchange=ex_low,
        market_type=market_type.value,
        raw_symbol=raw_symbol,
        status=status,
        trading=trading,
        buy_allowed=trading,
        sell_allowed=trading,
        source=source,
        observed_at_ms=now_ms,
        buy_open_blocked=force_reduce_only,
        sell_open_blocked=force_reduce_only,
        force_reduce_only=force_reduce_only,
        open_block_reason_code=open_block_code,
        open_block_reason=open_block_reason,
        delist_cutoff_ms=delist_cutoff_ms,
        oi_ratio_pct=oi_ratio_pct,
        max_leverage=max_leverage,
        restrictions=tuple(restrictions_list),
    )


def parse_hyperliquid_open_rule(
    *,
    raw_symbol: str,
    dex: str | None,
    is_delisted: bool,
    at_oi_cap: bool,
    now_ms: int,
    max_leverage: int | None = None,
) -> ContractOpenRule:
    raw_up = raw_symbol.strip().upper()
    norm_dex = (dex or ("main" if ":" not in raw_up else raw_up.split(":", 1)[0])).strip().lower() or "main"
    trading = not is_delisted
    restrictions_list: list[str] = []
    open_block_code = ""
    open_block_reason = ""
    if is_delisted:
        restrictions_list.append("Hyperliquid 元数据标记 isDelisted=true")
    elif at_oi_cap:
        open_block_code = CODE_OI_CAP_BLOCKED
        open_block_reason = "Hyperliquid perpsAtOpenInterestCap：未平仓量已达平台上限，禁止开新仓"
        restrictions_list.append(open_block_reason)
    return ContractOpenRule(
        exchange="hyperliquid",
        market_type=MarketType.FUTURE.value,
        raw_symbol=raw_up,
        dex=norm_dex,
        status="delisted" if is_delisted else ("oi_cap" if at_oi_cap else "active"),
        trading=trading,
        buy_allowed=trading,
        sell_allowed=trading,
        source="Hyperliquid metaAndAssetCtxs + perpsAtOpenInterestCap",
        observed_at_ms=now_ms,
        buy_open_blocked=bool(at_oi_cap),
        sell_open_blocked=bool(at_oi_cap),
        force_reduce_only=bool(at_oi_cap),
        open_block_reason_code=open_block_code,
        open_block_reason=open_block_reason,
        at_oi_cap=bool(at_oi_cap),
        max_leverage=_parse_max_leverage(max_leverage),
        restrictions=tuple(restrictions_list),
    )


def parse_aster_open_rule(
    row: dict[str, Any],
    *,
    market_type: MarketType,
    now_ms: int,
    max_leverage: int | None = None,
    max_leverage_observed_at_ms: int | None = None,
) -> ContractOpenRule:
    raw_symbol = str(row.get("symbol", "")).strip().upper()
    status = str(row.get("status", "UNKNOWN"))
    trading = status == "TRADING"
    restrictions_list: list[str] = [] if trading else [f"公开状态为 {status}"]
    buy_open_blocked = False
    sell_open_blocked = False
    force_reduce_only = False
    open_block_code = ""
    open_block_reason = ""
    price_limit_mode = ""
    buy_mult: float | None = None
    sell_mult: float | None = None

    if market_type == MarketType.FUTURE:
        filters = row.get("filters")
        for flt in filters if isinstance(filters, list) else ():
            if not isinstance(flt, dict):
                continue
            ftype = str(flt.get("filterType", "")).upper()
            if ftype == "POSITION_RISK_CONTROL":
                side = str(flt.get("positionControlSide", "NONE")).strip().upper()
                if side in {"LONG", "BUY"}:
                    buy_open_blocked = True
                    open_block_code = CODE_DIRECTIONAL_REDUCE_ONLY
                    open_block_reason = "Aster POSITION_RISK_CONTROL(LONG)：禁止开多，仅允许减仓"
                    restrictions_list.append(open_block_reason)
                elif side in {"SHORT", "SELL"}:
                    sell_open_blocked = True
                    open_block_code = CODE_DIRECTIONAL_REDUCE_ONLY
                    open_block_reason = "Aster POSITION_RISK_CONTROL(SHORT)：禁止开空，仅允许减仓"
                    restrictions_list.append(open_block_reason)
                elif side == "BOTH":
                    buy_open_blocked = True
                    sell_open_blocked = True
                    force_reduce_only = True
                    open_block_code = CODE_FORCE_REDUCE_ONLY
                    open_block_reason = "Aster POSITION_RISK_CONTROL(BOTH)：双向禁止开新仓，仅允许减仓"
                    restrictions_list.append(open_block_reason)
            elif ftype == "PERCENT_PRICE":
                # 仅取普通永续 multiplierUp / multiplierDown，忽略杠杆代币专用 ltMultiplier* 与市价 marketTakeBound
                up = parse_float(flt.get("multiplierUp"))
                down = parse_float(flt.get("multiplierDown"))
                if up is not None and isfinite(up) and up > 1.0:
                    buy_mult = up
                if down is not None and isfinite(down) and 0.0 < down < 1.0:
                    sell_mult = down
                if buy_mult is not None or sell_mult is not None:
                    price_limit_mode = "mark_multiplier"

    delist_cutoff_ms = (
        _parse_valid_future_epoch_ms(row.get("deliveryDate"))
        if market_type == MarketType.FUTURE
        else None
    )
    resolved_max_lev = _parse_max_leverage(max_leverage) if market_type == MarketType.FUTURE else None
    resolved_max_lev_ts = (
        max_leverage_observed_at_ms
        if (resolved_max_lev is not None and max_leverage_observed_at_ms is not None)
        else None
    )
    # 注意：不采信 fapi/v1/exchangeInfo 的 requiredMarginPercent 冒充 Tier-1 maxLeverage（如 BTCUSDT 仅 20x）。
    return ContractOpenRule(
        exchange="aster",
        market_type=market_type.value,
        raw_symbol=raw_symbol,
        status=status,
        trading=trading,
        buy_allowed=trading,
        sell_allowed=trading,
        source="Aster futures exchangeInfo" if market_type == MarketType.FUTURE else "Aster spot exchangeInfo",
        observed_at_ms=now_ms,
        buy_open_blocked=buy_open_blocked,
        sell_open_blocked=sell_open_blocked,
        force_reduce_only=force_reduce_only,
        open_block_reason_code=open_block_code,
        open_block_reason=open_block_reason,
        delist_cutoff_ms=delist_cutoff_ms,
        price_limit_mode=price_limit_mode,
        buy_mult=buy_mult,
        sell_mult=sell_mult,
        max_leverage=resolved_max_lev,
        max_leverage_observed_at_ms=resolved_max_lev_ts,
        restrictions=tuple(restrictions_list),
    )


# ---------------------------------------------------------------------------
# 限价公式与余量核算（纯函数，价格空间清晰无双乘）
# ---------------------------------------------------------------------------


def compute_bybit_formula_limits(
    *,
    mark_price: float | None,
    index_price: float | None,
    x: float | None,
    y: float | None,
) -> tuple[float | None, float | None]:
    """Bybit Linear Perpetual 限价带近似公式（外层地板/天花板严格锚定 Index*(1±y)）。"""
    if (
        mark_price is None
        or index_price is None
        or x is None
        or y is None
        or not (isfinite(mark_price) and isfinite(index_price) and isfinite(x) and isfinite(y))
        or mark_price <= 0
        or index_price <= 0
        or x <= 0
        or y < x
    ):
        return None, None
    buy_lmt = min(max(index_price, mark_price + index_price * x), index_price * (1.0 + y))
    sell_floor = index_price * (1.0 - y)
    sell_lmt = max(min(index_price, mark_price - index_price * x), sell_floor)
    return (
        buy_lmt if (isfinite(buy_lmt) and buy_lmt > 0) else None,
        sell_lmt if (isfinite(sell_lmt) and sell_lmt > 0) else None,
    )


def compute_rule_price_limits(
    rule: ContractOpenRule,
    *,
    mark_price: float | None,
    index_price: float | None,
    spot_mid_price: float | None = None,
) -> tuple[float | None, float | None, bool, str]:
    """根据规则槽与同空间 mark/index/spot_mid 价计算理论 (buy_limit, sell_limit, is_exact_formula, source)。"""
    mode = rule.price_limit_mode
    if mode == "bybit_spot_xy":
        x = rule.limit_x
        y = rule.limit_y
        if (
            index_price is None
            or x is None
            or y is None
            or not (isfinite(index_price) and isfinite(x) and isfinite(y))
            or index_price <= 0
            or x <= 0
            or y < x
        ):
            return None, None, False, ""
        # Bybit 现货外层绝对地板/天花板严格锚定 Index*(1±y)，天然容忍 USD/USDT 基差；
        # 落入 [Index*(1-y), Index*(1-x)] 动态风险区则由上层评估强制标 tight 触发权威探针复核。
        buy_ceil = index_price * (1.0 + y)
        sell_floor = index_price * (1.0 - y) if y < 1.0 else None
        return (
            buy_ceil if (isfinite(buy_ceil) and buy_ceil > 0) else None,
            sell_floor if (sell_floor is not None and isfinite(sell_floor) and sell_floor > 0) else None,
            False,
            "Bybit 现货 riskParameters 近似公式",
        )
    if mode == "bybit_xy":
        eff_mark = mark_price if mark_price is not None else spot_mid_price
        buy_lmt, sell_lmt = compute_bybit_formula_limits(
            mark_price=eff_mark,
            index_price=index_price,
            x=rule.limit_x,
            y=rule.limit_y,
        )
        return buy_lmt, sell_lmt, False, "Bybit riskParameters 近似公式"
    if mode in {"mark_multiplier", "okx_approx"}:
        if mark_price is None or not isfinite(mark_price) or mark_price <= 0:
            return None, None, mode == "mark_multiplier", ""
        buy_lmt = (
            mark_price * rule.buy_mult
            if (rule.buy_mult is not None and isfinite(rule.buy_mult) and rule.buy_mult > 0)
            else None
        )
        sell_lmt = (
            mark_price * rule.sell_mult
            if (rule.sell_mult is not None and isfinite(rule.sell_mult) and rule.sell_mult > 0)
            else None
        )
        is_exact = mode == "mark_multiplier"
        src = f"{rule.source} 限价系数" if is_exact else f"{rule.source} initPxLmtPct 近似"
        return buy_lmt, sell_lmt, is_exact, src
    return None, None, False, ""


def _in_bybit_spot_dynamic_risk_zone(
    *,
    rule: ContractOpenRule | None,
    side: Literal["buy", "sell"],
    reference_price: float | None,
    index_price: float | None,
    authoritative: bool,
) -> bool:
    """无权威 live_probe 时，判定价格是否已进入 Bybit 现货动态限价风险区（x*0.8 触发上界，覆盖全部 <Index*(1-x) 区间）。"""
    if (
        authoritative
        or rule is None
        or rule.price_limit_mode != "bybit_spot_xy"
        or rule.limit_x is None
        or reference_price is None
        or index_price is None
        or not (isfinite(rule.limit_x) and isfinite(reference_price) and isfinite(index_price))
        or rule.limit_x <= 0
        or reference_price <= 0
        or index_price <= 0
    ):
        return False
    risk_ratio = rule.limit_x * 0.8
    if side == "sell":
        return reference_price <= index_price * (1.0 - risk_ratio)
    return reference_price >= index_price * (1.0 + risk_ratio)


def compute_price_headroom_pct(
    *,
    side: Literal["buy", "sell"],
    reference_price: float | None,
    limit_price: float | None,
) -> float | None:
    """计算距交易所限价红线的安全余量（%）：正值=尚有缓冲，<=0=已越界撞墙。"""
    if (
        reference_price is None
        or limit_price is None
        or not (isfinite(reference_price) and isfinite(limit_price))
        or reference_price <= 0
        or limit_price <= 0
    ):
        return None
    if side == "buy":
        return (limit_price - reference_price) / reference_price * 100.0
    return (reference_price - limit_price) / reference_price * 100.0


def _effective_premium_pct(
    *,
    premium_pct: float | None,
    mark_price: float | None,
    index_price: float | None,
) -> float | None:
    if premium_pct is not None and isfinite(premium_pct):
        return float(premium_pct)
    if (
        mark_price is not None
        and index_price is not None
        and isfinite(mark_price)
        and isfinite(index_price)
        and index_price > 0
    ):
        return (mark_price - index_price) / index_price * 100.0
    return None


def _fmt_price(value: float | None) -> str:
    if value is None or not isfinite(value):
        return "--"
    if value >= 100:
        return f"{value:.2f}"
    if value >= 1:
        return f"{value:.4f}"
    if value >= 0.01:
        return f"{value:.6f}"
    return f"{value:.7f}"


def evaluate_rule_open_gate(
    *,
    exchange: str,
    market_type: MarketType | str,
    raw_symbol: str,
    side: Literal["buy", "sell"],
    rule: ContractOpenRule | None,
    reference_price: float | None,
    mark_price: float | None = None,
    index_price: float | None = None,
    spot_mid_price: float | None = None,
    live_probe: LivePriceLimitSnapshot | None = None,
    price_multiplier: float = 1.0,
    now_ms: int | None = None,
    block_headroom_pct: float = OPEN_GATE_BLOCK_HEADROOM_PCT,
    approx_block_headroom_pct: float = OPEN_GATE_APPROX_BLOCK_HEADROOM_PCT,
    tight_headroom_pct: float = OPEN_GATE_TIGHT_HEADROOM_PCT,
    premium_pct: float | None = None,
    premium_peak_60m_pct: float | None = None,
    include_volatile_warning: bool = True,
) -> LegOpenGateVerdict:
    """核心纯函数：评估单腿指定方向（buy=开多/买入, sell=开空/卖出）的开仓可行性。

    价格空间契约：
    - `reference_price` / `mark_price` / `index_price` 位于同一价格空间（归一化空间或原始空间）；
    - `live_probe` 来自交易所原始报价接口，计算前会乘以 `price_multiplier`（归一化空间传入 `symbol_alias_price_multiplier`，原始空间传 `1.0`）；
    - 由 `mark_price`/`index_price` 公式算出的限价天然位于同空间，绝不二次缩放。
    """
    ex_low = exchange.strip().lower()
    mt_str = market_type.value if isinstance(market_type, MarketType) else str(market_type).lower()
    raw_up = raw_symbol.strip().upper()
    ts = now_ms if now_ms is not None else _now_ms()
    mult = _safe_price_multiplier(price_multiplier)
    is_spot = mt_str == MarketType.SPOT.value

    # 规则单向超龄守卫（支持历史测试时钟：仅当 ts - observed_at_ms > 600s 视为陈旧）
    effective_rule = rule
    if (
        effective_rule is not None
        and effective_rule.observed_at_ms > 0
        and (ts - effective_rule.observed_at_ms) > OPEN_GATE_RULE_MAX_AGE_MS
    ):
        effective_rule = None

    # 现货腿：校验公开交易/方向开关，跳过合约专属项（单边风控/OI Cap/交割/暴走溢价），但完整执行第 3 步限价保护带
    if is_spot and effective_rule is not None:
        side_allowed = effective_rule.buy_allowed if side == "buy" else effective_rule.sell_allowed
        if not effective_rule.trading or not side_allowed:
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=side,
                state="blocked",
                reason_code=CODE_PUBLIC_RESTRICTED,
                title=f"现货不可{'买入' if side == 'buy' else '卖出'}({effective_rule.status})",
                detail="；".join(effective_rule.restrictions) or f"公开状态 {effective_rule.status} 不允许交易",
                reference_price=reference_price,
                source=effective_rule.source,
            )

    oi_ratio_pct: float | None = None
    if not is_spot:
        # 1. 离散硬禁开：全停 / 单边风控 / 双向仅减仓 / 停开仓时间 / 临近下架 / OI 触顶
        if effective_rule is not None:
            side_allowed = effective_rule.buy_allowed if side == "buy" else effective_rule.sell_allowed
            if not effective_rule.trading or not side_allowed:
                return LegOpenGateVerdict(
                    exchange=ex_low,
                    market_type=mt_str,
                    raw_symbol=raw_up,
                    side=side,
                    state="blocked",
                    reason_code=CODE_PUBLIC_RESTRICTED,
                    title=f"合约非交易态({effective_rule.status})",
                    detail="；".join(effective_rule.restrictions) or f"公开状态为 {effective_rule.status}",
                    reference_price=reference_price,
                    is_reduce_only_only=False,
                    source=effective_rule.source,
                )

            dir_blocked = effective_rule.buy_open_blocked if side == "buy" else effective_rule.sell_open_blocked
            if dir_blocked or effective_rule.force_reduce_only:
                code = effective_rule.open_block_reason_code or (
                    CODE_FORCE_REDUCE_ONLY if effective_rule.force_reduce_only else CODE_DIRECTIONAL_REDUCE_ONLY
                )
                action_zh = "禁开多(仅减仓)" if side == "buy" else "禁开空(仅减仓)"
                if code == CODE_OI_CAP_BLOCKED:
                    title = "平台OI触顶禁开"
                elif code == CODE_DELISTING_OPEN_CUTOFF:
                    title = "下架过渡禁开新仓"
                elif effective_rule.force_reduce_only:
                    title = "仅允许减仓(双向禁开)"
                else:
                    title = action_zh
                return LegOpenGateVerdict(
                    exchange=ex_low,
                    market_type=mt_str,
                    raw_symbol=raw_up,
                    side=side,
                    state="blocked",
                    reason_code=code,
                    title=title,
                    detail=effective_rule.open_block_reason or "交易所公开规则限制该方向新开仓（仅允许 Reduce-Only 平仓）",
                    reference_price=reference_price,
                    is_reduce_only_only=True,
                    source=effective_rule.source,
                )

            # Bitget limitOpenTime 等精确停开仓时间戳
            if effective_rule.open_cutoff_ms is not None:
                remain_ms = effective_rule.open_cutoff_ms - ts
                if remain_ms <= 0:
                    return LegOpenGateVerdict(
                        exchange=ex_low,
                        market_type=mt_str,
                        raw_symbol=raw_up,
                        side=side,
                        state="blocked",
                        reason_code=CODE_DELISTING_OPEN_CUTOFF,
                        title="已过停开仓截止时间",
                        detail=f"交易所已到达停开仓时间（{datetime.fromtimestamp(effective_rule.open_cutoff_ms / 1000, tz=UTC).strftime('%m-%d %H:%M UTC')}），仅允许平仓",
                        reference_price=reference_price,
                        is_reduce_only_only=True,
                        source=effective_rule.source,
                    )

            # 下架/交割倒计时 <= 60m 硬拦
            if effective_rule.delist_cutoff_ms is not None:
                remain_ms = effective_rule.delist_cutoff_ms - ts
                if remain_ms <= OPEN_GATE_DELIST_BLOCK_WINDOW_MS:
                    mins_left = max(0, int(remain_ms // 60_000))
                    return LegOpenGateVerdict(
                        exchange=ex_low,
                        market_type=mt_str,
                        raw_symbol=raw_up,
                        side=side,
                        state="blocked",
                        reason_code=CODE_DELISTING_OPEN_CUTOFF,
                        title=f"临近下架禁开(余 {mins_left}m)",
                        detail=f"合约将于 {mins_left} 分钟内下架/交割，交易所临近截止通常禁开新仓",
                        reference_price=reference_price,
                        is_reduce_only_only=True,
                        source=effective_rule.source,
                    )

        # 2. 平台 OI 上限（权威探针优先，其次规则槽）
        at_oi_cap = (
            live_probe.at_oi_cap
            if (live_probe is not None and live_probe.at_oi_cap is not None)
            else (effective_rule.at_oi_cap if effective_rule is not None else False)
        )
        if at_oi_cap:
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=side,
                state="blocked",
                reason_code=CODE_OI_CAP_BLOCKED,
                title="平台OI触顶禁开",
                detail="平台未平仓量已达硬上限，禁止新开或加仓（仅允许 Reduce-Only 平仓）",
                reference_price=reference_price,
                is_reduce_only_only=True,
                authoritative=bool(live_probe and live_probe.authoritative),
                source=(live_probe.source if live_probe else (effective_rule.source if effective_rule else "")),
            )

        oi_ratio_pct = (
            live_probe.oi_ratio_pct
            if (live_probe is not None and live_probe.oi_ratio_pct is not None)
            else (effective_rule.oi_ratio_pct if effective_rule is not None else None)
        )
        if oi_ratio_pct is not None and isfinite(oi_ratio_pct) and oi_ratio_pct >= OPEN_GATE_OI_BLOCK_RATIO_PCT:
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=side,
                state="blocked",
                reason_code=CODE_OI_CAP_BLOCKED,
                title=f"平台OI触顶({oi_ratio_pct:.1f}%)",
                detail=f"全平台持仓已占公开上限 {oi_ratio_pct:.1f}%（>= {OPEN_GATE_OI_BLOCK_RATIO_PCT:.0f}%），新开仓随时被拒",
                reference_price=reference_price,
                oi_ratio_pct=oi_ratio_pct,
                is_reduce_only_only=True,
                authoritative=bool(live_probe and live_probe.authoritative),
                source=(live_probe.source if live_probe else (effective_rule.source if effective_rule else "")),
            )

    # 3. 限价保护带（权威实时 probe 优先并乘以 price_multiplier，否则用同空间规则公式）
    limit_price: float | None = None
    limit_source = ""
    authoritative = False
    is_exact_limit = False

    if live_probe is not None:
        raw_lim = live_probe.buy_limit if side == "buy" else live_probe.sell_limit
        if raw_lim is not None and isfinite(raw_lim) and raw_lim > 0:
            limit_price = raw_lim * mult
            limit_source = live_probe.source
            authoritative = live_probe.authoritative
            is_exact_limit = True

    if limit_price is None and effective_rule is not None:
        buy_lmt, sell_lmt, is_exact, formula_src = compute_rule_price_limits(
            effective_rule,
            mark_price=mark_price,
            index_price=index_price,
            spot_mid_price=spot_mid_price if spot_mid_price is not None else (reference_price if is_spot else None),
        )
        cand_lim = buy_lmt if side == "buy" else sell_lmt
        if cand_lim is not None and isfinite(cand_lim) and cand_lim > 0:
            limit_price = cand_lim
            limit_source = formula_src
            is_exact_limit = is_exact

    headroom_pct = compute_price_headroom_pct(
        side=side,
        reference_price=reference_price,
        limit_price=limit_price,
    )

    if headroom_pct is not None and limit_price is not None:
        eff_block_th = block_headroom_pct if (authoritative or is_exact_limit) else approx_block_headroom_pct
        lim_label = "buyLmt" if side == "buy" else "sellLmt"
        px_label = "卖一" if side == "buy" else "买一"
        if headroom_pct <= eff_block_th:
            if headroom_pct <= 0.0:
                title = f"盘口已越限价墙({headroom_pct:+.2f}%)"
                detail = (
                    f"{px_label} {_fmt_price(reference_price)} 已越过交易所 {lim_label} {_fmt_price(limit_price)}"
                    f"（余量 {headroom_pct:+.2f}%），吃单将直接触发限价保护拒单"
                )
            else:
                title = f"紧贴限价墙阻断(余量 {headroom_pct:.2f}%)"
                detail = (
                    f"{px_label} {_fmt_price(reference_price)} 距 {lim_label} {_fmt_price(limit_price)}"
                    f" 余量仅 {headroom_pct:.2f}%（<= {eff_block_th:.2f}%），吃单滑点极易触发限价拒单"
                )
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=side,
                state="blocked",
                reason_code=CODE_PRICE_LIMIT_BLOCKED,
                title=title,
                detail=detail,
                reference_price=reference_price,
                limit_price=limit_price,
                headroom_pct=headroom_pct,
                oi_ratio_pct=oi_ratio_pct,
                is_reduce_only_only=False,
                authoritative=authoritative,
                source=limit_source,
            )

        if headroom_pct < tight_headroom_pct:
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=side,
                state="tight",
                reason_code=CODE_PRICE_LIMIT_TIGHT,
                title=f"贴近限价墙(余量 {headroom_pct:.2f}%)",
                detail=(
                    f"{px_label} {_fmt_price(reference_price)} 距 {lim_label} {_fmt_price(limit_price)}"
                    f" 仅剩 {headroom_pct:.2f}% 安全缓冲（< {tight_headroom_pct:.1f}%），注意吃单滑点撞墙风险"
                ),
                reference_price=reference_price,
                limit_price=limit_price,
                headroom_pct=headroom_pct,
                oi_ratio_pct=oi_ratio_pct,
                authoritative=authoritative,
                source=limit_source,
            )

    # Bybit 现货无权威探针且进入动态限价风险区（[Index*(1-y), Index*(1-x*0.8)]）：严禁报绿灯
    if is_spot and _in_bybit_spot_dynamic_risk_zone(
        rule=effective_rule,
        side=side,
        reference_price=reference_price,
        index_price=index_price,
        authoritative=authoritative,
    ):
        px_label = "卖一" if side == "buy" else "买一"
        return LegOpenGateVerdict(
            exchange=ex_low,
            market_type=mt_str,
            raw_symbol=raw_up,
            side=side,
            state="tight",
            reason_code=CODE_PRICE_LIMIT_TIGHT,
            title="进入现货动态限价风险区",
            detail=(
                f"{px_label} {_fmt_price(reference_price)} 已进入 Bybit 现货动态限价风险区"
                f"（外层估算限价 {_fmt_price(limit_price)}），需实时探针核验"
            ),
            reference_price=reference_price,
            limit_price=limit_price,
            headroom_pct=headroom_pct,
            authoritative=False,
            source=limit_source or (effective_rule.source if effective_rule else ""),
        )

    if is_spot:
        return LegOpenGateVerdict(
            exchange=ex_low,
            market_type=mt_str,
            raw_symbol=raw_up,
            side=side,
            state="available",
            reason_code=CODE_PUBLIC_AVAILABLE,
            title="现货公开可交易" if effective_rule is not None else "现货未检出公开限制",
            detail=(
                f"限价余量 {headroom_pct:.2f}%（{limit_source}）"
                if headroom_pct is not None
                else (f"公开状态 {effective_rule.status}" if effective_rule is not None else "未命中现货公开暂停/单边禁用")
            ),
            reference_price=reference_price,
            limit_price=limit_price,
            headroom_pct=headroom_pct,
            authoritative=authoritative,
            source=limit_source or (effective_rule.source if effective_rule else ""),
        )

    # 4. 软预警（紧贴 OI 上限 / 临近停开或下架 / 暴走币动态隐性风控）
    if oi_ratio_pct is not None and isfinite(oi_ratio_pct) and oi_ratio_pct >= OPEN_GATE_OI_TIGHT_RATIO_PCT:
        return LegOpenGateVerdict(
            exchange=ex_low,
            market_type=mt_str,
            raw_symbol=raw_up,
            side=side,
            state="tight",
            reason_code=CODE_OI_CAP_TIGHT,
            title=f"平台OI逼近上限({oi_ratio_pct:.0f}%)",
            detail=f"全平台持仓已占公开上限 {oi_ratio_pct:.1f}%（>= {OPEN_GATE_OI_TIGHT_RATIO_PCT:.0f}%），留意随时限开风险",
            reference_price=reference_price,
            limit_price=limit_price,
            headroom_pct=headroom_pct,
            oi_ratio_pct=oi_ratio_pct,
            authoritative=authoritative,
            source=limit_source or (effective_rule.source if effective_rule else ""),
        )

    if effective_rule is not None:
        if effective_rule.open_cutoff_ms is not None:
            remain_ms = effective_rule.open_cutoff_ms - ts
            if 0 < remain_ms <= OPEN_GATE_DELIST_WARN_WINDOW_MS:
                mins_left = max(1, int(remain_ms // 60_000))
                return LegOpenGateVerdict(
                    exchange=ex_low,
                    market_type=mt_str,
                    raw_symbol=raw_up,
                    side=side,
                    state="tight",
                    reason_code=CODE_DELISTING_UPCOMING,
                    title=f"将停开仓(余 {mins_left}m)",
                    detail=f"合约将于 {mins_left} 分钟后进入停开仓限制，注意及时控制持仓",
                    reference_price=reference_price,
                    limit_price=limit_price,
                    headroom_pct=headroom_pct,
                    oi_ratio_pct=oi_ratio_pct,
                    authoritative=authoritative,
                    source=effective_rule.source,
                )
        if effective_rule.delist_cutoff_ms is not None:
            remain_ms = effective_rule.delist_cutoff_ms - ts
            if OPEN_GATE_DELIST_BLOCK_WINDOW_MS < remain_ms <= OPEN_GATE_DELIST_WARN_WINDOW_MS:
                hrs_left = remain_ms / 3_600_000.0
                return LegOpenGateVerdict(
                    exchange=ex_low,
                    market_type=mt_str,
                    raw_symbol=raw_up,
                    side=side,
                    state="tight",
                    reason_code=CODE_DELISTING_UPCOMING,
                    title=f"24h内下架(余 {hrs_left:.1f}h)",
                    detail=f"合约公开交割/下架时间距今约 {hrs_left:.1f} 小时，临近前 1 小时将自动转禁开",
                    reference_price=reference_price,
                    limit_price=limit_price,
                    headroom_pct=headroom_pct,
                    oi_ratio_pct=oi_ratio_pct,
                    authoritative=authoritative,
                    source=effective_rule.source,
                )

    if include_volatile_warning:
        eff_prem = _effective_premium_pct(
            premium_pct=premium_pct,
            mark_price=mark_price,
            index_price=index_price,
        )
        peak_abs = abs(premium_peak_60m_pct) if (premium_peak_60m_pct is not None and isfinite(premium_peak_60m_pct)) else 0.0
        cur_abs = abs(eff_prem) if eff_prem is not None else 0.0
        if cur_abs >= VOLATILE_PREMIUM_WARN_PCT or peak_abs >= VOLATILE_PEAK_60M_WARN_PCT:
            prem_desc = f"当前溢价 {eff_prem:+.2f}%" if eff_prem is not None else f"60m 峰值 {peak_abs:.2f}%"
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=side,
                state="tight",
                reason_code=CODE_VOLATILE_DYNAMIC_RISK,
                title=f"深溢价易触发动态风控({eff_prem:+.1f}%)" if eff_prem is not None else "暴走币易触发动态风控",
                detail=f"{prem_desc}，剧烈波动期间交易所可能秒级下发动态限开（如 -4518）或瞬时收窄限价带，建卡前务必确认盘口",
                reference_price=reference_price,
                limit_price=limit_price,
                headroom_pct=headroom_pct,
                oi_ratio_pct=oi_ratio_pct,
                authoritative=authoritative,
                source=limit_source or (effective_rule.source if effective_rule else ""),
            )

    return LegOpenGateVerdict(
        exchange=ex_low,
        market_type=mt_str,
        raw_symbol=raw_up,
        side=side,
        state="available",
        reason_code=CODE_PUBLIC_AVAILABLE,
        title="公开可开",
        detail=(
            f"限价余量 {headroom_pct:.2f}%（{limit_source}）"
            if headroom_pct is not None
            else (f"公开状态 {effective_rule.status}" if effective_rule is not None else "未检出公开开仓限制")
        ),
        reference_price=reference_price,
        limit_price=limit_price,
        headroom_pct=headroom_pct,
        oi_ratio_pct=oi_ratio_pct,
        authoritative=authoritative,
        source=limit_source or (effective_rule.source if effective_rule else ""),
    )


def evaluate_rule_close_gate(
    *,
    exchange: str,
    market_type: MarketType | str,
    raw_symbol: str,
    close_side: Literal["buy", "sell"] | None = None,
    side: Literal["buy", "sell"] | None = None,
    rule: ContractOpenRule | None,
    reference_price: float | None,
    mark_price: float | None = None,
    index_price: float | None = None,
    spot_mid_price: float | None = None,
    live_probe: LivePriceLimitSnapshot | None = None,
    price_multiplier: float = 1.0,
    now_ms: int | None = None,
    block_headroom_pct: float = OPEN_GATE_BLOCK_HEADROOM_PCT,
    approx_block_headroom_pct: float = OPEN_GATE_APPROX_BLOCK_HEADROOM_PCT,
    tight_headroom_pct: float = OPEN_GATE_TIGHT_HEADROOM_PCT,
    soft_contract_price_limit: bool = False,
) -> LegOpenGateVerdict:
    """核心纯函数：评估平仓方向可执行性（完全忽略仅减仓/开仓风控/OI Cap/下架60m停开窗/暴走溢价）。

    - 平多：`close_side="sell"`，`reference_price=bid1` 对比 `sellLmt`；
    - 平空：`close_side="buy"`，`reference_price=ask1` 对比 `buyLmt`；
    - `soft_contract_price_limit=True` 时，合约腿仅在 `headroom <= 0.0%` 给出软预警，绝不置 blocked。
    """
    resolved_side = close_side or side
    if resolved_side not in ("buy", "sell"):
        raise TypeError("evaluate_rule_close_gate() requires 'close_side' or 'side' ('buy' | 'sell')")
    close_side = resolved_side
    ex_low = exchange.strip().lower()
    mt_str = market_type.value if isinstance(market_type, MarketType) else str(market_type).lower()
    raw_up = raw_symbol.strip().upper()
    ts = now_ms if now_ms is not None else _now_ms()
    mult = _safe_price_multiplier(price_multiplier)
    is_spot = mt_str == MarketType.SPOT.value

    effective_rule = rule
    if (
        effective_rule is not None
        and effective_rule.observed_at_ms > 0
        and (ts - effective_rule.observed_at_ms) > OPEN_GATE_RULE_MAX_AGE_MS
    ):
        effective_rule = None

    if effective_rule is not None:
        side_allowed = effective_rule.buy_allowed if close_side == "buy" else effective_rule.sell_allowed
        if not effective_rule.trading or not side_allowed:
            action_zh = "买入平仓" if close_side == "buy" else "卖出平仓"
            if is_spot or not soft_contract_price_limit:
                return LegOpenGateVerdict(
                    exchange=ex_low,
                    market_type=mt_str,
                    raw_symbol=raw_up,
                    side=close_side,
                    state="blocked",
                    reason_code=CODE_PUBLIC_RESTRICTED,
                    title=f"{'现货' if is_spot else '合约'}不可{action_zh}({effective_rule.status})",
                    detail="；".join(effective_rule.restrictions) or f"公开状态 {effective_rule.status} 不允许{action_zh}",
                    reference_price=reference_price,
                    source=effective_rule.source,
                )

    limit_price: float | None = None
    limit_source = ""
    authoritative = False
    is_exact_limit = False

    if live_probe is not None:
        raw_lim = live_probe.buy_limit if close_side == "buy" else live_probe.sell_limit
        if raw_lim is not None and isfinite(raw_lim) and raw_lim > 0:
            limit_price = raw_lim * mult
            limit_source = live_probe.source
            authoritative = live_probe.authoritative
            is_exact_limit = True

    if limit_price is None and effective_rule is not None:
        buy_lmt, sell_lmt, is_exact, formula_src = compute_rule_price_limits(
            effective_rule,
            mark_price=mark_price,
            index_price=index_price,
            spot_mid_price=spot_mid_price if spot_mid_price is not None else (reference_price if is_spot else None),
        )
        cand_lim = buy_lmt if close_side == "buy" else sell_lmt
        if cand_lim is not None and isfinite(cand_lim) and cand_lim > 0:
            limit_price = cand_lim
            limit_source = formula_src
            is_exact_limit = is_exact

    headroom_pct = compute_price_headroom_pct(
        side=close_side,
        reference_price=reference_price,
        limit_price=limit_price,
    )

    lim_label = "最高买价 buyLmt" if close_side == "buy" else "最低卖价 sellLmt"
    px_label = "卖一" if close_side == "buy" else "买一"
    exit_action = "买回" if close_side == "buy" else "卖出"

    if not is_spot and soft_contract_price_limit:
        if headroom_pct is not None and limit_price is not None and headroom_pct <= OPEN_GATE_HARD_BREACH_HEADROOM_PCT:
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=close_side,
                state="tight",
                reason_code=CODE_CONTRACT_EXIT_PRICE_LIMIT_WARN,
                title=f"合约平仓退路越限价({headroom_pct:+.2f}%)",
                detail=(
                    f"当前价无法立即平仓，需待回归限价内（{px_label} {_fmt_price(reference_price)}"
                    f" vs {lim_label} {_fmt_price(limit_price)}，余量 {headroom_pct:+.2f}%）"
                ),
                reference_price=reference_price,
                limit_price=limit_price,
                headroom_pct=headroom_pct,
                authoritative=authoritative,
                source=limit_source,
            )
        return LegOpenGateVerdict(
            exchange=ex_low,
            market_type=mt_str,
            raw_symbol=raw_up,
            side=close_side,
            state="available",
            reason_code=CODE_PUBLIC_AVAILABLE,
            title="合约平仓退路正常",
            detail=(
                f"平仓限价余量 {headroom_pct:.2f}%（{limit_source}）"
                if headroom_pct is not None
                else "未检出合约平仓限价阻断"
            ),
            reference_price=reference_price,
            limit_price=limit_price,
            headroom_pct=headroom_pct,
            authoritative=authoritative,
            source=limit_source or (effective_rule.source if effective_rule else ""),
        )

    block_code = CODE_SPOT_EXIT_PRICE_LIMIT_BLOCKED if is_spot else CODE_PRICE_LIMIT_BLOCKED
    tight_code = CODE_SPOT_EXIT_PRICE_LIMIT_TIGHT if is_spot else CODE_PRICE_LIMIT_TIGHT
    prefix_zh = f"现货{exit_action}" if is_spot else f"平仓{exit_action}"

    if headroom_pct is not None and limit_price is not None:
        eff_block_th = block_headroom_pct if (authoritative or is_exact_limit) else approx_block_headroom_pct
        if headroom_pct <= eff_block_th:
            if headroom_pct <= 0.0:
                title = f"{prefix_zh}已越限价墙({headroom_pct:+.2f}%)"
                detail = (
                    f"{px_label} {_fmt_price(reference_price)} 已越过交易所 {lim_label} {_fmt_price(limit_price)}"
                    f"（余量 {headroom_pct:+.2f}%），平仓吃单将被直接拒单/撤单"
                )
            else:
                title = f"{prefix_zh}紧贴限价墙(余量 {headroom_pct:.2f}%)"
                detail = (
                    f"{px_label} {_fmt_price(reference_price)} 距 {lim_label} {_fmt_price(limit_price)}"
                    f" 余量仅 {headroom_pct:.2f}%（<= {eff_block_th:.2f}%），平仓退路极易被限价保护卡死"
                )
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=close_side,
                state="blocked",
                reason_code=block_code,
                title=title,
                detail=detail,
                reference_price=reference_price,
                limit_price=limit_price,
                headroom_pct=headroom_pct,
                authoritative=authoritative,
                source=limit_source,
            )

        if headroom_pct < tight_headroom_pct:
            return LegOpenGateVerdict(
                exchange=ex_low,
                market_type=mt_str,
                raw_symbol=raw_up,
                side=close_side,
                state="tight",
                reason_code=tight_code,
                title=f"{prefix_zh}贴近限价墙(余量 {headroom_pct:.2f}%)",
                detail=(
                    f"{px_label} {_fmt_price(reference_price)} 距 {lim_label} {_fmt_price(limit_price)}"
                    f" 仅剩 {headroom_pct:.2f}% 安全缓冲（< {tight_headroom_pct:.1f}%），注意平仓退路撞墙风险"
                ),
                reference_price=reference_price,
                limit_price=limit_price,
                headroom_pct=headroom_pct,
                authoritative=authoritative,
                source=limit_source,
            )

    if is_spot and _in_bybit_spot_dynamic_risk_zone(
        rule=effective_rule,
        side=close_side,
        reference_price=reference_price,
        index_price=index_price,
        authoritative=authoritative,
    ):
        return LegOpenGateVerdict(
            exchange=ex_low,
            market_type=mt_str,
            raw_symbol=raw_up,
            side=close_side,
            state="tight",
            reason_code=CODE_SPOT_EXIT_PRICE_LIMIT_TIGHT,
            title=f"{prefix_zh}进入动态限价风险区",
            detail=(
                f"{px_label} {_fmt_price(reference_price)} 已进入 Bybit 现货动态限价风险区"
                f"（外层估算限价 {_fmt_price(limit_price)}），需实时探针核验"
            ),
            reference_price=reference_price,
            limit_price=limit_price,
            headroom_pct=headroom_pct,
            authoritative=False,
            source=limit_source or (effective_rule.source if effective_rule else ""),
        )

    return LegOpenGateVerdict(
        exchange=ex_low,
        market_type=mt_str,
        raw_symbol=raw_up,
        side=close_side,
        state="available",
        reason_code=CODE_PUBLIC_AVAILABLE,
        title=f"{prefix_zh}退路正常",
        detail=(
            f"平仓限价余量 {headroom_pct:.2f}%（{limit_source}）"
            if headroom_pct is not None
            else (f"公开状态 {effective_rule.status}" if effective_rule is not None else "未检出平仓退路限制")
        ),
        reference_price=reference_price,
        limit_price=limit_price,
        headroom_pct=headroom_pct,
        authoritative=authoritative,
        source=limit_source or (effective_rule.source if effective_rule else ""),
    )


def _attach_spot_exit_liquidity(
    verdict: LegOpenGateVerdict,
    levels: Sequence[tuple[float, float]] | None,
    *,
    band_pct: float = SPOT_EXIT_NEAR_LIQUIDITY_BAND_PCT,
    min_compliant_depth_usdt: float = SPOT_EXIT_NEAR_LIQUIDITY_MIN_USDT,
) -> LegOpenGateVerdict:
    """将合规盘口深度叠加至现货退路判定，并执行近端 2% 贴墙防钓鱼单误杀规则。"""
    if (
        verdict.market_type != MarketType.SPOT.value
        or not levels
        or verdict.limit_price is None
        or not isfinite(verdict.limit_price)
        or verdict.limit_price <= 0
    ):
        return verdict
    book_side: Literal["bid", "ask"] = "bid" if verdict.side == "sell" else "ask"
    liq = evaluate_compliant_liquidity(
        levels,
        side=book_side,
        limit_price=verdict.limit_price,
        band_pct=band_pct,
    )
    if liq is None:
        return verdict
    enriched = replace(
        verdict,
        compliant_depth_usdt=liq.compliant_depth_usdt,
        compliant_base_qty=liq.compliant_base_qty,
        near_raw_depth_usdt=liq.near_raw_depth_usdt,
        near_compliant_depth_usdt=liq.near_compliant_depth_usdt,
        blocked_levels_count=liq.blocked_levels_count,
        total_levels_count=liq.total_levels_count,
        levels_preview=liq.preview_dicts(),
    )
    # P1-1 防远端钓鱼单误杀：仅同时满足贴墙(<2%)、近端原始深度>=200U、近端合规深度<200U 时升级硬阻断
    if (
        enriched.state != "blocked"
        and enriched.headroom_pct is not None
        and enriched.headroom_pct < OPEN_GATE_TIGHT_HEADROOM_PCT
        and liq.near_raw_depth_usdt >= min_compliant_depth_usdt
        and liq.near_compliant_depth_usdt < min_compliant_depth_usdt
    ):
        book_zh = "买盘" if book_side == "bid" else "卖盘"
        return replace(
            enriched,
            state="blocked",
            reason_code=CODE_SPOT_EXIT_LIQUIDITY_BLOCKED,
            title=f"现货平仓合规{book_zh}不足(${liq.near_compliant_depth_usdt:.0f})",
            detail=(
                f"近端 {liq.band_pct:.1f}% 原始{book_zh} ${liq.near_raw_depth_usdt:.0f}，"
                f"剔除限价 {_fmt_price(liq.limit_price)} 外不可成交档位后仅剩合规深度 "
                f"${liq.near_compliant_depth_usdt:.0f}（< ${min_compliant_depth_usdt:.0f}，"
                f"{liq.blocked_levels_count}/{liq.total_levels_count} 档被限价拦截）"
            ),
        )
    return enriched


class ExchangeOpenGateIndex:
    """全市场轻量开仓门禁索引 + 5s LRU 单币权威限价探针。

    不持有 adapters 引用；HTTP 探针复用共享 httpx.AsyncClient（若内部自建则由 aclose() 释放）。
    """

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        max_rules: int = OPEN_GATE_MAX_RULES,
        probe_ttl_seconds: float = OPEN_GATE_PROBE_TTL_SECONDS,
        probe_max_entries: int = OPEN_GATE_PROBE_MAX_ENTRIES,
        probe_timeout_seconds: float = OPEN_GATE_PROBE_TIMEOUT_SECONDS,
    ) -> None:
        self._client = http_client
        self._owns_client = False
        self._max_rules = max(256, int(max_rules))
        self._probe_ttl_seconds = max(0.5, float(probe_ttl_seconds))
        self._probe_max_entries = max(32, int(probe_max_entries))
        self._probe_timeout_seconds = max(0.3, float(probe_timeout_seconds))
        self._rules: OrderedDict[tuple[str, str, str], ContractOpenRule] = OrderedDict()
        self._probe_cache: OrderedDict[tuple[str, str, str], tuple[float, LivePriceLimitSnapshot]] = OrderedDict()
        self._probe_inflight: dict[tuple[str, str, str], asyncio.Task[LivePriceLimitSnapshot | None]] = {}
        self._probe_lock = asyncio.Lock()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._probe_timeout_seconds, connect=min(1.0, self._probe_timeout_seconds)),
                headers=DEFAULT_HEADERS,
                follow_redirects=True,
                limits=DEFAULT_LIMITS,
                http2=False,
                trust_env=True,
            )
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        inflight = list(self._probe_inflight.values())
        self._probe_inflight.clear()
        for task in inflight:
            if not task.done():
                task.cancel()
        if self._owns_client and self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
            self._owns_client = False

    def upsert_rules(self, rules: Iterable[ContractOpenRule]) -> int:
        count = 0
        for rule in rules:
            if rule.exchange.lower() not in SUPPORTED_OPEN_GATE_EXCHANGES:
                continue
            key = _rule_key(rule.exchange, rule.market_type, rule.raw_symbol, dex=rule.dex)
            self._rules[key] = rule
            self._rules.move_to_end(key)
            count += 1
        while len(self._rules) > self._max_rules:
            self._rules.popitem(last=False)
        return count

    def sync_from_adapters(self, adapters: Iterable[Any]) -> int:
        """O(N) 轻量同步各适配器最新 `_open_rules` 快照，绝不持有适配器引用。"""
        synced = 0
        for adapter in adapters:
            ex_name = str(getattr(adapter, "name", "") or "").strip().lower()
            if ex_name not in SUPPORTED_OPEN_GATE_EXCHANGES:
                continue
            snapshot = getattr(adapter, "_open_rules", None)
            if isinstance(snapshot, dict) and snapshot:
                synced += self.upsert_rules(snapshot.values())
        return synced

    def get_rule(
        self,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None,
        *,
        dex: str | None = None,
    ) -> ContractOpenRule | None:
        ex_low = exchange.strip().lower()
        if ex_low not in SUPPORTED_OPEN_GATE_EXCHANGES or not raw_symbol:
            return None
        key = _rule_key(ex_low, market_type, raw_symbol, dex=dex)
        return self._rules.get(key)

    def get_cached_delist_cutoff_ms(
        self,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None,
        *,
        dex: str | None = None,
        now: datetime | None = None,
        max_age_ms: int = OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS,
    ) -> tuple[int | None, str]:
        """只读复用已缓存规则中的合约下架/停开仓截止时间戳（毫秒），零额外 REST 请求。"""
        ex_low = _normalize_leverage_exchange(exchange)
        if ex_low not in SUPPORTED_OPEN_GATE_EXCHANGES or not isinstance(raw_symbol, str) or not raw_symbol.strip():
            return None, ""
        rule = self.get_rule(ex_low, market_type, raw_symbol, dex=dex)
        if rule is None:
            return None, ""
        ts = _now_ms(now)
        if rule.observed_at_ms > 0 and (ts - rule.observed_at_ms) > max_age_ms:
            return None, ""
        cutoffs = [
            c
            for c in (rule.delist_cutoff_ms, rule.open_cutoff_ms)
            if isinstance(c, int) and not isinstance(c, bool) and c > 0
        ]
        if not cutoffs:
            return None, ""
        return min(cutoffs), rule.source or f"{ex_low} open_gate"

    def get_max_leverage(
        self,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None,
        *,
        dex: str | None = None,
        max_age_ms: int = OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS,
        now: datetime | None = None,
    ) -> int | None:
        """读取合约单标的真实最大杠杆（自动归一 gc-*/hl 别名与 HL 子 DEX，现货恒返回 None）。"""
        ex_low = _normalize_leverage_exchange(exchange)
        mt_str = market_type.value if isinstance(market_type, MarketType) else str(market_type).lower()
        if mt_str != MarketType.FUTURE.value or not isinstance(raw_symbol, str) or not raw_symbol.strip():
            return None
        rule = self.get_rule(ex_low, MarketType.FUTURE, raw_symbol, dex=dex)
        if rule is None or rule.max_leverage is None:
            return None
        obs_ms = (
            rule.max_leverage_observed_at_ms
            if rule.max_leverage_observed_at_ms is not None
            else rule.observed_at_ms
        )
        ts = _now_ms(now)
        if obs_ms > 0 and (ts - obs_ms) > max_age_ms:
            return None
        return rule.max_leverage

    def resolve_route_max_leverage(
        self,
        *,
        buy_exchange: str,
        buy_market_type: MarketType | str,
        buy_raw_symbol: str | None,
        sell_exchange: str,
        sell_market_type: MarketType | str,
        sell_raw_symbol: str | None,
        buy_dex: str | None = None,
        sell_dex: str | None = None,
        max_age_ms: int = OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS,
        now: datetime | None = None,
    ) -> RouteMaxLeverage:
        b_ex = _normalize_leverage_exchange(buy_exchange)
        s_ex = _normalize_leverage_exchange(sell_exchange)
        b_raw = _canonical_rule_raw(b_ex, buy_raw_symbol or "", buy_dex) if buy_raw_symbol else ""
        s_raw = _canonical_rule_raw(s_ex, sell_raw_symbol or "", sell_dex) if sell_raw_symbol else ""
        return RouteMaxLeverage(
            buy_exchange=b_ex,
            buy_raw_symbol=b_raw,
            buy_max_leverage=self.get_max_leverage(
                b_ex, buy_market_type, buy_raw_symbol, dex=buy_dex, max_age_ms=max_age_ms, now=now,
            ),
            sell_exchange=s_ex,
            sell_raw_symbol=s_raw,
            sell_max_leverage=self.get_max_leverage(
                s_ex, sell_market_type, sell_raw_symbol, dex=sell_dex, max_age_ms=max_age_ms, now=now,
            ),
        )

    def resolve_opportunity_max_leverage(
        self,
        opportunity: Any,
        *,
        max_age_ms: int = OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS,
        now: datetime | None = None,
    ) -> RouteMaxLeverage:
        buy_raw = getattr(opportunity, "buy_raw_symbol", None)
        sell_raw = getattr(opportunity, "sell_raw_symbol", None)
        buy_dex = getattr(opportunity, "buy_dex", None) or (
            buy_raw.split(":", 1)[0].strip().lower() if isinstance(buy_raw, str) and ":" in buy_raw else None
        )
        sell_dex = getattr(opportunity, "sell_dex", None) or (
            sell_raw.split(":", 1)[0].strip().lower() if isinstance(sell_raw, str) and ":" in sell_raw else None
        )
        return self.resolve_route_max_leverage(
            buy_exchange=str(getattr(opportunity, "buy_exchange", "") or ""),
            buy_market_type=getattr(opportunity, "buy_market_type", MarketType.FUTURE),
            buy_raw_symbol=buy_raw,
            sell_exchange=str(getattr(opportunity, "sell_exchange", "") or ""),
            sell_market_type=getattr(opportunity, "sell_market_type", MarketType.FUTURE),
            sell_raw_symbol=sell_raw,
            buy_dex=buy_dex,
            sell_dex=sell_dex,
            max_age_ms=max_age_ms,
            now=now,
        )

    @staticmethod
    def _supports_live_probe(exchange_low: str, market_type_str: str) -> bool:
        if exchange_low == "hyperliquid":
            return market_type_str == MarketType.FUTURE.value
        if exchange_low in {"bybit", "okx"}:
            return market_type_str in {MarketType.FUTURE.value, MarketType.SPOT.value}
        return False

    def _peek_fresh_probe(
        self,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None,
        *,
        dex: str | None = None,
    ) -> LivePriceLimitSnapshot | None:
        """无锁只读复用未过期的 5s 权威实时探针缓存（避免在位撤旧/接棒链路失明或重复请求）。"""
        ex_low = exchange.strip().lower()
        mt_str = market_type.value if isinstance(market_type, MarketType) else str(market_type).lower()
        if not raw_symbol or not self._supports_live_probe(ex_low, mt_str):
            return None
        norm_raw = _normalize_okx_spot_inst_id(raw_symbol) if (ex_low == "okx" and mt_str == MarketType.SPOT.value) else raw_symbol
        cache_key = _rule_key(ex_low, mt_str, norm_raw, dex=dex)
        cached = self._probe_cache.get(cache_key)
        if cached is not None and (monotonic() - cached[0]) < self._probe_ttl_seconds:
            return cached[1]
        return None

    async def _run_probe_once(
        self,
        ex_low: str,
        mt_str: str,
        raw_symbol: str,
        raw_up: str,
        dex: str | None,
        ts: int,
        cache_key: tuple[str, str, str],
        upstream_timeout: float,
    ) -> LivePriceLimitSnapshot | None:
        snap: LivePriceLimitSnapshot | None = None
        try:
            if ex_low == "bybit":
                snap = await asyncio.wait_for(
                    self._probe_bybit_price_limit(raw_up, ts, market_type=mt_str),
                    timeout=upstream_timeout,
                )
            elif ex_low == "okx":
                snap = await asyncio.wait_for(
                    self._probe_okx_live(raw_up, ts, market_type=mt_str),
                    timeout=upstream_timeout,
                )
            elif ex_low == "hyperliquid":
                snap = await asyncio.wait_for(
                    self._probe_hyperliquid_oi_cap(raw_symbol.strip(), dex, ts),
                    timeout=upstream_timeout,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单币探针降级绝不阻断研判或主循环
            logger.debug("open_gate live probe degraded %s %s %s: %s", ex_low, mt_str, raw_up, type(exc).__name__)
            return None
        else:
            if snap is not None:
                async with self._probe_lock:
                    self._probe_cache[cache_key] = (monotonic(), snap)
                    self._probe_cache.move_to_end(cache_key)
                    while len(self._probe_cache) > self._probe_max_entries:
                        self._probe_cache.popitem(last=False)
            return snap
        finally:
            if self._probe_inflight.get(cache_key) is asyncio.current_task():
                self._probe_inflight.pop(cache_key, None)

    async def probe_leg_live(
        self,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None,
        *,
        dex: str | None = None,
        force_refresh: bool = False,
        timeout_seconds: float | None = None,
        now: datetime | None = None,
    ) -> LivePriceLimitSnapshot | None:
        """单币权威实时限价/OI 探针（5s LRU 缓存 + Single-Flight 单飞合并；支持 Bybit/OKX 合约+现货与 HL 合约）。"""
        ex_low = exchange.strip().lower()
        mt_str = market_type.value if isinstance(market_type, MarketType) else str(market_type).lower()
        if ex_low not in SUPPORTED_OPEN_GATE_EXCHANGES or not raw_symbol or not self._supports_live_probe(ex_low, mt_str):
            return None

        raw_up = (
            _normalize_okx_spot_inst_id(raw_symbol)
            if (ex_low == "okx" and mt_str == MarketType.SPOT.value)
            else raw_symbol.strip().upper()
        )
        cache_key = _rule_key(ex_low, mt_str, raw_up, dex=dex)
        timeout = timeout_seconds if timeout_seconds is not None else self._probe_timeout_seconds
        ts = _now_ms(now)

        if force_refresh:
            return await self._run_probe_once(ex_low, mt_str, raw_symbol, raw_up, dex, ts, cache_key, timeout)

        async with self._probe_lock:
            cached = self._probe_cache.get(cache_key)
            if cached is not None and (monotonic() - cached[0]) < self._probe_ttl_seconds:
                self._probe_cache.move_to_end(cache_key)
                return cached[1]
            task = self._probe_inflight.get(cache_key)
            if task is None or task.done():
                upstream_timeout = max(self._probe_timeout_seconds, timeout)
                task = asyncio.create_task(
                    self._run_probe_once(ex_low, mt_str, raw_symbol, raw_up, dex, ts, cache_key, upstream_timeout)
                )
                task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
                self._probe_inflight[cache_key] = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单飞超时/异常静默降级不阻断主流程
            logger.debug("open_gate live probe wait degraded %s %s %s: %s", ex_low, mt_str, raw_up, type(exc).__name__)
            return None

    async def _get_json(self, url: str) -> Any:
        resp = await self._http().get(url)
        resp.raise_for_status()
        return resp.json()

    async def _post_json(self, url: str, body: dict[str, Any]) -> Any:
        resp = await self._http().post(url, json=body)
        resp.raise_for_status()
        return resp.json()

    async def _probe_bybit_price_limit(
        self,
        raw_symbol: str,
        now_ms: int,
        *,
        market_type: str = MarketType.FUTURE.value,
    ) -> LivePriceLimitSnapshot | None:
        is_spot = market_type == MarketType.SPOT.value
        category = "spot" if is_spot else "linear"
        payload = await self._get_json(
            f"https://api.bybit.com/v5/market/price-limit?category={category}&symbol={quote(raw_symbol, safe='')}"
        )
        if not isinstance(payload, dict) or payload.get("retCode") not in (0, "0"):
            return None
        result = payload.get("result")
        if not isinstance(result, dict):
            return None
        buy_lmt = parse_float(result.get("buyLmt"))
        sell_lmt = parse_float(result.get("sellLmt"))
        buy_val = buy_lmt if (buy_lmt is not None and isfinite(buy_lmt) and buy_lmt > 0) else None
        sell_val = sell_lmt if (sell_lmt is not None and isfinite(sell_lmt) and sell_lmt > 0) else None
        if buy_val is None and sell_val is None:
            return None
        return LivePriceLimitSnapshot(
            buy_limit=buy_val,
            sell_limit=sell_val,
            oi_ratio_pct=None,
            at_oi_cap=None,
            source="Bybit spot price-limit" if is_spot else "Bybit price-limit",
            observed_at_ms=now_ms,
            authoritative=True,
        )

    async def _probe_okx_live(
        self,
        raw_symbol: str,
        now_ms: int,
        *,
        market_type: str = MarketType.FUTURE.value,
    ) -> LivePriceLimitSnapshot | None:
        is_spot = market_type == MarketType.SPOT.value
        inst_id = _normalize_okx_spot_inst_id(raw_symbol) if is_spot else raw_symbol
        pl_url = f"https://www.okx.com/api/v5/public/price-limit?instId={quote(inst_id, safe='')}"
        tasks = [self._get_json(pl_url)]
        rule = None if is_spot else self.get_rule("okx", MarketType.FUTURE, inst_id)
        need_oi = (not is_spot) and rule is not None and rule.max_platform_oi_usd is not None and rule.max_platform_oi_usd > 0
        if need_oi:
            oi_url = f"https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId={quote(inst_id, safe='')}"
            tasks.append(self._get_json(oi_url))
        results = await asyncio.gather(*tasks, return_exceptions=True)

        buy_val: float | None = None
        sell_val: float | None = None
        pl_payload = results[0]
        if isinstance(pl_payload, dict) and str(pl_payload.get("code", "")) == "0":
            rows = pl_payload.get("data")
            row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
            if row is not None and _is_truthy_enabled(row.get("enabled")):
                row_type = str(row.get("instType", "")).strip().upper()
                if (not is_spot) or (not row_type) or (row_type in {"SPOT", "MARGIN"}):
                    b = parse_float(row.get("buyLmt"))
                    s = parse_float(row.get("sellLmt"))
                    if b is not None and isfinite(b) and b > 0:
                        buy_val = b
                    if s is not None and isfinite(s) and s > 0:
                        sell_val = s

        oi_ratio: float | None = None
        if need_oi and len(results) > 1 and isinstance(results[1], dict) and str(results[1].get("code", "")) == "0":
            oi_rows = results[1].get("data")
            oi_row = oi_rows[0] if isinstance(oi_rows, list) and oi_rows and isinstance(oi_rows[0], dict) else None
            if oi_row is not None and rule is not None and rule.max_platform_oi_usd:
                oi_usd = parse_float(oi_row.get("oiUsd"))
                if oi_usd is not None and isfinite(oi_usd) and oi_usd >= 0:
                    oi_ratio = (oi_usd / rule.max_platform_oi_usd) * 100.0

        if buy_val is None and sell_val is None and oi_ratio is None:
            return None
        return LivePriceLimitSnapshot(
            buy_limit=buy_val,
            sell_limit=sell_val,
            oi_ratio_pct=oi_ratio,
            at_oi_cap=None,
            source="OKX spot price-limit" if is_spot else "OKX price-limit",
            observed_at_ms=now_ms,
            authoritative=True,
        )

    async def _probe_hyperliquid_oi_cap(
        self,
        raw_symbol: str,
        dex: str | None,
        now_ms: int,
    ) -> LivePriceLimitSnapshot | None:
        norm_dex = (dex or ("main" if ":" not in raw_symbol else raw_symbol.split(":", 1)[0])).strip().lower() or "main"
        body: dict[str, Any] = {"type": "perpsAtOpenInterestCap"}
        if norm_dex != "main":
            body["dex"] = norm_dex
        payload = await self._post_json("https://api.hyperliquid.xyz/info", body)
        if not isinstance(payload, list):
            return None
        capped = {str(item).strip().upper() for item in payload if isinstance(item, str) and item.strip()}
        raw_up = raw_symbol.upper()
        bare = raw_up.split(":", 1)[-1]
        candidates = {raw_up, bare}
        if norm_dex != "main":
            candidates.add(f"{norm_dex.upper()}:{bare}")
        at_cap = bool(candidates & capped)
        return LivePriceLimitSnapshot(
            buy_limit=None,
            sell_limit=None,
            oi_ratio_pct=None,
            at_oi_cap=at_cap,
            source="Hyperliquid perpsAtOpenInterestCap",
            observed_at_ms=now_ms,
            authoritative=True,
        )

    def evaluate_leg(
        self,
        *,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None,
        side: Literal["buy", "sell"],
        reference_price: float | None,
        mark_price: float | None = None,
        index_price: float | None = None,
        spot_mid_price: float | None = None,
        dex: str | None = None,
        live_probe: LivePriceLimitSnapshot | None = None,
        price_multiplier: float = 1.0,
        now: datetime | None = None,
        block_headroom_pct: float = OPEN_GATE_BLOCK_HEADROOM_PCT,
        approx_block_headroom_pct: float = OPEN_GATE_APPROX_BLOCK_HEADROOM_PCT,
        tight_headroom_pct: float = OPEN_GATE_TIGHT_HEADROOM_PCT,
        premium_pct: float | None = None,
        premium_peak_60m_pct: float | None = None,
        include_volatile_warning: bool = True,
    ) -> LegOpenGateVerdict:
        rule = self.get_rule(exchange, market_type, raw_symbol, dex=dex)
        effective_probe = (
            live_probe
            if live_probe is not None
            else self._peek_fresh_probe(exchange, market_type, raw_symbol, dex=dex)
        )
        return evaluate_rule_open_gate(
            exchange=exchange,
            market_type=market_type,
            raw_symbol=raw_symbol or "",
            side=side,
            rule=rule,
            reference_price=reference_price,
            mark_price=mark_price,
            index_price=index_price,
            spot_mid_price=spot_mid_price,
            live_probe=effective_probe,
            price_multiplier=price_multiplier,
            now_ms=_now_ms(now),
            block_headroom_pct=block_headroom_pct,
            approx_block_headroom_pct=approx_block_headroom_pct,
            tight_headroom_pct=tight_headroom_pct,
            premium_pct=premium_pct,
            premium_peak_60m_pct=premium_peak_60m_pct,
            include_volatile_warning=include_volatile_warning,
        )

    def evaluate_close_leg(
        self,
        *,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None,
        close_side: Literal["buy", "sell"] | None = None,
        side: Literal["buy", "sell"] | None = None,
        reference_price: float | None,
        mark_price: float | None = None,
        index_price: float | None = None,
        spot_mid_price: float | None = None,
        dex: str | None = None,
        live_probe: LivePriceLimitSnapshot | None = None,
        price_multiplier: float = 1.0,
        now: datetime | None = None,
        block_headroom_pct: float = OPEN_GATE_BLOCK_HEADROOM_PCT,
        approx_block_headroom_pct: float = OPEN_GATE_APPROX_BLOCK_HEADROOM_PCT,
        tight_headroom_pct: float = OPEN_GATE_TIGHT_HEADROOM_PCT,
        soft_contract_price_limit: bool = False,
    ) -> LegOpenGateVerdict:
        """单一事实源平仓方向可行性评估（复用 5s 缓存 probe，零额外网络请求）。"""
        resolved_side = close_side or side
        if resolved_side not in ("buy", "sell"):
            raise TypeError("evaluate_close_leg() requires 'close_side' or 'side' ('buy' | 'sell')")
        rule = self.get_rule(exchange, market_type, raw_symbol, dex=dex)
        effective_probe = (
            live_probe
            if live_probe is not None
            else self._peek_fresh_probe(exchange, market_type, raw_symbol, dex=dex)
        )
        return evaluate_rule_close_gate(
            exchange=exchange,
            market_type=market_type,
            raw_symbol=raw_symbol or "",
            close_side=resolved_side,
            rule=rule,
            reference_price=reference_price,
            mark_price=mark_price,
            index_price=index_price,
            spot_mid_price=spot_mid_price,
            live_probe=effective_probe,
            price_multiplier=price_multiplier,
            now_ms=_now_ms(now),
            block_headroom_pct=block_headroom_pct,
            approx_block_headroom_pct=approx_block_headroom_pct,
            tight_headroom_pct=tight_headroom_pct,
            soft_contract_price_limit=soft_contract_price_limit,
        )

    def evaluate_route(
        self,
        *,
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
        buy_market: MarketSnapshot | None = None,
        sell_market: MarketSnapshot | None = None,
        buy_dex: str | None = None,
        sell_dex: str | None = None,
        buy_probe: LivePriceLimitSnapshot | None = None,
        sell_probe: LivePriceLimitSnapshot | None = None,
        buy_price_multiplier: float | None = None,
        sell_price_multiplier: float | None = None,
        buy_premium_pct: float | None = None,
        buy_premium_peak_60m_pct: float | None = None,
        sell_premium_pct: float | None = None,
        sell_premium_peak_60m_pct: float | None = None,
        buy_exit_levels: Sequence[tuple[float, float]] | None = None,
        sell_exit_levels: Sequence[tuple[float, float]] | None = None,
        evaluate_exit_legs: bool = True,
        exit_liquidity_band_pct: float = SPOT_EXIT_NEAR_LIQUIDITY_BAND_PCT,
        exit_min_compliant_depth_usdt: float = SPOT_EXIT_NEAR_LIQUIDITY_MIN_USDT,
        now: datetime | None = None,
        block_headroom_pct: float = OPEN_GATE_BLOCK_HEADROOM_PCT,
        approx_block_headroom_pct: float = OPEN_GATE_APPROX_BLOCK_HEADROOM_PCT,
        tight_headroom_pct: float = OPEN_GATE_TIGHT_HEADROOM_PCT,
        include_volatile_warning: bool = True,
    ) -> RouteOpenGateReport:
        ts = _now_ms(now)
        b_mult_raw = (
            buy_price_multiplier
            if buy_price_multiplier is not None
            else (buy_market.symbol_alias_price_multiplier if buy_market is not None else 1.0)
        )
        s_mult_raw = (
            sell_price_multiplier
            if sell_price_multiplier is not None
            else (sell_market.symbol_alias_price_multiplier if sell_market is not None else 1.0)
        )
        b_mult = _effective_live_probe_multiplier(b_mult_raw, buy_market)
        s_mult = _effective_live_probe_multiplier(s_mult_raw, sell_market)
        b_mkt_scale = (
            _safe_price_multiplier(b_mult_raw) / _safe_price_multiplier(buy_market.symbol_alias_price_multiplier)
            if buy_market is not None
            else 1.0
        )
        s_mkt_scale = (
            _safe_price_multiplier(s_mult_raw) / _safe_price_multiplier(sell_market.symbol_alias_price_multiplier)
            if sell_market is not None
            else 1.0
        )

        b_raw = buy_raw_symbol or (buy_market.raw_symbol if buy_market is not None else "")
        s_raw = sell_raw_symbol or (sell_market.raw_symbol if sell_market is not None else "")
        b_dex = buy_dex or (buy_market.dex if buy_market is not None else None)
        s_dex = sell_dex or (sell_market.dex if sell_market is not None else None)
        b_mt_str = buy_market_type.value if isinstance(buy_market_type, MarketType) else str(buy_market_type).lower()
        s_mt_str = sell_market_type.value if isinstance(sell_market_type, MarketType) else str(sell_market_type).lower()
        b_ask_ref = buy_ask if buy_ask is not None else (buy_market.ask * b_mkt_scale if buy_market is not None else None)
        s_bid_ref = sell_bid if sell_bid is not None else (sell_market.bid * s_mkt_scale if sell_market is not None else None)
        b_bid_ref = buy_bid if buy_bid is not None else (buy_market.bid * b_mkt_scale if buy_market is not None else None)
        s_ask_ref = sell_ask if sell_ask is not None else (sell_market.ask * s_mkt_scale if sell_market is not None else None)
        b_mark = (buy_market.mark_price * b_mkt_scale) if (buy_market is not None and buy_market.mark_price is not None) else None
        b_index = (buy_market.index_price * b_mkt_scale) if (buy_market is not None and buy_market.index_price is not None) else None
        s_mark = (sell_market.mark_price * s_mkt_scale) if (sell_market is not None and sell_market.mark_price is not None) else None
        s_index = (sell_market.index_price * s_mkt_scale) if (sell_market is not None and sell_market.index_price is not None) else None
        b_spot_mid_raw = _spot_mid_price_from_market(buy_market, None) if b_mt_str == MarketType.SPOT.value else None
        s_spot_mid_raw = _spot_mid_price_from_market(sell_market, None) if s_mt_str == MarketType.SPOT.value else None
        b_spot_mid = (b_spot_mid_raw * b_mkt_scale) if b_spot_mid_raw is not None else (b_bid_ref or b_ask_ref if b_mt_str == MarketType.SPOT.value else None)
        s_spot_mid = (s_spot_mid_raw * s_mkt_scale) if s_spot_mid_raw is not None else (s_ask_ref or s_bid_ref if s_mt_str == MarketType.SPOT.value else None)

        b_verdict = self.evaluate_leg(
            exchange=buy_exchange,
            market_type=buy_market_type,
            raw_symbol=b_raw,
            side="buy",
            reference_price=b_ask_ref,
            mark_price=b_mark,
            index_price=b_index,
            spot_mid_price=b_spot_mid,
            dex=b_dex,
            live_probe=buy_probe,
            price_multiplier=b_mult,
            now=now,
            block_headroom_pct=block_headroom_pct,
            approx_block_headroom_pct=approx_block_headroom_pct,
            tight_headroom_pct=tight_headroom_pct,
            premium_pct=buy_premium_pct,
            premium_peak_60m_pct=buy_premium_peak_60m_pct,
            include_volatile_warning=include_volatile_warning,
        )
        s_verdict = self.evaluate_leg(
            exchange=sell_exchange,
            market_type=sell_market_type,
            raw_symbol=s_raw,
            side="sell",
            reference_price=s_bid_ref,
            mark_price=s_mark,
            index_price=s_index,
            spot_mid_price=s_spot_mid,
            dex=s_dex,
            live_probe=sell_probe,
            price_multiplier=s_mult,
            now=now,
            block_headroom_pct=block_headroom_pct,
            approx_block_headroom_pct=approx_block_headroom_pct,
            tight_headroom_pct=tight_headroom_pct,
            premium_pct=sell_premium_pct,
            premium_peak_60m_pct=sell_premium_peak_60m_pct,
            include_volatile_warning=include_volatile_warning,
        )

        buy_exit_verdict: LegOpenGateVerdict | None = None
        sell_exit_verdict: LegOpenGateVerdict | None = None
        if evaluate_exit_legs:
            if b_bid_ref is not None or b_mt_str == MarketType.SPOT.value:
                buy_exit_verdict = self.evaluate_close_leg(
                    exchange=buy_exchange,
                    market_type=buy_market_type,
                    raw_symbol=b_raw,
                    close_side="sell",
                    reference_price=b_bid_ref,
                    mark_price=b_mark,
                    index_price=b_index,
                    spot_mid_price=b_spot_mid,
                    dex=b_dex,
                    live_probe=buy_probe,
                    price_multiplier=b_mult,
                    now=now,
                    block_headroom_pct=block_headroom_pct,
                    approx_block_headroom_pct=approx_block_headroom_pct,
                    tight_headroom_pct=tight_headroom_pct,
                    soft_contract_price_limit=True,
                )
                if b_mt_str == MarketType.SPOT.value and buy_exit_levels:
                    buy_exit_verdict = _attach_spot_exit_liquidity(
                        buy_exit_verdict,
                        buy_exit_levels,
                        band_pct=exit_liquidity_band_pct,
                        min_compliant_depth_usdt=exit_min_compliant_depth_usdt,
                    )
            if s_ask_ref is not None or s_mt_str == MarketType.SPOT.value:
                sell_exit_verdict = self.evaluate_close_leg(
                    exchange=sell_exchange,
                    market_type=sell_market_type,
                    raw_symbol=s_raw,
                    close_side="buy",
                    reference_price=s_ask_ref,
                    mark_price=s_mark,
                    index_price=s_index,
                    spot_mid_price=s_spot_mid,
                    dex=s_dex,
                    live_probe=sell_probe,
                    price_multiplier=s_mult,
                    now=now,
                    block_headroom_pct=block_headroom_pct,
                    approx_block_headroom_pct=approx_block_headroom_pct,
                    tight_headroom_pct=tight_headroom_pct,
                    soft_contract_price_limit=True,
                )
                if s_mt_str == MarketType.SPOT.value and sell_exit_levels:
                    sell_exit_verdict = _attach_spot_exit_liquidity(
                        sell_exit_verdict,
                        sell_exit_levels,
                        band_pct=exit_liquidity_band_pct,
                        min_compliant_depth_usdt=exit_min_compliant_depth_usdt,
                    )

        return RouteOpenGateReport(
            status="ok",
            buy_leg=b_verdict,
            sell_leg=s_verdict,
            fetched_at_ms=ts,
            buy_exit_leg=buy_exit_verdict,
            sell_exit_leg=sell_exit_verdict,
        )

    async def probe_route_live(
        self,
        *,
        buy_exchange: str,
        buy_market_type: MarketType | str,
        buy_raw_symbol: str | None,
        sell_exchange: str,
        sell_market_type: MarketType | str,
        sell_raw_symbol: str | None,
        buy_dex: str | None = None,
        sell_dex: str | None = None,
        force_refresh: bool = False,
        timeout_seconds: float | None = None,
        now: datetime | None = None,
    ) -> tuple[LivePriceLimitSnapshot | None, LivePriceLimitSnapshot | None]:
        results = await asyncio.gather(
            self.probe_leg_live(
                buy_exchange,
                buy_market_type,
                buy_raw_symbol,
                dex=buy_dex,
                force_refresh=force_refresh,
                timeout_seconds=timeout_seconds,
                now=now,
            ),
            self.probe_leg_live(
                sell_exchange,
                sell_market_type,
                sell_raw_symbol,
                dex=sell_dex,
                force_refresh=force_refresh,
                timeout_seconds=timeout_seconds,
                now=now,
            ),
            return_exceptions=True,
        )
        buy_probe = results[0] if isinstance(results[0], LivePriceLimitSnapshot) else None
        sell_probe = results[1] if isinstance(results[1], LivePriceLimitSnapshot) else None
        return buy_probe, sell_probe


def _format_delist_remain(remain_ms: int) -> str:
    if remain_ms <= 0:
        return "已到期"
    if remain_ms < 3_600_000:
        mins = max(1, int(remain_ms // 60_000))
        return f"余 {mins}m"
    return f"余 {remain_ms / 3_600_000.0:.1f}h"


def check_cached_leg_delist_block(
    *,
    exchange: str,
    market_type: MarketType | str,
    raw_symbol: str | None,
    symbol: str | None = None,
    original_quote_currency: str | None = None,
    dex: str | None = None,
    open_gate_index: Any = None,
    astro_card_gate_monitor: Any = None,
    now: datetime | None = None,
    window_ms: int = CONTRACT_DELIST_HARD_BLOCK_WINDOW_MS,
) -> tuple[bool, str | None]:
    """只读复用已缓存的 exchange_open_gate 与 astro_card_gate_monitor 退市/交割时间戳执行硬拦（零额外 REST）。"""
    ex_norm = _normalize_leverage_exchange(exchange or "")
    if not ex_norm:
        return False, None
    lookup_raw = (raw_symbol or "").strip() or (symbol or "").strip() or None
    ts = _now_ms(now)
    hits: list[tuple[int, str]] = []

    if open_gate_index is not None and lookup_raw:
        try:
            cutoff_ms: int | None = None
            src = ""
            getter = getattr(open_gate_index, "get_cached_delist_cutoff_ms", None)
            if callable(getter):
                cutoff_ms, src = getter(ex_norm, market_type, lookup_raw, dex=dex, now=now)
            else:
                rule_getter = getattr(open_gate_index, "get_rule", None)
                if callable(rule_getter):
                    rule = rule_getter(ex_norm, market_type, lookup_raw, dex=dex)
                    if rule is not None:
                        obs = int(getattr(rule, "observed_at_ms", 0) or 0)
                        if obs <= 0 or (ts - obs) <= OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS:
                            cutoffs = [
                                c
                                for c in (
                                    getattr(rule, "delist_cutoff_ms", None),
                                    getattr(rule, "open_cutoff_ms", None),
                                )
                                if isinstance(c, int) and not isinstance(c, bool) and c > 0
                            ]
                            if cutoffs:
                                cutoff_ms = min(cutoffs)
                                src = str(getattr(rule, "source", "") or f"{ex_norm} open_gate")
            if isinstance(cutoff_ms, int) and not isinstance(cutoff_ms, bool) and cutoff_ms > 0:
                remain_ms = cutoff_ms - ts
                if remain_ms <= window_ms:
                    win_h = max(1, int(round(window_ms / 3_600_000.0)))
                    hits.append(
                        (
                            remain_ms,
                            f"{ex_norm} {lookup_raw} 临近交割/退市（{_format_delist_remain(remain_ms)}，命中 <= {win_h}h 保护窗，来源: {src or 'open_gate'}）",
                        )
                    )
        except Exception:  # noqa: BLE001 - 只读缓存异常不阻断主循环
            pass

    if astro_card_gate_monitor is not None:
        try:
            gc_getter = getattr(astro_card_gate_monitor, "get_cached_delist_time_ms", None)
            if callable(gc_getter):
                gc_delist_ms, gc_sym = gc_getter(
                    ex_norm,
                    market_type,
                    raw_symbol,
                    symbol=symbol,
                    original_quote_currency=original_quote_currency,
                    dex=dex,
                )
                if isinstance(gc_delist_ms, int) and not isinstance(gc_delist_ms, bool) and gc_delist_ms > 0:
                    remain_ms = gc_delist_ms - ts
                    if remain_ms <= window_ms:
                        win_h = max(1, int(round(window_ms / 3_600_000.0)))
                        label = gc_sym or lookup_raw or ex_norm
                        hits.append(
                            (
                                remain_ms,
                                f"Gate CrossEx {label} 临近下架（{_format_delist_remain(remain_ms)}，命中 <= {win_h}h 保护窗）",
                            )
                        )
        except Exception:  # noqa: BLE001
            pass

    if not hits:
        return False, None
    hits.sort(key=lambda item: item[0])
    return True, hits[0][1]


def check_cached_route_delist_block(
    *,
    buy_exchange: str,
    buy_market_type: MarketType | str,
    buy_raw_symbol: str | None,
    sell_exchange: str,
    sell_market_type: MarketType | str,
    sell_raw_symbol: str | None,
    symbol: str | None = None,
    buy_original_quote_currency: str | None = None,
    sell_original_quote_currency: str | None = None,
    buy_dex: str | None = None,
    sell_dex: str | None = None,
    open_gate_index: Any = None,
    astro_card_gate_monitor: Any = None,
    now: datetime | None = None,
    window_ms: int = CONTRACT_DELIST_HARD_BLOCK_WINDOW_MS,
) -> tuple[bool, str | None]:
    """只读检查双腿路线任一合约是否命中 72h 退市/交割保护窗（零额外 REST）。"""
    if open_gate_index is None and astro_card_gate_monitor is None:
        return False, None
    reasons: list[str] = []
    for side_label, ex, mt, rsym, orig_q, dex in (
        ("买腿", buy_exchange, buy_market_type, buy_raw_symbol, buy_original_quote_currency, buy_dex),
        ("卖腿", sell_exchange, sell_market_type, sell_raw_symbol, sell_original_quote_currency, sell_dex),
    ):
        blocked, reason = check_cached_leg_delist_block(
            exchange=ex,
            market_type=mt,
            raw_symbol=rsym,
            symbol=symbol,
            original_quote_currency=orig_q,
            dex=dex,
            open_gate_index=open_gate_index,
            astro_card_gate_monitor=astro_card_gate_monitor,
            now=now,
            window_ms=window_ms,
        )
        if blocked and reason:
            reasons.append(f"{side_label} {reason}")
    if not reasons:
        return False, None
    return True, "；".join(reasons)

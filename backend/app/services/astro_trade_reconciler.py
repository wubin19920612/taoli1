"""Astro 实盘留档 Gate CrossEx 真账对账引擎（纯只读 httpx + HMAC-SHA512，零 ccxt，零交易写权限）。

官方 Gate API v4 CrossEx Schema（已对照 gateapi-python CrossExApi.md 与 crossex-exec 实盘核验）：
1. GET /api/v4/crossex/history_trades
   参数: page(1-based), limit(<=1000), symbol, from(ms), to(ms), order_id
   字段: transaction_id, order_id, symbol, exchange_type, business_type, side,
         qty, price, fx_rate, fee(正=支出,负=返佣), fee_coin, rpnl, position_side, create_time(ms)
2. GET /api/v4/crossex/history_positions
   参数: page(1-based), limit(<=1000), symbol, from(ms), to(ms)
   字段: position_id, symbol, closed_type, closed_pnl, open_avg_price, closed_avg_price,
         closed_qty, fee, liq_fee, funding_fee, position_side, create_time, update_time
3. GET /api/v4/crossex/account_book
   参数: page(1-based), limit(<=1000), coin, statement_type(非 type!), from(ms), to(ms)
   字段: id, business_id, statement_type, exchange_type, coin, symbol, change(正=入,负=出), balance, create_time
   实盘铁律: USDT 永续现金流水（BINANCE/OKX/GATE/BYBIT/BITGET/ASTER）exchange_type 可为 CROSSEX 且 coin=USDT，
            symbol 仍保留原始交易所前缀（如 BINANCE_FUTURE_ACU_USDT）。

严格不变量：
- 手续费零双扣：history_trades.fee 汇总成交手续费，account_book 仅归集 FUNDING_FEE / INTEREST_ISOLATED /
  SECURITY_DIVIDEND（入 actual_funding_usdt）及 LIQUIDATION_FEE（入 actual_fee_usdt）；
  TRANSACTION 与 TRADING_FEE 绝不重复计入。
- 统一符号：actual_fee_usdt 正数为支出/负数为返佣，actual_funding_usdt 正数为收息/负数为付息，
  严格满足 actual_net_pnl_usdt = actual_trade_pnl_usdt + actual_funding_usdt - actual_fee_usdt。
- 并发共享腿：检测时间窗重叠且共享 (sub_exchange, dex, market_type, canonical_base) 的轮次，
  标为 SHARED_LEG 并按 astro_fill_events 分摊（独占时段 100% 归独占轮次，重叠时段按量/仓位占比分摊）。
- 失败降级绝不覆盖已有 VERIFIED 真账；严禁输出或记录任何 API Key / Secret / 签名。
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
from math import isfinite
import time
from typing import Any, Literal, Protocol
from urllib.parse import urlencode

import httpx

from app.models.account_connection import AccountConnectionExchange, AccountConnectionSecretPayload
from app.services.astro_thresholds import is_ratio_pair_type
from app.services.liq_stress_model import extract_canonical_base_and_multiplier
from app.services.position_liq_fetchers import (
    BITGET_API_BASE,
    DEFAULT_REQUEST_TIMEOUT,
    GATE_API_BASE,
    STABLE_COINS,
    _BITGET_AUTH_CODES,
    _BITGET_RATE_LIMIT_CODES,
    _bitget_sign_headers,
    _parse_crossex_sub_exchange_and_dex,
    gate_v4_sign_headers,
)
from app.services.symbol_aliases import KNOWN_QUERY_SYMBOL_ALIASES, KNOWN_SYMBOL_ALIASES

logger = logging.getLogger(__name__)

MAX_HISTORY_WINDOW_MS = 30 * 86_400_000  # Gate CrossEx 单次查询窗口上限 <= 30 天
MAX_HISTORY_PAGES = 20
HISTORY_PAGE_LIMIT = 1000
OPEN_PAD_BEFORE_MS = 60_000
CLOSE_PAD_AFTER_MS = 120_000
DEFAULT_MIN_BATCH_INTERVAL_S = 10.0
DEFAULT_MIN_SINGLE_INTERVAL_S = 3.0
MAX_RATE_LIMIT_SLEEP_S = 5.0

# 共享腿非对称因果窗（吸收 P0-1：绝不向左回看 -10 分钟抓取历史独立事件）
_SHARED_L1_BEFORE_MS = 15_000
_SHARED_L1_AFTER_MS = 90_000
_SHARED_L2_BEFORE_MS = 45_000
_SHARED_L2_AFTER_MS = 600_000

# 资金费按时间戳在途窗精确分摊（吸收 P1-1）
_FUNDING_OPEN_PAD_BEFORE_MS = 15_000
_FUNDING_CLOSE_PAD_AFTER_MS = 5_000
_FUNDING_EVENT_LOOKAHEAD_MS = 15_000

# 共享腿底仓/溢出成本倍率门禁（防 10x / 1000x 错配强算）
_COST_RATIO_GATE_MIN = 0.2
_COST_RATIO_GATE_MAX = 5.0

# Gate CrossEx 历史只读回溯常量（吸收 P0-3 / P0-4 / P1-2）
BACKFILL_SYNC_WINDOW_MS = 180_000
BACKFILL_LIVE_OVERLAP_PAD_MS = 180_000
BACKFILL_MIN_CLOSED_VALUE_USDT = 5.0
BACKFILL_MIN_VALUE_RATIO = 0.20
BACKFILL_PRICE_RATIO_MIN = 0.5
BACKFILL_PRICE_RATIO_MAX = 2.0
BACKFILL_CLOSE_REASON = "CROSSEX_BACKFILL"
_LINEAR_QUOTE_COINS = frozenset({"USDT", "USDC"})

# 对账与回溯专用跨所简称补充表（不污染全局行情现货符号映射）
_RECONCILE_EXTRA_ALIASES: dict[tuple[str, str, str], tuple[str, float]] = {
    ("hyperliquid", "future", "ANT"): ("ANTHROPIC", 1.0),
    ("hyperliquid", "future", "ANTH"): ("ANTHROPIC", 1.0),
    ("hyperliquid", "future", "OAI"): ("OPENAI", 1.0),
    ("hyperliquid", "future", "SMSN"): ("SAMSUNG", 1.0),
    ("hyperliquid", "future", "SKHX"): ("SKHYNIX", 1.0),
}

_USDT_CEX_SUB_EXCHANGES = frozenset({"binance", "okx", "gate", "bybit", "bitget", "aster"})
_FUNDING_STATEMENT_TYPES = frozenset({"FUNDING_FEE", "INTEREST_ISOLATED", "SECURITY_DIVIDEND"})
_FEE_ONLY_STATEMENT_TYPES = frozenset({"LIQUIDATION_FEE"})
VenueSource = Literal["crossex", "direct_bitget", "unsupported"]
_BITGET_UTA_PAGE_LIMIT = 100
_BITGET_UTA_MAX_PAGES = 200  # 200 * 100 = 20,000 条/30天窗，与 CrossEx 单窗容量对齐
_BITGET_CLASSIC_UNSUPPORTED_CODES = frozenset({"40084", "40085"})
_BITGET_DIRECT_VENUES = frozenset({"bitget", "bitgetr"})

_SUB_EX_ALIASES = {
    "bn": "binance",
    "binance": "binance",
    "okx": "okx",
    "okex": "okx",
    "bybit": "bybit",
    "gate": "gate",
    "gateio": "gate",
    "bitget": "bitget",
    "bitgetr": "bitget",
    "hl": "hyperliquid",
    "hyper": "hyperliquid",
    "hyperliquid": "hyperliquid",
    "aster": "aster",
    "lighter": "lighter",
    "rh-lighter": "rh-lighter",
    "rh_lighter": "rh-lighter",
}

_STOCK_PREFIXES = ("US_STOCK_", "HK_STOCK_", "US_ETF_", "KR_STOCK_", "JP_STOCK_")
_WINDOW_MERGE_GAP_MS = 3_600_000  # 1 小时内相邻时间窗合并为单段，跨大空白期分段拉取

PriceLookupFn = Callable[[str], float | None]


class ReconcilerBusyError(RuntimeError):
    """已有对账任务在途（单飞锁）。"""


class ReconcilerRateLimitError(RuntimeError):
    """触发手动对账冷却保护。"""

    def __init__(self, message: str, retry_after_s: float) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class GateCrossExApiError(RuntimeError):
    """脱敏后的 Gate CrossEx 只读 API 异常（绝不含 Key/Secret/签名）。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_kind: str = "error",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_kind = error_kind
        self.retryable = retryable


@dataclass(slots=True)
class ResolvedCrossExCreds:
    status: Literal["ok", "unconfigured", "ambiguous_account", "misconfigured", "error"]
    message: str
    account_label: str = ""
    api_key: str = field(default="", repr=False)
    api_secret: str = field(default="", repr=False)


@dataclass(slots=True)
class ResolvedBitgetCreds:
    status: Literal["ok", "unconfigured", "ambiguous_account", "misconfigured", "error"]
    message: str
    account_label: str = ""
    api_key: str = field(default="", repr=False)
    api_secret: str = field(default="", repr=False)
    passphrase: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class _LegSpec:
    leg: Literal["A", "B"]
    raw_ex: str
    is_gc: bool
    sub_exchange: str
    dex: str  # HL 规范化为 "main" 或小写 dex，其他所为 ""
    market_type: str  # "future" | "spot"
    raw_symbol: str
    canonical_base: str
    raw_mult: float
    price_multiplier: float  # 将原始成交价乘以该系数对齐到 canonical 单币价
    open_side: str  # "BUY" (A腿做多) | "SELL" (B腿做空)
    position_side: str  # "LONG" | "SHORT"
    venue_source: VenueSource = "crossex"

    @property
    def is_supported(self) -> bool:
        return self.venue_source in ("crossex", "direct_bitget")

    @property
    def match_key(self) -> tuple[str, str, str, str, str]:
        return (self.venue_source, self.sub_exchange, self.dex, self.market_type, self.canonical_base)


@dataclass(slots=True)
class _ParsedTrade:
    transaction_id: str
    order_id: str
    symbol: str
    sub_exchange: str
    dex: str
    market_type: str
    canonical_base: str
    business_type: str
    side: str  # "BUY" | "SELL"
    position_side: str  # "LONG" | "SHORT" | ""
    qty: float
    price: float
    fx_rate: float
    fee: float
    fee_coin: str
    rpnl: float | None
    create_time_ms: int
    explicit_dex: bool = False
    venue_source: VenueSource = "crossex"
    fee_items: tuple[tuple[str, float], ...] = ()


@dataclass(slots=True)
class _ParsedBookRow:
    record_id: str
    statement_type: str
    exchange_type: str
    coin: str
    symbol: str
    sub_exchange: str
    dex: str
    market_type: str
    canonical_base: str
    change: float
    create_time_ms: int
    explicit_dex: bool = False
    venue_source: VenueSource = "crossex"
    fee_items: tuple[tuple[str, float], ...] = ()


@dataclass(slots=True)
class _ParsedPosHistory:
    position_id: str
    symbol: str
    sub_exchange: str
    dex: str
    market_type: str
    canonical_base: str
    closed_type: str
    closed_pnl: float | None
    open_avg_price: float | None
    closed_avg_price: float | None
    closed_qty: float | None
    fee: float | None
    liq_fee: float | None
    funding_fee: float | None
    position_side: str
    create_time_ms: int
    update_time_ms: int
    explicit_dex: bool = False
    closed_value: float | None = None
    max_position_qty: float | None = None
    business_type: str = ""
    quote_coin: str = ""
    raw_mult: float = 1.0
    price_multiplier: float = 1.0
    venue_source: VenueSource = "crossex"


@dataclass(slots=True)
class ReconcileBundle:
    """一次时间窗拉取的交易所只读原始归档集合（支持未来扩展多所 Adapter）。"""

    trades: list[_ParsedTrade]
    book_rows: list[_ParsedBookRow]
    pos_history: list[_ParsedPosHistory]


@dataclass(slots=True)
class RoundReconcileOutcome:
    round_id: str
    reconcile_status: Literal["ESTIMATED", "PARTIAL", "SHARED_LEG", "VERIFIED"]
    reconciled_at_ms: int
    reconcile_error: str | None
    preserve_existing_actuals: bool = False
    actual_open_avg_a: float | None = None
    actual_open_avg_b: float | None = None
    actual_close_avg_a: float | None = None
    actual_close_avg_b: float | None = None
    actual_open_spread_pct: float | None = None
    actual_close_spread_pct: float | None = None
    actual_spread_capture_pct: float | None = None
    actual_trade_pnl_usdt: float | None = None
    actual_funding_usdt: float | None = None
    actual_fee_usdt: float | None = None
    actual_net_pnl_usdt: float | None = None
    actual_trade_count: int | None = None
    actual_funding_count: int | None = None
    reconcile_meta: dict[str, Any] = field(default_factory=dict)
    est_pnl_usdt: float | None = None
    est_spread_capture_pct: float | None = None
    open_spread_pct: float | None = None
    close_spread_pct: float | None = None
    retryable: bool = False


class VenueTradeReconcilerAdapter(Protocol):
    """统一交易所真账对账只读 Adapter 边界（当前实现 Gate CrossEx，未来可拓展原生所）。"""

    async def fetch_bundle(
        self,
        *,
        start_ms: int,
        end_ms: int,
        creds: ResolvedCrossExCreds,
    ) -> ReconcileBundle: ...

    async def fetch_pos_history_only(
        self,
        *,
        start_ms: int,
        end_ms: int,
        creds: ResolvedCrossExCreds,
    ) -> list[_ParsedPosHistory]: ...


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if isfinite(f) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            f = float(text)
            return f if isfinite(f) else None
        except ValueError:
            return None
    return None


def _to_ms(value: Any) -> int | None:
    f = _to_float(value)
    if f is None or f <= 0:
        return None
    # 兼容极少数秒级时间戳返回（< 10^11 视为秒转毫秒）
    if f < 100_000_000_000:
        f *= 1000.0
    return int(round(f))


def _round_opt(value: float | None, digits: int = 4) -> float | None:
    if value is None or not isfinite(value):
        return None
    return round(float(value), digits)


def _safe_json_loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _canonicalize_with_aliases(base: str, sub_exchange: str, dex: str, market_type: str) -> tuple[str, float]:
    """结合 symbol_aliases.KNOWN_SYMBOL_ALIASES、对账补充别名表与 KNOWN_QUERY_SYMBOL_ALIASES 归一化 base 并返回倍率。"""
    upper_base = base.strip().upper()
    if not upper_base:
        return "", 1.0
    sub_low = sub_exchange.strip().lower()
    mt_low = market_type.strip().lower()
    norm_dex = (dex or "main").strip().lower() if sub_low == "hyperliquid" else None

    # 1) 精确匹配 KNOWN_SYMBOL_ALIASES（注意 SymbolAlias.symbol/canonical_symbol 已含 USDT 后缀，需剥离比对 base）
    hl_relaxed_hits: list[tuple[str, float]] = []
    for alias in KNOWN_SYMBOL_ALIASES:
        if alias.exchange.lower() != sub_low:
            continue
        if alias.market_type is not None and alias.market_type.value != mt_low:
            continue
        alias_base = alias.symbol.upper().removesuffix("USDT")
        if alias_base != upper_base:
            continue
        canon = alias.canonical_symbol.upper().removesuffix("USDT")
        mult = float(alias.price_multiplier) if alias.price_multiplier and alias.price_multiplier > 0 else 1.0
        if sub_low == "hyperliquid":
            alias_dex = (alias.dex or "main").lower()
            if alias_dex == norm_dex:
                return canon, mult
            # CrossEx 历史接口有时省略 HL HIP-3 dex 前缀（落为 main），仅在唯一指向同一规范标的时放行
            if norm_dex == "main":
                hl_relaxed_hits.append((canon, mult))
        else:
            return canon, mult

    if hl_relaxed_hits:
        unique_canons = {c for c, _ in hl_relaxed_hits}
        if len(unique_canons) == 1:
            return hl_relaxed_hits[0]

    # 2) 对账与回溯专用补充别名表（如 HL future ANT -> ANTHROPIC）
    extra_hit = _RECONCILE_EXTRA_ALIASES.get((sub_low, mt_low, upper_base))
    if extra_hit is not None:
        return extra_hit

    # 3) 通用查询别名兜底（如 ANTHUSDT -> ANTHROPICUSDT, OAIUSDT -> OPENAIUSDT）
    q_key = f"{upper_base}USDT"
    if q_key in KNOWN_QUERY_SYMBOL_ALIASES:
        mapped = KNOWN_QUERY_SYMBOL_ALIASES[q_key].removesuffix("USDT")
        return mapped, 1.0
    return upper_base, 1.0


def _extract_quote_coin_from_crossex_symbol(raw_symbol: str) -> str:
    upper = raw_symbol.strip().upper()
    if not upper:
        return ""
    for quote in ("USDT", "USDC", "USD"):
        if upper.endswith(f"_{quote}") or upper.endswith(f"-{quote}") or upper.endswith(f"/{quote}"):
            return quote
    if "_" in upper:
        tail = upper.rsplit("_", 1)[-1]
        if tail.isalpha() and 2 <= len(tail) <= 6:
            return tail
    return ""


def _infer_market_type_from_symbol(raw_symbol: str, business_type: str = "") -> str:
    btype = business_type.strip().upper()
    if btype == "SPOT":
        return "spot"
    if btype in ("FUTURE", "FUTURES", "PERP", "SWAP", "STOCK", "ETF"):
        return "future"
    upper = raw_symbol.strip().upper()
    if "_SPOT_" in upper:
        return "spot"
    return "future"


def _parse_crossex_symbol_identity(row: Mapping[str, Any], *, is_book: bool = False) -> tuple[str, str, str, str, float, bool] | None:
    """解析 CrossEx 行标的身份：(sub_exchange, dex, market_type, canonical_base, raw_mult, explicit_dex)。"""
    raw_symbol = str(row.get("symbol") or "").strip()
    if not raw_symbol:
        return None
    upper_sym = raw_symbol.upper()
    raw_ex_type = str(row.get("exchange_type") or "").strip().upper()
    explicit_dex = (":" in raw_symbol) or bool(str(row.get("dex") or row.get("tag") or "").strip())

    # 实盘 account_book：CROSSEX 结算域涵盖 USDT 永续及统一账户下 USDC/币本位/美股分红流水，
    # 必须回退从 symbol 前缀识别真实子所，交由 _convert_coin_to_usdt 折算或标记未定价币种。
    parse_row = dict(row)
    if is_book and raw_ex_type == "CROSSEX":
        parse_row["exchange_type"] = ""
    sub_ex, dex_opt = _parse_crossex_sub_exchange_and_dex(parse_row, raw_symbol)
    extract_sym = raw_symbol
    matched_stock_pfx = next((pfx for pfx in _STOCK_PREFIXES if upper_sym.startswith(pfx)), None)
    if matched_stock_pfx is not None:
        if sub_ex == "gate_crossex":
            sub_ex = "gate"
        extract_sym = raw_symbol[len(matched_stock_pfx) :]
    elif sub_ex == "gate_crossex":
        return None

    dex = (dex_opt or "main").lower() if sub_ex == "hyperliquid" else ""
    market_type = _infer_market_type_from_symbol(raw_symbol, str(row.get("business_type") or ""))
    base, raw_mult = extract_canonical_base_and_multiplier(extract_sym)
    if not base:
        return None
    canon_base, _alias_mult = _canonicalize_with_aliases(base, sub_ex, dex, market_type)
    return sub_ex, dex, market_type, canon_base, (raw_mult if raw_mult > 0 else 1.0), explicit_dex


def _is_cross_asset_ratio(pair_type: str | None, sp_a: _LegSpec | None, sp_b: _LegSpec | None) -> bool:
    """Astro 比值卡为 FR/SR；仅当两腿规范标的确实不同时才视为跨标的比值模式（保留 ENJ-ENJ/OPENAI-OAI 等同标的 FR 卡价差）。"""
    if not is_ratio_pair_type(pair_type):
        return False
    if sp_a is not None and sp_b is not None and sp_a.canonical_base and sp_a.canonical_base == sp_b.canonical_base:
        return False
    return True


def _build_leg_spec(round_row: Mapping[str, Any], leg: Literal["A", "B"]) -> _LegSpec | None:
    is_a = leg == "A"
    raw_ex = str(round_row.get("buy_ex" if is_a else "sell_ex") or "").strip()
    is_gc = raw_ex.lower().startswith("gc-")
    cleaned_ex = raw_ex.lower().removeprefix("gc-")
    sub_ex = _SUB_EX_ALIASES.get(cleaned_ex, cleaned_ex)
    if not sub_ex:
        return None

    pair_type = str(round_row.get("pair_type") or "FF").strip().upper()
    ch = pair_type[0:1] if is_a else pair_type[1:2]
    market_type = "spot" if ch == "S" else "future"

    open_snap = _safe_json_loads(round_row.get("open_snapshot_json"))
    card_meta = open_snap.get("card") if isinstance(open_snap.get("card"), dict) else {}
    leg_meta = open_snap.get("leg_a" if is_a else "leg_b")
    leg_meta = leg_meta if isinstance(leg_meta, dict) else {}

    # 优先读取原始合约名（避免归一化 symbol_a/b 遮蔽 1000x/k-prefix/HIP-3 dex 信息）
    raw_symbol = str(
        leg_meta.get("raw_symbol")
        or card_meta.get("raw_symbol_a" if is_a else "raw_symbol_b")
        or round_row.get("symbol_a" if is_a else "symbol_b")
        or leg_meta.get("symbol")
        or round_row.get("card_name")
        or ""
    ).strip()
    if (
        not leg_meta.get("raw_symbol")
        and not card_meta.get("raw_symbol_a" if is_a else "raw_symbol_b")
        and not round_row.get("symbol_a" if is_a else "symbol_b")
        and "-" in raw_symbol
        and ":" not in raw_symbol
    ):
        parts = raw_symbol.split("-", 1)
        raw_symbol = parts[0] if is_a else parts[1]

    raw_dex = ""
    if sub_ex == "hyperliquid":
        raw_dex = str(
            leg_meta.get("dex")
            or card_meta.get("dex_a" if is_a else "dex_b")
            or (raw_symbol.split(":", 1)[0] if ":" in raw_symbol else "")
            or ""
        ).strip().lower()
        if not raw_dex:
            raw_dex = "main"

    upper_raw = raw_symbol.upper()
    matched_stock_pfx = next((pfx for pfx in _STOCK_PREFIXES if upper_raw.startswith(pfx)), None)
    extract_sym = raw_symbol[len(matched_stock_pfx) :] if matched_stock_pfx is not None else raw_symbol
    base, raw_mult = extract_canonical_base_and_multiplier(extract_sym)
    if not base and isinstance(round_row.get("symbol_a" if is_a else "symbol_b"), str):
        base, raw_mult = extract_canonical_base_and_multiplier(
            round_row["symbol_a" if is_a else "symbol_b"]
        )
    if not base:
        return None
    raw_mult = raw_mult if raw_mult > 0 else 1.0
    canon_base, alias_mult = _canonicalize_with_aliases(base, sub_ex, raw_dex, market_type)

    # 价格对齐倍率：优先采信 open_snapshot 已记录的 alias_mult_a/b（避免双重缩放），
    # 缺失时按 alias_mult * (1 / raw_mult) 对齐到 canonical 单币价（如 OKX OPENAI ×10、1000PEPE ÷1000）
    snap_mult = _to_float(open_snap.get("alias_mult_a" if is_a else "alias_mult_b"))
    if snap_mult is None or snap_mult <= 0:
        snap_mult = _to_float(leg_meta.get("alias_multiplier"))
    if snap_mult is not None and snap_mult > 0:
        eff_mult = snap_mult
    else:
        eff_mult = alias_mult / raw_mult if raw_mult > 0 else alias_mult

    # 若 raw_mult == 1000 且 snap_mult == 1.0（极少数快照漏写倍率），保守除以 1000 防止 1000x 价差炸裂
    if raw_mult >= 10.0 and abs(eff_mult - 1.0) < 1e-9:
        eff_mult = alias_mult / raw_mult

    venue_source: VenueSource = (
        "crossex"
        if is_gc
        else ("direct_bitget" if cleaned_ex in _BITGET_DIRECT_VENUES else "unsupported")
    )

    return _LegSpec(
        leg=leg,
        raw_ex=raw_ex,
        is_gc=is_gc,
        sub_exchange=sub_ex,
        dex=raw_dex,
        market_type=market_type,
        raw_symbol=raw_symbol,
        canonical_base=canon_base,
        raw_mult=raw_mult,
        price_multiplier=eff_mult,
        open_side="BUY" if is_a else "SELL",
        position_side="LONG" if is_a else "SHORT",
        venue_source=venue_source,
    )


def _item_matches_leg(
    *,
    sub_exchange: str,
    dex: str,
    market_type: str,
    canonical_base: str,
    explicit_dex: bool,
    spec: _LegSpec,
    item_position_side: str = "",
    item_venue_source: VenueSource = "crossex",
) -> bool:
    if item_venue_source != spec.venue_source:
        return False
    if sub_exchange != spec.sub_exchange:
        return False
    if market_type != spec.market_type:
        return False
    if canonical_base != spec.canonical_base:
        return False
    if spec.sub_exchange == "hyperliquid":
        if dex != spec.dex:
            # Gate CrossEx 有时在历史接口省略 HIP-3 前缀与 tag；仅当无显式 dex 冲突时允许兜底匹配
            if explicit_dex or dex != "main":
                return False
    if item_position_side and item_position_side in ("LONG", "SHORT") and item_position_side != spec.position_side:
        return False
    return True


def _raw_window(round_row: Mapping[str, Any], now_ms: int) -> tuple[int, int]:
    opened_ms = int(round_row["opened_at_ms"])
    closed_ms = round_row.get("closed_at_ms")
    end_ref = int(closed_ms) if closed_ms is not None else now_ms
    return max(0, opened_ms), max(opened_ms, end_ref)


def _round_window(round_row: Mapping[str, Any], now_ms: int) -> tuple[int, int]:
    start, end = _raw_window(round_row, now_ms)
    return max(0, start - OPEN_PAD_BEFORE_MS), end + CLOSE_PAD_AFTER_MS


def _merge_time_windows(
    windows: list[tuple[int, int]],
    *,
    gap_ms: int = _WINDOW_MERGE_GAP_MS,
) -> list[tuple[int, int]]:
    if not windows:
        return []
    ordered = sorted((max(0, w[0]), max(w[0], w[1])) for w in windows)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e + gap_ms:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def _event_leg_delta(ev: Mapping[str, Any], *, is_a: bool) -> float:
    """提取单条 fill_event 在指定腿上的绝对持仓量变化（>0 开/加仓，<0 减/平仓）。"""
    qb_raw = ev.get("qty_a_before" if is_a else "qty_b_before")
    qa_raw = ev.get("qty_a_after" if is_a else "qty_b_after")
    if qb_raw is not None and qa_raw is not None:
        qb = abs(_to_float(qb_raw) or 0.0)
        qa = abs(_to_float(qa_raw) or 0.0)
        return qa - qb
    return float(_to_float(ev.get("delta_a" if is_a else "delta_b")) or 0.0)


def _extract_event_directional_volumes(
    row: Mapping[str, Any],
    evs: list[Mapping[str, Any]],
    *,
    is_a: bool,
) -> list[tuple[int, bool, float]]:
    """展开某轮指定腿的有向 USDT 成交额序列：[(observed_at_ms, is_open, vol_usdt), ...]。

    CLOSE 事件缺 avg_open 时按 前序非空 ev.avg_open -> row.last_avg_open -> row.open_avg 回退。
    """
    row_fallback_px = _to_float(row.get("last_avg_open_a" if is_a else "last_avg_open_b")) or _to_float(
        row.get("open_avg_a" if is_a else "open_avg_b")
    )
    last_non_null_avg: float | None = None
    out: list[tuple[int, bool, float]] = []
    for ev in evs:
        ts = _to_ms(ev.get("observed_at_ms"))
        ev_avg = _to_float(ev.get("avg_open_a" if is_a else "avg_open_b"))
        if ev_avg is not None and ev_avg > 0:
            last_non_null_avg = ev_avg
        if ts is None:
            continue
        delta = _event_leg_delta(ev, is_a=is_a)
        if abs(delta) <= 1e-12:
            continue
        px = ev_avg if (ev_avg is not None and ev_avg > 0) else (last_non_null_avg or row_fallback_px)
        if px is not None and px > 0:
            vol_usdt = abs(delta) * px
        else:
            vol_usdt = max(0.0, float(_to_float(ev.get("notional_after")) or 0.0) * 0.5)
        if vol_usdt > 0:
            out.append((ts, delta > 0, vol_usdt))
    return out


def _round_lacks_events_for_direction(
    row: Mapping[str, Any],
    evs: list[Mapping[str, Any]],
    *,
    is_a: bool,
    want_open: bool,
    trade_ts_ms: int,
) -> bool:
    """判断轮次在当前成交时刻是否因重启平仓/启动恢复盲窗而缺失对应方向的 fill_events。"""
    if not want_open and str(row.get("close_reason") or "").upper() == "FLAT_DURING_RESTART":
        closed_ms = row.get("closed_at_ms")
        # 仅在重启平仓前的盲窗内才可能缺平仓事件；更早的独立并发平仓仍应由 L1 精确隔离
        if closed_ms is None or trade_ts_ms >= int(closed_ms) - _SHARED_L2_AFTER_MS:
            return True
    if want_open and str(row.get("open_source") or "").upper() == "RECOVERED_ON_STARTUP":
        opened_ms = int(row.get("opened_at_ms") or 0)
        # 仅在启动恢复登记时刻附近才可能缺初始 OPEN 事件；恢复后正常轮询期间若无 ADD 即未加仓
        if trade_ts_ms <= opened_ms + OPEN_PAD_BEFORE_MS:
            has_regular_open = any(
                str(ev.get("event_type") or "").upper() in ("OPEN", "ADD")
                and _event_leg_delta(ev, is_a=is_a) > 0
                for ev in evs
            )
            if not has_regular_open:
                return True
    return False


def _compute_trade_direction_weights(
    active: list[tuple[str, _LegSpec]],
    row_by_id: Mapping[str, Mapping[str, Any]],
    events_by_round: Mapping[str, list[Mapping[str, Any]]],
    *,
    trade_ts_ms: int,
    trade_side: str,
    overlap_start_ms: int,
    overlap_end_ms: int,
) -> dict[str, float]:
    """共享腿单笔成交的 3 级非对称因果时间窗 + 按开/平方向同量纲权重计算（吸收 P0-1）。"""
    unique_by_rid: dict[str, _LegSpec] = {rid: sp for rid, sp in active}
    want_open_by_rid: dict[str, bool] = {
        rid: (trade_side == sp.open_side) for rid, sp in unique_by_rid.items()
    }
    dir_vols_by_rid: dict[str, list[tuple[int, bool, float]]] = {}
    force_l3 = False
    for rid, sp in unique_by_rid.items():
        row = row_by_id[rid]
        evs = events_by_round.get(rid, [])
        is_a = sp.leg == "A"
        dir_vols_by_rid[rid] = _extract_event_directional_volumes(row, evs, is_a=is_a)
        if _round_lacks_events_for_direction(
            row,
            evs,
            is_a=is_a,
            want_open=want_open_by_rid[rid],
            trade_ts_ms=trade_ts_ms,
        ):
            force_l3 = True

    def _sum_window(lo: int, hi: int, *, same_dir_only: bool) -> dict[str, float]:
        res: dict[str, float] = {}
        for rid in unique_by_rid:
            want_open = want_open_by_rid[rid]
            total = 0.0
            for ts, is_ev_open, vol in dir_vols_by_rid[rid]:
                if lo <= ts <= hi and (not same_dir_only or is_ev_open == want_open):
                    total += vol
            res[rid] = total
        return res

    if not force_l3:
        # L1 因果紧窗 [trade_ts - 15s, trade_ts + 90s]
        w_l1 = _sum_window(
            trade_ts_ms - _SHARED_L1_BEFORE_MS,
            trade_ts_ms + _SHARED_L1_AFTER_MS,
            same_dir_only=True,
        )
        if sum(w_l1.values()) > 0:
            return w_l1

        # L2 单向延迟窗 [trade_ts - 45s, trade_ts + 600s]（不向左回看历史独立事件）
        w_l2 = _sum_window(
            trade_ts_ms - _SHARED_L2_BEFORE_MS,
            trade_ts_ms + _SHARED_L2_AFTER_MS,
            same_dir_only=True,
        )
        if sum(w_l2.values()) > 0:
            return w_l2

    # L3 交集窗同向累计成交额回退
    l3_lo = overlap_start_ms - OPEN_PAD_BEFORE_MS
    l3_hi = overlap_end_ms + CLOSE_PAD_AFTER_MS
    w_l3_dir = _sum_window(l3_lo, l3_hi, same_dir_only=True)
    if sum(w_l3_dir.values()) > 0:
        if not force_l3 or all(v > 0 for v in w_l3_dir.values()):
            return w_l3_dir

    # L3 兜底：交集窗双向累计成交额（任一轮缺事件且为 force_l3 时直接退 peak_notional）
    w_l3_both = _sum_window(l3_lo, l3_hi, same_dir_only=False)
    if sum(w_l3_both.values()) > 0 and (not force_l3 or all(v > 0 for v in w_l3_both.values())):
        return w_l3_both

    # 终极兜底：peak_notional_usdt（全 0 则均分）
    w_peak = {
        rid: max(0.0, float(row_by_id[rid].get("peak_notional_usdt") or 0.0))
        for rid in unique_by_rid
    }
    if sum(w_peak.values()) > 0:
        return w_peak
    return {rid: 1.0 for rid in unique_by_rid}


def _compute_funding_timestamp_weights(
    active: list[tuple[str, _LegSpec]],
    row_by_id: Mapping[str, Mapping[str, Any]],
    events_by_round: Mapping[str, list[Mapping[str, Any]]],
    *,
    funding_ts_ms: int,
) -> dict[str, float]:
    """资金费按单笔时间戳精确查找最新持仓名义分摊（吸收 P1-1：已平归零严禁复活兜底）。"""
    unique_by_rid: dict[str, _LegSpec] = {rid: sp for rid, sp in active}
    weights: dict[str, float] = {}
    cutoff_ms = funding_ts_ms + _FUNDING_EVENT_LOOKAHEAD_MS

    for rid, sp in unique_by_rid.items():
        row = row_by_id[rid]
        is_a = sp.leg == "A"
        evs = events_by_round.get(rid, [])
        row_fallback_px = _to_float(row.get("last_avg_open_a" if is_a else "last_avg_open_b")) or _to_float(
            row.get("open_avg_a" if is_a else "open_avg_b")
        )
        seen_event = False
        last_notional = 0.0
        last_non_null_avg: float | None = None

        for ev in evs:
            ts = _to_ms(ev.get("observed_at_ms"))
            if ts is None or ts > cutoff_ms:
                continue
            seen_event = True
            ev_avg = _to_float(ev.get("avg_open_a" if is_a else "avg_open_b"))
            if ev_avg is not None and ev_avg > 0:
                last_non_null_avg = ev_avg
            qty = abs(float(_to_float(ev.get("qty_a_after" if is_a else "qty_b_after")) or 0.0))
            if qty <= 1e-12:
                # 明确已平仓归零：权重置 0.0，绝不复活
                last_notional = 0.0
            else:
                px = ev_avg if (ev_avg is not None and ev_avg > 0) else (last_non_null_avg or row_fallback_px)
                if px is not None and px > 0:
                    last_notional = qty * px
                else:
                    last_notional = max(0.0, float(_to_float(ev.get("notional_after")) or 0.0) * 0.5)

        if seen_event:
            weights[rid] = last_notional
        else:
            # 仅在完全未见过该时刻之前的事件时，才用 peak_notional * 0.5 兜底
            weights[rid] = max(0.0, float(row.get("peak_notional_usdt") or 0.0) * 0.5)

    return weights


def _settle_shared_leg_moving_avg(
    row: Mapping[str, Any],
    *,
    lg: Literal["A", "B"],
    slices: list[dict[str, Any]],
    events: list[Mapping[str, Any]],
) -> tuple[float, float | None, float | None, str | None]:
    """共享腿按时间序移动加权平均子账本（吸收 P0-2：禁用合仓 rpnl，独立推进 pos_qty/avg_cost）。

    返回 (leg_trade_pnl, eff_open_avg, eff_close_avg, gate_error)。
    """
    is_a = lg == "A"
    opened_at_ms = int(row.get("opened_at_ms") or 0)
    is_recovered = str(row.get("open_source") or "").upper() == "RECOVERED_ON_STARTUP"

    # 参考成交价（用于倍率门禁校验 0.2 < ref_price / fallback_avg < 5.0）
    ref_price: float | None = next((float(s["price"]) for s in slices if float(s["price"]) > 0), None)

    pos_qty = 0.0
    avg_cost: float | None = None
    init_avg_valid: float | None = None
    skip_pre_open_pad = False

    if is_recovered:
        init_qty: float | None = None
        init_avg: float | None = None
        for ev in events:
            if str(ev.get("event_type") or "").upper() == "RECOVERED_OPEN":
                init_qty = abs(_to_float(ev.get("qty_a_after" if is_a else "qty_b_after")) or 0.0)
                init_avg = _to_float(ev.get("avg_open_a" if is_a else "avg_open_b"))
                break
        if init_qty is None or init_qty <= 0 or init_avg is None or init_avg <= 0:
            snap = _safe_json_loads(row.get("open_snapshot_json"))
            card_meta = snap.get("card") if isinstance(snap.get("card"), dict) else {}
            if init_qty is None or init_qty <= 0:
                init_qty = abs(
                    _to_float(card_meta.get("qty_a" if is_a else "qty_b"))
                    or _to_float(snap.get("qty_a" if is_a else "qty_b"))
                    or 0.0
                )
            if init_avg is None or init_avg <= 0:
                init_avg = (
                    _to_float(card_meta.get("avg_open_a" if is_a else "avg_open_b"))
                    or _to_float(snap.get("avg_open_a" if is_a else "avg_open_b"))
                    or _to_float(row.get("open_avg_a" if is_a else "open_avg_b"))
                )
        if init_qty is not None and init_qty > 0 and init_avg is not None and init_avg > 0:
            ratio_ok = True
            if ref_price is not None and ref_price > 0:
                ratio = ref_price / init_avg
                ratio_ok = _COST_RATIO_GATE_MIN < ratio < _COST_RATIO_GATE_MAX
            if ratio_ok:
                pos_qty = float(init_qty)
                avg_cost = float(init_avg)
                init_avg_valid = float(init_avg)
                skip_pre_open_pad = True

    row_fallback_avg = _to_float(row.get("open_avg_a" if is_a else "open_avg_b")) or _to_float(
        row.get("last_avg_open_a" if is_a else "last_avg_open_b")
    )

    trade_pnl = 0.0
    open_qty_sum = 0.0
    open_cost_sum = 0.0
    close_qty_sum = 0.0
    close_cost_sum = 0.0
    gate_error: str | None = None

    if init_avg_valid is not None and pos_qty > 0:
        open_qty_sum = pos_qty
        open_cost_sum = pos_qty * init_avg_valid

    for sl in slices:
        ts = int(sl["ts"])
        q = float(sl["qty"])
        px = float(sl["price"])
        if q <= 0 or px <= 0:
            continue
        # 启动恢复底仓已涵盖 opened_at_ms 之前的所有历史开/平仓，pad 窗内重启前成交一律跳过
        if skip_pre_open_pad and ts < opened_at_ms:
            continue
        if sl["is_open"]:
            if pos_qty <= 1e-12 or avg_cost is None:
                avg_cost = px
            else:
                avg_cost = (pos_qty * avg_cost + q * px) / (pos_qty + q)
            pos_qty += q
            open_qty_sum += q
            open_cost_sum += q * px
        else:
            close_qty_sum += q
            close_cost_sum += q * px
            cost_basis = avg_cost if (avg_cost is not None and avg_cost > 0) else None
            if cost_basis is None:
                if row_fallback_avg is not None and row_fallback_avg > 0:
                    ratio = px / row_fallback_avg
                    if _COST_RATIO_GATE_MIN < ratio < _COST_RATIO_GATE_MAX:
                        cost_basis = row_fallback_avg
                    else:
                        gate_error = (
                            f"{lg}腿共享仓缺开仓成本且兜底均价量纲异常(ratio={ratio:.2f})，已拒绝强算"
                        )
                        continue
                else:
                    gate_error = f"{lg}腿共享仓缺有效开仓成本，已拒绝强算价差盈亏"
                    continue
            # 溢出量继续按当前有效 avg_cost 结算不截断，且不把 avg_cost 清零
            pnl_delta = (px - cost_basis) * q if is_a else (cost_basis - px) * q
            trade_pnl += pnl_delta
            pos_qty = max(0.0, pos_qty - q)

    eff_open_avg = (open_cost_sum / open_qty_sum) if open_qty_sum > 0 else init_avg_valid
    eff_close_avg = (close_cost_sum / close_qty_sum) if close_qty_sum > 0 else None
    return trade_pnl, eff_open_avg, eff_close_avg, gate_error


def _convert_coin_to_usdt(
    amount: float,
    coin: str,
    *,
    price_lookup: PriceLookupFn | None,
) -> tuple[float | None, bool]:
    """将手续费/资费币种折算为 USDT；未知非稳定币返回 (None, True) 严禁冒充 1:1。"""
    c = (coin or "").strip().upper()
    if not c or c in STABLE_COINS:
        return amount, False
    if price_lookup is not None:
        px = price_lookup(c)
        if px is not None and isfinite(px) and px > 0:
            return amount * px, False
    return None, True


def _sanitize_http_error(endpoint_label: str, status_code: int) -> GateCrossExApiError:
    if status_code in (401, 403):
        return GateCrossExApiError(
            f"Gate CrossEx {endpoint_label} 鉴权失败或缺少只读权限 (HTTP {status_code})",
            status_code=status_code,
            error_kind="auth_error",
            retryable=False,
        )
    if status_code == 429:
        return GateCrossExApiError(
            f"Gate CrossEx {endpoint_label} 触发限频 (HTTP 429)",
            status_code=status_code,
            error_kind="rate_limited",
            retryable=True,
        )
    return GateCrossExApiError(
        f"Gate CrossEx {endpoint_label} 接口异常 (HTTP {status_code})",
        status_code=status_code,
        error_kind="error",
        retryable=status_code >= 500,
    )


async def resolve_gate_crossex_credentials(
    account_connection_service: Any,
    settings: Any = None,
) -> ResolvedCrossExCreds:
    """严格仅从 account_connections 读取已启用的 exchange='gate_crossex' 只读凭据（零 env 混用、零写 Key）。"""
    if account_connection_service is None or not getattr(account_connection_service, "storage_ready", False):
        return ResolvedCrossExCreds(
            status="unconfigured",
            message="账户连接存储未就绪，请先配置 Gate CrossEx 纯只读 API Key",
        )
    list_fn = getattr(account_connection_service, "list_enabled_connections_with_credentials", None)
    if not callable(list_fn):
        return ResolvedCrossExCreds(
            status="unconfigured",
            message="账户连接服务不支持凭据读取",
        )
    try:
        pairs = list(await list_fn())
    except Exception:  # noqa: BLE001
        return ResolvedCrossExCreds(
            status="error",
            message="读取账户连接失败",
        )

    gc_pairs: list[tuple[Any, AccountConnectionSecretPayload]] = [
        (conn, creds)
        for conn, creds in pairs
        if getattr(conn, "enabled", False)
        and getattr(conn, "exchange", None) == AccountConnectionExchange.GATE_CROSSEX
        and creds.api_key
        and creds.api_secret
    ]
    if not gc_pairs:
        return ResolvedCrossExCreds(
            status="unconfigured",
            message="未配置已启用的 Gate CrossEx 纯只读 API Key，请前往「账户连接」添加",
        )

    target_conn_id = str(getattr(settings, "gate_crossex_account_connection_id", "") or "").strip()
    if target_conn_id:
        matched = next((p for p in gc_pairs if str(getattr(p[0], "id", "")) == target_conn_id), None)
        if matched is None:
            return ResolvedCrossExCreds(
                status="misconfigured",
                message="指定的 Gate CrossEx 账户连接不存在或未启用，已拒绝回退其他账号",
            )
        conn, creds = matched
        return ResolvedCrossExCreds(
            status="ok",
            message="ok",
            account_label=str(getattr(conn, "account_label", "") or "Gate CrossEx"),
            api_key=creds.api_key,
            api_secret=creds.api_secret,
        )

    if len(gc_pairs) >= 2:
        return ResolvedCrossExCreds(
            status="ambiguous_account",
            message=f"检测到 {len(gc_pairs)} 个启用的 Gate CrossEx 连接，为防串账已停止自动猜测",
        )

    conn, creds = gc_pairs[0]
    return ResolvedCrossExCreds(
        status="ok",
        message="ok",
        account_label=str(getattr(conn, "account_label", "") or "Gate CrossEx"),
        api_key=creds.api_key,
        api_secret=creds.api_secret,
    )


async def resolve_bitget_credentials(
    account_connection_service: Any,
) -> ResolvedBitgetCreds:
    """严格仅从 account_connections 读取已启用的 exchange='bitget' 只读凭据（零 env 混用、防串账）。"""
    if account_connection_service is None or not getattr(account_connection_service, "storage_ready", False):
        return ResolvedBitgetCreds(
            status="unconfigured",
            message="未配置已启用的 Bitget 纯只读 API Key",
        )
    list_fn = getattr(account_connection_service, "list_enabled_connections_with_credentials", None)
    if not callable(list_fn):
        return ResolvedBitgetCreds(
            status="unconfigured",
            message="账户连接服务不支持凭据读取",
        )
    try:
        pairs = list(await list_fn())
    except Exception:  # noqa: BLE001
        return ResolvedBitgetCreds(
            status="error",
            message="读取 Bitget 账户连接失败",
        )

    bg_pairs: list[tuple[Any, AccountConnectionSecretPayload]] = [
        (conn, creds)
        for conn, creds in pairs
        if getattr(conn, "enabled", False)
        and getattr(conn, "exchange", None) == AccountConnectionExchange.BITGET
        and creds.api_key
        and creds.api_secret
        and creds.passphrase
    ]
    if not bg_pairs:
        return ResolvedBitgetCreds(
            status="unconfigured",
            message="未配置已启用的 Bitget 纯只读 API Key",
        )
    if len(bg_pairs) >= 2:
        return ResolvedBitgetCreds(
            status="ambiguous_account",
            message=f"检测到 {len(bg_pairs)} 个启用的 Bitget 连接，为防串账已停止自动猜测",
        )
    conn, creds = bg_pairs[0]
    return ResolvedBitgetCreds(
        status="ok",
        message="ok",
        account_label=str(getattr(conn, "account_label", "") or "Bitget"),
        api_key=creds.api_key,
        api_secret=creds.api_secret,
        passphrase=creds.passphrase,
    )


class GateCrossExReconcilerAdapter:
    """Gate CrossEx v4 纯只读历史对账适配器（复用 position_liq_fetchers 同款 HMAC-SHA512）。"""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        base_url: str = GATE_API_BASE,
        max_pages: int = MAX_HISTORY_PAGES,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self._http_client = http_client
        self._timeout = timeout
        self._base_url = base_url.rstrip("/")
        self._max_pages = max(1, int(max_pages))
        self._sleep_fn = sleep_fn

    async def _signed_get_list(
        self,
        client: httpx.AsyncClient,
        *,
        path_suffix: str,
        endpoint_label: str,
        params: dict[str, Any],
        creds: ResolvedCrossExCreds,
    ) -> list[dict[str, Any]]:
        full_path = f"/api/v4{path_suffix}"
        qs = urlencode([(k, v) for k, v in params.items() if v is not None])
        url = f"{self._base_url}{path_suffix}" + (f"?{qs}" if qs else "")

        for attempt in range(2):
            headers = gate_v4_sign_headers(
                creds.api_key,
                creds.api_secret,
                "GET",
                full_path,
                qs,
            )
            try:
                resp = await client.get(url, headers=headers, timeout=self._timeout)
            except (httpx.HTTPError, TimeoutError) as exc:
                if attempt == 0:
                    await self._sleep_fn(0.8)
                    continue
                raise GateCrossExApiError(
                    f"Gate CrossEx {endpoint_label} 网络异常: {type(exc).__name__}",
                    error_kind="error",
                    retryable=True,
                ) from None

            if resp.status_code == 429 and attempt == 0:
                raw_retry = resp.headers.get("Retry-After", "")
                delay = _to_float(raw_retry)
                await self._sleep_fn(min(MAX_RATE_LIMIT_SLEEP_S, max(0.5, delay if delay is not None else 1.0)))
                continue
            if resp.status_code != 200:
                raise _sanitize_http_error(endpoint_label, resp.status_code)
            try:
                payload = resp.json()
            except ValueError:
                raise GateCrossExApiError(
                    f"Gate CrossEx {endpoint_label} 响应 JSON 无效",
                    error_kind="error",
                    retryable=False,
                ) from None
            if not isinstance(payload, list):
                raise GateCrossExApiError(
                    f"Gate CrossEx {endpoint_label} 响应格式无效（期望列表）",
                    error_kind="error",
                    retryable=False,
                )
            return [row for row in payload if isinstance(row, dict)]
        raise GateCrossExApiError(f"Gate CrossEx {endpoint_label} 重试耗尽", retryable=True)

    async def _fetch_windowed(
        self,
        client: httpx.AsyncClient,
        *,
        path_suffix: str,
        endpoint_label: str,
        start_ms: int,
        end_ms: int,
        creds: ResolvedCrossExCreds,
        extra_params: dict[str, Any] | None = None,
        dedup_key: Callable[[dict[str, Any]], str | None],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        left = max(0, int(start_ms))
        final_end = max(left, int(end_ms))

        while left <= final_end:
            right = min(final_end, left + MAX_HISTORY_WINDOW_MS)
            for page in range(1, self._max_pages + 1):
                params: dict[str, Any] = {
                    "page": page,
                    "limit": HISTORY_PAGE_LIMIT,
                    "from": left,
                    "to": right,
                }
                if extra_params:
                    params.update(extra_params)
                batch = await self._signed_get_list(
                    client,
                    path_suffix=path_suffix,
                    endpoint_label=endpoint_label,
                    params=params,
                    creds=creds,
                )
                for row in batch:
                    key = dedup_key(row)
                    if key is not None:
                        if key in seen:
                            continue
                        seen.add(key)
                    out.append(row)
                if len(batch) < HISTORY_PAGE_LIMIT:
                    break
            else:
                raise GateCrossExApiError(
                    f"Gate CrossEx {endpoint_label} 分页超过上限({self._max_pages}页)，为防截断已中止",
                    error_kind="error",
                    retryable=False,
                )
            left = right + 1
        return out

    async def fetch_bundle(
        self,
        *,
        start_ms: int,
        end_ms: int,
        creds: ResolvedCrossExCreds,
    ) -> ReconcileBundle:
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._timeout)
        try:
            raw_trades, raw_book, raw_pos = await asyncio.gather(
                self._fetch_windowed(
                    client,
                    path_suffix="/crossex/history_trades",
                    endpoint_label="成交历史",
                    start_ms=start_ms,
                    end_ms=end_ms,
                    creds=creds,
                    dedup_key=lambda r: str(r.get("transaction_id") or "") or None,
                ),
                self._fetch_windowed(
                    client,
                    path_suffix="/crossex/account_book",
                    endpoint_label="账本流水",
                    start_ms=start_ms,
                    end_ms=end_ms,
                    creds=creds,
                    dedup_key=lambda r: str(r.get("id") or "") or None,
                ),
                self._fetch_windowed(
                    client,
                    path_suffix="/crossex/history_positions",
                    endpoint_label="历史仓位",
                    start_ms=start_ms,
                    end_ms=end_ms,
                    creds=creds,
                    dedup_key=lambda r: (
                        f"{r.get('position_id')}|{r.get('update_time')}|{r.get('closed_type')}"
                        if r.get("position_id") is not None
                        else None
                    ),
                ),
            )
        finally:
            if owns_client:
                await client.aclose()

        return ReconcileBundle(
            trades=_parse_trades(raw_trades),
            book_rows=_parse_book_rows(raw_book),
            pos_history=_parse_pos_history(raw_pos),
        )

    async def fetch_pos_history_only(
        self,
        *,
        start_ms: int,
        end_ms: int,
        creds: ResolvedCrossExCreds,
    ) -> list[_ParsedPosHistory]:
        """仅单端点分段只读拉取 /crossex/history_positions（90 天仅 3 次 GET，保护后端内存）。"""
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._timeout)
        try:
            raw_pos = await self._fetch_windowed(
                client,
                path_suffix="/crossex/history_positions",
                endpoint_label="历史仓位",
                start_ms=start_ms,
                end_ms=end_ms,
                creds=creds,
                dedup_key=lambda r: (
                    f"{r.get('position_id')}|{r.get('update_time')}|{r.get('closed_type')}"
                    if r.get("position_id") is not None
                    else None
                ),
            )
        finally:
            if owns_client:
                await client.aclose()
        return _parse_pos_history(raw_pos)


def _extract_quote_coin_from_bitget_symbol(raw_symbol: str, category: str = "") -> str:
    upper = raw_symbol.strip().upper()
    for quote in ("USDT", "USDC", "USD"):
        if upper.endswith(quote) and len(upper) > len(quote):
            return quote
    cat_u = category.strip().upper()
    if "USDT" in cat_u:
        return "USDT"
    if "USDC" in cat_u:
        return "USDC"
    return ""


def _parse_bitget_uta_trades(raw_rows: list[dict[str, Any]], *, market_type: str) -> list[_ParsedTrade]:
    out: list[_ParsedTrade] = []
    for row in raw_rows:
        raw_sym = str(row.get("symbol") or "").strip().upper()
        if not raw_sym:
            continue
        base, _raw_mult = extract_canonical_base_and_multiplier(raw_sym)
        if not base:
            continue
        canon_base, _alias_mult = _canonicalize_with_aliases(base, "bitget", "", market_type)
        qty = _to_float(row.get("execQty"))
        price = _to_float(row.get("execPrice"))
        ts = _to_ms(row.get("createdTime")) or _to_ms(row.get("execTime")) or _to_ms(row.get("updatedTime"))
        side = str(row.get("side") or "").strip().upper()
        if qty is None or qty <= 0 or price is None or price <= 0 or ts is None or side not in ("BUY", "SELL"):
            continue
        pos_side = str(row.get("posSide") or row.get("holdSide") or "").strip().upper()
        if pos_side not in ("LONG", "SHORT"):
            tside = str(row.get("tradeSide") or "").strip().lower()
            if "long" in tside:
                pos_side = "LONG"
            elif "short" in tside:
                pos_side = "SHORT"
            elif tside == "open":
                pos_side = "LONG" if side == "BUY" else "SHORT"
            elif tside == "close":
                pos_side = "LONG" if side == "SELL" else "SHORT"
            else:
                pos_side = ""

        # Bitget UTA v3 feeDetail: 按币种逐项保留（严禁异币种直接相加冒充 USDT）
        fee_items_list: list[tuple[str, float]] = []
        fee_detail = row.get("feeDetail")
        if isinstance(fee_detail, list) and fee_detail:
            for fd in fee_detail:
                if not isinstance(fd, dict):
                    continue
                fv = _to_float(fd.get("fee"))
                if fv is None:
                    continue
                fc = str(fd.get("feeCoin") or "USDT").strip().upper() or "USDT"
                fee_items_list.append((fc, fv))
        else:
            fv = _to_float(row.get("fee"))
            fc = str(row.get("feeCoin") or "USDT").strip().upper() or "USDT"
            if fv is not None:
                fee_items_list.append((fc, fv))

        first_coin = fee_items_list[0][0] if fee_items_list else "USDT"
        first_fee = fee_items_list[0][1] if len(fee_items_list) == 1 else sum(v for _, v in fee_items_list)

        rpnl = _to_float(row.get("execPnl"))
        out.append(
            _ParsedTrade(
                transaction_id=f"bg:{row.get('execId') or ''}",
                order_id=str(row.get("orderId") or ""),
                symbol=raw_sym,
                sub_exchange="bitget",
                dex="",
                market_type=market_type,
                canonical_base=canon_base,
                business_type="SPOT" if market_type == "spot" else "FUTURE",
                side=side,
                position_side=pos_side,
                qty=qty,
                price=price,
                fx_rate=1.0,
                fee=first_fee,
                fee_coin=first_coin,
                rpnl=rpnl,
                create_time_ms=ts,
                explicit_dex=False,
                venue_source="direct_bitget",
                fee_items=tuple(fee_items_list),
            )
        )
    out.sort(key=lambda t: (t.create_time_ms, t.transaction_id))
    return out


def _parse_bitget_uta_book_rows(raw_rows: list[dict[str, Any]], *, market_type: str = "future") -> list[_ParsedBookRow]:
    """解析 Bitget UTA v3 financial-records（仅归集资金费 SETTLE_FEE/FUNDING_FEE 与强平费，绝不双计成交手续费）。"""
    out: list[_ParsedBookRow] = []
    for row in raw_rows:
        raw_type = str(row.get("type") or "").strip().upper()
        if not raw_type:
            continue
        if "SETTLE_FEE" in raw_type or "FUNDING_FEE" in raw_type or "DIVIDEND" in raw_type:
            stmt_type = "FUNDING_FEE"
        elif "LIQUIDATION_FEE" in raw_type or "LIQ_FEE" in raw_type:
            stmt_type = "LIQUIDATION_FEE"
        else:
            # OPEN_LONG / CLOSE_LONG / OPEN_SHORT / CLOSE_SHORT / TRANSFER 等绝不混入
            continue
        raw_sym = str(row.get("symbol") or "").strip().upper()
        if not raw_sym:
            continue
        base, _raw_mult = extract_canonical_base_and_multiplier(raw_sym)
        if not base:
            continue
        canon_base, _alias_mult = _canonicalize_with_aliases(base, "bitget", "", market_type)
        amount = _to_float(row.get("amount"))
        ts = _to_ms(row.get("ts")) or _to_ms(row.get("createdTime"))
        if amount is None or ts is None:
            continue
        out.append(
            _ParsedBookRow(
                record_id=f"bg:{row.get('id') or ''}",
                statement_type=stmt_type,
                exchange_type="BITGET",
                coin=str(row.get("coin") or "USDT").strip().upper() or "USDT",
                symbol=raw_sym,
                sub_exchange="bitget",
                dex="",
                market_type=market_type,
                canonical_base=canon_base,
                change=amount,
                create_time_ms=ts,
                explicit_dex=False,
                venue_source="direct_bitget",
            )
        )
    out.sort(key=lambda b: (b.create_time_ms, b.record_id))
    return out


def _parse_bitget_uta_pos_history(raw_rows: list[dict[str, Any]]) -> list[_ParsedPosHistory]:
    """解析 Bitget UTA v3 /api/v3/position/history-position（openFeeTotal/closeFeeTotal 负为支出，取反对齐系统正支出/负返佣符号）。"""
    out: list[_ParsedPosHistory] = []
    for row in raw_rows:
        raw_sym = str(row.get("symbol") or "").strip().upper()
        if not raw_sym:
            continue
        cat = str(row.get("category") or "").strip().upper()
        market_type = "spot" if cat == "SPOT" else "future"
        base, raw_mult = extract_canonical_base_and_multiplier(raw_sym)
        if not base:
            continue
        raw_mult = raw_mult if raw_mult > 0 else 1.0
        canon_base, alias_mult = _canonicalize_with_aliases(base, "bitget", "", market_type)
        eff_mult = alias_mult / raw_mult if raw_mult > 0 else alias_mult

        c_ts = _to_ms(row.get("createdTime")) or _to_ms(row.get("updatedTime"))
        u_ts = _to_ms(row.get("updatedTime")) or c_ts
        if c_ts is None or u_ts is None:
            continue
        pos_side = str(row.get("posSide") or "").strip().upper()
        if pos_side not in ("LONG", "SHORT"):
            pos_side = ""

        open_avg = _to_float(row.get("openPriceAvg"))
        close_avg = _to_float(row.get("closePriceAvg"))
        close_qty = _to_float(row.get("closeTotalPos"))
        open_qty = _to_float(row.get("openTotalPos"))
        closed_value = (
            close_qty * close_avg
            if (close_qty is not None and close_avg is not None and close_qty > 0 and close_avg > 0)
            else None
        )
        # Bitget UTA 实盘实锤：openFeeTotal / closeFeeTotal 负数为手续费支出，正数为返佣 -> 取反转为系统正支出/负返佣
        ofee = _to_float(row.get("openFeeTotal")) or 0.0
        cfee = _to_float(row.get("closeFeeTotal")) or 0.0
        fee_cost = -(ofee + cfee)
        quote_coin = _extract_quote_coin_from_bitget_symbol(raw_sym, cat)

        out.append(
            _ParsedPosHistory(
                position_id=str(row.get("positionId") or ""),
                symbol=raw_sym,
                sub_exchange="bitget",
                dex="",
                market_type=market_type,
                canonical_base=canon_base,
                closed_type="COMPLETE_CLOSED",
                closed_pnl=_to_float(row.get("cumRealisedPnl")),
                open_avg_price=open_avg,
                closed_avg_price=close_avg,
                closed_qty=close_qty,
                fee=fee_cost,
                liq_fee=0.0,
                funding_fee=_to_float(row.get("totalFunding")) or 0.0,
                position_side=pos_side,
                create_time_ms=c_ts,
                update_time_ms=u_ts,
                explicit_dex=False,
                closed_value=closed_value,
                max_position_qty=open_qty if open_qty is not None else close_qty,
                business_type="FUTURE" if market_type == "future" else "SPOT",
                quote_coin=quote_coin,
                raw_mult=raw_mult,
                price_multiplier=eff_mult,
                venue_source="direct_bitget",
            )
        )
    return out


class BitgetReconcilerAdapter:
    """Bitget UTA v3 纯只读历史对账适配器（复用 position_liq_fetchers 同款 HMAC-SHA256 签名）。"""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        base_url: str = BITGET_API_BASE,
        max_pages: int = _BITGET_UTA_MAX_PAGES,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self._http_client = http_client
        self._timeout = timeout
        self._base_url = base_url.rstrip("/")
        self._max_pages = max(1, int(max_pages))
        self._sleep_fn = sleep_fn

    async def _signed_get_page(
        self,
        client: httpx.AsyncClient,
        *,
        path: str,
        endpoint_label: str,
        params: dict[str, Any],
        creds: ResolvedBitgetCreds,
    ) -> tuple[list[dict[str, Any]], str | None]:
        qs = urlencode([(k, v) for k, v in params.items() if v is not None])
        req_path = f"{path}?{qs}" if qs else path
        url = f"{self._base_url}{req_path}"
        secret_payload = AccountConnectionSecretPayload(
            api_key=creds.api_key,
            api_secret=creds.api_secret,
            passphrase=creds.passphrase,
        )

        for attempt in range(2):
            headers = _bitget_sign_headers(secret_payload, "GET", req_path)
            try:
                resp = await client.get(url, headers=headers, timeout=self._timeout)
            except (httpx.HTTPError, TimeoutError) as exc:
                if attempt == 0:
                    await self._sleep_fn(0.8)
                    continue
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 网络异常: {type(exc).__name__}",
                    error_kind="error",
                    retryable=True,
                ) from None

            if resp.status_code == 429 and attempt == 0:
                await self._sleep_fn(1.0)
                continue
            if resp.status_code in (401, 403):
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 鉴权失败或缺少只读权限 (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                    error_kind="auth_error",
                    retryable=False,
                )
            try:
                payload = resp.json()
            except ValueError:
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 响应 JSON 无效 (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                    error_kind="error",
                    retryable=resp.status_code >= 500,
                ) from None

            if not isinstance(payload, dict):
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 响应格式无效",
                    status_code=resp.status_code,
                    error_kind="error",
                    retryable=False,
                )
            code = str(payload.get("code") or "")
            if code in _BITGET_RATE_LIMIT_CODES and attempt == 0:
                await self._sleep_fn(1.0)
                continue
            if code in _BITGET_AUTH_CODES:
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 鉴权失败 (code={code})",
                    status_code=resp.status_code,
                    error_kind="auth_error",
                    retryable=False,
                )
            if code in _BITGET_RATE_LIMIT_CODES:
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 触发限频 (code={code})",
                    status_code=resp.status_code,
                    error_kind="rate_limited",
                    retryable=True,
                )
            msg_text = str(payload.get("msg") or "")
            if code in _BITGET_CLASSIC_UNSUPPORTED_CODES or (
                resp.status_code == 400 and ("classic" in msg_text.lower() or "unified account" in msg_text.lower())
            ):
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 不支持当前经典账户模式（仅支持 UTA 统一账户 v3）",
                    status_code=resp.status_code,
                    error_kind="unsupported_account_mode",
                    retryable=False,
                )
            if resp.status_code != 200 or code != "00000":
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 接口异常 (HTTP {resp.status_code}, code={code or 'unknown'})",
                    status_code=resp.status_code,
                    error_kind="error",
                    retryable=resp.status_code >= 500,
                )
            data = payload.get("data")
            if isinstance(data, dict):
                raw_list = data.get("list")
                rows = [r for r in raw_list if isinstance(r, dict)] if isinstance(raw_list, list) else []
                cursor = str(data.get("cursor") or "").strip() or None
                return rows, cursor
            if isinstance(data, list):
                return [r for r in data if isinstance(r, dict)], None
            return [], None
        raise GateCrossExApiError(f"Bitget {endpoint_label} 重试耗尽", retryable=True)

    async def _fetch_windowed_cursor(
        self,
        client: httpx.AsyncClient,
        *,
        path: str,
        endpoint_label: str,
        category: str,
        start_ms: int,
        end_ms: int,
        creds: ResolvedBitgetCreds,
        dedup_key: Callable[[dict[str, Any]], str | None],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        left = max(0, int(start_ms))
        final_end = max(left, int(end_ms))

        while left <= final_end:
            right = min(final_end, left + MAX_HISTORY_WINDOW_MS)
            cursor: str | None = None
            seen_cursors: set[str] = set()
            for _page in range(self._max_pages):
                params: dict[str, Any] = {
                    "category": category,
                    "startTime": left,
                    "endTime": right,
                    "limit": _BITGET_UTA_PAGE_LIMIT,
                }
                if cursor:
                    params["cursor"] = cursor
                batch, next_cursor = await self._signed_get_page(
                    client,
                    path=path,
                    endpoint_label=endpoint_label,
                    params=params,
                    creds=creds,
                )
                added_in_page = 0
                for row in batch:
                    key = dedup_key(row)
                    if key is not None:
                        if key in seen_ids:
                            continue
                        seen_ids.add(key)
                    out.append(row)
                    added_in_page += 1
                if len(batch) < _BITGET_UTA_PAGE_LIMIT or not next_cursor or next_cursor in seen_cursors:
                    break
                if added_in_page == 0:
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                raise GateCrossExApiError(
                    f"Bitget {endpoint_label} 分页超过上限({self._max_pages}页)，为防截断已中止",
                    error_kind="error",
                    retryable=False,
                )
            left = right + 1
        return out

    async def fetch_bundle(
        self,
        *,
        start_ms: int,
        end_ms: int,
        creds: ResolvedBitgetCreds,
        include_spot: bool = False,
        include_usdc_futures: bool = False,
    ) -> ReconcileBundle:
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._timeout)
        try:
            task_meta: list[tuple[str, str, Any]] = [
                (
                    "fills",
                    "future",
                    self._fetch_windowed_cursor(
                        client,
                        path="/api/v3/trade/fills",
                        endpoint_label="UTA USDT 合约成交",
                        category="USDT-FUTURES",
                        start_ms=start_ms,
                        end_ms=end_ms,
                        creds=creds,
                        dedup_key=lambda r: str(r.get("execId") or "") or None,
                    ),
                ),
                (
                    "bills",
                    "future",
                    self._fetch_windowed_cursor(
                        client,
                        path="/api/v3/account/financial-records",
                        endpoint_label="UTA USDT 合约账本",
                        category="USDT-FUTURES",
                        start_ms=start_ms,
                        end_ms=end_ms,
                        creds=creds,
                        dedup_key=lambda r: str(r.get("id") or "") or None,
                    ),
                ),
                (
                    "pos",
                    "future",
                    self._fetch_windowed_cursor(
                        client,
                        path="/api/v3/position/history-position",
                        endpoint_label="UTA USDT 历史仓位",
                        category="USDT-FUTURES",
                        start_ms=start_ms,
                        end_ms=end_ms,
                        creds=creds,
                        dedup_key=lambda r: (
                            f"{r.get('positionId')}|{r.get('updatedTime')}"
                            if r.get("positionId") is not None
                            else None
                        ),
                    ),
                ),
            ]
            if include_usdc_futures:
                task_meta.extend(
                    [
                        (
                            "fills",
                            "future",
                            self._fetch_windowed_cursor(
                                client,
                                path="/api/v3/trade/fills",
                                endpoint_label="UTA USDC 合约成交",
                                category="USDC-FUTURES",
                                start_ms=start_ms,
                                end_ms=end_ms,
                                creds=creds,
                                dedup_key=lambda r: str(r.get("execId") or "") or None,
                            ),
                        ),
                        (
                            "bills",
                            "future",
                            self._fetch_windowed_cursor(
                                client,
                                path="/api/v3/account/financial-records",
                                endpoint_label="UTA USDC 合约账本",
                                category="USDC-FUTURES",
                                start_ms=start_ms,
                                end_ms=end_ms,
                                creds=creds,
                                dedup_key=lambda r: str(r.get("id") or "") or None,
                            ),
                        ),
                        (
                            "pos",
                            "future",
                            self._fetch_windowed_cursor(
                                client,
                                path="/api/v3/position/history-position",
                                endpoint_label="UTA USDC 历史仓位",
                                category="USDC-FUTURES",
                                start_ms=start_ms,
                                end_ms=end_ms,
                                creds=creds,
                                dedup_key=lambda r: (
                                    f"{r.get('positionId')}|{r.get('updatedTime')}"
                                    if r.get("positionId") is not None
                                    else None
                                ),
                            ),
                        ),
                    ]
                )
            if include_spot:
                task_meta.append(
                    (
                        "fills",
                        "spot",
                        self._fetch_windowed_cursor(
                            client,
                            path="/api/v3/trade/fills",
                            endpoint_label="UTA 现货成交",
                            category="SPOT",
                            start_ms=start_ms,
                            end_ms=end_ms,
                            creds=creds,
                            dedup_key=lambda r: str(r.get("execId") or "") or None,
                        ),
                    )
                )
            results = await asyncio.gather(*(t[2] for t in task_meta))
        finally:
            if owns_client:
                await client.aclose()

        trades: list[_ParsedTrade] = []
        book_rows: list[_ParsedBookRow] = []
        pos_rows: list[_ParsedPosHistory] = []
        for (kind, mtype, _coro), rows in zip(task_meta, results, strict=True):
            if kind == "fills":
                trades.extend(_parse_bitget_uta_trades(rows, market_type=mtype))
            elif kind == "bills":
                book_rows.extend(_parse_bitget_uta_book_rows(rows, market_type=mtype))
            elif kind == "pos":
                pos_rows.extend(_parse_bitget_uta_pos_history(rows))
        trades.sort(key=lambda t: (t.create_time_ms, t.transaction_id))
        book_rows.sort(key=lambda b: (b.create_time_ms, b.record_id))
        return ReconcileBundle(
            trades=trades,
            book_rows=book_rows,
            pos_history=pos_rows,
        )

    async def fetch_pos_history_only(
        self,
        *,
        start_ms: int,
        end_ms: int,
        creds: ResolvedBitgetCreds,
    ) -> list[_ParsedPosHistory]:
        """仅单端点分段只读拉取 Bitget UTA /api/v3/position/history-position（USDT-FUTURES + USDC-FUTURES）。"""
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._timeout)
        try:
            usdt_rows, usdc_rows = await asyncio.gather(
                self._fetch_windowed_cursor(
                    client,
                    path="/api/v3/position/history-position",
                    endpoint_label="UTA USDT 历史仓位",
                    category="USDT-FUTURES",
                    start_ms=start_ms,
                    end_ms=end_ms,
                    creds=creds,
                    dedup_key=lambda r: (
                        f"{r.get('positionId')}|{r.get('updatedTime')}"
                        if r.get("positionId") is not None
                        else None
                    ),
                ),
                self._fetch_windowed_cursor(
                    client,
                    path="/api/v3/position/history-position",
                    endpoint_label="UTA USDC 历史仓位",
                    category="USDC-FUTURES",
                    start_ms=start_ms,
                    end_ms=end_ms,
                    creds=creds,
                    dedup_key=lambda r: (
                        f"{r.get('positionId')}|{r.get('updatedTime')}"
                        if r.get("positionId") is not None
                        else None
                    ),
                ),
            )
        finally:
            if owns_client:
                await client.aclose()
        return _parse_bitget_uta_pos_history([*usdt_rows, *usdc_rows])


def _parse_trades(raw_rows: list[dict[str, Any]]) -> list[_ParsedTrade]:
    out: list[_ParsedTrade] = []
    for row in raw_rows:
        ident = _parse_crossex_symbol_identity(row, is_book=False)
        if ident is None:
            continue
        sub_ex, dex, market_type, canon_base, _raw_mult, explicit_dex = ident
        qty = _to_float(row.get("qty"))
        price = _to_float(row.get("price"))
        ts = _to_ms(row.get("create_time"))
        side = str(row.get("side") or "").strip().upper()
        if qty is None or qty <= 0 or price is None or price <= 0 or ts is None or side not in ("BUY", "SELL"):
            continue
        btype = str(row.get("business_type") or "").strip().upper()
        fx = _to_float(row.get("fx_rate"))
        if fx is None or fx <= 0:
            fx = 1.0
        pos_side = str(row.get("position_side") or "").strip().upper()
        if pos_side not in ("LONG", "SHORT"):
            pos_side = ""
        fee = _to_float(row.get("fee"))
        out.append(
            _ParsedTrade(
                transaction_id=str(row.get("transaction_id") or ""),
                order_id=str(row.get("order_id") or ""),
                symbol=str(row.get("symbol") or ""),
                sub_exchange=sub_ex,
                dex=dex,
                market_type=market_type,
                canonical_base=canon_base,
                business_type=btype,
                side=side,
                position_side=pos_side,
                qty=qty,
                price=price,
                fx_rate=fx,
                fee=fee if fee is not None else 0.0,
                fee_coin=str(row.get("fee_coin") or "USDT").strip().upper() or "USDT",
                rpnl=_to_float(row.get("rpnl")),
                create_time_ms=ts,
                explicit_dex=explicit_dex,
            )
        )
    out.sort(key=lambda t: (t.create_time_ms, t.transaction_id))
    return out


def _parse_book_rows(raw_rows: list[dict[str, Any]]) -> list[_ParsedBookRow]:
    out: list[_ParsedBookRow] = []
    for row in raw_rows:
        stmt_type = str(row.get("statement_type") or "").strip().upper()
        if stmt_type not in _FUNDING_STATEMENT_TYPES and stmt_type not in _FEE_ONLY_STATEMENT_TYPES:
            # 严格隔离：TRANSACTION / TRADING_FEE / TRANSFER_* / CORPORATE_ACTION 等绝不混入
            continue
        ident = _parse_crossex_symbol_identity(row, is_book=True)
        if ident is None:
            continue
        sub_ex, dex, market_type, canon_base, _raw_mult, explicit_dex = ident
        change = _to_float(row.get("change"))
        ts = _to_ms(row.get("create_time"))
        if change is None or ts is None:
            continue
        out.append(
            _ParsedBookRow(
                record_id=str(row.get("id") or ""),
                statement_type=stmt_type,
                exchange_type=str(row.get("exchange_type") or "").strip().upper(),
                coin=str(row.get("coin") or "").strip().upper(),
                symbol=str(row.get("symbol") or ""),
                sub_exchange=sub_ex,
                dex=dex,
                market_type=market_type,
                canonical_base=canon_base,
                change=change,
                create_time_ms=ts,
                explicit_dex=explicit_dex,
            )
        )
    out.sort(key=lambda b: (b.create_time_ms, b.record_id))
    return out


def _parse_pos_history(raw_rows: list[dict[str, Any]]) -> list[_ParsedPosHistory]:
    out: list[_ParsedPosHistory] = []
    for row in raw_rows:
        ident = _parse_crossex_symbol_identity(row, is_book=False)
        if ident is None:
            continue
        sub_ex, dex, market_type, canon_base, raw_mult, explicit_dex = ident
        c_ts = _to_ms(row.get("create_time")) or _to_ms(row.get("update_time"))
        u_ts = _to_ms(row.get("update_time")) or c_ts
        if c_ts is None or u_ts is None:
            continue
        pos_side = str(row.get("position_side") or "").strip().upper()
        if pos_side not in ("LONG", "SHORT"):
            pos_side = ""
        raw_sym = str(row.get("symbol") or "").strip()
        btype = str(row.get("business_type") or "").strip().upper()
        quote_coin = _extract_quote_coin_from_crossex_symbol(raw_sym)
        # 计算单币归一化价格倍率（如 OKX OPENAI ×10、1000PEPE ÷1000）
        upper_sym = raw_sym.upper()
        matched_stock_pfx = next((pfx for pfx in _STOCK_PREFIXES if upper_sym.startswith(pfx)), None)
        extract_sym = raw_sym[len(matched_stock_pfx) :] if matched_stock_pfx is not None else raw_sym
        base_raw, _ = extract_canonical_base_and_multiplier(extract_sym)
        _canon, alias_mult = _canonicalize_with_aliases(base_raw or canon_base, sub_ex, dex, market_type)
        eff_mult = alias_mult / raw_mult if raw_mult > 0 else alias_mult

        closed_value = _to_float(row.get("closed_value"))
        closed_qty = _to_float(row.get("closed_qty"))
        closed_avg_price = _to_float(row.get("closed_avg_price"))
        if closed_value is None and closed_qty is not None and closed_avg_price is not None and closed_qty > 0 and closed_avg_price > 0:
            closed_value = closed_qty * closed_avg_price

        out.append(
            _ParsedPosHistory(
                position_id=str(row.get("position_id") or ""),
                symbol=raw_sym,
                sub_exchange=sub_ex,
                dex=dex,
                market_type=market_type,
                canonical_base=canon_base,
                closed_type=str(row.get("closed_type") or "").strip().upper(),
                closed_pnl=_to_float(row.get("closed_pnl")),
                open_avg_price=_to_float(row.get("open_avg_price")),
                closed_avg_price=closed_avg_price,
                closed_qty=closed_qty,
                fee=_to_float(row.get("fee")),
                liq_fee=_to_float(row.get("liq_fee")),
                funding_fee=_to_float(row.get("funding_fee")),
                position_side=pos_side,
                create_time_ms=c_ts,
                update_time_ms=u_ts,
                explicit_dex=explicit_dex,
                closed_value=closed_value,
                max_position_qty=_to_float(row.get("max_position_qty")),
                business_type=btype,
                quote_coin=quote_coin,
                raw_mult=raw_mult,
                price_multiplier=eff_mult,
            )
        )
    return out


def _compute_spread_pct(norm_a: float | None, norm_b: float | None) -> float | None:
    if norm_a is None or norm_b is None or norm_a <= 0 or norm_b <= 0:
        return None
    if max(norm_a, norm_b) / min(norm_a, norm_b) >= 5.0:
        return None
    return (norm_b - norm_a) / norm_a * 100.0


def reconcile_rounds_from_bundle(
    *,
    target_rounds: list[Mapping[str, Any]],
    all_overlap_rounds: list[Mapping[str, Any]],
    events_by_round: Mapping[str, list[Mapping[str, Any]]],
    bundle: ReconcileBundle,
    now_ms: int,
    account_label: str = "",
    price_lookup: PriceLookupFn | None = None,
) -> list[RoundReconcileOutcome]:
    """纯函数：根据交易所只读流水与全量重叠轮次计算每轮真账对账结果（支持单测零 I/O 直测）。"""
    # 1) 构建全部参与重叠检测的轮次腿规格、原始生命周期窗与扩窗
    specs_by_round: dict[str, dict[Literal["A", "B"], _LegSpec]] = {}
    raw_win_by_round: dict[str, tuple[int, int]] = {}
    win_by_round: dict[str, tuple[int, int]] = {}
    row_by_id: dict[str, Mapping[str, Any]] = {}
    for row in [*all_overlap_rounds, *target_rounds]:
        rid = str(row["round_id"])
        if rid in row_by_id:
            continue
        row_by_id[rid] = row
        raw_win_by_round[rid] = _raw_window(row, now_ms)
        win_by_round[rid] = _round_window(row, now_ms)
        leg_map: dict[Literal["A", "B"], _LegSpec] = {}
        for lg in ("A", "B"):
            sp = _build_leg_spec(row, lg)
            if sp is not None:
                leg_map[lg] = sp
        specs_by_round[rid] = leg_map

    # 2) 按 (match_key) 索引所有已支持对账腿（CrossEx gc-* 与直连 Bitget），严格按未扩窗原始生命周期判定真实并发 SHARED_LEG，
    #    并对串行相邻轮次（prev_raw_end <= next_raw_start）在分界中点截断扩窗，绝不误标 SHARED_LEG 或跨轮串账
    key_entries: dict[tuple[str, str, str, str, str], list[tuple[str, _LegSpec, tuple[int, int], tuple[int, int]]]] = {}
    leg_win_by_round: dict[tuple[str, Literal["A", "B"]], tuple[int, int]] = {}
    for rid, leg_map in specs_by_round.items():
        rw = raw_win_by_round[rid]
        pw = win_by_round[rid]
        for lg, sp in leg_map.items():
            leg_win_by_round[(rid, lg)] = pw
            if sp.is_supported:
                key_entries.setdefault(sp.match_key, []).append((rid, sp, rw, pw))

    for entries in key_entries.values():
        if len(entries) < 2:
            continue
        for i in range(len(entries)):
            rid_a, sp_a, rw_a, _pw_a = entries[i]
            cur_s, cur_e = leg_win_by_round[(rid_a, sp_a.leg)]
            for j in range(len(entries)):
                if i == j:
                    continue
                rid_b, _sp_b, rw_b, _pw_b = entries[j]
                if rid_a == rid_b:
                    continue
                # 严格串行：B 在 A 之前结束（rw_b[1] <= rw_a[0]）
                if rw_b[1] <= rw_a[0]:
                    mid = (rw_b[1] + rw_a[0]) // 2
                    cur_s = max(cur_s, mid)
                # 严格串行：A 在 B 之前结束（rw_a[1] <= rw_b[0]）
                elif rw_a[1] <= rw_b[0]:
                    mid = (rw_a[1] + rw_b[0]) // 2
                    cur_e = min(cur_e, max(cur_s, mid - 1))
            leg_win_by_round[(rid_a, sp_a.leg)] = (cur_s, max(cur_s, cur_e))

    # 3) 对每个目标轮次每个已支持对账腿计算其真实重叠 peer 列表（仅未扩窗原始生命周期相交）
    shared_peers_by_round_leg: dict[tuple[str, Literal["A", "B"]], list[tuple[str, _LegSpec]]] = {}
    for row in target_rounds:
        rid = str(row["round_id"])
        rw = raw_win_by_round[rid]
        for lg, sp in specs_by_round.get(rid, {}).items():
            if not sp.is_supported:
                continue
            peers: list[tuple[str, _LegSpec]] = []
            for other_rid, other_sp, other_rw, _other_pw in key_entries.get(sp.match_key, []):
                if other_rid == rid:
                    continue
                if max(rw[0], other_rw[0]) < min(rw[1], other_rw[1]):
                    peers.append((other_rid, other_sp))
            shared_peers_by_round_leg[(rid, lg)] = peers

    # 4) 预先算好每轮每腿的归属分摊结果
    # 结构: leg_acc[(round_id, leg)] -> dict
    leg_acc: dict[tuple[str, Literal["A", "B"]], dict[str, Any]] = {}

    def _new_acc() -> dict[str, Any]:
        return {
            "open_qty": 0.0,
            "open_cost_raw": 0.0,
            "close_qty": 0.0,
            "close_cost_raw": 0.0,
            "rpnl_sum": 0.0,
            "has_rpnl": False,
            "all_close_have_rpnl": True,
            "fee_usdt": 0.0,
            "funding_usdt": 0.0,
            "trade_count": 0.0,
            "funding_count": 0.0,
            "raw_trade_hits": 0,
            "raw_funding_hits": 0,
            "unpriced_coins": set(),
            "peer_share_sum": {},  # other_rid -> (sum_share_weight, count)
            "pos_checks": [],
            "slices": [],
        }

    for row in target_rounds:
        rid = str(row["round_id"])
        for lg in ("A", "B"):
            leg_acc[(rid, lg)] = _new_acc()

    # 逐笔成交归属（使用截断后 leg_win_by_round，独占时段 100%，并发重叠时段按非对称因果窗+方向分摊）
    for trade in bundle.trades:
        active: list[tuple[str, _LegSpec]] = []
        for rid, leg_map in specs_by_round.items():
            for lg, sp in leg_map.items():
                if not sp.is_supported:
                    continue
                w = leg_win_by_round.get((rid, lg), win_by_round[rid])
                if not (w[0] <= trade.create_time_ms <= w[1]):
                    continue
                if _item_matches_leg(
                    sub_exchange=trade.sub_exchange,
                    dex=trade.dex,
                    market_type=trade.market_type,
                    canonical_base=trade.canonical_base,
                    explicit_dex=trade.explicit_dex,
                    spec=sp,
                    item_position_side=trade.position_side,
                    item_venue_source=trade.venue_source,
                ):
                    active.append((rid, sp))
        if not active:
            continue
        if len(active) == 1:
            shares = {f"{active[0][0]}|{active[0][1].leg}": 1.0}
        else:
            unique_rids = [rid for rid, _ in active]
            w_start = max(win_by_round[rid][0] for rid in unique_rids)
            w_end = min(win_by_round[rid][1] for rid in unique_rids)
            raw_weights = _compute_trade_direction_weights(
                active,
                row_by_id,
                events_by_round,
                trade_ts_ms=trade.create_time_ms,
                trade_side=trade.side,
                overlap_start_ms=w_start,
                overlap_end_ms=w_end,
            )
            total_w = sum(raw_weights.values()) or 1.0
            shares = {
                f"{rid}|{sp.leg}": raw_weights.get(rid, 0.0) / total_w
                for rid, sp in active
            }

        fee_pairs = trade.fee_items if trade.fee_items else ((trade.fee_coin, trade.fee),)
        fee_usd_total = 0.0
        unpriced_fee_coins: list[str] = []
        for f_coin, f_amt in fee_pairs:
            conv_usd, conv_unpriced = _convert_coin_to_usdt(f_amt, f_coin, price_lookup=price_lookup)
            if conv_unpriced:
                unpriced_fee_coins.append(f_coin)
            elif conv_usd is not None:
                fee_usd_total += conv_usd
        eff_price = trade.price * trade.fx_rate
        for rid, sp in active:
            acc = leg_acc.get((rid, sp.leg))
            if acc is None:
                continue
            share = shares.get(f"{rid}|{sp.leg}", 0.0)
            if share <= 0:
                continue
            is_open = trade.side == sp.open_side
            q = trade.qty * share
            acc["slices"].append(
                {
                    "ts": trade.create_time_ms,
                    "is_open": is_open,
                    "qty": q,
                    "price": eff_price,
                }
            )
            if is_open:
                acc["open_qty"] += q
                acc["open_cost_raw"] += q * eff_price
            else:
                acc["close_qty"] += q
                acc["close_cost_raw"] += q * eff_price
                # 现货平仓 Gate CrossEx 常返 rpnl="0"；强制走 VWAP 计算避免将现货价差盈亏清零
                if sp.market_type == "spot":
                    acc["all_close_have_rpnl"] = False
                elif trade.rpnl is not None:
                    acc["has_rpnl"] = True
                    acc["rpnl_sum"] += trade.rpnl * share
                else:
                    acc["all_close_have_rpnl"] = False
            for uc in unpriced_fee_coins:
                acc["unpriced_coins"].add(uc)
            acc["fee_usdt"] += fee_usd_total * share
            acc["trade_count"] += share
            acc["raw_trade_hits"] += 1
            if len(active) > 1:
                for other_rid, _ in active:
                    if other_rid != rid:
                        prev_sum, prev_cnt = acc["peer_share_sum"].get(other_rid, (0.0, 0))
                        acc["peer_share_sum"][other_rid] = (prev_sum + share, prev_cnt + 1)

    # 逐笔账本流水归属（吸收 P1-1：按未扩窗在途窗 [raw_open - 15s, raw_close + 5s]，OPEN 无上界；
    # 并发时按每笔资金费时间戳精确查找最新持仓，已平归零权重 0.0 禁止复活）
    for brow in bundle.book_rows:
        active = []
        for rid, leg_map in specs_by_round.items():
            raw_s, raw_e = raw_win_by_round[rid]
            r_status = str(row_by_id[rid].get("status") or "OPEN").upper()
            for lg, sp in leg_map.items():
                if not sp.is_supported:
                    continue
                trunc_s, trunc_e = leg_win_by_round.get((rid, lg), win_by_round[rid])
                f_lo = max(trunc_s, raw_s - _FUNDING_OPEN_PAD_BEFORE_MS)
                if brow.create_time_ms < f_lo:
                    continue
                if r_status != "OPEN":
                    f_hi = min(trunc_e, raw_e + _FUNDING_CLOSE_PAD_AFTER_MS)
                    if brow.create_time_ms > f_hi:
                        continue
                if _item_matches_leg(
                    sub_exchange=brow.sub_exchange,
                    dex=brow.dex,
                    market_type=brow.market_type,
                    canonical_base=brow.canonical_base,
                    explicit_dex=brow.explicit_dex,
                    spec=sp,
                    item_venue_source=brow.venue_source,
                ):
                    active.append((rid, sp))
        if not active:
            continue
        if len(active) == 1:
            shares = {f"{active[0][0]}|{active[0][1].leg}": 1.0}
        else:
            raw_weights = _compute_funding_timestamp_weights(
                active,
                row_by_id,
                events_by_round,
                funding_ts_ms=brow.create_time_ms,
            )
            total_w = sum(raw_weights.values())
            if total_w <= 0:
                # 所有活跃轮均确认已平归零时不强行复活分摊（避免幽灵资金费串账）
                continue
            shares = {
                f"{rid}|{sp.leg}": raw_weights.get(rid, 0.0) / total_w
                for rid, sp in active
            }

        amt_usd, amt_unpriced = _convert_coin_to_usdt(brow.change, brow.coin, price_lookup=price_lookup)
        for rid, sp in active:
            acc = leg_acc.get((rid, sp.leg))
            if acc is None:
                continue
            share = shares.get(f"{rid}|{sp.leg}", 0.0)
            if share <= 0:
                continue
            if amt_unpriced:
                acc["unpriced_coins"].add(brow.coin)
            elif amt_usd is not None:
                if brow.statement_type in _FUNDING_STATEMENT_TYPES:
                    acc["funding_usdt"] += amt_usd * share
                    acc["funding_count"] += share
                    acc["raw_funding_hits"] += 1
                elif brow.statement_type in _FEE_ONLY_STATEMENT_TYPES:
                    # account_book 中 LIQUIDATION_FEE change 为负数支出，取负转为正成本
                    acc["fee_usdt"] += (-amt_usd) * share

    # 历史仓位交叉核验（仅记录到 meta，绝不双计入 PnL）
    for prow in bundle.pos_history:
        for row in target_rounds:
            rid = str(row["round_id"])
            for lg, sp in specs_by_round.get(rid, {}).items():
                if not sp.is_supported:
                    continue
                w = leg_win_by_round.get((rid, lg), win_by_round[rid])
                if not (w[0] <= prow.update_time_ms <= w[1]):
                    continue
                if _item_matches_leg(
                    sub_exchange=prow.sub_exchange,
                    dex=prow.dex,
                    market_type=prow.market_type,
                    canonical_base=prow.canonical_base,
                    explicit_dex=prow.explicit_dex,
                    spec=sp,
                    item_position_side=prow.position_side,
                    item_venue_source=prow.venue_source,
                ):
                    leg_acc[(rid, lg)]["pos_checks"].append(
                        {
                            "position_id": prow.position_id,
                            "venue_source": prow.venue_source,
                            "closed_type": prow.closed_type,
                            "closed_pnl": _round_opt(prow.closed_pnl, 4),
                            "fee": _round_opt(prow.fee, 4),
                            "funding_fee": _round_opt(prow.funding_fee, 4),
                        }
                    )

    # 5) 汇总每轮结果并校验统一符号不变量
    outcomes: list[RoundReconcileOutcome] = []
    for row in target_rounds:
        rid = str(row["round_id"])
        round_status = str(row.get("status") or "OPEN")
        leg_map = specs_by_round.get(rid, {})
        ratio_mode = _is_cross_asset_ratio(row.get("pair_type"), leg_map.get("A"), leg_map.get("B"))
        verified_legs: list[str] = []
        estimated_legs: list[str] = []
        shared_legs: list[str] = []
        shared_leg_peers: list[dict[str, Any]] = []
        unpriced_coins: set[str] = set()
        pos_history_check: dict[str, list[dict[str, Any]]] = {}

        open_avg_by_leg: dict[Literal["A", "B"], float | None] = {"A": None, "B": None}
        close_avg_by_leg: dict[Literal["A", "B"], float | None] = {"A": None, "B": None}
        leg_breakdown: dict[str, dict[str, Any]] = {}
        reconcile_errors: list[str] = []
        trade_pnl_sum = 0.0
        funding_sum = 0.0
        fee_sum = 0.0
        trade_count_sum = 0
        funding_count_sum = 0
        any_hit = False

        for lg in ("A", "B"):
            sp = leg_map.get(lg)
            acc = leg_acc[(rid, lg)]
            leg_ex = sp.raw_ex if sp is not None else str(row.get("buy_ex" if lg == "A" else "sell_ex") or "")
            leg_sym = sp.raw_symbol if sp is not None else str(row.get("symbol_a" if lg == "A" else "symbol_b") or "")
            leg_pos_side = "LONG" if lg == "A" else "SHORT"

            if sp is None or not sp.is_supported:
                estimated_legs.append(lg)
                leg_breakdown[lg] = {
                    "exchange": leg_ex,
                    "symbol": leg_sym,
                    "position_side": leg_pos_side,
                    "verified": False,
                    "open_avg": _round_opt(_to_float(row.get("open_avg_a" if lg == "A" else "open_avg_b")), 8),
                    "close_avg": None,
                    "open_qty": None,
                    "close_qty": None,
                    "trade_pnl": None,
                    "funding": None,
                    "fee": None,
                    "net_pnl": None,
                }
                continue
            unpriced_coins.update(acc["unpriced_coins"])
            if acc["pos_checks"]:
                pos_history_check[lg] = acc["pos_checks"][:6]
            peers = shared_peers_by_round_leg.get((rid, lg), [])
            is_shared_leg = bool(peers)
            if is_shared_leg:
                shared_legs.append(lg)
                for peer_rid, _peer_sp in peers:
                    peer_row = row_by_id.get(peer_rid, {})
                    share_tuple = acc["peer_share_sum"].get(peer_rid)
                    if share_tuple is not None and share_tuple[1] > 0:
                        share_pct = round(share_tuple[0] / share_tuple[1] * 100.0, 1)
                    else:
                        share_pct = None
                    shared_leg_peers.append(
                        {
                            "round_id": peer_rid,
                            "card_name": str(peer_row.get("card_name") or peer_rid[:8]),
                            "leg": lg,
                            "share_pct": share_pct,
                        }
                    )

            has_leg_data = acc["raw_trade_hits"] > 0 or acc["raw_funding_hits"] > 0
            if not has_leg_data:
                estimated_legs.append(lg)
                leg_breakdown[lg] = {
                    "exchange": leg_ex,
                    "symbol": leg_sym,
                    "position_side": leg_pos_side,
                    "verified": False,
                    "open_avg": _round_opt(_to_float(row.get("open_avg_a" if lg == "A" else "open_avg_b")), 8),
                    "close_avg": None,
                    "open_qty": None,
                    "close_qty": None,
                    "trade_pnl": None,
                    "funding": None,
                    "fee": None,
                    "net_pnl": None,
                }
                continue
            any_hit = True
            o_qty = acc["open_qty"]
            c_qty = acc["close_qty"]
            o_avg = (acc["open_cost_raw"] / o_qty) if o_qty > 0 else None
            c_avg = (acc["close_cost_raw"] / c_qty) if c_qty > 0 else None

            # 单腿已实现价差盈亏：
            # - 共享腿（SHARED_LEG）严格禁用合仓 rpnl，按时间序移动加权平均子账本结算（吸收 P0-2）；
            # - 独享腿优先采信全部平仓成交自带的 rpnl；若缺失或为现货则按 VWAP 计算。
            leg_trade_pnl = 0.0
            leg_verified = True
            if is_shared_leg:
                leg_trade_pnl, shared_o_avg, shared_c_avg, gate_err = _settle_shared_leg_moving_avg(
                    row,
                    lg=lg,
                    slices=acc["slices"],
                    events=events_by_round.get(rid, []),
                )
                if shared_o_avg is not None:
                    o_avg = shared_o_avg
                if shared_c_avg is not None:
                    c_avg = shared_c_avg
                if gate_err:
                    reconcile_errors.append(gate_err)
                    leg_verified = False
            elif c_qty > 0:
                if acc["has_rpnl"] and acc["all_close_have_rpnl"]:
                    leg_trade_pnl = acc["rpnl_sum"]
                elif o_avg is not None and c_avg is not None:
                    matched_qty = min(o_qty, c_qty)
                    leg_trade_pnl = (
                        (c_avg - o_avg) * matched_qty
                        if lg == "A"
                        else (o_avg - c_avg) * matched_qty
                    )

            if leg_verified:
                verified_legs.append(lg)
            else:
                estimated_legs.append(lg)

            open_avg_by_leg[lg] = _round_opt(o_avg, 8)
            close_avg_by_leg[lg] = _round_opt(c_avg, 8)
            leg_trade_r = round(leg_trade_pnl, 4)
            leg_fund_r = round(acc["funding_usdt"], 4)
            leg_fee_r = round(acc["fee_usdt"], 4)
            leg_net_r = round(leg_trade_r + leg_fund_r - leg_fee_r, 4)
            leg_breakdown[lg] = {
                "exchange": leg_ex,
                "symbol": leg_sym,
                "position_side": leg_pos_side,
                "verified": leg_verified,
                "open_avg": open_avg_by_leg[lg],
                "close_avg": close_avg_by_leg[lg],
                "open_qty": _round_opt(o_qty, 8),
                "close_qty": _round_opt(c_qty, 8),
                "trade_pnl": leg_trade_r,
                "funding": leg_fund_r,
                "fee": leg_fee_r,
                "net_pnl": leg_net_r,
            }
            trade_pnl_sum += leg_trade_pnl
            funding_sum += acc["funding_usdt"]
            fee_sum += acc["fee_usdt"]
            trade_count_sum += int(acc["raw_trade_hits"])
            funding_count_sum += int(acc["raw_funding_hits"])

        if not any_hit:
            # 未命中任何交易所成交/流水：保留已有 VERIFIED 真账，仅标 retryable 供自动对账退避 1 次
            existing_status = str(row.get("reconcile_status") or "").upper()
            preserve = existing_status in ("VERIFIED", "SHARED_LEG", "PARTIAL")
            outcomes.append(
                RoundReconcileOutcome(
                    round_id=rid,
                    reconcile_status=existing_status if preserve else "ESTIMATED",  # type: ignore[arg-type]
                    reconciled_at_ms=now_ms,
                    reconcile_error="未在 Gate CrossEx 历史成交/账本中命中该轮记录（可能尚未出账或超出留存窗）",
                    preserve_existing_actuals=preserve,
                    retryable=(round_status != "OPEN"),
                )
            )
            continue

        # 决定四态徽标（严格诚实：任一腿缺真账或触发成本门禁均优先标 PARTIAL 隔离，防单边盈亏穿透 KPI；
        # 若既有已落库真账为 VERIFIED/SHARED_LEG 而本次因单源超出留存期/单腿缺数据退化为 PARTIAL，则保留原真账防降级覆写）
        if estimated_legs:
            status: Literal["ESTIMATED", "PARTIAL", "SHARED_LEG", "VERIFIED"] = "PARTIAL"
        elif shared_legs:
            status = "SHARED_LEG"
        else:
            status = "VERIFIED"

        existing_status = str(row.get("reconcile_status") or "").upper()
        if status == "PARTIAL" and existing_status in ("VERIFIED", "SHARED_LEG"):
            outcomes.append(
                RoundReconcileOutcome(
                    round_id=rid,
                    reconcile_status=existing_status,  # type: ignore[arg-type]
                    reconciled_at_ms=now_ms,
                    reconcile_error=(
                        f"重算缺失 {'/'.join(estimated_legs)} 腿流水（可能超出交易所留存期或单源未就绪），已保留既有完整真账"
                    ),
                    preserve_existing_actuals=True,
                    retryable=False,
                )
            )
            continue

        sp_a = leg_map.get("A")
        sp_b = leg_map.get("B")
        norm_oa = (
            open_avg_by_leg["A"] * sp_a.price_multiplier
            if (open_avg_by_leg["A"] is not None and sp_a is not None)
            else None
        )
        norm_ob = (
            open_avg_by_leg["B"] * sp_b.price_multiplier
            if (open_avg_by_leg["B"] is not None and sp_b is not None)
            else None
        )
        norm_ca = (
            close_avg_by_leg["A"] * sp_a.price_multiplier
            if (close_avg_by_leg["A"] is not None and sp_a is not None)
            else None
        )
        norm_cb = (
            close_avg_by_leg["B"] * sp_b.price_multiplier
            if (close_avg_by_leg["B"] is not None and sp_b is not None)
            else None
        )

        actual_open_spread = None if ratio_mode else _round_opt(_compute_spread_pct(norm_oa, norm_ob), 4)
        actual_close_spread = None if ratio_mode else _round_opt(_compute_spread_pct(norm_ca, norm_cb), 4)
        actual_capture = (
            round(actual_open_spread - actual_close_spread, 4)
            if (actual_open_spread is not None and actual_close_spread is not None)
            else None
        )

        # 统一符号不变量：actual_net = actual_trade_pnl + actual_funding - actual_fee（基于四舍五入后值保证前端加总 0 尾差）
        trade_pnl_r = round(trade_pnl_sum, 4)
        funding_r = round(funding_sum, 4)
        fee_r = round(fee_sum, 4)
        net_r = round(trade_pnl_r + funding_r - fee_r, 4)

        if unpriced_coins:
            reconcile_errors.append(
                f"存在未定价非稳定币手续费/流水: {','.join(sorted(unpriced_coins))}"
            )

        meta: dict[str, Any] = {
            "account_label": account_label,
            "verified_legs": verified_legs,
            "estimated_legs": estimated_legs,
            "shared_legs": shared_legs,
            "shared_leg_peers": shared_leg_peers,
            "fee_unpriced_coins": sorted(unpriced_coins),
            "pos_history_check": pos_history_check,
            "leg_breakdown": leg_breakdown,
            "in_flight": round_status == "OPEN",
        }
        outcomes.append(
            RoundReconcileOutcome(
                round_id=rid,
                reconcile_status=status,
                reconciled_at_ms=now_ms,
                reconcile_error="; ".join(reconcile_errors) if reconcile_errors else None,
                actual_open_avg_a=open_avg_by_leg["A"],
                actual_open_avg_b=open_avg_by_leg["B"],
                actual_close_avg_a=close_avg_by_leg["A"],
                actual_close_avg_b=close_avg_by_leg["B"],
                actual_open_spread_pct=actual_open_spread,
                actual_close_spread_pct=actual_close_spread,
                actual_spread_capture_pct=actual_capture,
                actual_trade_pnl_usdt=trade_pnl_r,
                actual_funding_usdt=funding_r,
                actual_fee_usdt=fee_r,
                actual_net_pnl_usdt=net_r,
                actual_trade_count=trade_count_sum,
                actual_funding_count=funding_count_sum,
                reconcile_meta=meta,
            )
        )
    return outcomes


def _build_backfill_spreads(
    long_pos: _ParsedPosHistory,
    short_pos: _ParsedPosHistory,
) -> tuple[float | None, float | None, float | None]:
    """仅当归一化双腿开/平价格比均处于 [0.5, 2.0] 时计算开平价差与捕获，防跨倍率别名产生荒谬价差。"""
    norm_oa = (
        long_pos.open_avg_price * long_pos.price_multiplier
        if (long_pos.open_avg_price is not None and long_pos.open_avg_price > 0)
        else None
    )
    norm_ob = (
        short_pos.open_avg_price * short_pos.price_multiplier
        if (short_pos.open_avg_price is not None and short_pos.open_avg_price > 0)
        else None
    )
    norm_ca = (
        long_pos.closed_avg_price * long_pos.price_multiplier
        if (long_pos.closed_avg_price is not None and long_pos.closed_avg_price > 0)
        else None
    )
    norm_cb = (
        short_pos.closed_avg_price * short_pos.price_multiplier
        if (short_pos.closed_avg_price is not None and short_pos.closed_avg_price > 0)
        else None
    )
    if norm_oa is None or norm_ob is None or norm_ca is None or norm_cb is None:
        return None, None, None
    open_ratio = norm_ob / norm_oa
    close_ratio = norm_cb / norm_ca
    if not (
        BACKFILL_PRICE_RATIO_MIN <= open_ratio <= BACKFILL_PRICE_RATIO_MAX
        and BACKFILL_PRICE_RATIO_MIN <= close_ratio <= BACKFILL_PRICE_RATIO_MAX
    ):
        return None, None, None
    open_sp = round((norm_ob - norm_oa) / norm_oa * 100.0, 4)
    close_sp = round((norm_cb - norm_ca) / norm_ca * 100.0, 4)
    return open_sp, close_sp, round(open_sp - close_sp, 4)


def match_crossex_backfill_pairs(
    *,
    pos_history: list[_ParsedPosHistory],
    existing_non_backfill_rounds: list[Mapping[str, Any]],
    now_ms: int,
    account_label: str = "",
) -> dict[str, Any]:
    """纯函数：从 CrossEx history_positions 只读配对同步开平仓完整对冲单，单腿级剔除与实时账本重叠项。"""
    # 1) 收集所有非回溯轮次已引用的 position_id 与单腿占用时间区间（支持 CrossEx + 直连 Bitget）
    claimed_pos_ids: set[tuple[str, str]] = set()
    occupied_leg_windows: list[tuple[_LegSpec, int, int]] = []
    for row in existing_non_backfill_rounds:
        if str(row.get("close_reason") or "").upper() == BACKFILL_CLOSE_REASON:
            continue
        meta = _safe_json_loads(row.get("reconcile_meta_json"))
        pos_chk = meta.get("pos_history_check")
        if isinstance(pos_chk, dict):
            for leg_key, leg_list in pos_chk.items():
                leg_sp = _build_leg_spec(row, "A" if str(leg_key).upper() == "A" else "B")
                default_vs = leg_sp.venue_source if leg_sp is not None else "crossex"
                if isinstance(leg_list, list):
                    for item in leg_list:
                        if isinstance(item, dict) and item.get("position_id"):
                            vs = str(item.get("venue_source") or default_vs)
                            claimed_pos_ids.add((vs, str(item["position_id"])))
        opened_ms = int(row.get("opened_at_ms") or 0)
        closed_ms = row.get("closed_at_ms")
        end_ms = int(closed_ms) if closed_ms is not None else now_ms
        occ_start = max(0, opened_ms - BACKFILL_LIVE_OVERLAP_PAD_MS)
        occ_end = max(occ_start, end_ms + BACKFILL_LIVE_OVERLAP_PAD_MS)
        for lg in ("A", "B"):
            sp = _build_leg_spec(row, lg)
            if sp is not None and sp.is_supported:
                occupied_leg_windows.append((sp, occ_start, occ_end))

    # 2) 过滤有效线性永续完整平仓单，并执行单腿级实时重叠剔除（先校验 COMPLETE_CLOSED 等再按 (venue_source, position_id, update_time_ms) 去重）
    scanned_count = len(pos_history)
    excluded_live_overlap_count = 0
    eligible: list[_ParsedPosHistory] = []
    seen_pos_keys: set[tuple[str, str, int]] = set()

    for pos in pos_history:
        if not pos.position_id:
            continue
        if pos.closed_type != "COMPLETE_CLOSED":
            continue
        btype = pos.business_type or ("FUTURE" if pos.market_type == "future" else "SPOT")
        if btype != "FUTURE" or pos.market_type != "future":
            continue
        if pos.position_side not in ("LONG", "SHORT"):
            continue
        if pos.quote_coin not in _LINEAR_QUOTE_COINS:
            continue
        if pos.closed_value is None or pos.closed_value < BACKFILL_MIN_CLOSED_VALUE_USDT:
            continue
        if pos.closed_pnl is None:
            continue

        pos_key = (pos.venue_source, pos.position_id, pos.update_time_ms)
        if pos_key in seen_pos_keys:
            continue
        seen_pos_keys.add(pos_key)

        overlaps_live = (pos.venue_source, pos.position_id) in claimed_pos_ids
        if not overlaps_live:
            for sp, occ_s, occ_e in occupied_leg_windows:
                if max(pos.create_time_ms, occ_s) > min(pos.update_time_ms, occ_e):
                    continue
                if _item_matches_leg(
                    sub_exchange=pos.sub_exchange,
                    dex=pos.dex,
                    market_type=pos.market_type,
                    canonical_base=pos.canonical_base,
                    explicit_dex=pos.explicit_dex,
                    spec=sp,
                    item_position_side=pos.position_side,
                    item_venue_source=pos.venue_source,
                ):
                    overlaps_live = True
                    break
        if overlaps_live:
            excluded_live_overlap_count += 1
            continue
        eligible.append(pos)

    # 3) 仅按同一 canonical_base 分桶，异所（含 CrossEx <-> 直连 Bitget）1:1 贪心匹配
    buckets: dict[str, tuple[list[_ParsedPosHistory], list[_ParsedPosHistory]]] = {}
    for pos in eligible:
        longs, shorts = buckets.setdefault(pos.canonical_base, ([], []))
        if pos.position_side == "LONG":
            longs.append(pos)
        else:
            shorts.append(pos)

    matched_pairs: list[tuple[_ParsedPosHistory, _ParsedPosHistory]] = []
    matched_pos_keys: set[tuple[str, str, int]] = set()

    for _canon_base, (longs, shorts) in sorted(buckets.items()):
        if not longs or not shorts:
            continue
        candidates: list[
            tuple[int, float, tuple[str, str, int], tuple[str, str, int], _ParsedPosHistory, _ParsedPosHistory]
        ] = []
        for lp in longs:
            l_val = float(lp.closed_value or 0.0)
            l_key = (lp.venue_source, lp.position_id, lp.update_time_ms)
            for sp in shorts:
                if (lp.venue_source, lp.sub_exchange) == (sp.venue_source, sp.sub_exchange):
                    continue
                d_open = abs(lp.create_time_ms - sp.create_time_ms)
                d_close = abs(lp.update_time_ms - sp.update_time_ms)
                if d_open > BACKFILL_SYNC_WINDOW_MS or d_close > BACKFILL_SYNC_WINDOW_MS:
                    continue
                s_val = float(sp.closed_value or 0.0)
                max_val = max(l_val, s_val)
                if max_val <= 0 or (min(l_val, s_val) / max_val) < BACKFILL_MIN_VALUE_RATIO:
                    continue
                s_key = (sp.venue_source, sp.position_id, sp.update_time_ms)
                candidates.append((d_open + d_close, abs(l_val - s_val), l_key, s_key, lp, sp))
        candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        for _score, _val_diff, l_key, s_key, lp, sp in candidates:
            if l_key in matched_pos_keys or s_key in matched_pos_keys:
                continue
            matched_pos_keys.add(l_key)
            matched_pos_keys.add(s_key)
            matched_pairs.append((lp, sp))

    unmatched_count = len(eligible) - len(matched_pos_keys)

    # 4) 组装零破坏性幂等入库行（严守实盘恒等式，禁用 abs() 保留 Maker 返佣符号；双腿均 CrossEx 时保持原哈希输入 100% 幂等）
    backfill_rows: list[dict[str, Any]] = []
    for lp, sp in matched_pairs:
        canon = lp.canonical_base
        l_pfx = "" if lp.venue_source == "crossex" else f"{lp.venue_source}:"
        s_pfx = "" if sp.venue_source == "crossex" else f"{sp.venue_source}:"
        digest = hashlib.sha256(
            f"{l_pfx}{lp.position_id}:{lp.update_time_ms}|{s_pfx}{sp.position_id}:{sp.update_time_ms}".encode("utf-8")
        ).hexdigest()[:29]
        round_id = f"bf_{digest}"
        buy_ex = f"gc-{lp.sub_exchange}" if lp.venue_source == "crossex" else lp.sub_exchange
        sell_ex = f"gc-{sp.sub_exchange}" if sp.venue_source == "crossex" else sp.sub_exchange
        opened_at_ms = min(lp.create_time_ms, sp.create_time_ms)
        closed_at_ms = max(lp.update_time_ms, sp.update_time_ms)

        l_trade = float(lp.closed_pnl or 0.0)
        s_trade = float(sp.closed_pnl or 0.0)
        l_fund = float(lp.funding_fee or 0.0)
        s_fund = float(sp.funding_fee or 0.0)
        l_fee = float(lp.fee or 0.0) + float(lp.liq_fee or 0.0)
        s_fee = float(sp.fee or 0.0) + float(sp.liq_fee or 0.0)

        actual_trade_pnl = round(l_trade + s_trade, 4)
        actual_funding = round(l_fund + s_fund, 4)
        actual_fee = round(l_fee + s_fee, 4)
        actual_net = round(actual_trade_pnl + actual_funding - actual_fee, 4)

        open_sp, close_sp, cap_sp = _build_backfill_spreads(lp, sp)
        peak_notional = round(float(lp.closed_value or 0.0) + float(sp.closed_value or 0.0), 2)

        l_net = round(l_trade + l_fund - l_fee, 4)
        s_net = round(s_trade + s_fund - s_fee, 4)
        leg_breakdown = {
            "A": {
                "exchange": buy_ex,
                "symbol": lp.symbol,
                "position_side": "LONG",
                "verified": True,
                "open_avg": _round_opt(lp.open_avg_price, 8),
                "close_avg": _round_opt(lp.closed_avg_price, 8),
                "open_qty": _round_opt(lp.max_position_qty if lp.max_position_qty is not None else lp.closed_qty, 8),
                "close_qty": _round_opt(lp.closed_qty, 8),
                "trade_pnl": round(l_trade, 4),
                "funding": round(l_fund, 4),
                "fee": round(l_fee, 4),
                "net_pnl": l_net,
            },
            "B": {
                "exchange": sell_ex,
                "symbol": sp.symbol,
                "position_side": "SHORT",
                "verified": True,
                "open_avg": _round_opt(sp.open_avg_price, 8),
                "close_avg": _round_opt(sp.closed_avg_price, 8),
                "open_qty": _round_opt(sp.max_position_qty if sp.max_position_qty is not None else sp.closed_qty, 8),
                "close_qty": _round_opt(sp.closed_qty, 8),
                "trade_pnl": round(s_trade, 4),
                "funding": round(s_fund, 4),
                "fee": round(s_fee, 4),
                "net_pnl": s_net,
            },
        }
        reconcile_meta = {
            "source": BACKFILL_CLOSE_REASON,
            "account_label": account_label,
            "verified_legs": ["A", "B"],
            "estimated_legs": [],
            "shared_legs": [],
            "shared_leg_peers": [],
            "fee_unpriced_coins": [],
            "open_diff_s": round(abs(lp.create_time_ms - sp.create_time_ms) / 1000.0, 2),
            "close_diff_s": round(abs(lp.update_time_ms - sp.update_time_ms) / 1000.0, 2),
            "leg_breakdown": leg_breakdown,
            "pos_history_check": {
                "A": [
                    {
                        "position_id": lp.position_id,
                        "closed_type": lp.closed_type,
                        "closed_pnl": _round_opt(lp.closed_pnl, 4),
                        "fee": _round_opt(l_fee, 4),
                        "funding_fee": _round_opt(lp.funding_fee, 4),
                    }
                ],
                "B": [
                    {
                        "position_id": sp.position_id,
                        "closed_type": sp.closed_type,
                        "closed_pnl": _round_opt(sp.closed_pnl, 4),
                        "fee": _round_opt(s_fee, 4),
                        "funding_fee": _round_opt(sp.funding_fee, 4),
                    }
                ],
            },
            "in_flight": False,
        }
        backfill_rows.append(
            {
                "round_id": round_id,
                "card_id": f"crossex_bf:{lp.sub_exchange}:{sp.sub_exchange}:{canon}",
                "card_name": canon,
                "pair_type": "FF",
                "buy_ex": buy_ex,
                "sell_ex": sell_ex,
                "symbol_a": lp.symbol,
                "symbol_b": sp.symbol,
                "status": "CLOSED",
                "open_source": "RECOVERED_ON_STARTUP",
                "opened_at_ms": opened_at_ms,
                "closed_at_ms": closed_at_ms,
                "close_reason": BACKFILL_CLOSE_REASON,
                "fill_count": 0,
                "add_count": 0,
                "reduce_count": 0,
                "open_signal_id": None,
                "open_signal_strategy": None,
                "open_signal_trigger_mode": None,
                "open_avg_a": _round_opt(lp.open_avg_price, 8),
                "open_avg_b": _round_opt(sp.open_avg_price, 8),
                "peak_notional_usdt": peak_notional,
                "last_qty_a": 0.0,
                "last_qty_b": 0.0,
                "last_avg_open_a": _round_opt(lp.open_avg_price, 8),
                "last_avg_open_b": _round_opt(sp.open_avg_price, 8),
                "last_notional_usdt": 0.0,
                "last_unrealized_usdt": None,
                "max_unrealized_usdt": None,
                "min_unrealized_usdt": None,
                "open_spread_pct": open_sp,
                "close_spread_pct": close_sp,
                "close_realized_profit": None,
                "est_pnl_usdt": None,
                "est_spread_capture_pct": cap_sp,
                "open_snapshot_json": "{}",
                "close_snapshot_json": None,
                "updated_at_ms": closed_at_ms,
                "reconcile_status": "VERIFIED",
                "reconciled_at_ms": now_ms,
                "reconcile_error": None,
                "actual_open_avg_a": _round_opt(lp.open_avg_price, 8),
                "actual_open_avg_b": _round_opt(sp.open_avg_price, 8),
                "actual_close_avg_a": _round_opt(lp.closed_avg_price, 8),
                "actual_close_avg_b": _round_opt(sp.closed_avg_price, 8),
                "actual_open_spread_pct": open_sp,
                "actual_close_spread_pct": close_sp,
                "actual_spread_capture_pct": cap_sp,
                "actual_trade_pnl_usdt": actual_trade_pnl,
                "actual_funding_usdt": actual_funding,
                "actual_fee_usdt": actual_fee,
                "actual_net_pnl_usdt": actual_net,
                "actual_trade_count": 0,
                "actual_funding_count": 0,
                "reconcile_meta_json": json.dumps(reconcile_meta, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            }
        )

    return {
        "scanned_count": scanned_count,
        "excluded_live_overlap_count": excluded_live_overlap_count,
        "matched_pairs_count": len(backfill_rows),
        "unmatched_count": unmatched_count,
        "rows": backfill_rows,
    }


def _round_supported_sources(row: Mapping[str, Any]) -> tuple[set[str], bool, bool]:
    """返回该轮次涉及的已支持对账数据源集合、是否含 Bitget 现货腿、是否含 Bitget USDC 永续腿。"""
    sources: set[str] = set()
    has_bg_spot = False
    has_bg_usdc = False
    for lg in ("A", "B"):
        sp = _build_leg_spec(row, lg)
        if sp is not None and sp.is_supported:
            sources.add(sp.venue_source)
            if sp.venue_source == "direct_bitget":
                if sp.market_type == "spot":
                    has_bg_spot = True
                else:
                    sym_u = sp.raw_symbol.upper()
                    if "USDC" in sym_u or (not sym_u.endswith("USDT") and not sym_u.endswith("USD")):
                        has_bg_usdc = True
    return sources, has_bg_spot, has_bg_usdc


def _first_non_unconfigured_cred_error(
    gc_creds: ResolvedCrossExCreds,
    bg_creds: ResolvedBitgetCreds,
) -> tuple[str, str]:
    for c in (gc_creds, bg_creds):
        if c.status not in ("ok", "unconfigured"):
            return c.status, c.message
    return gc_creds.status, gc_creds.message


def _combine_account_labels(gc_creds: ResolvedCrossExCreds, bg_creds: ResolvedBitgetCreds) -> str:
    parts: list[str] = []
    if gc_creds.status == "ok":
        parts.append(f"CrossEx({gc_creds.account_label})" if bg_creds.status == "ok" else gc_creds.account_label)
    if bg_creds.status == "ok":
        parts.append(f"Bitget({bg_creds.account_label})" if gc_creds.status == "ok" else bg_creds.account_label)
    return " + ".join(parts)


class AstroTradeReconcilerService:
    """单飞、限频、只读的实盘留档真账对账协调器（支持 Gate CrossEx 与直连 Bitget UTA 双源融合）。"""

    def __init__(
        self,
        repo: Any,
        *,
        account_connection_service: Any = None,
        settings: Any = None,
        adapter: VenueTradeReconcilerAdapter | None = None,
        bitget_adapter: BitgetReconcilerAdapter | None = None,
        http_client: httpx.AsyncClient | None = None,
        price_lookup: PriceLookupFn | None = None,
        now_fn: Callable[[], datetime] | None = None,
        mono_fn: Callable[[], float] = time.monotonic,
        min_batch_interval_s: float = DEFAULT_MIN_BATCH_INTERVAL_S,
        min_single_interval_s: float = DEFAULT_MIN_SINGLE_INTERVAL_S,
    ) -> None:
        self.repo = repo
        self.account_connection_service = account_connection_service
        self.settings = settings
        self.adapter: VenueTradeReconcilerAdapter = adapter or GateCrossExReconcilerAdapter(
            http_client=http_client
        )
        self.bitget_adapter: BitgetReconcilerAdapter = bitget_adapter or BitgetReconcilerAdapter(
            http_client=http_client
        )
        self._price_lookup = price_lookup
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._mono_fn = mono_fn
        self._min_batch_interval_s = max(0.0, float(min_batch_interval_s))
        self._min_single_interval_s = max(0.0, float(min_single_interval_s))
        self._lock = asyncio.Lock()
        self._last_batch_mono = -1e9
        self._last_single_mono = -1e9

    async def is_key_configured(self) -> bool:
        gc_creds = await resolve_gate_crossex_credentials(
            self.account_connection_service,
            self.settings,
        )
        if gc_creds.status == "ok":
            return True
        bg_creds = await resolve_bitget_credentials(self.account_connection_service)
        return bg_creds.status == "ok"

    async def reconcile(
        self,
        *,
        round_id: str | None = None,
        mode: Literal["unreconciled", "all", "open"] = "unreconciled",
        force: bool = False,
        respect_cooldown: bool = True,
    ) -> dict[str, Any]:
        if self._lock.locked():
            raise ReconcilerBusyError("真账对账正在进行中，请稍候再试")

        async with self._lock:
            now_m = self._mono_fn()
            if respect_cooldown:
                if round_id:
                    wait = self._min_single_interval_s - (now_m - self._last_single_mono)
                    if wait > 0:
                        raise ReconcilerRateLimitError(
                            f"操作过于频繁，请 {wait:.1f}s 后重试", retry_after_s=wait
                        )
                else:
                    wait = self._min_batch_interval_s - (now_m - self._last_batch_mono)
                    if wait > 0:
                        raise ReconcilerRateLimitError(
                            f"批量回填冷却中，请 {wait:.1f}s 后重试", retry_after_s=wait
                        )

            if round_id:
                self._last_single_mono = now_m
            else:
                self._last_batch_mono = now_m

            now_ms = int(self._now_fn().timestamp() * 1000)
            target_rounds = await self.repo.list_rounds_for_reconcile(
                round_id=round_id,
                mode=mode,
                force=force,
            )

            # 回溯真账由历史仓位接口权威写入，单轮重算幂等返回不覆写
            if round_id and target_rounds and str(target_rounds[0].get("close_reason") or "").upper() == BACKFILL_CLOSE_REASON:
                gc_chk = await resolve_gate_crossex_credentials(
                    self.account_connection_service,
                    self.settings,
                )
                bg_chk = await resolve_bitget_credentials(self.account_connection_service)
                return {
                    "ok": True,
                    "key_configured": gc_chk.status == "ok" or bg_chk.status == "ok",
                    "account_label": _combine_account_labels(gc_chk, bg_chk),
                    "status": "ok",
                    "message": "该轮为历史仓位回溯真账，无需重算",
                    "checked_count": 1,
                    "verified_count": 1,
                    "shared_count": 0,
                    "partial_count": 0,
                    "estimated_count": 0,
                    "failed_count": 0,
                    "updated_round_ids": [],
                    "errors": [],
                    "retryable": False,
                }

            # 1) 无论是否配 Key，先修复仍处于估算态的已平仓轮次（用 REDUCE/CLOSE 累加取代残仓浮盈）
            est_repaired_ids = await self._repair_estimated_rounds(target_rounds)

            # 2) 解析纯只读 Gate CrossEx 与直连 Bitget 凭据（严禁碰交易写 Key）
            gc_creds = await resolve_gate_crossex_credentials(
                self.account_connection_service,
                self.settings,
            )
            bg_creds = await resolve_bitget_credentials(self.account_connection_service)
            any_key_ok = gc_creds.status == "ok" or bg_creds.status == "ok"
            combined_label = _combine_account_labels(gc_creds, bg_creds)
            if not any_key_ok:
                err_status, err_msg = _first_non_unconfigured_cred_error(gc_creds, bg_creds)
                return {
                    "ok": False,
                    "key_configured": False,
                    "account_label": "",
                    "status": err_status,
                    "message": err_msg,
                    "checked_count": len(target_rounds),
                    "verified_count": 0,
                    "shared_count": 0,
                    "partial_count": 0,
                    "estimated_count": len(est_repaired_ids),
                    "failed_count": 0,
                    "updated_round_ids": est_repaired_ids,
                    "errors": [],
                    "retryable": False,
                }

            if not target_rounds:
                return {
                    "ok": True,
                    "key_configured": True,
                    "account_label": combined_label,
                    "status": "ok",
                    "message": "没有需要核对的轮次",
                    "checked_count": 0,
                    "verified_count": 0,
                    "shared_count": 0,
                    "partial_count": 0,
                    "estimated_count": 0,
                    "failed_count": 0,
                    "updated_round_ids": [],
                    "errors": [],
                    "retryable": False,
                }

            # 3) 筛选至少含一条可核对腿（CrossEx gc-* 或直连 Bitget）且对应数据源已配 Key 的轮次
            available_sources: set[str] = set()
            if gc_creds.status == "ok":
                available_sources.add("crossex")
            if bg_creds.status == "ok":
                available_sources.add("direct_bitget")

            reconcile_targets: list[Mapping[str, Any]] = []
            for r in target_rounds:
                srcs, _, _ = _round_supported_sources(r)
                if srcs & available_sources:
                    reconcile_targets.append(r)

            if not reconcile_targets:
                return {
                    "ok": True,
                    "key_configured": True,
                    "account_label": combined_label,
                    "status": "ok",
                    "message": "所选轮次均不含已配置只读 Key 的交易所腿，已保留/更新估算结果",
                    "checked_count": len(target_rounds),
                    "verified_count": 0,
                    "shared_count": 0,
                    "partial_count": 0,
                    "estimated_count": len(target_rounds),
                    "failed_count": 0,
                    "updated_round_ids": est_repaired_ids,
                    "errors": [],
                    "retryable": False,
                }

            # 按邻近时间窗聚类分段拉取，单轮重算对连通共享腿 peer 做有界闭包扩张
            raw_windows = [_round_window(r, now_ms) for r in reconcile_targets]
            merged_windows = _merge_time_windows(raw_windows)
            all_overlap_rounds = await self.repo.list_all_rounds_for_overlap(
                merged_windows[0][0], merged_windows[-1][1]
            )
            if round_id:
                target_rids = {str(r["round_id"]) for r in reconcile_targets}
                target_keys: dict[str, set[tuple[str, str, str, str, str]]] = {}
                target_raw_wins: dict[str, tuple[int, int]] = {}
                for r in reconcile_targets:
                    rid_k = str(r["round_id"])
                    ks = set()
                    for lg in ("A", "B"):
                        sp = _build_leg_spec(r, lg)
                        if sp is not None and sp.venue_source in available_sources:
                            ks.add(sp.match_key)
                    target_keys[rid_k] = ks
                    target_raw_wins[rid_k] = _raw_window(r, now_ms)

                for _expand_iter in range(4):
                    added_any = False
                    for other in all_overlap_rounds:
                        orid = str(other["round_id"])
                        if orid in target_rids:
                            continue
                        o_keys = set()
                        for lg in ("A", "B"):
                            sp = _build_leg_spec(other, lg)
                            if sp is not None and sp.venue_source in available_sources:
                                o_keys.add(sp.match_key)
                        if not o_keys:
                            continue
                        o_raw = _raw_window(other, now_ms)
                        for trid in list(target_rids):
                            traw = target_raw_wins[trid]
                            if (o_keys & target_keys[trid]) and max(traw[0], o_raw[0]) < min(traw[1], o_raw[1]):
                                reconcile_targets.append(other)
                                target_rids.add(orid)
                                target_keys[orid] = o_keys
                                target_raw_wins[orid] = o_raw
                                added_any = True
                                break
                    prev_span = (merged_windows[0][0], merged_windows[-1][1])
                    merged_windows = _merge_time_windows([_round_window(r, now_ms) for r in reconcile_targets])
                    next_span = (merged_windows[0][0], merged_windows[-1][1])
                    if next_span != prev_span:
                        all_overlap_rounds = await self.repo.list_all_rounds_for_overlap(
                            next_span[0], next_span[1]
                        )
                    if not added_any and next_span == prev_span:
                        break

            # 按数据源分别聚类时间窗拉取，隔离单源故障与凭据异常，绝不覆写受影响轮次的既有 VERIFIED 真账
            gc_windows = _merge_time_windows(
                [
                    _round_window(r, now_ms)
                    for r in reconcile_targets
                    if "crossex" in _round_supported_sources(r)[0]
                ]
            )
            bg_targets_list = [
                r for r in reconcile_targets if "direct_bitget" in _round_supported_sources(r)[0]
            ]
            bg_windows = _merge_time_windows([_round_window(r, now_ms) for r in bg_targets_list])
            bg_need_spot = any(_round_supported_sources(r)[1] for r in bg_targets_list)
            bg_need_usdc = any(_round_supported_sources(r)[2] for r in bg_targets_list)

            trades_by_id: dict[tuple[str, str], _ParsedTrade] = {}
            book_by_id: dict[tuple[str, str], _ParsedBookRow] = {}
            pos_by_id: dict[tuple[str, str, int, str], _ParsedPosHistory] = {}
            failed_sources: dict[str, tuple[str, str, bool]] = {}  # source -> (err_kind, err_msg, retryable)

            # 非 unconfigured 的单源凭据错误（如 ambiguous_account / misconfigured / error）先记入 failed_sources
            if gc_creds.status not in ("ok", "unconfigured"):
                failed_sources["crossex"] = (gc_creds.status, gc_creds.message, False)
            if bg_creds.status not in ("ok", "unconfigured"):
                failed_sources["direct_bitget"] = (bg_creds.status, bg_creds.message, False)

            def _merge_seg(seg: ReconcileBundle) -> None:
                for tr in seg.trades:
                    tid = tr.transaction_id or f"{tr.create_time_ms}:{tr.symbol}:{tr.qty}:{tr.price}"
                    trades_by_id[(tr.venue_source, tid)] = tr
                for br in seg.book_rows:
                    bid = br.record_id or f"{br.create_time_ms}:{br.symbol}:{br.change}"
                    book_by_id[(br.venue_source, bid)] = br
                for pr in seg.pos_history:
                    pos_by_id[(pr.venue_source, pr.position_id, pr.update_time_ms, pr.closed_type)] = pr

            if gc_windows and gc_creds.status == "ok":
                try:
                    for seg_start, seg_end in gc_windows:
                        _merge_seg(
                            await self.adapter.fetch_bundle(
                                start_ms=seg_start,
                                end_ms=seg_end,
                                creds=gc_creds,
                            )
                        )
                except GateCrossExApiError as exc:
                    failed_sources["crossex"] = (exc.error_kind, str(exc), exc.retryable)
                except Exception as exc:  # noqa: BLE001
                    failed_sources["crossex"] = ("error", f"真账对账异常: {type(exc).__name__}", True)

            if bg_windows and bg_creds.status == "ok":
                try:
                    for seg_start, seg_end in bg_windows:
                        _merge_seg(
                            await self.bitget_adapter.fetch_bundle(
                                start_ms=seg_start,
                                end_ms=seg_end,
                                creds=bg_creds,
                                include_spot=bg_need_spot,
                                include_usdc_futures=bg_need_usdc,
                            )
                        )
                except GateCrossExApiError as exc:
                    failed_sources["direct_bitget"] = (exc.error_kind, str(exc), exc.retryable)
                except Exception as exc:  # noqa: BLE001
                    failed_sources["direct_bitget"] = ("error", f"Bitget 真账对账异常: {type(exc).__name__}", True)

            ready_targets: list[Mapping[str, Any]] = []
            source_failed_count = 0
            source_errors: list[dict[str, str]] = []
            source_retryable = False
            first_err_kind = "error"
            first_err_msg = ""

            for r in reconcile_targets:
                rid = str(r["round_id"])
                existing_st = str(r.get("reconcile_status") or "").upper()
                srcs, _, _ = _round_supported_sources(r)
                # 1) 既有完整真账（VERIFIED/SHARED_LEG）若任一所需数据源未配置/不可用，严禁降级覆写为 PARTIAL
                missing_avail = [s for s in srcs if s not in available_sources and s not in failed_sources]
                if existing_st in ("VERIFIED", "SHARED_LEG") and missing_avail:
                    err_msg = f"缺少 {'/'.join(missing_avail)} 只读连接，已保留既有完整真账"
                    source_failed_count += 1
                    await self.repo.record_reconcile_error(rid, err_msg, now_ms=now_ms)
                    source_errors.append({"round_id": rid, "message": err_msg})
                    continue

                hit_failed = [s for s in ("crossex", "direct_bitget") if s in srcs and s in failed_sources]
                if hit_failed:
                    err_kind, err_msg, retryable = failed_sources[hit_failed[0]]
                    # Bitget 经典账户不支持 UTA v3：对非既有完整真账的混合轮次（含可用 CrossEx 腿）放行落 PARTIAL，避免死循环重拉
                    if (
                        hit_failed == ["direct_bitget"]
                        and err_kind == "unsupported_account_mode"
                        and existing_st not in ("VERIFIED", "SHARED_LEG")
                        and "crossex" in srcs
                        and "crossex" in available_sources
                        and "crossex" not in failed_sources
                    ):
                        ready_targets.append(r)
                        continue
                    if not first_err_msg:
                        first_err_kind, first_err_msg = err_kind, err_msg
                    source_retryable = source_retryable or retryable
                    source_failed_count += 1
                    await self.repo.record_reconcile_error(rid, err_msg, now_ms=now_ms)
                    source_errors.append({"round_id": rid, "message": err_msg})
                else:
                    ready_targets.append(r)

            if not ready_targets:
                return {
                    "ok": False,
                    "key_configured": True,
                    "account_label": combined_label,
                    "status": first_err_kind,
                    "message": first_err_msg or "交易所历史接口请求失败",
                    "checked_count": len(target_rounds),
                    "verified_count": 0,
                    "shared_count": 0,
                    "partial_count": 0,
                    "estimated_count": len(est_repaired_ids),
                    "failed_count": source_failed_count,
                    "updated_round_ids": est_repaired_ids,
                    "errors": source_errors[:20] or [{"message": first_err_msg}],
                    "retryable": source_retryable,
                }

            bundle = ReconcileBundle(
                trades=sorted(trades_by_id.values(), key=lambda t: (t.create_time_ms, t.transaction_id)),
                book_rows=sorted(book_by_id.values(), key=lambda b: (b.create_time_ms, b.record_id)),
                pos_history=list(pos_by_id.values()),
            )

            needed_rids = sorted(
                {str(r["round_id"]) for r in all_overlap_rounds}
                | {str(r["round_id"]) for r in ready_targets}
            )
            events_by_round = await self.repo.list_events_for_rounds(needed_rids)

            outcomes = reconcile_rounds_from_bundle(
                target_rounds=ready_targets,
                all_overlap_rounds=all_overlap_rounds,
                events_by_round=events_by_round,
                bundle=bundle,
                now_ms=now_ms,
                account_label=combined_label,
                price_lookup=self._price_lookup,
            )

            verified_cnt = shared_cnt = partial_cnt = est_cnt = 0
            failed_cnt = source_failed_count
            updated_ids = list(est_repaired_ids)
            errors: list[dict[str, str]] = list(source_errors)
            any_retryable = source_retryable
            for out in outcomes:
                await self.repo.update_round_reconcile_outcome(out)
                if out.round_id not in updated_ids:
                    updated_ids.append(out.round_id)
                if out.retryable:
                    any_retryable = True
                if out.reconcile_status == "VERIFIED" and not out.preserve_existing_actuals:
                    verified_cnt += 1
                elif out.reconcile_status == "SHARED_LEG" and not out.preserve_existing_actuals:
                    shared_cnt += 1
                elif out.reconcile_status == "PARTIAL" and not out.preserve_existing_actuals:
                    partial_cnt += 1
                elif out.preserve_existing_actuals:
                    failed_cnt += 1
                else:
                    est_cnt += 1
                if out.reconcile_error:
                    errors.append({"round_id": out.round_id, "message": out.reconcile_error})

            return {
                "ok": True,
                "key_configured": True,
                "account_label": combined_label,
                "status": "ok",
                "message": (
                    f"核对完成：真账 {verified_cnt} / 共享分摊 {shared_cnt} / 半真账 {partial_cnt} / 估算 {est_cnt}"
                    + (f"（另有 {source_failed_count} 轮接口拉取失败已保留原态）" if source_failed_count else "")
                ),
                "checked_count": len(target_rounds),
                "verified_count": verified_cnt,
                "shared_count": shared_cnt,
                "partial_count": partial_cnt,
                "estimated_count": est_cnt,
                "failed_count": failed_cnt,
                "updated_round_ids": updated_ids,
                "errors": errors[:20],
                "retryable": any_retryable,
            }

    async def _repair_estimated_rounds(
        self, target_rounds: list[Mapping[str, Any]]
    ) -> list[str]:
        """用历次 REDUCE/CLOSE 事件累加算法修复历史估算态轮次（不覆写任何 realized_profit 或真账）。"""
        from app.services.astro_trade_journal import estimate_round_from_events

        candidates = [
            r
            for r in target_rounds
            if str(r.get("status") or "") in ("CLOSED", "CLOSED_DISAPPEARED")
            and r.get("close_realized_profit") is None
            and str(r.get("reconcile_status") or "ESTIMATED") == "ESTIMATED"
        ]
        if not candidates:
            return []
        events_map = await self.repo.list_events_for_rounds([str(r["round_id"]) for r in candidates])
        repaired: list[str] = []
        for row in candidates:
            rid = str(row["round_id"])
            evs = events_map.get(rid, [])
            if not evs:
                continue
            sp_a = _build_leg_spec(row, "A")
            sp_b = _build_leg_spec(row, "B")
            ratio_mode = _is_cross_asset_ratio(row.get("pair_type"), sp_a, sp_b)
            est = estimate_round_from_events(
                evs,
                open_avg_a=_to_float(row.get("open_avg_a")),
                open_avg_b=_to_float(row.get("open_avg_b")),
                open_spread_pct=_to_float(row.get("open_spread_pct")),
                mult_a=sp_a.price_multiplier if sp_a is not None else 1.0,
                mult_b=sp_b.price_multiplier if sp_b is not None else 1.0,
                ratio_mode=ratio_mode,
            )
            if est["est_pnl_source"] != "reduce_events_spread_sum":
                continue
            await self.repo.update_round_estimate(
                round_id=rid,
                est_pnl_usdt=est["est_pnl_usdt"],
                est_spread_capture_pct=est["est_spread_capture_pct"],
                open_spread_pct=est["open_spread_pct"],
                close_spread_pct=est["close_spread_pct"],
                est_pnl_source=est["est_pnl_source"],
            )
            repaired.append(rid)
        return repaired

    async def backfill_crossex(
        self,
        *,
        days: int = 90,
        respect_cooldown: bool = True,
    ) -> dict[str, Any]:
        """复用单飞锁与冷却保护，仅单端点只读回溯 Gate CrossEx 历史多空对冲完整平仓单。"""
        if self._lock.locked():
            raise ReconcilerBusyError("真账对账或历史回溯正在进行中，请稍候再试")

        async with self._lock:
            now_m = self._mono_fn()
            if respect_cooldown:
                wait = self._min_batch_interval_s - (now_m - self._last_batch_mono)
                if wait > 0:
                    raise ReconcilerRateLimitError(
                        f"历史回溯冷却中，请 {wait:.1f}s 后重试", retry_after_s=wait
                    )
            self._last_batch_mono = now_m

            retention = int(getattr(self.repo, "retention_days", 180) or 180)
            effective_days = max(1, min(int(days), max(1, retention - 1)))

            gc_creds = await resolve_gate_crossex_credentials(
                self.account_connection_service,
                self.settings,
            )
            bg_creds = await resolve_bitget_credentials(self.account_connection_service)
            if gc_creds.status != "ok" and bg_creds.status != "ok":
                err_status, err_msg = _first_non_unconfigured_cred_error(gc_creds, bg_creds)
                return {
                    "ok": False,
                    "key_configured": False,
                    "account_label": "",
                    "status": err_status,
                    "message": err_msg,
                    "effective_days": effective_days,
                    "scanned_count": 0,
                    "excluded_live_overlap_count": 0,
                    "matched_pairs_count": 0,
                    "inserted_count": 0,
                    "already_existed_count": 0,
                    "unmatched_count": 0,
                }

            combined_label = _combine_account_labels(gc_creds, bg_creds)
            now_dt = self._now_fn()
            now_ms = int(now_dt.timestamp() * 1000)
            start_ms = max(0, int((now_dt - timedelta(days=effective_days)).timestamp() * 1000))

            pos_history: list[_ParsedPosHistory] = []
            warnings: list[str] = []
            gc_err: tuple[str, str] | None = None
            bg_err: tuple[str, str] | None = None

            if gc_creds.status == "ok":
                try:
                    pos_history.extend(
                        await self.adapter.fetch_pos_history_only(
                            start_ms=start_ms,
                            end_ms=now_ms,
                            creds=gc_creds,
                        )
                    )
                except GateCrossExApiError as exc:
                    gc_err = (exc.error_kind, str(exc))
                except Exception as exc:  # noqa: BLE001
                    gc_err = ("error", f"CrossEx 历史回溯异常: {type(exc).__name__}")

            if bg_creds.status == "ok":
                try:
                    pos_history.extend(
                        await self.bitget_adapter.fetch_pos_history_only(
                            start_ms=start_ms,
                            end_ms=now_ms,
                            creds=bg_creds,
                        )
                    )
                except GateCrossExApiError as exc:
                    bg_err = (exc.error_kind, str(exc))
                    warnings.append(str(exc))
                except Exception as exc:  # noqa: BLE001
                    msg = f"Bitget 历史仓位拉取异常: {type(exc).__name__}"
                    bg_err = ("error", msg)
                    warnings.append(msg)

            # 若全部已配置数据源均失败，直接报错返回
            gc_ok_fetched = gc_creds.status == "ok" and gc_err is None
            bg_ok_fetched = bg_creds.status == "ok" and bg_err is None
            if not gc_ok_fetched and not bg_ok_fetched:
                err_kind, err_msg = gc_err or bg_err or ("error", "历史仓位拉取失败")
                return {
                    "ok": False,
                    "key_configured": True,
                    "account_label": combined_label,
                    "status": err_kind,
                    "message": err_msg,
                    "effective_days": effective_days,
                    "scanned_count": 0,
                    "excluded_live_overlap_count": 0,
                    "matched_pairs_count": 0,
                    "inserted_count": 0,
                    "already_existed_count": 0,
                    "unmatched_count": 0,
                }
            if gc_err is not None:
                warnings.insert(0, gc_err[1])

            existing_live_rounds = await self.repo.list_all_rounds_for_overlap(
                max(0, start_ms - BACKFILL_LIVE_OVERLAP_PAD_MS),
                now_ms + BACKFILL_LIVE_OVERLAP_PAD_MS,
            )
            match_res = match_crossex_backfill_pairs(
                pos_history=pos_history,
                existing_non_backfill_rounds=existing_live_rounds,
                now_ms=now_ms,
                account_label=combined_label,
            )
            inserted_count, already_existed_count = await self.repo.insert_backfill_rounds(
                match_res["rows"]
            )
            warn_suffix = f"（部分来源提示：{'; '.join(warnings)}）" if warnings else ""
            return {
                "ok": True,
                "key_configured": True,
                "account_label": combined_label,
                "status": "ok",
                "message": (
                    f"回溯完成（近 {effective_days} 天）：扫描 {match_res['scanned_count']} 条仓位，"
                    f"剔除实时重叠 {match_res['excluded_live_overlap_count']} 条，"
                    f"配对 {match_res['matched_pairs_count']} 轮（新增 {inserted_count} / 已存在 {already_existed_count}）"
                    f"{warn_suffix}"
                ),
                "effective_days": effective_days,
                "scanned_count": match_res["scanned_count"],
                "excluded_live_overlap_count": match_res["excluded_live_overlap_count"],
                "matched_pairs_count": match_res["matched_pairs_count"],
                "inserted_count": inserted_count,
                "already_existed_count": already_existed_count,
                "unmatched_count": match_res["unmatched_count"],
            }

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
from datetime import UTC, datetime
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
    DEFAULT_REQUEST_TIMEOUT,
    GATE_API_BASE,
    STABLE_COINS,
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

_USDT_CEX_SUB_EXCHANGES = frozenset({"binance", "okx", "gate", "bybit", "bitget", "aster"})
_FUNDING_STATEMENT_TYPES = frozenset({"FUNDING_FEE", "INTEREST_ISOLATED", "SECURITY_DIVIDEND"})
_FEE_ONLY_STATEMENT_TYPES = frozenset({"LIQUIDATION_FEE"})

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

    @property
    def match_key(self) -> tuple[str, str, str, str]:
        return (self.sub_exchange, self.dex, self.market_type, self.canonical_base)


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
    """结合 symbol_aliases.KNOWN_SYMBOL_ALIASES 与 KNOWN_QUERY_SYMBOL_ALIASES 归一化 base 并返回别名价格倍率。"""
    upper_base = base.strip().upper()
    if not upper_base:
        return "", 1.0
    norm_dex = dex if sub_exchange == "hyperliquid" else None
    for alias in KNOWN_SYMBOL_ALIASES:
        if alias.exchange.lower() != sub_exchange:
            continue
        if alias.market_type is not None and alias.market_type.value != market_type:
            continue
        if sub_exchange == "hyperliquid":
            alias_dex = (alias.dex or "main").lower()
            if alias_dex != (norm_dex or "main"):
                continue
        if alias.symbol.upper() == upper_base:
            canon = alias.canonical_symbol.upper()
            mult = float(alias.price_multiplier) if alias.price_multiplier and alias.price_multiplier > 0 else 1.0
            return canon, mult
    q_key = f"{upper_base}USDT"
    if q_key in KNOWN_QUERY_SYMBOL_ALIASES:
        mapped = KNOWN_QUERY_SYMBOL_ALIASES[q_key].removesuffix("USDT")
        return mapped, 1.0
    return upper_base, 1.0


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
) -> bool:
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


def _compute_leg_activity_weights(
    rounds: list[Mapping[str, Any]],
    events_by_round: Mapping[str, list[Mapping[str, Any]]],
    leg_by_round: Mapping[str, _LegSpec],
    start_ms: int,
    end_ms: int,
    *,
    for_funding: bool,
) -> dict[str, float]:
    """计算重叠时间窗内各轮次在指定共享腿上的同量纲分摊权重（全部统一为 USDT 名义量纲，防币数/金额混算）。"""
    weights: dict[str, float] = {}
    if for_funding:
        for row in rounds:
            rid = str(row["round_id"])
            spec = leg_by_round[rid]
            is_a = spec.leg == "A"
            evs = events_by_round.get(rid, [])
            last_notional: float | None = None
            for ev in evs:
                ts = int(ev["observed_at_ms"])
                if ts <= end_ms:
                    qty = abs(float(ev.get("qty_a_after" if is_a else "qty_b_after") or 0.0))
                    avg = _to_float(ev.get("avg_open_a" if is_a else "avg_open_b"))
                    if qty > 0 and avg and avg > 0:
                        last_notional = qty * avg
                    elif qty > 0:
                        last_notional = max(0.0, float(ev.get("notional_after") or 0.0) * 0.5)
            if last_notional is None or last_notional <= 0:
                last_notional = max(0.0, float(row.get("peak_notional_usdt") or 0.0) * 0.5)
            weights[rid] = last_notional
    else:
        # 统一以 USDT 名义成交额计算重叠窗活跃权重；任一轮缺有效成交额则整组统一退回 peak_notional_usdt 防量纲错配
        vol_usdt_by_rid: dict[str, float] = {}
        for row in rounds:
            rid = str(row["round_id"])
            spec = leg_by_round[rid]
            is_a = spec.leg == "A"
            evs = events_by_round.get(rid, [])
            fallback_px = _to_float(row.get("open_avg_a" if is_a else "open_avg_b")) or _to_float(
                row.get("last_avg_open_a" if is_a else "last_avg_open_b")
            )
            vol_usdt = 0.0
            for ev in evs:
                ts = int(ev["observed_at_ms"])
                if start_ms - OPEN_PAD_BEFORE_MS <= ts <= end_ms + CLOSE_PAD_AFTER_MS:
                    dq = abs(float(ev.get("delta_a" if is_a else "delta_b") or 0.0))
                    if dq <= 0:
                        continue
                    px = _to_float(ev.get("avg_open_a" if is_a else "avg_open_b")) or fallback_px
                    if px and px > 0:
                        vol_usdt += dq * px
            vol_usdt_by_rid[rid] = vol_usdt

        if all(v > 0 for v in vol_usdt_by_rid.values()):
            weights = vol_usdt_by_rid
        else:
            for row in rounds:
                rid = str(row["round_id"])
                weights[rid] = max(0.0, float(row.get("peak_notional_usdt") or 0.0))

    if sum(weights.values()) <= 0:
        return {str(r["round_id"]): 1.0 for r in rounds}
    return weights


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
        sub_ex, dex, market_type, canon_base, _raw_mult, explicit_dex = ident
        c_ts = _to_ms(row.get("create_time")) or _to_ms(row.get("update_time"))
        u_ts = _to_ms(row.get("update_time")) or c_ts
        if c_ts is None or u_ts is None:
            continue
        pos_side = str(row.get("position_side") or "").strip().upper()
        if pos_side not in ("LONG", "SHORT"):
            pos_side = ""
        out.append(
            _ParsedPosHistory(
                position_id=str(row.get("position_id") or ""),
                symbol=str(row.get("symbol") or ""),
                sub_exchange=sub_ex,
                dex=dex,
                market_type=market_type,
                canonical_base=canon_base,
                closed_type=str(row.get("closed_type") or ""),
                closed_pnl=_to_float(row.get("closed_pnl")),
                open_avg_price=_to_float(row.get("open_avg_price")),
                closed_avg_price=_to_float(row.get("closed_avg_price")),
                closed_qty=_to_float(row.get("closed_qty")),
                fee=_to_float(row.get("fee")),
                liq_fee=_to_float(row.get("liq_fee")),
                funding_fee=_to_float(row.get("funding_fee")),
                position_side=pos_side,
                create_time_ms=c_ts,
                update_time_ms=u_ts,
                explicit_dex=explicit_dex,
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

    # 2) 按 (match_key) 索引所有 gc-* 腿，严格按未扩窗原始生命周期判定真实并发 SHARED_LEG，
    #    并对串行相邻轮次（prev_raw_end <= next_raw_start）在分界中点截断扩窗，绝不误标 SHARED_LEG 或跨轮串账
    key_entries: dict[tuple[str, str, str, str], list[tuple[str, _LegSpec, tuple[int, int], tuple[int, int]]]] = {}
    leg_win_by_round: dict[tuple[str, Literal["A", "B"]], tuple[int, int]] = {}
    for rid, leg_map in specs_by_round.items():
        rw = raw_win_by_round[rid]
        pw = win_by_round[rid]
        for lg, sp in leg_map.items():
            leg_win_by_round[(rid, lg)] = pw
            if sp.is_gc:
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

    # 3) 对每个目标轮次每个 gc-* 腿计算其真实重叠 peer 列表（仅未扩窗原始生命周期相交）
    shared_peers_by_round_leg: dict[tuple[str, Literal["A", "B"]], list[tuple[str, _LegSpec]]] = {}
    for row in target_rounds:
        rid = str(row["round_id"])
        rw = raw_win_by_round[rid]
        for lg, sp in specs_by_round.get(rid, {}).items():
            if not sp.is_gc:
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
        }

    for row in target_rounds:
        rid = str(row["round_id"])
        for lg in ("A", "B"):
            leg_acc[(rid, lg)] = _new_acc()

    # 逐笔成交归属（使用截断后 leg_win_by_round，独占时段 100%，并发重叠时段按 USDT 成交额占比分摊）
    for trade in bundle.trades:
        active: list[tuple[str, _LegSpec]] = []
        for rid, leg_map in specs_by_round.items():
            for lg, sp in leg_map.items():
                if not sp.is_gc:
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
                ):
                    active.append((rid, sp))
        if not active:
            continue
        if len(active) == 1:
            shares = {f"{active[0][0]}|{active[0][1].leg}": 1.0}
        else:
            active_rows = [row_by_id[rid] for rid, _ in active]
            # 去重同一轮次极端自撞情况
            unique_by_rid: dict[str, _LegSpec] = {rid: sp for rid, sp in active}
            w_start = max(win_by_round[rid][0] for rid in unique_by_rid)
            w_end = min(win_by_round[rid][1] for rid in unique_by_rid)
            raw_weights = _compute_leg_activity_weights(
                active_rows,
                events_by_round,
                unique_by_rid,
                w_start,
                w_end,
                for_funding=False,
            )
            total_w = sum(raw_weights.values()) or 1.0
            shares = {
                f"{rid}|{sp.leg}": raw_weights.get(rid, 0.0) / total_w
                for rid, sp in active
            }

        fee_usd, fee_unpriced = _convert_coin_to_usdt(trade.fee, trade.fee_coin, price_lookup=price_lookup)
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
            if fee_unpriced:
                acc["unpriced_coins"].add(trade.fee_coin)
            elif fee_usd is not None:
                acc["fee_usdt"] += fee_usd * share
            acc["trade_count"] += share
            acc["raw_trade_hits"] += 1
            if len(active) > 1:
                for other_rid, _ in active:
                    if other_rid != rid:
                        prev_sum, prev_cnt = acc["peer_share_sum"].get(other_rid, (0.0, 0))
                        acc["peer_share_sum"][other_rid] = (prev_sum + share, prev_cnt + 1)

    # 逐笔账本流水归属（使用截断后 leg_win_by_round；FUNDING_FEE / INTEREST_ISOLATED / SECURITY_DIVIDEND / LIQUIDATION_FEE）
    for brow in bundle.book_rows:
        active = []
        for rid, leg_map in specs_by_round.items():
            for lg, sp in leg_map.items():
                if not sp.is_gc:
                    continue
                w = leg_win_by_round.get((rid, lg), win_by_round[rid])
                if not (w[0] <= brow.create_time_ms <= w[1]):
                    continue
                if _item_matches_leg(
                    sub_exchange=brow.sub_exchange,
                    dex=brow.dex,
                    market_type=brow.market_type,
                    canonical_base=brow.canonical_base,
                    explicit_dex=brow.explicit_dex,
                    spec=sp,
                ):
                    active.append((rid, sp))
        if not active:
            continue
        if len(active) == 1:
            shares = {f"{active[0][0]}|{active[0][1].leg}": 1.0}
        else:
            active_rows = [row_by_id[rid] for rid, _ in active]
            unique_by_rid = {rid: sp for rid, sp in active}
            w_start = max(win_by_round[rid][0] for rid in unique_by_rid)
            w_end = min(win_by_round[rid][1] for rid in unique_by_rid)
            raw_weights = _compute_leg_activity_weights(
                active_rows,
                events_by_round,
                unique_by_rid,
                w_start,
                w_end,
                for_funding=True,
            )
            total_w = sum(raw_weights.values()) or 1.0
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
                if not sp.is_gc:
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
                ):
                    leg_acc[(rid, lg)]["pos_checks"].append(
                        {
                            "position_id": prow.position_id,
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
        trade_pnl_sum = 0.0
        funding_sum = 0.0
        fee_sum = 0.0
        trade_count_sum = 0
        funding_count_sum = 0
        any_hit = False

        for lg in ("A", "B"):
            sp = leg_map.get(lg)
            acc = leg_acc[(rid, lg)]
            if sp is None or not sp.is_gc:
                estimated_legs.append(lg)
                continue
            unpriced_coins.update(acc["unpriced_coins"])
            if acc["pos_checks"]:
                pos_history_check[lg] = acc["pos_checks"][:6]
            peers = shared_peers_by_round_leg.get((rid, lg), [])
            if peers:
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
                continue
            any_hit = True
            verified_legs.append(lg)

            o_qty = acc["open_qty"]
            c_qty = acc["close_qty"]
            o_avg = (acc["open_cost_raw"] / o_qty) if o_qty > 0 else None
            c_avg = (acc["close_cost_raw"] / c_qty) if c_qty > 0 else None
            open_avg_by_leg[lg] = _round_opt(o_avg, 8)
            close_avg_by_leg[lg] = _round_opt(c_avg, 8)

            # 单腿已实现价差盈亏：优先采信全部平仓成交自带的 rpnl；若缺失则按 VWAP 计算
            leg_trade_pnl = 0.0
            if c_qty > 0:
                if acc["has_rpnl"] and acc["all_close_have_rpnl"]:
                    leg_trade_pnl = acc["rpnl_sum"]
                elif o_avg is not None and c_avg is not None:
                    matched_qty = min(o_qty, c_qty)
                    leg_trade_pnl = (
                        (c_avg - o_avg) * matched_qty
                        if lg == "A"
                        else (o_avg - c_avg) * matched_qty
                    )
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

        # 决定四态徽标（严格诚实，绝不将共享或单腿伪装成精确独享真账）
        if shared_legs:
            status: Literal["ESTIMATED", "PARTIAL", "SHARED_LEG", "VERIFIED"] = "SHARED_LEG"
        elif estimated_legs:
            status = "PARTIAL"
        else:
            status = "VERIFIED"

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

        meta: dict[str, Any] = {
            "account_label": account_label,
            "verified_legs": verified_legs,
            "estimated_legs": estimated_legs,
            "shared_legs": shared_legs,
            "shared_leg_peers": shared_leg_peers,
            "fee_unpriced_coins": sorted(unpriced_coins),
            "pos_history_check": pos_history_check,
            "in_flight": round_status == "OPEN",
        }
        outcomes.append(
            RoundReconcileOutcome(
                round_id=rid,
                reconcile_status=status,
                reconciled_at_ms=now_ms,
                reconcile_error=(
                    f"存在未定价非稳定币手续费/流水: {','.join(sorted(unpriced_coins))}"
                    if unpriced_coins
                    else None
                ),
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


class AstroTradeReconcilerService:
    """单飞、限频、只读的实盘留档真账对账协调器。"""

    def __init__(
        self,
        repo: Any,
        *,
        account_connection_service: Any = None,
        settings: Any = None,
        adapter: VenueTradeReconcilerAdapter | None = None,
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
        self._price_lookup = price_lookup
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._mono_fn = mono_fn
        self._min_batch_interval_s = max(0.0, float(min_batch_interval_s))
        self._min_single_interval_s = max(0.0, float(min_single_interval_s))
        self._lock = asyncio.Lock()
        self._last_batch_mono = -1e9
        self._last_single_mono = -1e9

    async def is_key_configured(self) -> bool:
        creds = await resolve_gate_crossex_credentials(
            self.account_connection_service,
            self.settings,
        )
        return creds.status == "ok"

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

            # 1) 无论是否配 Key，先修复仍处于估算态的已平仓轮次（用 REDUCE/CLOSE 累加取代残仓浮盈）
            est_repaired_ids = await self._repair_estimated_rounds(target_rounds)

            # 2) 解析纯只读 Gate CrossEx 凭据（严禁碰 crossex_exec 交易 Key）
            creds = await resolve_gate_crossex_credentials(
                self.account_connection_service,
                self.settings,
            )
            if creds.status != "ok":
                return {
                    "ok": False,
                    "key_configured": False,
                    "account_label": "",
                    "status": creds.status,
                    "message": creds.message,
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
                    "account_label": creds.account_label,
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

            # 3) 仅筛选至少含一条 gc-* 腿的轮次拉取 Gate CrossEx 合并时间窗
            gc_targets = [
                r
                for r in target_rounds
                if str(r.get("buy_ex") or "").lower().startswith("gc-")
                or str(r.get("sell_ex") or "").lower().startswith("gc-")
            ]
            if not gc_targets:
                return {
                    "ok": True,
                    "key_configured": True,
                    "account_label": creds.account_label,
                    "status": "ok",
                    "message": "所选轮次均不含 Gate CrossEx 腿，已保留/更新估算结果",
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

            # 按邻近时间窗聚类分段拉取，避免在间隔数天/数周的空白期空扫全账户流水；
            # 若为单轮对账且存在真实并发共享腿重叠 peer，一并纳入连通 peer 重算落盘保障总量守恒
            raw_windows = [_round_window(r, now_ms) for r in gc_targets]
            merged_windows = _merge_time_windows(raw_windows)
            all_overlap_rounds = await self.repo.list_all_rounds_for_overlap(
                merged_windows[0][0], merged_windows[-1][1]
            )
            if round_id:
                target_rids = {str(r["round_id"]) for r in gc_targets}
                target_keys: dict[str, set[tuple[str, str, str, str]]] = {}
                target_raw_wins: dict[str, tuple[int, int]] = {}
                for r in gc_targets:
                    rid_k = str(r["round_id"])
                    ks = set()
                    for lg in ("A", "B"):
                        sp = _build_leg_spec(r, lg)
                        if sp is not None and sp.is_gc:
                            ks.add(sp.match_key)
                    target_keys[rid_k] = ks
                    target_raw_wins[rid_k] = _raw_window(r, now_ms)
                for other in all_overlap_rounds:
                    orid = str(other["round_id"])
                    if orid in target_rids:
                        continue
                    if not (
                        str(other.get("buy_ex") or "").lower().startswith("gc-")
                        or str(other.get("sell_ex") or "").lower().startswith("gc-")
                    ):
                        continue
                    o_keys = set()
                    for lg in ("A", "B"):
                        sp = _build_leg_spec(other, lg)
                        if sp is not None and sp.is_gc:
                            o_keys.add(sp.match_key)
                    o_raw = _raw_window(other, now_ms)
                    for trid in list(target_rids):
                        traw = target_raw_wins[trid]
                        if (o_keys & target_keys[trid]) and max(traw[0], o_raw[0]) < min(traw[1], o_raw[1]):
                            gc_targets.append(other)
                            target_rids.add(orid)
                            target_keys[orid] = o_keys
                            target_raw_wins[orid] = o_raw
                            break
                merged_windows = _merge_time_windows([_round_window(r, now_ms) for r in gc_targets])

            try:
                trades_by_id: dict[str, _ParsedTrade] = {}
                book_by_id: dict[str, _ParsedBookRow] = {}
                pos_by_id: dict[tuple[str, int, str], _ParsedPosHistory] = {}
                for seg_start, seg_end in merged_windows:
                    seg_bundle = await self.adapter.fetch_bundle(
                        start_ms=seg_start,
                        end_ms=seg_end,
                        creds=creds,
                    )
                    for tr in seg_bundle.trades:
                        trades_by_id[tr.transaction_id or f"{tr.create_time_ms}:{tr.symbol}:{tr.qty}:{tr.price}"] = tr
                    for br in seg_bundle.book_rows:
                        book_by_id[br.record_id or f"{br.create_time_ms}:{br.symbol}:{br.change}"] = br
                    for pr in seg_bundle.pos_history:
                        pos_by_id[(pr.position_id, pr.update_time_ms, pr.closed_type)] = pr
                bundle = ReconcileBundle(
                    trades=sorted(trades_by_id.values(), key=lambda t: (t.create_time_ms, t.transaction_id)),
                    book_rows=sorted(book_by_id.values(), key=lambda b: (b.create_time_ms, b.record_id)),
                    pos_history=list(pos_by_id.values()),
                )
            except GateCrossExApiError as exc:
                # 失败绝不覆盖已有 VERIFIED 真账，仅在目标轮次记录脱敏错误信息
                for r in gc_targets:
                    await self.repo.record_reconcile_error(
                        str(r["round_id"]),
                        str(exc),
                        now_ms=now_ms,
                    )
                return {
                    "ok": False,
                    "key_configured": True,
                    "account_label": creds.account_label,
                    "status": exc.error_kind,
                    "message": str(exc),
                    "checked_count": len(target_rounds),
                    "verified_count": 0,
                    "shared_count": 0,
                    "partial_count": 0,
                    "estimated_count": len(est_repaired_ids),
                    "failed_count": len(gc_targets),
                    "updated_round_ids": est_repaired_ids,
                    "errors": [{"message": str(exc)}],
                    "retryable": exc.retryable,
                }
            except Exception as exc:  # noqa: BLE001
                err_msg = f"真账对账异常: {type(exc).__name__}"
                for r in gc_targets:
                    await self.repo.record_reconcile_error(
                        str(r["round_id"]),
                        err_msg,
                        now_ms=now_ms,
                    )
                return {
                    "ok": False,
                    "key_configured": True,
                    "account_label": creds.account_label,
                    "status": "error",
                    "message": err_msg,
                    "checked_count": len(target_rounds),
                    "verified_count": 0,
                    "shared_count": 0,
                    "partial_count": 0,
                    "estimated_count": len(est_repaired_ids),
                    "failed_count": len(gc_targets),
                    "updated_round_ids": est_repaired_ids,
                    "errors": [{"message": err_msg}],
                    "retryable": True,
                }

            needed_rids = sorted(
                {str(r["round_id"]) for r in all_overlap_rounds}
                | {str(r["round_id"]) for r in gc_targets}
            )
            events_by_round = await self.repo.list_events_for_rounds(needed_rids)

            outcomes = reconcile_rounds_from_bundle(
                target_rounds=gc_targets,
                all_overlap_rounds=all_overlap_rounds,
                events_by_round=events_by_round,
                bundle=bundle,
                now_ms=now_ms,
                account_label=creds.account_label,
                price_lookup=self._price_lookup,
            )

            verified_cnt = shared_cnt = partial_cnt = est_cnt = failed_cnt = 0
            updated_ids = list(est_repaired_ids)
            errors: list[dict[str, str]] = []
            any_retryable = False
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
                "account_label": creds.account_label,
                "status": "ok",
                "message": (
                    f"核对完成：真账 {verified_cnt} / 共享分摊 {shared_cnt} / 半真账 {partial_cnt} / 估算 {est_cnt}"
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

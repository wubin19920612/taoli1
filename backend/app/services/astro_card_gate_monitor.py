"""已建 Astro 卡片自动开仓门禁与 Gate CrossEx 实盘只读体检巡检服务。

职责与硬边界：
1. 100% 严格实盘只读：严禁下单、改杠杆、改卡、删卡或任何模拟试单/Mock 接口；
2. 第一层（免密钥）：复用 ExchangeOpenGateIndex（8 所 9 路，含平仓专用 evaluate_close_leg，
   实时探针严格限定 okx/bybit，零额外 Hyperliquid /info 权重）+ Gate CrossEx 免密批量规则
   （/api/v4/crossex/rule/symbols + /api/v4/crossex/rule/risk_limits 多档位核算）；
3. 第二层（Gate CrossEx 只读 Key）：纯 httpx + Gate v4 HMAC-SHA512 实盘只读体检全集
   （/api/v4/crossex/accounts + /positions + /positions/leverage + /positions/margin_mode），
   严格防多 Gate 账号静默串号并斩断 httpx 请求头异常链；
4. 热路径绝对零阻塞：后台周期刷新并写入有界内存快照，GET /api/astro/cards O(1) 读取，
   改卡后基于内存缓存即时重算消滞；全容器登记 cache_census.py 严守 1.9G 内存红线。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import hmac
import logging
from math import floor, isfinite
from time import monotonic
import time
from typing import Any, Literal
from urllib.parse import urlencode

import httpx

from app.core.config import Settings
from app.exchanges.base import DEFAULT_HEADERS, parse_float
from app.models.account_connection import AccountConnectionExchange, AccountConnectionSecretPayload
from app.models.market import MarketSnapshot, MarketType
from app.models.web_astro_cards import (
    CardState,
    GateLayer2State,
    GateLookupStatus,
    GateSeverity,
    WebAstroCard,
    WebAstroCardGateIssue,
    WebAstroCardLegGate,
    WebAstroCardOpenGate,
    WebAstroCrossExAccountHealth,
    WebAstroGateHealthCardItem,
    WebAstroGateHealthResponse,
    WebAstroGateMonitorStatus,
)
from app.services.astro_card_attempts import route_key
from app.services.astro_card_core import is_infinity_raw
from app.services.astro_card_projection import (
    build_market_lookup_from_state,
    load_risk_settings_from_state,
)
from app.services.astro_client import AstroClientError
from app.services.exchange_open_gate import (
    CODE_OI_CAP_BLOCKED,
    CODE_OI_CAP_TIGHT,
    CODE_PRICE_LIMIT_BLOCKED,
    CODE_PRICE_LIMIT_TIGHT,
    CODE_PUBLIC_AVAILABLE,
    ExchangeOpenGateIndex,
    LegOpenGateVerdict,
    LivePriceLimitSnapshot,
    OPEN_GATE_MONITOR_RECOVERY_HEADROOM_PCT,
    OPEN_GATE_MONITOR_RECOVERY_OI_RATIO_PCT,
)
from app.services.mobile_summary import (
    Leg,
    card_amounts,
    condition,
    executable_price,
    legs_for,
    number,
    positive,
    text_field,
)

logger = logging.getLogger(__name__)

ASTRO_CARD_GATE_TASK_NAME = "astro-card-gate-monitor"

GATE_CROSSEX_BASE_URL = "https://api.gateio.ws"
CROSSEX_SYMBOLS_PATH = "/api/v4/crossex/rule/symbols"
CROSSEX_RISK_LIMITS_PATH = "/api/v4/crossex/rule/risk_limits"
CROSSEX_ACCOUNTS_PATH = "/api/v4/crossex/accounts"
CROSSEX_POSITIONS_PATH = "/api/v4/crossex/positions"
CROSSEX_LEVERAGE_PATH = "/api/v4/crossex/positions/leverage"
CROSSEX_MARGIN_MODE_PATH = "/api/v4/crossex/positions/margin_mode"

# 后台权威实时限价探针白名单：严禁包含 hyperliquid（兑现零额外 HL /info 权重）
LIVE_PROBE_EXCHANGES: frozenset[str] = frozenset({"okx", "bybit"})

CROSSEX_EXCHANGE_PREFIX: dict[str, str] = {
    "okx": "OKX",
    "bybit": "BYBIT",
    "binance": "BINANCE",
    "gate": "GATE",
    "aster": "ASTER",
    "hyperliquid": "HYPERLIQUID",
    "lighter": "LIGHTER",
}

AUTH_ERROR_LABELS: frozenset[str] = frozenset(
    {
        "INVALID_KEY",
        "INVALID_SIGNATURE",
        "IP_FORBIDDEN",
        "FORBIDDEN",
        "USER_NOT_FOUND",
    }
)

_QUOTE_SUFFIXES: tuple[str, ...] = ("USDT", "USDC", "FDUSD", "BUSD", "USD")

CACHE_MAX_ENTRIES = 512
CARD_CACHE_MAX_ENTRIES = 256
ISSUE_STATE_MAX_ENTRIES = 2048
CROSSEX_BATCH_SIZE = 25

RULE_CACHE_TTL_SECONDS = 30.0
LIVE_CACHE_TTL_SECONDS = 30.0
AUTH_BACKOFF_SECONDS = 600.0
ISSUE_COOLDOWN_SECONDS = 600.0
STARTUP_GRACE_SECONDS = 45.0
MANUAL_REFRESH_MIN_INTERVAL_SECONDS = 5.0

GC_MMR_WARN_PCT = 10.0
GC_MMR_SEVERE_PCT = 25.0
GC_MMR_RECOVER_PCT = 8.0
GC_EXTREME_CAP_UNVERIFIED_MAX_LEV = 3
GC_DELIST_BLOCK_WINDOW_MS = 60 * 60 * 1000
PRICE_LIMIT_TIGHT_RECOVER_HEADROOM_PCT = 3.0
OI_TIGHT_RECOVER_RATIO_PCT = 80.0

# Gate CrossEx 账户口径：maintenance_margin_rate = margin_balance / maintenance_margin（越大越安全）
ACCOUNT_MMR_CRITICAL = 1.25
ACCOUNT_MMR_WARN = 1.50
ACCOUNT_MMR_RECOVER_CRITICAL = 1.35
ACCOUNT_MMR_RECOVER_WARN = 1.65

# 连续数值/防抖项需连续 2 拍确认，其余离散硬阻断 1 拍即报
_TWO_HIT_CODES: frozenset[str] = frozenset(
    {
        CODE_PRICE_LIMIT_TIGHT,
        CODE_OI_CAP_TIGHT,
        "CLOSE_PRICE_LIMIT_TIGHT",
        "GC_MMR_SPIKE",
        "GC_RISK_LIMIT_BELOW_CARD_CAP",
        "GC_SYMBOL_MISSING",
        "GC_ACCOUNT_LEVERAGE_HIGHER_THAN_CARD",
        "GC_MARGIN_MODE_ISOLATED",
        "GC_ACCOUNT_MMR_LOW",
        "GC_ACCOUNT_MODE_MISMATCH",
    }
)

_CARD_STATE_ZH: dict[str, str] = {
    "running": "运行中",
    "open_disabled": "已禁开",
    "close_disabled": "已禁平",
    "paused": "已暂停",
}


class GateCrossExClientError(Exception):
    """脱敏后的 Gate CrossEx 客户端异常：仅保留安全元数据，绝不携带请求头或签名。"""

    def __init__(
        self,
        kind: str,
        *,
        status_code: int | None = None,
        label: str = "",
        is_auth_error: bool = False,
    ) -> None:
        super().__init__(kind)
        self.kind = kind
        self.status_code = status_code
        self.label = label
        self.is_auth_error = is_auth_error


def gate_v4_sign(
    secret: str,
    method: str,
    path: str,
    query: str,
    body: str,
    timestamp: str,
) -> str:
    """Gate API v4 HMAC-SHA512 签名（与 crossex_exec/transport.py 完全同源）。"""
    body_hash = hashlib.sha512(body.encode("utf-8")).hexdigest()
    preimage = "\n".join((method.upper(), path, query, body_hash, str(timestamp)))
    return hmac.new(secret.encode("utf-8"), preimage.encode("utf-8"), hashlib.sha512).hexdigest()


def mask_credential_key(api_key: str) -> str:
    """脱敏展示 API Key 尾号，不暴露完整凭据。"""
    cleaned = api_key.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 4:
        return "****"
    return f"****{cleaned[-4:]}"


def snapshot_key_for_pair(pair: dict[str, Any]) -> str:
    """Web 投影与后台巡检唯一共享的卡片快照键。"""
    raw_id = pair.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return f"id:{raw_id.strip()}"
    return f"rk:{route_key(pair)}"


def _parse_pos_int_leverage(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    num = parse_float(value)
    if num is None or not isfinite(num) or num < 1.0 or num > 1000.0:
        return None
    lev = int(floor(num))
    return lev if 1 <= lev <= 1000 else None


def _parse_nonneg_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    num = parse_float(value)
    if num is None or not isfinite(num) or num < 0.0:
        return None
    return float(num)


def _parse_pos_float(value: Any) -> float | None:
    num = _parse_nonneg_float(value)
    return num if (num is not None and num > 0.0) else None


def _parse_delist_ms(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    num = parse_float(value)
    if num is None or not isfinite(num) or num <= 0:
        return None
    val = int(num)
    if val < 10_000_000_000:
        val *= 1000
    return val


def _strip_quote_suffix(raw: str, preferred_quote: str = "") -> tuple[str, str]:
    up = raw.strip().upper().replace("/", "").replace("-", "").replace("_", "")
    pref = preferred_quote.strip().upper()
    quotes = tuple(dict.fromkeys(([pref] if pref in _QUOTE_SUFFIXES else []) + list(_QUOTE_SUFFIXES)))
    for q in quotes:
        if up.endswith(q) and len(up) > len(q):
            return up[: -len(q)], q
    return up, (pref if pref in _QUOTE_SUFFIXES else "USDT")


def _resolve_crossex_symbol_candidates_from_parts(
    *,
    exchange: str,
    market_type: MarketType | str,
    raw_symbol: str | None = None,
    symbol: str | None = None,
    original_quote_currency: str | None = None,
    dex: str | None = None,
) -> tuple[Literal["ok", "unsupported_venue"], list[str], str | None]:
    ex = exchange.strip().lower().removeprefix("gc-")
    if ex in {"hl", "hyper"}:
        ex = "hyperliquid"
    prefix = CROSSEX_EXCHANGE_PREFIX.get(ex)
    if prefix is None:
        return "unsupported_venue", [], None

    mt_val = market_type.value if isinstance(market_type, MarketType) else str(market_type or "future").strip().lower()
    biz = "SPOT" if mt_val == MarketType.SPOT.value else "FUTURE"
    raw_sym = (raw_symbol or "").strip()
    sym_str = (symbol or "").strip()
    orig_quote = (original_quote_currency or "").strip().upper()

    if ex == "hyperliquid":
        dex_hint = (dex or "").strip().lower()
        if ":" in raw_sym:
            dex_part, coin_part = raw_sym.split(":", 1)
            eff_dex = dex_part.strip().lower() or dex_hint or "main"
            coin = coin_part.strip()
        elif raw_sym:
            eff_dex = dex_hint or "main"
            coin = raw_sym
        elif sym_str:
            eff_dex = dex_hint or "main"
            # legs_for(pair) 生成的 leg.symbol 带 USDT/USDC 后缀，须先剥离计价币防双后缀
            coin, _ = _strip_quote_suffix(sym_str, "USDC")
        else:
            return "ok", [], dex_hint or "main"
        if not coin:
            return "ok", [], eff_dex
        coin_variants = list(dict.fromkeys([coin, coin.upper()]))
        candidates: list[str] = []
        if eff_dex != "main":
            for cv in coin_variants:
                candidates.append(f"HYPERLIQUID_{biz}_{eff_dex}:{cv}_USDC")
        for cv in coin_variants:
            candidates.append(f"HYPERLIQUID_{biz}_{cv}_USDC")
        return "ok", list(dict.fromkeys(candidates)), eff_dex

    if ex == "lighter":
        src = raw_sym or sym_str
        base = src.strip().upper()
        for sep_q in ("-USDC", "_USDC", "/USDC", "-USD", "_USD", "/USD"):
            if base.endswith(sep_q) and len(base) > len(sep_q):
                base = base[: -len(sep_q)]
                break
        else:
            for suf in ("USDC", "USDT", "USD"):
                if base.endswith(suf) and len(base) > len(suf):
                    base = base[: -len(suf)]
                    break
        if not base:
            return "ok", [], None
        return "ok", [f"LIGHTER_{biz}_{base}_USDC"], None

    if ex == "okx":
        if raw_sym:
            cleaned = raw_sym.upper()
            if cleaned.endswith("-SWAP"):
                cleaned = cleaned[:-5]
            parts = [p for p in cleaned.split("-") if p]
            if len(parts) >= 2:
                raw_base, quote = parts[0], parts[1]
            else:
                raw_base, quote = _strip_quote_suffix(cleaned, orig_quote)
        elif sym_str:
            raw_base, quote = _strip_quote_suffix(sym_str, orig_quote)
        else:
            return "ok", [], None
        if not raw_base:
            return "ok", [], None
        return "ok", [f"OKX_{biz}_{raw_base}_{quote}"], None

    if ex == "gate":
        if raw_sym:
            cleaned = raw_sym.upper()
            parts = [p for p in cleaned.split("_") if p]
            if len(parts) >= 2:
                raw_base, quote = parts[0], parts[1]
            else:
                raw_base, quote = _strip_quote_suffix(cleaned, orig_quote)
        elif sym_str:
            raw_base, quote = _strip_quote_suffix(sym_str, orig_quote)
        else:
            return "ok", [], None
        if not raw_base:
            return "ok", [], None
        return "ok", [f"GATE_{biz}_{raw_base}_{quote}"], None

    # binance / bybit / aster：Bybit 无分隔符 *PERP 为 USDC 永续，对应 CrossEx BYBIT_FUTURE_{BASE}_USDC
    if raw_sym:
        raw_up = raw_sym.upper().replace("/", "").replace("-", "").replace("_", "")
        if ex == "bybit" and biz == "FUTURE" and raw_up.endswith("PERP") and len(raw_up) > 4:
            raw_base, quote = raw_up[:-4], "USDC"
        else:
            raw_base, quote = _strip_quote_suffix(raw_sym, orig_quote)
    elif sym_str:
        raw_base, quote = _strip_quote_suffix(sym_str, orig_quote)
        if orig_quote in _QUOTE_SUFFIXES:
            quote = orig_quote
    else:
        return "ok", [], None
    if not raw_base:
        return "ok", [], None
    return "ok", [f"{prefix}_{biz}_{raw_base}_{quote}"], None


def resolve_crossex_symbol_candidates(
    leg: Leg,
    market: MarketSnapshot | None,
) -> tuple[Literal["ok", "unsupported_venue"], list[str], str | None]:
    """按单所异构规则精确推导 Gate CrossEx 合约符号候选列表与 HL 期望 tag。

    返回 `(status, candidates, expected_hl_dex)`：
    - 严禁直接把带 `-USDT-SWAP` / `_USDT` / `USDT` 后缀的 `raw_symbol` 原样拼接；
    - 保留 `1000PEPE` / `kPEPE` 等原生交易所 base，并将 Bybit `*PERP` 规范映射至 `BYBIT_FUTURE_{BASE}_USDC`；
    - Hyperliquid 区分 `main` 与 HIP-3 子 DEX，并输出 `expected_hl_dex` 供匹配 `row["tag"]`。
    """
    raw_sym = market.raw_symbol.strip() if (market is not None and market.raw_symbol) else ""
    orig_quote = (
        str(getattr(market, "original_quote_currency", "") or getattr(market, "quote", "") or "").strip().upper()
        if market is not None
        else ""
    )
    dex_hint = (leg.dex or (market.dex if market is not None else None) or "").strip().lower()
    return _resolve_crossex_symbol_candidates_from_parts(
        exchange=leg.exchange,
        market_type=leg.market_type,
        raw_symbol=raw_sym,
        symbol=leg.symbol,
        original_quote_currency=orig_quote,
        dex=dex_hint,
    )


def _hl_tag_matches(row: dict[str, Any], expected_hl_dex: str | None) -> bool:
    if expected_hl_dex is None:
        return True
    tag = str(row.get("tag") or "").strip().lower()
    if expected_hl_dex == "main":
        return tag in ("", "main")
    return tag == expected_hl_dex


def _restore_native_quote_price(price: float | None, market: MarketSnapshot | None) -> float | None:
    """将经过 USDC/USD->USDT FX 折算后的价格还原回原生计价币空间，便于与原生 live_probe 精确对比。"""
    if price is None or not isfinite(price) or price <= 0.0:
        return None
    if market is None:
        return float(price)
    orig_q = str(getattr(market, "original_quote_currency", "") or "").strip().upper()
    fx_src = getattr(market, "quote_conversion_source", None)
    fx_rate = parse_float(getattr(market, "quote_conversion_rate", None))
    if orig_q and orig_q != "USDT" and fx_src and fx_rate is not None and isfinite(fx_rate) and fx_rate > 0.0:
        return float(price) / fx_rate
    return float(price)


def _set_bounded(cache: OrderedDict[Any, Any], key: Any, value: Any, max_entries: int) -> None:
    if key in cache:
        cache.move_to_end(key)
    cache[key] = value
    while len(cache) > max_entries:
        cache.popitem(last=False)


@dataclass(frozen=True, slots=True)
class CrossExSymbolRule:
    symbol: str
    exchange_type: str
    business_type: str
    state: str
    support_cross: bool
    default_leverage: int | None
    delist_time_ms: int | None
    tag: str


@dataclass(frozen=True, slots=True)
class CrossExRiskTier:
    tier: int
    min_risk_limit_value: float
    max_risk_limit_value: float
    leverage_max: int
    maintenance_rate: float


@dataclass(frozen=True, slots=True)
class CrossExPositionSnap:
    symbol: str
    side: str
    qty: float
    mark_price: float | None
    notional_usdt: float
    leverage: int | None
    margin_mode: str | None
    liq_price: float | None


@dataclass(slots=True)
class _SymbolCacheEntry:
    fetched_mono: float
    rules_by_tag: dict[str, CrossExSymbolRule]
    ever_matched: bool = False
    consecutive_missing: int = 0
    last_batch_healthy: bool = False

    def match_rule(self, expected_hl_dex: str | None) -> CrossExSymbolRule | None:
        if not self.rules_by_tag:
            return None
        if expected_hl_dex is None:
            return next(iter(self.rules_by_tag.values()))
        norm = expected_hl_dex.strip().lower() or "main"
        return self.rules_by_tag.get(norm)


@dataclass(slots=True)
class _RiskLimitCacheEntry:
    fetched_mono: float
    tiers: tuple[CrossExRiskTier, ...]


@dataclass(slots=True)
class _LiveCacheEntry:
    fetched_mono: float
    value: Any


@dataclass(slots=True)
class _IssueTrackState:
    active: bool = False
    consecutive_hits: int = 0
    notified: bool = False
    last_notified_mono: float = -1e9
    last_severity: Literal["warning", "blocked"] | None = None
    last_card_id: str | None = None
    last_wants_auto_open: bool = False


@dataclass(slots=True)
class _LegCachedInputs:
    leg: Leg
    route_exchange: str
    is_gc: bool
    open_side: Literal["buy", "sell"]
    close_side: Literal["buy", "sell"]
    raw_symbol: str | None
    open_verdict: LegOpenGateVerdict | None
    close_verdict: LegOpenGateVerdict | None
    native_max_leverage: int | None
    gc_lookup_status: GateLookupStatus
    gc_symbol: str | None
    gc_rule: CrossExSymbolRule | None
    gc_symbol_entry: _SymbolCacheEntry | None
    gc_tiers: tuple[CrossExRiskTier, ...]
    gc_account_leverage: int | None
    gc_account_leverage_source: Literal["explicit", "default", "position", "unknown"]
    gc_margin_mode: str | None
    gc_position_qty: float | None
    gc_position_notional_usdt: float | None
    gc_position_liq_price: float | None
    card_leg_notional_usdt: float | None
    shared_multi_lev_symbol: bool


@dataclass(slots=True)
class _CardGateCacheEntry:
    snapshot_key: str
    route_k: str
    card_id: str | None
    name: str
    pair_type: str
    buy_ex: str
    sell_ex: str
    state: CardState
    holding: bool
    wants_auto_open: bool
    card_leverage: int | None
    max_trade_usdt: float | None
    max_notional: float | None
    open_gate: WebAstroCardOpenGate
    leg_a_inputs: _LegCachedInputs | None
    leg_b_inputs: _LegCachedInputs | None
    layer2_state: GateLayer2State
    crossex_account_mode: str | None
    had_full_eval: bool = False
    checked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _ResolvedLayer2Creds:
    source: Literal["env", "account_connection", "none"]
    state: GateLayer2State
    message: str
    account_label: str
    credential_hint: str
    backoff_key: str
    api_key: str = field(default="", repr=False)
    api_secret: str = field(default="", repr=False)


def _parse_crossex_symbol_row(row: dict[str, Any]) -> CrossExSymbolRule | None:
    symbol = str(row.get("symbol") or "").strip()
    if not symbol:
        return None
    support_raw = row.get("support_cross")
    if isinstance(support_raw, bool):
        support_cross = support_raw
    elif support_raw is None or str(support_raw).strip() == "":
        support_cross = True
    else:
        support_cross = str(support_raw).strip().lower() != "false"
    return CrossExSymbolRule(
        symbol=symbol,
        exchange_type=str(row.get("exchange_type") or "").strip().upper(),
        business_type=str(row.get("business_type") or "").strip().upper(),
        state=str(row.get("state") or "").strip().lower() or "unknown",
        support_cross=support_cross,
        default_leverage=_parse_pos_int_leverage(row.get("default_leverage")),
        delist_time_ms=_parse_delist_ms(row.get("delist_time")),
        tag=str(row.get("tag") or "").strip().lower(),
    )


def _parse_crossex_risk_tiers(raw_tiers: Any) -> tuple[CrossExRiskTier, ...]:
    if not isinstance(raw_tiers, list):
        return ()
    parsed: list[CrossExRiskTier] = []
    for idx, item in enumerate(raw_tiers, start=1):
        if not isinstance(item, dict):
            continue
        lev_max = _parse_pos_int_leverage(item.get("leverage_max"))
        max_val = _parse_nonneg_float(item.get("max_risk_limit_value"))
        min_val = _parse_nonneg_float(item.get("min_risk_limit_value")) or 0.0
        mmr = _parse_nonneg_float(item.get("maintenance_rate"))
        tier_no = _parse_pos_int_leverage(item.get("tier")) or idx
        if lev_max is None or max_val is None or mmr is None:
            continue
        parsed.append(
            CrossExRiskTier(
                tier=tier_no,
                min_risk_limit_value=min_val,
                max_risk_limit_value=max_val,
                leverage_max=lev_max,
                maintenance_rate=mmr,
            )
        )
    parsed.sort(key=lambda t: (t.max_risk_limit_value, t.tier))
    return tuple(parsed)


def _select_tiers(
    tiers: tuple[CrossExRiskTier, ...],
    target_notional: float,
) -> tuple[CrossExRiskTier | None, CrossExRiskTier | None, CrossExRiskTier | None]:
    """返回 `(tier1, effective_tier, max_tier)`。"""
    if not tiers:
        return None, None, None
    tier1 = tiers[0]
    max_tier = tiers[-1]
    if target_notional <= 0.0:
        return tier1, tier1, max_tier
    for t in tiers:
        if t.max_risk_limit_value >= target_notional:
            return tier1, t, max_tier
    return tier1, max_tier, max_tier


def _parse_crossex_account(payload: Any, checked_at: datetime) -> WebAstroCrossExAccountHealth | None:
    if not isinstance(payload, dict):
        return None
    account_mode = str(payload.get("account_mode") or "").strip() or None
    position_mode = str(payload.get("position_mode") or "").strip() or None
    margin_balance = _parse_nonneg_float(payload.get("margin_balance"))
    maintenance_margin = _parse_nonneg_float(payload.get("maintenance_margin"))
    mmr_raw = _parse_nonneg_float(payload.get("maintenance_margin_rate"))
    available_margin = _parse_nonneg_float(payload.get("available_margin"))
    mmr_rate: float | None = None
    if maintenance_margin is not None and maintenance_margin > 0.0:
        if mmr_raw is not None and mmr_raw > 0.0:
            mmr_rate = round(mmr_raw, 4)
        elif margin_balance is not None:
            mmr_rate = round(margin_balance / maintenance_margin, 4)
    return WebAstroCrossExAccountHealth(
        account_mode=account_mode,
        position_mode=position_mode,
        margin_balance_usdt=round(margin_balance, 2) if margin_balance is not None else None,
        maintenance_margin_usdt=round(maintenance_margin, 2) if maintenance_margin is not None else None,
        maintenance_margin_rate=mmr_rate,
        available_margin_usdt=round(available_margin, 2) if available_margin is not None else None,
        active_positions_count=0,
        checked_at=checked_at,
    )


def _parse_crossex_positions(payload: Any) -> dict[str, CrossExPositionSnap]:
    if not isinstance(payload, list):
        return {}
    agg: dict[str, CrossExPositionSnap] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        raw_qty = parse_float(row.get("position_qty"))
        if raw_qty is None or not isfinite(raw_qty) or raw_qty == 0.0:
            continue
        qty = abs(float(raw_qty))
        mark = _parse_pos_float(row.get("mark_price"))
        notional = qty * mark if mark is not None else 0.0
        lev = _parse_pos_int_leverage(row.get("leverage"))
        margin_mode = str(row.get("margin_mode") or "").strip().upper() or None
        liq_px = _parse_pos_float(row.get("liq_price") or row.get("liquidation_price"))
        side = str(row.get("position_side") or "").strip().upper() or ("LONG" if raw_qty > 0 else "SHORT")
        prev = agg.get(symbol)
        if prev is None:
            agg[symbol] = CrossExPositionSnap(
                symbol=symbol,
                side=side,
                qty=qty,
                mark_price=mark,
                notional_usdt=notional,
                leverage=lev,
                margin_mode=margin_mode,
                liq_price=liq_px,
            )
        else:
            # 双向持仓合并同一 symbol 的总名义敞口，取更高杠杆与优先保留 ISOLATED 告警信号
            merged_mode = "ISOLATED" if (prev.margin_mode == "ISOLATED" or margin_mode == "ISOLATED") else (margin_mode or prev.margin_mode)
            merged_lev = max(v for v in (prev.leverage, lev) if v is not None) if (prev.leverage is not None or lev is not None) else None
            agg[symbol] = CrossExPositionSnap(
                symbol=symbol,
                side="BOTH" if prev.side != side else side,
                qty=prev.qty + qty,
                mark_price=mark or prev.mark_price,
                notional_usdt=prev.notional_usdt + notional,
                leverage=merged_lev,
                margin_mode=merged_mode,
                liq_price=liq_px or prev.liq_price,
            )
    return agg


def _parse_margin_mode_payload(payload: Any, requested_symbol: str | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(payload, dict):
        if isinstance(payload.get("symbol"), str) and payload.get("margin_mode"):
            sym = payload["symbol"].strip()
            mode = str(payload["margin_mode"]).strip().upper()
            if sym and mode in ("CROSS", "ISOLATED"):
                out[sym] = mode
        elif requested_symbol and payload.get("margin_mode"):
            mode = str(payload["margin_mode"]).strip().upper()
            if mode in ("CROSS", "ISOLATED"):
                out[requested_symbol] = mode
        else:
            for k, v in payload.items():
                if not isinstance(k, str):
                    continue
                if isinstance(v, str) and v.strip().upper() in ("CROSS", "ISOLATED"):
                    out[k.strip()] = v.strip().upper()
                elif isinstance(v, dict) and isinstance(v.get("margin_mode"), str):
                    mode = v["margin_mode"].strip().upper()
                    if mode in ("CROSS", "ISOLATED"):
                        out[k.strip()] = mode
    elif isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").strip()
            mode = str(item.get("margin_mode") or "").strip().upper()
            if sym and mode in ("CROSS", "ISOLATED"):
                out[sym] = mode
    return out


def _evaluate_leg_from_inputs(
    inputs: _LegCachedInputs,
    *,
    card_leverage: int | None,
    max_trade_usdt: float | None,
    max_notional: float | None,
    is_holding: bool,
    layer2_state: GateLayer2State,
    crossex_account_mode: str | None,
    now_ms: int,
) -> WebAstroCardLegGate:
    """纯内存 O(1) 单腿门禁评估：同时服务后台巡检与改卡后即时重算（P1-2）。"""
    leg_tag: Literal["A", "B"] = "A" if inputs.open_side == "buy" else "B"
    issues: list[WebAstroCardGateIssue] = []

    open_v = inputs.open_verdict
    close_v = inputs.close_verdict
    open_state: GateSeverity = (
        "blocked"
        if (open_v is not None and open_v.state == "blocked")
        else "warning"
        if (open_v is not None and open_v.state == "tight")
        else "ok"
        if open_v is not None
        else "unknown"
    )
    close_state: GateSeverity = (
        "blocked"
        if (close_v is not None and close_v.state == "blocked")
        else "warning"
        if (close_v is not None and close_v.state == "tight")
        else "ok"
        if close_v is not None
        else "unknown"
    )

    # 1. 底层交易所开仓门禁（直接复用 ExchangeOpenGateIndex 统一 reason_code 与阈值，YAGNI-3）
    if open_v is not None:
        if open_v.state == "blocked":
            issues.append(
                WebAstroCardGateIssue(
                    code=open_v.reason_code or "EXCHANGE_OPEN_BLOCKED",
                    severity="blocked",
                    layer="L1_EXCHANGE",
                    scope="open",
                    leg=leg_tag,
                    title=f"{leg_tag}腿 {inputs.route_exchange} {open_v.title}",
                    detail=open_v.detail,
                    action_hint=f"请核查 {inputs.leg.exchange.upper()} 开仓限制或先单卡禁开",
                )
            )
        elif open_v.state == "tight" and open_v.reason_code in (CODE_PRICE_LIMIT_TIGHT, CODE_OI_CAP_TIGHT):
            issues.append(
                WebAstroCardGateIssue(
                    code=open_v.reason_code,
                    severity="warning",
                    layer="L1_EXCHANGE",
                    scope="open",
                    leg=leg_tag,
                    title=f"{leg_tag}腿 {inputs.route_exchange} {open_v.title}",
                    detail=open_v.detail,
                    action_hint=f"注意 {inputs.leg.exchange.upper()} 吃单滑点与保护带余量",
                )
            )

    # 2. 持仓平仓门禁（严格使用 evaluate_close_leg，绝不把 reduce_only 反报成禁平仓，P0-4）
    if is_holding and close_v is not None:
        if close_v.state == "blocked":
            close_code = (
                "CLOSE_PRICE_LIMIT_BLOCKED"
                if close_v.reason_code == CODE_PRICE_LIMIT_BLOCKED
                else "EXCHANGE_CLOSE_BLOCKED"
            )
            issues.append(
                WebAstroCardGateIssue(
                    code=close_code,
                    severity="blocked",
                    layer="L1_EXCHANGE",
                    scope="close",
                    leg=leg_tag,
                    title=f"{leg_tag}腿 {inputs.route_exchange} {close_v.title}",
                    detail=close_v.detail,
                    action_hint=f"持仓腿平仓受阻，请立即人工检查 {inputs.leg.exchange.upper()} 盘口与风控状态",
                )
            )
        elif close_v.state == "tight" and close_v.reason_code == CODE_PRICE_LIMIT_TIGHT:
            issues.append(
                WebAstroCardGateIssue(
                    code="CLOSE_PRICE_LIMIT_TIGHT",
                    severity="warning",
                    layer="L1_EXCHANGE",
                    scope="close",
                    leg=leg_tag,
                    title=f"{leg_tag}腿 {inputs.route_exchange} {close_v.title}",
                    detail=close_v.detail,
                    action_hint=f"持仓平仓方向贴近限价墙，留意滑点拒单",
                )
            )

    is_future = inputs.leg.market_type == MarketType.FUTURE
    gc_rule = inputs.gc_rule
    gc_state = gc_rule.state if gc_rule is not None else None
    gc_support_cross = gc_rule.support_cross if gc_rule is not None else None
    gc_delist_ms = gc_rule.delist_time_ms if gc_rule is not None else None
    gc_default_lev = gc_rule.default_leverage if gc_rule is not None else None

    # 3. Gate CrossEx 符号状态校验（P0-1 + P0-3 + P2-1）
    if inputs.is_gc:
        if gc_rule is not None:
            if gc_rule.state != "live":
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_SYMBOL_SUSPENDED",
                        severity="blocked",
                        layer="L1_CROSSEX",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿 CrossEx 暂停({gc_rule.state})",
                        detail=f"Gate CrossEx 合约 {gc_rule.symbol} 当前状态为 {gc_rule.state}，禁止开仓",
                        action_hint="请先单卡禁开或核查 Gate CrossEx 公告",
                    )
                )
            elif gc_rule.support_cross is False:
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_SYMBOL_SUSPENDED",
                        severity="blocked",
                        layer="L1_CROSSEX",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿 CrossEx 不支持全仓",
                        detail=f"Gate CrossEx 合约 {gc_rule.symbol} support_cross=false，全仓账户不可开仓",
                        action_hint="请单卡禁开或更换非 gc-* 路由",
                    )
                )
            elif gc_rule.delist_time_ms is not None and (gc_rule.delist_time_ms - now_ms) <= GC_DELIST_BLOCK_WINDOW_MS:
                mins_left = max(0, int((gc_rule.delist_time_ms - now_ms) // 60_000))
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_SYMBOL_SUSPENDED",
                        severity="blocked",
                        layer="L1_CROSSEX",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿 CrossEx 临近下架(余 {mins_left}m)",
                        detail=f"Gate CrossEx 合约 {gc_rule.symbol} 将在 {mins_left} 分钟内下架",
                        action_hint="请立即禁开并规划持仓平仓",
                    )
                )
        elif (
            inputs.gc_symbol_entry is not None
            and inputs.gc_symbol_entry.ever_matched
            and inputs.gc_symbol_entry.last_batch_healthy
            and inputs.gc_symbol_entry.consecutive_missing >= 1
        ):
            issues.append(
                WebAstroCardGateIssue(
                    code="GC_SYMBOL_MISSING",
                    severity="warning",
                    layer="L1_CROSSEX",
                    scope="open",
                    leg=leg_tag,
                    title=f"{leg_tag}腿 CrossEx 规则列表消失",
                    detail=f"此前正常命中的 {inputs.gc_symbol} 本拍未出现在健康的 rule/symbols 返回中",
                    action_hint="请核查 Gate CrossEx 是否下架或变更合约名",
                )
            )

    # 4. 仅针对永续腿进行杠杆、多档位风险限额、MMR 与全逐仓模式校验（P0-2 + P0-5 + P1-6 + P2-2 + YAGNI-2）
    gc_tier1_lev: int | None = None
    gc_eff_tier_no: int | None = None
    gc_eff_lev: int | None = None
    gc_eff_mmr_pct: float | None = None
    gc_max_risk_usdt: float | None = None
    target_notional: float | None = None

    if is_future:
        if inputs.is_gc and inputs.gc_tiers:
            target_notional = max(
                float(max_trade_usdt or 0.0),
                float(inputs.card_leg_notional_usdt or 0.0),
                float(inputs.gc_position_notional_usdt or 0.0),
                float(max_notional or 0.0),
            )
            tier1, eff_tier, max_tier = _select_tiers(inputs.gc_tiers, target_notional)
            if tier1 is not None:
                gc_tier1_lev = tier1.leverage_max
            if eff_tier is not None:
                gc_eff_tier_no = eff_tier.tier
                gc_eff_lev = eff_tier.leverage_max
                gc_eff_mmr_pct = round(eff_tier.maintenance_rate * 100.0, 2)
            if max_tier is not None:
                gc_max_risk_usdt = round(max_tier.max_risk_limit_value, 2)

            if (
                max_tier is not None
                and target_notional > 0.0
                and max_tier.max_risk_limit_value > 0.0
                and target_notional > max_tier.max_risk_limit_value
            ):
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_RISK_LIMIT_BELOW_CARD_CAP",
                        severity="warning",
                        layer="L1_CROSSEX",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿 CrossEx 最高风险限额低于卡面额度",
                        detail=(
                            f"{inputs.gc_symbol} 最高档位风险限额 {max_tier.max_risk_limit_value:.0f} U "
                            f"< 目标名义额 {target_notional:.0f} U"
                        ),
                        action_hint=f"建议下调卡片总仓位上限至 <= {max_tier.max_risk_limit_value:.0f} U",
                    )
                )

            if gc_eff_mmr_pct is not None and gc_eff_mmr_pct >= GC_MMR_WARN_PCT:
                mmr_tag = "极危" if gc_eff_mmr_pct >= GC_MMR_SEVERE_PCT else "偏高"
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_MMR_SPIKE",
                        severity="warning",
                        layer="L1_CROSSEX",
                        scope="holding" if is_holding else "open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿 CrossEx MMR {mmr_tag}({gc_eff_mmr_pct:.1f}%)",
                        detail=(
                            f"{inputs.gc_symbol} 第 {gc_eff_tier_no} 档维持保证金率已达 {gc_eff_mmr_pct:.2f}%"
                            f"（上限杠杆 {gc_eff_lev}x），强平与母账户限杠拒单风险显著升高"
                        ),
                        action_hint="留意强平缓冲与 CrossEx 动态压杠风险，谨慎加仓",
                    )
                )

        # 合并卡面杠杆超上限校验（避免 gc 腿同时吐两条重复的杠杆 P0，P1-6）
        native_cap = inputs.native_max_leverage
        if card_leverage is not None and card_leverage > 0:
            first_order_bottlenecks: list[str] = []
            if native_cap is not None and card_leverage > native_cap:
                first_order_bottlenecks.append(f"底层 {inputs.leg.exchange.upper()} 上限 {native_cap}x")
            if inputs.is_gc and gc_tier1_lev is not None and card_leverage > gc_tier1_lev:
                first_order_bottlenecks.append(f"CrossEx 首档上限 {gc_tier1_lev}x")
            if first_order_bottlenecks:
                eff_target = min(
                    v for v in (native_cap, gc_eff_lev, gc_tier1_lev) if v is not None
                )
                issues.append(
                    WebAstroCardGateIssue(
                        code="LEVERAGE_EXCEEDS_CAP",
                        severity="blocked",
                        layer="L1_CROSSEX" if inputs.is_gc and gc_tier1_lev is not None and card_leverage > gc_tier1_lev else "L1_EXCHANGE",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿卡面杠杆超上限(首单即拒)",
                        detail=f"卡片杠杆 {card_leverage}x 超出 {' / '.join(first_order_bottlenecks)}",
                        action_hint=f"请将卡片杠杆下调至 <= {eff_target}x",
                    )
                )
            elif inputs.is_gc and gc_eff_lev is not None and card_leverage > gc_eff_lev:
                issues.append(
                    WebAstroCardGateIssue(
                        code="LEVERAGE_EXCEEDS_CAP",
                        severity="blocked",
                        layer="L1_CROSSEX",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿目标档位杠杆超限({gc_eff_lev}x)",
                        detail=(
                            f"卡片目标名义额 {(target_notional or 0.0):.0f} U 落入第 {gc_eff_tier_no} 档，"
                            f"CrossEx 最大允许杠杆 {gc_eff_lev}x < 卡面 {card_leverage}x"
                        ),
                        action_hint=f"请下调卡片杠杆至 <= {gc_eff_lev}x 或缩小仓位上限",
                    )
                )

        # 第二层：Gate CrossEx 实盘只读账户实际杠杆 + 保证金模式校验
        if inputs.is_gc:
            acct_lev = inputs.gc_account_leverage
            if acct_lev is not None and gc_tier1_lev is not None and acct_lev > gc_tier1_lev:
                target_lev = gc_eff_lev or gc_tier1_lev
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_ACCOUNT_LEVERAGE_EXCEEDS_CAP",
                        severity="blocked",
                        layer="L2_CROSSEX_LIVE",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿账户杠杆 {acct_lev}x 超 CrossEx 上限 {gc_tier1_lev}x",
                        detail=(
                            f"实盘账户 {inputs.gc_symbol} 当前杠杆 {acct_lev}x（来源 {inputs.gc_account_leverage_source}）"
                            f"高于平台首档上限 {gc_tier1_lev}x，开单将直接报 TRADE_LEVERAGE_MARGIN_OPEN_ERROR"
                        ),
                        action_hint=f"请到 Gate CrossEx 将 {inputs.gc_symbol} 杠杆重设为 <= {target_lev}x 后点「立即复检」",
                    )
                )
            elif acct_lev is not None and gc_eff_lev is not None and acct_lev > gc_eff_lev:
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_ACCOUNT_LEVERAGE_EXCEEDS_CAP",
                        severity="blocked",
                        layer="L2_CROSSEX_LIVE",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿账户杠杆 {acct_lev}x 超第 {gc_eff_tier_no} 档上限 {gc_eff_lev}x",
                        detail=(
                            f"实盘账户 {inputs.gc_symbol} 当前杠杆 {acct_lev}x 高于目标名义额 "
                            f"{(target_notional or 0.0):.0f} U 对应档位上限 {gc_eff_lev}x"
                        ),
                        action_hint=f"请到 Gate CrossEx 将 {inputs.gc_symbol} 杠杆重设为 <= {gc_eff_lev}x 或缩小仓位上限",
                    )
                )
            elif (
                acct_lev is not None
                and card_leverage is not None
                and acct_lev > card_leverage
                and not inputs.shared_multi_lev_symbol
            ):
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_ACCOUNT_LEVERAGE_HIGHER_THAN_CARD",
                        severity="warning",
                        layer="L2_CROSSEX_LIVE",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿账户实际杠杆({acct_lev}x)高于卡面({card_leverage}x)",
                        detail=(
                            f"实盘账户 {inputs.gc_symbol} 当前杠杆 {acct_lev}x 高于卡面 {card_leverage}x，"
                            "若平台下调上限易触发拒单且真实风险高于卡面预期"
                        ),
                        action_hint=f"建议在 Gate CrossEx 同步将 {inputs.gc_symbol} 杠杆设为 {card_leverage}x",
                    )
                )
            elif (
                acct_lev is None
                and gc_eff_lev is not None
                and gc_eff_lev <= GC_EXTREME_CAP_UNVERIFIED_MAX_LEV
                and layer2_state != "ok"
            ):
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_LEVERAGE_CAP_EXTREME_UNVERIFIED",
                        severity="warning",
                        layer="L1_CROSSEX",
                        scope="open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿 CrossEx 压杠至 {gc_eff_lev}x(未核实账户杠杆)",
                        detail=(
                            f"{inputs.gc_symbol} 平台最大杠杆仅 {gc_eff_lev}x 且第二层只读体检未就绪({layer2_state})，"
                            "若账户残留旧高杠杆下单将直接被拒"
                        ),
                        action_hint="请人工核对 Gate CrossEx 实际杠杆，或配置只读 Key 启用自动核验",
                    )
                )

            if (
                inputs.gc_margin_mode == "ISOLATED"
                and (crossex_account_mode is None or crossex_account_mode.upper() == "CROSS_EXCHANGE")
            ):
                issues.append(
                    WebAstroCardGateIssue(
                        code="GC_MARGIN_MODE_ISOLATED",
                        severity="warning",
                        layer="L2_CROSSEX_LIVE",
                        scope="holding" if is_holding else "open",
                        leg=leg_tag,
                        title=f"{leg_tag}腿 CrossEx 处于逐仓模式(ISOLATED)",
                        detail=f"实盘合约 {inputs.gc_symbol} 当前保证金模式为 ISOLATED，无法共享跨所全仓保证金",
                        action_hint="请核实是否需切回 CROSS 全仓模式，并检查逐仓强平风险",
                    )
                )

    return WebAstroCardLegGate(
        leg=leg_tag,
        exchange=inputs.leg.exchange,
        route_exchange=inputs.route_exchange,
        market_type=inputs.leg.market_type.value,
        raw_symbol=inputs.raw_symbol,
        is_gc=inputs.is_gc,
        open_side=inputs.open_side,
        open_state=open_state,
        open_reason_code=open_v.reason_code if open_v is not None else "",
        open_title=open_v.title if open_v is not None else "",
        open_headroom_pct=round(open_v.headroom_pct, 2) if (open_v is not None and open_v.headroom_pct is not None) else None,
        open_limit_price=open_v.limit_price if open_v is not None else None,
        close_side=inputs.close_side,
        close_state=close_state,
        close_reason_code=close_v.reason_code if close_v is not None else "",
        close_headroom_pct=round(close_v.headroom_pct, 2) if (close_v is not None and close_v.headroom_pct is not None) else None,
        close_limit_price=close_v.limit_price if close_v is not None else None,
        oi_ratio_pct=round(open_v.oi_ratio_pct, 1) if (open_v is not None and open_v.oi_ratio_pct is not None) else None,
        native_max_leverage=inputs.native_max_leverage,
        gc_lookup_status=inputs.gc_lookup_status,
        gc_symbol=inputs.gc_symbol,
        gc_state=gc_state,
        gc_support_cross=gc_support_cross,
        gc_delist_time_ms=gc_delist_ms,
        gc_default_leverage=gc_default_lev,
        gc_tier1_leverage_max=gc_tier1_lev,
        gc_effective_tier=gc_eff_tier_no,
        gc_effective_leverage_max=gc_eff_lev,
        gc_effective_mmr_pct=gc_eff_mmr_pct,
        gc_max_risk_limit_usdt=gc_max_risk_usdt,
        gc_target_notional_usdt=round(target_notional, 2) if target_notional is not None else None,
        gc_account_leverage=inputs.gc_account_leverage,
        gc_account_leverage_source=inputs.gc_account_leverage_source,
        gc_margin_mode=inputs.gc_margin_mode,
        gc_position_qty=round(inputs.gc_position_qty, 6) if inputs.gc_position_qty is not None else None,
        gc_position_notional_usdt=round(inputs.gc_position_notional_usdt, 2) if inputs.gc_position_notional_usdt is not None else None,
        gc_position_liq_price=inputs.gc_position_liq_price,
        issues=issues,
    )


def _assemble_card_open_gate(
    leg_a: WebAstroCardLegGate | None,
    leg_b: WebAstroCardLegGate | None,
    *,
    wants_auto_open: bool,
    checked_at: datetime,
) -> WebAstroCardOpenGate:
    issues: list[WebAstroCardGateIssue] = []
    if leg_a is not None:
        issues.extend(leg_a.issues)
    if leg_b is not None:
        issues.extend(leg_b.issues)
    # 严重度优先排序（blocked 在前）
    issues.sort(key=lambda item: (0 if item.severity == "blocked" else 1, item.leg, item.code))

    open_blocked = any(i.severity == "blocked" and i.scope == "open" for i in issues)
    close_blocked = any(i.severity == "blocked" and i.scope == "close" for i in issues)
    if any(i.severity == "blocked" for i in issues):
        overall: GateSeverity = "blocked"
    elif any(i.severity == "warning" for i in issues):
        overall = "warning"
    elif leg_a is None and leg_b is None:
        overall = "unknown"
    else:
        overall = "ok"

    summary = issues[0].title if issues else "双腿门禁与杠杆正常"
    if len(issues) > 1:
        summary = f"{issues[0].title} 等 {len(issues)} 项"
    action_hint = issues[0].action_hint if issues else ""
    return WebAstroCardOpenGate(
        overall_state=overall,
        open_blocked=open_blocked,
        close_blocked=close_blocked,
        wants_auto_open=wants_auto_open,
        summary=summary,
        action_hint=action_hint,
        checked_at=checked_at,
        leg_a=leg_a,
        leg_b=leg_b,
        issues=issues,
    )


def _evaluate_account_issues(account: WebAstroCrossExAccountHealth | None) -> list[WebAstroCardGateIssue]:
    if account is None:
        return []
    issues: list[WebAstroCardGateIssue] = []
    if account.account_mode and account.account_mode.upper() != "CROSS_EXCHANGE":
        issues.append(
            WebAstroCardGateIssue(
                code="GC_ACCOUNT_MODE_MISMATCH",
                severity="warning",
                layer="L2_CROSSEX_LIVE",
                scope="account",
                leg="ACCOUNT",
                title=f"CrossEx 账户模式异常({account.account_mode})",
                detail=f"实盘账户当前 account_mode={account.account_mode}（预期 CROSS_EXCHANGE）",
                action_hint="请核实 Gate CrossEx 账户模式配置",
            )
        )
    if (
        account.maintenance_margin_usdt is not None
        and account.maintenance_margin_usdt > 0.0
        and account.maintenance_margin_rate is not None
    ):
        mmr = account.maintenance_margin_rate
        if mmr <= ACCOUNT_MMR_CRITICAL:
            issues.append(
                WebAstroCardGateIssue(
                    code="GC_ACCOUNT_MMR_CRITICAL",
                    severity="blocked",
                    layer="L2_CROSSEX_LIVE",
                    scope="account",
                    leg="ACCOUNT",
                    title=f"CrossEx 账户维持保证金率危急({mmr:.2f})",
                    detail=(
                        f"实盘账户保证金余额 {account.margin_balance_usdt or 0.0:.2f} U / "
                        f"维持保证金 {account.maintenance_margin_usdt:.2f} U = {mmr:.2f}（<= {ACCOUNT_MMR_CRITICAL:.2f}），逼近强平线"
                    ),
                    action_hint="请立即补充 CrossEx 保证金或主动减仓降风险",
                )
            )
        elif mmr <= ACCOUNT_MMR_WARN:
            issues.append(
                WebAstroCardGateIssue(
                    code="GC_ACCOUNT_MMR_LOW",
                    severity="warning",
                    layer="L2_CROSSEX_LIVE",
                    scope="account",
                    leg="ACCOUNT",
                    title=f"CrossEx 账户维持保证金率偏低({mmr:.2f})",
                    detail=(
                        f"实盘账户保证金余额 {account.margin_balance_usdt or 0.0:.2f} U / "
                        f"维持保证金 {account.maintenance_margin_usdt:.2f} U = {mmr:.2f}（<= {ACCOUNT_MMR_WARN:.2f}）"
                    ),
                    action_hint="建议控制新开仓位或补充保证金安全垫",
                )
            )
    return issues


def format_card_gate_alert_message(
    *,
    name: str,
    pair_type: str,
    buy_ex: str,
    sell_ex: str,
    card_state: str,
    card_leverage: int | None,
    issues: list[WebAstroCardGateIssue],
    event_kind: Literal["alert", "startup_p0", "downgraded", "recovered"],
) -> str:
    """严格遵循 taoli1_bridge.py 前 5 行卡片契约（中文全角冒号、零 URL/敏感键名、<=1800 字）。"""
    state_zh = _CARD_STATE_ZH.get(card_state, card_state)
    lev_txt = f"卡面 {card_leverage}x" if card_leverage is not None else "卡面 --"
    if event_kind == "recovered":
        title = f"【卡片门禁恢复】{name} ({buy_ex} / {sell_ex})"
        level_zh = "已恢复正常"
    elif event_kind == "downgraded":
        title = f"【门禁解除·保留预警】{name} ({buy_ex} / {sell_ex})"
        level_zh = "P0 已解除（保留预警）"
    elif event_kind == "startup_p0":
        title = f"【现存阻断】{name} ({buy_ex} / {sell_ex}) 开平仓门禁异常"
        level_zh = "P0 阻断（启动巡检）"
    else:
        has_p0 = any(i.severity == "blocked" for i in issues)
        prefix = "【卡片门禁阻断】" if has_p0 else "【卡片门禁预警】"
        title = f"{prefix}{name} ({buy_ex} / {sell_ex})"
        level_zh = "P0 阻断" if has_p0 else "P1 预警"

    lines = [
        title[:160],
        f"卡片：{name} ({pair_type})",
        f"路由：{buy_ex} -> {sell_ex}",
        f"状态：{state_zh}（{lev_txt}）",
        f"级别：{level_zh}",
        "",
    ]
    if event_kind == "recovered":
        lines.append("此前触发的开平仓门禁与 CrossEx 杠杆异常已全部恢复正常。")
    else:
        for idx, item in enumerate(issues[:6], start=1):
            sev_badge = "P0" if item.severity == "blocked" else "P1"
            lines.append(f"{idx}. [{sev_badge}] {item.title}")
            lines.append(f"   详情：{item.detail}")
        hints = list(dict.fromkeys(i.action_hint for i in issues if i.action_hint))
        if hints:
            lines.append("")
            lines.append(f"行动指引：{'；'.join(hints[:3])}")
    return "\n".join(lines)[:1800]


def format_account_gate_alert_message(
    *,
    account: WebAstroCrossExAccountHealth | None,
    account_label: str,
    issues: list[WebAstroCardGateIssue],
    recovered: bool,
) -> str:
    """Gate CrossEx 实盘账户级异常/恢复卡片（前 5 行契约）。"""
    label_txt = account_label or "Gate CrossEx"
    mmr_txt = (
        f"{account.maintenance_margin_rate:.2f}"
        if (account is not None and account.maintenance_margin_rate is not None)
        else "--"
    )
    bal_txt = (
        f"{account.margin_balance_usdt:.2f} U"
        if (account is not None and account.margin_balance_usdt is not None)
        else "--"
    )
    if recovered:
        title = f"【CrossEx 账户恢复】{label_txt} 保证金与模式恢复正常"
        level_zh = "已恢复正常"
    else:
        has_p0 = any(i.severity == "blocked" for i in issues)
        title = f"{'【CrossEx 账户危急】' if has_p0 else '【CrossEx 账户预警】'}{label_txt}"
        level_zh = "P0 危急" if has_p0 else "P1 预警"
    lines = [
        title[:160],
        f"账户：{label_txt}",
        f"余额：{bal_txt}",
        f"维持率：{mmr_txt}",
        f"级别：{level_zh}",
        "",
    ]
    if recovered:
        lines.append("Gate CrossEx 实盘账户保证金安全度与模式已恢复至正常区间。")
    else:
        for idx, item in enumerate(issues[:4], start=1):
            lines.append(f"{idx}. {item.title}")
            lines.append(f"   详情：{item.detail}")
        hints = list(dict.fromkeys(i.action_hint for i in issues if i.action_hint))
        if hints:
            lines.append("")
            lines.append(f"行动指引：{'；'.join(hints[:2])}")
    return "\n".join(lines)[:1800]


def infer_leg_quote_ccy(
    exchange: str | None,
    raw_symbol: str | None = None,
    *,
    original_quote_currency: str | None = None,
    fallback: str = "USDT",
) -> str:
    """按交易所与原始合约名推断腿真实结算币种（消除同所 UTA USDT<->USDC 误判）。"""
    orig = (original_quote_currency or "").strip().upper()
    if orig in {"USDT", "USDC", "USD"}:
        return orig
    ex = (exchange or "").strip().lower().removeprefix("gc-")
    if ex in {"hyperliquid", "hl", "lighter", "rh-lighter"}:
        return "USDC"
    raw = (raw_symbol or "").strip().upper()
    if raw.endswith("USDC") or raw.endswith("PERP"):
        return "USDC"
    return fallback


class AstroCardGateMonitor:
    """已建 Astro 卡片自动门禁与 Gate CrossEx 实盘只读体检巡检器。"""

    def __init__(
        self,
        app_state: Any,
        *,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.state = app_state
        self._explicit_settings = settings
        self._clock = clock
        self._wall_clock = wall_clock or (lambda: datetime.now(UTC))
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(3.5, connect=2.0, read=3.0, write=2.0, pool=2.0),
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            http2=False,
            trust_env=True,
        )
        self._owns_client = client is None

        # 6 个有界 OrderedDict 直接挂在 self 上，与 cache_census.py:SERVICE_PATHS 100% 精确对齐
        self._card_snapshots: OrderedDict[str, _CardGateCacheEntry] = OrderedDict()
        self._issue_states: OrderedDict[tuple[str, str, str], _IssueTrackState] = OrderedDict()
        self._gc_symbol_cache: OrderedDict[str, _SymbolCacheEntry] = OrderedDict()
        self._gc_risk_limit_cache: OrderedDict[str, _RiskLimitCacheEntry] = OrderedDict()
        self._gc_live_cache: OrderedDict[str, _LiveCacheEntry] = OrderedDict()
        self._auth_backoff_until: OrderedDict[str, float] = OrderedDict()

        self._started_at_mono: float = self._clock()
        self._last_checked_at: datetime | None = None
        self._last_manual_refresh_mono: float = -1e9
        self._refresh_lock = asyncio.Lock()
        self._wakeup_event = asyncio.Event()
        self._monitor_status = WebAstroGateMonitorStatus(
            enabled=self._settings().astro_card_gate_monitor_enabled,
            poll_seconds=self._settings().astro_card_gate_poll_seconds,
        )

    def _settings(self) -> Settings:
        if self._explicit_settings is not None:
            return self._explicit_settings
        return getattr(self.state, "settings", None) or Settings()

    def notify_wakeup(self) -> None:
        self._wakeup_event.set()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def get_monitor_status(self) -> WebAstroGateMonitorStatus:
        return self._monitor_status.model_copy(deep=True)

    def get_cached_delist_time_ms(
        self,
        exchange: str,
        market_type: MarketType | str,
        raw_symbol: str | None = None,
        *,
        symbol: str | None = None,
        original_quote_currency: str | None = None,
        dex: str | None = None,
        max_age_seconds: float = 3600.0,
    ) -> tuple[int | None, str | None]:
        """O(1) 纯内存只读读取已缓存 Gate CrossEx 合约规则中的 delist_time_ms（零网络 IO，带单调时钟超龄淘汰防复牌误杀）。"""
        status, candidates, expected_hl_dex = _resolve_crossex_symbol_candidates_from_parts(
            exchange=exchange,
            market_type=market_type,
            raw_symbol=raw_symbol,
            symbol=symbol,
            original_quote_currency=original_quote_currency,
            dex=dex,
        )
        if status != "ok" or not candidates:
            return None, None
        now_m = self._clock()
        for cand in candidates:
            entry = self._gc_symbol_cache.get(cand)
            if entry is None:
                continue
            if max_age_seconds > 0.0 and (now_m - entry.fetched_mono) > max_age_seconds:
                continue
            matched = entry.match_rule(expected_hl_dex)
            if matched is not None and matched.delist_time_ms is not None and matched.delist_time_ms > 0:
                return matched.delist_time_ms, matched.symbol or cand
        return None, None

    def get_projected_open_gate(
        self,
        pair: dict[str, Any],
        card: WebAstroCard,
    ) -> WebAstroCardOpenGate | None:
        """热路径 O(1) 读取卡片门禁快照；若卡片刚被修改，基于缓存规则即时重算消滞（P1-2）。"""
        key = snapshot_key_for_pair(pair)
        entry = self._card_snapshots.get(key)
        if entry is None:
            return None

        wants_open = bool(card.status and (not card.disable_open) and card.open_auto)
        same_cfg = (
            entry.card_leverage == card.leverage
            and entry.max_trade_usdt == card.max_trade_usdt
            and entry.max_notional == card.max_notional
            and entry.holding == card.holding
            and entry.wants_auto_open == wants_open
            and entry.state == card.state
        )
        if same_cfg:
            return entry.open_gate

        # 配置已变更：零 HTTP 纯内存 O(1) 重算并异步唤醒下一拍
        now = self._wall_clock()
        now_ms = int(now.timestamp() * 1000)
        leg_a = (
            _evaluate_leg_from_inputs(
                entry.leg_a_inputs,
                card_leverage=card.leverage,
                max_trade_usdt=card.max_trade_usdt,
                max_notional=card.max_notional,
                is_holding=card.holding,
                layer2_state=entry.layer2_state,
                crossex_account_mode=entry.crossex_account_mode,
                now_ms=now_ms,
            )
            if entry.leg_a_inputs is not None
            else None
        )
        leg_b = (
            _evaluate_leg_from_inputs(
                entry.leg_b_inputs,
                card_leverage=card.leverage,
                max_trade_usdt=card.max_trade_usdt,
                max_notional=card.max_notional,
                is_holding=card.holding,
                layer2_state=entry.layer2_state,
                crossex_account_mode=entry.crossex_account_mode,
                now_ms=now_ms,
            )
            if entry.leg_b_inputs is not None
            else None
        )
        recomputed = _assemble_card_open_gate(
            leg_a,
            leg_b,
            wants_auto_open=wants_open,
            checked_at=entry.checked_at or now,
        )
        self.notify_wakeup()
        return recomputed

    def build_health_response(self, *, refreshed: bool = False) -> WebAstroGateHealthResponse:
        """构建当前纯内存实盘只读体检汇总响应。"""
        now_ms = int(self._wall_clock().timestamp() * 1000)
        cards = [
            WebAstroGateHealthCardItem(
                card_id=entry.card_id,
                snapshot_key=entry.snapshot_key,
                name=entry.name,
                type=entry.pair_type,
                buy_ex=entry.buy_ex,
                sell_ex=entry.sell_ex,
                state=entry.state,
                holding=entry.holding,
                wants_auto_open=entry.wants_auto_open,
                leverage=entry.card_leverage,
                max_trade_usdt=entry.max_trade_usdt,
                open_gate=entry.open_gate,
            )
            for entry in self._card_snapshots.values()
        ]
        return WebAstroGateHealthResponse(
            fetched_at_ms=now_ms,
            refreshed=refreshed,
            monitor_status=self.get_monitor_status(),
            cards=cards,
        )

    async def refresh_now(self, *, enforce_min_interval: bool = True) -> tuple[WebAstroGateHealthResponse, bool]:
        """单飞手动实盘只读复检：穿透 L1 CrossEx / L2 缓存，5s 全局最小间隔保护。

        返回 `(response, rate_limited)`。
        """
        async with self._refresh_lock:
            settings = self._settings()
            if not settings.astro_card_gate_monitor_enabled:
                self._card_snapshots.clear()
                self._monitor_status = WebAstroGateMonitorStatus(
                    enabled=False,
                    poll_seconds=settings.astro_card_gate_poll_seconds,
                    layer2_state="unconfigured",
                    layer2_message="卡片门禁巡检已关闭",
                )
                return self.build_health_response(refreshed=False), False
            now_m = self._clock()
            if enforce_min_interval and (now_m - self._last_manual_refresh_mono) < MANUAL_REFRESH_MIN_INTERVAL_SECONDS:
                return self.build_health_response(refreshed=False), True
            self._last_manual_refresh_mono = now_m
            await self.run_once(force_refresh=True, send_alerts=True)
            return self.build_health_response(refreshed=True), False

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        supervisor = getattr(self.state, "task_supervisor", None)
        while not stop_event.is_set():
            settings = self._settings()
            tick_ok = True
            if settings.astro_card_gate_monitor_enabled:
                try:
                    async with self._refresh_lock:
                        await self.run_once(force_refresh=False, send_alerts=True)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    tick_ok = False
                    logger.warning("AstroCardGateMonitor tick failed", exc_info=True)
            else:
                self._monitor_status = WebAstroGateMonitorStatus(
                    enabled=False,
                    poll_seconds=settings.astro_card_gate_poll_seconds,
                    layer2_state="unconfigured",
                    layer2_message="卡片门禁巡检已关闭",
                )
            if supervisor is not None:
                supervisor.beat(ASTRO_CARD_GATE_TASK_NAME, tick_ok)

            self._wakeup_event.clear()
            timeout = max(10.0, float(settings.astro_card_gate_poll_seconds))
            stop_task = asyncio.create_task(stop_event.wait())
            wake_task = asyncio.create_task(self._wakeup_event.wait())
            try:
                await asyncio.wait({stop_task, wake_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (stop_task, wake_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(stop_task, wake_task, return_exceptions=True)

    async def _resolve_layer2_credentials(self) -> _ResolvedLayer2Creds:
        """严格按防串号优先级解析 Gate CrossEx 只读凭据（P0-6）。"""
        settings = self._settings()
        env_key = (settings.gate_crossex_readonly_api_key or "").strip()
        env_secret = (settings.gate_crossex_readonly_api_secret or "").strip()
        if env_key and env_secret:
            return _ResolvedLayer2Creds(
                source="env",
                state="ok",
                message="使用环境变量专属 CrossEx 只读 Key",
                account_label="环境变量专属 Key",
                credential_hint=mask_credential_key(env_key),
                backoff_key=f"env:{hashlib.sha256(env_key.encode('utf-8')).hexdigest()[:12]}",
                api_key=env_key,
                api_secret=env_secret,
            )
        if env_key or env_secret:
            return _ResolvedLayer2Creds(
                source="env",
                state="misconfigured",
                message="环境变量 GATE_CROSSEX_READONLY_API_KEY / SECRET 仅配置了一半",
                account_label="环境变量",
                credential_hint=mask_credential_key(env_key),
                backoff_key="env:incomplete",
            )

        acct_svc = getattr(self.state, "account_connection_service", None)
        target_conn_id = (settings.gate_crossex_account_connection_id or "").strip()
        if acct_svc is None or not getattr(acct_svc, "storage_ready", False):
            if target_conn_id:
                return _ResolvedLayer2Creds(
                    source="account_connection",
                    state="misconfigured",
                    message="已指定 GATE_CROSSEX_ACCOUNT_CONNECTION_ID，但账户连接存储未就绪",
                    account_label="",
                    credential_hint="",
                    backoff_key=f"conn:{target_conn_id}",
                )
            return _ResolvedLayer2Creds(
                source="none",
                state="unconfigured",
                message="未配置 Gate CrossEx 只读 Key（可在 .env 配专属 Key 或在账户连接添加唯一 Gate 只读连接）",
                account_label="",
                credential_hint="",
                backoff_key="none",
            )

        try:
            all_conns = await acct_svc.repository.list()
        except Exception:  # noqa: BLE001
            return _ResolvedLayer2Creds(
                source="account_connection",
                state="error",
                message="读取账户连接列表失败",
                account_label="",
                credential_hint="",
                backoff_key="conn:list_err",
            )

        gc_enabled = [
            c
            for c in all_conns
            if c.enabled and c.exchange == AccountConnectionExchange.GATE_CROSSEX
        ]
        gate_enabled = [
            c
            for c in all_conns
            if c.enabled and c.exchange == AccountConnectionExchange.GATE
        ]
        all_gate_enabled = [*gc_enabled, *gate_enabled]

        selected = None
        if target_conn_id:
            selected = next((c for c in all_gate_enabled if c.id == target_conn_id), None)
            if selected is None:
                return _ResolvedLayer2Creds(
                    source="account_connection",
                    state="misconfigured",
                    message=f"指定的 Gate / CrossEx 账户连接({target_conn_id})不存在或未启用，已拒绝回退其他账号",
                    account_label="",
                    credential_hint="",
                    backoff_key=f"conn:{target_conn_id}",
                )
        elif gc_enabled:
            if len(gc_enabled) >= 2:
                return _ResolvedLayer2Creds(
                    source="account_connection",
                    state="ambiguous_account",
                    message=f"检测到 {len(gc_enabled)} 个启用的 Gate CrossEx 账户连接，为防串号已停止自动猜测，请配置 GATE_CROSSEX_READONLY_API_KEY 或 GATE_CROSSEX_ACCOUNT_CONNECTION_ID",
                    account_label="",
                    credential_hint="",
                    backoff_key="conn:gc_ambiguous",
                )
            selected = gc_enabled[0]
        else:
            if not gate_enabled:
                return _ResolvedLayer2Creds(
                    source="none",
                    state="unconfigured",
                    message="未配置 Gate CrossEx 只读 Key",
                    account_label="",
                    credential_hint="",
                    backoff_key="none",
                )
            if len(gate_enabled) >= 2:
                return _ResolvedLayer2Creds(
                    source="account_connection",
                    state="ambiguous_account",
                    message=f"检测到 {len(gate_enabled)} 个启用的 Gate 账户连接，为防串号已停止自动猜测，请配置 GATE_CROSSEX_READONLY_API_KEY 或 GATE_CROSSEX_ACCOUNT_CONNECTION_ID",
                    account_label="",
                    credential_hint="",
                    backoff_key="conn:ambiguous",
                )
            selected = gate_enabled[0]

        try:
            secret_payload: AccountConnectionSecretPayload = acct_svc.cipher.decrypt(selected.encrypted_credentials)
        except Exception:  # noqa: BLE001
            return _ResolvedLayer2Creds(
                source="account_connection",
                state="misconfigured",
                message=f"解密 Gate 账户连接（{selected.account_label}）凭据失败",
                account_label=selected.account_label,
                credential_hint=selected.credential_hint,
                backoff_key=f"conn:{selected.id}",
            )
        if not secret_payload.api_key or not secret_payload.api_secret:
            return _ResolvedLayer2Creds(
                source="account_connection",
                state="misconfigured",
                message=f"Gate 账户连接（{selected.account_label}）缺少 API Key/Secret",
                account_label=selected.account_label,
                credential_hint=selected.credential_hint,
                backoff_key=f"conn:{selected.id}",
            )
        return _ResolvedLayer2Creds(
            source="account_connection",
            state="ok",
            message=f"已复用唯一 Gate 只读连接（{selected.account_label}）",
            account_label=selected.account_label,
            credential_hint=selected.credential_hint or mask_credential_key(secret_payload.api_key),
            backoff_key=f"conn:{selected.id}:{selected.updated_at.isoformat()}",
            api_key=secret_payload.api_key,
            api_secret=secret_payload.api_secret,
        )

    async def _gate_public_get(self, path: str, params: dict[str, str]) -> Any:
        try:
            resp = await self._client.get(f"{GATE_CROSSEX_BASE_URL}{path}", params=params)
        except Exception as exc:  # noqa: BLE001
            raise GateCrossExClientError(f"network_error:{type(exc).__name__}") from None
        if resp.status_code != 200:
            label = self._extract_gate_error_label(resp)
            raise GateCrossExClientError(
                f"http_{resp.status_code}",
                status_code=resp.status_code,
                label=label,
            ) from None
        try:
            return resp.json()
        except Exception:  # noqa: BLE001
            raise GateCrossExClientError("invalid_json") from None

    async def _gate_private_get(
        self,
        creds: _ResolvedLayer2Creds,
        path: str,
        params: dict[str, str] | None = None,
    ) -> Any:
        query = urlencode(params) if params else ""
        ts = str(int(time.time()))
        sign = gate_v4_sign(creds.api_secret, "GET", path, query, "", ts)
        headers = {
            "KEY": creds.api_key,
            "Timestamp": ts,
            "SIGN": sign,
            "Accept": "application/json",
        }
        url = f"{GATE_CROSSEX_BASE_URL}{path}" + (f"?{query}" if query else "")
        try:
            resp = await self._client.get(url, headers=headers)
        except Exception as exc:  # noqa: BLE001
            raise GateCrossExClientError(f"network_error:{type(exc).__name__}") from None
        if resp.status_code != 200:
            label = self._extract_gate_error_label(resp)
            is_auth = resp.status_code in (401, 403) or label.upper() in AUTH_ERROR_LABELS
            raise GateCrossExClientError(
                f"http_{resp.status_code}",
                status_code=resp.status_code,
                label=label,
                is_auth_error=is_auth,
            ) from None
        try:
            return resp.json()
        except Exception:  # noqa: BLE001
            raise GateCrossExClientError("invalid_json") from None

    @staticmethod
    def _extract_gate_error_label(resp: httpx.Response) -> str:
        try:
            data = resp.json()
            if isinstance(data, dict):
                return str(data.get("label") or data.get("code") or "").strip()
        except Exception:  # noqa: BLE001
            pass
        return ""

    async def _fetch_gc_symbols_batch(
        self,
        candidate_symbols: list[str],
        *,
        force_refresh: bool,
    ) -> None:
        now_m = self._clock()
        due = [
            sym
            for sym in dict.fromkeys(candidate_symbols)
            if force_refresh
            or (sym not in self._gc_symbol_cache)
            or (now_m - self._gc_symbol_cache[sym].fetched_mono >= RULE_CACHE_TTL_SECONDS)
        ]
        if not due:
            return
        sem = asyncio.Semaphore(2)

        async def _run_batch(batch: list[str]) -> None:
            async with sem:
                try:
                    rows = await self._gate_public_get(CROSSEX_SYMBOLS_PATH, {"symbols": ",".join(batch)})
                except GateCrossExClientError:
                    for sym in batch:
                        prev = self._gc_symbol_cache.get(sym)
                        if prev is not None:
                            prev.last_batch_healthy = False
                    return
                if not isinstance(rows, list):
                    return
                by_symbol: dict[str, list[dict[str, Any]]] = {}
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get("symbol"), str):
                        by_symbol.setdefault(row["symbol"].strip(), []).append(row)
                t_now = self._clock()
                for sym in batch:
                    prev = self._gc_symbol_cache.get(sym)
                    raw_rows = by_symbol.get(sym) or []
                    rules_by_tag: dict[str, CrossExSymbolRule] = {}
                    for raw_row in raw_rows:
                        parsed_row = _parse_crossex_symbol_row(raw_row)
                        if parsed_row is not None:
                            norm_tag = parsed_row.tag.strip().lower() or "main"
                            rules_by_tag[norm_tag] = parsed_row
                    if rules_by_tag:
                        entry = _SymbolCacheEntry(
                            fetched_mono=t_now,
                            rules_by_tag=rules_by_tag,
                            ever_matched=True,
                            consecutive_missing=0,
                            last_batch_healthy=True,
                        )
                        _set_bounded(self._gc_symbol_cache, sym, entry, CACHE_MAX_ENTRIES)
                    else:
                        ever = prev.ever_matched if prev is not None else False
                        miss_cnt = (prev.consecutive_missing + 1) if (prev is not None and ever) else 0
                        entry = _SymbolCacheEntry(
                            fetched_mono=t_now,
                            rules_by_tag={},
                            ever_matched=ever,
                            consecutive_missing=miss_cnt,
                            last_batch_healthy=True,
                        )
                        _set_bounded(self._gc_symbol_cache, sym, entry, CACHE_MAX_ENTRIES)

        batches = [due[i : i + CROSSEX_BATCH_SIZE] for i in range(0, len(due), CROSSEX_BATCH_SIZE)]
        await asyncio.gather(*(_run_batch(b) for b in batches))

    def _lookup_matched_gc_symbol(
        self,
        candidates: list[str],
        expected_hl_dex: str | None,
    ) -> tuple[GateLookupStatus, str | None, CrossExSymbolRule | None, _SymbolCacheEntry | None]:
        """按候选顺序查找已匹配的 Gate CrossEx 合约规则（单键多 tag 归一化，杜绝幽灵旧 tag）。"""
        for cand in candidates:
            entry = self._gc_symbol_cache.get(cand)
            if entry is None:
                continue
            matched = entry.match_rule(expected_hl_dex)
            if matched is not None:
                return "matched", cand, matched, entry
        for cand in candidates:
            entry = self._gc_symbol_cache.get(cand)
            if entry is not None and entry.ever_matched:
                return "unmatched", cand, None, entry
        first_cand = candidates[0] if candidates else None
        first_entry = self._gc_symbol_cache.get(first_cand) if first_cand else None
        return "unmatched", first_cand, None, first_entry

    async def _fetch_gc_risk_limits_batch(
        self,
        gc_future_symbols: list[str],
        *,
        force_refresh: bool,
    ) -> None:
        now_m = self._clock()
        due = [
            sym
            for sym in dict.fromkeys(gc_future_symbols)
            if force_refresh
            or (sym not in self._gc_risk_limit_cache)
            or (now_m - self._gc_risk_limit_cache[sym].fetched_mono >= RULE_CACHE_TTL_SECONDS)
        ]
        if not due:
            return
        sem = asyncio.Semaphore(2)

        async def _run_batch(batch: list[str]) -> None:
            async with sem:
                try:
                    rows = await self._gate_public_get(CROSSEX_RISK_LIMITS_PATH, {"symbols": ",".join(batch)})
                except GateCrossExClientError:
                    return
                if not isinstance(rows, list):
                    return
                t_now = self._clock()
                seen: set[str] = set()
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    sym = str(row.get("symbol") or "").strip()
                    if not sym:
                        continue
                    tiers = _parse_crossex_risk_tiers(row.get("tiers"))
                    _set_bounded(
                        self._gc_risk_limit_cache,
                        sym,
                        _RiskLimitCacheEntry(fetched_mono=t_now, tiers=tiers),
                        CACHE_MAX_ENTRIES,
                    )
                    seen.add(sym)
                for sym in batch:
                    if sym not in seen and sym not in self._gc_risk_limit_cache:
                        _set_bounded(
                            self._gc_risk_limit_cache,
                            sym,
                            _RiskLimitCacheEntry(fetched_mono=t_now, tiers=()),
                            CACHE_MAX_ENTRIES,
                        )

        batches = [due[i : i + CROSSEX_BATCH_SIZE] for i in range(0, len(due), CROSSEX_BATCH_SIZE)]
        await asyncio.gather(*(_run_batch(b) for b in batches))

    async def _fetch_layer2_live_checkup(
        self,
        creds: _ResolvedLayer2Creds,
        gc_future_symbols: list[str],
        *,
        force_refresh: bool,
        now: datetime,
    ) -> tuple[
        GateLayer2State,
        str,
        WebAstroCrossExAccountHealth | None,
        dict[str, CrossExPositionSnap],
        dict[str, int],
        dict[str, str],
    ]:
        """第二层：Gate CrossEx 实盘只读体检全集（accounts + positions + leverage + margin_mode）。"""
        if creds.state != "ok":
            return creds.state, creds.message, None, {}, {}, {}

        now_m = self._clock()
        backoff_until = self._auth_backoff_until.get(creds.backoff_key, 0.0)
        # 凭据未变化时严禁穿透未到期的 600s 鉴权退避，防止手动点击反复锤击 401/403（P1-1）
        if now_m < backoff_until:
            remain = int(max(1.0, backoff_until - now_m))
            return (
                "auth_error",
                f"Gate CrossEx 只读 Key 鉴权/权限失败，退避中（余 {remain}s）",
                None,
                {},
                {},
                {},
            )

        acct_cache = self._gc_live_cache.get("__accounts__")
        pos_cache = self._gc_live_cache.get("__positions__")
        need_acct = force_refresh or acct_cache is None or (now_m - acct_cache.fetched_mono >= LIVE_CACHE_TTL_SECONDS)
        need_pos = force_refresh or pos_cache is None or (now_m - pos_cache.fetched_mono >= LIVE_CACHE_TTL_SECONDS)

        account_health: WebAstroCrossExAccountHealth | None = acct_cache.value if (acct_cache is not None and not need_acct) else None
        positions_map: dict[str, CrossExPositionSnap] = dict(pos_cache.value) if (pos_cache is not None and not need_pos) else {}

        try:
            if need_acct:
                raw_acct = await self._gate_private_get(creds, CROSSEX_ACCOUNTS_PATH)
                account_health = _parse_crossex_account(raw_acct, now)
                _set_bounded(
                    self._gc_live_cache,
                    "__accounts__",
                    _LiveCacheEntry(fetched_mono=self._clock(), value=account_health),
                    CACHE_MAX_ENTRIES,
                )
            if need_pos:
                raw_pos = await self._gate_private_get(creds, CROSSEX_POSITIONS_PATH)
                positions_map = _parse_crossex_positions(raw_pos)
                _set_bounded(
                    self._gc_live_cache,
                    "__positions__",
                    _LiveCacheEntry(fetched_mono=self._clock(), value=positions_map),
                    CACHE_MAX_ENTRIES,
                )
            if account_health is not None:
                account_health = account_health.model_copy(update={"active_positions_count": len(positions_map)})

            # 显式批量查 positions/leverage（P0-3：必传 symbols=...，每批 <= 25）
            unique_futs = list(dict.fromkeys(gc_future_symbols))
            due_lev = [
                sym
                for sym in unique_futs
                if force_refresh
                or f"lev:{sym}" not in self._gc_live_cache
                or (now_m - self._gc_live_cache[f"lev:{sym}"].fetched_mono >= LIVE_CACHE_TTL_SECONDS)
            ]
            for i in range(0, len(due_lev), CROSSEX_BATCH_SIZE):
                batch = due_lev[i : i + CROSSEX_BATCH_SIZE]
                raw_lev = await self._gate_private_get(creds, CROSSEX_LEVERAGE_PATH, {"symbols": ",".join(batch)})
                t_now = self._clock()
                lev_dict = raw_lev if isinstance(raw_lev, dict) else {}
                for sym in batch:
                    parsed_lev = _parse_pos_int_leverage(lev_dict.get(sym))
                    _set_bounded(
                        self._gc_live_cache,
                        f"lev:{sym}",
                        _LiveCacheEntry(fetched_mono=t_now, value=parsed_lev),
                        CACHE_MAX_ENTRIES,
                    )

            leverages_map: dict[str, int] = {}
            for sym in unique_futs:
                entry = self._gc_live_cache.get(f"lev:{sym}")
                if entry is not None and isinstance(entry.value, int):
                    leverages_map[sym] = entry.value

            # 实盘保证金模式体检：优先零请求复用实盘持仓里的 margin_mode，其余按需查 /positions/margin_mode
            margin_modes: dict[str, str] = {}
            for sym, pos in positions_map.items():
                if pos.margin_mode in ("CROSS", "ISOLATED"):
                    margin_modes[sym] = pos.margin_mode

            need_mm_syms = [
                sym
                for sym in unique_futs
                if sym not in margin_modes
                and (
                    force_refresh
                    or f"mm:{sym}" not in self._gc_live_cache
                    or (now_m - self._gc_live_cache[f"mm:{sym}"].fetched_mono >= LIVE_CACHE_TTL_SECONDS)
                )
            ]
            if need_mm_syms:
                # 先尝试批量 ?symbols=...，若上游仅接受单 symbol 返回非鉴权 400 则自动降级逐个探测（上限 12 个）
                for i in range(0, len(need_mm_syms), CROSSEX_BATCH_SIZE):
                    batch = need_mm_syms[i : i + CROSSEX_BATCH_SIZE]
                    try:
                        raw_mm = await self._gate_private_get(
                            creds, CROSSEX_MARGIN_MODE_PATH, {"symbols": ",".join(batch)}
                        )
                        parsed_mm = _parse_margin_mode_payload(raw_mm)
                        t_now = self._clock()
                        for sym in batch:
                            _set_bounded(
                                self._gc_live_cache,
                                f"mm:{sym}",
                                _LiveCacheEntry(fetched_mono=t_now, value=parsed_mm.get(sym)),
                                CACHE_MAX_ENTRIES,
                            )
                    except GateCrossExClientError as exc:
                        if exc.is_auth_error:
                            raise
                        if exc.status_code == 400:
                            for sym in batch[:12]:
                                try:
                                    raw_one = await self._gate_private_get(
                                        creds, CROSSEX_MARGIN_MODE_PATH, {"symbol": sym}
                                    )
                                    parsed_one = _parse_margin_mode_payload(raw_one, requested_symbol=sym)
                                    _set_bounded(
                                        self._gc_live_cache,
                                        f"mm:{sym}",
                                        _LiveCacheEntry(fetched_mono=self._clock(), value=parsed_one.get(sym)),
                                        CACHE_MAX_ENTRIES,
                                    )
                                except GateCrossExClientError as inner_exc:
                                    if inner_exc.is_auth_error:
                                        raise
                                    _set_bounded(
                                        self._gc_live_cache,
                                        f"mm:{sym}",
                                        _LiveCacheEntry(fetched_mono=self._clock(), value=None),
                                        CACHE_MAX_ENTRIES,
                                    )
                        # 非鉴权网络/404 静默降级，不打断其它体检项

            for sym in unique_futs:
                if sym not in margin_modes:
                    entry = self._gc_live_cache.get(f"mm:{sym}")
                    if entry is not None and isinstance(entry.value, str):
                        margin_modes[sym] = entry.value

            # 本次成功，清零退避
            self._auth_backoff_until.pop(creds.backoff_key, None)
            return "ok", creds.message, account_health, positions_map, leverages_map, margin_modes
        except GateCrossExClientError as exc:
            if exc.is_auth_error:
                _set_bounded(
                    self._auth_backoff_until,
                    creds.backoff_key,
                    self._clock() + AUTH_BACKOFF_SECONDS,
                    CACHE_MAX_ENTRIES,
                )
                label_hint = f"({exc.label})" if exc.label else f"(HTTP {exc.status_code})"
                return (
                    "auth_error",
                    f"Gate CrossEx 只读 Key 鉴权或 CrossEx 读权限不足{label_hint}，已退避 10 分钟",
                    None,
                    {},
                    {},
                    {},
                )
            return (
                "error",
                f"Gate CrossEx 实盘只读体检请求失败({exc.kind})",
                account_health,
                positions_map,
                {},
                {},
            )

    async def run_once(self, *, force_refresh: bool = False, send_alerts: bool = True) -> WebAstroGateMonitorStatus:
        """执行一拍完整 L1 + L2 实盘只读巡检，更新内存快照并按状态机推送 PingDeck。"""
        now = self._wall_clock()
        now_ms = int(now.timestamp() * 1000)
        settings = self._settings()
        if not settings.astro_card_gate_monitor_enabled:
            self._card_snapshots.clear()
            self._last_checked_at = now
            self._monitor_status = WebAstroGateMonitorStatus(
                enabled=False,
                last_checked_at=now,
                poll_seconds=settings.astro_card_gate_poll_seconds,
                layer2_state="unconfigured",
                layer2_message="卡片门禁巡检已关闭",
            )
            return self._monitor_status
        astro_client = getattr(self.state, "astro_client", None)
        open_gate: ExchangeOpenGateIndex | None = getattr(self.state, "exchange_open_gate", None)

        astro_configured = bool(
            astro_client is not None
            and (
                getattr(astro_client, "configured", False)
                or getattr(getattr(astro_client, "config", None), "configured", False)
            )
        )
        if not astro_configured:
            self._card_snapshots.clear()
            self._last_checked_at = now
            self._monitor_status = WebAstroGateMonitorStatus(
                enabled=settings.astro_card_gate_monitor_enabled,
                last_checked_at=now,
                poll_seconds=settings.astro_card_gate_poll_seconds,
                layer2_state="unconfigured",
                layer2_message="未配置 Astro SDK，等待卡片源就绪",
            )
            return self._monitor_status

        max_age = 5.0 if force_refresh else max(15.0, float(settings.astro_card_gate_poll_seconds))
        try:
            pairs = await astro_client.list_pairs_cached(max_age_seconds=max_age)
        except AstroClientError:
            logger.warning("AstroCardGateMonitor failed to read Astro pairs")
            return self._monitor_status

        if not isinstance(pairs, list):
            pairs = []

        # 局部行情查找表：本拍用完立即释放引用，绝不挂在 self 上钉死 12,000 快照（P1-5）
        risk_settings = await load_risk_settings_from_state(self.state)
        stale_after = float(getattr(risk_settings, "stale_after_seconds", 120.0) or 120.0)
        lookup = build_market_lookup_from_state(
            self.state,
            risk_settings,
            now=now,
            stale_after=stale_after,
        )

        # 第一遍：解析每张卡的元数据、匹配快照、准备探针与 CrossEx 候选符号
        parsed_cards: list[dict[str, Any]] = []
        probe_targets: dict[tuple[str, MarketType, str], tuple[str, MarketType, str, str | None]] = {}
        gc_candidate_symbols: list[str] = []

        for pair in pairs:
            if not isinstance(pair, dict):
                continue
            legs = legs_for(pair)
            buy_ex = text_field(pair, "buyEx")
            sell_ex = text_field(pair, "sellEx")
            enabled = bool(pair.get("status"))
            disable_open = bool(pair.get("disableOpen"))
            disable_close = bool(pair.get("disableClose"))
            state: CardState = (
                "paused"
                if not enabled
                else "close_disabled"
                if disable_close
                else "open_disabled"
                if disable_open
                else "running"
            )
            raw_open = pair.get("openPosition")
            open_cond = None if is_infinity_raw(raw_open) else condition(pair, "openPosition")
            open_auto = open_cond is not None and abs(open_cond) < 100
            wants_auto_open = bool(enabled and (not disable_open) and open_auto)

            qty_a = abs(number(pair.get("aExPosition")) or 0.0)
            qty_b = abs(number(pair.get("bExPosition")) or 0.0)
            avg_a = positive(pair.get("avgOpenAExPrice"))
            avg_b = positive(pair.get("avgOpenBExPrice"))
            holding = bool(qty_a or qty_b)
            amounts = card_amounts(pair)
            card_lev = _parse_pos_int_leverage(amounts.get("leverage"))
            max_trade = _parse_pos_float(amounts.get("max_trade_usdt"))
            max_notional = _parse_pos_float(amounts.get("max_notional"))

            leg_records: list[dict[str, Any] | None] = [None, None]
            for idx in range(min(2, len(legs))):
                leg = legs[idx]
                route_ex = buy_ex if idx == 0 else sell_ex
                is_gc = route_ex.strip().lower().startswith("gc-")
                candidates_mk = lookup(leg)
                fresh_market: MarketSnapshot | None = None
                for row in candidates_mk:
                    row_ts = row.timestamp
                    if row_ts.tzinfo is None:
                        row_ts = row_ts.replace(tzinfo=UTC)
                    if (now - row_ts).total_seconds() <= stale_after:
                        fresh_market = row
                        break
                meta_market = fresh_market or (candidates_mk[0] if candidates_mk else None)
                raw_sym = meta_market.raw_symbol if (meta_market is not None and meta_market.raw_symbol) else None
                eff_dex = leg.dex or (meta_market.dex if meta_market is not None else None)
                qty = qty_a if idx == 0 else qty_b
                avg_px = avg_a if idx == 0 else avg_b
                mark_px = (fresh_market.mark_price if fresh_market is not None else None) or avg_px
                leg_notional = (qty * mark_px) if (qty > 0.0 and mark_px is not None and mark_px > 0.0) else None

                # 仅对活跃意图或持仓卡且具备真实交易所 raw_symbol 的 OKX/Bybit 合约刷新实时限价探针（严禁 HL，P0-7 + P1-3）
                if (
                    open_gate is not None
                    and (wants_auto_open or holding)
                    and leg.market_type == MarketType.FUTURE
                    and leg.exchange in LIVE_PROBE_EXCHANGES
                    and raw_sym
                ):
                    pkey = (leg.exchange, leg.market_type, raw_sym.upper())
                    probe_targets[pkey] = (leg.exchange, leg.market_type, raw_sym, eff_dex)

                gc_lookup_mode: Literal["ok", "unsupported_venue", "not_applicable"] = "not_applicable"
                gc_cands: list[str] = []
                expected_hl_dex: str | None = None
                if is_gc:
                    gc_lookup_mode, gc_cands, expected_hl_dex = resolve_crossex_symbol_candidates(leg, meta_market)
                    if gc_lookup_mode == "ok":
                        gc_candidate_symbols.extend(gc_cands)

                leg_records[idx] = {
                    "leg": leg,
                    "route_exchange": route_ex,
                    "is_gc": is_gc,
                    "market": fresh_market,
                    "meta_market": meta_market,
                    "raw_symbol": raw_sym,
                    "effective_dex": eff_dex,
                    "leg_notional": leg_notional,
                    "gc_lookup_mode": gc_lookup_mode,
                    "gc_candidates": gc_cands,
                    "expected_hl_dex": expected_hl_dex,
                }

            parsed_cards.append(
                {
                    "pair": pair,
                    "snapshot_key": snapshot_key_for_pair(pair),
                    "route_k": route_key(pair),
                    "card_id": str(pair.get("id")).strip() if isinstance(pair.get("id"), str) and pair.get("id").strip() else None,
                    "name": text_field(pair, "name"),
                    "pair_type": text_field(pair, "type", "FF").upper(),
                    "buy_ex": buy_ex,
                    "sell_ex": sell_ex,
                    "state": state,
                    "holding": holding,
                    "wants_auto_open": wants_auto_open,
                    "card_lev": card_lev,
                    "max_trade": max_trade,
                    "max_notional": max_notional,
                    "leg_records": leg_records,
                }
            )

        # 用完即释放局部 lookup 闭包（P1-5）
        del lookup

        # 并发执行：OKX/Bybit 实时权威限价探针 + Gate CrossEx 免密 rule/symbols
        live_probes: dict[tuple[str, MarketType, str], LivePriceLimitSnapshot | None] = {}

        async def _run_live_probes() -> None:
            if open_gate is None or not probe_targets:
                return
            sem = asyncio.Semaphore(3)

            async def _one(k: tuple[str, MarketType, str], args: tuple[str, MarketType, str, str | None]) -> None:
                ex, mt, rsym, dex = args
                async with sem:
                    try:
                        snap = await asyncio.wait_for(
                            open_gate.probe_leg_live(
                                ex,
                                mt,
                                rsym,
                                dex=dex,
                                force_refresh=force_refresh,
                                timeout_seconds=2.5,
                                now=now,
                            ),
                            timeout=3.0,
                        )
                        live_probes[k] = snap
                    except (httpx.HTTPError, asyncio.TimeoutError, OSError, ValueError):
                        live_probes[k] = None
                    except Exception:  # noqa: BLE001
                        logger.warning("AstroCardGateMonitor probe_leg_live unexpected error ex=%s sym=%s", ex, rsym, exc_info=True)
                        live_probes[k] = None

            await asyncio.gather(*(_one(k, v) for k, v in probe_targets.items()))

        await asyncio.gather(
            _run_live_probes(),
            self._fetch_gc_symbols_batch(gc_candidate_symbols, force_refresh=force_refresh),
        )

        # 解析所有命中的 gc-* FUTURE 符号 + 统计多活跃卡共享同符号不同杠杆（P2-2）
        gc_future_symbols: list[str] = []
        active_levs_by_gc_symbol: dict[str, set[int]] = {}
        has_any_gc_card = False
        has_active_gc_card = False

        for item in parsed_cards:
            card_has_gc = False
            for rec in item["leg_records"]:
                if rec is None or not rec["is_gc"]:
                    continue
                card_has_gc = True
                if rec["gc_lookup_mode"] == "unsupported_venue":
                    rec["gc_lookup_status"] = "unsupported_venue"
                    rec["gc_symbol"] = None
                    rec["gc_rule"] = None
                    rec["gc_symbol_entry"] = None
                    continue
                status, matched_sym, matched_rule, sym_entry = self._lookup_matched_gc_symbol(
                    rec["gc_candidates"], rec["expected_hl_dex"]
                )
                rec["gc_lookup_status"] = status
                rec["gc_symbol"] = matched_sym
                rec["gc_rule"] = matched_rule
                rec["gc_symbol_entry"] = sym_entry
                if (
                    status == "matched"
                    and matched_sym
                    and rec["leg"].market_type == MarketType.FUTURE
                ):
                    gc_future_symbols.append(matched_sym)
                    if item["wants_auto_open"] and item["card_lev"] is not None:
                        active_levs_by_gc_symbol.setdefault(matched_sym, set()).add(item["card_lev"])
            if card_has_gc:
                has_any_gc_card = True
                if item["wants_auto_open"] or item["holding"]:
                    has_active_gc_card = True

        # 并行拉取：L1 CrossEx risk_limits（免密）+ L2 Gate CrossEx 实盘只读体检全集（只读 Key）
        creds = await self._resolve_layer2_credentials()

        async def _empty_l2() -> tuple[GateLayer2State, str, WebAstroCrossExAccountHealth | None, dict[str, CrossExPositionSnap], dict[str, int], dict[str, str]]:
            return creds.state, creds.message, None, {}, {}, {}

        l2_coro = (
            self._fetch_layer2_live_checkup(creds, gc_future_symbols, force_refresh=force_refresh, now=now)
            if (has_any_gc_card or creds.state == "ok")
            else _empty_l2()
        )
        _, l2_result = await asyncio.gather(
            self._fetch_gc_risk_limits_batch(gc_future_symbols, force_refresh=force_refresh),
            l2_coro,
        )
        layer2_state, layer2_msg, crossex_account, positions_map, leverages_map, margin_modes = l2_result
        crossex_account_mode = crossex_account.account_mode if crossex_account is not None else None

        # 第二遍：逐卡评估 L1 + L2 并更新有界快照字典
        seen_keys: set[str] = set()
        blocked_count = 0
        warning_count = 0
        ok_count = 0
        gc_card_count = 0
        alerts_to_dispatch: list[tuple[str, str, str, str, list[tuple[str, str, str]], dict[str, Any]]] = []

        for item in parsed_cards:
            skey: str = item["snapshot_key"]
            seen_keys.add(skey)
            prev_entry = self._card_snapshots.get(skey)
            leg_gates: list[WebAstroCardLegGate | None] = [None, None]
            leg_inputs_list: list[_LegCachedInputs | None] = [None, None]
            card_has_gc = False
            both_legs_have_market = True

            for idx in range(2):
                rec = item["leg_records"][idx]
                if rec is None:
                    both_legs_have_market = False
                    continue
                leg: Leg = rec["leg"]
                market: MarketSnapshot | None = rec["market"]
                if market is None:
                    both_legs_have_market = False
                if rec["is_gc"]:
                    card_has_gc = True
                open_side: Literal["buy", "sell"] = "buy" if idx == 0 else "sell"
                close_side: Literal["buy", "sell"] = "sell" if idx == 0 else "buy"
                raw_sym = rec["raw_symbol"]

                # 价格空间与 1000x/FX 对齐（P0-4）
                open_ref = executable_price(market, "ask" if open_side == "buy" else "bid") if market is not None else None
                close_ref = executable_price(market, "ask" if close_side == "buy" else "bid") if market is not None else None
                mark_native = _restore_native_quote_price(market.mark_price if market is not None else None, market)
                index_native = _restore_native_quote_price(market.index_price if market is not None else None, market)
                open_ref_native = _restore_native_quote_price(open_ref, market)
                close_ref_native = _restore_native_quote_price(close_ref, market)
                mult = float(getattr(market, "symbol_alias_price_multiplier", 1.0) or 1.0) if market is not None else 1.0

                probe_snap = live_probes.get((leg.exchange, leg.market_type, (raw_sym or "").upper()))
                open_verdict: LegOpenGateVerdict | None = None
                close_verdict: LegOpenGateVerdict | None = None
                native_max_lev: int | None = None
                eff_dex = rec.get("effective_dex")
                if open_gate is not None:
                    rule_obj = open_gate.get_rule(leg.exchange, leg.market_type, raw_sym, dex=eff_dex)
                    if rule_obj is not None:
                        native_max_lev = rule_obj.max_leverage
                    open_verdict = open_gate.evaluate_leg(
                        exchange=leg.exchange,
                        market_type=leg.market_type,
                        raw_symbol=raw_sym,
                        side=open_side,
                        reference_price=open_ref_native,
                        mark_price=mark_native,
                        index_price=index_native,
                        dex=eff_dex,
                        live_probe=probe_snap,
                        price_multiplier=mult,
                        now=now,
                        include_volatile_warning=False,
                    )
                    close_verdict = open_gate.evaluate_close_leg(
                        exchange=leg.exchange,
                        market_type=leg.market_type,
                        raw_symbol=raw_sym,
                        side=close_side,
                        reference_price=close_ref_native,
                        mark_price=mark_native,
                        index_price=index_native,
                        dex=eff_dex,
                        live_probe=probe_snap,
                        price_multiplier=mult,
                        now=now,
                    )

                gc_sym: str | None = rec.get("gc_symbol")
                gc_rule_obj: CrossExSymbolRule | None = rec.get("gc_rule")
                gc_sym_entry: _SymbolCacheEntry | None = rec.get("gc_symbol_entry")
                gc_tiers: tuple[CrossExRiskTier, ...] = ()
                if gc_sym and leg.market_type == MarketType.FUTURE:
                    rl_entry = self._gc_risk_limit_cache.get(gc_sym)
                    if rl_entry is not None:
                        gc_tiers = rl_entry.tiers

                pos_snap = positions_map.get(gc_sym) if (gc_sym and leg.market_type == MarketType.FUTURE) else None
                acct_lev: int | None = None
                acct_lev_src: Literal["explicit", "default", "position", "unknown"] = "unknown"
                if rec["is_gc"] and leg.market_type == MarketType.FUTURE and gc_sym:
                    if gc_sym in leverages_map:
                        acct_lev = leverages_map[gc_sym]
                        acct_lev_src = "explicit"
                    elif pos_snap is not None and pos_snap.leverage is not None:
                        acct_lev = pos_snap.leverage
                        acct_lev_src = "position"
                    elif (
                        layer2_state == "ok"
                        and gc_rule_obj is not None
                        and gc_rule_obj.default_leverage is not None
                    ):
                        acct_lev = gc_rule_obj.default_leverage
                        acct_lev_src = "default"

                mmode = margin_modes.get(gc_sym) if (gc_sym and leg.market_type == MarketType.FUTURE) else None
                # Huice v2.3 m07 P1-7：移除 shared_multi_lev_symbol 静默吞警，多卡共享币种仍须显式告警
                shared_multi = False

                l_inputs = _LegCachedInputs(
                    leg=leg,
                    route_exchange=rec["route_exchange"],
                    is_gc=rec["is_gc"],
                    open_side=open_side,
                    close_side=close_side,
                    raw_symbol=raw_sym,
                    open_verdict=open_verdict,
                    close_verdict=close_verdict,
                    native_max_leverage=native_max_lev,
                    gc_lookup_status=rec.get("gc_lookup_status", "not_applicable"),
                    gc_symbol=gc_sym,
                    gc_rule=gc_rule_obj,
                    gc_symbol_entry=gc_sym_entry,
                    gc_tiers=gc_tiers,
                    gc_account_leverage=acct_lev,
                    gc_account_leverage_source=acct_lev_src,
                    gc_margin_mode=mmode,
                    gc_position_qty=pos_snap.qty if pos_snap is not None else None,
                    gc_position_notional_usdt=pos_snap.notional_usdt if pos_snap is not None else None,
                    gc_position_liq_price=pos_snap.liq_price if pos_snap is not None else None,
                    card_leg_notional_usdt=rec["leg_notional"],
                    shared_multi_lev_symbol=shared_multi,
                )
                leg_inputs_list[idx] = l_inputs
                leg_gates[idx] = _evaluate_leg_from_inputs(
                    l_inputs,
                    card_leverage=item["card_lev"],
                    max_trade_usdt=item["max_trade"],
                    max_notional=item["max_notional"],
                    is_holding=item["holding"],
                    layer2_state=layer2_state,
                    crossex_account_mode=crossex_account_mode,
                    now_ms=now_ms,
                )

            if card_has_gc:
                gc_card_count += 1
            open_gate_model = _assemble_card_open_gate(
                leg_gates[0],
                leg_gates[1],
                wants_auto_open=item["wants_auto_open"],
                checked_at=now,
            )
            if open_gate_model.overall_state == "blocked":
                blocked_count += 1
            elif open_gate_model.overall_state == "warning":
                warning_count += 1
            elif open_gate_model.overall_state == "ok":
                ok_count += 1

            had_full_eval = bool(prev_entry and prev_entry.had_full_eval) or both_legs_have_market
            new_entry = _CardGateCacheEntry(
                snapshot_key=skey,
                route_k=item["route_k"],
                card_id=item["card_id"],
                name=item["name"],
                pair_type=item["pair_type"],
                buy_ex=item["buy_ex"],
                sell_ex=item["sell_ex"],
                state=item["state"],
                holding=item["holding"],
                wants_auto_open=item["wants_auto_open"],
                card_leverage=item["card_lev"],
                max_trade_usdt=item["max_trade"],
                max_notional=item["max_notional"],
                open_gate=open_gate_model,
                leg_a_inputs=leg_inputs_list[0],
                leg_b_inputs=leg_inputs_list[1],
                layer2_state=layer2_state,
                crossex_account_mode=crossex_account_mode,
                had_full_eval=had_full_eval,
                checked_at=now,
            )
            _set_bounded(self._card_snapshots, skey, new_entry, CARD_CACHE_MAX_ENTRIES)

            if send_alerts and both_legs_have_market:
                self._evaluate_card_alert_transitions(
                    new_entry,
                    prev_entry=prev_entry,
                    out_queue=alerts_to_dispatch,
                )

        # 回收已删除卡片快照及对应卡片级告警追踪态（P0-3）
        for stale_key in [k for k in self._card_snapshots if k not in seen_keys]:
            self._card_snapshots.pop(stale_key, None)
        for stale_issue_key in [
            k for k in self._issue_states if k[0] != "account:crossex" and k[0] not in seen_keys
        ]:
            self._issue_states.pop(stale_issue_key, None)

        # 账户级实盘体检告警
        account_issues = _evaluate_account_issues(crossex_account)
        if send_alerts and (has_active_gc_card or (crossex_account is not None and crossex_account.active_positions_count > 0)):
            self._evaluate_account_alert_transitions(
                crossex_account=crossex_account,
                account_label=creds.account_label,
                issues=account_issues,
                out_queue=alerts_to_dispatch,
            )

        # 投递 PingDeck 并按返回确认推进状态机（防丢包）
        if send_alerts and alerts_to_dispatch:
            await self._dispatch_confirmed_alerts(alerts_to_dispatch)

        self._last_checked_at = now
        self._monitor_status = WebAstroGateMonitorStatus(
            enabled=settings.astro_card_gate_monitor_enabled,
            last_checked_at=now,
            poll_seconds=settings.astro_card_gate_poll_seconds,
            layer2_configured=creds.state == "ok",
            layer2_source=creds.source,
            layer2_state=layer2_state,
            layer2_message=layer2_msg,
            layer2_account_label=creds.account_label,
            layer2_credential_hint=creds.credential_hint,
            total_cards=len(parsed_cards),
            blocked_cards=blocked_count,
            warning_cards=warning_count,
            ok_cards=ok_count,
            gc_cards=gc_card_count,
            crossex_account=crossex_account,
            account_issues=account_issues,
        )
        return self._monitor_status

    def _is_issue_in_recovery_hysteresis(
        self,
        issue_code: str,
        leg_gate: WebAstroCardLegGate | None,
        *,
        is_holding: bool,
        max_trade_usdt: float | None,
    ) -> bool:
        """判断此前已触发的子项是否仍处在恢复迟滞带内（未跨过迟滞带时维持 active 防震荡刷屏）。"""
        if leg_gate is None:
            return False
        if issue_code == CODE_PRICE_LIMIT_BLOCKED:
            return leg_gate.open_headroom_pct is not None and leg_gate.open_headroom_pct < OPEN_GATE_MONITOR_RECOVERY_HEADROOM_PCT
        if issue_code == CODE_PRICE_LIMIT_TIGHT:
            return leg_gate.open_headroom_pct is not None and leg_gate.open_headroom_pct < PRICE_LIMIT_TIGHT_RECOVER_HEADROOM_PCT
        if issue_code == "CLOSE_PRICE_LIMIT_BLOCKED":
            return is_holding and leg_gate.close_headroom_pct is not None and leg_gate.close_headroom_pct < OPEN_GATE_MONITOR_RECOVERY_HEADROOM_PCT
        if issue_code == "CLOSE_PRICE_LIMIT_TIGHT":
            return is_holding and leg_gate.close_headroom_pct is not None and leg_gate.close_headroom_pct < PRICE_LIMIT_TIGHT_RECOVER_HEADROOM_PCT
        if issue_code == CODE_OI_CAP_BLOCKED:
            return leg_gate.oi_ratio_pct is not None and leg_gate.oi_ratio_pct > OPEN_GATE_MONITOR_RECOVERY_OI_RATIO_PCT
        if issue_code == CODE_OI_CAP_TIGHT:
            return leg_gate.oi_ratio_pct is not None and leg_gate.oi_ratio_pct > OI_TIGHT_RECOVER_RATIO_PCT
        if issue_code == "GC_MMR_SPIKE":
            return leg_gate.gc_effective_mmr_pct is not None and leg_gate.gc_effective_mmr_pct >= GC_MMR_RECOVER_PCT
        if issue_code == "GC_RISK_LIMIT_BELOW_CARD_CAP":
            cap = leg_gate.gc_max_risk_limit_usdt
            target = leg_gate.gc_target_notional_usdt or max_trade_usdt or 0.0
            return cap is not None and target > 0.0 and cap < target * 1.05
        return False

    def _evaluate_card_alert_transitions(
        self,
        entry: _CardGateCacheEntry,
        *,
        prev_entry: _CardGateCacheEntry | None,
        out_queue: list[tuple[str, str, str, str, list[tuple[str, str, str]], dict[str, Any]]],
    ) -> None:
        """按意图门禁（P0-5）、卡片级独立主键（P0-3）、连续拍数与恢复迟滞清零（P1-2/P1-3）聚合告警。"""
        now_m = self._clock()
        # 冷启动宽限期内统一保护 1 拍与 2 拍存量 P1，避免第 2 拍集体炸群（P1-2）
        in_cold_start = (now_m - self._started_at_mono) <= STARTUP_GRACE_SECONDS
        just_activated_open = bool(
            entry.wants_auto_open and prev_entry is not None and not prev_entry.wants_auto_open
        )

        # 按意图门禁过滤可推送的异常项
        eligible_issues: list[WebAstroCardGateIssue] = []
        for issue in entry.open_gate.issues:
            if issue.scope == "open" and entry.wants_auto_open:
                eligible_issues.append(issue)
            elif issue.scope in ("close", "holding") and entry.holding:
                eligible_issues.append(issue)

        # 严格按单卡 snapshot_key 隔离状态机，杜绝同路由多卡互相清零/轰炸（P0-3）
        card_scope = entry.snapshot_key
        eligible_map: dict[tuple[str, str, str], WebAstroCardGateIssue] = {
            (card_scope, issue.code, issue.leg): issue for issue in eligible_issues
        }

        prefix_keys = [k for k in self._issue_states if k[0] == card_scope]
        had_any_notified_before = any(self._issue_states[k].notified for k in prefix_keys)
        had_p0_notified_before = any(
            self._issue_states[k].notified and self._issue_states[k].last_severity == "blocked"
            for k in prefix_keys
        )

        newly_confirmed_keys: list[tuple[str, str, str]] = []
        upgraded_p0_keys: list[tuple[str, str, str]] = []
        recovered_keys: list[tuple[str, str, str]] = []

        # 处理当前命中的子项
        for key, issue in eligible_map.items():
            st = self._issue_states.get(key)
            if st is None:
                st = _IssueTrackState()
                _set_bounded(self._issue_states, key, st, ISSUE_STATE_MAX_ENTRIES)
            st.consecutive_hits += 1
            st.last_card_id = entry.card_id
            st.last_wants_auto_open = entry.wants_auto_open

            need_hits = 2 if issue.code in _TWO_HIT_CODES else 1
            if issue.code == CODE_PRICE_LIMIT_BLOCKED:
                leg_g = entry.open_gate.leg_a if issue.leg == "A" else entry.open_gate.leg_b
                if leg_g is not None and leg_g.open_headroom_pct is not None and leg_g.open_headroom_pct > 0.0:
                    need_hits = 2
            elif issue.code == "CLOSE_PRICE_LIMIT_BLOCKED":
                leg_g = entry.open_gate.leg_a if issue.leg == "A" else entry.open_gate.leg_b
                if leg_g is not None and leg_g.close_headroom_pct is not None and leg_g.close_headroom_pct > 0.0:
                    need_hits = 2

            if st.consecutive_hits >= need_hits:
                st.active = True
                cooldown_ok = (now_m - st.last_notified_mono) >= ISSUE_COOLDOWN_SECONDS
                if in_cold_start:
                    if issue.severity == "blocked" and not st.notified:
                        newly_confirmed_keys.append(key)
                    elif issue.severity != "blocked" and not st.notified:
                        # 冷启动 P1 静默建基线并置 notified=True，彻底防止第 2 拍或过窗后炸群
                        st.notified = True
                        st.last_severity = issue.severity
                        st.last_notified_mono = now_m
                elif just_activated_open and issue.severity == "blocked":
                    upgraded_p0_keys.append(key)
                elif not st.notified:
                    # 投递未确认成功前绝不因 active=True 阻断下拍重试（P1-2）
                    if issue.severity == "blocked" or cooldown_ok:
                        newly_confirmed_keys.append(key)
                elif issue.severity == "blocked" and st.last_severity != "blocked":
                    # P1 -> P0 穿透冷却立即推送
                    upgraded_p0_keys.append(key)

        # 处理未在当前命中集里的旧子项（校验迟滞带或彻底恢复清零冷却）
        for key in prefix_keys:
            if key in eligible_map:
                continue
            st = self._issue_states[key]
            _, code, leg_tag = key
            leg_g = entry.open_gate.leg_a if leg_tag == "A" else entry.open_gate.leg_b
            # 如果用户主动禁开/暂停了空仓卡，开仓类旧告警直接静默收口不发误导恢复卡
            if not entry.wants_auto_open and code not in ("EXCHANGE_CLOSE_BLOCKED", "CLOSE_PRICE_LIMIT_BLOCKED", "CLOSE_PRICE_LIMIT_TIGHT", "GC_MMR_SPIKE"):
                st.active = False
                st.consecutive_hits = 0
                st.notified = False
                st.last_notified_mono = -1e9
                st.last_severity = None
                continue
            if st.active and self._is_issue_in_recovery_hysteresis(
                code, leg_g, is_holding=entry.holding, max_trade_usdt=entry.max_trade_usdt
            ):
                continue
            st.consecutive_hits = 0
            if st.active or st.notified:
                st.active = False
                if st.notified:
                    recovered_keys.append(key)

        # 决定本卡本拍最终是否推送（单卡聚合为 1 条消息）
        active_now_issues = [
            eligible_map[k]
            for k in eligible_map
            if k in self._issue_states and self._issue_states[k].active
        ]
        trigger_keys = list(dict.fromkeys(newly_confirmed_keys + upgraded_p0_keys))
        trigger_has_p0 = any(
            eligible_map[k].severity == "blocked" for k in trigger_keys if k in eligible_map
        )
        active_has_p0 = any(i.severity == "blocked" for i in active_now_issues)

        if trigger_keys and (not trigger_has_p0) and had_p0_notified_before and active_has_p0:
            # 卡片已处 P0 阻断告警态：伴生 P1 延迟 2 拍确认时静默并入追踪，绝不二次轰炸 urgent；待 P0 解除后自动在降级卡带出
            for k in trigger_keys:
                st = self._issue_states.get(k)
                if st is not None and k in eligible_map:
                    st.notified = True
                    st.last_severity = eligible_map[k].severity
                    st.last_notified_mono = now_m
            if recovered_keys:
                self._clear_issue_states(recovered_keys)
                recovered_keys = []
            trigger_keys = []

        if trigger_keys:
            has_p0 = trigger_has_p0
            ev_kind: Literal["alert", "startup_p0"] = "startup_p0" if in_cold_start else "alert"
            text = format_card_gate_alert_message(
                name=entry.name,
                pair_type=entry.pair_type,
                buy_ex=entry.buy_ex,
                sell_ex=entry.sell_ex,
                card_state=entry.state,
                card_leverage=entry.card_leverage,
                issues=active_now_issues or [eligible_map[k] for k in trigger_keys if k in eligible_map],
                event_kind=ev_kind,
            )
            kind = "astro_card_gate" if has_p0 else "price_watch"
            level = "urgent" if has_p0 else "normal"
            out_queue.append(
                (
                    kind,
                    level,
                    entry.name,
                    text,
                    trigger_keys,
                    {
                        "action": "mark_notified",
                        "severities": {k: eligible_map[k].severity for k in trigger_keys if k in eligible_map},
                        "clear_keys": recovered_keys,
                    },
                )
            )
        elif recovered_keys and had_any_notified_before:
            remaining_active = [
                eligible_map[k]
                for k in eligible_map
                if k in self._issue_states and self._issue_states[k].active
            ]
            remaining_has_p0 = any(i.severity == "blocked" for i in remaining_active)
            if not remaining_active:
                text = format_card_gate_alert_message(
                    name=entry.name,
                    pair_type=entry.pair_type,
                    buy_ex=entry.buy_ex,
                    sell_ex=entry.sell_ex,
                    card_state=entry.state,
                    card_leverage=entry.card_leverage,
                    issues=[],
                    event_kind="recovered",
                )
                out_queue.append(
                    (
                        "price_watch",
                        "normal",
                        entry.name,
                        text,
                        recovered_keys,
                        {"action": "clear_notified", "clear_keys": recovered_keys},
                    )
                )
            elif had_p0_notified_before and not remaining_has_p0:
                text = format_card_gate_alert_message(
                    name=entry.name,
                    pair_type=entry.pair_type,
                    buy_ex=entry.buy_ex,
                    sell_ex=entry.sell_ex,
                    card_state=entry.state,
                    card_leverage=entry.card_leverage,
                    issues=remaining_active,
                    event_kind="downgraded",
                )
                out_queue.append(
                    (
                        "price_watch",
                        "normal",
                        entry.name,
                        text,
                        recovered_keys,
                        {"action": "clear_notified", "clear_keys": recovered_keys},
                    )
                )
            else:
                # 部分子项恢复但同级异常仍在，直接清零已恢复子项的冷却
                self._clear_issue_states(recovered_keys)

    def _evaluate_account_alert_transitions(
        self,
        *,
        crossex_account: WebAstroCrossExAccountHealth | None,
        account_label: str,
        issues: list[WebAstroCardGateIssue],
        out_queue: list[tuple[str, str, str, str, list[tuple[str, str, str]], dict[str, Any]]],
    ) -> None:
        now_m = self._clock()
        in_cold_start = (now_m - self._started_at_mono) <= STARTUP_GRACE_SECONDS
        acct_scope = "account:crossex"
        issue_map = {(acct_scope, i.code, "ACCOUNT"): i for i in issues}
        existing_keys = [k for k in self._issue_states if k[0] == acct_scope]
        had_notified = any(self._issue_states[k].notified for k in existing_keys)

        trigger_keys: list[tuple[str, str, str]] = []
        recovered_keys: list[tuple[str, str, str]] = []

        for key, issue in issue_map.items():
            st = self._issue_states.get(key)
            if st is None:
                st = _IssueTrackState()
                _set_bounded(self._issue_states, key, st, ISSUE_STATE_MAX_ENTRIES)
            st.consecutive_hits += 1
            need_hits = 2 if issue.code in _TWO_HIT_CODES else 1
            if st.consecutive_hits >= need_hits:
                st.active = True
                cooldown_ok = (now_m - st.last_notified_mono) >= ISSUE_COOLDOWN_SECONDS
                if in_cold_start and issue.severity != "blocked" and not st.notified:
                    st.notified = True
                    st.last_severity = issue.severity
                    st.last_notified_mono = now_m
                elif not st.notified and (issue.severity == "blocked" or cooldown_ok):
                    trigger_keys.append(key)
                elif issue.severity == "blocked" and st.last_severity != "blocked":
                    trigger_keys.append(key)

        for key in existing_keys:
            if key in issue_map:
                continue
            st = self._issue_states[key]
            _, code, _ = key
            mmr = crossex_account.maintenance_margin_rate if crossex_account is not None else None
            in_hyst = False
            if st.active and mmr is not None:
                if code == "GC_ACCOUNT_MMR_CRITICAL" and mmr < ACCOUNT_MMR_RECOVER_CRITICAL:
                    in_hyst = True
                elif code == "GC_ACCOUNT_MMR_LOW" and mmr < ACCOUNT_MMR_RECOVER_WARN:
                    in_hyst = True
            if in_hyst:
                continue
            st.consecutive_hits = 0
            if st.active or st.notified:
                st.active = False
                if st.notified:
                    recovered_keys.append(key)

        if trigger_keys:
            has_p0 = any(issue_map[k].severity == "blocked" for k in trigger_keys)
            text = format_account_gate_alert_message(
                account=crossex_account,
                account_label=account_label,
                issues=list(issue_map.values()),
                recovered=False,
            )
            out_queue.append(
                (
                    "astro_card_gate" if has_p0 else "price_watch",
                    "urgent" if has_p0 else "normal",
                    "CROSSEX",
                    text,
                    trigger_keys,
                    {
                        "action": "mark_notified",
                        "severities": {k: issue_map[k].severity for k in trigger_keys},
                        "clear_keys": recovered_keys,
                    },
                )
            )
        elif recovered_keys and had_notified and not issues:
            text = format_account_gate_alert_message(
                account=crossex_account,
                account_label=account_label,
                issues=[],
                recovered=True,
            )
            out_queue.append(
                (
                    "price_watch",
                    "normal",
                    "CROSSEX",
                    text,
                    recovered_keys,
                    {"action": "clear_notified", "clear_keys": recovered_keys},
                )
            )

    def _clear_issue_states(self, keys: list[tuple[str, str, str]]) -> None:
        """恢复越过迟滞带时立即清零旧冷却，避免短期复发被旧冷却吞掉（P1-2/P1-3）。"""
        for key in keys:
            st = self._issue_states.get(key)
            if st is not None:
                st.active = False
                st.consecutive_hits = 0
                st.notified = False
                st.last_notified_mono = -1e9
                st.last_severity = None

    async def _dispatch_confirmed_alerts(
        self,
        alerts: list[tuple[str, str, str, str, list[tuple[str, str, str]], dict[str, Any]]],
    ) -> None:
        notifier = getattr(self.state, "feishu_notifier", None)
        can_send = bool(notifier is not None and getattr(notifier, "can_send_text", False))
        send_confirmed = getattr(notifier, "send_text_confirmed", None)

        for kind, level, symbol, text, keys, meta in alerts:
            delivered = False
            if not can_send or not callable(send_confirmed):
                # 未配置通知通道时直接推进基线，避免每拍死循环重试（P1-3）
                delivered = True
            else:
                try:
                    delivered = bool(
                        await send_confirmed(
                            text,
                            kind=kind,
                            symbol=symbol,
                            level=level,
                            record_timeout=3.0,
                        )
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("AstroCardGateMonitor alert dispatch failed symbol=%s", symbol)
                    delivered = False

            if not delivered:
                continue

            now_m = self._clock()
            clear_keys = meta.get("clear_keys") or []
            if clear_keys:
                self._clear_issue_states(clear_keys)
            if meta.get("action") == "mark_notified":
                severities = meta.get("severities") or {}
                for key in keys:
                    st = self._issue_states.get(key)
                    if st is not None:
                        st.notified = True
                        st.last_notified_mono = now_m
                        if key in severities:
                            st.last_severity = severities[key]

    def check_card_open_admission(
        self,
        *,
        card_id: str,
        wants_auto_open: bool,
        card_leverage: int,
        max_trade_usdt: float,
        buy_exchange: str,
        sell_exchange: str,
        pair_type: str,
        buy_quote_ccy: str = "USDT",
        sell_quote_ccy: str = "USDT",
        buy_leg_notional_usdt: float = 0.0,
        sell_leg_notional_usdt: float = 0.0,
        buy_gc_symbol: str | None = None,
        sell_gc_symbol: str | None = None,
        is_tier_b: bool = False,
        total_equity_u: float | None = None,
    ) -> tuple[bool, list[Any]]:
        """Huice v2.3 m07 控制面硬准入锁：跨卡母池 20%E 热备并发锁 + 8 所 20%/25%E 净空悬崖 + 38%E Tier-B 节流。

        返回 (allowed, issues)；任一硬阻断命中返回 False，由 routes_astro / web_astro_cards 返回 HTTP 409。
        """
        from app.services.huice_v23.m07_pool_margin_lock_and_venue_quotas import (
            CROSSEX_POOL_ID,
            CardOpenGateEntry,
            LegGateInput,
            RiskLimitTier,
            check_open_admission,
            resolve_margin_pool_id,
        )

        ptype = (pair_type or "FF").strip().upper()
        is_spot_a = ptype.startswith("S")
        is_spot_b = len(ptype) >= 2 and ptype[1] == "S"
        buy_low = (buy_exchange or "").strip().lower()
        sell_low = (sell_exchange or "").strip().lower()
        is_gc_a = buy_low.startswith("gc-")
        is_gc_b = sell_low.startswith("gc-")

        def _build_leg_input(
            raw_ex: str,
            is_spot: bool,
            is_gc: bool,
            gc_sym: str | None,
            leg_ntl: float,
            quote_ccy: str,
            existing_leg_inp: _LegCachedInputs | None = None,
        ) -> LegGateInput:
            tiers_t: tuple[RiskLimitTier, ...] = ()
            gc_pos_ntl = 0.0
            gc_acct_lev: int | None = None
            gc_susp = False
            native_cap = 20
            if existing_leg_inp is not None:
                native_cap = max(1, int(existing_leg_inp.native_max_leverage or 20))
                gc_pos_ntl = float(existing_leg_inp.gc_position_notional_usdt or 0.0)
                gc_acct_lev = existing_leg_inp.gc_account_leverage
                if existing_leg_inp.gc_symbol_entry is not None:
                    gc_susp = str(existing_leg_inp.gc_symbol_entry.state or "").lower() not in ("", "live", "normal")
                if existing_leg_inp.gc_tiers:
                    tiers_t = tuple(
                        RiskLimitTier(
                            tier=int(getattr(t, "tier", i + 1)),
                            min_notional_usdt=float(getattr(t, "min_notional_usdt", 0.0)),
                            max_notional_usdt=float(getattr(t, "max_notional_usdt", 1e9)),
                            leverage_max=max(1, int(getattr(t, "leverage_max", 20))),
                            maintenance_rate=float(getattr(t, "maintenance_rate", 0.025)),
                        )
                        for i, t in enumerate(existing_leg_inp.gc_tiers)
                    )
            elif is_gc and gc_sym:
                rl = self._gc_risk_limit_cache.get(gc_sym)
                if rl is not None and rl.tiers:
                    tiers_t = tuple(
                        RiskLimitTier(
                            tier=int(getattr(t, "tier", i + 1)),
                            min_notional_usdt=float(getattr(t, "min_notional_usdt", 0.0)),
                            max_notional_usdt=float(getattr(t, "max_notional_usdt", 1e9)),
                            leverage_max=max(1, int(getattr(t, "leverage_max", 20))),
                            maintenance_rate=float(getattr(t, "maintenance_rate", 0.025)),
                        )
                        for i, t in enumerate(rl.tiers)
                    )
            return LegGateInput(
                exchange=raw_ex.removeprefix("gc-"),
                is_spot=is_spot,
                is_gc=is_gc,
                gc_symbol=gc_sym,
                card_leg_notional_usdt=max(0.0, float(leg_ntl or 0.0)),
                quote_ccy=(quote_ccy or "USDT").strip().upper(),
                gc_position_notional_usdt=gc_pos_ntl,
                gc_account_leverage=gc_acct_lev,
                gc_suspended=gc_susp,
                native_max_leverage=native_cap,
                gc_risk_tiers=tiers_t,
            )

        existing_entries: list[CardOpenGateEntry] = []
        matched_prev_a: _LegCachedInputs | None = None
        matched_prev_b: _LegCachedInputs | None = None
        for snap in self._card_snapshots.values():
            snap_cid = snap.card_id or snap.snapshot_key
            if snap_cid == card_id:
                matched_prev_a = snap.leg_a_inputs
                matched_prev_b = snap.leg_b_inputs
                continue
            sp_type = (snap.pair_type or "FF").strip().upper()
            la = _build_leg_input(
                snap.buy_ex,
                sp_type.startswith("S"),
                snap.buy_ex.lower().startswith("gc-"),
                snap.leg_a_inputs.gc_symbol if snap.leg_a_inputs else None,
                snap.leg_a_inputs.card_leg_notional_usdt if snap.leg_a_inputs else 0.0,
                "USDT",
                snap.leg_a_inputs,
            )
            lb = _build_leg_input(
                snap.sell_ex,
                len(sp_type) >= 2 and sp_type[1] == "S",
                snap.sell_ex.lower().startswith("gc-"),
                snap.leg_b_inputs.gc_symbol if snap.leg_b_inputs else None,
                snap.leg_b_inputs.card_leg_notional_usdt if snap.leg_b_inputs else 0.0,
                "USDT",
                snap.leg_b_inputs,
            )
            existing_entries.append(
                CardOpenGateEntry(
                    card_id=snap_cid,
                    wants_auto_open=bool(snap.wants_auto_open),
                    card_leverage=max(1, int(snap.card_leverage or 1)),
                    max_trade_usdt=max(0.0, float(snap.max_trade_usdt or 0.0)),
                    leg_a=la,
                    leg_b=lb,
                )
            )

        cand = CardOpenGateEntry(
            card_id=card_id,
            wants_auto_open=bool(wants_auto_open),
            card_leverage=max(1, int(card_leverage or 1)),
            max_trade_usdt=max(0.0, float(max_trade_usdt or 0.0)),
            leg_a=_build_leg_input(
                buy_low,
                is_spot_a,
                is_gc_a,
                buy_gc_symbol or (matched_prev_a.gc_symbol if matched_prev_a else None),
                buy_leg_notional_usdt,
                buy_quote_ccy,
                matched_prev_a,
            ),
            leg_b=_build_leg_input(
                sell_low,
                is_spot_b,
                is_gc_b,
                sell_gc_symbol or (matched_prev_b.gc_symbol if matched_prev_b else None),
                sell_leg_notional_usdt,
                sell_quote_ccy,
                matched_prev_b,
            ),
            is_tier_b=is_tier_b,
        )

        # 汇总各保证金母池可用余额（CrossEx + 原生所 LiqMonitor 快照）
        pool_balances: dict[str, tuple[float | None, float | None]] = {}
        gc_status = self.get_monitor_status()
        if gc_status.crossex_account is not None:
            pool_balances[CROSSEX_POOL_ID] = (
                gc_status.crossex_account.margin_balance_usdt,
                gc_status.crossex_account.available_margin_usdt,
            )
        liq_mon = getattr(self.state, "position_liq_monitor", None)
        total_margin_used = 0.0
        if liq_mon is not None:
            snaps = getattr(liq_mon, "_account_snapshots", None)
            if isinstance(snaps, dict):
                for acct in snaps.values():
                    if getattr(acct, "status", "") != "ok":
                        continue
                    ex_name = str(getattr(acct, "exchange", "") or "").strip().lower()
                    eq = getattr(acct, "equity_usd", None)
                    avail = getattr(acct, "available_margin_usd", None)
                    mm = getattr(acct, "maintenance_margin_usd", None)
                    if isinstance(mm, (int, float)) and mm > 0:
                        total_margin_used += float(mm)
                    pid = CROSSEX_POOL_ID if ex_name == "gate_crossex" else resolve_margin_pool_id(ex_name, False)
                    if pid not in pool_balances and (eq is not None or avail is not None):
                        pool_balances[pid] = (eq, avail)

        cfg_obj = self._explicit_settings or getattr(self.state, "settings", None)
        eff_equity = (
            float(total_equity_u)
            if total_equity_u is not None and total_equity_u > 0
            else float(getattr(cfg_obj, "huice_v23_account_equity_usdt", 30_000.0) or 30_000.0)
        )
        return check_open_admission(
            cand,
            existing_entries,
            pool_balances,
            total_equity_u=eff_equity,
            total_margin_used_u=total_margin_used,
        )

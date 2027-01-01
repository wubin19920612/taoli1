"""TradFi 股票/ETF 跨所派息防雷硬索引与无公告疑似派息抢跑检测器（#T052）。

设计约束（与 DelistingContextIndex 同构）：
1. 数据来源双轨融合：
   - taoli1 本地 `exchange_announcements`（不限 kind，复用 `list_recent_dividends` 兼容历史存量 `OTHER` 公告）；
   - `EventIntelContextReader` 导出的全所 `corp_actions` 与近 48h `funding_param_events`。
2. 严格词界防误杀：提取与匹配一律使用精确词界（`NVD` 绝不误匹配 `NVDA`/`NVDL`），
   同时接入 `symbol_aliases` 双向等价组（如 `SMSN↔SAMSUNG`、`SKHX↔SKHYNIX`）。
3. 跨所传染原则：任一所在有效窗内（公告起至除息日 +24h；无明确除息日默认公告后 7 天）发出派息/
   分红/除息/合股拆股公告，该标的所有跨所路线统一命中 `DIVIDEND_WINDOW`。
4. 无公告「疑似派息抢跑」兜底（专治 `NVD`）：仅限 TradFi 股票/ETF 标的（绝不误伤常规加密币与纯大宗/FX），
   同时满足 ① 已知不补息腿（Bybit / HL HIP-3 非 main 子 DEX）深负溢价 <= -1.5% 且跨所溢价劈叉 >= 1.8%；
   ② 叠加资费打顶（<= -0.10%/1h 或 <= -1.0%/8h，其余周期按 <= -0.10%/h）或近 48h 捕获交易所调整
   `interval_hours`/`cap_rate`/`trading_status`/`max_leverage`/`funding_multiplier` -> 打标 `DIVIDEND_PREPRICE_SUSPECT`。
5. 线程/协程安全轻缓存（默认 30s TTL + asyncio.Lock 单飞），零阻塞 5s 扫描事件循环，零 DB 迁移。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
from math import isfinite
import re
import time
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

from app.models.announcement import ExchangeAnnouncement
from app.runtime.perf_flags import perf_event_intel_index_enabled
from app.services.symbol_aliases import KNOWN_SYMBOL_ALIASES

logger = logging.getLogger(__name__)

DIVIDEND_FLAG_CODE = "DIVIDEND_WINDOW"
DIVIDEND_PREPRICE_FLAG_CODE = "DIVIDEND_PREPRICE_SUSPECT"

_CST_TZ = ZoneInfo("Asia/Shanghai")

# 派息/公司行动有效窗口参数（用户已拍板）
_EX_DATE_POST_GRACE_HOURS = 24
# 索引加载保留上限覆盖埋伏池 72h 冷却窗 + 纯日期除息日末锚定 24h，避免提前裁掉 24h~72h 刚除息公告
_MAX_INDEX_POST_EX_GRACE_HOURS = 96
_NO_EX_DATE_MAX_AGE_DAYS = 7
_PARAM_EVENT_LOOKBACK_HOURS = 48.0

# 无公告疑似派息抢跑门槛（专治 NVD）
_PREPRICE_NON_COMP_PREM_MAX_PCT = -1.5
_PREPRICE_PREM_GAP_MIN_PCT = 1.8
_PREPRICE_RATE_1H_MAX_PCT = -0.10
_PREPRICE_RATE_8H_MAX_PCT = -1.0
_PREPRICE_PARAM_FIELDS = frozenset({
    "interval_hours",
    "cap_rate",
    "trading_status",
    "max_leverage",
    "funding_multiplier",
})

# 大宗商品/贵金属/外汇与常见加密子 DEX 标的（严禁被打为疑似派息抢跑）
_NON_EQUITY_EXTRA_BASES = frozenset({
    "OIL", "BRENT", "WTI", "CRUDE", "XAUT", "PAXG", "PAXGOLD", "NG", "CL", "HG", "GOLD", "SILVER",
    "BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "BNB", "ADA", "AVAX", "LINK", "SUI", "NEAR", "ZEC",
    "PUMP", "PEPE", "SHIB", "WIF", "ARB", "OP", "APT", "TON", "DOT", "LTC", "BCH", "UNI", "AAVE",
    "TRUMP", "FARTCOIN", "XLM", "TRX", "ETC", "ATOM", "FIL", "S", "ENA", "CRV", "LDO", "MKR",
})
_MULTIPLIER_PREFIX_VAL_RE = re.compile(r"^(1000000|100000|10000|1000)([A-Z]{2,})$")

# 已知跨所补息规则（用于识别不补息腿与详情页双腿规则对照）
_COMPENSATING_EXCHANGES = frozenset({"binance", "bitget", "okx"})
_NON_COMP_CEX = frozenset({"bybit"})

_VENUE_COMP_RULE: dict[str, tuple[str, str]] = {
    "binance": ("补息", "Binance 股票合约/代币通常支持派息/分红调整"),
    "bitget": ("补息", "Bitget 股票永续通常执行 Cash Dividend Settlement 补息结算"),
    "okx": ("补息", "OKX 股票永续通常对派息执行现金分红调整/补偿"),
    "bybit": ("不补息", "Bybit 股票永续不执行现金派息补偿（空/多价格自然贴水消化）"),
    "hyperliquid_hip3": ("不补息", "Hyperliquid HIP-3 子 DEX 永续不补息（盘面提前深贴水+负资费）"),
    "gate": ("规则待核", "Gate 股票永续视具体公告及风控调参而定，需人工核查公告"),
    "lighter": ("规则待核", "Lighter 股票永续补息规则需按具体合约人工确认"),
    "htx": ("补息", "HTX 股票代币通常发布派息支持公告"),
}

_EXCHANGE_ZH: dict[str, str] = {
    "binance": "币安",
    "okx": "OKX",
    "bybit": "Bybit",
    "bitget": "Bitget",
    "gate": "Gate",
    "hyperliquid": "HL",
    "lighter": "Lighter",
    "htx": "HTX",
    "kucoin": "KuCoin",
    "mexc": "MEXC",
    "aster": "Aster",
}

_CORP_ACTION_POSITIVE_RE = re.compile(
    r"(?:"
    r"\bcash\s+dividends?\b"
    r"|\bex[-\s]?dividends?\b"
    r"|\bdividends?\s+(?:adjustments?|settlements?|distributions?|events?|payouts?|handling|support|notice)\b"
    r"|\b(?:excise|cash|special|capital\s+gains?)\s+distributions?\b"
    r"|\btokenstocks?\s+dividends?\b"
    r"|\b(?:support|announces?|notice|update[sd]?)\b[^.\n]{0,60}\bdividends?\b"
    r"|\b(?:stock|share|token)\s+(?:tokens?\s+)?dividends?\b"
    r"|\bdividends?\s+for\b"
    r"|\b(?:stock|share|reverse)\s+(?:split|consolidation)\b"
    r"|\bsplit\s+adjustment\b"
    r"|现金派息|派息|分红派发|分红调整|分红结算|现金分红|除息|股息分配|股息结算|股息|红利分配|收益分配|拆股|合股|股票分割|份额合并"
    r")",
    re.I,
)
_CORP_ACTION_NEGATIVE_RE = re.compile(
    r"(?:"
    r"\b(?:airdrop|staking\s+rewards?|earn\s+dividend|copy\s+trad\w*|campaign|giveaway|lottery)\b"
    r"|空投活动|质押收益活动|理财活动"
    r")",
    re.I,
)

# 标题中常不带括号 ticker 的公司名映射（例如 OKX 仅写 Samsung Electronics）
_COMPANY_NAME_TO_TICKER: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsamsung\s+electronics\b|三星电子", re.I), "SAMSUNG"),
    (re.compile(r"\bsamsung\s+electro[-\s]?mechanics\b", re.I), "SAMSUNGEM"),
    (re.compile(r"\bsk\s+hynix\b|海力士", re.I), "SKHYNIX"),
    (re.compile(r"\bapple\s+inc\.?\b", re.I), "AAPL"),
    (re.compile(r"\bnvidia\s+corp(?:oration)?\.?\b", re.I), "NVDA"),
    (re.compile(r"\bmicrosoft\s+corp(?:oration)?\.?\b", re.I), "MSFT"),
    (re.compile(r"\balphabet\s+inc\.?\b", re.I), "GOOGL"),
    (re.compile(r"\bamazon\.com\b", re.I), "AMZN"),
    (re.compile(r"\bmeta\s+platforms\b", re.I), "META"),
    (re.compile(r"\btesla\s+inc\.?\b", re.I), "TSLA"),
    (re.compile(r"\bbroadcom\s+inc\.?\b", re.I), "AVGO"),
    (re.compile(r"\bseagate\s+technology\b", re.I), "STX"),
    (re.compile(r"\bvistra\s+corp\.?\b", re.I), "VST"),
)

_STOP_TICKERS = frozenset({
    "A", "I", "AN", "AND", "OR", "OF", "TO", "IN", "ON", "AT", "BY", "FOR", "VIA",
    "THE", "IS", "ARE", "BE", "HAS", "HAVE", "WILL", "NEW", "ALL", "END", "YEAR",
    "UTC", "CST", "EDT", "EST", "PST", "PDT", "KRW", "JPY", "HKD", "CNY", "EUR",
    "USD", "USDT", "USDC", "USDE", "USD1", "FDUSD", "BNB", "BTC", "ETH",
    "ADGM", "INC", "CORP", "LTD", "PLC", "CO", "LP", "ETF", "ETN", "TRUST",
    "HOLDINGS", "GROUP", "CLASS", "COMMON", "SHARE", "SHARES", "STOCK", "STOCKS",
    "PERP", "PERPS", "PERPETUAL", "FUTURES", "CONTRACT", "CONTRACTS", "TOKEN", "TOKENS",
    "CASH", "DIVIDEND", "DIVIDENDS", "SETTLEMENT", "DISTRIBUTION", "ADJUSTMENT",
    "PROCESS", "HANDLING", "EVENT", "NOTICE", "IMPORTANT", "UPDATE", "UPDATES",
    "ANNOUNCEMENT", "SUPPORT", "TRADING", "PAIR", "PAIRS", "MARKET", "MARKETS",
    "SPLIT", "REVERSE", "CONSOLIDATION", "TRADFI", "BSTOCK", "BSTOCKS", "RWA",
    "BINANCE", "BITGET", "OKX", "BYBIT", "GATE", "HTX", "KUCOIN", "MEXC", "ASTER",
    "HYPERLIQUID", "LIGHTER", "UPBIT", "BITHUMB", "SMALL", "LARGE", "NORMAL", "ACTIVE",
    "RESUMED", "HALTED", "PAUSED", "SUSPENDED", "UNKNOWN", "TBD", "NA", "NONE",
})

_CONTRACT_SUFFIXES = ("-USDT-SWAP", "-USD-SWAP", "_UMCBL", "-SWAP", "_SWAP", "-PERP", "_PERP")
_QUOTE_SUFFIXES = ("-USDT", "_USDT", "USDT", "-USDC", "_USDC", "USDC", "STOCKUSDT", "STOCK", "-USD", "_USD", "USD")
_MULTIPLIER_RE = re.compile(r"^(?:1000000|100000|10000|1000)([A-Z]{2,})$")
_PAREN_TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9._-]{0,14})\)")
_FOR_LIST_TICKER_RE = re.compile(
    r"\b(?:for|of)\s+([A-Z0-9][A-Z0-9._/、,，\s&-]{0,400}?)(?=\s+(?:stock|perps?|perpetual|tokenized|tokens?|tradfi|bstocks?|via|on|starting|effective|at)\b|[.;(\n]|$)",
    re.I,
)
_ZH_LIST_TICKER_RE = re.compile(
    r"(?:关于|支持|对)\s*([A-Z0-9][A-Z0-9._/、,，\s&-]{0,400}?)(?=\s*[\u4e00-\u9fff]|[.;(\n]|$)"
)
_TOKENSTOCKS_TITLE_RE = re.compile(r"\btokenstocks?\b", re.I)
_EXPLICIT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Z][A-Z0-9]{1,14}(?:USDT|USDC|STOCKUSDT)?)(?![A-Za-z0-9_])")

_EN_MONTHS: dict[str, int] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_EX_DATE_ISO_RE = re.compile(
    r"(?:ex[-\s]?dividend(?:\s+date)?|ex[-\s]?date|effective(?:\s+date)?|除息日?|除权日?|生效日?)[^0-9]{0,20}(20\d{2})[-/](\d{1,2})[-/](\d{1,2})",
    re.I,
)
_EX_DATE_ZH_RE = re.compile(
    r"(?:除息日?|除权日?|生效日?)[^0-9]{0,12}(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
)
_EX_DATE_EN_RE = re.compile(
    r"(?:ex[-\s]?dividend(?:\s+date)?|ex[-\s]?date)[^A-Za-z0-9]{0,20}(?:([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s*(20\d{2})|(\d{1,2})\s+([A-Za-z]{3,9})\.?\s*,?\s*(20\d{2}))",
    re.I,
)
_AMOUNT_RE = re.compile(
    r"(?:"
    r"\$\s*(\d+(?:\.\d{1,6})?)\s*(?:per\s+share|/\s*share|usd)?"
    r"|(\d+(?:\.\d{1,6})?)\s*USD\s*(?:per\s+share|/\s*share)"
    r"|每股\s*(?:派息|分红|股息)?\s*\$?\s*(\d+(?:\.\d{1,6})?)\s*(?:美元|USD)?"
    r")",
    re.I,
)
_AMOUNT_KV_RE = re.compile(r"累计金额\s*=\s*(\d+(?:\.\d{1,6})?)")


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _exchange_label(exchange: str) -> str:
    ex = str(exchange or "").strip().lower()
    return _EXCHANGE_ZH.get(ex, ex.upper() if len(ex) <= 4 else ex.capitalize())


def _normalize_dividend_base(raw_symbol: str) -> str | None:
    """严格规范化派息基础标的名（剥离 DEX 前缀与合约/计价后缀，保留完整字符区分 NVD vs NVDA vs NVDL）。"""
    text = str(raw_symbol or "").strip().upper()
    if not text:
        return None
    if "/" in text:
        text = text.split("/", 1)[0].strip()
    elif ":" in text:
        text = text.split(":", 1)[1].strip()
    # 移除 OKX 股票合约后缀，如 KORU-USD_UM_XPERP-310919
    text = re.sub(r"-USD_UM_XPERP-\d+$", "", text)
    for suffix in _CONTRACT_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
            break
    for suffix in _QUOTE_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
            break
    # Bitget 偶见 XDELL / XFLEX 等代币化股票前缀仅在 X+全大写股票且长度 >= 4 时小心对待，不做盲目剥 X
    text = text.replace("-", "").replace("_", "").replace("/", "")
    if not text or not re.fullmatch(r"[A-Z0-9]{2,15}", text):
        return None
    if text in _STOP_TICKERS:
        return None
    return text


def _build_alias_equiv_map(extra_aliases: tuple[tuple[str, str], ...] = ()) -> dict[str, frozenset[str]]:
    """基于 KNOWN_SYMBOL_ALIASES 构建双向基标等价映射（如 SMSN↔SAMSUNG, SKHX↔SKHYNIX）。"""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for alias in KNOWN_SYMBOL_ALIASES:
        src = _normalize_dividend_base(alias.symbol)
        dst = _normalize_dividend_base(alias.canonical_symbol)
        if src and dst and src != dst:
            union(src, dst)
    for a_raw, b_raw in extra_aliases:
        src = _normalize_dividend_base(a_raw)
        dst = _normalize_dividend_base(b_raw)
        if src and dst and src != dst:
            union(src, dst)

    groups: dict[str, set[str]] = {}
    for node in list(parent):
        groups.setdefault(find(node), set()).add(node)
    return {k: frozenset(v) for v in groups.values() for k in v}


def _expand_alias_keys(base: str, equiv_map: dict[str, frozenset[str]]) -> set[str]:
    keys: set[str] = {base}
    m = _MULTIPLIER_RE.match(base)
    if m:
        keys.add(m.group(1))
    expanded: set[str] = set()
    for k in keys:
        expanded.add(k)
        expanded.update(equiv_map.get(k, ()))
    return expanded


def is_dividend_or_corp_action_text(title: str, summary: str = "") -> bool:
    """判定标题/摘要是否属于股票/ETF 现金派息、分红调整、除息或合股拆股公告。"""
    raw = f"{title or ''} {summary or ''}".strip()
    if not raw:
        return False
    if _CORP_ACTION_NEGATIVE_RE.search(raw):
        return False
    return _CORP_ACTION_POSITIVE_RE.search(raw) is not None


def _parse_ex_date_utc(text: str, *, fallback_iso: str = "") -> tuple[datetime | None, bool]:
    """返回 `(ex_date_utc, is_date_only)`；纯日期会在 window_end() 锚定到当日日末后再加宽限。"""
    if fallback_iso:
        raw_iso = fallback_iso.strip()
        try:
            if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", raw_iso):
                dt = datetime.fromisoformat(f"{raw_iso}T00:00:00").replace(tzinfo=_CST_TZ)
                return dt.astimezone(UTC), True
            dt = datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
            return _as_utc(dt), False
        except ValueError:
            pass
    if not text:
        return None, False
    candidates: list[datetime] = []
    for m_zh in _EX_DATE_ZH_RE.finditer(text):
        y, mo, d = int(m_zh.group(1)), int(m_zh.group(2)), int(m_zh.group(3))
        try:
            candidates.append(datetime(y, mo, d, 0, 0, tzinfo=_CST_TZ).astimezone(UTC))
        except ValueError:
            continue
    for m_iso in _EX_DATE_ISO_RE.finditer(text):
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        try:
            candidates.append(datetime(y, mo, d, 0, 0, tzinfo=UTC))
        except ValueError:
            continue
    for m_en in _EX_DATE_EN_RE.finditer(text):
        g1, g2, g3, g4, g5, g6 = m_en.groups()
        if g1 and g2 and g3:
            mo = _EN_MONTHS.get(g1.lower())
            day, yr = int(g2), int(g3)
        elif g4 and g5 and g6:
            mo = _EN_MONTHS.get(g5.lower())
            day, yr = int(g4), int(g6)
        else:
            mo, day, yr = None, 0, 0
        if mo:
            try:
                candidates.append(datetime(yr, mo, day, 0, 0, tzinfo=UTC))
            except ValueError:
                continue
    if not candidates:
        return None, False
    # 多币合发公告取最晚日期，避免前序标的更早除息日提前截断后序标的
    return max(candidates), True


def _parse_amount_per_share(text: str) -> float | None:
    if not text:
        return None
    m_kv = _AMOUNT_KV_RE.search(text)
    if m_kv:
        try:
            val = float(m_kv.group(1))
            if isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    m = _AMOUNT_RE.search(text)
    if m:
        raw = next((g for g in m.groups() if g), None)
        if raw:
            try:
                val = float(raw)
                if isfinite(val) and val > 0:
                    return val
            except ValueError:
                pass
    return None


def _strip_tokenstock_suffix(base: str) -> str | None:
    """仅用于明确的 TokenStocks 派息公告：安全剥离 G/X/ON 尾标回正股 ticker。"""
    if base.endswith("ON") and len(base) >= 4:
        cand = base[:-2]
    elif base.endswith(("G", "X")) and len(base) >= 3:
        cand = base[:-1]
    else:
        return None
    if len(cand) < 2 or cand in _STOP_TICKERS:
        return None
    return cand


def extract_corp_action_symbols(
    title: str,
    *,
    summary: str = "",
    raw_symbols: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """严格词界提取股票/ETF 派息公告中的基础标的（防 NVD 误匹配 NVDA/NVDL；支持公司名别名与 TokenStocks 尾标归并）。"""
    out: list[str] = []
    seen: set[str] = set()
    combined_title = str(title or "")
    is_tokenstocks = _TOKENSTOCKS_TITLE_RE.search(combined_title) is not None

    def _add(raw_tok: str) -> None:
        base = _normalize_dividend_base(raw_tok)
        if not base:
            return
        if base not in seen:
            seen.add(base)
            out.append(base)
        if is_tokenstocks:
            stripped = _strip_tokenstock_suffix(base)
            if stripped and stripped not in seen:
                seen.add(stripped)
                out.append(stripped)

    for sym in raw_symbols or ():
        _add(sym)

    # 1) 公司名别名（专治 OKX "Samsung Electronics’ Year-End Cash Dividend Event" 空 tickers）
    for pat, ticker in _COMPANY_NAME_TO_TICKER:
        if pat.search(combined_title):
            _add(ticker)

    # 2) 括号内 ticker，如 "Invesco QQQ Trust (QQQ)"
    for tok in _PAREN_TICKER_RE.findall(combined_title):
        _add(tok)

    # 3) "for/of <LIST> Stock Perps" 结构（如 Bitget "for STRCUSDT、STXSTOCKUSDT、DHRUSDT Stock Perps"）
    for seg_match in _FOR_LIST_TICKER_RE.finditer(combined_title):
        seg = seg_match.group(1)
        for tok in _EXPLICIT_TOKEN_RE.findall(seg):
            if tok.isupper():
                _add(tok)

    # 3b) 中文引导词结构（如 "Gate 关于 DRAM, SSPC 分红派发的公告" / "OKX 关于 KORU 股息结算的公告"）
    for seg_match in _ZH_LIST_TICKER_RE.finditer(combined_title):
        seg = seg_match.group(1)
        for tok in _EXPLICIT_TOKEN_RE.findall(seg):
            if tok.isupper():
                _add(tok)

    # 4) 仅当以上均未命中且标题明确出现 *USDT / *STOCKUSDT 合约符号或 TokenStocks 全大写列表时补抓
    if not out:
        for tok in re.findall(r"(?<![A-Za-z0-9_])([A-Z][A-Z0-9]{1,14}(?:STOCK)?USDT)(?![A-Za-z0-9_])", combined_title):
            _add(tok)
        if not out and is_tokenstocks:
            for tok in _EXPLICIT_TOKEN_RE.findall(combined_title):
                if tok.isupper() and len(tok) >= 2:
                    _add(tok)
        if not out and summary:
            for pat, ticker in _COMPANY_NAME_TO_TICKER:
                if pat.search(summary):
                    _add(ticker)

    return out


def _is_tradfi_equity_or_etf(
    symbol: str,
    *,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    equiv_map: dict[str, frozenset[str]] | None = None,
) -> bool:
    """判定是否为 TradFi 股票/ETF 标的（明确排除常规加密币与大宗商品/外汇，防疑似派息误伤）。"""
    from app.services.event_intel_context import DIVIDEND_SENSITIVE_BASES
    from app.services.huice_v23.bundle_loader import get_operational_pools

    pools = get_operational_pools()
    raw_keys: set[str] = set()
    for raw in (symbol, buy_raw_symbol, sell_raw_symbol):
        base = _normalize_dividend_base(raw or "")
        if base:
            raw_keys.update(_expand_alias_keys(base, equiv_map) if equiv_map else {base})
    if not raw_keys:
        return False

    # 大宗商品/FX（含 OIL/XAUT/PAXG）与常见加密子 DEX 标的严禁打「疑似派息抢跑」
    if raw_keys & (pools.commodity_fx_symbols | _NON_EQUITY_EXTRA_BASES):
        return False

    equity_pools = (
        pools.tradfi_us_symbols
        | pools.krx_symbols
        | pools.tse_symbols
        | pools.hkex_symbols
        | pools.cn_ashare_symbols
        | DIVIDEND_SENSITIVE_BASES
    )
    if raw_keys & equity_pools:
        return True

    for raw in (buy_raw_symbol, sell_raw_symbol):
        txt = str(raw or "").strip().upper()
        if "STOCK" in txt:
            return True

    # 严格白名单原则：不再把任意非 main HL 子 DEX 无条件判为股票/ETF，防止误伤 hyna:BTC / hyna:HYPE 等加密子 DEX
    return False


def _is_non_compensating_leg(exchange: str, *, market_type: str = "future", hl_dex: str | None = None) -> bool:
    ex = str(exchange or "").strip().lower().removeprefix("gc-")
    mt = str(market_type or "future").strip().lower()
    if mt == "spot":
        return False
    if ex in _NON_COMP_CEX:
        return True
    if ex == "hyperliquid" and str(hl_dex or "main").strip().lower() not in {"", "main"}:
        return True
    return False


def _venue_comp_rule(exchange: str, *, market_type: str = "future", hl_dex: str | None = None) -> tuple[str, str]:
    ex = str(exchange or "").strip().lower().removeprefix("gc-")
    mt = str(market_type or "future").strip().lower()
    if mt == "spot":
        return ("现货持有", "现货腿通常随标的权益享受/反映派息（视平台托管规则）")
    if ex == "hyperliquid":
        dex_l = str(hl_dex or "main").strip().lower()
        if dex_l and dex_l != "main":
            return _VENUE_COMP_RULE["hyperliquid_hip3"]
        return ("不适用", "Hyperliquid 主站多为加密永续")
    return _VENUE_COMP_RULE.get(ex, ("规则待核", f"{_exchange_label(ex)} 补息规则需人工核查公告"))


def _is_funding_capped_negative(rate_pct: float | None, interval_hours: float | int | None) -> bool:
    if rate_pct is None or not isfinite(rate_pct) or rate_pct >= 0:
        return False
    try:
        iv = float(interval_hours) if interval_hours is not None else 8.0
    except (TypeError, ValueError):
        iv = 8.0
    if not isfinite(iv) or iv <= 0:
        iv = 8.0
    if abs(iv - 1.0) <= 0.15:
        return rate_pct <= _PREPRICE_RATE_1H_MAX_PCT
    if abs(iv - 8.0) <= 0.25:
        return rate_pct <= _PREPRICE_RATE_8H_MAX_PCT
    return rate_pct <= _PREPRICE_RATE_1H_MAX_PCT and (rate_pct / iv) <= _PREPRICE_RATE_1H_MAX_PCT


@dataclass(frozen=True)
class DividendNotice:
    exchange: str
    base_symbol: str
    title: str
    published_at: datetime
    ex_date: datetime | None = None
    ex_date_is_date_only: bool = False
    amount_per_share: float | None = None
    source: str = "announcement"  # "announcement" | "event_intel"
    url: str = ""
    announcement_id: str = ""
    detail: str = ""

    def window_end(self, post_ex_grace_hours: float | None = None) -> datetime:
        grace_h = (
            float(_EX_DATE_POST_GRACE_HOURS)
            if post_ex_grace_hours is None
            else max(0.0, float(post_ex_grace_hours))
        )
        if self.ex_date is not None:
            # 纯日期除息日（无时分）锚定到当日日末后再加宽限（默认 +24h；埋伏池显式传 72h）
            extra_day = timedelta(hours=24) if self.ex_date_is_date_only else timedelta(0)
            return self.ex_date + extra_day + timedelta(hours=grace_h)
        return self.published_at + timedelta(days=_NO_EX_DATE_MAX_AGE_DAYS)

    def is_active(self, now: datetime, post_ex_grace_hours: float | None = None) -> bool:
        return now <= self.window_end(post_ex_grace_hours=post_ex_grace_hours)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "exchange": self.exchange,
            "exchange_label": _exchange_label(self.exchange),
            "base_symbol": self.base_symbol,
            "title": self.title[:160],
            "published_at": self.published_at.isoformat(),
            "ex_date": self.ex_date.date().isoformat() if self.ex_date is not None else None,
            "ex_date_iso": self.ex_date.isoformat() if self.ex_date is not None else None,
            "amount_per_share": self.amount_per_share,
            "url": self.url,
            "detail": self.detail,
        }

    def to_announcement_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "kind": "dividend",
            "exchange": self.exchange,
            "market_type": "tradfi",
            "title": self.title[:160],
            "published_at": self.published_at.isoformat(),
            "event_time": self.ex_date.isoformat() if self.ex_date is not None else None,
            "url": self.url,
        }


@dataclass(frozen=True)
class DividendGuardResult:
    """派息窗口 / 疑似派息抢跑统一评估结果（供 legacy / Huice v2.3 / dossier 共享）。"""
    triggered: bool
    code: str = ""  # DIVIDEND_WINDOW | DIVIDEND_PREPRICE_SUSPECT
    label: str = ""  # 派息窗口 | 疑似派息抢跑
    severity: str = "warning"
    summary: str = ""
    notices: tuple[DividendNotice, ...] = ()
    leg_comparison: dict[str, Any] = field(default_factory=dict)
    estimated_yield_pct: float | None = None
    net_spread_after_dividend_pct: float | None = None
    suspect_evidence: dict[str, Any] | None = None
    param_events: tuple[dict[str, Any], ...] = ()

    def to_red_flag(self) -> dict[str, Any] | None:
        if not self.triggered:
            return None
        return {
            "code": self.code,
            "severity": self.severity,
            "title": self.label,
            "detail": self.summary,
            "source": "dividend_guard",
            "dividend_guard": self.to_payload(),
        }

    def to_payload(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered,
            "code": self.code,
            "label": self.label,
            "severity": self.severity,
            "summary": self.summary,
            "notices": [n.to_dict() for n in self.notices[:6]],
            "leg_comparison": self.leg_comparison,
            "estimated_yield_pct": (
                round(self.estimated_yield_pct, 4) if self.estimated_yield_pct is not None else None
            ),
            "net_spread_after_dividend_pct": (
                round(self.net_spread_after_dividend_pct, 4)
                if self.net_spread_after_dividend_pct is not None
                else None
            ),
            "suspect_evidence": self.suspect_evidence,
            "param_events": list(self.param_events[:6]),
        }


def build_dividend_map(
    announcements: list[ExchangeAnnouncement],
    *,
    now: datetime,
    equiv_map: dict[str, frozenset[str]] | None = None,
    post_ex_grace_hours: float = _MAX_INDEX_POST_EX_GRACE_HOURS,
) -> dict[str, list[DividendNotice]]:
    """从本地公告列表构建去重且已做窗口裁剪的 `base_symbol -> list[DividendNotice]` 索引。"""
    now_utc = _as_utc(now) or datetime.now(UTC)
    eq = equiv_map if equiv_map is not None else _build_alias_equiv_map()
    merged: dict[tuple[str, str, str], DividendNotice] = {}

    for ann in announcements:
        title = (ann.title_zh or ann.title or "").strip()
        raw_title = (ann.title or "").strip()
        summary = (ann.summary or "").strip()
        if not is_dividend_or_corp_action_text(f"{raw_title} {title}", summary):
            continue
        exchange = (ann.exchange or "").strip().lower()
        if not exchange:
            continue
        published_at = _as_utc(ann.published_at) or now_utc
        if ann.event_time is not None:
            ex_date = _as_utc(ann.event_time)
            ex_date_only = False
        else:
            ex_date, ex_date_only = _parse_ex_date_utc(f"{raw_title} {title} {summary}")
        syms = extract_corp_action_symbols(
            raw_title or title,
            summary=summary,
            raw_symbols=ann.symbols or (),
        )
        if not syms and title and title != raw_title:
            syms = extract_corp_action_symbols(title, summary=summary)
        # 多币合发公告无法可靠归属单一金额时置 None，严禁错配算错估算派息率
        amount = (
            _parse_amount_per_share(f"{raw_title} {title} {summary}")
            if len(syms) == 1
            else None
        )
        for base in syms:
            for key in _expand_alias_keys(base, eq):
                notice = DividendNotice(
                    exchange=exchange,
                    base_symbol=key,
                    title=title or raw_title,
                    published_at=published_at,
                    ex_date=ex_date,
                    ex_date_is_date_only=ex_date_only,
                    amount_per_share=amount,
                    source="announcement",
                    url=ann.url_zh or ann.url or "",
                    announcement_id=ann.id,
                )
                if not notice.is_active(now_utc, post_ex_grace_hours=post_ex_grace_hours):
                    continue
                dedup_key = (key, exchange, (notice.title[:80]).lower())
                prev = merged.get(dedup_key)
                if prev is None or (
                    (notice.ex_date is not None and prev.ex_date is None)
                    or (notice.amount_per_share is not None and prev.amount_per_share is None)
                    or notice.published_at > prev.published_at
                ):
                    merged[dedup_key] = notice

    by_symbol: dict[str, list[DividendNotice]] = {}
    for notice in merged.values():
        by_symbol.setdefault(notice.base_symbol, []).append(notice)
    for items in by_symbol.values():
        items.sort(
            key=lambda n: (
                0 if n.ex_date is not None else 1,
                n.ex_date.timestamp() if n.ex_date is not None else -n.published_at.timestamp(),
                n.exchange,
            )
        )
    return by_symbol


def build_leg_compensation_comparison(
    *,
    buy_exchange: str,
    buy_market_type: str = "future",
    buy_hl_dex: str | None = None,
    sell_exchange: str,
    sell_market_type: str = "future",
    sell_hl_dex: str | None = None,
) -> dict[str, Any]:
    """生成双腿补息规则对照与经济含义（供研判详情与队列 tooltip 透明展示）。"""
    b_ex = str(buy_exchange or "").strip().lower()
    s_ex = str(sell_exchange or "").strip().lower()
    b_rule, b_note = _venue_comp_rule(b_ex, market_type=buy_market_type, hl_dex=buy_hl_dex)
    s_rule, s_note = _venue_comp_rule(s_ex, market_type=sell_market_type, hl_dex=sell_hl_dex)
    b_tag = f"{_exchange_label(b_ex)}:{buy_hl_dex}" if (b_ex.removeprefix("gc-") == "hyperliquid" and buy_hl_dex and buy_hl_dex != "main") else _exchange_label(b_ex)
    s_tag = f"{_exchange_label(s_ex)}:{sell_hl_dex}" if (s_ex.removeprefix("gc-") == "hyperliquid" and sell_hl_dex and sell_hl_dex != "main") else _exchange_label(s_ex)

    asymmetric = (b_rule == "不补息" and s_rule == "补息") or (b_rule == "补息" and s_rule == "不补息")
    if b_rule == "不补息" and s_rule == "补息":
        impact = f"{b_tag} 不补息 vs {s_tag} 补息 → 空腿除息将被扣息，看似正价差实为除息定价"
    elif b_rule == "补息" and s_rule == "不补息":
        impact = f"{b_tag} 补息 vs {s_tag} 不补息 → 双腿除息规则不对称，存在除息跳空与负息重定价风险"
    elif b_rule == "不补息" and s_rule == "不补息":
        impact = f"双腿（{b_tag}/{s_tag}）均不补息，留意除息日跳空与盘面提前贴水波动"
    elif b_rule == "补息" and s_rule == "补息":
        impact = f"双腿（{b_tag}/{s_tag}）均补息，但仍需核对两所派息折算时点与停盘窗口差异"
    else:
        impact = f"{b_tag}（{b_rule}）vs {s_tag}（{s_rule}），请人工核查两所派息补偿规则"

    return {
        "buy_venue_label": b_tag,
        "buy_rule": b_rule,
        "buy_note": b_note,
        "sell_venue_label": s_tag,
        "sell_rule": s_rule,
        "sell_note": s_note,
        "asymmetric": asymmetric,
        "impact": impact,
    }


@dataclass(frozen=True)
class ParsedIntelCorpAction:
    """快照变更时一次性预解析的 Event-Intel 公司行动派生条目（零每路由正则开销）。"""
    seq: int
    asset: str
    venue: str
    title: str
    detail: str
    published_at: datetime | None
    ex_date: datetime | None
    ex_date_is_date_only: bool
    amount_per_share: float | None
    url: str
    expires_at_ms: int | float | None
    static_notice: DividendNotice | None

    def to_notice(self, now: datetime) -> DividendNotice:
        if self.static_notice is not None:
            return self.static_notice
        return DividendNotice(
            exchange=self.venue,
            base_symbol=self.asset,
            title=self.title,
            published_at=now,
            ex_date=self.ex_date,
            ex_date_is_date_only=self.ex_date_is_date_only,
            amount_per_share=self.amount_per_share,
            source="event_intel",
            url=self.url,
            detail=self.detail,
        )


@dataclass(frozen=True)
class ParsedIntelParamEvent:
    """快照变更时一次性预解析的 Event-Intel 资费参数异动条目。"""
    seq: int
    raw_item: dict[str, Any]
    expires_at_ms: int | float | None
    observed_ms: int | float | None


def _base_multiplier_index_keys(asset: str) -> tuple[str, ...]:
    m = _MULTIPLIER_RE.match(asset)
    if m and m.group(1) != asset:
        return (asset, m.group(1))
    return (asset,)


def build_frozen_intel_dividend_indexes(
    payload: dict[str, Any],
) -> tuple[
    MappingProxyType[str, tuple[ParsedIntelCorpAction, ...]],
    MappingProxyType[str, tuple[ParsedIntelParamEvent, ...]],
]:
    """在 active_context.json stat_key 变化时一次性构建不可变 O(1) 派息/调参索引。"""
    corp_grouped: dict[str, list[ParsedIntelCorpAction]] = {}
    for seq, item in enumerate(payload.get("corp_actions") or ()):
        if not isinstance(item, dict) or not item.get("asset"):
            continue
        asset = _normalize_dividend_base(str(item.get("asset") or ""))
        if not asset:
            continue
        venue = str(item.get("venue") or "event_intel").strip().lower() or "event_intel"
        title = str(item.get("title") or f"{asset} 派息/公司行动").strip()
        detail = str(item.get("detail") or "").strip()
        ex_date, ex_date_only = _parse_ex_date_utc(
            f"{title} {detail}",
            fallback_iso=str(item.get("ex_date_cst") or item.get("ex_date") or ""),
        )
        pub_ms = item.get("published_at_ms")
        pub_dt = (
            datetime.fromtimestamp(float(pub_ms) / 1000.0, tz=UTC)
            if isinstance(pub_ms, (int, float)) and not isinstance(pub_ms, bool) and pub_ms > 0
            else None
        )
        amount: float | None = None
        raw_amt = item.get("amount_per_share") or item.get("amount_text")
        if raw_amt not in (None, ""):
            try:
                val = float(raw_amt)
                if isfinite(val) and val > 0:
                    amount = val
            except (TypeError, ValueError):
                pass
        if amount is None:
            amount = _parse_amount_per_share(f"{title} {detail}")
        url = str(item.get("url") or "")
        exp_raw = item.get("expires_at_ms")
        exp_ms = exp_raw if isinstance(exp_raw, (int, float)) and exp_raw > 0 else None
        static_notice = (
            DividendNotice(
                exchange=venue,
                base_symbol=asset,
                title=title,
                published_at=pub_dt,
                ex_date=ex_date,
                ex_date_is_date_only=ex_date_only,
                amount_per_share=amount,
                source="event_intel",
                url=url,
                detail=detail,
            )
            if pub_dt is not None
            else None
        )
        parsed_corp = ParsedIntelCorpAction(
            seq=seq,
            asset=asset,
            venue=venue,
            title=title,
            detail=detail,
            published_at=pub_dt,
            ex_date=ex_date,
            ex_date_is_date_only=ex_date_only,
            amount_per_share=amount,
            url=url,
            expires_at_ms=exp_ms,
            static_notice=static_notice,
        )
        for ik in _base_multiplier_index_keys(asset):
            corp_grouped.setdefault(ik, []).append(parsed_corp)

    param_grouped: dict[str, list[ParsedIntelParamEvent]] = {}
    for seq, item in enumerate(payload.get("funding_param_events") or ()):
        if not isinstance(item, dict) or not item.get("asset"):
            continue
        asset = _normalize_dividend_base(str(item.get("asset") or ""))
        if not asset:
            continue
        field_name = str(item.get("field") or "").strip().lower()
        if field_name and field_name not in _PREPRICE_PARAM_FIELDS:
            continue
        exp_raw = item.get("expires_at_ms")
        exp_ms = exp_raw if isinstance(exp_raw, (int, float)) and exp_raw > 0 else None
        obs_raw = item.get("observed_ms") or item.get("event_ts_ms")
        obs_ms = obs_raw if isinstance(obs_raw, (int, float)) and obs_raw > 0 else None
        parsed_param = ParsedIntelParamEvent(
            seq=seq,
            raw_item=item,
            expires_at_ms=exp_ms,
            observed_ms=obs_ms,
        )
        for ik in _base_multiplier_index_keys(asset):
            param_grouped.setdefault(ik, []).append(parsed_param)

    return (
        MappingProxyType({k: tuple(v) for k, v in corp_grouped.items()}),
        MappingProxyType({k: tuple(v) for k, v in param_grouped.items()}),
    )


class DividendContextIndex:
    """线程/协程安全的跨所派息硬索引与疑似派息抢跑评估器（默认 30s TTL）。"""

    def __init__(
        self,
        *,
        event_intel: Any | None = None,
        refresh_ttl_seconds: float = 30.0,
        extra_aliases: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.event_intel = event_intel
        self._ttl_seconds = max(5.0, float(refresh_ttl_seconds))
        self._lock = asyncio.Lock()
        self._last_refresh_mono: float | None = None
        self._last_extra_aliases: tuple[tuple[str, str], ...] = tuple(extra_aliases)
        self._equiv_map = _build_alias_equiv_map(self._last_extra_aliases)
        self._by_symbol: dict[str, list[DividendNotice]] = {}
        self.version: int = 0

    def update_aliases(self, aliases: list[Any]) -> None:
        """同步用户在设置页配置的自定义 `symbol_aliases` 等价关系。"""
        pairs: list[tuple[str, str]] = []
        for item in aliases or ():
            src = getattr(item, "symbol", None)
            dst = getattr(item, "canonical_symbol", None)
            if src and dst:
                pairs.append((str(src), str(dst)))
        next_pairs = tuple(pairs)
        if next_pairs == self._last_extra_aliases:
            return
        self._last_extra_aliases = next_pairs
        self._equiv_map = _build_alias_equiv_map(next_pairs)
        self.version += 1

    def load_announcements(
        self,
        announcements: list[ExchangeAnnouncement],
        *,
        now: datetime | None = None,
    ) -> int:
        current = _as_utc(now) or datetime.now(UTC)
        self._by_symbol = build_dividend_map(announcements, now=current, equiv_map=self._equiv_map)
        self._last_refresh_mono = time.monotonic()
        self.version += 1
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
        if (
            not force
            and self._last_refresh_mono is not None
            and (now_mono - self._last_refresh_mono) < self._ttl_seconds
        ):
            return False
        async with self._lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._last_refresh_mono is not None
                and (now_mono - self._last_refresh_mono) < self._ttl_seconds
            ):
                return False
            current = _as_utc(now) or datetime.now(UTC)
            try:
                if hasattr(announcement_repo, "list_recent_dividends"):
                    rows = await announcement_repo.list_recent_dividends(
                        published_since=current - timedelta(days=21),
                        event_since=current - timedelta(hours=_MAX_INDEX_POST_EX_GRACE_HOURS),
                        limit=300,
                    )
                else:
                    rows = await announcement_repo.list(limit=200)
                self._by_symbol = build_dividend_map(rows, now=current, equiv_map=self._equiv_map)
                self._last_refresh_mono = time.monotonic()
                self.version += 1
                return True
            except Exception as exc:  # noqa: BLE001 - 公告查询降级绝不阻断主信号引擎
                logger.warning("DividendContextIndex refresh failed: %s", type(exc).__name__)
                return False

    def _route_keys(
        self,
        symbol: str,
        *,
        buy_raw_symbol: str | None = None,
        sell_raw_symbol: str | None = None,
    ) -> set[str]:
        keys: set[str] = set()
        for raw in (symbol, buy_raw_symbol, sell_raw_symbol):
            if not raw:
                continue
            base = _normalize_dividend_base(raw)
            if base:
                keys.update(_expand_alias_keys(base, self._equiv_map))
        return keys

    def _intel_corp_notices(
        self,
        keys: set[str],
        *,
        now: datetime,
        post_ex_grace_hours: float | None = None,
    ) -> list[DividendNotice]:
        if self.event_intel is None:
            return []
        now_ms = int(now.timestamp() * 1000)
        effective_grace_h = (
            float(_EX_DATE_POST_GRACE_HOURS)
            if post_ex_grace_hours is None
            else max(0.0, float(post_ex_grace_hours))
        )
        extra_grace_ms = int(max(0.0, effective_grace_h - _EX_DATE_POST_GRACE_HOURS) * 3_600_000)
        query_now_ms = now_ms - extra_grace_ms if extra_grace_ms > 0 else now_ms

        if perf_event_intel_index_enabled() and hasattr(self.event_intel, "get_cached_dividend_indexes"):
            try:
                idx_pair = self.event_intel.get_cached_dividend_indexes()
            except Exception:  # noqa: BLE001
                return []
            if idx_pair is None:
                return []
            corp_idx, _ = idx_pair
            if not corp_idx:
                return []
            matched_entries: list[ParsedIntelCorpAction] = []
            if len(keys) == 1:
                only_k = next(iter(keys))
                matched_entries = list(corp_idx.get(only_k, ()))
            else:
                by_seq: dict[int, ParsedIntelCorpAction] = {}
                for k in keys:
                    for entry in corp_idx.get(k, ()):
                        by_seq.setdefault(entry.seq, entry)
                if by_seq:
                    matched_entries = [by_seq[s] for s in sorted(by_seq)]
            if not matched_entries:
                return []
            out_fast: list[DividendNotice] = []
            for entry in matched_entries:
                exp_ms = entry.expires_at_ms
                if exp_ms is not None and exp_ms <= query_now_ms:
                    continue
                notice = entry.to_notice(now)
                if exp_ms is not None:
                    if extra_grace_ms > 0:
                        if notice.ex_date is not None:
                            if not (notice.is_active(now, post_ex_grace_hours=post_ex_grace_hours) or exp_ms > now_ms):
                                continue
                        elif exp_ms + extra_grace_ms <= now_ms:
                            continue
                    elif exp_ms <= now_ms:
                        continue
                elif not notice.is_active(now, post_ex_grace_hours=post_ex_grace_hours):
                    continue
                out_fast.append(notice)
            return out_fast

        if not hasattr(self.event_intel, "get_active_corp_actions"):
            return []
        out: list[DividendNotice] = []
        try:
            items = self.event_intel.get_active_corp_actions(now_ms=query_now_ms)
        except Exception:  # noqa: BLE001
            return []
        for item in items or ():
            if not isinstance(item, dict):
                continue
            asset = _normalize_dividend_base(str(item.get("asset") or ""))
            if not asset:
                continue
            item_keys = _expand_alias_keys(asset, self._equiv_map)
            if not (item_keys & keys):
                continue
            venue = str(item.get("venue") or "event_intel").strip().lower() or "event_intel"
            title = str(item.get("title") or f"{asset} 派息/公司行动").strip()
            detail = str(item.get("detail") or "").strip()
            ex_date, ex_date_only = _parse_ex_date_utc(
                f"{title} {detail}",
                fallback_iso=str(item.get("ex_date_cst") or item.get("ex_date") or ""),
            )
            pub_ms = item.get("published_at_ms")
            if isinstance(pub_ms, (int, float)) and pub_ms > 0:
                pub_dt = datetime.fromtimestamp(float(pub_ms) / 1000.0, tz=UTC)
            else:
                pub_dt = now
            amount: float | None = None
            raw_amt = item.get("amount_per_share") or item.get("amount_text")
            if raw_amt not in (None, ""):
                try:
                    val = float(raw_amt)
                    if isfinite(val) and val > 0:
                        amount = val
                except (TypeError, ValueError):
                    pass
            if amount is None:
                amount = _parse_amount_per_share(f"{title} {detail}")
            notice = DividendNotice(
                exchange=venue,
                base_symbol=asset,
                title=title,
                published_at=pub_dt,
                ex_date=ex_date,
                ex_date_is_date_only=ex_date_only,
                amount_per_share=amount,
                source="event_intel",
                url=str(item.get("url") or ""),
                detail=detail,
            )
            # 若快照自身已给出未来 expires_at_ms 则尊重；扩窗查询（如埋伏池 72h）同步延长冷却窗
            exp_ms = item.get("expires_at_ms")
            if isinstance(exp_ms, (int, float)) and exp_ms > 0:
                if extra_grace_ms > 0:
                    if notice.ex_date is not None:
                        if not (notice.is_active(now, post_ex_grace_hours=post_ex_grace_hours) or exp_ms > now_ms):
                            continue
                    elif exp_ms + extra_grace_ms <= now_ms:
                        continue
                elif exp_ms <= now_ms:
                    continue
            elif not notice.is_active(now, post_ex_grace_hours=post_ex_grace_hours):
                continue
            out.append(notice)
        return out

    def _intel_param_events(self, keys: set[str], *, now: datetime) -> list[dict[str, Any]]:
        if self.event_intel is None:
            return []
        now_ms = int(now.timestamp() * 1000)

        if perf_event_intel_index_enabled() and hasattr(self.event_intel, "get_cached_dividend_indexes"):
            try:
                idx_pair = self.event_intel.get_cached_dividend_indexes()
            except Exception:  # noqa: BLE001
                return []
            if idx_pair is None:
                return []
            _, param_idx = idx_pair
            if not param_idx:
                return []
            cutoff_ms = now_ms - int(max(1.0, float(_PARAM_EVENT_LOOKBACK_HOURS)) * 3_600_000)
            entries: list[ParsedIntelParamEvent] = []
            if len(keys) == 1:
                only_k = next(iter(keys))
                entries = list(param_idx.get(only_k, ()))
            else:
                by_seq: dict[int, ParsedIntelParamEvent] = {}
                for k in keys:
                    for entry in param_idx.get(k, ()):
                        by_seq.setdefault(entry.seq, entry)
                if by_seq:
                    entries = [by_seq[s] for s in sorted(by_seq)]
            if not entries:
                return []
            matched_fast: list[dict[str, Any]] = []
            for entry in entries:
                if entry.expires_at_ms is not None and entry.expires_at_ms <= now_ms:
                    continue
                if entry.observed_ms is not None and entry.observed_ms < cutoff_ms:
                    continue
                matched_fast.append(entry.raw_item)
            return matched_fast

        if not hasattr(self.event_intel, "get_recent_funding_param_events"):
            return []
        try:
            items = self.event_intel.get_recent_funding_param_events(
                now_ms=now_ms,
                max_age_hours=_PARAM_EVENT_LOOKBACK_HOURS,
            )
        except Exception:  # noqa: BLE001
            return []
        matched: list[dict[str, Any]] = []
        for item in items or ():
            if not isinstance(item, dict):
                continue
            asset = _normalize_dividend_base(str(item.get("asset") or ""))
            if not asset:
                continue
            if not (_expand_alias_keys(asset, self._equiv_map) & keys):
                continue
            field_name = str(item.get("field") or "").strip().lower()
            if field_name and field_name not in _PREPRICE_PARAM_FIELDS:
                continue
            matched.append(item)
        return matched

    def match_symbol(
        self,
        symbol: str,
        *,
        buy_raw_symbol: str | None = None,
        sell_raw_symbol: str | None = None,
        now: datetime | None = None,
        post_ex_grace_hours: float | None = None,
    ) -> list[DividendNotice]:
        """跨所传染匹配：任一所命中有效派息窗口即返回去重后的公告列表。"""
        current = _as_utc(now) or datetime.now(UTC)
        keys = self._route_keys(
            symbol,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
        )
        if not keys:
            return []

        dedup: dict[tuple[str, str], DividendNotice] = {}
        for k in keys:
            for notice in self._by_symbol.get(k, ()):
                if not notice.is_active(current, post_ex_grace_hours=post_ex_grace_hours):
                    continue
                dkey = (notice.exchange, notice.title[:80].lower())
                prev = dedup.get(dkey)
                if prev is None or (notice.ex_date is not None and prev.ex_date is None):
                    dedup[dkey] = notice
        for notice in self._intel_corp_notices(keys, now=current, post_ex_grace_hours=post_ex_grace_hours):
            dkey = (notice.exchange, notice.title[:80].lower())
            prev = dedup.get(dkey)
            if prev is None:
                dedup[dkey] = notice
            elif (
                (notice.amount_per_share is not None and prev.amount_per_share is None)
                or (notice.ex_date is not None and prev.ex_date is None)
            ):
                dedup[dkey] = DividendNotice(
                    exchange=prev.exchange,
                    base_symbol=prev.base_symbol,
                    title=prev.title if len(prev.title) >= len(notice.title) else notice.title,
                    published_at=max(prev.published_at, notice.published_at),
                    ex_date=prev.ex_date or notice.ex_date,
                    ex_date_is_date_only=(prev.ex_date_is_date_only if prev.ex_date is not None else notice.ex_date_is_date_only),
                    amount_per_share=prev.amount_per_share or notice.amount_per_share,
                    source=prev.source,
                    url=prev.url or notice.url,
                    detail=prev.detail or notice.detail,
                )

        notices = list(dedup.values())
        notices.sort(
            key=lambda n: (
                0 if n.ex_date is not None else 1,
                n.ex_date.timestamp() if n.ex_date is not None else -n.published_at.timestamp(),
                n.exchange,
            )
        )
        return notices

    def evaluate_route(
        self,
        symbol: str,
        *,
        buy_exchange: str = "",
        buy_market_type: str = "future",
        buy_raw_symbol: str | None = None,
        buy_hl_dex: str | None = None,
        sell_exchange: str = "",
        sell_market_type: str = "future",
        sell_raw_symbol: str | None = None,
        sell_hl_dex: str | None = None,
        buy_premium_pct: float | None = None,
        sell_premium_pct: float | None = None,
        buy_funding_rate_pct: float | None = None,
        sell_funding_rate_pct: float | None = None,
        buy_funding_interval_hours: float | int | None = None,
        sell_funding_interval_hours: float | int | None = None,
        open_spread_pct: float | None = None,
        ref_price: float | None = None,
        ref_price_multiplier: float = 1.0,
        now: datetime | None = None,
        post_ex_grace_hours: float | None = None,
    ) -> DividendGuardResult:
        """统一评估层 ①（实锤跨所派息公告）与层 ②（无公告疑似派息抢跑）。"""
        current = _as_utc(now) or datetime.now(UTC)
        keys = self._route_keys(
            symbol,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
        )
        if not keys:
            return DividendGuardResult(triggered=False)

        notices = self.match_symbol(
            symbol,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
            now=current,
            post_ex_grace_hours=post_ex_grace_hours,
        )
        param_events = self._intel_param_events(keys, now=current)
        leg_comp = build_leg_compensation_comparison(
            buy_exchange=buy_exchange,
            buy_market_type=buy_market_type,
            buy_hl_dex=buy_hl_dex,
            sell_exchange=sell_exchange,
            sell_market_type=sell_market_type,
            sell_hl_dex=sell_hl_dex,
        )

        # 层 ①：实锤派息公告 / Event-Intel 公司行动（跨所传染，任一所命中即触发）
        if notices:
            top = notices[0]
            venues_zh = "、".join(dict.fromkeys(_exchange_label(n.exchange) for n in notices))
            ex_date_str = top.ex_date.date().isoformat() if top.ex_date is not None else "待定(公告+7d)"
            amount = next((n.amount_per_share for n in notices if n.amount_per_share is not None), None)
            est_yield: float | None = None
            net_after_div: float | None = None
            if amount is not None and ref_price is not None and isfinite(ref_price) and ref_price > 0:
                norm_mult = float(ref_price_multiplier) if (isfinite(ref_price_multiplier) and ref_price_multiplier > 0) else 1.0
                if norm_mult == 1.0:
                    m_pref = _MULTIPLIER_PREFIX_VAL_RE.match(str(sell_raw_symbol or buy_raw_symbol or symbol or "").strip().upper())
                    if m_pref:
                        norm_mult = float(m_pref.group(1))
                unit_ref_price = float(ref_price) / norm_mult
                est_yield = amount / unit_ref_price * 100.0 if unit_ref_price > 0 else None
                if est_yield is not None and open_spread_pct is not None and isfinite(open_spread_pct):
                    net_after_div = open_spread_pct - est_yield

            summary_parts = [f"{venues_zh} 发布派息/公司行动公告（除息 {ex_date_str}）"]
            if est_yield is not None:
                yield_part = f"估算派息率 {est_yield:.2f}%"
                if net_after_div is not None:
                    yield_part += f"，扣息后净价差 {net_after_div:+.2f}%"
                summary_parts.append(yield_part)
            summary_parts.append(leg_comp["impact"])
            return DividendGuardResult(
                triggered=True,
                code=DIVIDEND_FLAG_CODE,
                label="派息窗口",
                severity="warning",
                summary="；".join(summary_parts),
                notices=tuple(notices),
                leg_comparison=leg_comp,
                estimated_yield_pct=est_yield,
                net_spread_after_dividend_pct=net_after_div,
                param_events=tuple(param_events),
            )

        # 层 ②：无公告疑似派息抢跑（仅限 TradFi 股票/ETF，绝不误伤常规加密币与纯大宗/FX）
        if not _is_tradfi_equity_or_etf(
            symbol,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
            buy_hl_dex=buy_hl_dex,
            sell_hl_dex=sell_hl_dex,
            equiv_map=self._equiv_map,
        ):
            return DividendGuardResult(triggered=False)

        buy_non_comp = _is_non_compensating_leg(buy_exchange, market_type=buy_market_type, hl_dex=buy_hl_dex)
        sell_non_comp = _is_non_compensating_leg(sell_exchange, market_type=sell_market_type, hl_dex=sell_hl_dex)
        if not (buy_non_comp or sell_non_comp):
            return DividendGuardResult(triggered=False)

        non_comp_candidates: list[tuple[str, float, float | None, float | int | None]] = []
        if buy_non_comp and buy_premium_pct is not None and isfinite(buy_premium_pct):
            non_comp_candidates.append(
                (leg_comp["buy_venue_label"], float(buy_premium_pct), buy_funding_rate_pct, buy_funding_interval_hours)
            )
        if sell_non_comp and sell_premium_pct is not None and isfinite(sell_premium_pct):
            non_comp_candidates.append(
                (leg_comp["sell_venue_label"], float(sell_premium_pct), sell_funding_rate_pct, sell_funding_interval_hours)
            )
        if not non_comp_candidates:
            return DividendGuardResult(triggered=False)

        nc_label, nc_prem = min(non_comp_candidates, key=lambda x: x[1])[:2]
        if nc_prem > _PREPRICE_NON_COMP_PREM_MAX_PCT:
            return DividendGuardResult(triggered=False)

        # 计算跨所溢价劈叉（要求另一腿也有真实溢价读数）
        if buy_premium_pct is None or sell_premium_pct is None:
            return DividendGuardResult(triggered=False)
        if not (isfinite(buy_premium_pct) and isfinite(sell_premium_pct)):
            return DividendGuardResult(triggered=False)
        prem_gap = abs(float(sell_premium_pct) - float(buy_premium_pct))
        if prem_gap < _PREPRICE_PREM_GAP_MIN_PCT:
            return DividendGuardResult(triggered=False)

        # 条件 ②：资费打顶 或 Event-Intel 近 48h 调参异动
        rate_hit_parts: list[str] = []
        if _is_funding_capped_negative(buy_funding_rate_pct, buy_funding_interval_hours):
            rate_hit_parts.append(f"{leg_comp['buy_venue_label']} 费率 {buy_funding_rate_pct:+.2f}%/{int(round(float(buy_funding_interval_hours or 8)))}h")
        if _is_funding_capped_negative(sell_funding_rate_pct, sell_funding_interval_hours):
            rate_hit_parts.append(f"{leg_comp['sell_venue_label']} 费率 {sell_funding_rate_pct:+.2f}%/{int(round(float(sell_funding_interval_hours or 8)))}h")
        has_param_hit = bool(param_events)
        if not rate_hit_parts and not has_param_hit:
            return DividendGuardResult(triggered=False)

        evidence_reasons = [f"不补息腿 {nc_label} 深贴水 {nc_prem:+.2f}%", f"跨所溢价劈叉 {prem_gap:.2f}%"]
        if rate_hit_parts:
            evidence_reasons.append(f"资费打顶（{' / '.join(rate_hit_parts)}）")
        if has_param_hit:
            p_desc = "、".join(
                f"{_exchange_label(str(p.get('venue') or ''))} 改 {p.get('field')}"
                for p in param_events[:3]
            )
            evidence_reasons.append(f"48h 调参（{p_desc}）")
        evidence = {
            "non_comp_venue": nc_label,
            "non_comp_premium_pct": round(nc_prem, 4),
            "premium_gap_pct": round(prem_gap, 4),
            "funding_capped_hits": rate_hit_parts,
            "param_event_count": len(param_events),
        }
        return DividendGuardResult(
            triggered=True,
            code=DIVIDEND_PREPRICE_FLAG_CODE,
            label="疑似派息抢跑",
            severity="warning",
            summary=f"{'，'.join(evidence_reasons)}；{leg_comp['impact']}",
            leg_comparison=leg_comp,
            suspect_evidence=evidence,
            param_events=tuple(param_events),
        )

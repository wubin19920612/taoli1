from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from html import unescape
from inspect import isawaitable
from urllib.parse import quote_plus

import httpx

from app.db.repositories import AnnouncementRepository, SettingsRepository
from app.exchanges.bitget import KNOWN_RTOKEN_SPOT_SYMBOLS
from app.models.announcement import (
    AnnouncementAssetResearch,
    AnnouncementEventScheduleItem,
    AnnouncementKind,
    AnnouncementSettings,
    ExchangeAnnouncement,
)
from app.runtime.supervisor import beat
from app.services.announcement_localization import AnnouncementLocalizationService
from app.services.announcement_polling import run_announcement_sources
from app.services.announcement_public_pages import TelegramChannelParser
from app.services.announcement_relevance import is_arbitrage_relevant_announcement
from app.services.delisting_context import extract_hyperliquid_delisting_info
from app.services.dividend_context import (
    extract_corp_action_symbols,
    is_dividend_or_corp_action_text,
)

AlertSender = Callable[[str], None | Awaitable[None]]
SettingsLoader = Callable[[], Awaitable[AnnouncementSettings]]
AssetResearcher = Callable[[ExchangeAnnouncement], Awaitable[list[AnnouncementAssetResearch]]]
logger = logging.getLogger(__name__)

GATE_DIRECT_BACKOFF_SECONDS = 300
GATE_FETCH_BUDGET_SECONDS = 17.0

ANNOUNCEMENT_EXCHANGES = (
    "binance", "okx", "bybit", "gate", "bitget", "hyperliquid",
    "upbit", "bithumb", "mexc", "aster",
)
ANNOUNCEMENT_EXCHANGE_OPTIONS = [
    {"label": "Binance", "value": "binance"},
    {"label": "OKX", "value": "okx"},
    {"label": "Bybit", "value": "bybit"},
    {"label": "Gate", "value": "gate"},
    {"label": "Bitget", "value": "bitget"},
    {"label": "Hyperliquid", "value": "hyperliquid"},
    {"label": "Upbit", "value": "upbit"},
    {"label": "Bithumb", "value": "bithumb"},
    {"label": "MEXC", "value": "mexc"},
    {"label": "Aster", "value": "aster"},
]

LAUNCHPOOL_KEYWORDS = (
    "launchpool",
    "launch pool",
    "launch_pool",
    "launchhub",
    "launch hub",
    "poolx",
)
LISTING_KEYWORDS = (
    "list ",
    "lists ",
    "listed ",
    "listing",
    "launch",
    "launches",
    "adds ",
    "add ",
    "will support",
    "support new",
    "new listing",
    "initial listing",
    "will launch",
    "will add",
    "add support",
    "adds support",
    "trading will commence",
    "trading will open",
    "open trading",
    "to open trading",
    "will open trading",
    "opens for trading",
    "available for trading",
    "new trading support",
    "new market support",
    "market addition",
    "上线",
    "上線",
    "正式上线",
    "正式上線",
    "开启",
    "開啟",
    "新增交易支持",
    "新增交易支援",
    "新增市场支持",
    "新增市場支持",
    "[新增市场]",
    "[新增市場]",
    "【新增市场】",
    "【新增市場】",
)
DELISTING_KEYWORDS = (
    "delist",
    "delisting",
    "remove ",
    "removal",
    "suspend trading",
    "cease trading",
    "termination of trading support",
    "trading support termination",
    "trading support to end",
    "下线",
    "下線",
    "下架",
    "暂停交易",
    "暫停交易",
    "终止交易支持",
    "終止交易支持",
    "终止交易支援",
    "終止交易支援",
    "结束交易支持",
    "結束交易支持",
    "结束交易支援",
    "結束交易支援",
)
# 匹配韩所（Upbit/Bithumb）带币种插词的终止交易支持标题，如：
# "Notice of Termination of Civic (CVC) Trading Support" / "Trading support for AHT and CVC has ended."
_TRADING_SUPPORT_DELISTING_RE = re.compile(
    r"(?:"
    r"\b(?:termination|end|ending|discontinuation|cessation)\s+of\s+[^.;!?\n]{0,60}?\b(?:trading|market)\s+support\b"
    r"|\b(?:trading|market)\s+support\b[^.;!?\n]{0,80}?\b(?:has\s+ended|will\s+end|to\s+end|termination)\b"
    r"|终[止结][^。；！？\n]{0,12}交易支[持援]"
    r"|終[止結][^。；！？\n]{0,12}交易支[持援]"
    r"|结束[^。；！？\n]{0,12}交易支[持援]"
    r"|結束[^。；！？\n]{0,12}交易支[持援]"
    r")"
)
_TRADING_SUPPORT_DELISTING_EXCLUDE_RE = re.compile(
    r"\b(?:caution|warning|suspension|suspended|maintenance|event|fee|fees|resum\w*|reopen\w*)\b"
)
# 避免无分词子串把「更新交易支持」「重新交易支持」误判为上币
_NEW_TRADING_SUPPORT_ZH_RE = re.compile(r"(?<![更重])新交易支[持援]")
_MARKET_SUPPORT_LISTING_RE = re.compile(
    r"^(?:\[[^\]]+\]\s*)?(?:notice\s+(?:of|on)\s+)?(?:new\s+)?market\s+support\s+for\b"
)
_MARKET_SUPPORT_LISTING_EXCLUDE_RE = re.compile(
    r"(?:\b(?:suspend\w*|suspension|resum\w*|reopen\w*|postpon\w*|delay\w*|cancel\w*|change\w*|updat\w*|event|airdrop|discontinu\w*|cessation|end\s+of|termination)\b|暂停|暫停|恢复|恢復|延期|取消|活动|活動|变更|變更|更新)"
)

MARKET_TYPE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("spot", ("spot", "现货", "現貨", "币币", "幣幣")),
    ("futures", ("futures", "perpetual", "usdⓈ-margined", "usdt perpetual", "contract", "永续", "永續", "合约", "合約", "x-perp", "x-合约", "x-合約")),
    ("stock perpetual", ("股票永续", "股票永續", "stock perpetual")),
    ("margin", (" margin", "margin trading", "cross margin", "isolated margin", "杠杆", "槓桿")),
    ("convert", ("convert",)),
    ("pre-market", ("pre-market", "premarket")),
    ("options", ("options",)),
    ("alpha", ("alpha",)),
    ("airdrop", ("airdrop", "hodler")),
)

MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

EVENT_TIME_CONTEXT_KEYWORDS = (
    "trading will start",
    "trading will open",
    "trading starts",
    "start trading",
    "starts trading",
    "will start",
    "will open",
    "spot trading at",
    "trading at",
    "open trading",
    "opens trading",
    "trading opens",
    "will be enabled",
    "enabled from",
    "will list",
    "to list",
    "will launch",
    "launch at",
    "launch on",
    "listed at",
    "listed on",
    "delist",
    "delisting",
    "remove",
    "cease trading",
    "suspend trading",
    "上线",
    "上線",
    "正式上线",
    "正式上線",
    "开启",
    "開啟",
    "下线",
    "下線",
    "下架",
)
NON_EVENT_TIME_CONTEXT_KEYWORDS = (
    "subscription period",
    "airdrop",
    "snapshot",
    "reward",
    "campaign",
    "eligibility",
    "deposit",
    "withdrawal",
    "redemption",
    "promotion",
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_datetime_ms(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000, tz=UTC)
    except (TypeError, ValueError, OSError):
        return None


def _parse_datetime_seconds(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=UTC)
    except (TypeError, ValueError, OSError):
        return None


def _parse_datetime_any(value: object) -> datetime | None:
    parsed = _parse_datetime_ms(value)
    if parsed is not None:
        return parsed
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            candidate = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return extract_event_time(text)
        if candidate.tzinfo is None:
            return candidate.replace(tzinfo=UTC)
        return candidate.astimezone(UTC)
    return None


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    return unescape(str(value)).replace("\xa0", " ").strip()


def _category_text(value: object, fallback: str) -> str:
    if isinstance(value, dict):
        for key in ("title", "name", "key", "value"):
            text = _clean_text(value.get(key))
            if text:
                return text
        return fallback
    return _clean_text(value) or fallback


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _strip_html(value: object) -> str:
    return re.sub(r"\s+", " ", _clean_text(re.sub(r"<[^>]+>", " ", str(value)))).strip()


def _flatten_json_text(value: object) -> str:
    fragments: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            text = node.get("text")
            if isinstance(text, str):
                fragments.append(_clean_text(text))
            for child in node.get("child", []) if isinstance(node.get("child"), list) else []:
                walk(child)
            return
        if isinstance(node, list):
            for child in node:
                walk(child)

    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return _clean_text(re.sub(r"<[^>]+>", " ", value))
        walk(parsed)
    else:
        walk(value)
    return re.sub(r"\s+", " ", " ".join(item for item in fragments if item)).strip()


def _json_objects_from_text(text: str) -> list[object]:
    objects: list[object] = []
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", text):
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
        except ValueError:
            continue
        objects.append(value)
    return objects


def _json_object_after_key(text: str, key: str) -> dict[str, object] | None:
    marker = f'"{key}"'
    index = text.find(marker)
    if index < 0:
        return None
    brace_index = text.find("{", index + len(marker))
    if brace_index < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text[brace_index:])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _find_article_dicts(value: object) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            title = node.get("title") or node.get("annTitle") or node.get("name")
            article_id = node.get("id") or node.get("article_id") or node.get("annId")
            url = node.get("url") or node.get("link") or node.get("href") or node.get("articleUrl") or node.get("annUrl")
            if isinstance(title, str) and (article_id is not None or isinstance(url, str)):
                rows.append(node)
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(value)
    return rows


def _contains_keyword(text: str, keywords: tuple[str, ...]) -> bool:
    normalized_text = re.sub(r"\s+", " ", text.strip().lower())
    normalized = f" {normalized_text} "
    return any(keyword in normalized for keyword in keywords)


def _is_trading_support_delisting(normalized_title: str) -> bool:
    for match in _TRADING_SUPPORT_DELISTING_RE.finditer(normalized_title):
        if _TRADING_SUPPORT_DELISTING_EXCLUDE_RE.search(match.group(0)) is None:
            return True
    return False


def classify_announcement(title: str, category: str | None = None) -> AnnouncementKind:
    category_value = (category or "").lower()
    title_value = title.lower()
    normalized_title = re.sub(r"\s+", " ", title_value.strip())
    if _contains_keyword(category_value, LAUNCHPOOL_KEYWORDS) or _contains_keyword(
        title_value, LAUNCHPOOL_KEYWORDS
    ):
        return AnnouncementKind.LAUNCHPOOL
    if (
        "delist" in category_value
        or _contains_keyword(title_value, DELISTING_KEYWORDS)
        or _is_trading_support_delisting(normalized_title)
    ):
        return AnnouncementKind.DELISTING
    if (
        "listing" in category_value
        or "new_crypto" in category_value
        or "coin_listings" in category_value
        or "newcrytolistings" in category_value
        or "newspotlistings" in category_value
        or "newfutureslistings" in category_value
        or "newconvertlistings" in category_value
        or _contains_keyword(title_value, LISTING_KEYWORDS)
        or _NEW_TRADING_SUPPORT_ZH_RE.search(normalized_title) is not None
        or (
            _MARKET_SUPPORT_LISTING_RE.search(normalized_title) is not None
            and _MARKET_SUPPORT_LISTING_EXCLUDE_RE.search(normalized_title) is None
        )
    ):
        return AnnouncementKind.LISTING
    return AnnouncementKind.OTHER


def _article_url(base_url: str, url: str, fallback_id: str) -> str:
    if url.startswith("http://") or url.startswith("https://"):
        return url
    if url.startswith("/"):
        return f"{base_url.rstrip('/')}{url}"
    if url:
        return f"{base_url.rstrip('/')}/{url}"
    return f"{base_url.rstrip('/')}/{fallback_id}"


def _normalize_symbol(symbol: str) -> str:
    return symbol.strip().upper().replace(" ", "")


def _symbols_from_parentheses(title: str) -> list[str]:
    symbols: list[str] = []
    stop_words = {"UTC"}
    for value in re.findall(r"\(([A-Z0-9]{2,15})\)", title):
        symbol = _normalize_symbol(value)
        if symbol in stop_words:
            continue
        symbols.append(symbol)
    return symbols


def _symbols_from_uppercase_tokens(title: str) -> list[str]:
    stop_words = {
        "A",
        "I",
        "ADD",
        "ALPHA",
        "API",
        "BINANCE",
        "BNB",
        "BITGET",
        "BYBIT",
        "CONTRACT",
        "CONVERT",
        "COIN",
        "CROSS",
        "CFD",
        "DELIST",
        "DELISTING",
        "ETF",
        "EUR",
        "FDUSD",
        "FUTURES",
        "GATE",
        "HYPERLIQUID",
        "INITIAL",
        "IPO",
        "LAUNCH",
        "LAUNCHHUB",
        "LAUNCHPOOL",
        "LIST",
        "LISTING",
        "M",
        "MARGIN",
        "NEW",
        "NFT",
        "OFFICIAL",
        "OKX",
        "PERPETUAL",
        "POOLX",
        "REMOVE",
        "SPOT",
        "THE",
        "TO",
        "TRADING",
        "TRY",
        "USD",
        "USDC",
        "USDT",
        "UTC",
        "U",
        "S",
        "VIP",
        "WILL",
        "X",
    }
    symbols: list[str] = []
    for value in re.findall(r"\b[A-Z][A-Z0-9]{0,14}(?:/[A-Z0-9]{1,12})?\b", title):
        symbol = _normalize_symbol(value)
        if symbol in stop_words:
            continue
        symbols.append(symbol)
    return symbols


def _symbols_from_okx_contract_title(title: str) -> list[str]:
    match = re.search(r"关于\s+(.+?)\s+(?:股票)?(?:X-)?(?:永续)?合[约約]", title, re.I)
    if match is None:
        match = re.search(r"關於\s+(.+?)\s+(?:股票)?(?:X-)?(?:永續)?合[約约]", title, re.I)
    if match is None:
        return []
    symbols: list[str] = []
    for value in re.split(r"[、,，\s]+", match.group(1)):
        symbol = _normalize_symbol(value)
        if 1 <= len(symbol) <= 20 and re.fullmatch(r"[A-Z0-9]+(?:USDT)?", symbol):
            symbols.append(symbol)
    return symbols


def infer_symbols(title: str) -> list[str]:
    if is_dividend_or_corp_action_text(title):
        corp_syms = extract_corp_action_symbols(title)
        if corp_syms:
            return corp_syms
    parenthetical_symbols = _symbols_from_parentheses(title)
    normalized: list[str] = []
    for symbol in [
        *_symbols_from_okx_contract_title(title),
        *parenthetical_symbols,
        *_symbols_from_uppercase_tokens(title),
    ]:
        if symbol.endswith("USDT") and len(symbol) > 4:
            normalized.append(symbol)
        elif "/" in symbol or 1 <= len(symbol) <= 12:
            normalized.append(symbol)
    seen: set[str] = set()
    result: list[str] = []
    for symbol in normalized:
        if symbol in seen:
            continue
        seen.add(symbol)
        result.append(symbol)
    pair_bases = {symbol[:-4] for symbol in result if symbol.endswith("USDT") and len(symbol) > 4}
    pair_bases.update(symbol.split("/", 1)[0] for symbol in result if "/" in symbol)
    filtered = [symbol for symbol in result if symbol not in pair_bases]
    if parenthetical_symbols:
        parenthetical_set = set(parenthetical_symbols)
        filtered = [
            symbol
            for symbol in filtered
            if symbol in parenthetical_set or "/" in symbol or len(symbol) > 2
        ]
    return filtered


def infer_symbols_from_content(text: str) -> list[str]:
    candidates: list[str] = []
    quote_assets = "USDT|USDC|USD1|FDUSD|USD|BTC|ETH|BNB|TRY|EUR|U"
    for value in re.findall(rf"\b[A-Z0-9]{{1,20}}/(?:{quote_assets})\b", text):
        candidates.append(_normalize_symbol(value))
    for value in re.findall(r"\b[A-Z0-9]{2,20}USDT\b", text):
        candidates.append(_normalize_symbol(value))
    for value in re.findall(r"\b[A-Z0-9]{2,20}USD\b", text):
        candidates.append(_normalize_symbol(value))
    if any(
        marker in text.lower()
        for marker in ("bstock", "tokenized security", "tokenized securities", "collateral asset")
    ):
        # Binance bStocks collateral announcements list the underlying companies as
        # `Company Name (TICKER)` in the article body, without a trading-pair suffix.
        for value in re.findall(r"\(([A-Z][A-Z0-9]{1,14})\)", text):
            symbol = _normalize_symbol(value)
            if symbol not in {"UTC", "ADGM"}:
                candidates.append(symbol)

    seen: set[str] = set()
    result: list[str] = []
    for symbol in candidates:
        if symbol in seen:
            continue
        seen.add(symbol)
        result.append(symbol)
    pair_bases = {symbol[:-4] for symbol in result if symbol.endswith("USDT") and len(symbol) > 4}
    pair_bases.update(symbol.split("/", 1)[0] for symbol in result if "/" in symbol)
    return [symbol for symbol in result if symbol not in pair_bases]


def _should_prefer_content_symbols(title: str) -> bool:
    normalized = title.lower()
    return any(
        token in normalized
        for token in (
            "multiple",
            "trading pair",
            "trading pairs",
            "including",
            "new trading pairs",
        )
    )


def infer_market_type(title: str, category: str | None = None) -> str | None:
    def matched_labels(text: str) -> list[str]:
        normalized = text.lower()
        return [
            label
            for label, patterns in MARKET_TYPE_PATTERNS
            if any(pattern in normalized for pattern in patterns)
        ]

    matched = matched_labels(title) or matched_labels(category or "")
    if not matched and "will list" in title.lower():
        return "spot"
    if not matched:
        return None
    primary = []
    for label in ("spot", "futures", "stock perpetual", "margin", "convert", "pre-market", "options", "alpha", "airdrop"):
        if label in matched:
            primary.append(label)
    if "spot" in primary and "margin" in primary:
        primary = ["spot margin", *[label for label in primary if label not in {"spot", "margin"}]]
    return "/".join(primary[:3])


def _datetime_from_parts(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime | None:
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC)
    except ValueError:
        return None


def _apply_timezone_hint(value: datetime, context: str) -> datetime:
    normalized = context.lower().replace(" ", "")
    if "utc+8" in normalized or "utc8" in normalized or "北京时间" in context or "香港时间" in context:
        return value - timedelta(hours=8)
    return value


DATETIME_PATTERNS = (
    re.compile(
        r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})[ T,]+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:\(UTC\)|UTC)?",
        re.I,
    ),
    re.compile(
        r"\b([A-Z][a-z]+)\s+(\d{1,2}),?\s+(20\d{2})[, ]+(?:at\s+)?(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:\(UTC\)|UTC)?",
        re.I,
    ),
    re.compile(
        r"\b(\d{1,2})\s+([A-Z][a-z]+)\s+(20\d{2})[, ]+(?:at\s+)?(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:\(UTC\)|UTC)?",
        re.I,
    ),
    re.compile(
        r"\b(?:at|from)\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:\(UTC\)|UTC)?\s+on\s+([A-Z][a-z]+)\s+(\d{1,2}),?\s+(20\d{2})",
        re.I,
    ),
    re.compile(
        r"\b(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(?:上午|下午)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:\(UTC\s*\+?\s*8\)|UTC\s*\+?\s*8|北京时间|香港时间)?",
        re.I,
    ),
)


def _datetime_candidates(text: str) -> list[tuple[int, int, datetime, str]]:
    normalized = _clean_text(re.sub(r"\s+", " ", text))
    candidates: list[tuple[int, int, datetime, str]] = []
    for pattern in DATETIME_PATTERNS:
        for match in pattern.finditer(normalized):
            values = match.groups(default="0")
            parsed: datetime | None = None
            matched_text = match.group(0)
            if values[0].isdigit() and len(values[0]) == 4:
                year, month, day = int(values[0]), int(values[1]), int(values[2])
                hour, minute, second = int(values[3]), int(values[4]), int(values[5])
                parsed = _datetime_from_parts(year, month, day, hour, minute, second)
            elif values[0].lower() in MONTHS:
                month = MONTHS[values[0].lower()]
                day, year = int(values[1]), int(values[2])
                hour, minute, second = int(values[3]), int(values[4]), int(values[5])
                parsed = _datetime_from_parts(year, month, day, hour, minute, second)
            elif values[1].lower() in MONTHS:
                day = int(values[0])
                month = MONTHS[values[1].lower()]
                year = int(values[2])
                hour, minute, second = int(values[3]), int(values[4]), int(values[5])
                parsed = _datetime_from_parts(year, month, day, hour, minute, second)
            elif values[3].lower() in MONTHS:
                hour, minute, second = int(values[0]), int(values[1]), int(values[2])
                month = MONTHS[values[3].lower()]
                day, year = int(values[4]), int(values[5])
                parsed = _datetime_from_parts(year, month, day, hour, minute, second)
            if parsed is not None:
                candidates.append((match.start(), match.end(), _apply_timezone_hint(parsed, matched_text), matched_text))
    return sorted(candidates, key=lambda item: item[0])


def extract_event_time(text: str) -> datetime | None:
    normalized = _clean_text(re.sub(r"\s+", " ", text))
    candidates = _datetime_candidates(normalized)
    if not candidates:
        return None

    scored: list[tuple[int, int, datetime]] = []
    for index, (start, end, parsed, matched_text) in enumerate(candidates):
        context = normalized[max(0, start - 120) : min(len(normalized), end + 120)].lower()
        score = sum(3 for keyword in EVENT_TIME_CONTEXT_KEYWORDS if keyword in context)
        score -= sum(2 for keyword in NON_EVENT_TIME_CONTEXT_KEYWORDS if keyword in context)
        matched_normalized = matched_text.lower().replace(" ", "")
        if "utc+8" in matched_normalized or "utc8" in matched_normalized or "北京时间" in matched_text or "香港时间" in matched_text:
            score += 1
        scored.append((score, -index, parsed))
    best_score, _, best = max(scored, key=lambda item: (item[0], item[1]))
    return best if best_score > 0 else None


def _schedule_alias_groups(symbol: str) -> tuple[list[str], list[str]]:
    normalized = _normalize_symbol(symbol)
    if not normalized:
        return [], []
    specific: list[str] = []
    plain: list[str] = [normalized]
    if "/" in normalized:
        base, quote = normalized.split("/", 1)
        specific.extend([normalized, f"{base}/USDⓈ", f"{base}/{quote}", f"{base} {quote}", f"{base}{quote}"])
        if quote == "USD":
            specific.extend([f"{base}/USDT", f"{base} USDT", f"{base}USDT"])
    else:
        quote_assets = ("USDT", "USDC", "USD", "USDⓈ", "USD1")
        for quote in quote_assets:
            specific.extend([f"{normalized}/{quote}", f"{normalized} {quote}", f"{normalized}{quote}"])
    if len(normalized) <= 1:
        plain = []
    seen: set[str] = set()
    unique_specific = []
    for alias in specific:
        if alias and alias not in seen:
            seen.add(alias)
            unique_specific.append(alias)
    return unique_specific, plain


def _schedule_context_has_time_cue(context: str) -> bool:
    normalized = context.lower()
    return (
        any(
            token in normalized
            for token in (
                "trading will open",
                "trading opens",
                "will open",
                "will start",
                "trading at",
                "enabled from",
                "open at",
                "start at",
            )
        )
        or ("trading" in normalized and any(token in normalized for token in ("open", "start", "enabled")))
        or "开盘时间" in context
        or "交易开盘" in context
        or "正式上线" in context
        or "上线时间" in context
    )


_NON_ASCII_RUN = re.compile(r"[^\x00-\x7f]+")


def _alias_may_match(alias: str, folded_text: str) -> bool:
    # re.I maps each char to one char, so every ASCII run of the alias must
    # appear casefolded in the text; non-ASCII chars (e.g. USDⓈ) stay with the regex.
    return all(run.casefold() in folded_text for run in _NON_ASCII_RUN.split(alias) if run)


@lru_cache(maxsize=1024)
def _alias_pattern(alias: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Z0-9]){re.escape(alias)}(?![A-Z0-9])", re.I)


def extract_event_schedule(text: str, symbols: list[str]) -> list[AnnouncementEventScheduleItem]:
    normalized = _clean_text(re.sub(r"\s+", " ", text))
    if not normalized or not symbols:
        return []

    folded = normalized.casefold()
    # re.I also equates ASCII I with İ/ı, which casefold does not; keep the
    # original regex path for such text.
    can_prefilter = "İ" not in normalized and "ı" not in normalized
    schedule_by_symbol: dict[str, AnnouncementEventScheduleItem] = {}
    symbol_order = {_normalize_symbol(symbol): index for index, symbol in enumerate(symbols)}
    for symbol in symbols:
        schedule_symbol = _normalize_symbol(symbol)
        if not schedule_symbol:
            continue
        specific_aliases, plain_aliases = _schedule_alias_groups(schedule_symbol)
        for aliases in (specific_aliases, plain_aliases):
            found = False
            for alias in aliases:
                # Without boundaries, casefold containment (including ſ/K) is
                # a superset of re.I matches on this path; the regex still decides.
                if can_prefilter and not _alias_may_match(alias, folded):
                    continue
                for match in _alias_pattern(alias).finditer(normalized):
                    window = normalized[match.start() : min(len(normalized), match.start() + 240)]
                    if not _schedule_context_has_time_cue(window):
                        continue
                    candidates = _datetime_candidates(window)
                    if not candidates:
                        continue
                    alias_end = match.end() - match.start()
                    after_alias = [candidate for candidate in candidates if candidate[0] >= alias_end - 2]
                    _, _, event_time, _ = min(after_alias or candidates, key=lambda item: (abs(item[0] - alias_end), item[0]))
                    schedule_by_symbol[schedule_symbol] = AnnouncementEventScheduleItem(
                        symbol=schedule_symbol,
                        event_time=event_time,
                    )
                    found = True
                    break
                if found:
                    break
            if found:
                break

    return sorted(
        schedule_by_symbol.values(),
        key=lambda item: (symbol_order.get(item.symbol, len(symbol_order)), item.event_time),
    )


LISTING_STAGE_CUES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("充币开放", re.compile(
        r"(?:\bdeposits?\s*(?:for\s+[A-Z0-9/]+\s*)?(?:will\s+)?(?:open|start)\b|"
        r"\bdeposit\s*(?:open|start)\s*(?:time)?\b|充币\s*(?:开放|开启|时间)|开放\s*充币)", re.I,
    )),
    ("提币开放", re.compile(
        r"(?:\bwithdrawals?\s*(?:will\s+)?(?:open|start|opens)\b|"
        r"\bwithdrawals?\s*:\s*opens?\b|\bwithdrawals?\s*(?:open|start)\s*time\b|"
        r"提币\s*(?:开放|开启|时间)|开放\s*提币)", re.I,
    )),
    ("提前挂单", re.compile(
        r"(?:\bpre-open(?:ing)?\s*(?:period|session)?\s*(?:will\s+)?(?:start|begin|commence|open|opens|from)\b|"
        r"提前挂单\s*(?:时间|开始|开放))", re.I,
    )),
    ("交易开盘", re.compile(
        r"(?:\b(?:spot|futures|perpetual|margin)?\s*trading\s*(?:will\s+)?(?:open|start|commence|opens|starts)\b|"
        r"\btrading\s*:\s*opens?\b|\b(?:spot\s*)?trading\s*(?:start|open)\s*time\b|"
        r"\b(?:will\s+)?open\s+trading\b|\btrading\s+will\s+be\s+enabled\b|"
        r"\b(?:will\s+)?(?:start|begin|commence)\s+trading\b|"
        r"(?:现货|合约|永续)?交易\s*(?:开盘|开始|时间)|\btrading\s+pairs?\s+will\s+be\s+available\b)", re.I,
    )),
)


def extract_listing_stages(
    text: str, symbol: str, market_type: str | None,
) -> list[AnnouncementEventScheduleItem]:
    normalized = _clean_text(re.sub(r"\s+", " ", text))
    if not normalized or not symbol:
        return []
    stages: list[AnnouncementEventScheduleItem] = []
    previous_end = 0
    for start, end, event_time, matched_text in _datetime_candidates(normalized):
        prefix = normalized[max(previous_end, start - 135) : start]
        previous_end = end
        cues = [
            (match.end(), label)
            for label, pattern in LISTING_STAGE_CUES
            for match in pattern.finditer(prefix)
            if len(prefix) - match.end() <= 55
        ]
        if not cues:
            continue
        label = max(cues, key=lambda cue: cue[0])[1]
        note = label
        if label == "提前挂单":
            suffix = normalized[end : end + 65]
            uses_utc_plus_8 = "utc+8" in (matched_text + suffix).lower().replace(" ", "")
            if "utc+8" not in matched_text.lower().replace(" ", "") and uses_utc_plus_8:
                event_time = _apply_timezone_hint(event_time, "UTC+8")
            end_match = re.search(r"(?:\bto\b|至)\s*(\d{1,2}):(\d{2})", suffix, re.I)
            if end_match:
                start_clock = event_time + timedelta(hours=8) if uses_utc_plus_8 else event_time
                end_clock = _datetime_from_parts(
                    start_clock.year, start_clock.month, start_clock.day,
                    int(end_match[1]), int(end_match[2]),
                )
                if end_clock:
                    if end_clock <= start_clock:
                        end_clock += timedelta(days=1)
                    display_end = end_clock if uses_utc_plus_8 else end_clock + timedelta(hours=8)
                    note = f"提前挂单（至 {display_end.strftime('%Y-%m-%d %H:%M')} UTC+8）"
        if label == "交易开盘":
            if "spot" in (market_type or "").lower():
                label = "现货交易开盘"
            elif "futures" in (market_type or "").lower():
                label = "合约交易开盘"
            note = label
        if not any(item.note == note and item.event_time == event_time for item in stages):
            stages.append(AnnouncementEventScheduleItem(symbol=symbol, event_time=event_time, note=note))
    stages.sort(key=lambda item: item.event_time)
    return stages


def _listing_has_nontrading_timeline(text: str) -> bool:
    return bool(re.search(r"\b(?:deposit|withdrawal)s?\b|充币|提币", text, re.I))


def _okx_spot_stages(text: str, symbol: str) -> list[AnnouncementEventScheduleItem]:
    normalized = _clean_text(re.sub(r"\s+", " ", text))
    base = _normalize_symbol(symbol).split("/", 1)[0]
    if not normalized or not base:
        return []
    labels = (
        ("充币开放", r"开放\s*充币\s*时间"),
        ("提前挂单", r"提前挂单\s*时间段"),
        ("现货交易开盘", r"现货交易开盘\s*时间"),
        ("提币开放", r"开放\s*提币\s*时间"),
    )
    stages: list[AnnouncementEventScheduleItem] = []
    for label, cue in labels:
        pattern = re.compile(
            rf"(?<![A-Z0-9]){re.escape(base)}\s*(?:/\s*[A-Z0-9Ⓢ]+)?\s*{cue}\s*[:：]",
            re.I,
        )
        for match in pattern.finditer(normalized):
            after_label = normalized[match.end() : match.end() + 100]
            candidates = _datetime_candidates(after_label)
            if not candidates or candidates[0][0] > 24:
                continue
            _, end, start_time, _ = candidates[0]
            if label == "提前挂单" and "utc+8" in after_label[end : end + 55].lower().replace(" ", ""):
                start_time = _apply_timezone_hint(start_time, "UTC+8")
            note = label
            if label == "提前挂单":
                end_match = re.match(r"\s*至\s*(\d{1,2}):(\d{2})", after_label[end:])
                if end_match:
                    local_start = start_time + timedelta(hours=8)
                    local_end = _datetime_from_parts(
                        local_start.year, local_start.month, local_start.day,
                        int(end_match[1]), int(end_match[2]),
                    )
                    if local_end:
                        if local_end <= local_start:
                            local_end += timedelta(days=1)
                        note = f"提前挂单（至 {local_end.strftime('%Y-%m-%d %H:%M')} UTC+8）"
            stages.append(AnnouncementEventScheduleItem(symbol=symbol, event_time=start_time, note=note))
            break

    alias = rf"(?<![A-Z0-9]){re.escape(base)}\s*(?:/\s*[A-Z0-9Ⓢ]+)?\s*"
    english_labels = (
        ("充币开放", r"deposits?\s+will\s+open\s+at"),
        ("现货交易开盘", r"spot\s+trading\s+will\s+open\s+at"),
        ("提币开放", r"withdrawals?\s+will\s+open\s+at"),
    )
    for label, cue in english_labels:
        if any(item.note == label for item in stages):
            continue
        for match in re.finditer(alias + cue, normalized, re.I):
            candidates = _datetime_candidates(normalized[match.end() : match.end() + 85])
            if candidates and candidates[0][0] <= 24:
                stages.append(AnnouncementEventScheduleItem(symbol=symbol, event_time=candidates[0][2], note=label))
                break

    if not any(item.note and item.note.startswith("提前挂单") for item in stages):
        pre_open = re.compile(
            alias + r"pre-open\s+will\s+take\s+place\s+from\s+(?:from\s+)?"
            r"(\d{1,2}):(\d{2})\s+to\s+(\d{1,2}):(\d{2})\s+UTC\s+on\s+"
            r"([A-Za-z]+)\s+(\d{1,2}),?\s+(20\d{2})",
            re.I,
        )
        for match in pre_open.finditer(normalized):
            month = MONTHS.get(match[5].lower())
            if month is None:
                continue
            start = _datetime_from_parts(int(match[7]), month, int(match[6]), int(match[1]), int(match[2]))
            end = _datetime_from_parts(int(match[7]), month, int(match[6]), int(match[3]), int(match[4]))
            if start is None or end is None:
                continue
            if end <= start:
                end += timedelta(days=1)
            stages.append(AnnouncementEventScheduleItem(
                symbol=symbol, event_time=start,
                note=f"提前挂单（至 {_display_time(end)[:16]} UTC+8）",
            ))
            break
    order = {label: index for index, (label, _) in enumerate(labels)}
    stages.sort(key=lambda item: order.get("提前挂单" if item.note and item.note.startswith("提前挂单") else item.note or "", 4))
    return stages


def _event_time_from_row(row: dict) -> datetime | None:
    for key in (
        "startTime",
        "start_time",
        "startDate",
        "start_date",
        "startDateTimestamp",
        "endDateTimestamp",
        "tradingStartTime",
        "trading_start_time",
        "onlineTime",
        "online_time",
        "listTime",
        "listingTime",
        "delistTime",
        "delistingTime",
        "deliveryTime",
    ):
        parsed = _parse_datetime_any(row.get(key))
        if parsed is not None:
            return parsed
    return None


def _announcement_summary(
    *,
    kind: AnnouncementKind,
    symbols: list[str],
    market_type: str | None,
    event_time: datetime | None,
    event_schedule: list[AnnouncementEventScheduleItem] | None = None,
) -> str | None:
    pieces: list[str] = []
    if symbols:
        pieces.append(f"symbols={','.join(symbols[:8])}")
    if market_type:
        pieces.append(f"market={market_type}")
    if event_time:
        pieces.append(f"event_time={event_time.isoformat()}")
    if event_schedule:
        schedule = ",".join(
            f"{item.symbol}@{item.event_time.isoformat()}"
            for item in event_schedule[:8]
        )
        pieces.append(f"schedule={schedule}")
    if not pieces:
        return None
    return f"{kind.value}: " + "; ".join(pieces)


def _display_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return (
        value.astimezone(UTC)
        .replace(tzinfo=None)
        .replace(microsecond=0)
        + timedelta(hours=8)
    ).strftime("%Y-%m-%d %H:%M:%S")


def _is_bitget_rtoken_announcement_symbol(symbol: str) -> bool:
    normalized = symbol.strip().upper().replace("-", "").replace("_", "").replace("/", "")
    return normalized in KNOWN_RTOKEN_SPOT_SYMBOLS


def _announcement_is_stock(announcement: ExchangeAnnouncement) -> bool:
    if any(item.asset_type in {"stock", "index"} for item in announcement.asset_research):
        return True
    context = f"{announcement.title} {announcement.category or ''} {announcement.market_type or ''}".lower()
    return any(
        token in context
        for token in (
            "stock",
            "stocks",
            "equity",
            "equities",
            "bstock",
            "tradfi",
            "cfd",
            "share",
            "股票",
            "指数",
            "index",
            "etf",
        )
    ) or (
        announcement.exchange == "bitget"
        and "spot" in (announcement.market_type or "").lower()
        and any(_is_bitget_rtoken_announcement_symbol(symbol) for symbol in announcement.symbols)
    )


def _announcement_market_type_label(announcement: ExchangeAnnouncement) -> str:
    raw_value = (announcement.market_type or "").strip().lower()
    if not raw_value:
        return "未识别"

    is_stock = _announcement_is_stock(announcement)
    parts = [part.strip() for part in raw_value.split("/") if part.strip()]
    labels: list[str] = []
    for part in parts:
        if part == "spot":
            labels.append("股票现货" if is_stock else "现货")
        elif part in {"futures", "stock perpetual"}:
            labels.append("股票合约" if is_stock or part == "stock perpetual" else "合约")
        elif part == "margin":
            labels.append("杠杆")
        elif part == "convert":
            labels.append("闪兑")
        elif part == "pre-market":
            labels.append("盘前")
        elif part == "options":
            labels.append("期权")
        elif part == "alpha":
            labels.append("Alpha")
        elif part == "airdrop":
            labels.append("空投活动")
        else:
            labels.append(part)
    return "/".join(dict.fromkeys(labels)) or "未识别"


def _announcement_asset_label(announcement: ExchangeAnnouncement) -> str:
    if _announcement_is_stock(announcement):
        return "标的"
    return "币种"


def _research_asset_type_label(asset_type: str) -> str:
    return {
        "crypto": "加密货币",
        "stock": "股票",
        "index": "指数",
    }.get(asset_type, "未识别")


def _research_source_text(item: AnnouncementAssetResearch) -> str:
    if not item.sources:
        return "无可靠来源链接"
    return "；".join(f"{source.title}: {source.url}" for source in item.sources[:3])


def _announcement_research_lines(
    announcement: ExchangeAnnouncement,
    *,
    include_disclaimer: bool = True,
) -> list[str]:
    if not announcement.asset_research:
        return []

    lines = ["公开资料："]
    for item in announcement.asset_research[:12]:
        identity = item.symbol
        if item.name:
            identity += f"（{item.name}）"
        if item.canonical_symbol and item.canonical_symbol != item.symbol:
            identity += f"；标准标的：{item.canonical_symbol}"
        lines.append(f"- {identity}")
        if item.status == "not_found":
            type_label = _research_asset_type_label(item.asset_type)
            lines.append(f"  类型：{type_label if item.asset_type != 'unknown' else '暂未确认'}")
            lines.append("  介绍：暂未检索到足够可靠的公开资料，建议人工核实。")
        else:
            lines.append(f"  类型：{_research_asset_type_label(item.asset_type)}")
            if item.summary:
                lines.append(f"  简介：{item.summary}")
            if item.business:
                lines.append(f"  具体业务：{item.business}")
            if item.status == "partial":
                lines.append("  说明：资料不完整或来自公开搜索摘要，建议人工核实。")
        lines.append(f"  来源：{_research_source_text(item)}")
    if len(announcement.asset_research) > 12:
        lines.append(f"- 其余 {len(announcement.asset_research) - 12} 个标的未在通知中展开")
    if include_disclaimer:
        lines.append("说明：以上为公开资料自动整理，仅供参考，请自行核实，不构成投资建议。")
    return lines


def build_announcement_alert_message(announcement: ExchangeAnnouncement) -> str:
    kind_label = {
        AnnouncementKind.LISTING: "上币",
        AnnouncementKind.DELISTING: "下币",
        AnnouncementKind.LAUNCHPOOL: "Launchpool",
        AnnouncementKind.OTHER: "公告",
    }[announcement.kind]
    lines = [
        (
            f"[{announcement.exchange.upper()}{'（eqn.news）' if announcement.source == 'eqn' else ''}] "
            f"{kind_label}{'' if announcement.kind == AnnouncementKind.OTHER else '公告'}"
        ),
        f"{'监测时间' if announcement.exchange == 'hyperliquid' else '公告时间'}: {_display_time(announcement.published_at)} UTC+8",
    ]
    delay_minutes = int(max(0, (
        _as_utc(announcement.fetched_at) - _as_utc(announcement.published_at)
    ).total_seconds()) // 60)
    if delay_minutes >= 5:
        lines.append(f"首次发现: {_display_time(announcement.fetched_at)} UTC+8")
        lines.append(f"延迟提示: 发布后约 {delay_minutes} 分钟发现，请核对公告是否已生效。")
    if announcement.symbols:
        lines.append(f"{_announcement_asset_label(announcement)}: {', '.join(announcement.symbols)}")
    if announcement.market_type:
        lines.append(f"市场: {_announcement_market_type_label(announcement)}")
    if announcement.event_time:
        lines.append(f"{_announcement_event_label(announcement)}: {_display_time(announcement.event_time)} UTC+8")
    elif announcement.kind == AnnouncementKind.LISTING and announcement.exchange != "hyperliquid" and (
        not announcement.market_type or "spot" in announcement.market_type or "futures" in announcement.market_type
    ):
        lines.append("交易开盘: 当前未确认明确时间")
    lines.extend(_announcement_schedule_lines(announcement))
    lines.append(f"标题: {announcement.title_zh or announcement.title}")
    if announcement.category:
        lines.append(f"分类: {announcement.category}")
    lines.append(f"链接: {announcement.url_zh or announcement.url}")
    lines.extend(_announcement_research_lines(announcement))
    return "\n".join(lines)


def build_announcement_event_reminder_message(
    announcement: ExchangeAnnouncement,
    *,
    minutes_before: int,
    now: datetime,
) -> str:
    kind_label = {
        AnnouncementKind.LISTING: "上币",
        AnnouncementKind.DELISTING: "下币",
        AnnouncementKind.LAUNCHPOOL: "Launchpool",
        AnnouncementKind.OTHER: "公告",
    }[announcement.kind]
    lines = [
        f"[{announcement.exchange.upper()}{'（eqn.news）' if announcement.source == 'eqn' else ''}] {kind_label}快到时间提醒",
        f"提醒窗口: 提前 {minutes_before} 分钟",
    ]
    if announcement.event_time:
        remaining_seconds = max(0, int((announcement.event_time - now).total_seconds()))
        remaining_minutes = max(0, remaining_seconds // 60)
        lines.append(f"{_announcement_event_label(announcement)}: {_display_time(announcement.event_time)} UTC+8")
        lines.append(f"剩余: 约 {remaining_minutes} 分钟")
    lines.extend(_announcement_schedule_lines(announcement))
    if announcement.symbols:
        lines.append(f"{_announcement_asset_label(announcement)}: {', '.join(announcement.symbols)}")
    if announcement.market_type:
        lines.append(f"市场: {_announcement_market_type_label(announcement)}")
    lines.append(f"标题: {announcement.title_zh or announcement.title}")
    lines.append(f"链接: {announcement.url_zh or announcement.url}")
    return "\n".join(lines)


def _announcement_event_label(announcement: ExchangeAnnouncement) -> str:
    opening = next((item.note for item in announcement.event_schedule if item.note and item.note.endswith("交易开盘")), None)
    return opening or "事件时间"


def _announcement_schedule_lines(announcement: ExchangeAnnouncement) -> list[str]:
    schedule = announcement.event_schedule[:12]
    if not schedule:
        return []
    if not any(item.note for item in schedule):
        return ["分项时间: " + "; ".join(
            f"{item.symbol} {_display_time(item.event_time)} UTC+8" for item in schedule
        )]
    lines = ["公告时间安排:"]
    for item in schedule:
        if item.note and item.note.startswith("提前挂单（至 "):
            end = item.note.removeprefix("提前挂单（至 ").removesuffix("）")
            lines.append(f"- {item.symbol} 提前挂单: {_display_time(item.event_time)} UTC+8 至 {end}")
        else:
            lines.append(f"- {item.symbol} {item.note or '交易时间'}: {_display_time(item.event_time)} UTC+8")
    return lines


class AnnouncementProvider:
    exchange: str
    source: str

    async def fetch(self) -> list[ExchangeAnnouncement]:
        raise NotImplementedError

    async def fetch_headlines(self) -> list[ExchangeAnnouncement]:
        return await self.fetch()


def announcement_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(10.0, connect=3.0, read=8.0),
        follow_redirects=True,
        headers={"User-Agent": "taoli1-radar/0.1"},
    )


class HttpAnnouncementProvider(AnnouncementProvider):
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.client = client or announcement_http_client()
        self._owns_client = client is None
        self._now_fn = now_fn or utc_now
        self._localization = AnnouncementLocalizationService(self.exchange, self.client)

    async def localize(self, rows: list[ExchangeAnnouncement]) -> list[ExchangeAnnouncement]:
        return await self._localization.enrich(rows)

    async def _get_json(self, url: str) -> object:
        from app.runtime.json_codec import decode_response_json_async

        response = await self.client.get(url)
        response.raise_for_status()
        return await decode_response_json_async(response)

    async def _get_text(self, url: str) -> str:
        from app.runtime.json_codec import decode_response_text_async

        response = await self.client.get(url)
        response.raise_for_status()
        return await decode_response_text_async(response)

    async def _get_additional_json(self, url: str) -> object:
        # An unavailable general feed must not discard the dedicated listing feeds.
        try:
            return await self._get_json(url)
        except Exception as exc:  # noqa: BLE001 - optional feed failure keeps dedicated feeds
            logger.warning(
                "failed to fetch general announcements: %s error=%s", url, type(exc).__name__,
            )
            return {}

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def _announcement(
        self,
        *,
        announcement_id: str,
        title: str,
        url: str,
        category: str | None,
        published_at: datetime | None,
        content: str | None = None,
        symbols: list[str] | None = None,
        market_type: str | None = None,
        event_time: datetime | None = None,
        event_schedule: list[AnnouncementEventScheduleItem] | None = None,
    ) -> ExchangeAnnouncement | None:
        title = title.strip()
        url = url.strip()
        announcement_id = announcement_id.strip() or url or title
        if not title or not url or not announcement_id:
            return None
        kind = classify_announcement(title, category)
        searchable_text = f"{title} {content or ''}"
        if symbols is not None:
            inferred_symbols = symbols
        else:
            inferred_symbols = infer_symbols(title)
            if content:
                content_symbols = infer_symbols_from_content(searchable_text)
                if content_symbols and (not inferred_symbols or _should_prefer_content_symbols(title)):
                    inferred_symbols = content_symbols
        inferred_market_type = market_type or infer_market_type(title, category)
        if inferred_market_type is None and content:
            inferred_market_type = infer_market_type(searchable_text, category)
        inferred_event_schedule = event_schedule or []
        if not inferred_event_schedule and content and kind == AnnouncementKind.LISTING and len(inferred_symbols) == 1:
            inferred_event_schedule = extract_listing_stages(content, inferred_symbols[0], inferred_market_type)
        ambiguous_listing_time = bool(
            content and kind == AnnouncementKind.LISTING and len(inferred_symbols) == 1
            and not inferred_event_schedule and _listing_has_nontrading_timeline(content)
        )
        if not inferred_event_schedule and content and not ambiguous_listing_time:
            inferred_event_schedule = extract_event_schedule(content, inferred_symbols)
        has_stages = any(item.note for item in inferred_event_schedule)
        opening = next(
            (item.event_time for item in inferred_event_schedule if item.note and item.note.endswith("交易开盘")),
            None,
        )
        inferred_event_time = opening or (event_time if not has_stages and not ambiguous_listing_time else None)
        if inferred_event_time is None and inferred_event_schedule and not has_stages:
            inferred_event_time = min(item.event_time for item in inferred_event_schedule)
        if inferred_event_time is None and not has_stages and not ambiguous_listing_time:
            inferred_event_time = extract_event_time(searchable_text)
        summary = _announcement_summary(
            kind=kind,
            symbols=inferred_symbols,
            market_type=inferred_market_type,
            event_time=inferred_event_time,
            event_schedule=inferred_event_schedule,
        )
        reminder_status = "pending" if inferred_event_time and inferred_event_time > self._now_fn() else "not_applicable"
        return ExchangeAnnouncement(
            exchange=self.exchange,
            announcement_id=announcement_id,
            kind=kind,
            title=title,
            url=url,
            source=self.source,
            category=category,
            symbols=inferred_symbols,
            market_type=inferred_market_type,
            event_time=inferred_event_time,
            event_schedule=inferred_event_schedule,
            summary=summary,
            published_at=published_at or self._now_fn(),
            fetched_at=self._now_fn(),
            event_reminder_status=reminder_status,
        )


class BinanceAnnouncementProvider(HttpAnnouncementProvider):
    exchange = "binance"
    source = "binance-cms-announcements"
    base_url = "https://www.binance.com"
    api_url = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"

    async def fetch(self, *, include_details: bool = True) -> list[ExchangeAnnouncement]:
        announcements: list[ExchangeAnnouncement] = []
        # The unfiltered endpoint includes each catalog's latest articles, keeping
        # listing coverage while also collecting maintenance, activities and API news.
        payload = await self._get_json(f"{self.api_url}?type=1&pageNo=1&pageSize=20")
        data = payload.get("data") if isinstance(payload, dict) else None
        catalogs = data.get("catalogs", []) if isinstance(data, dict) else []
        if not isinstance(catalogs, list):
            return []
        for catalog in catalogs:
            if not isinstance(catalog, dict):
                continue
            catalog_id = str(catalog.get("catalogId") or "")
            category = _clean_text(catalog.get("catalogName")) or "Announcements"
            rows = catalog.get("articles") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                code = _clean_text(row.get("code"))
                needs_detail = classify_announcement(_clean_text(row.get("title")), category) != AnnouncementKind.OTHER
                content = await self._fetch_article_text(code) if include_details and code and needs_detail else None
                announcement = self._announcement_from_row(row, str(catalog_id), category, content=content)
                if announcement is not None:
                    announcements.append(announcement)
        return announcements

    async def fetch_headlines(self) -> list[ExchangeAnnouncement]:
        return await self.fetch(include_details=False)

    async def _fetch_article_text(self, code: str) -> str | None:
        try:
            payload = await self._get_json(f"{self.api_url.replace('/list/', '/detail/')}?articleCode={code}")
        except Exception:
            logger.debug("failed to fetch binance announcement detail: %s", code, exc_info=True)
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        body = data.get("body") if isinstance(data, dict) else None
        return _flatten_json_text(body)

    def _rows_from_payload(self, payload: object) -> list[dict]:
        if not isinstance(payload, dict):
            return []
        data = payload.get("data")
        catalogs = data.get("catalogs") if isinstance(data, dict) else None
        if not isinstance(catalogs, list):
            return []
        rows: list[dict] = []
        for catalog in catalogs:
            if not isinstance(catalog, dict):
                continue
            articles = catalog.get("articles")
            if isinstance(articles, list):
                rows.extend(item for item in articles if isinstance(item, dict))
        return rows

    def _parse_payload(
        self,
        payload: object,
        catalog_id: str,
        fallback_category: str,
    ) -> list[ExchangeAnnouncement]:
        announcements: list[ExchangeAnnouncement] = []
        for row in self._rows_from_payload(payload):
            announcement = self._announcement_from_row(row, catalog_id, fallback_category)
            if announcement is not None:
                announcements.append(announcement)
        return announcements

    def _announcement_from_row(
        self,
        row: dict,
        catalog_id: str,
        fallback_category: str,
        *,
        content: str | None = None,
    ) -> ExchangeAnnouncement | None:
        title = _clean_text(row.get("title"))
        code = _clean_text(row.get("code"))
        article_id = _clean_text(row.get("id"))
        announcement_id = code or article_id
        url = f"{self.base_url}/en/support/announcement/{code}" if code else ""
        return self._announcement(
            announcement_id=announcement_id,
            title=title,
            url=url,
            category=f"{catalog_id}:{fallback_category}",
            published_at=_parse_datetime_ms(row.get("releaseDate") or row.get("publishDate")),
            content=content,
        )


def _announcement_source_error(error: BaseException) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    message = " ".join(str(error).split())
    return f"{type(error).__name__}: {message}"[:200]


class OKXAnnouncementProvider(HttpAnnouncementProvider):
    exchange = "okx"
    source = "okx-support-announcements"
    site_base_url = "https://www.okx.com"
    base_url = "https://www.okx.com/api/v5/support/announcements"
    ann_types = ("announcements-new-listings", "announcements-delistings", "")
    latest_urls = (
        "https://www.okx.com/zh-hans/help/section/announcements-latest-announcements",
        "https://www.okx.com/help/section/announcements-latest-announcements",
    )

    async def fetch(self, *, include_details: bool = True) -> list[ExchangeAnnouncement]:
        source_errors: dict[str, str] = {}
        self.last_source_errors = source_errors

        async def fetch_api(ann_type: str) -> list[ExchangeAnnouncement]:
            query = f"annType={ann_type}&page=1" if ann_type else "page=1"
            payload = await self._get_json(f"{self.base_url}?{query}")
            if isinstance(payload, dict) and str(payload.get("code", "0")) != "0":
                raise ValueError("OKX announcement API returned an error code")
            content_by_key = (
                await self._fetch_detail_content_for_payload(payload, ann_type)
                if include_details else {}
            )
            return self._parse_payload(payload, ann_type, content_by_key=content_by_key)

        async def fetch_page(url: str) -> list[ExchangeAnnouncement]:
            return self._parse_latest_page(await self._get_text(url), "announcements-latest")

        labels = [f"api:{value or 'all'}" for value in self.ann_types] + list(self.latest_urls)
        results = await asyncio.gather(
            *(fetch_api(value) for value in self.ann_types),
            *(fetch_page(url) for url in self.latest_urls),
            return_exceptions=True,
        )
        announcements: list[ExchangeAnnouncement] = []
        known_slugs: set[str] = set()
        for label, result in zip(labels, results, strict=True):
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                source_errors[label] = _announcement_source_error(result)
                logger.warning("OKX announcement source failed: %s (%s)", label, type(result).__name__)
                continue
            if not result:
                source_errors[label] = "ValueError: no valid articles"
                logger.warning("OKX announcement source returned no valid articles: %s", label)
            for item in result:
                slug = item.url.rstrip("/").rsplit("/", 1)[-1]
                if slug not in known_slugs:
                    announcements.append(item)
                    known_slugs.add(slug)
        if not announcements:
            summary = ", ".join(f"{label}={reason}" for label, reason in source_errors.items())
            raise ValueError(f"All OKX announcement sources failed or returned no valid articles: {summary}")
        return announcements

    async def fetch_headlines(self) -> list[ExchangeAnnouncement]:
        return await self.fetch(include_details=False)

    def _parse_latest_page(self, html: str, fallback_category: str) -> list[ExchangeAnnouncement]:
        from app.runtime.json_codec import decode_json_bytes

        candidates: list[dict[str, object]] = []
        # Current help center exposes dated articles in appState, without URLs.
        for match in re.finditer(r'<script[^>]+id=["\']appState["\'][^>]*>(.*?)</script>', html, re.S | re.I):
            try:
                state = decode_json_bytes(match.group(1))
                rows = state["appContext"]["initialProps"]["sectionData"]["articleList"]["list"]
            except (ValueError, KeyError, TypeError):
                continue
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                slug = row.get("slug")
                if not isinstance(slug, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
                    continue
                if _parse_datetime_any(row.get("publishTime")) is None:
                    continue
                candidates.append({**row, "id": slug, "annId": slug,
                                   "url": f"/zh-hans/help/{slug}",
                                   "category": row.get("sectionSlug") or fallback_category})
        for match in re.finditer(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', html, re.S | re.I):
            try:
                payload = decode_json_bytes(unescape(match.group(1)))
            except ValueError:
                continue
            candidates.extend(self._find_okx_article_dicts(payload))
        if not candidates:
            candidates.extend(self._find_okx_article_dicts(_json_objects_from_text(html)))
        announcements: list[ExchangeAnnouncement] = []
        seen: set[str] = set()
        for row in candidates:
            title = _clean_text(row.get("title") or row.get("annTitle") or row.get("name"))
            url = _article_url(
                self.site_base_url,
                _clean_text(row.get("url") or row.get("link") or row.get("href")),
                _clean_text(row.get("id") or row.get("annId") or title),
            )
            if not title or "/help/" not in url:
                continue
            dedupe_key = f"{title}|{url}"
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            category = _clean_text(row.get("annType") or row.get("category") or row.get("type")) or fallback_category
            published_at = (
                _parse_datetime_any(row.get("pTime"))
                or _parse_datetime_any(row.get("businessPTime"))
                or _parse_datetime_any(row.get("publishTime"))
                or _parse_datetime_any(row.get("publishDate"))
                or _parse_datetime_any(row.get("createdAt"))
            )
            announcement = self._announcement(
                announcement_id=_clean_text(row.get("annId") or row.get("id")) or url.rstrip("/").rsplit("/", 1)[-1],
                title=title,
                url=url,
                category=category,
                published_at=published_at,
                content=_clean_text(row.get("desc") or row.get("summary") or row.get("brief")),
            )
            if announcement is not None:
                announcements.append(announcement)
        return announcements

    def _find_okx_article_dicts(self, value: object) -> list[dict[str, object]]:
        return [
            row
            for row in _find_article_dicts(value)
            if "/help/" in _clean_text(row.get("url") or row.get("link") or row.get("href"))
        ]

    async def _fetch_detail_content_for_payload(self, payload: object, fallback_category: str) -> dict[str, str]:
        requests: list[tuple[str, str]] = []
        for row in self._rows_from_payload(payload):
            title = _clean_text(row.get("title") or row.get("annTitle") or row.get("name"))
            category = _clean_text(row.get("annType") or row.get("category") or row.get("type")) or fallback_category
            if _event_time_from_row(row) is not None and not (
                classify_announcement(title, category) == AnnouncementKind.LISTING
                and infer_market_type(title, category) == "spot"
                and len(infer_symbols(title)) == 1
            ):
                continue
            if classify_announcement(title, category) not in {
                AnnouncementKind.LISTING,
                AnnouncementKind.DELISTING,
                AnnouncementKind.LAUNCHPOOL,
            }:
                continue
            url = self._row_url(row)
            if not url:
                continue
            requests.append((self._row_content_key(row), url))

        if not requests:
            return {}

        content_by_key: dict[str, str] = {}
        contents = await asyncio.gather(
            *(self._fetch_article_text(url) for _, url in requests),
            return_exceptions=False,
        )
        for (key, _), content in zip(requests, contents, strict=False):
            if content:
                content_by_key[key] = content
        return content_by_key

    async def _fetch_article_text(self, url: str) -> str | None:
        try:
            html = await self._get_text(url)
        except Exception:
            logger.debug("failed to fetch okx announcement detail: %s", url, exc_info=True)
            return None
        return self._article_text_from_html(html)

    def _article_text_from_html(self, html: str) -> str | None:
        candidates: list[str] = []
        for match in re.finditer(r"<meta[^>]+>", html, re.I | re.S):
            tag = match.group(0)
            if not re.search(r'(?:name|property)=["\'](?:description|og:description|twitter:description)["\']', tag, re.I):
                continue
            content_match = re.search(r'content=["\'](.*?)["\']', tag, re.I | re.S)
            if content_match is not None:
                candidates.append(_clean_text(content_match.group(1)))

        visible_html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.I | re.S)
        for value in (visible_html, html):
            text = _strip_html(value)
            if text:
                candidates.append(text)

        seen: set[str] = set()
        merged: list[str] = []
        for candidate in candidates:
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            merged.append(candidate)
        text = re.sub(r"\s+", " ", " ".join(merged)).strip()
        return text or None

    def _rows_from_payload(self, payload: object) -> list[dict]:
        if not isinstance(payload, dict):
            return []
        rows: list[dict] = []
        data = payload.get("data")
        if isinstance(data, list):
            for group in data:
                if not isinstance(group, dict):
                    continue
                details = group.get("details")
                if isinstance(details, list):
                    rows.extend(item for item in details if isinstance(item, dict))
                elif group.get("title") or group.get("url"):
                    rows.append(group)
        return rows

    def _row_url(self, row: dict[str, object]) -> str:
        return _article_url(
            self.site_base_url,
            _clean_text(row.get("url") or row.get("link") or row.get("href")),
            _clean_text(row.get("annId") or row.get("id") or row.get("title")),
        )

    def _row_content_key(self, row: dict[str, object]) -> str:
        return _clean_text(row.get("annId") or row.get("id")) or self._row_url(row)

    def _parse_payload(
        self,
        payload: object,
        fallback_category: str,
        *,
        content_by_key: dict[str, str] | None = None,
    ) -> list[ExchangeAnnouncement]:
        announcements: list[ExchangeAnnouncement] = []
        for row in self._rows_from_payload(payload):
            title = _clean_text(row.get("title") or row.get("annTitle") or row.get("name"))
            url = self._row_url(row)
            category = _clean_text(row.get("annType") or row.get("category") or row.get("type")) or fallback_category
            published_at = _parse_datetime_any(row.get("pTime") or row.get("businessPTime") or row.get("publishTime"))
            announcement_id = _clean_text(row.get("annId")) or url.rstrip("/").rsplit("/", 1)[-1]
            content = (content_by_key or {}).get(self._row_content_key(row)) or _clean_text(
                row.get("desc") or row.get("summary") or row.get("brief")
            )
            symbols = infer_symbols(title)
            spot_stages = (
                _okx_spot_stages(content, symbols[0])
                if content and len(symbols) == 1 and classify_announcement(title, category) == AnnouncementKind.LISTING
                and infer_market_type(title, category) == "spot"
                else []
            )
            opening = next((item.event_time for item in spot_stages if item.note == "现货交易开盘"), None)
            announcement = self._announcement(
                announcement_id=announcement_id,
                title=title,
                url=url,
                category=category,
                published_at=published_at,
                content=content,
                event_time=opening or (_event_time_from_row(row) if not spot_stages else None),
                event_schedule=spot_stages or None,
            )
            if announcement is not None:
                announcements.append(announcement)
        return announcements


class BybitAnnouncementProvider(HttpAnnouncementProvider):
    exchange = "bybit"
    source = "bybit-v5-announcements"
    base_url = "https://api.bybit.com/v5/announcements/index"
    announcement_types = ("new_crypto", "delistings", "")

    async def fetch(self, *, include_details: bool = True) -> list[ExchangeAnnouncement]:
        announcements: list[ExchangeAnnouncement] = []
        for announcement_type in self.announcement_types:
            query = (
                f"locale=en-US&type={quote_plus(announcement_type)}&limit=20"
                if announcement_type else "locale=en-US&limit=50"
            )
            fetch_json = self._get_json if announcement_type else self._get_additional_json
            payload = await fetch_json(f"{self.base_url}?{query}")
            content_by_key = await self._fetch_detail_content_for_payload(payload) if include_details else {}
            announcements.extend(self._parse_payload(payload, announcement_type, content_by_key=content_by_key))
        return announcements

    async def fetch_headlines(self) -> list[ExchangeAnnouncement]:
        return await self.fetch(include_details=False)

    async def _fetch_detail_content_for_payload(self, payload: object) -> dict[str, str]:
        rows = payload.get("result", {}).get("list") if isinstance(payload, dict) and isinstance(payload.get("result"), dict) else None
        if not isinstance(rows, list):
            return {}
        requests = [
            (self._row_content_key(row), _clean_text(row.get("url") or row.get("articleUrl")))
            for row in rows
            if isinstance(row, dict)
            and classify_announcement(_clean_text(row.get("title") or row.get("name")), _category_text(row.get("type"), "new_crypto"))
            in {AnnouncementKind.LISTING, AnnouncementKind.DELISTING}
            and _clean_text(row.get("url") or row.get("articleUrl")).startswith("https://announcements.bybit.com/")
        ][:8]
        semaphore = asyncio.Semaphore(4)

        async def fetch_detail(url: str) -> str | None:
            async with semaphore:
                return await self._fetch_article_text(url)

        contents = await asyncio.gather(*(fetch_detail(url) for _, url in requests))
        return {key: content for (key, _), content in zip(requests, contents, strict=False) if content}

    async def _fetch_article_text(self, url: str) -> str | None:
        try:
            html = await self._get_text(url)
        except Exception:
            logger.debug("failed to fetch bybit announcement detail: %s", url, exc_info=True)
            return None
        visible = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.I | re.S)
        return _strip_html(visible) or None

    def _row_content_key(self, row: dict[str, object]) -> str:
        return _clean_text(row.get("id")) or _clean_text(row.get("url") or row.get("articleUrl"))

    def _parse_payload(
        self, payload: object, fallback_category: str, *, content_by_key: dict[str, str] | None = None,
    ) -> list[ExchangeAnnouncement]:
        if not isinstance(payload, dict):
            return []
        result = payload.get("result")
        rows = result.get("list") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            rows = _find_article_dicts(payload)
        announcements: list[ExchangeAnnouncement] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = _clean_text(row.get("title") or row.get("name"))
            url = _clean_text(row.get("url") or row.get("articleUrl") or row.get("link"))
            category = _category_text(
                row.get("type") or row.get("category") or row.get("tag"),
                fallback_category,
            )
            published_at = _parse_datetime_ms(row.get("publishTime") or row.get("dateTimestamp"))
            announcement_id = _clean_text(row.get("id")) or url.rstrip("/").rsplit("/", 1)[-1]
            event_time = _event_time_from_row(row)
            if row.get("dateTimestamp") is not None and row.get("dateTimestamp") in (
                row.get("startDateTimestamp"), row.get("endDateTimestamp")
            ):
                event_time = None
            announcement = self._announcement(
                announcement_id=announcement_id,
                title=title,
                url=url,
                category=category,
                published_at=published_at,
                content=(content_by_key or {}).get(self._row_content_key(row)) or _clean_text(row.get("description") or row.get("brief")),
                event_time=event_time,
            )
            if announcement is not None:
                announcements.append(announcement)
        return announcements


class BitgetAnnouncementProvider(HttpAnnouncementProvider):
    exchange = "bitget"
    source = "bitget-public-annoucements"
    base_url = "https://api.bitget.com/api/v2/public/annoucements"
    ann_types = (
        "coin_listings", "symbol_delisting", "latest_news",
        "product_updates", "maintenance_system_updates", "",
    )

    async def fetch(self, *, include_details: bool = True) -> list[ExchangeAnnouncement]:
        announcements: list[ExchangeAnnouncement] = []
        semaphore = asyncio.Semaphore(3)
        source_articles: dict[str, list[str]] = {}
        self.last_source_articles = source_articles
        self.last_source_errors = {}

        async def fetch_category(ann_type: str) -> object:
            query = (
                f"language=en_US&annType={quote_plus(ann_type)}&limit=10"
                if ann_type else "language=en_US&limit=10"
            )
            async with semaphore:
                payload = await self._get_json(f"{self.base_url}?{query}")
            source_articles[ann_type or "general"] = [
                _clean_text(row.get("annId") or row.get("id"))
                for row in self._rows_from_payload(payload)
            ]
            if (
                not isinstance(payload, dict)
                or payload.get("code") not in (None, "00000")
                or not isinstance(payload.get("data"), list)
            ):
                raise ValueError("Invalid Bitget announcement response")
            return payload

        # One unavailable category must not drop every other category's notices.
        results = await asyncio.gather(
            *(fetch_category(kind) for kind in self.ann_types), return_exceptions=True,
        )
        self.last_source_errors = {
            kind or "general": type(result).__name__
            for kind, result in zip(self.ann_types, results, strict=True)
            if isinstance(result, BaseException)
        }
        successes = 0
        for ann_type, payload in zip(self.ann_types, results, strict=True):
            if isinstance(payload, BaseException):
                logger.warning("Bitget announcement category failed: %s (%s)",
                               ann_type or "general", type(payload).__name__)
                continue
            successes += 1
            content_by_key = (
                await self._fetch_detail_content_for_payload(payload, ann_type)
                if include_details else {}
            )
            parsed = self._parse_payload(payload, ann_type, content_by_key=content_by_key)
            announcements.extend(parsed)
        if not successes:
            raise ValueError("All Bitget announcement categories failed")
        return announcements

    async def fetch_headlines(self) -> list[ExchangeAnnouncement]:
        return await self.fetch(include_details=False)

    async def _fetch_detail_content_for_payload(
        self,
        payload: object,
        fallback_category: str,
    ) -> dict[str, str]:
        requests: list[tuple[str, str]] = []
        for row in self._rows_from_payload(payload):
            title = _clean_text(row.get("annTitle") or row.get("title"))
            category = (
                _clean_text(row.get("annType") or row.get("type") or row.get("category"))
                or fallback_category
            )
            kind = classify_announcement(title, category)
            if kind not in {
                AnnouncementKind.LISTING,
                AnnouncementKind.DELISTING,
                AnnouncementKind.LAUNCHPOOL,
            }:
                continue
            url = _clean_text(row.get("annUrl") or row.get("url"))
            if not url.startswith("https://www.bitget.com/") or (
                kind == AnnouncementKind.LAUNCHPOOL and not self._should_fetch_detail_content(title)
            ):
                continue
            requests.append((self._row_content_key(row), url))

        semaphore = asyncio.Semaphore(4)

        async def fetch_detail(url: str) -> str | None:
            async with semaphore:
                return await self._fetch_article_text(url)

        content_by_key: dict[str, str] = {}
        contents = await asyncio.gather(*(fetch_detail(url) for _, url in requests))
        for (key, _), content in zip(requests, contents, strict=False):
            if content:
                content_by_key[key] = content
        return content_by_key

    def _rows_from_payload(self, payload: object) -> list[dict]:
        if not isinstance(payload, dict):
            return []
        data = payload.get("data")
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def _should_fetch_detail_content(self, title: str) -> bool:
        normalized = title.lower()
        return (
            not infer_symbols(title)
            or "new trading pairs" in normalized
            or "including" in normalized
        )

    async def _fetch_article_text(self, url: str) -> str | None:
        try:
            html = await self._get_text(url)
        except Exception:
            logger.debug("failed to fetch bitget announcement detail: %s", url, exc_info=True)
            return None
        details = _json_object_after_key(html, "articleDetails")
        if details is not None:
            content = _strip_html(details.get("content"))
            if content:
                return content
        match = re.search(
            r'<meta[^>]+(?:name|property)=["\'](?:description|og:description|twitter:description)["\'][^>]+content=["\'](.*?)["\']',
            html,
            re.I | re.S,
        )
        return _clean_text(match.group(1)) if match is not None else None

    def _row_content_key(self, row: dict[str, object]) -> str:
        return _clean_text(row.get("annId") or row.get("id")) or _clean_text(row.get("annUrl") or row.get("url"))

    def _parse_payload(
        self,
        payload: object,
        fallback_category: str,
        *,
        content_by_key: dict[str, str] | None = None,
    ) -> list[ExchangeAnnouncement]:
        rows = self._rows_from_payload(payload)
        announcements: list[ExchangeAnnouncement] = []
        for row in rows:
            title = _clean_text(row.get("annTitle") or row.get("title"))
            url = _clean_text(row.get("annUrl") or row.get("url"))
            category = _clean_text(row.get("annType") or row.get("type") or row.get("category")) or fallback_category
            sub_type = _clean_text(row.get("annSubType"))
            if sub_type:
                category = f"{category}:{sub_type}"
            content = (content_by_key or {}).get(self._row_content_key(row))
            announcement = self._announcement(
                announcement_id=_clean_text(row.get("annId") or row.get("id")),
                title=title,
                url=url,
                category=category,
                published_at=_parse_datetime_ms(row.get("cTime") or row.get("publishTime")),
                content=content,
                event_time=_event_time_from_row(row),
            )
            if announcement is not None:
                announcements.append(announcement)
        return announcements


class BitgetWebsiteAnnouncementProvider(HttpAnnouncementProvider):
    """Observe the publisher's website independently of its public API feed."""

    exchange = "bitget"
    # A second discovery channel, not a second announcement identity.
    source = BitgetAnnouncementProvider.source
    section_ids = ("12508313443483", "360007868532")

    async def fetch(self) -> list[ExchangeAnnouncement]:
        requests = [(section, chinese) for section in self.section_ids for chinese in (False, True)]
        source_articles: dict[str, list[str]] = {}
        self.last_source_articles = source_articles
        self.last_source_errors = {}

        async def fetch_page(section: str, chinese: bool) -> list[ExchangeAnnouncement]:
            prefix = "/zh-CN" if chinese else ""
            html = await self._get_text(f"https://www.bitget.com{prefix}/support/sections/{section}")
            return self._parse_page(html, section, chinese=chinese, source_articles=source_articles)

        results = await asyncio.gather(
            *(fetch_page(section, chinese) for section, chinese in requests),
            return_exceptions=True,
        )
        self.last_source_errors = {
            f"{section}:{'zh' if chinese else 'en'}": _announcement_source_error(result)
            for (section, chinese), result in zip(requests, results, strict=True)
            if isinstance(result, BaseException)
        }
        rows: dict[str, ExchangeAnnouncement] = {}
        successes = 0
        for (section, chinese), result in zip(requests, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning("Bitget website failed section=%s chinese=%s error=%s",
                               section, chinese, type(result).__name__)
                continue
            successes += 1
            for row in result:
                existing = rows.get(row.announcement_id)
                if existing is None:
                    rows[row.announcement_id] = row
                elif chinese and row.title_zh:
                    rows[row.announcement_id] = existing.model_copy(update={
                        "title_zh": row.title_zh, "url_zh": row.url_zh,
                    })
        if not successes:
            summary = ", ".join(f"{label}={reason}" for label, reason in self.last_source_errors.items())
            raise ValueError(f"All Bitget website announcement pages failed: {summary}")
        return list(rows.values())

    async def localize(self, rows: list[ExchangeAnnouncement]) -> list[ExchangeAnnouncement]:
        # The Chinese website is already included; do not wait for API sync.
        return rows

    def _parse_page(
        self, html: str, section: str, *, chinese: bool,
        source_articles: dict[str, list[str]] | None = None,
    ) -> list[ExchangeAnnouncement]:
        marker = re.search(r"window\.__ZEUS_REACT_QUERY_STATE__\s*=\s*", html)
        if marker is None:
            raise ValueError("Bitget website returned no announcement state")
        # Decode public JSON only. Never execute publisher JavaScript.
        payload, _ = json.JSONDecoder().raw_decode(html[marker.end():])
        items = None
        for query in payload.get("queries", []):
            if not isinstance(query, dict) or query.get("queryKey", [])[:2] != ["sections", section]:
                continue
            data = query.get("state", {}).get("data")
            if isinstance(data, dict) and isinstance(data.get("sectionArticle"), dict):
                items = data["sectionArticle"].get("items")
        if not isinstance(items, list):
            raise TypeError("Bitget website returned no announcement list")
        if source_articles is not None:
            source_articles[f"{section}:{'zh' if chinese else 'en'}"] = [
                str(item.get("contentId") or "") for item in items if isinstance(item, dict)
            ]
        rows = []
        for item in items:
            if not isinstance(item, dict):
                continue
            article_id = str(item.get("contentId") or "")
            published_at = _parse_datetime_ms(item.get("showTime") or item.get("unifiedDisplayTime"))
            if not article_id.isascii() or not article_id.isdigit() or published_at is None:
                continue
            prefix = "/zh-CN" if chinese else "/en"
            row = self._announcement(
                announcement_id=article_id,
                title=_clean_text(item.get("title")),
                url=f"https://www.bitget.com{prefix}/support/articles/{article_id}",
                category="latest_news:news" if section == "360007868532" else "website:announcements",
                published_at=published_at,
            )
            if row is not None:
                if chinese and re.search(r"[\u3400-\u9fff]", row.title):
                    row = row.model_copy(update={"title_zh": row.title, "url_zh": row.url})
                rows.append(row)
        return rows


class GateAnnouncementProvider(HttpAnnouncementProvider):
    exchange = "gate"
    source = "gate-next-announcements"
    base_url = "https://www.gate.com"
    page_base_url = "https://apim.gateapi.io/announcements"
    categories = ("newspotlistings", "newfutureslistings", "newconvertlistings", "delisted", "")
    listing_title_patterns = (
        "gate to list",
        "initial listing",
        "launches pre-market trading",
        "new listing",
    )

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        now_fn: Callable[[], datetime] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(client=client, now_fn=now_fn)
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._category_failures: dict[str | tuple[str, str], str] = {}
        self._direct_retry_at: float | None = None
        self._direct_success_at: float | None = None

    async def fetch(self, *, include_details: bool = True) -> list[ExchangeAnnouncement]:
        started = self._monotonic_fn()
        deadline = started + GATE_FETCH_BUDGET_SECONDS
        announcements: list[ExchangeAnnouncement] = []
        general_available = False
        direct_succeeded = False
        categories = self.categories
        if self._direct_retry_at is not None and started < self._direct_retry_at:
            logger.debug("skipping gate announcement categories during direct backoff")
            categories = ()
        for category in categories:
            if deadline - self._monotonic_fn() < 1.0:
                logger.debug("skipping remaining gate announcement categories: fetch budget exhausted")
                break
            try:
                from app.runtime.json_codec import decode_response_text_async

                response = await self.client.get(f"{self.page_base_url}/{category}".rstrip("/"))
                response.raise_for_status()
                html_text = await decode_response_text_async(response)
                if not self._has_article_payload(html_text):
                    raise ValueError("Gate returned no announcement list (possibly a challenge page)")
            except Exception as exc:  # noqa: BLE001 - failed categories are skipped independently
                signature = type(exc).__name__
                if isinstance(exc, httpx.HTTPStatusError):
                    signature += f":{exc.response.status_code}"
                if self._category_failures.get(category) != signature:
                    logger.warning("failed to fetch gate announcement category: %s error=%s",
                                   category or "general", type(exc).__name__)
                else:
                    logger.debug("failed to fetch gate announcement category: %s error=%s",
                                 category or "general", type(exc).__name__)
                self._category_failures[category] = signature
                continue
            direct_succeeded = True
            self._direct_success_at = self._monotonic_fn()
            self._direct_retry_at = None
            if self._category_failures.pop(category, None) is not None:
                logger.info("gate announcement category recovered: %s", category)
            if not category:
                general_available = True
            page_rows = self._parse_page(html_text, category)
            content_by_key = await self._fetch_detail_content_for_page(page_rows) if include_details else {}
            announcements.extend(
                self._parse_page(html_text, category, content_by_key=content_by_key)
                if include_details else page_rows
            )
        if (
            categories
            and not direct_succeeded
            and (self._direct_success_at is None or self._direct_success_at < started)
        ):
            self._direct_retry_at = self._monotonic_fn() + GATE_DIRECT_BACKOFF_SECONDS
        if not general_available:
            remaining = deadline - self._monotonic_fn()
            if remaining < 1.0:
                logger.debug("skipping gate reader fallback: fetch budget exhausted")
                return announcements
            # Public Gate content via a third-party reader, not an official REST API.
            # Bound this to two requests per poll; the dividend catalog covers stock
            # settlements absent from Gate's supported WebSocket announcement types.
            reader_timeout = min(15.0, remaining - 0.5)
            try:
                async with asyncio.timeout(remaining):
                    results = await asyncio.gather(
                        self._fetch_reader_page("", timeout=reader_timeout),
                        self._fetch_reader_page("dividenddistribution", timeout=reader_timeout),
                    )
                for rows in results:
                    announcements.extend(rows)
            except TimeoutError:
                logger.debug("gate reader fallback exceeded fetch budget; keeping category results")
        return announcements

    def _has_article_payload(self, html: str) -> bool:
        payload = self._next_data(html)
        if not isinstance(payload, dict):
            return False
        props = payload.get("props")
        page = props.get("pageProps") if isinstance(props, dict) else None
        data = page.get("listData") if isinstance(page, dict) else None
        return (isinstance(data, dict) and isinstance(data.get("list"), list)) or bool(
            _find_article_dicts(payload)
        )

    async def _fetch_reader_page(
        self, category: str, *, timeout: float = 15.0,
    ) -> list[ExchangeAnnouncement]:
        url = f"https://r.jina.ai/{self.base_url}/zh/announcements/{category}".rstrip("/")
        failure_key = ("reader", category)
        try:
            from app.runtime.json_codec import decode_response_text_async

            response = await self.client.get(
                url,
                headers={"X-Return-Format": "html", "X-No-Cache": "true"},
                timeout=httpx.Timeout(timeout, connect=min(3.0, timeout)),
            )
            response.raise_for_status()
            reader_html = await decode_response_text_async(response)
            if not self._has_article_payload(reader_html):
                raise ValueError("Gate reader returned no announcement list")
            rows = self._parse_page(reader_html, category)
        except Exception as exc:  # noqa: BLE001 - reader failure returns an empty result
            signature = type(exc).__name__
            if isinstance(exc, httpx.HTTPStatusError):
                signature += f":{exc.response.status_code}"
            if self._category_failures.get(failure_key) != signature:
                logger.warning("failed to fetch gate reader fallback: %s error=%s",
                               category or "general", type(exc).__name__)
            else:
                logger.debug("failed to fetch gate reader fallback: %s error=%s",
                             category or "general", type(exc).__name__)
            self._category_failures[failure_key] = signature
            return []
        if self._category_failures.pop(failure_key, None) is not None:
            logger.info("gate reader fallback recovered: %s", category or "general")
        return rows

    async def fetch_headlines(self) -> list[ExchangeAnnouncement]:
        return await self.fetch(include_details=False)

    async def _fetch_detail_content_for_page(self, rows: list[ExchangeAnnouncement]) -> dict[str, str]:
        requests = [
            (row.announcement_id, row.url)
            for row in rows
            if row.kind in {AnnouncementKind.LISTING, AnnouncementKind.DELISTING}
            and row.url.startswith("https://www.gate.com/announcements/article/")
        ][:8]
        semaphore = asyncio.Semaphore(4)

        async def fetch_detail(url: str) -> str | None:
            async with semaphore:
                return await self._fetch_article_text(url)

        contents = await asyncio.gather(*(fetch_detail(url) for _, url in requests))
        return {key: content for (key, _), content in zip(requests, contents, strict=False) if content}

    async def _fetch_article_text(self, url: str) -> str | None:
        try:
            html = await self._get_text(url)
        except Exception:
            logger.debug("failed to fetch gate announcement detail: %s", url, exc_info=True)
            return None
        article = _json_object_after_key(html, "articleDetail")
        if article:
            body = article.get("content") or article.get("body")
            if body:
                return _strip_html(body)
        visible = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.I | re.S)
        return _strip_html(visible) or None

    def _parse_page(
        self, html: str, fallback_category: str, *, content_by_key: dict[str, str] | None = None,
    ) -> list[ExchangeAnnouncement]:
        payload = self._next_data(html)
        if payload is None:
            return []
        page_props = (
            payload.get("props", {}).get("pageProps", {})
            if isinstance(payload.get("props"), dict)
            else {}
        )
        list_data = page_props.get("listData") if isinstance(page_props, dict) else None
        rows = list_data.get("list") if isinstance(list_data, dict) else None
        if not isinstance(rows, list):
            rows = _find_article_dicts(payload)
        announcements: list[ExchangeAnnouncement] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = _clean_text(row.get("title"))
            brief = _clean_text(row.get("brief"))
            category = fallback_category
            kind = classify_announcement(title, category)
            if fallback_category == "delisted" and kind != AnnouncementKind.DELISTING:
                continue
            if (
                fallback_category in {"newspotlistings", "newfutureslistings", "newconvertlistings"}
                and kind != AnnouncementKind.LAUNCHPOOL
                and not self._is_listing_title(title)
            ):
                continue
            article_id = _clean_text(row.get("id"))
            url = _article_url(self.base_url, _clean_text(row.get("url")), article_id)
            announcement = self._announcement(
                announcement_id=article_id or url,
                title=title,
                url=url,
                category=category,
                published_at=_parse_datetime_seconds(row.get("release_timestamp") or row.get("created_t")),
                content=(content_by_key or {}).get(article_id or url) or brief,
                symbols=infer_symbols(f"{title} {_clean_text(row.get('tags'))}"),
                event_time=_event_time_from_row(row),
            )
            if announcement is not None:
                announcement = announcement.model_copy(update={"kind": kind})
                announcements.append(announcement)
        return announcements

    def _is_listing_title(self, title: str) -> bool:
        normalized = title.strip().lower()
        return any(pattern in normalized for pattern in self.listing_title_patterns)

    def _next_data(self, html: str) -> dict[str, object] | None:
        from app.runtime.json_codec import decode_json_bytes

        match = re.search(
            r'<script id="__NEXT_DATA__" type="application/json" crossorigin="anonymous">(.*?)</script>',
            html,
            re.S,
        )
        if match is None:
            match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
        if match is None:
            return None
        try:
            payload = decode_json_bytes(unescape(match.group(1)))
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None


class HyperliquidAnnouncementProvider(HttpAnnouncementProvider):
    exchange = "hyperliquid"
    source = "hyperliquid-meta-universe"
    base_url = "https://api.hyperliquid.xyz/info"
    docs_url = "https://hyperliquid.gitbook.io/hyperliquid-docs"
    min_poll_interval_seconds = 300.0
    rate_limit_backoff_seconds = 180.0

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        repository: AnnouncementRepository | None = None,
        now_fn: Callable[[], datetime] | None = None,
        min_poll_interval_seconds: float | None = None,
    ) -> None:
        super().__init__(client=client, now_fn=now_fn)
        self.repository = repository
        self._min_poll_interval_seconds = (
            self.min_poll_interval_seconds
            if min_poll_interval_seconds is None
            else max(0.0, float(min_poll_interval_seconds))
        )
        self._last_success_mono: float | None = None
        self._rate_limit_until_mono: float = 0.0

    async def fetch(self) -> list[ExchangeAnnouncement]:
        now_mono = time.monotonic()
        if now_mono < self._rate_limit_until_mono:
            return []
        if (
            self._last_success_mono is not None
            and self._min_poll_interval_seconds > 0
            and (now_mono - self._last_success_mono) < self._min_poll_interval_seconds
        ):
            return []
        try:
            response = await self.client.post(self.base_url, json={"type": "meta"})
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                self._rate_limit_until_mono = time.monotonic() + self.rate_limit_backoff_seconds
            raise
        from app.runtime.json_codec import decode_response_json_async

        rows = await self._parse_payload(await decode_response_json_async(response))
        self._last_success_mono = time.monotonic()
        return rows

    async def _parse_payload(self, payload: object) -> list[ExchangeAnnouncement]:
        if not isinstance(payload, dict):
            raise TypeError("Hyperliquid meta response is not an object")
        universe = payload.get("universe")
        if not isinstance(universe, list) or not universe:
            raise ValueError("Hyperliquid meta universe is missing or empty")

        now = self._now_fn()
        current: dict[str, bool] = {}
        for row in universe:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                raise TypeError("Hyperliquid meta contains an invalid market")
            name = _clean_text(row.get("name")).upper()
            if not name or not isinstance(row.get("isDelisted", False), bool):
                raise ValueError("Hyperliquid meta contains an invalid market state")
            current[name] = bool(row.get("isDelisted"))

        previous = await self._load_previous_state()
        await self._save_state(current)

        announcements: list[ExchangeAnnouncement] = []
        previous_delisted = {
            symbol for symbol, is_delisted in (previous or {}).items() if is_delisted
        }
        previous_active = set(previous) - previous_delisted if previous is not None else set()
        current_delisted = {symbol for symbol, is_delisted in current.items() if is_delisted}
        current_active = set(current) - current_delisted

        should_emit_baseline = previous is None or not await self._has_baseline_records()
        new_active = current_active if should_emit_baseline else current_active - previous_active
        for symbol in sorted(new_active):
            announcements.append(
                self._synthetic_announcement(
                    symbol=symbol,
                    kind=AnnouncementKind.LISTING,
                    title=(
                        f"Hyperliquid currently lists {symbol} perpetual market"
                        if should_emit_baseline
                        else f"Hyperliquid listed {symbol} perpetual market"
                    ),
                    observed_at=now,
                    baseline=should_emit_baseline,
                )
            )
        delisted_symbols = set() if previous is None else (current_delisted - previous_delisted) | (previous_active - set(current))
        for symbol in sorted(delisted_symbols):
            announcements.append(
                self._synthetic_announcement(
                    symbol=symbol,
                    kind=AnnouncementKind.DELISTING,
                    title=f"Hyperliquid delisted {symbol} perpetual market",
                    observed_at=now,
                )
            )
        return announcements

    def _synthetic_announcement(
        self,
        *,
        symbol: str,
        kind: AnnouncementKind,
        title: str,
        observed_at: datetime,
        baseline: bool = False,
    ) -> ExchangeAnnouncement:
        return ExchangeAnnouncement(
            exchange=self.exchange,
            announcement_id=(
                f"baseline:{symbol}"
                if baseline
                else f"{kind.value}:{symbol}:{observed_at.date().isoformat()}"
            ),
            kind=kind,
            title=title,
            url=self.docs_url,
            source=self.source,
            category="meta-universe:baseline" if baseline else "meta-universe",
            symbols=[symbol],
            market_type="futures",
            summary=_announcement_summary(
                kind=kind,
                symbols=[symbol],
                market_type="futures",
                event_time=None if baseline else observed_at,
            ),
            published_at=observed_at,
            fetched_at=observed_at,
        )

    async def _load_previous_state(self) -> dict[str, bool] | None:
        if self.repository is None:
            return None
        payload = await self.repository.get_provider_state("hyperliquid:meta-universe")
        symbols = payload.get("symbols") if isinstance(payload, dict) else None
        if not isinstance(symbols, dict):
            return None
        return {str(symbol).upper(): bool(is_delisted) for symbol, is_delisted in symbols.items()}

    async def _save_state(self, current: dict[str, bool]) -> None:
        if self.repository is None:
            return
        await self.repository.set_provider_state("hyperliquid:meta-universe", {"symbols": current})

    async def _has_baseline_records(self) -> bool:
        if self.repository is None:
            return False
        return await self.repository.latest_published_at(
            exchange=self.exchange, source=self.source
        ) is not None


class HyperliquidOfficialAnnouncementProvider(HttpAnnouncementProvider):
    """Public channel linked by https://hyperliquid.xyz; independent of market meta."""

    exchange = "hyperliquid"
    source = "hyperliquid-official-announcements"
    channel = "hyperliquid_announcements"
    page_url = "https://t.me/s/hyperliquid_announcements"

    async def fetch(self) -> list[ExchangeAnnouncement]:
        return self._parse_page(await self._get_text(self.page_url))

    def _parse_page(self, html: str) -> list[ExchangeAnnouncement]:
        parser = TelegramChannelParser(self.channel)
        parser.feed(html)
        parser.close()
        if not parser.posts:
            raise ValueError("Hyperliquid official channel returned no valid dated posts")
        rows: list[ExchangeAnnouncement] = []
        now_utc = _as_utc(self._now_fn())
        for post in parser.posts:
            title = post.text.splitlines()[0][:240]
            summary = post.text[:4000]
            kind = classify_announcement(title)
            # Preserve publisher text (including DEX-qualified names); do not
            # turn generic news or HIP-3 references into native-market identities.
            if kind == AnnouncementKind.DELISTING:
                hl_symbols, hl_event_time, hl_market_type = extract_hyperliquid_delisting_info(
                    title, summary=summary, published_at=post.published_at
                )
            else:
                hl_symbols, hl_event_time, hl_market_type = [], None, None
            reminder_status = (
                "pending"
                if hl_symbols and hl_event_time is not None and _as_utc(hl_event_time) > now_utc
                else "not_applicable"
            )
            rows.append(ExchangeAnnouncement(
                exchange=self.exchange,
                source=self.source,
                announcement_id=post.post_id,
                title=title,
                url=f"https://t.me/{self.channel}/{post.post_id}",
                kind=kind,
                category="official-channel",
                market_type=hl_market_type,
                symbols=hl_symbols,
                summary=summary,
                published_at=post.published_at,
                event_time=hl_event_time,
                fetched_at=now_utc,
                event_reminder_status=reminder_status,
            ))
        return rows


class MultiAnnouncementProvider:
    def __init__(self, providers: list[AnnouncementProvider]) -> None:
        self.providers = providers

    async def fetch(self, exchanges: set[str]) -> list[ExchangeAnnouncement]:
        announcements: list[ExchangeAnnouncement] = []
        for provider in self.providers:
            if provider.exchange not in exchanges:
                continue
            try:
                rows = await provider.fetch()
                localize = getattr(provider, "localize", None)
                announcements.extend(await localize(rows) if localize else rows)
            except Exception as exc:  # noqa: BLE001 - preserve results from other providers
                logger.warning(
                    "announcement provider failed: %s error=%s", provider.exchange, type(exc).__name__,
                )
        return announcements

    async def fetch_batches(
        self, exchanges: set[str], *, headlines_only: bool = False
    ) -> AsyncIterator[list[ExchangeAnnouncement]]:
        async def fetch_one(provider: AnnouncementProvider) -> list[ExchangeAnnouncement]:
            try:
                rows = await (provider.fetch_headlines() if headlines_only else provider.fetch())
                localize = getattr(provider, "localize", None)
                return await localize(rows) if localize else rows
            except Exception as exc:  # noqa: BLE001 - a failed provider returns an empty batch
                logger.warning(
                    "announcement provider failed: %s error=%s", provider.exchange, type(exc).__name__,
                )
                return []

        tasks = [
            asyncio.create_task(fetch_one(provider))
            for provider in self.providers if provider.exchange in exchanges
        ]
        try:
            for task in asyncio.as_completed(tasks):
                rows = await task
                if rows:
                    yield rows
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def aclose(self) -> None:
        for provider in self.providers:
            close = getattr(provider, "aclose", None)
            if close is not None:
                await close()


class AnnouncementMonitor:
    def __init__(
        self,
        repository: AnnouncementRepository,
        *,
        alert_sender: AlertSender | None = None,
        asset_researcher: AssetResearcher | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.repository = repository
        self.alert_sender = alert_sender
        self.asset_researcher = asset_researcher
        self._now_fn = now_fn or utc_now
        # Polling and enrichment share this monitor. Lock only lookup + insert;
        # network sends and asset research must not block other sources.
        self._ingest_lock = asyncio.Lock()

    async def process(
        self,
        announcements: list[ExchangeAnnouncement],
        settings: AnnouncementSettings,
        *,
        bootstrap: bool = False,
    ) -> list[ExchangeAnnouncement]:
        record_exchanges = set(settings.record_exchanges)
        alert_exchanges = set(settings.alert_exchanges)
        should_alert_on_bootstrap = settings.bootstrap_alerts_enabled
        created: list[ExchangeAnnouncement] = []
        seen_keys: set[tuple[str, str, str]] = set()
        source_keys = {(item.exchange, item.source) for item in announcements}
        source_watermarks = {
            key: await self.repository.latest_published_at(exchange=key[0], source=key[1])
            for key in source_keys
        }
        now = _as_utc(self._now_fn())
        alert_cutoff = now - timedelta(minutes=settings.alert_max_age_minutes)

        for announcement in sorted(
            announcements,
            key=lambda item: (item.published_at, item.exchange, item.announcement_id),
            reverse=True,
        ):
            if announcement.exchange not in record_exchanges:
                continue
            key = (announcement.exchange, announcement.source, announcement.announcement_id)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            should_alert_listing_delisting = (
                settings.listing_delisting_alerts_enabled
                and announcement.kind in (AnnouncementKind.LISTING, AnnouncementKind.DELISTING)
            )
            should_alert_launchpool = (
                settings.launchpool_alerts_enabled
                and announcement.kind == AnnouncementKind.LAUNCHPOOL
            )
            should_alert_other = (
                settings.other_alerts_enabled
                and announcement.kind == AnnouncementKind.OTHER
                and (
                    settings.other_alerts_filter == "all"
                    or is_arbitrage_relevant_announcement(
                        announcement.title, announcement.title_zh, announcement.category,
                    )
                )
            )
            alert_status = (
                "pending"
                if (
                    announcement.exchange in alert_exchanges
                    or should_alert_listing_delisting
                    or should_alert_launchpool
                    or should_alert_other
                )
                else "muted"
            )
            watermark = source_watermarks[key[:2]]
            historical_sync = (
                bootstrap
                or watermark is None
                or _as_utc(announcement.published_at) < alert_cutoff
            )
            # Sources can publish older timestamps late or out of order. The
            # durable unique identity prevents replays; a newer publication
            # watermark does not prove that this announcement was already seen.
            if historical_sync and not should_alert_on_bootstrap and alert_status == "pending":
                alert_status = "muted"
            candidate = announcement.model_copy(update={"alert_status": alert_status})
            async with self._ingest_lock:
                duplicate = await self.repository.find_cross_source_duplicate(candidate)
                if duplicate is not None:
                    candidate = candidate.model_copy(update={
                        "alert_status": "duplicate", "event_reminder_status": "not_applicable",
                    })
                inserted = await self.repository.create_if_new(candidate)
            if inserted is not None and duplicate is not None:
                logger.info(
                    "announcement cross_source exchange=%s first_source=%s second_source=%s lead_seconds=%.1f",
                    inserted.exchange, duplicate.source, inserted.source,
                    (_as_utc(inserted.fetched_at) - _as_utc(duplicate.fetched_at)).total_seconds(),
                )
            if inserted is not None and inserted.alert_status == "pending":
                next_status = await self._send_alert(inserted)
                if next_status != inserted.alert_status:
                    inserted = inserted.model_copy(update={"alert_status": next_status})
                    await self.repository.update_alert_status(inserted.id, next_status)
            research_target = inserted
            if (
                research_target is None
                and self.asset_researcher is not None
                and not bootstrap
                and announcement.kind == AnnouncementKind.LISTING
            ):
                get_existing = getattr(self.repository, "get_by_identity", None)
                if get_existing is not None:
                    research_target = await get_existing(
                        exchange=announcement.exchange,
                        source=announcement.source,
                        announcement_id=announcement.announcement_id,
                    )

            if (
                research_target is not None
                and research_target.alert_status != "duplicate"
                and self.asset_researcher is not None
                and not bootstrap
                and research_target.kind == AnnouncementKind.LISTING
                and self._needs_asset_research(research_target)
            ):
                try:
                    asset_research = await self.asset_researcher(research_target)
                    if asset_research:
                        research_target = research_target.model_copy(
                            update={"asset_research": asset_research}
                        )
                        update_research = getattr(self.repository, "update_asset_research", None)
                        if update_research is not None:
                            await update_research(research_target.id, asset_research)
                        if inserted is not None:
                            inserted = research_target
                except Exception:
                    logger.exception("asset research failed for announcement id=%s", research_target.id)

            if inserted is None:
                continue
            created.append(inserted)
        return created

    @staticmethod
    def _needs_asset_research(announcement: ExchangeAnnouncement) -> bool:
        if not announcement.asset_research:
            return True
        return any(item.status == "not_found" for item in announcement.asset_research)

    async def process_due_event_reminders(self, settings: AnnouncementSettings) -> list[ExchangeAnnouncement]:
        if not settings.event_reminders_enabled:
            return []
        alert_exchanges = set(settings.alert_exchanges)
        if not alert_exchanges:
            return []
        now = self._now_fn()
        reminder_due_before = now + timedelta(minutes=settings.event_reminder_minutes_before)
        due_rows = await self.repository.list_due_event_reminders(
            exchanges=alert_exchanges,
            reminder_due_before=reminder_due_before,
            now=now,
        )
        reminded: list[ExchangeAnnouncement] = []
        for announcement in due_rows:
            status = await self._send_event_reminder(
                announcement,
                minutes_before=settings.event_reminder_minutes_before,
                now=now,
            )
            sent_at = now if status == "sent" else None
            await self.repository.update_event_reminder_status(
                announcement.id,
                status,
                sent_at=sent_at,
            )
            reminded.append(
                announcement.model_copy(
                    update={
                        "event_reminder_status": status,
                        "event_reminder_sent_at": sent_at,
                    }
                )
            )
        return reminded

    async def _send_alert(self, announcement: ExchangeAnnouncement) -> str:
        if self.alert_sender is None:
            return "skipped"
        started_at = time.monotonic()
        try:
            result = self.alert_sender(build_announcement_alert_message(announcement))
            if isawaitable(result):
                await result
        except Exception:
            logger.exception("announcement alert failed")
            return "failed"
        logger.info(
            "announcement alert sent exchange=%s source=%s id=%s published_to_send_seconds=%.1f send_seconds=%.1f",
            announcement.exchange,
            announcement.source,
            announcement.announcement_id,
            max(0.0, (_as_utc(self._now_fn()) - _as_utc(announcement.published_at)).total_seconds()),
            time.monotonic() - started_at,
        )
        return "sent"

    async def _send_event_reminder(
        self,
        announcement: ExchangeAnnouncement,
        *,
        minutes_before: int,
        now: datetime,
    ) -> str:
        if self.alert_sender is None:
            return "skipped"
        try:
            result = self.alert_sender(
                build_announcement_event_reminder_message(
                    announcement,
                    minutes_before=minutes_before,
                    now=now,
                )
            )
            if isawaitable(result):
                await result
        except Exception:
            logger.exception("announcement event reminder failed")
            return "failed"
        return "sent"


def default_announcement_provider(
    repository: AnnouncementRepository | None = None,
) -> MultiAnnouncementProvider:
    from app.core.config import get_settings
    from app.services.announcement_eqn import EqnAnnouncementProvider

    settings = get_settings()
    provider = MultiAnnouncementProvider(
        [
            BinanceAnnouncementProvider(),
            OKXAnnouncementProvider(),
            BybitAnnouncementProvider(),
            GateAnnouncementProvider(),
            BitgetAnnouncementProvider(),
            BitgetWebsiteAnnouncementProvider(),
            HyperliquidAnnouncementProvider(repository=repository),
            HyperliquidOfficialAnnouncementProvider(),
        ]
    )
    if settings.eqn_news_enabled:
        provider.providers.append(EqnAnnouncementProvider(
            poll_interval_seconds=settings.eqn_news_poll_seconds,
        ))
    return provider


async def run_announcement_loop(
    provider: MultiAnnouncementProvider,
    monitor: AnnouncementMonitor,
    settings_loader: SettingsLoader,
    stop_event: asyncio.Event,
    *,
    min_interval_seconds: float = 30.0,
    unchanged_flush_seconds: float = 120.0,
) -> None:
    await run_announcement_sources(
        provider.providers, monitor, settings_loader, stop_event,
        min_interval_seconds=min_interval_seconds,
        unchanged_flush_seconds=unchanged_flush_seconds,
    )


async def run_announcement_enrichment_loop(
    provider: MultiAnnouncementProvider,
    monitor: AnnouncementMonitor,
    settings_loader: SettingsLoader,
    stop_event: asyncio.Event,
    *,
    interval_seconds: float = 600.0,
    startup_delay_seconds: float = 60.0,
) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=startup_delay_seconds)
        return
    except TimeoutError:
        pass
    while not stop_event.is_set():
        try:
            settings = await settings_loader()
            if settings.enabled and settings.record_exchanges:
                bootstrap = not await monitor.repository.has_any()
                exchanges = set(settings.record_exchanges) - {"hyperliquid"}
                async for announcements in provider.fetch_batches(exchanges):
                    await monitor.process(announcements, settings, bootstrap=bootstrap)
        except Exception:
            beat("announcement-enrichment-loop", ok=False)
            logger.exception("announcement enrichment loop failed")
        else:
            beat("announcement-enrichment-loop", ok=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue


async def load_announcement_settings(settings_repo: SettingsRepository | None) -> AnnouncementSettings:
    if settings_repo is None:
        return AnnouncementSettings()
    get_settings = getattr(settings_repo, "get_announcement_settings", None)
    if get_settings is None:
        return AnnouncementSettings()
    return await get_settings()

"""Astro 卡片按需轻量 CEX BBO 增量刷新服务（Layer 2）。

核心护栏：
1. 仅服务白名单 CEX（binance / bybit / okx / bitget / aster），严禁对 Hyperliquid 发起任何 REST 请求。
2. 按需唤醒、空闲自动休眠：页面调用 touch() 续期 15s，超 15s 无访问自动休眠（0 HTTP、0 CPU）。
3. 纯内存有界缓存：去重目标上限 64（持仓/运行/靠前优先），BBO 缓存硬顶 128 键 LRU，纳入 cache_census。
4. 独立短超时 httpx.AsyncClient（1.8s / max_connections=16 / Semaphore(6)），单所 429/418/限频业务码/连续错误独立退避（15s→30s→60s），无感回退 SnapshotStore。
5. 不回写 SnapshotStore，不触发全量套利重算，严禁导入 ccxt。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import math
import re
from time import monotonic
from typing import TYPE_CHECKING, Any

import httpx

from app.exchanges.base import DEFAULT_HEADERS, parse_datetime_ms, parse_float
from app.runtime.supervisor import beat

if TYPE_CHECKING:
    from app.models.web_astro_cards import WebAstroCard

logger = logging.getLogger(__name__)

SUPPORTED_EXCHANGES: frozenset[str] = frozenset(
    {"binance", "bybit", "okx", "bitget", "aster"}
)
VALID_MARKET_TYPES: frozenset[str] = frozenset({"spot", "future"})
BACKOFF_SCHEDULE: tuple[float, ...] = (15.0, 30.0, 60.0)
MAX_RETRY_AFTER_SECONDS: float = 120.0
CONSECUTIVE_ERROR_BACKOFF_THRESHOLD: int = 2
SINGLE_SYMBOL_BATCH_THRESHOLD: int = 2

DEFAULT_POLL_INTERVAL_SECONDS: float = 1.5
DEFAULT_IDLE_TIMEOUT_SECONDS: float = 15.0
DEFAULT_QUOTE_MAX_AGE_SECONDS: float = 10.0
DEFAULT_REQUEST_TIMEOUT_SECONDS: float = 1.8
DEFAULT_MAX_TARGETS: int = 64
DEFAULT_MAX_CACHE_KEYS: int = 128
DEFAULT_MAX_CONCURRENCY: int = 6
DEFAULT_MAX_CONNECTIONS: int = 16
DEFAULT_INVALID_SPOT_TTL_SECONDS: float = 300.0
DEFAULT_MAX_INVALID_SPOT_SYMBOLS: int = 128
JSON_OFFLOAD_MIN_BYTES: int = 16_384

_RAW_SYMBOL_RE = re.compile(r"^[A-Za-z0-9._:-]{2,64}$")
_BITGET_RATELIMIT_CODES = frozenset({"40015", "429", "42999"})
_BITGET_INVALID_SYMBOL_CODES = frozenset({"40034", "40309", "400172"})
_OKX_INVALID_SYMBOL_CODES = frozenset({"51001"})
_BYBIT_INVALID_SYMBOL_CODES = frozenset({"10001"})

BboKey = tuple[str, str, str]  # (exchange, market_type, raw_symbol)


@dataclass(slots=True, frozen=True)
class LiveBboQuote:
    bid: float
    ask: float
    bid_size: float | None
    ask_size: float | None
    upstream_timestamp: datetime | None
    fetched_at: datetime
    received_mono: float


class _RateLimitError(Exception):
    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("rate_limited")
        self.retry_after = retry_after


class _InvalidSymbolError(Exception):
    def __init__(self, key: BboKey | None = None) -> None:
        super().__init__("invalid_symbol")
        self.key = key


class _ExchangeFetchError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _normalize_card_exchange(raw_exchange: str) -> str:
    venue = (raw_exchange or "").strip().lower().removeprefix("gc-")
    return {"hl": "hyperliquid", "bitgetr": "bitget"}.get(venue, venue)


def _valid_raw_symbol(raw_symbol: object) -> str | None:
    if not isinstance(raw_symbol, str):
        return None
    cleaned = raw_symbol.strip()
    if not cleaned or not _RAW_SYMBOL_RE.fullmatch(cleaned):
        return None
    return cleaned


def extract_live_bbo_targets(
    cards: Sequence[WebAstroCard],
    *,
    max_gate: int = DEFAULT_MAX_TARGETS,
    max_cex: int = DEFAULT_MAX_TARGETS,
) -> tuple[dict[str, list[str]], list[BboKey]]:
    """按持仓 > 运行中 > 非暂停 > 上游顺位提取存活腿的 Gate 白名单与 CEX 轮询目标。

    仅提取 raw_symbol_a / raw_symbol_b 非空的腿（已在 SnapshotStore 命中存活非过期行），
    避免把已下架或缺失行情的历史卡片送去无效轮询。
    """
    ordered = sorted(
        enumerate(cards),
        key=lambda item: (
            not item[1].holding,
            item[1].state != "running",
            item[1].state == "paused",
            item[1].upstream_order if item[1].upstream_order is not None else item[0],
            item[0],
        ),
    )
    gate_pins: dict[str, list[str]] = {"spot": [], "future": []}
    gate_seen: set[tuple[str, str]] = set()
    cex_targets: list[BboKey] = []
    cex_seen: set[BboKey] = set()

    for _, card in ordered:
        kind = (card.type or "FF").strip().upper()
        legs_meta = (
            (_normalize_card_exchange(card.buy_ex), "spot" if kind[0:1] == "S" else "future", card.raw_symbol_a),
            (_normalize_card_exchange(card.sell_ex), "spot" if kind[1:2] == "S" else "future", card.raw_symbol_b),
        )
        for exchange, market_type, raw_symbol in legs_meta:
            cleaned = _valid_raw_symbol(raw_symbol)
            if not cleaned:
                continue
            if exchange == "gate":
                if (
                    cleaned.endswith("_USDT")
                    and len(gate_seen) < max_gate
                    and (market_type, cleaned) not in gate_seen
                ):
                    gate_seen.add((market_type, cleaned))
                    gate_pins[market_type].append(cleaned)
            elif exchange in SUPPORTED_EXCHANGES:
                key: BboKey = (exchange, market_type, cleaned)
                if len(cex_targets) < max_cex and key not in cex_seen:
                    cex_seen.add(key)
                    cex_targets.append(key)

    return gate_pins, cex_targets


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
    except (ValueError, TypeError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def _positive_finite(value: Any) -> float | None:
    parsed = parse_float(value)
    if parsed is None or not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _build_quote(
    *,
    bid: Any,
    ask: Any,
    bid_size: Any,
    ask_size: Any,
    upstream_timestamp: datetime | None,
    fetched_at: datetime,
    received_mono: float,
) -> LiveBboQuote | None:
    bid_val = _positive_finite(bid)
    ask_val = _positive_finite(ask)
    if bid_val is None or ask_val is None or bid_val >= ask_val:
        return None
    return LiveBboQuote(
        bid=bid_val,
        ask=ask_val,
        bid_size=_positive_finite(bid_size),
        ask_size=_positive_finite(ask_size),
        upstream_timestamp=upstream_timestamp,
        fetched_at=fetched_at,
        received_mono=received_mono,
    )


class AstroCardLiveBboService:
    """按需轻量 CEX BBO 增量服务（1.5s 周期、15s 休眠、128 键 LRU、独立退避）。"""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        quote_max_age_seconds: float = DEFAULT_QUOTE_MAX_AGE_SECONDS,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        max_targets: int = DEFAULT_MAX_TARGETS,
        max_cache_keys: int = DEFAULT_MAX_CACHE_KEYS,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        invalid_spot_ttl_seconds: float = DEFAULT_INVALID_SPOT_TTL_SECONDS,
        max_invalid_spot_symbols: int = DEFAULT_MAX_INVALID_SPOT_SYMBOLS,
    ) -> None:
        self._external_client = client is not None
        self._client: httpx.AsyncClient | None = client
        self.poll_interval_seconds = max(0.2, float(poll_interval_seconds))
        self.idle_timeout_seconds = max(1.0, float(idle_timeout_seconds))
        self.quote_max_age_seconds = max(1.0, float(quote_max_age_seconds))
        self.request_timeout_seconds = max(0.3, float(request_timeout_seconds))
        self.max_targets = max(1, int(max_targets))
        self.max_cache_keys = max(1, int(max_cache_keys))
        self.max_connections = max(2, int(max_connections))
        self.invalid_spot_ttl_seconds = max(10.0, float(invalid_spot_ttl_seconds))
        self.max_invalid_spot_symbols = max(1, int(max_invalid_spot_symbols))

        self._semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._wake_event = asyncio.Event()
        self._closing = False
        self._sleeping = True
        self._last_touch_mono: float | None = None

        # 纳入 cache_census.py 显式路径盘点
        self._targets: list[BboKey] = []
        self._quotes: OrderedDict[BboKey, LiveBboQuote] = OrderedDict()
        self._invalid_targets: OrderedDict[BboKey, float] = OrderedDict()

        # 限频退避按交易所隔离；非限频错误退避按 (exchange, market_type) 隔离避免跨市场连坐
        self._exchange_failures: dict[str, int] = {}
        self._backoff_until: dict[str, float] = {}
        self._group_failures: dict[tuple[str, str], int] = {}
        self._group_backoff_until: dict[tuple[str, str], float] = {}
        self._poll_count: int = 0
        self._http_requests: int = 0
        self._error_count: int = 0
        self._last_poll_mono: float | None = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._closing:
            raise _ExchangeFetchError("service_closing")
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.request_timeout_seconds,
                headers=DEFAULT_HEADERS,
                limits=httpx.Limits(
                    max_connections=self.max_connections,
                    max_keepalive_connections=min(8, self.max_connections),
                ),
            )
            self._external_client = False
        return self._client

    def touch(self, targets: Iterable[BboKey], *, replace: bool = True) -> None:
        """续期 15s 活跃窗并更新目标集合（同步非阻塞，零 HTTP）。"""
        if self._closing:
            return
        normalized: list[BboKey] = []
        seen: set[BboKey] = set()
        for item in targets:
            if not isinstance(item, tuple) or len(item) != 3:
                continue
            exchange = str(item[0]).strip().lower()
            market_type = str(item[1]).strip().lower()
            raw_symbol = _valid_raw_symbol(item[2])
            if (
                exchange not in SUPPORTED_EXCHANGES
                or market_type not in VALID_MARKET_TYPES
                or not raw_symbol
            ):
                continue
            key: BboKey = (exchange, market_type, raw_symbol)
            if key not in seen:
                seen.add(key)
                normalized.append(key)
                if len(normalized) >= self.max_targets:
                    break

        if replace:
            self._targets = normalized
        else:
            merged: list[BboKey] = list(self._targets)
            existing = set(merged)
            new_keys = [key for key in normalized if key not in existing]
            if new_keys:
                keep = max(0, self.max_targets - len(new_keys))
                self._targets = (merged[:keep] + new_keys)[: self.max_targets]

        self._last_touch_mono = monotonic()
        if self._targets:
            self._wake_event.set()

    def get_fresh(
        self,
        exchange: str,
        market_type: str,
        raw_symbol: str,
        *,
        now_mono: float | None = None,
    ) -> LiveBboQuote | None:
        key: BboKey = (
            exchange.strip().lower(),
            str(market_type).strip().lower(),
            raw_symbol.strip(),
        )
        quote = self._quotes.get(key)
        if quote is None:
            return None
        current = monotonic() if now_mono is None else now_mono
        age = current - quote.received_mono
        if age < 0 or age > self.quote_max_age_seconds:
            self._quotes.pop(key, None)
            return None
        if not (math.isfinite(quote.bid) and math.isfinite(quote.ask) and 0 < quote.bid < quote.ask):
            self._quotes.pop(key, None)
            return None
        self._quotes.move_to_end(key)
        return quote

    def _put_quote(self, key: BboKey, quote: LiveBboQuote) -> None:
        self._quotes[key] = quote
        self._quotes.move_to_end(key)
        while len(self._quotes) > self.max_cache_keys:
            self._quotes.popitem(last=False)

    def _prune_expired_quotes(self, now_mono: float | None = None) -> None:
        current = monotonic() if now_mono is None else now_mono
        expired = [
            key
            for key, quote in self._quotes.items()
            if (current - quote.received_mono) > self.quote_max_age_seconds
            or (current - quote.received_mono) < 0
        ]
        for key in expired:
            self._quotes.pop(key, None)
        expired_invalid = [
            key
            for key, until in self._invalid_targets.items()
            if current >= until
        ]
        for key in expired_invalid:
            self._invalid_targets.pop(key, None)

    def _mark_invalid_target(self, key: BboKey, now_mono: float) -> None:
        self._invalid_targets[key] = now_mono + self.invalid_spot_ttl_seconds
        self._invalid_targets.move_to_end(key)
        while len(self._invalid_targets) > self.max_invalid_spot_symbols:
            self._invalid_targets.popitem(last=False)

    def _is_invalid_target(self, key: BboKey, now_mono: float) -> bool:
        until = self._invalid_targets.get(key)
        if until is None:
            return False
        if now_mono >= until:
            self._invalid_targets.pop(key, None)
            return False
        return True

    def _is_active(self, now_mono: float | None = None) -> bool:
        if not self._targets or self._last_touch_mono is None:
            return False
        current = monotonic() if now_mono is None else now_mono
        return (current - self._last_touch_mono) <= self.idle_timeout_seconds

    def _apply_rate_limit_backoff(
        self,
        exchange: str,
        *,
        now_mono: float,
        retry_after: float | None = None,
    ) -> None:
        failures = self._exchange_failures.get(exchange, 0) + 1
        self._exchange_failures[exchange] = failures
        idx = min(failures - 1, len(BACKOFF_SCHEDULE) - 1)
        delay = BACKOFF_SCHEDULE[max(0, idx)]
        if retry_after is not None:
            delay = max(delay, retry_after)
        self._backoff_until[exchange] = max(
            self._backoff_until.get(exchange, 0.0),
            now_mono + delay,
        )

    def _apply_group_error_backoff(
        self,
        group: tuple[str, str],
        *,
        now_mono: float,
    ) -> None:
        failures = self._group_failures.get(group, 0) + 1
        self._group_failures[group] = failures
        if failures >= CONSECUTIVE_ERROR_BACKOFF_THRESHOLD:
            idx = min(failures - CONSECUTIVE_ERROR_BACKOFF_THRESHOLD, len(BACKOFF_SCHEDULE) - 1)
            delay = BACKOFF_SCHEDULE[max(0, idx)]
            self._group_backoff_until[group] = max(
                self._group_backoff_until.get(group, 0.0),
                now_mono + delay,
            )

    async def _get_json(self, url: str, *, params: dict[str, str] | None = None) -> Any:
        client = self._ensure_client()
        async with self._semaphore:
            self._http_requests += 1
            try:
                response = await client.get(url, params=params)
            except httpx.HTTPError as exc:
                raise _ExchangeFetchError(type(exc).__name__) from exc

        status = response.status_code
        if status in (418, 429):
            raise _RateLimitError(_parse_retry_after(response.headers.get("retry-after")))
        if status >= 400:
            raise _ExchangeFetchError(f"HTTP {status}", status_code=status)
        content = getattr(response, "content", None)
        try:
            if isinstance(content, (bytes, bytearray)):
                if len(content) >= JSON_OFFLOAD_MIN_BYTES:
                    return await asyncio.to_thread(json.loads, content)
                return json.loads(content)
            return response.json()
        except (ValueError, UnicodeDecodeError):
            # 显式清空大体积响应引用并断链，防止 JSONDecodeError.doc 持有 1-2MB 原始文本
            content = None
            raise _ExchangeFetchError("invalid_json") from None

    async def _fetch_binance(self, market_type: str, symbols: list[str]) -> dict[BboKey, LiveBboQuote]:
        if market_type == "future":
            base = "https://fapi.binance.com/fapi/v1/ticker/bookTicker"
            if len(symbols) == 1:
                try:
                    payload = await self._get_json(base, params={"symbol": symbols[0]})
                except _ExchangeFetchError as exc:
                    if exc.status_code == 400:
                        self._mark_invalid_target(("binance", market_type, symbols[0]), monotonic())
                        return {}
                    raise
            else:
                payload = await self._get_json(base)
            return self._parse_binance_or_aster("binance", market_type, payload, set(symbols))

        base = "https://data-api.binance.vision/api/v3/ticker/bookTicker"
        if len(symbols) == 1:
            try:
                payload = await self._get_json(base, params={"symbol": symbols[0]})
            except _ExchangeFetchError as exc:
                if exc.status_code == 400:
                    self._mark_invalid_target(("binance", market_type, symbols[0]), monotonic())
                    return {}
                raise
            return self._parse_binance_or_aster("binance", market_type, payload, set(symbols))

        compact = json.dumps(symbols, separators=(",", ":"))
        try:
            payload = await self._get_json(base, params={"symbols": compact})
            return self._parse_binance_or_aster("binance", market_type, payload, set(symbols))
        except _ExchangeFetchError as exc:
            if exc.status_code != 400:
                raise
            # 单币失效导致整批 symbols 400：降级 1 次全量并仅按原始响应 symbol 集合标记不存在符号
            full_payload = await self._get_json(base)
            wanted = set(symbols)
            parsed = self._parse_binance_or_aster("binance", market_type, full_payload, wanted)
            if isinstance(full_payload, list):
                listed_symbols = {
                    item["symbol"]
                    for item in full_payload
                    if isinstance(item, dict) and isinstance(item.get("symbol"), str)
                }
                now_after = monotonic()
                for missing in wanted - listed_symbols:
                    self._mark_invalid_target(("binance", market_type, missing), now_after)
            return parsed

    async def _fetch_aster(self, market_type: str, symbols: list[str]) -> dict[BboKey, LiveBboQuote]:
        base = (
            "https://sapi.asterdex.com/api/v1/ticker/bookTicker"
            if market_type == "spot"
            else "https://fapi.asterdex.com/fapi/v1/ticker/bookTicker"
        )
        if len(symbols) == 1:
            try:
                payload = await self._get_json(base, params={"symbol": symbols[0]})
            except _ExchangeFetchError as exc:
                if exc.status_code == 400:
                    self._mark_invalid_target(("aster", market_type, symbols[0]), monotonic())
                    return {}
                raise
        else:
            payload = await self._get_json(base)
        return self._parse_binance_or_aster("aster", market_type, payload, set(symbols))

    @staticmethod
    def _parse_binance_or_aster(
        exchange: str,
        market_type: str,
        payload: Any,
        wanted: set[str],
    ) -> dict[BboKey, LiveBboQuote]:
        rows = [payload] if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        fetched_at = datetime.now(UTC)
        received_mono = monotonic()
        out: dict[BboKey, LiveBboQuote] = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            sym = item.get("symbol")
            if not isinstance(sym, str) or sym not in wanted:
                continue
            q = _build_quote(
                bid=item.get("bidPrice"),
                ask=item.get("askPrice"),
                bid_size=item.get("bidQty"),
                ask_size=item.get("askQty"),
                upstream_timestamp=parse_datetime_ms(item.get("time")),
                fetched_at=fetched_at,
                received_mono=received_mono,
            )
            if q is not None:
                out[(exchange, market_type, sym)] = q
        return out

    async def _fetch_bybit(self, market_type: str, symbols: list[str]) -> dict[BboKey, LiveBboQuote]:
        category = "spot" if market_type == "spot" else "linear"
        url = "https://api.bybit.com/v5/market/tickers"
        if len(symbols) <= SINGLE_SYMBOL_BATCH_THRESHOLD:
            payloads = await asyncio.gather(
                *(self._get_json(url, params={"category": category, "symbol": sym}) for sym in symbols),
                return_exceptions=True,
            )
            return self._merge_single_payloads(
                "bybit",
                market_type,
                symbols,
                payloads,
                lambda payload, sym: self._parse_bybit_payload(market_type, payload, {sym}, single_symbol=sym),
            )
        payload = await self._get_json(url, params={"category": category})
        return self._parse_bybit_payload(market_type, payload, set(symbols))

    @staticmethod
    def _parse_bybit_payload(
        market_type: str,
        payload: Any,
        wanted: set[str],
        *,
        single_symbol: str | None = None,
    ) -> dict[BboKey, LiveBboQuote]:
        if not isinstance(payload, dict):
            raise _ExchangeFetchError("bybit_invalid_payload")
        ret_code = payload.get("retCode")
        if str(ret_code) == "10006":
            raise _RateLimitError()
        if single_symbol is not None and str(ret_code) in _BYBIT_INVALID_SYMBOL_CODES:
            raise _InvalidSymbolError(("bybit", market_type, single_symbol))
        if ret_code not in (0, "0"):
            raise _ExchangeFetchError(f"bybit_retCode_{ret_code}")
        result = payload.get("result")
        rows = result.get("list") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            return {}
        fetched_at = datetime.now(UTC)
        received_mono = monotonic()
        upstream_ts = parse_datetime_ms(payload.get("time"))
        out: dict[BboKey, LiveBboQuote] = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            sym = item.get("symbol")
            if not isinstance(sym, str) or sym not in wanted:
                continue
            q = _build_quote(
                bid=item.get("bid1Price"),
                ask=item.get("ask1Price"),
                bid_size=item.get("bid1Size"),
                ask_size=item.get("ask1Size"),
                upstream_timestamp=upstream_ts,
                fetched_at=fetched_at,
                received_mono=received_mono,
            )
            if q is not None:
                out[("bybit", market_type, sym)] = q
        return out

    async def _fetch_okx(self, market_type: str, symbols: list[str]) -> dict[BboKey, LiveBboQuote]:
        if len(symbols) <= SINGLE_SYMBOL_BATCH_THRESHOLD:
            url = "https://www.okx.com/api/v5/market/ticker"
            payloads = await asyncio.gather(
                *(self._get_json(url, params={"instId": sym}) for sym in symbols),
                return_exceptions=True,
            )
            return self._merge_single_payloads(
                "okx",
                market_type,
                symbols,
                payloads,
                lambda payload, sym: self._parse_okx_payload(market_type, payload, {sym}, single_symbol=sym),
            )
        inst_type = "SPOT" if market_type == "spot" else "SWAP"
        payload = await self._get_json(
            "https://www.okx.com/api/v5/market/tickers",
            params={"instType": inst_type},
        )
        return self._parse_okx_payload(market_type, payload, set(symbols))

    @staticmethod
    def _parse_okx_payload(
        market_type: str,
        payload: Any,
        wanted: set[str],
        *,
        single_symbol: str | None = None,
    ) -> dict[BboKey, LiveBboQuote]:
        if not isinstance(payload, dict):
            raise _ExchangeFetchError("okx_invalid_payload")
        code = str(payload.get("code", ""))
        if code == "50011":
            raise _RateLimitError()
        if single_symbol is not None and code in _OKX_INVALID_SYMBOL_CODES:
            raise _InvalidSymbolError(("okx", market_type, single_symbol))
        if code != "0":
            raise _ExchangeFetchError(f"okx_code_{code}")
        rows = payload.get("data")
        if not isinstance(rows, list):
            return {}
        fetched_at = datetime.now(UTC)
        received_mono = monotonic()
        out: dict[BboKey, LiveBboQuote] = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            sym = item.get("instId")
            if not isinstance(sym, str) or sym not in wanted:
                continue
            q = _build_quote(
                bid=item.get("bidPx"),
                ask=item.get("askPx"),
                bid_size=item.get("bidSz"),
                ask_size=item.get("askSz"),
                upstream_timestamp=parse_datetime_ms(item.get("ts")),
                fetched_at=fetched_at,
                received_mono=received_mono,
            )
            if q is not None:
                out[("okx", market_type, sym)] = q
        return out

    async def _fetch_bitget(self, market_type: str, symbols: list[str]) -> dict[BboKey, LiveBboQuote]:
        if market_type == "spot":
            url = "https://api.bitget.com/api/v2/spot/market/tickers"
            if len(symbols) <= SINGLE_SYMBOL_BATCH_THRESHOLD:
                payloads = await asyncio.gather(
                    *(self._get_json(url, params={"symbol": sym}) for sym in symbols),
                    return_exceptions=True,
                )
                return self._merge_single_payloads(
                    "bitget",
                    market_type,
                    symbols,
                    payloads,
                    lambda payload, sym: self._parse_bitget_payload(market_type, payload, {sym}, single_symbol=sym),
                )
            payload = await self._get_json(url)
            return self._parse_bitget_payload(market_type, payload, set(symbols))

        if len(symbols) <= SINGLE_SYMBOL_BATCH_THRESHOLD:
            url = "https://api.bitget.com/api/v2/mix/market/ticker"
            payloads = await asyncio.gather(
                *(
                    self._get_json(url, params={"productType": "USDT-FUTURES", "symbol": sym})
                    for sym in symbols
                ),
                return_exceptions=True,
            )
            return self._merge_single_payloads(
                "bitget",
                market_type,
                symbols,
                payloads,
                lambda payload, sym: self._parse_bitget_payload(market_type, payload, {sym}, single_symbol=sym),
            )
        payload = await self._get_json(
            "https://api.bitget.com/api/v2/mix/market/tickers",
            params={"productType": "USDT-FUTURES"},
        )
        return self._parse_bitget_payload(market_type, payload, set(symbols))

    @staticmethod
    def _parse_bitget_payload(
        market_type: str,
        payload: Any,
        wanted: set[str],
        *,
        single_symbol: str | None = None,
    ) -> dict[BboKey, LiveBboQuote]:
        if not isinstance(payload, dict):
            raise _ExchangeFetchError("bitget_invalid_payload")
        code = str(payload.get("code", ""))
        if code in _BITGET_RATELIMIT_CODES:
            raise _RateLimitError()
        if single_symbol is not None and code in _BITGET_INVALID_SYMBOL_CODES:
            raise _InvalidSymbolError(("bitget", market_type, single_symbol))
        if code != "00000":
            raise _ExchangeFetchError(f"bitget_code_{code}")
        raw_data = payload.get("data")
        if isinstance(raw_data, dict):
            rows = [raw_data]
        elif isinstance(raw_data, list):
            rows = raw_data
        else:
            return {}
        fetched_at = datetime.now(UTC)
        received_mono = monotonic()
        payload_ts = parse_datetime_ms(payload.get("requestTime") or payload.get("ts"))
        out: dict[BboKey, LiveBboQuote] = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            sym = item.get("symbol")
            if not isinstance(sym, str) or sym not in wanted:
                continue
            item_ts = parse_datetime_ms(item.get("ts")) or payload_ts
            q = _build_quote(
                bid=item.get("bidPr") or item.get("bid"),
                ask=item.get("askPr") or item.get("ask"),
                bid_size=item.get("bidSz"),
                ask_size=item.get("askSz"),
                upstream_timestamp=item_ts,
                fetched_at=fetched_at,
                received_mono=received_mono,
            )
            if q is not None:
                out[("bitget", market_type, sym)] = q
        return out

    def _merge_single_payloads(
        self,
        exchange: str,
        market_type: str,
        symbols: Sequence[str],
        payloads: Sequence[Any],
        parser,
    ) -> dict[BboKey, LiveBboQuote]:
        merged: dict[BboKey, LiveBboQuote] = {}
        rate_limit_exc: _RateLimitError | None = None
        first_error: Exception | None = None
        any_handled = False
        now_mono = monotonic()
        for sym, item in zip(symbols, payloads, strict=True):
            if isinstance(item, _RateLimitError):
                rate_limit_exc = item
                continue
            if isinstance(item, _ExchangeFetchError) and item.status_code == 400:
                self._mark_invalid_target((exchange, market_type, sym), now_mono)
                any_handled = True
                continue
            if isinstance(item, Exception):
                if first_error is None:
                    first_error = item
                continue
            try:
                parsed = parser(item, sym)
            except _RateLimitError as exc:
                rate_limit_exc = exc
                continue
            except _InvalidSymbolError as exc:
                self._mark_invalid_target(exc.key or (exchange, market_type, sym), now_mono)
                any_handled = True
                continue
            except Exception as exc:  # noqa: BLE001
                if first_error is None:
                    first_error = exc
                continue
            any_handled = True
            merged.update(parsed)
        if rate_limit_exc is not None:
            raise rate_limit_exc
        if not any_handled and first_error is not None:
            raise first_error
        return merged

    async def _fetch_group(
        self,
        exchange: str,
        market_type: str,
        symbols: list[str],
    ) -> dict[BboKey, LiveBboQuote]:
        if exchange == "binance":
            return await self._fetch_binance(market_type, symbols)
        if exchange == "bybit":
            return await self._fetch_bybit(market_type, symbols)
        if exchange == "okx":
            return await self._fetch_okx(market_type, symbols)
        if exchange == "bitget":
            return await self._fetch_bitget(market_type, symbols)
        if exchange == "aster":
            return await self._fetch_aster(market_type, symbols)
        return {}

    async def poll_once(self) -> int:
        """执行一轮按所分组的轻量 BBO 刷新，返回本轮写入缓存条数。"""
        now_mono = monotonic()
        self._prune_expired_quotes(now_mono)
        if not self._targets or self._closing:
            return 0

        grouped: dict[tuple[str, str], list[str]] = {}
        for key in self._targets:
            exchange, market_type, raw_symbol = key
            if now_mono < self._backoff_until.get(exchange, 0.0):
                continue
            if now_mono < self._group_backoff_until.get((exchange, market_type), 0.0):
                continue
            if self._is_invalid_target(key, now_mono):
                continue
            grouped.setdefault((exchange, market_type), []).append(raw_symbol)

        if not grouped:
            self._poll_count += 1
            self._last_poll_mono = now_mono
            return 0

        keys = list(grouped.keys())
        results = await asyncio.gather(
            *(self._fetch_group(ex, mt, grouped[(ex, mt)]) for ex, mt in keys),
            return_exceptions=True,
        )

        # 限频按整所聚合（防止 spot 成功洗白同所 future 429）；非限频错误按 (exchange, market_type) 独立隔离
        exchange_rl: dict[str, dict[str, Any]] = {}
        group_outcome: dict[tuple[str, str], str] = {}
        updated = 0
        for group_key, result in zip(keys, results, strict=True):
            exchange, _market_type = group_key
            rl_summary = exchange_rl.setdefault(
                exchange,
                {"ok": False, "rate_limited": False, "retry_after": None},
            )
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, _RateLimitError):
                rl_summary["rate_limited"] = True
                if result.retry_after is not None:
                    prev = rl_summary["retry_after"]
                    rl_summary["retry_after"] = (
                        result.retry_after if prev is None else max(prev, result.retry_after)
                    )
                self._error_count += 1
            elif isinstance(result, Exception):
                group_outcome[group_key] = "err"
                self._error_count += 1
                logger.debug(
                    "AstroCardLiveBbo fetch failed group=%s err=%s",
                    group_key,
                    type(result).__name__,
                )
            else:
                rl_summary["ok"] = True
                group_outcome[group_key] = "ok"
                for quote_key, quote_val in result.items():
                    self._put_quote(quote_key, quote_val)
                    updated += 1

        done_mono = monotonic()
        for exchange, rl_summary in exchange_rl.items():
            if rl_summary["rate_limited"]:
                self._apply_rate_limit_backoff(
                    exchange,
                    now_mono=done_mono,
                    retry_after=rl_summary["retry_after"],
                )
            elif rl_summary["ok"]:
                self._exchange_failures[exchange] = 0

        for group_key, outcome in group_outcome.items():
            if outcome == "err":
                self._apply_group_error_backoff(group_key, now_mono=done_mono)
            elif outcome == "ok":
                self._group_failures[group_key] = 0

        self._poll_count += 1
        self._last_poll_mono = done_mono
        return updated

    async def _wait_wake_or_stop(self, stop_event: asyncio.Event) -> None:
        wake_task = asyncio.create_task(self._wake_event.wait())
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            await asyncio.wait((wake_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (wake_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(wake_task, stop_task, return_exceptions=True)

    async def run(self, stop_event: asyncio.Event) -> None:
        """按需唤醒、1.5s 周期轮询、15s 无访问自动零开销休眠主循环。"""
        try:
            while not stop_event.is_set() and not self._closing:
                # 先 clear 再判空闲，彻底消除 Check-Then-Clear 丢失唤醒竞态
                self._wake_event.clear()
                if not self._is_active():
                    self._sleeping = True
                    self._prune_expired_quotes()
                    await self._wait_wake_or_stop(stop_event)
                    continue

                self._sleeping = False
                started = monotonic()
                ok = True
                try:
                    await self.poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - 单轮异常绝不杀死后台循环
                    ok = False
                    self._error_count += 1
                    logger.warning("AstroCardLiveBbo poll_once unexpected error", exc_info=True)
                beat("astro-card-live-bbo", ok)

                elapsed = monotonic() - started
                sleep_for = max(0.05, self.poll_interval_seconds - elapsed)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_for)
                except TimeoutError:
                    pass
        finally:
            self._sleeping = True

    async def aclose(self) -> None:
        self._closing = True
        self._wake_event.set()
        if self._client is not None and not self._external_client and not self._client.is_closed:
            await self._client.aclose()
        if not self._external_client:
            self._client = None

    def status(self) -> dict[str, Any]:
        now = monotonic()
        backoff_remaining = {
            ex: round(until - now, 1)
            for ex, until in self._backoff_until.items()
            if until > now
        }
        group_backoff_remaining = {
            f"{ex}:{mt}": round(until - now, 1)
            for (ex, mt), until in self._group_backoff_until.items()
            if until > now
        }
        return {
            "sleeping": self._sleeping,
            "active": self._is_active(now),
            "targets_count": len(self._targets),
            "quotes_count": len(self._quotes),
            "invalid_targets_count": len(self._invalid_targets),
            "poll_count": self._poll_count,
            "http_requests": self._http_requests,
            "error_count": self._error_count,
            "backoff_remaining_s": backoff_remaining,
            "group_backoff_remaining_s": group_backoff_remaining,
            "last_touch_age_s": (
                round(max(0.0, now - self._last_touch_mono), 1)
                if self._last_touch_mono is not None
                else None
            ),
        }

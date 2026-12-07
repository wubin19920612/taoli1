"""轻量只读永续参考行情提供器：支持 Binance / OKX 的 BBO 与资金费单飞压缩缓存。"""

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass as std_dataclass
from dataclasses import field
from decimal import Decimal
from math import isfinite
from typing import Any
from zlib import error as ZlibError

import httpx

from app.exchanges.base import DEFAULT_HEADERS, DEFAULT_LIMITS, DEFAULT_TIMEOUT
from app.models.options_arb import PerpLegSummary, PerpSnapshot
from app.services.options.common import parse_float, parse_int, parse_positive_decimal
from app.services.options.providers.base import (
    CacheCodec,
    OptionsUpstreamError,
    UnsupportedMarket,
)

BINANCE_BOOK_TICKER_URL = "https://fapi.binance.com/fapi/v1/ticker/bookTicker"
BINANCE_PREMIUM_INDEX_URL = "https://fapi.binance.com/fapi/v1/premiumIndex"
BINANCE_FUNDING_INFO_URL = "https://fapi.binance.com/fapi/v1/fundingInfo"
OKX_TICKER_URL = "https://www.okx.com/api/v5/market/ticker"
OKX_FUNDING_RATE_URL = "https://www.okx.com/api/v5/public/funding-rate"

HOUR_MS = 3_600_000
MAX_FUTURE_TS_SKEW_MS = 300_000  # 允许最大 5 分钟时钟偏斜，防止上游未来时间戳伪造新鲜度
SNAPSHOT_TTL_SECONDS = 12.0
FORCE_COOLDOWN_SECONDS = 3.0
STALE_GRACE_SECONDS = 60.0
STALE_MAX_AGE_SECONDS = SNAPSHOT_TTL_SECONDS + STALE_GRACE_SECONDS  # TTL 到期后再宽限 60s（共 72s）
FUNDING_INFO_TTL_SECONDS = 300.0
DEFAULT_BINANCE_FUNDING_INTERVAL_HOURS = 8
VALID_FUNDING_INTERVAL_HOURS = frozenset({1, 2, 4, 6, 8, 12, 24})
MAX_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_ABS_FUNDING_RATE = 1.0
PERP_REQUEST_HEADERS = {"Accept-Encoding": "identity"}

PERP_SNAPSHOT_CODEC = CacheCodec(PerpSnapshot)
FUNDING_INFO_CODEC = CacheCodec(dict[str, int | None])


@std_dataclass(slots=True)
class _CacheSlot:
    """独立单飞与 zlib 压缩缓存槽位。"""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    payload: bytes | None = None
    data_completed: float = float("-inf")
    completed: float = float("-inf")
    error: str | None = None
    generation: int = 0


def calc_funding_apr_pct(
    funding_rate: float | None,
    funding_interval_hours: int | None,
) -> float | None:
    """按精确资金费周期计算单期外推参考年化百分比；缺参数时返回 None。"""
    if (
        funding_rate is None
        or funding_interval_hours is None
        or isinstance(funding_interval_hours, bool)
        or funding_interval_hours <= 0
    ):
        return None
    if not isfinite(funding_rate):
        return None
    apr = funding_rate * (24.0 / funding_interval_hours) * 365.0 * 100.0
    return apr if isfinite(apr) else None


def _expected_perp_symbol(exchange: str, underlying: str) -> str:
    if exchange == "binance":
        return f"{underlying}USDT"
    return f"{underlying}-USDT-SWAP"


def _clear_slot_payload(slot: _CacheSlot) -> None:
    """清空槽位中的损坏或过龄缓存数据与数据完成时间，保留错误冷却状态。"""
    slot.payload = None
    slot.data_completed = float("-inf")


def _is_valid_optional_positive_decimal(value: Any) -> bool:
    if value is None:
        return True
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _is_valid_optional_finite_float(value: Any) -> bool:
    if value is None:
        return True
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _is_valid_optional_positive_int(value: Any) -> bool:
    if value is None:
        return True
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_valid_snapshot(snap: Any, *, exchange: str, underlying: str) -> bool:
    """校验永续快照的合约身份、有效非倒挂盘口与数值合法性。"""
    if not isinstance(snap, PerpSnapshot):
        return False
    if (
        snap.exchange != exchange
        or snap.underlying != underlying
        or snap.symbol != _expected_perp_symbol(exchange, underlying)
    ):
        return False
    if (
        not isinstance(snap.bid, Decimal)
        or not isinstance(snap.ask, Decimal)
        or not snap.bid.is_finite()
        or not snap.ask.is_finite()
        or snap.bid <= 0
        or snap.ask <= 0
        or snap.bid > snap.ask
    ):
        return False
    if not (
        _is_valid_optional_positive_decimal(snap.mark_price)
        and _is_valid_optional_positive_decimal(snap.index_price)
        and _is_valid_optional_positive_decimal(snap.last_price)
    ):
        return False
    if not (
        _is_valid_optional_finite_float(snap.funding_rate)
        and _is_valid_optional_finite_float(snap.funding_apr_pct)
    ):
        return False
    if not (
        _is_valid_optional_positive_int(snap.bbo_as_of_ms)
        and _is_valid_optional_positive_int(snap.funding_as_of_ms)
        and _is_valid_optional_positive_int(snap.next_funding_time_ms)
    ):
        return False
    return not (
        snap.funding_interval_hours is not None
        and (
            isinstance(snap.funding_interval_hours, bool)
            or not isinstance(snap.funding_interval_hours, int)
            or snap.funding_interval_hours not in VALID_FUNDING_INTERVAL_HOURS
        )
    )


def _load_cached_snapshot(
    slot: _CacheSlot,
    *,
    exchange: str,
    underlying: str,
) -> tuple[PerpSnapshot, PerpLegSummary] | None:
    """在槽锁内解包、校验并转换为摘要；任一步失败即清槽自愈返回 None。"""
    if slot.payload is None:
        return None
    try:
        snap = PERP_SNAPSHOT_CODEC.unpack(slot.payload)
    except (ZlibError, ValueError, TypeError):
        _clear_slot_payload(slot)
        return None
    if not _is_valid_snapshot(snap, exchange=exchange, underlying=underlying):
        _clear_slot_payload(slot)
        return None
    try:
        summary = snap.to_summary()
    except Exception:  # noqa: BLE001 - 摘要转换失败视为损坏缓存，清槽自愈
        _clear_slot_payload(slot)
        return None
    return snap, summary


def _load_cached_funding_info(
    slot: _CacheSlot,
    *,
    allowed_symbols: frozenset[str],
) -> dict[str, int | None] | None:
    """在槽锁内解包并校验 Binance fundingInfo 压缩缓存；损坏时清槽自愈。"""
    if slot.payload is None:
        return None
    try:
        cached = FUNDING_INFO_CODEC.unpack(slot.payload)
    except (ZlibError, ValueError, TypeError):
        _clear_slot_payload(slot)
        return None
    if not isinstance(cached, dict):
        _clear_slot_payload(slot)
        return None
    for sym, hours in cached.items():
        if sym not in allowed_symbols:
            _clear_slot_payload(slot)
            return None
        if hours is not None and (
            isinstance(hours, bool)
            or not isinstance(hours, int)
            or hours not in VALID_FUNDING_INTERVAL_HOURS
        ):
            _clear_slot_payload(slot)
            return None
    return cached


def _with_stale_warning(
    base_warnings: tuple[str, ...],
    exchange: str,
    underlying: str,
    error: str,
) -> tuple[str, ...]:
    msg = f"{exchange.upper()} {underlying} 永续参考行情刷新失败，已降级使用历史缓存（{error}）"
    if msg in base_warnings:
        return base_warnings
    return (*base_warnings, msg)


def _parse_funding_rate(value: Any) -> float | None:
    rate = parse_float(value)
    if rate is None or not isfinite(rate) or abs(rate) > MAX_ABS_FUNDING_RATE:
        return None
    return rate


def _parse_positive_ts(value: Any) -> int | None:
    ts = parse_int(value)
    return ts if ts is not None and ts > 0 else None


def _parse_upstream_ts(value: Any, *, fetch_now_ms: int) -> int | None:
    """解析上游行情/资金费时间戳；缺失、非正或超前未来超过 5 分钟一律返回 None。"""
    ts = _parse_positive_ts(value)
    if ts is None or ts > fetch_now_ms + MAX_FUTURE_TS_SKEW_MS:
        return None
    return ts


def _extract_okx_row(envelope: Any, *, symbol: str, label: str) -> dict[str, Any]:
    """校验 OKX 响应信封 `code == "0"` 并严格精确匹配 `instId == symbol`。"""
    if not isinstance(envelope, dict) or envelope.get("code") != "0":
        raise OptionsUpstreamError(f"{label} 响应状态异常")
    rows = envelope.get("data")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise OptionsUpstreamError(f"{label} 数据格式无效")
    matched = next(
        (
            row
            for row in rows
            if isinstance(row.get("instId"), str) and row.get("instId") == symbol
        ),
        None,
    )
    if matched is None:
        raise OptionsUpstreamError(f"{label} 未返回匹配合约 {symbol}")
    return matched


def _parse_binance_book_ticker(
    raw: Any,
    *,
    symbol: str,
    fetch_now_ms: int,
) -> tuple[Decimal, Decimal, int | None]:
    if not isinstance(raw, dict):
        raise OptionsUpstreamError(f"Binance {symbol} bookTicker 响应格式无效")
    raw_symbol = raw.get("symbol")
    if not isinstance(raw_symbol, str) or raw_symbol != symbol:
        raise OptionsUpstreamError(f"Binance bookTicker 返回合约缺失或不匹配：{raw_symbol}")
    bid = parse_positive_decimal(raw.get("bidPrice"))
    ask = parse_positive_decimal(raw.get("askPrice"))
    if bid is None or ask is None or bid > ask:
        raise OptionsUpstreamError(f"Binance {symbol} 永续 BBO 缺失或盘口倒挂")
    bbo_as_of_ms = _parse_upstream_ts(raw.get("time"), fetch_now_ms=fetch_now_ms)
    return bid, ask, bbo_as_of_ms


def _parse_binance_premium_index(
    raw: Any,
    *,
    symbol: str,
    fetch_now_ms: int,
) -> tuple[Decimal | None, Decimal | None, float | None, int | None, int | None, str | None]:
    if not isinstance(raw, dict):
        raise OptionsUpstreamError(f"Binance {symbol} premiumIndex 响应格式无效")
    if raw.get("code") is not None and "lastFundingRate" not in raw:
        raise OptionsUpstreamError(f"Binance {symbol} premiumIndex 响应异常")
    raw_symbol = raw.get("symbol")
    if not isinstance(raw_symbol, str) or raw_symbol != symbol:
        raise OptionsUpstreamError(f"Binance premiumIndex 返回合约缺失或不匹配：{raw_symbol}")

    mark_price = parse_positive_decimal(raw.get("markPrice"))
    index_price = parse_positive_decimal(raw.get("indexPrice"))
    funding_rate = _parse_funding_rate(raw.get("lastFundingRate"))
    next_funding_time_ms = _parse_positive_ts(raw.get("nextFundingTime"))
    warning: str | None = None
    if funding_rate is None:
        funding_as_of_ms = None
        warning = f"Binance {symbol} 资金费率字段缺失或无效，已跳过资金费年化"
    else:
        funding_as_of_ms = _parse_upstream_ts(raw.get("time"), fetch_now_ms=fetch_now_ms)
    return (
        mark_price,
        index_price,
        funding_rate,
        funding_as_of_ms,
        next_funding_time_ms,
        warning,
    )


def _parse_binance_funding_info(
    raw: Any,
    *,
    allowed_symbols: frozenset[str],
) -> dict[str, int | None]:
    """裁剪全量 fundingInfo；区分受支持标的缺省（不在键中）与周期坏值（值为 None）。"""
    if not isinstance(raw, list):
        raise OptionsUpstreamError("Binance fundingInfo 响应格式无效")
    intervals: dict[str, int | None] = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        sym = row.get("symbol")
        if not isinstance(sym, str) or sym not in allowed_symbols:
            continue
        hours = parse_int(row.get("fundingIntervalHours"))
        parsed_hours = (
            hours if hours is not None and hours in VALID_FUNDING_INTERVAL_HOURS else None
        )
        if sym in intervals and intervals[sym] != parsed_hours:
            intervals[sym] = None
        else:
            intervals[sym] = parsed_hours
    return intervals


def _parse_okx_ticker(
    envelope: Any,
    *,
    symbol: str,
    fetch_now_ms: int,
) -> tuple[Decimal, Decimal, Decimal | None, int | None]:
    row = _extract_okx_row(envelope, symbol=symbol, label=f"OKX {symbol} ticker")
    bid = parse_positive_decimal(row.get("bidPx"))
    ask = parse_positive_decimal(row.get("askPx"))
    if bid is None or ask is None or bid > ask:
        raise OptionsUpstreamError(f"OKX {symbol} 永续 BBO 缺失或盘口倒挂")
    last_price = parse_positive_decimal(row.get("last"))
    bbo_as_of_ms = _parse_upstream_ts(row.get("ts"), fetch_now_ms=fetch_now_ms)
    return bid, ask, last_price, bbo_as_of_ms


def _parse_okx_funding(
    envelope: Any,
    *,
    symbol: str,
    fetch_now_ms: int,
) -> tuple[float | None, int | None, int | None, int | None, str | None]:
    row = _extract_okx_row(envelope, symbol=symbol, label=f"OKX {symbol} funding-rate")
    funding_rate = _parse_funding_rate(row.get("fundingRate"))
    funding_time_ms = _parse_positive_ts(row.get("fundingTime"))
    next_funding_time_raw = _parse_positive_ts(row.get("nextFundingTime"))

    # OKX fundingTime 为当前资金费率对应的即将结算时刻，nextFundingTime 为再下一期结算时刻。
    resolved_next_funding_ms = funding_time_ms or next_funding_time_raw
    interval_hours: int | None = None
    if (
        funding_time_ms is not None
        and next_funding_time_raw is not None
        and next_funding_time_raw > funding_time_ms
    ):
        diff_ms = next_funding_time_raw - funding_time_ms
        if diff_ms % HOUR_MS == 0:
            hours = diff_ms // HOUR_MS
            if hours in VALID_FUNDING_INTERVAL_HOURS:
                interval_hours = hours

    warning: str | None = None
    if funding_rate is None:
        funding_as_of_ms = None
        warning = f"OKX {symbol} 资金费率字段缺失或无效，已跳过资金费年化"
    else:
        funding_as_of_ms = _parse_upstream_ts(row.get("ts"), fetch_now_ms=fetch_now_ms)
        if interval_hours is None:
            warning = f"OKX {symbol} 资金费周期无法精确推导或不在合法集合内，已跳过资金费年化"

    return (
        funding_rate,
        interval_hours,
        funding_as_of_ms,
        resolved_next_funding_ms,
        warning,
    )


class PerpReferenceProvider:
    """按 (exchange, underlying) 独立单飞与 zlib 压缩缓存的只读永续参考行情提供器。

    调用 `aclose()` 后将拒绝新请求、等待在途刷新结束并清空缓存与自建客户端，关闭后不可复用。
    """

    exchanges = frozenset({"binance", "okx"})
    underlyings = frozenset({"BTC", "ETH"})

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ):
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes 必须为正整数")
        self.client = client
        self._owns_client = client is None
        self.clock = clock
        self.wall = wall
        self.max_response_bytes = max_response_bytes
        self._slots: dict[tuple[str, str], _CacheSlot] = {}
        self._binance_funding_info = _CacheSlot()
        self._binance_symbols = frozenset(f"{u}USDT" for u in self.underlyings)
        self._closed = False
        self._inflight = 0
        self._idle_event = asyncio.Event()
        self._idle_event.set()
        self._close_lock = asyncio.Lock()

    def _get_client(self) -> httpx.AsyncClient:
        if self._closed and self._inflight == 0:
            raise OptionsUpstreamError("永续参考行情提供器已关闭")
        if self.client is None:
            if self._closed and not self._owns_client:
                raise OptionsUpstreamError("永续参考行情提供器已关闭")
            self.client = httpx.AsyncClient(
                timeout=DEFAULT_TIMEOUT,
                limits=DEFAULT_LIMITS,
                headers={**DEFAULT_HEADERS, **PERP_REQUEST_HEADERS},
                trust_env=True,
            )
            self._owns_client = True
        return self.client

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None,
        label: str,
    ) -> Any:
        client = self._get_client()
        try:
            async with client.stream(
                "GET",
                url,
                params=params,
                headers=PERP_REQUEST_HEADERS,
            ) as response:
                response.raise_for_status()
                encodings = [
                    part.strip().lower()
                    for header in response.headers.get_list("content-encoding")
                    for part in header.split(",")
                    if part.strip()
                ]
                if any(enc != "identity" for enc in encodings):
                    raise OptionsUpstreamError(
                        f"{label} 拒绝压缩响应编码：{','.join(encodings)}"
                    )
                content_length = parse_int(response.headers.get("content-length"))
                if content_length is not None and content_length > self.max_response_bytes:
                    raise OptionsUpstreamError(f"{label} 响应体积超限")
                buf = bytearray()
                chunk_iter = (
                    response.aiter_raw()
                    if not response.is_stream_consumed
                    else response.aiter_bytes(
                        chunk_size=min(65_536, max(self.max_response_bytes, 1))
                    )
                )
                async for chunk in chunk_iter:
                    if len(buf) + len(chunk) > self.max_response_bytes:
                        raise OptionsUpstreamError(f"{label} 响应体积超限")
                    buf.extend(chunk)
                return json.loads(buf, parse_float=Decimal)
        except OptionsUpstreamError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise OptionsUpstreamError(f"{label} 请求失败") from exc

    async def _get_binance_funding_intervals(
        self,
    ) -> tuple[dict[str, int | None] | None, str | None]:
        """读取 300s 压缩缓存的 Binance 资金费周期映射；失败时降级不阻断。"""
        slot = self._binance_funding_info
        async with slot.lock:
            now = self.clock()
            if slot.error is not None and now - slot.completed < FORCE_COOLDOWN_SECONDS:
                return None, f"Binance fundingInfo 不可用，已按默认 8h 估算（{slot.error}）"

            if (
                slot.payload is not None
                and slot.error is None
                and now - slot.data_completed < FUNDING_INFO_TTL_SECONDS
            ):
                cached = _load_cached_funding_info(slot, allowed_symbols=self._binance_symbols)
                if cached is not None:
                    return cached, None

            try:
                raw = await self._get_json(
                    BINANCE_FUNDING_INFO_URL,
                    params=None,
                    label="Binance fundingInfo",
                )
                intervals = _parse_binance_funding_info(
                    raw,
                    allowed_symbols=self._binance_symbols,
                )
                del raw
                packed = FUNDING_INFO_CODEC.pack(intervals)
                completed = self.clock()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 周期接口局部降级，不阻断永续盘口
                _clear_slot_payload(slot)
                slot.error = str(exc) or exc.__class__.__name__
                slot.completed = self.clock()
                slot.generation += 1
                return None, f"Binance fundingInfo 不可用，已按默认 8h 估算（{slot.error}）"

            slot.payload = packed
            slot.data_completed = completed
            slot.completed = completed
            slot.error = None
            slot.generation += 1
            return intervals, None

    async def _fetch_binance(self, underlying: str, fetch_now_ms: int) -> PerpSnapshot:
        symbol = f"{underlying}USDT"
        results = await asyncio.gather(
            self._get_json(
                BINANCE_BOOK_TICKER_URL,
                params={"symbol": symbol},
                label=f"Binance {symbol} bookTicker",
            ),
            self._get_json(
                BINANCE_PREMIUM_INDEX_URL,
                params={"symbol": symbol},
                label=f"Binance {symbol} premiumIndex",
            ),
            self._get_binance_funding_intervals(),
            return_exceptions=True,
        )
        for item in results:
            if isinstance(item, BaseException) and not isinstance(item, Exception):
                raise item

        book_raw, premium_raw, funding_info_res = results

        # BBO 为必需主腿：缺失或失败直接抛 OptionsUpstreamError。
        if isinstance(book_raw, BaseException):
            if isinstance(book_raw, OptionsUpstreamError):
                raise book_raw
            raise OptionsUpstreamError(f"Binance {symbol} bookTicker 拉取失败") from book_raw
        bid, ask, bbo_as_of_ms = _parse_binance_book_ticker(
            book_raw,
            symbol=symbol,
            fetch_now_ms=fetch_now_ms,
        )

        warnings: list[str] = []
        mark_price: Decimal | None = None
        index_price: Decimal | None = None
        funding_rate: float | None = None
        funding_as_of_ms: int | None = None
        next_funding_time_ms: int | None = None

        if isinstance(premium_raw, BaseException):
            err_msg = str(premium_raw) or premium_raw.__class__.__name__
            warnings.append(f"Binance {symbol} premiumIndex 拉取失败，仅返回永续盘口（{err_msg}）")
        else:
            try:
                (
                    mark_price,
                    index_price,
                    funding_rate,
                    funding_as_of_ms,
                    next_funding_time_ms,
                    premium_warning,
                ) = _parse_binance_premium_index(
                    premium_raw,
                    symbol=symbol,
                    fetch_now_ms=fetch_now_ms,
                )
                if premium_warning is not None:
                    warnings.append(premium_warning)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 资金费解析异常局部隔离，保留有效 BBO
                mark_price = None
                index_price = None
                funding_rate = None
                funding_as_of_ms = None
                next_funding_time_ms = None
                err_msg = str(exc) or exc.__class__.__name__
                warnings.append(
                    f"Binance {symbol} premiumIndex 解析失败，仅返回永续盘口（{err_msg}）"
                )

        intervals: dict[str, int | None] | None = None
        if isinstance(funding_info_res, BaseException):
            err_msg = str(funding_info_res) or funding_info_res.__class__.__name__
            warnings.append(f"Binance fundingInfo 不可用，已按默认 8h 估算（{err_msg}）")
        else:
            intervals, info_warning = funding_info_res
            if info_warning is not None:
                warnings.append(info_warning)

        if intervals is not None and symbol in intervals:
            exact_hours = intervals[symbol]
            if exact_hours is None:
                funding_interval_hours: int | None = None
                funding_interval_assumed = False
                warnings.append(
                    f"Binance {symbol} fundingInfo 资金费周期无效，已跳过资金费年化"
                )
            else:
                funding_interval_hours = exact_hours
                funding_interval_assumed = False
        elif funding_rate is not None:
            funding_interval_hours = DEFAULT_BINANCE_FUNDING_INTERVAL_HOURS
            funding_interval_assumed = True
        else:
            funding_interval_hours = None
            funding_interval_assumed = False

        funding_apr_pct = calc_funding_apr_pct(funding_rate, funding_interval_hours)
        return PerpSnapshot(
            exchange="binance",
            underlying=underlying,
            symbol=symbol,
            bid=bid,
            ask=ask,
            mark_price=mark_price,
            index_price=index_price,
            bbo_as_of_ms=bbo_as_of_ms,
            funding_rate=funding_rate,
            funding_interval_hours=funding_interval_hours,
            funding_interval_assumed=funding_interval_assumed,
            funding_apr_pct=funding_apr_pct,
            funding_as_of_ms=funding_as_of_ms,
            next_funding_time_ms=next_funding_time_ms,
            partial_warnings=tuple(warnings),
        )

    async def _fetch_okx(self, underlying: str, fetch_now_ms: int) -> PerpSnapshot:
        symbol = f"{underlying}-USDT-SWAP"
        results = await asyncio.gather(
            self._get_json(
                OKX_TICKER_URL,
                params={"instId": symbol},
                label=f"OKX {symbol} ticker",
            ),
            self._get_json(
                OKX_FUNDING_RATE_URL,
                params={"instId": symbol},
                label=f"OKX {symbol} funding-rate",
            ),
            return_exceptions=True,
        )
        for item in results:
            if isinstance(item, BaseException) and not isinstance(item, Exception):
                raise item

        ticker_raw, funding_raw = results

        # BBO 为必需主腿：缺失或失败直接抛 OptionsUpstreamError。
        if isinstance(ticker_raw, BaseException):
            if isinstance(ticker_raw, OptionsUpstreamError):
                raise ticker_raw
            raise OptionsUpstreamError(f"OKX {symbol} ticker 拉取失败") from ticker_raw
        bid, ask, last_price, bbo_as_of_ms = _parse_okx_ticker(
            ticker_raw,
            symbol=symbol,
            fetch_now_ms=fetch_now_ms,
        )

        warnings: list[str] = []
        funding_rate: float | None = None
        funding_interval_hours: int | None = None
        funding_as_of_ms: int | None = None
        next_funding_time_ms: int | None = None

        if isinstance(funding_raw, BaseException):
            err_msg = str(funding_raw) or funding_raw.__class__.__name__
            warnings.append(f"OKX {symbol} funding-rate 拉取失败，仅返回永续盘口（{err_msg}）")
        else:
            try:
                (
                    funding_rate,
                    funding_interval_hours,
                    funding_as_of_ms,
                    next_funding_time_ms,
                    funding_warning,
                ) = _parse_okx_funding(
                    funding_raw,
                    symbol=symbol,
                    fetch_now_ms=fetch_now_ms,
                )
                if funding_warning is not None:
                    warnings.append(funding_warning)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 资金费解析异常局部隔离，保留有效 BBO
                funding_rate = None
                funding_interval_hours = None
                funding_as_of_ms = None
                next_funding_time_ms = None
                err_msg = str(exc) or exc.__class__.__name__
                warnings.append(
                    f"OKX {symbol} funding-rate 解析失败，仅返回永续盘口（{err_msg}）"
                )

        funding_apr_pct = calc_funding_apr_pct(funding_rate, funding_interval_hours)
        return PerpSnapshot(
            exchange="okx",
            underlying=underlying,
            symbol=symbol,
            bid=bid,
            ask=ask,
            mark_price=None,
            index_price=None,
            bbo_as_of_ms=bbo_as_of_ms,
            funding_rate=funding_rate,
            funding_interval_hours=funding_interval_hours,
            funding_interval_assumed=False,
            funding_apr_pct=funding_apr_pct,
            funding_as_of_ms=funding_as_of_ms,
            next_funding_time_ms=next_funding_time_ms,
            last_price=last_price,
            partial_warnings=tuple(warnings),
        )

    async def _fetch_fresh(self, exchange: str, underlying: str, fetch_now_ms: int) -> PerpSnapshot:
        if exchange == "binance":
            return await self._fetch_binance(underlying, fetch_now_ms)
        return await self._fetch_okx(underlying, fetch_now_ms)

    async def fetch_perp(
        self,
        exchange: str,
        underlying: str,
        *,
        force: bool = False,
    ) -> tuple[PerpLegSummary, bool, tuple[str, ...]]:
        """按需获取单个交易所与标的的永续参考行情，返回 (摘要, 是否过期回退, 局部告警)。"""
        ex = exchange.lower()
        sym = underlying.upper()
        if ex not in self.exchanges or sym not in self.underlyings:
            raise UnsupportedMarket("不支持该交易所或永续标的")
        if self._closed:
            raise OptionsUpstreamError("永续参考行情提供器已关闭")

        self._inflight += 1
        self._idle_event.clear()
        try:
            slot = self._slots.setdefault((ex, sym), _CacheSlot())
            generation = slot.generation
            async with slot.lock:
                now = self.clock()
                if slot.error is not None and now - slot.completed < FORCE_COOLDOWN_SECONDS:
                    if slot.payload is not None and now - slot.data_completed <= STALE_MAX_AGE_SECONDS:
                        loaded = _load_cached_snapshot(slot, exchange=ex, underlying=sym)
                        if loaded is not None:
                            cached, summary = loaded
                            warnings = _with_stale_warning(
                                cached.partial_warnings, ex, sym, slot.error
                            )
                            return summary, True, warnings
                    elif slot.payload is not None:
                        _clear_slot_payload(slot)
                    raise OptionsUpstreamError(slot.error)

                if slot.payload is not None and slot.error is None:
                    age = now - slot.data_completed
                    in_cooldown = now - slot.completed < FORCE_COOLDOWN_SECONDS
                    coalesced = generation != slot.generation
                    if age < SNAPSHOT_TTL_SECONDS and (coalesced or in_cooldown or not force):
                        loaded = _load_cached_snapshot(slot, exchange=ex, underlying=sym)
                        if loaded is not None:
                            cached, summary = loaded
                            return summary, False, cached.partial_warnings
                    elif age <= STALE_MAX_AGE_SECONDS and (coalesced or in_cooldown):
                        loaded = _load_cached_snapshot(slot, exchange=ex, underlying=sym)
                        if loaded is not None:
                            cached, summary = loaded
                            return summary, True, cached.partial_warnings

                if self._closed:
                    raise OptionsUpstreamError("永续参考行情提供器已关闭")

                try:
                    fetch_now_ms = int(self.wall() * 1000)
                    snapshot = await self._fetch_fresh(ex, sym, fetch_now_ms)
                    if not _is_valid_snapshot(snapshot, exchange=ex, underlying=sym):
                        raise OptionsUpstreamError(f"{ex.upper()} {sym} 永续快照校验失败")
                    summary = snapshot.to_summary()
                    packed = PERP_SNAPSHOT_CODEC.pack(snapshot)
                    completed = self.clock()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    err = (
                        exc
                        if isinstance(exc, OptionsUpstreamError)
                        else OptionsUpstreamError(f"{ex.upper()} {sym} 永续参考行情异常")
                    )
                    slot.error = str(err) or err.__class__.__name__
                    slot.completed = self.clock()
                    slot.generation += 1
                    if (
                        slot.payload is not None
                        and slot.completed - slot.data_completed <= STALE_MAX_AGE_SECONDS
                    ):
                        loaded = _load_cached_snapshot(slot, exchange=ex, underlying=sym)
                        if loaded is not None:
                            cached, cached_summary = loaded
                            warnings = _with_stale_warning(
                                cached.partial_warnings, ex, sym, slot.error
                            )
                            return cached_summary, True, warnings
                    elif slot.payload is not None:
                        _clear_slot_payload(slot)
                    if err is exc:
                        raise
                    raise err from exc

                slot.payload = packed
                slot.data_completed = completed
                slot.completed = completed
                slot.error = None
                slot.generation += 1
                return summary, False, snapshot.partial_warnings
        finally:
            self._inflight -= 1
            if self._inflight == 0:
                self._idle_event.set()

    async def aclose(self) -> None:
        """阻止新请求、等待在途刷新结束、关闭自建 HTTP 客户端并清空压缩缓存（幂等，关闭后不可复用）。"""
        self._closed = True
        async with self._close_lock:
            await self._idle_event.wait()
            client = self.client
            owns_client = self._owns_client
            self.client = None
            self._owns_client = False
            self._slots.clear()
            self._binance_funding_info = _CacheSlot()
            if client is not None and owns_client:
                await client.aclose()

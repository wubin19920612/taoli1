"""只读波动率基准数据源：Binance 现货日 K 与 Deribit DVOL/HV/轻量期限结构。"""

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass as std_dataclass
from dataclasses import field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

import httpx
from pydantic.dataclasses import dataclass

from app.exchanges.base import DEFAULT_HEADERS, DEFAULT_LIMITS, DEFAULT_TIMEOUT
from app.services.options.common import parse_int, parse_iv_pct, parse_positive_decimal
from app.services.options.providers.base import (
    CacheCodec,
    OptionsUpstreamError,
    UnsupportedMarket,
)

BINANCE_SPOT_KLINES_URL = "https://api.binance.com/api/v3/klines"
DERIBIT_PUBLIC_BASE = "https://www.deribit.com/api/v2/public/"

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
FORCE_COOLDOWN_SECONDS = 3.0
STALE_GRACE_SECONDS = 300.0
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB
_MISSING = object()

DATASET_TTLS: dict[str, float] = {
    "spot_candles": 300.0,
    "dvol_daily": 1800.0,
    "dvol_latest": 60.0,
    "deribit_hv_15d": 300.0,
    "deribit_summaries": 60.0,
}

_MONTHS: dict[str, int] = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
_DERIBIT_DATE_RE = re.compile(r"^(\d{1,2})([A-Z]{3})(\d{2})$")
_DERIBIT_STRIKE_RE = re.compile(r"^\d+(?:[dD.]\d+)?$")


@dataclass(slots=True, frozen=True)
class SpotCandle:
    open_time_ms: int
    close_time_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(slots=True, frozen=True)
class DvolCandle:
    ts_ms: int
    open: float
    high: float
    low: float
    close: float


@dataclass(slots=True, frozen=True)
class DeribitSummaryPoint:
    expiry_ms: int
    strike: Decimal
    side: Literal["PUT", "CALL"]
    mark_iv: float
    underlying_price: Decimal


@dataclass(slots=True, frozen=True)
class VolatilityBenchmarkSnapshot:
    underlying: str
    as_of_ms: int
    spot_candles: tuple[SpotCandle, ...]
    dvol_daily: tuple[DvolCandle, ...]
    dvol_latest: float | None
    dvol_latest_ms: int | None
    deribit_hv_15d: float | None
    deribit_summaries: tuple[DeribitSummaryPoint, ...]
    partial_warnings: tuple[str, ...] = ()


SPOT_CANDLES_CODEC = CacheCodec(tuple[SpotCandle, ...])
DVOL_DAILY_CODEC = CacheCodec(tuple[DvolCandle, ...])
DVOL_LATEST_CODEC = CacheCodec(tuple[float, int])
HV_15D_CODEC = CacheCodec(float)
DERIBIT_SUMMARIES_CODEC = CacheCodec(tuple[DeribitSummaryPoint, ...])


@std_dataclass(slots=True)
class _DatasetSlot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    payload: bytes | None = None
    acquired: float = float("-inf")
    completed: float = float("-inf")
    utc_day: int | None = None
    error: str | None = None
    generation: int = 0


def _unpack_slot(slot: _DatasetSlot, codec: CacheCodec) -> tuple[Any, bool]:
    """在槽锁内安全解包缓存；负载损坏时立即清空该槽并返回未命中。"""
    if slot.payload is None:
        return _MISSING, False
    try:
        return codec.unpack(slot.payload), True
    except Exception:  # noqa: BLE001 - 损坏缓存须立即清空并隔离，防止重复报错
        slot.payload = None
        slot.acquired = float("-inf")
        slot.utc_day = None
        return _MISSING, False


def parse_deribit_instrument_name(
    name: str,
    *,
    expected_underlying: str | None = None,
) -> tuple[str, int, Decimal, Literal["PUT", "CALL"]] | None:
    """解析 Deribit 期权合约名（如 BTC-26MAR27-75000-P），到期时间按 UTC 08:00 计。"""
    if not isinstance(name, str):
        return None
    parts = name.strip().split("-")
    if len(parts) != 4:
        return None
    currency, date_raw, strike_raw, side_raw = parts
    underlying = currency.upper()
    if not underlying:
        return None
    if expected_underlying is not None and underlying != expected_underlying.upper():
        return None

    date_match = _DERIBIT_DATE_RE.match(date_raw.upper())
    if date_match is None:
        return None
    day_num = int(date_match.group(1))
    month_num = _MONTHS.get(date_match.group(2))
    year_num = 2000 + int(date_match.group(3))
    if month_num is None:
        return None
    try:
        expiry_dt = datetime(year_num, month_num, day_num, 8, 0, tzinfo=UTC)
    except ValueError:
        return None
    expiry_ms = int(expiry_dt.timestamp() * 1000)

    if not _DERIBIT_STRIKE_RE.match(strike_raw):
        return None
    normalized_strike = strike_raw.replace("d", ".").replace("D", ".")
    strike = parse_positive_decimal(normalized_strike)
    if strike is None:
        return None

    side_code = side_raw.upper()
    if side_code == "P":
        side: Literal["PUT", "CALL"] = "PUT"
    elif side_code == "C":
        side = "CALL"
    else:
        return None
    return underlying, expiry_ms, strike, side


def _parse_spot_candles(raw: Any, *, fetch_now_ms: int) -> tuple[SpotCandle, ...]:
    if not isinstance(raw, list):
        raise OptionsUpstreamError("Binance 现货日 K 响应格式无效")
    by_open: dict[int, SpotCandle] = {}
    for row in raw:
        if not isinstance(row, list) or len(row) < 7:
            continue
        open_ms = parse_int(row[0])
        close_ms = parse_int(row[6])
        open_px = parse_positive_decimal(row[1])
        high_px = parse_positive_decimal(row[2])
        low_px = parse_positive_decimal(row[3])
        close_px = parse_positive_decimal(row[4])
        if (
            open_ms is None
            or close_ms is None
            or open_ms < 0
            or open_ms % DAY_MS != 0
            or close_ms != open_ms + DAY_MS - 1
            or close_ms >= fetch_now_ms
            or open_px is None
            or high_px is None
            or low_px is None
            or close_px is None
        ):
            continue
        if high_px < max(open_px, close_px) or min(open_px, close_px) < low_px:
            continue
        by_open[open_ms] = SpotCandle(open_ms, close_ms, open_px, high_px, low_px, close_px)
    if not by_open:
        raise OptionsUpstreamError("Binance 现货日 K 无有效已收盘整日记录")
    return tuple(by_open[ts] for ts in sorted(by_open))


def _extract_deribit_result(payload: Any, endpoint: str) -> Any:
    if not isinstance(payload, dict) or payload.get("error") is not None:
        raise OptionsUpstreamError(f"Deribit {endpoint} 响应状态异常")
    if "result" not in payload:
        raise OptionsUpstreamError(f"Deribit {endpoint} 缺少 result 字段")
    return payload["result"]


def _parse_dvol_candles(payload: Any, endpoint: str) -> tuple[DvolCandle, ...]:
    result = _extract_deribit_result(payload, endpoint)
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise OptionsUpstreamError(f"Deribit {endpoint} 数据格式无效")
    by_ts: dict[int, DvolCandle] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 5:
            continue
        ts_ms = parse_int(row[0])
        open_iv = parse_iv_pct(row[1])
        high_iv = parse_iv_pct(row[2])
        low_iv = parse_iv_pct(row[3])
        close_iv = parse_iv_pct(row[4])
        if (
            ts_ms is None
            or ts_ms < 0
            or open_iv is None
            or high_iv is None
            or low_iv is None
            or close_iv is None
            or not (low_iv <= open_iv <= high_iv)
            or not (low_iv <= close_iv <= high_iv)
        ):
            continue
        by_ts[ts_ms] = DvolCandle(ts_ms, open_iv, high_iv, low_iv, close_iv)
    if not by_ts:
        raise OptionsUpstreamError(f"Deribit {endpoint} 无有效 DVOL 记录")
    return tuple(by_ts[ts] for ts in sorted(by_ts))


def _parse_deribit_hv_15d(payload: Any) -> float:
    rows = _extract_deribit_result(payload, "get_historical_volatility")
    if not isinstance(rows, list):
        raise OptionsUpstreamError("Deribit 15D HV 数据格式无效")
    latest_ts = 0
    latest_hv: float | None = None
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        ts_ms = parse_int(row[0])
        hv_val = parse_iv_pct(row[1])
        if ts_ms is None or ts_ms <= 0 or hv_val is None:
            continue
        if ts_ms >= latest_ts:
            latest_ts = ts_ms
            latest_hv = hv_val
    if latest_hv is None:
        raise OptionsUpstreamError("Deribit 15D HV 无有效记录")
    return latest_hv


def _parse_deribit_summaries(
    payload: Any,
    *,
    underlying: str,
    now_ms: int,
) -> tuple[DeribitSummaryPoint, ...]:
    """解析并立刻裁剪全链 book_summary，按合约键去重并仅保留未过期有效轻量点。"""
    rows = _extract_deribit_result(payload, "get_book_summary_by_currency")
    if not isinstance(rows, list):
        raise OptionsUpstreamError("Deribit book_summary 数据格式无效")
    by_contract: dict[tuple[int, Decimal, Literal["PUT", "CALL"]], DeribitSummaryPoint] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        parsed = parse_deribit_instrument_name(
            row.get("instrument_name"),
            expected_underlying=underlying,
        )
        if parsed is None:
            continue
        _, expiry_ms, strike, side = parsed
        if expiry_ms <= now_ms:
            continue
        mark_iv = parse_iv_pct(row.get("mark_iv"))
        underlying_price = parse_positive_decimal(row.get("underlying_price"))
        if mark_iv is None or underlying_price is None:
            continue
        by_contract[(expiry_ms, strike, side)] = DeribitSummaryPoint(
            expiry_ms, strike, side, mark_iv, underlying_price
        )
    if not by_contract:
        raise OptionsUpstreamError("Deribit book_summary 无有效未过期期权合约")
    return tuple(by_contract.values())


class VolatilityBenchmarkProvider:
    """按 (dataset, underlying) 独立单飞与 zlib 压缩缓存的只读波动率基准提供器。"""

    underlyings = frozenset({"BTC", "ETH"})

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ):
        self.client = client
        self.clock = clock
        self.wall = wall
        self.max_response_bytes = max_response_bytes
        self._slots: dict[tuple[str, str], _DatasetSlot] = {}

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, Any],
        label: str,
        max_bytes: int | None = None,
    ) -> Any:
        if self.client is None:
            self.client = httpx.AsyncClient(
                timeout=DEFAULT_TIMEOUT,
                limits=DEFAULT_LIMITS,
                headers=DEFAULT_HEADERS,
                trust_env=True,
            )
        limit = self.max_response_bytes if max_bytes is None else max_bytes
        try:
            async with self.client.stream("GET", url, params=params) as response:
                response.raise_for_status()
                content_length = parse_int(response.headers.get("content-length"))
                if content_length is not None and content_length > limit:
                    raise OptionsUpstreamError(f"{label} 响应体积超限")
                buf = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    buf.extend(chunk)
                    if len(buf) > limit:
                        raise OptionsUpstreamError(f"{label} 响应体积超限")
                return json.loads(buf)
        except OptionsUpstreamError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise OptionsUpstreamError(f"{label} 请求失败") from exc

    async def _fetch_spot_candles(
        self,
        underlying: str,
        fetch_now_ms: int,
    ) -> tuple[SpotCandle, ...]:
        raw = await self._get_json(
            BINANCE_SPOT_KLINES_URL,
            params={"symbol": f"{underlying}USDT", "interval": "1d", "limit": 100},
            label=f"Binance {underlying} 现货日K",
        )
        return _parse_spot_candles(raw, fetch_now_ms=fetch_now_ms)

    async def _fetch_dvol_daily(self, underlying: str, now_ms: int) -> tuple[DvolCandle, ...]:
        raw = await self._get_json(
            DERIBIT_PUBLIC_BASE + "get_volatility_index_data",
            params={
                "currency": underlying,
                "resolution": "1D",
                "start_timestamp": now_ms - 366 * DAY_MS,
                "end_timestamp": now_ms,
            },
            label=f"Deribit {underlying} DVOL 日线",
        )
        return _parse_dvol_candles(raw, "get_volatility_index_data(1D)")

    async def _fetch_dvol_latest(self, underlying: str, now_ms: int) -> tuple[float, int]:
        raw = await self._get_json(
            DERIBIT_PUBLIC_BASE + "get_volatility_index_data",
            params={
                "currency": underlying,
                "resolution": 3600,
                "start_timestamp": now_ms - 6 * HOUR_MS,
                "end_timestamp": now_ms,
            },
            label=f"Deribit {underlying} DVOL 1H",
        )
        candles = _parse_dvol_candles(raw, "get_volatility_index_data(1H)")
        latest = candles[-1]
        return latest.close, latest.ts_ms

    async def _fetch_deribit_hv_15d(self, underlying: str) -> float:
        raw = await self._get_json(
            DERIBIT_PUBLIC_BASE + "get_historical_volatility",
            params={"currency": underlying},
            label=f"Deribit {underlying} 15D HV",
        )
        return _parse_deribit_hv_15d(raw)

    async def _fetch_deribit_summaries(
        self,
        underlying: str,
        now_ms: int,
    ) -> tuple[DeribitSummaryPoint, ...]:
        raw = await self._get_json(
            DERIBIT_PUBLIC_BASE + "get_book_summary_by_currency",
            params={"currency": underlying, "kind": "option"},
            label=f"Deribit {underlying} 全链汇总",
        )
        # 立即提取轻量点位并释放大体积原始响应引用，严控峰值内存。
        points = _parse_deribit_summaries(raw, underlying=underlying, now_ms=now_ms)
        del raw
        return points

    async def _get_dataset(
        self,
        dataset: str,
        underlying: str,
        *,
        codec: CacheCodec,
        default: Any,
        label: str,
        force: bool,
        fetcher: Callable[[int], Awaitable[Any]],
        invalidate_on_utc_day_change: bool = False,
    ) -> tuple[Any, bool, str | None]:
        ttl = DATASET_TTLS[dataset]
        slot = self._slots.setdefault((dataset, underlying), _DatasetSlot())
        generation = slot.generation
        async with slot.lock:
            now = self.clock()
            current_wall_ms = int(self.wall() * 1000)
            current_utc_day = current_wall_ms // DAY_MS
            utc_day_stale = (
                invalidate_on_utc_day_change
                and slot.utc_day is not None
                and slot.utc_day < current_utc_day
            )

            if slot.error is not None and (
                now - slot.completed < FORCE_COOLDOWN_SECONDS or generation != slot.generation
            ):
                if slot.payload is not None and now - slot.acquired <= ttl + STALE_GRACE_SECONDS:
                    cached, ok = _unpack_slot(slot, codec)
                    if ok:
                        return (
                            cached,
                            True,
                            f"{label}刷新失败，已降级使用历史缓存（{slot.error}）",
                        )
                return default, False, f"{label}不可用（{slot.error}）"

            if (
                slot.payload is not None
                and slot.error is None
                and not utc_day_stale
                and (
                    generation != slot.generation
                    or now - slot.completed < FORCE_COOLDOWN_SECONDS
                    or (not force and now - slot.acquired < ttl)
                )
            ):
                cached, ok = _unpack_slot(slot, codec)
                if ok:
                    return cached, False, None
                # 缓存损坏已被清空：受冷却约束控制重取频率，冷却外直接重取一次自愈。
                if now - slot.completed < FORCE_COOLDOWN_SECONDS or generation != slot.generation:
                    slot.error = "缓存数据损坏"
                    slot.generation += 1
                    return default, False, f"{label}不可用（缓存数据损坏，等待冷却后重试）"

            try:
                fetch_now_ms = int(self.wall() * 1000)
                fetch_utc_day = fetch_now_ms // DAY_MS
                value = await fetcher(fetch_now_ms)
                packed = codec.pack(value)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单槽抓取与打包异常局部隔离，绝不拖垮其余子槽
                slot.error = str(exc) or exc.__class__.__name__
                slot.completed = self.clock()
                slot.generation += 1
                if (
                    slot.payload is not None
                    and slot.completed - slot.acquired <= ttl + STALE_GRACE_SECONDS
                ):
                    cached, ok = _unpack_slot(slot, codec)
                    if ok:
                        return (
                            cached,
                            True,
                            f"{label}刷新失败，已降级使用历史缓存（{slot.error}）",
                        )
                return default, False, f"{label}不可用（{slot.error}）"

            slot.payload = packed
            slot.acquired = now
            slot.completed = self.clock()
            slot.utc_day = fetch_utc_day
            slot.error = None
            slot.generation += 1
            return value, False, None

    async def fetch_benchmark(
        self,
        underlying: str,
        *,
        force: bool = False,
    ) -> tuple[VolatilityBenchmarkSnapshot, bool]:
        """并发拉取 5 个独立单飞子槽，单源失败局部降级并汇总告警。"""
        symbol = underlying.upper()
        if symbol not in self.underlyings:
            raise UnsupportedMarket("不支持该期权标的")
        results = await asyncio.gather(
            self._get_dataset(
                "spot_candles",
                symbol,
                codec=SPOT_CANDLES_CODEC,
                default=(),
                label=f"Binance {symbol} 现货日K",
                force=force,
                fetcher=lambda fetch_now_ms: self._fetch_spot_candles(symbol, fetch_now_ms),
                invalidate_on_utc_day_change=True,
            ),
            self._get_dataset(
                "dvol_daily",
                symbol,
                codec=DVOL_DAILY_CODEC,
                default=(),
                label=f"Deribit {symbol} DVOL 日线",
                force=force,
                fetcher=lambda fetch_now_ms: self._fetch_dvol_daily(symbol, fetch_now_ms),
            ),
            self._get_dataset(
                "dvol_latest",
                symbol,
                codec=DVOL_LATEST_CODEC,
                default=None,
                label=f"Deribit {symbol} DVOL 1H",
                force=force,
                fetcher=lambda fetch_now_ms: self._fetch_dvol_latest(symbol, fetch_now_ms),
            ),
            self._get_dataset(
                "deribit_hv_15d",
                symbol,
                codec=HV_15D_CODEC,
                default=None,
                label=f"Deribit {symbol} 15D HV",
                force=force,
                fetcher=lambda _fetch_now_ms: self._fetch_deribit_hv_15d(symbol),
            ),
            self._get_dataset(
                "deribit_summaries",
                symbol,
                codec=DERIBIT_SUMMARIES_CODEC,
                default=(),
                label=f"Deribit {symbol} 全链汇总",
                force=force,
                fetcher=lambda fetch_now_ms: self._fetch_deribit_summaries(symbol, fetch_now_ms),
            ),
            return_exceptions=True,
        )
        for item in results:
            if isinstance(item, asyncio.CancelledError):
                raise item
            if isinstance(item, BaseException):
                raise item

        as_of_ms = int(self.wall() * 1000)
        (spot_candles, stale_spot, warn_spot), (dvol_daily, stale_daily, warn_daily), (
            dvol_latest_pair,
            stale_latest,
            warn_latest,
        ), (hv_15d, stale_hv, warn_hv), (summaries_raw, stale_sum, warn_sum) = results

        dvol_latest, dvol_latest_ms = (
            (dvol_latest_pair[0], dvol_latest_pair[1])
            if dvol_latest_pair is not None
            else (None, None)
        )
        # 从缓存解包后仍按当前时刻过滤已到期合约。
        summaries = tuple(point for point in summaries_raw if point.expiry_ms > as_of_ms)
        warnings = tuple(
            w for w in (warn_spot, warn_daily, warn_latest, warn_hv, warn_sum) if w is not None
        )
        any_stale = any((stale_spot, stale_daily, stale_latest, stale_hv, stale_sum))
        snapshot = VolatilityBenchmarkSnapshot(
            underlying=symbol,
            as_of_ms=as_of_ms,
            spot_candles=spot_candles,
            dvol_daily=dvol_daily,
            dvol_latest=dvol_latest,
            dvol_latest_ms=dvol_latest_ms,
            deribit_hv_15d=hv_15d,
            deribit_summaries=summaries,
            partial_warnings=warnings,
        )
        return snapshot, any_stale

    async def aclose(self) -> None:
        if self.client is not None:
            await self.client.aclose()
        self._slots.clear()

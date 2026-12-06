"""币安欧式期权公开行情，合约规格与持仓量分别缓存。"""

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext

import httpx

from app.exchanges.base import DEFAULT_HEADERS, DEFAULT_LIMITS, DEFAULT_TIMEOUT
from app.models.options_put import Book, ChainSnapshot, Instrument, Quote
from app.services.options.providers.base import (
    CacheCodec,
    OptionsMarketProvider,
    OptionsUpstreamError,
)

D = Decimal
BASE = "https://eapi.binance.com/eapi/v1/"
INSTRUMENTS = CacheCodec(tuple[Instrument, ...])
INTEREST = CacheCodec(dict[str, tuple[float | None, float | None]])


def _decimal(value) -> Decimal | None:
    try:
        n = D(str(value))
    except (InvalidOperation, ValueError):
        return None
    # 拒绝非有限数及异常指数，保证资金计算有足够的十进制精度。
    if not n.is_finite() or abs(n.adjusted()) > 20 or len(n.as_tuple().digits) > 24:
        return None
    return n


def _positive(value) -> Decimal | None:
    n = _decimal(value)
    return n if n is not None and n > 0 else None


def _number(value) -> float | None:
    n = _decimal(value)
    return float(n) if n is not None else None


def _int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    n = _decimal(value)
    if n is None or n != int(n):
        return None
    return int(n)


def _iv(value) -> float | None:
    n = _number(value)
    return n if n is not None and 0.001 < n <= 5 else None


def _rows(data) -> list[dict]:
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise OptionsUpstreamError("币安期权列表格式异常")
    return data


def _levels(data, limit: int, descending: bool):
    if not isinstance(data, list):
        raise OptionsUpstreamError("币安期权盘口格式异常")
    sizes = {}
    with localcontext() as ctx:
        ctx.prec = 128
        for item in data:
            if isinstance(item, list) and len(item) >= 2:
                price, qty = _positive(item[0]), _positive(item[1])
                if price and qty:
                    sizes[price] = sizes.get(price, D(0)) + qty
    return tuple(sorted(sizes.items(), reverse=descending)[:limit])


class BinanceOptionsProvider(OptionsMarketProvider):
    exchange = "binance"
    underlyings = frozenset({"BTC", "ETH"})

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ):
        self.client = client
        self.clock = clock
        self.wall = wall
        self._info = {}
        self._oi = {}
        self._oi_limit = asyncio.Semaphore(4)

    async def _get(self, endpoint: str, **params):
        if self.client is None:
            self.client = httpx.AsyncClient(
                timeout=DEFAULT_TIMEOUT,
                limits=DEFAULT_LIMITS,
                headers=DEFAULT_HEADERS,
                trust_env=True,
            )
        try:
            response = await self.client.get(BASE + endpoint, params=params)
            response.raise_for_status()
            return response.json(parse_float=Decimal)
        except (httpx.HTTPError, ValueError) as exc:
            raise OptionsUpstreamError(f"币安期权 {endpoint} 请求失败") from exc

    async def _instruments(self, underlying: str, now_ms: int) -> tuple[Instrument, ...]:
        entry = self._info.get(underlying)
        if entry and self.clock() - entry[0] < 300:
            return tuple(i for i in INSTRUMENTS.unpack(entry[1]) if i.expiry_ms > now_ms)
        data = await self._get("exchangeInfo")
        instruments = []
        for row in _rows(data["optionSymbols"]):
            if (
                row.get("status") != "TRADING"
                or row.get("quoteAsset") != "USDT"
                or row.get("underlying") != underlying + "USDT"
                or row.get("side") not in ("PUT", "CALL")
            ):
                continue
            expiry = int(row["expiryDate"])
            if expiry <= now_ms:
                continue
            filters = {f["filterType"]: f for f in row["filters"]}
            sizes = [
                _positive(x)
                for x in (
                    row["strikePrice"],
                    row["unit"],
                    row["minQty"],
                    row["maxQty"],
                    filters["LOT_SIZE"]["stepSize"],
                    filters["PRICE_FILTER"]["tickSize"],
                )
            ]
            if not all(sizes) or sizes[2] > sizes[3]:
                raise OptionsUpstreamError("币安期权合约乘数或交易规格无效")
            instruments.append(Instrument(row["symbol"], row["side"], expiry, *sizes))
        result = tuple(instruments)
        self._info[underlying] = self.clock(), INSTRUMENTS.pack(result)
        return result

    async def _interest(self, underlying: str, expiry: str):
        key = underlying, expiry
        cached = self._oi.get(key)
        if cached and self.clock() - cached[0] < 90:
            return INTEREST.unpack(cached[1]), None
        try:
            async with self._oi_limit:
                data = await self._get(
                    "openInterest", underlyingAsset=underlying, expiration=expiry
                )
            result = {
                row["symbol"]: (
                    _number(row.get("sumOpenInterest")),
                    _number(row.get("sumOpenInterestUsd")),
                )
                for row in _rows(data)
            }
        except (OptionsUpstreamError, ValueError, TypeError, KeyError):
            return {}, f"{underlying} {expiry} 持仓量不可用"
        self._oi[key] = self.clock(), INTEREST.pack(result)
        return result, None

    async def fetch_snapshot(self, underlying: str) -> ChainSnapshot:
        try:
            return await self._snapshot(underlying)
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as exc:
            raise OptionsUpstreamError("币安期权快照字段无效") from exc

    async def _snapshot(self, underlying: str) -> ChainSnapshot:
        now_ms = int(self.wall() * 1000)
        instruments = await self._instruments(underlying, now_ms)
        responses = await asyncio.gather(
            self._get("index", underlying=underlying + "USDT"),
            self._get("mark"),
            self._get("ticker"),
            return_exceptions=True,
        )
        # 同一轮全部请求结束后再释放单飞锁，避免失败的刷新留下在途请求。
        for response in responses:
            if isinstance(response, BaseException):
                raise response
        index, marks, tickers = responses
        spot = _positive(index["indexPrice"])
        if spot is None:
            raise OptionsUpstreamError("币安期权指数价无效")
        by_mark = {row["symbol"]: row for row in _rows(marks)}
        by_tick = {row["symbol"]: row for row in _rows(tickers)}
        dates = sorted(
            {
                datetime.fromtimestamp(i.expiry_ms / 1000, UTC).strftime("%y%m%d")
                for i in instruments
            }
        )
        for key in list(self._oi):
            if key[0] == underlying and key[1] not in dates:
                del self._oi[key]
        interests = {}
        warnings = []
        for rows, warning in await asyncio.gather(
            *(self._interest(underlying, day) for day in dates)
        ):
            interests.update(rows)
            if warning:
                warnings.append(warning)
        quotes = []
        for i in instruments:
            m, t = by_mark.get(i.symbol, {}), by_tick.get(i.symbol, {})
            oi, oi_usd = interests.get(i.symbol, (None, None))
            quotes.append(
                Quote(
                    i,
                    bid=_positive(t.get("bidPrice")),
                    ask=_positive(t.get("askPrice")),
                    last=_positive(t.get("lastPrice")),
                    mark=_positive(m.get("markPrice")),
                    mark_iv=_iv(m.get("markIV")),
                    bid_iv=_iv(m.get("bidIV")),
                    ask_iv=_iv(m.get("askIV")),
                    delta=_number(m.get("delta")),
                    theta=_number(m.get("theta")),
                    gamma=_number(m.get("gamma")),
                    vega=_number(m.get("vega")),
                    volume=_number(t.get("volume")),
                    amount=_number(t.get("amount")),
                    trade_count=_int(t.get("tradeCount")),
                    open_interest=oi,
                    open_interest_usd=oi_usd,
                )
            )
        return ChainSnapshot(
            self.exchange,
            underlying,
            now_ms,
            spot,
            _int(index.get("time")),
            tuple(quotes),
            tuple(warnings),
        )

    async def fetch_depth(self, symbol: str, limit: int) -> Book:
        data = await self._get("depth", symbol=symbol, limit=limit)
        if not isinstance(data, dict):
            raise OptionsUpstreamError("币安期权盘口格式异常")
        return Book(
            int(self.wall() * 1000),
            _levels(data.get("bids"), limit, True),
            _levels(data.get("asks"), limit, False),
        )

    async def aclose(self) -> None:
        if self.client is not None:
            await self.client.aclose()
        self._info.clear()
        self._oi.clear()

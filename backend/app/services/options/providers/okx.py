"""OKX 币本位欧式期权公开行情。"""

import asyncio
import time
from collections.abc import Callable
from decimal import Decimal, localcontext

import httpx

from app.exchanges.base import DEFAULT_HEADERS, DEFAULT_LIMITS, DEFAULT_TIMEOUT
from app.models.options_put import Book, ChainSnapshot, D, Instrument, Quote
from app.services.options.common import parse_float, parse_int, parse_iv, parse_positive_decimal
from app.services.options.providers.base import (
    CacheCodec,
    OptionsMarketProvider,
    OptionsUpstreamError,
)

BASE = "https://www.okx.com/api/v5/"
INSTRUMENTS = CacheCodec(tuple[Instrument, ...])
INTEREST = CacheCodec(dict[str, tuple[float | None, float | None]])


def _by_symbol(rows):
    return {
        r["instId"]: r
        for r in rows
        if isinstance(r.get("instId"), str) and r["instId"]
    }


def _levels(rows, limit, descending):
    if not isinstance(rows, list):
        raise OptionsUpstreamError("OKX 盘口档位无效")
    sizes = {}
    with localcontext(prec=128):
        for row in rows:
            if isinstance(row, list) and len(row) >= 2:
                price, qty = map(parse_positive_decimal, row[:2])
                if price and qty:
                    sizes[price] = sizes.get(price, D(0)) + qty
    if rows and not sizes:
        raise OptionsUpstreamError("OKX 盘口档位解析失败")
    return tuple(sorted(sizes.items(), reverse=descending)[:limit])


def _quote(i, spot, tk, mp, opt, interest):
    bid, ask, last = (parse_positive_decimal(tk.get(k)) for k in ("bidPx", "askPx", "last"))
    mark = parse_positive_decimal(mp.get("markPx"))
    volume = parse_float(tk.get("volCcy24h"))
    with localcontext(prec=128):
        return Quote(
            i,
            bid=bid * spot if bid else None,
            ask=ask * spot if ask else None,
            last=last * spot if last else None,
            mark=mark * spot if mark else None,
            native_bid=bid,
            native_ask=ask,
            native_mark=mark,
            forward_price=parse_positive_decimal(opt.get("fwdPx")),
            delta=parse_float(opt.get("deltaBS")),
            theta=parse_float(opt.get("thetaBS")),
            gamma=parse_float(opt.get("gammaBS")),
            vega=parse_float(opt.get("vegaBS")),
            mark_iv=parse_iv(opt.get("markVol")),
            bid_iv=parse_iv(opt.get("bidVol")),
            ask_iv=parse_iv(opt.get("askVol")),
            volume=volume,
            amount=volume * float(spot) if volume is not None else None,
            open_interest=interest[0],
            open_interest_usd=interest[1],
        )


class OKXOptionsProvider(OptionsMarketProvider):
    exchange = "okx"
    underlyings = frozenset({"BTC", "ETH"})

    def __init__(
        self, client: httpx.AsyncClient | None = None, *,
        clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
    ):
        self.client = client
        self.clock = clock
        self.wall = wall
        self._info = {}
        self._oi = {}

    async def _get(self, endpoint, **params):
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
            envelope = response.json(parse_float=Decimal)
        except (httpx.HTTPError, ValueError) as exc:
            raise OptionsUpstreamError(f"OKX {endpoint} 请求失败") from exc
        if not isinstance(envelope, dict) or envelope.get("code") != "0":
            raise OptionsUpstreamError(f"OKX {endpoint} 响应状态异常")
        rows = envelope.get("data")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise OptionsUpstreamError(f"OKX {endpoint} 数据格式无效")
        return rows

    async def _instruments(self, underlying, now_ms):
        entry = self._info.get(underlying)
        if entry and self.clock() - entry[0] < 300:
            return tuple(i for i in INSTRUMENTS.unpack(entry[1]) if i.expiry_ms > now_ms)
        family = underlying + "-USD"
        rows = await self._get("public/instruments", instType="OPTION", instFamily=family)
        instruments = []
        for row in rows:
            inst_id = row.get("instId")
            expiry = parse_int(row.get("expTime"))
            if (
                row.get("state") != "live"
                or row.get("instFamily") != family
                or (isinstance(inst_id, str) and "_UM" in inst_id)
                or row.get("ctType") != "inverse"
                or row.get("settleCcy") != underlying
                or row.get("optType") not in ("P", "C")
                or expiry is None
                or expiry <= now_ms
            ):
                continue
            strike, val, mult, minimum, step, tick = (
                parse_positive_decimal(row.get(k))
                for k in ("stk", "ctVal", "ctMult", "minSz", "lotSz", "tickSz")
            )
            maximum = parse_positive_decimal(row.get("maxLmtSz")) or parse_positive_decimal(
                row.get("maxMktSz")
            )
            if (
                not isinstance(inst_id, str)
                or not inst_id
                or not all((strike, val, mult, minimum, maximum, step, tick))
            ):
                raise OptionsUpstreamError("OKX 合约规格无效")
            if minimum > maximum:
                raise OptionsUpstreamError("OKX 最小张数超过最大张数")
            with localcontext(prec=128):
                instruments.append(Instrument(
                    inst_id, "PUT" if row["optType"] == "P" else "CALL", expiry,
                    strike, val * mult, minimum, maximum, step, tick,
                    settlement_type="inverse", settle_currency=underlying,
                    quote_currency=underlying, native_tick_size=tick,
                ))
        result = tuple(instruments)
        self._info[underlying] = self.clock(), INSTRUMENTS.pack(result)
        return result

    async def _open_interest(self, underlying):
        entry = self._oi.get(underlying)
        if entry and self.clock() - entry[0] < 90:
            return INTEREST.unpack(entry[1]), entry[2]
        try:
            rows = await self._get(
                "public/open-interest", instType="OPTION", instFamily=underlying + "-USD"
            )
        except (OptionsUpstreamError, KeyError, ValueError, TypeError):
            return {}, f"OKX {underlying} 持仓量不可用"
        result = {}
        invalid = 0
        for row in rows:
            inst_id = row.get("instId")
            if not isinstance(inst_id, str) or not inst_id:
                invalid += 1
                continue
            oi_ccy = parse_float(row.get("oiCcy"))
            oi_usd = parse_float(row.get("oiUsd"))
            if oi_ccy is None or oi_usd is None:
                invalid += 1
                if oi_ccy is None and oi_usd is None:
                    continue
            result[inst_id] = (oi_ccy, oi_usd)
        if rows and not result:
            return {}, f"OKX {underlying} 持仓量不可用"
        warning = f"OKX {underlying} 部分持仓量记录异常（{invalid} 条）" if invalid else None
        self._oi[underlying] = self.clock(), INTEREST.pack(result), warning
        return result, warning

    async def fetch_snapshot(self, underlying: str) -> ChainSnapshot:
        try:
            return await self._snapshot(underlying)
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as exc:
            raise OptionsUpstreamError("OKX 快照字段无效") from exc

    async def _snapshot(self, underlying: str) -> ChainSnapshot:
        now_ms = int(self.wall() * 1000)
        family = underlying + "-USD"
        params = {"instType": "OPTION", "instFamily": family}
        instruments = await self._instruments(underlying, now_ms)
        results = await asyncio.gather(
            self._get("market/index-tickers", instId=family),
            self._get("market/tickers", **params),
            self._get("public/mark-price", **params),
            self._get("public/opt-summary", instFamily=family),
            self._open_interest(underlying),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, asyncio.CancelledError):
                raise result
        errors = [r for r in results[:4] if isinstance(r, Exception)]
        if errors:
            raise OptionsUpstreamError("；".join(map(str, errors))) from errors[0]
        indices, tickers, marks, options, oi = results
        index = next((r for r in indices if r.get("instId") == family), {})
        spot = parse_positive_decimal(index.get("idxPx"))
        if spot is None:
            raise OptionsUpstreamError("OKX 指数价无效")
        tickers, marks, options = map(_by_symbol, (tickers, marks, options))
        interests, warning = (
            ({}, f"OKX {underlying} 持仓量不可用") if isinstance(oi, Exception) else oi
        )
        quotes = tuple(
            _quote(i, spot, tickers.get(i.symbol, {}), marks.get(i.symbol, {}),
                   options.get(i.symbol, {}), interests.get(i.symbol, (None, None)))
            for i in instruments
        )
        return ChainSnapshot(
            self.exchange, underlying, now_ms, spot, parse_int(index.get("ts")),
            quotes, (warning,) if warning else (),
        )

    async def fetch_depth(self, symbol: str, limit: int) -> Book:
        rows = await self._get("market/books", instId=symbol, sz=limit)
        if not rows:
            raise OptionsUpstreamError("OKX 盘口为空")
        row = rows[0]
        timestamp = parse_int(row.get("ts"))
        return Book(
            timestamp if timestamp is not None else int(self.wall() * 1000),
            _levels(row.get("bids"), limit, True), _levels(row.get("asks"), limit, False),
        )

    async def aclose(self) -> None:
        if self.client is not None:
            await self.client.aclose()
        self._info.clear()
        self._oi.clear()

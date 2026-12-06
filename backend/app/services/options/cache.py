"""按交易所与标的单飞刷新，只缓存上游数据，不缓存用户预算和筛选结果。"""

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, localcontext

from app.models.options_put import Book, ChainSnapshot, OptionsOrderBookResponse, ScanParams
from app.services.options.analytics import build_scan
from app.services.options.providers.base import (
    CacheCodec,
    OptionsProviderRegistry,
    OptionsUpstreamError,
    UnknownContract,
)
from app.services.options.providers.binance import BinanceOptionsProvider

SNAPSHOT = CacheCodec(ChainSnapshot)
ORDER_BOOK = CacheCodec(Book)


@dataclass(slots=True)
class _Slot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    snapshot: bytes | None = None
    acquired: float = float("-inf")
    completed: float = float("-inf")
    error: str | None = None
    generation: int = 0
    book_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    books: OrderedDict[tuple[str, int], tuple[float, bytes]] = field(default_factory=OrderedDict)


class OptionsPutService:
    def __init__(
        self,
        registry: OptionsProviderRegistry | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ):
        self.registry = registry or OptionsProviderRegistry([BinanceOptionsProvider()])
        self.clock = clock
        self.wall = wall
        self._slots: dict[tuple[str, str], _Slot] = {}

    async def _chain(self, exchange, underlying, force=False):
        underlying = underlying.upper()
        provider = self.registry.resolve(exchange, underlying)
        key = provider.exchange, underlying
        slot = self._slots.setdefault(key, _Slot())
        generation = slot.generation
        async with slot.lock:
            now = self.clock()
            if slot.error is not None and (
                now - slot.completed < 3 or generation != slot.generation
            ):
                if slot.snapshot is not None and now - slot.acquired <= 60:
                    return provider, slot, SNAPSHOT.unpack(slot.snapshot), True
                raise OptionsUpstreamError(slot.error)
            if (
                slot.snapshot is not None
                and slot.error is None
                and (
                    generation != slot.generation
                    or now - slot.completed < 3
                    or (not force and now - slot.acquired < 12)
                )
            ):
                return provider, slot, SNAPSHOT.unpack(slot.snapshot), False
            try:
                snapshot = await provider.fetch_snapshot(underlying)
            except OptionsUpstreamError as exc:
                slot.error = str(exc)
                slot.completed = self.clock()
                slot.generation += 1
                if slot.snapshot is not None and slot.completed - slot.acquired <= 60:
                    return provider, slot, SNAPSHOT.unpack(slot.snapshot), True
                raise
            slot.snapshot, slot.acquired = SNAPSHOT.pack(snapshot), now
            slot.generation += 1
            slot.completed, slot.error = self.clock(), None
            return provider, slot, snapshot, False

    async def scan(self, params: ScanParams):
        _, _, snapshot, stale = await self._chain(params.exchange, params.underlying, params.force)
        return await asyncio.to_thread(
            build_scan, snapshot, params, now_ms=int(self.wall() * 1000), stale=stale
        )

    async def depth(self, exchange, underlying, symbol, limit, sell_qty):
        provider, slot, snapshot, stale = await self._chain(exchange, underlying)
        if stale:
            raise OptionsUpstreamError("无法确认最新活跃期权链")
        key = symbol, limit
        async with slot.book_lock:
            now_ms = int(self.wall() * 1000)
            if not any(
                q.instrument.symbol == symbol
                and q.instrument.side == "PUT"
                and q.instrument.expiry_ms > now_ms
                for q in snapshot.quotes
            ):
                raise UnknownContract("合约不在当前标的活跃链中")
            entry = slot.books.get(key)
            if entry and self.clock() - entry[0] < 5:
                book = ORDER_BOOK.unpack(entry[1])
            else:
                book = await provider.fetch_depth(symbol, limit)
                slot.books[key] = self.clock(), ORDER_BOOK.pack(book)
                slot.books.move_to_end(key)
                while len(slot.books) > 8:
                    slot.books.popitem(last=False)
        result = OptionsOrderBookResponse(
            exchange=snapshot.exchange,
            underlying=snapshot.underlying,
            symbol=symbol,
            as_of_ms=book.as_of_ms,
            bids=list(book.bids),
            asks=list(book.asks),
            sell_qty=sell_qty,
        )
        if sell_qty is not None:
            with localcontext() as ctx:
                ctx.prec = 128
                remaining, proceeds = sell_qty, Decimal(0)
                for price, qty in book.bids:
                    take = min(remaining, qty)
                    proceeds += price * take
                    remaining -= take
                    if remaining == 0:
                        break
                filled = sell_qty - remaining
                result.fillable_at_bid1 = bool(book.bids and book.bids[0][1] >= sell_qty)
                result.filled_qty = filled
                result.estimated_fill_vwap = proceeds / filled if filled else None
                result.depth_coverage_ratio = filled / sell_qty
        return result

    async def aclose(self) -> None:
        await self.registry.aclose()
        self._slots.clear()

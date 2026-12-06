"""按交易所与标的单飞刷新，只缓存上游数据，不缓存用户预算和筛选结果。"""

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import Literal
from zlib import error as ZlibError

from app.models.options_put import Book, ChainSnapshot, OptionsOrderBookResponse, ScanParams
from app.models.options_radar import RadarDepthLevel, RadarDepthResponse
from app.services.options.analytics import build_scan
from app.services.options.providers.base import (
    CacheCodec,
    OptionsProviderRegistry,
    OptionsUpstreamError,
    UnknownContract,
)
from app.services.options.providers.binance import BinanceOptionsProvider
from app.services.options.providers.okx import OKXOptionsProvider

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
        self.registry = registry or OptionsProviderRegistry(
            [BinanceOptionsProvider(), OKXOptionsProvider()]
        )
        self.clock = clock
        self.wall = wall
        self._slots: dict[tuple[str, str], _Slot] = {}

    @staticmethod
    def _unpack_snapshot(slot: _Slot) -> ChainSnapshot | None:
        if slot.snapshot is None:
            return None
        try:
            return SNAPSHOT.unpack(slot.snapshot)
        except (ZlibError, ValueError, TypeError):
            slot.snapshot = None
            slot.acquired = float("-inf")
            return None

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
                if now - slot.acquired <= 60:
                    cached = self._unpack_snapshot(slot)
                    if cached is not None:
                        return provider, slot, cached, True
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
                cached = self._unpack_snapshot(slot)
                if cached is not None:
                    return provider, slot, cached, False
            try:
                snapshot = await provider.fetch_snapshot(underlying)
            except OptionsUpstreamError as exc:
                slot.error = str(exc)
                slot.completed = self.clock()
                slot.generation += 1
                if slot.completed - slot.acquired <= 60:
                    cached = self._unpack_snapshot(slot)
                    if cached is not None:
                        return provider, slot, cached, True
                raise
            slot.snapshot, slot.acquired = SNAPSHOT.pack(snapshot), now
            slot.generation += 1
            slot.completed, slot.error = self.clock(), None
            return provider, slot, snapshot, False

    async def get_chain(
        self, exchange: str, underlying: str, *, force: bool = False
    ) -> tuple[ChainSnapshot, bool]:
        _, _, snapshot, stale = await self._chain(exchange, underlying, force)
        return snapshot, stale

    async def scan(self, params: ScanParams):
        _, _, snapshot, stale = await self._chain(params.exchange, params.underlying, params.force)
        return await asyncio.to_thread(
            build_scan, snapshot, params, now_ms=int(self.wall() * 1000), stale=stale
        )

    async def _active_book(self, exchange, underlying, symbol, limit, *, put_only):
        provider, slot, snapshot, stale = await self._chain(exchange, underlying)
        if stale:
            raise OptionsUpstreamError("无法确认最新活跃期权链")
        async with slot.book_lock:
            now_ms = int(self.wall() * 1000)
            instrument = next((
                q.instrument for q in snapshot.quotes
                if q.instrument.symbol == symbol and q.instrument.expiry_ms > now_ms
                and (not put_only or q.instrument.side == "PUT")
            ), None)
            if instrument is None:
                raise UnknownContract("合约不在当前标的活跃链中")
            now = self.clock()
            # 从最新写入的盘口开始检查，复用不会延长原有有效期。
            for book_key, (acquired, blob) in list(reversed(slot.books.items())):
                name, size = book_key
                if (
                    name == symbol
                    and (size == limit or (not put_only and size >= limit))
                    and now - acquired < 5
                ):
                    try:
                        raw = ORDER_BOOK.unpack(blob)
                    except (ZlibError, ValueError, TypeError):
                        slot.books.pop(book_key, None)
                        continue
                    if instrument.expiry_ms <= int(self.wall() * 1000):
                        raise UnknownContract("合约已到期")
                    book = Book(raw.as_of_ms, raw.bids[:limit], raw.asks[:limit])
                    return snapshot, instrument, book
            book = await provider.fetch_depth(symbol, limit)
            if instrument.expiry_ms <= int(self.wall() * 1000):
                raise UnknownContract("合约已到期")
            key = symbol, limit
            slot.books[key] = self.clock(), ORDER_BOOK.pack(book)
            slot.books.move_to_end(key)
            while len(slot.books) > 8:
                slot.books.popitem(last=False)
            return snapshot, instrument, book

    async def depth(self, exchange, underlying, symbol, limit, sell_qty):
        if limit <= 0:
            raise ValueError("盘口档数须为正数")
        if sell_qty is not None and (not sell_qty.is_finite() or sell_qty <= 0):
            raise ValueError("卖出张数须为正数")
        snapshot, instrument, book = await self._active_book(
            exchange, underlying, symbol, limit, put_only=True
        )
        if instrument.quote_currency != "USDT":
            with localcontext(prec=128):
                book = Book(
                    book.as_of_ms,
                    tuple((p * snapshot.index_price, q) for p, q in book.bids),
                    tuple((p * snapshot.index_price, q) for p, q in book.asks),
                )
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

    async def radar_depth(
        self, exchange: str, underlying: str, symbol: str, limit: int, *,
        order_side: Literal["sell", "buy"] = "sell", order_qty: Decimal | None = None,
    ) -> RadarDepthResponse:
        if limit <= 0 or order_side not in ("sell", "buy"):
            raise ValueError("盘口档数或订单方向无效")
        if order_qty is not None and (not order_qty.is_finite() or order_qty <= 0):
            raise ValueError("订单张数须为正数")
        snapshot, i, book = await self._active_book(exchange, underlying, symbol, limit,
                                                    put_only=False)
        with localcontext(prec=128):
            rate = snapshot.index_price if i.quote_currency != "USDT" else Decimal(1)

            def levels(rows):
                return [
                    RadarDepthLevel(
                        price_usd=p * rate, native_price=p, qty=q,
                        covered_underlying_qty=q * i.unit, native_notional=p * q * i.unit,
                        usd_notional=p * rate * q * i.unit,
                    )
                    for p, q in rows
                ]

            notes = (
                [f"OKX 原始盘口按 {i.quote_currency} 报价，USD 价格按当前指数价折算（1 张 = {i.unit} {snapshot.underlying}）"]
                if i.quote_currency != "USDT"
                else []
            )
            result = RadarDepthResponse(
                exchange=snapshot.exchange, underlying=snapshot.underlying, symbol=symbol,
                as_of_ms=book.as_of_ms, index_price=snapshot.index_price, side=i.side, unit=i.unit,
                settlement_type=i.settlement_type, settle_currency=i.settle_currency,
                quote_currency=i.quote_currency, order_side=order_side, order_qty=order_qty,
                bids=levels(book.bids), asks=levels(book.asks), notes=notes,
            )
            if order_qty is not None:
                rows = book.bids if order_side == "sell" else book.asks
                remaining, weighted = order_qty, Decimal(0)
                for price, qty in rows:
                    take = min(remaining, qty)
                    weighted += price * take
                    remaining -= take
                    if not remaining:
                        break
                filled = order_qty - remaining
                result.fillable_at_top = bool(rows and rows[0][1] >= order_qty)
                result.filled_qty = filled
                result.remaining_qty = remaining
                result.covered_underlying_qty = filled * i.unit
                result.estimated_fill_vwap_native = weighted / filled if filled else None
                result.estimated_fill_vwap_usd = weighted * rate / filled if filled else None
                result.depth_coverage_ratio = filled / order_qty
            return result

    async def aclose(self) -> None:
        await self.registry.aclose()
        self._slots.clear()

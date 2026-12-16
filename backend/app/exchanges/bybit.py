from app.exchanges.base import (
    ExchangeAdapter,
    compact_usdt_symbol,
    normalize_usdt_symbol,
    order_book_snapshot,
    parse_datetime_ms,
    parse_float,
    utc_now,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot


class BybitAdapter(ExchangeAdapter):
    name = "bybit"

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        payload = await self.get_json("https://api.bybit.com/v5/market/tickers?category=spot")
        return self._parse(payload.get("result", {}).get("list", []), MarketType.SPOT)

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        payload = await self.get_json("https://api.bybit.com/v5/market/tickers?category=linear")
        return self._parse(payload.get("result", {}).get("list", []), MarketType.FUTURE)

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        raw = compact_usdt_symbol(symbol, raw_symbol)
        category = "spot" if market_type == MarketType.SPOT else "linear"
        payload = await self.get_json(
            f"https://api.bybit.com/v5/market/orderbook?category={category}&symbol={raw}&limit={limit}"
        )
        payload = payload if isinstance(payload, dict) else {}
        result = payload.get("result")
        result = result if isinstance(result, dict) else {}
        timestamp = None
        for candidate in (result.get("cts"), result.get("ts")):
            if isinstance(candidate, bool):
                continue
            try:
                timestamp = parse_datetime_ms(candidate)
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            if timestamp is not None:
                break
        return order_book_snapshot(
            exchange=self.name,
            market_type=market_type,
            symbol=symbol,
            raw_symbol=raw,
            bids=result.get("b", []),
            asks=result.get("a", []),
            timestamp=timestamp,
        )

    def _parse(self, data: list[dict], market_type: MarketType) -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in data:
            raw = item.get("symbol", "")
            if not raw.endswith("USDT"):
                continue
            bid = parse_float(item.get("bid1Price"))
            ask = parse_float(item.get("ask1Price"))
            if not bid or not ask:
                continue
            symbol, base, quote = normalize_usdt_symbol(raw)
            funding = parse_float(item.get("fundingRate"))
            interval = parse_float(item.get("fundingIntervalHour"))
            turnover = parse_float(item.get("turnover24h"))
            raw_cap = parse_float(item.get("fundingCap"))
            upper_cap = parse_float(item.get("upperFundingRate"))
            lower_floor = parse_float(item.get("lowerFundingRate"))
            if market_type == MarketType.FUTURE:
                if upper_cap is not None or lower_floor is not None:
                    cap_pct = abs(upper_cap) * 100 if upper_cap is not None else (abs(lower_floor) * 100 if lower_floor is not None else None)
                    floor_pct = (-abs(lower_floor) * 100) if lower_floor is not None else (-cap_pct if cap_pct is not None else None)
                elif raw_cap is not None and raw_cap > 0:
                    cap_pct = raw_cap * 100
                    floor_pct = -raw_cap * 100
                else:
                    cap_pct = None
                    floor_pct = None
            else:
                cap_pct = None
                floor_pct = None
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base,
                    quote=quote,
                    exchange=self.name,
                    market_type=market_type,
                    bid=bid,
                    ask=ask,
                    bid_size=parse_float(item.get("bid1Size")),
                    ask_size=parse_float(item.get("ask1Size")),
                    volume_24h_usdt=turnover,
                    funding_rate_pct=funding * 100 if funding is not None else None,
                    funding_interval_hours=int(interval) if interval is not None and market_type == MarketType.FUTURE else None,
                    funding_next_time=parse_datetime_ms(item.get("nextFundingTime")),
                    funding_cap_pct=cap_pct,
                    funding_floor_pct=floor_pct,
                    mark_price=parse_float(item.get("markPrice")),
                    index_price=parse_float(item.get("indexPrice")),
                    timestamp=now,
                    raw_symbol=raw,
                )
            )
        return rows

from app.exchanges.base import (
    ExchangeAdapter,
    compact_usdt_symbol,
    next_aligned_funding_time,
    normalize_usdt_symbol,
    order_book_snapshot,
    parse_datetime_ms,
    parse_float,
    utc_now,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot


class _ContractMultipliers(dict[str, float]):
    """Keep the legacy mapping interface and carry metadata from the same response."""

    def __init__(self):
        super().__init__()
        self.tradfi_underlying_types: dict[str, str] = {}
        self.inactive_tradfi_symbols: set[str] = set()


class BinanceAdapter(ExchangeAdapter):
    name = "binance"
    spot_base_url = "https://data-api.binance.vision"
    futures_base_url = "https://fapi.binance.com"

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        data = await self.get_json(f"{self.spot_base_url}/api/v3/ticker/bookTicker")
        return self._parse_book_tickers(data, MarketType.SPOT)

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        book = await self.get_json(f"{self.futures_base_url}/fapi/v1/ticker/bookTicker")
        premium = await self.get_json(f"{self.futures_base_url}/fapi/v1/premiumIndex")
        funding_meta = await self._fetch_funding_meta()
        interval_by_symbol = {k: v[0] for k, v in funding_meta.items() if v[0] is not None}
        volume_by_symbol = await self._fetch_future_24h_volumes()
        contract_multipliers = await self._fetch_contract_multipliers()
        tradfi_underlying_types = getattr(contract_multipliers, "tradfi_underlying_types", {})
        inactive_tradfi_symbols = getattr(contract_multipliers, "inactive_tradfi_symbols", set())
        premium_by_symbol = {item["symbol"]: item for item in premium if item.get("symbol")}
        snapshots = self._parse_book_tickers(book, MarketType.FUTURE)
        now = utc_now()
        enriched = []
        for snapshot in snapshots:
            if snapshot.raw_symbol in inactive_tradfi_symbols:
                continue
            item = premium_by_symbol.get(snapshot.raw_symbol, {})
            funding = parse_float(item.get("lastFundingRate"))
            interval_hours = interval_by_symbol.get(snapshot.raw_symbol, 8)
            cap_pct, floor_pct = (funding_meta[snapshot.raw_symbol][1], funding_meta[snapshot.raw_symbol][2]) if snapshot.raw_symbol in funding_meta else (None, None)
            next_time = parse_datetime_ms(item.get("nextFundingTime")) or next_aligned_funding_time(
                now,
                interval_hours,
            )
            enriched.append(
                snapshot.model_copy(
                    update={
                        "funding_rate_pct": funding * 100 if funding is not None else None,
                        "funding_next_rate_pct": None,
                        "funding_interval_hours": interval_hours,
                        "funding_next_time": next_time,
                        "funding_cap_pct": cap_pct,
                        "funding_floor_pct": floor_pct,
                        "mark_price": parse_float(item.get("markPrice")),
                        "index_price": parse_float(item.get("indexPrice")),
                        "volume_24h_usdt": volume_by_symbol.get(snapshot.raw_symbol),
                        "tradfi_underlying_type": tradfi_underlying_types.get(snapshot.raw_symbol),
                        "contract_size_multiplier": contract_multipliers.get(
                            snapshot.raw_symbol
                        ),
                        "data_source": (
                            "Binance public bookTicker + premiumIndex + exchangeInfo"
                        ),
                        "upstream_timestamp": parse_datetime_ms(item.get("time")),
                    }
                )
            )
        return enriched

    async def _fetch_contract_multipliers(self) -> dict[str, float]:
        try:
            payload = await self.get_json(f"{self.futures_base_url}/fapi/v1/exchangeInfo")
        except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
            return {}
        rows = payload.get("symbols", []) if isinstance(payload, dict) else []
        multipliers = _ContractMultipliers()
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict) or not item.get("symbol"):
                continue
            contract_type = item.get("contractType")
            if not contract_type:
                continue
            symbol = str(item["symbol"])
            if item.get("status") != "TRADING":
                if contract_type == "TRADIFI_PERPETUAL":
                    multipliers.inactive_tradfi_symbols.add(symbol)
                continue
            multipliers[symbol] = 1.0
            underlying = item.get("underlyingType")
            if contract_type == "TRADIFI_PERPETUAL" and isinstance(underlying, str) and underlying.strip():
                multipliers.tradfi_underlying_types[symbol] = underlying.strip().upper()
        return multipliers

    async def fetch_trading_schedule(self) -> dict:
        return await self.get_json(f"{self.futures_base_url}/fapi/v1/tradingSchedule")

    async def _fetch_future_24h_volumes(self) -> dict[str, float]:
        try:
            rows = await self.get_json(f"{self.futures_base_url}/fapi/v1/ticker/24hr")
        except Exception:  # noqa: BLE001 - volume is supplementary market metadata.
            return {}
        volumes: dict[str, float] = {}
        for item in rows if isinstance(rows, list) else []:
            symbol = item.get("symbol")
            volume = parse_float(item.get("quoteVolume"))
            if symbol and volume is not None:
                volumes[symbol] = volume
        return volumes

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        raw = compact_usdt_symbol(symbol, raw_symbol)
        if market_type == MarketType.SPOT:
            url = f"{self.spot_base_url}/api/v3/depth?symbol={raw}&limit={limit}"
        else:
            url = f"{self.futures_base_url}/fapi/v1/depth?symbol={raw}&limit={limit}"
        payload = await self.get_json(url)
        ex_ts = (
            parse_datetime_ms(payload.get("T") or payload.get("E"))
            if isinstance(payload, dict)
            else None
        )
        return order_book_snapshot(
            exchange=self.name,
            market_type=market_type,
            symbol=symbol,
            raw_symbol=raw,
            bids=payload.get("bids", []) if isinstance(payload, dict) else [],
            asks=payload.get("asks", []) if isinstance(payload, dict) else [],
            timestamp=ex_ts,
        )

    async def _fetch_funding_meta(self) -> dict[str, tuple[int | None, float | None, float | None]]:
        """复用 fapi/v1/fundingInfo 一次读取周期与上下限（未在列表内的常规合约留 None 不伪造 cap）。"""
        try:
            rows = await self.get_json(f"{self.futures_base_url}/fapi/v1/fundingInfo")
        except Exception:  # noqa: BLE001 - interval metadata is supplementary.
            return {}
        meta: dict[str, tuple[int | None, float | None, float | None]] = {}
        for item in rows if isinstance(rows, list) else []:
            symbol = item.get("symbol")
            if not symbol:
                continue
            interval = parse_float(item.get("fundingIntervalHours"))
            cap = parse_float(item.get("adjustedFundingRateCap"))
            floor = parse_float(item.get("adjustedFundingRateFloor"))
            meta[symbol] = (
                int(interval) if interval is not None and interval > 0 else None,
                cap * 100 if cap is not None else None,
                floor * 100 if floor is not None else None,
            )
        return meta

    async def _fetch_funding_intervals(self) -> dict[str, int]:
        meta = await self._fetch_funding_meta()
        return {sym: iv for sym, (iv, _cap, _floor) in meta.items() if iv is not None}

    def _parse_book_tickers(self, data: list[dict], market_type: MarketType) -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in data:
            raw_symbol = item.get("symbol", "")
            if not raw_symbol.endswith("USDT"):
                continue
            bid = parse_float(item.get("bidPrice"))
            ask = parse_float(item.get("askPrice"))
            bid_size = parse_float(item.get("bidQty"))
            ask_size = parse_float(item.get("askQty"))
            if not bid or not ask:
                continue
            symbol, base, quote = normalize_usdt_symbol(raw_symbol)
            book_ts = parse_datetime_ms(item.get("time"))
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base,
                    quote=quote,
                    exchange=self.name,
                    market_type=market_type,
                    bid=bid,
                    ask=ask,
                    bid_size=bid_size,
                    ask_size=ask_size,
                    timestamp=now,
                    book_timestamp=book_ts,
                    quote_time_source="upstream" if book_ts is not None else "received",
                    raw_symbol=raw_symbol,
                    data_source="Binance public bookTicker",
                )
            )
        return rows

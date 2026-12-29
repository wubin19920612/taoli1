import asyncio
from time import monotonic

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
from app.services.exchange_open_gate import ContractOpenRule, parse_binance_open_rule

BINANCE_EXCHANGE_INFO_TTL_SECONDS = 300.0
BINANCE_FUNDING_INFO_TTL_SECONDS = 60.0
BINANCE_24H_VOLUME_TTL_SECONDS = 30.0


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

    def __init__(self, *args, include_usdc_perps: bool | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._include_usdc_perps = include_usdc_perps
        self._open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        self._last_known_funding_meta: dict[str, tuple[int | None, float | None, float | None]] = {}
        # 低频全市场元数据 TTL 缓存（纳入 cache_census），防并发惊群且异常保留旧缓存
        self._contract_multipliers_cache: _ContractMultipliers | None = None
        self._contract_multipliers_cached_at: float = 0.0
        self._contract_multipliers_lock = asyncio.Lock()
        self._funding_info_cache: dict[str, tuple[int | None, float | None, float | None]] | None = None
        self._funding_info_cached_at: float = 0.0
        self._funding_info_lock = asyncio.Lock()
        self._volume_24h_cache: dict[str, float] | None = None
        self._volume_24h_cached_at: float = 0.0
        self._volume_24h_lock = asyncio.Lock()

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        data = await self.get_json(f"{self.spot_base_url}/api/v3/ticker/bookTicker")
        return self._parse_book_tickers(data, MarketType.SPOT)

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        # 并发拉取高频盘口与溢价/资费接口，低频元数据走 TTL 缓存
        book, premium = await asyncio.gather(
            self.get_json(f"{self.futures_base_url}/fapi/v1/ticker/bookTicker"),
            self.get_json(f"{self.futures_base_url}/fapi/v1/premiumIndex"),
        )
        if type(self)._fetch_funding_intervals is BinanceAdapter._fetch_funding_intervals:
            funding_info = await self._fetch_funding_info()
            interval_by_symbol = {sym: info[0] for sym, info in funding_info.items() if info[0] is not None}
            caps_by_symbol = {sym: (info[1], info[2]) for sym, info in funding_info.items()}
            for sym, (iv, cap, floor) in funding_info.items():
                prev_iv, prev_cap, prev_floor = self._last_known_funding_meta.get(sym, (None, None, None))
                self._last_known_funding_meta[sym] = (
                    iv if iv is not None else prev_iv,
                    cap if cap is not None else prev_cap,
                    floor if floor is not None else prev_floor,
                )
        else:
            interval_by_symbol = await self._fetch_funding_intervals()
            caps_by_symbol = {}
            for sym, iv in interval_by_symbol.items():
                if iv is not None and iv > 0:
                    _, prev_cap, prev_floor = self._last_known_funding_meta.get(sym, (None, None, None))
                    self._last_known_funding_meta[sym] = (iv, prev_cap, prev_floor)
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
            cached_meta = self._last_known_funding_meta.get(snapshot.raw_symbol)
            fresh_iv = interval_by_symbol.get(snapshot.raw_symbol)
            interval_hours = fresh_iv or (cached_meta[0] if cached_meta and cached_meta[0] else None) or 8
            fresh_cap, fresh_floor = caps_by_symbol.get(snapshot.raw_symbol, (None, None))
            cap_pct = fresh_cap if fresh_cap is not None else (cached_meta[1] if cached_meta else None)
            floor_pct = fresh_floor if fresh_floor is not None else (cached_meta[2] if cached_meta else None)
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
        cached = self._contract_multipliers_cache
        if cached is not None and (monotonic() - self._contract_multipliers_cached_at) < BINANCE_EXCHANGE_INFO_TTL_SECONDS:
            return cached
        async with self._contract_multipliers_lock:
            cached = self._contract_multipliers_cache
            if cached is not None and (monotonic() - self._contract_multipliers_cached_at) < BINANCE_EXCHANGE_INFO_TTL_SECONDS:
                return cached
            try:
                payload = await self.get_json(f"{self.futures_base_url}/fapi/v1/exchangeInfo")
            except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
                return cached if cached is not None else {}
            rows = payload.get("symbols", []) if isinstance(payload, dict) else []
            multipliers = _ContractMultipliers()
            open_rules: dict[tuple[str, str], ContractOpenRule] = {}
            now_ms = int(utc_now().timestamp() * 1000)
            for item in rows if isinstance(rows, list) else []:
                if not isinstance(item, dict) or not item.get("symbol"):
                    continue
                contract_type = item.get("contractType")
                if not contract_type:
                    continue
                symbol = str(item["symbol"])
                rule = parse_binance_open_rule(item, market_type=MarketType.FUTURE, now_ms=now_ms)
                if rule.raw_symbol:
                    open_rules[(MarketType.FUTURE.value, rule.raw_symbol)] = rule
                if item.get("status") != "TRADING":
                    if contract_type == "TRADIFI_PERPETUAL":
                        multipliers.inactive_tradfi_symbols.add(symbol)
                    continue
                multipliers[symbol] = 1.0
                underlying = item.get("underlyingType")
                if contract_type == "TRADIFI_PERPETUAL" and isinstance(underlying, str) and underlying.strip():
                    multipliers.tradfi_underlying_types[symbol] = underlying.strip().upper()
            has_parsed_entries = bool(
                multipliers or multipliers.inactive_tradfi_symbols or open_rules
            )
            if not has_parsed_entries:
                return cached if cached is not None else multipliers
            if open_rules:
                self._open_rules = open_rules
            self._contract_multipliers_cache = multipliers
            self._contract_multipliers_cached_at = monotonic()
            return multipliers

    async def fetch_trading_schedule(self) -> dict:
        return await self.get_json(f"{self.futures_base_url}/fapi/v1/tradingSchedule")

    async def _fetch_future_24h_volumes(self) -> dict[str, float]:
        cached = self._volume_24h_cache
        if cached is not None and (monotonic() - self._volume_24h_cached_at) < BINANCE_24H_VOLUME_TTL_SECONDS:
            return cached
        async with self._volume_24h_lock:
            cached = self._volume_24h_cache
            if cached is not None and (monotonic() - self._volume_24h_cached_at) < BINANCE_24H_VOLUME_TTL_SECONDS:
                return cached
            try:
                rows = await self.get_json(f"{self.futures_base_url}/fapi/v1/ticker/24hr")
            except Exception:  # noqa: BLE001 - volume is supplementary market metadata.
                return cached if cached is not None else {}
            if not isinstance(rows, list):
                return cached if cached is not None else {}
            volumes: dict[str, float] = {}
            for item in rows:
                if not isinstance(item, dict):
                    continue
                symbol = item.get("symbol")
                volume = parse_float(item.get("quoteVolume"))
                if symbol and volume is not None:
                    volumes[symbol] = volume
            if not volumes:
                return cached if cached is not None else {}
            self._volume_24h_cache = volumes
            self._volume_24h_cached_at = monotonic()
            return volumes

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        raw_up = (raw_symbol or "").strip().upper()
        raw = raw_up if raw_up.endswith("USDC") else compact_usdt_symbol(symbol, raw_symbol)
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

    async def _fetch_funding_info(self) -> dict[str, tuple[int | None, float | None, float | None]]:
        cached = self._funding_info_cache
        if cached is not None and (monotonic() - self._funding_info_cached_at) < BINANCE_FUNDING_INFO_TTL_SECONDS:
            return cached
        async with self._funding_info_lock:
            cached = self._funding_info_cache
            if cached is not None and (monotonic() - self._funding_info_cached_at) < BINANCE_FUNDING_INFO_TTL_SECONDS:
                return cached
            try:
                rows = await self.get_json(f"{self.futures_base_url}/fapi/v1/fundingInfo")
            except Exception:  # noqa: BLE001 - funding metadata is supplementary.
                return cached if cached is not None else {}
            if not isinstance(rows, list):
                return cached if cached is not None else {}
            result: dict[str, tuple[int | None, float | None, float | None]] = {}
            for item in rows:
                if not isinstance(item, dict):
                    continue
                symbol = item.get("symbol")
                if not symbol:
                    continue
                interval = parse_float(item.get("fundingIntervalHours"))
                interval_hours = int(interval) if interval is not None and interval > 0 else None
                raw_cap = parse_float(item.get("adjustedFundingRateCap"))
                raw_floor = parse_float(item.get("adjustedFundingRateFloor"))
                cap_pct = raw_cap * 100 if raw_cap is not None else None
                floor_pct = raw_floor * 100 if raw_floor is not None else None
                if cap_pct is not None and floor_pct is None:
                    floor_pct = -abs(cap_pct)
                elif floor_pct is not None and cap_pct is None:
                    cap_pct = abs(floor_pct)
                if interval_hours is not None or cap_pct is not None or floor_pct is not None:
                    result[str(symbol)] = (interval_hours, cap_pct, floor_pct)
            if not result:
                return cached if cached is not None else {}
            self._funding_info_cache = result
            self._funding_info_cached_at = monotonic()
            return result

    async def _fetch_funding_intervals(self) -> dict[str, int]:
        info = await self._fetch_funding_info()
        return {sym: hours for sym, (hours, _, _) in info.items() if hours is not None}

    def _parse_book_tickers(self, data: list[dict], market_type: MarketType) -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        now = utc_now()
        allow_usdc_perp = self._include_usdc_perps
        if allow_usdc_perp is None:
            from app.core.config import get_settings

            allow_usdc_perp = get_settings().huice_v23_strategy_mode != "off"
        _banned_usdc_base = frozenset({
            "USDT", "USDC", "FDUSD", "BUSD", "TUSD", "USDP", "EUR", "USDE", "PNUT", "IP",
        })
        for item in data:
            raw_symbol = str(item.get("symbol", "") or "").strip().upper()
            orig_quote: str | None = None
            if raw_symbol.endswith("USDT"):
                symbol, base, quote = normalize_usdt_symbol(raw_symbol)
            elif allow_usdc_perp and market_type == MarketType.FUTURE and raw_symbol.endswith("USDC"):
                base_cand = raw_symbol[:-4]
                if not base_cand or base_cand in _banned_usdc_base or not base_cand.isalnum():
                    continue
                base = base_cand
                symbol = f"{base}USDT"
                quote = "USDT"
                orig_quote = "USDC"
            else:
                continue
            bid = parse_float(item.get("bidPrice"))
            ask = parse_float(item.get("askPrice"))
            bid_size = parse_float(item.get("bidQty"))
            ask_size = parse_float(item.get("askQty"))
            if not bid or not ask:
                continue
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
                    original_quote_currency=orig_quote,
                    data_source="Binance public bookTicker",
                )
            )
        return rows

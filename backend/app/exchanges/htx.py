import asyncio
import math
from urllib.parse import quote

from app.exchanges.base import (
    ExchangeAdapter,
    normalize_usdt_symbol,
    order_book_snapshot,
    parse_datetime_ms,
    parse_float,
    separated_usdt_symbol,
    utc_now,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot


class HTXAdapter(ExchangeAdapter):
    name = "htx"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._contract_multipliers: dict[str, float] = {}

    def _cache_contract_multiplier(self, contract_code: str, value: float | None) -> float | None:
        if value is None or not math.isfinite(value) or value <= 0:
            return None
        cache = getattr(self, "_contract_multipliers", None)
        if isinstance(cache, dict):
            cache[contract_code.upper()] = value
        return value

    def _get_cached_contract_multiplier(self, contract_code: str) -> float | None:
        cache = getattr(self, "_contract_multipliers", None)
        if not isinstance(cache, dict):
            return None
        value = cache.get(contract_code.upper())
        if value is not None and math.isfinite(value) and value > 0:
            return value
        return None

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        payload = await self.get_json("https://api.huobi.pro/market/tickers")
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in payload.get("data", []):
            raw = str(item.get("symbol", "")).upper()
            if not raw.endswith("USDT"):
                continue
            bid = parse_float(item.get("bid"))
            ask = parse_float(item.get("ask"))
            if not bid or not ask:
                continue
            symbol, base, quote = normalize_usdt_symbol(raw)
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base,
                    quote=quote,
                    exchange=self.name,
                    market_type=MarketType.SPOT,
                    bid=bid,
                    ask=ask,
                    volume_24h_usdt=parse_float(item.get("vol")),
                    timestamp=now,
                    raw_symbol=raw,
                )
            )
        return rows

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        url = "https://api.hbdm.com/linear-swap-ex/market/detail/batch_merged"
        payload = await self.get_json(url)
        contract_info = await self._fetch_contract_info()
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in payload.get("ticks", []):
            contract_code = item.get("contract_code", "")
            raw = str(contract_code).replace("-", "")
            if not raw.endswith("USDT"):
                continue
            tick = item.get("tick", item)
            bid = parse_float((tick.get("bid") or [None])[0] if isinstance(tick.get("bid"), list) else tick.get("bid"))
            ask = parse_float((tick.get("ask") or [None])[0] if isinstance(tick.get("ask"), list) else tick.get("ask"))
            if not bid or not ask:
                continue
            symbol, base, quote = normalize_usdt_symbol(raw)
            info = contract_info.get(contract_code, {})
            interval = parse_float(info.get("settlement_period"))
            contract_size = parse_float(info.get("contract_size"))
            if contract_size is None or not math.isfinite(contract_size) or contract_size <= 0:
                contract_size = self._get_cached_contract_multiplier(str(contract_code))
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base,
                    quote=quote,
                    exchange=self.name,
                    market_type=MarketType.FUTURE,
                    bid=bid,
                    ask=ask,
                    volume_24h_usdt=parse_float(tick.get("amount")),
                    funding_interval_hours=int(interval) if interval is not None and interval > 0 else 8,
                    funding_next_time=parse_datetime_ms(info.get("settlement_date")),
                    contract_size_multiplier=contract_size,
                    timestamp=now,
                    raw_symbol=contract_code,
                )
            )
        return rows

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        if market_type == MarketType.SPOT:
            raw = separated_usdt_symbol(symbol, "", raw_symbol).lower()
            url = f"https://api.huobi.pro/market/depth?symbol={raw}&type=step0&depth={limit}"
            payload = await self.get_json(url)
            multiplier: float | None = 1.0
            applied = True
        else:
            raw = separated_usdt_symbol(symbol, "-", raw_symbol)
            url = (
                "https://api.hbdm.com/linear-swap-ex/market/depth"
                f"?contract_code={raw}&type=step0&depth={limit}"
            )
            multiplier = self._get_cached_contract_multiplier(raw)
            if multiplier is None:
                payload, multiplier = await asyncio.gather(
                    self.get_json(url),
                    self._fetch_single_contract_multiplier(raw),
                )
            else:
                payload = await self.get_json(url)
            applied = multiplier is not None
        tick = payload.get("tick", {}) if isinstance(payload, dict) else {}
        timestamp = parse_datetime_ms(tick.get("ts")) if isinstance(tick, dict) else None
        return order_book_snapshot(
            exchange=self.name,
            market_type=market_type,
            symbol=symbol,
            raw_symbol=raw,
            bids=tick.get("bids", []) if isinstance(tick, dict) else [],
            asks=tick.get("asks", []) if isinstance(tick, dict) else [],
            timestamp=timestamp,
            size_multiplier=multiplier if multiplier is not None else 1.0,
            contract_size_applied=applied,
        )

    async def _fetch_single_contract_multiplier(self, contract_code: str) -> float | None:
        try:
            payload = await asyncio.wait_for(
                self.get_json(
                    f"https://api.hbdm.com/linear-swap-api/v1/swap_contract_info?contract_code={quote(contract_code, safe='')}"
                ),
                timeout=1.2,
            )
        except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
            return None
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        target = contract_code.upper()
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict):
                continue
            code = str(item.get("contract_code", "")).upper()
            if code and code != target:
                continue
            cs = self._cache_contract_multiplier(contract_code, parse_float(item.get("contract_size")))
            if cs is not None:
                return cs
        return None

    async def _fetch_contract_info(self) -> dict[str, dict]:
        try:
            payload = await self.get_json("https://api.hbdm.com/linear-swap-api/v1/swap_contract_info")
        except Exception:
            return {}
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        info: dict[str, dict] = {}
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict):
                continue
            code = item.get("contract_code")
            if not code:
                continue
            info[code] = item
            self._cache_contract_multiplier(str(code), parse_float(item.get("contract_size")))
        return info

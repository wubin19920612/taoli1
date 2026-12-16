import asyncio
from datetime import datetime
import math
from urllib.parse import quote

from app.exchanges.base import (
    ExchangeAdapter,
    next_aligned_funding_time,
    normalize_usdt_symbol,
    order_book_snapshot,
    parse_datetime_ms,
    parse_float,
    utc_now,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot


def okx_ticker_volume_24h_usdt(item: dict, market_type: MarketType) -> float | None:
    quote_volume = parse_float(item.get("volCcyQuote24h"))
    if quote_volume is not None and quote_volume >= 0:
        return quote_volume

    volume = parse_float(item.get("volCcy24h"))
    if volume is None or volume < 0:
        return None
    if market_type == MarketType.SPOT:
        return volume

    price = parse_float(item.get("last"))
    if price is None or price <= 0:
        bid = parse_float(item.get("bidPx"))
        ask = parse_float(item.get("askPx"))
        if bid is not None and bid > 0 and ask is not None and ask > 0:
            price = (bid + ask) / 2
    if price is None or price <= 0:
        return None
    return volume * price


class OKXAdapter(ExchangeAdapter):
    name = "okx"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._last_known_intervals: dict[str, int] = {}
        self._contract_multipliers: dict[str, float] = {}

    def _cache_contract_multiplier(self, inst_id: str, value: float | None) -> float | None:
        if value is None or not math.isfinite(value) or value <= 0:
            return None
        cache = getattr(self, "_contract_multipliers", None)
        if isinstance(cache, dict):
            cache[inst_id.upper()] = value
        return value

    def _get_cached_contract_multiplier(self, inst_id: str) -> float | None:
        cache = getattr(self, "_contract_multipliers", None)
        if not isinstance(cache, dict):
            return None
        value = cache.get(inst_id.upper())
        if value is not None and math.isfinite(value) and value > 0:
            return value
        return None

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        payload = await self.get_json("https://www.okx.com/api/v5/market/tickers?instType=SPOT")
        return self._parse_tickers(payload.get("data", []), MarketType.SPOT)

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        payload = await self.get_json("https://www.okx.com/api/v5/market/tickers?instType=SWAP")
        tickers = self._parse_tickers(payload.get("data", []), MarketType.FUTURE)
        funding_by_symbol = await self._fetch_funding_by_symbol(tickers)
        contract_multipliers = await self._fetch_contract_multipliers()
        enriched: list[MarketSnapshot] = []
        for row in tickers:
            item = funding_by_symbol.get(row.raw_symbol, {})
            funding = parse_float(item.get("fundingRate"))
            next_funding = parse_float(item.get("nextFundingRate"))
            max_funding = parse_float(item.get("maxFundingRate"))
            min_funding = parse_float(item.get("minFundingRate"))
            premium = parse_float(item.get("premium"))
            formula_type_raw = item.get("formulaType")
            formula_type = str(formula_type_raw).strip() if isinstance(formula_type_raw, str) and formula_type_raw.strip() else None
            method_raw = item.get("method")
            method = str(method_raw).strip() if isinstance(method_raw, str) and method_raw.strip() else None
            funding_time = parse_datetime_ms(item.get("fundingTime"))
            next_funding_time = parse_datetime_ms(item.get("nextFundingTime"))
            inferred_interval = _funding_interval_hours(funding_time, next_funding_time)
            if inferred_interval is not None:
                self._last_known_intervals[row.raw_symbol] = inferred_interval
            interval_hours = inferred_interval or self._last_known_intervals.get(row.raw_symbol) or 8
            if next_funding is not None:
                resolved_next_time = next_funding_time or funding_time
            elif funding is not None:
                resolved_next_time = funding_time
            else:
                resolved_next_time = (
                    funding_time
                    or next_funding_time
                    or next_aligned_funding_time(utc_now(), interval_hours)
                )
            cap_pct = max_funding * 100 if max_funding is not None else None
            floor_pct = min_funding * 100 if min_funding is not None else None
            if cap_pct is not None and floor_pct is None:
                floor_pct = -abs(cap_pct)
            elif floor_pct is not None and cap_pct is None:
                cap_pct = abs(floor_pct)
            enriched.append(
                row.model_copy(
                    update={
                        "funding_rate_pct": funding * 100 if funding is not None else None,
                        "funding_next_rate_pct": next_funding * 100 if next_funding is not None else None,
                        "funding_interval_hours": interval_hours,
                        "funding_next_time": resolved_next_time,
                        "funding_cap_pct": cap_pct,
                        "funding_floor_pct": floor_pct,
                        "premium_index_pct": premium * 100 if premium is not None else None,
                        "funding_formula_type": formula_type,
                        "funding_method": method,
                        "contract_size_multiplier": (
                            contract_multipliers.get(row.raw_symbol)
                            or self._get_cached_contract_multiplier(row.raw_symbol)
                        ),
                    }
                )
            )
        return enriched

    async def _fetch_contract_multipliers(self) -> dict[str, float]:
        try:
            payload = await self.get_json(
                "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
            )
        except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
            return {}
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        multipliers: dict[str, float] = {}
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict) or not item.get("instId"):
                continue
            multiplier = _parse_okx_contract_multiplier(item)
            if multiplier is not None:
                inst_id = str(item["instId"])
                multipliers[inst_id] = multiplier
                self._cache_contract_multiplier(inst_id, multiplier)
        return multipliers

    async def _fetch_single_contract_multiplier(self, inst_id: str) -> float | None:
        try:
            payload = await asyncio.wait_for(
                self.get_json(
                    f"https://www.okx.com/api/v5/public/instruments?instType=SWAP&instId={quote(inst_id, safe='')}"
                ),
                timeout=1.2,
            )
        except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
            return None
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        target = inst_id.upper()
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict):
                continue
            row_id = str(item.get("instId", "")).upper()
            if row_id and row_id != target:
                continue
            multiplier = _parse_okx_contract_multiplier(item)
            if multiplier is not None:
                return self._cache_contract_multiplier(inst_id, multiplier)
        return None

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        inst_id = _inst_id(symbol, raw_symbol, market_type)
        book_url = f"https://www.okx.com/api/v5/market/books?instId={inst_id}&sz={limit}"
        if market_type == MarketType.SPOT:
            payload = await self.get_json(book_url)
            multiplier: float | None = 1.0
            applied = True
        else:
            multiplier = self._get_cached_contract_multiplier(inst_id)
            if multiplier is None:
                payload, multiplier = await asyncio.gather(
                    self.get_json(book_url),
                    self._fetch_single_contract_multiplier(inst_id),
                )
            else:
                payload = await self.get_json(book_url)
            applied = multiplier is not None
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        if not rows:
            return None
        row = rows[0]
        timestamp = parse_datetime_ms(row.get("ts")) if isinstance(row, dict) else None
        return order_book_snapshot(
            exchange=self.name,
            market_type=market_type,
            symbol=symbol,
            raw_symbol=inst_id,
            bids=row.get("bids", []) if isinstance(row, dict) else [],
            asks=row.get("asks", []) if isinstance(row, dict) else [],
            timestamp=timestamp,
            size_multiplier=multiplier if multiplier is not None else 1.0,
            contract_size_applied=applied,
        )

    async def _fetch_funding_by_symbol(
        self,
        tickers: list[MarketSnapshot],
    ) -> dict[str, dict]:
        if not tickers:
            return {}
        try:
            payload = await self.get_json(
                "https://www.okx.com/api/v5/public/funding-rate?instId=ANY"
            )
        except Exception:  # noqa: BLE001 - funding metadata is supplementary.
            return {}
        rows = payload.get("data", [])
        return {
            item.get("instId", ""): item
            for item in rows
            if item.get("instId")
        }

    def _parse_tickers(self, data: list[dict], market_type: MarketType) -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in data:
            raw = item.get("instId", "")
            if "USDT" not in raw:
                continue
            try:
                symbol, base, quote = normalize_usdt_symbol(raw)
            except ValueError:
                continue
            bid = parse_float(item.get("bidPx"))
            ask = parse_float(item.get("askPx"))
            if not bid or not ask:
                continue
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base,
                    quote=quote,
                    exchange=self.name,
                    market_type=market_type,
                    bid=bid,
                    ask=ask,
                    bid_size=parse_float(item.get("bidSz")),
                    ask_size=parse_float(item.get("askSz")),
                    volume_24h_usdt=okx_ticker_volume_24h_usdt(item, market_type),
                    timestamp=now,
                    raw_symbol=raw,
                    data_source=f"OKX public {market_type.value} tickers",
                    upstream_timestamp=parse_datetime_ms(item.get("ts")),
                )
            )
        return rows


def _parse_okx_contract_multiplier(item: dict) -> float | None:
    contract_value = parse_float(item.get("ctVal"))
    contract_multiple = parse_float(item.get("ctMult"))
    if contract_value is None or not math.isfinite(contract_value) or contract_value <= 0:
        return None
    if contract_multiple is not None:
        if not math.isfinite(contract_multiple) or contract_multiple <= 0:
            return None
        multiplier = contract_value * contract_multiple
    else:
        multiplier = contract_value
    return multiplier if (math.isfinite(multiplier) and multiplier > 0) else None


def _funding_interval_hours(funding_time: datetime | None, next_funding_time: datetime | None) -> int | None:
    if funding_time is None or next_funding_time is None:
        return None
    seconds = (next_funding_time - funding_time).total_seconds()
    if seconds <= 0:
        return None
    hours = seconds / 3600
    rounded = round(hours)
    if rounded <= 0:
        return None
    return rounded


def _inst_id(symbol: str, raw_symbol: str, market_type: MarketType) -> str:
    candidate = raw_symbol.upper()
    if "-" in candidate and "USDT" in candidate:
        return candidate
    _, base, quote = normalize_usdt_symbol(symbol)
    if market_type == MarketType.FUTURE:
        return f"{base}-{quote}-SWAP"
    return f"{base}-{quote}"

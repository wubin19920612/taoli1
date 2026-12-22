import asyncio
import math
from datetime import UTC, datetime
from urllib.parse import quote

from app.exchanges.base import (
    ExchangeAdapter,
    next_aligned_funding_time,
    normalize_usdt_symbol,
    order_book_snapshot,
    parse_datetime_seconds,
    parse_float,
    separated_usdt_symbol,
    utc_now,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot
from app.services.exchange_open_gate import ContractOpenRule, parse_gate_open_rule


class GateAdapter(ExchangeAdapter):
    name = "gate"

    def __init__(self, client=None, *, bbo_runtime=None, batch_quotes_executable=False):
        super().__init__(client)
        self.bbo_runtime = bbo_runtime
        self.batch_quotes_executable = batch_quotes_executable
        self._contract_multipliers: dict[str, float] = {}
        self._open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        self._last_known_funding_meta: dict[str, tuple[int | None, float | None, float | None]] = {}

    def _cache_contract_multiplier(self, contract: str, value: float | None) -> float | None:
        if value is None or not math.isfinite(value) or value <= 0:
            return None
        cache = getattr(self, "_contract_multipliers", None)
        if isinstance(cache, dict):
            cache[contract.upper()] = value
        return value

    def _get_cached_contract_multiplier(self, contract: str) -> float | None:
        cache = getattr(self, "_contract_multipliers", None)
        if not isinstance(cache, dict):
            return None
        value = cache.get(contract.upper())
        if value is not None and math.isfinite(value) and value > 0:
            return value
        return None

    def _merge_bbo(self, row: MarketSnapshot) -> MarketSnapshot:
        # Compatibility for callers with an existing snapshot. Collection uses
        # _bbo_fields before construction, avoiding a second snapshot per ticker.
        if self.batch_quotes_executable:
            return row
        scale = row.contract_size_multiplier if row.market_type == MarketType.FUTURE else 1
        fields = self._bbo_fields(row.market_type, row.raw_symbol, scale)
        if fields.get("is_estimated"):
            fields["estimated_fields"] = list(dict.fromkeys([*row.estimated_fields, "bid", "ask"]))
        return row.model_copy(update=fields)

    def _bbo_fields(self, kind, raw_symbol, scale):
        if self.batch_quotes_executable:
            return {}
        stage = "get_fresh"
        try:
            bbo = self.bbo_runtime.get_fresh(kind, raw_symbol) if self.bbo_runtime else None
            allow_unknown_size = str(kind) == "future"
            # Futures B/A are contracts (None marks <1 contract truncated to 0 by Gate WS);
            # snapshots store base quantity. Reject missing metadata and overflow/underflow
            # rather than invent depth.
            if bbo is not None and (
                scale is None or isinstance(scale, bool) or not math.isfinite(scale) or scale <= 0
                or any(
                    (not allow_unknown_size) if size is None
                    else (isinstance(size, bool) or not math.isfinite(size * scale) or size * scale <= 0)
                    for size in (bbo[1], bbo[3])
                )
            ):
                bbo = None
            fields = None
            if bbo is not None:
                bid, bid_size, ask, ask_size, stamp, _, _ = bbo
                fields = {
                    "bid": bid,
                    "ask": ask,
                    "bid_size": None if bid_size is None else bid_size * scale,
                    "ask_size": None if ask_size is None else ask_size * scale,
                    "upstream_timestamp": datetime.fromtimestamp(stamp / 1000, tz=UTC),
                    "quote_time_source": "ws",
                }
            stage = "record_merge"
            if self.bbo_runtime is not None:
                self.bbo_runtime.record_merge(bbo is not None)
            if fields is not None:
                return fields
        except Exception as exc:  # noqa: BLE001 - isolate optional BBO failure per ticker.
            try:
                self.bbo_runtime.record_merge_error(stage, exc)
            except Exception:  # noqa: BLE001, S110 - do not recursively log a diagnostics failure.
                pass
        return {"is_estimated": True, "estimated_fields": ["bid", "ask"],
                "quote_time_source": "received_batch"}

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        data = await self.get_json("https://api.gateio.ws/api/v4/spot/tickers")
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in data:
            raw = str(item.get("currency_pair", "")).replace("_", "")
            if not raw.endswith("USDT"):
                continue
            bid = parse_float(item.get("highest_bid"))
            ask = parse_float(item.get("lowest_ask"))
            if not bid or not ask:
                continue
            symbol, base, quote = normalize_usdt_symbol(raw)
            vol = parse_float(item.get("quote_volume"))
            fields = {
                "symbol": symbol,
                "base": base,
                "quote": quote,
                "exchange": self.name,
                "market_type": MarketType.SPOT,
                "bid": bid,
                "ask": ask,
                "volume_24h_usdt": vol,
                "timestamp": now,
                "raw_symbol": item.get("currency_pair", raw),
                "data_source": "Gate public spot tickers",
                "upstream_timestamp": parse_datetime_seconds(item.get("time")),
            }
            fields.update(self._bbo_fields(MarketType.SPOT, fields["raw_symbol"], 1))
            rows.append(MarketSnapshot(**fields))
        return rows

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        data = await self.get_json("https://api.gateio.ws/api/v4/futures/usdt/tickers")
        contract_info = await self._fetch_contract_info()
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in data:
            raw = str(item.get("contract", "")).replace("_", "")
            if not raw.endswith("USDT"):
                continue
            bid = parse_float(item.get("highest_bid"))
            ask = parse_float(item.get("lowest_ask"))
            if not bid or not ask:
                continue
            symbol, base, quote = normalize_usdt_symbol(raw)
            funding = parse_float(item.get("funding_rate"))
            indicative = parse_float(item.get("funding_rate_indicative"))
            contract = item.get("contract", raw)
            contract_metadata = contract_info.get(contract, {})
            interval_seconds = parse_float(item.get("funding_interval"))
            if interval_seconds is None:
                interval_seconds = parse_float(contract_metadata.get("funding_interval"))
            fresh_iv = int(interval_seconds / 3600) if (interval_seconds and interval_seconds > 0) else None
            raw_limit = parse_float(contract_metadata.get("funding_rate_limit"))
            if raw_limit is None:
                cap_ratio = parse_float(contract_metadata.get("funding_cap_ratio"))
                maint_rate = parse_float(contract_metadata.get("maintenance_rate"))
                if cap_ratio is not None and maint_rate is not None and cap_ratio > 0 and maint_rate > 0:
                    raw_limit = cap_ratio * maint_rate
            fresh_cap = abs(raw_limit) * 100 if raw_limit is not None and raw_limit > 0 else None
            fresh_floor = -fresh_cap if fresh_cap is not None else None
            cached_meta = self._last_known_funding_meta.get(contract)
            resolved_iv = fresh_iv or (cached_meta[0] if cached_meta and cached_meta[0] else None)
            cap_pct = fresh_cap if fresh_cap is not None else (cached_meta[1] if cached_meta else None)
            floor_pct = fresh_floor if fresh_floor is not None else (cached_meta[2] if cached_meta else None)
            if fresh_iv is not None or fresh_cap is not None or fresh_floor is not None:
                self._last_known_funding_meta[contract] = (resolved_iv, cap_pct, floor_pct)
            interval_hours = resolved_iv or 8
            next_time = parse_datetime_seconds(item.get("funding_next_apply")) or next_aligned_funding_time(
                now,
                interval_hours,
            )
            raw_multiplier = parse_float(contract_metadata.get("quanto_multiplier"))
            contract_multiplier = (
                self._cache_contract_multiplier(contract, raw_multiplier)
                or self._get_cached_contract_multiplier(contract)
            )
            fields = {
                "symbol": symbol,
                "base": base,
                "quote": quote,
                "exchange": self.name,
                "market_type": MarketType.FUTURE,
                "bid": bid,
                "ask": ask,
                "volume_24h_usdt": parse_float(item.get("volume_24h_quote")),
                "funding_rate_pct": funding * 100 if funding is not None else None,
                "funding_next_rate_pct": indicative * 100 if indicative is not None else None,
                "funding_interval_hours": interval_hours,
                "funding_next_time": next_time,
                "funding_cap_pct": cap_pct,
                "funding_floor_pct": floor_pct,
                "mark_price": parse_float(item.get("mark_price")),
                "index_price": parse_float(item.get("index_price")),
                "timestamp": now,
                "raw_symbol": contract,
                "contract_size_multiplier": contract_multiplier,
                "data_source": "Gate public futures tickers + contracts",
                "upstream_timestamp": parse_datetime_seconds(
                    item.get("time") or item.get("update_time")
                ),
            }
            fields.update(self._bbo_fields(
                MarketType.FUTURE, contract, fields["contract_size_multiplier"],
            ))
            rows.append(MarketSnapshot(**fields))
        return rows

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        raw = separated_usdt_symbol(symbol, "_", raw_symbol)
        if market_type == MarketType.SPOT:
            url = f"https://api.gateio.ws/api/v4/spot/order_book?currency_pair={raw}&limit={limit}"
            payload = await self.get_json(url)
            return order_book_snapshot(
                exchange=self.name,
                market_type=market_type,
                symbol=symbol,
                raw_symbol=raw,
                bids=payload.get("bids", []) if isinstance(payload, dict) else [],
                asks=payload.get("asks", []) if isinstance(payload, dict) else [],
                size_multiplier=1.0,
                contract_size_applied=True,
            )
        url = f"https://api.gateio.ws/api/v4/futures/usdt/order_book?contract={raw}&limit={limit}"
        multiplier = self._get_cached_contract_multiplier(raw)
        if multiplier is None:
            payload, multiplier = await asyncio.gather(
                self.get_json(url),
                self._fetch_single_contract_multiplier(raw),
            )
        else:
            payload = await self.get_json(url)
        return order_book_snapshot(
            exchange=self.name,
            market_type=market_type,
            symbol=symbol,
            raw_symbol=raw,
            bids=payload.get("bids", []) if isinstance(payload, dict) else [],
            asks=payload.get("asks", []) if isinstance(payload, dict) else [],
            size_multiplier=multiplier if multiplier is not None else 1.0,
            contract_size_applied=multiplier is not None,
        )

    async def _fetch_single_contract_multiplier(self, contract: str) -> float | None:
        try:
            row = await asyncio.wait_for(
                self.get_json(
                    f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{quote(contract, safe='')}"
                ),
                timeout=1.2,
            )
        except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
            return None
        if not isinstance(row, dict):
            return None
        return self._cache_contract_multiplier(contract, parse_float(row.get("quanto_multiplier")))

    async def _fetch_contract_info(self) -> dict[str, dict]:
        try:
            data = await self.get_json("https://api.gateio.ws/api/v4/futures/usdt/contracts")
        except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
            return {}
        if not isinstance(data, list):
            return {}
        info: dict[str, dict] = {}
        open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        now_ms = int(utc_now().timestamp() * 1000)
        for item in data:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not name:
                continue
            info[name] = item
            self._cache_contract_multiplier(str(name), parse_float(item.get("quanto_multiplier")))
            rule = parse_gate_open_rule(item, market_type=MarketType.FUTURE, now_ms=now_ms)
            if rule.raw_symbol:
                open_rules[(MarketType.FUTURE.value, rule.raw_symbol)] = rule
        if open_rules:
            self._open_rules = open_rules
        return info

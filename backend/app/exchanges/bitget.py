import asyncio
from datetime import datetime
from time import monotonic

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
from app.services.exchange_open_gate import ContractOpenRule, parse_bitget_open_rule

RTOKEN_SYMBOL_REFRESH_SECONDS = 300.0

# Fallback for a temporary product-metadata outage. The live product list remains
# authoritative and discovers later Bitget additions without a deployment.
KNOWN_RTOKEN_SPOT_SYMBOLS = frozenset(
    {
        "RAAPLUSDT",
        "RAMDUSDT",
        "RAMZNUSDT",
        "RBABAUSDT",
        "RCOINUSDT",
        "RCRCLUSDT",
        "RGMEUSDT",
        "RGOOGLUSDT",
        "RHOODUSDT",
        "RINTCUSDT",
        "RMCDUSDT",
        "RMETAUSDT",
        "RMSFTUSDT",
        "RMSTRUSDT",
        "RNFLXUSDT",
        "RNKEUSDT",
        "RNVDAUSDT",
        "RORCLUSDT",
        "RPLTRUSDT",
        "RQQQIUSDT",
        "RQQQMUSDT",
        "RQQQUSDT",
        "RSPYUSDT",
        "RSQQQUSDT",
        "RTQQQUSDT",
        "RTSLAUSDT",
        "RXOMUSDT",
    }
)


def rtoken_spot_symbols(products: list[dict]) -> set[str]:
    """Return Bitget stock RToken pairs, excluding ordinary R-prefixed assets."""
    symbols: set[str] = set()
    for product in products:
        raw_symbol = str(product.get("symbol", "")).strip().upper()
        base_coin = str(product.get("baseCoin", "")).strip()
        is_rtoken = (
            str(product.get("areaSymbol", "")).strip().lower() == "yes"
            and raw_symbol.endswith("USDT")
            and base_coin.startswith("r")
            and len(base_coin) > 1
            and raw_symbol == f"{base_coin.upper()}USDT"
        )
        if is_rtoken:
            symbols.add(raw_symbol)
    return symbols


class BitgetAdapter(ExchangeAdapter):
    name = "bitget"

    def __init__(
        self,
        *args,
        rtoken_symbol_refresh_seconds: float = RTOKEN_SYMBOL_REFRESH_SECONDS,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._rtoken_spot_symbols: set[str] = set(KNOWN_RTOKEN_SPOT_SYMBOLS)
        self._rtoken_symbols_refreshed_at: float | None = None
        self._rtoken_symbol_refresh_seconds = max(rtoken_symbol_refresh_seconds, 0.0)
        self._open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        self._last_known_funding_meta: dict[str, tuple[int | None, float | None, float | None]] = {}

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        payload, rtoken_symbols = await asyncio.gather(
            self.get_json("https://api.bitget.com/api/v2/spot/market/tickers"),
            self._fetch_rtoken_spot_symbols(),
        )
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        rows = rows if isinstance(rows, list) else []
        if rows and self._rtoken_symbols_refreshed_at is None:
            # 首次拉取尚未拿到任何有效 R-Token 符号表时严格 fail-closed，
            # 避免 3,000+ R*USDT 美股现货涌入并与 R 开头加密币（如 RON/RARE/RLC/REQ）跨所错配。
            raise RuntimeError("Bitget spot R-token symbol metadata unavailable")
        return self._parse(
            rows,
            MarketType.SPOT,
            rtoken_symbols=rtoken_symbols,
            upstream_timestamp=parse_datetime_ms(
                payload.get("requestTime") or payload.get("ts")
            ),
        )

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        url = "https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES"
        payload = await self.get_json(url)
        tickers = self._parse(
            payload.get("data", []),
            MarketType.FUTURE,
            upstream_timestamp=parse_datetime_ms(
                payload.get("requestTime") or payload.get("ts")
            ),
        )
        funding = await self._fetch_funding_rates()
        contract_multipliers = await self._fetch_contract_multipliers()
        enriched: list[MarketSnapshot] = []
        for row in tickers:
            item = funding.get(row.raw_symbol, {})
            next_time = parse_datetime_ms(item.get("nextUpdate"))
            funding_rate = parse_float(item.get("fundingRate"))
            interval_raw = parse_float(item.get("fundingRateInterval"))
            fresh_iv = int(interval_raw) if (interval_raw is not None and interval_raw > 0) else row.funding_interval_hours
            max_rate = parse_float(item.get("maxFundingRate"))
            min_rate = parse_float(item.get("minFundingRate"))
            fresh_cap = max_rate * 100 if max_rate is not None else None
            fresh_floor = min_rate * 100 if min_rate is not None else None
            if fresh_cap is not None and fresh_floor is None:
                fresh_floor = -abs(fresh_cap)
            elif fresh_floor is not None and fresh_cap is None:
                fresh_cap = abs(fresh_floor)
            cached_meta = self._last_known_funding_meta.get(row.raw_symbol)
            resolved_iv = fresh_iv if (fresh_iv is not None and fresh_iv > 0) else (cached_meta[0] if cached_meta else None)
            cap_pct = fresh_cap if fresh_cap is not None else (cached_meta[1] if cached_meta else None)
            floor_pct = fresh_floor if fresh_floor is not None else (cached_meta[2] if cached_meta else None)
            if fresh_iv is not None or fresh_cap is not None or fresh_floor is not None:
                self._last_known_funding_meta[row.raw_symbol] = (resolved_iv, cap_pct, floor_pct)
            enriched.append(
                row.model_copy(
                    update={
                        "funding_rate_pct": funding_rate * 100 if funding_rate is not None else row.funding_rate_pct,
                        "funding_next_rate_pct": None,
                        "funding_interval_hours": resolved_iv,
                        "funding_next_time": next_time if next_time is not None else row.funding_next_time,
                        "funding_cap_pct": cap_pct,
                        "funding_floor_pct": floor_pct,
                        "contract_size_multiplier": contract_multipliers.get(
                            row.raw_symbol
                        ),
                    }
                )
            )
        return enriched

    async def _fetch_contract_multipliers(self) -> dict[str, float]:
        try:
            payload = await self.get_json(
                "https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES"
            )
        except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
            return {}
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        multipliers: dict[str, float] = {}
        open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        now_ms = int(utc_now().timestamp() * 1000)
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict) or not item.get("symbol"):
                continue
            rule = parse_bitget_open_rule(item, market_type=MarketType.FUTURE, now_ms=now_ms)
            if rule.raw_symbol:
                open_rules[(MarketType.FUTURE.value, rule.raw_symbol)] = rule
            multiplier = parse_float(item.get("sizeMultiplier"))
            if multiplier is not None and multiplier > 0:
                multipliers[str(item["symbol"])] = multiplier
        if open_rules:
            self._open_rules = open_rules
        return multipliers

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        raw = compact_usdt_symbol(symbol, raw_symbol)
        if market_type == MarketType.SPOT:
            url = f"https://api.bitget.com/api/v2/spot/market/orderbook?symbol={raw}&type=step0&limit={limit}"
        else:
            url = (
                "https://api.bitget.com/api/v2/mix/market/orderbook"
                f"?symbol={raw}&productType=USDT-FUTURES&limit={limit}"
            )
        payload = await self.get_json(url)
        payload = payload if isinstance(payload, dict) else {}
        data = payload.get("data")
        data = data if isinstance(data, dict) else {}
        timestamp = None
        candidate = data.get("ts")
        if not isinstance(candidate, bool):
            try:
                timestamp = parse_datetime_ms(candidate)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        return order_book_snapshot(
            exchange=self.name,
            market_type=market_type,
            symbol=symbol,
            raw_symbol=raw,
            bids=data.get("bids", []),
            asks=data.get("asks", []),
            timestamp=timestamp,
        )

    async def _fetch_funding_rates(self) -> dict[str, dict]:
        try:
            payload = await self.get_json(
                "https://api.bitget.com/api/v2/mix/market/current-fund-rate?productType=USDT-FUTURES"
            )
        except Exception:  # noqa: BLE001 - 子接口瞬时失败复用 _last_known_funding_meta 防裸退
            return {}
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        return {item.get("symbol", ""): item for item in (rows if isinstance(rows, list) else []) if isinstance(item, dict) and item.get("symbol")}

    async def _fetch_rtoken_spot_symbols(self) -> set[str]:
        now = monotonic()
        if (
            self._rtoken_symbols_refreshed_at is not None
            and now - self._rtoken_symbols_refreshed_at < self._rtoken_symbol_refresh_seconds
        ):
            return self._rtoken_spot_symbols

        try:
            payload = await self.get_json("https://api.bitget.com/api/v2/spot/public/symbols")
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            discovered = rtoken_spot_symbols(rows if isinstance(rows, list) else [])
        except Exception:  # noqa: BLE001 - retain the last verified product metadata.
            return self._rtoken_spot_symbols

        if not discovered:
            # 上游返回空列表或结构异常时，保留已有已核验 R-Token 集合且不推进刷新时间戳，
            # 防止用 27 个硬编码回退集覆写 3,000+ 热缓存并锁死 300s。
            return self._rtoken_spot_symbols

        self._rtoken_spot_symbols = discovered
        self._rtoken_symbols_refreshed_at = now
        return self._rtoken_spot_symbols

    def _parse(
        self,
        data: list[dict],
        market_type: MarketType,
        *,
        rtoken_symbols: set[str] | None = None,
        upstream_timestamp: datetime | None = None,
    ) -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        now = utc_now()
        rtoken_symbols = rtoken_symbols or set()
        for item in data:
            raw = str(item.get("symbol") or "").strip().upper()
            if not raw.endswith("USDT") or len(raw) <= 4:
                continue
            if market_type == MarketType.SPOT and raw in rtoken_symbols:
                # Bitget 代币化美股现货（R*USDT）不参与跨所套利采集，
                # 避免 3,000+ R-Token 挤占采集开销并与同名加密币（如 DIA/ENS/SUN/AVA）触发 identity_collision。
                continue
            bid = parse_float(item.get("bidPr") or item.get("bid"))
            ask = parse_float(item.get("askPr") or item.get("ask"))
            if not bid or not ask:
                continue
            symbol, base, quote = normalize_usdt_symbol(raw)
            funding = parse_float(item.get("fundingRate"))
            next_time = parse_datetime_ms(item.get("nextUpdate"))
            interval = parse_float(item.get("fundingRateInterval"))
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base,
                    quote=quote,
                    exchange=self.name,
                    market_type=market_type,
                    bid=bid,
                    ask=ask,
                    volume_24h_usdt=parse_float(item.get("quoteVolume") or item.get("usdtVolume")),
                    funding_rate_pct=funding * 100 if funding is not None else None,
                    funding_interval_hours=int(interval) if interval is not None and market_type == MarketType.FUTURE else None,
                    funding_next_time=next_time,
                    mark_price=parse_float(item.get("markPrice")),
                    index_price=parse_float(item.get("indexPrice")),
                    timestamp=now,
                    raw_symbol=raw,
                    data_source=f"Bitget public {market_type.value} tickers",
                    upstream_timestamp=upstream_timestamp,
                )
            )
        return rows

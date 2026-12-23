import asyncio
from datetime import datetime
import logging
import math
from time import monotonic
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
from app.services.exchange_open_gate import ContractOpenRule, parse_okx_open_rule

logger = logging.getLogger(__name__)
OKX_AUX_TIMEOUT_SECONDS = 3.0
OKX_OI_REFRESH_SECONDS = 30.0
OKX_OI_FAILURE_BACKOFF_SECONDS = 20.0
OKX_OI_MAX_AGE_SECONDS = 600.0
OKX_INDEX_REFRESH_SECONDS = 10.0
OKX_INDEX_FAILURE_BACKOFF_SECONDS = 15.0
OKX_INDEX_MAX_AGE_SECONDS = 60.0
OKX_SPOT_OPEN_RULES_REFRESH_SECONDS = 60.0
OKX_SPOT_OPEN_RULES_FAILURE_BACKOFF_SECONDS = 20.0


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
        self._last_known_funding_meta: dict[str, tuple[int | None, float | None, float | None]] = {}
        self._contract_multipliers: dict[str, float] = {}
        self._open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        self._oi_usd_by_inst: dict[str, float] = {}
        self._oi_refreshed_at: float | None = None
        self._oi_retry_after: float = 0.0
        self._index_price_by_inst: dict[str, float] = {}
        self._index_refreshed_at: float | None = None
        self._index_retry_after: float = 0.0
        self._index_lock = asyncio.Lock()
        self._spot_open_rules_refreshed_at: float | None = None
        self._spot_open_rules_retry_after: float = 0.0

    def _merge_open_rules(
        self,
        market_type: MarketType,
        fresh_rules: dict[tuple[str, str], ContractOpenRule],
    ) -> None:
        mt_val = market_type.value
        merged = {k: v for k, v in self._open_rules.items() if k[0] != mt_val}
        merged.update(fresh_rules)
        self._open_rules = merged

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
        payload, _ = await asyncio.gather(
            self.get_json("https://www.okx.com/api/v5/market/tickers?instType=SPOT"),
            self._refresh_spot_open_rules_if_stale(),
        )
        # 现货指数价严格零请求只读复用 _fresh_index_map()，杜绝同轮并发双拉 index-tickers
        index_prices = self._fresh_index_map()
        return self._parse_tickers(
            payload.get("data", []),
            MarketType.SPOT,
            index_prices=index_prices,
        )

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        payload, mark_prices, oi_usd_by_inst, index_prices = await asyncio.gather(
            self.get_json("https://www.okx.com/api/v5/market/tickers?instType=SWAP"),
            self._fetch_mark_prices(),
            self._fetch_open_interest_usd(),
            self._fetch_index_prices(),
        )
        tickers = self._parse_tickers(payload.get("data", []), MarketType.FUTURE)
        funding_by_symbol, contract_multipliers = await asyncio.gather(
            self._fetch_funding_by_symbol(tickers),
            self._fetch_contract_multipliers(oi_usd_by_inst=oi_usd_by_inst),
        )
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
            cached_meta = self._last_known_funding_meta.get(row.raw_symbol)
            if inferred_interval is not None:
                self._last_known_intervals[row.raw_symbol] = inferred_interval
            interval_hours = (
                inferred_interval
                or self._last_known_intervals.get(row.raw_symbol)
                or (cached_meta[0] if cached_meta and cached_meta[0] else None)
                or 8
            )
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
            fresh_cap = max_funding * 100 if max_funding is not None else None
            fresh_floor = min_funding * 100 if min_funding is not None else None
            if fresh_cap is not None and fresh_floor is None:
                fresh_floor = -abs(fresh_cap)
            elif fresh_floor is not None and fresh_cap is None:
                fresh_cap = abs(fresh_floor)
            cap_pct = fresh_cap if fresh_cap is not None else (cached_meta[1] if cached_meta else None)
            floor_pct = fresh_floor if fresh_floor is not None else (cached_meta[2] if cached_meta else None)
            if inferred_interval is not None or fresh_cap is not None or fresh_floor is not None:
                self._last_known_funding_meta[row.raw_symbol] = (
                    inferred_interval or (cached_meta[0] if cached_meta else None),
                    cap_pct,
                    floor_pct,
                )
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
                        "mark_price": mark_prices.get(row.raw_symbol, row.mark_price),
                        "index_price": index_prices.get(
                            row.raw_symbol.upper().removesuffix("-SWAP"),
                            row.index_price,
                        ),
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

    async def _fetch_mark_prices(self) -> dict[str, float]:
        try:
            payload = await asyncio.wait_for(
                self.get_json("https://www.okx.com/api/v5/public/mark-price?instType=SWAP"),
                timeout=OKX_AUX_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - markPrice 补拉失败绝不阻断主 ticker 或触发整所冷却
            logger.debug("OKX mark-price refresh skipped: %s", type(exc).__name__)
            return {}
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        out: dict[str, float] = {}
        for item in rows if isinstance(rows, list) else ():
            if not isinstance(item, dict):
                continue
            inst_id = item.get("instId")
            mp = parse_float(item.get("markPx"))
            if inst_id and mp is not None and math.isfinite(mp) and mp > 0:
                out[str(inst_id)] = mp
        return out

    def _fresh_oi_map(self, now_mono: float | None = None) -> dict[str, float]:
        """仅返回未超 600s 有效期的 OI 映射，杜绝上游 OI 持续故障时被 now_ms 洗白永久误锁。"""
        if self._oi_refreshed_at is None:
            return {}
        now_m = monotonic() if now_mono is None else now_mono
        if (now_m - self._oi_refreshed_at) > OKX_OI_MAX_AGE_SECONDS:
            return {}
        return self._oi_usd_by_inst

    async def _fetch_open_interest_usd(self) -> dict[str, float]:
        now_mono = monotonic()
        if now_mono < self._oi_retry_after:
            return self._fresh_oi_map(now_mono)
        if (
            self._oi_refreshed_at is not None
            and (now_mono - self._oi_refreshed_at) < OKX_OI_REFRESH_SECONDS
        ):
            return self._fresh_oi_map(now_mono)
        try:
            payload = await asyncio.wait_for(
                self.get_json("https://www.okx.com/api/v5/public/open-interest?instType=SWAP"),
                timeout=OKX_AUX_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - OI 补拉失败设 20s 退避且严格遵循 600s 超龄失效
            self._oi_retry_after = monotonic() + OKX_OI_FAILURE_BACKOFF_SECONDS
            logger.debug("OKX open-interest refresh skipped: %s", type(exc).__name__)
            return self._fresh_oi_map()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        out: dict[str, float] = {}
        for item in rows if isinstance(rows, list) else ():
            if not isinstance(item, dict):
                continue
            inst_id = item.get("instId")
            oi_usd = parse_float(item.get("oiUsd"))
            if inst_id and oi_usd is not None and math.isfinite(oi_usd) and oi_usd >= 0:
                out[str(inst_id).upper()] = oi_usd
        if out:
            self._oi_usd_by_inst = out
            self._oi_refreshed_at = monotonic()
            self._oi_retry_after = 0.0
        else:
            self._oi_retry_after = monotonic() + OKX_OI_FAILURE_BACKOFF_SECONDS
        return self._fresh_oi_map()

    def _fresh_index_map(self, now_mono: float | None = None) -> dict[str, float]:
        """仅返回未超 60s 有效期的现货指数价映射，上游故障时静默降级不污染报价。"""
        if self._index_refreshed_at is None:
            return {}
        now_m = monotonic() if now_mono is None else now_mono
        if (now_m - self._index_refreshed_at) > OKX_INDEX_MAX_AGE_SECONDS:
            return {}
        return self._index_price_by_inst

    async def _fetch_index_prices(self) -> dict[str, float]:
        now_mono = monotonic()
        if now_mono < self._index_retry_after:
            return self._fresh_index_map(now_mono)
        if (
            self._index_refreshed_at is not None
            and (now_mono - self._index_refreshed_at) < OKX_INDEX_REFRESH_SECONDS
        ):
            return self._fresh_index_map(now_mono)
        async with self._index_lock:
            now_mono = monotonic()
            if now_mono < self._index_retry_after:
                return self._fresh_index_map(now_mono)
            if (
                self._index_refreshed_at is not None
                and (now_mono - self._index_refreshed_at) < OKX_INDEX_REFRESH_SECONDS
            ):
                return self._fresh_index_map(now_mono)
            try:
                payload = await asyncio.wait_for(
                    self.get_json("https://www.okx.com/api/v5/market/index-tickers?quoteCcy=USDT"),
                    timeout=OKX_AUX_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 指数价补拉失败设 15s 退避且绝不阻断主 ticker
                self._index_retry_after = monotonic() + OKX_INDEX_FAILURE_BACKOFF_SECONDS
                logger.debug("OKX index-tickers refresh skipped: %s", type(exc).__name__)
                return self._fresh_index_map()
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            out: dict[str, float] = {}
            for item in rows if isinstance(rows, list) else ():
                if not isinstance(item, dict):
                    continue
                inst_id = item.get("instId")
                idx_px = parse_float(item.get("idxPx"))
                if inst_id and idx_px is not None and math.isfinite(idx_px) and idx_px > 0:
                    out[str(inst_id).upper()] = idx_px
            if out:
                self._index_price_by_inst = out
                self._index_refreshed_at = monotonic()
                self._index_retry_after = 0.0
            else:
                self._index_retry_after = monotonic() + OKX_INDEX_FAILURE_BACKOFF_SECONDS
            return self._fresh_index_map()

    async def _refresh_spot_open_rules_if_stale(self) -> None:
        now_mono = monotonic()
        if now_mono < self._spot_open_rules_retry_after:
            return
        if (
            self._spot_open_rules_refreshed_at is not None
            and (now_mono - self._spot_open_rules_refreshed_at) < OKX_SPOT_OPEN_RULES_REFRESH_SECONDS
        ):
            return
        try:
            payload = await asyncio.wait_for(
                self.get_json("https://www.okx.com/api/v5/public/instruments?instType=SPOT"),
                timeout=OKX_AUX_TIMEOUT_SECONDS,
            )
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            now_ms = int(utc_now().timestamp() * 1000)
            rules: dict[tuple[str, str], ContractOpenRule] = {}
            for item in rows if isinstance(rows, list) else ():
                if not isinstance(item, dict):
                    continue
                inst_id = str(item.get("instId", "")).strip().upper()
                if not inst_id.endswith("-USDT"):
                    continue
                rule = parse_okx_open_rule(item, market_type=MarketType.SPOT, now_ms=now_ms)
                if rule.raw_symbol:
                    rules[(MarketType.SPOT.value, rule.raw_symbol)] = rule
            if rules:
                self._merge_open_rules(MarketType.SPOT, rules)
                self._spot_open_rules_refreshed_at = monotonic()
                self._spot_open_rules_retry_after = 0.0
            else:
                self._spot_open_rules_retry_after = monotonic() + OKX_SPOT_OPEN_RULES_FAILURE_BACKOFF_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - OKX 现货低频规则补拉失败设 20s 退避，绝不阻断主 ticker
            self._spot_open_rules_retry_after = monotonic() + OKX_SPOT_OPEN_RULES_FAILURE_BACKOFF_SECONDS
            logger.debug("OKX spot open rules refresh skipped: %s", type(exc).__name__)

    async def _fetch_contract_multipliers(
        self,
        *,
        oi_usd_by_inst: dict[str, float] | None = None,
    ) -> dict[str, float]:
        try:
            payload = await self.get_json(
                "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
            )
        except Exception:  # noqa: BLE001 - metadata failure must not hide a usable book.
            return {}
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        multipliers: dict[str, float] = {}
        open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        oi_map = oi_usd_by_inst if oi_usd_by_inst is not None else self._fresh_oi_map()
        now_ms = int(utc_now().timestamp() * 1000)
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict) or not item.get("instId"):
                continue
            inst_id = str(item["instId"])
            rule = parse_okx_open_rule(
                item,
                market_type=MarketType.FUTURE,
                now_ms=now_ms,
                oi_usd=oi_map.get(inst_id.upper()),
            )
            if rule.raw_symbol:
                open_rules[(MarketType.FUTURE.value, rule.raw_symbol)] = rule
            multiplier = _parse_okx_contract_multiplier(item)
            if multiplier is not None:
                multipliers[inst_id] = multiplier
                self._cache_contract_multiplier(inst_id, multiplier)
        if open_rules:
            self._merge_open_rules(MarketType.FUTURE, open_rules)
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

    def _parse_tickers(
        self,
        data: list[dict],
        market_type: MarketType,
        *,
        index_prices: dict[str, float] | None = None,
    ) -> list[MarketSnapshot]:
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
            idx_px = (
                index_prices.get(raw.upper())
                if (market_type == MarketType.SPOT and index_prices)
                else None
            )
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
                    index_price=idx_px,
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

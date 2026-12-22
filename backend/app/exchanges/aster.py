import asyncio
from dataclasses import replace
import logging
from time import monotonic

import httpx

from app.exchanges.base import (
    ExchangeAdapter,
    ExchangeRequestError,
    compact_usdt_symbol,
    normalize_usdt_symbol,
    order_book_snapshot,
    parse_datetime_ms,
    parse_float,
    utc_now,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot
from app.services.exchange_open_gate import (
    ContractOpenRule,
    OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS,
    parse_aster_brackets_max_leverage,
    parse_aster_open_rule,
)

logger = logging.getLogger(__name__)
ASTER_OPEN_RULES_REFRESH_SECONDS = 60.0
ASTER_OPEN_RULES_TIMEOUT_SECONDS = 3.0
ASTER_OPEN_RULES_FAILURE_BACKOFF_SECONDS = 20.0
ASTER_BRACKETS_URL = "https://www.asterdex.com/bapi/futures/v1/public/future/common/brackets"
ASTER_BRACKETS_REFRESH_SECONDS = 300.0
ASTER_BRACKETS_TIMEOUT_SECONDS = 3.0
ASTER_BRACKETS_FAILURE_BACKOFF_SECONDS = 60.0
ASTER_BRACKETS_MAX_AGE_MS = OPEN_GATE_MAX_LEVERAGE_MAX_AGE_MS


class AsterAdapter(ExchangeAdapter):
    name = "aster"
    spot_base_url = "https://sapi.asterdex.com"
    futures_base_url = "https://fapi.asterdex.com"

    def __init__(
        self,
        *args,
        open_rules_refresh_seconds: float = ASTER_OPEN_RULES_REFRESH_SECONDS,
        brackets_refresh_seconds: float = ASTER_BRACKETS_REFRESH_SECONDS,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        self._open_rules_refreshed_at: float | None = None
        self._open_rules_retry_after: float = 0.0
        self._open_rules_refresh_seconds = max(open_rules_refresh_seconds, 0.0)
        self._max_leverage_by_symbol: dict[str, int] = {}
        self._brackets_observed_at_ms: int | None = None
        self._brackets_refreshed_at: float | None = None
        self._brackets_retry_after: float = 0.0
        self._brackets_refresh_seconds = max(brackets_refresh_seconds, 0.0)
        self._last_known_funding_meta: dict[str, tuple[int | None, float | None, float | None]] = {}

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        data = await self.get_json(f"{self.spot_base_url}/api/v1/ticker/bookTicker")
        return self._parse_book(data if isinstance(data, list) else [], MarketType.SPOT)

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        data = await self.get_json(f"{self.futures_base_url}/fapi/v1/ticker/bookTicker")
        rows = self._parse_book(data if isinstance(data, list) else [], MarketType.FUTURE)
        use_info = type(self)._fetch_funding_intervals is AsterAdapter._fetch_funding_intervals
        funding_meta, premium, volumes, _ = await asyncio.gather(
            self._fetch_funding_info() if use_info else self._fetch_funding_intervals(),
            self._fetch_premium_index(),
            self._fetch_future_24h_volumes(),
            self._refresh_open_rules_if_stale(),
        )
        if use_info:
            intervals = {sym: info[0] for sym, info in funding_meta.items() if info[0] is not None}
            caps_by_symbol = {sym: (info[1], info[2]) for sym, info in funding_meta.items()}
            for sym, (iv, cap, floor) in funding_meta.items():
                prev_iv, prev_cap, prev_floor = self._last_known_funding_meta.get(sym, (None, None, None))
                self._last_known_funding_meta[sym] = (
                    iv if iv is not None else prev_iv,
                    cap if cap is not None else prev_cap,
                    floor if floor is not None else prev_floor,
                )
        else:
            intervals = funding_meta
            caps_by_symbol = {}
            for sym, iv in intervals.items():
                if iv is not None and iv > 0:
                    _, prev_cap, prev_floor = self._last_known_funding_meta.get(sym, (None, None, None))
                    self._last_known_funding_meta[sym] = (iv, prev_cap, prev_floor)
        enriched: list[MarketSnapshot] = []
        for row in rows:
            item = premium.get(row.raw_symbol, {})
            funding = parse_float(item.get("lastFundingRate"))
            cached_meta = self._last_known_funding_meta.get(row.raw_symbol)
            fresh_iv = intervals.get(row.raw_symbol)
            resolved_iv = (
                fresh_iv
                if (fresh_iv is not None and fresh_iv > 0)
                else (cached_meta[0] if (cached_meta and cached_meta[0]) else row.funding_interval_hours)
            )
            fresh_cap, fresh_floor = caps_by_symbol.get(row.raw_symbol, (None, None))
            cap_pct = fresh_cap if fresh_cap is not None else (cached_meta[1] if cached_meta else None)
            floor_pct = fresh_floor if fresh_floor is not None else (cached_meta[2] if cached_meta else None)
            enriched.append(
                row.model_copy(
                    update={
                        "funding_interval_hours": resolved_iv,
                        "funding_rate_pct": funding * 100 if funding is not None else None,
                        "funding_next_time": parse_datetime_ms(item.get("nextFundingTime")),
                        "funding_cap_pct": cap_pct,
                        "funding_floor_pct": floor_pct,
                        "mark_price": parse_float(item.get("markPrice")),
                        "index_price": parse_float(item.get("indexPrice")),
                        "volume_24h_usdt": volumes.get(row.raw_symbol),
                        "data_source": "Aster public bookTicker + premiumIndex + ticker/24hr + fundingInfo",
                    }
                )
            )
        return enriched

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        raw = compact_usdt_symbol(symbol, raw_symbol)
        if market_type == MarketType.SPOT:
            url = f"{self.spot_base_url}/api/v1/depth?symbol={raw}&limit={limit}"
        else:
            url = f"{self.futures_base_url}/fapi/v1/depth?symbol={raw}&limit={limit}"
        payload = await self.get_json(url)
        return order_book_snapshot(
            exchange=self.name,
            market_type=market_type,
            symbol=symbol,
            raw_symbol=raw,
            bids=payload.get("bids", []) if isinstance(payload, dict) else [],
            asks=payload.get("asks", []) if isinstance(payload, dict) else [],
        )

    def _parse_book(self, data: list[dict], market_type: MarketType) -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in data:
            raw = item.get("symbol", "")
            if not raw.endswith("USDT"):
                continue
            bid = parse_float(item.get("bidPrice"))
            ask = parse_float(item.get("askPrice"))
            if not bid or not ask:
                continue
            symbol, base, quote = normalize_usdt_symbol(raw)
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base,
                    quote=quote,
                    exchange=self.name,
                    market_type=market_type,
                    bid=bid,
                    ask=ask,
                    bid_size=parse_float(item.get("bidQty")),
                    ask_size=parse_float(item.get("askQty")),
                    timestamp=now,
                    raw_symbol=raw,
                )
            )
        return rows

    async def _fetch_funding_info(self) -> dict[str, tuple[int | None, float | None, float | None]]:
        try:
            rows = await self.get_json(f"{self.futures_base_url}/fapi/v1/fundingInfo")
        except (ExchangeRequestError, httpx.RequestError):
            return {}
        result: dict[str, tuple[int | None, float | None, float | None]] = {}
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict):
                continue
            symbol = item.get("symbol")
            if not symbol:
                continue
            interval = parse_float(item.get("fundingIntervalHours"))
            interval_hours = int(interval) if interval is not None and interval > 0 else None
            raw_cap = parse_float(item.get("fundingFeeCap") if item.get("fundingFeeCap") is not None else item.get("adjustedFundingRateCap"))
            raw_floor = parse_float(item.get("fundingFeeFloor") if item.get("fundingFeeFloor") is not None else item.get("adjustedFundingRateFloor"))
            cap_pct = abs(raw_cap) * 100 if raw_cap is not None and raw_cap > 0 else None
            floor_pct = -abs(raw_floor) * 100 if raw_floor is not None and raw_floor != 0 else None
            if cap_pct is not None and floor_pct is None:
                floor_pct = -cap_pct
            elif floor_pct is not None and cap_pct is None:
                cap_pct = abs(floor_pct)
            if interval_hours is not None or cap_pct is not None or floor_pct is not None:
                result[str(symbol)] = (interval_hours, cap_pct, floor_pct)
        return result

    async def _fetch_funding_intervals(self) -> dict[str, int]:
        info = await self._fetch_funding_info()
        return {sym: hours for sym, (hours, _, _) in info.items() if hours is not None}

    async def _fetch_premium_index(self) -> dict[str, dict]:
        try:
            rows = await self.get_json(f"{self.futures_base_url}/fapi/v1/premiumIndex")
        except (ExchangeRequestError, httpx.RequestError):
            return {}
        return {
            item["symbol"]: item
            for item in (rows if isinstance(rows, list) else [])
            if isinstance(item, dict) and item.get("symbol")
        }

    async def _fetch_future_24h_volumes(self) -> dict[str, float]:
        try:
            rows = await self.get_json(f"{self.futures_base_url}/fapi/v1/ticker/24hr")
        except (ExchangeRequestError, httpx.RequestError):
            return {}
        volumes: dict[str, float] = {}
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict):
                continue
            symbol = item.get("symbol")
            volume = parse_float(item.get("quoteVolume"))
            if symbol and volume is not None and volume >= 0:
                volumes[symbol] = volume
        return volumes

    def _fresh_max_leverage_context(self, now_ms: int) -> tuple[dict[str, int], int | None]:
        obs_ms = self._brackets_observed_at_ms
        if obs_ms is None or not self._max_leverage_by_symbol or (now_ms - obs_ms) > ASTER_BRACKETS_MAX_AGE_MS:
            return {}, None
        return self._max_leverage_by_symbol, obs_ms

    async def _refresh_open_rules_if_stale(self) -> None:
        # 并发独立刷新 exchangeInfo 与 brackets，互不串行阻塞 5s 主行情拍周期，且各自维护真实 observed_at_ms。
        await asyncio.gather(
            self._refresh_exchange_info_if_stale(),
            self._refresh_brackets_if_stale(),
        )

    async def _refresh_exchange_info_if_stale(self) -> None:
        now_mono = monotonic()
        if now_mono < self._open_rules_retry_after:
            return
        if (
            self._open_rules_refreshed_at is not None
            and (now_mono - self._open_rules_refreshed_at) < self._open_rules_refresh_seconds
        ):
            return
        try:
            payload = await asyncio.wait_for(
                self.get_json(f"{self.futures_base_url}/fapi/v1/exchangeInfo"),
                timeout=ASTER_OPEN_RULES_TIMEOUT_SECONDS,
            )
            rows = payload.get("symbols", []) if isinstance(payload, dict) else []
            rules: dict[tuple[str, str], ContractOpenRule] = {}
            now_ms = int(utc_now().timestamp() * 1000)
            lev_map, lev_obs_ms = self._fresh_max_leverage_context(now_ms)
            for item in rows if isinstance(rows, list) else ():
                if not isinstance(item, dict) or not item.get("symbol"):
                    continue
                sym_up = str(item["symbol"]).strip().upper()
                rule = parse_aster_open_rule(
                    item,
                    market_type=MarketType.FUTURE,
                    now_ms=now_ms,
                    max_leverage=lev_map.get(sym_up),
                    max_leverage_observed_at_ms=lev_obs_ms,
                )
                if rule.raw_symbol:
                    rules[(MarketType.FUTURE.value, rule.raw_symbol)] = rule
            if rules:
                self._open_rules = rules
                self._open_rules_refreshed_at = monotonic()
                self._open_rules_retry_after = 0.0
            else:
                self._open_rules_retry_after = monotonic() + ASTER_OPEN_RULES_FAILURE_BACKOFF_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 低频规则补拉失败设 20s 退避，严禁每拍拖慢主 ticker
            self._open_rules_retry_after = monotonic() + ASTER_OPEN_RULES_FAILURE_BACKOFF_SECONDS
            logger.debug("Aster open rules refresh skipped: %s", type(exc).__name__)

    async def _refresh_brackets_if_stale(self) -> None:
        now_mono = monotonic()
        if now_mono < self._brackets_retry_after:
            return
        if (
            self._brackets_refreshed_at is not None
            and (now_mono - self._brackets_refreshed_at) < self._brackets_refresh_seconds
        ):
            return
        try:
            payload = await asyncio.wait_for(
                self.post_json(ASTER_BRACKETS_URL, {}),
                timeout=ASTER_BRACKETS_TIMEOUT_SECONDS,
            )
            lev_map = parse_aster_brackets_max_leverage(payload)
            if lev_map:
                obs_ms = int(utc_now().timestamp() * 1000)
                self._max_leverage_by_symbol = lev_map
                self._brackets_observed_at_ms = obs_ms
                self._brackets_refreshed_at = monotonic()
                self._brackets_retry_after = 0.0
                # 仅原地更新杠杆字段与 brackets 真实观测时间，严禁修改 rule.observed_at_ms 洗白陈旧限价规则。
                if self._open_rules:
                    self._open_rules = {
                        key: (
                            replace(
                                rule,
                                max_leverage=lev_map.get(rule.raw_symbol),
                                max_leverage_observed_at_ms=obs_ms if rule.raw_symbol in lev_map else None,
                            )
                            if key[0] == MarketType.FUTURE.value
                            else rule
                        )
                        for key, rule in self._open_rules.items()
                    }
            else:
                self._brackets_retry_after = monotonic() + ASTER_BRACKETS_FAILURE_BACKOFF_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 失败静默留旧并设退避，严禁影响主行情或限价规则
            self._brackets_retry_after = monotonic() + ASTER_BRACKETS_FAILURE_BACKOFF_SECONDS
            logger.debug("Aster brackets refresh skipped: %s", type(exc).__name__)

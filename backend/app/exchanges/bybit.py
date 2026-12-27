import asyncio
from collections import OrderedDict
import logging
import math
import re
from time import monotonic
from urllib.parse import quote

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
from app.services.exchange_open_gate import ContractOpenRule, parse_bybit_open_rule

logger = logging.getLogger(__name__)
BYBIT_OPEN_RULES_REFRESH_SECONDS = 60.0
BYBIT_OPEN_RULES_TIMEOUT_SECONDS = 3.0
BYBIT_OPEN_RULES_FAILURE_BACKOFF_SECONDS = 20.0
BYBIT_OPEN_RULES_MAX_PAGES = 2
BYBIT_PREMIUM_CACHE_TTL_SECONDS = 10.0
BYBIT_PREMIUM_CACHE_MAX_ENTRIES = 128
BYBIT_PREMIUM_UPSTREAM_TIMEOUT_SECONDS = 1.5
_BYBIT_SYMBOL_RE = re.compile(r"^[A-Z0-9._-]{2,32}$")


class BybitAdapter(ExchangeAdapter):
    name = "bybit"

    def __init__(
        self,
        *args,
        open_rules_refresh_seconds: float = BYBIT_OPEN_RULES_REFRESH_SECONDS,
        include_usdc_perps: bool | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._include_usdc_perps = include_usdc_perps
        self._open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        self._open_rules_refreshed_at: float | None = None
        self._open_rules_retry_after: float = 0.0
        self._spot_open_rules_refreshed_at: float | None = None
        self._spot_open_rules_retry_after: float = 0.0
        self._open_rules_refresh_seconds = max(open_rules_refresh_seconds, 0.0)
        self._premium_cache: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._premium_inflight: dict[str, asyncio.Task[float | None]] = {}

    def _merge_open_rules(
        self,
        market_type: MarketType,
        fresh_rules: dict[tuple[str, str], ContractOpenRule],
    ) -> None:
        mt_val = market_type.value
        merged = {k: v for k, v in self._open_rules.items() if k[0] != mt_val}
        merged.update(fresh_rules)
        self._open_rules = merged

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        payload, _ = await asyncio.gather(
            self.get_json("https://api.bybit.com/v5/market/tickers?category=spot"),
            self._refresh_spot_open_rules_if_stale(),
        )
        return self._parse(payload.get("result", {}).get("list", []), MarketType.SPOT)

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        payload, _ = await asyncio.gather(
            self.get_json("https://api.bybit.com/v5/market/tickers?category=linear"),
            self._refresh_open_rules_if_stale(),
        )
        return self._parse(payload.get("result", {}).get("list", []), MarketType.FUTURE)

    async def _refresh_open_rules_if_stale(self) -> None:
        now_mono = monotonic()
        if now_mono < self._open_rules_retry_after:
            return
        if (
            self._open_rules_refreshed_at is not None
            and (now_mono - self._open_rules_refreshed_at) < self._open_rules_refresh_seconds
        ):
            return
        try:
            rules: dict[tuple[str, str], ContractOpenRule] = {}
            cursor = ""
            now_ms = int(utc_now().timestamp() * 1000)
            for _ in range(BYBIT_OPEN_RULES_MAX_PAGES):
                url = "https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000"
                if cursor:
                    url += f"&cursor={quote(cursor, safe='')}"
                payload = await asyncio.wait_for(
                    self.get_json(url),
                    timeout=BYBIT_OPEN_RULES_TIMEOUT_SECONDS,
                )
                result = payload.get("result", {}) if isinstance(payload, dict) else {}
                rows = result.get("list", []) if isinstance(result, dict) else []
                for item in rows if isinstance(rows, list) else ():
                    if not isinstance(item, dict) or not item.get("symbol"):
                        continue
                    rule = parse_bybit_open_rule(item, market_type=MarketType.FUTURE, now_ms=now_ms)
                    if rule is not None and rule.raw_symbol:
                        rules[(MarketType.FUTURE.value, rule.raw_symbol)] = rule
                next_cursor = str(result.get("nextPageCursor", "")).strip() if isinstance(result, dict) else ""
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
            if rules:
                self._merge_open_rules(MarketType.FUTURE, rules)
                self._open_rules_refreshed_at = monotonic()
                self._open_rules_retry_after = 0.0
            else:
                self._open_rules_retry_after = monotonic() + BYBIT_OPEN_RULES_FAILURE_BACKOFF_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 低频规则补拉失败设 20s 退避，严禁每拍拖慢主 ticker
            self._open_rules_retry_after = monotonic() + BYBIT_OPEN_RULES_FAILURE_BACKOFF_SECONDS
            logger.debug("Bybit open rules refresh skipped: %s", type(exc).__name__)

    async def _refresh_spot_open_rules_if_stale(self) -> None:
        now_mono = monotonic()
        if now_mono < self._spot_open_rules_retry_after:
            return
        if (
            self._spot_open_rules_refreshed_at is not None
            and (now_mono - self._spot_open_rules_refreshed_at) < self._open_rules_refresh_seconds
        ):
            return
        try:
            payload = await asyncio.wait_for(
                self.get_json("https://api.bybit.com/v5/market/instruments-info?category=spot"),
                timeout=BYBIT_OPEN_RULES_TIMEOUT_SECONDS,
            )
            result = payload.get("result", {}) if isinstance(payload, dict) else {}
            rows = result.get("list", []) if isinstance(result, dict) else []
            now_ms = int(utc_now().timestamp() * 1000)
            rules: dict[tuple[str, str], ContractOpenRule] = {}
            for item in rows if isinstance(rows, list) else ():
                if not isinstance(item, dict):
                    continue
                raw_sym = str(item.get("symbol", "")).strip().upper()
                if not raw_sym.endswith("USDT"):
                    continue
                rule = parse_bybit_open_rule(item, market_type=MarketType.SPOT, now_ms=now_ms)
                if rule is not None and rule.raw_symbol:
                    rules[(MarketType.SPOT.value, rule.raw_symbol)] = rule
            if rules:
                self._merge_open_rules(MarketType.SPOT, rules)
                self._spot_open_rules_refreshed_at = monotonic()
                self._spot_open_rules_retry_after = 0.0
            else:
                self._spot_open_rules_retry_after = monotonic() + BYBIT_OPEN_RULES_FAILURE_BACKOFF_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 现货低频规则补拉失败设 20s 退避，绝不写 market_errors
            self._spot_open_rules_retry_after = monotonic() + BYBIT_OPEN_RULES_FAILURE_BACKOFF_SECONDS
            logger.debug("Bybit spot open rules refresh skipped: %s", type(exc).__name__)

    async def fetch_live_premium_index_pct(
        self,
        raw_symbol: str,
        *,
        force_refresh: bool = False,
        timeout_seconds: float = 0.9,
    ) -> float | None:
        """按需单币查询 Bybit 原生实时溢价指数百分比（1m K 线最新收盘值 × 100），带 10s LRU 与 shield single-flight。"""
        sym = (raw_symbol or "").strip().upper()
        if not _BYBIT_SYMBOL_RE.fullmatch(sym):
            return None
        now_mono = monotonic()
        if not force_refresh:
            cached = self._premium_cache.get(sym)
            if cached is not None and (now_mono - cached[0]) < BYBIT_PREMIUM_CACHE_TTL_SECONDS:
                self._premium_cache.move_to_end(sym)
                return cached[1]
        task = self._premium_inflight.get(sym)
        if task is None or task.done():
            async def _fetch() -> float | None:
                try:
                    url = (
                        "https://api.bybit.com/v5/market/premium-index-price-kline"
                        f"?category=linear&symbol={quote(sym, safe='')}&interval=1&limit=1"
                    )
                    # 共享 single-flight 必须使用固定上游超时，严禁被首个短超时调用方连坐掐断
                    upstream_timeout = max(BYBIT_PREMIUM_UPSTREAM_TIMEOUT_SECONDS, timeout_seconds)
                    payload = await asyncio.wait_for(self.get_json(url), timeout=upstream_timeout)
                    if not isinstance(payload, dict) or payload.get("retCode") not in (0, "0"):
                        return None
                    result = payload.get("result")
                    rows = result.get("list") if isinstance(result, dict) else None
                    if not isinstance(rows, list) or not rows or not isinstance(rows[0], (list, tuple)):
                        return None
                    row = rows[0]
                    raw_val = parse_float(row[4]) if len(row) > 4 else (parse_float(row[1]) if len(row) > 1 else None)
                    if raw_val is None or not math.isfinite(raw_val):
                        return None
                    pct = raw_val * 100.0
                    if abs(pct) > 50.0:
                        return None
                    self._premium_cache[sym] = (monotonic(), pct)
                    self._premium_cache.move_to_end(sym)
                    while len(self._premium_cache) > BYBIT_PREMIUM_CACHE_MAX_ENTRIES:
                        self._premium_cache.popitem(last=False)
                    return pct
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 单币溢价探针失败静默回退 mark/index 估算
                    logger.debug("Bybit live premium fetch skipped symbol=%s err=%s", sym, type(exc).__name__)
                    return None
                finally:
                    if self._premium_inflight.get(sym) is asyncio.current_task():
                        self._premium_inflight.pop(sym, None)

            task = asyncio.create_task(_fetch())
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self._premium_inflight[sym] = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=max(0.2, timeout_seconds))
        except TimeoutError:
            return None

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        raw_up = (raw_symbol or "").strip().upper()
        raw = raw_up if raw_up.endswith(("PERP", "USDC")) else compact_usdt_symbol(symbol, raw_symbol)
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
        # Huice v2.3 m05：仅当 strategy_mode != "off" 时解锁 Bybit *PERP (USDC 结算永续)；严禁 HPERP/PNUT/IP
        allow_usdc_perp = self._include_usdc_perps
        if allow_usdc_perp is None:
            from app.core.config import get_settings

            allow_usdc_perp = get_settings().huice_v23_strategy_mode != "off"
        _banned_perp_raw = frozenset({"HPERP", "PNUTPERP", "IPPERP", "USDTPERP", "USDCPERP"})
        _banned_perp_base = frozenset({"H", "PNUT", "IP", "USDT", "USDC", "FDUSD", "USDE"})
        for item in data:
            raw = str(item.get("symbol", "") or "").strip().upper()
            orig_quote: str | None = None
            if raw.endswith("USDT"):
                symbol, base, quote = normalize_usdt_symbol(raw)
            elif allow_usdc_perp and market_type == MarketType.FUTURE and raw.endswith("PERP"):
                if raw in _banned_perp_raw:
                    continue
                base_cand = raw[:-4]
                if not base_cand or base_cand in _banned_perp_base or not base_cand.isalnum():
                    continue
                # 保留 1000PEPEPERP -> 1000PEPEUSDT 同倍率归一，避免 1000x 单位错位
                base = base_cand
                symbol = f"{base}USDT"
                quote = "USDT"
                orig_quote = "USDC"
            else:
                continue
            bid = parse_float(item.get("bid1Price"))
            ask = parse_float(item.get("ask1Price"))
            if not bid or not ask:
                continue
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
                    index_price=(
                        parse_float(item.get("indexPrice")) or parse_float(item.get("usdIndexPrice"))
                        if market_type == MarketType.SPOT
                        else parse_float(item.get("indexPrice"))
                    ),
                    timestamp=now,
                    raw_symbol=raw,
                    original_quote_currency=orig_quote,
                )
            )
        return rows

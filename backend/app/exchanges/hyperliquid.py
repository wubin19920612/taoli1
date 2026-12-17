from __future__ import annotations

import asyncio
from collections.abc import Iterable
import logging
from time import monotonic

from app.exchanges.base import (
    ExchangeAdapter,
    normalize_usdt_symbol,
    order_book_snapshot,
    parse_datetime_ms,
    parse_float,
    utc_now,
)
from app.exchanges.hyperliquid_bbo import HyperliquidBboStream
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot
from app.services.exchange_open_gate import ContractOpenRule, parse_hyperliquid_open_rule

logger = logging.getLogger(__name__)
HL_OI_CAP_REFRESH_SECONDS = 60.0
HL_OI_CAP_TIMEOUT_SECONDS = 3.0
HL_OI_CAP_FAILURE_BACKOFF_SECONDS = 20.0
HL_OI_CAP_MAX_AGE_SECONDS = 600.0


class HyperliquidAdapter(ExchangeAdapter):
    name = "hyperliquid"
    info_url = "https://api.hyperliquid.xyz/info"
    perp_dex_concurrency = 3
    priority_order_book_markets = frozenset({"io:ANTH", "xyz:GIGADEV"})

    def __init__(self, client=None, *, bbo_stream: HyperliquidBboStream | None = None):
        super().__init__(client)
        self.bbo_stream = bbo_stream
        self.market_errors: dict[str, str] = {}
        self._collateral_names: dict[int, str] = {0: "USDC"}
        self._bbo_coins_by_dex: dict[str, set[str]] = {}
        self._open_rules: dict[tuple[str, str], ContractOpenRule] = {}
        # 单 DEX 独立记录 (refreshed_mono, capped_set)，严格遵守 600s 超龄失效不洗白
        self._oi_cap_by_dex: dict[str, tuple[float, set[str]]] = {}
        self._oi_cap_refreshed_at: float | None = None
        self._oi_cap_retry_after: float = 0.0
        self._perp_universe_flags: dict[str, tuple[str, bool]] = {}

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        payload = await self.post_json(self.info_url, {"type": "spotMetaAndAssetCtxs"})
        meta, contexts = self._split_payload(payload)
        pair_names = self._spot_pair_names(meta)
        return self._parse_spot_rows(contexts, pair_names)

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        self.market_errors = {}
        self._perp_universe_flags = {}
        perp_dex_names = await self._fetch_perp_dex_names()
        payload = await self.post_json(self.info_url, {"type": "metaAndAssetCtxs"})
        rows = self._parse_perp_payload(payload)
        if self.bbo_stream is not None:
            self._bbo_coins_by_dex["main"] = {row.raw_symbol for row in rows}
        semaphore = asyncio.Semaphore(self.perp_dex_concurrency)

        async def _fetch_predicted_limited() -> dict[str, dict[str, dict]]:
            async with semaphore:
                return await self._fetch_predicted_fundings()

        predicted_fundings, _ = await asyncio.gather(
            _fetch_predicted_limited(),
            self._refresh_oi_caps_if_stale(perp_dex_names, semaphore=semaphore),
        )

        if perp_dex_names:
            async def fetch_limited(dex_name: str) -> list[MarketSnapshot]:
                async with semaphore:
                    return await self._fetch_perp_dex_rows(dex_name)

            dex_results = await asyncio.gather(
                *(fetch_limited(dex_name) for dex_name in perp_dex_names),
                return_exceptions=True,
            )
            for dex_name, result in zip(perp_dex_names, dex_results, strict=True):
                if isinstance(result, Exception):
                    continue
                if self.bbo_stream is not None:
                    self._bbo_coins_by_dex[dex_name] = {row.raw_symbol for row in result}
                rows.extend(result)

        self._rebuild_open_rules()
        rows = self._dedupe_perp_rows_by_market(
            self._attach_predicted_fundings(rows, predicted_fundings)
        )
        if self.bbo_stream is not None:
            # An unavailable DEX (including failed discovery) keeps its last good set.
            self.bbo_stream.set_coins(
                coin for coins in self._bbo_coins_by_dex.values() for coin in coins
            )
        return await self._attach_priority_order_books(rows)

    async def _refresh_oi_caps_if_stale(
        self,
        perp_dex_names: list[str],
        *,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        now_mono = monotonic()
        if now_mono < self._oi_cap_retry_after:
            return
        if (
            self._oi_cap_refreshed_at is not None
            and (now_mono - self._oi_cap_refreshed_at) < HL_OI_CAP_REFRESH_SECONDS
        ):
            return
        dexes = ["main", *[d.strip().lower() for d in perp_dex_names if d and d.strip()]]
        sem = semaphore or asyncio.Semaphore(self.perp_dex_concurrency)

        async def _fetch_one(dex_name: str) -> tuple[str, set[str] | None]:
            body: dict[str, str] = {"type": "perpsAtOpenInterestCap"}
            if dex_name != "main":
                body["dex"] = dex_name
            async with sem:
                try:
                    payload = await asyncio.wait_for(
                        self.post_json(self.info_url, body),
                        timeout=HL_OI_CAP_TIMEOUT_SECONDS,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - OI cap 补拉失败设 20s 退避且不洗白单 DEX 超龄数据
                    logger.debug("Hyperliquid OI cap refresh skipped dex=%s: %s", dex_name, type(exc).__name__)
                    return dex_name, None
            if not isinstance(payload, list):
                return dex_name, None
            return dex_name, {str(item).strip().upper() for item in payload if isinstance(item, str) and item.strip()}

        results = await asyncio.gather(*(_fetch_one(d) for d in dexes), return_exceptions=True)
        succeeded = 0
        done_mono = monotonic()
        for item in results:
            if isinstance(item, tuple) and item[1] is not None:
                self._oi_cap_by_dex[item[0]] = (done_mono, item[1])
                succeeded += 1
        if succeeded == len(dexes) and dexes:
            self._oi_cap_refreshed_at = done_mono
            self._oi_cap_retry_after = 0.0
        elif succeeded > 0:
            # 部分 DEX 失败：已成功 DEX 已更新时间戳，同时对失败 DEX 走 20s 退避防每拍连撞超时
            self._oi_cap_retry_after = done_mono + HL_OI_CAP_FAILURE_BACKOFF_SECONDS
        else:
            self._oi_cap_retry_after = done_mono + HL_OI_CAP_FAILURE_BACKOFF_SECONDS

    def _rebuild_open_rules(self) -> None:
        if not self._perp_universe_flags:
            return
        now_ms = int(utc_now().timestamp() * 1000)
        now_mono = monotonic()
        rules: dict[tuple[str, str], ContractOpenRule] = {}
        for raw_up, (dex, is_delisted) in self._perp_universe_flags.items():
            entry = self._oi_cap_by_dex.get(dex)
            if entry is not None and (now_mono - entry[0]) <= HL_OI_CAP_MAX_AGE_SECONDS:
                capped = entry[1]
            else:
                capped = set()
            bare = raw_up.split(":", 1)[-1]
            at_cap = raw_up in capped or bare in capped or (dex != "main" and f"{dex.upper()}:{bare}" in capped)
            rule = parse_hyperliquid_open_rule(
                raw_symbol=raw_up,
                dex=dex,
                is_delisted=is_delisted,
                at_oi_cap=at_cap,
                now_ms=now_ms,
            )
            rules[(MarketType.FUTURE.value, rule.raw_symbol)] = rule
        if rules:
            self._open_rules = rules

    async def fetch_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        raw_symbol: str,
        limit: int = 20,
    ) -> OrderBookSnapshot | None:
        coin = self._l2_book_coin(symbol, raw_symbol, market_type)
        if coin is None:
            return None
        payload = await self.post_json(self.info_url, {"type": "l2Book", "coin": coin})
        if not isinstance(payload, dict):
            return None
        levels = payload.get("levels")
        if not isinstance(levels, list) or len(levels) < 2:
            return None
        return order_book_snapshot(
            exchange=self.name,
            market_type=market_type,
            symbol=symbol,
            raw_symbol=coin,
            bids=levels[0],
            asks=levels[1],
            timestamp=parse_datetime_ms(payload.get("time")),
        )

    async def _fetch_perp_dex_names(self) -> list[str]:
        try:
            payload = await self.post_json(self.info_url, {"type": "perpDexs"})
        except Exception:  # noqa: BLE001 - DEX discovery must not block main markets.
            return []
        if not isinstance(payload, list):
            return []

        names: list[str] = []
        seen: set[str] = set()
        for item in payload:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            if not name or name in seen:
                continue
            names.append(name)
            seen.add(name)
        return names

    def _l2_book_coin(self, symbol: str, raw_symbol: str, market_type: MarketType) -> str | None:
        candidate = raw_symbol.strip()
        if candidate and candidate.upper() != symbol.upper():
            return candidate
        try:
            _, base, _ = normalize_usdt_symbol(symbol)
        except ValueError:
            return None
        return base if market_type == MarketType.FUTURE else f"{base}/USDC"

    async def _fetch_perp_dex_rows(self, dex_name: str) -> list[MarketSnapshot]:
        payload = await self.post_json(self.info_url, {"type": "metaAndAssetCtxs", "dex": dex_name})
        return self._parse_perp_payload(payload)

    async def _fetch_predicted_fundings(self) -> dict[str, dict[str, dict]]:
        try:
            payload = await self.post_json(self.info_url, {"type": "predictedFundings"})
        except Exception:  # noqa: BLE001 - predicted funding is optional enrichment.
            return {}
        if not isinstance(payload, list):
            return {}

        predictions: dict[str, dict[str, dict]] = {}
        for item in payload:
            if not isinstance(item, list) or len(item) != 2:
                continue
            asset, sources = item
            if not isinstance(asset, str) or not isinstance(sources, list):
                continue
            asset_key = asset.upper()
            asset_sources: dict[str, dict] = {}
            for source_item in sources:
                if not isinstance(source_item, list) or len(source_item) != 2:
                    continue
                source_name, info = source_item
                if not isinstance(source_name, str) or not isinstance(info, dict):
                    continue
                asset_sources[source_name] = info
            if asset_sources:
                predictions[asset_key] = asset_sources
        return predictions

    def _attach_predicted_fundings(
        self,
        rows: list[MarketSnapshot],
        predicted_fundings: dict[str, dict[str, dict]],
    ) -> list[MarketSnapshot]:
        enriched: list[MarketSnapshot] = []
        for row in rows:
            if ":" in row.raw_symbol:
                enriched.append(row)
                continue

            info = predicted_fundings.get(row.base.upper(), {}).get("HlPerp")
            if not info:
                enriched.append(row)
                continue

            funding_next = parse_float(info.get("fundingRate"))
            next_time = parse_datetime_ms(info.get("nextFundingTime"))
            interval_hours = parse_float(info.get("fundingIntervalHours"))
            enriched.append(
                row.model_copy(
                    update={
                        "funding_next_rate_pct": funding_next * 100 if funding_next is not None else None,
                        "funding_next_time": next_time,
                        "funding_interval_hours": int(interval_hours)
                        if interval_hours is not None
                        else row.funding_interval_hours,
                    }
                )
            )
        return enriched

    def _parse_perp_payload(self, payload: object) -> list[MarketSnapshot]:
        meta, contexts = self._split_payload(payload)
        universe = meta.get("universe", [])
        collateral = meta.get("collateralToken", 0)
        quote_currency = self._collateral_names.get(collateral, f"HL_TOKEN_{collateral}")
        return self._parse_perp_rows(universe, contexts, quote_currency=quote_currency)

    async def _attach_priority_order_books(
        self,
        rows: list[MarketSnapshot],
    ) -> list[MarketSnapshot]:
        enriched: list[MarketSnapshot] = []
        for row in rows:
            bbo = self.bbo_stream.get_fresh(row.raw_symbol) if self.bbo_stream else None
            if bbo is not None:
                bid, bid_size, ask, ask_size, exchange_time_ms, _ = bbo
                try:
                    book_time = parse_datetime_ms(exchange_time_ms)
                    if book_time is None:
                        raise ValueError("missing BBO timestamp")
                except (OSError, OverflowError, ValueError):
                    enriched.append(row)
                    continue
                enriched.append(row.model_copy(update={
                    "bid": bid,
                    "ask": ask,
                    "bid_size": bid_size,
                    "ask_size": ask_size,
                    "quote_kind": "book",
                    "is_estimated": False,
                    "estimated_fields": [],
                    "data_source": "Hyperliquid metaAndAssetCtxs + WS bbo",
                    "upstream_timestamp": book_time,
                    "book_timestamp": book_time,
                    "quote_time_source": "upstream",
                }))
                continue
            if row.raw_symbol not in self.priority_order_book_markets:
                enriched.append(row)
                continue
            try:
                book = await self.fetch_order_book(
                    row.symbol,
                    row.market_type,
                    row.raw_symbol,
                    limit=20,
                )
                if book is None or not book.bids or not book.asks:
                    raise RuntimeError("empty l2Book response")
                bid = max(book.bids, key=lambda level: level.price)
                ask = min(book.asks, key=lambda level: level.price)
                if bid.price >= ask.price:
                    raise RuntimeError("crossed l2Book response")
                enriched.append(
                    row.model_copy(
                        update={
                            "bid": bid.price,
                            "ask": ask.price,
                            "bid_size": bid.size,
                            "ask_size": ask.size,
                            "upstream_timestamp": book.timestamp,
                            "data_source": (
                                "Hyperliquid public metaAndAssetCtxs + l2Book"
                            ),
                            "is_estimated": False,
                            "estimated_fields": [],
                            "quote_kind": "book",
                            "book_timestamp": book.timestamp,
                            "quote_time_source": book.timestamp_source,
                        }
                    )
                )
            except Exception as exc:  # noqa: BLE001 - isolate one exact market.
                key = f"{self.name}:{row.market_type.value}:{row.raw_symbol}"
                detail = str(exc).strip() or exc.__class__.__name__
                self.market_errors[key] = f"Hyperliquid l2Book failed: {detail}"
                enriched.append(row)
        return enriched

    def _dedupe_perp_rows_by_market(self, rows: list[MarketSnapshot]) -> list[MarketSnapshot]:
        best: dict[tuple[str, str], MarketSnapshot] = {}
        order: list[tuple[str, str]] = []
        for row in rows:
            key = (row.dex or "main", row.raw_symbol)
            current = best.get(key)
            if current is None:
                best[key] = row
                order.append(key)
                continue
            current_volume = current.volume_24h_usdt if current.volume_24h_usdt is not None else -1
            row_volume = row.volume_24h_usdt if row.volume_24h_usdt is not None else -1
            if row_volume > current_volume:
                best[key] = row
        return [best[key] for key in order]

    def _split_payload(self, payload: object) -> tuple[dict, list[dict]]:
        if not isinstance(payload, list) or len(payload) < 2:
            return {}, []

        meta = payload[0] if isinstance(payload[0], dict) else {}
        contexts = payload[1] if isinstance(payload[1], list) else []
        return meta, [item for item in contexts if isinstance(item, dict)]

    def _spot_pair_names(self, meta: dict) -> dict[str, str]:
        token_names = self._spot_token_names(meta.get("tokens", []))
        pairs: dict[str, str] = {}
        universe = meta.get("universe", [])
        for item in universe:
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("name", "")).strip()
            if not raw_name:
                continue
            pair_name = self._spot_pair_name(item, token_names)
            if pair_name is None:
                continue
            pairs[raw_name.upper()] = pair_name
        return pairs

    def _spot_token_names(self, tokens: Iterable[object]) -> dict[int, str]:
        names: dict[int, str] = {}
        for item in tokens:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            name = str(item.get("name", "")).strip().upper()
            if isinstance(index, int) and name:
                names[index] = name
                self._collateral_names[index] = name
        return names

    def _spot_pair_name(self, item: dict, token_names: dict[int, str]) -> str | None:
        raw_name = str(item.get("name", "")).strip().upper()
        if "/" in raw_name:
            pair_name = raw_name
        else:
            token_indexes = item.get("tokens")
            if not isinstance(token_indexes, list) or len(token_indexes) < 2:
                return None
            base = token_names.get(token_indexes[0])
            quote = token_names.get(token_indexes[1])
            if not base or not quote:
                return None
            pair_name = f"{base}/{quote}"

        base, quote = pair_name.split("/", 1)
        if not base or quote not in {"USDC", "USDT"}:
            return None
        return pair_name

    def _parse_spot_rows(self, contexts: list[dict], pair_names: dict[str, str]) -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for item in contexts:
            raw_coin = str(item.get("coin", "")).strip().upper()
            if not raw_coin:
                continue
            raw_pair = pair_names.get(raw_coin, raw_coin if "/" in raw_coin else "")
            if not raw_pair or "/" not in raw_pair:
                continue
            base, quote = raw_pair.split("/", 1)
            if quote not in {"USDC", "USDT"}:
                continue
            mid = parse_float(item.get("midPx"))
            if mid is None:
                continue
            symbol, base_symbol, normalized_quote = normalize_usdt_symbol(f"{base}USDT")
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base_symbol,
                    quote=normalized_quote,
                    exchange=self.name,
                    market_type=MarketType.SPOT,
                    bid=mid,
                    ask=mid,
                    bid_size=None,
                    ask_size=None,
                    volume_24h_usdt=parse_float(item.get("dayNtlVlm")),
                    mark_price=parse_float(item.get("markPx")),
                    timestamp=now,
                    raw_symbol=raw_coin,
                    quote_kind="reference",
                    reference_price=mid,
                    original_quote_currency=quote,
                    is_estimated=True,
                    estimated_fields=["bid", "ask"],
                )
            )
        return rows

    def _parse_perp_rows(self, universe: Iterable[object], contexts: list[dict], *, quote_currency: str = "USDC") -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        now = utc_now()
        for asset, item in zip(universe, contexts):
            if not isinstance(asset, dict):
                continue
            raw_coin = str(asset.get("name", "")).strip()
            is_delisted = asset.get("isDelisted") is True
            if raw_coin and not raw_coin.startswith("@") and "/" not in raw_coin:
                dex_for_rule = raw_coin.split(":", 1)[0].strip().lower() if ":" in raw_coin else "main"
                self._perp_universe_flags[raw_coin.upper()] = (dex_for_rule, is_delisted)
            if is_delisted:
                continue
            if not raw_coin or raw_coin.startswith("@") or "/" in raw_coin:
                continue
            base_coin = raw_coin.split(":", 1)[1] if ":" in raw_coin else raw_coin
            mid = parse_float(item.get("midPx"))
            if mid is None:
                continue
            symbol, base, quote = normalize_usdt_symbol(f"{base_coin}USDT")
            funding = parse_float(item.get("funding"))
            premium = parse_float(item.get("premium"))
            dex = raw_coin.split(":", 1)[0].strip().lower() if ":" in raw_coin else "main"
            rows.append(
                MarketSnapshot(
                    symbol=symbol,
                    base=base,
                    quote=quote,
                    exchange=self.name,
                    market_type=MarketType.FUTURE,
                    bid=mid,
                    ask=mid,
                    bid_size=None,
                    ask_size=None,
                    volume_24h_usdt=parse_float(item.get("dayNtlVlm")),
                    funding_rate_pct=funding * 100 if funding is not None else None,
                    funding_interval_hours=1,
                    funding_cap_pct=4.0,
                    funding_floor_pct=-4.0,
                    premium_index_pct=premium * 100 if premium is not None else None,
                    mark_price=parse_float(item.get("markPx")),
                    index_price=parse_float(item.get("oraclePx")),
                    timestamp=now,
                    raw_symbol=raw_coin,
                    dex=dex,
                    contract_size_multiplier=1.0,
                    data_source="Hyperliquid public metaAndAssetCtxs",
                    is_estimated=True,
                    estimated_fields=["bid", "ask"],
                    quote_kind="reference",
                    reference_price=mid,
                    original_quote_currency=quote_currency,
                )
            )
        return rows

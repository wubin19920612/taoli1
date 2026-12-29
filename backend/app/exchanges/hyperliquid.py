from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import timedelta
import logging
import math
from time import monotonic

from app.exchanges import hyperliquid_bbo as _hl_bbo_module
from app.exchanges.base import (
    ExchangeAdapter,
    is_rate_limit_error,
    normalize_usdt_symbol,
    order_book_snapshot,
    parse_datetime_ms,
    parse_float,
    utc_now,
)
from app.exchanges.hyperliquid_bbo import HyperliquidBboStream
from app.models.market import MarketSnapshot, MarketType
from app.models.orderbook import OrderBookSnapshot
from app.services.exchange_open_gate import ContractOpenRule, _parse_max_leverage, parse_hyperliquid_open_rule

logger = logging.getLogger(__name__)
HL_SPOT_REFRESH_SECONDS = 20.0
HL_MAIN_PERP_REFRESH_SECONDS = 12.0
HL_PERP_DEXS_REFRESH_SECONDS = 600.0
HL_PREDICTED_FUNDINGS_REFRESH_SECONDS = 60.0
HL_PREDICTED_FUNDINGS_STALE_MAX_AGE_SECONDS = 300.0
HL_HIP3_MIN_REFRESH_SECONDS = 18.0
HL_HIP3_PINNED_REFRESH_SECONDS = 15.0
HL_HIP3_SECONDS_PER_ACTIVE_DEX = 3.0
HL_HIP3_MAX_REFRESH_SECONDS = 24.0
HL_HIP3_MAX_FETCH_PER_POLL = 3
# 严格小于 exchange_open_gate.OPEN_GATE_RULE_MAX_AGE_MS (600s)，确保空 DEX 下架规则在超龄前完成复探
HL_INACTIVE_DEX_REFRESH_SECONDS = 540.0
HL_DEX_STALE_FALLBACK_MAX_AGE_SECONDS = 300.0
HL_DEX_ERROR_BACKOFF_SECONDS = 20.0
HL_DEX_RATE_LIMIT_BACKOFF_SECONDS = 60.0
HL_RATE_LIMIT_PAUSE_SECONDS = 30.0
HL_OI_CAP_REFRESH_SECONDS = 120.0
HL_OI_CAP_TIMEOUT_SECONDS = 3.0
HL_OI_CAP_FAILURE_BACKOFF_SECONDS = 30.0
HL_OI_CAP_RATE_LIMIT_BACKOFF_SECONDS = 60.0
HL_OI_CAP_MAX_AGE_SECONDS = 600.0
HL_OI_CAP_MAX_FETCH_PER_POLL = 3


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
        self._oi_cap_retry_after_by_dex: dict[str, float] = {}
        self._oi_cap_cold_start_done: bool = False
        self._oi_cap_poll_cursor: int = 0
        self._perp_universe_flags: dict[str, tuple[str, bool] | tuple[str, bool, int | None]] = {}
        # 单 DEX 记录 (observed_at_ms, flags)，确保 _rebuild_open_rules 保留真实观测时间绝不每拍洗白
        self._perp_universe_flags_by_dex: dict[str, tuple[int, dict[str, tuple[str, bool] | tuple[str, bool, int | None]]]] = {}
        self._spot_cache: tuple[float, list[MarketSnapshot]] | None = None
        self._spot_retry_after: float = 0.0
        self._perp_dex_names_cache: tuple[float, list[str]] | None = None
        self._perp_dex_names_retry_after: float = 0.0
        self._predicted_fundings_cache: tuple[float, dict[str, dict[str, dict]]] | None = None
        self._predicted_fundings_retry_after: float = 0.0
        self._perp_dex_rows_by_dex: dict[str, tuple[float, list[MarketSnapshot]]] = {}
        self._inactive_dex_until: dict[str, float] = {}
        self._dex_retry_after: dict[str, float] = {}
        self._hip3_cold_start_done: bool = False
        self._hip3_poll_cursor: int = 0
        self._hip3_pinned_cursor: int = 0
        self._pinned_dexes_by_source: dict[str, set[str]] = {}
        self._pinned_dexes: set[str] = set()
        self._rate_limited_until: float = 0.0

    def pin_dexes(
        self,
        dexes: Iterable[str],
        *,
        replace: bool = True,
        source: str = "default",
    ) -> None:
        """登记持仓/固定卡所在的活跃 HIP-3 子 DEX，轮转时置前刷新（不增加单拍 REST 配额）。"""
        bucket = source if source in ("astro", "triage", "default") else "default"
        normalized = {
            d.strip().lower()
            for d in dexes
            if isinstance(d, str) and d.strip() and d.strip().lower() != "main"
        }
        if replace:
            if normalized:
                self._pinned_dexes_by_source[bucket] = normalized
            else:
                self._pinned_dexes_by_source.pop(bucket, None)
        elif normalized:
            merged = self._pinned_dexes_by_source.get(bucket, set()) | normalized
            self._pinned_dexes_by_source[bucket] = merged
        self._pinned_dexes = set().union(*self._pinned_dexes_by_source.values()) if self._pinned_dexes_by_source else set()

    def _effective_pinned_dexes(self) -> set[str]:
        dexes = set(self._pinned_dexes)
        if self.bbo_stream is not None:
            get_pinned = getattr(self.bbo_stream, "pinned_dexes", None)
            if callable(get_pinned):
                dexes.update(get_pinned())
        dexes.discard("main")
        return dexes

    def _note_rate_limit(self, now_mono: float | None = None) -> None:
        now = monotonic() if now_mono is None else now_mono
        self._rate_limited_until = max(self._rate_limited_until, now + HL_RATE_LIMIT_PAUSE_SECONDS)

    def _prune_unknown_dex_state(self, active_dex_names: Iterable[str]) -> None:
        allowed = {"main", *(name.strip().lower() for name in active_dex_names if name and name.strip())}
        for mapping in (
            self._bbo_coins_by_dex,
            self._perp_dex_rows_by_dex,
            self._perp_universe_flags_by_dex,
            self._inactive_dex_until,
            self._dex_retry_after,
            self._oi_cap_by_dex,
            self._oi_cap_retry_after_by_dex,
        ):
            stale_keys = [key for key in mapping if key not in allowed]
            for key in stale_keys:
                mapping.pop(key, None)

    async def fetch_spot_tickers(self) -> list[MarketSnapshot]:
        now_mono = monotonic()
        if self._spot_cache is not None and (
            (now_mono - self._spot_cache[0]) < HL_SPOT_REFRESH_SECONDS
            or (
                now_mono < self._spot_retry_after
                and (now_mono - self._spot_cache[0]) <= HL_DEX_STALE_FALLBACK_MAX_AGE_SECONDS
            )
        ):
            return list(self._spot_cache[1])
        try:
            payload = await self.post_json(self.info_url, {"type": "spotMetaAndAssetCtxs"})
        except Exception as exc:
            if is_rate_limit_error(exc):
                done_mono = monotonic()
                self._note_rate_limit(done_mono)
                self._spot_retry_after = done_mono + HL_RATE_LIMIT_PAUSE_SECONDS
                if (
                    self._spot_cache is not None
                    and (done_mono - self._spot_cache[0]) <= HL_DEX_STALE_FALLBACK_MAX_AGE_SECONDS
                ):
                    return list(self._spot_cache[1])
            raise
        meta, contexts = self._split_payload(payload)
        pair_names = self._spot_pair_names(meta)
        rows = self._parse_spot_rows(contexts, pair_names)
        self._spot_cache = (monotonic(), list(rows))
        self._spot_retry_after = 0.0
        return rows

    async def fetch_future_tickers(self) -> list[MarketSnapshot]:
        self.market_errors = {}
        perp_dex_names = await self._fetch_perp_dex_names()
        now_mono = monotonic()
        main_cached = self._perp_dex_rows_by_dex.get("main")
        main_payload: object | None = None
        if main_cached is not None and (
            (now_mono - main_cached[0]) < HL_MAIN_PERP_REFRESH_SECONDS
            or (
                now_mono < self._dex_retry_after.get("main", 0.0)
                and (now_mono - main_cached[0]) <= HL_DEX_STALE_FALLBACK_MAX_AGE_SECONDS
            )
        ):
            rows = list(main_cached[1])
        else:
            try:
                main_payload = await self.post_json(self.info_url, {"type": "metaAndAssetCtxs"})
            except Exception as exc:
                if is_rate_limit_error(exc):
                    done_mono = monotonic()
                    self._note_rate_limit(done_mono)
                    self._dex_retry_after["main"] = done_mono + HL_RATE_LIMIT_PAUSE_SECONDS
                    if (
                        main_cached is not None
                        and (done_mono - main_cached[0]) <= HL_DEX_STALE_FALLBACK_MAX_AGE_SECONDS
                    ):
                        # 保留真实旧 timestamp 的缓存行，允许 WS BBO 实时覆写而不停摆整所
                        rows = list(main_cached[1])
                    else:
                        raise
                else:
                    raise
            else:
                if (
                    (token := self._payload_collateral_token(main_payload)) is not None
                    and token not in self._collateral_names
                ):
                    await self._refresh_collateral_names()
                rows = self._parse_perp_payload(main_payload, dex_bucket="main")
                self._perp_dex_rows_by_dex["main"] = (monotonic(), list(rows))
                self._dex_retry_after.pop("main", None)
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
            hip3_now = monotonic()
            active_dex_count = sum(
                1
                for dex_name in perp_dex_names
                if hip3_now >= self._inactive_dex_until.get(dex_name.strip().lower(), 0.0)
            )
            active_ttl = min(
                HL_HIP3_MAX_REFRESH_SECONDS,
                max(HL_HIP3_MIN_REFRESH_SECONDS, active_dex_count * HL_HIP3_SECONDS_PER_ACTIVE_DEX),
            )
            pinned_dexes = self._effective_pinned_dexes()
            due_pinned: list[str] = []
            due_regular: list[str] = []
            due_inactive: list[str] = []
            if hip3_now >= self._rate_limited_until:
                for dex_name in perp_dex_names:
                    key = dex_name.strip().lower()
                    if hip3_now < self._dex_retry_after.get(key, 0.0):
                        continue
                    inactive_until = self._inactive_dex_until.get(key)
                    if inactive_until is not None:
                        if hip3_now >= inactive_until:
                            due_inactive.append(dex_name)
                        continue
                    cached = self._perp_dex_rows_by_dex.get(key)
                    dex_ttl = min(active_ttl, HL_HIP3_PINNED_REFRESH_SECONDS) if key in pinned_dexes else active_ttl
                    if cached is None or (hip3_now - cached[0]) >= dex_ttl:
                        if key in pinned_dexes:
                            due_pinned.append(dex_name)
                        else:
                            due_regular.append(dex_name)

            due_active = due_pinned + due_regular
            if not self._hip3_cold_start_done:
                to_fetch = due_active + due_inactive
                self._hip3_cold_start_done = True
            else:
                max_active_per_poll = max(
                    HL_HIP3_MAX_FETCH_PER_POLL,
                    math.ceil(active_dex_count / 2) if active_dex_count > 0 else HL_HIP3_MAX_FETCH_PER_POLL,
                )
                # 活跃持仓/固定卡所属子 DEX 优先占用本拍预算（不增加单拍 REST 权重），剩余名额继续轮转普通子 DEX
                if len(due_pinned) > max_active_per_poll:
                    p_start = self._hip3_pinned_cursor % len(due_pinned)
                    p_rotated = due_pinned[p_start:] + due_pinned[:p_start]
                    selected_active = p_rotated[:max_active_per_poll]
                    self._hip3_pinned_cursor = (p_start + len(selected_active)) % len(due_pinned)
                else:
                    remaining = max_active_per_poll - len(due_pinned)
                    if len(due_regular) > remaining:
                        if remaining > 0:
                            start = self._hip3_poll_cursor % len(due_regular)
                            rotated = due_regular[start:] + due_regular[:start]
                            selected_regular = rotated[:remaining]
                            self._hip3_poll_cursor = (start + len(selected_regular)) % len(due_regular)
                        else:
                            selected_regular = []
                    else:
                        selected_regular = due_regular
                    selected_active = due_pinned + selected_regular
                selected_inactive = due_inactive[:1]
                to_fetch = selected_active + selected_inactive

            if to_fetch:
                async def fetch_limited(dex_name: str) -> object:
                    async with semaphore:
                        return await self._fetch_perp_dex_payload(dex_name)

                dex_results = await asyncio.gather(
                    *(fetch_limited(dex_name) for dex_name in to_fetch),
                    return_exceptions=True,
                )
                fetched_payloads: list[tuple[str, object]] = []
                done_mono = monotonic()
                for dex_name, result in zip(to_fetch, dex_results, strict=True):
                    key = dex_name.strip().lower()
                    if isinstance(result, Exception):
                        rate_limited = is_rate_limit_error(result)
                        backoff = (
                            HL_DEX_RATE_LIMIT_BACKOFF_SECONDS
                            if rate_limited
                            else HL_DEX_ERROR_BACKOFF_SECONDS
                        )
                        self._dex_retry_after[key] = done_mono + backoff
                        if rate_limited:
                            self._note_rate_limit(done_mono)
                        logger.debug(
                            "Hyperliquid HIP-3 DEX refresh skipped dex=%s err=%s backoff=%.0fs",
                            dex_name,
                            type(result).__name__,
                            backoff,
                        )
                        continue
                    fetched_payloads.append((dex_name, result))

                if any(
                    (token := self._payload_collateral_token(dex_payload)) is not None
                    and token not in self._collateral_names
                    for _, dex_payload in fetched_payloads
                ):
                    await self._refresh_collateral_names()

                for dex_name, dex_payload in fetched_payloads:
                    key = dex_name.strip().lower()
                    parsed_rows = self._parse_perp_payload(dex_payload, dex_bucket=key)
                    self._dex_retry_after.pop(key, None)
                    self._perp_dex_rows_by_dex[key] = (done_mono, list(parsed_rows))
                    if parsed_rows:
                        self._inactive_dex_until.pop(key, None)
                    else:
                        # 全部合约已下架的空 DEX 切到慢探测周期（540s < 600s 规则过期上限），避免每拍白耗 20 weight
                        self._inactive_dex_until[key] = done_mono + HL_INACTIVE_DEX_REFRESH_SECONDS
                    if self.bbo_stream is not None:
                        self._bbo_coins_by_dex[key] = {row.raw_symbol for row in parsed_rows}

            merge_mono = monotonic()
            for dex_name in perp_dex_names:
                key = dex_name.strip().lower()
                cached = self._perp_dex_rows_by_dex.get(key)
                if cached is None:
                    continue
                if (merge_mono - cached[0]) <= HL_DEX_STALE_FALLBACK_MAX_AGE_SECONDS:
                    rows.extend(cached[1])

        if self._perp_universe_flags_by_dex:
            merged_flags: dict[str, tuple[str, bool] | tuple[str, bool, int | None]] = {}
            for _, dex_flags in self._perp_universe_flags_by_dex.values():
                merged_flags.update(dex_flags)
            self._perp_universe_flags = merged_flags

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
        if now_mono < self._rate_limited_until:
            return
        dexes = [
            "main",
            *[
                d.strip().lower()
                for d in perp_dex_names
                if d
                and d.strip()
                and now_mono >= self._inactive_dex_until.get(d.strip().lower(), 0.0)
            ],
        ]
        due_dexes: list[str] = []
        for dex_name in dexes:
            if now_mono < self._oi_cap_retry_after_by_dex.get(dex_name, 0.0):
                continue
            entry = self._oi_cap_by_dex.get(dex_name)
            if entry is not None and (now_mono - entry[0]) < HL_OI_CAP_REFRESH_SECONDS:
                continue
            due_dexes.append(dex_name)
        if not due_dexes:
            return
        if not self._oi_cap_cold_start_done:
            selected_dexes = due_dexes
            self._oi_cap_cold_start_done = True
        elif len(due_dexes) > HL_OI_CAP_MAX_FETCH_PER_POLL:
            start = self._oi_cap_poll_cursor % len(due_dexes)
            rotated = due_dexes[start:] + due_dexes[:start]
            selected_dexes = rotated[:HL_OI_CAP_MAX_FETCH_PER_POLL]
            self._oi_cap_poll_cursor = (start + len(selected_dexes)) % len(due_dexes)
        else:
            selected_dexes = due_dexes

        sem = semaphore or asyncio.Semaphore(self.perp_dex_concurrency)

        async def _fetch_one(dex_name: str) -> tuple[str, set[str] | None, bool]:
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
                except Exception as exc:  # noqa: BLE001 - 单 DEX 独立退避，绝不连带重刷全部 DEX
                    rate_limited = is_rate_limit_error(exc)
                    logger.debug("Hyperliquid OI cap refresh skipped dex=%s: %s", dex_name, type(exc).__name__)
                    return dex_name, None, rate_limited
            if not isinstance(payload, list):
                return dex_name, None, False
            return (
                dex_name,
                {str(item).strip().upper() for item in payload if isinstance(item, str) and item.strip()},
                False,
            )

        results = await asyncio.gather(*(_fetch_one(d) for d in selected_dexes), return_exceptions=True)
        done_mono = monotonic()
        for item in results:
            if not isinstance(item, tuple):
                continue
            dex_name, capped, rate_limited = item
            if capped is not None:
                self._oi_cap_by_dex[dex_name] = (done_mono, capped)
                self._oi_cap_retry_after_by_dex.pop(dex_name, None)
            else:
                backoff = (
                    HL_OI_CAP_RATE_LIMIT_BACKOFF_SECONDS
                    if rate_limited
                    else HL_OI_CAP_FAILURE_BACKOFF_SECONDS
                )
                self._oi_cap_retry_after_by_dex[dex_name] = done_mono + backoff
                if rate_limited:
                    self._note_rate_limit(done_mono)

    def _rebuild_open_rules(self) -> None:
        if not self._perp_universe_flags:
            return
        fallback_now_ms = int(utc_now().timestamp() * 1000)
        now_mono = monotonic()
        observed_ms_by_dex = {
            dex_key: obs_ms
            for dex_key, (obs_ms, _) in self._perp_universe_flags_by_dex.items()
        }
        rules: dict[tuple[str, str], ContractOpenRule] = {}
        for raw_up, flags in self._perp_universe_flags.items():
            dex, is_delisted = flags[0], flags[1]
            max_lev = flags[2] if len(flags) > 2 else None
            entry = self._oi_cap_by_dex.get(dex)
            if entry is not None and (now_mono - entry[0]) <= HL_OI_CAP_MAX_AGE_SECONDS:
                capped = entry[1]
            else:
                capped = set()
            bare = raw_up.split(":", 1)[-1]
            at_cap = raw_up in capped or bare in capped or (dex != "main" and f"{dex.upper()}:{bare}" in capped)
            dex_observed_ms = observed_ms_by_dex.get(dex, fallback_now_ms)
            rule = parse_hyperliquid_open_rule(
                raw_symbol=raw_up,
                dex=dex,
                is_delisted=is_delisted,
                at_oi_cap=at_cap,
                now_ms=dex_observed_ms,
                max_leverage=max_lev,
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
        now_mono = monotonic()
        if self._perp_dex_names_cache is not None:
            cached_mono, cached_names = self._perp_dex_names_cache
            if (
                (now_mono - cached_mono) < HL_PERP_DEXS_REFRESH_SECONDS
                or now_mono < self._perp_dex_names_retry_after
                or now_mono < self._rate_limited_until
            ):
                return list(cached_names)
        elif now_mono < self._perp_dex_names_retry_after or now_mono < self._rate_limited_until:
            return []

        try:
            payload = await self.post_json(self.info_url, {"type": "perpDexs"})
        except Exception as exc:  # noqa: BLE001 - DEX discovery must not block main markets.
            done_mono = monotonic()
            rate_limited = is_rate_limit_error(exc)
            backoff = HL_DEX_RATE_LIMIT_BACKOFF_SECONDS if rate_limited else HL_DEX_ERROR_BACKOFF_SECONDS
            self._perp_dex_names_retry_after = done_mono + backoff
            if rate_limited:
                self._note_rate_limit(done_mono)
            return list(self._perp_dex_names_cache[1]) if self._perp_dex_names_cache is not None else []
        if not isinstance(payload, list):
            return list(self._perp_dex_names_cache[1]) if self._perp_dex_names_cache is not None else []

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
        self._perp_dex_names_cache = (monotonic(), list(names))
        self._perp_dex_names_retry_after = 0.0
        self._prune_unknown_dex_state(names)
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

    async def _fetch_perp_dex_payload(self, dex_name: str) -> object:
        return await self.post_json(self.info_url, {"type": "metaAndAssetCtxs", "dex": dex_name})

    async def _fetch_perp_dex_rows(self, dex_name: str) -> list[MarketSnapshot]:
        payload = await self._fetch_perp_dex_payload(dex_name)
        if (
            (token := self._payload_collateral_token(payload)) is not None
            and token not in self._collateral_names
        ):
            await self._refresh_collateral_names()
        return self._parse_perp_payload(payload, dex_bucket=dex_name.strip().lower())

    def _payload_collateral_token(self, payload: object) -> int | None:
        meta, _ = self._split_payload(payload)
        collateral = meta.get("collateralToken", 0)
        return collateral if isinstance(collateral, int) and not isinstance(collateral, bool) else None

    async def _refresh_collateral_names(self) -> None:
        try:
            payload = await self.post_json(self.info_url, {"type": "spotMeta"})
        except Exception:  # noqa: BLE001 - collateral lookup is best-effort enrichment.
            return
        if isinstance(payload, dict):
            tokens = payload.get("tokens")
            if isinstance(tokens, list):
                self._spot_token_names(tokens)

    async def _fetch_predicted_fundings(self) -> dict[str, dict[str, dict]]:
        now_mono = monotonic()
        if self._predicted_fundings_cache is not None:
            cached_mono, cached_data = self._predicted_fundings_cache
            if (
                (now_mono - cached_mono) < HL_PREDICTED_FUNDINGS_REFRESH_SECONDS
                or now_mono < self._predicted_fundings_retry_after
                or now_mono < self._rate_limited_until
            ):
                return cached_data
        elif now_mono < self._predicted_fundings_retry_after or now_mono < self._rate_limited_until:
            return {}

        try:
            payload = await self.post_json(self.info_url, {"type": "predictedFundings"})
        except Exception as exc:  # noqa: BLE001 - predicted funding is optional enrichment.
            done_mono = monotonic()
            rate_limited = is_rate_limit_error(exc)
            backoff = HL_DEX_RATE_LIMIT_BACKOFF_SECONDS if rate_limited else HL_DEX_ERROR_BACKOFF_SECONDS
            self._predicted_fundings_retry_after = done_mono + backoff
            if rate_limited:
                self._note_rate_limit(done_mono)
            if (
                self._predicted_fundings_cache is not None
                and (done_mono - self._predicted_fundings_cache[0]) <= HL_PREDICTED_FUNDINGS_STALE_MAX_AGE_SECONDS
            ):
                return self._predicted_fundings_cache[1]
            return {}
        if not isinstance(payload, list):
            if (
                self._predicted_fundings_cache is not None
                and (monotonic() - self._predicted_fundings_cache[0]) <= HL_PREDICTED_FUNDINGS_STALE_MAX_AGE_SECONDS
            ):
                return self._predicted_fundings_cache[1]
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
        self._predicted_fundings_cache = (monotonic(), predictions)
        self._predicted_fundings_retry_after = 0.0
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

    def _parse_perp_payload(
        self,
        payload: object,
        *,
        dex_bucket: str | None = None,
    ) -> list[MarketSnapshot]:
        meta, contexts = self._split_payload(payload)
        universe = meta.get("universe", [])
        collateral = meta.get("collateralToken", 0)
        quote_currency = self._collateral_names.get(collateral, f"HL_TOKEN_{collateral}")
        return self._parse_perp_rows(
            universe,
            contexts,
            quote_currency=quote_currency,
            dex_bucket=dex_bucket,
        )

    async def _attach_priority_order_books(
        self,
        rows: list[MarketSnapshot],
    ) -> list[MarketSnapshot]:
        enriched: list[MarketSnapshot] = []
        for row in rows:
            bbo = self.bbo_stream.get_fresh(row.raw_symbol) if self.bbo_stream else None
            if bbo is not None:
                bid, bid_size, ask, ask_size, exchange_time_ms, received_mono = bbo
                try:
                    book_time = parse_datetime_ms(exchange_time_ms)
                    if book_time is None:
                        raise ValueError("missing BBO timestamp")
                except (OSError, OverflowError, ValueError):
                    enriched.append(row)
                    continue
                # 用真实 WS 帧本地接收时刻推进 timestamp（绝不伪造；无新帧时按真实 age 扣减）
                bbo_age_s = max(0.0, _hl_bbo_module.monotonic() - received_mono)
                real_received_at = utc_now() - timedelta(seconds=bbo_age_s)
                updated_timestamp = max(row.timestamp, real_received_at)
                enriched.append(row.model_copy(update={
                    "bid": bid,
                    "ask": ask,
                    "bid_size": bid_size,
                    "ask_size": ask_size,
                    "quote_kind": "book",
                    "is_estimated": False,
                    "estimated_fields": [],
                    "data_source": "Hyperliquid metaAndAssetCtxs + WS bbo",
                    "timestamp": updated_timestamp,
                    "upstream_timestamp": book_time,
                    "book_timestamp": book_time,
                    "quote_time_source": "upstream",
                }))
                continue
            if row.raw_symbol not in self.priority_order_book_markets:
                enriched.append(row)
                continue
            if monotonic() < self._rate_limited_until:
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
                            "timestamp": max(row.timestamp, utc_now()),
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
                if is_rate_limit_error(exc):
                    self._note_rate_limit()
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

    def _parse_perp_rows(
        self,
        universe: Iterable[object],
        contexts: list[dict],
        *,
        quote_currency: str = "USDC",
        dex_bucket: str | None = None,
    ) -> list[MarketSnapshot]:
        rows: list[MarketSnapshot] = []
        dex_flags: dict[str, tuple[str, bool] | tuple[str, bool, int | None]] = {}
        now = utc_now()
        for asset, item in zip(universe, contexts):
            if not isinstance(asset, dict):
                continue
            raw_coin = str(asset.get("name", "")).strip()
            is_delisted = asset.get("isDelisted") is True
            max_lev = _parse_max_leverage(asset.get("maxLeverage"))
            if raw_coin and not raw_coin.startswith("@") and "/" not in raw_coin:
                dex_for_rule = raw_coin.split(":", 1)[0].strip().lower() if ":" in raw_coin else "main"
                dex_flags[raw_coin.upper()] = (dex_for_rule, is_delisted, max_lev)
                self._perp_universe_flags[raw_coin.upper()] = (dex_for_rule, is_delisted, max_lev)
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
        if dex_bucket is not None:
            self._perp_universe_flags_by_dex[dex_bucket] = (int(now.timestamp() * 1000), dex_flags)
        return rows

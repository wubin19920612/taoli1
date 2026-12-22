"""手机端一屏研判只读接口：5 所现货指数成分聚合、权重归算与分级 Single-Flight 缓存。

严禁将 MarketCollector 共享的 ExchangeAdapter 交给 MobileQueryLimits.run()，
以免 finally 分支误关全局采集连接池；仅复用 MobileQueryLimits.start() 做会话限频。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any, Literal

from fastapi import HTTPException

from app.api.mobile_query_utils import MobileQueryLimits, redact_upstream
from app.exchanges.base import normalize_usdt_symbol
from app.models.index_component import (
    IndexComponent,
    IndexComponentChange,
    IndexComponentSnapshot,
    index_watch_symbol,
)
from app.models.market import MarketSnapshot, MarketType
from app.models.mobile import (
    MobileTriageComponentWeightDiff,
    MobileTriageIndexComponentChange,
    MobileTriageIndexComponentItem,
    MobileTriageIndexComponentSnapshot,
    MobileTriageIndexComponentsResponse,
)
from app.services.arb_sentinel import _extract_http_status
from app.services.arb_sentinel_radar import (
    _canonical_base_for_market,
    _price_divisor_for_market,
    normalize_rest_index_price,
    prepare_component_query_market,
)
from app.services.index_components import _component_map

logger = logging.getLogger(__name__)

SUPPORTED_5: tuple[str, ...] = ("binance", "okx", "bybit", "bitget", "gate")
_SUPPORTED_5_SET = frozenset(SUPPORTED_5)
CACHE_MAX_SYMBOLS = 128
NEGATIVE_CACHE_MAX_ENTRIES = 256
FULL_CACHE_TTL_SECONDS = 60.0
TRANSIENT_CACHE_TTL_SECONDS = 10.0
NEGATIVE_CACHE_TTL_SECONDS = 600.0
PER_CALL_TIMEOUT_SECONDS = 3.5
REFRESH_MIN_INTERVAL_SECONDS = 5
CHANGE_LOOKBACK_DAYS = 7
MAX_RECENT_CHANGES = 10
MAX_CONCURRENCY = 5

_RAW_SYMBOL_RE = re.compile(r"^[A-Z0-9._:/-]{1,40}$")
_NORM_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,40}$")


def _utc_dt(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _log_upstream(message: str) -> None:
    logger.warning("Mobile triage index components upstream: %s", redact_upstream(message))


def normalize_query_symbol(raw: str) -> str:
    cleaned = raw.strip().upper()
    if not _RAW_SYMBOL_RE.fullmatch(cleaned):
        raise HTTPException(422, "币种参数无效")
    try:
        normalized = index_watch_symbol(cleaned)
    except ValueError:
        raise HTTPException(422, "币种参数无效") from None
    if not _NORM_SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(422, "币种参数无效")
    return normalized


def _positive_finite(value: float | None) -> float | None:
    if value is None or not isfinite(value) or value <= 0:
        return None
    return float(value)


def _compute_weights_pct(components: list[IndexComponent]) -> dict[str, float | None]:
    """按 arb_sentinel_radar 同一口径把 0..1 / 0..100 / 全 None 权重统一归算至 0~100%。"""
    if not components:
        return {}
    valid: dict[str, float | None] = {}
    non_null: list[float] = []
    for item in components:
        w = item.weight
        if w is not None and (not isfinite(w) or w < 0):
            w = None
        valid[item.identity()] = w
        if w is not None:
            non_null.append(w)

    if not non_null:
        equal_w = round(100.0 / len(components), 2)
        return {key: equal_w for key in valid}

    total_raw = sum(non_null)
    scale = 100.0 if (0.0 < total_raw <= 1.5) else 1.0
    return {
        key: round(w * scale, 2) if w is not None else None
        for key, w in valid.items()
    }


def _build_component_items(components: list[IndexComponent]) -> list[MobileTriageIndexComponentItem]:
    weights = _compute_weights_pct(components)
    items = [
        MobileTriageIndexComponentItem(
            source=item.source,
            symbol=item.symbol,
            weight_pct=weights.get(item.identity()),
            price=_positive_finite(item.price),
        )
        for item in components
    ]
    items.sort(
        key=lambda it: (
            it.weight_pct is not None,
            it.weight_pct if it.weight_pct is not None else 0.0,
        ),
        reverse=True,
    )
    return items


def _market_index_1x(market: MarketSnapshot | None) -> float | None:
    if market is None:
        return None
    raw = _positive_finite(market.index_price)
    if raw is None:
        return None
    _, prefix_factor = _canonical_base_for_market(market)
    divisor = _price_divisor_for_market(market, prefix_factor)
    scaled = raw / divisor if divisor > 0 else raw
    return _positive_finite(scaled)


def _select_active_markets(store: Any, norm_sym: str) -> tuple[str, dict[str, MarketSnapshot]]:
    if store is None:
        return norm_sym, {}
    canonical_sym = norm_sym
    candidates: list[MarketSnapshot] = []
    symbol_index = store.get_instrument_symbol_index() if hasattr(store, "get_instrument_symbol_index") else {}
    indexed = symbol_index.get(norm_sym, ())
    if indexed:
        candidates.extend(indexed)
    elif hasattr(store, "get_all_markets"):
        # 回退扫描，兼容 1000PEPEUSDT 等 raw_symbol 或 alias 原符号直查，并归一到规范 market.symbol 补齐其余所
        matched: list[MarketSnapshot] = []
        for market in store.get_all_markets():
            if market.symbol.upper() == norm_sym or market.raw_symbol.upper() == norm_sym or (
                (market.symbol_alias_original_symbol or "").upper() == norm_sym
            ):
                matched.append(market)
        if matched:
            matched.sort(
                key=lambda m: (
                    m.exchange.lower() in _SUPPORTED_5_SET,
                    m.market_type == MarketType.FUTURE,
                    m.quote.upper() == "USDT",
                    _utc_dt(m.timestamp),
                ),
                reverse=True,
            )
            canonical_sym = matched[0].symbol.upper()
            candidates.extend(matched)
            if canonical_sym in symbol_index:
                candidates.extend(symbol_index[canonical_sym])
            else:
                for market in store.get_all_markets():
                    if market.symbol.upper() == canonical_sym:
                        candidates.append(market)

    by_exchange: dict[str, list[MarketSnapshot]] = {}
    seen_ids: set[int] = set()
    for market in candidates:
        if id(market) in seen_ids:
            continue
        seen_ids.add(id(market))
        ex = market.exchange.lower()
        if ex not in _SUPPORTED_5_SET or market.market_type != MarketType.FUTURE:
            continue
        by_exchange.setdefault(ex, []).append(market)

    selected: dict[str, MarketSnapshot] = {}
    for ex, rows in by_exchange.items():
        rows.sort(
            key=lambda m: (
                m.quote.upper() == "USDT",
                m.index_price is not None,
                _utc_dt(m.timestamp),
            ),
            reverse=True,
        )
        selected[ex] = rows[0]
    return canonical_sym, selected


def _candidate_db_symbols(norm_sym: str, selected_markets: dict[str, MarketSnapshot]) -> list[str]:
    symbols: dict[str, None] = {norm_sym: None}
    for market in selected_markets.values():
        for raw in (market.symbol, market.raw_symbol, market.symbol_alias_original_symbol):
            if raw and raw.strip():
                symbols[raw.strip().upper()] = None
        try:
            _, base, quote = normalize_usdt_symbol(market.symbol)
        except ValueError:
            continue
        symbols[f"{base}-{quote}"] = None
        symbols[f"{base}_{quote}"] = None
    return list(symbols)


def _extract_providers(index_component_provider: Any) -> dict[str, Any]:
    if index_component_provider is None:
        return {}
    return {
        str(provider.exchange).strip().lower(): provider
        for provider in getattr(index_component_provider, "providers", ())
        if hasattr(provider, "exchange") and hasattr(provider, "fetch_market_component")
    }


def _to_mobile_change(change: IndexComponentChange, norm_sym: str) -> MobileTriageIndexComponentChange:
    old_map = _component_map(change.old_components)
    new_map = _component_map(change.new_components)
    old_pct = _compute_weights_pct(change.old_components)
    new_pct = _compute_weights_pct(change.new_components)

    added_keys = sorted(new_map.keys() - old_map.keys())
    removed_keys = sorted(old_map.keys() - new_map.keys())
    added_sources = list(dict.fromkeys(new_map[key].source for key in added_keys))
    removed_sources = list(dict.fromkeys(old_map[key].source for key in removed_keys))

    weight_changes: list[MobileTriageComponentWeightDiff] = []
    for key in sorted(old_map.keys() | new_map.keys()):
        old_w = old_pct.get(key)
        new_w = new_pct.get(key)
        if old_w == new_w and key in old_map and key in new_map:
            continue
        comp = new_map.get(key) or old_map[key]
        if old_w == new_w and old_w is None:
            continue
        weight_changes.append(
            MobileTriageComponentWeightDiff(
                source=comp.source,
                symbol=comp.symbol,
                old_weight_pct=old_w,
                new_weight_pct=new_w,
            )
        )

    return MobileTriageIndexComponentChange(
        exchange=change.exchange.lower(),
        symbol=norm_sym,
        created_at=_utc_dt(change.created_at),
        added_sources=added_sources,
        removed_sources=removed_sources,
        weight_changes=weight_changes,
    )


def _project_for_route(
    response: MobileTriageIndexComponentsResponse,
    *,
    buy_exchange: str | None,
    sell_exchange: str | None,
    from_memory_cache: bool,
) -> MobileTriageIndexComponentsResponse:
    priority: dict[str, int] = {}
    buy = (buy_exchange or "").strip().lower()
    sell = (sell_exchange or "").strip().lower()
    if buy in _SUPPORTED_5_SET:
        priority[buy] = 0
    if sell in _SUPPORTED_5_SET and sell not in priority:
        priority[sell] = 1
    order = {ex: idx for idx, ex in enumerate(SUPPORTED_5)}
    snapshots = sorted(
        (
            snap.model_copy(update={"from_cache": True})
            if from_memory_cache and not snap.from_cache
            else snap
            for snap in response.snapshots
        ),
        key=lambda snap: (priority.get(snap.exchange, 2), order.get(snap.exchange, 99)),
    )
    return response.model_copy(update={"snapshots": snapshots})


class MobileIndexComponentCache:
    """挂在 app.state.mobile_index_component_cache 的有界分级缓存与 Single-Flight 协调器。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        per_call_timeout: float = PER_CALL_TIMEOUT_SECONDS,
    ) -> None:
        self._clock = clock or time.monotonic
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._per_call_timeout = per_call_timeout
        self._entries: OrderedDict[str, tuple[float, float, int, MobileTriageIndexComponentsResponse]] = OrderedDict()
        self._negative_until: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._inflight: dict[tuple[str, bool], asyncio.Task[MobileTriageIndexComponentsResponse]] = {}
        self._gen_counter = 0
        self._sem = asyncio.Semaphore(MAX_CONCURRENCY)
        self.refresh_limits = MobileQueryLimits(
            set(),
            logger=logger,
            label="指数成分刷新",
            log_upstream=_log_upstream,
            clock=self._clock,
            min_start_interval_seconds=REFRESH_MIN_INTERVAL_SECONDS,
        )

    def _prune_negative(self, now_m: float) -> None:
        expired = [key for key, until in self._negative_until.items() if until <= now_m]
        for key in expired:
            del self._negative_until[key]
        while len(self._negative_until) > NEGATIVE_CACHE_MAX_ENTRIES:
            self._negative_until.popitem(last=False)

    def _mark_negative(self, exchange: str, raw_symbol: str, now_m: float) -> None:
        key = (exchange, raw_symbol)
        self._negative_until[key] = now_m + NEGATIVE_CACHE_TTL_SECONDS
        self._negative_until.move_to_end(key)
        self._prune_negative(now_m)

    def _put_entry(
        self,
        norm_sym: str,
        now_m: float,
        ttl: float,
        gen: int,
        response: MobileTriageIndexComponentsResponse,
    ) -> None:
        existing = self._entries.get(norm_sym)
        if existing is not None and existing[2] > gen:
            # 防止晚完成的旧非刷新任务回写覆盖新实抓缓存
            return
        self._entries[norm_sym] = (now_m, ttl, gen, response)
        self._entries.move_to_end(norm_sym)
        while len(self._entries) > CACHE_MAX_SYMBOLS:
            self._entries.popitem(last=False)

    def _get_entry(self, norm_sym: str, now_m: float) -> MobileTriageIndexComponentsResponse | None:
        cached = self._entries.get(norm_sym)
        if cached is None:
            return None
        fetched_m, ttl, _gen, response = cached
        if now_m - fetched_m >= ttl:
            self._entries.pop(norm_sym, None)
            return None
        self._entries.move_to_end(norm_sym)
        return response

    async def get(
        self,
        state: Any,
        *,
        session_hash: str,
        symbol: str,
        buy_exchange: str | None = None,
        sell_exchange: str | None = None,
        refresh: bool = False,
    ) -> MobileTriageIndexComponentsResponse:
        norm_sym = normalize_query_symbol(symbol)
        if refresh:
            # 仅调用 start() 检查每会话 5s 限频，严禁调用 run() 关闭全局采集连接池
            self.refresh_limits.start(session_hash, "refresh")

        store = getattr(state, "snapshot_store", None)
        canonical_sym, preselected_markets = _select_active_markets(store, norm_sym)

        now_m = self._clock()
        if not refresh:
            cached = self._get_entry(canonical_sym, now_m)
            if cached is not None:
                return _project_for_route(
                    cached,
                    buy_exchange=buy_exchange,
                    sell_exchange=sell_exchange,
                    from_memory_cache=True,
                )

        # 按 (canonical_sym, refresh) 隔离 Single-Flight，避免 refresh=True 搭车返回未刷新的 DB 旧快照
        inflight_key = (canonical_sym, refresh)
        task = self._inflight.get(inflight_key)
        if not refresh and (task is None or task.done()):
            live_task = self._inflight.get((canonical_sym, True))
            if live_task is not None and not live_task.done():
                task = live_task
                inflight_key = (canonical_sym, True)
        if task is None or task.done():
            if refresh:
                self._gen_counter += 1
            req_gen = self._gen_counter
            task = asyncio.create_task(
                self._load_uncached(
                    state,
                    norm_sym=canonical_sym,
                    selected_markets=preselected_markets,
                    refresh=refresh,
                    req_gen=req_gen,
                )
            )
            self._inflight[inflight_key] = task

            def _cleanup(
                done: asyncio.Task[MobileTriageIndexComponentsResponse],
                key: tuple[str, bool] = inflight_key,
            ) -> None:
                if self._inflight.get(key) is done:
                    self._inflight.pop(key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)

        base_response = await asyncio.shield(task)
        return _project_for_route(
            base_response,
            buy_exchange=buy_exchange,
            sell_exchange=sell_exchange,
            from_memory_cache=False,
        )

    async def _load_uncached(
        self,
        state: Any,
        *,
        norm_sym: str,
        selected_markets: dict[str, MarketSnapshot],
        refresh: bool,
        req_gen: int,
    ) -> MobileTriageIndexComponentsResponse:
        now_dt = _utc_dt(self._now_fn())
        now_m = self._clock()
        self._prune_negative(now_m)

        repo = getattr(state, "index_component_repo", None)
        providers = _extract_providers(getattr(state, "index_component_provider", None))

        db_candidates = _candidate_db_symbols(norm_sym, selected_markets)

        db_snapshots_by_ex: dict[str, IndexComponentSnapshot] = {}
        recent_changes: list[MobileTriageIndexComponentChange] = []
        if repo is not None:
            try:
                raw_snaps = await repo.list_snapshots_exact(db_candidates)
                for snap in raw_snaps:
                    ex = snap.exchange.lower()
                    if ex not in _SUPPORTED_5_SET:
                        continue
                    prev = db_snapshots_by_ex.get(ex)
                    if prev is None or _utc_dt(snap.observed_at) > _utc_dt(prev.observed_at):
                        db_snapshots_by_ex[ex] = snap
            except Exception as exc:  # noqa: BLE001
                _log_upstream(f"DB snapshot read failed ({norm_sym}): {type(exc).__name__}: {exc}")

            since_dt = now_dt - timedelta(days=CHANGE_LOOKBACK_DAYS)
            try:
                raw_changes = await repo.list_changes_exact(
                    db_candidates,
                    since_iso=since_dt.isoformat(),
                    limit=MAX_RECENT_CHANGES * 2,
                )
                filtered = [
                    _to_mobile_change(change, norm_sym)
                    for change in raw_changes
                    if change.exchange.lower() in _SUPPORTED_5_SET and _utc_dt(change.created_at) >= since_dt
                ]
                filtered.sort(key=lambda item: item.created_at, reverse=True)
                recent_changes = filtered[:MAX_RECENT_CHANGES]
            except Exception as exc:  # noqa: BLE001
                _log_upstream(f"DB changes read failed ({norm_sym}): {type(exc).__name__}: {exc}")

        to_fetch: list[tuple[str, MarketSnapshot, Any]] = []
        for ex in SUPPORTED_5:
            market = selected_markets.get(ex)
            provider = providers.get(ex)
            if market is None or provider is None:
                continue
            if not refresh and ex in db_snapshots_by_ex:
                continue
            if now_m < self._negative_until.get((ex, market.raw_symbol), 0.0):
                continue
            to_fetch.append((ex, market, provider))

        live_snapshots_by_ex: dict[str, MobileTriageIndexComponentSnapshot] = {}
        transient_failure = False

        async def _fetch_one(ex: str, market: MarketSnapshot, provider: Any) -> None:
            nonlocal transient_failure
            query_market = prepare_component_query_market(market)
            async with self._sem:
                try:
                    snap = await asyncio.wait_for(
                        provider.fetch_market_component(query_market),
                        timeout=self._per_call_timeout,
                    )
                except TimeoutError:
                    transient_failure = True
                    _log_upstream(f"{ex} timeout for {norm_sym}")
                    return
                except ValueError as exc:
                    self._mark_negative(ex, market.raw_symbol, self._clock())
                    _log_upstream(f"{ex} value error for {norm_sym}: {exc}")
                    return
                except Exception as exc:  # noqa: BLE001
                    status = _extract_http_status(exc)
                    if status in (400, 404):
                        self._mark_negative(ex, market.raw_symbol, self._clock())
                        _log_upstream(f"{ex} unsupported ({status}) for {norm_sym}")
                    else:
                        transient_failure = True
                        _log_upstream(f"{ex} fetch error for {norm_sym}: {type(exc).__name__}: {exc}")
                    return

            if snap is None or not snap.components:
                return

            normalized_idx = normalize_rest_index_price(
                snap.index_price,
                raw_symbol=market.raw_symbol,
                symbol=market.symbol,
                symbol_alias_original_symbol=market.symbol_alias_original_symbol,
                symbol_alias_price_multiplier=market.symbol_alias_price_multiplier,
            )
            if normalized_idx is None:
                normalized_idx = _market_index_1x(market)

            live_snapshots_by_ex[ex] = MobileTriageIndexComponentSnapshot(
                exchange=ex,
                symbol=norm_sym,
                raw_symbol=market.raw_symbol,
                observed_at=_utc_dt(snap.observed_at),
                index_price=normalized_idx,
                source=snap.source,
                from_cache=False,
                components=_build_component_items(snap.components),
            )

        if to_fetch:
            await asyncio.gather(*(_fetch_one(ex, market, provider) for ex, market, provider in to_fetch))

        final_snapshots: list[MobileTriageIndexComponentSnapshot] = []
        has_db = False
        has_live = False
        present_exchanges: set[str] = set()

        for ex in SUPPORTED_5:
            if ex in live_snapshots_by_ex:
                final_snapshots.append(live_snapshots_by_ex[ex])
                present_exchanges.add(ex)
                has_live = True
            elif ex in db_snapshots_by_ex:
                db_snap = db_snapshots_by_ex[ex]
                market = selected_markets.get(ex)
                # DB 表不存 index_price，统一用活跃合约 1x 指数价回填
                idx_price = _positive_finite(db_snap.index_price)
                if idx_price is None:
                    idx_price = _market_index_1x(market)
                raw_sym = market.raw_symbol if market is not None else (
                    db_snap.symbol if db_snap.symbol.upper() != norm_sym else None
                )
                final_snapshots.append(
                    MobileTriageIndexComponentSnapshot(
                        exchange=ex,
                        symbol=norm_sym,
                        raw_symbol=raw_sym,
                        observed_at=_utc_dt(db_snap.observed_at),
                        index_price=idx_price,
                        source=db_snap.source,
                        from_cache=True,
                        components=_build_component_items(db_snap.components),
                    )
                )
                present_exchanges.add(ex)
                has_db = True

        source_mode: Literal["db", "live", "db_plus_live", "empty"]
        if has_db and has_live:
            source_mode = "db_plus_live"
        elif has_live:
            source_mode = "live"
        elif has_db:
            source_mode = "db"
        else:
            source_mode = "empty"

        missing_exchanges = [
            ex for ex in SUPPORTED_5
            if ex in selected_markets and ex not in present_exchanges
        ]

        response = MobileTriageIndexComponentsResponse(
            symbol=norm_sym,
            fetched_at=now_dt,
            source_mode=source_mode,
            supported_exchanges=list(SUPPORTED_5),
            snapshots=final_snapshots,
            recent_changes=recent_changes,
            missing_exchanges=missing_exchanges,
        )
        ttl = TRANSIENT_CACHE_TTL_SECONDS if transient_failure else FULL_CACHE_TTL_SECONDS
        self._put_entry(norm_sym, self._clock(), ttl, req_gen, response)
        return response


def get_mobile_index_component_cache(state: Any) -> MobileIndexComponentCache:
    cache = getattr(state, "mobile_index_component_cache", None)
    if cache is None:
        cache = MobileIndexComponentCache()
        state.mobile_index_component_cache = cache
    return cache

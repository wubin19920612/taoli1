"""持仓腿共享指数成分纯内存采样器（25s TTL / 零新 httpx 客户端 / 零写 radar.db / 单飞去重）。

职责边界：
- 优先由调用方读取 ArbSentinelService.get_constituent_snapshot(symbol, exchange)（<=60s 直接复用）；
- 仅对未覆盖的 CEX 永续持仓腿，复用既有 ExchangeIndexComponentProvider.fetch_market_component 补拉；
- 严格遵守有界内存：正缓存 maxsize=256（TTL 25s）、负缓存 maxsize=512（400/404/ValueError 1800s），
  均登记于 cache_census.py:SERVICE_PATHS；
- 单拍最多补拉 6 腿、并发上限 3、单请求超时 3.0s；HL/HIP-3 腿标 exempt_hl、现货腿标 exempt_spot 绝不发 HTTP。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
from math import isfinite
import time
from typing import Any

import httpx

from app.models.market import MarketSnapshot, MarketType
from app.models.position_guardian import ConstituentLegStatus
from app.services.arb_sentinel_radar import (
    normalize_constituent_weights,
    prepare_component_query_market,
)

logger = logging.getLogger(__name__)

SAMPLER_CACHE_TTL_SECONDS = 25.0
SAMPLER_CACHE_MAX_ENTRIES = 256
SAMPLER_NEG_CACHE_TTL_SECONDS = 1800.0
SAMPLER_NEG_CACHE_MAX_ENTRIES = 512
SAMPLER_MAX_FETCHES_PER_TICK = 6
SAMPLER_CONCURRENCY = 3
SAMPLER_PER_CALL_TIMEOUT_SECONDS = 3.0
SAMPLER_SUPPORTED_EXCHANGES: frozenset[str] = frozenset(
    {"binance", "bybit", "okx", "gate", "bitget"}
)
_EXCHANGE_ALIASES: dict[str, str] = {
    "hl": "hyperliquid",
    "bitgetr": "bitget",
    "gateio": "gate",
    "gate.io": "gate",
    "gate_io": "gate",
    "okex": "okx",
    "huobi": "htx",
    "huobipro": "htx",
    "mxc": "mexc",
}


def canonical_exchange_name(raw_exchange: str | None) -> str:
    low = (raw_exchange or "").strip().lower().removeprefix("gc-")
    return _EXCHANGE_ALIASES.get(low, low)


def _extract_http_status(exc: BaseException) -> int | None:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, httpx.HTTPStatusError) and cur.response is not None:
            return cur.response.status_code
        code = getattr(cur, "status_code", None)
        if isinstance(code, int):
            return code
        nxt = (
            getattr(cur, "error", None)
            or getattr(cur, "cause", None)
            or cur.__cause__
            or cur.__context__
        )
        cur = nxt if isinstance(nxt, BaseException) else None
    return None


@dataclass(frozen=True, slots=True)
class LegConstituentProfile:
    """单腿指数成分全标量只读画像（严禁持有 MarketSnapshot 引用）。"""

    exchange: str
    status: ConstituentLegStatus
    active_weights: tuple[tuple[str, float], ...] = ()
    zeroed_sources: tuple[str, ...] = ()
    self_future_weight_pct: float = 0.0
    total_deriv_weight_pct: float = 0.0
    dominant_source: str | None = None
    observed_age_s: float | None = None
    source_origin: str = "none"

    def active_weights_dict(self) -> dict[str, float]:
        return dict(self.active_weights)


@dataclass(frozen=True, slots=True)
class _CachedConstituentEntry:
    weights: tuple[tuple[str, float], ...]
    fetched_mono: float


def build_leg_constituent_profile(
    exchange: str,
    weights: Mapping[str, float] | None,
    *,
    observed_age_s: float | None,
    status: ConstituentLegStatus = "ok",
    source_origin: str = "shared_sampler",
) -> LegConstituentProfile:
    """从归一化权重字典构建纯标量 LegConstituentProfile，严格区分 0.0（显式剔除）与正权重。"""
    canon_ex = canonical_exchange_name(exchange)
    if status != "ok" or not weights:
        return LegConstituentProfile(
            exchange=canon_ex,
            status=status if status != "ok" else "missing_or_stale",
            observed_age_s=round(observed_age_s, 1) if (observed_age_s is not None and isfinite(observed_age_s)) else None,
            source_origin=source_origin,
        )

    active: dict[str, float] = {}
    zeroed: list[str] = []
    for raw_k, raw_v in weights.items():
        if raw_v is None or isinstance(raw_v, bool) or not isfinite(raw_v):
            continue
        val = round(float(raw_v), 2)
        key = str(raw_k).strip().lower()
        if not key:
            continue
        if val > 0.0:
            active[key] = round(active.get(key, 0.0) + val, 2)
        elif val == 0.0:
            zeroed.append(key)

    zeroed_unique = tuple(sorted(k for k in set(zeroed) if k not in active))
    sorted_active = tuple(sorted(active.items(), key=lambda kv: (-kv[1], kv[0])))
    self_future_key = f"{canon_ex}_future"
    self_future_weight_pct = round(active.get(self_future_key, 0.0), 2)
    total_deriv_weight_pct = round(
        sum(v for k, v in active.items() if k.endswith("_future")),
        2,
    )
    dominant = sorted_active[0][0] if sorted_active else None
    age_val = round(max(0.0, float(observed_age_s)), 1) if (observed_age_s is not None and isfinite(observed_age_s)) else None
    return LegConstituentProfile(
        exchange=canon_ex,
        status="ok",
        active_weights=sorted_active,
        zeroed_sources=zeroed_unique,
        self_future_weight_pct=self_future_weight_pct,
        total_deriv_weight_pct=total_deriv_weight_pct,
        dominant_source=dominant,
        observed_age_s=age_val,
        source_origin=source_origin,
    )


class SharedConstituentSampler:
    """持仓腿指数成分共享纯内存采样器。

    容器 `self._cache` (<=256) 与 `self._neg_cache` (<=512) 均在 __init__ 急切初始化，
    并登记在 `app.runtime.cache_census:SERVICE_PATHS`。
    """

    def __init__(
        self,
        *,
        index_component_provider: Any | None = None,
        arb_sentinel_service: Any | None = None,
        cache_ttl_seconds: float = SAMPLER_CACHE_TTL_SECONDS,
        neg_cache_ttl_seconds: float = SAMPLER_NEG_CACHE_TTL_SECONDS,
        max_fetches_per_tick: int = SAMPLER_MAX_FETCHES_PER_TICK,
        concurrency: int = SAMPLER_CONCURRENCY,
        per_call_timeout_seconds: float = SAMPLER_PER_CALL_TIMEOUT_SECONDS,
        mono_fn: Callable[[], float] | None = None,
    ) -> None:
        self.index_component_provider = index_component_provider
        self.arb_sentinel_service = arb_sentinel_service
        self.cache_ttl_seconds = max(1.0, float(cache_ttl_seconds))
        self.neg_cache_ttl_seconds = max(10.0, float(neg_cache_ttl_seconds))
        self.max_fetches_per_tick = max(1, int(max_fetches_per_tick))
        self.per_call_timeout_seconds = max(0.5, float(per_call_timeout_seconds))
        self._mono_fn = mono_fn or time.monotonic
        self._sem = asyncio.Semaphore(max(1, int(concurrency)))

        # 显式登记 cache_census.py:SERVICE_PATHS
        self._cache: OrderedDict[tuple[str, str], _CachedConstituentEntry] = OrderedDict()
        self._neg_cache: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._inflight: dict[tuple[str, str], asyncio.Task[dict[str, float] | None]] = {}

    def _providers_by_exchange(self) -> dict[str, Any]:
        ic = self.index_component_provider
        if ic is None:
            return {}
        providers = getattr(ic, "providers", None)
        if providers is not None:
            return {
                str(p.exchange).strip().lower(): p
                for p in providers
                if hasattr(p, "exchange") and hasattr(p, "fetch_market_component")
            }
        if hasattr(ic, "exchange") and hasattr(ic, "fetch_market_component"):
            return {str(ic.exchange).strip().lower(): ic}
        return {}

    def _put_cache(self, key: tuple[str, str], weights: dict[str, float], now_m: float) -> None:
        entry = _CachedConstituentEntry(
            weights=tuple(sorted((str(k), float(v)) for k, v in weights.items())),
            fetched_mono=now_m,
        )
        self._cache[key] = entry
        self._cache.move_to_end(key)
        while len(self._cache) > SAMPLER_CACHE_MAX_ENTRIES:
            self._cache.popitem(last=False)

    def _put_neg_cache(self, key: tuple[str, str], now_m: float) -> None:
        self._neg_cache[key] = now_m + self.neg_cache_ttl_seconds
        self._neg_cache.move_to_end(key)
        while len(self._neg_cache) > SAMPLER_NEG_CACHE_MAX_ENTRIES:
            self._neg_cache.popitem(last=False)

    def _prune_neg_cache(self, now_m: float) -> None:
        expired = [k for k, until in self._neg_cache.items() if until <= now_m]
        for k in expired:
            self._neg_cache.pop(k, None)

    def _try_read_arb_sentinel(
        self,
        *,
        symbol_hint: str,
        exchange: str,
        max_age_seconds: float = 60.0,
    ) -> LegConstituentProfile | None:
        sentinel = self.arb_sentinel_service
        if sentinel is None:
            return None
        getter = getattr(sentinel, "get_constituent_snapshot", None)
        if not callable(getter):
            return None
        try:
            snap = getter(symbol_hint, exchange)
        except Exception:  # noqa: BLE001
            return None
        if not snap:
            return None
        weights, age_s = snap
        if not isinstance(weights, Mapping) or not weights:
            return None
        if age_s is None or not isfinite(age_s) or age_s > max_age_seconds:
            return None
        return build_leg_constituent_profile(
            exchange,
            weights,
            observed_age_s=float(age_s),
            status="ok",
            source_origin="arb_sentinel",
        )

    @staticmethod
    def _is_exempt_hl(exchange: str, dex: str | None, raw_symbol: str | None) -> bool:
        if exchange == "hyperliquid":
            return True
        if dex and str(dex).strip().lower() not in ("", "main"):
            return True
        if raw_symbol and ":" in str(raw_symbol):
            return True
        return False

    async def _fetch_single_flight(
        self,
        key: tuple[str, str],
        provider: Any,
        market: MarketSnapshot,
    ) -> dict[str, float] | None:
        task = self._inflight.get(key)
        if task is None or task.done():
            query_market = prepare_component_query_market(market)

            async def _run() -> dict[str, float] | None:
                try:
                    async with self._sem:
                        snap = await asyncio.wait_for(
                            provider.fetch_market_component(query_market),
                            timeout=self.per_call_timeout_seconds,
                        )
                except TimeoutError:
                    logger.debug("shared_constituent_sampler timeout %s %s", key[0], key[1])
                    return None
                except ValueError as exc:
                    self._put_neg_cache(key, self._mono_fn())
                    logger.debug("shared_constituent_sampler value-error neg-cached %s %s: %s", key[0], key[1], exc)
                    return None
                except Exception as exc:  # noqa: BLE001
                    status = _extract_http_status(exc)
                    if status in (400, 404):
                        self._put_neg_cache(key, self._mono_fn())
                        logger.debug("shared_constituent_sampler http %s neg-cached %s %s", status, key[0], key[1])
                    else:
                        logger.debug("shared_constituent_sampler error %s %s: %s", key[0], key[1], exc)
                    return None
                finally:
                    if self._inflight.get(key) is asyncio.current_task():
                        self._inflight.pop(key, None)

                if snap is None or not getattr(snap, "components", None):
                    return None
                weights = normalize_constituent_weights(snap.components)
                if weights:
                    self._put_cache(key, weights, self._mono_fn())
                    return weights
                return None

            task = asyncio.create_task(_run())
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self._inflight[key] = task

        return await asyncio.shield(task)

    async def resolve_legs_batch(
        self,
        requests: list[tuple[str, str, MarketType, str | None, str | None, MarketSnapshot | None]],
        *,
        max_fetches_override: int | None = None,
    ) -> list[LegConstituentProfile]:
        """批量解析持仓腿指数成分（每拍最多补拉 6 腿、并发 3、零 HL 请求、零写库）。

        每项请求元组：(raw_exchange, symbol_hint, market_type, dex, raw_symbol, market_snapshot)
        """
        now_m = self._mono_fn()
        self._prune_neg_cache(now_m)
        providers = self._providers_by_exchange()

        results: list[LegConstituentProfile | None] = [None] * len(requests)
        pending_fetches: dict[tuple[str, str], tuple[Any, MarketSnapshot, list[int]]] = {}

        for idx, (raw_ex, sym_hint, market_type, dex, raw_sym, market) in enumerate(requests):
            canon_ex = canonical_exchange_name(raw_ex)
            if market_type == MarketType.SPOT:
                results[idx] = LegConstituentProfile(
                    exchange=canon_ex,
                    status="exempt_spot",
                    source_origin="exempt",
                )
                continue
            if self._is_exempt_hl(canon_ex, dex, raw_sym):
                results[idx] = LegConstituentProfile(
                    exchange=canon_ex,
                    status="exempt_hl",
                    source_origin="exempt",
                )
                continue
            if canon_ex not in SAMPLER_SUPPORTED_EXCHANGES:
                results[idx] = LegConstituentProfile(
                    exchange=canon_ex,
                    status="unsupported_404",
                    source_origin="unsupported",
                )
                continue

            # 1) 优先零 HTTP 复用 ArbSentinel（<=60s）
            sentinel_profile = self._try_read_arb_sentinel(
                symbol_hint=sym_hint or raw_sym or "",
                exchange=canon_ex,
                max_age_seconds=60.0,
            )
            if sentinel_profile is not None:
                results[idx] = sentinel_profile
                continue

            req_sym = ""
            if market is not None:
                req_sym = (market.symbol_alias_original_symbol or market.raw_symbol or market.symbol or "").strip().upper()
            elif raw_sym:
                req_sym = raw_sym.strip().upper()
            elif sym_hint:
                req_sym = sym_hint.strip().upper()

            if not req_sym:
                results[idx] = LegConstituentProfile(
                    exchange=canon_ex,
                    status="missing_or_stale",
                    observed_age_s=None,
                    source_origin="none",
                )
                continue

            cache_key = (canon_ex, req_sym)
            # 2) 命中 400/404 负缓存
            neg_until = self._neg_cache.get(cache_key)
            if neg_until is not None and now_m < neg_until:
                self._neg_cache.move_to_end(cache_key)
                results[idx] = LegConstituentProfile(
                    exchange=canon_ex,
                    status="unsupported_404",
                    source_origin="neg_cache",
                )
                continue

            # 3) 命中 25s 正缓存
            cached = self._cache.get(cache_key)
            if cached is not None:
                age_s = max(0.0, now_m - cached.fetched_mono)
                if age_s <= self.cache_ttl_seconds:
                    self._cache.move_to_end(cache_key)
                    results[idx] = build_leg_constituent_profile(
                        canon_ex,
                        dict(cached.weights),
                        observed_age_s=age_s,
                        status="ok",
                        source_origin="shared_sampler",
                    )
                    continue

            # 4) 待补拉队列（单拍上限 max_fetches_per_tick=6，同键去重；max_fetches_override=0 时严格只读缓存零 REST）
            max_fetches = (
                self.max_fetches_per_tick
                if max_fetches_override is None
                else max(0, int(max_fetches_override))
            )
            provider = providers.get(canon_ex)
            if max_fetches > 0 and provider is not None and market is not None:
                if cache_key in pending_fetches:
                    pending_fetches[cache_key][2].append(idx)
                elif len(pending_fetches) < max_fetches:
                    pending_fetches[cache_key] = (provider, market, [idx])
                else:
                    # 超出单拍补拉配额：若仍有旧正缓存则按真实账龄透出，否则标 missing_or_stale
                    results[idx] = self._fallback_stale_profile(canon_ex, cached, now_m)
            else:
                results[idx] = self._fallback_stale_profile(canon_ex, cached, now_m)

        if pending_fetches:
            keys_list = list(pending_fetches.keys())
            coros = [
                self._fetch_single_flight(k, pending_fetches[k][0], pending_fetches[k][1])
                for k in keys_list
            ]
            fetched_list = await asyncio.gather(*coros, return_exceptions=True)
            post_m = self._mono_fn()
            for k, fetched in zip(keys_list, fetched_list):
                canon_ex = k[0]
                indices = pending_fetches[k][2]
                if isinstance(fetched, dict) and fetched:
                    prof = build_leg_constituent_profile(
                        canon_ex,
                        fetched,
                        observed_age_s=0.0,
                        status="ok",
                        source_origin="shared_sampler",
                    )
                elif post_m < self._neg_cache.get(k, 0.0):
                    prof = LegConstituentProfile(
                        exchange=canon_ex,
                        status="unsupported_404",
                        source_origin="neg_cache",
                    )
                else:
                    prof = self._fallback_stale_profile(canon_ex, self._cache.get(k), post_m)
                for i in indices:
                    results[i] = prof

        return [
            r
            if r is not None
            else LegConstituentProfile(exchange="", status="missing_or_stale")
            for r in results
        ]

    @staticmethod
    def _fallback_stale_profile(
        canon_ex: str,
        cached: _CachedConstituentEntry | None,
        now_m: float,
    ) -> LegConstituentProfile:
        if cached is not None:
            age_s = max(0.0, now_m - cached.fetched_mono)
            if age_s <= 120.0:
                return build_leg_constituent_profile(
                    canon_ex,
                    dict(cached.weights),
                    observed_age_s=age_s,
                    status="ok",
                    source_origin="shared_sampler_stale_ok",
                )
            # >120s 保留权重展示，但 status 标 missing_or_stale 触发 R0 Fail-Closed
            base_prof = build_leg_constituent_profile(
                canon_ex,
                dict(cached.weights),
                observed_age_s=age_s,
                status="ok",
                source_origin="shared_sampler_expired",
            )
            return LegConstituentProfile(
                exchange=base_prof.exchange,
                status="missing_or_stale",
                active_weights=base_prof.active_weights,
                zeroed_sources=base_prof.zeroed_sources,
                self_future_weight_pct=base_prof.self_future_weight_pct,
                total_deriv_weight_pct=base_prof.total_deriv_weight_pct,
                dominant_source=base_prof.dominant_source,
                observed_age_s=round(age_s, 1),
                source_origin="shared_sampler_expired",
            )
        return LegConstituentProfile(
            exchange=canon_ex,
            status="missing_or_stale",
            observed_age_s=None,
            source_origin="none",
        )

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter, OrderedDict
from contextvars import ContextVar
from copy import copy
from datetime import UTC, datetime, timedelta
from itertools import combinations
from time import monotonic

import httpx

from app.models.market import MarketType
from app.models.market_identity import MarketKey, MarketValidationSettings, utc
from app.models.settings import RiskSettings
from app.runtime.cooperative import YieldBudget
from app.services import pair_validation
from app.services.astro_thresholds import astro_pair_bases
from app.services.market_identity import MarketIdentityRegistry
from app.services.orderbook_validator import OrderBookDepthValidator
from app.services.pair_validation import validate_pair

timing_logger = logging.getLogger("astro_timing")
timing_logger.setLevel(logging.INFO)
timing_logger.propagate = False
if not timing_logger.handlers:
    # Emit plain JSON even when the application's root logger filters out INFO.
    timing_logger.addHandler(logging.StreamHandler())

_manual_books = ContextVar("astro_manual_books", default=None)

FX_TTL_SECONDS = 60
FX_RETRY_BACKOFF_SECONDS = 5


class AlertFilterChanged(ValueError):
    """The alert batch must be retried against the current mapping/snapshot."""


class ManualMappingChanged(ValueError):
    def __init__(self):
        super().__init__("市场映射已改变，请重新预览")


class ManualReview:
    """Request-local review and raw depth; never reuse across manual requests."""

    def __init__(self):
        self.started_at = monotonic()
        self.completed_at = None
        self.result = None
        self.service = None
        self.risk_key = None
        self.epoch = None
        self.books = {}
        self.metrics = {
            "variants": 0, "review_ms": 0.0, "depth_ms": 0.0, "list_ms": 0.0,
            "add_ms": [], "sleep_ms": 0.0, "reviews": 0,
        }

    async def measure(self, stage, operation):
        started = monotonic()
        try:
            return await operation
        finally:
            elapsed = (monotonic() - started) * 1000
            if stage == "add_ms":
                self.metrics[stage].append(elapsed)
            else:
                self.metrics[stage] += elapsed

    def log(self, event, pair):
        timing_logger.info(json.dumps(
            {event: 1, "pair": pair, **self.metrics,
             "total_ms": (monotonic() - self.started_at) * 1000},
            separators=(",", ":"),
        ))

    async def qualify(self, service, opportunity, risk):
        if self.result is not None:
            validation, a, b = self.result
            current_a, current_b = service.annotate(a), service.annotate(b)
            # Check live bindings even inside the five-second reuse window.
            if (service is not self.service
                    or service._mutation_epoch != self.epoch
                    or service.pair_key(a, b) != service.pair_key(current_a, current_b)):
                raise ManualMappingChanged()
            identity_fields = (
                "identity_status", "unit_status", "identity_collision",
                "quote_conversion_bid", "quote_conversion_ask", "quote_conversion_valid_until",
            )
            identity_unchanged = all(
                getattr(old, field) == getattr(current, field)
                for old, current in ((a, current_a), (b, current_b))
                for field in identity_fields
            )
            if (monotonic() - self.completed_at <= 5
                    and identity_unchanged and validation.expires_at > datetime.now(UTC)
                    and risk.model_dump_json() == self.risk_key):
                return self.result
        previous = self.result[0] if self.result else opportunity.validation
        self.books = {}
        token = _manual_books.set(self.books)
        self.metrics["reviews"] += 1
        try:
            result = await self.measure("review_ms", service.qualify_opportunity(
                opportunity, risk, fresh=True, fetch_books_when_unverified=True, priority=True,
            ))
        finally:
            _manual_books.reset(token)
        validation, _, _ = result
        if previous is not None and (previous.buy_revision, previous.sell_revision) != (
            validation.buy_revision, validation.sell_revision
        ):
            raise ManualMappingChanged()
        self.result = result
        self.completed_at = monotonic()
        self.service = service
        self.epoch = service._mutation_epoch
        self.risk_key = risk.model_dump_json()
        return result

    def depth_validator(self, validator):
        # Only the normal 20-level validator can consume this exact raw sample.
        # Custom validators and larger-depth requests retain their own fetch path.
        if (type(validator) is not OrderBookDepthValidator or validator.limit > 20
                or self.result is None or monotonic() - self.completed_at > 5):
            return validator
        _, a, b = self.result
        keys = [(row.exchange, str(row.market_type), row.raw_symbol) for row in (a, b)]
        if not all(key in self.books for key in keys):
            # A coalesced review captures books only in the owner's context.
            # Keep the waiter's raw depth fetches behind the shared book limit.
            return OrderBookDepthValidator(
                [_LimitedBookAdapter(adapter, self.service)
                 for adapter in validator.adapters.values()],
                limit=validator.limit,
                market_validation=self.service,
            )
        return OrderBookDepthValidator([_BookAdapter(a, self.books), _BookAdapter(b, self.books)])


class _ExpiryCache(OrderedDict):
    """Discard expired payloads while retaining the old bounded eviction order."""

    def __init__(self):
        super().__init__()
        self._order = OrderedDict()

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._order.setdefault(key, None)

    def clear(self):
        super().clear()
        self._order.clear()

    def put(self, key, value, limit=1000, *, touch=True):
        self[key] = value
        if touch:
            self.move_to_end(key)
            self._order.move_to_end(key)
        while len(self._order) > limit:
            evicted, _ = self._order.popitem(last=False)
            super().pop(evicted, None)

    def prune(self, expired):
        for key, value in list(self.items()):
            if expired(value):
                # Keep only the key until the old capacity policy would evict it.
                super().pop(key)


class _BookAdapter:
    def __init__(self, row, books):
        self.name, self.books = row.exchange, books

    async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
        return self.books[(self.name, str(market_type), raw_symbol)]


class _LimitedBookAdapter:
    def __init__(self, adapter, service):
        self.name, self.adapter, self.service = adapter.name, adapter, service

    async def fetch_order_book(self, symbol, market_type, raw_symbol, limit=20):
        return await self.service._fetch_book(
            self.adapter, symbol, market_type, raw_symbol, limit,
        )


class MarketValidationService:
    """Shared live identity authority and bounded, demand-driven book reviews."""

    def __init__(self, repository, store, adapters=()):
        self.repository = repository
        self.store = store
        self.registry = MarketIdentityRegistry(mode="shadow")
        self.settings = MarketValidationSettings()
        self.adapters = {a.name.lower(): a for a in adapters}
        self.books = OrderedDict()
        self.reviews = _ExpiryCache()
        self.tasks = {}
        self.failures = OrderedDict()
        self.discovered = set()
        self.semaphore = asyncio.Semaphore(3)
        self.manual_semaphore = asyncio.Semaphore(2)
        self.book_semaphore = asyncio.Semaphore(3)
        self.review_inflight = {}
        self.review_attempted = OrderedDict()
        self.fx = None
        self.fx_task = None
        self.fx_retry_at = datetime.min.replace(tzinfo=UTC)
        self._refresh_lock = asyncio.Lock()
        self._mutation_epoch = 0
        self._prepared_epoch = None
        self._prepared_rows = {}
        self._prepared_fx = None
        self._prepared_collision = None
        self._market_index_cache = None
        self._market_legs_cache = {}
        self.last_filter_recomputed = 0
        self._last_incident = _ExpiryCache()
        self.collision_symbols = set()
        self.invalidated_ids = set()

    async def initialize(self, *, seed_reviewed=False):
        if seed_reviewed:
            from app.services.market_identity_seeds import reviewed_bindings

            await self.repository.import_catalog(reviewed_bindings())
        await self.refresh()

    async def refresh(self):
        async with self._refresh_lock:
            settings = await self.repository.settings()
            bindings = await self.repository.list_bindings()
            self.registry = MarketIdentityRegistry(bindings, mode=settings.mode)
            if settings.review_concurrency != self.settings.review_concurrency:
                self.semaphore = asyncio.Semaphore(settings.review_concurrency)
                self.book_semaphore = asyncio.Semaphore(settings.review_concurrency)
            self.settings = settings
            self._mutation_epoch += 1
            self.reviews.clear()
            self.books.clear()

    def invalidate(self):
        self._mutation_epoch += 1
        self.reviews.clear()
        self.books.clear()

    def set_adapters(self, adapters):
        self.adapters = {a.name.lower(): a for a in adapters}

    def should_enforce(self, result):
        return (
            self.settings.mode == "enforce"
            or result.identity_relation in {"different", "conflict"}
            or bool(set(result.reason_codes) - {"ASSET_IDENTITY_UNVERIFIED", "UNIT_UNVERIFIED"})
        )

    @staticmethod
    def _bounded_put(cache, key, value, limit=1000):
        if isinstance(cache, _ExpiryCache):
            cache.put(key, value, limit)
            return
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)

    @staticmethod
    def _is_usd_anchored_usdc_perp(row) -> bool:
        if row.original_quote_currency != "USDC":
            return False
        from app.services.huice_v23.m03_orderbook_fx_and_mt_router import (
            USD_ANCHORED_USDC_MARGIN_EXCHANGES,
        )

        ex_low = str(getattr(row, "exchange", "") or "").strip().lower()
        mt_val = getattr(row, "market_type", None)
        is_future = mt_val == MarketType.FUTURE or str(mt_val).lower() == "future"
        return is_future and ex_low in USD_ANCHORED_USDC_MARGIN_EXCHANGES

    def _apply_fx(self, row, now):
        if row.original_quote_currency != "USDC":
            return row
        # Huice v2.3 m03 铁律：Hyperliquid / Lighter 永续盘口标价锚定 USD，严禁乘 USDC/USDT FX 注入 +8~10bp 假溢价；
        # 有效截止期锚定行情自身时间戳以保证未变更快照重复 annotate 的严格确定性
        if self._is_usd_anchored_usdc_perp(row):
            old_bid = row.quote_conversion_bid if row.quote_conversion_source else 1.0
            old_ask = row.quote_conversion_ask if row.quote_conversion_source else 1.0
            anchor_ts = utc(row.book_timestamp or row.upstream_timestamp or row.timestamp)
            return row.model_copy(
                update={
                    "bid": row.bid / old_bid if old_bid else row.bid,
                    "ask": row.ask / old_ask if old_ask else row.ask,
                    "quote_conversion_bid": 1.0,
                    "quote_conversion_ask": 1.0,
                    "quote_conversion_rate": 1.0,
                    "quote_conversion_source": "USD-anchored USDC-margin perp (1.0 parity)",
                    "quote_conversion_valid_until": anchor_ts + timedelta(days=365),
                }
            )
        if not self.fx:
            return row
        bid, ask, _observed, expiry = self.fx
        if now >= expiry:
            return row
        old_bid = row.quote_conversion_bid if row.quote_conversion_source else 1
        old_ask = row.quote_conversion_ask if row.quote_conversion_source else 1
        return row.model_copy(
            update={
                "bid": row.bid / old_bid * bid,
                "ask": row.ask / old_ask * ask,
                "quote_conversion_bid": bid,
                "quote_conversion_ask": ask,
                "quote_conversion_rate": (bid + ask) / 2,
                "quote_conversion_source": "Binance public USDCUSDT bookTicker",
                "quote_conversion_valid_until": expiry,
            }
        )

    async def _refresh_fx(self):
        try:
            async with httpx.AsyncClient(timeout=self.settings.review_timeout_seconds) as client:
                response = await client.get(
                    "https://api.binance.com/api/v3/ticker/bookTicker",
                    params={"symbol": "USDCUSDT"},
                )
                response.raise_for_status()
                data = response.json()
            bid, ask = float(data["bidPrice"]), float(data["askPrice"])
            if not 0.5 < bid <= ask < 1.5:
                raise ValueError("invalid USDCUSDT conversion book")
            now = datetime.now(UTC)
            self.fx = (bid, ask, now, now + timedelta(seconds=FX_TTL_SECONDS))
        except Exception:  # noqa: BLE001 - isolate FX lookup failures; CancelledError propagates.
            self.fx_retry_at = datetime.now(UTC) + timedelta(seconds=FX_RETRY_BACKOFF_SECONDS)

    def _start_fx_refresh(self):
        task = asyncio.create_task(self._refresh_fx())
        self.fx_task = task

        def cleanup(completed):
            if self.fx_task is completed:
                self.fx_task = None
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(cleanup)
        return task

    async def _ensure_fx(self, *, min_remaining_seconds: float):
        now = datetime.now(UTC)
        if self.fx is not None and (utc(self.fx[3]) - now).total_seconds() >= min_remaining_seconds:
            return
        if self.fx_task is not None and not self.fx_task.done():
            await asyncio.shield(self.fx_task)
            return
        if now < self.fx_retry_at:
            return
        task = self._start_fx_refresh()
        await asyncio.shield(task)

    def schedule_fx_refresh_if_needed(
        self, annotated_markets, *, min_remaining_seconds: float = 20.0
    ):
        now = datetime.now(UTC)
        if (
            any(
                row.original_quote_currency == "USDC"
                and not self._is_usd_anchored_usdc_perp(row)
                for row in annotated_markets
            )
            and now >= self.fx_retry_at
            and (not self.fx or (utc(self.fx[3]) - now).total_seconds() < min_remaining_seconds)
            and (self.fx_task is None or self.fx_task.done())
        ):
            self._start_fx_refresh()

    def _annotate_base(self, row, now=None):
        now = utc(now or datetime.now(UTC))
        return self._apply_fx(self.registry.annotate(row, now), now)

    def annotate(self, row, now=None):
        result = self._annotate_base(row, now)
        return result.model_copy(
            update={"identity_collision": row.symbol in self.collision_symbols}
        )

    def _cached_book(self, row, now, stale_after):
        # A previous manual review must not turn batch fallback quotes back into
        # executable books during ordinary collection. Fresh manual reviews use
        # _book_row directly and retain their explicit REST qualification path.
        if row.exchange == "gate" and row.quote_time_source == "received_batch":
            return row
        try:
            cached = self.books.get(MarketKey.from_snapshot(row).key)
        except ValueError:
            return row
        if not cached:
            return row
        book, revision, fingerprint, fx_bid, fx_ask = cached
        if (
            revision != row.binding_revision
            or fingerprint != row.binding_fingerprint
            or (now - utc(book.timestamp)).total_seconds() > stale_after
        ):
            return row
        if (fx_bid, fx_ask) != (row.quote_conversion_bid, row.quote_conversion_ask):
            return row
        if row.exchange == "gate" and row.quote_time_source == "ws":
            quote_time = row.upstream_timestamp
            if quote_time is None or utc(book.timestamp) <= utc(quote_time):
                return row
        return self._book_row(row, book)

    @staticmethod
    def _book_row(row, book):
        return row.model_copy(
            update={
                "bid": book.bids[0].price,
                "ask": book.asks[0].price,
                "bid_size": book.bids[0].size,
                "ask_size": book.asks[0].size,
                "book_timestamp": book.timestamp,
                "quote_time_source": book.timestamp_source,
                "upstream_timestamp": book.timestamp,
                "quote_kind": "book",
                "is_estimated": False,
                "estimated_fields": [f for f in row.estimated_fields if f not in {"bid", "ask"}],
                "data_source": (row.data_source or row.exchange) + " + exact l2Book",
            }
        )

    async def prepare(self, markets, risk):
        budget = YieldBudget()
        now = datetime.now(UTC)
        prepared_fx = self.fx
        # A registry's bindings are immutable, but replace() changes its reference.
        # Copy the reader so every row in an attempt sees the same mapping/mode.
        for attempt in range(3):
            epoch = self._mutation_epoch
            registry = copy(self.registry)
            cooperative = attempt < 2
            unknown = []
            market_keys = []
            discovered = self.discovered.copy()
            for row in markets:
                if cooperative:
                    await budget.maybe_yield()
                try:
                    key = MarketKey.from_snapshot(row).key
                except ValueError:
                    market_keys.append(None)
                    continue
                market_keys.append(key)
                if key not in discovered:
                    unknown.append(row)
                    discovered.add(key)
            annotated = []
            assets_by_symbol = {}
            kinds_by_symbol = {}
            for row in markets:
                if cooperative:
                    await budget.maybe_yield()
                row = self._cached_book(
                    self._apply_fx(registry.annotate(row, now), now),
                    now, risk.stale_after_seconds,
                )
                annotated.append(row)
                if row.asset_id:
                    assets_by_symbol.setdefault(row.symbol, set()).add(row.asset_id)
                if row.asset_kind:
                    kinds_by_symbol.setdefault(row.symbol, set()).add(row.asset_kind)
            if epoch != self._mutation_epoch:
                continue
            collision_symbols = set()
            for symbol, assets in assets_by_symbol.items():
                if cooperative:
                    await budget.maybe_yield()
                if len(assets) > 1:
                    collision_symbols.add(symbol)
            for symbol, kinds in kinds_by_symbol.items():
                if cooperative:
                    await budget.maybe_yield()
                if len(kinds) > 1:
                    collision_symbols.add(symbol)
            for index, row in enumerate(annotated):
                if cooperative:
                    await budget.maybe_yield()
                collision = row.symbol in collision_symbols
                if row.identity_collision != collision:
                    annotated[index] = row.model_copy(update={"identity_collision": collision})
            # Nothing shared or persistent is changed by a discarded attempt.
            # Attempt three has no awaits, so a mapping refresh cannot interrupt it.
            if epoch == self._mutation_epoch:
                break
        self.reviews.prune(lambda result: result.expires_at <= now)
        self.discovered = discovered
        if unknown:
            await self.repository.discover(unknown)
        # Discovery performs I/O after accepting the snapshot. Fail closed if a
        # refresh ran there; never publish collisions or invalidate from that epoch.
        if epoch != self._mutation_epoch:
            raise ValueError("mapping changed during preparation")
        self._prepared_rows = {}
        self.collision_symbols = collision_symbols
        if self.collision_symbols:
            from app.services.spread_engine import opportunity_id, pair_allowed

            invalid = set()
            for symbol in self.collision_symbols:
                if cooperative:
                    await budget.maybe_yield()
                    if epoch != self._mutation_epoch:
                        raise ValueError("mapping changed during preparation")
                collision_rows = [row for row in annotated if row.symbol == symbol and row.asset_id]
                for a, b in combinations(collision_rows, 2):
                    if cooperative:
                        await budget.maybe_yield()
                        if epoch != self._mutation_epoch:
                            raise ValueError("mapping changed during preparation")
                    if a.asset_id == b.asset_id:
                        continue
                    for first, second in ((a, b), (b, a)):
                        for mode in ("SF", "FF", "SS"):
                            if pair_allowed(mode, first, second):
                                invalid.add(opportunity_id(mode, symbol, first, second))
            fresh_invalid = invalid - self.invalidated_ids
            if fresh_invalid:
                await self.repository.invalidate_opportunities(fresh_invalid)
                self.invalidated_ids.update(fresh_invalid)
        if epoch != self._mutation_epoch:
            raise ValueError("mapping changed during preparation")
        if (
            any(row.original_quote_currency == "USDC" for row in annotated)
            and now >= self.fx_retry_at
            and (not self.fx or (self.fx[3] - now).total_seconds() < 5)
            and (self.fx_task is None or self.fx_task.done())
        ):
            self.fx_task = asyncio.create_task(self._refresh_fx())
        groups = {}
        for row in annotated:
            if row.identity_status == "verified" and row.unit_status == "verified" and row.asset_id:
                groups.setdefault(row.asset_id, []).append(row)
            elif self.settings.mode == "shadow" and not row.identity_collision:
                groups.setdefault("unverified:" + row.symbol, []).append(row)
        if self.settings.mode == "shadow":
            for row in annotated:
                key = "unverified:" + row.symbol
                if (
                    row.identity_status == "verified"
                    and key in groups
                    and not row.identity_collision
                ):
                    groups[key].append(row)
        candidates = []
        for legs in groups.values():
            for a, b in combinations(legs, 2):
                if cooperative:
                    await budget.maybe_yield()
                    if epoch != self._mutation_epoch:
                        raise ValueError("mapping changed during preparation")
                if a.exchange == b.exchange and a.market_type == b.market_type:
                    continue
                spread = abs(2 * (b.bid - a.ask) / (b.bid + a.ask) * 100)
                if (
                    a.quote_kind == "reference"
                    or b.quote_kind == "reference"
                    or spread >= risk.huge_spread_pct
                ):
                    if (
                        a.market_type == b.market_type
                        and a.bid > b.ask
                        or a.market_type == "future"
                        and b.market_type == "spot"
                    ):
                        a, b = b, a
                    candidates.append((spread, a, b))
        # Limit scheduling, not just concurrent network requests.
        candidates.sort(
            key=lambda item: (
                self.review_attempted.get(self.pair_key(item[1], item[2]), 0),
                -item[0],
            )
        )
        for _, a, b in candidates:
            if len(self.tasks) >= 12:
                break
            key = self.pair_key(a, b)
            cached = self.reviews.get(key)
            if cached and cached.expires_at > now:
                continue
            if self.failures.get(key, now) > now or key in self.tasks:
                continue
            self._bounded_put(self.review_attempted, key, now.timestamp(), limit=5000)
            task = asyncio.create_task(self._background_review(a, b, risk, key))
            self.tasks[key] = task
        self._prepared_epoch = epoch
        self._prepared_rows = {
            id(row): (row, key) for row, key in zip(annotated, market_keys, strict=True)
        }
        self._prepared_fx = prepared_fx
        self._prepared_collision = collision_symbols
        self._discard_stale_market_index()
        return annotated

    @staticmethod
    def pair_key(a, b):
        return (
            MarketKey.from_snapshot(a).key,
            MarketKey.from_snapshot(b).key,
            a.binding_revision,
            b.binding_revision,
            a.binding_fingerprint,
            b.binding_fingerprint,
        )

    async def _background_review(self, a, b, risk, key):
        try:
            result, _, _ = await self.review(a, b, risk, twice=True)
            if self.repository is not None:
                incident_key = str(key)
                last = self._last_incident.get(incident_key)
                now = datetime.now(UTC)
                if last is None or (now - last).total_seconds() >= 60:
                    await self.repository.record_incident(
                        incident_key,
                        "SPREAD_REVIEW",
                        {"reasons": result.reason_codes},
                        "open" if result.blockers else "resolved",
                    )
                    self._last_incident.put(incident_key, now, touch=False)
                    self._last_incident.prune(lambda observed: (now - observed).total_seconds() >= 60)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - isolate a failed background review; no trading side effects.
            self._bounded_put(
                self.failures,
                key,
                datetime.now(UTC)
                + timedelta(seconds=self.settings.review_failure_cooldown_seconds),
            )
        finally:
            self.tasks.pop(key, None)

    async def _fetch_book(self, adapter, symbol, market_type, raw_symbol, limit, *, timeout=None):
        async with self.book_semaphore:
            return await asyncio.wait_for(
                adapter.fetch_order_book(symbol, market_type, raw_symbol, limit), timeout,
            )

    async def _book(self, row):
        adapter = self.adapters.get(row.exchange)
        if adapter is None:
            raise ValueError("missing book adapter")
        book = await self._fetch_book(
            adapter, row.symbol, row.market_type, row.raw_symbol, 20,
            timeout=self.settings.review_timeout_seconds,
        )
        if book is None or not book.bids or not book.asks or book.raw_symbol != row.raw_symbol:
            raise ValueError("book unavailable or exact raw market mismatch")
        bids = sorted(book.bids, key=lambda x: x.price, reverse=True)
        asks = sorted(book.asks, key=lambda x: x.price)
        if bids[0].price >= asks[0].price:
            raise ValueError("crossed book")
        captured = _manual_books.get()
        if captured is not None:
            captured[(row.exchange, str(row.market_type), row.raw_symbol)] = book
        # Adapter snapshots are in their public price units; face-value size
        # conversion is performed by the exchange adapter, as before.
        multiplier = row.symbol_alias_price_multiplier
        fx_bid = row.quote_conversion_bid if row.quote_conversion_source else 1
        fx_ask = row.quote_conversion_ask if row.quote_conversion_source else 1
        normalized = book.model_copy(
            update={
                "bids": [
                    x.model_copy(
                        update={"price": x.price * multiplier * fx_bid, "size": x.size / multiplier}
                    )
                    for x in bids
                ],
                "asks": [
                    x.model_copy(
                        update={"price": x.price * multiplier * fx_ask, "size": x.size / multiplier}
                    )
                    for x in asks
                ],
            }
        )
        # Reviews consume full depth; subsequent cached quotes need only the best levels.
        self._bounded_put(
            self.books,
            MarketKey.from_snapshot(row).key,
            (
                normalized.model_copy(
                    update={"bids": normalized.bids[:1], "asks": normalized.asks[:1]}
                ),
                row.binding_revision,
                row.binding_fingerprint,
                row.quote_conversion_bid,
                row.quote_conversion_ask,
            ),
        )
        return normalized

    async def review(
        self, a, b, risk, *, twice=False, comparison_kind="same_asset",
        fetch_books_when_unverified=False, priority=False,
    ):
        key = (
            *self.pair_key(a, b), comparison_kind, twice, risk.model_dump_json(),
            fetch_books_when_unverified, priority,
        )
        existing = self.review_inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing)
        if len(self.review_inflight) >= 24:
            raise ValueError("review queue is full; retry later")

        async def run():
            async with self.manual_semaphore if priority else self.semaphore:
                return await self._review(
                    a, b, risk, twice=twice, comparison_kind=comparison_kind,
                    fetch_books_when_unverified=fetch_books_when_unverified,
                )

        task = asyncio.create_task(run())
        self.review_inflight[key] = task

        def forget(completed):
            self.review_inflight.pop(key, None)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(forget)
        return await asyncio.shield(task)

    async def _review(
        self, a, b, risk, *, twice=False, comparison_kind="same_asset",
        fetch_books_when_unverified=False,
    ):
        from app.services.spread_engine import build_directional_opportunity

        epoch = self._mutation_epoch
        initial_revisions = (a.binding_revision, b.binding_revision)
        raw_a, raw_b = a, b
        now = datetime.now(UTC)
        needs_usdc_fx = any(
            (ann := self.registry.annotate(row, now)).original_quote_currency == "USDC"
            and not self._is_usd_anchored_usdc_perp(ann)
            for row in (raw_a, raw_b)
        )
        if needs_usdc_fx:
            min_fx_remaining = min(
                45.0, max(12.0, self.settings.review_timeout_seconds * 2 + 2.0)
            )
            await self._ensure_fx(min_remaining_seconds=min_fx_remaining)
        a, b = self.annotate(raw_a), self.annotate(raw_b)
        initial = validate_pair(
            a,
            b,
            comparison_kind=comparison_kind,
            huge_spread_pct=risk.huge_spread_pct,
            stale_after_seconds=risk.stale_after_seconds,
            max_leg_time_skew_seconds=self.settings.max_leg_time_skew_seconds,
        )
        hard = {
            "ASSET_IDENTITY_UNVERIFIED",
            "ASSET_IDENTITY_CONFLICT",
            "UNIT_UNVERIFIED",
            "DEX_IDENTITY_CONFLICT",
            "DIFFERENT_UNDERLYING_ASSET",
            "QUOTE_CONVERSION_UNVERIFIED",
            "INCOMPATIBLE_CONTRACT_SPEC",
        }
        blocking = hard.intersection(initial.reason_codes)
        if self.settings.mode == "shadow" and initial.identity_relation not in {
            "different",
            "conflict",
        }:
            blocking -= {"ASSET_IDENTITY_UNVERIFIED", "UNIT_UNVERIFIED"}
        # Manual previews may refresh quotes for unknown identities, but the
        # final validation still retains every identity/unit blocker.
        if fetch_books_when_unverified:
            blocking -= {"ASSET_IDENTITY_UNVERIFIED", "UNIT_UNVERIFIED"}
        if blocking:
            return initial, a, b
        if any(initial_revisions) and initial_revisions != (a.binding_revision, b.binding_revision):
            from app.models.market_identity import ValidationIssue

            initial.blockers.append(
                ValidationIssue(code="MAPPING_CHANGED", message="映射已改变，请重新预览")
            )
            initial.capabilities.manual_card = initial.capabilities.automatic_card = False
            return initial, a, b
        passes = 2 if twice or initial.anomaly_status == "pending_review" else 1
        for index in range(passes):
            if index:
                await asyncio.sleep(1)
                if needs_usdc_fx:
                    loop_now = datetime.now(UTC)
                    leg_expiries = [
                        row.quote_conversion_valid_until
                        for row in (a, b)
                        if row.original_quote_currency == "USDC"
                        and not self._is_usd_anchored_usdc_perp(row)
                    ]
                    fx_low = (
                        not self.fx
                        or (utc(self.fx[3]) - loop_now).total_seconds() < 10.0
                        or any(
                            exp is None or (utc(exp) - loop_now).total_seconds() < 10.0
                            for exp in leg_expiries
                        )
                    )
                    if fx_low:
                        await self._ensure_fx(min_remaining_seconds=15.0)
                    now_after = datetime.now(UTC)
                    fx_changed = (
                        self.fx is not None
                        and utc(self.fx[3]) > now_after
                        and any(
                            (
                                row.quote_conversion_bid,
                                row.quote_conversion_ask,
                                row.quote_conversion_valid_until,
                            )
                            != (self.fx[0], self.fx[1], self.fx[3])
                            for row in (a, b)
                            if row.original_quote_currency == "USDC"
                            and not self._is_usd_anchored_usdc_perp(row)
                        )
                    )
                    if fx_low or fx_changed:
                        a, b = self.annotate(raw_a), self.annotate(raw_b)
            first, second = await asyncio.gather(self._book(a), self._book(b))
            a, b = self._book_row(a, first), self._book_row(b, second)
            result = validate_pair(
                a,
                b,
                comparison_kind=comparison_kind,
                review_passed=True,
                huge_spread_pct=risk.huge_spread_pct,
                stale_after_seconds=risk.stale_after_seconds,
                max_leg_time_skew_seconds=self.settings.max_leg_time_skew_seconds,
            )
            blocking_codes = set(result.reason_codes)
            if self.settings.mode == "shadow" and result.identity_relation not in {
                "different",
                "conflict",
            }:
                blocking_codes -= {"ASSET_IDENTITY_UNVERIFIED", "UNIT_UNVERIFIED"}
            if blocking_codes:
                return result, a, b
            mode = (
                "SS"
                if a.market_type == b.market_type == "spot"
                else "FF"
                if a.market_type == b.market_type == "future"
                else "SF"
            )
            opp = build_directional_opportunity(a, b, mode=mode)
            # Reuse the existing depth fill implementation, with already-fetched
            # normalized books and no extra network requests or side effects.
            books = {
                (a.exchange, str(a.market_type), a.raw_symbol): first.model_copy(
                    update={"price_multiplier_applied": True}
                ),
                (b.exchange, str(b.market_type), b.raw_symbol): second.model_copy(
                    update={"price_multiplier_applied": True}
                ),
            }
            validator = OrderBookDepthValidator([_BookAdapter(a, books), _BookAdapter(b, books)])
            depth = await validator.validate(
                opp, risk.model_copy(update={"min_effective_open_pct": -1e9})
            )
            if not depth.passed:
                from app.models.market_identity import ValidationIssue

                result.blockers.append(
                    ValidationIssue(code="DEPTH_UNCONFIRMED", message="；".join(depth.blockers))
                )
                result.capabilities.same_asset_opportunity = result.capabilities.strategy_alert = (
                    False
                )
                result.capabilities.manual_card = result.capabilities.automatic_card = False
                return result, a, b
        if epoch != self._mutation_epoch:
            raise ValueError("mapping changed during review")
        result.expires_at = min(
            result.expires_at,
            datetime.now(UTC) + timedelta(seconds=self.settings.review_ttl_seconds),
        )
        result.registry_revision = self._mutation_epoch
        self._bounded_put(self.reviews, self.pair_key(a, b), result)
        return result, a, b

    def validate(self, a, b, risk=None, *, comparison_kind="same_asset", annotated=False):
        risk = risk or RiskSettings()
        now = datetime.now(UTC)
        prepared_a = self._prepared_rows.get(id(a)) if annotated else None
        prepared_b = self._prepared_rows.get(id(b)) if annotated else None
        reuse = (
            annotated
            and self._prepared_epoch == self._mutation_epoch
            and self._prepared_fx == self.fx
            and self.collision_symbols is self._prepared_collision
            and prepared_a is not None and prepared_a[0] is a and prepared_a[1] is not None
            and prepared_b is not None and prepared_b[0] is b and prepared_b[1] is not None
            and (a.identity_status != "verified" or not a.binding_valid_until
                 or utc(a.binding_valid_until) > now)
            and (b.identity_status != "verified" or not b.binding_valid_until
                 or utc(b.binding_valid_until) > now)
        )
        if reuse:
            # prepare already validated these exact immutable market identities.
            # Reuse their encoded keys as well as their annotations.
            key = (prepared_a[1], prepared_b[1], a.binding_revision, b.binding_revision,
                   a.binding_fingerprint, b.binding_fingerprint)
        else:
            a, b = self.annotate(a, now), self.annotate(b, now)
            key = self.pair_key(a, b)
        cached = self.reviews.get(key)
        # Cached depth reviews can qualify only that exact sampled quote.
        fingerprint = pair_validation.quote_fingerprint(a, b)
        cached_blockers = set(cached.reason_codes) if cached else set()
        if self.settings.mode == "shadow":
            cached_blockers -= {"ASSET_IDENTITY_UNVERIFIED", "UNIT_UNVERIFIED"}
        passed = bool(
            cached
            and cached.expires_at > now
            and cached.quote_fingerprint == fingerprint
            and not cached_blockers
        )
        result = validate_pair(
            a,
            b,
            now=now,
            comparison_kind=comparison_kind,
            huge_spread_pct=risk.huge_spread_pct,
            stale_after_seconds=risk.stale_after_seconds,
            max_leg_time_skew_seconds=self.settings.max_leg_time_skew_seconds,
            review_passed=passed,
            quote_fingerprint=fingerprint,
        )
        result.registry_revision = self._mutation_epoch
        return result

    def _discard_stale_market_index(self):
        if (self._market_index_cache is not None
                and self._market_index_cache[0] != (
                    self.store.generation, self.store.markets_version,
                )):
            self._market_index_cache = None
            self._market_legs_cache = {}

    def _market_index(self):
        version = (self.store.generation, self.store.markets_version)
        if self._market_index_cache is not None and self._market_index_cache[0] == version:
            return self._market_index_cache[1]
        result = {}
        for row in self.store.get_all_markets():
            prepared = self._prepared_rows.get(id(row))
            if prepared is not None and prepared[0] is row:
                key = prepared[1]
                if key is None:
                    continue
            else:
                try:
                    key = MarketKey.from_snapshot(row).key
                except ValueError:
                    continue
            previous = result.get(key)
            if previous is None or row.timestamp > previous.timestamp:
                result[key] = row
        self._market_index_cache = (version, result)
        self._market_legs_cache = {
            (row.exchange, row.market_type, row.raw_symbol, row.dex): row
            for row in result.values()
        }
        return result

    def _opportunity_legs(self, opportunity, index=None):
        legs = []
        index = self._market_index() if index is None else index
        cache = (self._market_legs_cache if self._market_index_cache is not None
                 and self._market_index_cache[1] is index else None)
        for side in ("buy", "sell"):
            raw = getattr(opportunity, side + "_raw_symbol")
            if not raw:
                raise ValueError("missing exact raw market identity")
            exact = (getattr(opportunity, side + "_exchange"),
                     getattr(opportunity, side + "_market_type"), raw,
                     getattr(opportunity, side + "_dex"))
            row = cache.get(exact) if cache is not None else None
            if row is None:
                key = MarketKey(exchange=exact[0], market_type=exact[1],
                                raw_symbol=exact[2], dex=exact[3])
                row = index.get(key.key)
                # Cache only successful exact resolutions within this snapshot.
                # Bound alternate spellings supplied by manual/API callers too.
                if row is not None and cache is not None and len(cache) < 2 * len(index):
                    cache[exact] = row
            if row is None:
                raise ValueError("exact live market is not available")
            legs.append(row)
        return legs

    async def qualify_opportunity(
        self, opportunity, risk, *, fresh=False, fetch_books_when_unverified=False, priority=False,
    ):
        a, b = self._opportunity_legs(opportunity)
        if fresh:
            result, a, b = await self.review(
                a, b, risk, comparison_kind=opportunity.comparison_kind,
                fetch_books_when_unverified=fetch_books_when_unverified,
                priority=priority,
            )
        else:
            result = self.validate(a, b, risk, comparison_kind=opportunity.comparison_kind)
        return result, a, b

    def _filter_opportunities(self, opportunities, risk, stats):
        """One shared business path; yield once per input, including rejected rows."""
        index = None
        now = datetime.now(UTC)
        for item in opportunities:
            if (
                item.validation is not None
                and item.validation.registry_revision == self._mutation_epoch
                and item.validation.expires_at > now
            ):
                if (
                    not self.should_enforce(item.validation)
                    or item.validation.capabilities.strategy_alert
                ):
                    yield item
                else:
                    yield None
                continue
            try:
                if index is None:
                    index = self._market_index()
                a, b = self._opportunity_legs(item, index)
                stats[0] += 1
                validation = self.validate(
                    a, b, risk, comparison_kind=item.comparison_kind, annotated=True,
                )
            except ValueError:
                yield None
                continue
            enforce = self.should_enforce(validation)
            if enforce and not validation.capabilities.strategy_alert:
                yield None
                continue
            yield item.model_copy(
                update={
                    "validation": validation,
                    "identity_enforced": enforce,
                }
            )

    def filter_opportunities(self, opportunities, risk):
        self._discard_stale_market_index()
        stats = [0]
        result = [item for item in self._filter_opportunities(opportunities, risk, stats)
                  if item is not None]
        self.last_filter_recomputed = stats[0]
        return result

    async def filter_opportunities_async(self, opportunities, risk, budget=None):
        self._discard_stale_market_index()
        budget = budget or YieldBudget()
        epoch = self._mutation_epoch
        version = (self.store.generation, self.store.markets_version)
        result = []
        stats = [0]
        for item in self._filter_opportunities(opportunities, risk, stats):
            if item is not None:
                result.append(item)
            await budget.maybe_yield()
            # Never return a partially qualified batch spanning a binding/snapshot update.
            if (epoch != self._mutation_epoch
                    or version != (self.store.generation, self.store.markets_version)):
                self.last_filter_recomputed = stats[0]
                raise AlertFilterChanged("mapping or snapshot changed during alert filtering")
        self.last_filter_recomputed = stats[0]
        return result

    def coverage(self, markets=None):
        rows = [
            self.annotate(row)
            for row in (markets if markets is not None else self.store.get_all_markets())
        ]
        states = Counter(row.identity_status for row in rows)
        return {
            "mode": self.settings.mode,
            "markets": len(rows),
            "verified": states["verified"],
            "pending": states["pending"],
            "conflict": states["conflict"],
            "expired": states["expired"],
            "reference_quotes": sum(row.quote_kind != "book" for row in rows),
            "review_jobs": len(self.tasks),
            "book_cache": len(self.books),
            "fx_available": bool(self.fx and self.fx[3] > datetime.now(UTC)),
        }

    def audit_cards(self, cards):
        from app.models.market import MarketType
        from app.models.pair_spread import normalize_pair_spread_symbol
        from app.services.pair_validation import validate_pair

        rows = self.store.get_all_markets()
        results = []
        for card in cards:
            if not isinstance(card, dict):
                continue
            name = str(card.get("name") or "")
            kind = str(card.get("type") or "FF").upper()
            bases = astro_pair_bases(card)
            matched, errors = [], []
            if bases is None:
                errors.append("卡片标的无法解析")
            for index, base in enumerate(bases or ()):
                side = ("a", "b")[index]
                route = str(card.get("buyEx" if index == 0 else "sellEx") or "").removeprefix("gc-")
                exchange = {"hl": "hyperliquid", "bitgetr": "bitget"}.get(route, route)
                market_type = (
                    MarketType.SPOT
                    if index < len(kind) and kind[index] == "S"
                    else MarketType.FUTURE
                )
                dex = card.get(side + "EffectiveHlDex") or card.get(side + "HlDex")
                try:
                    symbol = normalize_pair_spread_symbol(base)
                except ValueError:
                    errors.append("卡片标的无法解析")
                    continue
                candidates = [
                    m
                    for m in rows
                    if m.exchange == exchange
                    and m.market_type == market_type
                    and symbol in {m.symbol, m.symbol_alias_original_symbol}
                    and (exchange != "hyperliquid" or dex is None or (m.dex or "main") == dex)
                ]
                unique = {MarketKey.from_snapshot(m).key: m for m in candidates}
                if len(unique) != 1:
                    errors.append("原始市场存在歧义或行情缺失")
                else:
                    matched.append(self.annotate(next(iter(unique.values()))))
            same_asset = (
                len(matched) == 2
                and (
                    matched[0].symbol == matched[1].symbol
                    or (bases is not None and bases[0].upper() == bases[1].upper())
                    or (
                        getattr(matched[0], "asset_id", None) is not None
                        and getattr(matched[0], "asset_id", None) == getattr(matched[1], "asset_id", None)
                    )
                )
            )
            validation = (
                validate_pair(
                    *matched,
                    comparison_kind="same_asset" if same_asset else "custom_cross_asset",
                )
                if len(matched) == 2
                else None
            )
            results.append(
                {
                    "card_id": card.get("id"),
                    "card_name": name,
                    "buy_route": card.get("buyEx"),
                    "sell_route": card.get("sellEx"),
                    "reported_enabled": card.get("status", "unknown"),
                    "position_status": "unknown",
                    "markets": [MarketKey.from_snapshot(m).model_dump() for m in matched],
                    "validation": validation,
                    "errors": errors,
                    "action": "read_only",
                }
            )
        return results

    async def aclose(self):
        pending = (
            list(self.tasks.values())
            + list(self.review_inflight.values())
            + ([self.fx_task] if self.fx_task else [])
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

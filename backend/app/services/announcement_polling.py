"""Independent announcement polling with durable source-visibility evidence."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx

from app.runtime.supervisor import beat

if TYPE_CHECKING:
    from app.db.repositories import AnnouncementRepository
    from app.services.announcements import AnnouncementMonitor, AnnouncementProvider, SettingsLoader

logger = logging.getLogger(__name__)
MAX_HISTORY_ENTRIES = 30


def poll_state_key(provider: AnnouncementProvider) -> str:
    return f"poll:{provider.exchange}:{type(provider).__name__}"


def _compact_articles(articles: object) -> tuple[str | None, int]:
    if not isinstance(articles, dict) or not articles:
        return None, 0
    canonical = sorted((str(k), "" if v is None else str(v)) for k, v in articles.items())
    digest = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return digest, len(canonical)


def _compact_source_articles(source_articles: object) -> tuple[str | None, dict[str, int]]:
    if not isinstance(source_articles, dict) or not source_articles:
        return None, {}
    canonical: list[tuple[str, list]] = []
    counts: dict[str, int] = {}
    for raw_source, items in sorted(source_articles.items(), key=lambda kv: str(kv[0])):
        source = str(raw_source)
        if isinstance(items, dict):
            normalized = sorted(
                (str(k), "" if v is None else str(v)) for k, v in items.items()
            )
            canonical.append((source, normalized))
            counts[source] = len(normalized)
        elif isinstance(items, set):
            seq = sorted(str(item) for item in items)
            canonical.append((source, seq))
            counts[source] = len(seq)
        elif isinstance(items, (list, tuple)):
            seq = [str(item) for item in items]
            canonical.append((source, seq))
            counts[source] = len(seq)
        else:
            canonical.append((source, []))
            counts[source] = 0
    digest = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return digest, counts


def _poll_signature(observation: dict) -> dict:
    articles_digest, article_count = _compact_articles(observation.get("articles"))
    source_digest, source_counts = _compact_source_articles(observation.get("source_articles"))
    return {
        "status": observation.get("status"),
        "error": observation.get("error"),
        "articles_digest": articles_digest,
        "article_count": article_count,
        "source_articles_digest": source_digest,
        "source_article_counts": source_counts,
        "source_errors": observation.get("source_errors"),
        "localize_error": observation.get("localize_error"),
    }


def _normalize_history(raw_history: object) -> list[dict]:
    """清理坏条目并将升级前存量旧版大体积 history 就地压缩为紧凑摘要。"""
    if not isinstance(raw_history, list):
        return []
    normalized: list[dict] = []
    for item in raw_history[-MAX_HISTORY_ENTRIES:]:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        result = entry.get("result")
        if isinstance(result, dict) and ("articles" in result or "source_articles" in result):
            entry["result"] = _poll_signature(result)
        normalized.append(entry)
    return normalized


def _merge_poll_state(
    previous: dict | None, provider: AnnouncementProvider, observation: dict,
) -> tuple[dict, bool]:
    """合并单次轮询观测到紧凑状态；返回 `(state, signature_changed)`。"""
    history = _normalize_history((previous or {}).get("history"))
    signature = _poll_signature(observation)
    changed = not (history and history[-1].get("result") == signature)
    if not changed:
        last = dict(history[-1])
        last["last_at"] = observation["finished_at"]
        last["polls"] = int(last.get("polls", 0)) + 1
        history[-1] = last
    else:
        history.append({
            "first_at": observation["started_at"],
            "last_at": observation["finished_at"],
            "polls": 1,
            "result": signature,
        })
    state = {
        "exchange": provider.exchange,
        "provider": type(provider).__name__,
        "latest": observation,
        "history": history[-MAX_HISTORY_ENTRIES:],
    }
    return state, changed


async def _record_poll(
    repository: AnnouncementRepository, provider: AnnouncementProvider, observation: dict,
) -> None:
    key = poll_state_key(provider)
    previous = await repository.get_provider_state(key) or {}
    state, _ = _merge_poll_state(previous, provider, observation)
    await repository.set_provider_state(key, state)


async def _wait(stop_event: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=max(0.001, seconds))
    except TimeoutError:
        pass


async def run_announcement_sources(
    providers: list[AnnouncementProvider], monitor: AnnouncementMonitor,
    settings_loader: SettingsLoader, stop_event: asyncio.Event, *,
    min_interval_seconds: float = 30.0, fetch_timeout_seconds: float = 20.0,
    localize_timeout_seconds: float = 3.0, unchanged_flush_seconds: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    # 共享连接上串行化各源状态落盘，防止停机并发刷新触发 SQLite 事务冲突。
    state_write_lock = asyncio.Lock()

    async def poll_source(provider: AnnouncementProvider) -> None:
        # Keep discovery and optional translation failures independent, per provider.
        failures: dict[str, tuple[type[Exception], int | None, int]] = {}
        state_key = poll_state_key(provider)
        cached_state: dict | None = None
        state_loaded = False
        last_flushed_at: float | None = None
        dirty = False
        pending_urgent_flush = False

        async def flush_state(state: dict) -> None:
            nonlocal last_flushed_at, dirty, pending_urgent_flush
            async with state_write_lock:
                await monitor.repository.set_provider_state(state_key, state)
            last_flushed_at = clock()
            dirty = False
            pending_urgent_flush = False

        def log_failure(stage: str, exc: Exception) -> None:
            status_code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            signature = (type(exc), status_code)
            previous = failures.get(stage)
            count = previous[2] + 1 if previous else 1
            failures[stage] = (*signature, count)
            logger.warning(
                "Announcement %s failed provider=%s error=%s consecutive_failures=%d",
                stage, type(provider).__name__, type(exc).__name__, count,
            )

        def log_recovery(stage: str) -> None:
            previous = failures.pop(stage, None)
            if previous is not None:
                logger.info("Announcement %s recovered after %d failures provider=%s",
                            stage, previous[2], type(provider).__name__)

        try:
            while not stop_event.is_set():
                started = clock()
                interval = min_interval_seconds
                observation = {"started_at": datetime.now(UTC).isoformat()}
                active = False
                try:
                    settings = await settings_loader()
                    interval = max(min_interval_seconds, float(settings.poll_interval_seconds))
                    active = settings.enabled and provider.exchange in settings.record_exchanges
                    if provider.exchange == "eqn":
                        interval = max(5.0, float(provider.poll_interval_seconds))
                        active = settings.enabled and provider.enabled
                    if active:
                        bootstrap = not await monitor.repository.has_any()
                        fetch_start = clock()
                        try:
                            async with asyncio.timeout(fetch_timeout_seconds):
                                rows = await provider.fetch_headlines()
                        finally:
                            observation["source_articles"] = getattr(provider, "last_source_articles", {})
                            observation["source_errors"] = getattr(provider, "last_source_errors", {})
                        observation["fetch_seconds"] = round(clock() - fetch_start, 3)
                        observation["articles"] = {
                            row.announcement_id: row.published_at.isoformat() for row in rows
                        }
                        localize_start = clock()
                        localize = getattr(provider, "localize", None)
                        if localize:
                            try:
                                async with asyncio.timeout(localize_timeout_seconds):
                                    rows = await localize(rows)
                            except Exception as exc:  # noqa: BLE001 - logged by log_failure below
                                # Translation is optional; never discard discovered headlines.
                                observation["localize_error"] = type(exc).__name__
                                log_failure("localization", exc)
                            else:
                                log_recovery("localization")
                        observation["localize_seconds"] = round(clock() - localize_start, 3)
                        process_start = clock()
                        created = await monitor.process(rows, settings, bootstrap=bootstrap)
                        observation.update({
                            "status": "ok", "row_count": len(rows), "new_count": len(created),
                            "process_seconds": round(clock() - process_start, 3),
                        })
                        log_recovery("poll")
                except Exception as exc:  # noqa: BLE001 - logged by log_failure below
                    observation.update({"status": "error", "error": type(exc).__name__})
                    log_failure("poll", exc)
                if active:
                    observation.update({"finished_at": datetime.now(UTC).isoformat(),
                                        "total_seconds": round(clock() - started, 3)})
                    try:
                        if not state_loaded:
                            # 首次读库失败时保留 state_loaded=False 并跳过覆写，防止清空存量历史。
                            cached_state = await monitor.repository.get_provider_state(state_key) or {}
                            state_loaded = True
                        cached_state, changed = _merge_poll_state(cached_state, provider, observation)
                        dirty = True
                        if changed or int(observation.get("new_count") or 0) > 0:
                            pending_urgent_flush = True
                        now_mono = clock()
                        should_flush = (
                            unchanged_flush_seconds <= 0
                            or last_flushed_at is None
                            or pending_urgent_flush
                            or (now_mono - last_flushed_at) >= unchanged_flush_seconds
                        )
                        if should_flush:
                            await flush_state(cached_state)
                    except Exception:
                        # Diagnostics must never prevent subsequent announcement polls.
                        logger.exception("Failed to record announcement poll evidence")
                beat("announcement-loop", ok=observation.get("status") != "error")
                await _wait(stop_event, interval - (clock() - started))
        finally:
            if dirty and state_loaded and cached_state is not None:
                try:
                    async with asyncio.timeout(2.0):
                        await flush_state(cached_state)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to flush announcement poll state on shutdown: %s", type(exc).__name__)

    async def poll_reminders() -> None:
        # One owner avoids concurrent duplicate reminder sends across sources.
        while not stop_event.is_set():
            interval = min_interval_seconds
            try:
                settings = await settings_loader()
                interval = max(min_interval_seconds, float(settings.poll_interval_seconds))
                if settings.enabled:
                    await monitor.process_due_event_reminders(settings)
            except Exception:
                beat("announcement-loop", ok=False)
                logger.exception("Announcement event reminder loop failed")
            else:
                beat("announcement-loop", ok=True)
            await _wait(stop_event, interval)

    tasks = [asyncio.create_task(poll_source(provider)) for provider in providers]
    tasks.append(asyncio.create_task(poll_reminders()))
    try:
        await stop_event.wait()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

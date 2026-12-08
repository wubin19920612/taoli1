from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.announcement import AnnouncementKind, AnnouncementSettings, ExchangeAnnouncement
from app.services import announcement_polling


def _article(article_id: str, exchange: str = "binance") -> ExchangeAnnouncement:
    now = datetime(2026, 12, 8, 1, 0, tzinfo=UTC)
    return ExchangeAnnouncement(
        exchange=exchange,
        source="binance-cms-announcements",
        announcement_id=article_id,
        kind=AnnouncementKind.LISTING,
        title=f"Listing {article_id}",
        url=f"https://example.com/{article_id}",
        category="new-crypto-listing",
        published_at=now,
        fetched_at=now,
    )


class _DummyProvider:
    def __init__(self, batches: list[list[ExchangeAnnouncement]], exchange: str = "binance") -> None:
        self.exchange = exchange
        self.batches = batches
        self.calls = 0
        self.last_source_articles: dict[str, object] = {}
        self.last_source_errors: dict[str, str] = {}

    async def fetch_headlines(self) -> list[ExchangeAnnouncement]:
        idx = min(self.calls, len(self.batches) - 1)
        self.calls += 1
        rows = self.batches[idx]
        self.last_source_articles = {"feed": [r.announcement_id for r in rows]}
        return rows


@pytest.mark.asyncio
async def test_record_poll_compacts_history_caps_at_30_and_compacts_legacy_entries() -> None:
    saved: dict[str, dict] = {}

    async def get_state(key: str):
        return saved.get(key)

    async def set_state(key: str, state: dict):
        saved[key] = state

    repo = SimpleNamespace(get_provider_state=get_state, set_provider_state=set_state)
    provider = _DummyProvider([[]])
    # 预置存量旧版大体积 history 条目，验证升级后首次写入即就地压缩。
    saved[announcement_polling.poll_state_key(provider)] = {
        "exchange": "binance",
        "provider": "_DummyProvider",
        "latest": {},
        "history": [
            {
                "first_at": "2026-12-07T00:00:00+00:00",
                "last_at": "2026-12-07T00:01:00+00:00",
                "polls": 5,
                "result": {
                    "status": "ok",
                    "articles": {"legacy-1": "2026-12-07T00:00:00+00:00"},
                    "source_articles": {"feed": ["legacy-1"]},
                    "source_errors": {},
                },
            },
            "corrupted-non-dict",
        ],
    }

    for i in range(45):
        obs = {
            "started_at": f"2026-12-08T00:{i:02d}:00+00:00",
            "finished_at": f"2026-12-08T00:{i:02d}:01+00:00",
            "status": "ok",
            "articles": {f"art-{i}-{j}": "2026-12-08T00:00:00+00:00" for j in range(50)},
            "source_articles": {"feed": [f"art-{i}-{j}" for j in range(50)]},
            "source_errors": {},
        }
        await announcement_polling._record_poll(repo, provider, obs)

    state = saved[announcement_polling.poll_state_key(provider)]
    assert len(state["history"]) == announcement_polling.MAX_HISTORY_ENTRIES == 30
    assert len(state["latest"]["articles"]) == 50
    assert len(state["latest"]["source_articles"]["feed"]) == 50
    for entry in state["history"]:
        result = entry["result"]
        assert "articles" not in result
        assert "source_articles" not in result
        assert isinstance(result["articles_digest"], str) and len(result["articles_digest"]) == 16
        assert result["article_count"] == 50
        assert isinstance(result["source_articles_digest"], str) and len(result["source_articles_digest"]) == 16
        assert result["source_article_counts"] == {"feed": 50}
    assert len(json.dumps(state["history"])) < 15_000


def test_compact_source_articles_handles_eqn_nested_dicts_and_sets() -> None:
    eqn_v1 = {
        "binance": {"101": "2026-12-08T00:00:00+00:00", "102": "2026-12-08T00:01:00+00:00"},
        "korea": {"201": "2026-12-08T00:02:00+00:00"},
    }
    eqn_v2 = {
        "binance": {"101": "2026-12-08T00:00:00+00:00", "103": "2026-12-08T00:03:00+00:00"},
        "korea": {"201": "2026-12-08T00:02:00+00:00"},
    }
    d1, c1 = announcement_polling._compact_source_articles(eqn_v1)
    d2, c2 = announcement_polling._compact_source_articles(eqn_v2)
    assert c1 == {"binance": 2, "korea": 1}
    assert c2 == {"binance": 2, "korea": 1}
    assert d1 is not None and d2 is not None and d1 != d2

    ds1, cs1 = announcement_polling._compact_source_articles({"ch": {"b", "a"}})
    ds2, cs2 = announcement_polling._compact_source_articles({"ch": {"a", "b"}})
    assert cs1 == cs2 == {"ch": 2}
    assert ds1 == ds2


@pytest.mark.asyncio
async def test_unchanged_flush_throttles_redundant_writes_and_retries_urgent_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]

    batch_a = [_article("a1"), _article("a2")]
    batch_b = [_article("a1"), _article("a2"), _article("a3")]
    # 第 1 轮首次落盘；第 2-3 轮不变跳过；第 4 轮推进 +130s 周期落盘；
    # 第 5 轮集合变化但模拟写盘瞬时失败；第 6 轮不变仍应因 pending_urgent_flush 立即补写；
    # 第 7 轮不变跳过，退出时由 finally 刷脏态。
    provider = _DummyProvider([batch_a, batch_a, batch_a, batch_a, batch_b, batch_b, batch_b])
    stop = asyncio.Event()
    writes: list[dict] = []
    reads = 0
    fail_next_write = [False]
    stored: dict[str, dict] = {}

    async def get_state(key: str):
        nonlocal reads
        reads += 1
        return stored.get(key)

    async def set_state(key: str, state: dict):
        if fail_next_write[0]:
            fail_next_write[0] = False
            raise RuntimeError("transient sqlite busy")
        stored[key] = json.loads(json.dumps(state))
        writes.append(stored[key])

    repo = SimpleNamespace(
        has_any=AsyncMock(return_value=True),
        get_provider_state=get_state,
        set_provider_state=set_state,
    )
    monitor = SimpleNamespace(
        repository=repo,
        process=AsyncMock(return_value=[]),
        process_due_event_reminders=AsyncMock(),
    )
    settings = AnnouncementSettings(record_exchanges=["binance"])

    async def wait(stop_event: asyncio.Event, _seconds: float) -> None:
        if provider.calls == 3:
            clock[0] += 130.0
        elif provider.calls == 4:
            clock[0] += 5.0
            fail_next_write[0] = True
        elif provider.calls >= 7:
            stop_event.set()
            return
        else:
            clock[0] += 5.0
        await asyncio.sleep(0)

    monkeypatch.setattr(announcement_polling, "_wait", wait)
    await asyncio.wait_for(
        announcement_polling.run_announcement_sources(
            [provider],
            monitor,
            AsyncMock(return_value=settings),
            stop,
            unchanged_flush_seconds=120.0,
            clock=lambda: clock[0],
        ),
        timeout=2.0,
    )

    assert reads == 1
    # 成功写入 4 次：第 1 轮首次 + 第 4 轮超 120s 心跳 + 第 6 轮补写失败的 urgent + 退出刷脏态
    assert len(writes) == 4
    final_history = stored[announcement_polling.poll_state_key(provider)]["history"]
    assert [entry["polls"] for entry in final_history] == [4, 3]


@pytest.mark.asyncio
async def test_initial_read_failure_does_not_overwrite_existing_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _DummyProvider([[_article("a1")]])
    stop = asyncio.Event()
    writes: list[dict] = []

    async def broken_get(_key: str):
        raise RuntimeError("db temporarily unavailable")

    async def set_state(_key: str, state: dict):
        writes.append(state)

    repo = SimpleNamespace(
        has_any=AsyncMock(return_value=True),
        get_provider_state=broken_get,
        set_provider_state=set_state,
    )
    monitor = SimpleNamespace(
        repository=repo,
        process=AsyncMock(return_value=[]),
        process_due_event_reminders=AsyncMock(),
    )
    settings = AnnouncementSettings(record_exchanges=["binance"])

    async def wait(stop_event: asyncio.Event, _seconds: float) -> None:
        if provider.calls >= 2:
            stop_event.set()
            return
        await asyncio.sleep(0)

    monkeypatch.setattr(announcement_polling, "_wait", wait)
    await asyncio.wait_for(
        announcement_polling.run_announcement_sources(
            [provider],
            monitor,
            AsyncMock(return_value=settings),
            stop,
            unchanged_flush_seconds=120.0,
        ),
        timeout=2.0,
    )
    assert writes == []

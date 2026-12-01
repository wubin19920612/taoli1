import asyncio
import os
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import aiosqlite
import pytest

from app.db.ah_close_anchor_repo import (
    AhCloseAnchorEvent,
    AhCloseAnchorRepository,
    AhCloseAnchorState,
)
from app.db.database import connect_database
from app.db.schema import initialize_schema
from app.services.market_sessions import CN_HK_TIMEZONE, cn_hk_session_at, parse_date_csv


def _cst(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}:00").replace(tzinfo=CN_HK_TIMEZONE)


def _assert_anchor(window, anchor_day, target, reopen_day):
    assert window.anchor_date_str == anchor_day
    assert window.anchor_target_cst == _cst(anchor_day, target)
    assert window.anchor_kline_close_utc == _cst(anchor_day, target).astimezone(UTC)
    assert window.anchor_kline_close_utc.tzinfo is UTC
    assert window.next_reopen_exit_cst == _cst(reopen_day, "09:45")
    assert window.next_reopen_hard_deadline_cst == _cst(reopen_day, "10:00")


@pytest.mark.parametrize(
    ("clock", "phase", "anchor_day", "reopen_day"),
    [
        ("08:59", "OFF_HOURS_STRICT", "2026-09-08", "2026-09-09"),
        ("09:00", "PRE_OPEN_SHADOW", "2026-09-08", "2026-09-09"),
        ("09:24", "PRE_OPEN_SHADOW", "2026-09-08", "2026-09-09"),
        ("09:25", "MARKET_OPEN", "2026-09-08", "2026-09-09"),
        ("09:45", "OPEN_EXIT", "2026-09-08", "2026-09-09"),
        ("09:59", "OPEN_EXIT", "2026-09-08", "2026-09-09"),
        ("10:00", "MARKET_OPEN", "2026-09-08", "2026-09-09"),
        ("15:30", "MARKET_OPEN", "2026-09-08", "2026-09-09"),
        ("16:10", "MARKET_OPEN", "2026-09-08", "2026-09-09"),
        ("16:15", "ANCHOR_CAPTURE", "2026-09-09", "2026-09-10"),
        ("16:29", "ANCHOR_CAPTURE", "2026-09-09", "2026-09-10"),
        ("16:30", "OFF_HOURS_STRICT", "2026-09-09", "2026-09-10"),
        ("23:30", "OFF_HOURS_STRICT", "2026-09-09", "2026-09-10"),
    ],
)
def test_regular_hkex_day_phases(clock, phase, anchor_day, reopen_day):
    local = _cst("2026-09-09", clock)
    window = cn_hk_session_at(local.astimezone(UTC))
    assert window.now_cst == local
    assert window.now_cst.tzinfo is CN_HK_TIMEZONE
    assert window.sse_trading_day and window.hkex_trading_day
    assert window.phase == phase
    _assert_anchor(window, anchor_day, "16:15", reopen_day)


@pytest.mark.parametrize(
    ("clock", "sse_open", "hkex_open"),
    [
        ("08:59", False, False),
        ("09:00", False, True),
        ("09:15", True, True),
        ("09:25", False, True),
        ("09:30", True, True),
        ("11:30", False, True),
        ("12:00", False, False),
        ("13:00", True, True),
        ("15:00", False, True),
        ("16:00", False, True),
        ("16:10", False, False),
    ],
)
def test_market_flags_follow_exchange_sessions(clock, sse_open, hkex_open):
    utc = _cst("2026-09-09", clock).astimezone(UTC)
    window = cn_hk_session_at(utc.replace(tzinfo=None))
    assert (window.sse_open, window.hkex_open) == (sse_open, hkex_open)


@pytest.mark.parametrize("weekend", ["2026-09-12", "2026-09-13"])
def test_weekend_keeps_friday_anchor(weekend):
    window = cn_hk_session_at(_cst(weekend, "16:15"))
    assert window.phase == "OFF_HOURS_STRICT"
    assert not any((window.sse_trading_day, window.hkex_trading_day,
                    window.sse_open, window.hkex_open))
    _assert_anchor(window, "2026-09-11", "16:15", "2026-09-14")


def test_exchange_holidays_choose_first_reopen_and_available_close():
    national_day = cn_hk_session_at(_cst("2026-10-01", "16:15"))
    assert national_day.phase == "OFF_HOURS_STRICT"
    _assert_anchor(national_day, "2026-09-30", "16:15", "2026-10-02")

    hkex_only = cn_hk_session_at(_cst("2026-10-02", "16:15"))
    assert not hkex_only.sse_trading_day and hkex_only.hkex_trading_day
    assert hkex_only.phase == "ANCHOR_CAPTURE"
    _assert_anchor(hkex_only, "2026-10-02", "16:15", "2026-10-05")

    good_friday = cn_hk_session_at(_cst("2026-04-03", "15:14"))
    assert good_friday.sse_trading_day and not good_friday.hkex_trading_day
    assert good_friday.phase == "MARKET_OPEN"
    _assert_anchor(good_friday, "2026-04-02", "16:15", "2026-04-03")

    sse_only = cn_hk_session_at(_cst("2026-04-03", "15:15"))
    assert sse_only.phase == "ANCHOR_CAPTURE"
    _assert_anchor(sse_only, "2026-04-03", "15:15", "2026-04-07")
    assert cn_hk_session_at(_cst("2026-04-03", "15:30")).phase == "OFF_HOURS_STRICT"

    both_closed = cn_hk_session_at(_cst("2026-04-06", "09:30"))
    assert both_closed.phase == "OFF_HOURS_STRICT"
    _assert_anchor(both_closed, "2026-04-03", "15:15", "2026-04-07")


def test_hkex_half_day_with_and_without_sse():
    noon = cn_hk_session_at(_cst("2026-12-24", "12:09"))
    assert noon.sse_trading_day and noon.hkex_trading_day
    assert not noon.sse_open and noon.hkex_open
    after_cas = cn_hk_session_at(_cst("2026-12-24", "12:10"))
    assert not after_cas.hkex_open
    assert after_cas.phase == "MARKET_OPEN"
    assert cn_hk_session_at(_cst("2026-12-24", "15:14")).phase == "MARKET_OPEN"

    anchor = cn_hk_session_at(_cst("2026-12-24", "15:15"))
    assert anchor.phase == "ANCHOR_CAPTURE"
    _assert_anchor(anchor, "2026-12-24", "15:15", "2026-12-25")
    assert cn_hk_session_at(_cst("2026-12-24", "15:30")).phase == "OFF_HOURS_STRICT"

    pre_open = cn_hk_session_at(_cst("2027-02-05", "08:59"))
    assert not pre_open.hkex_open
    before_anchor = cn_hk_session_at(_cst("2027-02-05", "12:14"))
    assert before_anchor.phase == "MARKET_OPEN"
    _assert_anchor(before_anchor, "2027-02-04", "16:15", "2027-02-05")

    lunar_eve = cn_hk_session_at(_cst("2027-02-05", "12:15"))
    assert not lunar_eve.sse_trading_day and lunar_eve.hkex_trading_day
    assert lunar_eve.phase == "ANCHOR_CAPTURE"
    _assert_anchor(lunar_eve, "2027-02-05", "12:15", "2027-02-10")
    assert cn_hk_session_at(_cst("2027-02-05", "12:30")).phase == "OFF_HOURS_STRICT"
    assert cn_hk_session_at(_cst("2026-12-31", "15:15")).phase == "ANCHOR_CAPTURE"
    assert cn_hk_session_at(_cst("2027-12-31", "15:15")).phase == "ANCHOR_CAPTURE"


def test_extra_calendar_dates_from_csv(monkeypatch):
    monkeypatch.setenv(
        "TEST_SSE_HOLIDAYS",
        " 2026-09-09, 2026-09-10 , invalid, 2026-02-29, 20260911, 2026-09-09, ",
    )
    monkeypatch.setenv("TEST_HKEX_HOLIDAYS", "2026-09-10")
    monkeypatch.setenv("TEST_HKEX_HALF_DAYS", "2026-09-09, 2026-09-10")

    sse_holidays = parse_date_csv(os.environ["TEST_SSE_HOLIDAYS"])
    hkex_holidays = parse_date_csv(os.environ["TEST_HKEX_HOLIDAYS"])
    hkex_half_days = parse_date_csv(os.environ["TEST_HKEX_HALF_DAYS"])
    assert sse_holidays == frozenset({date(2026, 9, 9), date(2026, 9, 10)})
    assert parse_date_csv("") == frozenset()

    overrides = {
        "sse_extra_holidays": sse_holidays,
        "hkex_extra_holidays": hkex_holidays,
        "hkex_extra_half_days": hkex_half_days,
    }
    window = cn_hk_session_at(_cst("2026-09-09", "12:15"), **overrides)
    assert window.phase == "ANCHOR_CAPTURE"
    assert not window.sse_trading_day and window.hkex_trading_day
    _assert_anchor(window, "2026-09-09", "12:15", "2026-09-11")

    closed = cn_hk_session_at(_cst("2026-09-10", "12:15"), **overrides)
    assert closed.phase == "OFF_HOURS_STRICT"
    assert not closed.hkex_trading_day
    _assert_anchor(closed, "2026-09-09", "12:15", "2026-09-11")


def test_unlisted_year_uses_weekdays():
    window = cn_hk_session_at(_cst("2028-12-25", "16:15"))
    assert window.sse_trading_day and window.hkex_trading_day
    assert window.phase == "ANCHOR_CAPTURE"
    _assert_anchor(window, "2028-12-25", "16:15", "2028-12-26")


@pytest.fixture(params=["autocommit", "app_connection"])
async def db(request):
    if request.param == "autocommit":
        conn = await aiosqlite.connect(":memory:", isolation_level=None)
        conn.row_factory = aiosqlite.Row
    else:
        conn = await connect_database(":memory:")
    try:
        await initialize_schema(conn)
        yield conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_schema_idempotency_and_state_event_round_trip(db):
    repo = AhCloseAnchorRepository(db)
    local = _cst("2026-09-09", "16:15")
    utc = local.astimezone(UTC)
    state = AhCloseAnchorState(
        pair_id="pair-a",
        anchor_date="2026-09-09",
        anchor_target_at=local,
        anchor_captured_at=utc,
        anchor_spread_pct=0.8,
        anchor_leg_a_mid=102,
        anchor_leg_b_mid=101,
        anchor_source="kline",
        state="OPEN",
        episode_id="episode-a",
        episode_anchor_date="2026-09-09",
        episode_anchor_spread_pct=0.8,
        episode_anchor_source="kline",
        signal_dir=1,
        entry_diff_pct=1.2,
        entry_spread_pct=2.0,
        entry_leg_a_mid=103,
        entry_leg_b_mid=101,
        entry_leg_a_vwap=103.1,
        entry_leg_b_vwap=100.9,
        entry_sim_qty_a=2,
        entry_sim_qty_b=3,
        entry_opened_at=utc,
        exit_deadline_at=utc + timedelta(hours=17, minutes=30),
        hard_deadline_at=utc + timedelta(hours=17, minutes=45),
        escalated=True,
        cooldown_until=utc + timedelta(days=1),
        updated_at=utc,
    )
    event = AhCloseAnchorEvent(
        "entry-a", "pair-a", "ENTRY", episode_id="episode-a", direction=1,
        diff_pct=1.2, spread_pct=2.0, anchor_spread_pct=0.8, anchor_source="kline",
        payload_json='{"simulated":true}', notify_required=True,
        delivery_status="pending", created_at=local,
    )
    assert await repo.get_state("pair-a") is None
    assert await repo.save_state_and_event(state, event)
    await initialize_schema(db)
    async with db.execute("SELECT name FROM sqlite_master WHERE name LIKE '%ah_close_anchor%'") as c:
        assert {row[0] for row in await c.fetchall()} >= {
            "ah_close_anchor_state",
            "ah_close_anchor_events",
            "idx_ah_close_anchor_events_pair_time",
            "idx_ah_close_anchor_events_delivery",
        }
    assert not await repo.save_state_and_event(
        replace(state, state="EXITED"), replace(event, payload_json="{}")
    )
    saved_state = await repo.get_state("pair-a")
    # 重复事件键被忽略时不得覆盖原有状态
    assert saved_state == replace(state, anchor_target_at=utc)
    assert saved_state.anchor_target_at.tzinfo is UTC
    saved_events = await repo.list_recent_events("pair-a")
    assert len(saved_events) == 1 and saved_events[0].id is not None
    assert saved_events[0] == replace(event, id=saved_events[0].id, created_at=utc)
    assert saved_events[0].created_at.tzinfo is UTC
    assert await repo.save_state_and_event(replace(state, state="IDLE"))
    assert (await repo.get_state("pair-a")).state == "IDLE"


@pytest.mark.asyncio
async def test_atomic_save_rolls_back_on_event_error_and_serializes_concurrent_writes(db):
    repo = AhCloseAnchorRepository(db)
    other_repo = AhCloseAnchorRepository(db)
    original = AhCloseAnchorState("pair-a")
    assert await repo.save_state_and_event(original)
    await db.execute("""
        CREATE TEMP TRIGGER reject_event BEFORE INSERT ON ah_close_anchor_events
        WHEN NEW.event_type = 'REJECT'
        BEGIN SELECT RAISE(ABORT, 'event rejected'); END
    """)
    with pytest.raises(aiosqlite.IntegrityError, match="event rejected"):
        await repo.save_state_and_event(
            replace(original, state="OPEN"), AhCloseAnchorEvent("rejected", "pair-a", "REJECT")
        )
    assert await repo.get_state("pair-a") == original
    assert await repo.list_recent_events("pair-a") == []
    assert not db.in_transaction

    event = AhCloseAnchorEvent("entry-a", "pair-a", "ENTRY")
    inserted = await asyncio.gather(
        repo.save_state_and_event(replace(original, state="OPEN"), event),
        other_repo.insert_event(event),
    )
    assert sorted(inserted) == [False, True]
    assert (await repo.get_state("pair-a")).state == "OPEN"
    assert len(await repo.list_recent_events("pair-a")) == 1


@pytest.mark.asyncio
async def test_pending_delivery_filters_order_limits_and_status_updates(db):
    repo = AhCloseAnchorRepository(db)
    t0 = datetime(2026, 9, 9, 8, 15, tzinfo=UTC)
    pending = AhCloseAnchorEvent(
        "pending", "a", "ENTRY", notify_required=True, delivery_status="pending", created_at=t0
    )
    for event in (
        pending,
        replace(pending, event_key="failed", delivery_status="failed", created_at=t0 - timedelta(days=1)),
        replace(pending, event_key="other", pair_id="b", created_at=t0 + timedelta(days=1)),
        replace(pending, event_key="silent", notify_required=False),
        replace(pending, event_key="skipped", delivery_status="skipped"),
    ):
        assert await repo.insert_event(event)
    assert not await repo.insert_event(pending)

    assert [e.event_key for e in await repo.list_pending_deliveries()] == [
        "failed", "pending", "other"
    ]
    assert [e.event_key for e in await repo.list_pending_deliveries("a", limit=1)] == ["failed"]

    await repo.update_delivery_status("pending", status="failed", attempts=1, error="timeout")
    failed = (await repo.list_pending_deliveries("a"))[1]
    assert (failed.delivery_status, failed.delivery_attempts, failed.delivery_error) == (
        "failed", 1, "timeout"
    )
    assert failed.delivered_at is None
    delivered = _cst("2026-09-09", "16:35")
    await repo.update_delivery_status("pending", status="delivered", attempts=2, delivered_at=delivered)
    assert [e.event_key for e in await repo.list_pending_deliveries("a")] == ["failed"]
    assert [e.event_key for e in await repo.list_recent_events("a", limit=2)] == ["skipped", "silent"]
    saved = next(e for e in await repo.list_recent_events("a") if e.event_key == "pending")
    assert (saved.delivery_status, saved.delivery_attempts, saved.delivery_error) == (
        "delivered", 2, None
    )
    assert saved.delivered_at == delivered.astimezone(UTC)
    assert saved.delivered_at.tzinfo is UTC


@pytest.mark.asyncio
async def test_utc_encodings_sort_and_prune_at_exact_cutoff(db):
    repo = AhCloseAnchorRepository(db)
    now = datetime(2027, 4, 1, tzinfo=UTC)
    cutoff = now - timedelta(days=90)
    assert await repo.save_state_and_event(AhCloseAnchorState("pair-a", updated_at=cutoff))
    await db.execute(
        "UPDATE ah_close_anchor_state SET updated_at = ? WHERE pair_id = ?",
        (cutoff.isoformat().replace("+00:00", "Z"), "pair-a"),
    )
    assert (await repo.get_state("pair-a")).updated_at.tzinfo is UTC

    for key, time_text in (
        ("cutoff-z", "2027-01-01T00:00:00Z"),
        ("old", "2026-12-31T23:59:59.999999+00:00"),
        ("new", "2027-01-01T00:00:00.000001+00:00"),
        ("cutoff-fraction", "2027-01-01T00:00:00.000000+00:00"),
    ):
        await db.execute(
            """INSERT INTO ah_close_anchor_events
               (event_key, pair_id, event_type, payload_json, notify_required,
                delivery_status, created_at)
               VALUES (?, ?, 'ENTRY', '{}', 1, 'pending', ?)""",
            (key, "pair-a", time_text),
        )
    await db.commit()
    recent = await repo.list_recent_events("pair-a")
    assert [e.event_key for e in recent] == ["new", "cutoff-fraction", "cutoff-z", "old"]
    assert all(e.created_at.tzinfo is UTC for e in recent)
    assert await repo.prune_old_events(now=now) == 1
    assert [e.event_key for e in await repo.list_pending_deliveries("pair-a")] == [
        "cutoff-z", "cutoff-fraction", "new"
    ]
    assert await repo.prune_old_events(now=now) == 0
    assert await repo.prune_old_events(now=now + timedelta(microseconds=1)) == 2
    assert [e.event_key for e in await repo.list_recent_events("pair-a")] == ["new"]

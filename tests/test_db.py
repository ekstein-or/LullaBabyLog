from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.clock import FrozenClock
from agent.db import Database
from agent.models import LogEventArgs
from agent.repository import FamilyRepository

TZ = ZoneInfo("Asia/Jerusalem")
GROUP_ID = -100_100_100


def _feed_args(ts: datetime, ml: float = 130) -> LogEventArgs:
    return LogEventArgs.model_validate(
        {"type": "feed", "ts": ts.isoformat(), "amount_ml": ml, "food": "formula"},
        context={"now": ts},
    )


def _diaper_args(ts: datetime, kind: str = "wet") -> LogEventArgs:
    return LogEventArgs.model_validate(
        {"type": "diaper", "ts": ts.isoformat(), "diaper": kind},
        context={"now": ts},
    )


def _make_backend(tmp_path: Path, fixed: datetime) -> Database:
    db = Database(tmp_path / "x.db", FrozenClock(fixed))
    db.init_schema()
    return db


def _make_db(tmp_path: Path, fixed: datetime) -> FamilyRepository:
    """A family-scoped repository over a fresh migrated DB (the common case)."""
    db = _make_backend(tmp_path, fixed)
    family = db.get_or_create_family(GROUP_ID)
    return FamilyRepository(db, family.id)


def test_init_schema_is_idempotent(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_backend(tmp_path, now)
    db.init_schema()
    db.init_schema()
    assert db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_insert_event_roundtrip(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_db(tmp_path, now)
    event = db.insert_event(baby="baby", logged_by="Dad", args=_feed_args(now))
    assert event.id == 1
    assert event.type == "feed"
    assert event.amount_ml == 130
    assert event.ts == now
    assert event.created_at == now


def test_sql_injection_in_note_does_not_drop_table(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    backend = _make_backend(tmp_path, now)
    family = backend.get_or_create_family(GROUP_ID)
    db = FamilyRepository(backend, family.id)
    payload = "Robert'); DROP TABLE events;--"
    args = LogEventArgs.model_validate(
        {"type": "note", "ts": now.isoformat(), "note": payload},
        context={"now": now},
    )
    event = db.insert_event(baby="baby", logged_by="Mom", args=args)
    assert event.note == payload
    assert (
        backend._conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='events'").fetchone()[
            0
        ]
        == 1
    )


def test_update_event_unknown_column_rejected(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_db(tmp_path, now)
    event = db.insert_event(baby="baby", logged_by="Dad", args=_feed_args(now))
    with pytest.raises(ValueError):
        db.update_event(event.id, {"baby": "hacker"})
    with pytest.raises(ValueError):
        db.update_event(event.id, {"id": 99})


def test_update_event_writes_change(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_db(tmp_path, now)
    event = db.insert_event(baby="baby", logged_by="Dad", args=_feed_args(now))
    updated = db.update_event(event.id, {"amount_ml": 100})
    assert updated.amount_ml == 100
    assert updated.id == event.id


def test_find_last_event_with_filter(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_db(tmp_path, now)
    db.insert_event(baby="baby", logged_by="Dad", args=_feed_args(now))
    db.insert_event(
        baby="baby",
        logged_by="Dad",
        args=_diaper_args(now + timedelta(minutes=10)),
    )
    last_any = db.find_last_event("baby", None)
    assert last_any is not None and last_any.type == "diaper"
    last_feed = db.find_last_event("baby", "feed")
    assert last_feed is not None and last_feed.type == "feed"


def test_find_last_event_none_when_empty(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_db(tmp_path, now)
    assert db.find_last_event("baby", None) is None


def test_dedupe_candidate_within_window(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_db(tmp_path, now)
    db.insert_event(baby="baby", logged_by="Dad", args=_feed_args(now))
    found = db.find_dedupe_candidate(
        "baby", "feed", now + timedelta(minutes=4), timedelta(minutes=5)
    )
    assert found is not None
    miss = db.find_dedupe_candidate(
        "baby", "feed", now + timedelta(minutes=6), timedelta(minutes=5)
    )
    assert miss is None


def test_feed_total_and_count(tmp_path: Path) -> None:
    base = datetime(2026, 5, 28, 8, 0, tzinfo=TZ)
    db = _make_db(tmp_path, base)
    for offset, ml in [(0, 100), (3, 120), (8, 150)]:
        db.insert_event(
            baby="baby",
            logged_by="Dad",
            args=_feed_args(base + timedelta(hours=offset), ml=ml),
        )
    day = base.date()
    assert db.feed_total_ml("baby", day, TZ) == 370
    assert db.count_by_type("baby", day, "feed", TZ) == 3
    assert db.count_by_type("baby", day, "diaper", TZ) == 0


def test_daily_summary_local_day_boundary(tmp_path: Path) -> None:
    db = _make_db(tmp_path, datetime(2026, 5, 28, 0, 0, tzinfo=TZ))
    late_yesterday = datetime(2026, 5, 27, 23, 55, tzinfo=TZ)
    early_today = datetime(2026, 5, 28, 0, 5, tzinfo=TZ)
    db.insert_event(baby="baby", logged_by="Dad", args=_feed_args(late_yesterday))
    db.insert_event(baby="baby", logged_by="Dad", args=_feed_args(early_today))
    today = db.daily_summary("baby", early_today.date(), TZ)
    yesterday = db.daily_summary("baby", late_yesterday.date(), TZ)
    assert len(today) == 1 and today[0].ts == early_today
    assert len(yesterday) == 1 and yesterday[0].ts == late_yesterday


def test_time_since_last_returns_none_when_no_events(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_db(tmp_path, now)
    assert db.time_since_last("baby", "feed") is None


def test_time_since_last_uses_injected_clock(tmp_path: Path) -> None:
    earlier = datetime(2026, 5, 28, 12, 0, tzinfo=TZ)
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    db = _make_db(tmp_path, now)
    db.insert_event(baby="baby", logged_by="Dad", args=_feed_args(earlier))
    delta = db.time_since_last("baby", "feed")
    assert delta == timedelta(hours=2)


def test_sleep_duration_pairs_starts_and_ends(tmp_path: Path) -> None:
    base = datetime(2026, 5, 28, 13, 0, tzinfo=TZ)
    db = _make_db(tmp_path, base)
    starts = [
        datetime(2026, 5, 28, 13, 0, tzinfo=TZ),
        datetime(2026, 5, 28, 16, 0, tzinfo=TZ),
    ]
    ends = [
        datetime(2026, 5, 28, 14, 30, tzinfo=TZ),
        datetime(2026, 5, 28, 17, 0, tzinfo=TZ),
    ]
    for ts in starts:
        args = LogEventArgs.model_validate(
            {"type": "sleep_start", "ts": ts.isoformat()}, context={"now": ts}
        )
        db.insert_event(baby="baby", logged_by="Mom", args=args)
    for ts in ends:
        args = LogEventArgs.model_validate(
            {"type": "sleep_end", "ts": ts.isoformat()}, context={"now": ts}
        )
        db.insert_event(baby="baby", logged_by="Mom", args=args)
    duration = db.sleep_duration("baby", base.date(), TZ)
    assert duration == timedelta(minutes=90) + timedelta(hours=1)


def test_working_memory_roundtrip(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    clock = FrozenClock(now)
    backend = Database(tmp_path / "x.db", clock)
    backend.init_schema()
    family = backend.get_or_create_family(GROUP_ID)
    db = FamilyRepository(backend, family.id)
    for i in range(6):
        clock.set(now + timedelta(seconds=i))
        db.append_working_memory(1, "user", f"msg {i}")
        db.append_working_memory(1, "assistant", f"reply {i}")
    pairs = db.load_working_memory(1, n_turns=3)
    contents = [c for _r, c in pairs]
    assert contents[-1] == "reply 5"
    assert len(pairs) == 6


def test_working_memory_trim(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    clock = FrozenClock(now)
    backend = Database(tmp_path / "x.db", clock)
    backend.init_schema()
    family = backend.get_or_create_family(GROUP_ID)
    db = FamilyRepository(backend, family.id)
    for i in range(10):
        clock.set(now + timedelta(seconds=i))
        db.append_working_memory(1, "user", "x" * 100)
    db.trim_working_memory(1, max_chars=350)
    rows = backend._conn.execute("SELECT COUNT(*) FROM working_memory WHERE chat_id = 1").fetchone()
    assert rows[0] == 3

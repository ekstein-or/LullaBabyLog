"""Tests for the checkup date-range summary engine."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.clock import FrozenClock
from agent.config import CheckupCopy
from agent.db import Database
from agent.models import LogEventArgs
from agent.repository import FamilyRepository
from agent.summaries import build_checkup, render_checkup

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 20, 0, tzinfo=TZ)


def _db(tmp_path: Path) -> FamilyRepository:
    db = Database(tmp_path / "x.db", FrozenClock(NOW))
    db.init_schema()
    family = db.get_or_create_family(-100_100_100)
    return FamilyRepository(db, family.id)


def _log(repo: FamilyRepository, type_: str, ts: datetime, **fields: object) -> None:
    payload: dict[str, object] = {"type": type_, "ts": ts.isoformat(), **fields}
    repo.insert_event(
        baby="baby", logged_by="Mom", args=LogEventArgs.model_validate(payload, context={"now": ts})
    )


def test_build_checkup_aggregates_days(tmp_path: Path) -> None:
    db = _db(tmp_path)
    today = NOW.astimezone(TZ).date()
    # Today: 2 feeds (250 ml), 1 wet, 1 dirty, a 1h nap.
    _log(db, "feed", NOW - timedelta(hours=6), amount_ml=120)
    _log(db, "feed", NOW - timedelta(hours=3), amount_ml=130)
    _log(db, "diaper", NOW - timedelta(hours=5), diaper="wet")
    _log(db, "diaper", NOW - timedelta(hours=4), diaper="dirty")
    _log(db, "sleep_start", NOW - timedelta(hours=2))
    _log(db, "sleep_end", NOW - timedelta(hours=1))

    summary = build_checkup(db, "baby", today, today, TZ)
    assert len(summary.rows) == 1
    row = summary.rows[0]
    assert row.feeds == 2
    assert row.feed_ml == 250
    assert row.wet == 1
    assert row.dirty == 1
    assert row.naps == 1
    assert row.sleep_seconds == 3600
    assert summary.active_days == 1


def test_both_diaper_counts_as_wet_and_dirty(tmp_path: Path) -> None:
    db = _db(tmp_path)
    today = NOW.astimezone(TZ).date()
    _log(db, "diaper", NOW - timedelta(hours=2), diaper="both")
    row = build_checkup(db, "baby", today, today, TZ).rows[0]
    assert row.wet == 1 and row.dirty == 1


def test_build_checkup_spans_range_with_empty_days(tmp_path: Path) -> None:
    db = _db(tmp_path)
    end = NOW.astimezone(TZ).date()
    start = end - timedelta(days=6)
    _log(db, "feed", NOW - timedelta(hours=1), amount_ml=100)
    summary = build_checkup(db, "baby", start, end, TZ)
    assert len(summary.rows) == 7  # inclusive 7-day span
    assert summary.active_days == 1  # only today has data


def test_render_checkup_has_facts_and_disclaimer(tmp_path: Path) -> None:
    db = _db(tmp_path)
    today = NOW.astimezone(TZ).date()
    _log(db, "feed", NOW - timedelta(hours=2), amount_ml=120)
    _log(db, "weight", NOW - timedelta(hours=2), weight_g=4200)
    summary = build_checkup(db, "baby", today, today, TZ)
    profile = db.get_baby_profile("baby")
    text = render_checkup(summary, profile, CheckupCopy())
    assert "Checkup summary" in text
    assert "120" in text
    assert "4.2 kg" in text
    assert "not a medical assessment" in text


def test_render_checkup_empty_period(tmp_path: Path) -> None:
    db = _db(tmp_path)
    d = date(2026, 1, 1)
    summary = build_checkup(db, "baby", d, d, TZ)
    text = render_checkup(summary, db.get_baby_profile("baby"), CheckupCopy())
    assert "Nothing logged" in text
    assert "not a medical assessment" in text


def test_overnight_sleep_attributed_to_start_day(tmp_path: Path) -> None:
    db = _db(tmp_path)
    day1 = date(2026, 5, 27)
    day2 = date(2026, 5, 28)
    # Sleep 23:30 day1 → 06:00 day2: a 6h30m block straddling midnight.
    _log(db, "sleep_start", datetime(2026, 5, 27, 23, 30, tzinfo=TZ))
    _log(db, "sleep_end", datetime(2026, 5, 28, 6, 0, tzinfo=TZ))
    summary = build_checkup(db, "baby", day1, day2, TZ)
    row1 = next(r for r in summary.rows if r.day == day1)
    row2 = next(r for r in summary.rows if r.day == day2)
    # The whole block lands on the night it started — not lost to two slices.
    assert row1.sleep_seconds == 6 * 3600 + 30 * 60
    assert row1.naps == 1
    assert row2.sleep_seconds == 0
    assert row2.naps == 0


def test_render_weight_trend_with_equal_endpoints(tmp_path: Path) -> None:
    db = _db(tmp_path)
    end = NOW.astimezone(TZ).date()
    start = end - timedelta(days=2)
    # Endpoints equal but a real dip in the middle — must still render a span.
    _log(db, "weight", NOW - timedelta(days=2), weight_g=4000)
    _log(db, "weight", NOW - timedelta(days=1), weight_g=4500)
    _log(db, "weight", NOW - timedelta(hours=1), weight_g=4000)
    summary = build_checkup(db, "baby", start, end, TZ)
    text = render_checkup(summary, db.get_baby_profile("baby"), CheckupCopy())
    assert "→" in text  # span, not a single collapsed value


def test_render_weight_trend(tmp_path: Path) -> None:
    db = _db(tmp_path)
    end = NOW.astimezone(TZ).date()
    start = end - timedelta(days=2)
    _log(db, "weight", NOW - timedelta(days=2), weight_g=4000)
    _log(db, "weight", NOW - timedelta(hours=1), weight_g=4300)
    summary = build_checkup(db, "baby", start, end, TZ)
    text = render_checkup(summary, db.get_baby_profile("baby"), CheckupCopy())
    assert "4 kg" in text and "4.3 kg" in text  # trend rendered first -> last

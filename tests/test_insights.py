"""Unit tests for the deterministic insights engine.

Every function is exercised with a temp DB + frozen clock; no network, no
wall-clock. Wake-window/hydration policy comes from the real
``config/insights.toml`` via ``load_insights()`` (the production defaults).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.clock import FrozenClock
from agent.config import load_insights
from agent.db import Database
from agent.insights import (
    SleepState,
    WakeWindow,
    age_in_weeks,
    handoff_snapshot,
    hydration_status,
    last_event_fact,
    nearing_wake_window,
    predict_next_feed,
    predict_next_nap,
    sleep_state,
    wake_window_for_age,
)
from agent.models import LogEventArgs
from agent.repository import FamilyRepository

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _db(tmp_path: Path) -> FamilyRepository:
    db = Database(tmp_path / "x.db", FrozenClock(NOW))
    db.init_schema()
    family = db.get_or_create_family(-100_100_100)
    return FamilyRepository(db, family.id)


def _log(repo: FamilyRepository, type_: str, ts: datetime, **fields: object) -> None:
    payload: dict[str, object] = {"type": type_, "ts": ts.isoformat(), **fields}
    args = LogEventArgs.model_validate(payload, context={"now": ts})
    repo.insert_event(baby="baby", logged_by="Mom", args=args)


# ---- age + wake windows --------------------------------------------------


def test_age_in_weeks() -> None:
    assert age_in_weeks(None, date(2026, 5, 28)) is None
    assert age_in_weeks(date(2026, 6, 1), date(2026, 5, 28)) is None  # future
    assert age_in_weeks(date(2026, 5, 14), date(2026, 5, 28)) == 2


def test_wake_window_for_age_buckets() -> None:
    cfg = load_insights().wake_windows
    # Newborn (2 weeks) → first bucket (tight window).
    nb = wake_window_for_age(cfg, 2)
    assert nb is not None and nb.low_min <= nb.high_min
    # Unknown age → None.
    assert wake_window_for_age(cfg, None) is None


def test_wake_window_disabled_returns_none() -> None:
    cfg = load_insights().wake_windows.model_copy(update={"enabled": False})
    assert wake_window_for_age(cfg, 2) is None


def test_wake_window_bucket_boundary() -> None:
    cfg = load_insights().wake_windows
    # Production first bucket is max_weeks=4 -> [30, 60]; assert concrete values
    # and that crossing the boundary selects a different (later) bucket.
    at_edge = wake_window_for_age(cfg, 4)
    past_edge = wake_window_for_age(cfg, 5)
    assert at_edge is not None and (at_edge.low_min, at_edge.high_min) == (30, 60)
    assert past_edge is not None and (past_edge.low_min, past_edge.high_min) != (30, 60)


def test_nearing_wake_window() -> None:
    win = WakeWindow(low_min=60, high_min=120)
    awake = SleepState(
        asleep=False, last_sleep_end=NOW - timedelta(minutes=75), awake_for=timedelta(minutes=75)
    )
    not_yet = SleepState(
        asleep=False, last_sleep_end=NOW - timedelta(minutes=30), awake_for=timedelta(minutes=30)
    )
    asleep = SleepState(asleep=True, last_sleep_end=None, awake_for=None)
    assert nearing_wake_window(awake, win) is True
    assert nearing_wake_window(not_yet, win) is False
    assert nearing_wake_window(asleep, win) is False
    assert nearing_wake_window(awake, None) is False


# ---- sleep state ---------------------------------------------------------


def test_sleep_state_no_events(tmp_path: Path) -> None:
    state = sleep_state(_db(tmp_path), "baby", NOW)
    assert state.asleep is False
    assert state.awake_for is None


def test_sleep_state_currently_asleep(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "sleep_start", NOW - timedelta(minutes=20))
    state = sleep_state(db, "baby", NOW)
    assert state.asleep is True
    assert state.awake_for is None


def test_sleep_state_awake_after_wake(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "sleep_start", NOW - timedelta(hours=2))
    _log(db, "sleep_end", NOW - timedelta(minutes=75))
    state = sleep_state(db, "baby", NOW)
    assert state.asleep is False
    assert state.awake_for == timedelta(minutes=75)


# ---- predictions ---------------------------------------------------------


def test_predict_next_nap_when_awake(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "sleep_end", NOW - timedelta(minutes=40))
    cfg = load_insights().wake_windows
    window = wake_window_for_age(cfg, 2)
    pred = predict_next_nap(sleep_state(db, "baby", NOW), window, NOW)
    assert pred.earliest is not None and pred.latest is not None
    assert pred.earliest < pred.latest


def test_predict_next_nap_empty_when_asleep(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "sleep_start", NOW - timedelta(minutes=10))
    window = wake_window_for_age(load_insights().wake_windows, 2)
    pred = predict_next_nap(sleep_state(db, "baby", NOW), window, NOW)
    assert pred.earliest is None and pred.nearing is False


def test_predict_next_feed_averages_recent_intervals(tmp_path: Path) -> None:
    db = _db(tmp_path)
    for ts in (NOW - timedelta(hours=4), NOW - timedelta(hours=2), NOW):
        _log(db, "feed", ts, amount_ml=120)
    pred = predict_next_feed(db, "baby", NOW, load_insights().predictions)
    assert pred.based_on == 3
    assert pred.avg_interval == timedelta(hours=2)
    assert pred.next_estimate == NOW + timedelta(hours=2)


def test_predict_next_feed_needs_two(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "feed", NOW, amount_ml=120)
    pred = predict_next_feed(db, "baby", NOW, load_insights().predictions)
    assert pred.next_estimate is None
    assert pred.based_on == 1


def test_predict_next_feed_ignores_cluster_gaps(tmp_path: Path) -> None:
    db = _db(tmp_path)
    # Two feeds 5 min apart (cluster), then a real 2h gap.
    _log(db, "feed", NOW - timedelta(hours=2, minutes=5), amount_ml=60)
    _log(db, "feed", NOW - timedelta(hours=2), amount_ml=60)
    _log(db, "feed", NOW, amount_ml=120)
    pred = predict_next_feed(db, "baby", NOW, load_insights().predictions)
    # The sub-floor 5-min gap is dropped; only the 2h gap is averaged.
    assert pred.avg_interval == timedelta(hours=2)
    assert pred.next_estimate == NOW + timedelta(hours=2)


def test_predict_next_feed_disabled(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "feed", NOW - timedelta(hours=2), amount_ml=120)
    _log(db, "feed", NOW, amount_ml=120)
    cfg = load_insights().predictions.model_copy(update={"enabled": False})
    pred = predict_next_feed(db, "baby", NOW, cfg)
    assert pred.next_estimate is None and pred.based_on == 0


def test_predict_next_nap_window_none(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "sleep_end", NOW - timedelta(minutes=40))
    pred = predict_next_nap(sleep_state(db, "baby", NOW), None, NOW)
    assert pred.earliest is None and pred.nearing is False


# ---- hydration -----------------------------------------------------------


def test_hydration_low_when_few_wet(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "diaper", NOW - timedelta(hours=3), diaper="wet")
    _log(db, "diaper", NOW - timedelta(hours=1), diaper="both")  # counts as wet
    status = hydration_status(db, "baby", NOW, TZ, load_insights().hydration)
    assert status.wet_today == 2
    assert status.wet_24h == 2
    assert status.is_low_24h is True  # 2 <= floor (3)


def test_hydration_not_low_when_plenty(tmp_path: Path) -> None:
    db = _db(tmp_path)
    for h in range(1, 8):  # 7 wet diapers spread across the day
        _log(db, "diaper", NOW - timedelta(hours=h), diaper="wet")
    status = hydration_status(db, "baby", NOW, TZ, load_insights().hydration)
    assert status.wet_24h == 7
    assert status.is_low_24h is False


def test_hydration_dirty_only_does_not_count(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "diaper", NOW - timedelta(hours=2), diaper="dirty")
    status = hydration_status(db, "baby", NOW, TZ, load_insights().hydration)
    assert status.wet_24h == 0


def test_hydration_insufficient_data_does_not_alarm(tmp_path: Path) -> None:
    # No diapers logged at all → a logging gap must NOT trigger a low alarm.
    status = hydration_status(_db(tmp_path), "baby", NOW, TZ, load_insights().hydration)
    assert status.wet_24h == 0
    assert status.insufficient_data is True
    assert status.is_low_24h is False


def test_sleep_state_equal_timestamps_is_awake(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "sleep_start", NOW - timedelta(minutes=30))
    _log(db, "sleep_end", NOW - timedelta(minutes=30))  # identical ts
    state = sleep_state(db, "baby", NOW)
    # Equal timestamps → not strictly asleep; treated as awake.
    assert state.asleep is False


# ---- last event + handoff ------------------------------------------------


def test_last_event_fact(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "feed", NOW - timedelta(hours=1, minutes=45), amount_ml=130)
    fact = last_event_fact(db, "baby", "feed", NOW)
    assert fact.event is not None
    assert fact.since == timedelta(hours=1, minutes=45)


def test_last_event_fact_none(tmp_path: Path) -> None:
    fact = last_event_fact(_db(tmp_path), "baby", "feed", NOW)
    assert fact.event is None and fact.since is None


def test_handoff_snapshot(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _log(db, "feed", NOW - timedelta(hours=1), amount_ml=130)
    _log(db, "diaper", NOW - timedelta(minutes=30), diaper="wet")
    _log(db, "sleep_start", NOW - timedelta(hours=3))
    _log(db, "sleep_end", NOW - timedelta(minutes=50))
    snap = handoff_snapshot(db, "baby", NOW)
    assert snap.last_feed is not None and snap.last_feed.amount_ml == 130
    assert snap.last_diaper is not None and snap.last_diaper.diaper == "wet"
    assert snap.sleep.asleep is False
    assert snap.sleep.awake_for == timedelta(minutes=50)

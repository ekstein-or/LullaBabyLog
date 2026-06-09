"""Cross-family data isolation — the ONE Phase 1 safety invariant.

This is the repository-filter half of the isolation test from
``MULTI_TENANT_PLAN.md`` §8.1 (the Postgres/RLS half lands with the Postgres
phase). Two families share one SQLite file; each family's
:class:`~agent.repository.FamilyRepository` must return ONLY its own rows, for
every read method, and writes must land under that family's ``family_id``.

It is the analog of the authorization-boundary tests and the single most
important new test in Phase 1.
"""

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
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
GROUP_A = -100_000_000_001
GROUP_B = -100_000_000_002


def _feed(ts: datetime, ml: float) -> LogEventArgs:
    return LogEventArgs.model_validate(
        {"type": "feed", "ts": ts.isoformat(), "amount_ml": ml, "food": "formula"},
        context={"now": ts},
    )


def _two_family_db(tmp_path: Path) -> tuple[Database, FamilyRepository, FamilyRepository]:
    db = Database(tmp_path / "shared.db", FrozenClock(NOW))
    db.init_schema()
    fam_a = db.get_or_create_family(GROUP_A, name="A")
    fam_b = db.get_or_create_family(GROUP_B, name="B")
    assert fam_a.id != fam_b.id
    return db, FamilyRepository(db, fam_a.id), FamilyRepository(db, fam_b.id)


def test_events_are_isolated_per_family(tmp_path: Path) -> None:
    _db, repo_a, repo_b = _two_family_db(tmp_path)
    ev_a = repo_a.insert_event(baby="baby", logged_by="MomA", args=_feed(NOW, 100))
    ev_b = repo_b.insert_event(baby="baby", logged_by="MomB", args=_feed(NOW, 200))

    # Each repository sees only its own most-recent event.
    a_last = repo_a.find_last_event("baby", "feed")
    b_last = repo_b.find_last_event("baby", "feed")
    assert a_last is not None and a_last.id == ev_a.id and a_last.amount_ml == 100
    assert b_last is not None and b_last.id == ev_b.id and b_last.amount_ml == 200

    # Same baby_key ("baby"), different families — totals never cross.
    assert repo_a.feed_total_ml("baby", NOW.date(), TZ) == 100
    assert repo_b.feed_total_ml("baby", NOW.date(), TZ) == 200
    assert len(repo_a.daily_summary("baby", NOW.date(), TZ)) == 1
    assert len(repo_b.daily_summary("baby", NOW.date(), TZ)) == 1


def test_writes_land_under_the_repositorys_family(tmp_path: Path) -> None:
    db, repo_a, _repo_b = _two_family_db(tmp_path)
    ev = repo_a.insert_event(baby="baby", logged_by="MomA", args=_feed(NOW, 130))
    row = db._conn.execute("SELECT family_id FROM events WHERE id = ?", (ev.id,)).fetchone()
    assert row["family_id"] == repo_a.family_id


def test_family_b_cannot_edit_family_a_event(tmp_path: Path) -> None:
    _db, repo_a, repo_b = _two_family_db(tmp_path)
    ev_a = repo_a.insert_event(baby="baby", logged_by="MomA", args=_feed(NOW, 100))
    # B knows A's event id but its repository refuses to touch it.
    with pytest.raises(ValueError, match="no event"):
        repo_b.update_event(ev_a.id, {"amount_ml": 999})
    # A's row is untouched.
    still = repo_a.find_last_event("baby", "feed")
    assert still is not None and still.amount_ml == 100


def test_working_memory_is_isolated_per_family(tmp_path: Path) -> None:
    _db, repo_a, repo_b = _two_family_db(tmp_path)
    chat = 555  # even the SAME chat_id must not leak across families
    repo_a.append_working_memory(chat, "user", "A-secret")
    repo_b.append_working_memory(chat, "user", "B-secret")
    a_mem = repo_a.load_working_memory(chat, n_turns=5)
    b_mem = repo_b.load_working_memory(chat, n_turns=5)
    assert [c for _r, c in a_mem] == ["A-secret"]
    assert [c for _r, c in b_mem] == ["B-secret"]


def test_baby_profiles_are_isolated_per_family(tmp_path: Path) -> None:
    _db, repo_a, repo_b = _two_family_db(tmp_path)
    repo_a.upsert_baby_profile("baby", {"gender": "female"})
    repo_b.upsert_baby_profile("baby", {"gender": "male"})
    assert repo_a.get_baby_profile("baby").gender == "female"
    assert repo_b.get_baby_profile("baby").gender == "male"
    assert len(repo_a.list_baby_profiles()) == 1
    assert len(repo_b.list_baby_profiles()) == 1


def test_onboarding_state_is_isolated_per_family(tmp_path: Path) -> None:
    _db, repo_a, repo_b = _two_family_db(tmp_path)
    chat = 777
    repo_a.upsert_onboarding_state(chat, "baby", step="name")
    assert repo_a.get_onboarding_state(chat, "baby") is not None
    # B, same chat_id + baby_key, sees nothing.
    assert repo_b.get_onboarding_state(chat, "baby") is None


def test_proactive_and_nudge_state_isolated(tmp_path: Path) -> None:
    _db, repo_a, repo_b = _two_family_db(tmp_path)
    chat = 888
    repo_a.mark_proactive_sent(chat, "morning", NOW)
    repo_a.record_nudge(chat, "hydration", NOW)
    assert repo_a.get_proactive_sent_at(chat, "morning") == NOW
    assert repo_b.get_proactive_sent_at(chat, "morning") is None
    assert repo_a.count_nudges_since(chat, NOW - timedelta(hours=1)) == 1
    assert repo_b.count_nudges_since(chat, NOW - timedelta(hours=1)) == 0

"""Tests for the /setup state machine and /profile rendering."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.clock import FrozenClock
from agent.config import load_voice
from agent.db import Database
from agent.onboarding import handle_step, has_active_setup, start_setup, view_profile

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    d = Database(tmp_path / "x.db", FrozenClock(NOW))
    d.init_schema()
    return d


def test_full_flow_persists_name_and_optional_fields(db: Database) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    result = start_setup(db, clock, voice, chat_id=42, hebrew=False)
    assert "name" in result.reply.lower()
    assert has_active_setup(db, 42)

    out = handle_step(db, clock, voice, chat_id=42, text="Avi")
    assert out is not None
    assert "Boy" in out.reply or "boy" in out.reply

    out = handle_step(db, clock, voice, chat_id=42, text="boy")
    assert out is not None and not out.done

    out = handle_step(db, clock, voice, chat_id=42, text="2026-04-15")
    assert out is not None and not out.done

    out = handle_step(db, clock, voice, chat_id=42, text="4.2kg")
    assert out is not None and not out.done

    out = handle_step(db, clock, voice, chat_id=42, text="53cm")
    assert out is not None and not out.done  # → twins question

    out = handle_step(db, clock, voice, chat_id=42, text="no")
    assert out is not None and out.done

    profile = db.get_baby_profile("baby")
    assert profile.consented_name == "Avi"
    assert profile.gender == "male"
    assert profile.dob is not None and profile.dob.isoformat() == "2026-04-15"
    assert profile.weight_g == 4200
    assert profile.height_cm == 53
    assert profile.setup_complete_at is not None
    assert not has_active_setup(db, 42)


def test_skip_each_step_completes_without_data(db: Database) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    start_setup(db, clock, voice, chat_id=42, hebrew=False)
    for _ in range(5):  # name, gender, dob, weight, height
        out = handle_step(db, clock, voice, chat_id=42, text="skip")
        assert out is not None and not out.done
    out = handle_step(db, clock, voice, chat_id=42, text="no")
    assert out is not None and out.done
    profile = db.get_baby_profile("baby")
    assert profile.setup_complete_at is not None
    assert profile.consented_name is None


def test_resume_after_restart(tmp_path: Path) -> None:
    """The state row persists across process restarts."""
    voice = load_voice()
    clock = FrozenClock(NOW)
    db1 = Database(tmp_path / "x.db", clock)
    db1.init_schema()
    start_setup(db1, clock, voice, chat_id=42, hebrew=False)
    handle_step(db1, clock, voice, chat_id=42, text="Avi")
    db1.close()

    # Reopen — same DB file.
    db2 = Database(tmp_path / "x.db", clock)
    db2.init_schema()
    assert has_active_setup(db2, 42)
    # Pending name preserved.
    state = db2.get_onboarding_state(42, "baby")
    assert state is not None
    assert state["pending_name"] == "Avi"
    assert state["step"] == "gender"


def test_cancel_clears_state(db: Database) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    start_setup(db, clock, voice, chat_id=42, hebrew=False)
    out = handle_step(db, clock, voice, chat_id=42, text="/cancel")
    assert out is not None and out.cancelled
    assert not has_active_setup(db, 42)
    # The profile must NOT be marked complete on cancel.
    profile = db.get_baby_profile("baby")
    assert profile.setup_complete_at is None


def test_twins_branch_creates_second_profile(db: Database) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    start_setup(db, clock, voice, chat_id=42, hebrew=False)
    # Primary baby
    for ans in ("Avi", "boy", "skip", "skip", "skip"):
        out = handle_step(db, clock, voice, chat_id=42, text=ans)
        assert out is not None
    # Twins question → yes
    out = handle_step(db, clock, voice, chat_id=42, text="yes")
    assert out is not None and not out.done
    # Baby 2 steps
    for ans in ("Noa", "girl", "skip", "skip", "skip"):
        out = handle_step(db, clock, voice, chat_id=42, text=ans)
        assert out is not None
    assert out is not None and out.done
    rows = db.list_baby_profiles()
    names = {p.consented_name for p in rows}
    assert "Avi" in names and "Noa" in names


def test_unrecognized_input_does_not_advance_step(db: Database) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    start_setup(db, clock, voice, chat_id=42, hebrew=False)
    handle_step(db, clock, voice, chat_id=42, text="Avi")
    out = handle_step(db, clock, voice, chat_id=42, text="purple")  # bogus gender
    assert out is not None
    assert "one-word" in out.reply.lower() or "didn't catch" in out.reply.lower()
    state = db.get_onboarding_state(42, "baby")
    assert state is not None
    assert state["step"] == "gender"  # still here


def test_view_profile_empty_state(db: Database) -> None:
    voice = load_voice()
    assert "No profile" in view_profile(db, voice, hebrew=False)


def test_view_profile_after_consent(db: Database) -> None:
    voice = load_voice()
    db.upsert_baby_profile(
        "baby", {"consented_name": "Avi", "name_consented_at": NOW.isoformat()}
    )
    text = view_profile(db, voice, hebrew=False)
    assert "Avi" in text
    assert "Name" in text


def test_hebrew_setup_returns_hebrew_copy(db: Database) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    result = start_setup(db, clock, voice, chat_id=42, hebrew=True)
    assert any("֐" <= ch <= "׿" for ch in result.reply)


def test_handle_step_returns_none_when_no_active_setup(db: Database) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    assert handle_step(db, clock, voice, chat_id=42, text="anything") is None

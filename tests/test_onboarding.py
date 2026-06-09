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
from agent.repository import FamilyRepository

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
GROUP_ID = -100_100_100


def _repo_over(backend: Database) -> FamilyRepository:
    family = backend.get_or_create_family(GROUP_ID)
    return FamilyRepository(backend, family.id)


@pytest.fixture
def db(tmp_path: Path) -> FamilyRepository:
    d = Database(tmp_path / "x.db", FrozenClock(NOW))
    d.init_schema()
    return _repo_over(d)


def test_full_flow_persists_name_and_optional_fields(db: FamilyRepository) -> None:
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


def test_skip_each_step_completes_without_data(db: FamilyRepository) -> None:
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
    backend1 = Database(tmp_path / "x.db", clock)
    backend1.init_schema()
    db1 = _repo_over(backend1)
    start_setup(db1, clock, voice, chat_id=42, hebrew=False)
    handle_step(db1, clock, voice, chat_id=42, text="Avi")
    backend1.close()

    # Reopen — same DB file.
    backend2 = Database(tmp_path / "x.db", clock)
    backend2.init_schema()
    db2 = _repo_over(backend2)
    assert has_active_setup(db2, 42)
    # Pending name preserved.
    state = db2.get_onboarding_state(42, "baby")
    assert state is not None
    assert state["pending_name"] == "Avi"
    assert state["step"] == "gender"


def test_cancel_clears_state(db: FamilyRepository) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    start_setup(db, clock, voice, chat_id=42, hebrew=False)
    out = handle_step(db, clock, voice, chat_id=42, text="/cancel")
    assert out is not None and out.cancelled
    assert not has_active_setup(db, 42)
    # The profile must NOT be marked complete on cancel.
    profile = db.get_baby_profile("baby")
    assert profile.setup_complete_at is None


def test_twins_branch_creates_second_profile(db: FamilyRepository) -> None:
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


def test_unrecognized_input_does_not_advance_step(db: FamilyRepository) -> None:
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


def test_view_profile_empty_state(db: FamilyRepository) -> None:
    voice = load_voice()
    assert "No profile" in view_profile(db, voice, hebrew=False)


def test_view_profile_after_consent(db: FamilyRepository) -> None:
    voice = load_voice()
    db.upsert_baby_profile(
        "baby", {"consented_name": "Avi", "name_consented_at": NOW.isoformat()}
    )
    text = view_profile(db, voice, hebrew=False)
    assert "Avi" in text
    assert "Name" in text


def test_hebrew_setup_returns_hebrew_copy(db: FamilyRepository) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    result = start_setup(db, clock, voice, chat_id=42, hebrew=True)
    assert any("֐" <= ch <= "׿" for ch in result.reply)


def test_handle_step_returns_none_when_no_active_setup(db: FamilyRepository) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    assert handle_step(db, clock, voice, chat_id=42, text="anything") is None


# --- DOB parser — multi-format -------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "2026-05-18",
        "2026/05/18",
        "18.05.2026",
        "18/05/2026",
        "18-05-2026",
        "05/18/2026",  # MM/DD fallback
        "18 May 2026",
        "May 18 2026",
        "May 18, 2026",
        "18 may 2026",
    ],
)
def test_setup_accepts_dob_format(db: FamilyRepository, raw: str) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    start_setup(db, clock, voice, chat_id=42, hebrew=False)
    handle_step(db, clock, voice, chat_id=42, text="Itai")
    handle_step(db, clock, voice, chat_id=42, text="boy")
    result = handle_step(db, clock, voice, chat_id=42, text=raw)
    assert result is not None
    # Advancing means the prompt has moved on to the weight step copy.
    assert "weight" in result.reply.lower()
    state = db.get_onboarding_state(42, "baby")
    assert state is not None
    assert state["step"] == "weight"
    assert state["pending_dob"] == "2026-05-18"


def test_setup_rejects_garbage_dob(db: FamilyRepository) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    start_setup(db, clock, voice, chat_id=42, hebrew=False)
    handle_step(db, clock, voice, chat_id=42, text="Itai")
    handle_step(db, clock, voice, chat_id=42, text="boy")
    result = handle_step(db, clock, voice, chat_id=42, text="not a date")
    assert result is not None
    assert "didn't catch" in result.reply.lower() or "didn't catch" in result.reply


# --- Weight parser — bare numbers default to kg --------------------------


@pytest.mark.parametrize(
    "raw,expected_g",
    [
        ("4", 4000),
        ("4.2", 4200),
        ("3.480", 3480),
        ("3,480", 3480),  # comma decimal
        ("4kg", 4000),
        ("4.2kg", 4200),
        ("4200g", 4200),
        ('4 ק"ג', 4000),
        ("4200 גרם", 4200),
        ("4200", 4200),  # bare number > 50 → grams
    ],
)
def test_setup_weight_parser(db: FamilyRepository, raw: str, expected_g: int) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    start_setup(db, clock, voice, chat_id=42, hebrew=False)
    handle_step(db, clock, voice, chat_id=42, text="Itai")
    handle_step(db, clock, voice, chat_id=42, text="boy")
    handle_step(db, clock, voice, chat_id=42, text="skip")
    result = handle_step(db, clock, voice, chat_id=42, text=raw)
    assert result is not None
    state = db.get_onboarding_state(42, "baby")
    assert state is not None
    assert state["step"] == "height"
    assert state["pending_weight_g"] == float(expected_g)


# --- Finalize survives mirror failure ------------------------------------


def test_finalize_completes_even_when_mirror_raises(
    db: FamilyRepository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vault write failure during finalize must not leave setup half-done.

    Regression: the live transcript showed the user answering "No" to
    twins after an unwritable vault path, the setup never replied, and
    the user fell through to the pipeline. The profile must persist and
    the StepResult must come back.
    """
    voice = load_voice()
    clock = FrozenClock(NOW)
    from agent.obsidian import ObsidianWriter  # noqa: PLC0415

    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated vault write failure")

    monkeypatch.setattr(obsidian, "write_profile", _boom)
    start_setup(db, clock, voice, chat_id=42, hebrew=False, obsidian=obsidian, tz=TZ)
    for ans in ("Itai", "boy", "skip", "skip", "skip"):
        handle_step(db, clock, voice, chat_id=42, text=ans, obsidian=obsidian, tz=TZ)
    # The twins answer must still finalize even though write_profile blows up.
    result = handle_step(db, clock, voice, chat_id=42, text="no", obsidian=obsidian, tz=TZ)
    assert result is not None
    assert result.done is True
    assert not has_active_setup(db, 42)
    profile = db.get_baby_profile("baby")
    assert profile.consented_name == "Itai"
    assert profile.setup_complete_at is not None

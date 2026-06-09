"""Profile + growth mirror writes into the Obsidian vault."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import Settings, load_voice
from agent.db import Database
from agent.models import BabyProfile, LogEventArgs
from agent.obsidian import ObsidianWriter
from agent.onboarding import handle_step, start_setup
from agent.repository import FamilyRepository
from agent.tools import ToolContext, dispatch_tool

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _profile(**overrides: object) -> BabyProfile:
    base: dict[str, object] = {
        "id": 1,
        "baby_key": "baby",
        "created_at": NOW,
        "updated_at": NOW,
    }
    base.update(overrides)
    return BabyProfile.model_validate(base)


# --- write_profile ---------------------------------------------------------


def test_write_profile_skips_empty_profiles(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    obs = ObsidianWriter(tmp_path, TZ)
    obs.write_profile([_profile()], date(2026, 5, 28))
    assert not (tmp_path / "Baby Log" / "Profile.md").exists()


def test_write_profile_renders_populated_block(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    obs = ObsidianWriter(tmp_path, TZ)
    profile = _profile(
        consented_name="Itai",
        gender="male",
        dob=date(2026, 5, 18),
        weight_g=4200,
        height_cm=53,
        setup_complete_at=NOW.astimezone(UTC),
    )
    obs.write_profile([profile], date(2026, 5, 28))
    content = (tmp_path / "Baby Log" / "Profile.md").read_text(encoding="utf-8")
    assert "# Baby Profile" in content
    assert "## Itai" in content
    assert "**Name**: Itai" in content
    assert "**Gender**: male" in content
    assert "2026-05-18" in content
    assert "10 days old" in content
    assert "4.2 kg" in content
    assert "53 cm" in content
    assert "[[Growth]]" in content


def test_write_profile_renders_multiple_babies(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    obs = ObsidianWriter(tmp_path, TZ)
    a = _profile(consented_name="Avi", weight_g=4200)
    n = _profile(id=2, baby_key="baby_2", consented_name="Noa", weight_g=4100)
    obs.write_profile([a, n], date(2026, 5, 28))
    content = (tmp_path / "Baby Log" / "Profile.md").read_text(encoding="utf-8")
    assert "## Avi" in content
    assert "## Noa" in content


# --- append_growth ---------------------------------------------------------


def test_append_growth_creates_file_with_header(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    obs = ObsidianWriter(tmp_path, TZ)
    obs.append_growth(
        when=NOW,
        baby_key="baby",
        kind="weight",
        before="unknown",
        after="4.2 kg",
        source="/setup",
    )
    content = (tmp_path / "Baby Log" / "Growth.md").read_text(encoding="utf-8")
    assert "# Growth log" in content
    assert "weight: unknown → 4.2 kg" in content
    assert "/setup" in content


def test_append_growth_appends_in_order(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    obs = ObsidianWriter(tmp_path, TZ)
    obs.append_growth(
        when=NOW, baby_key="baby", kind="weight",
        before="4.2 kg", after="4.5 kg", source="set_baby_profile",
    )
    obs.append_growth(
        when=NOW + timedelta(hours=1), baby_key="baby", kind="height",
        before="53 cm", after="54 cm", source="set_baby_profile",
    )
    content = (tmp_path / "Baby Log" / "Growth.md").read_text(encoding="utf-8")
    lines = [ln for ln in content.splitlines() if ln.startswith("-")]
    assert len(lines) == 2
    assert "weight" in lines[0]
    assert "height" in lines[1]


# --- tool dispatch integration --------------------------------------------


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="gemma4:e4b",
        TELEGRAM_BOT_TOKEN=SecretStr("x"),
        TELEGRAM_GROUP_ID=-100,
        SENDER_MAP={"22222222": "Dad"},
        BABY_NAME="baby",
        TZ="Asia/Jerusalem",
        VAULT_PATH=tmp_path / "vault",
        DB_PATH=tmp_path / "x.db",
        WORKING_MEMORY_TURNS=12,
        LOG_LEVEL="INFO",
    )


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    family = db.get_or_create_family(-100_100_100)
    repo = FamilyRepository(db, family.id)
    obs = ObsidianWriter(tmp_path / "vault", TZ)
    return ToolContext(
        repo=repo, obsidian=obs, clock=clock, tz=TZ, baby="baby", logged_by="Dad"
    )


async def test_set_baby_profile_writes_profile_file(ctx: ToolContext, tmp_path: Path) -> None:
    await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name": "Itai", "consent_to_name": True}},
        ctx,
    )
    profile_md = tmp_path / "vault" / "Baby Log" / "Profile.md"
    assert profile_md.exists()
    assert "Itai" in profile_md.read_text(encoding="utf-8")


async def test_set_baby_profile_weight_change_appends_growth(
    ctx: ToolContext, tmp_path: Path
) -> None:
    # First call seeds 4.2 kg via setup_complete_at-style update.
    await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name": "Itai", "consent_to_name": True, "weight_g": 4200}},
        ctx,
    )
    # Second call bumps to 4.5 kg.
    await dispatch_tool(
        "set_baby_profile",
        {"fields": {"weight_g": 4500}},
        ctx,
    )
    growth_md = (tmp_path / "vault" / "Baby Log" / "Growth.md").read_text(encoding="utf-8")
    rows = [ln for ln in growth_md.splitlines() if ln.startswith("-") and "weight" in ln]
    assert len(rows) == 2
    assert "unknown → 4.2 kg" in rows[0]
    assert "4.2 kg → 4.5 kg" in rows[1]


async def test_set_baby_profile_height_change_appends_growth(
    ctx: ToolContext, tmp_path: Path
) -> None:
    await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name": "Itai", "consent_to_name": True, "height_cm": 53}},
        ctx,
    )
    await dispatch_tool(
        "set_baby_profile",
        {"fields": {"height_cm": 54}},
        ctx,
    )
    growth_md = (tmp_path / "vault" / "Baby Log" / "Growth.md").read_text(encoding="utf-8")
    rows = [ln for ln in growth_md.splitlines() if ln.startswith("-") and "height" in ln]
    assert len(rows) == 2


async def test_weight_log_event_appends_growth(ctx: ToolContext, tmp_path: Path) -> None:
    # Use a past timestamp so we don't trip the +5min future-ts validator.
    earlier = NOW - timedelta(hours=1)
    args = LogEventArgs.model_validate(
        {"type": "weight", "ts": earlier.isoformat(), "weight_g": 4300},
        context={"now": NOW},
    )
    ctx.repo.insert_event(baby="baby", logged_by="Dad", args=args)
    await dispatch_tool(
        "log_event",
        {"type": "weight", "ts": NOW.isoformat(), "weight_g": 4400},
        ctx,
    )
    growth_md = (tmp_path / "vault" / "Baby Log" / "Growth.md").read_text(encoding="utf-8")
    assert "weight: — → 4.4 kg" in growth_md
    assert "log_event" in growth_md


# --- onboarding integration ------------------------------------------------


async def test_onboarding_finalize_writes_profile_mirror(tmp_path: Path) -> None:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    repo = FamilyRepository(db, db.get_or_create_family(-100_100_100).id)
    obs = ObsidianWriter(tmp_path / "vault", TZ)
    voice = load_voice()
    start_setup(repo, clock, voice, chat_id=42, hebrew=False, obsidian=obs, tz=TZ)
    for ans in ("Itai", "male", "2026-05-18", "4.2kg", "53cm"):
        handle_step(repo, clock, voice, chat_id=42, text=ans, obsidian=obs, tz=TZ)
    handle_step(repo, clock, voice, chat_id=42, text="no", obsidian=obs, tz=TZ)
    profile_md = tmp_path / "vault" / "Baby Log" / "Profile.md"
    growth_md = tmp_path / "vault" / "Baby Log" / "Growth.md"
    assert profile_md.exists()
    assert growth_md.exists()
    profile_text = profile_md.read_text(encoding="utf-8")
    growth_text = growth_md.read_text(encoding="utf-8")
    assert "Itai" in profile_text
    assert "4.2 kg" in profile_text
    assert "53 cm" in profile_text
    assert "weight: unknown → 4.2 kg" in growth_text
    assert "height: unknown → 53 cm" in growth_text
    assert "/setup" in growth_text


async def test_onboarding_without_obsidian_does_not_crash(tmp_path: Path) -> None:
    """Tests that don't pass an obsidian writer get the no-op mirror."""
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    repo = FamilyRepository(db, db.get_or_create_family(-100_100_100).id)
    voice = load_voice()
    start_setup(repo, clock, voice, chat_id=42, hebrew=False)
    for ans in ("Itai", "skip", "skip", "skip", "skip"):
        result = handle_step(repo, clock, voice, chat_id=42, text=ans)
        assert result is not None
    result = handle_step(repo, clock, voice, chat_id=42, text="no")
    assert result is not None
    assert result.done is True

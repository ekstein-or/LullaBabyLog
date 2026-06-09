"""Self-enrollment: the stash → ask → replay state machine and its wiring.

Unit tests drive ``agent.enrollment`` directly with a FrozenClock + temp DB;
integration tests drive ``on_text_message`` end-to-end with AsyncMock Telegram
objects. Security-relevant paths get explicit coverage: a locked family, a
strict (auto_enroll=false) family, and a full roster must all reject silently;
only an open family enrolls.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import FamilyConfig, Settings, load_runtime, load_validation, load_voice
from agent.db import Database
from agent.enrollment import (
    handle_enrollment_step,
    has_active_enrollment,
    start_enrollment,
)
from agent.identity import IdentityResolver
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps
from agent.stub_llm import StubLLMProvider
from agent.telegram_bot import on_iam, on_lock, on_members, on_text_message

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
GROUP = -100123


def _settings(sender_map: dict[str, str] | None = None) -> Settings:
    return Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="gemma4:e4b",
        TELEGRAM_BOT_TOKEN=SecretStr("test-placeholder"),
        TELEGRAM_GROUP_ID=GROUP,
        SENDER_MAP=sender_map if sender_map is not None else {},
        BABY_NAME="baby",
        TZ="Asia/Jerusalem",
        VAULT_PATH=Path("/tmp/v"),
        DB_PATH=Path("/tmp/d"),
        WORKING_MEMORY_TURNS=12,
        LOG_LEVEL="INFO",
    )


# --- state-machine unit tests ----------------------------------------------


@pytest.fixture
def db(tmp_path: Path) -> Database:
    d = Database(tmp_path / "x.db", FrozenClock(NOW))
    d.init_schema()
    return d


def _resolver(db: Database, family: FamilyConfig | None = None) -> IdentityResolver:
    return IdentityResolver(
        db=db,
        settings=_settings(),
        family=family if family is not None else FamilyConfig(),
        clock=FrozenClock(NOW),
    )


def test_start_enrollment_stashes_and_asks(db: Database) -> None:
    voice = load_voice()
    result = start_enrollment(
        db, voice, chat_id=GROUP, user_id=555, text="fed him 120ml", hebrew=False
    )
    assert "call you" in result.reply
    assert not result.enrolled
    state = db.get_enrollment_state(GROUP, 555)
    assert state is not None and state["pending_text"] == "fed him 120ml"
    assert state["step"] == "awaiting_name"


def test_name_step_enrolls_infers_role_and_replays(db: Database) -> None:
    voice = load_voice()
    start_enrollment(db, voice, chat_id=GROUP, user_id=555, text="fed him 120ml", hebrew=False)
    result = handle_enrollment_step(
        db, voice, _resolver(db), chat_id=GROUP, user_id=555, text="Dad", hebrew=False
    )
    assert result is not None
    assert result.enrolled
    assert result.replay_text == "fed him 120ml"
    assert "Dad" in result.reply
    caregiver = db.find_caregiver(GROUP, 555)
    assert caregiver is not None
    assert caregiver.display_name == "Dad"
    assert caregiver.role == "father"  # inferred
    # Stash consumed.
    assert db.get_enrollment_state(GROUP, 555) is None


def test_empty_name_reasks_without_consuming_stash(db: Database) -> None:
    voice = load_voice()
    start_enrollment(db, voice, chat_id=GROUP, user_id=555, text="wet diaper", hebrew=False)
    result = handle_enrollment_step(
        db, voice, _resolver(db), chat_id=GROUP, user_id=555, text="   ", hebrew=False
    )
    assert result is not None and not result.enrolled
    assert "call you" in result.reply
    assert db.get_enrollment_state(GROUP, 555) is not None  # still pending
    assert db.find_caregiver(GROUP, 555) is None


def test_cancel_during_enrollment_clears_stash(db: Database) -> None:
    voice = load_voice()
    start_enrollment(db, voice, chat_id=GROUP, user_id=555, text="wet diaper", hebrew=False)
    result = handle_enrollment_step(
        db, voice, _resolver(db), chat_id=GROUP, user_id=555, text="/cancel", hebrew=False
    )
    assert result is not None and result.cancelled
    assert not result.enrolled
    assert db.get_enrollment_state(GROUP, 555) is None
    assert db.find_caregiver(GROUP, 555) is None


def test_long_name_is_clamped(db: Database) -> None:
    voice = load_voice()
    start_enrollment(db, voice, chat_id=GROUP, user_id=555, text="hi", hebrew=False)
    long_name = "x" * 500
    handle_enrollment_step(
        db, voice, _resolver(db), chat_id=GROUP, user_id=555, text=long_name, hebrew=False
    )
    caregiver = db.find_caregiver(GROUP, 555)
    assert caregiver is not None
    assert len(caregiver.display_name) == load_validation().name_max_length


def test_stash_expires_after_ttl(db: Database) -> None:
    voice = load_voice()
    clock = FrozenClock(NOW)
    db2 = Database(db._path, clock)  # share file, advanceable clock
    db2.init_schema()
    family = FamilyConfig(stash_ttl_minutes=30)
    start_enrollment(db2, voice, chat_id=GROUP, user_id=555, text="hi", hebrew=False)
    assert has_active_enrollment(db2, clock, family, chat_id=GROUP, user_id=555)
    clock.set(NOW + timedelta(minutes=31))
    assert not has_active_enrollment(db2, clock, family, chat_id=GROUP, user_id=555)
    # Expiry clears the stale stash.
    assert db2.get_enrollment_state(GROUP, 555) is None


# --- integration through on_text_message -----------------------------------


def _make_deps(
    tmp_path: Path,
    *,
    family: FamilyConfig | None = None,
    sender_map: dict[str, str] | None = None,
) -> PipelineDeps:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    settings = _settings(sender_map)
    settings.VAULT_PATH = tmp_path / "vault"
    settings.DB_PATH = tmp_path / "x.db"
    runtime = load_runtime()
    if family is not None:
        runtime = runtime.model_copy(update={"family": family})
    return PipelineDeps(
        llm=StubLLMProvider(clock=clock, tz=TZ),
        db=db,
        obsidian=obsidian,
        settings=settings,
        clock=clock,
        tz=TZ,
        runtime=runtime,
    )


def _update_ctx(*, user_id: int, text: str, deps: PipelineDeps) -> tuple[Any, Any]:
    message = AsyncMock()
    message.text = text
    message.reply_text = AsyncMock()
    chat = AsyncMock()
    chat.id = GROUP
    user = AsyncMock()
    user.id = user_id
    update = AsyncMock()
    update.effective_message = message
    update.effective_chat = chat
    update.effective_user = user
    application = AsyncMock()
    application.bot_data = {"deps": deps}
    ctx = AsyncMock()
    ctx.application = application
    ctx.bot = AsyncMock()
    ctx.bot.send_chat_action = AsyncMock()
    return update, ctx


async def test_full_enroll_then_replay_logs_event(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    # Turn 1: unknown sender → asked for a name; nothing logged.
    u1, c1 = _update_ctx(user_id=555, text="fed him 120ml", deps=deps)
    await on_text_message(u1, c1)
    u1.effective_message.reply_text.assert_awaited_once()
    assert "call you" in u1.effective_message.reply_text.call_args.args[0]
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0

    # Turn 2: the name → enrolled, announced, and the stashed feed is replayed.
    u2, c2 = _update_ctx(user_id=555, text="Dad", deps=deps)
    await on_text_message(u2, c2)
    replies = [call.args[0] for call in u2.effective_message.reply_text.call_args_list]
    assert any("Dad joined" in r for r in replies)  # announcement
    assert any("120 ml" in r for r in replies)  # replayed feed confirmation
    event = deps.family_repo(GROUP).find_last_event("baby", "feed")
    assert event is not None and event.logged_by == "Dad"
    assert deps.db.find_caregiver(GROUP, 555) is not None
    assert deps.db.get_enrollment_state(GROUP, 555) is None


async def test_locked_family_rejects_silently(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    deps.db.set_enrollment_open(GROUP, False)
    update, ctx = _update_ctx(user_id=555, text="fed him 120ml", deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    assert deps.db.get_enrollment_state(GROUP, 555) is None
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


async def test_strict_mode_rejects_silently(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path, family=FamilyConfig(auto_enroll=False))
    update, ctx = _update_ctx(user_id=555, text="fed him 120ml", deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    assert deps.db.get_enrollment_state(GROUP, 555) is None


async def test_cap_reached_rejects_silently(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path, family=FamilyConfig(max_members=1))
    deps.db.enroll_caregiver(GROUP, 111, display_name="Mom")
    update, ctx = _update_ctx(user_id=555, text="fed him 120ml", deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    assert deps.db.get_enrollment_state(GROUP, 555) is None


async def test_enrolled_caregiver_logs_normally_next_time(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    deps.db.enroll_caregiver(GROUP, 555, display_name="Mom", role="mother")
    update, ctx = _update_ctx(user_id=555, text="fed him 100ml", deps=deps)
    await on_text_message(update, ctx)
    # No enrollment prompt — straight to logging, attributed to Mom.
    assert deps.db.get_enrollment_state(GROUP, 555) is None
    event = deps.family_repo(GROUP).find_last_event("baby", "feed")
    assert event is not None and event.logged_by == "Mom"


# --- commands: /members, /iam, /lock ---------------------------------------


async def test_members_lists_enrolled_caregivers(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    deps.db.enroll_caregiver(GROUP, 111, display_name="Mom")
    deps.db.enroll_caregiver(GROUP, 222, display_name="Dad")
    update, ctx = _update_ctx(user_id=111, text="/members", deps=deps)
    await on_members(update, ctx)
    reply = update.effective_message.reply_text.call_args.args[0]
    assert "Mom" in reply and "Dad" in reply


async def test_members_silent_for_unknown_sender(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    update, ctx = _update_ctx(user_id=999, text="/members", deps=deps)
    await on_members(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_iam_enrolls_new_user_when_open(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    update, ctx = _update_ctx(user_id=555, text="/iam Dad", deps=deps)
    await on_iam(update, ctx)
    assert "Dad" in update.effective_message.reply_text.call_args.args[0]
    caregiver = deps.db.find_caregiver(GROUP, 555)
    assert caregiver is not None and caregiver.display_name == "Dad"
    assert caregiver.role == "father"


async def test_iam_renames_existing_caregiver(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    deps.db.enroll_caregiver(GROUP, 555, display_name="Mom")
    update, ctx = _update_ctx(user_id=555, text="/iam Mommy", deps=deps)
    await on_iam(update, ctx)
    caregiver = deps.db.find_caregiver(GROUP, 555)
    assert caregiver is not None and caregiver.display_name == "Mommy"
    assert deps.db.count_caregivers(GROUP) == 1  # renamed, not duplicated


async def test_iam_without_name_shows_usage(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    update, ctx = _update_ctx(user_id=555, text="/iam", deps=deps)
    await on_iam(update, ctx)
    assert "call you" in update.effective_message.reply_text.call_args.args[0]
    assert deps.db.find_caregiver(GROUP, 555) is None


async def test_iam_rejects_new_user_in_strict_mode(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path, family=FamilyConfig(auto_enroll=False))
    update, ctx = _update_ctx(user_id=555, text="/iam Dad", deps=deps)
    await on_iam(update, ctx)
    assert "closed" in update.effective_message.reply_text.call_args.args[0].lower()
    assert deps.db.find_caregiver(GROUP, 555) is None


async def test_lock_closes_then_unknown_is_rejected(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    deps.db.enroll_caregiver(GROUP, 111, display_name="Mom")
    lock_update, lock_ctx = _update_ctx(user_id=111, text="/lock", deps=deps)
    await on_lock(lock_update, lock_ctx)
    assert "closed" in lock_update.effective_message.reply_text.call_args.args[0].lower()
    assert deps.db.get_or_create_family(GROUP).enrollment_open is False
    # A now-unknown sender is dropped silently (no enrollment offered).
    txt_update, txt_ctx = _update_ctx(user_id=555, text="fed him 120ml", deps=deps)
    await on_text_message(txt_update, txt_ctx)
    txt_update.effective_message.reply_text.assert_not_called()


async def test_lock_open_reopens_enrollment(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    deps.db.enroll_caregiver(GROUP, 111, display_name="Mom")
    deps.db.set_enrollment_open(GROUP, False)
    update, ctx = _update_ctx(user_id=111, text="/lock open", deps=deps)
    await on_lock(update, ctx)
    assert deps.db.get_or_create_family(GROUP).enrollment_open is True

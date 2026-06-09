"""Authorization-boundary tests and telegram handler behavior.

Drive ``on_text_message`` directly with ``AsyncMock`` Telegram objects so the
tests stay fast and hermetic. The pipeline is replaced with a stub that
records whether it was called and what it received.
"""

from __future__ import annotations

import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from telegram.error import NetworkError

from agent.clock import FrozenClock
from agent.config import FamilyConfig, Settings
from agent.db import Database
from agent.identity import IdentityResolver
from agent.models import LogEventArgs
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps
from agent.stub_llm import StubLLMProvider
from agent.telegram_bot import (
    HELP_TEXT_EN,
    HELP_TEXT_HE,
    START_TEXT_EN,
    START_TEXT_HE,
    build_application,
    on_checkup,
    on_error,
    on_help,
    on_lock,
    on_members,
    on_start,
    on_text_message,
    on_voice_message,
)
from agent.transcribe import StubTranscriber, TranscriptionError

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)

ALLOWED_GROUP = -100123
SENDER_MAP = {"22222222": "Dad", "11111111": "Mom"}


def _settings() -> Settings:
    return Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="gemma4:e4b",
        TELEGRAM_BOT_TOKEN=SecretStr("test-placeholder"),
        TELEGRAM_GROUP_ID=ALLOWED_GROUP,
        SENDER_MAP=dict(SENDER_MAP),
        BABY_NAME="baby",
        TZ="Asia/Jerusalem",
        VAULT_PATH=Path("/tmp/v"),
        DB_PATH=Path("/tmp/d"),
        WORKING_MEMORY_TURNS=12,
        LOG_LEVEL="INFO",
    )


@pytest.fixture
def deps(tmp_path: Path) -> PipelineDeps:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    settings = _settings()
    settings.VAULT_PATH = tmp_path / "vault"
    settings.DB_PATH = tmp_path / "x.db"
    return PipelineDeps(
        llm=StubLLMProvider(clock=clock, tz=TZ),
        db=db,
        obsidian=obsidian,
        settings=settings,
        clock=clock,
        tz=TZ,
    )


def _make_update_ctx(
    *,
    chat_id: int,
    user_id: int,
    text: str = "fed him 130ml",
    deps: PipelineDeps,
) -> tuple[Any, Any]:
    message = AsyncMock()
    message.text = text
    message.reply_text = AsyncMock()
    chat = AsyncMock()
    chat.id = chat_id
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


# --- authorize unit tests --------------------------------------------------


def _resolver(
    tmp_path: Path,
    *,
    group_id: int | None = ALLOWED_GROUP,
    sender_map: dict[str, str] | None = None,
    auto_enroll: bool = True,
) -> IdentityResolver:
    db = Database(tmp_path / "auth.db", FrozenClock(NOW))
    db.init_schema()
    settings = _settings()
    settings.TELEGRAM_GROUP_ID = group_id
    settings.SENDER_MAP = SENDER_MAP if sender_map is None else sender_map
    return IdentityResolver(
        db=db,
        settings=settings,
        family=FamilyConfig(auto_enroll=auto_enroll),
        clock=FrozenClock(NOW),
    )


def test_authorize_known_chat_known_sender(tmp_path: Path) -> None:
    assert _resolver(tmp_path).authorize(ALLOWED_GROUP, 22222222).outcome == "accepted"


def test_authorize_unknown_chat_known_sender(tmp_path: Path) -> None:
    assert _resolver(tmp_path).authorize(99, 22222222).outcome == "rejected"


def test_authorize_known_chat_unknown_sender_enrolls(tmp_path: Path) -> None:
    # Unknown sender in the authorized group → offered enrollment (not accepted).
    decision = _resolver(tmp_path).authorize(ALLOWED_GROUP, 555)
    assert decision.outcome == "enroll"
    assert not decision.accepted


def test_authorize_strict_mode_rejects_unknown_sender(tmp_path: Path) -> None:
    decision = _resolver(tmp_path, auto_enroll=False).authorize(ALLOWED_GROUP, 555)
    assert decision.outcome == "rejected"


def test_authorize_unknown_chat_unknown_sender(tmp_path: Path) -> None:
    assert _resolver(tmp_path).authorize(99, 555).outcome == "rejected"


def test_authorize_no_primary_still_enrolls_unknown_group(tmp_path: Path) -> None:
    """Multi-family hosted mode: with no configured primary group, an unknown
    group still auto-enrolls (the global cap + rate limit are the bounds, not a
    single TELEGRAM_GROUP_ID gate)."""
    decision = _resolver(tmp_path, group_id=None).authorize(-100, 22222222)
    assert decision.outcome == "enroll"


def test_authorize_handles_missing_ids(tmp_path: Path) -> None:
    resolver = _resolver(tmp_path)
    assert not resolver.authorize(None, 22222222).accepted
    assert not resolver.authorize(ALLOWED_GROUP, None).accepted


# --- on_text_message behavioral tests --------------------------------------


async def test_unknown_chat_no_reply(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=42, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    ctx.bot.send_chat_action.assert_not_called()
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


async def test_known_chat_unknown_user_is_asked_to_enroll(deps: PipelineDeps) -> None:
    # With auto_enroll on (default), an unknown sender in the authorized group
    # is offered self-enrollment rather than dropped: their first message is
    # stashed and they're asked for a name. No event logged yet.
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=999, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_awaited_once()
    assert "call you" in update.effective_message.reply_text.call_args.args[0]
    assert deps.db.get_enrollment_state(ALLOWED_GROUP, 999) is not None
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


async def test_known_sender_in_a_different_group_is_offered_enrollment(deps: PipelineDeps) -> None:
    # A SENDER_MAP id is the allowlist for the PRIMARY group only. In a *different*
    # group it is just another caregiver and is offered self-enrollment there
    # (multi-family: that group becomes its own family).
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP - 1, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_awaited_once()
    assert "call you" in update.effective_message.reply_text.call_args.args[0]


async def test_known_user_known_chat_processed(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_awaited_once()
    args, _kwargs = update.effective_message.reply_text.call_args
    assert "130 ml" in args[0]
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


async def test_silent_chatter_does_not_call_reply(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="he's so cute", deps=deps
    )
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_pipeline_raise_returns_error_reply(deps: PipelineDeps) -> None:
    assert isinstance(deps.llm, StubLLMProvider)
    deps.llm.raise_on_next = RuntimeError("unexpected")
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_awaited_once_with(deps.voice.error_reply)


async def test_text_message_for_non_text_update_does_nothing(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    update.effective_message.text = None
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_strict_mode_drops_unknown_group_silently(deps: PipelineDeps) -> None:
    """`/lock` semantics at the global switch: with auto_enroll off (strict
    "known groups only"), an unknown group is dropped silently — no reply, no
    rows written."""
    deps.runtime = deps.runtime.model_copy(update={"family": FamilyConfig(auto_enroll=False)})
    update, ctx = _make_update_ctx(chat_id=-100777, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    assert deps.db._conn.execute("SELECT COUNT(*) FROM family").fetchone()[0] == 0


async def test_help_command_known_user_returns_english_text(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, text="/help", deps=deps)
    await on_help(update, ctx)
    update.effective_message.reply_text.assert_awaited_once_with(HELP_TEXT_EN)


async def test_help_command_hebrew_input_returns_hebrew_text(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="/help עזרה", deps=deps
    )
    await on_help(update, ctx)
    update.effective_message.reply_text.assert_awaited_once_with(HELP_TEXT_HE)


async def test_help_command_unauthorized_silent(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=42, user_id=22222222, text="/help", deps=deps)
    await on_help(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_start_command_known_user_returns_intro(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="/start", deps=deps
    )
    await on_start(update, ctx)
    update.effective_message.reply_text.assert_awaited_once_with(START_TEXT_EN)


async def test_start_command_hebrew_returns_hebrew_intro(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="/start שלום", deps=deps
    )
    await on_start(update, ctx)
    update.effective_message.reply_text.assert_awaited_once_with(START_TEXT_HE)


async def test_start_command_unauthorized_silent(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=42, user_id=22222222, text="/start", deps=deps)
    await on_start(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_logs_do_not_leak_token(deps: PipelineDeps, caplog: pytest.LogCaptureFixture) -> None:
    deps.settings.TELEGRAM_BOT_TOKEN = SecretStr("DO_NOT_LEAK_TOKEN")
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    with caplog.at_level("DEBUG"):
        await on_text_message(update, ctx)
    assert "DO_NOT_LEAK_TOKEN" not in caplog.text


# --- conversation logging --------------------------------------------------


async def test_conversation_log_captures_inbound_user_text(
    deps: PipelineDeps, caplog: pytest.LogCaptureFixture
) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="fed him 130ml", deps=deps
    )
    with caplog.at_level("INFO", logger="agent.conversation"):
        await on_text_message(update, ctx)
    assert "in:" in caplog.text
    assert "fed him 130ml" in caplog.text
    assert "user=22222222" in caplog.text
    assert "sender=Dad" in caplog.text


async def test_conversation_log_captures_outbound_pipeline_reply(
    deps: PipelineDeps, caplog: pytest.LogCaptureFixture
) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="fed him 130ml", deps=deps
    )
    with caplog.at_level("INFO", logger="agent.conversation"):
        await on_text_message(update, ctx)
    assert "out:" in caplog.text
    assert "source=pipeline" in caplog.text
    assert "130 ml" in caplog.text


async def test_conversation_log_marks_silence_explicitly(
    deps: PipelineDeps, caplog: pytest.LogCaptureFixture
) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="he's so cute", deps=deps
    )
    with caplog.at_level("INFO", logger="agent.conversation"):
        await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    assert "out: (silent)" in caplog.text


async def test_conversation_log_captures_help_command(
    deps: PipelineDeps, caplog: pytest.LogCaptureFixture
) -> None:
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, text="/help", deps=deps)
    with caplog.at_level("INFO", logger="agent.conversation"):
        await on_help(update, ctx)
    assert "in: /help" in caplog.text
    assert "source=help" in caplog.text


async def test_conversation_log_truncates_very_long_payload(
    deps: PipelineDeps, caplog: pytest.LogCaptureFixture
) -> None:
    long_text = "x" * 2000
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text=long_text, deps=deps
    )
    with caplog.at_level("INFO", logger="agent.conversation"):
        await on_text_message(update, ctx)
    # Truncated form embeds the overflow count, not the full 2000 chars.
    assert "+1500 chars" in caplog.text


async def test_conversation_log_does_not_leak_bot_token(
    deps: PipelineDeps, caplog: pytest.LogCaptureFixture
) -> None:
    """Even though the SecretFilter lives in main._configure_logging,
    the conversation logger must not bake the token into its records
    via its message format."""
    deps.settings.TELEGRAM_BOT_TOKEN = SecretStr("CONV_DO_NOT_LEAK")
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="fed him 130ml", deps=deps
    )
    with caplog.at_level("INFO", logger="agent.conversation"):
        await on_text_message(update, ctx)
    assert "CONV_DO_NOT_LEAK" not in caplog.text


# --- /checkup --------------------------------------------------------------


async def test_checkup_replies_and_writes_note(deps: PipelineDeps, tmp_path: Path) -> None:
    # Log a feed today so the summary has content.
    deps.family_repo(ALLOWED_GROUP).insert_event(
        baby="baby",
        logged_by="Mom",
        args=LogEventArgs.model_validate(
            {"type": "feed", "ts": (NOW - timedelta(hours=1)).isoformat(), "amount_ml": 120},
            context={"now": NOW},
        ),
    )
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="/checkup 7", deps=deps
    )
    await on_checkup(update, ctx)
    update.effective_message.reply_text.assert_awaited_once()
    sent = update.effective_message.reply_text.call_args.args[0]
    assert "Checkup summary" in sent
    assert "120" in sent
    # A note was written into the vault.
    notes = list((tmp_path / "vault" / "Baby Log").glob("Checkup *.md"))
    assert len(notes) == 1


async def test_checkup_rejected_for_unauthorized(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=999, user_id=22222222, text="/checkup", deps=deps)
    await on_checkup(update, ctx)
    update.effective_message.reply_text.assert_not_awaited()


# --- voice notes -----------------------------------------------------------


def _voice_update_ctx(
    *,
    chat_id: int,
    user_id: int,
    deps: PipelineDeps,
    duration: int = 3,
    file_size: int | None = 2000,
) -> tuple[Any, Any]:
    update, ctx = _make_update_ctx(chat_id=chat_id, user_id=user_id, deps=deps)
    update.effective_message.text = None
    voice = AsyncMock()
    voice.file_id = "voice-123"
    voice.duration = duration
    voice.file_size = file_size
    update.effective_message.voice = voice
    update.effective_message.chat = update.effective_chat
    tg_file = AsyncMock()
    tg_file.download_to_drive = AsyncMock()
    ctx.bot.get_file = AsyncMock(return_value=tg_file)
    return update, ctx


def _voice_deps(deps: PipelineDeps, transcript: str) -> PipelineDeps:
    deps.transcriber = StubTranscriber(transcript)
    return deps


async def test_voice_note_transcribes_logs_and_echoes(deps: PipelineDeps) -> None:
    deps.transcriber = StubTranscriber("fed him 130ml just now")
    update, ctx = _voice_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    await on_voice_message(update, ctx)
    ctx.bot.get_file.assert_awaited_once()
    update.effective_message.reply_text.assert_awaited_once()
    sent = update.effective_message.reply_text.call_args.args[0]
    assert "fed him 130ml just now" in sent  # transcript echoed
    assert "130 ml" in sent  # plus the normal confirmation
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


async def test_voice_unauthorized_does_not_download(deps: PipelineDeps) -> None:
    deps = _voice_deps(deps, "fed him 130ml")
    update, ctx = _voice_update_ctx(chat_id=999, user_id=22222222, deps=deps)
    await on_voice_message(update, ctx)
    ctx.bot.get_file.assert_not_called()
    update.effective_message.reply_text.assert_not_called()


async def test_voice_too_long_rejected_without_download(deps: PipelineDeps) -> None:
    deps = _voice_deps(deps, "fed him 130ml")
    update, ctx = _voice_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps, duration=99999
    )
    await on_voice_message(update, ctx)
    ctx.bot.get_file.assert_not_called()
    update.effective_message.reply_text.assert_awaited_once()
    assert "long" in update.effective_message.reply_text.call_args.args[0].lower()


async def test_voice_empty_transcript_replies_failed(deps: PipelineDeps) -> None:
    deps = _voice_deps(deps, "   ")  # blank transcription
    update, ctx = _voice_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    await on_voice_message(update, ctx)
    update.effective_message.reply_text.assert_awaited_once()
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


async def test_voice_disabled_no_op(deps: PipelineDeps) -> None:
    deps.transcriber = None  # feature off
    update, ctx = _voice_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    await on_voice_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_voice_oversize_after_download_rejected(deps: PipelineDeps) -> None:
    # Telegram omitted file_size; the size cap must still hold post-download.
    deps.transcriber = StubTranscriber("fed him 130ml")
    small = deps.runtime.transcription.model_copy(update={"max_file_bytes": 10})
    deps.runtime = deps.runtime.model_copy(update={"transcription": small})
    update, ctx = _voice_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps, file_size=None
    )

    async def _write_big(custom_path: str | None = None) -> None:
        assert custom_path is not None
        Path(custom_path).write_bytes(b"x" * 100)

    ctx.bot.get_file.return_value.download_to_drive = AsyncMock(side_effect=_write_big)
    await on_voice_message(update, ctx)
    update.effective_message.reply_text.assert_awaited_once()
    assert "long" in update.effective_message.reply_text.call_args.args[0].lower()
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


async def test_voice_temp_file_cleaned_on_error(
    deps: PipelineDeps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Raising:
        async def transcribe(self, audio_path: Path, *, language_hint: str | None = None) -> str:
            raise TranscriptionError("boom")

    deps.transcriber = _Raising()
    created: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def _fake_mkstemp(**_kw: object) -> tuple[int, str]:
        fd, path = real_mkstemp(prefix="lullabot-voice-", suffix=".ogg", dir=tmp_path)
        created.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", _fake_mkstemp)
    update, ctx = _voice_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    await on_voice_message(update, ctx)
    assert created and not Path(created[0]).exists()  # temp audio removed on error
    update.effective_message.reply_text.assert_awaited_once()  # failed copy


# --- error handler ---------------------------------------------------------


async def test_on_error_network_error_logs_warning_no_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = AsyncMock()
    ctx.error = NetworkError("dns down")
    with caplog.at_level("WARNING", logger="agent.telegram_bot"):
        await on_error(object(), ctx)  # must not raise
    assert any("will retry" in r.message for r in caplog.records)


async def test_on_error_other_error_logged_as_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = AsyncMock()
    ctx.error = ValueError("boom")
    with caplog.at_level("ERROR", logger="agent.telegram_bot"):
        await on_error(object(), ctx)
    assert any("unhandled error" in r.message for r in caplog.records)


def test_build_application_registers_error_handler(deps: PipelineDeps) -> None:
    app = build_application(deps)
    assert app.error_handlers  # at least one error handler registered


async def test_lock_and_members_are_per_family(deps: PipelineDeps) -> None:
    """Multi-family: /members and /lock act on the CALLER's group, never the
    configured primary. Two families never see or affect each other."""
    group_a, group_b = -100123, -100456
    deps.db.enroll_caregiver(group_a, 111, display_name="MomA")
    deps.db.enroll_caregiver(group_b, 222, display_name="MomB")

    # /members in B lists only B's roster.
    u, c = _make_update_ctx(chat_id=group_b, user_id=222, text="/members", deps=deps)
    await on_members(u, c)
    sent = u.effective_message.reply_text.call_args.args[0]
    assert "MomB" in sent and "MomA" not in sent

    # /lock in A closes only A's enrollment; B stays open.
    u2, c2 = _make_update_ctx(chat_id=group_a, user_id=111, text="/lock", deps=deps)
    await on_lock(u2, c2)
    assert deps.db.get_or_create_family(group_a).enrollment_open is False
    assert deps.db.get_or_create_family(group_b).enrollment_open is True

"""Authorization-boundary tests and telegram handler behavior.

Drive ``on_text_message`` directly with ``AsyncMock`` Telegram objects so the
tests stay fast and hermetic. The pipeline is replaced with a stub that
records whether it was called and what it received.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import Settings
from agent.db import Database
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps
from agent.stub_llm import StubLLMProvider
from agent.telegram_bot import (
    HELP_TEXT_EN,
    HELP_TEXT_HE,
    START_TEXT_EN,
    START_TEXT_HE,
    authorize,
    on_help,
    on_start,
    on_text_message,
)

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
        OLLAMA_MODEL="qwen2.5",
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


def test_authorize_known_chat_known_sender() -> None:
    assert authorize(
        ALLOWED_GROUP, 22222222, allowed_chat_id=ALLOWED_GROUP, sender_map=SENDER_MAP
    ).accepted


def test_authorize_unknown_chat_known_sender() -> None:
    assert not authorize(
        99, 22222222, allowed_chat_id=ALLOWED_GROUP, sender_map=SENDER_MAP
    ).accepted


def test_authorize_known_chat_unknown_sender() -> None:
    assert not authorize(
        ALLOWED_GROUP, 555, allowed_chat_id=ALLOWED_GROUP, sender_map=SENDER_MAP
    ).accepted


def test_authorize_unknown_chat_unknown_sender() -> None:
    assert not authorize(99, 555, allowed_chat_id=ALLOWED_GROUP, sender_map=SENDER_MAP).accepted


def test_authorize_discovery_mode_rejects_with_signal_reason() -> None:
    """When no group is configured the bot accepts nothing but the rejection
    reason carries 'discovery' so the handler can log at INFO instead of DEBUG.
    """
    decision = authorize(-100, 22222222, allowed_chat_id=None, sender_map=SENDER_MAP)
    assert not decision.accepted
    assert "discovery" in decision.reason


def test_authorize_handles_missing_ids() -> None:
    no_chat = authorize(None, 22222222, allowed_chat_id=ALLOWED_GROUP, sender_map=SENDER_MAP)
    no_user = authorize(ALLOWED_GROUP, None, allowed_chat_id=ALLOWED_GROUP, sender_map=SENDER_MAP)
    assert not no_chat.accepted
    assert not no_user.accepted


# --- on_text_message behavioral tests --------------------------------------


async def test_unknown_chat_no_reply(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=42, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    ctx.bot.send_chat_action.assert_not_called()
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


async def test_known_chat_unknown_user_no_reply(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=999, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    ctx.bot.send_chat_action.assert_not_called()


async def test_known_user_wrong_chat_no_reply(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP + 1, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_known_user_known_chat_processed(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_awaited_once()
    args, _kwargs = update.effective_message.reply_text.call_args
    assert "Feed 130 ml" in args[0]
    assert deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


async def test_silent_chatter_does_not_call_reply(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="he's so cute", deps=deps
    )
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_pipeline_raise_returns_error_reply(deps: PipelineDeps) -> None:
    from agent.pipeline import ERROR_REPLY  # noqa: PLC0415

    assert isinstance(deps.llm, StubLLMProvider)
    deps.llm.raise_on_next = RuntimeError("unexpected")
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_awaited_once_with(ERROR_REPLY)


async def test_text_message_for_non_text_update_does_nothing(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    update.effective_message.text = None
    await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_discovery_mode_logs_chat_and_user_ids_at_info(
    deps: PipelineDeps, caplog: pytest.LogCaptureFixture
) -> None:
    """When TELEGRAM_GROUP_ID is unset, the rejected-update log must be INFO
    and must include both ids so the operator can fill in .env."""
    deps.settings.TELEGRAM_GROUP_ID = None
    update, ctx = _make_update_ctx(chat_id=-100777, user_id=22222222, deps=deps)
    update.effective_user.first_name = "Dad"
    with caplog.at_level("INFO", logger="agent.telegram_bot"):
        await on_text_message(update, ctx)
    update.effective_message.reply_text.assert_not_called()
    assert "discovery" in caplog.text
    assert "-100777" in caplog.text
    assert "22222222" in caplog.text


async def test_help_command_known_user_returns_english_text(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="/help", deps=deps
    )
    await on_help(update, ctx)
    update.effective_message.reply_text.assert_awaited_once_with(HELP_TEXT_EN)


async def test_help_command_hebrew_input_returns_hebrew_text(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(
        chat_id=ALLOWED_GROUP, user_id=22222222, text="/help עזרה", deps=deps
    )
    await on_help(update, ctx)
    update.effective_message.reply_text.assert_awaited_once_with(HELP_TEXT_HE)


async def test_help_command_unauthorized_silent(deps: PipelineDeps) -> None:
    update, ctx = _make_update_ctx(
        chat_id=42, user_id=22222222, text="/help", deps=deps
    )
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
    update, ctx = _make_update_ctx(
        chat_id=42, user_id=22222222, text="/start", deps=deps
    )
    await on_start(update, ctx)
    update.effective_message.reply_text.assert_not_called()


async def test_logs_do_not_leak_token(deps: PipelineDeps, caplog: pytest.LogCaptureFixture) -> None:
    deps.settings.TELEGRAM_BOT_TOKEN = SecretStr("DO_NOT_LEAK_TOKEN")
    update, ctx = _make_update_ctx(chat_id=ALLOWED_GROUP, user_id=22222222, deps=deps)
    with caplog.at_level("DEBUG"):
        await on_text_message(update, ctx)
    assert "DO_NOT_LEAK_TOKEN" not in caplog.text

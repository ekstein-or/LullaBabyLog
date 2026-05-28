"""Defense in depth around the silence rule.

If the model ever regresses to producing a literal ``""`` (or any
quote-only / placeholder reply) we want the bot to send nothing on the
wire, not echo the placeholder. Covered by:

1. Unit tests on :func:`agent.pipeline.normalize_reply`.
2. An integration test driving the pipeline with a fake provider that
   returns ``""``, asserting the pipeline returns the empty string and
   nothing is sent to Telegram.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import Settings
from agent.db import Database
from agent.llm import LLMResponse, SystemPrompt
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps, handle_message, normalize_reply

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


@pytest.mark.parametrize(
    "raw",
    [
        '""',
        "''",
        "``",
        "“”",
        "()",
        "(silent)",
        " (silent) ",
        "(empty)",
        "<empty>",
        "[silent]",
        "(no reply)",
        "n/a",
        '"(silent)"',
        "   ",
        "",
    ],
)
def test_normalize_reply_collapses_silent_markers(raw: str) -> None:
    assert normalize_reply(raw) == ""


@pytest.mark.parametrize(
    "raw",
    [
        "(No response — this is silent chatter unrelated to baby care logging.)",
        "No output needed — waiting for the next log entry or question.",
        "(staying silent)",
        "Nothing to log here.",
        "Nothing to add.",
        "Nothing to say.",
        "no response",
        "(No response)",
        "No reply needed.",
        "Waiting for the next entry.",
        "Silent chatter — no log entry.",
        "This is silent chatter; staying quiet.",
    ],
)
def test_normalize_reply_collapses_meta_prose(raw: str) -> None:
    assert normalize_reply(raw) == ""


@pytest.mark.parametrize(
    "raw",
    [
        # Meta phrase but with real data — let it through.
        "Nothing to log between 14:00 and 15:00 🍼",
        "No output today — last feed was 130 ml at 14:00.",
        "Waiting for the next 130 ml feed; last one at 14:00 🍼",
    ],
)
def test_normalize_reply_preserves_meta_phrase_with_data(raw: str) -> None:
    assert normalize_reply(raw) == raw.strip()


@pytest.mark.parametrize(
    "raw",
    [
        "130 ml at 14:00, Dad 🍼",
        "130 ml (formula) at 14:00, Dad 🍼",
        "Got it.",
        "האכלה 130 מל בשעה 14:00.",
        "1.",
        "0 ml today.",
    ],
)
def test_normalize_reply_preserves_real_text(raw: str) -> None:
    assert normalize_reply(raw) == raw.strip()


# --- integration with the pipeline ----------------------------------------


class _QuoteEchoProvider:
    """Returns whatever ``reply`` you hand it, simulating the historical
    regression where the model echoed the words from the prompt."""

    def __init__(self, reply: str) -> None:
        self._reply = reply

    async def complete(
        self,
        *,
        system: SystemPrompt,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> LLMResponse:
        return LLMResponse(text=self._reply, stop_reason="end_turn")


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


def _deps(tmp_path: Path, reply: str) -> PipelineDeps:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obs = ObsidianWriter(tmp_path / "vault", TZ)
    return PipelineDeps(
        llm=_QuoteEchoProvider(reply),
        db=db,
        obsidian=obs,
        settings=_settings(tmp_path),
        clock=clock,
        tz=TZ,
    )


async def test_pipeline_returns_empty_when_model_outputs_quote_only(
    tmp_path: Path,
) -> None:
    deps = _deps(tmp_path, '""')
    reply = await handle_message(
        chat_id=42, user_id=22222222, text="hi friend", deps=deps
    )
    assert reply == ""


async def test_pipeline_returns_empty_when_model_outputs_silent_marker(
    tmp_path: Path,
) -> None:
    deps = _deps(tmp_path, "(silent)")
    reply = await handle_message(
        chat_id=42, user_id=22222222, text="he's so cute", deps=deps
    )
    assert reply == ""


async def test_pipeline_passes_real_reply_through(tmp_path: Path) -> None:
    deps = _deps(tmp_path, "130 ml (formula) at 14:00, Dad 🍼")
    reply = await handle_message(
        chat_id=42, user_id=22222222, text="fed 130ml", deps=deps
    )
    assert reply == "130 ml (formula) at 14:00, Dad 🍼"

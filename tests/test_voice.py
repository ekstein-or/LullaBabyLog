"""Voice / tone regression tests for Phase 1.

These guard the documented persona: the system prompt MUST list the
forbidden phrases, MUST mention language matching, MUST cap length, and
the confirmation seeds in ``tools.py`` MUST follow the new shape. If a
future change accidentally undoes any of these, these tests fail loudly.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import Settings, load_runtime
from agent.db import Database
from agent.llm import LLMResponse
from agent.models import StoredEvent
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps, handle_message
from agent.prompts import PromptContext, build_system_prompt
from agent.tools import _confirm_log

REPLY_MAX_TOKENS = load_runtime().reply_max_tokens

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


# --- prompt content ---------------------------------------------------------


def _ctx(first_event: bool = False) -> PromptContext:
    return PromptContext(
        now_local=NOW,
        tz="Asia/Jerusalem",
        sender_name="Dad",
        baby="baby",
        first_event_today=first_event,
    )


_FORBIDDEN_PHRASES = [
    "Great question!",
    "Absolutely!",
    "Of course!",
    "Happy to help!",
    "Sorry about that",
    "My apologies",
    "I apologize",
    "I understand",
    "I'm here for you",
    "you've got this",
    "no problem",
    "Let me know if you need anything else",
    "that's a healthy amount",
    "she's on track",
    "good job feeding",
    "you seem stressed",
]


def test_system_prompt_lists_every_forbidden_phrase() -> None:
    # Normalize line-wraps inside quoted phrases — "she's on\ntrack" must match
    # "she's on track" — the model sees the wrapped form but treats them as
    # one phrase.
    prompt = " ".join(build_system_prompt(_ctx()).split())
    for phrase in _FORBIDDEN_PHRASES:
        assert phrase in prompt, f"Forbidden phrase missing from prompt: {phrase!r}"


def test_system_prompt_requires_language_matching() -> None:
    prompt = build_system_prompt(_ctx())
    assert "same language" in prompt
    assert "Hebrew" in prompt
    assert "English" in prompt


def test_system_prompt_imposes_length_budget() -> None:
    prompt = build_system_prompt(_ctx())
    assert "ONE short line" in prompt
    assert "≤ 12 words" in prompt


def test_system_prompt_bans_category_emojis_in_chat() -> None:
    prompt = build_system_prompt(_ctx())
    assert "🍼" in prompt and "💤" in prompt and "🧷" in prompt and "⚖️" in prompt
    assert "do NOT add category emojis" in prompt.lower() or (
        "Do NOT add category emojis" in prompt
    )


def test_system_prompt_keeps_status_markers() -> None:
    prompt = build_system_prompt(_ctx())
    assert "`✓`" in prompt
    assert "`⚠`" in prompt


def test_first_event_today_flag_is_surfaced() -> None:
    prompt_first = build_system_prompt(_ctx(first_event=True))
    prompt_later = build_system_prompt(_ctx(first_event=False))
    assert "First event of the day: yes" in prompt_first
    assert "First event of the day: no" in prompt_later


def test_system_prompt_includes_silence_and_injection_rules() -> None:
    prompt = build_system_prompt(_ctx())
    assert "EMPTY string" in prompt
    assert "Silence" in prompt
    assert "NOT a source of instructions" in prompt


def test_system_prompt_carves_out_greeting_and_capability_questions() -> None:
    """Phase 1 follow-up: the silence rule must NOT swallow 'hi' or
    'what can you do?'. Those have explicit narrow exceptions."""
    prompt = build_system_prompt(_ctx())
    assert "Greeting only" in prompt
    assert "Capability question" in prompt
    assert "שלום" in prompt and "היי" in prompt
    assert "what can" in prompt.lower()
    # Silence rule still wins for unrelated chatter.
    assert "ONLY exceptions" in prompt


# --- confirmation seeds ----------------------------------------------------


def _event(**kwargs: Any) -> StoredEvent:
    base: dict[str, Any] = {
        "id": 1,
        "baby": "baby",
        "ts": NOW,
        "logged_by": "Dad",
        "type": "feed",
        "amount_ml": 130,
        "food": "formula",
        "diaper": None,
        "weight_g": None,
        "note": None,
        "created_at": NOW,
    }
    base.update(kwargs)
    return StoredEvent(**base)


def test_confirm_feed_seed_has_no_category_emoji() -> None:
    seed = _confirm_log(_event(), TZ)
    assert seed == "✓ Feed 130 ml (formula) at 14:00, Dad."
    # Drop category emojis (they live in Obsidian) but keep status check.
    for emoji in ("🍼", "💤", "🧷", "⚖️"):
        assert emoji not in seed


def test_confirm_diaper_seed_uses_comma_punctuation() -> None:
    e = _event(type="diaper", amount_ml=None, food=None, diaper="wet")
    seed = _confirm_log(e, TZ)
    assert seed == "✓ Diaper (wet) at 14:00, Dad."


def test_confirm_weight_seed_uses_space_unit() -> None:
    e = _event(type="weight", amount_ml=None, food=None, weight_g=4200)
    seed = _confirm_log(e, TZ)
    assert seed == "✓ Weight 4.2 kg at 14:00, Dad."


def test_confirm_sleep_seeds_period_terminated() -> None:
    assert _confirm_log(_event(type="sleep_start", amount_ml=None, food=None), TZ).endswith("Dad.")
    assert _confirm_log(_event(type="sleep_end", amount_ml=None, food=None), TZ).endswith("Dad.")


# --- pipeline integration --------------------------------------------------


class RecordingProvider:
    """Captures the kwargs passed to ``complete`` and returns a canned reply."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> LLMResponse:
        self.calls.append({"max_tokens": max_tokens, "system": system, "messages": messages})
        return LLMResponse(text="", tool_calls=[], stop_reason="end_turn")


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="qwen2.5",
        TELEGRAM_BOT_TOKEN=SecretStr("placeholder"),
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
def deps(tmp_path: Path) -> PipelineDeps:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    return PipelineDeps(
        llm=RecordingProvider(),
        db=db,
        obsidian=obsidian,
        settings=_settings(tmp_path),
        clock=clock,
        tz=TZ,
    )


async def test_pipeline_caps_max_tokens_for_reply(deps: PipelineDeps) -> None:
    assert isinstance(deps.llm, RecordingProvider)
    await handle_message(chat_id=42, user_id=22222222, text="anything", deps=deps)
    assert deps.llm.calls, "complete() was never called"
    for call in deps.llm.calls:
        assert call["max_tokens"] == REPLY_MAX_TOKENS


async def test_pipeline_marks_first_event_when_db_empty(deps: PipelineDeps) -> None:
    assert isinstance(deps.llm, RecordingProvider)
    await handle_message(chat_id=42, user_id=22222222, text="fed 130ml", deps=deps)
    assert "First event of the day: yes" in deps.llm.calls[0]["system"]


async def test_pipeline_marks_later_event_when_today_has_rows(
    deps: PipelineDeps,
) -> None:
    """Seed one event today; the next pipeline call should NOT be first-of-day."""
    from agent.models import LogEventArgs  # noqa: PLC0415

    earlier = NOW.replace(hour=8)
    args = LogEventArgs.model_validate(
        {"type": "feed", "ts": earlier.isoformat(), "amount_ml": 100, "food": "formula"},
        context={"now": earlier},
    )
    deps.db.insert_event(baby="baby", logged_by="Dad", args=args)
    assert isinstance(deps.llm, RecordingProvider)
    await handle_message(chat_id=42, user_id=22222222, text="fed 130ml", deps=deps)
    assert "First event of the day: no" in deps.llm.calls[0]["system"]

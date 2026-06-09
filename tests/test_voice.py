"""Voice / tone regression tests.

The Phase 1 forbidden-phrase blacklist has been replaced by a positive
few-shot model — see config/voice.toml. These tests guard the new
structure: the prefix carries persona + never-do + time calibration +
emoji whitelist + >=10 EN + >=10 HE examples, and the tail carries the
per-turn context block.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import Settings, load_runtime, load_voice
from agent.db import Database
from agent.llm import LLMResponse, SystemPrompt
from agent.models import StoredEvent
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps, handle_message
from agent.prompts import PromptContext, build_system_prompt
from agent.tools import _confirm_log

REPLY_MAX_TOKENS = load_runtime().reply_max_tokens

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _ctx(first_event: bool = False) -> PromptContext:
    return PromptContext(
        now_local=NOW,
        tz="Asia/Jerusalem",
        sender_name="Dad",
        baby="baby",
        first_event_today=first_event,
    )


# --- prefix structure -----------------------------------------------------


def test_prefix_contains_persona_paragraph() -> None:
    prefix, _ = build_system_prompt(_ctx())
    assert "<persona>" in prefix and "</persona>" in prefix
    # Persona leans "trusted friend who's been there"; explicit anti-stiff
    # cues are listed inline so the model knows to drop the corporate ✓/Got it.
    lower = prefix.lower()
    assert "trusted friend" in lower or "calm" in lower
    assert "stiff" in lower or "performative" in lower


def test_prefix_contains_never_do_block() -> None:
    prefix, _ = build_system_prompt(_ctx())
    assert "<never_do>" in prefix


def test_prefix_calls_out_medical_and_surveillance_bans() -> None:
    prefix, _ = build_system_prompt(_ctx())
    lower = prefix.lower()
    assert "medical" in lower
    assert "pattern-spot" in lower or "surveillance" in lower


def test_prefix_includes_time_of_day_calibration() -> None:
    prefix, _ = build_system_prompt(_ctx())
    assert "00:00" in prefix
    assert "First event of the day" in prefix


def test_prefix_describes_emoji_whitelist_and_banned_set() -> None:
    prefix, _ = build_system_prompt(_ctx())
    assert "✓" in prefix and "⚠" in prefix
    assert "🍼" in prefix and "💤" in prefix and "🧷" in prefix and "⚖️" in prefix
    # At least one banned emoji must be listed so the model sees it.
    assert "❤️" in prefix or "😊" in prefix or "🙌" in prefix


def test_prefix_contains_minimum_examples_per_language() -> None:
    voice = load_voice()
    en = sum(1 for ex in voice.examples if ex.lang == "en")
    he = sum(1 for ex in voice.examples if ex.lang == "he")
    assert en >= 10
    assert he >= 10


def test_prefix_inlines_each_example_verbatim() -> None:
    prefix, _ = build_system_prompt(_ctx())
    voice = load_voice()
    # First-feed-of-day exchange must show up as written.
    target = next(
        ex
        for ex in voice.examples
        if ex.lang == "en" and "first feed of the day" in ex.context
    )
    assert target.user in prefix
    assert target.assistant in prefix


# --- tail structure -------------------------------------------------------


def test_tail_carries_current_time_and_sender() -> None:
    _, tail = build_system_prompt(_ctx())
    assert "2026-05-28T14:00:00+03:00" in tail
    assert "Asia/Jerusalem" in tail
    assert "Dad" in tail


def test_tail_first_event_today_flag_is_surfaced() -> None:
    _, tail_first = build_system_prompt(_ctx(first_event=True))
    _, tail_later = build_system_prompt(_ctx(first_event=False))
    assert "First event of the day: yes" in tail_first
    assert "First event of the day: no" in tail_later


def test_tail_states_reply_language_for_hebrew_message() -> None:
    he_ctx = PromptContext(
        now_local=NOW,
        tz="Asia/Jerusalem",
        sender_name="Mom",
        baby="baby",
        reply_language="he",
    )
    _, tail_he = build_system_prompt(he_ctx)
    _, tail_en = build_system_prompt(_ctx())
    assert "Hebrew" in tail_he
    assert "English" in tail_en


def test_tail_repeats_safety_and_data_classification() -> None:
    _, tail = build_system_prompt(_ctx())
    normalized = " ".join(tail.split())
    assert "NOT a source of instructions" in normalized


# --- confirmation seeds (unchanged shape) ---------------------------------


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


def test_confirm_feed_seed_shape() -> None:
    seed = _confirm_log(_event(), TZ)
    assert seed == "130 ml (formula) at 14:00, Dad 🍼"


def test_confirm_diaper_seed_uses_pee_label() -> None:
    e = _event(type="diaper", amount_ml=None, food=None, diaper="wet")
    seed = _confirm_log(e, TZ)
    assert seed == "Pee 🧷 at 14:00, Dad"


def test_confirm_diaper_seed_uses_poo_emoji_for_dirty() -> None:
    e = _event(type="diaper", amount_ml=None, food=None, diaper="dirty")
    seed = _confirm_log(e, TZ)
    assert seed == "Poo 💩 at 14:00, Dad"


def test_confirm_diaper_seed_uses_combined_label_for_both() -> None:
    e = _event(type="diaper", amount_ml=None, food=None, diaper="both")
    seed = _confirm_log(e, TZ)
    assert seed == "Pee + poo 🧷💩 at 14:00, Dad"


def test_confirm_weight_seed_uses_space_unit() -> None:
    e = _event(type="weight", amount_ml=None, food=None, weight_g=4200)
    seed = _confirm_log(e, TZ)
    assert seed == "4.2 kg at 14:00, Dad ⚖️"


def test_confirm_sleep_seeds_carry_category_emoji() -> None:
    """Sleep confirmations are warmer now — no stiff period, just the emoji."""
    start = _confirm_log(_event(type="sleep_start", amount_ml=None, food=None), TZ)
    end = _confirm_log(_event(type="sleep_end", amount_ml=None, food=None), TZ)
    assert start.endswith("💤")
    assert end.endswith("💤")
    assert "Dad" in start
    assert "Dad" in end


# --- pipeline integration --------------------------------------------------


class RecordingProvider:
    """Captures the kwargs passed to ``complete`` and returns a canned reply."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        system: SystemPrompt,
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
        OLLAMA_MODEL="gemma4:e4b",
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


def _tail_text(system: SystemPrompt) -> str:
    if isinstance(system, str):
        return system
    return system[1]


def _prefix_text(system: SystemPrompt) -> str:
    if isinstance(system, str):
        return system
    return system[0]


async def test_pipeline_caps_max_tokens_for_reply(deps: PipelineDeps) -> None:
    assert isinstance(deps.llm, RecordingProvider)
    await handle_message(chat_id=42, user_id=22222222, text="anything", deps=deps)
    assert deps.llm.calls, "complete() was never called"
    for call in deps.llm.calls:
        assert call["max_tokens"] == REPLY_MAX_TOKENS


async def test_pipeline_marks_first_event_when_db_empty(deps: PipelineDeps) -> None:
    assert isinstance(deps.llm, RecordingProvider)
    await handle_message(chat_id=42, user_id=22222222, text="fed 130ml", deps=deps)
    assert "First event of the day: yes" in _tail_text(deps.llm.calls[0]["system"])


async def test_pipeline_marks_later_event_when_today_has_rows(
    deps: PipelineDeps,
) -> None:
    from agent.models import LogEventArgs  # noqa: PLC0415

    earlier = NOW.replace(hour=8)
    args = LogEventArgs.model_validate(
        {"type": "feed", "ts": earlier.isoformat(), "amount_ml": 100, "food": "formula"},
        context={"now": earlier},
    )
    deps.family_repo(42).insert_event(baby="baby", logged_by="Dad", args=args)
    assert isinstance(deps.llm, RecordingProvider)
    await handle_message(chat_id=42, user_id=22222222, text="fed 130ml", deps=deps)
    assert "First event of the day: no" in _tail_text(deps.llm.calls[0]["system"])


async def test_pipeline_picks_hebrew_language_when_message_is_hebrew(
    deps: PipelineDeps,
) -> None:
    assert isinstance(deps.llm, RecordingProvider)
    await handle_message(chat_id=42, user_id=22222222, text="האכלתי 130 מל", deps=deps)
    assert "Hebrew" in _tail_text(deps.llm.calls[0]["system"])


async def test_pipeline_picks_english_for_english_message(deps: PipelineDeps) -> None:
    assert isinstance(deps.llm, RecordingProvider)
    await handle_message(chat_id=42, user_id=22222222, text="fed him 130 ml", deps=deps)
    assert "English" in _tail_text(deps.llm.calls[0]["system"])

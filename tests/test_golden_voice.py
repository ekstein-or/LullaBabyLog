"""Golden-path voice fixtures.

We embed the canonical few-shot exchanges from config/voice.toml as
test fixtures and assert that:

1. Each exchange's assistant reply still appears verbatim in the
   prefix (no drift between the loaded config and what the model
   sees).
2. The English and Hebrew variants are both present.

The live-model regression suite lives in :mod:`tests.live_smoke` and is
run on demand against the real Anthropic API.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from agent.config import load_voice
from agent.prompts import PromptContext, build_system_prompt

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _prefix() -> str:
    ctx = PromptContext(now_local=NOW, tz="Asia/Jerusalem", sender_name="Dad", baby="baby")
    prefix, _ = build_system_prompt(ctx)
    return prefix


@pytest.mark.parametrize(
    "context",
    [
        "daytime feed, formula",
        "first feed of the day, morning",
        "late-night feed, very short",
        "diaper, wet",
        "diaper, dirty",
        "sleep start",
        "sleep end after long nap",
        "weight",
        "query, total today",
        "correction",
    ],
)
def test_english_exchange_is_inlined(context: str) -> None:
    prefix = _prefix()
    voice = load_voice()
    target = next(ex for ex in voice.examples if ex.lang == "en" and ex.context == context)
    assert target.user in prefix
    if target.assistant:
        assert target.assistant in prefix


@pytest.mark.parametrize(
    "context",
    [
        "daytime feed, formula",
        "first feed of the day, morning",
        "late-night feed",
        "diaper, dirty",
        "sleep start",
        "sleep end",
        "weight",
        "query, total today",
        "correction",
        "greeting",
    ],
)
def test_hebrew_exchange_is_inlined(context: str) -> None:
    prefix = _prefix()
    voice = load_voice()
    target = next(ex for ex in voice.examples if ex.lang == "he" and ex.context == context)
    assert target.user in prefix
    if target.assistant:
        assert target.assistant in prefix


def test_silent_chatter_example_is_present_with_empty_assistant() -> None:
    voice = load_voice()
    silent = [
        ex
        for ex in voice.examples
        if "silent chatter" in ex.context and ex.assistant == ""
    ]
    assert len(silent) >= 2  # one EN and one HE


def test_no_banned_emoji_appears_in_any_assistant_example() -> None:
    voice = load_voice()
    banned = set(voice.emoji.banned)
    for ex in voice.examples:
        for emoji in banned:
            assert emoji not in ex.assistant, (
                f"Banned emoji {emoji!r} found in example: {ex.context}"
            )

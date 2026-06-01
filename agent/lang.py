"""Language detection helpers.

A single shared utility used by the Telegram command handlers, the
onboarding state machine, the proactive scheduler, and the stub LLM
provider. The implementation is a cheap codepoint check: anything in
the Hebrew Unicode block (U+0590 to U+05FF) wins. Mixed text counts as
Hebrew if any Hebrew character is present; that matches how a native
Hebrew speaker types ("WhatsApp share").
"""

from __future__ import annotations

from typing import Literal

# The two reply languages the bot speaks. Defined in this leaf module so any
# layer (prompts, tools, scheduler) can share the type without an import cycle.
Language = Literal["en", "he"]

# Hebrew Unicode block bounds: U+0590 (ECCLESIASTICAL HEBREW PUNCTUATION
# SOF PASUQ) through U+05FF. Quoted as the literal characters here so the
# bounds are obvious at the call site.
_HEBREW_LOW = "֐"
_HEBREW_HIGH = "׿"


def looks_hebrew(text: str | None) -> bool:
    """Return True if ``text`` contains at least one Hebrew character."""
    if not text:
        return False
    return any(_HEBREW_LOW <= ch <= _HEBREW_HIGH for ch in text)


__all__ = ["Language", "looks_hebrew"]

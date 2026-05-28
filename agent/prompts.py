"""System-prompt builder.

The prompt is split into two pieces. The **prefix** is stable across a
caregiver's day (persona, never-do list, time-of-day calibration,
emoji policy, and the few-shot exchange block) and is large (~2-3k
tokens). The pipeline marks it with ``cache_control`` so Anthropic can
serve subsequent turns from cache.

The **tail** is small and changes every turn: current local time,
sender, latest message language, baby profile snapshot, and the rules /
safety footer. Rendered via ``str.format()`` against the
``system_template`` in ``config/voice.toml``.

Nothing secret is ever embedded — only the time, the sender, the baby
tag, profile read-outs, and a few booleans.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from agent.config import EmojiPolicy, VoiceConfig, VoiceExample, load_voice

# Loaded once at import time. Tests that point LULLABOT_CONFIG_DIR at a
# fixture directory before importing agent.prompts pick that voice up.
_DEFAULT_VOICE: VoiceConfig = load_voice()


ReplyLanguage = Literal["en", "he"]


@dataclass(frozen=True)
class PromptContext:
    now_local: datetime
    tz: str
    sender_name: str
    baby: str
    reply_language: ReplyLanguage = "en"
    first_event_today: bool = False
    consented_name: str | None = None
    # Kept for backward compatibility with callers that still pass these;
    # the new prompt no longer drives implicit consent off them.
    name_offer_outstanding: bool = True
    optional_fields_offered: bool = False
    gender: str | None = None
    dob: str | None = None
    weight_g: float | None = None
    height_cm: float | None = None


def build_system_prompt(
    ctx: PromptContext, voice: VoiceConfig | None = None
) -> tuple[str, str]:
    """Return ``(cacheable_prefix, dynamic_tail)``.

    The pipeline sends them as two ``system`` blocks; the prefix carries
    a ``cache_control`` breakpoint when prompt caching is enabled.
    """
    cfg = voice if voice is not None else _DEFAULT_VOICE
    prefix = _build_prefix(cfg)
    tail = _build_tail(ctx, cfg)
    return prefix, tail


def _build_prefix(cfg: VoiceConfig) -> str:
    parts: list[str] = [
        "<persona>",
        cfg.persona.strip(),
        "</persona>",
        "",
        "<never_do>",
        *(f"- {item}" for item in cfg.never_do),
        "</never_do>",
        "",
        "<time_of_day>",
        cfg.time_calibration.strip(),
        "</time_of_day>",
        "",
        _emoji_block(cfg.emoji),
        "",
        "<examples>",
        "These are the model of how to reply — verbatim, in the caregiver's",
        "language. Match the register, length, and emoji usage shown here.",
        "",
    ]
    parts.extend(_format_example(ex) for ex in cfg.examples)
    parts.append("</examples>")
    return "\n".join(parts)


def _emoji_block(emoji: EmojiPolicy) -> str:
    return (
        "<emoji>\n"
        f"- Status markers (always allowed on confirmations): {' '.join(emoji.status)}\n"
        f"- Category emojis (use one per event reply): {' '.join(emoji.category)}\n"
        f"- Warm context emojis (use sparingly, time-of-day appropriate): "
        f"{' '.join(emoji.context)}\n"
        f"- Banned (do NOT use): {' '.join(emoji.banned)}\n"
        "</emoji>"
    )


def _format_example(ex: VoiceExample) -> str:
    """Render one example. Silent rows omit the ``assistant:`` line entirely.

    The previous wording ("(silence — reply with empty string)") was
    being echoed by the model as the literal characters ``""``. We now
    use an out-of-band meta-note that does not look like text to copy.
    """
    lang_label = "EN" if ex.lang == "en" else "HE"
    header = f"[{lang_label} — {ex.context}]"
    user_line = f"user: {ex.user}"
    if not ex.assistant:
        return (
            f"{header}\n"
            f"{user_line}\n"
            f"(assistant: produces no output at all — sends zero "
            f"characters back to Telegram for this turn)\n"
        )
    return f"{header}\n{user_line}\nassistant: {ex.assistant}\n"


def _build_tail(ctx: PromptContext, cfg: VoiceConfig) -> str:
    return cfg.system_template.format(
        now_local=ctx.now_local.isoformat(timespec="seconds"),
        tz=ctx.tz,
        sender_name=ctx.sender_name,
        baby=ctx.baby,
        reply_language="Hebrew" if ctx.reply_language == "he" else "English",
        first_event_today="yes" if ctx.first_event_today else "no",
        consented_name_str=ctx.consented_name or "not set",
        gender_str=ctx.gender or "unknown",
        dob_str=ctx.dob or "unknown",
        weight_str=f"{ctx.weight_g:g} g" if ctx.weight_g else "unknown",
        height_str=f"{ctx.height_cm:g} cm" if ctx.height_cm else "unknown",
    )


__all__ = ["PromptContext", "ReplyLanguage", "build_system_prompt"]

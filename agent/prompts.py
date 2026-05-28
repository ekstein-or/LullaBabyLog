"""System-prompt builder.

Rebuilt every turn so the model always sees the current local time,
sender name, and a couple of small context flags. Nothing secret is ever
embedded — only the time, the sender, the baby tag, and a few booleans
the model uses to decide whether a soft acknowledgement is appropriate.

The voice spec ('quiet night-shift partner', warm but terse) lives in
``config/voice.toml`` (rendered via ``str.format()``); downstream layers
(``tools.py`` confirmation seeds, ``pipeline.py`` max-tokens cap) enforce
the boundaries the prompt asks for.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from agent.config import VoiceConfig, load_voice

# Loaded once at import time. Tests that point LULLABOT_CONFIG_DIR at a
# fixture directory before importing agent.prompts pick that voice up.
_DEFAULT_VOICE: VoiceConfig = load_voice()


@dataclass(frozen=True)
class PromptContext:
    now_local: datetime
    tz: str
    sender_name: str
    baby: str
    first_event_today: bool = False
    consented_name: str | None = None
    name_offer_outstanding: bool = True
    optional_fields_offered: bool = False
    gender: str | None = None
    dob: str | None = None
    weight_g: float | None = None
    height_cm: float | None = None


def build_system_prompt(ctx: PromptContext, voice: VoiceConfig | None = None) -> str:
    cfg = voice if voice is not None else _DEFAULT_VOICE
    return cfg.system_template.format(
        now_local=ctx.now_local.isoformat(timespec="seconds"),
        tz=ctx.tz,
        sender_name=ctx.sender_name,
        baby=ctx.baby,
        first_event_today="yes" if ctx.first_event_today else "no",
        consented_name_str=ctx.consented_name or "not set",
        name_offer_outstanding="yes" if ctx.name_offer_outstanding else "no",
        optional_fields_offered="yes" if ctx.optional_fields_offered else "no",
        gender_str=ctx.gender or "unknown",
        dob_str=ctx.dob or "unknown",
        weight_str=f"{ctx.weight_g:g} g" if ctx.weight_g else "unknown",
        height_str=f"{ctx.height_cm:g} cm" if ctx.height_cm else "unknown",
    )


__all__ = ["PromptContext", "build_system_prompt"]

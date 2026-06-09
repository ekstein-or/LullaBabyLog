"""Per-message orchestration.

``handle_message`` is the single entry point used by both the CLI harness and
the Telegram layer. It composes the prompt, calls the LLM, dispatches any
tool calls, and returns the final user-facing reply (or ``""`` for silence).

The pipeline never raises into its caller. Provider/DB/filesystem failures are
caught and converted into a brief user-facing notice, with detailed context
logged (without secrets).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from agent.clock import Clock
from agent.config import (
    InsightsConfig,
    RuntimeConfig,
    Settings,
    VoiceConfig,
    load_insights,
    load_runtime,
    load_voice,
)
from agent.db import Database
from agent.identity import IdentityResolver
from agent.lang import looks_hebrew
from agent.llm import LLMError, LLMProvider, LLMResponse, ToolCall
from agent.obsidian import ObsidianWriter
from agent.prompts import PromptContext, ReplyLanguage, build_system_prompt
from agent.repository import FamilyRepository
from agent.tools import TOOL_SCHEMAS, ToolContext, ToolResult, dispatch_tool
from agent.transcribe import Transcriber

logger = logging.getLogger(__name__)


@dataclass
class PipelineDeps:
    llm: LLMProvider
    db: Database
    # Optional (§15): self-host writes the Obsidian vault; hosted sets None.
    obsidian: ObsidianWriter | None
    settings: Settings
    clock: Clock
    tz: ZoneInfo
    voice: VoiceConfig = field(default_factory=load_voice)
    runtime: RuntimeConfig = field(default_factory=load_runtime)
    insights: InsightsConfig = field(default_factory=load_insights)
    # Voice-note transcriber; None when transcription is disabled in config.
    transcriber: Transcriber | None = None
    # Caregiver identity resolver. Built lazily from db/settings/runtime on
    # first access so the ~dozen construction sites don't all have to wire it;
    # inject explicitly (``_identity=``) only when a test needs a custom one.
    _identity: IdentityResolver | None = None
    # PRD §2 mandates serial per-chat processing. A per-chat asyncio lock
    # prevents two concurrent caregivers from racing the read-modify-write
    # on the daily Obsidian note (and silently dropping an event).
    _chat_locks: dict[int, asyncio.Lock] = field(default_factory=dict)

    @property
    def identity(self) -> IdentityResolver:
        if self._identity is None:
            self._identity = IdentityResolver(
                db=self.db,
                settings=self.settings,
                family=self.runtime.family,
                clock=self.clock,
            )
        return self._identity

    def family_repo(self, chat_id: int) -> FamilyRepository:
        """A :class:`FamilyRepository` bound to the family owning ``chat_id``.

        Resolution is idempotent: a chat that reached this point has already
        passed ``authorize()`` (which provisions the family under the global
        cap / rate limit, or accepts a known one), so the family exists. The
        CLI/test path has no authorize gate, so we get-or-create here — that
        path is single-family and trusted, and the cap is enforced only at the
        Telegram boundary.
        """
        family = self.db.get_or_create_family(chat_id, name=self.runtime.family.family_name)
        return FamilyRepository(self.db, family.id)

    def chat_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock


async def handle_message(*, chat_id: int, user_id: int, text: str, deps: PipelineDeps) -> str:
    text = text.strip()
    if not text:
        return ""
    async with deps.chat_lock(chat_id):
        return await _handle_message_locked(chat_id, user_id, text, deps)


async def _handle_message_locked(chat_id: int, user_id: int, text: str, deps: PipelineDeps) -> str:
    repo = deps.family_repo(chat_id)
    logged_by = deps.identity.display_name(chat_id, user_id)
    now_local = deps.clock.now().astimezone(deps.tz)
    profile = repo.get_baby_profile(deps.settings.BABY_NAME)
    reply_language: ReplyLanguage = "he" if looks_hebrew(text) else "en"
    prompt_ctx = PromptContext(
        now_local=now_local,
        tz=deps.settings.TZ,
        sender_name=logged_by,
        baby=deps.settings.BABY_NAME,
        reply_language=reply_language,
        first_event_today=_is_first_event_today(repo, deps, now_local),
        consented_name=profile.consented_name if profile.name_known else None,
        name_offer_outstanding=profile.name_offer_outstanding,
        optional_fields_offered=profile.optional_fields_offered_at is not None,
        gender=profile.gender,
        dob=profile.dob.isoformat() if profile.dob else None,
        weight_g=profile.weight_g,
        height_cm=profile.height_cm,
    )
    system_prompt = build_system_prompt(prompt_ctx, deps.voice)

    history = _load_history(repo, chat_id, deps.settings.WORKING_MEMORY_TURNS)
    messages: list[dict[str, Any]] = [*history, {"role": "user", "content": text}]

    tool_ctx = ToolContext(
        repo=repo,
        obsidian=deps.obsidian,
        clock=deps.clock,
        tz=deps.tz,
        baby=deps.settings.BABY_NAME,
        logged_by=logged_by,
        voice=deps.voice,
        runtime=deps.runtime,
        insights=deps.insights,
        reply_language=reply_language,
    )

    final_text = ""
    any_tool_invoked = False
    try:
        for _ in range(deps.runtime.max_tool_iterations):
            response = await deps.llm.complete(
                system=system_prompt,
                messages=messages,
                tools=TOOL_SCHEMAS,
                max_tokens=deps.runtime.reply_max_tokens,
            )
            if not response.tool_calls:
                final_text = normalize_reply(response.text or "")
                break
            any_tool_invoked = True
            messages.append(_assistant_blocks(response))
            tool_results_block = await _run_tool_calls(response.tool_calls, tool_ctx)
            tool_results_block.append({"type": "text", "text": deps.voice.turn_reminder})
            messages.append({"role": "user", "content": tool_results_block})
        else:
            logger.warning(
                "tool loop hit max_tool_iterations=%d without final text",
                deps.runtime.max_tool_iterations,
            )
            final_text = deps.voice.error_reply
    except LLMError:
        logger.warning("LLM error while handling message in chat=%s", chat_id)
        return deps.voice.error_reply

    # Silence rule: if no tool was invoked and the model returned empty text,
    # we say nothing AND do not persist anything into working memory.
    if not any_tool_invoked and not final_text:
        return ""

    _persist_turn(repo, chat_id, text, final_text, deps.runtime.working_memory_char_budget)
    return final_text


def _load_history(repo: FamilyRepository, chat_id: int, turns: int) -> list[dict[str, Any]]:
    raw = repo.load_working_memory(chat_id, n_turns=turns)
    return [{"role": role, "content": content} for role, content in raw]


def _assistant_blocks(response: LLMResponse) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = []
    if response.text:
        blocks.append({"type": "text", "text": response.text})
    for call in response.tool_calls:
        blocks.append(
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.name,
                "input": call.arguments,
            }
        )
    return {"role": "assistant", "content": blocks}


async def _run_tool_calls(calls: list[ToolCall], ctx: ToolContext) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for call in calls:
        result = await dispatch_tool(call.name, call.arguments, ctx)
        blocks.append(_tool_result_block(call.id, result))
    return blocks


def _tool_result_block(call_id: str, result: ToolResult) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": result.ok}
    if result.confirmation is not None:
        payload["confirmation"] = result.confirmation
    if result.data is not None:
        payload["data"] = result.data
    if result.error is not None:
        payload["error"] = result.error
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": json.dumps(payload, default=str),
        "is_error": not result.ok,
    }


# Short tokens the model has historically produced when it tried to "say
# nothing" but ended up echoing a placeholder. Stripping these makes the
# silence rule robust to small prompt-following slips.
_SILENT_MARKERS: frozenset[str] = frozenset(
    {
        "",
        "silent",
        "silence",
        "empty",
        "no reply",
        "no output",
        "no response",
        "n/a",
        "(no response)",
        "(no output)",
    }
)

# Phrases the model has been observed producing when it tries to describe
# its silence rather than be silent. If the reply contains any of these
# AND lacks data signals (numbers, times, category emoji) it's treated
# as silence on the wire.
_SILENT_PROSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bno\s+(?:response|reply|output|message)\b", re.IGNORECASE),
    re.compile(r"\bno\s+output\s+needed\b", re.IGNORECASE),
    re.compile(r"\bsilent\s+chatter\b", re.IGNORECASE),
    re.compile(r"\bwaiting\s+for\s+(?:the\s+)?next\b", re.IGNORECASE),
    re.compile(r"\bstaying\s+(?:silent|quiet)\b", re.IGNORECASE),
    re.compile(r"\bnothing\s+to\s+(?:say|log|add)\b", re.IGNORECASE),
)

# Emoji that mean "this is real data, not a meta-comment".
_DATA_EMOJI: frozenset[str] = frozenset({"🍼", "💤", "🧷", "💩", "⚖️", "📝", "☕", "🌙"})

# Characters we strip from the *ends* of the model's reply when checking
# for an effectively-silent payload. We do NOT strip these from the
# middle — a real reply can contain them.
_WRAPPER_CHARS = "\"'`“”‘’«»()[]{}<> \t\r\n"  # noqa: RUF001


def normalize_reply(text: str) -> str:
    """Map quote-only / placeholder / meta-prose replies back to the empty string.

    Two classes of false-output the model has historically produced:

    1. Quoted placeholders like ``""``, ``(silent)``, ``[empty]``. Caught
       by stripping wrapper chars and matching against `_SILENT_MARKERS`.
    2. Prose describing the silence — "(No response — this is silent
       chatter)", "No output needed — waiting for the next log entry".
       Caught by `_SILENT_PROSE_PATTERNS` regexes.

    Real replies start with status markers, words, numbers, or emoji
    that survive the strip and don't match the prose patterns — they
    are returned unchanged.
    """
    stripped = text.strip()
    candidate = stripped.strip(_WRAPPER_CHARS).strip()
    if candidate.lower() in _SILENT_MARKERS:
        return ""
    if _looks_like_meta_silence(stripped):
        return ""
    return stripped


def _looks_like_meta_silence(text: str) -> bool:
    """True when ``text`` contains a meta-silence phrase AND no real data.

    Real replies always carry a digit (amount, time, weight) or a known
    category emoji. A reply that mentions silence prose AND has none of
    those is the model talking about its silence — strip it.
    """
    has_meta = any(p.search(text) for p in _SILENT_PROSE_PATTERNS)
    if not has_meta:
        return False
    has_digit = bool(re.search(r"\d", text))
    has_emoji = any(ch in _DATA_EMOJI for ch in text)
    return not (has_digit or has_emoji)


def _is_first_event_today(repo: FamilyRepository, deps: PipelineDeps, now_local: Any) -> bool:
    """Cheap signal the voice layer uses to pick a soft opener ('Morning.').

    Counts rows in ``events`` whose local-day equals today. If zero, the
    next event is the first of the day. Single indexed read; no extra LLM
    call needed.
    """
    try:
        events = repo.daily_summary(deps.settings.BABY_NAME, now_local.date(), deps.tz)
    except Exception:  # never let the voice signal break the pipeline
        logger.debug("first-of-day check failed; assuming not first", exc_info=True)
        return False
    return len(events) == 0


def _persist_turn(
    repo: FamilyRepository, chat_id: int, user_text: str, assistant_text: str, char_budget: int
) -> None:
    repo.append_working_memory(chat_id, "user", user_text)
    if assistant_text:
        repo.append_working_memory(chat_id, "assistant", assistant_text)
    repo.trim_working_memory(chat_id, char_budget)


__all__ = [
    "PipelineDeps",
    "handle_message",
    "normalize_reply",
]

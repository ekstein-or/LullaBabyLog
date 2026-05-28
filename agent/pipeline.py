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
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from agent.clock import Clock
from agent.config import Settings
from agent.db import Database
from agent.llm import LLMError, LLMProvider, LLMResponse, ToolCall
from agent.obsidian import ObsidianWriter
from agent.prompts import PromptContext, build_system_prompt
from agent.tools import TOOL_SCHEMAS, ToolContext, ToolResult, dispatch_tool

logger = logging.getLogger(__name__)

MAX_TOOL_ITERATIONS = 3
WORKING_MEMORY_CHAR_BUDGET = 16_000

# Hard cap on the natural-language reply (one Telegram line, English or Hebrew).
# Empirically ~50-70 tokens fits well under one mobile-screen line; the cap
# also defends against the model going off-script with paragraphs.
REPLY_MAX_TOKENS = 80

ERROR_REPLY = "⚠️ couldn't save that — try again."

# Inlined with every tool_result block so the voice doesn't drift across
# multi-turn tool loops. Kept tight (one line) so it doesn't dominate context.
_TURN_REMINDER = (
    "Reminder: one short line. No follow-up unless truly unparseable. "
    "No medical commentary. Reply in the same language as the user's last message."
)


@dataclass
class PipelineDeps:
    llm: LLMProvider
    db: Database
    obsidian: ObsidianWriter
    settings: Settings
    clock: Clock
    tz: ZoneInfo
    # PRD §2 mandates serial per-chat processing. A per-chat asyncio lock
    # prevents two concurrent caregivers from racing the read-modify-write
    # on the daily Obsidian note (and silently dropping an event).
    _chat_locks: dict[int, asyncio.Lock] = field(default_factory=dict)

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
    logged_by = deps.settings.SENDER_MAP.get(str(user_id), "Caregiver")
    now_local = deps.clock.now().astimezone(deps.tz)
    profile = deps.db.get_baby_profile(deps.settings.BABY_NAME)
    prompt_ctx = PromptContext(
        now_local=now_local,
        tz=deps.settings.TZ,
        sender_name=logged_by,
        baby=deps.settings.BABY_NAME,
        first_event_today=_is_first_event_today(deps, now_local),
        consented_name=profile.consented_name if profile.name_known else None,
        name_offer_outstanding=profile.name_offer_outstanding,
        optional_fields_offered=profile.optional_fields_offered_at is not None,
        gender=profile.gender,
        dob=profile.dob.isoformat() if profile.dob else None,
        weight_g=profile.weight_g,
        height_cm=profile.height_cm,
    )
    system_prompt = build_system_prompt(prompt_ctx)

    history = _load_history(deps.db, chat_id, deps.settings.WORKING_MEMORY_TURNS)
    messages: list[dict[str, Any]] = [*history, {"role": "user", "content": text}]

    tool_ctx = ToolContext(
        db=deps.db,
        obsidian=deps.obsidian,
        clock=deps.clock,
        tz=deps.tz,
        baby=deps.settings.BABY_NAME,
        logged_by=logged_by,
    )

    final_text = ""
    any_tool_invoked = False
    try:
        for _ in range(MAX_TOOL_ITERATIONS):
            response = await deps.llm.complete(
                system=system_prompt,
                messages=messages,
                tools=TOOL_SCHEMAS,
                max_tokens=REPLY_MAX_TOKENS,
            )
            if not response.tool_calls:
                final_text = response.text or ""
                break
            any_tool_invoked = True
            messages.append(_assistant_blocks(response))
            tool_results_block = await _run_tool_calls(response.tool_calls, tool_ctx)
            tool_results_block.append({"type": "text", "text": _TURN_REMINDER})
            messages.append({"role": "user", "content": tool_results_block})
        else:
            logger.warning("tool loop hit MAX_TOOL_ITERATIONS without final text")
            final_text = ERROR_REPLY
    except LLMError:
        logger.warning("LLM error while handling message in chat=%s", chat_id)
        return ERROR_REPLY

    # Silence rule: if no tool was invoked and the model returned empty text,
    # we say nothing AND do not persist anything into working memory.
    if not any_tool_invoked and not final_text:
        return ""

    _persist_turn(deps.db, chat_id, text, final_text)
    return final_text


def _load_history(db: Database, chat_id: int, turns: int) -> list[dict[str, Any]]:
    raw = db.load_working_memory(chat_id, n_turns=turns)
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


def _is_first_event_today(deps: PipelineDeps, now_local: Any) -> bool:
    """Cheap signal the voice layer uses to pick a soft opener ('Morning.').

    Counts rows in ``events`` whose local-day equals today. If zero, the
    next event is the first of the day. Single indexed read; no extra LLM
    call needed.
    """
    try:
        events = deps.db.daily_summary(deps.settings.BABY_NAME, now_local.date(), deps.tz)
    except Exception:  # never let the voice signal break the pipeline
        logger.debug("first-of-day check failed; assuming not first", exc_info=True)
        return False
    return len(events) == 0


def _persist_turn(db: Database, chat_id: int, user_text: str, assistant_text: str) -> None:
    db.append_working_memory(chat_id, "user", user_text)
    if assistant_text:
        db.append_working_memory(chat_id, "assistant", assistant_text)
    db.trim_working_memory(chat_id, WORKING_MEMORY_CHAR_BUDGET)


__all__ = [
    "ERROR_REPLY",
    "MAX_TOOL_ITERATIONS",
    "WORKING_MEMORY_CHAR_BUDGET",
    "PipelineDeps",
    "handle_message",
]

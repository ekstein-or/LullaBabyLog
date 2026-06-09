"""Proactive check-in scheduler.

Wraps ``python-telegram-bot``'s ``JobQueue`` to send a warm one-liner
at configured slots (08:00 morning, 20:00 evening) when the group has
been silent. Configured-group-only, exception-isolated, and persisted
against double-sends across restarts.

The job runs in the bot's process and shares the ``Database`` handle
with the pipeline. Silence is measured against
``Database.get_last_chat_activity(chat_id)``. The slot's language is
picked from the latest message in the chat — Hebrew if any working-
memory row contains a Hebrew character, English otherwise (the default
for a brand-new group).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

from agent.config import ProactiveSlot
from agent.lang import looks_hebrew
from agent.pipeline import PipelineDeps
from agent.repository import FamilyRepository

logger = logging.getLogger(__name__)

# Mirrors agent.telegram_bot.conv_logger so a proactive slot fire shows
# up in the same conversation stream as caregiver-triggered turns.
conv_logger = logging.getLogger("agent.conversation")


SendFn = Callable[[int, str], Awaitable[None]]


@dataclass(frozen=True)
class SlotDecision:
    """Outcome of checking whether a slot should fire now."""

    should_send: bool
    reason: str = ""
    language: str = "en"


def decide_slot_fire(
    *,
    chat_id: int,
    slot: ProactiveSlot,
    now: datetime,
    last_chat_activity: datetime | None,
    last_proactive_sent: datetime | None,
    silence_hours: float,
    dedup_hours: float,
    latest_message_text: str | None,
) -> SlotDecision:
    """Pure decision function — testable without a JobQueue.

    Returns ``should_send=False`` with a ``reason`` when the slot is
    suppressed; ``True`` plus the language to use otherwise.
    """
    if last_chat_activity is not None:
        silent_for = now - last_chat_activity
        if silent_for < timedelta(hours=silence_hours):
            return SlotDecision(
                should_send=False, reason=f"silent_for<{silence_hours}h: {silent_for}"
            )
    if last_proactive_sent is not None:
        since_last = now - last_proactive_sent
        if since_last < timedelta(hours=dedup_hours):
            return SlotDecision(
                should_send=False, reason=f"slot recently fired: {since_last}"
            )
    language = "he" if looks_hebrew(latest_message_text) else "en"
    return SlotDecision(should_send=True, language=language)


async def run_slot_job(
    deps: PipelineDeps,
    slot: ProactiveSlot,
    *,
    send: SendFn,
) -> None:
    """Body of a single slot tick. Designed to never raise into JobQueue."""
    try:
        chat_id = deps.settings.TELEGRAM_GROUP_ID
        if chat_id is None:
            logger.debug("proactive: skipping — TELEGRAM_GROUP_ID unset")
            return
        if not deps.runtime.proactive.enabled:
            return
        repo = deps.family_repo(chat_id)
        now = deps.clock.now()
        last_activity = repo.get_last_chat_activity(chat_id)
        last_sent = repo.get_proactive_sent_at(chat_id, slot.name)
        latest_text = _peek_latest_message_text(repo, chat_id)
        decision = decide_slot_fire(
            chat_id=chat_id,
            slot=slot,
            now=now,
            last_chat_activity=last_activity,
            last_proactive_sent=last_sent,
            silence_hours=deps.runtime.proactive.silence_hours,
            dedup_hours=deps.runtime.proactive.dedup_hours,
            latest_message_text=latest_text,
        )
        if not decision.should_send:
            logger.info(
                "proactive slot %s skipped: %s", slot.name, decision.reason
            )
            return
        copy = slot.copy_he if decision.language == "he" else slot.copy_en
        conv_logger.info(
            "chat=%s source=proactive:%s out: %s", chat_id, slot.name, copy
        )
        try:
            await send(chat_id, copy)
        except TelegramError:
            logger.exception("proactive slot %s telegram send failed", slot.name)
            return
        repo.mark_proactive_sent(chat_id, slot.name, now)
        logger.info("proactive slot %s sent (%s)", slot.name, decision.language)
    except Exception:
        # Catch-all on purpose: a broken scheduler must never crash the
        # polling loop. PRD §3 / spec §3 Resilience clause.
        logger.exception("proactive slot %s crashed", slot.name)


def _peek_latest_message_text(repo: FamilyRepository, chat_id: int) -> str | None:
    """Most-recent text in working_memory for language detection."""
    raw = repo.load_working_memory(chat_id, n_turns=1)
    if not raw:
        return None
    _role, content = raw[-1]
    return content


def register_proactive_jobs(app: Application[Any, Any, Any, Any, Any, Any], deps: PipelineDeps) -> None:  # noqa: E501
    """Wire each configured slot into PTB's JobQueue."""
    if not deps.runtime.proactive.enabled:
        logger.info("proactive disabled; no jobs scheduled")
        return
    if app.job_queue is None:
        logger.warning("Application.job_queue is None; install python-telegram-bot[job-queue]")
        return
    for slot in deps.runtime.proactive.slots:
        when = time(hour=slot.hour, minute=slot.minute, tzinfo=deps.tz)
        tick = _make_tick(deps, slot)
        app.job_queue.run_daily(tick, time=when, name=f"proactive:{slot.name}")
        logger.info(
            "scheduled proactive slot %s at %02d:%02d %s",
            slot.name,
            slot.hour,
            slot.minute,
            deps.tz.key,
        )


def _make_sender(ctx: ContextTypes.DEFAULT_TYPE) -> SendFn:
    bot = ctx.bot

    async def _send(chat_id: int, text: str) -> None:
        await bot.send_message(chat_id=chat_id, text=text)

    return _send


def _make_tick(
    deps: PipelineDeps, slot: ProactiveSlot
) -> Callable[[Any], Coroutine[Any, Any, None]]:
    async def _tick(ctx: Any) -> None:
        await run_slot_job(deps, slot, send=_make_sender(ctx))

    return _tick


__all__ = [
    "SlotDecision",
    "decide_slot_fire",
    "register_proactive_jobs",
    "run_slot_job",
]

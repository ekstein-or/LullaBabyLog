"""Telegram messaging layer (python-telegram-bot v22).

This module is intentionally thin: it filters updates, runs the
pipeline (or the persisted /setup state machine), and either replies
or stays silent. Authorization is the hard boundary (DEVELOPMENT
§4.2): updates whose chat or sender are not in the configured
allow-list are dropped silently and logged at debug level (without
message content).
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import NetworkError, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from agent.config import EnrollmentCopy
from agent.enrollment import (
    clean_display_name,
    handle_enrollment_step,
    has_active_enrollment,
    start_enrollment,
)
from agent.identity import AuthDecision, infer_role
from agent.lang import looks_hebrew
from agent.onboarding import handle_step, has_active_setup, start_setup, view_profile
from agent.pipeline import PipelineDeps, handle_message
from agent.summaries import build_checkup, render_checkup
from agent.transcribe import TranscriptionError

logger = logging.getLogger(__name__)

# Dedicated logger so the operator can route conversation lines to a
# separate handler (file, syslog, etc.) without changing the format of
# the rest of the agent's logs. The default root handler still picks it
# up at INFO via :mod:`agent.main` configuration.
conv_logger = logging.getLogger("agent.conversation")

# Truncate logged message bodies to keep log lines manageable. Hebrew /
# Unicode is preserved as-is. Operators who want full bodies can edit
# this constant or attach their own handler at DEBUG level.
_CONV_TRUNCATE = 500


def _truncate(text: str | None) -> str:
    if text is None:
        return ""
    flat = text.replace("\n", "\\n").replace("\r", "\\r")
    if len(flat) <= _CONV_TRUNCATE:
        return flat
    return flat[:_CONV_TRUNCATE] + f"... [+{len(flat) - _CONV_TRUNCATE} chars]"


def log_inbound(*, chat_id: int, user_id: int, sender: str, text: str | None) -> None:
    conv_logger.info(
        "chat=%s user=%s sender=%s in: %s",
        chat_id,
        user_id,
        sender,
        _truncate(text),
    )


def log_outbound(*, chat_id: int, source: str, text: str | None) -> None:
    conv_logger.info("chat=%s source=%s out: %s", chat_id, source, _truncate(text))


async def on_text_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None or message.text is None:
        return

    decision = deps.identity.authorize(chat.id, user.id)
    if decision.outcome == "enroll":
        await _maybe_handle_enrollment(deps, message, chat.id, user.id)
        return
    if not decision.accepted:
        _log_unauthorized(deps, chat, user, decision)
        return

    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)

    try:
        await ctx.bot.send_chat_action(chat.id, ChatAction.TYPING)
    except TelegramError:
        logger.debug("send_chat_action failed; continuing")

    if await _maybe_handle_onboarding(deps, message, chat.id):
        return

    try:
        reply = await handle_message(chat_id=chat.id, user_id=user.id, text=message.text, deps=deps)
    except Exception:
        logger.exception("pipeline crashed unexpectedly")
        reply = deps.voice.error_reply

    if reply:
        log_outbound(chat_id=chat.id, source="pipeline", text=reply)
        try:
            await message.reply_text(reply)
        except TelegramError:
            logger.exception("failed to send reply")
    else:
        log_outbound(chat_id=chat.id, source="pipeline", text="(silent)")


def _log_unauthorized(deps: PipelineDeps, chat: Any, user: Any, decision: AuthDecision) -> None:
    if deps.settings.TELEGRAM_GROUP_ID is None:
        logger.info(
            "discovery: saw chat_id=%s user_id=%s (name=%s). "
            "Copy the negative chat_id into TELEGRAM_GROUP_ID and restart; "
            "caregivers then self-enroll by saying hi in the group.",
            chat.id,
            user.id,
            getattr(user, "first_name", "?"),
        )
        return
    logger.debug(
        "rejecting update: %s chat_id=%s user_id=%s",
        decision.reason,
        chat.id,
        user.id,
    )


def _enroll_copy(deps: PipelineDeps, text: str | None) -> EnrollmentCopy:
    """Pick the enrollment copy block matching the message language."""
    return deps.voice.enrollment.he if looks_hebrew(text or "") else deps.voice.enrollment.en


def _chat_language(deps: PipelineDeps, chat_id: int) -> str:
    """Best-effort language for messages that have no text of their own yet
    (e.g. a transcription failure). Peeks the chat's most recent message."""
    raw = deps.family_repo(chat_id).load_working_memory(chat_id, n_turns=1)
    if not raw:
        return "en"
    return "he" if looks_hebrew(raw[-1][1]) else "en"


async def on_voice_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Transcribe a voice note locally, then run it through the text pipeline.

    Registered only when transcription is enabled. Authorizes BEFORE downloading
    any audio; bounds duration/size; deletes the temp audio in a finally; echoes
    what it heard alongside the normal confirmation. Audio is never persisted.
    """
    deps = _deps_from_ctx(ctx)
    if deps is None or deps.transcriber is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None or message.voice is None:
        return
    decision = deps.identity.authorize(chat.id, user.id)
    if not decision.accepted:
        _log_unauthorized(deps, chat, user, decision)
        return

    voice = message.voice
    cfg = deps.runtime.transcription
    copy = deps.voice.voice_input
    lang = _chat_language(deps, chat.id)
    too_long = copy.too_long_he if lang == "he" else copy.too_long_en
    failed = copy.failed_he if lang == "he" else copy.failed_en

    duration_s = _voice_duration_seconds(voice.duration)
    if (duration_s > cfg.max_duration_seconds) or (
        voice.file_size is not None and voice.file_size > cfg.max_file_bytes
    ):
        await _safe_reply(message, too_long, source="voice")
        return

    with contextlib.suppress(TelegramError):
        await ctx.bot.send_chat_action(chat.id, ChatAction.TYPING)

    transcript = await _download_and_transcribe(deps, ctx, voice.file_id)
    if transcript is None or not transcript.strip():
        # None = oversized on disk (Telegram may omit file_size, so the
        # pre-download cap can't always catch it); "" = download/transcribe
        # failure or a blank note.
        await _safe_reply(message, too_long if transcript is None else failed, source="voice")
        return

    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=f"[voice] {transcript}")
    try:
        reply = await handle_message(chat_id=chat.id, user_id=user.id, text=transcript, deps=deps)
    except Exception:
        logger.exception("pipeline crashed on voice transcript")
        reply = deps.voice.error_reply

    if not reply:
        # Transcribed fine but the note was chatter — stay silent, like typed chatter.
        log_outbound(chat_id=chat.id, source="voice", text="(silent)")
        return
    final = f"{copy.heard_prefix.format(transcript=transcript)}\n\n{reply}"
    await _safe_reply(message, final, source="voice")


async def _download_and_transcribe(
    deps: PipelineDeps, ctx: ContextTypes.DEFAULT_TYPE, file_id: str
) -> str | None:
    """Download the voice file to a temp path, transcribe, always clean up.

    Returns the transcript, ``""`` on download/transcription failure, or ``None``
    if the downloaded file exceeds the configured size cap (the size guarantee is
    enforced here too, since Telegram may not report ``file_size`` up front).
    """
    assert deps.transcriber is not None
    max_bytes = deps.runtime.transcription.max_file_bytes
    fd, tmp_path = tempfile.mkstemp(prefix="lullabot-voice-", suffix=".ogg")
    os.close(fd)
    try:
        tg_file = await ctx.bot.get_file(file_id)
        await tg_file.download_to_drive(custom_path=tmp_path)
        if os.path.getsize(tmp_path) > max_bytes:
            logger.warning("voice note exceeds max_file_bytes after download; rejecting")
            return None
        return await deps.transcriber.transcribe(Path(tmp_path), language_hint=None)
    except TranscriptionError:
        logger.warning("voice transcription failed")
        return ""
    except TelegramError:
        logger.exception("voice download failed")
        return ""
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)


def _voice_duration_seconds(duration: Any) -> int:
    """Voice duration in seconds. PTB may give an int or a timedelta."""
    if isinstance(duration, timedelta):
        return int(duration.total_seconds())
    return int(duration) if duration else 0


async def _safe_reply(message: Any, text: str, *, source: str) -> None:
    log_outbound(chat_id=getattr(message.chat, "id", 0), source=source, text=text)
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("%s reply failed", source)


async def _maybe_handle_enrollment(
    deps: PipelineDeps, message: Any, chat_id: int, user_id: int
) -> None:
    """Drive the stash → ask → replay flow for an unknown (``enroll``) sender.

    First message: stash it and ask for a name. Their reply: enroll, announce
    the join, and replay the stashed message through the pipeline so the
    original log still lands. Never raises into the caller.
    """
    text = message.text or ""
    hebrew = looks_hebrew(text)
    family = deps.runtime.family
    try:
        if has_active_enrollment(deps.db, deps.clock, family, chat_id=chat_id, user_id=user_id):
            result = handle_enrollment_step(
                deps.db,
                deps.voice,
                deps.identity,
                chat_id=chat_id,
                user_id=user_id,
                text=text,
                hebrew=hebrew,
            )
        else:
            result = start_enrollment(
                deps.db,
                deps.voice,
                chat_id=chat_id,
                user_id=user_id,
                text=text,
                hebrew=hebrew,
            )
    except Exception:
        logger.exception("enrollment step crashed unexpectedly")
        return
    if result is None:
        return

    log_inbound(chat_id=chat_id, user_id=user_id, sender="(enrolling)", text=text)
    log_outbound(chat_id=chat_id, source="enroll", text=result.reply)
    try:
        await message.reply_text(result.reply)
    except TelegramError:
        logger.exception("failed to send enrollment reply")

    if not (result.enrolled and result.replay_text):
        return
    # Replay the stashed first message now that the sender is a caregiver.
    try:
        reply = await handle_message(
            chat_id=chat_id, user_id=user_id, text=result.replay_text, deps=deps
        )
    except Exception:
        logger.exception("pipeline crashed replaying enrolled message")
        reply = deps.voice.error_reply
    if reply:
        log_outbound(chat_id=chat_id, source="enroll-replay", text=reply)
        try:
            await message.reply_text(reply)
        except TelegramError:
            logger.exception("failed to send replay reply")
    else:
        log_outbound(chat_id=chat_id, source="enroll-replay", text="(silent)")


async def _maybe_handle_onboarding(deps: PipelineDeps, message: Any, chat_id: int) -> bool:
    """Returns True if an /setup step handled the message (caller should skip the pipeline)."""
    repo = deps.family_repo(chat_id)
    if not has_active_setup(repo, chat_id):
        return False
    try:
        step = handle_step(
            repo,
            deps.clock,
            deps.voice,
            chat_id=chat_id,
            text=message.text,
            obsidian=deps.obsidian,
            tz=deps.tz,
        )
    except Exception:
        logger.exception("/setup step crashed unexpectedly")
        return False
    if step is None:
        return False
    log_outbound(chat_id=chat_id, source="setup", text=step.reply)
    try:
        await message.reply_text(step.reply)
    except TelegramError:
        logger.exception("failed to send /setup reply")
    return True


HELP_TEXT_EN = (
    "I log feeds, diapers, sleep, weight.\n"
    "Examples:\n"
    "  • 'fed him 130ml just now'\n"
    "  • 'wet diaper'\n"
    "  • 'down for a nap' / 'he just woke up'\n"
    "  • 'weighed 4.2kg'\n"
    "Questions:\n"
    "  • 'how much today?'\n"
    "  • 'when was the last feed?' / 'time since last feed?'\n"
    "  • 'where are we?' (a quick status hand-off)\n"
    "  • 'how long has she been awake?'\n"
    "  • 'when's the next feed/nap likely?'\n"
    "  • 'how many wet diapers today?'\n"
    "Corrections: 'actually that was 100'.\n"
    "Profile: /setup to onboard the baby, /profile to view or change.\n"
    "/checkup [7|14|month] — a summary to bring to the pediatrician.\n"
    "Caregivers: /members to list, /iam <name> to set yours, /lock to close sign-ups.\n"
    "I keep the log — I'm not medical advice."
)
HELP_TEXT_HE = (
    "אני מתעד האכלות, חיתולים, שינה, משקל.\n"
    "דוגמאות:\n"
    "  • 'האכלתי אותו 130 מל עכשיו'\n"
    "  • 'חיתול רטוב'\n"
    "  • 'הולך לישון' / 'הוא התעורר'\n"
    "  • 'שקלתי 4.2 קג'\n"
    "שאלות:\n"
    "  • 'כמה היום?'\n"
    "  • 'מתי הייתה ההאכלה האחרונה?'\n"
    "  • 'מה המצב?' (עדכון מצב מהיר)\n"
    "  • 'כמה זמן היא ערה?'\n"
    "  • 'מתי ההאכלה/השינה הבאה?'\n"
    "  • 'כמה חיתולים רטובים היום?'\n"
    "תיקונים: 'בעצם זה היה 100'.\n"
    "פרופיל: /setup לאתחול, /profile לצפייה או שינוי.\n"
    "/checkup [7|14|month] — סיכום לקחת לרופא/ת הילדים.\n"
    "מטפלים: /members לרשימה, /iam <שם> לקביעת השם שלך, /lock לסגירת הרשמות.\n"
    "אני שומר את היומן — לא ייעוץ רפואי."
)
START_TEXT_EN = (
    "Hi — tell me a feed, diaper, sleep or weight and I'll log it. "
    "Send /setup to onboard the baby or /help for the full list."
)
START_TEXT_HE = (
    "שלום — שלחו האכלה / חיתול / שינה / משקל ואני אתעד. /setup כדי להתחיל או /help לרשימה המלאה."
)


async def on_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Authorized capability summary. Deterministic; no LLM call."""
    await _reply_authorized_static(update, ctx, en=HELP_TEXT_EN, he=HELP_TEXT_HE, source="help")


async def on_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Authorized greeting + pointer to /help. Deterministic; no LLM call."""
    await _reply_authorized_static(update, ctx, en=START_TEXT_EN, he=START_TEXT_HE, source="start")


async def on_setup(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Begin the multi-turn baby-profile onboarding flow."""
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    decision = deps.identity.authorize(chat.id, user.id)
    if not decision.accepted:
        return
    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)
    hebrew = looks_hebrew(message.text or "")
    try:
        result = start_setup(
            deps.family_repo(chat.id),
            deps.clock,
            deps.voice,
            chat_id=chat.id,
            hebrew=hebrew,
            obsidian=deps.obsidian,
            tz=deps.tz,
        )
    except Exception:
        logger.exception("/setup failed to start")
        return
    log_outbound(chat_id=chat.id, source="setup", text=result.reply)
    try:
        await message.reply_text(result.reply)
    except TelegramError:
        logger.exception("/setup reply failed")


async def on_profile(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Render the current baby profile(s)."""
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    decision = deps.identity.authorize(chat.id, user.id)
    if not decision.accepted:
        return
    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)
    hebrew = looks_hebrew(message.text or "")
    try:
        text = view_profile(deps.family_repo(chat.id), deps.voice, hebrew=hebrew)
    except Exception:
        logger.exception("/profile render failed")
        return
    log_outbound(chat_id=chat.id, source="profile", text=text)
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("/profile reply failed")


def _parse_checkup_days(text: str | None) -> int:
    """Days to summarize from a '/checkup [N|week|month]' command. Default 7."""
    if not text:
        return 7
    parts = text.split()
    if len(parts) < 2:
        return 7
    arg = parts[1].strip().lower()
    if arg in ("week", "שבוע"):
        return 7
    if arg in ("month", "חודש"):
        return 30
    try:
        return max(1, min(int(arg), 90))
    except ValueError:
        return 7


async def on_checkup(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Pediatrician-ready summary for the last N days (default 7).

    Deterministic: aggregates the log, replies in chat, and saves a note in
    the vault. No LLM call, no medical interpretation.
    """
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    decision = deps.identity.authorize(chat.id, user.id)
    if not decision.accepted:
        return
    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)
    hebrew = looks_hebrew(message.text or "")
    try:
        days = _parse_checkup_days(message.text)
        end = deps.clock.now().astimezone(deps.tz).date()
        start = end - timedelta(days=days - 1)
        repo = deps.family_repo(chat.id)
        summary = build_checkup(repo, deps.settings.BABY_NAME, start, end, deps.tz)
        profile = repo.get_baby_profile(deps.settings.BABY_NAME)
        copy = deps.voice.checkup.he if hebrew else deps.voice.checkup.en
        text = render_checkup(summary, profile, copy)
        if deps.obsidian is not None:
            deps.obsidian.write_checkup(text, start, end)
    except Exception:
        logger.exception("/checkup failed")
        return
    log_outbound(chat_id=chat.id, source="checkup", text=text)
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("/checkup reply failed")


async def on_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Abort any in-flight /setup flow for this chat."""
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    decision = deps.identity.authorize(chat.id, user.id)
    if not decision.accepted:
        return
    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)
    if has_active_setup(deps.family_repo(chat.id), chat.id):
        try:
            handle_step(
                deps.family_repo(chat.id),
                deps.clock,
                deps.voice,
                chat_id=chat.id,
                text="/cancel",
                obsidian=deps.obsidian,
                tz=deps.tz,
            )
        except Exception:
            logger.exception("/cancel cleanup failed")
        copy = deps.voice.setup.he if looks_hebrew(message.text or "") else deps.voice.setup.en
        log_outbound(chat_id=chat.id, source="cancel", text=copy.cancelled)
        try:
            await message.reply_text(copy.cancelled)
        except TelegramError:
            logger.exception("/cancel reply failed")


async def _reply_authorized_static(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    *,
    en: str,
    he: str,
    source: str,
) -> None:
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if chat is None or user is None or message is None:
        return
    decision = deps.identity.authorize(chat.id, user.id)
    if not decision.accepted:
        return
    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)
    text = he if looks_hebrew(message.text or "") else en
    log_outbound(chat_id=chat.id, source=source, text=text)
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("static reply failed")


async def on_whoami(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """First-run helper. Tells a sender their numeric id + the chat id.

    Useful for filling out ``SENDER_MAP`` and ``TELEGRAM_GROUP_ID`` (PRD §7).
    Available to anyone — it leaks only the caller's own ids, which Telegram
    already exposes to them.
    """
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if chat is None or user is None or message is None:
        return
    log_inbound(
        chat_id=chat.id,
        user_id=user.id,
        sender=user.first_name or "?",
        text=message.text,
    )
    text = f"chat_id={chat.id}\nyour user_id={user.id}\nname={user.first_name or ''}"
    log_outbound(chat_id=chat.id, source="whoami", text=text)
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("/whoami reply failed")


async def on_members(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """List the caregivers enrolled on this log. Authorized caregivers only."""
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    if not deps.identity.authorize(chat.id, user.id).accepted:
        return
    # Multi-family: the chat IS the family. authorize() already confirmed the
    # caller belongs to this group, so list its caregivers — not the primary's.
    gid = chat.id
    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)
    copy = _enroll_copy(deps, message.text)
    try:
        caregivers = deps.db.list_caregivers(gid)
    except Exception:
        logger.exception("/members lookup failed")
        return
    if caregivers:
        text = "\n".join([copy.members_header, *(f"• {c.display_name}" for c in caregivers)])
    else:
        text = copy.members_empty
    log_outbound(chat_id=chat.id, source="members", text=text)
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("/members reply failed")


async def on_lock(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Close (or, with ``open``, re-open) self-enrollment for the family.

    A caregiver runs this once the family is set so new senders are rejected.
    """
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    if not deps.identity.authorize(chat.id, user.id).accepted:
        return
    # Multi-family: lock the caller's OWN family (this chat), not the primary.
    gid = chat.id
    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)
    parts = (message.text or "").split()
    reopen = len(parts) > 1 and parts[1].strip().lower() in ("open", "off", "unlock", "פתח")
    copy = _enroll_copy(deps, message.text)
    try:
        deps.db.set_enrollment_open(gid, reopen)
    except Exception:
        logger.exception("/lock failed to update enrollment flag")
        return
    text = copy.unlocked if reopen else copy.locked
    log_outbound(chat_id=chat.id, source="lock", text=text)
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("/lock reply failed")


async def on_iam(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Set or correct your own caregiver name (and inferred role).

    Works for an existing caregiver (rename) or, when the family is open, as a
    direct way to enroll without the ask step: ``/iam Dad``. Gated by the group.
    """
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    # Multi-family: /iam acts on the caller's own family (this group chat).
    # Private (non-group) chats never have a family, so they are dropped.
    if chat.id >= 0:
        return
    gid = chat.id
    copy = _enroll_copy(deps, message.text)
    sender = deps.identity.display_name(chat.id, user.id)
    log_inbound(chat_id=chat.id, user_id=user.id, sender=sender, text=message.text)
    parts = (message.text or "").split(maxsplit=1)
    name = clean_display_name(parts[1]) if len(parts) > 1 else None
    try:
        text = _apply_iam(deps, gid, user.id, name, copy)
    except Exception:
        logger.exception("/iam failed")
        return
    log_outbound(chat_id=chat.id, source="iam", text=text)
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("/iam reply failed")


def _apply_iam(
    deps: PipelineDeps, group_id: int, user_id: int, name: str | None, copy: EnrollmentCopy
) -> str:
    """Resolve the ``/iam`` outcome and return the reply text. No I/O on errors."""
    if name is None:
        return copy.iam_usage
    already = (
        deps.db.find_caregiver(group_id, user_id) is not None
        or str(user_id) in deps.settings.SENDER_MAP
    )
    if already:
        caregiver = deps.db.enroll_caregiver(
            group_id, user_id, display_name=name, role=infer_role(name)
        )
        deps.db.clear_enrollment_state(group_id, user_id)
        return copy.updated.format(name=caregiver.display_name)
    family_cfg = deps.runtime.family
    family_row = deps.db.get_or_create_family(group_id, name=family_cfg.family_name)
    if not family_cfg.auto_enroll or not family_row.enrollment_open:
        return copy.closed
    if deps.db.count_caregivers(group_id) >= family_cfg.max_members:
        return copy.family_full.format(max=family_cfg.max_members)
    caregiver = deps.db.enroll_caregiver(
        group_id, user_id, display_name=name, role=infer_role(name)
    )
    deps.db.clear_enrollment_state(group_id, user_id)
    return copy.joined.format(name=caregiver.display_name)


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Global error handler.

    A home bot rides out ISP/DNS blips, so a Telegram network error logs one
    concise line (PTB keeps retrying the poll loop) instead of dumping a
    traceback every few seconds. Anything else is logged with context so it's
    visible without crashing the process.
    """
    err = ctx.error
    if isinstance(err, NetworkError):
        logger.warning("network error talking to Telegram (will retry): %s", err)
        return
    logger.error("unhandled error while processing an update: %s", err, exc_info=err)


def build_application(deps: PipelineDeps) -> Application[Any, Any, Any, Any, Any, Any]:
    token = deps.settings.TELEGRAM_BOT_TOKEN.get_secret_value()
    app = ApplicationBuilder().token(token).build()
    app.bot_data["deps"] = deps
    app.add_error_handler(on_error)
    app.add_handler(CommandHandler("whoami", on_whoami))
    app.add_handler(CommandHandler("help", on_help))
    app.add_handler(CommandHandler("start", on_start))
    app.add_handler(CommandHandler("setup", on_setup))
    app.add_handler(CommandHandler("profile", on_profile))
    app.add_handler(CommandHandler("checkup", on_checkup))
    app.add_handler(CommandHandler("cancel", on_cancel))
    app.add_handler(CommandHandler("members", on_members))
    app.add_handler(CommandHandler("iam", on_iam))
    app.add_handler(CommandHandler("lock", on_lock))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_message))
    # Voice notes are only handled when transcription is enabled in config.
    if deps.transcriber is not None:
        app.add_handler(MessageHandler(filters.VOICE, on_voice_message))
        logger.info("voice-note transcription enabled")
    return app


def _deps_from_ctx(ctx: ContextTypes.DEFAULT_TYPE) -> PipelineDeps | None:
    deps = ctx.application.bot_data.get("deps")
    if not isinstance(deps, PipelineDeps):
        logger.error("PipelineDeps missing from bot_data; misconfigured handler")
        return None
    return deps


__all__ = [
    "HELP_TEXT_EN",
    "HELP_TEXT_HE",
    "START_TEXT_EN",
    "START_TEXT_HE",
    "build_application",
    "on_cancel",
    "on_checkup",
    "on_help",
    "on_iam",
    "on_lock",
    "on_members",
    "on_profile",
    "on_setup",
    "on_start",
    "on_text_message",
    "on_voice_message",
    "on_whoami",
]

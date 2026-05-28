"""Telegram messaging layer (python-telegram-bot v22).

This module is intentionally thin: it filters updates, runs the pipeline,
and either replies or stays silent. Authorization is the hard boundary
(DEVELOPMENT §4.2): updates whose chat or sender are not in the configured
allow-list are dropped silently and logged at debug level (without message
content).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from agent.pipeline import ERROR_REPLY, PipelineDeps, handle_message

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthDecision:
    accepted: bool
    reason: str = ""


def authorize(
    chat_id: int | None,
    user_id: int | None,
    *,
    allowed_chat_id: int | None,
    sender_map: dict[str, str],
) -> AuthDecision:
    if chat_id is None or user_id is None:
        return AuthDecision(False, "missing identifiers")
    if allowed_chat_id is None:
        # Bootstrap / discovery mode: no group is configured yet, so every
        # message is unauthorized but worth surfacing so the operator can
        # fill in TELEGRAM_GROUP_ID + SENDER_MAP from the bot's logs.
        return AuthDecision(False, "discovery: no TELEGRAM_GROUP_ID configured")
    if chat_id != allowed_chat_id:
        return AuthDecision(False, "unauthorized chat")
    if str(user_id) not in sender_map:
        return AuthDecision(False, "unauthorized sender")
    return AuthDecision(True)


async def on_text_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None or message.text is None:
        return

    decision = authorize(
        chat.id,
        user.id,
        allowed_chat_id=deps.settings.TELEGRAM_GROUP_ID,
        sender_map=deps.settings.SENDER_MAP,
    )
    if not decision.accepted:
        # In discovery mode (no group configured) surface the ids at INFO so
        # the operator can copy them into .env. In normal operation rejections
        # are noisy and not actionable, so log them at DEBUG instead.
        if deps.settings.TELEGRAM_GROUP_ID is None:
            logger.info(
                "discovery: saw chat_id=%s user_id=%s (name=%s). "
                "Copy the negative chat_id into TELEGRAM_GROUP_ID and the user_id "
                "into SENDER_MAP, then restart.",
                chat.id,
                user.id,
                getattr(user, "first_name", "?"),
            )
        else:
            logger.debug(
                "rejecting update: %s chat_id=%s user_id=%s",
                decision.reason,
                chat.id,
                user.id,
            )
        return

    try:
        await ctx.bot.send_chat_action(chat.id, ChatAction.TYPING)
    except TelegramError:
        logger.debug("send_chat_action failed; continuing")

    try:
        reply = await handle_message(chat_id=chat.id, user_id=user.id, text=message.text, deps=deps)
    except Exception:
        logger.exception("pipeline crashed unexpectedly")
        reply = ERROR_REPLY

    if reply:
        try:
            await message.reply_text(reply)
        except TelegramError:
            logger.exception("failed to send reply")


HELP_TEXT_EN = (
    "I log feeds, diapers, sleep, weight.\n"
    "Examples:\n"
    "  • 'fed him 130ml just now'\n"
    "  • 'wet diaper'\n"
    "  • 'down for a nap' / 'he just woke up'\n"
    "  • 'weighed 4.2kg'\n"
    "Questions:\n"
    "  • 'how much today?'\n"
    "  • 'when was the last feed?'\n"
    "  • 'time since last feed?'\n"
    "Corrections: 'actually that was 100'."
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
    "  • 'כמה זמן מאז ההאכלה האחרונה?'\n"
    "תיקונים: 'בעצם זה היה 100'."
)
START_TEXT_EN = (
    "Hi — tell me a feed, diaper, sleep or weight and I'll log it. "
    "Send /help for the full list."
)
START_TEXT_HE = (
    "שלום — שלחו האכלה / חיתול / שינה / משקל ואני אתעד. שלחו /help לרשימה המלאה."
)


async def on_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Authorized capability summary. Deterministic; no LLM call."""
    await _reply_authorized_static(update, ctx, en=HELP_TEXT_EN, he=HELP_TEXT_HE)


async def on_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Authorized greeting + pointer to /help. Deterministic; no LLM call."""
    await _reply_authorized_static(update, ctx, en=START_TEXT_EN, he=START_TEXT_HE)


async def _reply_authorized_static(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    *,
    en: str,
    he: str,
) -> None:
    deps = _deps_from_ctx(ctx)
    if deps is None:
        return
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if chat is None or user is None or message is None:
        return
    decision = authorize(
        chat.id,
        user.id,
        allowed_chat_id=deps.settings.TELEGRAM_GROUP_ID,
        sender_map=deps.settings.SENDER_MAP,
    )
    if not decision.accepted:
        return
    text = he if _looks_hebrew(message.text or "") else en
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("static reply failed")


def _looks_hebrew(text: str) -> bool:
    return any("֐" <= ch <= "׿" for ch in text)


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
    text = f"chat_id={chat.id}\nyour user_id={user.id}\nname={user.first_name or ''}"
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.exception("/whoami reply failed")


def build_application(deps: PipelineDeps) -> Application[Any, Any, Any, Any, Any, Any]:
    token = deps.settings.TELEGRAM_BOT_TOKEN.get_secret_value()
    app = ApplicationBuilder().token(token).build()
    app.bot_data["deps"] = deps
    app.add_handler(CommandHandler("whoami", on_whoami))
    app.add_handler(CommandHandler("help", on_help))
    app.add_handler(CommandHandler("start", on_start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_message))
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
    "AuthDecision",
    "authorize",
    "build_application",
    "on_help",
    "on_start",
    "on_text_message",
    "on_whoami",
]

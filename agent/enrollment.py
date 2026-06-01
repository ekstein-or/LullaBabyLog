"""Conversational self-enrollment state machine (stash → ask → replay).

When an unknown sender posts in the authorized group and :func:`authorize
<agent.identity.IdentityResolver.authorize>` returns ``enroll``, we stash that
first message, ask the sender what to call them, and on their reply enroll them,
announce the join, and **replay the stashed message** through the normal
pipeline so nothing is lost (the 3am feed still gets logged).

Mirrors :mod:`agent.onboarding`: a persisted per-key SQLite row plus pure
handlers that return a frozen :class:`EnrollResult`. The key here is
``(chat_id, user_id)`` — one in-flight enrollment per person. Handlers do no I/O
beyond the injected DB; the Telegram layer sends the replies and drives the
replay.

Security: the display name is validated (non-empty, length-clamped, control
characters stripped) before it is stored; the role is a low-stakes inferred
hint. ``TELEGRAM_GROUP_ID`` has already gated the message upstream.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from agent.clock import Clock
from agent.config import EnrollmentCopy, FamilyConfig, VoiceConfig, load_validation
from agent.db import Database
from agent.identity import IdentityResolver, infer_role

logger = logging.getLogger(__name__)

STEP_AWAITING_NAME = "awaiting_name"

# Honour the same cancel words the /setup flow uses, so a caregiver who bails
# mid-enrollment is understood the same way everywhere.
_CANCEL_TOKENS = frozenset({"/cancel", "cancel", "stop", "בטל", "ביטול"})

# Upper bound on a self-declared name, shared with the baby-name policy.
_NAME_MAX = load_validation().name_max_length


@dataclass(frozen=True)
class EnrollResult:
    """Outcome of one enrollment turn.

    ``reply`` is sent to the group. When ``enrolled`` is true the sender is now
    a caregiver and ``replay_text`` (if set) is their stashed first message,
    which the caller re-runs through the pipeline so the original log lands.
    """

    reply: str
    replay_text: str | None = None
    enrolled: bool = False
    cancelled: bool = False


def _copy(voice: VoiceConfig, hebrew: bool) -> EnrollmentCopy:
    return voice.enrollment.he if hebrew else voice.enrollment.en


def _is_cancel(text: str) -> bool:
    lowered = text.strip().lower()
    return lowered in _CANCEL_TOKENS or text.strip() in _CANCEL_TOKENS


def clean_display_name(text: str) -> str | None:
    """A safe display name from raw text, or ``None`` if there isn't one.

    Collapses whitespace (newlines included), strips control characters, and
    clamps to the configured maximum so a pasted paragraph can't become a name.
    Shared by the ask-name step and the ``/iam`` command.
    """
    flattened = " ".join(text.split())
    cleaned = "".join(ch for ch in flattened if ch.isprintable()).strip()
    if not cleaned:
        return None
    return cleaned[:_NAME_MAX]


def has_active_enrollment(
    db: Database, clock: Clock, family: FamilyConfig, *, chat_id: int, user_id: int
) -> bool:
    """Whether ``user_id`` has a live (non-expired) stash in ``chat_id``.

    A stash older than ``family.stash_ttl_minutes`` is treated as gone and
    cleared, so a one-off stranger never leaves a dangling pending enrollment.
    """
    state = db.get_enrollment_state(chat_id, user_id)
    if state is None:
        return False
    raw = state.get("updated_at")
    try:
        updated_at = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        db.clear_enrollment_state(chat_id, user_id)
        return False
    if clock.now() - updated_at > timedelta(minutes=family.stash_ttl_minutes):
        db.clear_enrollment_state(chat_id, user_id)
        return False
    return True


def start_enrollment(
    db: Database, voice: VoiceConfig, *, chat_id: int, user_id: int, text: str, hebrew: bool
) -> EnrollResult:
    """Stash the unknown sender's first message and ask what to call them."""
    copy = _copy(voice, hebrew)
    db.upsert_enrollment_state(
        chat_id, user_id, step=STEP_AWAITING_NAME, pending={"pending_text": text}
    )
    return EnrollResult(reply=copy.ask_name)


def handle_enrollment_step(
    db: Database,
    voice: VoiceConfig,
    identity: IdentityResolver,
    *,
    chat_id: int,
    user_id: int,
    text: str,
    hebrew: bool,
) -> EnrollResult | None:
    """Consume the sender's reply (their name), enroll them, and replay.

    Returns ``None`` when there is no active enrollment for this sender (the
    caller then routes the message normally). The caller is expected to have
    confirmed an active, non-expired enrollment first.
    """
    state = db.get_enrollment_state(chat_id, user_id)
    if state is None:
        return None
    copy = _copy(voice, hebrew)
    if _is_cancel(text):
        db.clear_enrollment_state(chat_id, user_id)
        return EnrollResult(reply=copy.cancelled, cancelled=True)
    name = clean_display_name(text)
    if name is None:
        # Empty/unusable — ask again without consuming the stash.
        return EnrollResult(reply=copy.ask_name)
    group_id = identity.group_id
    if group_id is None:
        # Defensive: enrollment can't run without a configured group. Drop the
        # stale stash and stay silent.
        db.clear_enrollment_state(chat_id, user_id)
        logger.error("enrollment step with no TELEGRAM_GROUP_ID; clearing stash")
        return None
    caregiver = db.enroll_caregiver(group_id, user_id, display_name=name, role=infer_role(name))
    pending = state.get("pending_text")
    replay_text = str(pending) if pending else None
    db.clear_enrollment_state(chat_id, user_id)
    logger.info("caregiver enrolled: user=%s role=%s", user_id, caregiver.role)
    return EnrollResult(
        reply=copy.joined.format(name=caregiver.display_name),
        replay_text=replay_text,
        enrolled=True,
    )


__all__ = [
    "STEP_AWAITING_NAME",
    "EnrollResult",
    "clean_display_name",
    "handle_enrollment_step",
    "has_active_enrollment",
    "start_enrollment",
]

"""Caregiver identity resolution and the authorization decision.

The single place that maps a Telegram ``user_id`` to a :class:`Caregiver` and
decides whether a message is ``accepted``, should trigger self-enrollment
(``enroll``), or is ``rejected``. It replaces the scattered
``SENDER_MAP.get(str(user_id), "Caregiver")`` lookups and the old
``sender_map``-based ``authorize`` gate, centralising both behind one resolver
injected via :class:`agent.pipeline.PipelineDeps`.

Security boundary (Phase 1 multi-family — see MULTI_TENANT_PLAN.md §6/§13). A
single bot serves MANY families, each = exactly one Telegram **group**. Trust
follows group membership (the group *is* the ACL): any group chat may
auto-enroll as its own family on first contact, bounded by a **hard global
family-count cap** + a **per-group enrol rate limit** + an **``auto_enroll``
master switch** (the per-family ``/lock`` and the config ``auto_enroll=false``
revert to "known groups only" — unknown groups and unknown senders dropped
silently). This deliberately relaxes the older single-``TELEGRAM_GROUP_ID``
hard gate (owner-signed-off, see CLAUDE.md/SECURITY.md). ``TELEGRAM_GROUP_ID``
is now only the **self-host primary family** (the ``SENDER_MAP`` seed target and
the single-family scheduler/nudges chat), NOT the authorization gate. Private
(non-group) chats never provision a family. ``SENDER_MAP`` ids remain a
*permanent allowlist* for the configured primary group and seed the DB on first
run; the self-declared display name is a low-stakes label bound to the
non-spoofable Telegram ``user_id``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from agent.clock import Clock
from agent.config import FamilyConfig, Settings
from agent.db import Database
from agent.models import Caregiver, CaregiverRole

logger = logging.getLogger(__name__)

AuthOutcome = Literal["accepted", "enroll", "rejected"]

DEFAULT_DISPLAY_NAME = "Caregiver"

# Light, self-description-only heuristics for an optional role hint. Order
# matters: the first matching group wins. These never override an explicit
# choice — they only seed a default from how someone introduces themselves.
_ROLE_HINTS: tuple[tuple[CaregiverRole, tuple[str, ...]], ...] = (
    ("mother", ("mommy", "mummy", "mama", "mom", "mum", "ima", "אמא", "אימא", "אמהל")),
    ("father", ("daddy", "papa", "dad", "abba", "aba", "אבא")),
    ("grandparent", ("grandma", "grandpa", "granny", "savta", "saba", "סבתא", "סבא")),
)


def infer_role(name: str) -> CaregiverRole | None:
    """Best-effort role from a self-declared name; ``None`` when unsure.

    Substring match on a lowered name, so "Mom" / "אמא" → ``mother`` but a plain
    first name → ``None``. Purely cosmetic; never a security or truth claim.
    """
    cleaned = name.strip().lower()
    if not cleaned:
        return None
    for role, hints in _ROLE_HINTS:
        if any(hint in cleaned for hint in hints):
            return role
    return None


@dataclass(frozen=True)
class AuthDecision:
    """Outcome of an authorization check for one inbound message."""

    outcome: AuthOutcome
    reason: str = ""

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"


class IdentityResolver:
    """Resolve ids to caregivers and make the auth/enroll decision.

    Holds references, not copies, of the live ``Settings`` and ``FamilyConfig``
    so a config reload at startup is reflected. Performs no writes on the read
    paths (``resolve``/``display_name``); ``authorize`` may lazily materialise
    the single ``family`` row when first deciding on an unknown sender.
    """

    def __init__(
        self, *, db: Database, settings: Settings, family: FamilyConfig, clock: Clock
    ) -> None:
        self._db = db
        self._settings = settings
        self._family = family
        self._clock = clock
        # Per-group enrol-attempt timestamps (rolling-window rate limit). Held
        # in-process — bounded by chat count, reset on restart; this is a
        # denial-of-wallet backstop, not a durable security record.
        self._enroll_attempts: dict[int, list[datetime]] = {}

    @property
    def group_id(self) -> int | None:
        """The configured self-host *primary* family group (not the auth gate)."""
        return self._settings.TELEGRAM_GROUP_ID

    def resolve(self, group_id: int, user_id: int) -> Caregiver | None:
        """The enrolled caregiver for ``user_id`` in ``group_id``'s family."""
        return self._db.find_caregiver(group_id, user_id)

    def display_name(self, group_id: int, user_id: int) -> str:
        """Attribution label for ``user_id`` within ``group_id``'s family.

        Prefers the enrolled caregiver's name; for the configured primary group
        falls back to a ``SENDER_MAP`` entry (the permanent allowlist / seed
        source) and finally to a neutral default so attribution is never blank.
        """
        caregiver = self.resolve(group_id, user_id)
        if caregiver is not None:
            return caregiver.display_name
        if group_id == self.group_id:
            seeded = self._settings.SENDER_MAP.get(str(user_id))
            if seeded:
                return seeded
        return DEFAULT_DISPLAY_NAME

    def _enrol_within_rate_limit(self, chat_id: int) -> bool:
        """Record an enrol/provision attempt for ``chat_id``; False if over cap.

        Rolling one-hour window of ``[family].enroll_rate_per_hour``. Called only
        on a would-be ``enroll`` outcome so accepted/rejected traffic never
        consumes the budget.
        """
        now = self._clock.now()
        window_start = now - timedelta(hours=1)
        recent = [t for t in self._enroll_attempts.get(chat_id, []) if t >= window_start]
        if len(recent) >= self._family.enroll_rate_per_hour:
            self._enroll_attempts[chat_id] = recent
            return False
        recent.append(now)
        self._enroll_attempts[chat_id] = recent
        return True

    def authorize(self, chat_id: int | None, user_id: int | None) -> AuthDecision:
        """Decide ``accepted`` | ``enroll`` | ``rejected`` for a message.

        Multi-family (Phase 1): a known group resolves to its family and trusts
        enrolled members; an unknown group auto-enrolls as a new family, bounded
        by the global cap + per-group rate limit + ``auto_enroll``. Private
        chats and missing ids are rejected. Strict mode (``auto_enroll=false``
        globally, or a ``/lock``-ed family) drops unknown groups and unknown
        senders silently (the caller does the dropping).
        """
        if chat_id is None or user_id is None:
            return AuthDecision("rejected", "missing identifiers")
        # Families are GROUPS (negative chat ids). A private chat never
        # provisions a family — it is dropped silently.
        if chat_id >= 0:
            return AuthDecision("rejected", "not a group chat")
        # Permanent allowlist for the configured primary group — DB-independent,
        # so a SENDER_MAP id is trusted even before the family row is seeded.
        if chat_id == self.group_id and str(user_id) in self._settings.SENDER_MAP:
            return AuthDecision("accepted")
        family = self._db.find_family_by_group(chat_id)
        if family is not None:
            return self._authorize_known_family(family.enrollment_open, chat_id, user_id)
        return self._authorize_unknown_group(chat_id)

    def _authorize_known_family(
        self, enrollment_open: bool, chat_id: int, user_id: int
    ) -> AuthDecision:
        if self._db.find_caregiver(chat_id, user_id) is not None:
            return AuthDecision("accepted")
        # Unknown sender inside a known family.
        if not self._family.auto_enroll:
            return AuthDecision("rejected", "strict mode: auto_enroll disabled")
        if not enrollment_open:
            return AuthDecision("rejected", "enrollment locked")
        if self._db.count_caregivers(chat_id) >= self._family.max_members:
            return AuthDecision("rejected", "family at max_members")
        if not self._enrol_within_rate_limit(chat_id):
            return AuthDecision("rejected", "enroll rate limit")
        return AuthDecision("enroll", "unknown sender eligible for self-enrollment")

    def _authorize_unknown_group(self, chat_id: int) -> AuthDecision:
        # A brand-new group provisions a family — gated by the strict switch,
        # the hard global cap, and the per-group rate limit.
        if not self._family.auto_enroll:
            return AuthDecision("rejected", "strict mode: unknown group dropped")
        if self._db.count_families() >= self._family.max_families:
            return AuthDecision("rejected", "global family cap reached")
        if not self._enrol_within_rate_limit(chat_id):
            return AuthDecision("rejected", "enroll rate limit")
        return AuthDecision("enroll", "new group eligible for provisioning")


def seed_caregivers_from_sender_map(
    db: Database, settings: Settings, family: FamilyConfig | None = None
) -> int:
    """Seed the caregivers table from ``SENDER_MAP`` on first run.

    Idempotent and conservative: only seeds when the family's roster is empty,
    so it never resurrects a caregiver an operator removed and never fights a
    running enrollment. Returns the number of caregivers inserted. A no-op when
    no group is configured or ``SENDER_MAP`` is empty (the conversational path
    is then the default).
    """
    gid = settings.TELEGRAM_GROUP_ID
    if gid is None or not settings.SENDER_MAP:
        return 0
    name = family.family_name if family is not None else None
    db.get_or_create_family(gid, name=name)
    if db.count_caregivers(gid) > 0:
        return 0
    seeded = 0
    for uid, display_name in settings.SENDER_MAP.items():
        db.enroll_caregiver(gid, int(uid), display_name=display_name, role=infer_role(display_name))
        seeded += 1
    if seeded:
        logger.info("seeded %d caregiver(s) from SENDER_MAP on first run", seeded)
    return seeded


__all__ = [
    "DEFAULT_DISPLAY_NAME",
    "AuthDecision",
    "AuthOutcome",
    "IdentityResolver",
    "infer_role",
    "seed_caregivers_from_sender_map",
]

"""Caregiver identity resolution and the authorization decision.

The single place that maps a Telegram ``user_id`` to a :class:`Caregiver` and
decides whether a message is ``accepted``, should trigger self-enrollment
(``enroll``), or is ``rejected``. It replaces the scattered
``SENDER_MAP.get(str(user_id), "Caregiver")`` lookups and the old
``sender_map``-based ``authorize`` gate, centralising both behind one resolver
injected via :class:`agent.pipeline.PipelineDeps`.

Security boundary (see SECURITY.md / CLAUDE.md): ``TELEGRAM_GROUP_ID`` remains
the **hard gate** — a message from any other chat is rejected before identity is
considered at all. Within the authorized group, trust follows group membership
plus self-enrollment. Ids listed in ``SENDER_MAP`` are a *permanent allowlist*
(always accepted) and seed the DB on first run; the self-declared display name
is a low-stakes label bound to the non-spoofable Telegram ``user_id``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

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

    def __init__(self, *, db: Database, settings: Settings, family: FamilyConfig) -> None:
        self._db = db
        self._settings = settings
        self._family = family

    @property
    def group_id(self) -> int | None:
        return self._settings.TELEGRAM_GROUP_ID

    def resolve(self, user_id: int) -> Caregiver | None:
        """The enrolled caregiver for ``user_id``, or ``None`` if not enrolled."""
        gid = self.group_id
        if gid is None:
            return None
        return self._db.find_caregiver(gid, user_id)

    def display_name(self, user_id: int) -> str:
        """Attribution label for ``user_id``.

        Prefers the enrolled caregiver's name; falls back to a ``SENDER_MAP``
        entry (the permanent allowlist, also the seed source) and finally to a
        neutral default so attribution is never blank.
        """
        caregiver = self.resolve(user_id)
        if caregiver is not None:
            return caregiver.display_name
        seeded = self._settings.SENDER_MAP.get(str(user_id))
        return seeded if seeded else DEFAULT_DISPLAY_NAME

    def authorize(  # noqa: PLR0911 - one early return per distinct auth outcome
        self, chat_id: int | None, user_id: int | None
    ) -> AuthDecision:
        """Decide ``accepted`` | ``enroll`` | ``rejected`` for a message.

        ``TELEGRAM_GROUP_ID`` is the hard gate. Inside the group: known
        caregivers and ``SENDER_MAP`` ids are accepted; an unknown sender is
        offered enrollment only when ``auto_enroll`` is on, the family is
        unlocked, and the roster is under ``max_members`` — otherwise rejected
        (silently, by the caller). Rejection covers wrong chat, missing ids,
        discovery mode, strict mode, a locked family, and a full roster.
        """
        if chat_id is None or user_id is None:
            return AuthDecision("rejected", "missing identifiers")
        gid = self.group_id
        if gid is None:
            return AuthDecision("rejected", "discovery: no TELEGRAM_GROUP_ID configured")
        if chat_id != gid:
            return AuthDecision("rejected", "unauthorized chat")
        # Permanent allowlist: ids the operator hard-coded in SENDER_MAP are
        # always trusted, independent of the DB (privacy-strict override).
        if str(user_id) in self._settings.SENDER_MAP:
            return AuthDecision("accepted")
        if self._db.find_caregiver(gid, user_id) is not None:
            return AuthDecision("accepted")
        # Unknown sender inside the authorized group.
        if not self._family.auto_enroll:
            return AuthDecision("rejected", "strict mode: auto_enroll disabled")
        family = self._db.get_or_create_family(gid, name=self._family.family_name)
        if not family.enrollment_open:
            return AuthDecision("rejected", "enrollment locked")
        if self._db.count_caregivers(gid) >= self._family.max_members:
            return AuthDecision("rejected", "family at max_members")
        return AuthDecision("enroll", "unknown sender eligible for self-enrollment")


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

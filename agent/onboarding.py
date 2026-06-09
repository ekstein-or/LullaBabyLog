"""Multi-turn `/setup` and free-form `/profile` flows.

The flow is intentionally stateful and persisted in SQLite
(``onboarding_state``) so a restart mid-setup resumes from the last
answered step. Every step accepts ``skip`` (the value moves on without
being stored) and the operator can abort with ``/cancel``.

Steps for a single baby:
    name → gender → dob → weight → height → twins → done
If ``twins`` answer is yes, the flow detours through:
    baby2_name → baby2_gender → baby2_dob → baby2_weight → baby2_height → done

This module never calls the LLM. The text-handler in
``agent/telegram_bot.py`` checks for an active row and routes the
caregiver's reply here instead of the pipeline.
"""

from __future__ import annotations

import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime
from zoneinfo import ZoneInfo

from agent.clock import Clock
from agent.config import ProfileViewCopy, SetupCopy, VoiceConfig
from agent.lang import looks_hebrew
from agent.models import (
    ALLOWED_GENDERS,
    BabyProfile,
    SetBabyProfileArgs,
)
from agent.obsidian import ObsidianWriter
from agent.repository import FamilyRepository

logger = logging.getLogger(__name__)

# Per-task holders so finalize can mirror to Obsidian without threading
# the writer through every step handler. ContextVars are async-safe and
# default to None when the caller (typically a test) doesn't supply
# them, in which case the mirror is skipped.
_REQUEST_OBSIDIAN: ContextVar[ObsidianWriter | None] = ContextVar(
    "agent.onboarding.obsidian", default=None
)
_REQUEST_TZ: ContextVar[ZoneInfo | None] = ContextVar(
    "agent.onboarding.tz", default=None
)

# Public step tokens written to ``onboarding_state.step``. The next-step
# transition is encoded by :func:`_next_step`.
STEP_NAME = "name"
STEP_GENDER = "gender"
STEP_DOB = "dob"
STEP_WEIGHT = "weight"
STEP_HEIGHT = "height"
STEP_TWINS = "twins"
STEP_BABY2_NAME = "baby2_name"
STEP_BABY2_GENDER = "baby2_gender"
STEP_BABY2_DOB = "baby2_dob"
STEP_BABY2_WEIGHT = "baby2_weight"
STEP_BABY2_HEIGHT = "baby2_height"

_DEFAULT_BABY_KEY = "baby"
_SECOND_BABY_KEY = "baby_2"

# Skip / cancel tokens accepted in either language.
_SKIP_TOKENS: frozenset[str] = frozenset(
    {"skip", "no", "n", "—", "-", "דלג", "דלגי", "לא", "לדלג"}
)
_CANCEL_TOKENS: frozenset[str] = frozenset({"/cancel", "cancel", "stop", "בטל", "ביטול"})
_YES_TOKENS: frozenset[str] = frozenset({"yes", "y", "yep", "כן", "yeah"})
_NO_TOKENS: frozenset[str] = frozenset({"no", "n", "nope", "לא"})

_WEIGHT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|g|ק\"?ג|גרם)?", re.IGNORECASE)
_HEIGHT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(cm|m|ס\"?מ|מטר)?", re.IGNORECASE)  # noqa: RUF001
_GENDER_TOKENS = {
    "boy": "male",
    "male": "male",
    "m": "male",
    "בן": "male",
    "זכר": "male",
    "girl": "female",
    "female": "female",
    "f": "female",
    "בת": "female",
    "נקבה": "female",
    "other": "other",
    "אחר": "other",
    "o": "other",
}


@dataclass(frozen=True)
class StepResult:
    """Outcome of feeding one caregiver reply to the state machine."""

    reply: str
    done: bool = False
    cancelled: bool = False


def start_setup(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    *,
    chat_id: int,
    hebrew: bool,
    obsidian: ObsidianWriter | None = None,
    tz: ZoneInfo | None = None,
) -> StepResult:
    """Begin (or restart) a /setup flow for ``chat_id``.

    If the operator already completed setup for the default baby, we
    say so and do nothing.
    """
    _REQUEST_OBSIDIAN.set(obsidian)
    _REQUEST_TZ.set(tz)
    copy = voice.setup.he if hebrew else voice.setup.en
    primary = repo.get_baby_profile(_DEFAULT_BABY_KEY)
    if primary.setup_complete_at is not None:
        return StepResult(reply=copy.already_complete, done=True)
    repo.upsert_onboarding_state(chat_id, _DEFAULT_BABY_KEY, step=STEP_NAME)
    return StepResult(reply=copy.intro)


def view_profile(
    repo: FamilyRepository,
    voice: VoiceConfig,
    *,
    hebrew: bool,
) -> str:
    """Render `/profile` for one or all babies."""
    view = voice.profile_view.he if hebrew else voice.profile_view.en
    profiles = repo.list_baby_profiles()
    populated = [
        p
        for p in profiles
        if p.consented_name
        or p.gender
        or p.dob
        or p.weight_g
        or p.height_cm
        or p.setup_complete_at
    ]
    if not populated:
        return view.empty
    lines = [view.header]
    for profile in populated:
        lines.append("")
        lines.append(_render_profile_row(profile, view))
    lines.append("")
    lines.append(view.edit_hint)
    return "\n".join(lines)


def has_active_setup(repo: FamilyRepository, chat_id: int) -> bool:
    """Cheap probe used by the text handler to decide routing."""
    for key in (_DEFAULT_BABY_KEY, _SECOND_BABY_KEY):
        if repo.get_onboarding_state(chat_id, key) is not None:
            return True
    return False


def handle_step(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    *,
    chat_id: int,
    text: str,
    obsidian: ObsidianWriter | None = None,
    tz: ZoneInfo | None = None,
) -> StepResult | None:
    """Process one caregiver message inside an active /setup flow.

    Returns ``None`` when there's no active flow (caller should route to
    the LLM pipeline instead).
    """
    _REQUEST_OBSIDIAN.set(obsidian)
    _REQUEST_TZ.set(tz)
    cleaned = text.strip()
    if not cleaned:
        return None
    state = _active_state(repo, chat_id)
    if state is None:
        return None
    hebrew = looks_hebrew(cleaned)
    copy = voice.setup.he if hebrew else voice.setup.en
    if cleaned.lower() in _CANCEL_TOKENS or cleaned in _CANCEL_TOKENS:
        _abort(repo, chat_id)
        return StepResult(reply=copy.cancelled, cancelled=True)
    step = str(state["step"])
    handler = _STEP_HANDLERS.get(step)
    if handler is None:
        logger.error("onboarding state has unknown step: %s", step)
        _abort(repo, chat_id)
        return StepResult(reply=copy.cancelled, cancelled=True)
    result: StepResult = handler(repo, clock, voice, copy, state, chat_id, cleaned, hebrew)
    return result


# --- step handlers ---------------------------------------------------------


def _handle_name(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    baby_key = str(state["baby_key"])
    if _is_skip(text):
        repo.upsert_onboarding_state(chat_id, baby_key, step=STEP_GENDER)
        return StepResult(reply=copy.gender.format(name_suffix=""))
    name = _normalize_name(text)
    if name is None:
        return StepResult(reply=copy.unrecognized)
    repo.upsert_onboarding_state(
        chat_id, baby_key, step=STEP_GENDER, pending={"pending_name": name}
    )
    return StepResult(reply=copy.gender.format(name_suffix=f", {name}"))


def _handle_gender(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    baby_key = str(state["baby_key"])
    if _is_skip(text):
        repo.upsert_onboarding_state(chat_id, baby_key, step=STEP_DOB)
        return StepResult(reply=copy.dob)
    gender = _normalize_gender(text)
    if gender is None:
        return StepResult(reply=copy.unrecognized)
    repo.upsert_onboarding_state(
        chat_id, baby_key, step=STEP_DOB, pending={"pending_gender": gender}
    )
    return StepResult(reply=copy.dob)


def _handle_dob(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    baby_key = str(state["baby_key"])
    if _is_skip(text):
        repo.upsert_onboarding_state(chat_id, baby_key, step=STEP_WEIGHT)
        return StepResult(reply=copy.weight)
    dob = _normalize_dob(text)
    if dob is None:
        return StepResult(reply=copy.unrecognized)
    repo.upsert_onboarding_state(
        chat_id, baby_key, step=STEP_WEIGHT, pending={"pending_dob": dob.isoformat()}
    )
    return StepResult(reply=copy.weight)


def _handle_weight(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    baby_key = str(state["baby_key"])
    if _is_skip(text):
        repo.upsert_onboarding_state(chat_id, baby_key, step=STEP_HEIGHT)
        return StepResult(reply=copy.height)
    grams = _normalize_weight_g(text)
    if grams is None:
        return StepResult(reply=copy.unrecognized)
    repo.upsert_onboarding_state(
        chat_id, baby_key, step=STEP_HEIGHT, pending={"pending_weight_g": grams}
    )
    return StepResult(reply=copy.height)


def _handle_height(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    baby_key = str(state["baby_key"])
    if _is_skip(text):
        repo.upsert_onboarding_state(chat_id, baby_key, step=STEP_TWINS)
        return StepResult(reply=copy.twins)
    cm = _normalize_height_cm(text)
    if cm is None:
        return StepResult(reply=copy.unrecognized)
    repo.upsert_onboarding_state(
        chat_id, baby_key, step=STEP_TWINS, pending={"pending_height_cm": cm}
    )
    return StepResult(reply=copy.twins)


def _handle_twins(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    answer = text.strip().lower()
    if answer in _NO_TOKENS or _is_skip(text):
        return _finalize_primary(repo, clock, voice, copy, state, chat_id)
    if answer in _YES_TOKENS:
        _finalize_primary_state(repo, clock, voice, state, chat_id)
        repo.upsert_onboarding_state(chat_id, _SECOND_BABY_KEY, step=STEP_BABY2_NAME)
        return StepResult(reply=copy.twin_intro)
    return StepResult(reply=copy.unrecognized)


def _handle_baby2_name(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    return _generic_second_step(
        repo, clock, voice, copy, state, chat_id, text, hebrew, _handle_name, STEP_BABY2_GENDER
    )


def _handle_baby2_gender(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    return _generic_second_step(
        repo, clock, voice, copy, state, chat_id, text, hebrew, _handle_gender, STEP_BABY2_DOB
    )


def _handle_baby2_dob(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    return _generic_second_step(
        repo, clock, voice, copy, state, chat_id, text, hebrew, _handle_dob, STEP_BABY2_WEIGHT
    )


def _handle_baby2_weight(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    return _generic_second_step(
        repo, clock, voice, copy, state, chat_id, text, hebrew, _handle_weight, STEP_BABY2_HEIGHT
    )


def _handle_baby2_height(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
) -> StepResult:
    # Last step of the twin branch: persist what we collected for baby_2
    # and report done.
    baby_key = str(state["baby_key"])
    # Reuse _handle_height for normalization then finalize.
    if _is_skip(text):
        return _finalize_second(repo, clock, voice, copy, state, chat_id)
    cm = _normalize_height_cm(text)
    if cm is None:
        return StepResult(reply=copy.unrecognized)
    repo.upsert_onboarding_state(
        chat_id, baby_key, step=STEP_BABY2_HEIGHT, pending={"pending_height_cm": cm}
    )
    return _finalize_second(repo, clock, voice, copy, state, chat_id)


_STEP_HANDLERS = {
    STEP_NAME: _handle_name,
    STEP_GENDER: _handle_gender,
    STEP_DOB: _handle_dob,
    STEP_WEIGHT: _handle_weight,
    STEP_HEIGHT: _handle_height,
    STEP_TWINS: _handle_twins,
    STEP_BABY2_NAME: _handle_baby2_name,
    STEP_BABY2_GENDER: _handle_baby2_gender,
    STEP_BABY2_DOB: _handle_baby2_dob,
    STEP_BABY2_WEIGHT: _handle_baby2_weight,
    STEP_BABY2_HEIGHT: _handle_baby2_height,
}


# --- finalization ---------------------------------------------------------


def _finalize_primary(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
) -> StepResult:
    name = _finalize_primary_state(repo, clock, voice, state, chat_id)
    if name:
        return StepResult(reply=copy.done_with_name.format(name=name), done=True)
    return StepResult(reply=copy.done, done=True)


def _finalize_primary_state(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    state: dict[str, object],
    chat_id: int,
) -> str | None:
    baby_key = str(state["baby_key"])
    _persist_pending_to_profile(repo, clock, baby_key, state)
    repo.clear_onboarding_state(chat_id, baby_key)
    profile = repo.get_baby_profile(baby_key)
    return profile.consented_name


def _finalize_second(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
) -> StepResult:
    baby_key = str(state["baby_key"])
    _persist_pending_to_profile(repo, clock, baby_key, state)
    repo.clear_onboarding_state(chat_id, baby_key)
    profile = repo.get_baby_profile(baby_key)
    if profile.consented_name:
        return StepResult(
            reply=copy.done_with_name.format(name=profile.consented_name), done=True
        )
    return StepResult(reply=copy.done, done=True)


def _persist_pending_to_profile(
    repo: FamilyRepository, clock: Clock, baby_key: str, state: dict[str, object]
) -> None:
    """Translate the pending_* columns into an upsert + set setup_complete_at.

    Goes through ``SetBabyProfileArgs`` so the same validation that
    guards the LLM tool call also guards the setup writer — there's no
    second path that bypasses range checks.
    """
    fields: dict[str, object] = {}
    if (name := state.get("pending_name")) is not None:
        fields["name"] = name
        fields["consent_to_name"] = True
    if (gender := state.get("pending_gender")) is not None:
        fields["gender"] = gender
    if (dob := state.get("pending_dob")) is not None:
        fields["dob"] = dob
    weight = state.get("pending_weight_g")
    if isinstance(weight, int | float):
        fields["weight_g"] = float(weight)
    height = state.get("pending_height_cm")
    if isinstance(height, int | float):
        fields["height_cm"] = float(height)

    column_fields: dict[str, object] = {"setup_complete_at": clock.now().isoformat()}
    if fields:
        # Validate via the same Pydantic model the LLM tool uses.
        args = SetBabyProfileArgs.model_validate({"fields": fields})
        from agent.tools import _intent_fields_to_columns  # noqa: PLC0415

        column_fields.update(_intent_fields_to_columns(args.fields, clock.now()))
    old_profile = repo.get_baby_profile(baby_key)
    repo.upsert_baby_profile(baby_key, column_fields)
    # The Obsidian mirror is best-effort. A vault-permission / disk error
    # must NOT prevent setup from finalizing — the profile already lives
    # in SQLite at this point, and dropping the user back to "Didn't
    # catch that" because the mirror failed is far worse UX than a missed
    # markdown write that the operator can replay later.
    try:
        _mirror_after_finalize(repo, clock, baby_key, old_profile)
    except Exception:
        logger.exception(
            "profile mirror failed during /setup finalize for baby_key=%s; "
            "setup is still complete in SQLite",
            baby_key,
        )


def _mirror_after_finalize(
    repo: FamilyRepository, clock: Clock, baby_key: str, old: BabyProfile
) -> None:
    """Write the Obsidian profile + growth deltas, if a writer was provided."""
    obsidian = _REQUEST_OBSIDIAN.get()
    tz = _REQUEST_TZ.get()
    if obsidian is None or tz is None:
        return
    new = repo.get_baby_profile(baby_key)
    from agent.tools import (  # noqa: PLC0415
        ToolContext,
        mirror_profile_change,
    )

    # ``ToolContext`` carries the bits mirror_profile_change reads from:
    # the repo, the obsidian writer, the clock, the tz, and a logged_by
    # string. The voice/runtime defaults are pulled from disk.
    ctx = ToolContext(
        repo=repo,
        obsidian=obsidian,
        clock=clock,
        tz=tz,
        baby=baby_key,
        logged_by="setup",
    )
    mirror_profile_change(ctx, old, new, source="/setup")


def _generic_second_step(
    repo: FamilyRepository,
    clock: Clock,
    voice: VoiceConfig,
    copy: SetupCopy,
    state: dict[str, object],
    chat_id: int,
    text: str,
    hebrew: bool,
    primary_handler: object,
    next_step: str,
) -> StepResult:
    """Shared body for baby2_* steps: same normalization as the primary,
    but the success branch transitions to ``next_step`` (the next baby2_*).
    """
    baby_key = str(state["baby_key"])
    if _is_skip(text):
        repo.upsert_onboarding_state(chat_id, baby_key, step=next_step)
        return _next_step_prompt(voice, copy, hebrew, next_step)
    step = str(state["step"])
    pending = _parse_baby2_pending(step, text)
    if pending is None:
        return StepResult(reply=copy.unrecognized)
    repo.upsert_onboarding_state(chat_id, baby_key, step=next_step, pending=pending)
    return _next_step_prompt(voice, copy, hebrew, next_step)


def _parse_baby2_pending(step: str, text: str) -> dict[str, object] | None:
    """Normalize one baby_2 step's input. Returns None on parse failure."""
    if step == STEP_BABY2_NAME:
        name = _normalize_name(text)
        return {"pending_name": name} if name else None
    if step == STEP_BABY2_GENDER:
        gender = _normalize_gender(text)
        return {"pending_gender": gender} if gender else None
    if step == STEP_BABY2_DOB:
        dob = _normalize_dob(text)
        return {"pending_dob": dob.isoformat()} if dob else None
    if step == STEP_BABY2_WEIGHT:
        grams = _normalize_weight_g(text)
        return {"pending_weight_g": grams} if grams else None
    logger.error("generic second-step called with unsupported step: %s", step)
    return None


def _next_step_prompt(
    voice: VoiceConfig, copy: SetupCopy, hebrew: bool, next_step: str
) -> StepResult:
    """Pick the prompt string for the next step in the baby_2 branch."""
    mapping: dict[str, str] = {
        STEP_BABY2_GENDER: copy.gender.format(name_suffix=""),
        STEP_BABY2_DOB: copy.dob,
        STEP_BABY2_WEIGHT: copy.weight,
        STEP_BABY2_HEIGHT: copy.height,
    }
    if next_step in mapping:
        return StepResult(reply=mapping[next_step])
    logger.error("no next-step copy for %s", next_step)
    return StepResult(reply=copy.unrecognized)


# --- helpers --------------------------------------------------------------


def _abort(repo: FamilyRepository, chat_id: int) -> None:
    repo.clear_onboarding_state(chat_id, _DEFAULT_BABY_KEY)
    repo.clear_onboarding_state(chat_id, _SECOND_BABY_KEY)


def _active_state(repo: FamilyRepository, chat_id: int) -> dict[str, object] | None:
    """Return the most-recently-touched onboarding row for ``chat_id``."""
    primary = repo.get_onboarding_state(chat_id, _DEFAULT_BABY_KEY)
    secondary = repo.get_onboarding_state(chat_id, _SECOND_BABY_KEY)
    if secondary is not None:
        return secondary
    return primary


def _is_skip(text: str) -> bool:
    return text.strip().lower() in _SKIP_TOKENS or text.strip() in _SKIP_TOKENS


def _normalize_name(text: str) -> str | None:
    cleaned = text.strip()
    # Strip wrapping quotes a caregiver might paste.
    cleaned = cleaned.strip("\"'")
    if not cleaned or len(cleaned) > 60:
        return None
    # Tolerate trailing punctuation but not whitespace-only.
    return cleaned


def _normalize_gender(text: str) -> str | None:
    cleaned = text.strip().lower()
    gender = _GENDER_TOKENS.get(cleaned)
    if gender is None:
        return None
    if gender not in ALLOWED_GENDERS:  # pragma: no cover  defensive
        return None
    return gender


_DOB_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d.%m.%Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%m/%d/%Y",
    "%m-%d-%Y",
    "%d %B %Y",
    "%B %d %Y",
    "%B %d, %Y",
    "%d %b %Y",
    "%b %d %Y",
    "%b %d, %Y",
)


def _normalize_dob(text: str) -> date_cls | None:
    """Accept several common date formats.

    Order matters: DD/MM is tried before MM/DD so 18/05/2026 parses as
    May 18 (Israeli convention) and 05/18/2026 falls through to MM/DD.
    English month names ("18 may 2026", "may 18 2026") are also OK.
    """
    cleaned = text.strip()
    for fmt in _DOB_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _normalize_weight_g(text: str) -> float | None:
    """Parse weight into grams.

    Accepts kg, g, Hebrew ק"ג / גרם, or no unit at all. With no unit,
    values under 50 are treated as kg (typical baby weight in kg) and
    >= 50 as grams (typical baby weight in grams).
    """
    match = _WEIGHT_RE.search(text)
    if match is None:
        return None
    value_raw = match.group(1).replace(",", ".")
    try:
        value = float(value_raw)
    except ValueError:
        return None
    unit_lc = (match.group(2) or "").lower().replace('"', "")
    if unit_lc in ("kg", "קג"):
        return value * 1000
    if unit_lc in ("g", "גרם"):
        return value
    # Bare number: default by magnitude. A "4" or "3.480" is almost
    # certainly kg; a "4200" or "3480" is grams.
    return value * 1000 if value < 50 else value


def _normalize_height_cm(text: str) -> float | None:
    cleaned = text.strip()
    match = _HEIGHT_RE.search(cleaned)
    if match is None:
        return None
    value_raw = match.group(1).replace(",", ".")
    try:
        value = float(value_raw)
    except ValueError:
        return None
    unit = (match.group(2) or "cm").lower().replace('"', "")
    if unit in ("m", "מטר"):
        return value * 100
    return value


def _render_profile_row(profile: BabyProfile, view: ProfileViewCopy) -> str:
    """Render one BabyProfile as a short bilingual block."""
    unknown = view.unknown
    name = profile.consented_name or unknown
    gender = profile.gender or unknown
    dob = profile.dob.isoformat() if profile.dob else unknown
    weight = f"{profile.weight_g / 1000:g} kg" if profile.weight_g else unknown
    height = f"{profile.height_cm:g} cm" if profile.height_cm else unknown
    return (
        f"{view.label_name}: {name}\n"
        f"{view.label_gender}: {gender}\n"
        f"{view.label_dob}: {dob}\n"
        f"{view.label_weight}: {weight}\n"
        f"{view.label_height}: {height}"
    )


def _utc_now() -> datetime:  # pragma: no cover  test helper convenience
    from datetime import UTC  # noqa: PLC0415

    return datetime.now(UTC)


__all__ = [
    "StepResult",
    "handle_step",
    "has_active_setup",
    "start_setup",
    "view_profile",
]

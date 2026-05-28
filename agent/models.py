"""Shared Pydantic models.

LLM tool-call arguments are validated through these models before any code
touches the database or filesystem. Ranges and enums are enforced here so the
rest of the codebase can assume already-clean inputs (DEVELOPMENT §4.3).
"""

from __future__ import annotations

from datetime import UTC, datetime
from datetime import date as date_cls
from typing import Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

EventType = Literal["feed", "diaper", "sleep_start", "sleep_end", "weight", "note"]
DiaperKind = Literal["wet", "dirty", "both"]
Metric = Literal[
    "daily_summary",
    "last_event",
    "feed_total",
    "count_by_type",
    "time_since_last",
    "sleep_duration",
]

EVENT_TYPES: tuple[EventType, ...] = (
    "feed",
    "diaper",
    "sleep_start",
    "sleep_end",
    "weight",
    "note",
)

EDITABLE_FIELDS: frozenset[str] = frozenset(
    {"amount_ml", "food", "diaper", "weight_g", "note", "ts"}
)

# Profile fields the LLM tool layer is allowed to set. The dispatcher maps
# the three boolean "intent" flags onto their *_at timestamp columns; the
# model never picks column names directly.
PROFILE_INTENT_FIELDS: frozenset[str] = frozenset(
    {"consent_to_name", "name_offer_declined", "optional_fields_offered"}
)
PROFILE_VALUE_FIELDS: frozenset[str] = frozenset(
    {"name", "gender", "dob", "weight_g", "height_cm"}
)
PROFILE_ALLOWED_FIELDS: frozenset[str] = PROFILE_INTENT_FIELDS | PROFILE_VALUE_FIELDS

ALLOWED_GENDERS: tuple[str, ...] = ("male", "female", "other")
MIN_BABY_DOB = date_cls(2018, 1, 1)
MAX_NAME_LENGTH = 60
MIN_WEIGHT_G = 200.0
MAX_WEIGHT_G_PROFILE = 30000.0
MIN_HEIGHT_CM = 20.0
MAX_HEIGHT_CM = 130.0

MIN_PLAUSIBLE_TS = datetime(2000, 1, 1, tzinfo=UTC)
FUTURE_TS_SLACK_SECONDS = 5 * 60


class LogEventArgs(BaseModel):
    """Validated arguments for the ``log_event`` tool."""

    model_config = ConfigDict(extra="forbid")

    type: EventType
    ts: AwareDatetime
    amount_ml: float | None = Field(default=None, gt=0, le=2000)
    food: str | None = Field(default=None, max_length=80)
    diaper: DiaperKind | None = None
    weight_g: float | None = Field(default=None, gt=0, le=30000)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("ts")
    @classmethod
    def _ts_in_window(cls, value: datetime, info: ValidationInfo) -> datetime:
        if value < MIN_PLAUSIBLE_TS:
            raise ValueError("ts is implausibly old (before 2000-01-01).")
        now = _now_from_context(info)
        if now is not None and (value - now).total_seconds() > FUTURE_TS_SLACK_SECONDS:
            raise ValueError(
                "ts is more than 5 minutes in the future; treating as model hallucination."
            )
        return value

    @field_validator("food", "note")
    @classmethod
    def _strip_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @model_validator(mode="after")
    def _shape_by_type(self) -> LogEventArgs:
        if self.type == "feed" and self.amount_ml is None and self.food is None:
            raise ValueError("feed events require amount_ml or food.")
        if self.type == "diaper" and self.diaper is None:
            raise ValueError("diaper events require a diaper kind.")
        if self.type == "weight" and self.weight_g is None:
            raise ValueError("weight events require weight_g.")
        if self.type == "note" and not self.note:
            raise ValueError("note events require a non-empty note.")
        return self


class QueryLogArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: Metric
    type: EventType | None = None
    date: date_cls | None = None


class EditLastArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: EventType | None = None
    fields: dict[str, Any] = Field(min_length=1)

    @model_validator(mode="after")
    def _whitelist_and_validate_fields(self, info: ValidationInfo) -> EditLastArgs:
        unknown = set(self.fields) - EDITABLE_FIELDS
        if unknown:
            raise ValueError(f"unknown editable fields: {sorted(unknown)}")
        # Defense in depth: re-validate field values by constructing a partial
        # LogEventArgs. We can't fully construct it without ``type`` and ``ts``,
        # so individually validate value shapes that affect DB columns.
        _validate_edit_field_values(self.fields, now=_now_from_context(info))
        return self


def _validate_edit_field_values(fields: dict[str, Any], *, now: datetime | None) -> None:
    _check_numeric_range(fields, "amount_ml", 0, 2000)
    _check_numeric_range(fields, "weight_g", 0, 30000)
    if fields.get("diaper") is not None and fields["diaper"] not in ("wet", "dirty", "both"):
        raise ValueError("diaper must be wet/dirty/both.")
    if "food" in fields and fields["food"] is not None and not isinstance(fields["food"], str):
        raise ValueError("food must be a string.")
    if "note" in fields and fields["note"] is not None and not isinstance(fields["note"], str):
        raise ValueError("note must be a string.")
    if "ts" in fields and fields["ts"] is not None:
        _check_ts_field(fields["ts"], now=now)


def _check_numeric_range(
    fields: dict[str, Any], key: str, low_exclusive: float, high_inclusive: float
) -> None:
    if key not in fields or fields[key] is None:
        return
    value = fields[key]
    if not isinstance(value, int | float) or value <= low_exclusive or value > high_inclusive:
        raise ValueError(f"{key} must be in ({low_exclusive}, {high_inclusive}].")


def _check_ts_field(value: Any, *, now: datetime | None) -> None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("ts must be an ISO8601 string.") from exc
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise ValueError("ts must be ISO8601 string or datetime.")
    if parsed.tzinfo is None:
        raise ValueError("ts must be timezone-aware.")
    if parsed < MIN_PLAUSIBLE_TS:
        raise ValueError("ts is implausibly old.")
    if now is not None and (parsed - now).total_seconds() > FUTURE_TS_SLACK_SECONDS:
        raise ValueError("ts is more than 5 minutes in the future.")


class BabyProfile(BaseModel):
    """A row from the ``baby_profiles`` table.

    ``consented_name`` is the *display* name surfaced in chat replies after
    explicit consent. It is intentionally separate from ``baby_key`` (the
    stable identifier used in the ``events.baby`` column).
    """

    model_config = ConfigDict(extra="forbid")

    id: int
    baby_key: str
    consented_name: str | None = None
    name_consented_at: datetime | None = None
    name_offer_declined_at: datetime | None = None
    gender: str | None = None
    dob: date_cls | None = None
    weight_g: float | None = None
    height_cm: float | None = None
    optional_fields_offered_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @property
    def name_known(self) -> bool:
        return self.consented_name is not None and self.name_consented_at is not None

    @property
    def name_offer_outstanding(self) -> bool:
        """True when the bot has neither consented a name nor been declined."""
        return not self.name_known and self.name_offer_declined_at is None


class SetBabyProfileArgs(BaseModel):
    """Validated arguments for the ``set_baby_profile`` tool.

    Like ``EditLastArgs``, the LLM can supply only whitelisted fields; the
    DB layer applies a second whitelist before any UPDATE runs. Booleans
    ``consent_to_name`` / ``name_offer_declined`` / ``optional_fields_offered``
    are *intent flags* that the dispatcher maps to ``*_at`` timestamp columns.
    """

    model_config = ConfigDict(extra="forbid")

    fields: dict[str, Any] = Field(min_length=1)

    @model_validator(mode="after")
    def _whitelist_and_validate(self) -> SetBabyProfileArgs:
        unknown = set(self.fields) - PROFILE_ALLOWED_FIELDS
        if unknown:
            raise ValueError(f"unknown profile fields: {sorted(unknown)}")
        _validate_profile_field_values(self.fields)
        return self


def _validate_profile_field_values(fields: dict[str, Any]) -> None:
    if "name" in fields:
        _check_profile_name(fields["name"])
    if (
        "gender" in fields
        and fields["gender"] is not None
        and fields["gender"] not in ALLOWED_GENDERS
    ):
        raise ValueError(f"gender must be one of {sorted(ALLOWED_GENDERS)}.")
    if "dob" in fields and fields["dob"] is not None:
        _check_profile_dob(fields["dob"])
    if "weight_g" in fields and fields["weight_g"] is not None:
        v = fields["weight_g"]
        if not isinstance(v, int | float) or v < MIN_WEIGHT_G or v > MAX_WEIGHT_G_PROFILE:
            raise ValueError(f"weight_g must be in [{MIN_WEIGHT_G}, {MAX_WEIGHT_G_PROFILE}].")
    if "height_cm" in fields and fields["height_cm"] is not None:
        v = fields["height_cm"]
        if not isinstance(v, int | float) or v < MIN_HEIGHT_CM or v > MAX_HEIGHT_CM:
            raise ValueError(f"height_cm must be in [{MIN_HEIGHT_CM}, {MAX_HEIGHT_CM}].")
    for intent in PROFILE_INTENT_FIELDS:
        if intent in fields and not isinstance(fields[intent], bool):
            raise ValueError(f"{intent} must be a boolean.")


def _check_profile_name(value: Any) -> None:
    if value is None:
        return  # explicit None clears the name; allowed.
    if not isinstance(value, str):
        raise ValueError("name must be a string.")
    stripped = value.strip()
    if not stripped:
        raise ValueError("name must be non-empty.")
    if len(stripped) > MAX_NAME_LENGTH:
        raise ValueError(f"name must be <= {MAX_NAME_LENGTH} characters.")


def _check_profile_dob(value: Any) -> None:
    if isinstance(value, str):
        try:
            parsed = date_cls.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("dob must be ISO date YYYY-MM-DD.") from exc
    elif isinstance(value, date_cls):
        parsed = value
    else:
        raise ValueError("dob must be ISO date string or date object.")
    today = datetime.now(UTC).date()
    if parsed > today:
        raise ValueError("dob cannot be in the future.")
    if parsed < MIN_BABY_DOB:
        raise ValueError(f"dob must be on or after {MIN_BABY_DOB.isoformat()}.")


class StoredEvent(BaseModel):
    """A row from the ``events`` table after round-tripping through SQLite."""

    model_config = ConfigDict(extra="forbid")

    id: int
    baby: str
    ts: AwareDatetime
    logged_by: str
    type: EventType
    amount_ml: float | None = None
    food: str | None = None
    diaper: DiaperKind | None = None
    weight_g: float | None = None
    note: str | None = None
    created_at: AwareDatetime


def _now_from_context(info: ValidationInfo) -> datetime | None:
    ctx = info.context
    if not isinstance(ctx, dict):
        return None
    value = ctx.get("now")
    if isinstance(value, datetime):
        return value
    return None

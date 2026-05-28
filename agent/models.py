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

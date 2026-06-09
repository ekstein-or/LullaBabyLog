"""Tool schemas + dispatch.

The model emits tool-call arguments. We never trust them: every payload is
validated through Pydantic (``LogEventArgs``/``QueryLogArgs``/``EditLastArgs``)
before any write. ``query_log`` maps a fixed metric enum to fixed,
parameterized queries — the model never supplies SQL or column names.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from agent.clock import Clock
from agent.config import (
    ConfirmationTemplates,
    InsightsConfig,
    RuntimeConfig,
    VoiceConfig,
    load_insights,
    load_runtime,
    load_validation,
    load_voice,
)
from agent.insights import (
    WakeWindow,
    age_in_weeks,
    handoff_snapshot,
    hydration_status,
    last_event_fact,
    nearing_wake_window,
    predict_next_feed,
    predict_next_nap,
    sleep_state,
    wake_window_for_age,
)
from agent.lang import Language
from agent.models import (
    BabyProfile,
    EventType,
    LogEventArgs,
    Metric,
    QueryLogArgs,
    SetBabyProfileArgs,
    StoredEvent,
)
from agent.obsidian import ObsidianWriter, format_event_line
from agent.repository import FamilyRepository

logger = logging.getLogger(__name__)

# Tool-schema bounds are *hints* to the model; the Pydantic validators in
# agent.models are the enforced layer. They are pulled from the same config
# so a maintainer who tightens the policy does not leave a stale hint here.
_V = load_validation()


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "log_event",
        "description": "Record a baby-care event extracted from a caregiver message.",
        "input_schema": {
            "type": "object",
            "properties": {
                "type": {
                    "type": "string",
                    "enum": [
                        "feed",
                        "diaper",
                        "sleep_start",
                        "sleep_end",
                        "weight",
                        "note",
                    ],
                },
                "ts": {
                    "type": "string",
                    "description": (
                        "ISO8601 absolute time the event occurred (timezone-aware). "
                        'Resolve relative phrases ("just now", "an hour ago", '
                        '"at 2:15") against the current time in the system prompt.'
                    ),
                },
                "amount_ml": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": _V.amount_ml_max,
                },
                "food": {"type": "string", "maxLength": 80},
                "diaper": {"type": "string", "enum": ["wet", "dirty", "both"]},
                "weight_g": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": _V.weight_g_event_max,
                },
                "note": {"type": "string", "maxLength": 500},
            },
            "required": ["type", "ts"],
            "additionalProperties": False,
        },
    },
    {
        "name": "query_log",
        "description": (
            "Answer a question about logged events. Metrics: daily_summary, "
            "last_event, feed_total, count_by_type, time_since_last, sleep_duration; "
            "and the derived insights — handoff ('where are we?'/status), time_awake "
            "('how long has she been up?'), next_nap and next_feed (suggestive "
            "predictions), hydration (wet-diaper count vs target). The returned data "
            "carries only numbers/times/booleans — phrase them; never invent figures. "
            "If the result has a `disclaimer` field, weave it in verbatim. The "
            "insight metrics (handoff, time_awake, next_nap, next_feed, hydration) "
            "are always 'as of now'; the `date` argument applies only to "
            "daily_summary, feed_total, count_by_type, and sleep_duration."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "enum": [
                        "daily_summary",
                        "last_event",
                        "feed_total",
                        "count_by_type",
                        "time_since_last",
                        "sleep_duration",
                        "handoff",
                        "time_awake",
                        "next_nap",
                        "next_feed",
                        "hydration",
                    ],
                },
                "type": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD; defaults to today."},
            },
            "required": ["metric"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_baby_profile",
        "description": (
            "Persist optional baby profile fields. Only call after the user has "
            "consented to the specific piece of information being stored. "
            "Use `consent_to_name`=true together with `name` to record the "
            "baby's name after the caregiver explicitly confirms. Use "
            "`name_offer_declined`=true if the caregiver declines. Use "
            "`optional_fields_offered`=true after you offer to collect "
            "gender/dob/weight/height (offer at most once per profile)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "fields": {
                    "type": "object",
                    "description": (
                        "Allowed keys: name (string), gender ('male'|'female'|"
                        "'other'), dob (YYYY-MM-DD), weight_g (number, "
                        f"{_V.weight_g_profile_min:g}-{_V.weight_g_profile_max:g}), "
                        f"height_cm (number, {_V.height_cm_min:g}-{_V.height_cm_max:g}), "
                        "consent_to_name (boolean), name_offer_declined (boolean), "
                        "optional_fields_offered (boolean)."
                    ),
                },
            },
            "required": ["fields"],
            "additionalProperties": False,
        },
    },
    {
        "name": "edit_last",
        "description": (
            "Correct the most recent event of a given type (or overall) for this chat."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "type": {"type": "string"},
                "fields": {
                    "type": "object",
                    "description": (
                        'field→new value, e.g. {"amount_ml": 100}. Only '
                        "amount_ml/food/diaper/weight_g/note/ts may be edited."
                    ),
                },
            },
            "required": ["fields"],
            "additionalProperties": False,
        },
    },
]


@dataclass(frozen=True)
class ToolContext:
    repo: FamilyRepository
    # Obsidian is optional (§15): the self-host path writes the vault mirror;
    # the hosted path sets this to None and the tool layer skips the mirror.
    obsidian: ObsidianWriter | None
    clock: Clock
    tz: ZoneInfo
    baby: str
    logged_by: str
    voice: VoiceConfig = field(default_factory=load_voice)
    runtime: RuntimeConfig = field(default_factory=load_runtime)
    insights: InsightsConfig = field(default_factory=load_insights)
    # The language of the caregiver's latest message; used to return the
    # health-verification disclaimer in the matching language.
    reply_language: Language = "en"

    @property
    def dedupe_window(self) -> timedelta:
        return timedelta(seconds=self.runtime.dedupe_window_seconds)

    def verify_disclaimer(self) -> str:
        d = self.insights.disclaimer
        return d.verify_he if self.reply_language == "he" else d.verify_en

    def low_hydration_disclaimer(self) -> str:
        d = self.insights.disclaimer
        return d.low_hydration_he if self.reply_language == "he" else d.low_hydration_en


class ToolResult(BaseModel):
    ok: bool
    confirmation: str | None = None
    data: dict[str, Any] | None = None
    error: str | None = None


_Handler = Callable[[dict[str, Any], "ToolContext"], Awaitable["ToolResult"]]


_HANDLERS: dict[str, _Handler] = {}


async def dispatch_tool(name: str, raw_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    handler = _HANDLERS.get(name)
    if handler is None:
        return ToolResult(ok=False, error=f"unknown tool: {name!r}")
    try:
        return await handler(raw_args, ctx)
    except ValidationError as exc:
        logger.warning("tool validation failed: name=%s err=%s", name, exc.errors())
        return ToolResult(ok=False, error=_first_validation_message(exc))
    except ValueError as exc:
        logger.warning("tool rejected args: name=%s err=%s", name, exc)
        return ToolResult(ok=False, error=str(exc))
    except sqlite3.Error as exc:
        logger.exception("sqlite error in tool %s", name)
        return ToolResult(ok=False, error=f"storage error: {exc.__class__.__name__}")
    except OSError as exc:
        logger.exception("obsidian write failed in tool %s", name)
        return ToolResult(ok=False, error=f"obsidian write failed: {exc.__class__.__name__}")


# --- log_event -------------------------------------------------------------


async def _do_log_event(raw_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    args = LogEventArgs.model_validate(raw_args, context={"now": ctx.clock.now()})
    duplicate = ctx.repo.find_dedupe_candidate(ctx.baby, args.type, args.ts, ctx.dedupe_window)
    event = ctx.repo.insert_event(baby=ctx.baby, logged_by=ctx.logged_by, args=args)
    if ctx.obsidian is not None:
        ctx.obsidian.append_event(event)
        if event.type == "weight" and event.weight_g is not None:
            ctx.obsidian.append_growth(
                when=event.ts,
                baby_key=ctx.baby,
                kind="weight",
                before="—",
                after=_fmt_kg(event.weight_g),
                source="log_event",
            )
    confirmation = _confirm_log(event, ctx.tz, ctx.voice)
    if duplicate is not None:
        confirmation = ctx.voice.confirmation_templates.duplicate_prefix.format(
            old=duplicate.logged_by, new=confirmation
        )
    return ToolResult(
        ok=True,
        confirmation=confirmation,
        data={"event": _event_payload(event, ctx.tz)},
    )


def _fmt_kg(grams: float | None) -> str:
    return f"{grams / 1000:g} kg" if grams else "unknown"


def _fmt_cm(cm: float | None) -> str:
    return f"{cm:g} cm" if cm else "unknown"


def _mirror_profile_change(
    ctx: ToolContext, old: BabyProfile, new: BabyProfile, source: str
) -> None:
    """Append growth deltas + rewrite the profile snapshot in the vault."""
    if ctx.obsidian is None:  # hosted mode: the DB is the record, no vault mirror
        return
    now = ctx.clock.now()
    today = now.astimezone(ctx.tz).date()
    if new.weight_g != old.weight_g:
        ctx.obsidian.append_growth(
            when=now,
            baby_key=new.baby_key,
            kind="weight",
            before=_fmt_kg(old.weight_g),
            after=_fmt_kg(new.weight_g),
            source=source,
        )
    if new.height_cm != old.height_cm:
        ctx.obsidian.append_growth(
            when=now,
            baby_key=new.baby_key,
            kind="height",
            before=_fmt_cm(old.height_cm),
            after=_fmt_cm(new.height_cm),
            source=source,
        )
    ctx.obsidian.write_profile(ctx.repo.list_baby_profiles(), today)


def _confirm_log(event: StoredEvent, tz: ZoneInfo, voice: VoiceConfig | None = None) -> str:
    """Seed phrasing for the deterministic confirmation.

    Used verbatim by the test/stub provider and as the Obsidian-side
    canonical line. The real model is allowed to lightly rephrase the
    Telegram reply (e.g. into Hebrew) but cannot drop the numbers or
    the time — those come back to it via ``ToolResult.data``.
    """
    cfg = voice if voice is not None else load_voice()
    hhmm = event.ts.astimezone(tz).strftime("%H:%M")
    templates = cfg.confirmation_templates
    common = {"hhmm": hhmm, "logged_by": event.logged_by}
    builder = _SEED_BUILDERS.get(event.type)
    if builder is not None:
        return builder(event, common, templates)
    return templates.generic.format(type=event.type, **common)


def _seed_feed(event: StoredEvent, common: dict[str, Any], templates: ConfirmationTemplates) -> str:
    return _confirm_feed(event, common["hhmm"], templates)


def _seed_weight(
    event: StoredEvent, common: dict[str, Any], templates: ConfirmationTemplates
) -> str:
    kg = (event.weight_g or 0) / 1000
    return templates.weight.format(kg=f"{kg:g}", **common)


# Chat-facing diaper labels. Wet → safety pin, dirty → poop emoji,
# both → both. The DB still stores "wet" / "dirty" / "both".
_DIAPER_CHAT_LABEL = {
    "wet": "Pee 🧷",
    "dirty": "Poo 💩",
    "both": "Pee + poo 🧷💩",
}


def _seed_diaper(
    event: StoredEvent, common: dict[str, Any], templates: ConfirmationTemplates
) -> str:
    label = _DIAPER_CHAT_LABEL.get(event.diaper or "", event.diaper or "?")
    return templates.diaper.format(diaper=label, **common)


_SeedBuilder = Callable[[StoredEvent, dict[str, Any], ConfirmationTemplates], str]
_SEED_BUILDERS: dict[str, _SeedBuilder] = {
    "feed": _seed_feed,
    "weight": _seed_weight,
    "diaper": _seed_diaper,
    "sleep_start": lambda _e, c, t: t.sleep_start.format(**c),
    "sleep_end": lambda _e, c, t: t.sleep_end.format(**c),
    "note": lambda _e, c, t: t.note.format(**c),
}


def _confirm_feed(event: StoredEvent, hhmm: str, templates: ConfirmationTemplates) -> str:
    if event.amount_ml is not None:
        ml_value = event.amount_ml
        ml: float | int = int(ml_value) if ml_value == int(ml_value) else ml_value
        food = f" ({event.food})" if event.food else ""
        return templates.feed_with_amount.format(
            ml=ml, food=food, hhmm=hhmm, logged_by=event.logged_by
        )
    return templates.feed_food_only.format(food=event.food, hhmm=hhmm, logged_by=event.logged_by)


# --- query_log -------------------------------------------------------------


async def _do_query_log(raw_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    args = QueryLogArgs.model_validate(raw_args)
    day = args.date or ctx.clock.now().date()
    payload = _run_metric(args.metric, args.type, day, ctx)
    return ToolResult(ok=True, data=payload)


def _run_metric(
    metric: Metric,
    type_: EventType | None,
    day: date,
    ctx: ToolContext,
) -> dict[str, Any]:
    insight = _INSIGHT_METRICS.get(metric)
    if insight is not None:
        return insight(ctx)
    return _run_day_metric(metric, type_, day, ctx)


def _run_day_metric(
    metric: Metric,
    type_: EventType | None,
    day: date,
    ctx: ToolContext,
) -> dict[str, Any]:
    if metric == "daily_summary":
        events = ctx.repo.daily_summary(ctx.baby, day, ctx.tz)
        return {
            "date": day.isoformat(),
            "events": [_event_payload(e, ctx.tz) for e in events],
        }
    if metric == "last_event":
        last = ctx.repo.find_last_event(ctx.baby, type_)
        return {"event": _event_payload(last, ctx.tz) if last else None}
    if metric == "feed_total":
        total = ctx.repo.feed_total_ml(ctx.baby, day, ctx.tz)
        count = ctx.repo.count_by_type(ctx.baby, day, "feed", ctx.tz)
        return {"date": day.isoformat(), "total_ml": total, "count": count}
    if metric == "count_by_type":
        if type_ is None:
            raise ValueError("count_by_type requires a type filter.")
        count = ctx.repo.count_by_type(ctx.baby, day, type_, ctx.tz)
        return {"date": day.isoformat(), "type": type_, "count": count}
    if metric == "time_since_last":
        if type_ is None:
            raise ValueError("time_since_last requires a type filter.")
        fact = last_event_fact(ctx.repo, ctx.baby, type_, ctx.clock.now())
        return {
            "type": type_,
            "seconds": int(fact.since.total_seconds()) if fact.since is not None else None,
        }
    if metric == "sleep_duration":
        duration = ctx.repo.sleep_duration(ctx.baby, day, ctx.tz)
        return {"date": day.isoformat(), "seconds": int(duration.total_seconds())}
    raise ValueError(f"unknown metric: {metric}")


def _wake_window(ctx: ToolContext) -> WakeWindow | None:
    profile = ctx.repo.get_baby_profile(ctx.baby)
    today = ctx.clock.now().astimezone(ctx.tz).date()
    weeks = age_in_weeks(profile.dob, today)
    return wake_window_for_age(ctx.insights.wake_windows, weeks)


def _metric_handoff(ctx: ToolContext) -> dict[str, Any]:
    snap = handoff_snapshot(ctx.repo, ctx.baby, ctx.clock.now())
    return {
        "now_local": snap.now.astimezone(ctx.tz).isoformat(),
        "last_feed": _event_payload(snap.last_feed, ctx.tz) if snap.last_feed else None,
        "last_diaper": _event_payload(snap.last_diaper, ctx.tz) if snap.last_diaper else None,
        "asleep": snap.sleep.asleep,
        "awake_for_seconds": (
            int(snap.sleep.awake_for.total_seconds()) if snap.sleep.awake_for else None
        ),
    }


def _metric_time_awake(ctx: ToolContext) -> dict[str, Any]:
    state = sleep_state(ctx.repo, ctx.baby, ctx.clock.now())
    window = _wake_window(ctx)
    awake_seconds = int(state.awake_for.total_seconds()) if state.awake_for else None
    return {
        "asleep": state.asleep,
        "awake_for_seconds": awake_seconds,
        "wake_window_low_min": window.low_min if window else None,
        "wake_window_high_min": window.high_min if window else None,
        "nearing_window": nearing_wake_window(state, window),
    }


def _metric_next_nap(ctx: ToolContext) -> dict[str, Any]:
    now = ctx.clock.now()
    state = sleep_state(ctx.repo, ctx.baby, now)
    window = _wake_window(ctx)
    pred = predict_next_nap(state, window, now)
    return {
        "earliest_local": pred.earliest.astimezone(ctx.tz).isoformat() if pred.earliest else None,
        "latest_local": pred.latest.astimezone(ctx.tz).isoformat() if pred.latest else None,
        "nearing": pred.nearing,
        "asleep": state.asleep,
    }


def _metric_next_feed(ctx: ToolContext) -> dict[str, Any]:
    pred = predict_next_feed(ctx.repo, ctx.baby, ctx.clock.now(), ctx.insights.predictions)
    return {
        "next_estimate_local": (
            pred.next_estimate.astimezone(ctx.tz).isoformat() if pred.next_estimate else None
        ),
        "avg_interval_seconds": (
            int(pred.avg_interval.total_seconds()) if pred.avg_interval else None
        ),
        "based_on": pred.based_on,
    }


def _metric_hydration(ctx: ToolContext) -> dict[str, Any]:
    status = hydration_status(ctx.repo, ctx.baby, ctx.clock.now(), ctx.tz, ctx.insights.hydration)
    # Escalated copy only for a genuine low count — never for a logging gap.
    disclaimer = ctx.low_hydration_disclaimer() if status.is_low_24h else ctx.verify_disclaimer()
    return {
        "wet_today": status.wet_today,
        "wet_24h": status.wet_24h,
        "target_per_day": status.target_per_day,
        "is_low": status.is_low_24h,
        "insufficient_data": status.insufficient_data,
        "disclaimer": disclaimer,
    }


# Insight metrics depend only on the ToolContext (now/profile/config), unlike
# the day/type-scoped metrics above. Dispatched by name to keep _run_metric flat.
_INSIGHT_METRICS: dict[Metric, Callable[[ToolContext], dict[str, Any]]] = {
    "handoff": _metric_handoff,
    "time_awake": _metric_time_awake,
    "next_nap": _metric_next_nap,
    "next_feed": _metric_next_feed,
    "hydration": _metric_hydration,
}


# --- edit_last -------------------------------------------------------------


async def _do_edit_last(raw_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    from agent.models import EditLastArgs  # noqa: PLC0415

    args = EditLastArgs.model_validate(raw_args, context={"now": ctx.clock.now()})
    last = ctx.repo.find_last_event(ctx.baby, args.type)
    if last is None:
        return ToolResult(ok=False, error="no event to edit")
    updated = ctx.repo.update_event(last.id, args.fields)
    if ctx.obsidian is not None:
        ctx.obsidian.replace_line(last, updated)
    confirmation = _confirm_edit(last, updated, ctx)
    return ToolResult(
        ok=True,
        confirmation=confirmation,
        data={"old": _event_payload(last, ctx.tz), "new": _event_payload(updated, ctx.tz)},
    )


def _confirm_edit(old: StoredEvent, new: StoredEvent, ctx: ToolContext) -> str:
    local = new.ts.astimezone(ctx.tz)
    hhmm = local.strftime("%H:%M")
    diffs: list[str] = []
    for col, suffix in (
        ("amount_ml", " ml"),
        ("food", ""),
        ("diaper", ""),
        ("weight_g", " g"),
        ("note", ""),
    ):
        old_v = getattr(old, col)
        new_v = getattr(new, col)
        if old_v != new_v:
            diffs.append(f"{_render_value(old_v)} → {_render_value(new_v)}{suffix}")
    if old.ts != new.ts:
        old_hhmm = old.ts.astimezone(ctx.tz).strftime("%H:%M")
        new_hhmm = new.ts.astimezone(ctx.tz).strftime("%H:%M")
        diffs.append(f"{old_hhmm} → {new_hhmm}")
    templates = ctx.voice.confirmation_templates
    if not diffs:
        return templates.edit_noop.format(type=new.type, hhmm=hhmm)
    return templates.edit.format(type=new.type, hhmm=hhmm, diffs=", ".join(diffs))


def _render_value(value: Any) -> str:
    if value is None:
        return "∅"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# --- helpers ---------------------------------------------------------------


def _event_payload(event: StoredEvent, tz: ZoneInfo) -> dict[str, Any]:
    local = event.ts.astimezone(tz)
    return {
        "id": event.id,
        "ts_local": local.isoformat(),
        "type": event.type,
        "amount_ml": event.amount_ml,
        "food": event.food,
        "diaper": event.diaper,
        "weight_g": event.weight_g,
        "note": event.note,
        "logged_by": event.logged_by,
    }


async def _do_set_baby_profile(raw_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    args = SetBabyProfileArgs.model_validate(raw_args)
    column_fields = _intent_fields_to_columns(args.fields, ctx.clock.now())
    if not column_fields:
        return ToolResult(ok=False, error="set_baby_profile: nothing to update.")
    old_profile = ctx.repo.get_baby_profile(ctx.baby)
    profile = ctx.repo.upsert_baby_profile(ctx.baby, column_fields)
    _mirror_profile_change(ctx, old_profile, profile, source="set_baby_profile")
    confirmation = _confirm_profile_update(profile, column_fields, ctx)
    return ToolResult(
        ok=True,
        confirmation=confirmation,
        data={"profile": _profile_payload(profile)},
    )


def _intent_fields_to_columns(fields: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Translate the LLM-facing intent vocabulary into DB column updates.

    The model uses `name`, `consent_to_name`, `name_offer_declined`,
    `optional_fields_offered` — semantic flags. The DB stores
    `consented_name`, `name_consented_at`, `name_offer_declined_at`,
    `optional_fields_offered_at`. The mapping happens here so the model
    never sees raw column names and never picks them.
    """
    now_iso = now.isoformat()
    out: dict[str, Any] = {}
    if "gender" in fields:
        out["gender"] = fields["gender"]
    if "dob" in fields:
        out["dob"] = (
            fields["dob"].isoformat() if hasattr(fields["dob"], "isoformat") else fields["dob"]
        )
    if "weight_g" in fields:
        out["weight_g"] = float(fields["weight_g"]) if fields["weight_g"] is not None else None
    if "height_cm" in fields:
        out["height_cm"] = float(fields["height_cm"]) if fields["height_cm"] is not None else None
    if fields.get("consent_to_name") is True:
        name_value = fields.get("name")
        if not isinstance(name_value, str) or not name_value.strip():
            raise ValueError("consent_to_name=true requires a non-empty `name`.")
        out["consented_name"] = name_value.strip()
        out["name_consented_at"] = now_iso
    elif "name" in fields and fields.get("consent_to_name") is not False:
        # Bare `name` without consent flag — treat as a no-op to keep the
        # consent boundary explicit. The model is instructed to always pair
        # `name` with `consent_to_name=true`.
        pass
    if fields.get("name_offer_declined") is True:
        out["name_offer_declined_at"] = now_iso
    if fields.get("optional_fields_offered") is True:
        out["optional_fields_offered_at"] = now_iso
    return out


def _confirm_profile_update(profile: BabyProfile, diff: dict[str, Any], ctx: ToolContext) -> str:
    """One-line seed; the model is free to rephrase but cannot drop facts."""
    templates = ctx.voice.profile_confirmation_templates
    if "consented_name" in diff:
        return templates.name_consented.format(name=profile.consented_name)
    if "name_offer_declined_at" in diff:
        return templates.name_declined
    if "optional_fields_offered_at" in diff:
        return templates.optional_offered
    parts: list[str] = []
    if "gender" in diff:
        parts.append(f"gender: {profile.gender}")
    if "dob" in diff:
        parts.append(f"dob: {profile.dob}")
    if "weight_g" in diff:
        kg = (profile.weight_g or 0) / 1000
        parts.append(f"weight: {kg:g} kg")
    if "height_cm" in diff:
        parts.append(f"height: {profile.height_cm:g} cm")
    if not parts:
        return templates.generic
    return templates.fields_saved.format(parts=", ".join(parts))


def _profile_payload(profile: BabyProfile) -> dict[str, Any]:
    return {
        "consented_name": profile.consented_name,
        "name_known": profile.name_known,
        "name_offer_outstanding": profile.name_offer_outstanding,
        "gender": profile.gender,
        "dob": profile.dob.isoformat() if profile.dob else None,
        "weight_g": profile.weight_g,
        "height_cm": profile.height_cm,
        "optional_fields_offered": profile.optional_fields_offered_at is not None,
    }


def _register_handlers() -> None:
    _HANDLERS["log_event"] = _do_log_event
    _HANDLERS["query_log"] = _do_query_log
    _HANDLERS["edit_last"] = _do_edit_last
    _HANDLERS["set_baby_profile"] = _do_set_baby_profile


_register_handlers()


def _first_validation_message(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "invalid arguments"
    first = errors[0]
    loc = ".".join(str(p) for p in first["loc"])
    return f"{loc}: {first['msg']}" if loc else first["msg"]


__all__ = [
    "TOOL_SCHEMAS",
    "ToolContext",
    "ToolResult",
    "dispatch_tool",
    "format_event_line",
    "mirror_profile_change",
]


# Public alias so callers outside the dispatcher (onboarding finalize)
# can reuse the same mirror logic without pulling in the private name.
def mirror_profile_change(
    ctx: ToolContext, old: BabyProfile, new: BabyProfile, *, source: str
) -> None:
    _mirror_profile_change(ctx, old, new, source=source)

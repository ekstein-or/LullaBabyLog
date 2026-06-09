"""Deterministic insights engine.

Pure, side-effect-free derivations over the event log + baby profile, driven
entirely by ``config/insights.toml``. The engine returns **facts** — numbers,
durations, timestamps, and booleans — never prose and never a judgement. The
voice layer phrases them; the model never does the arithmetic (a hard rule for
a health log: every number a caregiver sees comes from here, not the LLM's
memory).

Everything is computed from an injected :class:`~agent.repository.FamilyRepository`
plus an explicit ``now``/``tz``, so each function is unit-testable with a frozen
clock and a temp DB — no network, no wall-clock, no global state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent.config import HydrationConfig, PredictionConfig, WakeWindowConfig
from agent.models import EventType, StoredEvent
from agent.repository import FamilyRepository

# ---- Result types (internal facts, not validated I/O) --------------------


@dataclass(frozen=True)
class WakeWindow:
    """The age-appropriate awake-time span, in minutes."""

    low_min: int
    high_min: int


@dataclass(frozen=True)
class SleepState:
    """Whether the baby is currently asleep and, if awake, for how long."""

    asleep: bool
    last_sleep_end: datetime | None
    awake_for: timedelta | None


@dataclass(frozen=True)
class NapPrediction:
    """A *suggestive* next-nap window derived from last wake + age window."""

    earliest: datetime | None
    latest: datetime | None
    nearing: bool


@dataclass(frozen=True)
class FeedPrediction:
    """Estimated next feed time from the average of recent feed intervals."""

    next_estimate: datetime | None
    avg_interval: timedelta | None
    based_on: int


@dataclass(frozen=True)
class HydrationStatus:
    """Wet-diaper counts (calendar day + rolling 24h) vs configured targets.

    ``insufficient_data`` is True when too few diapers of any kind were logged
    in the window to say anything about hydration — distinct from a genuine
    low count. ``is_low_24h`` is never True when data is insufficient, so a
    logging gap can't trigger a false health alarm.
    """

    wet_today: int
    wet_24h: int
    target_per_day: int
    floor: int
    is_low_24h: bool
    insufficient_data: bool


@dataclass(frozen=True)
class LastEventFact:
    """The most recent event of a type and how long ago it was."""

    event: StoredEvent | None
    since: timedelta | None


@dataclass(frozen=True)
class HandoffSnapshot:
    """A factual 'where are we?' picture for a caregiver tagging in."""

    now: datetime
    last_feed: StoredEvent | None
    last_diaper: StoredEvent | None
    sleep: SleepState


# ---- Age + wake windows --------------------------------------------------


def age_in_weeks(dob: date_cls | None, today: date_cls) -> int | None:
    """Whole weeks since birth, or ``None`` if DOB is unknown/future."""
    if dob is None:
        return None
    delta_days = (today - dob).days
    if delta_days < 0:
        return None
    return delta_days // 7


def wake_window_for_age(cfg: WakeWindowConfig, age_weeks: int | None) -> WakeWindow | None:
    """First bucket whose ``max_weeks`` covers ``age_weeks``.

    Returns ``None`` when wake windows are disabled or the age is unknown.
    Buckets are validated ascending at load time.
    """
    if not cfg.enabled or age_weeks is None:
        return None
    for bucket in cfg.buckets:
        if age_weeks <= bucket.max_weeks:
            return WakeWindow(low_min=bucket.low_min, high_min=bucket.high_min)
    return None


# ---- Sleep state ---------------------------------------------------------


def sleep_state(repo: FamilyRepository, baby: str, now: datetime) -> SleepState:
    """Current asleep/awake state from the latest sleep_start vs sleep_end."""
    last_start = repo.find_last_event(baby, "sleep_start")
    last_end = repo.find_last_event(baby, "sleep_end")
    asleep = last_start is not None and (last_end is None or last_start.ts > last_end.ts)
    last_end_ts = last_end.ts if last_end is not None else None
    if asleep:
        return SleepState(asleep=True, last_sleep_end=last_end_ts, awake_for=None)
    awake_for = now - last_end_ts if last_end_ts is not None else None
    return SleepState(asleep=False, last_sleep_end=last_end_ts, awake_for=awake_for)


# ---- Predictions ---------------------------------------------------------


def predict_next_nap(state: SleepState, window: WakeWindow | None, now: datetime) -> NapPrediction:
    """Suggestive next-nap window: last wake + the age-appropriate span.

    Empty when the baby is asleep, the wake window is unknown, or we have no
    last-wake anchor. ``nearing`` is true once ``now`` is at/after the early
    edge of the window.
    """
    if state.asleep or window is None or state.last_sleep_end is None:
        return NapPrediction(earliest=None, latest=None, nearing=False)
    earliest = state.last_sleep_end + timedelta(minutes=window.low_min)
    latest = state.last_sleep_end + timedelta(minutes=window.high_min)
    return NapPrediction(earliest=earliest, latest=latest, nearing=now >= earliest)


def nearing_wake_window(state: SleepState, window: WakeWindow | None) -> bool:
    """True when an awake baby has been up at least the low edge of the window.

    Single source of truth for "nearing the nap" so the tools layer never
    re-derives it. Equivalent to ``now >= predicted earliest nap``.
    """
    if state.asleep or window is None or state.awake_for is None:
        return False
    return state.awake_for >= timedelta(minutes=window.low_min)


def predict_next_feed(
    repo: FamilyRepository, baby: str, now: datetime, cfg: PredictionConfig
) -> FeedPrediction:
    """Estimate the next feed from the mean gap between recent feeds.

    Needs at least two feeds to form one interval. Empty when predictions are
    disabled or there is too little history.
    """
    if not cfg.enabled:
        return FeedPrediction(next_estimate=None, avg_interval=None, based_on=0)
    feeds = repo.recent_events(baby, "feed", cfg.feed_interval_lookback)
    if len(feeds) < 2:
        return FeedPrediction(next_estimate=None, avg_interval=None, based_on=len(feeds))
    # recent_events is newest-first; gaps between consecutive feeds. Drop
    # sub-floor gaps (cluster feeding / double-logged corrections) so a burst
    # can't pull the estimate to "now" or earlier.
    floor = timedelta(minutes=cfg.min_interval_minutes)
    gaps = [feeds[i].ts - feeds[i + 1].ts for i in range(len(feeds) - 1)]
    usable = [g for g in gaps if g >= floor and g > timedelta()]
    if not usable:
        return FeedPrediction(next_estimate=None, avg_interval=None, based_on=len(feeds))
    avg = sum(usable, timedelta()) / len(usable)
    last_feed_ts = feeds[0].ts
    return FeedPrediction(
        next_estimate=last_feed_ts + avg,
        avg_interval=avg,
        based_on=len(feeds),
    )


# ---- Hydration -----------------------------------------------------------


def hydration_status(
    repo: FamilyRepository, baby: str, now: datetime, tz: ZoneInfo, cfg: HydrationConfig
) -> HydrationStatus:
    """Wet-diaper counts for today (calendar) and the trailing 24h.

    ``is_low_24h`` uses the rolling 24h window — not the partial calendar day —
    so a quiet morning never false-flags low hydration. It only trips when the
    full trailing day is at/below the configured floor.
    """
    local_now = now.astimezone(tz)
    day_start = datetime(local_now.year, local_now.month, local_now.day, tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    window_start = now - timedelta(hours=24)
    wet_today = repo.count_wet_diapers(baby, day_start, day_end)
    wet_24h = repo.count_wet_diapers(baby, window_start, now)
    total_24h = repo.count_diapers(baby, window_start, now)
    insufficient = cfg.enabled and total_24h < cfg.low_signal_min_diapers
    is_low = cfg.enabled and not insufficient and wet_24h <= cfg.low_wet_floor
    return HydrationStatus(
        wet_today=wet_today,
        wet_24h=wet_24h,
        target_per_day=cfg.target_wet_per_day,
        floor=cfg.low_wet_floor,
        is_low_24h=is_low,
        insufficient_data=insufficient,
    )


# ---- Last-event + handoff ------------------------------------------------


def last_event_fact(
    repo: FamilyRepository, baby: str, type_: EventType | None, now: datetime
) -> LastEventFact:
    """Most recent event of ``type_`` (or any type) and the time since it."""
    last = repo.find_last_event(baby, type_)
    if last is None:
        return LastEventFact(event=None, since=None)
    return LastEventFact(event=last, since=now - last.ts)


def handoff_snapshot(repo: FamilyRepository, baby: str, now: datetime) -> HandoffSnapshot:
    """Factual 'where are we?' snapshot: last feed, last diaper, sleep state."""
    return HandoffSnapshot(
        now=now,
        last_feed=repo.find_last_event(baby, "feed"),
        last_diaper=repo.find_last_event(baby, "diaper"),
        sleep=sleep_state(repo, baby, now),
    )


__all__ = [
    "FeedPrediction",
    "HandoffSnapshot",
    "HydrationStatus",
    "LastEventFact",
    "NapPrediction",
    "SleepState",
    "WakeWindow",
    "age_in_weeks",
    "handoff_snapshot",
    "hydration_status",
    "last_event_fact",
    "nearing_wake_window",
    "predict_next_feed",
    "predict_next_nap",
    "sleep_state",
    "wake_window_for_age",
]

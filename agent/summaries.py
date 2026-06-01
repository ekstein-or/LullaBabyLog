"""Date-range summaries for the pediatrician checkup export.

Pure aggregation over the event log → a structured :class:`CheckupSummary`,
plus a renderer that turns it into plain-text-friendly markdown (reads well in
both Telegram and an Obsidian note). Like :mod:`agent.insights`, this module
holds no copy and makes no judgement — every figure comes from the DB, and the
output is explicitly framed as a log summary, not a medical assessment.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent.config import CheckupCopy
from agent.db import Database
from agent.models import BabyProfile, StoredEvent


@dataclass(frozen=True)
class DayRow:
    day: date_cls
    feeds: int
    feed_ml: float
    wet: int
    dirty: int
    naps: int
    sleep_seconds: int


@dataclass(frozen=True)
class CheckupSummary:
    start: date_cls
    end: date_cls
    rows: list[DayRow]
    weights: list[tuple[datetime, float]]

    @property
    def active_days(self) -> int:
        """Days with at least one logged event — the divisor for averages."""
        return sum(
            1 for r in self.rows if r.feeds or r.wet or r.dirty or r.naps or r.sleep_seconds
        )


def _sleep_and_naps_by_day(
    events: list[StoredEvent], tz: ZoneInfo
) -> tuple[dict[date_cls, int], dict[date_cls, int]]:
    """Pair sleep_start→sleep_end across day boundaries.

    Each completed block's duration and one nap-count are attributed to the
    local day it *started* — so an overnight sleep (23:30 → 06:00) is counted
    once on the night it began, not lost to two zero-duration day slices.
    """
    sleep_by_day: dict[date_cls, int] = defaultdict(int)
    naps_by_day: dict[date_cls, int] = defaultdict(int)
    current_start: datetime | None = None
    for e in events:
        if e.type == "sleep_start":
            current_start = e.ts
        elif e.type == "sleep_end" and current_start is not None:
            day = current_start.astimezone(tz).date()
            sleep_by_day[day] += int((e.ts - current_start).total_seconds())
            naps_by_day[day] += 1
            current_start = None
    return sleep_by_day, naps_by_day


def build_checkup(
    db: Database, baby: str, start: date_cls, end: date_cls, tz: ZoneInfo
) -> CheckupSummary:
    """Aggregate per-day rows for ``[start, end]`` inclusive."""
    # Sleep is paired across the whole range (+/- a day at the edges so a block
    # straddling a boundary is still matched) rather than sliced per calendar day.
    span_start = datetime(start.year, start.month, start.day, tzinfo=tz) - timedelta(days=1)
    span_end = datetime(end.year, end.month, end.day, tzinfo=tz) + timedelta(days=2)
    sleep_by_day, naps_by_day = _sleep_and_naps_by_day(
        db.events_in_range(baby, span_start, span_end), tz
    )

    rows: list[DayRow] = []
    weights: list[tuple[datetime, float]] = []
    day = start
    while day <= end:
        events = db.daily_summary(baby, day, tz)
        feeds = [e for e in events if e.type == "feed"]
        wet = sum(1 for e in events if e.type == "diaper" and e.diaper in ("wet", "both"))
        dirty = sum(1 for e in events if e.type == "diaper" and e.diaper in ("dirty", "both"))
        rows.append(
            DayRow(
                day=day,
                feeds=len(feeds),
                feed_ml=sum(e.amount_ml or 0 for e in feeds),
                wet=wet,
                dirty=dirty,
                naps=naps_by_day.get(day, 0),
                sleep_seconds=sleep_by_day.get(day, 0),
            )
        )
        for e in events:
            if e.type == "weight" and e.weight_g is not None:
                weights.append((e.ts, e.weight_g))
        day += timedelta(days=1)
    return CheckupSummary(start=start, end=end, rows=rows, weights=weights)


def _fmt_hm(seconds: int) -> str:
    h, m = divmod(seconds // 60, 60)
    if h and m:
        return f"{h}h{m:02d}m"
    if h:
        return f"{h}h"
    return f"{m}m"


def _avg(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def render_checkup(summary: CheckupSummary, profile: BabyProfile, copy: CheckupCopy) -> str:
    """Plain-text markdown summary, safe for Telegram and Obsidian alike."""
    name = profile.consented_name or profile.baby_key
    lines = [
        f"{copy.title}: {name}",
        f"{copy.period}: {summary.start.isoformat()} → {summary.end.isoformat()}",
        "",
    ]
    active = [
        r for r in summary.rows if r.feeds or r.wet or r.dirty or r.naps or r.sleep_seconds
    ]
    if not active and not summary.weights:
        lines.append(copy.none_logged)
        lines.append("")
        lines.append(copy.disclaimer)
        return "\n".join(lines)

    # List only days with feed/diaper/sleep activity; all-empty days are noise.
    for r in active:
        ml = f" ({r.feed_ml:g} {copy.ml})" if r.feed_ml else ""
        lines.append(
            f"- {r.day.isoformat()}: {r.feeds} {copy.feeds}{ml} · "
            f"{r.wet} {copy.wet} / {r.dirty} {copy.dirty} · "
            f"{r.naps} {copy.naps} ({_fmt_hm(r.sleep_seconds)} {copy.sleep})"
        )

    if active:
        n = len(active)
        lines.extend(
            [
                "",
                f"{copy.daily_averages} ({n}d): "
                f"{_avg([r.feeds for r in active]):.1f} {copy.feeds}, "
                f"{_avg([r.feed_ml for r in active]):.0f} {copy.ml}, "
                f"{_avg([r.wet for r in active]):.1f} {copy.wet}, "
                f"{_fmt_hm(int(_avg([r.sleep_seconds for r in active])))} {copy.sleep}",
            ]
        )

    if summary.weights:
        first_ts, first_g = summary.weights[0]
        last_ts, last_g = summary.weights[-1]
        if len(summary.weights) == 1:
            lines.append(f"{copy.weight}: {last_g / 1000:g} kg")
        else:
            lines.append(
                f"{copy.weight}: {first_g / 1000:g} kg "
                f"({first_ts.date().isoformat()}) → "
                f"{last_g / 1000:g} kg ({last_ts.date().isoformat()})"
            )

    lines.extend(["", copy.disclaimer])
    return "\n".join(lines)


__all__ = ["CheckupSummary", "DayRow", "build_checkup", "render_checkup"]

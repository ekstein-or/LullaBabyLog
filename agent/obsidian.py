"""Obsidian daily-note writer.

Note paths are derived ONLY from validated ``date`` objects — never from raw
text — and resolved within the configured vault root. Writes are atomic via
temp-file + ``os.replace`` so an editor that may have the file open never sees
a half-written note.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from collections.abc import Callable, Iterable
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.config import load_runtime, load_voice
from agent.models import BabyProfile, StoredEvent

_BodyFormatter = Callable[[StoredEvent], str]

# Defaults sourced from config/*.toml at import time. Callers (including
# tests) may override per-instance/per-call; the defaults keep call sites
# concise.
_RUNTIME = load_runtime()
_VOICE = load_voice()
DEFAULT_EMOJI: dict[str, str] = dict(_VOICE.emoji.event)
DEFAULT_BABY_LOG_SUBDIR: str = _RUNTIME.baby_log_subdir

_HHMM_RE = re.compile(r"^- (\d{2}):(\d{2}) ")


class PathConfinementError(Exception):
    """Raised when a computed note path escapes the configured vault root."""


class ObsidianWriter:
    def __init__(
        self,
        vault_path: Path,
        tz: ZoneInfo,
        *,
        emoji: dict[str, str] | None = None,
        baby_log_subdir: str | None = None,
    ) -> None:
        self._vault_path = vault_path.expanduser().resolve()
        self._tz = tz
        self._emoji = emoji if emoji is not None else DEFAULT_EMOJI
        subdir = baby_log_subdir if baby_log_subdir is not None else DEFAULT_BABY_LOG_SUBDIR
        if not self._vault_path.exists():
            raise FileNotFoundError(f"VAULT_PATH does not exist: {self._vault_path}")
        self._baby_log_root = (self._vault_path / subdir).resolve()
        self._baby_log_root.mkdir(parents=True, exist_ok=True)

    def append_event(self, event: StoredEvent) -> None:
        local_day = event.ts.astimezone(self._tz).date()
        path = self._safe_note_path(local_day)
        new_line = format_event_line(event, self._tz, self._emoji)
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        merged = _insert_line_sorted(existing, new_line)
        _atomic_write(path, merged)

    def replace_line(self, old: StoredEvent, new: StoredEvent) -> None:
        old_day = old.ts.astimezone(self._tz).date()
        new_day = new.ts.astimezone(self._tz).date()
        old_line = format_event_line(old, self._tz, self._emoji)
        new_line = format_event_line(new, self._tz, self._emoji)
        if old_day == new_day:
            path = self._safe_note_path(old_day)
            existing = path.read_text(encoding="utf-8") if path.exists() else ""
            if old_line in existing:
                merged = existing.replace(old_line, new_line, 1)
                merged = _insert_line_sorted(_strip_line(merged, new_line), new_line)
            else:
                merged = _insert_line_sorted(existing, new_line)
            _atomic_write(path, merged)
            return
        # Cross-day move: remove from old, add to new.
        old_path = self._safe_note_path(old_day)
        if old_path.exists():
            removed = _strip_line(old_path.read_text(encoding="utf-8"), old_line)
            _atomic_write(old_path, removed)
        new_path = self._safe_note_path(new_day)
        existing = new_path.read_text(encoding="utf-8") if new_path.exists() else ""
        merged = _insert_line_sorted(existing, new_line)
        _atomic_write(new_path, merged)

    def _safe_note_path(self, day: date) -> Path:
        candidate = (self._baby_log_root / f"{day.isoformat()}.md").resolve()
        # candidate.parent must equal the baby-log root; defends against any
        # symlink-style escape introduced by a poisoned vault path.
        if candidate.parent != self._baby_log_root:
            raise PathConfinementError(str(candidate))
        return candidate

    # --- profile + growth mirrors ----------------------------------------

    def write_profile(self, profiles: Iterable[BabyProfile], today: date) -> None:
        """Rewrite ``Profile.md`` with a snapshot of every populated profile.

        A "populated" profile is one with any field set beyond the
        lazy-created defaults (consented_name, gender, dob, weight_g,
        height_cm, or setup_complete_at). Empty profiles are skipped so
        a fresh DB doesn't produce a stub file.
        """
        populated = [p for p in profiles if _profile_has_data(p)]
        if not populated:
            return
        lines: list[str] = ["# Baby Profile", ""]
        for profile in populated:
            lines.extend(self._render_profile_block(profile, today))
            lines.append("")
        lines.append("Updates to weight and height are tracked in [[Growth]].")
        path = self._safe_profile_path()
        _atomic_write(path, "\n".join(lines) + "\n")

    def append_growth(
        self,
        *,
        when: datetime,
        baby_key: str,
        kind: str,
        before: str,
        after: str,
        source: str,
    ) -> None:
        """Append a growth row to ``Growth.md``.

        ``kind`` is "weight" or "height". ``before`` / ``after`` are
        already-formatted strings (e.g. "4.2 kg", "unknown", "53 cm"),
        ``source`` is "/setup", "log_event", or "set_baby_profile" — a
        short tag describing how the change was recorded.
        """
        path = self._safe_growth_path()
        when_local = when.astimezone(self._tz)
        ts = when_local.strftime("%Y-%m-%d %H:%M")
        row = f"- {ts} — `{baby_key}` {kind}: {before} → {after} _(via {source})_"
        existing = path.read_text(encoding="utf-8") if path.exists() else _GROWTH_HEADER
        if not existing.endswith("\n"):
            existing += "\n"
        _atomic_write(path, existing + row + "\n")

    def _render_profile_block(self, profile: BabyProfile, today: date) -> list[str]:
        name = profile.consented_name or profile.baby_key
        lines = [f"## {name}", ""]
        lines.append(f"- **Tag (DB key)**: `{profile.baby_key}`")
        if profile.consented_name:
            lines.append(f"- **Name**: {profile.consented_name}")
        if profile.gender:
            lines.append(f"- **Gender**: {profile.gender}")
        if profile.dob:
            lines.append(f"- **DOB**: {profile.dob.isoformat()} ({_age(profile.dob, today)})")
        if profile.weight_g:
            kg = profile.weight_g / 1000
            lines.append(f"- **Current weight**: {kg:g} kg")
        if profile.height_cm:
            lines.append(f"- **Current height**: {profile.height_cm:g} cm")
        if profile.setup_complete_at:
            local = profile.setup_complete_at.astimezone(self._tz)
            lines.append(f"- **Setup completed**: {local.strftime('%Y-%m-%d %H:%M')}")
        return lines

    def write_checkup(self, content: str, start: date, end: date) -> Path:
        """Persist a checkup summary as a note; filename from validated dates."""
        filename = f"Checkup {start.isoformat()}_{end.isoformat()}.md"
        path = self._safe_meta_path(filename)
        _atomic_write(path, content if content.endswith("\n") else content + "\n")
        return path

    def _safe_profile_path(self) -> Path:
        return self._safe_meta_path("Profile.md")

    def _safe_growth_path(self) -> Path:
        return self._safe_meta_path("Growth.md")

    def _safe_meta_path(self, filename: str) -> Path:
        candidate = (self._baby_log_root / filename).resolve()
        if candidate.parent != self._baby_log_root:
            raise PathConfinementError(str(candidate))
        return candidate


def daily_note_path(vault_path: Path, day: date, *, baby_log_subdir: str | None = None) -> Path:
    subdir = baby_log_subdir if baby_log_subdir is not None else DEFAULT_BABY_LOG_SUBDIR
    base = (vault_path / subdir).resolve()
    candidate = (base / f"{day.isoformat()}.md").resolve()
    if candidate.parent != base:
        raise PathConfinementError(str(candidate))
    return candidate


def format_event_line(event: StoredEvent, tz: ZoneInfo, emoji: dict[str, str] | None = None) -> str:
    local = event.ts.astimezone(tz)
    hhmm = local.strftime("%H:%M")
    glyphs = emoji if emoji is not None else DEFAULT_EMOJI
    body = _event_body(event)
    return f"- {hhmm} {glyphs[event.type]} {body} — {event.logged_by}"


def _format_feed_body(event: StoredEvent) -> str:
    parts: list[str] = ["Feed"]
    if event.amount_ml is not None:
        ml_value = event.amount_ml
        ml: float | int = int(ml_value) if ml_value == int(ml_value) else ml_value
        parts.append(f"{ml}ml")
    if event.food:
        parts.append(f"({event.food})")
    return " ".join(parts)


_DIAPER_LABEL = {
    "wet": "pee #1",
    "dirty": "poo #2 💩",
    "both": "pee #1 + poo #2 💩",
}


def _format_diaper_body(event: StoredEvent) -> str:
    kind = event.diaper or "?"
    label = _DIAPER_LABEL.get(kind, kind)
    return f"Diaper ({label})"


def _format_weight_body(event: StoredEvent) -> str:
    return f"Weight {((event.weight_g or 0) / 1000):g}kg"


def _format_note_body(event: StoredEvent) -> str:
    return f"Note: {event.note or ''}".rstrip()


_BODIES: dict[str, _BodyFormatter] = {
    "feed": _format_feed_body,
    "diaper": _format_diaper_body,
    "weight": _format_weight_body,
    "note": _format_note_body,
    "sleep_start": lambda _e: "Sleep start",
    "sleep_end": lambda _e: "Sleep end",
}


def _event_body(event: StoredEvent) -> str:
    formatter = _BODIES.get(event.type)
    if formatter is None:
        return event.type
    return formatter(event)


def _insert_line_sorted(existing: str, new_line: str) -> str:
    lines = [ln for ln in existing.splitlines() if ln]
    if new_line in lines:
        return existing if existing.endswith("\n") else existing + "\n"
    lines.append(new_line)
    lines.sort(key=_line_sort_key)
    return "\n".join(lines) + "\n"


def _strip_line(existing: str, target: str) -> str:
    lines = [ln for ln in existing.splitlines() if ln and ln != target]
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _line_sort_key(line: str) -> tuple[int, int, str]:
    m = _HHMM_RE.match(line)
    if not m:
        return (1, 0, line)
    return (0, int(m.group(1)) * 60 + int(m.group(2)), line)


_GROWTH_HEADER = "# Growth log\n\nWeight and height changes over time.\n\n"


def _profile_has_data(profile: BabyProfile) -> bool:
    return bool(
        profile.consented_name
        or profile.gender
        or profile.dob
        or profile.weight_g
        or profile.height_cm
        or profile.setup_complete_at
    )


def _age(dob: date, today: date) -> str:
    """Render age as 'N days', 'N weeks', or 'Y years M months'."""
    delta_days = (today - dob).days
    if delta_days < 0:
        return "future date"
    if delta_days < 14:
        return f"{delta_days} days old"
    if delta_days < 84:
        weeks = delta_days // 7
        return f"{weeks} weeks old"
    if delta_days < 365 * 2:
        months = delta_days // 30
        return f"{months} months old"
    years = delta_days // 365
    months = (delta_days % 365) // 30
    return f"{years}y {months}m old"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".lullabot-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise


__all__ = [
    "ObsidianWriter",
    "PathConfinementError",
    "daily_note_path",
    "format_event_line",
]

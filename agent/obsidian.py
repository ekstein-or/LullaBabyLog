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
from collections.abc import Callable
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.models import StoredEvent

_BodyFormatter = Callable[[StoredEvent], str]

BABY_LOG_SUBDIR = "Baby Log"


EMOJI: dict[str, str] = {
    "feed": "🍼",
    "sleep_start": "💤",
    "sleep_end": "💤",
    "diaper": "🧷",
    "weight": "⚖️",
    "note": "📝",
}


_HHMM_RE = re.compile(r"^- (\d{2}):(\d{2}) ")


class PathConfinementError(Exception):
    """Raised when a computed note path escapes the configured vault root."""


class ObsidianWriter:
    def __init__(self, vault_path: Path, tz: ZoneInfo) -> None:
        self._vault_path = vault_path.expanduser().resolve()
        self._tz = tz
        if not self._vault_path.exists():
            raise FileNotFoundError(f"VAULT_PATH does not exist: {self._vault_path}")
        self._baby_log_root = (self._vault_path / BABY_LOG_SUBDIR).resolve()
        self._baby_log_root.mkdir(parents=True, exist_ok=True)

    def append_event(self, event: StoredEvent) -> None:
        local_day = event.ts.astimezone(self._tz).date()
        path = self._safe_note_path(local_day)
        new_line = format_event_line(event, self._tz)
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        merged = _insert_line_sorted(existing, new_line)
        _atomic_write(path, merged)

    def replace_line(self, old: StoredEvent, new: StoredEvent) -> None:
        old_day = old.ts.astimezone(self._tz).date()
        new_day = new.ts.astimezone(self._tz).date()
        old_line = format_event_line(old, self._tz)
        new_line = format_event_line(new, self._tz)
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


def daily_note_path(vault_path: Path, day: date) -> Path:
    base = (vault_path / BABY_LOG_SUBDIR).resolve()
    candidate = (base / f"{day.isoformat()}.md").resolve()
    if candidate.parent != base:
        raise PathConfinementError(str(candidate))
    return candidate


def format_event_line(event: StoredEvent, tz: ZoneInfo) -> str:
    local = event.ts.astimezone(tz)
    hhmm = local.strftime("%H:%M")
    emoji = EMOJI[event.type]
    body = _event_body(event)
    return f"- {hhmm} {emoji} {body} — {event.logged_by}"


def _format_feed_body(event: StoredEvent) -> str:
    parts: list[str] = ["Feed"]
    if event.amount_ml is not None:
        ml_value = event.amount_ml
        ml: float | int = int(ml_value) if ml_value == int(ml_value) else ml_value
        parts.append(f"{ml}ml")
    if event.food:
        parts.append(f"({event.food})")
    return " ".join(parts)


def _format_diaper_body(event: StoredEvent) -> str:
    return f"Diaper ({event.diaper or '?'})"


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
    "BABY_LOG_SUBDIR",
    "EMOJI",
    "ObsidianWriter",
    "PathConfinementError",
    "daily_note_path",
    "format_event_line",
]

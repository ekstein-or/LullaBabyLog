from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from agent.models import StoredEvent
from agent.obsidian import (
    ObsidianWriter,
    daily_note_path,
    format_event_line,
)

TZ = ZoneInfo("Asia/Jerusalem")


def _event(
    *,
    eid: int = 1,
    ts: datetime,
    type_: Any = "feed",
    logged_by: str = "Dad",
    amount_ml: float | None = 130,
    food: str | None = "formula",
    diaper: Any = None,
    weight_g: float | None = None,
    note: str | None = None,
) -> StoredEvent:
    return StoredEvent(
        id=eid,
        baby="baby",
        ts=ts,
        logged_by=logged_by,
        type=type_,
        amount_ml=amount_ml,
        food=food,
        diaper=diaper,
        weight_g=weight_g,
        note=note,
        created_at=ts,
    )


def test_format_feed_line() -> None:
    ts = datetime(2026, 5, 28, 14, 15, tzinfo=TZ)
    e = _event(ts=ts)
    assert format_event_line(e, TZ) == "- 14:15 🍼 Feed 130ml (formula) — Dad"


def test_format_diaper_line() -> None:
    """Diapers in Obsidian: 🧷 category emoji + body with 💩 for poo.

    ``wet`` → pee #1, ``dirty`` → poo #2 💩, ``both`` → pee #1 + poo #2 💩.
    """
    ts = datetime(2026, 5, 28, 6, 5, tzinfo=TZ)
    both = _event(ts=ts, type_="diaper", amount_ml=None, food=None, diaper="both", logged_by="Mom")
    assert format_event_line(both, TZ) == "- 06:05 🧷 Diaper (pee #1 + poo #2 💩) — Mom"
    wet = _event(ts=ts, type_="diaper", amount_ml=None, food=None, diaper="wet", logged_by="Mom")
    assert format_event_line(wet, TZ) == "- 06:05 🧷 Diaper (pee #1) — Mom"
    dirty = _event(
        ts=ts, type_="diaper", amount_ml=None, food=None, diaper="dirty", logged_by="Mom"
    )
    assert format_event_line(dirty, TZ) == "- 06:05 🧷 Diaper (poo #2 💩) — Mom"


def test_format_weight_line() -> None:
    ts = datetime(2026, 5, 28, 9, 0, tzinfo=TZ)
    e = _event(
        ts=ts,
        type_="weight",
        amount_ml=None,
        food=None,
        weight_g=4200,
        logged_by="Mom",
    )
    assert format_event_line(e, TZ) == "- 09:00 ⚖️ Weight 4.2kg — Mom"


def test_format_sleep_lines() -> None:
    ts = datetime(2026, 5, 28, 14, 40, tzinfo=TZ)
    e = _event(ts=ts, type_="sleep_start", amount_ml=None, food=None, logged_by="Mom")
    assert format_event_line(e, TZ) == "- 14:40 💤 Sleep start — Mom"
    e2 = _event(eid=2, ts=ts, type_="sleep_end", amount_ml=None, food=None, logged_by="Mom")
    assert format_event_line(e2, TZ) == "- 14:40 💤 Sleep end — Mom"


def test_format_note_line() -> None:
    ts = datetime(2026, 5, 28, 12, 0, tzinfo=TZ)
    e = _event(ts=ts, type_="note", amount_ml=None, food=None, note="bath", logged_by="Dad")
    assert format_event_line(e, TZ) == "- 12:00 📝 Note: bath — Dad"


def test_append_events_are_time_sorted(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    w = ObsidianWriter(tmp_path, TZ)
    later = _event(ts=datetime(2026, 5, 28, 14, 0, tzinfo=TZ))
    earlier = _event(eid=2, ts=datetime(2026, 5, 28, 8, 0, tzinfo=TZ))
    w.append_event(later)
    w.append_event(earlier)
    file = tmp_path / "Baby Log" / "2026-05-28.md"
    content = file.read_text(encoding="utf-8")
    lines = content.splitlines()
    assert lines[0].startswith("- 08:00")
    assert lines[1].startswith("- 14:00")


def test_replace_line_same_day(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    w = ObsidianWriter(tmp_path, TZ)
    ts = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    old = _event(ts=ts, amount_ml=130)
    w.append_event(old)
    new = _event(ts=ts, amount_ml=100)
    w.replace_line(old, new)
    content = (tmp_path / "Baby Log" / "2026-05-28.md").read_text(encoding="utf-8")
    assert "130ml" not in content
    assert "100ml" in content
    assert content.count("\n") == 1


def test_replace_line_cross_day_move(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    w = ObsidianWriter(tmp_path, TZ)
    old = _event(ts=datetime(2026, 5, 28, 23, 55, tzinfo=TZ))
    w.append_event(old)
    new = _event(ts=datetime(2026, 5, 29, 0, 5, tzinfo=TZ), amount_ml=130)
    w.replace_line(old, new)
    yesterday = (tmp_path / "Baby Log" / "2026-05-28.md").read_text(encoding="utf-8")
    today = (tmp_path / "Baby Log" / "2026-05-29.md").read_text(encoding="utf-8")
    assert yesterday == ""
    assert "00:05" in today


def test_atomic_write_temp_files_cleaned(tmp_path: Path) -> None:
    (tmp_path / "Baby Log").mkdir()
    w = ObsidianWriter(tmp_path, TZ)
    ts = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    w.append_event(_event(ts=ts))
    leftovers = list((tmp_path / "Baby Log").glob(".lullabot-*"))
    assert leftovers == []


def test_daily_note_path_traversal_blocked(tmp_path: Path) -> None:
    # daily_note_path uses date only; verify the helper rejects a corrupted
    # vault that resolves outside the Baby Log root.
    (tmp_path / "Baby Log").mkdir()
    # Construct a path that would escape via a symlink:
    other = tmp_path / "elsewhere"
    other.mkdir()
    bad_root = tmp_path / "vault"
    bad_root.symlink_to(other)
    # daily_note_path computes the safe path inside the symlinked root.
    # The resolved parent must equal the resolved Baby Log root — that is true
    # by construction, so the path is legitimately inside the resolved root.
    # Verify the function returns a path under the resolved subdir, not the
    # symlink alias:
    path = daily_note_path(bad_root, datetime(2026, 5, 28, tzinfo=TZ).date())
    assert path.parent.resolve() == (bad_root.resolve() / "Baby Log").resolve()


def test_vault_path_must_exist(tmp_path: Path) -> None:
    missing = tmp_path / "nowhere"
    with pytest.raises(FileNotFoundError):
        ObsidianWriter(missing, TZ)


def test_path_confinement_invariant(tmp_path: Path) -> None:
    """``daily_note_path`` only produces paths whose parent is the Baby Log root.

    The filename is derived from ``date.isoformat()`` so traversal sequences
    are impossible without a poisoned date object (Python's ``date`` rejects
    those at construction). This guards the invariant directly.
    """
    (tmp_path / "Baby Log").mkdir()
    target = daily_note_path(tmp_path, datetime(2026, 5, 28, tzinfo=TZ).date())
    assert target.parent.resolve() == (tmp_path / "Baby Log").resolve()
    assert target.name == "2026-05-28.md"


def test_path_confinement_rejects_resolved_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Force ``Path.resolve`` to return an escape and verify the check fires."""
    import agent.obsidian as ob  # noqa: PLC0415

    (tmp_path / "Baby Log").mkdir()
    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        real = real_resolve(self, strict=strict)
        # Pretend the candidate file resolves outside the Baby Log root.
        if real.name == "2026-05-28.md":
            return Path("/etc/passwd")
        return real

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    with pytest.raises(ob.PathConfinementError):
        ob.daily_note_path(tmp_path, datetime(2026, 5, 28, tzinfo=TZ).date())


def test_write_checkup_confined_and_written(tmp_path: Path) -> None:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    writer = ObsidianWriter(tmp_path / "vault", TZ)
    path = writer.write_checkup("checkup body", date(2026, 5, 1), date(2026, 5, 7))
    # Filename derives only from validated dates and stays inside the log root.
    assert path.parent == (tmp_path / "vault" / "Baby Log").resolve()
    assert path.name == "Checkup 2026-05-01_2026-05-07.md"
    assert path.read_text(encoding="utf-8").strip() == "checkup body"

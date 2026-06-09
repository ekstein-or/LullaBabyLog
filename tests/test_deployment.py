"""DEPLOYMENT_MODE seam: hosted mode runs with no Obsidian vault mirror (§15).

Obsidian stays ON for self-host (Phase 1 default); hosted sets the writer to
None and the tool layer must skip the mirror without crashing — the DB stays the
record of truth.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.clock import FrozenClock
from agent.config import Settings
from agent.db import Database
from agent.repository import FamilyRepository
from agent.tools import ToolContext, dispatch_tool

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _hosted_ctx(tmp_path: Path) -> ToolContext:
    db = Database(tmp_path / "x.db", FrozenClock(NOW))
    db.init_schema()
    repo = FamilyRepository(db, db.get_or_create_family(-100_100_100).id)
    return ToolContext(
        repo=repo,
        obsidian=None,  # hosted mode
        clock=FrozenClock(NOW),
        tz=TZ,
        baby="baby",
        logged_by="Dad",
    )


def test_deployment_mode_defaults_to_self_host() -> None:
    assert Settings.model_fields["DEPLOYMENT_MODE"].default == "self_host"


async def test_log_event_without_obsidian_persists_and_skips_mirror(tmp_path: Path) -> None:
    ctx = _hosted_ctx(tmp_path)
    res = await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 130, "food": "formula"},
        ctx,
    )
    assert res.ok
    # The event is in the DB...
    assert ctx.repo.find_last_event("baby", "feed") is not None
    # ...but no vault was written (no Baby Log dir created).
    assert not (tmp_path / "vault").exists()


async def test_set_profile_without_obsidian_does_not_crash(tmp_path: Path) -> None:
    ctx = _hosted_ctx(tmp_path)
    res = await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name": "Avi", "consent_to_name": True}},
        ctx,
    )
    assert res.ok
    assert ctx.repo.get_baby_profile("baby").consented_name == "Avi"

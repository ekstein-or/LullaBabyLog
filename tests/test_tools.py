from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.clock import FrozenClock
from agent.db import Database
from agent.obsidian import ObsidianWriter
from agent.repository import FamilyRepository
from agent.tools import (
    TOOL_SCHEMAS,
    ToolContext,
    dispatch_tool,
)

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _repo(tmp_path: Path) -> FamilyRepository:
    db = Database(tmp_path / "x.db", FrozenClock(NOW))
    db.init_schema()
    family = db.get_or_create_family(-100_100_100)
    return FamilyRepository(db, family.id)


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    repo = _repo(tmp_path)
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    return ToolContext(
        repo=repo,
        obsidian=obsidian,
        clock=FrozenClock(NOW),
        tz=TZ,
        baby="baby",
        logged_by="Dad",
    )


async def test_log_event_happy_path(ctx: ToolContext) -> None:
    res = await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 130, "food": "formula"},
        ctx,
    )
    assert res.ok
    assert res.confirmation == "130 ml (formula) at 14:00, Dad 🍼"
    assert ctx.repo.find_last_event("baby", "feed") is not None


async def test_log_event_validation_failure_no_row(ctx: ToolContext) -> None:
    res = await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": -1},
        ctx,
    )
    assert not res.ok
    assert "amount_ml" in (res.error or "")
    assert ctx.repo.find_last_event("baby", "feed") is None


async def test_log_event_dedupe_warning(ctx: ToolContext) -> None:
    first = await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 130, "food": "formula"},
        ctx,
    )
    assert first.ok and "⚠" not in (first.confirmation or "")
    later_ts = NOW + timedelta(minutes=4)
    later_ctx = ToolContext(
        repo=ctx.repo,
        obsidian=ctx.obsidian,
        clock=FrozenClock(later_ts),
        tz=ctx.tz,
        baby=ctx.baby,
        logged_by="Mom",
    )
    second = await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": later_ts.isoformat(), "amount_ml": 130, "food": "formula"},
        later_ctx,
    )
    assert second.ok
    assert "⚠" in (second.confirmation or "")
    assert "kept yours" in (second.confirmation or "").lower()
    # both rows persisted (dedupe warns but does not drop the second row)
    feeds = ctx.repo.daily_summary("baby", NOW.date(), TZ)
    assert len([e for e in feeds if e.type == "feed"]) == 2


async def test_log_event_future_ts_rejected(ctx: ToolContext) -> None:
    future = (NOW + timedelta(minutes=30)).isoformat()
    res = await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": future, "amount_ml": 100},
        ctx,
    )
    assert not res.ok


async def test_query_log_feed_total_empty(ctx: ToolContext) -> None:
    res = await dispatch_tool("query_log", {"metric": "feed_total"}, ctx)
    assert res.ok
    assert res.data == {"date": NOW.date().isoformat(), "total_ml": 0.0, "count": 0}


async def test_query_log_feed_total_with_rows(ctx: ToolContext) -> None:
    await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 100, "food": "formula"},
        ctx,
    )
    await dispatch_tool(
        "log_event",
        {
            "type": "feed",
            "ts": (NOW + timedelta(hours=2)).isoformat(),
            "amount_ml": 150,
            "food": "formula",
        },
        ToolContext(
            repo=ctx.repo,
            obsidian=ctx.obsidian,
            clock=FrozenClock(NOW + timedelta(hours=2)),
            tz=ctx.tz,
            baby=ctx.baby,
            logged_by="Mom",
        ),
    )
    res = await dispatch_tool("query_log", {"metric": "feed_total"}, ctx)
    assert res.ok
    assert res.data is not None
    assert res.data["total_ml"] == 250
    assert res.data["count"] == 2


async def test_query_log_last_event_none(ctx: ToolContext) -> None:
    res = await dispatch_tool("query_log", {"metric": "last_event"}, ctx)
    assert res.ok
    assert res.data == {"event": None}


async def test_query_log_time_since_last(ctx: ToolContext) -> None:
    await dispatch_tool(
        "log_event",
        {
            "type": "feed",
            "ts": (NOW - timedelta(hours=2)).isoformat(),
            "amount_ml": 100,
        },
        ToolContext(
            repo=ctx.repo,
            obsidian=ctx.obsidian,
            clock=FrozenClock(NOW - timedelta(hours=2)),
            tz=ctx.tz,
            baby=ctx.baby,
            logged_by="Dad",
        ),
    )
    res = await dispatch_tool("query_log", {"metric": "time_since_last", "type": "feed"}, ctx)
    assert res.ok
    assert res.data is not None
    assert res.data["seconds"] == 7200


async def test_query_log_count_by_type_requires_type(ctx: ToolContext) -> None:
    res = await dispatch_tool("query_log", {"metric": "count_by_type"}, ctx)
    assert not res.ok
    assert "type" in (res.error or "")


async def test_query_log_bad_metric(ctx: ToolContext) -> None:
    res = await dispatch_tool("query_log", {"metric": "drop_table"}, ctx)
    assert not res.ok


async def test_edit_last_no_event(ctx: ToolContext) -> None:
    res = await dispatch_tool("edit_last", {"fields": {"amount_ml": 100}}, ctx)
    assert not res.ok
    assert res.error == "no event to edit"


async def test_edit_last_updates_row_and_obsidian(ctx: ToolContext, tmp_path: Path) -> None:
    log_res = await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 130, "food": "formula"},
        ctx,
    )
    assert log_res.ok
    edit_res = await dispatch_tool("edit_last", {"type": "feed", "fields": {"amount_ml": 100}}, ctx)
    assert edit_res.ok
    assert "100" in (edit_res.confirmation or "")
    last = ctx.repo.find_last_event("baby", "feed")
    assert last is not None and last.amount_ml == 100
    md = (tmp_path / "vault" / "Baby Log" / "2026-05-28.md").read_text(encoding="utf-8")
    assert "100ml" in md and "130ml" not in md


async def test_edit_last_rejects_unknown_field(ctx: ToolContext) -> None:
    await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 130, "food": "formula"},
        ctx,
    )
    res = await dispatch_tool("edit_last", {"fields": {"id": 99}}, ctx)
    assert not res.ok


async def test_edit_last_future_ts_rejected(ctx: ToolContext) -> None:
    """A hallucinating model cannot vandalize an event with a far-future ts."""
    await dispatch_tool(
        "log_event",
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 130, "food": "formula"},
        ctx,
    )
    far_future = (NOW + timedelta(hours=1)).isoformat()
    res = await dispatch_tool("edit_last", {"fields": {"ts": far_future}}, ctx)
    assert not res.ok
    # original event unchanged
    last = ctx.repo.find_last_event("baby", "feed")
    assert last is not None and last.amount_ml == 130


async def test_unknown_tool(ctx: ToolContext) -> None:
    res = await dispatch_tool("rm_rf", {}, ctx)
    assert not res.ok


def test_tool_schemas_shape() -> None:
    names = {t["name"] for t in TOOL_SCHEMAS}
    assert names == {"log_event", "query_log", "edit_last", "set_baby_profile"}
    for tool in TOOL_SCHEMAS:
        assert "input_schema" in tool
        assert tool["input_schema"]["type"] == "object"
        assert "properties" in tool["input_schema"]


# ---- insight metrics (Phase 1c) ------------------------------------------


async def _log(ctx: ToolContext, type_: str, ts: datetime, **fields: object) -> None:
    payload: dict[str, object] = {"type": type_, "ts": ts.isoformat(), **fields}
    res = await dispatch_tool("log_event", payload, ctx)
    assert res.ok, res.error


async def test_query_handoff(ctx: ToolContext) -> None:
    await _log(ctx, "feed", NOW - timedelta(hours=1), amount_ml=130, food="formula")
    await _log(ctx, "diaper", NOW - timedelta(minutes=30), diaper="wet")
    res = await dispatch_tool("query_log", {"metric": "handoff"}, ctx)
    assert res.ok and res.data is not None
    assert res.data["last_feed"]["amount_ml"] == 130
    assert res.data["last_diaper"]["diaper"] == "wet"
    assert res.data["asleep"] is False


async def test_query_time_awake(ctx: ToolContext) -> None:
    await _log(ctx, "sleep_start", NOW - timedelta(hours=2))
    await _log(ctx, "sleep_end", NOW - timedelta(minutes=75))
    res = await dispatch_tool("query_log", {"metric": "time_awake"}, ctx)
    assert res.ok and res.data is not None
    assert res.data["asleep"] is False
    assert res.data["awake_for_seconds"] == 75 * 60


async def test_query_next_feed_predicts(ctx: ToolContext) -> None:
    await _log(ctx, "feed", NOW - timedelta(hours=4), amount_ml=120)
    await _log(ctx, "feed", NOW - timedelta(hours=2), amount_ml=120)
    await _log(ctx, "feed", NOW, amount_ml=120)
    res = await dispatch_tool("query_log", {"metric": "next_feed"}, ctx)
    assert res.ok and res.data is not None
    assert res.data["based_on"] == 3
    assert res.data["avg_interval_seconds"] == 2 * 3600


async def test_query_hydration_low_carries_disclaimer(ctx: ToolContext) -> None:
    await _log(ctx, "diaper", NOW - timedelta(hours=2), diaper="wet")
    res = await dispatch_tool("query_log", {"metric": "hydration"}, ctx)
    assert res.ok and res.data is not None
    assert res.data["wet_24h"] == 1
    assert res.data["is_low"] is True
    # English disclaimer by default.
    assert "pediatrician" in res.data["disclaimer"]


async def test_query_hydration_disclaimer_hebrew(ctx: ToolContext) -> None:
    await _log(ctx, "diaper", NOW - timedelta(hours=2), diaper="wet")
    he_ctx = ToolContext(
        repo=ctx.repo,
        obsidian=ctx.obsidian,
        clock=ctx.clock,
        tz=TZ,
        baby="baby",
        logged_by="Dad",
        reply_language="he",
    )
    res = await dispatch_tool("query_log", {"metric": "hydration"}, he_ctx)
    assert res.ok and res.data is not None
    # Hebrew copy mentions a doctor (רופא).
    assert "רופא" in res.data["disclaimer"]


async def test_query_next_nap_with_dob(ctx: ToolContext) -> None:
    ctx.repo.upsert_baby_profile("baby", {"dob": "2026-05-14"})  # 2 weeks old at NOW
    await _log(ctx, "sleep_end", NOW - timedelta(minutes=40))
    res = await dispatch_tool("query_log", {"metric": "next_nap"}, ctx)
    assert res.ok and res.data is not None
    assert res.data["earliest_local"] is not None
    assert res.data["asleep"] is False


async def test_query_time_awake_nearing_window(ctx: ToolContext) -> None:
    ctx.repo.upsert_baby_profile("baby", {"dob": "2026-05-14"})
    await _log(ctx, "sleep_end", NOW - timedelta(minutes=90))
    res = await dispatch_tool("query_log", {"metric": "time_awake"}, ctx)
    assert res.ok and res.data is not None
    assert res.data["wake_window_low_min"] is not None
    assert res.data["nearing_window"] is True


async def test_query_hydration_insufficient_data(ctx: ToolContext) -> None:
    # No diapers logged → insufficient, never a low alarm.
    res = await dispatch_tool("query_log", {"metric": "hydration"}, ctx)
    assert res.ok and res.data is not None
    assert res.data["insufficient_data"] is True
    assert res.data["is_low"] is False

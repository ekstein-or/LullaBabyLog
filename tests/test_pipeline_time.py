"""Frozen-clock and timezone tests.

These cover DEVELOPMENT §5 invariants: relative phrases ("just now", "an hour
ago", "at H:MM") resolve against the current local time exposed in the system
prompt; tz pinned via ``Settings.TZ`` is what we render and store; the future
window correctly clamps a hallucinated future ``ts``; DST handling is
correct on a real spring-forward boundary.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr, ValidationError

from agent.clock import FrozenClock
from agent.config import Settings
from agent.db import Database
from agent.llm import ToolCall
from agent.models import LogEventArgs
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps, handle_message
from agent.stub_llm import StubLLMProvider

TZ = ZoneInfo("Asia/Jerusalem")


def _deps(tmp_path: Path, now: datetime) -> PipelineDeps:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(now)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    stub = StubLLMProvider(clock=clock, tz=TZ)
    settings = Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="qwen2.5",
        TELEGRAM_BOT_TOKEN=SecretStr("test-placeholder"),
        TELEGRAM_GROUP_ID=-1,
        SENDER_MAP={"22222222": "Dad"},
        BABY_NAME="baby",
        TZ="Asia/Jerusalem",
        VAULT_PATH=tmp_path / "vault",
        DB_PATH=tmp_path / "x.db",
        WORKING_MEMORY_TURNS=12,
        LOG_LEVEL="INFO",
    )
    return PipelineDeps(
        llm=stub, db=db, obsidian=obsidian, settings=settings, clock=clock, tz=TZ
    )


async def test_just_now_resolves_to_clock(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    deps = _deps(tmp_path, now)
    await handle_message(
        chat_id=1, user_id=22222222, text="fed him 130ml just now", deps=deps
    )
    event = deps.db.find_last_event("baby", "feed")
    assert event is not None
    assert event.ts == now


async def test_an_hour_ago_resolves_to_offset(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    deps = _deps(tmp_path, now)
    await handle_message(
        chat_id=1, user_id=22222222, text="fed him 130ml an hour ago", deps=deps
    )
    event = deps.db.find_last_event("baby", "feed")
    assert event is not None
    assert event.ts == now - timedelta(hours=1)


async def test_at_h_m_resolves_to_today_local(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    deps = _deps(tmp_path, now)
    await handle_message(
        chat_id=1, user_id=22222222, text="fed him 130ml at 12:15", deps=deps
    )
    event = deps.db.find_last_event("baby", "feed")
    assert event is not None
    assert event.ts.astimezone(TZ).strftime("%H:%M") == "12:15"
    assert event.ts.astimezone(TZ).date() == now.date()


async def test_dst_spring_forward_ts_round_trips(tmp_path: Path) -> None:
    # Israel spring-forward 2026-03-27 02:00 → 03:00. Just before vs just
    # after must serialize with the right UTC offset and round-trip.
    before = datetime(2026, 3, 27, 1, 30, tzinfo=TZ)
    after = datetime(2026, 3, 27, 4, 30, tzinfo=TZ)
    assert before.utcoffset() != after.utcoffset()
    for moment in (before, after):
        deps = _deps(tmp_path / f"d-{moment.hour}", moment)
        await handle_message(
            chat_id=1, user_id=22222222, text="fed him 130ml just now", deps=deps
        )
        event = deps.db.find_last_event("baby", "feed")
        assert event is not None
        assert event.ts == moment


async def test_future_ts_more_than_5_min_rejected(tmp_path: Path) -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    deps = _deps(tmp_path, now)
    assert isinstance(deps.llm, StubLLMProvider)
    far_future = (now + timedelta(minutes=30)).isoformat()
    deps.llm.force = [
        ToolCall(
            id="x",
            name="log_event",
            arguments={"type": "feed", "ts": far_future, "amount_ml": 100},
        )
    ]
    await handle_message(chat_id=1, user_id=22222222, text="fed 100ml", deps=deps)
    assert deps.db.find_last_event("baby", "feed") is None


def test_naive_datetime_rejected_at_model() -> None:
    now = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
    naive = now.replace(tzinfo=None).isoformat()
    with pytest.raises(ValidationError):
        LogEventArgs.model_validate(
            {"type": "feed", "ts": naive, "amount_ml": 100},
            context={"now": now},
        )

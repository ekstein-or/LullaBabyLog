"""Tests for the proactive check-in decision logic.

We test :func:`decide_slot_fire` (pure) and :func:`run_slot_job`
(integration with a fake send function). The PTB JobQueue itself is
not exercised — it's tested upstream.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import ProactiveSlot, Settings
from agent.db import Database
from agent.llm import LLMResponse, SystemPrompt
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps
from agent.scheduler import decide_slot_fire, run_slot_job

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 8, 0, tzinfo=TZ)


def _slot(name: str = "morning") -> ProactiveSlot:
    return ProactiveSlot(name=name, hour=8, minute=0, copy_en="Morning", copy_he="בוקר טוב")


# --- pure decision --------------------------------------------------------


def test_fires_when_silent_long_enough() -> None:
    decision = decide_slot_fire(
        chat_id=-100,
        slot=_slot(),
        now=NOW,
        last_chat_activity=NOW - timedelta(hours=13),
        last_proactive_sent=None,
        silence_hours=12,
        dedup_hours=18,
        latest_message_text="fed him 130 ml",
    )
    assert decision.should_send is True
    assert decision.language == "en"


def test_skips_when_recent_activity() -> None:
    decision = decide_slot_fire(
        chat_id=-100,
        slot=_slot(),
        now=NOW,
        last_chat_activity=NOW - timedelta(hours=3),
        last_proactive_sent=None,
        silence_hours=12,
        dedup_hours=18,
        latest_message_text=None,
    )
    assert decision.should_send is False
    assert "silent_for" in decision.reason


def test_skips_when_slot_recently_fired() -> None:
    decision = decide_slot_fire(
        chat_id=-100,
        slot=_slot(),
        now=NOW,
        last_chat_activity=NOW - timedelta(hours=20),
        last_proactive_sent=NOW - timedelta(hours=2),
        silence_hours=12,
        dedup_hours=18,
        latest_message_text=None,
    )
    assert decision.should_send is False
    assert "recently fired" in decision.reason


def test_picks_hebrew_when_latest_message_is_hebrew() -> None:
    decision = decide_slot_fire(
        chat_id=-100,
        slot=_slot(),
        now=NOW,
        last_chat_activity=NOW - timedelta(hours=13),
        last_proactive_sent=None,
        silence_hours=12,
        dedup_hours=18,
        latest_message_text="האכלתי 130 מל",
    )
    assert decision.should_send is True
    assert decision.language == "he"


def test_fires_when_no_prior_activity_at_all() -> None:
    decision = decide_slot_fire(
        chat_id=-100,
        slot=_slot(),
        now=NOW,
        last_chat_activity=None,
        last_proactive_sent=None,
        silence_hours=12,
        dedup_hours=18,
        latest_message_text=None,
    )
    assert decision.should_send is True


# --- integration ----------------------------------------------------------


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="gemma4:e4b",
        TELEGRAM_BOT_TOKEN=SecretStr("x"),
        TELEGRAM_GROUP_ID=-100,
        SENDER_MAP={"22222222": "Dad"},
        BABY_NAME="baby",
        TZ="Asia/Jerusalem",
        VAULT_PATH=tmp_path / "vault",
        DB_PATH=tmp_path / "x.db",
        WORKING_MEMORY_TURNS=12,
        LOG_LEVEL="INFO",
    )


class _StubLLM:
    async def complete(
        self,
        *,
        system: SystemPrompt,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> LLMResponse:
        return LLMResponse()


@pytest.fixture
def deps(tmp_path: Path) -> PipelineDeps:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obs = ObsidianWriter(tmp_path / "vault", TZ)
    return PipelineDeps(
        llm=_StubLLM(),
        db=db,
        obsidian=obs,
        settings=_settings(tmp_path),
        clock=clock,
        tz=TZ,
    )


async def test_run_slot_job_sends_and_marks_state(deps: PipelineDeps) -> None:
    sent: list[tuple[int, str]] = []

    async def send(chat_id: int, text: str) -> None:
        sent.append((chat_id, text))

    await run_slot_job(deps, _slot(), send=send)
    assert sent == [(-100, "Morning")]
    assert deps.family_repo(-100).get_proactive_sent_at(-100, "morning") is not None


async def test_run_slot_job_emits_conversation_log(
    deps: PipelineDeps, caplog: pytest.LogCaptureFixture
) -> None:
    async def send(chat_id: int, text: str) -> None:
        return None

    with caplog.at_level("INFO", logger="agent.conversation"):
        await run_slot_job(deps, _slot(), send=send)
    assert "source=proactive:morning" in caplog.text
    assert "Morning" in caplog.text


async def test_run_slot_job_skips_when_recently_fired(deps: PipelineDeps) -> None:
    deps.family_repo(-100).mark_proactive_sent(-100, "morning", NOW - timedelta(hours=2))
    sent: list[tuple[int, str]] = []

    async def send(chat_id: int, text: str) -> None:
        sent.append((chat_id, text))

    await run_slot_job(deps, _slot(), send=send)
    assert sent == []


async def test_run_slot_job_skips_when_group_unset(tmp_path: Path) -> None:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obs = ObsidianWriter(tmp_path / "vault", TZ)
    settings = _settings(tmp_path)
    settings.TELEGRAM_GROUP_ID = None
    deps = PipelineDeps(
        llm=_StubLLM(), db=db, obsidian=obs, settings=settings, clock=clock, tz=TZ
    )
    sent: list[tuple[int, str]] = []

    async def send(chat_id: int, text: str) -> None:
        sent.append((chat_id, text))

    await run_slot_job(deps, _slot(), send=send)
    assert sent == []


async def test_run_slot_job_swallows_exceptions(deps: PipelineDeps) -> None:
    async def send(chat_id: int, text: str) -> None:
        raise RuntimeError("boom — but the scheduler must not crash")

    # No raise: the catch-all in run_slot_job must contain this.
    await run_slot_job(deps, _slot(), send=send)


async def test_run_slot_job_disabled_via_runtime_config(tmp_path: Path) -> None:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obs = ObsidianWriter(tmp_path / "vault", TZ)
    deps = PipelineDeps(
        llm=_StubLLM(),
        db=db,
        obsidian=obs,
        settings=_settings(tmp_path),
        clock=clock,
        tz=TZ,
    )
    # Disable proactively.
    from agent.config import ProactiveConfig  # noqa: PLC0415

    deps.runtime = deps.runtime.model_copy(
        update={
            "proactive": ProactiveConfig(enabled=False, silence_hours=12, dedup_hours=18)
        }
    )
    sent: list[tuple[int, str]] = []

    async def send(chat_id: int, text: str) -> None:
        sent.append((chat_id, text))

    await run_slot_job(deps, _slot(), send=send)
    assert sent == []

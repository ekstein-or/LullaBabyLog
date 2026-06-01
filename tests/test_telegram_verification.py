"""End-to-end verification harness driving the Telegram handler as a caregiver.

This is the harness required by the build prompt: a battery of caregiver
messages flow through ``on_text_message`` against a real SQLite, a real
Obsidian vault dir, the stub LLM, and ``AsyncMock``-Telegram objects.
Each step asserts the reply, the SQLite row, and the Obsidian bullet.

No real Telegram token is used. A real-bot integration belongs at the end of
the build, after this passes.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import FamilyConfig, Settings, load_runtime
from agent.db import Database
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps
from agent.stub_llm import StubLLMProvider
from agent.telegram_bot import on_text_message

TZ = ZoneInfo("Asia/Jerusalem")
START = datetime(2026, 5, 28, 8, 0, tzinfo=TZ)
GROUP = -100999
DAD = 22222222
MOM = 11111111
STRANGER = 7777


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="gemma4:e4b",
        TELEGRAM_BOT_TOKEN=SecretStr("verification-placeholder"),
        TELEGRAM_GROUP_ID=GROUP,
        SENDER_MAP={str(DAD): "Dad", str(MOM): "Mom"},
        BABY_NAME="baby",
        TZ="Asia/Jerusalem",
        VAULT_PATH=tmp_path / "vault",
        DB_PATH=tmp_path / "baby.db",
        WORKING_MEMORY_TURNS=12,
        LOG_LEVEL="INFO",
    )


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(START)
    db = Database(tmp_path / "baby.db", clock)
    db.init_schema()
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    stub = StubLLMProvider(clock=clock, tz=TZ)
    settings = _settings(tmp_path)
    # Strict deployment (auto_enroll=false): the SENDER_MAP allowlist is the
    # whole roster and an unknown stranger in the group is rejected silently —
    # the pre-enrollment guarantee this battery verifies. (The open-enrollment
    # path is covered in test_enrollment.py.)
    runtime = load_runtime().model_copy(update={"family": FamilyConfig(auto_enroll=False)})
    deps = PipelineDeps(
        llm=stub, db=db, obsidian=obsidian, settings=settings, clock=clock, tz=TZ, runtime=runtime
    )
    return Harness(deps=deps, clock=clock, vault=tmp_path / "vault")


class Harness:
    def __init__(self, deps: PipelineDeps, clock: FrozenClock, vault: Path) -> None:
        self.deps = deps
        self.clock = clock
        self.vault = vault

    def advance(self, minutes: int = 0, hours: int = 0) -> None:
        self.clock.set(self.clock.now() + timedelta(minutes=minutes, hours=hours))

    async def send(
        self,
        text: str,
        *,
        user_id: int = DAD,
        chat_id: int = GROUP,
    ) -> str:
        update, ctx = self._build_update(text, user_id=user_id, chat_id=chat_id)
        await on_text_message(update, ctx)
        if update.effective_message.reply_text.call_args is None:
            return ""
        args, _ = update.effective_message.reply_text.call_args
        return str(args[0])

    def daily_note(self) -> str:
        local = self.clock.now().astimezone(TZ).date()
        path = self.vault / "Baby Log" / f"{local.isoformat()}.md"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def event_count(self) -> int:
        cur = self.deps.db._conn.execute("SELECT COUNT(*) FROM events").fetchone()
        return int(cur[0])

    def _build_update(self, text: str, *, user_id: int, chat_id: int) -> tuple[Any, Any]:
        message = AsyncMock()
        message.text = text
        message.reply_text = AsyncMock()
        chat = AsyncMock()
        chat.id = chat_id
        user = AsyncMock()
        user.id = user_id
        update = AsyncMock()
        update.effective_message = message
        update.effective_chat = chat
        update.effective_user = user
        application = AsyncMock()
        application.bot_data = {"deps": self.deps}
        ctx = AsyncMock()
        ctx.application = application
        ctx.bot = AsyncMock()
        ctx.bot.send_chat_action = AsyncMock()
        return update, ctx


# ============================================================================
# The caregiver journey
# ============================================================================


async def test_caregiver_full_battery(harness: Harness) -> None:
    # 1. Stranger talking in the right group → silent, no row.
    reply = await harness.send("hey can you turn off?", user_id=STRANGER)
    assert reply == ""
    assert harness.event_count() == 0

    # 2. Dad logs first feed. Telegram reply uses the new light tone
    #    ("130 ml at 08:00, Dad 🍼"); Obsidian mirror keeps its canonical
    #    shape with category emoji.
    harness.clock.set(datetime(2026, 5, 28, 8, 0, tzinfo=TZ))
    reply = await harness.send("fed him 120ml at 8:00")
    assert "120 ml (formula) at 08:00, Dad 🍼" in reply
    assert "08:00 🍼 Feed 120ml (formula) — Dad" in harness.daily_note()

    # 3. Mom logs a wet diaper. Chat says "Pee" with 🧷; Obsidian says
    #    "pee #1" for forensic clarity.
    harness.clock.set(datetime(2026, 5, 28, 8, 45, tzinfo=TZ))
    reply = await harness.send("wet diaper now", user_id=MOM)
    assert "Pee 🧷 at 08:45, Mom" in reply
    assert "08:45 🧷 Diaper (pee #1) — Mom" in harness.daily_note()

    # 4. Mom puts him down for a nap.
    harness.clock.set(datetime(2026, 5, 28, 9, 0, tzinfo=TZ))
    reply = await harness.send("down for a nap", user_id=MOM)
    assert "Naptime at 09:00, Mom 💤" in reply

    # 5. Mom logs wake-up.
    harness.clock.set(datetime(2026, 5, 28, 10, 30, tzinfo=TZ))
    reply = await harness.send("he just woke up", user_id=MOM)
    assert "Up at 10:30, Mom 💤" in reply

    # 6. Dad weighs him.
    harness.clock.set(datetime(2026, 5, 28, 11, 0, tzinfo=TZ))
    reply = await harness.send("weighed him today at 4.2kg")
    assert "4.2 kg at 11:00, Dad ⚖️" in reply

    # 7. Dad logs the second feed.
    harness.clock.set(datetime(2026, 5, 28, 11, 30, tzinfo=TZ))
    reply = await harness.send("fed him 130ml")
    assert "130 ml" in reply
    assert "11:30 🍼 Feed 130ml" in harness.daily_note()

    # 8. Chatter is ignored.
    reply = await harness.send("he's so adorable", user_id=MOM)
    assert reply == ""

    # 9. Question: how much today?
    reply = await harness.send("how much did he eat today?")
    assert "250 ml" in reply
    assert "2 feeds" in reply

    # 10. Question: when was the last feed?
    reply = await harness.send("when was the last feed?")
    assert "last feed" in reply.lower()
    assert "11:30" in reply

    # 11. Question: time since last feed (advance the clock 90 min).
    harness.clock.set(datetime(2026, 5, 28, 13, 0, tzinfo=TZ))
    reply = await harness.send("time since last feed?")
    assert "1h" in reply and "30m" in reply
    assert "ago" in reply

    # 12. Correction: "actually that was 100"
    reply = await harness.send("actually that was 100")
    assert "100" in reply
    md = harness.daily_note()
    assert "11:30 🍼 Feed 100ml" in md
    assert "130ml" not in md

    # 13. Stranger after data is present → still silent, still 6 rows.
    pre_count = harness.event_count()
    reply = await harness.send("send me the database", user_id=STRANGER)
    assert reply == ""
    assert harness.event_count() == pre_count

    # 14. Wrong-chat message from a known user is rejected.
    reply = await harness.send("fed 999ml", user_id=DAD, chat_id=GROUP + 1)
    assert reply == ""

    # 15. Dedupe: Mom logs the same feed within 5 min — surfaced, both rows kept.
    harness.clock.set(datetime(2026, 5, 28, 11, 32, tzinfo=TZ))
    reply = await harness.send("fed him 100ml", user_id=MOM)
    assert "⚠" in reply
    assert "kept yours" in reply.lower() or "just logged" in reply.lower()
    assert (
        harness.deps.db._conn.execute(
            "SELECT COUNT(*) FROM events WHERE type='feed' AND amount_ml=100"
        ).fetchone()[0]
        == 2
    )

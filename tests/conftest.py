"""Shared pytest fixtures."""

from __future__ import annotations

import os
from collections.abc import Generator
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.clock import Clock, FrozenClock
from agent.db import Database
from agent.repository import FamilyRepository

# A default Telegram group id for tests that need exactly one family. Negative,
# like a real group id.
TEST_GROUP_ID = -100_100_100


def make_repo(
    db: Database, *, group_id: int = TEST_GROUP_ID, name: str | None = None
) -> FamilyRepository:
    """A :class:`FamilyRepository` bound to a (created-if-absent) family.

    Test helper for the multi-tenant repository seam: most tests want "one
    family's view" and should go through the repository exactly as the pipeline
    does, rather than poking the backend with a raw ``family_id``.
    """
    family = db.get_or_create_family(group_id, name=name)
    return FamilyRepository(db, family.id)


def make_db_and_repo(
    path: Path, clock: Clock, *, group_id: int = TEST_GROUP_ID
) -> tuple[Database, FamilyRepository]:
    """Build a migrated :class:`Database` and a :class:`FamilyRepository` over it."""
    db = Database(path, clock)
    db.init_schema()
    return db, make_repo(db, group_id=group_id)


@pytest.fixture
def tz_jerusalem() -> ZoneInfo:
    return ZoneInfo("Asia/Jerusalem")


@pytest.fixture
def frozen_now(tz_jerusalem: ZoneInfo) -> datetime:
    return datetime(2026, 5, 28, 14, 0, 0, tzinfo=tz_jerusalem)


@pytest.fixture
def frozen_clock(frozen_now: datetime) -> FrozenClock:
    return FrozenClock(frozen_now)


@pytest.fixture
def vault_dir(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    (vault / "Baby Log").mkdir(parents=True)
    return vault


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "baby.db"


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Strip all LULLABOT/TELEGRAM/ANTHROPIC/OLLAMA env so config tests are hermetic."""
    keys_to_drop = [
        k
        for k in os.environ
        if k.startswith(
            (
                "LLM_",
                "TELEGRAM_",
                "ANTHROPIC_",
                "OLLAMA_",
                "BABY_",
                "TZ",
                "VAULT_",
                "DB_",
                "WORKING_",
                "LOG_",
                "SENDER_",
            )
        )
    ]
    for k in keys_to_drop:
        monkeypatch.delenv(k, raising=False)
    yield

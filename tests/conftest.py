"""Shared pytest fixtures."""

from __future__ import annotations

import os
from collections.abc import Generator
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.clock import FrozenClock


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
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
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

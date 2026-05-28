from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from agent.clock import FrozenClock, SystemClock


def test_system_clock_returns_aware_datetime() -> None:
    clk = SystemClock(ZoneInfo("Asia/Jerusalem"))
    now = clk.now()
    assert now.tzinfo is not None
    assert abs((now - datetime.now(UTC)).total_seconds()) < 5


def test_frozen_clock_returns_fixed() -> None:
    fixed = datetime(2026, 5, 28, 14, 0, tzinfo=ZoneInfo("Asia/Jerusalem"))
    clk = FrozenClock(fixed)
    assert clk.now() == fixed
    clk.set(fixed + timedelta(hours=1))
    assert clk.now() == fixed + timedelta(hours=1)


def test_frozen_clock_rejects_naive() -> None:
    with pytest.raises(ValueError):
        FrozenClock(datetime(2026, 5, 28, 14, 0))

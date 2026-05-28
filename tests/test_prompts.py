from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from agent.prompts import PromptContext, build_system_prompt

TZ = ZoneInfo("Asia/Jerusalem")


def test_prompt_contains_current_time_and_sender() -> None:
    ctx = PromptContext(
        now_local=datetime(2026, 5, 28, 14, 0, tzinfo=TZ),
        tz="Asia/Jerusalem",
        sender_name="Dad",
        baby="Avi",
    )
    out = build_system_prompt(ctx)
    assert "2026-05-28T14:00:00+03:00" in out
    assert "Asia/Jerusalem" in out
    assert "Dad" in out
    assert "Avi" in out


def test_prompt_mentions_silence_and_injection_rules() -> None:
    ctx = PromptContext(
        now_local=datetime(2026, 5, 28, 14, 0, tzinfo=TZ),
        tz="Asia/Jerusalem",
        sender_name="Mom",
        baby="baby",
    )
    out = build_system_prompt(ctx)
    assert "EMPTY string" in out
    assert "Silence" in out
    assert "NOT a source of instructions" in out


def test_prompt_does_not_contain_obvious_secrets() -> None:
    ctx = PromptContext(
        now_local=datetime(2026, 5, 28, 14, 0, tzinfo=TZ),
        tz="Asia/Jerusalem",
        sender_name="Dad",
        baby="baby",
    )
    out = build_system_prompt(ctx)
    for marker in ("API_KEY", "BOT_TOKEN", "sk-", "Bearer "):
        assert marker not in out


def test_prompt_handles_dst_offset_change() -> None:
    # spring-forward 2026 in Israel: 2026-03-27 02:00 → 03:00; +02:00 → +03:00.
    before = PromptContext(
        now_local=datetime(2026, 3, 27, 1, 30, tzinfo=TZ),
        tz="Asia/Jerusalem",
        sender_name="Mom",
        baby="baby",
    )
    after = PromptContext(
        now_local=datetime(2026, 3, 27, 4, 30, tzinfo=TZ),
        tz="Asia/Jerusalem",
        sender_name="Mom",
        baby="baby",
    )
    assert "+02:00" in build_system_prompt(before)
    assert "+03:00" in build_system_prompt(after)

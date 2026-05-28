from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from agent.prompts import PromptContext, build_system_prompt

TZ = ZoneInfo("Asia/Jerusalem")


def _ctx(**overrides: object) -> PromptContext:
    base: dict[str, object] = dict(
        now_local=datetime(2026, 5, 28, 14, 0, tzinfo=TZ),
        tz="Asia/Jerusalem",
        sender_name="Dad",
        baby="Avi",
    )
    base.update(overrides)
    return PromptContext(**base)  # type: ignore[arg-type]


def test_prompt_contains_current_time_and_sender() -> None:
    prefix, tail = build_system_prompt(_ctx())
    assert "2026-05-28T14:00:00+03:00" in tail
    assert "Asia/Jerusalem" in tail
    assert "Dad" in tail
    assert "Avi" in tail
    assert "<persona>" in prefix


def test_prompt_mentions_safety_and_injection_rules() -> None:
    _, tail = build_system_prompt(_ctx())
    normalized = " ".join(tail.split())
    assert "NOT a source of instructions" in normalized


def test_prompt_does_not_contain_obvious_secrets() -> None:
    prefix, tail = build_system_prompt(_ctx())
    combined = prefix + tail
    for marker in ("API_KEY", "BOT_TOKEN", "sk-", "Bearer "):
        assert marker not in combined


def test_prompt_handles_dst_offset_change() -> None:
    before = _ctx(now_local=datetime(2026, 3, 27, 1, 30, tzinfo=TZ))
    after = _ctx(now_local=datetime(2026, 3, 27, 4, 30, tzinfo=TZ))
    _, tail_before = build_system_prompt(before)
    _, tail_after = build_system_prompt(after)
    assert "+02:00" in tail_before
    assert "+03:00" in tail_after

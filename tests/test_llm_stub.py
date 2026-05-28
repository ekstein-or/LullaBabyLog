from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from agent.clock import FrozenClock
from agent.llm import LLMError, ToolCall
from agent.stub_llm import StubLLMProvider

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _make() -> StubLLMProvider:
    return StubLLMProvider(clock=FrozenClock(NOW), tz=TZ)


def _user(text: str) -> list[dict[str, object]]:
    return [{"role": "user", "content": text}]


def _msgs(history: list[dict[str, object]]) -> list[dict[str, object]]:
    return history


async def test_fed_ml_emits_log_event_feed() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("just fed him 130ml of formula"), tools=[])
    assert len(res.tool_calls) == 1
    call = res.tool_calls[0]
    assert call.name == "log_event"
    assert call.arguments["type"] == "feed"
    assert call.arguments["amount_ml"] == 130
    assert call.arguments["food"] == "formula"


async def test_breast_emits_feed_with_food_only() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("just nursed him breast left"), tools=[])
    assert res.tool_calls[0].arguments["food"] == "breast_left"


async def test_diaper_dirty() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("dirty diaper now"), tools=[])
    call = res.tool_calls[0]
    assert call.arguments["type"] == "diaper"
    assert call.arguments["diaper"] == "dirty"
    assert call.arguments["ts"] == NOW.isoformat(timespec="seconds")


async def test_sleep_start_and_end() -> None:
    stub = _make()
    s = await stub.complete(system="", messages=_user("down for a nap"), tools=[])
    e = await stub.complete(system="", messages=_user("he just woke up"), tools=[])
    assert s.tool_calls[0].arguments["type"] == "sleep_start"
    assert e.tool_calls[0].arguments["type"] == "sleep_end"


async def test_weight_in_kg() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("weighed him today at 4.2kg"), tools=[])
    assert res.tool_calls[0].arguments["weight_g"] == 4200


async def test_query_total_today() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("how much did he eat today?"), tools=[])
    assert res.tool_calls[0].arguments == {"metric": "feed_total"}


async def test_query_last_feed() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("when was the last feed?"), tools=[])
    assert res.tool_calls[0].arguments["metric"] == "last_event"


async def test_query_time_since_last_feed() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("time since last feed?"), tools=[])
    assert res.tool_calls[0].arguments["metric"] == "time_since_last"


async def test_edit_last_amount() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("actually that was 100"), tools=[])
    call = res.tool_calls[0]
    assert call.name == "edit_last"
    assert call.arguments["fields"]["amount_ml"] == 100


async def test_chatter_is_silent() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("he's such a cutie"), tools=[])
    assert res.tool_calls == []
    assert res.text == ""


@pytest.mark.parametrize(
    "greeting",
    ["hi", "Hello", "hey", "good morning", "Howdy.", "morning"],
)
async def test_greeting_gets_brief_english_reply(greeting: str) -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user(greeting), tools=[])
    assert res.tool_calls == []
    assert "feed" in res.text.lower()
    assert "log" in res.text.lower()
    # Must NOT be a sycophancy opener.
    for banned in ("Great", "Absolutely", "Of course", "Happy to help"):
        assert banned not in res.text


@pytest.mark.parametrize("greeting", ["שלום", "היי", "בוקר טוב"])
async def test_greeting_gets_brief_hebrew_reply(greeting: str) -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user(greeting), tools=[])
    assert res.tool_calls == []
    assert any("֐" <= ch <= "׿" for ch in res.text), (
        f"Expected Hebrew reply to a Hebrew greeting; got: {res.text!r}"
    )


@pytest.mark.parametrize(
    "question",
    [
        "help",
        "?",
        "what can you do?",
        "what can I ask?",
        "how does this work?",
        "what is this",
    ],
)
async def test_capability_question_gets_capability_reply(question: str) -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user(question), tools=[])
    assert res.tool_calls == []
    text = res.text.lower()
    assert "feed" in text
    assert "diaper" in text


async def test_capability_question_in_hebrew_gets_hebrew_reply() -> None:
    stub = _make()
    res = await stub.complete(
        system="", messages=_user("מה אפשר לעשות פה?"), tools=[]
    )
    assert res.tool_calls == []
    assert any("֐" <= ch <= "׿" for ch in res.text)


async def test_force_overrides_pattern() -> None:
    stub = _make()
    stub.force = [
        ToolCall(
            id="x",
            name="log_event",
            arguments={"type": "diaper", "ts": NOW.isoformat(), "diaper": "wet"},
        )
    ]
    res = await stub.complete(system="", messages=_user("anything"), tools=[])
    assert len(res.tool_calls) == 1


async def test_raise_on_next() -> None:
    stub = _make()
    stub.raise_on_next = LLMError("boom")
    with pytest.raises(LLMError):
        await stub.complete(system="", messages=_user("fed 100ml"), tools=[])


async def test_at_h_m_resolves_to_today_local() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("fed him 130ml at 12:15"), tools=[])
    assert res.tool_calls[0].arguments["ts"].endswith("12:15:00+03:00")


async def test_an_hour_ago_resolves_to_offset() -> None:
    stub = _make()
    res = await stub.complete(system="", messages=_user("fed 100ml an hour ago"), tools=[])
    assert res.tool_calls[0].arguments["ts"].endswith("13:00:00+03:00")


async def test_response_to_tool_result_emits_text() -> None:
    stub = _make()
    tool_use: list[dict[str, object]] = [
        {"role": "user", "content": "fed 130ml"},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "log_event",
                    "input": {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 130},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": '{"ok": true, "confirmation": "✓ Feed 130 ml at 14:00, Dad."}',
                }
            ],
        },
    ]
    res = await stub.complete(system="", messages=tool_use, tools=[])
    assert res.tool_calls == []
    assert "Feed 130 ml" in res.text

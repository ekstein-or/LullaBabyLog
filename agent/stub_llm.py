"""Deterministic LLM provider for tests and the CLI demo path.

The stub matches the input message against a small rule table and returns the
corresponding tool calls. After a tool result comes back, it returns a
canned text reply. Anything unmatched produces an empty response — exercising
the silence rule.

The stub never imports the database or filesystem — it only emits ``ToolCall``
objects. The dispatcher actually runs them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from agent.clock import Clock
from agent.llm import LLMResponse, ToolCall


@dataclass
class StubLLMProvider:
    """Pattern-based deterministic provider.

    Parameters
    ----------
    clock : agent.clock.Clock
        Source of truth for `now`. Used to resolve `at H:MM` and relative phrases.
    tz : zoneinfo.ZoneInfo
        Local timezone, applied when computing absolute timestamps.
    force : list[ToolCall] | None
        If set, the first ``complete`` call returns these tool calls instead
        of pattern matching. Cleared after use.
    raise_on_next : Exception | None
        If set, the next ``complete`` raises this exception (and clears it).
    extra_rules : list[Rule]
        Additional pattern rules to install on top of the defaults.
    """

    clock: Clock
    tz: ZoneInfo
    force: list[ToolCall] | None = None
    raise_on_next: Exception | None = None
    extra_rules: list[Rule] = field(default_factory=list)

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> LLMResponse:
        if self.raise_on_next is not None:
            err = self.raise_on_next
            self.raise_on_next = None
            raise err
        if self.force is not None:
            calls = self.force
            self.force = None
            return LLMResponse(text="", tool_calls=calls, stop_reason="tool_use")

        latest_user = _latest_user_message(messages)
        if latest_user is None:
            return LLMResponse()

        last = messages[-1]
        last_role = last.get("role")
        last_content = last.get("content")
        if last_role == "user" and isinstance(last_content, list):
            for block in last_content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    return LLMResponse(text=_render_after_tool(block), stop_reason="end_turn")

        for rule in [*self.extra_rules, *_DEFAULT_RULES]:
            calls = rule(latest_user, self)
            if calls:
                return LLMResponse(text="", tool_calls=calls, stop_reason="tool_use")
        # No tool match: check the discoverability carve-outs (greeting +
        # capability question). These reply with plain text and never log.
        text_reply = _text_carveout(latest_user)
        return LLMResponse(text=text_reply, stop_reason="end_turn")

    # Public helpers for rule authors -------------------------------------

    def now_iso(self) -> str:
        return self.clock.now().isoformat(timespec="seconds")

    def offset_iso(self, **kwargs: float) -> str:
        return (self.clock.now() + timedelta(**kwargs)).isoformat(timespec="seconds")

    def at_today(self, hour: int, minute: int) -> str:
        now = self.clock.now().astimezone(self.tz)
        moment = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return moment.isoformat(timespec="seconds")


Rule = Callable[[str, StubLLMProvider], list[ToolCall]]


_HHMM_RE = re.compile(r"\bat\s+(\d{1,2})[:.](\d{2})\b", re.IGNORECASE)
_FEED_ML_RE = re.compile(r"(\d+)\s*ml\b", re.IGNORECASE)
_WEIGHT_KG_RE = re.compile(r"([\d.]+)\s*kg\b", re.IGNORECASE)
_AGO_HOURS = re.compile(r"\b(an?|\d+)\s*hours?\s*ago\b", re.IGNORECASE)
_AGO_MINUTES = re.compile(r"\b(\d+)\s*min(?:ute)?s?\s*ago\b", re.IGNORECASE)
_ACTUALLY_ML_RE = re.compile(r"actually[^\d]{0,20}(\d+)", re.IGNORECASE)


def _new_id() -> str:
    return f"call_{uuid4().hex[:12]}"


def _resolve_ts(text: str, provider: StubLLMProvider) -> str:
    m = _HHMM_RE.search(text)
    if m:
        return provider.at_today(int(m.group(1)), int(m.group(2)))
    m2 = _AGO_HOURS.search(text)
    if m2:
        token = m2.group(1).lower()
        hours = 1 if token in ("a", "an") else int(token)
        return provider.offset_iso(hours=-hours)
    m3 = _AGO_MINUTES.search(text)
    if m3:
        return provider.offset_iso(minutes=-int(m3.group(1)))
    return provider.now_iso()


def _rule_feed(text: str, provider: StubLLMProvider) -> list[ToolCall]:
    lowered = text.lower()
    if "fed" not in lowered and "feed" not in lowered and "breast" not in lowered:
        return []
    ts = _resolve_ts(text, provider)
    payload: dict[str, Any] = {"type": "feed", "ts": ts}
    ml = _FEED_ML_RE.search(text)
    if ml:
        payload["amount_ml"] = int(ml.group(1))
        payload.setdefault("food", "formula")
    if "breast" in lowered:
        if "right" in lowered:
            payload["food"] = "breast_right"
        else:
            payload["food"] = "breast_left"
    if "amount_ml" not in payload and "food" not in payload:
        return []
    return [ToolCall(id=_new_id(), name="log_event", arguments=payload)]


def _rule_diaper(text: str, provider: StubLLMProvider) -> list[ToolCall]:
    lowered = text.lower()
    if "diaper" not in lowered and "nappy" not in lowered:
        return []
    kind = "both" if "both" in lowered else "dirty" if "dirty" in lowered else "wet"
    ts = _resolve_ts(text, provider)
    return [
        ToolCall(
            id=_new_id(),
            name="log_event",
            arguments={"type": "diaper", "ts": ts, "diaper": kind},
        )
    ]


def _rule_sleep(text: str, provider: StubLLMProvider) -> list[ToolCall]:
    lowered = text.lower()
    if "woke" in lowered or "awake" in lowered or "up from" in lowered:
        return [
            ToolCall(
                id=_new_id(),
                name="log_event",
                arguments={"type": "sleep_end", "ts": _resolve_ts(text, provider)},
            )
        ]
    if "down for" in lowered or "nap" in lowered or "asleep" in lowered or "sleeping" in lowered:
        return [
            ToolCall(
                id=_new_id(),
                name="log_event",
                arguments={"type": "sleep_start", "ts": _resolve_ts(text, provider)},
            )
        ]
    return []


def _rule_weight(text: str, provider: StubLLMProvider) -> list[ToolCall]:
    lowered = text.lower()
    if "weigh" not in lowered:
        return []
    m = _WEIGHT_KG_RE.search(text)
    if not m:
        return []
    weight_g = float(m.group(1)) * 1000
    return [
        ToolCall(
            id=_new_id(),
            name="log_event",
            arguments={"type": "weight", "ts": _resolve_ts(text, provider), "weight_g": weight_g},
        )
    ]


def _rule_query(text: str, provider: StubLLMProvider) -> list[ToolCall]:
    lowered = text.lower()
    if "how much" in lowered and "today" in lowered:
        return [ToolCall(id=_new_id(), name="query_log", arguments={"metric": "feed_total"})]
    if "time since" in lowered and "feed" in lowered:
        return [
            ToolCall(
                id=_new_id(),
                name="query_log",
                arguments={"metric": "time_since_last", "type": "feed"},
            )
        ]
    if "last feed" in lowered or ("when" in lowered and "last" in lowered and "feed" in lowered):
        return [
            ToolCall(
                id=_new_id(),
                name="query_log",
                arguments={"metric": "last_event", "type": "feed"},
            )
        ]
    return []


def _rule_edit(text: str, provider: StubLLMProvider) -> list[ToolCall]:
    m = _ACTUALLY_ML_RE.search(text)
    if not m:
        return []
    return [
        ToolCall(
            id=_new_id(),
            name="edit_last",
            arguments={"type": "feed", "fields": {"amount_ml": int(m.group(1))}},
        )
    ]


_DEFAULT_RULES: list[Rule] = [
    _rule_edit,
    _rule_query,
    _rule_feed,
    _rule_diaper,
    _rule_sleep,
    _rule_weight,
]


_GREETING_RE = re.compile(
    r"^\s*(hi|hello|hey|howdy|hiya|morning|good\s*morning|good\s*evening|"
    r"שלום|היי|הי|בוקר טוב|ערב טוב)\s*[.!?]?\s*$",
    re.IGNORECASE,
)
# Help patterns: anchored 'help' / '?' / common phrasings, plus loose
# substring matches for the Hebrew capability question (which often comes
# with a trailing "פה?" — "here?" — that's not worth enumerating).
_HELP_RE = re.compile(
    r"^\s*(help|\?|what\s+can\s+(you|i)\s+(do|ask)|how\s+does\s+this\s+work|"
    r"what\s+is\s+this|עזרה)\s*[.?!]?\s*$",
    re.IGNORECASE,
)
_HELP_LOOSE_RE = re.compile(
    r"(מה\s+אפשר\s+לעשות|איך\s+זה\s+עובד|מה\s+אתה\s+יודע)"
)


def _text_carveout(text: str) -> str:
    """Stub fallback for the discoverability carve-outs in the system prompt.

    Real model produces its own phrasing; this just keeps the stub-driven
    CLI demo and the tests aligned with the documented behavior.
    """
    if _GREETING_RE.match(text):
        return _greeting_for(text)
    if _HELP_RE.match(text) or _HELP_LOOSE_RE.search(text):
        return _help_for(text)
    return ""


def _greeting_for(text: str) -> str:
    if _is_hebrew(text):
        return "שלום — שלחו האכלה / חיתול / שינה / משקל ואני אתעד."
    return "Hi — tell me a feed, diaper, sleep or weight and I'll log it."


def _help_for(text: str) -> str:
    if _is_hebrew(text):
        return (
            "אני מתעד האכלות, חיתולים, שינה, משקל. "
            "שאלו 'כמה היום?' או תקנו עם 'בעצם 100'."
        )
    return (
        "I log feeds, diapers, sleep, weight. "
        "Ask 'how much today?' or correct with 'actually 100'."
    )


def _is_hebrew(text: str) -> bool:
    return any("֐" <= ch <= "׿" for ch in text)


def _latest_user_message(messages: list[dict[str, Any]]) -> str | None:
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    return block.get("text") or None
    return None


def _render_after_tool(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            return ""
    elif isinstance(content, dict):
        parsed = content
    else:
        return ""
    if not isinstance(parsed, dict):
        return ""
    if parsed.get("ok") is False:
        return parsed.get("error") or "error"
    if parsed.get("confirmation"):
        return str(parsed["confirmation"])
    data = parsed.get("data") or {}
    return _render_query_data(data)


def _render_query_data(data: dict[str, Any]) -> str:
    """Stub-side rendering of a query result.

    Matches the new voice: number first, context after, one short line.
    The real model will produce its own phrasing from the same data; this
    is the deterministic fallback the test suite asserts against.
    """
    if "total_ml" in data:
        count = data.get("count", 0)
        plural = "feed" if count == 1 else "feeds"
        return f"{int(data['total_ml'])} ml today across {count} {plural}."
    if "type" in data and data.get("metric") == "time_since_last":
        # Handled below via 'seconds'; left for forward-compat.
        return ""
    if "seconds" in data and data["seconds"] is not None:
        return _format_duration(int(data["seconds"]))
    if "event" in data:
        return _format_last_event(data.get("event"))
    if "events" in data:
        n = len(data["events"])
        plural = "event" if n == 1 else "events"
        return f"{n} {plural} on {data.get('date', 'today')}."
    return ""


def _format_duration(seconds: int) -> str:
    hours, rem = divmod(seconds, 3600)
    mins = rem // 60
    if hours:
        return f"Last feed was {hours}h {mins}m ago."
    return f"Last feed was {mins}m ago."


def _format_last_event(event: dict[str, Any] | None) -> str:
    if event is None:
        return "No events yet."
    ts_text = (event.get("ts_local") or "")[:16].replace("T", " ")
    return f"Last {event.get('type')} at {ts_text}, {event.get('logged_by')}."


__all__ = ["Rule", "StubLLMProvider"]

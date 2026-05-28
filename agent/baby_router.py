"""Map a `Name: rest` prefix to a baby_key for twin households.

Only used when more than one consented baby profile exists. When there
is one profile (or none), the pipeline always routes to ``BABY_NAME``.

The matcher is deliberately tiny and conservative:
- The prefix must be at the start of the message.
- The separator is ``:`` (optionally with surrounding whitespace).
- The name part must match one of the profiles' ``consented_name``
  values case-insensitively.

If nothing matches we return ``None`` and the pipeline asks one short
clarifying question rather than guessing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent.models import BabyProfile

_PREFIX_RE = re.compile(r"^\s*([^\s:][^:]{0,40})\s*:\s*(.*)$", re.DOTALL)


@dataclass(frozen=True)
class RouteDecision:
    """Result of routing a single message to a baby_key.

    ``baby_key`` is None when the caller should ask a clarifying
    question (more than one profile, no prefix or unknown prefix).
    ``text`` is the message with the matched prefix stripped, or the
    original message when no prefix was found.
    """

    baby_key: str | None
    text: str
    matched_name: str | None = None


def route_message(text: str, profiles: list[BabyProfile]) -> RouteDecision:
    consented = [p for p in profiles if p.consented_name and p.name_known]
    if len(consented) <= 1:
        # Single or zero named profiles — fall back to the default baby_key
        # which the caller already knows about. Returning ``baby_key=None``
        # here would force an unnecessary clarifying question.
        default = profiles[0].baby_key if profiles else None
        return RouteDecision(baby_key=default, text=text)
    match = _PREFIX_RE.match(text)
    if match is None:
        return RouteDecision(baby_key=None, text=text)
    candidate = match.group(1).strip()
    rest = match.group(2).strip()
    for profile in consented:
        # `consented` was filtered for profile.consented_name truthy.
        name = profile.consented_name or ""
        if name.lower() == candidate.lower():
            return RouteDecision(
                baby_key=profile.baby_key,
                text=rest or text,
                matched_name=name,
            )
    return RouteDecision(baby_key=None, text=text)


__all__ = ["RouteDecision", "route_message"]

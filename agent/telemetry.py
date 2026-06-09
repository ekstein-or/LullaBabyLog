"""Telemetry export allowlist — the GDPR trap guard (Phase 1 seed, §11).

The plan's OVERRIDE RULE: anything shipped to a third-party telemetry exporter
(Datadog/Sentry/OTel) must pass an **allowlist**, never a denylist. A denylist
leaks whatever someone forgot to add; an allowlist guarantees a brand-new or
unknown field never escapes. This is the same shape as the ``SecretFilter`` that
scrubs secrets (``agent/main.py``): a processor that emits *only* allowlisted
keys before export.

Phase 1 ships the allowlist + processor as a small, tested seam off the critical
path. Wiring it to a real exporter lands with the Postgres phase (§18 Phase 2);
until then this is the single source of truth for "what may leave the box".

NEVER add ``note``, ``food``, ``amount_ml``/``weight_g`` values, the raw
caregiver message, or any free text here — those are infant health data and must
stay local. Only stable identifiers and operational metadata belong.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# The exhaustive set of fields permitted to leave the process for telemetry.
# Identifiers + operational metadata only — no content, no health values.
TELEMETRY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "family_id",
        "chat_id",
        "event",  # a short event name, e.g. "message_handled"
        "event_type",  # the care-event category, e.g. "feed" — NOT its values
        "source",
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "error_class",
        "tool_name",
        "metric",
    }
)


def redact_for_export(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return only the allowlisted entries of ``fields``.

    Unknown keys — including any added in the future — are dropped by default.
    Use this immediately before handing a record to a telemetry exporter.
    """
    return {key: value for key, value in fields.items() if key in TELEMETRY_ALLOWLIST}


__all__ = ["TELEMETRY_ALLOWLIST", "redact_for_export"]

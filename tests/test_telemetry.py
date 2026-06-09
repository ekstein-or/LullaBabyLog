"""The telemetry export allowlist must never leak content or health values."""

from __future__ import annotations

from agent.telemetry import TELEMETRY_ALLOWLIST, redact_for_export


def test_allowlist_keeps_identifiers_and_metadata() -> None:
    record = {
        "family_id": 7,
        "chat_id": -100123,
        "event": "message_handled",
        "event_type": "feed",
        "latency_ms": 42,
        "input_tokens": 100,
        "output_tokens": 20,
        "error_class": "LLMError",
    }
    assert redact_for_export(record) == record


def test_allowlist_drops_health_content_and_raw_text() -> None:
    record = {
        "family_id": 7,
        "note": "fussy after the late feed",  # free text — must never escape
        "amount_ml": 130,  # health value
        "weight_g": 4200,  # health value
        "food": "formula",
        "message": "fed him 130ml",  # raw caregiver message
        "consented_name": "Avi",  # PII
    }
    out = redact_for_export(record)
    assert out == {"family_id": 7}
    for leaked in ("note", "amount_ml", "weight_g", "food", "message", "consented_name"):
        assert leaked not in out


def test_unknown_future_field_is_dropped_by_default() -> None:
    # The allowlist semantics: a brand-new field nobody allowlisted never leaks.
    assert redact_for_export({"some_new_field_2027": "secret"}) == {}


def test_allowlist_is_frozen_and_content_free() -> None:
    # Guard against a future edit accidentally allowlisting a health/content key.
    forbidden = {"note", "food", "amount_ml", "weight_g", "height_cm", "message", "text"}
    assert forbidden.isdisjoint(TELEMETRY_ALLOWLIST)

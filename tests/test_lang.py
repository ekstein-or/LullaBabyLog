"""Unit tests for the shared Hebrew detector."""

from __future__ import annotations

import pytest

from agent.lang import looks_hebrew


@pytest.mark.parametrize(
    "text",
    [
        "שלום",
        "בוקר טוב",
        "fed him 130 ml ב-14:00",  # mixed script — any Hebrew char wins
        "Avi: 130ml ✓",  # latin + status, no Hebrew → falsy
    ],
)
def test_detects_any_hebrew_character(text: str) -> None:
    expected = any("֐" <= ch <= "׿" for ch in text)
    assert looks_hebrew(text) is expected


def test_empty_and_none() -> None:
    assert looks_hebrew("") is False
    assert looks_hebrew(None) is False


def test_pure_emoji_is_not_hebrew() -> None:
    assert looks_hebrew("🍼💤🧷⚖️") is False


def test_english_only_is_not_hebrew() -> None:
    assert looks_hebrew("fed him 130 ml at 2pm") is False

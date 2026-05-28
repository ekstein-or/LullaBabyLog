"""Tests for the twin prefix router."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from agent.baby_router import route_message
from agent.models import BabyProfile

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _profile(name: str, key: str, *, consented: bool = True) -> BabyProfile:
    return BabyProfile(
        id=1,
        baby_key=key,
        consented_name=name,
        name_consented_at=NOW if consented else None,
        created_at=NOW,
        updated_at=NOW,
    )


def test_zero_profiles_returns_none_key() -> None:
    decision = route_message("fed 130ml", [])
    assert decision.baby_key is None


def test_single_profile_routes_to_its_key() -> None:
    profile = _profile("Avi", "baby")
    decision = route_message("fed 130ml", [profile])
    assert decision.baby_key == "baby"
    assert decision.text == "fed 130ml"


def test_two_profiles_route_by_prefix() -> None:
    a = _profile("Avi", "baby")
    n = _profile("Noa", "baby_2")
    decision = route_message("Noa: 130ml", [a, n])
    assert decision.baby_key == "baby_2"
    assert decision.matched_name == "Noa"
    assert decision.text == "130ml"


def test_two_profiles_unknown_prefix_returns_none() -> None:
    a = _profile("Avi", "baby")
    n = _profile("Noa", "baby_2")
    decision = route_message("Liat: 130ml", [a, n])
    assert decision.baby_key is None


def test_two_profiles_no_prefix_returns_none() -> None:
    a = _profile("Avi", "baby")
    n = _profile("Noa", "baby_2")
    decision = route_message("fed 130ml", [a, n])
    assert decision.baby_key is None


def test_case_insensitive_match() -> None:
    a = _profile("Avi", "baby")
    n = _profile("Noa", "baby_2")
    decision = route_message("noa: 130ml", [a, n])
    assert decision.baby_key == "baby_2"

"""Identity resolution, the family/caregivers DB layer, and SENDER_MAP seeding.

Security-boundary coverage: the authorization filter must accept known
caregivers, reject wrong-chat / discovery / strict / locked / over-cap senders,
and only offer enrollment to an unknown sender when the family is open.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import FamilyConfig, Settings
from agent.db import Database
from agent.identity import (
    DEFAULT_DISPLAY_NAME,
    IdentityResolver,
    infer_role,
    seed_caregivers_from_sender_map,
)

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
GROUP = -100123


@pytest.fixture
def db(tmp_path: Path) -> Database:
    d = Database(tmp_path / "x.db", FrozenClock(NOW))
    d.init_schema()
    return d


def _settings(
    *, group_id: int | None = GROUP, sender_map: dict[str, str] | None = None
) -> Settings:
    return Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="gemma4:e4b",
        TELEGRAM_BOT_TOKEN=SecretStr("test-placeholder"),
        TELEGRAM_GROUP_ID=group_id,
        SENDER_MAP=sender_map if sender_map is not None else {},
        BABY_NAME="baby",
        TZ="Asia/Jerusalem",
        VAULT_PATH=Path("/tmp/v"),
        DB_PATH=Path("/tmp/d"),
        WORKING_MEMORY_TURNS=12,
        LOG_LEVEL="INFO",
    )


def _resolver(
    db: Database,
    *,
    group_id: int | None = GROUP,
    sender_map: dict[str, str] | None = None,
    family: FamilyConfig | None = None,
) -> IdentityResolver:
    return IdentityResolver(
        db=db,
        settings=_settings(group_id=group_id, sender_map=sender_map),
        family=family if family is not None else FamilyConfig(),
    )


# --- role inference --------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Mom", "mother"),
        ("mommy", "mother"),
        ("אמא", "mother"),
        ("Dad", "father"),
        ("אבא", "father"),
        ("Grandma", "grandparent"),
        ("סבתא", "grandparent"),
        ("Or", None),
        ("Noa", None),
        ("", None),
    ],
)
def test_infer_role(name: str, expected: str | None) -> None:
    assert infer_role(name) == expected


# --- DB family/caregivers --------------------------------------------------


def test_get_or_create_family_is_idempotent(db: Database) -> None:
    a = db.get_or_create_family(GROUP, name="The Cohens")
    b = db.get_or_create_family(GROUP)
    assert a.id == b.id
    assert a.telegram_group_id == GROUP
    assert a.enrollment_open is True
    # Name only applied at creation; second call doesn't wipe it.
    assert b.name == "The Cohens"


def test_enroll_find_list_count(db: Database) -> None:
    assert db.find_caregiver(GROUP, 111) is None
    assert db.count_caregivers(GROUP) == 0
    c = db.enroll_caregiver(GROUP, 111, display_name="Mom", role="mother")
    assert c.display_name == "Mom"
    assert c.role == "mother"
    assert c.status == "active"
    found = db.find_caregiver(GROUP, 111)
    assert found is not None and found.id == c.id
    db.enroll_caregiver(GROUP, 222, display_name="Dad", role="father")
    assert db.count_caregivers(GROUP) == 2
    assert [cg.display_name for cg in db.list_caregivers(GROUP)] == ["Mom", "Dad"]


def test_enroll_is_idempotent_and_renames(db: Database) -> None:
    db.enroll_caregiver(GROUP, 111, display_name="Mom")
    again = db.enroll_caregiver(GROUP, 111, display_name="Mommy", role="mother")
    assert db.count_caregivers(GROUP) == 1
    assert again.display_name == "Mommy"
    assert again.role == "mother"


def test_enroll_rejects_blank_name_and_bad_role(db: Database) -> None:
    with pytest.raises(ValueError):
        db.enroll_caregiver(GROUP, 111, display_name="   ")
    with pytest.raises(ValueError):
        db.enroll_caregiver(GROUP, 111, display_name="X", role="boss")  # type: ignore[arg-type]


def test_set_enrollment_open_toggles(db: Database) -> None:
    assert db.get_or_create_family(GROUP).enrollment_open is True
    fam = db.set_enrollment_open(GROUP, False)
    assert fam.enrollment_open is False
    assert db.get_or_create_family(GROUP).enrollment_open is False
    assert db.set_enrollment_open(GROUP, True).enrollment_open is True


def test_caregivers_scoped_by_group(db: Database) -> None:
    db.enroll_caregiver(GROUP, 111, display_name="Mom")
    other = -200999
    assert db.find_caregiver(other, 111) is None
    assert db.count_caregivers(other) == 0


# --- resolver: resolve / display_name --------------------------------------


def test_resolve_and_display_name_for_enrolled(db: Database) -> None:
    db.enroll_caregiver(GROUP, 111, display_name="Mom", role="mother")
    resolver = _resolver(db)
    caregiver = resolver.resolve(111)
    assert caregiver is not None and caregiver.display_name == "Mom"
    assert resolver.display_name(111) == "Mom"


def test_display_name_falls_back_to_sender_map_then_default(db: Database) -> None:
    resolver = _resolver(db, sender_map={"222": "Dad"})
    assert resolver.display_name(222) == "Dad"  # not enrolled, but in SENDER_MAP
    assert resolver.display_name(999) == DEFAULT_DISPLAY_NAME  # unknown entirely


def test_resolve_none_in_discovery_mode(db: Database) -> None:
    resolver = _resolver(db, group_id=None)
    assert resolver.resolve(111) is None
    assert resolver.display_name(111) == DEFAULT_DISPLAY_NAME


# --- resolver: authorize (the security boundary) ---------------------------


def test_authorize_accepts_enrolled_caregiver(db: Database) -> None:
    db.enroll_caregiver(GROUP, 111, display_name="Mom")
    assert _resolver(db).authorize(GROUP, 111).outcome == "accepted"


def test_authorize_accepts_sender_map_allowlist(db: Database) -> None:
    # In SENDER_MAP but not in DB → permanent allowlist, accepted without enroll.
    resolver = _resolver(db, sender_map={"111": "Mom"})
    assert resolver.authorize(GROUP, 111).outcome == "accepted"


def test_authorize_rejects_wrong_chat(db: Database) -> None:
    assert _resolver(db).authorize(-999, 111).outcome == "rejected"


def test_authorize_rejects_missing_ids(db: Database) -> None:
    resolver = _resolver(db)
    assert resolver.authorize(None, 111).outcome == "rejected"
    assert resolver.authorize(GROUP, None).outcome == "rejected"


def test_authorize_discovery_mode_rejects(db: Database) -> None:
    decision = _resolver(db, group_id=None).authorize(GROUP, 111)
    assert decision.outcome == "rejected"
    assert "discovery" in decision.reason


def test_authorize_unknown_sender_enrolls_when_open(db: Database) -> None:
    assert _resolver(db).authorize(GROUP, 555).outcome == "enroll"


def test_authorize_strict_mode_rejects_unknown(db: Database) -> None:
    resolver = _resolver(db, family=FamilyConfig(auto_enroll=False))
    assert resolver.authorize(GROUP, 555).outcome == "rejected"


def test_authorize_locked_family_rejects_unknown(db: Database) -> None:
    db.set_enrollment_open(GROUP, False)
    assert _resolver(db).authorize(GROUP, 555).outcome == "rejected"


def test_authorize_rejects_when_at_max_members(db: Database) -> None:
    resolver = _resolver(db, family=FamilyConfig(max_members=2))
    db.enroll_caregiver(GROUP, 111, display_name="Mom")
    db.enroll_caregiver(GROUP, 222, display_name="Dad")
    decision = resolver.authorize(GROUP, 333)
    assert decision.outcome == "rejected"
    assert "max_members" in decision.reason


# --- seeding ---------------------------------------------------------------


def test_seed_from_sender_map_first_run(db: Database) -> None:
    settings = _settings(sender_map={"111": "Mom", "222": "Dad"})
    n = seed_caregivers_from_sender_map(db, settings)
    assert n == 2
    names = {cg.telegram_user_id: cg.display_name for cg in db.list_caregivers(GROUP)}
    assert names == {111: "Mom", 222: "Dad"}
    # Mom/Dad get inferred roles from their names.
    roles = {cg.display_name: cg.role for cg in db.list_caregivers(GROUP)}
    assert roles == {"Mom": "mother", "Dad": "father"}


def test_seed_is_idempotent_and_skips_when_roster_nonempty(db: Database) -> None:
    settings = _settings(sender_map={"111": "Mom"})
    assert seed_caregivers_from_sender_map(db, settings) == 1
    # Second run: roster non-empty → no-op (never resurrects removed members).
    assert seed_caregivers_from_sender_map(db, settings) == 0
    assert db.count_caregivers(GROUP) == 1


def test_seed_noop_without_group_or_map(db: Database) -> None:
    assert seed_caregivers_from_sender_map(db, _settings(group_id=None, sender_map={"1": "A"})) == 0
    assert seed_caregivers_from_sender_map(db, _settings(sender_map={})) == 0
    assert db.count_caregivers(GROUP) == 0

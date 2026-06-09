"""Phase 2 — baby profile + consent flow.

Covers:
- The schema migration + lazy-create-on-read behavior.
- ``SetBabyProfileArgs`` validation: name length, gender enum, dob window,
  weight/height ranges, intent-flag types.
- The dispatcher's intent→column translation, especially the consent
  boundary (``consent_to_name=true`` together with ``name``).
- The prompt-context surfaces the profile state so the model can decide
  whether to ask for consent.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr, ValidationError

from agent.clock import FrozenClock
from agent.config import Settings
from agent.db import Database
from agent.llm import LLMResponse
from agent.models import SetBabyProfileArgs
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps, handle_message
from agent.repository import FamilyRepository
from agent.stub_llm import StubLLMProvider
from agent.tools import ToolContext, dispatch_tool

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


# --- model validation ------------------------------------------------------


def test_args_require_at_least_one_field() -> None:
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {}})


def test_args_reject_unknown_field() -> None:
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {"ssn": "x"}})


def test_args_accept_known_fields() -> None:
    SetBabyProfileArgs.model_validate(
        {
            "fields": {
                "name": "Avi",
                "consent_to_name": True,
                "gender": "male",
                "dob": "2026-04-15",
                "weight_g": 4200,
                "height_cm": 53,
            }
        }
    )


@pytest.mark.parametrize("bad", ["", "   ", "x" * 80])
def test_args_reject_invalid_name(bad: str) -> None:
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {"name": bad}})


def test_args_reject_unknown_gender() -> None:
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {"gender": "alien"}})


def test_args_reject_future_dob() -> None:
    future = (datetime.now(TZ) + timedelta(days=30)).date().isoformat()
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {"dob": future}})


def test_args_reject_ancient_dob() -> None:
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {"dob": "1995-01-01"}})


@pytest.mark.parametrize("grams", [0, 199, 30001, -5])
def test_args_reject_weight_out_of_range(grams: float) -> None:
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {"weight_g": grams}})


@pytest.mark.parametrize("cm", [0, 19, 131])
def test_args_reject_height_out_of_range(cm: float) -> None:
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {"height_cm": cm}})


def test_args_reject_non_bool_intent() -> None:
    with pytest.raises(ValidationError):
        SetBabyProfileArgs.model_validate({"fields": {"consent_to_name": "yes"}})


# --- DB layer ---------------------------------------------------------------


def _make_db(tmp_path: Path) -> FamilyRepository:
    db = Database(tmp_path / "x.db", FrozenClock(NOW))
    db.init_schema()
    family = db.get_or_create_family(-100_100_100)
    return FamilyRepository(db, family.id)


def test_get_profile_creates_row_lazily(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    profile = db.get_baby_profile("baby")
    assert profile.baby_key == "baby"
    assert profile.consented_name is None
    assert profile.name_consented_at is None
    assert profile.name_offer_outstanding is True
    # second call returns the same row, not a new one
    assert db.get_baby_profile("baby").id == profile.id


def test_upsert_rejects_unknown_columns(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    with pytest.raises(ValueError):
        db.upsert_baby_profile("baby", {"baby_key": "hijacked"})
    with pytest.raises(ValueError):
        db.upsert_baby_profile("baby", {"id": 99})


def test_upsert_updates_only_provided_columns(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    db.upsert_baby_profile("baby", {"gender": "male", "weight_g": 4200})
    profile = db.get_baby_profile("baby")
    assert profile.gender == "male"
    assert profile.weight_g == 4200
    assert profile.consented_name is None


# --- dispatcher / consent flow ---------------------------------------------


def _ctx(tmp_path: Path, now: datetime = NOW) -> ToolContext:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "x.db", FrozenClock(now))
    db.init_schema()
    family = db.get_or_create_family(-100_100_100)
    repo = FamilyRepository(db, family.id)
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    return ToolContext(
        repo=repo,
        obsidian=obsidian,
        clock=FrozenClock(now),
        tz=TZ,
        baby="baby",
        logged_by="Dad",
    )


async def test_dispatch_consent_to_name_stores_name(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    res = await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name": "Avi", "consent_to_name": True}},
        ctx,
    )
    assert res.ok
    profile = ctx.repo.get_baby_profile("baby")
    assert profile.consented_name == "Avi"
    assert profile.name_known is True
    assert profile.name_offer_outstanding is False
    assert "Avi" in (res.confirmation or "")


async def test_dispatch_consent_to_name_requires_name(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    res = await dispatch_tool(
        "set_baby_profile",
        {"fields": {"consent_to_name": True}},
        ctx,
    )
    assert not res.ok
    assert ctx.repo.get_baby_profile("baby").consented_name is None


async def test_dispatch_bare_name_without_consent_is_noop(tmp_path: Path) -> None:
    """Defence: the consent boundary is at the tool call. A bare `name`
    without `consent_to_name=true` MUST NOT persist."""
    ctx = _ctx(tmp_path)
    res = await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name": "Avi"}},
        ctx,
    )
    # The result is ok=False because no effective columns were updated; the
    # name field by itself is ignored.
    assert not res.ok
    assert ctx.repo.get_baby_profile("baby").consented_name is None


async def test_dispatch_decline_records_decline_timestamp(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    res = await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name_offer_declined": True}},
        ctx,
    )
    assert res.ok
    profile = ctx.repo.get_baby_profile("baby")
    assert profile.name_offer_declined_at is not None
    assert profile.name_offer_outstanding is False


async def test_dispatch_optional_fields_persist(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name": "Avi", "consent_to_name": True}},
        ctx,
    )
    res = await dispatch_tool(
        "set_baby_profile",
        {
            "fields": {
                "gender": "male",
                "dob": "2026-04-15",
                "weight_g": 4200,
                "height_cm": 53,
            }
        },
        ctx,
    )
    assert res.ok
    profile = ctx.repo.get_baby_profile("baby")
    assert profile.gender == "male"
    assert profile.dob is not None and profile.dob.isoformat() == "2026-04-15"
    assert profile.weight_g == 4200
    assert profile.height_cm == 53


async def test_dispatch_sql_injection_in_name_is_safe(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    payload = "Robert'); DROP TABLE baby_profiles;--"
    res = await dispatch_tool(
        "set_baby_profile",
        {"fields": {"name": payload, "consent_to_name": True}},
        ctx,
    )
    assert res.ok
    profile = ctx.repo.get_baby_profile("baby")
    assert profile.consented_name == payload
    # the table still exists
    backend = cast("Database", ctx.repo._backend)
    cur = backend._conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='baby_profiles'")
    assert cur.fetchone()[0] == 1


# --- prompt + pipeline integration -----------------------------------------


from typing import Any, cast  # noqa: E402  # pragma: no cover


class RecordingProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def complete(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        return LLMResponse(text="", tool_calls=[], stop_reason="end_turn")


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_construct(
        LLM_PROVIDER="claude",
        ANTHROPIC_API_KEY=None,
        ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
        OLLAMA_BASE_URL="http://localhost:11434/v1",
        OLLAMA_MODEL="gemma4:e4b",
        TELEGRAM_BOT_TOKEN=SecretStr("placeholder"),
        TELEGRAM_GROUP_ID=-100,
        SENDER_MAP={"22222222": "Dad"},
        BABY_NAME="baby",
        TZ="Asia/Jerusalem",
        VAULT_PATH=tmp_path / "vault",
        DB_PATH=tmp_path / "x.db",
        WORKING_MEMORY_TURNS=12,
        LOG_LEVEL="INFO",
    )


@pytest.fixture
def deps(tmp_path: Path) -> PipelineDeps:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    return PipelineDeps(
        llm=RecordingProvider(),
        db=db,
        obsidian=obsidian,
        settings=_settings(tmp_path),
        clock=clock,
        tz=TZ,
    )


def _tail(system: object) -> str:
    if isinstance(system, str):
        return system
    if isinstance(system, tuple) and len(system) == 2:
        second = system[1]
        assert isinstance(second, str)
        return second
    raise AssertionError(f"unexpected system shape: {type(system)!r}")


async def test_prompt_carries_profile_state_when_unknown(deps: PipelineDeps) -> None:
    await handle_message(chat_id=42, user_id=22222222, text="anything", deps=deps)
    assert isinstance(deps.llm, RecordingProvider)
    tail = _tail(deps.llm.calls[0]["system"])
    assert "Display name: not set" in tail


async def test_prompt_carries_profile_state_after_consent(deps: PipelineDeps) -> None:
    deps.family_repo(42).upsert_baby_profile(
        "baby",
        {"consented_name": "Avi", "name_consented_at": NOW.isoformat()},
    )
    await handle_message(chat_id=42, user_id=22222222, text="anything", deps=deps)
    assert isinstance(deps.llm, RecordingProvider)
    tail = _tail(deps.llm.calls[0]["system"])
    assert "Display name: Avi" in tail


async def test_prompt_carries_profile_state_after_decline(deps: PipelineDeps) -> None:
    deps.family_repo(42).upsert_baby_profile(
        "baby",
        {"name_offer_declined_at": NOW.isoformat()},
    )
    await handle_message(chat_id=42, user_id=22222222, text="anything", deps=deps)
    assert isinstance(deps.llm, RecordingProvider)
    tail = _tail(deps.llm.calls[0]["system"])
    assert "Display name: not set" in tail


async def test_pipeline_does_not_break_when_profile_does_not_exist(
    tmp_path: Path,
) -> None:
    """Lazy-create: even a brand-new DB should produce a profile row on first
    pipeline call, not crash."""
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    obsidian = ObsidianWriter(tmp_path / "vault", TZ)
    deps = PipelineDeps(
        llm=StubLLMProvider(clock=clock, tz=TZ),
        db=db,
        obsidian=obsidian,
        settings=_settings(tmp_path),
        clock=clock,
        tz=TZ,
    )
    reply = await handle_message(chat_id=42, user_id=22222222, text="fed 130ml", deps=deps)
    assert "130 ml" in reply
    profile = deps.family_repo(42).get_baby_profile("baby")
    assert profile.consented_name is None  # unchanged

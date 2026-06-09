"""Tests for the config-driven nudge engine.

The decision logic is pure (`decide_nudge`, `in_quiet_hours`) and tested
directly; `run_nudge_job` is exercised end-to-end against a temp DB with a
fake send callback to confirm gating, sending, and logging.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import SecretStr

from agent.clock import FrozenClock
from agent.config import NudgeConfig, NudgeRule, Settings, load_insights
from agent.db import Database
from agent.models import LogEventArgs
from agent.nudges import RuleState, decide_nudge, in_quiet_hours, run_nudge_job
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps
from agent.repository import FamilyRepository
from agent.stub_llm import StubLLMProvider

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)  # daytime


def _rule(
    name: str = "hydration",
    *,
    metric: str = "hours_since_wet_diaper",
    thr: float = 6.0,
    enabled: bool = True,
) -> NudgeRule:
    return NudgeRule(
        name=name,
        enabled=enabled,
        metric=metric,
        threshold_hours=thr,
        copy_en="No wet diaper since {since} — worth a check.",
        copy_he="לא נרשם חיתול רטוב מאז {since}.",
    )


def _cfg(**over: object) -> NudgeConfig:
    base: dict[str, object] = {
        "enabled": True,
        "quiet_start": "22:00",
        "quiet_end": "07:00",
        "max_per_day": 4,
        "min_gap_minutes": 90,
        "rules": [_rule()],
    }
    base.update(over)
    return NudgeConfig.model_validate(base)


# ---- in_quiet_hours ------------------------------------------------------


def test_in_quiet_hours_wraps_midnight() -> None:
    assert in_quiet_hours(time(23, 0), "22:00", "07:00") is True
    assert in_quiet_hours(time(3, 0), "22:00", "07:00") is True
    assert in_quiet_hours(time(14, 0), "22:00", "07:00") is False
    assert in_quiet_hours(time(7, 0), "22:00", "07:00") is False  # end exclusive


def test_in_quiet_hours_same_day_window() -> None:
    assert in_quiet_hours(time(13, 0), "12:00", "14:00") is True
    assert in_quiet_hours(time(15, 0), "12:00", "14:00") is False


def test_in_quiet_hours_equal_bounds_is_always_quiet() -> None:
    # Equal bounds fail safe: silence around the clock, never fire at 3am.
    assert in_quiet_hours(time(14, 0), "22:00", "22:00") is True
    assert in_quiet_hours(time(3, 0), "00:00", "00:00") is True


# ---- decide_nudge (pure) -------------------------------------------------


def _state(
    hours: float | None, *, last_sent: datetime | None = None, rule: NudgeRule | None = None
) -> RuleState:
    return RuleState(
        rule=rule or _rule(),
        hours_since=hours,
        since_hhmm="08:00",
        last_sent=last_sent,
    )


def test_fires_when_threshold_exceeded() -> None:
    out = decide_nudge(
        cfg=_cfg(),
        now=NOW,
        now_local=NOW,
        count_today=0,
        last_any_sent=None,
        rule_states=[_state(7.0)],
        language="en",
    )
    assert out is not None
    assert out.rule_name == "hydration"
    assert "08:00" in out.text


def test_hebrew_copy_selected() -> None:
    out = decide_nudge(
        cfg=_cfg(),
        now=NOW,
        now_local=NOW,
        count_today=0,
        last_any_sent=None,
        rule_states=[_state(7.0)],
        language="he",
    )
    assert out is not None and "חיתול" in out.text


def test_below_threshold_no_fire() -> None:
    out = decide_nudge(
        cfg=_cfg(),
        now=NOW,
        now_local=NOW,
        count_today=0,
        last_any_sent=None,
        rule_states=[_state(3.0)],
        language="en",
    )
    assert out is None


def test_quiet_hours_suppresses() -> None:
    night = datetime(2026, 5, 28, 3, 0, tzinfo=TZ)
    out = decide_nudge(
        cfg=_cfg(),
        now=night,
        now_local=night,
        count_today=0,
        last_any_sent=None,
        rule_states=[_state(7.0)],
        language="en",
    )
    assert out is None


def test_daily_ceiling_suppresses() -> None:
    out = decide_nudge(
        cfg=_cfg(max_per_day=2),
        now=NOW,
        now_local=NOW,
        count_today=2,
        last_any_sent=None,
        rule_states=[_state(7.0)],
        language="en",
    )
    assert out is None


def test_global_min_gap_suppresses() -> None:
    out = decide_nudge(
        cfg=_cfg(min_gap_minutes=90),
        now=NOW,
        now_local=NOW,
        count_today=0,
        last_any_sent=NOW - timedelta(minutes=30),
        rule_states=[_state(7.0)],
        language="en",
    )
    assert out is None


def test_per_rule_min_gap_suppresses() -> None:
    out = decide_nudge(
        cfg=_cfg(),
        now=NOW,
        now_local=NOW,
        count_today=0,
        last_any_sent=None,
        rule_states=[_state(7.0, last_sent=NOW - timedelta(minutes=30))],
        language="en",
    )
    assert out is None


def test_master_switch_off() -> None:
    out = decide_nudge(
        cfg=_cfg(enabled=False),
        now=NOW,
        now_local=NOW,
        count_today=0,
        last_any_sent=None,
        rule_states=[_state(7.0)],
        language="en",
    )
    assert out is None


def test_none_hours_skipped() -> None:
    out = decide_nudge(
        cfg=_cfg(),
        now=NOW,
        now_local=NOW,
        count_today=0,
        last_any_sent=None,
        rule_states=[_state(None)],
        language="en",
    )
    assert out is None


def test_fairness_prefers_never_fired_rule() -> None:
    # Two rules both over threshold; the recently-fired one must not starve the
    # never-fired one. min_gap satisfied for both (A fired 2h ago, global 2h ago).
    rule_a = _rule("hydration", metric="hours_since_wet_diaper")
    rule_b = _rule("feed_gap", metric="hours_since_feed")
    state_a = RuleState(
        rule=rule_a, hours_since=7.0, since_hhmm="08:00", last_sent=NOW - timedelta(hours=2)
    )
    state_b = RuleState(rule=rule_b, hours_since=7.0, since_hhmm="09:00", last_sent=None)
    out = decide_nudge(
        cfg=_cfg(),
        now=NOW,
        now_local=NOW,
        count_today=1,
        last_any_sent=NOW - timedelta(hours=2),
        rule_states=[state_a, state_b],
        language="en",
    )
    assert out is not None and out.rule_name == "feed_gap"


# ---- run_nudge_job (integration) -----------------------------------------


async def test_run_nudge_job_sends_and_records(tmp_path: Path) -> None:
    (tmp_path / "vault" / "Baby Log").mkdir(parents=True)
    clock = FrozenClock(NOW)
    db = Database(tmp_path / "x.db", clock)
    db.init_schema()
    # A wet diaper 7h ago (07:00 local) → exceeds the 6h hydration threshold.
    old = NOW - timedelta(hours=7)
    FamilyRepository(db, db.get_or_create_family(-100).id).insert_event(
        baby="baby",
        logged_by="Mom",
        args=LogEventArgs.model_validate(
            {"type": "diaper", "ts": old.isoformat(), "diaper": "wet"}, context={"now": old}
        ),
    )

    insights = load_insights().model_copy(update={"nudges": _cfg()})
    settings = _settings(tmp_path)
    deps = PipelineDeps(
        llm=StubLLMProvider(clock=clock, tz=TZ),
        db=db,
        obsidian=ObsidianWriter(tmp_path / "vault", TZ),
        settings=settings,
        clock=clock,
        tz=TZ,
        insights=insights,
    )

    sent: list[tuple[int, str]] = []

    async def _send(chat_id: int, text: str) -> None:
        sent.append((chat_id, text))

    await run_nudge_job(deps, send=_send)
    assert len(sent) == 1
    assert "07:00" in sent[0][1]  # {since} placeholder filled from the last wet diaper
    assert deps.family_repo(-100).count_nudges_since(-100, NOW - timedelta(days=1)) == 1

    # Second tick immediately: per-rule/global state now blocks a repeat.
    await run_nudge_job(deps, send=_send)
    assert len(sent) == 1


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        TELEGRAM_BOT_TOKEN=SecretStr("test-placeholder"),
        TELEGRAM_GROUP_ID=-100,
        SENDER_MAP={"1": "Mom"},
        LLM_PROVIDER="ollama",
        VAULT_PATH=tmp_path / "vault",
        DB_PATH=tmp_path / "x.db",
    )

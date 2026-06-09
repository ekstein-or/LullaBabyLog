"""Config-driven gentle nudges.

A nudge is a FACTUAL reminder of logged data against an operator-set
threshold — "haven't seen a wet diaper logged since 09:10" — never a
judgement or a pattern claim, and never medical advice. The whole feature is
off until the operator opts in (``[nudges] enabled`` in
``config/insights.toml``); each rule is independently gated too.

Guardrails (all tunable in TOML, enforced here): no nudge inside quiet hours,
a hard ceiling per local day, a minimum gap between any two nudges, and a
per-rule gap so a persisting condition isn't re-flagged every cycle. The
decision is a pure function (:func:`decide_nudge`) so it is unit-testable
without a JobQueue; the job body never raises into the polling loop.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

from agent.config import NudgeConfig, NudgeRule
from agent.lang import looks_hebrew
from agent.pipeline import PipelineDeps
from agent.repository import FamilyRepository

logger = logging.getLogger(__name__)
conv_logger = logging.getLogger("agent.conversation")

SendFn = Callable[[int, str], Awaitable[None]]


@dataclass(frozen=True)
class RuleState:
    """A rule plus the live facts needed to decide whether it fires."""

    rule: NudgeRule
    hours_since: float | None
    since_hhmm: str | None
    last_sent: datetime | None


@dataclass(frozen=True)
class NudgeOutcome:
    rule_name: str
    text: str


def _parse_hhmm(value: str) -> time:
    hh, mm = value.split(":")
    return time(hour=int(hh), minute=int(mm))


def in_quiet_hours(now_t: time, quiet_start: str, quiet_end: str) -> bool:
    """True when ``now_t`` is within [start, end), handling midnight wrap.

    Equal bounds mean "quiet around the clock" (fail safe: a mistyped or
    deliberately-equal window silences nudges rather than letting them fire at
    3am, which is the opposite of any operator's intent).
    """
    start = _parse_hhmm(quiet_start)
    end = _parse_hhmm(quiet_end)
    if start == end:
        return True
    if start < end:
        return start <= now_t < end
    return now_t >= start or now_t < end


def decide_nudge(
    *,
    cfg: NudgeConfig,
    now: datetime,
    now_local: datetime,
    count_today: int,
    last_any_sent: datetime | None,
    rule_states: list[RuleState],
    language: str,
) -> NudgeOutcome | None:
    """Pure decision: the first rule that should fire, or None.

    Order of suppression: master switch, quiet hours, daily ceiling, global
    min-gap, then per-rule threshold + per-rule min-gap.
    """
    if not cfg.enabled:
        return None
    if in_quiet_hours(now_local.time(), cfg.quiet_start, cfg.quiet_end):
        return None
    if count_today >= cfg.max_per_day:
        return None
    min_gap = timedelta(minutes=cfg.min_gap_minutes)
    if last_any_sent is not None and (now - last_any_sent) < min_gap:
        return None
    eligible = [
        s
        for s in rule_states
        if s.rule.enabled
        and s.hours_since is not None
        and s.hours_since >= s.rule.threshold_hours
        and (s.last_sent is None or (now - s.last_sent) >= min_gap)
    ]
    if not eligible:
        return None
    # Fairness: pick the least-recently-fired eligible rule (never-fired first)
    # so a persistently-true first rule can't starve the others.
    eligible.sort(key=lambda s: (s.last_sent is not None, s.last_sent or now))
    chosen = eligible[0]
    copy = chosen.rule.copy_he if language == "he" else chosen.rule.copy_en
    return NudgeOutcome(rule_name=chosen.rule.name, text=copy.format(since=chosen.since_hhmm or ""))


def _hours_since(now: datetime, when: datetime | None) -> float | None:
    if when is None:
        return None
    return (now - when).total_seconds() / 3600.0


def _build_rule_states(
    deps: PipelineDeps, repo: FamilyRepository, chat_id: int, now: datetime
) -> list[RuleState]:
    baby = deps.settings.BABY_NAME
    states: list[RuleState] = []
    for rule in deps.insights.nudges.active_rules:
        if rule.metric == "hours_since_wet_diaper":
            event = repo.find_last_wet_diaper(baby)
        else:  # hours_since_feed
            event = repo.find_last_event(baby, "feed")
        when = event.ts if event is not None else None
        since_hhmm = when.astimezone(deps.tz).strftime("%H:%M") if when else None
        states.append(
            RuleState(
                rule=rule,
                hours_since=_hours_since(now, when),
                since_hhmm=since_hhmm,
                last_sent=repo.last_nudge_at(chat_id, rule.name),
            )
        )
    return states


def _peek_language(repo: FamilyRepository, chat_id: int) -> str:
    raw = repo.load_working_memory(chat_id, n_turns=1)
    if not raw:
        return "en"
    return "he" if looks_hebrew(raw[-1][1]) else "en"


async def run_nudge_job(deps: PipelineDeps, *, send: SendFn) -> None:
    """One evaluation tick. Designed never to raise into the JobQueue."""
    try:
        chat_id = deps.settings.TELEGRAM_GROUP_ID
        cfg = deps.insights.nudges
        if chat_id is None or not cfg.enabled or not cfg.active_rules:
            return
        repo = deps.family_repo(chat_id)
        now = deps.clock.now()
        now_local = now.astimezone(deps.tz)
        day_start = datetime(now_local.year, now_local.month, now_local.day, tzinfo=deps.tz)
        outcome = decide_nudge(
            cfg=cfg,
            now=now,
            now_local=now_local,
            count_today=repo.count_nudges_since(chat_id, day_start),
            last_any_sent=repo.last_nudge_at(chat_id),
            rule_states=_build_rule_states(deps, repo, chat_id, now),
            language=_peek_language(repo, chat_id),
        )
        if outcome is None:
            return
        conv_logger.info(
            "chat=%s source=nudge:%s out: %s", chat_id, outcome.rule_name, outcome.text
        )
        try:
            await send(chat_id, outcome.text)
        except TelegramError:
            logger.exception("nudge %s telegram send failed", outcome.rule_name)
            return
        repo.record_nudge(chat_id, outcome.rule_name, now)
        logger.info("nudge %s sent", outcome.rule_name)
    except Exception:
        # A broken nudge evaluator must never crash the polling loop.
        logger.exception("nudge job crashed")


def _make_sender(ctx: ContextTypes.DEFAULT_TYPE) -> SendFn:
    bot = ctx.bot

    async def _send(chat_id: int, text: str) -> None:
        await bot.send_message(chat_id=chat_id, text=text)

    return _send


def _make_tick(deps: PipelineDeps) -> Callable[[Any], Coroutine[Any, Any, None]]:
    async def _tick(ctx: Any) -> None:
        await run_nudge_job(deps, send=_make_sender(ctx))

    return _tick


def register_nudge_job(app: Application[Any, Any, Any, Any, Any, Any], deps: PipelineDeps) -> None:
    """Wire the repeating nudge-evaluation job into PTB's JobQueue."""
    cfg = deps.insights.nudges
    if not cfg.enabled or not cfg.active_rules:
        logger.info("nudges disabled or no active rules; no job scheduled")
        return
    if app.job_queue is None:
        logger.warning("Application.job_queue is None; install python-telegram-bot[job-queue]")
        return
    interval = cfg.check_interval_minutes * 60
    app.job_queue.run_repeating(_make_tick(deps), interval=interval, first=interval, name="nudges")
    logger.info("scheduled nudge job every %d min", cfg.check_interval_minutes)


__all__ = [
    "NudgeOutcome",
    "RuleState",
    "decide_nudge",
    "in_quiet_hours",
    "register_nudge_job",
    "run_nudge_job",
]

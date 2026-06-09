"""Process entry point: configure logging, build deps, start long polling.

Drop pending updates on startup so a restart doesn't replay queued messages
(PRD §7 / §8). A ``SecretFilter`` scrubs token/key substrings from log records
as a defense in depth on top of using ``SecretStr`` in :mod:`agent.config`.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from agent.clock import SystemClock
from agent.config import Settings, load_insights, load_runtime, load_settings, load_voice
from agent.db import Database
from agent.identity import seed_caregivers_from_sender_map
from agent.llm import build_provider
from agent.nudges import register_nudge_job
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps
from agent.scheduler import register_proactive_jobs
from agent.telegram_bot import build_application
from agent.transcribe import build_transcriber

logger = logging.getLogger("agent.main")


class SecretFilter(logging.Filter):
    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover  formatting bugs upstream
            return True
        for secret in self._secrets:
            if secret in message:
                record.msg = message.replace(secret, "[REDACTED]")
                record.args = None
        return True


def _configure_logging(settings: Settings) -> None:
    level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    secrets = [
        settings.TELEGRAM_BOT_TOKEN.get_secret_value(),
    ]
    if settings.ANTHROPIC_API_KEY is not None:
        secrets.append(settings.ANTHROPIC_API_KEY.get_secret_value())
    secret_filter = SecretFilter(secrets)
    for handler in logging.getLogger().handlers:
        handler.addFilter(secret_filter)


def build_deps(settings: Settings) -> PipelineDeps:
    voice = load_voice()
    runtime = load_runtime()
    insights = load_insights()
    tz = settings.tz_info()
    clock = SystemClock(tz)
    if settings.DEPLOYMENT_MODE == "self_host":
        settings.VAULT_PATH.mkdir(parents=True, exist_ok=True)
        (settings.VAULT_PATH / runtime.baby_log_subdir).mkdir(parents=True, exist_ok=True)
    db = Database(settings.DB_PATH, clock)
    db.init_schema(
        default_group_id=settings.TELEGRAM_GROUP_ID,
        default_tz=settings.TZ,
        family_name=runtime.family.family_name,
    )
    # Seed caregivers from a legacy SENDER_MAP on first run (idempotent).
    seed_caregivers_from_sender_map(db, settings, runtime.family)
    # Obsidian is the self-host vault mirror; hosted mode drops it (§15). Phase 1
    # ships self_host, so the writer is ON by default.
    obsidian: ObsidianWriter | None = (
        ObsidianWriter(
            settings.VAULT_PATH,
            tz,
            emoji=dict(voice.emoji.event),
            baby_log_subdir=runtime.baby_log_subdir,
        )
        if settings.DEPLOYMENT_MODE == "self_host"
        else None
    )
    llm = build_provider(
        provider=settings.LLM_PROVIDER,
        api_key=settings.ANTHROPIC_API_KEY,
        model=settings.ANTHROPIC_MODEL,
        ollama_url=settings.OLLAMA_BASE_URL,
        ollama_model=settings.OLLAMA_MODEL,
        prompt_cache=voice.prompt_cache,
    )
    return PipelineDeps(
        llm=llm,
        db=db,
        obsidian=obsidian,
        settings=settings,
        clock=clock,
        tz=tz,
        voice=voice,
        runtime=runtime,
        insights=insights,
        transcriber=build_transcriber(runtime.transcription),
    )


def main() -> int:
    settings = load_settings()
    _configure_logging(settings)
    deps = build_deps(settings)
    app = build_application(deps)
    register_proactive_jobs(app, deps)
    register_nudge_job(app, deps)
    logger.info("starting long-polling (drop_pending_updates=True)")
    # bootstrap_retries=-1: retry the initial connection forever, so the bot
    # started during an ISP/DNS outage waits and connects when the network
    # returns instead of aborting. (A bad token raises immediately — not a
    # network error — so this never masks a misconfiguration.)
    app.run_polling(drop_pending_updates=True, bootstrap_retries=-1)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__: list[Any] = ["SecretFilter", "build_deps", "main"]

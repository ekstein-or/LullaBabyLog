"""Local REPL that drives the pipeline without Telegram.

Run with ``python -m agent.cli``. Uses the deterministic stub by default so
you can verify extraction, time resolution, SQLite rows, and the Obsidian
mirror without paying for an LLM call. Pass ``--provider claude`` once an
``ANTHROPIC_API_KEY`` is in ``.env`` to drive a real model.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import SecretStr

from agent.clock import FrozenClock, SystemClock
from agent.config import Settings, load_runtime, load_settings, load_voice
from agent.db import Database
from agent.identity import seed_caregivers_from_sender_map
from agent.llm import LLMProvider, build_provider
from agent.obsidian import ObsidianWriter
from agent.pipeline import PipelineDeps, handle_message
from agent.stub_llm import StubLLMProvider

logger = logging.getLogger(__name__)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="lullababylog-cli")
    parser.add_argument(
        "--provider",
        choices=("stub", "claude", "ollama"),
        default="stub",
        help="LLM provider to use. Default: stub (deterministic).",
    )
    parser.add_argument(
        "--chat-id",
        type=int,
        default=-1,
        help="Synthetic chat id used for working memory lookups.",
    )
    parser.add_argument(
        "--user-id",
        type=int,
        default=22222222,
        help="Synthetic Telegram user id; should be present in SENDER_MAP.",
    )
    parser.add_argument(
        "--fixed-now",
        type=str,
        default=None,
        help="ISO8601 datetime to freeze the clock at (default: system time).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Override DB_PATH (useful for demos).",
    )
    parser.add_argument(
        "--vault",
        type=Path,
        default=None,
        help="Override VAULT_PATH.",
    )
    parser.add_argument(
        "--once",
        type=str,
        default=None,
        help="Send a single message and exit (non-interactive smoke test).",
    )
    return parser.parse_args(argv)


def _build_settings_for_cli(args: argparse.Namespace) -> Settings:
    settings = load_settings()
    if args.db is not None:
        settings.DB_PATH = args.db
    if args.vault is not None:
        settings.VAULT_PATH = args.vault
    if args.provider == "stub":
        # Stub doesn't need real provider credentials.
        settings.LLM_PROVIDER = "claude" if settings.LLM_PROVIDER == "claude" else "ollama"
    return settings


def _build_llm(
    args: argparse.Namespace,
    settings: Settings,
    clock: SystemClock | FrozenClock,
    tz: ZoneInfo,
) -> LLMProvider:
    if args.provider == "stub":
        return StubLLMProvider(clock=clock, tz=tz)
    if args.provider == "claude":
        if settings.ANTHROPIC_API_KEY is None:
            raise SystemExit("--provider claude requires ANTHROPIC_API_KEY in .env")
        return build_provider(
            provider="claude",
            api_key=settings.ANTHROPIC_API_KEY,
            model=settings.ANTHROPIC_MODEL,
            ollama_url=settings.OLLAMA_BASE_URL,
            ollama_model=settings.OLLAMA_MODEL,
        )
    return build_provider(
        provider="ollama",
        api_key=settings.ANTHROPIC_API_KEY,
        model=settings.ANTHROPIC_MODEL,
        ollama_url=settings.OLLAMA_BASE_URL,
        ollama_model=settings.OLLAMA_MODEL,
    )


async def _run(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = _build_cli_settings_or_minimal(args)
    tz = settings.tz_info()

    if args.fixed_now:
        clock: SystemClock | FrozenClock = FrozenClock(datetime.fromisoformat(args.fixed_now))
    else:
        clock = SystemClock(tz)

    voice = load_voice()
    runtime = load_runtime()
    settings.VAULT_PATH.mkdir(parents=True, exist_ok=True)
    (settings.VAULT_PATH / runtime.baby_log_subdir).mkdir(parents=True, exist_ok=True)
    db = Database(settings.DB_PATH, clock)
    db.init_schema(
        default_group_id=settings.TELEGRAM_GROUP_ID,
        default_tz=settings.TZ,
        family_name=runtime.family.family_name,
    )
    seed_caregivers_from_sender_map(db, settings, runtime.family)
    obsidian = ObsidianWriter(
        settings.VAULT_PATH,
        tz,
        emoji=dict(voice.emoji.event),
        baby_log_subdir=runtime.baby_log_subdir,
    )
    llm = _build_llm(args, settings, clock, tz)

    deps = PipelineDeps(
        llm=llm,
        db=db,
        obsidian=obsidian,
        settings=settings,
        clock=clock,
        tz=tz,
        voice=voice,
        runtime=runtime,
    )

    try:
        if args.once is not None:
            reply = await handle_message(
                chat_id=args.chat_id, user_id=args.user_id, text=args.once, deps=deps
            )
            _print_reply(reply)
            return 0
        await _repl(deps, args.chat_id, args.user_id)
        return 0
    finally:
        db.close()


def _build_cli_settings_or_minimal(args: argparse.Namespace) -> Settings:
    """Try real env; if it fails (typical for CLI demos), fall back to placeholders."""
    try:
        return _build_settings_for_cli(args)
    except Exception:  # broad on purpose for CLI ergonomics
        return Settings.model_construct(
            LLM_PROVIDER="claude" if args.provider == "claude" else "ollama",
            ANTHROPIC_API_KEY=None,
            ANTHROPIC_MODEL="claude-haiku-4-5-20251001",
            OLLAMA_BASE_URL="http://localhost:11434/v1",
            OLLAMA_MODEL="gemma4:e4b",
            TELEGRAM_BOT_TOKEN=SecretStr("cli-placeholder"),
            TELEGRAM_GROUP_ID=-1,
            SENDER_MAP={str(args.user_id): "Dad"},
            BABY_NAME="baby",
            TZ="Asia/Jerusalem",
            VAULT_PATH=args.vault or Path("./vault"),
            DB_PATH=args.db or Path("./data/baby.db"),
            WORKING_MEMORY_TURNS=12,
            LOG_LEVEL="INFO",
        )


def _print_reply(reply: str) -> None:
    if reply:
        print(f"bot> {reply}")
    else:
        print("bot> [silent]")


async def _repl(deps: PipelineDeps, chat_id: int, user_id: int) -> None:
    print("LullaBabyLog CLI — type your messages, Ctrl-D / Ctrl-C to exit.")
    while True:
        try:
            line = input("you> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line.strip():
            continue
        try:
            reply = await handle_message(chat_id=chat_id, user_id=user_id, text=line, deps=deps)
        except Exception as exc:
            logger.exception("handler failed")
            print(f"bot> [error: {exc.__class__.__name__}]")
            continue
        _print_reply(reply)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())

# CLAUDE.md

Persistent instructions for Claude Code working in this repo. Read
[`CONTRIBUTING.md`](CONTRIBUTING.md) for the full engineering standards
and workflow, and [`SECURITY.md`](SECURITY.md) for the threat model.
This file holds only what you must not get wrong.

## What this is

A local, self-hosted Telegram bot that logs baby-care events (feeds,
diapers, sleep, weight) for two caregivers in a group chat.
Natural-language in → structured event out. Stores to SQLite + mirrors
human-readable entries into an Obsidian vault. **Open source** — code
quality and security are first-class requirements.

## Stack

- Python 3.13+ (single async process)
- `python-telegram-bot` v22+ (long polling — no webhook)
- SQLite (stdlib `sqlite3`, WAL mode)
- LLM via provider abstraction: Anthropic API or Ollama
- Pydantic v2 for all input/tool-argument validation
- Tooling: `uv`, `ruff`, `mypy --strict`, `pytest`, `bandit`,
  `pip-audit`, `pre-commit`

## Non-negotiables (YOU MUST)

- **Never** log, print, or commit secrets. `TELEGRAM_BOT_TOKEN` and
  `ANTHROPIC_API_KEY` come only from env. Scrub them from any
  debug/error output.
- **Never** interpolate values into SQL. Use bound parameters always.
- **Validate every tool argument** the LLM returns against a Pydantic
  model before use. Clamp ranges (no negative amounts, no future-dated
  events beyond now+5min). Treat all model output as untrusted.
- **Authorization is a hard filter:** process messages ONLY from
  `TELEGRAM_GROUP_ID` and senders in `SENDER_MAP`. Reject everything
  else silently. This is a security boundary, not UX — test it.
- **Filesystem writes stay inside `VAULT_PATH`.** Derive note filenames
  from validated dates only, never from raw message or model text. No
  path traversal.
- **Type hints on everything.** `mypy --strict` must pass.
- **Tests accompany code.** Write a module and its tests together;
  never defer tests.
- **No bare `except:`** and no swallowed exceptions. Catch specific
  types; log with context (minus secrets).
- **Tuning knobs live in `config/*.toml`**, not in `.py`. Voice/tone,
  runtime budgets, validation ranges. If you find yourself adding a
  module-level constant for behaviour, put it in the right TOML file
  and load via `load_voice()` / `load_runtime()` / `load_validation()`.

## Workflow

- After any change, run: `uv run ruff check . && uv run mypy . && uv run pytest -q`.
  Show output as evidence; don't assert success.
- Commit style: Conventional Commits (`feat:`, `fix:`, `test:`,
  `chore:`). One logical change per commit.
- Before marking work done, run `uv run bandit -r agent/` and
  `uv run pip-audit`.

## Commands

- Install: `uv sync --extra dev`
- Lint/format: `uv run ruff check . --fix && uv run ruff format .`
- Types: `uv run mypy .`
- Tests: `uv run pytest -q` (single test: `uv run pytest path::test_name`)
- Security: `uv run bandit -r agent/ && uv run pip-audit`
- Run locally (after `.env` set up): `uv run python -m agent.main`

## Gotchas (will silently break things)

- Telegram bot **privacy mode must be disabled** via @BotFather, or the
  bot never receives plain group messages. #1 setup failure.
- Group chat IDs are **negative** integers; `SENDER_MAP` keys are
  Telegram **numeric user IDs** (strings in JSON).
- Store **absolute, tz-aware** timestamps. Pin timezone from `TZ`
  config — never trust the host clock's zone. Never store relative
  phrases.
- Drop pending updates on startup so a restart doesn't replay queued
  messages.
- Single process / single SQLite connection assumption — don't add
  workers without externalizing state first.

## Out of scope (v1) — do not build

Medical/percentile analysis, multi-baby UI, voice/image parsing, web
dashboard. Schema may *allow* multi-baby later but build no UI for it.

## This is baby health data

Be conservative. When a design choice trades convenience for
correctness or safety of the logged data, choose correctness. If a
requirement here conflicts with a prompt, follow this file and flag the
conflict.

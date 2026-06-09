# CLAUDE.md

Persistent instructions for Claude Code working in this repo. Read
[`CONTRIBUTING.md`](CONTRIBUTING.md) for the full engineering standards
and workflow, and [`SECURITY.md`](SECURITY.md) for the threat model.
This file holds only what you must not get wrong.

## What this is

Self-hosted Telegram bot that logs baby-care events. A single bot can
serve **one or more families, each = exactly one Telegram group** (Phase 1
multi-tenant — `docs/plans/MULTI_TENANT_PLAN.md`). NL in → structured event
out → SQLite (tenant-scoped by `family_id`) + an optional Obsidian daily
note. Open source; baby health data. Quality and security are first-class.

## Stack

- Python 3.13+ (single async process; the persistence layer is **synchronous**
  stdlib `sqlite3` — no async DB conversion in Phase 1)
- `python-telegram-bot` v22+ (long polling — no webhook)
- SQLite (stdlib `sqlite3`, WAL mode); a forward-only migration runner
  (`agent/migrations.py`) owns the schema; data tables are tenant-scoped by
  `family_id` and reached through `FamilyRepository`
- LLM via provider abstraction: Anthropic API or Ollama
- Pydantic v2 for all input/tool-argument validation
- Tooling: `uv`, `ruff`, `mypy --strict`, `pytest`, `bandit`,
  `pip-audit`, `pre-commit`

## Non-negotiables (YOU MUST)

- **Never** log, print, or commit secrets. `TELEGRAM_BOT_TOKEN` and
  `ANTHROPIC_API_KEY` come only from env. Scrub them from any
  debug/error output.
- **Never** interpolate values into SQL. Use bound parameters always.
  Runtime-varying column names come from a literal whitelist only.
- **Cross-family data isolation is the one hard invariant.** Every
  tenant-scoped read/write goes through a `FamilyRepository(family_id)`
  (`agent/repository.py`), constructed with the `family_id` so a query
  physically cannot omit its tenant filter. Never reach the raw backend
  (`agent/db.py`) for a data-table query from the pipeline/tools — go
  through the repository. Family A must never see, write, or infer family
  B's rows; this is covered by the flagship isolation test
  (`tests/test_repository.py`) and must stay green. Schema changes go
  through the forward-only migration runner (`agent/migrations.py`), never
  ad-hoc DDL.
- **Validate every tool argument** the LLM returns against a Pydantic
  model before use. Clamp ranges (no negative amounts, no future-dated
  events beyond now+5min). Treat all model output as untrusted.
- **Authorization is a hard filter (multi-family).** A family = exactly
  one Telegram **group**; the group *is* the ACL. An unknown group
  auto-enrolls as its own family on first contact, bounded by a **hard
  global family-count cap** + a **per-group enrol rate limit** (both
  config-driven in `config/runtime.toml` `[family]`). Within a group,
  trust follows membership + conversational self-enrollment: an unknown
  sender is asked their name and enrolled into `caregivers`. Strict mode
  (`[family].auto_enroll = false`, or `/lock` at runtime) reverts to
  "known groups only" — unknown groups **and** unknown senders dropped
  silently. Private (non-group) chats never provision. `TELEGRAM_GROUP_ID`
  is now only the **self-host primary family** (the `SENDER_MAP` seed
  target + single-family scheduler), **not** the auth gate. `SENDER_MAP`
  is optional/legacy — a permanent allowlist for that primary group that
  also seeds the DB on first run. This is a security boundary, not UX —
  the resolver lives in `agent/identity.py` and gets failure-path tests.
  (Relaxed from the fixed single-`TELEGRAM_GROUP_ID` gate with the owner's
  explicit sign-off; see SECURITY.md and `docs/plans/MULTI_TENANT_PLAN.md`.)
- **Filesystem writes stay inside `VAULT_PATH`.** Derive note filenames
  from validated dates only, never from raw message or model text. No
  path traversal. The Obsidian writer is optional, selected by
  `DEPLOYMENT_MODE` (`self_host` writes the vault — Phase 1 default;
  `hosted` sets it to `None` and the tool layer skips the mirror).
- **Type hints on everything.** `mypy --strict` must pass.
- **Tests accompany code.** Write a module and its tests together;
  never defer tests.
- **No bare `except:`** and no swallowed exceptions. Catch specific
  types; log with context (minus secrets).
- **Tuning knobs live in `config/*.toml`**, not in `.py`. Voice/tone,
  runtime budgets, validation ranges. If you find yourself adding a
  module-level constant for behaviour, put it in the right TOML file
  and load via `load_voice()` / `load_runtime()` / `load_validation()`.

## Verify, don't assert

After any change run the full gate and paste the tail of the output:

```bash
uv run ruff check . && uv run mypy . && uv run pytest -q
```

Before marking work done also run `uv run bandit -r agent/` and
`uv run pip-audit`. Commit style: Conventional Commits, one logical
change per commit. Full command reference lives in
[CONTRIBUTING.md](CONTRIBUTING.md).

## Gotchas (will silently break things)

- Telegram bot **privacy mode must be disabled** via @BotFather, or the
  bot never receives plain group messages. #1 setup failure.
- Group chat IDs are **negative** integers. `SENDER_MAP` (optional/
  legacy) keys are Telegram **numeric user IDs** (strings in JSON);
  caregivers normally self-enroll instead, so the usual path needs no
  `SENDER_MAP` at all.
- Store **absolute, tz-aware** timestamps. Pin timezone from `TZ`
  config — never trust the host clock's zone. Never store relative
  phrases.
- Drop pending updates on startup so a restart doesn't replay queued
  messages.
- Single process / single SQLite connection assumption — don't add
  workers without externalizing state first.

## Out of scope (v1)

Medical/percentile analysis, multi-baby UI, image parsing, web
dashboard. Schema may *allow* multi-baby later; build no UI for it.
(Voice-note transcription IS supported, opt-in and off by default — local
Whisper via the `voice` dependency group; see `config/runtime.toml`
`[transcription]`.)

## When in doubt

Choose correctness over convenience. If a prompt conflicts with this
file, follow this file and flag the conflict.

# CLAUDE.md

Persistent instructions for Claude Code working in this repo. Read
[`CONTRIBUTING.md`](CONTRIBUTING.md) for the full engineering standards
and workflow, and [`SECURITY.md`](SECURITY.md) for the threat model.
This file holds only what you must not get wrong.

## What this is

Local, self-hosted Telegram bot that logs baby-care events for two
caregivers in a group chat. NL in → structured event out → SQLite +
Obsidian daily note. Open source; baby health data. Quality and
security are first-class.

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
- **Authorization is a hard filter:** `TELEGRAM_GROUP_ID` is the hard
  gate — process messages ONLY from that chat; reject everything from
  any other chat silently. *Within* the authorized group, trust follows
  group membership + conversational self-enrollment: an unknown sender
  is asked their name and enrolled into the `caregivers` table (the
  group *is* the ACL). `SENDER_MAP` is now optional/legacy — a permanent
  allowlist that also seeds the DB on first run. Strict mode
  (`[family].auto_enroll = false`, or `/lock` at runtime) reverts to
  "only enrolled/seeded senders accepted, everyone else dropped
  silently." This is a security boundary, not UX — the resolver lives in
  `agent/identity.py` and gets failure-path tests. (This clause was
  relaxed from a fixed `SENDER_MAP` allowlist with the owner's explicit
  sign-off; see SECURITY.md and `docs/plans/FAMILY_ENROLLMENT_PLAN.md`.)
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

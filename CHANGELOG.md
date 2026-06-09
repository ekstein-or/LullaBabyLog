# Changelog

All notable changes to LullaBabyLog are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While we are pre-1.0, breaking changes bump the minor version.

## [Unreleased]

### Added
- **Multi-family (Phase 1 multi-tenant on SQLite)** — one bot can now serve many
  Telegram groups, each its own family, fully isolated. An unknown group
  auto-enrolls on first contact, bounded by a hard global family-count cap
  (`[family].max_families`) and a per-group enrol rate limit
  (`[family].enroll_rate_per_hour`); `/lock` or `[family].auto_enroll = false`
  reverts to strict "known groups only" (unknown groups/senders dropped
  silently). The one new safety invariant is **cross-family data isolation**: all
  tenant-scoped persistence flows through a `FamilyRepository(family_id)`
  (`agent/repository.py`) over a `StorageBackend`, so a query can't omit its
  tenant filter (flagship test: `tests/test_repository.py`). The six data tables
  gain `family_id`; the schema is now owned by a **forward-only migration runner**
  (`agent/migrations.py`) that also backfills the existing single family. New
  `DEPLOYMENT_MODE` (`self_host` default writes the Obsidian vault; `hosted`
  drops it) and a telemetry export **allowlist** (`agent/telemetry.py`). The
  persistence layer stays synchronous; per-family behaviour is unchanged.
  `TELEGRAM_GROUP_ID`/`SENDER_MAP` are now the optional self-host *primary*-family
  seed, no longer the authorization gate. See
  `docs/plans/MULTI_TENANT_PLAN.md` §18 Phase 1.

- **Voice notes (opt-in, off by default)** — Telegram voice messages are
  transcribed **locally** (Whisper via `faster-whisper`, in the optional `voice`
  dependency group) and run through the existing pipeline. Per-language models: a
  multilingual model for English and the Hebrew-finetuned
  `ivrit-ai/whisper-large-v3-turbo-ct2` (CTranslate2), with `auto` detect-then-route.
  Authorizes before download, bounds duration/size, transcribes off the event
  loop, deletes audio immediately, and echoes the transcript so mis-hears are
  fixable. New `agent/transcribe.py`, `[transcription]` config in `runtime.toml`,
  and `[voice_input]` copy in `voice.toml`.
  - Two selectable engines (`[transcription] engine`): `faster_whisper`
    (CTranslate2) and `whisper_cpp` (shells to `whisper-cli`, **no onnxruntime** —
    runs where faster-whisper can't, e.g. Intel macOS on Python 3.13). Both use
    the ivrit-ai Hebrew model. Manual smoke: `tests/live_smoke_voice.py`.

- **Insights engine** (`agent/insights.py`) — deterministic, config-driven
  derivations over the existing log: age-based wake windows, sleep state,
  next-nap/next-feed predictions (suggestive, cluster-feed-guarded),
  hydration status (wet-diaper count today + rolling 24h), and a
  dual-caregiver handoff snapshot. All policy lives in the new
  `config/insights.toml`; numbers come from the engine, never the model.
- **New `query_log` metrics** the bot can answer on demand: `handoff`
  ("where are we?"), `time_awake`, `next_nap`, `next_feed`, and
  `hydration`. Health-adjacent answers carry a language-matched,
  non-diagnostic verification disclaimer.
- **Gentle data-driven nudges** (`agent/nudges.py`, off by default) — factual
  reminders against operator-set thresholds (e.g. hours since the last wet
  diaper / feed), with quiet hours, per-day ceiling, and min-gap guardrails,
  all tunable in `config/insights.toml`. Never a judgement or medical advice.
- **`/checkup [N|week|month]`** — a pediatrician-ready summary (feeds, volumes,
  wet/dirty counts, sleep, weight trend) for the last N days; replies in chat
  and saves a note to the vault.
- **Hydration safety read** — a low wet-diaper count surfaces escalated, still
  non-diagnostic verification copy; a logging gap (no diapers logged) reports
  "insufficient data" rather than a false alarm.

### Changed
- `voice.toml` → version `2.6`: the in-chat persona is now named **Lulla**
  (**לולה** in Hebrew) — a gentle "she" who speaks about herself in the
  feminine in Hebrew (`שומרת`/`שקטה`). Added "what's your name?" few-shots
  (EN + HE) and made the name question an allowed (non-silent) exception.
- `voice.toml` → version `2.5`: phrasing-variation guidance, two new `never_do`
  rules (never apologize; never invent/recall numbers), new few-shot examples
  for the insight intents, and `<rules>` for the new query metrics + disclaimer.
- `/help` advertises the new insight queries and `/checkup`.

### Fixed
- Bot no longer replies with the literal two characters `""` to
  chatter. The system prompt previously instructed Claude to "reply
  with the EMPTY string", which the model rendered as text. Reworded
  the silence rule to "produce NO output. Zero characters." and
  promoted the greeting/capability carve-outs to their own
  "ALWAYS reply per <discoverability>" rule so the discoverability
  branch isn't read as a trailing exception. `voice.toml` version
  bumped to `1.1`.

### Changed
- Documentation consolidation: merged `DEVELOPMENT.md` into
  `CONTRIBUTING.md`, dropped `PRD.md`, slimmed `CLAUDE.md` to the
  always-loaded essentials.

## [0.1.0] — Unreleased

Initial public release.

### Added
- Telegram bot (long polling) that logs baby-care events from a
  configured group chat.
- Three LLM tools — `log_event`, `query_log`, `edit_last` — with
  Pydantic validation on every argument.
- SQLite storage (WAL mode) and Obsidian daily-note mirror with
  atomic writes.
- LLM provider abstraction (Anthropic Claude or local Ollama).
- Consented baby profile with onboarding flow.
- Discoverability commands: `/start`, `/help`, and a context-aware
  greeting.
- Quiet concierge voice with a length budget and language match.
- Externalized tuning via `config/voice.toml`, `config/runtime.toml`,
  and `config/validation.toml`.
- Hard authorization filter on `TELEGRAM_GROUP_ID` and `SENDER_MAP`.
- Per-chat asyncio lock to serialize writes.
- `SecretStr` wrapping for tokens plus a logging filter that scrubs
  secret substrings.

[Unreleased]: https://github.com/ekstein-or/LullaBabyLog/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/ekstein-or/LullaBabyLog/releases/tag/v0.1.0

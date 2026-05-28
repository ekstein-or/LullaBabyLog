# Changelog

All notable changes to LullaBot are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While we are pre-1.0, breaking changes bump the minor version.

## [Unreleased]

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

[Unreleased]: https://github.com/your-fork/LullaBot/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/your-fork/LullaBot/releases/tag/v0.1.0

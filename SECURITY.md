# Security policy

## Reporting a vulnerability

**Please do not open a public GitHub issue for security reports.**

Email the maintainer privately and we will respond within 7 days with an
acknowledgement and a triage plan. If you do not get a response, please
follow up — your report did not get lost on purpose.

Include:
- a description of the issue and its impact
- a minimal reproduction (a `pytest` test against this repo is ideal)
- any suggested mitigation

Coordinated disclosure: please give us 30 days to release a fix before
publishing details. We will credit you in the changelog if you'd like.

## Threat model in brief

LullaBot is a single-process local Telegram bot. The surfaces that matter
are documented in [DEVELOPMENT.md §4](DEVELOPMENT.md). The headline
guarantees:

- Only messages from `TELEGRAM_GROUP_ID` whose sender is in `SENDER_MAP`
  are processed; everything else is dropped silently.
- LLM tool arguments are validated through Pydantic models with range
  and enum checks (and a +5-minute future-ts clamp) before any DB or
  filesystem write.
- All SQL is parameterized; column names that change at runtime come
  from a literal whitelist, never from user/LLM input.
- Obsidian note paths derive only from a validated `date` object,
  resolved within a confined Baby Log root. Writes are atomic.
- Concurrent messages in the same chat are serialized with a per-chat
  asyncio lock so SQLite and Obsidian cannot drift.
- The `TELEGRAM_BOT_TOKEN` and `ANTHROPIC_API_KEY` are wrapped in
  `pydantic.SecretStr` and a logging filter scrubs both substrings
  from every log record as defense in depth.

Out of scope for this threat model:

- A compromised maintainer's machine: if your `.env` or your vault is
  copied off your disk, this tool can't protect you.
- A malicious LLM provider returning crafted tool calls: the Pydantic
  validation layer is the line of defense; if you find a payload that
  bypasses it, please report it under this policy.
- Telegram's own infrastructure.

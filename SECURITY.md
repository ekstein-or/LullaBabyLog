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

LullaBabyLog is a single-process local Telegram bot. The headline guarantees:

- `TELEGRAM_GROUP_ID` is the hard gate: only messages from that one
  configured group are ever processed; anything from any other chat is
  dropped silently. Within that group, trust follows **group membership
  plus conversational self-enrollment** — an unknown sender is asked
  their name, recorded in the `caregivers` table, and attributed from
  then on. The Telegram group *is* the access-control list: you already
  curate who is in it, and identity binds to the non-spoofable Telegram
  `user_id` (the self-declared display name is a low-stakes label).
  Mitigations: enrollment is lockable (`/lock`, or `[family].auto_enroll
  = false` for a permanently strict allowlist), every join is announced
  in the group so existing members notice an unexpected one, and a
  `[family].max_members` cap bounds the roster. `SENDER_MAP` is now
  optional/legacy: a permanent allowlist that also seeds the DB on first
  run, so existing deploys keep working unchanged. The decision and its
  trade-offs are recorded in `docs/plans/FAMILY_ENROLLMENT_PLAN.md`.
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

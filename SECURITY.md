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

LullaBabyLog is a single-process Telegram bot that can host **one or more
families, each = exactly one Telegram group** (Phase 1 multi-tenant —
`docs/plans/MULTI_TENANT_PLAN.md`). The headline guarantees:

- **Cross-family data isolation** is the central invariant. Every
  tenant-scoped query runs through a `FamilyRepository(family_id)` that
  injects the `family_id` into the SQL, so a call site cannot read or write
  another family's rows even by mistake. Family A can never see, write, or
  infer family B's data. This is proven by an automated test
  (`tests/test_repository.py`) that lives in CI. (Phase 1 rests on this
  repository filter *alone* — a deliberate single-layer choice for the
  trusted/dogfood rollout; Postgres Row-Level Security is the planned second
  layer before any untrusted/public launch.)
- **Authorization is a hard filter.** A family = one Telegram **group**;
  the group *is* the access-control list. An unknown group auto-enrolls as
  its own family on first contact, bounded by a **hard global family-count
  cap** and a **per-group enrol rate limit** (both config-driven in
  `config/runtime.toml` `[family]`) — the denial-of-wallet / abuse backstop.
  Within a group, trust follows **group membership plus conversational
  self-enrollment**: an unknown sender is asked their name, recorded in
  `caregivers`, and attributed from then on; identity binds to the
  non-spoofable Telegram `user_id` (the display name is a low-stakes label).
  Strict mode (`/lock`, or `[family].auto_enroll = false`) reverts to "known
  groups only" — unknown groups **and** unknown senders are dropped silently.
  Private (non-group) chats never provision a family. `TELEGRAM_GROUP_ID` is
  now only the self-host *primary* family (the `SENDER_MAP` seed target), not
  the gate. A `[family].max_members` cap bounds each roster, and every join
  is announced in the group. `SENDER_MAP` is optional/legacy: a permanent
  allowlist for the primary group that also seeds the DB on first run, so
  existing deploys keep working unchanged. The decision and its trade-offs
  are recorded in `docs/plans/MULTI_TENANT_PLAN.md`.
- **Telemetry never leaks content.** Anything bound for a third-party
  telemetry exporter passes an explicit allowlist (`agent/telemetry.py`):
  only identifiers and operational metadata leave the process — never
  message text, `note`, or health values like `amount_ml`/`weight_g`.
- LLM tool arguments are validated through Pydantic models with range
  and enum checks (and a +5-minute future-ts clamp) before any DB or
  filesystem write.
- All SQL is parameterized; column names that change at runtime come
  from a literal whitelist, never from user/LLM input. Schema changes go
  through a forward-only migration runner (`agent/migrations.py`).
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

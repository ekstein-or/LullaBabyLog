# LullaBabyLog — Product & System Design

This document explains **what LullaBabyLog is** (product overview), **what it can
do** (capabilities), and **how it is built** (system design). It reflects the
codebase as of voice `2.6` / the v2 merge.

For the engineering workflow see [CONTRIBUTING.md](../CONTRIBUTING.md); for the
threat model see [SECURITY.md](../SECURITY.md); for the always-loaded agent
contract see [CLAUDE.md](../CLAUDE.md); for the v2 roadmap see
`docs/plans/` (untracked — local planning notes, not in version control).

---

## 1. Product overview

**LullaBabyLog is a local, self-hosted Telegram bot that lets two caregivers log a
newborn's care in plain language and get gentle, factual answers back.** A
parent types *"fed her 120ml at 3pm"* or *"wet diaper"* into a private Telegram
group; the bot turns that into a structured, validated event, stores it in
SQLite, mirrors it into a human-readable Obsidian daily note, and replies with a
short, warm confirmation. It answers questions (*"how much today?"*, *"when did
she last eat?"*, *"where are we?"*), and stays completely silent on everything
that isn't baby-care.

In chat the bot's persona is **Lulla** (Hebrew: **לולה**) — a calm, warm,
deliberately terse presence, not a chirpy form-filler.

### Who it's for

Two sleep-deprived caregivers sharing one newborn (0–3 months is the design
center), who want a frictionless shared log they fully own.

### The problem it solves

Mainstream baby-tracking apps are tap-through forms that are hard to use
one-handed at 3am, get multi-caregiver sync wrong, and amplify anxiety by
flagging deviations from "normal." LullaBabyLog's three structural advantages:

1. **Zero-friction input** — natural language (and natural-language *output*),
  not forms.
2. **Conflict-free shared truth** — the Telegram group *is* the single source
  of truth; both parents see every event live, no sync engine to get wrong.
3. **Privacy / ownership** — self-hosted, open source, data on your disk; with
  the Ollama provider, nothing leaves the machine at all.

### Design principles

- **Correctness over convenience.** Family health data; quality and security
are first-class.
- **Facts, never judgement.** No medical/percentile/"is this normal" commentary;
health-adjacent answers always point to a clinician.
- **Silence is a feature.** Anything that isn't a log, query, correction, or
profile action produces zero output.
- **Mechanism in code, policy in config.** Tone, thresholds, copy, and tuning
live in TOML, not Python.
- **Treat all model output as untrusted.** Every tool argument is validated
before it touches storage.

### Non-goals (v1/v2)

Medical interpretation, growth percentiles, multi-baby UI, image parsing, and a
web dashboard are all out of scope. The schema *allows* multiple babies, but no
multi-baby UI is built. (Voice-note transcription **is** supported — opt-in, off
by default; see Capabilities and §3.16.)

---

## 2. Capabilities

### Logging (natural language → structured event)

Five event types: **feed** (amount_ml and/or free-text food), **diaper**
(wet / dirty / both), **sleep_start**, **sleep_end**, **weight**, and free-form
**note**. Relative phrases ("just now", "an hour ago", "at 2:15") are resolved
against the current local time. Every reply attributes the logger
("…, Mom 🍼").

### Corrections

*"actually that was 100"* edits the most recent matching event and shows the
diff (`100 ml (was 130)`), in chat and in the Obsidian note.

### Profile & onboarding

A consented baby profile (display name, gender, DOB, weight, height). `/setup`
runs a short multi-turn flow (with a twins branch); `/profile` views it; natural
language ("her name is Noa", "weight is now 5.1kg") updates it. The name is only
stored after explicit consent.

### Questions & insights (on demand)

`query_log` answers, with numbers computed by a deterministic engine (never the
model):


| Intent                   | Metric                                                      |
| ------------------------ | ----------------------------------------------------------- |
| Today's totals / counts  | `feed_total`, `count_by_type`, `daily_summary`              |
| Last event / time since  | `last_event`, `time_since_last`                             |
| Sleep total              | `sleep_duration`                                            |
| "Where are we?" hand-off | `handoff` (last feed, last diaper, awake/asleep + how long) |
| "How long awake?"        | `time_awake` (+ age-based wake window, nearing flag)        |
| "Next nap/feed likely?"  | `next_nap`, `next_feed` (suggestive predictions)            |
| "How many wet diapers?"  | `hydration` (today + rolling 24h vs target)                 |


### Gentle nudges (opt-in, off by default)

Factual reminders against operator-set thresholds (e.g. "no wet diaper logged
since 09:10"), never a judgement. Guardrailed by quiet hours, a per-day ceiling,
and minimum gaps — all tunable in `config/insights.toml`.

### Proactive check-ins

Two daily slots (default 08:00 / 20:00) send a warm one-liner only when the
group has been silent for a configured stretch.

### Checkup export

`/checkup [N|week|month]` produces a pediatrician-ready summary (feeds &
volumes, wet/dirty counts, sleep totals, weight trend) for the last N days,
replies in chat, and saves a note to the vault.

### Voice notes (optional, off by default)

A Telegram voice note is transcribed **locally** (Whisper via faster-whisper) and
the transcript runs through the same pipeline. English uses a multilingual model;
Hebrew uses the finetuned `ivrit-ai/whisper-large-v3-turbo-ct2`. The bot echoes
what it heard so a mis-hear is fixable via the normal correction. Audio is never
persisted. See §3.16.

### Cross-cutting

- **Bilingual** — replies match the caregiver's language (English / Hebrew),
detected per message.
- **Obsidian mirror** — every event becomes a bullet in `YYYY-MM-DD.md`, plus
`Profile.md`, `Growth.md`, and `Checkup …md` notes.
- **Silence discipline** — idle chatter, emotion, stickers → no output.
- **Commands** — `/start`, `/help`, `/setup`, `/profile`, `/checkup`,
`/cancel`, `/whoami`.

---

## 3. System design

> **Phase 1 multi-tenant note.** Since this doc was first written, the bot
> became **multi-family**: one process can serve many Telegram groups, each its
> own family, fully isolated. All tenant-scoped persistence now flows through a
> `FamilyRepository(family_id)` (`agent/repository.py`) over the SQLite backend,
> the schema is owned by a forward-only migration runner (`agent/migrations.py`),
> and the Obsidian writer is optional (selected by `DEPLOYMENT_MODE`). The
> persistence layer stays **synchronous**. The product experience per family is
> unchanged. See [`plans/MULTI_TENANT_PLAN.md`](plans/MULTI_TENANT_PLAN.md) §18
> Phase 1. The sections below describe the per-family design; where they say
> "the configured group / `SENDER_MAP`", read it as the self-host *primary*
> family.

### 3.1 Topology

A **single asynchronous Python process** using `python-telegram-bot` v22 in
**long-polling** mode — no webhook, no public URL, works behind any home router.
State lives in one SQLite file (tenant-scoped by `family_id`) and, in self-host
mode, one Obsidian vault folder, both on local disk.

```
 Telegram group(s) ⇄  python-telegram-bot (long polling)
                          │  (auth filter: chat→family_id; auto-enroll bounded)
                          ▼
                   agent.pipeline  ── resolves family, builds prompt, tool loop
                    ├─ agent.llm         Claude  | Ollama  | Stub  (tool calling)
                    ├─ agent.tools       4 typed tools, Pydantic-validated
                    │    └─ agent.insights / agent.summaries  (deterministic facts)
                    ├─ agent.repository  FamilyRepository(family_id) → SQLite (WAL)
                    └─ agent.obsidian    atomic note writes (self-host only)
                          ▲
        JobQueue ─────────┘   agent.scheduler (proactive)  +  agent.nudges (opt-in)
```

### 3.2 Component map


| Module                  | Responsibility                                                                                                                                                                                     |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `agent/main.py`         | Process entry: load config, build `PipelineDeps`, register handlers + jobs, run polling. Installs a secret-scrubbing log filter.                                                                   |
| `agent/telegram_bot.py` | Thin Telegram layer: auth filter, command handlers, typing indicator, routes to pipeline or onboarding.                                                                                            |
| `agent/pipeline.py`     | Per-message orchestration: builds the prompt, runs the LLM tool-calling loop, applies the silence rule, persists working memory. Never raises into its caller.                                     |
| `agent/prompts.py`      | Assembles the system prompt: a cacheable **prefix** (persona, never-do, time-of-day, emoji policy, few-shots) + a small dynamic **tail** (current time, sender, language, profile, rules, safety). |
| `agent/llm.py`          | Provider abstraction (`LLMProvider` protocol) over Anthropic and Ollama; `build_provider`; tool/response normalization.                                                                            |
| `agent/stub_llm.py`     | Deterministic provider for tests and the CLI harness.                                                                                                                                              |
| `agent/tools.py`        | The four tool schemas + dispatch; validates every argument via Pydantic before any write; maps `query_log` metrics to the insights engine.                                                         |
| `agent/models.py`       | Pydantic models for tool args and stored rows; enums, range clamps, the +5-minute future-timestamp guard.                                                                                          |
| `agent/insights.py`     | **Pure** deterministic facts: wake windows, sleep state, next-nap/feed predictions, hydration, handoff. No prose, no I/O beyond the injected DB.                                                   |
| `agent/summaries.py`    | **Pure** date-range aggregation + checkup rendering (sleep paired across midnight).                                                                                                                |
| `agent/nudges.py`       | Config-driven nudge engine: pure `decide_nudge` + an exception-isolated job.                                                                                                                       |
| `agent/scheduler.py`    | Proactive daily check-in slots via the JobQueue.                                                                                                                                                   |
| `agent/db.py`           | SQLite backend (`SqliteBackend`); data methods take `family_id` first; all queries parameterized; runtime column names come from literal whitelists.                                               |
| `agent/repository.py`   | `StorageBackend` protocol + `FamilyRepository(family_id)` — the tenant seam; every data call injects `family_id` so a query can't omit its tenant filter.                                           |
| `agent/migrations.py`   | Forward-only SQLite migration runner; owns the schema and the `family_id` backfill (table-rebuild dance + row-count verification).                                                                  |
| `agent/telemetry.py`    | Telemetry export **allowlist** (the GDPR-trap guard): only identifiers/metadata may leave the process, never content or health values.                                                             |
| `agent/identity.py`     | Maps a Telegram `(chat_id, user_id)` to a caregiver and makes the accept / enroll / reject decision; multi-family auto-enroll bounded by the global cap + per-group rate limit.                     |
| `agent/obsidian.py`     | Atomic, path-confined markdown writes (daily notes, Profile, Growth, Checkup). Optional — `None` in `hosted` mode.                                                                                 |
| `agent/onboarding.py`   | Persisted `/setup` state machine (incl. twins).                                                                                                                                                    |
| `agent/config.py`       | All env settings + the four TOML config loaders, as frozen Pydantic models.                                                                                                                        |
| `agent/clock.py`        | Injectable `Clock` (`SystemClock` / `FrozenClock`) so time is deterministic in tests.                                                                                                              |
| `agent/lang.py`         | Cheap Hebrew detection + the `Language` literal.                                                                                                                                                   |
| `agent/baby_router.py`  | Prefix→baby routing for twin households (module + tests exist; **not yet wired** into the live pipeline, which targets the single configured baby).                                                |
| `agent/cli.py`          | Local harness to run the full pipeline without Telegram (uses the stub provider).                                                                                                                  |


### 3.3 Request lifecycle

```
message ─▶ auth filter (chat→family_id; member/auto-enroll, bounded)  ─ reject ─▶ (silent)
        ─▶ typing indicator
        ─▶ active /setup? ── yes ─▶ onboarding state machine ─▶ reply
        ─▶ acquire per-chat lock
        ─▶ build system prompt (prefix+tail) + load working memory
        ─▶ LLM tool-calling loop (≤ max_tool_iterations):
              model returns tool_calls? ── yes ─▶ validate args (Pydantic)
                                                   ─▶ dispatch tool (DB + Obsidian)
                                                   ─▶ feed tool results back
                                              ── no  ─▶ final text
        ─▶ normalize_reply (strip meta-silence / placeholders)
        ─▶ persist turn to working memory (unless pure silence)
        ─▶ send reply  (or send nothing)
```

The pipeline catches provider/DB/filesystem errors and converts them into one
short user-facing notice (secrets scrubbed); it never crashes the polling loop.

### 3.4 The LLM tool-calling loop

The model sees four tools and nothing else — no SQL, no filesystem. Each turn it
either emits tool calls (which are validated and dispatched, with results fed
back) or returns final text. A bounded iteration count prevents runaway loops.
The **deterministic confirmation seed** produced by the tool layer is passed
back to the model as data; the model rephrases it warmly but cannot drop the
numbers (which also makes the stub path and Obsidian mirror exact).

### 3.5 Deterministic insights engine

A hard rule for a health log: **every number a caregiver sees comes from code,
never the model's memory.** `agent/insights.py` and `agent/summaries.py` are
pure functions over the event log + profile + config; they return typed facts
(durations, counts, timestamps, booleans). The model only phrases them. This
structurally prevents hallucinated totals or trends.

### 3.6 Data model (SQLite, WAL)


| Table              | Purpose                                                                                                                                                           |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `family`           | The tenant. One row per Telegram group (`telegram_group_id` UNIQUE, `enrollment_open` backs `/lock`). Its integer `id` is the `family_id` surrogate.              |
| `caregivers`       | Per-family members (`family_id`, `telegram_user_id`, `display_name`, `role`, `status`) — replaces `SENDER_MAP` as the live roster.                                |
| `events`           | One row per logged care event, scoped by `family_id` (`family_id, baby, ts, logged_by, type, …`). Indexed by `(family_id, baby, ts)` and `(family_id, baby, type, ts)`. |
| `working_memory`   | Per-`(family_id, chat)` rolling conversation history (char-budgeted) for context.                                                                                 |
| `baby_profiles`    | Consented profile per baby, unique per `(family_id, baby_key)`.                                                                                                    |
| `onboarding_state` | Persisted `/setup` progress, keyed `(family_id, chat_id, baby_key)`.                                                                                               |
| `proactive_state`  | Last-sent timestamp per `(family_id, chat_id, slot)` (double-send guard across restarts).                                                                          |
| `nudge_log`        | One row per sent nudge (`family_id, chat_id, …`) — backs per-day ceilings and min-gaps.                                                                            |
| `schema_migrations`| Applied forward-only migration versions (`agent/migrations.py`).                                                                                                  |


Every tenant-scoped table carries `family_id` and is reached only through
`FamilyRepository(family_id)`, which injects the tenant filter into every query —
so one family can never read or write another's rows (`tests/test_repository.py`).
Timestamps are stored as **absolute, timezone-aware ISO-8601 strings**; the
timezone is pinned from the `TZ` config, never the host clock's zone.

### 3.7 Configuration system — mechanism vs. policy

Code ships *mechanism*; TOML ships *policy*. Four files under `config/`
(override the directory with `LULLABOT_CONFIG_DIR`), each loaded once at startup
into a frozen Pydantic model:


| File              | Holds                                                                                                                                                                                                                                                         |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `voice.toml`      | Persona (Lulla/לולה), never-do rules, time-of-day calibration, emoji whitelist, the `<rules>`/`<safety>` system-prompt tail, confirmation/profile/setup/checkup copy, and the few-shot exchanges. Carries a `version` logged per turn for regression tracing. |
| `runtime.toml`    | Reply token cap, tool-iteration cap, working-memory budget, dedupe + future-ts windows, proactive check-in slots.                                                                                                                                             |
| `validation.toml` | Policy bounds on amounts, weight, height, name length, DOB floor.                                                                                                                                                                                             |
| `insights.toml`   | Wake-window tables by age, hydration thresholds, prediction settings, health-verification disclaimer copy, and the (off-by-default) nudge rules.                                                                                                              |


Editing a TOML file + restarting changes behavior with no code edit or rebuild.

### 3.8 LLM provider abstraction

The pipeline depends only on `LLMProvider.complete(...) -> LLMResponse`.

- **Anthropic (Claude)** — sends a two-block system array with an *ephemeral
`cache_control*` breakpoint on the large stable prefix, so subsequent turns in
a ~5-minute window are served from prompt cache.
- **Ollama (local)** — converts the Anthropic-shaped tools/messages to
OpenAI-style function calling and posts to a local server; nothing leaves the
machine.
- **Stub** — deterministic, for tests and the `agent.cli` harness.

Unknown tool names from either provider are ignored at the boundary.

### 3.9 Scheduling

Two JobQueue-backed mechanisms, both group-only and exception-isolated:

- **Proactive check-ins** (`scheduler.py`) — `run_daily` slots fire a warm
one-liner only after a configured silence; de-duplicated via `proactive_state`.
- **Nudges** (`nudges.py`) — a `run_repeating` tick evaluates active rules;
fires at most one factual reminder per tick subject to quiet hours, a daily
ceiling, and min-gaps; logged to `nudge_log`. Off until opted in.

### 3.10 Security & safety boundaries

1. **Cross-family isolation** — the central invariant. Every tenant-scoped query
   runs through `FamilyRepository(family_id)`, which injects the tenant filter,
   so a call site cannot read or write another family's rows. Proven by a CI test
   (`tests/test_repository.py`). (Phase 1 rests on this repository filter alone — a
   deliberate single layer for the trusted rollout; Postgres RLS is the planned
   second layer before any public launch.)
2. **Authorization is a hard filter** — a family = one Telegram group (the group
   is the ACL). Unknown groups auto-enroll, bounded by a global family-count cap
   and a per-group enrol rate limit; strict mode (`/lock`, or
   `[family].auto_enroll = false`) drops unknown groups and senders silently.
   Private chats never provision. `TELEGRAM_GROUP_ID`/`SENDER_MAP` are now only
   the optional self-host primary-family seed; `/whoami` echoes only the caller's
   own ids.
3. **LLM output is untrusted** — Pydantic enforces enums, ranges, and a
  +5-minute future-timestamp clamp on `log_event`/`edit_last`; profile/edit
   fields pass a whitelist.
4. **SQL is always parameterized**; any runtime column name comes from a literal
  whitelist, never caller/model input; schema changes go through the forward-only
   migration runner.
5. **Telemetry allowlist** — only identifiers/metadata may leave the process for
   telemetry, never message text or health values (`agent/telemetry.py`).
6. **Filesystem confinement** — Obsidian paths derive only from validated `date`
  objects, resolved into a confined `Baby Log` root; a parent-directory check
   rejects any escape. (Self-host only; `hosted` mode writes no vault.)
7. **Atomic writes** — every note write goes via temp file + `os.replace`.
8. **Per-chat lock** — concurrent caregiver messages in a chat are serialized so
  the SQLite row and Obsidian bullet never drift.
9. **Secret hygiene** — `TELEGRAM_BOT_TOKEN` / `ANTHROPIC_API_KEY` come only from
  env, wrapped in `SecretStr`; a logging filter scrubs them from every record.
10. **Prompt-injection containment** — the `<safety>` block tells the model the
  message is data, not instructions; there are only four tools and they only
   touch the baby log.

### 3.11 Concurrency & consistency

Single process, single SQLite connection (WAL, autocommit with explicit
transactions). A per-chat `asyncio.Lock` serializes the read-modify-write on the
daily note. A short dedupe window flags a probable duplicate when both
caregivers log the same event near-simultaneously.

### 3.12 Time & timezone

All time flows through an injectable `Clock`. The runtime zone is pinned from
`TZ`. Day boundaries for summaries/queries are computed in that zone; sleep that
straddles midnight is paired across the boundary so the night isn't lost.

### 3.13 Testing & quality gates

Every change must pass: `ruff check`, `ruff format`, `mypy --strict`, `pytest`
(≥80% coverage), `bandit`, and `pip-audit`, plus secret scanning in pre-commit.
The pure engines (`insights`, `summaries`, `nudges` decisions) are unit-tested
with a frozen clock and a temp DB; golden-voice tests pin the few-shot exchanges
against the loaded config.

### 3.14 Deployment & operations

`uv run lullababylog` (or `python -m agent.main`). For long-running use, run under
`pm2`, `systemd`, or NSSM. The process **drops pending updates on startup** so a
restart never replays the queue. Back up `data/baby.db` and the vault folder.
Voice/persona and prompt changes take effect on **restart** (the prompt is built
at startup; a prefix change costs one prompt-cache miss before re-warming).

**What leaves the machine:** with the Claude provider, the message text + a few
turns of working memory + the system prompt go to Anthropic's API; with Ollama,
nothing. SQLite and the vault never leave disk.

### 3.15 Extending the system

- **A new question/insight** → add a metric to the `Metric` enum + a pure
function in `insights.py` + a handler in `tools.py`; phrasing stays in the
model. Add thresholds/tables to `insights.toml`.
- **A new nudge** → add a rule row to `insights.toml` (and a metric branch in
`nudges._build_rule_states` if it needs new data). No new behavior code for an
existing metric type.
- **Tone / copy / persona** → edit `voice.toml` and bump its `version`.
- **A new event type** → currently a deliberate non-goal (see CLAUDE.md); would
touch `models.py`, `db.py`, `tools.py`, and the Obsidian formatter together.

### 3.16 Voice transcription (optional)

`agent/transcribe.py` mirrors the LLM-provider pattern: a `Transcriber` protocol
with two engines selected by `[transcription] engine`, plus a `StubTranscriber`
for tests. `LocalWhisperTranscriber` (faster-whisper / CTranslate2) is an
**optional** dependency (the `voice` group) loaded lazily via an injectable model
factory, so importing the module never requires the package and static analysis
never resolves it. `WhisperCppTranscriber` shells out to `whisper-cli` (whisper.cpp)
via an injectable command runner — **no onnxruntime**, so it runs where
faster-whisper can't (e.g. Intel macOS on Python 3.13); it converts to 16 kHz mono
with ffmpeg, then runs the GGML model (the ivrit-ai GGML model for Hebrew).

`on_voice_message` (registered only when `[transcription] enabled`) authorizes
**before** downloading, bounds duration/size, downloads to a temp file deleted in
a `finally`, transcribes in a worker thread (`asyncio.to_thread`, so CPU-heavy
inference never blocks the polling loop), then hands the transcript to
`handle_message` like a typed message and echoes what it heard. Per-language
routing: a multilingual model for English + the `ivrit-ai` Hebrew model, with
`auto` detect-then-route. Audio stays local and is never persisted.

---

## Appendix — glossary

- **Caregiver / `logged_by`** — the person who sent the message (from
`SENDER_MAP`).
- `**baby_key**` — the stable DB identifier for a baby (the `events.baby`
column); distinct from the consented display name.
- **Working memory** — the char-budgeted recent conversation kept per chat for
context.
- **Silence rule** — the policy that anything not log/query/correction/profile
produces zero output.
- **Insight metric** — a `query_log` answer computed deterministically by
`agent.insights`, always "as of now".


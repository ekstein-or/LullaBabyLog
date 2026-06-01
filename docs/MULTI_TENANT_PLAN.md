# LullaBot Multi-Tenant SaaS Architecture Plan

> Status: **proposal / design**. No code is changed by this document.
> Companion to [`ARCHITECTURE.md`](ARCHITECTURE.md) (current single-family
> system), [`CLAUDE.md`](../CLAUDE.md) (non-negotiables), and
> [`SECURITY.md`](../SECURITY.md) (threat model). Where this plan and
> `CLAUDE.md` disagree, `CLAUDE.md` wins and the conflict is flagged.

## Executive summary

LullaBot today is a single-process, single-family Telegram bot: identity is
smeared across `.env` (`TELEGRAM_GROUP_ID`, `SENDER_MAP`, `BABY_NAME`, `TZ`,
`VAULT_PATH`, `DB_PATH`), storage is one SQLite connection in WAL mode
(`agent/db.py`), notes are written to an Obsidian vault (`agent/obsidian.py`),
and updates arrive over long-polling (`app.run_polling` in `agent/main.py:110`).
This plan evolves it into a **multi-tenant SaaS** that one operator hosts for
many families — each family just adds the bot to their Telegram group — while
**preserving the open-source self-host path** (one family, SQLite, Obsidian)
from the same codebase. The binding compliance regime is **EU/GDPR-grade for
special-category (infant health) data and children's data**.

The guiding philosophy is **"build the seams, defer the machinery"** — but we
are honest about which seams are which. We distinguish **two kinds of seam**:

- **Cheap *and* correctness-critical — build now.** The `family_id` repository
  abstraction (constructed with `family_id` so a query physically cannot forget
  its tenant) plus Postgres Row-Level Security as defense-in-depth. This seam is
  load-bearing for tenant isolation of health data and is the same shape in
  single- and multi-process mode, so there is no future-rewrite risk in building
  it early.
- **Speculative *and* semantically leaky — design-note now, build later.** The
  queue / per-chat lock / scheduler-coordinator seams. The in-process and
  distributed implementations differ enough (TTL/fencing on a Redis lock,
  partition rebalancing on a Redis Stream, leader election for the scheduler)
  that **Phase 4 may be a partial rewrite of these regardless of how clean the
  interface looks today.** For these we keep the **direct synchronous call path**
  (today's model) through Phases 1–3, capture the partitioning and distributed-
  lock contracts as *design notes* (§8.2, §10), and only introduce the interface
  when a §17 trigger is in sight. We do **not** claim an interface eliminates the
  future rewrite.

We keep running a **single async process** until concrete metrics justify
splitting, and document the exact graduation triggers so the split is a
data-driven decision, not a guess. The single hardest scaling constraint is
structural, not volumetric: **Telegram `getUpdates` long-polling permits exactly
one consumer per bot token**, so horizontal scale *requires* a switch to
**webhooks → queue → workers partitioned by `family_id`** (§10). That switch is
Phase 4 and only happens when the single process is genuinely saturated.

> **Premise check first.** None of the engineering below starts until **Phase 0
> (§17a / Business model)** clears: an EU-inference decision, a legal opinion on
> operator liability and consent validity, a confirmed legal controller entity,
> and a real demand signal. Phases 1–4 are explicitly contingent on Phase 0.

---

## 0. Business model, sustainability & the rejected alternative

This section is part of **Phase 0 (§17a)** and must be resolved before any
engineering. It is here, near the top, because the answers constrain everything
downstream.

**LLM cost posture: decide later, capture usage now.** The operator **absorbs
inference cost short-term**; there is no per-family billing in v1. But the system
**records per-family token/cost usage** (the `usage` capture in §14) so that
future billing — if it ever happens — has the data it needs. Crucially:

- **Per-family caps bound ABUSE, not the baseline operator bill.** They exist to
  stop one runaway/abusive family from running up the shared-key cost or
  exhausting rate limits for everyone — not to make the operator break even.
- **The lever while unmonetized is a GLOBAL family-count cap / waitlist.** Since
  the operator eats the marginal cost of every family, the honest way to bound
  total spend is to bound the *number of families*, not to squeeze each one. A
  configurable global cap (refuse/queue new provisioning past N committed
  families) is the budget control. This is a **pre-tenant, global** limit (§13),
  not a per-family one.

**Legal controller & wind-down story.** Onboarding non-family users makes the
operator a **data controller** for other people's infant health data. Before
that happens:

- **Form/confirm the legal controller entity** (Phase 0(d)). A private individual
  acting as controller for strangers' special-category child data carries
  personal liability; a legal entity is strongly recommended before onboarding
  any non-family user.
- **Document the exit / service-termination plan.** If the operator winds the
  service down, every family must get a working `/export` and reasonable notice,
  and erasure must run on schedule. The wind-down plan honoring export/continuity
  is a launch artifact, not an afterthought.

**Rejected alternative: single-tenant-per-family deployment.** We considered
giving each family its **own** isolated deployment (its own SQLite/Postgres,
process, and config) instead of a shared multi-tenant Postgres with RLS. We
**rejected it**, but the decision is on record rather than silent:

- *What it would have bought:* it deletes roughly **60% of the isolation/consent
  complexity** in this plan — no RLS, no `app.current_family_id` GUC, no
  cross-tenant isolation test, no shared-key cost coordination — and makes each
  family closer to **its own data controller** (a cleaner GDPR posture).
- *Why we rejected it:* **much higher per-family operational cost** (N processes,
  N databases, N backup/upgrade/patch streams, N deploys) which does not fit a
  single-operator, low-hundreds-of-families target. Shared multi-tenant + RLS is
  the cheaper-to-operate choice *given* we pay the isolation-engineering tax once.
- The single-tenant option remains the natural shape of the **self-host path**
  (one family, one process, SQLite) — so the codebase carries it anyway, just not
  as the hosted topology.

---

## 1. Goals / Non-goals

### Goals

- One operator hosts the bot for **N families**; onboarding is **self-serve
  inside Telegram** (add bot to group → consent → setup). No web app required.
- **Hard tenant isolation** for infant health data: family A can never read,
  write, or infer family B's data. Provable by an automated test.
- **GDPR-grade** lifecycle: recorded explicit consent (special-category +
  children), EU data residency, encryption at rest, right-to-erasure,
  data export/portability, breach process, sub-processor transparency.
- **Dual-mode from one codebase**: hosted SaaS (Postgres, no Obsidian) and
  self-host (SQLite + Obsidian) behind one repository/storage seam.
- **Cost & abuse safety** on a *shared* `ANTHROPIC_API_KEY`: per-family
  rate/cost caps, abuse detection, graceful degradation.
- **Operational visibility**: structured logs, metrics, traces, health probes,
  alerting — with **content redaction baked into telemetry** (never send
  message text or health values to third-party telemetry).
- Preserve the project's engineering culture: Pydantic-validated untrusted
  input, bound SQL parameters only, tuning knobs in TOML, `mypy --strict`,
  tests-with-code, no swallowed exceptions.

### Non-goals (now)

- Web dashboard / parent web portal beyond a minimal export endpoint.
- Kubernetes, autoscaling groups, service mesh.
- Multiple bot tokens / bot sharding.
- Database sharding or multi-region active-active.
- Medical/percentile analysis, multi-baby UI (schema *allows* multi-baby via
  `baby_key`; we build no richer UI). Carried over from `CLAUDE.md`.
- Migrating self-hosters onto Postgres. SQLite + Obsidian stay first-class for
  them forever.

---

## 2. Fixed constraints & assumptions

### Product-owner decisions (treated as fixed)

1. **Hosting model = SaaS.** Operator hosts for all families; a family adds the
   bot to its Telegram group.
2. **Compliance = EU/GDPR-grade**, designed to the strictest bar (health +
   children's data): EU/region-locked hosting, explicit recorded consent,
   right-to-erasure, data export. This regime also covers Israel/others.
3. **Infra path = single VM → managed Postgres + managed Redis**, Docker
   Compose. Build every seam for horizontal scale; run single-process until
   metrics justify splitting; document the graduation triggers.
4. **Dual-mode.** Keep the OSS self-host path (single family, SQLite, Obsidian)
   working *alongside* hosted SaaS (Postgres, no Obsidian). A storage/repository
   abstraction makes both work from one codebase.

### `CLAUDE.md` non-negotiables (carried verbatim into the target)

- Never log/print/commit secrets; scrub them from any output (extend the
  existing `SecretFilter`, `agent/main.py:28`).
- Never interpolate values into SQL — **bound parameters always** (preserve the
  whitelist-column discipline in `agent/db.py`).
- Validate **every** LLM tool argument via Pydantic and clamp ranges; treat all
  model output as untrusted (`agent/tools.py`, `agent/models.py`).
- **Authorization is a hard filter** — process only known tenants/senders,
  reject the rest silently, and *test it* (`authorize()`,
  `agent/telegram_bot.py:83`).
- Filesystem writes confined to `VAULT_PATH` (self-host only); derive paths from
  validated dates (`agent/obsidian.py:91`).
- `mypy --strict` passes; tests accompany code; no bare `except`; tuning knobs
  live in `config/*.toml`, loaded via `load_*()`.

### Assumptions (flag for owner confirmation — see §16)

- A single bot username/token serves all families initially. (Telegram allows
  one group to add one bot; many groups can add the same bot.)
- Anthropic (or an EU-resident inference option) is an acceptable sub-processor
  for health data under a DPA. **This needs legal sign-off** (§16).
- Expected near-term scale: tens to low-hundreds of families, single-digit
  messages/sec aggregate. This is comfortably a single-process workload — which
  is *why* we defer the queue/worker machinery.

---

## 3. Target-state architecture

```
                       ┌─────────────────────────────────────────────────────┐
                       │                   Telegram Cloud                     │
                       └───────────────▲───────────────────────┬─────────────┘
    webhook POST /tg/updates (fixed)   │                        │ sendMessage
    + X-Telegram secret-token header   │                        │ (replies, nudges)
   ┌───────────────────────────────────┼────────────────────────┼──────────────┐
   │ EU region (single VM → managed)    │                        │              │
   │                                    │                        │              │
   │   ┌────────────────────────────────┴───────┐                │              │
   │   │  Ingest (FastAPI/aiohttp ASGI)          │   PHASE 4 only │              │
   │   │  - fixed path /tg/updates; auth via      │                │              │
   │   │    X-Telegram secret-token (const-time)  │                │              │
   │   │  - resolves chat_id → family_id          │                │              │
   │   │  - enqueues; returns 200 fast            │                │              │
   │   └───────────────┬─────────────────────────┘                │              │
   │                   │ enqueue (Redis Streams, key=family_id)    │              │
   │                   ▼                                           │              │
   │   ┌───────────────────────────────┐    ┌────────────────────┴───────────┐  │
   │   │  Worker pool (asyncio)         │    │  Scheduler (leader-elected)     │  │
   │   │  partitioned by family_id      │    │  proactive slots + nudges       │  │
   │   │  ┌──────────────────────────┐  │    │  Redis lock per job slot        │  │
   │   │  │ Pipeline (per-family)    │  │    └─────────────────────────────────┘  │
   │   │  │ - per-chat lock (Redis)  │  │                                         │
   │   │  │ - LLM tool loop          │──┼──► Anthropic API (sub-processor, DPA)   │
   │   │  │ - Repository(family_id)  │  │      per-family cost cap (Redis)        │
   │   │  └──────────┬───────────────┘  │                                         │
   │   └─────────────┼──────────────────┘                                        │
   │                 │ bound params + RLS (SET app.current_family_id)             │
   │                 ▼                                                            │
   │   ┌─────────────────────────────┐   ┌──────────────────────────────────┐    │
   │   │ Postgres (managed, EU)      │   │ Redis (managed, EU)              │    │
   │   │ - RLS per tenant table      │   │ - per-chat locks                 │    │
   │   │ - timestamptz, encrypted    │   │ - per-family rate/cost counters  │    │
   │   │ - Alembic-migrated          │   │ - dedupe window, leader lock     │    │
   │   └─────────────────────────────┘   └──────────────────────────────────┘    │
   │                                                                              │
   │   Cross-cutting: structured JSON logs (family_id/chat_id), Prometheus        │
   │   metrics, OTel traces (CONTENT-REDACTED), /healthz /readyz, alerting.       │
   └──────────────────────────────────────────────────────────────────────────┘

   PHASE 1–3 reality: there is NO ingest server, NO queue, NO worker pool drawn
   above. The pipeline is called DIRECTLY (today's synchronous path) inside one
   asyncio process; per-chat serialization is an asyncio.Lock; the scheduler is
   PTB's in-process JobQueue. The boxes above are the Phase 4 TARGET. The
   queue/lock/scheduler boxes are documented as DESIGN-NOTE contracts (§8.2,
   §10), NOT pre-built interfaces — see "build the seams" honesty below. Only the
   family_id repository + RLS seam is built early.

   SELF-HOST mode: one process, long-polling (today's run_polling), SQLite
   repository, Obsidian writer ON. No ingest server, no Redis, no scheduler
   leader election. Same pipeline, same tools, same validation.
```

The key idea, stated honestly: **one boundary is built in code from Phase 1 — the
repository constructed with `family_id` (plus RLS on Postgres)** — because it is
cheap, correctness-critical for tenant isolation, and identical in shape across
deployment modes. The **other boundaries (queue, per-chat lock, scheduler
coordinator) are kept as the direct synchronous call path through Phases 1–3**
and captured as *design-note contracts* (the `chat_id`/`family_id` partitioning
rule, the distributed-lock TTL/fencing requirements). We introduce those
interfaces only when a §17 trigger is in sight, because their in-process and
distributed implementations differ enough that Phase 4 is a partial rewrite of
that machinery regardless of how clean an early interface looks. We do **not**
pretend an interface today erases the Phase 4 work for the speculative seams.

---

## 4. Target data model

### 4.1 Design rules

- Every tenant-scoped table gets a `family_id UUID NOT NULL REFERENCES families`.
- `family_id` is an **internal surrogate** (UUIDv4/v7), generated by us. It is
  *never* the Telegram group id. Groups are an access channel that maps **to** a
  family (and a group can be replaced — supergroup migration, re-creation — while
  the family and its data persist).
- All timestamps become `timestamptz` on Postgres (today they are ISO-8601 TEXT,
  `agent/db.py` stores `.isoformat()`). On SQLite we keep TEXT ISO-8601 with the
  tz pinned from config (`CLAUDE.md`: "absolute, tz-aware").
- Postgres tenant tables carry **Row-Level Security** policies keyed on a
  session GUC `app.current_family_id` (§7). RLS is *defense in depth on top of*
  the repository's mandatory `family_id` filter, not a replacement for it.
- Bound parameters only; runtime-varying column names stay whitelisted, exactly
  as `agent/db.py` does today.

### 4.2 New tenancy / identity tables

```sql
-- The TENANT. The unit of isolation, billing, consent, and erasure.
CREATE TABLE families (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    display_label   TEXT,                       -- optional, operator-facing only
    tz              TEXT NOT NULL,              -- replaces Settings.TZ (per family)
    locale_default  TEXT NOT NULL DEFAULT 'en', -- 'en' | 'he'
    status          TEXT NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active','suspended','pending_erasure','erased')),
    plan            TEXT NOT NULL DEFAULT 'free',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The ACCESS CHANNEL. A Telegram chat that routes to a family. Separate from
-- the family so the chat_id can change (supergroup migration) or be replaced
-- (group re-created) without touching the tenant or its data.
CREATE TABLE groups (
    chat_id      BIGINT PRIMARY KEY,            -- Telegram chat id (negative for groups)
    family_id    UUID NOT NULL REFERENCES families(id) ON DELETE CASCADE,
    chat_type    TEXT NOT NULL,                 -- 'group' | 'supergroup' | 'private'
    status       TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active','migrated','revoked')),
    migrated_to  BIGINT,                        -- set when Telegram migrates the chat
    linked_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (chat_id)
);
CREATE INDEX idx_groups_family ON groups(family_id);

-- MEMBERS. PER-FAMILY, NOT GLOBAL. One row per (family, Telegram user). There is
-- deliberately NO global `persons` table: cross-family identity is OUT OF SCOPE
-- (see §7). A given Telegram user who happens to be in two families gets two
-- independent rows with nothing shared between them. This makes
-- `DELETE FROM families` airtight (no shared identity row to orphan) and removes
-- any cross-tenant membership-inference leak. Replaces SENDER_MAP.
CREATE TABLE members (
    family_id         UUID NOT NULL REFERENCES families(id) ON DELETE CASCADE,
    telegram_user_id  BIGINT NOT NULL,          -- Telegram numeric user id
    display_name      TEXT NOT NULL,            -- what SENDER_MAP's value used to be
    role              TEXT NOT NULL DEFAULT 'caregiver'
                        CHECK (role IN ('mom','dad','parent','caregiver',
                                        'grandparent','other')),
    -- role is SECURITY-RELEVANT (gates consent/erase/export, §7, §12) and is NOT
    -- freely self-assignable to a parent/guardian role without verification.
    status            TEXT NOT NULL DEFAULT 'pending_consent'
                        -- 'pending_consent': joined but own-content NOT yet processed
                        CHECK (status IN ('pending_consent','active','removed')),
    joined_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (family_id, telegram_user_id)
);

-- One-time CLAIM / LINK codes for recovery and re-linking (supergroup migration
-- recovery, group re-creation). Short-lived, single-use. NB: automatic supergroup
-- migration via migrate_to_chat_id needs NO claim code (separate mechanism, §6).
-- There is NO 'portal_login' purpose: a web portal is a non-goal (§1).
CREATE TABLE claim_codes (
    code         TEXT PRIMARY KEY,              -- >=128-bit CSPRNG, single-use
    family_id    UUID NOT NULL REFERENCES families(id) ON DELETE CASCADE,
    purpose      TEXT NOT NULL,                 -- 'relink_group' (only purpose)
    issued_to    BIGINT NOT NULL,               -- existing member the code was DM'd to
    attempts     INTEGER NOT NULL DEFAULT 0,    -- per-code attempt counter (lockout)
    expires_at   TIMESTAMPTZ NOT NULL,
    consumed_at  TIMESTAMPTZ,                   -- atomic single-use consume
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- CONSENT ledger. Append-only. The GDPR lawful-basis record. The DATA SUBJECT for
-- the health data is the CHILD; `processing_health_child_data` consent may only be
-- granted by a verified parent/guardian (§12, §13). Each member also separately
-- consents to processing of THEIR OWN message content.
CREATE TABLE consents (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    family_id         UUID NOT NULL REFERENCES families(id) ON DELETE CASCADE,
    telegram_user_id  BIGINT NOT NULL,          -- who granted it
    consenter_role    TEXT NOT NULL,            -- asserted role at time of consent
    authority_basis   TEXT,                     -- asserted basis (e.g. 'parent_self_attested')
    policy_version    TEXT NOT NULL,            -- e.g. 'privacy-2026-06-01'
    consent_type      TEXT NOT NULL,            -- 'processing_health_child_data'
                                                --  | 'processing_own_message_content'
    granted           BOOLEAN NOT NULL,
    recorded_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_consents_family ON consents(family_id, recorded_at);
```

> **Consent validity is launch-blocking and needs legal sign-off (§16).** Whether
> a self-attested "I am the parent" is a valid basis for processing a third
> party's (the child's) special-category data — and what verification, if any, is
> required — is a legal question, not an engineering one. The schema records the
> *asserted* role/authority so the answer can be enforced once legal decides.

### 4.3 Existing tables: BEFORE → AFTER

Every existing table grows a `family_id` and (on Postgres) an RLS policy. The
`baby_key`/`chat_id`-keyed tables keep their natural keys but become **composite
with `family_id`** so `baby_key="baby"` collisions across families are impossible.

> **Narrative for all `baby_key`-keyed tables.** Every query that today reads
> `WHERE baby = ?` becomes `WHERE family_id = ? AND baby = ?`, with the
> `family_id` term injected by the repository (never by the call site or the
> LLM). The composite key is the same idea applied to constraints. This is a
> mechanical, repository-driven transform — no call site passes `family_id`
> explicitly.

#### `events` — the core log

```sql
-- BEFORE (agent/db.py:49)
--   events(id PK, baby TEXT, ts TEXT, logged_by TEXT, type TEXT,
--          amount_ml, food, diaper, weight_g, note, created_at TEXT)
--   index: (baby, ts), (baby, type, ts)

-- AFTER (Postgres)
CREATE TABLE events (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    family_id   UUID NOT NULL REFERENCES families(id) ON DELETE CASCADE,
    baby        TEXT NOT NULL,                  -- baby_key, scoped within family
    ts          TIMESTAMPTZ NOT NULL,
    logged_by   TEXT NOT NULL,                  -- membership display_name snapshot
    type        TEXT NOT NULL,
    amount_ml   DOUBLE PRECISION,
    food        TEXT,
    diaper      TEXT,
    weight_g    DOUBLE PRECISION,
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_events_fam_baby_ts      ON events(family_id, baby, ts);
CREATE INDEX idx_events_fam_baby_type_ts ON events(family_id, baby, type, ts);
```

> Note: today every events query filters by `baby` (`agent/db.py:269-382`). In
> the target they filter by `(family_id, baby)`; the repository injects
> `family_id` so call sites can't omit it. The indexes are reordered to lead
> with `family_id`.

#### `working_memory` — conversational context (per chat)

```sql
-- BEFORE: working_memory(chat_id INTEGER, role, content, ts TEXT)
-- AFTER
CREATE TABLE working_memory (
    family_id  UUID NOT NULL REFERENCES families(id) ON DELETE CASCADE,
    chat_id    BIGINT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('user','assistant')),
    content    TEXT NOT NULL,
    ts         TIMESTAMPTZ NOT NULL
);
CREATE INDEX idx_memory_fam_chat_ts ON working_memory(family_id, chat_id, ts);
```

#### `baby_profiles`

```sql
-- BEFORE: baby_profiles(id PK, baby_key TEXT UNIQUE, ... )
-- AFTER: baby_key unique WITHIN a family, not globally.
CREATE TABLE baby_profiles (
    id                      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    family_id               UUID NOT NULL REFERENCES families(id) ON DELETE CASCADE,
    baby_key                TEXT NOT NULL,
    consented_name          TEXT,
    name_consented_at       TIMESTAMPTZ,
    name_offer_declined_at  TIMESTAMPTZ,
    gender                  TEXT,
    dob                     TEXT,               -- date; kept TEXT for SQLite parity
    weight_g                DOUBLE PRECISION,
    height_cm               DOUBLE PRECISION,
    optional_fields_offered_at TIMESTAMPTZ,
    setup_complete_at       TIMESTAMPTZ,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (family_id, baby_key)                -- was UNIQUE(baby_key)
);
```

#### `onboarding_state`, `proactive_state`, `nudge_log`

```sql
-- onboarding_state: PK was (chat_id, baby_key) → (family_id, chat_id, baby_key)
-- proactive_state:  PK was (chat_id, slot)     → (family_id, chat_id, slot)
-- nudge_log:        add family_id; index (family_id, chat_id, sent_at)
```

All three add `family_id UUID NOT NULL REFERENCES families ON DELETE CASCADE` and
fold it into their primary keys / indexes. `ON DELETE CASCADE` everywhere is what
makes right-to-erasure a single `DELETE FROM families WHERE id = ?` (§11).

### 4.4 RLS policy sketch (Postgres only)

```sql
ALTER TABLE events            ENABLE ROW LEVEL SECURITY;
ALTER TABLE events            FORCE ROW LEVEL SECURITY;   -- applies even to table owner
CREATE POLICY tenant_isolation ON events
    USING       (family_id = current_setting('app.current_family_id')::uuid)
    WITH CHECK  (family_id = current_setting('app.current_family_id')::uuid);
-- Repeated identically for working_memory, baby_profiles, onboarding_state,
-- proactive_state, nudge_log, memberships, groups, consents, claim_codes.
```

The application runs as a **non-owner role** so `FORCE ROW LEVEL SECURITY` and
the policy actually bind (a table owner bypasses RLS unless forced; a superuser
always bypasses — the app must never connect as superuser). `families` itself is
not tenant-filtered by RLS (it *is* the tenant list); access to it is gated by
the repository's admin path only.

I argue RLS is **mandatory, not optional**, for this system: the data is
infant health data, the LLM is an adversarial input source, and a single missing
`WHERE family_id = ?` in a future query would be a cross-tenant health-data leak.
Two independent layers (repository filter + RLS) mean one bug is not a breach.

---

## 5. Component boundaries & request lifecycle

### 5.1 Components (logical; collapse to one process in Phase 1–3)

| Component | Responsibility | Phase 1–3 form | Phase 4 form |
|---|---|---|---|
| **Ingest** | Accept Telegram updates, authenticate transport, resolve `chat_id→family_id`, enqueue, ack fast | `run_polling` loop OR ASGI handler in-process | Stateless ASGI behind LB; webhook secret token |
| **Queue** | Hold work, preserve per-chat order | `asyncio.Queue` (or direct call) | Redis Streams, consumer group, key=`chat_id` |
| **Worker** | Run the pipeline for one message | same coroutine | Worker pool, partitioned by `chat_id` hash |
| **Pipeline** | Prompt → LLM tool loop → repository writes → reply | `agent/pipeline.py` (tenant-aware) | unchanged |
| **Repository** | All persistence, *bound to a `family_id`* | SQLite or Postgres impl | Postgres impl |
| **Scheduler** | Proactive slots + nudges | PTB JobQueue, single instance | Leader-elected; Redis-locked job slots |
| **Cost/rate limiter** | Per-family LLM caps on shared key | in-process counters | Redis counters |
| **Telemetry** | Logs/metrics/traces, content-redacted | stderr JSON + `/metrics` | + exporters |

### 5.2 Lifecycle of one caregiver message (target, hosted)

1. **Transport auth.** Webhook POST arrives at `/tg/<secret>`. Ingest verifies
   the `X-Telegram-Bot-Api-Secret-Token` header (set when the webhook is
   registered). Mismatched/absent → drop. (Self-host keeps long-polling; this
   step is N/A there.)
2. **Tenant resolution.** Look up `groups.chat_id → family_id`. Unknown chat:
   route to the **onboarding/consent path** (§10), not the pipeline.
3. **Authorization (hard filter).** Look up `memberships(family_id,
   telegram_user_id)`. Not a member → silent reject + debug log (no content).
   This replaces `authorize()` comparing to a single `TELEGRAM_GROUP_ID` /
   `SENDER_MAP` (`agent/telegram_bot.py:83`). The boundary semantics are
   identical; the source of truth moves from `.env` to the DB.
4. **Family status gate.** `families.status` must be `active`. `suspended`
   (e.g. cost-capped) → graceful degradation message; `pending_erasure`/`erased`
   → silent drop.
5. **Enqueue / serialize.** Acquire the **per-chat lock** (asyncio lock now;
   Redis lock in Phase 4) so concurrent caregivers in the same chat serialize —
   this preserves the read-modify-write safety the code relies on today
   (`PipelineDeps.chat_lock`, `agent/pipeline.py:61`).
6. **Cost/rate check.** Per-family token/cost counter under cap? If over →
   degrade (§12). Otherwise proceed.
7. **Pipeline.** Build the prompt with **family-scoped context** (tz, locale,
   baby profile from the tenant repository), run the LLM tool loop
   (`agent/pipeline.py:118`), dispatch validated tool calls through a
   `Repository(family_id)`. Each DB transaction first runs
   `SET LOCAL app.current_family_id = $1` so RLS binds.
8. **Persist + reply.** Append working memory (tenant-scoped), send the reply via
   Telegram. Self-host additionally mirrors to Obsidian; hosted does not.
9. **Telemetry.** Emit structured log + metrics keyed by `family_id`/`chat_id`,
   **never message content or health values**.

---

## 6. Dimension 1 — Identity & auth

**Surrogate tenant key.** `family_id` (UUID) is the tenant. The Telegram group id
is demoted to an *access channel* row in `groups`. This decoupling is the single
most important structural change, because Telegram chat ids are not stable:

- **Supergroup migration.** When a group is upgraded to a supergroup, Telegram
  changes the `chat_id` and sends a service message carrying
  `message.migrate_to_chat_id` / `migrate_from_chat_id`. We handle this by
  updating `groups`: mark the old row `status='migrated', migrated_to=<new>`, and
  insert/relink a row for the new `chat_id` pointing at the **same `family_id`**.
  Data (keyed by `family_id`) is untouched. `working_memory`/`proactive_state`
  are re-pointed by updating their `chat_id` for that family, or simply continue
  under the new `chat_id` (history is non-critical).
- **Group re-creation / bot removed & re-added.** A brand-new `chat_id` with no
  `groups` row triggers onboarding. To *recover* an existing family's data
  rather than start fresh, the operator/caregiver uses a **one-time claim code**
  (`claim_codes`, purpose `relink_group`): `/link <code>` in the new group binds
  the new `chat_id` to the existing `family_id`.

**Telegram as the primary authenticator.** No passwords. A caregiver's identity
is their Telegram `user_id`, asserted by Telegram itself. Authorization is
membership: `(family_id, telegram_user_id)` in `memberships`.

**Deep-link onboarding.** The bot's "Add to group" link uses
`t.me/<Bot>?startgroup=<payload>`. The payload can carry a referral/claim token
(e.g. from a future web signup) so the group binds to a pre-created family.
For the common case (organic add), no payload is needed — the first authorized
interaction creates the family.

**Future web/export portal auth.** When a parent wants the export/erasure portal
(§11), authenticate with the **Telegram Login Widget** or a **magic-link DM**:
the bot DMs a single-use link (`claim_codes`, purpose `portal_login`) to a known
member. No separate password store — keeps the attack surface minimal for
sensitive data.

**Trade-off.** Decoupling family from group adds a join (`chat_id→family_id`) on
every message. This is one indexed primary-key lookup, cached in-process per
`chat_id` — negligible — and it is the price of surviving Telegram's id churn
without data loss. Coupling them (using `chat_id` as the tenant key) would be
simpler but would lose a family's entire history on a supergroup migration. Not
acceptable for health data.

---

## 7. Dimension 2 — Members & roles

**Global identity + per-family membership.** `persons` is the global identity
(one row per `telegram_user_id`). `memberships` is the many-to-many join with a
**role enum** (`mom`/`dad`/`parent`/`caregiver`/`grandparent`/`other`). This:

- Lets a **nanny serve multiple families** (multiple membership rows, same
  person). Authorization is always evaluated *within the resolved `family_id`* —
  a nanny in family A sending a message in family A's group can only ever touch
  family A's data, even though she is also a member of family B.
- Lets a **family have many members** (replaces the flat `SENDER_MAP` dict).
- Stores `display_name` per membership (what `SENDER_MAP`'s value was) so logs
  read "Mom"/"Dad" exactly as today (`logged_by`, `agent/pipeline.py:78`).

**Onboarding sets roles.** During setup, each speaking caregiver auto-registers
as a member; the flow asks (or infers) their role. Role is currently cosmetic
(it colors `logged_by` and voice), but the enum is in place for future
role-based capabilities (e.g. only a parent can trigger erasure).

**Migration note.** Today `logged_by` is resolved from `SENDER_MAP` in two
places (`agent/telegram_bot.py:121`, `agent/pipeline.py:78`). Both move to a
single `repository.resolve_member(family_id, user_id) -> Membership | None`.

---

## 8. Dimension 3 — Session & data isolation

### 8.1 Data isolation (the hard boundary)

**Repository constructed with `family_id`.** The central mechanism. Instead of a
free-floating `Database` with methods that take `baby`/`chat_id`
(`agent/db.py`), the worker constructs a `FamilyRepository(family_id)` once per
message. Every method on it injects `family_id` into the SQL. A query physically
cannot omit the tenant filter because the value lives on the repository instance,
not in the call signature.

```python
# sketch — not final code
class FamilyRepository:
    def __init__(self, backend: StorageBackend, family_id: UUID) -> None:
        self._b = backend
        self._fid = family_id

    def insert_event(self, *, baby: str, logged_by: str, args: LogEventArgs) -> StoredEvent:
        # family_id is bound from self._fid, never from the caller/LLM
        return self._b.insert_event(self._fid, baby=baby, logged_by=logged_by, args=args)
```

**Postgres RLS as defense in depth.** Each transaction begins with
`SET LOCAL app.current_family_id = $fid`. Even a hand-written query that *forgot*
the `WHERE family_id` clause returns zero foreign rows because the RLS policy
filters them out. This is the "two independent locks" property: a single
application bug is not a breach. Argued mandatory in §4.4.

**Isolation test (must exist, must be in CI).** A test that:
1. Creates family A and family B, inserts an event for each.
2. Through the *repository* (not raw SQL), asserts A's repository returns only
   A's rows for every read method, and that writes land under A's `family_id`.
3. Through *raw Postgres with RLS on*, sets `app.current_family_id` to A and
   asserts B's rows are invisible even to a deliberately tenant-blind
   `SELECT * FROM events`.
4. A negative test: a query that *omits* the repository filter still returns
   nothing for the other tenant (proves RLS, not just the repo, is doing work).

This is the analog of the existing authorization-boundary tests
(`tests/test_telegram_bot.py`) and is the single most important new test.

### 8.2 Conversational session isolation

`working_memory` is keyed per `(family_id, chat_id)` (§4.3). The LLM context for
a chat is built only from that chat's rows. Two families never share context.

**Per-chat serialization.** Today a per-chat `asyncio.Lock`
(`agent/pipeline.py:59-66`) ensures one message at a time per chat so concurrent
caregivers don't race the read-modify-write on working memory / Obsidian. We keep
this exact guarantee and make it portable across deployment modes:

- **Single process:** `asyncio.Lock` keyed by `chat_id` (unchanged).
- **Multi-process (Phase 4):** the queue is **partitioned by `chat_id`**, so all
  messages for a chat land on one worker → ordering for free, and a **Redis lock**
  guards against the rare cross-worker overlap during rebalancing.

The lock interface (`deps.chat_lock(chat_id)`) stays; only its implementation
swaps. That is the seam.

---

## 9. Dimension 4 — SQLite → Postgres

**Why migrate — and why *not* for the reason you'd guess.** The driver is the
**multi-process ceiling**, not row count. SQLite with WAL and a single connection
(`agent/db.py:175`) handles a single family's volume forever. But the moment we
need >1 process touching shared state (Phase 4 webhooks/workers), a single
embedded SQLite file is the wrong substrate (writer contention, no network
access, no RLS). Postgres gives us concurrent connections, `timestamptz`, and —
decisively — **Row-Level Security**, which SQLite has no equivalent for.

**Driver: `asyncpg` via SQLAlchemy Core (not the ORM).** Recommendation:
SQLAlchemy **Core** (the expression/`text()` layer) on top of `asyncpg`.
Rationale:

- We keep **explicit, bound-parameter SQL** — matching the project's discipline
  (`CLAUDE.md`: never interpolate; whitelist runtime column names). Core lets us
  write parameterized statements and reuse the existing whitelist approach, while
  giving connection pooling and a clean async session/transaction scope for
  `SET LOCAL app.current_family_id`.
- We avoid the heavy ORM (lazy loading, identity map, implicit queries) which
  would hide exactly the SQL we want to keep auditable for a health-data system.
- `asyncpg` is the fastest mature async Postgres driver and integrates with
  SQLAlchemy Core's async engine.

Acceptable alternative: **raw `asyncpg`** with a thin query module. Simpler
dependency surface, but we hand-roll pooling and transaction helpers. Given the
team already hand-rolls careful SQL, raw `asyncpg` is viable; SQLAlchemy Core
wins on transaction-scope ergonomics for the RLS GUC. **Recommendation:
SQLAlchemy Core + asyncpg.**

**Migrations: Alembic.** None exist today (the schema is a literal string in
`agent/db.py:48` plus an ad-hoc `_migrate_add_column`, `agent/db.py:194`).
Introducing Alembic is **Phase 1 work and applies to both backends conceptually**
(Alembic drives Postgres; the SQLite self-host path gets a parallel, simpler
forward-only migration runner or uses Alembic against SQLite where feasible).
Every schema change from here on ships as a migration with an upgrade and a
tested downgrade.

**`timestamptz` everywhere** on Postgres. The pin-the-zone-from-config rule
(`CLAUDE.md`) moves from a single `TZ` env var to per-family `families.tz`.

**No sharding.** One Postgres instance, RLS-isolated tenants. Sharding is a
non-goal (§1) until the graduation triggers (§17) say otherwise.

**Contained behind the repository.** The SQLite and Postgres implementations
both satisfy a `StorageBackend` protocol (§13). Dual-mode is exactly this seam.

---

## 10. Dimension 5 — Scale (the structural constraint)

**THE key constraint: one consumer per bot token.** Telegram `getUpdates`
long-polling (what `app.run_polling` uses, `agent/main.py:110`) allows **exactly
one consumer per bot token** — a second poller gets `409 Conflict`. So you
**cannot** run N processes long-polling the same bot to scale out. Horizontal
scale *requires* switching to **webhooks**:

```
Telegram → POST /tg/<secret> → stateless Ingest (LB-able)
         → queue (Redis Streams, key = chat_id)
         → worker pool PARTITIONED BY chat_id
```

Partitioning by `chat_id` is doubly valuable: it gives **per-chat ordering and
serialization for free** (all of a chat's messages go to one worker), which is
exactly the property the per-chat lock provides today (§8.2).

**Redis: what it's actually for here.** Not "caching" in the read-through sense —
the working set is tiny. Redis is the **shared coordination substrate** once we
have >1 process:

1. **Distributed per-chat locks** (replacing the in-process `asyncio.Lock`).
2. **Per-family LLM rate-limit & cost caps** — token-bucket / daily counters.
   Critical because the `ANTHROPIC_API_KEY` is *shared* across all families
   (§12); the cap must be shared state, not per-process.
3. **Externalized dedupe window.** Today dedupe is a DB lookup over a time
   window (`find_dedupe_candidate`, `agent/db.py:283`, `dedupe_window_seconds`
   in `runtime.toml`). With multiple workers, a short-lived Redis key
   (`dedupe:<family>:<baby>:<type>:<bucket>`) is the fast idempotency guard;
   the DB query remains the backstop.
4. **Scheduler coordination** (next point).

**Scheduler footgun (must design around).** Proactive slots
(`register_proactive_jobs`, `agent/scheduler.py:141`) and nudges
(`register_nudge_job`, `agent/nudges.py:202`) run on PTB's JobQueue *inside the
process*. If you naively run N processes, **every instance fires the job → every
family gets N duplicate nudges.** Mitigations, layered:

- **Leader election / Redis-locked job slots.** Only the leader runs the
  scheduler tick; or each job-slot acquires a short Redis lock (`SET NX PX`)
  before sending.
- **DB idempotency backstop.** `proactive_state(family_id, chat_id, slot)` and
  `nudge_log` already record sends; the send path checks "already sent in this
  window" transactionally (it does today, per-chat — extend the dedup check to be
  the authority even if two instances race). This is the *correctness* guarantee;
  the lock is the *efficiency* guarantee.

Also note the scheduler must iterate **all families** in the hosted model
(today it reads a single `TELEGRAM_GROUP_ID`, `agent/scheduler.py:90`). That
becomes "for each active family, evaluate slots/nudges" — a per-family loop,
which is another reason to bound it under a leader.

**STRONG RECOMMENDATION: build the seams, run single-process.** For the expected
near-term scale (tens–hundreds of families, single-digit msg/sec), **one async
process on the VM handles everything**: long-poll OR webhook→in-process queue,
in-process workers, in-process scheduler, asyncio locks. We write the code
*against the interfaces* (queue, lock, scheduler-coordinator, rate-limiter) so
that swapping to Redis-backed implementations is a config + wiring change, not a
rewrite. We split **only when the graduation triggers in §17 fire.** Premature
splitting buys duplicate-nudge bugs, distributed-lock bugs, and a bigger attack
surface around the most sensitive data we hold — for no benefit at current scale.

---

## 11. Dimension 6 — Monitoring & observability

**Structured JSON logs with tenant context.** Extend the logging setup
(`_configure_logging`, `agent/main.py:47`) to emit JSON with `family_id`,
`chat_id`, `event` fields. Keep and extend `SecretFilter` (`agent/main.py:28`).
Today the conversation logger (`conv_logger`, `agent/telegram_bot.py:46`) logs
truncated message bodies *locally* — that's acceptable on a self-hoster's own
box but **must be gated off (or hashed) in hosted mode** because message bodies
contain health data.

**Metrics (Prometheus).** Expose `/metrics`. Track at minimum:
messages/sec (per family + global), LLM call latency, **per-family token cost**,
tool-error rate, queue depth (Phase 4), lock wait time, DB pool saturation,
webhook 4xx/5xx (Phase 4). Per-family cost is the abuse/billing signal.

**Tracing (OpenTelemetry).** Trace a message end-to-end through the
**multi-iteration LLM tool loop** (`agent/pipeline.py:118`) — each iteration is a
span, each tool dispatch a child span. This is where latency hides (a 3-iteration
loop is 3 LLM round-trips).

**Health probes.** `/healthz` (process alive) and `/readyz` (DB reachable, Redis
reachable in Phase 4, Telegram webhook registered).

**Alerting.** Error-rate spike, LLM timeout rate, queue backlog (Phase 4),
**cost anomaly / abuse** (a family's token spend spikes), DB connection
exhaustion, **dead scheduler** (no proactive/nudge tick in the expected window).

**Synthetic canary.** A scheduled end-to-end probe: a dedicated "canary family"
in a private test group receives a synthetic message and asserts a correct reply
within SLA. Catches "the whole pipeline is silently broken" that unit tests miss.

**OVERRIDE RULE (GDPR trap — non-negotiable): never send message content or baby
health values to third-party telemetry.** Datadog/Sentry/OTel exporters receive
**IDs and metadata only** — `family_id`, `chat_id`, event *type*, latency, token
counts, error class. Never `note` text, never `amount_ml`/`weight_g` values,
never the raw caregiver message. **Bake content-redaction into the telemetry
layer the same way `SecretFilter` redacts secrets** — a span/log processor that
drops or hashes any field on a denylist before export. Treat this as a first-
class component with its own tests, because a leak here is a health-data breach
to a US sub-processor.

---

## 12. Dimension 7 — GDPR / compliance & data lifecycle

**Lawful basis = explicit consent** for special-category (health) + children's
data. Recorded in `consents` with `policy_version` + `recorded_at` + who clicked.
The consent gate is part of onboarding (§13): no processing of a new group's
messages until a member has accepted the current policy version. Re-consent is
required when `policy_version` changes.

**Data residency.** Postgres + Redis + the VM in an **EU region**. The
sub-processor list (below) must be EU-compatible or covered by SCCs/adequacy.

**Encryption at rest.** Full-disk encryption on the VM; managed Postgres/Redis
encryption-at-rest enabled. (Application-level column encryption for `note`/
profile is an option to evaluate — see §16; it complicates the LLM pipeline,
which needs plaintext to reason.)

**Right to erasure (tested).** Because every tenant table has
`family_id ... ON DELETE CASCADE`, erasure is:
`UPDATE families SET status='pending_erasure'` → background job →
`DELETE FROM families WHERE id = $fid` (cascades to events, working_memory,
profiles, onboarding/proactive/nudge state, memberships, groups, consents,
claim_codes) → purge any derived artifacts (logs, telemetry retention, backups
per retention policy). A `/erase` command (with a confirmation step, parent role)
triggers it. **There must be an automated test that proves a deleted family
leaves zero rows in every table** — the erasure analog of the isolation test.

**Data export / portability.** A `/export` command DMs the requesting member a
machine-readable archive (JSON + CSV) of that family's events and profile.
Generated through the `FamilyRepository`, so it's tenant-scoped by construction.

**Breach process.** Documented runbook: detect (alerting §11) → contain →
assess scope (which families) → notify supervisory authority within 72h if
required → notify affected families. Lives in a new `docs/INCIDENT_RUNBOOK.md`
(not created here).

**Data minimization.** Already strong — the schema stores only care events and a
minimal profile, and audio is never persisted (`agent/telegram_bot.py:182`,
"Audio is never persisted"). Keep it. Cache only `first_name` in `persons` (the
minimum to render `logged_by`).

**Artifacts to produce (legal/product, not code):** Privacy Policy, Terms of
Service, **DPA**, and a **sub-processor list**: Anthropic (LLM inference),
hosting provider (VM), managed Postgres, managed Redis, Telegram (transport).
Flagged for owner in §16 — these gate launch.

---

## 13. Dimension 8 — Onboarding (self-serve, in Telegram)

No web app required. The flow, entirely in the group chat:

1. **Bot added to a group.** First message arrives from an **unknown `chat_id`**
   (no `groups` row). Instead of dropping (today's behavior when `chat_id !=
   TELEGRAM_GROUP_ID`, `agent/telegram_bot.py:94`), the **unknown-chat path**
   triggers.
2. **Consent + setup.** The bot posts a short explainer + the privacy policy
   link and asks a member to accept (inline button or `/accept`). On accept:
   write a `families` row (with `tz`/`locale` defaults, refinable), a `groups`
   row binding `chat_id→family_id`, a `consents` row (`policy_version`,
   timestamp, user), and `persons`/`memberships` rows for the accepting user.
3. **Run the existing onboarding flow.** The current `/setup` state machine
   (`agent/onboarding.py:105`) runs **unchanged in shape** — it already persists
   per-chat onboarding state (`onboarding_state`) and writes a baby profile. It
   just operates through the tenant repository now (state keyed by
   `(family_id, chat_id, baby_key)`).
4. **Members auto-register.** As other caregivers speak, they're added to
   `memberships` with a default role (`caregiver`) they can refine. This replaces
   the manual `SENDER_MAP` editing + restart loop (today's `/whoami` +
   edit-`.env` flow, `agent/telegram_bot.py:583`).

**Self-host note.** The OSS self-hoster can keep the simple path: a single
configured family (from `.env` or a single `families` row), no consent gate
required (they're the data controller for their own family). The unknown-chat
onboarding path is primarily a hosted-mode feature; in self-host it can be
disabled so a stray group can't auto-provision.

---

## 14. Dimension 9 — Cost & abuse controls

**The problem:** one `ANTHROPIC_API_KEY` pays for *everyone* (`agent/config.py:46`,
`build_provider`, `agent/llm.py:171`). Without caps, one abusive or runaway
family can run up the operator's bill or exhaust rate limits for all.

**Controls:**

- **Per-family rate limit** (messages/min) and **daily token/cost cap**, enforced
  *before* the LLM call in the pipeline. State in Redis (Phase 4) / in-process
  (Phase 1–3). When a family hits the cap, the pipeline **degrades gracefully**:
  a polite "we've hit today's limit, try again tomorrow" reply, no LLM call. This
  is config-driven — add `[cost]`/`[limits]` to `runtime.toml` per `CLAUDE.md`'s
  "tuning in TOML" rule.
- **Abuse detection.** Sudden token-spend spike, message-rate spike, or
  repetitive-content floods → alert (§11) and optionally auto-`suspend` the
  family (`families.status='suspended'`).
- **Bound the tool loop** (already done: `max_tool_iterations`,
  `agent/config.py:434`) — caps LLM calls per message at the source.
- **Cost attribution.** Record per-family token usage (from the Anthropic
  response usage block) as a metric (§11) and optionally a `usage` table for
  billing later. (No billing system now — non-goal — but capture the data.)

**Trade-off.** Per-family caps need shared counters to be correct under
multiple workers (hence Redis in Phase 4). In single-process mode an in-memory
counter is exact and free; the interface is identical, so this is a swap, not a
rewrite.

---

## 15. Dual-mode strategy (one codebase, two backends)

**The seam: a `StorageBackend` protocol + a `FamilyRepository` over it.**

```python
class StorageBackend(Protocol):
    """Tenant-scoped persistence. Two impls: SQLite (self-host), Postgres (SaaS)."""
    async def insert_event(self, family_id: UUID, *, baby: str, ...) -> StoredEvent: ...
    async def daily_summary(self, family_id: UUID, baby: str, day: date, ...) -> list[StoredEvent]: ...
    # ... one method per existing Database method, all taking family_id first ...
```

| Concern | Self-host (OSS) | Hosted (SaaS) |
|---|---|---|
| Backend | `SqliteBackend` (today's `agent/db.py`, +`family_id`) | `PostgresBackend` (SQLAlchemy Core + asyncpg) |
| Tenants | Exactly one family (a single `families` row) | Many families |
| Isolation | Repository filter (RLS N/A on SQLite) | Repository filter **+ RLS** |
| Obsidian | **ON** (`ObsidianWriter`, `agent/obsidian.py`) | **OFF** (no vault; DB is the record) |
| Transport | Long-polling (`run_polling`) | Webhook (Phase 4) / polling (earlier) |
| Redis | Not used (asyncio locks/counters) | Used in Phase 4 |
| Consent gate | Optional (self = controller) | Required |
| Config source | `.env` + `config/*.toml` | DB (`families`) + `config/*.toml` |

**What's shared (the majority):** the pipeline (`agent/pipeline.py`), tools +
validation (`agent/tools.py`, `agent/models.py`), prompts/voice
(`agent/prompts.py`, `config/voice.toml`), insights/nudges/scheduler logic
(`agent/insights.py`, `agent/nudges.py`, `agent/scheduler.py`), the LLM provider
abstraction (`agent/llm.py`). These already take their dependencies via
`PipelineDeps` (`agent/pipeline.py:43`) and `ToolContext` (`agent/tools.py`), so
threading a `FamilyRepository` through is a constructor change, not a redesign.

**What differs (isolated to the edges):** the backend impl, whether Obsidian is
wired, transport, and whether consent/onboarding-for-unknown-chats is active. A
single `DEPLOYMENT_MODE` (`self_host` | `hosted`) config flag selects the wiring
in `build_deps` (`agent/main.py:64`).

**Obsidian in hosted mode.** Dropped. The `ObsidianWriter` becomes optional in
`PipelineDeps`/`ToolContext` (it's already a discrete dependency). In hosted
mode it's `None` and the tool layer skips the mirror. This is a clean seam
because Obsidian writes already go through one object.

---

## 16. Risks & open questions (need owner decision)

1. **Anthropic as a sub-processor for EU health/children's data.** Is a US LLM
   provider acceptable under the chosen GDPR posture, with a DPA + SCCs? Or do we
   need an EU-resident inference path (the `OllamaProvider` seam, `agent/llm.py`,
   already allows a self-hosted EU model)? **This gates launch and may force an
   architecture choice (managed EU inference vs. self-hosted model on the VM).**
2. **Legal artifacts.** Privacy Policy, ToS, DPA, sub-processor list, and the
   consent copy/version scheme must exist before onboarding real families. Who
   produces these? They are launch-blocking.
3. **Application-level encryption of `note`/profile.** Disk + DB encryption-at-
   rest is baseline. Do we additionally need per-column app-level encryption?
   It conflicts with the LLM needing plaintext context and complicates export.
   Recommendation: rely on at-rest encryption + strict access control + RLS for
   v1; revisit if a DPIA demands more.
4. **One bot token vs. per-tenant bots.** We assume one shared bot. If the
   product later wants white-labeled bots per family, that changes the ingest
   topology (multiple tokens, multiple webhooks). Confirm one-bot is the
   long-term intent.
5. **Backup residency & retention vs. erasure.** Right-to-erasure must reconcile
   with backup retention (a deleted family may persist in backups until rotation).
   Define the retention window and document it in the privacy policy.
6. **Local conversation logging in hosted mode.** Today `conv_logger` writes
   truncated message bodies (`agent/telegram_bot.py:63`). Confirm it is fully
   disabled (or hashed) in hosted mode — it's health data at rest in logs.

---

## 17. Graduation triggers (when to add machinery)

Run single-process until a trigger fires. Each trigger names the metric and the
machinery it unlocks.

| Trigger (sustained, not spiky) | Add this machinery |
|---|---|
| Single process CPU > ~70% sustained, OR event-loop lag p95 > 250ms, OR message handling p95 latency degrades | **Webhooks + in-process queue → worker concurrency** (still one process, more concurrency) |
| One process can't keep up even saturated, OR you need zero-downtime deploys / HA | **Split to multiple worker processes** → requires **webhooks**, **Redis locks**, **chat_id-partitioned queue (Redis Streams)**, **scheduler leader election** |
| Telegram `getUpdates` 409s / you need >1 ingest | **Webhooks** (mandatory before any multi-process) |
| Per-family cost caps must hold across processes | **Redis-backed counters** (replace in-process) |
| Proactive/nudge duplicates observed under multi-process | **Redis-locked job slots + DB idempotency as authority** |
| Postgres connection pool saturation, OR write contention | Tune pool / read replicas (still **no sharding**) |
| Postgres single-instance capacity genuinely exceeded (very high family count) | *Then* consider tenant sharding by `family_id` — explicitly deferred (§1) |

**Do NOT build yet (and why):**

- **Web dashboard / rich portal** — onboarding is in-Telegram; a web app is
  extra attack surface around health data for marginal value now.
- **Kubernetes / autoscaling** — Docker Compose on a VM is sufficient; k8s is
  operational overhead with no payoff at this scale.
- **Multiple bot tokens / bot sharding** — one bot serves many groups fine.
- **Database sharding** — RLS-isolated single Postgres covers the foreseeable
  family count; sharding is premature complexity.
- **Multi-process workers / Redis** — until a §17 trigger fires, this only adds
  distributed-systems bugs (duplicate nudges, lock races) around sensitive data.

---

## 18. Phased migration roadmap

Each phase: **goal · concrete changes (by file/module) · what stays
single-process · exit criteria · risks.** Cross-cutting (observability §11,
compliance §12) is threaded through, not deferred to the end.

### Phase 1 — Tenant-aware refactor (no behavior change for the existing family)

- **Goal.** Introduce the tenant model and the repository seam *without*
  changing how the single existing family experiences the bot. Everything still
  single-process, still SQLite, still long-polling, Obsidian still on.
- **Changes.**
  - Add **Alembic** (or a forward-only migration runner) — replaces the literal
    `_SCHEMA` string and `_migrate_add_column` (`agent/db.py:48,194`).
  - New tables: `families`, `groups`, `persons`, `memberships`, `consents`,
    `claim_codes`. Add `family_id` to `events`, `working_memory`,
    `baby_profiles`, `onboarding_state`, `proactive_state`, `nudge_log` (§4.3).
  - **Backfill migration:** create one `families` row from the existing `.env`
    (`TZ`→`families.tz`), one `groups` row (`TELEGRAM_GROUP_ID`→`groups.chat_id`),
    `persons`/`memberships` rows from `SENDER_MAP`, and stamp every existing row
    with that `family_id`.
  - Introduce `StorageBackend` protocol + `SqliteBackend` (refactor of today's
    `Database`) + `FamilyRepository(family_id)` (§8.1, §15). Thread it through
    `PipelineDeps` (`agent/pipeline.py:43`) and `ToolContext` (`agent/tools.py`).
  - Rewrite `authorize()` (`agent/telegram_bot.py:83`) to resolve
    `chat_id→family_id` and membership from the repository (semantics unchanged;
    source of truth moves from `.env` to DB).
  - Make `ObsidianWriter` an optional dependency selected by `DEPLOYMENT_MODE`.
  - **Observability seed:** structured JSON logs with `family_id`; keep
    `SecretFilter`; add a content-redaction processor stub.
- **Stays single-process.** Everything. No Postgres yet, no Redis, no webhooks.
- **Exit criteria.** Existing family works identically. **Cross-tenant isolation
  test** (§8.1) passes against SQLite (repository-filter half). Authorization
  tests updated and green. `ruff`/`mypy --strict`/`pytest` all pass.
- **Risks.** Backfill correctness (mitigate: dry-run + row counts). Widest-blast
  refactor — do it behind the repository interface to keep call sites stable.

### Phase 2 — Self-serve onboarding + consent

- **Goal.** A new group can add the bot and provision itself with recorded
  consent — the SaaS entry path — still on SQLite/single-process for dogfooding.
- **Changes.**
  - **Unknown-chat path** (§13): replace silent-drop with the consent/onboarding
    flow; write `families`/`groups`/`consents`/`memberships`.
  - Consent UI (inline button / `/accept`), `policy_version` scheme, re-consent
    on version bump.
  - Member auto-registration replaces `/whoami`+`.env` editing
    (`agent/telegram_bot.py:583`).
  - `/export` and `/erase` commands (tenant-scoped via repository) + the
    **erasure test** (§12) and an export test.
  - Supergroup-migration handling + `/link <claim_code>` recovery (§6).
- **Stays single-process.** Yes.
- **Exit criteria.** A fresh test group self-onboards end-to-end with a recorded
  consent row; `/export` returns that family's data only; `/erase` leaves zero
  rows (proven by test); supergroup migration preserves data.
- **Risks.** Consent flow UX in a group chat; double-onboarding races (mitigate:
  unique `groups.chat_id`, idempotent provisioning).

### Phase 3 — Postgres swap (hosted backend) + RLS

- **Goal.** Stand up the hosted backend: managed Postgres in EU, RLS on, app on
  a single VM via Docker Compose. Self-host stays on SQLite.
- **Changes.**
  - `PostgresBackend` (SQLAlchemy Core + asyncpg) implementing `StorageBackend`.
  - Alembic migrations target Postgres; **RLS policies** (§4.4) + non-owner app
    role + `SET LOCAL app.current_family_id` per transaction.
  - `timestamptz` columns; per-family `tz` wired into the pipeline (replaces the
    global `TZ`, `agent/config.py:59`).
  - Docker Compose: app + (managed) Postgres; full-disk + DB encryption-at-rest;
    EU region.
  - **Observability:** Prometheus `/metrics`, `/healthz` + `/readyz`, OTel
    traces with **content redaction enforced**, alerting wired.
  - The **RLS half** of the isolation test (§8.1) now runs against Postgres.
- **Stays single-process.** Yes — still long-polling or a single in-process
  webhook handler; no Redis, no worker pool.
- **Exit criteria.** Full isolation test passes on Postgres *with RLS proven*
  (the tenant-blind query returns nothing for the other tenant). Health/ready
  probes green. Telemetry confirmed content-free (a test asserts no denied field
  is exported). Self-host SQLite path still green.
- **Risks.** RLS misconfiguration (app connecting as owner/superuser bypasses
  it) — mitigate with `FORCE ROW LEVEL SECURITY` + a test that runs as the app
  role. timestamptz/ISO parity bugs between backends — covered by shared
  repository tests run against both.

### Phase 4 — Webhooks + queue + Redis (**only when §17 triggers fire**)

- **Goal.** Horizontal scale: multiple worker processes. **Triggered by metrics,
  not by schedule.**
- **Changes.**
  - Switch ingest to **webhooks** (`setWebhook` with a secret token); stateless
    ASGI ingest behind an LB.
  - **Redis**: per-chat distributed locks (replace asyncio lock), per-family
    cost/rate counters (replace in-process), dedupe window key, **scheduler
    leader election / job-slot locks**.
  - **Queue** (Redis Streams) **partitioned by `chat_id`**; worker pool consumes
    per-partition for ordering (§8.2, §10).
  - Scheduler loops over **all active families** under the leader (§10).
- **Stays single-process?** No — this is the split. But only the *implementations*
  behind the queue/lock/limiter/scheduler interfaces change; the pipeline,
  tools, validation, and repository are untouched.
- **Exit criteria.** N workers process without duplicate nudges (proven), per-
  chat ordering preserved, cost caps hold across processes, no `409` from
  Telegram. Load test sustains target throughput.
- **Risks.** The classic distributed-systems failures — duplicate nudges, lock
  expiry races, partition rebalancing reordering. This is precisely why it's last
  and trigger-gated.

### Cross-cutting (all phases)

- **Observability** seeded in P1, completed in P3, extended in P4 (queue depth).
- **Compliance**: consent in P2; residency/encryption/erasure-export in P2–P3;
  legal artifacts (§16) before onboarding *real* (non-test) families.
- **Tests accompany every change** (`CLAUDE.md`).

---

## 19. Testing strategy

- **Cross-tenant isolation test (flagship, §8.1).** Repository-filter half
  (P1, SQLite + Postgres) and RLS half (P3, Postgres). Includes the negative
  test: a deliberately tenant-blind query returns nothing for the other tenant.
  This is the health-data leak guard and must be in CI.
- **Authorization-boundary tests.** Port the existing
  `tests/test_telegram_bot.py` auth tests to the new `chat_id→family_id→
  membership` flow: unknown chat → onboarding (not pipeline); known chat +
  unknown sender → silent reject; member of family B messaging in family A's
  group can touch only A. Reject paths must remain silent + content-free logs.
- **Migration tests.** Alembic upgrade/downgrade round-trips; the P1 backfill
  migration verified by row counts and a spot-check that the existing family's
  data is intact and correctly stamped with `family_id`.
- **Erasure test (§12).** After `/erase`, assert zero rows for the family across
  every table; assert other families untouched.
- **Export test.** `/export` returns exactly one family's data, machine-readable,
  no cross-tenant bleed.
- **Dual-backend parity tests.** Run the shared `StorageBackend` contract test
  suite against *both* `SqliteBackend` and `PostgresBackend` (timestamp parity,
  query semantics).
- **Telemetry redaction test (§11).** Assert that no denylisted field (message
  content, `note`, `amount_ml`, `weight_g`, raw text) reaches an exporter —
  the analog of the `SecretFilter` tests.
- **Scheduler idempotency test (P4).** Simulate two instances firing the same
  slot; assert exactly one send (DB idempotency authority).
- **Keep the hermetic LLM stub** (`agent/stub_llm.py`) so the pipeline tests stay
  offline and deterministic, as today.

---

## 20. Summary of opinionated choices

- **`family_id` UUID as the tenant key; `groups` as a replaceable access channel.**
  Survives Telegram id churn without losing health data.
- **Repository constructed with `family_id` + Postgres RLS** — two independent
  isolation layers; one bug is not a breach. RLS is mandatory, not optional.
- **SQLAlchemy Core + asyncpg + Alembic** — keeps bound-param discipline and
  auditable SQL; no heavy ORM hiding queries.
- **Build the seams, run single-process** until §17 triggers fire. The hardest
  constraint (one consumer per bot token) means scale-out = webhooks + queue +
  chat_id-partitioned workers, deferred to Phase 4.
- **Dual-mode via one `StorageBackend` seam**; Obsidian is an optional edge
  dependency, off in hosted mode.
- **Content-redaction baked into telemetry** like `SecretFilter` does for
  secrets — a GDPR trap if missed.
- **Per-family cost caps on the shared API key**, config-driven, with graceful
  degradation and abuse auto-suspend.
```

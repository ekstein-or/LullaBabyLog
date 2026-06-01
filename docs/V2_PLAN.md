# LullaBot v2 — Product, UX & Technical Plan

*Status: proposal for review. Authored 2026-06-01. Informed by a code review of
v2.4, competitive/domain research, and conversational-UX research. Decisions in
this doc reflect the operator's explicit steer (see "Guiding constraints").*

---

## Implementation status (2026-06-01)

Shipped on branch `feat/v2-insights-and-voice` (all behind the existing quality
gate — ruff, `mypy --strict`, pytest ≥80% cov, bandit, pip-audit):

- ✅ **Pillar A — on-demand intelligence:** `agent/insights.py` engine +
  `query_log` metrics `handoff`, `time_awake`, `next_nap`, `next_feed`,
  `hydration`, all config-driven via `config/insights.toml`.
- ✅ **Pillar B — gentle nudges:** `agent/nudges.py`, off by default, fully
  TOML-tunable (quiet hours, per-day ceiling, min-gaps, per-rule enable).
- ✅ **Pillar C — human feel:** voice `2.5` (phrasing variation, anti-apology /
  anti-hallucination rules, insight-query guidance, new few-shots). The typing
  indicator was already present in `telegram_bot.py`.
- ✅ **Pillar D — checkup export + hydration read:** `/checkup` command +
  `agent/summaries.py`; hydration low-count escalation with an insufficient-data
  guard so a logging gap never false-alarms.
- ⏸️ **Deferred pending owner sign-off — distress acknowledgment (Pillar C #7):**
  intentionally NOT shipped. It changes the bot's silence contract and brushes
  the medical-out-of-scope boundary, so it needs an explicit go before building,
  even off-by-default.
- ⏸️ **Daily-note topline (Pillar D #1):** skipped — it fights the incremental
  append design for modest value; the full daily summary is already available on
  demand and `/checkup` covers the aggregate view.

---

## 0. TL;DR

LullaBot v1 is a genuinely well-built logger: tight security boundaries, Pydantic
validation on all model output, atomic Obsidian writes, per-chat locking, prompt
caching, EN/HE bilingual voice, a silence engine, onboarding, and fixed-time
check-ins. It does one thing — turn "fed her 120 at 3" into a clean row + a note —
and does it carefully.

**v2 is not a rewrite and not a schema expansion.** It is the jump from *"a careful
logger"* to *"the calm, competent presence that holds the log so you don't have
to."* Almost all of that value comes from being **smarter on the data already
stored** and **warmer in how it talks** — both driven from `config/*.toml`, not
hardcoded.

The headline: a market full of form-tap SaaS apps that *trigger parental anxiety*
and *get multi-caregiver sync wrong*. LullaBot's structural advantages — **zero-
friction natural language**, a **conflict-free shared group as the single source of
truth**, and **private/self-hosted data** — are exactly the things competitors
can't easily copy. v2 doubles down on all three.

---

## 1. Guiding constraints (operator decisions)

These are fixed inputs to the plan, not open questions:

1. **Keep the schema minimal.** No new event types (no temperature, meds, pumping,
   solids, or stool-color columns). Stay with `feed / diaper / sleep_start /
   sleep_end / weight / note`. v2 value = intelligence + voice, not new categories.
2. **On-demand intelligence:** rich NL answers when asked. Never medical advice;
   **always suggest verifying health concerns with a pediatrician.**
3. **Gentle, data-driven nudges:** factual reminders (e.g. "no wet diaper logged in
   ~6h"), **fully product-tunable from config** — enable/disable, thresholds,
   timing, copy. Not a code-baked behavior.
4. **Everything tunable lives in TOML**, per the CLAUDE.md non-negotiable. Code
   ships *mechanism*; `config/*.toml` ships *policy*.
5. **Surfaces:** richer chat + Obsidian (daily note, a weekly note, a doctor-visit
   export). No web dashboard. Charts optional/later.
6. **Context:** a real newborn (0–3mo), dual-caregiver. Optimize for 3am, one-
   handed, sleep-deprived, and partner handoff.

### Explicit non-goals for v2
- New event categories / DB columns (deferred — see §9 "Parking lot").
- Growth percentile *analysis* (display-only, if ever — still out of scope here).
- Web/mobile UI, charts-as-a-requirement, voice-audio input.
- Any feature that turns the bot into a clinical advisor.

---

## 2. Strategy & north star

**North-star statement:** *Two tired parents should be able to run their entire
newborn log by talking to the group the way they'd talk to each other — and trust
that LullaBot quietly keeps it accurate, answers what they ask, gently flags what
they'd want flagged, and never makes them feel judged or anxious.*

**Three moats, and how v2 reinforces each:**

| Moat | v1 today | v2 reinforcement |
|---|---|---|
| Zero-friction input | NL logging in Telegram (market-unique) | Add **NL *output*** — rich queries & handoff answers. The other half of "frictionless at 3am." |
| Conflict-free dual-caregiver truth | Shared group = single source; per-chat lock | **Handoff snapshot**, attribution everywhere, near-simultaneous-log coordination. Turn Nara's #1 complaint (sync bugs) into our headline strength. |
| Private / self-hosted | Local SQLite + vault, Ollama option | Keep. All new intelligence runs **locally over SQLite** — no new data leaves the machine. Market this. |

**Anti-strategy (what kills baby trackers):** research is unambiguous that apps get
abandoned when they (a) create logging fatigue, (b) amplify anxiety by surfacing
deviations from "normal," and (c) pull parents into a phone/scroll loop at night
(one study: ~45 min/night of lost sleep). Every v2 feature is judged against:
*does this reduce friction and reassure, or add a task and a worry?*

---

## 3. Product pillars

### Pillar A — On-demand intelligence (ask anything about the log)

All of these are **reads over existing SQLite** + the profile's DOB. No schema
change. They extend the existing `query_log` tool with new metrics and a richer
answer style.

| Capability | Example | Data needed | Effort |
|---|---|---|---|
| **State / "last X"** | "when did she last eat?" "last poop?" | `find_last_event` (exists) | XS |
| **Handoff snapshot** | "where are we?" "status?" | last feed/sleep/diaper (exists) | S |
| **Hydration read** | "how many wet diapers today?" | count diapers by kind/day | S |
| **Time-awake / wake window** | "how long has she been awake?" | last `sleep_end` + DOB + wake-window table (config) | M |
| **Predicted next nap/feed** | "when's her next nap likely?" | wake-window table + recent intervals | M |
| **Trends on request** | "how's sleep this week?" | aggregate over N days | M |

**Design rules (non-negotiable for this audience):**
- **Descriptive, never evaluative.** "5h total last night, 4h45m the night before" —
  never "she slept well" / "that's good" / "on track."
- **Numbers come only from tool results**, never the model's memory (hallucination
  guard for health data).
- **Predictions are suggestions, framed softly** ("next nap likely ~15:40 — she's
  been up about 75 min"), to avoid the documented "obsessing over the schedule"
  trap that makes parents quit Huckleberry-style apps.
- **Health-adjacent answers carry a configurable verification disclaimer** (see
  Pillar D).

### Pillar B — Gentle, data-driven nudges (config-gated)

This is the one place v2 *adds* proactive behavior beyond today's fixed-time
check-ins — and it must be done with discipline, because this is exactly where
competitors trigger anxiety.

**The reconciliation with the existing rule.** `voice.toml` currently says *"Never
pattern-spot unprompted."* That rule stays for **judgments** ("you seem stressed",
"you've been feeding more this week"). Nudges are a **narrow, factual exception**:
reminders of *logged facts against an operator-set threshold*, never an
interpretation. "No wet diaper logged in ~6h" is a fact + a number; "she's not
drinking enough" is a judgment and stays banned.

**Every nudge is a config row.** Mechanism in code, policy in TOML. Each nudge
defines: a trigger (metric + threshold), a daytime window (never at night unless
explicitly allowed), a min-interval so it can't repeat, on/off, and EN/HE copy.

Candidate nudges (all **off by default**, operator opts in):
- **Hydration reminder** 🔴 — if no `diaper(wet|both)` in *N*h during the day:
  "Haven't seen a wet diaper logged since 09:10 — worth a check." (Safety-relevant;
  see Pillar D for the &lt;3-in-24h escalation copy.)
- **Feed gap** — if no feed in *N*h (newborn default e.g. 3.5h, daytime):
  "~3.5h since the last feed (11:00)." Pure fact, no "should."
- **Wake-window approaching** — "she's been up ~75 min — nearing her usual window."
- **Long-nap FYI** — optional, for the "is she still down?" parent.

**Hard guardrails (enforced in code, tuned in config):**
- Quiet hours (default 22:00–07:00): no nudges. Newborns wake at night; a nudge
  then is hostile.
- Rate-limit: at most *K* nudges/day total, min gap between any two.
- A nudge **suppresses itself** the moment the relevant event is logged.
- A nudge is a fact + an offer, never a command or a worry.
- Reuses the existing `proactive_state` table + `decide_*` pure-function pattern so
  it stays unit-testable without a JobQueue.

### Pillar C — Human feel (the "is there a person in here?" pillar)

The voice config is already top-tier (terse implicit confirmations, no corporate
"Got it," time-of-day calibration, emoji whitelist, silence discipline, meta-leak
guards). v2 closes the last gap between *terse-and-correct* and *feels-like-a-person*.

1. **Phrasing variation pool — highest-leverage change.** A parent who logs 8–12
   feeds/day currently sees the *same sentence shape* dozens of times → robotic.
   Replace the single deterministic template per type with a small **array of
   sanctioned variants** the layer rotates through (never repeat the immediately-
   previous one). This constrains the LLM to vary *within bounds* instead of either
   drifting or settling on one phrasing. All variants remain implicit confirmations.
2. **Handoff snapshot** (also Pillar A) — the digital "she ate at 2, slept till 1:30,
   clean diaper." The single most human dual-caregiver moment.
3. **Earned warmth — milestone moments.** Trigger only on *objective firsts derived
   from the log* (e.g. "first time past 5 kg ⚖️"), once, daytime, one line, factual
   — never "what a big strong boy! 🥰" (toxic positivity + banned emoji + implied
   medical claim). Operator-toggleable.
4. **Two new `never_do` lines** to close documented LLM failure modes in a warm
   register: (a) *never say "sorry"/"I apologize"; on failure state the fact + next
   step*; (b) *all numbers/times come only from tool results — never estimate or
   recall them yourself.*
5. **Typing indicator** — send Telegram `chat_action="typing"` as soon as a message
   passes the auth filter, clear when the reply (or silence) is decided. Removes the
   "is it broken?" double-send, especially on slower local Ollama.
6. **Persona** — keep the single warm-paragraph persona (it's the right shape). Only
   give it room to vary (#1) and a few earned moments (#3).
7. **Optional, off-by-default distress acknowledgment** — *judgment call flagged for
   you* (§8 Q1). If a caregiver writes something clearly distressed and out-of-
   domain ("I can't do this anymore"), today's rule produces silence, which can feel
   cold at the worst moment. Option: one brief, warm, **non-clinical, non-advice**
   acknowledgment ("I hear you — that sounds really hard. I'm just here for the log,
   but I'm here."). Must never escalate to advice; off unless the operator opts in.

### Pillar D — Richer Obsidian + doctor-visit export + safety reads

1. **Daily note topline (factual only).** Add a counts-only summary line to the
   existing daily note: "6 feeds (750 ml) · 4 changes (3 wet) · 3 naps (4h 30m)."
   No adjectives, no evaluation.
2. **Weekly note.** A rolled-up note (feeds/day, total sleep/night, growth deltas,
   diaper counts) generated on a schedule — descriptive trends, no judgment.
3. **Doctor-visit export** — a `/checkup` command (or NL "summarize the last week
   for the doctor") producing a clean, pediatrician-shaped markdown summary for a
   date range: feeds/day & volumes, wet/dirty counts, sleep totals, weight/height
   trend from the growth log. This is a paid feature in competitors; it's a natural
   fit for our markdown surface and uses only existing data.
4. **Hydration safety read** 🔴 — *the highest safety-value, lowest-cost feature.*
   Diaper-count-as-hydration is real clinical signal (target ≈6+ wet/day from day 5;
   &lt;3 wet/24h is a dehydration red flag). Surface it **descriptively** in the daily
   topline ("3 wet so far") and, when a configurable floor is crossed, append a
   **bounded, non-diagnostic verification nudge** — copy lives in config, e.g.
   "That's on the low side for a full day — if it stays low, worth a call to your
   pediatrician." Never diagnoses; always points to a human clinician.

**Safety framing rule (applies across A/B/D):** any health-adjacent surface is
*reassuring, bounded, and explicitly non-diagnostic.* A single configurable
`disclaimer`/`verification` string is reused everywhere so tone stays consistent and
the operator can tune or translate it in one place.

---

## 4. The technical heart: a config-driven Insights Engine

The unifying architectural idea that makes "stay minimal but get much smarter,
all tunable in config" real:

```
                 ┌─────────────────────────────────────────┐
   SQLite ─────► │  agent/insights.py  (pure, deterministic) │
   profile ────► │  - reads events + profile                 │ ──► structured facts
   config ─────► │  - applies config thresholds/tables       │     (numbers, deltas,
                 │  - returns FACTS, never prose/judgment     │      flags, predictions)
                 └─────────────────────────────────────────┘
                                   │
              ┌────────────────────┼─────────────────────┐
              ▼                    ▼                     ▼
        query_log tool        nudge scheduler        Obsidian writer
        (on-demand)           (proactive, gated)     (daily/weekly/export)
```

- **`agent/insights.py`** — new pure module. Functions like
  `wake_window(profile, now) -> timedelta`, `hydration_status(baby, day) ->
  HydrationFact`, `predict_next_nap(...) -> Prediction`, `handoff_snapshot(...) ->
  Snapshot`. **No prose. No I/O beyond the injected `Database`.** Returns typed
  dataclasses/Pydantic. This is where wake-window tables, hydration thresholds, and
  prediction logic live — *read from config*, computed in code.
- **`config/insights.toml`** (new) — the policy surface:
  ```toml
  [wake_windows]            # minutes, by age bucket in weeks
  "0-4"   = [30, 60]
  "5-8"   = [45, 90]
  "9-12"  = [60, 120]
  # ...

  [hydration]
  target_wet_per_day = 6
  low_wet_floor      = 3          # below this in 24h → escalated verification copy
  read_enabled       = true

  [disclaimer]
  verify_en = "I'm just the log — for anything health-related, check with your pediatrician."
  verify_he = "אני רק היומן — לכל דבר רפואי כדאי להתייעץ עם רופא הילדים."

  [[nudges]]
  name        = "hydration"
  enabled     = false
  metric      = "hours_since_wet_diaper"
  threshold_h = 6
  window      = "07:00-21:00"
  min_gap_h   = 4
  copy_en     = "Haven't seen a wet diaper logged since {since} — worth a check."
  copy_he     = "לא נרשם חיתול רטוב מאז {since} — אולי כדאי לבדוק."
  # ... more nudge rows
  ```
- The three consumers (tool, scheduler, writer) call the **same** engine, so a fact
  ("she's been awake 80 min") is computed once and phrased per surface. Voice/phrasing
  stays in `voice.toml`; *numbers/policy* in `insights.toml`; *mechanism* in code.

**Why this shape:** it satisfies "config not code" literally (a PM can add a nudge or
retune a threshold by editing TOML + restarting), keeps the LLM away from arithmetic
(hallucination guard), and is trivially unit-testable (pure functions + fixed clock,
matching the existing `decide_slot_fire` / `Clock` patterns).

---

## 5. Bringing the agent to June-2026 standards

The pipeline is a clean tool-calling loop with working memory and prompt caching —
solid. To be unambiguously current:

1. **Eval harness (most important).** You already have `test_golden_voice.py` and a
   `stub` provider — extend this into a real **behavioral eval suite**: a corpus of
   (message → expected tool-call / expected silence / expected answer-shape) cases,
   incl. EN/HE, 3am vs daytime, corrections, idle chatter, the new nudge/insight
   intents, and **prompt-injection probes** (the `<safety>` block deserves explicit
   red-team cases). Run it in CI. This is what lets you change the voice config
   confidently — the #1 risk when iterating on tone.
2. **Structured observability.** A per-turn structured log record (already partly
   there via `conv_logger`): latency, provider, model, tokens, cache-hit, tools
   invoked, silence/not, voice `version`. Lets you see regressions and cost. No PII
   beyond what's already logged; keep the secret-scrub filter.
3. **Insight/nudge as typed tools.** Keep the model's surface tiny and typed; do
   *not* let the model compute insights — it calls `query_log`, the engine computes.
   This is the 2026-correct "thin model, fat deterministic tools" pattern for
   anything involving numbers or safety.
4. **Context discipline.** Working memory is char-budgeted today; consider a small
   structured "current state" header (last feed/sleep/diaper times) injected into the
   prompt tail from the engine, so the model answers "when did she last eat?" without
   a tool round-trip when it's cheap — *optional*, measure first.
5. **Model routing already exists** (Claude/Ollama). Document a recommended local
   model + the latency expectations, and make the typing indicator (Pillar C #5)
   cover the Ollama-latency case.
6. **Versioned config + changelog.** `voice.toml` already has `version`; give
   `insights.toml` one too and log both per turn for regression tracing.

---

## 6. Phased roadmap

Sequenced by value-to-effort and risk. Each phase is independently shippable and
ships with tests (per CLAUDE.md "tests accompany code").

**Phase 1 — Frictionless output & handoff (the other half of the moat).** *~highest
ROI, lowest risk.*
- New `query_log` metrics: richer `time_since_last` phrasing, `handoff_snapshot`,
  `wet_diaper_count`. Descriptive answer style + the verification disclaimer plumbing.
- `agent/insights.py` skeleton + `config/insights.toml` + `disclaimer` block.
- Eval cases for all new query intents (EN/HE, day/night).

**Phase 2 — Human-feel polish.**
- Phrasing variation pool in `voice.toml` + rotate-don't-repeat logic.
- Two new `never_do` lines; typing indicator; milestone moments (toggleable).
- Golden-voice evals updated for variation (assert *shape*, not exact string).

**Phase 3 — Insight depth.**
- Wake-window + time-awake + predicted next nap/feed (engine + config tables).
- Daily-note factual topline; weekly note.

**Phase 4 — Gentle nudges (config-gated, off by default).**
- Generic config-driven nudge mechanism over the existing scheduler/`proactive_state`.
- Quiet hours, rate limits, self-suppression. Hydration + feed-gap as first rows.
- Pure-function decision tests.

**Phase 5 — Doctor-visit export + hydration safety read.**
- `/checkup` export over a date range; hydration floor → bounded verification copy.

**Cross-cutting (start in Phase 1, continue throughout):** the eval harness +
structured observability.

---

## 7. Risks & how the plan mitigates them

| Risk | Mitigation |
|---|---|
| Nudges create anxiety / annoyance (kills trackers) | Off by default, daytime-only, rate-limited, self-suppressing, factual not evaluative, all tunable in config |
| Voice variation → drift/regression | Sanctioned variant pool (not free improv) + behavioral eval suite in CI + `version` logging |
| Health-adjacent answers read as medical advice | Engine returns facts only; model never interprets; single reusable, configurable verification disclaimer; explicit `never_do` |
| LLM hallucinates numbers in a health log | All numbers from tool results only; explicit `never_do` line; thin-model/fat-tool architecture |
| Scope creep into new event types | Hard non-goal in §1; parking lot in §9 |
| Night-time disturbance | Quiet-hours guard in code, tunable in config; deep-night register already in voice |

---

## 8. Open decisions for you

1. **Distress acknowledgment (Pillar C #7):** ship the off-by-default warm
   acknowledgment, or keep strict silence? (It's the one place that brushes the
   "medical out of scope" boundary — the line is *acknowledgment without advice*.)
2. **Predicted next nap/feed:** include in v2, or treat as "smart but risky" and
   gate behind a flag / defer to v2.1? (Highest-magic, highest "obsessing" risk.)
3. **Nudges default state:** confirm **off by default** with opt-in (recommended),
   vs. a small safe default set (e.g. hydration only) on.
4. **Weekly note + `/checkup` export:** both in v2, or export first and weekly note
   later?
5. **Distress/verification copy:** want me to draft the EN/HE strings now, or after
   the structure is approved?

---

## 9. Parking lot (deliberately deferred)

Valuable per research, but out of v2 by the minimal-schema decision. Recorded so we
don't relitigate, and so the eventual case for each is preserved:
- New event types: temperature/fever, medications (with double-dose interval guard),
  pumping (output/side), solids, breast side + duration, head circumference,
  vaccinations, milestones checklist, parental-mood/PPD check-in.
- Stool color/consistency capture (high safety value; needs a diaper attribute).
- Growth percentile overlay (WHO/CDC) — display-only at most, policy-sensitive.
- Charts/visuals (growth curve, sleep/feed patterns) as images.

When any of these is reconsidered, the constraint to preserve is: *does it add a
logging task, and does the value beat the friction for a sleep-deprived parent?*

---

## Appendix — research sources

Competitive & pediatric domain research and conversational-UX research were
conducted as part of this plan (Huckleberry/SweetSpot, Nara, BabyConnect, Sprout,
Ovia, Cubtale, Nanit; AAP/HealthyChildren, Cleveland Clinic, LLL, Sleep Foundation;
NN/g, Google Conversation Design, Grice's maxims, Intercom, recent LLM-behavior
papers). Full citations are in the two research briefs delivered alongside this plan.
```

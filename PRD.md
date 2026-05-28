# PRD: Telegram Baby-Log Agent (local, self-hosted)

## 1. Summary

A locally-run agent that lives in a Telegram **group** with two caregivers (e.g. mom and dad). Caregivers log baby-care events in natural language ("just fed him 130ml", "diaper change, dirty", "down for a nap"). The agent extracts a **structured event**, stores it in SQLite, mirrors a human-readable entry into an **Obsidian** vault, and answers questions about the log ("how much has he eaten today?", "when was the last feed?").

Everything runs on the user's own PC. No cloud infra beyond the LLM API call (and even that is swappable for a local model).

**Why Telegram:** Telegram's official Bot API is built for automation — no extra phone number, no ban risk, no QR/session management. Auth is a single bot token. The bot runs in the same Python process via long polling, so it works behind a home router with no port forwarding or public URL.

### Goals
- Frictionless logging from a Telegram group, in plain language, by either parent.
- Accurate extraction of event type, amount, and **absolute timestamp** (resolving relative phrases like "an hour ago").
- Queryable history (totals, last event, intervals).
- Obsidian as the human-readable, durable record.
- Single-machine, single-process, restart-safe.

### Non-goals (v1)
- Medical advice or growth-percentile analysis.
- Multi-baby support (design schema to allow it later, but don't build UI for it).
- Voice notes / image parsing (text only in v1).
- Mobile app or web dashboard (Telegram + Obsidian are the only surfaces).

---

## 2. Architecture

**A single Python process.** Telegram's Bot API is consumed directly from Python, so there's no separate Node service and no internal HTTP hop — the messaging layer and the agent live together.

```
Telegram group  ⇄  python-telegram-bot (long polling)
                          │
                          ▼
                    Agent pipeline (same process)
                          ├── LLM (Claude API | Ollama)  [tool calling]
                          ├── SQLite (events, working memory)
                          └── Obsidian vault (.md daily notes)
```

- **One process, one async event loop.** Telegram updates are handled by an async handler that runs the agent pipeline inline.
- **Long polling** (`getUpdates`) — no webhook, no public URL, no port forwarding. Works from any home machine.
- **Serial per-chat processing** to avoid races on SQLite/Obsidian writes (handle one message per chat at a time).

### Repo layout
```
baby-log-agent/
├── agent/
│   ├── main.py               # entrypoint: builds the Telegram app, registers handlers, starts polling
│   ├── telegram_bot.py       # update handlers, sender mapping, group filtering
│   ├── pipeline.py           # message → LLM → tools → reply orchestration
│   ├── llm.py                # provider abstraction (claude | ollama)
│   ├── tools.py              # tool schemas + dispatch
│   ├── db.py                 # SQLite access
│   ├── obsidian.py           # daily-note writer
│   ├── prompts.py            # system prompt builder
│   ├── config.py             # env/config loading
│   └── requirements.txt
├── vault/                    # Obsidian vault (or point to existing one via config)
│   └── Baby Log/
├── data/
│   └── baby.db               # SQLite (gitignored)
├── .env                      # secrets (gitignored)
├── .env.example
├── .gitignore
├── ecosystem.config.js       # pm2 config (single process)
└── README.md
```

---

## 3. Component spec

### 3.1 Telegram service (Python, `python-telegram-bot`)

**Library:** `python-telegram-bot` (v21+, async). `aiogram` is an acceptable alternative; pick one and stay consistent.

**Setup prerequisites (done once by the user, see §7):**
- Bot created via @BotFather → yields `TELEGRAM_BOT_TOKEN`.
- **Privacy mode DISABLED** via BotFather (`/setprivacy` → bot → Disable) so the bot receives *all* group messages, not just ones that @mention or reply to it. This is mandatory — without it, "fed 130ml" typed plainly won't reach the bot.
- Bot added to the baby-log group.

**Responsibilities**
- Start in long-polling mode (`run_polling`), dropping pending updates on startup so a restart doesn't replay a backlog.
- Register a single text-message handler for group messages.
- **Filter:** ignore messages from any chat other than the configured `TELEGRAM_GROUP_ID`; ignore the bot's own messages; ignore non-text (v1).
- Resolve sender from `message.from_user` (see mapping below).
- Show a typing action (`send_chat_action(chat_id, "typing")`) before running the pipeline.
- Run the agent pipeline; reply in the group **only if** the pipeline returns non-empty text (the agent may stay silent).
- On pipeline/LLM error, reply with a short "⚠️ couldn't log that, try again" rather than failing silently.

**Group & sender specifics (Telegram)**
- **Group chat ID** is a negative integer in `message.chat.id` (supergroups look like `-100…`). On first run, log the chat ID of every group the bot sees a message in, so the user can copy it into `TELEGRAM_GROUP_ID`.
- **Sender identity is built in:** `message.from_user.id` (stable int) and `message.from_user.first_name`. Map via `SENDER_MAP` keyed on the numeric user ID. Unknown senders → "Caregiver".
- No JID/participant gymnastics — Telegram gives sender identity directly on every update.

### 3.2 Agent pipeline (`pipeline.py`)

**Entry:** `async def handle_message(chat_id, user_id, text, ts_received) -> str` returning the reply (or `""` for silence).

**Per-message pipeline**
1. Map `user_id` → display name via `SENDER_MAP`. Unknown → "Caregiver".
2. Load working memory (last N turns for this chat) from SQLite.
3. Build system prompt including **current local time** and **timezone** (see prompts).
4. Call LLM with tools `log_event`, `query_log`, `edit_last`.
5. Dispatch any tool calls; feed tool results back; get final natural-language reply.
6. Append the exchange to working memory (token-budgeted; summarize/roll oldest when near limit).
7. Return reply text. If the message was idle chatter and no tool was called and no question asked → return `""` (silent).

**LLM provider abstraction (`llm.py`)**
- Single `complete(system, messages, tools)` interface.
- Two implementations selected by `LLM_PROVIDER` env: `claude` (Anthropic API) and `ollama` (OpenAI-compatible `http://localhost:11434/v1`).
- For Ollama, if a model emits malformed/no tool call, fall back to a "respond with strict JSON" prompt and parse.

### 3.3 Data layer (SQLite, `data/baby.db`)

**`events` table**
| col | type | notes |
|---|---|---|
| id | INTEGER PK AUTOINCREMENT | |
| baby | TEXT | default from config; reserved for future multi-baby |
| ts | TEXT | ISO8601 **when the event happened** |
| logged_by | TEXT | resolved name (Mom/Dad/Caregiver) |
| type | TEXT | `feed` \| `diaper` \| `sleep_start` \| `sleep_end` \| `weight` \| `note` |
| amount_ml | REAL | nullable; feeds |
| food | TEXT | nullable; `breast_left`/`breast_right`/`formula`/`solids`/free text |
| diaper | TEXT | nullable; `wet` \| `dirty` \| `both` |
| weight_g | REAL | nullable |
| note | TEXT | nullable |
| created_at | TEXT | ISO8601 insert time (audit) |

Indexes: `(baby, ts)`, `(baby, type, ts)`.

**`working_memory` table**: `chat_id INTEGER, role TEXT, content TEXT, ts TEXT` — rolling conversation buffer.

All writes atomic; use a single connection with WAL mode enabled.

### 3.4 Obsidian mirror (`obsidian.py`)

- One daily note per day: `vault/Baby Log/YYYY-MM-DD.md`.
- Append a bullet per event, sorted by time (re-sort on insert, or append and rely on a Dataview view).
- Atomic writes: write to temp file → `os.replace()` to avoid clobbering if Obsidian is open.
- Exclude `Baby Log/` from any future semantic index (not relevant in v1).

**Line format**
```
- 14:15 🍼 Feed 130ml (formula) — Dad
- 14:40 💤 Sleep start — Mom
- 06:05 🧷 Diaper (both) — Dad
- 09:00 ⚖️ Weight 4.2kg — Mom
```
Emoji map: feed 🍼, sleep_start/sleep_end 💤, diaper 🧷, weight ⚖️, note 📝.

Optional header block per file with a Dataview snippet for daily totals (document in README; don't require Dataview for correctness — totals are also computable via `query_log`).

---

## 4. LLM tools

### `log_event`
```json
{
  "name": "log_event",
  "description": "Record a baby-care event extracted from a caregiver message.",
  "input_schema": {
    "type": "object",
    "properties": {
      "type":   { "enum": ["feed","diaper","sleep_start","sleep_end","weight","note"] },
      "ts":     { "type": "string", "description": "ISO8601 absolute time the event occurred. Resolve relative phrases (\"just now\",\"an hour ago\",\"at 2:15\") against the current time provided in the system prompt." },
      "amount_ml": { "type": "number" },
      "food":   { "type": "string" },
      "diaper": { "enum": ["wet","dirty","both"] },
      "weight_g": { "type": "number" },
      "note":   { "type": "string" }
    },
    "required": ["type","ts"]
  }
}
```
On success the agent confirms in **one terse line**: `✓ Feed 130ml at 14:15 — Dad`.

### `query_log`
```json
{
  "name": "query_log",
  "description": "Answer a question about logged events. Use for totals, last event, counts, intervals.",
  "input_schema": {
    "type": "object",
    "properties": {
      "metric": { "enum": ["daily_summary","last_event","feed_total","count_by_type","time_since_last","sleep_duration"] },
      "type":   { "type": "string", "description": "event type filter when relevant" },
      "date":   { "type": "string", "description": "YYYY-MM-DD; defaults to today (local)" }
    },
    "required": ["metric"]
  }
}
```
Implemented as parameterized SQL (no raw SQL from the model). Agent renders the result conversationally: e.g. `480ml across 4 feeds today; last at 14:15.`

### `edit_last`
```json
{
  "name": "edit_last",
  "description": "Correct the most recent event of a given type (or overall) for this chat.",
  "input_schema": {
    "type": "object",
    "properties": {
      "type":   { "type": "string" },
      "fields": { "type": "object", "description": "field→new value, e.g. {\"amount_ml\": 100}" }
    },
    "required": ["fields"]
  }
}
```
Finds most recent matching event, updates fields, updates the Obsidian line, confirms the change.

---

## 5. System prompt requirements (`prompts.py`)

Build dynamically each turn. Must include:
- **Role:** terse, reliable baby-log assistant for a two-parent Telegram group.
- **Current local datetime + timezone** (from config `TZ`), injected fresh every turn — required for `ts` resolution.
- **Sender name** for this message.
- **Behavior rules:**
  - If the message describes a care event → call `log_event`. Resolve relative times to absolute.
  - If it's a question about the log → call `query_log`.
  - If it's a correction ("actually that was 100") → call `edit_last`.
  - If it's idle chatter, emotion, or unrelated → **do nothing and reply with empty string** (stay silent).
  - Confirmations are ONE short line. No fluff, no follow-up questions unless genuinely ambiguous.
  - Ambiguous amount/time → make the best inference and state the assumption in the confirmation rather than asking, unless truly unparseable.
- **Dedupe guidance:** if both parents log the same event within ~5 min, note it in the confirmation rather than silently duplicating.

---

## 6. Configuration (`.env`)

```
LLM_PROVIDER=claude            # claude | ollama
ANTHROPIC_API_KEY=...          # if claude
ANTHROPIC_MODEL=claude-...     # pin a current model string
OLLAMA_MODEL=qwen2.5           # if ollama
TELEGRAM_BOT_TOKEN=123456:ABC-...   # from @BotFather
TELEGRAM_GROUP_ID=-100xxxxxxxxxx    # numeric group chat id (negative)
SENDER_MAP={"11111111":"Mom","22222222":"Dad"}   # keyed on Telegram numeric user id
BABY_NAME=baby
TZ=Asia/Jerusalem              # pin explicitly; do not trust server tz
VAULT_PATH=./vault
DB_PATH=./data/baby.db
WORKING_MEMORY_TURNS=12
```

> Note for implementer: pin `ANTHROPIC_MODEL` to a current model string at build time rather than relying on memory — check Anthropic's docs for the latest.

---

## 7. Operations

### One-time Telegram setup
1. In Telegram, message **@BotFather** → `/newbot` → choose a name and username → copy the **token** into `TELEGRAM_BOT_TOKEN`.
2. **Disable privacy mode:** @BotFather → `/setprivacy` → select the bot → **Disable**. (Required so the bot sees all group messages.)
3. Create the baby-log group, add yourself, your wife, and the bot.
4. Start the agent once; it logs the **chat ID** of incoming group messages. Copy that negative number into `TELEGRAM_GROUP_ID`.
5. Have each parent send one message; the agent logs each sender's **numeric user id** — copy those into `SENDER_MAP` with the right names. Restart.

### Token safety
- The bot token **is** the bot's full credential — anyone with it controls the bot. Keep it only in `.env`, which is gitignored. Never commit it.
- If leaked: @BotFather → `/revoke` issues a new token.

### Running
- **Process management:** `pm2` with `ecosystem.config.js` running the single Python entrypoint (`python -m agent.main` or `uvicorn`-free; long polling does not need a web server). On Windows, `pm2-windows-startup` or NSSM.
- **Restart behavior:** drop pending updates on startup so a restart doesn't replay queued messages.
- **Logs:** process logs to pm2; event inserts also written to Obsidian (human audit trail).
- **Backup:** `data/baby.db` and the vault folder are the only state worth backing up.

---

## 8. Edge cases & requirements

- **Timezone correctness** is a hard requirement — store absolute UTC or tz-aware ISO; never store relative phrases.
- **Dedupe** near-simultaneous identical events from both parents (≤5 min, same type) — surface, don't silently merge.
- **Corrections** via `edit_last` must update both SQLite and the Obsidian line.
- **Silence** on non-events — the agent must not create `note` events from chatter ("he's so cute"). Default to empty reply.
- **Concurrent Obsidian edits** — atomic temp-file rename writes.
- **Privacy mode** must be disabled or the bot silently never receives plain messages — call this out in the README as the #1 setup gotcha.
- **Agent/LLM error** — reply with a brief failure notice so a parent knows the log didn't take.
- **Restart safety** — drop pending updates on start; SQLite WAL; working memory in DB so a restart loses nothing durable.
- **Token leakage** — gitignore `.env`; document `/revoke` recovery.

---

## 9. Build order (suggested for Claude Code)

1. **Core pipeline first, no Telegram.** Build `db.py`, `tools.py`, `llm.py`, `obsidian.py`, `pipeline.py`, and a CLI that pipes a typed message through the full pipeline. Verify extraction, time resolution, SQLite rows, and Obsidian output in isolation.
2. **`query_log` + `edit_last`** against seeded data.
3. **Telegram layer** — `telegram_bot.py` + `main.py`: long polling, group/sender filtering, typing action, wire to `pipeline.handle_message`. Test in a private chat first, then the configured group.
4. **pm2 + README** runbook, including the BotFather + privacy-mode setup steps.
5. **Hardening:** dedupe, silence logic, error replies, atomic writes, drop-pending-updates on restart.

### Definition of done (v1)
- In the configured Telegram group, either parent can type a natural-language event and get a one-line confirmation, with a matching SQLite row and Obsidian bullet.
- "How much today / last feed / time since last feed" answered correctly.
- "Actually that was X" corrects the last event in both stores.
- Chatter produces no event and no reply.
- The process restarts cleanly under pm2 without losing data or replaying old messages.

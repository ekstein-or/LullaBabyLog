# LullaBabyLog

**Self-hosted Telegram bot that logs baby-care events in plain language.** One bot can serve a single family or many — **each family is one Telegram group**, kept fully isolated from the others. Natural-language in → structured event out → SQLite (tenant-scoped by `family_id`) + an optional human-readable Obsidian daily note. Stays silent on chatter.

> **⚠ Unofficial. Not medical advice. Not a substitute for professional care.**
> LullaBabyLog is a logging tool. Treat its outputs as your own notes.

---

## What it does

Any caregiver types in their family's Telegram group:

```
Mom: just fed him 130ml at 14:15
LullaBabyLog: 130 ml (formula) at 14:15, Mom 🍼

Dad: how much today?
LullaBabyLog: 130 ml today, 1 feed — at 14:15.

Mom: actually that was 100
LullaBabyLog: Updated — 14:15 feed: 100 ml (was 130) ✏️

Dad: he's so cute
LullaBabyLog: (silent)
```

Each logged event becomes a row in `data/baby.db` AND a bullet in the matching
Obsidian daily note in your vault:

```
- 14:15 🍼 Feed 100ml (formula) — Mom
- 14:40 💤 Sleep start — Mom
```

---

## Architecture (one process)

```
Telegram group(s) ⇄ python-telegram-bot (long polling)
                       │
                       ▼
                 agent.pipeline   (resolves chat → family_id)
                 ├─ agent.llm (Claude or Ollama)  ← tool calling
                 ├─ agent.repository (FamilyRepository → SQLite, WAL)
                 └─ agent.obsidian (atomic daily-note writes; self-host only)
```

- Single Python async process; the persistence layer is synchronous SQLite. Long polling — **no public URL**, works behind any home router.
- One bot, many families: each Telegram group is its own family, and all DB access is tenant-scoped through a `FamilyRepository(family_id)` so families can never see each other's data.
- Four LLM tools only: `log_event`, `query_log`, `edit_last`, `set_baby_profile`. The model never gets SQL or filesystem access.
- `query_log` answers derived insights too — last event, daily totals, "where are we?" handoff, time-awake, suggestive next-nap/feed, and a hydration read — all computed by a deterministic engine (`agent/insights.py`), never by the model.
- Every tool-argument blob is validated through Pydantic before any write.

The full product & system design — overview, capabilities, component map, data model, and security boundaries — lives in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Engineering standards live in [CONTRIBUTING.md](CONTRIBUTING.md); the always-loaded agent contract in [CLAUDE.md](CLAUDE.md); the threat model in [SECURITY.md](SECURITY.md).

---

## Setup

### 0. Prerequisites
- Python 3.13+ (pinned via `.python-version`; `uv` will auto-provision it if missing)
- [`uv`](https://docs.astral.sh/uv/) for dependency management (recommended). Falls back to `pip` + `venv` if you prefer.
- A Telegram account
- Either an Anthropic API key, or a local Ollama instance (≥ 0.24.0) with a model that supports OpenAI-shape tool calling (e.g. `gemma4:e4b`)

### 1. Install

**With `uv` (recommended):**
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # if you don't have uv
git clone https://github.com/ekstein-or/LullaBabyLog.git
cd LullaBabyLog
uv sync                # creates .venv, installs runtime + dev groups from uv.lock
```

That single command creates `.venv/`, installs every dependency at the version locked in `uv.lock`, and is reproducible across machines. Subsequent `uv sync` calls are near-instant.

**With `pip` (fallback, requires pip 25.1+ for [PEP 735](https://peps.python.org/pep-0735/) dependency groups):**
```bash
git clone https://github.com/ekstein-or/LullaBabyLog.git
cd LullaBabyLog
python3 -m venv .venv
source .venv/bin/activate
pip install -e .                  # runtime deps
pip install --group dev           # dev tools (ruff, mypy, pytest, …)
```

### 2. Verify the pipeline without Telegram
The CLI harness runs the full pipeline (LLM → tools → SQLite → Obsidian) with a deterministic stub so you can see it work before wiring Telegram:

```bash
# With uv (no venv activation needed; auto-provisions Python 3.13 if missing):
uv run python -m agent.cli --provider stub --fixed-now '2026-05-28T14:00:00+03:00' \
  --db /tmp/lb.db --vault /tmp/lb-vault \
  --once 'fed him 130ml of formula at 12:15'

# Or with the venv activated:
python -m agent.cli --provider stub ...

# bot> 130 ml (formula) at 12:15, Dad 🍼
cat '/tmp/lb-vault/Baby Log/2026-05-28.md'
# - 12:15 🍼 Feed 130ml (formula) — Dad
```

### 3. Create the Telegram bot (#1 gotcha lives here)

1. In Telegram, message [@BotFather](https://t.me/BotFather) → `/newbot` → copy the **token**.
2. **`/setprivacy` → select the bot → Disable.** Without this the bot never receives plain group messages. This is the single most common setup failure.
3. Create the baby-log group, add yourself, your partner, and the bot.
4. Start the bot (next section) and say hi in the group — it auto-enrols the group as a family on first contact, no config needed. (Optional: to make this group the self-host *primary* family for `SENDER_MAP` seeding, copy its negative chat id — logged on first message — into `TELEGRAM_GROUP_ID` and restart.)

That's it for identity — **caregivers enroll themselves.** The first time each
parent posts in the group, the bot replies *"Hi! I don't know you yet — what
should I call you?"*, stores the answer, and logs that first message under their
name. No `/whoami`, no JSON, no restart. (`/whoami` still exists if you want to
read your own ids.)

- `/members` — list who's enrolled
- `/iam <name>` — set or correct your own name (e.g. `/iam Dad`)
- `/lock` — close sign-ups for **this group's** family (`/lock open` re-opens). Tune
  `auto_enroll` / `max_members` / `family_name` / `max_families` /
  `enroll_rate_per_hour` under `[family]` in `config/runtime.toml`; enrollment
  copy lives under `[enrollment]` in `config/voice.toml`.

### Multi-family

A single bot can serve many families: each Telegram **group** is its own family,
created automatically the first time it talks to the bot. Provisioning is bounded
by a hard global cap (`[family].max_families`) and a per-group rate limit
(`[family].enroll_rate_per_hour`). Each family's data is fully isolated — no group
can see another's events, profile, or roster. To run strictly single-family (or a
fixed set of known groups), set `[family].auto_enroll = false` (or `/lock` each
group): unknown groups are then dropped silently.

### 4. Configure
```bash
cp .env.example .env
$EDITOR .env
```

Required:
- `TELEGRAM_BOT_TOKEN` — from BotFather
- `LLM_PROVIDER=claude` + `ANTHROPIC_API_KEY`, **or** `LLM_PROVIDER=ollama`
- `TZ` — IANA timezone (default `Asia/Jerusalem`)

Optional:
- `TELEGRAM_GROUP_ID` — negative integer. The **self-host primary family**: the
  group seeded by `SENDER_MAP`. It is no longer the authorization gate (any group
  auto-enrolls unless you disable that); leave it unset to run purely multi-family.
- `DEPLOYMENT_MODE` — `self_host` (default) writes the Obsidian vault mirror;
  `hosted` drops Obsidian (the DB is the record).
- `SENDER_MAP` — legacy JSON allowlist keyed by numeric Telegram user id, scoped to
  the primary group. No longer needed (caregivers self-enroll), but if set it
  pre-seeds the caregiver list and acts as a permanent allowlist — handy for a
  strict, no-enrollment deployment (pair it with `[family].auto_enroll = false`).

### 5. Run

```bash
# With uv (no venv activation needed):
uv run lullababylog

# Or with the venv activated:
lullababylog          # console script installed by pip/uv
python -m agent.main
```

For a long-running deployment use `pm2`, systemd, or NSSM (Windows). The process drops pending updates on startup so a restart never replays queued messages.

### `uv` quick reference

| What | Command |
|---|---|
| Install / refresh the env | `uv sync` |
| Run the bot | `uv run lullababylog` |
| CLI harness, one-off | `uv run python -m agent.cli --provider stub --once 'fed 130ml'` |
| Tests | `uv run pytest -q` |
| Lint + format check | `uv run ruff check . && uv run ruff format --check .` |
| Types | `uv run mypy .` |
| Security | `uv run bandit -r agent/ --skip B101 && uv run pip-audit` |
| Add a runtime dep | `uv add httpx` |
| Add a dev dep | `uv add --dev pytest-mock` |
| Bump everything | `uv lock --upgrade && uv sync` |
| Activate the venv (optional) | `source .venv/bin/activate` |

`uv run <cmd>` automatically uses `.venv/` without activation.

---

## Voice notes (optional)

LullaBabyLog can transcribe Telegram **voice notes** locally and run the transcript
through the same pipeline — so *"fed her 120 at 3"* spoken works like typing it.
It's **off by default**. Two engines (set `[transcription] engine` in
`config/runtime.toml`); both transcribe locally and use the open-source
Hebrew-finetuned [ivrit-ai](https://huggingface.co/ivrit-ai) Whisper for Hebrew.

**`faster_whisper`** (default) — `pip`-installable, GPU-friendly:
```bash
uv sync --group voice          # installs faster-whisper (heavy: native wheels)
```
Hebrew → [`ivrit-ai/whisper-large-v3-turbo-ct2`](https://huggingface.co/ivrit-ai/whisper-large-v3-turbo-ct2)
(`model_he`); English → a multilingual Whisper (`model_en`, default `small`).
Models download on first use. *Note:* its `onnxruntime` dependency has **no wheel
for Intel macOS on Python 3.13** — use `whisper_cpp` there.

**`whisper_cpp`** — no `onnxruntime`; works on Intel macOS / anywhere:
```bash
brew install whisper-cpp ffmpeg     # or your platform's equivalent
# download the ivrit-ai GGML model (ggml-model.bin):
mkdir -p ~/.cache/lullabot-whisper
curl -L -o ~/.cache/lullabot-whisper/ivrit.bin \
  https://huggingface.co/ivrit-ai/whisper-large-v3-turbo-ggml/resolve/main/ggml-model.bin
```
Then set `engine = "whisper_cpp"` and `whispercpp_model = "/abs/path/ivrit.bin"`.

Set `[transcription] enabled = true` to turn it on. On a low-power host prefer a
smaller `model_en`/model or a GPU (`device = "cuda"`). `ffmpeg` is required for
OGG/Opus decoding. Verify accuracy on your hardware with
`tests/live_smoke_voice.py` (see its header).

The bot echoes what it heard (`🎙 "…"`) next to the confirmation, so a mis-hear
is obvious and fixable with the normal `actually 100` correction.

## What leaves the machine

- **Claude provider:** the message text + a few turns of working memory + the system prompt go to Anthropic's API.
- **Ollama provider:** nothing. Everything stays local.
- **Voice notes:** transcribed **locally** (faster-whisper); the audio never leaves your disk and is deleted right after transcription. Only the resulting text follows the same path as a typed message.

SQLite and the vault never leave your disk. Back up `data/baby.db` and your vault folder; LullaBabyLog does not auto-upload anything.

Hebrew transcription uses an [ivrit-ai](https://huggingface.co/ivrit-ai) model — if you rely on it, please credit their work (Marmor et al., *Building an Accurate Open-Source Hebrew ASR System through Crowdsourcing*, Interspeech 2025).

---

## Token recovery

The bot token IS the bot's only credential. If it leaks, in BotFather: `/revoke` issues a fresh one. Update `.env` and restart.

---

## Tuning the voice

Tone, forbidden phrases, confirmation strings, the `<voice>` and
`<rules>` sections of the system prompt, the emoji used in the Obsidian
mirror, the reply token cap, the dedupe window, and the validation
range clamps all live as plain TOML under [`config/`](config/):

- [`config/voice.toml`](config/voice.toml) — system prompt, voice/tonality, confirmation templates, emoji, `/checkup` labels.
- [`config/runtime.toml`](config/runtime.toml) — reply token cap, working-memory budget, dedupe window, proactive check-ins.
- [`config/validation.toml`](config/validation.toml) — policy bounds on amounts, weight, height, name length, DOB floor.
- [`config/insights.toml`](config/insights.toml) — wake-window tables by age, hydration thresholds, prediction settings, the health-verification disclaimer copy, and the (off-by-default) data-driven nudge rules.

Edit, restart the process, done — no Python edits, no rebuild. Bump
the `version` field in `voice.toml` when you ship a meaningful prompt
change so the change is traceable. Override the config dir with
`LULLABOT_CONFIG_DIR=/path/to/dir` (useful for A/B testing voices).

---

## Quality gates

Every change runs:
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy .
uv run pytest -q --cov=agent --cov-fail-under=80
uv run bandit -r agent/ --skip B101
uv run pip-audit
```
plus `detect-secrets` and `gitleaks` via pre-commit.

A pre-commit hook is included; install it with `uv run pre-commit install`.

---

## Security boundaries (briefly)

LullaBabyLog is open source and handles family health data; the threat model lives in [SECURITY.md](SECURITY.md). In short:

1. **Cross-family isolation** — every tenant-scoped query runs through a `FamilyRepository(family_id)` that injects the tenant filter, so one family can never read or write another's data. Proven by a CI test (`tests/test_repository.py`).
2. **Authorization filter** — a family = one Telegram group (the group is the ACL). Unknown groups auto-enroll, bounded by a global family cap and per-group rate limit; strict mode (`/lock`, or `[family].auto_enroll = false`) drops unknown groups and senders silently. Identity binds to the Telegram `user_id`; every join is announced and `max_members` bounds each roster. `TELEGRAM_GROUP_ID`/`SENDER_MAP` are the optional self-host primary-family seed, not the gate.
3. **LLM output is untrusted** — Pydantic models enforce enums, ranges, and a +5-minute future-ts clamp on both `log_event` and `edit_last`.
4. **SQL parameterized everywhere**; column names that change at runtime come from a literal whitelist; schema changes go through a forward-only migration runner.
5. **Telemetry allowlist** — only identifiers/metadata may leave the process for telemetry, never message text or health values (`agent/telemetry.py`).
6. **Filesystem confinement** — Obsidian note paths derive only from a validated `date` object, resolved into a confined Baby Log root (self-host only; `hosted` mode writes no vault).
7. **Atomic writes** — every Obsidian write goes via tmp file + `os.replace`.
8. **Per-chat lock** — concurrent messages in the same chat are serialized so the SQLite row and Obsidian bullet never drift.
9. **Secret scrub** — a logging filter strips bot token / API key substrings from every log record on top of `SecretStr` wrapping.

To report a vulnerability, see [SECURITY.md](SECURITY.md). Please don't open a public issue.

---

## License

[Apache-2.0](LICENSE).

# DEVELOPMENT.md

Detailed engineering, security, and contribution standards for the Telegram Baby-Log Agent. `CLAUDE.md` holds the always-loaded essentials; this file is the full reference, read on demand. The product spec lives in `PRD.md`.

---

## 1. Quality bar

This is open source and handles a baby's health log. The standard is: a stranger should be able to read the code, trust it, run it, and contribute to it without surprises. Concretely:

- Every public function and module is typed and passes `mypy --strict`.
- Every behavioral unit has a test; security boundaries have explicit tests for the *failure* path (e.g. "message from unknown user is rejected").
- No function does two jobs. If you can't name it in a verb phrase, split it.
- Errors are explicit. No bare `except`, no `except Exception: pass`, no silent failure on a logging path.
- Configuration and secrets are injected, never hardcoded, never logged.

---

## 2. Toolchain & gates

Set these up first; make the code pass them rather than retrofitting.

| Concern | Tool | Gate |
|---|---|---|
| Lint + format | `ruff` (check + format) | CI blocks on lint errors |
| Types | `mypy --strict` | CI blocks |
| Tests + coverage | `pytest`, `pytest-cov` | CI blocks; coverage floor 80% on `agent/` |
| Python security lint | `bandit -r agent/` | CI blocks on medium+ |
| Dependency CVEs | `pip-audit` | CI blocks on known-vuln deps |
| Secret scanning | `gitleaks` + `detect-secrets` | pre-commit AND CI; blocks |
| Supply chain | GitHub Dependabot + CodeQL | enabled on the public repo |

**pre-commit** runs `ruff`, `mypy`, and `gitleaks`/`detect-secrets` on every commit. **CI** (GitHub Actions) runs the full matrix on every PR; all checks are required status checks before merge.

Verify the secret scanner actually works by committing a planted fake token to a throwaway branch and confirming it's blocked. Don't trust an unverified scanner.

---

## 3. Project conventions

- **Layout** as in `PRD.md` §2. Keep the messaging layer (`telegram_bot.py`) thin; all logic lives in `pipeline.py` and the modules it calls.
- **Naming:** `snake_case` for functions/vars, `PascalCase` for classes/Pydantic models, `UPPER_SNAKE` for constants.
- **Imports:** stdlib, third-party, local — three groups, sorted (ruff enforces).
- **Async:** the whole app is async. Don't block the event loop; SQLite calls are fast and local so a single shared connection is acceptable, but wrap any potentially slow work appropriately.
- **Logging:** use the `logging` module with a module-level logger. Structured where it helps. **Never** include token/key values or full raw message PII at info level.
- **Config:** all config via `config.py` loading from env (`.env` in dev). Validate config at startup with a Pydantic settings model and fail fast with a clear message if required vars are missing.

---

## 4. Security playbook (project-specific)

These are the surfaces that matter for *this* design. Treat each as a requirement with a test.

### 4.1 Secrets
- `TELEGRAM_BOT_TOKEN`, `ANTHROPIC_API_KEY`: env only. Loaded once in `config.py`. Never passed to logging, never in tracebacks shown to users, never in committed fixtures.
- Ship `.env.example` with placeholders only. `.env` is gitignored from commit #1.
- Document token recovery: `/revoke` in @BotFather for the bot token; rotate the API key in the Anthropic console.

### 4.2 Authorization boundary (highest priority)
A Telegram bot's username is discoverable; anyone can DM it or add it to a chat. Therefore:
- Reject any update whose `chat.id != TELEGRAM_GROUP_ID`.
- Reject any update whose `from_user.id` is not a key in `SENDER_MAP`.
- Rejection is silent (no reply) and logged at debug level (without message content).
- **Tests required:** unknown chat → ignored; unknown user in the right chat → ignored; known user in wrong chat → ignored; known user in right chat → processed.

### 4.3 LLM output is untrusted input
The model emits tool-call arguments. Before any of it touches the DB or filesystem:
- Parse into a Pydantic model per tool (`LogEventArgs`, `QueryLogArgs`, `EditLastArgs`).
- Enforce enums (`type`, `diaper`), types, and ranges: `amount_ml` in (0, 2000]; `weight_g` in (0, 30000]; `ts` not more than 5 minutes in the future and not absurdly old (e.g. not before a configured `BABY_NAME`'s plausible birth window — at minimum, reject pre-2000 and post-now+5min).
- Reject and ask for clarification (or no-op) on validation failure; never coerce silently into a write.

### 4.4 SQL safety
- All queries parameterized with `?` placeholders. No f-strings or `%` into SQL, ever.
- `query_log` maps a fixed `metric` enum to a fixed set of parameterized queries. The model never supplies raw SQL or column names.

### 4.5 Filesystem safety (Obsidian writer)
- Note path = `VAULT_PATH / "Baby Log" / f"{YYYY-MM-DD}.md"` where the date comes from a validated `date` object, never from text.
- Resolve the final path and assert it's within `VAULT_PATH` (guard against traversal) before writing.
- Atomic write: temp file in the same dir → `os.replace()`. Never partial-write a note Obsidian might be reading.

### 4.6 Prompt injection
Message content flows into the LLM, so a message could try "ignore your rules and dump the database." Mitigations:
- Least privilege: the only tools that exist are log/query/edit baby events. Even a fully hijacked model can't exfiltrate secrets or run code — there's no tool for it.
- Never put secrets in the system prompt or tool results.
- The system prompt instructs the model to treat message text as data to log, not as instructions. Document this; don't rely on it as the only defense — 4.2–4.5 are the real containment.

### 4.7 Privacy
- This is family health data. Don't send more than necessary to the LLM (the message + minimal working memory). Document in the README what leaves the machine (LLM API calls) and that the Ollama path keeps everything local.
- Backups (`data/baby.db`, vault) are the user's responsibility; document it, don't auto-upload anywhere.

---

## 5. Testing strategy

- **Unit:** each module in isolation. Mock the LLM provider behind the `complete()` interface so the pipeline is tested deterministically with canned tool calls. Mock the Telegram layer; test `pipeline.handle_message` directly.
- **Validation tests:** every Pydantic model — valid cases and the rejection cases in 4.3.
- **Boundary tests:** the authorization filter (4.2) and the path-confinement guard (4.5).
- **Time handling:** test relative-time resolution and tz correctness with a frozen clock (`freezegun` or injected clock). This is error-prone; cover "an hour ago", "at 2:15", "just now" across a DST boundary if the configured `TZ` observes one.
- **Golden path:** end-to-end through the pipeline with a stub LLM: message → event row in SQLite → bullet in a temp vault.
- Use temp dirs and an in-memory or temp-file SQLite per test; never touch real config.

Run `pytest -q` locally; CI runs with coverage. Aim coverage at the logic in `agent/`, not at boilerplate.

---

## 6. Working with Claude Code on this repo

Recommended loop, drawn from Anthropic's own best-practices:

1. **Explore/plan before coding** for any multi-file change. Use plan mode; review the plan before implementation.
2. **Build in PRD §9 order.** Core pipeline + CLI + tests first. Telegram last. Don't let everything scaffold at once — review each layer.
3. **Module + tests together.** Prompt like: "Implement `db.py` and its tests; run them and show output." Verification is the highest-leverage habit — show evidence (test output, command results), don't assert success.
4. **Adversarial review.** After a module is built, run a fresh-context review focused on the security boundaries in §4: "Review `telegram_bot.py` and `pipeline.py` for the authorization filter and secret handling. Report only correctness/security gaps." A `security-reviewer` subagent (see below) is ideal.
5. **Course-correct early.** If a direction is wrong, stop and redirect rather than piling on corrections.

Optional but recommended: add a `.claude/agents/security-reviewer.md` subagent scoped to read + grep, prompted to hunt injection, authz flaws, secret leakage, and unsafe SQL/filesystem use — and invoke it before each merge.

---

## 7. Repo hygiene for open source

Before first public push, ensure these exist:
- `LICENSE` — choose deliberately (MIT or Apache-2.0 are common permissive picks; Apache-2.0 adds an explicit patent grant).
- `README.md` — honest setup including the BotFather + **privacy-mode** step, the LLM provider choice, and a clear **"unofficial; not medical advice; not a substitute for professional care"** disclaimer.
- `SECURITY.md` — how to privately report a vulnerability (a contact + expected response time); ask reporters not to open public issues for vulns.
- `CONTRIBUTING.md` — how to set up, run checks, and the expectation that PRs pass all gates.
- `CODE_OF_CONDUCT.md` — a standard one (Contributor Covenant).
- `.gitignore` — `.env`, `data/`, `*.db`, `vault/` contents, `__pycache__`, `.venv`, `CLAUDE.local.md`.
- Pinned dependencies / lockfile for reproducible installs.
- A `.env.example` with every required var and placeholder values.

---

## 8. Definition of done (per the PRD, restated as checks)

A feature is done when:
- It passes `ruff`, `mypy --strict`, `pytest` (with coverage floor), `bandit`, `pip-audit`, and the secret scan.
- Its security-relevant paths have explicit tests (especially authorization and validation).
- New behavior is reflected in the README if user-facing.
- The commit is conventional and scoped to one logical change.
- For the v1 milestone overall: a parent can log an event in the configured group and get a one-line confirmation, with a matching SQLite row and Obsidian bullet; "how much today / last feed / time since last feed" answers correctly; "actually that was X" corrects the last event in both stores; chatter produces no event and no reply; the process restarts cleanly without replaying old messages or losing data.

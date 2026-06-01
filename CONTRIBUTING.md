# Contributing

Thanks for your interest! LullaBabyLog is small and opinionated; we want it to
stay readable and trustworthy. This is an open-source project that handles
a baby's health log — a stranger should be able to read the code, trust it,
run it, and contribute without surprises.

## Setting up

Set the project up locally with [`uv`](https://docs.astral.sh/uv/):

```bash
uv sync                       # creates .venv, installs runtime + dev groups
uv run pre-commit install
```

`uv` reads `.python-version` (currently `3.13`) and auto-provisions the
matching interpreter if your system doesn't have it.

Run the same gates CI runs:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy .
uv run pytest -q --cov=agent --cov-fail-under=80
uv run bandit -r agent/ --skip B101
uv run pip-audit
```

All must pass.

> Prefer `pip` + `venv`? After activating a venv: `pip install -e .`
> then `pip install --group dev` (requires pip 25.1+). Drop the
> `uv run` prefix from each command.

## Quality bar

- Every public function and module is typed and passes `mypy --strict`.
- Every behavioural unit has a test; security boundaries have explicit
  tests for the *failure* path (e.g. "message from unknown user is
  rejected").
- No function does two jobs. If you can't name it in a verb phrase,
  split it.
- Errors are explicit. No bare `except`, no `except Exception: pass`,
  no silent failure on a logging path.
- Configuration and secrets are injected, never hardcoded, never logged.

## Toolchain & gates

| Concern | Tool | Gate |
|---|---|---|
| Lint + format | `ruff` (check + format) | CI blocks on lint errors |
| Types | `mypy --strict` | CI blocks |
| Tests + coverage | `pytest`, `pytest-cov` | CI blocks; coverage floor 80% on `agent/` |
| Python security lint | `bandit -r agent/` | CI blocks on medium+ |
| Dependency CVEs | `pip-audit` | CI blocks on known-vuln deps |
| Secret scanning | `gitleaks` + `detect-secrets` | pre-commit AND CI; blocks |

`pre-commit` runs `ruff`, `mypy`, and the secret scanners on every commit.
CI runs the full matrix on every PR.

If you change anything that touches secret handling, plant a fake token
on a throwaway branch and confirm the scanners block it before relying
on the gate.

## Project conventions

- **Naming:** `snake_case` for functions/vars, `PascalCase` for classes
  and Pydantic models, `UPPER_SNAKE` for constants.
- **Imports:** stdlib, third-party, local — three groups, sorted
  (`ruff` enforces).
- **Async:** the whole app is async. Don't block the event loop. SQLite
  calls are fast and local so a single shared connection is acceptable;
  wrap any potentially slow work appropriately.
- **Logging:** module-level logger via `logging`. Structured where it
  helps. Never log token/key values or full raw message PII at info
  level.
- **Config:** environment-derived secrets/settings live in
  `agent/config.py`'s `Settings` (Pydantic Settings). Voice, runtime
  knobs, and validation policy live in `config/*.toml` (loaded by
  `load_voice()` / `load_runtime()` / `load_validation()`). Validate
  at startup and fail fast.

## What we look for in a PR

- **Tests with code.** New code lands with new tests; security-relevant
  code lands with tests that exercise the failure path.
- **No new dependencies without a reason.** This is meant to run on a
  home machine for years.
- **Pydantic validation at every LLM/user boundary.** Don't trust the
  model; don't widen the schema without thinking about ranges and
  enums.
- **Parameterized SQL only.** Column names that change at runtime come
  from a literal whitelist.
- **Paths derive from `date` objects.** Never from text. Always
  confined inside `VAULT_PATH / "Baby Log"`.
- **Secrets in `SecretStr` only.** Never log them, never include them
  in error messages.

## Testing strategy

- **Unit:** each module in isolation. Mock the LLM provider behind the
  `complete()` interface; test `pipeline.handle_message` directly.
- **Validation tests:** every Pydantic model — valid and rejection
  cases.
- **Boundary tests:** the authorization filter and the path-confinement
  guard.
- **Time handling:** test relative-time resolution and tz correctness
  with a frozen clock. Cover "an hour ago", "at 2:15", "just now"
  across a DST boundary.
- **Golden path:** end-to-end through the pipeline with a stub LLM:
  message → event row in SQLite → bullet in a temp vault.
- Use temp dirs and an in-memory or temp-file SQLite per test; never
  touch real config.

## Commit style

Conventional Commits (`feat:`, `fix:`, `test:`, `chore:`, `refactor:`,
`docs:`). One logical change per commit. The body explains *why*, not
just *what*.

## Code review

Be terse. Be specific. Be kind. If a comment asks for a change, explain
the underlying concern (correctness, security, readability) — not just
the fix.

## Working with Claude Code (or any LLM agent)

This repo is set up for productive collaboration with Claude Code, and
the same habits work with any coding agent. The non-negotiables in
[CLAUDE.md](CLAUDE.md) are the agent's always-loaded contract — read it
before opening a PR generated with agent help.

A few habits we expect:

1. **Plan before coding** on any multi-file change. Skim
   `agent/pipeline.py` and the touched modules first; outline the
   approach in the PR description or commit body.
2. **Module + tests together.** Don't merge code without the tests
   that prove it works. The agent must *show* test output, not assert
   that tests would pass.
3. **Verify, don't claim.** After a change, run the full gate
   (`ruff`, `mypy`, `pytest`, `bandit`, `pip-audit`) and paste the
   tail of the output into the PR. "It should work" is not evidence.
4. **Adversarial pass on security boundaries.** For any change that
   touches the authorization filter, LLM tool validation, SQL, or
   filesystem writes, do a focused review (or ask the agent to) of
   just those surfaces against [SECURITY.md](SECURITY.md). Failure
   paths get explicit tests.
5. **Course-correct early.** If an agent is heading the wrong way,
   stop and redirect rather than piling on corrections. Small, scoped
   PRs are easier to review and easier to revert.

If you add or edit Claude Code subagents under `.claude/agents/`,
scope them to read + grep where possible and document the intended
use in the agent file itself.

## Releases

We tag with `vX.Y.Z` and write a [CHANGELOG.md](CHANGELOG.md) entry.
Breaking changes bump the minor version while we're pre-1.0.

By contributing you agree your contribution is licensed under the
[Apache-2.0 License](LICENSE).

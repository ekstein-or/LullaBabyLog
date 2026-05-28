# Contributing

Thanks for your interest! LullaBot is small and opinionated; we want it to
stay readable and trustworthy.

## Before you open a PR

Set the project up locally (using [`uv`](https://docs.astral.sh/uv/)):

```bash
uv sync --extra dev
uv run pre-commit install
```

Run the gates that CI will run:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy .
uv run pytest -q --cov=agent --cov-fail-under=80
uv run bandit -r agent/ --skip B101
uv run pip-audit
```

All must pass.

> If you'd rather use `pip` + `venv` directly, run `pip install -e ".[dev]"` after activating a venv and drop the `uv run` prefix from each command.

## What we look for

- **Tests with code.** New code lands with new tests; security-relevant code lands with tests that exercise the failure path.
- **No new dependencies without a reason.** This is meant to run on a home machine for years.
- **Pydantic validation at every LLM/user boundary.** Don't trust the model; don't widen the schema without thinking about ranges and enums.
- **Parameterized SQL only.** Column names that change at runtime come from a literal whitelist.
- **Paths derive from `date` objects.** Never from text. Always confined inside `VAULT_PATH / "Baby Log"`.
- **Secrets in `SecretStr` only.** Never log them, never include them in error messages.

## Commit style

Conventional Commits (`feat:`, `fix:`, `test:`, `chore:`, `refactor:`,
`docs:`). One logical change per commit. The body explains *why*, not just
*what*.

## Code review

Be terse. Be specific. Be kind. If a comment asks for a change, explain the
underlying concern (correctness, security, readability) — not just the fix.

## Releases

We tag with `vX.Y.Z` and write a changelog entry. Breaking changes bump
the minor version while we're pre-1.0.

By contributing you agree your contribution is licensed under the
[Apache-2.0 License](LICENSE).

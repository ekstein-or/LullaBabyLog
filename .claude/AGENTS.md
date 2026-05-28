# Working with Claude Code on this repo

Operational notes for using Claude Code (and similar agents) productively
in this codebase. Not contributor-facing — feel free to ignore if you're
not using an AI assistant.

## Recommended loop

1. **Explore/plan before coding** for any multi-file change. Use plan
   mode; review the plan before implementation.
2. **Module + tests together.** "Implement `db.py` and its tests; run
   them and show output." Verification is the highest-leverage habit —
   show evidence (test output, command results), don't assert success.
3. **Adversarial review.** After a module is built, run a fresh-context
   review focused on the security boundaries in
   [SECURITY.md](../SECURITY.md): "Review `telegram_bot.py` and
   `pipeline.py` for the authorization filter and secret handling.
   Report only correctness/security gaps."
4. **Course-correct early.** If a direction is wrong, stop and redirect
   rather than piling on corrections.

## Authoritative project rules

[`CLAUDE.md`](../CLAUDE.md) at the repo root is loaded into every
session. Keep it tight: stack, non-negotiables, gotchas. Anything
contributor-facing belongs in [`CONTRIBUTING.md`](../CONTRIBUTING.md);
anything security-relevant belongs in [`SECURITY.md`](../SECURITY.md).

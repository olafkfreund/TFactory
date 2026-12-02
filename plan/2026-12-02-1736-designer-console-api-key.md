---
status: draft
issue: 1736
spec: spec/2026-12-02-1736-designer-console-api-key.md
coders:
  1: codex # Update the isolated designer credential and request contract with focused tests.
tiers:
  1: "heavy — credential isolation, spend bounds, and cross-repo compatibility"
  2: "heavy — manager verifies exact checks and authorized publication"
reviewers:
  - claude # Review the isolation, spend limit and Factory compatibility checks.
  - claude # Review the implemented SDK boundary against the approved plan.
files:
  - intent/2026-12-02-1736-designer-console-api-key.md
  - spec/2026-12-02-1736-designer-console-api-key.md
  - plan/2026-12-02-1736-designer-console-api-key.md
  - apps/backend/agents/acceptance_design.py
  - apps/backend/core/client.py
  - tests/test_acceptance_design.py
dependencies: []
---

# Plan — Use a Claude Console key for the metered acceptance designer

Factory #3978 needs a separate, explicitly metered designer route. Only the isolated TFactory acceptance-design path changes. Require a runtime Console key, refuse forwarded OAuth, keep the single-turn SDK and environment isolation, and require a finite spend guard greater than zero and no more than $1. Preserve validated bundle and usage behavior, fixed diagnostics, and ordinary TFactory auth.

## Steps

1. In `apps/backend/agents/acceptance_design.py:90–107,310–362`, require `max_budget_usd` among the existing request fields. Reject missing, boolean, nonnumeric, nonfinite, nonpositive and greater-than-$1 values before client construction. Reject nonblank `CLAUDE_CODE_OAUTH_TOKEN` whether or not a key exists. Require the nonblank `ANTHROPIC_API_KEY` and forward that key only inside the current narrow runtime allowlist. Use the validated budget as a required argument for the isolated designer call. In `apps/backend/core/client.py:591–618`, replace OAuth with the Console key in the isolated client branch only. Preserve empty tools, settings, strict empty MCP, temporary HOME and cwd, no session persistence, and the existing model and diagnostics. Keep all other auth branches untouched. Publish the exact source marker `DESIGNER_AUTH_CONTRACT = "console_api_key_v1"` in the designer module only when the full contract is implemented. Factory uses the marker from the pinned Git blob to reject older OAuth-only revisions before forwarding a key. The marker carries no credential or configuration. Extend `tests/test_acceptance_design.py:234,516` and existing fixtures for the four credential cases (key only, missing, OAuth only, mixed), the supported spend range and the exact marker. Verify SDK input and unchanged bundle/usage parsing using fake credentials and sessions.
2. Manager runs the checks below and reruns them after review fixes. Seek the owner's required authorization before a branch push. Open a PR against `dev` with `Closes #1736` and links to all three artifacts. Require normal CI on the tested head and authorized merge. After merge, fetch `origin/dev`, prove that the compatible merge or implementation revision is an ancestor, and confirm the source marker on that exact revision. Give Factory #3978 the fetchable SHA. A separately authorized Factory smoke is the runtime verification. This plan authorizes no provider call or deployment.

## Tests

- `python -m pytest -q tests/test_acceptance_design.py tests/test_gen_functional_session.py tests/test_auth_refreshable.py` using the TFactory backend environment. Check fake SDK env and stderr for credential isolation and ordinary auth behavior.
- Run `ruff format --check apps/backend/agents/acceptance_design.py apps/backend/core/client.py tests/test_acceptance_design.py`, `python3 scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts`, and the same ratchet with `--tool mypy`. Run `git diff --check origin/dev...HEAD` and verify the diff stays within `files:`.
- Before Factory uses it, run `git fetch origin dev`, `git merge-base --is-ancestor "$TF_DESIGNER_SHA" origin/dev` and check the exact marker in `git show "$TF_DESIGNER_SHA:apps/backend/agents/acceptance_design.py"`.

## Rollback

Disable the Factory metered route first and preserve existing receipts. Revert the isolated TFactory adapter through normal CI. Repeat compatible pin and credential verification before restoring the route. Ordinary auth paths keep their current behavior.

## Deviations

None yet.

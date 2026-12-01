---
status: draft
issue: 1731
spec: spec/2026-12-01-1731-isolated-designer-auth.md
coders:
  1: codex # Preserve the designer's isolation while selecting one explicit credential.
  2: codex # Validate and exercise the existing subprocess request and response.
reviewers:
  - claude # Review the draft credential boundary and budget verification.
  - claude # Review the implementation independently of the Codex worker.
files:
  - intent/2026-12-01-1731-isolated-designer-auth.md
  - spec/2026-12-01-1731-isolated-designer-auth.md
  - plan/2026-12-01-1731-isolated-designer-auth.md
  - apps/backend/agents/acceptance_design.py
  - apps/backend/core/client.py
  - tests/test_acceptance_design.py
dependencies: []
---

# Plan — Authenticate the isolated acceptance designer

The opt-in designer accepts only an explicit nonblank `CLAUDE_CODE_OAUTH_TOKEN` in its isolated SDK run. Normal TFactory client authentication keeps its existing behavior. The three-field designer request still works. A fourth optional `max_budget_usd` has numeric bounds `0 < value <= 1` and is forwarded only when present. The existing bundle and served-model and usage receipt remain compatible with [Factory #3975](https://github.com/olafkfreund/Factory/pull/3975).

## Steps

1. **Isolate authentication before SDK construction.** In `apps/backend/agents/acceptance_design.py:282`, require the explicit nonblank token, create the temporary HOME and cwd, and install the child runtime allowlist before resolving the model or constructing the SDK client. Limit inherited variables to the token and required launch, locale, and TLS settings. Restore the caller environment in `finally`, including construction failures. In `apps/backend/core/client.py:520,591`, pass only the explicit token on this acceptance-design branch. Bypass saved profiles, normal CLI credential stores, and proxy routing on this branch. Preserve empty settings, disabled tools and MCP, disabled memory and persistence, the existing one-turn and timeout limits, and fixed sanitized diagnostics. Preserve all ordinary-client auth and arguments. Extend the fake SDK test at `tests/test_acceptance_design.py:118` to catch SDK construction before isolation, unexpected profile or proxy reads, missing/blank tokens, provider auth failure, and leaked fake credential or raw diagnostics. Run the three offline test modules below.
2. **Accept the optional smoke budget.** In `apps/backend/agents/acceptance_design.py:66,282`, extend the strict request parser to accept `max_budget_usd` only when it is a finite JSON int or float, excludes bool, and is in `(0, 1]`. Reject attempts with unknown keys, booleans, strings, null, invalid numbers, or limits outside the range before creating the SDK client. Pass the valid option through the acceptance-design branch of `apps/backend/core/client.py:591` to `ClaudeAgentOptions.max_budget_usd`, and leave it unset on the legacy three-field request. Do not modify result validation or the served-model and measured cost receipt. Exercise the fake SDK subprocess protocol in `tests/test_acceptance_design.py` with legacy, valid, and invalid requests. Verify the exact synthetic smoke request shape from Factory #3975. The SDK limit does not guarantee zero provider-side overrun. Factory accounts for actual spend before its own dispatch gate.
3. **Verify and hand off the compatible revision.** Run the checks below and compare the source changes against the three declared paths. Prepare a `dev` PR linking all three artifacts with `Closes #1731` after the owner authorizes the push. Once merged, give Factory the fetchable compatible revision. A real provider smoke is a separately authorized action. Do not run any provider call, service dispatch, or deployment as part of these steps.

## Tests

- With the existing backend interpreter, run `unshare --user --map-root-user --net "$TF_PYTHON" -m pytest -q tests/test_acceptance_design.py tests/test_gen_functional_session.py tests/test_auth_refreshable.py`. All pass, including early refusal, env restoration, protocol compatibility and sanitization. Make client construction assert isolation and make the ordinary-client checks cover the unchanged refreshable path.
- With Ruff 0.15.17 and mypy 1.20.1, run `ruff check apps/backend/agents/acceptance_design.py apps/backend/core/client.py tests/test_acceptance_design.py`, `ruff format --check apps/backend/agents/acceptance_design.py apps/backend/core/client.py tests/test_acceptance_design.py`, `python3 scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts`, and the same ratchet command with `--tool mypy`. Run `git diff --check origin/dev...HEAD` and review `git diff --name-only origin/dev...HEAD` against `files:`.
- After an approved merge, `git fetch origin dev` and `git merge-base --is-ancestor "$TF_DESIGNER_SHA" origin/dev`. Report SDK provider authentication as unverified until an authorized smoke passes.

## Rollback

Revert the designer change with the dependent Factory draft coordinated first. Keep the normal client paths and prior evidence.

## Deviations

None yet.

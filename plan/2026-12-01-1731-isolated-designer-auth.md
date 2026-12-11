---
status: approved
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

1. **Isolate authentication before SDK construction.** In `apps/backend/agents/acceptance_design.py:282`, require the explicit nonblank token, create the temporary HOME and cwd, and install the child runtime allowlist before resolving the model or constructing the SDK client. Allow only `CLAUDE_CODE_OAUTH_TOKEN`, `PATH`, `LANG`, `LANGUAGE`, standard `LC_*` locale variables, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `NIX_SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, and `NODE_EXTRA_CA_CERTS` when present. Set HOME and TMPDIR to the temporary directory and set only the existing Git and SDK isolation variables. Do not inherit proxy or alternate credential variables. Restore the caller environment in `finally`, including construction failures. In `apps/backend/core/client.py:520,591`, pass only the explicit token on this acceptance-design branch. Bypass saved profiles, normal CLI credential stores, and proxy routing on this branch. Preserve empty settings, disabled tools and MCP, disabled memory and persistence, the existing one-turn and timeout limits, and fixed sanitized diagnostics. Preserve all ordinary-client auth and arguments. Extend the fake SDK test at `tests/test_acceptance_design.py:118` to catch SDK construction before isolation, missing/blank tokens, provider auth failure, and environment restoration on client-construction failure. Plant decoy TFactory and Claude credential files under a test-only parent HOME and set fake `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `HTTP_PROXY`, and `HTTPS_PROXY`. Assert the exact child environment and SDK credential, guard against reading the decoys, and assert the sentinels and provider diagnostic are absent from stdout, stderr, and captured logs on each failure path. Run the three offline test modules below.
2. **Accept the optional smoke budget.** In `apps/backend/agents/acceptance_design.py:66,282`, extend the strict request parser to accept `max_budget_usd` only when it is a finite JSON int or float, excludes bool, and is in `(0, 1]`. Reject attempts with unknown keys, booleans, strings, null, invalid numbers, or limits outside the range before creating the SDK client. Pass the valid option through the acceptance-design branch of `apps/backend/core/client.py:591` to `ClaudeAgentOptions.max_budget_usd`, and leave it unset on the legacy three-field request. Do not modify result validation or the served-model and measured cost receipt. Exercise the fake SDK subprocess protocol in `tests/test_acceptance_design.py`. Accept a legacy request, a small positive limit and exactly 1. Reject 0, a negative value, just above 1, `NaN`, both infinities, booleans, strings, null, and unknown keys before SDK construction. Assert that with and without a budget the bundle response preserves the served model and measured SDK cost. Reproduce the fixed input from Factory #3975 at `f3cd193` in the protocol test. Its `spec_text` is `# Addition\n\n## Acceptance Criteria\n\n- add(2, 3) returns 5.\n` and its `files` mapping contains `addition.py` with `def add(a, b):\n    raise NotImplementedError\n`. Derive `base_sha` as the first 40 hex characters of SHA-256 of the sorted-key JSON of those two fields. Add `max_budget_usd` only for the smoke request. The SDK limit does not guarantee zero provider-side overrun. Factory accounts for actual spend before its own dispatch gate.
3. **Verify and hand off the compatible revision.** Run the checks below and compare the source changes against the three declared paths. Prepare a `dev` PR linking all three artifacts with `Closes #1731` after the owner authorizes the push. Once merged, give Factory the fetchable compatible revision. A real provider smoke is a separately authorized action. Do not run any provider call, service dispatch, or deployment as part of these steps.

## Tests

- Set `TF_PYTHON` to this repo's existing backend venv interpreter (`apps/backend/.venv/bin/python` in the primary checkout) and verify it is executable. Run `"$TF_PYTHON" -c 'from dataclasses import fields; from claude_agent_sdk import ClaudeAgentOptions; assert any(f.name == "max_budget_usd" for f in fields(ClaudeAgentOptions))'` against the pinned SDK. Run `unshare --user --map-root-user --net "$TF_PYTHON" -m pytest -q tests/test_acceptance_design.py tests/test_gen_functional_session.py tests/test_auth_refreshable.py`. All pass, including early refusal, env restoration, protocol compatibility and sanitization. Make client construction assert isolation. Rerun the ordinary-client tests unchanged. If user namespaces are unavailable, run the fake-only tests with the test suite's network access forbidden and report the missing namespace check.
- With Ruff 0.15.17 and mypy 1.20.1, run `ruff check apps/backend/agents/acceptance_design.py apps/backend/core/client.py tests/test_acceptance_design.py`, `ruff format --check apps/backend/agents/acceptance_design.py apps/backend/core/client.py tests/test_acceptance_design.py`, `python3 scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts`, and the same ratchet command with `--tool mypy`. Run `git diff --check origin/dev...HEAD` and review `git diff --name-only origin/dev...HEAD` against `files:`.
- After an approved merge, set `TF_DESIGNER_SHA` to the compatible implementation or merge commit reported by GitHub. Run `git fetch origin dev` and `git merge-base --is-ancestor "$TF_DESIGNER_SHA" origin/dev`. Report SDK provider authentication as unverified until an authorized smoke passes.

## Rollback

Revert the designer change with the dependent Factory draft coordinated first. Keep the normal client paths and prior evidence.

## Draft review

Claude Opus found that the fake SDK could hide unsupported budget options and requested exact auth isolation, receipt, and protocol checks. The plan now names the real installed SDK check and tests competing credentials, log redaction, the numeric bounds, and Factory's pinned synthetic fixture. Source inspection confirmed the real SDK exposes `max_budget_usd`. The reviewer did not inspect source or run tests.

## Deviations

- TFactory's pinned ratchet runs Ruff and mypy in one invocation. The manager used the combined command from the plan without a separate `--tool mypy` invocation, which this script does not support.

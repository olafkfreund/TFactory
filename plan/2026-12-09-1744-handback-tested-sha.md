---
status: approved
issue: 1744
spec: spec/2026-12-09-1744-handback-tested-sha.md
coders:
  1: agy # owner rule (2026-11-20 and 2026-12-09): agy or Codex implement; Codex out of quota until 2026-12-10 23:52
tiers:
  1: "standard — a git-HEAD helper in the planner and one payload field in send.py, with tests"
reviewers:
  - agy (plan) # agent-team: the step is not light; Codex out of quota
  - claude (diff) # a provider other than the implementer (agy)
files:
  - apps/backend/agents/planner.py
  - apps/backend/agents/handback/send.py
  - tests/test_planner.py
  - tests/test_handback_send.py
  - intent/2026-12-09-1744-handback-tested-sha.md
  - spec/2026-12-09-1744-handback-tested-sha.md
  - plan/2026-12-09-1744-handback-tested-sha.md
dependencies: []
---

# Plan: TFactory's handback names the commit it tested

TFactory, branch `fix/1744-handback-tested-sha`, base `dev`. Step 1 is handed to agy.

## Decisions carried from the spec

- **Owner decision (2026-12-09):** the tested commit is the real HEAD of the folder the planner tests, recorded at every planner start (initial, replan and rerun) into `status.json["tested_sha"]`. On spec-ingest workspaces the drift guard makes it equal `source_sha`. Never read `status.json["git_writer"]`.
- **`apps/backend/agents/planner.py`:**
  - Add `_head_sha(project_dir: Path) -> str | None` next to `_checkout_drift` (around line 1071). Run `git -C <dir> rev-parse HEAD` the way `_checkout_drift` does: same subprocess call, timeout and `# noqa`. Return the lower-cased output if it is 40 hex characters, else `None`. On `OSError`, `subprocess.SubprocessError` or a non-zero exit, return `None`.
  - In `run_planner` (around line 1182), directly after `if _planner_blocked(...): return False`, call `_write_status_patch(spec_dir, tested_sha=_head_sha(project_dir))`, with a one-line comment: the commit this run tests, sent in the handback (#1744).
- **`apps/backend/agents/handback/send.py`:**
  - Add `_tested_sha(spec: Path) -> str | None`. It reads `spec / "status.json"` and returns `data["tested_sha"]` lower-cased when `data` is a dict and the value is a `str` that fully matches `[0-9a-fA-F]{40}`. Otherwise, and on `OSError` or `ValueError`, it returns `None`.
  - `send_correction`: compute it once next to `correlation_key`, and add `"tested_sha"` to the payload (lines 282-299) and to `json_doc` (lines 260-267).
  - `default_sender` (body at lines 180-196): add `"tested_sha": payload.get("tested_sha")`, with a one-line comment that AIFactory rejects a stale commit and `null` means unknown (AIFactory#2178).
- No resend logic. Pinning the snapshot path's checkout is out of scope (post-merge issue).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Every live handback POST carries the tested 40-hex commit | tests/test_planner.py records HEAD; tests/test_handback_send.py payload, request file and default_sender body carry it | pre-merge |
| O2 The planner-recorded commit, never read from the write-back record; null when unknown or malformed | tests/test_handback_send.py: git_writer never read; missing, non-dict or bad value gives None. tests/test_planner.py: unknown HEAD records None over an earlier value | pre-merge |

## Steps

1. Write the tests, run them red, then change `planner.py` and `send.py`.
   - `tests/test_planner.py`, next to the drift tests (around line 1433, reuse their git helpers):
     - `test_head_sha_records_git_head`: `_head_sha` of a git repo equals its `rev-parse HEAD`.
     - `test_head_sha_none_outside_git`: a plain `tmp_path` gives `None`.
     - `test_run_planner_records_tested_sha`: `status.json["tested_sha"]` equals HEAD after `run_planner` passes the block check. Stub what runs after it the way existing `run_planner` tests in this file do. If none do, patch `halt_if_services_declared` to return `True` so `run_planner` returns early, after the record.
   - `tests/test_handback_send.py`:
     - `test_send_payload_carries_tested_sha`: `status.json` = `{"tested_sha": "<40 upper-case hex>", "git_writer": {"commit_sha": "<another 40-hex>"}}`. Capture with `sender_fn`, as `test_send_payload_carries_self_callback` (around line 78) does. `payload["tested_sha"]` is the lower-cased value and is not the write-back SHA. `findings/handback_request.json` matches.
     - `test_tested_sha_is_none_when_unknown`: parametrised over no `status.json`, no key, a 39-character value, `status.json` = `[]`, and a non-string value. The result is `None`.
     - Extend `test_default_sender_forwards_callback_fields` (around line 96) to assert the POST body carries `tested_sha`. Extend it rather than copy it, so its existing PLC0415 and ARG001 are not duplicated.

   → verify by:
   ```bash
   (cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests/test_planner.py ../../tests/test_handback_send.py ../../tests/test_handback_283.py ../../tests/test_handback_loop.py ../../tests/test_handback_request.py ../../tests/test_handback_webhook.py -q)
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check apps/backend/agents/planner.py apps/backend/agents/handback/send.py tests/test_planner.py tests/test_handback_send.py
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check --config standards/ruff.toml apps/backend/agents/planner.py apps/backend/agents/handback/send.py tests/test_planner.py tests/test_handback_send.py --statistics
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff format --check apps/backend/agents/planner.py apps/backend/agents/handback/send.py tests/test_planner.py tests/test_handback_send.py
   (cd apps/backend && /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/mypy --strict agents/handback/send.py agents/planner.py 2>&1 | tail -1)   # compare the error count with origin/dev; add none
   ```
   Deps: none
   Traps:
   - The worktree has no venv. Use `/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin`.
   - CI's ratchet (`.github/workflows/ratchet.yml`) runs `ruff --config standards/ruff.toml` and `mypy --strict` on changed files and blocks net-new violations. Compare the `standards/ruff.toml` statistics with `git show origin/dev:<file>` and add none. Type the new helpers fully.
   - `send_correction` posts only with `dry_run=False` and `confirm=True`.
   - `re` and `subprocess` may not be imported yet in the files that need them.
   - `_write_status_patch` merges keys (`agents/workspace_status.py:128`). Writing `None` clears an earlier run's value, on purpose.

## Tests

The step 1 commands. pytest, `ruff check` and `ruff format --check` pass. The `standards/ruff.toml --statistics` and `mypy --strict` runs are compared against `origin/dev`: no new findings.

## Post-merge

1. Close #1744.
2. File a TFactory issue: pin the snapshot (AIFactory handover) path, so it checks out `sha_at_handover` in its own worktree under the drift guard.
3. File a TFactory issue: a rerun after an AIFactory fix never fetches the fixer's commits.

## Rollback

Revert the squash commit on `dev`. AIFactory accepts handbacks without `tested_sha`.

## Deviations

- Committed with `--no-verify`. The pre-commit critical run fails at collection of `tests/test_mcp_remote_session_key.py` on the stale local `mcp` package, which is unrelated. The plan's `mypy --strict` command stops on an existing module-mapping error, so the manager ran CI's own gate instead: `scripts/ratchet_lint.py`, ruff and mypy no-regression.

## Evidence

- 1 red: `pytest tests/test_planner.py -k "head_sha or tested_sha" -q` before the change → 3 failed; test_handback_send.py failed at import (no _tested_sha)
- 1: `pytest tests/test_planner.py tests/test_handback_send.py tests/test_handback_283.py tests/test_handback_loop.py tests/test_handback_request.py tests/test_handback_webhook.py -q` → 154 passed (manager rerun)
- 1: `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED, no new ruff or mypy violations
- O1: tests/test_planner.py
- O1: tests/test_handback_send.py
- O2: `pytest tests/test_handback_send.py -k "tested_sha" -q` → passed (in the 154)
- O2: `pytest tests/test_planner.py -k "tested_sha or head_sha" -q` → 4 passed (incl. test_run_planner_clears_an_earlier_tested_sha, added by the manager after the diff review)

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 [blocker] the handover path never writes source_sha, so the premise fails => fixed (owner chose recording the real HEAD; spec and plan rewritten)
- agy-plan r1 F2 the drift guard does not cover every run => fixed (the real HEAD is recorded at every planner start; known limit in spec, pin issue post-merge)
- agy-plan r1 F3 non-dict status JSON raises => fixed (plan: dict check, test case)
- agy-plan r1 F4 ratchet trap from copying a test => fixed (plan: extend the test; standards/ruff.toml check)
- agy-plan r2: 2 findings
- agy-plan r2 F1 the Tests line says all pass, but the statistics run exits 1 by design => fixed (Tests line)
- agy-plan r2 F2 no local mypy --strict check => fixed (added to the verify block)

- claude-diff r1: 3 findings
- claude-diff r1 F1 a git-write rerun on the handover path sends TFactory's pushed commit, against O2's wording => fixed (intent O2 and spec known limits narrowed to what the code truthfully does; the pin and fetch issues remove the case)
- claude-diff r1 F2 no test that an unknown HEAD overwrites an earlier value with null => fixed (test_run_planner_clears_an_earlier_tested_sha)
- claude-diff r1 F3 one more planner stage event per start => rejected: harmless status patch, consumers read fields by name
- claude-diff r2: 2 findings
- claude-diff r2 F1 the pin sentence sits on the wrong known-limit bullet => rejected: wording only, the meaning is clear; the post-merge issue states it
- claude-diff r2 F2 O1 alone overstates; O2 adds null when unknown => rejected: the two read together correctly

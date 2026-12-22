---
status: approved
issue: 1795
spec: spec/2026-12-12-1795-handback-rebuilds-worktree.md
tiers:
  1: "standard — local change to one recovery path, with new and rewritten regression checks"
reviewers:
  - claude (plan) # batch rule (2026-12-12): the manager session (Opus) reviews the plan; the step is not light
  - claude (diff) # manager decision (2026-12-12): Opus reviews the diff; the implementer is Fable
files:
  - apps/backend/agents/handback/rerun.py
  - apps/backend/agents/liveness_sweep.py # comment only
  - tests/test_handback_rerun.py
  - tests/test_handback_webhook.py
  - plan/2026-12-12-1795-handback-rebuilds-worktree.md
dependencies:
  - "TFactory#1788 (PR #1792): _add_spec_worktree builds into an empty path under the spec lock; this branch is cut from fix/1788-handback-advance-keeps-worktree"
---

# Plan: a handback after a restart rebuilds the spec worktree instead of failing

TFactory, branch `fix/1795-handback-rebuilds-worktree`, cut from `origin/fix/1788-handback-advance-keeps-worktree` at `b326c072` because PR #1792 is not on `dev` yet. Lines read at that commit. The PR says `Closes #1795` and is opened as a draft stacked on `fix/1788-handback-advance-keeps-worktree`, so its diff shows this change only. After #1792 merges, the branch is rebased on `origin/dev` and the PR retargeted to `dev`.

## Decisions carried from the spec

- **D1** `advance_to_fix` (`apps/backend/agents/handback/rerun.py:115-160`): delete the early return at `:129-130` (`if not worktree.is_dir(): return "no per-spec worktree to move"`). `_add_spec_worktree` builds the tree from `head_sha` when the path is empty; it needs neither the old tree nor the old per-spec ref.
- **D2** Previous commit, computed before `_add_spec_worktree` runs:
  ```python
  from agents.handback.send import _tested_sha  # noqa: PLC0415
  old = (_git_head(worktree) if worktree.is_dir() else "") or _tested_sha(spec_dir)
  ```
  and the status write becomes `{"fix_shas": {"from": old or None, "to": head_sha}}`. `from` is the old HEAD, else `tested_sha`, else `null`; never `""`.
- **D3** Docstring of `advance_to_fix`: replace "refuses immediately when the spec has no per-spec ``.worktree`` directory" with "a missing ``.worktree`` (startup GC, #1795) is rebuilt on the fixer commit".
- **D4** `apps/backend/agents/liveness_sweep.py:57-62`: the comment's last sentence ("GC'ing a still-needed one would only degrade a later rerun to the shared-clone fallback, which is already handled.") becomes: "A ``triaged`` spec may still get a fix handback: ``advance_to_fix`` rebuilds its worktree on the fix commit (#1795). Any other rerun of a GC'd spec falls back to the shared clone." No code change in that file.
- **Not changed:** `_add_spec_worktree`, `gc_terminal_worktrees`, `_GC_TERMINAL_STATUSES`, the route, `_rerun_sut_dir`. Option (b) of the issue and the several-replicas race are out of scope.
- **Accepted change (confirmed in plan review r1):** a spec without a worktree that gets a handback with `head_sha` and `source_branch` now gets a worktree on the fix commit instead of a 409, with no guard. Since #1404 a target-mode ingest on a git root gets a worktree anyway; a non-git project root still gets the 409 from `_add_spec_worktree`'s warning.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A handback for a spec without .worktree rebuilds it on head_sha and the re-test proceeds | rewritten no-worktree test, new GC-then-advance test, rewritten webhook test | pre-merge |
| O2 fix_shas.from is the old HEAD, else tested_sha, else null | fix_shas asserts in those tests and in the existing success test | pre-merge |
| O3 Handbacks with a worktree and all failure paths are unchanged | the rest of test_handback_rerun.py and test_handback_webhook.py | pre-merge |
| O4 The liveness_sweep comment states the current cost of a removed worktree | diff of liveness_sweep.py is the comment only; tests/test_liveness_sweep.py passes | pre-merge |

## Steps

1. Tests first, red run, then D1-D4.
   - `tests/test_handback_rerun.py`:
     - Rewrite `test_advance_to_fix_no_worktree_returns_reason_without_writing` (`:448`) as `test_advance_to_fix_rebuilds_a_missing_worktree`: `_seed_fix_repo(tmp_path, with_worktree=False)`; add `"tested_sha": sha_a` to the seeded `status.json`; `advance_to_fix(sd, "proj", sha_b, branch, root=tmp_path)` returns `None`; `.worktree` HEAD is `sha_b`; `source.json` has `source_sha == sha_b`; `status["fix_shas"] == {"from": sha_a, "to": sha_b}`; the base clone's HEAD is unchanged.
     - New `test_advance_to_fix_without_tested_sha_records_null`: the same without `tested_sha`; `fix_shas == {"from": None, "to": sha_b}`.
     - New `test_advance_to_fix_after_startup_gc`: `_seed_fix_repo(tmp_path)` (worktree on A, status `triaged`); call `agents.liveness_sweep.gc_terminal_worktrees(tmp_path)`; assert `.worktree` is gone and `git rev-parse --verify refs/tfactory/specs/001-x` fails in the base clone (if either does not hold, stop: the scenario is not reproduced); then advance to B and assert `None`, HEAD `sha_b`, `_worktree_count(base_clone) == 2` (the count is also 2 right after the GC, because the stale entry is still listed; only the value after the advance shows a missed prune, which would give 3), and `_assert_no_side_paths(sd)`.
   - `tests/test_handback_webhook.py`: rewrite `test_missing_worktree_returns_409_and_keeps_state` (`:561`) as `test_missing_worktree_is_rebuilt_and_retested`, mirroring the success test above it (`:487-524`): `_seed_git_task(tmp_path, with_worktree=False, branch=branch)`; `res["action"] == "retest"`; `.worktree` HEAD is `sha_b`; the planner was scheduled with `project_dir == sd / ".worktree"`; `planner._checkout_drift(sd, sd / ".worktree") is None`; `status["fix_shas"] == {"from": None, "to": sha_b}` (the seeded status has no `tested_sha`; if it has one, assert that value instead).
   - Typed signatures and `-> None` on every new or renamed test.
   → verify by (repo root):
   ```bash
   V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_handback_webhook.py tests/test_liveness_sweep.py tests/test_handover_worktree.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   git diff origin/fix/1788-handback-advance-keeps-worktree -- apps/backend/agents/liveness_sweep.py
   ```
   The ratchet must say PASSED; the last diff shows comment lines only.
   Red run: the three rerun tests and the webhook test before D1 fail with "no per-spec worktree to move" (a 409 in the webhook test).
   Deps: none inside this plan; PR #1792 for the base (see `dependencies:`)
   Traps:
   - Until #1792 is on `dev`, `--base origin/dev` makes the ratchet gate #1788's files too. If it reports violations in files this plan does not touch, rerun with `--base origin/fix/1788-handback-advance-keeps-worktree`, record both results, and do not fix #1788's files here.
   - `rerun.py` imports lazily to avoid a cycle with `task_control`; keep the `_tested_sha` import inside the function.
   - `_git_head` on a missing directory returns `""`; the `is_dir()` guard only saves a failing `git` call. Do not drop the `or _tested_sha(...)`.
   - `gc_terminal_worktrees` takes the workspace root (`tmp_path` in these tests), not the spec dir.
   - Tests that inject git faults (`_inject_git_fault`) and the lock tests must stay untouched and green.
   - Known local issue: pre-commit may fail on `test_mcp_remote_session_key`; commits use `--no-verify`.

## Post-merge

None.

## Tests

The commands under step 1: all pass, none of the new or rewritten tests skipped, the ratchet says PASSED.

## Rollback

Revert the merge commit. No schema, config or data change; a `fix_shas.from` of `null` written meanwhile is read by nothing.

## Deviations

- Step 1: the rewritten webhook test asserts `called == [sd / ".worktree"]` with the file's own keyword-only planner stub, instead of copying the success test's recording stub.
- Step 1: a small `_set_status` helper was added to `tests/test_handback_rerun.py` to put `tested_sha` into the seeded `status.json`.

## Evidence

- 1: `pytest tests/test_handback_rerun.py tests/test_handback_webhook.py tests/test_liveness_sweep.py tests/test_handover_worktree.py` → 109 passed
- 1: `scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none
- 1: `scripts/ratchet_lint.py --base origin/fix/1788-handback-advance-keeps-worktree ...` → ratchet PASSED, gating rerun.py and liveness_sweep.py only
- 1: `pytest tests/test_handback_rerun.py tests/test_handback_webhook.py` (before the fix) → 4 failed, 53 passed: 'no per-spec worktree to move' and the 409
- O1: `pytest tests/test_handback_rerun.py -k "missing_worktree or startup_gc"` → passed: the tree is rebuilt on the fix commit, also after the real gc_terminal_worktrees removed the tree and the ref
- O1: `pytest tests/test_handback_webhook.py -k missing_worktree` → passed: action retest, planner scheduled on .worktree, no checkout drift
- O2: `pytest tests/test_handback_rerun.py -k "advance_to_fix"` → passed: from is the old HEAD, tested_sha, or null
- O3: `pytest tests/test_handback_rerun.py tests/test_handback_webhook.py` → 57 passed, the unknown-sha, failed-add, lock and no-branch cases unchanged
- O4: `git diff origin/fix/1788-handback-advance-keeps-worktree -- apps/backend/agents/liveness_sweep.py` → comment lines only; tests/test_liveness_sweep.py passes

## Review triage

- claude-plan r1: 5 findings
- claude-plan r1 F1 the webhook test should mirror the success test: assert _checkout_drift is None and fix_shas from => fixed (plan)
- claude-plan r1 F2 _project_root falls back to the server cwd as the base clone (predates this change) => deferred: #1798
- claude-plan r1 F3 advance_to_fix passes no git_env, so the fetch has no per-request git auth (pre-existing) => deferred: #1797
- claude-plan r1 F4 the GC test should assert the literal _worktree_count == 2 after the advance => fixed (plan)
- claude-plan r1 F5 both reviewers are Claude; agent-team policy names Codex for the plan and another provider for the diff => rejected: the owner-approved batch rule for 2026-12-12 has the Opus manager session review plan and diff; the frontmatter now says so
- claude-diff r1: not obtained (pending the manager's diff review of this PR)
- claude-diff r1: 2 findings
- claude-diff r1 F1 files: omits the intent and spec files in the diff => rejected: workflow artifacts outside files:
- claude-diff r1 F2 _set_status writes status.json without indent => rejected: harmless in tests

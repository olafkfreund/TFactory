---
status: approved
issue: 1795
intent: intent/2026-12-12-1795-handback-rebuilds-worktree.md
---

# Spec: a handback after a restart rebuilds the spec worktree instead of failing

## Design

**`advance_to_fix`** (`apps/backend/agents/handback/rerun.py:115-160`).

- Remove the early return at `:129-130`. `_add_spec_worktree` (as reworked in #1788) already builds the tree when the path is empty: it pins `refs/tfactory/specs/<spec_id>` to `head_sha` (fetching the commit from origin when the base clone lacks it), stages the new tree and swaps it in under the spec lock. It needs neither the old tree nor the old ref, which the GC deleted.
- The previous commit for `fix_shas`:
  ```python
  old = (_git_head(worktree) if worktree.is_dir() else "") or _tested_sha(spec_dir)
  ```
  `_tested_sha` is the existing reader in `agents/handback/send.py:93` (validated 40-hex from `status.json`, or `None`), imported lazily like the module's other imports. It is read before `_add_spec_worktree` runs. `fix_shas` is written as `{"from": old or None, "to": head_sha}`, so an unknown previous commit is `null`. Nothing reads `fix_shas` today (`git grep fix_shas` finds only this writer and tests).
- The docstring loses "refuses immediately when the spec has no per-spec `.worktree` directory" and says a missing tree is rebuilt.
- Everything after the add (source.json, guard base, status.json) is unchanged. A failure of `_add_spec_worktree` still returns its warning, which the route turns into 409 `checkout_failed`.

**Comment** (`apps/backend/agents/liveness_sweep.py:57-62`): replace the last sentence with one saying that a `triaged` spec may still get a fix handback, which rebuilds the worktree from the fix commit (#1795), and that other reruns fall back to the shared clone.

**Specs that never had a worktree.** A target-mode ingest has no `.worktree` by design. A handback for it that carries `head_sha` and `source_branch` used to get the same 409; it now gets a worktree on the fix commit, and the rerun resolves to it (`_rerun_sut_dir`). That is the tree the fix was made on, and a non-git project root still fails with `_add_spec_worktree`'s "not a git repo" warning and the 409.

## Alternatives rejected

- **Option (b), the sweep skips triaged specs with an open handback cycle.** Left out by the manager's decision for this issue; it also keeps every waiting spec's tree on a small PVC.
- **Remove `triaged` from `_GC_TERMINAL_STATUSES`.** Triaged specs that never get a fix would keep their tree forever.
- **Tell a GC'd tree from a never-present one (source.json `worktree: null`) and keep refusing the second.** Only the spec-ingest path writes that key; the MCP handover does not, so the test is unreliable, and refusing leaves the fix untested.
- **Write `""` to `fix_shas.from`.** An empty string looks like a value; `null` says unknown.

## Risks

- A handback now succeeds where it returned 409, for target-mode specs too (above). The 409 had no other consumer than AIFactory's retry.
- The rebuilt tree comes from `head_sha` alone; if the commit is on neither the base clone nor origin, the existing "unknown commit" warning and the 409 apply.
- The several-replicas race in the issue stays open (needs option (b)).
- This branch is cut from PR #1792's branch. If #1792 changes before it merges, this branch rebases.

## Verification

- O1: `tests/test_handback_rerun.py`: (1) the existing no-worktree test is rewritten: a seeded spec without `.worktree` gets `None` from `advance_to_fix`, `.worktree` HEAD is `head_sha`, `source.json` is updated and the base clone's HEAD is unchanged; (2) a new test builds the worktree on A, runs the real `gc_terminal_worktrees` on the workspace (status `triaged`), asserts the tree is gone, then advances to B with the same asserts. `tests/test_handback_webhook.py`: `test_missing_worktree_returns_409_and_keeps_state` becomes a success case (no exception, worktree on `head_sha`, the planner scheduled). All three fail before the change with "no per-spec worktree to move".
- O2: in those tests, `fix_shas == {"from": <tested_sha>, "to": B}` when `status.json` has `tested_sha`, and `{"from": None, "to": B}` when it has none; the existing success test still sees `{"from": A, "to": B}`.
- O3: the rest of `tests/test_handback_rerun.py` and `tests/test_handback_webhook.py` pass unchanged (unknown sha, failed add, lock, concurrency, `head_sha` without `source_branch`).
- O4: the diff of `liveness_sweep.py` is the comment only; `tests/test_liveness_sweep.py` passes if present.

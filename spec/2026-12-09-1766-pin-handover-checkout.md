---
status: approved
issue: 1766
intent: intent/2026-12-09-1766-pin-handover-checkout.md
---

# Spec: test the commit AIFactory handed over

## Design

The handover path reuses the per-spec worktree that spec ingest already uses (#742). The only new mechanism is pinning that worktree to a commit we already know, instead of a branch we fetch.

1. **`_add_spec_worktree` accepts a known commit** (`apps/backend/agents/tools_pkg/tools/task_control.py:531`). Add a keyword `sha: str | None = None`, which must be 40 lower-case hex characters.
   - When `sha` is given:
     - If the commit is not already in the base clone (`git cat-file -e <sha>^{commit}`), fetch `branch` into `refs/tfactory/specs/<spec_id>` as today, ignoring a failure.
     - Require the commit to be present now.
     - Point the spec ref at it with `git update-ref refs/tfactory/specs/<spec_id> <sha>`.
     - Add the worktree from that ref as today. The existing check that the worktree's HEAD equals the target compares against `sha`.
   - When `sha` is None, nothing changes.
2. **The handover path** (`task_create_and_run`, around lines 1178-1260):
   - After the snapshot, if `snap.sha_at_handover` is None, unwind the workspace (`rmtree spec_dir`, as the `SnapshotError` path does) and return an error.
   - Otherwise call `_add_spec_worktree(base_clone=root_path, worktree=spec_dir/".worktree", branch=branch, spec_id=spec_id, sha=snap.sha_at_handover)`. Any warning it returns unwinds the workspace and returns an error. There is no fallback to the shared checkout.
   - Then add `source_sha` (= `sha_at_handover`) and `source_branch` (= `branch`) to `context/source.json`. The drift guard (`agents/planner.py`, `_checkout_drift`) reads it from there.
   - `schedule_planner` gets `project_dir=spec_dir/".worktree"`. Later stages and `_rerun_sut_dir` already resolve to `.worktree`.
3. **Cleanup:** none needed. `liveness_sweep` already removes `.worktree` and the spec ref of terminal specs (O5).

`sha_at_handover` comes from the snapshotter's `git rev-parse <branch>` in the project checkout. The commit is usually already local, so step 1 normally runs no fetch.

## Alternatives rejected

- **Check out `sha_at_handover` in the shared clone.** This is the cross-spec race that #742 removed.
- **A second worktree helper for handovers.** It would duplicate the hermetic git env, prune, verify and GC logic.
- **Fetch the branch instead of using the known commit.** The branch can move after the handover. Testing the commit AIFactory named is the point of this task.
- **Fall back to the shared checkout when the worktree fails.** That is the silent wrong-build verdict the intent removes (O4).

## Risks

- **Two specs adding worktrees to one clone at the same time.** This is the same exposure spec ingest has today. Git takes a lock on the worktree registry, and each spec has its own ref and path.
- **Disk use.** A worktree per handover duplicates the working tree until the spec is terminal and the sweep removes it. Spec ingest already does this.
- **Cluster mode** (`_cluster_create`) does not take this path. It is unchanged and out of scope.
- **Behaviour change:** a handover whose branch cannot be resolved now fails, where it used to test whatever the shared checkout held. This is intended (O4).

## Verification

- **O1:** a test with a temporary git repo. It runs the handover `task_create_and_run` with auto-plan stubbed and asserts three things:
  - `.worktree` HEAD equals `sha_at_handover`;
  - `source.json` has `source_sha` equal to it;
  - `schedule_planner` received `.worktree`.
  A drift-guard test moves the worktree HEAD and asserts that `_checkout_drift` reports drift.
- **O2:** the same test runs `_head_sha` (#1744) on the planner's `project_dir` and asserts it equals `sha_at_handover`.
- **O3:** two handovers for different commits of one repo. Each `.worktree` stays on its own commit, and the shared clone's HEAD does not move.
- **O4:** unresolvable branch, and a `sha` missing after the fetch. In both cases the call returns an error, `spec_dir` is gone, and no planner is scheduled.
- **O5:** the existing `liveness_sweep` worktree GC test, plus one case for a handover-created spec.

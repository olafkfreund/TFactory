---
status: approved
issue: 1788
intent: intent/2026-12-12-1788-handback-advance-keeps-worktree.md
---

# Spec: a failed move to the fix commit must not delete the spec worktree

## Design

The fix is in `_add_spec_worktree` (`apps/backend/agents/tools_pkg/tools/task_control.py`), the one place that replaces a spec worktree. `advance_to_fix` and `rerun.py` do not change.

- **D1 Build the new worktree before touching the old one.** When `worktree` already exists, `git worktree add --detach --force` targets a staging path next to it, `worktree.with_name(worktree.name + ".next")` (`<spec_dir>/.worktree.next`, same filesystem). It is still added from the per-spec ref, and the HEAD check against the pinned commit (#742) runs on the staging path. When no worktree exists (first ingest), the add goes straight to `worktree` as today.
- **D2 Swap only a verified tree.** After the HEAD check passes on the staging path:
  1. Clear the old worktree (D6).
  2. If a directory is still there (a partial delete, for example read-only cache directories), `os.rename` it to `<spec_dir>/.worktree.stale` and run `git worktree prune`, so its registry entry goes and the rerun target is never a gutted directory. If the rename fails, clear the staging path and return a warning.
  3. `git worktree move <staging> <worktree>`. A failed move clears the staging path and returns a warning through `_failure`.
- **D3 A failure before the swap leaves the old worktree alone.** On a failed add or a failed HEAD check, the staging path is cleared (D6) and the warning is returned as today. The old `.worktree` is not touched.
- **D4 Clear stale side paths first.** `.worktree.next` and `.worktree.stale` left by a killed process or an earlier partial delete are cleared (D6) before the add.
- **D5 The per-spec ref follows the kept tree.** When a call fails after it moved `refs/tfactory/specs/<id>` and the old worktree is still in place, `_failure` sets the ref back to that tree's HEAD (read before the pin). Otherwise it deletes the ref, as today.
- **D6 One way to clear a worktree path.** `git worktree unlock <path>`, then `git worktree remove -f -f <path>`, then `rmtree` if the directory is still there. The unlock and the double force remove an entry that a process killed during `worktree add` left locked ("initializing"); without them every later add fails.
- **D7 One replacement at a time per spec.** `_add_spec_worktree` holds an exclusive `fcntl.flock` on `<spec_dir>/.worktree.lock` from before the ref is fetched or pinned until it returns. A second call for the same spec waits. The handback route's guard is check-then-act, and no caller holds a per-task lock today.
- **D8 Paths are resolved.** `base_clone` and `worktree` are `.resolve()`d at the top, because they are passed to `git -C <base_clone>`.
- **D9 The jUnit upload skips the side paths.** `emit_verify_artifacts` (`apps/backend/agents/verify_artifacts.py`) uploads every `*.xml` under the spec dir. It skips files under `.worktree.next` and `.worktree.stale`. It keeps reading `.worktree`: the Go lane writes its jUnit report inside the worktree (`nix_env.py`, `_GOTEST_STAGE`).

Checked with git 2.56: `git worktree move` works for a tree whose index holds a submodule entry that is not initialized, which is what `worktree add` produces. The plan review confirmed that the image's git is new enough for `worktree move` (2.17).

## Alternatives rejected

- **Remove first, re-add the old commit when the add fails.** The restore runs under the same condition that just failed (a full disk fails both), so the spec can still end without a worktree.
- **Move the old tree aside and move it back when the move-in fails.** Git refuses to move a tree with initialized submodules or a lock, so it needs the D2 path as a fallback anyway, and a crash between the two moves needs recovery in `rerun.py`. That costs more than the window it closes (plan review F2, manager decision 2026-12-12).
- **Let `advance_to_fix` recreate a missing `.worktree`** (the issue's second idea). It repairs the retry, but between the failure and the retry a rerun without `head_sha` still verifies the shared clone. It also needs `advance_to_fix` to tell a lost worktree from a target-mode spec that never had one.
- **Move the worktree in place with `git checkout --force`.** A failure half-way leaves a mixed tree that a rerun would verify, and untracked files from the old run would survive.
- **Always stage, also on a first ingest.** It adds a move that can fail to a path that has nothing to protect.
- **A non-blocking lock.** The second caller would get a warning, which is terminal for an ingest. Waiting is bounded by the git timeouts of the first call.
- **Skip `.worktree` in the jUnit upload too.** It would drop the Go lane's real report.

## Risks

- A failed `git worktree move` after the old tree was removed still leaves the spec without `.worktree`. The window is one rename inside `<spec_dir>`, after the new tree is fully written and verified; the staging tree is cleared and the warning says which step failed. This is accepted.
- If `.worktree.stale` cannot be deleted and a later replacement again leaves a residue, the rename onto it fails and that call returns a warning with the residue still at `.worktree`.
- The swap needs disk space for two working trees of the spec for a moment. When space is short, the add fails and the old tree stays, which is the wanted result.
- A process killed between the add and the move leaves `.worktree.next` until the next call for that spec clears it (D4). Terminal-spec cleanup only removes `.worktree`.
- The moved worktree's registry name in the base clone comes from the staging name, not `.worktree`. Nothing under `apps/` reads registry names.
- The lock is per process host: `flock` on the workspace volume. It does not coordinate pods that do not share that volume; they do not share the spec dir either.

## Verification

- O1: real-git tests in `tests/test_handback_rerun.py`. The fault wrapper around `subprocess.run` in `task_control` lets the first `git worktree add` run and then reports exit 128, so a real staging tree and registry entry exist. After `advance_to_fix` returns its warning, `.worktree` is a directory on commit A with A's file content, `_rerun_sut_dir` returns it, the per-spec ref points at A, and `source.json` and `status.json` are unchanged.
- O2: the same test calls `advance_to_fix` again without the fault: it returns `None`, and `.worktree` is on commit B with B's file content.
- O3: after the failed call and after the retry, `.worktree.next` and `.worktree.stale` do not exist and `git worktree list --porcelain` in the base clone shows two worktrees. Further tests:
  - a failed `git worktree move`: the warning names the move, and no staging tree or extra registry entry is left;
  - a partial delete of the old tree: the residue ends at `.worktree.stale`, `.worktree` is on commit B, and the next call removes the residue;
  - a registered, locked `.worktree.next` and a stale `.worktree.stale`: the move succeeds and both are gone;
  - the lock: a call waits while another holder has `.worktree.lock`, and two concurrent calls for one spec both return `None` with one tree on commit B and no leftovers;
  - the jUnit sweep lists a report under `.worktree` and none under `.worktree.next` or `.worktree.stale`.
- Regression: the existing worktree tests (`tests/test_handback_rerun.py`, `tests/test_handover_worktree.py`, `tests/test_handback_webhook.py`, `tests/test_liveness_sweep.py`) stay green.

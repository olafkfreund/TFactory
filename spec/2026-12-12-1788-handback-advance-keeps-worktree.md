---
status: approved
issue: 1788
intent: intent/2026-12-12-1788-handback-advance-keeps-worktree.md
---

# Spec: a failed move to the fix commit must not delete the spec worktree

## Design

The fix is in `_add_spec_worktree` (`apps/backend/agents/tools_pkg/tools/task_control.py`), the one place that replaces a spec worktree. `advance_to_fix` and `rerun.py` do not change.

- **D1 Build the new worktree before touching the old one.** When `worktree` already exists, `git worktree add --detach --force` targets a staging path next to it, `worktree.with_name(worktree.name + ".next")` (`<spec_dir>/.worktree.next`, same filesystem). It is still added from the per-spec ref, and the HEAD check against the pinned commit (#742) runs on the staging path. When no worktree exists (first ingest), the add goes straight to `worktree` as today.
- **D2 Swap only a verified tree.** After the HEAD check passes on the staging path: remove the old worktree with the existing `git worktree remove --force` plus `rmtree` fallback, then `git worktree move <staging> <worktree>`. A failed move returns a warning through `_failure`.
- **D3 A failure before the swap leaves the old worktree alone.** On a failed add or a failed HEAD check, the staging path is cleared (`git worktree remove --force`, then `rmtree` if it is still there) and the warning is returned as today. The old `.worktree` is not touched.
- **D4 Clear a stale staging path first.** A staging directory left by a killed process is cleared, the same way, before the add.
- **D5 The per-spec ref on failure is unchanged.** `_failure` still deletes `refs/tfactory/specs/<id>` when this call wrote it. Nothing reads that ref except the add itself and the terminal-spec cleanup; the kept worktree holds its commit through its own HEAD, and a retry pins the ref again.

Checked with git 2.56: `git worktree move` works for a tree whose index holds a submodule entry that is not initialized, which is what `worktree add` produces.

## Alternatives rejected

- **Remove first, re-add the old commit when the add fails.** The restore runs under the same condition that just failed (a full disk fails both), so the spec can still end without a worktree.
- **Let `advance_to_fix` recreate a missing `.worktree`** (the issue's second idea). It repairs the retry, but between the failure and the retry a rerun without `head_sha` still verifies the shared clone. It also needs `advance_to_fix` to tell a lost worktree from a target-mode spec that never had one.
- **Move the worktree in place with `git checkout --force`.** A failure half-way leaves a mixed tree that a rerun would verify, and untracked files from the old run would survive.
- **Always stage, also on a first ingest.** It adds a move that can fail to a path that has nothing to protect.
- **Restore the ref to the old commit on failure.** No reader needs it (D5).

## Risks

- A failed `git worktree move` after the old tree was removed still leaves the spec without `.worktree`. The window is one rename inside `<spec_dir>`, after the new tree is fully written and verified; the staging tree is cleared and the warning says which step failed.
- The swap needs disk space for two working trees of the spec for a moment. When space is short, the add fails and the old tree stays, which is the wanted result.
- A process killed between the add and the move leaves `.worktree.next` until the next move of that spec clears it (D4). Terminal-spec cleanup only removes `.worktree`.
- The moved worktree's registry name in the base clone comes from the staging name, not `.worktree`. Nothing in the code reads registry names.
- Two moves of the same spec at once would share the staging path. They already race on `.worktree` today; this change does not add locking.

## Verification

- O1: a real-git test in `tests/test_handback_rerun.py` makes the first `git worktree add` fail (patched `subprocess.run` in `task_control`, everything else real). After `advance_to_fix` returns its warning, `.worktree` is a directory on commit A with A's file content, and `_rerun_sut_dir` returns it, not the base clone.
- O2: the same test calls `advance_to_fix` again without the fault: it returns `None`, and `.worktree` is on commit B with B's file content.
- O3: the same test asserts, after the failed call and after the retry, that `.worktree.next` does not exist and `git worktree list --porcelain` in the base clone shows two worktrees (the clone and the spec). A second test seeds a stale `.worktree.next` directory and asserts a move succeeds and removes it.
- Regression: the existing worktree tests (`tests/test_handback_rerun.py`, `tests/test_handover_worktree.py`, `tests/test_handback_webhook.py`, `tests/test_liveness_sweep.py`) stay green.

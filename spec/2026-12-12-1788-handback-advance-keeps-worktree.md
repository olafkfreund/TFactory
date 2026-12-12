---
status: approved
issue: 1788
intent: intent/2026-12-12-1788-handback-advance-keeps-worktree.md
---

# Spec: a failed move to the fix commit must not delete the spec worktree

## Design

The fix is in `_add_spec_worktree` (`apps/backend/agents/tools_pkg/tools/task_control.py`), the one place that replaces a spec worktree. `advance_to_fix` and `rerun.py` do not change.

- **D1 Build the new worktree before touching the old one.** When `worktree` already exists, `git worktree add --detach --force` targets a staging path next to it, `worktree.with_name(worktree.name + ".next")` (`<spec_dir>/.worktree.next`, same filesystem). It is still added from the per-spec ref, and the HEAD check against the pinned commit (#742) runs on the staging path. When no worktree exists (first ingest), the add goes straight to `worktree` as today.
- **D2 Swap only a verified tree, and keep the old one until the new one is in place.** After the HEAD check passes on the staging path:
  1. Move the old worktree aside: `git worktree move <worktree> <worktree>.prev`. If git refuses (the directory is not a registered worktree of this clone, for example after the base clone was re-cloned), clear it with the existing `git worktree remove --force` plus `rmtree` fallback, as today.
  2. Move the new one in: `git worktree move <staging> <worktree>`.
  3. If step 2 fails and the old tree was moved aside, move it back (`git worktree move <worktree>.prev <worktree>`), clear the staging path and return a warning through `_failure`.
  4. On success, clear `<worktree>.prev`.
- **D3 A failure before the swap leaves the old worktree alone.** On a failed add or a failed HEAD check, the staging path is cleared (`git worktree remove --force`, then `rmtree` if it is still there) and the warning is returned as today. The old `.worktree` is not touched.
- **D4 Clear stale side paths first.** A `.worktree.next` or `.worktree.prev` directory left by a killed process is cleared, the same way, before the add.
- **D5 The per-spec ref on failure is unchanged.** `_failure` still deletes `refs/tfactory/specs/<id>` when this call wrote it. Nothing reads that ref except the add itself and the terminal-spec cleanup; the kept worktree holds its commit through its own HEAD, and a retry pins the ref again.

Checked with git 2.56: `git worktree move` works for a tree whose index holds a submodule entry that is not initialized, which is what `worktree add` produces. The aside, restore and swap sequence leaves one spec worktree registered. Git refuses to move a directory that is not a registered worktree.

## Alternatives rejected

- **Remove first, re-add the old commit when the add fails.** The restore runs under the same condition that just failed (a full disk fails both), so the spec can still end without a worktree.
- **Remove the old tree, then move the new one in** (the first draft of this spec). A failed move after the removal leaves the spec without a worktree. Moving the old tree aside closes that window for a few more lines (owner-side decision, 2026-12-12).
- **Let `advance_to_fix` recreate a missing `.worktree`** (the issue's second idea). It repairs the retry, but between the failure and the retry a rerun without `head_sha` still verifies the shared clone. It also needs `advance_to_fix` to tell a lost worktree from a target-mode spec that never had one.
- **Move the worktree in place with `git checkout --force`.** A failure half-way leaves a mixed tree that a rerun would verify, and untracked files from the old run would survive.
- **Always stage, also on a first ingest.** It adds a move that can fail to a path that has nothing to protect.
- **Restore the ref to the old commit on failure.** No reader needs it (D5).

## Risks

- An old worktree that git refuses to move aside is cleared before the new one moves in (D2 step 1). That covers an unregistered directory, and also a registered tree with initialized submodules, which git will not move. For those, a failed move-in still leaves the spec without `.worktree`, as before this change.
- If both the move-in and the move back fail, the old tree stays at `.worktree.prev` and the warning names both failures. The next call clears it (D4).
- The swap needs disk space for two working trees of the spec for a moment. When space is short, the add fails and the old tree stays, which is the wanted result.
- A process killed during the swap leaves `.worktree.next` or `.worktree.prev` until the next call for that spec clears them (D4). Killed between the two moves, the spec has no `.worktree`. Terminal-spec cleanup only removes `.worktree`.
- The moved worktree's registry name in the base clone comes from the staging name, not `.worktree`. Nothing in the code reads registry names.
- Two moves of the same spec at once would share the side paths. They already race on `.worktree` today; this change does not add locking.

## Verification

- O1: a real-git test in `tests/test_handback_rerun.py` makes the first `git worktree add` fail (patched `subprocess.run` in `task_control`, everything else real). After `advance_to_fix` returns its warning, `.worktree` is a directory on commit A with A's file content, and `_rerun_sut_dir` returns it, not the base clone. A second test makes the move-in (`git worktree move` from `.worktree.next`) fail and asserts the same.
- O2: both tests call `advance_to_fix` again without the fault: it returns `None`, and `.worktree` is on commit B with B's file content.
- O3: the tests assert, after the failed call and after the retry, that `.worktree.next` and `.worktree.prev` do not exist and `git worktree list --porcelain` in the base clone shows two worktrees (the clone and the spec). A third test seeds stale `.worktree.next` and `.worktree.prev` directories and asserts a move succeeds and removes them.
- Regression: the existing worktree tests (`tests/test_handback_rerun.py`, `tests/test_handover_worktree.py`, `tests/test_handback_webhook.py`, `tests/test_liveness_sweep.py`) stay green.

---
status: draft
issue: 1742
spec: spec/2026-12-03-1742-verify-terminal-verdict.md
coders:
  1: codex # Durable lifecycle and ownership changes need close review.
  2: codex # Coordinate the worker, reaper and packed restore across processes.
  3: codex # Add deterministic regressions and preserve existing lifecycle tests.
tiers:
  1: "heavy — transaction-level protection of a terminal result"
  2: "heavy — workspace coordination and completion publication"
  3: "heavy — regression coverage for concurrent writes and stale attempts"
reviewers:
  - claude (plan) # Check that the proposed ownership and notification order close both races.
  - claude (diff) # Independently verify the implementation and regressions.
files:
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/workspace_status.py
  - apps/web-server/server/services/job_state_store.py
  - tests/test_job_state_store.py
  - tests/test_verify_dispatch.py
  - tests/test_workspace_status_anchor.py
  - tests/test_terminal_completion_wiring.py
  - plan/2026-12-03-1742-verify-terminal-verdict.md
dependencies: []
---

# Plan: Preserve the worker's terminal verify verdict

The reaper may publish only for the currently owned, still non-terminal verify attempt. Keep the durable row, workspace verdict and completion message from disagreeing because a stale observer ran late. Preserve existing pack-failure behavior, successful stage handoffs, notification formats and the separation of #1718.

## Steps

1. In `verify_dispatch.py` at `dispatch_verify_job` and `_record_dispatch` (around lines 932 and 1254), put one fresh per-dispatch discriminator in the existing worker reference recorded in the durable row and workspace. Make sure a new owner has claimed the workspace before the replacement worker can start. At `job_state_store.py:456` add a conditional reaper path to the existing locked-row update. Verify the current row is active and still has the expected worker reference while holding the row lock, commit the stuck transition exactly once, and return an explicit refusal when a terminal write or new dispatch won. Keep the unconditional pack-failure store operation separate. At `verify_dispatch.py:1421` consume this result and stop before a workspace write when refused. Preserve the rule that successful stage handoffs may close their job row without failing the spec. Check with the job-store and dispatch tests in step 3. Traps: Postgres row lock and SQLite test semantics already live in `_locked_row`. Do not hold a filesystem lock across awaited DB work or introduce a migration.
2. In `workspace_status.py:90` and `verify_dispatch.py:1317,1495,1695`, centralize use of the existing per-spec `.worker_ref.lock` so the shared worker status writer, worker-ref changes, reaper, and packed restore coordinate on the same inode. Use the existing `core.file_utils.write_json_atomic` for status writes. Recheck status and ownership inside the lock, including safe handling of an unreadable document, a missing or mismatched worker reference, and legacy references that cannot distinguish attempts. Compare all relevant existing coordinates for legacy records and fail closed when they cannot establish ownership. For pack failure before dispatch, protect the pre-pack ownership baseline so a newer claim cannot be failed by an old pack error. Keep the current worker progress events and timestamps. Do not emit progress from the reaper. Send completion once for a committed reaper transition using its status snapshot after releasing the lock. Ensure packed restore never reacquires the lock it already holds. Check with the workspace and dispatch regressions in step 3. Traps: do not hold the lock through notification; keep it scoped to one spec; the packed worker runs in a scratch workspace and the control-plane restore uses the durable ref.
3. In `tests/test_job_state_store.py`, `tests/test_verify_dispatch.py`, `tests/test_workspace_status_anchor.py` and `tests/test_terminal_completion_wiring.py`, add deterministic tests at the normal entry points. Reproduce the old red behavior before changing production files, with a worker publishing after a stale reaper observation using explicit synchronization and with a DB verdict landing before the locked-row check. Test stale same-ID redispatch, a second reap, the pack failure racing a new owner, legitimate orphan failure, a valid legacy reference, successful stage handoff, and preservation of the terminal status used in the completion. Use the existing packed restore tests and add a focused distinct-process lock test to the workspace-status tests if their current thread-based coverage does not exercise advisory exclusion. Check the spec's acceptance against tests and the existing completion envelope tests. Traps: a sleep is not a concurrency proof; the simulation must fail before the fix; no cluster mutations or agent calls in focused tests.
4. The manager runs the targeted suite, verifies exact scope, and obtains the independent diff review. Confirm advisory-lock semantics on the supported shared workspace type before owner-authorized live acceptance. If that check is unavailable, record the limitation and keep the result offline. A dedicated later live attempt for #1599 is separate from the completion of this exact regression.

## Tests

Run the project's Python test environment on `tests/test_job_state_store.py tests/test_verify_dispatch.py tests/test_workspace_status_anchor.py tests/test_terminal_completion_wiring.py tests/test_verify_workspace.py tests/test_completion_envelope.py`. Use its existing backend and web-server import paths and test dependencies. Run `git diff --check` and the artifact approval check for this slug. Record both the deterministic pre-fix failure and the post-fix pass. Assess locking on the actual workspace type before any live acceptance.

## Rollback

Revert this change on the normal product branch and repeat the targeted tests. The worker-reference field is additive and can remain in records from in-flight attempts. Retain logs and verdict receipts for reconciliation. If the change is already deployed, owner-led rollback follows the normal release procedure.

## Deviations

None.

## Evidence

- 3 red: `offline deterministic read/write interleaving against 9f52a75f` → reaper overwrote worker triaged and published failed.

## Review triage

Pending.

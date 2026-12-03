---
status: approved
approved_digest: 48aa980e5896fc8c
intent_digest: 3bc3f2e793f32fd8
issue: 1742
intent: intent/2026-12-03-1742-verify-terminal-verdict.md
---

# Spec: Preserve the worker's terminal verify verdict

## Design

There are two decisions to protect. In `apps/web-server/server/services/job_state_store.py`, `mark_stuck` currently takes the row lock but overwrites the lifecycle unconditionally. For the reaper's conditional transition, test the row's active state and the observed worker identity under that existing lock. If either has changed, return a distinct no-transition result and stop. Preserve the separate pack-failure caller's existing behavior. A retry that has already won the durable terminal transition cannot win it again.

In `apps/backend/agents/verify_dispatch.py`, give the final workspace decision the same cross-process coordination already used by `_record_spec_worker_ref` and `_restore_current_packed_spec`. Use the existing per-spec `.worker_ref.lock` and atomic JSON helper rather than adding a second lock for the same workspace. Let the verify worker's shared writer in `agents/workspace_status.py` participate when it updates the same status file. Inside the critical section, read the current workspace owner and status again. The reaper may publish only for the current attempt with a non-terminal state and a usable status document. When already under this lock, packed restore must avoid reacquiring it. Atomic file replacement protects readers from partial content but does not replace the ownership and status checks.

Use existing per-dispatch coordinates where they distinguish attempts and add a persisted per-dispatch discriminator to the durable and workspace worker references where an ID, job name or archive URI can be reused. Publish the new workspace ownership before a replacement worker can start or a stale reaper can claim it. Keep the discriminator internal to TFactory. Existing records with a provable matching owner can still be reaped. Missing, malformed or ambiguous ownership cannot authorize a terminal workspace write. Emit a fixed diagnostic and allow reconciliation to try again. Preserve the pack-failure path that has no dispatched worker and let it publish only while no newer owner has claimed the workspace.

Only the terminal workspace transition that actually commits may send the reaper completion. Pass the committed status snapshot to the existing notification path after releasing the lock so network work cannot block workspace writers or reread a newer verdict as the current one. Do not route a reaper write through the worker's normal progress-event helper. Preserve the current completion envelope and keep job-stage handoffs distinct from real failures. This spec does not finish the attempt ordering or delivery work tracked in #1718.

## Alternatives rejected

- An atomic file replace by itself still permits a writer to overwrite a verdict read earlier.
- Re-reading the workspace immediately before an unlocked write narrows the race without removing it.
- Treating a legacy job ID or archive URI as unique can misidentify a rerun. The existing #1718 analysis documents reuse.
- Sending the reaper through `write_status_patch` as a normal stage would add progress events and change timestamp behavior. The design in #1366 explicitly kept those semantics separate.
- Moving status readers or CFactory onto a new state service would widen this fix across independent contracts.

## Risks

The workspace lock must work between worker and control-plane processes on supported workspace mounts. Verify same-path contention and confirm the target mount supports these advisory locks before live acceptance. Do not hold the lock through notification or add a new lock ordering. A missing or ambiguous legacy owner can defer publication rather than guess. Existing correct terminal outcomes and genuine orphan outcomes need explicit tests so either cannot disappear during the change.

## Verification

- Add a deterministic test that publishes `triaged` after a reaper observation but before its guarded transition. Confirm the worker verdict survives and no reaper completion is emitted. The test must fail against the current path.
- Test the durable row becoming terminal before the conditional `mark_stuck` and a redispatch replacing the owner before the workspace write, including reuse of the public job ID. Replaying the same reap must not produce a second completion.
- Test the genuine failed/orphan case, the pack-failure case, the successful stage handoff, and a matching legacy owner. Check that the normal worker status and packed restore retain their existing notification paths.
- Run targeted verify-dispatch, workspace status, job-store, and notification tests offline. Use the existing completion envelope tests to check compatibility. The incident in #1599 still needs its own live verification before it can be closed.

---
status: approved
approved_digest: 2e7ba31e41b1b4fd
spec_digest: 48aa980e5896fc8c
issue: 1742
spec: spec/2026-12-03-1742-verify-terminal-verdict.md
coders:
  1: codex # Establish deterministic failures before production edits.
  2: codex # Guard durable transitions and the exact attempt probed.
  3: codex # Coordinate workspace writes and recover incomplete reaps.
tiers:
  1: "heavy — deterministic proof of concurrency failures"
  2: "heavy — transaction-level protection of a terminal result"
  3: "heavy — workspace coordination, retry and completion publication"
  4: "heavy — manager verifies exact-head behavior and release safety"
reviewers:
  - claude (plan) # Check that the proposed ownership and notification order close both races.
  - claude (diff) # Independently verify the implementation and regressions.
files:
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/workspace_status.py
  - apps/backend/agents/verify_workspace.py
  - apps/web-server/server/services/job_state_store.py
  - tests/test_job_state_store.py
  - tests/test_verify_dispatch.py
  - tests/test_workspace_status_anchor.py
  - tests/test_terminal_completion_wiring.py
  - tests/test_verify_workspace.py
  - plan/2026-12-03-1742-verify-terminal-verdict.md
dependencies: []
---

# Plan: Preserve the worker's terminal verify verdict

The reaper may publish only for the currently owned, still non-terminal verify attempt. Keep the durable row, workspace verdict and completion message from disagreeing because a stale observer ran late. Preserve existing pack-failure behavior, successful stage handoffs, notification formats and the separation of #1718. Codex manages the work. Claude performs the independent reviews because Antigravity is unavailable in this session.

## Steps

1. Start in `tests/{test_job_state_store,test_verify_dispatch,test_workspace_status_anchor,test_terminal_completion_wiring,test_verify_workspace}.py` with regression tests. Before editing production files, force a concurrent worker to publish after a stale reaper observation and before the reaper's guarded workspace write. Force a durable row to become done before `mark_stuck` gets the lock. Interleave same-job-ID redispatch after the probe starts and before the reaper reads the row. Assert the precise verdict, absence of a stale completion, and unchanged current owner. Use explicit synchronization rather than sleeps. Add the directed retry, restore-lock and legacy cases alongside the related implementation steps. Check that the first two tests fail for the expected assertions on the old code.
2. In `verify_dispatch.py:932,1254,1421,1549,1827` mint one fresh dispatch discriminator and record it in durable and workspace worker references and as a private Kubernetes Job annotation. Require the new ownership record in both locations before applying the Job. If ownership cannot be established, stop before apply and surface an infrastructure failure through the existing pre-apply failure handling, without writing a terminal result over an older or new owner. A failed partial registration must remain safe to reconcile. The probe accepts only a Job whose owner and discriminator match the exact original row snapshot; an identity mismatch or uncertain API result cannot cause a reap. Pass that exact probed reference from `reconcile_and_reap_once` through `reap_if_orphaned` to a guarded transition in `job_state_store.py:456`. Never substitute the fresh row's ref for the probed one. Under the existing row lock, transition only when the ref still matches and the row is active, return an explicit refusal otherwise, and keep the existing separate pack-failure store path. Successful stage handoffs can close their job row without failing the spec. Check with Step 1 and exercise ownership-write failure, an old Kubernetes Job with a reused name, and a successful stage handoff. Traps: no migration or DB lock held across a filesystem wait; new annotations never change the public event envelope; legacy refs may proceed only when their existing coordinates establish ownership.
3. In `workspace_status.py:90`, `verify_dispatch.py:1317,1495,1695,1827`, and `verify_workspace.py:432`, use the existing per-spec `.worker_ref.lock` for worker status mutation, ownership changes, the reaper's conditional status change and guarded packed copy-back. Use `write_json_atomic`; keep the lock inode excluded from restored contents. Download and validate a packed archive before taking the lock. Revalidate the exact current ref and retry marker under the lock before copying or writing the sentinel. Release it before enqueueing a completion. Keep worker read/modify/write short, preserve its progress behavior, and never fall back to an unlocked status write if the lock is inaccessible. Make the lock usable by legitimate writers using the existing workspace permission and group contract; verify the declared worker/control-plane permissions and test denied lock access with a clear error and an unchanged verdict. Keep blocking reaper work off the event loop. For an orphan that needs workspace publication, durably stage a small, per-attempt retry record outside the packed workspace under the existing data root before making the durable row terminal. Reuse the packed retry pattern, processing these records on every reconcile tick even for terminal rows. On retry, check the durable transition outcome and exact current workspace ref, then guard the workspace write. Remove superseded records without emitting, retain records on transient failures, and defer the durable transition when staging itself fails. Never treat an ambiguous ref as an owner. Pack failure may publish only if the pre-pack ownership baseline has not changed. After a successful reaper write, pass the committed snapshot through `notify_terminal` using an optional snapshot parameter and the existing `_send_completion` path, outside the lock. An already terminal worker result or replay never generates a conflicting reaper event. Exercise a transient workspace failure followed by recovery after the row became stuck, old ref refusal during archive download, denied-lock behavior, genuine orphan publication, replay, pack failure with a new owner, and normal packed restore. Leave packed event ID and archive identity changes to #1718.
4. The manager runs the targeted suite, verifies exact scope, and obtains the independent diff review. Confirm advisory-lock semantics and writer access on the supported shared workspace type before owner-authorized live acceptance. If that check is unavailable, record the limitation and keep the result offline. Live reproduction of #1599 is separate.

## Tests

Run `apps/backend/.venv/bin/pytest -q` from the repository root, with CI-equivalent dependencies and import paths, on `tests/test_job_state_store.py tests/test_verify_dispatch.py tests/test_workspace_status_anchor.py tests/test_terminal_completion_wiring.py tests/test_verify_workspace.py tests/test_completion_envelope.py`. Use its existing backend and web-server import paths and test dependencies. Run `git diff --check` and the artifact approval check for this slug. Record both the deterministic pre-fix failure and the post-fix pass. Assess locking on the actual workspace type before any live acceptance.

## Rollback

Revert this change on the normal product branch and repeat the targeted tests. The worker-reference field is additive and can remain in records from in-flight attempts. Retain logs and verdict receipts for reconciliation. If the change is already deployed, owner-led rollback follows the normal release procedure.

## Deviations

- Step 2: A live creation can return a transient 404 after ownership is registered. The manager added a bounded 60-second creation window to the dispatch reference and a 30-second create limit. During the window the reconciler leaves a 404 active. A timed-out create remains eligible for reconciliation rather than starting another worker immediately. The covered attempt is still identified by the exact probed reference, and a vanished Job remains reapable after the window.

- Step 3: Pack failure reuses the active-row check with explicit null for a previously unclaimed row. When durable ownership cannot be established, it leaves the workspace verdict untouched. Registration checks ownership under the workspace lock and evaluates the create deadline after the lock wait.
- Step 3: Packed completion receipts are staged during guarded copy-back before enqueueing outside the lock. The packed event ID and archive identity are unchanged.

- Steps 2 and 3: A failed pack on a same-ID rerun may close a previously terminal row only when its full pre-pack snapshot and explicit expected worker ref still match under the SQL lock. Workspace ref and status are compared before transition and again before publication. This distinguishes an older attempt from one that finished while the pack was in progress.
- Steps 2 and 3: A first-attempt registration failure without a previous owner stages a receipt before closing the durable row. Reconciliation checks the exact attempted ref and publishes only with that workspace ref or continued absence from a proven no-owner baseline.

- Steps 2 and 3 (PR #1743 CI): A legacy reference with a stored Job name but no namespace may probe the historical default namespace. A matching Job can settle the row, while a 404 without stored coordinates leaves it active. Lock files use owner-only mode 0600 under the declared shared runtime UID, and existing group-writable lock files are narrowed in place without replacing their inode.

## Evidence

- 1 red: `offline deterministic read/write interleaving against 9f52a75f` → reaper overwrote worker triaged and published failed.
- 1 red: `isolated execution of the original mark_stuck with a row that reached done before lock acquisition` → row overwritten to stuck. Record the exact new regression test commands and output before production edits.

## Review triage

- claude-plan r1: 7 findings
- claude-plan r1 F1 [blocker] Reaper could compare against a newer ref than the one it probed => fixed (Step 2)
- claude-plan r1 F2 [blocker] Terminal DB row removed incomplete workspace publication from ordinary retries => fixed (Step 3)
- claude-plan r1 F3 Shared status mutex would block inline writes during S3 unpack => fixed (Step 3)
- claude-plan r1 F4 Best-effort registration could apply a worker without current ownership => fixed (Step 2)
- claude-plan r1 F5 Writer access to the lock was unspecified => fixed (Step 3)
- claude-plan r1 F6 Red checks were ordered after production edits => fixed (Step 1)
- claude-plan r1 F7 Committed notification snapshot had no named call path => fixed (Step 3)

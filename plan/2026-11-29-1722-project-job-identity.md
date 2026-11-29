---
status: approved
issue: 1722
spec: spec/2026-11-29-1722-project-job-identity.md
coders:
  1: codex # Scope identity at the dispatch entry point.
  2: codex # Guard the durable-row and workspace handoff.
  3: codex # Exercise dispatch, restore and two simultaneous pending receipts.
reviewers:
  - agy # Review the draft for identity scope and legacy replay.
  - agy # Review the final diff independently from the Codex implementer.
---

# Plan: isolate verify Jobs across projects

Direct spec ingest bypasses AgentService, so a bare spec slug currently keys
the detached Kubernetes Job, its durable row and its completion UUID. Derive a
bounded ID from the canonical project and spec at dispatch. Preserve explicit
AgentService IDs, legacy CLI layouts, and the ID on existing records and
queued envelopes. Verify the durable record's ownership before restoring an
archive. Per-attempt sequencing and ordering remain in TFactory #1718.

## Steps

1. **Derive the direct-ingest ID.** In
   `apps/backend/agents/gen_functional.py:499`, keep explicit `JOB_ID` first.
   For a registered direct-ingest workspace, get the canonical project and
   spec from the workspace created by
   `apps/web-server/server/routes/specs.py:560` and
   `apps/backend/agents/tools_pkg/tools/task_control.py:222` and `:699`.
   Anchor the resolved path under the configured TFactory workspace root and
   use the exact `workspaces/<project_id>/specs/<spec_id>` layout. Use the
   resolved registered identity, independent of any alias, correlation key
   or spec-authored metadata. Encode the pair unambiguously with a namespaced,
   fixed-length digest that fits the durable 255-character key. Keep existing
   fallback for unregistered CLI layouts. Hand the result through
   `_run_dispatch_blocking` so the existing Kubernetes name, durable row,
   archive reference and event ID use it without separate IDs.
   **Check:** `pytest -q tests/test_gen_functional_routing.py tests/test_spec_ingest_workspace.py`.
   Exercise aliases, explicit IDs, two projects with the same slug, deceptive
   workspace paths, delimiter and long identifiers, and the legacy CLI layout.

2. **Bind restore to the matching durable row.** At
   `apps/backend/agents/verify_dispatch.py:1635`, compare the terminal durable
   `worker_ref` with the selected spec worker reference using the spec location
   and workspace URI already saved at dispatch (`:1006` and `:1254`). Require
   ownership before using terminal state for restore. Leave a mismatch pending
   with a diagnostic, without restoring, consuming retries or enqueueing a
   receipt. Retain the locked worker-reference recheck in
   `_restore_current_packed_spec` at `:1681`. Preserve old matching rows and
   both pending and saved-envelope replay at `:1745`.
   **Check:** `pytest -q tests/test_verify_dispatch.py tests/test_verify_workspace.py tests/test_job_state_store.py`.
   Exercise running, matching legacy, missing ownership and foreign terminal
   rows, including a legacy shared archive URI with a different spec location.

3. **Prove the identities downstream.** In `tests/test_verify_dispatch.py:1708`
   and `tests/test_completion_outbox.py`, reuse the packed dispatch and fake
   sink fixtures. Dispatch the same slug in two project workspaces and use the
   normal completion-building path. Assert distinct Job names, durable row
   IDs, archive references and event IDs. Hold both events in the shared outbox
   at once and verify both survive with their respective correlation keys.
   Replay each event and verify its original ID and queue state are preserved.
   Use fake Kubernetes, storage, database and webhook boundaries.
   **Check:** `pytest -q tests/test_verify_dispatch.py tests/test_verify_workspace.py tests/test_completion_outbox.py`.

4. **Verify release with #1716.** The manager runs the focused suites and
   broader CI checks, gets an independent diff review and uses the normal
   TFactory promotion and GitOps image pin procedure. After both fixes are
   running, use the existing guarded Factory P1 runner. Confirm a normal
   merge and the hidden check and five signals for that merge revision.
   Reconcile two distinct pre-merge and exact merge-revision terminal
   receipts with TFactory and the CFactory work item total. Record the
   evidence on Factory #3939.

## Tests

Run the step checks from the worktree with the TFactory backend environment,
plus `ruff check apps/backend tests scripts`,
`python scripts/ratchet_lint.py --base origin/dev` and `git diff --check`.
Compare broader failures with the same environment on the base revision.
Use the guarded synthetic project and the existing per-attempt cap for live
proof. Diagnose failed attempts before retrying.

## Rollback

Revert the service changes through the normal image promotion and pin process.
Leave durable Job records, worker references, archives and outbox entries in
place. Completed or pending work is replayed using the original IDs stored
with it. The rollback restores the old direct-ingest collision risk for future
Jobs with duplicate slugs.

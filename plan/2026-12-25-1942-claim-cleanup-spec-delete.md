---
status: approved
issue: 1942
spec: spec/2026-12-25-1942-claim-cleanup-spec-delete.md
tiers:
  1: "heavy - irreversible deletion, concurrent with live runs on other replicas"
  2: "standard - portal button with a regression test"
  3: "light - documentation"
reviewers:
  - agy (plan)  # independent check of what may be deleted
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1942-claim-cleanup-spec-delete.md
  - spec/2026-12-25-1942-claim-cleanup-spec-delete.md
  - plan/2026-12-25-1942-claim-cleanup-spec-delete.md
  - apps/backend/agents/verify_dispatch.py
  - apps/web-server/server/routes/tasks.py
  - apps/web-server/server/services/agent_service.py
  - apps/frontend-web/src/lib/tfactory-api.ts
  - apps/frontend-web/src/components/tfactory/TFactoryTaskDetail.tsx
  - apps/frontend-web/src/components/tfactory/TFactoryPortal.tsx
  - apps/frontend-web/src/components/tfactory/__tests__/TFactoryPortal.delete.test.tsx
  - tests/test_workspace_cleanup.py
  - tests/test_task_lock.py
  - tests/test_bare_task_id.py
  - CHANGELOG.md
dependencies: []
---

# Plan: claim cleanup and spec delete (#1942)

Hand-back claim files stay for good. The portal cannot delete a handed-over
spec, and the delete API removes a running one.

Rules, Decided by the manager on the owner's pre-approval of 2026-12-23:

- A claim goes only when it is a regular file with an mtime over 7 days old.
  Unreadable age or a linked claim folder: keep.
- Delete is refused (409 with a reason) while the spec runs, is queued or waits
  for its verify Job or that Job's result (up to 7 days). Doubt refuses.
- Hand-off states (`pending`, `planned`, `planned_empty`, `replan_needed`,
  `evaluated`) and `review_status` reviewing are refused only while
  `updated_at` is within the stall deadline. When `updated_at` is missing or
  unparsable (the pfactory pickup writes none), the mtime of `status.json`
  counts instead.
- A busy status with nothing running (`evaluating`, `triaging` or `reviewing`
  left by a restart) stays refused; the message says to set status to failed in
  `status.json` once nothing runs. The liveness watchdog is off by default.
- A run is looked up by `project_id:spec_id`, whatever shape the request used.
- The verify Job check has no age limit; its refusal says what to do.
- No link is followed. Lock files are not touched.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 old claims go, others stay | `tests/test_workspace_cleanup.py` claim cases | pre-merge |
| O2 a resting spec is deleted from the portal | `TFactoryPortal.delete.test.tsx`, `test_a_spec_at_rest_is_deleted` | pre-merge |
| O3 a live spec is refused with a reason | the refusal cases in both files | pre-merge |

## Steps

1. Server, tests first.
   - `tests/test_workspace_cleanup.py` (new): old, young and future-dated
     claims, also through the restore pass with and without a webhook;
     unreadable age; linked claim folder and linked entry; each busy and
     hand-off status; old hand-offs deleted; running review; generated with
     `verify_pending`; live planner; active verify Job; check under the task
     lock; a stage lost in a restart (refused with the way out, then deleted);
     unreadable and non-object status; a hand-off with no usable
     `updated_at`, fresh and old file; a running project copy under the full and
     the bare id; spec folder that is or is under a
     link, in both copies; a status change during the Job probe; a task the agent
     service runs or holds for a slot; a pending, decided and week-old result;
     workspace copy before project copy; running project copy; at-rest
     specs deleted.
   - `verify_dispatch.py`: add `_CLAIM_KEEP_SECONDS = 7 * 24 * 3600` by
     `_HANDBACK_CLAIMS`, `import stat`, and `_prune_handback_claims(data_root)`
     (glob, `os.lstat`, regular file, `mtime < _wall_time() - keep`, unlink,
     `OSError` continues; return at once when the folder is a link). Call it in
     `restore_packed_workspaces_once`, outside the webhook condition. Drop "One empty claim file stays
     per dispatch" from the `_hand_back` docstring.
   - `routes/tasks.py`: add `_BUSY_STATUSES`, `_HANDOFF_STATUSES`,
     `_recently_written(doc, status_path)` (uses `_parse_iso` and
     `_deadline_seconds` from `agents.liveness`; falls back to the file mtime) and `_refuse_delete_of_live_task(spec_dir, task_id)` as in the spec (import
     `planner_running`, `refuse_while_verify_job_runs`, `RerunRefusedError`
     from `agents.handback.rerun`, lazily). Await the Job probe first; then ask the
     agent service (`is_running`, `is_queued`), read status and planner, and
     check the pending result (`_RESULT_WAIT_SECONDS`). The `task_id` it gets
     is always `project_id:spec_id`, never the request's id: `_delete_task_dir`
     builds it from the folder (`spec_dir.parents[1].name`, `spec_dir.name`, so
     its signature takes only `spec_dir`), and the project copy passes it from
     the resolved project. `AgentService` keys runs that way, and the cockpit
     sends a bare spec id. The refusals for an unchecked verify Job and an
     unreadable `status.json` say what the person can do. Put the link check in
     `_refuse_linked_task_dir(spec_dir, root)` and use it for both copies.
     Make `_delete_task_dir` async,
     first refuse a folder that is or is under a link
     (`spec_dir.resolve() != root.resolve() / spec_dir.relative_to(root)`,
     exact equality: containment would let a link to another folder inside the
     root through), and await the check inside `task_lock`,
     after `restore_interrupted`, before `rmtree`. Await both callers. In `delete_task`, try the workspace copy before
     the project copy, and run the refusal check on the project copy too. Note the
     409 in the `delete_task` docstring.
   - `agent_service.py`: `is_queued(task_id)`, true while
     `_await_verify_admission` waits (the loop moves to
     `_poll_verify_admission`).
   - `test_task_lock.py`, `test_bare_task_id.py`: wrap the direct
     `_delete_task_dir` calls in `asyncio.run`.
   Deps: none
   Traps: the clock in `verify_dispatch.py` is `_wall_time`, not `time`.
2. Portal.
   - `tfactory-api.ts`: `deleteSpec(projectId, specId, options)`, DELETE
     `/api/tasks/{project}:{spec}`, throws `TFactoryApiError` with the
     server's `detail`. 204 has no body.
   - `TFactoryTaskDetail.tsx`: optional `onDeleted` prop; with it, a
     `DeleteSpecButton` in the header (`AlertDialog`, test ids
     `delete-spec-btn`, `delete-spec-confirm`, refusal in `role="alert"`). The
     confirm closes the dialog at once, so the refusal is shown in the header,
     outside the dialog.
   - `TFactoryPortal.tsx`: `onDeleted` returns to the list and changes the `key`
     of `TFactoryPipelineView`, which stays mounted behind the detail and would
     show the deleted spec until its next poll.
   - New test `TFactoryPortal.delete.test.tsx`: success returns to the list
     without the spec; 409 shows the reason and stays.
   Deps: 1
3. `CHANGELOG.md`, first `## Unreleased`, `### Fixed`: one line for delete
   (portal button and the 409), one for claims.
   Deps: 1, 2

`techdocs/specs/tfactory-web-api.openapi.json` is an older hand-kept snapshot
with no check; it is not regenerated.

## Tests

- `pytest tests/test_workspace_cleanup.py tests/test_task_lock.py
  tests/test_bare_task_id.py tests/test_verify_dispatch.py` and the
  handback, ingest and task-route tests: all pass.
- `npx vitest run`, `npm run typecheck`, `npm run lint` in
  `apps/frontend-web`: pass, no lint errors.

## Rollback

Revert the merge. Removed claims and deleted specs do not come back; claims are
empty files with no later use.

## Deviations

- For the lint limits, `_restore_absent` holds what `_delete_task_dir` does before it
  deletes, in the same order.

## Evidence

- 1 red: `pytest tests/test_workspace_cleanup.py` with dev's code → 42 failed, 12 passed
- 1: `pytest` over the 71 test files that delete, hand back, verify or lock a task → 2140 passed
- 1: `gates (ruff ratchet, constructs)` → no changed file regressed
- 2 red: `npx vitest run TFactoryPortal.delete.test.tsx` with dev's page → 2 failed
- 2: `npm test` → 590 passed; typecheck, lint (0 errors) and build pass
- 3: 82abcb52
- O1: `pytest tests/test_workspace_cleanup.py` → passed
- O2: `npx vitest run TFactoryPortal.delete.test.tsx` and `pytest tests/test_workspace_cleanup.py` → passed
- O3: `pytest tests/test_workspace_cleanup.py` → passed

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] live or queued run deletable under a bare spec id => fixed (plan/2026-12-25-1942-claim-cleanup-spec-delete.md step 1; spec/2026-12-25-1942-claim-cleanup-spec-delete.md Delete; the tried apps/web-server/server/routes/tasks.py already passed project_id:spec_id for both copies, so only the documents were unclear; test_a_running_project_copy_is_refused_under_either_id in tests/test_workspace_cleanup.py)
- agy-plan r1 F2 [blocker] a spec can stay undeletable for good => fixed (apps/web-server/server/routes/tasks.py): a `pending` with no updated_at now ages by the status.json mtime. The verify Job and unreadable status.json refusals say what to do. An `evaluating`, `triaging` or `reviewing` status left by a restart stays refused, because age alone does not show that nothing runs; the message now says to set status to failed in status.json once nothing runs (plan constraints and step 1 tests; spec Risks; test_a_stage_lost_in_a_restart_says_how_to_delete_it). Rejected within it: queued/executing/running/in_progress cannot strand a spec, as a search found no writer of them into status.json; an age limit on a Job probe that cannot be answered, because doubt refuses
- agy-plan r1 F3 list stays stale after a delete => fixed (apps/frontend-web/src/components/tfactory/TFactoryPortal.tsx re-keys the list; TFactoryPortal.delete.test.tsx checks the row is gone)
- agy-plan r1 F4 link check must be exact path equality => fixed (plan/2026-12-25-1942-claim-cleanup-spec-delete.md step 1; the tried tasks.py already compared for equality, and test_a_spec_under_a_linked_folder_is_not_deleted covers a link that stays inside the root)
- agy-plan r1 F5 confirm closes the dialog and could hide the 409 reason => fixed (plan/2026-12-25-1942-claim-cleanup-spec-delete.md step 2; the tried TFactoryTaskDetail.tsx already shows the reason outside the dialog, and the portal test checks it)
- agy-diff r1: 0 findings

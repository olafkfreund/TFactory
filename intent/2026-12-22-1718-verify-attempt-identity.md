---
status: approved
issue: 1718
author: olafkfreund
---

# Intent: a rerun of a verify is its own attempt, from dispatch to CFactory

## Problem

A rerun of a spec (a handback round, the portal rerun or `task_rerun`) reuses the same
`job_id`. Parts of the path after dispatch still treat `job_id` as if it named one attempt.

**Observed on `origin/dev` at `f0a82f32`, in a local test harness (not on a live cluster):**
a packed verify finishes and is restored; the same spec is dispatched again with the same
`job_id` and a new `dispatch_id`; the second Job pushes back `triage_failed`. The restore
sweep restores nothing, `status.json` keeps the first run's `triaged`, and no second
completion is queued.

The cause, from the code:

- The restore sentinel is matched on `job_id` only (`verify_workspace.restore_outcome`), and
  nothing removes it on a new dispatch. The existing rerun test gives the rerun a new
  `job_id`, which the real dispatch does not do (`gen_functional._verify_job_id`).
- The completion event id is `uuid5` of `job_id` only (`verify_dispatch.py:1867`). CFactory
  dedupes on that id, so a second attempt's event would be dropped even if it were sent.

### What the epic listed, and where it stands

| Epic item | State on `origin/dev` |
|---|---|
| #1717: the verify Job never sends its completion | Shipped (#1719): the control plane sends after restore. |
| One id minted at dispatch | Partly (#1743): `dispatch_id` is in `worker_ref.json`, the durable row and the Job annotation, and guards reaping and ownership. |
| Id carried into the archive proof, restore sentinel, event id | Not done: all three use `job_id`. |
| Push-back detection | Shipped (#1719): the control plane reads the marker inside the archive. |
| `ceiling_reason` kept in status | Not done. The restored event is a failure but does not name the ceiling. |
| Outbox duplicate enqueue and concurrent relay | Shipped for this path (#1719): `if_absent`, and a relay pass updates only an unchanged entry. Two passes may still deliver one event twice, which the id dedup absorbs. |
| Reaper against a usable push-back | Not done: `_mark_spec_reaped` still writes `failed` and sends its own event with a random id. |
| CFactory orders a service slice by attempt | Not done: `store.upsert_from_event` applies events in arrival order. |

## Proposed outcome

- **O1.** After a rerun, the control plane restores the newest attempt's results, and the
  spec shows that attempt's verdict.
- **O2.** CFactory receives one completion per attempt: a rerun's event is not dropped as a
  duplicate, and a retried send of one attempt still is.
- **O3.** A reaped Job that had already pushed back a result produces that result only, with
  no competing `failed` event.
- **O4.** An attempt stopped by the token ceiling says so in its completion.
- **O5.** A late event from an older attempt does not replace a newer attempt's result in
  CFactory.

## Affected users and systems

TFactory's verify path (`verify_dispatch.py`, `verify_workspace.py`, `verify_pipeline.py`,
`triager.py`). CFactory's event ingest, for O5 only. Anyone relying on a verdict after a
handback round, including AIFactory's fix loop and the CFactory card.

## Constraints

- No webhook or token in the verify Job's environment (owner decision, 2026-11-27).
- The deploy must not restore or replay runs that were already restored. Existing sentinels
  carry no `dispatch_id`, and older worker refs may carry none; copying an old archive over a
  spec again would overwrite newer state.
- One attempt keeps one event id across retries, restarts and overlapping sweeps.
- CFactory must keep accepting events that carry no attempt order.

## Open questions

1. **Slicing.** Recommended: (a) O1 and O2, TFactory only, under its own bug issue so it does
   not wait for the epic; (b) O3 and O4, TFactory; (c) O5, a CFactory change that needs an
   orderable attempt number (`dispatch_id` is random, and the job-state `attempt` column is
   set to 1 and never raised). Agreed?
2. **Runs already stranded by this.** Their results may still be in object storage.
   Recommended: do not recover them; rerun the ones that matter after the fix.
3. **Superseded drafts.** The approved 1717 intent and spec on the unpushed local branch
   `fix/1717-verify-job-completion-webhook` are replaced by #1719 and this intent. Its
   reaper decision (D) is carried as O3. Agreed that nothing else there is still wanted?

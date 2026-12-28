---
status: approved
issue: 1906
intent: intent/2026-12-23-1906-handback-verify-jobs.md
---

# Spec: the control plane sends a verify Job's hand-back

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

- The Job prepares the hand-back, as today. `TFACTORY_HANDBACK_PREPARE` joins
  the triager list in `build_verify_job_manifest`.
- Both places that finish a restore call `trigger.handback_restored`: the
  sweep itself and `_retry_packed_completions` (a completion that was not
  queued the first time).
- That calls `maybe_handback` only when sending is on and
  `loop.judged_this_run(status)` is true. A restored Job that died early can
  still hold an earlier run's verdicts (#1866).
- Everything after that is the existing path: identity record (#1825), token,
  URL, retry queue (#1903).
- The Job wrote the restored tree. A symlink at or directly under `findings/`
  or `context/` would redirect the control plane's writes, so nothing is
  written or sent.
- Before sending, a claim file is created with O_EXCL in
  `<data_root>/.handback-claims/`, one per job and dispatch,
  named from the worker reference that was just restored, not read again. Two control-plane
  processes (a rolling update) send one result once.
- The restore keeps the control plane's `correction_cycle`,
  `last_failure_signature` and `round1_ledger`. Only the callback route writes
  them, so the Job's copy is never newer. This happens in the unpacked copy,
  before anything reaches the task's folder: a key the control plane does not
  have is removed, an unreadable file counts as absent, and a link at `context`
  or `context/source.json` is removed first, never read or written through.

## Alternatives rejected

- Pass `SEND`, both URLs and `APP_API_TOKEN` (by `secretKeyRef`) to the Job.
  It puts the shared factory token in a pod that runs a model agent and test
  code. It needs a Secret key that factory-gitops does not provide to Jobs, a
  network path to AIFactory, and a second answer for retries.
- Queue the Job's payload in the workspace and let the relay send it. It makes
  the control plane post a body and address written by the Job, and needs a new
  file format.
- Pass `MAX_CYCLES` to the Job. Nothing there reads it.
- Atomic writes in `send.py` and `pin_manifest` instead of the symlink check.
  They replace a file link but still follow a linked directory.
- A loop counter in a new file outside the spec. It moves state that the
  callback route and `request.py` read from `source.json`.

## Risks

- A control plane that stops between the claim and the send does not send. It
  never sends twice because of this.
- A Job that writes the shared volume directly (no `workspace_uri`) has no
  restore, so nothing is sent for it. Same as today.
- Claim files are never removed: one empty file per verify.
- The POST runs inside the reconcile tick (30 s timeout for each task).
- The verdicts come from the Job, as they already do for the verdict itself.
  The address and task id come from the identity record. A rewritten
  `source.json` is refused.
- The cap is otherwise unchanged: it stops re-tests at the cap. One more
  correction can be sent from the last re-test, in pods and Jobs alike.
- Without the callback (`APP_INBOUND_HANDBACK_ENABLED`, `TFACTORY_SELF_API_URL`)
  nothing counts cycles and nothing is re-tested. Each verify then sends at most
  one correction.

## Verification

Tests in `tests/test_verify_workspace.py`: the Job manifest; the sweep with
sending on, off, an unfinished run and a rewritten address, with and without a
webhook; the completion retry; a second process; a refused restore; a planted
symlink; a Job that lowers the cycle count.

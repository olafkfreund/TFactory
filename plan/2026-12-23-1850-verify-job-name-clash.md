---
status: draft
issue: 1850
spec: spec/2026-12-23-1850-verify-job-name-clash.md
tiers:
  1: "heavy — concurrency: deletes a Job, so it must never hit a running or foreign one"
  2: "heavy — deployment: decides what happens when a verify Job cannot be created"
  3: "light — documentation, two lines"
reviewers:
  - codex  # plan review of the first design
  - codex  # plan review of the second design
  - codex  # plan review of this design
  - codex  # diff review; Claude implements
files:
  - intent/2026-12-23-1850-verify-job-name-clash.md
  - spec/2026-12-23-1850-verify-job-name-clash.md
  - plan/2026-12-23-1850-verify-job-name-clash.md
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/gen_functional.py
  - tests/test_verify_dispatch.py
  - tests/test_gen_functional_routing.py
  - tests/test_evaluator.py
  - docs/environment-reference.md
dependencies: []
---

# Plan: a quick rerun must not restart TFactory (#1850)

A finished verify Job stays for five minutes, and its name depends only on the
task. A rerun in that time cannot create its Job, verifies inside the TFactory
container on the event loop, and the health check restarts the container.

Approved decisions:

- On a 409, dispatch reads the Job that has the name. If it has finished, dispatch
  deletes exactly that Job by its uid, waits until it is gone, and creates the new
  one once more.
- Every other failed create counts as dispatched, like a create timeout today. The
  reconciler fails the task when no Job of its own appears. Nothing falls back to a
  verification inside the container.
- The fallback stays only where no Job can be used: `TFACTORY_VERIFY_EXEC` is not
  `kubejob`, or no runner image is set.
- The Job name, the archive and the hub-shared files do not change.
- Protection against an old Job that still runs is #1853; the lost first verdict is
  #1852.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A rerun started right after a finished run gets its own verify Job and ends with its own verdict. | tests of step 1; after the release one new task and a rerun within five minutes | post-merge |
| O2 A verify Job name that is already taken never leads to a verification inside the TFactory container. | tests of steps 1 and 2 | pre-merge |
| O3 While a verification runs inside the TFactory container, the health check still answers in time. | tests of step 2: production no longer verifies there after a failed create (the limit is in the spec) | pre-merge |

## Steps

1. Replace a finished Job. `apps/backend/agents/verify_dispatch.py:1131`
   (`_apply_verify_job`): on an exception with `status == 409`, read the Job.
   When it carries this attempt's id, the create already worked: return. When its
   owner annotation is this job id and it has a true `Complete` or `Failed`
   condition, delete it with a uid precondition and background propagation, poll
   until a 404 or another uid, then create once more. In every other case raise the
   409 → verify by tests with a fake batch client: finished Job is replaced;
   running Job, Job of another task and Job without an owner are not deleted; own
   attempt is accepted; a second 409 is raised; a 404 on the read or the delete
   goes on to the second create
   Deps: none
   Traps: all of it stays inside the existing 30 second limit, so no create can happen after the reconciler's 60 second grace; share the finished rule with `_probe_job` instead of copying it; close the API client on every path
   Skills: none
2. No fallback after a failed create. `verify_dispatch.py:1116`: log the error and
   return the `VerifyDispatch`, as the timeout branch does; remove
   `_unmark_spec_verifying`, which then has no caller.
   `gen_functional.py:547`: when the mode is `kubejob`, an unexpected dispatch error
   marks the task `evaluator_failed` and returns `True` → verify by tests: after a
   500 and after a 409 of a running Job, the evaluator is not started; one reconcile
   pass after the grace period gives a failed task and one completion event; before
   the grace period nothing changes; an unexpected error gives `evaluator_failed`
   and one event; `inpod` mode and a missing runner image still verify in-container
   Deps: 1
   Traps: `test_dispatch_falls_back_to_inpod_when_apply_fails` asserts the old behaviour and must be changed, not deleted; an error in the mode check itself must not count as `kubejob`
   Skills: none
3. Describe it. `docs/environment-reference.md:153,172`: a failed create fails the
   task, it does not verify in-container → verify by reading the rendered text
   Deps: 2
   Traps: none
   Skills: none

## Post-merge

1. With the next TFactory release (needs its own approval): one new small task and
   one rerun within five minutes, about $0.25 (approved by the owner on
   2026-12-23). Check: a new Job, a new verdict, no container restart, and a second
   completion in CFactory. This also closes #1823.

## Tests

- The new tests, which must fail on the old code, and the existing tests of the
  changed modules.
- The full suites with a temporary HOME; `scripts/ratchet_lint.py`.

## Rollback

Revert the commit. There is no migration and no stored data changes.

## Deviations

None yet.

## Evidence

## Review triage

- codex r1: 6 findings
- codex r1 F1 [blocker] two dispatches can overwrite the same archive => rejected: true today and not the cause of this incident; tracked in #1853
- codex r1 F2 [blocker] refusing a rerun can fail the live Job => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r1 F3 the triager could read an unfinished verdict => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r1 F4 regeneration and red-proof still run tests on the event loop => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r1 F5 the stop test bypasses the portal's stop => rejected: the design no longer changes stopping
- codex r1 F6 a 404 for a Job without a stored namespace is ambiguous => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r2: 8 findings
- codex r2 F1 [blocker] both attempts still share one archive key => rejected: per-attempt archives are no longer part of the design; tracked in #1853
- codex r2 F2 [blocker] an old Job can write between reset and dispatch => rejected: exists today and is not the cause of this incident; tracked in #1853
- codex r2 F3 [blocker] after a failed create the reaper fails the running fallback => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r2 F4 an outstanding receipt holds up the new restore => deferred: #1853
- codex r2 F5 the child command has no working launch contract => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r2 F6 the child changes triage and completion events => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r2 F7 the review lane can overwrite the final status => deferred: #1853
- codex r2 F8 a Job on the old image bypasses the result check => rejected: the design no longer has that check; tracked in #1853

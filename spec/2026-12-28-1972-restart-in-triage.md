---
status: approved
issue: 1972
intent: intent/2026-12-28-1972-restart-in-triage.md
---

# Spec: a restart during evaluation or triage does not leave the task stuck (#1972)

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

`reconcile_inline_orphans` (`agents/liveness_sweep.py`) already runs at boot and
on every replica's timer. It now also takes `evaluating` and `triaging`, when

- the status has an `owner_instance` (only a server process stamps one; the
  `verify_pending` write before the evaluator stamps the process that runs it), and
- the spec has no `k8s-job` worker reference. A reference that cannot be read
  counts as a Job.

The existing rules then apply: this process and a live owner are skipped, and the
task becomes `failed` with `orphaned_from` and a fixed reason. A `failed` task
can be rerun. Nothing reruns it.

The boot clean-up (`gc_terminal_worktrees`) treats `failed` as finished and ran
right after the reconcile (`apps/web-server/server/main.py`), so it removed the
`.worktree` the rerun uses; the rerun then used the shared clone, or was refused
for an unregistered project. It now skips a task whose phase is
`control_plane_restart`, whichever stage was interrupted.

The reconcile sends the same completion event it already sends for `planning`
and `generating` (`notify_terminal`), and no hand-back. It goes to the CFactory
board only and starts nothing. In CFactory (`origin/dev` 7989b7b,
`apps/backend/cfactory/`): `routes_events.py:45-113` records the event and writes
it to the card (`apply_status`); `card_intake.py:2163` records the stage as
failed; `card_intake.py:2199-2208` (`_advance`) then blocks the card and returns
before any dispatch. `test` is the last stage (`card_intake.py:111`), and nothing
in CFactory reads the `control_plane_restart` phase.

## Alternatives rejected

- Add the two statuses to `INLINE_STATUSES`: a Job writing its status would
  clear the owner, and the legacy age rule would then fail a running Job.
- Skip when `TFACTORY_VERIFY_EXEC=kubejob`: that mode falls back to the server
  when no runner image is set, and a Job can outlive a mode change.
- Turn the liveness sweep on by default: it goes by silence, not by owner.
- Also wait for these stages at shutdown: not needed, the next start marks them.

## Risks

- A task a restart failed keeps its worktree until it is rerun or deleted.
- A spec that once ran as a Job keeps its reference. After a switch from
  `kubejob` to in-process, a restart still leaves it stuck.
- Parts of the evaluator block the event loop, which can delay the heartbeat.
  With more than one replica (the chart pins one), a peer could fail a live run.
- A command-line evaluator run on a spec that still carries a dead server's
  owner stamp would be failed.
- A restart in the short time between `evaluated` and `triaging` is not covered:
  `evaluated` is also a resting state when automatic triage is off.

## Verification

`tests/test_reconcile_verify_restart_1972.py`.

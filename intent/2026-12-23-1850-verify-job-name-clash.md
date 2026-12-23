---
status: draft
issue: 1850
author: olafkfreund
---

# Intent: a quick rerun must not restart TFactory

## Problem

A finished verify Job stays in the cluster for five minutes. Its name depends
only on the task, so a rerun in that time asks for a name that is taken. The
cluster refuses it, and TFactory runs the verification inside its own container
instead.

On 2026-12-23 that run left the health check unanswered, and Kubernetes
restarted the container. The restart ends every other run inside that container
too. The rerun ended as `failed`, without a verdict, and the first verdict was
no longer in the workspace.

Anyone who presses "rerun" soon after a result can cause this. So can a fix that
AIFactory sends back within five minutes.

## Proposed outcome

- **O1.** A rerun started right after a finished run gets its own verify Job and ends with its own verdict.
- **O2.** A verify Job name that is already taken never leads to a verification inside the TFactory container.
- **O3.** While a verification runs inside the TFactory container, the health check still answers in time.

## Affected users and systems

- Everyone who uses the TFactory portal, and the handbacks between AIFactory and TFactory.
- TFactory in the `k3d-factory` cluster on p620.
- `agents/verify_dispatch.py`, `agents/gen_functional.py` and the evaluator.
- `tools/runners/job_dispatch.py` is shared with the Factory hub, so a change there reaches the other services.

## Constraints

- Two Jobs of one task must never both write its result.
- A Job started before the upgrade must still be followed to its end.
- When it is unknown whether the cluster created a Job, no second one is started (as today).
- No change to the liveness probe: a longer limit would hide the problem.
- Tests run without a cluster. The live proof needs a release and one paid run with a rerun, about $0.25.

## Open questions

1. O3: the cause is inferred from two gaps in the log (39 s and 33 s), not proven. The spec must first find the blocking call. Recommended: keep O3 in this task, because any other failed Job creation takes the same path.
2. The first verdict is lost when a rerun fails. Recommended: leave that out and file it separately.

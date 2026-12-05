---
status: approved
issue: 1706
author: olafkfreund
---

# Intent: An all-reject triaged run must not look green

## Problem

Since #1701 a run whose final verdicts are all `reject` still ends with the internal status `triaged`, while its completion envelope says `outcome: failure` with `halt_reason: product_failed`. The portal colours by the raw status alone, so that run shows green in the task list, the task detail, the lane grid and the pipeline board. A reader of the portal sees a pass where CFactory and the handback loop were told a failure.

Two scripts make the same mistake: `scripts/e2e-smoke.sh` scenario 3 and `scripts/demo/full-pipeline.py` report PASS as soon as the status is `triaged`.

## Proposed outcome

- A `triaged` run that the completion rule calls a failure shows red in all four portal views, and the pipeline board counts it as failed, not done.
- A normal `triaged` run stays green. An all-flagged run stays non-failure. `triaged_empty` stays yellow.
- The two scripts fail on a `triaged` run whose tests were all rejected.
- The portal and the envelope use the same rule, so they cannot disagree again.

## Affected users and systems

- Portal users (apps/frontend-web): task list, task detail, lane grid, pipeline board.
- The task API (`/api/tfactory/tasks`, list and detail), which gains one additive field. CFactory reads the list; it ignores unknown fields.
- Developers running the e2e smoke script and the demo pipeline script.

## Constraints

- Must not change the internal `status` value or the completion envelope: the state machine and the handback loop read them.
- Must not re-implement the rule: `agents.triager._status_verdict` stays the single source.
- A frontend talking to an older server (no new field) must behave as today.
- A status.json without verdict counts must behave as today.
- No cluster, secret or gitops change. Other teams edit nearby code in this wave: smallest diff.

## Open questions

None. The token-ceiling outcome (#1510) lives outside `_status_verdict` and is out of scope here.

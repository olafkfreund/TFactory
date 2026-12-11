---
status: approved
approved_digest: 3bc3f2e793f32fd8
issue: 1742
author: Olaf Krasicki-Freund
---

# Intent: Preserve the worker's terminal verify verdict

## Problem

TFactory's reaper checks the current workspace status and later writes `failed`. If the worker commits `triaged` between those operations, the reaper can overwrite that verdict and send a conflicting completion to CFactory. An offline interleaving reproduced the overwrite at `9f52a75f`. The historical live incident in #1599 remains a separate case to verify.

## Proposed outcome

When a worker publishes a terminal verdict for the current attempt, a reaper working from an earlier read cannot replace it or emit a contradictory completion. An orphaned or genuinely failed attempt still reaches its documented outcome. A deterministic regression check exercises the worker/reaper ordering and the stale-attempt case.

## Affected users and systems

TFactory verification workers, its control-plane reconciler, CFactory completion consumers, and users who act on verification verdicts. This is a focused follow-up to #1718.

## Constraints

Preserve the valid orphan and deadline handling and the public verdict contract. Use the existing durable state and attempt ownership where available. Reproduce and verify the race offline before any live acceptance work.

## Open questions

None for the problem framing.

---
status: approved
issue: 1707
author: Olaf Krasicki-Freund
---

# Intent: Map regenerated tests to their acceptance criterion in the AC ledger

## Problem

The AC fidelity ledger matches each plan subtask to a verdict by test ID. When
the evaluator regenerates a test, it removes the original verdict row and adds
a replacement whose ID is `<id>-regen1` and whose `regenerated_from` field
holds the original ID. The ledger does not read `regenerated_from`, so the
replacement matches no subtask and its acceptance criterion reads as
unverified. A run where every test was regenerated and accepted can report
0/N acceptance criteria verified. Found in the wave-3 review of #1701.

## Proposed outcome

- An acceptance criterion whose test was replaced by regeneration is graded
  from the replacement's verdict (accept → verified, flag → flagged only).
- `findings/ac_fidelity.json`, `findings/ac_fidelity.md` and the
  `verification.traceability[]` rows all agree on this.
- The ledger lists the replacement under its criterion with its own test ID
  (`<id>-regen1`) and file, so the report shows which test gave the evidence.

## Affected users and systems

- Readers of the AC fidelity report and the traceability matrix (portal and
  completion callback consumers).
- Backend only: `apps/backend/agents/ac_fidelity.py` and the ledger rows that
  `apps/backend/agents/triager.py` builds. No frontend, schema or deployment
  change.

## Constraints

- Map only through `regenerated_from`. Do not guess from the `-regen1`
  suffix: a row without the field stays unmatched.
- Do not change the evaluator's regeneration code (other work in this wave
  touches it) and do not import the evaluator module from the ledger.
- Runs with no regenerated tests must produce the same ledger as before.
- The ledger must keep its rule that it never breaks triage.

## Open questions

None.

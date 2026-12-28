---
status: approved
issue: 3985
author: olafkfreund
---

# Intent: the verdict text reports recorded runs (Factory#3985)

## Problem

The verdict text is `findings/triage_report.md`. It is also the pull request
comment. The judge model writes `findings/verdicts.json`, and much of what it
types there is printed as measured fact. A test that never ran can be posted as
accepted, with a stable run, a killed mutation and a verification level.

## Proposed outcome

- **O1.** Every measured value in a verdict, and the score built from it, comes
  from a record. With no record it says so.
- **O2.** A verdict with no recorded run is not accepted and grades no
  verification level. A verdict that names no generated test is not counted.
- **O3.** The judge can write only its own decision.
- **O4.** A failure while adding the records leaves no accept behind.

## Affected users and systems

Readers of the TFactory verdict, the pull request comment, the web view and the
completion event. No host or deploy change.

## Constraints

- A good test in a lane that runs it must stay accepted.
- Stored verdicts are not rewritten.
- The hub half of Factory#3985 is merged. No new finish gate here.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23: this is heavy work, because it protects the verdict against forged
claims.

---
status: approved
issue: 1716
author: olafkfreund
---

# Intent: keep generated tests faithful to the acceptance criteria

## Problem

TFactory generated a test that expected `--top 0` to fail even though the fixture permits it. The
latest P1 rerun exposed the same failure mode with a different requirement. A generated assertion
expected an array of JSON pairs, while the spec explicitly requires objects with `word` and
`count` fields. The 39 repository tests passed at the verified source commit. TFactory's generated
suite recorded two failures, and AIFactory held the merge until the run timed out.

[Earlier boundary case](https://github.com/olafkfreund/TFactory/issues/1716) · [P1 rerun evidence](https://github.com/olafkfreund/Factory/issues/3939#issuecomment-7257266212)

## Proposed outcome

TFactory uses the acceptance criteria to recognize and correct generated expectations that
contradict them. The verification report shows which acceptance criterion supports the decision and
what happened to the generated test. The observed boundary and JSON cases have offline regression
coverage. A matching negative case proves that a valid test still rejects product code that
violates the spec.

## Affected users and systems

TFactory-generated verification tests, evaluation and triage, AIFactory's merge gate, and the
Factory P1 journey.

## Constraints

Keep the service merge gate and evidence requirements. A real product defect or unresolved
verification failure must still hold the merge. Keep tests and evidence attributable to the source
revision. Verify the repair offline before spending another guarded live attempt.

## Open questions

None.

---
status: approved
issue: 1780
author: olafkfreund
---

# Intent: the criterion-literal gate matches long values exactly

## Problem

The criterion-literal gate (#888, `apps/backend/agents/criterion_literals.py`) checks that a generated test states every number its acceptance criterion states. It rounds numbers before it compares them, so a long value can be credited by a nearby one:

- A criterion value with more than 28 significant digits is rounded to 28. `total is 101.00000000000000000000000001` is credited by a test that only says `101`. The gate fails open. This happens on `dev` today, in every language, and does not need the folding from #1619.
- The same rounding credits a Python float literal that cannot hold the value. A test that writes the 29-digit value as a float runs on `101.0`, yet it is credited.

The two-step lock in `gen_functional` (the values step 1 wrote from the criterion must survive wiring) uses the same rounding, so it does not lock a long value correctly either.

Impact is low: real criteria rarely state values this long.

## Proposed outcome

- **O1.** A criterion value is credited only by a test value exactly equal to it, or a literal Python reads as it, however many digits it has. `total is 101.00000000000000000000000001` against a test that only says `101` reports that value as missing.
- **O2.** A Python float literal is credited only by the value Python reads. A criterion value longer than a float holds, written as a float literal with the same digits, is reported missing; written as a string or `Decimal("...")` it is credited.
- **O3.** The two-step lock uses the same rule: a wiring step that replaces a long criterion value with a nearby one is rejected.

## Affected users and systems

TFactory Gen-Functional: the criterion-literal gate, the two-step lock, and `criterion_conflict.py`, which reads the same criterion values. Backend only. No API, schema or deploy change.

## Constraints

- One rule, in `criterion_literals.py`, used by the gate and the lock. No second comparison in `gen_functional.py`.
- Values that are accepted today and fit in a float stay accepted: `10.00`, `10.0`, `10` and `1e1` are the same value.
- Generated code is never executed.
- Independent of #1619 and PR #1746 (derived values, waiting on an owner decision). This change does not fold arithmetic and must be correct with or without that PR.

## Open questions

None.

---
status: approved
issue: 1993
tiers:
  1: "standard - local logic with a regression check"
reviewers:
  - agy (diff)   # the implementer's blind spots
files:
  - plan/2026-12-28-1993-test-in-checkout.md
  - apps/backend/agents/gen_functional.py
  - tests/test_gen_functional.py
  - CHANGELOG.md
dependencies: []
---

# Plan: take a generated test that landed in the code checkout (#1993)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Why

The agent works in the code checkout and is told to write to the run folder. Sometimes it writes the
right path below its working folder. TFactory then says that nothing was written and plans the
subtask anew at extra cost; the stray file stays in the checkout, where it can break the build.

## Proposed outcome

- **O1.** A test that the agent newly wrote at the same path in the checkout is taken as the generated test.
- **O2.** A file that was there before, or a link, is not taken.

## Design

Before each session the code notes whether each expected file exists in the run folder and in the
checkout. After it, a file that is new in the checkout is moved to the run folder, unless the session
changed the one there. A link is never followed. The guards then judge the file as always.

Rejected: a stricter prompt. It already names the full path, and a model can still get it wrong.

Risk: a second session that writes to the checkout replaces the first draft. That is what the agent meant.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A test that the agent newly wrote at the same path in the checkout is taken | `test_a_test_written_into_the_checkout_is_taken` | pre-merge |
| O2 A file that was there before, or a link, is not taken | `test_a_file_the_agent_did_not_write_stays_in_the_checkout` | pre-merge |

## Steps

1. `apps/backend/agents/gen_functional.py`: `_take_from_checkout`, called after every session; tests; CHANGELOG. → `pytest tests/test_gen_functional.py`
   Deps: none
   Traps: the second step and the import repair write again
   Skills: none

## Post-merge

1. Release, then a Java verify over MCP.

## Tests

`pytest tests/test_gen_functional.py tests/test_regenerate_test.py` → all pass.

## Rollback

Revert the commit.

## Deviations

- After the diff review: nothing is moved after a session that broke off, and nothing is moved through a link in the run folder.

## Evidence

- 1 red: `pytest tests/test_gen_functional.py tests/test_regenerate_test.py` on dev's code → 1 failed, 58 passed
- 1: `pytest tests/test_gen_functional.py tests/test_regenerate_test.py` → 64 passed
- O1: `pytest tests/test_gen_functional.py` → pass, part of the 64 above
- O2: `pytest tests/test_gen_functional.py` → pass, part of the 64 above

## Review triage

- agy-diff r1: 4 findings
- agy-diff r1 F1 [blocker] A link in the run folder is followed by the move => fixed (apps/backend/agents/gen_functional.py)
- agy-diff r1 F2 Half a file of a broken-off session replaces the last good one => fixed (apps/backend/agents/gen_functional.py)
- agy-diff r1 F3 Second step, several files and an inner link are not tested => fixed (tests/test_gen_functional.py)
- agy-diff r1 F4 Two writes within one clock tick look like none => rejected: a session takes seconds

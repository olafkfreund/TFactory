---
status: draft
issue: 2066
tiers:
  1: "light — one exclusion in the checkout comparison, with a test"
  2: "standard — each failed Go and Rust test gets its own output, with tests on real reports"
  3: "standard — which rejected tests may be rewritten, and what the judges are told; tests for both directions"
  4: "light — changelog"
reviewers:
  - codex   # plan review
  - codex   # diff review by a provider that did not write it
files:
  - plan/2026-12-31-2066-repair-compiled-tests.md
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/nix_env.py
  - apps/backend/agents/nix_rust_lane.py
  - apps/backend/agents/regeneration.py
  - apps/backend/agents/rewrite_checks.py
  - apps/backend/prompts/evaluator.md
  - tests/test_evaluator_regeneration.py
  - tests/test_commit_only_good_tests.py
  - tests/test_rewrite_checks.py
  - tests/test_regeneration.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a wrong generated test in a compiled language can be repaired

## Why

TFactory rewrites a generated test that is itself wrong. For Go, Rust, Java and Kotlin that never succeeds, so a wrong
test always ends as a rejected test and reads as a fault of a good app.

## Proposed outcome

- **O1.** TFactory's own report folders in the checkout no longer count as a change of the product. Any other change does.
- **O2.** A failed Go or Rust test shows its own failure to the judges, the author and the report.
- **O3.** A rewrite of a faulty Go, Rust, Java or Kotlin test can replace it when it passes and all three judges accept it
  and say it checks as much.
- **O4.** A test that asks for more than its criterion is named as a contradiction, so the existing repair starts.
- **O5.** A test that fails because of the app stays rejected.

## Design

- O1: `_checkout_snapshot` leaves out the lanes' report folders by their exact names at the root of the checkout
  (`.tf_pytest`, `.tf_gotest`, `.tf_gradle`, `.tf_maven`, `.tf_e2e`), taken from the constants in `nix_env.py`. No pattern:
  another `.tf_*` name still counts. The lanes delete and write these folders themselves, so nothing of the product is there.
- O2: `_per_test_stability` gets an optional `own_output(record)`; its text replaces the whole run's tail for that test.
  Go: the text of the `failure`/`error` elements of the file's own test functions and their subtests, in its own package.
  Rust: the part of the output between this target's `Running tests/<name>.rs` line and the next one. Without such text the
  whole tail stays, as today. The outcome itself is decided as before.
- O3: `lost_checks` can read only Python and JS/TS. For the other languages `fault_rewrite_refusal` goes on to the next
  gate instead of refusing: three or more judges, all with `rewrite_keeps_checks: true`, plus the accept and the passing
  runs that are already needed. For Python and JS/TS nothing changes. An unreadable Python or JS/TS file still refuses.
- O4: `evaluator.md`: `spec_contradiction` also covers an expectation stricter than the criterion that refuses what the
  criterion allows (such as one exact wording of a README). The rest of that path is unchanged: the criterion is quoted,
  the rewrite passes, and a majority accepts it on the same criterion.
- Who may start a repair stays as it is (all judges for `test_fault`). A majority rule is not needed once O4 gives the
  third class its name, and it would weaken the protection of real defects.
- Rejected: report folders outside the checkout (the sandbox job can only write there); to accept tests that fail; to
  leave out rejected tests from the count; a parser for the checks of each compiled language.
- Risk: a judge calls a real defect a contradiction. As today the rewrite must pass and be accepted on that same criterion.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 report folders | tests: report folder changed → rewrite kept; `.tf_other` or product file changed → `checkout_changed` | pre-merge |
| O2 own failure | tests with the real two-package Go report of the run and a two-target cargo output | pre-merge |
| O3 rewrite kept | tests: Go rewrite with three yes votes → replaced; one no or a missing answer → refused; Python as before | pre-merge |
| O4 label | the prompt text; a real verify run of the same Go app where both tests are repaired | post-merge |
| O5 defect stays | existing tests of the regeneration gates stay green | pre-merge |

## Steps

1. `evaluator.py` `_checkout_snapshot`, constants in `nix_env.py`; test → `pytest tests/test_evaluator_regeneration.py`
   Deps: none
   Traps: `nix_env` imports are lazy in this module
   Skills: none
2. `evaluator.py` `_per_test_stability`, `_go_bundles`, `_rust_bundles`; `nix_rust_lane.py`; tests → `pytest tests/test_commit_only_good_tests.py`
   Deps: none
   Traps: output is untrusted text; the first line "FAILED: this test failed" stays, the failure kind is read from it
   Skills: none
3. `regeneration.py`, `rewrite_checks.py`, `evaluator.md`; tests → `pytest tests/test_regeneration.py tests/test_rewrite_checks.py`
   Deps: none
   Traps: no weaker gate for Python and JS/TS
   Skills: none
4. `CHANGELOG.md` → read
   Deps: 1, 2, 3
   Traps: under Unreleased
   Skills: none

## Post-merge

1. Release, then a new Go run from idea to Done with no rejected test.

## Tests

The named files, then the whole suite; ratchet and ruff.

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

## Review triage

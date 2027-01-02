---
status: approved
issue: 2100
tiers:
  1: "standard — one more accepted answer in the gate for rewritten tests, with regression tests"
files:
  - plan/2027-01-02-2100-rewrite-criterion.md
  - apps/backend/agents/regeneration.py
  - apps/backend/agents/evaluator.py
  - tests/test_regeneration_select.py
  - tests/test_source_suite.py
  - CHANGELOG.md
dependencies: []
reviewers:
  - codex   # diff review, default of agent-team mode
---

# Plan: a rewrite may prove the criterion its test was planned for

## Why

A generated test can contradict one criterion (AC2) while it tests another (AC12). TFactory rewrites it. When only some
reviewers named the contradiction, the rewrite counts only if the accepting reviewers name AC2. They rightly name AC12,
so a good rewrite is thrown away and one rejected test blocks the card. Seen in the Go proof run of 2027-01-02.

## Proposed outcome

- **O1.** A stable rewrite that the reviewers accept for the criterion its test was planned for replaces the wrong test.
- **O2.** A rewrite accepted for any other criterion, or for different ones, is still refused.

## Design

The plan gives each test a `rationale` that starts with `AC#<n>:`. The number is looked up among the labels (`AC#12:`)
that the intake itself carries; neither the model's wording nor a list position is used. The accepts may name the contradicted criterion or this one, and all
accepts must name the same one. No number, a label that is missing or stands for two approved criteria, or a criterion
that conflicts with another: only the contradicted criterion counts, as before. The other gates stay: three stable runs, a majority of accepts, no product change.

Rejected: dropping the criterion check (a rewrite could then test something else); asking the reviewers for the
contradicted criterion (the rewrite does not test it).

Risk: a planner that numbers a test wrongly. Then the reviewers must still name exactly that criterion, or it is refused.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 a rewrite accepted for its planned criterion replaces the test | new case in `tests/test_source_suite.py`, and the votes of the Go run | pre-merge |
| O2 other or mixed criteria are refused | cases in `tests/test_regeneration_select.py` | pre-merge |

## Steps

1. `agents/regeneration.py`: `split_replacement_quote` takes the allowed criteria and wants one of them from every accept;
   new `planned_criterion`. `agents/evaluator.py`: `_collect_replacements` records the planned criterion,
   `_merge_replacement_rows` passes both → verify by the two test files and the whole suite.
   Deps: none
   Traps: audit entries are written to `verdicts.json`; the triager reads `criterion` and `replacement_quote`.
   Skills: none

## Tests

`python -m pytest tests/test_regeneration_select.py tests/test_source_suite.py`, then the whole suite.

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

- 1: `python -m pytest tests/ -n 16 --ignore=tests/docker` → all passed
- 1 red: `python -m pytest tests/test_source_suite.py -k top_zero` with the old code → the new case failed, 'original' instead of 'original-regen1'
- O1: `split_replacement_quote` on the three stored votes of the Go run → old rule None, new rule AC12
- O1: `planned_criterion` on the 15 stored runs → 294 of 296 tests resolved, the others keep the old rule
- O2: `python -m pytest tests/test_regeneration_select.py` → other, missing and mixed criteria refused

## Review triage

- codex-diff r1: 1 finding
- codex-diff r1 F1 [blocker] the planned criterion was found by list position, which can differ from the intake's own numbers => fixed (apps/backend/agents/regeneration.py)
- codex-diff r2: 2 findings
- codex-diff r2 F1 [blocker] a label inside a fenced example counted => fixed (apps/backend/agents/regeneration.py)
- codex-diff r2 F2 [blocker] a label used again under Verification was not seen as ambiguous => fixed (apps/backend/agents/regeneration.py)

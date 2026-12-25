---
status: draft
issue: 1943
tiers:
  1: "standard - local choice of runner in the Docker fallback, with a regression check"
  2: "light - planner prompt and changelog"
reviewers:
  - agy (plan)  # independent check of the scope
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1943-ts-suite-runner.md
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/planner.py
  - apps/backend/prompts/planner.md
  - tests/test_ts_api_runner_1943.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a TypeScript suite is never run by the wrong runner (#1943)

## Why

#1941 said that a TypeScript api suite may be given to pytest. It is not: jest and
vitest serve only the unit lane, so `_normalise_single_lane` moves such a subtask
to unit, and it goes to the Jest lane (#1941 is closed). Two related faults do
exist:

- In the Docker fallback (no Nix runner), `_resolve_jest_runner_fn` runs every
  suite with `npx jest`, including a vitest suite. The Nix path does not.
- `prompts/planner.md` offers TypeScript on the api lane. The suite then moves
  to unit and gets no target URL.

## Proposed outcome

A vitest suite is run by vitest on both paths. The planner prompt no longer
offers TypeScript on the api lane.

## Design

- Docker fallback: use `_nearest_vitest_package`, as the Nix path does. When it
  matches, run `vitest run` in `tfactory-runner-vitest:latest`.
- Docker fallback: generated tests live under `spec_dir`, not the project. Take
  their path relative to `spec_dir`, as the Nix path does, so the package is
  found and the test keeps its authored path. This applies to jest suites too.
- Prompt: the api lane is pytest, junit, karate. A TypeScript HTTP test is an
  in-process unit test.
- One log line when the planner moves a subtask from api to unit.
- Not done: a TypeScript runner for live targets on the api lane.

## Steps

1. `evaluator.py`: in the Docker fallback, the `spec_dir`-relative path and the
   vitest branch.
2. `planner.md`, the log line in `planner.py`, `CHANGELOG.md` (Unreleased, Fixed).

## Tests

`tests/test_ts_api_runner_1943.py`, with a stand-in `DockerRunner`: the image and
command for jest, for vitest at the root and in a subpackage, with the test
under a separate spec dir as in the evaluator, and staged at its authored path; an api-lane jest
or vitest subtask reaches the Jest lane, not pytest; the prompt line is gone.
Also run `tests/test_planner*.py`, `tests/test_jest*.py`, `tests/test_evaluator*.py`.
No real vitest or container run.

## Rollback

Revert the commit. No data or config changes.

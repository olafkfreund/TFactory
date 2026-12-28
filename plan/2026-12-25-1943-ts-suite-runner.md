---
status: approved
issue: 1943
tiers:
  1: "standard - runner choice and the not-run verdict in the jest lane, with regression checks"
  2: "light - planner prompt and changelog"
reviewers:
  - agy (plan)  # independent check of the scope
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1943-ts-suite-runner.md
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/nix_env.py
  - apps/backend/agents/stability_runner.py
  - apps/backend/prompts/planner.md
  - tests/test_ts_api_runner_1943.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a TypeScript suite is never run by the wrong runner (#1943)

## Why

#1941 said that a TypeScript api suite may be given to pytest. It is not: jest and
vitest serve only the unit lane, so `_normalise_single_lane` moves such a subtask
to unit, and it goes to the Jest lane. Related faults do exist:

- In the Docker fallback (no Nix runner), `_resolve_jest_runner_fn` runs every
  suite with `npx jest`, including a vitest suite.
- The Nix path looks only at the nearest `package.json`. So a Jest suite in a
  repository with both runs under vitest, and a vitest suite whose package does
  not declare vitest runs under jest.
- `prompts/planner.md` offers TypeScript on the api lane, in two places. The
  suite then moves to unit and gets no target URL.

## Proposed outcome

A Jest suite still runs with Jest, staged where it is staged today. A vitest
suite is run by vitest or reported `not run:` with the reason. The planner prompt
no longer offers TypeScript on the api lane.

One exception, from "the label decides first": a `jest`-labelled suite that uses
vitest globals only (no `vi.` call, no `vitest` import), in a package that
declares only vitest, runs under vitest today on the Nix path (#1600). It will
run under Jest, and can be reported failed.

## Design

- One choice, `nix_env._vitest_dir`, used by both paths:
  - `framework: vitest`: vitest.
  - `framework: jest`: jest, unless the test file itself is vitest code, which
    jest cannot run.
  - no framework: vitest if the file is vitest code; jest if it calls `jest.`;
    else the nearest `package.json` decides. Where it declares both, each path
    keeps what it runs today: vitest on Nix, jest in the Docker fallback.
  - vitest code means an import of `vitest`, or a call of a vitest `vi.` API
    (`fn`, `mock`, `spyOn` and the like) in a file with no `jest.` call. Comment
    lines do not count.
  - vitest runs from the directory of the nearest `package.json`.
- The jest runner is built per subtask, so it gets the subtask's framework.
- Docker fallback, vitest only: `vitest run` in `tfactory-runner-vitest:latest`,
  with the test staged at its path relative to `spec_dir`, so relative imports
  and the package resolve. Jest staging and command are unchanged.
- The image exists in the repository (`docker/tfactory-runner-vitest/Dockerfile`);
  `runner-images.yml` builds it and publishes it to GHCR from `main`. A given
  host may still lack it, which gives `not run:`.
- Not run: a vitest run that exits non-zero and prints no `Tests ... passed` or
  `failed` summary (missing image, dependency or binary, bad config, no test
  found, or the test file or one of its imports fails to load), or no docker
  binary. So a change that removes a module a vitest suite imports is flagged,
  not failed. It is stability `error` with `not run: <reason>`,
  which the verdict step flags. `check_stability` and `_stability_for_subtask`
  keep that prefix. `--no-color --reporter=default` makes the summary readable.
- The Docker vitest command ends with `chmod -R` on `/scratch/node_modules`, so
  the host can delete what the container user wrote.
- Prompt: both places. The api lane is pytest, junit, karate; a TypeScript HTTP
  test is an in-process unit test.
- Not done: a TypeScript runner for live targets on the api lane; installing
  project dependencies in the Docker fallback.

## Steps

1. `nix_env.py`, `evaluator.py`, `stability_runner.py`: the choice, the Docker
   vitest branch, the not-run result.
2. `planner.md`, `CHANGELOG.md` (Unreleased, Fixed).

## Tests

`tests/test_ts_api_runner_1943.py`, with stand-in `DockerRunner` and Nix sandbox:
image, command and staged path per case; did-not-run is `not run:`, a failed
vitest test still fails; `vi.` look-alikes; the Nix choice; a vitest setup failure on the per-sample
and batched paths; both prompt places. The Jest Docker cases and the failed-still-fails
case also pass on the old code: they guard unchanged behaviour. Also run `tests/test_jest*.py`, `tests/test_planner*.py`,
`tests/test_evaluator*.py`, `tests/test_nix_env.py`, `tests/test_nix_batched*.py`,
`tests/test_stability*.py`. No real vitest, Nix or container run.

## Rollback

Revert the commit. No data or config changes.

## Deviations

- For the lint limits: the Docker fallback's staging and its Vitest command are
  two helpers in `evaluator.py`, and `run_jest_lane_via_nix` lost its `timeout`
  argument, which no caller passed (300 s, as before).

## Evidence

- 1 red: `pytest tests/test_ts_api_runner_1943.py` with dev's code → 23 failed (some of them only because dev's functions take no framework argument)
- 1: `pytest` over the Jest, planner, evaluator, nix, stability and prompt tests → 897 passed
- 1: `gates` → no changed file regressed
- 2: 9125644b
- O1: `pytest tests/test_ts_api_runner_1943.py` → 23 passed
- O2: `pytest tests/test_ts_api_runner_1943.py` → 23 passed, both prompt places included

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] package.json alone could move a Jest suite to vitest; vitest image and not-run handling unchecked => fixed (apps/backend/agents/nix_env.py `_vitest_dir`: the label decides first, `vi.` counts only for vitest API names outside comments and with no `jest.` call, an unlabelled suite with `jest.` calls stays on jest, and the Docker fallback keeps jest where both are declared; apps/backend/agents/evaluator.py `_resolve_jest_runner_fn`; the image exists: docker/tfactory-runner-vitest/Dockerfile, built by .github/workflows/runner-images.yml; a missing image or dependency is `not run:`)
- agy-plan r1 F2 [blocker] vitest suites without vitest in the nearest package.json still run under jest and fail => fixed (apps/backend/agents/nix_env.py `_vitest_dir` and `_require_vitest_ran`; tests/test_ts_api_runner_1943.py)
- agy-plan r1 F3 second TypeScript-on-api site in planner.md; tests that pass today; untested log line => fixed (apps/backend/prompts/planner.md, both places asserted in tests/test_ts_api_runner_1943.py; the api-routing test and the planner.py log line are dropped)
- agy-plan r1 F4 Docker fallback details underspecified (spec_dir None, image argument, subpackage cd and quoting, jest staging change) => fixed (apps/backend/agents/evaluator.py: spec_dir None is guarded, `image=` still applies to jest only, the path is quoted, jest staging and command are unchanged, the vitest command makes its node_modules removable; plan Design says so)
- agy-plan r1 F5 tier line and files list omit touched files => fixed (plan/2026-12-25-1943-ts-suite-runner.md: planner.py is no longer changed; nix_env.py and stability_runner.py are listed)
- agy-diff r1: 4 findings
- agy-diff r1 F1 a Vitest suite whose beforeAll throws counts as not run => rejected: none of its tests ran, which is what the plan defines as not run; it is not accepted as passed either
- agy-diff r1 F2 a Vitest import inside a string or a comment without a star moves a Jest suite => rejected: a generated suite that quotes such a line is not a real case, and a full parser is out of proportion
- agy-diff r1 F3 three pass-through arguments have no test of their own => rejected: each is one argument handed on, checked by reading
- agy-diff r1 F4 the red count of an earlier test version => fixed (plan/2026-12-25-1943-ts-suite-runner.md)

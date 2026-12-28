---
status: approved
issue: 1948
spec: spec/2026-12-25-1948-auto-fix-start-limit.md
tiers:
  1: "heavy - money and concurrency: how many paid runs one poll starts, and the lock"
  2: "heavy - money: removes a second start request for runs already started"
  3: "light - changelog, env reference, env example and one OpenAPI description"
reviewers:
  - agy (plan)  # the cap and what it does not cover, before approval
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-25-1948-auto-fix-start-limit.md
  - spec/2026-12-25-1948-auto-fix-start-limit.md
  - plan/2026-12-25-1948-auto-fix-start-limit.md
  - apps/web-server/server/config.py
  - apps/web-server/server/services/auto_fix_service.py
  - apps/web-server/server/routes/auto_fix.py
  - apps/frontend-web/src/components/github-issues/hooks/useAutoFix.ts
  - apps/frontend-web/src/components/github-issues/hooks/useAutoFix.test.ts
  - apps/frontend-web/src/lib/api-adapter.ts
  - tests/test_auto_fix_round_limit.py
  - apps/web-server/.env.example
  - .env.example
  - docs/environment-reference.md
  - techdocs/specs/tfactory-web-api.openapi.json
  - CHANGELOG.md
dependencies: []
---

# Plan: Auto-Fix starts a limited number of runs per poll (#1948)

Decided by the manager on the owner's pre-approval of 2026-12-23.

The claim holds on current `dev`. The service is in use: the "Auto-Fix New"
switch on the GitHub Issues page polls `check-new` every 5 minutes and on
Refresh, and one poll starts every new issue. Money is spent on the delegation
path (planner run plus coding-agent assignment per issue; project setting
`delegateByDefault`, GitHub only for polled issues). The non-delegated start exits
before any model call (`run.py`: "TFactory verifies; it does not implement",
#1114). The design follows AIFactory#2538.

Decisions:

- At most `AUTO_FIX_MAX_STARTS_PER_ROUND` (env
  `APP_AUTO_FIX_MAX_STARTS_PER_ROUND`, default 3, `ge=0`, 0 starts none) new
  issues per poll, lowest number first (compare as integers). Attempts count.
  The answer gains `waiting`; one log line gives it. Waiting issues get no spec.
- One round per project: `fcntl.flock`, non-blocking, on
  `<project>/.tfactory/auto_fix.lock`. A busy poll answers empty with
  `busy: true`. Other lock errors fail the request.
- `check_new_issues` returns each number once. The list window stays at the
  newest 100 open issues (not AIFactory's 1000): no new backlog starts.
- Already imported: the `gh`/`mr`/`wi` marker at the start of the spec name
  only, or `requirements.json` `metadata.githubIssueNumber` /
  `githubIssue.number`.
- The page calls `check-new` only.
- Not covered: polls that do not overlap each get the limit; the single-issue
  start route takes no lock; three oldest issues that always fail before a spec
  is written block newer ones (the changelog and env reference say so); a
  waiting issue drops out once 100 newer open issues exist; an old tab still
  sends the second start until reloaded.
- Not covered, follow-ups: the non-delegated start fails every time (it is
  every polled start without `delegateByDefault`, and all on GitLab and Azure DevOps); the
  delegation runner assigns the coding agent even if the planner failed.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 at most 3 starts per poll by default, oldest first, changeable | `tests/test_auto_fix_round_limit.py` | pre-merge |
| O2 the rest wait, start later, log and answer say how many | `tests/test_auto_fix_round_limit.py` | pre-merge |
| O3 overlapping polls start no issue twice | `tests/test_auto_fix_round_limit.py` | pre-merge |
| O4 the page sends no second start | `useAutoFix.test.ts` | pre-merge |

## Steps

1. `server/config.py`: add `AUTO_FIX_MAX_STARTS_PER_ROUND: int = Field(3, ge=0)`.
   `server/services/auto_fix_service.py`: the lock in
   `check_new_and_start_all` (body moves to `_run_round`), the sort and cap,
   `waiting`, the de-duplication, the anchored marker (in
   `_existing_issue_numbers` and in `start_auto_fix`) and the two
   `requirements.json` keys. Add `tests/test_auto_fix_round_limit.py`.
   Verify: the new tests fail before and pass after.
   Deps: none
   Traps: `IssueData.number` is a string; run tests with a temporary HOME
   Skills: none
2. `useAutoFix.ts`: the timer and `checkForNewIssues` call `checkNewIssues`
   only. `api-adapter.ts`: correct the comment on `checkNewIssues`. Add
   `useAutoFix.test.ts`.
   Verify: `npx vitest run src/components/github-issues/hooks/useAutoFix.test.ts`
   fails before and passes after; `tsc --noEmit`; eslint.
   Deps: none
   Traps: none
   Skills: none
3. `CHANGELOG.md` (Unreleased, Fixed; say that polls need the switch on, that
   only the newest 100 open issues are listed, that a failing import keeps a slot
   and that open tabs must be reloaded), the new row in
   `docs/environment-reference.md` (Portal runtime), the entry in
   `.env.example`, `apps/web-server/.env.example`, the `check-new` docstring in
   `routes/auto_fix.py` and the same first line in
   `techdocs/specs/tfactory-web-api.openapi.json`.
   Verify: `git diff` shows these; `pytest tests/test_verify_job_settings.py`.
   Deps: 1, 2
   Traps: none
   Skills: none

## Tests

- `pytest tests/test_auto_fix_round_limit.py tests/test_auto_fix_pull_on_poll.py
  tests/test_verify_job_settings.py tests/test_delegation_v1_gaps.py
  tests/test_string_identifier.py tests/test_project_clone_pod_token.py
  tests/test_git_provider_base_url_guard.py`
- The vitest, `tsc` and eslint commands from step 2; ruff check and format.
  Ruff already reports one `datetime.UTC` finding in the service on `dev`.

## Rollback

Revert the merge commit. No data or schema change; the lock file and the
`waiting` field can stay. To stop starts without a revert, set
`APP_AUTO_FIX_MAX_STARTS_PER_ROUND=0` and restart.

## Deviations

- The search for an issue's task folder compares the parts of the name instead of building
  a pattern from the number, because the code scanner reports that. Same matches.

## Evidence

- 1 red: `pytest tests/test_auto_fix_round_limit.py` with dev's code → 13 failed
- 1: `pytest` over the Auto-Fix, setting and delegation tests → 580 passed
- 1: `python scripts/ratchet_lint.py --base origin/dev` → passed
- 2 red: `npx vitest run useAutoFix.test.ts` with dev's page → 1 failed
- 2: `npx vitest run` → 591 passed
- 3: a1894072
- O1: `pytest tests/test_auto_fix_round_limit.py` → passed
- O2: `pytest tests/test_auto_fix_round_limit.py` → passed
- O3: `pytest tests/test_auto_fix_round_limit.py` → passed
- O4: `npx vitest run useAutoFix.test.ts` → passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 the root .env.example lists every setting too => fixed (.env.example)
- agy-plan r1 F2 the spec does not name tests for double numbers, the marker and earlier tasks => rejected: the three tests exist in tests/test_auto_fix_round_limit.py; only the list in the spec is shorter
- agy-plan r1 F3 Azure DevOps is missing where the failing start is described => fixed (plan/2026-12-25-1948-auto-fix-start-limit.md)
- agy-diff r1: 1 finding
- agy-diff r1 F1 a task named like gh2fa hides issue 2 => fixed (tests/test_auto_fix_round_limit.py::test_a_marker_inside_a_slug_is_not_the_issue)

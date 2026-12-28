---
status: approved
issue: 1960
spec: spec/2026-12-25-1960-auto-fix-needs-delegation.md
tiers:
  1: "heavy - money and concurrency: the claim that stops a second paid run"
  2: "light - test fixture follows the delegated path"
  3: "light - changelog and one OpenAPI description"
  4: "standard - the button and queue hook follow the server state, with vitests"
reviewers:
  - agy (plan)  # the refusal rule and what happens to old entries
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-25-1960-auto-fix-needs-delegation.md
  - spec/2026-12-25-1960-auto-fix-needs-delegation.md
  - plan/2026-12-25-1960-auto-fix-needs-delegation.md
  - apps/web-server/server/services/auto_fix_service.py
  - apps/web-server/server/routes/auto_fix.py
  - tests/test_auto_fix_without_delegation.py
  - tests/test_auto_fix_round_limit.py
  - techdocs/specs/tfactory-web-api.openapi.json
  - CHANGELOG.md
  - apps/frontend-web/src/components/github-issues/components/AutoFixButton.tsx
  - apps/frontend-web/src/components/github-issues/components/IssueDetail.tsx
  - apps/frontend-web/src/components/github-issues/components/IssueDetail.test.tsx
  - apps/frontend-web/src/components/github-issues/hooks/useAutoFix.ts
  - apps/frontend-web/src/components/github-issues/hooks/useAutoFix.test.ts
  - apps/frontend-web/src/shared/types/github-api.ts
dependencies: []
---

# Plan: Auto-Fix refuses what it cannot do, and pays once per issue (#1960)

Decided by the manager on the owner's pre-approval of 2026-12-23.

The claim holds: a start without delegation leaves a spec, a worktree, a branch
and a `building` entry (#1114). Also, the start route has no lock and does not
read the queue, so a second click or a reload pays for a second run. Start after
#1951 and #1955 are merged.

## Design

As in the spec.

Server, `services/auto_fix_service.py`:

- `start_auto_fix` claims the issue with a non-blocking `flock` on
  `.tfactory/auto_fix.<number>.lock`, held for the whole start (as the #1948
  round lock; holds between replicas, freed if the process dies). A held claim
  raises `AlreadyStartedError` and sends no event.
- Under the claim, an entry of this issue and repository (`_same_issue`: equal
  `gitRepo` or either blank; `_upsert_queue_item` uses it too) that is `delegated`,
  `in_review`, `declined` or `completed` raises it too, after sending
  `auto_fix:complete`. `failed`, and `planning` with a free claim (a dead run),
  may be started again. The old body becomes `_start_claimed`.
- The route answers 409 to both refusals; a poll lists them under `errors`.
- Delegation is decided before anything is fetched or written: provider
  `github` or `gitlab`, and the spec's `enableDelegation`, or `delegateByDefault`
  (GitHub only) where the spec does not say. Otherwise `auto_fix:error` and
  `NoDelegationError` (409, not a `ValueError`, which gives 404).
- The non-delegated branch, the `building` status, the `started` result and the
  `auto_fix:started` event are removed.
- `get_queue` reports `building` as `failed` with its own text, and reads a
  digit-string `issueNumber` as a number.
- A successful delegation sends `auto_fix:complete`.
- A new issue is imported by `_import_issue`; if that raises, `auto_fix:error`
  with a fixed text is sent and the error re-raised (no entry is written).
- Everything after the `planning` upsert, `_provider_for` included, is in one
  `try`: any exception marks the entry `failed` and sends `auto_fix:error`. The
  planner reason is kept; other errors get a fixed text.

Page:

- `AutoFixButton`: `delegated`, `in_review`, `declined`, `completed` show the
  done line; a running retry shows progress, not the old error and its button,
  also after a progress event.
- `useAutoFix` reloads the queue on `auto_fix:error` too. The queue item type
  gets the four statuses the server writes.
- `IssueDetail` keys the button by project and issue.

Nothing is deleted: old specs, worktrees and branches stay.

Rejected: cleaning up after the failure (window, deletes); delegating with the
switch off (a paid agent nobody asked for); restoring the coder (#1114); a
page-only guard (a reload passes it); an in-memory set (one replica only);
refusing every `planning` entry (a dead run could never restart).

## Risks

- Changing `gitRepo` from one name to another counts as another repository, so
  the same issue number can be started again, also after a spelling fix.
- A GitHub project with Auto-Fix on and delegation off gets a refusal per new
  issue (at most 3 per poll); it shows on the issue's button and in the log.
- New GitLab and ADO issues cannot start from Auto-Fix; they could not before.
- A retried spec with no flag takes `delegateByDefault` and can assign Copilot.
- A `declined` issue has no restart in Auto-Fix.
- A hand-over that assigned nobody still reads `delegated`, later `declined`.
  `assign_to_user` returns without an error when the Copilot agent is not
  enabled on the repository (`assign_actors`) and when GitLab Duo refuses or
  fails the workflow call; `delegation_runner` does not check. Auto-Fix will not
  start that issue again, also after Copilot is enabled, and the page shows the
  done line. The planner comment is posted; assigning Copilot (or starting Duo)
  by hand on the issue finishes the hand-over without a second planner run.
  The tracker checks `delegated` entries only, so do it within 24 hours if
  Auto-Fix should follow the PR. Read from the code, not run. Follow-up to file:
  "Auto-Fix marks an issue delegated when no agent was assigned."
- A restart or a cancelled request during a delegation leaves `planning` and a
  spinner. `POST .../auto-fix/{issueNumber}/start` starts it again; if Copilot
  was already assigned, the planner is paid a second time.
- The guard reads the queue in `projects.json`, whose unlocked
  read-modify-write between replicas (older than this change) could drop an
  entry.
- The task-start route (`routes/execution.py`) does not read the queue and can
  delegate an already delegated spec again. Not changed here.

Border with #1958: it makes `start_task_execution` start one planner per task,
for every caller. This plan guards one Auto-Fix run per issue (comment and
assignment included) and edits neither `agent_service` nor `delegation_runner`.

PFactory has the same kind of fault (PFactory#607). Tracked there; its code was
not read for this plan.

## Done when

| Outcome | Proven by (`tests/test_auto_fix_without_delegation.py` unless named) | When |
|---|---|---|
| O1 no delegation writes nothing and says why | `..._writes_and_starts_nothing`, `..._can_refuse`, `..._spec_says_so`, `..._takes_the_issue_again`, `..._409_with_the_reason` | pre-merge |
| O2 old entry, text number included, is failed and retryable | `test_an_entry_left_building_is_failed_and_can_be_retried` | pre-merge |
| O3 any delegation failure is failed and announced; a failed import is announced | `test_any_delegation_failure_leaves_a_failed_entry`, `..._before_the_entry_reaches_the_button` | pre-merge |
| O4 one run per issue | `..._during_the_first_is_refused`, `..._is_not_started_again`, `..._can_be_started_again`, `..._does_not_pay_twice`, `..._replaces_the_entry`, `..._has_its_own_issue_7`, `..._lists_it_and_sends_no_event` | pre-merge |
| O5 the page follows the server | `IssueDetail.test.tsx` (8 cases) | pre-merge |

What a failed start leaves behind was confirmed by a probe (see the intent).

## Steps

1. `services/auto_fix_service.py` (`get_queue`, `start_auto_fix`,
   `_start_claimed`, `_import_issue`, `_same_issue`, `_upsert_queue_item`,
   `_run_round`) and `routes/auto_fix.py`
   (`start_auto_fix_one`): as in Design. Add
   `tests/test_auto_fix_without_delegation.py` → verify by that file (24 cases).
   Deps: none
   Traps: the error text reaches the browser, so no exception detail in it.
   Keep #1955's switch checks in `_run_round`. No `await` between the spec
   lookup and the claim.
   Skills: none
2. `tests/test_auto_fix_round_limit.py`: the fixture turns `delegateByDefault`
   on and stubs `run_delegation` to call the agent-service stub. The GitLab
   marker test reads `check_new_issues` instead of starts → verify by that file.
   Deps: 1
   Traps: keep the `get_agent_service` stub; a #1955 test replaces its method.
   Skills: none
3. `CHANGELOG.md` (Unreleased, Fixed) and the start route's `description` in
   `techdocs/specs/tfactory-web-api.openapi.json` → verify by `git diff`.
   Deps: 1
   Traps: the description equals the route docstring.
   Skills: none
4. `AutoFixButton.tsx`, `useAutoFix.ts`, `github-api.ts`, `IssueDetail.tsx`: as
   in Design. Add `IssueDetail.test.tsx`; `useAutoFix.test.ts` gets the
   `onAutoFixError` stub → verify by `npm run test`, `npm run typecheck`,
   `npm run lint`, `npm run build` in `apps/frontend-web`.
   Deps: 1
   Traps: none.
   Skills: none

## Tests

```
pytest tests/test_auto_fix_without_delegation.py tests/test_auto_fix_round_limit.py \
  tests/test_auto_fix_pull_on_poll.py tests/test_delegation_planner_failure.py \
  tests/test_delegation_v1_gaps.py
```

And in `apps/frontend-web`: `npm run test`, `npm run typecheck`, `npm run lint`,
`npm run build`.

Tried in the trial worktree: `test_auto_fix_without_delegation.py` 24 passed;
with `round_limit`, `pull_on_poll`, `string_identifier`, `project_clone_pod_token`,
`git_provider_base_url_guard`, `delegation_planner_failure` and
`delegation_v1_gaps` 104 passed; web-server `test_github_provider_token.py` 4
passed; frontend suite 599 passed; typecheck, lint (no errors) and build clean.
On the old code 21 of the 24 Python cases fail (the three that may start pass)
and all 8 cases in `IssueDetail.test.tsx` fail.

## Rollback

Revert the pull request. No field changes form. Empty
`.tfactory/auto_fix.<number>.lock` files stay and are harmless. A later queue
write saves an old `building` entry as `failed`; the old code reads that as a
failed entry.

## Deviations

## Evidence

- 1 red: `pytest tests/test_auto_fix_without_delegation.py` with the new test on dev's code → 21 failed, 3 passed
- 1: `pytest tests/test_auto_fix_without_delegation.py` → 24 passed
- 1: `pytest` on the tests/ files that name delegat or auto_fix → 201 passed
- 2: `pytest` on the tests/ files that name delegat or auto_fix → 201 passed
- 3: CHANGELOG.md
- 3: techdocs/specs/tfactory-web-api.openapi.json
- 4 red: `vitest run IssueDetail.test.tsx` with the new test on dev's code → 8 failed
- 4: `vitest run` → 599 passed; typecheck and build clean, lint 0 errors
- O1: `pytest tests/test_auto_fix_without_delegation.py` → 24 passed
- O2: `pytest tests/test_auto_fix_without_delegation.py` → 24 passed
- O3: `pytest tests/test_auto_fix_without_delegation.py` → 24 passed
- O4: `pytest tests/test_auto_fix_without_delegation.py` → 24 passed
- O5: `vitest run IssueDetail.test.tsx` → 8 passed

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] a paid delegation can start twice (retry, reload, second call) => fixed (apps/web-server/server/services/auto_fix_service.py: per-issue flock claim plus refusal of delegated/in_review/declined/completed, 409; apps/frontend-web/src/components/github-issues/components/AutoFixButton.tsx: a running retry shows progress; tests/test_auto_fix_without_delegation.py)
- agy-plan r1 F2 spinner stuck after a failed delegation and an issue switch => fixed (apps/frontend-web/src/components/github-issues/hooks/useAutoFix.ts reloads the queue on auto_fix:error; IssueDetail.test.tsx)
- agy-plan r1 F3 delegated issue shows Processing forever on revisit => fixed (apps/frontend-web/src/components/github-issues/components/AutoFixButton.tsx: handed-over statuses show the done line; apps/frontend-web/src/shared/types/github-api.ts)
- agy-plan r1 F4 plan must say the try wraps everything after the upsert, _provider_for included => fixed (plan/2026-12-25-1960-auto-fix-needs-delegation.md, Design; the tried code already did this)
- agy-plan r1 F5 dependencies [] against 'start after #1951/#1955', and Done when misses tests => fixed (plan/2026-12-25-1960-auto-fix-needs-delegation.md: Done when covers all cases, including the text issueNumber; dependencies stays [] as in the other plans, and the merge order is in the plan's opening text)
- agy-plan r2: 5 findings
- agy-plan r2 F1 failure before the queue entry leaves a spinner => fixed (apps/web-server/server/services/auto_fix_service.py)
- agy-plan r2 F2 gitRepo filled in later allows a second paid run => fixed (apps/web-server/server/services/auto_fix_service.py)
- agy-plan r2 F3 missing GitLab and concurrent-poll tests => fixed (tests/test_auto_fix_without_delegation.py)
- agy-plan r2 F4 a progress event during a retry brings back the Retry button => fixed (apps/frontend-web/src/components/github-issues/components/AutoFixButton.tsx)
- agy-plan r2 F5 silent no-assignment question open, follow-up not filed => deferred: #1966
- agy-diff r1: 1 finding
- agy-diff r1 F1 the GitLab case does not check that the start is refused => fixed (tests/test_auto_fix_without_delegation.py)

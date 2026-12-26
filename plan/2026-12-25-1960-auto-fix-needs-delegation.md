---
status: draft
issue: 1960
tiers:
  1: "standard - new refusal logic in the Auto-Fix service and route, with regression tests"
  2: "light - test fixture follows the delegated path"
  3: "light - changelog and one OpenAPI description"
  4: "light - one key on the Auto Fix button, with a vitest"
reviewers:
  - agy (plan)  # the refusal rule and what happens to old entries
  - agy (diff)  # provider other than the implementer
files:
  - plan/2026-12-25-1960-auto-fix-needs-delegation.md
  - apps/web-server/server/services/auto_fix_service.py
  - apps/web-server/server/routes/auto_fix.py
  - tests/test_auto_fix_without_delegation.py
  - tests/test_auto_fix_round_limit.py
  - techdocs/specs/tfactory-web-api.openapi.json
  - CHANGELOG.md
  - apps/frontend-web/src/components/github-issues/components/IssueDetail.tsx
  - apps/frontend-web/src/components/github-issues/components/IssueDetail.test.tsx
dependencies: []
---

# Plan: Auto-Fix refuses a start that has no delegation (#1960)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Why

The claim holds. An Auto-Fix start without delegation runs `run.py` without
`--stop-after-planning`. `run.py` first creates the worktree and branch, then
raises `BuildNotSupportedError` (`cli/build_commands.py`, #1114). By then
`start_auto_fix` has written the spec and a queue entry `building`. Nothing
updates that entry. The page shows work in progress with no retry button, and
the next poll counts the issue as imported.

Reproduced: a probe that calls `handle_build_command` in a temporary git
repository raised, and left `.tfactory/worktrees/tasks/001-gh1-x` and branch
`tfactory/001-gh1-x`.

A delegated start that fails for a reason other than the planner (for example
the Copilot assignment) has a similar end: the entry stays `planning`.

## Proposed outcome

- **O1.** A start without delegation writes and starts nothing, and says why
  (HTTP 409, `auto_fix:error` event, `errors` of `check-new`).
- **O2.** An entry left `building` is shown `failed`, and on GitHub can be
  retried.
- **O3.** A delegation that raises an error leaves the entry `failed` and tells
  the page.
- **O4.** After a successful start the page drops the old error.
- **O5.** What the button heard for one issue does not show on another.

## Design

`start_auto_fix` decides about delegation before it fetches or writes:

- Provider must be `github` or `gitlab`, and the spec's `enableDelegation`
  must be true. A spec that does not say (or no spec yet) takes the project's
  `delegateByDefault` (GitHub only). So a spec left by an old failed start can
  be retried after the switch is turned on. The wizard never writes `false`.
- Otherwise it sends `auto_fix:error` (the button ignores the HTTP answer and
  listens for this) and raises `NoDelegationError`. It is not a `ValueError`,
  which the route turns into 404.
- The non-delegated branch is removed: it could not succeed. With it go the
  `building` status, the `started` result and the `auto_fix:started` event
  (no listener in the frontend).
- `get_queue` reports a `building` entry as `failed`. Only the removed branch
  wrote that status. It has its own fixed text: that start did write a spec, so
  "Nothing was started" would be false. It names GitHub, because only there
  can a retry delegate.
- `get_queue` reads a digit-string `issueNumber` as a number. Polls before
  #1557 stored text, which the button and the upsert do not match.
- After a successful delegation `start_auto_fix` sends `auto_fix:complete`. The
  page reloads the queue on it; no server code sent it before. Without it a
  retried entry keeps the error and the Retry button, and a second click pays
  for the planner and Copilot again.
- The delegated branch marks the entry `failed` on any exception. The planner
  reason is kept; other errors get a fixed text, the detail goes to the log.
  It sends `auto_fix:error` with the same text, or the button spins until a
  reload.
- `IssueDetail` keys `AutoFixButton` by project and issue. The button keeps
  `completed`, `error` and `isStarting` in local state and React reused it for
  the next issue. That did not matter while the server never sent the two
  events.

Nothing is deleted: old specs, worktrees and branches stay.

A retried spec with no `enableDelegation` flag takes `delegateByDefault`, so
with the switch on the retry assigns Copilot. The setting's text speaks of new
tasks only; the CHANGELOG entry says this.

Rejected:

- Clean up after the failure: leaves a window, and needs deletes.
- Delegate even when the project has it off: assigns a paid agent nobody asked
  for.
- Restore the coder: #1114 removed it.
- Skip the poll round when delegation is off: per-spec flags decide, and the
  round also advances delegated tasks. New issues are refused at no cost.

Risks:

- A GitHub project with Auto-Fix on and delegation off now gets a refusal per
  new issue (at most 3 per poll) in place of a silent stuck entry. The poll
  itself shows nothing: the reason appears on the issue's Auto-Fix button, if it
  is open, and in the server log.
- New GitLab and ADO issues cannot start from Auto-Fix; they could not before
  either.
- An entry already stuck as `planning` (an earlier failure outside the planner)
  is not repaired, and its button only spins. It is not converted on read,
  because `planning` can be a live run. Manual way out: call
  `POST /api/projects/{projectId}/auto-fix/{issueNumber}/start`.
- A cancelled request or a server restart during a delegation still leaves
  `planning`: neither raises an `Exception`. Same way out.
- During a retry the page shows the old error until the delegation ends. A
  progress state is not in this plan.
- With the key, leaving an issue during its delegation and coming back shows
  the Auto Fix button again: the page's queue was not reloaded at the start.
  A second click would delegate twice. Before the key the spinner stayed, but
  on every issue. A real fix needs a start event or a queue reload; not in
  this plan.

PFactory has the same kind of fault (PFactory#607 is the same removed coder).
It is tracked there; this plan changes TFactory only. PFactory's code was not
read for this plan.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 no delegation writes nothing and says why | `tests/test_auto_fix_without_delegation.py`, first three tests and `test_a_spec_flag_or_provider_can_refuse` | pre-merge |
| O2 old entry is failed and retryable | `test_an_entry_left_building_is_failed_and_can_be_retried` | pre-merge |
| O4 page is told to reload | same test, last assert | pre-merge |
| O3 any delegation failure is failed and announced | `test_any_delegation_failure_leaves_a_failed_entry` | pre-merge |
| O5 button state stays with its issue | `IssueDetail.test.tsx` | pre-merge |

## Steps

Start after #1951 and #1955 are merged.

1. `services/auto_fix_service.py` (`get_queue`, `start_auto_fix`,
   `_run_round`) and `routes/auto_fix.py` (`start_auto_fix_one`): as in Design.
   Add `tests/test_auto_fix_without_delegation.py` → verify by that file
   (7 tests).
   Deps: none
   Traps: the error text reaches the browser, so no exception detail in it.
   Keep #1955's switch checks in `_run_round`.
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
4. `IssueDetail.tsx`: `key` on `<AutoFixButton>`. Add `IssueDetail.test.tsx`
   → verify by `npm run test` and `npm run typecheck` in `apps/frontend-web`.
   Deps: none
   Traps: none.
   Skills: none

## Tests

```
pytest tests/test_auto_fix_without_delegation.py tests/test_auto_fix_round_limit.py \
  tests/test_auto_fix_pull_on_poll.py tests/test_delegation_planner_failure.py \
  tests/test_delegation_v1_gaps.py
```

And in `apps/frontend-web`: `npm run test`, `npm run typecheck`.

Tried on a copy of #1951 plus this change: the five files above gave 47
passed, the frontend suite 593 passed, typecheck was clean, and both new vitest
cases fail without the key. On the old service and route the seven new Python
tests fail.

## Rollback

Revert the pull request. No field changes form. The next queue write after the
change saves an old `building` entry as `failed` with its text; the old code
reads that as a failed entry, so it stays retryable.

## Deviations

None yet.

## Evidence

## Review triage

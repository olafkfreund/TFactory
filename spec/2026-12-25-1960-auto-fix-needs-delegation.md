---
status: approved
issue: 1960
intent: intent/2026-12-25-1960-auto-fix-needs-delegation.md
---

# Spec: Auto-Fix refuses what it cannot do, and pays once per issue (#1960)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

Server, `services/auto_fix_service.py`:

- `start_auto_fix` first claims the issue: a non-blocking `flock` on
  `.tfactory/auto_fix.<number>.lock` in the project, held for the whole start.
  It is the #1948 round lock's method, so it also holds between replicas on one
  data volume, and the OS frees it if the process dies. A held claim raises
  `AlreadyStartedError` and sends no event: the running start sends its own.
- Under the claim, a queue entry of this issue and repository that is
  `delegated`, `in_review`, `declined` or `completed` raises the same error. It
  sends `auto_fix:complete`, so a page that still offers the button reloads.
  "Same repository" means equal `gitRepo` values, or either one blank (blank is
  auto-detected): filling the setting in later must not pay twice. The queue
  write matches the same way, so a retry replaces the old entry.
- `failed` may be started again. So may `planning` with a free claim: that run
  is dead.
- The route answers 409 to both refusals; a poll lists them under `errors`.
- Delegation is decided before anything is fetched or written. Provider must
  be `github` or `gitlab` and the spec's `enableDelegation` true. A spec that
  does not say (or no spec yet) takes `delegateByDefault` (GitHub only).
  Otherwise: `auto_fix:error` and `NoDelegationError` (409). It is not a
  `ValueError`, which the route turns into 404.
- The non-delegated branch is removed: it could not succeed. With it go the
  `building` status, the `started` result and the `auto_fix:started` event.
- `get_queue` reports a `building` entry as `failed` with its own text (that
  start did write a spec), and reads a digit-string `issueNumber` as a number.
- After a successful delegation it sends `auto_fix:complete`.
- A failure to import a new issue (provider, fetch, spec write) happens before
  there is an entry. It sends `auto_fix:error` with a fixed text and re-raises,
  so the button, which does not read the HTTP answer, stops spinning.
- Everything after the `planning` upsert, `_provider_for` included, is inside
  one `try`: any exception marks the entry `failed` and sends
  `auto_fix:error`. The planner reason is kept; other errors get a fixed text.

Page:

- `AutoFixButton`: `delegated`, `in_review`, `declined` and `completed` show
  the done line. While a retry runs, the old `failed` entry does not hide the
  progress state, also after a progress event, so there is nothing to click.
- `useAutoFix` reloads the queue on `auto_fix:error` too.
- `IssueDetail` keys the button by project and issue.

## Alternatives rejected

- Clean up after the failure: leaves a window, and needs deletes.
- Delegate even when the project has it off: assigns a paid agent nobody asked
  for.
- Restore the coder: #1114 removed it.
- Guard only in the page: a reload or a second tab passes it.
- An in-memory set of running issues: does not hold between replicas.
- Refuse any `planning` entry: a dead run could then never be started again.
- Check the assignment in `delegation_runner` and mark the entry `failed`: the
  providers return nothing, and Duo starts a workflow and assigns nobody, so
  re-reading the assignees cannot confirm it. A wrong "not assigned" would allow
  a second paid run. It changes the shared runner (see #1958). Left to the
  follow-up.

## Risks

- Changing `gitRepo` from one name to another counts as another repository, so
  an issue with the same number can be started again, also if the change only
  corrected the spelling. Its spec is reused (specs are found by number).
- A GitHub project with Auto-Fix on and delegation off gets a refusal per new
  issue (at most 3 per poll). The reason shows on the issue's button and in the
  log.
- New GitLab and Azure DevOps issues cannot start from Auto-Fix; they could not
  before.
- A retried spec with no flag takes `delegateByDefault`, so it can assign
  Copilot. The CHANGELOG says this.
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
  spinner. `POST .../auto-fix/{issueNumber}/start` starts it again. If Copilot
  was already assigned, that pays for the planner a second time.
- The guard reads the queue in `projects.json`. Its unlocked read-modify-write
  between replicas (older than this change) could drop an entry.
- Left as it was: the task-start route (`routes/execution.py`) does not read
  the Auto-Fix queue, so it can delegate an already delegated spec again.

## Border with #1958

#1958 guards `start_task_execution`: one planner per task for every caller. This
change guards `start_auto_fix`: one run per issue, the comment and the Copilot
assignment included. It edits neither `agent_service` nor
`delegation_runner`.

## Verification

`tests/test_auto_fix_without_delegation.py` and `IssueDetail.test.tsx`; each
new behaviour fails on the old code. Related tests, the frontend suite,
typecheck, lint and build.

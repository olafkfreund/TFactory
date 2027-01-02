---
status: approved
issue: 1981
intent: intent/2026-12-28-1981-wizard-delegate.md
---

# Spec: a ticked delegate box hands the task over or says why not (#1981)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

- `TaskMetadata` and `TaskMetadataUpdate` get `enableDelegation: bool | None`;
  create and update copy it to `task_metadata.json` like the other fields.
- A linked issue number is a positive int or a digit string; a bool, 0 or a
  negative number is no issue.
- Start refuses with 409 and writes nothing when the ticked task has no linked
  issue, or the provider is neither GitHub nor GitLab. These two texts say
  that TFactory writes no code itself (#1114) and name AIFactory.
- A ticked task with a `spec.md` is planned by the planner-only run of the
  hand-over when no review is required or the review is approved, so Approve
  then Start hands over.
- A ticked task never reaches spec creation (`run.py`). With `spec.md` and a
  required, unapproved review Start refuses and names
  `POST /api/tasks/{task_id}/approve-plan`, then Start. Without `spec.md` it
  refuses and says to create the task again. A simple task still gets its spec
  and plan made in place and is handed over.
- `POST /api/tasks` copies `requireReviewBeforeCoding` to `task_metadata.json`,
  which is all that spec creation reads.
- The page no longer saves `in_progress` before Start. It shows it at once; after
  a refusal it puts the card back, shows `detail` as a toast and reads the tasks
  back from the server, only while that task's project is still the selected
  one. A duplicate click changes nothing. The server already
  records `in_progress` on each successful start (local run, spec creation,
  hand-over). The old status write refreshed nothing else but a worktree-to-spec
  sync, which the run's monitor does itself.
- `run_delegation` holds, besides the task's claim, a claim named after the issue
  (same `flock` helper) from the check to the record, so two tasks on one issue
  cannot both pass. It refuses when another task holds the issue in a handed-over
  state, and after an accepted assignment updates the spec's queue record or adds
  one with the queue's own upsert.
- The end of a spec creation reads and writes only the folder named by its task
  id, never the newest one. It starts no second run for a ticked task: `run.py`
  has already run, so the task is recorded `completed` or `failed`, never parked
  in `backlog`.
- Approve-plan leaves a task to delegate in `backlog` without a local run. Recover
  with restart does the same and says "Press Start" in `autoRestartError`.

## Every caller of a local run

| Caller | With a ticked task |
|---|---|
| Start, `start_spec_creation` | never reached: handed over or refused |
| Start, `start_task_execution` | not reached: handed over or refused |
| Recover with restart | no run, reason returned |
| Approve-plan (`tasks_plan.py`) | no run, `backlog` |
| End of spec creation (`agent_service.py`) | no second run |
| Auto-continuation (`agent_service.py`) | continues a build already running; a tick made during it does not stop it |
| Planner-only run (`delegation_runner.py`) | wanted: it plans, it cannot build |
| `POST` spec creation route (`create_spec`) | makes a new task, which carries no tick |
| Model-fallback and rate-limit retries | rerun the command already running |
| MCP `start_task` / `recover_task` | call the routes above |
| Auto-Fix (`_start_claimed`) | only `run_delegation`; never a local build |

## Alternatives rejected

- A second list for Start hand-overs: the follower reads the queue.
- Writing the record before the assignment: a refused one would be followed.
- Hiding the box in the wizard: a different change, and the API would still run
  such a task locally.

## Risks

- The wizard has no way to link an issue, so every ticked wizard task is refused.
  That is what the issue asks for; linking an issue is not part of it.
- A ticked task without a `spec.md` is refused; every create route writes one.
- `POST /api/tasks` drops `githubIssueNumber`, so a ticked task made there is
  refused for want of an issue. Not changed here.
- In this fork `run.py` refuses every local build (`BuildNotSupportedError`), so
  "set `enableDelegation` false" in the two refusal texts leads to a run that
  fails. Not changed here.
- An unticked task with a required review that goes through spec creation ends
  `failed`, not `human_review` (`run.py` runs without `--auto-continue`). Older
  behaviour, not changed here.
- Auto-continuation does not look at the tick. It restarts only a run that
  exited 0 without `--stop-after-planning`, and such a run cannot build here.
- While the planner of a hand-over runs, the saved status is still the old one: a
  reload shows that until the server records `in_progress`.
- The issue claim holds between replicas on one data volume only. The loser gets
  the "already running or starting" 409.
- Start on a `done` card is now refused; the page's early write used to hide
  the `done`.

## Verification

`tests/test_wizard_delegate_1981.py` and
`apps/frontend-web/src/stores/__tests__/task-store.test.ts`.

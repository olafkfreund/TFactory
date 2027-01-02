---
status: approved
issue: 1948
author: olafkfreund
---

# Intent: Auto-Fix starts a limited number of runs per poll (#1948)

## Problem

TFactory's copy of Auto-Fix is in use. The GitHub Issues page (sidebar item
"Test Plans") has an "Auto-Fix New" switch. While it is on and the page is
open, the page sends `POST /api/projects/{id}/auto-fix/check-new` every 5
minutes, and again on Refresh. One poll imports and starts every listed issue
that has no spec yet, with no limit.

What a start does depends on the project:

- With delegation each start runs the planner on a model, posts to the issue
  and assigns the provider's coding agent. This costs money. For issues the
  poll imports, that happens on GitHub only, with the project setting
  `delegateByDefault`. GitLab delegates only for a task that already has
  `enableDelegation`, which the poll never starts.
- Without delegation the start launches `run.py` without
  `--stop-after-planning`. It makes a worktree and exits with "TFactory
  verifies; it does not implement" (#1114), before any model call. It costs
  no money, but leaves a spec and a `building` queue entry per issue.

Two more faults pay twice on the delegation path:

- Two overlapping polls list the same issue as new and each start it. A
  delegated poll waits for the planner, so overlap is likely.
- The page sends `/auto-fix/{N}/start` again for every issue `check-new`
  returned. That runs the planner and the assignment a second time.

## Proposed outcome

- **O1.** One poll of a project starts at most 3 new issues by default, oldest
  first; the operator can change the number.
- **O2.** The others wait, start in later polls, and the log and the
  `check-new` answer say how many wait.
- **O3.** Overlapping polls of one project start no issue twice.
- **O4.** The page sends no second start for an issue `check-new` started.

## Affected users and systems

TFactory portal users with Auto-Fix on; operators who pay for model runs and
coding-agent requests.

## Constraints

No new dependency, service or table. The single-issue start button keeps
working.

## Open questions

None. Settled by the manager on the owner's pre-approval of 2026-12-23: take
the AIFactory#2538 design; leave the failing non-delegated start as it is (a
separate follow-up).

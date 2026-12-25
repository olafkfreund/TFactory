---
status: approved
issue: 1948
intent: intent/2026-12-25-1948-auto-fix-start-limit.md
---

# Spec: Auto-Fix starts a limited number of runs per poll (#1948)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

In `apps/web-server/server/services/auto_fix_service.py`:

- `check_new_and_start_all` takes `fcntl.flock(LOCK_EX | LOCK_NB)` on
  `<project>/.tfactory/auto_fix.lock` for the whole round. A held lock returns
  an empty answer with `busy: true`. Any other lock error fails the request,
  so no unlocked round runs.
- The round sorts new issues by number (as an integer; `IssueData.number` is a
  string) and starts the first `AUTO_FIX_MAX_STARTS_PER_ROUND` (`config.py`,
  default 3, `ge=0`, 0 starts none). Attempts count, not successes. The answer
  gains `waiting`; one log line gives it. Waiting issues get no spec.
- `check_new_issues` returns each number once (offset paging can repeat one).
- The list window stays at the newest 100 open issues, so no issue starts that
  would not start today.
- A missed import is a paid second start, and oldest first puts such issues
  first. So the `gh`/`mr`/`wi` marker counts only at the start of the spec name,
  and `requirements.json` `metadata.githubIssueNumber` and `githubIssue.number`
  also count.

In the page (`useAutoFix.ts`) the timer and Refresh call `check-new` only.

## Alternatives rejected

- Remove the service: it is reachable and the delegation path works.
- Limit only delegated starts: two rules for one poll, and the other starts
  still write specs and worktrees for every issue at once.
- Rely on `APP_MAX_CONCURRENT_TASKS`: it delays runs, it does not stop them.
- An `asyncio.Lock`: it does not cover replicas on one data volume.
- A server-side guard on the single-start route: a larger change; follow-up.
- Read 1000 issues, as AIFactory#2538 does: backlog that never started would
  start now. TFactory's non-delegated start always fails, so each would leave a
  spec, a queue entry and a worktree. A separate change if wanted.
- Fix the non-delegated start: a different fault (#1114 follow-up).

## Risks

- A waiting issue drops out of view once 100 newer open issues exist (only ones
  matching the labels count where the provider filters on its side; the `gh`
  CLI path filters after listing). It is then not auto-started; the button
  still starts it.
- If the oldest 3 keep failing before a spec is written, nothing newer starts.
- Polls that do not overlap each get the limit. The single-issue start route
  does not take the lock.
- An old open tab still sends the second start until reloaded.
- Any repository's number in `requirements.json` counts, so a doubtful issue
  is not auto-started; the button still starts it.

## Verification

- O1, O2: `tests/test_auto_fix_round_limit.py` (order, limit, 0, waiting,
  log, delegated path, a failed start keeps its slot, a broken lock fails).
- O3: the overlapping-polls test in the same file.
- O4: `useAutoFix.test.ts`.

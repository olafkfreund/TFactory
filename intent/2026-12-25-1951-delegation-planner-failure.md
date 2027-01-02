---
status: approved
issue: 1951
author: olafkfreund
---

# Intent: Delegation stops when the planner fails (#1951)

## Problem

Delegation runs the planner, posts the plan on the issue and assigns the coding
agent. It never checks whether the planner made a plan. After a crash, a
timeout, a failed model session or an empty plan the comment is still posted
and the agent is still assigned. The agent then works without a plan, and that
costs money.

A second fault hides in the good case. The planner writes its plan in a
worktree. The runner reads the spec folder as soon as the process exits, before
the process monitor has copied the plan back. The comment says "Plan structure
unavailable".

## Proposed outcome

- **O1.** A planner that cannot be started, exits non-zero, times out, fails its session or returns
  an empty plan leads to no comment and no assignment.
- **O2.** The task says why, and the delegation can be tried again.
- **O3.** A successful planner's plan is in the posted comment.

## Affected users and systems

TFactory portal users with delegation on (GitHub Copilot, GitLab Duo): the
Auto-Fix routes and the task Start route. AIFactory has its own copy of the
runner with the same fault; it is not changed here.

## Constraints

- No new setting, dependency or service.
- #1948 changes `auto_fix_service.py`. Keep the edit there small.

## Open questions

None. Settled by the manager's pre-approval of 2026-12-23; see the spec.

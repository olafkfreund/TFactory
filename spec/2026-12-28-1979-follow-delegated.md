---
status: approved
issue: 1979
intent: intent/2026-12-28-1979-follow-delegated.md
---

# Spec: delegated tasks are followed with no page open (#1979)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

- `delegation_tracker.follow_delegated_once` runs `scan_delegated_tasks` for each
  project with a `delegated` queue item, under the project's round lock.
- The round lock is the `flock` on `.tfactory/auto_fix.lock` that the page's
  round already takes, now as `auto_fix_service.round_lock`. It keeps replicas on
  one data volume, and the follower and the page, apart. A held lock is skipped.
- Each transition still goes through `_advance`: the hand-over claim, and the
  item must be unchanged since it was read. `task:status` events are sent after
  all writes. Nothing on the server listens to them, so no run starts.
- `delegation_tracker.follow_loop` runs a round every
  `APP_DELEGATION_FOLLOW_INTERVAL_MINUTES` (default 5, `0` off). It is one of the
  lifespan's `instance_tasks`, cancelled when the server stops.
- The provider is built in a thread, since it may run git.

### What counts as delivered

- Pull requests of every state are read. An open or merged one is delivered
  work. One closed without merging is also an answer: the item goes to
  `in_review` with its link. An open or merged match wins over a closed one.
- The author is compared without the `app/` prefix, and `github-copilot` is
  added, so `app/copilot-swe-agent`, `app/github-copilot` and `Copilot` count.
- `#N` must not be followed by a digit.
- A pull request created more than 60 minutes before `delegatedAt` does not
  count. The hour covers the stamp being set after the assignment, and a task
  handed over again after Recover.
- The list is narrowed with `since` (the oldest `delegatedAt` less that hour);
  only the REST provider honours it. A list of 200 is cut off, and then nothing
  is declined, unless it holds a pull request last updated before
  `since`.
- A provider error leaves every item of the project as it is.
- The REST and `gh` providers come from the Factory hub: bodies are asked for,
  and a project with its own token can list pull requests.

## Alternatives rejected

- Remove the page's call: "Poll now" would no longer check.
- A lock of its own: a second lock for the same queue, which the page's round
  would need too.
- An external scheduler: more deployment for one small loop.

## Risks

- While the server checks a project, a page poll of it answers `busy`.
- On the first check, a hand-over older than 24 hours with no pull request is
  `declined`.
- `gh` and GitLab ignore `since`: with 200 or more pull requests newer than the
  oldest hand-over, nothing in that project is declined.
- The GitLab provider drops a merge request whose details fail to load and only
  logs it. The tracker notes such a failure and declines nothing in that check.
  It also loads the details of up to 200 merge requests on each check.
- The project store is one file written whole. The round lock is per project, so
  replicas writing different projects at once can lose a write, as page rounds
  can today. The `delegation.json` marker still refuses a second hand-over.
- A Copilot pull request more than an hour older than a new hand-over does not
  count, also when it is still open.
- A task handed over with Start and never queued by Auto-Fix has no queue item
  and is not followed, as before.

## Verification

`tests/test_delegation_follow_1979.py`, with the real queue, lock, claim and
lifespan; the provider and event delivery are stand-ins. The error cases use the
real REST and `gh` providers with a stand-in transport and client.

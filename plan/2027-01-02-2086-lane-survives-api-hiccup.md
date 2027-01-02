---
status: approved
issue: 2086
tiers:
  1: "standard, retry around existing calls with regression tests"
files:
  - apps/backend/tools/runners/kube_sandbox.py
  - tests/test_kube_sandbox.py
  - plan/2027-01-02-2086-lane-survives-api-hiccup.md
  - CHANGELOG.md
dependencies: []
reviewers:
  - codex   # diff review, default of agent-team mode
---

# A test lane survives a short outage of the cluster's API server

## Why
A lane Job makes one attempt at each call to the API server. One `500 database is locked` ended the stability check of a
passing test as an error.

## Proposed outcome
- **O1.** A lane whose create, read, list or log call fails for a short time gives the same result as without the failure.
- **O2.** An outage that lasts, or a refusal (4xx), is still reported, as now.

## Design
One helper in `kube_sandbox.py` runs a call and tries again on a server error, `429` or a lost connection, for about half
a minute. A create that is repeated and finds the Job already there (`409`) has succeeded: the name is random and its own.
The delete at the end stays one attempt; the Job's time-to-live removes it anyway.

Rejected: a retry in the evaluator around the whole lane (runs the test again, for every caller separately); the client
library's own retry (would report the repeated create as a conflict).

Risk: a lane takes up to half a minute longer per failing call before it reports an outage.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 a short outage changes nothing | new tests, each call failing twice | pre-merge |
| O2 lasting outage and refusals reported | new tests | pre-merge |

## Steps
1. Tests (red), then the helper and its use for create, read, list and log. Check: `tests/test_kube_sandbox.py`, the suite.
   Deps: none

## Tests
`tests/test_kube_sandbox.py`, then the whole suite.

## Rollback
Revert the commit.

## Deviations

## Evidence

- 1 red: `pytest tests/test_kube_sandbox.py` → 13 failed, 45 passed, 1 skipped
- 1: `pytest tests/test_kube_sandbox.py` → 59 passed, 1 skipped

## Review triage

- codex r1: 6 findings
- codex r1 F1 [blocker] retries are not bounded by the lane's time => rejected: a lasting outage ends the lane after half a minute, the risk this plan states; no caller has a shorter clock
- codex r1 F2 a repeated create could run a lane twice when its Job is already collected => rejected: needs a time-to-live under 30 s, and a second run gives the same result
- codex r1 F3 a 409 does not prove the Job is ours => rejected: needs a clash of 40 random bits at the moment of an outage
- codex r1 F4 certificate and address errors are retried => fixed (apps/backend/tools/runners/kube_sandbox.py)
- codex r1 F5 a 502 with a non-UTF-8 page is not retried => rejected: the API server answers in JSON; the lane then fails as before
- codex r1 F6 the lasting-outage test does not count the tries => fixed (tests/test_kube_sandbox.py)
- After the review of AIFactory#2677 (the same code): local file errors are not retried, and the tests check the real waits.

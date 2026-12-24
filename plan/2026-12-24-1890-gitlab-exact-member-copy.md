---
status: approved
issue: 1890
tiers:
  1: "standard: a byte copy of hub code that was designed, reviewed and tested as heavy work in Factory#4056; over 40 lines, the drift gate checks it"
  2: "light: one documentation line"
reviewers:
  - agy (plan)   # is a copy enough, or does this repo use the old behaviour somewhere
  - agy (diff)   # the callers in this repo
files:
  - plan/2026-12-24-1890-gitlab-exact-member-copy.md
  - apps/backend/runners/github/providers/gitlab_provider.py
  - .github/workflows/factory-github-drift.yml
  - CHANGELOG.md
dependencies: []
---

# Plan: take over the exact GitLab member check from the hub

## Why

`check_permissions` in this repo's copy of the GitLab provider asks GitLab for
members that match a search text and trusts the first hit. That hit can be
another person with a similar name. The hub fixed this in Factory#4056: it looks
up the exact user name, then that user's membership by id, and answers `none`
for anything unclear, inactive or expired.

## Proposed outcome

- **O1.** The copy is byte-identical to the hub's file at the pinned commit.
- **O2.** The existing provider tests of this repo pass with it.

## Design

Copy the hub file at `2b8c9b8446f5bedc74081f08b4c3bd145d8891ac` and move
`HUB_SHA` to that commit. No line is written here by hand: the drift gate
refuses a changed copy. The behaviour is tested in the hub
(`tests/test_gitlab_check_permissions.py`), so no test is
copied.

Rejected: a local fix. The drift gate would fail, and four repos would differ.

Between the old and the new pin only this file changed in
`shared/factory-github`. The new pin is on hub `main`, as the gate demands.
The changelog line is the one addition to what the issue names: users notice
this fix.

Risk: a GitLab token that may not read `/api/v4/users` now gets `none` where it
got a role before. That is the safe side; the log says "GitLab user lookup".

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 The copy is byte-identical to the hub's file | `python3 check_factory_github_drift.py --canonical <hub tree> --service apps/backend/runners/github`, the drift gate | pre-merge |
| O2 The provider tests pass | `pytest tests/test_git_provider_base_url_guard.py tests/test_ratchet_vendored_skip.py` (a regression check) | pre-merge |

## Steps

1. `apps/backend/runners/github/providers/gitlab_provider.py`: replace with the
   hub's file. `.github/workflows/factory-github-drift.yml`: `HUB_SHA` to
   `2b8c9b8446f5bedc74081f08b4c3bd145d8891ac`. Check: the drift checker.
   Deps: none
   Traps: never edit the copy; fix the hub first.
   Skills: none
2. `CHANGELOG.md`: one line under the unreleased fixes.
   Deps: 1
   Traps: none
   Skills: none

## Post-merge

1. Nothing beyond the next normal release.

## Tests

The hub's drift checker, and `pytest tests/test_git_provider_base_url_guard.py tests/test_ratchet_vendored_skip.py`. 

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

- 1: 873d05963f
- 1: `python3 check_factory_github_drift.py --canonical <hub tree> --service apps/backend/runners/github` → OK: apps/backend/runners/github matches the canonical layer at hub commit 2b8c9b8446f5bedc74081f08b4c3bd145d8891ac
- 2: CHANGELOG.md
- O1: `python3 check_factory_github_drift.py --canonical <hub tree> --service apps/backend/runners/github` → OK: apps/backend/runners/github matches the canonical layer at hub commit 2b8c9b8446f5bedc74081f08b4c3bd145d8891ac
- O2: `pytest tests/test_git_provider_base_url_guard.py tests/test_ratchet_vendored_skip.py` → 17 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 medium plan/2026-12-24-1890-gitlab-exact-member-copy.md:53,68: O2's verification step ("the tests that name GitLab or the providers") is not a concrete command or file li => fixed (14535800cf)
- agy-plan r1 F2 medium plan/2026-12-24-1890-gitlab-exact-member-copy.md:14,60-63: Step 2 edits CHANGELOG.md ("one line under the unreleased fixes"), which conflicts with issue #1890's ex => fixed (14535800cf)
- agy-plan r1 F3 low plan/2026-12-24-1890-gitlab-exact-member-copy.md:52,57-59: O1 / Step 1 cites `check_factory_github_drift.py` without specifying the runnable command (or noting that ` => fixed (14535800cf)
- agy-diff r1: 2 findings
- agy-diff r1 F1 low tests/test_git_provider_base_url_guard.py:1-312, tests/test_ratchet_vendored_skip.py:1-30: Neither test file cited in the plan's O2 check exercises `GitLabProvider.ch => rejected: O2 is a regression check by design; the behaviour is tested in the hub
- agy-diff r1 F2 info plan/2026-12-24-1890-gitlab-exact-member-copy.md:90,93: The pasted drift-checker output in `## Evidence` is truncated at "matches the canonical factor". (cause: buil => fixed (bdbbdd2d0d)

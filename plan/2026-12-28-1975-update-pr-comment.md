---
status: approved
issue: 1975
tiers:
  1: "standard - local new logic on a write path, with a regression check"
  2: "light - documentation"
reviewers:
  - agy (plan)   # the plan's choice of how to find the own comment
  - agy (diff)   # the implementer's blind spots
files:
  - plan/2026-12-28-1975-update-pr-comment.md
  - apps/backend/tools/pr_comment.py
  - tests/test_pr_comment.py
  - CHANGELOG.md
  - skills/testing/triage-and-handback.md
  - techdocs/architecture/pipeline.md
dependencies: []
---

# Plan: update the earlier GitHub PR comment (#1975)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Why

With `TFACTORY_TRIAGER_PR_COMMENT` on, `post_pr_comment` only ever runs
`gh pr comment`, so every verification of one pull request adds another comment.
Both callers reach it: the Triager (`_run_pr_side_effect`) and the attach route
(`routes/specs.py`). Neither looks for an earlier comment.

## Proposed outcome

- **O1.** A later run rewrites the comment an earlier run added.
- **O2.** Only a comment written by this service is changed; when that cannot be determined, a new one is added.
- **O3.** A write that fails is not followed by another write.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

The fix is inside `post_pr_comment`, so both callers get it unchanged.

- The body starts with the hidden `MARKER` of `tools/mr_comment.py`.
- `gh pr view <n> [-R repo] --json comments` lists the comments. The one to
  change is the first whose body starts with the marker and whose
  `viewerDidAuthor` is true.
- It is rewritten with `gh api -X PATCH .../issues/comments/<id> -F body=@-`,
  with host, repository and id taken from the comment's own URL.
- No match, a failed or unreadable list: `gh pr comment`, as before.
- A failed PATCH is reported; nothing else is written.

Rejected: comparing with the login from `gh api user`, which an app installation
token (a workflow's `GITHUB_TOKEN`) may not call. Rejected: `gh pr comment
--edit-last`, which would rewrite any last comment of the same account.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 the earlier comment is rewritten | `test_second_run_rewrites_the_own_comment` | pre-merge |
| O2 only an own comment is changed | `test_adds_a_comment_when_no_own_one_is_certain` | pre-merge |
| O3 one write per run | `test_failed_edit_is_not_followed_by_another_write` | pre-merge |

## Steps

1. `tests/test_pr_comment.py`, then `apps/backend/tools/pr_comment.py` → verify by
   the new tests failing before and passing after.
   Deps: none
   Traps: `-f body=@-` would post the text `@-`, only `-F` reads stdin; dry-run
   must not call `gh`.
   Skills: none
2. `CHANGELOG.md` and the two guides that name `gh pr comment` for this step
   → verify by reading the diff.
   Deps: 1
   Traps: none
   Skills: none

## Tests

`pytest tests/test_pr_comment.py` and every test file that names `pr_comment`.

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_pr_comment.py` with the new tests on dev's code → 18 failed, 10 passed
- 1: `pytest tests/test_pr_comment.py` → 28 passed
- 1: `pytest` on the tests/ files that name pr_comment or triager → 1649 passed
- 2: CHANGELOG.md
- 2: skills/testing/triage-and-handback.md
- 2: techdocs/architecture/pipeline.md
- O1: `pytest tests/test_pr_comment.py` → 28 passed
- O2: `pytest tests/test_pr_comment.py` → 28 passed
- O3: `pytest tests/test_pr_comment.py` → 28 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 A comment address without host, owner or repository led to a broken call => fixed (apps/backend/tools/pr_comment.py)
- agy-plan r1 F2 Whether an app token counts as the author is not tried => rejected: the worst case is a new comment, as before
- agy-plan r1 F3 The error text named the wrong command => fixed (apps/backend/tools/pr_comment.py)
- agy-diff r1: 1 finding
- agy-diff r1 F1 The failed-edit test did not name the call that failed => fixed (tests/test_pr_comment.py)

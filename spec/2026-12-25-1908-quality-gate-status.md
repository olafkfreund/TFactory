---
status: approved
issue: 1908
intent: intent/2026-12-25-1908-quality-gate-status.md
---

# Spec: the quality-gate commit status is published

## Design

1. **Commit name** (`agents/triager.py`, `_run_pr_status_side_effect`). Read
   `source_sha` only. It is in the ingest record (#1825), and the hand-back
   rerun moves it with the worktree (`agents/handback/rerun.py`). Empty or
   missing means skip. `run_triager` also reads the checkout's HEAD before the
   write-back; unless it is `source_sha`, nothing is posted. A write-back leaves
   the worktree on the branch tip, so a later triage would otherwise post on a
   commit it did not test. The Planner already applies the same rule
   (`_checkout_drift`).
2. **Repository**. Only `source_identity.event_repo` (a GitHub `owner/name` from
   the recorded checkout origin). No origin means skip. A `repo_slug` or `repo`
   that names another repository (case ignored) also skips: the status belongs
   to the repository that was checked out. A `provider`
   other than GitHub skips: `gh` could reach a same-named GitHub repository.
3. **Policy for spec ingest** (`task_control.py`, new
   `_snapshot_quality_gate`). After the checkout: ask origin for its default
   branch (`_default_branch`), fetch it, read `.tfactory.yml` from
   a ref of its own per spec, validate with `load_tfactory_yml_text`, and
   write only the `quality_gate` block to `context/quality_gate.json`. A
   failure adds a warning and never fails the ingest.
   `_load_quality_gate_policy` reads this file first, then `tfactory_yml.json`,
   so a file later written under that name cannot replace it.
4. **Written-back head**. The caller passes `git_write.commit_sha` (empty in
   dry-run, on failure and when skipped). If it differs from `source_sha`, post
   a second status on it: `pending` when the gate passed, `failure` when not,
   both starting "Not verified" and naming the verified commit. The write-back
   commits on the branch tip, so that head can also hold commits pushed during
   the run. It is recorded as
   `pr_status.written_head`.

Verify Job: `TFACTORY_PR_STATUS`, `TFACTORY_TRIAGER_GIT_WRITE` and
`GITHUB_TOKEN` are already forwarded, the ingest record travels as
`TFACTORY_SOURCE_IDENTITY`, and `context/` is packed with the workspace. So no
dispatch change.

Older workspaces: no `quality_gate.json` means the gate stays off for spec
ingest, as today. Handover workspaces with the gate on and a `source_sha` start
posting. One without `source_sha` or without an identity record skips.
`sha_at_handover` is not a fallback: the record does not protect it and a
hand-back rerun does not move it.

## Alternatives rejected

- Ingest writes `sha` too: a third name for one value, and no help to existing
  workspaces.
- Spec ingest writes `tfactory_yml.json`: the Evaluator, the services gate and
  the evidence layout read that file, so behaviour would change with the gate
  off.
- Read the policy from the commit under test: its author could set
  `min_accepted: 0`.
- Copy `success` to the written-back head when its parent is the verified
  commit and it adds only tests: that head was not verified.
- Post nothing on that head: GitHub shows "Expected" with no reason.

## Risks

- A required check plus test write-back cannot go green by itself, and
  verifying the written head again is not shown to converge. Documented.
- A run stopped between the push and the status leaves the new head with no
  status. It fails closed. Documented.
- When spec ingest saved no policy, a `tfactory_yml.json` written into the
  workspace later would be read. Spec ingest never writes one.
- Each spec ingest of a git project now makes one `ls-remote` and one fetch of
  the default branch, also with the gate unused. A failure shows as an ingest
  warning.
- The PFactory path records no commit, so it still posts nothing. Unchanged.

## Verification

In `tests/test_triager_pr_status_ingest.py`, with real ingest writers, a local
origin and a faked `gh`:

- O1: `test_spec_ingest_posts_on_the_verified_commit`
- O2: `test_handover_posts_on_the_handed_over_commit`
- O3: `test_write_back_head_never_gets_success`
- O4: `test_no_policy_on_the_default_branch_posts_nothing`,
  `test_gitlab_work_is_never_posted_to_github`,
  `test_a_repository_the_caller_only_named_gets_nothing`
- Rerun and moved branch:
  `test_a_branch_that_moved_is_not_claimed_and_a_rerun_posts_nothing`
- O5: diff review of `guides/pr-gate.md`

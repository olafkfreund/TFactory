---
status: approved
issue: 1908
spec: spec/2026-12-25-1908-quality-gate-status.md
tiers:
  1: "heavy - security: a wrong success status lets unverified code pass a merge check"
  2: "light - documentation"
reviewers:
  - agy (plan)  # independent check of the policy source and the status states
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1908-quality-gate-status.md
  - spec/2026-12-25-1908-quality-gate-status.md
  - plan/2026-12-25-1908-quality-gate-status.md
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/backend/agents/triager.py
  - tests/test_triager_pr_status_ingest.py
  - tests/test_triager_pr_status.py
  - guides/pr-gate.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the quality-gate commit status is published (#1908)

The Triager reads `sha`, which no ingest writes (they write `source_sha`).
Spec ingest keeps no gate policy. A test write-back moves the PR head.

Rules, Decided by the manager on the owner's pre-approval of 2026-12-23:

- `success` only ever goes to `source_sha`, and only when the checkout's HEAD
  before the write-back is `source_sha`; otherwise nothing is posted.
- The status goes only to the checked-out GitHub repository (recorded origin).
  No origin, or a `repo_slug`/`repo` naming another one: nothing is posted.
- A written-back head gets `pending` or `failure`, never `success`.
- Spec ingest takes the policy from origin's default branch, not from the
  commit under test, into `context/quality_gate.json` (not
  `tfactory_yml.json`, which other stages read).
- No fallback to `sha` or `sha_at_handover`.
- Non-GitHub `provider`: post nothing.
- No new setting; `agents/verify_dispatch.py` is not touched (#1909).

## Done when

| Outcome | Proven by (`tests/test_triager_pr_status_ingest.py`) | When |
|---|---|---|
| O1 spec ingest posts on the verified commit | `test_spec_ingest_posts_on_the_verified_commit` | pre-merge |
| O2 handover posts on the handed-over commit | `test_handover_posts_on_the_handed_over_commit` | pre-merge |
| O3 a written-back head never gets success; a rerun posts nothing | `test_write_back_head_never_gets_success`, `test_a_branch_that_moved_is_not_claimed_and_a_rerun_posts_nothing` | pre-merge |
| O4 no policy or GitLab: nothing posted | `test_no_policy_on_the_default_branch_posts_nothing`, `test_gitlab_work_is_never_posted_to_github`, `test_a_repository_the_caller_only_named_gets_nothing` | pre-merge |
| O5 the guide is true | diff review of `guides/pr-gate.md` | pre-merge |

## Steps

1. Code and tests.
   - `apps/backend/agents/tools_pkg/tools/task_control.py`:
     - New `_snapshot_quality_gate(base_clone, context_dir, *, git_env) -> str | None`
       before `_correlation_from_contract`. `_default_branch`; then
       `git fetch --no-tags --no-write-fetch-head --refmap= origin +refs/heads/<name>:refs/tfactory/gate/<spec_id>`
       (one ref per spec, deleted afterwards, so two ingests of a project do not
       fight over one ref); then `git ls-tree` (no `.tfactory.yml`: return None)
       and `git cat-file blob <ref>:.tfactory.yml`;
       `load_tfactory_yml_text(...).quality_gate`; write
       `{"quality_gate": ...}` to `quality_gate.json`. Same `GIT_*` stripping as
       `_default_branch`, plus `git_env`. Every failure returns a warning string.
     - `create_spec_ingest_workspace`: after `source.json` is written, when the
       checkout did not fail and `base_clone/.git` exists, call it and append
       any warning to `warnings`.
   - `apps/backend/agents/triager.py`:
     - `_load_quality_gate_policy`: read `context/quality_gate.json` first, else
       `tfactory_yml.json`.
     - `_run_pr_status_side_effect(..., *, tree_sha: str, written_sha: str = "")`:
       skip a non-GitHub `provider`; `sha = source_sha`; repo is
       `source_identity.event_repo` only; skip when `project_of(repo_slug or
       repo)` names another one; skip when `tree_sha != sha`. When `written_sha`
       is set and differs from `sha`, post `pending` (passed) or `failure` on it, described
       "Not verified. ..." with `sha[:7]`; record `written_head`. Import
       `replace` from `dataclasses`, `project_of` from `repo_ref`, `_git_head`
       from `agents.handback.rerun`.
     - `run_triager`: read `tree_sha = _git_head(project_dir)` before
       `_run_git_side_effect` and pass it; pass
       `written_sha=git_result_summary.get("commit_sha") or ""`.
   - New `tests/test_triager_pr_status_ingest.py`; in
     `tests/test_triager_pr_status.py` the injected `sha` becomes `source_sha`,
     the injected repo becomes `origin`, and calls pass `tree_sha`.
   - Check, from the repo root with a temporary `HOME`:
     `pytest tests/test_triager*.py tests/test_pr_status.py tests/test_quality_gate.py tests/test_snapshotter.py tests/test_spec_ingest_workspace.py tests/test_specs_ingest_clone.py tests/test_specs_ingest_ensure_clone.py tests/test_handover_worktree.py tests/test_source_identity.py tests/test_verify_workspace.py tests/test_verify_branch_ingest.py tests/test_stop_during_ingest.py tests/test_task_lock.py tests/test_mcp_task_control.py tests/test_reason_provenance.py tests/test_mcp_cluster_mode.py tests/test_mcp_stdio_spec_tasks.py`;
     `pytest apps/web-server/tests/test_specs_route.py apps/web-server/tests/test_project_rename_aliases.py`;
     `ruff check` and `ruff format --check` on the four Python files.
2. Documentation. Deps: 1.
   - `guides/pr-gate.md`: the status goes to the verified commit; where each
     path reads the policy; the checked-out-repository rule; the write-back table and what it means for a
     required check; Job forwarding; GitLab; `written_head`.
   - `CHANGELOG.md`, Unreleased, Fixed: one bullet (#1908).

## Rollback

Revert the commit. `quality_gate.json` files left in workspaces are ignored.
Statuses already posted stay on GitHub.

## Deviations

- Step 1: the checks before a status is posted are a function of their own
  (`_pr_status_target`), and `_run_pr_status_side_effect` takes the findings
  folder from `spec_dir`, because the lint ratchet limits arguments and return
  points.

## Evidence

- 1 red: `pytest tests/test_triager_pr_status_ingest.py` on dev's code → 9 failed, 2 passed (no policy and GitLab: nothing is posted there today either)
- 1: `pytest tests/test_triager_pr_status_ingest.py tests/test_triager_pr_status.py` → 23 passed
- 1: `pytest` on the 80 test files that name the triager, ingest, handover, status or gate code → 2161 passed, 1 skipped
- 1: a fetch into the shared tracking ref while another process holds its lock → test_ingests_of_one_project_do_not_fight_over_the_policy fails
- 1: 2088864b
- 1: 6975609d
- 1: `pytest tests/test_triager*.py tests/test_reason_provenance.py` after the split → 147 passed
- 2: guides/pr-gate.md
- 2: CHANGELOG.md
- O1: `pytest tests/test_triager_pr_status_ingest.py` → 14 passed, with test_spec_ingest_posts_on_the_verified_commit
- O2: `pytest tests/test_triager_pr_status_ingest.py` → 14 passed, with test_handover_posts_on_the_handed_over_commit
- O3: `pytest tests/test_triager_pr_status_ingest.py` → 14 passed, with test_write_back_head_never_gets_success
- O4: `pytest tests/test_triager_pr_status_ingest.py` → 14 passed, with test_no_policy_on_the_default_branch_posts_nothing
- O5: guides/pr-gate.md

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 concurrent ingests race on the shared tracking ref => fixed (apps/backend/agents/tools_pkg/tools/task_control.py)
- agy-plan r1 F2 no test puts a conflicting policy on the branch under test => rejected: the test origin always puts a looser policy with the gate on, on the branch under test, in every ingest test
- agy-plan r1 F3 empty file, None policy and a missing file against a git failure => fixed (tests/test_triager_pr_status_ingest.py)
- agy-plan r1 F4 the written head guard needs a non-empty commit => fixed (plan/2026-12-25-1908-quality-gate-status.md)
- agy-plan r1 F5 the handover path still reads the project root's working copy => rejected: existing behaviour, unchanged here (Rules in the plan and Risks in the spec name only spec ingest)
- agy-diff r1: 2 findings
- agy-diff r1 F1 a literal line-break mark in the guide => fixed (guides/pr-gate.md)
- agy-diff r1 F2 an empty policy file warns, and a git failure had no test => fixed (tests/test_triager_pr_status_ingest.py)

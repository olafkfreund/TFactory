---
status: approved
issue: 1913
spec: spec/2026-12-25-1913-portal-test-merge.md
tiers:
  1: "heavy: a client request now leads to a git push; path and branch trust"
  2: "standard: refusals on two merge paths, with regression tests"
  3: "light: changelog, guide, API page and one OpenAPI snapshot, checked by reading"
reviewers:
  - agy (plan)   # can a client or the workspace still pick a folder, ref or file
  - agy (diff)   # every new branch fails closed; the Triager's two changed cases are safe
files:
  - intent/2026-12-25-1913-portal-test-merge.md
  - spec/2026-12-25-1913-portal-test-merge.md
  - plan/2026-12-25-1913-portal-test-merge.md
  - apps/web-server/server/routes/tfactory_tasks.py
  - apps/web-server/server/routes/tasks_worktree.py
  - apps/web-server/server/routes/github_pr.py
  - apps/web-server/server/mcp_remote/tools.py
  - apps/backend/tools/git_writer.py
  - apps/frontend-web/src/components/tfactory/TFactoryTaskDetail.tsx
  - apps/frontend-web/src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx
  - apps/frontend-web/src/lib/webmcp.ts
  - apps/frontend-web/src/lib/tfactory-api.ts
  - tests/test_portal_merge_1913.py
  - tests/test_tfactory_routes_tasks.py
  - tests/test_mcp_stdio_authz.py
  - tests/test_git_writer.py
  - CHANGELOG.md
  - guides/REMOTE_MCP_SERVER.md
  - techdocs/apis/rest-api.md
  - techdocs/specs/tfactory-web-api.openapi.json
dependencies: []
---

# Plan: the portal merge works for ingested tasks, and merge_method is honest

## Decisions

Decided by the manager on the owner's pre-approval of 2026-12-23.

- Branch: recorded `branch`, else `source_branch` (ingest writes the latter).
  Both come from `source_identity.load`. `target_branch` may override.
- Push when the record has an `origin`, then only to the recorded branch
  (else 400, preview too). No origin: commit on an existing local branch of
  the project (none: 400). `TFACTORY_TRIAGER_GIT_WRITE` is not consulted.
- Branch must pass `git check-ref-format refs/heads/<b>`, no leading `-`.
- `repo_dir` from a client: 400. The folder is a temporary worktree of the
  registered project `spec_dir.parent.parent.name`, added with
  `--no-checkout --detach`, hooks off, `git_env()`, and removed afterwards.
  Not registered or not a git repo: 409. No existing checkout is touched.
- Only a `test_file` that resolves under the spec dir's `tests/` is
  committed, at its resolved path; others are skipped. The allowed root is
  `spec_dir.resolve() / "tests"`, so a symlinked `tests` folder is not
  followed.
- `write_tests_to_branch` refuses `.git` path parts in
  `_validate_relative_path` (dry run too) and symlinked paths in the write
  loop, before `mkdir`, by `is_symlink()` on each component below the clone,
  so a symlink loop is the same refusal on every Python version. This applies
  to the Triager's write too.
- The recorded branch is pushed even when it is the default branch (a task
  ingested to test `main`). The UI note and the API page say so.
- No origin: the branch must not be checked out anywhere (the project, or a
  killed merge's folder that still exists), else `ok: false` with git's text.
- An origin but no recorded branch: one 400, with or without `target_branch`.
  An API caller could commit such a task before with `repo_dir`; it cannot now.
- When the commit fails and nothing is staged, the write succeeds with
  `unchanged: true` and nothing is pushed (also for the Triager). Other commit
  errors show stderr, else stdout.
- The answer has `pushed` and `unchanged`; the portal says "local commit only,
  not pushed" or "already on the branch".
- A git error that names the temporary worktree names the project path instead.
- Before adding its worktree, the merge removes its own dead entries
  (`tfactory-merge-` in the path, folder gone). No `git worktree prune`: it
  would also drop worktrees that are mounted elsewhere.
- Push works for a github.com HTTPS origin with `GH_TOKEN`/`GITHUB_TOKEN` in the
  web pod (chart `mcpCredentials.providers.github`, off by default) or an SSH
  origin with a key. Other HTTPS hosts, GitLab included, and per-connection
  credentials are not covered here; docs and changelog say so.
- Origin mismatch from `write_tests_to_branch`: 409.
- Dry run stays the default and runs no git write.
- Worktree merge: `merge_method` other than none or `merge` answers
  `success: false` with the reason, before any git call. MCP enum `["merge"]`.
- PR merge route: unknown method 400; `rebase` on GitLab 400. The provider
  files under `apps/backend/runners/github/providers/` are vendored from the
  Factory hub and are not edited (`factory-github-drift.yml`).
- Known limit: on GitLab, `merge` sends no `squash` value, so the merge
  request's own squash setting applies. Changelog and API page say so. The fix
  belongs in the hub, see Follow-up.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Preview finds the branch | `test_preview_finds_source_branch` | pre-merge |
| O2 A real merge lands on the branch, no checkout changed | `test_real_merge_pushes_and_leaves_the_clone_alone`, `test_without_an_origin_the_commit_stays_on_the_local_branch`, `test_without_an_origin_a_checked_out_branch_is_refused` | pre-merge |
| O3 No client folder, no write or read outside | `test_a_client_cannot_choose_where_to_write`, `test_a_file_outside_the_task_is_not_committed`, `test_only_the_task_tests_folder_is_committed`, `test_a_symlink_on_the_branch_cannot_lead_the_write_out`, `test_a_symlink_to_dotgit_cannot_replace_the_git_pointer`, `test_a_symlink_loop_on_the_branch_is_refused`, `test_a_dry_run_refuses_a_dotgit_path`, `test_a_symlinked_tests_folder_is_not_followed`, `test_a_real_merge_refuses` | pre-merge |
| A repeat merge, a missing branch, a killed merge and a drift error are clear | `test_a_second_merge_says_the_tests_are_already_there`, `test_a_task_that_records_no_branch_gets_one_answer`, `test_a_stale_merge_worktree_does_not_hold_the_branch`, `test_a_metadata_drift_error_names_the_project_not_the_temp_tree` | pre-merge |
| O4 A method that cannot be done is refused | `test_worktree_merge_refuses_a_method_it_does_not_do`, `test_pr_merge_route_refuses_what_it_cannot_do` | pre-merge |
| The portal says when nothing was pushed | `merge result` cases in `TFactoryTaskDetail.test.tsx` | pre-merge |
| O5 Dry run is the default | `test_preview_finds_source_branch` | pre-merge |

## Steps

1. Write `tests/test_portal_merge_1913.py` (real local bare origin and clone,
   no network); see it fail. Then:
   - `routes/tfactory_tasks.py`: remove `_same_git_checkout` and
     `_verify_merge_destination` (no client path is left to verify). Add the
     context manager `_merge_checkout(spec_dir, branch, push=)` for the
     temporary worktree. In `merge_accepted_tests` apply the decisions above
     and call `write_tests_to_branch(request, dry_run=..., push=push)` with
     `expected_origin=source.get("origin")`; dry run keeps `spec_dir`.
   - `tools/git_writer.py`: `_validate_relative_path` refuses a `.git` part.
     In the write loop (about line 372), before `mkdir`, refuse a path where
     any component below `repo_dir` `is_symlink()`. Not `resolve()`: from
     Python 3.13 it returns a symlink loop unchanged, and the image runs a
     newer Python than CI. On commit failure, check `diff --cached --quiet` for the
     `unchanged` case, and skip the push then. The route answers
     `pushed: false` for it.
   - `TFactoryTaskDetail.tsx`: under the branch field, when Dry run is off,
     "Merge commits the tests to the task's branch and pushes it to origin,
     when the task has one. That branch can be the default branch." The result line shows `unchanged` / not `pushed`
     (fields in `lib/tfactory-api.ts`). `lib/webmcp.ts`: the tool text says
     "and push".
   - `__tests__/TFactoryTaskDetail.test.tsx`: add the `merge result` cases
     (not pushed, already on the branch).
   - `tests/test_git_writer.py`: the commit-failure test reports something
     staged.
   - `tests/test_tfactory_routes_tasks.py`: the real-run test expects 409 for
     an unregistered project. `tests/test_mcp_stdio_authz.py`: the client
     folder test expects 400; delete `..._uses_verified_worktree`.
   → verify by the Tests command.
   Deps: none
   Traps: never write in a registered checkout; keep the route admin only.
   Skills: none
2. `routes/tasks_worktree.py` (`WorktreeMergeOptions`, `merge_worktree`),
   `mcp_remote/tools.py` (`tfactory.merge_pr` text and enum),
   `routes/github_pr.py` (`merge_pr`), as decided. No provider file changes. → verify by the Tests command.
   Deps: 1 (shared test file)
   Traps: none
   Skills: none
3. `CHANGELOG.md` (Unreleased, Fixed); `guides/REMOTE_MCP_SERVER.md` tool
   table; `techdocs/apis/rest-api.md` new "Merging" section; the OpenAPI
   snapshot (`merge_method` in `WorktreeMergeOptions`, the merge route's
   description), edited by hand in its existing format. Changelog and API page
   name the credentials the push needs and the failure text. → verify by reading
   the diff.
   Deps: 1, 2
   Traps: do not regenerate the whole snapshot.
   Skills: none

## Post-merge

1. After the next release, one real portal merge on an ingested task. If it
   answers `fetch origin ... failed`, give the web pod a GitHub token
   (`mcpCredentials.providers.github: true`, key `github-token`).

## Tests

`pytest tests/test_portal_merge_1913.py tests/test_tfactory_routes_tasks.py
tests/test_mcp_stdio_authz.py tests/test_source_identity.py
tests/test_git_writer.py tests/test_triager.py tests/test_mcp_remote.py
tests/test_tasks_worktree_route.py tests/test_pr_endpoints.py
tests/test_github_pr_route.py tests/test_ingested_task_actions.py` → all pass.

Run `pytest tests/test_portal_merge_1913.py tests/test_git_writer.py` once on
Python 3.13 or later too; CI's 3.12 does not show the loop difference.

In `apps/frontend-web`: `tsc --noEmit` and `vitest run` on `webmcp.test.ts`,
`TFactoryTaskDetail.test.tsx`, `TFactoryPortal.test.tsx`.

`ruff` already reports an import-order note in `tfactory_tasks.py` on `dev`;
leave it.

## Follow-up

Hub issue (Factory `shared/factory-github/`): `GitLabProvider.merge_pr` should
send `squash: false` for `merge` and raise on methods other than `merge` and
`squash`; then re-vendor here and drop the known limit from the docs.

## Rollback

Revert the commit. Commits already pushed by the portal stay on their branches.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_portal_merge_1913.py tests/test_git_writer.py` on dev → 26 failed, 4 passed
- 1: `pytest` on the four changed test files → 214 passed
- 1: `pytest` on the related root tests → 2198 passed
- 2: `pytest` on the four changed test files → 214 passed
- 1: `pytest` on the 11 files named under Tests → 522 passed
- 1: `pytest tests/test_portal_merge_1913.py tests/test_git_writer.py` on Python 3.13.13 → 60 passed
- 3: `tsc --noEmit` in apps/frontend-web → exit 0
- 3: `vitest run webmcp.test.ts TFactoryTaskDetail.test.tsx TFactoryPortal.test.tsx` → 57 passed
- 3: CHANGELOG.md
- O1: `pytest tests/test_portal_merge_1913.py` → passed within the 214
- O2: `pytest tests/test_portal_merge_1913.py` → passed within the 214
- O3: `pytest tests/test_portal_merge_1913.py` → passed within the 214
- O4: `pytest tests/test_portal_merge_1913.py` → passed within the 214

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 [blocker] plan edits the vendored GitLab provider without the hub => fixed (plan/2026-12-25-1913-portal-test-merge.md; the provider change is out of the patch, apps/web-server/server/routes/github_pr.py refuses rebase on GitLab, and techdocs/apis/rest-api.md states that a GitLab merge follows the merge request's squash setting)
- agy-plan r1 F2 TFactoryTaskDetail.test.tsx missing from files: and Step 1 => fixed (plan/2026-12-25-1913-portal-test-merge.md)
- agy-plan r1 F3 symlink check order, loop errors, .git on dry run, and return before push when unchanged => fixed (apps/backend/tools/git_writer.py, apps/web-server/server/routes/tfactory_tasks.py, tests/test_portal_merge_1913.py, plan/2026-12-25-1913-portal-test-merge.md, spec/2026-12-25-1913-portal-test-merge.md). The check runs before mkdir and now tests is_symlink() on each component below the clone, because resolve() does not report a loop from Python 3.13; a dry run refuses a .git path; unchanged skips the push and answers pushed: false
- agy-plan r1 F4 allowed root must be spec_dir.resolve()/tests => fixed (plan/2026-12-25-1913-portal-test-merge.md, spec/2026-12-25-1913-portal-test-merge.md, tests/test_portal_merge_1913.py)
- agy-diff r1: 5 findings
- agy-diff r1 F1 two refusal tests also pass on the old code because they check only the code 400 => fixed (tests/test_portal_merge_1913.py)
- agy-diff r1 F2 the frontend and Python 3.13 runs are not in the evidence => fixed (plan/2026-12-25-1913-portal-test-merge.md)
- agy-diff r1 F3 a folder that is not a git repository answers 400 instead of 409 => fixed (apps/web-server/server/routes/tfactory_tasks.py)
- agy-diff r1 F4 a symlink loop in the tests folder can raise => fixed (apps/web-server/server/routes/tfactory_tasks.py)
- agy-diff r1 F5 the changelog leaves out the failure text => rejected: the API page has it, and the changelog names what the push needs

---
status: approved
issue: 1913
intent: intent/2026-12-25-1913-portal-test-merge.md
---

# Spec: the portal merge works for ingested tasks, and merge_method is honest

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

In `merge_accepted_tests` (`routes/tfactory_tasks.py`):

- Recorded branch: `source["branch"]`, else `source["source_branch"]`, from
  `source_identity.load` (the ingest record, not the workspace file).
  `target_branch` may override it.
- `push = bool(source["origin"])`. With push, a branch other than the recorded
  one is 400, for preview and real run alike.
- The branch must pass `git check-ref-format refs/heads/<b>` and not start
  with `-`.
- `repo_dir` sent by a client is 400. The field stays in the model so the
  refusal can say why.
- Only a `test_file` that resolves under the spec dir's `tests/` is committed,
  at its resolved path. The root is `spec_dir.resolve() / "tests"`.
- With an origin and no recorded branch: 400, "records no branch". No client
  value can supply it.
- The answer has `pushed` and `unchanged`. An error naming the temporary
  worktree is rewritten to the project path.
- The merge removes its own dead worktree entries before adding one, not
  `git worktree prune`.
- A real run works in a throwaway worktree (`worktree add --no-checkout
  --detach`, hooks off, `git_env()`) of the registered project that owns the
  spec dir (`workspaces/<project>/specs/<spec>`), removed afterwards. No
  project or no git repo: 409. Without push, the local branch must exist
  (400), else the commit would be on no branch.
- The write is `write_tests_to_branch(..., push=push)` with
  `expected_origin`, so the Triager's origin pin applies; a mismatch is 409.

In `tools/git_writer.py`, `.git` paths are refused at path validation (dry run
too), and symlinked paths, loops included, before anything is created. A failed
commit with nothing staged is success, `unchanged: true`, with no push and
`pushed: false`.

`merge_method`: `WorktreeMergeOptions` gets the field; anything but `merge` or
none answers `success: false` before any git call. The MCP tool's enum is
`["merge"]`. The PR merge route answers 400 for an unknown method and for
`rebase` on GitLab. The provider files are vendored from the Factory hub and
are not edited, so `merge` on GitLab still follows the merge request's own
squash setting. That is a known limit, with a hub follow-up.

The portal shows one sentence under the branch field when Dry run is off.

## Alternatives rejected

- Send `repo_dir` from the portal: a client path must not pick the folder.
- Commit in the spec's `.worktree`: it is detached, is replaced on a rerun and
  is absent where verify Jobs restore only the spec dir.
- Commit in the project clone itself: switches the user's checkout.
- Commit without push always: nobody sees it on a hosted portal, and the
  clone usually has no local branch.
- Build squash and rebase for worktree merge: the route then deletes the task
  branch, so it needs its own design. Refusing is enough for the issue.

## Risks

- GitLab: `merge` may squash when the merge request says so (known limit).
- A real merge now pushes. Admin only, recorded origin and branch only. When
  the recorded branch is the default branch, the push goes straight to it.
- On a default chart install the web pod has no GitHub token
  (`mcpCredentials.providers.github` is false), so the answer says
  `fetch origin ... failed`. GitLab HTTPS origins get no credential helper, and
  per-connection credentials are not used. Documented, not solved here. Not
  checked on a live pod.
- The Triager now refuses a symlinked test folder, and reports tests already on
  the branch as delivered instead of a failed commit.
- An API caller can no longer merge a task that records an origin but no branch.
- A local project (no origin) with the branch checked out: git refuses a
  second checkout and the answer carries that text.
- A client that sends `repo_dir` now gets 400. The portal and the MCP tools
  do not send it.
- A client that sent `merge_method: squash` or `rebase` to the worktree route
  now gets a refusal instead of a plain merge.

## Verification

- O1, O5: `test_preview_finds_source_branch`
- O2: `test_real_merge_pushes_and_leaves_the_clone_alone`,
  `test_without_an_origin_the_commit_stays_on_the_local_branch`,
  `test_without_an_origin_a_checked_out_branch_is_refused`
- O3: `test_a_client_cannot_choose_where_to_write`,
  `test_a_file_outside_the_task_is_not_committed`,
  `test_only_the_task_tests_folder_is_committed`,
  `test_a_symlink_on_the_branch_cannot_lead_the_write_out`,
  `test_a_symlink_to_dotgit_cannot_replace_the_git_pointer`,
  `test_a_symlink_loop_on_the_branch_is_refused`,
  `test_a_dry_run_refuses_a_dotgit_path`,
  `test_a_symlinked_tests_folder_is_not_followed`,
  `test_a_real_merge_refuses`
- Repeat, no branch, stale worktree, drift text: the four tests named for them
  in the plan
- O4: `test_worktree_merge_refuses_a_method_it_does_not_do`,
  `test_pr_merge_route_refuses_what_it_cannot_do`

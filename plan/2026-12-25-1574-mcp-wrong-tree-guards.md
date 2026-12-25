---
status: approved
issue: 1574
tiers:
  1: "standard - new argument checks on both creation tools, with regression tests"
  2: "standard - error text of the MCP HTTP client, with a regression test"
  3: "light - guide and changelog"
reviewers:
  - agy (plan)  # independent check that no valid call is now refused
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1574-mcp-wrong-tree-guards.md
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/backend/agents/tools_pkg/http_client.py
  - tests/test_mcp_repo_branch_ingest.py
  - guides/spec-sources.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the MCP creation tools refuse arguments that verify the wrong tree (Refs #1574)

## Why

PR #1587 added `repo`, `branch` and `pr_number` to `task_create_from_spec` and
`task_create_and_run`. A remote-only branch now works through MCP (step 1's
tests prove it on the current code). The issue's other complaint, a verdict
about the wrong tree, can still happen in two ways on `dev`, and a timeout
misleads:

1. An unqualified `repo` that is not a GitHub `owner/name` or https URL (a pull
   request URL, `bitbucket:group/project`) is accepted. The ingest route only
   records it and verifies the registered project's clone.
2. `task_create_from_spec` with `pr_number` and no `branch`/`ref` verifies the
   default branch and posts that verdict on the pull request.
3. A timed-out ingest says "timed out after 30.0s" although it waited 660s, and
   does not say that the task may still be created.

## Proposed outcome

- **O1.** A remote-only branch of `repo` is the tree verified, through both tools.
- **O2.** An unusable `repo`, or `pr_number` without `branch`/`ref`, is refused
  before anything is cloned or written.
- **O3.** A timeout reports the real wait and says to check `task_status` before
  repeating the call.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23:

- Both checks go in `_verify_args_error`, which both tools already call in local
  and in cluster mode, before the preview.
- The repo pattern is a copy of the route's `_GITHUB_SLUG_RE`. The backend does
  not import the web server.
- `gitlab:` and `azure_devops:` values pass, as on `dev`: the route records the
  provider and path, and a GitLab merge request can be attached only to a task
  recorded so (#1901). The preview shows `cluster_project` for them.
- `pr_number` without a ref is refused. Rejected: resolving `refs/pull/<n>/head`
  from the number, which is a new feature.
- The route is unchanged: AIFactory handoffs send non-GitHub `repo` values with a
  signed contract, to be recorded only.

Risk: a caller that relied on `pr_number` alone now gets an error. That call did
not select the pull request's branch: it verified the default branch, or in local
mode, for a project that is not a git repository, the on-disk tree.
`github:owner/name`, not a documented form, is now refused.

Known limits: the two refusals are in the MCP tools only.
`POST /api/specs/ingest`, and the mcp-stdio proxy of it, are unchanged, so a
direct caller can still get either wrong tree. A `gitlab:`/`azure_devops:` value naming a different project than
the registered clone is still recorded and that clone verified (GitLab MR attach
then answers 404). A repeat while the first call is still cloning starts a second
ingest, so the advice is to wait and check `task_status`.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 | `test_remote_only_branch_is_the_tree_verified` | pre-merge |
| O2 | `test_pr_number_without_a_ref_is_refused`, `test_unusable_repo_is_refused_not_ignored` | pre-merge |
| O2 (no valid call refused) | `test_valid_repo_forms_are_accepted`, `test_gitlab_preview_shows_the_registered_project`, `test_gitlab_repo_is_still_recorded` | pre-merge |
| O3 | `test_timeout_reports_the_wait_and_says_not_to_repeat`, `test_proxy_timeout_says_to_check_first`, `test_other_ingest_errors_carry_no_timeout_advice` | pre-merge |

## Steps

1. `apps/backend/agents/tools_pkg/tools/task_control.py`: add `_GITHUB_REPO_RE`
   above `_cluster_mode`; in `_verify_args_error` refuse a `repo` whose
   `provider_of` is github and that does not fully match it (stripped), and
   `pr_number` without `branch` and `ref`. In `_cluster_create` show
   `cluster_clone` in the preview only for a GitHub `repo`. Say in `_REPO_DESC`
   that other providers are only recorded, and in both `pr_number` descriptions
   that it needs `branch` or `ref`. Add
   `tests/test_mcp_repo_branch_ingest.py`: the MCP tool calls the real
   `specs.ingest_spec` and ingest writer, with
   `https://github.com/owner/name.git` rewritten to a local git origin by
   `url.*.insteadOf` in `GIT_CONFIG_*` -> verify by that file (the refusal tests
   fail before the change).
   Deps: none
   Traps: run tests with a temporary `HOME`.
   Skills: none
2. `apps/backend/agents/tools_pkg/http_client.py` (the `TimeoutException`
   branch of `request`): report `kwargs.get("timeout", DEFAULT_TIMEOUT)`. In
   `_cluster_create`, when the client's own error text says "timed out after", "returned HTTP 504:" or "returned HTTP 524:",
   append the advice to wait, check `task_status` for the spec id, and call
   again only if it is still unknown after several minutes -> verify by the
   timeout tests.
   Deps: 1
   Traps: none
   Skills: none
3. `guides/spec-sources.md` (after the `ref` paragraph): describe `repo`,
   `branch`, `pr_number` and the timeout. `CHANGELOG.md` `## Unreleased` /
   `### Fixed`: one bullet -> verify by reading the diff.
   Deps: 1, 2
   Traps: other open work adds bullets to the same changelog list.
   Skills: none

## Post-merge

1. The owner's live check, which starts a paid run and is not started by an
   agent. After the change is deployed, reconnect the MCP server (`/mcp`), with
   `TFACTORY_API_URL` pointing at the deployed TFactory:
   - `project_list`, pick the project of a repository with an open pull request.
   - `task_create_from_spec` with `project_id`, a new `spec_id`, the acceptance
     criteria as `spec_text`, `repo` (`owner/name`), `branch` (the pull request's
     branch) and `pr_number`, first without `confirm`, then with `confirm=true`.
   - Expect `tree: cluster_clone` and `source_sha` equal to the pull request's
     head commit.
   - `task_status` and `report_get` with the returned `project_id`; expect the
     cluster's verdict, and the comment on the pull request.

## Tests

`pytest tests/test_mcp_repo_branch_ingest.py tests/test_mcp_cluster_mode.py
tests/test_verify_branch_ingest.py tests/test_mcp_task_control.py
tests/test_mcp_http_client.py tests/test_tfactory_mcp_tools.py
tests/test_mcp_stdio_spec_tasks.py tests/test_mcp_catalog.py` -> all pass.

## Rollback

Revert the commit. No data or setting changes.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_mcp_repo_branch_ingest.py` on dev's code → 7 failed, 11 passed (the 11 guard calls that must keep working)
- 1: `pytest` on every test file that names mcp, ingest, http_client or task_control → 2048 passed, 1 skipped
- 1: f674ce27
- 2: f674ce27
- 3: guides/spec-sources.md
- 3: CHANGELOG.md
- O1: `pytest tests/test_mcp_repo_branch_ingest.py` → 18 passed, with test_remote_only_branch_is_the_tree_verified
- O2: `pytest tests/test_mcp_repo_branch_ingest.py` → 18 passed, with test_pr_number_without_a_ref_is_refused and test_gitlab_repo_is_still_recorded
- O3: `pytest tests/test_mcp_repo_branch_ingest.py` → 18 passed, with test_timeout_reports_the_wait_and_says_not_to_repeat

## Review triage

- A second check (two reviewers, both READY, minor findings): reworded the Why,
  added the route to Known limits, corrected the `pr_number` error text and risk
  line for a non-git local project, added the gitlab preview test and the
  route-pattern assertion, and tidied the new test's imports and annotations.

- agy-plan r1: 3 findings
- agy-plan r1 F1 match the client's own error text, not any body with the words => fixed (apps/backend/agents/tools_pkg/tools/task_control.py)
- agy-plan r1 F2 a None timeout would print "Nones" => fixed (apps/backend/agents/tools_pkg/http_client.py)
- agy-plan r1 F3 a malformed gitlab: value is still recorded => rejected: never cloned, refused at merge request attach, and named under Known limits
- agy-diff r1: 2 findings
- agy-diff r1 F1 the user's git config can change the tests => fixed (tests/test_mcp_repo_branch_ingest.py)
- agy-diff r1 F2 the proxy test skips the real HTTP client => fixed (tests/test_mcp_repo_branch_ingest.py)

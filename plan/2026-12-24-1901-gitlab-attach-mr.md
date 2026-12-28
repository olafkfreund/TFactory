---
status: approved
issue: 1901
spec: spec/2026-12-24-1901-gitlab-attach-mr.md
tiers:
  1: "heavy: access control between projects and repositories"
  2: "light: a changelog line and one guide paragraph, checked by reading"
reviewers:
  - agy (plan)   # can any gitlab: slug reach a repository the project is not registered with
  - agy (diff)   # the GitHub path is unchanged and every new branch fails closed
files:
  - intent/2026-12-24-1901-gitlab-attach-mr.md
  - spec/2026-12-24-1901-gitlab-attach-mr.md
  - plan/2026-12-24-1901-gitlab-attach-mr.md
  - apps/web-server/server/routes/specs.py
  - tests/test_specs_attach_pr_gitlab.py
  - guides/pr-gate.md
  - CHANGELOG.md
dependencies: []
---

# Plan: a GitLab project can attach its own merge request

## Decisions

Decided by the manager on the owner's pre-approval of 2026-12-23.

- Only `gitlab:` is added. Every other prefix answers 422, nothing written:
  `azure_devops:`, `bitbucket:`, `gitea:`, unknown ones, and `gitlab:` with no
  path.
- How: `ref = parse_repo_ref(slug)`. The GitHub path is taken when `ref` is
  `None`, or `ref` is `("github", value)` with no `:` in `value`. Otherwise a
  provider that is not `gitlab` is 422. A GitHub `owner/name` holds no colon.
  `parse_repo_ref` returns `("github", "bitbucket:a/b")` for a prefix it does
  not know, so the leftover colon is the sign. `repo_ref.py` is not edited.
- A URL sent as `repo_slug` holds a colon, so it now gets 422 (before: 404 or
  409). `github:owner/name` is read as before.
- No comment is posted for GitLab; the response says so. `gh` is not run.
- Accept only if: registered `clonedFrom` is `host/<path>`, else 404. The host,
  without its port, must match `[a-z0-9_-]+(\.[a-z0-9_-]+)*` and must be
  neither `github.com` nor under it (`ssh.`, `www.`). This refuses an empty
  host, `%` escapes, look-alike letters and a trailing dot; and the ingest record has provider `gitlab`,
  `repo_slug` `<path>`, `origin` equal to that `host/path`, else 409.
- Paths are compared exactly (case included).
- Reuse `repo_ref.parse_repo_ref` and
  `agents.source_identity.normalize_remote`. No second parser.
- Never read the checkout's git config for this. Never return or log
  `clonedFrom`.
- GitHub and unqualified slugs take today's code.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A GitLab project records its merge request | `test_own_merge_request_is_recorded` | pre-merge |
| O2 Everything else is refused, nothing written | `test_anything_else_is_refused`, `test_a_task_with_no_record_is_refused` | pre-merge |
| O3 The caller is told nothing was posted; no `gh` | `test_own_merge_request_is_recorded` | pre-merge |
| O4 Every other prefix gets 422 | `test_anything_else_is_refused` | pre-merge |
| O2 also: no spelling of github.com is GitLab | `test_no_spelling_of_github_is_gitlab` | pre-merge |
| O5 GitHub unchanged | `tests/test_specs_attach_pr.py` | pre-merge |

## Steps

1. Write `tests/test_specs_attach_pr_gitlab.py` (30 cases). Its calls pass a
   real `starlette` `Request`, so the access check runs. See it fail. Then in `apps/web-server/server/routes/specs.py`:
   - `PrAttachRequest.repo_slug` (about line 230): description names both forms
     and that comments are GitHub only.
   - New `_PLAIN_HOST_RE` and `_gitlab_identity(resolved_id, slug)` before
     `_writing` (about line 678): `None` for a GitHub slug and 422 for another
     prefix, as in Decisions; else
     `normalize_remote(entry.get("clonedFrom"))`, 404 when the host or the path
     fails the rule in Decisions, and return `("gitlab", path, origin)`.
   - New `_require_ingested_as(gitlab, source)`: when `gitlab` is set, 409
     unless `(provider, repo_slug, origin)` of the record equals it.
   - `attach_pr`, after the role check (line 717): `gitlab =
     _gitlab_identity(...)`; the GitHub registration check becomes
     `if req.repo_slug and not gitlab`; skip `_bound_repo` for GitLab.
   - Inside the lock, after `source_identity.load`: call
     `_require_ingested_as`; the two GitHub comparisons are guarded with
     `not gitlab`.
   - The checks sit in the two helpers so that `attach_pr` gains no branch: the
     CI ratchet (`standards/ruff.toml`, `max-branches = 12`) counts them.
   - For GitLab set `posted` to `{"ok": False, "reason": ...}` with a
     conditional expression. The existing
     `is_github` condition already keeps the comment from being sent.
   red: `pytest tests/test_specs_attach_pr_gitlab.py` on the unchanged code:
   17 failed, 13 passed.
   red: remove `and not gitlab` from the `_bound_repo` line: 10 failed (the
   `gh` stub raises).
   Check: `pytest tests/test_specs_attach_pr_gitlab.py tests/test_specs_attach_pr.py tests/test_source_identity.py tests/test_mcp_stdio_authz.py apps/web-server/tests/test_specs_route.py`
   and `ruff check` plus `ruff format --check` on both Python files. Also
   `ruff check --config standards/ruff.toml` on `specs.py`, per-rule counts no
   higher than on the base.
   The tests also cover: a local-path clone and github.com clones (port,
   `ssh.`, `www.`, trailing dot, `%67`, a full-width letter) whose record
   agrees (only the host rule refuses them), a self-hosted host with a port,
   `forgejo:`, an empty `gitlab:`, a checkout whose `origin` is right
   but has no `clonedFrom`, `gitea:`, and no password in the logs.
   Deps: none
   Traps: run tests with a temporary `HOME`; no `gh` or network in tests; do not
   touch `runners/github/` (vendored); `tests/` is where `attach_pr` tests live.
   Skills: none
2. `CHANGELOG.md`: one line under `## Unreleased` / `### Fixed`.
   `guides/pr-gate.md`, "GitHub permissions": one paragraph on the attach route,
   both slug forms, 404/409, 422 for any other prefix and that GitLab comments
   are posted by hand.
   Deps: 1
   Traps: none
   Skills: none

## Post-merge

1. Nothing beyond the next normal release.

## Tests

The command in step 1: 219 passed in the trial. Removing any one guard made at
least one new test fail. `techdocs/specs/tfactory-web-api.openapi.json` does not
list this route, so it does not change.

## Rollback

Revert the commit. No data changes shape; recorded `pr_number` values stay valid.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_specs_attach_pr_gitlab.py` with the code of dev → 17 failed, 13 passed
- 1: ac2e6ddc
- 1: `pytest tests/test_specs_attach_pr_gitlab.py` and the tests that use attach_pr, routes.specs, source_identity or repo_ref → 1189 passed
- 2: CHANGELOG.md
- O1: `pytest tests/test_specs_attach_pr_gitlab.py` → 30 passed
- O2: `pytest tests/test_specs_attach_pr_gitlab.py` → 30 passed
- O3: `pytest tests/test_specs_attach_pr_gitlab.py` → 30 passed
- O4: `pytest tests/test_specs_attach_pr_gitlab.py` → 30 passed
- O5: `pytest tests/test_specs_attach_pr.py` → passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 [blocker] high plan/2026-12-24-1901-gitlab-attach-mr.md:25,33-34,53-55: Plan requires `bitbucket:` and `gitea:` to answer 422 while reusing `repo_ref.parse_repo_ref` with "No secon => fixed (55842813)
- agy-plan r1 F2 medium plan/2026-12-24-1901-gitlab-attach-mr.md:45,59-61: O3's verification ("`gh` is not run") needs `test_own_merge_request_is_recorded` (or a dedicated test) to pass a => fixed (55842813)
- agy-plan r1 F3 low plan/2026-12-24-1901-gitlab-attach-mr.md:27-28,55: Host guard checks "host is empty or `github.com`", but `apps/backend/agents/source_identity.py:118-121` appends non => fixed (55842813)
- agy-plan r2: 0 findings
- agy-diff r1: 0 findings

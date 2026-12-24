---
status: draft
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

- Only `gitlab:` is added. `azure_devops:`, `bitbucket:`, `gitea:` answer 422.
- No comment is posted for GitLab; the response says so. `gh` is not run.
- Accept only if: registered `clonedFrom` is `host/<path>` (host not empty, not
  `github.com`), else 404; and the ingest record has provider `gitlab`,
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
| O4 Other providers get 422 | `test_anything_else_is_refused` | pre-merge |
| O5 GitHub unchanged | `tests/test_specs_attach_pr.py` | pre-merge |

## Steps

1. Write `tests/test_specs_attach_pr_gitlab.py` and see it fail (14 failures on
   the unchanged code). Then in `apps/web-server/server/routes/specs.py`:
   - `PrAttachRequest.repo_slug` (about line 230): description names both forms
     and that comments are GitHub only.
   - New `_gitlab_identity(resolved_id, slug)` before `_writing` (about line
     678): 422 for the other providers; `None` for a GitHub slug; else
     `normalize_remote(entry.get("clonedFrom"))`, 404 when the host is empty or
     `github.com` or the path differs, and return `("gitlab", path, origin)`.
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
   Check: `pytest tests/test_specs_attach_pr_gitlab.py tests/test_specs_attach_pr.py tests/test_source_identity.py tests/test_mcp_stdio_authz.py apps/web-server/tests/test_specs_route.py`
   and `ruff check` plus `ruff format --check` on both Python files. Also
   `ruff check --config standards/ruff.toml` on `specs.py`, per-rule counts no
   higher than on the base.
   The tests also cover: a local-path clone and a github.com clone whose record
   agrees (only the host guard refuses them), a checkout whose `origin` is right
   but has no `clonedFrom`, `gitea:`, and no password in the logs.
   Deps: none
   Traps: run tests with a temporary `HOME`; no `gh` or network in tests; do not
   touch `runners/github/` (vendored); `tests/` is where `attach_pr` tests live.
   Skills: none
2. `CHANGELOG.md`: one line under `## Unreleased` / `### Fixed`.
   `guides/pr-gate.md`, "GitHub permissions": one paragraph on the attach route,
   both slug forms, 404/409/422 and that GitLab comments are posted by hand.
   Deps: 1
   Traps: none
   Skills: none

## Post-merge

1. Nothing beyond the next normal release.

## Tests

The command in step 1: 209 passed in the trial. No committed OpenAPI file
changes.

## Rollback

Revert the commit. No data changes shape; recorded `pr_number` values stay valid.

## Deviations

None yet.

## Evidence

## Review triage

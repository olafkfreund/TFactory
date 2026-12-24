---
status: draft
issue: 1901
intent: intent/2026-12-24-1901-gitlab-attach-mr.md
---

# Spec: GitLab merge request attach

## Design

In `apps/web-server/server/routes/specs.py`, `attach_pr` takes a separate
path for a `gitlab:` slug. Both parsers already exist:
`repo_ref.parse_repo_ref` (provider prefix) and
`agents.source_identity.normalize_remote` (`host/path`, user info dropped).

A `gitlab:<path>` attach is accepted only when all of these hold:

1. The project's registered `clonedFrom` reads as `host/<path>`, the host is not
   empty (a local path) and not `github.com`. Else 404, as today.
2. The ingest record, which lives outside the workspace, has provider
   `gitlab`, `repo_slug` `<path>` and `origin` equal to the `host/path` of 1.
   Else 409. No record means 409.

So the slug carries no host, and the host comes from the registration and the
record, which must agree. The same `group/project` on another host is refused.
Paths are compared exactly, as `normalize_remote` does for every host but
github.com.

`gh` is not run: no `_bound_repo`, no comment. The response carries
`posted: {"ok": false, "reason": "TFactory posts comments on GitHub only; ..."}`.
`azure_devops:`, `bitbucket:` and `gitea:` answer 422 after the role check,
from the request string alone, so it reveals nothing about the project.
Every other slug takes the code it takes today.

## Alternatives rejected

- Teach `_bound_repo` to return any provider's slug: the three comparisons have
  different forms, and the host would be lost.
- Refuse GitLab with 422: clearer than 404 but does not meet the issue.
- Post through `GitLabProvider.add_comment`: needs a token and host setup that
  this route does not have. Separate issue.
- Read the checkout's `origin` when `clonedFrom` is missing: that config is
  writable by whatever works in the checkout.
- Azure DevOps attach: its clone URLs need their own path mapping (`_git`,
  `v3/`), nothing posts there and AIFactory does not send it.
- Ignore letter case: less strict, and the host is not known to be GitLab.

## Risks

Refused although legitimate (all fail closed):

- a project registered from a local path, with no `clonedFrom`;
- a GitLab installed under a URL prefix (`https://host/gitlab/...`);
- a slug whose letter case differs from the clone URL;
- a task ingested without the `gitlab:` qualifier, or before the identity
  record (#1825);
- `clonedFrom` and the ingest origin spelling a different SSH port.

The accepted attach records `pr_number`; the Triager already writes the report
to disk for a non-GitHub provider.

## Verification

- O1: `tests/test_specs_attach_pr_gitlab.py::test_own_merge_request_is_recorded`
- O2: `test_anything_else_is_refused`, `test_a_task_with_no_record_is_refused`
- O3: the `posted` assertions and the `gh` stubs that raise
- O4: the three 422 cases
- The checkout's `origin` is not read: `test_the_checkout_origin_is_not_read`
- `clonedFrom` is not logged or returned: the `caplog` and `detail` assertions
- O5: `tests/test_specs_attach_pr.py` unchanged and passing

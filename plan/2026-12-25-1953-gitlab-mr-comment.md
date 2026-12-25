---
status: draft
issue: 1953
author: olafkfreund
spec: spec/2026-12-25-1953-gitlab-mr-comment.md
tiers:
  1: "standard - one new method in the shared provider, with a stand-in HTTP test"
  2: "light - copy the hub file and move the pin; the drift gate checks it"
  3: "heavy - security: a token-authenticated write to an external system"
  4: "heavy - secrets and deployment: a token is passed to the verify Job"
  5: "light - documentation"
reviewers:
  - agy (plan)  # independent check of the host check and the token handling
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1953-gitlab-mr-comment.md
  - spec/2026-12-25-1953-gitlab-mr-comment.md
  - plan/2026-12-25-1953-gitlab-mr-comment.md
  - apps/backend/runners/github/providers/gitlab_provider.py
  - .github/workflows/factory-github-drift.yml
  - apps/backend/tools/mr_comment.py
  - apps/backend/agents/triager.py
  - apps/web-server/server/routes/specs.py
  - apps/backend/agents/verify_dispatch.py
  - guides/pr-gate.md
  - tests/test_gitlab_mr_comment.py
  - tests/test_specs_attach_pr_gitlab.py
  - tests/test_fleet_provider_propagation.py
  - docs/environment-reference.md
  - .env.example
  - apps/web-server/.env.example
  - charts/tfactory/values.yaml
  - CHANGELOG.md
dependencies:
  - "Factory hub change to shared/factory-github/providers/gitlab_provider.py (step 1), merged to hub main"
---

# Plan: the triage report on GitLab merge requests (#1953)

Today only GitHub gets the report as a comment. A GitLab run writes it to disk
(`_run_pr_side_effect`), and the attach route says GitHub only. After this
change a GitLab run keeps one note on its merge request, under the same switch,
`TFACTORY_TRIAGER_PR_COMMENT`.

Decided by the manager on the owner's pre-approval of 2026-12-23: no
per-project posting setting; credentials are `GITLAB_TOKEN` and
`GITLAB_INSTANCE_URL`; one note per merge request; GitHub is unchanged.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 report posted on the merge request | `tests/test_gitlab_mr_comment.py`, create | pre-merge |
| O2 later run updates the note | `tests/test_gitlab_mr_comment.py`, POST then PUT | pre-merge |
| O3 only when allowed, only the right merge request | `tests/test_gitlab_mr_comment.py`, refusal tests | pre-merge |
| O4 failed post changes no result | `tests/test_gitlab_mr_comment.py`, 302/403/404/500 and a 500 during `run_triager` | pre-merge |
| O5 verify Job and attach route post | the Job manifest test, the `run_triager` test and `tests/test_specs_attach_pr_gitlab.py` | pre-merge |

## Steps

A diff was tried on `dev`. It is kept as temporary scratch files
(`wave4/tf1953.patch`, and `wave4/tf1953-tests/hub-gitlab_provider.patch` for
step 1) that will not outlive the session; the steps below are complete without
them. The hub patch uses TFactory's paths, so in the hub it applies with
`git apply -p6 --directory=shared/factory-github/providers`. It holds no hub
test: that is still to be written in step 1.

1. Factory hub, its own PR and its own repo rules. In
   `shared/factory-github/providers/gitlab_provider.py`, before
   `fetch_comments`, add `async def update_pr_comment(self, pr_number: int,
   comment_id: int | str, body: str) -> None`: `client.put` to
   `/api/v4/projects/{self._project_id}/merge_requests/{pr_number}/notes/{comment_id}`
   with `json={"body": body}`, then `raise_for_status()`. Add a hub test with
   `httpx.MockTransport` → verify by that test and the hub's provider tests.
   Deps: none
   Traps: format with the hub's settings, not TFactory's ruff.
   Skills: none
2. Copy the merged hub file to
   `apps/backend/runners/github/providers/gitlab_provider.py` byte for byte and
   set `HUB_SHA` in `.github/workflows/factory-github-drift.yml` to the merge
   commit → verify by the `factory-github drift` check. If the newer pin brings
   other hub changes, copy those too and record a deviation.
   Deps: 1
   Traps: never edit the vendored file by hand.
   Skills: none
3. Posting. Add `apps/backend/tools/mr_comment.py` with
   `post_mr_comment(source, mr_iid, report_md, *, dry_run)`, never raising:
   refuse a `GITLAB_INSTANCE_URL` that does not parse, has no host or has a
   path (catch the `ValueError` of `urlsplit`), naming it in the reason;
   refuse on `identity_missing`, empty `repo_slug`, or an `origin` that is not
   `<host of GITLAB_INSTANCE_URL>/<repo_slug>` (ports ignored); return the dry
   run; refuse without `GITLAB_TOKEN`; prefix the body with
   `<!-- tfactory-triage-report -->` and escape every line-leading `/` as `\/`;
   find the note by marker and by the author from `GET /api/v4/user`; then
   `update_pr_comment`, or `post_review` with
   `ReviewData(pr_number=..., event="comment", body=...)`.
   In `agents/triager.py`, `_run_pr_side_effect` handles `gitlab` before the
   non-GitHub skip: write the body file, `asyncio.run(post_mr_comment(...))`
   with `_pr_comment_dry_run()`; its caller in `run_triager` becomes
   `await asyncio.to_thread(...)`. In `routes/specs.py` `attach_pr`, remove the
   "GitHub only" answer, drop "TFactory posts comments on GitHub only" from the
   `PrAttachRequest.repo_slug` description and, when the task is triaged and
   `source["provider"] == "gitlab"`, await the same function and return
   `{"ok": False, **summary}`. Add `tests/test_gitlab_mr_comment.py`; update
   `tests/test_specs_attach_pr_gitlab.py` (dry-run answer, one posting test)
   and drop `gitlab` from the disk-only test in
   `tests/test_fleet_provider_propagation.py`. The tests cover a `run_triager`
   run that posts and one whose post fails, the token user's other notes, an
   origin for another project, and an attach before the task is triaged
   → verify by those tests.
   Deps: 2
   Traps: never `add_comment`; no docstring change on the route (OpenAPI). The
   CI ratchet holds new code to `standards/ruff.toml` and `mypy --strict`: keep
   the lazy imports with `# noqa: PLC0415` and a reason line, `cast` the result
   of `get_provider` to `GitLabProvider`, and type `note_id` as
   `int | str | None`.
   Skills: none
4. In `agents/verify_dispatch.py` add `GITLAB_TOKEN` and `GITLAB_INSTANCE_URL`
   to `_SDK_PASSTHROUGH_ENV`, `GITLAB_TOKEN` to `_PROVIDER_SECRET_ENV`, and in
   `_provider_env_entries` skip `GITLAB_*` unless
   `truthy(TFACTORY_TRIAGER_PR_COMMENT)`, the triager's own test, so `0` and
   `false` are off → verify by the Job manifest test (unset, `0`, `false`, `off`,
   `1`), `tests/test_verify_dispatch.py` and `tests/test_verify_job_settings.py`.
   Deps: none
   Traps: the token must never be in argv; `secretKeyRef` when configured.
   Skills: none
5. Docs: the `TFACTORY_TRIAGER_PR_COMMENT` row in
   `docs/environment-reference.md` (GitLab, scope `api`, Secret key
   `gitlab-token`), the line in `.env.example` and in
   `apps/web-server/.env.example`, the `gitlab:` comment in
   `charts/tfactory/values.yaml`, the GitHub-only sentence in
   `guides/pr-gate.md`, and `CHANGELOG.md` under `## Unreleased`. There, also
   delete "TFactory still posts comments on GitHub only: the response says so."
   from the unreleased #1901 entry. Say in the first, third and changelog
   entries that a GitLab on a private address or a port other than 443 needs a
   `networkPolicy.egress.extraRules` entry, and in kubejob mode also
   `networkPolicy.jobPods.extraEgressRules`. Say in the changelog that posting
   starts on upgrade where the switch and the GitLab credentials are already set
   → verify by reading the diff.
   Deps: 3, 4
   Traps: none
   Skills: none

## Tests

`pytest tests/test_gitlab_mr_comment.py tests/test_specs_attach_pr_gitlab.py
tests/test_specs_attach_pr.py tests/test_fleet_provider_propagation.py
tests/test_verify_job_settings.py tests/test_verify_dispatch.py
tests/test_triager*.py
tests/test_source_identity.py`. Tried: 480 passed with the change, and
`apps/web-server/tests/test_specs_route.py` 9 passed. On the old code the two
changed test files and the new one give 21 failed, 43 passed. Undoing each of
the thread hand-off, the marker check, the project check, the triaged check and
the switch test makes a new test fail.

## Rollback

Revert the TFactory PR. The hub method is unused without it. To stop posting
without a revert, unset `TFACTORY_TRIAGER_PR_COMMENT` (this also stops GitHub).

## Deviations

## Evidence

## Review triage

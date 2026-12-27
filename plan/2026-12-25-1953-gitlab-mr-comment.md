---
status: approved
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
| O4 failed post changes no result | `tests/test_gitlab_mr_comment.py`, 302/403/404/500 and a 500 during `run_triager`; a failed update by the hub test (step 1) | pre-merge |
| O5 verify Job and attach route post | the Job manifest test, the `run_triager` test and `tests/test_specs_attach_pr_gitlab.py` | pre-merge |

The attach route posts only when the call sends
`repo_slug: gitlab:group/project` (#1901, unchanged).

## Steps

A diff was tried on `dev`. It is kept as temporary scratch files
(`wave4/tf1953.patch`, and `wave4/tf1953-tests/hub-gitlab_provider.patch` for
step 1) that will not outlive the session; the steps below are complete without
them. The hub patch uses the hub's paths (`git apply` at its root) and holds the
hub test.

1. Factory hub, its own PR and its own repo rules. In
   `shared/factory-github/providers/gitlab_provider.py`, before
   `fetch_comments`, add `async def update_pr_comment(self, pr_number: int,
   comment_id: int | str, body: str) -> None`: `client.put` to
   `/api/v4/projects/{self._project_id}/merge_requests/{pr_number}/notes/{note_id}`
   with `json={"body": body}`, then `raise_for_status()`. `note_id` is
   `as_issue_int(comment_id, "GitLab")`, so nothing else reaches the path. In
   `tests/test_provider_comments.py` add a `httpx.MockTransport` test: `"7"`
   sends the `PUT`, a 403 answer raises `httpx.HTTPStatusError` (a failed update
   must not look posted), `""` and `"7/../../8"` raise and send nothing
   → verify by that test and the hub's provider tests.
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
   refuse a `GITLAB_INSTANCE_URL` that does not parse (catch the `ValueError`
   of `urlsplit`), is not `http` or `https`, or has no host, a path, a user, a
   query or a fragment, naming it in the reason (a trailing `/` is dropped
   first);
   refuse on `identity_missing`, empty `repo_slug`, or an `origin` that is not
   `<host of GITLAB_INSTANCE_URL>/<repo_slug>` (ports ignored); return the dry
   run; refuse without `GITLAB_TOKEN`; prefix the body with
   `<!-- tfactory-triage-report -->`, turn `\r\n` and a bare `\r` into `\n`
   (GitLab reads both as a line end) and then escape every `/` that starts a
   line, also after spaces, as `\/`; find the note by marker and by the author
   from `GET /api/v4/user`, and fail the post when that gives no `username`
   (a note with no author parses as `""`); then
   `update_pr_comment`, or `post_review` with
   `ReviewData(pr_number=..., event="comment", body=...)`.
   In `agents/triager.py`, `_run_pr_side_effect` handles `gitlab` before the
   non-GitHub skip: write the body file, `asyncio.run(post_mr_comment(...))`
   with `_pr_comment_dry_run()`; its caller in `run_triager` becomes
   `await asyncio.to_thread(...)`. In `routes/specs.py` `attach_pr`, remove the
   "GitHub only" answer, drop "TFactory posts comments on GitHub only" from the
   `PrAttachRequest.repo_slug` description and, when the task is triaged and
   `source["provider"] == "gitlab"`, await the same function and return
   `{"ok": False, **summary}`. In the same file, correct the
   `SpecIngestRequest.repo` description, which says the comment is skipped off
   GitHub: it is now a GitHub PR comment or a GitLab note, and only Azure DevOps
   keeps the report on disk. Add `tests/test_gitlab_mr_comment.py`; update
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
   `_provider_env_entries(*, gitlab: bool = False)` skip `GITLAB_*` unless
   `gitlab`. `build_verify_job_manifest` passes `_posts_to_gitlab(cfg.source_identity)`:
   true only when `truthy(TFACTORY_TRIAGER_PR_COMMENT)` (the triager's own test,
   so `0` and `false` are off) and the identity's
   `record.values.provider` is `"gitlab"`. A GitHub or Azure DevOps task, or one
   with no record, gets no GitLab token → verify by the Job manifest test
   (unset, `0`, `false`, `off`, `1`; `gitlab`, `github`, `azure_devops`, no
   record), `tests/test_verify_dispatch.py` and `tests/test_verify_job_settings.py`.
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
   starts on upgrade where the switch and the GitLab credentials are already set,
   and that only the Job of a GitLab task gets them
   → verify by reading the diff.
   Deps: 3, 4
   Traps: none
   Skills: none

## Tests

`pytest tests/test_gitlab_mr_comment.py tests/test_specs_attach_pr_gitlab.py
tests/test_specs_attach_pr.py tests/test_fleet_provider_propagation.py
tests/test_verify_job_settings.py tests/test_verify_dispatch.py
tests/test_triager*.py
tests/test_source_identity.py`. Tried with the hub method copied in: 485 passed,
and `apps/web-server/tests/test_specs_route.py` 9 passed. On the old code the
two changed test files and the new one give 26 failed, 43 passed. Hub
(`tests/test_provider_comments.py`, `test_provider_protocol_split.py`,
`test_provider_redirect_posture.py`, `test_provider_credential_repr.py`,
`test_issue_reopen.py`): 68 passed with the change.

## Rollback

Revert the TFactory PR. The hub method is unused without it. To stop posting
without a revert, unset `TFACTORY_TRIAGER_PR_COMMENT` (this also stops GitHub).

## Deviations

## Evidence

- 1: `gh pr view 4071 -R olafkfreund/Factory --json state` → MERGED (the hub's comment update)
- 2: `git diff origin/dev --stat -- apps/backend/runners/github` → empty; dev already holds the merged hub file (#1962)
- 3 red: `pytest tests/test_gitlab_mr_comment.py tests/test_specs_attach_pr_gitlab.py tests/test_fleet_provider_propagation.py` with the new tests on dev's code → 26 failed, 43 passed
- 3: `pytest tests/test_gitlab_mr_comment.py tests/test_specs_attach_pr_gitlab.py tests/test_fleet_provider_propagation.py` → 69 passed
- 3: `pytest` on the tests/ files that name gitlab, pr_comment, source_identity, attach, git_report or post_comment → 1943 passed, 46 skipped
- 4 red: `pytest tests/test_gitlab_mr_comment.py` with the new tests on dev's code, as in 3 red → 26 failed, 43 passed
- 4: `pytest tests/test_gitlab_mr_comment.py` → passed in the run above (Job manifest cases)
- 5: CHANGELOG.md
- 5: guides/pr-gate.md
- O1: `pytest tests/test_gitlab_mr_comment.py` → passed in the run above (create)
- O2: `pytest tests/test_gitlab_mr_comment.py` → passed in the run above (POST then PUT)
- O3: `pytest tests/test_gitlab_mr_comment.py` → passed in the run above (refusals)
- O4: `pytest tests/test_gitlab_mr_comment.py` → passed in the run above (302, 403, 404, 500)
- O5: `pytest tests/test_specs_attach_pr_gitlab.py tests/test_gitlab_mr_comment.py` → passed in the run above

Not checked: a real GitLab server.

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] GitLab token reaches every verify Job => fixed (apps/backend/agents/verify_dispatch.py: _posts_to_gitlab forwards GITLAB_* only when posting is on and the recorded identity's provider is gitlab; tests/test_gitlab_mr_comment.py)
- agy-plan r1 F2 [blocker] bare carriage return bypasses quick-action escaping => fixed (apps/backend/tools/mr_comment.py: CRLF and CR become LF before escaping; leading spaces were already covered)
- agy-plan r1 F3 weak GITLAB_INSTANCE_URL check and IPv6 mismatch => fixed (apps/backend/tools/mr_comment.py: only http/https, no path, user, query or fragment; a trailing slash was already dropped). The IPv6 part is rejected: it fails closed, and ingest already refuses an IPv6 host for a gitlab: slug (_PLAIN_HOST_RE in apps/web-server/server/routes/specs.py); noted in the spec's risks
- agy-plan r1 F4 empty username match and unchecked comment_id => fixed (apps/backend/tools/mr_comment.py refuses a nameless token user; hub patch wave4/tf1953-tests/hub-gitlab_provider.patch passes comment_id through as_issue_int and tests it in tests/test_provider_comments.py, including a 403 on the update)
- agy-plan r1 F5 OpenAPI description change and stale SpecIngestRequest.repo wording => fixed (apps/web-server/server/routes/specs.py: SpecIngestRequest.repo description corrected). The snapshot part is rejected: techdocs/specs/tfactory-web-api.openapi.json holds neither PrAttachRequest nor SpecIngestRequest, and no workflow mentions openapi
- agy-diff r1: 2 findings
- agy-diff r1 F1 two refusal tests would pass without the change => fixed (tests/test_gitlab_mr_comment.py checks the reason)
- agy-diff r1 F2 a misplaced comment in triager.py => fixed (apps/backend/agents/triager.py)

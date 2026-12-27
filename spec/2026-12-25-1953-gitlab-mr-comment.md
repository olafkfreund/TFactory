---
status: approved
issue: 1953
intent: intent/2026-12-25-1953-gitlab-mr-comment.md
---

# Spec: the triage report on GitLab merge requests (#1953)

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

**Hub.** `GitLabProvider.update_pr_comment(pr_number, comment_id, body)` does a
`PUT` on `/merge_requests/{iid}/notes/{id}`, and takes a numeric id only. The provider layer has no way to
edit a note today. Create and read need nothing new: `post_review` with no
findings posts only a merge request note, and `fetch_pr_comments` reads only
merge request notes. `add_comment` is not used: it falls back to the issue
with the same number.

**Posting** (`apps/backend/tools/mr_comment.py`, new):

1. Refuse when `GITLAB_INSTANCE_URL` (default `https://gitlab.com`) is not an
   `http` or `https` URL with a host and no path, user, query or fragment, and
   name that in the reason. Refuse when the
   task has no identity record, or its recorded `origin` is not `repo_slug` on
   that host. Ports are ignored, since an SSH clone URL has its own.
2. Dry run unless the switch is on.
3. The body is a hidden marker plus the report, with `\r\n` and `\r` turned
   into `\n`. A line that starts with `/`, also after spaces, is escaped, because GitLab would run it as a quick action with the token's
   rights and the report quotes test output.
4. Update the note that starts with the marker and was written by the token's
   own user (`GET /api/v4/user`; no `username` fails the post);
   otherwise create one. Someone else's note
   with the marker is never taken over.
5. Every error is caught and returned in the summary.

**Callers.** The triager runs `_run_pr_side_effect` in a thread, so the GitLab
branch can run the async post. The attach route calls the same function.

**Verify Job.** `GITLAB_TOKEN` and `GITLAB_INSTANCE_URL` join the passthrough
list, but only for a task whose recorded identity says `gitlab`, and only when
posting is on: `TFACTORY_TRIAGER_PR_COMMENT` is read with the same `truthy` test
as the triager. The token follows
the `GITHUB_TOKEN` handling: `secretKeyRef` key `gitlab-token` when a provider
Secret is configured.

## Alternatives rejected

- `PUT` from TFactory through the provider's private HTTP client: needs no hub
  change, but reaches around the shared layer.
- `add_comment`: can write to an issue.
- Storing the note id in `status.json`: lost on a new task for the same merge
  request, and it would still need the edit call.
- Reading the project's stored token in the backend: GitHub posting does not
  either; it is a separate feature.

## Risks

- The token reaches the verify Job pod of a GitLab task when posting is on. The agent sandbox
  already removes `GITLAB_TOKEN` from agent sessions.
- The chart's default NetworkPolicy allows external egress only on 443 to
  public addresses. A GitLab on a private address or another port gets no note:
  the post fails into the summary. In-pod mode and the attach route post from
  the control plane, so the operator adds
  `networkPolicy.egress.extraRules`; kubejob mode posts from inside the Job and
  also needs `networkPolicy.jobPods.extraEgressRules`. The defaults are not
  widened.
- The switch is shared with GitHub, so an install with it on and GitLab
  credentials set starts writing to merge requests on upgrade.
- The quick-action escape also applies inside code fences, where the backslash
  shows. Accepted: escaping every line is simpler than parsing fences.
- A GitLab whose SSH host differs from its web host is refused, with the reason
  in the summary.
- Two posts at the same instant can create two notes. The attach route posts
  outside the task's writer lock, so two concurrent or retried attach calls on a
  triaged task can both find no note. Later runs update one of them. Accepted:
  it needs no lock for a second, visible note.
- A GitLab installed under a path (`https://host/gitlab`), or a
  `GITLAB_INSTANCE_URL` without a scheme, is refused with that reason. Path
  installs are not supported.
- An IPv6-literal GitLab host is refused: the recorded host is bracketed and
  does not match. Ingest already refuses such a host for a `gitlab:` slug
  (`_PLAIN_HOST_RE` in `routes/specs.py`).
- Merge requests with more notes than the provider reads (its page cap) get an
  error in the summary and no post.
- The attach route treats a GitLab task as GitLab only when the call sends
  `repo_slug: gitlab:group/project` (#1901, unchanged here). Without the prefix
  it takes the GitHub path, answers 404 and posts nothing.

## Verification

- O1, O2: `tests/test_gitlab_mr_comment.py`, create then update.
- O3: switch off, wrong host, no identity, no token, another user's note,
  quick actions (also behind a bare `\r`), a nameless token user, a malformed,
  scheme-less, `ftp`, path, user or query instance URL, the token
  user's other notes, another project's origin, and no
  `/issues/` request.
- O4: HTTP 302, 403, 404 and 500 are reported, not raised. The hub test shows
  that a 403 on the update raises, so it is reported too.
- O5: the Job manifest test (`gitlab` against other providers and no record), a `run_triager` run and
  `tests/test_specs_attach_pr_gitlab.py`, which also checks that an attach before
  triage sends nothing.

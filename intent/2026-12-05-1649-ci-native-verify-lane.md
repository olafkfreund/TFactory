---
status: approved
issue: 1649
author: olafkfreund
---

# Intent: CI-native verify lane (GitHub first, opt-in)

Part of olafkfreund/TFactory#1649 (handover P6, W4 of olafkfreund/Factory#3864).
This task is the first slice; it does not close the issue.

## Problem

TFactory verifies a candidate build by running tests in its own Jobs. When
those tests need credentials, TFactory's credential broker resolves them and
puts them into the lane's environment
(`apps/backend/tools/runners/sandbox_credentials.py`). That gives code an
agent just generated the same secrets a reviewed pipeline would get, and it
makes Factory a second place where an organisation's test secrets live.

Organisations already have a reviewed place for this: their CI. A workflow on
the default branch is approved by an admin, and GitHub environments with
protection rules decide which run may read which secret. TFactory cannot use
that today. The only CI signal it knows is a commit status, which can go green
from an unrelated workflow on the same commit and says nothing about which
jobs ran or what the tests reported.

## Proposed outcome

A repository can opt in, in a policy file on its default branch, to have
TFactory verify a candidate through the organisation's own CI:

- TFactory dispatches the workflow the policy names, taken from the default
  branch and never from the generated branch, and passes the candidate commit
  as an input.
- TFactory records the run (id, URL, candidate commit, required jobs, JUnit
  summary, status) in the task's durable record and in the triage report.
- The status is one of `passed`, `failed`, `blocked` or `timeout`. A run that
  waits for an environment approval, is rejected, or could not be dispatched
  is reported as `blocked`, not as a test failure.
- The credentialed Jobs lane runs only where the policy lists it and names the
  secret bindings it may use. Otherwise TFactory injects no broker credentials
  and the record says the lane is not allowed by policy.
- A repository without the policy file, or without the `ci` lane in it, behaves
  exactly as today. The feature is also off for the whole installation until an
  operator turns it on.

## Affected users and systems

- TFactory backend: the evaluator stage of the verify pipeline (in-pod and
  verify-Job execution), the triage report, the verify Job's terminal record.
- Repository admins who opt in: they add `.factory.yml` and a trusted workflow.
- Operators: one environment flag; the existing `GITHUB_TOKEN` must be allowed
  to dispatch workflows and read runs on opted-in repositories.
- Not affected: GitLab and other hosts (unchanged in this slice), the
  commit-status merge signal, the Helm charts, the cluster.

## Constraints

- The policy and the workflow definition come from the default branch only.
  Nothing read from the candidate worktree may change which workflow runs,
  which jobs are required or which secrets the Jobs lane may use.
- TFactory never reads, copies or stores CI secrets. GitHub Actions secrets
  cannot be read back through the API and this must not be worked around.
- The token is never logged and never sent to a host other than the GitHub API.
- The CI run result stays a separate field from any commit-status signal.
- Once the operator has turned the feature on, a policy that cannot be read or
  is invalid must not fall back to injecting broker credentials.
- Default off; no change for repositories that have not opted in.
- No live-cluster change, no secret handling by hand, no change to
  factory-gitops in this task.
- GitLab pipeline trigger waits for W2b (olafkfreund/AIFactory#2173). App and
  webhook discovery belongs to W3.

## Open questions

Decided for this slice under the owner's approve-unseen rule; each can be
reopened before the PR that closes #1649:

1. Does a `failed` or `blocked` CI run change TFactory's verdict? Decision: not
   in this slice. It is recorded and shown at the top of the report; the
   verdict status is unchanged. Gating on it is a follow-up.
2. `.factory.yml` does not exist in any Factory repository yet, and W3 will
   also use it. Decision: TFactory reads only the top-level `verify:` key and
   ignores every other key.
3. Which token dispatches? Decision: the `GITHUB_TOKEN` the verify Job already
   receives. A dedicated least-privilege token is a follow-up for the owner.

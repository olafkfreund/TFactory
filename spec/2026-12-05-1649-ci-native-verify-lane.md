---
status: approved
issue: 1649
intent: intent/2026-12-05-1649-ci-native-verify-lane.md
---

# Spec: CI-native verify lane (GitHub first, opt-in)

Part of olafkfreund/TFactory#1649. The PR says "Part of #1649" and does not
close it.

## Design

### D1. Two opt-ins, both default off

1. Operator: `TFACTORY_CI_NATIVE_LANE=1` in the backend environment. Unset or
   any other value: the new code makes no HTTP call and writes no file.
2. Repository: `.factory.yml` on the default branch lists `ci` under
   `verify.lanes`. No file (HTTP 404) or no `ci` lane: no dispatch, no file
   written, today's behaviour.

The lane runs only for specs whose `context/source.json` has `provider`
`github` (or no provider, which the codebase reads as GitHub), a `repo_slug`
and a 40-hex `source_sha`. Anything else is skipped silently, as today.

### D2. Policy comes from the default branch through the GitHub API

`GET /repos/{repo}` gives `default_branch`. `GET
/repos/{repo}/contents?ref=<default_branch>` lists the root directory. A 200
listing without an entry named `.factory.yml` is the only accepted proof that
the repository has no policy; GitHub also answers 404 for content a token may
not read, so a 404 on the file itself proves nothing. When the entry exists,
`GET /repos/{repo}/contents/.factory.yml?ref=<default_branch>` with
`Accept: application/vnd.github.raw+json` gives the file. It is parsed with
`yaml.safe_load`, capped at 64 KiB. Only the top-level `verify` key is read:

```yaml
verify:
  lanes: [ci, jobs]            # subset of {ci, jobs}
  ci:
    workflow: factory-verify.yml   # file name in .github/workflows
    required_jobs: [test]          # exact job names, at least one
    junit_artifact: junit          # artifact name
  jobs:
    secrets:                       # secret refs the Jobs lane may resolve
      - env:STAGING_PASSWORD
      - vault:kv/staging#password
      - cloud:aws
```

`jobs.secrets` holds secret **refs**, not names: the same strings the
credential broker resolves (`env:`, `vault:`, ...), plus `cloud:<provider>`
for the broker's cloud credentials (`gcp`, `aws`, `azure`, `kubernetes`). A
name would not be enough, because the name-to-ref mapping
(`test_credentials` in `.tfactory.yml`) is read from the candidate worktree
(`apps/backend/agents/evaluator_targets.py:170-180`) and candidate code could
point an allowed name at another secret.

Validation: `workflow` matches `^[A-Za-z0-9._-]+\.ya?ml$`; `required_jobs` is
a non-empty list of strings; `junit_artifact` is a non-empty string; `lanes`
contains only `ci` and `jobs`; `jobs.secrets` is a list of non-empty strings.

Once the operator flag is on and the spec is an eligible GitHub spec (D1), the
reader fails closed. Each of these gives a `blocked` record and denies the
Jobs lane its credentials: no token; `GET /repos/{repo}` not 200; the root
listing not 200; the file read not 200 although the listing names it; a
transport error; a file that is too large or does not parse; a `verify` block
that fails validation. Only two outcomes leave today's behaviour in place: a
200 root listing without `.factory.yml`, or a parsed policy that does not
list `ci`. An operator who turns the flag on therefore needs a token that can
read every GitHub repository TFactory verifies.

### D3. New module `apps/backend/agents/ci_native_lane.py`

One async entry point, `maybe_run_ci_native_lane(spec_dir)`, which never
raises. Its GitHub client copies the posture of
`apps/backend/runners/github/providers/http_github_provider.py:102-146`: a
dataclass with the token field `repr=False`, `follow_redirects=False`, a 10 s
timeout, an injectable `_transport` for tests. Base URL is
`https://api.github.com`. The token is `GITHUB_TOKEN`, which
`apps/backend/agents/verify_dispatch.py:257` already forwards to the verify
Job.

Sequence, given policy `P`, repository `R`, default branch `B` and candidate
commit `S` (`source_sha`):

1. Dispatch: `POST /repos/R/actions/workflows/{P.workflow}/dispatches` with
   `{"ref": B, "inputs": {"candidate_sha": S}, "return_run_details": true}`.
   The ref is always `B`. The candidate branch name is never sent.
2. The answer must be 200 with an integer `workflow_run_id`. That id is the
   run; no list of runs is searched, so a concurrent dispatch for the same
   commit cannot be mistaken for this one. A 2xx answer without the id is
   `blocked` (`dispatch returned no run id`).
3. Later requests build their path from that id. URLs in the dispatch answer
   (`run_url`, `html_url`) are never fetched.
4. Poll `GET /repos/R/actions/runs/{id}` until `status` is `completed` or the
   deadline passes. Bound: `TFACTORY_CI_NATIVE_TIMEOUT_S`, default 1800;
   interval 15 s.
5. Trust check on the final run object: `path` is
   `.github/workflows/{P.workflow}`, optionally followed by `@B` or
   `@refs/heads/B` (GitHub returns both shapes; any other suffix fails);
   `head_branch` is `B`; `event` is `workflow_dispatch`; `display_title`
   contains `S`.
6. If the run did not conclude `success`:
   `GET /repos/R/actions/runs/{id}/approvals`; a `rejected` entry means
   `blocked`.
7. Jobs: `GET /repos/R/actions/runs/{id}/jobs?filter=latest&per_page=100`.
   Every name in `P.required_jobs` must be present with conclusion `success`.
8. JUnit: `GET /repos/R/actions/runs/{id}/artifacts?per_page=100`, pick the
   artifact named `P.junit_artifact`, refuse it above 20 MiB, then
   `GET /repos/R/actions/artifacts/{artifact_id}/zip`. GitHub answers 302; the
   `Location` is fetched with a second client that carries **no**
   `Authorization` header, requires `https`, does not follow redirects and
   stops reading at 20 MiB. The zip's `.xml` members (at most 50, each at most
   5 MiB uncompressed) are parsed with `agents.safe_xml.fromstring`, the
   repository's hardened parser, because the file content comes from candidate
   tests. The summary sums `tests`, `failures`, `errors` and `skipped` over
   every `testsuite` element.

GitHub's run object does not expose `workflow_dispatch` inputs. The proof that
a run belongs to the candidate commit is therefore the run title: the trusted
workflow must set `run-name` to a string that contains
`${{ inputs.candidate_sha }}`. The workflow definition comes from the default
branch, so candidate code cannot change the title.

### D4. Status mapping

| Status | When |
| ------ | ---- |
| `passed` | trusted run completed, every required job `success`, JUnit artifact present and parsed with `tests > 0` and no failures or errors |
| `failed` | trusted run completed and a required job is missing or not `success`, or the JUnit artifact is missing, unreadable, empty, or reports failures or errors |
| `blocked` | no token; policy unreadable or invalid; dispatch answered 401, 403, 404 or 422, or any other non-2xx, or 2xx without a run id, or a transport error; the run is still `waiting` at the deadline (environment approval pending); an approval was rejected; the run fails the trust check |
| `timeout` | the run was still queued or in progress at the deadline |

`reason` is a short fixed string plus a status code or job name. It never
contains a response body or a header.

### D5. Record

`findings/ci_lane.json` in the spec workspace, written atomically with
`core.file_utils.write_json_atomic`:

```json
{
  "ci_run": {
    "status": "passed", "reason": "",
    "run_id": 123, "url": "https://github.com/o/r/actions/runs/123",
    "sha": "<candidate sha>", "workflow": "factory-verify.yml",
    "workflow_sha": "<default-branch head the workflow ran from>",
    "jobs": {"test": "success"},
    "junit": {"tests": 10, "failures": 0, "errors": 0, "skipped": 1, "files": 1}
  },
  "jobs_lane": {"allowed": true, "secrets": ["env:STAGING_PASSWORD"], "reason": ""}
}
```

The same `ci_run` object is merged into `status.json` under the key `ci_run`
with `agents.workspace_status.write_status_patch`, carried into the durable
job-state row's `result` by `verify_pipeline._record_terminal`, and rendered
as a `## CI-native lane` section at the top of `findings/triage_report.md`.
No existing key is reused: commit-status signals stay where they are.

Every evaluation fetches the policy and dispatches again. An earlier record
is never reused: the findings file is writable by the repository's build
steps, so a stored `passed` proves nothing.

The lane also keeps the current `ci_run` in process memory. The job-state row
is written from that copy, and the report prefers it over the file, so a
build step that rewrites `findings/ci_lane.json` or `status.json` cannot
change what the row says.

The durable job-state row gets `ci_run` only in verify-Job mode
(`TFACTORY_VERIFY_EXEC=kubejob`); the in-pod terminal writer
(`apps/web-server/server/services/agent_service.py`) passes no `result` and
is not changed. In-pod runs have the record in `status.json`,
`findings/ci_lane.json` and the report.

In this slice the record does not change `status.json`'s `status` or the
triage verdict (intent, open question 1).

### D6. Jobs lane gate

"Jobs lane" means the existing lanes that receive broker credentials through
`apps/backend/tools/runners/sandbox_credentials.py`. Lanes are chosen by
policy; TFactory never fails over by itself from a blocked CI run to
credentialed Jobs.

`jobs_lane.allowed` is true only when the policy lists `jobs` in `lanes` and
`jobs.secrets` is non-empty. Otherwise `allowed` is false with reason
`jobs lane not allowed by policy`.

The decision is held in the memory of the process that runs the evaluator,
not in the workspace. `sandbox_credentials.py` gets a module-level mapping
from the absolute spec directory path, symlinks not followed (owner decision
2026-12-22), to the allowed refs and one setter,
`set_jobs_lane_policy(spec_dir, refs)`. The lane calls it; both resolvers
consult it. The workspace is not an authorization boundary: the evaluator
runs the repository's `build:` steps as host subprocesses
(`apps/backend/tools/runners/build_runner.py:52-70`) between the lane and
credential resolution, and those could delete or rewrite a file.
`findings/ci_lane.json` is evidence only; no code reads it to decide about
credentials.

- no entry for the spec directory (flag off, not a GitHub spec, no policy, no
  `ci` lane): no restriction, today's behaviour;
- entry with an empty set (lane not allowed, or any fail-closed case in D2):
  both resolvers return empty credentials and log the reason;
- entry with refs: `resolve_test_target_credentials` keeps a spec only when
  every ref it carries (`ref`, and `username_ref` and `totp_ref` when set) is
  in the set, and `resolve_sandbox_credentials` resolves a cloud provider
  only when `cloud:<provider>` is in the set.

The entry lasts as long as an evaluation of the spec directory is running in
the process (owner decision 2026-12-22, replacing "the lane's first action
removes any entry"). It is removed when the last running evaluation of that
spec ends, whether it returns or raises, so a missing entry never stands for a
running evaluation that was restricted. The lane still removes a leftover
entry before the flag check and sets a new one only when the policy opts in or
a fail-closed case applies, but while evaluations of one spec overlap the
removal is ignored and a new allowlist is intersected with the one already set:
the second can narrow the first's restriction and never lift it. A later
evaluation that ends in "flag off", "no policy" or "no `ci` lane" runs without
a leftover grant or denial; an overlapping one runs under the restriction.

The hermetic unit lane and the egress opt-in keep their existing gates; this
gate is added on top of them.

### D7. One call site in the verify flow

`apps/backend/agents/evaluator.py`, in `run_evaluator`, directly after the
`halt_if_services_declared` early return and before the status moves to
`evaluating`: `await maybe_run_ci_native_lane(spec_dir)`. Both execution modes
pass through `run_evaluator` (the in-pod scheduler and the verify Job's
`run_verify_pipeline`), and the record exists before any lane resolves
credentials. `run_verify_pipeline` itself is used only when
`TFACTORY_VERIFY_EXEC=kubejob`, so wiring there would skip the default mode.

Two read-only consumers: `triager._render_and_write_report` prepends the
report section, and `verify_pipeline._record_terminal` adds `ci_run` to the
row's `result`.

The verify Job gets a curated environment
(`apps/backend/agents/verify_dispatch.py:210-260`,
`_SDK_PASSTHROUGH_ENV`). `TFACTORY_CI_NATIVE_LANE` and
`TFACTORY_CI_NATIVE_TIMEOUT_S` are added to that tuple as plain, non-secret
values; without them the flag would never reach the Job.

### D8. Documentation

A section in `guides/credentials.md` with the policy shape, the operator flag,
the token permissions (`actions: write` to dispatch, `actions: read` for runs
and artifacts, `contents: read` for the policy) and an example trusted
workflow: `workflow_dispatch` with a `candidate_sha` input, `run-name` that
contains it, checkout of that commit, a protected environment, a JUnit upload.
An entry under `## Unreleased` in `CHANGELOG.md`.

## Alternatives rejected

- **`git show <default-branch>:.factory.yml` in the local clone.** The verify
  Job works on a packed copy of the spec worktree; its remote-tracking refs
  may be absent or stale, which is the staleness #1404 removed from ingest
  (`task_control.py:635-642` asks `origin` itself for the same reason). The
  API read asks the host directly and needs no git credentials in the Job.
- **Wire at `run_verify_pipeline` (`verify_pipeline.py:68`).** Skips the
  default in-pod mode.
- **Find the run by listing runs** (by creation time, or by an id baseline
  plus the run title). Two verifies of the same commit could pick up each
  other's run. `return_run_details` returns the id of this dispatch.
- **Trust the run's `head_sha`.** It is the default-branch head, by design. It
  is recorded as `workflow_sha` and never compared to the candidate commit.
- **Fail open when the policy cannot be read.** A transient API error would
  hand broker credentials back to candidate code in a repository that opted
  out of exactly that.
- **Let a failed or blocked run change the verdict now.** Changes what every
  consumer of the completion event sees; left to the PR that closes #1649.
- **A new `TFactoryConfig` field in `.tfactory.yml`.** That file is read from
  the candidate worktree, which is the wrong trust source.
- **A dedicated token variable.** Needs a new forwarded secret in
  `verify_dispatch.py` and a chart value; left to the owner.

## Risks

- `GITHUB_TOKEN` in the backend may lack `actions: write` on an opted-in
  repository. Result: every run is `blocked` with `dispatch 403`. Visible in
  the report; no test failure is invented.
- A trusted workflow without `run-name` containing the commit fails the trust
  check: `blocked`. The guide states the requirement.
- `return_run_details` is a github.com API feature. A GitHub Enterprise Server
  that answers 204 gives `blocked`; Enterprise hosts are not supported in
  this slice anyway (fixed base URL).
- **Not closed by this slice:** repository identity (`provider`, `repo_slug`,
  `source_sha`) comes from `context/source.json` in the workspace, and the
  evaluator runs the candidate's `build:` commands on the host with write
  access to that workspace (`build_runner.py:52-81`). A build step could
  rewrite the file so that a later evaluation of the same spec skips the lane
  and its gate. The result is today's behaviour, not a new exposure, but the
  promise "Jobs credentials only where policy allows" does not hold against
  a malicious build step on a rerun. Closing it needs isolated build steps
  or a repository identity kept outside the workspace; both are outside
  #1649's first slice and need an owner decision.
- Every evaluation of an opted-in spec dispatches the workflow again,
  including reruns. That costs CI minutes.
- The gate lives in process memory. A code path that resolves credentials in
  another process than the one that ran `run_evaluator` would see no entry
  and apply today's behaviour. Both resolver call sites
  (`evaluator.py:624-641` and `evaluator.py:1971-1980`) run inside the
  evaluator process today.
- With the flag on, a GitHub repository the token cannot read gets a
  `blocked` record and no Jobs credentials, even if it never opted in. This
  is the fail-closed rule; the guide tells the operator.
- Rollback (owner decision 2026-12-22, PR #1824): with the flag off the
  triage report ignores `findings/ci_lane.json`, using the same flag check
  that decides whether the lane runs. A report already written keeps its
  text; one regenerated after switching the flag off has no CI section, so it
  no longer shows the real CI result of an earlier run. Accepted: a file the
  repository's build steps can write must not lead a report while the feature
  is off.
- `status.json` gains a key. Readers that copy the whole file forward it;
  none is known to reject unknown keys, and step 3's tests run the status and
  triager suites to confirm.
- Polling holds the evaluator for up to the timeout (30 minutes by default)
  on opted-in repositories.
- More than 100 jobs or artifacts in one run are not paged.
- No host is touched: no deploy, no cluster or chart change.

## Verification

- `tests/test_ci_native_lane.py` with `httpx.MockTransport`:
  dispatch sends the default branch as `ref` and never the candidate branch;
  the run is the one the dispatch answer names; a run whose title lacks the
  candidate commit, or that fails another trust check, is `blocked`; a missing required job is `failed`;
  a missing JUnit artifact is `failed`; pending and rejected environment
  approvals and a 403 or 404 on dispatch are `blocked`; no policy or no `ci`
  lane means no dispatch and no file; the flag off means no HTTP call;
  an unreadable policy is `blocked` and denies Jobs credentials; the artifact
  download carries no `Authorization` header; the token is absent from `repr`
  and from the written record.
- `tests/test_sandbox_credentials.py`: Jobs credentials are refused without
  named bindings; a test credential whose ref is not in the policy is
  dropped even when its name is unchanged; cloud providers are filtered by
  `cloud:<provider>`; no entry means today's behaviour; deleting
  `findings/ci_lane.json` does not lift the gate.
- No token, and a policy transport error, both end in empty credentials from
  both resolvers.
- `tests/test_verify_dispatch.py`: the two new variables reach the Job
  manifest. `tests/test_verify_pipeline.py`: `_record_terminal` with a spec
  directory puts `ci_run` into `result`.
- The trust check accepts `.github/workflows/x.yml@main` and rejects another
  ref suffix.
- A 404 on the policy file without a clean root listing is `blocked`, not
  "no policy".
- Two evaluations in one process: a grant from the first does not survive
  into a second that starts after it ended and finds no policy. When they
  overlap, the second never lifts the first's restriction, and the entry is
  gone once both ended, also when they raise (owner decision 2026-12-22).
- A rewritten `findings/ci_lane.json` does not change the job-state row.
- `pytest tests/test_ci_native_lane.py tests/test_verify_dispatch.py
  tests/test_sandbox_credentials.py` passes, plus the evaluator, triager and
  verify-pipeline suites touched by the wiring.
- `ruff check` and `ruff format --check` on the changed files; the repository
  pre-commit hooks pass without `--no-verify`.
- Not verified here: a real dispatch against GitHub. That needs an opted-in
  repository and a token with `actions: write`, which is an owner step.

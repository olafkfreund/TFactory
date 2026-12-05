---
status: draft
issue: 1649
spec: spec/2026-12-05-1649-ci-native-verify-lane.md
coders:
  1: claude # independent: new module and its own test file, no Deps
  2: claude # independent: one existing file and its own test file, no Deps
  3: claude # Deps 1 and 2 done; passes its own check alone
  4: claude # independent: documentation only, no Deps
tiers:
  1: "heavy — carries a token, dispatches org CI, parses untrusted artifacts"
  2: "heavy — decides whether broker secrets reach candidate code"
  3: "standard — three small call sites with a round-trip regression test"
  4: "light — documentation in two files, checked by the pre-commit hooks"
reviewers:
  - codex (plan) # Check the plan against the code before approval.
  - codex (diff) # Independent read of the diff against this plan.
files:
  - apps/backend/agents/ci_native_lane.py # new
  - apps/backend/tools/runners/sandbox_credentials.py
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/triager.py
  - apps/backend/agents/verify_pipeline.py
  - tests/test_ci_native_lane.py # new
  - tests/test_sandbox_credentials.py
  - guides/credentials.md
  - CHANGELOG.md
  - plan/2026-12-05-1649-ci-native-verify-lane.md
dependencies: []
---

# Plan: CI-native verify lane (GitHub first, opt-in)

Part of olafkfreund/TFactory#1649. The PR body says "Part of #1649" and must
not contain "Closes" or "Fixes" for it. Base branch: `dev`.

## Approved decisions (copied from the spec)

- **Two opt-ins, default off.** Operator: `TFACTORY_CI_NATIVE_LANE=1`.
  Repository: `.factory.yml` on the default branch lists `ci` in
  `verify.lanes`. Flag off: no HTTP call, no file. No policy file (404) or no
  `ci` lane: no dispatch, no file, today's behaviour.
- **Only GitHub.** The lane runs when `context/source.json` has `provider`
  `github` or no provider, a `repo_slug`, and a 40-hex `source_sha`. Otherwise
  it returns without doing anything.
- **Policy from the default branch through the API**, never from the local
  clone or the candidate worktree: `GET /repos/{repo}` for `default_branch`,
  then `GET /repos/{repo}/contents/.factory.yml?ref=<default_branch>` with
  `Accept: application/vnd.github.raw+json`. `yaml.safe_load`, 64 KiB cap.
  Only the top-level `verify` key is read:

  ```yaml
  verify:
    lanes: [ci, jobs]            # subset of {ci, jobs}
    ci:
      workflow: factory-verify.yml   # ^[A-Za-z0-9._-]+\.ya?ml$
      required_jobs: [test]          # non-empty list of exact job names
      junit_artifact: junit          # non-empty artifact name
    jobs:
      secrets: [staging-login, aws]  # list of names
  ```

- **Fail closed once the flag is on.** No token, a policy read that is not 200
  or 404, a transport error, unparseable YAML, or `ci` listed with an invalid
  `ci` block: the record is `blocked` and the Jobs lane gets no credentials.
- **Dispatch** `POST /repos/{repo}/actions/workflows/{workflow}/dispatches`
  with `{"ref": <default_branch>, "inputs": {"candidate_sha": <source_sha>}}`.
  The candidate branch name is never sent.
- **Run identity.** Before dispatch, read the highest existing run id of the
  workflow (`.../runs?per_page=1`, 0 when none). After dispatch, poll
  `.../runs?event=workflow_dispatch&branch=<default_branch>&per_page=20` for
  the lowest id above that baseline whose `display_title` contains the
  candidate commit. GitHub does not expose dispatch inputs on a run, so the
  trusted workflow must set `run-name` to include
  `${{ inputs.candidate_sha }}`. Bound: 120 s.
- **Poll** `GET /repos/{repo}/actions/runs/{id}` until `status` is
  `completed`. Bound: `TFACTORY_CI_NATIVE_TIMEOUT_S`, default 1800; interval
  15 s.
- **Trust check** on the final run object: `path` equals
  `.github/workflows/{workflow}`, `head_branch` equals the default branch,
  `event` equals `workflow_dispatch`, `display_title` contains the candidate
  commit. The run's `head_sha` is the default-branch head; it is stored as
  `workflow_sha` and never compared to the candidate commit.
- **Approvals.** When the run did not conclude `success`,
  `GET .../runs/{id}/approvals`; an entry with `state` `rejected` gives
  `blocked`.
- **Jobs.** `GET .../runs/{id}/jobs?filter=latest&per_page=100`. Every
  required job must be present with conclusion `success`.
- **JUnit.** `GET .../runs/{id}/artifacts?per_page=100`; the artifact named
  `junit_artifact`; refuse above 20 MiB; `GET
  /repos/{repo}/actions/artifacts/{artifact_id}/zip` answers 302; fetch its
  `Location` with a second client that has no `Authorization` header, requires
  `https`, does not follow redirects and stops reading at 20 MiB. Parse at
  most 50 `.xml` members, each at most 5 MiB uncompressed, with
  `agents.safe_xml.fromstring`. Sum `tests`, `failures`, `errors`, `skipped`
  over every `testsuite` element.
- **Statuses.**

  | Status | When |
  | ------ | ---- |
  | `passed` | trusted run completed, every required job `success`, JUnit present and parsed, `tests > 0`, no failures or errors |
  | `failed` | trusted run completed and a required job is missing or not `success`, or JUnit is missing, unreadable, empty, or reports failures or errors |
  | `blocked` | no token; policy unreadable or invalid; dispatch not 2xx (401, 403, 404, 422, others) or transport error; run still `waiting` at the deadline; an approval rejected; trust check failed |
  | `timeout` | no run for the candidate commit within 120 s; run still queued or in progress at the deadline |

  `reason` is a fixed short string plus a status code or a job name. Never a
  response body, header or URL with a query string.
- **Record** `findings/ci_lane.json`, written with
  `core.file_utils.write_json_atomic`:

  ```json
  {
    "ci_run": {
      "status": "passed", "reason": "",
      "run_id": 123, "url": "https://github.com/o/r/actions/runs/123",
      "sha": "<candidate sha>", "workflow": "factory-verify.yml",
      "workflow_sha": "<run head_sha>",
      "jobs": {"test": "success"},
      "junit": {"tests": 10, "failures": 0, "errors": 0, "skipped": 1, "files": 1}
    },
    "jobs_lane": {"allowed": true, "secrets": ["staging-login"], "reason": ""}
  }
  ```

  Fields that are unknown are `null` (`run_id`, `url`, `workflow_sha`,
  `junit`) or `{}` (`jobs`). The same `ci_run` object goes into `status.json`
  under `ci_run`, into the durable job-state row's `result`, and into the
  triage report. No existing key is reused; commit-status signals are not
  touched.
- **Rerun.** When `findings/ci_lane.json` already holds `ci_run.status`
  `passed` for the same `sha`, it is kept and nothing is dispatched.
- **Verdict.** The record does not change `status.json`'s `status` or the
  triage verdict in this slice.
- **Jobs lane gate.** `jobs_lane.allowed` is true only when the policy lists
  `jobs` and `jobs.secrets` is non-empty; otherwise false with reason
  `jobs lane not allowed by policy`. Both resolvers in
  `sandbox_credentials.py` read the file from the `spec_dir` they already
  receive: absent file or `spec_dir` `None` means no restriction; unreadable
  file or `allowed` false means empty credentials; `allowed` true keeps only
  the test credentials whose `name` is listed and only the cloud providers
  whose name is listed. The existing hermetic-lane and egress gates stay.
- **One call site**: `run_evaluator`, after the services gate.

## Steps

1. `apps/backend/agents/ci_native_lane.py` (new) and
   `tests/test_ci_native_lane.py` (new): the lane, without any wiring.
   - Public surface, used by later steps:
     `async def maybe_run_ci_native_lane(spec_dir: Path, *, transport: httpx.AsyncBaseTransport | None = None, sleep=asyncio.sleep) -> dict | None`
     (returns the written document, or `None` when it did nothing; never
     raises), `def read_ci_run(spec_dir: Path) -> dict | None` (the `ci_run`
     object from `findings/ci_lane.json`, `None` when absent or unreadable),
     `def report_section(spec_dir: Path) -> str` (Markdown starting with
     `## CI-native lane`, empty string when there is no record).
   - Order inside `maybe_run_ci_native_lane`: flag check
     (`os.environ.get("TFACTORY_CI_NATIVE_LANE") == "1"`); read
     `context/source.json`; GitHub and `repo_slug` and 40-hex `source_sha`
     checks; rerun reuse; token from `os.environ["GITHUB_TOKEN"]`; policy
     fetch and validation; then the sequence in the decisions above; write
     `findings/ci_lane.json`; `write_status_patch(spec_dir, "ci_native_lane",
     ci_run=<record>)` from `agents.workspace_status`.
   - The client: a `@dataclass` with `_token: str = field(repr=False)`,
     `_base_url = "https://api.github.com"`, `_transport`, and an
     `httpx.AsyncClient` built exactly like
     `apps/backend/runners/github/providers/http_github_provider.py:131-146`
     (`follow_redirects=False`, 10 s timeout, the three headers). The artifact
     `Location` fetch uses a separate `httpx.AsyncClient(transport=...,
     follow_redirects=False)` with no default headers.
   - Wrap the whole body in one `try/except Exception` that records `blocked`
     with reason `lane error: <ExceptionClassName>` (class name only) when the
     policy had already opted in, and returns `None` otherwise. A
     `status.json` patch failure is logged and does not undo the file.
   - Tests, all with `httpx.MockTransport`, `sleep` replaced by a no-op
     coroutine, a `tmp_path` spec dir holding `context/source.json` and
     `status.json`, and `monkeypatch.setenv`:
     1. flag unset: the transport handler is never called, no file;
     2. policy 404, and policy without `ci` in lanes: no `POST`, no file;
     3. happy path: the `POST` body's `ref` is the default branch, the
        candidate branch name (`source_branch` in `source.json`) appears in no
        request URL or body, `inputs.candidate_sha` is `source_sha`, status
        `passed`, the record has every field above, `status.json` has
        `ci_run`;
     4. a new run whose `display_title` holds a different commit is not
        accepted: `timeout`, reason `no run for candidate sha`;
     5. the final run object has another `path` or `head_branch`: `blocked`;
     6. required job absent, and required job `failure`: `failed`;
     7. JUnit artifact absent: `failed`; JUnit with `failures="1"`: `failed`;
     8. dispatch 403 and 404: `blocked`, no run lookups after the `POST`;
     9. run `waiting` until the deadline: `blocked`; approvals with
        `rejected`: `blocked`;
     10. policy read 500, and invalid YAML: `blocked` and
         `jobs_lane.allowed` false;
     11. policy lists `ci` only: `jobs_lane.allowed` false, reason
         `jobs lane not allowed by policy`; `[ci, jobs]` with
         `secrets: [a]`: allowed with `["a"]`; `jobs` with empty `secrets`:
         not allowed;
     12. the artifact `Location` request has no `Authorization` header and an
         `http://` location is refused (`failed`, JUnit unreadable);
     13. the token string is absent from `repr(client)` and from the text of
         `findings/ci_lane.json`;
     14. rerun with an existing `passed` record for the same `sha`: handler
         never called;
     15. `report_section` returns `""` without a record and names the status,
         run URL, jobs and JUnit counts with one.
   → verify by
   `cd apps/backend && env -u PYTHONPATH PYTHONPATH=. .venv/bin/python -m pytest ../../tests/test_ci_native_lane.py -q`
   (all pass) and `ruff check` plus `ruff format --check` on both files.
   Deps: none
   Traps: the repository security gate rejects `xml.etree` (ruff S314; see
   `apps/backend/agents/nix_env.py:1425-1430`), so parse only through
   `agents.safe_xml.fromstring`. `agents.safe_xml` qualifies namespaced tags
   as `{uri}local`; match `testsuite` on the local name. Read the zip from
   `io.BytesIO` with `zipfile`, check `ZipInfo.file_size` before reading a
   member, never extract to disk. `tests/pytest.ini` sets
   `asyncio_mode = auto`: write `async def test_...` without a marker. Run
   pytest as shown; the bare `.venv/bin/pytest` script fails when the shell
   exports a Nix `PYTHONPATH`. Lazy imports inside functions follow the
   house style (`# noqa: PLC0415`). Do not import anything from
   `apps/web-server`. Do not log the token, headers or response bodies.
   `status.json` must already exist for `write_status_patch`; in tests write
   `{"status": "generated"}` first.

2. `apps/backend/tools/runners/sandbox_credentials.py:53-102,135-194` and
   `tests/test_sandbox_credentials.py`: the Jobs lane gate.
   - Add a private helper `_policy_allowed_names(spec_dir) -> set[str] | None`
     next to `_CLOUD_PROVIDERS` (line 26): `None` when `spec_dir` is `None` or
     `<spec_dir>/findings/ci_lane.json` does not exist; `set()` when the file
     cannot be read or parsed, `jobs_lane` is not a mapping, or
     `jobs_lane.allowed` is not exactly `True`; otherwise the set of strings
     in `jobs_lane.secrets`.
   - `resolve_sandbox_credentials`: after the hermetic return at line 70-71,
     call the helper. `set()`: log
     `"jobs lane not allowed by policy; no sandbox credentials"` at INFO and
     return `SandboxCredentials()` before the broker is built. A non-empty
     set: in the loop at line 88, skip providers not in the set.
   - `resolve_test_target_credentials`: after line 154, when the helper
     returns a set, keep only specs whose `name` is in it; the existing
     `not specs` return at line 155 then covers the denied case.
   - Tests added to `tests/test_sandbox_credentials.py`, reusing its
     `_FakeBroker` and egress monkeypatches: file absent gives the same
     result as today; `allowed: false` gives empty credentials and the broker
     is never constructed; `allowed: true, secrets: ["aws"]` resolves `aws`
     only; a corrupt file gives empty credentials; test-target specs are
     filtered by `name`; `spec_dir=None` is unrestricted.
   → verify by
   `cd apps/backend && env -u PYTHONPATH PYTHONPATH=. .venv/bin/python -m pytest ../../tests/test_sandbox_credentials.py ../../tests/test_evaluator_test_creds.py -q`
   (all pass, the five existing tests unchanged) and `ruff check` on both
   files.
   Deps: none
   Traps: both resolvers are documented as never raising; the helper must
   catch `OSError` and `ValueError` and return `set()`. `spec_dir` arrives as
   `Path | str | None`. Do not import `agents.ci_native_lane` here (`tools`
   must not depend on `agents`); the path `findings/ci_lane.json` is written
   out in both modules and step 3's round-trip test keeps them in agreement.
   Do not change `config_to_credential_specs` or the `store:` handling.

3. Wiring, three call sites, plus two tests appended to
   `tests/test_ci_native_lane.py`.
   - `apps/backend/agents/evaluator.py:4526-4528`: after the
     `halt_if_services_declared` return and before the `try:` that sets
     `evaluating`, add a lazy import and
     `await maybe_run_ci_native_lane(spec_dir)`.
   - `apps/backend/agents/triager.py:1491-1502` (`_render_and_write_report`):
     after the verification-claim block and before
     `triage_report.md` is written, prepend
     `ci_native_lane.report_section(spec_dir)` to `report_md` when it is not
     empty, inside the same kind of `try/except Exception` the claim header
     uses.
   - `apps/backend/agents/verify_pipeline.py:166-169` (`_record_terminal`):
     inside the existing `if spec_dir is not None:`, set
     `result["ci_run"] = read_ci_run(spec_dir)` when it is not `None`.
   - Tests: (a) round trip: run the lane with a policy that lists only `ci`
     on a `tmp_path` spec dir, then call `resolve_sandbox_credentials` with
     that `spec_dir`, `network="host"` and egress monkeypatched on, and assert
     empty credentials with the broker never built; (b)
     `_render_and_write_report`'s output: with a record,
     `findings/triage_report.md` contains `## CI-native lane`; without one it
     does not. If calling `_render_and_write_report` directly needs more than
     its positional report inputs, test `report_section` plus a source check
     that the triager calls it, and record that under `## Deviations`.
   → verify by
   `cd apps/backend && env -u PYTHONPATH PYTHONPATH=. .venv/bin/python -m pytest ../../tests/test_ci_native_lane.py ../../tests/test_verify_dispatch.py ../../tests/test_sandbox_credentials.py ../../tests/test_verify_pipeline.py ../../tests/test_triage_report.py ../../tests/test_triager.py ../../tests/test_evaluator.py -q`
   (all pass).
   Deps: 1, 2
   Traps: with the flag unset `maybe_run_ci_native_lane` returns before any
   I/O, so the existing evaluator tests must pass unchanged; if one fails,
   the early return is wrong, do not patch the test. `run_evaluator` carries
   `# noqa: PLR0915`; add no branch there, one awaited call only. Other teams
   are editing `evaluator.py`, `triager.py` and `verify_pipeline.py` in this
   wave: keep each hunk to the lines named, and rebase on `origin/dev` before
   pushing. Do not touch `run_verify_pipeline` (`verify_pipeline.py:68`); the
   spec rejected that call site because the in-pod mode never reaches it.
   After the code change run `graphify update .` only if `graphify-out/`
   exists in the worktree (it does not on `dev`).

4. `guides/credentials.md:131-132` and `CHANGELOG.md:11-12`: documentation.
   - New section `## CI-native verify lane (#1649)` between "Sandbox
     credential injection (#73)" and "Workload-identity federation (#74)":
     what it is for, the two opt-ins, the policy shape, the four statuses,
     the Jobs lane rule, the token permissions (`actions: write`,
     `actions: read`, `contents: read`), the statement that TFactory never
     reads or copies CI secrets, and this example workflow:

     ```yaml
     # .github/workflows/factory-verify.yml on the default branch
     name: factory-verify
     run-name: factory-verify ${{ inputs.candidate_sha }}
     on:
       workflow_dispatch:
         inputs:
           candidate_sha:
             description: Commit to verify
             required: true
             type: string
     permissions:
       contents: read
     jobs:
       test:
         runs-on: ubuntu-latest
         environment: factory-verify   # protection rules decide who may run
         steps:
           - uses: actions/checkout@v4
             with:
               ref: ${{ inputs.candidate_sha }}
               persist-credentials: false
           - run: make test-junit      # writes junit.xml
           - uses: actions/upload-artifact@v4
             if: always()
             with:
               name: junit
               path: junit.xml
     ```

     State that `run-name` must contain the input, and that GitLab is not
     supported yet.
   - `CHANGELOG.md`: under the first `## Unreleased` (line 11) add
     `### Added` with one bullet naming the lane, the flag and "Part of
     #1649".
   → verify by `git diff --check` and the pre-commit hooks on commit
   (`trailing-whitespace`, `end-of-file-fixer`).
   Deps: none
   Traps: `CHANGELOG.md` has three `## Unreleased` headings (lines 11, 1970,
   2375); edit only the first. The example is documentation, not a workflow
   of this repository: do not add a file under `.github/workflows/`. Keep
   lines within the guide's existing width.

## Post-merge

1. Nothing is deployed by this plan. The feature stays off until the owner
   sets `TFACTORY_CI_NATIVE_LANE=1` for the backend and the verify Job, which
   is a chart or factory-gitops change the owner makes.
2. Owner step before first use: give the backend's `GITHUB_TOKEN`
   `actions: write` on an opted-in repository, add `.factory.yml` and the
   trusted workflow there, and run one verify to confirm a real dispatch.

## Tests

From `apps/backend`:

```
env -u PYTHONPATH PYTHONPATH=. .venv/bin/python -m pytest \
  ../../tests/test_ci_native_lane.py ../../tests/test_verify_dispatch.py \
  ../../tests/test_sandbox_credentials.py ../../tests/test_evaluator_test_creds.py \
  ../../tests/test_verify_pipeline.py ../../tests/test_triage_report.py \
  ../../tests/test_triager.py ../../tests/test_evaluator.py -q
```

Expected: all pass, no existing test edited. `ruff check` and
`ruff format --check` clean on the changed Python files. Commits go through
the pre-commit hooks; never `--no-verify`.

## Rollback

Unset `TFACTORY_CI_NATIVE_LANE` (the default): the code path is dead. To
remove the code, revert the PR's merge commit; no data migration, no stored
state outside per-spec `findings/ci_lane.json` files, which nothing reads once
the code is gone.

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.

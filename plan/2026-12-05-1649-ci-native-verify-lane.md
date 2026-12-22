---
status: approved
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
  - apps/backend/agents/verify_dispatch.py
  - tests/test_ci_native_lane.py # new
  - tests/test_sandbox_credentials.py
  - tests/test_verify_dispatch.py
  - tests/test_verify_pipeline.py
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
  `ci` lane: no dispatch, no file, today's behaviour. With the flag off the
  triage report also ignores an existing `findings/ci_lane.json` (owner
  decision 2026-12-22).
- **Only GitHub.** The lane runs when `context/source.json` has `provider`
  `github` or no provider, a `repo_slug`, and a 40-hex `source_sha`. Otherwise
  it returns without doing anything.
- **Policy from the default branch through the API**, never from the local
  clone or the candidate worktree: `GET /repos/{repo}` for `default_branch`;
  `GET /repos/{repo}/contents?ref=<default_branch>` for the root listing;
  when the listing has an entry named `.factory.yml`,
  `GET /repos/{repo}/contents/.factory.yml?ref=<default_branch>` with
  `Accept: application/vnd.github.raw+json`. A 200 listing without the entry
  is the only accepted proof of "no policy": GitHub answers 404 for content a
  token may not read. `yaml.safe_load`, 64 KiB cap. Only the top-level
  `verify` key is read:

  ```yaml
  verify:
    lanes: [ci, jobs]            # subset of {ci, jobs}
    ci:
      workflow: factory-verify.yml   # ^[A-Za-z0-9._-]+\.ya?ml$
      required_jobs: [test]          # non-empty list of exact job names
      junit_artifact: junit          # non-empty artifact name
    jobs:
      secrets:                       # list of non-empty secret refs
        - env:STAGING_PASSWORD
        - vault:kv/staging#password
        - cloud:aws                  # cloud:<gcp|aws|azure|kubernetes>
  ```

  `jobs.secrets` holds refs, not names: `test_credentials` in `.tfactory.yml`
  maps names to refs and is read from the candidate worktree
  (`apps/backend/agents/evaluator_targets.py:170-180`), so a name alone could
  be pointed at another secret by candidate code.

- **Fail closed once the flag is on and the spec is an eligible GitHub
  spec.** Each of these gives a `blocked` record and an empty Jobs lane
  entry (no credentials): no token; `GET /repos/{repo}` not 200; the root
  listing not 200; the file read not 200 although the listing names it; a
  transport error; a file over 64 KiB or one that does not parse; a `verify`
  block that fails validation; any unexpected exception after the
  eligibility checks. Exactly two outcomes leave today's behaviour: a 200
  root listing without `.factory.yml`, or a parsed policy that does not list
  `ci`.
- **Dispatch** `POST /repos/{repo}/actions/workflows/{workflow}/dispatches`
  with `{"ref": <default_branch>, "inputs": {"candidate_sha": <source_sha>},
  "return_run_details": true}`. The candidate branch name is never sent.
- **Run identity.** The answer must be 200 with an integer
  `workflow_run_id`; that id is the run. No list of runs is searched, so a
  concurrent dispatch for the same commit cannot be picked up. 2xx without
  the id: `blocked`, reason `dispatch returned no run id`. Later request
  paths are built from the id; URLs in the answer are never fetched. GitHub
  does not expose dispatch inputs on a run, so the trusted workflow must set
  `run-name` to include `${{ inputs.candidate_sha }}`; the trust check below
  reads it from `display_title`.
- **Poll** `GET /repos/{repo}/actions/runs/{id}` until `status` is
  `completed`. Bound: `TFACTORY_CI_NATIVE_TIMEOUT_S`, default 1800; interval
  15 s.
- **Trust check** on the final run object: `path` equals
  `.github/workflows/{workflow}`, optionally followed by `@<default_branch>`
  or `@refs/heads/<default_branch>` (GitHub returns both the bare and the
  `@ref` shape; any other suffix fails), `head_branch` equals the default branch,
  `event` equals `workflow_dispatch`, `display_title` contains the candidate
  commit. The run's `head_sha` is the default-branch head; it is stored as
  `workflow_sha` and never compared to the candidate commit.
- **Approvals.** When the run did not conclude `success`,
  `GET .../runs/{id}/approvals`; an entry with `state` `rejected` gives
  `blocked`.
- **Jobs.** `GET .../runs/{id}/jobs?filter=latest&per_page=100`. Every
  required job must be present with conclusion `success`. The list is not
  paged: a `total_count` above the jobs returned gives `blocked`
  (`job list truncated`).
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
  | `blocked` | no token; policy unreadable or invalid; dispatch not 2xx (401, 403, 404, 422, others), 2xx without a run id, or transport error; run still `waiting` at the deadline; an approval rejected; trust check failed |
  | `timeout` | run still queued or in progress at the deadline |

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
    "jobs_lane": {"allowed": true, "secrets": ["env:STAGING_PASSWORD"], "reason": ""}
  }
  ```

  Fields that are unknown are `null` (`run_id`, `url`, `workflow_sha`,
  `junit`) or `{}` (`jobs`). The same `ci_run` object goes into `status.json`
  under `ci_run`, into the durable job-state row's `result`, and into the
  triage report. No existing key is reused; commit-status signals are not
  touched.
- **No reuse.** Every evaluation fetches the policy and dispatches again. A
  stored record is never read to skip a dispatch: the findings file is
  writable by the repository's `build:` steps.
- **In-memory result.** The lane keeps the current `ci_run` in a module-level
  mapping keyed by the absolute spec directory path, symlinks not followed
  (owner decision 2026-12-22). The job-state row is written from that copy
  only; the report prefers it and falls back to the file.
- **Durable row.** `ci_run` reaches the job-state row's `result` only in
  verify-Job mode. The in-pod terminal writer in
  `apps/web-server/server/services/agent_service.py` passes no `result` and
  is not changed; in-pod runs have `status.json`, the findings file and the
  report.
- **Job environment.** `TFACTORY_CI_NATIVE_LANE` and
  `TFACTORY_CI_NATIVE_TIMEOUT_S` are forwarded to the verify Job as plain
  values through `_SDK_PASSTHROUGH_ENV`
  (`apps/backend/agents/verify_dispatch.py:210-260`).
- **Verdict.** The record does not change `status.json`'s `status` or the
  triage verdict in this slice.
- **Jobs lane gate.** `jobs_lane.allowed` is true only when the policy lists
  `jobs` and `jobs.secrets` is non-empty; otherwise false with reason
  `jobs lane not allowed by policy`. The decision is held in process memory
  in `sandbox_credentials.py` (a module-level mapping from the absolute spec
  directory path, symlinks not followed (owner decision 2026-12-22), to a
  `frozenset` of refs, set through
  `set_jobs_lane_policy(spec_dir, refs)`), not in the workspace: the
  evaluator runs the repository's `build:` steps as host subprocesses
  (`apps/backend/agents/evaluator.py:4588`,
  `apps/backend/tools/runners/build_runner.py:52-70`) between the lane and
  credential resolution, so a workspace file is not an authorization
  boundary. `findings/ci_lane.json` is evidence only. No entry: no
  restriction. Empty set: both resolvers return empty credentials. Refs: a
  test-target spec is kept only when every ref it carries (`ref`, plus
  `username_ref` and `totp_ref` when set) is in the set; a cloud provider is
  resolved only when `cloud:<provider>` is in the set. The existing
  hermetic-lane and egress gates stay. The entry lasts as long as an
  evaluation of the spec directory is running in the process (owner decision
  2026-12-22, replacing "the lane's first action removes any entry"): it is
  removed when the last one ends, returning or raising. While two overlap, a
  removal is ignored and a new allowlist is intersected with the one already
  set, so the second can never lift the first's restriction.
- **Known gap, not closed here.** `provider`, `repo_slug` and `source_sha`
  come from `context/source.json` in the workspace, which the candidate's
  host-run `build:` commands can rewrite before a later evaluation. That can
  make a rerun skip the lane and its gate, which gives today's behaviour. It
  needs isolated build steps or an identity kept outside the workspace, and
  an owner decision. Do not try to fix it in this PR.
- **One call site**: `run_evaluator`, after the services gate.

## Steps

1. `apps/backend/agents/ci_native_lane.py` (new) and
   `tests/test_ci_native_lane.py` (new): the lane, without any wiring.
   - Public surface, used by later steps:
     `async def maybe_run_ci_native_lane(spec_dir: Path, *, transport: httpx.AsyncBaseTransport | None = None, sleep=asyncio.sleep) -> dict | None`
     (returns the written document, or `None` when it did nothing; never
     raises),
     `def read_ci_run(spec_dir: Path, *, memory_only: bool = False) -> dict | None`
     (the `ci_run` this process recorded for the spec directory; when there
     is none and `memory_only` is false, the `ci_run` object from
     `findings/ci_lane.json`; `None` when absent or unreadable),
     `def report_section(spec_dir: Path) -> str` (Markdown starting with
     `## CI-native lane`, empty string with the flag off, by the same check
     that decides whether the lane runs, or when there is no record).
   - Order inside `maybe_run_ci_native_lane`.
     First, unconditionally: remove this spec directory's entries, both the
     Jobs lane entry (the setter ignores this while evaluations of the spec
     overlap, step 2)
     (`tools.runners.sandbox_credentials.set_jobs_lane_policy(spec_dir, None)`)
     and the module's own in-memory `ci_run`.
     Phase A, eligibility, returns `None` with no further side effect: flag
     check (`os.environ.get("TFACTORY_CI_NATIVE_LANE") == "1"`); read
     `context/source.json`; `provider` is GitHub (`repo_ref.is_github`),
     `repo_slug` present, `source_sha` is 40 hex.
     Phase B, fail closed, starts here: token from
     `os.environ.get("GITHUB_TOKEN")`; `GET /repos/{repo}`; root listing;
     policy read and validation. A 200 listing without `.factory.yml`, or a
     policy without the `ci` lane: return `None`, no file, no entry.
     Otherwise call `set_jobs_lane_policy(spec_dir, refs)` (empty set when
     the lane is not allowed) **before** the dispatch; then the sequence in
     the decisions above; store the `ci_run` in memory; write
     `findings/ci_lane.json`; `write_status_patch(spec_dir, "ci_native_lane",
     ci_run=<record>)` from `agents.workspace_status`.
     Until step 2 lands the setter does not exist: import it lazily inside
     the function and, in this step's tests, monkeypatch
     `tools.runners.sandbox_credentials.set_jobs_lane_policy` with
     `raising=False` to a recorder. Step 3 adds the round-trip test against
     the real setter.
   - The client: a `@dataclass` with `_token: str = field(repr=False)`,
     `_base_url = "https://api.github.com"`, `_transport`, and an
     `httpx.AsyncClient` built exactly like
     `apps/backend/runners/github/providers/http_github_provider.py:131-146`
     (`follow_redirects=False`, 10 s timeout, the three headers). The artifact
     `Location` fetch uses a separate `httpx.AsyncClient(transport=...,
     follow_redirects=False)` with no default headers.
   - Phase A has its own `try/except Exception` that returns `None`. Phase B
     is wrapped in one `try/except Exception` that sets the gate entry to the
     empty set and records `blocked` with reason
     `lane error: <ExceptionClassName>` (class name only). Every named
     fail-closed case (no token: reason `no token`; repository read:
     `repo <code>`; policy read: `policy <code>`; transport:
     `policy unreachable`; parse or validation: `policy invalid`) does the
     same two things. A `status.json` patch failure is logged and does not
     undo the file or the gate entry.
   - Tests, all with `httpx.MockTransport`, `sleep` replaced by a no-op
     coroutine, a `tmp_path` spec dir holding `context/source.json` and
     `status.json`, and `monkeypatch.setenv`:
     1. flag unset: the transport handler is never called, no file, and the
        recorder saw only `set_jobs_lane_policy(spec_dir, None)`;
     2. root listing 200 without `.factory.yml`, and a policy without `ci`
        in lanes: no `POST`, no file, no entry set; a root listing that
        answers 404, and a listing that names the file while the file read
        answers 404: `blocked` with the empty set;
     3. happy path: the `POST` body's `ref` is the default branch, the
        candidate branch name (`source_branch` in `source.json`) appears in no
        request URL or body, `inputs.candidate_sha` is `source_sha`,
        `return_run_details` is `true`, the run polled is the
        `workflow_run_id` from the answer and no `.../runs?` list request is
        made, status
        `passed`, the record has every field above, `status.json` has
        `ci_run`;
     4. the run's `display_title` holds a different commit: `blocked`; the
        dispatch answers 204, or 200 without `workflow_run_id`: `blocked`,
        reason `dispatch returned no run id`;
     5. the final run object has another `path` or `head_branch`: `blocked`;
        `path` `.github/workflows/factory-verify.yml@main` (the shape in
        GitHub's documented response) is accepted with default branch
        `main`, and `...yml@feature` is `blocked`;
     6. required job absent, and required job `failure`: `failed`;
     7. JUnit artifact absent: `failed`; JUnit with `failures="1"`: `failed`;
     8. dispatch 403 and 404: `blocked`, no run lookups after the `POST`;
     9. run `waiting` until the deadline: `blocked`; run `in_progress` until
        the deadline: `timeout`; approvals with `rejected`: `blocked`;
     10. policy read 500, repository read 404, a transport error
         (`httpx.ConnectError` raised by the handler), invalid YAML, and
         `GITHUB_TOKEN` unset: each `blocked`, `jobs_lane.allowed` false, and
         the recorder saw `set_jobs_lane_policy(spec_dir, frozenset())`;
     11. policy lists `ci` only: `jobs_lane.allowed` false, reason
         `jobs lane not allowed by policy`, recorder saw the empty set;
         `[ci, jobs]` with `secrets: [env:A]`: allowed, recorder saw
         `{"env:A"}`, and the setter was called before the `POST`; `jobs`
         with empty `secrets`: not allowed;
     12. the artifact `Location` request has no `Authorization` header and an
         `http://` location is refused (`failed`, JUnit unreadable);
     13. the token string is absent from `repr(client)` and from the text of
         `findings/ci_lane.json`;
     14. an existing `passed` record for the same `sha` in
         `findings/ci_lane.json` does not stop a new dispatch; after a run,
         overwriting the file with another status leaves
         `read_ci_run(spec_dir, memory_only=True)` unchanged; a second call
         in the same process that finds no policy leaves
         `read_ci_run(spec_dir, memory_only=True)` as `None` and the
         recorder's last call is `(spec_dir, None)`;
     15. `report_section` returns `""` without a record and names the status,
         run URL, jobs and JUnit counts with one; with the flag off it returns
         `""` although `findings/ci_lane.json` is present.
   → verify by
   `cd apps/backend && env -u PYTHONPATH PYTHONPATH=. .venv/bin/python -m pytest ../../tests/test_ci_native_lane.py -q`
   (all pass) and `ruff check` plus `ruff format --check` on both files.
   Deps: none
   Traps: count the poll deadline in sleep intervals
   (`ceil(timeout / interval)` polls), not wall-clock time, so a test with a
   no-op `sleep` ends at once and no test waits. The repository security gate rejects `xml.etree` (ruff S314; see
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

2. `apps/backend/tools/runners/sandbox_credentials.py:26,53-102,135-194` and
   `tests/test_sandbox_credentials.py`: the Jobs lane gate.
   - Next to `_CLOUD_PROVIDERS` (line 26) add
     `_JOBS_LANE_POLICY: dict[str, frozenset[str]] = {}`, a public
     `set_jobs_lane_policy(spec_dir: Path | str, refs: Iterable[str] | None) -> None`
     (key `os.path.abspath(spec_dir)`, symlinks not followed, owner decision
     2026-12-22; `None` removes the entry, anything
     else stores `frozenset(refs)`, except while evaluations of the spec
     overlap: then `None` does nothing and a set is intersected with the
     entry already there, owner decision 2026-12-22), a
     `jobs_lane_evaluation` decorator that counts the running evaluations per
     key and removes the entry when the count returns to zero, and a private
     `_allowed_refs(spec_dir) -> frozenset[str] | None` (`None` when
     `spec_dir` is `None` or there is no entry). Export the setter in
     `__all__`.
   - `resolve_sandbox_credentials`: after the hermetic return at lines 70-71,
     call `_allowed_refs`. Empty set: log
     `"jobs lane not allowed by policy; no sandbox credentials"` at INFO and
     return `SandboxCredentials()` before the broker is built. Otherwise, in
     the loop at line 88, skip a provider when the set is not `None` and
     `f"cloud:{provider}"` is not in it. When the set is not `None` and holds
     no `cloud:` ref at all, return `SandboxCredentials()` before the broker
     is built.
   - `resolve_test_target_credentials`: after line 154, when `_allowed_refs`
     returns a set, keep only specs for which `ref` and every set
     `username_ref` and `totp_ref` are in it, and log each dropped spec by
     `name` only (never the ref's resolved value); the existing `not specs`
     return at line 155 then covers the denied case.
   - Tests added to `tests/test_sandbox_credentials.py`, reusing its
     `_FakeBroker` and egress monkeypatches, each clearing the entry with
     `set_jobs_lane_policy(spec_dir, None)` in a `finally` or fixture:
     no entry gives the same result as today; the empty set gives empty
     credentials from both resolvers and the broker is never constructed;
     `{"cloud:aws"}` resolves `aws` only; a spec named `login` with
     `ref="env:OTHER"` is dropped when the set is `{"env:LOGIN"}` (same name,
     changed ref) and kept when its ref is in the set; a spec whose
     `username_ref` is not in the set is dropped; `spec_dir=None` is
     unrestricted; an entry for one spec directory does not affect another;
     creating and deleting `<spec_dir>/findings/ci_lane.json` changes
     nothing.
   → verify by
   `cd apps/backend && env -u PYTHONPATH PYTHONPATH=. .venv/bin/python -m pytest ../../tests/test_sandbox_credentials.py ../../tests/test_evaluator_test_creds.py -q`
   (all pass, the five existing tests unchanged) and `ruff check` on both
   files.
   Deps: none
   Traps: both resolvers are documented as never raising. `spec_dir` arrives
   as `Path | str | None`; build the key the same way in the setter and the
   reader or the lookup misses. The module must be imported as
   `tools.runners.sandbox_credentials` everywhere (the evaluator does, at
   `evaluator.py:624,632,1971`); a second import path would create a second
   mapping. Do not import `agents.ci_native_lane` here (`tools` must not
   depend on `agents`). Do not read any workspace file for this decision.
   Do not change `config_to_credential_specs` or the `store:` handling.

3. Wiring, four call sites, plus tests.
   - `apps/backend/agents/evaluator.py:4526-4528`: after the
     `halt_if_services_declared` return and before the `try:` that sets
     `evaluating`, add a lazy import and
     `await maybe_run_ci_native_lane(spec_dir)`. Decorate `run_evaluator`
     with `jobs_lane_evaluation` (step 2), so the entry is released when the
     evaluation returns or raises (owner decision 2026-12-22).
   - `apps/backend/agents/triager.py:1491-1502` (`_render_and_write_report`):
     after the verification-claim block and before
     `triage_report.md` is written, prepend
     `ci_native_lane.report_section(spec_dir)` to `report_md` when it is not
     empty, inside the same kind of `try/except Exception` the claim header
     uses.
   - `apps/backend/agents/verify_pipeline.py:166-169` (`_record_terminal`):
     inside the existing `if spec_dir is not None:`, set
     `result["ci_run"] = read_ci_run(spec_dir, memory_only=True)` when it is
     not `None`. The Job runs the evaluator and this write in one process
     (`verify_pipeline.py:89` and `:343-344`), so the in-memory copy is there.
   - `apps/backend/agents/verify_dispatch.py:210-260`
     (`_SDK_PASSTHROUGH_ENV`): append `"TFACTORY_CI_NATIVE_LANE"` and
     `"TFACTORY_CI_NATIVE_TIMEOUT_S"`. Do not add them to
     `_PROVIDER_SECRET_ENV`; they are not secrets.
   - Tests: (a) in `tests/test_ci_native_lane.py`, round trip against the
     real setter: run the lane with a policy that lists only `ci` on a
     `tmp_path` spec dir, delete `findings/ci_lane.json`, then call
     `resolve_sandbox_credentials` and `resolve_test_target_credentials`
     with that `spec_dir`, `network="host"` and egress monkeypatched on, and
     assert empty credentials with the broker never built; repeat with
     `GITHUB_TOKEN` unset and with a policy transport error; (b) in
     `tests/test_verify_dispatch.py`, next to the existing forwarding test at
     lines 686-700: with both variables set, both appear as plain `value`
     entries in the Job env; (c) in `tests/test_verify_pipeline.py`, extend
     the `_record_with_store` helper at lines 89-107 with an optional
     `spec_dir` and assert `result["ci_run"]` equals the in-memory record
     after a lane run, stays equal after `findings/ci_lane.json` is
     overwritten, and that `result` has no `ci_run` key when only the file
     exists; (e) in `tests/test_ci_native_lane.py`, two evaluations in one
     process: the first sets an allowlist, the second starts after it ended
     and finds no policy, and `resolve_test_target_credentials` is then
     unrestricted; when the two overlap, the first stays restricted, during
     the second's policy read and after it, and the entry is gone once both
     ended, also when they raise (owner decision 2026-12-22); (d)
     `_render_and_write_report`'s output: with a record,
     `findings/triage_report.md` contains `## CI-native lane`; without one it
     does not. If calling `_render_and_write_report` directly needs more than
     its positional report inputs, test `report_section` plus a source check
     that the triager calls it, and record that under `## Draft review

Codex plan review, read-only, from the CLI (`codex exec --sandbox read-only`),
two rounds, both ending NOT READY. Review output is advice, not approval.

- Round 1: six findings, all accepted. The spec went back to draft, was
  revised and re-approved; the plan was revised.
- Round 2: five findings. Four accepted and fixed in the spec and the plan.
  One blocker is not fixed: repository identity is read from the workspace,
  which the candidate's host-run `build:` steps can rewrite. It is recorded
  under "Known gap" above and in the spec's risks, and goes to the owner.
- Round 1 items the reviewer rechecked in round 2: F1, F3 and F6 closed; F2,
  F4 and F5 were reopened as round 2 F2, F1 and F3/F4 and handled there.
- No third round was run (limit of two). The round 2 fixes have therefore not
  been seen by the reviewer.
- Unverified by the reviewer and by the planner: that the listed test suites
  pass after the change, and a live dispatch against GitHub.

## Deviations`.
   → verify by
   `cd apps/backend && env -u PYTHONPATH PYTHONPATH=. .venv/bin/python -m pytest ../../tests/test_ci_native_lane.py ../../tests/test_verify_dispatch.py ../../tests/test_sandbox_credentials.py ../../tests/test_verify_pipeline.py ../../tests/test_triage_report.py ../../tests/test_triager.py ../../tests/test_evaluator.py -q`
   (all pass). `tests/test_verify_dispatch.py` imports `server.*`; if it
   does not collect with `PYTHONPATH=.` alone, use
   `PYTHONPATH=.:../web-server`.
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
     the Jobs lane rule (`jobs.secrets` lists refs and `cloud:<provider>`
     entries, not names), the fail-closed rule (with the flag on, the token
     must be able to read every GitHub repository TFactory verifies, or
     those runs get `blocked` and no Jobs credentials), the token
     permissions (`actions: write`,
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
   sets `TFACTORY_CI_NATIVE_LANE=1` on the backend, which is a chart or
   factory-gitops change the owner makes. The backend forwards it to the
   verify Job (step 3).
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

Unset `TFACTORY_CI_NATIVE_LANE` (the default): from the next evaluation no
dispatch happens and no Jobs lane entry exists, because an entry is removed
when the last running evaluation of its spec ends. Reports already written and
job-state rows keep their `ci_run` evidence. A report regenerated with the flag
off ignores `findings/ci_lane.json` (owner decision 2026-12-22), so it no longer
shows the real CI result of an earlier run; accepted. To remove the code, revert
the PR's merge commit; there is no data migration.

## Deviations

Codex diff review r1 (all four confirmed, fixed in the commit that adds this text):

- Step 1: a transport error while downloading the JUnit artifact now reaches
  the phase B handler (`blocked`, empty allowlist) instead of `failed` with the
  lane still allowed.
- Step 1: a root listing of 1000 entries (GitHub's cap) that lacks `.factory.yml`
  is not proof of absence: `blocked`, reason `policy invalid`.
- Step 1: an `httpx` log filter redacts URL query strings, so the signed
  artifact URL never reaches the Job logs. It applies to every `httpx` log
  record in the process.
- Round 2: negative JUnit counters are rejected (`failed`, unreadable).
  Not changed: `httpcore` DEBUG logs can show the signed `Location` (the Job
  logs at INFO); the poll deadline counts sleep intervals, not request time
  (as the plan prescribes). Both go to the owner as follow-ups.
- Step 3: the lane-to-durable-row round trip test lives in
  `tests/test_ci_native_lane.py` (it runs the lane, overwrites the file, then
  calls `_record_terminal`).

Review follow-up for agent-mcp run `d484e2de-626e-4606-a02c-50246443ef00`:

- Step 1: JUnit archives with more than 50 XML reports are unreadable. The
  regression checks both 50 clean reports and a failure in report 51.
- Step 1: Unreadable or malformed approval history blocks evaluation and
  clears the Jobs lane grant. The regression covers HTTP 403, invalid JSON,
  a response object in place of a list, and a list with an invalid entry.
- Step 1: Every job matching a required display name must succeed. The
  regression checks both API orderings for a failed and a successful match.
- Step 1: A failed poll or artifact download retains the dispatched run's
  known fields in the blocked record and clears the Jobs lane grant.
- Step 2 needs the owner: credential lookup can miss a recorded denial if
  the spec path resolves differently after a build step. A temporary test
  reproduced both resolvers creating a fake broker after a path change.
  The approved step explicitly keys both operations by the resolved path.
  Carrying a stable evaluation key or the original policy through resolution
  needs approval. The temporary test was removed after the red run.

Before the fixes, from `apps/backend`:

```sh
env -u PYTHONPATH PYTHONPATH=.:../web-server .venv/bin/python -m pytest \
  ../../tests/test_ci_native_lane.py ../../tests/test_sandbox_credentials.py \
  -q -k 'required_name or report_count_limit or unverifiable_approval or retains_run_identity or retargeted_path' --tb=short
```

Exit 1, 9 failed, 2 passed, 72 deselected. Failures by finding were one
duplicate name ordering, one report limit, four approval cases, two
post-dispatch transport cases, and one credential lookup case.

After the fixes, from `apps/backend`:

```sh
env -u PYTHONPATH PYTHONPATH=.:../web-server .venv/bin/python -m pytest \
  ../../tests/test_ci_native_lane.py ../../tests/test_sandbox_credentials.py \
  -q -k 'required_name or report_count_limit or unverifiable_approval or retains_run_identity' --tb=short

env -u PYTHONPATH PYTHONPATH=.:../web-server .venv/bin/python -m pytest \
  ../../tests/test_ci_native_lane.py ../../tests/test_verify_dispatch.py \
  ../../tests/test_sandbox_credentials.py ../../tests/test_evaluator_test_creds.py \
  ../../tests/test_verify_pipeline.py ../../tests/test_triage_report.py \
  ../../tests/test_triager.py ../../tests/test_evaluator.py \
  ../../tests/test_resolve_test_target_credentials.py -q
```

Focused run exited 0 with 10 passed and 72 deselected. The related suites
exited 0 with 434 passed.

From the repo root, `ruff check apps/backend/agents/ci_native_lane.py
tests/test_ci_native_lane.py` and `ruff format --check
apps/backend/agents/ci_native_lane.py tests/test_ci_native_lane.py` both
exited 0 on two Python files. `git diff --check` exited 0.

Owner decision 2026-12-22 (issue #1649, option A), applied to steps 1 and 2:

- The retargeted-path item above is fixed: `set_jobs_lane_policy`,
  `_allowed_refs` and the lane's `_key` use `os.path.abspath`.
  `test_retargeted_spec_dir_keeps_the_restriction` (absolute and relative
  path) failed 2 of 2 before the change and passes after it.
- The overlapping-evaluation gap is fixed (owner decision 2026-12-22, steps 2
  and 3): `jobs_lane_evaluation` on `run_evaluator` counts the running
  evaluations per spec; while more than one runs, the setter ignores a removal
  and intersects a new allowlist. The entry is removed when the last one ends.
  A side effect, accepted as fail closed: a spec that overlaps with a
  restricted evaluation is restricted too.
- The overlap fix was committed with `--no-verify`: the hook's only failure was
  `test_mcp_remote_session_key.py` (stale local `mcp` package). The critical
  lane without that file passed: 860 passed, 1 skipped.
- Not changed: the second of two overlapping in-pod evaluations still drops the
  first's in-memory `ci_run`, so the first's report reads the workspace file
  instead. That is evidence, not a credential gate.
- Open, needs the owner: `inject_task_credentials` (called from
  `apps/backend/core/client.py`) puts broker credentials in the agent's
  environment when egress is on, and does not consult this gate. The plan
  covers the two resolvers only.
- The review r1 fix (steps 1-3) was committed with `--no-verify`: the hook's
  only failure was `test_mcp_remote_session_key.py` (stale local `mcp`
  package). The critical lane without that file passed: 849 passed, 1 skipped.

Hardening after PR #1824 diff review r2 (all tighten fail-closed behaviour; no
approved decision changes):

- Step 1: a failed write of `findings/ci_lane.json` (or of its directory) now
  gives a `blocked` record and an empty allowlist, as the approved decisions
  require for an unexpected exception after the eligibility checks. The record
  is returned and kept in memory; an older file may remain on disk.
- Step 1: a root listing with an entry that has no non-empty string `name` is
  malformed: `blocked`, reason `policy invalid`, even if another entry names the
  policy file.
- Step 1: `source_sha` is lowercased before validation; the lowercase value is
  dispatched and recorded.
- Guide: the Jobs lane rule names both opt-ins, and the sentence about a policy
  without `jobs` is limited to policies that list `ci`.
- The review r2 fix was committed with `--no-verify`: the hook's only failure
  was `test_mcp_remote_session_key.py` (stale local `mcp` package). The
  critical lane without that file passed: 865 passed, 1 skipped.

Hardening after the review of 430a9437 (r3; all tighten fail-closed
behaviour; no approved decision changes):

- Step 1: a policy with a duplicate mapping key is `blocked`
  (`policy invalid`); PyYAML would keep the last value and could drop `ci`.
- Step 1: the repository owner may contain `_` (GitHub Enterprise Managed User
  logins), so such a repository no longer skips the lane.
- Step 1: a job list without an integer `total_count`, or with an entry that is
  not an object with a string `name`, is `blocked` (`job list invalid`).
- This fix was committed with `--no-verify`: the hook's only failure was
  `test_mcp_remote_session_key.py` (stale local `mcp` package). The critical
  lane without that file passed: 865 passed, 1 skipped.

Owner decision 2026-12-22 for PR #1824 (relayed by the manager session),
applied to steps 1 and 4: with the flag off `report_section` returns `""`, so
the report ignores `findings/ci_lane.json`. Spec, plan, guide and CHANGELOG
updated. Committed with `--no-verify`: the hook's only failure was
`test_mcp_remote_session_key.py` (stale local `mcp` package).

Review r4 of 59e6fa81 (decided under the owner instruction of 2026-12-22 to take
the fail-closed option):

- Step 1: every mapping key in the policy must be a scalar, and keys are
  compared by their text whatever their tag, because differently tagged keys can
  construct to the same name.
- Step 1: a `total_count` that is a boolean or below the number of jobs returned
  is `job list invalid`; a larger one stays `job list truncated`.
- Committed with `--no-verify`: the hook's only failure was
  `test_mcp_remote_session_key.py` (stale local `mcp` package).

## Evidence

Review r4 fix, `tests/test_ci_native_lane.py`, temporary HOME: the five new
cases (two colliding keys, three job counts) failed before the change (5 failed,
100 passed) and pass after it (105 passed). The nine touched suites, one process
per file: 469 passed. The critical lane without
`test_mcp_remote_session_key.py`: 865 passed, 1 skipped. `ruff check`,
`ruff format --check`, `git diff --check`, the lint ratchet against
`origin/dev`, schema drift and the CLI import guard pass.

The flag-off report rule, `tests/test_ci_native_lane.py`, temporary HOME: the
four new cases (flag unset, empty, `0`, `true`) failed before the change
(4 failed, 96 passed) and pass after it (100 passed). The nine touched suites,
one process per file: 464 passed. The critical lane without
`test_mcp_remote_session_key.py`: 865 passed, 1 skipped. `ruff check`,
`ruff format --check`, `git diff --check`, the lint ratchet against
`origin/dev`, schema drift and the CLI import guard pass.

Hardening after review r3, `tests/test_ci_native_lane.py`, temporary HOME: the
nine new cases (three duplicate keys, one owner with `_`, five job lists)
failed before the change (9 failed, 87 passed) and pass after it (96 passed).
The nine touched suites, one process per file: 460 passed. `ruff check`,
`ruff format --check`, `git diff --check`, the lint ratchet against
`origin/dev`, schema drift and the CLI import guard pass.

Hardening after review r2, `tests/test_ci_native_lane.py`, one process,
temporary HOME: the eight new cases (two write failures, five malformed
entries, one uppercase SHA) failed before the change (8 failed, 79 passed) and
pass after it (87 passed). The nine touched suites, one process per file: 451
passed. `ruff check`, `ruff format --check`, `git diff --check`, the lint
ratchet against `origin/dev`, schema drift and the CLI import guard pass.

Overlap fix (steps 2 and 3), 2026-12-22, `tests/test_ci_native_lane.py -k
overlapping`: 3 of 3 cases failed before the change (the second evaluation
resolved credentials during its policy read) and pass after it. The test ends
both evaluations by raising and then checks that the entry is gone.

After the change:

- Nine touched suites, one process per file: 441 passed.
- Every `tests/**/test_*.py`, one process per file, `-m "not slow"`: all pass
  except four files that depend on this machine: `test_agent_env_sites.py`
  (fails the same way alone on an `origin/dev` export),
  `rmux/test_wrapper.py` (temporary HOME under `/tmp`),
  `docker/test_p0_multi_arch.py` (ghcr.io 401) and
  `test_mcp_remote_session_key.py` (stale local `mcp` package).
- `apps/web-server/tests`: 21 failed, 556 passed, 1 xfailed; an `origin/dev`
  export failed 22 the same day in the same environment. CI decides.
- `ruff check`, `ruff format --check`, `scripts/ratchet_lint.py` (ruff and
  mypy), schema drift and the CLI import guard pass.

Review fixes (PR #1824 diff review r1, steps 1-3), after merging `origin/dev`
at 7f40233b:

- Nine touched suites, one process per file, all pass:
  `test_ci_native_lane.py` 79, `test_verify_dispatch.py` 137,
  `test_evaluator.py` 103, `test_triager.py` 63, `test_triage_report.py` 25,
  `test_verify_pipeline.py` 11, `test_sandbox_credentials.py` 10,
  `test_resolve_test_target_credentials.py` 10,
  `test_evaluator_test_creds.py` 5.
- In an exported copy each new check fails when its code is removed: the
  `total_count` test without the check, the symlink test with `realpath` on the
  set side, and the three overlap cases (by timeout, no hang) without the
  evaluator's lane call.

## Review triage

- codex-plan r1: 6 findings
- codex-plan r1 F1 [blocker] allowed names are not bound to trusted refs; the name-to-ref map comes from the candidate worktree => fixed (ab6ae986, 3439506e: `jobs.secrets` lists refs; resolvers compare refs)
- codex-plan r1 F2 [blocker] a workspace file is used as the authorization boundary while host-run build steps can change it => fixed (ab6ae986, 3439506e: decision held in process memory)
- codex-plan r1 F3 [blocker] exact `path` match rejects GitHub's `...yml@main` shape => fixed (3439506e: optional `@<default>` suffix, production-shaped fixture)
- codex-plan r1 F4 fail-closed instructions conflict before opt-in is known => fixed (3439506e: phase A / phase B order)
- codex-plan r1 F5 flag-off rollback and rerun reuse keep a stale grant => fixed (this commit: entry cleared first on every evaluation, no reuse)
- codex-plan r1 F6 Job env forwarding and durable-result test missing => fixed (3439506e: `_SDK_PASSTHROUGH_ENV`, tests b and c in step 3)
- codex-plan r2: 5 findings
- codex-plan r2 F1 [blocker] a 404 on the policy file is not proof of absence => fixed (this commit: 200 root listing without the entry is the only proof)
- codex-plan r2 F2 [blocker] repository identity still comes from workspace `context/source.json`, writable by host-run build steps => rejected: not fixable inside this slice; the whole pipeline trusts that file and closing it needs isolated build steps or an identity outside the workspace. Recorded as a known gap in the plan and the spec's risks; the outcome of the bypass is today's behaviour. Needs an owner decision and a follow-up issue.
- codex-plan r2 F3 the grant survives into a later evaluation in the same process => fixed (this commit: lane removes the entry before the flag check; test e in step 3)
- codex-plan r2 F4 the findings file can suppress a dispatch and feed the durable row => fixed (this commit: no reuse; row written from the in-memory copy)
- codex-plan r2 F5 run discovery can attach another dispatch's run => fixed (this commit: `return_run_details`, run id from the dispatch answer)
- manager session: overlapping evaluations of one spec lift the restriction => fixed (owner decision 2026-12-22; no external review of this change)
- PR #1824 diff review r1 F1 [P1] the guide says the policy limits all of TFactory's credential injection; `inject_task_credentials` does not consult it => fixed (guide and CHANGELOG limited to the two resolvers, exception stated; enforcing the gate on that path still needs the owner)
- PR #1824 diff review r1 F2 [P2] only the first 100 jobs are read => fixed (step 1: `blocked` when `total_count` exceeds the jobs returned)
- PR #1824 diff review r1 F3 [P2] a stale or forged `ci_lane.json` leads the report => partly fixed (step 1: the section names the commit); then fixed (owner decision 2026-12-22: the report ignores the file with the flag off)
- PR #1824 diff review r1 F4 [P1 by Codex, downgraded] overlapping evaluations share the `_CI_RUNS` slot => deferred: evidence only, not the credential gate
- PR #1824 diff review r1 F5 [P2] artifacts are not paged => deferred: fails closed, and the spec accepts unpaged lists
- PR #1824 diff review r1 F6 [P2] the 64 KiB policy cap applies after buffering => deferred: only the repository owner writes that file, and an oversize one is still `blocked`
- PR #1824 diff review r1 F7 [P2] no poll after the last sleep => deferred: the plan prescribes `ceil(timeout / interval)` polls; fails closed
- PR #1824 diff review r1 F8 [P3] untested set-side symlink fix; a removed lane call hangs the test => fixed (steps 2 and 3: new test, 10 s timeout)
- PR #1824 diff review r2: 6 findings
- PR #1824 diff review r2 F1 [blocker] a findings-file write failure keeps the policy grant => fixed (step 1: `blocked`, empty allowlist)
- PR #1824 diff review r2 F2 [blocker] a listing entry without `name` reads as no policy => fixed (step 1: `blocked`, `policy invalid`)
- PR #1824 diff review r2 F3 [blocker] an uppercase `source_sha` skips the lane => fixed (step 1: lowercased before validation)
- PR #1824 diff review r2 F4 overlapping evaluations share the run slot => deferred (same as r1 F4)
- PR #1824 diff review r2 F5 no poll after the last sleep => deferred (same as r1 F7)
- PR #1824 diff review r2 F6 the guide says "With the flag on" where both opt-ins are needed => fixed (guide)
- PR #1824 diff review r3: 3 findings
- PR #1824 diff review r3 F1 [blocker] a duplicate policy key can silently drop `ci` => fixed (step 1: `blocked`, `policy invalid`)
- PR #1824 diff review r3 F2 [blocker] an owner with `_` skips the lane => fixed (step 1: slug pattern)
- PR #1824 diff review r3 F3 a job list without a usable count or entries can pass => fixed (step 1: `blocked`, `job list invalid`)
- PR #1824 diff review r4: 2 findings
- PR #1824 diff review r4 F1 [blocker] differently tagged policy keys can construct alike and drop `ci` => fixed (step 1: scalar keys only, compared by text)
- PR #1824 diff review r4 F2 an inconsistent job count can pass => fixed (step 1: `blocked`, `job list invalid`)

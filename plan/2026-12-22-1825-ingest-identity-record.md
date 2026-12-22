---
status: approved
issue: 1825
spec: spec/2026-12-22-1825-ingest-identity-record.md
tiers:
  1: "heavy — security: the authority every later step trusts"
  2: "heavy — security: a missed ingest path silently loses the record"
  3: "heavy — security: fail-closed gate on every stage"
  4: "heavy — security: decides where pushes, comments and corrections go"
  5: "heavy — security and concurrency: control-plane writers of the record"
  6: "heavy — deployment: verify Job environment"
  7: "light — changelog entry"
reviewers:
  - codex (plan) # the steps are heavy
  - codex (diff) # a provider other than the implementer
files:
  - apps/backend/agents/source_identity.py
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/backend/integrations/pfactory/run.py
  - apps/backend/agents/planner.py
  - apps/backend/agents/gen_functional.py
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/triager.py
  - apps/backend/agents/handback/*.py
  - apps/backend/agents/docs_emit_trigger.py
  - apps/backend/agents/regression/notify.py
  - apps/backend/tools/git_writer.py
  - apps/backend/agents/source_suite.py
  - apps/backend/prompts_pkg/prompts.py
  - apps/backend/cli/tfactory_migrate.py
  - apps/backend/agents/ci_native_lane.py # only if #1824 has merged
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/verify_workspace.py
  - scripts/demo/full-pipeline.py
  - scripts/demo/verify-provider.py
  - apps/web-server/server/routes/specs.py
  - apps/web-server/server/routes/handback.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - apps/web-server/server/mcp_stdio/router.py
  - tests/**
  - apps/web-server/tests/**
  - CHANGELOG.md
  - intent/2026-12-22-1825-ingest-identity-record.md
  - spec/2026-12-22-1825-ingest-identity-record.md
  - plan/2026-12-22-1825-ingest-identity-record.md
dependencies: []
---

# Plan: record repository identity at ingest and trust only that record

TFactory, branch `fix/1825-ingest-identity-record` off `origin/dev`; the PR
targets `dev` and says `Closes #1825`. Lines read at `8769afc4`. Open PRs
#1799, #1800, #1803, #1806 and #1824 touch some of these files: merge `dev`
first and find each place by name (#1799 has since changed
`handback/rerun.py:advance_to_fix`, which now also rebuilds a missing
worktree). No `coders:`.

## Decisions carried from the spec

- **D1** Record at `<root>/identity/<project_id>/<spec_id>.json`, beside
  `workspaces/`, written atomically at ingest from in-memory values. A failed
  write fails the ingest.
- **D2** Keys: `provider`, `repo_slug`, `repo`, `branch`, `source_branch`,
  `source_sha`, `source_ref`, `sha`, `aifactory.project_id`, `aifactory.spec_id`,
  `aifactory.task_id`, `aifactory.api_url`, and `origin` (`host/path`, no user
  info, scheme or `.git`; host lower case, path lower case only for
  github.com; from the registered clone URL, else
  `git remote get-url --push origin` in the base clone). No ingest records
  `sha`, so a file `sha` is always a mismatch.
- **D3** Disagreement = a non-empty file value the record never held (neither
  current nor superseded). Absent, empty or superseded is fine; a superseded
  value is never used. `check` reads the file first, then the
  record, so an update in between cannot look forged (no extra lock).
- **D4** `load(spec_dir, record_of=None)` = file with identity keys replaced by
  the record of `record_of or spec_dir`; no or unreadable record: keys removed,
  `identity_missing: True`. Never raises. Any completion event built while
  `check` fails, in-process or packed (checked against the canonical
  record), reports outcome failure, reason `identity_mismatch`.
- **D5** Stage gate: `<stage>_failed`, phase `identity_mismatch`, field names
  only in `identity_error`. Every other action point calls `check` itself:
  handback webhook, `attach_pr` and merge route 409; handback sender (pipeline
  and CLI) and revert request do not send; dispatch submits no Job. A push
  target mismatch fails the Triager with phase `identity_mismatch`, field
  `origin`, and no comment or status call. The Triager calls `check` again
  after its last step that runs repository code, before either of its two
  ways to finish, because build steps run after its stage gate. A packed
  restore of a disagreeing file restores the spec as `triager_failed`,
  `identity_mismatch`, whether or not completion is published. Nothing is
  deleted or repaired.
- **D6** Job env `TFACTORY_SOURCE_IDENTITY` = `{project_id, spec_id, record}`
  or `null`. When it or `WORKSPACE_URI` is set, no record file is read. `null`
  only for confirmed absence; `job_env` raises on an unreadable record.
- **D7** Only `attach_pr` (fills an empty `repo_slug`, refuses another) and the
  fix-branch advance (`source_sha`, `source_branch`, and `branch` when the
  record has it, in record and file) change a record: under
  `workspace_status.worker_ref_lock`, record first (replaced values kept as
  superseded), then file, in one `update` call that also reads the file it
  merges into. Neither creates a record.
- **D8** The git writer requires every `git remote get-url --all origin` and
  `--push --all origin` URL to normalise to the recorded `origin`, immediately
  before its fetch and again immediately before its push (none recorded:
  refuse). A live PR comment passes `-R` from `repo_slug`, else the recorded origin
  (`owner/repo` for github.com, `host/owner/repo` otherwise), else is skipped.
- **D9** No record: run and report to disk; no push, comment, status, handback
  send or revert request; merge needs `target_branch`; completion event without
  repo or branch; `attach_pr` posts only to the request's `repo_slug`. No
  adoption, no backfill. `scripts/demo/*.py` call the snapshotter directly
  and are not ingest paths: they write no record, and refuse to run when one
  already exists for their fixed ids.
- `tfactory_migrate` stops reading `repo_path`/`repo_root` from
  `source.json` (no code writes them); the project directory is the
  destination.
- Stated limit: host-run build steps under the control plane's own user could
  still write the identity directory. This is not OS isolation.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Every ingest path records identity outside the workspace | ingest tests (step 2) | pre-merge |
| O2 Record is the authority; disagreement stops the run | gate and side-effect tests (steps 3, 4) | pre-merge |
| O3 The Job takes identity from the control plane only | dispatch, loader and packed-restore tests (steps 1, 6) | pre-merge |
| O4 Record-less tasks take no repository action | record-less tests (step 4) | pre-merge |
| O5 Control-plane changes update the record | attach and advance tests (step 5) | pre-merge |

## Steps

1. New `apps/backend/agents/source_identity.py` (stdlib, `repo_ref`,
   `core.child_env.git_env`, `core.file_utils.write_json_atomic`):
   `record(spec_dir, source, origin_url=None)`, `load(spec_dir, record_of=None)`,
   `check` (raises
   `IdentityMismatch`), `update(spec_dir, keys, extra=None)` (under one
   `worker_ref_lock`: write the record, then read `context/source.json`,
   merge `keys` and the non-identity `extra` such as `pr_number`, and write
   it; with no record, only the file, with `extra` only), `halt(spec_dir, stage)`
   (through `workspace_status.write_status_patch`), `job_env(spec_dir)`,
   `record_path(spec_dir)`, `normalize_remote`, `check_push_target(repo_dir, origin)`. The record path
   needs the `<root>/workspaces/<p>/specs/<s>` layout; `record` raises
   otherwise. `update` takes `worker_ref_lock` itself; `halt` takes it through
   `write_status_patch`, and the lock is not reentrant, so never call either
   while holding it. New `tests/test_source_identity.py`: place; override; absent key
   fine; superseded value fine; a record update injected between the two reads
   is not a mismatch; each key with a never-recorded value is a
   mismatch; corrupt record (and `job_env` raises); env bound to ids;
   env `null` or `WORKSPACE_URI` ignores a planted file; URL forms (https,
   ssh, scp, path, with user info; path case kept off github.com) → verify by
   `pytest tests/test_source_identity.py`
   Deps: none
   Traps: never log or store URL user info; git children use `git_env()`
   Skills: none
2. Record at ingest: `task_control.py` after the write at `:1142`
   (`clone_url`, else base clone) and, for `task_create_and_run`, after
   `_pin_handover_worktree` succeeds (`:1461-1474`) from `snap.to_dict()` plus
   `source_branch` and `source_sha`, inside the existing rollback;
   `integrations/pfactory/run.py:95-149` gains `project_dir`, passed by
   `run_target` (`:172`). Each before any Planner is scheduled.
   `scripts/demo/full-pipeline.py:60` and `scripts/demo/verify-provider.py:46`
   exit with a message, before removing the workspace, when
   `record_path(spec_dir)` exists → verify by
   a case in `tests/test_source_identity.py` that runs each script in a
   subprocess with a temporary HOME, an existing record and a marker file in
   the spec dir (nonzero exit, marker still there), and
   `pytest tests/test_spec_ingest_workspace.py tests/test_handover_worktree.py tests/test_pfactory_run.py tests/test_tfactory_mcp_tools.py tests/test_verify_branch_ingest.py`
   Deps: 1
   Traps: a failed record write must roll back or fail the ingest, not warn
   Skills: none
3. Gate: `if source_identity.halt(spec_dir, "<stage>"): return False` in
   `planner.run_planner` (before `:1200`, so both modes),
   `gen_functional.run_gen_functional` and `evaluator.run_evaluator` (before
   `halt_if_services_declared`, `:1449`, `:4650`), and `triager.run_triager`
   before its first status write (`:1896`) → verify by
   new cases in `tests/test_source_identity.py`: tampered file, each stage
   fails, no session, no git or `gh` call, identity in the completion event is
   the record's
   Deps: 1
   Traps: the Triager must still run after an Evaluator halt (`verify_pipeline`)
   Skills: none
4. Readers use `load`: `triager._load_source_meta` (`:2131`),
   `handback/trigger.py:68`, `handback/__main__.py:41`, `handback/send.py:238`,
   `docs_emit_trigger.py:47`, `regression/notify.py:77`, `planner.py:1112`
   (drift check), `source_suite.pinned_revision` (`:94`; a required suite with
   no recorded SHA still fails), `prompts.py:656`, `handback/change_guard.py:69` (`source_sha`
   only), and `ci_native_lane.py` if present (lane off when
   `identity_missing`). `check` before sending in `regression/notify.py`,
   `handback/trigger.py` and `handback/__main__.py`.
   `build_archived_completion` (`:997`) gains `identity_spec_dir`, passed as
   `Path(ref["spec_dir"])` by `verify_dispatch._stage_packed_completion`; it
   goes through the envelope's `_load_source_meta` (`:870`). There the
   builder, for every caller, runs `check(spec_dir, record_of=...)` and on a
   mismatch forces `outcome: failure`, reason `identity_mismatch`.
   `run_triager` calls `check` right after `_build_candidates` (`:1924`),
   before the `triaged_empty` branch (`:1938`), inside the `try` and under the
   same `IdentityMismatch` handler as below. One call covers the empty and
   the side-effect path.
   `cli/tfactory_migrate.py:_resolve_repo_root_for_project` (`:55`) is
   removed and the project directory used.
   `_run_git_side_effect` (`:1615`): skip when `identity_missing`; else pass the
   recorded origin as `GitWriteRequest.expected_origin`, and
   `tools/git_writer.py` calls `check_push_target` immediately before the fetch
   (`_resolve_branch`) and before the push (`:442`). `IdentityMismatch` is not
   turned into a `GitWriteResult` (that would become `delivery_error` and go on
   to comment): `run_triager` catches it before its generic handler (`:2079`)
   and writes the D5 failure. A file `sha` is stripped or a mismatch, so the commit status
   (`:1755`) needs no code.
   `_run_pr_side_effect` (`:1666`): write the body to disk when
   `identity_missing` or no target; else D8's `-R`. Handback: never send when
   `identity_missing` (artifacts still written). Add a `seal_identity` fixture
   in `tests/conftest.py` (sets the D6 env) and use it in tests that expect
   identity. New cases: a file changed after the Triager's stage gate, remote
   still right, gives `identity_mismatch` with no git or `gh` call, both with
   candidates and with none; a planted
   `repo_path` does not move the migrated catalog; notifier and CLI with a
   present, disagreeing file send
   nothing (sender spy); through `run_triager`, a remote wrong before the fetch
   and one changed before the push both give `triager_failed`,
   `identity_mismatch`, `origin`, and no comment or status call; a file holding
   superseded SHA A makes `pinned_revision` return B; branch A at ingest, fix on branch B, the push ref is B; a file
   `sha` never reaches `gh` → verify by
   `pytest tests/test_triager*.py tests/test_handback_*.py tests/test_docs_emit_341.py tests/test_regression_notify.py tests/test_planner*.py tests/test_git_writer*.py tests/test_source_suite.py tests/test_cli_migrate.py`
   Deps: 1
   Traps: `_correlation_key` must not rise in precedence; dry-run argv tests with
   plain dicts stay unchanged
   Skills: none
5. Control plane: `handback/rerun.py:advance_to_fix` replaces its
   `_update_json_file` write of `source.json` (`:155`) with one `update` call
   (with `branch` when recorded);
   `routes/handback.py:_complete_task_locked` calls `check` first thing
   (`:265`, before the already-running, passed and stuck returns) → 409, status
   unchanged; `routes/specs.py:attach_pr`
   (`:662-708`): `check` → 409, different `repo_slug` → 409, `update` with `pr_number` as
   `extra`, replacing its own read and write of the file, post to
   the request's or record's repo only, and not off GitHub;
   `routes/tfactory_tasks.py:235,428,1179` and `mcp_stdio/router.py:425` use
   `load`, and `merge_accepted_tests` (`:1156`) calls `check` → 409. Tests: a
   failed file write after the record update is not a mismatch; merge with a
   disagreeing file writes nothing; an attach and an advance overlapping on one
   spec keep both the PR number and the new branch and SHA; MCP task detail shows the recorded
   `source_ref` for a changed file and none for a record-less task → verify by
   `pytest tests/test_specs_attach_pr.py tests/test_handback_rerun.py tests/test_handback_webhook.py tests/test_tfactory_routes_tasks.py tests/test_mcp_stdio_spec_tasks.py tests/test_tasks_correlation_issue.py apps/web-server/tests`
   Deps: 1
   Traps: error details carry field names, not server paths; `merge` with an
   explicit `target_branch` keeps working for record-less tasks
   Skills: none
6. `verify_dispatch.py`: `VerifyJobConfig` (`:595`) gains
   `source_identity: str = "null"`; `build_verify_job_manifest` adds the env
   (`:792`); `dispatch_verify_job` first calls `halt(spec_dir,
   "gen_functional")` (mismatch or unreadable record: raise
   `VerifyWorkspacePackError`, no Job) and fills the field from
   `job_env(spec_dir)` (`:1050`).
   `verify_workspace.restore_spec_from_workspace` (`:483-520`): only for an
   archive every existing check has accepted (marker, and
   `_archived_terminal_status` where it is required today, both on the
   unchanged status), and inside the lock after `current()`, just before
   `_copy_spec_tree`, run `check(src, record_of=spec_dir)`; on a mismatch or
   unreadable record set `status: triager_failed`, `phase:
   identity_mismatch`, `identity_error` both in `src/status.json` (the
   temporary copy, written with `write_json_atomic`, keeping `updated_at`) and
   in the `status` passed to `stage_completion`. The copy then restores the
   failure before the sentinel. Do not call `write_status_patch` or `halt`
   there. Tests: a nonterminal archive with a disagreeing file is still
   rejected and leaves a live evidence file untouched; unreadable record submits no Job; a restored
   disagreeing file leaves status `triager_failed`, `identity_mismatch`, and
   no success outcome, with publication on (one event, a failure) and off (no
   event); the same when writing the sentinel raises; a restore that lost
   ownership changes no status; a
   real pack and restore publishes the canonical record's repo and branch; a
   successful Job with a never-recorded file value publishes a failure; one with
   a superseded value keeps its own outcome
   → verify by `pytest tests/test_verify_dispatch.py tests/test_verify_pipeline.py tests/test_verify_workspace.py`
   Deps: 1
   Traps: always set the variable, also when there is no record
   Skills: none
7. `CHANGELOG.md`: one entry saying what stops now and that older tasks lose
   side effects until re-ingested → verify by `git diff --check`
   Deps: 2, 3, 4, 5, 6
   Traps: none
   Skills: none

## Tests

`HOME=$(mktemp -d) pytest tests -q -n 6` and, separately,
`HOME=$(mktemp -d) pytest apps/web-server/tests -q -n 6`, with `authlib<1.10`.
Expected: no failure that `origin/dev` does not also have. Then
`ruff check apps tests` and `pre-commit run --all-files`.

## Rollback

Revert the PR. Record files are then unused and can be left. No schema, chart
or secret changes.

## Deviations

- Step 4, handback: the check before sending is in
  `handback/send.send_correction`, the one point both `trigger.py` and
  `__main__.py` send through, not in each caller. The refusal is returned as a
  failed send result.
- TFactory#1824 (CI-native lane) reached `dev` after the plan:
  `ci_native_lane._eligible_source` reads through `load`, and the lane is off
  for a task without a record.
- TFactory#1829 (rerun restore) reached `dev` while this was being built and
  was merged in. It adds no reader of `context/source.json`; the packed restore
  keeps its new attempt marker and `event_id`, with the identity check still
  last before the copy.
- Tests: besides `seal_identity`, `tests/conftest.py` has
  `trust_identity_file`, for modules whose subject is not identity and which
  rewrite `source.json` mid-test. Identity behaviour is tested only against a
  real record.
- `apps/web-server/tests/test_task_source_sha.py` now records identity, as
  ingest does.
- Step 6 test "a real pack and restore publishes the canonical record's repo and
  branch" is one test with the superseded and never-recorded cases.
- The exception is `IdentityMismatchError`, not `IdentityMismatch` (the ratchet
  requires the suffix). Its `detail` is what HTTP refusals return.
- The added gates and guards pushed several functions over the ratchet's
  statement, branch or return limits; each has a `noqa` with those codes.

- Diff review fixes (D2 amended): only a repository on a host loses `.git`; a
  local or `file://` path keeps its suffix, a `file://` host is ignored (git
  reads the local disk), and a relative one records no origin and matches
  none, so a task with a relative clone URL is refused its push. The scp form
  now ends the host at the first colon, as git does; this variant was found
  while fixing the first finding, not by the review.
- Diff review fixes (D7): `update` writes nothing when `source.json` exists but
  is not a readable JSON object; `attach_pr` answers 409 and the fix advance
  returns the reason. A missing file is still written.
- Diff review fixes: the change guard takes its baseline through `load`, so an
  unreadable or missing `source.json` no longer drops the recorded commit.
- Third diff review fixes (D2 amended): a `file://` URL is read as git reads
  it (percent-decoded, `#` and `?` kept, host ignored), and one that is not
  UTF-8 or has a NUL or a bracketed host is refused. An unparseable URL is
  refused, not raised. Plain paths are unchanged.
- Beyond the review's text, same cause: git also percent-decodes an `ssh://`
  (or other non-http) URL before finding the host, and keeps `?` and `#` in its
  path, so such a URL with `%` before the path, or with `?` or `#`, is refused.
  Observed with a stub `GIT_SSH_COMMAND`. http(s) URLs are unchanged.
- Third diff review fixes: with no ingest record the report and `status.json`
  count 0 committed and say why; the outcome is not changed to a failure.
- Fourth diff review fixes (D7 amended): `attach_pr` fills an empty `repo_slug`
  only with the repository the recorded `origin` names (`comment_repo`, case
  ignored), else 409, not just the one the project is registered to now. Fail
  closed: a local-path `origin`, another host (the request's slug carries no
  host) or an SSH host alias now refuses the fill.
- Fourth diff review fixes (D8 amended): a remote URL with leading or trailing
  whitespace is refused, never trimmed; git's output is split on `\n` only.
- Fifth diff review fixes (D7 amended): only a task with no ingest record skips
  the `origin` comparison in `attach_pr`. A record with neither `repo_slug` nor
  `origin` now answers 409. Fail closed: a task ingested with no repository at
  all can no longer have its slug back-filled. `test_specs_attach_pr.py` now
  records an `origin`, as ingest does with a clone URL.
- Fifth diff review fixes (D2 amended): a non-http(s) scheme URL with `%`
  anywhere, not only before the path, is refused. Fail closed: an `ssh://` or
  `git://` remote with an encoded path (such as a space) cannot be pushed to.
  The scp form is unchanged; git sends its `%` literally.
- Fifth diff review fixes: the fix advance refuses a `source.json` that is not
  a readable JSON object before it moves the checkout, not only afterwards.
- TFactory#1830 (agent credential policy) reached `dev` after the fifth diff
  review fixes and was merged in. `tests/test_ci_native_lane.py` conflicted
  where both sides add tests; both are kept. It reads no `context/source.json`.
- Merge of `dev` after #1800 (re-ingest of a stopped task, conflict in `create_spec_ingest_workspace`): both sides kept. The identity record lives outside the workspace, so a replacing re-ingest now moves the old record aside and writes the new one before the new `source.json` and `status.json`; a killed ingest is therefore never paired with the replaced attempt's record. When the re-ingest fails, the old record is renamed back with the old workspace. `_restore_spec_worktree` (from #1800) takes the commit from the record and does nothing when the record is missing or does not match. Consequence: a stopped task from before this change keeps its files after a failed re-ingest, but its worktree is not checked out again. Tests in `tests/test_spec_ingest_workspace.py`: `test_failed_reingest_keeps_the_stopped_spec_and_its_identity_record`, `test_killed_reingest_is_never_paired_with_the_old_record`, `test_giving_back_does_not_check_out_an_unrecorded_commit`, `test_stopped_spec_stays_aside_when_its_record_cannot_be_given_back`.

files:
  - tests/test_spec_ingest_workspace.py

## Evidence

Local, on Python 3.12, temporary HOME, `authlib<1.10`:

- `pytest tests -q -n 6 -m "not slow"`, after the diff review fixes and
  merging `dev` with #1803: 7578 passed, 2 failed.
  `tests/docker/test_p0_multi_arch.py` (registry token refused on this host) and
  `tests/rmux/test_wrapper.py` (host temp directory) also fail on `origin/dev`.
  Two `TestGitCommitValidator` tests in `tests/test_security.py` scan whatever is
  staged in the checkout, and fail on two older lines of `verify_dispatch.py`
  only while that file is staged.
- The 14 new diff review cases failed before the fix and pass after it.
- Diff review by Codex: see Review triage.
- `pytest apps/web-server/tests`: 21 failures, the same set as on
  `origin/dev` (run from an export of it).
- `ruff check apps/backend tests scripts` (CI's), `ruff format --check`,
  `scripts/ratchet_lint.py --base origin/dev` and security lint: pass. Banned
  constructs, test collection and workflow duplication are left to CI.
- `pre-commit run --files` on the changed files: the end-of-file hook fails on
  an older line of `CHANGELOG.md` (edit discarded), and the pytest hook could
  not find pytest in that shell; the suites above were run directly.
- After the second diff review fix (`dev` at #1803, unchanged): the 2 new
  cases failed with `TypeError` before the fix; `tests/test_source_identity.py`
  73 passed; `pytest tests -q -n 6 -m "not slow"` 7580 passed, the same 2 host
  failures; `pytest apps/web-server/tests` 597 passed, 21 failures as before;
  `ruff check`, `ruff format --check` and the ratchet pass.
- After merging `dev` with #1806 (it adds no reader of `context/source.json`):
  `pytest tests -q -n 6 -m "not slow"` 7585 passed, 3 failed: the 2 host
  failures and `test_full_lifecycle_round_trip` (rmux), which passed twice run
  alone. `apps/web-server/tests` 597 passed, 21 failures as before; ruff, format
  and the ratchet pass.
- After the third diff review fixes and merging `dev` with #1834: the 17 new
  cases failed before the fixes; `tests/test_source_identity.py` 93 passed;
  `pytest tests -q -n 6 -m "not slow"` 7605 passed, 3 failed: the 2 host
  failures and `test_full_lifecycle_round_trip` (rmux), which passed run
  alone. `apps/web-server/tests` 598 passed, 21 failures, the same set as on an
  export of `origin/dev`; `ruff check`, `ruff format --check` and the ratchet
  pass.
- After the fourth diff review fixes (`dev` at `21fb6280`): 9 new cases failed
  before the fix; `tests/test_source_identity.py`, `test_specs_attach_pr.py` and
  `test_git_writer.py` 136 passed. `pytest tests -q -n 6 -m "not slow"` 7616
  passed, the same 2 host failures. `pytest apps/web-server/tests` 598 passed, 21
  failures, all also failing on an export of `origin/dev` (which adds a husky
  one for lack of a git index). With the root suite's HOME reused,
  `test_task_source_sha` also failed once; it passes with a fresh HOME. `ruff
  check`, `ruff format --check`, the ratchet, the schema drift check and the
  pre-commit hooks pass.
- After the fifth diff review fixes (`dev` unchanged; #1830, #1801 and #1800
  still open): 5 new cases failed before the fix; the identity, handback,
  git writer and `attach_pr` modules 215 passed. `pytest tests -q -n 6 -m "not
  slow"` 7621 passed, the same 2 host failures. `pytest apps/web-server/tests`
  598 passed, 21 failures, the same set as the fourth round. `ruff check`,
  `ruff format --check`, the ratchet and the schema drift check pass.
- After merging `dev` with #1830: `pytest tests -q -n 6 -m "not slow"` 7632
  passed, 2 host failures, and the two `TestGitCommitValidator` cases that scan
  the staged merge, which passed once it was committed. `apps/web-server/tests`
  598 passed, the same 21 failures; ruff, format, the ratchet and the schema
  drift check pass.

## Review triage

- codex r1: 8 findings
- codex r1 F1 [blocker] commit status takes its commit from a file `sha` that D2 did not protect => fixed (D2 adds `sha`)
- codex r1 F2 [blocker] packed completion derives the record from the extracted temporary tree => fixed (D4 `record_of`, step 4, step 6 test)
- codex r1 F3 [blocker] push target checked earlier than it is used; path lower-cased => fixed (D8 check inside `git_writer`, D2 case rule)
- codex r1 F4 [blocker] drift check, prompt, change guard and handback checkout read identity from the file => fixed (D2 `aifactory.project_id`, step 4)
- codex r1 F5 [blocker] a non-raising `load` does not stop notifier, CLI or merge route => fixed (D5, steps 4 and 5)
- codex r1 F6 [blocker] a fix on another branch leaves `branch` pointing at the old one => fixed (D7)
- codex r1 F7 [blocker] record and file can differ between writes or after an older restore => fixed (D3 superseded values, D7 lock)
- codex r1 F8 [blocker] `null` in the Job env could mean an unreadable record => fixed (D6, step 6)
- codex r2: 5 findings
- codex r2 F1 [blocker] `source_suite.pinned_revision` could use a superseded SHA from the file => fixed (step 4)
- codex r2 F2 [blocker] a disagreeing archive could still publish success => fixed (D4, step 4, step 6 test)
- codex r2 F3 [blocker] a push-target refusal became a delivery error and the Triager went on to comment => fixed (D5, step 4)
- codex r2 F4 [blocker] the webhook check ran after the already-running, passed and stuck returns => fixed (step 5)
- codex r2 F5 [blocker] a reader taking the record before the file could reject a legitimate advance => fixed (D3 read order)
- codex r3: 3 findings
- codex r3 F1 [blocker] a late `attach_pr` could halt a co-mounted Job that reads the live workspace => rejected: no current dispatch is co-mounted; `dispatch_verify_job` raises when packing fails (`verify_dispatch.py:1007-1015`) and a packed Job mounts an `emptyDir`, not the workspace PVC (`kube_sandbox.py:215`)
- codex r3 F2 [blocker] source-suite verdicts still use the workspace SHA => fixed (step 4, `files:`)
- codex r3 F3 [blocker] a disagreeing archive could still publish success => fixed (D4, step 4, step 6 test)

- codex r4: 5 findings
- codex r4 F1 [blocker] a file changed after the Triager's stage gate is loaded without a halt before push and comment => fixed (D5, step 4)
- codex r4 F2 [blocker] the catalog migration CLI takes its write destination from `source.json` => fixed (step 4, `files:`)
- codex r4 F3 [blocker] a packed restore with publication off leaves a successful status beside a disagreeing file => fixed (D5, step 6)
- codex r4 F4 [blocker] `source_ref` in MCP task detail still comes from the file => fixed (D2, step 5)
- codex r4 F5 [blocker] the two demo scripts snapshot outside the ingest paths and write no record => rejected: they are developer scripts, not ingest paths; a record-less task runs and reports (D9), which is all they do (`schedule_planner`, then poll status), and the snapshot never wrote `source_branch` or `source_sha`

Round 3 ran against the spec's round 2 edits before the matching plan edits
had been written (the edit script stopped part way), so its F2 and F3 are the
round 2 findings seen again. Rounds 4 to 7 went beyond the usual three
because the last revision was unverified; round 4 also confirmed the round 3
F1 rejection.
- codex r5: 4 findings
- codex r5 F1 [blocker] a halt after the restore is lost if the process stops once the sentinel is written => fixed (step 6, the extracted status is marked before the copy)
- codex r5 F2 [blocker] that halt would also send its own completion and could patch a run the restore no longer owns => fixed (step 6)
- codex r5 F3 [blocker] the Triager re-check missed the `triaged_empty` path => fixed (D5, step 4)
- codex r5 F4 [blocker] a demo script could inherit a record left under its fixed ids => fixed (D9, step 2)
- codex r6: 3 findings
- codex r6 F1 [blocker] marking the archive failed before validation would let a nonterminal archive be restored => fixed (step 6)
- codex r6 F2 [blocker] record and file were written by separate steps, so an attach and an advance could lose each other's fields => fixed (D7, steps 1 and 5)
- codex r6 F3 the demo guard was checked for syntax only => fixed (step 2)
- codex r7: 0 findings
- codex diff r1 (run c369a061): 3 findings, checked against the code by the
  review step
- codex diff r1 F1 [P1] a relative remote URL normalised like a network origin, and local paths lost `.git` => fixed (Deviations)
- codex diff r1 F2 [P1] `update` replaced an unreadable `source.json` => fixed (Deviations)
- codex diff r1 F3 [P2] an unreadable `source.json` dropped the guard's recorded baseline => fixed (Deviations)
- codex diff r2 (run 74690b4c): 3 findings, on the head with the r1 fixes
- codex diff r2 F1 [P2] a record whose superseded entry is not a list passed a
  substring match or raised `TypeError` => fixed (`_read_record` requires lists)
- codex diff r2 F2 [P1, rated low] on a self-hosted SSH server `host:path` and
  `host:/path` normalise alike although they can be two repositories => accepted
  limit of D2 (`host/path`): a recorded https origin must still equal the scp
  form, and exploiting it needs both repositories on one host and a rewrite of
  the checkout's remote
- codex diff r2 F3 [P1] `pr_number` comes from the file => not a build defect:
  the approved spec leaves it out (it stays within the recorded repository);
  candidate for a follow-up issue
- codex diff r3 (run 3c2e51ab): 3 findings, each checked by the review step
- codex diff r3 F1 [P1, rated low] `normalize_remote` did not read a `file://`
  URL as git does, so another local repository could be accepted => fixed (Deviations)
- codex diff r3 F2 [P2] a skip for a missing record still counted accepted
  tests as committed => fixed (Deviations)
- codex diff r3 F3 [P2] an unparseable URL raised instead of being refused =>
  fixed (Deviations)
- implementer, while fixing r3 F1: the same cause affects `ssh://` URLs => fixed (Deviations)
- codex diff r4: 4 findings, each checked by the review step
- codex diff r4 F1 [P1, rated medium] an empty `repo_slug` was filled from the
  current project registration without comparing the recorded `origin`, so the
  report could go to another repository => fixed (Deviations)
- codex diff r4 F2 [P1] trimming made a remote naming a directory with trailing
  whitespace pass the push check => fixed (Deviations)
- codex diff r4 F3 [P1] `comment_repo` returns the bare slug when `origin` is
  another host, so `gh -R` picks its default host => accepted limit of D8: the
  same as `dev` passing `repo_slug`; no enterprise-host handling exists here
- codex diff r4 F4 [P1] two SSH users with the same `host:path` normalise alike
  => accepted limit of D2 (no user info), with r2 F2: both can be two
  repositories on a self-hosted SSH server
- review step, not blocking: with no record the outcome is not marked as a
  delivery failure although the warning says delivery failed => not changed (D9:
  an old task reports without failing)
- fifth diff review (head `f9b29393`), the last round: 3 findings
- r5 F1 [P1] a record with neither `repo_slug` nor `origin` skipped the
  comparison, so the request's slug was recorded on the project registration
  alone => fixed (Deviations)
- r5 F2 [P1] an `ssh://` URL and an scp URL that git sends as different paths
  normalised alike => fixed (Deviations)
- r5 F3 [P2] a malformed `source.json` made the fix advance refuse after it had
  moved the checkout => fixed (Deviations)
- review step, not blocking: with an empty slug and `origin` on another host or
  an SSH alias, `attach_pr` always answers 409 => not changed (fails closed)
- noticed while fixing r5 F2, not blocking: an http(s) URL with an encoded path
  and the same scp text still normalise alike => not changed; follow-up is to
  refuse `%` in every recorded or compared remote
- codex merge review of a87645a2: 2 findings
- codex merge review F1 [blocker] giving a stopped workspace back checks out the commit named in `source.json`, not in the record => fixed (restore uses the record and declines without a matching one; test fails on a87645a2)
- codex merge review F2 [blocker] a process death before the record is written pairs the new workspace with the old record, or with none, which `check` accepts => fixed (record written first; kill tests fail on a87645a2)
- codex merge review of d689c970: 3 findings
- codex merge review 2 F1 [blocker] when the old record cannot be put back, the stopped workspace is still published beside the new record => fixed (it stays in `.replaced` and the path is logged; `test_stopped_spec_stays_aside_when_its_record_cannot_be_given_back` fails on d689c970)
- codex merge review 2 F2 a second ingest process can enter while the stopped workspace is being replaced => rejected here: unchanged behaviour of `dev` (#1800), filed as #1843
- codex merge review 2 F3 an ingest killed before `status.json` cannot be retried => rejected here: unchanged behaviour of `dev` (#1800), filed as #1843

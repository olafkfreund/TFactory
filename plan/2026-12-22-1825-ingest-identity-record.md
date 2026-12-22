---
status: draft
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
  - apps/backend/agents/ci_native_lane.py # only if #1824 has merged
  - apps/backend/agents/verify_dispatch.py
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
first and find each place by name. No `coders:`.

## Decisions carried from the spec

- **D1** Record at `<root>/identity/<project_id>/<spec_id>.json`, beside
  `workspaces/`, written atomically at ingest from in-memory values. A failed
  write fails the ingest.
- **D2** Keys: `provider`, `repo_slug`, `repo`, `branch`, `source_branch`,
  `source_sha`, `aifactory.task_id`, `aifactory.api_url`, and `origin`
  (`host/path`, lower case, no user info, scheme or `.git`; from the registered
  clone URL, else `git remote get-url --push origin` in the base clone).
- **D3** Disagreement = a file key, non-empty, that differs from the record
  (also when the record lacks it). Absent or empty is fine.
- **D4** `load()` = file with identity keys replaced by the record's; no or
  unreadable record: keys removed, `identity_missing: True`. Never raises.
- **D5** Stage gate: `<stage>_failed`, phase `identity_mismatch`, field names
  only in `identity_error`. Handback webhook and `attach_pr`: 409. Nothing is
  deleted or repaired.
- **D6** Job env `TFACTORY_SOURCE_IDENTITY` = `{project_id, spec_id, record}`
  or `null`. When it or `WORKSPACE_URI` is set, no record file is read.
- **D7** Only `attach_pr` (fills an empty `repo_slug`, refuses another) and the
  fix-branch advance (`source_branch`, `source_sha`) change a record; record
  first, then file. Neither creates one.
- **D8** A live push requires every `git remote get-url --push --all origin`
  URL to normalise to the recorded `origin` (none recorded: refuse). A live PR
  comment passes `-R` from `repo_slug`, else the recorded origin
  (`owner/repo` for github.com, `host/owner/repo` otherwise), else is skipped.
- **D9** No record: run and report to disk; no push, comment, status, handback
  send or revert request; merge needs `target_branch`; completion event without
  repo or branch; `attach_pr` posts only to the request's `repo_slug`. No
  adoption, no backfill.
- Stated limit: host-run build steps under the control plane's own user could
  still write the identity directory. This is not OS isolation.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Every ingest path records identity outside the workspace | ingest tests (step 2) | pre-merge |
| O2 Record is the authority; disagreement stops the run | gate and side-effect tests (steps 3, 4) | pre-merge |
| O3 The Job takes identity from the control plane only | dispatch and loader tests (steps 1, 6) | pre-merge |
| O4 Record-less tasks take no repository action | record-less tests (step 4) | pre-merge |
| O5 Control-plane changes update the record | attach and advance tests (step 5) | pre-merge |

## Steps

1. New `apps/backend/agents/source_identity.py` (stdlib, `repo_ref`,
   `core.child_env.git_env`, `core.file_utils.write_json_atomic`):
   `record(spec_dir, source, origin_url=None)`, `load`, `check` (raises
   `IdentityMismatch`), `update(spec_dir, **keys)`, `halt(spec_dir, stage)`
   (through `workspace_status.write_status_patch`), `job_env(spec_dir)`,
   `normalize_remote`, `check_push_target(repo_dir, origin)`. The record path
   needs the `<root>/workspaces/<p>/specs/<s>` layout; `record` raises
   otherwise. New `tests/test_source_identity.py`: place; override; absent key
   fine; each key differing is a mismatch; corrupt record; env bound to ids;
   env `null` or `WORKSPACE_URI` ignores a planted file; URL forms (https,
   ssh, scp, path, with user info) → verify by
   `pytest tests/test_source_identity.py`
   Deps: none
   Traps: never log or store URL user info; git children use `git_env()`
   Skills: none
2. Record at ingest: `task_control.py` after the write at `:1142`
   (`clone_url`, else base clone) and, for `task_create_and_run`, after
   `_pin_handover_worktree` succeeds (`:1461-1474`) from `snap.to_dict()` plus
   `source_branch` and `source_sha`, inside the existing rollback;
   `integrations/pfactory/run.py:95-149` gains `project_dir`, passed by
   `run_target` (`:172`). Each before any Planner is scheduled → verify by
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
   `docs_emit_trigger.py:47`, `regression/notify.py:77`, and `ci_native_lane.py`
   if present (lane off when `identity_missing`). `_run_git_side_effect`
   (`:1615`): skip when `identity_missing`; before a live push call
   `check_push_target` and let the mismatch fail the Triager.
   `_run_pr_side_effect` (`:1666`): write the body to disk when
   `identity_missing` or no target; else D8's `-R`. Handback: never send when
   `identity_missing` (artifacts still written). Add a `seal_identity` fixture
   in `tests/conftest.py` (sets the D6 env) and use it in tests that expect
   identity → verify by
   `pytest tests/test_triager*.py tests/test_handback_*.py tests/test_docs_emit_341.py tests/test_regression_notify.py`
   Deps: 1
   Traps: `_correlation_key` must not rise in precedence; dry-run argv tests with
   plain dicts stay unchanged
   Skills: none
5. Control plane: `handback/rerun.py:advance_to_fix` calls `update` before the
   write at `:155`; `routes/handback.py:_complete_task_locked` calls `check`
   before advancing the worktree (`:303`) → 409; `routes/specs.py:attach_pr`
   (`:662-708`): `check` → 409, different `repo_slug` → 409, `update`, post to
   the request's or record's repo only, and not off GitHub;
   `routes/tfactory_tasks.py:235,428,1179` and `mcp_stdio/router.py:425` use
   `load` → verify by
   `pytest tests/test_specs_attach_pr.py tests/test_handback_rerun.py tests/test_handback_webhook.py tests/test_tfactory_routes_tasks.py tests/test_mcp_stdio_spec_tasks.py tests/test_tasks_correlation_issue.py apps/web-server/tests`
   Deps: 1
   Traps: error details carry field names, not server paths; `merge` with an
   explicit `target_branch` keeps working for record-less tasks
   Skills: none
6. `verify_dispatch.py`: `VerifyJobConfig` (`:595`) gains
   `source_identity: str = "null"`; `build_verify_job_manifest` adds the env
   (`:792`); `dispatch_verify_job` fills it from `job_env(spec_dir)` (`:1050`)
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

None yet.

## Evidence

None yet.

## Review triage

Pending the Codex plan review.

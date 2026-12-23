---
status: approved
issue: 1825
intent: intent/2026-12-22-1825-ingest-identity-record.md
---

# Spec: ingest identity record

Lines read at `origin/dev` `8769afc4`.

## Trace of `context/source.json`

Writers:

| Writer | When | Identity written |
|---|---|---|
| `workspaces/snapshotter.py:285` | `task_create_and_run` ingest | branch, `aifactory.task_id`/`api_url` |
| `tools_pkg/tools/task_control.py:1142` | spec ingest (HTTP and MCP) | provider, repo_slug, source_branch, source_sha |
| `tools_pkg/tools/task_control.py:1297` | pin of the handover worktree | source_branch, source_sha |
| `integrations/pfactory/run.py:136` | PFactory pickup | repo, branch |
| `portal_testing/visual_inspection_adapter.py:229` | published portal result | none |
| `server/routes/specs.py:687` | `attach_pr` | repo_slug (and pr_number) |
| `agents/handback/rerun.py:155` | fix-branch advance | source_branch, source_sha |
| `agents/handback/loop.py:record_cycle`, `handback/send.py:213` | handback bookkeeping | none |
| `agents/verify_workspace.py:374` | restore of the Job's pushed-back tree | copies the whole file, including anything changed inside the Job |
| repository build steps and agent sessions | any stage | anything |

Readers that act on or report identity: `triager.py` (`_load_source_meta`:
git push, PR comment, commit status, completion event, correlation key,
Backstage ref), `agents/planner.py:1112` (drift check, `source_sha`),
`prompts_pkg/prompts.py:656` (diff inspection, `source_branch`),
`agents/source_suite.py:94` (`pinned_revision`, `source_sha`, used by the
Planner, Evaluator and Triager),
`handback/change_guard.py:69` (`source_sha` baseline fallback),
`handback/trigger.py`, `handback/__main__.py`,
`handback/send.py` (correlation key; `_resolve_sut_dir` picks a project by
`aifactory.project_id`), `docs_emit_trigger.py`,
`regression/notify.py`, `routes/specs.py` `attach_pr`,
`routes/tfactory_tasks.py` (list, detail, merge), `mcp_stdio/router.py`.
The other readers use non-identity keys (target paths, base ref, cycle
counters, baselines, the issue number) and do not change.

Paths: a rerun (`rerun_pipeline`) re-enters at the Planner; a handback
(`/api/handback/aifactory-complete`) advances the worktree and then reruns.
TFactory has no operation that forks or copies a task. Ingest takes one
repository, so a pull request whose head is in a forked repository is not
modelled, before or after this change. Re-ingest is refused while
the spec directory exists, except PFactory pickup, which rewrites file and
record together.

## Design

New `apps/backend/agents/source_identity.py`, the only reader and writer of
identity.

- **D1. Record.** `<workspace root>/identity/<project_id>/<spec_id>.json`,
  a sibling of `workspaces/`, so it is never packed into or restored from a
  Job and lives on the same volume as the specs. Written atomically by every
  ingest from the values in memory, never by re-reading the file. A failed
  write fails the ingest.
- **D2. Identity keys.** `provider`, `repo_slug`, `repo`, `branch`,
  `source_branch`, `source_sha`, `source_ref`, `sha`, `aifactory.project_id`,
  `aifactory.spec_id`, `aifactory.task_id`, `aifactory.api_url`, plus
  `origin`: the normalised `host/path` of the clone URL (from the registered
  clone URL, else the base clone's push remote; user info dropped; the host
  lower-cased, the path only for github.com). No ingest records `sha` (the
  commit-status target), so a `sha` in the file is always a disagreement.
- **D3. Disagreement.** A key present and non-empty in the file whose value the
  record never held: neither the current one nor a superseded one. An absent or
  empty key is not a disagreement. A superseded value (kept by D7) is stale, not
  forged: it covers the moment between the record and file writes, a failed
  second write, and a Job archive packed before an advance. It is never used.
  The check reads the file first and the record second: a value in the file was
  in the record before it, so a concurrent update cannot look forged.
- **D4. `load(spec_dir)`** returns the file with identity keys replaced by the
  record's. With no record, or an unreadable one, the keys are removed and
  `identity_missing` is set. It never raises. The record can be named apart
  from the file read: packed completion reads an extracted temporary tree but
  takes identity from the record of the canonical spec directory. Any
  completion event built while the file disagrees reports failure.
- **D5. Gate.** At the start of the Planner, Generator, Evaluator and Triager a
  disagreement, or an unreadable record, writes `<stage>_failed`, phase
  `identity_mismatch`, and names the fields. Every other place that acts makes
  the same check itself: the handback webhook, `attach_pr` and the merge route
  answer 409; the handback sender (pipeline and CLI) and the revert request do
  not send; dispatch submits no Job. A push-target mismatch found by the git
  writer fails the Triager the same way, with field `origin`, before any comment
  or status. The Triager checks again after its last step that runs repository
  code, before either way of finishing. A packed restore of a disagreeing file
  restores the spec as failed, whether or not completion is published.
  Nothing is deleted or repaired.
- **D6. Verify Job.** Dispatch puts the record (or `null`) in the Job env
  `TFACTORY_SOURCE_IDENTITY`, bound to project and spec id. When that variable
  or `WORKSPACE_URI` is set, no record file is read. `null` means confirmed
  absence only: an unreadable record stops the dispatch.
- **D7. Control-plane changes.** `attach_pr` may fill an empty `repo_slug`
  (after its existing origin check) and refuses a different one; the
  fix-branch advance sets `source_sha`, `source_branch` and, where the record
  has one, `branch` (today the Triager prefers `branch`, so a fix on another
  branch would be pushed to the old one). Both go through one
  call that, under the spec's `worker_ref_lock`, updates the record first,
  keeping the replaced values as superseded, then merges the file.
- **D8. Push and comment target.** The git writer, immediately before its
  network fetch and again immediately before its push, compares every fetch
  and push URL of the checkout's `origin` (with `insteadOf` applied) with
  `origin` in the record; a difference is a mismatch. A live PR comment always passes `-R`, from `repo_slug` or else the
  recorded origin, so `gh` never picks a repository from checkout config.
- **D9. Tasks without a record** (created before this change). Stages run,
  verdicts and reports are written, and no identity is taken from the file:
  no git push; the PR comment body is written to disk; no commit status; the
  handback is prepared but not sent; no revert request; the merge route needs
  an explicit `target_branch`; the completion event has no repo or branch and
  falls back to the contract, handoff or synthetic correlation key.
  `attach_pr` posts only to a `repo_slug` the request itself names. There is no
  adoption of the file's values and no backfill; re-ingest under a new spec id
  restores side effects.

Also: `tfactory_migrate` no longer takes its destination from
`source.json` (`repo_path`/`repo_root`, which no code writes), and
`scripts/demo/*.py`, which snapshot directly, write no record and refuse to
run when one already exists for their ids.

## Alternatives rejected

- **Trust on first use** for old tasks: would record a value that may already
  have been rewritten.
- **Refuse old tasks outright:** loses verification results for no extra safety.
- **A database table:** needs a migration and async access from the sync
  pipeline, and the verify Job holds the database URL, so it is no stronger.
- **Signing the file:** needs a new secret, and code running as the control
  plane's user could read it.
- **Isolating build steps:** the complete answer, and much larger.

## Risks

- **Not OS isolation.** The record is out of reach of the verify Job and of
  changes made through the task workspace. Where build steps run in the
  control-plane pod or on a developer host as the same user, they could still
  write the identity directory. Closing that needs isolated build steps.
- In-flight and older tasks lose their side effects at deploy (D9).
- A registered clone URL that legitimately differs from the checkout's push
  remote would now refuse the push.
- Not covered: `pr_number` (stays within the recorded repository),
  `task_contract.json`, `correlation_key`, handback baselines and
  `status.json`, which build steps can also rewrite.
- A process running concurrently as the same user could still change git
  configuration between the check and the push (within the isolation limit).
- #1824 (CI-native lane) reads `provider`, `repo_slug` and `source_sha` from
  the file; whichever lands second switches it to `load`.

## Verification

- O1: tests for each ingest path check the record's place and content.
- O2: tests tamper each key and expect `identity_mismatch` with no agent
  session and no git or `gh` call; a changed push remote is refused.
- O3: a dispatch test checks the env; a loader test ignores a planted file.
- O4: a record-less task with live side effects on makes no outward call.
- O5: attach and fix-branch advance leave file and record in agreement.

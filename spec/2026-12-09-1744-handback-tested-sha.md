---
status: approved
issue: 1744
intent: intent/2026-12-09-1744-handback-tested-sha.md
---

# Spec: TFactory's handback names the commit it tested

## Design

**Which commit was tested.** TFactory has two ingest paths, and neither records the tested commit on its own:
- **AIFactory handover** (`task_create` → `workspaces/snapshotter.py`): this is the only path that writes `aifactory.api_url`, so it is the only path whose handbacks are actually posted. It records the handed-over branch commit as `sha_at_handover` (`snapshotter.py:107,224`) but never checks it out. The planner runs against the shared project checkout (`task_control.py:1249`), and with no `source_sha` the drift guard (`planner.py:_checkout_drift`) does nothing.
- **Spec ingest** (`create_spec_ingest_workspace`): writes `source_sha` and a `.worktree`. The drift guard refuses to plan when HEAD differs from `source_sha`.

**Owner decision (2026-12-09):** record the real HEAD. At every planner start, once `_planner_blocked` has passed, the planner records `git -C <project_dir> rev-parse HEAD` of the folder it is about to test into `status.json["tested_sha"]`. This covers initial runs, replans and reruns, which all go through `run_planner`. It records `None` when that fails, so a rerun never inherits an earlier value. On spec-ingest workspaces the drift guard makes this equal to `source_sha`.

**Change:**
1. `apps/backend/agents/planner.py`: a private `_head_sha(project_dir) -> str | None`, which returns the lower-cased 40-hex HEAD or `None`. `run_planner` calls `_write_status_patch(spec_dir, tested_sha=_head_sha(project_dir))` right after the `_planner_blocked` check.
2. `apps/backend/agents/handback/send.py`: a private `_tested_sha(spec) -> str | None`. It reads `status.json["tested_sha"]` and returns it lower-cased only if it is 40 hex characters. A missing file, a non-dict or a bad value gives `None`. `send_correction` puts it in the payload and in `findings/handback_request.json`. `default_sender` adds `"tested_sha"` to the POST body. `None` is sent as JSON `null`, which AIFactory treats as absent (AIFactory `apps/web-server/server/routes/execution.py:171`, `tested_sha: str | None = Field(None)`).

TFactory's write-back commit (`status.json["git_writer"]`, made after the planner) is never read. AIFactory's stale reply needs no new code: TFactory has no resend loop, and the reply stays in `SendResult.response`.

**Known limits:**
- On the handover path, the shared checkout could move between planner start and evaluation.
- With `TFACTORY_TRIAGER_GIT_WRITE=1`, a rerun on the handover path tests TFactory's own pushed write-back commit, because nothing fetches the fixer's work first. The handback then names that commit truthfully. AIFactory rejects it as stale if the fixer has pushed since. The post-merge pin and fetch issues remove this case. A separate TFactory issue will pin the snapshot path (check out `sha_at_handover` in its own worktree, under the drift guard).

## Alternatives rejected

- **Send `sha_at_handover`.** It is not guaranteed to be what was tested, because nothing checks it out.
- **Pin the snapshot path's checkout in this change.** That's a larger, heavy-tier change with concurrency risk. It gets its own issue.
- **Read HEAD at send time.** The triager may have written tests to the branch by then.
- **Send AIFactory's fix-completed `head_sha`.** Nothing fetches the fixer's commits before a rerun.

## Risks

- A workspace planned before this change has no `tested_sha` and sends `null`. AIFactory accepts that.
- A `git` failure records `None`, and the handback omits the commit. That is the same as today.

## Verification

- O1: `tests/test_planner.py`: `run_planner`, or the helper it calls, records the git HEAD of `project_dir` as `status.json["tested_sha"]`, and `None` when the folder is not a git repo. `tests/test_handback_send.py`: the payload, `handback_request.json` and the `default_sender` body carry `status.json["tested_sha"]`, lower-cased.
- O2: `tests/test_handback_send.py`: `send.py` never reads `git_writer`, and a missing, non-dict or malformed value gives `None`. `tests/test_planner.py`: a run whose HEAD is unknown records `None` over an earlier value.

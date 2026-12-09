---
status: approved
issue: 1744
intent: intent/2026-12-09-1744-handback-tested-sha.md
---

# Spec: TFactory's handback names the commit it tested

## Design

**Which commit was tested.** Every TFactory run verifies exactly `context/source.json["source_sha"]`. The ingest writer records it from the spec worktree (`agents/tools_pkg/tools/task_control.py:875-922`). The planner refuses to plan when the checkout's HEAD differs from it (`agents/planner.py:1071-1140`, `_checkout_drift`), and that covers reruns too, because `rerun_pipeline` re-plans against the same worktree. So `source_sha` is the tested commit. TFactory's write-back commit (`triager.py:1638-1660`, recorded under `status.json["git_writer"]`) is never read.

**Change**, in `apps/backend/agents/handback/send.py`:

1. Add a private `_tested_sha(spec: Path) -> str | None`. It reads `spec / "context" / "source.json"` and returns `source_sha` lower-cased if it is exactly 40 hex characters, otherwise `None`. Any read or parse error also returns `None`.
2. `send_correction` sets `payload["tested_sha"] = _tested_sha(spec)`.
3. `default_sender` adds `"tested_sha": payload.get("tested_sha")` to the POST body. A `None` value is sent as JSON `null`. AIFactory's request model declares `tested_sha: str | None = Field(None)` (AIFactory `apps/web-server/server/routes/execution.py:171`), so `null` is the same as absent.
4. `findings/handback_request.json` records `tested_sha` too, for audit.

**AIFactory's stale reply** (`{"success": false, "rejected": true, "stale": true}`) needs no new code. TFactory sends a handback once per finished run and has no resend loop (`agents/handback/trigger.py:60-100`). The reply is kept in `SendResult.response` as today.

## Alternatives rejected

- **Persist AIFactory's fix-completed `head_sha` and send that.** A rerun re-tests the spec's existing worktree. The planner's drift guard pins it to `source_sha`, and nothing fetches the fixer's commits, so `head_sha` would name code the run did not test. That rerun gap is filed separately.
- **Read `git rev-parse HEAD` of the worktree at send time.** By then the triager may have written tests to the branch, which is the commit we must not send.

## Risks

- A workspace ingested before `source_sha` existed sends no `tested_sha`. AIFactory accepts that.

## Verification

- O1: `tests/test_handback_send.py`: with `context/source.json` holding a 40-hex `source_sha`, the captured payload and the `default_sender` POST body both carry it, lower-cased.
- O2: the same file: a write-back SHA under `status.json["git_writer"]["commit_sha"]` is never sent; a missing or malformed `source_sha` gives `None`. The existing `tests/test_handback_*.py` pass.

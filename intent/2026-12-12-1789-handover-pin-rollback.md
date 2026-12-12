---
status: approved
issue: 1789
author: olafkfreund
---

# Intent: a handover that cannot read `context/source.json` fails cleanly and unwinds

## Problem

`task_create_and_run` creates the spec dir, snapshots the AIFactory spec, then calls `_pin_handover_worktree` (`apps/backend/agents/tools_pkg/tools/task_control.py:1105-1135`), which adds the git worktree and rewrites `context/source.json`. The caller catches only `SnapshotError` (`:1304`). When `source.json` is missing or corrupt at that point (a truncated write, an outside delete), `json.loads(source_path.read_text(...))` at `:1130` raises `FileNotFoundError` or `JSONDecodeError` past the handler. The tool call ends in an exception instead of an error result, and the half-made workspace stays: a retry hits the "spec_dir already exists" guard (`:1264`).

The rollback itself (`:1307-1310`) is `shutil.rmtree(spec_dir)` only. On this path the worktree was already added, so even once the rollback runs, the base clone keeps a registered worktree entry (until a later `git worktree prune`) and the per-spec ref `refs/tfactory/specs/<spec_id>`, which holds the build's objects.

Found in the #1769 bug hunt. Reachable only through an I/O fault; low priority.

## Proposed outcome

- **O1.** When `context/source.json` is missing or corrupt after the worktree is pinned, `task_create_and_run` returns an error result naming the fault; no exception escapes.
- **O2.** After that failure the spec dir is gone, the base clone lists no worktree for the spec and has no `refs/tfactory/specs/<spec_id>`, and a retry of the same handover succeeds.
- **O3.** The existing unwinds (missing branch, worktree warning, unimportable snapshotter) and the successful handover behave as today.

## Affected users and systems

TFactory handover intake (`task_create_and_run`, MCP and the AIFactory handover). One function and its caller in `task_control.py`.

## Constraints

- `_add_spec_worktree` (same file, lines 560-700) is not edited: TFactory#1788 (branch `fix/1788-handback-advance-keeps-worktree`) is changing it around lines 669-695. Both PRs touch the file; this one stays out of that function.
- A failed pin that never added a worktree keeps today's behaviour, including an older ref a failed pin preserved.
- Cleanup is best-effort and must not turn a setup error into an exception.

## Open questions

None.

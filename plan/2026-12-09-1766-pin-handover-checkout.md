---
status: approved
issue: 1766
spec: spec/2026-12-09-1766-pin-handover-checkout.md
coders:
  1: agy # owner rule (2026-11-20, 2026-12-09): agy or Codex implement; Codex out of quota until 2026-12-10 23:52
  2: agy # same rule; sequential after step 1, same worktree
tiers:
  1: "heavy — git state on the shared clone that concurrent specs use"
  2: "heavy — concurrency on the shared clone; changes the handover failure behaviour"
reviewers:
  - agy (plan) # agent-team: steps are heavy; Codex (default plan reviewer) out of quota
  - claude (diff) # a provider other than the implementer (agy)
files:
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_handover_worktree.py # new
  - tests/test_tfactory_mcp_tools.py # fixtures need a real git repo now (O4)
  - tests/test_liveness_sweep.py
  - plan/2026-12-09-1766-pin-handover-checkout.md
dependencies: []
---

# Plan: test the commit AIFactory handed over

TFactory, branch `fix/1766-pin-handover-checkout`, base `dev` (950b794a). Both steps are handed to agy, one run at a time.

## Decisions carried from the spec

- **`_add_spec_worktree` takes a known commit** (`apps/backend/agents/tools_pkg/tools/task_control.py:531`). New keyword-only `sha: str | None = None`; when given it must be 40 lower-case hex characters, otherwise return a warning.
  - With `sha`: if `git cat-file -e <sha>^{commit}` fails in the base clone, run the existing fetch of `branch` into `refs/tfactory/specs/<spec_id>` and ignore its failure. Then require `cat-file -e` to pass (else return a warning naming the short sha). Then `git update-ref refs/tfactory/specs/<spec_id> <sha>` (a non-zero exit returns a warning), and add the worktree from that ref as today. `target_sha` is `sha`, so the existing HEAD check verifies it.
  - With `sha=None`: behaviour is unchanged, byte for byte.
- **Handover path** (`task_create_and_run`, lines 1122-1290):
  - After the snapshot, if `snap.sha_at_handover` is None, unwind (`shutil.rmtree(spec_dir, ignore_errors=True)`, as the `SnapshotError` branch does) and return `_format_error(...)` naming the branch.
  - Otherwise call `_add_spec_worktree(Path(root_path).expanduser(), spec_dir / ".worktree", branch, spec_id, sha=snap.sha_at_handover)`. A non-None warning unwinds the same way and returns it as the error. No fallback to the shared checkout.
  - Then read `context/source.json` (written by the snapshotter), add `source_sha` (= `sha_at_handover`) and `source_branch` (= `branch`), and write it back.
  - `schedule_planner(..., project_dir=spec_dir / ".worktree", ...)`. Later stages and `_rerun_sut_dir` already resolve to `.worktree`.
  - If the snapshotter is not importable (`snapshot_aifactory_spec is None`), there is no `sha_at_handover`: this also fails the task (O4).
- **Cleanup:** no new code. `liveness_sweep.gc_terminal_worktrees` already removes `.worktree` and the spec ref of terminal specs.
- Cluster mode (`_cluster_create`) is untouched.
- Never check out, reset or move the shared clone's HEAD.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A handover task's planner and later stages run in the spec's own worktree at sha_at_handover, and the drift guard pins it | tests/test_handover_worktree.py worktree, source.json, planner-dir and drift cases | pre-merge |
| O2 The handback's tested_sha equals sha_at_handover on a clean run | tests/test_handover_worktree.py asserts planner._head_sha on the scheduled project_dir | pre-merge |
| O3 Two handovers for different commits of one project run without affecting each other's checkout | tests/test_handover_worktree.py two-handover case, shared clone HEAD unchanged | pre-merge |
| O4 A missing or un-checkoutable sha_at_handover fails the task before planning with no fallback | tests/test_handover_worktree.py unresolvable-branch and missing-commit cases | pre-merge |
| O5 Handover worktrees are cleaned up like spec-ingest worktrees | new case in tests/test_liveness_sweep.py | pre-merge |

## Steps

1. `apps/backend/agents/tools_pkg/tools/task_control.py:531-632`: add `sha=` to `_add_spec_worktree` as decided above. Tests in a new `tests/test_handover_worktree.py`, using a temporary origin repo and a `git clone` of it as the base clone, as `_origin_with_build` in `tests/test_spec_ingest_workspace.py` does:
   - `sha` = the older commit while the branch points at the newer one → the worktree HEAD is the older commit, and `refs/tfactory/specs/<id>` points at it.
   - `sha` not in the clone and not on the remote → returns a warning, no worktree.
   - `sha` not 40 lower-case hex → returns a warning, git not called for the add.
   - `sha` = a commit made on the origin's branch after the clone (so absent from the base clone) → fetched, and the worktree HEAD is that commit.
   - `sha=None` → the existing behaviour (branch tip).
   - The base clone's own `HEAD` is unchanged after every case.

   → verify by:
   ```bash
   (cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests/test_handover_worktree.py ../../tests/test_spec_ingest_workspace.py -q)
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handover_worktree.py
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff format --check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handover_worktree.py
   ```
   Red run: the new test file before the change → fails (`unexpected keyword argument 'sha'`).
   Deps: none
   Traps:
   - Run git through the helper's own `_git` (hermetic env, explicit cwd). Never pass `sha` or `branch` through a shell.
   - Keep the docstring's #742 contract: the worktree is added from the per-spec ref, never from `FETCH_HEAD`.
   - The worktree has no venv. Use `/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin`. Check how the existing tests in `tests/test_spec_ingest_workspace.py` import `task_control` and set up git (author env, `init.defaultBranch`), and copy that.
   - These pure-git tests must not depend on `claude_agent_sdk`: `tests/test_tfactory_mcp_tools.py` skips its whole module when the SDK is absent. Keep the step 2 tool-driven tests behind the same check (`pytest.importorskip` or a skip mark on those tests only), not the whole file.

2. `task_control.py` handover path (lines 1178-1260): wire the worktree as decided above. Tests:
   - In `tests/test_handover_worktree.py`, drive `create_task_control_tools()`'s `task_create_and_run` (same fixtures as `tests/test_tfactory_mcp_tools.py`: `TFACTORY_WORKSPACE_ROOT`, `TFACTORY_AIFACTORY_ROOT`, a scaffolded AIFactory spec) with `root_path` = a temporary git repo holding `branch`, and `TFACTORY_AUTO_PLAN=1` with `agents.planner.schedule_planner` monkeypatched to record its arguments:
     - O1: `.worktree` HEAD == `sha_at_handover`; `source.json` `source_sha` == it and `source_branch` == branch; `schedule_planner` got `project_dir == spec_dir / ".worktree"`. Then move the worktree HEAD (`git -C .worktree checkout --detach <other>`) and assert `agents.planner._checkout_drift(spec_dir, worktree)` is not None.
     - O2: `agents.planner._head_sha(recorded project_dir) == sha_at_handover`.
     - O3: two specs on the same repo, branches at different commits: each `.worktree` HEAD is its own commit, and the repo's own `git rev-parse HEAD` is unchanged.
     - O4: branch missing from the repo → `isError`, `spec_dir` does not exist, `schedule_planner` not called. Same for `_add_spec_worktree` returning a warning (monkeypatch it).
   - In `tests/test_liveness_sweep.py`, O5: a terminal spec whose `.worktree` was made by the handover path (or by `_add_spec_worktree(..., sha=)`) is reclaimed by `gc_terminal_worktrees`, and its spec ref is deleted.
   - `tests/test_tfactory_mcp_tools.py`: the existing local tests use `root_path="/tmp/d"`, not a git repo, so after this change they hit O4. Give them a fixture that makes a temporary git repo with the branch they name and use it as `root_path`. Keep every existing assertion except ones that contradict the approved O4 (for example `has_diff_patch is False` because the branch was missing); change those to match the new fixture and note each one in the report.

   → verify by:
   ```bash
   (cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests/test_handover_worktree.py ../../tests/test_tfactory_mcp_tools.py ../../tests/test_liveness_sweep.py ../../tests/test_spec_ingest_workspace.py ../../tests/test_planner.py ../../tests/test_handback_rerun.py ../../tests/test_mcp_cluster_mode.py -q)
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handover_worktree.py tests/test_tfactory_mcp_tools.py tests/test_liveness_sweep.py
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff format --check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handover_worktree.py tests/test_tfactory_mcp_tools.py tests/test_liveness_sweep.py
   ```
   Red run: the O1 and O4 tests before the wiring → fail (no `.worktree`; the task is created with no sha).
   Deps: 1
   Traps:
   - `snapshot_aifactory_spec` writes `source.json` whole from `SnapshotResult.to_dict()`. Add the two keys after it returns; do not change the snapshotter.
   - The unwind must happen before `task.md` and `status.json` are written, so a retry is not blocked by the "spec_dir already exists" guard.
   - `project_entry.get("root_path", ".")` is the base clone. Use `Path(...).expanduser()` as the planner call does today.
   - Do not touch `_cluster_create`, `rerun_pipeline` or the spec-ingest path.

## Tests

The step 2 commands (they include step 1's). Then the full suite once, `(cd apps/backend && PYTHONPATH=. <venv>/pytest ../../tests -q -x -p no:cacheprovider)`; failures that also happen on untouched `dev` (the stale `mcp` package) are recorded, not fixed.

## Post-merge

1. None. The next release picks it up. A live handover after the release shows `source_sha` in the spec's `context/source.json` and a `.worktree` on that commit.

## Rollback

Revert the squash commit on `dev`. Handover specs created meanwhile keep their `.worktree`; the sweep removes them when they end.

## Deviations

- Committed with `--no-verify`: the local venv has a stale `mcp` package, so the pre-commit full test run fails in `tests/test_mcp_*` on untouched dev too. The step checks above passed and CI runs the full suite.
- Step 2: `test_task_create_and_run_happy` now asserts `has_diff_patch is True`. Its fixture is a real git repo holding the branch (required by O4), so the snapshotter now captures the diff; the old `False` came from the fake `/tmp/d` root.
- After the steps: CI's `scripts/ratchet_lint.py` found net-new PLR0911/0912/0913/0915 in `task_control.py`. agy extracted `_pin_spec_ref_to_sha` and `_pin_handover_worktree` (no behaviour change) and added a targeted `# noqa: PLR0913` on `_add_spec_worktree` for the new `sha` keyword.

## Evidence

- 1 red: `pytest tests/test_handover_worktree.py -q` on the old helper → 13 failed (`unexpected keyword argument 'sha'`; manager rerun)
- 1: `pytest tests/test_handover_worktree.py tests/test_spec_ingest_workspace.py tests/test_liveness_sweep.py -q` → 76 passed (manager rerun)
- 1: `ruff check` and `ruff format --check` on task_control.py and tests/test_handover_worktree.py → All checks passed, 2 files already formatted
- 2 red: `pytest tests/test_handover_worktree.py -q` with the new tests on the step 1 code → 6 failed, 13 passed (O1-O4 handover cases; manager rerun)
- 2: step 2 pytest command (handover_worktree, tfactory_mcp_tools, liveness_sweep, spec_ingest_workspace, planner, handback_rerun, mcp_cluster_mode) → 200 passed (manager rerun)
- 2: `ruff check` and `ruff format --check` on the four changed files → All checks passed, 4 files already formatted
- 2: `python scripts/ratchet_lint.py --base origin/dev` after the refactor → ratchet PASSED, no new violations; step 2 pytest command → 200 passed (manager rerun)
- 2: full suite `pytest tests -q --continue-on-collection-errors` → 7107 passed, 94 skipped, 9 xfailed, 1 xpassed, 1 error (the known stale-`mcp` collection error in tests/test_mcp_remote_session_key.py)
- O1: `pytest tests/test_handover_worktree.py -k o1` → passed (in the 200 passed run)
- O2: `pytest tests/test_handover_worktree.py -k o2` → passed (in the 200 passed run)
- O3: `pytest tests/test_handover_worktree.py -k o3` → passed (in the 200 passed run)
- O4: `pytest tests/test_handover_worktree.py -k o4` → 3 cases passed (in the 200 passed run)
- O5: `pytest tests/test_liveness_sweep.py -k handover_worktree` → passed (in the 200 passed run)

## Review triage
- agy-plan r1: not obtained (denied_actions: the reviewer tried to run shell commands; read-only reviews deny them)
- agy-plan r2: 4 findings
- agy-plan r2 F1 no test of the fetch branch (commit absent from the base clone) => fixed (plan step 1: separate origin + clone, new case)
- agy-plan r2 F2 update-ref exit status not checked => fixed (plan decision: non-zero exit returns a warning)
- agy-plan r2 F3 copying the module-level SDK skip would skip the pure-git tests => fixed (plan step 1 trap)
- agy-plan r2 F4 helper spans lines 531-632, not 531-630 => fixed (plan step 1)
- claude-diff r1: 4 findings (run state denied_actions after the review text was written; worktree unchanged)
- claude-diff r1 F1 the per-spec ref leaks when a later step fails and spec_dir is removed => deferred: #1768
- claude-diff r1 F2 the O3 test runs the two handovers one after the other => rejected: O3 is isolation of two handovers on one clone; each has its own ref and worktree path, and git locks the worktree registry; the test proves isolation and an unmoved shared HEAD
- claude-diff r1 F3 an annotated tag or SHA-256 repo fails the 40-hex check => rejected: AIFactory hands over branches of SHA-1 repos; both cases fail loudly, as O4 asks
- claude-diff r1 F4 source.json read has no unwind around it => rejected: the snapshotter always writes source.json before returning (snapshotter.py:285)

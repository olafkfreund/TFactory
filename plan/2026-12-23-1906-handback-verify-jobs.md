---
status: approved
issue: 1906
spec: spec/2026-12-23-1906-handback-verify-jobs.md
tiers:
  1: "heavy - money and security: a send starts a paid correction with the shared token"
  2: "light - documentation"
reviewers:
  - agy (plan)  # independent check of who sends and when
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-23-1906-handback-verify-jobs.md
  - spec/2026-12-23-1906-handback-verify-jobs.md
  - plan/2026-12-23-1906-handback-verify-jobs.md
  - apps/backend/agents/handback/trigger.py
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/verify_workspace.py
  - tests/test_verify_workspace.py
  - guides/aifactory-handback.md
  - docs/environment-reference.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the hand-back works for verify Jobs (#1906)

A verify Job (`TFACTORY_VERIFY_EXEC=kubejob`) gets no `TFACTORY_HANDBACK_*`
variable, so `SEND=1` sends nothing. The Job also has no AIFactory token or
address. So the control plane sends after it restores the Job's result.

Rules, Decided by the manager on the owner's pre-approval of 2026-12-23:

- The Job never gets `TFACTORY_HANDBACK_SEND` or `APP_API_TOKEN`.
- Only `TFACTORY_HANDBACK_PREPARE` is added to the Job's list.
  `TFACTORY_HANDBACK_MAX_CYCLES` is read only by the control plane.
- Send only when `judged_this_run(status)` is true.
- At most once, also across two control-plane processes (claim file). A stop
  between claim and send loses the send.
- A symlink at or directly under `findings/` or `context/`: write and send nothing.
- The restore never takes the loop keys from the Job.
- No other setting is added to the Job.

## Done when

| Outcome | Proven by (`tests/test_verify_workspace.py`) | When |
|---|---|---|
| O1 a failing Job result is handed back when sending is on, with or without a webhook | `test_restored_verify_result_is_handed_back_once_by_the_control_plane`, `test_a_result_finished_by_the_completion_retry_is_handed_back` | pre-merge |
| O2 nothing is sent by default | the first of those, `send=None` cases | pre-merge |
| Nothing is sent for an unfinished run or a rewritten address | the first of those, `generated_empty` and `http://evil` cases | pre-merge |
| O3 `PREPARE=0` works in a Job | `test_verify_job_gets_the_prepare_flag_but_never_the_send` | pre-merge |
| O4 the Job never holds the AIFactory token | the same test | pre-merge |
| One result is sent once | `test_a_second_process_does_not_send_the_same_result` | pre-merge |
| A refused restore sends nothing | `test_a_refused_restore_is_not_handed_back` | pre-merge |
| A Job's symlink is not written through | `test_a_symlink_from_the_job_is_never_written_through` | pre-merge |
| A Job cannot lift the cycle cap | `test_a_job_cannot_reset_the_correction_cycle` | pre-merge |

## Steps

1. The code and its tests.
   - `apps/backend/agents/verify_dispatch.py`:
     - `build_verify_job_manifest`: add `"TFACTORY_HANDBACK_PREPARE"` to the
       triager tuple, with the comment that `SEND` is left out on purpose.
     - New `_hand_back(spec_dir, ref, data_root)`: `ref` is the reference the
       caller just restored (not read again: a rerun may have replaced it).
       Build the claim path `<data_root>/.handback-claims/uuid5(job_id/dispatch_id)`,
       call `handback_restored`. It never raises. Add a `shortcut:` comment:
       one POST at a time inside the tick.
     - Call it in `restore_packed_workspaces_once` when `ok` (in
       `asyncio.to_thread`), and in `_retry_packed_completions` when
       `_deliver_packed_completion` returns True.
   - `apps/backend/agents/handback/trigger.py`: add
     `handback_restored(spec_dir, claim)`. Order: `_send_enabled()` and
     `judged_this_run(...)`; no symlink in `findings/` or `context/`;
     make the claim folder; `claim.touch(exist_ok=False)`; `maybe_handback`.
   - `apps/backend/agents/verify_workspace.py`, `restore_spec_from_workspace`:
     before `_copy_spec_tree`, `_keep_loop_state(src, spec_dir)` edits the
     unpacked copy: remove a link at `context` or `context/source.json`; drop
     `correction_cycle`, `last_failure_signature`, `round1_ledger` and put the
     control plane's values in; an unreadable file becomes the control plane's.
   - `tests/test_verify_workspace.py`: the tests above.
     → verify by `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py`
   Deps: none
   Traps: tests need a temporary HOME. Do not move the send into the Job.
   Skills: none
2. Documentation.
   - `guides/aifactory-handback.md`: a "With verify Jobs" section before
     "When AIFactory cannot take it yet": packed workspaces only; the settings
     `SEND=1` needs on the pod; the symlink and stop-between cases.
   - `docs/environment-reference.md` (`TFACTORY_HANDBACK_SEND`): one sentence.
   - `CHANGELOG.md`, Unreleased, Fixed: one line with (#1906).
     → verify by reading the diff
   Deps: 1
   Traps: none
   Skills: none

## Post-merge

1. Nothing is sent on the cluster. factory-gitops sets no
   `TFACTORY_HANDBACK_SEND`, `TFACTORY_AIFACTORY_API_URL`,
   `TFACTORY_SELF_API_URL` or `APP_INBOUND_HANDBACK_*` (read 2026-12-25).
   Turning sending on needs them all; `APP_API_TOKEN` is already set.

## Tests

`pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` and the
hand-back, source identity, completion, ingest and triager tests. All pass.
Without the code change the manifest, sending, retry, second-process and
cycle-count tests fail.

## Rollback

Revert the commit. `<data_root>/.handback-claims/` may stay.

## Deviations

- The restore also keeps the control plane's `handback_sha` and
  `guard_base_sha`: only the hand-back code on the control plane writes them, and
  they guard the re-test (diff review F3).
- An unreadable `context/source.json` from the Job is dropped instead of
  overwritten; the control plane's own file stays either way.

## Evidence

- 1 red: `pytest tests/test_verify_workspace.py` with the old code from origin/dev → 9 failed, 155 passed
- 1: c60c5043
- 1: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` → 329 passed
- 1: `pytest -n 4` on all tests except docker, helm, rmux and postgres → 8233 passed, 71 skipped
- 1: `pytest tests/test_verify_workspace.py tests/test_handback*.py` after the last import change → 459 passed
- 2: guides/aifactory-handback.md
- O1: `pytest tests/test_verify_workspace.py` → passed, part of the 459
- O2: `pytest tests/test_verify_workspace.py` → passed, part of the 459
- O3: `pytest tests/test_verify_workspace.py` → passed, part of the 459
- O4: `pytest tests/test_verify_workspace.py` → passed, part of the 459

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 [blocker] The loop keys are put back after the copy, so a link at context/source.json is read or erased before the symlink check, and absent keys or an unreadable file are not covered => fixed (plan/2026-12-23-1906-handback-verify-jobs.md)
- agy-plan r1 F2 The claim is named from worker_ref.json read again after the lock, which a rerun may have replaced, and the claim folder may be missing => fixed (plan/2026-12-23-1906-handback-verify-jobs.md)
- agy-plan r1 F3 The outcome table does not name the unfinished-run and rewritten-address cases => fixed (plan/2026-12-23-1906-handback-verify-jobs.md)
- agy-plan r1 F4 An empty TFACTORY_HANDBACK_PREPARE means off in the pod but is not forwarded => rejected: every setting in that list counts an empty value as not set, and the documented way to turn it off is 0
- agy-diff r1: 3 findings
- agy-diff r1 F1 [blocker] The identity check reads context/source.json through a packed link before the link is removed => fixed (apps/backend/agents/verify_workspace.py)
- agy-diff r1 F2 A broken source.json is still copied when the control plane has none, and a folder of that name fails the write => fixed (apps/backend/agents/verify_workspace.py)
- agy-diff r1 F3 A Job can still set handback_sha and guard_base_sha, which guard the re-test (what it sends through its own result, such as the tested commit, is accepted in the spec) => fixed (apps/backend/agents/verify_workspace.py)

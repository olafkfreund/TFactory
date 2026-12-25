---
status: approved
issue: 1928
---

# Intent: two writers of one file must not share a temporary file (#1928)

## Problem

Six writers put new data in a temporary file with a fixed name next to the
target, then rename it over the target. Two writers at the same time share that
file. One can rename the other's half-written data into place, and the other's
rename then fails because the file is gone.

The issue names `_io.write_json`. The same pattern is in five more places:

| Writer | File written |
|---|---|
| `apps/backend/agents/regression/_io.py` `write_json` | regression runs, `latest`, `baseline`, quarantine |
| `apps/backend/agents/flaky_history.py` `_write_store` | flaky history |
| `apps/backend/agents/regression/coverage_trend.py` `_write` | coverage trend |
| `apps/backend/tests_catalog/io.py` `save_catalog` | `tests-catalog.json` |
| `apps/backend/emit/docs/targets/repo.py` `publish` | docs `registry.json` |
| `apps/backend/agents/evaluator.py` `_maybe_stamp_red_proof` | `verdicts.json` |

Checked on `dev` at `3872281b`: two processes writing one file 2000 times each
through `write_json` gave 432 failed writes or torn reads out of 4000.

## Proposed outcome

- **O1.** Two writers of one file both succeed, and the file holds one whole
  write.
- **O2.** A failed write leaves the old file and no temporary file.
- **O3.** The files keep the permission bits they have today.

## Affected users and systems

The verify pipeline, which writes and reads these files. The portal reads them
and also writes some: the coverage trend (`routes/coverage.py`) and, through an
on-demand regression run (`routes/regression.py`), the run files. So the portal
is one of the concurrent writers. No host or deployment change.

## Constraints

No new dependency, setting or lock. Use the shared helper that exists. File
mode and durability (no fsync) stay as they are.

## Open questions

Settled. Decided by the manager on the owner's pre-approval of 2026-12-23:

- Fix all six writers, not only the one the issue names.
- Lost updates (two writers each read, change and write back) are not part of
  this issue. The last whole write wins, as today.
- `verify_workspace._copy_file` also uses a fixed name (`.<name>.tf-restore`).
  It is left alone: its caller holds the workspace writer lock.
  `handback/rerun.py` `previous_run.tmp` is a directory swap, not a file write,
  and is left alone.

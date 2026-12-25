---
status: approved
issue: 1928
spec: spec/2026-12-25-1928-unique-temp-names.md
tiers:
  1: "heavy - concurrency: the shared atomic write and six writers"
  2: "light - changelog and one guide line"
reviewers:
  - agy (plan)  # independent check of the list of writers and the mode change
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1928-unique-temp-names.md
  - spec/2026-12-25-1928-unique-temp-names.md
  - plan/2026-12-25-1928-unique-temp-names.md
  - apps/backend/core/file_utils.py
  - apps/backend/agents/regression/_io.py
  - apps/backend/agents/regression/coverage_trend.py
  - apps/backend/agents/flaky_history.py
  - apps/backend/agents/evaluator.py
  - apps/backend/tests_catalog/io.py
  - apps/backend/emit/docs/targets/repo.py
  - tests/test_atomic_temp_names.py
  - tests/test_tests_catalog.py
  - CHANGELOG.md
  - docs/tests-catalog.md
dependencies: []
---

# Plan: two writers of one file do not share a temporary file (#1928)

Six writers use a fixed temporary name (`<target>.tmp`) and rename it over the
target. Two writers at once can publish each other's half-written data, and one
rename fails. All six move to `core.file_utils.atomic_write`, which already
uses a unique name.

Rules, Decided by the manager on the owner's pre-approval of 2026-12-23:

- Fix all six writers listed in step 1.
- The six keep their mode (`0666` less umask) through `perms=0o666`. All other
  callers of `atomic_write` keep `0600`.
- Keep the `json.dumps` arguments of each writer. Add no fsync and no lock.
- Leave `verify_workspace._copy_file` (runs under the workspace writer lock)
  and `handback/rerun.py` `previous_run.tmp` (a directory swap).
- One guide names the temporary file, `docs/tests-catalog.md` (`save_catalog`).
  It changes, with `CHANGELOG.md` and the `tests_catalog/io.py` docstring.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 two writers both succeed | `pytest tests/test_atomic_temp_names.py` (`test_two_writers_both_succeed`) | pre-merge |
| O2 a failed write leaves the old file only | same file (`test_failed_write_keeps_old_file_and_no_temp`, `test_failed_body_keeps_old_file_and_no_temp`) | pre-merge |
| O3 modes unchanged | same file (the two mode tests) | pre-merge |

## Steps

1. Code and tests → verify by `pytest tests/test_atomic_temp_names.py tests/test_tests_catalog.py`
   - `core/file_utils.py` `atomic_write`: add `perms: int = 0o600`; replace
     `mkstemp` and `os.fdopen` with `open(tmp, mode, encoding=..., opener=...)`,
     where `tmp` is `filepath.parent / f".{filepath.name}.tmp.{secrets.token_hex(8)}"`
     and the opener is `os.open(path, O_WRONLY | O_CREAT | O_EXCL | O_BINARY-if-present, perms)`.
     One `try` holds the `open`, the body and `os.replace`; it catches
     `BaseException` (Ctrl-C, `SystemExit`), unlinks (a missing file is
     ignored) and raises again. Never close the descriptor by hand: `open()`
     does it when it fails. Drop the `tempfile` import; update the docstring.
   - `agents/regression/_io.py` `write_json`,
     `agents/flaky_history.py` `_write_store`,
     `agents/regression/coverage_trend.py` `_write`,
     `emit/docs/targets/repo.py` `publish` (registry only),
     `agents/evaluator.py` `_maybe_stamp_red_proof`,
     `tests_catalog/io.py` `save_catalog`: write inside
     `with atomic_write(path, perms=0o666) as f:`. Drop their rename lines
     and the `mkdir` of the target's folder (`atomic_write` makes it). Keep
     `self._root.mkdir` in `publish`: the plan page is written there first. In `tests_catalog/io.py` also drop `_CATALOG_TMP`,
     `_catalog_tmp_path` and `import os`.
   - `tests/test_atomic_temp_names.py`: new. The draft is
     `/tmp/claude-1000/s/816111508701/scratchpad/wave4/tf1928-tests/test_atomic_temp_names.py`
     (not in the patch). Cases, for each of the six writers: two threads held
     at `os.replace` both succeed; a failing `os.replace` keeps the old file and
     leaves no temporary file; with umask `022` the file is `0644`. For
     `atomic_write` itself: `OSError` and `KeyboardInterrupt` in the body keep
     the old file; an unknown `encoding` raises `LookupError` and leaves no
     temporary file; with umask `022` the default mode is `0600`. `publish` into a
     missing folder writes the page. Red-proof stubs are patched
     before the threads start.
   - `tests/test_tests_catalog.py`
     `test_save_catalog_no_tmp_file_left_on_disk`: assert the folder holds only
     the catalog, since the old name no longer exists. Module docstring: the
     same wording.
   Deps: none
   Traps: the test holds writers by patching `os.replace`, which `Path.replace`
   calls on Python 3.12.
   Skills: none
2. `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one entry for #1928.
   In `docs/tests-catalog.md`, `save_catalog`: replace `.json.tmp` with a
   uniquely named temporary file in `.tfactory/`.
   Deps: 1
   Traps: none
   Skills: none

## Post-merge

None. It ships with the next release.

## Tests

`pytest tests/test_atomic_temp_names.py tests/test_tests_catalog.py` → 74
passed with the fix. The new file alone on the old code: 14 failed, 9 passed
(the six two-writer cases, the six failed-rename cases, the
`KeyboardInterrupt` body case and the failed-open case fail, the last with
`Bad file descriptor` masking the `LookupError`; the mode cases, the `OSError` body case and
the missing-folder case pass, as intended: they guard against regressions).

Related tests, on the trial copy. In `tests/`: 146 files, 3371 passed, 3
failed, 2 skipped. In `apps/web-server/`, run from that folder: 9 files, 197
passed. The files are chosen by:

```
names='atomic_write|write_json_atomic|file_utils|flaky_history|coverage_trend|evaluator|tests_catalog|RepoDocsTarget|write_json|record_coverage|save_catalog|fast_mode|task_lock|workspace_status|source_identity|verify_workspace|review_lane|verify_dispatch|task_control|rerun|ci_native_lane|recovery|tfactory_tasks'
grep -rlE "\b($names)\b|agents\.regression|integrations\.pfactory" tests apps/web-server/tests --include='test_*.py' | grep -vE '^tests/(docker|helm|rmux|postgres)/'
```

The 3 failures are
`test_contract_signature.py::test_contract_without_markers_is_not_checked` and,
in `test_spec_ingest_workspace.py`, `test_scheduler_failure_has_reason` and
`test_gherkin_creates_workspace`. The same three fail on the old code when the
tree is a git repository, as the trial copy is.

`ruff check` and `ruff format --check` on the changed Python files: clean.

Pre-merge gate: the CI ratchet (`.github/workflows/ratchet.yml`: ruff and
`mypy --strict` on changed files, blocking) and its `ruff format --check`. The
ratchet script was not run locally.

Two processes writing one file through `write_json`, 2000 times each: 432
failed writes or torn reads on the old code, 0 with the fix.

## Rollback

Revert the commit. No data or schema changes.

## Deviations

## Evidence

- 1 red: `pytest tests/test_atomic_temp_names.py` on dev → 14 failed, 9 passed
- 1: `pytest tests/test_atomic_temp_names.py` → 23 passed
- 1: `pytest -n 4` on the related tests → 3603 passed, 7 skipped, 6 xfailed
- 2: CHANGELOG.md
- O1: `pytest tests/test_atomic_temp_names.py` → passed within the 23
- O2: `pytest tests/test_atomic_temp_names.py` → passed within the 23
- O3: `pytest tests/test_atomic_temp_names.py` → passed within the 23

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 plan drops the repo.py publish mkdir that the page write needs => fixed (plan/2026-12-25-1928-unique-temp-names.md step 1 keeps self._root.mkdir; the patch code keeps it; guard test_publish_creates_a_missing_root in tests/test_atomic_temp_names.py)
- agy-plan r1 F2 interrupt during os.fdopen leaks the temporary file => fixed (apps/backend/core/file_utils.py now uses open() with an opener inside one try that catches BaseException; open() closes its own descriptor; tests/test_atomic_temp_names.py test_failed_open_leaves_no_temp; spec and plan updated)
- agy-plan r1 F3 default-mode test does not pin the umask => fixed (tests/test_atomic_temp_names.py test_atomic_write_stays_private_by_default sets umask 022)
- agy-diff r1: 1 finding
- agy-diff r1 F1 unused monkeypatch parameter => fixed (tests/test_atomic_temp_names.py)

---
status: approved
issue: 1648
spec: spec/2026-12-05-1648-freeze-review-scope.md
coders:
  1: claude # Wave is Claude-only by owner decision; the team's implementer runs steps 1-6 in order in one session.
  2: claude # Same session as step 1.
  3: claude # Same session as step 1.
  4: claude # Same session as step 1.
  5: claude # Same session as step 1.
  6: claude # Same session as step 1.
tiers:
  1: "standard — new pure classifier and payload fields, with regression tests"
  2: "standard — new persisted loop state with a backward-compatibility rule, with tests"
  3: "standard — new renderer section, with tests"
  4: "light — a few changed lines in one route and one CLI message, checked by the webhook tests"
  5: "light — documentation and skill snippets, checked by tests/test_skills.py"
  6: "light — run the checks, no edits"
reviewers:
  - codex (plan) # Independent check of the plan against the code before approval.
  - codex (diff) # Independent check of the diff against this plan after step 6.
files:
  - apps/backend/agents/handback/request.py
  - apps/backend/agents/handback/loop.py
  - apps/backend/agents/handback/render.py
  - apps/backend/agents/handback/__main__.py
  - apps/web-server/server/routes/handback.py
  - .claude/skills/tfactory-fixloop/SKILL.md
  - guides/aifactory-handback.md
  - tests/test_handback_request.py
  - tests/test_handback_loop.py
  - tests/test_handback_webhook.py
  - plan/2026-12-05-1648-freeze-review-scope.md
dependencies: []
---

# Plan: Freeze the review scope after round 1 of the handback loop

Line numbers refer to `origin/dev` at `9780e493`.

## Approved decisions (copied from the spec)

Problem: every handback round treats every `reject` verdict as a blocker, so a
later round can raise a blocker nobody reported in round 1 and the loop runs
to its cap. Failures also have no id of their own.

- **D1.** `finding_id(test_id)` is `"F-" + sha256(str(test_id).encode()).hexdigest()[:10]`
  (`str()` because the verdict validator accepts a non-string `test_id`).
  `Failure` gains `finding_id` (property), `harm` (property, returns `reason`)
  and `category: str | None = None` (field). `Failure.to_dict()` adds the keys
  `finding_id`, `category`, `harm`. Existing keys and values do not change.
- **D2.** `context/source.json` gains
  `"round1_ledger": {"failing": [...], "accepted": [...], "failing_files": [...], "accepted_files": [...]}`.
  `failing` / `accepted` are the sorted `str(test_id)` of the round-1 entries
  with verdict `reject` / `accept`; the `_files` lists are the sorted test
  file paths (`test_file`, else `file`) of the same entries that have one. The
  file is a second identity, because the re-run re-plans and the Planner may
  rename an unchanged test. File identity is the file name without its
  directory (`os.path.basename`), because the same file can be written as a
  relative path in one run and an absolute path in the next; the ledger
  stores paths as given and the classifier compares names. A pure
  `round1_ledger(verdicts)` in `request.py`
  builds it. `record_cycle` writes it only when it is given `verdicts`,
  `cycle == 1`, and the key is absent. It is never overwritten. No ledger means
  round 1: no demotion, no category. A legacy `source.json` (no ledger, any
  cycle) behaves as today and never gets a ledger after cycle 1.
- **D3.** `blocker_category(entry, ledger)` returns the first match, else
  `None` (= note): `a` `str(test_id)` in `ledger["failing"]` or the entry's
  test file in `ledger["failing_files"]`; `b` the same against `accepted` /
  `accepted_files`; `c` the entry has a non-empty `acceptance_criterion` or
  `ac`; `d` the entry's lane (`lane`, else `modality`) equals `"security"`.
  (c) reads the verdict entry only, never the plan's `rationale`: every
  planned test has a rationale, so that would block everything.
- **D4.** `build_correction_request` keeps its signature and reads the ledger
  from its `source` argument. With a ledger, classified rejects go to
  `failures` (with the letter) and the rest to a new
  `CorrectionRequest.notes`. `to_dict()` adds `"notes"`. `nothing_to_hand_back`
  is unchanged, so a notes-only run is not handed back. `trigger.py` and
  `__main__.py` do not change.
- **D5.** `failure_signature(verdicts, ledger=None)`: with a ledger it returns
  blockers only. `decide_loop` keeps its logic; its "passed" reason becomes
  "no blocking failures remain". Sorting of ids uses `str` keys so mixed
  numeric and string ids cannot raise; payload values are not converted.
- **D6.** The webhook route and the fixloop skill read the ledger, pass it to
  `failure_signature`, and pass `verdicts` to `record_cycle`. The CLI
  (`__main__.py`) says when the only rejects are notes.
- **D7.** The markdown shows the finding id (and category) per failure and a
  `## Notes (non-blocking)` section. No harm line in the markdown.

Not in this plan: refusing malformed findings, a fresh attempt after the last
round, any AIFactory change, any change to the Triager's own status.

## Steps

1. `apps/backend/agents/handback/request.py` and `tests/test_handback_request.py`: ids, classifier, notes.
   - `request.py:23`: add `import hashlib`. `request.py:27-31`: add
     `"blocker_category"`, `"finding_id"` and `"round1_ledger"` to `__all__`.
   - After `_FAILING_VERDICTS` (`request.py:41`): add
     `finding_id(test_id: str) -> str` (D1) and a private
     `_ledger(source: dict) -> dict | None` that returns
     `source.get("round1_ledger")` when it is a `dict`, else `None`. Add a
     private `_entry_file(entry) -> str | None` returning
     `entry.get("test_file") or entry.get("file")`, and
     `round1_ledger(verdicts: dict) -> dict` (D2): skip entries that are not
     dicts or have no `test_id`; apply `str()` to every id before sorting.
   - `Failure` (`request.py:44-67`): add field `category: str | None = None`
     after `reasons`; add properties `finding_id` and `harm`; add the three
     keys to `to_dict()` after the existing ones.
   - `CorrectionRequest` (`request.py:70-105`): add field
     `notes: list[Failure] = field(default_factory=list)` after `visual_plan`;
     add `"notes": [f.to_dict() for f in self.notes]` to `to_dict()`.
   - After `_is_failing` (`request.py:123-124`): add
     `blocker_category(entry: dict, ledger: dict) -> str | None` (D3). Read the
     four ledger lists with `ledger.get(...) or []` so a ledger with a missing
     key cannot raise. Compare `str(entry.get("test_id"))` and
     the basename of `_entry_file(entry)` against the basenames of the ledger
     files; a missing file never matches.
   - `build_correction_request` (`request.py:165-197`): `ledger = _ledger(source)`;
     inside the loop compute
     `category = blocker_category(entry, ledger) if ledger is not None else None`,
     pass `category=category` to `Failure(...)`, and append to `notes` instead
     of `failures` when `ledger is not None and category is None`. Change
     the existing sort key (`request.py:189`) to `str(f.test_id)` and sort
     `notes` the same way; pass `notes=notes` to `CorrectionRequest`.
   - Tests (append to `tests/test_handback_request.py`, reuse `SOURCE` and
     `TRIAGE`): with `source = {**SOURCE, "round1_ledger": {"failing": ["t_old"], "accepted": ["t_was_ok"]}}`
     and rejects `t_old`, `t_was_ok`, `t_ac` (has `acceptance_criterion`),
     `t_sec` (`"lane": "security"`), `t_new` (none of these): `failing_tests`
     holds the first four with categories `a`, `b`, `c`, `d`; `notes` holds
     only `t_new`. Without a ledger the same verdicts give five
     `failing_tests`, all `category` `None`, and `notes == []`. The
     `finding_id` of `t_old` is equal in both requests, starts with `F-`, and
     is in `to_dict()`. `harm == reason`. A ledger that is not a dict
     (`"round1_ledger": []`) behaves as no ledger. A notes-only request has
     `nothing_to_hand_back is True`. A round-1 reject
     `{"test_id": "old-slug", "test_file": "tests/test_x.py"}` that comes back
     as `{"test_id": "new-slug", "test_file": "tests/test_x.py"}` is category
     `a` (ledger built with `round1_ledger`), and so is the same entry
     with `"test_file": "/abs/workspace/tests/test_x.py"`. Verdicts with `test_id: 123`
     next to a string id: `round1_ledger`, `build_correction_request` (with
     and without a ledger) and `to_dict()` do not raise, and the numeric
     entry has a finding id. This fixture has no `acceptance_criterion` on
     ordinary rejects, like real Evaluator output; only `t_ac` names one.
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q tests/test_handback_request.py tests/test_handback_283.py tests/test_handback_send.py tests/test_reason_provenance.py tests/test_correlation_sync.py`
   Deps: none
   Traps: `Failure` and `CorrectionRequest` are frozen dataclasses; a new
   field must have a default and come last. Do not change the `reason` value, the `test_id` value in `to_dict()` (a
   numeric id stays numeric there, only the ledger and the hash use `str()`),
   or the order of existing keys (`tests/test_handback_283.py:67` and
   AIFactory's validator read `reason`). `request.py` must not import from
   `loop.py` (step 2 imports the other way). #1647 edits this package in
   parallel: touch only the lines named here.

2. `apps/backend/agents/handback/loop.py` and `tests/test_handback_loop.py`: ledger state and blocker-only fingerprint.
   - `loop.py:26`: add `from .request import blocker_category, round1_ledger`.
     `loop.py:31-38`: add `"read_round1_ledger"` to `__all__`.
   - `failure_signature` (`loop.py:70-76`): new signature
     `failure_signature(verdicts: dict, ledger: dict | None = None)`. Keep the
     existing filter; when `ledger is not None`, also require
     `blocker_category(entry, ledger) is not None`.
   - After `read_loop_state` (`loop.py:120-132`, unchanged): add
     `read_round1_ledger(spec_dir) -> dict | None`: read `source.json` the
     same way; return the `round1_ledger` value when it is a `dict`, else
     `None`.
   - `record_cycle` (`loop.py:135-146`): add keyword `verdicts: dict | None = None`.
     Before the write: when `verdicts is not None and cycle == 1 and "round1_ledger" not in data`,
     set `data["round1_ledger"] = round1_ledger(verdicts)`.
   - `record_cycle` (`loop.py:145`): `sorted(failure_signature, key=str)`.
     `decide_loop` (`loop.py:98`): reason `"no blocking failures remain"`.
   - Update the module docstring's "Loop state" paragraph (`loop.py:19-21`) to
     name `round1_ledger`.
   - Tests (append to `tests/test_handback_loop.py`, reuse `_seed_source`):
     `record_cycle(cycle=1, verdicts=...)` writes the ledger with all four
     lists sorted; a second `record_cycle(cycle=1, verdicts=<different>)` and a
     `record_cycle(cycle=2, verdicts=<different>)` both leave it unchanged; `record_cycle(cycle=2, verdicts=...)` on a file with no
     ledger writes none; `record_cycle` without `verdicts` writes none (the
     existing round-trip test stays green unmodified);
     `read_round1_ledger` returns `None` for a missing file, a missing key and
     a non-dict value; `failure_signature(verdicts, ledger)` drops a brand-new
     reject and keeps an `a` reject; with only a brand-new reject it returns
     `set()` and `decide_loop(cycle=1, current_failures=set(), previous_failures={"x"}, cap=2)`
     is `passed`; `failure_signature(verdicts)` without a ledger is unchanged;
     `record_cycle(cycle=1, failure_signature={123, "t_bad"}, verdicts=<both rejected>)`
     does not raise and stores both.
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q tests/test_handback_loop.py`
   Deps: 1
   Traps: inside `record_cycle` the keyword argument `failure_signature`
   shadows the module function of the same name: do not call
   `failure_signature(...)` there, use `round1_ledger(verdicts)`.
   Do not change the two-value return of `read_loop_state` (callers unpack two
   values). Keep the `cycle == 1` condition: without it a legacy workspace at
   cycle 1 would record round 2 as "round 1".

3. `apps/backend/agents/handback/render.py` and `tests/test_handback_request.py`: ids and notes in the markdown.
   - Summary (`render.py:52-57`): after the `**Source:**` line add
     `- **Non-blocking notes:** <n>` only when `request.notes` is not empty.
   - Failure block (`render.py:62-72`): after the `**Verdict:**` line add
     ``- **Finding:** `<finding_id>` `` plus ` (category <letter>)` when
     `f.category` is set.
   - After the failures section and before the visual section
     (`render.py:74`): when `request.notes` is not empty, add
     `## Notes (non-blocking)`, a blank line, a quoted line saying these
     findings are new in this round, outside the frozen review scope, and must
     not be fixed in this correction, then per note a
     ``### <test_id>  (`<finding_id>`)`` heading followed by `*_reason_md(f)`
     and a blank line.
   - Tests (append to `tests/test_handback_request.py`): a round-2 request
     with one blocker and one note renders the blocker's finding id with
     `(category a)`, `**Non-blocking notes:** 1`, the notes heading and the
     note's test id; `**Failing tests:** 1`. A request with no ledger renders
     the finding id, no `(category`, and no `## Notes`.
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q tests/test_handback_request.py tests/test_reason_provenance.py tests/test_handback_send.py`
   Deps: 1
   Traps: print a note's reason only through `_reason_md` so model-written
   text keeps its "LLM-authored" label (#1195, `tests/test_reason_provenance.py`).
   The renderer must stay deterministic (no time, no randomness).

4. `apps/web-server/server/routes/handback.py:190-223`, `apps/backend/agents/handback/__main__.py:50-52` and `tests/test_handback_webhook.py`: use the ledger in the webhook; honest CLI message.
   - `__main__.py:50-52`: when `request.nothing_to_hand_back` and
     `request.notes` is not empty, print
     `Nothing to hand back — <n> reject(s) are non-blocking notes (outside the round-1 review scope).`
     instead of the existing line; exit code stays 0.
   - Add `read_round1_ledger` to the lazy import (`handback.py:190-195`).
   - `handback.py:201`: `current = failure_signature(verdicts, read_round1_ledger(spec_dir))`.
   - `handback.py:223`: add `verdicts=verdicts` to the `record_cycle` call.
   - `tests/test_handback_webhook.py`:
     - `test_retest_fires_rerun` (line 83): also assert
       `source["round1_ledger"]["failing"] == ["t_bad"]` and
       `source["round1_ledger"]["accepted"] == ["t_ok"]` (the seeded verdicts
       have no file, so both `_files` lists are empty).
     - `_settle_with_new_failure` (line 133): leave `t_ok` out of the accepted
       list when it is in `failures`.
     - `test_failing_verdict_drives_bounded_loop_to_needs_human` (line 145):
       change the round-2 failure from `("t2",)` to `("t_ok",)` (accepted in
       round 1, category `b`) and the round-3 failure from `("t3",)` to
       `("t1",)` (category `a`); fix the two comments. The assertions
       (retest cycle 1, retest cycle 2, stuck at the cap, `needs_human`) stay.
     - New test: seed `failures=("t1",)`, call once (retest), settle with
       `failures=("t_new",)`, call again: `action == "passed"`,
       `reason == "no blocking failures remain"`, and
       `source["round1_ledger"]["failing"] == ["t1"]` (not overwritten).
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q tests/test_handback_webhook.py`
   Deps: 2
   Traps: keep the import lazy inside the handler as it is now. The route
   reads `verdicts.json` before the re-run starts, so at cycle 0 it is the
   round-1 run: do not move `record_cycle` after `rerun_pipeline`.
   `test_no_progress_failing_verdict_is_stuck_before_cap` must stay green
   unmodified (same test fails again = category `a`).

5. `.claude/skills/tfactory-fixloop/SKILL.md` and `guides/aifactory-handback.md`: documentation.
   - `SKILL.md:63-69` (decision snippet): import `read_round1_ledger`; use
     `cur = failure_signature(verdicts, read_round1_ledger(spec))`.
   - `SKILL.md:87-92` (cycle bump snippet): import `read_round1_ledger`; keep
     the verdicts in a variable; compute `cur` the same way; call
     `record_cycle(spec, cycle=cycle + 1, failure_signature=cur, verdicts=verdicts)`.
   - `SKILL.md:77` ("passed" action): replace "tests are green, the feature
     is fixed" with: no blocking failures remain; if `findings/triage_report.md`
     still lists rejects, they were demoted to non-blocking notes and are
     reported, not fixed.
   - `SKILL.md:36-40` (decision table): add one sentence below the table: from
     round 2, only rejects in the frozen review scope count as failures (still
     failing since round 1, broken by the repair, tied to an acceptance
     criterion, or in the security lane); other rejects are listed as
     non-blocking notes in the hand-back.
   - `guides/aifactory-handback.md:57`: extend the `context/source.json` row
     to name `round1_ledger` and add one sentence after the table with the
     same rule and the new payload keys (`finding_id`, `category`, `harm`,
     `notes`).
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q tests/test_skills.py`
   Deps: 2
   Traps: `tests/test_skills.py:290` requires the literal
   `agents.handback <spec_dir> --send` to stay in the skill and to come before
   any `task_apply_correction(` call. Do not edit skill frontmatter.

6. Whole-change check, no edits: run the commands under Tests; confirm
   `git diff --stat origin/dev` lists only the paths in `files:` plus
   `intent/` and `spec/` for this slug.
   → verify by the commands under Tests
   Deps: 1, 2, 3, 4, 5
   Traps: the pre-commit hook runs the repository test suite and needs
   `apps/backend/.venv` (a symlink to the main clone's venv, already present
   in the team worktree and excluded from git). Never skip hooks.

## Post-merge

1. None. No deployment step, no migration: the new `source.json` key is
   written lazily on the next first correction of a workspace.

## Tests

From the repo root:

```
env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q \
  tests/test_handback_*.py tests/test_reason_provenance.py \
  tests/test_correlation_sync.py tests/test_skills.py
env -u PYTHONPATH apps/backend/.venv/bin/python -m ruff check apps/backend/agents/handback apps/web-server/server/routes/handback.py tests/test_handback_request.py tests/test_handback_loop.py tests/test_handback_webhook.py
env -u PYTHONPATH apps/backend/.venv/bin/python -m ruff format --check apps/backend/agents/handback apps/web-server/server/routes/handback.py tests/test_handback_request.py tests/test_handback_loop.py tests/test_handback_webhook.py
git diff --check origin/dev
```

Expected: all tests pass, ruff reports nothing, no whitespace
errors. `env -u PYTHONPATH` is needed on this host: the inherited Nix
`PYTHONPATH` otherwise shadows the venv's pytest.

## Rollback

Revert the merge commit. The `round1_ledger` key left in existing
`source.json` files is ignored by the old code. AIFactory needs no rollback:
it ignores the added payload keys.

## Draft review

Codex plan review, round 1 (`codex exec --sandbox read-only`, 2026-12-05):
NOT READY, four confirmed findings.

- F1 (high, confirmed): the re-run re-plans, so an unchanged failing test can
  get a new id and miss the ledger. Fixed in part: the ledger also records
  test files and (a)/(b) match on id or file (D2, D3, step 1). Not fixed: a
  test whose id and file both change; recorded as a risk in the spec, a stable
  identity across re-planning is a separate change.
- F2 (high, confirmed as a fact): ordinary Evaluator rejects carry no
  `acceptance_criterion`, so (c) rarely applies. Not changed, by decision:
  the only other source is the plan's `rationale`, which every planned test
  has, and using it would make every reject a blocker. Recorded in D3 and in
  the spec's risks; the step 1 fixture now has ordinary rejects without the
  field.
- F3 (medium, confirmed): a numeric `test_id` would raise in `.encode()` and
  the best-effort hook would drop the whole hand-back. Fixed: `str()` in the
  hash and the ledger, with a mixed-id test (D1, step 1).
- F4 (medium, confirmed): the fixloop skill would say "tests are green" for a
  notes-only run. Fixed: step 5 changes the message.
- Also taken: a second ledger write at `cycle=1` is tested (step 2); the
  unverifiable "120 passed" baseline was removed.

Codex plan review, round 2 (same command, 2026-12-05): NOT READY, four
confirmed findings. Round 2 was the last round allowed; the fixes below were
not reviewed again.

- F1 (high, confirmed): mixed numeric and string ids still raise in the
  request sort (`request.py:189`) and in `sorted(failure_signature)`
  (`loop.py:145`); both exist today. Fixed: `str` sort keys in steps 1 and 2,
  with a mixed-id `record_cycle` test.
- F2 (high, confirmed): the same file can be spelled as a relative or an
  absolute path. Fixed: file identity is the basename (D2, step 1), with a
  relative/absolute test.
- F3 (medium, confirmed): a renamed test that matches by file still gets a
  new finding id and looks like progress to the loop. Not fixed: it needs a
  test identity that survives re-planning, which is a separate change. The
  cap still bounds the loop. Recorded in the spec's risks.
- F4 (medium, confirmed): the webhook reason and the CLI still said "no
  failing tests". Fixed: `decide_loop` reason (step 2, asserted in step 4) and
  the CLI message (step 4).
- Unverified by the reviewer: it could not run pytest in its read-only
  sandbox. The designer ran the baseline: the existing handback, provenance
  and correlation tests pass on `9780e493`.

## Deviations

- Steps 1 and 2 (ratchet): the CI ratchet (`scripts/ratchet_lint.py`, ruff
  strict bar and `mypy --strict` no-regression) blocked the first version.
  File identity uses `pathlib.PurePath(...).name` instead of
  `os.path.basename` (ruff PTH119); the result is the same for the relative
  and absolute paths D2 names. New signatures use `dict[str, Any]` instead of
  a bare `dict`, and `finding_id` takes `object`, because D1 allows a
  non-string id. `_entry_file` returns `str(...)` of the path.
- Step 1: `round1_ledger` removes duplicate ids before sorting.
- Step 4 (ratchet): the CLI builds the reason and prints once, so
  `__main__.py` gains no `print` (ruff T201). The printed text is as planned.
- Step 4: `test_retest_fires_rerun` asserts the whole ledger dict (all four
  lists), which is stricter than the two keys the plan names.
- Diff review r1 (Codex): `build_correction_request` keeps a `test_id` of `0`
  instead of replacing it with `(unknown test)`, so its finding id matches the
  ledger entry `"0"`; the skill's decision snippet prints
  `sorted(cur, key=str)` so mixed numeric and string ids do not crash it.

## Evidence

Run in the task worktree; exit codes are from the commands.

- Plan test set (`tests/test_handback_*.py`, `tests/test_reason_provenance.py`,
  `tests/test_correlation_sync.py`, `tests/test_skills.py`): 184 passed, exit 0.
- After the diff-review fixes: `tests/test_handback_*.py` and
  `tests/test_skills.py`: 145 passed, exit 0.
- `ruff check`, `ruff format --check`, `git diff --check`: exit 0.
- `scripts/ratchet_lint.py --base origin/dev` (ruff and mypy): passed, exit 0.
- Pre-commit hook on the fix commit: 802 passed, 1 skipped.
- Not checked: a live AIFactory receiver reading the new `notes` and
  `finding_id` payload keys. Both are additive keys.

## Review triage

Diff review by Codex, read-only, two rounds.

- CONFIRMED, fixed: the skill's decision snippet crashed on mixed numeric and
  string ids (`.claude/skills/tfactory-fixloop/SKILL.md`). See Deviations.
- CONFIRMED, fixed: a verdict with `test_id: 0` was renamed to
  `(unknown test)`, so its finding id did not match the ledger
  (`apps/backend/agents/handback/request.py`). See Deviations.
- REFUTED by the reviewer, not changed: the two-dot scope command in step 7
  lists paths that `dev` changed after the branch point. The three-dot diff
  lists 13 paths, all in the plan's scope.
- Round 2: both fixes verified, no new blocking finding. The reviewer could
  not run the test suite in its read-only sandbox (no temporary directory),
  so its verdict stayed "not ready"; the suite passed in the worktree.

---
status: approved
issue: 1648
intent: intent/2026-12-05-1648-freeze-review-scope.md
---

# Spec: Freeze the review scope after round 1 of the handback loop

## Design

All changes are in `apps/backend/agents/handback/` and its two callers. The
logic is pure: no LLM call, no network.

### D1. Finding id, category and harm (`request.py`)

- `finding_id(test_id) -> str` returns `"F-" + sha256(str(test_id))[:10]`.
  `str()` because the verdict validator accepts a non-string `test_id`.
  It depends on the test id only, so the same test has the same id in every
  round and after an AIFactory correction, without AIFactory echoing anything.
- `Failure` gains:
  - `finding_id` (property, computed from `test_id`),
  - `harm` (property, returns `reason`; no new text is generated),
  - `category: str | None = None` (dataclass field, last, with a default).
- `Failure.to_dict()` adds the keys `finding_id`, `category` and `harm`.
  Every existing key keeps its name and value.

### D2. Round-1 ledger (`loop.py`, stored in `context/source.json`)

```json
"round1_ledger": {
  "failing": ["<test_id>", ...], "accepted": ["<test_id>", ...],
  "failing_files": ["<test_file>", ...], "accepted_files": ["<test_file>", ...]
}
```

- `failing` is every test with verdict `reject` in round 1; `accepted` is
  every test with verdict `accept`. Both are sorted lists of `str(test_id)`.
  Test ids are stored, not finding ids, because the finding id is a pure
  function of the test id and the test id stays readable.
- `failing_files` and `accepted_files` are the sorted test file paths
  (`test_file`, else `file`) of the same entries, when the entry has one. The
  re-run re-plans (`rerun.py` starts the Planner in `initial` mode), and the
  Planner may give an unchanged test a new id. The test file is a second
  identity that the re-run normally keeps.
- File identity is the file name without its directory. The Evaluator may
  write the same file as a relative path in one run and an absolute path in
  the next, and a pure function cannot know the workspace root. The ledger
  stores the paths as given; the classifier compares file names. Two test
  files with the same name in different directories match each other, which
  errs towards blocking.
- The ledger is built by a pure `round1_ledger(verdicts) -> dict` in
  `request.py`, next to the classifier that reads it.
- `record_cycle(spec_dir, *, cycle, failure_signature, verdicts=None)` writes
  the ledger only when `verdicts` is given, `cycle == 1` and the key is not
  present yet. It never overwrites it. At that moment `findings/verdicts.json`
  still holds the round-1 run, in both the webhook and the skill flow.
- `read_round1_ledger(spec_dir) -> dict | None` returns the ledger, or `None`
  when `source.json` is missing or unreadable, or the key is absent or not an
  object. `read_loop_state` keeps its two-value return.
- No ledger means round 1: nothing is demoted and no category is set. This is
  also the behaviour for a `source.json` written before this change, including
  one that is already at `correction_cycle >= 1`: the `cycle == 1` condition
  stops a later round from being recorded as "round 1".

### D3. Classifier (`request.py`)

`blocker_category(entry: dict, ledger: dict) -> str | None` takes one `reject`
verdict entry and returns the first category that applies, or `None`:

| Category | Rule |
| --- | --- |
| `a` | `str(test_id)` is in `ledger["failing"]`, or the entry's test file is in `ledger["failing_files"]` (round-1 finding still failing) |
| `b` | `str(test_id)` is in `ledger["accepted"]`, or the entry's test file is in `ledger["accepted_files"]` (passed in round 1, the repair broke it) |
| `c` | the entry has a non-empty `acceptance_criterion` or `ac` |
| `d` | the entry's lane (`lane`, else `modality`) is `security` |

`None` means the reject is a non-blocking note.

- (c) reads only what the verdict entry itself states (the same two keys the
  builder already copies into `acceptance_criterion`). The Planner writes a
  criterion into every subtask's `rationale`; using that would make every
  planned test a blocker and the freeze would never demote anything. Ordinary
  Evaluator rejects do not carry the field today, so (c) applies only to
  verdicts that name a criterion explicitly.
- Matching on the file as well as the id errs towards blocking: a new test
  added to a file that had a round-1 failure counts as (a).
- `security` is the only safety lane name TFactory knows
  (`agents/task_contract.py`, `_KNOWN_LANES`). Verdicts carry no structured
  signal for data loss or a leak, so (d) cannot detect those without a model
  call; such a reject is still a blocker when it matches (a), (b) or (c).
- A test that was `flag` in round 1 and is `reject` now is in neither ledger
  list. It is a note unless (c) or (d) applies: it existed in round 1 and was
  not raised as a blocker then.

### D4. Builder (`request.py`)

`build_correction_request(verdicts, triage_report, source, ...)` keeps its
signature. It reads the ledger from the `source` dict it already receives
(`source.get("round1_ledger")`, used only when it is an object).

- No ledger: every reject becomes a `Failure` with `category=None`, as today.
- Ledger: each reject is classified. A category puts it in `failures` with
  that category; `None` puts it in the new `CorrectionRequest.notes` list.
- `CorrectionRequest.to_dict()` adds `"notes": [...]` (same entry shape as
  `failing_tests`). `failing_tests` holds blockers only.
- `nothing_to_hand_back` is unchanged (`not failures and not visual_plan`), so
  a run with notes only is not handed back and no correction is requested.
  `trigger.py` and `__main__.py` need no change.

Classifying a round-1 run against its own ledger (the short window between
`record_cycle` and the re-run) puts every reject in category `a`; the set of
blockers is the same as without a ledger.

### D5. Loop fingerprint (`loop.py`)

`failure_signature(verdicts, ledger=None)`: without a ledger it returns every
reject id, as today. With a ledger it returns only rejects for which
`blocker_category` is not `None`. `decide_loop` keeps its logic, so a round-2 run
whose only rejects are notes has an empty fingerprint and reaches `passed`.
Its "passed" reason text changes from "no failing tests remain" to "no
blocking failures remain", because rejects may remain as notes. Sorting of
ids (request order, stored signature) uses `str` keys so a mix of numeric and
string test ids cannot raise; payload values are not converted.

### D6. Callers

- `apps/web-server/server/routes/handback.py` (about lines 190-223): read the
  ledger, pass it to `failure_signature`, and pass `verdicts=verdicts` to
  `record_cycle`.
- `.claude/skills/tfactory-fixloop/SKILL.md` (both Python snippets): the same
  two changes. Its "passed" message changes from "tests are green" to "no
  blocking failures remain", with a pointer to the triage report for rejects
  that were demoted to notes.
- `apps/backend/agents/handback/__main__.py`: when there is nothing to hand
  back but the request has notes, the CLI says so instead of "no failing
  tests in this run".

### D7. Renderer (`render.py`)

- Each failure block gains `- **Finding:** \`<finding_id>\``, followed by
  ` (category <letter>)` when a category is set.
- When `request.notes` is not empty: a summary line
  `- **Non-blocking notes:** <n>` and a section `## Notes (non-blocking)` that
  says these are outside the frozen review scope and must not be fixed in this
  correction, then one entry per note with its finding id, test id and the
  reason lines from the existing `_reason_md` (keeps the #1195 labelling of
  model-written text).
- No harm line in the markdown: it would repeat the reason lines.

## Alternatives rejected

- **A random or counter-based finding id stored in the ledger.** It needs
  AIFactory to echo the id, or a lookup table per round. A hash of the test id
  gives the same guarantee with no state.
- **Changing the signature of `build_correction_request` to take the ledger.**
  The function already receives `source.json`; a new parameter would touch
  three call sites and every test for nothing.
- **Returning a third value from `read_loop_state`.** It breaks every caller
  that unpacks two values, including the skill snippet in installed copies.
- **Sending a hand-back that contains notes only.** It would start another
  correction for findings that are by definition non-blocking: the ping-pong
  this issue removes.
- **A model call to detect data loss or leaks for (d).** Extra cost and a
  non-deterministic gate; out of scope.
- **Refusing malformed findings, and one fresh attempt after the last
  round.** Both are separate behaviour beyond the issue's "Done when"; the
  second changes what the cap means.

## Risks

- A round-1 failure whose test id **and** file both change in the re-run is
  not recognised and becomes a note. The existing "no progress" check has the
  same dependency on stable ids today. A stable test identity across
  re-planning is a separate change.
- For the same reason a finding id is stable only while the Planner keeps the
  test id. A renamed test that matches by file stays a blocker (category `a`)
  but gets a new finding id, and the "no progress" check sees a different
  fingerprint, so the loop can use one more round before the cap stops it.
  This is today's behaviour for renamed tests; the cap still bounds the loop.
- A new test that covers an acceptance criterion but whose verdict does not
  name it is a note, see D3 (c).

- A real defect that first shows in round 2, in a brand-new test with no
  acceptance criterion and outside the security lane, is demoted to a note and
  not handed back. That is the intended trade; the run's own
  `triage_report` still lists the reject, so it stays visible to the operator.
- The Triager's own status and verdict for the run are not changed by this
  work. A run with notes only still shows its rejects in the triage report;
  only the handback loop stops.
- If the Evaluator attaches an acceptance criterion to most rejects, (c) keeps
  most of them as blockers and little is demoted. This follows the issue's
  rule and is safe (no finding is lost).
- Two tests with the same id (or the `"(unknown test)"` placeholder) share a
  finding id. Verdicts are already keyed by test id everywhere else.
- AIFactory's validator ignores unknown keys (checked in
  `AIFactory/apps/backend/qa/handback_contract.py`), so the added keys are
  safe. The QA Fixer does not yet act on `notes` or ids; that is a separate
  AIFactory change.
- #1647 edits the same package in parallel: a textual merge conflict in
  `request.py` or `render.py` is possible.

## Verification

From the repo root:

```
env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q \
  tests/test_handback_*.py tests/test_reason_provenance.py tests/test_correlation_sync.py
```

New tests must show:

1. A round-2 reject outside (a)-(d) is in `notes`, not in `failing_tests`.
2. One test per category (a), (b), (c), (d): the reject stays in
   `failing_tests` with that category letter.
3. `finding_id` is identical for the same test in a round-1 request (no
   ledger) and a round-2 request (ledger), and appears in `to_dict()`.
4. `record_cycle` writes the ledger at cycle 1, does not overwrite it on a
   second call at cycle 1 or at cycle 2, and does not write it at cycle 2 for a legacy file without one.
4a. A round-1 failure that comes back with a new test id but the same test
   file stays a blocker (category `a`). A numeric `test_id` does not raise.
5. `failure_signature` with a ledger excludes notes, and `decide_loop` on that
   empty set returns `passed`.
6. A `source.json` without a ledger: the request and the fingerprint are the
   same as before the change. Existing tests pass unmodified, with one
   exception: `test_failing_verdict_drives_bounded_loop_to_needs_human` in
   `tests/test_handback_webhook.py` drives three rounds in which a brand-new
   test fails each time. That is the ping-pong this change removes, so its
   round-2 and round-3 failures are changed to in-scope ones (a test accepted
   in round 1, then the round-1 failure) and it keeps asserting retest,
   retest, stuck at the cap.
7. The webhook route writes the ledger on the first correction, and a
   round-2 run whose only reject is a brand-new test returns `passed`
   (`tests/test_handback_webhook.py`).

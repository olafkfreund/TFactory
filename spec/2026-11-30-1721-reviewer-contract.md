---
status: approved
issue: 1721
intent: intent/2026-11-30-1721-reviewer-contract.md
---

# Spec: reviewer contract in the review lane

## Design

1. **Vendored contract.** `apps/backend/prompts/reviewer_contract.md` is a
   byte-exact copy of `Factory/standards/reviewer-contract.md` at Factory
   commit `e3364f948c961fe0d1c090ff26c31e4f5481fd4f`. It lives beside the
   prompts, not in `standards/`, whose drift gate compares that directory
   with the hub's vendored set (and the hub excludes this file from that
   set). The source path and commit are recorded in `review_lane.py`.
2. **Prepended by code.** `review_lane._build_prompt` returns
   contract + context header + persona body. The contract comes first, as
   the contract itself requires ("at the top of every agent review
   prompt").
3. **Output mapping, additive.** `prompts/review_lane.md` gains a short
   section saying how the contract's output maps onto the existing JSON:
   - new top-level `verdict`: `"NOT READY"` or `"READY"`, default
     `"NOT READY"`. This lane has no `plan/` or diff: the contract's "plan"
     is the task spec at `<spec_dir>/spec.md` (its acceptance criteria) and
     its "diff" is the code under test in the project dir. READY only when
     **every** acceptance criterion in that spec has cited evidence
     (`file:line`, or a command and its output) that the code meets it; a
     criterion with no evidence, or one the code does not implement, keeps
     the verdict NOT READY;
   - new top-level `claims_checked`: list of
     `{claim, status: confirmed|refuted|unverified, observation}`;
   - new top-level `not_checked`: string;
   - new optional per-finding `cause`: `spec|plan|build|unverified`.
   `reviewer_version`, `findings`, `summary` and their meaning are
   unchanged; the "empty findings is a valid clean review" line stays,
   with the verdict carrying readiness.
4. **No parser change.** `_findings_count` and the status patches are
   untouched. Nothing else in the repo reads `review.json`.

## Not changed (recorded)

- `review/reviewer.py`: human menu, no LLM prompt.
- `qa_loop.py` / `get_qa_reviewer_prompt`: depends on
  `prompts/qa_reviewer.md`, which does not exist; adding the contract to a
  path that cannot run proves nothing. Whoever restores those prompt files
  adds the contract then.
- `prompts/github/pr_followup.md`: loader deleted in #43.

## Alternatives rejected

- Vendoring into `standards/`: entangles the shared-baseline drift gate.
- A Python string constant: harder to diff against the hub than a file.
- Pasting the contract into `review_lane.md`: a second copy to drift.

## Risks

- The reviewer may ignore the new JSON fields; existing consumers are
  unaffected either way.
- The contract copy can drift from the hub; the test pins its key rules.

## Verification

- A test asserts `_build_prompt` starts with the vendored contract text,
  and that the file contains the contract's defining lines (NOT READY
  default, claims are testimony).
- Existing `tests/test_review_lane.py` passes unchanged.
- A test parses the JSON example in the rendered prompt: the existing
  keys and the four additions are present, and a populated new-format file
  still counts correctly through `_findings_count` (the old-format fixture
  in `tests/test_review_lane.py` stays).
- The vendored file equals `standards/reviewer-contract.md` at Factory
  commit `e3364f9` (git blob, not a working copy).
- Live check (acceptance criterion 3): the built prompt runs through
  `codex exec` with a writable scratch spec dir and a separate project
  whose change breaks a test while the spec claims "tests pass". The
  resulting `findings/review.json` parses, has `verdict: "NOT READY"` and a
  `claims_checked` entry for the claim with `status: "refuted"` and an
  observation naming the test command and its failure. This proves the
  contract on one planted case; a reviewer skipping a criterion is not
  separately exercised (an LLM behaviour, not unit-testable).

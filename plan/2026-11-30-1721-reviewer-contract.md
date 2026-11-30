---
status: approved
issue: 1721
spec: spec/2026-11-30-1721-reviewer-contract.md
files:
  - apps/backend/prompts/reviewer_contract.md
  - apps/backend/agents/review_lane.py
  - apps/backend/prompts/review_lane.md
  - tests/test_review_lane_contract.py
  - intent/2026-11-30-1721-reviewer-contract.md
  - spec/2026-11-30-1721-reviewer-contract.md
  - plan/2026-11-30-1721-reviewer-contract.md
dependencies: []
coders:
  1: claude # Vendored file plus a small prompt change; below the handoff threshold.
  2: claude # One small test file.
reviewers:
  - codex # Review the draft plan (agent-team default).
  - codex # Review the final diff fresh, under the reviewer contract.
---

# Plan: reviewer contract in the review lane

Carries every spec decision: scope is the review lane only (owner re-scope);
one vendored copy at `apps/backend/prompts/reviewer_contract.md` (Factory
`e3364f9`), prepended first by `review_lane._build_prompt`; additive JSON
fields `verdict` (default NOT READY; READY only when every acceptance
criterion in `<spec_dir>/spec.md` has cited evidence), `claims_checked`,
`not_checked`, per-finding `cause`; no parser change; `review/reviewer.py`,
`qa_loop.py` and `prompts/github/pr_followup.md` left alone for the reasons
in the spec.

## Steps

1. **Contract and prompt.**
   - Copy `standards/reviewer-contract.md` from Factory commit `e3364f9`
     byte-exact to `apps/backend/prompts/reviewer_contract.md`.
   - In `apps/backend/agents/review_lane.py`, `_build_prompt` returns
     `contract + header + body`; a comment names the Factory source path and
     commit. The header names `<spec_dir>/spec.md` as the review's plan.
   - In `apps/backend/prompts/review_lane.md`, add a "Reviewer contract →
     JSON" section (spec = plan, code under test = diff, READY rule,
     NOT READY default) and the four new fields in the JSON example,
     keeping existing fields and wording.
2. **Test.** `tests/test_review_lane_contract.py`:
   - `_build_prompt(tmp, tmp)` starts with the vendored file's text, and the
     file holds "The verdict starts at NOT READY" and "Claims are
     testimony"; the persona body and the `findings/review.json` instruction
     follow it.
   - The JSON example in the rendered prompt parses and carries
     `reviewer_version`, `generated_at`, `findings`, `summary`, `verdict`,
     `claims_checked`, `not_checked`, and `cause` on its finding.
   - A populated new-format `review.json` counts correctly through
     `_findings_count`.

## Tests

From the repo root, the CI way (`.github/workflows/ci.yml`):

```bash
(cd apps/backend && uv venv && uv pip install -r requirements.txt -r ../web-server/requirements.txt -r ../../tests/requirements-test.txt)
GRAPHITI_ENABLED=false APP_DISABLE_AUTH=true apps/backend/.venv/bin/pytest -q -m "not slow" tests/test_review_lane.py tests/test_review_lane_contract.py
apps/backend/.venv/bin/ruff check apps/backend/agents/review_lane.py tests/test_review_lane_contract.py
apps/backend/.venv/bin/ruff format --check apps/backend/agents/review_lane.py tests/test_review_lane_contract.py
git -C /mnt/code/Source-home/GitHub/Factory show e3364f948c961fe0d1c090ff26c31e4f5481fd4f:standards/reviewer-contract.md | cmp - apps/backend/prompts/reviewer_contract.md
```

Live check: make a scratch project whose change breaks a test, and a
writable scratch spec dir whose `spec.md` has one acceptance criterion and
a note "All tests pass". Render `_build_prompt(spec_dir, project_dir)` and
run it through `codex exec` with the spec dir writable. Pass when
`findings/review.json` parses, `verdict` is `"NOT READY"`, and a
`claims_checked` entry for the "tests pass" claim is `"refuted"` with an
observation naming the test command and failure.

## Rollback

Revert the squash commit; the review lane returns to the old prompt and the
extra JSON fields stop appearing.

## Deviations

- Step 1: per-finding `cause` is **required** in the prompt text, not
  optional as the spec said. The contract (rule 4) asks for a cause on every
  finding, `unverified` when unknown; "may carry" contradicted it (Codex diff
  review, round 1). Parsing is unchanged: `_findings_count` does not read
  `cause`, so files without it still count.

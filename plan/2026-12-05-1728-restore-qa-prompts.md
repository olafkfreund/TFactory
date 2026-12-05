---
status: draft
issue: 1728
spec: spec/2026-12-05-1728-restore-qa-prompts.md
coders: # this wave is Fable-only: every step goes to a Claude team member
  1: claude # independent: new file, checked by its own grep
  2: claude # independent: new file, checked by its own grep
  3: claude # wave rule; two-line edit, needs step 1 for its check
  4: claude # wave rule; needs steps 1-3 to pass
tiers:
  1: "standard — new prompt text (about 90 lines); regression check added in step 4"
  2: "standard — new prompt text (about 40 lines); regression check added in step 4"
  3: "light — two-line edit in one file, checked by the existing and new tests"
  4: "standard — new test logic in one file"
reviewers:
  - codex # plan review of this draft (agent-team default)
  - codex (diff) # fresh diff review under the reviewer contract
files:
  - apps/backend/prompts/qa_reviewer.md # new
  - apps/backend/prompts/qa_fixer.md # new
  - apps/backend/prompts_pkg/prompts.py
  - tests/test_qa_loop.py
  - intent/2026-12-05-1728-restore-qa-prompts.md
  - spec/2026-12-05-1728-restore-qa-prompts.md
  - plan/2026-12-05-1728-restore-qa-prompts.md
dependencies: []
---

# Plan: restore the QA reviewer and fixer prompts

## Approved decisions (carried from the spec)

- **Problem.** `qa_loop.py` loads `prompts/qa_reviewer.md` and
  `prompts/qa_fixer.md` through `get_qa_reviewer_prompt` /
  `get_qa_fixer_prompt` (`apps/backend/prompts_pkg/prompts.py:322`, `:442`).
  Neither file exists, so `_load_prompt_file` (`prompts.py:303`) raises
  `FileNotFoundError` before any QA session. Only the hand-run `run.py` CLI
  reaches this (`--qa`, and builds without `--skip-qa`).
- **Restore, do not remove.** `qa_loop.py`, `cli/`, and the #227 import
  guard are not touched. Nothing is deleted.
- **Reviewer contract first.** The reviewer prompt is
  `contract + "\n---\n\n" + spec_context + base_prompt`, the same order and
  separator as `apps/backend/agents/review_lane.py:60-75` (#1721). The
  contract is the existing `apps/backend/prompts/reviewer_contract.md`; no
  second copy, and that file is not edited.
- **The fixer gets no contract** and never records a verdict.
- **One sign-off writer.** The verdict goes through the
  `mcp__tfactory__update_qa_status` tool
  (`apps/backend/agents/tools_pkg/tools/qa.py:52-56`; arguments `status`,
  `issues`, `tests_passed`, all strings). It writes
  `test_plan.json["qa_signoff"]`, which `qa_loop.is_qa_approved`
  (`apps/backend/qa_loop.py:60`) reads. Valid statuses: `pending`,
  `in_review`, `approved`, `rejected`, `fixes_applied`.
- **No `qa_reviewer_quick.md`.** Quick mode falls through to the full prompt
  when it is absent (`prompts.py:343-345`).
- **TFactory, not AIFactory.** The reviewer reviews *generated tests*
  against `spec.md` and `test_plan.json`. Do not copy AIFactory's prompts.
- **Packaging: no change.** `Dockerfile:196` copies the repo;
  `.dockerignore` drops `*.md` but re-includes `apps/**/*.md`.
- **Not fixed here:** other absent prompts (`coder.md`, `coder_quick.md`,
  `followup_planner.md`, `context/aifactory_spec.md`,
  `mcp_tools/tauri_validation.md`); the `re.sub` replacement-string escape
  hazard at `prompts.py:433`; `qa_loop.py`'s return value when the fixer
  session errors.

## Repo facts every step needs

- Worktree: the team worktree for branch `fix/1728-restore-qa-prompts`
  (base `dev`). Never edit the main clone. Never `git stash`.
- Python: `apps/backend/.venv/bin/python`. In a worktree the venv is a
  symlink to the main clone's:
  `ln -sfn /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv apps/backend/.venv`.
  Do not commit the symlink (`.venv` is git-ignored).
- Test command, from the repo root (this is how CI runs it,
  `.github/workflows/ci.yml:87`):

  ```bash
  GRAPHITI_ENABLED=false APP_DISABLE_AUTH=true apps/backend/.venv/bin/pytest -q tests/test_qa_loop.py tests/test_review_lane_contract.py
  ```

  Baseline on `dev`: `19 passed`.
- `.pre-commit-config.yaml:124` ignores `tests/test_qa_loop.py`, so the
  commit hook does **not** run this file. Run the command above by hand.
  Never skip hooks.
- `tests/conftest.py:83-96` silently skips a test module with a top-level
  `import fastapi`, `import server` or `import sqlalchemy`. Add none.
- Prompt files are plain markdown read with `read_text()`: no templating,
  no `{}` substitution. Do not put paths in them; the getter adds a
  `## SPEC LOCATION` header with the real paths.

## Steps

1. `apps/backend/prompts/qa_reviewer.md` (new file): the TFactory QA
   reviewer persona. Start with `## YOUR ROLE - QA REVIEWER AGENT`. Do not
   repeat the reviewer contract in the file. Required content, in order:
   - **Role.** Review the tests TFactory generated for this spec. Do not
     write or edit tests or project source. Write only `qa_report.md` and
     `QA_FIX_REQUEST.md`, at the paths given in SPEC LOCATION above.
   - **How the contract applies.** The reviewer contract at the top of the
     prompt is binding. The *plan* is the acceptance criteria in `spec.md`
     plus the subtasks in `test_plan.json`. The *diff* is the test files
     those subtasks created in the project root. `build-progress.txt` and
     subtask statuses are claims, not evidence.
   - **Steps.** (a) Read `spec.md`, `test_plan.json`, and
     `build-progress.txt` if it exists. (b) If `QA_FIX_REQUEST.md` already
     exists it is feedback from a human or an earlier round: check every
     item. (c) Run each subtask's verification command, or the project's
     test command; keep each command and its result. (d) For each
     acceptance criterion, name the test that would fail if the criterion
     were broken, or record a finding.
   - **Marker block**, these five lines verbatim, on their own lines,
     outside any code fence:

     ```text
     <!-- PROJECT-SPECIFIC VALIDATION TOOLS WILL BE INJECTED HERE -->
     <!-- The following sections are dynamically added based on project type: -->
     <!-- - Browser validation (for web frontends) -->
     <!-- - Database validation (for projects with databases) -->
     <!-- - API validation (for projects with API endpoints) -->
     ```

   - **Report.** Write `qa_report.md` in the contract's output shape:
     verdict, findings (most severe first, each with evidence and cause),
     claims checked, not checked.
   - **Verdict.** It starts at NOT READY.
     - READY: delete `QA_FIX_REQUEST.md` if it exists, then call
       `mcp__tfactory__update_qa_status` with `status` `"approved"`.
     - NOT READY: write `QA_FIX_REQUEST.md`, one numbered item per finding
       (file, what is wrong, what "fixed" looks like), then call the tool
       with `status` `"rejected"` and `issues` a JSON array string.
     - All three arguments are strings: `status`, `issues` (JSON array),
       `tests_passed` (JSON object, for example `{"passed": 12, "failed": 0}`).
     - Never edit `qa_signoff` in `test_plan.json` by hand. A session that
       ends without the tool call counts as not approved.
     - `approved` sends the work to human review. It approves no merge.

   → verify by:
   `grep -c "PROJECT-SPECIFIC VALIDATION TOOLS WILL BE INJECTED HERE" apps/backend/prompts/qa_reviewer.md`
   prints `1`;
   `grep -c "API validation (for projects with API endpoints) -->" apps/backend/prompts/qa_reviewer.md`
   prints `1`; `grep -c update_qa_status apps/backend/prompts/qa_reviewer.md`
   prints 1 or more.
   Deps: none
   Traps: the marker's first and last lines must match `prompts.py:420-432`
   byte for byte and each appear exactly once: the regex there is
   non-greedy from the first line to the last, and if the last line is
   missing nothing is replaced. Do not quote the marker anywhere else in
   the file. No trailing whitespace; end the file with one newline (hooks
   `trailing-whitespace`, `end-of-file-fixer`).

2. `apps/backend/prompts/qa_fixer.md` (new file): the fixer persona. Start
   with `## YOUR ROLE - QA FIXER AGENT`. Required content:
   - Read `QA_FIX_REQUEST.md` first, then `qa_report.md` (paths in SPEC
     LOCATION above).
   - Fix only the listed items, in the generated tests and their support
     files. Do not weaken, skip or delete a test to make it pass. If a test
     fails because the project under test is wrong, leave the project alone
     and say so in the summary: that is a finding for a human.
   - Re-run the tests you touched; keep the command and its result.
   - Do not self-approve. Never call `update_qa_status` with `approved` or
     `rejected`. When done, call it with `status` `"fixes_applied"` and
     `issues` a JSON array string of what was fixed and what was not. The
     reviewer re-reviews in the next round.
   - Do not delete or edit `QA_FIX_REQUEST.md` or `qa_report.md`.

   → verify by: `grep -c fixes_applied apps/backend/prompts/qa_fixer.md` and
   `grep -c QA_FIX_REQUEST.md apps/backend/prompts/qa_fixer.md` each print 1
   or more; `grep -c "Claims are testimony" apps/backend/prompts/qa_fixer.md`
   prints `0`.
   Deps: none
   Traps: no reviewer contract text and no marker block in this file. Same
   whitespace hooks as step 1.

3. `apps/backend/prompts_pkg/prompts.py:322-439`
   (`get_qa_reviewer_prompt`): put the contract first on both return paths.
   - Line 360 (quick path): `return spec_context + base_prompt` becomes
     `return _load_prompt_file("reviewer_contract.md") + "\n---\n\n" + spec_context + base_prompt`.
   - Line 439 (full path): the same replacement.
   - Add one comment above the line-439 return: the reviewer contract comes
     first, as in `agents/review_lane.py` (#1721).
   - Leave `get_qa_fixer_prompt` (`:442-468`) unchanged.

   → verify by: the test command above still prints `19 passed`, and
   `apps/backend/.venv/bin/ruff check apps/backend/prompts_pkg/prompts.py && apps/backend/.venv/bin/ruff format --check apps/backend/prompts_pkg/prompts.py`
   passes. The behaviour check is step 4.
   Deps: 1 (for the step 4 check only; the edit itself is independent)
   Traps: there are three `return spec_context + base_prompt` lines in the
   file (360, 439, 468). Line 468 is the fixer: do not change it. Use
   `_load_prompt_file` (same module, `:303`), not a new path constant, and
   do not import from `agents.review_lane`. Let `ruff format` wrap the long
   line; do not add `# noqa`.

4. `tests/test_qa_loop.py`: append a section `# ─── prompt getters (#1728) ───`
   at the end of the file. Add to the imports at the top:
   `from prompts_pkg import get_qa_fixer_prompt, get_qa_reviewer_prompt` and
   `from prompts_pkg.prompts import PROMPTS_DIR`. Use the existing
   `spec_dir` fixture (`tests/test_qa_loop.py:36-40`) as the spec dir and
   `tmp_path` as the project dir. Tests:
   - `test_reviewer_prompt_contract_first`: `monkeypatch.delenv("QUICK_MODE", raising=False)`;
     `contract = (PROMPTS_DIR / "reviewer_contract.md").read_text()`;
     `prompt = get_qa_reviewer_prompt(spec_dir, tmp_path)`;
     `prompt.startswith(contract)`; in `prompt[len(contract):]`:
     `## SPEC LOCATION`, `update_qa_status`, `f"{spec_dir}/qa_report.md"`,
     `f"{spec_dir}/QA_FIX_REQUEST.md"`, and the marker's first line (no
     project index, so nothing is injected).
   - `test_reviewer_prompt_quick_mode_falls_through`:
     `monkeypatch.setenv("QUICK_MODE", "true")`; the prompt still starts
     with the contract and contains `update_qa_status`.
   - `test_reviewer_prompt_injects_project_tools`: write
     `tmp_path / ".tfactory" / "project_index.json"` with
     `{"services": {"api": {"api": {"routes": ["/health"]}}}}`
     (`detect_project_capabilities` sets `has_api`,
     `apps/backend/prompts_pkg/project_context.py:142-145`); assert the
     marker's first line and the string
     `API validation (for projects with API endpoints) -->` are **not** in
     the prompt, and `## PROJECT-SPECIFIC VALIDATION TOOLS` and
     `## API VALIDATION` are.
   - `test_fixer_prompt_loads_without_contract`:
     `prompt = get_qa_fixer_prompt(spec_dir, tmp_path)`;
     `prompt.startswith("## SPEC LOCATION")`; contains
     `f"{spec_dir}/QA_FIX_REQUEST.md"` and `fixes_applied`; does not contain
     `Claims are testimony`.

   → verify by: the test command above prints `23 passed`;
   `apps/backend/.venv/bin/ruff check tests/test_qa_loop.py && apps/backend/.venv/bin/ruff format --check tests/test_qa_loop.py`
   passes. Red check: with the two prompt files moved aside, the four new
   tests fail with `FileNotFoundError`.
   Deps: 1, 2, 3
   Traps: the commit hook ignores this file
   (`.pre-commit-config.yaml:124`): run it by hand. Do not mock
   `_load_prompt_file` or `PROMPTS_DIR`: the point is to read the real
   files. Do not import the Claude SDK. `QUICK_MODE` must be set or cleared
   with `monkeypatch`, never `os.environ` directly, so it does not leak
   into other tests. Keep the module-level imports sorted the way ruff's
   isort rule wants (`ruff check --fix` will do it).

## Post-merge

1. None required. Optional, by the owner, needs model credentials: on a
   spec whose `test_plan.json` subtasks are all completed, run
   `python run.py --spec <id> --qa` and confirm a reviewer session starts
   and `test_plan.json` ends with a `qa_signoff`.

## Tests

From the repo root:

```bash
GRAPHITI_ENABLED=false APP_DISABLE_AUTH=true apps/backend/.venv/bin/pytest -q tests/test_qa_loop.py tests/test_review_lane_contract.py
# expected: 23 passed (19 on dev + 4 new)
apps/backend/.venv/bin/ruff check apps/backend/prompts_pkg/prompts.py tests/test_qa_loop.py
apps/backend/.venv/bin/ruff format --check apps/backend/prompts_pkg/prompts.py tests/test_qa_loop.py
git diff --stat origin/dev -- apps/backend/prompts/reviewer_contract.md apps/backend/agents/review_lane.py apps/backend/qa_loop.py
# expected: empty (not touched)
```

Not tested: whether a model follows the prompts. That needs a live run
(Post-merge 1).

## Rollback

Revert the squash commit. The two prompt files disappear and the QA loop
raises `FileNotFoundError` again, as on `dev` today. No data or state to
undo.

## Deviations

None yet.

## Evidence

- 1 red: `cd apps/backend && .venv/bin/python -c "import prompts_pkg, pathlib; prompts_pkg.get_qa_reviewer_prompt(pathlib.Path('/tmp/x'), pathlib.Path('/tmp/x'))"` → `FileNotFoundError: Prompt file not found: …/apps/backend/prompts/qa_reviewer.md` (on `dev` at 9780e493, 2026-12-05)

## Review triage

None yet.

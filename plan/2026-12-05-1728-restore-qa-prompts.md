---
status: approved
issue: 1728
spec: spec/2026-12-05-1728-restore-qa-prompts.md
coders: # this wave is Fable-only: every step goes to a Claude team member
  1: claude # independent: new file, checked by its own grep
  2: claude # independent: new file, checked by its own grep
  3: claude # wave rule; two-line edit, needs step 1 for its check
  4: claude # wave rule; needs steps 1-3 to pass
  5: claude # independent: touches only the loop and its mocked tests
tiers:
  1: "standard — new prompt text (about 90 lines); regression check added in step 4"
  2: "standard — new prompt text (about 40 lines); regression check added in step 4"
  3: "light — two-line edit in one file, checked by the existing and new tests"
  4: "standard — new test logic in one file"
  5: "standard — small change to the QA gate's control flow, with regression tests"
reviewers:
  - codex # plan review of this draft (agent-team default)
  - codex (diff) # fresh diff review under the reviewer contract
files:
  - apps/backend/prompts/qa_reviewer.md # new
  - apps/backend/prompts/qa_fixer.md # new
  - apps/backend/prompts_pkg/prompts.py
  - apps/backend/qa_loop.py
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
  `FileNotFoundError` before any QA session. Callers: `run.py --qa`
  (`apps/backend/cli/qa_commands.py:112-118`) and any `run.py` build
  without `--skip-qa` (`apps/backend/cli/build_commands.py:308`).
- **Impact correction (plan review, round 1).** The intent and spec say
  only hand-run CLI use is affected. That is too narrow: the web server
  starts `run.py` builds and adds `--skip-qa` only in quick mode
  (`apps/web-server/server/services/agent_service.py:3283-3285`), so a
  full-mode web build that completes its subtasks reaches the same loop.
  The k8s verify path (`agents/verify_pipeline.py`) still does not. The
  design is unchanged by this; only the impact statement is.
- **Restore, do not remove.** `cli/` and the #227 import guard are not
  touched. Nothing is deleted. `qa_loop.py` gets one change (next point);
  its public API and call sites stay.
- **Only a verdict from the current round counts** (spec D5, added after
  plan review round 2). Before this change the loop crashes before it can
  read an old approval. Once it runs, `run_qa_validation_loop` must not
  return an `approved` left by an earlier run, and must not start the
  fixer without a `rejected` written in the current round. The loop
  compares `qa_signoff` before and after each reviewer session; it still
  never writes it. A fixer session error and the end of the loop return
  `False`: the fixer cannot approve.
- **Reviewer contract first.** The reviewer prompt is
  `contract + "\n---\n\n" + spec_context + base_prompt`, the same order and
  separator as `apps/backend/agents/review_lane.py:60-75` (#1721). The
  contract is the existing `apps/backend/prompts/reviewer_contract.md`; no
  second copy, and that file is not edited.
- **The fixer gets no contract** and never records a verdict.
- **One sign-off writer.** The verdict goes through the
  `mcp__tfactory__update_qa_status` tool
  (`apps/backend/agents/tools_pkg/tools/qa.py:51-55`; arguments `status`,
  `issues`, `tests_passed`, all strings). It writes
  `test_plan.json["qa_signoff"]`, which `qa_loop.is_qa_approved`
  (`apps/backend/qa_loop.py:58`) reads. Valid statuses: `pending`,
  `in_review`, `approved`, `rejected`, `fixes_applied`.
- **Sign-off is tied to this review (plan review, round 1).** `--qa` reruns
  an already approved spec when `QA_FIX_REQUEST.md` exists
  (`cli/qa_commands.py:94-99`), and the loop returns whatever
  `is_qa_approved` reads afterwards (`qa_loop.py:228-236`). A reviewer that
  ended without a tool call would pass on the old approval. The loop rule
  above closes that. The prompt adds a second line of defence: the
  reviewer's **first** action is `update_qa_status` with `in_review`, which
  clears a stale `approved` on disk too. Known cosmetic effect: the tool adds 1 to
  `qa_session` for `in_review` and again for `rejected`
  (`tools/qa.py:104-108`).
- **Supported provider scope: Claude.** Only the Claude client wires the
  `tfactory` MCP server that carries `update_qa_status`
  (`apps/backend/core/client.py:898-902`). The Ollama provider has six
  local tools and no MCP (`apps/backend/providers/ollama_agentic.py:76`),
  so a reviewer there cannot record a verdict. The prompt tells it to say
  so in `qa_report.md` and stop, never to hand-edit `qa_signoff`. A new
  review on such a provider always ends not approved (loop rule above).
  Giving those providers a sign-off tool is outside this issue.
- **No `qa_reviewer_quick.md`.** Quick mode falls through to the full prompt
  when it is absent (`prompts.py:343-345`).
- **TFactory, not AIFactory.** The reviewer reviews *generated tests*
  against `spec.md` and `test_plan.json`. Do not copy AIFactory's prompts.
- **Packaging: no change.** `Dockerfile:196` copies the repo;
  `.dockerignore` drops `*.md` but re-includes `apps/**/*.md`.
- **Not fixed here:** other absent prompts (`coder.md`, `coder_quick.md`,
  `followup_planner.md`, `context/aifactory_spec.md`,
  `mcp_tools/tauri_validation.md`); the `re.sub` replacement-string escape
  hazard at `prompts.py:433`.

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

  Baseline on `dev`: `19 passed` (16 in `test_qa_loop.py`, 3 in the
  other file).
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
   - **First action.** Before reading anything else, call
     `mcp__tfactory__update_qa_status` with `status` `"in_review"`, so an
     approval from an earlier run does not stand in for this review. If the
     tool is not available in this session, write that as the first line of
     `qa_report.md`, do the review anyway, and stop without a verdict: never
     edit `qa_signoff` by hand.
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
   and `grep -c in_review apps/backend/prompts/qa_reviewer.md` each print 1
   or more.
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
   - `test_reviewer_prompt_required_instructions`: the reviewer prompt
     contains each of `"in_review"`, `"approved"`, `"rejected"` (with the
     double quotes), `acceptance criteri`, ``Never edit `qa_signoff` ``, and
     `in_review` comes before `"approved"` in the text. These are the
     instructions the loop depends on; the wording in step 1 is written to
     match them.
   - `test_reviewer_prompt_quick_mode_falls_through`:
     `monkeypatch.setenv("QUICK_MODE", "true")`; the prompt still starts
     with the contract and contains `update_qa_status`.
   - `test_reviewer_prompt_injects_project_tools`: write
     `tmp_path / ".tfactory" / "project_index.json"` with
     `{"services": {"api": {"api": {"routes": ["/health"]}}}}`
     (`detect_project_capabilities` sets `has_api`,
     `apps/backend/prompts_pkg/project_context.py:141-144`); assert the
     marker's first line and the string
     `API validation (for projects with API endpoints) -->` are **not** in
     the prompt, and `## PROJECT-SPECIFIC VALIDATION TOOLS` and
     `## API VALIDATION` are.
   - `test_fixer_prompt_loads_without_contract`:
     `prompt = get_qa_fixer_prompt(spec_dir, tmp_path)`;
     `prompt.startswith("## SPEC LOCATION")`; contains
     `f"{spec_dir}/QA_FIX_REQUEST.md"`, `"fixes_applied"`, `Do not weaken`
     and `Do not self-approve`; does not contain `Claims are testimony`.

   → verify by: the test command above prints `24 passed`;
   `apps/backend/.venv/bin/ruff check tests/test_qa_loop.py && apps/backend/.venv/bin/ruff format --check tests/test_qa_loop.py`
   passes. Red check: with the two prompt files moved aside, the five new
   tests fail with `FileNotFoundError`.
   Deps: 1, 2, 3
   Traps: the commit hook ignores this file
   (`.pre-commit-config.yaml:124`): run it by hand. Do not mock
   `_load_prompt_file` or `PROMPTS_DIR`: the point is to read the real
   files. Do not import the Claude SDK. `QUICK_MODE` must be set or cleared
   with `monkeypatch`, never `os.environ` directly, so it does not leak
   into other tests. Keep the module-level imports sorted the way ruff's
   isort rule wants (`ruff check --fix` will do it).

5. `apps/backend/qa_loop.py:228-251` (`run_qa_validation_loop`) and
   `tests/test_qa_loop.py`: only a verdict from the current round counts.
   - Replace lines 228-236 (from `status, _response, err = await _run_qa_reviewer(`
     through `if is_qa_approved(spec_dir): return True`) with:

     ```python
             before = _qa_signoff(spec_dir)
             status, _response, err = await _run_qa_reviewer(
                 project_dir, spec_dir, model, verbose
             )
             # Only a sign-off written during this round counts (#1728): an older
             # "approved" must not stand in for a reviewer that recorded nothing.
             signoff = _qa_signoff(spec_dir)
             verdict = signoff.get("status") if signoff != before else None
             if status == "error":
                 print(f"\n⚠️  QA reviewer error: {err.get('message', 'unknown error')}")
                 return _stopped(err) is None and verdict == "approved"

             if verdict == "approved":
                 return True
             if verdict != "rejected":
                 print("\n⚠️  QA reviewer recorded no verdict; not approved.")
                 return False
     ```

   - Line 249 (fixer error): `return _stopped(fix_err) is None and is_qa_approved(spec_dir)`
     becomes `return False`. Line 251 (end of loop):
     `return is_qa_approved(spec_dir)` becomes `return False`.
   - Update the function's docstring (`:209-220`) in one sentence: a
     verdict counts only if written in the current round; the fixer runs
     only after a `rejected` from that round.
   - Tests, appended to the orchestration section of
     `tests/test_qa_loop.py` (stubs follow `_signoff_writer`, `:138-149`):
     - `test_loop_stale_approval_does_not_pass`:
       `_write_plan(spec_dir, qa_signoff={"status": "approved"})`; the
       reviewer stub returns `("complete", "", {})` and writes nothing; the
       fixer stub counts calls. Result `False`, fixer calls 0.
     - `test_loop_in_review_only_skips_fixer`: no prior sign-off; the
       reviewer stub writes `{"status": "in_review"}`. Result `False`,
       reviewer calls 1, fixer calls 0.
     - `test_loop_fixer_cannot_approve`: the reviewer stub writes
       `rejected`; the fixer stub writes `approved` and returns
       `("error", "", {"message": "boom"})`. Result `False`.

   → verify by: the test command above passes (with steps 1-4 done:
   `27 passed`; this step alone on `dev`: `22 passed`), and
   `apps/backend/.venv/bin/ruff check apps/backend/qa_loop.py && apps/backend/.venv/bin/ruff format --check apps/backend/qa_loop.py`
   passes. Red check: on `dev` without the `qa_loop.py` edit,
   `test_loop_stale_approval_does_not_pass` fails (`assert True is False`).
   Deps: none (touches a different part of `tests/test_qa_loop.py` than
   step 4; if both are in flight, step 4 appends at the end of the file and
   this step inserts before the `# ─── prompt getters` section)
   Traps: do not make the loop write `qa_signoff` (module docstring,
   `qa_loop.py:19-22`; `update_qa_status` stays the only writer). Keep the
   #1510 rule: a guardrail halt or token ceiling never approves
   (`_stopped`, `:64-71`; `test_loop_halted_reviewer_never_approves` must
   still pass). Keep `import qa_loop` free of heavy imports (#227). A stub
   that writes the *same* sign-off dict in two rounds looks like "no
   verdict" in round 2: `test_loop_never_approves_returns_false`
   (`tests/test_qa_loop.py:201`) does this and still passes because it
   asserts only `False`; leave it, and in new stubs that need several
   rounds add a changing field (for example `"qa_session": n`). The
   prototype of this exact change passed the 16 existing tests and ruff.

## Post-merge

1. None required. Optional, by the owner, needs model credentials: on a
   spec whose `test_plan.json` subtasks are all completed, run
   `python run.py --spec <id> --qa` and confirm a reviewer session starts
   and ends with `qa_signoff.status` `approved` (CLI exit 0) or `rejected`
   (exit 1), with a `timestamp` from this run; `in_review` at the end means
   the reviewer recorded no verdict and the CLI must exit 1. For the reject
   path, use a spec with a test that fails: expect `QA_FIX_REQUEST.md`, a
   fixer session, then a second review.

## Tests

From the repo root:

```bash
GRAPHITI_ENABLED=false APP_DISABLE_AUTH=true apps/backend/.venv/bin/pytest -q tests/test_qa_loop.py tests/test_review_lane_contract.py
# expected: 27 passed (19 on dev + 5 from step 4 + 3 from step 5)
apps/backend/.venv/bin/ruff check apps/backend/prompts_pkg/prompts.py apps/backend/qa_loop.py tests/test_qa_loop.py
apps/backend/.venv/bin/ruff format --check apps/backend/prompts_pkg/prompts.py apps/backend/qa_loop.py tests/test_qa_loop.py
git diff --stat origin/dev -- apps/backend/prompts/reviewer_contract.md apps/backend/agents/review_lane.py apps/backend/cli
# expected: empty (not touched)
```

The reject → fix → re-review orchestration is covered with mocked sessions
by `test_loop_reject_then_fix_then_approve` (`tests/test_qa_loop.py:168`),
which must still pass after step 5.

Not tested: whether a model follows the prompts. That needs a live run
with model credentials (Post-merge 1); CI cannot do it.

## Rollback

Revert the squash commit. The two prompt files disappear, the loop rule
goes back, and the QA loop raises `FileNotFoundError` again, as on `dev`
today. No data or state to
undo.

## Draft review

Codex plan review, round 1 (2026-12-05, `codex exec --sandbox read-only`):
NOT READY, 4 findings. Each was checked against the code before acting.

- F1 (blocker) The sign-off tool is unavailable on the Ollama QA path:
  **confirmed** (`providers/ollama_agentic.py:76`). Not fixable in a
  prompt. Recorded as the supported provider scope above; with step 5 a
  review there always ends not approved.
- F2 (blocker) A session without the tool call can pass on a stale
  approval: **confirmed** (`cli/qa_commands.py:94-99`, `qa_loop.py:228-236`).
  Fixed for the supported scope: the reviewer's first action is
  `in_review` (step 1), asserted in step 4. The Post-merge check now asks
  for a fresh `timestamp`.
- F3 (high) The checks cover assembly, not the required instructions:
  **confirmed in part**. Added `test_reviewer_prompt_required_instructions`
  and fixer phrase checks (step 4). A live approve and reject run through
  the CLI needs model credentials and stays a manual Post-merge step.
- F4 (medium) Full-mode web builds reach the same loop: **confirmed**
  (`agent_service.py:3283-3285`). Impact statement corrected above.

Codex plan review, round 2 (2026-12-05): NOT READY, 3 findings. Round 1 F3
and F4 were judged handled.

- F1 (blocker) Round 1 F2 remains open: a reviewer that writes nothing
  still passes on an old approval: **confirmed** (Codex ran the loop with a
  mocked reviewer; `qa_loop.py:228-236`). The prompt cannot close it. The
  intent and spec were reopened and re-approved with the current-round rule
  (spec D5); step 5 implements it. A prototype of step 5 passed the 16
  existing tests.
- F2 (high) A missing verdict launches the fixer: **confirmed**
  (`qa_loop.py:235-245`). Fixed by step 5: the fixer runs only after a
  `rejected` from the current round.
- F3 (high) The smoke check passes on `in_review` alone: **confirmed**
  (`tools/qa.py:104-116`). Post-merge 1 now checks the final status and the
  CLI exit code.

Two rounds is the cap for this wave, so step 5 and these fixes have not
been re-reviewed by Codex. The diff review covers them.

Codex confirmed in both rounds: both getters raise today; the contract order and separator
match `review_lane.py`; the API fixture selects `api_validation.md`; the
tool's three string arguments; the Docker context includes the new files;
the hook ignores `test_qa_loop.py` and CI runs it. It could not run pytest
in its read-only sandbox, so `19 passed` is this session's observation.

## Deviations

- Step 5: the "QA reviewer recorded no verdict" message is a
  `logger.warning`, not the `print` the step gives. The lint ratchet
  (`scripts/ratchet_lint.py --base origin/dev`) blocks a net-new T201 in a
  changed file (`apps/backend/qa_loop.py: T201 +1 (base 11 -> head 12)`).
  `qa_loop.py` gains `import logging` and a module `logger` (stdlib, so
  `import qa_loop` stays light, #227). Behaviour of the loop is as planned.
- Step 5 tests: two small helpers, `_run_loop` and `_counting`, carry the
  call counting for the three new tests instead of three hand-written stubs.
- Test command: in this Nix devshell the venv's `pytest` needs
  `env -u PYTHONPATH` in front (the shell's `PYTHONPATH` shadows the venv's
  pytest). CI is not affected.

## Evidence

- 1 red: `cd apps/backend && .venv/bin/python -c "import prompts_pkg, pathlib; prompts_pkg.get_qa_reviewer_prompt(pathlib.Path('/tmp/x'), pathlib.Path('/tmp/x'))"` → `FileNotFoundError: Prompt file not found: …/apps/backend/prompts/qa_reviewer.md` (on `dev` at 9780e493, 2026-12-05)

## Review triage

- codex r1: 4 findings
- codex r1 F1 [blocker] update_qa_status is unavailable on the Ollama QA path => rejected: not fixable in a prompt; provider scope recorded, prompt fails closed
- codex r1 F2 [blocker] a session without the tool call can pass on a stale approval => fixed (plan/2026-12-05-1728-restore-qa-prompts.md; completed by r2 F1)
- codex r1 F3 checks cover assembly, not required instructions => fixed (plan/2026-12-05-1728-restore-qa-prompts.md)
- codex r1 F4 full-mode web builds reach the same loop => fixed (plan/2026-12-05-1728-restore-qa-prompts.md)
- codex r2: 3 findings
- codex r2 F1 [blocker] a reviewer that writes nothing still passes on an old approval => fixed (plan/2026-12-05-1728-restore-qa-prompts.md, step 5; spec/2026-12-05-1728-restore-qa-prompts.md D5)
- codex r2 F2 a missing verdict launches the fixer => fixed (plan/2026-12-05-1728-restore-qa-prompts.md, step 5)
- codex r2 F3 the smoke check passes on in_review alone => fixed (plan/2026-12-05-1728-restore-qa-prompts.md)
- Diff review (Codex): prompt tool-call examples now name all three required
  `update_qa_status` arguments (`status`, `issues`, `tests_passed`) in
  `qa_reviewer.md` and `qa_fixer.md`. Findings on concurrent runs sharing
  `qa_signoff` and a stale approval after a guardrail failure are the
  pre-existing single-file sign-off design, outside this issue's approved
  scope (spec decisions); reported for the owner, not changed.

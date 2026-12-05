---
status: approved
issue: 1728
intent: intent/2026-12-05-1728-restore-qa-prompts.md
---

# Spec: restore the QA reviewer and fixer prompts

## Design

Two new prompt files, one small change to the reviewer prompt getter, a
current-round rule in the loop, and tests. Nothing is removed.

D5 and the first-action rule in D1 were added after the Codex plan review
(2026-12-05): once the prompts exist the loop runs, and it could then
return an approval left by an earlier run.

### D1. `apps/backend/prompts/qa_reviewer.md` (new)

The TFactory QA reviewer persona. `get_qa_reviewer_prompt`
(`apps/backend/prompts_pkg/prompts.py:322`) puts the reviewer contract and a
`## SPEC LOCATION` header in front of it, so the file itself holds no paths:
it refers to "the paths in SPEC LOCATION above".

It must say, in this order:

1. **Role.** You review the tests TFactory generated for this spec. You do
   not write or edit tests or project source. You write only
   `qa_report.md` and `QA_FIX_REQUEST.md` in the spec dir.
2. **How the reviewer contract applies.** The contract above is binding.
   Here the *plan* is the acceptance criteria in `spec.md` plus the subtasks
   in `test_plan.json`; the *diff* is the test files those subtasks created
   in the project. `build-progress.txt` and subtask statuses are claims, not
   evidence.
3. **First action.** Call `mcp__tfactory__update_qa_status` with
   `status: "in_review"` before anything else, so an approval from an
   earlier run does not stand in for this review. If the tool is not
   available in this session (only the Claude client wires it,
   `apps/backend/core/client.py:898-902`; the Ollama provider has no MCP
   tools, `apps/backend/providers/ollama_agentic.py:76`), say so in the
   first line of `qa_report.md`, do the review, and stop without a verdict.
4. **Steps.** Read `spec.md`, `test_plan.json` and `build-progress.txt`
   (it may be absent). If `QA_FIX_REQUEST.md` already exists, it is feedback
   from a human or an earlier round: check every item in it. Run each
   subtask's verification command, or the project's test command, and keep
   the command and its result. Check each acceptance criterion has a test
   that would fail if the criterion were broken.
5. **Marker block**, verbatim, so `prompts.py:420-433` can replace it with
   the project-specific tool docs:

   ```text
   <!-- PROJECT-SPECIFIC VALIDATION TOOLS WILL BE INJECTED HERE -->
   <!-- The following sections are dynamically added based on project type: -->
   <!-- - Browser validation (for web frontends) -->
   <!-- - Database validation (for projects with databases) -->
   <!-- - API validation (for projects with API endpoints) -->
   ```

6. **Report.** Write `qa_report.md` in the contract's output shape
   (verdict, findings, claims checked, not checked).
7. **Verdict.** The verdict starts at NOT READY.
   - READY: delete `QA_FIX_REQUEST.md` if it exists (a leftover file makes
     `cli/qa_commands.py:96-97` run QA again), then call
     `mcp__tfactory__update_qa_status` with `status: "approved"`.
   - NOT READY: write `QA_FIX_REQUEST.md` (one numbered item per finding:
     file, what is wrong, what "fixed" looks like), then call the tool with
     `status: "rejected"` and `issues` set to a JSON array string.
   - All three tool arguments are strings: `status`, `issues` (JSON array),
     `tests_passed` (JSON object).
   - Never edit `qa_signoff` in `test_plan.json` by hand. A session that
     ends without the tool call counts as not approved.
   - `approved` sends the work to human review. It approves no merge, which
     keeps the contract's last line true.

### D2. `apps/backend/prompts/qa_fixer.md` (new)

The fixer persona. `get_qa_fixer_prompt` (`prompts.py:442`) puts a
`## SPEC LOCATION` header in front. It must say:

1. Read `QA_FIX_REQUEST.md` first, then `qa_report.md`.
2. Fix only the listed items, in the generated tests and their support
   files. Do not weaken or delete a test to make it pass. If a test fails
   because the project under test is wrong, leave the project alone and say
   so in the summary: that is a finding for a human, not a fix.
3. Re-run the tests you touched and keep the command and result.
4. Do not self-approve. Never call `update_qa_status` with `approved` or
   `rejected`; record `fixes_applied` (issues: a JSON array string of what
   was fixed and what was not). The reviewer re-reviews in the next round.
5. Do not delete or edit `QA_FIX_REQUEST.md` or `qa_report.md`.

No reviewer contract here: the fixer is not a reviewer.

### D3. `prompts.py`: contract first in the reviewer prompt

`get_qa_reviewer_prompt` returns
`contract + "\n---\n\n" + spec_context + base_prompt` on both return paths
(quick, `prompts.py:360`; full, `:439`), where `contract` is
`_load_prompt_file("reviewer_contract.md")`. This is the same order and
separator as `agents/review_lane.py:60-75` (#1721). The vendored file is
reused; no second copy.

`get_qa_fixer_prompt` is unchanged.

### D4. Test (no SDK)

Added to `tests/test_qa_loop.py`:

- both getters return for temp dirs without `FileNotFoundError`;
- the reviewer prompt starts with the text of
  `prompts/reviewer_contract.md`, and the rest contains `## SPEC LOCATION`,
  `update_qa_status`, `qa_report.md` and `QA_FIX_REQUEST.md`;
- with no `project_index.json` the marker comment is still in the prompt;
  with a `.tfactory/project_index.json` that has an API route, the marker is
  gone and `## PROJECT-SPECIFIC VALIDATION TOOLS` and `## API VALIDATION`
  are present;
- with `QUICK_MODE=true` the reviewer prompt still starts with the contract
  (the fall-through path);
- the fixer prompt contains `QA_FIX_REQUEST.md` and `fixes_applied`, and
  does not start with the contract.
- the instructions the loop depends on are present: the reviewer prompt
  has `"in_review"` before `"approved"`, `"rejected"`, the acceptance
  criteria check and the ban on editing `qa_signoff` by hand; the fixer
  prompt has the bans on weakening tests and on self-approval.

### D5. `qa_loop.py`: only a verdict from the current round counts

In `run_qa_validation_loop` (`apps/backend/qa_loop.py:202-250`):

- Read `qa_signoff` before each reviewer session and again after it. If it
  is unchanged, the reviewer recorded nothing: the round has no verdict.
  (`update_qa_status` stamps every write with a new `timestamp`, so any
  call changes it.)
- `approved` written this round returns `True`, as now. A reviewer session
  error returns `True` only for an approval written this round, and never
  after a guardrail halt or token ceiling (#1510, unchanged).
- The fixer runs only after `rejected` written this round. No verdict, or
  any other status, prints a warning and returns `False`: there is no fix
  request for this round to act on.
- A fixer session error returns `False`, and so does the end of the loop.
  The fixer cannot approve.

The loop still never writes `qa_signoff`. `is_qa_approved`, `should_run_qa`
and `print_qa_status` are unchanged.

Tests (mocked sessions, in `tests/test_qa_loop.py`): a plan that is already
`approved` plus a reviewer that writes nothing returns `False` and runs no
fixer; a reviewer that records only `in_review` returns `False` after one
review and no fixer; a fixer that writes `approved` and then errors returns
`False`.

### D6. Packaging: no change

The image copies the repo (`Dockerfile:196`, `COPY . …`). `.dockerignore`
drops `*.md` but re-includes `apps/**/*.md`, so files under
`apps/backend/prompts/` ship, as the existing prompts do.

## Alternatives rejected

- **Leave `qa_loop.py` alone and rely on the prompt.** The `in_review`
  first action only helps when the reviewer gets as far as a tool call.
  The Codex review reproduced a pass on a stale approval with a reviewer
  that wrote nothing. A gate should not depend on the model's obedience.
- **Have the loop reset `qa_signoff` itself before each round.** That would
  make a second writer of the schema. Comparing before and after needs no
  write.
- **Remove the QA loop and its CLI entry points.** That is the other option
  in the issue. Not chosen for this wave: it deletes code and a CLI flag,
  which is the owner's call. Restoring forecloses nothing.
- **Port AIFactory's `qa_reviewer.md` / `qa_fixer.md`.** They describe
  AIFactory's build QA (implementation review, electron tooling), not
  generated tests against a test plan.
- **Add `qa_reviewer_quick.md`.** Quick mode already falls through to the
  full prompt (`prompts.py:343-345`). A third prompt is more to maintain for
  no caller that needs it.
- **Contract for the fixer.** The contract is for review prompts. The fixer
  produces changes, not a verdict.
- **A second copy of the contract inside `qa_reviewer.md`.** It would drift
  from the vendored file that #1721 pins to a Factory commit.
- **A shared helper for "contract + header + body" used by both
  `review_lane.py` and `prompts.py`.** Two one-line call sites do not earn
  an abstraction, and `review_lane.py` is not this issue's file.

## Risks

- **Prompt quality is untested.** The test proves the prompts load and
  carry the required instructions, not that a model follows them. A live
  `run.py --spec <id> --qa` run is the real check and needs model
  credentials; it is listed under Verification as a manual step.
- **The rest of the build CLI is still broken.** `prompts/coder.md`,
  `coder_quick.md`, `followup_planner.md`, `context/aifactory_spec.md` and
  `mcp_tools/tauri_validation.md` are also referenced and absent. After
  this change `--qa` on a finished plan works; a full `run.py` build may
  still fail earlier. Not this issue.
- **Marker replacement uses `re.sub` with the tool docs as the replacement
  string** (`prompts.py:433`). A backslash-letter or backslash-digit
  sequence in a tool doc would be read as an escape. The three current docs
  have none (checked: all pass through unchanged). Not changed here; the
  new test would catch a regression for the API doc.
- **Fixer and `update_qa_status`.** The fixer's tool list includes
  `update_qa_status` (`agents/tools_pkg/models.py:202-212`), so "never
  approve" is an instruction, not a permission. D5 makes the loop ignore
  it: after a fixer run only a new reviewer verdict can approve.
- **Providers without the sign-off tool** (Ollama) can run a review but
  cannot record a verdict. With D5 that ends not approved, every time. It
  is a limit of the existing tool wiring, not fixed here.
- **D5 changes when the loop stops.** A reviewer that records nothing used
  to trigger the fixer; now the loop returns `False` at once. The mocked
  tests that reject every round write an identical sign-off each time, so
  they now stop after round 1; they assert only the result and still pass
  (checked with a prototype: 16 passed).
- No host, cluster or data risk. Affected: `run.py --qa`, and builds
  without `--skip-qa`, including full-mode builds the web server starts
  (`apps/web-server/server/services/agent_service.py:3283-3285`).

## Verification

- `GRAPHITI_ENABLED=false APP_DISABLE_AUTH=true apps/backend/.venv/bin/pytest -q tests/test_qa_loop.py tests/test_review_lane_contract.py`
  passes, including the new tests. Before the change the new tests fail
  with `FileNotFoundError: Prompt file not found: …/qa_reviewer.md`.
  `.pre-commit-config.yaml:124` ignores `tests/test_qa_loop.py` in the
  hook, so this must be run by hand; CI runs it
  (`.github/workflows/ci.yml:87`).
- `ruff check` and `ruff format --check` pass on the two changed Python
  files.
- `grep -c "PROJECT-SPECIFIC VALIDATION TOOLS WILL BE INJECTED HERE" apps/backend/prompts/qa_reviewer.md`
  prints `1`.
- Manual, optional, needs credentials: `python run.py --spec <id> --qa` on
  a spec whose `test_plan.json` subtasks are all completed starts a
  reviewer session and ends with a `qa_signoff` in `test_plan.json`.
